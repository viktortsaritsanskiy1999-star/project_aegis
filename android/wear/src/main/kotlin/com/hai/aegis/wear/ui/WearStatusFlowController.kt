package com.hai.aegis.wear.ui

/**
 * Pure Kotlin Status Flow controller for Wear OS (WEAR-UI-01 TASK C & Last Hour Spec §6).
 *
 * Enforces:
 * - Cold open with confirmed active monitoring: `MonitoringActive` for 1.1s (1.0–1.2s) ->
 *   `WorkoutMonitoring` (if active WorkoutSession exists) else `LastHour`.
 * - Reconnect from `Disconnected` / `PermissionRequired` / `SensorsPaused`: `MonitoringActive`
 *   for 1.5s -> `WorkoutMonitoring` or `LastHour`.
 * - Direct launch from ongoing Workout notification -> immediate `WorkoutMonitoring` (0ms splash).
 * - Immediate `CrossFade 250ms` to `Disconnected` on connection drop (preserving active WorkoutSession).
 * - Highest priority for `WorkoutAlert` (`Exercising?`), returning cleanly to current active screen after close.
 * - Confirmed Workout completion -> `LastHour` (`CrossFade 250ms` + short haptic).
 * - Shared outer cyan Ambient Ring across `MonitoringActive` and `LastHour` (never recreated).
 */
enum class WearScreenDestination {
    MONITORING_ACTIVE,
    LAST_HOUR,
    WORKOUT_MONITORING,
    WORKOUT_FINISH_CONFIRM,
    WORKOUT_ALERT,
    DISCONNECTED,
    PERMISSION_REQUIRED,
    SENSORS_PAUSED,
}

enum class WearTransitionStyle(val durationMs: Long) {
    INSTANT(0L),
    CROSSFADE_250(250L),
    MONITORING_TO_LAST_HOUR_300_SCALE(300L),
    ALERT_200(200L),
    WORKOUT_EXIT_250_HAPTIC(250L),
}

data class WearStatusFlowOutput(
    val destination: WearScreenDestination,
    val transitionStyle: WearTransitionStyle,
    val pendingAutoAdvanceDelayMs: Long? = null,
)

class WearStatusFlowController {
    private var pendingMonitoringHoldUntilMs: Long? = null
    private var hasCompletedMonitoringHold: Boolean = false
    private var wasDisconnectedOrInactive: Boolean = false
    private var isFinishConfirmOpen: Boolean = false
    private var directOpenWorkoutRequested: Boolean = false
    private var lastDestination: WearScreenDestination? = null

    fun onAppOpened(directOpenWorkout: Boolean = false, directOpenAlert: Boolean = false) {
        isFinishConfirmOpen = false
        if (directOpenWorkout) {
            directOpenWorkoutRequested = true
            pendingMonitoringHoldUntilMs = null
            hasCompletedMonitoringHold = true
            wasDisconnectedOrInactive = false
        } else if (directOpenAlert) {
            directOpenWorkoutRequested = false
            pendingMonitoringHoldUntilMs = null
            hasCompletedMonitoringHold = true
            wasDisconnectedOrInactive = false
        } else {
            directOpenWorkoutRequested = false
            pendingMonitoringHoldUntilMs = null
            hasCompletedMonitoringHold = false
        }
    }

    fun openFinishConfirmation() {
        isFinishConfirmOpen = true
    }

    fun cancelFinishConfirmation() {
        isFinishConfirmOpen = false
    }

    fun resolve(
        baseState: WearCompanionUiState,
        hasActiveWorkoutSession: Boolean,
        elapsedRealtimeMs: Long,
    ): WearStatusFlowOutput {
        // 1. Existing "Exercising?" alert always retains top priority.
        if (baseState is WearCompanionUiState.WorkoutAlert) {
            isFinishConfirmOpen = false
            directOpenWorkoutRequested = false
            return emit(
                destination = WearScreenDestination.WORKOUT_ALERT,
                transitionStyle = if (lastDestination == null) {
                    WearTransitionStyle.INSTANT
                } else {
                    WearTransitionStyle.ALERT_200
                },
            )
        }

        // 2. Non-active states (Disconnected / PermissionRequired / SensorsPaused / Standby):
        //    immediate transition, preserving active WorkoutSession state in runtime.
        if (baseState !is WearCompanionUiState.MonitoringActive) {
            isFinishConfirmOpen = false
            pendingMonitoringHoldUntilMs = null
            wasDisconnectedOrInactive = true
            val dest = when (baseState) {
                is WearCompanionUiState.Disconnected -> WearScreenDestination.DISCONNECTED
                is WearCompanionUiState.PermissionRequired -> WearScreenDestination.PERMISSION_REQUIRED
                is WearCompanionUiState.SensorsPaused -> WearScreenDestination.SENSORS_PAUSED
                is WearCompanionUiState.WorkoutAlert -> WearScreenDestination.WORKOUT_ALERT
                is WearCompanionUiState.MonitoringActive -> WearScreenDestination.MONITORING_ACTIVE
            }
            val style = when (lastDestination) {
                null -> WearTransitionStyle.INSTANT
                WearScreenDestination.WORKOUT_ALERT -> WearTransitionStyle.ALERT_200
                else -> WearTransitionStyle.CROSSFADE_250
            }
            return emit(dest, style)
        }

        // 3. Confirmed MonitoringActive + Phone Connected:
        if (directOpenWorkoutRequested && hasActiveWorkoutSession) {
            directOpenWorkoutRequested = false
            wasDisconnectedOrInactive = false
            hasCompletedMonitoringHold = true
            pendingMonitoringHoldUntilMs = null
            val style = if (lastDestination == null) {
                WearTransitionStyle.INSTANT
            } else {
                WearTransitionStyle.CROSSFADE_250
            }
            return emit(WearScreenDestination.WORKOUT_MONITORING, style)
        }

        if (wasDisconnectedOrInactive) {
            // Reconnected after Disconnected / PermissionRequired / SensorsPaused:
            // show Monitoring Active for 1.5s, then advance to WorkoutMonitoring or LastHour.
            wasDisconnectedOrInactive = false
            hasCompletedMonitoringHold = false
            pendingMonitoringHoldUntilMs = elapsedRealtimeMs + RECONNECT_HOLD_MS
            val style = when (lastDestination) {
                null -> WearTransitionStyle.INSTANT
                WearScreenDestination.WORKOUT_ALERT -> WearTransitionStyle.ALERT_200
                else -> WearTransitionStyle.CROSSFADE_250
            }
            return emit(
                destination = WearScreenDestination.MONITORING_ACTIVE,
                transitionStyle = style,
                pendingAutoAdvanceDelayMs = RECONNECT_HOLD_MS,
            )
        }

        if (!hasCompletedMonitoringHold) {
            val holdUntil = pendingMonitoringHoldUntilMs ?: (elapsedRealtimeMs + COLD_OPEN_HOLD_MS).also {
                pendingMonitoringHoldUntilMs = it
            }
            val remaining = holdUntil - elapsedRealtimeMs
            if (remaining > 0L) {
                val style = if (lastDestination == null) {
                    WearTransitionStyle.INSTANT
                } else {
                    WearTransitionStyle.CROSSFADE_250
                }
                return emit(
                    destination = WearScreenDestination.MONITORING_ACTIVE,
                    transitionStyle = style,
                    pendingAutoAdvanceDelayMs = remaining,
                )
            }
            hasCompletedMonitoringHold = true
            pendingMonitoringHoldUntilMs = null
        }

        // 4. Hold completed -> route to WorkoutMonitoring (if active WorkoutSession) or LastHour.
        if (hasActiveWorkoutSession) {
            val dest = if (isFinishConfirmOpen) {
                WearScreenDestination.WORKOUT_FINISH_CONFIRM
            } else {
                WearScreenDestination.WORKOUT_MONITORING
            }
            val style = when {
                lastDestination == null -> WearTransitionStyle.INSTANT
                dest == WearScreenDestination.WORKOUT_FINISH_CONFIRM -> WearTransitionStyle.ALERT_200
                lastDestination == WearScreenDestination.WORKOUT_FINISH_CONFIRM -> WearTransitionStyle.ALERT_200
                lastDestination == WearScreenDestination.WORKOUT_ALERT -> WearTransitionStyle.ALERT_200
                else -> WearTransitionStyle.CROSSFADE_250
            }
            return emit(dest, style)
        }

        isFinishConfirmOpen = false
        val style = when (lastDestination) {
            null -> WearTransitionStyle.INSTANT
            WearScreenDestination.MONITORING_ACTIVE -> WearTransitionStyle.MONITORING_TO_LAST_HOUR_300_SCALE
            WearScreenDestination.WORKOUT_MONITORING,
            WearScreenDestination.WORKOUT_FINISH_CONFIRM -> WearTransitionStyle.WORKOUT_EXIT_250_HAPTIC
            WearScreenDestination.WORKOUT_ALERT -> WearTransitionStyle.ALERT_200
            else -> WearTransitionStyle.CROSSFADE_250
        }
        return emit(WearScreenDestination.LAST_HOUR, style)
    }

    private fun emit(
        destination: WearScreenDestination,
        transitionStyle: WearTransitionStyle,
        pendingAutoAdvanceDelayMs: Long? = null,
    ): WearStatusFlowOutput {
        lastDestination = destination
        return WearStatusFlowOutput(
            destination = destination,
            transitionStyle = transitionStyle,
            pendingAutoAdvanceDelayMs = pendingAutoAdvanceDelayMs,
        )
    }

    companion object {
        const val COLD_OPEN_HOLD_MS: Long = 1_100L // Spec: 1.0–1.2s
        const val RECONNECT_HOLD_MS: Long = 1_500L // Spec: 1.5s
    }
}
