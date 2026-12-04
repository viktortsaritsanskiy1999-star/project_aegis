package com.hai.aegis.wear.transport

import android.content.Context
import android.content.SharedPreferences
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID

data class PendingTelemetryBatch(
    val batchId: String,
    val patientHash: String,
    val createdAtUtcMs: Long,
    val records: List<WearTelemetryRecord>,
    val attemptCount: Int = 0,
) {
    fun toWirePayloadJson(
        watchModel: String,
        sdkVersion: String,
        sentAtUtcMs: Long,
    ): String {
        val arr = JSONArray()
        records.forEach { arr.put(it.toJson(sentAtUtcMs)) }
        return JSONObject().apply {
            put("schema_version", WearTransportPaths.SCHEMA_VERSION)
            put("batch_id", batchId)
            put("patient_hash", patientHash)
            put("watch_model", watchModel)
            put("sdk_version", sdkVersion)
            put("sent_at_utc_ms", sentAtUtcMs)
            put("records", arr)
        }.toString()
    }
}

/**
 * Persistent on-watch store for:
 * - Patient binding (`patient_hash`) and command deduplication/sequence state
 * - Pending outbound sensor records & in-flight unacknowledged batches (survives BT disconnect & app restart)
 * - Desired HR background monitoring state & flush cadence
 */
class WearTelemetryQueueStore(context: Context) {
    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    private val lock = Any()

    fun getBoundPatientHash(): String? = synchronized(lock) {
        prefs.getString(KEY_BOUND_PATIENT_HASH, null)?.takeIf { it.isNotBlank() }
    }

    fun bindPatientHash(patientHash: String): Boolean = synchronized(lock) {
        val clean = patientHash.trim()
        val prev = prefs.getString(KEY_BOUND_PATIENT_HASH, null)?.trim()
        if (clean.isEmpty()) return false
        val changed = prev != null && prev != clean
        if (changed) {
            clearAllPatientScopedStateLocked()
        }
        prefs.edit().putString(KEY_BOUND_PATIENT_HASH, clean).apply()
        changed
    }

    fun clearAllPatientScopedState() = synchronized(lock) {
        clearAllPatientScopedStateLocked()
    }

    private fun clearAllPatientScopedStateLocked() {
        prefs.edit()
            .remove(KEY_BOUND_PATIENT_HASH)
            .remove(KEY_LAST_COMMAND_SEQ)
            .remove(KEY_PROCESSED_COMMAND_IDS)
            .remove(KEY_PENDING_RECORDS)
            .remove(KEY_IN_FLIGHT_BATCHES)
            .remove(KEY_SEEN_RECORD_IDS)
            .putBoolean(KEY_HR_DESIRED_ACTIVE, false)
            .apply()
    }

    fun getLastAppliedCommandSeq(): Long = synchronized(lock) {
        prefs.getLong(KEY_LAST_COMMAND_SEQ, 0L)
    }

    fun getProcessedCommandIds(): Set<String> = synchronized(lock) {
        loadStringListLocked(KEY_PROCESSED_COMMAND_IDS).toSet()
    }

    fun recordProcessedCommand(commandId: String, commandSeq: Long) = synchronized(lock) {
        val ids = loadStringListLocked(KEY_PROCESSED_COMMAND_IDS)
        if (commandId !in ids) {
            ids.add(commandId)
            while (ids.size > MAX_PROCESSED_COMMANDS) {
                ids.removeAt(0)
            }
        }
        val prevSeq = prefs.getLong(KEY_LAST_COMMAND_SEQ, 0L)
        val nextSeq = maxOf(prevSeq, commandSeq)
        prefs.edit()
            .putString(KEY_PROCESSED_COMMAND_IDS, JSONArray(ids).toString())
            .putLong(KEY_LAST_COMMAND_SEQ, nextSeq)
            .apply()
    }

    fun isHrDesiredActive(): Boolean = synchronized(lock) {
        prefs.getBoolean(KEY_HR_DESIRED_ACTIVE, false)
    }

    fun setHrDesiredActive(active: Boolean, cadenceSeconds: Int? = null) = synchronized(lock) {
        val editor = prefs.edit().putBoolean(KEY_HR_DESIRED_ACTIVE, active)
        if (cadenceSeconds != null) {
            editor.putInt(
                KEY_FLUSH_CADENCE_SEC,
                cadenceSeconds.coerceIn(
                    WearTransportPaths.MIN_FLUSH_CADENCE_SEC,
                    WearTransportPaths.MAX_FLUSH_CADENCE_SEC,
                ),
            )
        }
        editor.apply()
    }

    fun getFlushCadenceSeconds(): Int = synchronized(lock) {
        prefs.getInt(KEY_FLUSH_CADENCE_SEC, WearTransportPaths.DEFAULT_FLUSH_CADENCE_SEC)
    }

    /**
     * Appends a telemetry record to the persistent watch queue, deduplicating by `recordId`.
     */
    fun enqueueRecord(record: WearTelemetryRecord): Boolean = synchronized(lock) {
        val seenIds = loadStringListLocked(KEY_SEEN_RECORD_IDS)
        if (record.recordId in seenIds) {
            return false
        }
        val records = loadPendingRecordsLocked()
        if (records.any { it.recordId == record.recordId }) {
            return false
        }
        records.add(record)
        // Bounded FIFO with preference for preserving SpO2 over older HR if queue saturates offline.
        while (records.size > MAX_PENDING_RECORDS) {
            val hrIdx = records.indexOfFirst { it.metricType == "heart_rate" }
            if (hrIdx >= 0) {
                records.removeAt(hrIdx)
            } else {
                records.removeAt(0)
            }
        }
        seenIds.add(record.recordId)
        while (seenIds.size > MAX_SEEN_RECORD_IDS) {
            seenIds.removeAt(0)
        }
        savePendingRecordsLocked(records)
        prefs.edit().putString(KEY_SEEN_RECORD_IDS, JSONArray(seenIds).toString()).apply()
        true
    }

    /**
     * Packages up to [maxRecordsPerBatch] queued records into a durable in-flight batch
     * (stays persisted until Phone explicitly ACKs `batchId` via `/aegis/s4b/telemetry_ack`).
     */
    fun promoteQueuedRecordsToBatches(
        nowUtcMs: Long,
        maxRecordsPerBatch: Int = 25,
    ): List<PendingTelemetryBatch> = synchronized(lock) {
        val patientHash = prefs.getString(KEY_BOUND_PATIENT_HASH, null).orEmpty()
        val queued = loadPendingRecordsLocked()
        val inFlight = loadInFlightBatchesLocked()
        if (queued.isNotEmpty()) {
            val chunks = queued.chunked(maxRecordsPerBatch)
            for (chunk in chunks) {
                inFlight.add(
                    PendingTelemetryBatch(
                        batchId = "wb_${UUID.randomUUID().toString().replace("-", "").take(16)}",
                        patientHash = patientHash,
                        createdAtUtcMs = nowUtcMs,
                        records = chunk,
                        attemptCount = 0,
                    )
                )
            }
            while (inFlight.size > MAX_IN_FLIGHT_BATCHES) {
                inFlight.removeAt(0)
            }
            savePendingRecordsLocked(emptyList())
            saveInFlightBatchesLocked(inFlight)
        }
        inFlight.toList()
    }

    fun getInFlightBatches(): List<PendingTelemetryBatch> = synchronized(lock) {
        loadInFlightBatchesLocked().toList()
    }

    fun incrementBatchAttempt(batchId: String) = synchronized(lock) {
        val batches = loadInFlightBatchesLocked()
        val idx = batches.indexOfFirst { it.batchId == batchId }
        if (idx >= 0) {
            val cur = batches[idx]
            batches[idx] = cur.copy(attemptCount = cur.attemptCount + 1)
            saveInFlightBatchesLocked(batches)
        }
    }

    fun acknowledgeBatch(batchId: String): Boolean = synchronized(lock) {
        val batches = loadInFlightBatchesLocked()
        val removed = batches.removeAll { it.batchId == batchId }
        if (removed) {
            saveInFlightBatchesLocked(batches)
        }
        removed
    }

    fun pendingRecordCount(): Int = synchronized(lock) {
        val queued = loadPendingRecordsLocked().size
        val inFlight = loadInFlightBatchesLocked().sumOf { it.records.size }
        queued + inFlight
    }

    private fun loadStringListLocked(key: String): MutableList<String> {
        val raw = prefs.getString(key, null) ?: return mutableListOf()
        return try {
            val arr = JSONArray(raw)
            MutableList(arr.length()) { idx -> arr.optString(idx) }.filter { it.isNotBlank() }.toMutableList()
        } catch (_: Throwable) {
            mutableListOf()
        }
    }

    private fun loadPendingRecordsLocked(): MutableList<WearTelemetryRecord> {
        val raw = prefs.getString(KEY_PENDING_RECORDS, null) ?: return mutableListOf()
        return try {
            val arr = JSONArray(raw)
            val out = mutableListOf<WearTelemetryRecord>()
            for (i in 0 until arr.length()) {
                val obj = arr.optJSONObject(i) ?: continue
                WearTelemetryRecord.fromJson(obj)?.let { out.add(it) }
            }
            out
        } catch (_: Throwable) {
            mutableListOf()
        }
    }

    private fun savePendingRecordsLocked(records: List<WearTelemetryRecord>) {
        val arr = JSONArray()
        val now = System.currentTimeMillis()
        records.forEach { arr.put(it.toJson(now)) }
        prefs.edit().putString(KEY_PENDING_RECORDS, arr.toString()).apply()
    }

    private fun loadInFlightBatchesLocked(): MutableList<PendingTelemetryBatch> {
        val raw = prefs.getString(KEY_IN_FLIGHT_BATCHES, null) ?: return mutableListOf()
        return try {
            val arr = JSONArray(raw)
            val out = mutableListOf<PendingTelemetryBatch>()
            for (i in 0 until arr.length()) {
                val bObj = arr.optJSONObject(i) ?: continue
                val batchId = bObj.optString("batch_id", "").trim()
                if (batchId.isEmpty()) continue
                val recArr = bObj.optJSONArray("records") ?: JSONArray()
                val recs = mutableListOf<WearTelemetryRecord>()
                for (j in 0 until recArr.length()) {
                    recArr.optJSONObject(j)?.let { WearTelemetryRecord.fromJson(it)?.let(recs::add) }
                }
                if (recs.isNotEmpty()) {
                    out.add(
                        PendingTelemetryBatch(
                            batchId = batchId,
                            patientHash = bObj.optString("patient_hash", ""),
                            createdAtUtcMs = bObj.optLong("created_at_utc_ms", 0L),
                            records = recs,
                            attemptCount = bObj.optInt("attempt_count", 0),
                        )
                    )
                }
            }
            out
        } catch (_: Throwable) {
            mutableListOf()
        }
    }

    private fun saveInFlightBatchesLocked(batches: List<PendingTelemetryBatch>) {
        val arr = JSONArray()
        val now = System.currentTimeMillis()
        for (b in batches) {
            val recArr = JSONArray()
            b.records.forEach { recArr.put(it.toJson(now)) }
            arr.put(
                JSONObject().apply {
                    put("batch_id", b.batchId)
                    put("patient_hash", b.patientHash)
                    put("created_at_utc_ms", b.createdAtUtcMs)
                    put("attempt_count", b.attemptCount)
                    put("records", recArr)
                }
            )
        }
        prefs.edit().putString(KEY_IN_FLIGHT_BATCHES, arr.toString()).apply()
    }

    companion object {
        private const val PREFS_NAME = "aegis_wear_s4b_transport_v1"
        private const val KEY_BOUND_PATIENT_HASH = "bound_patient_hash"
        private const val KEY_LAST_COMMAND_SEQ = "last_command_seq"
        private const val KEY_PROCESSED_COMMAND_IDS = "processed_command_ids"
        private const val KEY_PENDING_RECORDS = "pending_records"
        private const val KEY_IN_FLIGHT_BATCHES = "in_flight_batches"
        private const val KEY_SEEN_RECORD_IDS = "seen_record_ids"
        private const val KEY_HR_DESIRED_ACTIVE = "hr_desired_active"
        private const val KEY_FLUSH_CADENCE_SEC = "flush_cadence_sec"

        private const val MAX_PROCESSED_COMMANDS = 100
        private const val MAX_PENDING_RECORDS = 500
        private const val MAX_SEEN_RECORD_IDS = 1000
        private const val MAX_IN_FLIGHT_BATCHES = 30
    }
}
