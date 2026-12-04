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
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/**
 * AEGIS S4-A Wear OS Diagnostic Activity for Galaxy Watch8 Classic.
 *
 * Provides a clean on-watch verification interface for Samsung Health Sensor SDK v1.4.1:
 * - Service connection & Health Sensor Service version
 * - Granular Wear OS 6 (API 36) / legacy (API <= 35) permission status
 * - Supported sensor availability (HR, IBI, SpO2, full tracker inventory)
 * - Live Heart Rate, IBI list, diagnostic RMSSD preview, and sensor quality status
 * - On-demand SpO2 (~30s) measurement and status codes
 * - Clear Developer Mode / permission / unsupported-sensor error handling
 */
class MainActivity : ComponentActivity() {
    private lateinit var sensorManager: SamsungHealthSensorManager

    private lateinit var tvConnectionStatus: TextView
    private lateinit var tvPermissionsStatus: TextView
    private lateinit var tvErrorBanner: TextView
    private lateinit var btnResolveSdk: Button
    private lateinit var tvCapabilities: TextView
    private lateinit var tvHrSection: TextView
    private lateinit var tvSpo2Section: TextView
    private lateinit var btnPermissions: Button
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
        btnPermissions = findViewById(R.id.btn_permissions)
        btnReconnect = findViewById(R.id.btn_reconnect)
        btnToggleHr = findViewById(R.id.btn_toggle_hr)
        btnFlushHr = findViewById(R.id.btn_flush_hr)
        btnToggleSpo2 = findViewById(R.id.btn_toggle_spo2)

        sensorManager = SamsungHealthSensorManager(this)

        btnPermissions.setOnClickListener { requestMissingPermissions() }
        btnReconnect.setOnClickListener { sensorManager.connect() }
        btnResolveSdk.setOnClickListener { sensorManager.resolveConnectionError(this) }
        btnToggleHr.setOnClickListener {
            if (sensorManager.state.value.isHeartRateTracking) {
                sensorManager.stopHeartRateTracking()
            } else {
                sensorManager.startHeartRateTracking()
            }
        }
        btnFlushHr.setOnClickListener { sensorManager.flushHeartRate() }
        btnToggleSpo2.setOnClickListener {
            if (sensorManager.state.value.isSpO2Measuring) {
                sensorManager.stopSpO2Measurement()
            } else {
                sensorManager.startSpO2Measurement()
            }
        }

        findViewById<ScrollView>(R.id.scroll_root).requestFocus()

        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                sensorManager.state.collect { snapshot ->
                    renderSnapshot(snapshot)
                }
            }
        }

        sensorManager.connect()
    }

    override fun onResume() {
        super.onResume()
        sensorManager.refreshPermissions()
    }

    override fun onStop() {
        super.onStop()
        // Protect watch battery when leaving diagnostic UI during S4-A.
        sensorManager.stopAllTrackers()
        window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    override fun onDestroy() {
        super.onDestroy()
        sensorManager.disconnect()
    }

    private fun requestMissingPermissions() {
        val missing = sensorManager.missingPermissions()
        if (missing.isNotEmpty()) {
            permissionLauncher.launch(missing.toTypedArray())
        } else {
            sensorManager.refreshPermissions()
        }
    }

    private fun renderSnapshot(s: SensorDiagnosticsSnapshot) {
        val isAnySensorActive = s.isHeartRateTracking || s.isSpO2Measuring
        if (isAnySensorActive) {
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
        tvPermissionsStatus.text = buildString {
            append("Permissions:\n")
            append("• $hrPermShort: ${if (s.permissions.heartRateGranted) "GRANTED" else "MISSING"}\n")
            append("• $spo2PermShort: ${if (s.permissions.spo2Granted) "GRANTED" else "MISSING"}")
        }
        btnPermissions.visibility = if (s.permissions.allRequiredGranted) View.GONE else View.VISIBLE

        val err = s.lastError
        if (err != null) {
            tvErrorBanner.visibility = View.VISIBLE
            tvErrorBanner.text = buildString {
                append("[${err.code}]\n${err.message}")
                if (err.developerModeHint) {
                    append("\nHint: Watch Settings -> Apps -> Health Sensor Service -> tap title 10x -> Developer mode ON.")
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

        val connected = s.connectionState == SdkConnectionState.CONNECTED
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
