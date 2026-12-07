package com.hai.aegis.samsungdata

import android.app.Activity
import android.graphics.Color
import android.graphics.Typeface
import android.os.Build
import android.os.Bundle
import android.util.Log
import android.util.TypedValue
import android.view.ViewGroup
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import com.samsung.android.sdk.health.data.HealthDataService
import com.samsung.android.sdk.health.data.error.ResolvablePlatformException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

/**
 * HR-04 Phase 2 — Strictly Debug-Only Diagnostic Pilot Activity (declared ONLY in `src/debug`).
 *
 * Zero impact on release APK, MainActivity, Flutter UI, Health Connect worker, Wear APK, or Backend.
 * Supports one-tap permission grant + ADB intent automation:
 *   adb shell am start -n com.hai.aegis/.samsungdata.SamsungHealthDataPilotActivity --es action request_permissions
 *   adb shell am start -n com.hai.aegis/.samsungdata.SamsungHealthDataPilotActivity --es action snapshot
 *   adb shell am start -n com.hai.aegis/.samsungdata.SamsungHealthDataPilotActivity --es action bg_worker --ei delay_sec 25
 */
class SamsungHealthDataPilotActivity : Activity() {
    companion object {
        private const val TAG = "AegisHr04PilotAct"
        const val EXTRA_ACTION = "action"
        const val EXTRA_DELAY_SEC = "delay_sec"
        const val EXTRA_LOOKBACK_DAYS = "lookback_days"
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private lateinit var outputView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#0B1020"))
            val pad = dp(16)
            setPadding(pad, dp(42), pad, pad)
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            )
        }

        val title = TextView(this).apply {
            text = "AEGIS HR-04 Phase 2 — Data SDK 1.1.0 Pilot (DEBUG ONLY)"
            setTextColor(Color.parseColor("#E6F1FF"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            typeface = Typeface.DEFAULT_BOLD
        }
        root.addView(title)

        val subtitle = TextView(this).apply {
            text = "Read-only • 13 DataTypes • Zero Samsung Health writes • Zero Backend upload"
            setTextColor(Color.parseColor("#8BA3C7"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(0, dp(4), 0, dp(12))
        }
        root.addView(subtitle)

        root.addView(makeButton("1. Request Read-Only Permissions (13 types)") {
            requestReadPermissions()
        })
        root.addView(makeButton("2. Run 7-Day Diagnostic Snapshot") {
            runSnapshot(intent.getIntExtra(EXTRA_LOOKBACK_DAYS, SamsungHealthDataPilotConfig.DEFAULT_LOOKBACK_DAYS))
        })
        root.addView(makeButton("3. Schedule Locked-Phone Background Worker (25s)") {
            val delay = intent.getIntExtra(EXTRA_DELAY_SEC, 25).toLong()
            val days = intent.getIntExtra(EXTRA_LOOKBACK_DAYS, SamsungHealthDataPilotConfig.DEFAULT_LOOKBACK_DAYS)
            SamsungHealthDataPilotWorker.scheduleOneShot(applicationContext, delay, days)
            renderText("Scheduled OneTimeWorkRequest in ${delay}s (lookback=${days}d).\nLock phone now; result will be written to app-private filesDir/hr04_pilot/${SamsungHealthDataPilotInspector.BACKGROUND_REPORT_FILE}.")
        })

        val scroll = ScrollView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1f,
            ).apply { topMargin = dp(12) }
        }
        outputView = TextView(this).apply {
            setTextColor(Color.parseColor("#D6E4FF"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            typeface = Typeface.MONOSPACE
            text = "Checking environment..."
        }
        scroll.addView(outputView)
        root.addView(scroll)
        setContentView(root)

        handleAction(intent?.getStringExtra(EXTRA_ACTION))
    }

    override fun onDestroy() {
        scope.cancel()
        super.onDestroy()
    }

    private fun handleAction(action: String?) {
        when (action?.lowercase()?.trim()) {
            "request_permissions" -> requestReadPermissions()
            "snapshot" -> runSnapshot(
                intent.getIntExtra(EXTRA_LOOKBACK_DAYS, SamsungHealthDataPilotConfig.DEFAULT_LOOKBACK_DAYS),
            )
            "bg_worker" -> {
                val delay = intent.getIntExtra(EXTRA_DELAY_SEC, 25).toLong()
                val days = intent.getIntExtra(EXTRA_LOOKBACK_DAYS, SamsungHealthDataPilotConfig.DEFAULT_LOOKBACK_DAYS)
                SamsungHealthDataPilotWorker.scheduleOneShot(applicationContext, delay, days)
                renderText("Scheduled OneTimeWorkRequest in ${delay}s (lookback=${days}d). Lock phone now.")
            }
            else -> runEnvironmentCheck()
        }
    }

    private fun runEnvironmentCheck() {
        renderText("Checking Samsung Health Data SDK 1.1.0 environment...")
        scope.launch {
            val env = withContext(Dispatchers.IO) {
                SamsungHealthDataPilotInspector.checkEnvironment(applicationContext)
            }
            renderText("ENVIRONMENT CHECK:\n${env.toJson().toString(2)}")
        }
    }

    private fun requestReadPermissions() {
        if (Build.VERSION.SDK_INT < SamsungHealthDataPilotConfig.MIN_ANDROID_SDK_INT) {
            renderText("UNSUPPORTED: Android API ${Build.VERSION.SDK_INT} < ${SamsungHealthDataPilotConfig.MIN_ANDROID_SDK_INT}")
            return
        }
        renderText("Requesting 13 READ-ONLY permissions from Samsung Health...")
        scope.launch {
            try {
                val store = HealthDataService.getStore(applicationContext)
                val perms = SamsungHealthDataPilotSdkRegistry.buildReadOnlyPermissions()
                val granted = withContext(Dispatchers.IO) {
                    store.requestPermissions(perms, this@SamsungHealthDataPilotActivity)
                }
                val env = withContext(Dispatchers.IO) {
                    SamsungHealthDataPilotInspector.checkEnvironment(applicationContext)
                }
                Log.i(TAG, "HR04_PILOT_PERMS granted=${granted.size}/${perms.size}")
                renderText(
                    "PERMISSIONS RESULT: granted=${granted.size}/${perms.size}\n\n" +
                        env.toJson().toString(2),
                )
            } catch (rpe: ResolvablePlatformException) {
                val classified = SamsungHealthDataPilotSdkRegistry.classifyException(rpe)
                renderText("RESOLVABLE PLATFORM ERROR (${classified.errorCodeName}): ${classified.message}")
                if (rpe.hasResolution) {
                    runCatching { rpe.resolve(this@SamsungHealthDataPilotActivity) }
                }
            } catch (t: Throwable) {
                val classified = SamsungHealthDataPilotSdkRegistry.classifyException(t)
                Log.e(TAG, "HR04_PILOT_PERMS_ERR code=${classified.errorCodeName}")
                renderText(
                    "PERMISSION REQUEST ERROR:\n" + JSONObject().apply {
                        put("status", classified.status.name)
                        put("class", classified.errorClass)
                        put("code", classified.errorCode ?: JSONObject.NULL)
                        put("code_name", classified.errorCodeName)
                        put("message", classified.message)
                    }.toString(2),
                )
            }
        }
    }

    private fun runSnapshot(lookbackDays: Int) {
        renderText("Running 7-day read-only diagnostic snapshot across 13 DataTypes...")
        scope.launch {
            val report = withContext(Dispatchers.IO) {
                SamsungHealthDataPilotInspector.runDiagnosticSnapshot(
                    context = applicationContext,
                    lookbackDays = lookbackDays,
                    triggerMode = "foreground_activity",
                    outputFileName = SamsungHealthDataPilotInspector.FOREGROUND_REPORT_FILE,
                )
            }
            renderText(report.toString(2))
        }
    }

    private fun makeButton(label: String, onClick: () -> Unit): Button = Button(this).apply {
        text = label
        isAllCaps = false
        setTextColor(Color.WHITE)
        setBackgroundColor(Color.parseColor("#1D3557"))
        layoutParams = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT,
        ).apply { bottomMargin = dp(8) }
        setOnClickListener { onClick() }
    }

    private fun renderText(msg: String) {
        outputView.text = msg
    }

    private fun dp(value: Int): Int = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_DIP,
        value.toFloat(),
        resources.displayMetrics,
    ).toInt()
}
