package com.hai.aegis.wear.sensor

import com.hai.aegis.wear.transport.PendingTelemetryBatch
import com.hai.aegis.wear.transport.WearObservationThresholds
import com.hai.aegis.wear.transport.WearPipelineCounters
import com.hai.aegis.wear.transport.WearQueueDegradationState
import com.hai.aegis.wear.transport.WearSafeQueueOverflowPolicy
import com.hai.aegis.wear.transport.WearTelemetryRecord
import com.hai.aegis.wear.transport.optNonNullString
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WearHr02aRemediationTest {

    @Test
    fun task1_reproducesPhysicalTwoCallbacksSpaced82MsApart_waitsForOnFlushCompletedAndKeepsScheduledBatch() = runBlocking {
        val coordinator = WearSdkFlushCoordinator()
        // Physical Cycle #2 timing: flush requested at 14:46:27.398Z
        val flushReqMs = 1_796_568_387_398L
        val cb1Ms = flushReqMs + 175L      // 14:46:27.573Z (213 pts)
        val cb2Ms = cb1Ms + 82L            // 14:46:27.655Z (+82 ms, 140 pts)
        val flushDoneMs = cb2Ms + 15L      // 14:46:27.670Z

        val cycleId = coordinator.beginFlushCycle(
            flushRequestedAtUtcMs = flushReqMs,
            scheduledAtUtcMs = flushReqMs - 516_505L,
            actualAtUtcMs = flushReqMs,
        )
        assertNull(coordinator.onFlushInvocationResult(cycleId, accepted = true, nowUtcMs = flushReqMs))

        val waiter = async {
            coordinator.awaitFlushOutcome(flushCycleId = cycleId, timeoutMs = 4_000L)
        }

        // Simulate real Samsung SDK callback #1 (213 valid + 2 invalid)
        delay(20)
        val reg1 = coordinator.onDataBatchReceived(
            callbackReceivedAtUtcMs = cb1Ms,
            rawCount = 215,
            invalidCount = 2,
            validCount = 213,
        )
        assertTrue(reg1.belongsToActiveFlush)
        assertFalse(reg1.isLateCallbackAfterTimeout)
        assertEquals(cycleId, reg1.flushCycleId)
        // CRITICAL: Flush MUST NOT complete after the first onDataReceived()!
        assertTrue(coordinator.hasActiveFlush())
        assertFalse(waiter.isCompleted)

        // Simulate real Samsung SDK callback #2 exactly 82 ms later (140 valid + 1 invalid)
        delay(82)
        val reg2 = coordinator.onDataBatchReceived(
            callbackReceivedAtUtcMs = cb2Ms,
            rawCount = 141,
            invalidCount = 1,
            validCount = 140,
        )
        assertTrue(reg2.belongsToActiveFlush)
        assertEquals(cycleId, reg2.flushCycleId)
        assertTrue(coordinator.hasActiveFlush())
        assertFalse(waiter.isCompleted)

        // Samsung SDK now fires onFlushCompleted() after delivering all chunks
        delay(15)
        val signal = coordinator.onFlushCompleted(flushDoneMs)
        assertTrue(signal.matchedActiveFlush)
        assertFalse(signal.isLateCompletionAfterTimeout)
        assertEquals(cycleId, signal.flushCycleId)

        val outcome = waiter.await()
        assertTrue(outcome.flushAccepted)
        assertTrue(outcome.completedBySdk)
        assertFalse(outcome.timedOut)
        assertEquals(2, outcome.callbackCount)
        assertEquals(356, outcome.sdkRawCount)
        assertEquals(3, outcome.sdkInvalidCount)
        assertEquals(353, outcome.sdkValidCount)
        assertEquals(175L, outcome.sdkCallbackDelayMs)
        assertEquals(272L, outcome.sdkFlushCompletedDelayMs)

        // Verify ALL 353 records (callback 1 + callback 2) promoted in the SAME cycle are
        // classified `scheduled_batch` (ZERO demoted to next cycle / sync_backfill)
        val combinedRecords = mutableListOf<WearTelemetryRecord>()
        for (i in 0 until 213) {
            combinedRecords.add(
                WearTelemetryRecord(
                    recordId = "wsdk:hr:p:${flushReqMs - 300_000L + i * 1000L}:80",
                    metricType = "heart_rate",
                    measuredAtUtcMs = flushReqMs - 300_000L + i * 1000L,
                    pulseBpm = 80,
                    unit = "bpm",
                    sensorStatusCode = 1,
                    sensorQuality = "valid",
                    flushCycleId = reg1.flushCycleId,
                )
            )
        }
        for (i in 0 until 140) {
            combinedRecords.add(
                WearTelemetryRecord(
                    recordId = "wsdk:hr:p:${flushReqMs - 140_000L + i * 1000L}:82",
                    metricType = "heart_rate",
                    measuredAtUtcMs = flushReqMs - 140_000L + i * 1000L,
                    pulseBpm = 82,
                    unit = "bpm",
                    sensorStatusCode = 1,
                    sensorQuality = "valid",
                    flushCycleId = reg2.flushCycleId,
                )
            )
        }
        assertEquals(353, combinedRecords.size)
        assertTrue(combinedRecords.all { it.flushCycleId == cycleId })
        val effectiveMode = WearTelemetryRecord.classifyBatchDeliveryMode(
            records = combinedRecords,
            sentAtUtcMs = flushDoneMs + 50L,
            requestedMode = "scheduled_batch",
        )
        assertEquals("scheduled_batch", effectiveMode)
    }

    @Test
    fun task1_handlesEmptyFlush_rejectedFlush_timeoutAndLateCallback_andRepeatedFlush_whilePreservingStalenessGuard() = runBlocking {
        val coordinator = WearSdkFlushCoordinator(lateCallbackWindowMs = 10_000L)

        // 1. Empty buffer flush: 0 onDataReceived, only onFlushCompleted
        val t0 = 1_796_569_000_000L
        val c1 = coordinator.beginFlushCycle(flushRequestedAtUtcMs = t0)
        val w1 = async { coordinator.awaitFlushOutcome(c1, timeoutMs = 1_000L) }
        delay(10)
        coordinator.onFlushCompleted(t0 + 40L)
        val o1 = w1.await()
        assertTrue(o1.completedBySdk)
        assertEquals(0, o1.callbackCount)
        assertEquals(40L, o1.sdkCallbackDelayMs)
        assertEquals(40L, o1.sdkFlushCompletedDelayMs)

        // 2. Rejected flush (flush() == false) finishes immediately without waiting for timeout
        val c2 = coordinator.beginFlushCycle(flushRequestedAtUtcMs = t0 + 1_000L)
        val rej = coordinator.onFlushInvocationResult(c2, accepted = false, nowUtcMs = t0 + 1_005L)
        assertNotNull(rej)
        assertFalse(rej!!.flushAccepted)
        assertFalse(coordinator.hasActiveFlush())

        // 3. Timeout followed by late callback & late onFlushCompleted within recovery window
        val tTimeoutStart = t0 + 5_000L
        val c3 = coordinator.beginFlushCycle(
            flushRequestedAtUtcMs = tTimeoutStart,
            scheduledAtUtcMs = tTimeoutStart - 100L,
            actualAtUtcMs = tTimeoutStart,
        )
        val o3 = coordinator.awaitFlushOutcome(
            flushCycleId = c3,
            timeoutMs = 50L,
            nowUtcMsProvider = { tTimeoutStart + 50L },
        )
        assertTrue(o3.timedOut)
        assertFalse(o3.completedBySdk)

        val lateReg = coordinator.onDataBatchReceived(
            callbackReceivedAtUtcMs = tTimeoutStart + 150L,
            rawCount = 10,
            invalidCount = 0,
            validCount = 10,
        )
        assertFalse(lateReg.belongsToActiveFlush)
        assertTrue(lateReg.isLateCallbackAfterTimeout)
        assertEquals(c3, lateReg.flushCycleId)

        val lateDone = coordinator.onFlushCompleted(tTimeoutStart + 180L)
        assertFalse(lateDone.matchedActiveFlush)
        assertTrue(lateDone.isLateCompletionAfterTimeout)
        assertEquals(c3, lateDone.flushCycleId)

        // 4. Repeated flush safely closes any stray prior cycle
        val c4a = coordinator.beginFlushCycle(flushRequestedAtUtcMs = t0 + 20_000L)
        val c4b = coordinator.beginFlushCycle(flushRequestedAtUtcMs = t0 + 20_100L)
        assertEquals(c4b, coordinator.activeFlushCycleId())
        val sig4 = coordinator.onFlushCompleted(t0 + 20_150L)
        assertEquals(c4b, sig4.flushCycleId)
        assertTrue(c4a != c4b)

        // 5. Truly stale offline telemetry (> 600s old tail) MUST STILL be classified `delayed_batch`
        val staleRec = WearTelemetryRecord(
            recordId = "wsdk:hr:p:${t0 - 700_000L}:75",
            metricType = "heart_rate",
            measuredAtUtcMs = t0 - 700_000L,
            pulseBpm = 75,
            unit = "bpm",
            sensorStatusCode = 1,
            sensorQuality = "valid",
        )
        assertEquals(
            "delayed_batch",
            WearTelemetryRecord.classifyBatchDeliveryMode(
                records = listOf(staleRec),
                sentAtUtcMs = t0,
                requestedMode = "scheduled_batch",
            ),
        )
    }

    @Test
    fun task1_fastOnFlushCompletedOrTrackerStopBeforeAwait_stillReturnsRealOutcome() = runBlocking {
        val coordinator = WearSdkFlushCoordinator()
        val t0 = 1_796_571_000_000L

        // Fast completion race: onDataBatchReceived + onFlushCompleted run BEFORE awaitFlushOutcome()
        val cFast = coordinator.beginFlushCycle(flushRequestedAtUtcMs = t0)
        coordinator.onDataBatchReceived(
            callbackReceivedAtUtcMs = t0 + 12L,
            rawCount = 5,
            invalidCount = 1,
            validCount = 4,
        )
        coordinator.onFlushCompleted(t0 + 20L)
        assertFalse(coordinator.hasActiveFlush())

        val fastOutcome = coordinator.awaitFlushOutcome(flushCycleId = cFast, timeoutMs = 4_000L)
        assertTrue(fastOutcome.flushAccepted)
        assertTrue(fastOutcome.completedBySdk)
        assertFalse(fastOutcome.timedOut)
        assertFalse(fastOutcome.cancelledByStop)
        assertEquals(1, fastOutcome.callbackCount)
        assertEquals(5, fastOutcome.sdkRawCount)
        assertEquals(1, fastOutcome.sdkInvalidCount)
        assertEquals(4, fastOutcome.sdkValidCount)
        assertEquals(12L, fastOutcome.sdkCallbackDelayMs)
        assertEquals(20L, fastOutcome.sdkFlushCompletedDelayMs)

        // Tracker stop race: onTrackerStopped runs BEFORE awaitFlushOutcome()
        val cStop = coordinator.beginFlushCycle(flushRequestedAtUtcMs = t0 + 1_000L)
        coordinator.onTrackerStopped(t0 + 1_005L)
        val stopOutcome = coordinator.awaitFlushOutcome(flushCycleId = cStop, timeoutMs = 4_000L)
        assertTrue(stopOutcome.cancelledByStop)
        assertFalse(stopOutcome.completedBySdk)
    }

    @Test
    fun task3_safeQueueOverflowPolicy_neverSilentlyEvictsAndRecordsExplicitGapPeriodAndDegradation() {
        val baseTs = 1_796_570_000_000L
        val thresholds = WearObservationThresholds(criticalLowBpm = 40, criticalHighBpm = 140)
        val records = listOf(
            WearTelemetryRecord("r1", "heart_rate", baseTs + 1_000L, pulseBpm = 72, unit = "bpm", sensorStatusCode = 1, sensorQuality = "valid"),
            WearTelemetryRecord("r2", "heart_rate", baseTs + 2_000L, pulseBpm = 155, unit = "bpm", sensorStatusCode = 1, sensorQuality = "valid"), // critical HR
            WearTelemetryRecord("r3", "spo2", baseTs + 3_000L, spo2Percent = 97, unit = "%", sensorStatusCode = 2, sensorQuality = "valid"),      // SpO2
            WearTelemetryRecord("r4", "heart_rate", baseTs + 4_000L, pulseBpm = 74, unit = "bpm", sensorStatusCode = 1, sensorQuality = "valid"),
            WearTelemetryRecord("r5", "heart_rate", baseTs + 5_000L, pulseBpm = 76, unit = "bpm", sensorStatusCode = 1, sensorQuality = "valid"),
        )

        // Normal operation: below capacity -> ZERO eviction, NOT degraded
        val normal = WearSafeQueueOverflowPolicy.enforceCapacityExplicitly(
            records = records,
            maxUnacknowledged = 10,
            currentDegradation = WearQueueDegradationState(),
            thresholds = thresholds,
        )
        assertEquals(5, normal.retained.size)
        assertTrue(normal.evicted.isEmpty())
        assertFalse(normal.updatedDegradation.monitoringDegraded)
        assertEquals(0L, normal.updatedDegradation.totalOverflowCount)

        // Physical storage exhaustion (cap=3): evicts oldest non-critical HR (r1, r4),
        // preserves critical HR (r2) and SpO2 (r3), and EXPLICITLY records gap period & count!
        val overflow = WearSafeQueueOverflowPolicy.enforceCapacityExplicitly(
            records = records,
            maxUnacknowledged = 3,
            currentDegradation = WearQueueDegradationState(),
            thresholds = thresholds,
            reason = "watch_queue_capacity_exhausted",
        )
        assertEquals(3, overflow.retained.size)
        assertEquals(listOf("r2", "r3", "r5"), overflow.retained.map { it.recordId })
        assertEquals(listOf("r1", "r4"), overflow.evicted.map { it.recordId })
        assertTrue(overflow.updatedDegradation.monitoringDegraded)
        assertEquals(2L, overflow.updatedDegradation.unreportedOverflowCount)
        assertEquals(2L, overflow.updatedDegradation.totalOverflowCount)
        assertEquals(baseTs + 1_000L, overflow.updatedDegradation.gapFromUtcMs)
        assertEquals(baseTs + 4_000L, overflow.updatedDegradation.gapToUtcMs)
        assertEquals("watch_queue_capacity_exhausted", overflow.updatedDegradation.reason)

        // Round-trip degradation JSON & compact SQLite capacity check (24h @ 1 Hz = 86,400)
        assertEquals(86_400, WearSafeQueueOverflowPolicy.WATCH_COMPACT_SQLITE_CAPACITY_RECORDS)
        val degRoundTrip = WearQueueDegradationState.fromJson(overflow.updatedDegradation.toJson())
        assertTrue(degRoundTrip.monitoringDegraded)
        assertEquals(2L, degRoundTrip.totalOverflowCount)
        assertEquals(baseTs + 1_000L, degRoundTrip.gapFromUtcMs)
        assertEquals(baseTs + 4_000L, degRoundTrip.gapToUtcMs)
    }

    @Test
    fun task4_fixesActiveSessionIdLiteralNullSerialization_andEmitsAggregatedPipelineCounters() {
        val rawObj = JSONObject(
            """{"active_session_id": null, "other_null_str": "null", "valid_id": "ws_123"}"""
        )
        assertNull(rawObj.optNonNullString("active_session_id"))
        assertNull(rawObj.optNonNullString("other_null_str"))
        assertEquals("ws_123", rawObj.optNonNullString("valid_id"))

        val ts = 1_796_570_000_000L
        val rec = WearTelemetryRecord(
            recordId = "wsdk:hr:p:$ts:78",
            metricType = "heart_rate",
            measuredAtUtcMs = ts,
            pulseBpm = 78,
            unit = "bpm",
            sensorStatusCode = 1,
            sensorQuality = "valid",
            activeSessionId = "null",
            flushCycleId = "fc_1_$ts",
        )
        val recJson = rec.toJson(sentAtUtcMs = ts + 1000L)
        assertFalse("active_session_id must NEVER serialize literal 'null'", recJson.has("active_session_id"))
        assertEquals("fc_1_$ts", recJson.getString("flush_cycle_id"))

        val counters = WearPipelineCounters(
            sdkRawCount = 1220,
            sdkInvalidCount = 10,
            sdkValidCount = 1210,
            queuedCount = 1210,
            sentCount = 1210,
            acknowledgedCount = 1210,
            overflowCount = 0,
        )
        val batch = PendingTelemetryBatch(
            batchId = "wb_test_01",
            patientHash = "pat_hash_1",
            createdAtUtcMs = ts + 1000L,
            records = listOf(rec),
            activeSessionId = "null",
            flushCycleId = "fc_1_$ts",
            sdkCallbackDelayMs = 175L,
            sdkFlushCompletedDelayMs = 272L,
            sdkCallbackCount = 2,
            pipelineCounters = counters,
        )
        val wire = JSONObject(batch.toWirePayloadJson("SM-L500", "1.4.01.00", ts + 1000L))
        assertFalse(wire.has("active_session_id"))
        assertEquals("fc_1_$ts", wire.getString("flush_cycle_id"))
        assertEquals(272L, wire.getLong("sdk_flush_completed_delay_ms"))
        assertEquals(2, wire.getInt("sdk_callback_count"))
        val pCounters = wire.getJSONObject("pipeline_counters")
        assertEquals(1220L, pCounters.getLong("sdk_raw_count"))
        assertEquals(10L, pCounters.getLong("sdk_invalid_count"))
        assertEquals(1210L, pCounters.getLong("sdk_valid_count"))
        assertEquals(1210L, pCounters.getLong("queued"))
        assertEquals(1210L, pCounters.getLong("sent"))
        assertEquals(1210L, pCounters.getLong("acknowledged"))
        assertEquals(0L, pCounters.getLong("overflow"))
    }
}
