package com.hai.aegis.wear

import android.content.ContentValues
import android.content.Context
import android.content.SharedPreferences
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteFullException
import android.database.sqlite.SQLiteOpenHelper
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.nio.charset.StandardCharsets
import java.security.KeyStore
import java.security.MessageDigest
import java.util.zip.GZIPInputStream
import java.util.zip.GZIPOutputStream
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Safely reads an optional string from Android `org.json.JSONObject`, treating both
 * `JSONObject.NULL` and literal `"null"` / blank strings as `null`.
 */
fun JSONObject.optNonNullString(key: String): String? {
    if (!has(key) || isNull(key)) return null
    val raw = optString(key, "").trim()
    if (raw.isEmpty() || raw.equals("null", ignoreCase = true)) return null
    return raw
}

fun sanitizeRelayNullableString(raw: String?): String? {
    val clean = raw?.trim() ?: return null
    if (clean.isEmpty() || clean.equals("null", ignoreCase = true)) return null
    return clean
}

/**
 * Hardware-backed Android Keystore AES-256-GCM cipher dedicated to S4-B/HR-02A Wear OS
 * phone-side relay buffer & session credentials (`aegis_wear_relay_v1`).
 */
internal object WearRelayKeystoreCipher {
    private const val ANDROID_KEYSTORE = "AndroidKeyStore"
    private const val KEY_ALIAS = "aegis_wear_relay_aes256_gcm_v1"
    private const val TRANSFORMATION = "AES/GCM/NoPadding"
    private const val GCM_TAG_BITS = 128
    private const val IV_LENGTH_BYTES = 12
    private const val ENVELOPE_PREFIX = "v1:"
    private const val GZIP_ENVELOPE_PREFIX = "v2gz:"
    private val keyLock = Any()

    fun sha256Hex16(value: String): String {
        val digest = MessageDigest.getInstance("SHA-256")
            .digest(value.toByteArray(StandardCharsets.UTF_8))
        val sb = StringBuilder(16)
        for (i in 0 until 8) {
            sb.append(String.format("%02x", digest[i]))
        }
        return sb.toString()
    }

    private fun getOrCreateSecretKey(): SecretKey = synchronized(keyLock) {
        val ks = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = ks.getKey(KEY_ALIAS, null) as? SecretKey
        if (existing != null) return existing
        val keyGen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .setRandomizedEncryptionRequired(true)
            .build()
        keyGen.init(spec)
        keyGen.generateKey()
    }

    fun encrypt(plaintext: String, aad: String): String {
        val key = getOrCreateSecretKey()
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, key)
        cipher.updateAAD(aad.toByteArray(StandardCharsets.UTF_8))
        val iv = cipher.iv
        require(iv != null && iv.size == IV_LENGTH_BYTES) { "Invalid GCM IV length" }
        val ct = cipher.doFinal(plaintext.toByteArray(StandardCharsets.UTF_8))
        val combined = ByteArray(iv.size + ct.size)
        System.arraycopy(iv, 0, combined, 0, iv.size)
        System.arraycopy(ct, 0, combined, iv.size, ct.size)
        return ENVELOPE_PREFIX + Base64.encodeToString(combined, Base64.NO_WRAP)
    }

    fun encryptCompressed(plaintext: String, aad: String): String {
        val bos = ByteArrayOutputStream()
        GZIPOutputStream(bos).use { gz ->
            gz.write(plaintext.toByteArray(StandardCharsets.UTF_8))
        }
        val compressed = bos.toByteArray()
        val key = getOrCreateSecretKey()
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, key)
        cipher.updateAAD(aad.toByteArray(StandardCharsets.UTF_8))
        val iv = cipher.iv
        require(iv != null && iv.size == IV_LENGTH_BYTES) { "Invalid GCM IV length" }
        val ct = cipher.doFinal(compressed)
        val combined = ByteArray(iv.size + ct.size)
        System.arraycopy(iv, 0, combined, 0, iv.size)
        System.arraycopy(ct, 0, combined, iv.size, ct.size)
        return GZIP_ENVELOPE_PREFIX + Base64.encodeToString(combined, Base64.NO_WRAP)
    }

    fun decrypt(encoded: String?, aad: String): String? {
        if (encoded.isNullOrBlank()) return null
        val isGzip = encoded.startsWith(GZIP_ENVELOPE_PREFIX)
        val prefix = when {
            isGzip -> GZIP_ENVELOPE_PREFIX
            encoded.startsWith(ENVELOPE_PREFIX) -> ENVELOPE_PREFIX
            else -> return null
        }
        return try {
            val combined = Base64.decode(encoded.substring(prefix.length), Base64.NO_WRAP)
            if (combined.size <= IV_LENGTH_BYTES + 16) return null
            val iv = combined.copyOfRange(0, IV_LENGTH_BYTES)
            val ct = combined.copyOfRange(IV_LENGTH_BYTES, combined.size)
            val key = getOrCreateSecretKey()
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(GCM_TAG_BITS, iv))
            cipher.updateAAD(aad.toByteArray(StandardCharsets.UTF_8))
            val plainBytes = cipher.doFinal(ct)
            if (isGzip) {
                GZIPInputStream(ByteArrayInputStream(plainBytes)).use { gz ->
                    String(gz.readBytes(), StandardCharsets.UTF_8)
                }
            } else {
                String(plainBytes, StandardCharsets.UTF_8)
            }
        } catch (_: Exception) {
            null
        }
    }
}

data class WearRelaySessionBinding(
    val patientId: String,
    val patientHash: String,
    val apiBaseUrl: String,
    val accessToken: String,
    val cycleId: String,
)

data class WearRelayBufferSnapshot(
    val snapshotSeq: Int,
    val records: List<JSONObject>,
    val rowIds: List<Long> = emptyList(),
)

data class RelayPendingBatch(
    val rowId: Long,
    val batchId: String,
    val records: List<JSONObject>,
    val medicalCycleId: String? = null,
)

data class BindRelayResult(
    val patientChanged: Boolean,
    val cycleChanged: Boolean,
    val previousPatientHash: String?,
    val previousCycleId: String?,
)

private class WearRelayDbHelper(context: Context) :
    SQLiteOpenHelper(context, DB_NAME, null, DB_VERSION) {

    override fun onConfigure(db: SQLiteDatabase) {
        super.onConfigure(db)
        runCatching { db.enableWriteAheadLogging() }
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS wear_relay_batches (
                row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL,
                patient_hash TEXT NOT NULL,
                min_measured_at_utc_ms INTEGER NOT NULL,
                max_measured_at_utc_ms INTEGER NOT NULL,
                record_count INTEGER NOT NULL,
                payload_enc TEXT NOT NULL,
                upload_state TEXT NOT NULL,
                flutter_consumed INTEGER NOT NULL DEFAULT 0,
                created_at_utc_ms INTEGER NOT NULL,
                medical_cycle_id TEXT
            )
            """.trimIndent()
        )
        db.execSQL(
            "CREATE INDEX IF NOT EXISTS idx_relay_upload_state ON wear_relay_batches(patient_hash, upload_state, min_measured_at_utc_ms, row_id)"
        )
        db.execSQL(
            "CREATE INDEX IF NOT EXISTS idx_relay_flutter ON wear_relay_batches(patient_hash, upload_state, flutter_consumed, row_id)"
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS wear_relay_seen_ids (
                row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id TEXT NOT NULL UNIQUE,
                patient_hash TEXT NOT NULL,
                seen_at_utc_ms INTEGER NOT NULL
            )
            """.trimIndent()
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        if (oldVersion < 2) {
            runCatching {
                db.execSQL("ALTER TABLE wear_relay_batches ADD COLUMN medical_cycle_id TEXT")
            }
        }
        onCreate(db)
    }

    companion object {
        const val DB_NAME = "aegis_wear_relay_v2.db"
        const val DB_VERSION = 2
    }
}

/**
 * Compact, encrypted, patient-isolated SQLite + Keystore phone-side storage (HR-02A) for:
 * - Incoming Wear OS sensor telemetry batches (GZIP + AndroidKeyStore AES-256-GCM per batch row)
 * - Atomic Native (`WearBackgroundUploadWorker`) vs Flutter (`WearSensorSyncService`) coordination
 *   eliminating double upload and SharedPreferences rewrites
 * - Explicit non-silent overflow gap tracking (capacity: 172,800 unacknowledged records = 48h @ 1 Hz)
 * - Aggregated pipeline counters (`sdk_raw`, `sdk_invalid`, `sdk_valid`, `queued`, `sent`,
 *   `acknowledged`, `persisted`, `overflow`)
 */
object WearRelayStorage {
    private const val TAG = "AegisWearRelayStore"
    private const val PREFS_NAME = "aegis_wear_relay_s4b_v1"
    private const val KEY_PATIENT_HASH = "bound_patient_hash"
    private const val KEY_SESSION_ENC = "session_binding_enc"
    private const val KEY_RECORDS_ENC = "pending_records_enc" // legacy migration only
    private const val KEY_BG_UPLOADED_IDS = "bg_uploaded_record_ids" // legacy migration only
    private const val KEY_SEEN_RECORD_IDS = "seen_record_ids" // legacy migration only
    private const val KEY_ACKS_ENC = "recent_acks_enc"
    private const val KEY_CMD_SEQ = "next_command_seq"
    private const val KEY_SNAPSHOT_SEQ = "snapshot_seq"
    private const val KEY_LAST_TELEMETRY_MS = "last_telemetry_received_ms"
    private const val KEY_LAST_WATCH_MODEL = "last_watch_model"
    private const val KEY_LAST_DIRECTIVE_SIG = "s4c_last_directive_sig"
    private const val KEY_PENDING_DIRECTIVE_CMD_ID = "tech01a_pending_directive_cmd_id"
    private const val KEY_PENDING_DIRECTIVE_SIG = "tech01a_pending_directive_sig"
    private const val KEY_LAST_DIRECTIVE_ACK_STATUS = "tech01a_last_directive_ack_status"
    private const val KEY_DISPATCHED_SPO2_IDS = "s4c_dispatched_spo2_ids"
    private const val KEY_NOTIFIED_EMERGENCY_EP_IDS = "s4c_notified_emergency_ep_ids"
    private const val KEY_WORKOUT_CONFIRM_MAP_ENC = "s4c_workout_confirm_map_enc"
    private const val KEY_ACTIVE_WORKOUT_REQ_ID = "s4c_active_workout_req_id"
    private const val KEY_WORKOUT_SESSION_META_JSON = "wear_ui01_workout_session_meta_json" // legacy plaintext cleanup
    private const val KEY_WORKOUT_FINISH_MAP_JSON = "wear_ui01_workout_finish_map_json" // legacy plaintext cleanup
    private const val KEY_WORKOUT_SESSION_META_ENC = "wear_ui01_workout_session_meta_enc"
    private const val KEY_WORKOUT_FINISH_MAP_ENC = "wear_ui01_workout_finish_map_enc"
    private const val KEY_LATEST_SYNCED_SPO2_ENC = "wear_ui01_latest_synced_spo2_enc"
    private const val KEY_PENDING_ATHENA_DEEPLINK = "s4c_pending_athena_deeplink"
    private const val KEY_DEGRADATION_JSON = "hr02a_relay_degradation_json"
    private const val KEY_DIAGNOSTICS_JSON = "hr02a_relay_diagnostics_json"

    private const val STATE_PENDING_UPLOAD = "pending_upload"
    private const val STATE_UPLOADED = "uploaded"
    private const val STATE_FAILED_PERMANENT = "failed_permanent"
    // HR-03A (§4 / §5): Non-destructive isolation states — NEVER re-tag unknown legacy records
    // to a new cycle and NEVER silently delete unconfirmed telemetry.
    private const val STATE_QUARANTINED_UNKNOWN_CYCLE = "quarantined_unknown_cycle"
    private const val STATE_QUARANTINED_CYCLE_BOUNDARY = "quarantined_cycle_boundary"

    /**
     * Compact encrypted SQLite capacity for UNACKNOWLEDGED (`pending_upload`) records on Phone:
     * 172,800 records = 48 full hours of continuous 1-Hz HR (~9-10 MB GZIP+AES-GCM in SQLite).
     * Never silently evicts unacknowledged records under normal operation.
     */
    const val MAX_PENDING_UPLOAD_RECORDS = 172_800
    private const val MIN_FREE_DISK_BYTES = 64L * 1024L * 1024L

    /**
     * Bounded UI display catch-up cache for ALREADY-PERSISTED (`uploaded`) records when Flutter is closed.
     * Pruning already-confirmed Backend rows NEVER loses medical data and NEVER affects `pending_upload`.
     */
    private const val MAX_UI_CATCHUP_UPLOADED_RECORDS = 3_000
    private const val MAX_SEEN_RECORD_IDS = 120_000
    private const val MAX_ACKS = 20

    private val lock = Any()
    private var nextPeekTokenSeq: Int = 0
    private val peekedRowIdsByToken = LinkedHashMap<Int, List<Long>>()
    @Volatile
    private var dbHelper: WearRelayDbHelper? = null
    private var legacyMigrated = false

    private fun prefs(context: Context): SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private fun writableDbLocked(context: Context): SQLiteDatabase {
        val helper = dbHelper ?: WearRelayDbHelper(context.applicationContext).also { dbHelper = it }
        val db = helper.writableDatabase
        if (!legacyMigrated) {
            legacyMigrated = true
            migrateLegacyPrefsRecordsLocked(context.applicationContext, db)
        }
        return db
    }

    private fun readableDbLocked(context: Context): SQLiteDatabase {
        if (!legacyMigrated) return writableDbLocked(context)
        val helper = dbHelper ?: WearRelayDbHelper(context.applicationContext).also { dbHelper = it }
        return helper.readableDatabase
    }

    fun getBoundPatientHash(context: Context): String? = synchronized(lock) {
        prefs(context).getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() }
    }

    /**
     * Binds encrypted relay session for [patientId].
     * Returns true if the active patient changed (all prior patient data was purged).
     */
    fun bindPatientRelay(
        context: Context,
        patientId: String,
        apiBaseUrl: String,
        accessToken: String,
        cycleId: String,
    ): Boolean = bindPatientRelayWithDetails(
        context = context,
        patientId = patientId,
        apiBaseUrl = apiBaseUrl,
        accessToken = accessToken,
        cycleId = cycleId,
    ).patientChanged

    fun bindPatientRelayWithDetails(
        context: Context,
        patientId: String,
        apiBaseUrl: String,
        accessToken: String,
        cycleId: String,
    ): BindRelayResult = synchronized(lock) {
        val cleanPatient = patientId.trim()
        require(cleanPatient.isNotEmpty()) { "patientId must not be empty" }
        val cleanCycle = cycleId.trim()
        val newHash = WearRelayKeystoreCipher.sha256Hex16(cleanPatient)
        val p = prefs(context)
        val prevHash = p.getString(KEY_PATIENT_HASH, null)?.trim()?.takeIf { it.isNotBlank() }
        val prevSession = readSessionBindingLocked(p)
        val prevCycleId = prevSession?.cycleId?.trim()?.takeIf { it.isNotBlank() }
        val patientChanged = prevHash != null && prevHash != newHash
        // HR-03A (Cold-Start Safety): On cold start for the SAME patient before Flutter resolves
        // `/api/v1/cycle/current`, `cycleId` arrives transiently empty (`""`). Preserve the
        // persisted `prevCycleId` instead of treating `prevCycleId -> ""` as a cycle transition
        // (which would briefly send `STOP_HR_MONITORING` and interrupt active monitoring).
        val effectiveCycle = if (!patientChanged && cleanCycle.isBlank() && !prevCycleId.isNullOrBlank()) {
            prevCycleId
        } else {
            cleanCycle
        }
        val cycleChanged = !patientChanged && prevCycleId != null && effectiveCycle.isNotBlank() && prevCycleId != effectiveCycle
        if (patientChanged) {
            clearAllLocked(context, p)
        } else if (cycleChanged) {
            // HR-03A (§4 / G-04): Cycle transition for the SAME patient.
            // NEVER re-tag old Cycle N rows with Cycle N+1, and NEVER silently delete telemetry.
            // Quarantine any pending legacy rows with NULL medical_cycle_id so they cannot leak into Cycle N+1,
            // while leaving reliably-tagged Cycle N rows intact to archive into Cycle N!
            quarantineUnknownCyclePendingRowsLocked(context, newHash, reason = "cycle_transition_unknown_legacy")
            p.edit()
                .remove(KEY_LAST_DIRECTIVE_SIG)
                .remove(KEY_PENDING_DIRECTIVE_CMD_ID)
                .remove(KEY_PENDING_DIRECTIVE_SIG)
                .remove(KEY_LAST_DIRECTIVE_ACK_STATUS)
                .remove(KEY_ACTIVE_WORKOUT_REQ_ID)
                .remove(KEY_WORKOUT_SESSION_META_JSON)
                .remove(KEY_WORKOUT_FINISH_MAP_JSON)
                .remove(KEY_WORKOUT_SESSION_META_ENC)
                .remove(KEY_WORKOUT_FINISH_MAP_ENC)
                .remove(KEY_LATEST_SYNCED_SPO2_ENC)
                .remove(KEY_DISPATCHED_SPO2_IDS)
                .apply()
        }
        val sessionJson = JSONObject().apply {
            put("patient_id", cleanPatient)
            put("patient_hash", newHash)
            put("api_base_url", apiBaseUrl.trim().trimEnd('/'))
            put("access_token", accessToken.trim())
            put("cycle_id", effectiveCycle)
        }.toString()
        val enc = WearRelayKeystoreCipher.encrypt(sessionJson, aad = "session:$newHash")
        p.edit()
            .putString(KEY_PATIENT_HASH, newHash)
            .putString(KEY_SESSION_ENC, enc)
            .apply()
        BindRelayResult(
            patientChanged = patientChanged,
            cycleChanged = cycleChanged,
            previousPatientHash = prevHash,
            previousCycleId = prevCycleId,
        )
    }

    fun readSessionBinding(context: Context): WearRelaySessionBinding? = synchronized(lock) {
        readSessionBindingLocked(prefs(context))
    }

    /**
     * TECH-01A: Atomically updates the stored access token in-place after autonomous native
     * JWT refresh for the EXACT same bound patient, preserving cycle binding, queues, and
     * directive signature cache untouched. Never writes refresh tokens into WearRelayStorage.
     */
    fun updateAccessTokenForSameSession(
        context: Context,
        expectedPatientId: String,
        newAccessToken: String,
    ): Boolean = synchronized(lock) {
        val cleanPatient = expectedPatientId.trim()
        val cleanToken = newAccessToken.trim()
        if (cleanPatient.isEmpty() || cleanToken.isEmpty()) return@synchronized false
        val p = prefs(context)
        val current = readSessionBindingLocked(p) ?: return@synchronized false
        if (current.patientId != cleanPatient) return@synchronized false
        if (current.accessToken == cleanToken) return@synchronized true
        val updatedJson = JSONObject().apply {
            put("patient_id", current.patientId)
            put("patient_hash", current.patientHash)
            put("api_base_url", current.apiBaseUrl)
            put("access_token", cleanToken)
            put("cycle_id", current.cycleId)
        }.toString()
        runCatching {
            val enc = WearRelayKeystoreCipher.encrypt(updatedJson, aad = "session:${current.patientHash}")
            p.edit().putString(KEY_SESSION_ENC, enc).commit()
        }.getOrDefault(false)
    }

    /**
     * A-6: Clears only the cached access token on confirmed session revocation so stale tokens
     * are never reused by workers, while preserving durable pending telemetry rows.
     */
    fun clearAccessTokenForSameSession(
        context: Context,
        expectedPatientId: String,
    ): Boolean = synchronized(lock) {
        val cleanPatient = expectedPatientId.trim()
        if (cleanPatient.isEmpty()) return@synchronized false
        val p = prefs(context)
        val current = readSessionBindingLocked(p) ?: return@synchronized false
        if (current.patientId != cleanPatient) return@synchronized false
        if (current.accessToken.isEmpty()) return@synchronized true
        val updatedJson = JSONObject().apply {
            put("patient_id", current.patientId)
            put("patient_hash", current.patientHash)
            put("api_base_url", current.apiBaseUrl)
            put("access_token", "")
            put("cycle_id", current.cycleId)
        }.toString()
        runCatching {
            val enc = WearRelayKeystoreCipher.encrypt(updatedJson, aad = "session:${current.patientHash}")
            p.edit().putString(KEY_SESSION_ENC, enc).commit()
        }.getOrDefault(false)
    }

    private fun readSessionBindingLocked(p: SharedPreferences): WearRelaySessionBinding? {
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return null
        val plain = WearRelayKeystoreCipher.decrypt(p.getString(KEY_SESSION_ENC, null), aad = "session:$hash")
            ?: return null
        return try {
            val obj = JSONObject(plain)
            val patId = obj.optString("patient_id", "").trim()
            if (patId.isEmpty() || WearRelayKeystoreCipher.sha256Hex16(patId) != hash) return null
            WearRelaySessionBinding(
                patientId = patId,
                patientHash = hash,
                apiBaseUrl = obj.optString("api_base_url", "").trim(),
                accessToken = obj.optString("access_token", "").trim(),
                cycleId = obj.optString("cycle_id", "").trim(),
            )
        } catch (_: Throwable) {
            null
        }
    }

    private fun quarantineUnknownCyclePendingRowsLocked(
        context: Context,
        patientHash: String,
        reason: String,
    ): Int {
        val db = writableDbLocked(context)
        val cv = ContentValues().apply { put("upload_state", STATE_QUARANTINED_UNKNOWN_CYCLE) }
        val updated = db.update(
            "wear_relay_batches",
            cv,
            "patient_hash = ? AND upload_state = ? AND (medical_cycle_id IS NULL OR TRIM(medical_cycle_id) = '')",
            arrayOf(patientHash, STATE_PENDING_UPLOAD),
        )
        if (updated > 0) {
            Log.w(TAG, "Quarantined $updated legacy Phone relay batch rows with unknown medical_cycle_id ($reason)")
        }
        return updated
    }

    fun clearPatientRelay(context: Context) = synchronized(lock) {
        clearAllLocked(context, prefs(context))
    }

    private fun clearAllLocked(context: Context, p: SharedPreferences) {
        peekedRowIdsByToken.clear()
        // HR-03A (HIGH-1): Preserve monotonic KEY_CMD_SEQ across logouts/patient switches
        // so Watch never rejects subsequent re-login commands with REJECT_STALE_SEQ.
        val preservedCmdSeq = p.getLong(KEY_CMD_SEQ, 0L)
        p.edit().clear().apply()
        if (preservedCmdSeq > 0L) {
            p.edit().putLong(KEY_CMD_SEQ, preservedCmdSeq).apply()
        }
        runCatching {
            val db = writableDbLocked(context)
            db.beginTransaction()
            try {
                db.delete("wear_relay_batches", null, null)
                db.delete("wear_relay_seen_ids", null, null)
                db.setTransactionSuccessful()
            } finally {
                db.endTransaction()
            }
        }
    }

    fun nextCommandSeq(context: Context): Long = synchronized(lock) {
        val p = prefs(context)
        // HR-03A (HIGH-1): Anchor monotonic sequence with epoch-second floor so even after a
        // full Phone app reinstall, new command_seq values stay strictly greater than older
        // persisted Watch `lastAppliedSeq` values.
        val epochSecFloor = System.currentTimeMillis() / 1000L
        val next = maxOf(p.getLong(KEY_CMD_SEQ, 0L) + 1L, epochSecFloor)
        p.edit().putLong(KEY_CMD_SEQ, next).apply()
        next
    }

    /**
     * Appends deduplicated telemetry records from a verified Watch batch into the compact
     * encrypted SQLite store as `pending_upload`.
     * Returns the count of newly accepted records (or -1 if patient hash mismatched).
     */
    fun appendIncomingBatch(
        context: Context,
        batchPatientHash: String,
        watchModel: String,
        sdkVersion: String,
        sentAtUtcMs: Long,
        receivedAtUtcMs: Long,
        records: List<JSONObject>,
        batchId: String = "",
        batchDeliveryMode: String? = null,
        monitoringMode: String? = null,
        plannedCadenceSeconds: Int? = null,
        activeSessionId: String? = null,
        scheduledFlushAtUtcMs: Long? = null,
        actualFlushAtUtcMs: Long? = null,
        schedulerDelayMs: Long? = null,
        sdkCallbackDelayMs: Long? = null,
        sdkFlushCompletedDelayMs: Long? = null,
        flushCycleId: String? = null,
        sdkCallbackCount: Int? = null,
        watchQueueDegradation: JSONObject? = null,
        watchPipelineCounters: JSONObject? = null,
        watchSchedulerDiagnostics: JSONObject? = null,
        batchMedicalCycleId: String? = null,
    ): Int = synchronized(lock) {
        val p = prefs(context)
        val boundHash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return -1
        if (batchPatientHash.isBlank() || batchPatientHash != boundHash) {
            return -1
        }

        val db = writableDbLocked(context)
        val watchToPhoneDelayMs = (receivedAtUtcMs - sentAtUtcMs).coerceAtLeast(0L)
        val cleanActiveSession = sanitizeRelayNullableString(activeSessionId)
        val cleanFlushCycleId = sanitizeRelayNullableString(flushCycleId)
        val accepted = mutableListOf<JSONObject>()

        for (rec in records) {
            val recId = rec.optNonNullString("record_id") ?: continue
            if (isRecordSeenLocked(db, boundHash, recId)) continue
            val recActiveSession = rec.optNonNullString("active_session_id") ?: cleanActiveSession
            val recFlushCycleId = rec.optNonNullString("flush_cycle_id") ?: cleanFlushCycleId
            val enriched = JSONObject(rec.toString()).apply {
                remove("active_session_id")
                if (recActiveSession != null) put("active_session_id", recActiveSession)
                if (recFlushCycleId != null) put("flush_cycle_id", recFlushCycleId)
                if (batchId.isNotBlank() && optNonNullString("batch_id") == null) put("batch_id", batchId)
                sanitizeRelayNullableString(batchDeliveryMode)?.let { put("batch_delivery_mode", it) }
                sanitizeRelayNullableString(monitoringMode)?.let {
                    if (optNonNullString("monitoring_mode") == null) put("monitoring_mode", it)
                }
                if (plannedCadenceSeconds != null && !has("planned_cadence_seconds")) {
                    put("planned_cadence_seconds", plannedCadenceSeconds)
                }
                if (scheduledFlushAtUtcMs != null) put("scheduled_flush_at_utc_ms", scheduledFlushAtUtcMs)
                if (actualFlushAtUtcMs != null) put("actual_flush_at_utc_ms", actualFlushAtUtcMs)
                if (schedulerDelayMs != null) put("scheduler_delay_ms", schedulerDelayMs)
                if (sdkCallbackDelayMs != null) put("sdk_callback_delay_ms", sdkCallbackDelayMs)
                if (sdkFlushCompletedDelayMs != null) put("sdk_flush_completed_delay_ms", sdkFlushCompletedDelayMs)
                if (sdkCallbackCount != null && sdkCallbackCount > 0) put("sdk_callback_count", sdkCallbackCount)
                if (watchSchedulerDiagnostics != null) {
                    watchSchedulerDiagnostics.optNonNullString("trigger_source")?.let {
                        put("scheduler_trigger_source", it)
                    }
                    if (watchSchedulerDiagnostics.has("screen_interactive_at_trigger") &&
                        !watchSchedulerDiagnostics.isNull("screen_interactive_at_trigger")
                    ) {
                        put(
                            "screen_interactive_at_flush_trigger",
                            watchSchedulerDiagnostics.optBoolean("screen_interactive_at_trigger"),
                        )
                    }
                    if (watchSchedulerDiagnostics.has("watch_battery_pct") &&
                        !watchSchedulerDiagnostics.isNull("watch_battery_pct")
                    ) {
                        put("watch_battery_pct", watchSchedulerDiagnostics.optInt("watch_battery_pct"))
                    }
                    if (watchSchedulerDiagnostics.has("last_wakelock_held_ms") &&
                        !watchSchedulerDiagnostics.isNull("last_wakelock_held_ms")
                    ) {
                        put("flush_wakelock_held_ms", watchSchedulerDiagnostics.optLong("last_wakelock_held_ms"))
                    }
                }
                put("received_at_utc_ms", receivedAtUtcMs)
                put("sent_at_utc_ms", sentAtUtcMs)
                put("watch_to_phone_delay_ms", watchToPhoneDelayMs)
                put("watch_model", watchModel.ifBlank { optString("watch_model", "") })
                put("sdk_version", sdkVersion)
                val measMs = optLong("measured_at_utc_ms", 0L)
                if (measMs > 0L) {
                    put("delivery_latency_ms", (receivedAtUtcMs - measMs).coerceAtLeast(0L))
                }
                put("uploaded_in_bg", false)
            }
            accepted.add(enriched)
        }

        // Always merge Watch-reported degradation & counters even if batch was deduplicated
        if (watchQueueDegradation != null) {
            mergeIncomingDegradationLocked(p, watchQueueDegradation)
        }
        if (watchPipelineCounters != null) {
            mergeWatchPipelineCountersLocked(p, watchPipelineCounters)
        }
        if (watchSchedulerDiagnostics != null) {
            updatePhoneDiagnosticsLocked(p) { diag ->
                diag.put("scheduler_diagnostics", watchSchedulerDiagnostics)
                diag.put("scheduler_degraded", watchSchedulerDiagnostics.optBoolean("scheduler_degraded", false))
                watchSchedulerDiagnostics.optNonNullString("scheduler_degradation_reason")?.let {
                    diag.put("scheduler_degradation_reason", it)
                } ?: diag.remove("scheduler_degradation_reason")
            }
        }

        if (accepted.isEmpty()) {
            return 0
        }

        val minTs = accepted.minOf { it.optLong("measured_at_utc_ms", receivedAtUtcMs) }
        val maxTs = accepted.maxOf { it.optLong("measured_at_utc_ms", receivedAtUtcMs) }
        val effectiveBatchId = batchId.ifBlank { "relay_${receivedAtUtcMs}_${accepted.size}" }
        // HR-03A (§4 / G-04): Preserve Watch-provided medical_cycle_id verbatim.
        // If legacy Watch omitted medical_cycle_id:
        // - For fresh live/scheduled_batch packets (not offline delayed_batch), bind current session.cycleId if non-blank.
        // - For offline delayed_batch with NO Watch medical_cycle_id, keep NULL (quarantined rather than mis-attributed!).
        val explicitWatchCycleId = sanitizeRelayNullableString(batchMedicalCycleId)
            ?: accepted.firstNotNullOfOrNull { it.optNonNullString("medical_cycle_id") }
        val isOfflineDelayedLegacy = explicitWatchCycleId == null &&
            (batchDeliveryMode == "delayed_batch" || accepted.all { it.optString("delivery_mode") == "delayed_batch" })
        val resolvedMedicalCycleId = explicitWatchCycleId
            ?: if (!isOfflineDelayedLegacy) readSessionBindingLocked(p)?.cycleId?.ifBlank { null } else null
        val initialUploadState = if (isOfflineDelayedLegacy) STATE_QUARANTINED_UNKNOWN_CYCLE else STATE_PENDING_UPLOAD
        if (isOfflineDelayedLegacy) {
            Log.w(
                TAG,
                "Quarantining offline legacy Watch batch $effectiveBatchId (${accepted.size} records) with unknown medical_cycle_id (never re-assigned to current cycle)",
            )
        }
        val arr = JSONArray()
        accepted.forEach { arr.put(it) }
        val payloadEnc = WearRelayKeystoreCipher.encryptCompressed(
            plaintext = arr.toString(),
            aad = "batch:$boundHash:$effectiveBatchId",
        )

        var committedEviction: PhoneEvictionSummary? = null
        try {
            val usableBytes = runCatching { context.applicationContext.filesDir.usableSpace }.getOrDefault(Long.MAX_VALUE)
            val lowDisk = usableBytes < MIN_FREE_DISK_BYTES

            db.beginTransaction()
            try {
                val pendingBeforeInsert = getPendingUploadCountLocked(db, boundHash)
                val batchCv = ContentValues().apply {
                    put("batch_id", effectiveBatchId)
                    put("patient_hash", boundHash)
                    put("min_measured_at_utc_ms", minTs)
                    put("max_measured_at_utc_ms", maxTs)
                    put("record_count", accepted.size)
                    put("payload_enc", payloadEnc)
                    put("upload_state", initialUploadState)
                    put("flutter_consumed", 0)
                    put("created_at_utc_ms", receivedAtUtcMs)
                    if (resolvedMedicalCycleId != null) put("medical_cycle_id", resolvedMedicalCycleId) else putNull("medical_cycle_id")
                }
                db.insertOrThrow("wear_relay_batches", null, batchCv)

                for (rec in accepted) {
                    val recId = rec.optString("record_id")
                    val seenCv = ContentValues().apply {
                        put("record_id", recId)
                        put("patient_hash", boundHash)
                        put("seen_at_utc_ms", receivedAtUtcMs)
                    }
                    db.insertWithOnConflict("wear_relay_seen_ids", null, seenCv, SQLiteDatabase.CONFLICT_IGNORE)
                }

                val effectiveCap = if (lowDisk) {
                    minOf(MAX_PENDING_UPLOAD_RECORDS, pendingBeforeInsert)
                } else {
                    MAX_PENDING_UPLOAD_RECORDS
                }
                val capReason = if (lowDisk) "phone_low_disk_space" else "phone_queue_capacity_exhausted"
                committedEviction = enforcePhoneCapacityInTxLocked(
                    db = db,
                    patientHash = boundHash,
                    maxCap = effectiveCap,
                    reason = capReason,
                )
                pruneSeenIdsLocked(db)
                db.setTransactionSuccessful()
            } finally {
                db.endTransaction()
            }
        } catch (full: SQLiteFullException) {
            // Transaction rolled back cleanly -> zero double-loss; explicitly record incoming loss.
            committedEviction = null
            Log.e(TAG, "Phone SQLite storage full while persisting ${accepted.size} records", full)
            recordExplicitPhoneOverflowLocked(
                p = p,
                lostCount = accepted.size.toLong(),
                gapFromUtcMs = minTs,
                gapToUtcMs = maxTs,
                reason = "phone_disk_full",
                source = "phone_relay_queue",
            )
            return 0
        }

        // Persist SharedPreferences degradation & counters strictly AFTER SQLite commit!
        committedEviction?.let { ev ->
            recordExplicitPhoneOverflowLocked(
                p = p,
                lostCount = ev.lostCount,
                gapFromUtcMs = ev.gapFromUtcMs,
                gapToUtcMs = ev.gapToUtcMs,
                reason = ev.reason,
                source = "phone_relay_queue",
            )
            Log.w(
                TAG,
                "EXPLICIT PHONE RELAY OVERFLOW (${ev.reason}): evicted=${ev.lostCount} gap=[${ev.gapFromUtcMs}..${ev.gapToUtcMs}]",
            )
        }

        updatePhoneDiagnosticsLocked(p) { diag ->
            diag.put("phone_queued", diag.optLong("phone_queued", 0L) + accepted.size)
        }
        p.edit()
            .putLong(KEY_LAST_TELEMETRY_MS, receivedAtUtcMs)
            .putString(KEY_LAST_WATCH_MODEL, watchModel)
            .apply()
        accepted.size
    }

    /**
     * Returns ordered batches waiting to be uploaded to Backend by `WearBackgroundUploadWorker`.
     * Any permanently undecryptable/corrupted row is quarantined out of `pending_upload` with
     * explicit degradation gap metadata so it never leaks capacity indefinitely.
     */
    fun getPendingBackgroundUploadBatches(context: Context): List<RelayPendingBatch> = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return emptyList()
        val db = writableDbLocked(context)
        val out = mutableListOf<RelayPendingBatch>()
        val corruptRows = mutableListOf<Triple<Long, Int, Pair<Long, Long>>>()
        db.rawQuery(
            """
            SELECT row_id, batch_id, payload_enc, record_count, min_measured_at_utc_ms, max_measured_at_utc_ms, medical_cycle_id
            FROM wear_relay_batches
            WHERE patient_hash = ? AND upload_state = ?
            ORDER BY min_measured_at_utc_ms ASC, row_id ASC
            """.trimIndent(),
            arrayOf(hash, STATE_PENDING_UPLOAD),
        ).use { c ->
            while (c.moveToNext()) {
                val rowId = c.getLong(0)
                val batchId = c.getString(1)
                val enc = c.getString(2)
                val recCount = c.getInt(3)
                val minMs = c.getLong(4)
                val maxMs = c.getLong(5)
                val medCycleId = if (c.isNull(6)) null else sanitizeRelayNullableString(c.getString(6))
                val recs = decryptBatchRecords(enc, hash, batchId)
                if (recs.isNotEmpty()) {
                    out.add(
                        RelayPendingBatch(
                            rowId = rowId,
                            batchId = batchId,
                            records = recs,
                            medicalCycleId = medCycleId,
                        )
                    )
                } else {
                    corruptRows.add(Triple(rowId, recCount.coerceAtLeast(1), minMs to maxMs))
                }
            }
        }
        if (corruptRows.isNotEmpty()) {
            var lostCount = 0L
            var gapFrom: Long? = null
            var gapTo: Long? = null
            db.beginTransaction()
            try {
                for ((rowId, cnt, span) in corruptRows) {
                    db.delete("wear_relay_batches", "row_id = ?", arrayOf(rowId.toString()))
                    lostCount += cnt
                    gapFrom = if (gapFrom == null) span.first else minOf(gapFrom!!, span.first)
                    gapTo = if (gapTo == null) span.second else maxOf(gapTo!!, span.second)
                }
                db.setTransactionSuccessful()
            } finally {
                db.endTransaction()
            }
            recordExplicitPhoneOverflowLocked(
                p = p,
                lostCount = lostCount,
                gapFromUtcMs = gapFrom,
                gapToUtcMs = gapTo,
                reason = "phone_relay_decrypt_failed",
                source = "phone_relay_queue",
            )
            Log.e(
                TAG,
                "Quarantined ${corruptRows.size} undecryptable Phone relay batch rows (lost=$lostCount, gap=[$gapFrom..$gapTo])",
            )
        }
        out
    }

    /**
     * Backward-compatible flat record accessor for checking pending background uploads.
     */
    fun getPendingBackgroundUploadRecords(context: Context): List<JSONObject> =
        getPendingBackgroundUploadBatches(context).flatMap { it.records }

    /**
     * Atomically marks uploaded batch rows after Backend HTTP 2xx confirmation (or non-retryable 4xx),
     * records `sent` / `acknowledged` / `persisted` counters, and prunes only excess already-uploaded
     * UI-cache rows (NEVER touching `pending_upload` rows).
     */
    fun markBatchRowsUploaded(
        context: Context,
        rowIds: Collection<Long>,
        sentRecordCount: Int,
        backendRecordedCount: Int,
        backendDeduplicatedCount: Int,
        permanentFailure: Boolean = false,
        reportedOverflowCount: Long = 0L,
    ) = synchronized(lock) {
        if (rowIds.isEmpty()) return
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return
        val db = writableDbLocked(context)
        val targetState = if (permanentFailure) STATE_FAILED_PERMANENT else STATE_UPLOADED

        var transitionedRows = 0
        db.beginTransaction()
        try {
            val cv = ContentValues().apply {
                put("upload_state", targetState)
                if (permanentFailure) put("flutter_consumed", 1)
            }
            for (chunk in rowIds.chunked(200)) {
                val placeholders = chunk.joinToString(",") { "?" }
                val args = arrayOf(hash, STATE_PENDING_UPLOAD) + chunk.map { it.toString() }.toTypedArray()
                transitionedRows += db.update(
                    "wear_relay_batches",
                    cv,
                    "patient_hash = ? AND upload_state = ? AND row_id IN ($placeholders)",
                    args,
                )
            }
            // Delete permanently failed rows and already-consumed uploaded rows
            db.delete(
                "wear_relay_batches",
                "patient_hash = ? AND ((upload_state = ? AND flutter_consumed = 1) OR upload_state = ?)",
                arrayOf(hash, STATE_UPLOADED, STATE_FAILED_PERMANENT),
            )
            pruneExcessUploadedUiCacheLocked(db, hash)
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }

        // B-2: Increment upload counters ONLY when rows actually transitioned out of STATE_PENDING_UPLOAD
        // (guards against double-counted diagnostics even across unexpected process restarts).
        if (!permanentFailure && transitionedRows > 0) {
            val persisted = (backendRecordedCount + backendDeduplicatedCount).coerceAtLeast(0)
            updatePhoneDiagnosticsLocked(p) { diag ->
                diag.put("phone_sent", diag.optLong("phone_sent", 0L) + sentRecordCount.coerceAtLeast(0))
                diag.put("phone_acknowledged", diag.optLong("phone_acknowledged", 0L) + sentRecordCount.coerceAtLeast(0))
                diag.put("persisted", diag.optLong("persisted", 0L) + persisted)
                diag.put("backend_recorded", diag.optLong("backend_recorded", 0L) + backendRecordedCount.coerceAtLeast(0))
                diag.put("backend_deduplicated", diag.optLong("backend_deduplicated", 0L) + backendDeduplicatedCount.coerceAtLeast(0))
            }
            if (reportedOverflowCount > 0L) {
                subtractReportedOverflowLocked(p, reportedOverflowCount)
            }
        }
    }

    /**
     * HR-03A (§4 / §5): Non-destructively quarantines batch rows (unknown legacy cycle or HTTP 422
     * NEO temporal boundary violation) so they are NEVER re-tagged to another cycle and NEVER deleted
     * without explicit owner permission.
     */
    fun quarantineBatchRows(
        context: Context,
        rowIds: Collection<Long>,
        cycleBoundaryViolation: Boolean = false,
    ) = synchronized(lock) {
        if (rowIds.isEmpty()) return
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return
        val db = writableDbLocked(context)
        val state = if (cycleBoundaryViolation) STATE_QUARANTINED_CYCLE_BOUNDARY else STATE_QUARANTINED_UNKNOWN_CYCLE
        db.beginTransaction()
        try {
            val cv = ContentValues().apply { put("upload_state", state) }
            for (chunk in rowIds.chunked(200)) {
                val placeholders = chunk.joinToString(",") { "?" }
                val args = arrayOf(hash) + chunk.map { it.toString() }.toTypedArray()
                db.update(
                    "wear_relay_batches",
                    cv,
                    "patient_hash = ? AND row_id IN ($placeholders)",
                    args,
                )
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
    }

    /**
     * Two-phase non-destructive peek for Flutter `WearSensorSyncService` (HR-02A Single Owner):
     * Returns ONLY records ALREADY confirmed by Backend (`upload_state = 'uploaded'`,
     * `flutter_consumed = 0`) annotated with `uploaded_in_bg = true` & `persisted_on_backend = true`,
     * PLUS (HR-03A G-12) pre-cycle on-demand SpO2 spot measurements when `session.cycleId` is blank
     * so on-demand SpO2 is never trapped in `pending_upload`.
     */
    fun peekRecordsForPatient(context: Context, patientId: String): WearRelayBufferSnapshot = synchronized(lock) {
        val p = prefs(context)
        val boundHash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() }
        val reqHash = WearRelayKeystoreCipher.sha256Hex16(patientId.trim())
        if (boundHash == null || boundHash != reqHash) {
            return WearRelayBufferSnapshot(0, emptyList(), emptyList())
        }
        val sessionCycleBlank = readSessionBindingLocked(p)?.cycleId.isNullOrBlank()
        val db = readableDbLocked(context)
        val records = mutableListOf<JSONObject>()
        val peekedRowIds = mutableListOf<Long>()
        val querySql = if (sessionCycleBlank) {
            """
            SELECT row_id, batch_id, payload_enc, upload_state
            FROM wear_relay_batches
            WHERE patient_hash = ? AND upload_state IN (?, ?) AND flutter_consumed = 0
            ORDER BY min_measured_at_utc_ms ASC, row_id ASC
            """.trimIndent()
        } else {
            """
            SELECT row_id, batch_id, payload_enc, upload_state
            FROM wear_relay_batches
            WHERE patient_hash = ? AND upload_state = ? AND flutter_consumed = 0
            ORDER BY min_measured_at_utc_ms ASC, row_id ASC
            """.trimIndent()
        }
        val queryArgs = if (sessionCycleBlank) {
            arrayOf(boundHash, STATE_UPLOADED, STATE_PENDING_UPLOAD)
        } else {
            arrayOf(boundHash, STATE_UPLOADED)
        }
        db.rawQuery(querySql, queryArgs).use { c ->
            while (c.moveToNext()) {
                val rowId = c.getLong(0)
                val batchId = c.getString(1)
                val enc = c.getString(2)
                val rowState = c.getString(3)
                val decrypted = decryptBatchRecords(enc, boundHash, batchId)
                if (decrypted.isEmpty()) continue
                if (rowState == STATE_PENDING_UPLOAD) {
                    // HR-03A (G-12): Surface pre-cycle on-demand SpO2 readings ONLY (never unsynced HR)
                    val spo2Only = decrypted.filter { it.optString("metric_type") == "spo2" }
                    if (spo2Only.isNotEmpty()) {
                        peekedRowIds.add(rowId)
                        for (rec in spo2Only) {
                            rec.put("uploaded_in_bg", false)
                            rec.put("persisted_on_backend", false)
                            records.add(rec)
                        }
                    }
                } else {
                    peekedRowIds.add(rowId)
                    for (rec in decrypted) {
                        rec.put("uploaded_in_bg", true)
                        rec.put("persisted_on_backend", true)
                        records.add(rec)
                    }
                }
            }
        }
        if (peekedRowIds.isEmpty()) {
            return WearRelayBufferSnapshot(0, emptyList(), emptyList())
        }
        nextPeekTokenSeq = if (nextPeekTokenSeq >= Int.MAX_VALUE - 1) 1 else nextPeekTokenSeq + 1
        val token = nextPeekTokenSeq
        peekedRowIdsByToken[token] = peekedRowIds.toList()
        while (peekedRowIdsByToken.size > 16) {
            val oldestKey = peekedRowIdsByToken.keys.firstOrNull() ?: break
            peekedRowIdsByToken.remove(oldestKey)
        }
        WearRelayBufferSnapshot(token, records, peekedRowIds.toList())
    }

    /**
     * Atomically acknowledges ONLY the exact `row_id`s returned by [peekRecordsForPatient]
     * (`WHERE row_id IN (...)`), deleting them cleanly without EVER touching `pending_upload`
     * batches or concurrently uploaded lower-`row_id` batches that Flutter has not peeked yet.
     */
    fun acknowledgeRecordsForPatient(
        context: Context,
        patientId: String,
        snapshotSeq: Int,
        explicitRowIds: Collection<Long>? = null,
    ): Boolean = synchronized(lock) {
        val p = prefs(context)
        val boundHash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return false
        val reqHash = WearRelayKeystoreCipher.sha256Hex16(patientId.trim())
        if (boundHash != reqHash) return false

        val tokenRowIds = peekedRowIdsByToken.remove(snapshotSeq)
        val targetRowIds = when {
            !explicitRowIds.isNullOrEmpty() -> explicitRowIds.toList()
            !tokenRowIds.isNullOrEmpty() -> tokenRowIds
            else -> return false
        }

        val db = writableDbLocked(context)
        db.beginTransaction()
        try {
            val cv = ContentValues().apply { put("flutter_consumed", 1) }
            for (chunk in targetRowIds.chunked(200)) {
                val placeholders = chunk.joinToString(",") { "?" }
                val args = arrayOf(boundHash, STATE_UPLOADED) + chunk.map { it.toString() }.toTypedArray()
                db.update(
                    "wear_relay_batches",
                    cv,
                    "patient_hash = ? AND upload_state IN (?, ?) AND row_id IN ($placeholders)",
                    arrayOf(boundHash, STATE_UPLOADED, STATE_PENDING_UPLOAD) + chunk.map { it.toString() }.toTypedArray(),
                )
            }
            // Only delete already-uploaded UI cache rows; preserve unconfirmed pending_upload rows (HR-03A §5)
            db.delete(
                "wear_relay_batches",
                "patient_hash = ? AND upload_state = ? AND flutter_consumed = 1",
                arrayOf(boundHash, STATE_UPLOADED),
            )
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
        true
    }

    fun getPipelineDiagnosticsJson(context: Context): JSONObject = synchronized(lock) {
        val p = prefs(context)
        val diag = loadJsonObjectLocked(p, KEY_DIAGNOSTICS_JSON)
        val deg = loadJsonObjectLocked(p, KEY_DEGRADATION_JSON)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() }
        val pendingUpload = if (hash != null) getPendingUploadCountLocked(readableDbLocked(context), hash) else 0
        val quarantinedUnknown = if (hash != null) {
            readableDbLocked(context).rawQuery(
                "SELECT COALESCE(SUM(record_count), 0) FROM wear_relay_batches WHERE patient_hash = ? AND upload_state = ?",
                arrayOf(hash, STATE_QUARANTINED_UNKNOWN_CYCLE),
            ).use { c -> if (c.moveToFirst()) c.getInt(0) else 0 }
        } else {
            0
        }
        val quarantinedBoundary = if (hash != null) {
            readableDbLocked(context).rawQuery(
                "SELECT COALESCE(SUM(record_count), 0) FROM wear_relay_batches WHERE patient_hash = ? AND upload_state = ?",
                arrayOf(hash, STATE_QUARANTINED_CYCLE_BOUNDARY),
            ).use { c -> if (c.moveToFirst()) c.getInt(0) else 0 }
        } else {
            0
        }
        val schedDegraded = diag.optBoolean("scheduler_degraded", false)
        JSONObject(diag.toString()).apply {
            put("pending_background_upload_count", pendingUpload)
            put("quarantined_unknown_cycle_count", quarantinedUnknown)
            put("quarantined_cycle_boundary_count", quarantinedBoundary)
            put("monitoring_degraded", deg.optBoolean("monitoring_degraded", false) || schedDegraded)
            put("overflow", diag.optLong("watch_overflow", 0L) + deg.optLong("phone_total_overflow_count", 0L))
            if (deg.optBoolean("monitoring_degraded", false)) {
                put("queue_degradation", deg)
            }
        }
    }

    fun getDegradationStateJson(context: Context): JSONObject = synchronized(lock) {
        loadJsonObjectLocked(prefs(context), KEY_DEGRADATION_JSON)
    }

    fun getUnreportedOverflowSnapshot(context: Context): Long = synchronized(lock) {
        val deg = loadJsonObjectLocked(prefs(context), KEY_DEGRADATION_JSON)
        deg.optLong("unreported_overflow_count", 0L).coerceAtLeast(0L)
    }

    fun hasUnreportedDegradation(context: Context): Boolean = getUnreportedOverflowSnapshot(context) > 0L

    fun getPendingBackgroundUploadCount(context: Context): Int = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return 0
        getPendingUploadCountLocked(readableDbLocked(context), hash)
    }

    fun recordIncomingAck(context: Context, ackJson: JSONObject) = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return
        val ackPatHash = ackJson.optString("patient_hash", "").trim()
        val cmdType = ackJson.optString("command_type", "").trim()
        val allowBlankHash = cmdType == "PING_STATUS" || cmdType == "RESET_PATIENT_BINDING"
        if ((!allowBlankHash && ackPatHash.isBlank()) || (ackPatHash.isNotBlank() && ackPatHash != hash)) return
        val existing = loadAcksLocked(p, hash)
        existing.add(ackJson)
        while (existing.size > MAX_ACKS) {
            existing.removeAt(0)
        }
        val arr = JSONArray()
        existing.forEach { arr.put(it) }
        val enc = WearRelayKeystoreCipher.encrypt(arr.toString(), aad = "acks:$hash")
        p.edit().putString(KEY_ACKS_ENC, enc).apply()
    }

    fun getRecentAcks(context: Context): List<JSONObject> = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return emptyList()
        loadAcksLocked(p, hash)
    }

    fun getLastTelemetryReceivedMs(context: Context): Long = synchronized(lock) {
        prefs(context).getLong(KEY_LAST_TELEMETRY_MS, 0L)
    }

    fun getLastWatchModel(context: Context): String? = synchronized(lock) {
        prefs(context).getString(KEY_LAST_WATCH_MODEL, null)?.takeIf { it.isNotBlank() }
    }

    fun getBufferedRecordCount(context: Context): Int = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return 0
        val db = readableDbLocked(context)
        db.rawQuery(
            "SELECT COALESCE(SUM(record_count), 0) FROM wear_relay_batches WHERE patient_hash = ?",
            arrayOf(hash),
        ).use { c -> if (c.moveToFirst()) c.getInt(0) else 0 }
    }

    // --- S4-C Patient-scoped scenario & interactive workout confirmation state ---

    fun getLastAppliedDirectiveSignature(context: Context): String? = synchronized(lock) {
        prefs(context).getString(KEY_LAST_DIRECTIVE_SIG, null)
    }

    fun setLastAppliedDirectiveSignature(context: Context, sig: String) = synchronized(lock) {
        prefs(context).edit()
            .putString(KEY_LAST_DIRECTIVE_SIG, sig)
            .remove(KEY_PENDING_DIRECTIVE_CMD_ID)
            .remove(KEY_PENDING_DIRECTIVE_SIG)
            .apply()
    }

    fun clearLastAppliedDirectiveSignature(context: Context) = synchronized(lock) {
        prefs(context).edit()
            .remove(KEY_LAST_DIRECTIVE_SIG)
            .remove(KEY_PENDING_DIRECTIVE_CMD_ID)
            .remove(KEY_PENDING_DIRECTIVE_SIG)
            .apply()
    }

    fun recordPendingDirectiveCommand(
        context: Context,
        commandId: String?,
        signature: String,
    ) = synchronized(lock) {
        val p = prefs(context)
        val current = DirectiveDeliveryState(
            confirmedSignature = p.getString(KEY_LAST_DIRECTIVE_SIG, null),
            pendingCommandId = p.getString(KEY_PENDING_DIRECTIVE_CMD_ID, null),
            pendingSignature = p.getString(KEY_PENDING_DIRECTIVE_SIG, null),
            lastAckStatus = p.getString(KEY_LAST_DIRECTIVE_ACK_STATUS, null),
        )
        val next = current.onDispatched(commandId = commandId, signature = signature)
        p.edit().apply {
            if (next.confirmedSignature != null) putString(KEY_LAST_DIRECTIVE_SIG, next.confirmedSignature)
            else remove(KEY_LAST_DIRECTIVE_SIG)
            if (next.pendingCommandId != null) putString(KEY_PENDING_DIRECTIVE_CMD_ID, next.pendingCommandId)
            else remove(KEY_PENDING_DIRECTIVE_CMD_ID)
            if (next.pendingSignature != null) putString(KEY_PENDING_DIRECTIVE_SIG, next.pendingSignature)
            else remove(KEY_PENDING_DIRECTIVE_SIG)
        }.apply()
    }

    fun reconcileDirectiveAck(
        context: Context,
        commandId: String,
        commandType: String,
        status: String,
    ): DirectiveDeliveryState = synchronized(lock) {
        val p = prefs(context)
        val current = DirectiveDeliveryState(
            confirmedSignature = p.getString(KEY_LAST_DIRECTIVE_SIG, null),
            pendingCommandId = p.getString(KEY_PENDING_DIRECTIVE_CMD_ID, null),
            pendingSignature = p.getString(KEY_PENDING_DIRECTIVE_SIG, null),
            lastAckStatus = p.getString(KEY_LAST_DIRECTIVE_ACK_STATUS, null),
        )
        val next = current.onWatchAck(
            commandId = commandId,
            commandType = commandType,
            status = status,
        )
        p.edit().apply {
            if (next.confirmedSignature != null) putString(KEY_LAST_DIRECTIVE_SIG, next.confirmedSignature)
            else remove(KEY_LAST_DIRECTIVE_SIG)
            if (next.pendingCommandId != null) putString(KEY_PENDING_DIRECTIVE_CMD_ID, next.pendingCommandId)
            else remove(KEY_PENDING_DIRECTIVE_CMD_ID)
            if (next.pendingSignature != null) putString(KEY_PENDING_DIRECTIVE_SIG, next.pendingSignature)
            else remove(KEY_PENDING_DIRECTIVE_SIG)
            if (next.lastAckStatus != null) putString(KEY_LAST_DIRECTIVE_ACK_STATUS, next.lastAckStatus)
            else remove(KEY_LAST_DIRECTIVE_ACK_STATUS)
        }.apply()
        next
    }

    fun listPendingRetryWorkoutConfirmations(context: Context): List<JSONObject> = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized emptyList()
        val map = loadWorkoutConfirmMapLocked(p, hash)
        val nowMs = System.currentTimeMillis()
        val out = mutableListOf<JSONObject>()
        val keys = map.keys()
        while (keys.hasNext()) {
            val k = keys.next()
            val rec = map.optJSONObject(k) ?: continue
            val st = rec.optString("local_status", "")
            val exp = rec.optLong("expires_at_utc_ms", 0L)
            if (st in setOf("retry_pending", "submitting", "auth_retry_pending") && (exp <= 0L || nowMs <= exp)) {
                out.add(JSONObject(rec.toString()))
            }
        }
        out
    }

    fun isSpo2RequestDispatched(context: Context, spo2RequestId: String): Boolean = synchronized(lock) {
        val clean = spo2RequestId.trim()
        clean.isNotEmpty() && clean in loadStringListLocked(prefs(context), KEY_DISPATCHED_SPO2_IDS)
    }

    fun markSpo2RequestDispatched(context: Context, spo2RequestId: String) = synchronized(lock) {
        val clean = spo2RequestId.trim()
        if (clean.isEmpty()) return@synchronized
        val p = prefs(context)
        val list = loadStringListLocked(p, KEY_DISPATCHED_SPO2_IDS)
        if (clean !in list) {
            list.add(clean)
            while (list.size > 50) list.removeAt(0)
            p.edit().putString(KEY_DISPATCHED_SPO2_IDS, JSONArray(list).toString()).apply()
        }
    }

    fun isEmergencyEpisodeNotified(context: Context, episodeId: String): Boolean = synchronized(lock) {
        val clean = episodeId.trim()
        clean.isNotEmpty() && clean in loadStringListLocked(prefs(context), KEY_NOTIFIED_EMERGENCY_EP_IDS)
    }

    fun markEmergencyEpisodeNotified(context: Context, episodeId: String) = synchronized(lock) {
        val clean = episodeId.trim()
        if (clean.isEmpty()) return@synchronized
        val p = prefs(context)
        val list = loadStringListLocked(p, KEY_NOTIFIED_EMERGENCY_EP_IDS)
        if (clean !in list) {
            list.add(clean)
            while (list.size > 50) list.removeAt(0)
            p.edit().putString(KEY_NOTIFIED_EMERGENCY_EP_IDS, JSONArray(list).toString()).apply()
        }
    }

    fun getWorkoutConfirmationRecord(context: Context, requestId: String): JSONObject? = synchronized(lock) {
        val clean = requestId.trim()
        if (clean.isEmpty()) return@synchronized null
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized null
        val map = loadWorkoutConfirmMapLocked(p, hash)
        map.optJSONObject(clean)?.let { JSONObject(it.toString()) }
    }

    fun saveWorkoutConfirmationRecord(
        context: Context,
        requestId: String,
        record: JSONObject,
        setActive: Boolean? = null,
    ) = synchronized(lock) {
        val clean = requestId.trim()
        if (clean.isEmpty()) return@synchronized
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized
        val map = loadWorkoutConfirmMapLocked(p, hash)
        map.put(clean, record)
        val keys = mutableListOf<String>()
        val it = map.keys()
        while (it.hasNext()) keys.add(it.next())
        while (keys.size > 20) {
            val oldest = keys.removeAt(0)
            if (oldest != clean) map.remove(oldest)
        }
        val enc = WearRelayKeystoreCipher.encrypt(map.toString(), aad = "wc:$hash")
        val editor = p.edit().putString(KEY_WORKOUT_CONFIRM_MAP_ENC, enc)
        if (setActive == true) {
            editor.putString(KEY_ACTIVE_WORKOUT_REQ_ID, clean)
        } else if (setActive == false && p.getString(KEY_ACTIVE_WORKOUT_REQ_ID, null) == clean) {
            editor.remove(KEY_ACTIVE_WORKOUT_REQ_ID)
        }
        editor.apply()
    }

    fun getActiveWorkoutRequestId(context: Context): String? = synchronized(lock) {
        prefs(context).getString(KEY_ACTIVE_WORKOUT_REQ_ID, null)?.takeIf { it.isNotBlank() }
    }

    fun clearActiveWorkoutRequestId(context: Context) = synchronized(lock) {
        prefs(context).edit().remove(KEY_ACTIVE_WORKOUT_REQ_ID).apply()
    }

    private fun loadEncryptedJsonObjectLocked(
        p: SharedPreferences,
        encKey: String,
        legacyPlainKey: String?,
        aad: String,
    ): JSONObject {
        val enc = p.getString(encKey, null)?.takeIf { it.isNotBlank() }
        if (enc != null) {
            val dec = WearRelayKeystoreCipher.decrypt(enc, aad = aad)
            if (!dec.isNullOrBlank()) {
                return runCatching { JSONObject(dec) }.getOrElse { JSONObject() }
            }
            return JSONObject()
        }
        if (legacyPlainKey != null) {
            val legacyRaw = p.getString(legacyPlainKey, null)?.takeIf { it.isNotBlank() }
            if (legacyRaw != null) {
                val parsed = runCatching { JSONObject(legacyRaw) }.getOrNull()
                if (parsed != null) {
                    val migrated = WearRelayKeystoreCipher.encrypt(parsed.toString(), aad = aad)
                    p.edit()
                        .putString(encKey, migrated)
                        .remove(legacyPlainKey)
                        .apply()
                    return parsed
                }
                p.edit().remove(legacyPlainKey).apply()
            }
        }
        return JSONObject()
    }

    fun getCachedWorkoutSessionMeta(
        context: Context,
        cycleId: String,
        sessionId: String,
    ): JSONObject? = synchronized(lock) {
        val cleanCycle = cycleId.trim()
        val cleanSid = sessionId.trim()
        if (cleanCycle.isEmpty() || cleanSid.isEmpty()) return@synchronized null
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized null
        val obj = loadEncryptedJsonObjectLocked(
            p = p,
            encKey = KEY_WORKOUT_SESSION_META_ENC,
            legacyPlainKey = KEY_WORKOUT_SESSION_META_JSON,
            aad = "wmeta:$hash",
        )
        if (obj.optString("cycle_id", "") == cleanCycle &&
            obj.optString("session_id", "") == cleanSid
        ) {
            JSONObject(obj.toString())
        } else {
            null
        }
    }

    fun saveCachedWorkoutSessionMeta(
        context: Context,
        meta: JSONObject,
    ) = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized
        val enc = WearRelayKeystoreCipher.encrypt(meta.toString(), aad = "wmeta:$hash")
        p.edit()
            .putString(KEY_WORKOUT_SESSION_META_ENC, enc)
            .remove(KEY_WORKOUT_SESSION_META_JSON)
            .apply()
    }

    fun clearCachedWorkoutSessionMeta(context: Context) = synchronized(lock) {
        prefs(context).edit()
            .remove(KEY_WORKOUT_SESSION_META_ENC)
            .remove(KEY_WORKOUT_SESSION_META_JSON)
            .apply()
    }

    fun getWorkoutFinishRecord(context: Context, sessionId: String): JSONObject? = synchronized(lock) {
        val cleanSid = sessionId.trim()
        if (cleanSid.isEmpty()) return@synchronized null
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized null
        val map = loadEncryptedJsonObjectLocked(
            p = p,
            encKey = KEY_WORKOUT_FINISH_MAP_ENC,
            legacyPlainKey = KEY_WORKOUT_FINISH_MAP_JSON,
            aad = "wfin:$hash",
        )
        map.optJSONObject(cleanSid)?.let { JSONObject(it.toString()) }
    }

    fun saveWorkoutFinishRecord(
        context: Context,
        sessionId: String,
        record: JSONObject,
    ) = synchronized(lock) {
        val cleanSid = sessionId.trim()
        if (cleanSid.isEmpty()) return@synchronized
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized
        val map = loadEncryptedJsonObjectLocked(
            p = p,
            encKey = KEY_WORKOUT_FINISH_MAP_ENC,
            legacyPlainKey = KEY_WORKOUT_FINISH_MAP_JSON,
            aad = "wfin:$hash",
        )
        val scopedRecord = JSONObject(record.toString()).apply {
            if (optString("patient_hash", "").isBlank()) {
                put("patient_hash", hash)
            }
        }
        map.put(cleanSid, scopedRecord)
        val keys = mutableListOf<String>()
        val it = map.keys()
        while (it.hasNext()) keys.add(it.next())
        while (keys.size > 20) {
            val oldest = keys.removeAt(0)
            if (oldest != cleanSid) map.remove(oldest)
        }
        val enc = WearRelayKeystoreCipher.encrypt(map.toString(), aad = "wfin:$hash")
        p.edit()
            .putString(KEY_WORKOUT_FINISH_MAP_ENC, enc)
            .remove(KEY_WORKOUT_FINISH_MAP_JSON)
            .apply()
    }

    fun listPendingRetryWorkoutFinishes(context: Context): List<JSONObject> = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized emptyList()
        val activeCycleId = readSessionBindingLocked(p)?.cycleId?.trim().orEmpty()
        val map = loadEncryptedJsonObjectLocked(
            p = p,
            encKey = KEY_WORKOUT_FINISH_MAP_ENC,
            legacyPlainKey = KEY_WORKOUT_FINISH_MAP_JSON,
            aad = "wfin:$hash",
        )
        val out = mutableListOf<JSONObject>()
        val keys = map.keys()
        while (keys.hasNext()) {
            val k = keys.next()
            val rec = map.optJSONObject(k) ?: continue
            val st = rec.optString("local_status", "")
            if (st !in setOf("retry_pending", "submitting", "auth_retry_pending")) continue
            val recHash = rec.optString("patient_hash", "").trim()
            if (recHash.isNotEmpty() && recHash != hash) continue
            val recCycle = rec.optString("cycle_id", "").trim()
            if (activeCycleId.isNotEmpty() && recCycle.isNotEmpty() && recCycle != activeCycleId) continue
            out.add(JSONObject(rec.toString()))
        }
        out
    }

    /**
     * WEAR-UI-01 SpO2 Addendum: Stores the latest valid SpO2 obtained from existing hourly
     * Samsung Health / Health Connect sync (encrypted, scoped strictly by bound patient & cycle).
     * Never overwrites a newer reading with an older one. Returns true iff the stored reading updated.
     */
    fun saveLatestSyncedSpO2(
        context: Context,
        cycleId: String,
        spo2Percent: Int,
        measuredAtUtcMs: Long,
    ): Boolean = synchronized(lock) {
        val cleanCycle = cycleId.trim()
        if (cleanCycle.isEmpty() || spo2Percent !in 50..100 || measuredAtUtcMs <= 0L) {
            return@synchronized false
        }
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized false
        val sessionCycle = readSessionBindingLocked(p)?.cycleId?.trim().orEmpty()
        if (sessionCycle.isNotEmpty() && sessionCycle != cleanCycle) {
            return@synchronized false
        }
        val existing = loadEncryptedJsonObjectLocked(
            p = p,
            encKey = KEY_LATEST_SYNCED_SPO2_ENC,
            legacyPlainKey = null,
            aad = "spo2_ui:$hash",
        )
        val prevCycle = existing.optString("cycle_id", "").trim()
        val prevTs = existing.optLong("measured_at_utc_ms", 0L)
        val prevPct = existing.optInt("spo2_percent", 0)
        if (prevCycle == cleanCycle && prevTs > measuredAtUtcMs) {
            return@synchronized false
        }
        if (prevCycle == cleanCycle && prevTs == measuredAtUtcMs && prevPct == spo2Percent) {
            return@synchronized false
        }
        val payload = JSONObject().apply {
            put("cycle_id", cleanCycle)
            put("spo2_percent", spo2Percent)
            put("measured_at_utc_ms", measuredAtUtcMs)
        }
        val enc = WearRelayKeystoreCipher.encrypt(payload.toString(), aad = "spo2_ui:$hash")
        p.edit().putString(KEY_LATEST_SYNCED_SPO2_ENC, enc).apply()
        true
    }

    fun getLatestSyncedSpO2(
        context: Context,
        expectedCycleId: String? = null,
    ): JSONObject? = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized null
        val obj = loadEncryptedJsonObjectLocked(
            p = p,
            encKey = KEY_LATEST_SYNCED_SPO2_ENC,
            legacyPlainKey = null,
            aad = "spo2_ui:$hash",
        )
        val pct = obj.optInt("spo2_percent", 0)
        val ts = obj.optLong("measured_at_utc_ms", 0L)
        val recCycle = obj.optString("cycle_id", "").trim()
        if (pct !in 50..100 || ts <= 0L || recCycle.isEmpty()) return@synchronized null
        val cleanExpected = expectedCycleId?.trim().orEmpty()
        if (cleanExpected.isNotEmpty() && recCycle != cleanExpected) return@synchronized null
        JSONObject().apply {
            put("cycle_id", recCycle)
            put("spo2_percent", pct)
            put("measured_at_utc_ms", ts)
        }
    }

    fun savePendingAthenaDeepLink(context: Context, payloadJson: String) = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized
        val enc = WearRelayKeystoreCipher.encrypt(payloadJson, aad = "deeplink:$hash")
        p.edit().putString(KEY_PENDING_ATHENA_DEEPLINK, enc).apply()
    }

    fun consumePendingAthenaDeepLink(context: Context): String? = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return@synchronized null
        val enc = p.getString(KEY_PENDING_ATHENA_DEEPLINK, null)?.takeIf { it.isNotBlank() }
        if (enc != null) {
            p.edit().remove(KEY_PENDING_ATHENA_DEEPLINK).apply()
            WearRelayKeystoreCipher.decrypt(enc, aad = "deeplink:$hash")
        } else {
            null
        }
    }

    // --- Internal SQLite & Overflow Helpers ---

    private fun isRecordSeenLocked(db: SQLiteDatabase, patientHash: String, recordId: String): Boolean {
        db.rawQuery(
            "SELECT 1 FROM wear_relay_seen_ids WHERE record_id = ? AND patient_hash = ? LIMIT 1",
            arrayOf(recordId, patientHash),
        ).use { c -> return c.moveToFirst() }
    }

    private fun getPendingUploadCountLocked(db: SQLiteDatabase, patientHash: String): Int {
        db.rawQuery(
            "SELECT COALESCE(SUM(record_count), 0) FROM wear_relay_batches WHERE patient_hash = ? AND upload_state = ?",
            arrayOf(patientHash, STATE_PENDING_UPLOAD),
        ).use { c -> return if (c.moveToFirst()) c.getInt(0) else 0 }
    }

    private data class PhoneEvictionSummary(
        val lostCount: Long,
        val gapFromUtcMs: Long?,
        val gapToUtcMs: Long?,
        val reason: String,
    )

    private fun enforcePhoneCapacityInTxLocked(
        db: SQLiteDatabase,
        patientHash: String,
        maxCap: Int,
        reason: String,
    ): PhoneEvictionSummary? {
        var totalPending = getPendingUploadCountLocked(db, patientHash)
        if (totalPending <= maxCap) return null
        val evictedRowIds = mutableListOf<Long>()
        var lostCount = 0L
        var gapFrom: Long? = null
        var gapTo: Long? = null

        db.rawQuery(
            """
            SELECT row_id, record_count, min_measured_at_utc_ms, max_measured_at_utc_ms
            FROM wear_relay_batches
            WHERE patient_hash = ? AND upload_state = ?
            ORDER BY min_measured_at_utc_ms ASC, row_id ASC
            """.trimIndent(),
            arrayOf(patientHash, STATE_PENDING_UPLOAD),
        ).use { c ->
            while (c.moveToNext() && totalPending > maxCap) {
                val rowId = c.getLong(0)
                val cnt = c.getInt(1)
                val minMs = c.getLong(2)
                val maxMs = c.getLong(3)
                evictedRowIds.add(rowId)
                lostCount += cnt
                totalPending -= cnt
                gapFrom = if (gapFrom == null) minMs else minOf(gapFrom!!, minMs)
                gapTo = if (gapTo == null) maxMs else maxOf(gapTo!!, maxMs)
            }
        }
        if (evictedRowIds.isEmpty()) return null
        for (chunk in evictedRowIds.chunked(200)) {
            val placeholders = chunk.joinToString(",") { "?" }
            db.delete(
                "wear_relay_batches",
                "row_id IN ($placeholders)",
                chunk.map { it.toString() }.toTypedArray(),
            )
        }
        return PhoneEvictionSummary(
            lostCount = lostCount,
            gapFromUtcMs = gapFrom,
            gapToUtcMs = gapTo,
            reason = reason,
        )
    }

    private fun pruneExcessUploadedUiCacheLocked(db: SQLiteDatabase, patientHash: String) {
        var uploadedTotal = db.rawQuery(
            "SELECT COALESCE(SUM(record_count), 0) FROM wear_relay_batches WHERE patient_hash = ? AND upload_state = ?",
            arrayOf(patientHash, STATE_UPLOADED),
        ).use { c -> if (c.moveToFirst()) c.getInt(0) else 0 }
        if (uploadedTotal <= MAX_UI_CATCHUP_UPLOADED_RECORDS) return
        val toDelete = mutableListOf<Long>()
        db.rawQuery(
            """
            SELECT row_id, record_count FROM wear_relay_batches
            WHERE patient_hash = ? AND upload_state = ?
            ORDER BY row_id ASC
            """.trimIndent(),
            arrayOf(patientHash, STATE_UPLOADED),
        ).use { c ->
            while (c.moveToNext() && uploadedTotal > MAX_UI_CATCHUP_UPLOADED_RECORDS) {
                toDelete.add(c.getLong(0))
                uploadedTotal -= c.getInt(1)
            }
        }
        if (toDelete.isNotEmpty()) {
            for (chunk in toDelete.chunked(200)) {
                val placeholders = chunk.joinToString(",") { "?" }
                db.delete("wear_relay_batches", "row_id IN ($placeholders)", chunk.map { it.toString() }.toTypedArray())
            }
        }
    }

    private fun pruneSeenIdsLocked(db: SQLiteDatabase) {
        val count = db.rawQuery("SELECT COUNT(*) FROM wear_relay_seen_ids", null).use { c ->
            if (c.moveToFirst()) c.getInt(0) else 0
        }
        val excess = count - MAX_SEEN_RECORD_IDS
        if (excess > 0) {
            db.execSQL(
                "DELETE FROM wear_relay_seen_ids WHERE row_id IN " +
                    "(SELECT row_id FROM wear_relay_seen_ids ORDER BY row_id ASC LIMIT ?)",
                arrayOf(excess),
            )
        }
    }

    private fun decryptBatchRecords(enc: String, hash: String, batchId: String): List<JSONObject> {
        val plain = WearRelayKeystoreCipher.decrypt(enc, aad = "batch:$hash:$batchId") ?: return emptyList()
        return try {
            val arr = JSONArray(plain)
            val out = mutableListOf<JSONObject>()
            for (i in 0 until arr.length()) {
                arr.optJSONObject(i)?.let(out::add)
            }
            out
        } catch (_: Throwable) {
            emptyList()
        }
    }

    private fun migrateLegacyPrefsRecordsLocked(context: Context, db: SQLiteDatabase) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return
        val legacyEnc = p.getString(KEY_RECORDS_ENC, null)
        val legacySeen = loadStringListLocked(p, KEY_SEEN_RECORD_IDS)
        val legacyBgUploaded = loadStringListLocked(p, KEY_BG_UPLOADED_IDS).toSet()
        if (legacyEnc.isNullOrBlank() && legacySeen.isEmpty()) return

        val nowMs = System.currentTimeMillis()
        val legacyRecords = mutableListOf<JSONObject>()
        if (!legacyEnc.isNullOrBlank()) {
            val plain = WearRelayKeystoreCipher.decrypt(legacyEnc, aad = "records:$hash")
            if (!plain.isNullOrBlank()) {
                runCatching {
                    val arr = JSONArray(plain)
                    for (i in 0 until arr.length()) {
                        arr.optJSONObject(i)?.let(legacyRecords::add)
                    }
                }
            }
        }

        val pendingRecs = legacyRecords.filter { rec ->
            val id = rec.optString("record_id", "")
            id.isNotEmpty() && id !in legacyBgUploaded && !rec.optBoolean("uploaded_in_bg", false)
        }
        val uploadedRecs = legacyRecords.filter { rec ->
            val id = rec.optString("record_id", "")
            id.isNotEmpty() && (id in legacyBgUploaded || rec.optBoolean("uploaded_in_bg", false))
        }

        db.beginTransaction()
        try {
            for (id in legacySeen) {
                val cv = ContentValues().apply {
                    put("record_id", id)
                    put("patient_hash", hash)
                    put("seen_at_utc_ms", nowMs)
                }
                db.insertWithOnConflict("wear_relay_seen_ids", null, cv, SQLiteDatabase.CONFLICT_IGNORE)
            }
            fun insertMigratedChunks(recs: List<JSONObject>, state: String) {
                for ((idx, chunk) in recs.chunked(200).withIndex()) {
                    val bid = "mig_${state}_${nowMs}_$idx"
                    val arr = JSONArray()
                    chunk.forEach { arr.put(it) }
                    val minTs = chunk.minOf { it.optLong("measured_at_utc_ms", nowMs) }
                    val maxTs = chunk.maxOf { it.optLong("measured_at_utc_ms", nowMs) }
                    val enc = WearRelayKeystoreCipher.encryptCompressed(arr.toString(), aad = "batch:$hash:$bid")
                    val cv = ContentValues().apply {
                        put("batch_id", bid)
                        put("patient_hash", hash)
                        put("min_measured_at_utc_ms", minTs)
                        put("max_measured_at_utc_ms", maxTs)
                        put("record_count", chunk.size)
                        put("payload_enc", enc)
                        put("upload_state", state)
                        put("flutter_consumed", 0)
                        put("created_at_utc_ms", nowMs)
                    }
                    db.insert("wear_relay_batches", null, cv)
                }
            }
            if (pendingRecs.isNotEmpty()) insertMigratedChunks(pendingRecs, STATE_PENDING_UPLOAD)
            if (uploadedRecs.isNotEmpty()) insertMigratedChunks(uploadedRecs, STATE_UPLOADED)
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
        p.edit()
            .remove(KEY_RECORDS_ENC)
            .remove(KEY_SEEN_RECORD_IDS)
            .remove(KEY_BG_UPLOADED_IDS)
            .remove(KEY_SNAPSHOT_SEQ)
            .apply()
        if (legacyRecords.isNotEmpty()) {
            Log.i(TAG, "Migrated ${legacyRecords.size} legacy Phone relay records into compact encrypted SQLite store")
        }
    }

    private fun mergeIncomingDegradationLocked(p: SharedPreferences, incoming: JSONObject) {
        val incDegraded = incoming.optBoolean("monitoring_degraded", false)
        val incOverflow = incoming.optLong("overflow_count", 0L).coerceAtLeast(0L)
        val incTotal = incoming.optLong("total_overflow_count", incOverflow).coerceAtLeast(incOverflow)
        if (!incDegraded && incOverflow <= 0L && incTotal <= 0L) return

        val cur = loadJsonObjectLocked(p, KEY_DEGRADATION_JSON)
        val curFrom = cur.optLong("gap_from_utc_ms", 0L).takeIf { it > 0L }
        val curTo = cur.optLong("gap_to_utc_ms", 0L).takeIf { it > 0L }
        val incFrom = incoming.optLong("gap_from_utc_ms", 0L).takeIf { it > 0L }
        val incTo = incoming.optLong("gap_to_utc_ms", 0L).takeIf { it > 0L }
        val mergedFrom = listOfNotNull(curFrom, incFrom).minOrNull()
        val mergedTo = listOfNotNull(curTo, incTo).maxOrNull()

        cur.put("monitoring_degraded", true)
        cur.put("unreported_overflow_count", cur.optLong("unreported_overflow_count", 0L) + incOverflow)
        cur.put("watch_total_overflow_count", maxOf(cur.optLong("watch_total_overflow_count", 0L), incTotal))
        cur.put(
            "total_overflow_count",
            cur.optLong("phone_total_overflow_count", 0L) + cur.optLong("watch_total_overflow_count", 0L),
        )
        if (mergedFrom != null) cur.put("gap_from_utc_ms", mergedFrom)
        if (mergedTo != null) cur.put("gap_to_utc_ms", mergedTo)
        incoming.optNonNullString("reason")?.let { cur.put("reason", it) }
        incoming.optNonNullString("source")?.let { cur.put("source", it) }
        p.edit().putString(KEY_DEGRADATION_JSON, cur.toString()).apply()
    }

    private fun recordExplicitPhoneOverflowLocked(
        p: SharedPreferences,
        lostCount: Long,
        gapFromUtcMs: Long?,
        gapToUtcMs: Long?,
        reason: String,
        source: String,
    ) {
        if (lostCount <= 0L) return
        val cur = loadJsonObjectLocked(p, KEY_DEGRADATION_JSON)
        val curFrom = cur.optLong("gap_from_utc_ms", 0L).takeIf { it > 0L }
        val curTo = cur.optLong("gap_to_utc_ms", 0L).takeIf { it > 0L }
        val mergedFrom = listOfNotNull(curFrom, gapFromUtcMs?.takeIf { it > 0L }).minOrNull()
        val mergedTo = listOfNotNull(curTo, gapToUtcMs?.takeIf { it > 0L }).maxOrNull()

        val nextPhoneTotal = cur.optLong("phone_total_overflow_count", 0L) + lostCount
        cur.put("monitoring_degraded", true)
        cur.put("unreported_overflow_count", cur.optLong("unreported_overflow_count", 0L) + lostCount)
        cur.put("phone_total_overflow_count", nextPhoneTotal)
        cur.put("total_overflow_count", nextPhoneTotal + cur.optLong("watch_total_overflow_count", 0L))
        if (mergedFrom != null) cur.put("gap_from_utc_ms", mergedFrom)
        if (mergedTo != null) cur.put("gap_to_utc_ms", mergedTo)
        cur.put("reason", reason)
        cur.put("source", source)
        p.edit().putString(KEY_DEGRADATION_JSON, cur.toString()).apply()
    }

    private fun subtractReportedOverflowLocked(p: SharedPreferences, reportedCount: Long) {
        if (reportedCount <= 0L) return
        val cur = loadJsonObjectLocked(p, KEY_DEGRADATION_JSON)
        val existing = cur.optLong("unreported_overflow_count", 0L)
        if (existing > 0L) {
            cur.put("unreported_overflow_count", (existing - reportedCount).coerceAtLeast(0L))
            p.edit().putString(KEY_DEGRADATION_JSON, cur.toString()).apply()
        }
    }

    private fun mergeWatchPipelineCountersLocked(p: SharedPreferences, watchCounters: JSONObject) {
        updatePhoneDiagnosticsLocked(p) { diag ->
            diag.put("sdk_raw_count", maxOf(diag.optLong("sdk_raw_count", 0L), watchCounters.optLong("sdk_raw_count", 0L)))
            diag.put("sdk_invalid_count", maxOf(diag.optLong("sdk_invalid_count", 0L), watchCounters.optLong("sdk_invalid_count", 0L)))
            diag.put("sdk_valid_count", maxOf(diag.optLong("sdk_valid_count", 0L), watchCounters.optLong("sdk_valid_count", 0L)))
            diag.put("watch_queued", maxOf(diag.optLong("watch_queued", 0L), watchCounters.optLong("queued", 0L)))
            diag.put("watch_sent", maxOf(diag.optLong("watch_sent", 0L), watchCounters.optLong("sent", 0L)))
            diag.put("watch_acknowledged", maxOf(diag.optLong("watch_acknowledged", 0L), watchCounters.optLong("acknowledged", 0L)))
            diag.put("watch_overflow", maxOf(diag.optLong("watch_overflow", 0L), watchCounters.optLong("overflow", 0L)))
        }
    }

    private fun updatePhoneDiagnosticsLocked(p: SharedPreferences, mutator: (JSONObject) -> Unit) {
        val diag = loadJsonObjectLocked(p, KEY_DIAGNOSTICS_JSON)
        mutator(diag)
        p.edit().putString(KEY_DIAGNOSTICS_JSON, diag.toString()).apply()
    }

    private fun loadJsonObjectLocked(p: SharedPreferences, key: String): JSONObject {
        val raw = p.getString(key, null) ?: return JSONObject()
        return runCatching { JSONObject(raw) }.getOrDefault(JSONObject())
    }

    private fun loadWorkoutConfirmMapLocked(p: SharedPreferences, hash: String): JSONObject {
        val plain = WearRelayKeystoreCipher.decrypt(
            p.getString(KEY_WORKOUT_CONFIRM_MAP_ENC, null),
            aad = "wc:$hash",
        ) ?: return JSONObject()
        return try {
            JSONObject(plain)
        } catch (_: Throwable) {
            JSONObject()
        }
    }

    private fun loadAcksLocked(p: SharedPreferences, hash: String): MutableList<JSONObject> {
        val plain = WearRelayKeystoreCipher.decrypt(p.getString(KEY_ACKS_ENC, null), aad = "acks:$hash")
            ?: return mutableListOf()
        return try {
            val arr = JSONArray(plain)
            val out = mutableListOf<JSONObject>()
            for (i in 0 until arr.length()) {
                arr.optJSONObject(i)?.let(out::add)
            }
            out
        } catch (_: Throwable) {
            mutableListOf()
        }
    }

    private fun loadStringListLocked(p: SharedPreferences, key: String): MutableList<String> {
        val raw = p.getString(key, null) ?: return mutableListOf()
        return try {
            val arr = JSONArray(raw)
            MutableList(arr.length()) { i -> arr.optString(i) }.filter { it.isNotBlank() }.toMutableList()
        } catch (_: Throwable) {
            mutableListOf()
        }
    }
}
