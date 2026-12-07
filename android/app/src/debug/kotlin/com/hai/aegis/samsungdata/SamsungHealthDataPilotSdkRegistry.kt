package com.hai.aegis.samsungdata

import com.samsung.android.sdk.health.data.error.AuthorizationException
import com.samsung.android.sdk.health.data.error.ErrorCode
import com.samsung.android.sdk.health.data.error.HealthDataException
import com.samsung.android.sdk.health.data.error.InvalidRequestException
import com.samsung.android.sdk.health.data.error.ResolvablePlatformException
import com.samsung.android.sdk.health.data.permission.AccessType
import com.samsung.android.sdk.health.data.permission.Permission
import com.samsung.android.sdk.health.data.request.DataType
import com.samsung.android.sdk.health.data.request.DataTypes

/**
 * HR-04 Phase 2 — Strictly Debug-Only Registry binding allowlisted Virtual Metric Shelves to
 * Samsung Health Data SDK 1.1.0 `DataTypes.*` with hard READ-ONLY enforcement.
 */
object SamsungHealthDataPilotSdkRegistry {

    val ALLOWED_DATA_TYPES: Map<String, DataType> = linkedMapOf(
        "SLEEP" to DataTypes.SLEEP,
        "ENERGY_SCORE" to DataTypes.ENERGY_SCORE,
        "STEPS" to DataTypes.STEPS,
        "ACTIVITY_SUMMARY" to DataTypes.ACTIVITY_SUMMARY,
        "FLOORS_CLIMBED" to DataTypes.FLOORS_CLIMBED,
        "EXERCISE" to DataTypes.EXERCISE,
        "BODY_COMPOSITION" to DataTypes.BODY_COMPOSITION,
        "NUTRITION" to DataTypes.NUTRITION,
        "WATER_INTAKE" to DataTypes.WATER_INTAKE,
        "SKIN_TEMPERATURE" to DataTypes.SKIN_TEMPERATURE,
        "BODY_TEMPERATURE" to DataTypes.BODY_TEMPERATURE,
        "BLOOD_OXYGEN" to DataTypes.BLOOD_OXYGEN,
        "BLOOD_GLUCOSE" to DataTypes.BLOOD_GLUCOSE,
    )

    /**
     * Read-only Permission set for all 13 approved DataTypes.
     * Explicitly enforces zero AccessType.WRITE permissions and zero denied DataTypes.
     */
    fun buildReadOnlyPermissions(): Set<Permission> {
        val perms = ALLOWED_DATA_TYPES.entries.map { (key, dt) ->
            check(key in SamsungHealthDataPilotConfig.ALLOWED_DATA_TYPE_KEYS) {
                "Unexpected non-allowlisted DataType key: $key"
            }
            check(key !in SamsungHealthDataPilotConfig.DENIED_DATA_TYPE_KEYS) {
                "Denied DataType key must never be requested: $key"
            }
            Permission.of(dt, AccessType.READ)
        }.toSet()
        check(perms.all { it.accessType == AccessType.READ }) {
            "HR-04 invariant violation: non-READ permission detected"
        }
        return perms
    }

    fun permissionForKey(key: String): Permission? =
        ALLOWED_DATA_TYPES[key]?.let { Permission.of(it, AccessType.READ) }

    data class ClassifiedSdkError(
        val status: SamsungHealthDataPilotConfig.MetricDiagnosticStatus,
        val errorClass: String,
        val errorCode: Int?,
        val errorCodeName: String,
        val message: String,
        val hasResolution: Boolean = false,
    )

    fun classifyException(t: Throwable): ClassifiedSdkError {
        val code: Int? = (t as? HealthDataException)?.errorCode
        val codeName = errorCodeName(code)
        val hasRes = (t as? ResolvablePlatformException)?.hasResolution == true
        val status = when {
            code == ErrorCode.ERR_NO_USER_PERMISSION ->
                SamsungHealthDataPilotConfig.MetricDiagnosticStatus.PERMISSION_DENIED
            code == ErrorCode.ERR_UNSUPPORTED_OPERATION ||
                code == ErrorCode.ERR_PLATFORM_NOT_INSTALLED ||
                code == ErrorCode.ERR_OLD_VERSION_PLATFORM ||
                code == ErrorCode.ERR_PLATFORM_DISABLED ->
                SamsungHealthDataPilotConfig.MetricDiagnosticStatus.UNSUPPORTED
            t is AuthorizationException ->
                SamsungHealthDataPilotConfig.MetricDiagnosticStatus.ERROR
            t is InvalidRequestException && code == ErrorCode.ERR_UNSUPPORTED_OPERATION ->
                SamsungHealthDataPilotConfig.MetricDiagnosticStatus.UNSUPPORTED
            else -> SamsungHealthDataPilotConfig.MetricDiagnosticStatus.ERROR
        }
        return ClassifiedSdkError(
            status = status,
            errorClass = t::class.java.simpleName,
            errorCode = code,
            errorCodeName = codeName,
            message = (t.message ?: t.toString()).take(240),
            hasResolution = hasRes,
        )
    }

    fun errorCodeName(code: Int?): String = when (code) {
        null -> "NONE"
        ErrorCode.ERR_INVALID_UID -> "ERR_INVALID_UID"
        ErrorCode.ERR_INVALID_INPUT -> "ERR_INVALID_INPUT"
        ErrorCode.ERR_INVALID_CALLER -> "ERR_INVALID_CALLER"
        ErrorCode.ERR_NO_USER_PERMISSION -> "ERR_NO_USER_PERMISSION"
        ErrorCode.ERR_UNSUPPORTED_OPERATION -> "ERR_UNSUPPORTED_OPERATION"
        ErrorCode.ERR_NO_OWNERSHIP_TO_WRITE -> "ERR_NO_OWNERSHIP_TO_WRITE"
        ErrorCode.ERR_ACCESS_CONTROL -> "ERR_ACCESS_CONTROL"
        ErrorCode.ERR_INVALID_PLATFORM_SIGNATURE -> "ERR_INVALID_PLATFORM_SIGNATURE"
        ErrorCode.ERR_CHILD_ACCOUNT_ACCESS -> "ERR_CHILD_ACCOUNT_ACCESS"
        ErrorCode.ERR_PLATFORM_NOT_INSTALLED -> "ERR_PLATFORM_NOT_INSTALLED"
        ErrorCode.ERR_OLD_VERSION_PLATFORM -> "ERR_OLD_VERSION_PLATFORM"
        ErrorCode.ERR_PLATFORM_DISABLED -> "ERR_PLATFORM_DISABLED"
        ErrorCode.ERR_PLATFORM_NOT_INITIALIZED -> "ERR_PLATFORM_NOT_INITIALIZED"
        ErrorCode.ERR_DB_ERROR -> "ERR_DB_ERROR"
        ErrorCode.ERR_INVALID_ENCRYPTION_KEY -> "ERR_INVALID_ENCRYPTION_KEY"
        ErrorCode.ERR_OUT_OF_SPACE -> "ERR_OUT_OF_SPACE"
        ErrorCode.ERR_INTERNAL_ERROR -> "ERR_INTERNAL_ERROR"
        ErrorCode.ERR_CONNECTION_FAIL -> "ERR_CONNECTION_FAIL"
        ErrorCode.ERR_INTERRUPTED -> "ERR_INTERRUPTED"
        ErrorCode.ERR_CONNECTION_TIMEOUT -> "ERR_CONNECTION_TIMEOUT"
        ErrorCode.ERR_PLATFORM_DISCONNECTED -> "ERR_PLATFORM_DISCONNECTED"
        else -> "UNKNOWN_$code"
    }
}
