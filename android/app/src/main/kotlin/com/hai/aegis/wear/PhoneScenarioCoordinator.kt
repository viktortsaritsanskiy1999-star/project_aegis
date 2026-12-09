package com.hai.aegis.wear

import android.content.Context
import android.content.Intent
import android.util.Log
import com.hai.aegis.MainActivity
import com.hai.aegis.auth.BackendAuthErrorKind
import com.hai.aegis.auth.NativeAuthCoordinator
import com.hai.aegis.auth.NativeAuthErrorClassifier
import com.hai.aegis.auth.NativeTokenResolution
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.nio.charset.StandardCharsets
import java.text.SimpleDateFormat
import java.util.Locale
import java.util.TimeZone

/**
 * S4-C Phone-side authoritative Backend directive executor & interactive workout confirmation coordinator.
 *
 * Works seamlessly both when Flutter AEGIS is in foreground AND when BOTH screens are off /
 * Flutter is closed (invoked directly from [WearBackgroundUploadWorker], [AegisWearableListenerService],
 * and [PhoneWorkoutNotificationReceiver]).
 *
 * NEVER creates a parallel medical state machine — executes strictly what Backend's
 * `monitoring_directive` and existing `POST /api/v1/vitals/mode2/workout-response` return.
 */
object PhoneScenarioCoordinator {
    private const val TAG = "AegisPhoneScenario"
    private val coordinatorMutex = Mutex()

    suspend fun applyBackendDirective(
        context: Context,
        directive: JSONObject,
        awaitingAttempt: Int = 0,
        skipCancelAwaitingSelf: Boolean = false,
    ) = coordinatorMutex.withLock {
        applyBackendDirectiveLocked(
            appContext = context.applicationContext,
            directive = directive,
            awaitingAttempt = awaitingAttempt,
            skipCancelAwaitingSelf = skipCancelAwaitingSelf,
        )
    }

    private suspend fun applyBackendDirectiveLocked(
        appContext: Context,
        directive: JSONObject,
        awaitingAttempt: Int = 0,
        skipCancelAwaitingSelf: Boolean = false,
    ) {
        val directiveCycleId = directive.optNonNullString("cycle_id").orEmpty()
        val mode = directive.optString("mode", "normal").trim().lowercase().ifBlank { "normal" }
        val cadenceSec = directive.optInt("hr_upload_cadence_seconds", 300).coerceIn(15, 600)
        // HR-03A (G-05): Fail-CLOSED default (`false`) — never start continuous HR if key is omitted.
        val hrObservationEnabled = directive.optBoolean("hr_observation_enabled", false)
        val activationGateStatus = directive.optNonNullString("activation_gate_status").orEmpty()
        val thresholds = directive.optJSONObject("observation_thresholds")
        val requestSpo2 = directive.optBoolean("request_spo2", false)
        val spo2RequestId = directive.optNonNullString("spo2_request_id").orEmpty()
        val activeEpisodeId = directive.optNonNullString("active_episode_id").orEmpty()
        val activeSessionId = directive.optNonNullString("active_session_id").orEmpty()
        val activeEmergencyChatId = directive.optNonNullString("active_emergency_chat_id").orEmpty()
        val emergencyTrigger = directive.optBoolean("emergency_trigger", false)
        val wcObj = directive.optJSONObject("workout_confirmation")

        // 1. Sync Watch monitoring mode, planned upload cadence, observation gate, cycle_id,
        //    active session, workout start metadata, and read-only authoritative Backend thresholds.
        //    HR-02B Hypothesis C: declare single-owner flush scheduling (`phone_datalayer`) so Watch
        //    cancels competing periodic alarms and keeps only a >=15m disconnect safety watchdog.
        val flushOwner = "phone_datalayer"
        val prevSig = WearRelayStorage.getLastAppliedDirectiveSignature(appContext)
        // WEAR-UI-01 Final Remediation (#1): Preserve active WorkoutSession during repeat
        // non-critical Mode 2 ("Exercising?") when Backend reports `workout_session_active == true`.
        val workoutSessionActive = directive.optBoolean("workout_session_active", false) ||
            (mode == "workout" && activeSessionId.isNotEmpty()) ||
            (mode == "mode2" &&
                activeSessionId.isNotEmpty() &&
                wcObj?.optString("status", "") == "pending" &&
                wcObj.optNonNullString("session_id") == activeSessionId)
        var workoutMeta: JSONObject? = null
        if (hrObservationEnabled && workoutSessionActive && activeSessionId.isNotEmpty()) {
            workoutMeta = resolveWorkoutSessionMetaLocked(
                appContext = appContext,
                cycleId = directiveCycleId,
                sessionId = activeSessionId,
                wcObj = wcObj,
                directiveGeneratedAtIso = directive.optNonNullString("generated_at_utc"),
                forceRefreshSeedStats = prevSig.isNullOrBlank(),
            )
        } else {
            WearRelayStorage.clearCachedWorkoutSessionMeta(appContext)
            if (activeSessionId.isNotEmpty() && (mode == "recovery" || mode == "normal")) {
                PhoneWorkoutFinishWorker.cancelForSession(appContext, activeSessionId)
                WearRelayStorage.saveWorkoutFinishRecord(
                    appContext,
                    sessionId = activeSessionId,
                    record = JSONObject().apply {
                        put("session_id", activeSessionId)
                        put("cycle_id", directiveCycleId)
                        put("local_status", "confirmed")
                    },
                )
            }
        }
        val workoutStartedAtMs = workoutMeta?.optLong("started_at_utc_ms", 0L)?.takeIf { it > 0L }
        val workoutStartedAtAuth = workoutMeta?.optBoolean("authoritative", false) ?: false
        val workoutSeedStats = workoutMeta?.optJSONObject("seed_stats")
        val latestSyncedSpo2 = if (hrObservationEnabled && directiveCycleId.isNotEmpty()) {
            WearRelayStorage.getLatestSyncedSpO2(appContext, expectedCycleId = directiveCycleId)
        } else {
            null
        }
        val spo2SigPart = if (latestSyncedSpo2 != null) {
            "|spo2:${latestSyncedSpo2.optInt("spo2_percent", 0)}@${latestSyncedSpo2.optLong("measured_at_utc_ms", 0L)}"
        } else {
            ""
        }
        val workoutSigPart = if (workoutSessionActive && workoutStartedAtMs != null) {
            "|ws:$workoutStartedAtMs|$workoutStartedAtAuth"
        } else {
            ""
        }
        val sig = "$directiveCycleId|$mode|$cadenceSec|$hrObservationEnabled|$flushOwner|$activeSessionId|$workoutSessionActive|${thresholds?.toString() ?: ""}$workoutSigPart$spo2SigPart"
        if (sig != prevSig) {
            val cmdRes = if (!hrObservationEnabled) {
                // Step 4: Stop watch HR sensor cleanly when Backend disables HR observation
                val stopExtra = if (directiveCycleId.isNotEmpty()) {
                    JSONObject().put("cycle_id", directiveCycleId)
                } else {
                    null
                }
                WearDataLayerClient.sendCommand(
                    context = appContext,
                    commandType = "STOP_HR_MONITORING",
                    ttlSeconds = 600,
                    extraPayload = stopExtra,
                )
            } else {
                val extra = JSONObject().apply {
                    put("monitoring_mode", mode)
                    put("flush_scheduler_owner", flushOwner)
                    put("workout_session_active", workoutSessionActive)
                    if (directiveCycleId.isNotEmpty()) {
                        put("cycle_id", directiveCycleId)
                    }
                    if (activeSessionId.isNotEmpty()) {
                        put("active_session_id", activeSessionId)
                    }
                    if (workoutSessionActive && workoutStartedAtMs != null) {
                        put("workout_started_at_utc_ms", workoutStartedAtMs)
                        put("workout_started_at_authoritative", workoutStartedAtAuth)
                        if (workoutSeedStats != null) {
                            put("workout_seed_stats", workoutSeedStats)
                        }
                    }
                    if (latestSyncedSpo2 != null) {
                        put("latest_synced_spo2", latestSyncedSpo2)
                    }
                    if (thresholds != null) {
                        put("observation_thresholds", thresholds)
                    }
                }
                WearDataLayerClient.sendCommand(
                    context = appContext,
                    commandType = "SET_MONITORING_MODE",
                    cadenceSeconds = cadenceSec,
                    ttlSeconds = 600,
                    extraPayload = extra,
                )
            }
            // TECH-01A TASK B: Never cache `lastAppliedDirectiveSignature` merely on `sentViaMessage == true`!
            // Record pending `(commandId -> sig)` and promote ONLY when Watch ACKs `status == "applied"`.
            WearRelayStorage.recordPendingDirectiveCommand(
                context = appContext,
                commandId = cmdRes["commandId"]?.toString(),
                signature = sig,
            )
            Log.i(TAG, "Dispatched Watch monitoring directive (awaiting ACK): cycle=$directiveCycleId mode=$mode cadence=${cadenceSec}s owner=$flushOwner hrObs=$hrObservationEnabled gate=$activationGateStatus cmdId=${cmdRes["commandId"]} msg=${cmdRes["sentViaMessage"]} data=${cmdRes["sentViaDataClient"]}")
        }

        // HR-02B Hypothesis C: Keep single authoritative Phone-side periodic FLUSH_HR alarm synchronized
        // with Backend directive (cancels immediately when hrObservationEnabled == false).
        PhoneWatchFlushScheduler.syncSchedule(
            context = appContext,
            hrObservationEnabled = hrObservationEnabled,
            cadenceSeconds = cadenceSec,
            mode = mode,
        )

        // HR-03A (§5 / G-06): Automatically detect ATHENA Stage 2 completion even when Phone is locked
        // and Flutter is closed via bounded native WorkManager check (zero competing FLUSH_HR scheduler).
        if (!hrObservationEnabled &&
            directiveCycleId.isNotEmpty() &&
            activationGateStatus in setOf("awaiting_athena_stage1", "awaiting_athena_stage2")
        ) {
            PhoneDirectiveSyncWorker.scheduleAwaitingAthenaCheck(
                context = appContext,
                cycleId = directiveCycleId,
                nextAttempt = awaitingAttempt,
            )
        } else if (!skipCancelAwaitingSelf) {
            PhoneDirectiveSyncWorker.cancelAwaitingAthenaCheck(appContext)
        }

        // When Backend disables active monitoring (pre-ATHENA, NEO reassessment, completed),
        // also dismiss any lingering workout/scenario notifications so stale UI cannot survive.
        if (!hrObservationEnabled) {
            PhoneNotificationManager.dismissAllScenarioNotifications(appContext)
            WearRelayStorage.getActiveWorkoutRequestId(appContext)?.let { staleReqId ->
                dismissWorkoutConfirmationAcrossSurfacesLocked(
                    context = appContext,
                    requestId = staleReqId,
                    resolution = "monitoring_disabled",
                )
            }
            return
        }

        // 2. Automatic SpO2 spot measurement if Backend requests it for active Mode 2 (idempotent per episode)
        if (hrObservationEnabled &&
            requestSpo2 &&
            spo2RequestId.isNotEmpty() &&
            !WearRelayStorage.isSpo2RequestDispatched(appContext, spo2RequestId)
        ) {
            val spo2Res = WearDataLayerClient.sendCommand(
                context = appContext,
                commandType = "MEASURE_SPO2",
                ttlSeconds = 120,
            )
            // P1-5: Only mark SpO2 dispatched when delivered to reachable Watch node!
            if (spo2Res["sentViaMessage"] == true) {
                WearRelayStorage.markSpo2RequestDispatched(appContext, spo2RequestId)
                Log.i(TAG, "Automatically dispatched MEASURE_SPO2 for $spo2RequestId (never blocks Mode 2)")
            }
        }

        // 3. Synchronize Interactive Workout Confirmation ("Are you exercising?") across Android, Wear OS, & Flutter
        val activeReqId = WearRelayStorage.getActiveWorkoutRequestId(appContext)
        if (wcObj != null) {
            val requestId = wcObj.optString("request_id", "").trim()
            val episodeId = wcObj.optString("episode_id", "").trim()
            val cycleId = wcObj.optString("cycle_id", "").trim()
            val wcStatus = wcObj.optString("status", "").trim().lowercase()
            val triggerPulse = wcObj.optInt("trigger_pulse", 0)
            val baselinePulse = wcObj.optInt("baseline_pulse", 70)
            val measuredAtIso = wcObj.optString("measured_at_utc", "").trim()
            val expiresAtIso = wcObj.optString("expires_at_utc", "").trim()
            val emergencyChatId = wcObj.optNonNullString("emergency_chat_id")
            val expiresAtMs = parseIsoUtcMs(expiresAtIso) ?: (System.currentTimeMillis() + 600_000L)
            val measuredAtMs = parseIsoUtcMs(measuredAtIso) ?: System.currentTimeMillis()

            if (requestId.isNotEmpty() && episodeId.isNotEmpty()) {
                val existing = WearRelayStorage.getWorkoutConfirmationRecord(appContext, requestId)
                val existingLocalStatus = existing?.optString("local_status", "") ?: ""

                when (wcStatus) {
                    "pending" -> {
                        // P2-1: Include "retry_pending" so WorkManager retry is never clobbered by a duplicate prompt
                        val alreadyAnsweredLocally = existingLocalStatus in setOf(
                            "confirmed_yes",
                            "confirmed_no",
                            "submitting",
                            "retry_pending",
                            "auth_retry_pending",
                        )
                        val alreadyShown = existingLocalStatus == "pending"
                        if (!alreadyAnsweredLocally && System.currentTimeMillis() < expiresAtMs) {
                            val wcSessionId = wcObj.optNonNullString("session_id")
                            val record = JSONObject().apply {
                                put("request_id", requestId)
                                put("episode_id", episodeId)
                                put("cycle_id", cycleId)
                                put("trigger_pulse", triggerPulse)
                                put("baseline_pulse", baselinePulse)
                                put("measured_at_utc", measuredAtIso)
                                put("measured_at_utc_ms", measuredAtMs)
                                put("expires_at_utc", expiresAtIso)
                                put("expires_at_utc_ms", expiresAtMs)
                                if (emergencyChatId != null) put("emergency_chat_id", emergencyChatId)
                                if (wcSessionId != null) put("session_id", wcSessionId)
                                put("local_status", "pending")
                            }
                            WearRelayStorage.saveWorkoutConfirmationRecord(
                                appContext,
                                requestId = requestId,
                                record = record,
                                setActive = true,
                            )
                            if (!alreadyShown) {
                                // Surface 1: Android Notification (YES / NO)
                                PhoneNotificationManager.showWorkoutConfirmation(
                                    context = appContext,
                                    requestId = requestId,
                                    episodeId = episodeId,
                                    triggerPulse = triggerPulse,
                                    baselinePulse = baselinePulse,
                                    expiresAtUtcMs = expiresAtMs,
                                    emergencyChatId = emergencyChatId,
                                )
                                // Surface 2: Wear OS Notification (YES / NO)
                                val wearExtra = JSONObject().apply {
                                    put("request_id", requestId)
                                    put("episode_id", episodeId)
                                    put("trigger_pulse", triggerPulse)
                                    put("baseline_pulse", baselinePulse)
                                    put("measured_at_utc_ms", measuredAtMs)
                                    put("expires_at_utc_ms", expiresAtMs)
                                    if (emergencyChatId != null) put("emergency_chat_id", emergencyChatId)
                                }
                                WearDataLayerClient.sendCommand(
                                    context = appContext,
                                    commandType = "SHOW_WORKOUT_CONFIRMATION",
                                    ttlSeconds = ((expiresAtMs - System.currentTimeMillis()) / 1000L).toInt().coerceIn(30, 600),
                                    extraPayload = wearExtra,
                                )
                            }
                            // Surface 3: Flutter app (if mounted)
                            WearDataLayerBridge.notifyWorkoutConfirmationDirective(record.toString())
                        }
                    }
                    "answered", "expired" -> {
                        val resolution = if (wcStatus == "expired") {
                            "expired"
                        } else if (wcObj.optBoolean("answered_is_workout", false)) {
                            "answered_yes"
                        } else {
                            "answered_no"
                        }
                        dismissWorkoutConfirmationAcrossSurfacesLocked(
                            context = appContext,
                            requestId = requestId,
                            resolution = resolution,
                        )
                    }
                }
            }
        } else if (!activeReqId.isNullOrBlank()) {
            // Active Mode 2 episode closed on Backend -> dismiss any lingering confirmation prompt
            dismissWorkoutConfirmationAcrossSurfacesLocked(
                context = appContext,
                requestId = activeReqId,
                resolution = "episode_closed",
            )
        }

        // 4. Critical server Mode 2 escalation (e.g. during active workout with screen off / app in background):
        //    post BAL-exempt Open ATHENA Chat notification once per episode_id when Flutter is not foreground.
        val wcStatusNormalized = wcObj?.optString("status", "")?.trim()?.lowercase().orEmpty()
        if (mode == "mode2" &&
            activeEpisodeId.isNotEmpty() &&
            activeEmergencyChatId.isNotEmpty() &&
            wcStatusNormalized != "pending" &&
            !WearRelayStorage.isEmergencyEpisodeNotified(appContext, activeEpisodeId)
        ) {
            WearRelayStorage.markEmergencyEpisodeNotified(appContext, activeEpisodeId)
            val flutterVisible = PhoneNotificationManager.isDeviceUnlockedAndInteractive(appContext) &&
                WearDataLayerBridge.isForegroundActive()
            if (!flutterVisible) {
                val deepLinkPayload = JSONObject().apply {
                    put("chat_id", activeEmergencyChatId)
                    put("episode_id", activeEpisodeId)
                    put("request_id", "emg_$activeEpisodeId")
                    put("emergency_trigger", emergencyTrigger)
                    put("source", "mode2_server_escalation")
                }.toString()
                WearRelayStorage.savePendingAthenaDeepLink(appContext, deepLinkPayload)
                PhoneNotificationManager.showOpenAthenaChatNotification(
                    context = appContext,
                    emergencyChatId = activeEmergencyChatId,
                    episodeId = activeEpisodeId,
                    requestId = "emg_$activeEpisodeId",
                    emergencyTrigger = emergencyTrigger,
                    replyPreview = "Critical heart rate change detected. Tap to open ATHENA emergency chat.",
                )
            }
        }
    }

    /**
     * Handles YES / NO responses originating from Android notification OR Wear OS notification.
     * Submits directly to existing `POST /api/v1/vitals/mode2/workout-response` with canonical
     * `Idempotency-Key = requestId`, dismisses all surfaces, updates Watch cadence, and triggers
     * ATHENA chat navigation / deep link on NO.
     */
    suspend fun handleWorkoutConfirmationReply(
        context: Context,
        requestId: String,
        episodeId: String,
        isWorkout: Boolean,
        surface: String,
        sourceNodeId: String? = null,
        explicitExpiresAtMs: Long = 0L,
        explicitEmergencyChatId: String? = null,
    ): Boolean = coordinatorMutex.withLock {
        val appContext = context.applicationContext
        val nowMs = System.currentTimeMillis()
        val stored = WearRelayStorage.getWorkoutConfirmationRecord(appContext, requestId)
        val expiresAtMs = stored?.optLong("expires_at_utc_ms", 0L)?.takeIf { it > 0L } ?: explicitExpiresAtMs
        val existingStatus = stored?.optString("local_status", "") ?: ""

        // 1. Stale / expired guard
        if (expiresAtMs > 0L && nowMs > expiresAtMs && existingStatus !in setOf("confirmed_yes", "confirmed_no")) {
            Log.w(TAG, "Rejecting expired workout confirmation reply ($requestId, surface=$surface)")
            dismissWorkoutConfirmationAcrossSurfacesLocked(appContext, requestId, "expired")
            if (surface == "wear_notification") {
                WearDataLayerClient.sendWorkoutReplyAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    requestId = requestId,
                    status = "expired",
                    detail = "Request expired before answer was received.",
                )
            }
            return@withLock true
        }

        // 2. Single-decision idempotency guard (never double-submit or flip YES <-> NO!)
        if (existingStatus == "confirmed_yes" || existingStatus == "confirmed_no") {
            val prevIsWorkout = existingStatus == "confirmed_yes"
            val isConflict = prevIsWorkout != isWorkout
            val storedEp = stored?.optString("episode_id", "")?.ifBlank { episodeId } ?: episodeId
            val storedChat = stored?.optString("emergency_chat_id", "")?.ifBlank { null }
            Log.i(TAG, "Idempotent duplicate workout reply for $requestId (prev=$prevIsWorkout, incoming=$isWorkout, conflict=$isConflict, surface=$surface)")
            PhoneNotificationManager.dismissWorkoutConfirmation(appContext, onlyIfRequestId = requestId)
            if (isConflict) {
                WearDataLayerClient.sendCommand(
                    context = appContext,
                    commandType = "DISMISS_WORKOUT_CONFIRMATION",
                    ttlSeconds = 120,
                    extraPayload = JSONObject().apply {
                        put("request_id", requestId)
                        put("resolution", "conflict_dismissed")
                    },
                )
                WearDataLayerBridge.notifyWorkoutConfirmationDismissed(requestId, "conflict_dismissed")
            }
            if (surface == "wear_notification") {
                WearDataLayerClient.sendWorkoutReplyAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    requestId = requestId,
                    status = if (isConflict) "conflict_dismissed" else existingStatus,
                    detail = if (isConflict) {
                        "Already answered on another device."
                    } else if (prevIsWorkout) {
                        "Workout already confirmed."
                    } else {
                        "Already handed over to ATHENA chat."
                    },
                    episodeId = if (isConflict) null else storedEp,
                    emergencyChatId = if (isConflict) null else storedChat,
                )
            }
            return@withLock true
        }

        val session = WearRelayStorage.readSessionBinding(appContext)
        if (session == null || session.apiBaseUrl.isBlank() || session.accessToken.isBlank() || session.cycleId.isBlank()) {
            Log.w(TAG, "Relay session incomplete during workout reply $requestId; scheduling retry worker")
            PhoneWorkoutReplyWorker.enqueue(
                context = appContext,
                requestId = requestId,
                episodeId = episodeId,
                isWorkout = isWorkout,
                surface = surface,
                expiresAtUtcMs = expiresAtMs,
            )
            return@withLock false
        }

        val cycleId = stored?.optString("cycle_id", "")?.takeIf { it.isNotBlank() } ?: session.cycleId
        val triggerPulse = stored?.optInt("trigger_pulse", 0)?.takeIf { it > 0 }
        val baselinePulse = stored?.optInt("baseline_pulse", 0)?.takeIf { it > 0 }
        val measuredAtIso = stored?.optString("measured_at_utc", "")?.takeIf { it.isNotBlank() }
        val storedEmergencyChatId = stored?.optString("emergency_chat_id", "")?.takeIf { it.isNotBlank() }
            ?: explicitEmergencyChatId

        // Mark submitting before HTTP POST (B-3: persist BOTH pending_is_workout & answered_is_workout
        // so PhoneBootReceiver can always recover an interrupted in-flight YES/NO reply!)
        val submittingRecord = (stored ?: JSONObject().apply {
            put("request_id", requestId)
            put("episode_id", episodeId)
            put("cycle_id", cycleId)
        }).apply {
            put("local_status", "submitting")
            put("pending_is_workout", isWorkout)
            put("answered_is_workout", isWorkout)
            put("reply_surface", surface)
            put("answered_surface", surface)
        }
        WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = true)

        val body = JSONObject().apply {
            put("cycle_id", cycleId)
            put("is_workout", isWorkout)
            put("user_message", if (isWorkout) "Да, тренируюсь" else "Нет, не тренируюсь")
            put("idempotency_key", requestId)
            if (isWorkout) {
                val preservedSessionId = stored?.optString("session_id", "")?.takeIf { it.isNotBlank() }
                put("session_id", preservedSessionId ?: "ws_${episodeId.takeLast(12)}")
            }
            if (triggerPulse != null) put("trigger_pulse", triggerPulse)
            if (baselinePulse != null) put("baseline_pulse", baselinePulse)
            if (measuredAtIso != null) put("measured_at", measuredAtIso)
            put("source", "watch_sensor")
            put("is_simulated", false)
        }

        // TECH-01A TASK A: Resolve valid access token via single-flight native refresh coordinator
        var activeToken = when (
            val initialAuth = NativeAuthCoordinator.resolveAccessTokenForWorker(
                context = appContext,
                expectedPatientId = session.patientId,
                fallbackAccessToken = session.accessToken,
                forceRefresh = false,
            )
        ) {
            is NativeTokenResolution.Ready -> initialAuth.state.accessToken
            is NativeTokenResolution.TransientUnavailable -> {
                Log.w(TAG, "Workout reply $requestId deferred: transient auth/network (${initialAuth.reason}); preserving pending reply")
                submittingRecord.put("local_status", "retry_pending")
                submittingRecord.put("answered_is_workout", isWorkout)
                submittingRecord.put("answered_surface", surface)
                WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = true)
                PhoneWorkoutReplyWorker.enqueue(
                    context = appContext,
                    requestId = requestId,
                    episodeId = episodeId,
                    isWorkout = isWorkout,
                    surface = surface,
                    expiresAtUtcMs = expiresAtMs,
                )
                return@withLock false
            }
            is NativeTokenResolution.ReauthRequired -> {
                Log.w(TAG, "Workout reply $requestId awaiting reauth (${initialAuth.reason}); preserving pending reply without terminal drop")
                submittingRecord.put("local_status", "auth_retry_pending")
                submittingRecord.put("answered_is_workout", isWorkout)
                submittingRecord.put("answered_surface", surface)
                WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = true)
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                return@withLock true
            }
            is NativeTokenResolution.SessionRevoked -> {
                Log.w(TAG, "Workout reply $requestId aborted: confirmed session revocation")
                submittingRecord.put("local_status", "rejected_session_revoked")
                WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = false)
                PhoneWatchFlushScheduler.cancelSchedule(appContext)
                PhoneNotificationManager.dismissWorkoutConfirmation(appContext, onlyIfRequestId = requestId)
                WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                return@withLock true
            }
            is NativeTokenResolution.SessionChanged -> {
                Log.i(TAG, "Workout reply $requestId discarded: session changed (${initialAuth.reason})")
                return@withLock true
            }
        }

        val replyEndpoint = "${session.apiBaseUrl}/api/v1/vitals/mode2/workout-response"
        var httpRes = postJson(
            endpoint = replyEndpoint,
            accessToken = activeToken,
            idempotencyKey = requestId,
            bodyJson = body.toString(),
        )

        // TECH-01A TASK A: On recoverable HTTP 401, perform single-flight JWT refresh + strictly 1 bounded retry
        // preserving the EXACT SAME Idempotency-Key (`requestId`). Never silently drop YES/NO as rejected_401!
        if (httpRes.code == 401 &&
            NativeAuthErrorClassifier.classifyResourceResponse(httpRes.code, httpRes.body) == BackendAuthErrorKind.EXPIRED_ACCESS_TOKEN
        ) {
            when (
                val refreshed = NativeAuthCoordinator.resolveAccessTokenForWorker(
                    context = appContext,
                    expectedPatientId = session.patientId,
                    fallbackAccessToken = "",
                    forceRefresh = true,
                    failedAccessToken = activeToken,
                )
            ) {
                is NativeTokenResolution.Ready -> {
                    activeToken = refreshed.state.accessToken
                    httpRes = postJson(
                        endpoint = replyEndpoint,
                        accessToken = activeToken,
                        idempotencyKey = requestId,
                        bodyJson = body.toString(),
                    )
                    if (httpRes.code == 401) {
                        NativeAuthCoordinator.markConfirmedSessionRevoked(
                            context = appContext,
                            expectedPatientId = session.patientId,
                            reason = "workout_reply_401_after_refresh",
                        )
                        PhoneWatchFlushScheduler.cancelSchedule(appContext)
                        WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                    }
                }
                is NativeTokenResolution.TransientUnavailable -> {
                    Log.w(TAG, "Workout reply $requestId deferred after 401: transient refresh (${refreshed.reason})")
                    submittingRecord.put("local_status", "retry_pending")
                    submittingRecord.put("answered_is_workout", isWorkout)
                    submittingRecord.put("answered_surface", surface)
                    WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = true)
                    PhoneWorkoutReplyWorker.enqueue(
                        context = appContext,
                        requestId = requestId,
                        episodeId = episodeId,
                        isWorkout = isWorkout,
                        surface = surface,
                        expiresAtUtcMs = expiresAtMs,
                    )
                    return@withLock false
                }
                is NativeTokenResolution.ReauthRequired -> {
                    Log.w(TAG, "Workout reply $requestId awaiting reauth after 401 (${refreshed.reason}); preserving pending reply")
                    submittingRecord.put("local_status", "auth_retry_pending")
                    submittingRecord.put("answered_is_workout", isWorkout)
                    submittingRecord.put("answered_surface", surface)
                    WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = true)
                    WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                    return@withLock true
                }
                is NativeTokenResolution.SessionRevoked -> {
                    Log.w(TAG, "Workout reply $requestId confirmed session revocation during refresh")
                    submittingRecord.put("local_status", "rejected_session_revoked")
                    WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = false)
                    PhoneWatchFlushScheduler.cancelSchedule(appContext)
                    PhoneNotificationManager.dismissWorkoutConfirmation(appContext, onlyIfRequestId = requestId)
                    WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                    WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                    return@withLock true
                }
                is NativeTokenResolution.SessionChanged -> {
                    return@withLock true
                }
            }
        }

        if (httpRes.code in 200..299) {
            val respJson = try {
                JSONObject(httpRes.body.orEmpty())
            } catch (_: Throwable) {
                JSONObject()
            }
            val resolvedChatId = respJson.optNonNullString("emergency_chat_id") ?: storedEmergencyChatId
            val resolvedEpisodeId = respJson.optNonNullString("episode_id") ?: episodeId
            val resolvedSessionId = respJson.optNonNullString("session_id")
            val emergencyTrigger = respJson.optBoolean("emergency_trigger", false)
            val athenaReply = respJson.optNonNullString("last_athena_reply")

            val finalStatus = if (isWorkout) "confirmed_yes" else "confirmed_no"
            submittingRecord.apply {
                put("local_status", finalStatus)
                put("answered_is_workout", isWorkout)
                if (resolvedChatId != null) put("emergency_chat_id", resolvedChatId)
                if (resolvedSessionId != null) put("session_id", resolvedSessionId)
                put("emergency_trigger", emergencyTrigger)
                if (athenaReply != null) put("last_athena_reply", athenaReply)
            }
            WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = false)

            // Synchronize dismissal across Android + Watch + Flutter (scoped to matching requestId)
            PhoneNotificationManager.dismissWorkoutConfirmation(appContext, onlyIfRequestId = requestId)
            WearDataLayerClient.sendCommand(
                context = appContext,
                commandType = "DISMISS_WORKOUT_CONFIRMATION",
                ttlSeconds = 120,
                extraPayload = JSONObject().apply {
                    put("request_id", requestId)
                    put("resolution", if (isWorkout) "answered_yes" else "answered_no")
                },
            )

            // P1-4: Never locally invent Watch monitoring cadence; apply Backend's authoritative
            // `monitoring_directive` returned directly by `POST /api/v1/vitals/mode2/workout-response`!
            val serverDirective = respJson.optJSONObject("monitoring_directive")
            if (serverDirective != null) {
                applyBackendDirectiveLocked(appContext, serverDirective)
            }

            // Send honest delivery confirmation back to Watch if reply originated from Wear OS
            if (surface == "wear_notification") {
                WearDataLayerClient.sendWorkoutReplyAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    requestId = requestId,
                    status = finalStatus,
                    detail = if (isWorkout) {
                        "Workout confirmed with AEGIS."
                    } else {
                        "Delivered. Open ATHENA chat on your phone."
                    },
                    episodeId = resolvedEpisodeId,
                    emergencyChatId = resolvedChatId,
                )
            }

            // Notify Flutter bridge if Flutter is alive
            val resolvedEvent = JSONObject().apply {
                put("request_id", requestId)
                put("episode_id", resolvedEpisodeId)
                put("is_workout", isWorkout)
                put("surface", surface)
                if (resolvedChatId != null) put("emergency_chat_id", resolvedChatId)
                if (resolvedSessionId != null) put("session_id", resolvedSessionId)
                put("emergency_trigger", emergencyTrigger)
                if (athenaReply != null) put("last_athena_reply", athenaReply)
            }
            WearDataLayerBridge.notifyWorkoutConfirmationResolved(resolvedEvent.toString())

            // P1-6 & P1-7: On NO, NEVER rely on background BroadcastReceiver startActivity()
            // (silently blocked by Android 14-16 BAL!). Always post the BAL-exempt
            // PendingIntent.getActivity notification when not already delivered in-foreground,
            // strictly respecting Android lockscreen.
            if (!isWorkout) {
                if (resolvedEpisodeId.isNotBlank()) {
                    WearRelayStorage.markEmergencyEpisodeNotified(appContext, resolvedEpisodeId)
                }
                val deepLinkPayload = JSONObject().apply {
                    put("chat_id", resolvedChatId ?: "")
                    put("episode_id", resolvedEpisodeId)
                    put("request_id", requestId)
                    put("emergency_trigger", emergencyTrigger)
                    put("source", surface)
                }.toString()
                val deliveredLiveToForeground =
                    PhoneNotificationManager.isDeviceUnlockedAndInteractive(appContext) &&
                        WearDataLayerBridge.isForegroundActive() &&
                        WearDataLayerBridge.notifyOpenAthenaChatDeepLink(deepLinkPayload)
                if (!deliveredLiveToForeground) {
                    WearRelayStorage.savePendingAthenaDeepLink(appContext, deepLinkPayload)
                    PhoneNotificationManager.showOpenAthenaChatNotification(
                        context = appContext,
                        emergencyChatId = resolvedChatId,
                        episodeId = resolvedEpisodeId,
                        requestId = requestId,
                        emergencyTrigger = emergencyTrigger,
                        replyPreview = athenaReply,
                    )
                }
            }
            Log.i(TAG, "Workout confirmation reply delivered to Backend ($requestId, isWorkout=$isWorkout, surface=$surface, chat=$resolvedChatId)")
            return@withLock true
        }

        if (httpRes.code == 401 || httpRes.code == 403) {
            val authKind = NativeAuthErrorClassifier.classifyResourceResponse(httpRes.code, httpRes.body)
            if (authKind == BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION) {
                NativeAuthCoordinator.markConfirmedSessionRevoked(
                    context = appContext,
                    expectedPatientId = session.patientId,
                    reason = "workout_reply_http_${httpRes.code}_revoked",
                )
                PhoneWatchFlushScheduler.cancelSchedule(appContext)
                WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
            }
        }

        // Non-retryable terminal 4xx (e.g. 400/404/409/422, or confirmed 401 revocation after retry):
        // dismiss ONLY matching stale requestId across all 3 surfaces and reconcile directive.
        if (httpRes.code in 400..499 && httpRes.code != 408 && httpRes.code != 429) {
            Log.w(TAG, "Backend rejected workout reply $requestId with HTTP ${httpRes.code}: ${httpRes.body}")
            submittingRecord.put("local_status", "rejected_${httpRes.code}")
            WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = false)
            PhoneNotificationManager.dismissWorkoutConfirmation(appContext, onlyIfRequestId = requestId)
            WearDataLayerClient.sendCommand(
                context = appContext,
                commandType = "DISMISS_WORKOUT_CONFIRMATION",
                ttlSeconds = 120,
                extraPayload = JSONObject().apply {
                    put("request_id", requestId)
                    put("resolution", "rejected_${httpRes.code}")
                },
            )
            WearDataLayerBridge.notifyWorkoutConfirmationDismissed(requestId, "rejected_${httpRes.code}")
            if (surface == "wear_notification") {
                WearDataLayerClient.sendWorkoutReplyAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    requestId = requestId,
                    status = "rejected",
                    detail = "Server status ${httpRes.code}; synced with AEGIS.",
                )
            }
            if (httpRes.code != 401) {
                val dirUrl = "${session.apiBaseUrl}/api/v1/vitals/monitoring/directive?cycle_id=${URLEncoder.encode(cycleId, "UTF-8")}"
                val dirRes = getJson(endpoint = dirUrl, accessToken = activeToken)
                if (dirRes.code in 200..299 && !dirRes.body.isNullOrBlank()) {
                    try {
                        val authoritativeDirective = JSONObject(dirRes.body)
                        applyBackendDirectiveLocked(appContext, authoritativeDirective)
                    } catch (t: Throwable) {
                        Log.w(TAG, "Failed to parse reconciled directive after HTTP ${httpRes.code}: ${t.message}")
                    }
                }
            }
            return@withLock true
        }

        // Retryable network/5xx error -> schedule WorkManager retry with exact same canonical Idempotency-Key
        Log.w(TAG, "Transient failure delivering workout reply $requestId (HTTP ${httpRes.code}); enqueueing retry")
        submittingRecord.put("local_status", "retry_pending")
        submittingRecord.put("answered_is_workout", isWorkout)
        submittingRecord.put("answered_surface", surface)
        WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, submittingRecord, setActive = true)
        PhoneWorkoutReplyWorker.enqueue(
            context = appContext,
            requestId = requestId,
            episodeId = episodeId,
            isWorkout = isWorkout,
            surface = surface,
            expiresAtUtcMs = expiresAtMs,
        )
        false
    }

    /**
     * Called when Flutter's [VitalsActivityCheckModal] already submitted YES / NO to Backend
     * so Android & Wear OS notifications are immediately synchronized and dismissed.
     */
    suspend fun notifyResolvedFromFlutter(
        context: Context,
        requestId: String,
        isWorkout: Boolean,
    ) = coordinatorMutex.withLock {
        val appContext = context.applicationContext
        val resolution = if (isWorkout) "answered_yes" else "answered_no"
        val existing = WearRelayStorage.getWorkoutConfirmationRecord(appContext, requestId) ?: JSONObject().apply {
            put("request_id", requestId)
        }
        existing.put("local_status", if (isWorkout) "confirmed_yes" else "confirmed_no")
        existing.put("answered_is_workout", isWorkout)
        WearRelayStorage.saveWorkoutConfirmationRecord(appContext, requestId, existing, setActive = false)
        dismissWorkoutConfirmationAcrossSurfacesLocked(appContext, requestId, resolution)
    }

    /**
     * WEAR-UI-01 TASK B: Handles Watch-initiated Finish Workout confirmation via existing
     * `POST /api/v1/vitals/mode2/workout-finish` with strict deduplication, offline WorkManager
     * deferral (`PhoneWorkoutFinishWorker`), and immediate Phone + Watch directive synchronization.
     */
    suspend fun handleWorkoutFinishRequest(
        context: Context,
        sessionId: String,
        cycleId: String?,
        idempotencyKey: String,
        sourceNodeId: String? = null,
    ): Boolean = coordinatorMutex.withLock {
        val appContext = context.applicationContext
        val cleanSid = sessionId.trim()
        if (cleanSid.isEmpty()) return@withLock true
        val cleanIdem = idempotencyKey.trim().ifBlank { "wf_$cleanSid" }

        val existing = WearRelayStorage.getWorkoutFinishRecord(appContext, cleanSid)
        if (existing?.optString("local_status", "") == "confirmed") {
            Log.i(TAG, "Idempotent duplicate workout finish for $cleanSid; already confirmed")
            PhoneWorkoutFinishWorker.cancelForSession(appContext, cleanSid)
            WearDataLayerClient.sendWorkoutFinishAck(
                context = appContext,
                targetNodeId = sourceNodeId,
                sessionId = cleanSid,
                status = "confirmed",
                detail = "Workout already finished.",
            )
            return@withLock true
        }

        val session = WearRelayStorage.readSessionBinding(appContext)
        val requestedCycleId = cycleId?.trim().orEmpty()
        val boundCycleId = session?.cycleId?.trim().orEmpty()
        if (session != null && boundCycleId.isNotEmpty() && requestedCycleId.isNotEmpty() && requestedCycleId != boundCycleId) {
            Log.w(TAG, "Rejecting cross-cycle workout finish $cleanSid (reqCycle=$requestedCycleId != boundCycle=$boundCycleId)")
            PhoneWorkoutFinishWorker.cancelForSession(appContext, cleanSid)
            WearDataLayerClient.sendWorkoutFinishAck(
                context = appContext,
                targetNodeId = sourceNodeId,
                sessionId = cleanSid,
                status = "rejected",
                detail = "Stale medical cycle.",
            )
            return@withLock true
        }
        val effectiveCycleId = requestedCycleId.ifEmpty { boundCycleId }
        if (session == null || session.apiBaseUrl.isBlank() || effectiveCycleId.isEmpty()) {
            Log.w(TAG, "Relay session incomplete during watch workout finish $cleanSid; deferring")
            savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "retry_pending")
            PhoneWorkoutFinishWorker.enqueue(appContext, cleanSid, effectiveCycleId, cleanIdem)
            WearDataLayerClient.sendWorkoutFinishAck(
                context = appContext,
                targetNodeId = sourceNodeId,
                sessionId = cleanSid,
                status = "deferred_offline",
                detail = "Queued until phone session is ready.",
            )
            return@withLock false
        }

        savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "submitting")

        var activeToken = when (
            val initialAuth = NativeAuthCoordinator.resolveAccessTokenForWorker(
                context = appContext,
                expectedPatientId = session.patientId,
                fallbackAccessToken = session.accessToken,
                forceRefresh = false,
            )
        ) {
            is NativeTokenResolution.Ready -> initialAuth.state.accessToken
            is NativeTokenResolution.TransientUnavailable -> {
                Log.w(TAG, "Workout finish $cleanSid deferred: transient auth/network (${initialAuth.reason})")
                savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "retry_pending")
                PhoneWorkoutFinishWorker.enqueue(appContext, cleanSid, effectiveCycleId, cleanIdem)
                WearDataLayerClient.sendWorkoutFinishAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    sessionId = cleanSid,
                    status = "deferred_offline",
                    detail = "Phone offline; finish queued for reconnect.",
                )
                return@withLock false
            }
            is NativeTokenResolution.ReauthRequired -> {
                Log.w(TAG, "Workout finish $cleanSid awaiting reauth (${initialAuth.reason})")
                savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "auth_retry_pending")
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                WearDataLayerClient.sendWorkoutFinishAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    sessionId = cleanSid,
                    status = "deferred_offline",
                    detail = "Awaiting sign-in on phone.",
                )
                return@withLock true
            }
            is NativeTokenResolution.SessionRevoked -> {
                Log.w(TAG, "Workout finish $cleanSid aborted: confirmed session revocation")
                savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "rejected_session_revoked")
                PhoneWatchFlushScheduler.cancelSchedule(appContext)
                WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                WearDataLayerClient.sendWorkoutFinishAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    sessionId = cleanSid,
                    status = "rejected",
                    detail = "Session revoked.",
                )
                return@withLock true
            }
            is NativeTokenResolution.SessionChanged -> {
                return@withLock true
            }
        }

        val body = JSONObject().apply {
            put("cycle_id", effectiveCycleId)
            put("session_id", cleanSid)
        }.toString()
        val finishEndpoint = "${session.apiBaseUrl}/api/v1/vitals/mode2/workout-finish"
        var httpRes = postJson(
            endpoint = finishEndpoint,
            accessToken = activeToken,
            idempotencyKey = cleanIdem,
            bodyJson = body,
        )

        if (httpRes.code == 401 &&
            NativeAuthErrorClassifier.classifyResourceResponse(httpRes.code, httpRes.body) == BackendAuthErrorKind.EXPIRED_ACCESS_TOKEN
        ) {
            when (
                val refreshed = NativeAuthCoordinator.resolveAccessTokenForWorker(
                    context = appContext,
                    expectedPatientId = session.patientId,
                    fallbackAccessToken = "",
                    forceRefresh = true,
                    failedAccessToken = activeToken,
                )
            ) {
                is NativeTokenResolution.Ready -> {
                    activeToken = refreshed.state.accessToken
                    httpRes = postJson(
                        endpoint = finishEndpoint,
                        accessToken = activeToken,
                        idempotencyKey = cleanIdem,
                        bodyJson = body,
                    )
                    if (httpRes.code == 401) {
                        val postRefreshAuthKind = NativeAuthErrorClassifier.classifyResourceResponse(
                            httpRes.code,
                            httpRes.body,
                        )
                        if (postRefreshAuthKind == BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION) {
                            savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "rejected_session_revoked")
                            PhoneWorkoutFinishWorker.cancelForSession(appContext, cleanSid)
                            NativeAuthCoordinator.markConfirmedSessionRevoked(
                                context = appContext,
                                expectedPatientId = session.patientId,
                                reason = "workout_finish_401_after_refresh_revoked",
                            )
                            PhoneWatchFlushScheduler.cancelSchedule(appContext)
                            WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                            WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                            WearDataLayerClient.sendWorkoutFinishAck(
                                context = appContext,
                                targetNodeId = sourceNodeId,
                                sessionId = cleanSid,
                                status = "rejected",
                                detail = "Session revoked.",
                            )
                            return@withLock true
                        }
                        // Ambiguous repeated 401 after refresh: preserve telemetry & pending finish,
                        // request Flutter re-auth without wiping local binding or medical data.
                        savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "auth_retry_pending")
                        WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                        WearDataLayerClient.sendWorkoutFinishAck(
                            context = appContext,
                            targetNodeId = sourceNodeId,
                            sessionId = cleanSid,
                            status = "deferred_offline",
                            detail = "Awaiting sign-in on phone.",
                        )
                        return@withLock true
                    }
                }
                is NativeTokenResolution.TransientUnavailable -> {
                    savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "retry_pending")
                    PhoneWorkoutFinishWorker.enqueue(appContext, cleanSid, effectiveCycleId, cleanIdem)
                    WearDataLayerClient.sendWorkoutFinishAck(
                        context = appContext,
                        targetNodeId = sourceNodeId,
                        sessionId = cleanSid,
                        status = "deferred_offline",
                        detail = "Phone offline; finish queued for reconnect.",
                    )
                    return@withLock false
                }
                is NativeTokenResolution.ReauthRequired -> {
                    savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "auth_retry_pending")
                    WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                    WearDataLayerClient.sendWorkoutFinishAck(
                        context = appContext,
                        targetNodeId = sourceNodeId,
                        sessionId = cleanSid,
                        status = "deferred_offline",
                        detail = "Awaiting sign-in on phone.",
                    )
                    return@withLock true
                }
                is NativeTokenResolution.SessionRevoked -> {
                    savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "rejected_session_revoked")
                    PhoneWatchFlushScheduler.cancelSchedule(appContext)
                    WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                    WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                    WearDataLayerClient.sendWorkoutFinishAck(
                        context = appContext,
                        targetNodeId = sourceNodeId,
                        sessionId = cleanSid,
                        status = "rejected",
                        detail = "Session revoked.",
                    )
                    return@withLock true
                }
                is NativeTokenResolution.SessionChanged -> {
                    return@withLock true
                }
            }
        }

        if (httpRes.code in 200..299) {
            savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "confirmed")
            PhoneWorkoutFinishWorker.cancelForSession(appContext, cleanSid)
            WearRelayStorage.clearCachedWorkoutSessionMeta(appContext)

            // Confirm to Watch immediately, then reconcile authoritative Recovery directive for both Phone & Watch.
            WearDataLayerClient.sendWorkoutFinishAck(
                context = appContext,
                targetNodeId = sourceNodeId,
                sessionId = cleanSid,
                status = "confirmed",
                detail = "Workout finished; recovery monitoring active.",
            )

            val dirUrl = "${session.apiBaseUrl}/api/v1/vitals/monitoring/directive?cycle_id=${URLEncoder.encode(effectiveCycleId, "UTF-8")}"
            val dirRes = getJson(endpoint = dirUrl, accessToken = activeToken)
            if (dirRes.code in 200..299 && !dirRes.body.isNullOrBlank()) {
                try {
                    val authoritativeDirective = JSONObject(dirRes.body)
                    applyBackendDirectiveLocked(appContext, authoritativeDirective)
                    WearDataLayerBridge.notifyMonitoringDirective(authoritativeDirective.toString())
                } catch (t: Throwable) {
                    Log.w(TAG, "Failed to parse monitoring directive after workout finish: ${t.message}")
                }
            }
            Log.i(TAG, "Watch-initiated workout finish confirmed on Backend (session=$cleanSid, cycle=$effectiveCycleId)")
            return@withLock true
        }

        if (httpRes.code == 401 || httpRes.code == 403) {
            val authKind = NativeAuthErrorClassifier.classifyResourceResponse(httpRes.code, httpRes.body)
            if (authKind == BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION) {
                savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "rejected_session_revoked")
                PhoneWorkoutFinishWorker.cancelForSession(appContext, cleanSid)
                NativeAuthCoordinator.markConfirmedSessionRevoked(
                    context = appContext,
                    expectedPatientId = session.patientId,
                    reason = "workout_finish_http_${httpRes.code}_revoked",
                )
                PhoneWatchFlushScheduler.cancelSchedule(appContext)
                WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                WearDataLayerClient.sendWorkoutFinishAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    sessionId = cleanSid,
                    status = "rejected",
                    detail = "Session revoked.",
                )
                return@withLock true
            }
            if (httpRes.code == 401) {
                savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "auth_retry_pending")
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
                WearDataLayerClient.sendWorkoutFinishAck(
                    context = appContext,
                    targetNodeId = sourceNodeId,
                    sessionId = cleanSid,
                    status = "deferred_offline",
                    detail = "Awaiting sign-in on phone.",
                )
                return@withLock true
            }
        }

        if (httpRes.code in 400..499 && httpRes.code != 408 && httpRes.code != 429) {
            Log.w(TAG, "Backend rejected workout finish $cleanSid with HTTP ${httpRes.code}: ${httpRes.body}")
            savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "rejected_${httpRes.code}")
            PhoneWorkoutFinishWorker.cancelForSession(appContext, cleanSid)
            WearDataLayerClient.sendWorkoutFinishAck(
                context = appContext,
                targetNodeId = sourceNodeId,
                sessionId = cleanSid,
                status = "rejected",
                detail = "Server status ${httpRes.code}.",
            )
            if (httpRes.code != 401) {
                val dirUrl = "${session.apiBaseUrl}/api/v1/vitals/monitoring/directive?cycle_id=${URLEncoder.encode(effectiveCycleId, "UTF-8")}"
                val dirRes = getJson(endpoint = dirUrl, accessToken = activeToken)
                if (dirRes.code in 200..299 && !dirRes.body.isNullOrBlank()) {
                    runCatching {
                        val authoritativeDirective = JSONObject(dirRes.body)
                        applyBackendDirectiveLocked(appContext, authoritativeDirective)
                        WearDataLayerBridge.notifyMonitoringDirective(authoritativeDirective.toString())
                    }
                }
            }
            return@withLock true
        }

        // Transient network/5xx -> preserve active workout on Watch and enqueue WorkManager retry.
        Log.w(TAG, "Transient failure delivering watch workout finish $cleanSid (HTTP ${httpRes.code}); enqueueing retry")
        savePendingWorkoutFinishLocked(appContext, cleanSid, effectiveCycleId, cleanIdem, "retry_pending")
        PhoneWorkoutFinishWorker.enqueue(appContext, cleanSid, effectiveCycleId, cleanIdem)
        WearDataLayerClient.sendWorkoutFinishAck(
            context = appContext,
            targetNodeId = sourceNodeId,
            sessionId = cleanSid,
            status = "deferred_offline",
            detail = "Phone offline; finish queued for reconnect.",
        )
        false
    }

    private fun savePendingWorkoutFinishLocked(
        context: Context,
        sessionId: String,
        cycleId: String,
        idempotencyKey: String,
        status: String,
    ) {
        val boundHash = WearRelayStorage.getBoundPatientHash(context).orEmpty()
        WearRelayStorage.saveWorkoutFinishRecord(
            context,
            sessionId = sessionId,
            record = JSONObject().apply {
                put("session_id", sessionId)
                put("cycle_id", cycleId)
                if (boundHash.isNotEmpty()) put("patient_hash", boundHash)
                put("idempotency_key", idempotencyKey)
                put("local_status", status)
                put("updated_at_utc_ms", System.currentTimeMillis())
            },
        )
    }

    /**
     * WEAR-UI-01 SpO2 Addendum: Forwards the latest valid SpO2 already collected by existing
     * hourly Samsung Health / Health Connect sync to the Watch via the existing Wear Data Layer
     * command channel (`PING_STATUS` extraPayload), without starting any new measurement or timer.
     */
    suspend fun syncLatestSpO2ToWatch(
        context: Context,
        cycleId: String,
        spo2Percent: Int,
        measuredAtUtcMs: Long,
    ) {
        val appContext = context.applicationContext
        val updated = WearRelayStorage.saveLatestSyncedSpO2(
            context = appContext,
            cycleId = cycleId,
            spo2Percent = spo2Percent,
            measuredAtUtcMs = measuredAtUtcMs,
        )
        if (!updated) return
        val extra = JSONObject().apply {
            put("cycle_id", cycleId.trim())
            put(
                "latest_synced_spo2",
                JSONObject().apply {
                    put("cycle_id", cycleId.trim())
                    put("spo2_percent", spo2Percent)
                    put("measured_at_utc_ms", measuredAtUtcMs)
                },
            )
        }
        runCatching {
            WearDataLayerClient.sendCommand(
                context = appContext,
                commandType = "PING_STATUS",
                ttlSeconds = 3600,
                extraPayload = extra,
            )
        }.onFailure { t ->
            Log.w(TAG, "Deferred synced SpO2 push to Watch: ${t.message}")
        }
    }

    private suspend fun resolveWorkoutSessionMetaLocked(
        appContext: Context,
        cycleId: String,
        sessionId: String,
        wcObj: JSONObject?,
        directiveGeneratedAtIso: String?,
        forceRefreshSeedStats: Boolean = false,
    ): JSONObject? {
        val cached = WearRelayStorage.getCachedWorkoutSessionMeta(appContext, cycleId, sessionId)
        if (!forceRefreshSeedStats && cached != null && cached.optBoolean("authoritative", false)) {
            return cached
        }

        val session = WearRelayStorage.readSessionBinding(appContext)
        if (session != null && session.apiBaseUrl.isNotBlank() && cycleId.isNotBlank()) {
            val tokenRes = NativeAuthCoordinator.resolveAccessTokenForWorker(
                context = appContext,
                expectedPatientId = session.patientId,
                fallbackAccessToken = session.accessToken,
                forceRefresh = false,
            )
            if (tokenRes is NativeTokenResolution.Ready) {
                val url = "${session.apiBaseUrl}/api/v1/vitals/workout/session/" +
                    "${URLEncoder.encode(sessionId, "UTF-8")}/telemetry?cycle_id=${URLEncoder.encode(cycleId, "UTF-8")}"
                val resp = getJson(endpoint = url, accessToken = tokenRes.state.accessToken)
                if (resp.code in 200..299 && !resp.body.isNullOrBlank()) {
                    val parsed = parseAuthoritativeWorkoutMeta(
                        cycleId = cycleId,
                        sessionId = sessionId,
                        rawBody = resp.body,
                    )
                    if (parsed != null) {
                        WearRelayStorage.saveCachedWorkoutSessionMeta(appContext, parsed)
                        return parsed
                    }
                }
            }
        }

        if (cached != null) return cached

        val fallbackStartedMs = parseIsoUtcMs(wcObj?.optNonNullString("measured_at_utc"))
            ?: WearRelayStorage.getActiveWorkoutRequestId(appContext)
                ?.let { WearRelayStorage.getWorkoutConfirmationRecord(appContext, it) }
                ?.optLong("measured_at_utc_ms", 0L)
                ?.takeIf { it > 0L }
            ?: parseIsoUtcMs(directiveGeneratedAtIso)
            ?: System.currentTimeMillis()
        return JSONObject().apply {
            put("cycle_id", cycleId)
            put("session_id", sessionId)
            put("started_at_utc_ms", fallbackStartedMs)
            put("authoritative", false)
        }
    }

    private fun parseAuthoritativeWorkoutMeta(
        cycleId: String,
        sessionId: String,
        rawBody: String,
    ): JSONObject? {
        val obj = runCatching { JSONObject(rawBody) }.getOrNull() ?: return null
        val startedMs = parseIsoUtcMs(obj.optNonNullString("started_at_utc")) ?: return null
        var seedObj: JSONObject? = null
        val pointsArr = obj.optJSONArray("points")
        if (pointsArr != null && pointsArr.length() > 0) {
            var minBpm = Int.MAX_VALUE
            var maxBpm = Int.MIN_VALUE
            var sumBpm = 0L
            var count = 0
            var earliestMs = Long.MAX_VALUE
            var latestMs = Long.MIN_VALUE
            for (i in 0 until pointsArr.length()) {
                val pt = pointsArr.optJSONObject(i) ?: continue
                val bpm = pt.optInt("pulse", -1)
                val ts = parseIsoUtcMs(pt.optNonNullString("measured_at_utc")) ?: continue
                if (bpm !in 20..300) continue
                if (bpm < minBpm) minBpm = bpm
                if (bpm > maxBpm) maxBpm = bpm
                sumBpm += bpm.toLong()
                count += 1
                if (ts < earliestMs) earliestMs = ts
                if (ts > latestMs) latestMs = ts
            }
            if (count > 0) {
                seedObj = JSONObject().apply {
                    put("min_bpm", minBpm)
                    put("max_bpm", maxBpm)
                    put("sum_bpm", sumBpm)
                    put("count", count)
                    put("earliest_measured_at_utc_ms", earliestMs)
                    put("last_measured_at_utc_ms", latestMs)
                }
            }
        }
        return JSONObject().apply {
            put("cycle_id", cycleId)
            put("session_id", sessionId)
            put("started_at_utc_ms", startedMs)
            put("authoritative", true)
            if (seedObj != null) {
                put("seed_stats", seedObj)
            }
        }
    }

    private suspend fun dismissWorkoutConfirmationAcrossSurfacesLocked(
        context: Context,
        requestId: String,
        resolution: String,
    ) {
        val existing = WearRelayStorage.getWorkoutConfirmationRecord(context, requestId)
        if (existing != null && existing.optString("local_status") == "pending") {
            existing.put("local_status", resolution)
            WearRelayStorage.saveWorkoutConfirmationRecord(context, requestId, existing, setActive = false)
        } else if (WearRelayStorage.getActiveWorkoutRequestId(context) == requestId) {
            WearRelayStorage.clearActiveWorkoutRequestId(context)
        }
        PhoneNotificationManager.dismissWorkoutConfirmation(context, onlyIfRequestId = requestId)
        WearDataLayerClient.sendCommand(
            context = context,
            commandType = "DISMISS_WORKOUT_CONFIRMATION",
            ttlSeconds = 120,
            extraPayload = JSONObject().apply {
                put("request_id", requestId)
                put("resolution", resolution)
            },
        )
        WearDataLayerBridge.notifyWorkoutConfirmationDismissed(requestId, resolution)
    }

    private data class HttpResponse(val code: Int, val body: String?)

    private fun getJson(
        endpoint: String,
        accessToken: String,
    ): HttpResponse {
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
            val text = stream?.let { s ->
                BufferedReader(InputStreamReader(s, StandardCharsets.UTF_8)).use { it.readText() }
            }
            HttpResponse(code, text)
        } catch (t: Throwable) {
            Log.w(TAG, "HTTP GET failed for $endpoint: ${t.message}")
            HttpResponse(-1, t.message)
        } finally {
            conn?.disconnect()
        }
    }

    private fun postJson(
        endpoint: String,
        accessToken: String,
        idempotencyKey: String,
        bodyJson: String,
    ): HttpResponse {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(endpoint).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = 10_000
                readTimeout = 20_000
                doOutput = true
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Authorization", "Bearer $accessToken")
                setRequestProperty("Idempotency-Key", idempotencyKey)
            }
            OutputStreamWriter(conn.outputStream, StandardCharsets.UTF_8).use { writer ->
                writer.write(bodyJson)
                writer.flush()
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.let { s ->
                BufferedReader(InputStreamReader(s, StandardCharsets.UTF_8)).use { it.readText() }
            }
            HttpResponse(code, text)
        } catch (t: Throwable) {
            Log.w(TAG, "HTTP POST failed for $endpoint: ${t.message}")
            HttpResponse(-1, t.message)
        } finally {
            conn?.disconnect()
        }
    }

    private fun parseIsoUtcMs(raw: String?): Long? {
        if (raw.isNullOrBlank()) return null
        val normalized = raw.trim()
            .replace("Z", "+00:00")
            .replace(Regex("\\.(\\d{3})\\d+"), ".$1")
        val patterns = listOf(
            "yyyy-MM-dd'T'HH:mm:ss.SSSXXX",
            "yyyy-MM-dd'T'HH:mm:ssXXX",
            "yyyy-MM-dd'T'HH:mm:ss.SSS",
            "yyyy-MM-dd'T'HH:mm:ss",
        )
        for (p in patterns) {
            try {
                val fmt = SimpleDateFormat(p, Locale.US).apply {
                    timeZone = TimeZone.getTimeZone("UTC")
                }
                val dt = fmt.parse(normalized)
                if (dt != null) return dt.time
            } catch (_: Throwable) {
            }
        }
        return null
    }
}
