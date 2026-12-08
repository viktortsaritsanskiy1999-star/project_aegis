package com.hai.aegis.auth

import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.nio.charset.StandardCharsets
import java.security.MessageDigest

/**
 * Pure Kotlin single-owner JWT refresh engine shared across Android native background workers
 * and Flutter foreground sessions (via MethodChannel).
 *
 * Security invariants:
 * - Single logical owner of `/api/v1/auth/refresh` rotation via process-wide [refreshMutex].
 * - Persistent pre-dispatch guard (`inFlightRefreshTokenHash`) committed atomically BEFORE HTTP dispatch.
 * - Never replays an already-dispatched or potentially rotated refresh token after timeout or process death.
 * - Never logs access or refresh token values.
 * - Never weakens Backend single-use rotation / reuse detection / `revoke_family()`.
 */
data class NativeAuthSessionState(
    val patientId: String,
    val deviceId: String,
    val apiBaseUrl: String,
    val accessToken: String,
    val refreshToken: String,
    val expiresAtUtcMs: Long,
    val refreshExpiresAtUtcMs: Long,
    val scope: String,
    val stateVersion: Long = 1L,
    val sessionGeneration: Long = 1L,
    val reauthRequired: Boolean = false,
    val reauthReason: String? = null,
    val inFlightRefreshTokenHash: String? = null,
    val inFlightDispatchedAtUtcMs: Long = 0L,
    val rateLimitedUntilUtcMs: Long = 0L,
    val lastRevokedRefreshTokenHash: String? = null,
) {
    fun isAccessTokenExpired(nowUtcMs: Long, skewMs: Long = DEFAULT_ACCESS_SKEW_MS): Boolean {
        if (accessToken.isBlank() || expiresAtUtcMs <= 0L) return true
        return nowUtcMs + skewMs >= expiresAtUtcMs
    }

    fun isRefreshTokenExpired(nowUtcMs: Long): Boolean {
        if (refreshToken.isBlank() || refreshExpiresAtUtcMs <= 0L) return true
        return nowUtcMs >= refreshExpiresAtUtcMs
    }

    fun toJson(): JSONObject = JSONObject().apply {
        put("patient_id", patientId)
        put("device_id", deviceId)
        put("api_base_url", apiBaseUrl)
        put("access_token", accessToken)
        put("refresh_token", refreshToken)
        put("expires_at_utc_ms", expiresAtUtcMs)
        put("refresh_expires_at_utc_ms", refreshExpiresAtUtcMs)
        put("scope", scope)
        put("state_version", stateVersion)
        put("session_generation", sessionGeneration)
        put("reauth_required", reauthRequired)
        if (!reauthReason.isNullOrBlank()) put("reauth_reason", reauthReason)
        if (!inFlightRefreshTokenHash.isNullOrBlank()) {
            put("in_flight_refresh_token_hash", inFlightRefreshTokenHash)
        }
        if (inFlightDispatchedAtUtcMs > 0L) {
            put("in_flight_dispatched_at_utc_ms", inFlightDispatchedAtUtcMs)
        }
        if (rateLimitedUntilUtcMs > 0L) {
            put("rate_limited_until_utc_ms", rateLimitedUntilUtcMs)
        }
        if (!lastRevokedRefreshTokenHash.isNullOrBlank()) {
            put("last_revoked_refresh_token_hash", lastRevokedRefreshTokenHash)
        }
    }

    fun toFlutterMap(): Map<String, Any?> = mapOf(
        "patientId" to patientId,
        "deviceId" to deviceId,
        "apiBaseUrl" to apiBaseUrl,
        "accessToken" to accessToken,
        "refreshToken" to refreshToken,
        "expiresAtUtcMs" to expiresAtUtcMs,
        "refreshExpiresAtUtcMs" to refreshExpiresAtUtcMs,
        "scope" to scope,
        "stateVersion" to stateVersion,
        "sessionGeneration" to sessionGeneration,
        "reauthRequired" to reauthRequired,
        "reauthReason" to reauthReason,
        "inFlightRefreshPending" to !inFlightRefreshTokenHash.isNullOrBlank(),
        "rateLimitedUntilUtcMs" to rateLimitedUntilUtcMs,
    )

    companion object {
        const val DEFAULT_ACCESS_SKEW_MS = 60_000L

        fun fromJson(obj: JSONObject): NativeAuthSessionState? {
            val patientId = obj.optString("patient_id", "").trim()
            val deviceId = obj.optString("device_id", "").trim()
            if (patientId.isEmpty() || deviceId.isEmpty()) return null
            return NativeAuthSessionState(
                patientId = patientId,
                deviceId = deviceId,
                apiBaseUrl = obj.optString("api_base_url", "").trim().trimEnd('/'),
                accessToken = obj.optString("access_token", "").trim(),
                refreshToken = obj.optString("refresh_token", "").trim(),
                expiresAtUtcMs = obj.optLong("expires_at_utc_ms", 0L),
                refreshExpiresAtUtcMs = obj.optLong("refresh_expires_at_utc_ms", 0L),
                scope = obj.optString("scope", "").trim(),
                stateVersion = obj.optLong("state_version", 1L).coerceAtLeast(1L),
                sessionGeneration = obj.optLong("session_generation", 1L).coerceAtLeast(1L),
                reauthRequired = obj.optBoolean("reauth_required", false),
                reauthReason = obj.optString("reauth_reason", "").trim().ifBlank { null },
                inFlightRefreshTokenHash = obj.optString("in_flight_refresh_token_hash", "").trim().ifBlank { null },
                inFlightDispatchedAtUtcMs = obj.optLong("in_flight_dispatched_at_utc_ms", 0L),
                rateLimitedUntilUtcMs = obj.optLong("rate_limited_until_utc_ms", 0L),
                lastRevokedRefreshTokenHash = obj.optString("last_revoked_refresh_token_hash", "").trim().ifBlank { null },
            )
        }
    }
}

interface NativeAuthStateStore {
    fun readState(): NativeAuthSessionState?
    fun writeStateAtomic(state: NativeAuthSessionState): Boolean
    fun clearState(): Boolean
}

data class NativeRefreshHttpResult(
    val code: Int,
    val body: String? = null,
    val retryAfterSeconds: Long? = null,
    val isTransportFailure: Boolean = false,
    val isPreDispatchNetworkError: Boolean = false,
    val errorKind: String? = null,
)

interface NativeAuthRefreshTransport {
    suspend fun postRefresh(
        apiBaseUrl: String,
        deviceId: String,
        refreshToken: String,
    ): NativeRefreshHttpResult
}

enum class BackendAuthErrorKind {
    EXPIRED_ACCESS_TOKEN,
    CONFIRMED_SESSION_REVOCATION,
    FORBIDDEN_OPERATION,
    TRANSIENT_FAILURE,
}

sealed class NativeTokenResolution {
    data class Ready(
        val state: NativeAuthSessionState,
        val wasRefreshed: Boolean,
    ) : NativeTokenResolution()

    data class TransientUnavailable(
        val reason: String,
        val retryAfterSeconds: Long? = null,
    ) : NativeTokenResolution()

    data class SessionRevoked(
        val reason: String,
        val httpCode: Int = 401,
    ) : NativeTokenResolution()

    data class ReauthRequired(
        val reason: String,
        val indeterminate: Boolean = false,
        val retryAfterSeconds: Long? = null,
    ) : NativeTokenResolution()

    data class SessionChanged(
        val reason: String,
    ) : NativeTokenResolution()
}

object NativeAuthErrorClassifier {
    // Exact Backend auth revocation strings from backend/app/security/auth.py:126,130,133,136,141,156,168
    // plus canonical error codes for forward compatibility.
    private val REVOCATION_MARKERS = listOf(
        "device access has been revoked",
        "closed beta access has been revoked",
        "token session family has been revoked",
        "token session family does not exist",
        "device session is invalid",
        "patient profile is not active",
        "token patient identity does not match",
        "invalid, expired, or revoked refresh token",
        "device_revoked",
        "session_revoked",
        "refresh_token_revoked",
        "token_family_revoked",
        "device is revoked",
        "device has been revoked",
        "revoked device",
        "session revoked",
    )

    fun classifyResourceResponse(httpCode: Int, responseBody: String?): BackendAuthErrorKind {
        val lower = responseBody?.lowercase().orEmpty()
        val hasRevocationMarker = REVOCATION_MARKERS.any { lower.contains(it) }
        return when (httpCode) {
            401 -> if (hasRevocationMarker) {
                BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION
            } else {
                BackendAuthErrorKind.EXPIRED_ACCESS_TOKEN
            }
            403 -> if (hasRevocationMarker) {
                BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION
            } else {
                BackendAuthErrorKind.FORBIDDEN_OPERATION
            }
            408, 429 -> BackendAuthErrorKind.TRANSIENT_FAILURE
            in 500..599, -1, 0 -> BackendAuthErrorKind.TRANSIENT_FAILURE
            else -> BackendAuthErrorKind.FORBIDDEN_OPERATION
        }
    }

    fun isValidJwtFormat(token: String): Boolean {
        val trimmed = token.trim()
        if (trimmed.length < 16) return false
        val parts = trimmed.split('.')
        return parts.size == 3 && parts.all { it.isNotBlank() }
    }

    fun sha256Hex(raw: String): String {
        val digest = MessageDigest.getInstance("SHA-256")
            .digest(raw.toByteArray(StandardCharsets.UTF_8))
        return digest.joinToString("") { "%02x".format(it) }
    }
}

class NativeAuthRefreshEngine(
    private val store: NativeAuthStateStore,
    private val transport: NativeAuthRefreshTransport,
    private val nowUtcMsProvider: () -> Long = { System.currentTimeMillis() },
    private val isNetworkAvailableProvider: (apiBaseUrl: String) -> Boolean = { true },
    private val onSessionRotated: ((NativeAuthSessionState) -> Unit)? = null,
    private val onSessionRevoked: (suspend (NativeAuthSessionState, String) -> Unit)? = null,
) {
    private val refreshMutex = Mutex()
    private val dispatchedTokenHashes = LinkedHashSet<String>()

    /**
     * Reads current authoritative state, automatically transitioning any uncompleted
     * pre-dispatch refresh record left over from a prior process death into honest
     * `reauthRequired = true` (`refresh_indeterminate_after_restart`) so a potentially
     * rotated refresh token is NEVER replayed.
     */
    suspend fun readAuthoritativeState(): NativeAuthSessionState? = refreshMutex.withLock {
        readAndReconcileCrashStateLocked()
    }

    /**
     * Synchronizes a session from Flutter (`pairDevice`, `loadSession`, `ensureRequiredScopes`)
     * into the single authoritative native store without clobbering a fresher rotated token pair
     * or clearing a pending indeterminate/revoked state for the exact same refresh token.
     */
    suspend fun syncSessionFromFlutter(
        patientId: String,
        deviceId: String,
        apiBaseUrl: String,
        accessToken: String,
        refreshToken: String,
        expiresAtUtcMs: Long,
        refreshExpiresAtUtcMs: Long,
        scope: String,
        incomingStateVersion: Long = 0L,
        isExplicitFreshLogin: Boolean = false,
    ): NativeAuthSessionState? = refreshMutex.withLock {
        val cleanPatient = patientId.trim()
        val cleanDevice = deviceId.trim()
        val cleanBaseUrl = apiBaseUrl.trim().trimEnd('/')
        val cleanAccess = accessToken.trim()
        val cleanRefresh = refreshToken.trim()
        if (cleanPatient.isEmpty() || cleanDevice.isEmpty() || cleanBaseUrl.isEmpty() ||
            !NativeAuthErrorClassifier.isValidJwtFormat(cleanAccess) || cleanRefresh.isEmpty()
        ) {
            return@withLock null
        }

        val existing = readAndReconcileCrashStateLocked()
        // TECH-01A (R-A6b): Never let a non-fresh Flutter snapshot overwrite the Keystore
        // fail-closed sentinel (`__keystore_unreadable__`) with potentially dispatched/revoked tokens!
        if (existing != null &&
            !isExplicitFreshLogin &&
            existing.patientId == KEYSTORE_UNREADABLE_SENTINEL
        ) {
            return@withLock existing
        }
        val sameSession = existing != null &&
            existing.patientId == cleanPatient &&
            existing.deviceId == cleanDevice
        val incomingRefreshHash = NativeAuthErrorClassifier.sha256Hex(cleanRefresh)

        if (existing != null && sameSession) {
            // Never allow a stale Flutter snapshot to re-arm an explicitly revoked refresh token!
            if (existing.lastRevokedRefreshTokenHash != null &&
                existing.lastRevokedRefreshTokenHash == incomingRefreshHash
            ) {
                return@withLock existing
            }
            if (!isExplicitFreshLogin) {
                // Never overwrite a fresher rotated native token pair with stale Flutter tokens!
                val incomingIsOlderVersion = incomingStateVersion > 0L && existing.stateVersion > incomingStateVersion
                val incomingAlreadyDispatched = dispatchedTokenHashes.contains(incomingRefreshHash) ||
                    existing.inFlightRefreshTokenHash == incomingRefreshHash
                val existingHasFresherValidToken = !existing.reauthRequired &&
                    existing.refreshToken.isNotBlank() &&
                    existing.refreshToken != cleanRefresh &&
                    (existing.expiresAtUtcMs > expiresAtUtcMs || incomingIsOlderVersion || incomingAlreadyDispatched)

                if (existingHasFresherValidToken) {
                    return@withLock existing
                }
                // If native hit indeterminate/revoked on THIS exact refresh token while Flutter was closed,
                // preserve honest reauthRequired rather than letting Flutter re-arm a dead token!
                if (existing.reauthRequired &&
                    (existing.refreshToken == cleanRefresh ||
                        existing.inFlightRefreshTokenHash == incomingRefreshHash ||
                        existing.lastRevokedRefreshTokenHash == incomingRefreshHash ||
                        existing.reauthReason == "session_revoked")
                ) {
                    return@withLock existing
                }
            }
            // Identical tokens and non-reauth: keep stateVersion stable, update apiBaseUrl/scope if needed.
            if (!existing.reauthRequired &&
                existing.accessToken == cleanAccess &&
                existing.refreshToken == cleanRefresh
            ) {
                val updated = existing.copy(
                    apiBaseUrl = cleanBaseUrl,
                    scope = scope.trim().ifBlank { existing.scope },
                )
                if (updated != existing) {
                    store.writeStateAtomic(updated)
                }
                return@withLock updated
            }
        }

        val nextGeneration = when {
            existing == null -> 1L
            sameSession && !isExplicitFreshLogin -> existing.sessionGeneration
            else -> existing.sessionGeneration + 1L
        }
        val nextVersion = when {
            existing == null -> maxOf(1L, incomingStateVersion)
            sameSession -> maxOf(existing.stateVersion + 1L, incomingStateVersion)
            else -> maxOf(1L, incomingStateVersion)
        }
        if (!sameSession || isExplicitFreshLogin) {
            dispatchedTokenHashes.clear()
        }
        val nextState = NativeAuthSessionState(
            patientId = cleanPatient,
            deviceId = cleanDevice,
            apiBaseUrl = cleanBaseUrl,
            accessToken = cleanAccess,
            refreshToken = cleanRefresh,
            expiresAtUtcMs = expiresAtUtcMs,
            refreshExpiresAtUtcMs = refreshExpiresAtUtcMs,
            scope = scope.trim(),
            stateVersion = nextVersion,
            sessionGeneration = nextGeneration,
            reauthRequired = false,
            reauthReason = null,
            inFlightRefreshTokenHash = null,
            inFlightDispatchedAtUtcMs = 0L,
            rateLimitedUntilUtcMs = 0L,
            lastRevokedRefreshTokenHash = null,
        )
        if (!store.writeStateAtomic(nextState)) {
            return@withLock null
        }
        nextState
    }

    /**
     * Resolves a valid access token under strict single-flight coordination.
     *
     * - If another worker or Flutter already rotated past [failedAccessToken], immediately
     *   returns the rotated token without sending a duplicate `/api/v1/auth/refresh`.
     * - If pre-dispatch connectivity is absent, returns [NativeTokenResolution.TransientUnavailable]
     *   without burning the refresh token.
     * - If HTTP `/refresh` fails with timeout/5xx/IO after dispatch, persists `reauthRequired=true`
     *   (`refresh_indeterminate`) and NEVER replays the potentially rotated token.
     */
    suspend fun getValidAccessToken(
        expectedPatientId: String? = null,
        expectedDeviceId: String? = null,
        expectedSessionGeneration: Long? = null,
        forceRefresh: Boolean = false,
        failedAccessToken: String? = null,
        skewMs: Long = NativeAuthSessionState.DEFAULT_ACCESS_SKEW_MS,
    ): NativeTokenResolution {
        var pendingRevokedNotice: Pair<NativeAuthSessionState, String>? = null
        val resolution = refreshMutex.withLock {
        val state = readAndReconcileCrashStateLocked()
            ?: return@withLock NativeTokenResolution.SessionChanged("no_auth_session")

        // TECH-01A (R-A6b): Keystore decrypt failure is fail-closed indeterminate (never a patient switch).
        if (state.patientId == KEYSTORE_UNREADABLE_SENTINEL) {
            return@withLock NativeTokenResolution.ReauthRequired(
                reason = state.reauthReason ?: "refresh_indeterminate_keystore_unreadable",
                indeterminate = true,
            )
        }

        if (!expectedPatientId.isNullOrBlank() && state.patientId != expectedPatientId.trim()) {
            return@withLock NativeTokenResolution.SessionChanged("patient_changed")
        }
        if (!expectedDeviceId.isNullOrBlank() && state.deviceId != expectedDeviceId.trim()) {
            return@withLock NativeTokenResolution.SessionChanged("device_changed")
        }
        if (expectedSessionGeneration != null && state.sessionGeneration != expectedSessionGeneration) {
            return@withLock NativeTokenResolution.SessionChanged("session_generation_changed")
        }

        if (state.reauthRequired) {
            val reason = state.reauthReason ?: "reauth_required"
            val nowForRetry = nowUtcMsProvider()
            val retryAfterRem = if (state.rateLimitedUntilUtcMs > nowForRetry) {
                ((state.rateLimitedUntilUtcMs - nowForRetry) / 1000L).coerceAtLeast(1L)
            } else {
                null
            }
            return@withLock if (reason == "session_revoked") {
                NativeTokenResolution.SessionRevoked(reason)
            } else {
                NativeTokenResolution.ReauthRequired(
                    reason = reason,
                    indeterminate = reason.startsWith("refresh_indeterminate"),
                    retryAfterSeconds = retryAfterRem,
                )
            }
        }

        val nowMs = nowUtcMsProvider()

        // Single-flight winner catch-up: if another caller already refreshed while we waited
        // on `refreshMutex`, adopt the new valid token immediately with 0 extra HTTP calls.
        if (!failedAccessToken.isNullOrBlank() &&
            state.accessToken.isNotBlank() &&
            state.accessToken != failedAccessToken.trim() &&
            !state.isAccessTokenExpired(nowMs, skewMs = 0L)
        ) {
            return@withLock NativeTokenResolution.Ready(state = state, wasRefreshed = true)
        }

        // Fast path: access token is still valid and refresh was not forced
        if (!forceRefresh && !state.isAccessTokenExpired(nowMs, skewMs = skewMs)) {
            return@withLock NativeTokenResolution.Ready(state = state, wasRefreshed = false)
        }

        // Respect active rate-limit window without burning refresh token
        if (state.rateLimitedUntilUtcMs > nowMs) {
            val waitSec = ((state.rateLimitedUntilUtcMs - nowMs) / 1000L).coerceAtLeast(1L)
            return@withLock NativeTokenResolution.TransientUnavailable(
                reason = "refresh_rate_limited",
                retryAfterSeconds = waitSec,
            )
        }

        if (state.isRefreshTokenExpired(nowMs)) {
            val expiredState = state.copy(
                reauthRequired = true,
                reauthReason = "refresh_token_expired",
                stateVersion = state.stateVersion + 1L,
            )
            store.writeStateAtomic(expiredState)
            return@withLock NativeTokenResolution.ReauthRequired(
                reason = "refresh_token_expired",
                indeterminate = false,
            )
        }

        val oldRefreshToken = state.refreshToken.trim()
        val oldRefreshHash = NativeAuthErrorClassifier.sha256Hex(oldRefreshToken)
        if (dispatchedTokenHashes.contains(oldRefreshHash) ||
            state.inFlightRefreshTokenHash == oldRefreshHash
        ) {
            val indeterminateState = state.copy(
                reauthRequired = true,
                reauthReason = "refresh_token_already_dispatched",
                stateVersion = state.stateVersion + 1L,
            )
            store.writeStateAtomic(indeterminateState)
            return@withLock NativeTokenResolution.ReauthRequired(
                reason = "refresh_token_already_dispatched",
                indeterminate = true,
            )
        }

        // Pre-dispatch connectivity check: if offline BEFORE opening HTTP, abort without burning token
        if (!isNetworkAvailableProvider(state.apiBaseUrl)) {
            return@withLock NativeTokenResolution.TransientUnavailable("network_offline_before_dispatch")
        }

        // MANDATORY PERSISTENT PRE-DISPATCH GUARD:
        // Synchronously commit `inFlightRefreshTokenHash` BEFORE sending HTTP /refresh!
        val preDispatchState = state.copy(
            inFlightRefreshTokenHash = oldRefreshHash,
            inFlightDispatchedAtUtcMs = nowMs,
        )
        if (!store.writeStateAtomic(preDispatchState)) {
            // Did not dispatch HTTP -> token is NOT burned; caller may retry safely later.
            return@withLock NativeTokenResolution.TransientUnavailable("pre_dispatch_storage_write_failed")
        }
        dispatchedTokenHashes.add(oldRefreshHash)

        // Dispatch single-use rotation request
        val httpRes = transport.postRefresh(
            apiBaseUrl = state.apiBaseUrl,
            deviceId = state.deviceId,
            refreshToken = oldRefreshToken,
        )

        // Check session fencing again in case clearSession() ran out-of-band (should be serialized by mutex)
        val postRead = store.readState()
        if (postRead == null || postRead.sessionGeneration != state.sessionGeneration) {
            return@withLock NativeTokenResolution.SessionChanged("session_cleared_during_refresh")
        }

        // A-2: Proven pre-connect network failure (DNS/TCP connect failed BEFORE any request byte was written):
        // Server provably never received the refresh token -> safely clear pre-dispatch guard & preserve session!
        if (httpRes.isPreDispatchNetworkError) {
            dispatchedTokenHashes.remove(oldRefreshHash)
            val restoredState = state.copy(
                inFlightRefreshTokenHash = null,
                inFlightDispatchedAtUtcMs = 0L,
            )
            store.writeStateAtomic(restoredState)
            return@withLock NativeTokenResolution.TransientUnavailable(
                reason = httpRes.errorKind ?: "pre_connect_network_error",
            )
        }

        if (httpRes.isTransportFailure) {
            val indeterminateState = preDispatchState.copy(
                reauthRequired = true,
                reauthReason = "refresh_indeterminate_${httpRes.errorKind ?: "network"}",
                stateVersion = state.stateVersion + 1L,
            )
            store.writeStateAtomic(indeterminateState)
            return@withLock NativeTokenResolution.ReauthRequired(
                reason = indeterminateState.reauthReason ?: "refresh_indeterminate",
                indeterminate = true,
            )
        }

        return@withLock when (httpRes.code) {
            in 200..299 -> handleRefreshSuccessLocked(
                previous = preDispatchState,
                oldRefreshToken = oldRefreshToken,
                responseBody = httpRes.body.orEmpty(),
                onPendingRevoked = { revokedState, reason ->
                    pendingRevokedNotice = revokedState to reason
                },
            )
            401, 403 -> {
                val revokedState = preDispatchState.copy(
                    accessToken = "",
                    refreshToken = "",
                    reauthRequired = true,
                    reauthReason = "session_revoked",
                    inFlightRefreshTokenHash = null,
                    lastRevokedRefreshTokenHash = oldRefreshHash,
                    stateVersion = state.stateVersion + 1L,
                )
                store.writeStateAtomic(revokedState)
                pendingRevokedNotice = revokedState to "http_${httpRes.code}_on_refresh"
                NativeTokenResolution.SessionRevoked(
                    reason = "session_revoked",
                    httpCode = httpRes.code,
                )
            }
            429 -> {
                val retryAfterSec = (httpRes.retryAfterSeconds ?: 60L).coerceIn(5L, 3600L)
                // Token was already dispatched -> NEVER replay old token; surface Retry-After cooldown honestly.
                val limitedState = preDispatchState.copy(
                    reauthRequired = true,
                    reauthReason = "refresh_indeterminate_rate_limited",
                    rateLimitedUntilUtcMs = nowUtcMsProvider() + retryAfterSec * 1000L,
                    stateVersion = state.stateVersion + 1L,
                )
                store.writeStateAtomic(limitedState)
                NativeTokenResolution.ReauthRequired(
                    reason = "refresh_indeterminate_rate_limited",
                    indeterminate = true,
                    retryAfterSeconds = retryAfterSec,
                )
            }
            else -> {
                val indeterminateState = preDispatchState.copy(
                    reauthRequired = true,
                    reauthReason = "refresh_indeterminate_http_${httpRes.code}",
                    stateVersion = state.stateVersion + 1L,
                )
                store.writeStateAtomic(indeterminateState)
                NativeTokenResolution.ReauthRequired(
                    reason = indeterminateState.reauthReason ?: "refresh_indeterminate",
                    indeterminate = true,
                )
            }
        }
        }
        pendingRevokedNotice?.let { (revokedState, reason) ->
            withContext(NonCancellable) {
                runCatching { onSessionRevoked?.invoke(revokedState, reason) }
            }
        }
        return resolution
    }

    /**
     * Marks confirmed session revocation (e.g. second 401 right after a successful refresh,
     * or explicit `device_revoked` response from Backend).
     */
    suspend fun markConfirmedSessionRevoked(
        expectedPatientId: String?,
        reason: String = "session_revoked",
    ) {
        val revokedToNotify: NativeAuthSessionState? = refreshMutex.withLock {
            val current = store.readState() ?: return@withLock null
            if (!expectedPatientId.isNullOrBlank() && current.patientId != expectedPatientId.trim()) {
                return@withLock null
            }
            val revokedHash = current.refreshToken.takeIf { it.isNotBlank() }
                ?.let { NativeAuthErrorClassifier.sha256Hex(it) }
                ?: current.lastRevokedRefreshTokenHash
            val revoked = current.copy(
                accessToken = "",
                refreshToken = "",
                reauthRequired = true,
                reauthReason = "session_revoked",
                inFlightRefreshTokenHash = null,
                lastRevokedRefreshTokenHash = revokedHash,
                stateVersion = current.stateVersion + 1L,
            )
            store.writeStateAtomic(revoked)
            revoked
        }
        if (revokedToNotify != null) {
            withContext(NonCancellable) {
                runCatching { onSessionRevoked?.invoke(revokedToNotify, reason) }
            }
        }
    }

    suspend fun clearSession() = refreshMutex.withLock {
        dispatchedTokenHashes.clear()
        store.clearState()
    }

    private fun readAndReconcileCrashStateLocked(): NativeAuthSessionState? {
        val stored = store.readState() ?: return null
        if (!stored.reauthRequired &&
            !stored.inFlightRefreshTokenHash.isNullOrBlank() &&
            stored.refreshToken.isNotBlank() &&
            stored.inFlightRefreshTokenHash == NativeAuthErrorClassifier.sha256Hex(stored.refreshToken)
        ) {
            dispatchedTokenHashes.add(stored.inFlightRefreshTokenHash)
            val reconciled = stored.copy(
                reauthRequired = true,
                reauthReason = "refresh_indeterminate_after_restart",
                stateVersion = stored.stateVersion + 1L,
            )
            store.writeStateAtomic(reconciled)
            return reconciled
        }
        return stored
    }

    private fun handleRefreshSuccessLocked(
        previous: NativeAuthSessionState,
        oldRefreshToken: String,
        responseBody: String,
        onPendingRevoked: (NativeAuthSessionState, String) -> Unit,
    ): NativeTokenResolution {
        val obj = runCatching { JSONObject(responseBody) }.getOrNull()
        if (obj == null) {
            val bad = previous.copy(
                reauthRequired = true,
                reauthReason = "refresh_indeterminate_malformed_json",
                stateVersion = previous.stateVersion + 1L,
            )
            store.writeStateAtomic(bad)
            return NativeTokenResolution.ReauthRequired(
                reason = "refresh_indeterminate_malformed_json",
                indeterminate = true,
            )
        }

        val newAccess = obj.optString("access_token", "").trim()
        val newRefresh = obj.optString("refresh_token", "").trim()
        val respPatientId = obj.optString("patient_id", "").trim()
        val respDeviceId = obj.optString("device_id", "").trim()
        val expiresInSec = obj.optLong("expires_in", 1800L).coerceAtLeast(60L)
        val respScope = obj.optString("scope", previous.scope).trim().ifBlank { previous.scope }
        val respRefreshExpiresAtMs = parseIso8601ToUtcMs(obj.optString("refresh_expires_at", ""))
            ?: previous.refreshExpiresAtUtcMs
        val respExpiresAtMs = parseIso8601ToUtcMs(obj.optString("expires_at", ""))
            ?: (nowUtcMsProvider() + expiresInSec * 1000L)

        // Security validations matching Flutter AuthSessionManager
        if (!NativeAuthErrorClassifier.isValidJwtFormat(newAccess) ||
            newRefresh.isBlank() ||
            newRefresh == oldRefreshToken ||
            (respPatientId.isNotEmpty() && respPatientId != previous.patientId) ||
            (respDeviceId.isNotEmpty() && respDeviceId != previous.deviceId)
        ) {
            val violated = previous.copy(
                accessToken = "",
                refreshToken = "",
                reauthRequired = true,
                reauthReason = "session_revoked",
                inFlightRefreshTokenHash = null,
                lastRevokedRefreshTokenHash = NativeAuthErrorClassifier.sha256Hex(oldRefreshToken),
                stateVersion = previous.stateVersion + 1L,
            )
            store.writeStateAtomic(violated)
            onPendingRevoked(violated, "refresh_security_validation_failed")
            return NativeTokenResolution.SessionRevoked("refresh_security_validation_failed")
        }

        val rotated = previous.copy(
            accessToken = newAccess,
            refreshToken = newRefresh,
            expiresAtUtcMs = respExpiresAtMs,
            refreshExpiresAtUtcMs = respRefreshExpiresAtMs,
            scope = respScope,
            stateVersion = previous.stateVersion + 1L,
            reauthRequired = false,
            reauthReason = null,
            inFlightRefreshTokenHash = null,
            inFlightDispatchedAtUtcMs = 0L,
            rateLimitedUntilUtcMs = 0L,
        )
        if (!store.writeStateAtomic(rotated)) {
            // Rotated server-side but failed to persist locally -> NEVER fall back to old token!
            return NativeTokenResolution.ReauthRequired(
                reason = "rotated_token_persist_failed",
                indeterminate = true,
            )
        }
        runCatching { onSessionRotated?.invoke(rotated) }
        return NativeTokenResolution.Ready(state = rotated, wasRefreshed = true)
    }

    private fun parseIso8601ToUtcMs(raw: String): Long? {
        val normalized = raw.trim().let {
            if (it.length >= 19 && it[10] == ' ') it.substring(0, 10) + "T" + it.substring(11) else it
        }
        if (normalized.isEmpty()) return null
        return runCatching { java.time.Instant.parse(normalized).toEpochMilli() }.getOrElse {
            runCatching { java.time.OffsetDateTime.parse(normalized).toInstant().toEpochMilli() }.getOrElse {
                // A-4: Backend SQLite DateTime columns serialize UTC naive ISO-8601 (e.g. "2027-01-07T12:00:00.123456")
                runCatching {
                    java.time.LocalDateTime.parse(normalized)
                        .toInstant(java.time.ZoneOffset.UTC)
                        .toEpochMilli()
                }.getOrNull()
            }
        }
    }

    companion object {
        const val KEYSTORE_UNREADABLE_SENTINEL = "__keystore_unreadable__"
    }
}

/**
 * Pure-Kotlin helper identifying loopback/LAN/private Backend hosts so local test servers
 * are never blocked by public-internet captive portal checks (A-2).
 */
internal fun isLocalOrPrivateBackendHost(apiBaseUrl: String): Boolean {
    val host = runCatching { java.net.URL(apiBaseUrl).host?.lowercase().orEmpty() }.getOrDefault("")
    if (host.isEmpty()) return false
    return host == "localhost" ||
        host == "127.0.0.1" ||
        host == "::1" ||
        host.endsWith(".local") ||
        host.startsWith("10.") ||
        host.startsWith("192.168.") ||
        Regex("^172\\.(1[6-9]|2[0-9]|3[0-1])\\.").containsMatchIn(host)
}

/**
 * Pure-Kotlin production `HttpURLConnection` transport for `POST /api/v1/auth/refresh` (A-2).
 * Calls `conn.connect()` explicitly BEFORE writing any request bytes to `outputStream` so
 * guaranteed pre-connect DNS/TCP failures set `isPreDispatchNetworkError = true` (safely rolling
 * back the pre-dispatch guard without bricking the session), while any post-connect I/O or read
 * timeout stays fail-closed (`isPreDispatchNetworkError = false` -> `refresh_indeterminate`).
 */
internal class HttpUrlConnectionAuthRefreshTransport(
    private val connectTimeoutMs: Int = 10_000,
    private val readTimeoutMs: Int = 15_000,
    private val logger: ((String) -> Unit)? = null,
) : NativeAuthRefreshTransport {
    override suspend fun postRefresh(
        apiBaseUrl: String,
        deviceId: String,
        refreshToken: String,
    ): NativeRefreshHttpResult {
        val endpoint = "${apiBaseUrl.trimEnd('/')}/api/v1/auth/refresh"
        var conn: java.net.HttpURLConnection? = null
        var bytesPossiblySent = false
        return try {
            val bodyJson = JSONObject().apply {
                put("device_id", deviceId)
                put("refresh_token", refreshToken)
            }.toString()

            conn = (java.net.URL(endpoint).openConnection() as java.net.HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = connectTimeoutMs
                readTimeout = readTimeoutMs
                doOutput = true
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Accept", "application/json")
            }
            conn.connect()
            bytesPossiblySent = true
            java.io.OutputStreamWriter(conn.outputStream, StandardCharsets.UTF_8).use { writer ->
                writer.write(bodyJson)
                writer.flush()
            }
            val code = conn.responseCode
            val retryAfterSec = conn.getHeaderField("Retry-After")?.trim()?.toLongOrNull()
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val respBody = stream?.let { input ->
                java.io.BufferedReader(java.io.InputStreamReader(input, StandardCharsets.UTF_8)).use { it.readText() }
            }
            NativeRefreshHttpResult(
                code = code,
                body = respBody,
                retryAfterSeconds = retryAfterSec,
                isTransportFailure = false,
            )
        } catch (t: java.net.SocketTimeoutException) {
            if (!bytesPossiblySent) {
                logger?.invoke("Native /auth/refresh connect timed out before sending bytes (pre-dispatch)")
                NativeRefreshHttpResult(
                    code = -1,
                    isTransportFailure = true,
                    isPreDispatchNetworkError = true,
                    errorKind = "pre_connect_timeout",
                )
            } else {
                logger?.invoke("Native /auth/refresh read timed out after dispatch (uncertain rotation outcome)")
                NativeRefreshHttpResult(
                    code = -1,
                    isTransportFailure = true,
                    isPreDispatchNetworkError = false,
                    errorKind = "timeout",
                )
            }
        } catch (t: Throwable) {
            val isGuaranteedPreConnect = !bytesPossiblySent && (
                t is java.net.UnknownHostException ||
                    t is java.net.ConnectException ||
                    t is java.net.NoRouteToHostException ||
                    t is java.net.BindException ||
                    t is javax.net.ssl.SSLHandshakeException
                )
            logger?.invoke("Native /auth/refresh transport error (${t.javaClass.simpleName}, preDispatch=$isGuaranteedPreConnect)")
            NativeRefreshHttpResult(
                code = -1,
                isTransportFailure = true,
                isPreDispatchNetworkError = isGuaranteedPreConnect,
                errorKind = if (isGuaranteedPreConnect) "pre_connect_${t.javaClass.simpleName}" else "io",
            )
        } finally {
            conn?.disconnect()
        }
    }
}
