package com.hai.aegis.wear

import android.content.Intent
import android.os.Bundle
import android.os.SystemClock
import android.util.TypedValue
import android.view.HapticFeedbackConstants
import android.view.View
import android.view.animation.DecelerateInterpolator
import android.view.animation.PathInterpolator
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.google.android.gms.wearable.CapabilityClient
import com.google.android.gms.wearable.CapabilityInfo
import com.google.android.gms.wearable.Wearable
import com.hai.aegis.wear.sensor.SamsungHealthSensorManager
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SensorDiagnosticsSnapshot
import com.hai.aegis.wear.service.WearNotificationManager
import com.hai.aegis.wear.service.WearSensorRuntime
import com.hai.aegis.wear.service.WearTransportRuntimeStatus
import com.hai.aegis.wear.service.WearUiRuntimeSnapshot
import com.hai.aegis.wear.transport.WearTransportPaths
import com.hai.aegis.wear.transport.WearWorkoutConfirmationRequest
import com.hai.aegis.wear.ui.ActiveWearWorkoutSession
import com.hai.aegis.wear.ui.AegisWearRingView
import com.hai.aegis.wear.ui.LastHourStatsCalculator
import com.hai.aegis.wear.ui.LastHourSummarySnapshot
import com.hai.aegis.wear.ui.WearCompanionUiState
import com.hai.aegis.wear.ui.WearCompanionUiStateResolver
import com.hai.aegis.wear.ui.WearScreenDestination
import com.hai.aegis.wear.ui.WearStatusFlowController
import com.hai.aegis.wear.ui.WearTransitionStyle
import com.hai.aegis.wear.ui.WorkoutSessionStatsCalculator
import com.hai.aegis.wear.ui.WorkoutUiStatsSnapshot
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * AEGIS Wear OS Companion APK Activity (WEAR-UI-01: Last Hour Summary, Workout Monitoring,
 * Status Flow, and Live Telemetry Alert).
 *
 * Power & safety guarantees:
 * - Pure OLED `#000000`, non-scrolling, circular safe area.
 * - Zero `FLAG_KEEP_SCREEN_ON`, zero AOD/timeout/system-setting overrides, zero UI WakeLocks.
 * - Zero background UI animations or timers: ring animators & display ticks run ONLY while RESUMED.
 * - Background `FOREGROUND_SERVICE_HEALTH` monitoring & ongoing workout notification continue
 *   untouched when the Activity stops.
 */
class MainActivity : ComponentActivity(), CapabilityClient.OnCapabilityChangedListener {
    private lateinit var runtime: WearSensorRuntime
    private lateinit var sensorManager: SamsungHealthSensorManager
    private val capabilityClient by lazy { Wearable.getCapabilityClient(this) }

    private lateinit var rootWatchContainer: FrameLayout
    private lateinit var ringView: AegisWearRingView
    private lateinit var safeContentContainer: FrameLayout

    private lateinit var panelMonitoringActive: View
    private lateinit var panelStatusAction: View
    private lateinit var panelWorkoutAlert: View
    private lateinit var panelWorkoutFinishConfirm: View
    private lateinit var panelLastHour: LinearLayout
    private lateinit var panelWorkoutMonitoring: LinearLayout

    // Status action views
    private lateinit var ivStatusIcon: ImageView
    private lateinit var tvStatusTitle: TextView
    private lateinit var tvStatusSubtitle: TextView
    private lateinit var btnStatusAction: FrameLayout
    private lateinit var tvStatusActionLabel: TextView
    private lateinit var progressStatusAction: ProgressBar

    // Workout confirmation alert ("Exercising?") views
    private lateinit var tvAlertHrValue: TextView
    private lateinit var btnAlertYes: FrameLayout
    private lateinit var tvAlertYesLabel: TextView
    private lateinit var progressAlertYes: ProgressBar
    private lateinit var btnAlertNo: FrameLayout
    private lateinit var tvAlertNoLabel: TextView
    private lateinit var progressAlertNo: ProgressBar

    // Last Hour Summary views
    private lateinit var tvLastHourMedianValue: TextView
    private lateinit var cardLastHourSummary: LinearLayout
    private lateinit var tvLastHourMinValue: TextView
    private lateinit var tvLastHourMaxValue: TextView
    private lateinit var dividerLastHourSpo2: View
    private lateinit var colLastHourSpo2: View
    private lateinit var tvLastHourSpo2Label: TextView
    private lateinit var tvLastHourSpo2Value: TextView
    private lateinit var tvLastHourFooter: TextView

    // Workout Monitoring views
    private lateinit var tvWorkoutTimer: TextView
    private lateinit var tvWorkoutLiveBpm: TextView
    private lateinit var cardWorkoutSummary: LinearLayout
    private lateinit var tvWorkoutMinValue: TextView
    private lateinit var tvWorkoutAvgValue: TextView
    private lateinit var tvWorkoutMaxValue: TextView
    private lateinit var btnWorkoutFinish: FrameLayout
    private lateinit var tvWorkoutFinishLabel: TextView
    private lateinit var progressWorkoutFinish: ProgressBar

    // Compact Finish confirmation ("Finish workout? -> Yes / Cancel") views
    private lateinit var btnFinishConfirmYes: FrameLayout
    private lateinit var tvFinishConfirmYesLabel: TextView
    private lateinit var progressFinishConfirmYes: ProgressBar
    private lateinit var btnFinishConfirmCancel: FrameLayout

    private val openedWorkoutAlert = MutableStateFlow<WearWorkoutConfirmationRequest?>(null)
    private val isStatusActionBusy = MutableStateFlow(false)
    private val uiRefreshTrigger = MutableStateFlow(0L)

    private val statusFlow = WearStatusFlowController()

    private var activePanel: View? = null
    private var currentBaseState: WearCompanionUiState? = null
    private var currentDestination: WearScreenDestination? = null
    private var lastObservedBatchSentMs: Long? = null
    private var lastObservedTelemetryAckMs: Long? = null
    private var lastObservedWorkoutHrMs: Long? = null
    private var lastObservedFinishErrorNonce: Long = 0L
    private var lastTappedAlertIsWorkout: Boolean? = null
    private var lastSizedDiameterPx: Int = 0
    private var isActivityResumed: Boolean = false
    private var wasStoppedInBackground: Boolean = false

    private var autoAdvanceJob: Job? = null
    private var uiTickerJob: Job? = null

    private var cachedLastHourKey: String? = null
    private var cachedLastHourStats: LastHourSummarySnapshot = LastHourSummarySnapshot()
    private var cachedWorkoutStatsKey: String? = null
    private var cachedWorkoutStats: WorkoutUiStatsSnapshot = WorkoutUiStatsSnapshot()

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions(),
    ) {
        sensorManager.refreshPermissions()
        if (sensorManager.state.value.permissions.allBackgroundGranted) {
            runtime.ensureSdkConnected()
            runtime.refreshPhoneReachabilityAsync()
            runtime.resumePendingAuthorizedMonitoringFromForeground()
        }
    }

    private data class CombinedUiInputs(
        val sensor: SensorDiagnosticsSnapshot,
        val transport: WearTransportRuntimeStatus,
        val uiRuntime: WearUiRuntimeSnapshot,
        val openedAlert: WearWorkoutConfirmationRequest?,
        val actionBusy: Boolean,
        val tick: Long,
    )

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        runtime = WearSensorRuntime.getInstance(this)
        sensorManager = runtime.sensorManager
        lastObservedBatchSentMs = runtime.transportStatus.value.lastBatchSentAtUtcMs
        lastObservedTelemetryAckMs = runtime.transportStatus.value.lastTelemetryAckAtUtcMs
        lastObservedWorkoutHrMs = runtime.uiRuntimeState.value.latestValidHr?.measuredAtUtcMs
        lastObservedFinishErrorNonce = runtime.uiRuntimeState.value.workoutFinishErrorNonce

        bindViews()
        applyDynamicRoundGeometry()
        bindClickListeners()
        handleIntent(intent, isColdLaunch = true)

        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                combine(
                    sensorManager.state,
                    runtime.transportStatus,
                    runtime.uiRuntimeState,
                    openedWorkoutAlert,
                    isStatusActionBusy,
                    uiRefreshTrigger,
                ) { raw ->
                    CombinedUiInputs(
                        sensor = raw[0] as SensorDiagnosticsSnapshot,
                        transport = raw[1] as WearTransportRuntimeStatus,
                        uiRuntime = raw[2] as WearUiRuntimeSnapshot,
                        openedAlert = raw[3] as WearWorkoutConfirmationRequest?,
                        actionBusy = raw[4] as Boolean,
                        tick = raw[5] as Long,
                    )
                }.collect { input ->
                    processUiUpdate(input)
                }
            }
        }

        runtime.ensureSdkConnected()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntent(intent, isColdLaunch = false)
    }

    override fun onStart() {
        super.onStart()
        runCatching {
            capabilityClient.addListener(this, WearTransportPaths.CAPABILITY_PHONE_RELAY_NODE)
        }
    }

    override fun onResume() {
        super.onResume()
        isActivityResumed = true
        sensorManager.refreshPermissions()
        runtime.refreshPhoneReachabilityAsync()
        runtime.resumePendingAuthorizedMonitoringFromForeground()
        ringView.setAnimationsEnabled(true)
        bumpUiRefresh()
        startForegroundUiTicker()
    }

    override fun onPause() {
        isActivityResumed = false
        autoAdvanceJob?.cancel()
        autoAdvanceJob = null
        uiTickerJob?.cancel()
        uiTickerJob = null
        ringView.setAnimationsEnabled(false)
        val uiSnapOnPause = runtime.uiRuntimeState.value
        val activeOnPause = uiSnapOnPause.activeWorkoutSession
        if (activeOnPause != null && uiSnapOnPause.workoutFinishDeferredSessionId != activeOnPause.sessionId) {
            WearNotificationManager.showOrUpdateActiveWorkoutNotification(
                context = this,
                sessionId = activeOnPause.sessionId,
                startedAtUtcMs = activeOnPause.startedAtUtcMs,
            )
        }
        super.onPause()
    }

    override fun onStop() {
        wasStoppedInBackground = true
        ringView.setAnimationsEnabled(false)
        runCatching {
            capabilityClient.removeListener(this, WearTransportPaths.CAPABILITY_PHONE_RELAY_NODE)
        }
        // Keep sensors running ONLY when the official Wear OS health Foreground Service is active.
        if (!runtime.transportStatus.value.foregroundServiceRunning) {
            sensorManager.stopAllTrackers()
        }
        super.onStop()
    }

    override fun onDestroy() {
        if (!runtime.transportStatus.value.foregroundServiceRunning) {
            sensorManager.disconnect()
        }
        super.onDestroy()
    }

    override fun onCapabilityChanged(capabilityInfo: CapabilityInfo) {
        if (capabilityInfo.name == WearTransportPaths.CAPABILITY_PHONE_RELAY_NODE) {
            if (capabilityInfo.nodes.isNotEmpty()) {
                runtime.markPhoneReachable(true)
                runtime.triggerReconnectFlush()
            } else {
                runtime.refreshPhoneReachabilityAsync()
            }
        }
    }

    private fun bindViews() {
        rootWatchContainer = findViewById(R.id.root_watch_container)
        ringView = findViewById(R.id.wear_ring_view)
        safeContentContainer = findViewById(R.id.safe_content_container)

        panelMonitoringActive = findViewById(R.id.panel_monitoring_active)
        panelStatusAction = findViewById(R.id.panel_status_action)
        panelWorkoutAlert = findViewById(R.id.panel_workout_alert)
        panelWorkoutFinishConfirm = findViewById(R.id.panel_workout_finish_confirm)
        panelLastHour = findViewById(R.id.panel_last_hour)
        panelWorkoutMonitoring = findViewById(R.id.panel_workout_monitoring)

        ivStatusIcon = findViewById(R.id.iv_status_icon)
        tvStatusTitle = findViewById(R.id.tv_status_title)
        tvStatusSubtitle = findViewById(R.id.tv_status_subtitle)
        btnStatusAction = findViewById(R.id.btn_status_action)
        tvStatusActionLabel = findViewById(R.id.tv_status_action_label)
        progressStatusAction = findViewById(R.id.progress_status_action)

        tvAlertHrValue = findViewById(R.id.tv_alert_hr_value)
        btnAlertYes = findViewById(R.id.btn_alert_yes)
        tvAlertYesLabel = findViewById(R.id.tv_alert_yes_label)
        progressAlertYes = findViewById(R.id.progress_alert_yes)
        btnAlertNo = findViewById(R.id.btn_alert_no)
        tvAlertNoLabel = findViewById(R.id.tv_alert_no_label)
        progressAlertNo = findViewById(R.id.progress_alert_no)

        tvLastHourMedianValue = findViewById(R.id.tv_last_hour_median_value)
        cardLastHourSummary = findViewById(R.id.card_last_hour_summary)
        tvLastHourMinValue = findViewById(R.id.tv_last_hour_min_value)
        tvLastHourMaxValue = findViewById(R.id.tv_last_hour_max_value)
        dividerLastHourSpo2 = findViewById(R.id.divider_last_hour_spo2)
        colLastHourSpo2 = findViewById(R.id.col_last_hour_spo2)
        tvLastHourSpo2Label = findViewById(R.id.tv_last_hour_spo2_label)
        tvLastHourSpo2Value = findViewById(R.id.tv_last_hour_spo2_value)
        tvLastHourFooter = findViewById(R.id.tv_last_hour_footer)

        tvWorkoutTimer = findViewById(R.id.tv_workout_timer)
        tvWorkoutLiveBpm = findViewById(R.id.tv_workout_live_bpm)
        cardWorkoutSummary = findViewById(R.id.card_workout_summary)
        tvWorkoutMinValue = findViewById(R.id.tv_workout_min_value)
        tvWorkoutAvgValue = findViewById(R.id.tv_workout_avg_value)
        tvWorkoutMaxValue = findViewById(R.id.tv_workout_max_value)
        btnWorkoutFinish = findViewById(R.id.btn_workout_finish)
        tvWorkoutFinishLabel = findViewById(R.id.tv_workout_finish_label)
        progressWorkoutFinish = findViewById(R.id.progress_workout_finish)

        btnFinishConfirmYes = findViewById(R.id.btn_finish_confirm_yes)
        tvFinishConfirmYesLabel = findViewById(R.id.tv_finish_confirm_yes_label)
        progressFinishConfirmYes = findViewById(R.id.progress_finish_confirm_yes)
        btnFinishConfirmCancel = findViewById(R.id.btn_finish_confirm_cancel)
    }

    /**
     * Applies exact circular safe-area padding & proportional element widths matching both
     * designer specs so every screen fits cleanly with zero scrolling or bezel clipping.
     */
    private fun applyDynamicRoundGeometry() {
        rootWatchContainer.addOnLayoutChangeListener { _, left, top, right, bottom, _, _, _, _ ->
            val diameter = min(right - left, bottom - top)
            if (diameter <= 0 || diameter == lastSizedDiameterPx) return@addOnLayoutChangeListener
            lastSizedDiameterPx = diameter

            val safeInsetPx = (diameter * SAFE_AREA_INSET_FRACTION).roundToInt()
            safeContentContainer.setPadding(safeInsetPx, safeInsetPx, safeInsetPx, safeInsetPx)

            val maxSafeInnerWidth = (diameter - safeInsetPx * 2).coerceAtLeast(1)
            setViewWidth(btnStatusAction, (diameter * STATUS_CAPSULE_WIDTH_FRACTION).roundToInt().coerceAtMost(maxSafeInnerWidth))
            setViewWidth(btnAlertYes, (diameter * ALERT_YES_CAPSULE_WIDTH_FRACTION).roundToInt().coerceAtMost(maxSafeInnerWidth))
            setViewWidth(btnAlertNo, (diameter * ALERT_NO_CAPSULE_WIDTH_FRACTION).roundToInt().coerceAtMost(maxSafeInnerWidth))
            setViewWidth(btnFinishConfirmYes, (diameter * FINISH_CONFIRM_YES_WIDTH_FRACTION).roundToInt().coerceAtMost(maxSafeInnerWidth))
            setViewWidth(btnFinishConfirmCancel, (diameter * FINISH_CONFIRM_CANCEL_WIDTH_FRACTION).roundToInt().coerceAtMost(maxSafeInnerWidth))

            // Balanced circular safe-area geometry so capsules & bottom CTA sit strictly INSIDE the cyan ring
            // with zero bezel/ring overlap and zero clipping on Galaxy Watch8 Classic (438x438 @ 340dpi = 206dp)
            val horizInsetPx = (diameter * TELEMETRY_HORIZ_INSET_FRACTION).roundToInt()
            val maxTelemetryWidth = (diameter - horizInsetPx * 2).coerceAtLeast(1)
            panelLastHour.setPadding(
                horizInsetPx,
                (diameter * LAST_HOUR_TOP_MARGIN_FRACTION).roundToInt(),
                horizInsetPx,
                (diameter * LAST_HOUR_BOTTOM_MARGIN_FRACTION).roundToInt(),
            )
            setViewWidth(
                cardLastHourSummary,
                (diameter * LAST_HOUR_CAPSULE_WIDTH_FRACTION).roundToInt().coerceAtMost(maxTelemetryWidth),
            )

            panelWorkoutMonitoring.setPadding(
                horizInsetPx,
                (diameter * WORKOUT_TOP_MARGIN_FRACTION).roundToInt(),
                horizInsetPx,
                (diameter * WORKOUT_BOTTOM_MARGIN_FRACTION).roundToInt(),
            )
            setViewWidth(
                cardWorkoutSummary,
                (diameter * WORKOUT_CAPSULE_WIDTH_FRACTION).roundToInt().coerceAtMost(maxTelemetryWidth),
            )
            setViewWidth(
                btnWorkoutFinish,
                (diameter * WORKOUT_FINISH_WIDTH_FRACTION).roundToInt().coerceAtMost(maxTelemetryWidth),
            )

            val diameterDp = diameter / resources.displayMetrics.density
            if (diameterDp < 215f) {
                tvLastHourMedianValue.setTextSize(TypedValue.COMPLEX_UNIT_SP, 42f)
                tvWorkoutLiveBpm.setTextSize(TypedValue.COMPLEX_UNIT_SP, 38f)
                tvWorkoutTimer.setTextSize(TypedValue.COMPLEX_UNIT_SP, 18.5f)
            } else {
                tvLastHourMedianValue.setTextSize(TypedValue.COMPLEX_UNIT_SP, 46f)
                tvWorkoutLiveBpm.setTextSize(TypedValue.COMPLEX_UNIT_SP, 44f)
                tvWorkoutTimer.setTextSize(TypedValue.COMPLEX_UNIT_SP, 21f)
            }
        }
    }

    private fun setViewWidth(view: View, widthPx: Int) {
        val lp = view.layoutParams
        if (lp.width != widthPx) {
            lp.width = widthPx
            view.layoutParams = lp
        }
    }

    private fun bindClickListeners() {
        btnStatusAction.setOnClickListener { view ->
            if (isStatusActionBusy.value) return@setOnClickListener
            view.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            when (val state = currentBaseState) {
                is WearCompanionUiState.PermissionRequired -> requestMissingPermissions()
                is WearCompanionUiState.Disconnected -> retryPhoneReconnect()
                is WearCompanionUiState.SensorsPaused -> {
                    if (state.hasSdkResolution) {
                        sensorManager.resolveConnectionError(this)
                    } else if (state.pendingFgsRecovery) {
                        resumePendingAuthorizedMonitoring()
                    }
                }
                else -> Unit
            }
        }

        btnAlertYes.setOnClickListener { view ->
            val alertState = currentBaseState as? WearCompanionUiState.WorkoutAlert ?: return@setOnClickListener
            if (alertState.isSubmitting) return@setOnClickListener
            view.performHapticFeedback(HapticFeedbackConstants.CONFIRM)
            submitWorkoutAlertAnswer(alertState.request, isWorkout = true)
        }

        btnAlertNo.setOnClickListener { view ->
            val alertState = currentBaseState as? WearCompanionUiState.WorkoutAlert ?: return@setOnClickListener
            if (alertState.isSubmitting) return@setOnClickListener
            view.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            submitWorkoutAlertAnswer(alertState.request, isWorkout = false)
        }

        // WEAR-UI-01 TASK B: Short tap on Finish opens compact confirmation (Finish workout? -> Yes / Cancel)
        btnWorkoutFinish.setOnClickListener { view ->
            val uiSnap = runtime.uiRuntimeState.value
            val activeSession = uiSnap.activeWorkoutSession ?: return@setOnClickListener
            if (uiSnap.workoutFinishInFlightSessionId == activeSession.sessionId) return@setOnClickListener
            view.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            statusFlow.openFinishConfirmation()
            bumpUiRefresh()
        }

        btnFinishConfirmYes.setOnClickListener { view ->
            val uiSnap = runtime.uiRuntimeState.value
            val activeSession = uiSnap.activeWorkoutSession ?: return@setOnClickListener
            if (uiSnap.workoutFinishInFlightSessionId == activeSession.sessionId) return@setOnClickListener
            view.performHapticFeedback(HapticFeedbackConstants.CONFIRM)
            val savedLocally = runtime.requestFinishActiveWorkout(activeSession.sessionId)
            if (savedLocally) {
                // Local finish record confirmed persisted -> close confirmation & Workout immediately.
                statusFlow.cancelFinishConfirmation()
            }
            bumpUiRefresh()
        }

        btnFinishConfirmCancel.setOnClickListener { view ->
            val uiSnap = runtime.uiRuntimeState.value
            val activeSession = uiSnap.activeWorkoutSession
            if (activeSession != null && uiSnap.workoutFinishInFlightSessionId == activeSession.sessionId) {
                return@setOnClickListener
            }
            view.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            statusFlow.cancelFinishConfirmation()
            bumpUiRefresh()
        }
    }

    private fun handleIntent(intent: Intent?, isColdLaunch: Boolean) {
        when (intent?.action) {
            WearNotificationManager.ACTION_OPEN_WORKOUT_ALERT -> {
                val requestId = intent.getStringExtra(WearNotificationManager.EXTRA_REQUEST_ID)?.trim().orEmpty()
                val episodeId = intent.getStringExtra(WearNotificationManager.EXTRA_EPISODE_ID)?.trim().orEmpty()
                val triggerPulse = intent.getIntExtra(WearNotificationManager.EXTRA_TRIGGER_PULSE, 0)
                val baselinePulse = intent.getIntExtra(WearNotificationManager.EXTRA_BASELINE_PULSE, 70)
                val expiresAtUtcMs = intent.getLongExtra(WearNotificationManager.EXTRA_EXPIRES_AT_MS, 0L)
                val emergencyChatId = intent.getStringExtra(WearNotificationManager.EXTRA_EMERGENCY_CHAT_ID)
                    ?.trim()
                    ?.ifBlank { null }

                if (requestId.isNotEmpty() && episodeId.isNotEmpty() && triggerPulse > 0) {
                    val req = WearWorkoutConfirmationRequest(
                        requestId = requestId,
                        episodeId = episodeId,
                        triggerPulse = triggerPulse,
                        baselinePulse = baselinePulse,
                        measuredAtUtcMs = System.currentTimeMillis(),
                        expiresAtUtcMs = expiresAtUtcMs,
                        emergencyChatId = emergencyChatId,
                    )
                    if (runtime.restoreWorkoutConfirmationFromNotificationTap(req)) {
                        openedWorkoutAlert.value = req
                        statusFlow.onAppOpened(directOpenAlert = true)
                    }
                }
            }
            WearNotificationManager.ACTION_OPEN_WORKOUT_MONITORING -> {
                // TASK D: Tapping ongoing Workout notification opens Workout Monitoring directly.
                statusFlow.onAppOpened(directOpenWorkout = true)
                wasStoppedInBackground = false
                bumpUiRefresh()
            }
            else -> {
                if (isColdLaunch || wasStoppedInBackground) {
                    statusFlow.onAppOpened(directOpenWorkout = false, directOpenAlert = false)
                    wasStoppedInBackground = false
                    bumpUiRefresh()
                }
            }
        }
    }

    private suspend fun processUiUpdate(input: CombinedUiInputs) {
        val nowUtcMs = System.currentTimeMillis()
        val elapsedMs = SystemClock.elapsedRealtime()

        val baseState = WearCompanionUiStateResolver.resolve(
            sensor = input.sensor,
            transport = input.transport,
            openedWorkoutAlertRequest = input.openedAlert,
            nowUtcMs = nowUtcMs,
        )

        if (openedWorkoutAlert.value != null && baseState !is WearCompanionUiState.WorkoutAlert) {
            openedWorkoutAlert.value = null
            lastTappedAlertIsWorkout = null
        }

        val activeWorkout = input.uiRuntime.activeWorkoutSession?.takeIf {
            it.patientHash == input.transport.boundPatientHash
        }
        val hasPendingFinish = input.uiRuntime.workoutFinishDeferredSessionId != null &&
            (activeWorkout == null || input.uiRuntime.workoutFinishDeferredSessionId == activeWorkout.sessionId)
        val showWorkoutUi = activeWorkout != null && !hasPendingFinish
        val flowOutput = statusFlow.resolve(
            baseState = baseState,
            hasActiveWorkoutSession = showWorkoutUi,
            elapsedRealtimeMs = elapsedMs,
        )

        if (input.uiRuntime.workoutFinishErrorNonce != lastObservedFinishErrorNonce) {
            lastObservedFinishErrorNonce = input.uiRuntime.workoutFinishErrorNonce
            val errMsg = input.uiRuntime.workoutFinishErrorMessage
            if (!errMsg.isNullOrBlank()) {
                android.widget.Toast.makeText(this, errMsg, android.widget.Toast.LENGTH_SHORT).show()
            }
        }

        currentBaseState = baseState
        currentDestination = flowOutput.destination

        // Schedule exact auto-advance from MonitoringActive (1.1s cold open / 1.5s reconnect)
        scheduleAutoAdvanceIfNeeded(flowOutput.pendingAutoAdvanceDelayMs)

        when (flowOutput.destination) {
            WearScreenDestination.LAST_HOUR -> {
                val stats = loadLastHourStats(
                    revision = input.uiRuntime.metricsRevision,
                    patientHash = input.transport.boundPatientHash,
                    cycleId = runtime.queueStore.getBoundCycleId(),
                    nowUtcMs = nowUtcMs,
                )
                bindLastHourPanel(
                    stats = stats,
                    sensor = input.sensor,
                    monitoringConfirmedActive = baseState is WearCompanionUiState.MonitoringActive,
                    hasPendingSync = hasPendingFinish,
                    nowUtcMs = nowUtcMs,
                )
            }
            WearScreenDestination.WORKOUT_MONITORING,
            WearScreenDestination.WORKOUT_FINISH_CONFIRM -> {
                if (activeWorkout != null) {
                    val workoutStats = loadWorkoutStats(
                        revision = input.uiRuntime.metricsRevision,
                        session = activeWorkout,
                        patientHash = input.transport.boundPatientHash,
                        cycleId = runtime.queueStore.getBoundCycleId(),
                    )
                    val liveBpm = WorkoutSessionStatsCalculator.resolveLiveWorkoutBpm(
                        latestSample = input.uiRuntime.latestValidHr,
                        isHeartRateTracking = input.sensor.isHeartRateTracking,
                        nowUtcMs = nowUtcMs,
                    )
                    val isFinishing = input.uiRuntime.workoutFinishInFlightSessionId == activeWorkout.sessionId
                    bindWorkoutMonitoringPanel(
                        session = activeWorkout,
                        liveBpm = liveBpm,
                        stats = workoutStats,
                        nowUtcMs = nowUtcMs,
                        isFinishSubmitting = isFinishing,
                    )
                    bindWorkoutFinishConfirmPanel(isFinishSubmitting = isFinishing)
                }
            }
            else -> Unit
        }

        renderDestination(
            destination = flowOutput.destination,
            transitionStyle = flowOutput.transitionStyle,
            baseState = baseState,
            actionBusy = input.actionBusy,
            hasPendingSync = hasPendingFinish,
        )

        // Trigger approved subtle Ambient Ring pulses without altering sensor/transport cadence
        val lastSentMs = input.transport.lastBatchSentAtUtcMs
        val lastAckMs = input.transport.lastTelemetryAckAtUtcMs
        val batchSentChanged = lastSentMs != null && lastSentMs != lastObservedBatchSentMs
        val ackChanged = lastAckMs != null && lastAckMs != lastObservedTelemetryAckMs
        if (lastSentMs != null) lastObservedBatchSentMs = lastSentMs
        if (lastAckMs != null) lastObservedTelemetryAckMs = lastAckMs

        if ((batchSentChanged || ackChanged) &&
            (flowOutput.destination == WearScreenDestination.MONITORING_ACTIVE ||
                flowOutput.destination == WearScreenDestination.LAST_HOUR)
        ) {
            ringView.triggerTelemetryPulse()
        }

        val latestHrTs = input.uiRuntime.latestValidHr?.measuredAtUtcMs
        val hrChanged = latestHrTs != null && latestHrTs != lastObservedWorkoutHrMs
        if (latestHrTs != null) lastObservedWorkoutHrMs = latestHrTs
        if (hrChanged && flowOutput.destination == WearScreenDestination.WORKOUT_MONITORING) {
            ringView.triggerWorkoutHrPulse()
        }
    }

    private suspend fun loadLastHourStats(
        revision: Long,
        patientHash: String?,
        cycleId: String?,
        nowUtcMs: Long,
    ): LastHourSummarySnapshot {
        val bucket15s = nowUtcMs / 15_000L
        val key = "$revision|${patientHash.orEmpty()}|${cycleId.orEmpty()}|$bucket15s"
        if (key == cachedLastHourKey) {
            return cachedLastHourStats
        }
        val computed = withContext(Dispatchers.IO) {
            runtime.uiHistoryStore.queryLastHourSummary(
                patientHash = patientHash,
                cycleId = cycleId,
                nowUtcMs = nowUtcMs,
            )
        }
        cachedLastHourKey = key
        cachedLastHourStats = computed
        return computed
    }

    private suspend fun loadWorkoutStats(
        revision: Long,
        session: ActiveWearWorkoutSession,
        patientHash: String?,
        cycleId: String?,
    ): WorkoutUiStatsSnapshot {
        val key = "$revision|${session.sessionId}|${session.startedAtUtcMs}|${session.seedStats?.count ?: 0}|${patientHash.orEmpty()}|${cycleId.orEmpty()}"
        if (key == cachedWorkoutStatsKey) {
            return cachedWorkoutStats
        }
        val computed = withContext(Dispatchers.IO) {
            runtime.uiHistoryStore.queryWorkoutStats(
                session = session,
                expectedPatientHash = patientHash,
                expectedCycleId = cycleId,
            )
        }
        cachedWorkoutStatsKey = key
        cachedWorkoutStats = computed
        return computed
    }

    private fun bindLastHourPanel(
        stats: LastHourSummarySnapshot,
        sensor: SensorDiagnosticsSnapshot,
        monitoringConfirmedActive: Boolean,
        hasPendingSync: Boolean = false,
        nowUtcMs: Long = System.currentTimeMillis(),
    ) {
        tvLastHourMedianValue.text = stats.medianHrBpm?.toString() ?: "--"
        bindStatValue(tvLastHourMinValue, stats.minHrBpm?.toString())
        bindStatValue(tvLastHourMaxValue, stats.maxHrBpm?.toString())

        // Spec §4 + SpO2 Addendum: Display latest valid SpO2 from hourly Samsung Health /
        // Health Connect sync (or Mode 2 spot SpO2) ONLY when original measurement timestamp is
        // within the last 60 minutes; display `--` when absent or older than 60 minutes.
        val spo2UnsupportedOnDevice =
            sensor.connectionState == SdkConnectionState.CONNECTED && !sensor.availability.hasSpO2
        if (spo2UnsupportedOnDevice && stats.latestSpo2Percent == null) {
            dividerLastHourSpo2.visibility = View.GONE
            colLastHourSpo2.visibility = View.GONE
        } else {
            dividerLastHourSpo2.visibility = View.VISIBLE
            colLastHourSpo2.visibility = View.VISIBLE
            tvLastHourSpo2Label.text = "SpO2"
            val spo2Text = stats.latestSpo2Percent?.let { "$it%" }
            bindStatValue(tvLastHourSpo2Value, spo2Text)
        }

        // TASK A + Final Remediation (#4): Show subtle "Sync pending" until Backend confirms deferred finish;
        // otherwise show "Aegis active" strictly when monitoring is genuinely active.
        if (hasPendingSync) {
            tvLastHourFooter.text = "Sync pending"
            tvLastHourFooter.visibility = View.VISIBLE
        } else {
            tvLastHourFooter.text = "Aegis active"
            tvLastHourFooter.visibility = if (monitoringConfirmedActive) View.VISIBLE else View.INVISIBLE
        }
    }

    private fun bindWorkoutMonitoringPanel(
        session: ActiveWearWorkoutSession,
        liveBpm: Int?,
        stats: WorkoutUiStatsSnapshot,
        nowUtcMs: Long,
        isFinishSubmitting: Boolean,
    ) {
        tvWorkoutTimer.text = WorkoutSessionStatsCalculator.formatElapsedHhMmSs(
            startedAtUtcMs = session.startedAtUtcMs,
            nowUtcMs = nowUtcMs,
        )
        tvWorkoutLiveBpm.text = liveBpm?.toString() ?: "--"
        bindStatValue(tvWorkoutMinValue, stats.minBpm?.toString())
        bindStatValue(tvWorkoutAvgValue, stats.avgBpm?.toString())
        bindStatValue(tvWorkoutMaxValue, stats.maxBpm?.toString())

        btnWorkoutFinish.isEnabled = !isFinishSubmitting
        btnWorkoutFinish.alpha = if (isFinishSubmitting) 0.85f else 1f
        tvWorkoutFinishLabel.visibility = if (isFinishSubmitting) View.INVISIBLE else View.VISIBLE
        progressWorkoutFinish.visibility = if (isFinishSubmitting) View.VISIBLE else View.GONE
    }

    private fun bindWorkoutFinishConfirmPanel(isFinishSubmitting: Boolean) {
        btnFinishConfirmYes.isEnabled = !isFinishSubmitting
        btnFinishConfirmCancel.isEnabled = !isFinishSubmitting
        btnFinishConfirmYes.alpha = if (isFinishSubmitting) 0.85f else 1f
        btnFinishConfirmCancel.alpha = if (isFinishSubmitting) 0.45f else 1f
        tvFinishConfirmYesLabel.visibility = if (isFinishSubmitting) View.INVISIBLE else View.VISIBLE
        progressFinishConfirmYes.visibility = if (isFinishSubmitting) View.VISIBLE else View.GONE
    }

    private fun bindStatValue(view: TextView, formattedValue: String?) {
        if (formattedValue != null) {
            view.text = formattedValue
            view.setTextColor(COLOR_VALUE_WHITE)
        } else {
            view.text = "--"
            view.setTextColor(COLOR_VALUE_MUTED)
        }
    }

    private fun renderDestination(
        destination: WearScreenDestination,
        transitionStyle: WearTransitionStyle,
        baseState: WearCompanionUiState,
        actionBusy: Boolean,
        hasPendingSync: Boolean = false,
    ) {
        val targetPanel: View = when (destination) {
            WearScreenDestination.MONITORING_ACTIVE -> {
                ringView.setMode(AegisWearRingView.Mode.MONITORING_ACTIVE)
                panelMonitoringActive
            }
            WearScreenDestination.LAST_HOUR -> {
                // Shared parent Ambient Ring stays in MONITORING_ACTIVE (never recreated or reset)
                ringView.setMode(AegisWearRingView.Mode.MONITORING_ACTIVE)
                panelLastHour
            }
            WearScreenDestination.WORKOUT_MONITORING -> {
                ringView.setMode(AegisWearRingView.Mode.WORKOUT_MONITORING)
                panelWorkoutMonitoring
            }
            WearScreenDestination.WORKOUT_FINISH_CONFIRM -> {
                ringView.setMode(AegisWearRingView.Mode.WORKOUT_MONITORING)
                panelWorkoutFinishConfirm
            }
            WearScreenDestination.WORKOUT_ALERT -> {
                ringView.setMode(AegisWearRingView.Mode.WORKOUT_ALERT)
                val alertState = baseState as? WearCompanionUiState.WorkoutAlert
                if (alertState != null) {
                    tvAlertHrValue.text = alertState.request.triggerPulse.toString()
                    bindAlertButtons(isSubmitting = alertState.isSubmitting)
                }
                panelWorkoutAlert
            }
            WearScreenDestination.DISCONNECTED -> {
                ringView.setMode(AegisWearRingView.Mode.STATUS_WARNING)
                ivStatusIcon.setImageResource(R.drawable.ic_wear_bt_disconnected)
                tvStatusTitle.text = "Disconnected"
                tvStatusSubtitle.text = if (hasPendingSync) {
                    "Phone unreachable\nSync pending"
                } else {
                    "Phone unreachable"
                }
                bindStatusActionButton(label = "Retry", busy = actionBusy)
                panelStatusAction
            }
            WearScreenDestination.PERMISSION_REQUIRED -> {
                ringView.setMode(AegisWearRingView.Mode.STATUS_WARNING)
                ivStatusIcon.setImageResource(R.drawable.ic_wear_permission)
                tvStatusTitle.text = "Permission\nRequired"
                tvStatusSubtitle.text = "Sensor access needed"
                bindStatusActionButton(label = "Grant", busy = false)
                panelStatusAction
            }
            WearScreenDestination.SENSORS_PAUSED -> {
                ringView.setMode(AegisWearRingView.Mode.STATUS_WARNING)
                ivStatusIcon.setImageResource(R.drawable.ic_wear_sensor_paused)
                val paused = baseState as? WearCompanionUiState.SensorsPaused
                if (paused?.hasSdkResolution == true) {
                    tvStatusTitle.text = "Sensor\nIssue"
                    tvStatusSubtitle.text = "Sensor service issue"
                    btnStatusAction.visibility = View.VISIBLE
                    bindStatusActionButton(label = "Resolve", busy = actionBusy)
                } else if (paused?.pendingFgsRecovery == true) {
                    tvStatusTitle.text = "Monitoring\nPaused"
                    tvStatusSubtitle.text = "Tap to resume"
                    btnStatusAction.visibility = View.VISIBLE
                    bindStatusActionButton(label = "Resume", busy = actionBusy)
                } else {
                    tvStatusTitle.text = "Standby"
                    tvStatusSubtitle.text = "Waiting for AEGIS"
                    btnStatusAction.visibility = View.GONE
                }
                panelStatusAction
            }
        }

        if (transitionStyle == WearTransitionStyle.WORKOUT_EXIT_250_HAPTIC && activePanel !== targetPanel) {
            rootWatchContainer.performHapticFeedback(HapticFeedbackConstants.CONFIRM)
        }
        switchVisiblePanel(targetPanel, transitionStyle)
    }

    private fun scheduleAutoAdvanceIfNeeded(delayMs: Long?) {
        if (delayMs == null || delayMs <= 0L || !isActivityResumed) {
            autoAdvanceJob?.cancel()
            autoAdvanceJob = null
            return
        }
        if (autoAdvanceJob?.isActive == true) return
        autoAdvanceJob = lifecycleScope.launch {
            delay(delayMs)
            autoAdvanceJob = null
            if (isActivityResumed) {
                bumpUiRefresh()
            }
        }
    }

    /**
     * Lightweight foreground-only UI refresh loop (strictly active ONLY while Activity is RESUMED).
     * Drives the 1s HH:MM:SS workout timer & 15s live-BPM staleness check during Workout Monitoring,
     * and rolling 60-minute window expiry on Last Hour — never polls sensors or acquires WakeLocks.
     */
    private fun startForegroundUiTicker() {
        uiTickerJob?.cancel()
        uiTickerJob = lifecycleScope.launch {
            var elapsedSecCounter = 0
            while (isActive && isActivityResumed) {
                delay(1_000L)
                elapsedSecCounter += 1
                when (currentDestination) {
                    WearScreenDestination.WORKOUT_MONITORING,
                    WearScreenDestination.WORKOUT_FINISH_CONFIRM -> bumpUiRefresh()
                    WearScreenDestination.LAST_HOUR -> {
                        if (elapsedSecCounter % 15 == 0) {
                            bumpUiRefresh()
                        }
                    }
                    else -> Unit
                }
            }
        }
    }

    private fun bumpUiRefresh() {
        uiRefreshTrigger.value = uiRefreshTrigger.value + 1L
    }

    private fun requestMissingPermissions() {
        val missing = sensorManager.missingPermissions()
        if (missing.isNotEmpty()) {
            permissionLauncher.launch(missing.toTypedArray())
        } else {
            sensorManager.refreshPermissions()
        }
    }

    private fun retryPhoneReconnect() {
        lifecycleScope.launch {
            isStatusActionBusy.value = true
            try {
                val reachable = runtime.refreshPhoneReachability()
                runtime.ensureSdkConnected()
                if (reachable) {
                    runtime.triggerReconnectFlush()
                }
                delay(450L)
            } finally {
                isStatusActionBusy.value = false
            }
        }
    }

    private fun resumePendingAuthorizedMonitoring() {
        lifecycleScope.launch {
            isStatusActionBusy.value = true
            try {
                runtime.resumePendingAuthorizedMonitoringFromForeground()
                delay(350L)
            } finally {
                isStatusActionBusy.value = false
            }
        }
    }

    private fun submitWorkoutAlertAnswer(
        req: WearWorkoutConfirmationRequest,
        isWorkout: Boolean,
    ) {
        lastTappedAlertIsWorkout = isWorkout
        runtime.handleWearWorkoutConfirmationTap(
            requestId = req.requestId,
            episodeId = req.episodeId,
            isWorkout = isWorkout,
            expiresAtUtcMs = req.expiresAtUtcMs,
            emergencyChatId = req.emergencyChatId,
            onFinished = {},
        )
    }

    private fun bindStatusActionButton(label: String, busy: Boolean) {
        btnStatusAction.visibility = View.VISIBLE
        btnStatusAction.isEnabled = !busy
        btnStatusAction.alpha = if (busy) 0.85f else 1f
        tvStatusActionLabel.text = label
        tvStatusActionLabel.visibility = if (busy) View.INVISIBLE else View.VISIBLE
        progressStatusAction.visibility = if (busy) View.VISIBLE else View.GONE
    }

    private fun bindAlertButtons(isSubmitting: Boolean) {
        btnAlertYes.isEnabled = !isSubmitting
        btnAlertNo.isEnabled = !isSubmitting

        val showYesSpinner = isSubmitting && lastTappedAlertIsWorkout != false
        val showNoSpinner = isSubmitting && lastTappedAlertIsWorkout == false

        tvAlertYesLabel.visibility = if (showYesSpinner) View.INVISIBLE else View.VISIBLE
        progressAlertYes.visibility = if (showYesSpinner) View.VISIBLE else View.GONE
        btnAlertYes.alpha = if (isSubmitting && !showYesSpinner) 0.45f else 1f

        tvAlertNoLabel.visibility = if (showNoSpinner) View.INVISIBLE else View.VISIBLE
        progressAlertNo.visibility = if (showNoSpinner) View.VISIBLE else View.GONE
        btnAlertNo.alpha = if (isSubmitting && !showNoSpinner) 0.45f else 1f
    }

    private fun switchVisiblePanel(target: View, style: WearTransitionStyle) {
        val current = activePanel
        if (current === target) {
            if (target.visibility != View.VISIBLE) {
                target.visibility = View.VISIBLE
                target.alpha = 1f
                target.scaleX = 1f
                target.scaleY = 1f
            }
            return
        }
        activePanel = target

        val allPanels = listOf(
            panelMonitoringActive,
            panelStatusAction,
            panelWorkoutAlert,
            panelWorkoutFinishConfirm,
            panelLastHour,
            panelWorkoutMonitoring,
        )
        if (current == null || style == WearTransitionStyle.INSTANT) {
            for (panel in allPanels) {
                panel.animate().cancel()
                panel.visibility = if (panel === target) View.VISIBLE else View.GONE
                panel.alpha = if (panel === target) 1f else 0f
                panel.scaleX = 1f
                panel.scaleY = 1f
            }
            return
        }

        for (panel in allPanels) {
            if (panel !== target && panel !== current) {
                panel.animate().cancel()
                panel.visibility = View.GONE
                panel.alpha = 0f
                panel.scaleX = 1f
                panel.scaleY = 1f
            }
        }

        val durationMs = style.durationMs
        val useCubicScale = style == WearTransitionStyle.MONITORING_TO_LAST_HOUR_300_SCALE
        val interpolator = if (useCubicScale) EASE_OUT_CUBIC else EASE_OUT

        current.animate().cancel()
        current.animate()
            .alpha(0f)
            .setDuration(durationMs)
            .setInterpolator(interpolator)
            .withEndAction {
                if (activePanel !== current) {
                    current.visibility = View.GONE
                    current.scaleX = 1f
                    current.scaleY = 1f
                }
            }
            .start()

        target.animate().cancel()
        target.alpha = 0f
        target.scaleX = if (useCubicScale) 0.96f else 1f
        target.scaleY = if (useCubicScale) 0.96f else 1f
        target.visibility = View.VISIBLE
        target.animate()
            .alpha(1f)
            .scaleX(1f)
            .scaleY(1f)
            .setDuration(durationMs)
            .setInterpolator(interpolator)
            .start()
    }

    companion object {
        private const val SAFE_AREA_INSET_FRACTION = 0.09f // Spec: 8-10%
        private const val TELEMETRY_HORIZ_INSET_FRACTION = 0.09f // Spec: 8-10%
        private const val LAST_HOUR_TOP_MARGIN_FRACTION = 0.10f
        private const val LAST_HOUR_BOTTOM_MARGIN_FRACTION = 0.09f
        private const val LAST_HOUR_CAPSULE_WIDTH_FRACTION = 0.76f

        private const val WORKOUT_TOP_MARGIN_FRACTION = 0.095f
        private const val WORKOUT_BOTTOM_MARGIN_FRACTION = 0.09f
        private const val WORKOUT_CAPSULE_WIDTH_FRACTION = 0.76f
        private const val WORKOUT_FINISH_WIDTH_FRACTION = 0.45f // Spec: 44-48%

        private const val STATUS_CAPSULE_WIDTH_FRACTION = 0.62f // Spec: 58-64%
        private const val ALERT_YES_CAPSULE_WIDTH_FRACTION = 0.78f // Spec: 76-80%
        private const val ALERT_NO_CAPSULE_WIDTH_FRACTION = 0.64f // Spec: 62-66%
        private const val FINISH_CONFIRM_YES_WIDTH_FRACTION = 0.66f
        private const val FINISH_CONFIRM_CANCEL_WIDTH_FRACTION = 0.56f

        private const val COLOR_VALUE_WHITE = 0xFFFFFFFF.toInt()
        private const val COLOR_VALUE_AGED = 0xFFCBD5E1.toInt()
        private const val COLOR_VALUE_MUTED = 0xFF687385.toInt()

        private val EASE_OUT = DecelerateInterpolator()
        private val EASE_OUT_CUBIC = PathInterpolator(0.33f, 1f, 0.68f, 1f)
    }
}
