package com.hai.aegis.wear.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import com.hai.aegis.wear.MainActivity
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch

/**
 * Official Wear OS 6 `FOREGROUND_SERVICE_HEALTH` service enabling screen-off
 * Samsung Health Sensor SDK HR/IBI hardware batching, periodic `flush()`,
 * and background reception of phone SpO2/HR commands without requiring AOD
 * or an open foreground Activity.
 */
class WearSensorForegroundService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var flushLoopJob: Job? = null

    override fun onCreate() {
        super.onCreate()
        ensureNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action ?: ACTION_START_MONITORING
        if (action == ACTION_STOP_MONITORING) {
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
            Log.e(TAG, "Unable to enter FOREGROUND_SERVICE_TYPE_HEALTH: ${t.message}", t)
            stopSelf()
            return START_NOT_STICKY
        }

        val runtime = WearSensorRuntime.getInstance(this)
        runtime.markForegroundServiceRunning(true)

        val autoStartHr = intent?.getBooleanExtra(EXTRA_AUTO_START_HR, true)
            ?: runtime.queueStore.isHrDesiredActive()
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

        startPeriodicFlushLoop(runtime)
        return START_STICKY
    }

    override fun onDestroy() {
        flushLoopJob?.cancel()
        serviceScope.cancel()
        WearSensorRuntime.getInstance(this).markForegroundServiceRunning(false)
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun startPeriodicFlushLoop(runtime: WearSensorRuntime) {
        if (flushLoopJob?.isActive == true) return
        flushLoopJob = serviceScope.launch {
            while (isActive) {
                val cadenceSec = runtime.queueStore.getFlushCadenceSeconds().coerceAtLeast(15)
                delay(cadenceSec * 1000L)
                try {
                    runtime.performPeriodicFlushCycle()
                } catch (t: Throwable) {
                    Log.w(TAG, "Periodic flush error: ${t.message}")
                }
            }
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

        const val ACTION_START_MONITORING = "com.hai.aegis.wear.action.START_MONITORING"
        const val ACTION_STOP_MONITORING = "com.hai.aegis.wear.action.STOP_MONITORING"
        const val EXTRA_AUTO_START_HR = "auto_start_hr"

        fun startMonitoring(context: Context, autoStartHr: Boolean = true) {
            val intent = Intent(context, WearSensorForegroundService::class.java).apply {
                action = ACTION_START_MONITORING
                putExtra(EXTRA_AUTO_START_HR, autoStartHr)
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun stopMonitoring(context: Context) {
            val intent = Intent(context, WearSensorForegroundService::class.java).apply {
                action = ACTION_STOP_MONITORING
            }
            context.startService(intent)
        }
    }
}
