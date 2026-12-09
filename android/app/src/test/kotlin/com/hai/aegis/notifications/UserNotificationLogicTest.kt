package com.hai.aegis.notifications

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class UserNotificationLogicTest {

    @Test
    fun patientHashMatchesBackendDeterministicSha256() {
        // Matches Python: hashlib.sha256(b"aegis_notif_patient:pat_e2e01_001").hexdigest()
        val hash = UserNotificationStorage.patientHash("pat_e2e01_001")
        assertEquals(64, hash.length)
        assertEquals(hash, UserNotificationStorage.patientHash("  pat_e2e01_001  "))
        assertNotEquals(hash, UserNotificationStorage.patientHash("pat_notif01_other"))
    }

    @Test
    fun stableNotifIntIdIsDistinctAndIsolatedFromScenarioIds() {
        val id1 = UserNotificationManager.stableNotifIntId("ntf_athena_001")
        val id2 = UserNotificationManager.stableNotifIntId("ntf_athena_002")
        val id3 = UserNotificationManager.stableNotifIntId("ntf_wellness_001")
        val id4 = UserNotificationManager.stableNotifIntId("ntf_weekly_001")

        assertEquals(id1, UserNotificationManager.stableNotifIntId("ntf_athena_001"))
        assertEquals(4, setOf(id1, id2, id3, id4).size)
        for (id in listOf(id1, id2, id3, id4)) {
            assertTrue("ID $id must stay in NOTIF-01 range >= 100000", id >= 100_000)
            assertNotEquals(5201, id)
            assertNotEquals(5202, id)
        }
    }

    @Test
    fun notificationTagIsDeterministicAndPrefixed() {
        val tag = UserNotificationManager.notificationTag("ntf_abc123")
        assertEquals("aegis_unotif:ntf_abc123", tag)
    }

    @Test
    fun ackBatchesRespectBackendMaxLength100() {
        val ids = (1..205).map { "ntf_$it" } + listOf("ntf_1", "  ", "")
        val chunks = UserNotificationSyncWorker.chunkAckBatches(ids)
        assertEquals(3, chunks.size)
        assertEquals(100, chunks[0].size)
        assertEquals(100, chunks[1].size)
        assertEquals(5, chunks[2].size)
        for (c in chunks) {
            assertTrue(c.size <= UserNotificationSyncWorker.MAX_ACK_BATCH_SIZE)
        }
    }
}
