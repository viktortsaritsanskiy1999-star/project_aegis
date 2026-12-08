package com.hai.aegis.wear

import android.content.Context
import android.util.Log
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.Data
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.hai.aegis.auth.BackendAuthErrorKind
import com.hai.aegis.auth.NativeAuthCoordinator
import com.hai.aegis.auth.NativeAuthErrorClassifier
import com.hai.aegis.auth.NativeTokenResolution
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.nio.charset.StandardCharsets
import java.util.concurrent.TimeUnit

/**
 * HR-03A Authoritative Native Directive Synchronizer (WorkManager — ZERO competing FLUSH_HR scheduler).
 *
 * Serves three critical requirements even when the phone is locked and Flutter is closed:
 * 1. Automatic detection of ATHENA Stage 2 (`first_planned_question`) completion in Primary & NEO:
 *    bounded backoff checks (`awaiting_athena_stage1` / `awaiting_athena_stage2`) automatically
 *    transition Phone + Watch to `Normal 300s` without manual user action.
 * 2. Phone reboot recovery (`PhoneBootReceiver`) and Watch reconnect (`AegisWearableListenerService`):
 *    ALWAYS queries LIVE Backend `GET /api/v1/vitals/monitoring/directive` rather than replaying a
 *    stale cached directive — restoring exact live Backend state (Normal / Workout / Recovery / Mode 2)
 *    without arbitrarily resetting to Normal, and NEVER re-activating a completed cycle or revoked binding.
 * 3. Clean fail-closed enforcement on HTTP 401/403 (revoked device/token) or 404 (no active cycle).
 */
class PhoneDirectiveSyncWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val reason = inputData.getString(KEY_REASON) ?: "unspecified"
        val attempt = inputData.getInt(KEY_AWAITING_ATTEMPT, 0)
        val deferredStep = inputData.getInt(KEY_DEFERRED_RECOVERY_STEP, 0)
        val isDeferredRecoveryWorker = inputData.getBoolean(KEY_IS_DEFERRED_RECOVERY, false) ||
            reason.startsWith("deferred_recovery:")
        val isAwaitingAthenaWorker = inputData.getBoolean(KEY_IS_AWAITING_ATHENA, false) ||
            reason == "awaiting_athena_stage2"
        val expectedCycleId = inputData.getString(KEY_EXPECTED_CYCLE_ID)?.trim().orEmpty()

        val session = WearRelayStorage.readSessionBinding(applicationContext)
        if (session == null ||
            session.apiBaseUrl.isBlank() ||
            session.accessToken.isBlank() ||
            session.cycleId.isBlank()
        ) {
            Log.i(TAG, "Directive sync skipped ($reason): incomplete or cleared session binding")
            if (PhoneDirectiveRetryPolicy.shouldCancelAwaitingAthenaWork(isAwaitingAthenaWorker)) {
                cancelAwaitingAthenaCheck(applicationContext)
            }
            if (PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isDeferredRecoveryWorker)) {
                cancelDeferredRecovery(applicationContext)
            }
            return Result.success()
        }

        if (expectedCycleId.isNotEmpty() && session.cycleId != expectedCycleId) {
            Log.i(TAG, "Directive sync skipped ($reason): active cycle changed ($expectedCycleId -> ${session.cycleId})")
            return Result.success()
        }

        val currentUniqueWorkName = when {
            isDeferredRecoveryWorker -> UNIQUE_DEFERRED_RECOVERY_WORK_NAME
            isAwaitingAthenaWorker -> UNIQUE_AWAITING_WORK_NAME
            else -> UNIQUE_IMMEDIATE_WORK_NAME
        }

        // TECH-01A TASK A / R-A6a (#1): Resolve valid access token via single-flight native refresh coordinator
        // passing currentUniqueWorkName so confirmed revocation never self-cancels before STOP_HR_MONITORING.
        var activeToken = when (
            val initialAuth = NativeAuthCoordinator.resolveAccessTokenForWorker(
                context = applicationContext,
                expectedPatientId = session.patientId,
                fallbackAccessToken = session.accessToken,
                forceRefresh = false,
                excludeDirectiveWorkName = currentUniqueWorkName,
            )
        ) {
            is NativeTokenResolution.Ready -> initialAuth.state.accessToken
            is NativeTokenResolution.TransientUnavailable -> {
                Log.w(TAG, "Directive sync ($reason) deferred: transient auth/network (${initialAuth.reason})")
                return handleRetryableFailure(reason, session.cycleId, deferredStep, isDeferredRecoveryWorker)
            }
            is NativeTokenResolution.SessionRevoked -> {
                handleConfirmedSessionRevocation(reason, initialAuth.httpCode, isDeferredRecoveryWorker, isAwaitingAthenaWorker)
                return Result.success()
            }
            is NativeTokenResolution.ReauthRequired -> {
                Log.w(TAG, "Directive sync ($reason) paused: reauth required (${initialAuth.reason}); preserving monitoring")
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                return Result.success()
            }
            is NativeTokenResolution.SessionChanged -> {
                Log.i(TAG, "Directive sync skipped ($reason): session changed (${initialAuth.reason})")
                if (PhoneDirectiveRetryPolicy.shouldCancelAwaitingAthenaWork(isAwaitingAthenaWorker)) {
                    cancelAwaitingAthenaCheck(applicationContext)
                }
                if (PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isDeferredRecoveryWorker)) {
                    cancelDeferredRecovery(applicationContext)
                }
                return Result.success()
            }
        }

        val encodedCycle = URLEncoder.encode(session.cycleId, "UTF-8")
        val endpoint = "${session.apiBaseUrl}/api/v1/vitals/monitoring/directive?cycle_id=$encodedCycle"
        var resp = fetchDirective(endpoint = endpoint, accessToken = activeToken)

        // TECH-01A TASK A: On recoverable HTTP 401, perform single-flight JWT refresh + strictly 1 bounded retry
        if (resp.code == 401 &&
            NativeAuthErrorClassifier.classifyResourceResponse(resp.code, resp.body) == BackendAuthErrorKind.EXPIRED_ACCESS_TOKEN
        ) {
            when (
                val refreshed = NativeAuthCoordinator.resolveAccessTokenForWorker(
                    context = applicationContext,
                    expectedPatientId = session.patientId,
                    fallbackAccessToken = "",
                    forceRefresh = true,
                    failedAccessToken = activeToken,
                    excludeDirectiveWorkName = currentUniqueWorkName,
                )
            ) {
                is NativeTokenResolution.Ready -> {
                    activeToken = refreshed.state.accessToken
                    resp = fetchDirective(endpoint = endpoint, accessToken = activeToken)
                    if (resp.code == 401) {
                        // Second 401 immediately after fresh token rotation -> confirmed revocation
                        NativeAuthCoordinator.markConfirmedSessionRevoked(
                            context = applicationContext,
                            expectedPatientId = session.patientId,
                            reason = "directive_401_after_refresh",
                            excludeDirectiveWorkName = currentUniqueWorkName,
                        )
                        handleConfirmedSessionRevocation(reason, resp.code, isDeferredRecoveryWorker, isAwaitingAthenaWorker)
                        return Result.success()
                    }
                }
                is NativeTokenResolution.TransientUnavailable -> {
                    Log.w(TAG, "Directive sync ($reason) deferred after 401: transient refresh (${refreshed.reason})")
                    return handleRetryableFailure(reason, session.cycleId, deferredStep, isDeferredRecoveryWorker)
                }
                is NativeTokenResolution.SessionRevoked -> {
                    handleConfirmedSessionRevocation(reason, refreshed.httpCode, isDeferredRecoveryWorker, isAwaitingAthenaWorker)
                    return Result.success()
                }
                is NativeTokenResolution.ReauthRequired -> {
                    Log.w(TAG, "Directive sync ($reason) requires reauth (${refreshed.reason}); preserving monitoring")
                    WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                    return Result.success()
                }
                is NativeTokenResolution.SessionChanged -> {
                    if (PhoneDirectiveRetryPolicy.shouldCancelAwaitingAthenaWork(isAwaitingAthenaWorker)) {
                        cancelAwaitingAthenaCheck(applicationContext)
                    }
                    if (PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isDeferredRecoveryWorker)) {
                        cancelDeferredRecovery(applicationContext)
                    }
                    return Result.success()
                }
            }
        }

        // Re-verify session did NOT change or get cleared while HTTP GET was in flight (G-07)
        val latestSession = WearRelayStorage.readSessionBinding(applicationContext)
        if (latestSession == null ||
            latestSession.patientHash != session.patientHash ||
            latestSession.cycleId != session.cycleId
        ) {
            Log.i(TAG, "Discarding in-flight directive response ($reason): session changed or logged out")
            if (PhoneDirectiveRetryPolicy.shouldCancelAwaitingAthenaWork(isAwaitingAthenaWorker)) {
                cancelAwaitingAthenaCheck(applicationContext)
            }
            if (PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isDeferredRecoveryWorker)) {
                cancelDeferredRecovery(applicationContext)
            }
            return Result.success()
        }

        when {
            resp.code in 200..299 -> {
                val directive = resp.body?.let { raw -> runCatching { JSONObject(raw) }.getOrNull() }
                if (directive == null) {
                    Log.w(TAG, "Directive sync ($reason) returned empty/malformed JSON")
                    if (PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isDeferredRecoveryWorker)) {
                        cancelDeferredRecovery(applicationContext)
                    }
                    return Result.success()
                }
                val hrEnabled = directive.optBoolean("hr_observation_enabled", false)
                val gateStatus = directive.optNonNullString("activation_gate_status").orEmpty()
                Log.i(
                    TAG,
                    "Directive sync ($reason) HTTP ${resp.code}: cycle=${session.cycleId} " +
                        "mode=${directive.optString("mode")} hrObs=$hrEnabled gate=$gateStatus attempt=$attempt",
                )
                // B-1: Complete ALL suspend Watch directive dispatches BEFORE any WorkManager
                // cancellation, and never cancel our own running unique work name!
                runCatching {
                    PhoneScenarioCoordinator.applyBackendDirective(
                        context = applicationContext,
                        directive = directive,
                        awaitingAttempt = attempt,
                        skipCancelAwaitingSelf = isAwaitingAthenaWorker,
                    )
                }.onFailure { err ->
                    Log.w(TAG, "Failed applying synced Backend directive: ${err.message}")
                }
                WearDataLayerBridge.notifyMonitoringDirective(directive.toString())
                if (PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isDeferredRecoveryWorker)) {
                    cancelDeferredRecovery(applicationContext)
                }
                return Result.success()
            }
            resp.code == 401 || resp.code == 403 -> {
                val errKind = NativeAuthErrorClassifier.classifyResourceResponse(resp.code, resp.body)
                if (errKind == BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION) {
                    NativeAuthCoordinator.markConfirmedSessionRevoked(
                        context = applicationContext,
                        expectedPatientId = session.patientId,
                        reason = "directive_http_${resp.code}_revoked",
                        excludeDirectiveWorkName = currentUniqueWorkName,
                    )
                    handleConfirmedSessionRevocation(reason, resp.code, isDeferredRecoveryWorker, isAwaitingAthenaWorker)
                } else {
                    // Forbidden operation (non-revocation 403): NEVER revoke session or stop monitoring
                    Log.w(TAG, "Directive sync ($reason) HTTP ${resp.code} ($errKind); preserving session and monitoring")
                }
                return Result.success()
            }
            resp.code == 404 -> {
                Log.i(TAG, "Directive sync ($reason) HTTP 404 (cycle unavailable); stopping monitoring")
                WearRelayStorage.clearLastAppliedDirectiveSignature(applicationContext)
                PhoneWatchFlushScheduler.cancelSchedule(applicationContext)
                WearDataLayerClient.sendCommand(
                    context = applicationContext,
                    commandType = "STOP_HR_MONITORING",
                    ttlSeconds = 600,
                )
                if (PhoneDirectiveRetryPolicy.shouldCancelAwaitingAthenaWork(isAwaitingAthenaWorker)) {
                    cancelAwaitingAthenaCheck(applicationContext)
                }
                if (PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isDeferredRecoveryWorker)) {
                    cancelDeferredRecovery(applicationContext)
                }
                return Result.success()
            }
            else -> {
                Log.w(TAG, "Directive sync ($reason) retryable failure (HTTP ${resp.code})")
                return handleRetryableFailure(reason, session.cycleId, deferredStep, isDeferredRecoveryWorker)
            }
        }
    }

    private suspend fun handleConfirmedSessionRevocation(
        reason: String,
        httpCode: Int,
        isDeferredRecoveryWorker: Boolean,
        isAwaitingAthenaWorker: Boolean,
    ) {
        Log.w(TAG, "Directive sync ($reason) confirmed session revocation (HTTP $httpCode); stopping monitoring")
        WearRelayStorage.clearLastAppliedDirectiveSignature(applicationContext)
        PhoneWatchFlushScheduler.cancelSchedule(applicationContext)
        PhoneNotificationManager.dismissAllScenarioNotifications(applicationContext)
        WearDataLayerClient.sendCommand(
            context = applicationContext,
            commandType = "STOP_HR_MONITORING",
            ttlSeconds = 600,
        )
        if (PhoneDirectiveRetryPolicy.shouldCancelAwaitingAthenaWork(isAwaitingAthenaWorker)) {
            cancelAwaitingAthenaCheck(applicationContext)
        }
        if (PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isDeferredRecoveryWorker)) {
            cancelDeferredRecovery(applicationContext)
        }
        WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
    }

    private fun handleRetryableFailure(
        reason: String,
        cycleId: String,
        deferredStep: Int,
        isDeferredRecoveryWorker: Boolean,
    ): Result {
        return when (val decision = PhoneDirectiveRetryPolicy.decideOnRetryableFailure(runAttemptCount, deferredStep)) {
            PhoneDirectiveRetryPolicy.RetryDecision.RapidWorkManagerRetry -> Result.retry()
            is PhoneDirectiveRetryPolicy.RetryDecision.ScheduleDeferredRecovery -> {
                scheduleDeferredRecovery(
                    context = applicationContext,
                    reason = reason,
                    expectedCycleId = cycleId,
                    delaySeconds = decision.delaySeconds,
                    nextDeferredStep = decision.nextDeferredStep,
                    calledFromDeferredWorker = isDeferredRecoveryWorker,
                )
                Result.success()
            }
        }
    }

    private data class FetchResult(val code: Int, val body: String?)

    private fun fetchDirective(endpoint: String, accessToken: String): FetchResult {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(endpoint).openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 10_000
                readTimeout = 15_000
                setRequestProperty("Accept", "application/json")
                setRequestProperty("Authorization", "Bearer $accessToken")
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = stream?.let { input ->
                BufferedReader(InputStreamReader(input, StandardCharsets.UTF_8)).use { it.readText() }
            }
            FetchResult(code, body)
        } catch (t: Throwable) {
            Log.w(TAG, "HTTP GET directive failed: ${t.message}")
            FetchResult(-1, null)
        } finally {
            conn?.disconnect()
        }
    }

    companion object {
        private const val TAG = "AegisPhoneDirectiveSync"
        private const val UNIQUE_IMMEDIATE_WORK_NAME = "aegis_wear_directive_sync_now_v1"
        private const val UNIQUE_AWAITING_WORK_NAME = "aegis_wear_directive_await_athena_v1"
        private const val UNIQUE_DEFERRED_RECOVERY_WORK_NAME = "aegis_wear_directive_deferred_recovery_v1"

        private const val KEY_REASON = "reason"
        private const val KEY_AWAITING_ATTEMPT = "awaiting_attempt"
        private const val KEY_DEFERRED_RECOVERY_STEP = "deferred_recovery_step"
        private const val KEY_IS_DEFERRED_RECOVERY = "is_deferred_recovery"
        private const val KEY_IS_AWAITING_ATHENA = "is_awaiting_athena"
        private const val KEY_EXPECTED_CYCLE_ID = "expected_cycle_id"

        // Bounded backoff delays (seconds) for locked-phone / closed-Flutter ATHENA Stage 2 detection
        // (~6.5 minutes total across 12 checks; zero competing FLUSH_HR AlarmManager).
        private val AWAITING_DELAYS_SECONDS = longArrayOf(15L, 20L, 20L, 25L, 30L, 30L, 35L, 40L, 45L, 45L, 45L, 45L)

        fun enqueueImmediateSync(
            context: Context,
            reason: String,
            expectedCycleId: String? = null,
        ) {
            val data = Data.Builder()
                .putString(KEY_REASON, reason)
                .putInt(KEY_AWAITING_ATTEMPT, 0)
                .apply {
                    if (!expectedCycleId.isNullOrBlank()) {
                        putString(KEY_EXPECTED_CYCLE_ID, expectedCycleId.trim())
                    }
                }
                .build()
            val req = OneTimeWorkRequestBuilder<PhoneDirectiveSyncWorker>()
                .setInputData(data)
                .setConstraints(
                    Constraints.Builder()
                        .setRequiredNetworkType(NetworkType.CONNECTED)
                        .build()
                )
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                UNIQUE_IMMEDIATE_WORK_NAME,
                ExistingWorkPolicy.REPLACE,
                req,
            )
        }

        fun scheduleAwaitingAthenaCheck(
            context: Context,
            cycleId: String,
            nextAttempt: Int,
        ) {
            if (cycleId.isBlank() || nextAttempt >= AWAITING_DELAYS_SECONDS.size) {
                Log.i(TAG, "Awaiting ATHENA Stage 2 native poll reached bound (attempt=$nextAttempt); stopping")
                return
            }
            val delaySec = AWAITING_DELAYS_SECONDS[nextAttempt.coerceAtLeast(0)]
            val data = Data.Builder()
                .putString(KEY_REASON, "awaiting_athena_stage2")
                .putInt(KEY_AWAITING_ATTEMPT, nextAttempt + 1)
                .putBoolean(KEY_IS_AWAITING_ATHENA, true)
                .putString(KEY_EXPECTED_CYCLE_ID, cycleId.trim())
                .build()
            val req = OneTimeWorkRequestBuilder<PhoneDirectiveSyncWorker>()
                .setInitialDelay(delaySec, TimeUnit.SECONDS)
                .setInputData(data)
                .setConstraints(
                    Constraints.Builder()
                        .setRequiredNetworkType(NetworkType.CONNECTED)
                        .build()
                )
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                UNIQUE_AWAITING_WORK_NAME,
                ExistingWorkPolicy.APPEND_OR_REPLACE,
                req,
            )
            Log.i(TAG, "Scheduled native ATHENA Stage 2 check in ${delaySec}s (attempt=${nextAttempt + 1}, cycle=$cycleId)")
        }

        fun scheduleDeferredRecovery(
            context: Context,
            reason: String,
            expectedCycleId: String,
            delaySeconds: Long,
            nextDeferredStep: Int,
            calledFromDeferredWorker: Boolean = false,
        ) {
            if (expectedCycleId.isBlank()) return
            val boundedReason = PhoneDirectiveRetryPolicy.normalizeDeferredReason(reason)
            val data = Data.Builder()
                .putString(KEY_REASON, boundedReason)
                .putInt(KEY_AWAITING_ATTEMPT, 0)
                .putInt(KEY_DEFERRED_RECOVERY_STEP, nextDeferredStep)
                .putBoolean(KEY_IS_DEFERRED_RECOVERY, true)
                .putString(KEY_EXPECTED_CYCLE_ID, expectedCycleId.trim())
                .build()
            val req = OneTimeWorkRequestBuilder<PhoneDirectiveSyncWorker>()
                .setInitialDelay(delaySeconds.coerceAtLeast(60L), TimeUnit.SECONDS)
                .setInputData(data)
                .setConstraints(
                    Constraints.Builder()
                        .setRequiredNetworkType(NetworkType.CONNECTED)
                        .build()
                )
                .build()
            val policy = if (calledFromDeferredWorker) {
                ExistingWorkPolicy.APPEND_OR_REPLACE
            } else {
                ExistingWorkPolicy.REPLACE
            }
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                UNIQUE_DEFERRED_RECOVERY_WORK_NAME,
                policy,
                req,
            )
            Log.i(TAG, "Scheduled bounded deferred directive recovery in ${delaySeconds}s (step=$nextDeferredStep, cycle=$expectedCycleId, policy=$policy)")
        }

        fun cancelDeferredRecovery(context: Context) {
            WorkManager.getInstance(context.applicationContext).cancelUniqueWork(UNIQUE_DEFERRED_RECOVERY_WORK_NAME)
        }

        fun cancelAwaitingAthenaCheck(context: Context) {
            WorkManager.getInstance(context.applicationContext).cancelUniqueWork(UNIQUE_AWAITING_WORK_NAME)
        }

        fun cancelAll(context: Context) {
            cancelAllExcept(context, excludeUniqueWorkName = null)
        }

        fun cancelAllExcept(context: Context, excludeUniqueWorkName: String?) {
            val wm = WorkManager.getInstance(context.applicationContext)
            val skip = excludeUniqueWorkName?.trim()?.takeIf { it.isNotEmpty() }
            if (skip != UNIQUE_IMMEDIATE_WORK_NAME) {
                wm.cancelUniqueWork(UNIQUE_IMMEDIATE_WORK_NAME)
            }
            if (skip != UNIQUE_AWAITING_WORK_NAME) {
                wm.cancelUniqueWork(UNIQUE_AWAITING_WORK_NAME)
            }
            if (skip != UNIQUE_DEFERRED_RECOVERY_WORK_NAME) {
                wm.cancelUniqueWork(UNIQUE_DEFERRED_RECOVERY_WORK_NAME)
            }
        }
    }
}
