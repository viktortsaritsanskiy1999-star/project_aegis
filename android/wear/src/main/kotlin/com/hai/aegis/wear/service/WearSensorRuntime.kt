package com.hai.aegis.wear.service

import android.content.Context
import android.os.BatteryManager
import android.os.Build
import android.os.PowerManager
import android.util.Log
import com.hai.aegis.wear.sensor.HeartRateCallbackMetrics
import com.hai.aegis.wear.sensor.HeartRateReading
import com.hai.aegis.wear.sensor.SamsungHealthSensorManager
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SdkErrorInfo
import com.hai.aegis.wear.sensor.SpO2Reading
import com.hai.aegis.wear.sensor.WearSdkFlushCoordinator
import com.hai.aegis.wear.transport.CommandValidationStatus
import com.hai.aegis.wear.transport.SpO2ResumeCoordinator
import com.hai.aegis.wear.transport.WearAnomalyObservationGuard
import com.hai.aegis.wear.transport.WearCommand
import com.hai.aegis.wear.transport.WearCommandAck
import com.hai.aegis.wear.transport.WearCommandGuard
import com.hai.aegis.wear.transport.WearCommandType
import com.hai.aegis.wear.transport.WearDataLayerTransporter
import com.hai.aegis.wear.transport.WearLiveBpmPayload
import com.hai.aegis.wear.transport.WearObservationThresholds
import com.hai.aegis.wear.transport.WearPipelineCounters
import com.hai.aegis.wear.transport.WearQueueDegradationState
import com.hai.aegis.wear.transport.WearTelemetryQueueStore
import com.hai.aegis.wear.transport.WearTelemetryRecord
import com.hai.aegis.wear.transport.WearWorkoutConfirmationReply
import com.hai.aegis.wear.transport.WearWorkoutConfirmationRequest
import com.hai.aegis.wear.transport.WearWorkoutFinishRequest
import com.hai.aegis.wear.transport.WearWorkoutSeedStats
import com.hai.aegis.wear.transport.optNonNullString
import com.hai.aegis.wear.transport.sanitizeNullableField
import com.hai.aegis.wear.ui.ActiveWearWorkoutSession
import com.hai.aegis.wear.ui.LiveHrUiSample
import com.hai.aegis.wear.ui.PendingWearWorkoutFinish
import com.hai.aegis.wear.ui.WearUiHistoryStore
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject

data class WearTransportRuntimeStatus(
    val foregroundServiceRunning: Boolean = false,
    val boundPatientHash: String? = null,
    val pendingTelemetryCount: Int = 0,
    val lastCommandSummary: String? = null,
    val lastBatchSentAtUtcMs: Long? = null,
    val lastTelemetryAckAtUtcMs: Long? = null,
    val flushCadenceSeconds: Int = com.hai.aegis.wear.transport.WearTransportPaths.DEFAULT_FLUSH_CADENCE_SEC,
    val phoneReachable: Boolean = false,
    val phoneReachabilityKnown: Boolean = true,
    val activeWorkoutConfirmation: WearWorkoutConfirmationRequest? = null,
    val workoutReplyInFlightRequestId: String? = null,
    val monitoringDegraded: Boolean = false,
    val overflowCount: Long = 0L,
    val gapFromUtcMs: Long? = null,
    val gapToUtcMs: Long? = null,
    val pipelineCounters: WearPipelineCounters = WearPipelineCounters(),
    val schedulerDiagnostics: WearSchedulerDiagnostics = WearSchedulerDiagnostics(),
    val hrDesiredActive: Boolean = false,
    val fgsRecoveryNeeded: Boolean = false,
)

data class WearUiRuntimeSnapshot(
    val metricsRevision: Long = 0L,
    val latestValidHr: LiveHrUiSample? = null,
    val activeWorkoutSession: ActiveWearWorkoutSession? = null,
    val workoutFinishInFlightSessionId: String? = null,
    val workoutFinishDeferredSessionId: String? = null,
    val workoutFinishErrorNonce: Long = 0L,
    val workoutFinishErrorMessage: String? = null,
)

/**
 * Process-scoped S4-B coordinator shared by `MainActivity`, `WearSensorForegroundService`,
 * and `AegisWearCommandListenerService`.
 *
 * Strictly scoped to HR Continuous, IBI (diagnostic non-validated RMSSD), and SpO2 On-Demand.
 * Guarantees:
 * - Single shared `SamsungHealthSensorManager` connection.
 * - Automatic HR resumption after ANY SpO2 completion, motion abort, low signal, timeout, cancel, or error.
 * - Durable watch-side outbound queue with Phone ACK confirmation and reconnect retry.
 * - Strict command deduplication, expiry check, sequence ordering, and patient isolation.
 */
class WearSensorRuntime private constructor(context: Context) :
    SamsungHealthSensorManager.SensorEventObserver {

    private val appContext = context.applicationContext
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    // P1-2: Strictly single-threaded sequential dispatcher for HR readings so hardware batches
    // never race or invert chronological timestamps.
    @OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
    private val hrDispatcher = Dispatchers.IO.limitedParallelism(1)
    private val powerManager = appContext.getSystemService(Context.POWER_SERVICE) as? PowerManager

    val sensorManager = SamsungHealthSensorManager(appContext)
    val queueStore = WearTelemetryQueueStore(appContext)
    val transporter = WearDataLayerTransporter(appContext)
    val uiHistoryStore = WearUiHistoryStore(appContext)

    private val commandMutex = Mutex()
    private val sdkFlushMutex = Mutex()
    private val flushMutex = Mutex()
    private val fgsReadiness = WearFgsReadinessCoordinator()
    private val resumeLock = Any()
    private val workoutAckLock = Any()
    private val workoutFinishAckLock = Any()
    private val spo2ResumeCoordinator = SpO2ResumeCoordinator()
    private val sdkFlushCoordinator = WearSdkFlushCoordinator()
    private var spo2TimeoutJob: Job? = null
    private var pendingWorkoutReplyAckJob: Job? = null
    private var pendingWorkoutReplyAckRequestId: String? = null
    private var pendingWorkoutFinishAckJob: Job? = null
    private var pendingWorkoutFinishAckSessionId: String? = null
    private val dataClientBatchIds = java.util.Collections.synchronizedSet(mutableSetOf<String>())

    // Step 4: In-memory cache of authoritative monitoring directive & patient binding to avoid
    // SharedPreferences + JSON parsing on every HR sensor callback.
    @Volatile
    private var cachedMonitoringMode: String = queueStore.getMonitoringMode()
    @Volatile
    private var cachedCadenceSeconds: Int = queueStore.getFlushCadenceSeconds()
    @Volatile
    private var cachedActiveSessionId: String? = queueStore.getActiveSessionId()
    @Volatile
    private var cachedThresholds: WearObservationThresholds = queueStore.getObservationThresholds()
    @Volatile
    private var cachedBoundPatientHash: String = queueStore.getBoundPatientHash().orEmpty()

    private val hrEmitLock = Any()
    private var lastPriorityFlushUtcMs: Long = 0L
    @Volatile
    private var lastSdkCallbackAtUtcMs: Long = 0L
    @Volatile
    private var latestSchedulerDiagnostics: WearSchedulerDiagnostics = WearSchedulerDiagnostics()
    private val pendingIbisSinceLastEmit = mutableListOf<Int>()

    // HR-03: Ephemeral in-memory live BPM state (NEVER persisted / NEVER uploaded to Backend).
    private data class CachedLiveHrSample(
        val bpm: Int,
        val measuredAtUtcMs: Long,
        val statusCode: Int,
    )
    @Volatile
    private var latestValidHrSample: CachedLiveHrSample? = null
    @Volatile
    private var liveBpmStreamUntilUtcMs: Long = 0L
    @Volatile
    private var lastLiveBpmPushedAtUtcMs: Long = 0L
    @Volatile
    private var lastWorkoutNotifRefreshAtUtcMs: Long = 0L
    @Volatile
    private var liveUiHardCriticalDetected: Boolean = false

    private val _transportStatus = MutableStateFlow(
        buildInitialTransportStatus()
    )
    val transportStatus: StateFlow<WearTransportRuntimeStatus> = _transportStatus.asStateFlow()

    private val _uiRuntimeState = MutableStateFlow(
        buildInitialUiRuntimeSnapshot()
    )
    val uiRuntimeState: StateFlow<WearUiRuntimeSnapshot> = _uiRuntimeState.asStateFlow()

    private fun buildInitialUiRuntimeSnapshot(): WearUiRuntimeSnapshot {
        val boundHash = queueStore.getBoundPatientHash()
        val boundCycle = queueStore.getBoundCycleId()
        val storedWorkout = uiHistoryStore.getActiveWorkoutSession()
        val currentMode = queueStore.getMonitoringMode()
        val modeAllowsWorkout = currentMode == "workout" ||
            (currentMode == "mode2" && storedWorkout != null && storedWorkout.sessionId == queueStore.getActiveSessionId())
        val restoredWorkout = if (
            storedWorkout != null &&
            queueStore.isHrDesiredActive() &&
            modeAllowsWorkout &&
            !boundHash.isNullOrBlank() &&
            storedWorkout.patientHash == boundHash &&
            sanitizeNullableField(storedWorkout.cycleId) == sanitizeNullableField(boundCycle)
        ) {
            storedWorkout
        } else {
            null
        }
        val pendingFinish = uiHistoryStore.getPendingWorkoutFinish(
            expectedPatientHash = boundHash,
            expectedCycleId = boundCycle,
        )
        return WearUiRuntimeSnapshot(
            activeWorkoutSession = restoredWorkout,
            workoutFinishDeferredSessionId = pendingFinish?.sessionId,
        )
    }

    private fun buildInitialTransportStatus(): WearTransportRuntimeStatus {
        val deg = queueStore.getDegradationState()
        return WearTransportRuntimeStatus(
            boundPatientHash = queueStore.getBoundPatientHash(),
            pendingTelemetryCount = queueStore.pendingRecordCount(),
            flushCadenceSeconds = queueStore.getFlushCadenceSeconds(),
            phoneReachable = false,
            phoneReachabilityKnown = false,
            monitoringDegraded = deg.monitoringDegraded,
            overflowCount = deg.totalOverflowCount,
            gapFromUtcMs = deg.gapFromUtcMs,
            gapToUtcMs = deg.gapToUtcMs,
            pipelineCounters = queueStore.getPipelineCounters(),
            hrDesiredActive = queueStore.isHrDesiredActive(),
            fgsRecoveryNeeded = queueStore.isFgsRecoveryNeeded(),
        )
    }

    init {
        sensorManager.setEventObserver(this)
        val initUi = _uiRuntimeState.value
        val initActive = initUi.activeWorkoutSession
        if (initActive != null && initUi.workoutFinishDeferredSessionId != initActive.sessionId) {
            WearNotificationManager.showOrUpdateActiveWorkoutNotification(
                context = appContext,
                sessionId = initActive.sessionId,
                startedAtUtcMs = initActive.startedAtUtcMs,
            )
        } else {
            WearNotificationManager.dismissActiveWorkoutNotification(appContext)
        }
        if (initUi.workoutFinishDeferredSessionId != null) {
            scope.launch {
                dispatchPendingWorkoutFinishIfAny()
            }
        }
    }

    fun isScreenInteractive(): Boolean = powerManager?.isInteractive ?: true

    fun currentFgsLaunchGeneration(): Long = fgsReadiness.currentGeneration()

    fun isFgsCurrentlyRunning(): Boolean = fgsReadiness.isServiceRunning()

    fun markForegroundServiceRunning(running: Boolean, launchGeneration: Long? = null): Boolean {
        if (running) {
            val accepted = fgsReadiness.onServiceEnteredForeground(launchGeneration)
            if (!accepted) return false
            queueStore.setFgsRecoveryNeeded(false)
        } else {
            val applied = fgsReadiness.onServiceStoppedOrDestroyed(launchGeneration)
            if (!applied) return false
        }
        _transportStatus.update {
            it.copy(
                foregroundServiceRunning = running,
                hrDesiredActive = queueStore.isHrDesiredActive(),
                fgsRecoveryNeeded = if (running) false else queueStore.isFgsRecoveryNeeded(),
            )
        }
        return true
    }

    /**
     * TECH-01A Task B (Gap #5 / B-5 / R-B5c): Persists explicit `fgsRecoveryNeeded` and fails any pending
     * FGS readiness await when OS blocks `FOREGROUND_SERVICE_TYPE_HEALTH` start without leaving
     * Watch in a dead-end Standby state or leaking non-FGS HR tracking.
     *
     * Returns `false` if [launchGeneration] is stale/superseded (late failure from an older attempt
     * must NEVER clobber a newer active FGS!).
     */
    fun recordFgsStartBlocked(reason: String, launchGeneration: Long? = null): Boolean {
        val applied = fgsReadiness.onServiceStartFailed(reason, expectedGeneration = launchGeneration)
        if (!applied) return false
        if (queueStore.isHrDesiredActive() && !queueStore.getBoundPatientHash().isNullOrBlank()) {
            queueStore.setFgsRecoveryNeeded(true, reason)
            _transportStatus.update {
                it.copy(
                    foregroundServiceRunning = false,
                    hrDesiredActive = true,
                    fgsRecoveryNeeded = true,
                )
            }
        }
        return true
    }

    /**
     * TECH-01A Task B (Gap #1): Invoked by `WearBootReceiver` on `BOOT_COMPLETED` / `MY_PACKAGE_REPLACED`.
     * Strictly honors authoritative persisted state (`hrDesiredActive && boundPatientHash`) and
     * never bypasses HR-03A Standby or FGS restrictions.
     */
    fun handleBootOrPackageReplaced(action: String): String {
        sensorManager.refreshPermissions()
        val permissions = sensorManager.state.value.permissions
        val hrDesired = queueStore.isHrDesiredActive()
        val boundHash = queueStore.getBoundPatientHash()
        val decision = WearBootRecoveryPolicy.evaluateBootRecovery(
            hrDesiredActive = hrDesired,
            boundPatientHash = boundHash,
            allBackgroundPermissionsGranted = permissions.allBackgroundGranted,
        )
        return when (decision) {
            WearBootRecoveryAction.STAY_STANDBY_UNBOUND,
            WearBootRecoveryAction.STAY_STANDBY_UNAUTHORIZED -> {
                queueStore.setFgsRecoveryNeeded(false)
                WearSensorForegroundService.cancelScheduledFlushAlarmDirect(appContext)
                _transportStatus.update {
                    it.copy(
                        boundPatientHash = boundHash,
                        hrDesiredActive = false,
                        fgsRecoveryNeeded = false,
                    )
                }
                decision.name
            }
            WearBootRecoveryAction.DEFER_PENDING_PERMISSIONS -> {
                queueStore.setFgsRecoveryNeeded(true, "missing_permissions_after_boot")
                _transportStatus.update {
                    it.copy(
                        boundPatientHash = boundHash,
                        hrDesiredActive = true,
                        fgsRecoveryNeeded = true,
                    )
                }
                decision.name
            }
            WearBootRecoveryAction.RESTORE_ACTIVE_MONITORING -> {
                val launchAttempt = fgsReadiness.beginLaunchAttempt()
                val fgsAttempt = runCatching {
                    WearSensorForegroundService.startMonitoring(
                        context = appContext,
                        autoStartHr = true,
                        launchGeneration = launchAttempt.first,
                        expectedCycleId = queueStore.getBoundCycleId(),
                    )
                }
                if (fgsAttempt.isSuccess) {
                    // Actual fgsRecoveryNeeded=false is cleared by onStartCommand() -> markForegroundServiceRunning(true)
                    // once startForeground(HEALTH) is confirmed; async failure marks fgsRecoveryNeeded=true.
                    ensureSdkConnected()
                    refreshPhoneReachabilityAsync()
                    triggerReconnectFlush()
                    "RESTORED_FGS ($action)"
                } else {
                    val reason = fgsAttempt.exceptionOrNull()?.javaClass?.simpleName ?: "fgs_restricted_after_boot"
                    recordFgsStartBlocked(reason, launchGeneration = launchAttempt.first)
                    Log.w(TAG, "Wear boot FGS restore blocked ($reason); marked fgsRecoveryNeeded=true")
                    "DEFERRED_FGS_BLOCKED ($reason)"
                }
            }
        }
    }

    /**
     * TECH-01A Task B (Gap #6 / R-B5a / R-B5c): Foreground Activity recovery when Backend previously
     * authorized monitoring (`hrDesiredActive == true` and valid patient binding) and background FGS
     * start was blocked or stopped after reboot. Strictly NO-OP in HR-03A Standby (`hrDesiredActive == false`).
     *
     * NEVER clears `fgsRecoveryNeeded` or starts HR tracking before actual `startForeground(HEALTH)`
     * confirmation via `WearFgsReadinessCoordinator`!
     */
    fun resumePendingAuthorizedMonitoringFromForeground(): Boolean {
        sensorManager.refreshPermissions()
        val sensorSnap = sensorManager.state.value
        val boundHash = queueStore.getBoundPatientHash()
        val hrDesired = queueStore.isHrDesiredActive()
        val fgsRunning = fgsReadiness.isServiceRunning() && _transportStatus.value.foregroundServiceRunning
        val decision = WearBootRecoveryPolicy.evaluateForegroundActivityResume(
            hrDesiredActive = hrDesired,
            boundPatientHash = boundHash,
            foregroundServiceRunning = fgsRunning,
            isHeartRateTracking = sensorSnap.isHeartRateTracking,
            isSpO2Measuring = sensorSnap.isSpO2Measuring,
            allBackgroundPermissionsGranted = sensorSnap.permissions.allBackgroundGranted,
            fgsRecoveryNeeded = queueStore.isFgsRecoveryNeeded(),
        )
        if (decision != WearForegroundResumeAction.RESUME_PENDING_MONITORING) {
            return false
        }
        val launchAttempt = fgsReadiness.beginLaunchAttempt()
        val fgsAttempt = runCatching {
            WearSensorForegroundService.startMonitoring(
                context = appContext,
                autoStartHr = true,
                launchGeneration = launchAttempt.first,
                expectedCycleId = queueStore.getBoundCycleId(),
            )
        }
        if (fgsAttempt.isFailure) {
            val reason = fgsAttempt.exceptionOrNull()?.javaClass?.simpleName ?: "fgs_start_failed"
            recordFgsStartBlocked(reason, launchGeneration = launchAttempt.first)
            Log.w(TAG, "Foreground FGS recovery sync launch failed ($reason)")
            return false
        }
        // R-B5a: Do NOT clear fgsRecoveryNeeded or start HR tracking here!
        // Await actual startForeground(HEALTH) confirmation via WearFgsReadinessCoordinator.
        // On Ready, WearSensorForegroundService.onStartCommand() (or onSdkConnected() once SDK connects)
        // starts HR tracking strictly inside the confirmed health FGS, and markForegroundServiceRunning(true)
        // clears fgsRecoveryNeeded=false.
        scope.launch {
            when (val readiness = fgsReadiness.awaitReadiness(launchAttempt)) {
                WearFgsStartResult.Ready -> {
                    ensureSdkConnected()
                    triggerReconnectFlush()
                }
                is WearFgsStartResult.Failed -> {
                    if (recordFgsStartBlocked(readiness.reason, launchGeneration = launchAttempt.first)) {
                        sensorManager.stopAllTrackers()
                    }
                    Log.w(TAG, "Foreground FGS recovery async startForeground failed (${readiness.reason})")
                }
                WearFgsStartResult.TimedOut -> {
                    if (recordFgsStartBlocked("fgs_readiness_timeout", launchGeneration = launchAttempt.first)) {
                        sensorManager.stopAllTrackers()
                    }
                    Log.w(TAG, "Foreground FGS recovery timed out awaiting startForeground(HEALTH)")
                }
                WearFgsStartResult.CancelledByStopOrReset,
                WearFgsStartResult.SupersededByNewLaunch,
                WearFgsStartResult.ServiceStopped -> {
                    Log.i(TAG, "Foreground FGS recovery superseded/cancelled ($readiness) during readiness wait")
                }
            }
        }
        return true
    }

    internal fun updateSchedulerCapabilities(
        canScheduleExactAlarms: Boolean,
        ignoringBatteryOptimizations: Boolean,
        watchBatteryPct: Int?,
        wakeLockSnapshot: WakeLockAccountingSnapshot,
    ) {
        val prev = latestSchedulerDiagnostics
        val updated = WearSchedulerReliabilityPolicy.evaluate(
            triggerSource = prev.triggerSource,
            plannedCadenceSeconds = queueStore.getFlushCadenceSeconds(),
            canScheduleExactAlarms = canScheduleExactAlarms,
            ignoringBatteryOptimizations = ignoringBatteryOptimizations,
            screenInteractiveAtTrigger = prev.screenInteractiveAtTrigger,
            schedulerDelayMs = prev.lastSchedulerDelayMs,
            previousConsecutiveDelayed = prev.consecutiveDelayedCycles,
            lastWakeLockHeldMs = wakeLockSnapshot.lastHeldMs,
            cumulativeWakeLockHeldMs = wakeLockSnapshot.cumulativeHeldMs,
            wakeLockAcquisitions = wakeLockSnapshot.acquisitions,
            watchBatteryPct = watchBatteryPct ?: prev.watchBatteryPct,
        )
        latestSchedulerDiagnostics = updated
        _transportStatus.update {
            it.copy(
                monitoringDegraded = queueStore.getDegradationState().monitoringDegraded || updated.schedulerDegraded,
                schedulerDiagnostics = updated,
            )
        }
    }

    internal fun recordCompletedWakeLockHold(
        heldMs: Long,
        wakeLockSnapshot: WakeLockAccountingSnapshot,
    ) {
        val updated = latestSchedulerDiagnostics.copy(
            lastWakeLockHeldMs = heldMs.coerceAtLeast(0L),
            cumulativeWakeLockHeldMs = wakeLockSnapshot.cumulativeHeldMs,
            wakeLockAcquisitions = wakeLockSnapshot.acquisitions,
        )
        latestSchedulerDiagnostics = updated
        _transportStatus.update { it.copy(schedulerDiagnostics = updated) }
    }

    fun markPhoneReachable(reachable: Boolean) {
        _transportStatus.update {
            if (it.phoneReachable == reachable && it.phoneReachabilityKnown) {
                it
            } else {
                it.copy(phoneReachable = reachable, phoneReachabilityKnown = true)
            }
        }
    }

    suspend fun refreshPhoneReachability(): Boolean {
        val reachable = transporter.findReachablePhoneNodeId() != null
        markPhoneReachable(reachable)
        return reachable
    }

    fun refreshPhoneReachabilityAsync() {
        scope.launch {
            refreshPhoneReachability()
        }
    }

    /**
     * Restores active workout confirmation when the user taps a Local Wear OS Notification
     * after a cold launch, while strictly refusing already-handled or expired requests.
     */
    fun restoreWorkoutConfirmationFromNotificationTap(req: WearWorkoutConfirmationRequest): Boolean {
        val nowMs = System.currentTimeMillis()
        if (req.expiresAtUtcMs > 0L && nowMs > req.expiresAtUtcMs) {
            WearNotificationManager.dismissWorkoutConfirmation(appContext, onlyIfRequestId = req.requestId)
            return false
        }
        if (queueStore.isWorkoutRequestHandled(req.requestId)) {
            WearNotificationManager.dismissWorkoutConfirmation(appContext, onlyIfRequestId = req.requestId)
            return false
        }
        _transportStatus.update { cur ->
            if (cur.activeWorkoutConfirmation?.requestId == req.requestId) cur
            else cur.copy(activeWorkoutConfirmation = req)
        }
        return true
    }

    fun ensureSdkConnected() {
        val state = sensorManager.state.value.connectionState
        if (state == SdkConnectionState.DISCONNECTED || state == SdkConnectionState.CONNECTION_FAILED) {
            sensorManager.connect()
        }
    }

    override fun onSdkConnected() {
        scope.launch {
            // HR-03A (G-10): Only restore continuous HR tracking when bound, authorized (`isHrDesiredActive`),
            // AND health FGS is actually running (never run unguarded non-FGS background HR tracking on Wear OS 6).
            if (queueStore.isHrDesiredActive() &&
                !queueStore.getBoundPatientHash().isNullOrBlank() &&
                _transportStatus.value.foregroundServiceRunning &&
                !sensorManager.state.value.isHeartRateTracking &&
                !sensorManager.state.value.isSpO2Measuring
            ) {
                Log.i(TAG, "SDK connected; restoring desired background HR monitoring under active FGS")
                sensorManager.startHeartRateTracking()
            }
            flushOutboundQueue()
        }
    }

    override fun onHeartRateReading(reading: HeartRateReading) {
        val now = System.currentTimeMillis()
        val isValid = reading.bpm != null &&
            reading.timestampEpochMs > 0L &&
            WearAnomalyObservationGuard.isTechnicallyValidBpm(reading.bpm) &&
            reading.statusCode == 1
        onHeartRateBatch(
            readings = if (isValid) listOf(reading) else emptyList(),
            callbackReceivedAtUtcMs = now,
            metrics = HeartRateCallbackMetrics(
                rawCount = 1,
                invalidCount = if (isValid) 0 else 1,
                validCount = if (isValid) 1 else 0,
                callbackReceivedAtUtcMs = now,
            ),
        )
    }

    override fun onHeartRateBatch(readings: List<HeartRateReading>, callbackReceivedAtUtcMs: Long) {
        onHeartRateBatch(
            readings = readings,
            callbackReceivedAtUtcMs = callbackReceivedAtUtcMs,
            metrics = HeartRateCallbackMetrics(
                rawCount = readings.size,
                invalidCount = 0,
                validCount = readings.size,
                callbackReceivedAtUtcMs = callbackReceivedAtUtcMs,
            ),
        )
    }

    /**
     * HR-02 / HR-02A Clean Telemetry Multi-Callback Batch Receiver:
     * - Enforces technical validation (20..300 BPM, status == 1) before any queueing/observation.
     * - Records aggregated `sdk_raw_count`, `sdk_invalid_count`, `sdk_valid_count` once per callback.
     * - Tags every record with the active `flushCycleId` and NEVER completes the active SDK flush
     *   early on `onDataReceived()` (waits strictly for `onFlushCompleted()`).
     * - Handles late callbacks after a flush timeout by triggering a bounded follow-up drain so
     *   routine data is not stranded into the next cycle / `sync_backfill`.
     * - Dispatches outbound BT flushes off `hrDispatcher` so IPC never blocks sensor persistence.
     */
    override fun onHeartRateBatch(
        readings: List<HeartRateReading>,
        callbackReceivedAtUtcMs: Long,
        metrics: HeartRateCallbackMetrics,
    ) {
        if (readings.isEmpty() && metrics.rawCount <= 0) return
        val interactive = isScreenInteractive()
        lastSdkCallbackAtUtcMs = callbackReceivedAtUtcMs

        scope.launch(hrDispatcher) {
            val mode = cachedMonitoringMode
            val plannedCadenceSec = cachedCadenceSeconds
            val activeSession = sanitizeNullableField(cachedActiveSessionId)
            val thresholds = cachedThresholds
            val patientHash = cachedBoundPatientHash
            val watchModel = Build.MODEL.orEmpty()

            var triggerPriorityFlush = false
            var priorityTriggerBpm: Int? = null
            var priorityIsHardCritical = false
            val recordsToEnqueue = mutableListOf<WearTelemetryRecord>()
            val uiHrSamples = mutableListOf<Pair<Long, Int>>()
            var runtimeRejected = 0
            val boundCycleId = queueStore.getBoundCycleId()

            val flushRegistration = sdkFlushCoordinator.onDataBatchReceived(
                callbackReceivedAtUtcMs = callbackReceivedAtUtcMs,
                rawCount = metrics.rawCount,
                invalidCount = metrics.invalidCount,
                validCount = metrics.validCount,
            )

            synchronized(hrEmitLock) {
                for (reading in readings) {
                    val bpm = reading.bpm
                    if (bpm == null ||
                        reading.timestampEpochMs <= 0L ||
                        !WearAnomalyObservationGuard.isTechnicallyValidBpm(bpm) ||
                        reading.statusCode != 1
                    ) {
                        runtimeRejected += 1
                        continue
                    }

                    val collectedIbis = if (reading.validIbiMsList.isNotEmpty()) {
                        reading.validIbiMsList.takeLast(MAX_PER_RECORD_IBIS)
                    } else {
                        emptyList()
                    }

                    // HR-03: Track latest technically valid HR reading in memory for live workout HUD.
                    val prevLive = latestValidHrSample
                    if (prevLive == null || reading.timestampEpochMs >= prevLive.measuredAtUtcMs) {
                        latestValidHrSample = CachedLiveHrSample(
                            bpm = bpm,
                            measuredAtUtcMs = reading.timestampEpochMs,
                            statusCode = reading.statusCode,
                        )
                    }

                    recordsToEnqueue.add(
                        WearTelemetryRecord(
                            recordId = WearTelemetryRecord.buildHeartRateRecordId(
                                patientHash = patientHash,
                                measuredAtUtcMs = reading.timestampEpochMs,
                                bpm = bpm,
                            ),
                            metricType = "heart_rate",
                            measuredAtUtcMs = reading.timestampEpochMs,
                            pulseBpm = bpm,
                            spo2Percent = null,
                            unit = "bpm",
                            sensorStatusCode = reading.statusCode,
                            sensorQuality = reading.quality.name.lowercase(),
                            ibiMsList = collectedIbis,
                            ibiValidCount = collectedIbis.size,
                            diagnosticRmssdMs = reading.diagnosticRmssdMs,
                            screenInteractiveAtCapture = interactive,
                            watchModel = watchModel,
                            monitoringMode = mode,
                            plannedCadenceSeconds = plannedCadenceSec,
                            activeSessionId = activeSession,
                            sdkCallbackAtUtcMs = callbackReceivedAtUtcMs,
                            flushCycleId = flushRegistration.flushCycleId,
                            medicalCycleId = boundCycleId,
                        )
                    )
                    uiHrSamples.add(reading.timestampEpochMs to bpm)

                    val decision = WearAnomalyObservationGuard.evaluatePriorityFlush(
                        mode = mode,
                        bpm = bpm,
                        nowUtcMs = callbackReceivedAtUtcMs,
                        lastPriorityFlushUtcMs = lastPriorityFlushUtcMs,
                        thresholds = thresholds,
                        priorityFlushThrottleMs = PRIORITY_FLUSH_MIN_INTERVAL_MS,
                    )
                    if (decision.shouldPriorityFlushNow) {
                        triggerPriorityFlush = true
                        priorityTriggerBpm = bpm
                        if (decision.isHardCritical) {
                            priorityIsHardCritical = true
                            liveUiHardCriticalDetected = true
                        }
                    }
                }
                if (triggerPriorityFlush) {
                    lastPriorityFlushUtcMs = callbackReceivedAtUtcMs
                }
            }

            val effectiveValid = recordsToEnqueue.size
            val effectiveInvalid = (metrics.invalidCount + runtimeRejected).coerceAtLeast(0)
            val effectiveRaw = maxOf(metrics.rawCount, effectiveValid + effectiveInvalid)
            queueStore.recordSdkCallbackMetrics(
                rawCount = effectiveRaw,
                invalidCount = effectiveInvalid,
                validCount = effectiveValid,
            )

            if (recordsToEnqueue.isNotEmpty()) {
                queueStore.enqueueRecords(recordsToEnqueue)
                if (patientHash.isNotBlank() && uiHrSamples.isNotEmpty()) {
                    runCatching {
                        uiHistoryStore.recordHeartRateSamples(
                            patientHash = patientHash,
                            cycleId = boundCycleId,
                            sessionId = activeSession,
                            readings = uiHrSamples,
                            nowUtcMs = callbackReceivedAtUtcMs,
                        )
                    }.onFailure { t ->
                        Log.w(TAG, "Isolated UI HR history update error: ${t.message}")
                    }
                    val latest = latestValidHrSample
                    _uiRuntimeState.update { cur ->
                        cur.copy(
                            metricsRevision = cur.metricsRevision + 1L,
                            latestValidHr = latest?.let {
                                LiveHrUiSample(
                                    bpm = it.bpm,
                                    measuredAtUtcMs = it.measuredAtUtcMs,
                                    statusCode = it.statusCode,
                                )
                            } ?: cur.latestValidHr,
                        )
                    }
                    // Silently refresh ongoing workout notification duration on existing HR callbacks
                    // (zero extra timers, zero WakeLocks; throttled to >= 5s).
                    // Skip if user already confirmed Finish locally (pending sync to Backend).
                    val curUi = _uiRuntimeState.value
                    val activeWorkout = curUi.activeWorkoutSession
                    val finishPendingForActive = activeWorkout != null &&
                        curUi.workoutFinishDeferredSessionId == activeWorkout.sessionId
                    if (activeWorkout != null &&
                        !finishPendingForActive &&
                        (callbackReceivedAtUtcMs - lastWorkoutNotifRefreshAtUtcMs) >= 5_000L
                    ) {
                        lastWorkoutNotifRefreshAtUtcMs = callbackReceivedAtUtcMs
                        WearNotificationManager.showOrUpdateActiveWorkoutNotification(
                            context = appContext,
                            sessionId = activeWorkout.sessionId,
                            startedAtUtcMs = activeWorkout.startedAtUtcMs,
                            nowUtcMs = callbackReceivedAtUtcMs,
                        )
                    }
                }
                refreshTransportCounts()
                // HR-02A: NEVER complete sdkFlushCoordinator here! Wait for onFlushCompleted().
                if (!flushRegistration.belongsToActiveFlush) {
                    if (flushRegistration.isLateCallbackAfterTimeout) {
                        Log.i(
                            TAG,
                            "Late SDK callback after flush timeout (cycle=${flushRegistration.flushCycleId}, " +
                                "valid=$effectiveValid); dispatching follow-up scheduled_batch drain",
                        )
                        scope.launch {
                            flushOutboundQueue(
                                deliveryMode = "scheduled_batch",
                                scheduledFlushAtUtcMs = flushRegistration.scheduledAtUtcMs,
                                actualFlushAtUtcMs = flushRegistration.actualAtUtcMs,
                                flushCycleId = flushRegistration.flushCycleId,
                            )
                        }
                    } else if (triggerPriorityFlush) {
                        Log.i(
                            TAG,
                            "Priority flush triggered (bpm=$priorityTriggerBpm, hardCritical=$priorityIsHardCritical, " +
                                "mode=$mode, batchSize=${recordsToEnqueue.size}, authParams=${thresholds.authoritativeParametersAvailable})",
                        )
                        val priorityMode = if (recordsToEnqueue.size > 1) "scheduled_batch" else "live"
                        scope.launch {
                            flushOutboundQueue(deliveryMode = priorityMode)
                        }
                    } else if (callbackReceivedAtUtcMs <= liveBpmStreamUntilUtcMs &&
                        (callbackReceivedAtUtcMs - lastLiveBpmPushedAtUtcMs) >= LIVE_BPM_PUSH_THROTTLE_MS
                    ) {
                        // HR-03: Natural 1 Hz SDK callback while Watch screen is interactive & Workout UI open ->
                        // push ephemeral UI-only BPM directly Watch -> Phone without Backend upload.
                        val fresh = latestValidHrSample
                        if (fresh != null) {
                            lastLiveBpmPushedAtUtcMs = callbackReceivedAtUtcMs
                            val livePayload = WearLiveBpmPayload(
                                patientHash = patientHash,
                                bpm = fresh.bpm,
                                measuredAtUtcMs = fresh.measuredAtUtcMs,
                                valid = true,
                                statusCode = fresh.statusCode,
                                activeSessionId = activeSession,
                                watchScreenInteractive = interactive,
                                emittedAtUtcMs = callbackReceivedAtUtcMs,
                            )
                            scope.launch { transporter.sendLiveBpm(livePayload) }
                        }
                    }
                }
            }
        }
    }

    // HR-03: Dedicated lightweight completion latch for ephemeral foreground UI `POLL_LIVE_BPM`
    // flushes so they NEVER touch `sdkFlushCoordinator` (no `recentTimedOut` pollution, no
    // off-cadence `flushOutboundQueue`, and no premature closure of a real scheduled `FLUSH_HR`).
    private val liveUiFlushLock = Any()
    private var liveUiFlushDeferred: kotlinx.coroutines.CompletableDeferred<Unit>? = null
    private var uncompletedLiveUiFlushes: Int = 0
    private var lastLiveUiFlushRequestedAtMs: Long = 0L

    override fun onHeartRateFlushCompleted(completedAtUtcMs: Long) {
        // FIFO on hrDispatcher guarantees EVERY preceding onHeartRateBatch enqueueRecords()
        // finishes BEFORE performPeriodicFlushCycle proceeds to flushOutboundQueue().
        scope.launch(hrDispatcher) {
            val handledAsLiveUi = synchronized(liveUiFlushLock) {
                val d = liveUiFlushDeferred
                if (d != null) {
                    liveUiFlushDeferred = null
                    if (uncompletedLiveUiFlushes > 0) {
                        uncompletedLiveUiFlushes -= 1
                    }
                    d.complete(Unit)
                    true
                } else if (uncompletedLiveUiFlushes > 0 &&
                    (completedAtUtcMs - lastLiveUiFlushRequestedAtMs) in 0L..15_000L
                ) {
                    // Late onFlushCompleted from a timed-out POLL_LIVE_BPM -> absorb cleanly so
                    // it NEVER prematurely completes a subsequent scheduled FLUSH_HR cycle.
                    uncompletedLiveUiFlushes -= 1
                    true
                } else {
                    if (uncompletedLiveUiFlushes > 0 &&
                        (completedAtUtcMs - lastLiveUiFlushRequestedAtMs) > 15_000L
                    ) {
                        uncompletedLiveUiFlushes = 0
                    }
                    false
                }
            }
            if (handledAsLiveUi) {
                return@launch
            }
            val signal = sdkFlushCoordinator.onFlushCompleted(completedAtUtcMs)
            if (signal.isLateCompletionAfterTimeout && queueStore.pendingRecordCount() > 0) {
                Log.i(
                    TAG,
                    "Late onFlushCompleted received (cycle=${signal.flushCycleId}); draining remaining records",
                )
                scope.launch {
                    flushOutboundQueue(
                        deliveryMode = "scheduled_batch",
                        scheduledFlushAtUtcMs = signal.scheduledAtUtcMs,
                        actualFlushAtUtcMs = signal.actualAtUtcMs,
                        flushCycleId = signal.flushCycleId,
                    )
                }
            }
        }
    }

    override fun onHeartRateTrackerStopped() {
        synchronized(liveUiFlushLock) {
            liveUiFlushDeferred?.complete(Unit)
            liveUiFlushDeferred = null
            uncompletedLiveUiFlushes = 0
            lastLiveUiFlushRequestedAtMs = 0L
        }
        sdkFlushCoordinator.onTrackerStopped()
    }

    override fun onSpO2Reading(reading: SpO2Reading) {
        if (!reading.isTerminal) return
        val interactive = isScreenInteractive()

        scope.launch {
            cancelSpO2FailsafeTimer()
            WearNotificationManager.dismissSpO2StillnessGuidance(appContext)
            val commandId: String?
            val shouldResumeHr: Boolean
            synchronized(resumeLock) {
                commandId = spo2ResumeCoordinator.activeSpO2CommandId
                shouldResumeHr = spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
            }

            val patientHash = queueStore.getBoundPatientHash().orEmpty()
            val ackStatus: String
            val ackDetail: String

            if (reading.isComplete && reading.spo2Percent != null) {
                val rec = WearTelemetryRecord(
                    recordId = WearTelemetryRecord.buildSpO2RecordId(
                        patientHash = patientHash,
                        measuredAtUtcMs = reading.timestampEpochMs,
                        spo2Percent = reading.spo2Percent,
                    ),
                    metricType = "spo2",
                    measuredAtUtcMs = reading.timestampEpochMs,
                    pulseBpm = reading.heartRateBpm,
                    spo2Percent = reading.spo2Percent,
                    unit = "%",
                    sensorStatusCode = reading.statusCode,
                    sensorQuality = reading.quality.name.lowercase(),
                    accuracyFlag = reading.accuracyFlag,
                    commandId = commandId,
                    screenInteractiveAtCapture = interactive,
                    watchModel = Build.MODEL.orEmpty(),
                    medicalCycleId = queueStore.getBoundCycleId(),
                )
                queueStore.enqueueRecord(rec)
                if (patientHash.isNotBlank()) {
                    runCatching {
                        uiHistoryStore.recordSpO2Sample(
                            patientHash = patientHash,
                            cycleId = queueStore.getBoundCycleId(),
                            measuredAtUtcMs = reading.timestampEpochMs,
                            spo2Percent = reading.spo2Percent,
                        )
                    }.onFailure { t ->
                        Log.w(TAG, "Isolated UI SpO2 history update error: ${t.message}")
                    }
                    _uiRuntimeState.update { cur ->
                        cur.copy(metricsRevision = cur.metricsRevision + 1L)
                    }
                }
                refreshTransportCounts()
                ackStatus = "completed"
                ackDetail = "SpO2 completed (${reading.statusLabel}, screen_interactive=$interactive)"
            } else {
                // Never fabricate SpO2 on motion (-4), low signal (-5), or timeout (-6)
                ackStatus = if (reading.statusCode == -6) "timeout" else "error"
                ackDetail = "SpO2 did not complete: ${reading.statusLabel} (screen_interactive=$interactive)"
            }

            // Guarantee HR automatic resumption ONLY when HR was active prior to SpO2
            // AND monitoring is still desired (never restart HR if STOP_HR_MONITORING ran during SpO2).
            if (shouldResumeHr && queueStore.isHrDesiredActive()) {
                Log.i(TAG, "SpO2 finished ($ackStatus); automatically resuming HR monitoring")
                sensorManager.startHeartRateTracking()
            } else if (!queueStore.isHrDesiredActive() &&
                !sensorManager.state.value.isHeartRateTracking &&
                _transportStatus.value.foregroundServiceRunning
            ) {
                runCatching { WearSensorForegroundService.stopMonitoring(appContext) }
            }

            if (!commandId.isNullOrBlank()) {
                transporter.sendCommandAck(
                    WearCommandAck(
                        commandId = commandId,
                        commandType = WearCommandType.MEASURE_SPO2.name,
                        patientHash = patientHash,
                        status = ackStatus,
                        detail = ackDetail,
                        hrActive = sensorManager.state.value.isHeartRateTracking,
                        spo2Active = sensorManager.state.value.isSpO2Measuring,
                        screenInteractive = interactive,
                        timestampUtcMs = System.currentTimeMillis(),
                    )
                )
            }
            flushOutboundQueue()
        }
    }

    override fun onSpO2TerminalError(error: SdkErrorInfo) {
        val interactive = isScreenInteractive()
        scope.launch {
            cancelSpO2FailsafeTimer()
            WearNotificationManager.dismissSpO2StillnessGuidance(appContext)
            val commandId: String?
            val shouldResumeHr: Boolean
            synchronized(resumeLock) {
                commandId = spo2ResumeCoordinator.activeSpO2CommandId
                shouldResumeHr = spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
            }

            if (shouldResumeHr && queueStore.isHrDesiredActive()) {
                Log.i(TAG, "SpO2 error (${error.code}); automatically resuming HR monitoring")
                sensorManager.startHeartRateTracking()
            } else if (!queueStore.isHrDesiredActive() &&
                !sensorManager.state.value.isHeartRateTracking &&
                _transportStatus.value.foregroundServiceRunning
            ) {
                runCatching { WearSensorForegroundService.stopMonitoring(appContext) }
            }

            if (!commandId.isNullOrBlank()) {
                val ackStatus = if (error.code.contains("PERMISSION")) "rejected_permission" else "error"
                transporter.sendCommandAck(
                    WearCommandAck(
                        commandId = commandId,
                        commandType = WearCommandType.MEASURE_SPO2.name,
                        patientHash = queueStore.getBoundPatientHash().orEmpty(),
                        status = ackStatus,
                        detail = "${error.code}: ${error.message} (screen_interactive=$interactive)",
                        hrActive = sensorManager.state.value.isHeartRateTracking,
                        spo2Active = sensorManager.state.value.isSpO2Measuring,
                        screenInteractive = interactive,
                        timestampUtcMs = System.currentTimeMillis(),
                    )
                )
            }
        }
    }

    fun handleIncomingCommandJson(
        rawJson: String,
        flushWakeLockLeaseId: Long = 0L,
        liveBpmWakeLockLeaseId: Long = 0L,
    ) {
        scope.launch {
            try {
                val cmd = WearCommand.fromJson(rawJson)
                if (cmd == null) {
                    Log.w(TAG, "Ignoring malformed WearCommand payload")
                    return@launch
                }
                handleIncomingCommand(cmd)
            } finally {
                if (flushWakeLockLeaseId > 0L) {
                    val heldMs = WearFlushWakeLockHandoff.releaseCommandLease(flushWakeLockLeaseId)
                    recordCompletedWakeLockHold(heldMs, WearFlushWakeLockHandoff.snapshot())
                }
                if (liveBpmWakeLockLeaseId > 0L) {
                    WearLiveBpmWakeLock.releaseLease(liveBpmWakeLockLeaseId)
                }
            }
        }
    }

    private fun readWatchBatteryPercent(): Int? {
        val bm = appContext.getSystemService(Context.BATTERY_SERVICE) as? BatteryManager ?: return null
        val pct = runCatching { bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) }.getOrDefault(-1)
        return pct.takeIf { it in 0..100 }
    }

    private data class DeferredFgsMonitoringStart(
        val cmd: WearCommand,
        val mode: String,
        val launchAttempt: Pair<Long, kotlinx.coroutines.CompletableDeferred<WearFgsStartResult>>,
        val interactive: Boolean,
    )

    suspend fun handleIncomingCommand(cmd: WearCommand) {
        // TECH-01A (R-B5b #3): Zero pre-mutex state mutations! Every command is validated strictly
        // inside commandMutex before touching fgsReadiness. SET_MONITORING_MODE awaits FGS readiness
        // OUTSIDE commandMutex so a valid STOP/RESET cancels it immediately without TOCTOU or 3s block,
        // while rejected/stale/expired STOP/RESET never mutates FGS readiness!
        val deferredStart = commandMutex.withLock {
            handleIncomingCommandLocked(cmd)
        }
        if (deferredStart != null) {
            val readiness = fgsReadiness.awaitReadiness(deferredStart.launchAttempt)
            commandMutex.withLock {
                finalizeDeferredMonitoringStartLocked(deferredStart, readiness)
            }
        }
    }

    private fun commandLaneFor(type: WearCommandType): String = when (type) {
        WearCommandType.START_HR_MONITORING,
        WearCommandType.STOP_HR_MONITORING,
        WearCommandType.SET_MONITORING_MODE,
        -> "mode"
        WearCommandType.MEASURE_SPO2,
        WearCommandType.CANCEL_SPO2,
        -> "spo2"
        WearCommandType.SHOW_WORKOUT_CONFIRMATION,
        WearCommandType.DISMISS_WORKOUT_CONFIRMATION,
        -> "workout_confirm"
        WearCommandType.FLUSH_HR,
        WearCommandType.PING_STATUS,
        WearCommandType.RESET_PATIENT_BINDING,
        -> "control"
        WearCommandType.POLL_LIVE_BPM,
        WearCommandType.STOP_LIVE_BPM,
        -> "live_ui"
    }

    private suspend fun handleIncomingCommandLocked(cmd: WearCommand): DeferredFgsMonitoringStart? {
        val nowMs = System.currentTimeMillis()
        val boundHash = queueStore.getBoundPatientHash()
        val lane = commandLaneFor(cmd.commandType)
        val validation = WearCommandGuard.evaluate(
            command = cmd,
            nowUtcMs = nowMs,
            boundPatientHash = boundHash,
            lastAppliedSeq = queueStore.getLastAppliedCommandSeq(lane),
            processedCommandIds = queueStore.getProcessedCommandIds(),
            boundAtUtcMs = queueStore.getBoundAtUtcMs(),
        )

        val interactive = isScreenInteractive()
        when (validation) {
            CommandValidationStatus.REJECT_DUPLICATE -> {
                Log.i(TAG, "Ignoring duplicate command ${cmd.commandId}")
                return null
            }
            CommandValidationStatus.REJECT_EXPIRED,
            CommandValidationStatus.REJECT_STALE_SEQ,
            CommandValidationStatus.REJECT_SUPERSEDED_BINDING -> {
                Log.w(TAG, "Rejecting stale/superseded command ${cmd.commandId} ($validation)")
                transporter.sendCommandAck(
                    WearCommandAck(
                        commandId = cmd.commandId,
                        commandType = cmd.commandType.name,
                        patientHash = cmd.patientHash,
                        status = if (validation == CommandValidationStatus.REJECT_SUPERSEDED_BINDING) {
                            "rejected_superseded_binding"
                        } else {
                            "rejected_stale"
                        },
                        detail = "Command rejected ($validation)",
                        hrActive = sensorManager.state.value.isHeartRateTracking,
                        spo2Active = sensorManager.state.value.isSpO2Measuring,
                        screenInteractive = interactive,
                        timestampUtcMs = nowMs,
                    )
                )
                return null
            }
            CommandValidationStatus.REJECT_PATIENT_MISMATCH -> {
                Log.w(TAG, "Rejecting cross-patient command ${cmd.commandId}")
                transporter.sendCommandAck(
                    WearCommandAck(
                        commandId = cmd.commandId,
                        commandType = cmd.commandType.name,
                        patientHash = cmd.patientHash,
                        status = "rejected_patient_mismatch",
                        detail = "Watch is bound to a different patient session",
                        hrActive = sensorManager.state.value.isHeartRateTracking,
                        spo2Active = sensorManager.state.value.isSpO2Measuring,
                        screenInteractive = interactive,
                        timestampUtcMs = nowMs,
                    )
                )
                return null
            }
            CommandValidationStatus.ACCEPT -> Unit
        }

        // Bind patient hash if unbound (or reset on RESET_PATIENT_BINDING)
        if (cmd.commandType == WearCommandType.RESET_PATIENT_BINDING) {
            cancelSpO2FailsafeTimer()
            cancelPendingWorkoutReplyAckTimer()
            cancelPendingWorkoutFinishAckTimer()
            WearNotificationManager.dismissSpO2StillnessGuidance(appContext)
            WearNotificationManager.dismissWorkoutConfirmation(appContext)
            WearNotificationManager.dismissActiveWorkoutNotification(appContext)
            clearActiveWorkoutConfirmation()
            uiHistoryStore.clearAll()
            transporter.deleteWorkoutFinishDataItem()
            _uiRuntimeState.value = WearUiRuntimeSnapshot(
                metricsRevision = _uiRuntimeState.value.metricsRevision + 1L,
            )
            synchronized(resumeLock) { spo2ResumeCoordinator.reset() }
            sdkFlushCoordinator.onTrackerStopped()
            synchronized(hrEmitLock) {
                lastPriorityFlushUtcMs = 0L
                pendingIbisSinceLastEmit.clear()
            }
            liveBpmStreamUntilUtcMs = 0L
            latestValidHrSample = null
            liveUiHardCriticalDetected = false
            synchronized(liveUiFlushLock) {
                liveUiFlushDeferred?.complete(Unit)
                liveUiFlushDeferred = null
                uncompletedLiveUiFlushes = 0
                lastLiveUiFlushRequestedAtMs = 0L
            }
            WearLiveBpmWakeLock.forceReleaseAll()
            val wasFgsRunning = fgsReadiness.isServiceRunning() || _transportStatus.value.foregroundServiceRunning
            val stopGen = fgsReadiness.onExplicitStopOrReset()
            dataClientBatchIds.clear()
            sensorManager.stopAllTrackers()
            WearSensorForegroundService.cancelScheduledFlushAlarmDirect(appContext)
            if (wasFgsRunning) {
                runCatching { WearSensorForegroundService.stopMonitoring(appContext, stopGeneration = stopGen) }
            }
            queueStore.clearAllPatientScopedState()
            latestSchedulerDiagnostics = WearSchedulerDiagnostics()
            _transportStatus.update {
                it.copy(
                    foregroundServiceRunning = false,
                    monitoringDegraded = false,
                    overflowCount = 0L,
                    gapFromUtcMs = null,
                    gapToUtcMs = null,
                    schedulerDiagnostics = latestSchedulerDiagnostics,
                    hrDesiredActive = false,
                    fgsRecoveryNeeded = false,
                )
            }
            if (cmd.patientHash.isNotBlank()) {
                queueStore.bindPatientHash(cmd.patientHash, boundAtUtcMs = cmd.issuedAtUtcMs.takeIf { it > 0L } ?: nowMs)
            }
            refreshDirectiveMemoryCache()
            queueStore.recordProcessedCommand(cmd.commandId, cmd.commandSeq)
            updateCommandSummary("RESET_PATIENT_BINDING")
            transporter.sendCommandAck(
                WearCommandAck(
                    commandId = cmd.commandId,
                    commandType = cmd.commandType.name,
                    patientHash = cmd.patientHash,
                    status = "applied",
                    detail = "Patient binding & watch telemetry queue reset",
                    hrActive = false,
                    spo2Active = false,
                    screenInteractive = interactive,
                    timestampUtcMs = System.currentTimeMillis(),
                )
            )
            return null
        }

        if (boundHash.isNullOrBlank() && cmd.patientHash.isNotBlank()) {
            queueStore.bindPatientHash(cmd.patientHash, boundAtUtcMs = cmd.issuedAtUtcMs.takeIf { it > 0L } ?: nowMs)
            cachedBoundPatientHash = cmd.patientHash.trim()
        }
        queueStore.recordProcessedCommand(cmd.commandId, cmd.commandSeq, lane)

        // Ensure SDK is connected before executing sensor commands (wait briefly up to 4s).
        // HR-03: POLL_LIVE_BPM is strictly non-blocking and MUST NOT trigger SDK reconnect/4s wait
        // inside commandMutex (which would block FLUSH_HR, SET_MONITORING_MODE, or STOP_LIVE_BPM).
        val requiresSdk = cmd.commandType !in setOf(
            WearCommandType.PING_STATUS,
            WearCommandType.SHOW_WORKOUT_CONFIRMATION,
            WearCommandType.DISMISS_WORKOUT_CONFIRMATION,
            WearCommandType.POLL_LIVE_BPM,
            WearCommandType.STOP_LIVE_BPM,
        )
        if (requiresSdk &&
            sensorManager.state.value.connectionState != SdkConnectionState.CONNECTED
        ) {
            ensureSdkConnected()
            var waited = 0
            while (waited < 4000 && sensorManager.state.value.connectionState != SdkConnectionState.CONNECTED) {
                delay(200)
                waited += 200
            }
        }

        val (ackStatus, ackDetail) = when (cmd.commandType) {
            WearCommandType.START_HR_MONITORING -> {
                // HR-03A §3: Direct un-authorized START_HR_MONITORING is disabled; continuous HR
                // monitoring may ONLY be started via authoritative Backend SET_MONITORING_MODE.
                Log.w(TAG, "Rejected direct START_HR_MONITORING (${cmd.commandId}); awaiting authoritative SET_MONITORING_MODE")
                "rejected_unauthorized" to "Direct START_HR_MONITORING is disabled; use authoritative Backend SET_MONITORING_MODE"
            }
            WearCommandType.STOP_HR_MONITORING -> {
                liveBpmStreamUntilUtcMs = 0L
                latestValidHrSample = null
                // TASK C (#3): Removed unmatched WearLiveBpmWakeLock.release() — every POLL_LIVE_BPM
                // already releases strictly its own tokenized lease in handleIncomingCommandJson's finally.
                // R-B5c (#4): Capture wasFgsRunning before onExplicitStopOrReset() clears serviceRunning=false,
                // and pass stopGeneration to fence the async ACTION_STOP_MONITORING Intent.
                val wasFgsRunning = fgsReadiness.isServiceRunning() || _transportStatus.value.foregroundServiceRunning
                val stopGen = fgsReadiness.onExplicitStopOrReset()
                queueStore.setHrDesiredActive(false)
                _transportStatus.update {
                    it.copy(
                        foregroundServiceRunning = if (!sensorManager.state.value.isSpO2Measuring) false else it.foregroundServiceRunning,
                        hrDesiredActive = false,
                        fgsRecoveryNeeded = false,
                    )
                }
                WearSensorForegroundService.cancelScheduledFlushAlarmDirect(appContext)
                synchronized(resumeLock) {
                    spo2ResumeCoordinator.cancelPendingHrResume()
                }
                sensorManager.stopHeartRateTracking()
                // Flush any remaining records belonging to the ending cycle BEFORE updating bound_cycle_id.
                flushOutboundQueue()
                val nextCycleId = cmd.extraPayload?.optNonNullString("cycle_id")
                val prevCycleId = queueStore.getBoundCycleId()
                queueStore.setBoundCycleId(nextCycleId)
                cancelPendingWorkoutFinishAckTimer()
                uiHistoryStore.clearActiveWorkoutSession()
                if (nextCycleId != prevCycleId) {
                    uiHistoryStore.onCycleChanged(nextCycleId)
                }
                WearNotificationManager.dismissActiveWorkoutNotification(appContext)
                _uiRuntimeState.update { cur ->
                    cur.copy(
                        metricsRevision = cur.metricsRevision + 1L,
                        latestValidHr = null,
                        activeWorkoutSession = null,
                        workoutFinishInFlightSessionId = null,
                        workoutFinishDeferredSessionId = null,
                    )
                }
                if (!sensorManager.state.value.isSpO2Measuring && wasFgsRunning) {
                    runCatching { WearSensorForegroundService.stopMonitoring(appContext, stopGeneration = stopGen) }
                }
                "applied" to "HR Continuous stopped"
            }
            WearCommandType.FLUSH_HR -> {
                val flushNowMs = System.currentTimeMillis()
                val extra = cmd.extraPayload
                val scheduledAtUtcMs = extra?.optLong("scheduled_at_utc_ms", 0L)?.takeIf { it > 0L }
                val triggerSource = extra?.optNonNullString("phone_trigger_source") ?: "command_flush_hr"
                val isPhoneDriven = triggerSource.startsWith("phone_datalayer")
                if (isPhoneDriven) {
                    // Single-owner guarantee: confirm Phone drives periodic flush and reset
                    // Watch's non-competing >=15m disconnect safety watchdog.
                    queueStore.setFlushSchedulerOwner("phone_datalayer")
                    if (_transportStatus.value.foregroundServiceRunning) {
                        runCatching { WearSensorForegroundService.rescheduleFlush(appContext) }
                    }
                }
                val effCanExact = if (isPhoneDriven) {
                    extra?.optBoolean("phone_can_schedule_exact_alarms", false) ?: false
                } else {
                    latestSchedulerDiagnostics.canScheduleExactAlarms
                }
                val effIgnoringBattery = if (isPhoneDriven) {
                    extra?.optBoolean("phone_ignoring_battery_optimizations", false) ?: false
                } else {
                    latestSchedulerDiagnostics.ignoringBatteryOptimizations
                }
                val schedulerDelayMs = scheduledAtUtcMs?.let { (flushNowMs - it).coerceAtLeast(0L) }
                val batteryPct = readWatchBatteryPercent() ?: latestSchedulerDiagnostics.watchBatteryPct
                val wlSnap = WearFlushWakeLockHandoff.snapshot()
                val schedDiag = WearSchedulerReliabilityPolicy.evaluate(
                    triggerSource = triggerSource,
                    plannedCadenceSeconds = queueStore.getFlushCadenceSeconds(),
                    canScheduleExactAlarms = effCanExact,
                    ignoringBatteryOptimizations = effIgnoringBattery,
                    screenInteractiveAtTrigger = interactive,
                    schedulerDelayMs = schedulerDelayMs,
                    previousConsecutiveDelayed = latestSchedulerDiagnostics.consecutiveDelayedCycles,
                    lastWakeLockHeldMs = wlSnap.lastHeldMs,
                    cumulativeWakeLockHeldMs = wlSnap.cumulativeHeldMs,
                    wakeLockAcquisitions = wlSnap.acquisitions,
                    watchBatteryPct = batteryPct,
                )
                latestSchedulerDiagnostics = schedDiag
                _transportStatus.update {
                    it.copy(
                        monitoringDegraded = queueStore.getDegradationState().monitoringDegraded || schedDiag.schedulerDegraded,
                        schedulerDiagnostics = schedDiag,
                    )
                }
                val outcome = performSdkFlushAndDeliver(
                    scheduledAtUtcMs = scheduledAtUtcMs,
                    actualAtUtcMs = flushNowMs,
                    schedulerDiagnostics = schedDiag,
                )
                if (outcome?.flushAccepted == true) {
                    "applied" to "HR buffer flushed (source=$triggerSource, delayMs=$schedulerDelayMs, cycle=${outcome.flushCycleId}, callbacks=${outcome.callbackCount}, valid=${outcome.sdkValidCount}, completed=${outcome.completedBySdk})"
                } else {
                    "error" to (sensorManager.state.value.lastFlushStatus ?: "HR tracker inactive")
                }
            }
            WearCommandType.MEASURE_SPO2 -> {
                val hrWasActive = sensorManager.state.value.isHeartRateTracking || queueStore.isHrDesiredActive()
                synchronized(resumeLock) {
                    spo2ResumeCoordinator.onSpO2Requested(hrWasActive = hrWasActive, commandId = cmd.commandId)
                }
                val started = sensorManager.startSpO2Measurement()
                if (started) {
                    WearNotificationManager.showSpO2StillnessGuidance(
                        appContext,
                        message = "Measuring SpO2 — keep your wrist still (~30s)",
                    )
                    startSpO2FailsafeTimer(cmd.commandId)
                    "accepted_in_progress" to
                        "SpO2 on-demand started (~30s, screen_interactive=$interactive, hr_auto_resume=$hrWasActive)"
                } else {
                    val shouldResume = synchronized(resumeLock) {
                        spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
                    }
                    if (shouldResume && queueStore.isHrDesiredActive()) {
                        sensorManager.startHeartRateTracking()
                    }
                    val err = sensorManager.state.value.lastError
                    val st = when (err?.code) {
                        "PERMISSION_MISSING" -> "rejected_permission"
                        "UNSUPPORTED_TRACKER" -> "rejected_unsupported"
                        else -> "error"
                    }
                    st to (err?.message ?: "Unable to start SpO2 measurement")
                }
            }
            WearCommandType.CANCEL_SPO2 -> {
                cancelSpO2FailsafeTimer()
                WearNotificationManager.dismissSpO2StillnessGuidance(appContext)
                sensorManager.stopSpO2Measurement()
                val shouldResume = synchronized(resumeLock) {
                    spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
                }
                if (shouldResume && queueStore.isHrDesiredActive()) {
                    sensorManager.startHeartRateTracking()
                } else if (!queueStore.isHrDesiredActive() &&
                    !sensorManager.state.value.isHeartRateTracking &&
                    (fgsReadiness.isServiceRunning() || _transportStatus.value.foregroundServiceRunning)
                ) {
                    val stopGen = fgsReadiness.onExplicitStopOrReset()
                    _transportStatus.update { it.copy(foregroundServiceRunning = false) }
                    runCatching { WearSensorForegroundService.stopMonitoring(appContext, stopGeneration = stopGen) }
                }
                "cancelled" to "SpO2 cancelled; HR resumed=${sensorManager.state.value.isHeartRateTracking}"
            }
            WearCommandType.SET_MONITORING_MODE -> {
                val extra = cmd.extraPayload
                val mode = extra?.optString("monitoring_mode", "normal")?.trim()?.lowercase()
                    ?.ifBlank { "normal" } ?: "normal"
                val activeSession = extra?.optNonNullString("active_session_id")
                val medicalCycleId = extra?.optNonNullString("cycle_id")
                val flushOwner = extra?.optNonNullString("flush_scheduler_owner")
                if (cmd.patientHash.isNotBlank()) {
                    val patientChanged = queueStore.bindPatientHash(
                        cmd.patientHash,
                        boundAtUtcMs = cmd.issuedAtUtcMs.takeIf { it > 0L } ?: nowMs,
                    )
                    if (patientChanged) {
                        uiHistoryStore.clearAll()
                        WearNotificationManager.dismissActiveWorkoutNotification(appContext)
                    }
                    cachedBoundPatientHash = cmd.patientHash.trim()
                }
                if (!medicalCycleId.isNullOrBlank()) {
                    queueStore.setBoundCycleId(medicalCycleId)
                    uiHistoryStore.onCycleChanged(medicalCycleId)
                }
                if (!flushOwner.isNullOrBlank()) {
                    queueStore.setFlushSchedulerOwner(flushOwner)
                }
                val parsedThresholds = WearObservationThresholds.fromJson(
                    extra?.optJSONObject("observation_thresholds")
                )
                queueStore.setMonitoringMode(
                    mode = mode,
                    cadenceSeconds = cmd.cadenceSeconds,
                    thresholds = parsedThresholds,
                    activeSessionId = activeSession,
                )
                syncWorkoutUiStateFromDirective(
                    mode = mode,
                    activeSessionId = activeSession,
                    patientHash = queueStore.getBoundPatientHash().orEmpty(),
                    cycleId = queueStore.getBoundCycleId(),
                    extraPayload = extra,
                    nowUtcMs = nowMs,
                )
                applySyncedSpO2FromExtraPayload(
                    extraPayload = extra,
                    patientHash = queueStore.getBoundPatientHash().orEmpty(),
                    boundCycleId = queueStore.getBoundCycleId(),
                )
                queueStore.setHrDesiredActive(true, cmd.cadenceSeconds)
                refreshDirectiveMemoryCache()
                var fgsReady = fgsReadiness.isServiceRunning() && _transportStatus.value.foregroundServiceRunning
                var fgsStartNote = ""
                if (!fgsReady) {
                    // B-5 / R-B5b (#3) / R-B5c: Never treat async startForegroundService() return as proof
                    // of FGS readiness! Pass launchGeneration & expectedCycleId and await actual
                    // startForeground(HEALTH) confirmation OUTSIDE commandMutex so valid STOP/RESET cancels
                    // immediately while rejected/stale commands never touch fgsReadiness!
                    val launchAttempt = fgsReadiness.beginLaunchAttempt()
                    val syncStart = runCatching {
                        WearSensorForegroundService.startMonitoring(
                            context = appContext,
                            autoStartHr = true,
                            launchGeneration = launchAttempt.first,
                            expectedCycleId = queueStore.getBoundCycleId(),
                        )
                    }
                    if (syncStart.isFailure) {
                        val reason = syncStart.exceptionOrNull()?.javaClass?.simpleName ?: "fgs_restricted"
                        fgsReadiness.onServiceStartFailed(reason, expectedGeneration = launchAttempt.first)
                        fgsStartNote = ", fgs_start_blocked=$reason"
                        Log.w(TAG, "SET_MONITORING_MODE sync startForegroundService blocked ($reason); deferring non-FGS HR start")
                    } else {
                        return DeferredFgsMonitoringStart(
                            cmd = cmd,
                            mode = mode,
                            launchAttempt = launchAttempt,
                            interactive = interactive,
                        )
                    }
                } else {
                    // HR-02 §5: Reschedule Doze-resilient AlarmManager flush immediately on cadence change
                    runCatching { WearSensorForegroundService.rescheduleFlush(appContext) }
                }
                if (!fgsReady) {
                    // HR-03A (MEDIUM-1 / Android 15-16 targetSdk=36): Never start continuous Samsung HR
                    // tracking outside an active health FGS. Preserve hr_desired_active=true AND persist
                    // fgsRecoveryNeeded=true so MainActivity or next eligible launch recovers without deadlock.
                    val blockedReason = fgsStartNote.removePrefix(", fgs_start_blocked=").ifBlank { "fgs_restricted" }
                    queueStore.setFgsRecoveryNeeded(true, blockedReason)
                    _transportStatus.update {
                        it.copy(
                            boundPatientHash = queueStore.getBoundPatientHash(),
                            hrDesiredActive = true,
                            fgsRecoveryNeeded = true,
                        )
                    }
                    "fgs_start_blocked" to "Monitoring mode=$mode deferred (cadence=${cmd.cadenceSeconds}s$fgsStartNote)"
                } else {
                    queueStore.setFgsRecoveryNeeded(false)
                    _transportStatus.update {
                        it.copy(
                            boundPatientHash = queueStore.getBoundPatientHash(),
                            hrDesiredActive = true,
                            fgsRecoveryNeeded = false,
                        )
                    }
                    var hrReady = sensorManager.state.value.isHeartRateTracking || sensorManager.state.value.isSpO2Measuring
                    if (!hrReady) {
                        hrReady = sensorManager.startHeartRateTracking()
                    }
                    if (hrReady) {
                        "applied" to "Monitoring mode=$mode, cadence=${cmd.cadenceSeconds}s, hr=${sensorManager.state.value.isHeartRateTracking}$fgsStartNote"
                    } else {
                        val err = sensorManager.state.value.lastError
                        val st = when (err?.code) {
                            "PERMISSION_MISSING" -> "rejected_permission"
                            "UNSUPPORTED_TRACKER" -> "rejected_unsupported"
                            else -> "error"
                        }
                        st to ((err?.message ?: "Unable to start HR tracking for mode=$mode") + " (cadence=${cmd.cadenceSeconds}s$fgsStartNote)")
                    }
                }
            }
            WearCommandType.SHOW_WORKOUT_CONFIRMATION -> {
                val req = WearWorkoutConfirmationRequest.fromExtra(cmd.extraPayload)
                if (req == null) {
                    "error" to "Malformed SHOW_WORKOUT_CONFIRMATION payload"
                } else if (System.currentTimeMillis() > req.expiresAtUtcMs) {
                    "rejected_stale" to "Workout confirmation ${req.requestId} already expired"
                } else if (queueStore.isWorkoutRequestHandled(req.requestId)) {
                    "applied" to "Workout confirmation ${req.requestId} already resolved"
                } else {
                    cancelPendingWorkoutReplyAckTimer()
                    val shown = WearNotificationManager.showWorkoutConfirmation(appContext, req)
                    if (shown) {
                        _transportStatus.update {
                            it.copy(
                                phoneReachable = true,
                                phoneReachabilityKnown = true,
                                activeWorkoutConfirmation = req,
                                workoutReplyInFlightRequestId = null,
                            )
                        }
                        "applied" to "Wear OS workout confirmation displayed (${req.requestId}, pulse=${req.triggerPulse})"
                    } else {
                        "rejected_permission" to "POST_NOTIFICATIONS missing on Watch for ${req.requestId}"
                    }
                }
            }
            WearCommandType.DISMISS_WORKOUT_CONFIRMATION -> {
                val reqId = cmd.extraPayload?.optString("request_id", "")?.trim().orEmpty()
                val resolution = cmd.extraPayload?.optString("resolution", "dismissed")?.trim().orEmpty()
                if (reqId.isNotEmpty()) {
                    queueStore.markWorkoutRequestHandled(reqId)
                }
                cancelPendingWorkoutReplyAckTimer(onlyIfRequestId = reqId.ifBlank { null })
                clearActiveWorkoutConfirmation(onlyIfRequestId = reqId.ifBlank { null })
                WearNotificationManager.dismissWorkoutConfirmation(
                    appContext,
                    onlyIfRequestId = reqId.ifBlank { null },
                )
                "applied" to "Dismissed workout confirmation ($reqId, resolution=$resolution)"
            }
            WearCommandType.PING_STATUS -> {
                applySyncedSpO2FromExtraPayload(
                    extraPayload = cmd.extraPayload,
                    patientHash = queueStore.getBoundPatientHash().orEmpty(),
                    boundCycleId = queueStore.getBoundCycleId(),
                )
                ensureSdkConnected()
                flushOutboundQueue()
                val snap = sensorManager.state.value
                val deg = queueStore.getDegradationState()
                val cnt = queueStore.getPipelineCounters()
                val sd = latestSchedulerDiagnostics
                "applied" to "sdk=${snap.connectionState.name}, fgs=${_transportStatus.value.foregroundServiceRunning}, " +
                    "mode=${queueStore.getMonitoringMode()}, cadence=${queueStore.getFlushCadenceSeconds()}s, " +
                    "hr=${snap.isHeartRateTracking}, spo2=${snap.isSpO2Measuring}, " +
                    "pending=${queueStore.pendingRecordCount()}, degraded=${deg.monitoringDegraded || sd.schedulerDegraded}, " +
                    "exactAlarm=${sd.canScheduleExactAlarms}, ignoreBatOpt=${sd.ignoringBatteryOptimizations}, " +
                    "batPct=${sd.watchBatteryPct}, wlMs=${sd.cumulativeWakeLockHeldMs}, " +
                    "overflow=${cnt.overflowCount}, acked=${cnt.acknowledgedCount}, screen_interactive=$interactive"
            }
            WearCommandType.POLL_LIVE_BPM -> {
                val pollNowMs = System.currentTimeMillis()
                liveBpmStreamUntilUtcMs = pollNowMs + LIVE_BPM_STREAM_LEASE_MS
                val activeSession = sanitizeNullableField(cachedActiveSessionId)
                val patientHash = queueStore.getBoundPatientHash().orEmpty()
                val livePayload = performLiveUiBpmSample(
                    nowMs = pollNowMs,
                    patientHash = patientHash,
                    activeSessionId = activeSession,
                    watchScreenInteractive = interactive,
                )
                transporter.sendLiveBpm(livePayload)
                return null
            }
            WearCommandType.STOP_LIVE_BPM -> {
                liveBpmStreamUntilUtcMs = 0L
                return null
            }
            WearCommandType.RESET_PATIENT_BINDING -> "applied" to "Reset"
        }

        updateCommandSummary("${cmd.commandType.name} -> $ackStatus")
        transporter.sendCommandAck(
            WearCommandAck(
                commandId = cmd.commandId,
                commandType = cmd.commandType.name,
                patientHash = queueStore.getBoundPatientHash().orEmpty(),
                status = ackStatus,
                detail = ackDetail,
                hrActive = sensorManager.state.value.isHeartRateTracking,
                spo2Active = sensorManager.state.value.isSpO2Measuring,
                screenInteractive = interactive,
                timestampUtcMs = System.currentTimeMillis(),
            )
        )
        return null
    }

    private suspend fun finalizeDeferredMonitoringStartLocked(
        deferred: DeferredFgsMonitoringStart,
        readiness: WearFgsStartResult,
    ) {
        val cmd = deferred.cmd
        val mode = deferred.mode
        val launchGen = deferred.launchAttempt.first
        val stillDesired = queueStore.isHrDesiredActive() && !queueStore.getBoundPatientHash().isNullOrBlank()
        val fgsRunningNow = fgsReadiness.isServiceRunning() && _transportStatus.value.foregroundServiceRunning

        val (ackStatus, ackDetail) = when {
            readiness == WearFgsStartResult.CancelledByStopOrReset || !stillDesired -> {
                // R-B5b (#3): Valid STOP/RESET superseded this launch — NEVER arm fgsRecoveryNeeded or start HR!
                "fgs_start_blocked" to "Monitoring mode=$mode cancelled by stop/reset (cadence=${cmd.cadenceSeconds}s, fgs_start_blocked=fgs_launch_cancelled)"
            }
            (readiness == WearFgsStartResult.Ready && fgsRunningNow && fgsReadiness.currentGeneration() == launchGen) ||
                (readiness == WearFgsStartResult.SupersededByNewLaunch && fgsRunningNow) -> {
                queueStore.setFgsRecoveryNeeded(false)
                _transportStatus.update {
                    it.copy(
                        boundPatientHash = queueStore.getBoundPatientHash(),
                        hrDesiredActive = true,
                        fgsRecoveryNeeded = false,
                    )
                }
                var hrReady = sensorManager.state.value.isHeartRateTracking || sensorManager.state.value.isSpO2Measuring
                if (!hrReady) {
                    hrReady = sensorManager.startHeartRateTracking()
                }
                if (hrReady) {
                    "applied" to "Monitoring mode=$mode, cadence=${cmd.cadenceSeconds}s, hr=${sensorManager.state.value.isHeartRateTracking}"
                } else {
                    val err = sensorManager.state.value.lastError
                    val st = when (err?.code) {
                        "PERMISSION_MISSING" -> "rejected_permission"
                        "UNSUPPORTED_TRACKER" -> "rejected_unsupported"
                        else -> "error"
                    }
                    st to ((err?.message ?: "Unable to start HR tracking for mode=$mode") + " (cadence=${cmd.cadenceSeconds}s)")
                }
            }
            readiness == WearFgsStartResult.SupersededByNewLaunch -> {
                // R-B5b (#3): Superseded by another valid launch (e.g. MainActivity.onResume()).
                // If that superseding launch is no longer pending and FGS is still not running, arm recovery!
                if (!fgsReadiness.hasPendingLaunch()) {
                    queueStore.setFgsRecoveryNeeded(true, "fgs_launch_superseded")
                    _transportStatus.update {
                        it.copy(
                            boundPatientHash = queueStore.getBoundPatientHash(),
                            hrDesiredActive = true,
                            fgsRecoveryNeeded = true,
                        )
                    }
                }
                "fgs_start_blocked" to "Monitoring mode=$mode deferred (cadence=${cmd.cadenceSeconds}s, fgs_start_blocked=fgs_launch_superseded)"
            }
            else -> {
                val blockedReason = when (readiness) {
                    is WearFgsStartResult.Failed -> readiness.reason
                    WearFgsStartResult.TimedOut -> "fgs_readiness_timeout"
                    WearFgsStartResult.ServiceStopped -> "fgs_service_stopped"
                    else -> "fgs_restricted"
                }
                if (!fgsRunningNow && !fgsReadiness.hasPendingLaunch()) {
                    queueStore.setFgsRecoveryNeeded(true, blockedReason)
                    _transportStatus.update {
                        it.copy(
                            boundPatientHash = queueStore.getBoundPatientHash(),
                            hrDesiredActive = true,
                            fgsRecoveryNeeded = true,
                        )
                    }
                }
                Log.w(TAG, "SET_MONITORING_MODE deferred after FGS readiness wait ($blockedReason)")
                "fgs_start_blocked" to "Monitoring mode=$mode deferred (cadence=${cmd.cadenceSeconds}s, fgs_start_blocked=$blockedReason)"
            }
        }

        updateCommandSummary("${cmd.commandType.name} -> $ackStatus")
        transporter.sendCommandAck(
            WearCommandAck(
                commandId = cmd.commandId,
                commandType = cmd.commandType.name,
                patientHash = queueStore.getBoundPatientHash().orEmpty(),
                status = ackStatus,
                detail = ackDetail,
                hrActive = sensorManager.state.value.isHeartRateTracking,
                spo2Active = sensorManager.state.value.isSpO2Measuring,
                screenInteractive = deferred.interactive,
                timestampUtcMs = System.currentTimeMillis(),
            )
        )
    }

    /**
     * Local UI SpO2 start also participates in automatic HR resume!
     */
    fun startSpO2FromLocalUi(): Boolean {
        val hrWasActive = sensorManager.state.value.isHeartRateTracking || queueStore.isHrDesiredActive()
        synchronized(resumeLock) {
            spo2ResumeCoordinator.onSpO2Requested(hrWasActive = hrWasActive, commandId = null)
        }
        val started = sensorManager.startSpO2Measurement()
        if (started) {
            startSpO2FailsafeTimer(null)
        } else {
            val shouldResume = synchronized(resumeLock) {
                spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
            }
            if (shouldResume && queueStore.isHrDesiredActive()) {
                sensorManager.startHeartRateTracking()
            }
        }
        return started
    }

    fun stopSpO2FromLocalUi() {
        cancelSpO2FailsafeTimer()
        sensorManager.stopSpO2Measurement()
        val shouldResume = synchronized(resumeLock) {
            spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
        }
        if (shouldResume && queueStore.isHrDesiredActive()) {
            sensorManager.startHeartRateTracking()
        } else if (!queueStore.isHrDesiredActive() &&
            !sensorManager.state.value.isHeartRateTracking &&
            _transportStatus.value.foregroundServiceRunning
        ) {
            runCatching { WearSensorForegroundService.stopMonitoring(appContext) }
        }
    }

    fun handleWearWorkoutConfirmationTap(
        requestId: String,
        episodeId: String,
        isWorkout: Boolean,
        expiresAtUtcMs: Long,
        emergencyChatId: String?,
        onFinished: () -> Unit,
    ) {
        scope.launch {
            try {
                val nowMs = System.currentTimeMillis()
                if (expiresAtUtcMs > 0L && nowMs > expiresAtUtcMs) {
                    clearActiveWorkoutConfirmation(onlyIfRequestId = requestId)
                    WearNotificationManager.updateWorkoutConfirmationStatus(
                        appContext,
                        title = "Request expired",
                        text = "This activity check expired. Check AEGIS on your phone.",
                        ongoing = false,
                    )
                    return@launch
                }
                if (queueStore.isWorkoutRequestHandled(requestId)) {
                    clearActiveWorkoutConfirmation(onlyIfRequestId = requestId)
                    WearNotificationManager.dismissWorkoutConfirmation(
                        appContext,
                        onlyIfRequestId = requestId,
                    )
                    return@launch
                }
                _transportStatus.update { it.copy(workoutReplyInFlightRequestId = requestId) }
                WearNotificationManager.updateWorkoutConfirmationStatus(
                    appContext,
                    title = if (isWorkout) "Sending YES..." else "Sending NO...",
                    text = if (isWorkout) {
                        "Confirming workout with AEGIS on phone..."
                    } else {
                        "Sending response to AEGIS on phone..."
                    },
                    ongoing = true,
                )

                val reply = WearWorkoutConfirmationReply(
                    requestId = requestId,
                    episodeId = episodeId,
                    isWorkout = isWorkout,
                    patientHash = queueStore.getBoundPatientHash().orEmpty(),
                    answeredAtUtcMs = nowMs,
                    expiresAtUtcMs = expiresAtUtcMs,
                    surface = "wear_notification",
                )
                val sendRes = transporter.sendWorkoutConfirmationReply(reply)
                if (sendRes.acceptedByTransport) {
                    queueStore.markWorkoutRequestHandled(requestId)
                }

                // Step 2: NEVER optimistically launch ATHENA chat on phone before Phone/Backend confirms
                // (avoids opening chat on conflict/expired replies and ensures authoritative emergency_chat_id).
                if (sendRes.sentViaMessage) {
                    markPhoneReachable(true)
                    startPendingWorkoutReplyAckTimer(requestId)
                } else {
                    _transportStatus.update { status ->
                        status.copy(
                            phoneReachable = false,
                            phoneReachabilityKnown = true,
                            workoutReplyInFlightRequestId = if (status.workoutReplyInFlightRequestId == requestId) {
                                null
                            } else {
                                status.workoutReplyInFlightRequestId
                            },
                        )
                    }
                    // Never leave a stuck ongoing=true notification when Phone is unreachable!
                    WearNotificationManager.updateWorkoutConfirmationStatus(
                        appContext,
                        title = if (sendRes.queuedViaDataClient) "Phone unreachable (queued)" else "Delivery failed",
                        text = if (sendRes.queuedViaDataClient) {
                            "Phone is offline. Your reply is queued for reconnect, or respond on your phone."
                        } else {
                            "Unable to send reply. Please respond in AEGIS on your phone."
                        },
                        ongoing = false,
                    )
                }
                updateCommandSummary("WORKOUT_REPLY(${if (isWorkout) "YES" else "NO"}) msg=${sendRes.sentViaMessage} data=${sendRes.queuedViaDataClient}")
            } finally {
                onFinished()
            }
        }
    }

    fun handleWorkoutReplyAckJson(rawJson: String) {
        scope.launch {
            try {
                val obj = JSONObject(rawJson)
                val reqId = obj.optString("request_id", "").trim()
                val status = obj.optString("status", "").trim()
                val detail = obj.optString("detail", "").trim()
                val ackEpisodeId = obj.optString("episode_id", "").trim()
                val ackEmergencyChatId = obj.optNonNullString("emergency_chat_id")
                cancelPendingWorkoutReplyAckTimer(onlyIfRequestId = reqId.ifBlank { null })
                markPhoneReachable(true)
                if (reqId.isNotEmpty()) {
                    queueStore.markWorkoutRequestHandled(reqId)
                }
                when (status) {
                    "confirmed_yes" -> {
                        // Step 2: Confirmed YES closes the confirmation notification cleanly without re-posting 4201.
                        clearActiveWorkoutConfirmation(onlyIfRequestId = reqId.ifBlank { null })
                        WearNotificationManager.dismissWorkoutConfirmation(
                            appContext,
                            onlyIfRequestId = reqId.ifBlank { null },
                        )
                    }
                    "confirmed_no" -> {
                        // Step 2: Dismiss confirmation notification and request Open-on-Phone ONLY after
                        // Phone/Backend confirmed NO and provided the authoritative emergency_chat_id.
                        clearActiveWorkoutConfirmation(onlyIfRequestId = reqId.ifBlank { null })
                        WearNotificationManager.dismissWorkoutConfirmation(
                            appContext,
                            onlyIfRequestId = reqId.ifBlank { null },
                        )
                        withTimeoutOrNull(4_000L) {
                            WearNotificationManager.openAthenaChatOnPhone(
                                context = appContext,
                                emergencyChatId = ackEmergencyChatId,
                                episodeId = ackEpisodeId,
                                requestId = reqId,
                            )
                        }
                    }
                    "conflict_dismissed", "expired", "rejected" -> {
                        // Already resolved on another surface, expired, or rejected by server:
                        // dismiss cleanly without opening ATHENA chat.
                        clearActiveWorkoutConfirmation(onlyIfRequestId = reqId.ifBlank { null })
                        WearNotificationManager.dismissWorkoutConfirmation(
                            appContext,
                            onlyIfRequestId = reqId.ifBlank { null },
                        )
                    }
                    else -> {
                        _transportStatus.update { cur ->
                            if (reqId.isBlank() || cur.workoutReplyInFlightRequestId == reqId) {
                                cur.copy(workoutReplyInFlightRequestId = null)
                            } else {
                                cur
                            }
                        }
                        WearNotificationManager.updateWorkoutConfirmationStatus(
                            appContext,
                            title = "Check phone",
                            text = detail.ifBlank { "Unable to deliver answer; please respond on phone." },
                            ongoing = false,
                            onlyIfRequestId = reqId.ifBlank { null },
                        )
                    }
                }
            } catch (t: Throwable) {
                Log.w(TAG, "Malformed workout reply ACK: ${t.message}")
            }
        }
    }

    /**
     * WEAR-UI-01 SpO2 Addendum: Applies the latest valid SpO2 reading already synced on Phone
     * via existing hourly Samsung Health / Health Connect sync (UI display only; never triggers
     * sensor measurements or touches Mode 2 forced SpO2).
     */
    private fun applySyncedSpO2FromExtraPayload(
        extraPayload: JSONObject?,
        patientHash: String,
        boundCycleId: String?,
    ) {
        val spo2Obj = extraPayload?.optJSONObject("latest_synced_spo2") ?: return
        if (patientHash.isBlank()) return
        val pct = spo2Obj.optInt("spo2_percent", -1)
        val measuredAtMs = spo2Obj.optLong("measured_at_utc_ms", 0L)
        if (pct !in 50..100 || measuredAtMs <= 0L) return
        val payloadCycle = sanitizeNullableField(spo2Obj.optString("cycle_id", ""))
        val cleanBoundCycle = sanitizeNullableField(boundCycleId)
        if (payloadCycle != null && cleanBoundCycle != null && payloadCycle != cleanBoundCycle) {
            return
        }
        val effectiveCycle = cleanBoundCycle ?: payloadCycle
        val updated = runCatching {
            uiHistoryStore.recordSpO2Sample(
                patientHash = patientHash,
                cycleId = effectiveCycle,
                measuredAtUtcMs = measuredAtMs,
                spo2Percent = pct,
            )
        }.getOrDefault(false)
        if (updated) {
            _uiRuntimeState.update { cur ->
                cur.copy(metricsRevision = cur.metricsRevision + 1L)
            }
        }
    }

    private suspend fun syncWorkoutUiStateFromDirective(
        mode: String,
        activeSessionId: String?,
        patientHash: String,
        cycleId: String?,
        extraPayload: JSONObject?,
        nowUtcMs: Long,
    ) {
        // WEAR-UI-01 Final Remediation (#1): Preserve active WorkoutSession during repeat
        // non-critical Mode 2 ("Exercising?") when Backend reports `workout_session_active == true`.
        val workoutStillActiveOnBackend = mode == "workout" ||
            (mode == "mode2" && extraPayload?.optBoolean("workout_session_active", false) == true)

        if (workoutStillActiveOnBackend && !activeSessionId.isNullOrBlank() && patientHash.isNotBlank()) {
            val startedAtMs = extraPayload?.optLong("workout_started_at_utc_ms", 0L)?.takeIf { it > 0L }
            val startedAtAuthoritative = extraPayload?.optBoolean("workout_started_at_authoritative", false) ?: false
            val seedStats = WearWorkoutSeedStats.fromJson(extraPayload?.optJSONObject("workout_seed_stats"))
            val activeSession = uiHistoryStore.upsertActiveWorkoutSession(
                sessionId = activeSessionId,
                patientHash = patientHash,
                cycleId = cycleId,
                startedAtUtcMs = startedAtMs,
                isStartedAtAuthoritative = startedAtAuthoritative,
                seedStats = seedStats,
                fallbackNowUtcMs = nowUtcMs,
            )
            if (activeSession != null) {
                val pendingFinish = uiHistoryStore.getPendingWorkoutFinish(
                    expectedPatientHash = patientHash,
                    expectedCycleId = cycleId,
                )
                val finishPendingForActive = pendingFinish?.sessionId == activeSession.sessionId
                if (finishPendingForActive) {
                    WearNotificationManager.dismissActiveWorkoutNotification(appContext)
                } else {
                    WearNotificationManager.showOrUpdateActiveWorkoutNotification(
                        context = appContext,
                        sessionId = activeSession.sessionId,
                        startedAtUtcMs = activeSession.startedAtUtcMs,
                    )
                }
                _uiRuntimeState.update { cur ->
                    cur.copy(
                        metricsRevision = cur.metricsRevision + 1L,
                        activeWorkoutSession = activeSession,
                        workoutFinishInFlightSessionId = if (cur.workoutFinishInFlightSessionId == activeSession.sessionId) {
                            cur.workoutFinishInFlightSessionId
                        } else {
                            null
                        },
                        workoutFinishDeferredSessionId = pendingFinish?.sessionId,
                    )
                }
            }
        } else {
            val hadActiveOrPending = _uiRuntimeState.value.activeWorkoutSession != null ||
                uiHistoryStore.getActiveWorkoutSession() != null ||
                uiHistoryStore.getPendingFinishSessionId() != null
            cancelPendingWorkoutFinishAckTimer()
            uiHistoryStore.clearActiveWorkoutSession()
            uiHistoryStore.clearPendingWorkoutFinish()
            WearNotificationManager.dismissActiveWorkoutNotification(appContext)
            if (hadActiveOrPending) {
                transporter.deleteWorkoutFinishDataItem()
            }
            _uiRuntimeState.update { cur ->
                cur.copy(
                    metricsRevision = cur.metricsRevision + 1L,
                    activeWorkoutSession = null,
                    workoutFinishInFlightSessionId = null,
                    workoutFinishDeferredSessionId = null,
                )
            }
        }
    }

    /**
     * WEAR-UI-01 Final Remediation (#4): Persists Watch-initiated workout finish durably FIRST,
     * then immediately closes Workout UI & ongoing notification while keeping monitoring mode
     * strictly bound to the last authoritative Backend directive until Backend confirms.
     */
    fun requestFinishActiveWorkout(sessionId: String): Boolean {
        val cleanSid = sanitizeNullableField(sessionId) ?: return false
        val currentUi = _uiRuntimeState.value
        val active = currentUi.activeWorkoutSession ?: return false
        if (active.sessionId != cleanSid) return false
        if (currentUi.workoutFinishInFlightSessionId == cleanSid ||
            currentUi.workoutFinishDeferredSessionId == cleanSid
        ) {
            return true
        }

        val patientHash = queueStore.getBoundPatientHash().orEmpty()
        if (patientHash.isBlank()) return false
        val cycleId = queueStore.getBoundCycleId()
        val nowMs = System.currentTimeMillis()
        val pendingRecord = PendingWearWorkoutFinish(
            sessionId = cleanSid,
            patientHash = patientHash,
            cycleId = cycleId,
            idempotencyKey = "wf_$cleanSid",
            requestedAtUtcMs = nowMs,
        )

        // 1. Durably persist BEFORE closing Workout Monitoring or confirmation panel!
        val persisted = uiHistoryStore.savePendingWorkoutFinish(pendingRecord)
        if (!persisted) {
            _uiRuntimeState.update { cur ->
                cur.copy(
                    workoutFinishErrorNonce = cur.workoutFinishErrorNonce + 1L,
                    workoutFinishErrorMessage = "Unable to save finish request",
                )
            }
            return false
        }

        // 2. Confirmed local persistence: immediately remove ongoing workout notification & mark
        //    session as pending-sync so UI exits Workout -> Last Hour / Disconnected with "Sync pending".
        //    Medical monitoring cadence stays strictly on the last authoritative Backend directive.
        WearNotificationManager.dismissActiveWorkoutNotification(appContext)
        _uiRuntimeState.update { cur ->
            cur.copy(
                metricsRevision = cur.metricsRevision + 1L,
                workoutFinishInFlightSessionId = cleanSid,
                workoutFinishDeferredSessionId = cleanSid,
            )
        }

        scope.launch {
            sendPendingWorkoutFinishRecord(pendingRecord)
        }
        return true
    }

    private suspend fun dispatchPendingWorkoutFinishIfAny() {
        val boundHash = queueStore.getBoundPatientHash()
        if (boundHash.isNullOrBlank()) return
        val boundCycle = queueStore.getBoundCycleId()
        val pending = uiHistoryStore.getPendingWorkoutFinish(
            expectedPatientHash = boundHash,
            expectedCycleId = boundCycle,
        ) ?: return
        sendPendingWorkoutFinishRecord(pending)
    }

    private suspend fun sendPendingWorkoutFinishRecord(pending: PendingWearWorkoutFinish) {
        val req = WearWorkoutFinishRequest(
            sessionId = pending.sessionId,
            cycleId = pending.cycleId,
            patientHash = pending.patientHash,
            idempotencyKey = pending.idempotencyKey,
            requestedAtUtcMs = pending.requestedAtUtcMs,
            surface = "wear_workout_screen",
        )
        val sendRes = transporter.sendWorkoutFinishRequest(req)
        if (sendRes.sentViaMessage) {
            markPhoneReachable(true)
            startPendingWorkoutFinishAckTimer(pending.sessionId)
        } else {
            markPhoneReachable(false)
            _uiRuntimeState.update { cur ->
                cur.copy(
                    workoutFinishInFlightSessionId = if (cur.workoutFinishInFlightSessionId == pending.sessionId) {
                        null
                    } else {
                        cur.workoutFinishInFlightSessionId
                    },
                    workoutFinishDeferredSessionId = pending.sessionId,
                )
            }
        }
        updateCommandSummary(
            "WORKOUT_FINISH(${pending.sessionId}) msg=${sendRes.sentViaMessage} data=${sendRes.queuedViaDataClient}",
        )
    }

    fun handleWorkoutFinishAckJson(rawJson: String) {
        scope.launch {
            try {
                val obj = JSONObject(rawJson)
                val sessionId = obj.optString("session_id", "").trim()
                val status = obj.optString("status", "").trim().lowercase()
                val detail = obj.optString("detail", "").trim()
                if (sessionId.isEmpty()) return@launch

                cancelPendingWorkoutFinishAckTimer(onlyIfSessionId = sessionId)
                markPhoneReachable(true)

                when (status) {
                    "confirmed" -> {
                        val active = _uiRuntimeState.value.activeWorkoutSession
                        uiHistoryStore.clearPendingWorkoutFinish(onlyIfSessionId = sessionId)
                        transporter.deleteWorkoutFinishDataItem()
                        if (active == null || active.sessionId == sessionId) {
                            uiHistoryStore.clearActiveWorkoutSession()
                            WearNotificationManager.dismissActiveWorkoutNotification(appContext)
                            _uiRuntimeState.update { cur ->
                                cur.copy(
                                    metricsRevision = cur.metricsRevision + 1L,
                                    activeWorkoutSession = null,
                                    workoutFinishInFlightSessionId = null,
                                    workoutFinishDeferredSessionId = null,
                                )
                            }
                        } else {
                            _uiRuntimeState.update { cur ->
                                cur.copy(
                                    workoutFinishInFlightSessionId = null,
                                    workoutFinishDeferredSessionId = uiHistoryStore.getPendingFinishSessionId(),
                                )
                            }
                        }
                    }
                    "deferred_offline" -> {
                        // Phone persisted the finish request while offline: keep pending-sync state
                        // (Workout UI stays closed, "Sync pending" shown) until Backend confirms.
                        if (uiHistoryStore.getPendingFinishSessionId() == null) {
                            uiHistoryStore.setPendingFinishSessionId(sessionId)
                        }
                        WearNotificationManager.dismissActiveWorkoutNotification(appContext)
                        _uiRuntimeState.update { cur ->
                            cur.copy(
                                workoutFinishInFlightSessionId = if (cur.workoutFinishInFlightSessionId == sessionId) {
                                    null
                                } else {
                                    cur.workoutFinishInFlightSessionId
                                },
                                workoutFinishDeferredSessionId = sessionId,
                            )
                        }
                    }
                    else -> {
                        // Terminal rejection from Backend: clear pending finish, surface concise error,
                        // and restore authoritative workout state + ongoing notification if still active.
                        uiHistoryStore.clearPendingWorkoutFinish(onlyIfSessionId = sessionId)
                        transporter.deleteWorkoutFinishDataItem()
                        val active = _uiRuntimeState.value.activeWorkoutSession
                        if (active != null && active.sessionId == sessionId) {
                            WearNotificationManager.showOrUpdateActiveWorkoutNotification(
                                context = appContext,
                                sessionId = active.sessionId,
                                startedAtUtcMs = active.startedAtUtcMs,
                            )
                        }
                        _uiRuntimeState.update { cur ->
                            cur.copy(
                                metricsRevision = cur.metricsRevision + 1L,
                                workoutFinishInFlightSessionId = if (cur.workoutFinishInFlightSessionId == sessionId) {
                                    null
                                } else {
                                    cur.workoutFinishInFlightSessionId
                                },
                                workoutFinishDeferredSessionId = if (cur.workoutFinishDeferredSessionId == sessionId) {
                                    null
                                } else {
                                    cur.workoutFinishDeferredSessionId
                                },
                                workoutFinishErrorNonce = cur.workoutFinishErrorNonce + 1L,
                                workoutFinishErrorMessage = detail.ifBlank { "Unable to finish workout" },
                            )
                        }
                    }
                }
            } catch (t: Throwable) {
                Log.w(TAG, "Malformed workout finish ACK: ${t.message}")
            }
        }
    }

    private fun startPendingWorkoutFinishAckTimer(sessionId: String) {
        synchronized(workoutFinishAckLock) {
            pendingWorkoutFinishAckJob?.cancel()
            pendingWorkoutFinishAckSessionId = sessionId
            pendingWorkoutFinishAckJob = scope.launch {
                delay(WORKOUT_REPLY_ACK_TIMEOUT_MS)
                Log.w(TAG, "No phone finish ACK within ${WORKOUT_REPLY_ACK_TIMEOUT_MS}ms for $sessionId; clearing spinner while preserving active workout")
                _uiRuntimeState.update { cur ->
                    if (cur.workoutFinishInFlightSessionId == sessionId) {
                        cur.copy(workoutFinishInFlightSessionId = null)
                    } else {
                        cur
                    }
                }
            }
        }
    }

    private fun cancelPendingWorkoutFinishAckTimer(onlyIfSessionId: String? = null) {
        synchronized(workoutFinishAckLock) {
            val expected = onlyIfSessionId?.trim().orEmpty()
            val current = pendingWorkoutFinishAckSessionId
            if (expected.isNotEmpty() && !current.isNullOrBlank() && current != expected) {
                return
            }
            pendingWorkoutFinishAckJob?.cancel()
            pendingWorkoutFinishAckJob = null
            pendingWorkoutFinishAckSessionId = null
        }
    }

    fun handleTelemetryAckJson(rawJson: String) {
        scope.launch {
            try {
                val obj = JSONObject(rawJson)
                val batchId = obj.optString("batch_id", "").trim()
                val status = obj.optString("status", "").trim()
                if (batchId.isEmpty()) return@launch
                if (status == "received" || status == "rejected_patient_mismatch") {
                    val priorAttempts = queueStore.getInFlightBatches()
                        .firstOrNull { it.batchId == batchId }
                        ?.attemptCount ?: 0
                    queueStore.acknowledgeBatch(batchId)
                    // Step 4: Only issue DataClient delete IPC when this batch actually used DataClient fallback.
                    if (dataClientBatchIds.remove(batchId) || priorAttempts > 1) {
                        transporter.deletePendingBatchDataItem(batchId)
                    }
                    val nowMs = System.currentTimeMillis()
                    val deg = queueStore.getDegradationState()
                    val counters = queueStore.getPipelineCounters()
                    _transportStatus.update {
                        it.copy(
                            phoneReachable = true,
                            phoneReachabilityKnown = true,
                            lastTelemetryAckAtUtcMs = if (status == "received") nowMs else it.lastTelemetryAckAtUtcMs,
                            boundPatientHash = queueStore.getBoundPatientHash(),
                            pendingTelemetryCount = queueStore.pendingRecordCount(),
                            flushCadenceSeconds = queueStore.getFlushCadenceSeconds(),
                            monitoringDegraded = deg.monitoringDegraded,
                            overflowCount = deg.totalOverflowCount,
                            gapFromUtcMs = deg.gapFromUtcMs,
                            gapToUtcMs = deg.gapToUtcMs,
                            pipelineCounters = counters,
                        )
                    }
                    Log.i(TAG, "Acknowledged telemetry batch $batchId ($status)")
                }
            } catch (t: Throwable) {
                Log.w(TAG, "Malformed telemetry ACK: ${t.message}")
            }
        }
    }

    fun triggerReconnectFlush() {
        scope.launch {
            flushOutboundQueue()
            dispatchPendingWorkoutFinishIfAny()
        }
    }

    internal suspend fun performPeriodicFlushCycle(
        scheduledAtUtcMs: Long? = null,
        actualAtUtcMs: Long = System.currentTimeMillis(),
        triggerSource: String = "alarm_unknown",
        screenInteractiveAtTrigger: Boolean? = null,
        canScheduleExactAlarms: Boolean = latestSchedulerDiagnostics.canScheduleExactAlarms,
        ignoringBatteryOptimizations: Boolean = latestSchedulerDiagnostics.ignoringBatteryOptimizations,
        watchBatteryPct: Int? = latestSchedulerDiagnostics.watchBatteryPct,
        wakeLockSnapshot: WakeLockAccountingSnapshot? = null,
    ) {
        val schedulerDelayMs = if (scheduledAtUtcMs != null && scheduledAtUtcMs > 0L) {
            (actualAtUtcMs - scheduledAtUtcMs).coerceAtLeast(0L)
        } else {
            null
        }
        val wl = wakeLockSnapshot ?: WearFlushWakeLockHandoff.snapshot()
        val schedDiag = WearSchedulerReliabilityPolicy.evaluate(
            triggerSource = triggerSource,
            plannedCadenceSeconds = queueStore.getFlushCadenceSeconds(),
            canScheduleExactAlarms = canScheduleExactAlarms,
            ignoringBatteryOptimizations = ignoringBatteryOptimizations,
            screenInteractiveAtTrigger = screenInteractiveAtTrigger ?: isScreenInteractive(),
            schedulerDelayMs = schedulerDelayMs,
            previousConsecutiveDelayed = latestSchedulerDiagnostics.consecutiveDelayedCycles,
            lastWakeLockHeldMs = wl.lastHeldMs,
            cumulativeWakeLockHeldMs = wl.cumulativeHeldMs,
            wakeLockAcquisitions = wl.acquisitions,
            watchBatteryPct = watchBatteryPct,
        )
        latestSchedulerDiagnostics = schedDiag
        _transportStatus.update {
            it.copy(
                monitoringDegraded = queueStore.getDegradationState().monitoringDegraded || schedDiag.schedulerDegraded,
                schedulerDiagnostics = schedDiag,
            )
        }
        performSdkFlushAndDeliver(
            scheduledAtUtcMs = scheduledAtUtcMs,
            actualAtUtcMs = actualAtUtcMs,
            schedulerDiagnostics = schedDiag,
        )
    }

    /**
     * HR-02A / HR-02B Serialized Multi-Callback SDK Flush & Outbound Delivery:
     * - Serialized via [sdkFlushMutex] so repeated/overlapping flushes never collide.
     * - Waits strictly for `onFlushCompleted()` (not first `onDataReceived()`), collecting ALL
     *   multi-callback chunks under a single `flushCycleId`.
     * - Handles `flush() == false` without stalling, and bounded timeout with late-callback support.
     * - Emits ONE compact summary log line per flush cycle (never per measurement).
     */
    private suspend fun performSdkFlushAndDeliver(
        scheduledAtUtcMs: Long?,
        actualAtUtcMs: Long,
        schedulerDiagnostics: WearSchedulerDiagnostics? = null,
    ): com.hai.aegis.wear.sensor.SdkFlushCycleOutcome? = sdkFlushMutex.withLock {
        val schedulerDelayMs = if (scheduledAtUtcMs != null && scheduledAtUtcMs > 0L) {
            (actualAtUtcMs - scheduledAtUtcMs).coerceAtLeast(0L)
        } else {
            null
        }
        var outcome: com.hai.aegis.wear.sensor.SdkFlushCycleOutcome? = null
        if (sensorManager.state.value.isHeartRateTracking) {
            val flushStartMs = System.currentTimeMillis()
            val flushCycleId = sdkFlushCoordinator.beginFlushCycle(
                flushRequestedAtUtcMs = flushStartMs,
                scheduledAtUtcMs = scheduledAtUtcMs,
                actualAtUtcMs = actualAtUtcMs,
            )
            val accepted = sensorManager.flushHeartRate()
            val rejectedOutcome = sdkFlushCoordinator.onFlushInvocationResult(
                flushCycleId = flushCycleId,
                accepted = accepted,
                nowUtcMs = System.currentTimeMillis(),
            )
            outcome = rejectedOutcome ?: sdkFlushCoordinator.awaitFlushOutcome(
                flushCycleId = flushCycleId,
                timeoutMs = SDK_FLUSH_WAIT_TIMEOUT_MS,
            )
            Log.i(
                TAG,
                "SDK flush summary: cycle=${outcome.flushCycleId} trigger=${schedulerDiagnostics?.triggerSource} " +
                    "screenOn=${schedulerDiagnostics?.screenInteractiveAtTrigger} " +
                    "schedDelayMs=$schedulerDelayMs exact=${schedulerDiagnostics?.canScheduleExactAlarms} " +
                    "ignoreBatOpt=${schedulerDiagnostics?.ignoringBatteryOptimizations} " +
                    "batPct=${schedulerDiagnostics?.watchBatteryPct} " +
                    "accepted=${outcome.flushAccepted} completed=${outcome.completedBySdk} " +
                    "timedOut=${outcome.timedOut} callbacks=${outcome.callbackCount} " +
                    "raw=${outcome.sdkRawCount} valid=${outcome.sdkValidCount} invalid=${outcome.sdkInvalidCount} " +
                    "cbDelayMs=${outcome.sdkCallbackDelayMs} doneDelayMs=${outcome.sdkFlushCompletedDelayMs}",
            )
        } else if (queueStore.isHrDesiredActive() &&
            !queueStore.getBoundPatientHash().isNullOrBlank() &&
            !sensorManager.state.value.isSpO2Measuring &&
            sensorManager.state.value.connectionState == SdkConnectionState.CONNECTED
        ) {
            if (!fgsReadiness.isServiceRunning() || !_transportStatus.value.foregroundServiceRunning) {
                val launchAttempt = fgsReadiness.beginLaunchAttempt()
                val fgsAttempt = runCatching {
                    WearSensorForegroundService.startMonitoring(
                        context = appContext,
                        autoStartHr = true,
                        launchGeneration = launchAttempt.first,
                        expectedCycleId = queueStore.getBoundCycleId(),
                    )
                }
                if (fgsAttempt.isFailure) {
                    fgsReadiness.onServiceStartFailed(
                        fgsAttempt.exceptionOrNull()?.javaClass?.simpleName ?: "fgs_restart_failed",
                        expectedGeneration = launchAttempt.first,
                    )
                    Log.w(
                        TAG,
                        "Unable to restart health FGS during flush recovery: ${fgsAttempt.exceptionOrNull()?.javaClass?.simpleName}",
                    )
                }
            }
            if (fgsReadiness.isServiceRunning() && _transportStatus.value.foregroundServiceRunning) {
                sensorManager.startHeartRateTracking()
            }
        }
        flushOutboundQueue(
            deliveryMode = "scheduled_batch",
            scheduledFlushAtUtcMs = scheduledAtUtcMs,
            actualFlushAtUtcMs = actualAtUtcMs,
            schedulerDelayMs = schedulerDelayMs,
            sdkCallbackDelayMs = outcome?.sdkCallbackDelayMs,
            sdkFlushCompletedDelayMs = outcome?.sdkFlushCompletedDelayMs,
            flushCycleId = outcome?.flushCycleId,
            sdkCallbackCount = outcome?.callbackCount,
            schedulerDiagnosticsJson = schedulerDiagnostics?.toJson()?.toString(),
        )
        outcome
    }

    /**
     * HR-03: Samples fresh valid BPM from the SINGLE existing Samsung Health Sensor SDK
     * `HEART_RATE_CONTINUOUS` tracker strictly while Workout Monitoring UI is actively visible.
     *
     * Architectural invariants:
     * - NEVER creates a second HR tracker or competing AlarmManager scheduler.
     * - Serialized via [sdkFlushMutex] so it never collides with authoritative 60s `FLUSH_HR`.
     * - When Watch screen is off (SDK hardware-batching), flushes accumulated samples into
     *   Watch SQLite (`queueStore.enqueueRecords`) WITHOUT calling `flushOutboundQueue()`, so
     *   the authoritative 60s Backend batch packet remains intact with ZERO Backend duplicates.
     * - Clinical safety exception: if a hard-critical BPM (`<= 40` or `>= 140`) arrives during
     *   the sample flush, immediately triggers `flushOutboundQueue()` so emergency escalation
     *   is never delayed.
     * - Does NOT overwrite `latestSchedulerDiagnostics` or reset the disconnect watchdog.
     */
    private suspend fun performLiveUiBpmSample(
        nowMs: Long,
        patientHash: String,
        activeSessionId: String?,
        watchScreenInteractive: Boolean,
    ): WearLiveBpmPayload {
        if (!sensorManager.state.value.isHeartRateTracking) {
            return WearLiveBpmPayload(
                patientHash = patientHash,
                bpm = null,
                measuredAtUtcMs = null,
                valid = false,
                statusCode = -1,
                activeSessionId = activeSessionId,
                watchScreenInteractive = watchScreenInteractive,
                emittedAtUtcMs = nowMs,
                reason = if (sensorManager.state.value.isSpO2Measuring) "spo2_in_progress" else "hr_tracker_inactive",
            )
        }

        if (sensorManager.state.value.connectionState != SdkConnectionState.CONNECTED) {
            lastLiveBpmPushedAtUtcMs = nowMs
            return WearLiveBpmPayload(
                patientHash = patientHash,
                bpm = null,
                measuredAtUtcMs = null,
                valid = false,
                statusCode = 0,
                activeSessionId = activeSessionId,
                watchScreenInteractive = watchScreenInteractive,
                emittedAtUtcMs = nowMs,
                reason = "sdk_disconnected",
            )
        }

        val cached = latestValidHrSample
        if (cached != null && (nowMs - cached.measuredAtUtcMs) in -5_000L..LIVE_BPM_CACHE_FRESH_MS) {
            lastLiveBpmPushedAtUtcMs = nowMs
            return WearLiveBpmPayload(
                patientHash = patientHash,
                bpm = cached.bpm,
                measuredAtUtcMs = cached.measuredAtUtcMs,
                valid = true,
                statusCode = cached.statusCode,
                activeSessionId = activeSessionId,
                watchScreenInteractive = watchScreenInteractive,
                emittedAtUtcMs = nowMs,
            )
        }

        // HR-03: Non-blocking tryLock on sdkFlushMutex so POLL_LIVE_BPM NEVER contends with an
        // authoritative scheduled FLUSH_HR, and uses isolated `liveUiFlushDeferred` +
        // `uncompletedLiveUiFlushes` so it NEVER mutates `sdkFlushCoordinator` active/timed-out state.
        var hardCriticalTriggered = false
        if (sdkFlushMutex.tryLock()) {
            try {
                val hasUncompletedStale = synchronized(liveUiFlushLock) {
                    val staleAge = System.currentTimeMillis() - lastLiveUiFlushRequestedAtMs
                    if (uncompletedLiveUiFlushes > 0 && staleAge > 15_000L) {
                        uncompletedLiveUiFlushes = 0
                    }
                    uncompletedLiveUiFlushes > 0
                }
                if (sensorManager.state.value.isHeartRateTracking && !hasUncompletedStale) {
                    liveUiHardCriticalDetected = false
                    val deferred = kotlinx.coroutines.CompletableDeferred<Unit>()
                    synchronized(liveUiFlushLock) {
                        liveUiFlushDeferred?.complete(Unit)
                        liveUiFlushDeferred = deferred
                        // Reserve slot BEFORE invoking flushHeartRate() so an immediate
                        // onHeartRateFlushCompleted() callback atomically decrements 1 -> 0
                        // and can never leave uncompletedLiveUiFlushes leaked at 1.
                        uncompletedLiveUiFlushes += 1
                        lastLiveUiFlushRequestedAtMs = System.currentTimeMillis()
                    }
                    var accepted = false
                    try {
                        accepted = sensorManager.flushHeartRate()
                        if (accepted) {
                            kotlinx.coroutines.withTimeoutOrNull(LIVE_BPM_SDK_FLUSH_TIMEOUT_MS) {
                                deferred.await()
                            }
                        } else {
                            synchronized(liveUiFlushLock) {
                                if (liveUiFlushDeferred === deferred) {
                                    liveUiFlushDeferred = null
                                    if (uncompletedLiveUiFlushes > 0) {
                                        uncompletedLiveUiFlushes -= 1
                                    }
                                }
                            }
                        }
                    } finally {
                        synchronized(liveUiFlushLock) {
                            if (liveUiFlushDeferred === deferred) {
                                liveUiFlushDeferred = null
                                if (!accepted && uncompletedLiveUiFlushes > 0) {
                                    uncompletedLiveUiFlushes -= 1
                                }
                            }
                        }
                    }
                    hardCriticalTriggered = liveUiHardCriticalDetected
                    liveUiHardCriticalDetected = false
                }
            } finally {
                sdkFlushMutex.unlock()
            }
        }

        if (hardCriticalTriggered) {
            Log.i(TAG, "HR-03 live UI sample observed hard-critical BPM; immediately dispatching outbound batch")
            flushOutboundQueue(deliveryMode = "scheduled_batch")
        }

        val afterMs = System.currentTimeMillis()
        val fresh = latestValidHrSample
        lastLiveBpmPushedAtUtcMs = afterMs
        return if (fresh != null && (afterMs - fresh.measuredAtUtcMs) in -5_000L..LIVE_BPM_SAMPLE_MAX_AGE_MS) {
            WearLiveBpmPayload(
                patientHash = patientHash,
                bpm = fresh.bpm,
                measuredAtUtcMs = fresh.measuredAtUtcMs,
                valid = true,
                statusCode = fresh.statusCode,
                activeSessionId = activeSessionId,
                watchScreenInteractive = watchScreenInteractive,
                emittedAtUtcMs = afterMs,
            )
        } else {
            WearLiveBpmPayload(
                patientHash = patientHash,
                bpm = null,
                measuredAtUtcMs = fresh?.measuredAtUtcMs,
                valid = false,
                statusCode = fresh?.statusCode ?: 0,
                activeSessionId = activeSessionId,
                watchScreenInteractive = watchScreenInteractive,
                emittedAtUtcMs = afterMs,
                reason = "no_fresh_valid_bpm",
            )
        }
    }

    suspend fun flushOutboundQueue(
        deliveryMode: String = "scheduled_batch",
        scheduledFlushAtUtcMs: Long? = null,
        actualFlushAtUtcMs: Long? = null,
        schedulerDelayMs: Long? = null,
        sdkCallbackDelayMs: Long? = null,
        sdkFlushCompletedDelayMs: Long? = null,
        flushCycleId: String? = null,
        sdkCallbackCount: Int? = null,
        schedulerDiagnosticsJson: String? = null,
    ) = flushMutex.withLock {
        val now = System.currentTimeMillis()
        val batches = queueStore.promoteQueuedRecordsToBatches(
            nowUtcMs = now,
            deliveryMode = deliveryMode,
            scheduledFlushAtUtcMs = scheduledFlushAtUtcMs,
            actualFlushAtUtcMs = actualFlushAtUtcMs,
            schedulerDelayMs = schedulerDelayMs,
            sdkCallbackDelayMs = sdkCallbackDelayMs,
            sdkFlushCompletedDelayMs = sdkFlushCompletedDelayMs,
            flushCycleId = flushCycleId,
            sdkCallbackCount = sdkCallbackCount,
            schedulerDiagnosticsJson = schedulerDiagnosticsJson,
        )
        if (batches.isEmpty()) {
            refreshTransportCounts()
            return@withLock
        }
        val model = Build.MODEL.orEmpty()
        val sdkVer = sensorManager.state.value.availability.serviceVersion ?: "1.4.01.00"
        var sentAny = false
        for (batch in batches) {
            queueStore.incrementBatchAttempt(batch.batchId)
            val attemptBatch = batch.copy(attemptCount = batch.attemptCount + 1)
            val sendRes = transporter.sendTelemetryBatch(
                batch = attemptBatch,
                watchModel = model,
                sdkVersion = sdkVer,
            )
            if (sendRes.usedDataClient) {
                dataClientBatchIds.add(batch.batchId)
            }
            if (sendRes.sent) {
                sentAny = true
                queueStore.recordBatchSentOnce(batch.batchId, batch.records.size)
            }
        }
        if (sentAny) {
            _transportStatus.update { it.copy(lastBatchSentAtUtcMs = System.currentTimeMillis()) }
        }
        refreshTransportCounts()
    }

    private fun startSpO2FailsafeTimer(commandId: String?) {
        synchronized(resumeLock) {
            spo2TimeoutJob?.cancel()
            spo2TimeoutJob = scope.launch {
                delay(SPO2_FAILSAFE_TIMEOUT_MS)
                if (sensorManager.state.value.isSpO2Measuring) {
                    Log.w(TAG, "SpO2 failsafe timeout (${SPO2_FAILSAFE_TIMEOUT_MS}ms) reached; stopping SpO2 & resuming HR")
                    WearNotificationManager.dismissSpO2StillnessGuidance(appContext)
                    sensorManager.stopSpO2Measurement()
                    val shouldResume = synchronized(resumeLock) {
                        spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
                    }
                    if (shouldResume && queueStore.isHrDesiredActive()) {
                        sensorManager.startHeartRateTracking()
                    } else if (!queueStore.isHrDesiredActive() &&
                        !sensorManager.state.value.isHeartRateTracking &&
                        _transportStatus.value.foregroundServiceRunning
                    ) {
                        runCatching { WearSensorForegroundService.stopMonitoring(appContext) }
                    }
                    if (!commandId.isNullOrBlank()) {
                        transporter.sendCommandAck(
                            WearCommandAck(
                                commandId = commandId,
                                commandType = WearCommandType.MEASURE_SPO2.name,
                                patientHash = queueStore.getBoundPatientHash().orEmpty(),
                                status = "timeout",
                                detail = "SpO2 timed out after ${SPO2_FAILSAFE_TIMEOUT_MS / 1000}s " +
                                    "(screen_interactive=${isScreenInteractive()}). " +
                                    "Samsung SPO2_ON_DEMAND may require wrist still and interactive screen.",
                                hrActive = sensorManager.state.value.isHeartRateTracking,
                                spo2Active = false,
                                screenInteractive = isScreenInteractive(),
                                timestampUtcMs = System.currentTimeMillis(),
                            )
                        )
                    }
                }
            }
        }
    }

    private fun cancelSpO2FailsafeTimer() {
        synchronized(resumeLock) {
            spo2TimeoutJob?.cancel()
            spo2TimeoutJob = null
        }
    }

    private fun startPendingWorkoutReplyAckTimer(requestId: String) {
        synchronized(workoutAckLock) {
            pendingWorkoutReplyAckJob?.cancel()
            pendingWorkoutReplyAckRequestId = requestId
            pendingWorkoutReplyAckJob = scope.launch {
                delay(WORKOUT_REPLY_ACK_TIMEOUT_MS)
                Log.w(TAG, "No phone ACK received within ${WORKOUT_REPLY_ACK_TIMEOUT_MS}ms for $requestId; clearing ongoing state")
                _transportStatus.update { cur ->
                    if (cur.workoutReplyInFlightRequestId == requestId) {
                        cur.copy(workoutReplyInFlightRequestId = null)
                    } else {
                        cur
                    }
                }
                WearNotificationManager.updateWorkoutConfirmationStatus(
                    appContext,
                    title = "Check phone",
                    text = "Reply sent. Please check AEGIS on your phone if needed.",
                    ongoing = false,
                    onlyIfRequestId = requestId,
                )
            }
        }
    }

    private fun cancelPendingWorkoutReplyAckTimer(onlyIfRequestId: String? = null) {
        synchronized(workoutAckLock) {
            val expected = onlyIfRequestId?.trim().orEmpty()
            val current = pendingWorkoutReplyAckRequestId
            if (expected.isNotEmpty() && !current.isNullOrBlank() && current != expected) {
                return
            }
            pendingWorkoutReplyAckJob?.cancel()
            pendingWorkoutReplyAckJob = null
            pendingWorkoutReplyAckRequestId = null
        }
    }

    private fun clearActiveWorkoutConfirmation(onlyIfRequestId: String? = null) {
        val expected = onlyIfRequestId?.trim().orEmpty()
        _transportStatus.update { cur ->
            val clearActive = expected.isEmpty() || cur.activeWorkoutConfirmation?.requestId == expected
            val clearInFlight = expected.isEmpty() || cur.workoutReplyInFlightRequestId == expected
            cur.copy(
                activeWorkoutConfirmation = if (clearActive) null else cur.activeWorkoutConfirmation,
                workoutReplyInFlightRequestId = if (clearInFlight) null else cur.workoutReplyInFlightRequestId,
            )
        }
    }

    private fun refreshDirectiveMemoryCache() {
        cachedMonitoringMode = queueStore.getMonitoringMode()
        cachedCadenceSeconds = queueStore.getFlushCadenceSeconds()
        cachedActiveSessionId = queueStore.getActiveSessionId()
        cachedThresholds = queueStore.getObservationThresholds()
        cachedBoundPatientHash = queueStore.getBoundPatientHash().orEmpty()
    }

    private fun updateCommandSummary(summary: String) {
        _transportStatus.update {
            it.copy(
                boundPatientHash = queueStore.getBoundPatientHash(),
                pendingTelemetryCount = queueStore.pendingRecordCount(),
                lastCommandSummary = summary,
                flushCadenceSeconds = queueStore.getFlushCadenceSeconds(),
            )
        }
    }

    private fun refreshTransportCounts() {
        val deg = queueStore.getDegradationState()
        val counters = queueStore.getPipelineCounters()
        val sd = latestSchedulerDiagnostics
        _transportStatus.update {
            it.copy(
                boundPatientHash = queueStore.getBoundPatientHash(),
                pendingTelemetryCount = queueStore.pendingRecordCount(),
                flushCadenceSeconds = queueStore.getFlushCadenceSeconds(),
                monitoringDegraded = deg.monitoringDegraded || sd.schedulerDegraded,
                overflowCount = deg.totalOverflowCount,
                gapFromUtcMs = deg.gapFromUtcMs,
                gapToUtcMs = deg.gapToUtcMs,
                pipelineCounters = counters,
                schedulerDiagnostics = sd,
            )
        }
    }

    companion object {
        private const val TAG = "AegisWearRuntime"
        private const val MAX_PER_RECORD_IBIS = 20
        private const val PRIORITY_FLUSH_MIN_INTERVAL_MS = 15_000L
        private const val SDK_FLUSH_WAIT_TIMEOUT_MS = 4_000L
        private const val LIVE_BPM_SDK_FLUSH_TIMEOUT_MS = 3_000L
        private const val LIVE_BPM_STREAM_LEASE_MS = 20_000L
        private const val LIVE_BPM_PUSH_THROTTLE_MS = 1_500L
        private const val LIVE_BPM_CACHE_FRESH_MS = 2_500L
        private const val LIVE_BPM_SAMPLE_MAX_AGE_MS = 10_000L
        private const val SPO2_FAILSAFE_TIMEOUT_MS = 45_000L
        private const val WORKOUT_REPLY_ACK_TIMEOUT_MS = 15_000L

        @Volatile
        private var instance: WearSensorRuntime? = null

        fun getInstance(context: Context): WearSensorRuntime =
            instance ?: synchronized(this) {
                instance ?: WearSensorRuntime(context.applicationContext).also { instance = it }
            }
    }
}
