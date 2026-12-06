package com.hai.aegis.wear

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log

/**
 * HR-02B Hypothesis C: Single-owner Phone-driven periodic `FLUSH_HR` scheduler over
 * Wear OS Data Layer `MessageClient`.
 *
 * Why this exists (verified empirically on Galaxy Watch8 Classic SM-L500 / Android 17 / One UI 8 Watch):
 * - Wear OS removes user-granted battery optimization whitelist (`FakeSettingsActivity`, 0 user entries)
 *   and provides no user toggle for `SCHEDULE_EXACT_ALARM` (`default` = denied), locking standalone
 *   Watch alarms into `allow_while_idle_compat_quota = 7/1h` (~9m+ Doze floor).
 * - Smartphones (e.g., Galaxy S24+) DO expose standard user-granted Battery -> Unrestricted
 *   (`isIgnoringBatteryOptimizations() == true`) and Alarms & reminders (`SCHEDULE_EXACT_ALARM`),
 *   allowing reliable screen-off Wakeup at `300s` / `120s` / `60s` / `30s` and delivering
 *   ephemeral `FLUSH_HR` commands to the Watch via GMS Data Layer without waking either screen
 *   or holding any continuous WakeLock.
 *
 * Single-owner guarantee: when this scheduler is active, the Watch cancels its local periodic
 * flush alarm and keeps only a >=15m disconnect safety watchdog.
 */
object PhoneWatchFlushScheduler {
    private const val TAG = "AegisPhoneFlushSched"
    private const val PREFS_NAME = "aegis_phone_flush_sched_v1"
    private const val KEY_ACTIVE = "active"
    private const val KEY_CADENCE_SEC = "cadence_sec"
    private const val KEY_MODE = "monitoring_mode"
    private const val KEY_NEXT_SCHEDULED_UTC_MS = "next_scheduled_utc_ms"
    private const val ALARM_REQUEST_CODE = 4208

    const val ACTION_PHONE_TRIGGER_WATCH_FLUSH = "com.hai.aegis.wear.ACTION_PHONE_TRIGGER_WATCH_FLUSH"
    const val EXTRA_SCHEDULED_AT_UTC_MS = "scheduled_at_utc_ms"
    const val EXTRA_WAS_EXACT_ALARM = "was_exact_alarm"
    const val EXTRA_CADENCE_SEC = "cadence_sec"

    private const val WAKELOCK_TAG = "Aegis:PhoneWatchFlushHandoff"
    private const val MAX_WAKELOCK_MS = 12_000L

    private val lock = Any()
    private var handoffWakeLock: PowerManager.WakeLock? = null

    fun acquireBoundedWakeLock(context: Context, timeoutMs: Long = MAX_WAKELOCK_MS) {
        synchronized(lock) {
            val clamped = timeoutMs.coerceIn(1_000L, MAX_WAKELOCK_MS)
            val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
            val wl = handoffWakeLock ?: pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKELOCK_TAG).apply {
                setReferenceCounted(false)
                handoffWakeLock = this
            }
            runCatching { wl.acquire(clamped) }
        }
    }

    fun releaseBoundedWakeLock() {
        synchronized(lock) {
            val wl = handoffWakeLock ?: return
            if (wl.isHeld) {
                runCatching { wl.release() }
            }
        }
    }

    fun isActive(context: Context): Boolean = synchronized(lock) {
        prefs(context).getBoolean(KEY_ACTIVE, false)
    }

    fun getCadenceSeconds(context: Context): Int = synchronized(lock) {
        prefs(context).getInt(KEY_CADENCE_SEC, 300).coerceIn(15, 600)
    }

    fun canScheduleExactAlarms(context: Context): Boolean {
        val am = context.applicationContext.getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return false
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            am.canScheduleExactAlarms()
        } else {
            true
        }
    }

    fun isIgnoringBatteryOptimizations(context: Context): Boolean {
        val appCtx = context.applicationContext
        val pm = appCtx.getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return false
        return runCatching { pm.isIgnoringBatteryOptimizations(appCtx.packageName) }.getOrDefault(false)
    }

    /**
     * Synchronizes Phone-driven Watch flush scheduling with the authoritative Backend directive.
     * Idempotent: if already scheduled for the exact same cadence, does not postpone the pending alarm.
     */
    fun syncSchedule(
        context: Context,
        hrObservationEnabled: Boolean,
        cadenceSeconds: Int,
        mode: String,
    ) = synchronized(lock) {
        val appCtx = context.applicationContext
        if (!hrObservationEnabled) {
            cancelScheduleLocked(appCtx)
            return@synchronized
        }
        val clampedCadence = cadenceSeconds.coerceIn(15, 600)
        val cleanMode = mode.trim().lowercase().ifBlank { "normal" }
        val p = prefs(appCtx)
        val wasActive = p.getBoolean(KEY_ACTIVE, false)
        val prevCadence = p.getInt(KEY_CADENCE_SEC, -1)
        val nextUtc = p.getLong(KEY_NEXT_SCHEDULED_UTC_MS, 0L)
        val nowMs = System.currentTimeMillis()

        val existingPi = PendingIntent.getBroadcast(
            appCtx,
            ALARM_REQUEST_CODE,
            Intent(appCtx, PhoneWatchFlushAlarmReceiver::class.java).apply {
                action = ACTION_PHONE_TRIGGER_WATCH_FLUSH
            },
            PendingIntent.FLAG_NO_CREATE or PendingIntent.FLAG_IMMUTABLE,
        )

        p.edit()
            .putBoolean(KEY_ACTIVE, true)
            .putInt(KEY_CADENCE_SEC, clampedCadence)
            .putString(KEY_MODE, cleanMode)
            .apply()

        val alreadyScheduledFresh =
            wasActive &&
                prevCadence == clampedCadence &&
                existingPi != null &&
                nextUtc > nowMs - 10_000L

        if (!alreadyScheduledFresh) {
            scheduleAlarmLocked(appCtx, clampedCadence)
        }
    }

    /**
     * Schedules the next flush alarm after a trigger completes, strictly if monitoring is still active.
     */
    fun scheduleNextAfterTrigger(context: Context, fallbackCadenceSeconds: Int) = synchronized(lock) {
        val appCtx = context.applicationContext
        val p = prefs(appCtx)
        if (!p.getBoolean(KEY_ACTIVE, false)) {
            cancelScheduleLocked(appCtx)
            return@synchronized
        }
        val cadenceSec = p.getInt(KEY_CADENCE_SEC, fallbackCadenceSeconds).coerceIn(15, 600)
        scheduleAlarmLocked(appCtx, cadenceSec)
    }

    fun cancelSchedule(context: Context) = synchronized(lock) {
        cancelScheduleLocked(context.applicationContext)
    }

    private fun cancelScheduleLocked(appCtx: Context) {
        prefs(appCtx).edit()
            .putBoolean(KEY_ACTIVE, false)
            .remove(KEY_NEXT_SCHEDULED_UTC_MS)
            .apply()
        val am = appCtx.getSystemService(Context.ALARM_SERVICE) as? AlarmManager
        val pi = PendingIntent.getBroadcast(
            appCtx,
            ALARM_REQUEST_CODE,
            Intent(appCtx, PhoneWatchFlushAlarmReceiver::class.java).apply {
                action = ACTION_PHONE_TRIGGER_WATCH_FLUSH
            },
            PendingIntent.FLAG_NO_CREATE or PendingIntent.FLAG_IMMUTABLE,
        )
        if (pi != null) {
            am?.cancel(pi)
            pi.cancel()
        }
        releaseBoundedWakeLock()
        Log.i(TAG, "Cancelled Phone-driven Watch FLUSH_HR schedule")
    }

    private fun scheduleAlarmLocked(appCtx: Context, cadenceSec: Int) {
        val am = appCtx.getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return
        val delayMs = cadenceSec * 1000L
        val triggerElapsedMs = SystemClock.elapsedRealtime() + delayMs
        val scheduledUtcMs = System.currentTimeMillis() + delayMs
        val canExact = canScheduleExactAlarms(appCtx)
        val ignoringBattery = isIgnoringBatteryOptimizations(appCtx)

        var scheduledExact = false
        try {
            val intent = Intent(appCtx, PhoneWatchFlushAlarmReceiver::class.java).apply {
                action = ACTION_PHONE_TRIGGER_WATCH_FLUSH
                putExtra(EXTRA_SCHEDULED_AT_UTC_MS, scheduledUtcMs)
                putExtra(EXTRA_WAS_EXACT_ALARM, canExact)
                putExtra(EXTRA_CADENCE_SEC, cadenceSec)
            }
            val pi = PendingIntent.getBroadcast(
                appCtx,
                ALARM_REQUEST_CODE,
                intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            if (canExact) {
                am.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerElapsedMs, pi)
                scheduledExact = true
            } else {
                am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerElapsedMs, pi)
            }
        } catch (se: SecurityException) {
            val fallbackIntent = Intent(appCtx, PhoneWatchFlushAlarmReceiver::class.java).apply {
                action = ACTION_PHONE_TRIGGER_WATCH_FLUSH
                putExtra(EXTRA_SCHEDULED_AT_UTC_MS, scheduledUtcMs)
                putExtra(EXTRA_WAS_EXACT_ALARM, false)
                putExtra(EXTRA_CADENCE_SEC, cadenceSec)
            }
            val fallbackPi = PendingIntent.getBroadcast(
                appCtx,
                ALARM_REQUEST_CODE,
                fallbackIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )
            am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerElapsedMs, fallbackPi)
            Log.w(TAG, "Exact alarm denied on Phone; fell back to setAndAllowWhileIdle: ${se.message}")
        }

        prefs(appCtx).edit().putLong(KEY_NEXT_SCHEDULED_UTC_MS, scheduledUtcMs).apply()
        Log.i(
            TAG,
            "Scheduled Phone->Watch FLUSH_HR in ${cadenceSec}s (exact=$scheduledExact, ignoreBatteryOpt=$ignoringBattery)",
        )
    }

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
}
