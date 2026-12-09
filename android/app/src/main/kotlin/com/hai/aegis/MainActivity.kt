package com.hai.aegis

import android.content.ContentValues
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import com.hai.aegis.auth.NativeAuthCoordinator
import com.hai.aegis.health.HealthConnectBridge
import com.hai.aegis.notifications.UserNotificationBridge
import com.hai.aegis.notifications.UserNotificationManager
import com.hai.aegis.notifications.UserNotificationStorage
import com.hai.aegis.wear.WearDataLayerBridge
import com.hai.aegis.wear.WearRelayStorage
import io.flutter.embedding.android.FlutterFragmentActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream

class MainActivity : FlutterFragmentActivity() {
    companion object {
        private const val DOWNLOADS_CHANNEL = "com.hai.aegis/downloads"
    }

    private val healthConnectBridge: HealthConnectBridge by lazy {
        HealthConnectBridge(this)
    }

    private val wearDataLayerBridge: WearDataLayerBridge by lazy {
        WearDataLayerBridge(this)
    }

    private val userNotificationBridge: UserNotificationBridge by lazy {
        UserNotificationBridge(this)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        // P1-1: Register HealthConnectBridge & ActivityResultLauncher BEFORE super.onCreate()
        // because FlutterFragmentActivity.onCreate() may synchronously restore FlutterFragment
        // and invoke configureFlutterEngine() inside super.onCreate() on Activity recreation.
        healthConnectBridge.registerActivityResultLauncher()
        super.onCreate(savedInstanceState)
        handleIncomingDeepLinkIntent(intent, fromOnCreate = true)
    }

    override fun onResume() {
        super.onResume()
        WearDataLayerBridge.setForegroundResumed(true)
        UserNotificationStorage.setActivityResumed(true)
    }

    override fun onPause() {
        WearDataLayerBridge.setForegroundResumed(false)
        UserNotificationStorage.setActivityResumed(false)
        super.onPause()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIncomingDeepLinkIntent(intent, fromOnCreate = false)
    }

    private fun handleIncomingDeepLinkIntent(intent: Intent?, fromOnCreate: Boolean) {
        val data = intent?.data ?: return
        if (data.scheme != "aegis") return

        // NOTIF-01 user notification deep links (strictly allowlisted hosts & sanitized params)
        val rawSource = data.getQueryParameter("source")?.trim().orEmpty()
        val isUserNotifAthena = data.host == "athena" && data.path == "/chat" && rawSource == "user_notif"
        val isWellnessDaily = data.host == "wellness" && data.path == "/daily"
        val isDashboardUpdate = data.host == "dashboard"
        if (isUserNotifAthena || isWellnessDaily || isDashboardUpdate) {
            val idPattern = Regex("^[A-Za-z0-9_\\-]{3,128}$")
            fun safeId(raw: String?): String {
                val clean = raw?.trim().orEmpty()
                return if (idPattern.matches(clean)) clean else ""
            }
            val notifId = safeId(data.getQueryParameter("notification_id"))
            if (notifId.isNotEmpty()) {
                UserNotificationManager.cancelNotificationById(applicationContext, notifId)
            }
            val notifType = when {
                isUserNotifAthena -> UserNotificationManager.TYPE_ATHENA_MESSAGE
                isWellnessDaily -> UserNotificationManager.TYPE_WELLNESS_DAILY
                else -> UserNotificationManager.TYPE_WEEKLY_MEDICAL_UPDATE
            }
            val navPayload = JSONObject().apply {
                put("notification_type", notifType)
                put("notification_id", notifId)
                put("cycle_id", safeId(data.getQueryParameter("cycle_id")))
                put("chat_id", safeId(data.getQueryParameter("chat_id")))
                put("message_id", safeId(data.getQueryParameter("message_id")))
                put("report_id", safeId(data.getQueryParameter("report_id")))
                data.getQueryParameter("week")?.trim()?.toIntOrNull()?.let { put("calendar_week", it) }
                data.getQueryParameter("day")?.trim()?.toIntOrNull()?.let { put("calendar_day", it) }
                put("sprint_id", safeId(data.getQueryParameter("sprint_id")))
                data.getQueryParameter("sprint_number")?.trim()?.toIntOrNull()?.let { put("sprint_number", it) }
                put("source", rawSource.ifBlank { "user_notif" }.take(32))
            }.toString()

            val deliveredDirectly = if (fromOnCreate) {
                false
            } else {
                UserNotificationBridge.notifyOpenUserNotificationLink(navPayload)
            }
            if (!deliveredDirectly) {
                UserNotificationStorage.savePendingNavLink(applicationContext, navPayload)
            }
            return
        }

        // P1-7: Strictly validate scheme, host, AND exact path `/chat`; never trust external
        // `emergency_trigger` query param (authentic emergency state is always derived server-side).
        if (data.host != "athena" || data.path != "/chat") return
        val rawChatId = data.getQueryParameter("chat_id")?.trim().orEmpty()
        val rawEpisodeId = data.getQueryParameter("episode_id")?.trim().orEmpty()
        val rawRequestId = data.getQueryParameter("request_id")?.trim().orEmpty()
        val safeChatId = if (Regex("^[A-Za-z0-9_\\-]{3,128}$").matches(rawChatId)) rawChatId else ""
        val payload = JSONObject().apply {
            put("chat_id", safeChatId)
            put("episode_id", rawEpisodeId.take(64))
            put("request_id", rawRequestId.take(64))
            put("emergency_trigger", false)
            put("source", data.getQueryParameter("source").orEmpty().ifBlank { "deep_link" }.take(32))
        }.toString()
        // P1-7 / cold-start hardening: onCreate runs before Dart attaches its MethodCallHandler,
        // so always persist pending deep link on cold start; on warm start (onNewIntent), deliver
        // directly when Flutter bridge is attached to avoid duplicate CuratorChatScreen pushes.
        val deliveredDirectly = if (fromOnCreate) {
            false
        } else {
            WearDataLayerBridge.notifyOpenAthenaChatDeepLink(payload)
        }
        if (!deliveredDirectly) {
            WearRelayStorage.savePendingAthenaDeepLink(applicationContext, payload)
        }
    }

    override fun onDestroy() {
        NativeAuthCoordinator.detachChannel()
        healthConnectBridge.dispose()
        wearDataLayerBridge.dispose()
        userNotificationBridge.dispose()
        super.onDestroy()
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)

        NativeAuthCoordinator.attachChannel(
            this,
            MethodChannel(
                flutterEngine.dartExecutor.binaryMessenger,
                NativeAuthCoordinator.CHANNEL_NAME,
            ),
        )

        healthConnectBridge.attachChannel(
            MethodChannel(
                flutterEngine.dartExecutor.binaryMessenger,
                HealthConnectBridge.CHANNEL_NAME,
            ),
        )

        wearDataLayerBridge.attachChannel(
            MethodChannel(
                flutterEngine.dartExecutor.binaryMessenger,
                WearDataLayerBridge.CHANNEL_NAME,
            ),
        )

        userNotificationBridge.attachChannel(
            MethodChannel(
                flutterEngine.dartExecutor.binaryMessenger,
                UserNotificationBridge.CHANNEL_NAME,
            ),
        )

        MethodChannel(
            flutterEngine.dartExecutor.binaryMessenger,
            DOWNLOADS_CHANNEL,
        ).setMethodCallHandler { call, result ->
            if (call.method == "saveToDownloads") {
                val rawName = call.argument<String>("fileName") ?: "aegis_clinical_document.pdf"
                val mimeType = call.argument<String>("mimeType") ?: "application/pdf"
                val bytes = call.argument<ByteArray>("bytes")

                if (bytes == null || bytes.isEmpty()) {
                    result.error("EMPTY_BYTES", "Cannot save empty document.", null)
                    return@setMethodCallHandler
                }

                val safeName = sanitizeFileName(rawName)
                Thread {
                    try {
                        val saved = saveBytesToDownloads(safeName, mimeType, bytes)
                        runOnUiThread { result.success(saved) }
                    } catch (e: Exception) {
                        runOnUiThread {
                            result.error(
                                "DOWNLOAD_SAVE_ERROR",
                                e.message ?: "Failed to save file to Downloads.",
                                null,
                            )
                        }
                    }
                }.start()
            } else {
                result.notImplemented()
            }
        }
    }

    private fun sanitizeFileName(rawName: String): String {
        val cleaned = rawName
            .trim()
            .replace(Regex("[^a-zA-Z0-9._-]"), "_")
            .trimStart('.')
            .take(120)
        return if (cleaned.isEmpty() || cleaned == "." || cleaned == "..") {
            "aegis_clinical_document.pdf"
        } else {
            cleaned
        }
    }

    private fun saveBytesToDownloads(
        fileName: String,
        mimeType: String,
        bytes: ByteArray,
    ): Map<String, String> {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val resolver = applicationContext.contentResolver
            val relativeDir = "${Environment.DIRECTORY_DOWNLOADS}/AEGIS"
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, fileName)
                put(MediaStore.Downloads.MIME_TYPE, mimeType)
                put(MediaStore.Downloads.RELATIVE_PATH, relativeDir)
                put(MediaStore.Downloads.IS_PENDING, 1)
            }

            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: throw IllegalStateException("MediaStore rejected download entry.")

            try {
                resolver.openOutputStream(uri)?.use { out ->
                    out.write(bytes)
                    out.flush()
                } ?: throw IllegalStateException("Failed to open output stream for download.")

                val finalizeValues = ContentValues().apply {
                    put(MediaStore.Downloads.IS_PENDING, 0)
                }
                resolver.update(uri, finalizeValues, null, null)

                var actualDisplayName = fileName
                resolver.query(
                    uri,
                    arrayOf(MediaStore.Downloads.DISPLAY_NAME),
                    null,
                    null,
                    null,
                )?.use { cursor ->
                    if (cursor.moveToFirst()) {
                        val idx = cursor.getColumnIndex(MediaStore.Downloads.DISPLAY_NAME)
                        if (idx >= 0) {
                            val queried = cursor.getString(idx)
                            if (!queried.isNullOrBlank()) {
                                actualDisplayName = queried
                            }
                        }
                    }
                }

                return mapOf(
                    "uri" to uri.toString(),
                    "displayName" to actualDisplayName,
                    "location" to "Downloads/AEGIS/$actualDisplayName",
                )
            } catch (e: Exception) {
                try {
                    resolver.delete(uri, null, null)
                } catch (_: Exception) {
                }
                throw e
            }
        }

        // Fallback for Android < Q (API 24-28)
        val dir = applicationContext.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS)
            ?: applicationContext.filesDir
        if (!dir.exists()) {
            dir.mkdirs()
        }
        val target = File(dir, fileName)
        FileOutputStream(target).use { out ->
            out.write(bytes)
            out.flush()
        }
        return mapOf(
            "uri" to target.toURI().toString(),
            "displayName" to target.name,
            "location" to target.absolutePath,
        )
    }
}
