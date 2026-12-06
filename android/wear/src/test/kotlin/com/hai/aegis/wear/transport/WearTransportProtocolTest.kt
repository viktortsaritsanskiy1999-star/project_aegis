package com.hai.aegis.wear.transport

import com.hai.aegis.wear.sensor.PermissionStatus
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SdkErrorInfo
import com.hai.aegis.wear.sensor.SensorDiagnosticsSnapshot
import com.hai.aegis.wear.service.WearTransportRuntimeStatus
import com.hai.aegis.wear.ui.WearCompanionUiState
import com.hai.aegis.wear.ui.WearCompanionUiStateResolver
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WearTransportProtocolTest {

    @Test
    fun wearCommandGuard_rejectsDuplicateExpiredStaleSeqAndCrossPatient() {
        val now = 1_764_860_000_000L
        val validCmd = WearCommand(
            commandId = "cmd_001",
            commandSeq = 5L,
            commandType = WearCommandType.MEASURE_SPO2,
            patientHash = "pat_hash_alpha",
            issuedAtUtcMs = now - 1_000L,
            expiresAtUtcMs = now + 60_000L,
        )

        assertEquals(
            CommandValidationStatus.ACCEPT,
            WearCommandGuard.evaluate(
                command = validCmd,
                nowUtcMs = now,
                boundPatientHash = "pat_hash_alpha",
                lastAppliedSeq = 4L,
                processedCommandIds = emptySet(),
            ),
        )

        // Duplicate command_id rejected
        assertEquals(
            CommandValidationStatus.REJECT_DUPLICATE,
            WearCommandGuard.evaluate(
                command = validCmd,
                nowUtcMs = now,
                boundPatientHash = "pat_hash_alpha",
                lastAppliedSeq = 4L,
                processedCommandIds = setOf("cmd_001"),
            ),
        )

        // Expired command rejected
        assertEquals(
            CommandValidationStatus.REJECT_EXPIRED,
            WearCommandGuard.evaluate(
                command = validCmd.copy(commandId = "cmd_002", expiresAtUtcMs = now - 1L),
                nowUtcMs = now,
                boundPatientHash = "pat_hash_alpha",
                lastAppliedSeq = 4L,
                processedCommandIds = emptySet(),
            ),
        )

        // Out-of-order / stale command_seq rejected
        assertEquals(
            CommandValidationStatus.REJECT_STALE_SEQ,
            WearCommandGuard.evaluate(
                command = validCmd.copy(commandId = "cmd_003", commandSeq = 4L),
                nowUtcMs = now,
                boundPatientHash = "pat_hash_alpha",
                lastAppliedSeq = 4L,
                processedCommandIds = emptySet(),
            ),
        )

        // Cross-patient command rejected (including blank patient_hash when already bound)
        assertEquals(
            CommandValidationStatus.REJECT_PATIENT_MISMATCH,
            WearCommandGuard.evaluate(
                command = validCmd.copy(commandId = "cmd_004", patientHash = "pat_hash_beta"),
                nowUtcMs = now,
                boundPatientHash = "pat_hash_alpha",
                lastAppliedSeq = 4L,
                processedCommandIds = emptySet(),
            ),
        )
        assertEquals(
            CommandValidationStatus.REJECT_PATIENT_MISMATCH,
            WearCommandGuard.evaluate(
                command = validCmd.copy(commandId = "cmd_004b", patientHash = ""),
                nowUtcMs = now,
                boundPatientHash = "pat_hash_alpha",
                lastAppliedSeq = 4L,
                processedCommandIds = emptySet(),
            ),
        )

        // RESET_PATIENT_BINDING explicitly allowed across patients
        assertEquals(
            CommandValidationStatus.ACCEPT,
            WearCommandGuard.evaluate(
                command = validCmd.copy(
                    commandId = "cmd_005",
                    commandType = WearCommandType.RESET_PATIENT_BINDING,
                    patientHash = "pat_hash_beta",
                    commandSeq = 1L,
                ),
                nowUtcMs = now,
                boundPatientHash = "pat_hash_alpha",
                lastAppliedSeq = 4L,
                processedCommandIds = emptySet(),
            ),
        )
    }

    @Test
    fun telemetryRecord_classifiesLiveVsDelayedAndMarksRmssdNonClinical() {
        val measuredAt = 1_764_860_000_000L
        assertEquals("live", WearTelemetryRecord.classifyDeliveryMode(measuredAt, measuredAt + 30_000L))
        assertEquals("live", WearTelemetryRecord.classifyDeliveryMode(measuredAt, measuredAt + 180_000L))
        assertEquals("delayed_batch", WearTelemetryRecord.classifyDeliveryMode(measuredAt, measuredAt + 180_001L))

        val rec = WearTelemetryRecord(
            recordId = WearTelemetryRecord.buildHeartRateRecordId("pat_a", measuredAt, 72),
            metricType = "heart_rate",
            measuredAtUtcMs = measuredAt,
            pulseBpm = 72,
            unit = "bpm",
            sensorStatusCode = 1,
            sensorQuality = "valid",
            ibiMsList = listOf(810, 830),
            ibiValidCount = 2,
            diagnosticRmssdMs = 20.0,
            screenInteractiveAtCapture = false,
            watchModel = "SM-L500",
        )
        val json = rec.toJson(sentAtUtcMs = measuredAt + 15_000L)
        assertEquals("live", json.getString("delivery_mode"))
        assertEquals(20.0, json.getDouble("diagnostic_rmssd_ms"), 0.001)
        assertFalse(json.getBoolean("diagnostic_rmssd_clinical_validated"))
        assertFalse(json.has("hrv_rmssd_ms"))

        val parsed = WearTelemetryRecord.fromJson(json)
        assertNotNull(parsed)
        assertEquals(rec.recordId, parsed!!.recordId)
        assertEquals(listOf(810, 830), parsed.ibiMsList)
    }

    @Test
    fun spo2ResumeCoordinator_resumesHrAfterAnyTerminalOutcomeOnlyWhenPreviouslyActive() {
        val coord = SpO2ResumeCoordinator()

        // HR was NOT active -> do not resume
        coord.onSpO2Requested(hrWasActive = false, commandId = "cmd_s1")
        assertFalse(coord.consumeResumeDecisionOnSpO2Finished())

        // HR WAS active -> resume once and clear
        coord.onSpO2Requested(hrWasActive = true, commandId = "cmd_s2")
        assertEquals("cmd_s2", coord.activeSpO2CommandId)
        assertTrue(coord.consumeResumeDecisionOnSpO2Finished())
        assertFalse(coord.consumeResumeDecisionOnSpO2Finished())

        // Re-request during pending resume keeps HR resume intent intact
        coord.onSpO2Requested(hrWasActive = true, commandId = "cmd_s3")
        coord.onSpO2Requested(hrWasActive = false, commandId = "cmd_s4")
        assertTrue(coord.consumeResumeDecisionOnSpO2Finished())

        // Step 4: STOP_HR_MONITORING during active SpO2 cancels pending HR resume
        // while preserving activeSpO2CommandId for honest SpO2 ACK reporting.
        coord.onSpO2Requested(hrWasActive = true, commandId = "cmd_s5")
        coord.cancelPendingHrResume()
        assertEquals("cmd_s5", coord.activeSpO2CommandId)
        assertFalse(coord.consumeResumeDecisionOnSpO2Finished())
    }

    @Test
    fun hr02_anomalyObservationGuard_usesAuthoritativeBaselineAndNeverDropsMeasurements() {
        val thresholds = WearObservationThresholds(
            minBpm = 48,
            maxBpm = 118,
            spikeDeltaBpm = 28,
            criticalLowBpm = 40,
            criticalHighBpm = 140,
            source = "pro",
            referenceBaselineBpm = 70,
            referenceBaselineSource = "authoritative_clinical_baseline",
            referenceBaselineOrigin = "samsung_health_24h_median",
            authoritativeParametersAvailable = true,
        )

        // Round-trip authoritative baseline fields in observation_thresholds JSON
        val parsed = WearObservationThresholds.fromJson(thresholds.toJson())
        assertNotNull(parsed)
        assertEquals(70, parsed!!.referenceBaselineBpm)
        assertEquals("authoritative_clinical_baseline", parsed.referenceBaselineSource)
        assertEquals("samsung_health_24h_median", parsed.referenceBaselineOrigin)
        assertTrue(parsed.authoritativeParametersAvailable)

        // Technical admissibility guard rejects bpm=15 BEFORE deviation / critical detection
        assertFalse(WearAnomalyObservationGuard.isTechnicallyValidBpm(15))
        assertFalse(WearAnomalyObservationGuard.isTechnicallyValidBpm(0))
        assertFalse(WearAnomalyObservationGuard.isTechnicallyValidBpm(301))
        assertTrue(WearAnomalyObservationGuard.isTechnicallyValidBpm(20))
        assertTrue(WearAnomalyObservationGuard.isTechnicallyValidBpm(300))

        val base = 1_764_860_000_000L
        val glitch15 = WearAnomalyObservationGuard.evaluatePriorityFlush(
            mode = "normal",
            bpm = 15,
            nowUtcMs = base,
            lastPriorityFlushUtcMs = 0L,
            thresholds = thresholds,
        )
        assertFalse(glitch15.isValidMeasurement)
        assertFalse(glitch15.isHardCritical)
        assertFalse(glitch15.shouldPriorityFlushNow)

        // Normal resting pulse stays on planned 300s scheduled batch cadence (still valid & queued!)
        val normal72 = WearAnomalyObservationGuard.evaluatePriorityFlush(
            mode = "normal",
            bpm = 72,
            nowUtcMs = base,
            lastPriorityFlushUtcMs = 0L,
            thresholds = thresholds,
        )
        assertTrue(normal72.isValidMeasurement)
        assertFalse(normal72.isAuthoritativeDeviation)
        assertFalse(normal72.shouldPriorityFlushNow)

        val normal95 = WearAnomalyObservationGuard.evaluatePriorityFlush(
            mode = "normal",
            bpm = 95,
            nowUtcMs = base,
            lastPriorityFlushUtcMs = 0L,
            thresholds = thresholds,
        )
        assertTrue(normal95.isValidMeasurement)
        assertFalse(normal95.isAuthoritativeDeviation)
        assertFalse(normal95.shouldPriorityFlushNow)

        // Spike delta vs authoritative baseline (98 - 70 == 28) triggers immediate priority flush
        val spike98 = WearAnomalyObservationGuard.evaluatePriorityFlush(
            mode = "normal",
            bpm = 98,
            nowUtcMs = base,
            lastPriorityFlushUtcMs = 0L,
            thresholds = thresholds,
        )
        assertTrue(spike98.isValidMeasurement)
        assertTrue(spike98.isAuthoritativeDeviation)
        assertTrue(spike98.shouldPriorityFlushNow)

        // 15s throttle ONLY throttles redundant immediate flush calls — NEVER invalidates/drops a critical peak!
        val peak165WithinCooldown = WearAnomalyObservationGuard.evaluatePriorityFlush(
            mode = "normal",
            bpm = 165,
            nowUtcMs = base + 5_000L,
            lastPriorityFlushUtcMs = base,
            thresholds = thresholds,
        )
        assertTrue(peak165WithinCooldown.isValidMeasurement)
        assertTrue(peak165WithinCooldown.isHardCritical)
        assertFalse(peak165WithinCooldown.shouldPriorityFlushNow)

        // After throttle elapses, priority flush fires again
        val peak165AfterCooldown = WearAnomalyObservationGuard.evaluatePriorityFlush(
            mode = "normal",
            bpm = 165,
            nowUtcMs = base + 15_000L,
            lastPriorityFlushUtcMs = base,
            thresholds = thresholds,
        )
        assertTrue(peak165AfterCooldown.isValidMeasurement)
        assertTrue(peak165AfterCooldown.isHardCritical)
        assertTrue(peak165AfterCooldown.shouldPriorityFlushNow)
    }

    @Test
    fun hr02_priorityFlushModesUnavailableBaselineAndScheduledBatchClassification() {
        val thresholds = WearObservationThresholds(
            minBpm = 48,
            maxBpm = 118,
            spikeDeltaBpm = 28,
            criticalLowBpm = 40,
            criticalHighBpm = 140,
            source = "pro",
            referenceBaselineBpm = 70,
            referenceBaselineSource = "authoritative_clinical_baseline",
            authoritativeParametersAvailable = true,
        )
        val base = 1_764_860_000_000L

        // Workout mode: mild elevation 125 stays on 60s workout cadence (still valid & queued)
        val workout125 = WearAnomalyObservationGuard.evaluatePriorityFlush(
            mode = "workout",
            bpm = 125,
            nowUtcMs = base + 15_000L,
            lastPriorityFlushUtcMs = 0L,
            thresholds = thresholds,
        )
        assertTrue(workout125.isValidMeasurement)
        assertFalse(workout125.shouldPriorityFlushNow)

        // Workout mode STILL priority-flushes hard critical safety breach (>= 140)
        val workout145 = WearAnomalyObservationGuard.evaluatePriorityFlush(
            mode = "workout",
            bpm = 145,
            nowUtcMs = base + 15_000L,
            lastPriorityFlushUtcMs = 0L,
            thresholds = thresholds,
        )
        assertTrue(workout145.isValidMeasurement)
        assertTrue(workout145.isHardCritical)
        assertTrue(workout145.shouldPriorityFlushNow)

        // Recovery mode: 122 stays on recovery cadence, 144 priority-flushes
        assertFalse(
            WearAnomalyObservationGuard.evaluatePriorityFlush(
                mode = "recovery",
                bpm = 122,
                nowUtcMs = base + 30_000L,
                lastPriorityFlushUtcMs = 0L,
                thresholds = thresholds,
            ).shouldPriorityFlushNow,
        )
        assertTrue(
            WearAnomalyObservationGuard.evaluatePriorityFlush(
                mode = "recovery",
                bpm = 144,
                nowUtcMs = base + 30_000L,
                lastPriorityFlushUtcMs = 0L,
                thresholds = thresholds,
            ).shouldPriorityFlushNow,
        )

        // Unavailable authoritative baseline: no hidden fallback spike math, hard critical guardrails STILL fire
        val unavailableThresholds = WearObservationThresholds(
            minBpm = 45,
            maxBpm = 115,
            spikeDeltaBpm = 25,
            criticalLowBpm = 40,
            criticalHighBpm = 140,
            source = "fallback",
            referenceBaselineBpm = null,
            referenceBaselineSource = "unavailable",
            authoritativeParametersAvailable = false,
        )
        assertFalse(WearAnomalyObservationGuard.isAuthoritativeDeviation(98, unavailableThresholds))
        assertTrue(WearAnomalyObservationGuard.isHardCritical(142, unavailableThresholds))
        assertTrue(WearAnomalyObservationGuard.isHardCritical(39, unavailableThresholds))

        // Routine 5-minute scheduled_batch: earliest point is 299s old, tail is 1s old -> stays "scheduled_batch"
        val fiveMinBatch = listOf(
            WearTelemetryRecord(
                recordId = "rec_0",
                metricType = "heart_rate",
                measuredAtUtcMs = base - 299_000L,
                pulseBpm = 72,
                unit = "bpm",
                sensorStatusCode = 1,
                sensorQuality = "valid",
            ),
            WearTelemetryRecord(
                recordId = "rec_299",
                metricType = "heart_rate",
                measuredAtUtcMs = base - 1_000L,
                pulseBpm = 75,
                unit = "bpm",
                sensorStatusCode = 1,
                sensorQuality = "valid",
            ),
        )
        assertEquals(
            "scheduled_batch",
            WearTelemetryRecord.classifyBatchDeliveryMode(fiveMinBatch, sentAtUtcMs = base, requestedMode = "scheduled_batch"),
        )
        // Old offline reconnect queue (>600s tail age) -> "delayed_batch" (sync_backfill)
        assertEquals(
            "delayed_batch",
            WearTelemetryRecord.classifyBatchDeliveryMode(fiveMinBatch, sentAtUtcMs = base + 700_000L, requestedMode = "scheduled_batch"),
        )
    }

    @Test
    fun s4cCommandsAndWorkoutConfirmationReply_roundTripCleanly() {
        val extra = org.json.JSONObject().apply {
            put("request_id", "wc_ep_mode2_1")
            put("episode_id", "ep_mode2_1")
            put("trigger_pulse", 148)
            put("baseline_pulse", 70)
            put("measured_at_utc_ms", 1_700_000_000_000L)
            put("expires_at_utc_ms", 1_700_000_600_000L)
            put("emergency_chat_id", "chat_cyc_1_emg_ep_mode2_1")
        }
        val cmd = WearCommand(
            commandId = "cmd_wc_1",
            commandSeq = 9L,
            commandType = WearCommandType.SHOW_WORKOUT_CONFIRMATION,
            patientHash = "p_hash_1",
            issuedAtUtcMs = 1_700_000_000_000L,
            expiresAtUtcMs = 1_700_000_600_000L,
            cadenceSeconds = 30,
            extraPayload = extra,
        )
        val parsed = WearCommand.fromJson(cmd.toJson().toString())
        assertNotNull(parsed)
        assertEquals(WearCommandType.SHOW_WORKOUT_CONFIRMATION, parsed!!.commandType)
        val req = WearWorkoutConfirmationRequest.fromExtra(parsed.extraPayload)
        assertNotNull(req)
        assertEquals("wc_ep_mode2_1", req!!.requestId)
        assertEquals(148, req.triggerPulse)
        assertEquals("chat_cyc_1_emg_ep_mode2_1", req.emergencyChatId)

        val reply = WearWorkoutConfirmationReply(
            requestId = req.requestId,
            episodeId = req.episodeId,
            isWorkout = false,
            patientHash = "p_hash_1",
            answeredAtUtcMs = 1_700_000_010_000L,
            expiresAtUtcMs = req.expiresAtUtcMs,
        )
        val replyJson = reply.toJson()
        assertEquals("wc_ep_mode2_1", replyJson.getString("request_id"))
        assertFalse(replyJson.getBoolean("is_workout"))
        assertEquals("wear_notification", replyJson.getString("surface"))
        assertEquals(req.expiresAtUtcMs, replyJson.getLong("expires_at_utc_ms"))
    }

    @Test
    fun wearCompanionUiStateResolver_enforcesHonestMonitoringActiveAndAllStates() {
        val now = 1_764_860_000_000L
        val allGranted = PermissionStatus(
            heartRatePermission = "READ_HEART_RATE",
            heartRateGranted = true,
            spo2Permission = "READ_OXYGEN_SATURATION",
            spo2Granted = true,
            backgroundSensorPermission = "READ_HEALTH_DATA_IN_BACKGROUND",
            backgroundSensorGranted = true,
        )
        val missingBg = allGranted.copy(backgroundSensorGranted = false)

        val activeSensor = SensorDiagnosticsSnapshot(
            connectionState = SdkConnectionState.CONNECTED,
            permissions = allGranted,
            isHeartRateTracking = true,
            isSpO2Measuring = false,
        )
        val activeTransport = WearTransportRuntimeStatus(
            foregroundServiceRunning = true,
            phoneReachable = true,
        )

        // 1. MonitoringActive ONLY when permissions + phoneReachable + FGS + SDK CONNECTED + active tracker
        assertEquals(
            WearCompanionUiState.MonitoringActive,
            WearCompanionUiStateResolver.resolve(activeSensor, activeTransport, null, now),
        )

        // 2. Missing permissions -> PermissionRequired (even if phoneReachable & FGS)
        assertEquals(
            WearCompanionUiState.PermissionRequired,
            WearCompanionUiStateResolver.resolve(
                activeSensor.copy(permissions = missingBg),
                activeTransport,
                null,
                now,
            ),
        )

        // 3. Phone unreachable via Wear Data Layer -> Disconnected (even if sensors active)
        assertEquals(
            WearCompanionUiState.Disconnected,
            WearCompanionUiStateResolver.resolve(
                activeSensor,
                activeTransport.copy(phoneReachable = false),
                null,
                now,
            ),
        )

        // 4. Permissions granted + phone reachable, but monitoring NOT running -> SensorsPaused (NEVER MonitoringActive!)
        assertEquals(
            WearCompanionUiState.SensorsPaused(hasSdkResolution = false),
            WearCompanionUiStateResolver.resolve(
                activeSensor.copy(isHeartRateTracking = false),
                activeTransport,
                null,
                now,
            ),
        )
        assertEquals(
            WearCompanionUiState.SensorsPaused(hasSdkResolution = false),
            WearCompanionUiStateResolver.resolve(
                activeSensor,
                activeTransport.copy(foregroundServiceRunning = false),
                null,
                now,
            ),
        )
        assertEquals(
            WearCompanionUiState.SensorsPaused(hasSdkResolution = true),
            WearCompanionUiStateResolver.resolve(
                activeSensor.copy(
                    connectionState = SdkConnectionState.CONNECTION_FAILED,
                    isHeartRateTracking = false,
                    lastError = SdkErrorInfo("SDK_ERR", "Update required", hasResolution = true),
                ),
                activeTransport,
                null,
                now,
            ),
        )

        // 5. Circular WorkoutAlert shown when opened from notification AND still active/unexpired;
        //    automatically returns to MonitoringActive once Backend clears activeWorkoutConfirmation.
        val req = WearWorkoutConfirmationRequest(
            requestId = "wc_ep_99",
            episodeId = "ep_99",
            triggerPulse = 144,
            baselinePulse = 68,
            measuredAtUtcMs = now - 2_000L,
            expiresAtUtcMs = now + 60_000L,
            emergencyChatId = "chat_99",
        )
        val alertState = WearCompanionUiStateResolver.resolve(
            activeSensor,
            activeTransport.copy(activeWorkoutConfirmation = req),
            req,
            now,
        )
        assertTrue(alertState is WearCompanionUiState.WorkoutAlert)
        assertEquals(144, (alertState as WearCompanionUiState.WorkoutAlert).request.triggerPulse)

        // After Backend confirms & clears activeWorkoutConfirmation -> closes back to MonitoringActive
        assertEquals(
            WearCompanionUiState.MonitoringActive,
            WearCompanionUiStateResolver.resolve(
                activeSensor,
                activeTransport.copy(activeWorkoutConfirmation = null),
                req,
                now,
            ),
        )
    }
}
