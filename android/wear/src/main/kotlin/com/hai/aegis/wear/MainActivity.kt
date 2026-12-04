package com.hai.aegis.wear

import android.os.Build
import android.os.Bundle
import android.view.View
import android.view.WindowManager
import android.widget.Button
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.hai.aegis.wear.sensor.SamsungHealthSensorManager
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SensorDiagnosticsSnapshot
import com.hai.aegis.wear.service.WearSensorForegroundService
import com.hai.aegis.wear.service.WearSensorRuntime
import com.hai.aegis.wear.service.WearTransportRuntimeStatus
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/**
 * AEGIS S4-A / S4-B Wear OS Diagnostic & Background Service Control Activity for Galaxy Watch8 Classic.
 *
 * Uses shared [WearSensorRuntime] so background `FOREGROUND_SERVICE_HEALTH` monitoring continues
 * seamlessly when the screen turns off or the user leaves the Activity.
 */
class MainActivity : ComponentActivity() {
    private lateinit var runtime: WearSensorRuntime
    private lateinit var sensorManager: SamsungHealthSensorManager

    private lateinit var tvConnectionStatus: TextView
    private lateinit var tvPermissionsStatus: TextView
    private lateinit var tvErrorBanner: TextView
    private lateinit var btnResolveSdk: Button
    private lateinit var tvCapabilities: TextView
    private lateinit var tvHrSection: TextView
    private lateinit var tvSpo2Section: TextView
    private lateinit var tvTransportStatus: TextView
    private lateinit var btnPermissions: Button
    private lateinit var btnToggleFgs: Button
    private lateinit var btnReconnect: Button
    private lateinit var btnToggleHr: Button
    private lateinit var btnFlushHr: Button
    private lateinit var btnToggleSpo2: Button

    private val utcTimeFormatter = SimpleDateFormat("HH:mm:ss 'UTC'", Locale.US).apply {
        timeZone = TimeZone.getTimeZone("UTC")
    }

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions(),
    ) {
        sensorManager.refreshPermissions()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        tvConnectionStatus = findViewById(R.id.tv_connection_status)
        tvPermissionsStatus = findViewById(R.id.tv_permissions_status)
        tvErrorBanner = findViewById(R.id.tv_error_banner)
        btnResolveSdk = findViewById(R.id.btn_resolve_sdk)
        tvCapabilities = findViewById(R.id.tv_capabilities)
        tvHrSection = findViewById(R.id.tv_hr_section)
        tvSpo2Section = findViewById(R.id.tv_spo2_section)
        tvTransportStatus = findViewById(R.id.tv_transport_status)
        btnPermissions = findViewById(R.id.btn_permissions)
        btnToggleFgs = findViewById(R.id.btn_toggle_fgs)
        btnReconnect = findViewById(R.id.btn_reconnect)
        btnToggleHr = findViewById(R.id.btn_toggle_hr)
        btnFlushHr = findViewById(R.id.btn_flush_hr)
        btnToggleSpo2 = findViewById(R.id.btn_toggle_spo2)

        runtime = WearSensorRuntime.getInstance(this)
        sensorManager = runtime.sensorManager

        btnPermissions.setOnClickListener { requestMissingPermissions() }
        btnToggleFgs.setOnClickListener {
            if (runtime.transportStatus.value.foregroundServiceRunning) {
                WearSensorForegroundService.stopMonitoring(this)
            } else {
                WearSensorForegroundService.startMonitoring(this, autoStartHr = true)
            }
        }
        btnReconnect.setOnClickListener { sensorManager.connect() }
        btnResolveSdk.setOnClickListener { sensorManager.resolveConnectionError(this) }
        btnToggleHr.setOnClickListener {
            if (sensorManager.state.value.isHeartRateTracking) {
                runtime.queueStore.setHrDesiredActive(false)
                sensorManager.stopHeartRateTracking()
            } else {
                runtime.queueStore.setHrDesiredActive(true)
                sensorManager.startHeartRateTracking()
            }
        }
        btnFlushHr.setOnClickListener {
            sensorManager.flushHeartRate()
            runtime.triggerReconnectFlush()
        }
        btnToggleSpo2.setOnClickListener {
            if (sensorManager.state.value.isSpO2Measuring) {
                runtime.stopSpO2FromLocalUi()
            } else {
                runtime.startSpO2FromLocalUi()
            }
        }

        findViewById<ScrollView>(R.id.scroll_root).requestFocus()

        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                combine(sensorManager.state, runtime.transportStatus) { snap, transport ->
                    snap to transport
                }.collect { (snapshot, transport) ->
                    renderSnapshot(snapshot, transport)
                }
            }
        }

        runtime.ensureSdkConnected()
    }

    override fun onResume() {
        super.onResume()
        sensorManager.refreshPermissions()
    }

    override fun onStop() {
        super.onStop()
        // Never keep screen forced on after Activity leaves foreground; keep sensors running
        // ONLY when the official Wear OS health Foreground Service is active.
        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        if (!runtime.transportStatus.value.foregroundServiceRunning) {
            sensorManager.stopAllTrackers()
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        if (!runtime.transportStatus.value.foregroundServiceRunning) {
            sensorManager.disconnect()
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

    private fun renderSnapshot(
        s: SensorDiagnosticsSnapshot,
        t: WearTransportRuntimeStatus,
    ) {
        // Keep screen on ONLY for interactive foreground SpO2 measurement (not for background HR FGS!)
        if (s.isSpO2Measuring) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }

        val serviceVer = s.availability.serviceVersion ?: "--"
        tvConnectionStatus.text = buildString {
            append("SDK: ${s.connectionState.name}\n")
            append("API: ${Build.VERSION.SDK_INT} | HSS: $serviceVer")
        }

        val hrPermShort = s.permissions.heartRatePermission.substringAfterLast('.')
        val spo2PermShort = s.permissions.spo2Permission.substringAfterLast('.')
        val bgPermShort = s.permissions.backgroundSensorPermission?.substringAfterLast('.')
        tvPermissionsStatus.text = buildString {
            append("Permissions:\n")
            append("• $hrPermShort: ${if (s.permissions.heartRateGranted) "GRANTED" else "MISSING"}\n")
            append("• $spo2PermShort: ${if (s.permissions.spo2Granted) "GRANTED" else "MISSING"}")
            if (bgPermShort != null) {
                append("\n• $bgPermShort: ${if (s.permissions.backgroundSensorGranted) "GRANTED" else "MISSING"}")
            }
        }
        btnPermissions.visibility = if (s.permissions.allBackgroundGranted) View.GONE else View.VISIBLE

        val err = s.lastError
        if (err != null) {
            tvErrorBanner.visibility = View.VISIBLE
            tvErrorBanner.text = buildString {
                append("[${err.code}]\n${err.message}")
                if (err.developerModeHint) {
                    append("\nHint: Watch Settings -> Apps -> Health Platform -> tap title 10x -> [Dev mode].")
                }
            }
            btnResolveSdk.visibility = if (err.hasResolution) View.VISIBLE else View.GONE
        } else {
            tvErrorBanner.visibility = View.GONE
            btnResolveSdk.visibility = View.GONE
        }

        tvCapabilities.text = if (s.connectionState == SdkConnectionState.CONNECTED) {
            val av = s.availability
            buildString {
                append("Sensors (${av.supportedTrackers.size} total):\n")
                append("• HR: ${av.heartRateTrackerType ?: "UNSUPPORTED"}\n")
                append("• IBI/HRV: ${if (av.hasIbiCapableHr) "AVAILABLE (via HR)" else "UNSUPPORTED"}\n")
                append("• SpO2: ${av.spo2TrackerType ?: "UNSUPPORTED"}")
            }
        } else {
            "Sensors: waiting for SDK connection..."
        }

        val hr = s.lastHeartRate
        tvHrSection.text = buildString {
            append("HR + IBI [${if (s.isHeartRateTracking) "ACTIVE" else "IDLE"}]\n")
            if (hr == null) {
                append("No samples yet.")
            } else {
                append("BPM: ${hr.bpm?.toString() ?: "--"} | ${hr.statusLabel}\n")
                val ibiSummary = if (hr.validIbiMsList.isNotEmpty()) {
                    hr.validIbiMsList.joinToString(",") + " ms"
                } else {
                    "none (raw=${hr.rawIbiMsList.size})"
                }
                append("IBI: $ibiSummary\n")
                val rmssdStr = hr.diagnosticRmssdMs?.let { "${it} ms (n=${hr.totalValidIbiCount})" }
                    ?: "-- (n=${hr.totalValidIbiCount})"
                append("RMSSD preview: $rmssdStr\n")
                append("Samples: ${hr.sampleCount} | ${formatUtc(hr.timestampEpochMs)}")
            }
            if (!s.lastFlushStatus.isNullOrBlank()) {
                append("\nFlush: ${s.lastFlushStatus}")
            }
        }

        val spo2 = s.lastSpO2
        tvSpo2Section.text = buildString {
            append("SpO2 On-Demand [${if (s.isSpO2Measuring) "MEASURING" else "IDLE"}]\n")
            if (spo2 == null) {
                append("No measurement yet. Keep wrist still (~30s).")
            } else {
                append("SpO2: ${spo2.spo2Percent?.let { "$it%" } ?: "--"} | ${spo2.statusLabel}\n")
                append("HR: ${spo2.heartRateBpm ?: "--"} bpm | AccFlag: ${spo2.accuracyFlag ?: "--"}\n")
                append("Time: ${formatUtc(spo2.timestampEpochMs)}")
            }
        }

        tvTransportStatus.text = buildString {
            append("BG FGS: ${if (t.foregroundServiceRunning) "ACTIVE" else "OFF"} | Queue: ${t.pendingTelemetryCount}\n")
            append("Patient: ${t.boundPatientHash?.take(8) ?: "unbound"} | Flush: ${t.flushCadenceSeconds}s")
            if (!t.lastCommandSummary.isNullOrBlank()) {
                append("\nCmd: ${t.lastCommandSummary}")
            }
            if (t.lastBatchSentAtUtcMs != null) {
                append("\nSent: ${formatUtc(t.lastBatchSentAtUtcMs)}")
            }
        }

        val connected = s.connectionState == SdkConnectionState.CONNECTED
        btnToggleFgs.text = if (t.foregroundServiceRunning) "Stop BG Monitoring (FGS)" else "Start BG Monitoring (FGS)"
        btnToggleFgs.isEnabled = s.permissions.heartRateGranted

        btnToggleHr.text = if (s.isHeartRateTracking) "Stop HR + IBI" else "Start HR + IBI"
        btnToggleHr.isEnabled = connected && s.availability.hasHeartRate

        btnFlushHr.isEnabled = connected && s.isHeartRateTracking

        btnToggleSpo2.text = if (s.isSpO2Measuring) "Stop SpO2" else "Measure SpO2 (30s)"
        btnToggleSpo2.isEnabled = connected && s.availability.hasSpO2
    }

    private fun formatUtc(epochMs: Long): String {
        if (epochMs <= 0L) return "--"
        return utcTimeFormatter.format(Date(epochMs))
    }
}
