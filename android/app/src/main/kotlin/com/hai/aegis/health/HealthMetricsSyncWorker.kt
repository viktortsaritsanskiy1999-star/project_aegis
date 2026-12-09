package com.hai.aegis.health

import android.content.Context
import android.util.Log
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.hai.aegis.auth.NativeAuthCoordinator
import com.hai.aegis.auth.NativeTokenResolution
import com.hai.aegis.wear.PhoneScenarioCoordinator
import com.hai.aegis.wear.PhoneWatchFlushScheduler
import com.hai.aegis.wear.WearDataLayerBridge
import com.hai.aegis.wear.WearDataLayerClient
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import java.time.Instant
import java.util.concurrent.TimeUnit

/**
 * HR-04 Phase 3 — Single Unified Phone-Side Health Metrics Sync Worker (target: 60 minutes).
 *
 * Orchestrates accumulated health metrics end-to-end in background WITHOUT opening Flutter:
 * 1. Primary: Samsung Health Data SDK 1.1.0 (13 approved DataTypes, strictly READ-ONLY, zero
 *    watch wakeups, zero sensor starts).
 * 2. Direct atomic Backend upload (`POST /api/v1/vitals/batch` with `replace_existing_external_ids=true`
 *    and `deleted_record_ids`) — per-metric cursors & hourly bucket fingerprints advance STRICTLY
 *    after confirmed HTTP 2xx.
 * 3. Automatic Fallback / Cross-OEM: Android Health Connect (`HealthConnectSyncEngine`) runs with
 *    deterministic source-precedence suppression for metric groups already covered by Data SDK, and
 *    automatically takes over on `2003 ERR_ACCESS_CONTROL`, Samsung Health unavailability, or partial
 *    Data SDK permissions — also uploading directly to Backend in background (eliminating the S3
 *    local-only 1000-record buffer overflow gap).
 */
class HealthMetricsSyncWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    companion object {
        private const val TAG = "AegisHealthMetricsWkr"
        const val PERIODIC_WORK_NAME = "aegis_health_metrics_sync_periodic_v1"
        const val ONESHOT_WORK_NAME = "aegis_health_metrics_sync_oneshot_v1"

        fun schedulePeriodic60m(
            context: Context,
            intervalMinutes: Long = HealthMetricsSyncConfig.TARGET_PERIODIC_INTERVAL_MINUTES,
        ): Boolean {
            val appCtx = context.applicationContext
            val safeInterval = intervalMinutes.coerceAtLeast(HealthMetricsSyncConfig.MIN_PERIODIC_INTERVAL_MINUTES)
            val request = PeriodicWorkRequestBuilder<HealthMetricsSyncWorker>(
                safeInterval,
                TimeUnit.MINUTES,
            )
                .setConstraints(
                    Constraints.Builder()
                        .setRequiredNetworkType(NetworkType.CONNECTED)
                        .setRequiresBatteryNotLow(false)
                        .build(),
                )
                .build()

            val wm = WorkManager.getInstance(appCtx)
            // Cancel legacy duplicate S3 local-only periodic worker so strictly ONE unified worker runs
            runCatching { wm.cancelUniqueWork(HealthConnectBackgroundWorker.PERIODIC_WORK_NAME) }
            wm.enqueueUniquePeriodicWork(
                PERIODIC_WORK_NAME,
                ExistingPeriodicWorkPolicy.UPDATE,
                request,
            )
            HealthMetricsCursorStore.setPeriodicScheduled(appCtx, true)
            Log.i(TAG, "Scheduled unified HealthMetricsSyncWorker intervalMin=$safeInterval")
            return true
        }

        /**
         * Controlled trigger for the EXACT SAME production worker without waiting 60 minutes
         * (used for manual sync or controlled physical testing).
         */
        fun enqueueControlledOneShot(
            context: Context,
            delaySeconds: Long = 0L,
            requireNetwork: Boolean = true,
        ): Boolean {
            val appCtx = context.applicationContext
            val builder = OneTimeWorkRequestBuilder<HealthMetricsSyncWorker>()
                .setInitialDelay(delaySeconds.coerceIn(0L, 600L), TimeUnit.SECONDS)
            if (requireNetwork) {
                builder.setConstraints(
                    Constraints.Builder()
                        .setRequiredNetworkType(NetworkType.CONNECTED)
                        .build(),
                )
            }
            WorkManager.getInstance(appCtx).enqueueUniqueWork(
                ONESHOT_WORK_NAME,
                ExistingWorkPolicy.REPLACE,
                builder.build(),
            )
            Log.i(TAG, "Enqueued controlled HealthMetricsSyncWorker delaySec=$delaySeconds")
            return true
        }

        fun cancelAll(context: Context) {
            val appCtx = context.applicationContext
            runCatching {
                val wm = WorkManager.getInstance(appCtx)
                wm.cancelUniqueWork(PERIODIC_WORK_NAME)
                wm.cancelUniqueWork(ONESHOT_WORK_NAME)
                wm.cancelUniqueWork(HealthConnectBackgroundWorker.PERIODIC_WORK_NAME)
                wm.cancelUniqueWork(HealthConnectBackgroundWorker.ONESHOT_WORK_NAME)
            }
            HealthMetricsCursorStore.clearAll(appCtx)
        }
    }

    override suspend fun doWork(): Result {
        val appCtx = applicationContext
        val rawSession = HealthMetricsCursorStore.readSession(appCtx)
        if (rawSession == null || rawSession.cycleId.isBlank() || rawSession.apiBaseUrl.isBlank() || rawSession.accessToken.isBlank()) {
            HealthMetricsCursorStore.recordRunSummary(
                context = appCtx,
                status = "skipped_unbound_session",
                primaryChannel = "none",
                fallbackUsed = false,
                dataSdkError = null,
                uploadedCount = 0,
                replacedCount = 0,
                deletedCount = 0,
            )
            return Result.success()
        }

        // TECH-01A TASK A: Pre-resolve valid JWT via single-flight native refresh coordinator
        var transientAuthFailure = false
        var activeSession = when (
            val preAuth = NativeAuthCoordinator.resolveAccessTokenForWorker(
                context = appCtx,
                expectedPatientId = rawSession.patientId,
                fallbackAccessToken = rawSession.accessToken,
                forceRefresh = false,
            )
        ) {
            is NativeTokenResolution.Ready -> rawSession.copy(accessToken = preAuth.state.accessToken)
            is NativeTokenResolution.TransientUnavailable -> {
                HealthMetricsCursorStore.recordRunSummary(
                    context = appCtx,
                    status = "retry_scheduled",
                    primaryChannel = "none",
                    fallbackUsed = false,
                    dataSdkError = preAuth.reason,
                    uploadedCount = 0,
                    replacedCount = 0,
                    deletedCount = 0,
                )
                return Result.retry()
            }
            is NativeTokenResolution.SessionRevoked -> {
                PhoneWatchFlushScheduler.cancelSchedule(appCtx)
                runCatching {
                    WearDataLayerClient.sendCommand(appCtx, "STOP_HR_MONITORING", ttlSeconds = 600)
                }
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                HealthMetricsCursorStore.recordRunSummary(
                    context = appCtx,
                    status = "auth_refresh_required",
                    primaryChannel = "none",
                    fallbackUsed = false,
                    dataSdkError = preAuth.reason,
                    uploadedCount = 0,
                    replacedCount = 0,
                    deletedCount = 0,
                )
                return Result.success()
            }
            is NativeTokenResolution.ReauthRequired -> {
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                HealthMetricsCursorStore.recordRunSummary(
                    context = appCtx,
                    status = "auth_refresh_required",
                    primaryChannel = "none",
                    fallbackUsed = false,
                    dataSdkError = null,
                    uploadedCount = 0,
                    replacedCount = 0,
                    deletedCount = 0,
                )
                return Result.success()
            }
            is NativeTokenResolution.SessionChanged -> return Result.success()
        }

        var sessionRevokedDuringRefresh = false
        var reauthRequiredDuringRefresh = false
        val performRevocationTeardown: (String) -> Unit = { reason ->
            runBlocking {
                NativeAuthCoordinator.markConfirmedSessionRevoked(
                    context = appCtx,
                    expectedPatientId = activeSession.patientId,
                    reason = reason,
                )
            }
            PhoneWatchFlushScheduler.cancelSchedule(appCtx)
            runBlocking {
                runCatching {
                    WearDataLayerClient.sendCommand(appCtx, "STOP_HR_MONITORING", ttlSeconds = 600)
                }
            }
            WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
        }

        val tokenRefresher: (String) -> String? = { failedToken ->
            runBlocking {
                val resolution = NativeAuthCoordinator.resolveAccessTokenForWorker(
                    context = appCtx,
                    expectedPatientId = activeSession.patientId,
                    fallbackAccessToken = "",
                    forceRefresh = true,
                    failedAccessToken = failedToken,
                )
                when (val outcome = HealthMetricsRefreshAuthPolicy.evaluate(resolution)) {
                    is HealthMetricsRefreshOutcome.Rotated -> {
                        activeSession = activeSession.copy(accessToken = outcome.newAccessToken)
                        outcome.newAccessToken
                    }
                    HealthMetricsRefreshOutcome.TransientUnavailable -> {
                        transientAuthFailure = true
                        null
                    }
                    is HealthMetricsRefreshOutcome.ConfirmedSessionRevoked -> {
                        sessionRevokedDuringRefresh = true
                        PhoneWatchFlushScheduler.cancelSchedule(appCtx)
                        runCatching {
                            WearDataLayerClient.sendCommand(appCtx, "STOP_HR_MONITORING", ttlSeconds = 600)
                        }
                        WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                        null
                    }
                    HealthMetricsRefreshOutcome.ReauthRequired -> {
                        reauthRequiredDuringRefresh = true
                        WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                        null
                    }
                    HealthMetricsRefreshOutcome.SessionChanged -> null
                }
            }
        }
        val session = activeSession

        // Sync device IANA timezone once per cycle/tz change
        val deviceTz = HealthConnectSyncEngine.getDeviceTimezoneId()
        if (HealthMetricsCursorStore.getLastSyncedTimezoneForCycle(appCtx, session.cycleId) != deviceTz) {
            transientAuthFailure = false
            if (HealthMetricsBackendUploader.syncTimezoneIfNeeded(activeSession, deviceTz, refreshAccessToken = tokenRefresher)) {
                HealthMetricsCursorStore.setLastSyncedTimezoneForCycle(appCtx, session.cycleId, deviceTz)
            }
            // TECH-01A (R-A6c): If timezone PUT encountered confirmed SessionRevoked or ReauthRequired
            // inside tokenRefresher, abort worker IMMEDIATELY — zero subsequent batch uploads or cursor moves!
            if (sessionRevokedDuringRefresh || reauthRequiredDuringRefresh) {
                HealthMetricsCursorStore.recordRunSummary(
                    context = appCtx,
                    status = "auth_refresh_required",
                    primaryChannel = "none",
                    fallbackUsed = false,
                    dataSdkError = if (sessionRevokedDuringRefresh) "session_revoked" else "auth_refresh_required",
                    uploadedCount = 0,
                    replacedCount = 0,
                    deletedCount = 0,
                )
                return Result.success()
            }
            transientAuthFailure = false
        }

        val state = HealthMetricsCursorStore.readCursorState(appCtx, session)
        val nowMs = System.currentTimeMillis()
        var totalUploaded = 0
        var totalReplaced = 0
        var totalDeleted = 0
        var retryableFailure = false
        var authFailure = false
        var newestSpo2Pct: Int? = null
        var newestSpo2MeasuredAtMs: Long = 0L

        fun observeSyncedSpO2(measurements: List<JSONObject>) {
            for (item in measurements) {
                if (!item.has("spo2") || item.isNull("spo2")) continue
                val pct = item.optInt("spo2", -1)
                if (pct !in 50..100) continue
                val tsIso = item.optString("measured_at", "").trim()
                val tsMs = runCatching { Instant.parse(tsIso).toEpochMilli() }.getOrNull() ?: continue
                if (tsMs > 0L && tsMs >= newestSpo2MeasuredAtMs) {
                    newestSpo2MeasuredAtMs = tsMs
                    newestSpo2Pct = pct
                }
            }
        }

        // 1. Primary Channel: Samsung Health Data SDK 1.1.0 (strictly READ-ONLY)
        val dataSdkOutcome = SamsungHealthDataSyncAdapter.pullDeltas(appCtx, session, state)
        val confirmedDataSdkKeys = linkedSetOf<String>()

        if (dataSdkOutcome.available && dataSdkOutcome.deltas.isNotEmpty()) {
            for (delta in dataSdkOutcome.deltas) {
                val combinedDeletes = linkedSetOf<String>().apply {
                    addAll(delta.deletedExternalIds)
                    // Flush any pending deletes belonging to this shelf's prefix
                    state.pendingDeleteIds.forEach { add(it) }
                }.toList()

                if (delta.measurements.isEmpty() && combinedDeletes.isEmpty()) {
                    // Empty delta with successful read -> safe to advance cursor & mark active
                    val nextC = HealthMetricsSyncConfig.nextCommittedCursor(
                        previousCursorUtcMs = state.metricCursorsUtcMs[delta.dataTypeKey],
                        candidateCursorUtcMs = delta.candidateCursorUtcMs,
                        deliveryConfirmed = true,
                    )
                    if (nextC != null) state.metricCursorsUtcMs[delta.dataTypeKey] = nextC
                    confirmedDataSdkKeys.add(delta.dataTypeKey)
                    continue
                }

                transientAuthFailure = false
                val uploadRes = HealthMetricsBackendUploader.uploadAtomicBatch(
                    session = activeSession,
                    measurements = delta.measurements,
                    deletedRecordIds = combinedDeletes,
                    replaceExistingExternalIds = true,
                    refreshAccessToken = tokenRefresher,
                )

                when (uploadRes.outcome) {
                    HealthMetricsBackendUploader.UploadOutcome.CONFIRMED -> {
                        totalUploaded += uploadRes.recordedCount
                        totalReplaced += uploadRes.replacedCount
                        totalDeleted += uploadRes.softDeletedCount
                        // Strictly advance cursor & bucket fingerprints ONLY after HTTP 2xx!
                        val nextC = HealthMetricsSyncConfig.nextCommittedCursor(
                            previousCursorUtcMs = state.metricCursorsUtcMs[delta.dataTypeKey],
                            candidateCursorUtcMs = delta.candidateCursorUtcMs,
                            deliveryConfirmed = true,
                        )
                        if (nextC != null) state.metricCursorsUtcMs[delta.dataTypeKey] = nextC
                        for ((bk, fp) in delta.newBucketFingerprints) {
                            state.bucketFingerprints[bk] = fp
                            state.bucketUpdatedAtMs[bk] = nowMs
                        }
                        combinedDeletes.forEach { state.pendingDeleteIds.remove(it) }
                        confirmedDataSdkKeys.add(delta.dataTypeKey)
                        observeSyncedSpO2(delta.measurements)
                    }
                    HealthMetricsBackendUploader.UploadOutcome.AUTH_ERROR -> {
                        // Preserve cursor & pending deletes cleanly without advancing
                        delta.deletedExternalIds.forEach { state.pendingDeleteIds.add(it) }
                        if (sessionRevokedDuringRefresh) {
                            authFailure = true
                        } else if (transientAuthFailure && !reauthRequiredDuringRefresh) {
                            retryableFailure = true
                        } else {
                            authFailure = true
                            if (uploadRes.isConfirmedRevocation) {
                                performRevocationTeardown("health_metrics_http_${uploadRes.httpStatus}_revoked")
                            }
                        }
                        break
                    }
                    HealthMetricsBackendUploader.UploadOutcome.FORBIDDEN_OPERATION -> {
                        // A-6: Non-revocation HTTP 403 (e.g., insufficient scope / closed operation):
                        // preserve cursors & session, NEVER revoke session or block Health Connect fallback!
                        delta.deletedExternalIds.forEach { state.pendingDeleteIds.add(it) }
                        Log.w(TAG, "Data SDK shelf=${delta.dataTypeKey} HTTP 403 forbidden operation; preserving session")
                    }
                    HealthMetricsBackendUploader.UploadOutcome.RETRYABLE_ERROR -> {
                        // Preserve cursor & pending deletes cleanly for next retry
                        delta.deletedExternalIds.forEach { state.pendingDeleteIds.add(it) }
                        retryableFailure = true
                    }
                    HealthMetricsBackendUploader.UploadOutcome.PERMANENT_CLIENT_ERROR -> {
                        // Do not advance cursor silently on unexpected 4xx
                        Log.w(TAG, "Data SDK shelf=${delta.dataTypeKey} rejected: ${uploadRes.errorSummary}")
                    }
                }
            }
            HealthMetricsCursorStore.saveCursorState(appCtx, session, state, nowMs)
        }

        // 2. Fallback & Cross-OEM Channel: Android Health Connect
        // Active whenever Data SDK returned 2003/unavailable/partial permissions OR for non-Samsung devices.
        // MEDIUM-1 fix: Build suppression plan strictly from `dataSdkOutcome.activeMetricKeys` (types
        // where Data SDK actually read cleanly; 2003/unavailable/denied types are absent so HC fallback
        // works 100%, while transient 5xx upload errors never cause spurious HC double-uploading!).
        var hcFallbackUsed = false
        if (!authFailure && !sessionRevokedDuringRefresh && !reauthRequiredDuringRefresh) {
            val suppressionPlan = HealthMetricsSyncConfig.buildHealthConnectSuppressionPlan(
                activeDataSdkKeys = dataSdkOutcome.activeMetricKeys,
            )
            val currentSuppressedKeys =
                suppressionPlan.suppressAllOriginsMetricKeys + suppressionPlan.suppressSamsungOriginMetricKeys
            val resetHcTokenForFallback = HealthMetricsSyncConfig.shouldResetHcTokenForFallback(
                previousSuppressedKeys = state.hcLastSuppressedKeys,
                currentSuppressedKeys = currentSuppressedKeys,
            )
            val hcResult = runCatching {
                HealthConnectSyncEngine.pullIncrementalChanges(
                    context = appCtx,
                    changesToken = if (resetHcTokenForFallback) null else state.hcChangesToken,
                    previousGrantedTypesSignature = state.hcGrantedSignature,
                    fallbackLookbackHours = HealthConnectSyncEngine.DEFAULT_FALLBACK_LOOKBACK_HOURS,
                    requireBackgroundPermission = true,
                )
            }.getOrNull()

            if (hcResult != null) {
                val hcSyncMode = hcResult["syncMode"]?.toString() ?: "unavailable"
                if (hcSyncMode in setOf("incremental", "initial_backfill", "token_expired_fallback", "permissions_expanded_backfill")) {
                    @Suppress("UNCHECKED_CAST")
                    val rawRecords = hcResult["records"] as? List<Map<String, Any?>> ?: emptyList()
                    @Suppress("UNCHECKED_CAST")
                    val hcDeleted = (hcResult["deletedRecordIds"] as? List<String>) ?: emptyList()
                    val nextHcToken = hcResult["nextChangesToken"]?.toString()?.takeIf { it.isNotBlank() }
                    val nextHcSig = hcResult["grantedTypesSignature"]?.toString()?.takeIf { it.isNotBlank() }

                    val filteredMeasurements = mutableListOf<JSONObject>()
                    for (rec in rawRecords) {
                        val metricType = rec["metricType"]?.toString() ?: continue
                        // MEDIUM-2 fix: Never duplicate operational HR (Sensor SDK) or out-of-scope
                        // Blood Pressure via HR-04 background worker.
                        if (metricType == "heart_rate" || metricType == "blood_pressure") continue
                        val origin = rec["dataOrigin"]?.toString().orEmpty()
                        if (suppressionPlan.shouldSuppressHealthConnectRecord(metricType, origin)) {
                            continue
                        }
                        mapHealthConnectRecordToBackendJson(session, rec)?.let { filteredMeasurements.add(it) }
                    }

                    if (filteredMeasurements.isNotEmpty() || hcDeleted.isNotEmpty()) {
                        hcFallbackUsed = true
                        transientAuthFailure = false
                        val hcUpload = HealthMetricsBackendUploader.uploadAtomicBatch(
                            session = activeSession,
                            measurements = filteredMeasurements,
                            deletedRecordIds = hcDeleted,
                            replaceExistingExternalIds = true,
                            refreshAccessToken = tokenRefresher,
                        )
                        when (hcUpload.outcome) {
                            HealthMetricsBackendUploader.UploadOutcome.CONFIRMED -> {
                                totalUploaded += hcUpload.recordedCount
                                totalReplaced += hcUpload.replacedCount
                                totalDeleted += hcUpload.softDeletedCount
                                state.hcChangesToken = nextHcToken
                                state.hcGrantedSignature = nextHcSig
                                state.hcLastSuppressedKeys.clear()
                                state.hcLastSuppressedKeys.addAll(currentSuppressedKeys)
                                observeSyncedSpO2(filteredMeasurements)
                            }
                            HealthMetricsBackendUploader.UploadOutcome.AUTH_ERROR -> {
                                if (sessionRevokedDuringRefresh) {
                                    authFailure = true
                                } else if (transientAuthFailure && !reauthRequiredDuringRefresh) {
                                    retryableFailure = true
                                } else {
                                    authFailure = true
                                    if (hcUpload.isConfirmedRevocation) {
                                        performRevocationTeardown("hc_fallback_http_${hcUpload.httpStatus}_revoked")
                                    }
                                }
                            }
                            HealthMetricsBackendUploader.UploadOutcome.FORBIDDEN_OPERATION -> {
                                Log.w(TAG, "HC fallback HTTP 403 forbidden operation; preserving session and cursors")
                            }
                            HealthMetricsBackendUploader.UploadOutcome.RETRYABLE_ERROR -> retryableFailure = true
                            HealthMetricsBackendUploader.UploadOutcome.PERMANENT_CLIENT_ERROR -> {
                                Log.w(TAG, "HC fallback upload rejected: ${hcUpload.errorSummary}")
                            }
                        }
                    } else if (nextHcToken != null) {
                        state.hcChangesToken = nextHcToken
                        state.hcGrantedSignature = nextHcSig
                        state.hcLastSuppressedKeys.clear()
                        state.hcLastSuppressedKeys.addAll(currentSuppressedKeys)
                    }
                    HealthMetricsCursorStore.saveCursorState(appCtx, session, state, nowMs)
                }
            }
        }

        val spo2ToForward = newestSpo2Pct
        if (spo2ToForward != null && newestSpo2MeasuredAtMs > 0L && !authFailure && !sessionRevokedDuringRefresh) {
            PhoneScenarioCoordinator.syncLatestSpO2ToWatch(
                context = appCtx,
                cycleId = session.cycleId,
                spo2Percent = spo2ToForward,
                measuredAtUtcMs = newestSpo2MeasuredAtMs,
            )
        }

        val primaryChannel = when {
            confirmedDataSdkKeys.isNotEmpty() -> HealthMetricsSyncConfig.TRANSPORT_ORIGIN_DATA_SDK
            hcFallbackUsed -> HealthMetricsSyncConfig.TRANSPORT_ORIGIN_HEALTH_CONNECT
            else -> if (dataSdkOutcome.available) HealthMetricsSyncConfig.TRANSPORT_ORIGIN_DATA_SDK else HealthMetricsSyncConfig.TRANSPORT_ORIGIN_HEALTH_CONNECT
        }
        val finalStatus = when {
            authFailure -> "auth_refresh_required"
            retryableFailure -> "retry_scheduled"
            else -> "ok"
        }
        HealthMetricsCursorStore.recordRunSummary(
            context = appCtx,
            status = finalStatus,
            primaryChannel = primaryChannel,
            fallbackUsed = hcFallbackUsed || dataSdkOutcome.fallbackRequired,
            dataSdkError = dataSdkOutcome.errorSummary,
            uploadedCount = totalUploaded,
            replacedCount = totalReplaced,
            deletedCount = totalDeleted,
        )
        Log.i(
            TAG,
            "HR04_SYNC_DONE status=$finalStatus primary=$primaryChannel fallback=$hcFallbackUsed " +
                "uploaded=$totalUploaded replaced=$totalReplaced deleted=$totalDeleted " +
                "dataSdkActive=${confirmedDataSdkKeys.size} dataSdkErr=${dataSdkOutcome.errorSummary}",
        )

        return if (retryableFailure && !authFailure) Result.retry() else Result.success()
    }

    private fun mapHealthConnectRecordToBackendJson(
        session: HealthMetricsCursorStore.SessionBinding,
        rec: Map<String, Any?>,
    ): JSONObject? {
        val metricType = rec["metricType"]?.toString() ?: return null
        val rawMeasuredAtMs = (rec["measuredAtEpochMs"] as? Number)?.toLong() ?: return null
        val winStartMs = (rec["windowStartEpochMs"] as? Number)?.toLong()
        val nowMs = System.currentTimeMillis()
        val measuredAtMs = if (winStartMs != null) {
            HealthMetricsSyncConfig.clampOngoingIntervalMeasuredAt(winStartMs, rawMeasuredAtMs, nowMs)
        } else {
            rawMeasuredAtMs
        }
        if (!HealthMetricsSyncConfig.passesCycleFloor(measuredAtMs, session.cycleFloorUtcMs)) return null
        val recordId = rec["hcRecordId"]?.toString()?.trim().orEmpty()
        val sampleKey = rec["sampleKey"]?.toString()?.trim().orEmpty()
        val lastModMs = (rec["lastModifiedEpochMs"] as? Number)?.toLong() ?: measuredAtMs
        if (recordId.isEmpty() || sampleKey.isEmpty()) return null

        val measuredAtIso = Instant.ofEpochMilli(measuredAtMs).toString()
        val meta = JSONObject().apply {
            put("ingestion_mode", "sync_backfill")
            put("transport_origin", HealthMetricsSyncConfig.TRANSPORT_ORIGIN_HEALTH_CONNECT)
            put("hc_record_id", recordId)
            put("external_record_id", sampleKey)
            put("idempotency_key", HealthMetricsSyncConfig.buildIdempotencyKey(session.cycleId, sampleKey, lastModMs.toString()))
            put("source_update_time", Instant.ofEpochMilli(lastModMs).toString())
            put("data_origin", rec["dataOrigin"]?.toString() ?: "unknown")
            put("recording_method", rec["recordingMethod"]?.toString() ?: "unknown")
            put("hardware_origin_verified", rec["hardwareOriginVerified"] == true)
            put("replace_by_external_record_id", true)
            (rec["windowStartEpochMs"] as? Number)?.toLong()?.let { put("window_start", Instant.ofEpochMilli(it).toString()) }
            (rec["windowEndEpochMs"] as? Number)?.toLong()?.let { put("window_end", Instant.ofEpochMilli(it).toString()) }
        }

        val item = JSONObject().apply {
            put("cycle_id", session.cycleId)
            put("measured_at", measuredAtIso)
            put("source", "watch_sensor")
            put("is_simulated", false)
            put("is_historical", false)
            put("ingestion_mode", "sync_backfill")
            put("phase", "standby")
            put("note", "health_connect_hr04_fallback")
        }

        when (metricType) {
            "resting_heart_rate" -> {
                val p = (rec["pulse"] as? Number)?.toInt() ?: return null
                item.put("pulse", p)
                item.put("phase", "resting")
                meta.put("context", "resting")
            }
            "oxygen_saturation" -> {
                val sp = (rec["spo2"] as? Number)?.toInt() ?: return null
                item.put("spo2", sp)
                meta.put("canonical_metric", "nocturnal_spo2")
                meta.put("substitutes_mode2_live_spo2", false)
            }
            "blood_pressure" -> {
                val sys = (rec["systolic"] as? Number)?.toInt() ?: return null
                val dia = (rec["diastolic"] as? Number)?.toInt() ?: return null
                item.put("systolic", sys)
                item.put("diastolic", dia)
            }
            "sleep" -> {
                val sleepHrs = (rec["sleepHours"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "sleep_session")
                meta.put("event", "sleep_end")
                meta.put("status", "completed")
                meta.put("is_complete", true)
                meta.put("sleep_session_id", sampleKey)
                meta.put("sleep_hours", sleepHrs)
                (rec["sleepStartEpochMs"] as? Number)?.toLong()?.let { meta.put("sleep_start", Instant.ofEpochMilli(it).toString()) }
                (rec["sleepEndEpochMs"] as? Number)?.toLong()?.let { meta.put("sleep_end", Instant.ofEpochMilli(it).toString()) }
                (rec["deepHours"] as? Number)?.toDouble()?.let { meta.put("deep_hours", it) }
                (rec["remHours"] as? Number)?.toDouble()?.let { meta.put("rem_hours", it) }
                (rec["lightHours"] as? Number)?.toDouble()?.let { meta.put("light_hours", it) }
                (rec["awakeHours"] as? Number)?.toDouble()?.let { meta.put("awake_hours", it) }
                (rec["awakeningsCount"] as? Number)?.toInt()?.let { meta.put("awakenings_count", it) }
            }
            "steps" -> {
                val steps = (rec["steps"] as? Number)?.toInt() ?: return null
                meta.put("canonical_metric", "steps")
                meta.put("steps", steps)
                meta.put("step_record_id", sampleKey)
                (rec["windowStartEpochMs"] as? Number)?.toLong()?.let { meta.put("steps_window_start", Instant.ofEpochMilli(it).toString()) }
                (rec["windowEndEpochMs"] as? Number)?.toLong()?.let { meta.put("steps_window_end", Instant.ofEpochMilli(it).toString()) }
            }
            "exercise" -> {
                val dur = (rec["workoutDurationMinutes"] as? Number)?.toInt() ?: return null
                item.put("phase", "workout")
                meta.put("canonical_metric", "exercise_session")
                meta.put("workout_session_id", sampleKey)
                meta.put("activity_record_id", sampleKey)
                meta.put("workout_type", rec["workoutType"]?.toString() ?: "workout")
                meta.put("workout_duration_minutes", dur)
                meta.put("activity_minutes", dur)
            }
            "active_calories" -> {
                val kcal = (rec["activeCaloriesKcal"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "activity_summary")
                meta.put("extra_metrics", JSONObject().apply {
                    put("active_calories_kcal", JSONObject().apply { put("value", kcal); put("unit", "kcal") })
                })
            }
            "total_calories" -> {
                val kcal = (rec["totalCaloriesKcal"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "activity_summary")
                meta.put("extra_metrics", JSONObject().apply {
                    put("total_calories_kcal", JSONObject().apply { put("value", kcal); put("unit", "kcal") })
                })
            }
            "distance" -> {
                val m = (rec["distanceMeters"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "activity_summary")
                meta.put("distance_meters", m)
            }
            "floors_climbed" -> {
                val f = (rec["floorsClimbed"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "floors_climbed")
                meta.put("floors_climbed", f)
            }
            "weight", "height", "body_fat", "lean_body_mass", "body_water_mass", "basal_metabolic_rate" -> {
                val bc = JSONObject()
                (rec["weightKg"] as? Number)?.toDouble()?.let { bc.put("weight_kg", it) }
                (rec["heightCm"] as? Number)?.toDouble()?.let { bc.put("height_cm", it) }
                (rec["bodyFatPct"] as? Number)?.toDouble()?.let { bc.put("body_fat_pct", it) }
                (rec["fatFreeMassKg"] as? Number)?.toDouble()?.let { bc.put("fat_free_mass_kg", it) }
                (rec["totalBodyWaterL"] as? Number)?.toDouble()?.let { bc.put("total_body_water_l", it) }
                (rec["basalMetabolicRateKcal"] as? Number)?.toInt()?.let { bc.put("basal_metabolic_rate_kcal", it) }
                if (bc.length() == 0) return null
                meta.put("canonical_metric", "body_composition")
                meta.put("body_composition", bc)
            }
            "nutrition" -> {
                @Suppress("UNCHECKED_CAST")
                val nutMap = rec["nutrition"] as? Map<String, Any?> ?: return null
                val nut = JSONObject()
                nutMap.forEach { (k, v) -> if (v != null) nut.put(k, v) }
                if (nut.length() == 0) return null
                meta.put("canonical_metric", "nutrition_intake")
                meta.put("nutrition", nut)
            }
            "hydration" -> {
                val ml = (rec["waterIntakeMl"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "water_intake")
                meta.put("water_intake_ml", ml)
            }
            "respiratory_rate" -> {
                val rr = (rec["respiratoryRate"] as? Number)?.toDouble() ?: return null
                meta.put("respiratory_rate", rr)
            }
            "skin_temperature" -> {
                val t = (rec["skinTemperatureC"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "skin_temperature")
                meta.put("skin_temperature_c", t)
            }
            "body_temperature" -> {
                val t = (rec["bodyTemperatureC"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "body_temperature")
                meta.put("body_temperature_c", t)
            }
            "blood_glucose" -> {
                val g = (rec["bloodGlucoseMmolL"] as? Number)?.toDouble() ?: return null
                meta.put("canonical_metric", "blood_glucose")
                meta.put("blood_glucose_mmol_l", g)
            }
            "hrv_rmssd" -> {
                val hrv = (rec["hrvRmssdMs"] as? Number)?.toDouble() ?: return null
                meta.put("hrv_rmssd_ms", hrv)
            }
            else -> return null
        }

        item.put("raw_metadata", meta)
        return item
    }
}

/**
 * TECH-01A (R-A6c): Pure-Kotlin classification of [NativeTokenResolution] outcomes inside
 * [HealthMetricsSyncWorker]'s `tokenRefresher` so `SessionRevoked` triggers immediate teardown
 * and worker abort, strictly separated from `ReauthRequired` and `TransientUnavailable`.
 */
internal sealed class HealthMetricsRefreshOutcome {
    data class Rotated(val newAccessToken: String) : HealthMetricsRefreshOutcome()
    data class ConfirmedSessionRevoked(val reason: String) : HealthMetricsRefreshOutcome()
    data object ReauthRequired : HealthMetricsRefreshOutcome()
    data object TransientUnavailable : HealthMetricsRefreshOutcome()
    data object SessionChanged : HealthMetricsRefreshOutcome()
}

internal object HealthMetricsRefreshAuthPolicy {
    fun evaluate(resolution: NativeTokenResolution): HealthMetricsRefreshOutcome = when (resolution) {
        is NativeTokenResolution.Ready -> HealthMetricsRefreshOutcome.Rotated(resolution.state.accessToken)
        is NativeTokenResolution.SessionRevoked -> HealthMetricsRefreshOutcome.ConfirmedSessionRevoked(resolution.reason)
        is NativeTokenResolution.ReauthRequired -> HealthMetricsRefreshOutcome.ReauthRequired
        is NativeTokenResolution.TransientUnavailable -> HealthMetricsRefreshOutcome.TransientUnavailable
        is NativeTokenResolution.SessionChanged -> HealthMetricsRefreshOutcome.SessionChanged
    }

    fun shouldAbortWorkerAfterRefreshFailure(outcome: HealthMetricsRefreshOutcome): Boolean = when (outcome) {
        is HealthMetricsRefreshOutcome.ConfirmedSessionRevoked,
        HealthMetricsRefreshOutcome.ReauthRequired,
        HealthMetricsRefreshOutcome.SessionChanged,
        -> true
        else -> false
    }

    fun requiresRevocationTeardown(outcome: HealthMetricsRefreshOutcome): Boolean =
        outcome is HealthMetricsRefreshOutcome.ConfirmedSessionRevoked
}
