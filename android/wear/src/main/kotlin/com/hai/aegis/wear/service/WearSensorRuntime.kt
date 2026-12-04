package com.hai.aegis.wear.service

import android.content.Context
import android.os.Build
import android.os.PowerManager
import android.util.Log
import com.hai.aegis.wear.sensor.HeartRateReading
import com.hai.aegis.wear.sensor.SamsungHealthSensorManager
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SdkErrorInfo
import com.hai.aegis.wear.sensor.SpO2Reading
import com.hai.aegis.wear.transport.CommandValidationStatus
import com.hai.aegis.wear.transport.SpO2ResumeCoordinator
import com.hai.aegis.wear.transport.WearCommand
import com.hai.aegis.wear.transport.WearCommandAck
import com.hai.aegis.wear.transport.WearCommandGuard
import com.hai.aegis.wear.transport.WearCommandType
import com.hai.aegis.wear.transport.WearDataLayerTransporter
import com.hai.aegis.wear.transport.WearTelemetryQueueStore
import com.hai.aegis.wear.transport.WearTelemetryRecord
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
import org.json.JSONObject

data class WearTransportRuntimeStatus(
    val foregroundServiceRunning: Boolean = false,
    val boundPatientHash: String? = null,
    val pendingTelemetryCount: Int = 0,
    val lastCommandSummary: String? = null,
    val lastBatchSentAtUtcMs: Long? = null,
    val flushCadenceSeconds: Int = 60,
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
    private val powerManager = appContext.getSystemService(Context.POWER_SERVICE) as? PowerManager

    val sensorManager = SamsungHealthSensorManager(appContext)
    val queueStore = WearTelemetryQueueStore(appContext)
    val transporter = WearDataLayerTransporter(appContext)

    private val commandMutex = Mutex()
    private val flushMutex = Mutex()
    private val resumeLock = Any()
    private val spo2ResumeCoordinator = SpO2ResumeCoordinator()
    private var spo2TimeoutJob: Job? = null

    private val hrEmitLock = Any()
    private var lastEmittedHrUtcMs: Long = 0L
    private val pendingIbisSinceLastEmit = mutableListOf<Int>()

    private val _transportStatus = MutableStateFlow(
        WearTransportRuntimeStatus(
            boundPatientHash = queueStore.getBoundPatientHash(),
            pendingTelemetryCount = queueStore.pendingRecordCount(),
            flushCadenceSeconds = queueStore.getFlushCadenceSeconds(),
        )
    )
    val transportStatus: StateFlow<WearTransportRuntimeStatus> = _transportStatus.asStateFlow()

    init {
        sensorManager.setEventObserver(this)
    }

    fun isScreenInteractive(): Boolean = powerManager?.isInteractive ?: true

    fun markForegroundServiceRunning(running: Boolean) {
        _transportStatus.update { it.copy(foregroundServiceRunning = running) }
    }

    fun ensureSdkConnected() {
        val state = sensorManager.state.value.connectionState
        if (state == SdkConnectionState.DISCONNECTED || state == SdkConnectionState.CONNECTION_FAILED) {
            sensorManager.connect()
        }
    }

    override fun onSdkConnected() {
        scope.launch {
            if (queueStore.isHrDesiredActive() &&
                !sensorManager.state.value.isHeartRateTracking &&
                !sensorManager.state.value.isSpO2Measuring
            ) {
                Log.i(TAG, "SDK connected; restoring desired background HR monitoring")
                sensorManager.startHeartRateTracking()
            }
            flushOutboundQueue()
        }
    }

    override fun onHeartRateReading(reading: HeartRateReading) {
        val bpm = reading.bpm ?: return
        if (reading.timestampEpochMs <= 0L) return
        val interactive = isScreenInteractive()

        scope.launch {
            val emitRecord: WearTelemetryRecord? = synchronized(hrEmitLock) {
                if (reading.validIbiMsList.isNotEmpty()) {
                    pendingIbisSinceLastEmit.addAll(reading.validIbiMsList)
                    while (pendingIbisSinceLastEmit.size > MAX_PER_RECORD_IBIS) {
                        pendingIbisSinceLastEmit.removeAt(0)
                    }
                }
                val elapsedSinceEmit = reading.timestampEpochMs - lastEmittedHrUtcMs
                // Emit every >=10s while screen is interactive, or every >=5s for hardware-batched screen-off samples.
                val minEmitIntervalMs = if (interactive) 10_000L else 5_000L
                val isFirst = lastEmittedHrUtcMs == 0L
                val isNewBatchTimestamp = elapsedSinceEmit >= minEmitIntervalMs || elapsedSinceEmit < 0L
                if (!isFirst && !isNewBatchTimestamp) {
                    null
                } else {
                    lastEmittedHrUtcMs = reading.timestampEpochMs
                    val collectedIbis = pendingIbisSinceLastEmit.toList()
                    pendingIbisSinceLastEmit.clear()
                    val patientHash = queueStore.getBoundPatientHash().orEmpty()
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
                        watchModel = Build.MODEL.orEmpty(),
                    )
                }
            }

            if (emitRecord != null) {
                queueStore.enqueueRecord(emitRecord)
                refreshTransportCounts()
                // Opportunistic flush when >= 3 records queued or screen is off (batched wake-up)
                if (!interactive || queueStore.pendingRecordCount() >= 3) {
                    flushOutboundQueue()
                }
            }
        }
    }

    override fun onSpO2Reading(reading: SpO2Reading) {
        if (!reading.isTerminal) return
        val interactive = isScreenInteractive()

        scope.launch {
            cancelSpO2FailsafeTimer()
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
                )
                queueStore.enqueueRecord(rec)
                refreshTransportCounts()
                ackStatus = "completed"
                ackDetail = "SpO2 completed (${reading.statusLabel}, screen_interactive=$interactive)"
            } else {
                // Never fabricate SpO2 on motion (-4), low signal (-5), or timeout (-6)
                ackStatus = if (reading.statusCode == -6) "timeout" else "error"
                ackDetail = "SpO2 did not complete: ${reading.statusLabel} (screen_interactive=$interactive)"
            }

            // Guarantee HR automatic resumption if HR was active prior to SpO2!
            if (shouldResumeHr || queueStore.isHrDesiredActive()) {
                Log.i(TAG, "SpO2 finished ($ackStatus); automatically resuming HR monitoring")
                sensorManager.startHeartRateTracking()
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
            val commandId: String?
            val shouldResumeHr: Boolean
            synchronized(resumeLock) {
                commandId = spo2ResumeCoordinator.activeSpO2CommandId
                shouldResumeHr = spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
            }

            if (shouldResumeHr || queueStore.isHrDesiredActive()) {
                Log.i(TAG, "SpO2 error (${error.code}); automatically resuming HR monitoring")
                sensorManager.startHeartRateTracking()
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

    fun handleIncomingCommandJson(rawJson: String) {
        scope.launch {
            val cmd = WearCommand.fromJson(rawJson)
            if (cmd == null) {
                Log.w(TAG, "Ignoring malformed WearCommand payload")
                return@launch
            }
            handleIncomingCommand(cmd)
        }
    }

    suspend fun handleIncomingCommand(cmd: WearCommand) {
        commandMutex.withLock {
            handleIncomingCommandLocked(cmd)
        }
    }

    private suspend fun handleIncomingCommandLocked(cmd: WearCommand) {
        val nowMs = System.currentTimeMillis()
        val boundHash = queueStore.getBoundPatientHash()
        val validation = WearCommandGuard.evaluate(
            command = cmd,
            nowUtcMs = nowMs,
            boundPatientHash = boundHash,
            lastAppliedSeq = queueStore.getLastAppliedCommandSeq(),
            processedCommandIds = queueStore.getProcessedCommandIds(),
        )

        val interactive = isScreenInteractive()
        when (validation) {
            CommandValidationStatus.REJECT_DUPLICATE -> {
                Log.i(TAG, "Ignoring duplicate command ${cmd.commandId}")
                return
            }
            CommandValidationStatus.REJECT_EXPIRED,
            CommandValidationStatus.REJECT_STALE_SEQ -> {
                Log.w(TAG, "Rejecting stale command ${cmd.commandId} ($validation)")
                transporter.sendCommandAck(
                    WearCommandAck(
                        commandId = cmd.commandId,
                        commandType = cmd.commandType.name,
                        patientHash = cmd.patientHash,
                        status = "rejected_stale",
                        detail = "Command rejected ($validation)",
                        hrActive = sensorManager.state.value.isHeartRateTracking,
                        spo2Active = sensorManager.state.value.isSpO2Measuring,
                        screenInteractive = interactive,
                        timestampUtcMs = nowMs,
                    )
                )
                return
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
                return
            }
            CommandValidationStatus.ACCEPT -> Unit
        }

        // Bind patient hash if unbound (or reset on RESET_PATIENT_BINDING)
        if (cmd.commandType == WearCommandType.RESET_PATIENT_BINDING) {
            cancelSpO2FailsafeTimer()
            synchronized(resumeLock) { spo2ResumeCoordinator.reset() }
            sensorManager.stopAllTrackers()
            queueStore.clearAllPatientScopedState()
            if (cmd.patientHash.isNotBlank()) {
                queueStore.bindPatientHash(cmd.patientHash)
            }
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
            return
        }

        if (boundHash.isNullOrBlank() && cmd.patientHash.isNotBlank()) {
            queueStore.bindPatientHash(cmd.patientHash)
        }
        queueStore.recordProcessedCommand(cmd.commandId, cmd.commandSeq)

        // Ensure SDK is connected before executing sensor commands (wait briefly up to 4s)
        if (cmd.commandType != WearCommandType.PING_STATUS &&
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
                queueStore.setHrDesiredActive(true, cmd.cadenceSeconds)
                var fgsStartNote = ""
                if (!_transportStatus.value.foregroundServiceRunning) {
                    val fgsAttempt = runCatching {
                        WearSensorForegroundService.startMonitoring(appContext, autoStartHr = true)
                    }
                    if (fgsAttempt.isFailure) {
                        val reason = fgsAttempt.exceptionOrNull()?.javaClass?.simpleName ?: "fgs_restricted"
                        fgsStartNote = ", fgs_start_blocked=$reason"
                        Log.w(TAG, "Unable to cold-start WearSensorForegroundService from background: $reason")
                    }
                }
                val started = sensorManager.startHeartRateTracking()
                val fgsNow = _transportStatus.value.foregroundServiceRunning
                if (started) {
                    "applied" to "HR Continuous started (cadence=${cmd.cadenceSeconds}s, fgs=$fgsNow, screen_interactive=$interactive$fgsStartNote)"
                } else {
                    val err = sensorManager.state.value.lastError
                    val st = when (err?.code) {
                        "PERMISSION_MISSING" -> "rejected_permission"
                        "UNSUPPORTED_TRACKER" -> "rejected_unsupported"
                        else -> "error"
                    }
                    st to ((err?.message ?: "Unable to start HR tracking") + " (fgs=$fgsNow$fgsStartNote)")
                }
            }
            WearCommandType.STOP_HR_MONITORING -> {
                queueStore.setHrDesiredActive(false)
                sensorManager.stopHeartRateTracking()
                flushOutboundQueue()
                "applied" to "HR Continuous stopped"
            }
            WearCommandType.FLUSH_HR -> {
                val flushed = sensorManager.flushHeartRate()
                delay(600)
                flushOutboundQueue()
                if (flushed) "applied" to "HR buffer flushed and queued for phone delivery"
                else "error" to (sensorManager.state.value.lastFlushStatus ?: "HR tracker inactive")
            }
            WearCommandType.MEASURE_SPO2 -> {
                val hrWasActive = sensorManager.state.value.isHeartRateTracking || queueStore.isHrDesiredActive()
                synchronized(resumeLock) {
                    spo2ResumeCoordinator.onSpO2Requested(hrWasActive = hrWasActive, commandId = cmd.commandId)
                }
                val started = sensorManager.startSpO2Measurement()
                if (started) {
                    startSpO2FailsafeTimer(cmd.commandId)
                    "accepted_in_progress" to
                        "SpO2 on-demand started (~30s, screen_interactive=$interactive, hr_auto_resume=$hrWasActive)"
                } else {
                    val shouldResume = synchronized(resumeLock) {
                        spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
                    }
                    if (shouldResume) {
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
                sensorManager.stopSpO2Measurement()
                val shouldResume = synchronized(resumeLock) {
                    spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
                }
                if (shouldResume || queueStore.isHrDesiredActive()) {
                    sensorManager.startHeartRateTracking()
                }
                "cancelled" to "SpO2 cancelled; HR resumed=${sensorManager.state.value.isHeartRateTracking}"
            }
            WearCommandType.PING_STATUS -> {
                ensureSdkConnected()
                flushOutboundQueue()
                val snap = sensorManager.state.value
                "applied" to "sdk=${snap.connectionState.name}, fgs=${_transportStatus.value.foregroundServiceRunning}, " +
                    "hr=${snap.isHeartRateTracking}, spo2=${snap.isSpO2Measuring}, " +
                    "pending=${queueStore.pendingRecordCount()}, screen_interactive=$interactive"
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
            if (shouldResume) {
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
        if (shouldResume || queueStore.isHrDesiredActive()) {
            sensorManager.startHeartRateTracking()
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
                    queueStore.acknowledgeBatch(batchId)
                    transporter.deletePendingBatchDataItem(batchId)
                    refreshTransportCounts()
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
        }
    }

    suspend fun performPeriodicFlushCycle() {
        if (sensorManager.state.value.isHeartRateTracking) {
            sensorManager.flushHeartRate()
            delay(800)
        } else if (queueStore.isHrDesiredActive() &&
            !sensorManager.state.value.isSpO2Measuring &&
            sensorManager.state.value.connectionState == SdkConnectionState.CONNECTED
        ) {
            sensorManager.startHeartRateTracking()
        }
        flushOutboundQueue()
    }

    suspend fun flushOutboundQueue() = flushMutex.withLock {
        val now = System.currentTimeMillis()
        val batches = queueStore.promoteQueuedRecordsToBatches(nowUtcMs = now)
        if (batches.isEmpty()) {
            refreshTransportCounts()
            return@withLock
        }
        val model = Build.MODEL.orEmpty()
        val sdkVer = sensorManager.state.value.availability.serviceVersion ?: "1.4.01.00"
        var sentAny = false
        for (batch in batches) {
            queueStore.incrementBatchAttempt(batch.batchId)
            val ok = transporter.sendTelemetryBatch(
                batch = batch,
                watchModel = model,
                sdkVersion = sdkVer,
            )
            if (ok) sentAny = true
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
                    sensorManager.stopSpO2Measurement()
                    val shouldResume = synchronized(resumeLock) {
                        spo2ResumeCoordinator.consumeResumeDecisionOnSpO2Finished()
                    }
                    if (shouldResume || queueStore.isHrDesiredActive()) {
                        sensorManager.startHeartRateTracking()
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
        _transportStatus.update {
            it.copy(
                boundPatientHash = queueStore.getBoundPatientHash(),
                pendingTelemetryCount = queueStore.pendingRecordCount(),
                flushCadenceSeconds = queueStore.getFlushCadenceSeconds(),
            )
        }
    }

    companion object {
        private const val TAG = "AegisWearRuntime"
        private const val MAX_PER_RECORD_IBIS = 20
        private const val SPO2_FAILSAFE_TIMEOUT_MS = 45_000L

        @Volatile
        private var instance: WearSensorRuntime? = null

        fun getInstance(context: Context): WearSensorRuntime =
            instance ?: synchronized(this) {
                instance ?: WearSensorRuntime(context.applicationContext).also { instance = it }
            }
    }
}
