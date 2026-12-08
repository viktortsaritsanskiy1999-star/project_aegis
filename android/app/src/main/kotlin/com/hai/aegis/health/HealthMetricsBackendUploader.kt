package com.hai.aegis.health

import android.util.Log
import com.hai.aegis.auth.BackendAuthErrorKind
import com.hai.aegis.auth.NativeAuthErrorClassifier
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL

/**
 * HR-04 Phase 3 — Direct Native Background Backend Uploader for accumulated Health Metrics.
 *
 * Posts atomic batches to `POST /api/v1/vitals/batch` with `replace_existing_external_ids = true`
 * and `deleted_record_ids`, enabling zero-gap updates/deletions without opening Flutter.
 * Handles 401/403 (auth pause without advancing cursors), 422 (NEO cycle boundary bisection
 * salvage so valid records still commit), and 5xx/network errors (safe retry without advancing cursors).
 */
object HealthMetricsBackendUploader {
    private const val TAG = "AegisHealthMetricsUp"
    private const val CONNECT_TIMEOUT_MS = 10_000
    private const val READ_TIMEOUT_MS = 25_000

    enum class UploadOutcome {
        CONFIRMED,
        AUTH_ERROR,
        FORBIDDEN_OPERATION,
        RETRYABLE_ERROR,
        PERMANENT_CLIENT_ERROR,
    }

    data class BatchUploadResult(
        val outcome: UploadOutcome,
        val httpStatus: Int,
        val recordedCount: Int = 0,
        val deduplicatedCount: Int = 0,
        val replacedCount: Int = 0,
        val softDeletedCount: Int = 0,
        val skippedBoundaryItems: Int = 0,
        val errorSummary: String? = null,
        val isConfirmedRevocation: Boolean = false,
    )

    fun uploadAtomicBatch(
        session: HealthMetricsCursorStore.SessionBinding,
        measurements: List<JSONObject>,
        deletedRecordIds: List<String> = emptyList(),
        replaceExistingExternalIds: Boolean = true,
        refreshAccessToken: ((failedToken: String) -> String?)? = null,
    ): BatchUploadResult {
        if (measurements.isEmpty() && deletedRecordIds.isEmpty()) {
            return BatchUploadResult(outcome = UploadOutcome.CONFIRMED, httpStatus = 200)
        }

        var activeSession = session
        var totalRecorded = 0
        var totalDedup = 0
        var totalReplaced = 0
        var totalDeleted = 0
        var totalSkippedBoundary = 0

        // Split measurements into bounded chunks (<= 150 items); attach deletedRecordIds to first chunk
        val chunks = if (measurements.isEmpty()) {
            listOf(emptyList())
        } else {
            measurements.chunked(HealthMetricsSyncConfig.MAX_HTTP_CHUNK_ITEMS)
        }

        for ((idx, chunk) in chunks.withIndex()) {
            val chunkDeletes = if (idx == 0) deletedRecordIds else emptyList()
            val res = postSingleChunkWithSalvage(
                session = activeSession,
                chunk = chunk,
                deletedIds = chunkDeletes,
                replaceExisting = replaceExistingExternalIds,
                refreshAccessToken = refreshAccessToken,
                onSessionUpdated = { activeSession = it },
            )
            totalRecorded += res.recordedCount
            totalDedup += res.deduplicatedCount
            totalReplaced += res.replacedCount
            totalDeleted += res.softDeletedCount
            totalSkippedBoundary += res.skippedBoundaryItems

            if (res.outcome != UploadOutcome.CONFIRMED) {
                return res.copy(
                    recordedCount = totalRecorded,
                    deduplicatedCount = totalDedup,
                    replacedCount = totalReplaced,
                    softDeletedCount = totalDeleted,
                    skippedBoundaryItems = totalSkippedBoundary,
                )
            }
        }

        return BatchUploadResult(
            outcome = UploadOutcome.CONFIRMED,
            httpStatus = 201,
            recordedCount = totalRecorded,
            deduplicatedCount = totalDedup,
            replacedCount = totalReplaced,
            softDeletedCount = totalDeleted,
            skippedBoundaryItems = totalSkippedBoundary,
        )
    }

    internal fun postSingleChunkWithSalvage(
        session: HealthMetricsCursorStore.SessionBinding,
        chunk: List<JSONObject>,
        deletedIds: List<String>,
        replaceExisting: Boolean,
        refreshAccessToken: ((failedToken: String) -> String?)? = null,
        onSessionUpdated: ((HealthMetricsCursorStore.SessionBinding) -> Unit)? = null,
        postExecutor: (HealthMetricsCursorStore.SessionBinding, List<JSONObject>, List<String>, Boolean) -> BatchUploadResult = ::executeBatchPost,
    ): BatchUploadResult {
        var currentSession = session
        var raw = postExecutor(currentSession, chunk, deletedIds, replaceExisting)
        if (raw.outcome == UploadOutcome.AUTH_ERROR &&
            raw.httpStatus == 401 &&
            !raw.isConfirmedRevocation &&
            refreshAccessToken != null
        ) {
            val rotated = refreshAccessToken(currentSession.accessToken)
            if (!rotated.isNullOrBlank() && rotated != currentSession.accessToken) {
                currentSession = currentSession.copy(accessToken = rotated)
                onSessionUpdated?.invoke(currentSession)
                raw = postExecutor(currentSession, chunk, deletedIds, replaceExisting)
                if (raw.outcome == UploadOutcome.AUTH_ERROR && raw.httpStatus == 401) {
                    raw = raw.copy(isConfirmedRevocation = true)
                }
            }
        }
        if (raw.outcome == UploadOutcome.CONFIRMED) return raw

        if (raw.httpStatus == 422 || raw.httpStatus == 400) {
            // HIGH-1 fix: Never silently drop or lose `deletedIds` when a mixed batch gets 422/400.
            // First commit `deletedIds` cleanly via a delete-only batch; ONLY if that succeeds,
            // bisect `chunk` with empty `deletedIds` (and never convert child failures into CONFIRMED).
            var baseSoftDeleted = 0
            if (deletedIds.isNotEmpty() && chunk.isNotEmpty()) {
                val delRes = postSingleChunkWithSalvage(
                    session = currentSession,
                    chunk = emptyList(),
                    deletedIds = deletedIds,
                    replaceExisting = replaceExisting,
                    postExecutor = postExecutor,
                    refreshAccessToken = refreshAccessToken,
                    onSessionUpdated = {
                        currentSession = it
                        onSessionUpdated?.invoke(it)
                    },
                )
                if (delRes.outcome != UploadOutcome.CONFIRMED) {
                    return delRes
                }
                baseSoftDeleted = delRes.softDeletedCount
                val chunkRes = postSingleChunkWithSalvage(
                    session = currentSession,
                    chunk = chunk,
                    deletedIds = emptyList(),
                    replaceExisting = replaceExisting,
                    postExecutor = postExecutor,
                    refreshAccessToken = refreshAccessToken,
                    onSessionUpdated = {
                        currentSession = it
                        onSessionUpdated?.invoke(it)
                    },
                )
                return chunkRes.copy(softDeletedCount = baseSoftDeleted + chunkRes.softDeletedCount)
            }

            if (chunk.size > 1) {
                val mid = chunk.size / 2
                val left = postSingleChunkWithSalvage(
                    session = currentSession,
                    chunk = chunk.subList(0, mid),
                    deletedIds = emptyList(),
                    replaceExisting = replaceExisting,
                    postExecutor = postExecutor,
                    refreshAccessToken = refreshAccessToken,
                    onSessionUpdated = {
                        currentSession = it
                        onSessionUpdated?.invoke(it)
                    },
                )
                if (left.outcome != UploadOutcome.CONFIRMED) {
                    return left
                }
                val right = postSingleChunkWithSalvage(
                    session = currentSession,
                    chunk = chunk.subList(mid, chunk.size),
                    deletedIds = emptyList(),
                    replaceExisting = replaceExisting,
                    postExecutor = postExecutor,
                    refreshAccessToken = refreshAccessToken,
                    onSessionUpdated = {
                        currentSession = it
                        onSessionUpdated?.invoke(it)
                    },
                )
                if (right.outcome != UploadOutcome.CONFIRMED) {
                    return right.copy(
                        recordedCount = left.recordedCount + right.recordedCount,
                        deduplicatedCount = left.deduplicatedCount + right.deduplicatedCount,
                        replacedCount = left.replacedCount + right.replacedCount,
                        softDeletedCount = left.softDeletedCount + right.softDeletedCount,
                        skippedBoundaryItems = left.skippedBoundaryItems + right.skippedBoundaryItems,
                    )
                }
                return BatchUploadResult(
                    outcome = UploadOutcome.CONFIRMED,
                    httpStatus = 200,
                    recordedCount = left.recordedCount + right.recordedCount,
                    deduplicatedCount = left.deduplicatedCount + right.deduplicatedCount,
                    replacedCount = left.replacedCount + right.replacedCount,
                    softDeletedCount = left.softDeletedCount + right.softDeletedCount,
                    skippedBoundaryItems = left.skippedBoundaryItems + right.skippedBoundaryItems,
                )
            }

            if (chunk.size == 1 && deletedIds.isEmpty()) {
                // Single invalid/pre-cycle-boundary item isolated and skipped without blocking cursor progress
                runCatching { Log.w(TAG, "Skipped single rejected item (HTTP ${raw.httpStatus}): ${raw.errorSummary}") }
                return BatchUploadResult(
                    outcome = UploadOutcome.CONFIRMED,
                    httpStatus = raw.httpStatus,
                    skippedBoundaryItems = 1,
                )
            }
        }

        return raw
    }

    private fun executeBatchPost(
        session: HealthMetricsCursorStore.SessionBinding,
        measurements: List<JSONObject>,
        deletedIds: List<String>,
        replaceExisting: Boolean,
    ): BatchUploadResult {
        val urlStr = "${session.apiBaseUrl}/api/v1/vitals/batch"
        var conn: HttpURLConnection? = null
        return try {
            val payload = JSONObject().apply {
                put("cycle_id", session.cycleId)
                put("as_historical", false)
                put("replace_existing_external_ids", replaceExisting)
                if (deletedIds.isNotEmpty()) {
                    put("deleted_record_ids", JSONArray(deletedIds))
                }
                put("measurements", JSONArray().apply {
                    measurements.forEach { put(it) }
                })
            }

            conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = CONNECT_TIMEOUT_MS
                readTimeout = READ_TIMEOUT_MS
                doOutput = true
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Accept", "application/json")
                setRequestProperty("Authorization", "Bearer ${session.accessToken}")
            }

            OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { writer ->
                writer.write(payload.toString())
                writer.flush()
            }

            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val body = stream?.let {
                BufferedReader(InputStreamReader(it, Charsets.UTF_8)).use { br -> br.readText() }
            }.orEmpty()

            when {
                code in 200..299 -> {
                    val obj = runCatching { JSONObject(body) }.getOrNull()
                    BatchUploadResult(
                        outcome = UploadOutcome.CONFIRMED,
                        httpStatus = code,
                        recordedCount = obj?.optInt("recorded_count", 0) ?: 0,
                        deduplicatedCount = obj?.optInt("deduplicated_count", 0) ?: 0,
                        replacedCount = obj?.optInt("replaced_count", 0) ?: 0,
                        softDeletedCount = obj?.optInt("soft_deleted_count", 0) ?: 0,
                    )
                }
                code == 401 || code == 403 -> {
                    val errKind = NativeAuthErrorClassifier.classifyResourceResponse(code, body)
                    when (errKind) {
                        BackendAuthErrorKind.FORBIDDEN_OPERATION -> BatchUploadResult(
                            outcome = UploadOutcome.FORBIDDEN_OPERATION,
                            httpStatus = code,
                            errorSummary = body.take(240).ifBlank { "HTTP 403 forbidden operation" },
                            isConfirmedRevocation = false,
                        )
                        BackendAuthErrorKind.CONFIRMED_SESSION_REVOCATION -> BatchUploadResult(
                            outcome = UploadOutcome.AUTH_ERROR,
                            httpStatus = code,
                            errorSummary = body.take(240).ifBlank { "HTTP $code session revoked" },
                            isConfirmedRevocation = true,
                        )
                        else -> BatchUploadResult(
                            outcome = UploadOutcome.AUTH_ERROR,
                            httpStatus = code,
                            errorSummary = body.take(240).ifBlank { "HTTP $code auth error" },
                            isConfirmedRevocation = false,
                        )
                    }
                }
                code == 429 || code >= 500 -> BatchUploadResult(
                    outcome = UploadOutcome.RETRYABLE_ERROR,
                    httpStatus = code,
                    errorSummary = "HTTP $code transient server error",
                )
                else -> BatchUploadResult(
                    outcome = UploadOutcome.PERMANENT_CLIENT_ERROR,
                    httpStatus = code,
                    errorSummary = body.take(240),
                )
            }
        } catch (t: Throwable) {
            BatchUploadResult(
                outcome = UploadOutcome.RETRYABLE_ERROR,
                httpStatus = 0,
                errorSummary = "${t::class.java.simpleName}: ${t.message}".take(200),
            )
        } finally {
            conn?.disconnect()
        }
    }

    fun syncTimezoneIfNeeded(
        session: HealthMetricsCursorStore.SessionBinding,
        timezoneId: String,
        refreshAccessToken: ((failedToken: String) -> String?)? = null,
    ): Boolean {
        val firstCode = executeTimezonePut(session.apiBaseUrl, session.accessToken, timezoneId)
        if (firstCode in 200..299) return true
        if (firstCode == 401 && refreshAccessToken != null) {
            val rotated = refreshAccessToken(session.accessToken)
            if (!rotated.isNullOrBlank() && rotated != session.accessToken) {
                return executeTimezonePut(session.apiBaseUrl, rotated, timezoneId) in 200..299
            }
        }
        return false
    }

    private fun executeTimezonePut(
        apiBaseUrl: String,
        accessToken: String,
        timezoneId: String,
    ): Int {
        val urlStr = "$apiBaseUrl/api/v1/client/wellness/timezone"
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                requestMethod = "PUT"
                connectTimeout = CONNECT_TIMEOUT_MS
                readTimeout = READ_TIMEOUT_MS
                doOutput = true
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Accept", "application/json")
                setRequestProperty("Authorization", "Bearer $accessToken")
            }
            OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { writer ->
                writer.write(JSONObject().apply { put("timezone", timezoneId) }.toString())
                writer.flush()
            }
            conn.responseCode
        } catch (_: Throwable) {
            -1
        } finally {
            conn?.disconnect()
        }
    }
}
