package com.hai.aegis.wear.service

import android.app.AlarmManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.BatteryManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.hai.aegis.wear.MainActivity
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch

/**
 * Official Wear OS 6 `FOREGROUND_SERVICE_HEALTH` service enabling screen-off
 * Samsung Health Sensor SDK HR/IBI hardware batching, periodic `flush()`,
 * and background reception of phone SpO2/HR commands without requiring AOD
 * or an open foreground Activity.
 */
class WearSensorForegroundService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var activeFlushJob: Job? = null

    override fun onCreate() {
        super.onCreate()
        ensureNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action ?: ACTION_START_MONITORING
        if (action == ACTION_STOP_MONITORING) {
            cancelScheduledFlushAlarm()
            activeFlushJob?.cancel()
            WearFlushWakeLockHandoff.resetForStop()
            val runtime = WearSensorRuntime.getInstance(this)
            runtime.queueStore.setHrDesiredActive(false)
            runtime.sensorManager.stopAllTrackers()
            runtime.markForegroundServiceRunning(false)
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }

        val notification = buildNotification("AEGIS sensor monitoring active")
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_HEALTH,
                )
            } else {
                startForeground(NOTIFICATION_ID, notification)
            }
        } catch (t: Throwable) {
            WearFlushWakeLockHandoff.release()
            Log.e(TAG, "Unable to enter FOREGROUND_SERVICE_TYPE_HEALTH: ${t.message}", t)
            stopSelf()
            return START_NOT_STICKY
        }

        val runtime = WearSensorRuntime.getInstance(this)
        runtime.markForegroundServiceRunning(true)

        if (action == ACTION_RESCHEDULE_FLUSH) {
            scheduleNextFlushAlarm(runtime)
            return START_STICKY
        }

        if (action == ACTION_SCHEDULED_FLUSH) {
            if (!runtime.queueStore.isHrDesiredActive() ||
                runtime.queueStore.getBoundPatientHash().isNullOrBlank()
            ) {
                cancelScheduledFlushAlarm()
                WearFlushWakeLockHandoff.release()
                runtime.markForegroundServiceRunning(false)
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }
            val scheduledAtUtcMs = intent?.getLongExtra(EXTRA_SCHEDULED_AT_UTC_MS, 0L)
                ?.takeIf { it > 0L }
            val triggerSource = intent?.getStringExtra(EXTRA_TRIGGER_SOURCE)?.takeIf { it.isNotBlank() }
                ?: "alarm_unknown"
            val screenInteractiveAtTrigger = if (intent?.hasExtra(EXTRA_SCREEN_INTERACTIVE_AT_TRIGGER) == true) {
                intent.getBooleanExtra(EXTRA_SCREEN_INTERACTIVE_AT_TRIGGER, false)
            } else {
                runtime.isScreenInteractive()
            }
            executeScheduledFlushWithBoundedWakeLock(
                runtime = runtime,
                scheduledAtUtcMs = scheduledAtUtcMs,
                triggerSource = triggerSource,
                screenInteractiveAtTrigger = screenInteractiveAtTrigger,
            )
            return START_STICKY
        }

        val autoStartHr = intent?.getBooleanExtra(EXTRA_AUTO_START_HR, false)
            ?: runtime.queueStore.isHrDesiredActive()
        if (!autoStartHr && !runtime.queueStore.isHrDesiredActive()) {
            cancelScheduledFlushAlarm()
            runtime.markForegroundServiceRunning(false)
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }
        if (runtime.queueStore.getBoundPatientHash().isNullOrBlank()) {
            cancelScheduledFlushAlarm()
            runtime.queueStore.setHrDesiredActive(false)
            runtime.markForegroundServiceRunning(false)
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return START_NOT_STICKY
        }
        if (intent != null && autoStartHr) {
            runtime.queueStore.setHrDesiredActive(true)
        }
        runtime.ensureSdkConnected()

        if (autoStartHr &&
            runtime.sensorManager.state.value.connectionState == com.hai.aegis.wear.sensor.SdkConnectionState.CONNECTED &&
            !runtime.sensorManager.state.value.isHeartRateTracking &&
            !runtime.sensorManager.state.value.isSpO2Measuring
        ) {
            runtime.sensorManager.startHeartRateTracking()
        }

        scheduleNextFlushAlarm(runtime)
        return START_STICKY
    }

    @Volatile
    private var isDestroyed: Boolean = false

    override fun onDestroy() {
        isDestroyed = true
        cancelScheduledFlushAlarm()
        activeFlushJob?.cancel()
        serviceScope.cancel()
        WearFlushWakeLockHandoff.resetForStop()
        WearSensorRuntime.getInstance(this).markForegroundServiceRunning(false)
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun readCanScheduleExactAlarms(): Boolean {
        val am = getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return false
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            am.canScheduleExactAlarms()
        } else {
            true
        }
    }

    private fun readIgnoringBatteryOptimizations(): Boolean {
        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return false
        return runCatching { pm.isIgnoringBatteryOptimizations(packageName) }.getOrDefault(false)
    }

    private fun readBatteryPercent(): Int? {
        val bm = getSystemService(Context.BATTERY_SERVICE) as? BatteryManager ?: return null
        val pct = runCatching { bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY) }.getOrDefault(-1)
        return pct.takeIf { it in 0..100 }
    }

    /**
     * HR-02 / HR-02B: Executes scheduled SDK flush + outbound queue delivery under the single
     * strictly bounded handoff PARTIAL_WAKE_LOCK (`<= 15s`, acquired in [WearFlushAlarmReceiver]
     * and released immediately in `finally`), then schedules the next AlarmManager wakeup
     * according to authoritative Backend cadence (`300s` normal, `60s` workout, `120s/300s` recovery, `30s` mode2).
     */
    private fun executeScheduledFlushWithBoundedWakeLock(
        runtime: WearSensorRuntime,
        scheduledAtUtcMs: Long?,
        triggerSource: String,
        screenInteractiveAtTrigger: Boolean,
    ) {
        if (activeFlushJob?.isActive == true) {
            // Active cycle already owns the bounded handoff WakeLock & will reschedule in finally.
            return
        }
        val actualAtUtcMs = System.currentTimeMillis()
        // Ensure handoff WakeLock is held even if ACTION_SCHEDULED_FLUSH was started directly
        WearFlushWakeLockHandoff.acquireBounded(this, FLUSH_WAKELOCK_TIMEOUT_MS)
        activeFlushJob = serviceScope.launch {
            try {
                val canExact = readCanScheduleExactAlarms()
                val ignoringBattery = readIgnoringBatteryOptimizations()
                val batteryPct = readBatteryPercent()
                val wlSnap = WearFlushWakeLockHandoff.snapshot()
                runtime.performPeriodicFlushCycle(
                    scheduledAtUtcMs = scheduledAtUtcMs,
                    actualAtUtcMs = actualAtUtcMs,
                    triggerSource = triggerSource,
                    screenInteractiveAtTrigger = screenInteractiveAtTrigger,
                    canScheduleExactAlarms = canExact,
                    ignoringBatteryOptimizations = ignoringBattery,
                    watchBatteryPct = batteryPct,
                    wakeLockSnapshot = wlSnap,
                )
            } catch (t: Throwable) {
                Log.w(TAG, "Scheduled flush cycle error: ${t.message}")
            } finally {
                val heldMs = WearFlushWakeLockHandoff.release()
                runtime.recordCompletedWakeLockHold(heldMs, WearFlushWakeLockHandoff.snapshot())
                if (!isDestroyed && runtime.queueStore.isHrDesiredActive()) {
                    scheduleNextFlushAlarm(runtime)
                }
            }
        }
    }

    private fun scheduleNextFlushAlarm(runtime: WearSensorRuntime) {
        val alarmManager = getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return
        val cadenceSec = runtime.queueStore.getFlushCadenceSeconds().coerceIn(15, 600)
        val schedulerOwner = runtime.queueStore.getFlushSchedulerOwner()
        // HR-02B Hypothesis C (Single-Owner Guarantee): when Phone owns periodic FLUSH_HR over
        // Wear OS Data Layer, Watch cancels competing cadence alarms and installs ONLY a non-competing
        // disconnect safety watchdog (>= 15 min) that resets on every Phone FLUSH_HR.
        val isPhoneDriven = schedulerOwner == "phone_datalayer"
        val effectiveDelaySec = if (isPhoneDriven) {
            maxOf(cadenceSec * 3, PHONE_DISCONNECT_WATCHDOG_MIN_SEC)
        } else {
            cadenceSec
        }
        val delayMs = effectiveDelaySec * 1000L
        val triggerElapsedMs = SystemClock.elapsedRealtime() + delayMs
        val scheduledUtcMs = System.currentTimeMillis() + delayMs

        val canUseExact = readCanScheduleExactAlarms()
        val ignoringBattery = readIgnoringBatteryOptimizations()
        val batteryPct = readBatteryPercent()
        val explicitSource = if (isPhoneDriven) "watch_disconnect_watchdog" else null

        var scheduledExact = false
        try {
            val alarmIntent = Intent(this, WearFlushAlarmReceiver::class.java).apply {
                action = WearFlushAlarmReceiver.ACTION_ALARM_FLUSH
                putExtra(WearFlushAlarmReceiver.EXTRA_SCHEDULED_AT_UTC_MS, scheduledUtcMs)
                putExtra(WearFlushAlarmReceiver.EXTRA_WAS_EXACT_ALARM, canUseExact && !isPhoneDriven)
                if (explicitSource != null) {
                    putExtra(WearFlushAlarmReceiver.EXTRA_TRIGGER_SOURCE, explicitSource)
                }
            }
            val pi = PendingIntent.getBroadcast(
                this,
                ALARM_REQUEST_CODE,
                alarmIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            if (canUseExact && !isPhoneDriven) {
                alarmManager.setExactAndAllowWhileIdle(
                    AlarmManager.ELAPSED_REALTIME_WAKEUP,
                    triggerElapsedMs,
                    pi,
                )
                scheduledExact = true
            } else {
                alarmManager.setAndAllowWhileIdle(
                    AlarmManager.ELAPSED_REALTIME_WAKEUP,
                    triggerElapsedMs,
                    pi,
                )
            }
            Log.i(
                TAG,
                "Scheduled Watch alarm in ${effectiveDelaySec}s (owner=$schedulerOwner, cadence=${cadenceSec}s, " +
                    "exact=$scheduledExact, ignoreBatteryOpt=$ignoringBattery, batteryPct=$batteryPct)",
            )
        } catch (se: SecurityException) {
            val fallbackIntent = Intent(this, WearFlushAlarmReceiver::class.java).apply {
                action = WearFlushAlarmReceiver.ACTION_ALARM_FLUSH
                putExtra(WearFlushAlarmReceiver.EXTRA_SCHEDULED_AT_UTC_MS, scheduledUtcMs)
                putExtra(WearFlushAlarmReceiver.EXTRA_WAS_EXACT_ALARM, false)
                if (explicitSource != null) {
                    putExtra(WearFlushAlarmReceiver.EXTRA_TRIGGER_SOURCE, explicitSource)
                }
            }
            val fallbackPi = PendingIntent.getBroadcast(
                this,
                ALARM_REQUEST_CODE,
                fallbackIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            alarmManager.setAndAllowWhileIdle(
                AlarmManager.ELAPSED_REALTIME_WAKEUP,
                triggerElapsedMs,
                fallbackPi,
            )
            Log.w(TAG, "Exact alarm denied; fell back to setAndAllowWhileIdle (${effectiveDelaySec}s): ${se.message}")
        }

        if (!isPhoneDriven) {
            runtime.updateSchedulerCapabilities(
                canScheduleExactAlarms = scheduledExact,
                ignoringBatteryOptimizations = ignoringBattery,
                watchBatteryPct = batteryPct,
                wakeLockSnapshot = WearFlushWakeLockHandoff.snapshot(),
            )
        }
    }

    private fun cancelScheduledFlushAlarm() {
        val alarmManager = getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return
        val alarmIntent = Intent(this, WearFlushAlarmReceiver::class.java).apply {
            action = WearFlushAlarmReceiver.ACTION_ALARM_FLUSH
        }
        val pi = PendingIntent.getBroadcast(
            this,
            ALARM_REQUEST_CODE,
            alarmIntent,
            PendingIntent.FLAG_NO_CREATE or PendingIntent.FLAG_IMMUTABLE,
        )
        if (pi != null) {
            alarmManager.cancel(pi)
            pi.cancel()
        }
    }

    private fun ensureNotificationChannel() {
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
        val channel = NotificationChannel(
            CHANNEL_ID,
            "AEGIS Watch Sensor Monitoring",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Active Samsung Health Sensor SDK background telemetry transport"
            setShowBadge(false)
        }
        manager.createNotificationChannel(channel)
    }

    private fun buildNotification(contentText: String): Notification {
        val openIntent = Intent(this, MainActivity::class.java)
        val pendingIntent = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_menu_compass)
            .setContentTitle("AEGIS Watch")
            .setContentText(contentText)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(pendingIntent)
            .build()
    }

    companion object {
        private const val TAG = "AegisWearFgs"
        private const val CHANNEL_ID = "aegis_wear_sensor_fgs_v1"
        private const val NOTIFICATION_ID = 4101
        private const val ALARM_REQUEST_CODE = 4102
        private const val WAKELOCK_TAG = "aegis:wear_scheduled_flush"
        private const val FLUSH_WAKELOCK_TIMEOUT_MS = 15_000L
        private const val PHONE_DISCONNECT_WATCHDOG_MIN_SEC = 900

        const val ACTION_START_MONITORING = "com.hai.aegis.wear.action.START_MONITORING"
        const val ACTION_STOP_MONITORING = "com.hai.aegis.wear.action.STOP_MONITORING"
        const val ACTION_SCHEDULED_FLUSH = "com.hai.aegis.wear.action.SCHEDULED_FLUSH"
        const val ACTION_RESCHEDULE_FLUSH = "com.hai.aegis.wear.action.RESCHEDULE_FLUSH"
        const val EXTRA_AUTO_START_HR = "auto_start_hr"
        const val EXTRA_SCHEDULED_AT_UTC_MS = "scheduled_at_utc_ms"
        const val EXTRA_TRIGGER_SOURCE = "trigger_source"
        const val EXTRA_SCREEN_INTERACTIVE_AT_TRIGGER = "screen_interactive_at_trigger"

        fun startMonitoring(context: Context, autoStartHr: Boolean = true) {
            val intent = Intent(context, WearSensorForegroundService::class.java).apply {
                action = ACTION_START_MONITORING
                putExtra(EXTRA_AUTO_START_HR, autoStartHr)
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun rescheduleFlush(context: Context) {
            val intent = Intent(context, WearSensorForegroundService::class.java).apply {
                action = ACTION_RESCHEDULE_FLUSH
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun stopMonitoring(context: Context) {
            cancelScheduledFlushAlarmDirect(context)
            val intent = Intent(context, WearSensorForegroundService::class.java).apply {
                action = ACTION_STOP_MONITORING
            }
            context.startService(intent)
        }

        /**
         * Directly cancels any pending OS AlarmManager entry for [WearFlushAlarmReceiver] even
         * when the ForegroundService process was killed/restarted (`foregroundServiceRunning == false`).
         */
        fun cancelScheduledFlushAlarmDirect(context: Context) {
            val appCtx = context.applicationContext
            val alarmManager = appCtx.getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return
            val alarmIntent = Intent(appCtx, WearFlushAlarmReceiver::class.java).apply {
                action = WearFlushAlarmReceiver.ACTION_ALARM_FLUSH
            }
            val pi = PendingIntent.getBroadcast(
                appCtx,
                ALARM_REQUEST_CODE,
                alarmIntent,
                PendingIntent.FLAG_NO_CREATE or PendingIntent.FLAG_IMMUTABLE,
            )
            if (pi != null) {
                alarmManager.cancel(pi)
                pi.cancel()
            }
        }
    }
}
