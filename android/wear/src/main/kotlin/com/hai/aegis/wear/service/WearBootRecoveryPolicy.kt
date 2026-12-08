package com.hai.aegis.wear.service

/**
 * Pure Kotlin decision policy for TECH-01A Task B Wear OS recovery:
 * - Gap #1: Watch reboot / package-replaced recovery of authoritative monitoring state.
 * - Gap #5: Clean `fgs_start_blocked` handling without deadlock or non-FGS sensor bypass.
 * - Gap #6: Foreground Activity recovery ONLY when Backend previously authorized monitoring
 *   (`hrDesiredActive == true` + valid `boundPatientHash`), strictly preserving HR-03A Standby.
 */
enum class WearBootRecoveryAction {
    RESTORE_ACTIVE_MONITORING,
    STAY_STANDBY_UNAUTHORIZED,
    STAY_STANDBY_UNBOUND,
    DEFER_PENDING_PERMISSIONS,
}

enum class WearForegroundResumeAction {
    RESUME_PENDING_MONITORING,
    NOOP_STANDBY,
    NOOP_UNBOUND,
    NOOP_MISSING_PERMISSIONS,
    NOOP_ALREADY_RUNNING,
}

object WearBootRecoveryPolicy {

    fun evaluateBootRecovery(
        hrDesiredActive: Boolean,
        boundPatientHash: String?,
        allBackgroundPermissionsGranted: Boolean,
    ): WearBootRecoveryAction {
        if (boundPatientHash.isNullOrBlank()) {
            return WearBootRecoveryAction.STAY_STANDBY_UNBOUND
        }
        if (!hrDesiredActive) {
            return WearBootRecoveryAction.STAY_STANDBY_UNAUTHORIZED
        }
        if (!allBackgroundPermissionsGranted) {
            return WearBootRecoveryAction.DEFER_PENDING_PERMISSIONS
        }
        return WearBootRecoveryAction.RESTORE_ACTIVE_MONITORING
    }

    fun evaluateForegroundActivityResume(
        hrDesiredActive: Boolean,
        boundPatientHash: String?,
        foregroundServiceRunning: Boolean,
        isHeartRateTracking: Boolean,
        isSpO2Measuring: Boolean,
        allBackgroundPermissionsGranted: Boolean,
        fgsRecoveryNeeded: Boolean,
    ): WearForegroundResumeAction {
        if (boundPatientHash.isNullOrBlank()) {
            return WearForegroundResumeAction.NOOP_UNBOUND
        }
        if (!hrDesiredActive) {
            return WearForegroundResumeAction.NOOP_STANDBY
        }
        if (!allBackgroundPermissionsGranted) {
            return WearForegroundResumeAction.NOOP_MISSING_PERMISSIONS
        }
        if (foregroundServiceRunning &&
            (isHeartRateTracking || isSpO2Measuring) &&
            !fgsRecoveryNeeded
        ) {
            return WearForegroundResumeAction.NOOP_ALREADY_RUNNING
        }
        return WearForegroundResumeAction.RESUME_PENDING_MONITORING
    }
}
