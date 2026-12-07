package com.hai.aegis.health

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * HR-04 Phase 3 — Production Health Metrics Sync Policy & Invariants Unit Tests.
 */
class HealthMetricsSyncPhase3Test {

    @Test
    fun `allowlist contains exactly 13 approved read-only DataTypes with zero overlap against denylist`() {
        assertEquals(13, HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS.size)
        assertEquals(12, HealthMetricsSyncConfig.DENIED_DATA_SDK_KEYS.size)
        val overlap = HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS.intersect(
            HealthMetricsSyncConfig.DENIED_DATA_SDK_KEYS,
        )
        assertTrue("Forbidden DataTypes must never overlap allowlist: $overlap", overlap.isEmpty())
        assertTrue("SLEEP" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("ENERGY_SCORE" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("STEPS" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("ACTIVITY_SUMMARY" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("FLOORS_CLIMBED" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("EXERCISE" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("BODY_COMPOSITION" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("NUTRITION" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("WATER_INTAKE" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("SKIN_TEMPERATURE" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("BODY_TEMPERATURE" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("BLOOD_OXYGEN" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)
        assertTrue("BLOOD_GLUCOSE" in HealthMetricsSyncConfig.APPROVED_DATA_SDK_KEYS)

        // Forbidden types explicitly denied
        assertTrue("EXERCISE_LOCATION" in HealthMetricsSyncConfig.DENIED_DATA_SDK_KEYS)
        assertTrue("HEART_RATE" in HealthMetricsSyncConfig.DENIED_DATA_SDK_KEYS)
        assertTrue("BLOOD_PRESSURE" in HealthMetricsSyncConfig.DENIED_DATA_SDK_KEYS)
        assertTrue("USER_PROFILE" in HealthMetricsSyncConfig.DENIED_DATA_SDK_KEYS)
    }

    @Test
    fun `target periodic sync interval is 60 minutes`() {
        assertEquals(60L, HealthMetricsSyncConfig.TARGET_PERIODIC_INTERVAL_MINUTES)
        assertEquals(29, HealthMetricsSyncConfig.MIN_ANDROID_SDK_INT_FOR_DATA_SDK)
    }

    @Test
    fun `carbon high MEDIUM-1 sleep associates strictly filtered to granted permissions`() {
        // Full permissions
        assertEquals(
            setOf("BLOOD_OXYGEN", "SKIN_TEMPERATURE"),
            HealthMetricsSyncConfig.selectGrantedSleepAssociates(
                setOf("SLEEP", "BLOOD_OXYGEN", "SKIN_TEMPERATURE"),
            ),
        )
        // Partial: SLEEP + SKIN_TEMPERATURE only (no BLOOD_OXYGEN -> must NOT request BLOOD_OXYGEN!)
        assertEquals(
            setOf("SKIN_TEMPERATURE"),
            HealthMetricsSyncConfig.selectGrantedSleepAssociates(
                setOf("SLEEP", "SKIN_TEMPERATURE"),
            ),
        )
        // Partial: SLEEP only -> zero associates requested (no SecurityException!)
        assertEquals(
            emptySet<String>(),
            HealthMetricsSyncConfig.selectGrantedSleepAssociates(setOf("SLEEP")),
        )
    }

    @Test
    fun `error 2003 or unavailable Data SDK enables full Health Connect fallback with zero suppression`() {
        val plan = HealthMetricsSyncConfig.buildHealthConnectSuppressionPlan(emptySet())
        assertFalse(plan.shouldSuppressHealthConnectRecord("steps", "com.sec.android.app.shealth"))
        assertFalse(plan.shouldSuppressHealthConnectRecord("steps", "com.android.healthconnect.phone.tracker"))
        assertFalse(plan.shouldSuppressHealthConnectRecord("sleep", "com.sec.android.app.shealth"))
        assertFalse(plan.shouldSuppressHealthConnectRecord("active_calories", "com.sec.android.app.shealth"))
        assertFalse(plan.shouldSuppressHealthConnectRecord("weight", "com.withings.wiscale2"))
        assertFalse(plan.shouldSuppressHealthConnectRecord("blood_glucose", "com.sec.android.app.shealth"))
    }

    @Test
    fun `active Data SDK suppresses overlapping Health Connect origins while preserving third-party devices and partial fallbacks`() {
        // Data SDK active for STEPS, ACTIVITY_SUMMARY, FLOORS_CLIMBED, BODY_COMPOSITION — but NOT SLEEP (partial perms!)
        val plan = HealthMetricsSyncConfig.buildHealthConnectSuppressionPlan(
            setOf("STEPS", "ACTIVITY_SUMMARY", "FLOORS_CLIMBED", "BODY_COMPOSITION"),
        )
        // Fused activity groups: suppress ALL HC origins (prevents phone tracker + Samsung double-count!)
        assertTrue(plan.shouldSuppressHealthConnectRecord("steps", "com.sec.android.app.shealth"))
        assertTrue(plan.shouldSuppressHealthConnectRecord("steps", "com.android.healthconnect.phone"))
        assertTrue(plan.shouldSuppressHealthConnectRecord("active_calories", "com.google.android.apps.fitness"))
        assertTrue(plan.shouldSuppressHealthConnectRecord("total_calories", "com.sec.android.app.shealth"))
        assertTrue(plan.shouldSuppressHealthConnectRecord("distance", "com.android.healthconnect.phone"))
        assertTrue(plan.shouldSuppressHealthConnectRecord("floors_climbed", "com.sec.android.app.shealth"))

        // Body composition: suppress Samsung Health HC duplicate, PRESERVE third-party smart scale!
        assertTrue(plan.shouldSuppressHealthConnectRecord("weight", "com.sec.android.app.shealth"))
        assertFalse(plan.shouldSuppressHealthConnectRecord("weight", "com.withings.wiscale2"))

        // Partial permission fallback: SLEEP not active in Data SDK -> HC SLEEP stays enabled even for Samsung origin!
        assertFalse(plan.shouldSuppressHealthConnectRecord("sleep", "com.sec.android.app.shealth"))
    }

    @Test
    fun `per-metric cursor advances strictly on confirmed HTTP 2xx and never on offline or auth failure`() {
        val prev = 1_700_000_000_000L
        val candidate = 1_700_003_600_000L

        // Offline / 5xx / 401 -> deliveryConfirmed = false -> cursor MUST NOT advance
        assertEquals(
            prev,
            HealthMetricsSyncConfig.nextCommittedCursor(prev, candidate, deliveryConfirmed = false),
        )
        assertNull(
            HealthMetricsSyncConfig.nextCommittedCursor(null, candidate, deliveryConfirmed = false),
        )

        // Confirmed HTTP 2xx -> monotonic advance
        assertEquals(
            candidate,
            HealthMetricsSyncConfig.nextCommittedCursor(prev, candidate, deliveryConfirmed = true),
        )
        // Never regresses if an older timestamp arrives
        assertEquals(
            candidate,
            HealthMetricsSyncConfig.nextCommittedCursor(candidate, prev, deliveryConfirmed = true),
        )
    }

    @Test
    fun `expired cursor recovery triggers after 7 days or missing or future-skewed cursor`() {
        val now = 1_750_000_000_000L
        val sixDaysAgo = now - 6L * 24L * 3_600_000L
        val eightDaysAgo = now - 8L * 24L * 3_600_000L
        val futureSkewed = now + 120_000L

        assertTrue(HealthMetricsSyncConfig.isCursorExpiredOrMissing(null, now))
        assertTrue(HealthMetricsSyncConfig.isCursorExpiredOrMissing(0L, now))
        assertFalse(HealthMetricsSyncConfig.isCursorExpiredOrMissing(sixDaysAgo, now))
        assertTrue(HealthMetricsSyncConfig.isCursorExpiredOrMissing(eightDaysAgo, now))
        assertTrue(HealthMetricsSyncConfig.isCursorExpiredOrMissing(futureSkewed, now))
    }

    @Test
    fun `NEO cycle floor strictly excludes pre-transition records while allowing initial Cycle 1 backfill`() {
        val floor = 1_750_000_000_000L
        // Cycle 1 (no floor) -> allows backfill
        assertTrue(HealthMetricsSyncConfig.passesCycleFloor(floor - 10_000L, null))
        // NEO Cycle 2 -> blocks <= floor, allows > floor
        assertFalse(HealthMetricsSyncConfig.passesCycleFloor(floor - 1L, floor))
        assertFalse(HealthMetricsSyncConfig.passesCycleFloor(floor, floor))
        assertTrue(HealthMetricsSyncConfig.passesCycleFloor(floor + 1L, floor))
    }

    @Test
    fun `hourly bucket fingerprint diff emits only new or updated buckets and prevents duplicate re-uploads`() {
        val confirmed = mapOf(
            "shds:steps:2026-11-11T08" to "steps=500",
            "shds:steps:2026-11-11T09" to "steps=1200",
        )
        val current = mapOf(
            "shds:steps:2026-11-11T08" to "steps=500", // unchanged -> MUST be skipped
            "shds:steps:2026-11-11T09" to "steps=1450", // updated -> MUST emit isUpdate=true
            "shds:steps:2026-11-11T10" to "steps=300", // brand new -> MUST emit isUpdate=false
        )
        val deltas = HealthMetricsSyncConfig.diffHourlyBuckets(confirmed, current)
        assertEquals(2, deltas.size)
        val byKey = deltas.associateBy { it.bucketKey }
        assertFalse(byKey.containsKey("shds:steps:2026-11-11T08"))
        assertEquals(true, byKey["shds:steps:2026-11-11T09"]?.isUpdate)
        assertEquals(false, byKey["shds:steps:2026-11-11T10"]?.isUpdate)
    }

    @Test
    fun `idempotency key is deterministic across identical retries and changes on record updates`() {
        val k1 = HealthMetricsSyncConfig.buildIdempotencyKey("cyc_1", "shds:steps:2026-11-11T09", "steps=1200")
        val k1Retry = HealthMetricsSyncConfig.buildIdempotencyKey("cyc_1", "shds:steps:2026-11-11T09", "steps=1200")
        val kUpdated = HealthMetricsSyncConfig.buildIdempotencyKey("cyc_1", "shds:steps:2026-11-11T09", "steps=1450")
        val kOtherCycle = HealthMetricsSyncConfig.buildIdempotencyKey("cyc_2", "shds:steps:2026-11-11T09", "steps=1200")

        assertEquals(k1, k1Retry)
        assertNotEquals(k1, kUpdated)
        assertNotEquals(k1, kOtherCycle)
    }

    @Test
    fun `Samsung Health semver check handles 6_30_2 minimum accurately`() {
        assertTrue(HealthMetricsSyncConfig.isVersionAtLeast("7.1.4.003"))
        assertTrue(HealthMetricsSyncConfig.isVersionAtLeast("6.30.2"))
        assertTrue(HealthMetricsSyncConfig.isVersionAtLeast("6.30.2.001"))
        assertFalse(HealthMetricsSyncConfig.isVersionAtLeast("6.30.1"))
        assertFalse(HealthMetricsSyncConfig.isVersionAtLeast("6.29.9"))
        assertFalse(HealthMetricsSyncConfig.isVersionAtLeast(null))
    }

    @Test
    fun `HIGH-1 422 bisection flushes deletedRecordIds via delete-only batch before bisecting measurements`() {
        val session = HealthMetricsCursorStore.SessionBinding(
            patientId = "pat_1",
            patientHash = "hash_1",
            cycleId = "cyc_2",
            cycleFloorUtcMs = 1_750_000_000_000L,
            apiBaseUrl = "https://test.local",
            accessToken = "tok",
        )
        val badItem = JSONObject().put("tag", "BAD_BOUNDARY")
        val goodItem = JSONObject().put("tag", "GOOD_ITEM")
        val calls = mutableListOf<Pair<List<String>, List<String>>>()

        val result = HealthMetricsBackendUploader.postSingleChunkWithSalvage(
            session = session,
            chunk = listOf(badItem, goodItem),
            deletedIds = listOf("shds:water:del_1"),
            replaceExisting = true,
        ) { _, items, deletes, _ ->
            calls.add(items.map { it.optString("tag") } to deletes)
            when {
                items.any { it.optString("tag") == "BAD_BOUNDARY" } ->
                    HealthMetricsBackendUploader.BatchUploadResult(
                        outcome = HealthMetricsBackendUploader.UploadOutcome.PERMANENT_CLIENT_ERROR,
                        httpStatus = 422,
                        errorSummary = "pre_cycle_boundary",
                    )
                items.isEmpty() && deletes.isNotEmpty() ->
                    HealthMetricsBackendUploader.BatchUploadResult(
                        outcome = HealthMetricsBackendUploader.UploadOutcome.CONFIRMED,
                        httpStatus = 200,
                        softDeletedCount = deletes.size,
                    )
                else ->
                    HealthMetricsBackendUploader.BatchUploadResult(
                        outcome = HealthMetricsBackendUploader.UploadOutcome.CONFIRMED,
                        httpStatus = 201,
                        recordedCount = items.size,
                    )
            }
        }

        assertEquals(HealthMetricsBackendUploader.UploadOutcome.CONFIRMED, result.outcome)
        assertEquals(1, result.softDeletedCount)
        assertEquals(1, result.recordedCount)
        assertEquals(1, result.skippedBoundaryItems)
        // Verify delete-only batch executed right after the initial 422 before bisecting
        assertEquals(emptyList<String>() to listOf("shds:water:del_1"), calls[1])
    }

    @Test
    fun `HIGH-1 422 bisection preserves deletedRecordIds when delete-only batch fails with retryable error`() {
        val session = HealthMetricsCursorStore.SessionBinding(
            patientId = "pat_1",
            patientHash = "hash_1",
            cycleId = "cyc_2",
            cycleFloorUtcMs = 1_750_000_000_000L,
            apiBaseUrl = "https://test.local",
            accessToken = "tok",
        )
        val badItem = JSONObject().put("tag", "BAD_BOUNDARY")
        val goodItem = JSONObject().put("tag", "GOOD_ITEM")

        val result = HealthMetricsBackendUploader.postSingleChunkWithSalvage(
            session = session,
            chunk = listOf(badItem, goodItem),
            deletedIds = listOf("shds:water:del_1"),
            replaceExisting = true,
        ) { _, items, deletes, _ ->
            if (items.isEmpty() && deletes.isNotEmpty()) {
                HealthMetricsBackendUploader.BatchUploadResult(
                    outcome = HealthMetricsBackendUploader.UploadOutcome.RETRYABLE_ERROR,
                    httpStatus = 503,
                    errorSummary = "transient_503",
                )
            } else {
                HealthMetricsBackendUploader.BatchUploadResult(
                    outcome = HealthMetricsBackendUploader.UploadOutcome.PERMANENT_CLIENT_ERROR,
                    httpStatus = 422,
                    errorSummary = "pre_cycle_boundary",
                )
            }
        }

        // Must return RETRYABLE_ERROR so HealthMetricsSyncWorker keeps deletedIds in pendingDeleteIds!
        assertEquals(HealthMetricsBackendUploader.UploadOutcome.RETRYABLE_ERROR, result.outcome)
        assertEquals(0, result.softDeletedCount)
    }

    @Test
    fun `P-3 physical fix resets HC ChangesToken when previously suppressed groups fall back on 2003`() {
        val prevSuppressed = setOf("steps", "active_calories", "total_calories", "distance", "exercise")
        // Same suppression set -> keep incremental ChangesToken
        assertFalse(HealthMetricsSyncConfig.shouldResetHcTokenForFallback(prevSuppressed, prevSuppressed))
        // Empty -> suppressed (HC became suppressed) -> no reset needed
        assertFalse(HealthMetricsSyncConfig.shouldResetHcTokenForFallback(emptySet(), prevSuppressed))
        // Data SDK hits 2003 -> currentSuppressed = emptySet() -> MUST reset ChangesToken for 48h HC fallback!
        assertTrue(HealthMetricsSyncConfig.shouldResetHcTokenForFallback(prevSuppressed, emptySet()))
        // Partial permission loss (e.g. STEPS revoked) -> MUST reset ChangesToken so HC fills STEPS!
        assertTrue(HealthMetricsSyncConfig.shouldResetHcTokenForFallback(prevSuppressed, prevSuppressed - "steps"))
    }

    @Test
    fun `P-3 physical fix clamps ongoing day or hour endTime to now while leaving completed intervals intact`() {
        val now = 1_796_648_650_000L // 13:04Z
        val startToday = now - 20L * 3_600_000L
        val endMidnightFuture = now + 4L * 3_600_000L // 16:59:59Z (ongoing Samsung Health day bucket)
        val completedEndPast = now - 3_600_000L

        assertEquals(
            now,
            HealthMetricsSyncConfig.clampOngoingIntervalMeasuredAt(startToday, endMidnightFuture, now),
        )
        assertEquals(
            completedEndPast,
            HealthMetricsSyncConfig.clampOngoingIntervalMeasuredAt(startToday, completedEndPast, now),
        )
    }
}
