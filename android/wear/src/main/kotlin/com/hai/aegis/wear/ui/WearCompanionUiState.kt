package com.hai.aegis.wear.ui

import com.hai.aegis.wear.sensor.SdkConnectionState
import com.hai.aegis.wear.sensor.SensorDiagnosticsSnapshot
import com.hai.aegis.wear.service.WearTransportRuntimeStatus
import com.hai.aegis.wear.transport.WearWorkoutConfirmationRequest

/**
 * Minimalist Wear OS Companion APK visual states (Design Spec 1/2 & 2/2).
 *
 * Strictly reflects real sensor, permission, Data Layer phone reachability, and active
 * backend workout confirmation state — never fabricates MonitoringActive from Bluetooth
 * or permissions alone.
 */
sealed class WearCompanionUiState {
    data class WorkoutAlert(
        val request: WearWorkoutConfirmationRequest,
        val isSubmitting: Boolean,
    ) : WearCompanionUiState()

    data object MonitoringActive : WearCompanionUiState()

    data object Disconnected : WearCompanionUiState()

    data object PermissionRequired : WearCompanionUiState()

    data class SensorsPaused(
        val hasSdkResolution: Boolean,
        val pendingFgsRecovery: Boolean = false,
    ) : WearCompanionUiState()
}

object WearCompanionUiStateResolver {
    fun resolve(
        sensor: SensorDiagnosticsSnapshot,
        transport: WearTransportRuntimeStatus,
        openedWorkoutAlertRequest: WearWorkoutConfirmationRequest?,
        nowUtcMs: Long,
    ): WearCompanionUiState {
        // 1. Circular Workout Confirmation Alert Screen ("Exercising?") always retains top priority
        //    whether opened via notification tap OR received while Watch UI is already visible.
        val activeConfirm = transport.activeWorkoutConfirmation
        if (activeConfirm != null) {
            val matchesTapOrLive = openedWorkoutAlertRequest == null ||
                activeConfirm.requestId == openedWorkoutAlertRequest.requestId
            val effectiveExpiry = activeConfirm.expiresAtUtcMs.takeIf { it > 0L }
                ?: (openedWorkoutAlertRequest?.expiresAtUtcMs ?: 0L)
            val notExpired = effectiveExpiry <= 0L || nowUtcMs <= effectiveExpiry
            if (matchesTapOrLive && notExpired) {
                return WearCompanionUiState.WorkoutAlert(
                    request = activeConfirm,
                    isSubmitting = transport.workoutReplyInFlightRequestId == activeConfirm.requestId,
                )
            }
        }

        // 2. Missing required health/background sensor permissions.
        if (!sensor.permissions.allBackgroundGranted) {
            return WearCompanionUiState.PermissionRequired
        }

        // 3. Phone unreachable via real Wear Data Layer (not just Bluetooth state).
        //    Avoid false brief Disconnected flash on cold open before initial reachability probe returns.
        if (transport.phoneReachabilityKnown && !transport.phoneReachable) {
            return WearCompanionUiState.Disconnected
        }

        // 4. Monitoring Active ONLY when monitoring is actually running:
        //    permissions granted + phone reachable (or initial probe in progress) + health FGS running
        //    + SDK connected + active tracker.
        val monitoringActuallyRunning = transport.foregroundServiceRunning &&
            sensor.connectionState == SdkConnectionState.CONNECTED &&
            (sensor.isHeartRateTracking || sensor.isSpO2Measuring)

        if (monitoringActuallyRunning) {
            return WearCompanionUiState.MonitoringActive
        }

        if (!transport.phoneReachable && !transport.phoneReachabilityKnown) {
            // Cold launch before FGS is running and before reachability probe completed:
            // keep standby/paused without falsely tripping Disconnected.
            val pendingFgsRecovery = transport.hrDesiredActive &&
                !transport.boundPatientHash.isNullOrBlank() &&
                !transport.foregroundServiceRunning
            return WearCompanionUiState.SensorsPaused(
                hasSdkResolution = sensor.lastError?.hasResolution == true,
                pendingFgsRecovery = pendingFgsRecovery,
            )
        }

        // 5. Permissions granted & phone reachable, but sensors/FGS are currently paused or SDK error.
        // TECH-01A Task B (Gap #5/#6): Expose pendingFgsRecovery ONLY when Backend previously
        // authorized monitoring (hrDesiredActive + boundPatientHash) or FGS start was blocked.
        // Standby (hrDesiredActive == false) keeps pendingFgsRecovery == false (HR-03A preserved).
        val pendingFgsRecovery = transport.hrDesiredActive &&
            !transport.boundPatientHash.isNullOrBlank() &&
            !transport.foregroundServiceRunning
        return WearCompanionUiState.SensorsPaused(
            hasSdkResolution = sensor.lastError?.hasResolution == true,
            pendingFgsRecovery = pendingFgsRecovery,
        )
    }
}
