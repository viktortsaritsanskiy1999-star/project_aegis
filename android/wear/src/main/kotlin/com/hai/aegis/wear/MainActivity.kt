package com.hai.aegis.wear

import android.content.Intent
import android.os.Bundle
import android.view.HapticFeedbackConstants
import android.view.View
import android.widget.FrameLayout
import android.widget.ImageView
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
import com.hai.aegis.wear.service.WearNotificationManager
import com.hai.aegis.wear.service.WearSensorForegroundService
import com.hai.aegis.wear.service.WearSensorRuntime
import com.hai.aegis.wear.transport.WearTransportPaths
import com.hai.aegis.wear.transport.WearWorkoutConfirmationRequest
import com.hai.aegis.wear.ui.AegisWearRingView
import com.hai.aegis.wear.ui.WearCompanionUiState
import com.hai.aegis.wear.ui.WearCompanionUiStateResolver
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * Minimalist AEGIS Wear OS Companion APK Activity (Design Specifications 1/2 & 2/2).
 *
 * Displays authentic Companion states (`Monitoring Active`, `Disconnected`, `Permission Required`,
 * `Sensors Paused`) and hosts the circular Live Telemetry Alert (`Workout Confirmation`) screen
 * when opened via 1-tap on the approved Local Wear OS Notification.
 *
 * Power & safety guarantees:
 * - Pure OLED `#000000`, non-scrolling, circular 9% safe area.
 * - Zero `FLAG_KEEP_SCREEN_ON`, zero AOD/timeout/system-setting overrides.
 * - Zero background UI animations: ring animators run ONLY while resumed and visible.
 * - Background `FOREGROUND_SERVICE_HEALTH` monitoring continues untouched when Activity stops.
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

    private lateinit var ivStatusIcon: ImageView
    private lateinit var tvStatusTitle: TextView
    private lateinit var tvStatusSubtitle: TextView
    private lateinit var btnStatusAction: FrameLayout
    private lateinit var tvStatusActionLabel: TextView
    private lateinit var progressStatusAction: ProgressBar

    private lateinit var tvAlertHrValue: TextView
    private lateinit var btnAlertYes: FrameLayout
    private lateinit var tvAlertYesLabel: TextView
    private lateinit var progressAlertYes: ProgressBar
    private lateinit var btnAlertNo: FrameLayout
    private lateinit var tvAlertNoLabel: TextView
    private lateinit var progressAlertNo: ProgressBar

    private val openedWorkoutAlert = MutableStateFlow<WearWorkoutConfirmationRequest?>(null)
    private val isStatusActionBusy = MutableStateFlow(false)

    private var activePanel: View? = null
    private var currentUiState: WearCompanionUiState? = null
    private var lastObservedTelemetryAckMs: Long? = null
    private var lastTappedAlertIsWorkout: Boolean? = null
    private var lastSizedDiameterPx: Int = 0

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions(),
    ) {
        sensorManager.refreshPermissions()
        if (sensorManager.state.value.permissions.allBackgroundGranted) {
            // HR-03A (G-02): Granting permissions MUST NOT self-start FGS, HR tracking, or local alarms
            // in Standby. TECH-01A (Gap #6): resumePendingAuthorizedMonitoringFromForeground() is a strict
            // NO-OP in Standby and ONLY resumes when Backend already authorized hrDesiredActive=true.
            runtime.ensureSdkConnected()
            runtime.refreshPhoneReachabilityAsync()
            runtime.resumePendingAuthorizedMonitoringFromForeground()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        runtime = WearSensorRuntime.getInstance(this)
        sensorManager = runtime.sensorManager
        lastObservedTelemetryAckMs = runtime.transportStatus.value.lastTelemetryAckAtUtcMs

        bindViews()
        applyDynamicRoundGeometry()
        bindClickListeners()
        handleIntent(intent)

        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                combine(
                    sensorManager.state,
                    runtime.transportStatus,
                    openedWorkoutAlert,
                    isStatusActionBusy,
                ) { sensorSnap, transportSnap, openedAlert, actionBusy ->
                    val resolved = WearCompanionUiStateResolver.resolve(
                        sensor = sensorSnap,
                        transport = transportSnap,
                        openedWorkoutAlertRequest = openedAlert,
                        nowUtcMs = System.currentTimeMillis(),
                    )
                    Triple(resolved, transportSnap.lastTelemetryAckAtUtcMs, actionBusy)
                }.collect { (state, lastAckMs, actionBusy) ->
                    // Automatically clear opened alert handle once Backend confirms/dismisses or expires it
                    if (openedWorkoutAlert.value != null && state !is WearCompanionUiState.WorkoutAlert) {
                        openedWorkoutAlert.value = null
                        lastTappedAlertIsWorkout = null
                    }
                    renderUiState(state, actionBusy)

                    // Trigger brief 380 ms cyan glow boost ONLY on actual successful telemetry delivery
                    if (lastAckMs != null &&
                        lastAckMs != lastObservedTelemetryAckMs &&
                        state is WearCompanionUiState.MonitoringActive
                    ) {
                        lastObservedTelemetryAckMs = lastAckMs
                        ringView.triggerTelemetryPulse()
                    } else if (lastAckMs != null) {
                        lastObservedTelemetryAckMs = lastAckMs
                    }
                }
            }
        }

        runtime.ensureSdkConnected()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntent(intent)
    }

    override fun onStart() {
        super.onStart()
        runCatching {
            capabilityClient.addListener(this, WearTransportPaths.CAPABILITY_PHONE_RELAY_NODE)
        }
    }

    override fun onResume() {
        super.onResume()
        sensorManager.refreshPermissions()
        runtime.refreshPhoneReachabilityAsync()
        // TECH-01A Task B (Gap #6): Automatically recover FGS ONLY if Backend previously authorized
        // monitoring (hrDesiredActive=true + bound patient) and background FGS start was blocked.
        // Strictly NO-OP in HR-03A Standby.
        runtime.resumePendingAuthorizedMonitoringFromForeground()
        ringView.setAnimationsEnabled(true)
    }

    override fun onPause() {
        ringView.setAnimationsEnabled(false)
        super.onPause()
    }

    override fun onStop() {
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
    }

    /**
     * Applies exact circular 9% safe-area padding (spec: 8-10%) and proportional capsule widths
     * so every element sits comfortably inside the circular viewport with zero scroll or clipping.
     */
    private fun applyDynamicRoundGeometry() {
        rootWatchContainer.addOnLayoutChangeListener { _, left, top, right, bottom, _, _, _, _ ->
            val diameter = min(right - left, bottom - top)
            if (diameter <= 0 || diameter == lastSizedDiameterPx) return@addOnLayoutChangeListener
            lastSizedDiameterPx = diameter

            val safeInsetPx = (diameter * SAFE_AREA_INSET_FRACTION).roundToInt()
            safeContentContainer.setPadding(safeInsetPx, safeInsetPx, safeInsetPx, safeInsetPx)

            val maxInnerWidth = (diameter - safeInsetPx * 2).coerceAtLeast(1)
            setCapsuleWidth(btnStatusAction, (diameter * STATUS_CAPSULE_WIDTH_FRACTION).roundToInt().coerceAtMost(maxInnerWidth))
            setCapsuleWidth(btnAlertYes, (diameter * ALERT_YES_CAPSULE_WIDTH_FRACTION).roundToInt().coerceAtMost(maxInnerWidth))
            setCapsuleWidth(btnAlertNo, (diameter * ALERT_NO_CAPSULE_WIDTH_FRACTION).roundToInt().coerceAtMost(maxInnerWidth))
        }
    }

    private fun setCapsuleWidth(view: View, widthPx: Int) {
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
            when (val state = currentUiState) {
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
            val alertState = currentUiState as? WearCompanionUiState.WorkoutAlert ?: return@setOnClickListener
            if (alertState.isSubmitting) return@setOnClickListener
            view.performHapticFeedback(HapticFeedbackConstants.CONFIRM)
            submitWorkoutAlertAnswer(alertState.request, isWorkout = true)
        }

        btnAlertNo.setOnClickListener { view ->
            val alertState = currentUiState as? WearCompanionUiState.WorkoutAlert ?: return@setOnClickListener
            if (alertState.isSubmitting) return@setOnClickListener
            view.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            submitWorkoutAlertAnswer(alertState.request, isWorkout = false)
        }
    }

    private fun handleIntent(intent: Intent?) {
        if (intent?.action != WearNotificationManager.ACTION_OPEN_WORKOUT_ALERT) return
        val requestId = intent.getStringExtra(WearNotificationManager.EXTRA_REQUEST_ID)?.trim().orEmpty()
        val episodeId = intent.getStringExtra(WearNotificationManager.EXTRA_EPISODE_ID)?.trim().orEmpty()
        val triggerPulse = intent.getIntExtra(WearNotificationManager.EXTRA_TRIGGER_PULSE, 0)
        val baselinePulse = intent.getIntExtra(WearNotificationManager.EXTRA_BASELINE_PULSE, 70)
        val expiresAtUtcMs = intent.getLongExtra(WearNotificationManager.EXTRA_EXPIRES_AT_MS, 0L)
        val emergencyChatId = intent.getStringExtra(WearNotificationManager.EXTRA_EMERGENCY_CHAT_ID)
            ?.trim()
            ?.ifBlank { null }

        if (requestId.isEmpty() || episodeId.isEmpty() || triggerPulse <= 0) return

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
        }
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

    private fun renderUiState(state: WearCompanionUiState, actionBusy: Boolean) {
        val previousState = currentUiState
        currentUiState = state

        val targetPanel: View
        val transitionDurationMs: Long

        when (state) {
            is WearCompanionUiState.MonitoringActive -> {
                ringView.setMode(AegisWearRingView.Mode.MONITORING_ACTIVE)
                targetPanel = panelMonitoringActive
                transitionDurationMs = if (previousState is WearCompanionUiState.WorkoutAlert) {
                    WORKOUT_ALERT_FADE_MS
                } else {
                    COMPANION_CROSSFADE_MS
                }
            }
            is WearCompanionUiState.Disconnected -> {
                ringView.setMode(AegisWearRingView.Mode.STATUS_WARNING)
                ivStatusIcon.setImageResource(R.drawable.ic_wear_bt_disconnected)
                tvStatusTitle.text = "Disconnected"
                tvStatusSubtitle.text = "Phone unreachable"
                bindStatusActionButton(label = "Retry", busy = actionBusy)
                targetPanel = panelStatusAction
                transitionDurationMs = if (previousState is WearCompanionUiState.WorkoutAlert) {
                    WORKOUT_ALERT_FADE_MS
                } else {
                    COMPANION_CROSSFADE_MS
                }
            }
            is WearCompanionUiState.PermissionRequired -> {
                ringView.setMode(AegisWearRingView.Mode.STATUS_WARNING)
                ivStatusIcon.setImageResource(R.drawable.ic_wear_permission)
                tvStatusTitle.text = "Permission\nRequired"
                tvStatusSubtitle.text = "Sensor access needed"
                bindStatusActionButton(label = "Grant", busy = false)
                targetPanel = panelStatusAction
                transitionDurationMs = if (previousState is WearCompanionUiState.WorkoutAlert) {
                    WORKOUT_ALERT_FADE_MS
                } else {
                    COMPANION_CROSSFADE_MS
                }
            }
            is WearCompanionUiState.SensorsPaused -> {
                ringView.setMode(AegisWearRingView.Mode.STATUS_WARNING)
                ivStatusIcon.setImageResource(R.drawable.ic_wear_sensor_paused)
                if (state.hasSdkResolution) {
                    tvStatusTitle.text = "Sensor\nIssue"
                    tvStatusSubtitle.text = "Sensor service issue"
                    btnStatusAction.visibility = View.VISIBLE
                    bindStatusActionButton(label = "Resolve", busy = actionBusy)
                } else if (state.pendingFgsRecovery) {
                    // TECH-01A Task B (Gap #5/#6): Backend authorized monitoring, but background
                    // FGS start was restricted by OS (e.g. after reboot or background directive).
                    tvStatusTitle.text = "Monitoring\nPaused"
                    tvStatusSubtitle.text = "Tap to resume"
                    btnStatusAction.visibility = View.VISIBLE
                    bindStatusActionButton(label = "Resume", busy = actionBusy)
                } else {
                    // HR-03A §3 (G-03): Passive Standby state — no local Resume button bypass.
                    tvStatusTitle.text = "Standby"
                    tvStatusSubtitle.text = "Waiting for AEGIS"
                    btnStatusAction.visibility = View.GONE
                }
                targetPanel = panelStatusAction
                transitionDurationMs = if (previousState is WearCompanionUiState.WorkoutAlert) {
                    WORKOUT_ALERT_FADE_MS
                } else {
                    COMPANION_CROSSFADE_MS
                }
            }
            is WearCompanionUiState.WorkoutAlert -> {
                ringView.setMode(AegisWearRingView.Mode.WORKOUT_ALERT)
                tvAlertHrValue.text = state.request.triggerPulse.toString()
                bindAlertButtons(isSubmitting = state.isSubmitting)
                targetPanel = panelWorkoutAlert
                transitionDurationMs = WORKOUT_ALERT_FADE_MS
            }
        }

        switchVisiblePanel(targetPanel, transitionDurationMs)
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

    private fun switchVisiblePanel(target: View, durationMs: Long) {
        val current = activePanel
        if (current === target) {
            if (target.visibility != View.VISIBLE) {
                target.visibility = View.VISIBLE
                target.alpha = 1f
            }
            return
        }
        activePanel = target

        val allPanels = listOf(panelMonitoringActive, panelStatusAction, panelWorkoutAlert)
        if (current == null) {
            for (panel in allPanels) {
                panel.animate().cancel()
                panel.visibility = if (panel === target) View.VISIBLE else View.GONE
                panel.alpha = if (panel === target) 1f else 0f
            }
            return
        }

        for (panel in allPanels) {
            if (panel !== target && panel !== current) {
                panel.animate().cancel()
                panel.visibility = View.GONE
                panel.alpha = 0f
            }
        }

        current.animate().cancel()
        current.animate()
            .alpha(0f)
            .setDuration(durationMs)
            .withEndAction {
                if (activePanel !== current) {
                    current.visibility = View.GONE
                }
            }
            .start()

        target.animate().cancel()
        target.alpha = 0f
        target.visibility = View.VISIBLE
        target.animate()
            .alpha(1f)
            .setDuration(durationMs)
            .start()
    }

    companion object {
        private const val SAFE_AREA_INSET_FRACTION = 0.09f // Spec: 8-10%
        private const val STATUS_CAPSULE_WIDTH_FRACTION = 0.62f // Spec: 58-64%
        private const val ALERT_YES_CAPSULE_WIDTH_FRACTION = 0.78f // Spec: 76-80%
        private const val ALERT_NO_CAPSULE_WIDTH_FRACTION = 0.64f // Spec: 62-66%
        private const val COMPANION_CROSSFADE_MS = 250L // Spec: 250 ms
        private const val WORKOUT_ALERT_FADE_MS = 200L // Spec: 200 ms
    }
}
