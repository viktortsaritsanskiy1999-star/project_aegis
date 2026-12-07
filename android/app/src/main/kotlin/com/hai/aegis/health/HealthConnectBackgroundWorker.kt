package com.hai.aegis.health

import android.content.Context
import android.content.SharedPreferences
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * S3 WorkManager Background Worker for periodic Android Health Connect synchronization.
 *
 * Security & Patient Isolation Invariants:
 * - All transient biometric records, deletion/upsert IDs, `ChangesToken`, and `patient_id`
 *   are encrypted at rest via hardware-backed Android Keystore AES-256-GCM
 *   ([HealthConnectKeystoreCipher]) with per-patient AAD binding (`aegis_hc_bg:<patientHash>:<field>`).
 * - Zero plaintext PHI, patient IDs, or Health Connect tokens are written to SharedPreferences XML.
 * - If no bound patient is configured (or Keystore decryption fails), exits fail-closed without
 *   touching Health Connect.
 * - Requires `READ_HEALTH_DATA_IN_BACKGROUND` permission when executing in background.
 * - Two-phase non-destructive peek (`drainBufferForPatient`) + `acknowledgeBufferForPatient`
 *   guarantees zero data loss on crash/offline while preserving strict patient isolation.
 * - Patient switch / logout immediately cancels WorkManager jobs AND wipes all stored keys.
 */
class HealthConnectBackgroundWorker(
    appContext: Context,
    workerParams: WorkerParameters,
) : CoroutineWorker(appContext, workerParams) {

    companion object {
        const val PERIODIC_WORK_NAME = "aegis_hc_background_sync_periodic"
        const val ONESHOT_WORK_NAME = "aegis_hc_background_sync_oneshot"

        private const val PREFS_NAME = "aegis_hc_bg_sync_v1"

        // Encrypted at-rest keys (Android Keystore AES-256-GCM with AAD binding)
        private const val KEY_BOUND_PATIENT_HASH = "bound_patient_hash"
        private const val KEY_BOUND_PATIENT_ENC = "bound_patient_id_enc"
        private const val KEY_CHANGES_TOKEN_ENC = "changes_token_enc"
        private const val KEY_BUFFER_RECORDS_ENC = "pending_records_enc"
        private const val KEY_BUFFER_DELETED_IDS_ENC = "pending_deleted_ids_enc"
        private const val KEY_BUFFER_UPSERTED_IDS_ENC = "pending_upserted_ids_enc"

        // Legacy plaintext key names (actively scrubbed on any write/cleanup)
        private val LEGACY_PLAINTEXT_KEYS = listOf(
            "bound_patient_id",
            "changes_token",
            "pending_records_json",
            "pending_deleted_ids_json",
            "pending_upserted_ids_json",
        )

        // Non-PHI operational metadata
        private const val KEY_GRANTED_SIG = "granted_types_signature"
        private const val KEY_BUFFER_SNAPSHOT_SEQ = "buffer_snapshot_seq"
        private const val KEY_BUFFERED_COUNT = "buffered_record_count"
        private const val KEY_LAST_RUN_MS = "last_worker_run_at_ms"
        private const val KEY_LAST_STATUS = "last_worker_status"
        private const val KEY_LAST_COUNT = "last_worker_record_count"
        private const val KEY_LAST_ERROR = "last_worker_error"
        private const val KEY_LAST_TIMEZONE = "last_device_timezone"
        private const val KEY_SCHEDULED = "background_sync_scheduled"

        private const val AAD_PATIENT_BINDING = "aegis_hc_bg:patient_binding"

        private const val MAX_BUFFERED_RECORDS = 1000
        private const val MIN_INTERVAL_MINUTES = 15L

        private val lock = Any()

        private fun prefs(context: Context): SharedPreferences =
            context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

        private fun patientHash(patientId: String): String =
            HealthConnectKeystoreCipher.sha256Hex("aegis_hc_bg_patient:$patientId")

        private fun fieldAad(pHash: String, field: String): String =
            "aegis_hc_bg:$pHash:$field"

        private fun scrubLegacyPlaintextKeys(editor: SharedPreferences.Editor) {
            for (k in LEGACY_PLAINTEXT_KEYS) {
                editor.remove(k)
            }
        }

        private fun readBoundPatientId(p: SharedPreferences): Pair<String, String>? {
            val storedHash = p.getString(KEY_BOUND_PATIENT_HASH, null)?.trim()
            val storedEnc = p.getString(KEY_BOUND_PATIENT_ENC, null)
            if (storedHash.isNullOrEmpty() || storedEnc.isNullOrEmpty()) return null
            val decrypted = HealthConnectKeystoreCipher.decrypt(storedEnc, AAD_PATIENT_BINDING)?.trim()
            if (decrypted.isNullOrEmpty()) return null
            if (patientHash(decrypted) != storedHash) return null
            return Pair(decrypted, storedHash)
        }

        private fun readEncryptedString(
            p: SharedPreferences,
            key: String,
            pHash: String,
            fieldName: String,
        ): String? {
            val enc = p.getString(key, null) ?: return null
            return HealthConnectKeystoreCipher.decrypt(enc, fieldAad(pHash, fieldName))
        }

        private fun writeEncryptedString(
            editor: SharedPreferences.Editor,
            key: String,
            plaintext: String,
            pHash: String,
            fieldName: String,
        ) {
            val enc = HealthConnectKeystoreCipher.encrypt(plaintext, fieldAad(pHash, fieldName))
            editor.putString(key, enc)
        }

        fun schedulePeriodicSync(
            context: Context,
            patientId: String,
            intervalMinutes: Long = 30L,
            seedChangesToken: String? = null,
            seedGrantedSignature: String? = null,
        ): Boolean {
            val cleanPatient = patientId.trim()
            if (cleanPatient.isEmpty()) return false
            val appCtx = context.applicationContext
            val newHash = patientHash(cleanPatient)

            synchronized(lock) {
                val p = prefs(appCtx)
                val existingHash = p.getString(KEY_BOUND_PATIENT_HASH, null)?.trim()
                val editor = p.edit()
                if (existingHash != null && existingHash != newHash) {
                    // Strict patient boundary: wipe previous patient's encrypted buffer & token immediately
                    editor.clear()
                }
                scrubLegacyPlaintextKeys(editor)
                try {
                    editor.putString(KEY_BOUND_PATIENT_HASH, newHash)
                    editor.putString(
                        KEY_BOUND_PATIENT_ENC,
                        HealthConnectKeystoreCipher.encrypt(cleanPatient, AAD_PATIENT_BINDING),
                    )
                    if (!seedChangesToken.isNullOrBlank()) {
                        writeEncryptedString(
                            editor,
                            KEY_CHANGES_TOKEN_ENC,
                            seedChangesToken,
                            newHash,
                            "changes_token",
                        )
                    }
                    if (!seedGrantedSignature.isNullOrBlank()) {
                        editor.putString(KEY_GRANTED_SIG, seedGrantedSignature)
                    }
                    editor.putBoolean(KEY_SCHEDULED, true)
                    editor.apply()
                } catch (_: Exception) {
                    // Fail-closed: never fall back to plaintext storage
                    return false
                }
            }

            // HR-04 Phase 3: Delegate scheduling to the ONE unified 60m HealthMetricsSyncWorker
            // (which automatically cancels legacy duplicate `aegis_hc_background_sync_periodic`).
            val unifiedInterval = if (intervalMinutes < HealthMetricsSyncConfig.TARGET_PERIODIC_INTERVAL_MINUTES) {
                HealthMetricsSyncConfig.TARGET_PERIODIC_INTERVAL_MINUTES
            } else {
                intervalMinutes
            }
            return HealthMetricsSyncWorker.schedulePeriodic60m(appCtx, unifiedInterval)
        }

        fun enqueueOneShotNow(
            context: Context,
            patientId: String,
            seedChangesToken: String? = null,
            seedGrantedSignature: String? = null,
        ): Boolean {
            val cleanPatient = patientId.trim()
            if (cleanPatient.isEmpty()) return false
            val appCtx = context.applicationContext
            val newHash = patientHash(cleanPatient)

            synchronized(lock) {
                val p = prefs(appCtx)
                val existingHash = p.getString(KEY_BOUND_PATIENT_HASH, null)?.trim()
                val editor = p.edit()
                if (existingHash != null && existingHash != newHash) {
                    editor.clear()
                }
                scrubLegacyPlaintextKeys(editor)
                try {
                    editor.putString(KEY_BOUND_PATIENT_HASH, newHash)
                    editor.putString(
                        KEY_BOUND_PATIENT_ENC,
                        HealthConnectKeystoreCipher.encrypt(cleanPatient, AAD_PATIENT_BINDING),
                    )
                    if (!seedChangesToken.isNullOrBlank()) {
                        writeEncryptedString(
                            editor,
                            KEY_CHANGES_TOKEN_ENC,
                            seedChangesToken,
                            newHash,
                            "changes_token",
                        )
                    }
                    if (!seedGrantedSignature.isNullOrBlank()) {
                        editor.putString(KEY_GRANTED_SIG, seedGrantedSignature)
                    }
                    editor.apply()
                } catch (_: Exception) {
                    return false
                }
            }

            // HR-04 Phase 3: Route one-shot sync through the unified HealthMetricsSyncWorker
            return HealthMetricsSyncWorker.enqueueControlledOneShot(appCtx, delaySeconds = 0L)
        }

        fun cancelAndClearPatientState(context: Context) {
            val appCtx = context.applicationContext
            HealthMetricsSyncWorker.cancelAll(appCtx)
            synchronized(lock) {
                prefs(appCtx).edit().clear().apply()
            }
        }

        fun readWorkerStatus(context: Context): Map<String, Any?> {
            val appCtx = context.applicationContext
            val unified = HealthMetricsCursorStore.readOperationalStatus(appCtx)
            synchronized(lock) {
                val p = prefs(appCtx)
                val lastRun = (unified["lastRunAtMs"] as? Number)?.toLong()
                    ?.takeIf { it > 0L } ?: p.getLong(KEY_LAST_RUN_MS, 0L)
                return mapOf(
                    "scheduled" to ((unified["periodicScheduled"] == true) || p.getBoolean(KEY_SCHEDULED, false)),
                    "hasBoundPatient" to ((unified["hasBoundPatient"] == true) || !p.getString(KEY_BOUND_PATIENT_HASH, null).isNullOrBlank()),
                    "bufferedRecordCount" to p.getInt(KEY_BUFFERED_COUNT, 0),
                    "lastWorkerRunAtEpochMs" to (if (lastRun > 0L) lastRun else null),
                    "lastWorkerStatus" to (unified["lastStatus"]?.toString()?.takeIf { it != "never_run" } ?: p.getString(KEY_LAST_STATUS, null)),
                    "lastWorkerRecordCount" to ((unified["lastUploadedCount"] as? Number)?.toInt() ?: p.getInt(KEY_LAST_COUNT, 0)),
                    "lastWorkerError" to (unified["lastDataSdkError"]?.toString()?.takeIf { it.isNotBlank() } ?: p.getString(KEY_LAST_ERROR, null)),
                    "lastDeviceTimezone" to p.getString(KEY_LAST_TIMEZONE, null),
                    "encryptedAtRest" to true,
                    "unifiedSyncStatus" to unified,
                )
            }
        }

        /**
         * P1-2 + P2-2: Non-destructive two-phase peek of Android-Keystore-encrypted background
         * Health Connect records. Verifies `bound_patient_hash == sha256(expectedPatientId)` and
         * GCM AAD integrity before decrypting. On mismatch, wipes ALL keys fail-closed.
         */
        fun drainBufferForPatient(
            context: Context,
            expectedPatientId: String,
        ): Map<String, Any?> {
            val cleanExpected = expectedPatientId.trim()
            synchronized(lock) {
                val p = prefs(context.applicationContext)
                val boundPair = readBoundPatientId(p)
                if (cleanExpected.isEmpty() || boundPair == null || boundPair.first != cleanExpected) {
                    val hasAnyExisting = !p.getString(KEY_BOUND_PATIENT_HASH, null).isNullOrBlank() ||
                        LEGACY_PLAINTEXT_KEYS.any { p.contains(it) }
                    if (hasAnyExisting && (boundPair == null || boundPair.first != cleanExpected)) {
                        p.edit().clear().apply()
                    }
                    return mapOf(
                        "patientMatched" to false,
                        "snapshotSeq" to 0L,
                        "records" to emptyList<Map<String, Any?>>(),
                        "deletedRecordIds" to emptyList<String>(),
                        "upsertedRecordIds" to emptyList<String>(),
                        "changesToken" to null,
                        "grantedTypesSignature" to null,
                        "deviceTimezone" to HealthConnectSyncEngine.getDeviceTimezoneId(),
                    )
                }

                val pHash = boundPair.second
                val recordsJson = readEncryptedString(p, KEY_BUFFER_RECORDS_ENC, pHash, "records")
                val deletedJson = readEncryptedString(p, KEY_BUFFER_DELETED_IDS_ENC, pHash, "deleted_ids")
                val upsertedJson = readEncryptedString(p, KEY_BUFFER_UPSERTED_IDS_ENC, pHash, "upserted_ids")
                val token = readEncryptedString(p, KEY_CHANGES_TOKEN_ENC, pHash, "changes_token")
                val sig = p.getString(KEY_GRANTED_SIG, null)
                val seq = p.getLong(KEY_BUFFER_SNAPSHOT_SEQ, 0L)
                val tz = p.getString(KEY_LAST_TIMEZONE, null) ?: HealthConnectSyncEngine.getDeviceTimezoneId()

                return mapOf(
                    "patientMatched" to true,
                    "snapshotSeq" to seq,
                    "records" to jsonArrayToListOfMaps(recordsJson),
                    "deletedRecordIds" to jsonArrayToStringList(deletedJson),
                    "upsertedRecordIds" to jsonArrayToStringList(upsertedJson),
                    "changesToken" to token,
                    "grantedTypesSignature" to sig,
                    "deviceTimezone" to tz,
                )
            }
        }

        /**
         * P1-2 + P2-2: Second phase of safe buffer drain. Clears encrypted buffer ONLY when
         * `bound_patient` matches `expectedPatientId` AND `currentSeq == snapshotSeq`.
         */
        fun acknowledgeBufferForPatient(
            context: Context,
            expectedPatientId: String,
            snapshotSeq: Long,
            nextChangesToken: String? = null,
            nextGrantedSignature: String? = null,
        ): Boolean {
            val cleanExpected = expectedPatientId.trim()
            if (cleanExpected.isEmpty()) return false
            synchronized(lock) {
                val p = prefs(context.applicationContext)
                val boundPair = readBoundPatientId(p)
                if (boundPair == null || boundPair.first != cleanExpected) return false
                val pHash = boundPair.second

                val currentSeq = p.getLong(KEY_BUFFER_SNAPSHOT_SEQ, 0L)
                val editor = p.edit()
                scrubLegacyPlaintextKeys(editor)
                try {
                    if (currentSeq == snapshotSeq) {
                        writeEncryptedString(editor, KEY_BUFFER_RECORDS_ENC, "[]", pHash, "records")
                        writeEncryptedString(editor, KEY_BUFFER_DELETED_IDS_ENC, "[]", pHash, "deleted_ids")
                        writeEncryptedString(editor, KEY_BUFFER_UPSERTED_IDS_ENC, "[]", pHash, "upserted_ids")
                        editor.putInt(KEY_BUFFERED_COUNT, 0)
                    }
                    if (!nextChangesToken.isNullOrBlank()) {
                        writeEncryptedString(
                            editor,
                            KEY_CHANGES_TOKEN_ENC,
                            nextChangesToken,
                            pHash,
                            "changes_token",
                        )
                    }
                    if (!nextGrantedSignature.isNullOrBlank()) {
                        editor.putString(KEY_GRANTED_SIG, nextGrantedSignature)
                    }
                    editor.apply()
                    return true
                } catch (_: Exception) {
                    return false
                }
            }
        }

        private fun jsonArrayToListOfMaps(raw: String?): List<Map<String, Any?>> {
            if (raw.isNullOrBlank()) return emptyList()
            return try {
                val arr = JSONArray(raw)
                val out = ArrayList<Map<String, Any?>>(arr.length())
                for (i in 0 until arr.length()) {
                    val obj = arr.optJSONObject(i) ?: continue
                    out.add(jsonObjectToMap(obj))
                }
                out
            } catch (_: Exception) {
                emptyList()
            }
        }

        private fun jsonObjectToMap(obj: JSONObject): Map<String, Any?> {
            val map = LinkedHashMap<String, Any?>()
            val keys = obj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                val v = obj.opt(k)
                map[k] = when (v) {
                    JSONObject.NULL, null -> null
                    is JSONObject -> jsonObjectToMap(v)
                    is JSONArray -> {
                        val list = ArrayList<Any?>(v.length())
                        for (j in 0 until v.length()) {
                            val item = v.opt(j)
                            list.add(if (item == JSONObject.NULL) null else item)
                        }
                        list
                    }
                    else -> v
                }
            }
            return map
        }

        private fun jsonArrayToStringList(raw: String?): List<String> {
            if (raw.isNullOrBlank()) return emptyList()
            return try {
                val arr = JSONArray(raw)
                val out = ArrayList<String>(arr.length())
                for (i in 0 until arr.length()) {
                    val s = arr.optString(i, "").trim()
                    if (s.isNotEmpty()) out.add(s)
                }
                out
            } catch (_: Exception) {
                emptyList()
            }
        }

        private fun mapToJsonObject(map: Map<String, Any?>): JSONObject {
            val obj = JSONObject()
            for ((k, v) in map) {
                when (v) {
                    null -> obj.put(k, JSONObject.NULL)
                    is Map<*, *> -> {
                        @Suppress("UNCHECKED_CAST")
                        obj.put(k, mapToJsonObject(v as Map<String, Any?>))
                    }
                    is List<*> -> {
                        val arr = JSONArray()
                        for (item in v) {
                            arr.put(item ?: JSONObject.NULL)
                        }
                        obj.put(k, arr)
                    }
                    else -> obj.put(k, v)
                }
            }
            return obj
        }
    }

    override suspend fun doWork(): Result {
        val appCtx = applicationContext
        val boundPatient: String
        val boundHash: String
        val existingToken: String?
        val existingSig: String?

        synchronized(lock) {
            val p = prefs(appCtx)
            val boundPair = readBoundPatientId(p) ?: return Result.success()
            boundPatient = boundPair.first
            boundHash = boundPair.second
            existingToken = readEncryptedString(p, KEY_CHANGES_TOKEN_ENC, boundHash, "changes_token")
            existingSig = p.getString(KEY_GRANTED_SIG, null)
        }

        return try {
            val pull = HealthConnectSyncEngine.pullIncrementalChanges(
                context = appCtx,
                changesToken = existingToken,
                previousGrantedTypesSignature = existingSig,
                fallbackLookbackHours = HealthConnectSyncEngine.DEFAULT_FALLBACK_LOOKBACK_HOURS,
                requireBackgroundPermission = true,
            )

            val syncMode = pull["syncMode"]?.toString() ?: "unknown"
            val nextToken = pull["nextChangesToken"]?.toString()
            val nextSig = pull["grantedTypesSignature"]?.toString()
            val tz = pull["deviceTimezone"]?.toString() ?: HealthConnectSyncEngine.getDeviceTimezoneId()

            @Suppress("UNCHECKED_CAST")
            val newRecords = (pull["records"] as? List<Map<String, Any?>>) ?: emptyList()

            @Suppress("UNCHECKED_CAST")
            val newDeletedIds = (pull["deletedRecordIds"] as? List<String>) ?: emptyList()

            @Suppress("UNCHECKED_CAST")
            val newUpsertedIds = (pull["upsertedRecordIds"] as? List<String>) ?: emptyList()

            synchronized(lock) {
                val p = prefs(appCtx)
                // Re-verify patient identity after async Health Connect I/O!
                val currentBound = readBoundPatientId(p)
                if (currentBound == null || currentBound.first != boundPatient || currentBound.second != boundHash) {
                    return Result.success()
                }

                // P1-4: Apply DeletionChanges against buffered records/upserts so deleted items are never resurrected
                val prevDeletedJson = readEncryptedString(p, KEY_BUFFER_DELETED_IDS_ENC, boundHash, "deleted_ids")
                val mergedDeleted = LinkedHashSet<String>()
                mergedDeleted.addAll(jsonArrayToStringList(prevDeletedJson))
                mergedDeleted.addAll(newDeletedIds)
                for (upId in newUpsertedIds) {
                    mergedDeleted.remove(upId)
                }

                // Merge records into bounded encrypted buffer deduplicated by (sampleKey, lastModifiedEpochMs)
                val prevRecordsJson = readEncryptedString(p, KEY_BUFFER_RECORDS_ENC, boundHash, "records")
                val existingRecords = jsonArrayToListOfMaps(prevRecordsJson)
                val mergedByKey = LinkedHashMap<String, Map<String, Any?>>()
                for (r in existingRecords) {
                    val rid = r["hcRecordId"]?.toString()
                    if (rid != null && mergedDeleted.contains(rid)) continue
                    val key = "${r["sampleKey"]}|${r["lastModifiedEpochMs"]}"
                    mergedByKey[key] = r
                }
                for (r in newRecords) {
                    val rid = r["hcRecordId"]?.toString()
                    if (rid != null && mergedDeleted.contains(rid)) continue
                    val key = "${r["sampleKey"]}|${r["lastModifiedEpochMs"]}"
                    mergedByKey[key] = r
                }

                // P2-2: Never evict low-volume wellness records (sleep/steps/exercise/BP/SpO2/calories/secondary)
                // in favor of high-frequency continuous heart_rate samples!
                val allMerged = mergedByKey.values.toList()
                val boundedList = if (allMerged.size > MAX_BUFFERED_RECORDS) {
                    val nonHr = allMerged.filter { it["metricType"]?.toString() != "heart_rate" }
                    val hr = allMerged.filter { it["metricType"]?.toString() == "heart_rate" }
                    val keptNonHr = if (nonHr.size > MAX_BUFFERED_RECORDS) {
                        nonHr.takeLast(MAX_BUFFERED_RECORDS)
                    } else {
                        nonHr
                    }
                    val remainingHrBudget = (MAX_BUFFERED_RECORDS - keptNonHr.size).coerceAtLeast(0)
                    keptNonHr + hr.takeLast(remainingHrBudget)
                } else {
                    allMerged
                }
                val recordsArr = JSONArray()
                for (r in boundedList) {
                    recordsArr.put(mapToJsonObject(r))
                }

                val delArr = JSONArray()
                mergedDeleted.forEach { delArr.put(it) }

                val prevUpsertedJson = readEncryptedString(p, KEY_BUFFER_UPSERTED_IDS_ENC, boundHash, "upserted_ids")
                val mergedUpserted = LinkedHashSet<String>()
                mergedUpserted.addAll(jsonArrayToStringList(prevUpsertedJson))
                mergedUpserted.addAll(newUpsertedIds)
                mergedUpserted.removeAll(mergedDeleted)
                val upsArr = JSONArray()
                mergedUpserted.forEach { upsArr.put(it) }

                val nextSeq = p.getLong(KEY_BUFFER_SNAPSHOT_SEQ, 0L) + 1L
                val editor = p.edit()
                scrubLegacyPlaintextKeys(editor)
                writeEncryptedString(editor, KEY_BUFFER_RECORDS_ENC, recordsArr.toString(), boundHash, "records")
                writeEncryptedString(editor, KEY_BUFFER_DELETED_IDS_ENC, delArr.toString(), boundHash, "deleted_ids")
                writeEncryptedString(editor, KEY_BUFFER_UPSERTED_IDS_ENC, upsArr.toString(), boundHash, "upserted_ids")
                editor
                    .putInt(KEY_BUFFERED_COUNT, boundedList.size)
                    .putLong(KEY_BUFFER_SNAPSHOT_SEQ, nextSeq)
                    .putLong(KEY_LAST_RUN_MS, System.currentTimeMillis())
                    .putString(KEY_LAST_STATUS, syncMode)
                    .putInt(KEY_LAST_COUNT, newRecords.size)
                    .putString(KEY_LAST_ERROR, null)
                    .putString(KEY_LAST_TIMEZONE, tz)

                if (!nextToken.isNullOrBlank()) {
                    writeEncryptedString(editor, KEY_CHANGES_TOKEN_ENC, nextToken, boundHash, "changes_token")
                }
                if (!nextSig.isNullOrBlank()) {
                    editor.putString(KEY_GRANTED_SIG, nextSig)
                }
                editor.apply()
            }

            Result.success()
        } catch (e: Exception) {
            synchronized(lock) {
                val p = prefs(appCtx)
                val currentBound = readBoundPatientId(p)
                if (currentBound != null && currentBound.first == boundPatient) {
                    p.edit()
                        .putLong(KEY_LAST_RUN_MS, System.currentTimeMillis())
                        .putString(KEY_LAST_STATUS, "error")
                        .putString(KEY_LAST_ERROR, e.javaClass.simpleName)
                        .apply()
                }
            }
            Result.retry()
        }
    }
}
