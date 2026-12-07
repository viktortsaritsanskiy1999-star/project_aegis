package com.hai.aegis.wear.transport

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class WearHr03LiveBpmProtocolTest {

    @Test
    fun liveBpmCommands_parseAndValidateCleanlyWithoutCrossPatientLeakage() {
        assertEquals(WearCommandType.POLL_LIVE_BPM, WearCommandType.fromWire("POLL_LIVE_BPM"))
        assertEquals(WearCommandType.STOP_LIVE_BPM, WearCommandType.fromWire("STOP_LIVE_BPM"))

        val pollJson = JSONObject().apply {
            put("schema_version", 1)
            put("command_id", "cmd_live_poll_1")
            put("command_seq", 10L)
            put("command_type", "POLL_LIVE_BPM")
            put("patient_hash", "pat_hash_a")
            put("issued_at_utc_ms", 1_700_000_000_000L)
            put("expires_at_utc_ms", 1_700_000_030_000L)
            put("cadence_seconds", 60)
        }.toString()

        val cmd = WearCommand.fromJson(pollJson)!!
        assertEquals(WearCommandType.POLL_LIVE_BPM, cmd.commandType)

        assertEquals(
            CommandValidationStatus.ACCEPT,
            WearCommandGuard.evaluate(
                command = cmd,
                nowUtcMs = 1_700_000_005_000L,
                boundPatientHash = "pat_hash_a",
                lastAppliedSeq = 9L,
                processedCommandIds = emptySet(),
            ),
        )
        assertEquals(
            CommandValidationStatus.REJECT_PATIENT_MISMATCH,
            WearCommandGuard.evaluate(
                command = cmd,
                nowUtcMs = 1_700_000_005_000L,
                boundPatientHash = "pat_hash_other",
                lastAppliedSeq = 0L,
                processedCommandIds = emptySet(),
            ),
        )
    }

    @Test
    fun liveBpmPayload_roundTripsValidAndSignalLostStatesWithNullSanitization() {
        val valid = WearLiveBpmPayload(
            patientHash = "pat_hash_a",
            bpm = 132,
            measuredAtUtcMs = 1_700_000_001_000L,
            valid = true,
            statusCode = 1,
            activeSessionId = "ws_live_01",
            watchScreenInteractive = false,
            emittedAtUtcMs = 1_700_000_001_200L,
        )
        val parsedValid = WearLiveBpmPayload.fromJson(valid.toJson().toString())!!
        assertEquals(valid, parsedValid)
        assertTrue(parsedValid.valid)
        assertEquals(132, parsedValid.bpm)
        assertEquals("ws_live_01", parsedValid.activeSessionId)

        val signalLost = WearLiveBpmPayload(
            patientHash = "pat_hash_a",
            bpm = null,
            measuredAtUtcMs = null,
            valid = false,
            statusCode = -3,
            activeSessionId = "null",
            watchScreenInteractive = false,
            emittedAtUtcMs = 1_700_000_010_000L,
            reason = "no_fresh_valid_bpm",
        )
        val wireJson = signalLost.toJson()
        assertFalse(wireJson.has("active_session_id"))
        assertFalse(wireJson.has("bpm"))
        val parsedLost = WearLiveBpmPayload.fromJson(wireJson.toString())!!
        assertFalse(parsedLost.valid)
        assertNull(parsedLost.bpm)
        assertNull(parsedLost.activeSessionId)
        assertEquals("no_fresh_valid_bpm", parsedLost.reason)
    }
}
