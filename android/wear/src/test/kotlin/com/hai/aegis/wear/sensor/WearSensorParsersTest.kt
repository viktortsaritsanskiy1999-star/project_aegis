package com.hai.aegis.wear.sensor

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WearSensorParsersTest {

    @Test
    fun classifyHeartRateStatus_mapsAllOfficialSamsungCodes() {
        assertEquals(SensorQualityLevel.VALID, WearSensorParsers.classifyHeartRateStatus(1).first)
        assertEquals(SensorQualityLevel.INITIALIZING, WearSensorParsers.classifyHeartRateStatus(0).first)
        assertEquals(SensorQualityLevel.WEAK_SIGNAL, WearSensorParsers.classifyHeartRateStatus(-2).first)
        assertEquals(SensorQualityLevel.OFF_BODY, WearSensorParsers.classifyHeartRateStatus(-3).first)
        assertEquals(SensorQualityLevel.WEAK_SIGNAL, WearSensorParsers.classifyHeartRateStatus(-8).first)
        assertEquals(SensorQualityLevel.WEAK_SIGNAL, WearSensorParsers.classifyHeartRateStatus(-10).first)
        assertEquals(SensorQualityLevel.SENSOR_CONFLICT, WearSensorParsers.classifyHeartRateStatus(-999).first)
        assertEquals(SensorQualityLevel.UNKNOWN, WearSensorParsers.classifyHeartRateStatus(-42).first)
    }

    @Test
    fun classifySpO2Status_mapsCodesAndTerminalState() {
        assertEquals(SensorQualityLevel.VALID, WearSensorParsers.classifySpO2Status(2).first)
        assertTrue(WearSensorParsers.isSpO2TerminalStatus(2))

        assertEquals(SensorQualityLevel.INITIALIZING, WearSensorParsers.classifySpO2Status(0).first)
        assertFalse(WearSensorParsers.isSpO2TerminalStatus(0))

        assertEquals(SensorQualityLevel.WEAK_SIGNAL, WearSensorParsers.classifySpO2Status(-4).first)
        assertTrue(WearSensorParsers.isSpO2TerminalStatus(-4))

        assertEquals(SensorQualityLevel.WEAK_SIGNAL, WearSensorParsers.classifySpO2Status(-5).first)
        assertTrue(WearSensorParsers.isSpO2TerminalStatus(-5))

        assertEquals(SensorQualityLevel.TIMEOUT, WearSensorParsers.classifySpO2Status(-6).first)
        assertTrue(WearSensorParsers.isSpO2TerminalStatus(-6))
    }

    @Test
    fun extractValidIbiValues_filtersInvalidStatusZeroAndOutOfRangeValues() {
        val ibiList = listOf(812, 0, 795, 120, 3200, 804)
        val statusList = listOf(0, 0, -1, 0, 0, 0)

        val valid = WearSensorParsers.extractValidIbiValues(ibiList, statusList)
        assertEquals(listOf(812, 804), valid)
    }

    @Test
    fun extractValidIbiValues_handlesMismatchedLengthsSafely() {
        assertEquals(
            listOf(800),
            WearSensorParsers.extractValidIbiValues(listOf(800, 820), listOf(0)),
        )
        assertEquals(
            emptyList<Int>(),
            WearSensorParsers.extractValidIbiValues(emptyList(), listOf(0, 0)),
        )
    }

    @Test
    fun computeDiagnosticRmssdMs_computesExactValueAndRequiresAtLeastTwoSamples() {
        assertNull(WearSensorParsers.computeDiagnosticRmssdMs(emptyList()))
        assertNull(WearSensorParsers.computeDiagnosticRmssdMs(listOf(800)))

        // Diffs: 820 - 800 = +20, 790 - 820 = -30 -> mean sq = (400 + 900) / 2 = 650 -> sqrt(650) = 25.495 -> 25.5
        val rmssd = WearSensorParsers.computeDiagnosticRmssdMs(listOf(800, 820, 790))
        assertEquals(25.5, rmssd!!, 0.001)
    }

    @Test
    fun selectPreferredTrackers_prefersSdk14ContinuousAndOnDemandWithFallbacks() {
        assertEquals(
            "HEART_RATE_CONTINUOUS",
            WearSensorParsers.selectPreferredHeartRateTracker(
                setOf("HEART_RATE", "HEART_RATE_CONTINUOUS", "SPO2_ON_DEMAND")
            ),
        )
        assertEquals(
            "HEART_RATE",
            WearSensorParsers.selectPreferredHeartRateTracker(setOf("HEART_RATE")),
        )
        assertNull(WearSensorParsers.selectPreferredHeartRateTracker(setOf("ACCELEROMETER_CONTINUOUS")))

        assertEquals(
            "SPO2_ON_DEMAND",
            WearSensorParsers.selectPreferredSpO2Tracker(setOf("SPO2", "SPO2_ON_DEMAND")),
        )
        assertEquals(
            "SPO2",
            WearSensorParsers.selectPreferredSpO2Tracker(setOf("SPO2")),
        )
        assertNull(WearSensorParsers.selectPreferredSpO2Tracker(setOf("HEART_RATE_CONTINUOUS")))
    }

    @Test
    fun requiredPermissions_switchesToGranularHealthPermissionsOnWearOs6Api36() {
        assertEquals(
            WearSensorParsers.PERMISSION_BODY_SENSORS,
            WearSensorParsers.requiredHeartRatePermission(35),
        )
        assertEquals(
            WearSensorParsers.PERMISSION_BODY_SENSORS,
            WearSensorParsers.requiredSpO2Permission(35),
        )
        assertEquals(
            listOf(WearSensorParsers.PERMISSION_BODY_SENSORS),
            WearSensorParsers.requiredPermissionsForApiLevel(35),
        )

        assertEquals(
            WearSensorParsers.PERMISSION_READ_HEART_RATE,
            WearSensorParsers.requiredHeartRatePermission(36),
        )
        assertEquals(
            WearSensorParsers.PERMISSION_READ_OXYGEN_SATURATION,
            WearSensorParsers.requiredSpO2Permission(36),
        )
        assertEquals(
            listOf(
                WearSensorParsers.PERMISSION_READ_HEART_RATE,
                WearSensorParsers.PERMISSION_READ_OXYGEN_SATURATION,
            ),
            WearSensorParsers.requiredPermissionsForApiLevel(36),
        )
    }
}
