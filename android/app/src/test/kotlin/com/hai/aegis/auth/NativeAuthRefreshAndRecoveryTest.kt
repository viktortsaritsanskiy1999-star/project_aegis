package com.hai.aegis.auth

import com.hai.aegis.wear.DirectiveDeliveryState
import com.hai.aegis.wear.PhoneDirectiveRetryPolicy
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicInteger

/**
 * TECH-01A Acceptance Tests for TASK A (Autonomous Single-Owner Native JWT Refresh)
 * and TASK B (Phone Directive Bounded Deferred Recovery & ACK-Gated Signature Caching).
 */
class NativeAuthRefreshAndRecoveryTest {

    private class InMemoryAuthStore(initial: NativeAuthSessionState? = null) : NativeAuthStateStore {
        @Volatile
        var state: NativeAuthSessionState? = initial
        val writes = mutableListOf<NativeAuthSessionState>()

        override fun readState(): NativeAuthSessionState? = state

        override fun writeStateAtomic(state: NativeAuthSessionState): Boolean {
            this.state = state
            writes.add(state)
            return true
        }

        override fun clearState(): Boolean {
            state = null
            return true
        }
    }

    private fun jwt(tag: String): String = "eyJhbGciOiJIUzI1NiJ9.${tag}_payload_data.sig_${tag}"

    private fun refreshJson(
        accessToken: String,
        refreshToken: String,
        expiresInSec: Long = 3600L,
        refreshExpiresInSec: Long = 2_592_000L,
    ): String = JSONObject().apply {
        put("access_token", accessToken)
        put("refresh_token", refreshToken)
        put("expires_in", expiresInSec)
        put("refresh_expires_in", refreshExpiresInSec)
        put("scope", "vitals:write vitals:read alerts:read")
    }.toString()

    // =========================================================================
    // TASK A — Autonomous Single-Owner JWT Refresh Acceptance Criteria
    // =========================================================================

    @Test
    fun taskA_expiredAccessToken_whileFlutterClosed_refreshesAutonomouslyAndRotatesPair() = runBlocking {
        val nowMs = 1_700_000_000_000L
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "https://api.aegis.local",
                accessToken = jwt("old_access"),
                refreshToken = "rt_v1_secret",
                expiresAtUtcMs = nowMs - 10_000L, // expired
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
                stateVersion = 1L,
                sessionGeneration = 1L,
            )
        )
        val refreshCalls = AtomicInteger(0)
        val rotatedCallbacks = mutableListOf<NativeAuthSessionState>()
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult {
                    refreshCalls.incrementAndGet()
                    assertEquals("rt_v1_secret", refreshToken)
                    // Verify pre-dispatch guard was persisted BEFORE HTTP dispatch!
                    assertEquals(
                        NativeAuthErrorClassifier.sha256Hex("rt_v1_secret"),
                        store.state?.inFlightRefreshTokenHash,
                    )
                    return NativeRefreshHttpResult(
                        code = 200,
                        body = refreshJson(jwt("new_access_v2"), "rt_v2_secret"),
                    )
                }
            },
            nowUtcMsProvider = { nowMs },
            onSessionRotated = { rotatedCallbacks.add(it) },
        )

        val resolution = engine.getValidAccessToken(expectedPatientId = "pat_1", expectedDeviceId = "dev_1")
        assertTrue(resolution is NativeTokenResolution.Ready)
        val ready = resolution as NativeTokenResolution.Ready
        assertTrue(ready.wasRefreshed)
        assertEquals(jwt("new_access_v2"), ready.state.accessToken)
        assertEquals("rt_v2_secret", ready.state.refreshToken)
        assertEquals(2L, ready.state.stateVersion)
        assertNull(ready.state.inFlightRefreshTokenHash)
        assertEquals(1, refreshCalls.get())
        assertEquals(1, rotatedCallbacks.size)
    }

    @Test
    fun taskA_concurrentNativeWorkers_executeStrictlySingleRefreshCall() = runBlocking {
        val nowMs = 1_700_000_000_000L
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "https://api.aegis.local",
                accessToken = jwt("expired_acc"),
                refreshToken = "rt_shared_v1",
                expiresAtUtcMs = nowMs - 5_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
                stateVersion = 1L,
            )
        )
        val refreshCalls = AtomicInteger(0)
        val gate = CompletableDeferred<Unit>()
        val firstEntered = CompletableDeferred<Unit>()
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult {
                    refreshCalls.incrementAndGet()
                    firstEntered.complete(Unit)
                    gate.await()
                    return NativeRefreshHttpResult(
                        code = 200,
                        body = refreshJson(jwt("rotated_acc"), "rt_shared_v2"),
                    )
                }
            },
            nowUtcMsProvider = { nowMs },
        )

        // Launch 5 concurrent workers (WearBackgroundUpload, PhoneDirectiveSync, PhoneScenario,
        // HealthMetricsSync, Flutter foreground refresh) all seeing the same expired token.
        val deferreds = (1..5).map {
            async(Dispatchers.Default) {
                engine.getValidAccessToken(
                    expectedPatientId = "pat_1",
                    expectedDeviceId = "dev_1",
                    forceRefresh = true,
                    failedAccessToken = jwt("expired_acc"),
                )
            }
        }
        firstEntered.await()
        gate.complete(Unit)
        val results = deferreds.awaitAll()

        assertEquals("Strictly one /auth/refresh HTTP call for 5 concurrent callers", 1, refreshCalls.get())
        results.forEach { res ->
            assertTrue(res is NativeTokenResolution.Ready)
            assertEquals(jwt("rotated_acc"), (res as NativeTokenResolution.Ready).state.accessToken)
        }
    }

    @Test
    fun taskA_flutterOpeningAfterNativeRefresh_cannotOverwriteWithStaleTokenPair() = runBlocking {
        val nowMs = 1_700_000_000_000L
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "https://api.aegis.local",
                accessToken = jwt("v1_acc"),
                refreshToken = "rt_v1",
                expiresAtUtcMs = nowMs - 1_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
                stateVersion = 1L,
            )
        )
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult = NativeRefreshHttpResult(
                    code = 200,
                    body = refreshJson(jwt("v2_acc"), "rt_v2"),
                )
            },
            nowUtcMsProvider = { nowMs },
        )

        // 1. Background native worker rotates v1 -> v2 while Flutter is closed
        val rotated = engine.getValidAccessToken() as NativeTokenResolution.Ready
        assertEquals(jwt("v2_acc"), rotated.state.accessToken)
        assertEquals(2L, rotated.state.stateVersion)

        // 2. Flutter cold-starts from its older FlutterSecureStorage (still holding v1)
        //    and attempts syncSessionFromFlutter. Engine MUST return v2 and NOT clobber!
        val synced = engine.syncSessionFromFlutter(
            patientId = "pat_1",
            deviceId = "dev_1",
            apiBaseUrl = "https://api.aegis.local",
            accessToken = jwt("v1_acc"),
            refreshToken = "rt_v1",
            expiresAtUtcMs = nowMs - 1_000L,
            refreshExpiresAtUtcMs = nowMs + 86_400_000L,
            scope = "vitals:write",
            incomingStateVersion = 1L,
        )
        assertNotNull(synced)
        assertEquals(jwt("v2_acc"), synced!!.accessToken)
        assertEquals("rt_v2", synced.refreshToken)
        assertEquals(2L, synced.stateVersion)
    }

    @Test
    fun taskA_networkTimeoutAfterDispatch_marksIndeterminateAndNeverReplaysToken() = runBlocking {
        val nowMs = 1_700_000_000_000L
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "https://api.aegis.local",
                accessToken = jwt("old_acc"),
                refreshToken = "rt_single_use_v1",
                expiresAtUtcMs = nowMs - 1_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
            )
        )
        val refreshCalls = AtomicInteger(0)
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult {
                    refreshCalls.incrementAndGet()
                    return NativeRefreshHttpResult(
                        code = -1,
                        isTransportFailure = true,
                        errorKind = "SocketTimeoutException",
                    )
                }
            },
            nowUtcMsProvider = { nowMs },
        )

        val first = engine.getValidAccessToken()
        assertTrue(first is NativeTokenResolution.ReauthRequired)
        assertTrue((first as NativeTokenResolution.ReauthRequired).indeterminate)
        assertEquals(1, refreshCalls.get())

        // Second call MUST NOT replay the potentially rotated refresh token (zero reuse trigger!)
        val second = engine.getValidAccessToken(forceRefresh = true)
        assertTrue(second is NativeTokenResolution.ReauthRequired)
        assertTrue((second as NativeTokenResolution.ReauthRequired).indeterminate)
        assertEquals("Must never replay refresh token after indeterminate timeout", 1, refreshCalls.get())
    }

    @Test
    fun taskA_processCrashDuringInFlightRefresh_recoversHonestIndeterminateWithoutReplay() = runBlocking {
        val nowMs = 1_700_000_000_000L
        val preCrashStore = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "https://api.aegis.local",
                accessToken = jwt("old_acc"),
                refreshToken = "rt_crashed_mid_flight",
                expiresAtUtcMs = nowMs - 1_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
                inFlightRefreshTokenHash = NativeAuthErrorClassifier.sha256Hex("rt_crashed_mid_flight"),
                inFlightDispatchedAtUtcMs = nowMs - 500L,
            )
        )
        val refreshCalls = AtomicInteger(0)
        val restartedEngine = NativeAuthRefreshEngine(
            store = preCrashStore,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult {
                    refreshCalls.incrementAndGet()
                    return NativeRefreshHttpResult(code = 200, body = refreshJson(jwt("bad"), "rt_bad"))
                }
            },
            nowUtcMsProvider = { nowMs },
        )

        val resolution = restartedEngine.getValidAccessToken()
        assertTrue(resolution is NativeTokenResolution.ReauthRequired)
        val reauth = resolution as NativeTokenResolution.ReauthRequired
        assertTrue(reauth.indeterminate)
        assertEquals("refresh_indeterminate_after_restart", reauth.reason)
        assertEquals(0, refreshCalls.get())
    }

    @Test
    fun taskA_offlineBeforeDispatch_returnsTransientUnavailableWithoutBurningRefreshToken() = runBlocking {
        val nowMs = 1_700_000_000_000L
        var online = false
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "https://api.aegis.local",
                accessToken = jwt("old_acc"),
                refreshToken = "rt_preserved",
                expiresAtUtcMs = nowMs - 1_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
            )
        )
        val refreshCalls = AtomicInteger(0)
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult {
                    refreshCalls.incrementAndGet()
                    return NativeRefreshHttpResult(
                        code = 200,
                        body = refreshJson(jwt("online_acc"), "rt_online_v2"),
                    )
                }
            },
            nowUtcMsProvider = { nowMs },
            isNetworkAvailableProvider = { online },
        )

        val offlineRes = engine.getValidAccessToken()
        assertTrue(offlineRes is NativeTokenResolution.TransientUnavailable)
        assertEquals(0, refreshCalls.get())
        assertFalse(store.state!!.reauthRequired)
        assertNull(store.state!!.inFlightRefreshTokenHash)

        // Connectivity returns -> single clean refresh succeeds!
        online = true
        val onlineRes = engine.getValidAccessToken()
        assertTrue(onlineRes is NativeTokenResolution.Ready)
        assertEquals(jwt("online_acc"), (onlineRes as NativeTokenResolution.Ready).state.accessToken)
        assertEquals(1, refreshCalls.get())
    }

    @Test
    fun taskA_confirmedRevocationVsForbiddenOperationAndSessionSwitchFencing() = runBlocking {
        // 1. Error classifier strictly distinguishes 401 expired, 401/403 revocation, 403 forbidden
        assertEquals(
            BackendAuthErrorKind.EXPIRED_ACCESS_TOKEN,
            NativeAuthErrorClassifier.classifyResourceResponse(401, """{"detail":"Token has expired"}"""),
        )
        assertEquals(
            BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION,
            NativeAuthErrorClassifier.classifyResourceResponse(401, """{"detail":"device_revoked"}"""),
        )
        assertEquals(
            BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION,
            NativeAuthErrorClassifier.classifyResourceResponse(403, """{"detail":"token_family_revoked"}"""),
        )
        assertEquals(
            BackendAuthErrorKind.FORBIDDEN_OPERATION,
            NativeAuthErrorClassifier.classifyResourceResponse(403, """{"detail":"Insufficient scope for export"}"""),
        )

        // 2. Confirmed 401 on /auth/refresh clears tokens & triggers onSessionRevoked callback
        val nowMs = 1_700_000_000_000L
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_1",
                deviceId = "dev_1",
                apiBaseUrl = "https://api.aegis.local",
                accessToken = jwt("old_acc"),
                refreshToken = "rt_revoked",
                expiresAtUtcMs = nowMs - 1_000L,
                refreshExpiresAtUtcMs = nowMs + 86_400_000L,
                scope = "vitals:write",
            )
        )
        var revokedNotified = false
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult = NativeRefreshHttpResult(
                    code = 401,
                    body = """{"detail":"refresh_token_revoked"}""",
                )
            },
            nowUtcMsProvider = { nowMs },
            onSessionRevoked = { _, _ -> revokedNotified = true },
        )

        val revokedRes = engine.getValidAccessToken(expectedPatientId = "pat_1")
        assertTrue(revokedRes is NativeTokenResolution.SessionRevoked)
        assertTrue(revokedNotified)
        assertTrue(store.state!!.reauthRequired)
        assertEquals("", store.state!!.refreshToken)

        // 3. Session fencing rejects stale worker bound to old patient
        val wrongPatientRes = engine.getValidAccessToken(expectedPatientId = "pat_2")
        assertTrue(wrongPatientRes is NativeTokenResolution.SessionChanged)
    }

    // =========================================================================
    // TASK B — Phone Directive Bounded Deferred Recovery & ACK-Gated Caching
    // =========================================================================

    @Test
    fun taskB_phoneDirectiveRetryPolicy_neverAbandonsAfter4AttemptsAndCapsBackoff() {
        // Rapid WorkManager retries for attempts 0, 1, 2, 3
        for (attempt in 0 until PhoneDirectiveRetryPolicy.RAPID_RETRY_LIMIT) {
            assertEquals(
                PhoneDirectiveRetryPolicy.RetryDecision.RapidWorkManagerRetry,
                PhoneDirectiveRetryPolicy.decideOnRetryableFailure(
                    runAttemptCount = attempt,
                    deferredRecoveryStep = 0,
                ),
            )
        }

        // Prolonged outage (>= 4 attempts) transitions to bounded deferred backoff: 5m -> 15m -> 30m -> 60m -> 60m
        val expectedDelays = listOf(300L, 900L, 1800L, 3600L, 3600L)
        var step = 0
        for (expectedDelay in expectedDelays) {
            val decision = PhoneDirectiveRetryPolicy.decideOnRetryableFailure(
                runAttemptCount = 4,
                deferredRecoveryStep = step,
            )
            assertTrue(decision is PhoneDirectiveRetryPolicy.RetryDecision.ScheduleDeferredRecovery)
            val deferred = decision as PhoneDirectiveRetryPolicy.RetryDecision.ScheduleDeferredRecovery
            assertEquals(expectedDelay, deferred.delaySeconds)
            step = deferred.nextDeferredStep
        }
    }

    @Test
    fun taskB_directiveDeliveryState_cachesOnlyAfterAppliedAckAndClearsOnFgsBlocked() {
        val sig = "enabled=true|mode=normal|cadence=600|cycle=cyc_1"
        var state = DirectiveDeliveryState()
        assertTrue(state.shouldDispatch(sig))

        // 1. Dispatched via Data Layer message -> NOT yet confirmed! Must still dispatch on retry/reconnect.
        state = state.onDispatched(commandId = "cmd_1", signature = sig)
        assertNull(state.confirmedSignature)
        assertTrue("Unconfirmed directive must NOT be suppressed", state.shouldDispatch(sig))

        // 2. Watch replies `fgs_start_blocked` -> confirmed stays null, pending cleared -> re-delivery allowed!
        state = state.onWatchAck(
            commandId = "cmd_1",
            commandType = "SET_MONITORING_MODE",
            status = "fgs_start_blocked",
        )
        assertNull(state.confirmedSignature)
        assertEquals("fgs_start_blocked", state.lastAckStatus)
        assertTrue("fgs_start_blocked must allow future redelivery", state.shouldDispatch(sig))

        // 3. Re-dispatched as cmd_2 -> Watch replies `applied` -> NOW signature is confirmed & cached!
        state = state.onDispatched(commandId = "cmd_2", signature = sig)
        state = state.onWatchAck(
            commandId = "cmd_2",
            commandType = "SET_MONITORING_MODE",
            status = "applied",
        )
        assertEquals(sig, state.confirmedSignature)
        assertFalse("Confirmed signature suppresses redundant dispatch", state.shouldDispatch(sig))

        // 4. Subsequent mode change produces different signature -> dispatches again!
        val workoutSig = "enabled=true|mode=workout|cadence=60|cycle=cyc_1"
        assertTrue(state.shouldDispatch(workoutSig))
    }
}
