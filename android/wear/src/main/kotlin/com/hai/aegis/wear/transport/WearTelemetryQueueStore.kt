package com.hai.aegis.wear.transport

import android.content.ContentValues
import android.content.Context
import android.content.SharedPreferences
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteFullException
import android.database.sqlite.SQLiteOpenHelper
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID

data class PendingTelemetryBatch(
    val batchId: String,
    val patientHash: String,
    val createdAtUtcMs: Long,
    val records: List<WearTelemetryRecord>,
    val attemptCount: Int = 0,
    val deliveryMode: String = "scheduled_batch",
    val monitoringMode: String = "normal",
    val plannedCadenceSeconds: Int = WearTransportPaths.DEFAULT_FLUSH_CADENCE_SEC,
    val activeSessionId: String? = null,
    val scheduledFlushAtUtcMs: Long? = null,
    val actualFlushAtUtcMs: Long? = null,
    val schedulerDelayMs: Long? = null,
    val sdkCallbackDelayMs: Long? = null,
    val sdkFlushCompletedDelayMs: Long? = null,
    val flushCycleId: String? = null,
    val sdkCallbackCount: Int? = null,
    val queueDegradation: WearQueueDegradationState? = null,
    val pipelineCounters: WearPipelineCounters? = null,
    val schedulerDiagnosticsJson: String? = null,
    val medicalCycleId: String? = null,
) {
    fun toWirePayloadJson(
        watchModel: String,
        sdkVersion: String,
        sentAtUtcMs: Long,
    ): String {
        val effectiveMode = WearTelemetryRecord.classifyBatchDeliveryMode(
            records = records,
            sentAtUtcMs = sentAtUtcMs,
            requestedMode = deliveryMode,
        )
        val arr = JSONArray()
        records.forEach {
            arr.put(
                it.toJson(
                    sentAtUtcMs = sentAtUtcMs,
                    batchDeliveryMode = effectiveMode,
                    batchId = batchId,
                )
            )
        }
        return JSONObject().apply {
            put("schema_version", WearTransportPaths.SCHEMA_VERSION)
            put("batch_id", batchId)
            put("patient_hash", patientHash)
            put("watch_model", watchModel)
            put("sdk_version", sdkVersion)
            put("sent_at_utc_ms", sentAtUtcMs)
            put("delivery_mode", effectiveMode)
            put("monitoring_mode", monitoringMode)
            put("planned_cadence_seconds", plannedCadenceSeconds)
            sanitizeNullableField(activeSessionId)?.let { put("active_session_id", it) }
            if (scheduledFlushAtUtcMs != null) put("scheduled_flush_at_utc_ms", scheduledFlushAtUtcMs)
            if (actualFlushAtUtcMs != null) put("actual_flush_at_utc_ms", actualFlushAtUtcMs)
            if (schedulerDelayMs != null) put("scheduler_delay_ms", schedulerDelayMs)
            if (sdkCallbackDelayMs != null) put("sdk_callback_delay_ms", sdkCallbackDelayMs)
            if (sdkFlushCompletedDelayMs != null) put("sdk_flush_completed_delay_ms", sdkFlushCompletedDelayMs)
            sanitizeNullableField(flushCycleId)?.let { put("flush_cycle_id", it) }
            sanitizeNullableField(medicalCycleId)?.let { put("medical_cycle_id", it) }
            if (sdkCallbackCount != null && sdkCallbackCount > 0) put("sdk_callback_count", sdkCallbackCount)
            if (queueDegradation != null && (queueDegradation.monitoringDegraded || queueDegradation.hasUnreportedGap())) {
                put("queue_degradation", queueDegradation.toJson())
            }
            if (pipelineCounters != null) {
                put("pipeline_counters", pipelineCounters.toJson())
            }
            sanitizeNullableField(schedulerDiagnosticsJson)?.let { rawSched ->
                runCatching { JSONObject(rawSched) }.getOrNull()?.let { put("scheduler_diagnostics", it) }
            }
            put("records", arr)
        }.toString()
    }
}

private class WearTelemetryQueueDbHelper(context: Context) :
    SQLiteOpenHelper(context, DB_NAME, null, DB_VERSION) {

    override fun onConfigure(db: SQLiteDatabase) {
        super.onConfigure(db)
        runCatching { db.enableWriteAheadLogging() }
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS wear_telemetry_records (
                row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id TEXT NOT NULL UNIQUE,
                patient_hash TEXT NOT NULL,
                metric_type TEXT NOT NULL,
                measured_at_utc_ms INTEGER NOT NULL,
                pulse_bpm INTEGER,
                spo2_percent INTEGER,
                unit TEXT NOT NULL,
                sensor_status_code INTEGER NOT NULL,
                sensor_quality TEXT NOT NULL,
                ibi_csv TEXT,
                ibi_valid_count INTEGER NOT NULL DEFAULT 0,
                diagnostic_rmssd_ms REAL,
                accuracy_flag INTEGER,
                command_id TEXT,
                screen_interactive INTEGER NOT NULL DEFAULT 0,
                watch_model TEXT NOT NULL DEFAULT '',
                monitoring_mode TEXT,
                planned_cadence_sec INTEGER,
                active_session_id TEXT,
                sdk_callback_at_utc_ms INTEGER,
                flush_cycle_id TEXT,
                medical_cycle_id TEXT,
                batch_id TEXT
            )
            """.trimIndent()
        )
        db.execSQL("CREATE INDEX IF NOT EXISTS idx_wear_rec_batch ON wear_telemetry_records(batch_id, measured_at_utc_ms)")
        db.execSQL("CREATE INDEX IF NOT EXISTS idx_wear_rec_ts ON wear_telemetry_records(measured_at_utc_ms)")

        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS wear_in_flight_batches (
                batch_id TEXT PRIMARY KEY,
                patient_hash TEXT NOT NULL,
                created_at_utc_ms INTEGER NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                sent_counted INTEGER NOT NULL DEFAULT 0,
                delivery_mode TEXT NOT NULL,
                monitoring_mode TEXT NOT NULL,
                planned_cadence_seconds INTEGER NOT NULL,
                active_session_id TEXT,
                scheduled_flush_at_utc_ms INTEGER,
                actual_flush_at_utc_ms INTEGER,
                scheduler_delay_ms INTEGER,
                sdk_callback_delay_ms INTEGER,
                sdk_flush_completed_delay_ms INTEGER,
                flush_cycle_id TEXT,
                sdk_callback_count INTEGER,
                reported_overflow_count INTEGER NOT NULL DEFAULT 0,
                reported_gap_from_utc_ms INTEGER,
                reported_gap_to_utc_ms INTEGER,
                reported_degradation_reason TEXT,
                scheduler_diagnostics_json TEXT,
                medical_cycle_id TEXT
            )
            """.trimIndent()
        )
        db.execSQL("CREATE INDEX IF NOT EXISTS idx_wear_batches_created ON wear_in_flight_batches(created_at_utc_ms)")

        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS wear_seen_record_ids (
                row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id TEXT NOT NULL UNIQUE,
                seen_at_utc_ms INTEGER NOT NULL
            )
            """.trimIndent()
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        if (oldVersion < 2) {
            runCatching {
                db.execSQL("ALTER TABLE wear_in_flight_batches ADD COLUMN scheduler_diagnostics_json TEXT")
            }
        }
        if (oldVersion < 3) {
            runCatching {
                db.execSQL("ALTER TABLE wear_telemetry_records ADD COLUMN medical_cycle_id TEXT")
            }
            runCatching {
                db.execSQL("ALTER TABLE wear_in_flight_batches ADD COLUMN medical_cycle_id TEXT")
            }
        }
        onCreate(db)
    }

    companion object {
        const val DB_NAME = "aegis_wear_telemetry_queue_v2.db"
        const val DB_VERSION = 3
    }
}

/**
 * Compact SQLite-backed persistent on-watch store (HR-02A):
 * - Patient binding (`patient_hash`) and command deduplication/sequence state
 * - Compact SQLite WAL pending & in-flight telemetry queue (capacity: 86,400 unacknowledged
 *   records = 24 full hours @ 1 Hz in ~13-14 MB, zero silent eviction during normal operation)
 * - Explicit persistent degradation & gap recording (`overflow_count`, `gap_from_utc_ms`,
 *   `gap_to_utc_ms`, `reason`, `monitoring_degraded`) if physical storage is ever exhausted
 * - Aggregated pipeline diagnostic counters (`sdk_raw`, `sdk_invalid`, `sdk_valid`,
 *   `queued`, `sent`, `acknowledged`, `overflow`)
 */
class WearTelemetryQueueStore(context: Context) {
    private val appContext = context.applicationContext
    private val prefs: SharedPreferences =
        appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    private val dbHelper = WearTelemetryQueueDbHelper(appContext)
    private val legacyPendingRecordsFile = File(appContext.filesDir, "hr02_pending_records.json")
    private val legacyInFlightBatchesFile = File(appContext.filesDir, "hr02_in_flight_batches.json")
    private val lock = Any()
    private var legacyMigrated = false

    private fun writableDbLocked(): SQLiteDatabase {
        val db = dbHelper.writableDatabase
        if (!legacyMigrated) {
            legacyMigrated = true
            migrateLegacyJsonFilesLocked(db)
        }
        return db
    }

    private fun readableDbLocked(): SQLiteDatabase {
        if (!legacyMigrated) {
            return writableDbLocked()
        }
        return dbHelper.readableDatabase
    }

    fun getBoundPatientHash(): String? = synchronized(lock) {
        prefs.getString(KEY_BOUND_PATIENT_HASH, null)?.takeIf { it.isNotBlank() }
    }

    fun getBoundAtUtcMs(): Long = synchronized(lock) {
        prefs.getLong(KEY_BOUND_AT_UTC_MS, 0L)
    }

    fun getBoundCycleId(): String? = synchronized(lock) {
        sanitizeNullableField(prefs.getString(KEY_BOUND_CYCLE_ID, null))
    }

    fun setBoundCycleId(cycleId: String?) = synchronized(lock) {
        val clean = sanitizeNullableField(cycleId)
        val ed = prefs.edit()
        if (clean != null) {
            ed.putString(KEY_BOUND_CYCLE_ID, clean)
        } else {
            ed.remove(KEY_BOUND_CYCLE_ID)
        }
        ed.apply()
    }

    fun bindPatientHash(patientHash: String, boundAtUtcMs: Long = System.currentTimeMillis()): Boolean = synchronized(lock) {
        val clean = patientHash.trim()
        val prev = prefs.getString(KEY_BOUND_PATIENT_HASH, null)?.trim()
        if (clean.isEmpty()) return false
        val changed = prev != null && prev != clean
        if (changed) {
            clearAllPatientScopedStateLocked()
        }
        val prevBoundAt = prefs.getLong(KEY_BOUND_AT_UTC_MS, 0L)
        val effectiveBoundAt = if (changed || prevBoundAt <= 0L) {
            boundAtUtcMs.coerceAtLeast(1L)
        } else {
            maxOf(prevBoundAt, boundAtUtcMs)
        }
        prefs.edit()
            .putString(KEY_BOUND_PATIENT_HASH, clean)
            .putLong(KEY_BOUND_AT_UTC_MS, effectiveBoundAt)
            .apply()
        changed
    }

    fun clearAllPatientScopedState() = synchronized(lock) {
        clearAllPatientScopedStateLocked()
    }

    private fun clearAllPatientScopedStateLocked() {
        prefs.edit()
            .remove(KEY_BOUND_PATIENT_HASH)
            .remove(KEY_BOUND_AT_UTC_MS)
            .remove(KEY_BOUND_CYCLE_ID)
            .remove(KEY_LAST_COMMAND_SEQ)
            .remove("${KEY_LAST_COMMAND_SEQ}_mode")
            .remove("${KEY_LAST_COMMAND_SEQ}_spo2")
            .remove("${KEY_LAST_COMMAND_SEQ}_workout_confirm")
            .remove("${KEY_LAST_COMMAND_SEQ}_control")
            .remove("${KEY_LAST_COMMAND_SEQ}_live_ui")
            .remove(KEY_PROCESSED_COMMAND_IDS)
            .remove(KEY_PENDING_RECORDS)
            .remove(KEY_IN_FLIGHT_BATCHES)
            .remove(KEY_SEEN_RECORD_IDS)
            .remove(KEY_FLUSH_CADENCE_SEC)
            .remove(KEY_MONITORING_MODE)
            .remove(KEY_FLUSH_SCHEDULER_OWNER)
            .remove(KEY_ACTIVE_SESSION_ID)
            .remove(KEY_OBSERVATION_THRESHOLDS_JSON)
            .remove(KEY_HANDLED_WORKOUT_REQ_IDS)
            .remove(KEY_DEGRADATION_STATE_JSON)
            .remove(KEY_PIPELINE_COUNTERS_JSON)
            .remove(KEY_FGS_RECOVERY_NEEDED)
            .remove(KEY_FGS_RECOVERY_REASON)
            .putBoolean(KEY_HR_DESIRED_ACTIVE, false)
            .apply()
        runCatching { legacyPendingRecordsFile.delete() }
        runCatching { legacyInFlightBatchesFile.delete() }
        runCatching {
            val db = dbHelper.writableDatabase
            db.beginTransaction()
            try {
                db.delete("wear_telemetry_records", null, null)
                db.delete("wear_in_flight_batches", null, null)
                db.delete("wear_seen_record_ids", null, null)
                db.setTransactionSuccessful()
            } finally {
                db.endTransaction()
            }
        }
    }

    fun getLastAppliedCommandSeq(lane: String? = null): Long = synchronized(lock) {
        val key = if (lane.isNullOrBlank()) KEY_LAST_COMMAND_SEQ else "${KEY_LAST_COMMAND_SEQ}_$lane"
        prefs.getLong(key, 0L)
    }

    fun getProcessedCommandIds(): Set<String> = synchronized(lock) {
        loadStringListLocked(KEY_PROCESSED_COMMAND_IDS).toSet()
    }

    fun recordProcessedCommand(commandId: String, commandSeq: Long, lane: String? = null) = synchronized(lock) {
        val ids = loadStringListLocked(KEY_PROCESSED_COMMAND_IDS)
        if (commandId !in ids) {
            ids.add(commandId)
            while (ids.size > MAX_PROCESSED_COMMANDS) {
                ids.removeAt(0)
            }
        }
        val key = if (lane.isNullOrBlank()) KEY_LAST_COMMAND_SEQ else "${KEY_LAST_COMMAND_SEQ}_$lane"
        val prevSeq = prefs.getLong(key, 0L)
        val nextSeq = maxOf(prevSeq, commandSeq)
        val editor = prefs.edit()
            .putString(KEY_PROCESSED_COMMAND_IDS, JSONArray(ids).toString())
            .putLong(key, nextSeq)
        if (!lane.isNullOrBlank()) {
            val prevGlobal = prefs.getLong(KEY_LAST_COMMAND_SEQ, 0L)
            editor.putLong(KEY_LAST_COMMAND_SEQ, maxOf(prevGlobal, commandSeq))
        }
        editor.apply()
    }

    fun isHrDesiredActive(): Boolean = synchronized(lock) {
        prefs.getBoolean(KEY_HR_DESIRED_ACTIVE, false)
    }

    fun setHrDesiredActive(active: Boolean, cadenceSeconds: Int? = null) = synchronized(lock) {
        val editor = prefs.edit().putBoolean(KEY_HR_DESIRED_ACTIVE, active)
        if (!active) {
            editor.remove(KEY_FGS_RECOVERY_NEEDED)
            editor.remove(KEY_FGS_RECOVERY_REASON)
        }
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

    fun isFgsRecoveryNeeded(): Boolean = synchronized(lock) {
        prefs.getBoolean(KEY_FGS_RECOVERY_NEEDED, false)
    }

    fun getFgsRecoveryReason(): String? = synchronized(lock) {
        sanitizeNullableField(prefs.getString(KEY_FGS_RECOVERY_REASON, null))
    }

    fun setFgsRecoveryNeeded(needed: Boolean, reason: String? = null) = synchronized(lock) {
        val editor = prefs.edit().putBoolean(KEY_FGS_RECOVERY_NEEDED, needed)
        val cleanReason = sanitizeNullableField(reason)
        if (needed && cleanReason != null) {
            editor.putString(KEY_FGS_RECOVERY_REASON, cleanReason)
        } else {
            editor.remove(KEY_FGS_RECOVERY_REASON)
        }
        editor.apply()
    }

    fun getFlushCadenceSeconds(): Int = synchronized(lock) {
        prefs.getInt(KEY_FLUSH_CADENCE_SEC, WearTransportPaths.DEFAULT_FLUSH_CADENCE_SEC)
    }

    fun getMonitoringMode(): String = synchronized(lock) {
        prefs.getString(KEY_MONITORING_MODE, "normal")?.takeIf { it.isNotBlank() } ?: "normal"
    }

    fun getActiveSessionId(): String? = synchronized(lock) {
        sanitizeNullableField(prefs.getString(KEY_ACTIVE_SESSION_ID, null))
    }

    fun getFlushSchedulerOwner(): String = synchronized(lock) {
        sanitizeNullableField(prefs.getString(KEY_FLUSH_SCHEDULER_OWNER, null))
            ?.lowercase()
            ?.takeIf { it == "phone_datalayer" || it == "watch_local" }
            ?: "watch_local"
    }

    fun setFlushSchedulerOwner(owner: String) = synchronized(lock) {
        val normalized = if (owner.trim().lowercase() == "phone_datalayer") {
            "phone_datalayer"
        } else {
            "watch_local"
        }
        prefs.edit().putString(KEY_FLUSH_SCHEDULER_OWNER, normalized).apply()
    }

    fun setMonitoringMode(
        mode: String,
        cadenceSeconds: Int,
        thresholds: WearObservationThresholds?,
        activeSessionId: String? = null,
    ) = synchronized(lock) {
        val cleanSession = sanitizeNullableField(activeSessionId)
        val editor = prefs.edit()
            .putString(KEY_MONITORING_MODE, mode.trim().lowercase().ifBlank { "normal" })
            .putInt(
                KEY_FLUSH_CADENCE_SEC,
                cadenceSeconds.coerceIn(
                    WearTransportPaths.MIN_FLUSH_CADENCE_SEC,
                    WearTransportPaths.MAX_FLUSH_CADENCE_SEC,
                ),
            )
        if (cleanSession != null) {
            editor.putString(KEY_ACTIVE_SESSION_ID, cleanSession)
        } else {
            editor.remove(KEY_ACTIVE_SESSION_ID)
        }
        if (thresholds != null) {
            editor.putString(KEY_OBSERVATION_THRESHOLDS_JSON, thresholds.toJson().toString())
        }
        editor.apply()
    }

    fun getObservationThresholds(): WearObservationThresholds = synchronized(lock) {
        val raw = prefs.getString(KEY_OBSERVATION_THRESHOLDS_JSON, null)
        if (raw.isNullOrBlank()) return@synchronized WearObservationThresholds()
        try {
            WearObservationThresholds.fromJson(JSONObject(raw)) ?: WearObservationThresholds()
        } catch (_: Throwable) {
            WearObservationThresholds()
        }
    }

    fun isWorkoutRequestHandled(requestId: String): Boolean = synchronized(lock) {
        requestId.trim() in loadStringListLocked(KEY_HANDLED_WORKOUT_REQ_IDS)
    }

    fun markWorkoutRequestHandled(requestId: String) = synchronized(lock) {
        val clean = requestId.trim()
        if (clean.isEmpty()) return@synchronized
        val ids = loadStringListLocked(KEY_HANDLED_WORKOUT_REQ_IDS)
        if (clean !in ids) {
            ids.add(clean)
            while (ids.size > MAX_PROCESSED_COMMANDS) {
                ids.removeAt(0)
            }
            prefs.edit().putString(KEY_HANDLED_WORKOUT_REQ_IDS, JSONArray(ids).toString()).apply()
        }
    }

    // --- HR-02A Aggregated Diagnostics & Degradation State ---

    fun recordSdkCallbackMetrics(rawCount: Int, invalidCount: Int, validCount: Int) = synchronized(lock) {
        if (rawCount <= 0 && invalidCount <= 0 && validCount <= 0) return@synchronized
        val cur = loadPipelineCountersLocked()
        savePipelineCountersLocked(
            cur.copy(
                sdkRawCount = cur.sdkRawCount + rawCount.coerceAtLeast(0),
                sdkInvalidCount = cur.sdkInvalidCount + invalidCount.coerceAtLeast(0),
                sdkValidCount = cur.sdkValidCount + validCount.coerceAtLeast(0),
            )
        )
    }

    fun getPipelineCounters(): WearPipelineCounters = synchronized(lock) {
        loadPipelineCountersLocked()
    }

    fun getDegradationState(): WearQueueDegradationState = synchronized(lock) {
        loadDegradationStateLocked()
    }

    /**
     * Appends a single telemetry record to the compact SQLite queue, deduplicating by `recordId`.
     */
    fun enqueueRecord(record: WearTelemetryRecord): Boolean = enqueueRecords(listOf(record)) > 0

    /**
     * Enqueues a batch of telemetry records atomically in one SQLite transaction.
     * - Deduplicates by `recordId` without dropping independent consecutive readings.
     * - NEVER silently evicts unacknowledged data during normal operation (capacity = 86,400 = 24h @ 1 Hz).
     * - ONLY on physical exhaustion (capacity reached or disk full / low headroom) does it record
     *   explicit `overflow_count`, `gap_from_utc_ms`, `gap_to_utc_ms`, `reason`, and `monitoring_degraded = true`.
     */
    fun enqueueRecords(newRecords: List<WearTelemetryRecord>): Int = synchronized(lock) {
        if (newRecords.isEmpty()) return@synchronized 0
        val db = writableDbLocked()
        val patientHash = prefs.getString(KEY_BOUND_PATIENT_HASH, null).orEmpty()
        val nowMs = System.currentTimeMillis()
        var added = 0
        var committedEviction: WatchEvictionSummary? = null

        try {
            val usableBytes = runCatching { appContext.filesDir.usableSpace }.getOrDefault(Long.MAX_VALUE)
            val lowDisk = usableBytes < WearSafeQueueOverflowPolicy.WATCH_MIN_FREE_DISK_BYTES

            db.beginTransaction()
            try {
                val countBeforeInsert = db.rawQuery("SELECT COUNT(*) FROM wear_telemetry_records", null).use { c ->
                    if (c.moveToFirst()) c.getInt(0) else 0
                }
                for (record in newRecords) {
                    if (isRecordSeenLocked(db, record.recordId)) continue
                    val inserted = insertRecordLocked(db, record, patientHash, batchId = null)
                    if (inserted) {
                        markRecordSeenLocked(db, record.recordId, nowMs)
                        added++
                    }
                }
                if (added > 0) {
                    val effectiveCap = if (lowDisk) {
                        minOf(WearSafeQueueOverflowPolicy.WATCH_COMPACT_SQLITE_CAPACITY_RECORDS, countBeforeInsert)
                    } else {
                        WearSafeQueueOverflowPolicy.WATCH_COMPACT_SQLITE_CAPACITY_RECORDS
                    }
                    val reason = if (lowDisk) "watch_low_disk_space" else "watch_queue_capacity_exhausted"
                    committedEviction = enforceUnacknowledgedCapacityInTxLocked(
                        db = db,
                        maxCap = effectiveCap,
                        reason = reason,
                    )
                    pruneSeenRecordIdsLocked(db)
                }
                db.setTransactionSuccessful()
            } finally {
                db.endTransaction()
            }
        } catch (full: SQLiteFullException) {
            // Transaction rolled back cleanly -> zero double-loss; explicitly record incoming loss.
            added = 0
            committedEviction = null
            Log.e(TAG, "Watch SQLite storage full during enqueue (${newRecords.size} records)", full)
            val lostTs = newRecords.map { it.measuredAtUtcMs }
            val updated = WearSafeQueueOverflowPolicy.recordExplicitLoss(
                current = loadDegradationStateLocked(),
                lostTimestampsUtcMs = lostTs,
                lostCountOverride = newRecords.size.toLong(),
                reason = "watch_disk_full",
                source = "watch_queue",
            )
            saveDegradationStateLocked(updated)
            val c = loadPipelineCountersLocked()
            savePipelineCountersLocked(c.copy(overflowCount = updated.totalOverflowCount))
        }

        // Persist SharedPreferences degradation & counters strictly AFTER SQLite transaction commit!
        committedEviction?.let { ev ->
            val updatedDeg = WearSafeQueueOverflowPolicy.recordExplicitLoss(
                current = loadDegradationStateLocked(),
                lostTimestampsUtcMs = ev.evictedTimestamps,
                reason = ev.reason,
                source = "watch_queue",
            )
            saveDegradationStateLocked(updatedDeg)
            val counters = loadPipelineCountersLocked()
            savePipelineCountersLocked(counters.copy(overflowCount = updatedDeg.totalOverflowCount))
            Log.w(
                TAG,
                "EXPLICIT QUEUE OVERFLOW (${ev.reason}): evicted=${ev.evictedTimestamps.size} " +
                    "totalOverflow=${updatedDeg.totalOverflowCount} " +
                    "gap=[${updatedDeg.gapFromUtcMs}..${updatedDeg.gapToUtcMs}]",
            )
        }

        if (added > 0) {
            val c = loadPipelineCountersLocked()
            savePipelineCountersLocked(c.copy(queuedCount = c.queuedCount + added))
        }
        added
    }

    /**
     * Packages queued records into durable in-flight SQLite batches respecting both
     * [maxRecordsPerBatch] (350) and [maxPayloadBytes] (72 KB safe margin under Wear OS 100 KB limit).
     * NEVER silently drops older in-flight batches!
     */
    fun promoteQueuedRecordsToBatches(
        nowUtcMs: Long,
        maxRecordsPerBatch: Int = 350,
        maxPayloadBytes: Int = 72_000,
        deliveryMode: String = "scheduled_batch",
        scheduledFlushAtUtcMs: Long? = null,
        actualFlushAtUtcMs: Long? = null,
        schedulerDelayMs: Long? = null,
        sdkCallbackDelayMs: Long? = null,
        sdkFlushCompletedDelayMs: Long? = null,
        flushCycleId: String? = null,
        sdkCallbackCount: Int? = null,
        schedulerDiagnosticsJson: String? = null,
    ): List<PendingTelemetryBatch> = synchronized(lock) {
        val db = writableDbLocked()
        val patientHash = prefs.getString(KEY_BOUND_PATIENT_HASH, null).orEmpty()
        val monitoringMode = prefs.getString(KEY_MONITORING_MODE, "normal")?.ifBlank { "normal" } ?: "normal"
        val plannedCadence = prefs.getInt(KEY_FLUSH_CADENCE_SEC, WearTransportPaths.DEFAULT_FLUSH_CADENCE_SEC)
        val activeSession = sanitizeNullableField(prefs.getString(KEY_ACTIVE_SESSION_ID, null))

        val queued = loadRecordsByBatchLocked(db, batchId = null)
        if (queued.isNotEmpty()) {
            val chunks = mutableListOf<List<WearTelemetryRecord>>()
            var currentChunk = mutableListOf<WearTelemetryRecord>()
            var currentChunkCycle: String? = null
            var currentBytes = 768 // envelope + diagnostics header budget
            for (rec in queued) {
                val recCycle = sanitizeNullableField(rec.medicalCycleId)
                val estBytes = rec.toJson(nowUtcMs, deliveryMode).toString().length + 4
                // HR-03A (G-04 / §4): NEVER mix records from different medical_cycle_ids (or legacy null vs known)
                // inside the same outbound Wear batch.
                val cycleBoundaryChanged = currentChunk.isNotEmpty() && recCycle != currentChunkCycle
                if (currentChunk.isNotEmpty() &&
                    (cycleBoundaryChanged || currentChunk.size >= maxRecordsPerBatch || currentBytes + estBytes > maxPayloadBytes)
                ) {
                    chunks.add(currentChunk)
                    currentChunk = mutableListOf()
                    currentBytes = 768
                }
                if (currentChunk.isEmpty()) {
                    currentChunkCycle = recCycle
                }
                currentChunk.add(rec)
                currentBytes += estBytes
            }
            if (currentChunk.isNotEmpty()) {
                chunks.add(currentChunk)
            }

            val degradation = loadDegradationStateLocked()
            val shouldAttachGap = degradation.hasUnreportedGap() && !hasInFlightBatchReportingGapLocked(db)

            db.beginTransaction()
            try {
                for ((idx, chunk) in chunks.withIndex()) {
                    val minTs = chunk.minOfOrNull { it.measuredAtUtcMs } ?: nowUtcMs
                    val maxTs = chunk.maxOfOrNull { it.measuredAtUtcMs } ?: nowUtcMs
                    val effectiveBatchMode =
                        if (deliveryMode == "live" && (chunk.size > 1 || (maxTs - minTs) > 15_000L)) {
                            "scheduled_batch"
                        } else {
                            deliveryMode
                        }
                    val batchId = "wb_${UUID.randomUUID().toString().replace("-", "").take(16)}"
                    val chunkCycleId = sanitizeNullableField(flushCycleId)
                        ?: chunk.firstNotNullOfOrNull { sanitizeNullableField(it.flushCycleId) }
                    val chunkMedicalCycleId = sanitizeNullableField(chunk.firstOrNull()?.medicalCycleId)
                    val attachGapHere = shouldAttachGap && idx == 0

                    val batchCv = ContentValues().apply {
                        put("batch_id", batchId)
                        put("patient_hash", patientHash)
                        put("created_at_utc_ms", nowUtcMs)
                        put("attempt_count", 0)
                        put("sent_counted", 0)
                        put("delivery_mode", effectiveBatchMode)
                        put("monitoring_mode", monitoringMode)
                        put("planned_cadence_seconds", plannedCadence)
                        if (activeSession != null) put("active_session_id", activeSession)
                        if (scheduledFlushAtUtcMs != null) put("scheduled_flush_at_utc_ms", scheduledFlushAtUtcMs)
                        if (actualFlushAtUtcMs != null) put("actual_flush_at_utc_ms", actualFlushAtUtcMs)
                        if (schedulerDelayMs != null) put("scheduler_delay_ms", schedulerDelayMs)
                        if (sdkCallbackDelayMs != null) put("sdk_callback_delay_ms", sdkCallbackDelayMs)
                        if (sdkFlushCompletedDelayMs != null) put("sdk_flush_completed_delay_ms", sdkFlushCompletedDelayMs)
                        if (chunkCycleId != null) put("flush_cycle_id", chunkCycleId)
                        if (chunkMedicalCycleId != null) put("medical_cycle_id", chunkMedicalCycleId)
                        if (sdkCallbackCount != null && sdkCallbackCount > 0) put("sdk_callback_count", sdkCallbackCount)
                        if (attachGapHere) {
                            put("reported_overflow_count", degradation.unreportedOverflowCount)
                            if (degradation.gapFromUtcMs != null) put("reported_gap_from_utc_ms", degradation.gapFromUtcMs)
                            if (degradation.gapToUtcMs != null) put("reported_gap_to_utc_ms", degradation.gapToUtcMs)
                            if (degradation.reason != null) put("reported_degradation_reason", degradation.reason)
                        } else {
                            put("reported_overflow_count", 0L)
                        }
                        sanitizeNullableField(schedulerDiagnosticsJson)?.let {
                            put("scheduler_diagnostics_json", it)
                        }
                    }
                    db.insertWithOnConflict("wear_in_flight_batches", null, batchCv, SQLiteDatabase.CONFLICT_REPLACE)

                    val updateCv = ContentValues().apply { put("batch_id", batchId) }
                    for (rec in chunk) {
                        db.update(
                            "wear_telemetry_records",
                            updateCv,
                            "record_id = ?",
                            arrayOf(rec.recordId),
                        )
                    }
                }
                db.setTransactionSuccessful()
            } finally {
                db.endTransaction()
            }
        }
        loadInFlightBatchesLocked(db)
    }

    fun getInFlightBatches(): List<PendingTelemetryBatch> = synchronized(lock) {
        loadInFlightBatchesLocked(readableDbLocked())
    }

    fun incrementBatchAttempt(batchId: String) = synchronized(lock) {
        val db = writableDbLocked()
        db.execSQL(
            "UPDATE wear_in_flight_batches SET attempt_count = attempt_count + 1 WHERE batch_id = ?",
            arrayOf(batchId),
        )
    }

    /**
     * Marks a batch as sent for aggregated `sent` diagnostics (counted once per batch, not on retries).
     */
    fun recordBatchSentOnce(batchId: String, recordCount: Int) = synchronized(lock) {
        if (recordCount <= 0) return@synchronized
        val db = writableDbLocked()
        var shouldCount = false
        db.rawQuery(
            "SELECT sent_counted FROM wear_in_flight_batches WHERE batch_id = ?",
            arrayOf(batchId),
        ).use { cursor ->
            if (cursor.moveToFirst() && cursor.getInt(0) == 0) {
                shouldCount = true
            }
        }
        if (shouldCount) {
            val cv = ContentValues().apply { put("sent_counted", 1) }
            db.update("wear_in_flight_batches", cv, "batch_id = ?", arrayOf(batchId))
            val cur = loadPipelineCountersLocked()
            savePipelineCountersLocked(cur.copy(sentCount = cur.sentCount + recordCount))
        }
    }

    fun acknowledgeBatch(batchId: String): Boolean = synchronized(lock) {
        val db = writableDbLocked()
        var reportedOverflow = 0L
        var batchExists = false
        db.rawQuery(
            "SELECT reported_overflow_count FROM wear_in_flight_batches WHERE batch_id = ?",
            arrayOf(batchId),
        ).use { c ->
            if (c.moveToFirst()) {
                batchExists = true
                reportedOverflow = c.getLong(0)
            }
        }
        if (!batchExists) return@synchronized false

        var deletedRecords = 0
        db.beginTransaction()
        try {
            deletedRecords = db.delete("wear_telemetry_records", "batch_id = ?", arrayOf(batchId))
            db.delete("wear_in_flight_batches", "batch_id = ?", arrayOf(batchId))
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }

        if (deletedRecords > 0) {
            val cur = loadPipelineCountersLocked()
            savePipelineCountersLocked(cur.copy(acknowledgedCount = cur.acknowledgedCount + deletedRecords))
        }
        if (reportedOverflow > 0L) {
            val deg = loadDegradationStateLocked()
            val remaining = (deg.unreportedOverflowCount - reportedOverflow).coerceAtLeast(0L)
            saveDegradationStateLocked(
                deg.copy(
                    unreportedOverflowCount = remaining,
                    // Keep totalOverflowCount & monitoringDegraded visible for session truthfulness
                    monitoringDegraded = deg.totalOverflowCount > 0L,
                )
            )
        }
        true
    }

    fun pendingRecordCount(): Int = synchronized(lock) {
        val db = readableDbLocked()
        db.rawQuery("SELECT COUNT(*) FROM wear_telemetry_records", null).use { c ->
            if (c.moveToFirst()) c.getInt(0) else 0
        }
    }

    fun inFlightBatchCount(): Int = synchronized(lock) {
        val db = readableDbLocked()
        db.rawQuery("SELECT COUNT(*) FROM wear_in_flight_batches", null).use { c ->
            if (c.moveToFirst()) c.getInt(0) else 0
        }
    }

    // --- Internal SQLite Helpers ---

    private fun isRecordSeenLocked(db: SQLiteDatabase, recordId: String): Boolean {
        db.rawQuery(
            "SELECT 1 FROM wear_seen_record_ids WHERE record_id = ? LIMIT 1",
            arrayOf(recordId),
        ).use { c ->
            return c.moveToFirst()
        }
    }

    private fun markRecordSeenLocked(db: SQLiteDatabase, recordId: String, nowMs: Long) {
        val cv = ContentValues().apply {
            put("record_id", recordId)
            put("seen_at_utc_ms", nowMs)
        }
        db.insertWithOnConflict("wear_seen_record_ids", null, cv, SQLiteDatabase.CONFLICT_IGNORE)
    }

    private fun insertRecordLocked(
        db: SQLiteDatabase,
        rec: WearTelemetryRecord,
        patientHash: String,
        batchId: String?,
    ): Boolean {
        val cv = ContentValues().apply {
            put("record_id", rec.recordId)
            put("patient_hash", patientHash)
            put("metric_type", rec.metricType)
            put("measured_at_utc_ms", rec.measuredAtUtcMs)
            if (rec.pulseBpm != null) put("pulse_bpm", rec.pulseBpm) else putNull("pulse_bpm")
            if (rec.spo2Percent != null) put("spo2_percent", rec.spo2Percent) else putNull("spo2_percent")
            put("unit", rec.unit)
            put("sensor_status_code", rec.sensorStatusCode)
            put("sensor_quality", rec.sensorQuality)
            if (rec.ibiMsList.isNotEmpty()) {
                put("ibi_csv", rec.ibiMsList.joinToString(","))
            } else {
                putNull("ibi_csv")
            }
            put("ibi_valid_count", rec.ibiValidCount)
            if (rec.diagnosticRmssdMs != null) put("diagnostic_rmssd_ms", rec.diagnosticRmssdMs) else putNull("diagnostic_rmssd_ms")
            if (rec.accuracyFlag != null) put("accuracy_flag", rec.accuracyFlag) else putNull("accuracy_flag")
            sanitizeNullableField(rec.commandId)?.let { put("command_id", it) } ?: putNull("command_id")
            put("screen_interactive", if (rec.screenInteractiveAtCapture) 1 else 0)
            put("watch_model", rec.watchModel)
            sanitizeNullableField(rec.monitoringMode)?.let { put("monitoring_mode", it) } ?: putNull("monitoring_mode")
            if (rec.plannedCadenceSeconds != null) put("planned_cadence_sec", rec.plannedCadenceSeconds) else putNull("planned_cadence_sec")
            sanitizeNullableField(rec.activeSessionId)?.let { put("active_session_id", it) } ?: putNull("active_session_id")
            if (rec.sdkCallbackAtUtcMs != null && rec.sdkCallbackAtUtcMs > 0L) {
                put("sdk_callback_at_utc_ms", rec.sdkCallbackAtUtcMs)
            } else {
                putNull("sdk_callback_at_utc_ms")
            }
            sanitizeNullableField(rec.flushCycleId)?.let { put("flush_cycle_id", it) } ?: putNull("flush_cycle_id")
            sanitizeNullableField(rec.medicalCycleId)?.let { put("medical_cycle_id", it) } ?: putNull("medical_cycle_id")
            if (batchId != null) put("batch_id", batchId) else putNull("batch_id")
        }
        val rowId = db.insertWithOnConflict("wear_telemetry_records", null, cv, SQLiteDatabase.CONFLICT_IGNORE)
        return rowId != -1L
    }

    private data class WatchEvictionSummary(
        val evictedTimestamps: List<Long>,
        val reason: String,
    )

    /**
     * Enforces [maxCap] strictly INSIDE the active SQLite transaction using a single parameterized
     * priority query (zero `NOT IN` interpolation, zero AST limit risk). Returns eviction metadata
     * for post-commit SharedPreferences persistence so DB rollback never creates split-brain state.
     */
    private fun enforceUnacknowledgedCapacityInTxLocked(
        db: SQLiteDatabase,
        maxCap: Int = WearSafeQueueOverflowPolicy.WATCH_COMPACT_SQLITE_CAPACITY_RECORDS,
        reason: String = "watch_queue_capacity_exhausted",
    ): WatchEvictionSummary? {
        val total = db.rawQuery("SELECT COUNT(*) FROM wear_telemetry_records", null).use { c ->
            if (c.moveToFirst()) c.getInt(0) else 0
        }
        val excess = total - maxCap
        if (excess <= 0) return null

        val thresholds = getObservationThresholds()
        val evictedRowIds = mutableListOf<Long>()
        val evictedTimestamps = mutableListOf<Long>()
        val affectedBatches = mutableSetOf<String>()

        db.rawQuery(
            """
            SELECT row_id, measured_at_utc_ms, batch_id
            FROM wear_telemetry_records
            ORDER BY
                CASE
                    WHEN metric_type = 'heart_rate' AND (pulse_bpm IS NULL OR (pulse_bpm > ? AND pulse_bpm < ?)) THEN 0
                    WHEN metric_type = 'heart_rate' THEN 1
                    ELSE 2
                END ASC,
                CASE WHEN batch_id IS NULL THEN 0 ELSE 1 END ASC,
                measured_at_utc_ms ASC,
                row_id ASC
            LIMIT ?
            """.trimIndent(),
            arrayOf(
                thresholds.criticalLowBpm.toString(),
                thresholds.criticalHighBpm.toString(),
                excess.toString(),
            ),
        ).use { c ->
            while (c.moveToNext()) {
                evictedRowIds.add(c.getLong(0))
                evictedTimestamps.add(c.getLong(1))
                if (!c.isNull(2)) affectedBatches.add(c.getString(2))
            }
        }

        if (evictedRowIds.isEmpty()) return null

        for (chunk in evictedRowIds.chunked(400)) {
            val placeholders = chunk.joinToString(",") { "?" }
            db.delete(
                "wear_telemetry_records",
                "row_id IN ($placeholders)",
                chunk.map { it.toString() }.toTypedArray(),
            )
        }
        // Remove any in-flight batch header whose records were all evicted
        for (bid in affectedBatches) {
            val rem = db.rawQuery(
                "SELECT COUNT(*) FROM wear_telemetry_records WHERE batch_id = ?",
                arrayOf(bid),
            ).use { c -> if (c.moveToFirst()) c.getInt(0) else 0 }
            if (rem == 0) {
                db.delete("wear_in_flight_batches", "batch_id = ?", arrayOf(bid))
            }
        }
        return WatchEvictionSummary(evictedTimestamps = evictedTimestamps, reason = reason)
    }

    private fun pruneSeenRecordIdsLocked(db: SQLiteDatabase) {
        val count = db.rawQuery("SELECT COUNT(*) FROM wear_seen_record_ids", null).use { c ->
            if (c.moveToFirst()) c.getInt(0) else 0
        }
        val excess = count - MAX_SEEN_RECORD_IDS
        if (excess > 0) {
            db.execSQL(
                "DELETE FROM wear_seen_record_ids WHERE row_id IN " +
                    "(SELECT row_id FROM wear_seen_record_ids ORDER BY row_id ASC LIMIT ?)",
                arrayOf(excess),
            )
        }
    }

    private fun hasInFlightBatchReportingGapLocked(db: SQLiteDatabase): Boolean {
        db.rawQuery(
            "SELECT 1 FROM wear_in_flight_batches WHERE reported_overflow_count > 0 LIMIT 1",
            null,
        ).use { c -> return c.moveToFirst() }
    }

    private fun loadRecordsByBatchLocked(
        db: SQLiteDatabase,
        batchId: String?,
    ): MutableList<WearTelemetryRecord> {
        val out = mutableListOf<WearTelemetryRecord>()
        val selection = if (batchId == null) "batch_id IS NULL" else "batch_id = ?"
        val args = if (batchId == null) null else arrayOf(batchId)
        db.rawQuery(
            """
            SELECT record_id, metric_type, measured_at_utc_ms, pulse_bpm, spo2_percent,
                   unit, sensor_status_code, sensor_quality, ibi_csv, ibi_valid_count,
                   diagnostic_rmssd_ms, accuracy_flag, command_id, screen_interactive,
                   watch_model, monitoring_mode, planned_cadence_sec, active_session_id,
                   sdk_callback_at_utc_ms, flush_cycle_id, medical_cycle_id
            FROM wear_telemetry_records
            WHERE $selection
            ORDER BY measured_at_utc_ms ASC, row_id ASC
            """.trimIndent(),
            args,
        ).use { c ->
            while (c.moveToNext()) {
                val ibiRaw = if (c.isNull(8)) null else c.getString(8)
                val ibis = if (!ibiRaw.isNullOrBlank()) {
                    ibiRaw.split(",").mapNotNull { it.trim().toIntOrNull() }.filter { it > 0 }
                } else {
                    emptyList()
                }
                out.add(
                    WearTelemetryRecord(
                        recordId = c.getString(0),
                        metricType = c.getString(1),
                        measuredAtUtcMs = c.getLong(2),
                        pulseBpm = if (c.isNull(3)) null else c.getInt(3),
                        spo2Percent = if (c.isNull(4)) null else c.getInt(4),
                        unit = c.getString(5),
                        sensorStatusCode = c.getInt(6),
                        sensorQuality = c.getString(7),
                        ibiMsList = ibis,
                        ibiValidCount = c.getInt(9),
                        diagnosticRmssdMs = if (c.isNull(10)) null else c.getDouble(10),
                        accuracyFlag = if (c.isNull(11)) null else c.getInt(11),
                        commandId = if (c.isNull(12)) null else sanitizeNullableField(c.getString(12)),
                        screenInteractiveAtCapture = c.getInt(13) != 0,
                        watchModel = c.getString(14) ?: "",
                        monitoringMode = if (c.isNull(15)) null else sanitizeNullableField(c.getString(15)),
                        plannedCadenceSeconds = if (c.isNull(16)) null else c.getInt(16),
                        activeSessionId = if (c.isNull(17)) null else sanitizeNullableField(c.getString(17)),
                        sdkCallbackAtUtcMs = if (c.isNull(18)) null else c.getLong(18),
                        flushCycleId = if (c.isNull(19)) null else sanitizeNullableField(c.getString(19)),
                        medicalCycleId = if (c.isNull(20)) null else sanitizeNullableField(c.getString(20)),
                    )
                )
            }
        }
        return out
    }

    private fun loadInFlightBatchesLocked(db: SQLiteDatabase): MutableList<PendingTelemetryBatch> {
        val out = mutableListOf<PendingTelemetryBatch>()
        val counters = loadPipelineCountersLocked()
        val currentDeg = loadDegradationStateLocked()
        db.rawQuery(
            """
            SELECT batch_id, patient_hash, created_at_utc_ms, attempt_count, delivery_mode,
                   monitoring_mode, planned_cadence_seconds, active_session_id,
                   scheduled_flush_at_utc_ms, actual_flush_at_utc_ms, scheduler_delay_ms,
                   sdk_callback_delay_ms, sdk_flush_completed_delay_ms, flush_cycle_id,
                   sdk_callback_count, reported_overflow_count, reported_gap_from_utc_ms,
                   reported_gap_to_utc_ms, reported_degradation_reason, scheduler_diagnostics_json,
                   medical_cycle_id
            FROM wear_in_flight_batches
            ORDER BY created_at_utc_ms ASC
            """.trimIndent(),
            null,
        ).use { c ->
            while (c.moveToNext()) {
                val batchId = c.getString(0)
                val recs = loadRecordsByBatchLocked(db, batchId)
                if (recs.isEmpty()) continue
                val repOverflow = c.getLong(15)
                val batchDeg = if (repOverflow > 0L) {
                    WearQueueDegradationState(
                        monitoringDegraded = true,
                        unreportedOverflowCount = repOverflow,
                        totalOverflowCount = maxOf(currentDeg.totalOverflowCount, repOverflow),
                        gapFromUtcMs = if (c.isNull(16)) null else c.getLong(16),
                        gapToUtcMs = if (c.isNull(17)) null else c.getLong(17),
                        reason = if (c.isNull(18)) null else sanitizeNullableField(c.getString(18)),
                        source = "watch_queue",
                    )
                } else if (currentDeg.monitoringDegraded) {
                    currentDeg.copy(unreportedOverflowCount = 0L)
                } else {
                    null
                }
                out.add(
                    PendingTelemetryBatch(
                        batchId = batchId,
                        patientHash = c.getString(1) ?: "",
                        createdAtUtcMs = c.getLong(2),
                        records = recs,
                        attemptCount = c.getInt(3),
                        deliveryMode = c.getString(4)?.ifBlank { "scheduled_batch" } ?: "scheduled_batch",
                        monitoringMode = c.getString(5)?.ifBlank { "normal" } ?: "normal",
                        plannedCadenceSeconds = c.getInt(6),
                        activeSessionId = if (c.isNull(7)) null else sanitizeNullableField(c.getString(7)),
                        scheduledFlushAtUtcMs = if (c.isNull(8)) null else c.getLong(8),
                        actualFlushAtUtcMs = if (c.isNull(9)) null else c.getLong(9),
                        schedulerDelayMs = if (c.isNull(10)) null else c.getLong(10),
                        sdkCallbackDelayMs = if (c.isNull(11)) null else c.getLong(11),
                        sdkFlushCompletedDelayMs = if (c.isNull(12)) null else c.getLong(12),
                        flushCycleId = if (c.isNull(13)) null else sanitizeNullableField(c.getString(13)),
                        sdkCallbackCount = if (c.isNull(14)) null else c.getInt(14),
                        queueDegradation = batchDeg,
                        pipelineCounters = counters,
                        schedulerDiagnosticsJson = if (c.isNull(19)) null else sanitizeNullableField(c.getString(19)),
                        medicalCycleId = if (c.isNull(20)) null else sanitizeNullableField(c.getString(20)),
                    )
                )
            }
        }
        return out
    }

    private fun migrateLegacyJsonFilesLocked(db: SQLiteDatabase) {
        val patientHash = prefs.getString(KEY_BOUND_PATIENT_HASH, null).orEmpty()
        val nowMs = System.currentTimeMillis()
        var migratedAny = false

        // Migrate legacy seen IDs from SharedPreferences
        val legacySeen = loadStringListLocked(KEY_SEEN_RECORD_IDS)
        // Migrate legacy pending JSON
        val pendingRaw = runCatching {
            if (legacyPendingRecordsFile.exists()) legacyPendingRecordsFile.readText(Charsets.UTF_8) else null
        }.getOrNull() ?: prefs.getString(KEY_PENDING_RECORDS, null)
        // Migrate legacy in-flight JSON
        val inFlightRaw = runCatching {
            if (legacyInFlightBatchesFile.exists()) legacyInFlightBatchesFile.readText(Charsets.UTF_8) else null
        }.getOrNull() ?: prefs.getString(KEY_IN_FLIGHT_BATCHES, null)

        if (legacySeen.isEmpty() && pendingRaw.isNullOrBlank() && inFlightRaw.isNullOrBlank()) {
            return
        }

        db.beginTransaction()
        try {
            for (seenId in legacySeen) {
                markRecordSeenLocked(db, seenId, nowMs)
            }
            if (!pendingRaw.isNullOrBlank()) {
                runCatching {
                    val arr = JSONArray(pendingRaw)
                    for (i in 0 until arr.length()) {
                        val rec = arr.optJSONObject(i)?.let { WearTelemetryRecord.fromJson(it) } ?: continue
                        if (insertRecordLocked(db, rec, patientHash, batchId = null)) {
                            markRecordSeenLocked(db, rec.recordId, nowMs)
                            migratedAny = true
                        }
                    }
                }
            }
            if (!inFlightRaw.isNullOrBlank()) {
                runCatching {
                    val arr = JSONArray(inFlightRaw)
                    for (i in 0 until arr.length()) {
                        val bObj = arr.optJSONObject(i) ?: continue
                        val bid = bObj.optNonNullString("batch_id") ?: continue
                        val recArr = bObj.optJSONArray("records") ?: continue
                        var insertedRecs = 0
                        for (j in 0 until recArr.length()) {
                            val rec = recArr.optJSONObject(j)?.let { WearTelemetryRecord.fromJson(it) } ?: continue
                            if (insertRecordLocked(db, rec, bObj.optString("patient_hash", patientHash), batchId = bid)) {
                                markRecordSeenLocked(db, rec.recordId, nowMs)
                                insertedRecs++
                            }
                        }
                        if (insertedRecs > 0) {
                            val cv = ContentValues().apply {
                                put("batch_id", bid)
                                put("patient_hash", bObj.optString("patient_hash", patientHash))
                                put("created_at_utc_ms", bObj.optLong("created_at_utc_ms", nowMs))
                                put("attempt_count", bObj.optInt("attempt_count", 0))
                                put("sent_counted", 0)
                                put("delivery_mode", bObj.optNonNullString("delivery_mode") ?: "scheduled_batch")
                                put("monitoring_mode", bObj.optNonNullString("monitoring_mode") ?: "normal")
                                put("planned_cadence_seconds", bObj.optInt("planned_cadence_seconds", WearTransportPaths.DEFAULT_FLUSH_CADENCE_SEC))
                                bObj.optNonNullString("active_session_id")?.let { put("active_session_id", it) }
                                if (bObj.has("scheduled_flush_at_utc_ms") && !bObj.isNull("scheduled_flush_at_utc_ms")) {
                                    put("scheduled_flush_at_utc_ms", bObj.optLong("scheduled_flush_at_utc_ms"))
                                }
                                if (bObj.has("actual_flush_at_utc_ms") && !bObj.isNull("actual_flush_at_utc_ms")) {
                                    put("actual_flush_at_utc_ms", bObj.optLong("actual_flush_at_utc_ms"))
                                }
                                if (bObj.has("scheduler_delay_ms") && !bObj.isNull("scheduler_delay_ms")) {
                                    put("scheduler_delay_ms", bObj.optLong("scheduler_delay_ms"))
                                }
                                if (bObj.has("sdk_callback_delay_ms") && !bObj.isNull("sdk_callback_delay_ms")) {
                                    put("sdk_callback_delay_ms", bObj.optLong("sdk_callback_delay_ms"))
                                }
                                put("reported_overflow_count", 0L)
                            }
                            db.insertWithOnConflict("wear_in_flight_batches", null, cv, SQLiteDatabase.CONFLICT_IGNORE)
                            migratedAny = true
                        }
                    }
                }
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }

        // Remove legacy files/keys after committed migration
        runCatching { legacyPendingRecordsFile.delete() }
        runCatching { legacyInFlightBatchesFile.delete() }
        prefs.edit()
            .remove(KEY_PENDING_RECORDS)
            .remove(KEY_IN_FLIGHT_BATCHES)
            .remove(KEY_SEEN_RECORD_IDS)
            .apply()
        if (migratedAny) {
            Log.i(TAG, "Migrated legacy Watch telemetry JSON queue into compact SQLite store")
        }
    }

    private fun loadDegradationStateLocked(): WearQueueDegradationState {
        val raw = prefs.getString(KEY_DEGRADATION_STATE_JSON, null) ?: return WearQueueDegradationState()
        return runCatching { WearQueueDegradationState.fromJson(JSONObject(raw)) }
            .getOrDefault(WearQueueDegradationState())
    }

    private fun saveDegradationStateLocked(state: WearQueueDegradationState) {
        prefs.edit().putString(KEY_DEGRADATION_STATE_JSON, state.toJson().toString()).apply()
    }

    private fun loadPipelineCountersLocked(): WearPipelineCounters {
        val raw = prefs.getString(KEY_PIPELINE_COUNTERS_JSON, null) ?: return WearPipelineCounters()
        return runCatching { WearPipelineCounters.fromJson(JSONObject(raw)) }
            .getOrDefault(WearPipelineCounters())
    }

    private fun savePipelineCountersLocked(counters: WearPipelineCounters) {
        prefs.edit().putString(KEY_PIPELINE_COUNTERS_JSON, counters.toJson().toString()).apply()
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

    companion object {
        private const val TAG = "AegisWearQueueStore"
        private const val PREFS_NAME = "aegis_wear_s4b_transport_v1"
        private const val KEY_BOUND_PATIENT_HASH = "bound_patient_hash"
        private const val KEY_BOUND_AT_UTC_MS = "bound_at_utc_ms"
        private const val KEY_BOUND_CYCLE_ID = "bound_cycle_id"
        private const val KEY_LAST_COMMAND_SEQ = "last_command_seq"
        private const val KEY_PROCESSED_COMMAND_IDS = "processed_command_ids"
        private const val KEY_PENDING_RECORDS = "pending_records"
        private const val KEY_IN_FLIGHT_BATCHES = "in_flight_batches"
        private const val KEY_SEEN_RECORD_IDS = "seen_record_ids"
        private const val KEY_HR_DESIRED_ACTIVE = "hr_desired_active"
        private const val KEY_FLUSH_CADENCE_SEC = "flush_cadence_sec"
        private const val KEY_MONITORING_MODE = "monitoring_mode"
        private const val KEY_FLUSH_SCHEDULER_OWNER = "flush_scheduler_owner"
        private const val KEY_ACTIVE_SESSION_ID = "active_session_id"
        private const val KEY_OBSERVATION_THRESHOLDS_JSON = "observation_thresholds_json"
        private const val KEY_HANDLED_WORKOUT_REQ_IDS = "handled_workout_req_ids"
        private const val KEY_DEGRADATION_STATE_JSON = "hr02a_degradation_state_json"
        private const val KEY_PIPELINE_COUNTERS_JSON = "hr02a_pipeline_counters_json"
        private const val KEY_FGS_RECOVERY_NEEDED = "tech01a_fgs_recovery_needed"
        private const val KEY_FGS_RECOVERY_REASON = "tech01a_fgs_recovery_reason"

        private const val MAX_PROCESSED_COMMANDS = 100
        private const val MAX_SEEN_RECORD_IDS = 100_000
    }
}
