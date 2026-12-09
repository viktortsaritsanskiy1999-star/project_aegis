package com.hai.aegis.wear.ui

import com.hai.aegis.wear.sensor.PermissionStatus
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SensorDiagnosticsSnapshot
import com.hai.aegis.wear.service.WearTransportRuntimeStatus
import com.hai.aegis.wear.transport.WearWorkoutConfirmationRequest
import com.hai.aegis.wear.transport.WearWorkoutFinishRequest
import com.hai.aegis.wear.transport.WearWorkoutSeedStats
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WearUi01ScreensAndStatsTest {

    // -------------------------------------------------------------------------
    // TASK A — Last Hour Summary Calculator Tests
    // -------------------------------------------------------------------------

    @Test
    fun lastHour_emptyAndPartialData_returnsNullsCleanly() {
        val now = 1_750_000_000_000L

        val empty = LastHourStatsCalculator.calculateLastHourSummary(
            samples = emptyList(),
            expectedPatientHash = "p_hash_1",
            expectedCycleId = "cyc_1",
            nowUtcMs = now,
        )
        assertNull(empty.medianHrBpm)
        assertNull(empty.minHrBpm)
        assertNull(empty.maxHrBpm)
        assertNull(empty.latestSpo2Percent)
        assertEquals(0, empty.hrSampleCount)

        // Only SpO2 present (no HR yet)
        val spo2Only = LastHourStatsCalculator.calculateLastHourSummary(
            samples = listOf(
                WearUiMetricSample(WearUiMetricType.SPO2, now - 10_000L, 98, "p_hash_1", "cyc_1"),
            ),
            expectedPatientHash = "p_hash_1",
            expectedCycleId = "cyc_1",
            nowUtcMs = now,
        )
        assertNull(spo2Only.medianHrBpm)
        assertNull(spo2Only.minHrBpm)
        assertNull(spo2Only.maxHrBpm)
        assertEquals(98, spo2Only.latestSpo2Percent)

        // Only HR present (no SpO2 yet)
        val hrOnly = LastHourStatsCalculator.calculateLastHourSummary(
            samples = listOf(
                WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 5_000L, 72, "p_hash_1", "cyc_1"),
            ),
            expectedPatientHash = "p_hash_1",
            expectedCycleId = "cyc_1",
            nowUtcMs = now,
        )
        assertEquals(72, hrOnly.medianHrBpm)
        assertEquals(72, hrOnly.minHrBpm)
        assertEquals(72, hrOnly.maxHrBpm)
        assertNull(hrOnly.latestSpo2Percent)
    }

    @Test
    fun lastHour_rolling60MinWindow_oddAndEvenMedian_dedup_andLatestSpo2() {
        val now = 1_750_000_000_000L
        val oneHour = 60L * 60L * 1000L

        val samples = listOf(
            // Expired (> 60m old) — must be excluded!
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - oneHour - 1L, 195, "p1", "c1"),
            WearUiMetricSample(WearUiMetricType.SPO2, now - oneHour - 1_000L, 92, "p1", "c1"),
            // Exactly on boundary (60m ago) — included
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - oneHour, 58, "p1", "c1"),
            // Valid in-window samples (2-digit and 3-digit BPM) + duplicate
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 30_000L, 64, "p1", "c1"),
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 30_000L, 64, "p1", "c1"), // duplicate ignored
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 20_000L, 70, "p1", "c1"),
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 10_000L, 128, "p1", "c1"),
            // Out-of-order SpO2 samples — must pick latest timestamp (99%)
            WearUiMetricSample(WearUiMetricType.SPO2, now - 15_000L, 99, "p1", "c1"),
            WearUiMetricSample(WearUiMetricType.SPO2, now - 45_000L, 96, "p1", "c1"),
            // Invalid values — must be rejected
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 5_000L, 0, "p1", "c1"),
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 4_000L, 350, "p1", "c1"),
            WearUiMetricSample(WearUiMetricType.SPO2, now - 3_000L, 105, "p1", "c1"),
            // Future skewed (> +5s) — excluded
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now + 10_000L, 180, "p1", "c1"),
        )

        // Sorted valid HR: [58, 64, 70, 128] -> even median = round((64+70)/2) = 67
        val summaryEven = LastHourStatsCalculator.calculateLastHourSummary(
            samples = samples,
            expectedPatientHash = "p1",
            expectedCycleId = "c1",
            nowUtcMs = now,
        )
        assertEquals(67, summaryEven.medianHrBpm)
        assertEquals(58, summaryEven.minHrBpm)
        assertEquals(128, summaryEven.maxHrBpm)
        assertEquals(99, summaryEven.latestSpo2Percent)
        assertEquals(4, summaryEven.hrSampleCount)

        // Add one more sample (140 BPM) -> [58, 64, 70, 128, 140] -> odd median = 70
        val summaryOdd = LastHourStatsCalculator.calculateLastHourSummary(
            samples = samples + WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 2_000L, 140, "p1", "c1"),
            expectedPatientHash = "p1",
            expectedCycleId = "c1",
            nowUtcMs = now,
        )
        assertEquals(70, summaryOdd.medianHrBpm)
        assertEquals(58, summaryOdd.minHrBpm)
        assertEquals(140, summaryOdd.maxHrBpm)
        assertEquals(5, summaryOdd.hrSampleCount)
    }

    @Test
    fun lastHour_strictPatientAndCycleIsolation() {
        val now = 1_750_000_000_000L
        val samples = listOf(
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 10_000L, 65, "patient_A", "cycle_1"),
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 9_000L, 175, "patient_B", "cycle_1"),
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 8_000L, 160, "patient_A", "cycle_2"),
            WearUiMetricSample(WearUiMetricType.SPO2, now - 7_000L, 95, "patient_B", "cycle_1"),
            WearUiMetricSample(WearUiMetricType.SPO2, now - 6_000L, 94, "patient_A", "cycle_2"),
        )

        val summaryA1 = LastHourStatsCalculator.calculateLastHourSummary(
            samples = samples,
            expectedPatientHash = "patient_A",
            expectedCycleId = "cycle_1",
            nowUtcMs = now,
        )
        assertEquals(65, summaryA1.medianHrBpm)
        assertEquals(65, summaryA1.minHrBpm)
        assertEquals(65, summaryA1.maxHrBpm)
        assertNull(summaryA1.latestSpo2Percent)
        assertEquals(1, summaryA1.hrSampleCount)
    }

    // -------------------------------------------------------------------------
    // TASK B — Workout Monitoring Calculator & Protocol Tests
    // -------------------------------------------------------------------------

    @Test
    fun workout_timerFormatting_strictlyFromStartedAt() {
        val start = 1_750_000_000_000L
        assertEquals("00:00:00", WorkoutSessionStatsCalculator.formatElapsedHhMmSs(start, start))
        assertEquals("00:00:00", WorkoutSessionStatsCalculator.formatElapsedHhMmSs(start, start - 5_000L))
        assertEquals("00:05:42", WorkoutSessionStatsCalculator.formatElapsedHhMmSs(start, start + (5 * 60 + 42) * 1000L))
        assertEquals("01:23:59", WorkoutSessionStatsCalculator.formatElapsedHhMmSs(start, start + (3600 + 23 * 60 + 59) * 1000L))
    }

    @Test
    fun workout_liveBpmStalenessContract_15sBoundary() {
        val now = 1_750_000_100_000L
        val fresh = LiveHrUiSample(bpm = 148, measuredAtUtcMs = now - 15_000L, statusCode = 1)
        val stale = LiveHrUiSample(bpm = 148, measuredAtUtcMs = now - 15_001L, statusCode = 1)
        val invalidStatus = LiveHrUiSample(bpm = 148, measuredAtUtcMs = now - 2_000L, statusCode = -3)

        assertEquals(148, WorkoutSessionStatsCalculator.resolveLiveWorkoutBpm(fresh, isHeartRateTracking = true, nowUtcMs = now))
        assertNull(WorkoutSessionStatsCalculator.resolveLiveWorkoutBpm(stale, isHeartRateTracking = true, nowUtcMs = now))
        assertNull(WorkoutSessionStatsCalculator.resolveLiveWorkoutBpm(invalidStatus, isHeartRateTracking = true, nowUtcMs = now))
        assertNull(WorkoutSessionStatsCalculator.resolveLiveWorkoutBpm(fresh, isHeartRateTracking = false, nowUtcMs = now))
    }

    @Test
    fun workout_minAvgMax_isolatedToActiveSession_andLosslessSeedMerge() {
        val start = 1_750_000_000_000L
        val session = ActiveWearWorkoutSession(
            sessionId = "ws_active",
            patientHash = "p1",
            cycleId = "c1",
            startedAtUtcMs = start,
            isStartedAtAuthoritative = true,
            seedStats = WearWorkoutSeedStats(
                minBpm = 110,
                maxBpm = 150,
                sumBpm = 260L,
                count = 2,
                earliestMeasuredAtUtcMs = start + 1_000L,
                lastMeasuredAtUtcMs = start + 30_000L,
            ),
        )

        // Case 1: Watch has full local history from start -> computes purely from local samples without double counting seed
        val fullLocal = listOf(
            // Before workout start -> excluded
            WearUiMetricSample(WearUiMetricType.HEART_RATE, start - 5_000L, 62, "p1", "c1"),
            // Different workout session -> excluded
            WearUiMetricSample(WearUiMetricType.HEART_RATE, start + 5_000L, 199, "p1", "c1", sessionId = "ws_old"),
            // Current session readings
            WearUiMetricSample(WearUiMetricType.HEART_RATE, start + 1_000L, 110, "p1", "c1", sessionId = null),
            WearUiMetricSample(WearUiMetricType.HEART_RATE, start + 30_000L, 150, "p1", "c1", sessionId = "ws_active"),
            WearUiMetricSample(WearUiMetricType.HEART_RATE, start + 60_000L, 160, "p1", "c1", sessionId = "ws_active"),
        )
        val fullStats = WorkoutSessionStatsCalculator.calculateWorkoutStats(session, fullLocal, "p1", "c1")
        assertEquals(110, fullStats.minBpm)
        assertEquals(140, fullStats.avgBpm) // (110 + 150 + 160) / 3 = 140
        assertEquals(160, fullStats.maxBpm)
        assertEquals(3, fullStats.sampleCount)

        // Case 2: Watch restarted mid-workout & only has samples AFTER seed -> merges seed + newer local samples!
        val partialLocalAfterRestart = listOf(
            WearUiMetricSample(WearUiMetricType.HEART_RATE, start + 60_000L, 160, "p1", "c1", sessionId = "ws_active"),
        )
        val mergedStats = WorkoutSessionStatsCalculator.calculateWorkoutStats(session, partialLocalAfterRestart, "p1", "c1")
        assertEquals(110, mergedStats.minBpm)
        assertEquals(140, mergedStats.avgBpm)
        assertEquals(160, mergedStats.maxBpm)
        assertEquals(3, mergedStats.sampleCount)
    }

    @Test
    fun workoutFinishAndSeedStats_wireSerializationRoundtrip() {
        val req = WearWorkoutFinishRequest(
            sessionId = "ws_123",
            cycleId = "cyc_1",
            patientHash = "p_hash",
            idempotencyKey = "wf_ws_123",
            requestedAtUtcMs = 1_750_000_000_000L,
        )
        val reqJson = req.toJson()
        assertEquals("ws_123", reqJson.getString("session_id"))
        assertEquals("cyc_1", reqJson.getString("cycle_id"))
        assertEquals("wf_ws_123", reqJson.getString("idempotency_key"))

        val seed = WearWorkoutSeedStats(112, 164, 540L, 4, 1000L, 4000L)
        val parsed = WearWorkoutSeedStats.fromJson(seed.toJson())
        assertEquals(seed, parsed)
    }

    // -------------------------------------------------------------------------
    // TASK C — Status Flow & Priority Rules Tests
    // -------------------------------------------------------------------------

    @Test
    fun statusFlow_coldOpen_holdsMonitoringActive1100ms_thenTransitionsToLastHourOrWorkout() {
        val flow = WearStatusFlowController()
        flow.onAppOpened(directOpenWorkout = false)

        // Cold open -> MonitoringActive for 1.1s
        val r0 = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = false, elapsedRealtimeMs = 1_000L)
        assertEquals(WearScreenDestination.MONITORING_ACTIVE, r0.destination)
        assertEquals(1_100L, r0.pendingAutoAdvanceDelayMs)

        // Still inside 1.1s window
        val rMid = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = false, elapsedRealtimeMs = 1_800L)
        assertEquals(WearScreenDestination.MONITORING_ACTIVE, rMid.destination)
        assertEquals(300L, rMid.pendingAutoAdvanceDelayMs)

        // After 1.1s -> LastHour with 300ms scale transition
        val rDone = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = false, elapsedRealtimeMs = 2_100L)
        assertEquals(WearScreenDestination.LAST_HOUR, rDone.destination)
        assertEquals(WearTransitionStyle.MONITORING_TO_LAST_HOUR_300_SCALE, rDone.transitionStyle)
        assertNull(rDone.pendingAutoAdvanceDelayMs)

        // Cold open with active WorkoutSession -> MonitoringActive 1.1s -> WorkoutMonitoring
        val flowWorkout = WearStatusFlowController()
        flowWorkout.onAppOpened(directOpenWorkout = false)
        val w0 = flowWorkout.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 5_000L)
        assertEquals(WearScreenDestination.MONITORING_ACTIVE, w0.destination)
        val w1 = flowWorkout.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 6_100L)
        assertEquals(WearScreenDestination.WORKOUT_MONITORING, w1.destination)
        assertEquals(WearTransitionStyle.CROSSFADE_250, w1.transitionStyle)
    }

    @Test
    fun statusFlow_directNotificationOpen_skipsSplashToWorkoutMonitoring() {
        val flow = WearStatusFlowController()
        flow.onAppOpened(directOpenWorkout = true)

        val out = flow.resolve(
            baseState = WearCompanionUiState.MonitoringActive,
            hasActiveWorkoutSession = true,
            elapsedRealtimeMs = 10_000L,
        )
        assertEquals(WearScreenDestination.WORKOUT_MONITORING, out.destination)
        assertNull(out.pendingAutoAdvanceDelayMs)
    }

    @Test
    fun statusFlow_disconnectAndReconnect_holds1500ms_andPreservesActiveWorkout() {
        val flow = WearStatusFlowController()
        flow.onAppOpened(directOpenWorkout = true)
        assertEquals(
            WearScreenDestination.WORKOUT_MONITORING,
            flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 1_000L).destination,
        )

        // Connection drops -> immediate Disconnected (250ms), workout session stays true!
        val disc = flow.resolve(WearCompanionUiState.Disconnected, hasActiveWorkoutSession = true, elapsedRealtimeMs = 2_000L)
        assertEquals(WearScreenDestination.DISCONNECTED, disc.destination)
        assertEquals(WearTransitionStyle.CROSSFADE_250, disc.transitionStyle)

        // Reconnect -> MonitoringActive for 1.5s
        val rec0 = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 5_000L)
        assertEquals(WearScreenDestination.MONITORING_ACTIVE, rec0.destination)
        assertEquals(1_500L, rec0.pendingAutoAdvanceDelayMs)

        // Still inside 1.5s
        val recMid = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 6_200L)
        assertEquals(WearScreenDestination.MONITORING_ACTIVE, recMid.destination)
        assertEquals(300L, recMid.pendingAutoAdvanceDelayMs)

        // After 1.5s -> back to preserved WorkoutMonitoring!
        val recDone = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 6_500L)
        assertEquals(WearScreenDestination.WORKOUT_MONITORING, recDone.destination)
    }

    @Test
    fun statusFlow_finishConfirm_andConfirmedExitToLastHourWithHaptic() {
        val flow = WearStatusFlowController()
        flow.onAppOpened(directOpenWorkout = true)
        flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 1_000L)

        // Tap Finish -> compact confirmation overlay
        flow.openFinishConfirmation()
        val confirm = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 2_000L)
        assertEquals(WearScreenDestination.WORKOUT_FINISH_CONFIRM, confirm.destination)
        assertEquals(WearTransitionStyle.ALERT_200, confirm.transitionStyle)

        // Cancel -> back to WorkoutMonitoring
        flow.cancelFinishConfirmation()
        val back = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 3_000L)
        assertEquals(WearScreenDestination.WORKOUT_MONITORING, back.destination)

        // Confirmed workout completion -> LastHour with 250ms + haptic!
        val finished = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = false, elapsedRealtimeMs = 4_000L)
        assertEquals(WearScreenDestination.LAST_HOUR, finished.destination)
        assertEquals(WearTransitionStyle.WORKOUT_EXIT_250_HAPTIC, finished.transitionStyle)
    }

    @Test
    fun statusFlow_exercisingAlertRetainsTopPriority_andReturnsToCurrentState() {
        val flow = WearStatusFlowController()
        flow.onAppOpened(directOpenWorkout = false)
        flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = false, elapsedRealtimeMs = 1_000L)
        assertEquals(
            WearScreenDestination.LAST_HOUR,
            flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = false, elapsedRealtimeMs = 2_200L).destination,
        )

        val alertReq = WearWorkoutConfirmationRequest(
            requestId = "wc_ep1",
            episodeId = "ep1",
            triggerPulse = 132,
            baselinePulse = 68,
            measuredAtUtcMs = 1_750_000_000_000L,
            expiresAtUtcMs = 1_750_000_600_000L,
            emergencyChatId = null,
        )
        val alertState = WearCompanionUiState.WorkoutAlert(request = alertReq, isSubmitting = false)
        val shown = flow.resolve(alertState, hasActiveWorkoutSession = false, elapsedRealtimeMs = 3_000L)
        assertEquals(WearScreenDestination.WORKOUT_ALERT, shown.destination)
        assertEquals(WearTransitionStyle.ALERT_200, shown.transitionStyle)

        // After confirmed YES -> opens WorkoutMonitoring immediately without replaying MonitoringActive splash
        val afterYes = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 4_000L)
        assertEquals(WearScreenDestination.WORKOUT_MONITORING, afterYes.destination)

        // Verify WearCompanionUiStateResolver also surfaces live activeWorkoutConfirmation even without notification tap
        val sensorActive = SensorDiagnosticsSnapshot(
            connectionState = SdkConnectionState.CONNECTED,
            permissions = PermissionStatus("hr", true, "spo2", true, "bg", true),
            isHeartRateTracking = true,
        )
        val transportWithAlert = WearTransportRuntimeStatus(
            foregroundServiceRunning = true,
            phoneReachable = true,
            activeWorkoutConfirmation = alertReq,
        )
        val resolved = WearCompanionUiStateResolver.resolve(
            sensor = sensorActive,
            transport = transportWithAlert,
            openedWorkoutAlertRequest = null,
            nowUtcMs = 1_750_000_100_000L,
        )
        assertEquals(WearCompanionUiState.WorkoutAlert(alertReq, false), resolved)
    }

    @Test
    fun remediation_workoutStatsRefusesSeedWhenExpectedCycleNullOrMismatched() {
        val seed = WearWorkoutSeedStats(
            minBpm = 100,
            maxBpm = 148,
            sumBpm = 1240L,
            count = 10,
            earliestMeasuredAtUtcMs = 1_750_000_000_000L,
            lastMeasuredAtUtcMs = 1_750_000_600_000L,
        )
        val sessionWithCycle = ActiveWearWorkoutSession(
            sessionId = "ws_cycle_check",
            patientHash = "p1",
            cycleId = "cyc_1",
            startedAtUtcMs = 1_750_000_000_000L,
            seedStats = seed,
        )
        // Must NOT leak seedStats when expectedCycleId is null or belongs to another cycle
        val withNullCycle = WorkoutSessionStatsCalculator.calculateWorkoutStats(
            session = sessionWithCycle,
            samples = emptyList(),
            expectedPatientHash = "p1",
            expectedCycleId = null,
        )
        assertNull(withNullCycle.minBpm)
        assertEquals(0, withNullCycle.sampleCount)

        val withWrongCycle = WorkoutSessionStatsCalculator.calculateWorkoutStats(
            session = sessionWithCycle,
            samples = emptyList(),
            expectedPatientHash = "p1",
            expectedCycleId = "cyc_2",
        )
        assertNull(withWrongCycle.minBpm)

        // Matching cycle returns seedStats cleanly
        val withMatchingCycle = WorkoutSessionStatsCalculator.calculateWorkoutStats(
            session = sessionWithCycle,
            samples = emptyList(),
            expectedPatientHash = "p1",
            expectedCycleId = "cyc_1",
        )
        assertEquals(100, withMatchingCycle.minBpm)
        assertEquals(124, withMatchingCycle.avgBpm)
        assertEquals(148, withMatchingCycle.maxBpm)
    }

    @Test
    fun remediation_coldLaunchNoFalseDisconnected_andDirectAlertSkipsSplash() {
        val sensorActive = SensorDiagnosticsSnapshot(
            connectionState = SdkConnectionState.CONNECTED,
            permissions = PermissionStatus("hr", true, "spo2", true, "bg", true),
            isHeartRateTracking = true,
        )
        // Cold launch before reachability probe returns: phoneReachabilityKnown == false
        val coldUnknownReachability = WearTransportRuntimeStatus(
            foregroundServiceRunning = true,
            phoneReachable = false,
            phoneReachabilityKnown = false,
        )
        assertEquals(
            WearCompanionUiState.MonitoringActive,
            WearCompanionUiStateResolver.resolve(sensorActive, coldUnknownReachability, null, 1_750_000_000_000L),
        )

        // Confirmed unreachable: phoneReachabilityKnown == true, phoneReachable == false -> Disconnected
        val confirmedDisconnected = coldUnknownReachability.copy(phoneReachabilityKnown = true)
        assertEquals(
            WearCompanionUiState.Disconnected,
            WearCompanionUiStateResolver.resolve(sensorActive, confirmedDisconnected, null, 1_750_000_000_000L),
        )

        // Cold open -> exact 1100ms hold; reconnect after confirmed Disconnected -> exact 1500ms hold
        val flow = WearStatusFlowController()
        flow.onAppOpened(directOpenWorkout = false, directOpenAlert = false)
        val coldHold = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = false, elapsedRealtimeMs = 1_000L)
        assertEquals(WearScreenDestination.MONITORING_ACTIVE, coldHold.destination)
        assertEquals(1_100L, coldHold.pendingAutoAdvanceDelayMs)

        flow.resolve(WearCompanionUiState.Disconnected, hasActiveWorkoutSession = false, elapsedRealtimeMs = 3_000L)
        val reconnectHold = flow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = false, elapsedRealtimeMs = 4_000L)
        assertEquals(WearScreenDestination.MONITORING_ACTIVE, reconnectHold.destination)
        assertEquals(1_500L, reconnectHold.pendingAutoAdvanceDelayMs)

        // Direct open from Exercising? notification skips redundant cold splash after answering
        val alertFlow = WearStatusFlowController()
        alertFlow.onAppOpened(directOpenAlert = true)
        val alertReq = WearWorkoutConfirmationRequest("wc_9", "ep_9", 130, 70, 1_750_000_000_000L, 1_750_000_600_000L, null)
        assertEquals(
            WearScreenDestination.WORKOUT_ALERT,
            alertFlow.resolve(WearCompanionUiState.WorkoutAlert(alertReq, false), hasActiveWorkoutSession = true, elapsedRealtimeMs = 5_000L).destination,
        )
        assertEquals(
            WearScreenDestination.WORKOUT_MONITORING,
            alertFlow.resolve(WearCompanionUiState.MonitoringActive, hasActiveWorkoutSession = true, elapsedRealtimeMs = 5_500L).destination,
        )
    }

    @Test
    fun remediation_spo2Addendum_enforcesStrict60MinOriginalMeasurementWindow() {
        val now = 1_750_050_000_000L
        val fifteenMinAgo = now - 15L * 60L * 1000L
        val sixtyOneMinAgo = now - 61L * 60L * 1000L

        val freshSyncedSpo2 = WearUiMetricSample(
            metricType = WearUiMetricType.SPO2,
            measuredAtUtcMs = fifteenMinAgo,
            value = 98,
            patientHash = "p1",
            cycleId = "c1",
        )
        val staleSyncedSpo2 = WearUiMetricSample(
            metricType = WearUiMetricType.SPO2,
            measuredAtUtcMs = sixtyOneMinAgo,
            value = 96,
            patientHash = "p1",
            cycleId = "c1",
        )
        val hrInLastHour = listOf(
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 10 * 60_000L, 68, "p1", "c1"),
            WearUiMetricSample(WearUiMetricType.HEART_RATE, now - 5 * 60_000L, 74, "p1", "c1"),
        )

        // Fresh reading within 60m -> displayed with exact original measurement timestamp
        val freshSummary = LastHourStatsCalculator.calculateLastHourSummary(
            samples = hrInLastHour,
            expectedPatientHash = "p1",
            expectedCycleId = "c1",
            nowUtcMs = now,
            persistedLatestSpo2 = freshSyncedSpo2,
        )
        assertEquals(98, freshSummary.latestSpo2Percent)
        assertEquals(fifteenMinAgo, freshSummary.latestSpo2MeasuredAtUtcMs)

        // Stale reading (> 60m old, even if synced just now) -> strictly excluded (`null` -> `--`)
        val staleSummary = LastHourStatsCalculator.calculateLastHourSummary(
            samples = hrInLastHour,
            expectedPatientHash = "p1",
            expectedCycleId = "c1",
            nowUtcMs = now,
            persistedLatestSpo2 = staleSyncedSpo2,
        )
        assertNull(staleSummary.latestSpo2Percent)
        assertNull(staleSummary.latestSpo2MeasuredAtUtcMs)

        // Patient/cycle isolation still strictly enforced for persisted SpO2
        val wrongCycleSummary = LastHourStatsCalculator.calculateLastHourSummary(
            samples = emptyList(),
            expectedPatientHash = "p1",
            expectedCycleId = "c2",
            nowUtcMs = now,
            persistedLatestSpo2 = freshSyncedSpo2,
        )
        assertNull(wrongCycleSummary.latestSpo2Percent)
    }
}
