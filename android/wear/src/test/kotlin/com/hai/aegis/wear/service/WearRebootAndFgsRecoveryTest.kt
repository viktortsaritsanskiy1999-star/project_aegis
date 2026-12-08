package com.hai.aegis.wear.service

import com.hai.aegis.wear.sensor.PermissionStatus
import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SensorDiagnosticsSnapshot
import com.hai.aegis.wear.ui.WearCompanionUiState
import com.hai.aegis.wear.ui.WearCompanionUiStateResolver
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * TECH-01A Acceptance Tests for TASK B (Wear OS Gaps #1, #5, #6):
 * - Gap #1: Watch reboot recovery strictly restores authoritative active monitoring (`hrDesiredActive=true`)
 *           while keeping Standby (`hrDesiredActive=false` or unbound) strictly inactive (HR-03A preserved).
 * - Gap #5: `fgs_start_blocked` surfaces explicit `pendingFgsRecovery = true` without deadlock.
 * - Gap #6: Foreground Activity reopen (`onResume`) recovers authorized FGS monitoring and NEVER
 *           bypasses HR-03A Standby or missing permissions.
 */
class WearRebootAndFgsRecoveryTest {

    private fun grantedPermissions() = PermissionStatus(
        heartRatePermission = "android.permission.health.READ_HEART_RATE",
        heartRateGranted = true,
        spo2Permission = "android.permission.health.READ_OXYGEN_SATURATION",
        spo2Granted = true,
        backgroundSensorPermission = "android.permission.health.READ_HEALTH_DATA_IN_BACKGROUND",
        backgroundSensorGranted = true,
    )

    private fun missingPermissions() = PermissionStatus(
        heartRatePermission = "android.permission.health.READ_HEART_RATE",
        heartRateGranted = true,
        spo2Permission = "android.permission.health.READ_OXYGEN_SATURATION",
        spo2Granted = true,
        backgroundSensorPermission = "android.permission.health.READ_HEALTH_DATA_IN_BACKGROUND",
        backgroundSensorGranted = false,
    )

    @Test
    fun gap1_bootRecovery_restoresOnlyWhenBoundAuthorizedAndPermitted() {
        assertEquals(
            WearBootRecoveryAction.RESTORE_ACTIVE_MONITORING,
            WearBootRecoveryPolicy.evaluateBootRecovery(
                hrDesiredActive = true,
                boundPatientHash = "patient_hash_abc",
                allBackgroundPermissionsGranted = true,
            ),
        )
        assertEquals(
            WearBootRecoveryAction.STAY_STANDBY_UNAUTHORIZED,
            WearBootRecoveryPolicy.evaluateBootRecovery(
                hrDesiredActive = false,
                boundPatientHash = "patient_hash_abc",
                allBackgroundPermissionsGranted = true,
            ),
        )
        assertEquals(
            WearBootRecoveryAction.STAY_STANDBY_UNBOUND,
            WearBootRecoveryPolicy.evaluateBootRecovery(
                hrDesiredActive = true,
                boundPatientHash = null,
                allBackgroundPermissionsGranted = true,
            ),
        )
        assertEquals(
            WearBootRecoveryAction.DEFER_PENDING_PERMISSIONS,
            WearBootRecoveryPolicy.evaluateBootRecovery(
                hrDesiredActive = true,
                boundPatientHash = "patient_hash_abc",
                allBackgroundPermissionsGranted = false,
            ),
        )
    }

    @Test
    fun gap5_fgsStartBlocked_exposesRecoverableUiStateWhileStandbyRemainsPassive() {
        val sensor = SensorDiagnosticsSnapshot(
            permissions = grantedPermissions(),
            connectionState = SdkConnectionState.CONNECTED,
            isHeartRateTracking = false,
            isSpO2Measuring = false,
        )

        // 1. Blocked FGS start with authoritative hrDesiredActive=true -> pendingFgsRecovery=true (NOT dead-end Standby)
        val blockedState = WearCompanionUiStateResolver.resolve(
            sensor = sensor,
            transport = WearTransportRuntimeStatus(
                boundPatientHash = "patient_hash_abc",
                phoneReachable = true,
                foregroundServiceRunning = false,
                hrDesiredActive = true,
                fgsRecoveryNeeded = true,
            ),
            openedWorkoutAlertRequest = null,
            nowUtcMs = 1_700_000_000_000L,
        )
        assertTrue(blockedState is WearCompanionUiState.SensorsPaused)
        val pausedBlocked = blockedState as WearCompanionUiState.SensorsPaused
        assertTrue("Authorized blocked FGS must surface recovery action", pausedBlocked.pendingFgsRecovery)
        assertFalse(pausedBlocked.hasSdkResolution)

        // 2. True HR-03A Standby (hrDesiredActive=false, fgsRecoveryNeeded=false) -> pendingFgsRecovery=false
        val standbyState = WearCompanionUiStateResolver.resolve(
            sensor = sensor,
            transport = WearTransportRuntimeStatus(
                boundPatientHash = "patient_hash_abc",
                phoneReachable = true,
                foregroundServiceRunning = false,
                hrDesiredActive = false,
                fgsRecoveryNeeded = false,
            ),
            openedWorkoutAlertRequest = null,
            nowUtcMs = 1_700_000_000_000L,
        )
        assertTrue(standbyState is WearCompanionUiState.SensorsPaused)
        assertFalse(
            "HR-03A Standby must NEVER show local Resume bypass",
            (standbyState as WearCompanionUiState.SensorsPaused).pendingFgsRecovery,
        )
    }

    @Test
    fun gap6_foregroundActivityResume_recoversBlockedAuthorizedMonitoringWithoutBypassingStandby() {
        // Blocked background FGS -> user opens Wear MainActivity -> MUST resume FGS
        assertEquals(
            WearForegroundResumeAction.RESUME_PENDING_MONITORING,
            WearBootRecoveryPolicy.evaluateForegroundActivityResume(
                hrDesiredActive = true,
                boundPatientHash = "patient_hash_abc",
                foregroundServiceRunning = false,
                isHeartRateTracking = false,
                isSpO2Measuring = false,
                allBackgroundPermissionsGranted = true,
                fgsRecoveryNeeded = true,
            ),
        )

        // Standby (hrDesiredActive=false) -> user opens Wear MainActivity -> strictly NOOP_STANDBY (HR-03A!)
        assertEquals(
            WearForegroundResumeAction.NOOP_STANDBY,
            WearBootRecoveryPolicy.evaluateForegroundActivityResume(
                hrDesiredActive = false,
                boundPatientHash = "patient_hash_abc",
                foregroundServiceRunning = false,
                isHeartRateTracking = false,
                isSpO2Measuring = false,
                allBackgroundPermissionsGranted = true,
                fgsRecoveryNeeded = false,
            ),
        )

        // Unbound watch -> strictly NOOP_UNBOUND
        assertEquals(
            WearForegroundResumeAction.NOOP_UNBOUND,
            WearBootRecoveryPolicy.evaluateForegroundActivityResume(
                hrDesiredActive = true,
                boundPatientHash = "",
                foregroundServiceRunning = false,
                isHeartRateTracking = false,
                isSpO2Measuring = false,
                allBackgroundPermissionsGranted = true,
                fgsRecoveryNeeded = true,
            ),
        )

        // Missing background permissions -> strictly NOOP_MISSING_PERMISSIONS
        assertEquals(
            WearForegroundResumeAction.NOOP_MISSING_PERMISSIONS,
            WearBootRecoveryPolicy.evaluateForegroundActivityResume(
                hrDesiredActive = true,
                boundPatientHash = "patient_hash_abc",
                foregroundServiceRunning = false,
                isHeartRateTracking = false,
                isSpO2Measuring = false,
                allBackgroundPermissionsGranted = false,
                fgsRecoveryNeeded = true,
            ),
        )

        // Already healthy running FGS + HR tracker -> NOOP_ALREADY_RUNNING
        assertEquals(
            WearForegroundResumeAction.NOOP_ALREADY_RUNNING,
            WearBootRecoveryPolicy.evaluateForegroundActivityResume(
                hrDesiredActive = true,
                boundPatientHash = "patient_hash_abc",
                foregroundServiceRunning = true,
                isHeartRateTracking = true,
                isSpO2Measuring = false,
                allBackgroundPermissionsGranted = true,
                fgsRecoveryNeeded = false,
            ),
        )
    }

    @Test
    fun gap6_missingPermissionsStillResolvesPermissionRequiredAheadOfRecovery() {
        val state = WearCompanionUiStateResolver.resolve(
            sensor = SensorDiagnosticsSnapshot(
                permissions = missingPermissions(),
                connectionState = SdkConnectionState.DISCONNECTED,
                isHeartRateTracking = false,
                isSpO2Measuring = false,
            ),
            transport = WearTransportRuntimeStatus(
                boundPatientHash = "patient_hash_abc",
                phoneReachable = true,
                foregroundServiceRunning = false,
                hrDesiredActive = true,
                fgsRecoveryNeeded = true,
            ),
            openedWorkoutAlertRequest = null,
            nowUtcMs = 1_700_000_000_000L,
        )
        assertEquals(WearCompanionUiState.PermissionRequired, state)
    }
}
