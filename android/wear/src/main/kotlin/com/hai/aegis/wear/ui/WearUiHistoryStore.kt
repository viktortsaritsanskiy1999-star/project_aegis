package com.hai.aegis.wear.ui

import android.content.ContentValues
import android.content.Context
import android.content.SharedPreferences
import android.database.DatabaseUtils
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import android.util.Log
import com.hai.aegis.wear.transport.WearWorkoutSeedStats
import com.hai.aegis.wear.transport.sanitizeNullableField
import org.json.JSONObject

data class PendingWearWorkoutFinish(
    val sessionId: String,
    val patientHash: String,
    val cycleId: String?,
    val idempotencyKey: String,
    val requestedAtUtcMs: Long,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("session_id", sessionId)
        put("patient_hash", patientHash)
        if (!cycleId.isNullOrBlank()) put("cycle_id", cycleId)
        put("idempotency_key", idempotencyKey)
        put("requested_at_utc_ms", requestedAtUtcMs)
    }

    companion object {
        fun fromJson(obj: JSONObject?): PendingWearWorkoutFinish? {
            if (obj == null) return null
            val sid = sanitizeNullableField(obj.optString("session_id", "")) ?: return null
            val ph = obj.optString("patient_hash", "").trim()
            if (ph.isEmpty()) return null
            val cid = sanitizeNullableField(obj.optString("cycle_id", ""))
            val idem = obj.optString("idempotency_key", "").trim().ifBlank { "wf_$sid" }
            val reqAt = obj.optLong("requested_at_utc_ms", 0L).coerceAtLeast(0L)
            return PendingWearWorkoutFinish(
                sessionId = sid,
                patientHash = ph,
                cycleId = cid,
                idempotencyKey = idem,
                requestedAtUtcMs = reqAt,
            )
        }
    }
}

private class WearUiHistoryDbHelper(context: Context) :
    SQLiteOpenHelper(context, DB_NAME, null, DB_VERSION) {

    override fun onConfigure(db: SQLiteDatabase) {
        super.onConfigure(db)
        runCatching { db.enableWriteAheadLogging() }
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS wear_ui_metric_samples (
                row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_hash TEXT NOT NULL,
                cycle_id TEXT NOT NULL DEFAULT '',
                metric_type TEXT NOT NULL,
                measured_at_utc_ms INTEGER NOT NULL,
                value_int INTEGER NOT NULL,
                session_id TEXT,
                UNIQUE(patient_hash, cycle_id, metric_type, measured_at_utc_ms, value_int)
            )
            """.trimIndent()
        )
        db.execSQL(
            "CREATE INDEX IF NOT EXISTS idx_wear_ui_samples_lookup " +
                "ON wear_ui_metric_samples(patient_hash, measured_at_utc_ms)"
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        if (oldVersion < 2) {
            // UI-only rolling display cache (medical telemetry lives in WearTelemetryQueueStore):
            // rebuild with non-null cycle_id in UNIQUE constraint to enforce strict cycle attribution.
            db.execSQL("DROP TABLE IF EXISTS wear_ui_metric_samples")
        }
        onCreate(db)
    }

    companion object {
        const val DB_NAME = "aegis_wear_ui_history_v1.db"
        const val DB_VERSION = 2
    }
}

/**
 * Independent, minimal UI-only local history store for Wear OS Last Hour Summary & Workout Monitoring
 * (WEAR-UI-01 TASK A & TASK B + Final Remediation hardening).
 *
 * Strictly isolated from `WearTelemetryQueueStore` (`aegis_wear_telemetry_queue_v2.db`):
 * - Every SQLite operation is fault-isolated (`runCatching`) so disk-full, OOM, or corruption
 *   in this UI cache NEVER aborts HR/SpO2 capture, telemetry enqueue, ACK, or sensor recovery.
 * - Bounded by both a 4-hour rolling retention ceiling AND a hard row cap (`MAX_UI_HISTORY_ROWS`)
 *   sized for the 3-hour max workout duration at 1 Hz plus buffer, resilient to long offline spans
 *   and backward wall-clock skew.
 * - Strictly scoped by `patient_hash` and `cycle_id`, and wiped cleanly on `RESET_PATIENT_BINDING`
 *   or patient switch.
 */
class WearUiHistoryStore(context: Context) {
    private val appContext = context.applicationContext
    private val dbHelper = WearUiHistoryDbHelper(appContext)
    private val prefs: SharedPreferences =
        appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    private val lock = Any()
    private var lastPruneAtMs: Long = 0L
    private var insertsSinceLastPrune: Int = 0

    fun recordHeartRateSamples(
        patientHash: String,
        cycleId: String?,
        sessionId: String?,
        readings: List<Pair<Long, Int>>,
        nowUtcMs: Long = System.currentTimeMillis(),
    ): Boolean = synchronized(lock) {
        val cleanPatient = patientHash.trim()
        if (cleanPatient.isEmpty() || readings.isEmpty()) return false
        val cleanCycle = sanitizeNullableField(cycleId).orEmpty()
        val cleanSession = sanitizeNullableField(sessionId)
        return runCatching {
            val db = dbHelper.writableDatabase
            var insertedCount = 0
            db.beginTransaction()
            try {
                for ((ts, bpm) in readings) {
                    if (ts <= 0L || bpm !in 20..300) continue
                    val cv = ContentValues().apply {
                        put("patient_hash", cleanPatient)
                        put("cycle_id", cleanCycle)
                        put("metric_type", WearUiMetricType.HEART_RATE.wireName)
                        put("measured_at_utc_ms", ts)
                        put("value_int", bpm)
                        if (cleanSession != null) put("session_id", cleanSession) else putNull("session_id")
                    }
                    val rowId = db.insertWithOnConflict(
                        "wear_ui_metric_samples",
                        null,
                        cv,
                        SQLiteDatabase.CONFLICT_IGNORE,
                    )
                    if (rowId != -1L) {
                        insertedCount += 1
                    }
                }
                insertsSinceLastPrune += insertedCount
                pruneOldSamplesLocked(db, nowUtcMs, force = insertsSinceLastPrune >= PRUNE_INSERT_THRESHOLD)
                db.setTransactionSuccessful()
            } finally {
                if (db.inTransaction()) {
                    runCatching { db.endTransaction() }
                }
            }
            insertedCount > 0
        }.onFailure { t ->
            Log.w(TAG, "UI history HR write failed (isolated from telemetry): ${t.message}")
        }.getOrDefault(false)
    }

    fun recordSpO2Sample(
        patientHash: String,
        cycleId: String?,
        measuredAtUtcMs: Long,
        spo2Percent: Int,
        nowUtcMs: Long = System.currentTimeMillis(),
    ): Boolean = synchronized(lock) {
        val cleanPatient = patientHash.trim()
        if (cleanPatient.isEmpty() || measuredAtUtcMs <= 0L || spo2Percent !in 50..100) return false
        val cleanCycle = sanitizeNullableField(cycleId).orEmpty()
        val persistedUpdated = updateLatestPersistedSpO2Locked(
            patientHash = cleanPatient,
            cycleId = cleanCycle.ifBlank { null },
            measuredAtUtcMs = measuredAtUtcMs,
            spo2Percent = spo2Percent,
        )
        val dbInserted = runCatching {
            val db = dbHelper.writableDatabase
            val cv = ContentValues().apply {
                put("patient_hash", cleanPatient)
                put("cycle_id", cleanCycle)
                put("metric_type", WearUiMetricType.SPO2.wireName)
                put("measured_at_utc_ms", measuredAtUtcMs)
                put("value_int", spo2Percent)
                putNull("session_id")
            }
            val rowId = db.insertWithOnConflict(
                "wear_ui_metric_samples",
                null,
                cv,
                SQLiteDatabase.CONFLICT_IGNORE,
            )
            if (rowId != -1L) {
                insertsSinceLastPrune += 1
            }
            pruneOldSamplesLocked(db, nowUtcMs, force = insertsSinceLastPrune >= PRUNE_INSERT_THRESHOLD)
            rowId != -1L
        }.onFailure { t ->
            Log.w(TAG, "UI history SpO2 write failed (isolated from telemetry): ${t.message}")
        }.getOrDefault(false)
        persistedUpdated || dbInserted
    }

    private fun updateLatestPersistedSpO2Locked(
        patientHash: String,
        cycleId: String?,
        measuredAtUtcMs: Long,
        spo2Percent: Int,
    ): Boolean {
        return runCatching {
            val cleanCycle = sanitizeNullableField(cycleId)
            val existing = getLatestPersistedSpO2Locked(patientHash, cleanCycle)
            if (existing != null && existing.measuredAtUtcMs > measuredAtUtcMs) {
                return@runCatching false
            }
            if (existing != null && existing.measuredAtUtcMs == measuredAtUtcMs && existing.value == spo2Percent) {
                return@runCatching false
            }
            val obj = JSONObject().apply {
                put("patient_hash", patientHash)
                if (cleanCycle != null) put("cycle_id", cleanCycle)
                put("measured_at_utc_ms", measuredAtUtcMs)
                put("spo2_percent", spo2Percent)
            }
            prefs.edit().putString(KEY_LATEST_SPO2_JSON, obj.toString()).apply()
            true
        }.getOrDefault(false)
    }

    fun getLatestPersistedSpO2(
        expectedPatientHash: String?,
        expectedCycleId: String?,
    ): WearUiMetricSample? = synchronized(lock) {
        val cleanPatient = expectedPatientHash?.trim().orEmpty()
        if (cleanPatient.isEmpty()) return null
        getLatestPersistedSpO2Locked(cleanPatient, sanitizeNullableField(expectedCycleId))
    }

    private fun getLatestPersistedSpO2Locked(
        expectedPatientHash: String,
        expectedCycleId: String?,
    ): WearUiMetricSample? {
        return runCatching {
            val raw = prefs.getString(KEY_LATEST_SPO2_JSON, null) ?: return@runCatching null
            val obj = JSONObject(raw)
            val ph = obj.optString("patient_hash", "").trim()
            val cid = sanitizeNullableField(obj.optString("cycle_id", ""))
            val ts = obj.optLong("measured_at_utc_ms", 0L)
            val pct = obj.optInt("spo2_percent", -1)
            if (ph != expectedPatientHash || cid != expectedCycleId || ts <= 0L || pct !in 50..100) {
                return@runCatching null
            }
            WearUiMetricSample(
                metricType = WearUiMetricType.SPO2,
                measuredAtUtcMs = ts,
                value = pct,
                patientHash = ph,
                cycleId = cid,
            )
        }.getOrNull()
    }

    fun queryLastHourSummary(
        patientHash: String?,
        cycleId: String?,
        nowUtcMs: Long = System.currentTimeMillis(),
    ): LastHourSummarySnapshot = synchronized(lock) {
        val cleanPatient = patientHash?.trim().orEmpty()
        if (cleanPatient.isEmpty()) return LastHourSummarySnapshot()
        val persistedSpo2 = getLatestPersistedSpO2Locked(cleanPatient, sanitizeNullableField(cycleId))
        return runCatching {
            val windowStart = nowUtcMs - LastHourStatsCalculator.DEFAULT_WINDOW_MS
            val samples = querySamplesSinceLocked(cleanPatient, windowStart)
            LastHourStatsCalculator.calculateLastHourSummary(
                samples = samples,
                expectedPatientHash = cleanPatient,
                expectedCycleId = cycleId,
                nowUtcMs = nowUtcMs,
                persistedLatestSpo2 = persistedSpo2,
            )
        }.onFailure { t ->
            Log.w(TAG, "UI history Last Hour query failed (fallback to --): ${t.message}")
        }.getOrDefault(
            if (persistedSpo2 != null &&
                persistedSpo2.measuredAtUtcMs in
                (nowUtcMs - LastHourStatsCalculator.DEFAULT_WINDOW_MS)..(nowUtcMs + LastHourStatsCalculator.MAX_FUTURE_SKEW_MS)
            ) {
                LastHourSummarySnapshot(
                    latestSpo2Percent = persistedSpo2.value,
                    latestSpo2MeasuredAtUtcMs = persistedSpo2.measuredAtUtcMs,
                )
            } else {
                LastHourSummarySnapshot()
            }
        )
    }

    fun queryWorkoutStats(
        session: ActiveWearWorkoutSession,
        expectedPatientHash: String?,
        expectedCycleId: String?,
    ): WorkoutUiStatsSnapshot = synchronized(lock) {
        val cleanPatient = expectedPatientHash?.trim().orEmpty()
        if (cleanPatient.isEmpty()) return WorkoutUiStatsSnapshot()
        return runCatching {
            val samples = querySamplesSinceLocked(cleanPatient, session.startedAtUtcMs)
            WorkoutSessionStatsCalculator.calculateWorkoutStats(
                session = session,
                samples = samples,
                expectedPatientHash = cleanPatient,
                expectedCycleId = expectedCycleId,
            )
        }.onFailure { t ->
            Log.w(TAG, "UI history workout stats query failed (fallback to --): ${t.message}")
        }.getOrDefault(WorkoutUiStatsSnapshot())
    }

    fun getActiveWorkoutSession(): ActiveWearWorkoutSession? = synchronized(lock) {
        runCatching {
            val sessionId = sanitizeNullableField(prefs.getString(KEY_WORKOUT_SESSION_ID, null)) ?: return@runCatching null
            val patientHash = prefs.getString(KEY_WORKOUT_PATIENT_HASH, null)?.trim().orEmpty()
            val startedAt = prefs.getLong(KEY_WORKOUT_STARTED_AT_MS, 0L)
            if (patientHash.isEmpty() || startedAt <= 0L) return@runCatching null
            val cycleId = sanitizeNullableField(prefs.getString(KEY_WORKOUT_CYCLE_ID, null))
            val authoritative = prefs.getBoolean(KEY_WORKOUT_STARTED_AT_AUTHORITATIVE, false)
            val seedJson = prefs.getString(KEY_WORKOUT_SEED_STATS_JSON, null)
            val seed = seedJson?.let { raw ->
                runCatching { WearWorkoutSeedStats.fromJson(JSONObject(raw)) }.getOrNull()
            }
            ActiveWearWorkoutSession(
                sessionId = sessionId,
                patientHash = patientHash,
                cycleId = cycleId,
                startedAtUtcMs = startedAt,
                isStartedAtAuthoritative = authoritative,
                seedStats = seed,
            )
        }.getOrNull()
    }

    fun upsertActiveWorkoutSession(
        sessionId: String,
        patientHash: String,
        cycleId: String?,
        startedAtUtcMs: Long?,
        isStartedAtAuthoritative: Boolean,
        seedStats: WearWorkoutSeedStats?,
        fallbackNowUtcMs: Long = System.currentTimeMillis(),
    ): ActiveWearWorkoutSession? = synchronized(lock) {
        val cleanSid = sanitizeNullableField(sessionId) ?: return null
        val cleanPatient = patientHash.trim()
        if (cleanPatient.isEmpty()) return null
        val cleanCycle = sanitizeNullableField(cycleId)

        val existing = getActiveWorkoutSession()
        val sameSession = existing != null &&
            existing.sessionId == cleanSid &&
            existing.patientHash == cleanPatient

        val effectiveStartedAt = when {
            startedAtUtcMs != null && startedAtUtcMs > 0L && isStartedAtAuthoritative -> startedAtUtcMs
            sameSession && existing.isStartedAtAuthoritative -> existing.startedAtUtcMs
            startedAtUtcMs != null && startedAtUtcMs > 0L -> startedAtUtcMs
            sameSession -> existing.startedAtUtcMs
            else -> fallbackNowUtcMs
        }
        val effectiveAuthoritative = isStartedAtAuthoritative ||
            (sameSession && existing?.isStartedAtAuthoritative == true)
        val effectiveSeed = seedStats ?: if (sameSession) existing?.seedStats else null

        runCatching {
            prefs.edit().apply {
                putString(KEY_WORKOUT_SESSION_ID, cleanSid)
                putString(KEY_WORKOUT_PATIENT_HASH, cleanPatient)
                if (cleanCycle != null) putString(KEY_WORKOUT_CYCLE_ID, cleanCycle) else remove(KEY_WORKOUT_CYCLE_ID)
                putLong(KEY_WORKOUT_STARTED_AT_MS, effectiveStartedAt)
                putBoolean(KEY_WORKOUT_STARTED_AT_AUTHORITATIVE, effectiveAuthoritative)
                if (effectiveSeed != null) {
                    putString(KEY_WORKOUT_SEED_STATS_JSON, effectiveSeed.toJson().toString())
                } else {
                    remove(KEY_WORKOUT_SEED_STATS_JSON)
                }
                if (!sameSession) {
                    remove(KEY_PENDING_FINISH_SESSION_ID)
                    remove(KEY_PENDING_FINISH_RECORD_JSON)
                }
                apply()
            }
        }

        ActiveWearWorkoutSession(
            sessionId = cleanSid,
            patientHash = cleanPatient,
            cycleId = cleanCycle,
            startedAtUtcMs = effectiveStartedAt,
            isStartedAtAuthoritative = effectiveAuthoritative,
            seedStats = effectiveSeed,
        )
    }

    fun clearActiveWorkoutSession() = synchronized(lock) {
        runCatching {
            prefs.edit()
                .remove(KEY_WORKOUT_SESSION_ID)
                .remove(KEY_WORKOUT_PATIENT_HASH)
                .remove(KEY_WORKOUT_CYCLE_ID)
                .remove(KEY_WORKOUT_STARTED_AT_MS)
                .remove(KEY_WORKOUT_STARTED_AT_AUTHORITATIVE)
                .remove(KEY_WORKOUT_SEED_STATS_JSON)
                .remove(KEY_PENDING_FINISH_SESSION_ID)
                .remove(KEY_PENDING_FINISH_RECORD_JSON)
                .apply()
        }
    }

    /**
     * Synchronously commits a pending offline/in-flight workout finish record to persistent storage
     * so the Watch UI can safely close Workout Monitoring immediately after local persistence is confirmed,
     * and survive Watch reboot / app reopen until Backend confirms completion.
     */
    fun savePendingWorkoutFinish(record: PendingWearWorkoutFinish): Boolean = synchronized(lock) {
        runCatching {
            prefs.edit()
                .putString(KEY_PENDING_FINISH_SESSION_ID, record.sessionId)
                .putString(KEY_PENDING_FINISH_RECORD_JSON, record.toJson().toString())
                .commit()
        }.getOrDefault(false)
    }

    fun getPendingWorkoutFinish(
        expectedPatientHash: String? = null,
        expectedCycleId: String? = null,
    ): PendingWearWorkoutFinish? = synchronized(lock) {
        runCatching {
            val raw = prefs.getString(KEY_PENDING_FINISH_RECORD_JSON, null)
            val parsed = raw?.let { PendingWearWorkoutFinish.fromJson(JSONObject(it)) }
                ?: return@runCatching null
            val cleanExpectedPatient = expectedPatientHash?.trim().orEmpty()
            if (cleanExpectedPatient.isNotEmpty() && parsed.patientHash != cleanExpectedPatient) {
                return@runCatching null
            }
            if (expectedCycleId != null) {
                val cleanExpectedCycle = sanitizeNullableField(expectedCycleId)
                val recordCycle = sanitizeNullableField(parsed.cycleId)
                if (cleanExpectedCycle != null && recordCycle != null && recordCycle != cleanExpectedCycle) {
                    return@runCatching null
                }
            }
            parsed
        }.getOrNull()
    }

    fun clearPendingWorkoutFinish(onlyIfSessionId: String? = null) = synchronized(lock) {
        runCatching {
            val target = sanitizeNullableField(onlyIfSessionId)
            if (target != null) {
                val current = getPendingFinishSessionId()
                if (current != null && current != target) return@runCatching
            }
            prefs.edit()
                .remove(KEY_PENDING_FINISH_SESSION_ID)
                .remove(KEY_PENDING_FINISH_RECORD_JSON)
                .commit()
        }
    }

    fun setPendingFinishSessionId(sessionId: String?) = synchronized(lock) {
        val clean = sanitizeNullableField(sessionId)
        if (clean == null) {
            clearPendingWorkoutFinish()
            return@synchronized
        }
        val active = getActiveWorkoutSession()
        if (active != null && active.sessionId == clean) {
            savePendingWorkoutFinish(
                PendingWearWorkoutFinish(
                    sessionId = clean,
                    patientHash = active.patientHash,
                    cycleId = active.cycleId,
                    idempotencyKey = "wf_$clean",
                    requestedAtUtcMs = System.currentTimeMillis(),
                )
            )
        } else {
            runCatching {
                prefs.edit().putString(KEY_PENDING_FINISH_SESSION_ID, clean).commit()
            }
        }
    }

    fun getPendingFinishSessionId(): String? = synchronized(lock) {
        getPendingWorkoutFinish()?.sessionId
            ?: sanitizeNullableField(prefs.getString(KEY_PENDING_FINISH_SESSION_ID, null))
    }

    fun onCycleChanged(newCycleId: String?) = synchronized(lock) {
        val active = getActiveWorkoutSession()
        val cleanNew = sanitizeNullableField(newCycleId)
        if (active != null && sanitizeNullableField(active.cycleId) != cleanNew) {
            clearActiveWorkoutSession()
        }
        val pending = getPendingWorkoutFinish()
        if (pending != null && sanitizeNullableField(pending.cycleId) != cleanNew) {
            clearPendingWorkoutFinish()
        }
        runCatching {
            val rawSpo2 = prefs.getString(KEY_LATEST_SPO2_JSON, null)
            if (rawSpo2 != null) {
                val cid = sanitizeNullableField(JSONObject(rawSpo2).optString("cycle_id", ""))
                if (cid != cleanNew) {
                    prefs.edit().remove(KEY_LATEST_SPO2_JSON).apply()
                }
            }
        }
    }

    fun clearAll() = synchronized(lock) {
        runCatching { prefs.edit().clear().commit() }
        runCatching {
            val db = dbHelper.writableDatabase
            db.delete("wear_ui_metric_samples", null, null)
        }
        lastPruneAtMs = 0L
        insertsSinceLastPrune = 0
    }

    internal fun sampleRowCountForTest(): Long = synchronized(lock) {
        runCatching {
            DatabaseUtils.queryNumEntries(dbHelper.readableDatabase, "wear_ui_metric_samples")
        }.getOrDefault(0L)
    }

    private fun querySamplesSinceLocked(
        patientHash: String,
        sinceUtcMs: Long,
    ): List<WearUiMetricSample> {
        val db = runCatching { dbHelper.readableDatabase }.getOrNull() ?: return emptyList()
        val out = ArrayList<WearUiMetricSample>()
        return runCatching {
            db.rawQuery(
                """
                SELECT patient_hash, cycle_id, metric_type, measured_at_utc_ms, value_int, session_id
                FROM wear_ui_metric_samples
                WHERE patient_hash = ? AND measured_at_utc_ms >= ?
                ORDER BY measured_at_utc_ms ASC
                """.trimIndent(),
                arrayOf(patientHash, sinceUtcMs.toString()),
            ).use { cursor ->
                while (cursor.moveToNext()) {
                    val type = WearUiMetricType.fromWire(cursor.getString(2)) ?: continue
                    val rawCycle = if (cursor.isNull(1)) null else cursor.getString(1)
                    out.add(
                        WearUiMetricSample(
                            patientHash = cursor.getString(0),
                            cycleId = sanitizeNullableField(rawCycle),
                            metricType = type,
                            measuredAtUtcMs = cursor.getLong(3),
                            value = cursor.getInt(4),
                            sessionId = if (cursor.isNull(5)) null else cursor.getString(5),
                        )
                    )
                }
            }
            out
        }.onFailure { t ->
            Log.w(TAG, "UI history cursor read failed (fallback empty): ${t.message}")
        }.getOrDefault(emptyList())
    }

    private fun pruneOldSamplesLocked(
        db: SQLiteDatabase,
        nowUtcMs: Long,
        force: Boolean = false,
    ) {
        // Handle backward wall-clock skew safely: if clock jumped backwards, do NOT stall pruning.
        val clockSkewedBackward = nowUtcMs < lastPruneAtMs
        if (!force && !clockSkewedBackward && (nowUtcMs - lastPruneAtMs) < PRUNE_INTERVAL_MS) {
            return
        }
        lastPruneAtMs = nowUtcMs
        insertsSinceLastPrune = 0

        // Hard 4-hour retention ceiling (> 3h max workout duration) so extended offline periods
        // can NEVER grow the UI store without bound even while a workout session is cached.
        val hardCutoff = nowUtcMs - MAX_HISTORY_RETENTION_MS
        runCatching {
            db.delete(
                "wear_ui_metric_samples",
                "measured_at_utc_ms < ?",
                arrayOf(hardCutoff.toString()),
            )
            // Also drop samples far in the future if system clock moved backwards significantly.
            val futureCeiling = nowUtcMs + MAX_FUTURE_SKEW_RETENTION_MS
            db.delete(
                "wear_ui_metric_samples",
                "measured_at_utc_ms > ?",
                arrayOf(futureCeiling.toString()),
            )
            val rowCount = DatabaseUtils.queryNumEntries(db, "wear_ui_metric_samples")
            if (rowCount > MAX_UI_HISTORY_ROWS) {
                val excess = rowCount - MAX_UI_HISTORY_ROWS
                db.execSQL(
                    "DELETE FROM wear_ui_metric_samples WHERE row_id IN (" +
                        "SELECT row_id FROM wear_ui_metric_samples ORDER BY measured_at_utc_ms ASC, row_id ASC LIMIT ?" +
                        ")",
                    arrayOf(excess.toString()),
                )
            }
        }.onFailure { t ->
            Log.w(TAG, "UI history prune failed (isolated): ${t.message}")
        }
    }

    companion object {
        private const val TAG = "AegisWearUiHistory"
        private const val PREFS_NAME = "aegis_wear_ui_state_v1"
        private const val KEY_WORKOUT_SESSION_ID = "active_workout_session_id"
        private const val KEY_WORKOUT_PATIENT_HASH = "active_workout_patient_hash"
        private const val KEY_WORKOUT_CYCLE_ID = "active_workout_cycle_id"
        private const val KEY_WORKOUT_STARTED_AT_MS = "active_workout_started_at_utc_ms"
        private const val KEY_WORKOUT_STARTED_AT_AUTHORITATIVE = "active_workout_started_at_authoritative"
        private const val KEY_WORKOUT_SEED_STATS_JSON = "active_workout_seed_stats_json"
        private const val KEY_PENDING_FINISH_SESSION_ID = "pending_finish_session_id"
        private const val KEY_PENDING_FINISH_RECORD_JSON = "pending_finish_record_json"
        private const val KEY_LATEST_SPO2_JSON = "latest_valid_spo2_json"

        // 3h max workout @ 1 Hz = 10,800 HR samples + 1h Last Hour buffer + SpO2 headroom = 16,000 hard cap.
        const val MAX_UI_HISTORY_ROWS: Long = 16_000L
        const val MAX_HISTORY_RETENTION_MS: Long = 4L * 60L * 60L * 1000L // 4 hours (> 3h max workout)
        private const val MAX_FUTURE_SKEW_RETENTION_MS: Long = 15L * 60L * 1000L // 15 minutes future skew tolerance
        private const val PRUNE_INTERVAL_MS: Long = 5L * 60L * 1000L
        private const val PRUNE_INSERT_THRESHOLD: Int = 500
    }
}
