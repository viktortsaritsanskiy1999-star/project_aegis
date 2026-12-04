package com.hai.aegis.wear

import android.content.Context
import android.util.Log
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import org.json.JSONArray
import org.json.JSONObject
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.nio.charset.StandardCharsets
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/**
 * Background uploader invoked by [AegisWearableListenerService] so Watch -> Phone -> Backend
 * telemetry delivery works reliably even when BOTH screens are off and Flutter AEGIS is not
 * in the foreground.
 *
 * Uses strictly Keystore-encrypted session credentials (`WearRelayStorage`) and posts to
 * existing `POST /api/v1/vitals/batch` with deterministic `idempotency_key` (`record_id`).
 */
class WearBackgroundUploadWorker(
    appContext: Context,
    params: WorkerParameters,
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val session = WearRelayStorage.readSessionBinding(applicationContext)
        if (session == null ||
            session.apiBaseUrl.isBlank() ||
            session.accessToken.isBlank() ||
            session.cycleId.isBlank()
        ) {
            Log.i(TAG, "Relay session incomplete; keeping encrypted records buffered until Flutter resumes")
            return Result.success()
        }

        val pending = WearRelayStorage.getPendingBackgroundUploadRecords(applicationContext)
        if (pending.isEmpty()) {
            return Result.success()
        }

        val utcFormat = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("UTC")
        }

        val nowUploadMs = System.currentTimeMillis()
        val uploadedIds = mutableListOf<String>()
        val skippedInvalidIds = mutableListOf<String>()
        for (chunk in pending.chunked(25)) {
            val measurementsArr = JSONArray()
            val chunkIds = mutableListOf<String>()
            for (rec in chunk) {
                val recId = rec.optString("record_id", "").trim()
                val measMs = rec.optLong("measured_at_utc_ms", 0L)
                if (recId.isEmpty() || measMs <= 0L) continue

                // P1-3: Re-evaluate 180s freshness at HTTP upload time so delayed offline batches
                // are NEVER mislabeled as live ingestion_mode when uploaded later.
                val rawDeliveryMode = rec.optString("delivery_mode", "delayed_batch")
                val ageMs = nowUploadMs - measMs
                val isFreshLive = rawDeliveryMode == "live" && ageMs in -60_000L..LIVE_FRESHNESS_MAX_AGE_MS
                val effectiveDeliveryMode = if (isFreshLive) "live" else "delayed_batch"
                val ingestionMode = if (isFreshLive) "live" else "sync_backfill"

                val metricType = rec.optString("metric_type", "heart_rate")
                val rawPulse = if (rec.has("pulse_bpm") && !rec.isNull("pulse_bpm")) rec.optInt("pulse_bpm") else null
                val rawSpo2 = if (rec.has("spo2_percent") && !rec.isNull("spo2_percent")) rec.optInt("spo2_percent") else null
                // Keep SpO2 spot checks as pure spo2 records (matching Health Connect OxygenSaturationRecord)
                // and enforce backend technical bounds (pulse 20..300, spo2 50..100) to avoid 422 retry loops.
                val pulse = if (metricType == "spo2") null else rawPulse?.takeIf { it in 20..300 }
                val spo2 = rawSpo2?.takeIf { it in 50..100 }

                if (pulse == null && spo2 == null) {
                    skippedInvalidIds.add(recId)
                    continue
                }

                val measuredIso = utcFormat.format(Date(measMs))
                val rawMeta = JSONObject().apply {
                    put("idempotency_key", recId)
                    put("external_record_id", recId)
                    put("transport_origin", "samsung_health_sensor_sdk")
                    put("delivery_mode", effectiveDeliveryMode)
                    put("ingestion_mode", ingestionMode)
                    put("measured_at_original_utc", measuredIso)
                    put("metric_type", metricType)
                    put("unit", rec.optString("unit", if (metricType == "spo2") "%" else "bpm"))
                    put("sensor_status_code", rec.optInt("sensor_status_code", 0))
                    put("sensor_quality", rec.optString("sensor_quality", "unknown"))
                    put("hardware_origin_verified", true)
                    put("watch_model", rec.optString("watch_model", ""))
                    put("sdk_version", rec.optString("sdk_version", "1.4.01.00"))
                    put("screen_interactive_at_capture", rec.optBoolean("screen_interactive_at_capture", false))
                    if (rec.has("delivery_latency_ms")) {
                        put("delivery_latency_ms", rec.optLong("delivery_latency_ms", 0L))
                    }
                    if (rec.has("received_at_utc_ms")) {
                        put("phone_received_at_utc", utcFormat.format(Date(rec.optLong("received_at_utc_ms"))))
                    }
                    val ibiArr = rec.optJSONArray("ibi_ms_list")
                    if (ibiArr != null && ibiArr.length() > 0) {
                        put("ibi_ms_list", ibiArr)
                        put("ibi_valid_count", rec.optInt("ibi_valid_count", ibiArr.length()))
                    }
                    if (rec.has("diagnostic_rmssd_ms") && !rec.isNull("diagnostic_rmssd_ms")) {
                        // Explicitly diagnostic / non-clinically-validated in S4-B (never mapped to clinical hrv_rmssd_ms)
                        put("diagnostic_rmssd_ms", rec.optDouble("diagnostic_rmssd_ms"))
                        put("diagnostic_rmssd_unit", "ms")
                        put("diagnostic_rmssd_clinical_validated", false)
                    }
                    if (rec.has("accuracy_flag") && !rec.isNull("accuracy_flag")) {
                        put("accuracy_flag", rec.optInt("accuracy_flag"))
                    }
                    if (metricType == "spo2" && rawPulse != null) {
                        put("heart_rate_during_spo2_bpm", rawPulse)
                    }
                    val cmdId = rec.optString("command_id", "")
                    if (cmdId.isNotBlank()) {
                        put("command_id", cmdId)
                    }
                }

                val item = JSONObject().apply {
                    put("cycle_id", session.cycleId)
                    put("measured_at", measuredIso)
                    put("source", "watch_sensor")
                    if (pulse != null) put("pulse", pulse)
                    if (spo2 != null) put("spo2", spo2)
                    put("is_simulated", false)
                    put("is_historical", false)
                    put("ingestion_mode", ingestionMode)
                    put("phase", "standby")
                    put("note", "wear_sensor_sdk_$metricType")
                    put("raw_metadata", rawMeta)
                }
                measurementsArr.put(item)
                chunkIds.add(recId)
            }

            if (measurementsArr.length() == 0) continue

            val batchBody = JSONObject().apply {
                put("cycle_id", session.cycleId)
                put("measurements", measurementsArr)
            }.toString()

            val httpCode = postBatch(
                endpoint = "${session.apiBaseUrl}/api/v1/vitals/batch",
                accessToken = session.accessToken,
                bodyJson = batchBody,
            )

            when {
                httpCode in 200..299 -> {
                    uploadedIds.addAll(chunkIds)
                    Log.i(TAG, "Background uploaded ${chunkIds.size} Wear SDK records (HTTP $httpCode)")
                }
                httpCode == 401 || httpCode == 403 -> {
                    Log.w(TAG, "Background upload auth rejected (HTTP $httpCode); waiting for Flutter token refresh")
                    if (uploadedIds.isNotEmpty() || skippedInvalidIds.isNotEmpty()) {
                        WearRelayStorage.markRecordsUploadedInBackground(
                            applicationContext,
                            uploadedIds + skippedInvalidIds,
                        )
                    }
                    return Result.success()
                }
                httpCode in 400..499 && httpCode != 429 -> {
                    // Non-retryable client validation/conflict error (e.g., 400/409/422): avoid infinite retry loop.
                    Log.w(TAG, "Background upload non-retryable HTTP $httpCode for ${chunkIds.size} records; marking handled")
                    skippedInvalidIds.addAll(chunkIds)
                }
                else -> {
                    Log.w(TAG, "Background upload retryable failure (HTTP $httpCode); scheduling retry")
                    if (uploadedIds.isNotEmpty() || skippedInvalidIds.isNotEmpty()) {
                        WearRelayStorage.markRecordsUploadedInBackground(
                            applicationContext,
                            uploadedIds + skippedInvalidIds,
                        )
                    }
                    return Result.retry()
                }
            }
        }

        val doneIds = uploadedIds + skippedInvalidIds
        if (doneIds.isNotEmpty()) {
            WearRelayStorage.markRecordsUploadedInBackground(applicationContext, doneIds)
        }
        return Result.success()
    }

    private fun postBatch(endpoint: String, accessToken: String, bodyJson: String): Int {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(endpoint).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = 10_000
                readTimeout = 15_000
                doOutput = true
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setRequestProperty("Authorization", "Bearer $accessToken")
            }
            OutputStreamWriter(conn.outputStream, StandardCharsets.UTF_8).use { writer ->
                writer.write(bodyJson)
                writer.flush()
            }
            conn.responseCode
        } catch (t: Throwable) {
            Log.w(TAG, "Network error during background Wear upload: ${t.message}")
            -1
        } finally {
            conn?.disconnect()
        }
    }

    companion object {
        private const val TAG = "AegisWearBgUpload"
        private const val UNIQUE_WORK_NAME = "aegis_wear_bg_upload_v1"
        private const val LIVE_FRESHNESS_MAX_AGE_MS = 180_000L

        fun enqueue(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
            val req = OneTimeWorkRequestBuilder<WearBackgroundUploadWorker>()
                .setConstraints(constraints)
                .build()
            WorkManager.getInstance(context.applicationContext)
                .enqueueUniqueWork(UNIQUE_WORK_NAME, ExistingWorkPolicy.APPEND_OR_REPLACE, req)
        }
    }
}
