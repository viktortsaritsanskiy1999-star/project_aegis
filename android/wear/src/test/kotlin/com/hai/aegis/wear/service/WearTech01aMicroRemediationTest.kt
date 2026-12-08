package com.hai.aegis.wear.service

import com.hai.aegis.wear.sensor.PermissionStatus
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SensorDiagnosticsSnapshot
import com.hai.aegis.wear.transport.CommandValidationStatus
import com.hai.aegis.wear.transport.WearCommand
import com.hai.aegis.wear.transport.WearCommandGuard
import com.hai.aegis.wear.transport.WearCommandType
import com.hai.aegis.wear.ui.WearCompanionUiState
import com.hai.aegis.wear.ui.WearCompanionUiStateResolver
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * TECH-01A Final Micro-Remediation regression suite for R-B5a / R-B5b / R-B5c.
 *
 * Exercises actual production coordinators, command guards, start-command policies, boot recovery
 * policies, UI state resolver, and real Mutex ordering across Activity -> Runtime -> Service paths.
 */
class WearTech01aMicroRemediationTest {

    /**
     * Faithfully models the exact production wiring across WearSensorRuntime, WearSensorForegroundService,
     * and MainActivity using the REAL production classes (`WearFgsReadinessCoordinator`,
     * `WearFgsStartCommandPolicy`, `WearBootRecoveryPolicy`, `WearCommandGuard`, `WearCompanionUiStateResolver`).
     */
    private class ProductionPathHarness {
        val fgsReadiness = WearFgsReadinessCoordinator()
        val commandMutex = Mutex()
        var hrDesiredActive: Boolean = false
        var boundPatientHash: String? = "hash_pat_1"
        var boundCycleId: String? = "cyc_1"
        var boundAtUtcMs: Long = 1_000L
        var fgsRecoveryNeeded: Boolean = false
        var foregroundServiceRunning: Boolean = false
        var hrTrackingActive: Boolean = false
        var hrStartCount: Int = 0
        var alarmScheduleCount: Int = 0
        var lastAppliedModeSeq: Long = 0L
        val processedCommandIds = mutableSetOf<String>()
        val pendingIntents = mutableListOf<Triple<Long, String?, Boolean>>() // (gen, expectedCycleId, autoStartHr)
        val stoppedStartIds = mutableListOf<Int>()

        fun evaluateForegroundResume(): Pair<Long, kotlinx.coroutines.CompletableDeferred<WearFgsStartResult>>? {
            val decision = WearBootRecoveryPolicy.evaluateForegroundActivityResume(
                hrDesiredActive = hrDesiredActive,
                boundPatientHash = boundPatientHash,
                foregroundServiceRunning = fgsReadiness.isServiceRunning() && foregroundServiceRunning,
                isHeartRateTracking = hrTrackingActive,
                isSpO2Measuring = false,
                allBackgroundPermissionsGranted = true,
                fgsRecoveryNeeded = fgsRecoveryNeeded,
            )
            if (decision != WearForegroundResumeAction.RESUME_PENDING_MONITORING) return null
            val attempt = fgsReadiness.beginLaunchAttempt()
            pendingIntents.add(Triple(attempt.first, boundCycleId, true))
            // R-B5a invariant: neither fgsRecoveryNeeded nor hrTrackingActive changes before onStartCommand!
            return attempt
        }

        fun simulateServiceOnStartCommandSuccess(
            startId: Int,
            launchGen: Long,
            expectedCycleId: String?,
            autoStartHr: Boolean = true,
        ): WearFgsStartCommandDecision {
            val decision = WearFgsStartCommandPolicy.evaluate(
                hrDesiredActive = hrDesiredActive,
                boundPatientHash = boundPatientHash,
                intentLaunchGeneration = launchGen,
                currentGeneration = fgsReadiness.currentGeneration(),
                intentExpectedCycleId = expectedCycleId,
                currentBoundCycleId = boundCycleId,
            )
            if (decision != WearFgsStartCommandDecision.START_AUTHORIZED) {
                if (decision == WearFgsStartCommandDecision.ABORT_UNBOUND) {
                    hrDesiredActive = false
                }
                if (!fgsReadiness.isServiceRunning() ||
                    decision == WearFgsStartCommandDecision.ABORT_UNBOUND ||
                    decision == WearFgsStartCommandDecision.ABORT_NOT_DESIRED_OR_STANDBY
                ) {
                    if (fgsReadiness.onServiceStoppedOrDestroyed(launchGen.takeIf { it > 0L })) {
                        foregroundServiceRunning = false
                    }
                }
                stoppedStartIds.add(startId)
                return decision
            }
            val accepted = fgsReadiness.onServiceEnteredForeground(launchGen.takeIf { it > 0L })
            if (!accepted) {
                stoppedStartIds.add(startId)
                return WearFgsStartCommandDecision.ABORT_STALE_GENERATION
            }
            foregroundServiceRunning = true
            fgsRecoveryNeeded = false
            if (autoStartHr && !hrTrackingActive) {
                hrTrackingActive = true
                hrStartCount++
            }
            alarmScheduleCount++
            return decision
        }

        fun simulateServiceOnStartCommandAsyncFailure(
            startId: Int,
            launchGen: Long,
            reason: String = "ForegroundServiceStartNotAllowedException",
        ): Boolean {
            val applied = fgsReadiness.onServiceStartFailed(reason, expectedGeneration = launchGen.takeIf { it > 0L })
            if (applied) {
                foregroundServiceRunning = false
                hrTrackingActive = false
                if (hrDesiredActive && !boundPatientHash.isNullOrBlank()) {
                    fgsRecoveryNeeded = true
                }
            }
            stoppedStartIds.add(startId)
            return applied
        }

        suspend fun dispatchCommand(cmd: WearCommand, nowMs: Long): String {
            // Exact R-B5b (#3) production flow: ZERO pre-mutex state mutation!
            // Validation happens strictly inside commandMutex; awaitReadiness runs OUTSIDE commandMutex.
            var deferredAttempt: Pair<Long, kotlinx.coroutines.CompletableDeferred<WearFgsStartResult>>? = null
            val immediateResult = commandMutex.withLock {
                val validation = WearCommandGuard.evaluate(
                    command = cmd,
                    nowUtcMs = nowMs,
                    boundPatientHash = boundPatientHash,
                    lastAppliedSeq = if (cmd.commandType in setOf(WearCommandType.SET_MONITORING_MODE, WearCommandType.STOP_HR_MONITORING)) {
                        lastAppliedModeSeq
                    } else {
                        0L
                    },
                    processedCommandIds = processedCommandIds,
                    boundAtUtcMs = boundAtUtcMs,
                )
                if (validation != CommandValidationStatus.ACCEPT) {
                    return@withLock "rejected_${validation.name.lowercase()}"
                }
                processedCommandIds.add(cmd.commandId)
                if (cmd.commandType in setOf(WearCommandType.SET_MONITORING_MODE, WearCommandType.STOP_HR_MONITORING)) {
                    lastAppliedModeSeq = cmd.commandSeq
                }
                when (cmd.commandType) {
                    WearCommandType.SET_MONITORING_MODE -> {
                        hrDesiredActive = true
                        val attempt = fgsReadiness.beginLaunchAttempt()
                        pendingIntents.add(Triple(attempt.first, boundCycleId, true))
                        deferredAttempt = attempt
                        null
                    }
                    WearCommandType.STOP_HR_MONITORING -> {
                        fgsReadiness.onExplicitStopOrReset()
                        hrDesiredActive = false
                        fgsRecoveryNeeded = false
                        hrTrackingActive = false
                        foregroundServiceRunning = false
                        "applied"
                    }
                    WearCommandType.RESET_PATIENT_BINDING -> {
                        fgsReadiness.onExplicitStopOrReset()
                        hrDesiredActive = false
                        fgsRecoveryNeeded = false
                        hrTrackingActive = false
                        foregroundServiceRunning = false
                        boundPatientHash = cmd.patientHash.takeIf { it.isNotBlank() }
                        boundCycleId = null
                        boundAtUtcMs = nowMs
                        "applied"
                    }
                    else -> "applied"
                }
            }
            if (immediateResult != null) return immediateResult
            val attempt = deferredAttempt!!
            val readiness = fgsReadiness.awaitReadiness(attempt, timeoutMs = 400L)
            return commandMutex.withLock {
                val stillDesired = hrDesiredActive && !boundPatientHash.isNullOrBlank()
                when {
                    readiness == WearFgsStartResult.CancelledByStopOrReset || !stillDesired -> "fgs_start_blocked_cancelled"
                    (readiness == WearFgsStartResult.Ready && foregroundServiceRunning && fgsReadiness.currentGeneration() == attempt.first) ||
                        (readiness == WearFgsStartResult.SupersededByNewLaunch && foregroundServiceRunning) -> {
                        if (!hrTrackingActive) {
                            hrTrackingActive = true
                            hrStartCount++
                        }
                        "applied"
                    }
                    readiness == WearFgsStartResult.SupersededByNewLaunch -> {
                        if (!fgsReadiness.hasPendingLaunch()) {
                            fgsRecoveryNeeded = true
                        }
                        "fgs_start_blocked_superseded"
                    }
                    readiness is WearFgsStartResult.Failed -> {
                        fgsRecoveryNeeded = true
                        "fgs_start_blocked_${readiness.reason}"
                    }
                    readiness == WearFgsStartResult.ServiceStopped -> {
                        fgsRecoveryNeeded = true
                        "fgs_start_blocked_service_stopped"
                    }
                    else -> {
                        fgsRecoveryNeeded = true
                        "fgs_start_blocked_timeout"
                    }
                }
            }
        }

        fun resolveUiState(): WearCompanionUiState = WearCompanionUiStateResolver.resolve(
            sensor = SensorDiagnosticsSnapshot(
                permissions = PermissionStatus(
                    heartRatePermission = "android.permission.health.READ_HEART_RATE",
                    heartRateGranted = true,
                    spo2Permission = "android.permission.health.READ_OXYGEN_SATURATION",
                    spo2Granted = true,
                    backgroundSensorPermission = "android.permission.health.READ_HEALTH_DATA_IN_BACKGROUND",
                    backgroundSensorGranted = true,
                ),
                connectionState = SdkConnectionState.CONNECTED,
                isHeartRateTracking = hrTrackingActive,
                isSpO2Measuring = false,
            ),
            transport = WearTransportRuntimeStatus(
                boundPatientHash = boundPatientHash,
                phoneReachable = true,
                foregroundServiceRunning = foregroundServiceRunning,
                hrDesiredActive = hrDesiredActive,
                fgsRecoveryNeeded = fgsRecoveryNeeded,
            ),
            openedWorkoutAlertRequest = null,
            nowUtcMs = 1_780_000_000_000L,
        )
    }

    // 1. Resume -> FGS pending -> tracker MUST NOT start & fgsRecoveryNeeded MUST remain true
    @Test
    fun rb5_1_resumePendingFgsDoesNotStartTrackerOrClearRecoveryFlag() {
        val h = ProductionPathHarness().apply {
            hrDesiredActive = true
            fgsRecoveryNeeded = true
            foregroundServiceRunning = false
            hrTrackingActive = false
        }

        val attempt = h.evaluateForegroundResume()
        assertTrue("Authorized recovery should initiate FGS launch", attempt != null)
        assertFalse("HR tracker MUST NOT start while FGS is still pending", h.hrTrackingActive)
        assertEquals(0, h.hrStartCount)
        assertTrue("fgsRecoveryNeeded MUST NOT be cleared before startForeground(HEALTH)", h.fgsRecoveryNeeded)
        val ui = h.resolveUiState()
        assertTrue(ui is WearCompanionUiState.SensorsPaused && ui.pendingFgsRecovery)
    }

    // 2. Resume -> FGS confirmed -> exactly ONE clean HR start & fgsRecoveryNeeded cleared
    @Test
    fun rb5_2_resumeConfirmedFgsStartsExactlyOnceAndClearsRecoveryFlag() = runBlocking {
        val h = ProductionPathHarness().apply {
            hrDesiredActive = true
            fgsRecoveryNeeded = true
        }
        val attempt = h.evaluateForegroundResume()!!
        val (gen, cycleId, autoStartHr) = h.pendingIntents.last()

        val decision = h.simulateServiceOnStartCommandSuccess(startId = 1, launchGen = gen, expectedCycleId = cycleId, autoStartHr = autoStartHr)
        assertEquals(WearFgsStartCommandDecision.START_AUTHORIZED, decision)
        val readiness = h.fgsReadiness.awaitReadiness(attempt, timeoutMs = 500L)
        assertEquals(WearFgsStartResult.Ready, readiness)
        assertTrue(h.foregroundServiceRunning)
        assertTrue(h.hrTrackingActive)
        assertEquals("HR tracker must start exactly once (no duplicate mechanism)", 1, h.hrStartCount)
        assertFalse(h.fgsRecoveryNeeded)
        assertTrue(h.resolveUiState() is WearCompanionUiState.MonitoringActive)
    }

    // 3. Resume -> asynchronous FGS failure -> stays Monitoring Paused, 0 HR tracking
    @Test
    fun rb5_3_resumeAsyncFgsFailureKeepsMonitoringPausedAndStopsTrackers() = runBlocking {
        val h = ProductionPathHarness().apply {
            hrDesiredActive = true
            fgsRecoveryNeeded = true
        }
        val attempt = h.evaluateForegroundResume()!!
        val (gen, _, _) = h.pendingIntents.last()

        val applied = h.simulateServiceOnStartCommandAsyncFailure(startId = 1, launchGen = gen)
        assertTrue(applied)
        val readiness = h.fgsReadiness.awaitReadiness(attempt, timeoutMs = 500L)
        assertTrue(readiness is WearFgsStartResult.Failed)
        assertFalse(h.hrTrackingActive)
        assertEquals(0, h.hrStartCount)
        assertTrue(h.fgsRecoveryNeeded)
        val ui = h.resolveUiState()
        assertTrue("Must remain Monitoring Paused on async FGS failure", ui is WearCompanionUiState.SensorsPaused && ui.pendingFgsRecovery)
    }

    // 4. START -> valid STOP during readiness wait cancels immediately & ignores late START;
    //    invalid/stale STOP MUST NOT cancel valid START!
    @Test
    fun rb5_4_startThenValidStopDuringReadinessWaitCancelsAndIgnoresLateStart_whileStaleStopIsIgnored() = runBlocking {
        val h = ProductionPathHarness()
        val nowMs = 10_000L

        // Part A: Start monitoring, then send STALE cross-patient STOP -> MUST NOT cancel START!
        val startCmd1 = WearCommand(
            commandId = "cmd_start_1",
            commandType = WearCommandType.SET_MONITORING_MODE,
            patientHash = "hash_pat_1",
            commandSeq = 1L,
            issuedAtUtcMs = nowMs,
            expiresAtUtcMs = nowMs + 60_000L,
        )
        val startJob1 = async { h.dispatchCommand(startCmd1, nowMs) }
        delay(30L)
        assertEquals(1, h.pendingIntents.size)

        val rogueCrossPatientStop = WearCommand(
            commandId = "cmd_rogue_stop",
            commandType = WearCommandType.STOP_HR_MONITORING,
            patientHash = "hash_OTHER_PATIENT",
            commandSeq = 2L,
            issuedAtUtcMs = nowMs,
            expiresAtUtcMs = nowMs + 60_000L,
        )
        val rogueStopJob = async { h.dispatchCommand(rogueCrossPatientStop, nowMs) }
        delay(30L)
        // Start #1 MUST still be waiting (not cancelled by cross-patient STOP), so confirming FGS succeeds!
        val (gen1, cyc1, auto1) = h.pendingIntents.last()
        assertEquals(WearFgsStartCommandDecision.START_AUTHORIZED, h.simulateServiceOnStartCommandSuccess(1, gen1, cyc1, auto1))
        assertEquals("applied", startJob1.await())
        assertEquals("rejected_reject_patient_mismatch", rogueStopJob.await())
        assertTrue(h.hrTrackingActive)

        // Reset to stopped state for Part B
        assertEquals(
            "applied",
            h.dispatchCommand(
                WearCommand(
                    commandId = "cmd_stop_prep",
                    commandType = WearCommandType.STOP_HR_MONITORING,
                    patientHash = "hash_pat_1",
                    commandSeq = 2L,
                    issuedAtUtcMs = nowMs,
                    expiresAtUtcMs = nowMs + 60_000L,
                ),
                nowMs,
            ),
        )
        h.fgsReadiness.onServiceStoppedOrDestroyed()

        // Part B: Start #2 enters readiness wait -> VALID STOP arrives -> cancels wait immediately!
        val startCmd2 = WearCommand(
            commandId = "cmd_start_2",
            commandType = WearCommandType.SET_MONITORING_MODE,
            patientHash = "hash_pat_1",
            commandSeq = 3L,
            issuedAtUtcMs = nowMs,
            expiresAtUtcMs = nowMs + 60_000L,
        )
        val startJob2 = async { h.dispatchCommand(startCmd2, nowMs) }
        delay(30L)
        val (gen2, cyc2, auto2) = h.pendingIntents.last()

        val validStop = WearCommand(
            commandId = "cmd_stop_valid",
            commandType = WearCommandType.STOP_HR_MONITORING,
            patientHash = "hash_pat_1",
            commandSeq = 4L,
            issuedAtUtcMs = nowMs,
            expiresAtUtcMs = nowMs + 60_000L,
        )
        val stopStatus = h.dispatchCommand(validStop, nowMs)
        assertEquals("applied", stopStatus)
        assertEquals("fgs_start_blocked_cancelled", startJob2.await())
        assertFalse(h.hrDesiredActive)
        assertFalse(h.fgsRecoveryNeeded)

        // Now the delayed ACTION_START_MONITORING Intent (gen2, autoStartHr=true) arrives late!
        val lateDecision = h.simulateServiceOnStartCommandSuccess(startId = 2, launchGen = gen2, expectedCycleId = cyc2, autoStartHr = auto2)
        assertEquals(WearFgsStartCommandDecision.ABORT_NOT_DESIRED_OR_STANDBY, lateDecision)
        assertFalse("Late START MUST NOT resurrect hrDesiredActive", h.hrDesiredActive)
        assertFalse("Late START MUST NOT start HR tracker", h.hrTrackingActive)
        assertFalse(h.foregroundServiceRunning)
    }

    // 5. START -> RESET -> patient/cycle switch -> late START ignored (cannot resurrect old cycle or patient)
    @Test
    fun rb5_5_startThenResetAndCycleSwitchIgnoresLateStartAndDoesNotResurrectMonitoring() = runBlocking {
        val h = ProductionPathHarness().apply {
            boundPatientHash = "hash_pat_A"
            boundCycleId = "cyc_old_1"
        }
        val nowMs = 20_000L

        val startCmd = WearCommand(
            commandId = "cmd_start_old",
            commandType = WearCommandType.SET_MONITORING_MODE,
            patientHash = "hash_pat_A",
            commandSeq = 1L,
            issuedAtUtcMs = nowMs,
            expiresAtUtcMs = nowMs + 60_000L,
        )
        val startJob = async { h.dispatchCommand(startCmd, nowMs) }
        delay(30L)
        val (oldGen, oldCycle, oldAuto) = h.pendingIntents.last()

        val resetCmd = WearCommand(
            commandId = "cmd_reset_patB",
            commandType = WearCommandType.RESET_PATIENT_BINDING,
            patientHash = "hash_pat_B",
            commandSeq = 2L,
            issuedAtUtcMs = nowMs + 10L,
            expiresAtUtcMs = nowMs + 60_000L,
        )
        assertEquals("applied", h.dispatchCommand(resetCmd, nowMs + 10L))
        assertEquals("fgs_start_blocked_cancelled", startJob.await())
        assertEquals("hash_pat_B", h.boundPatientHash)
        assertFalse(h.hrDesiredActive)

        // Late START from Patient A / cyc_old_1 arrives after RESET to Patient B -> MUST ABORT!
        val lateAfterReset = h.simulateServiceOnStartCommandSuccess(startId = 10, launchGen = oldGen, expectedCycleId = oldCycle, autoStartHr = oldAuto)
        assertEquals(WearFgsStartCommandDecision.ABORT_NOT_DESIRED_OR_STANDBY, lateAfterReset)
        assertFalse(h.hrDesiredActive)
        assertFalse(h.hrTrackingActive)

        // Even if Patient B later authorizes monitoring under cyc_new_2, oldIntent (oldGen + cyc_old_1) MUST still ABORT!
        h.hrDesiredActive = true
        h.boundCycleId = "cyc_new_2"
        val staleCycleDecision = WearFgsStartCommandPolicy.evaluate(
            hrDesiredActive = h.hrDesiredActive,
            boundPatientHash = h.boundPatientHash,
            intentLaunchGeneration = h.fgsReadiness.currentGeneration(),
            currentGeneration = h.fgsReadiness.currentGeneration(),
            intentExpectedCycleId = "cyc_old_1",
            currentBoundCycleId = "cyc_new_2",
        )
        assertEquals(WearFgsStartCommandDecision.ABORT_CYCLE_MISMATCH, staleCycleDecision)
    }

    // 6. Start generation A -> timeout -> generation B active -> late failure A MUST NOT disrupt B
    @Test
    fun rb5_6_generationATimeoutThenGenerationBActive_lateFailureADoesNotClobberB() = runBlocking {
        val h = ProductionPathHarness().apply {
            hrDesiredActive = true
            fgsRecoveryNeeded = true
        }

        // Launch generation A -> times out
        val attemptA = h.evaluateForegroundResume()!!
        val resA = h.fgsReadiness.awaitReadiness(attemptA, timeoutMs = 100L)
        assertEquals(WearFgsStartResult.TimedOut, resA)

        // Launch generation B -> succeeds and enters foreground
        val attemptB = h.evaluateForegroundResume()!!
        val (genB, cycB, autoB) = h.pendingIntents.last()
        assertEquals(WearFgsStartCommandDecision.START_AUTHORIZED, h.simulateServiceOnStartCommandSuccess(startId = 2, launchGen = genB, expectedCycleId = cycB, autoStartHr = autoB))
        assertEquals(WearFgsStartResult.Ready, h.fgsReadiness.awaitReadiness(attemptB, timeoutMs = 500L))
        assertTrue(h.fgsReadiness.isServiceRunning())
        assertTrue(h.hrTrackingActive)
        assertFalse(h.fgsRecoveryNeeded)

        // Late async failure from generation A (startId = 1) arrives AFTER generation B is active!
        val applied = h.simulateServiceOnStartCommandAsyncFailure(startId = 1, launchGen = attemptA.first)
        assertFalse("Late failure from generation A MUST be ignored by generation fencing", applied)
        assertTrue("Generation B MUST remain running", h.fgsReadiness.isServiceRunning())
        assertTrue("Generation B HR tracking MUST remain active", h.hrTrackingActive)
        assertFalse("Generation B MUST NOT revert to fgsRecoveryNeeded", h.fgsRecoveryNeeded)
        assertEquals("startId-aware termination must pass stale startId=1 only", listOf(1), h.stoppedStartIds)
    }

    // 7. Valid new START after STOP successfully restores monitoring
    @Test
    fun rb5_7_validNewStartAfterStopSuccessfullyRestoresMonitoring() = runBlocking {
        val h = ProductionPathHarness()
        val nowMs = 30_000L

        assertEquals(
            "applied",
            h.dispatchCommand(
                WearCommand(
                    commandId = "cmd_stop_initial",
                    commandType = WearCommandType.STOP_HR_MONITORING,
                    patientHash = "hash_pat_1",
                    commandSeq = 1L,
                    issuedAtUtcMs = nowMs,
                    expiresAtUtcMs = nowMs + 60_000L,
                ),
                nowMs,
            ),
        )
        assertFalse(h.hrDesiredActive)

        val startCmd = WearCommand(
            commandId = "cmd_start_after_stop",
            commandType = WearCommandType.SET_MONITORING_MODE,
            patientHash = "hash_pat_1",
            commandSeq = 2L,
            issuedAtUtcMs = nowMs + 100L,
            expiresAtUtcMs = nowMs + 60_000L,
        )
        val startJob = async { h.dispatchCommand(startCmd, nowMs + 100L) }
        delay(30L)
        val (gen, cyc, auto) = h.pendingIntents.last()
        assertEquals(WearFgsStartCommandDecision.START_AUTHORIZED, h.simulateServiceOnStartCommandSuccess(startId = 5, launchGen = gen, expectedCycleId = cyc, autoStartHr = auto))
        assertEquals("applied", startJob.await())
        assertTrue(h.hrDesiredActive)
        assertTrue(h.foregroundServiceRunning)
        assertTrue(h.hrTrackingActive)
        assertEquals(1, h.hrStartCount)
    }

    // 8. HR-03A Standby is strictly preserved across both Service Intent and Foreground Resume
    @Test
    fun rb5_8_standbyPreservedAcrossServiceStartIntentAndForegroundResume() {
        val h = ProductionPathHarness().apply {
            hrDesiredActive = false
            boundPatientHash = "hash_pat_1"
            fgsRecoveryNeeded = false
        }

        // Foreground resume MUST be strict NO-OP in Standby
        assertEquals(null, h.evaluateForegroundResume())
        assertEquals(0, h.pendingIntents.size)

        // Direct Service start intent with EXTRA_AUTO_START_HR=true MUST ABORT in Standby (FGS never authorizes!)
        val decision = h.simulateServiceOnStartCommandSuccess(startId = 1, launchGen = 0L, expectedCycleId = null, autoStartHr = true)
        assertEquals(WearFgsStartCommandDecision.ABORT_NOT_DESIRED_OR_STANDBY, decision)
        assertFalse(h.hrDesiredActive)
        assertFalse(h.hrTrackingActive)
        assertFalse(h.foregroundServiceRunning)
        val ui = h.resolveUiState()
        assertTrue("Standby UI must remain SensorsPaused(pendingFgsRecovery=false)", ui is WearCompanionUiState.SensorsPaused && !ui.pendingFgsRecovery)
    }

    // 9. Existing boot recovery of active authorized monitoring is preserved
    @Test
    fun rb5_9_existingBootRecoveryOfActiveAuthorizedMonitoringPreserved() {
        val h = ProductionPathHarness().apply {
            hrDesiredActive = true
            boundPatientHash = "hash_pat_boot"
            boundCycleId = "cyc_boot_1"
        }

        val bootAction = WearBootRecoveryPolicy.evaluateBootRecovery(
            hrDesiredActive = h.hrDesiredActive,
            boundPatientHash = h.boundPatientHash,
            allBackgroundPermissionsGranted = true,
        )
        assertEquals(WearBootRecoveryAction.RESTORE_ACTIVE_MONITORING, bootAction)

        val attempt = h.fgsReadiness.beginLaunchAttempt()
        val decision = h.simulateServiceOnStartCommandSuccess(
            startId = 1,
            launchGen = attempt.first,
            expectedCycleId = h.boundCycleId,
            autoStartHr = true,
        )
        assertEquals(WearFgsStartCommandDecision.START_AUTHORIZED, decision)
        assertTrue(h.foregroundServiceRunning)
        assertTrue(h.hrTrackingActive)
        assertEquals(1, h.alarmScheduleCount)
    }

    // 10. R-B5b (#3): Rejected STOP (expired/stale) NEVER mutates fgsReadiness; valid STOP cancels immediately;
    //     and concurrent MainActivity beginLaunchAttempt() yields SupersededByNewLaunch (NOT CancelledByStopOrReset)!
    @Test
    fun rb5b3_rejectedStopNeverCancelsStartAndSupersedeDistinctFromStop() = runBlocking {
        val coord = WearFgsReadinessCoordinator()
        val attempt1 = coord.beginLaunchAttempt()
        assertEquals(1L, attempt1.first)

        // Concurrent MainActivity.onResume() begins a newer launch attempt -> attempt1 gets SupersededByNewLaunch
        val attempt2 = coord.beginLaunchAttempt()
        assertEquals(2L, attempt2.first)
        assertEquals(WearFgsStartResult.SupersededByNewLaunch, attempt1.second.await())

        // Valid STOP/RESET cancels attempt2 with CancelledByStopOrReset and returns stopGen=3
        val stopGen = coord.onExplicitStopOrReset()
        assertEquals(3L, stopGen)
        assertFalse(coord.isServiceRunning())
        assertEquals(WearFgsStartResult.CancelledByStopOrReset, attempt2.second.await())

        // Verify in ProductionPathHarness: expired STOP during outside-mutex awaitReadiness is rejected without mutating fgsReadiness!
        val h = ProductionPathHarness().apply {
            boundPatientHash = "hash_pat_rb5b3"
            boundCycleId = "cyc_rb5b3"
            boundAtUtcMs = 1_000L
        }
        val startCmd = WearCommand(
            commandId = "cmd_start_rb5b3",
            commandType = WearCommandType.SET_MONITORING_MODE,
            patientHash = "hash_pat_rb5b3",
            cadenceSeconds = 300,
            issuedAtUtcMs = 2_000L,
            expiresAtUtcMs = 62_000L,
            commandSeq = 10L,
        )
        val expiredStop = WearCommand(
            commandId = "cmd_expired_stop_rb5b3",
            commandType = WearCommandType.STOP_HR_MONITORING,
            patientHash = "hash_pat_rb5b3",
            cadenceSeconds = 300,
            issuedAtUtcMs = 2_000L,
            expiresAtUtcMs = 7_000L, // expired at nowMs=10_000L
            commandSeq = 11L,
        )
        val startJob = async { h.dispatchCommand(startCmd, nowMs = 2_000L) }
        delay(20)
        // Expired STOP runs while SET_MONITORING_MODE is awaiting readiness OUTSIDE commandMutex
        val stopResult = h.dispatchCommand(expiredStop, nowMs = 10_000L)
        assertEquals("rejected_reject_expired", stopResult)
        assertTrue(h.hrDesiredActive)
        // FGS now enters foreground for gen=1 -> SET_MONITORING_MODE completes cleanly with applied!
        val gen = h.pendingIntents.last().first
        assertEquals(
            WearFgsStartCommandDecision.START_AUTHORIZED,
            h.simulateServiceOnStartCommandSuccess(startId = 1, launchGen = gen, expectedCycleId = "cyc_rb5b3", autoStartHr = true),
        )
        assertEquals("applied", startJob.await())
        assertTrue(h.hrTrackingActive)
        assertFalse(h.fgsRecoveryNeeded)
    }

    // 11. R-B5c (#4): Generation-fenced ACTION_STOP_MONITORING never tears down a rapid subsequent valid START (NEO switch)
    @Test
    fun rb5c4_delayedStopFromPreviousGenerationNeverStopsNewerActiveStart() {
        val coord = WearFgsReadinessCoordinator()

        // Cycle 1 running on gen=1
        val attempt1 = coord.beginLaunchAttempt()
        assertTrue(coord.onServiceEnteredForeground(attempt1.first))
        assertTrue(coord.isServiceRunning())

        // STOP_HR_MONITORING for Cycle 1 -> clears serviceRunning immediately and returns stopGen=2
        val stopGen = coord.onExplicitStopOrReset()
        assertEquals(2L, stopGen)
        assertFalse("STOP must immediately clear serviceRunning so next START launches a fresh generation", coord.isServiceRunning())

        // Before async ACTION_STOP_MONITORING(stopGen=2) executes on Main thread, Cycle 2 START begins (gen=3)
        val attempt2 = coord.beginLaunchAttempt()
        assertEquals(3L, attempt2.first)
        assertTrue(coord.onServiceEnteredForeground(attempt2.first))
        assertTrue(coord.isServiceRunning())

        // Delayed ACTION_STOP_MONITORING(stopGen=2) arrives -> MUST BE IGNORED!
        assertFalse(
            "Stale ACTION_STOP_MONITORING(stopGen=2) MUST NOT stop active gen=3 monitoring!",
            WearFgsStopCommandPolicy.shouldExecuteStop(
                intentStopGeneration = stopGen,
                currentGeneration = coord.currentGeneration(),
            ),
        )
        assertTrue(coord.isServiceRunning())

        // Actual STOP for gen=3 -> stopGen=4 == currentGeneration(4) -> MUST EXECUTE!
        val currentStopGen = coord.onExplicitStopOrReset()
        assertEquals(4L, currentStopGen)
        assertTrue(
            WearFgsStopCommandPolicy.shouldExecuteStop(
                intentStopGeneration = currentStopGen,
                currentGeneration = coord.currentGeneration(),
            ),
        )
    }

    // 12. R-B5c (#5): Stale/out-of-order ACTION_START_MONITORING must NOT call stopSelf(startId) when newer FGS is running
    @Test
    fun rb5c5_staleStartIntentNeverCallsStopSelfWhenNewerFgsIsRunning() {
        assertFalse(
            "Out-of-order stale START (possibly higher startId) must NOT stop active newer FGS",
            WearFgsStartCommandPolicy.shouldStopSelfOnRejectedStart(
                decision = WearFgsStartCommandDecision.ABORT_STALE_GENERATION,
                isFgsCurrentlyRunning = true,
            ),
        )
        assertFalse(
            "Cycle-mismatched stale START must NOT stop active newer FGS",
            WearFgsStartCommandPolicy.shouldStopSelfOnRejectedStart(
                decision = WearFgsStartCommandDecision.ABORT_CYCLE_MISMATCH,
                isFgsCurrentlyRunning = true,
            ),
        )
        assertTrue(
            "When no FGS is running, rejected stale START should stopSelf cleanly",
            WearFgsStartCommandPolicy.shouldStopSelfOnRejectedStart(
                decision = WearFgsStartCommandDecision.ABORT_STALE_GENERATION,
                isFgsCurrentlyRunning = false,
            ),
        )
        assertTrue(
            "Standby / not-desired MUST still stop FGS",
            WearFgsStartCommandPolicy.shouldStopSelfOnRejectedStart(
                decision = WearFgsStartCommandDecision.ABORT_NOT_DESIRED_OR_STANDBY,
                isFgsCurrentlyRunning = true,
            ),
        )
        assertTrue(
            "Unbound state MUST still stop FGS",
            WearFgsStartCommandPolicy.shouldStopSelfOnRejectedStart(
                decision = WearFgsStartCommandDecision.ABORT_UNBOUND,
                isFgsCurrentlyRunning = true,
            ),
        )

        // onDestroy() passing activeLaunchGeneration (including 0L from alarm/unstarted instance)
        // must NOT clobber a newer pending or active generation!
        val coord = WearFgsReadinessCoordinator()
        assertTrue(coord.onServiceStoppedOrDestroyed(expectedGeneration = 0L))
        val attempt1 = coord.beginLaunchAttempt()
        val gen1 = attempt1.first
        assertFalse(
            "gen=0 onDestroy must NOT cancel pending gen=1 attempt with ServiceStopped",
            coord.onServiceStoppedOrDestroyed(expectedGeneration = 0L),
        )
        assertFalse(attempt1.second.isCompleted)
        assertTrue(coord.onServiceEnteredForeground(gen1))
        val gen2 = coord.onExplicitStopOrReset()
        val attempt3 = coord.beginLaunchAttempt()
        val gen3 = attempt3.first
        // Simulate delayed onDestroy from stopped gen2 or zeroed/alarm gen0 while gen3 is still pending
        assertFalse(coord.onServiceStoppedOrDestroyed(expectedGeneration = 0L))
        assertFalse(coord.onServiceStoppedOrDestroyed(expectedGeneration = gen1))
        assertFalse(coord.onServiceStoppedOrDestroyed(expectedGeneration = gen2))
        assertFalse("Delayed old onDestroy must NOT cancel pending Cycle 2 attempt", attempt3.second.isCompleted)
        assertTrue(coord.onServiceEnteredForeground(gen3))
        assertTrue(coord.isServiceRunning())
        assertFalse(coord.onServiceStoppedOrDestroyed(expectedGeneration = 0L))
        assertFalse(coord.onServiceStoppedOrDestroyed(expectedGeneration = gen1))
        assertFalse(coord.onServiceStoppedOrDestroyed(expectedGeneration = gen2))
        assertTrue(coord.isServiceRunning())
        assertTrue(coord.onServiceStoppedOrDestroyed(expectedGeneration = gen3))
        assertFalse(coord.isServiceRunning())
    }
}
