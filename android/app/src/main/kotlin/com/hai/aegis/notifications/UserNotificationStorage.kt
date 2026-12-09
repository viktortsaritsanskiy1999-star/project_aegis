package com.hai.aegis.notifications

import android.content.Context
import android.content.SharedPreferences
import com.hai.aegis.health.HealthConnectKeystoreCipher
import org.json.JSONArray
import org.json.JSONObject

/**
 * NOTIF-01 — Zero-PHI persistent local state for user notifications on Android.
 *
 * Security & Privacy Invariants:
 * - Stores ONLY hashed patient identifiers and opaque notification/message/report IDs.
 * - NEVER stores medical text, chat messages, report summaries, or raw patient IDs.
 * - Strictly partitioned by `patientHash` and `cycleId`.
 */
object UserNotificationStorage {
    private const val PREFS_NAME = "aegis_user_notifications_v1"

    private const val KEY_ACTIVE_NOTIFS = "active_notifications_json"
    private const val KEY_DELIVERED_IDS = "delivered_notification_ids_json"
    private const val KEY_SEEN_CURATOR_IDS = "seen_curator_message_ids_json"
    private const val KEY_READ_WELLNESS_IDS = "read_wellness_report_ids_json"
    private const val KEY_PENDING_NAV_LINK = "pending_user_notif_nav_link_json"
    private const val KEY_LATEST_FCM_TOKEN = "latest_fcm_token"
    private const val KEY_REGISTERED_FCM_SIG = "registered_fcm_sig"
    private const val KEY_PENDING_ACK_IDS = "pending_ack_notification_ids_json"

    private const val MAX_DELIVERED_PER_PATIENT = 500
    private const val MAX_SEEN_PER_CYCLE = 500
    private const val MAX_PENDING_ACKS = 200

    private val lock = Any()

    // In-memory foreground visibility state for open-chat suppression
    @Volatile
    private var activityResumed: Boolean = false

    @Volatile
    private var visibleChatPatientHash: String? = null

    @Volatile
    private var visibleChatCycleId: String? = null

    @Volatile
    private var visibleChatId: String? = null

    private fun prefs(context: Context): SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    /**
     * Exact deterministic hash matching Backend `compute_notification_patient_hash`.
     */
    fun patientHash(patientId: String): String =
        HealthConnectKeystoreCipher.sha256Hex("aegis_notif_patient:${patientId.trim()}")

    fun setActivityResumed(resumed: Boolean) {
        activityResumed = resumed
    }

    fun setActiveVisibleChat(patientId: String?, cycleId: String?, chatId: String?) {
        val p = patientId?.trim().orEmpty()
        val c = cycleId?.trim().orEmpty()
        val ch = chatId?.trim().orEmpty()
        if (p.isEmpty() || c.isEmpty() || ch.isEmpty()) {
            visibleChatPatientHash = null
            visibleChatCycleId = null
            visibleChatId = null
            return
        }
        visibleChatPatientHash = patientHash(p)
        visibleChatCycleId = c
        visibleChatId = ch
    }

    fun isChatCurrentlyVisible(patientHash: String, cycleId: String, chatId: String): Boolean {
        if (!activityResumed) return false
        val cleanChat = chatId.trim()
        if (cleanChat.isEmpty()) return false
        return visibleChatPatientHash == patientHash &&
            visibleChatCycleId == cycleId.trim() &&
            visibleChatId == cleanChat
    }

    // ------------------------------------------------------------------
    // FCM Token Metadata
    // ------------------------------------------------------------------

    fun saveLatestFcmToken(context: Context, token: String) {
        val clean = token.trim()
        if (clean.isEmpty()) return
        synchronized(lock) {
            prefs(context).edit().putString(KEY_LATEST_FCM_TOKEN, clean).apply()
        }
    }

    fun getLatestFcmToken(context: Context): String? = synchronized(lock) {
        prefs(context).getString(KEY_LATEST_FCM_TOKEN, null)?.trim()?.takeIf { it.isNotEmpty() }
    }

    fun markTokenRegistered(context: Context, patientHash: String, token: String) {
        val sig = "$patientHash:${HealthConnectKeystoreCipher.sha256Hex(token.trim()).take(16)}"
        synchronized(lock) {
            prefs(context).edit().putString(KEY_REGISTERED_FCM_SIG, sig).apply()
        }
    }

    fun isTokenAlreadyRegistered(context: Context, patientHash: String, token: String): Boolean {
        val sig = "$patientHash:${HealthConnectKeystoreCipher.sha256Hex(token.trim()).take(16)}"
        return synchronized(lock) {
            prefs(context).getString(KEY_REGISTERED_FCM_SIG, null) == sig
        }
    }

    fun clearRegisteredTokenSignature(context: Context) {
        synchronized(lock) {
            prefs(context).edit().remove(KEY_REGISTERED_FCM_SIG).apply()
        }
    }

    // ------------------------------------------------------------------
    // Delivered Notification Dedup Registry (Per-Patient)
    // ------------------------------------------------------------------

    fun isNotificationDelivered(context: Context, patientHash: String, notificationId: String): Boolean {
        val cleanId = notificationId.trim()
        if (patientHash.isBlank() || cleanId.isEmpty()) return false
        synchronized(lock) {
            val root = readJsonObject(context, KEY_DELIVERED_IDS)
            val arr = root.optJSONArray(patientHash) ?: return false
            for (i in 0 until arr.length()) {
                if (arr.optString(i) == cleanId) return true
            }
            return false
        }
    }

    fun markNotificationDelivered(context: Context, patientHash: String, notificationId: String) {
        val cleanId = notificationId.trim()
        if (patientHash.isBlank() || cleanId.isEmpty()) return
        synchronized(lock) {
            val root = readJsonObject(context, KEY_DELIVERED_IDS)
            val list = readStringList(root.optJSONArray(patientHash))
            if (!list.contains(cleanId)) {
                list.add(cleanId)
                while (list.size > MAX_DELIVERED_PER_PATIENT) {
                    list.removeAt(0)
                }
                root.put(patientHash, JSONArray(list))
                writeJsonObject(context, KEY_DELIVERED_IDS, root)
            }
        }
    }

    // ------------------------------------------------------------------
    // Active Displayed Notifications Tracking (For Targeted Cancellation)
    // ------------------------------------------------------------------

    data class ActiveNotifRecord(
        val notificationId: String,
        val notificationType: String,
        val patientHash: String,
        val cycleId: String,
        val entityId: String,
        val chatId: String,
        val messageId: String,
        val reportId: String,
        val calendarWeek: Int?,
        val calendarDay: Int?,
        val tag: String,
        val notifIntId: Int,
    )

    fun saveActiveNotification(context: Context, record: ActiveNotifRecord) {
        synchronized(lock) {
            val root = readJsonObject(context, KEY_ACTIVE_NOTIFS)
            val obj = JSONObject().apply {
                put("notification_id", record.notificationId)
                put("notification_type", record.notificationType)
                put("patient_hash", record.patientHash)
                put("cycle_id", record.cycleId)
                put("entity_id", record.entityId)
                put("chat_id", record.chatId)
                put("message_id", record.messageId)
                put("report_id", record.reportId)
                if (record.calendarWeek != null) put("calendar_week", record.calendarWeek)
                if (record.calendarDay != null) put("calendar_day", record.calendarDay)
                put("tag", record.tag)
                put("notif_int_id", record.notifIntId)
            }
            root.put(record.notificationId, obj)
            writeJsonObject(context, KEY_ACTIVE_NOTIFS, root)
        }
    }

    fun listActiveNotifications(context: Context): List<ActiveNotifRecord> = synchronized(lock) {
        val root = readJsonObject(context, KEY_ACTIVE_NOTIFS)
        val out = mutableListOf<ActiveNotifRecord>()
        val keys = root.keys()
        while (keys.hasNext()) {
            val key = keys.next()
            val obj = root.optJSONObject(key) ?: continue
            val nid = obj.optString("notification_id", key).trim()
            val tag = obj.optString("tag", "").trim()
            val intId = obj.optInt("notif_int_id", -1)
            if (nid.isEmpty() || tag.isEmpty() || intId <= 0) continue
            out.add(
                ActiveNotifRecord(
                    notificationId = nid,
                    notificationType = obj.optString("notification_type", ""),
                    patientHash = obj.optString("patient_hash", ""),
                    cycleId = obj.optString("cycle_id", ""),
                    entityId = obj.optString("entity_id", ""),
                    chatId = obj.optString("chat_id", ""),
                    messageId = obj.optString("message_id", ""),
                    reportId = obj.optString("report_id", ""),
                    calendarWeek = if (obj.has("calendar_week")) obj.optInt("calendar_week") else null,
                    calendarDay = if (obj.has("calendar_day")) obj.optInt("calendar_day") else null,
                    tag = tag,
                    notifIntId = intId,
                )
            )
        }
        out
    }

    fun removeActiveNotifications(context: Context, notificationIds: Collection<String>) {
        if (notificationIds.isEmpty()) return
        synchronized(lock) {
            val root = readJsonObject(context, KEY_ACTIVE_NOTIFS)
            var changed = false
            for (nid in notificationIds) {
                if (root.has(nid)) {
                    root.remove(nid)
                    changed = true
                }
            }
            if (changed) {
                writeJsonObject(context, KEY_ACTIVE_NOTIFS, root)
            }
        }
    }

    fun clearAllActiveNotifications(context: Context): List<ActiveNotifRecord> = synchronized(lock) {
        val existing = listActiveNotifications(context)
        prefs(context).edit().remove(KEY_ACTIVE_NOTIFS).apply()
        existing
    }

    // ------------------------------------------------------------------
    // Seen Curator Messages & Read Wellness Reports (Synced from Vault / WellnessReadStateStore)
    // ------------------------------------------------------------------

    private fun cycleScopeKey(patientHash: String, cycleId: String): String =
        "${patientHash.trim()}|${cycleId.trim()}"

    fun recordSeenCuratorMessages(
        context: Context,
        patientHash: String,
        cycleId: String,
        messageIds: Collection<String>,
    ) {
        if (patientHash.isBlank() || cycleId.isBlank() || messageIds.isEmpty()) return
        synchronized(lock) {
            val scope = cycleScopeKey(patientHash, cycleId)
            val root = readJsonObject(context, KEY_SEEN_CURATOR_IDS)
            val list = readStringList(root.optJSONArray(scope))
            var changed = false
            for (raw in messageIds) {
                val id = raw.trim()
                if (id.isNotEmpty() && !list.contains(id)) {
                    list.add(id)
                    changed = true
                }
            }
            if (changed) {
                while (list.size > MAX_SEEN_PER_CYCLE) {
                    list.removeAt(0)
                }
                root.put(scope, JSONArray(list))
                writeJsonObject(context, KEY_SEEN_CURATOR_IDS, root)
            }
        }
    }

    fun isCuratorMessageSeen(
        context: Context,
        patientHash: String,
        cycleId: String,
        messageId: String,
    ): Boolean {
        val cleanId = messageId.trim()
        if (patientHash.isBlank() || cycleId.isBlank() || cleanId.isEmpty()) return false
        synchronized(lock) {
            val scope = cycleScopeKey(patientHash, cycleId)
            val root = readJsonObject(context, KEY_SEEN_CURATOR_IDS)
            val arr = root.optJSONArray(scope) ?: return false
            for (i in 0 until arr.length()) {
                if (arr.optString(i) == cleanId) return true
            }
            return false
        }
    }

    fun recordReadWellnessReports(
        context: Context,
        patientHash: String,
        cycleId: String,
        reportIds: Collection<String>,
    ) {
        if (patientHash.isBlank() || cycleId.isBlank() || reportIds.isEmpty()) return
        synchronized(lock) {
            val scope = cycleScopeKey(patientHash, cycleId)
            val root = readJsonObject(context, KEY_READ_WELLNESS_IDS)
            val list = readStringList(root.optJSONArray(scope))
            var changed = false
            for (raw in reportIds) {
                val id = raw.trim()
                if (id.isNotEmpty() && !list.contains(id)) {
                    list.add(id)
                    changed = true
                }
            }
            if (changed) {
                while (list.size > MAX_SEEN_PER_CYCLE) {
                    list.removeAt(0)
                }
                root.put(scope, JSONArray(list))
                writeJsonObject(context, KEY_READ_WELLNESS_IDS, root)
            }
        }
    }

    fun isWellnessReportRead(
        context: Context,
        patientHash: String,
        cycleId: String,
        reportId: String,
    ): Boolean {
        val cleanId = reportId.trim()
        if (patientHash.isBlank() || cycleId.isBlank() || cleanId.isEmpty()) return false
        synchronized(lock) {
            val scope = cycleScopeKey(patientHash, cycleId)
            val root = readJsonObject(context, KEY_READ_WELLNESS_IDS)
            val arr = root.optJSONArray(scope) ?: return false
            for (i in 0 until arr.length()) {
                if (arr.optString(i) == cleanId) return true
            }
            return false
        }
    }

    // ------------------------------------------------------------------
    // Pending Cold-Start Navigation Deep Link & Pending ACKs
    // ------------------------------------------------------------------

    fun savePendingNavLink(context: Context, payloadJson: String) {
        synchronized(lock) {
            prefs(context).edit().putString(KEY_PENDING_NAV_LINK, payloadJson).apply()
        }
    }

    fun consumePendingNavLink(context: Context): String? = synchronized(lock) {
        val p = prefs(context)
        val raw = p.getString(KEY_PENDING_NAV_LINK, null)
        if (raw != null) {
            p.edit().remove(KEY_PENDING_NAV_LINK).apply()
        }
        raw
    }

    fun enqueuePendingAckIds(context: Context, patientHash: String, notificationIds: Collection<String>) {
        if (patientHash.isBlank() || notificationIds.isEmpty()) return
        synchronized(lock) {
            val root = readJsonObject(context, KEY_PENDING_ACK_IDS)
            val list = readStringList(root.optJSONArray(patientHash))
            var changed = false
            for (raw in notificationIds) {
                val id = raw.trim()
                if (id.isNotEmpty() && !list.contains(id)) {
                    list.add(id)
                    changed = true
                }
            }
            if (changed) {
                while (list.size > MAX_PENDING_ACKS) {
                    list.removeAt(0)
                }
                root.put(patientHash, JSONArray(list))
                writeJsonObject(context, KEY_PENDING_ACK_IDS, root)
            }
        }
    }

    fun peekPendingAckIds(context: Context, patientHash: String): List<String> = synchronized(lock) {
        val root = readJsonObject(context, KEY_PENDING_ACK_IDS)
        readStringList(root.optJSONArray(patientHash))
    }

    fun removePendingAckIds(context: Context, patientHash: String, ackedIds: Collection<String>) {
        if (patientHash.isBlank() || ackedIds.isEmpty()) return
        synchronized(lock) {
            val root = readJsonObject(context, KEY_PENDING_ACK_IDS)
            val list = readStringList(root.optJSONArray(patientHash))
            if (list.removeAll(ackedIds.toSet())) {
                if (list.isEmpty()) {
                    root.remove(patientHash)
                } else {
                    root.put(patientHash, JSONArray(list))
                }
                writeJsonObject(context, KEY_PENDING_ACK_IDS, root)
            }
        }
    }

    fun clearSessionScopedTransientState(context: Context) {
        visibleChatPatientHash = null
        visibleChatCycleId = null
        visibleChatId = null
        synchronized(lock) {
            prefs(context).edit()
                .remove(KEY_PENDING_NAV_LINK)
                .remove(KEY_REGISTERED_FCM_SIG)
                .apply()
        }
    }

    private fun readJsonObject(context: Context, key: String): JSONObject {
        val raw = prefs(context).getString(key, null) ?: return JSONObject()
        return runCatching { JSONObject(raw) }.getOrDefault(JSONObject())
    }

    private fun writeJsonObject(context: Context, key: String, obj: JSONObject) {
        prefs(context).edit().putString(key, obj.toString()).apply()
    }

    private fun readStringList(arr: JSONArray?): MutableList<String> {
        val out = mutableListOf<String>()
        if (arr == null) return out
        for (i in 0 until arr.length()) {
            val s = arr.optString(i, "").trim()
            if (s.isNotEmpty()) out.add(s)
        }
        return out
    }
}
