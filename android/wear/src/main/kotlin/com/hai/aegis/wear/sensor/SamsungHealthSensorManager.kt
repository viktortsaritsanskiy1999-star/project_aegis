package com.hai.aegis.wear.sensor

import android.app.Activity
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat
import com.samsung.android.service.health.tracking.ConnectionListener
import com.samsung.android.service.health.tracking.HealthTracker
import com.samsung.android.service.health.tracking.HealthTrackerException
import com.samsung.android.service.health.tracking.HealthTrackingService
import com.samsung.android.service.health.tracking.data.DataPoint
import com.samsung.android.service.health.tracking.data.HealthTrackerType
import com.samsung.android.service.health.tracking.data.ValueKey
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update

/**
 * S4-A wrapper around Samsung Health Sensor SDK v1.4.1 (`HealthTrackingService` & `HealthTracker`).
 *
 * Responsibilities:
 * - Connect / disconnect Samsung Health Sensor Service on Galaxy Watch.
 * - Query supported tracker capabilities (`HEART_RATE_CONTINUOUS` / `SPO2_ON_DEMAND`) and service version.
 * - Stream Heart Rate + IBI (for HRV diagnostics) and run on-demand SpO2 with mutual exclusion.
 * - Surface sensor quality/status codes, missing permissions, unsupported trackers, and Developer Mode hints.
 *
 * Strictly NO clinical thresholds, NO Mode 2 alerts, NO network requests.
 */
class SamsungHealthSensorManager(
    context: Context,
) {
    interface SensorEventObserver {
        fun onHeartRateReading(reading: HeartRateReading)
        fun onHeartRateBatch(readings: List<HeartRateReading>, callbackReceivedAtUtcMs: Long) {
            for (reading in readings) {
                onHeartRateReading(reading)
            }
        }
        fun onHeartRateBatch(
            readings: List<HeartRateReading>,
            callbackReceivedAtUtcMs: Long,
            metrics: HeartRateCallbackMetrics,
        ) {
            onHeartRateBatch(readings, callbackReceivedAtUtcMs)
        }
        fun onHeartRateFlushCompleted(completedAtUtcMs: Long) {}
        fun onHeartRateTrackerStopped() {}
        fun onSpO2Reading(reading: SpO2Reading)
        fun onSpO2TerminalError(error: SdkErrorInfo)
        fun onSdkConnected()
    }

    private val appContext: Context = context.applicationContext
    private val stateLock = Any()
    @Volatile
    private var eventObserver: SensorEventObserver? = null

    fun setEventObserver(observer: SensorEventObserver?) {
        eventObserver = observer
    }

    private var healthTrackingService: HealthTrackingService? = null
    private var heartRateTracker: HealthTracker? = null
    private var spo2Tracker: HealthTracker? = null
    private var lastConnectionException: HealthTrackerException? = null

    private var resolvedHrTrackerType: HealthTrackerType? = null
    private var resolvedSpo2TrackerType: HealthTrackerType? = null

    private var hrSampleCount: Long = 0L
    private val recentValidIbiWindow = ArrayDeque<Int>(MAX_IBI_WINDOW_SIZE)

    private val _state = MutableStateFlow(
        SensorDiagnosticsSnapshot(
            permissions = readPermissionStatus(),
        )
    )
    val state: StateFlow<SensorDiagnosticsSnapshot> = _state.asStateFlow()

    fun refreshPermissions(): PermissionStatus {
        val status = readPermissionStatus()
        _state.update { current ->
            val clearedError =
                if (status.allRequiredGranted && current.lastError?.code == "PERMISSION_MISSING") {
                    null
                } else {
                    current.lastError
                }
            current.copy(permissions = status, lastError = clearedError)
        }
        return status
    }

    fun missingPermissions(): List<String> {
        val foreground = WearSensorParsers.requiredPermissionsForApiLevel(Build.VERSION.SDK_INT)
        val missingFg = foreground.filter { perm ->
            ContextCompat.checkSelfPermission(appContext, perm) != PackageManager.PERMISSION_GRANTED
        }
        if (missingFg.isNotEmpty()) return missingFg
        val bg = WearSensorParsers.backgroundStepPermissionsForApiLevel(Build.VERSION.SDK_INT)
        return bg.filter { perm ->
            ContextCompat.checkSelfPermission(appContext, perm) != PackageManager.PERMISSION_GRANTED
        }
    }

    fun connect() {
        synchronized(stateLock) {
            refreshPermissions()
            stopAllTrackersLocked()
            disconnectServiceLocked()

            lastConnectionException = null
            _state.update {
                it.copy(
                    connectionState = SdkConnectionState.CONNECTING,
                    availability = TrackerAvailability(),
                    lastError = null,
                    lastFlushStatus = null,
                )
            }

            try {
                val service = HealthTrackingService(connectionListener, appContext)
                healthTrackingService = service
                service.connectService()
            } catch (t: Throwable) {
                Log.e(TAG, "Failed to initialize HealthTrackingService", t)
                healthTrackingService = null
                _state.update {
                    it.copy(
                        connectionState = SdkConnectionState.CONNECTION_FAILED,
                        lastError = SdkErrorInfo(
                            code = "CONNECT_EXCEPTION",
                            message = t.message ?: t.javaClass.simpleName,
                            developerModeHint = false,
                            hasResolution = false,
                        ),
                    )
                }
            }
        }
    }

    fun resolveConnectionError(activity: Activity): Boolean {
        val exception = synchronized(stateLock) { lastConnectionException } ?: return false
        if (!exception.hasResolution()) return false
        return try {
            exception.resolve(activity)
            true
        } catch (t: Throwable) {
            Log.e(TAG, "HealthTrackerException.resolve() failed", t)
            _state.update {
                it.copy(
                    lastError = SdkErrorInfo(
                        code = "RESOLVE_FAILED",
                        message = t.message ?: "Unable to launch Samsung resolution flow",
                    )
                )
            }
            false
        }
    }

    fun startHeartRateTracking(): Boolean {
        synchronized(stateLock) {
            val perms = refreshPermissions()
            if (!perms.heartRateGranted) {
                _state.update {
                    it.copy(
                        lastError = SdkErrorInfo(
                            code = "PERMISSION_MISSING",
                            message = "Missing Heart Rate permission (${perms.heartRatePermission}).",
                        )
                    )
                }
                return false
            }

            val service = healthTrackingService
            if (service == null || _state.value.connectionState != SdkConnectionState.CONNECTED) {
                _state.update {
                    it.copy(
                        lastError = SdkErrorInfo(
                            code = "NOT_CONNECTED",
                            message = "Connect to Samsung Health Sensor Service first.",
                        )
                    )
                }
                return false
            }

            val hrType = resolvedHrTrackerType
            if (hrType == null) {
                _state.update {
                    it.copy(
                        lastError = SdkErrorInfo(
                            code = "UNSUPPORTED_TRACKER",
                            message = "Heart Rate tracker is not supported on this device.",
                        )
                    )
                }
                return false
            }

            // Official Samsung SDK rule: never run SpO2_ON_DEMAND concurrently with Heart Rate.
            stopSpO2Locked()
            stopHeartRateLocked()

            hrSampleCount = 0L
            recentValidIbiWindow.clear()

            return try {
                val tracker = service.getHealthTracker(hrType)
                // Set active reference & state BEFORE setEventListener() so any synchronous/reentrant
                // TrackerError callback (e.g. SDK_POLICY_ERROR / PERMISSION_ERROR) is never overwritten
                // and can cleanly unset the listener.
                heartRateTracker = tracker
                _state.update {
                    it.copy(
                        isHeartRateTracking = true,
                        lastFlushStatus = null,
                        lastError = null,
                    )
                }
                tracker.setEventListener(heartRateListener)
                heartRateTracker != null
            } catch (t: Throwable) {
                Log.e(TAG, "Unable to start Heart Rate tracker ($hrType)", t)
                stopHeartRateLocked()
                _state.update {
                    it.copy(
                        isHeartRateTracking = false,
                        lastError = SdkErrorInfo(
                            code = "HR_START_FAILED",
                            message = t.message ?: t.javaClass.simpleName,
                            developerModeHint = t is SecurityException,
                        ),
                    )
                }
                false
            }
        }
    }

    fun flushHeartRate(): Boolean {
        synchronized(stateLock) {
            val tracker = heartRateTracker
            if (tracker == null || !_state.value.isHeartRateTracking) {
                _state.update { it.copy(lastFlushStatus = "HR tracker not active") }
                return false
            }
            return try {
                val accepted = tracker.flush()
                _state.update {
                    it.copy(
                        lastFlushStatus = if (accepted) "Flush requested..." else "Flush rejected by service"
                    )
                }
                accepted
            } catch (t: Throwable) {
                Log.e(TAG, "Heart Rate flush() failed", t)
                _state.update {
                    it.copy(lastFlushStatus = "Flush error: ${t.message ?: t.javaClass.simpleName}")
                }
                false
            }
        }
    }

    fun stopHeartRateTracking() {
        synchronized(stateLock) {
            stopHeartRateLocked()
        }
    }

    fun startSpO2Measurement(): Boolean {
        synchronized(stateLock) {
            val perms = refreshPermissions()
            if (!perms.spo2Granted) {
                _state.update {
                    it.copy(
                        lastError = SdkErrorInfo(
                            code = "PERMISSION_MISSING",
                            message = "Missing SpO2 permission (${perms.spo2Permission}).",
                        )
                    )
                }
                return false
            }

            val service = healthTrackingService
            if (service == null || _state.value.connectionState != SdkConnectionState.CONNECTED) {
                _state.update {
                    it.copy(
                        lastError = SdkErrorInfo(
                            code = "NOT_CONNECTED",
                            message = "Connect to Samsung Health Sensor Service first.",
                        )
                    )
                }
                return false
            }

            val spo2Type = resolvedSpo2TrackerType
            if (spo2Type == null) {
                _state.update {
                    it.copy(
                        lastError = SdkErrorInfo(
                            code = "UNSUPPORTED_TRACKER",
                            message = "SpO2 on-demand tracker is not supported on this device.",
                        )
                    )
                }
                return false
            }

            // Official Samsung SDK rule: pause Heart Rate tracker before running SpO2 on-demand.
            stopHeartRateLocked()
            stopSpO2Locked()

            return try {
                val tracker = service.getHealthTracker(spo2Type)
                // Set active reference & state BEFORE setEventListener() so any synchronous/reentrant
                // TrackerError callback (e.g. SDK_POLICY_ERROR / PERMISSION_ERROR) is never overwritten.
                spo2Tracker = tracker
                _state.update {
                    it.copy(
                        isSpO2Measuring = true,
                        lastSpO2 = SpO2Reading(
                            spo2Percent = null,
                            statusCode = 0,
                            statusLabel = "Starting (~30s, keep wrist still)",
                            quality = SensorQualityLevel.INITIALIZING,
                            heartRateBpm = null,
                            accuracyFlag = null,
                            timestampEpochMs = System.currentTimeMillis(),
                            isComplete = false,
                            isTerminal = false,
                        ),
                        lastError = null,
                    )
                }
                tracker.setEventListener(spo2Listener)
                spo2Tracker != null
            } catch (t: Throwable) {
                Log.e(TAG, "Unable to start SpO2 tracker ($spo2Type)", t)
                stopSpO2Locked()
                _state.update {
                    it.copy(
                        isSpO2Measuring = false,
                        lastError = SdkErrorInfo(
                            code = "SPO2_START_FAILED",
                            message = t.message ?: t.javaClass.simpleName,
                            developerModeHint = t is SecurityException,
                        ),
                    )
                }
                false
            }
        }
    }

    fun stopSpO2Measurement() {
        synchronized(stateLock) {
            stopSpO2Locked()
        }
    }

    fun stopAllTrackers() {
        synchronized(stateLock) {
            stopAllTrackersLocked()
        }
    }

    fun disconnect() {
        synchronized(stateLock) {
            stopAllTrackersLocked()
            disconnectServiceLocked()
            lastConnectionException = null
            resolvedHrTrackerType = null
            resolvedSpo2TrackerType = null
            _state.update {
                it.copy(
                    connectionState = SdkConnectionState.DISCONNECTED,
                    isHeartRateTracking = false,
                    isSpO2Measuring = false,
                )
            }
        }
    }

    private fun readPermissionStatus(): PermissionStatus {
        val hrPerm = WearSensorParsers.requiredHeartRatePermission(Build.VERSION.SDK_INT)
        val spo2Perm = WearSensorParsers.requiredSpO2Permission(Build.VERSION.SDK_INT)
        val bgPerm = WearSensorParsers.requiredBackgroundSensorPermission(Build.VERSION.SDK_INT)
        return PermissionStatus(
            heartRatePermission = hrPerm,
            heartRateGranted = ContextCompat.checkSelfPermission(
                appContext,
                hrPerm,
            ) == PackageManager.PERMISSION_GRANTED,
            spo2Permission = spo2Perm,
            spo2Granted = ContextCompat.checkSelfPermission(
                appContext,
                spo2Perm,
            ) == PackageManager.PERMISSION_GRANTED,
            backgroundSensorPermission = bgPerm,
            backgroundSensorGranted = bgPerm == null || ContextCompat.checkSelfPermission(
                appContext,
                bgPerm,
            ) == PackageManager.PERMISSION_GRANTED,
        )
    }

    private fun stopHeartRateLocked() {
        val tracker = heartRateTracker
        heartRateTracker = null
        if (tracker != null) {
            try {
                tracker.unsetEventListener()
            } catch (t: Throwable) {
                Log.w(TAG, "Error unsetting Heart Rate listener", t)
            }
        }
        _state.update { it.copy(isHeartRateTracking = false) }
        if (tracker != null) {
            eventObserver?.onHeartRateTrackerStopped()
        }
    }

    private fun stopSpO2Locked() {
        val tracker = spo2Tracker
        spo2Tracker = null
        if (tracker != null) {
            try {
                tracker.unsetEventListener()
            } catch (t: Throwable) {
                Log.w(TAG, "Error unsetting SpO2 listener", t)
            }
        }
        _state.update { current ->
            val updatedSpO2 = current.lastSpO2?.let { prev ->
                if (!prev.isTerminal) {
                    prev.copy(
                        statusLabel = "Stopped before completion",
                        isTerminal = true,
                    )
                } else {
                    prev
                }
            }
            current.copy(isSpO2Measuring = false, lastSpO2 = updatedSpO2)
        }
    }

    private fun stopAllTrackersLocked() {
        stopHeartRateLocked()
        stopSpO2Locked()
    }

    private fun disconnectServiceLocked() {
        val service = healthTrackingService
        healthTrackingService = null
        if (service != null) {
            try {
                service.disconnectService()
            } catch (t: Throwable) {
                Log.w(TAG, "Error disconnecting HealthTrackingService", t)
            }
        }
    }

    private val connectionListener = object : ConnectionListener {
        override fun onConnectionSuccess() {
            synchronized(stateLock) {
                val service = healthTrackingService ?: return
                try {
                    val capability = service.trackingCapability
                    val supportedList = capability?.supportHealthTrackerTypes.orEmpty()
                    val supportedNames = supportedList.map { it.name }
                    val supportedNameSet = supportedNames.toSet()

                    val preferredHrName = WearSensorParsers.selectPreferredHeartRateTracker(supportedNameSet)
                    val preferredSpo2Name = WearSensorParsers.selectPreferredSpO2Tracker(supportedNameSet)

                    resolvedHrTrackerType = supportedList.firstOrNull { it.name == preferredHrName }
                    resolvedSpo2TrackerType = supportedList.firstOrNull { it.name == preferredSpo2Name }

                    val availability = TrackerAvailability(
                        serviceVersion = capability?.version,
                        supportedTrackers = supportedNames.sorted(),
                        heartRateTrackerType = preferredHrName,
                        spo2TrackerType = preferredSpo2Name,
                    )

                    _state.update {
                        it.copy(
                            connectionState = SdkConnectionState.CONNECTED,
                            availability = availability,
                            lastError = null,
                        )
                    }
                    Log.i(
                        TAG,
                        "Connected to Samsung Health Sensor Service v=${availability.serviceVersion}, " +
                            "supported=${availability.supportedTrackers.size}, " +
                            "hr=${availability.heartRateTrackerType}, spo2=${availability.spo2TrackerType}"
                    )
                    eventObserver?.onSdkConnected()
                } catch (t: Throwable) {
                    Log.e(TAG, "Connected but failed to query trackingCapability", t)
                    _state.update {
                        it.copy(
                            connectionState = SdkConnectionState.CONNECTION_FAILED,
                            lastError = SdkErrorInfo(
                                code = "CAPABILITY_QUERY_FAILED",
                                message = t.message ?: t.javaClass.simpleName,
                            ),
                        )
                    }
                }
            }
        }

        override fun onConnectionEnded() {
            synchronized(stateLock) {
                stopAllTrackersLocked()
                _state.update {
                    it.copy(
                        connectionState = SdkConnectionState.DISCONNECTED,
                        lastError = SdkErrorInfo(
                            code = "CONNECTION_ENDED",
                            message = "Connection to Samsung Health Sensor Service ended.",
                        ),
                    )
                }
            }
        }

        override fun onConnectionFailed(exception: HealthTrackerException) {
            synchronized(stateLock) {
                stopAllTrackersLocked()
                lastConnectionException = exception
                val errorCode = exception.errorCode
                val (codeLabel, message, devHint) = when (errorCode) {
                    HealthTrackerException.PACKAGE_NOT_INSTALLED -> Triple(
                        "PACKAGE_NOT_INSTALLED",
                        "Samsung Health Sensor Service is not installed on this watch.",
                        false,
                    )
                    HealthTrackerException.OLD_PLATFORM_VERSION -> Triple(
                        "OLD_PLATFORM_VERSION",
                        "Samsung Health Sensor Service version is outdated; update required.",
                        false,
                    )
                    else -> Triple(
                        "CONNECTION_FAILED_$errorCode",
                        exception.message ?: "Connection failed (code=$errorCode). Check Developer Mode in Health Sensor Service.",
                        true,
                    )
                }
                Log.e(TAG, "Connection failed: $codeLabel ($message), hasResolution=${exception.hasResolution()}")
                _state.update {
                    it.copy(
                        connectionState = SdkConnectionState.CONNECTION_FAILED,
                        lastError = SdkErrorInfo(
                            code = codeLabel,
                            message = message,
                            developerModeHint = devHint,
                            hasResolution = exception.hasResolution(),
                        ),
                    )
                }
            }
        }
    }

    private val heartRateListener = object : HealthTracker.TrackerEventListener {
        override fun onDataReceived(dataPoints: List<DataPoint>) {
            if (dataPoints.isEmpty()) return
            val callbackReceivedAtUtcMs = System.currentTimeMillis()
            val validReadings = mutableListOf<HeartRateReading>()
            val rawCount = dataPoints.size
            var invalidCount = 0
            synchronized(stateLock) {
                // Guard against stale in-flight Binder callbacks arriving after tracker stop.
                if (heartRateTracker == null) return
                var latestReading: HeartRateReading? = null
                // HR-02: Single chronological pass so per-point diagnostic RMSSD never leaks
                // future batch IBIs onto earlier points, AND enforce technical bounds 20..300 BPM
                // + explicit VALID (status == 1) BEFORE any runtime observation or queueing.
                for (dp in dataPoints) {
                    val bpm = safeGetValue(dp, ValueKey.HeartRateSet.HEART_RATE)
                    val hrStatus = safeGetValue(dp, ValueKey.HeartRateSet.HEART_RATE_STATUS) ?: 0
                    val ibiList = safeGetValue(dp, ValueKey.HeartRateSet.IBI_LIST).orEmpty()
                    val ibiStatusList = safeGetValue(dp, ValueKey.HeartRateSet.IBI_STATUS_LIST).orEmpty()

                    val validIbis = WearSensorParsers.extractValidIbiValues(ibiList, ibiStatusList)
                    for (ibi in validIbis) {
                        if (recentValidIbiWindow.size >= MAX_IBI_WINDOW_SIZE) {
                            recentValidIbiWindow.removeFirst()
                        }
                        recentValidIbiWindow.addLast(ibi)
                    }

                    val (quality, statusLabel) = WearSensorParsers.classifyHeartRateStatus(hrStatus)
                    // Technical admissibility: explicit Samsung VALID status (1) AND 20..300 BPM.
                    val validBpm = if (quality == SensorQualityLevel.VALID) {
                        bpm?.takeIf { it in 20..300 }
                    } else {
                        null
                    }
                    hrSampleCount += 1L
                    val reading = HeartRateReading(
                        bpm = validBpm,
                        statusCode = hrStatus,
                        statusLabel = statusLabel,
                        quality = quality,
                        rawIbiMsList = ibiList,
                        rawIbiStatusList = ibiStatusList,
                        validIbiMsList = validIbis,
                        diagnosticRmssdMs = WearSensorParsers.computeDiagnosticRmssdMs(
                            recentValidIbiWindow.toList()
                        ),
                        totalValidIbiCount = recentValidIbiWindow.size,
                        timestampEpochMs = dp.timestamp,
                        sampleCount = hrSampleCount,
                    )
                    latestReading = reading
                    if (validBpm != null && dp.timestamp > 0L) {
                        validReadings.add(reading)
                    } else {
                        invalidCount += 1
                    }
                }

                if (latestReading != null) {
                    _state.update {
                        it.copy(
                            lastHeartRate = latestReading,
                            lastError = null,
                        )
                    }
                }
            }
            val metrics = HeartRateCallbackMetrics(
                rawCount = rawCount,
                invalidCount = invalidCount,
                validCount = validReadings.size,
                callbackReceivedAtUtcMs = callbackReceivedAtUtcMs,
            )
            if (rawCount > 1 || invalidCount > 0) {
                Log.d(
                    TAG,
                    "HR SDK callback summary: raw=$rawCount valid=${validReadings.size} invalid=$invalidCount",
                )
            }
            eventObserver?.onHeartRateBatch(validReadings, callbackReceivedAtUtcMs, metrics)
        }

        override fun onFlushCompleted() {
            val completedAtUtcMs = System.currentTimeMillis()
            synchronized(stateLock) {
                if (heartRateTracker == null) return
                _state.update { it.copy(lastFlushStatus = "Flush completed") }
            }
            eventObserver?.onHeartRateFlushCompleted(completedAtUtcMs)
        }

        override fun onError(trackerError: HealthTracker.TrackerError) {
            handleTrackerError("HR", trackerError)
        }
    }

    private val spo2Listener = object : HealthTracker.TrackerEventListener {
        override fun onDataReceived(dataPoints: List<DataPoint>) {
            if (dataPoints.isEmpty()) return
            synchronized(stateLock) {
                // Guard against stale in-flight Binder callbacks arriving after tracker stop.
                if (spo2Tracker == null) return
                var latestSpO2: SpO2Reading? = null
                for (dp in dataPoints) {
                    val statusCode = safeGetValue(dp, ValueKey.SpO2Set.STATUS) ?: 0
                    val spo2Raw = safeGetValue(dp, ValueKey.SpO2Set.SPO2)
                    val hrRaw = safeGetValue(dp, ValueKey.SpO2Set.HEART_RATE)
                    val accuracyRaw = safeGetValue(dp, ValueKey.SpO2Set.ACCURACY_FLAG)

                    val (quality, statusLabel) = WearSensorParsers.classifySpO2Status(statusCode)
                    val isComplete = statusCode == 2
                    val isTerminal = WearSensorParsers.isSpO2TerminalStatus(statusCode)

                    latestSpO2 = SpO2Reading(
                        spo2Percent = spo2Raw?.takeIf { it in 1..100 },
                        statusCode = statusCode,
                        statusLabel = statusLabel,
                        quality = quality,
                        heartRateBpm = hrRaw?.takeIf { it > 0 },
                        accuracyFlag = accuracyRaw,
                        timestampEpochMs = dp.timestamp,
                        isComplete = isComplete,
                        isTerminal = isTerminal,
                    )
                }

                if (latestSpO2 != null) {
                    _state.update { it.copy(lastSpO2 = latestSpO2, lastError = null) }
                    if (latestSpO2.isTerminal) {
                        stopSpO2Locked()
                    }
                    eventObserver?.onSpO2Reading(latestSpO2)
                }
            }
        }

        override fun onFlushCompleted() {
            // SpO2 on-demand does not use batch flushing.
        }

        override fun onError(trackerError: HealthTracker.TrackerError) {
            handleTrackerError("SPO2", trackerError)
        }
    }

    private fun handleTrackerError(source: String, trackerError: HealthTracker.TrackerError) {
        synchronized(stateLock) {
            if (source == "HR" && heartRateTracker == null) return
            if (source == "SPO2" && spo2Tracker == null) return
            if (source == "HR") {
                stopHeartRateLocked()
            } else {
                stopSpO2Locked()
            }
            val errorInfo = when (trackerError) {
                HealthTracker.TrackerError.PERMISSION_ERROR -> SdkErrorInfo(
                    code = "${source}_PERMISSION_ERROR",
                    message = "Permission denied by Samsung Health Sensor Service. Grant watch sensor permissions.",
                    developerModeHint = false,
                )
                HealthTracker.TrackerError.SDK_POLICY_ERROR -> SdkErrorInfo(
                    code = "${source}_SDK_POLICY_ERROR",
                    message = "SDK_POLICY_ERROR: Enable Developer Mode in Settings -> Apps -> Health Sensor Service (tap title 10x) for debug builds.",
                    developerModeHint = true,
                )
            }
            Log.e(TAG, "Tracker error [$source]: ${trackerError.name}")
            _state.update { it.copy(lastError = errorInfo) }
            if (source == "SPO2") {
                eventObserver?.onSpO2TerminalError(errorInfo)
            }
        }
    }

    private fun <T> safeGetValue(dp: DataPoint, key: ValueKey<T>): T? = try {
        dp.getValue(key)
    } catch (_: Throwable) {
        null
    }

    companion object {
        private const val TAG = "AegisWearSensor"
        private const val MAX_IBI_WINDOW_SIZE = 30
    }
}
