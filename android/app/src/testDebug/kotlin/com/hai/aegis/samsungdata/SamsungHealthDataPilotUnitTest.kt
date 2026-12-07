package com.hai.aegis.samsungdata

import com.samsung.android.sdk.health.data.error.AuthorizationException
import com.samsung.android.sdk.health.data.error.ErrorCode
import com.samsung.android.sdk.health.data.error.InvalidRequestException
import com.samsung.android.sdk.health.data.error.PlatformInternalException
import com.samsung.android.sdk.health.data.error.ResolvablePlatformException
import com.samsung.android.sdk.health.data.permission.AccessType
import com.samsung.android.sdk.health.data.request.DataTypes
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SamsungHealthDataPilotUnitTest {

    @Test
    fun allowlistContainsExactly13ApprovedDataTypesAndZeroDeniedTypes() {
        assertEquals(13, SamsungHealthDataPilotConfig.ALLOWED_SHELVES.size)
        assertEquals(
            SamsungHealthDataPilotConfig.ALLOWED_DATA_TYPE_KEYS,
            SamsungHealthDataPilotSdkRegistry.ALLOWED_DATA_TYPES.keys,
        )
        val overlap = SamsungHealthDataPilotConfig.ALLOWED_DATA_TYPE_KEYS.intersect(
            SamsungHealthDataPilotConfig.DENIED_DATA_TYPE_KEYS,
        )
        assertTrue("Allowlist and denylist must be strictly disjoint", overlap.isEmpty())

        // Explicitly confirm forbidden metrics are denied
        val mustBeDenied = listOf(
            "EXERCISE_LOCATION",
            "HEART_RATE",
            "BLOOD_PRESSURE",
            "SLEEP_APNEA",
            "IRREGULAR_HEART_RHYTHM_NOTIFICATION",
            "USER_PROFILE",
        )
        mustBeDenied.forEach { forbidden ->
            assertTrue("Expected $forbidden in denylist", forbidden in SamsungHealthDataPilotConfig.DENIED_DATA_TYPE_KEYS)
            assertFalse("Expected $forbidden NOT in allowlist", forbidden in SamsungHealthDataPilotConfig.ALLOWED_DATA_TYPE_KEYS)
        }
    }

    @Test
    fun permissionsAreStrictlyReadOnlyAndExcludeForbiddenSdkTypes() {
        val perms = SamsungHealthDataPilotSdkRegistry.buildReadOnlyPermissions()
        assertEquals(13, perms.size)
        assertTrue("Every permission must be AccessType.READ", perms.all { it.accessType == AccessType.READ })
        assertTrue("Zero AccessType.WRITE permissions allowed", perms.none { it.accessType == AccessType.WRITE })

        val requestedTypes = perms.map { it.dataType }.toSet()
        assertFalse(DataTypes.EXERCISE_LOCATION in requestedTypes)
        assertFalse(DataTypes.HEART_RATE in requestedTypes)
        assertFalse(DataTypes.BLOOD_PRESSURE in requestedTypes)
        assertFalse(DataTypes.SLEEP_APNEA in requestedTypes)
        assertFalse(DataTypes.IRREGULAR_HEART_RHYTHM_NOTIFICATION in requestedTypes)
        assertFalse(DataTypes.USER_PROFILE in requestedTypes)
    }

    @Test
    fun virtualMetricShelvesPreservePhase3ContractAndExactAarFieldCounts() {
        val canonicalNames = SamsungHealthDataPilotConfig.ALLOWED_SHELVES.map { it.canonicalMetric }
        assertEquals(13, canonicalNames.toSet().size)

        val prefixes = SamsungHealthDataPilotConfig.ALLOWED_SHELVES.map { it.externalIdPrefix }
        assertEquals(13, prefixes.toSet().size)
        assertTrue(prefixes.all { it.startsWith("shds:") && it.endsWith(":") })

        // Aggregate-only types must be strictly STEPS and ACTIVITY_SUMMARY
        val aggOnlyKeys = SamsungHealthDataPilotConfig.ALLOWED_SHELVES
            .filter { it.isAggregateOnly }
            .map { it.dataTypeKey }
            .toSet()
        assertEquals(setOf("STEPS", "ACTIVITY_SUMMARY"), aggOnlyKeys)
        assertTrue(
            SamsungHealthDataPilotConfig.ALLOWED_SHELVES
                .filterNot { it.isAggregateOnly }
                .all { it.supportsReadChanges },
        )

        // Exact bytecode-verified official field counts
        assertEquals(12, SamsungHealthDataPilotConfig.shelfByKey("BODY_COMPOSITION")!!.officialFields.size)
        assertEquals(19, SamsungHealthDataPilotConfig.shelfByKey("NUTRITION")!!.officialFields.size)
        assertEquals(8, SamsungHealthDataPilotConfig.shelfByKey("BLOOD_GLUCOSE")!!.officialFields.size)
        assertEquals(3, SamsungHealthDataPilotConfig.shelfByKey("SLEEP")!!.officialFields.size)
        assertTrue(SamsungHealthDataPilotConfig.shelfByKey("SLEEP")!!.supportsAssociates)
        assertEquals(1, SamsungHealthDataPilotConfig.shelfByKey("ENERGY_SCORE")!!.officialFields.size)
        assertEquals(4, SamsungHealthDataPilotConfig.shelfByKey("ACTIVITY_SUMMARY")!!.aggregateOperations.size)
    }

    @Test
    fun metricStatusDistinguishesOkEmptyPermissionDeniedUnsupportedAndError() {
        assertEquals(
            SamsungHealthDataPilotConfig.MetricDiagnosticStatus.OK,
            SamsungHealthDataPilotConfig.classifyMetricStatus(
                supported = true,
                permissionGranted = true,
                hasError = false,
                recordCount = 3,
            ),
        )
        assertEquals(
            SamsungHealthDataPilotConfig.MetricDiagnosticStatus.EMPTY,
            SamsungHealthDataPilotConfig.classifyMetricStatus(
                supported = true,
                permissionGranted = true,
                hasError = false,
                recordCount = 0,
            ),
        )
        assertEquals(
            SamsungHealthDataPilotConfig.MetricDiagnosticStatus.PERMISSION_DENIED,
            SamsungHealthDataPilotConfig.classifyMetricStatus(
                supported = true,
                permissionGranted = false,
                hasError = false,
                recordCount = 0,
            ),
        )
        assertEquals(
            SamsungHealthDataPilotConfig.MetricDiagnosticStatus.UNSUPPORTED,
            SamsungHealthDataPilotConfig.classifyMetricStatus(
                supported = false,
                permissionGranted = false,
                hasError = false,
                recordCount = 0,
            ),
        )
        assertEquals(
            SamsungHealthDataPilotConfig.MetricDiagnosticStatus.ERROR,
            SamsungHealthDataPilotConfig.classifyMetricStatus(
                supported = true,
                permissionGranted = true,
                hasError = true,
                recordCount = 0,
            ),
        )
    }

    @Test
    fun sdkExceptionClassificationMapsSamsungErrorCodesAccurately() {
        val noPerm = SamsungHealthDataPilotSdkRegistry.classifyException(
            AuthorizationException(ErrorCode.ERR_NO_USER_PERMISSION, "missing permission"),
        )
        assertEquals(SamsungHealthDataPilotConfig.MetricDiagnosticStatus.PERMISSION_DENIED, noPerm.status)
        assertEquals("ERR_NO_USER_PERMISSION", noPerm.errorCodeName)

        val policyDenied = SamsungHealthDataPilotSdkRegistry.classifyException(
            AuthorizationException(ErrorCode.ERR_ACCESS_CONTROL, "policy denied"),
        )
        assertEquals(SamsungHealthDataPilotConfig.MetricDiagnosticStatus.ERROR, policyDenied.status)
        assertEquals("ERR_ACCESS_CONTROL", policyDenied.errorCodeName)

        val oldPlatform = SamsungHealthDataPilotSdkRegistry.classifyException(
            ResolvablePlatformException(ErrorCode.ERR_OLD_VERSION_PLATFORM, "upgrade shealth", true),
        )
        assertEquals(SamsungHealthDataPilotConfig.MetricDiagnosticStatus.UNSUPPORTED, oldPlatform.status)
        assertTrue(oldPlatform.hasResolution)

        val unsupportedOp = SamsungHealthDataPilotSdkRegistry.classifyException(
            InvalidRequestException(ErrorCode.ERR_UNSUPPORTED_OPERATION, "not supported"),
        )
        assertEquals(SamsungHealthDataPilotConfig.MetricDiagnosticStatus.UNSUPPORTED, unsupportedOp.status)

        val connFail = SamsungHealthDataPilotSdkRegistry.classifyException(
            PlatformInternalException(ErrorCode.ERR_CONNECTION_FAIL, "ipc disconnected"),
        )
        assertEquals(SamsungHealthDataPilotConfig.MetricDiagnosticStatus.ERROR, connFail.status)
        assertEquals("ERR_CONNECTION_FAIL", connFail.errorCodeName)
    }

    @Test
    fun samsungHealthVersionComparisonHandlesFourPartVersions() {
        assertTrue(SamsungHealthDataPilotConfig.isVersionAtLeast("6.30.2"))
        assertTrue(SamsungHealthDataPilotConfig.isVersionAtLeast("6.30.2.005"))
        assertTrue(SamsungHealthDataPilotConfig.isVersionAtLeast("6.31.0.001"))
        assertTrue(SamsungHealthDataPilotConfig.isVersionAtLeast("7.0.0"))
        assertFalse(SamsungHealthDataPilotConfig.isVersionAtLeast("6.30.1.999"))
        assertFalse(SamsungHealthDataPilotConfig.isVersionAtLeast("6.29.9"))
        assertFalse(SamsungHealthDataPilotConfig.isVersionAtLeast(""))
        assertFalse(SamsungHealthDataPilotConfig.isVersionAtLeast(null))
    }

    @Test
    fun cursorNeverAdvancesWithoutServerConfirmedDelivery() {
        val prev = 1_700_000_000_000L
        val candidate = 1_700_003_600_000L

        val unconfirmed = SamsungHealthDataPilotConfig.evaluateCursorAdvance(
            previousCursorUtcMs = prev,
            candidateCursorUtcMs = candidate,
            serverDeliveryConfirmed = false,
        )
        assertFalse(unconfirmed.advanced)
        assertEquals(prev, unconfirmed.nextCursorUtcMs)

        val confirmed = SamsungHealthDataPilotConfig.evaluateCursorAdvance(
            previousCursorUtcMs = prev,
            candidateCursorUtcMs = candidate,
            serverDeliveryConfirmed = true,
        )
        assertTrue(confirmed.advanced)
        assertEquals(candidate, confirmed.nextCursorUtcMs)

        val stale = SamsungHealthDataPilotConfig.evaluateCursorAdvance(
            previousCursorUtcMs = candidate,
            candidateCursorUtcMs = prev,
            serverDeliveryConfirmed = true,
        )
        assertFalse(stale.advanced)
        assertEquals(candidate, stale.nextCursorUtcMs)
    }

    @Test
    fun aggregateBucketDiffPreventsDoubleCountingAndFlagsUpdatesForReconcile() {
        val lastConfirmed = mapOf(
            "2026-12-07T08" to "steps:420",
            "2026-12-07T09" to "steps:1100",
        )
        val current = mapOf(
            "2026-12-07T08" to "steps:420",   // unchanged -> skip
            "2026-12-07T09" to "steps:1450",  // updated -> must reconcile
            "2026-12-07T10" to "steps:300",   // new -> insert without reconcile
        )

        val diff = SamsungHealthDataPilotConfig.diffAggregateBuckets(lastConfirmed, current)
        assertEquals(2, diff.size)

        val updated = diff.first { it.bucketKey == "2026-12-07T09" }
        assertTrue(updated.requiresReconcile)
        assertEquals("steps:1450", updated.fingerprint)

        val inserted = diff.first { it.bucketKey == "2026-12-07T10" }
        assertFalse(inserted.requiresReconcile)
        assertEquals("steps:300", inserted.fingerprint)
    }

    @Test
    fun phiRedactionHelpersNeverExposeRawIdentifiersOrFreeText() {
        val uid = "samsung-uid-secret-12345"
        val hashed = SamsungHealthDataPilotConfig.hashIdentifier(uid)
        assertEquals(16, hashed!!.length)
        assertNotEquals(uid, hashed)
        assertEquals(hashed, SamsungHealthDataPilotConfig.hashIdentifier(uid))
        assertNull(SamsungHealthDataPilotConfig.hashIdentifier("  "))

        val mealTitle = "Chicken salad with avocado"
        val redacted = SamsungHealthDataPilotConfig.redactFreeTextToPresence(mealTitle)
        assertFalse(redacted.contains("Chicken"))
        assertEquals("present(len=26)", redacted)
        assertEquals("absent", SamsungHealthDataPilotConfig.redactFreeTextToPresence(null))
    }
}
