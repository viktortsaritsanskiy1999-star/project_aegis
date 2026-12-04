package com.hai.aegis.wear.transport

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
    }
}
