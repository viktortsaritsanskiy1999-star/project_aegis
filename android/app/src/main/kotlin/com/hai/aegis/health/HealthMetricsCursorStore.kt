package com.hai.aegis.health

import android.content.Context
import android.content.SharedPreferences
import com.hai.aegis.wear.WearRelayStorage
import org.json.JSONArray
import org.json.JSONObject

/**
 * HR-04 Phase 3 — Compact Encrypted Cursor & Micro-State Store (`<= 5 KB` per patient).
 *
 * Samsung Health itself serves as the durable local source for re-reads; AEGIS stores ONLY:
 * - Encrypted session binding (patientId, cycleId, cycleFloorUtcMs, apiBaseUrl, accessToken)
 * - Per-metric `readChanges()` cursors (strictly committed AFTER Backend HTTP 2xx)
 * - Compact 72h hourly aggregate bucket fingerprints (`STEPS` / `ACTIVITY_SUMMARY`)
 * - Compact pending `DELETE` tombstone UIDs (cleared strictly after HTTP 2xx)
 * - Health Connect fallback `ChangesToken` & `grantedTypesSignature`
 *
 * Security & Isolation:
 * - All PHI-adjacent & token state is encrypted via hardware-backed Android Keystore AES-256-GCM
 *   ([HealthConnectKeystoreCipher]) with per-patient AAD binding.
 * - Patient switch immediately wipes all prior patient state.
 * - Same-patient NEO cycle transition updates `cycleId`, sets `cycleFloorUtcMs`, and resets
 *   per-cycle cursors & fingerprints so Cycle N records never leak into Cycle N+1.
 */
object HealthMetricsCursorStore {
    private const val PREFS_NAME = "aegis_health_metrics_sync_v1"
    private const val AAD_PATIENT_BINDING = "aegis_hr04:patient_binding"

    private const val KEY_PATIENT_HASH = "bound_patient_hash"
    private const val KEY_PATIENT_ID_ENC = "bound_patient_id_enc"
    private const val KEY_SESSION_ENC = "session_binding_enc"
    private const val KEY_STATE_ENC = "cursor_state_enc"

    // Non-PHI operational status summary
    private const val KEY_LAST_RUN_MS = "last_run_at_ms"
    private const val KEY_LAST_STATUS = "last_run_status"
    private const val KEY_LAST_PRIMARY = "last_primary_channel"
    private const val KEY_LAST_FALLBACK_USED = "last_fallback_used"
    private const val KEY_LAST_DATA_SDK_ERROR = "last_data_sdk_error"
    private const val KEY_LAST_UPLOADED = "last_uploaded_count"
    private const val KEY_LAST_REPLACED = "last_replaced_count"
    private const val KEY_LAST_DELETED = "last_deleted_count"
    private const val KEY_LAST_TIMEZONE = "last_synced_timezone"
    private const val KEY_LAST_TIMEZONE_CYCLE = "last_synced_timezone_cycle"
    private const val KEY_SCHEDULED = "periodic_sync_scheduled"

    private val lock = Any()

    data class SessionBinding(
        val patientId: String,
        val patientHash: String,
        val cycleId: String,
        val cycleFloorUtcMs: Long?,
        val apiBaseUrl: String,
        val accessToken: String,
    )

    data class CursorState(
        val cycleId: String,
        val metricCursorsUtcMs: MutableMap<String, Long> = LinkedHashMap(),
        val bucketFingerprints: MutableMap<String, String> = LinkedHashMap(),
        val bucketUpdatedAtMs: MutableMap<String, Long> = LinkedHashMap(),
        val pendingDeleteIds: MutableSet<String> = LinkedHashSet(),
        var hcChangesToken: String? = null,
        var hcGrantedSignature: String? = null,
        val hcLastSuppressedKeys: MutableSet<String> = LinkedHashSet(),
    )

    private fun prefs(context: Context): SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private fun hashPatient(patientId: String): String =
        HealthConnectKeystoreCipher.sha256Hex("aegis_hr04_patient:$patientId")

    private fun aad(pHash: String, field: String): String = "aegis_hr04:$pHash:$field"

    /**
     * Binds or updates the active patient session & cycle for unified 60m background sync.
     * Preserves existing cursors on same-patient/same-cycle token refresh; resets cursors on
     * NEO cycle transition and wipes all state on patient switch.
     */
    fun bindSession(
        context: Context,
        patientId: String,
        cycleId: String,
        apiBaseUrl: String,
        accessToken: String,
        cycleFloorUtcMs: Long? = null,
    ): Boolean = synchronized(lock) {
        val cleanPatient = patientId.trim()
        val cleanCycle = cycleId.trim()
        val cleanUrl = apiBaseUrl.trim().trimEnd('/')
        val cleanToken = accessToken.trim()
        if (cleanPatient.isEmpty() || cleanUrl.isEmpty() || cleanToken.isEmpty()) return false

        val appCtx = context.applicationContext
        val p = prefs(appCtx)
        val newHash = hashPatient(cleanPatient)
        val prevHash = p.getString(KEY_PATIENT_HASH, null)?.trim()
        val prevSession = readSessionLocked(p)

        val patientChanged = prevHash != null && prevHash != newHash
        // Cold-start safety: never treat transient blank cycleId for the SAME patient as cycle transition
        val effectiveCycle = if (!patientChanged && cleanCycle.isEmpty() && !prevSession?.cycleId.isNullOrBlank()) {
            prevSession!!.cycleId
        } else {
            cleanCycle
        }
        val cycleChanged = !patientChanged &&
            !prevSession?.cycleId.isNullOrBlank() &&
            effectiveCycle.isNotEmpty() &&
            prevSession!!.cycleId != effectiveCycle

        val effectiveFloor = when {
            cycleFloorUtcMs != null && cycleFloorUtcMs > 0L -> cycleFloorUtcMs
            cycleChanged -> System.currentTimeMillis()
            !patientChanged && prevSession?.cycleId == effectiveCycle -> prevSession.cycleFloorUtcMs
            else -> null
        }

        try {
            val editor = p.edit()
            if (patientChanged) {
                editor.clear()
            } else if (cycleChanged) {
                // NEO cycle boundary: reset per-cycle cursors, bucket fingerprints, and HC token
                // so previous cycle records never cross into the new cycle.
                editor.remove(KEY_STATE_ENC)
            }
            editor.putString(KEY_PATIENT_HASH, newHash)
            editor.putString(
                KEY_PATIENT_ID_ENC,
                HealthConnectKeystoreCipher.encrypt(cleanPatient, AAD_PATIENT_BINDING),
            )
            val sessionJson = JSONObject().apply {
                put("patient_id", cleanPatient)
                put("patient_hash", newHash)
                put("cycle_id", effectiveCycle)
                if (effectiveFloor != null) put("cycle_floor_utc_ms", effectiveFloor)
                put("api_base_url", cleanUrl)
                put("access_token", cleanToken)
            }.toString()
            editor.putString(
                KEY_SESSION_ENC,
                HealthConnectKeystoreCipher.encrypt(sessionJson, aad(newHash, "session")),
            )
            editor.apply()
            true
        } catch (_: Exception) {
            // Fail-closed: never fall back to plaintext storage
            false
        }
    }

    /**
     * TECH-01A: Updates access token in-place for the EXACT same bound patient after
     * autonomous native JWT refresh, strictly preserving cycleFloorUtcMs and all cursors.
     */
    fun updateAccessTokenForSameSession(
        context: Context,
        expectedPatientId: String,
        newAccessToken: String,
    ): Boolean = synchronized(lock) {
        val cleanPatient = expectedPatientId.trim()
        val cleanToken = newAccessToken.trim()
        if (cleanPatient.isEmpty() || cleanToken.isEmpty()) return@synchronized false
        val p = prefs(context.applicationContext)
        val current = readSessionLocked(p) ?: return@synchronized false
        if (current.patientId != cleanPatient) return@synchronized false
        if (current.accessToken == cleanToken) return@synchronized true
        return@synchronized try {
            val sessionJson = JSONObject().apply {
                put("patient_id", current.patientId)
                put("patient_hash", current.patientHash)
                put("cycle_id", current.cycleId)
                if (current.cycleFloorUtcMs != null) put("cycle_floor_utc_ms", current.cycleFloorUtcMs)
                put("api_base_url", current.apiBaseUrl)
                put("access_token", cleanToken)
            }.toString()
            p.edit()
                .putString(
                    KEY_SESSION_ENC,
                    HealthConnectKeystoreCipher.encrypt(sessionJson, aad(current.patientHash, "session")),
                )
                .commit()
        } catch (_: Exception) {
            false
        }
    }

    /**
     * A-6: Clears cached access token on confirmed session revocation while preserving cursors.
     */
    fun clearAccessTokenForSameSession(
        context: Context,
        expectedPatientId: String,
    ): Boolean = synchronized(lock) {
        val cleanPatient = expectedPatientId.trim()
        if (cleanPatient.isEmpty()) return@synchronized false
        val p = prefs(context.applicationContext)
        val current = readSessionLocked(p) ?: return@synchronized false
        if (current.patientId != cleanPatient) return@synchronized false
        if (current.accessToken.isEmpty()) return@synchronized true
        return@synchronized try {
            val sessionJson = JSONObject().apply {
                put("patient_id", current.patientId)
                put("patient_hash", current.patientHash)
                put("cycle_id", current.cycleId)
                if (current.cycleFloorUtcMs != null) put("cycle_floor_utc_ms", current.cycleFloorUtcMs)
                put("api_base_url", current.apiBaseUrl)
                put("access_token", "")
            }.toString()
            p.edit()
                .putString(
                    KEY_SESSION_ENC,
                    HealthConnectKeystoreCipher.encrypt(sessionJson, aad(current.patientHash, "session")),
                )
                .commit()
        } catch (_: Exception) {
            false
        }
    }

    /**
     * Resolves active session binding. If HR-04 store lacks a fresh token/cycle, safely checks
     * WearRelayStorage's hardware-encrypted session binding as read-only fallback so background
     * workers always have valid auth credentials without requiring Flutter to open.
     */
    fun readSession(context: Context): SessionBinding? = synchronized(lock) {
        val appCtx = context.applicationContext
        val own = readSessionLocked(prefs(appCtx))
        val relay = runCatching { WearRelayStorage.readSessionBinding(appCtx) }.getOrNull()

        if (own != null && own.cycleId.isNotBlank() && own.accessToken.isNotBlank() && own.apiBaseUrl.isNotBlank()) {
            // Prefer fresher access token/cycle from WearRelayStorage if same patient
            if (relay != null &&
                relay.patientId == own.patientId &&
                relay.accessToken.isNotBlank()
            ) {
                val nextCycle = relay.cycleId.ifBlank { own.cycleId }
                val sameCycle = nextCycle == own.cycleId
                if (!sameCycle) {
                    // HIGH-3 fix: NEO cycle transition detected while Flutter was closed -> establish
                    // a strict cycleFloorUtcMs NOW and persist the reset so Cycle N records never
                    // bootstrap into Cycle N+1.
                    val transitionFloor = System.currentTimeMillis()
                    val nextUrl = relay.apiBaseUrl.ifBlank { own.apiBaseUrl }
                    bindSession(
                        context = appCtx,
                        patientId = own.patientId,
                        cycleId = nextCycle,
                        apiBaseUrl = nextUrl,
                        accessToken = relay.accessToken,
                        cycleFloorUtcMs = transitionFloor,
                    )
                    return own.copy(
                        accessToken = relay.accessToken,
                        apiBaseUrl = nextUrl,
                        cycleId = nextCycle,
                        cycleFloorUtcMs = transitionFloor,
                    )
                }
                return own.copy(
                    accessToken = relay.accessToken,
                    apiBaseUrl = relay.apiBaseUrl.ifBlank { own.apiBaseUrl },
                    cycleId = nextCycle,
                    cycleFloorUtcMs = own.cycleFloorUtcMs,
                )
            }
            return own
        }

        if (relay != null &&
            relay.patientId.isNotBlank() &&
            relay.cycleId.isNotBlank() &&
            relay.apiBaseUrl.isNotBlank() &&
            relay.accessToken.isNotBlank()
        ) {
            return SessionBinding(
                patientId = relay.patientId,
                patientHash = hashPatient(relay.patientId),
                cycleId = relay.cycleId,
                cycleFloorUtcMs = own?.takeIf { it.patientId == relay.patientId && it.cycleId == relay.cycleId }?.cycleFloorUtcMs,
                apiBaseUrl = relay.apiBaseUrl,
                accessToken = relay.accessToken,
            )
        }
        return own
    }

    private fun readSessionLocked(p: SharedPreferences): SessionBinding? {
        val pHash = p.getString(KEY_PATIENT_HASH, null)?.trim() ?: return null
        val pEnc = p.getString(KEY_PATIENT_ID_ENC, null) ?: return null
        val sEnc = p.getString(KEY_SESSION_ENC, null) ?: return null
        val decryptedPatient = HealthConnectKeystoreCipher.decrypt(pEnc, AAD_PATIENT_BINDING)?.trim() ?: return null
        if (hashPatient(decryptedPatient) != pHash) return null
        val raw = HealthConnectKeystoreCipher.decrypt(sEnc, aad(pHash, "session")) ?: return null
        return try {
            val obj = JSONObject(raw)
            val floor = if (obj.has("cycle_floor_utc_ms") && !obj.isNull("cycle_floor_utc_ms")) {
                obj.optLong("cycle_floor_utc_ms", 0L).takeIf { it > 0L }
            } else {
                null
            }
            SessionBinding(
                patientId = obj.optString("patient_id", decryptedPatient),
                patientHash = pHash,
                cycleId = obj.optString("cycle_id", "").trim(),
                cycleFloorUtcMs = floor,
                apiBaseUrl = obj.optString("api_base_url", "").trim().trimEnd('/'),
                accessToken = obj.optString("access_token", "").trim(),
            )
        } catch (_: Exception) {
            null
        }
    }

    fun readCursorState(context: Context, session: SessionBinding): CursorState = synchronized(lock) {
        val p = prefs(context.applicationContext)
        val enc = p.getString(KEY_STATE_ENC, null) ?: return CursorState(cycleId = session.cycleId)
        val raw = HealthConnectKeystoreCipher.decrypt(enc, aad(session.patientHash, "state"))
            ?: return CursorState(cycleId = session.cycleId)
        return try {
            val obj = JSONObject(raw)
            val savedCycle = obj.optString("cycle_id", "")
            if (savedCycle != session.cycleId) {
                // Strict cycle isolation: never reuse Cycle N cursors for Cycle N+1
                return CursorState(cycleId = session.cycleId)
            }
            val state = CursorState(cycleId = session.cycleId)
            obj.optJSONObject("metric_cursors_utc_ms")?.let { mc ->
                val keys = mc.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    val v = mc.optLong(k, 0L)
                    if (v > 0L) state.metricCursorsUtcMs[k] = v
                }
            }
            obj.optJSONObject("bucket_fingerprints")?.let { bf ->
                val keys = bf.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    val v = bf.optString(k, "")
                    if (v.isNotEmpty()) state.bucketFingerprints[k] = v
                }
            }
            obj.optJSONObject("bucket_updated_at_ms")?.let { bu ->
                val keys = bu.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    val v = bu.optLong(k, 0L)
                    if (v > 0L) state.bucketUpdatedAtMs[k] = v
                }
            }
            obj.optJSONArray("pending_delete_ids")?.let { arr ->
                for (i in 0 until arr.length()) {
                    val id = arr.optString(i, "").trim()
                    if (id.isNotEmpty()) state.pendingDeleteIds.add(id)
                }
            }
            state.hcChangesToken = obj.optString("hc_changes_token", "").takeIf { it.isNotBlank() }
            state.hcGrantedSignature = obj.optString("hc_granted_signature", "").takeIf { it.isNotBlank() }
            obj.optJSONArray("hc_last_suppressed_keys")?.let { arr ->
                for (i in 0 until arr.length()) {
                    val k = arr.optString(i, "").trim()
                    if (k.isNotEmpty()) state.hcLastSuppressedKeys.add(k)
                }
            }
            state
        } catch (_: Exception) {
            CursorState(cycleId = session.cycleId)
        }
    }

    /**
     * Persists updated cursor state ONLY for the verified active patient/cycle, pruning stale
     * hourly bucket fingerprints older than 72 hours so micro-state remains <= 5 KB.
     */
    fun saveCursorState(
        context: Context,
        session: SessionBinding,
        state: CursorState,
        nowUtcMs: Long = System.currentTimeMillis(),
    ): Boolean = synchronized(lock) {
        val cutoffMs = nowUtcMs - HealthMetricsSyncConfig.BUCKET_FINGERPRINT_RETENTION_HOURS * 3_600_000L
        val staleKeys = state.bucketUpdatedAtMs.entries
            .filter { it.value < cutoffMs }
            .map { it.key }
        for (k in staleKeys) {
            state.bucketFingerprints.remove(k)
            state.bucketUpdatedAtMs.remove(k)
        }

        return try {
            val obj = JSONObject().apply {
                put("cycle_id", session.cycleId)
                put("metric_cursors_utc_ms", JSONObject().apply {
                    state.metricCursorsUtcMs.forEach { (k, v) -> put(k, v) }
                })
                put("bucket_fingerprints", JSONObject().apply {
                    state.bucketFingerprints.forEach { (k, v) -> put(k, v) }
                })
                put("bucket_updated_at_ms", JSONObject().apply {
                    state.bucketUpdatedAtMs.forEach { (k, v) -> put(k, v) }
                })
                put("pending_delete_ids", JSONArray(state.pendingDeleteIds.take(500)))
                if (!state.hcChangesToken.isNullOrBlank()) put("hc_changes_token", state.hcChangesToken)
                if (!state.hcGrantedSignature.isNullOrBlank()) put("hc_granted_signature", state.hcGrantedSignature)
                if (state.hcLastSuppressedKeys.isNotEmpty()) {
                    put("hc_last_suppressed_keys", JSONArray(state.hcLastSuppressedKeys.sorted()))
                }
            }
            val enc = HealthConnectKeystoreCipher.encrypt(obj.toString(), aad(session.patientHash, "state"))
            prefs(context.applicationContext).edit().putString(KEY_STATE_ENC, enc).apply()
            true
        } catch (_: Exception) {
            false
        }
    }

    fun getLastSyncedTimezoneForCycle(context: Context, cycleId: String): String? = synchronized(lock) {
        val p = prefs(context.applicationContext)
        if (p.getString(KEY_LAST_TIMEZONE_CYCLE, null) != cycleId) return null
        p.getString(KEY_LAST_TIMEZONE, null)
    }

    fun setLastSyncedTimezoneForCycle(context: Context, cycleId: String, timezoneId: String) = synchronized(lock) {
        prefs(context.applicationContext).edit()
            .putString(KEY_LAST_TIMEZONE_CYCLE, cycleId)
            .putString(KEY_LAST_TIMEZONE, timezoneId)
            .apply()
    }

    fun recordRunSummary(
        context: Context,
        status: String,
        primaryChannel: String,
        fallbackUsed: Boolean,
        dataSdkError: String?,
        uploadedCount: Int,
        replacedCount: Int,
        deletedCount: Int,
    ) = synchronized(lock) {
        prefs(context.applicationContext).edit()
            .putLong(KEY_LAST_RUN_MS, System.currentTimeMillis())
            .putString(KEY_LAST_STATUS, status)
            .putString(KEY_LAST_PRIMARY, primaryChannel)
            .putBoolean(KEY_LAST_FALLBACK_USED, fallbackUsed)
            .putString(KEY_LAST_DATA_SDK_ERROR, dataSdkError ?: "")
            .putInt(KEY_LAST_UPLOADED, uploadedCount)
            .putInt(KEY_LAST_REPLACED, replacedCount)
            .putInt(KEY_LAST_DELETED, deletedCount)
            .apply()
    }

    fun setPeriodicScheduled(context: Context, scheduled: Boolean) = synchronized(lock) {
        prefs(context.applicationContext).edit().putBoolean(KEY_SCHEDULED, scheduled).apply()
    }

    fun readOperationalStatus(context: Context): Map<String, Any?> = synchronized(lock) {
        val p = prefs(context.applicationContext)
        mapOf(
            "periodicScheduled" to p.getBoolean(KEY_SCHEDULED, false),
            "targetIntervalMinutes" to HealthMetricsSyncConfig.TARGET_PERIODIC_INTERVAL_MINUTES,
            "lastRunAtMs" to p.getLong(KEY_LAST_RUN_MS, 0L),
            "lastStatus" to (p.getString(KEY_LAST_STATUS, "never_run") ?: "never_run"),
            "lastPrimaryChannel" to (p.getString(KEY_LAST_PRIMARY, "none") ?: "none"),
            "lastFallbackUsed" to p.getBoolean(KEY_LAST_FALLBACK_USED, false),
            "lastDataSdkError" to (p.getString(KEY_LAST_DATA_SDK_ERROR, "") ?: ""),
            "lastUploadedCount" to p.getInt(KEY_LAST_UPLOADED, 0),
            "lastReplacedCount" to p.getInt(KEY_LAST_REPLACED, 0),
            "lastDeletedCount" to p.getInt(KEY_LAST_DELETED, 0),
            "hasBoundPatient" to !p.getString(KEY_PATIENT_HASH, null).isNullOrBlank(),
        )
    }

    fun clearAll(context: Context) = synchronized(lock) {
        prefs(context.applicationContext).edit().clear().apply()
    }
}
