package com.hai.aegis.wear

import android.content.Context
import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.nio.charset.StandardCharsets
import java.security.KeyStore
import java.security.MessageDigest
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Hardware-backed Android Keystore AES-256-GCM cipher dedicated to S4-B Wear OS
 * phone-side relay buffer & session credentials (`aegis_wear_relay_v1`).
 */
internal object WearRelayKeystoreCipher {
    private const val ANDROID_KEYSTORE = "AndroidKeyStore"
    private const val KEY_ALIAS = "aegis_wear_relay_aes256_gcm_v1"
    private const val TRANSFORMATION = "AES/GCM/NoPadding"
    private const val GCM_TAG_BITS = 128
    private const val IV_LENGTH_BYTES = 12
    private const val ENVELOPE_PREFIX = "v1:"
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

    fun decrypt(encoded: String?, aad: String): String? {
        if (encoded.isNullOrBlank() || !encoded.startsWith(ENVELOPE_PREFIX)) return null
        return try {
            val combined = Base64.decode(encoded.substring(ENVELOPE_PREFIX.length), Base64.NO_WRAP)
            if (combined.size <= IV_LENGTH_BYTES + 16) return null
            val iv = combined.copyOfRange(0, IV_LENGTH_BYTES)
            val ct = combined.copyOfRange(IV_LENGTH_BYTES, combined.size)
            val key = getOrCreateSecretKey()
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(GCM_TAG_BITS, iv))
            cipher.updateAAD(aad.toByteArray(StandardCharsets.UTF_8))
            String(cipher.doFinal(ct), StandardCharsets.UTF_8)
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
)

/**
 * Encrypted, patient-isolated phone-side storage for incoming Wear OS sensor telemetry,
 * command ACKs, monotonic command sequence, and background upload relay session.
 */
object WearRelayStorage {
    private const val PREFS_NAME = "aegis_wear_relay_s4b_v1"
    private const val KEY_PATIENT_HASH = "bound_patient_hash"
    private const val KEY_SESSION_ENC = "session_binding_enc"
    private const val KEY_RECORDS_ENC = "pending_records_enc"
    private const val KEY_BG_UPLOADED_IDS = "bg_uploaded_record_ids"
    private const val KEY_SEEN_RECORD_IDS = "seen_record_ids"
    private const val KEY_ACKS_ENC = "recent_acks_enc"
    private const val KEY_CMD_SEQ = "next_command_seq"
    private const val KEY_SNAPSHOT_SEQ = "snapshot_seq"
    private const val KEY_LAST_TELEMETRY_MS = "last_telemetry_received_ms"
    private const val KEY_LAST_WATCH_MODEL = "last_watch_model"

    private const val MAX_BUFFERED_RECORDS = 1000
    private const val MAX_SEEN_RECORD_IDS = 2000
    private const val MAX_ACKS = 20

    private val lock = Any()

    private fun prefs(context: Context): SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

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
    ): Boolean = synchronized(lock) {
        val cleanPatient = patientId.trim()
        require(cleanPatient.isNotEmpty()) { "patientId must not be empty" }
        val newHash = WearRelayKeystoreCipher.sha256Hex16(cleanPatient)
        val p = prefs(context)
        val prevHash = p.getString(KEY_PATIENT_HASH, null)?.trim()
        val patientChanged = prevHash != null && prevHash != newHash
        if (patientChanged) {
            clearAllLocked(p)
        }
        val sessionJson = JSONObject().apply {
            put("patient_id", cleanPatient)
            put("patient_hash", newHash)
            put("api_base_url", apiBaseUrl.trim().trimEnd('/'))
            put("access_token", accessToken.trim())
            put("cycle_id", cycleId.trim())
        }.toString()
        val enc = WearRelayKeystoreCipher.encrypt(sessionJson, aad = "session:$newHash")
        p.edit()
            .putString(KEY_PATIENT_HASH, newHash)
            .putString(KEY_SESSION_ENC, enc)
            .apply()
        patientChanged
    }

    fun readSessionBinding(context: Context): WearRelaySessionBinding? = synchronized(lock) {
        val p = prefs(context)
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

    fun clearPatientRelay(context: Context) = synchronized(lock) {
        clearAllLocked(prefs(context))
    }

    private fun clearAllLocked(p: SharedPreferences) {
        p.edit().clear().apply()
    }

    fun nextCommandSeq(context: Context): Long = synchronized(lock) {
        val p = prefs(context)
        val next = p.getLong(KEY_CMD_SEQ, 0L) + 1L
        p.edit().putLong(KEY_CMD_SEQ, next).apply()
        next
    }

    /**
     * Appends deduplicated telemetry records from a verified Watch batch.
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
    ): Int = synchronized(lock) {
        val p = prefs(context)
        val boundHash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() }
        if (boundHash == null) {
            // Fail closed: never accept watch telemetry when no authenticated patient is bound.
            return -1
        }
        if (batchPatientHash.isBlank() || batchPatientHash != boundHash) {
            // Fail closed: once bound to a patient, reject blank or mismatched patient_hash.
            return -1
        }

        val seenIds = loadStringListLocked(p, KEY_SEEN_RECORD_IDS)
        val existing = loadRecordsLocked(p, boundHash)
        var added = 0

        for (rec in records) {
            val recId = rec.optString("record_id", "").trim()
            if (recId.isEmpty() || recId in seenIds) continue
            val enriched = JSONObject(rec.toString()).apply {
                put("received_at_utc_ms", receivedAtUtcMs)
                put("sent_at_utc_ms", sentAtUtcMs)
                put("watch_model", watchModel.ifBlank { optString("watch_model", "") })
                put("sdk_version", sdkVersion)
                val measMs = optLong("measured_at_utc_ms", 0L)
                if (measMs > 0L) {
                    put("delivery_latency_ms", (receivedAtUtcMs - measMs).coerceAtLeast(0L))
                }
                put("uploaded_in_bg", false)
            }
            existing.add(enriched)
            seenIds.add(recId)
            added++
        }

        if (added > 0) {
            while (existing.size > MAX_BUFFERED_RECORDS) {
                val hrIdx = existing.indexOfFirst { it.optString("metric_type") == "heart_rate" }
                if (hrIdx >= 0) existing.removeAt(hrIdx) else existing.removeAt(0)
            }
            while (seenIds.size > MAX_SEEN_RECORD_IDS) {
                seenIds.removeAt(0)
            }
            val nextSeq = p.getInt(KEY_SNAPSHOT_SEQ, 0) + 1
            saveRecordsLocked(p, boundHash, existing)
            p.edit()
                .putString(KEY_SEEN_RECORD_IDS, JSONArray(seenIds).toString())
                .putInt(KEY_SNAPSHOT_SEQ, nextSeq)
                .putLong(KEY_LAST_TELEMETRY_MS, receivedAtUtcMs)
                .putString(KEY_LAST_WATCH_MODEL, watchModel)
                .apply()
        }
        added
    }

    /**
     * Returns records that have NOT yet been uploaded to Backend by `WearBackgroundUploadWorker`.
     */
    fun getPendingBackgroundUploadRecords(context: Context): List<JSONObject> = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return emptyList()
        val uploaded = loadStringListLocked(p, KEY_BG_UPLOADED_IDS).toSet()
        loadRecordsLocked(p, hash).filter { rec ->
            val id = rec.optString("record_id", "")
            id.isNotEmpty() && id !in uploaded && !rec.optBoolean("uploaded_in_bg", false)
        }
    }

    fun markRecordsUploadedInBackground(context: Context, recordIds: Collection<String>) = synchronized(lock) {
        if (recordIds.isEmpty()) return
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return
        val idSet = recordIds.toSet()
        val uploaded = loadStringListLocked(p, KEY_BG_UPLOADED_IDS)
        for (id in idSet) {
            if (id !in uploaded) uploaded.add(id)
        }
        while (uploaded.size > MAX_SEEN_RECORD_IDS) {
            uploaded.removeAt(0)
        }
        val records = loadRecordsLocked(p, hash)
        var modified = false
        for (rec in records) {
            if (rec.optString("record_id") in idSet) {
                rec.put("uploaded_in_bg", true)
                modified = true
            }
        }
        if (modified) {
            saveRecordsLocked(p, hash, records)
        }
        p.edit().putString(KEY_BG_UPLOADED_IDS, JSONArray(uploaded).toString()).apply()
    }

    /**
     * Two-phase non-destructive peek for Flutter `WearSensorSyncService`.
     */
    fun peekRecordsForPatient(context: Context, patientId: String): WearRelayBufferSnapshot = synchronized(lock) {
        val p = prefs(context)
        val boundHash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() }
        val reqHash = WearRelayKeystoreCipher.sha256Hex16(patientId.trim())
        if (boundHash == null || boundHash != reqHash) {
            return WearRelayBufferSnapshot(0, emptyList())
        }
        val seq = p.getInt(KEY_SNAPSHOT_SEQ, 0)
        WearRelayBufferSnapshot(seq, loadRecordsLocked(p, boundHash))
    }

    fun acknowledgeRecordsForPatient(
        context: Context,
        patientId: String,
        snapshotSeq: Int,
    ): Boolean = synchronized(lock) {
        val p = prefs(context)
        val boundHash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return false
        val reqHash = WearRelayKeystoreCipher.sha256Hex16(patientId.trim())
        if (boundHash != reqHash) return false
        val currentSeq = p.getInt(KEY_SNAPSHOT_SEQ, 0)
        if (currentSeq != snapshotSeq) return false
        saveRecordsLocked(p, boundHash, emptyList())
        true
    }

    fun recordIncomingAck(context: Context, ackJson: JSONObject) = synchronized(lock) {
        val p = prefs(context)
        val hash = p.getString(KEY_PATIENT_HASH, null)?.takeIf { it.isNotBlank() } ?: return
        val ackPatHash = ackJson.optString("patient_hash", "")
        if (ackPatHash.isNotBlank() && ackPatHash != hash) return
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
        loadRecordsLocked(p, hash).size
    }

    private fun loadRecordsLocked(p: SharedPreferences, hash: String): MutableList<JSONObject> {
        val plain = WearRelayKeystoreCipher.decrypt(p.getString(KEY_RECORDS_ENC, null), aad = "records:$hash")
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

    private fun saveRecordsLocked(p: SharedPreferences, hash: String, records: List<JSONObject>) {
        val arr = JSONArray()
        records.forEach { arr.put(it) }
        val enc = WearRelayKeystoreCipher.encrypt(arr.toString(), aad = "records:$hash")
        p.edit().putString(KEY_RECORDS_ENC, enc).apply()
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
