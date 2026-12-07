package com.hai.aegis.wear.transport

import com.hai.aegis.wear.sensor.PermissionStatus
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SensorDiagnosticsSnapshot
import com.hai.aegis.wear.service.WearTransportRuntimeStatus
import com.hai.aegis.wear.ui.WearCompanionUiState
import com.hai.aegis.wear.ui.WearCompanionUiStateResolver
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * HR-03A Layer 2 Targeted Wear OS Unit Tests:
 * - Delayed RESET_PATIENT_BINDING stays valid past 300s TTL for the original binding (G-07)
 * - Delayed RESET_PATIENT_BINDING CANNOT wipe a different patient OR a newer authorized re-pair of the same patient (§5)
 * - WearTelemetryRecord & PendingTelemetryBatch serialize & preserve `medical_cycle_id` without re-tagging (G-04)
 * - Standby UI resolution never reports MonitoringActive before authoritative FGS + HR tracker start (G-02 / G-03)
 */
class WearHr03aLifecycleGateTest {

    @Test
    fun delayedReset_pastTtl_isAcceptedForOriginalBinding() {
        val cmd = WearCommand(
            commandId = "cmd_reset_1",
            commandSeq = 5L,
            commandType = WearCommandType.RESET_PATIENT_BINDING,
            patientHash = "",
            issuedAtUtcMs = 200_000L,
            expiresAtUtcMs = 500_000L, // expired 300s later
            extraPayload = JSONObject().put("target_patient_hash", "hash_patient_a"),
        )
        // Watch reconnects 2 hours later (now = 7,500,000 ms >> expiresAtUtcMs)
        val status = WearCommandGuard.evaluate(
            command = cmd,
            nowUtcMs = 7_500_000L,
            boundPatientHash = "hash_patient_a",
            lastAppliedSeq = 10L,
            processedCommandIds = emptySet(),
            boundAtUtcMs = 100_000L,
        )
        assertEquals(CommandValidationStatus.ACCEPT, status)
    }

    @Test
    fun delayedReset_cannotWipeDifferentOrNewerAuthorizedPatientBinding() {
        val oldResetForA = WearCommand(
            commandId = "cmd_reset_old_a",
            commandSeq = 5L,
            commandType = WearCommandType.RESET_PATIENT_BINDING,
            patientHash = "",
            issuedAtUtcMs = 200_000L,
            expiresAtUtcMs = 500_000L,
            extraPayload = JSONObject().put("target_patient_hash", "hash_patient_a"),
        )

        // Case 1: Watch re-paired to Patient B later -> MUST REJECT_PATIENT_MISMATCH
        val statusDifferentPatient = WearCommandGuard.evaluate(
            command = oldResetForA,
            nowUtcMs = 600_000L,
            boundPatientHash = "hash_patient_b",
            lastAppliedSeq = 1L,
            processedCommandIds = emptySet(),
            boundAtUtcMs = 300_000L,
        )
        assertEquals(CommandValidationStatus.REJECT_PATIENT_MISMATCH, statusDifferentPatient)

        // Case 2: Watch re-paired to SAME Patient A later (boundAtUtcMs=300_000 > reset issuedAt=200_000) -> MUST REJECT_SUPERSEDED_BINDING
        val statusSamePatientRepaired = WearCommandGuard.evaluate(
            command = oldResetForA,
            nowUtcMs = 600_000L,
            boundPatientHash = "hash_patient_a",
            lastAppliedSeq = 1L,
            processedCommandIds = emptySet(),
            boundAtUtcMs = 300_000L,
        )
        assertEquals(CommandValidationStatus.REJECT_SUPERSEDED_BINDING, statusSamePatientRepaired)
    }

    @Test
    fun telemetryRecordAndBatch_preserveMedicalCycleIdAndNullLegacy() {
        val cycle1Rec = WearTelemetryRecord(
            recordId = "wsdk:hr:h1:1700000001000:74",
            metricType = "heart_rate",
            measuredAtUtcMs = 1_700_000_001_000L,
            pulseBpm = 74,
            unit = "bpm",
            sensorStatusCode = 1,
            sensorQuality = "valid",
            medicalCycleId = "cyc_1",
        )
        val parsed1 = WearTelemetryRecord.fromJson(cycle1Rec.toJson(1_700_000_010_000L))
        assertEquals("cyc_1", parsed1?.medicalCycleId)

        val legacyRec = WearTelemetryRecord(
            recordId = "wsdk:hr:h1:1700000002000:75",
            metricType = "heart_rate",
            measuredAtUtcMs = 1_700_000_002_000L,
            pulseBpm = 75,
            unit = "bpm",
            sensorStatusCode = 1,
            sensorQuality = "valid",
            medicalCycleId = null,
        )
        val parsedLegacy = WearTelemetryRecord.fromJson(legacyRec.toJson(1_700_000_010_000L))
        assertNull(parsedLegacy?.medicalCycleId)

        val batch = PendingTelemetryBatch(
            batchId = "wb_cycle1",
            patientHash = "h1",
            createdAtUtcMs = 1_700_000_010_000L,
            records = listOf(cycle1Rec),
            medicalCycleId = "cyc_1",
        )
        val wire = JSONObject(batch.toWirePayloadJson("SM-L500", "1.4.1", 1_700_000_010_000L))
        assertEquals("cyc_1", wire.optString("medical_cycle_id"))
        assertEquals("cyc_1", wire.getJSONArray("records").getJSONObject(0).optString("medical_cycle_id"))
    }

    @Test
    fun standbyUi_doesNotReportMonitoringActiveBeforeServerAuthorization() {
        val sensor = SensorDiagnosticsSnapshot(
            permissions = PermissionStatus(
                heartRatePermission = "android.permission.health.READ_HEART_RATE",
                heartRateGranted = true,
                spo2Permission = "android.permission.health.READ_OXYGEN_SATURATION",
                spo2Granted = true,
                backgroundSensorPermission = "android.permission.health.READ_HEALTH_DATA_IN_BACKGROUND",
                backgroundSensorGranted = true,
            ),
            connectionState = SdkConnectionState.CONNECTED,
            isHeartRateTracking = false,
            isSpO2Measuring = false,
        )
        val transport = WearTransportRuntimeStatus(
            phoneReachable = true,
            foregroundServiceRunning = false,
        )
        val state = WearCompanionUiStateResolver.resolve(
            sensor = sensor,
            transport = transport,
            openedWorkoutAlertRequest = null,
            nowUtcMs = 1_700_000_000_000L,
        )
        assertTrue(state is WearCompanionUiState.SensorsPaused)
        assertEquals(false, (state as WearCompanionUiState.SensorsPaused).hasSdkResolution)
    }
}
