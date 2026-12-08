package com.hai.aegis.auth

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.hai.aegis.health.HealthMetricsCursorStore
import com.hai.aegis.wear.PhoneDirectiveSyncWorker
import com.hai.aegis.wear.PhoneNotificationManager
import com.hai.aegis.wear.PhoneWatchFlushScheduler
import com.hai.aegis.wear.WearDataLayerBridge
import com.hai.aegis.wear.WearDataLayerClient
import com.hai.aegis.wear.WearRelayKeystoreCipher
import com.hai.aegis.wear.WearRelayStorage
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlin.coroutines.AbstractCoroutineContextElement
import kotlin.coroutines.CoroutineContext
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.nio.charset.StandardCharsets

/**
 * Single authoritative Android-side JWT refresh coordinator bridging:
 * - Flutter `AuthSessionManager` (via MethodChannel `com.hai.aegis/auth_coordinator`)
 * - All native background workers (`WearBackgroundUploadWorker`, `PhoneDirectiveSyncWorker`,
 *   `PhoneScenarioCoordinator`, `HealthMetricsSyncWorker` / `HealthMetricsBackendUploader`).
 *
 * Stores encrypted token pair + monotonic version + persistent pre-dispatch guard in
 * hardware-backed Keystore AES-256-GCM SharedPreferences using synchronous `.commit()`.
 * NEVER sends refresh_token to Watch and NEVER logs raw tokens.
 */
object NativeAuthCoordinator {
    const val CHANNEL_NAME = "com.hai.aegis/auth_coordinator"
    private const val TAG = "AegisNativeAuth"
    private const val PREFS_NAME = "aegis_native_auth_state_v1"
    private const val KEY_STATE_ENC = "auth_state_enc_v1"
    private const val AAD_AUTH_STATE = "aegis_native_auth:state_v1"
    private const val CONNECT_TIMEOUT_MS = 10_000
    private const val READ_TIMEOUT_MS = 15_000

    private val engineLock = Any()

    @Volatile
    private var engineInstance: NativeAuthRefreshEngine? = null

    @Volatile
    private var activeChannel: MethodChannel? = null

    private val channelScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val mainHandler = Handler(Looper.getMainLooper())

    private fun getEngine(context: Context): NativeAuthRefreshEngine {
        val existing = engineInstance
        if (existing != null) return existing
        return synchronized(engineLock) {
            engineInstance ?: buildEngine(context.applicationContext).also { engineInstance = it }
        }
    }

    private class RevocationCallerDirectiveWorkName(
        val uniqueWorkName: String,
    ) : AbstractCoroutineContextElement(Key) {
        companion object Key : CoroutineContext.Key<RevocationCallerDirectiveWorkName>
    }

    private fun buildEngine(appContext: Context): NativeAuthRefreshEngine {
        val store = AndroidKeystoreAuthStateStore(appContext)
        val transport = HttpUrlConnectionAuthRefreshTransport(
            connectTimeoutMs = CONNECT_TIMEOUT_MS,
            readTimeoutMs = READ_TIMEOUT_MS,
            logger = { msg -> Log.w(TAG, msg) },
        )
        return NativeAuthRefreshEngine(
            store = store,
            transport = transport,
            isNetworkAvailableProvider = { apiBaseUrl -> isNetworkConnected(appContext, apiBaseUrl) },
            onSessionRotated = { rotated ->
                // Propagate rotated access token atomically into native relay & HR-04 stores
                // (strictly same-patient, isolated runCatching so one Keystore hiccup never aborts the rest).
                runCatching {
                    WearRelayStorage.updateAccessTokenForSameSession(
                        context = appContext,
                        expectedPatientId = rotated.patientId,
                        newAccessToken = rotated.accessToken,
                    )
                }.onFailure { Log.w(TAG, "WearRelayStorage access token update failed: ${it.javaClass.simpleName}") }
                runCatching {
                    HealthMetricsCursorStore.updateAccessTokenForSameSession(
                        context = appContext,
                        expectedPatientId = rotated.patientId,
                        newAccessToken = rotated.accessToken,
                    )
                }.onFailure { Log.w(TAG, "HealthMetricsCursorStore access token update failed: ${it.javaClass.simpleName}") }
                Log.i(
                    TAG,
                    "Native JWT rotated cleanly (version=${rotated.stateVersion}, gen=${rotated.sessionGeneration})",
                )
                pushSessionUpdateToFlutter(rotated)
            },
            onSessionRevoked = { revoked, reason ->
                Log.w(
                    TAG,
                    "Confirmed session revocation in native refresh (reason=$reason, version=${revoked.stateVersion})",
                )
                // A-6 / R-A6a (#1): Clear stale access tokens from native relay & HR-04 stores while
                // preserving isolated queued telemetry, deliver STOP_HR_MONITORING synchronously BEFORE
                // cancelling WorkManager jobs, and never self-cancel an invoking PhoneDirectiveSyncWorker!
                runCatching {
                    WearRelayStorage.clearAccessTokenForSameSession(appContext, revoked.patientId)
                }
                runCatching {
                    HealthMetricsCursorStore.clearAccessTokenForSameSession(appContext, revoked.patientId)
                }
                runCatching { PhoneWatchFlushScheduler.cancelSchedule(appContext) }
                runCatching { PhoneNotificationManager.dismissAllScenarioNotifications(appContext) }
                withContext(NonCancellable) {
                    withTimeoutOrNull(8_000L) {
                        runCatching {
                            WearDataLayerClient.sendCommand(appContext, "STOP_HR_MONITORING", ttlSeconds = 600)
                        }
                    }
                }
                val callerDirectiveWork = currentCoroutineContext()[RevocationCallerDirectiveWorkName]?.uniqueWorkName
                runCatching { PhoneDirectiveSyncWorker.cancelAllExcept(appContext, callerDirectiveWork) }
                pushSessionUpdateToFlutter(revoked)
                WearDataLayerBridge.notifyRelayAuthRefreshNeeded()
            },
        )
    }

    fun attachChannel(context: Context, methodChannel: MethodChannel) {
        val appCtx = context.applicationContext
        activeChannel = methodChannel
        methodChannel.setMethodCallHandler { call, result ->
            handleMethodCall(appCtx, call, result)
        }
    }

    fun detachChannel() {
        activeChannel?.setMethodCallHandler(null)
        activeChannel = null
    }

    private fun handleMethodCall(appCtx: Context, call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "readAuthoritativeSession" -> {
                channelScope.launch {
                    val state = getEngine(appCtx).readAuthoritativeState()
                    mainHandler.post { result.success(state?.toFlutterMap()) }
                }
            }
            "syncSession" -> {
                val patientId = call.argument<String>("patientId")?.trim().orEmpty()
                val deviceId = call.argument<String>("deviceId")?.trim().orEmpty()
                val apiBaseUrl = call.argument<String>("apiBaseUrl")?.trim().orEmpty()
                val accessToken = call.argument<String>("accessToken")?.trim().orEmpty()
                val refreshToken = call.argument<String>("refreshToken")?.trim().orEmpty()
                val expiresAtUtcMs = (call.argument<Number>("expiresAtUtcMs"))?.toLong() ?: 0L
                val refreshExpiresAtUtcMs = (call.argument<Number>("refreshExpiresAtUtcMs"))?.toLong() ?: 0L
                val scope = call.argument<String>("scope")?.trim().orEmpty()
                val stateVersion = (call.argument<Number>("stateVersion"))?.toLong() ?: 0L
                val isExplicitFreshLogin = call.argument<Boolean>("isExplicitFreshLogin") ?: false

                channelScope.launch {
                    val authoritative = getEngine(appCtx).syncSessionFromFlutter(
                        patientId = patientId,
                        deviceId = deviceId,
                        apiBaseUrl = apiBaseUrl,
                        accessToken = accessToken,
                        refreshToken = refreshToken,
                        expiresAtUtcMs = expiresAtUtcMs,
                        refreshExpiresAtUtcMs = refreshExpiresAtUtcMs,
                        scope = scope,
                        incomingStateVersion = stateVersion,
                        isExplicitFreshLogin = isExplicitFreshLogin,
                    )
                    mainHandler.post { result.success(authoritative?.toFlutterMap()) }
                }
            }
            "refreshTokensSingleFlight" -> {
                val expectedPatientId = call.argument<String>("expectedPatientId")?.trim()
                val expectedDeviceId = call.argument<String>("expectedDeviceId")?.trim()
                val forceRefresh = call.argument<Boolean>("forceRefresh") ?: true
                val failedAccessToken = call.argument<String>("failedAccessToken")?.trim()

                channelScope.launch {
                    val resolution = getEngine(appCtx).getValidAccessToken(
                        expectedPatientId = expectedPatientId,
                        expectedDeviceId = expectedDeviceId,
                        forceRefresh = forceRefresh,
                        failedAccessToken = failedAccessToken,
                    )
                    val payload: Map<String, Any?> = when (resolution) {
                        is NativeTokenResolution.Ready -> mapOf(
                            "outcome" to "ready",
                            "wasRefreshed" to resolution.wasRefreshed,
                            "session" to resolution.state.toFlutterMap(),
                        )
                        is NativeTokenResolution.TransientUnavailable -> mapOf(
                            "outcome" to "transient_unavailable",
                            "reason" to resolution.reason,
                            "retryAfterSeconds" to resolution.retryAfterSeconds,
                        )
                        is NativeTokenResolution.SessionRevoked -> mapOf(
                            "outcome" to "session_revoked",
                            "reason" to resolution.reason,
                            "httpCode" to resolution.httpCode,
                        )
                        is NativeTokenResolution.ReauthRequired -> mapOf(
                            "outcome" to "reauth_required",
                            "reason" to resolution.reason,
                            "indeterminate" to resolution.indeterminate,
                            "retryAfterSeconds" to resolution.retryAfterSeconds,
                        )
                        is NativeTokenResolution.SessionChanged -> mapOf(
                            "outcome" to "session_changed",
                            "reason" to resolution.reason,
                        )
                    }
                    mainHandler.post { result.success(payload) }
                }
            }
            "clearSession" -> {
                channelScope.launch {
                    getEngine(appCtx).clearSession()
                    mainHandler.post { result.success(true) }
                }
            }
            else -> result.notImplemented()
        }
    }

    private fun pushSessionUpdateToFlutter(state: NativeAuthSessionState) {
        val ch = activeChannel ?: return
        mainHandler.post {
            runCatching {
                ch.invokeMethod("onNativeAuthSessionUpdated", state.toFlutterMap())
            }
        }
    }

    /**
     * Resolves the best valid access token for a native background worker.
     * Falls back cleanly to [fallbackAccessToken] ONLY if no native refresh session was ever
     * synced (e.g. legacy pre-TECH-01A relay state), while enforcing strict single-flight refresh
     * whenever the authoritative native auth store has credentials.
     */
    suspend fun resolveAccessTokenForWorker(
        context: Context,
        expectedPatientId: String,
        fallbackAccessToken: String,
        forceRefresh: Boolean = false,
        failedAccessToken: String? = null,
        excludeDirectiveWorkName: String? = null,
    ): NativeTokenResolution {
        val appCtx = context.applicationContext
        val engine = getEngine(appCtx)
        val current = engine.readAuthoritativeState()
        if (current == null) {
            // Fallback for legacy pre-sync sessions where only accessToken exists in relay store
            if (!forceRefresh && fallbackAccessToken.isNotBlank()) {
                return NativeTokenResolution.Ready(
                    state = NativeAuthSessionState(
                        patientId = expectedPatientId,
                        deviceId = "legacy_relay",
                        apiBaseUrl = "",
                        accessToken = fallbackAccessToken,
                        refreshToken = "",
                        expiresAtUtcMs = Long.MAX_VALUE,
                        refreshExpiresAtUtcMs = Long.MAX_VALUE,
                        scope = "",
                    ),
                    wasRefreshed = false,
                )
            }
            return NativeTokenResolution.ReauthRequired("no_native_refresh_credentials", indeterminate = false)
        }
        val cleanExclude = excludeDirectiveWorkName?.trim()?.takeIf { it.isNotEmpty() }
        return if (cleanExclude != null) {
            withContext(RevocationCallerDirectiveWorkName(cleanExclude)) {
                engine.getValidAccessToken(
                    expectedPatientId = expectedPatientId,
                    forceRefresh = forceRefresh,
                    failedAccessToken = failedAccessToken,
                )
            }
        } else {
            engine.getValidAccessToken(
                expectedPatientId = expectedPatientId,
                forceRefresh = forceRefresh,
                failedAccessToken = failedAccessToken,
            )
        }
    }

    suspend fun markConfirmedSessionRevoked(
        context: Context,
        expectedPatientId: String?,
        reason: String,
        excludeDirectiveWorkName: String? = null,
    ) {
        val engine = getEngine(context.applicationContext)
        val cleanExclude = excludeDirectiveWorkName?.trim()?.takeIf { it.isNotEmpty() }
        if (cleanExclude != null) {
            withContext(RevocationCallerDirectiveWorkName(cleanExclude)) {
                engine.markConfirmedSessionRevoked(
                    expectedPatientId = expectedPatientId,
                    reason = reason,
                )
            }
        } else {
            engine.markConfirmedSessionRevoked(
                expectedPatientId = expectedPatientId,
                reason = reason,
            )
        }
    }

    suspend fun isConfirmedSessionRevoked(context: Context): Boolean {
        val state = getEngine(context.applicationContext).readAuthoritativeState()
        return state != null && state.reauthRequired && state.reauthReason == "session_revoked"
    }

    suspend fun clearSession(context: Context) {
        getEngine(context.applicationContext).clearSession()
    }

    private fun isNetworkConnected(context: Context, apiBaseUrl: String): Boolean {
        return try {
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
                ?: return true
            val active = cm.activeNetwork ?: return false
            val caps = cm.getNetworkCapabilities(active) ?: return false
            if (!caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)) {
                return false
            }
            // A-2: Do NOT block working LAN/local test backend when public internet is absent,
            // while still rejecting public-host captive portals before dispatching a refresh token.
            if (!isLocalOrPrivateBackendHost(apiBaseUrl) &&
                caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_CAPTIVE_PORTAL)
            ) {
                return false
            }
            true
        } catch (_: SecurityException) {
            true
        } catch (_: Throwable) {
            true
        }
    }

    private class AndroidKeystoreAuthStateStore(
        private val appContext: Context,
    ) : NativeAuthStateStore {
        private val prefsLock = Any()

        private fun prefs() = appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

        override fun readState(): NativeAuthSessionState? = synchronized(prefsLock) {
            val enc = prefs().getString(KEY_STATE_ENC, null) ?: return@synchronized null
            val plain = WearRelayKeystoreCipher.decrypt(enc, aad = AAD_AUTH_STATE)
            if (plain == null) {
                // Fail-closed: encrypted auth record exists on disk (may hold in-flight guard/revocation)
                // but Keystore could not decrypt -> never pretend the store is empty!
                Log.w(TAG, "Keystore failed to decrypt existing native auth state (fail-closed)")
                return@synchronized NativeAuthSessionState(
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
            }
            runCatching { NativeAuthSessionState.fromJson(JSONObject(plain)) }.getOrNull()
        }

        override fun writeStateAtomic(state: NativeAuthSessionState): Boolean = synchronized(prefsLock) {
            return@synchronized try {
                val enc = WearRelayKeystoreCipher.encrypt(state.toJson().toString(), aad = AAD_AUTH_STATE)
                // Synchronous commit() ensures persistent pre-dispatch guard hits disk BEFORE HTTP dispatch.
                prefs().edit().putString(KEY_STATE_ENC, enc).commit()
            } catch (t: Throwable) {
                Log.w(TAG, "Failed to persist encrypted native auth state: ${t.javaClass.simpleName}")
                false
            }
        }

        override fun clearState(): Boolean = synchronized(prefsLock) {
            runCatching { prefs().edit().clear().commit() }.getOrDefault(false)
        }
    }
}
