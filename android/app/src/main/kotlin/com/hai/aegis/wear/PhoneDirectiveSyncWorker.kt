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
        val expectedCycleId = inputData.getString(KEY_EXPECTED_CYCLE_ID)?.trim().orEmpty()

        val session = WearRelayStorage.readSessionBinding(applicationContext)
        if (session == null ||
            session.apiBaseUrl.isBlank() ||
            session.accessToken.isBlank() ||
            session.cycleId.isBlank()
        ) {
            Log.i(TAG, "Directive sync skipped ($reason): incomplete or cleared session binding")
            cancelAwaitingAthenaCheck(applicationContext)
            return Result.success()
        }

        if (expectedCycleId.isNotEmpty() && session.cycleId != expectedCycleId) {
            Log.i(TAG, "Directive sync skipped ($reason): active cycle changed ($expectedCycleId -> ${session.cycleId})")
            return Result.success()
        }

        val encodedCycle = URLEncoder.encode(session.cycleId, "UTF-8")
        val endpoint = "${session.apiBaseUrl}/api/v1/vitals/monitoring/directive?cycle_id=$encodedCycle"
        val resp = fetchDirective(endpoint = endpoint, accessToken = session.accessToken)

        // Re-verify session did NOT change or get cleared while HTTP GET was in flight (G-07)
        val latestSession = WearRelayStorage.readSessionBinding(applicationContext)
        if (latestSession == null ||
            latestSession.patientHash != session.patientHash ||
            latestSession.cycleId != session.cycleId
        ) {
            Log.i(TAG, "Discarding in-flight directive response ($reason): session changed or logged out")
            cancelAwaitingAthenaCheck(applicationContext)
            return Result.success()
        }

        when {
            resp.code in 200..299 -> {
                val directive = resp.body?.let { raw -> runCatching { JSONObject(raw) }.getOrNull() }
                if (directive == null) {
                    Log.w(TAG, "Directive sync ($reason) returned empty/malformed JSON")
                    return Result.success()
                }
                val hrEnabled = directive.optBoolean("hr_observation_enabled", false)
                val gateStatus = directive.optNonNullString("activation_gate_status").orEmpty()
                Log.i(
                    TAG,
                    "Directive sync ($reason) HTTP ${resp.code}: cycle=${session.cycleId} " +
                        "mode=${directive.optString("mode")} hrObs=$hrEnabled gate=$gateStatus attempt=$attempt",
                )
                runCatching {
                    PhoneScenarioCoordinator.applyBackendDirective(
                        context = applicationContext,
                        directive = directive,
                        awaitingAttempt = attempt,
                    )
                }.onFailure { err ->
                    Log.w(TAG, "Failed applying synced Backend directive: ${err.message}")
                }
                WearDataLayerBridge.notifyMonitoringDirective(directive.toString())
                return Result.success()
            }
            resp.code == 401 || resp.code == 403 -> {
                // Revoked binding or expired token: NEVER activate monitoring; ensure Phone + Watch stopped.
                Log.w(TAG, "Directive sync ($reason) auth rejected (HTTP ${resp.code}); ensuring monitoring is stopped")
                PhoneWatchFlushScheduler.cancelSchedule(applicationContext)
                PhoneNotificationManager.dismissAllScenarioNotifications(applicationContext)
                WearDataLayerClient.sendCommand(
                    context = applicationContext,
                    commandType = "STOP_HR_MONITORING",
                    ttlSeconds = 600,
                )
                cancelAwaitingAthenaCheck(applicationContext)
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                return Result.success()
            }
            resp.code == 404 -> {
                Log.i(TAG, "Directive sync ($reason) HTTP 404 (cycle unavailable); stopping monitoring")
                PhoneWatchFlushScheduler.cancelSchedule(applicationContext)
                WearDataLayerClient.sendCommand(
                    context = applicationContext,
                    commandType = "STOP_HR_MONITORING",
                    ttlSeconds = 600,
                )
                cancelAwaitingAthenaCheck(applicationContext)
                return Result.success()
            }
            else -> {
                Log.w(TAG, "Directive sync ($reason) retryable failure (HTTP ${resp.code})")
                return if (runAttemptCount < 4) Result.retry() else Result.success()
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

        private const val KEY_REASON = "reason"
        private const val KEY_AWAITING_ATTEMPT = "awaiting_attempt"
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
                ExistingWorkPolicy.REPLACE,
                req,
            )
            Log.i(TAG, "Scheduled native ATHENA Stage 2 check in ${delaySec}s (attempt=${nextAttempt + 1}, cycle=$cycleId)")
        }

        fun cancelAwaitingAthenaCheck(context: Context) {
            WorkManager.getInstance(context.applicationContext).cancelUniqueWork(UNIQUE_AWAITING_WORK_NAME)
        }

        fun cancelAll(context: Context) {
            val wm = WorkManager.getInstance(context.applicationContext)
            wm.cancelUniqueWork(UNIQUE_IMMEDIATE_WORK_NAME)
            wm.cancelUniqueWork(UNIQUE_AWAITING_WORK_NAME)
        }
    }
}
