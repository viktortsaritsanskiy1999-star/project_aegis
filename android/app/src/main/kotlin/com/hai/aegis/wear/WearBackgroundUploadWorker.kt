package com.hai.aegis.wear

import android.content.Context
import android.util.Log
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.hai.aegis.auth.BackendAuthErrorKind
import com.hai.aegis.auth.NativeAuthCoordinator
import com.hai.aegis.auth.NativeAuthErrorClassifier
import com.hai.aegis.auth.NativeTokenResolution
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.nio.charset.StandardCharsets
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/**
 * Background uploader invoked by [AegisWearableListenerService] so Watch -> Phone -> Backend
 * telemetry delivery works reliably even when BOTH screens are off and Flutter AEGIS is not
 * in the foreground.
 *
 * Uses strictly Keystore-encrypted session credentials (`WearRelayStorage`) and posts to
 * existing `POST /api/v1/vitals/batch` with deterministic `idempotency_key` (`record_id`).
 */
class WearBackgroundUploadWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val session = WearRelayStorage.readSessionBinding(applicationContext)
        if (session == null ||
            session.apiBaseUrl.isBlank() ||
            session.accessToken.isBlank() ||
            session.cycleId.isBlank()
        ) {
            Log.i(TAG, "Relay session incomplete; keeping encrypted records buffered until Flutter resumes")
            return Result.success()
        }

        val pendingBatches = WearRelayStorage.getPendingBackgroundUploadBatches(applicationContext)
        if (pendingBatches.isEmpty()) {
            return Result.success()
        }

        val utcFormat = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("UTC")
        }

        // HR-02A / HR-03A (§4 / G-04): Group consecutive SQLite batch rows into HTTP chunks of
        // <= 350 records STRICTLY partitioned by `medicalCycleId` so Cycle N and Cycle N+1 records
        // NEVER mix in the same HTTP batch and old Cycle N rows are NEVER re-tagged with Cycle N+1!
        val httpGroups = mutableListOf<Pair<String?, List<RelayPendingBatch>>>()
        var curGroup = mutableListOf<RelayPendingBatch>()
        var curCycleId: String? = null
        var curCount = 0
        for (b in pendingBatches) {
            val rowCycleId = sanitizeRelayNullableString(b.medicalCycleId)
            val cycleChanged = curGroup.isNotEmpty() && rowCycleId != curCycleId
            if (curGroup.isNotEmpty() && (cycleChanged || curCount + b.records.size > MAX_HTTP_BATCH_RECORDS)) {
                httpGroups.add(curCycleId to curGroup)
                curGroup = mutableListOf()
                curCount = 0
            }
            if (curGroup.isEmpty()) {
                curCycleId = rowCycleId
            }
            curGroup.add(b)
            curCount += b.records.size
        }
        if (curGroup.isNotEmpty()) {
            httpGroups.add(curCycleId to curGroup)
        }

        val nowUploadMs = System.currentTimeMillis()
        for ((groupCycleId, group) in httpGroups) {
            val groupRowIds = group.map { it.rowId }
            val chunk = group.flatMap { it.records }

            // HR-03A (§4 / §5): NEVER stamp a new `session.cycleId` onto legacy rows whose
            // medical_cycle_id is unknown! Quarantine them safely (zero deletion) with explicit diagnostics.
            if (groupCycleId.isNullOrBlank()) {
                Log.w(
                    TAG,
                    "Quarantining ${chunk.size} Watch telemetry records (${groupRowIds.size} rows) with unknown medical_cycle_id (never re-assigned to active cycle ${session.cycleId})",
                )
                WearRelayStorage.quarantineBatchRows(
                    context = applicationContext,
                    rowIds = groupRowIds,
                    cycleBoundaryViolation = false,
                )
                continue
            }
            val targetCycleId = groupCycleId
            val isHistoricalArchivedCycleUpload = targetCycleId != session.cycleId
            val measurementsArr = JSONArray()
            val chunkIds = mutableListOf<String>()

            // HR-02 §6 (MED-2): Evaluate routine scheduled_batch packet-level freshness strictly over
            // scheduled_batch records in the chunk so co-mingled older delayed_batch reconnect items
            // can NEVER inflate the span and demote a fresh routine 300s packet to sync_backfill.
            val scheduledTimestamps = chunk.mapNotNull { rec ->
                val rawDm = rec.optString("delivery_mode", "delayed_batch")
                val batchDm = rec.optString("batch_delivery_mode", rawDm)
                if (rawDm == "scheduled_batch" || batchDm == "scheduled_batch") {
                    rec.optLong("measured_at_utc_ms", 0L).takeIf { it > 0L }
                } else {
                    null
                }
            }
            val newestMeasMs = scheduledTimestamps.maxOrNull() ?: 0L
            val oldestMeasMs = scheduledTimestamps.minOrNull() ?: 0L
            val tailAgeMs = if (newestMeasMs > 0L) nowUploadMs - newestMeasMs else Long.MAX_VALUE
            val spanMs = if (newestMeasMs > 0L && oldestMeasMs > 0L) newestMeasMs - oldestMeasMs else Long.MAX_VALUE
            val isFreshScheduledBatchChunk =
                scheduledTimestamps.isNotEmpty() &&
                    tailAgeMs in -60_000L..SCHEDULED_BATCH_MAX_TAIL_AGE_MS &&
                    spanMs in 0L..SCHEDULED_BATCH_MAX_SPAN_MS

            for (rec in chunk) {
                val recId = rec.optNonNullString("record_id").orEmpty()
                val measMs = rec.optLong("measured_at_utc_ms", 0L)
                if (recId.isEmpty() || measMs <= 0L) continue

                val rawDeliveryMode = rec.optString("delivery_mode", "delayed_batch")
                val batchDeliveryMode = rec.optString("batch_delivery_mode", rawDeliveryMode)
                val ageMs = nowUploadMs - measMs
                val isFreshScheduled =
                    (rawDeliveryMode == "scheduled_batch" || batchDeliveryMode == "scheduled_batch") &&
                        isFreshScheduledBatchChunk
                val isFreshLive =
                    !isFreshScheduled &&
                        rawDeliveryMode == "live" &&
                        ageMs in -60_000L..LIVE_FRESHNESS_MAX_AGE_MS
                val effectiveDeliveryMode = when {
                    isFreshScheduled -> "scheduled_batch"
                    isFreshLive -> "live"
                    else -> "delayed_batch"
                }
                val ingestionMode = when {
                    isFreshScheduled -> "scheduled_batch"
                    isFreshLive -> "live"
                    else -> "sync_backfill"
                }

                val metricType = rec.optString("metric_type", "heart_rate")
                val rawPulse = if (rec.has("pulse_bpm") && !rec.isNull("pulse_bpm")) rec.optInt("pulse_bpm") else null
                val rawSpo2 = if (rec.has("spo2_percent") && !rec.isNull("spo2_percent")) rec.optInt("spo2_percent") else null
                val pulse = if (metricType == "spo2") null else rawPulse?.takeIf { it in 20..300 }
                val spo2 = rawSpo2?.takeIf { it in 50..100 }

                if (pulse == null && spo2 == null) {
                    continue
                }

                val measuredIso = utcFormat.format(Date(measMs))
                val rawMeta = JSONObject().apply {
                    put("idempotency_key", recId)
                    put("external_record_id", recId)
                    put("transport_origin", "samsung_health_sensor_sdk")
                    put("delivery_mode", effectiveDeliveryMode)
                    put("ingestion_mode", ingestionMode)
                    put("measured_at_original_utc", measuredIso)
                    put("metric_type", metricType)
                    put("unit", rec.optString("unit", if (metricType == "spo2") "%" else "bpm"))
                    put("sensor_status_code", rec.optInt("sensor_status_code", 0))
                    put("sensor_quality", rec.optString("sensor_quality", "unknown"))
                    put("hardware_origin_verified", true)
                    put("watch_model", rec.optString("watch_model", ""))
                    put("sdk_version", rec.optString("sdk_version", "1.4.01.00"))
                    put("screen_interactive_at_capture", rec.optBoolean("screen_interactive_at_capture", false))
                    rec.optNonNullString("batch_id")?.let { put("batch_id", it) }
                    rec.optNonNullString("flush_cycle_id")?.let { put("flush_cycle_id", it) }
                    rec.optNonNullString("monitoring_mode")?.let { put("monitoring_mode", it) }
                    if (rec.has("planned_cadence_seconds") && !rec.isNull("planned_cadence_seconds")) {
                        put("planned_cadence_seconds", rec.optInt("planned_cadence_seconds"))
                    }
                    rec.optNonNullString("active_session_id")?.let { put("active_session_id", it) }
                    if (rec.has("scheduled_flush_at_utc_ms") && !rec.isNull("scheduled_flush_at_utc_ms")) {
                        put("scheduled_flush_at_utc_ms", rec.optLong("scheduled_flush_at_utc_ms"))
                    }
                    if (rec.has("actual_flush_at_utc_ms") && !rec.isNull("actual_flush_at_utc_ms")) {
                        put("actual_flush_at_utc_ms", rec.optLong("actual_flush_at_utc_ms"))
                    }
                    if (rec.has("scheduler_delay_ms") && !rec.isNull("scheduler_delay_ms")) {
                        put("scheduler_delay_ms", rec.optLong("scheduler_delay_ms"))
                    }
                    if (rec.has("sdk_callback_at_utc_ms") && !rec.isNull("sdk_callback_at_utc_ms")) {
                        put("sdk_callback_at_utc_ms", rec.optLong("sdk_callback_at_utc_ms"))
                    }
                    if (rec.has("sdk_callback_delay_ms") && !rec.isNull("sdk_callback_delay_ms")) {
                        put("sdk_callback_delay_ms", rec.optLong("sdk_callback_delay_ms"))
                    }
                    if (rec.has("sdk_flush_completed_delay_ms") && !rec.isNull("sdk_flush_completed_delay_ms")) {
                        put("sdk_flush_completed_delay_ms", rec.optLong("sdk_flush_completed_delay_ms"))
                    }
                    if (rec.has("sdk_callback_count") && !rec.isNull("sdk_callback_count")) {
                        put("sdk_callback_count", rec.optInt("sdk_callback_count"))
                    }
                    rec.optNonNullString("scheduler_trigger_source")?.let {
                        put("scheduler_trigger_source", it)
                    }
                    if (rec.has("screen_interactive_at_flush_trigger") && !rec.isNull("screen_interactive_at_flush_trigger")) {
                        put("screen_interactive_at_flush_trigger", rec.optBoolean("screen_interactive_at_flush_trigger"))
                    }
                    if (rec.has("watch_battery_pct") && !rec.isNull("watch_battery_pct")) {
                        put("watch_battery_pct", rec.optInt("watch_battery_pct"))
                    }
                    if (rec.has("flush_wakelock_held_ms") && !rec.isNull("flush_wakelock_held_ms")) {
                        put("flush_wakelock_held_ms", rec.optLong("flush_wakelock_held_ms"))
                    }
                    if (rec.has("watch_to_phone_delay_ms") && !rec.isNull("watch_to_phone_delay_ms")) {
                        put("watch_to_phone_delay_ms", rec.optLong("watch_to_phone_delay_ms"))
                    }
                    if (rec.has("delivery_latency_ms") && !rec.isNull("delivery_latency_ms")) {
                        put("delivery_latency_ms", rec.optLong("delivery_latency_ms", 0L))
                    }
                    if (rec.has("received_at_utc_ms") && !rec.isNull("received_at_utc_ms")) {
                        put("phone_received_at_utc", utcFormat.format(Date(rec.optLong("received_at_utc_ms"))))
                    }
                    val ibiArr = rec.optJSONArray("ibi_ms_list")
                    if (ibiArr != null && ibiArr.length() > 0) {
                        put("ibi_ms_list", ibiArr)
                        put("ibi_valid_count", rec.optInt("ibi_valid_count", ibiArr.length()))
                    }
                    if (rec.has("diagnostic_rmssd_ms") && !rec.isNull("diagnostic_rmssd_ms")) {
                        put("diagnostic_rmssd_ms", rec.optDouble("diagnostic_rmssd_ms"))
                        put("diagnostic_rmssd_unit", "ms")
                        put("diagnostic_rmssd_clinical_validated", false)
                    }
                    if (rec.has("accuracy_flag") && !rec.isNull("accuracy_flag")) {
                        put("accuracy_flag", rec.optInt("accuracy_flag"))
                    }
                    if (metricType == "spo2" && rawPulse != null) {
                        put("heart_rate_during_spo2_bpm", rawPulse)
                    }
                    rec.optNonNullString("command_id")?.let { put("command_id", it) }
                }

                val recMonitoringMode = rec.optNonNullString("monitoring_mode")?.lowercase()
                val recActiveSessionId = rec.optNonNullString("active_session_id")
                val isActiveWorkoutSample =
                    effectiveDeliveryMode != "delayed_batch" &&
                        recMonitoringMode == "workout" &&
                        !recActiveSessionId.isNullOrBlank()

                val item = JSONObject().apply {
                    put("cycle_id", targetCycleId)
                    if (isActiveWorkoutSample && !isHistoricalArchivedCycleUpload) {
                        put("session_id", recActiveSessionId)
                    }
                    put("measured_at", measuredIso)
                    put("source", "watch_sensor")
                    if (pulse != null) put("pulse", pulse)
                    if (spo2 != null) put("spo2", spo2)
                    put("is_simulated", false)
                    put("is_historical", false)
                    put("ingestion_mode", ingestionMode)
                    put("phase", if (isActiveWorkoutSample) "workout" else "standby")
                    put("note", "wear_sensor_sdk_$metricType")
                    put("raw_metadata", rawMeta)
                }
                measurementsArr.put(item)
                chunkIds.add(recId)
            }

            if (measurementsArr.length() == 0) {
                WearRelayStorage.markBatchRowsUploaded(
                    context = applicationContext,
                    rowIds = groupRowIds,
                    sentRecordCount = 0,
                    backendRecordedCount = 0,
                    backendDeduplicatedCount = 0,
                    permanentFailure = true,
                )
                continue
            }

            val reportedOverflowSnapshot = WearRelayStorage.getUnreportedOverflowSnapshot(applicationContext)
            val diagSummary = WearRelayStorage.getPipelineDiagnosticsJson(applicationContext)
            val batchBody = JSONObject().apply {
                put("cycle_id", targetCycleId)
                put("measurements", measurementsArr)
                put("telemetry_diagnostics", diagSummary)
            }.toString()

            val batchEndpoint = "${session.apiBaseUrl}/api/v1/vitals/batch"
            var activeToken = when (
                val preAuth = NativeAuthCoordinator.resolveAccessTokenForWorker(
                    context = applicationContext,
                    expectedPatientId = session.patientId,
                    fallbackAccessToken = session.accessToken,
                    forceRefresh = false,
                )
            ) {
                is NativeTokenResolution.Ready -> preAuth.state.accessToken
                is NativeTokenResolution.TransientUnavailable -> {
                    Log.w(TAG, "Background upload deferred: transient auth/network (${preAuth.reason})")
                    return Result.retry()
                }
                is NativeTokenResolution.SessionRevoked -> {
                    Log.w(TAG, "Background upload stopped: confirmed session revocation; preserving pending rows")
                    PhoneWatchFlushScheduler.cancelSchedule(applicationContext)
                    WearDataLayerClient.sendCommand(
                        context = applicationContext,
                        commandType = "STOP_HR_MONITORING",
                        ttlSeconds = 600,
                    )
                    WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                    return Result.success()
                }
                is NativeTokenResolution.ReauthRequired -> {
                    Log.w(TAG, "Background upload paused: reauth required (${preAuth.reason}); preserving pending rows")
                    WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                    return Result.success()
                }
                is NativeTokenResolution.SessionChanged -> {
                    Log.i(TAG, "Background upload stopped: session changed (${preAuth.reason})")
                    return Result.success()
                }
            }

            var postRes = postBatch(
                endpoint = batchEndpoint,
                accessToken = activeToken,
                bodyJson = batchBody,
            )
            // TECH-01A TASK A: On recoverable HTTP 401, perform single-flight refresh + strictly 1 bounded retry
            if (postRes.code == 401 &&
                NativeAuthErrorClassifier.classifyResourceResponse(postRes.code, postRes.body) == BackendAuthErrorKind.EXPIRED_ACCESS_TOKEN
            ) {
                when (
                    val refreshed = NativeAuthCoordinator.resolveAccessTokenForWorker(
                        context = applicationContext,
                        expectedPatientId = session.patientId,
                        fallbackAccessToken = "",
                        forceRefresh = true,
                        failedAccessToken = activeToken,
                    )
                ) {
                    is NativeTokenResolution.Ready -> {
                        activeToken = refreshed.state.accessToken
                        postRes = postBatch(
                            endpoint = batchEndpoint,
                            accessToken = activeToken,
                            bodyJson = batchBody,
                        )
                        if (postRes.code == 401) {
                            NativeAuthCoordinator.markConfirmedSessionRevoked(
                                context = applicationContext,
                                expectedPatientId = session.patientId,
                                reason = "wear_upload_401_after_refresh",
                            )
                        }
                    }
                    is NativeTokenResolution.TransientUnavailable -> {
                        Log.w(TAG, "Background upload deferred after 401: transient refresh (${refreshed.reason})")
                        return Result.retry()
                    }
                    is NativeTokenResolution.SessionRevoked -> {
                        PhoneWatchFlushScheduler.cancelSchedule(applicationContext)
                        WearDataLayerClient.sendCommand(
                            context = applicationContext,
                            commandType = "STOP_HR_MONITORING",
                            ttlSeconds = 600,
                        )
                        WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                        return Result.success()
                    }
                    is NativeTokenResolution.ReauthRequired -> {
                        WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                        return Result.success()
                    }
                    is NativeTokenResolution.SessionChanged -> {
                        return Result.success()
                    }
                }
            }
            val httpCode = postRes.code

            when {
                httpCode in 200..299 -> {
                    val respObj = postRes.body?.let { raw -> runCatching { JSONObject(raw) }.getOrNull() }
                    val recorded = respObj?.optInt("recorded_count", chunkIds.size) ?: chunkIds.size
                    val deduped = respObj?.optInt("deduplicated_count", 0) ?: 0
                    WearRelayStorage.markBatchRowsUploaded(
                        context = applicationContext,
                        rowIds = groupRowIds,
                        sentRecordCount = chunkIds.size,
                        backendRecordedCount = recorded,
                        backendDeduplicatedCount = deduped,
                        permanentFailure = false,
                        reportedOverflowCount = reportedOverflowSnapshot,
                    )
                    Log.i(
                        TAG,
                        "Background uploaded ${chunkIds.size} Wear SDK records (HTTP $httpCode, recorded=$recorded, dedup=$deduped)",
                    )
                    // HR-03A (G-07 / §5): Re-verify patient & cycle binding did NOT change or clear
                    // while HTTP POST was in flight before applying returned monitoring_directive!
                    val liveSession = WearRelayStorage.readSessionBinding(applicationContext)
                    val sessionStillMatches = liveSession != null &&
                        liveSession.patientHash == session.patientHash &&
                        liveSession.cycleId == targetCycleId
                    val directive = respObj?.optJSONObject("monitoring_directive")
                    if (directive != null && sessionStillMatches) {
                        runCatching {
                            PhoneScenarioCoordinator.applyBackendDirective(applicationContext, directive)
                        }.onFailure { err ->
                            Log.w(TAG, "Failed applying Backend monitoring_directive: ${err.message}")
                        }
                        WearDataLayerBridge.notifyMonitoringDirective(directive.toString())
                    } else if (directive != null) {
                        Log.i(TAG, "Discarding monitoring_directive from upload for cycle=$targetCycleId (active session changed or cleared)")
                    }
                    // Notify Flutter ONLY AFTER Backend confirmed persistence (display-only catch-up;
                    // Flutter will NOT re-enqueue uploaded_in_bg=true records into VitalsSyncQueue).
                    if (sessionStillMatches) {
                        WearDataLayerBridge.notifyTelemetryAvailable(chunkIds.size)
                    }
                }
                httpCode == 401 || httpCode == 403 -> {
                    val kind = NativeAuthErrorClassifier.classifyResourceResponse(httpCode, postRes.body)
                    if (kind == BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION || httpCode == 401) {
                        Log.w(TAG, "Background upload confirmed auth rejection (HTTP $httpCode, $kind); stopping monitoring while preserving pending rows")
                        NativeAuthCoordinator.markConfirmedSessionRevoked(
                            context = applicationContext,
                            expectedPatientId = session.patientId,
                            reason = "wear_bg_upload_http_${httpCode}_revoked",
                        )
                        PhoneWatchFlushScheduler.cancelSchedule(applicationContext)
                        WearDataLayerClient.sendCommand(applicationContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                        WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                    } else {
                        Log.w(TAG, "Background upload HTTP 403 forbidden operation; preserving pending rows and session")
                    }
                    return Result.success()
                }
                httpCode == 400 || httpCode == 422 -> {
                    // HR-03A (MEDIUM-2 / §4 / §5): When a multi-record batch hits HTTP 400
                    // (e.g., archived Cycle N chunk containing a trailing sample > closed_at) or
                    // HTTP 422 (NEO temporal boundary), bisect-salvage valid records first so valid
                    // Cycle N telemetry is persisted, then non-destructively quarantine any rejected
                    // boundary rows (NEVER delete unconfirmed telemetry with permanentFailure=true).
                    val itemList = buildList<JSONObject> {
                        for (i in 0 until measurementsArr.length()) {
                            measurementsArr.optJSONObject(i)?.let { add(it) }
                        }
                    }
                    if (itemList.size > 1) {
                        val salvage = salvageBoundaryRejectedItems(
                            endpoint = "${session.apiBaseUrl}/api/v1/vitals/batch",
                            accessToken = activeToken,
                            targetCycleId = targetCycleId,
                            diagSummary = diagSummary,
                            items = itemList,
                        )
                        if (salvage.authFailed) {
                            WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                            return Result.success()
                        }
                        if (salvage.retryableFailed) {
                            return Result.retry()
                        }
                        Log.w(
                            TAG,
                            "Boundary salvage for HTTP $httpCode on cycle=$targetCycleId: " +
                                "recorded=${salvage.recorded}, dedup=${salvage.deduplicated}, rejected=${salvage.rejected}",
                        )
                        if (salvage.rejected == 0) {
                            WearRelayStorage.markBatchRowsUploaded(
                                context = applicationContext,
                                rowIds = groupRowIds,
                                sentRecordCount = itemList.size,
                                backendRecordedCount = salvage.recorded,
                                backendDeduplicatedCount = salvage.deduplicated,
                                permanentFailure = false,
                                reportedOverflowCount = reportedOverflowSnapshot,
                            )
                        } else {
                            WearRelayStorage.quarantineBatchRows(
                                context = applicationContext,
                                rowIds = groupRowIds,
                                cycleBoundaryViolation = true,
                            )
                        }
                    } else {
                        Log.w(
                            TAG,
                            "Background upload HTTP $httpCode (cycle boundary) for ${chunkIds.size} record(s) on cycle=$targetCycleId; quarantining non-destructively",
                        )
                        WearRelayStorage.quarantineBatchRows(
                            context = applicationContext,
                            rowIds = groupRowIds,
                            cycleBoundaryViolation = true,
                        )
                    }
                }
                httpCode in 400..499 && httpCode != 429 -> {
                    // HR-03A (§5): Non-destructively quarantine non-retryable 4xx rows instead of
                    // hard-deleting unconfirmed telemetry from Phone SQLite.
                    Log.w(TAG, "Background upload non-retryable HTTP $httpCode for ${chunkIds.size} records on cycle=$targetCycleId; quarantining non-destructively")
                    WearRelayStorage.quarantineBatchRows(
                        context = applicationContext,
                        rowIds = groupRowIds,
                        cycleBoundaryViolation = true,
                    )
                }
                else -> {
                    Log.w(TAG, "Background upload retryable failure (HTTP $httpCode); scheduling WorkManager retry")
                    return Result.retry()
                }
            }
        }
        return Result.success()
    }

    private data class SalvageResult(
        val recorded: Int = 0,
        val deduplicated: Int = 0,
        val rejected: Int = 0,
        val authFailed: Boolean = false,
        val retryableFailed: Boolean = false,
    )

    private fun salvageBoundaryRejectedItems(
        endpoint: String,
        accessToken: String,
        targetCycleId: String,
        diagSummary: JSONObject,
        items: List<JSONObject>,
    ): SalvageResult {
        if (items.isEmpty()) return SalvageResult()
        val arr = JSONArray()
        for (it in items) arr.put(it)
        val body = JSONObject().apply {
            put("cycle_id", targetCycleId)
            put("measurements", arr)
            put("telemetry_diagnostics", diagSummary)
        }.toString()
        val res = postBatch(endpoint = endpoint, accessToken = accessToken, bodyJson = body)
        return when {
            res.code in 200..299 -> {
                val obj = res.body?.let { raw -> runCatching { JSONObject(raw) }.getOrNull() }
                SalvageResult(
                    recorded = obj?.optInt("recorded_count", items.size) ?: items.size,
                    deduplicated = obj?.optInt("deduplicated_count", 0) ?: 0,
                )
            }
            res.code == 401 || res.code == 403 -> SalvageResult(authFailed = true)
            res.code == 400 || res.code == 422 -> {
                if (items.size <= 1) {
                    SalvageResult(rejected = items.size)
                } else {
                    val mid = items.size / 2
                    val left = salvageBoundaryRejectedItems(
                        endpoint, accessToken, targetCycleId, diagSummary, items.subList(0, mid),
                    )
                    if (left.authFailed || left.retryableFailed) return left
                    val right = salvageBoundaryRejectedItems(
                        endpoint, accessToken, targetCycleId, diagSummary, items.subList(mid, items.size),
                    )
                    SalvageResult(
                        recorded = left.recorded + right.recorded,
                        deduplicated = left.deduplicated + right.deduplicated,
                        rejected = left.rejected + right.rejected,
                        authFailed = right.authFailed,
                        retryableFailed = right.retryableFailed,
                    )
                }
            }
            res.code in 400..499 && res.code != 429 -> SalvageResult(rejected = items.size)
            else -> SalvageResult(retryableFailed = true)
        }
    }

    private data class PostBatchResult(val code: Int, val body: String?)

    private fun postBatch(endpoint: String, accessToken: String, bodyJson: String): PostBatchResult {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(endpoint).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = 10_000
                readTimeout = 20_000
                doOutput = true
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Authorization", "Bearer $accessToken")
            }
            OutputStreamWriter(conn.outputStream, StandardCharsets.UTF_8).use { writer ->
                writer.write(bodyJson)
                writer.flush()
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = stream?.let { s ->
                BufferedReader(InputStreamReader(s, StandardCharsets.UTF_8)).use { it.readText() }
            }
            PostBatchResult(code, body)
        } catch (t: Throwable) {
            Log.w(TAG, "Network error during background Wear upload: ${t.message}")
            PostBatchResult(-1, null)
        } finally {
            conn?.disconnect()
        }
    }

    companion object {
        private const val TAG = "AegisWearBgUpload"
        private const val UNIQUE_WORK_NAME = "aegis_wear_bg_upload_v1"
        private const val LIVE_FRESHNESS_MAX_AGE_MS = 180_000L
        private const val SCHEDULED_BATCH_MAX_TAIL_AGE_MS = 600_000L
        private const val SCHEDULED_BATCH_MAX_SPAN_MS = 900_000L
        private const val MAX_HTTP_BATCH_RECORDS = 350

        fun enqueue(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
            val req = OneTimeWorkRequestBuilder<WearBackgroundUploadWorker>()
                .setConstraints(constraints)
                .build()
            // B-2: APPEND_OR_REPLACE serializes background upload workers cleanly so an incoming Watch batch
            // NEVER cancels an in-flight blocking HttpURLConnection upload (preventing duplicate concurrent POSTs,
            // double-counted diagnostics, dropped monitoring_directive, and multi-batch reconnect starvation),
            // while still guaranteeing a follow-up drain if a new batch arrived after the active worker queried SQLite.
            WorkManager.getInstance(context.applicationContext)
                .enqueueUniqueWork(UNIQUE_WORK_NAME, ExistingWorkPolicy.APPEND_OR_REPLACE, req)
        }
    }
}
