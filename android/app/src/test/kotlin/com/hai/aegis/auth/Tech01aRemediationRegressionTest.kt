package com.hai.aegis.auth

import com.hai.aegis.health.HealthMetricsBackendUploader
import com.hai.aegis.health.HealthMetricsCursorStore
import com.hai.aegis.wear.DirectiveDeliveryState
import com.hai.aegis.wear.PhoneDirectiveRetryPolicy
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.ServerSocket
import java.time.Instant

/**
 * TECH-01A Remediation Regression Suite (Reproduce -> Fix -> Verify).
 * Verifies Carbon High findings A-1, A-2, A-4, A-6, B-1, B-4 against actual production classes.
 */
class Tech01aRemediationRegressionTest {

    private class InMemoryAuthStore(initial: NativeAuthSessionState? = null) : NativeAuthStateStore {
        @Volatile
        var state: NativeAuthSessionState? = initial
        override fun readState(): NativeAuthSessionState? = state
        override fun writeStateAtomic(state: NativeAuthSessionState): Boolean {
            this.state = state
            return true
        }
        override fun clearState(): Boolean {
            state = null
            return true
        }
    }

    private fun jwt(tag: String): String = "eyJhbGciOiJIUzI1NiJ9.${tag}_payload_data.sig_${tag}"

    // =========================================================================
    // A-1: Exact real Backend revocation & forbidden responses (backend/app/security/auth.py)
    // =========================================================================

    @Test
    fun a1_realBackendRevocationAndForbiddenStringsAreClassifiedAccurately() {
        assertEquals(
            BackendAuthErrorKind.EXPIRED_ACCESS_TOKEN,
            NativeAuthErrorClassifier.classifyResourceResponse(
                401,
                """{"detail":"Access token has expired."}""",
            ),
        )
        assertEquals(
            BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION,
            NativeAuthErrorClassifier.classifyResourceResponse(
                401,
                """{"detail":"Device access has been revoked."}""",
            ),
        )
        assertEquals(
            BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION,
            NativeAuthErrorClassifier.classifyResourceResponse(
                403,
                """{"detail":"Access denied. Project Aegis closed beta access has been revoked."}""",
            ),
        )
        assertEquals(
            BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION,
            NativeAuthErrorClassifier.classifyResourceResponse(
                401,
                """{"detail":"Token session family has been revoked."}""",
            ),
        )
        assertEquals(
            BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION,
            NativeAuthErrorClassifier.classifyResourceResponse(
                401,
                """{"detail":"Token session family does not exist."}""",
            ),
        )
        assertEquals(
            BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION,
            NativeAuthErrorClassifier.classifyResourceResponse(
                401,
                """{"detail":"Device session is invalid or device does not exist."}""",
            ),
        )
        assertEquals(
            BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION,
            NativeAuthErrorClassifier.classifyResourceResponse(
                401,
                """{"detail":"Patient profile is not active."}""",
            ),
        )
        assertEquals(
            BackendAuthErrorKind.FORBIDDEN_OPERATION,
            NativeAuthErrorClassifier.classifyResourceResponse(
                403,
                """{"detail":"Insufficient token scope. Required: vitals:write"}""",
            ),
        )
        assertEquals(
            BackendAuthErrorKind.FORBIDDEN_OPERATION,
            NativeAuthErrorClassifier.classifyResourceResponse(
                403,
                """{"detail":{"code":"mode2_monitoring_disabled","message":"Monitoring disabled"}}""",
            ),
        )
    }

    // =========================================================================
    // A-2: Pre-connect DNS/TCP error rolls back pre-dispatch guard & allows LAN backend
    // =========================================================================

    @Test
    fun a2_realHttpTransportPreConnectFailureRollsBackGuardAndPreservesSession() = runBlocking {
        // Allocate and immediately close a local port to force guaranteed pre-connect ConnectException
        val closedPort = ServerSocket(0).use { it.localPort }
        val nowMs = 1_700_000_000_000L
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "http://127.0.0.1:$closedPort",
                accessToken = jwt("old_acc"),
                refreshToken = "rt_must_survive_offline",
                expiresAtUtcMs = nowMs - 5_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
            ),
        )

        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = HttpUrlConnectionAuthRefreshTransport(),
            nowUtcMsProvider = { nowMs },
        )

        val res = engine.getValidAccessToken(expectedPatientId = "pat_1", expectedDeviceId = "dev_1")
        assertTrue(
            "Pre-connect ConnectException (0 bytes sent) MUST return TransientUnavailable, not ReauthRequired",
            res is NativeTokenResolution.TransientUnavailable,
        )
        assertFalse("Session MUST NOT be bricked as reauthRequired", store.state!!.reauthRequired)
        assertNull("Pre-dispatch guard MUST be rolled back cleanly", store.state!!.inFlightRefreshTokenHash)

        // Verify LAN/local hosts are recognized so LAN test backend is never blocked by public internet check
        assertTrue(isLocalOrPrivateBackendHost("http://127.0.0.1:8000"))
        assertTrue(isLocalOrPrivateBackendHost("http://192.168.1.42:8000"))
        assertTrue(isLocalOrPrivateBackendHost("http://10.0.2.2:8000"))
        assertFalse(isLocalOrPrivateBackendHost("https://api.aegis.example.com"))
    }

    // =========================================================================
    // A-4: Naive SQLite, UTC, offset, and space-separated refresh_expires_at parsing
    // =========================================================================

    @Test
    fun a4_naiveSqliteRefreshExpiresAtExtendsRollingExpiry() = runBlocking {
        val nowMs = Instant.parse("2026-12-08T12:00:00Z").toEpochMilli()
        val oldRefreshExpMs = Instant.parse("2026-12-10T12:00:00Z").toEpochMilli()
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "http://127.0.0.1:8000",
                accessToken = jwt("old_acc"),
                refreshToken = "rt_v1",
                expiresAtUtcMs = nowMs - 1_000L,
                refreshExpiresAtUtcMs = oldRefreshExpMs,
                scope = "vitals:write",
            ),
        )
        val backendBody = JSONObject().apply {
            put("access_token", jwt("new_acc"))
            put("refresh_token", "rt_v2")
            put("expires_in", 1800)
            put("refresh_expires_at", "2027-01-07T12:00:00.123456")
            put("patient_id", "pat_1")
            put("device_id", "dev_1")
            put("scope", "vitals:write")
        }.toString()

        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult = NativeRefreshHttpResult(code = 200, body = backendBody)
            },
            nowUtcMsProvider = { nowMs },
        )

        val res = engine.getValidAccessToken(expectedPatientId = "pat_1", expectedDeviceId = "dev_1")
        assertTrue(res is NativeTokenResolution.Ready)
        val rotated = (res as NativeTokenResolution.Ready).state
        val expectedMs = Instant.parse("2027-01-07T12:00:00.123Z").toEpochMilli()
        assertEquals(
            "Rolling 30-day naive SQLite refresh_expires_at MUST be parsed as UTC and advance expiry",
            expectedMs,
            rotated.refreshExpiresAtUtcMs,
        )
    }

    // =========================================================================
    // A-6: Revoked-token re-arming prevention, same-device fresh re-login, 429, & HC 403
    // =========================================================================

    @Test
    fun a6_staleFlutterSnapshotCannotRearmConfirmedRevokedRefreshToken() = runBlocking {
        val nowMs = 1_700_000_000_000L
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "http://127.0.0.1:8000",
                accessToken = jwt("old_acc"),
                refreshToken = "rt_revoked_1",
                expiresAtUtcMs = nowMs - 1_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
                stateVersion = 1L,
            ),
        )
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult = NativeRefreshHttpResult(
                    code = 401,
                    body = """{"detail":"Invalid, expired, or revoked refresh token."}""",
                )
            },
            nowUtcMsProvider = { nowMs },
        )

        val revoked = engine.getValidAccessToken()
        assertTrue(revoked is NativeTokenResolution.SessionRevoked)
        assertTrue(store.state!!.reauthRequired)

        val synced = engine.syncSessionFromFlutter(
            patientId = "pat_1",
            deviceId = "dev_1",
            apiBaseUrl = "http://127.0.0.1:8000",
            accessToken = jwt("old_acc"),
            refreshToken = "rt_revoked_1",
            expiresAtUtcMs = nowMs + 600_000L,
            refreshExpiresAtUtcMs = nowMs + 86_400_000L,
            scope = "vitals:write",
            incomingStateVersion = 1L,
        )
        assertTrue(
            "Stale Flutter snapshot MUST NOT clear reauthRequired or re-arm a revoked refresh token",
            synced!!.reauthRequired,
        )
    }

    @Test
    fun a6_explicitFreshLoginReplacesHigherStateVersionOnSameDevice() = runBlocking {
        val nowMs = 1_700_000_000_000L
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "http://127.0.0.1:8000",
                accessToken = jwt("v5_old_acc"),
                refreshToken = "rt_v5_old",
                expiresAtUtcMs = nowMs + 1_800_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
                stateVersion = 5L,
                sessionGeneration = 2L,
            ),
        )
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult = NativeRefreshHttpResult(code = 500)
            },
            nowUtcMsProvider = { nowMs },
        )

        val replaced = engine.syncSessionFromFlutter(
            patientId = "pat_1",
            deviceId = "dev_1",
            apiBaseUrl = "http://127.0.0.1:8000",
            accessToken = jwt("fresh_login_acc"),
            refreshToken = "rt_fresh_google_or_pair",
            expiresAtUtcMs = nowMs + 1_800_000L,
            refreshExpiresAtUtcMs = nowMs + 2_592_000_000L,
            scope = "vitals:write",
            incomingStateVersion = 1L,
            isExplicitFreshLogin = true,
        )
        assertEquals(jwt("fresh_login_acc"), replaced!!.accessToken)
        assertEquals("rt_fresh_google_or_pair", replaced.refreshToken)
        assertEquals(3L, replaced.sessionGeneration)
        assertEquals(6L, replaced.stateVersion)
        assertFalse(replaced.reauthRequired)
    }

    @Test
    fun a6_healthMetricsUploaderDistinguishesForbiddenOperationFromConfirmedRevocation() {
        val session = HealthMetricsCursorStore.SessionBinding(
            patientId = "pat_1",
            patientHash = "hash_1",
            cycleId = "cyc_1",
            cycleFloorUtcMs = null,
            apiBaseUrl = "http://127.0.0.1:8000",
            accessToken = jwt("acc_1"),
        )
        var refreshCalled = false
        val forbiddenRes = HealthMetricsBackendUploader.postSingleChunkWithSalvage(
            session = session,
            chunk = listOf(JSONObject().put("metric_type", "steps")),
            deletedIds = emptyList(),
            replaceExisting = true,
            refreshAccessToken = {
                refreshCalled = true
                jwt("rotated")
            },
        ) { _, _, _, _ ->
            HealthMetricsBackendUploader.BatchUploadResult(
                outcome = HealthMetricsBackendUploader.UploadOutcome.FORBIDDEN_OPERATION,
                httpStatus = 403,
                errorSummary = "Insufficient token scope",
                isConfirmedRevocation = false,
            )
        }
        assertEquals(HealthMetricsBackendUploader.UploadOutcome.FORBIDDEN_OPERATION, forbiddenRes.outcome)
        assertFalse("Non-revocation 403 must NOT trigger refresh or revocation", refreshCalled)
        assertFalse(forbiddenRes.isConfirmedRevocation)

        // Second 401 right after fresh refresh -> marks isConfirmedRevocation = true
        var calls = 0
        val second401Res = HealthMetricsBackendUploader.postSingleChunkWithSalvage(
            session = session,
            chunk = listOf(JSONObject().put("metric_type", "steps")),
            deletedIds = emptyList(),
            replaceExisting = true,
            refreshAccessToken = { jwt("rotated_acc") },
        ) { _, _, _, _ ->
            calls++
            HealthMetricsBackendUploader.BatchUploadResult(
                outcome = HealthMetricsBackendUploader.UploadOutcome.AUTH_ERROR,
                httpStatus = 401,
                errorSummary = "Unauthorized",
            )
        }
        assertEquals(2, calls)
        assertTrue(second401Res.isConfirmedRevocation)
    }

    // =========================================================================
    // B-1: Deferred recovery self-cancel guard & bounded reason normalization
    // =========================================================================

    @Test
    fun b1_deferredRecoveryPolicyPreventsSelfCancelAndUnboundedReasonGrowth() {
        assertFalse(PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isRunningAsDeferredRecovery = true))
        assertTrue(PhoneDirectiveRetryPolicy.shouldCancelDeferredRecoveryWork(isRunningAsDeferredRecovery = false))
        assertFalse(PhoneDirectiveRetryPolicy.shouldCancelAwaitingAthenaWork(isRunningAsAwaitingAthena = true))
        assertTrue(PhoneDirectiveRetryPolicy.shouldCancelAwaitingAthenaWork(isRunningAsAwaitingAthena = false))

        var reason = "phone_boot"
        repeat(20) {
            reason = PhoneDirectiveRetryPolicy.normalizeDeferredReason(reason)
        }
        assertEquals("deferred_recovery:phone_boot", reason)
    }

    // =========================================================================
    // B-4: DirectiveDeliveryState.onDispatched clears stale confirmedSignature
    // =========================================================================

    @Test
    fun b4_lostIntermediateAckDoesNotSuppressRevertDirectiveAndRejectsLateAck() {
        val sigOff = "enabled=false|mode=normal|cadence=300|cycle=cyc_1"
        val sigOn = "enabled=true|mode=normal|cadence=300|cycle=cyc_1"
        val sigWorkout = "enabled=true|mode=workout|cadence=60|cycle=cyc_1"

        // Case 1: OFF (confirmed) -> ON (ACK lost) -> OFF (must dispatch!)
        var s = DirectiveDeliveryState()
        s = s.onDispatched("cmd_1", sigOff)
        s = s.onWatchAck("cmd_1", "STOP_HR_MONITORING", "applied")
        assertFalse(s.shouldDispatch(sigOff))

        s = s.onDispatched("cmd_2", sigOn)
        assertTrue(
            "OFF -> ON (lost ACK) -> OFF MUST dispatch STOP_HR_MONITORING instead of matching stale sigOff",
            s.shouldDispatch(sigOff),
        )

        // Late ACK for cmd_1 MUST NOT confirm cmd_2!
        s = s.onWatchAck("cmd_1", "STOP_HR_MONITORING", "applied")
        assertNull(s.confirmedSignature)
        assertTrue(s.shouldDispatch(sigOn))

        // Case 2: Normal (confirmed) -> Workout (ACK lost) -> Normal (must dispatch!)
        var w = DirectiveDeliveryState()
        w = w.onDispatched("cmd_3", sigOn)
        w = w.onWatchAck("cmd_3", "SET_MONITORING_MODE", "applied")
        assertFalse(w.shouldDispatch(sigOn))

        w = w.onDispatched("cmd_4", sigWorkout)
        assertTrue(
            "Normal -> Workout (lost ACK) -> Normal MUST dispatch Normal instead of matching stale sigOn",
            w.shouldDispatch(sigOn),
        )
    }
}
