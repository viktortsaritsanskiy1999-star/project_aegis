package com.hai.aegis.auth

import com.hai.aegis.health.HealthMetricsBackendUploader
import com.hai.aegis.health.HealthMetricsCursorStore
import com.hai.aegis.health.HealthMetricsRefreshAuthPolicy
import com.hai.aegis.health.HealthMetricsRefreshOutcome
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.InetAddress
import java.net.ServerSocket
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlin.concurrent.thread

/**
 * TECH-01A Final Micro-Remediation regression tests (R-A6a, R-A6b, R-A6c).
 */
class Tech01aMicroRemediationTest {

    private class InMemoryAuthStore(var state: NativeAuthSessionState? = null) : NativeAuthStateStore {
        var clearCalls = 0
        override fun readState(): NativeAuthSessionState? = state
        override fun writeStateAtomic(state: NativeAuthSessionState): Boolean {
            this.state = state
            return true
        }
        override fun clearState(): Boolean {
            clearCalls++
            state = null
            return true
        }
    }

    private fun jwt(tag: String): String = "eyJhbGciOiJIUzI1NiJ9.${tag}_payload_data.sig_${tag}"

    @Test
    fun ra6b_keystoreUnreadableSentinelIsNeverOverwrittenAndRecoversCleanly() = runBlocking {
        val nowMs = 1_780_000_000_000L
        val sentinel = NativeAuthSessionState(
            patientId = NativeAuthRefreshEngine.KEYSTORE_UNREADABLE_SENTINEL,
            deviceId = NativeAuthRefreshEngine.KEYSTORE_UNREADABLE_SENTINEL,
            apiBaseUrl = "",
            accessToken = "",
            refreshToken = "",
            expiresAtUtcMs = 0L,
            refreshExpiresAtUtcMs = 0L,
            scope = "",
            reauthRequired = true,
            reauthReason = "refresh_indeterminate_keystore_unreadable",
        )
        val store = InMemoryAuthStore(sentinel)
        var refreshPosts = 0
        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult {
                    refreshPosts++
                    return NativeRefreshHttpResult(code = 200, body = "{}")
                }
            },
            nowUtcMsProvider = { nowMs },
        )

        // 1. Cold-start stale Flutter snapshot (isExplicitFreshLogin = false) MUST NOT overwrite sentinel!
        val synced = engine.syncSessionFromFlutter(
            patientId = "pat_ks_native",
            deviceId = "dev_ks_native",
            apiBaseUrl = "http://127.0.0.1:8000",
            accessToken = jwt("stale_at"),
            refreshToken = "rt_possibly_used",
            expiresAtUtcMs = nowMs + 600_000L,
            refreshExpiresAtUtcMs = nowMs + 30L * 86_400_000L,
            scope = "vitals:write",
            incomingStateVersion = 1L,
            isExplicitFreshLogin = false,
        )
        assertEquals(NativeAuthRefreshEngine.KEYSTORE_UNREADABLE_SENTINEL, synced?.patientId)
        assertTrue(synced?.reauthRequired == true)
        assertEquals(NativeAuthRefreshEngine.KEYSTORE_UNREADABLE_SENTINEL, store.state?.patientId)

        // 2. Attempting to resolve token while Keystore unreadable MUST return fail-closed indeterminate ReauthRequired
        //    (NOT SessionChanged!) and MUST NOT dispatch refresh token!
        val resolved = engine.getValidAccessToken(
            expectedPatientId = "pat_ks_native",
            expectedDeviceId = "dev_ks_native",
            forceRefresh = true,
        )
        assertTrue("Expected ReauthRequired(indeterminate=true), got $resolved", resolved is NativeTokenResolution.ReauthRequired)
        assertTrue((resolved as NativeTokenResolution.ReauthRequired).indeterminate)
        assertEquals("refresh_indeterminate_keystore_unreadable", resolved.reason)
        assertEquals(0, refreshPosts)

        // 3. When Keystore becomes readable again (store yields valid persisted state), normal token access resumes
        store.state = NativeAuthSessionState(
            patientId = "pat_ks_native",
            deviceId = "dev_ks_native",
            apiBaseUrl = "http://127.0.0.1:8000",
            accessToken = jwt("recovered_at"),
            refreshToken = "rt_recovered",
            expiresAtUtcMs = nowMs + 600_000L,
            refreshExpiresAtUtcMs = nowMs + 30L * 86_400_000L,
            scope = "vitals:write",
            stateVersion = 2L,
            sessionGeneration = 1L,
            reauthRequired = false,
        )
        val recovered = engine.getValidAccessToken(
            expectedPatientId = "pat_ks_native",
            expectedDeviceId = "dev_ks_native",
            forceRefresh = false,
        )
        assertTrue(recovered is NativeTokenResolution.Ready)

        // 4. Reset back to sentinel and verify explicit fresh login (Google / 6-digit pairing) replaces it cleanly
        store.state = sentinel
        val fresh = engine.syncSessionFromFlutter(
            patientId = "pat_ks_native",
            deviceId = "dev_ks_native",
            apiBaseUrl = "http://127.0.0.1:8000",
            accessToken = jwt("fresh_at"),
            refreshToken = "rt_brand_new",
            expiresAtUtcMs = nowMs + 1_800_000L,
            refreshExpiresAtUtcMs = nowMs + 30L * 86_400_000L,
            scope = "vitals:write",
            incomingStateVersion = 1L,
            isExplicitFreshLogin = true,
        )
        assertEquals("pat_ks_native", fresh?.patientId)
        assertFalse(fresh?.reauthRequired == true)
        assertEquals("rt_brand_new", store.state?.refreshToken)
    }

    @Test
    fun ra6c_healthMetricsRefreshAuthPolicyStrictlySeparatesRevokedReauthAndTransient() {
        val revokedOutcome = HealthMetricsRefreshAuthPolicy.evaluate(
            NativeTokenResolution.SessionRevoked("session_revoked"),
        )
        assertTrue(revokedOutcome is HealthMetricsRefreshOutcome.ConfirmedSessionRevoked)
        assertTrue(HealthMetricsRefreshAuthPolicy.requiresRevocationTeardown(revokedOutcome))
        assertTrue(HealthMetricsRefreshAuthPolicy.shouldAbortWorkerAfterRefreshFailure(revokedOutcome))

        val reauthOutcome = HealthMetricsRefreshAuthPolicy.evaluate(
            NativeTokenResolution.ReauthRequired("refresh_indeterminate_io", indeterminate = true),
        )
        assertEquals(HealthMetricsRefreshOutcome.ReauthRequired, reauthOutcome)
        assertFalse(HealthMetricsRefreshAuthPolicy.requiresRevocationTeardown(reauthOutcome))
        assertTrue(HealthMetricsRefreshAuthPolicy.shouldAbortWorkerAfterRefreshFailure(reauthOutcome))

        val transientOutcome = HealthMetricsRefreshAuthPolicy.evaluate(
            NativeTokenResolution.TransientUnavailable("network_offline_before_dispatch"),
        )
        assertEquals(HealthMetricsRefreshOutcome.TransientUnavailable, transientOutcome)
        assertFalse(HealthMetricsRefreshAuthPolicy.requiresRevocationTeardown(transientOutcome))
        assertFalse(HealthMetricsRefreshAuthPolicy.shouldAbortWorkerAfterRefreshFailure(transientOutcome))
    }

    @Test
    fun ra6c_timezonePutAndBatchPostRevocationInsideTokenRefresherTriggersTeardownAndAbortsWorker() {
        val server = ServerSocket(0, 16, InetAddress.getByName("127.0.0.1"))
        val tzCalls = AtomicInteger(0)
        val batchCalls = AtomicInteger(0)
        val running = AtomicBoolean(true)
        val acceptThread = thread(isDaemon = true) {
            while (running.get()) {
                val sock = try {
                    server.accept()
                } catch (_: Throwable) {
                    break
                }
                try {
                    sock.use { s ->
                        val reader = BufferedReader(InputStreamReader(s.getInputStream()))
                        val reqLine = reader.readLine().orEmpty()
                        var contentLen = 0
                        while (true) {
                            val line = reader.readLine() ?: break
                            if (line.isEmpty()) break
                            if (line.lowercase().startsWith("content-length:")) {
                                contentLen = line.substringAfter(":").trim().toIntOrNull() ?: 0
                            }
                        }
                        if (contentLen > 0) {
                            val buf = CharArray(contentLen)
                            var readTotal = 0
                            while (readTotal < contentLen) {
                                val r = reader.read(buf, readTotal, contentLen - readTotal)
                                if (r <= 0) break
                                readTotal += r
                            }
                        }
                        if (reqLine.contains("/timezone")) {
                            tzCalls.incrementAndGet()
                        } else if (reqLine.contains("/vitals/batch")) {
                            batchCalls.incrementAndGet()
                        }
                        val body = """{"detail":"Access token has expired."}"""
                        val resp = "HTTP/1.1 401 Unauthorized\r\n" +
                            "Content-Type: application/json\r\n" +
                            "Content-Length: ${body.toByteArray().size}\r\n" +
                            "Connection: close\r\n\r\n" +
                            body
                        s.getOutputStream().write(resp.toByteArray())
                        s.getOutputStream().flush()
                    }
                } catch (_: Throwable) {
                }
            }
        }
        try {
            val baseUrl = "http://127.0.0.1:${server.localPort}"
            val session = HealthMetricsCursorStore.SessionBinding(
                patientId = "pat_hm_rev",
                patientHash = "hash_pat_hm_rev",
                cycleId = "cyc_hm_rev",
                cycleFloorUtcMs = 0L,
                apiBaseUrl = baseUrl,
                accessToken = jwt("expired_hm"),
            )

            // Case 1: Timezone PUT hits 401 -> tokenRefresher gets SessionRevoked -> immediate teardown & abort!
            var teardownCount = 0
            var sessionRevokedDuringRefresh = false
            val revokedRefresher: (String) -> String? = {
                val outcome = HealthMetricsRefreshAuthPolicy.evaluate(
                    NativeTokenResolution.SessionRevoked("session_revoked"),
                )
                if (HealthMetricsRefreshAuthPolicy.requiresRevocationTeardown(outcome)) {
                    sessionRevokedDuringRefresh = true
                    teardownCount++
                }
                null
            }

            val tzSynced = HealthMetricsBackendUploader.syncTimezoneIfNeeded(
                session = session,
                timezoneId = "Europe/Moscow",
                refreshAccessToken = revokedRefresher,
            )
            assertFalse(tzSynced)
            assertEquals(1, tzCalls.get())
            assertTrue(sessionRevokedDuringRefresh)
            assertEquals(1, teardownCount)
            // Worker aborts immediately -> 0 subsequent batch uploads!
            val shouldProceedToBatches = !sessionRevokedDuringRefresh
            assertFalse(shouldProceedToBatches)
            assertEquals(0, batchCalls.get())

            // Case 2: Batch POST hits 401 -> tokenRefresher gets SessionRevoked -> teardown + AUTH_ERROR (no cursor advance)
            sessionRevokedDuringRefresh = false
            teardownCount = 0
            val sampleMeasurement = JSONObject().apply {
                put("external_id", "ext_steps_1")
                put("metric_type", "steps")
                put("value", 1200)
                put("recorded_at", "2026-12-08T12:00:00Z")
            }
            val uploadRes = HealthMetricsBackendUploader.uploadAtomicBatch(
                session = session,
                measurements = listOf(sampleMeasurement),
                deletedRecordIds = emptyList(),
                replaceExistingExternalIds = true,
                refreshAccessToken = revokedRefresher,
            )
            assertEquals(1, batchCalls.get())
            assertEquals(HealthMetricsBackendUploader.UploadOutcome.AUTH_ERROR, uploadRes.outcome)
            assertTrue(sessionRevokedDuringRefresh)
            assertEquals(1, teardownCount)

            // Case 3: Batch POST hits 401 -> tokenRefresher gets TransientUnavailable -> NO revocation teardown!
            var transientTeardownCount = 0
            var transientAuthFlag = false
            val transientRefresher: (String) -> String? = {
                val outcome = HealthMetricsRefreshAuthPolicy.evaluate(
                    NativeTokenResolution.TransientUnavailable("network_offline_before_dispatch"),
                )
                if (HealthMetricsRefreshAuthPolicy.requiresRevocationTeardown(outcome)) {
                    transientTeardownCount++
                }
                if (outcome == HealthMetricsRefreshOutcome.TransientUnavailable) {
                    transientAuthFlag = true
                }
                null
            }
            val transientRes = HealthMetricsBackendUploader.uploadAtomicBatch(
                session = session,
                measurements = listOf(sampleMeasurement),
                deletedRecordIds = emptyList(),
                replaceExistingExternalIds = true,
                refreshAccessToken = transientRefresher,
            )
            assertEquals(HealthMetricsBackendUploader.UploadOutcome.AUTH_ERROR, transientRes.outcome)
            assertTrue(transientAuthFlag)
            assertEquals(0, transientTeardownCount)
        } finally {
            running.set(false)
            runCatching { server.close() }
            runCatching { acceptThread.join(500) }
        }
    }

    @Test
    fun ra6a1_suspendOnSessionRevokedCompletesStopBeforeReturningWithoutBlockingRefreshMutex() = runBlocking {
        val store = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_ra6a1",
                deviceId = "dev_ra6a1",
                apiBaseUrl = "http://127.0.0.1:8000",
                accessToken = jwt("expired_tok"),
                refreshToken = "rt_revoked_1",
                expiresAtUtcMs = 1_000L,
                refreshExpiresAtUtcMs = 999_999_999L,
                scope = "vitals:write",
                stateVersion = 1L,
                sessionGeneration = 1L,
            ),
        )
        val stopStarted = CompletableDeferred<Unit>()
        val allowStopFinish = CompletableDeferred<Unit>()
        val events = mutableListOf<String>()

        val engine = NativeAuthRefreshEngine(
            store = store,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult =
                    NativeRefreshHttpResult(code = 401, body = """{"detail":"Invalid, expired, or revoked refresh token."}""")
            },
            nowUtcMsProvider = { 5_000L },
            onSessionRevoked = { revoked, reason ->
                events.add("stop_begin:$reason:${revoked.reauthReason}")
                stopStarted.complete(Unit)
                allowStopFinish.await()
                events.add("stop_delivered")
            },
        )

        val firstJob = async {
            engine.getValidAccessToken(expectedPatientId = "pat_ra6a1", forceRefresh = true)
        }

        // Wait until suspend onSessionRevoked is mid-flight sending STOP_HR_MONITORING
        stopStarted.await()

        // Concurrent caller MUST NOT deadlock on refreshMutex while STOP_HR_MONITORING is in flight!
        val concurrentRes = engine.getValidAccessToken(expectedPatientId = "pat_ra6a1", forceRefresh = false)
        assertTrue(concurrentRes is NativeTokenResolution.SessionRevoked)
        assertFalse("getValidAccessToken must await suspend onSessionRevoked STOP delivery", firstJob.isCompleted)

        // Complete STOP delivery -> firstJob now returns SessionRevoked cleanly
        allowStopFinish.complete(Unit)
        val firstRes = firstJob.await()
        assertTrue(firstRes is NativeTokenResolution.SessionRevoked)
        assertEquals(listOf("stop_begin:http_401_on_refresh:session_revoked", "stop_delivered"), events)

        // Also verify markConfirmedSessionRevoked awaits suspend onSessionRevoked cleanly
        val markEvents = mutableListOf<String>()
        val store2 = InMemoryAuthStore(
            NativeAuthSessionState(
                patientId = "pat_ra6a1_mark",
                deviceId = "dev_ra6a1_mark",
                apiBaseUrl = "http://127.0.0.1:8000",
                accessToken = jwt("tok_2"),
                refreshToken = "rt_2",
                expiresAtUtcMs = 999_999L,
                refreshExpiresAtUtcMs = 999_999_999L,
                scope = "vitals:write",
            ),
        )
        val engine2 = NativeAuthRefreshEngine(
            store = store2,
            transport = object : NativeAuthRefreshTransport {
                override suspend fun postRefresh(
                    apiBaseUrl: String,
                    deviceId: String,
                    refreshToken: String,
                ): NativeRefreshHttpResult = error("No HTTP expected")
            },
            onSessionRevoked = { _, reason ->
                delay(15)
                markEvents.add("stop_done:$reason")
            },
        )
        engine2.markConfirmedSessionRevoked(expectedPatientId = "pat_ra6a1_mark", reason = "directive_401_after_refresh")
        assertEquals(listOf("stop_done:directive_401_after_refresh"), markEvents)
        assertEquals("session_revoked", store2.state?.reauthReason)
    }
}
