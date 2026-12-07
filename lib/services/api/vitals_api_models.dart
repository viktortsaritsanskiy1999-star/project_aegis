import 'package:flutter/foundation.dart';
import '../health_data_provider.dart';

/// Exceptions hierarchy for Aegis API communication
@immutable
abstract class AegisApiException implements Exception {
  final String message;
  final int? statusCode;
  final dynamic responseBody;

  const AegisApiException(this.message, {this.statusCode, this.responseBody});

  @override
  String toString() => '$runtimeType: $message (status: $statusCode)';
}

class AegisNetworkException extends AegisApiException {
  const AegisNetworkException(super.message, {super.statusCode, super.responseBody});
}

class AegisTimeoutException extends AegisApiException {
  const AegisTimeoutException(super.message, {super.statusCode, super.responseBody});
}

class AegisAuthException extends AegisApiException {
  const AegisAuthException(super.message, {super.statusCode, super.responseBody});
}

class AegisForbiddenException extends AegisApiException {
  const AegisForbiddenException(
    super.message, {
    super.statusCode = 403,
    super.responseBody,
  });
}

class AegisInsufficientScopeException extends AegisForbiddenException {
  final String? requiredScope;

  const AegisInsufficientScopeException(
    super.message, {
    super.statusCode = 403,
    super.responseBody,
    this.requiredScope,
  });

  @override
  String toString() =>
      'AegisInsufficientScopeException: $message (requiredScope: $requiredScope, status: $statusCode)';
}

class AegisBadRequestException extends AegisApiException {
  final String? errorCode;

  const AegisBadRequestException(
    super.message, {
    super.statusCode,
    super.responseBody,
    this.errorCode,
  });

  bool get isMode2InvalidTimestamp => errorCode == 'mode2_invalid_timestamp';

  @override
  String toString() =>
      'AegisBadRequestException: $message (code: $errorCode, status: $statusCode)';
}

class AegisCycleNotFoundException extends AegisApiException {
  const AegisCycleNotFoundException(super.message, {super.statusCode, super.responseBody});
}

class AegisConflictException extends AegisApiException {
  final String? errorCode;
  final String? cycleId;
  final bool? samePayload;
  final String? payloadHash;
  final String? inFlightPayloadHash;
  final String? expectedPayloadHash;
  final String? actualPayloadHash;
  final bool? sameImage;
  final bool? sameDocument;
  final bool? sameIdempotencyKey;
  final String? imageHash;
  final String? inFlightImageHash;
  final String? documentFingerprint;
  final String? inFlightDocumentFingerprint;
  final String? operationId;
  final String? inFlightOperationId;
  final String? operationSignature;
  final String? inFlightOperationSignature;
  final String? idempotencyKey;
  final String? inFlightIdempotencyKey;
  final Duration? retryAfter;
  final String? expiresAtUtc;
  final String? chatId;
  final bool? weeklyRolloverPending;
  final String? weeklyRolloverStatus;
  final int? rolloverFromWeek;
  final int? rolloverToWeek;

  const AegisConflictException(
    super.message, {
    super.statusCode = 409,
    super.responseBody,
    this.errorCode,
    this.cycleId,
    this.samePayload,
    this.payloadHash,
    this.inFlightPayloadHash,
    this.expectedPayloadHash,
    this.actualPayloadHash,
    this.sameImage,
    this.sameDocument,
    this.sameIdempotencyKey,
    this.imageHash,
    this.inFlightImageHash,
    this.documentFingerprint,
    this.inFlightDocumentFingerprint,
    this.operationId,
    this.inFlightOperationId,
    this.operationSignature,
    this.inFlightOperationSignature,
    this.idempotencyKey,
    this.inFlightIdempotencyKey,
    this.retryAfter,
    this.expiresAtUtc,
    this.chatId,
    this.weeklyRolloverPending,
    this.weeklyRolloverStatus,
    this.rolloverFromWeek,
    this.rolloverToWeek,
  });

  bool get isM1InFlight => errorCode == 'm1_in_flight';

  bool get isEcgInFlight => errorCode == 'ecg_in_flight';

  bool get isLabOcrInFlight => errorCode == 'lab_ocr_in_flight';

  bool get isMode2InFlight => errorCode == 'mode2_in_flight';

  bool get isMode2IdempotencyConflict =>
      errorCode == 'mode2_idempotency_conflict';

  bool get isMode2LeaseLost => errorCode == 'mode2_lease_lost';

  bool get isAthenaChatInFlight => errorCode == 'athena_chat_in_flight';

  bool get isAthenaChatIdempotencyConflict =>
      errorCode == 'athena_chat_idempotency_conflict';

  bool get isAthenaChatLeaseLost => errorCode == 'athena_chat_lease_lost';

  bool get isAthenaChatArchivedReadOnly =>
      errorCode == 'athena_chat_archived_read_only';

  bool get isAthenaWeeklyRolloverPending =>
      errorCode == 'athena_weekly_rollover_pending' ||
      weeklyRolloverPending == true;

  bool get isIdempotencyKeyPayloadMismatch =>
      errorCode == 'idempotency_key_payload_mismatch' ||
      errorCode == 'invalid_idempotency_key';

  bool get isAlreadyFinalized => errorCode == 'already_finalized';

  bool get isVersionConflict => errorCode == 'version_conflict';

  @override
  String toString() =>
      'AegisConflictException: $message (code: $errorCode, status: $statusCode)';
}

class AegisValidationException extends AegisApiException {
  final String? errorCode;

  const AegisValidationException(
    super.message, {
    super.statusCode,
    super.responseBody,
    this.errorCode,
  });

  bool get isMode2TriggerNotDeviated =>
      errorCode == 'mode2_trigger_not_deviated';

  bool get isMode2SimulatedMeasurementNotAllowed =>
      errorCode == 'mode2_simulated_measurement_not_allowed';

  @override
  String toString() =>
      'AegisValidationException: $message (code: $errorCode, status: $statusCode)';
}

class AegisConfigurationException extends AegisApiException {
  const AegisConfigurationException(super.message, {super.statusCode, super.responseBody});
}

class AegisServerException extends AegisApiException {
  const AegisServerException(super.message, {super.statusCode, super.responseBody});
}

class AegisServiceUnavailableException extends AegisServerException {
  const AegisServiceUnavailableException(
    super.message, {
    super.statusCode = 503,
    super.responseBody,
  });

  bool get isBlockedPendingDistributedLease =>
      responseBody != null &&
      responseBody.toString().contains('BLOCKED_PENDING_DISTRIBUTED_LEASE');
}

class AegisRateLimitException extends AegisApiException {
  final Duration? retryAfter;

  const AegisRateLimitException(
    super.message, {
    super.statusCode = 429,
    super.responseBody,
    this.retryAfter,
  });

  @override
  String toString() =>
      'AegisRateLimitException: $message (retryAfter: ${retryAfter != null ? "${retryAfter!.inSeconds}s" : "null"}, status: $statusCode)';
}

/// DTO corresponding to backend HealthMeasurementCreate schema
class HealthMeasurementCreate {
  final String? cycleId;
  final DateTime measuredAt;
  final String source;
  final int? pulse;
  final int? systolic;
  final int? diastolic;
  final int? spo2;
  final String? sessionId;
  final bool isSimulated;
  final bool? isHistorical;
  final String? ingestionMode;
  final String phase;
  final String note;
  final Map<String, dynamic>? rawMetadata;

  const HealthMeasurementCreate({
    this.cycleId,
    required this.measuredAt,
    required this.source,
    this.pulse,
    this.systolic,
    this.diastolic,
    this.spo2,
    this.sessionId,
    this.isSimulated = false,
    this.isHistorical,
    this.ingestionMode,
    this.phase = 'standby',
    this.note = '',
    this.rawMetadata,
  });

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{
      'measured_at': measuredAt.toUtc().toIso8601String(),
      'source': source,
      'is_simulated': isSimulated,
      'phase': phase,
      'note': note,
    };
    if (cycleId != null) map['cycle_id'] = cycleId;
    if (pulse != null) map['pulse'] = pulse;
    if (systolic != null) map['systolic'] = systolic;
    if (diastolic != null) map['diastolic'] = diastolic;
    if (spo2 != null) map['spo2'] = spo2;
    if (sessionId != null) map['session_id'] = sessionId;
    if (isHistorical != null) map['is_historical'] = isHistorical;
    if (ingestionMode != null && ingestionMode!.trim().isNotEmpty) {
      map['ingestion_mode'] = ingestionMode!.trim();
    }
    if (rawMetadata != null && rawMetadata!.isNotEmpty) {
      map['raw_metadata'] = rawMetadata;
    }
    return map;
  }

  factory HealthMeasurementCreate.fromJson(Map<String, dynamic> json) {
    return HealthMeasurementCreate(
      cycleId: json['cycle_id'] as String?,
      measuredAt: DateTime.parse(json['measured_at'] as String),
      source: json['source'] as String? ?? 'unknown',
      pulse: json['pulse'] as int?,
      systolic: json['systolic'] as int?,
      diastolic: json['diastolic'] as int?,
      spo2: json['spo2'] as int?,
      sessionId: json['session_id'] as String?,
      isSimulated: json['is_simulated'] == true,
      isHistorical: json['is_historical'] as bool?,
      ingestionMode: json['ingestion_mode'] as String?,
      phase: json['phase'] as String? ?? 'standby',
      note: json['note'] as String? ?? '',
      rawMetadata: json['raw_metadata'] != null
          ? Map<String, dynamic>.from(json['raw_metadata'] as Map)
          : null,
    );
  }

  HealthMeasurementCreate copyWith({
    String? cycleId,
    DateTime? measuredAt,
    String? source,
    int? pulse,
    int? systolic,
    int? diastolic,
    int? spo2,
    String? sessionId,
    bool? isSimulated,
    bool? isHistorical,
    String? ingestionMode,
    String? phase,
    String? note,
    Map<String, dynamic>? rawMetadata,
  }) {
    return HealthMeasurementCreate(
      cycleId: cycleId ?? this.cycleId,
      measuredAt: measuredAt ?? this.measuredAt,
      source: source ?? this.source,
      pulse: pulse ?? this.pulse,
      systolic: systolic ?? this.systolic,
      diastolic: diastolic ?? this.diastolic,
      spo2: spo2 ?? this.spo2,
      sessionId: sessionId ?? this.sessionId,
      isSimulated: isSimulated ?? this.isSimulated,
      isHistorical: isHistorical ?? this.isHistorical,
      ingestionMode: ingestionMode ?? this.ingestionMode,
      phase: phase ?? this.phase,
      note: note ?? this.note,
      rawMetadata: rawMetadata ?? this.rawMetadata,
    );
  }

  factory HealthMeasurementCreate.fromHealthMeasurement(
    HealthMeasurement measurement, {
    String? cycleId,
    String? idempotencyKey,
    String? sessionId,
    String? phase,
    String? ingestionMode,
  }) {
    final metadata = Map<String, dynamic>.from(measurement.metadata);
    if (idempotencyKey != null) {
      metadata['idempotency_key'] = idempotencyKey;
    }
    final resolvedIngestionMode = ingestionMode ??
        metadata['ingestion_mode']?.toString() ??
        (measurement.isHistorical ? 'historical' : null);
    return HealthMeasurementCreate(
      cycleId: cycleId,
      measuredAt: measurement.timestamp.toUtc(),
      source: measurement.source.rawValue,
      pulse: measurement.pulse,
      systolic: measurement.systolic,
      diastolic: measurement.diastolic,
      spo2: measurement.spo2,
      sessionId: sessionId,
      isSimulated: measurement.isSimulated ||
          measurement.source == HealthDataSource.testChip ||
          measurement.source == HealthDataSource.simulated,
      isHistorical: measurement.isHistorical,
      ingestionMode: resolvedIngestionMode,
      phase: phase ?? (measurement.isHistorical ? 'historical' : 'standby'),
      note: measurement.note,
      rawMetadata: metadata.isNotEmpty ? metadata : null,
    );
  }
}

/// DTO corresponding to backend HealthMeasurementCreateBatch schema
class HealthMeasurementCreateBatch {
  final String cycleId;
  final String? sessionId;
  final bool? asHistorical;
  final List<HealthMeasurementCreate> measurements;

  const HealthMeasurementCreateBatch({
    required this.cycleId,
    this.sessionId,
    this.asHistorical,
    required this.measurements,
  });

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{
      'cycle_id': cycleId,
      'measurements': measurements.map((m) => m.toJson()).toList(),
    };
    if (sessionId != null) map['session_id'] = sessionId;
    if (asHistorical != null) map['as_historical'] = asHistorical;
    return map;
  }
}

/// DTO corresponding to backend HealthMeasurementResponse schema
class HealthMeasurementResponse {
  final int id;
  final String cycleId;
  final String? sessionId;
  final int? pulse;
  final int? systolic;
  final int? diastolic;
  final int? spo2;
  final String source;
  final bool isSimulated;
  final bool isHistorical;
  final DateTime measuredAt;
  final DateTime ingestedAt;
  final String phase;
  final String note;
  final String status;

  const HealthMeasurementResponse({
    required this.id,
    required this.cycleId,
    this.sessionId,
    this.pulse,
    this.systolic,
    this.diastolic,
    this.spo2,
    required this.source,
    required this.isSimulated,
    required this.isHistorical,
    required this.measuredAt,
    required this.ingestedAt,
    required this.phase,
    required this.note,
    required this.status,
  });

  factory HealthMeasurementResponse.fromJson(Map<String, dynamic> json) {
    return HealthMeasurementResponse(
      id: json['id'] as int? ?? 0,
      cycleId: json['cycle_id'] as String? ?? '',
      sessionId: json['session_id'] as String?,
      pulse: json['pulse'] as int?,
      systolic: json['systolic'] as int?,
      diastolic: json['diastolic'] as int?,
      spo2: json['spo2'] as int?,
      source: json['source'] as String? ?? 'unknown',
      isSimulated: json['is_simulated'] == true,
      isHistorical: json['is_historical'] == true,
      measuredAt: DateTime.parse(json['measured_at'] as String),
      ingestedAt: DateTime.parse(json['ingested_at'] as String),
      phase: json['phase'] as String? ?? 'standby',
      note: json['note'] as String? ?? '',
      status: json['status'] as String? ?? 'recorded',
    );
  }
}

/// DTO corresponding to backend HealthMeasurementBatchResponse schema
class HealthMeasurementBatchResponse {
  final String cycleId;
  final int totalReceived;
  final int recordedCount;
  final int deduplicatedCount;
  final List<HealthMeasurementResponse> items;
  final Map<String, dynamic>? monitoringDirective;

  const HealthMeasurementBatchResponse({
    required this.cycleId,
    required this.totalReceived,
    required this.recordedCount,
    required this.deduplicatedCount,
    required this.items,
    this.monitoringDirective,
  });

  factory HealthMeasurementBatchResponse.fromJson(Map<String, dynamic> json) {
    final rawDir = json['monitoring_directive'];
    return HealthMeasurementBatchResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      totalReceived: json['total_received'] as int? ?? 0,
      recordedCount: json['recorded_count'] as int? ?? 0,
      deduplicatedCount: json['deduplicated_count'] as int? ?? 0,
      items: (json['items'] as List<dynamic>? ?? [])
          .map((i) => HealthMeasurementResponse.fromJson(i as Map<String, dynamic>))
          .toList(),
      monitoringDirective: rawDir is Map
          ? rawDir.map((k, v) => MapEntry(k.toString(), v))
          : null,
    );
  }
}

/// DTO corresponding to backend VitalsStreamResponse schema
class VitalsStreamResponse {
  final String cycleId;
  final String bloodPressure;
  final String heartRate;
  final String spo2;
  final DateTime? latestMeasuredAt;
  final String? source;
  final bool? isLive;
  final String recencyStatus;

  const VitalsStreamResponse({
    required this.cycleId,
    required this.bloodPressure,
    required this.heartRate,
    required this.spo2,
    this.latestMeasuredAt,
    this.source,
    this.isLive,
    required this.recencyStatus,
  });

  factory VitalsStreamResponse.fromJson(Map<String, dynamic> json) {
    return VitalsStreamResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      bloodPressure: json['blood_pressure'] as String? ?? '--/-- mmHg',
      heartRate: json['heart_rate'] as String? ?? '-- bpm',
      spo2: json['spo2'] as String? ?? '--%',
      latestMeasuredAt: json['latest_measured_at'] != null
          ? DateTime.tryParse(json['latest_measured_at'] as String)
          : null,
      source: json['source'] as String?,
      isLive: json['is_live'] as bool?,
      recencyStatus: json['recency_status'] as String? ?? 'unknown',
    );
  }
}

/// DTO corresponding to backend MedicalCycleResponse schema
class MedicalCycleResponse {
  final String cycleId;
  final String? patientId;
  final String status;
  final DateTime? startedAt;
  final DateTime? closedAt;

  const MedicalCycleResponse({
    required this.cycleId,
    this.patientId,
    required this.status,
    this.startedAt,
    this.closedAt,
  });

  factory MedicalCycleResponse.fromJson(Map<String, dynamic> json) {
    final rawPatientId = json['patient_id'] as String?;
    return MedicalCycleResponse(
      cycleId: json['cycle_id'] as String? ?? '',
      patientId: (rawPatientId != null && rawPatientId.trim().isNotEmpty)
          ? rawPatientId.trim()
          : null,
      status: json['status'] as String? ?? '',
      startedAt: json['started_at'] != null
          ? DateTime.tryParse(json['started_at'] as String)
          : null,
      closedAt: json['closed_at'] != null
          ? DateTime.tryParse(json['closed_at'] as String)
          : null,
    );
  }
}

/// Request DTO for `POST /api/v1/vitals/mode2/workout-response` (C3-B / C3-C1 / C3-C1.2).
/// Mirrors `backend/app/schemas/mode2.py:Mode2WorkoutResponseRequest` (`extra="forbid"`).
@immutable
class Mode2WorkoutResponseRequest {
  final String? cycleId;
  final bool isWorkout;
  final String? userMessage;
  final String? symptoms;
  final String? idempotencyKey;
  final String? sessionId;
  final int? triggerPulse;
  final int? baselinePulse;
  final int? spo2;
  final DateTime? measuredAt;
  final HealthDataSource? source;
  final bool? isSimulated;

  const Mode2WorkoutResponseRequest({
    this.cycleId,
    required this.isWorkout,
    this.userMessage,
    this.symptoms,
    this.idempotencyKey,
    this.sessionId,
    this.triggerPulse,
    this.baselinePulse,
    this.spo2,
    this.measuredAt,
    this.source,
    this.isSimulated,
  });

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{
      'is_workout': isWorkout,
    };
    if (cycleId != null && cycleId!.trim().isNotEmpty) {
      map['cycle_id'] = cycleId!.trim();
    }
    if (userMessage != null && userMessage!.trim().isNotEmpty) {
      map['user_message'] = userMessage!.trim();
    }
    if (symptoms != null && symptoms!.trim().isNotEmpty) {
      map['symptoms'] = symptoms!.trim();
    }
    if (idempotencyKey != null && idempotencyKey!.trim().isNotEmpty) {
      map['idempotency_key'] = idempotencyKey!.trim();
    }
    if (sessionId != null && sessionId!.trim().isNotEmpty) {
      map['session_id'] = sessionId!.trim();
    }
    if (triggerPulse != null) {
      map['trigger_pulse'] = triggerPulse;
    }
    if (baselinePulse != null) {
      map['baseline_pulse'] = baselinePulse;
    }
    if (spo2 != null) {
      map['spo2'] = spo2;
    }
    if (measuredAt != null) {
      map['measured_at'] = measuredAt!.toUtc().toIso8601String();
    }
    if (source != null) {
      map['source'] = source!.rawValue;
    }
    if (isSimulated != null) {
      map['is_simulated'] = isSimulated;
    }
    return map;
  }
}

/// Response DTO for `POST /api/v1/vitals/mode2/workout-response` and
/// `GET /api/v1/vitals/mode2/active` (C3-B / C3-C1 / C3-C1.2).
/// Mirrors `backend/app/schemas/mode2.py:Mode2EpisodeSummaryResponse`.
@immutable
class Mode2EpisodeSummaryResponse {
  final String episodeId;
  final String cycleId;
  final String? sessionId;
  final String? emergencyChatId;
  final String status;
  final DateTime? startedAtUtc;
  final DateTime? closedAtUtc;
  final int? baselinePulse;
  final int? triggerPulse;
  final String? triggerSource;
  final int? minPulse;
  final int? maxPulse;
  final int? latestPulse;
  final int? latestSpo2;
  final String? workoutContext;
  final int samplesCount;
  final int eventsCount;
  final int userStatementsCount;
  final String? lastAthenaReply;
  final bool emergencyTrigger;
  final bool idempotentReplay;

  const Mode2EpisodeSummaryResponse({
    required this.episodeId,
    required this.cycleId,
    this.sessionId,
    this.emergencyChatId,
    required this.status,
    this.startedAtUtc,
    this.closedAtUtc,
    this.baselinePulse,
    this.triggerPulse,
    this.triggerSource,
    this.minPulse,
    this.maxPulse,
    this.latestPulse,
    this.latestSpo2,
    this.workoutContext,
    this.samplesCount = 0,
    this.eventsCount = 0,
    this.userStatementsCount = 0,
    this.lastAthenaReply,
    this.emergencyTrigger = false,
    this.idempotentReplay = false,
  });

  /// Canonical emergency thread ID for this Mode 2 episode.
  String? get resolvedEmergencyChatId {
    final explicit = emergencyChatId?.trim();
    if (explicit != null && explicit.isNotEmpty) return explicit;
    final c = cycleId.trim();
    final e = episodeId.trim();
    if (c.isNotEmpty && e.isNotEmpty) {
      return 'chat_${c}_emg_$e';
    }
    return null;
  }

  factory Mode2EpisodeSummaryResponse.fromJson(Map<String, dynamic> json) {
    final rawSessionId = json['session_id']?.toString().trim();
    final rawEmergencyChatId = json['emergency_chat_id']?.toString().trim();
    final rawReply = json['last_athena_reply']?.toString();
    final rawTriggerSource = json['trigger_source']?.toString().trim();
    return Mode2EpisodeSummaryResponse(
      episodeId: json['episode_id']?.toString() ?? '',
      cycleId: json['cycle_id']?.toString() ?? '',
      sessionId: (rawSessionId != null && rawSessionId.isNotEmpty)
          ? rawSessionId
          : null,
      emergencyChatId:
          (rawEmergencyChatId != null && rawEmergencyChatId.isNotEmpty)
              ? rawEmergencyChatId
              : null,
      status: json['status']?.toString() ?? '',
      startedAtUtc: json['started_at_utc'] != null
          ? DateTime.tryParse(json['started_at_utc'].toString())
          : null,
      closedAtUtc: json['closed_at_utc'] != null
          ? DateTime.tryParse(json['closed_at_utc'].toString())
          : null,
      baselinePulse: (json['baseline_pulse'] as num?)?.toInt(),
      triggerPulse: (json['trigger_pulse'] as num?)?.toInt(),
      triggerSource: (rawTriggerSource != null && rawTriggerSource.isNotEmpty)
          ? rawTriggerSource
          : null,
      minPulse: (json['min_pulse'] as num?)?.toInt(),
      maxPulse: (json['max_pulse'] as num?)?.toInt(),
      latestPulse: (json['latest_pulse'] as num?)?.toInt(),
      latestSpo2: (json['latest_spo2'] as num?)?.toInt(),
      workoutContext: json['workout_context']?.toString(),
      samplesCount: (json['samples_count'] as num?)?.toInt() ?? 0,
      eventsCount: (json['events_count'] as num?)?.toInt() ?? 0,
      userStatementsCount: (json['user_statements_count'] as num?)?.toInt() ?? 0,
      lastAthenaReply: (rawReply != null && rawReply.trim().isNotEmpty)
          ? rawReply
          : null,
      emergencyTrigger: json['emergency_trigger'] == true,
      idempotentReplay: json['idempotent_replay'] == true,
    );
  }
}

// =============================================================================
// HR-01: AUTHORITATIVE CLINICAL BASELINE API MODELS
// =============================================================================

/// Single raw timestamped HR reading sent to Backend for authoritative
/// clinical baseline calculation (HR-01).
class ClinicalBaselineHrSampleDto {
  final int bpm;
  final DateTime measuredAt;
  final String? sampleId;
  final String? dataOrigin;
  final String? recordingMethod;
  final String? sourceDevice;
  final bool isReliableQuality;
  final bool isSimulated;

  const ClinicalBaselineHrSampleDto({
    required this.bpm,
    required this.measuredAt,
    this.sampleId,
    this.dataOrigin,
    this.recordingMethod,
    this.sourceDevice,
    this.isReliableQuality = true,
    this.isSimulated = false,
  });

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{
      'bpm': bpm,
      'measured_at': measuredAt.toUtc().toIso8601String(),
      'is_reliable_quality': isReliableQuality,
      'is_simulated': isSimulated,
    };
    if (sampleId != null && sampleId!.trim().isNotEmpty) {
      map['sample_id'] = sampleId!.trim();
    }
    if (dataOrigin != null && dataOrigin!.trim().isNotEmpty) {
      map['data_origin'] = dataOrigin!.trim();
    }
    if (recordingMethod != null && recordingMethod!.trim().isNotEmpty) {
      map['recording_method'] = recordingMethod!.trim();
    }
    if (sourceDevice != null && sourceDevice!.trim().isNotEmpty) {
      map['source_device'] = sourceDevice!.trim();
    }
    return map;
  }
}

/// Request payload for `POST /api/v1/vitals/clinical-baseline` (HR-01).
class ClinicalBaselineCreateRequestDto {
  final String cycleId;
  final String mode; // 'watch_24h_history' | 'manual_input'
  final List<ClinicalBaselineHrSampleDto> samples;
  final DateTime? windowStartUtc;
  final DateTime? windowEndUtc;
  final double? samsungAverageHrBpm;
  final String? samsungAverageSource;
  final int? manualPulseBpm;
  final DateTime? measuredAt;

  const ClinicalBaselineCreateRequestDto({
    required this.cycleId,
    required this.mode,
    this.samples = const [],
    this.windowStartUtc,
    this.windowEndUtc,
    this.samsungAverageHrBpm,
    this.samsungAverageSource,
    this.manualPulseBpm,
    this.measuredAt,
  });

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{
      'cycle_id': cycleId,
      'mode': mode,
      'samples': samples.map((s) => s.toJson()).toList(),
    };
    if (windowStartUtc != null) {
      map['window_start_utc'] = windowStartUtc!.toUtc().toIso8601String();
    }
    if (windowEndUtc != null) {
      map['window_end_utc'] = windowEndUtc!.toUtc().toIso8601String();
    }
    if (samsungAverageHrBpm != null) {
      map['samsung_average_hr_bpm'] = samsungAverageHrBpm;
    }
    if (samsungAverageSource != null &&
        samsungAverageSource!.trim().isNotEmpty) {
      map['samsung_average_source'] = samsungAverageSource!.trim();
    }
    if (manualPulseBpm != null) {
      map['manual_pulse_bpm'] = manualPulseBpm;
    }
    if (measuredAt != null) {
      map['measured_at'] = measuredAt!.toUtc().toIso8601String();
    }
    return map;
  }
}

/// Authoritative server response for `POST/GET /api/v1/vitals/clinical-baseline` (HR-01).
class ClinicalBaselineResponseDto {
  final int schemaVersion;
  final String patientId;
  final String cycleId;
  final int version;
  final String status; // 'ready' | 'insufficient_data' | 'not_found'
  final String? origin; // 'watch_24h_history' | 'manual_input'
  final int? medianHrBpm;
  final double? medianHrBpmExact;
  final double? samsungAverageHrBpm;
  final String? samsungAverageSource;
  final DateTime? measurementPeriodStartUtc;
  final DateTime? measurementPeriodEndUtc;
  final int validMeasurementCount;
  final int rawSubmittedCount;
  final int excludedInvalidCount;
  final int excludedDuplicateCount;
  final double temporalCoverageHours;
  final int coveredHourBuckets;
  final int totalHourBuckets;
  final double coverageRatio;
  final String completenessStatus;
  final String completenessNote;
  final DateTime? computedAtUtc;

  const ClinicalBaselineResponseDto({
    this.schemaVersion = 1,
    required this.patientId,
    required this.cycleId,
    this.version = 0,
    required this.status,
    this.origin,
    this.medianHrBpm,
    this.medianHrBpmExact,
    this.samsungAverageHrBpm,
    this.samsungAverageSource,
    this.measurementPeriodStartUtc,
    this.measurementPeriodEndUtc,
    this.validMeasurementCount = 0,
    this.rawSubmittedCount = 0,
    this.excludedInvalidCount = 0,
    this.excludedDuplicateCount = 0,
    this.temporalCoverageHours = 0.0,
    this.coveredHourBuckets = 0,
    this.totalHourBuckets = 24,
    this.coverageRatio = 0.0,
    this.completenessStatus = 'not_found',
    this.completenessNote = '',
    this.computedAtUtc,
  });

  bool get isReady => status == 'ready' && medianHrBpm != null;

  bool get isWatch24hOrigin => origin == 'watch_24h_history';

  factory ClinicalBaselineResponseDto.fromJson(Map<String, dynamic> json) {
    DateTime? parseDt(dynamic raw) =>
        raw != null ? DateTime.tryParse(raw.toString()) : null;

    return ClinicalBaselineResponseDto(
      schemaVersion: (json['schema_version'] as num?)?.toInt() ?? 1,
      patientId: json['patient_id']?.toString() ?? '',
      cycleId: json['cycle_id']?.toString() ?? '',
      version: (json['version'] as num?)?.toInt() ?? 0,
      status: json['status']?.toString() ?? 'not_found',
      origin: json['origin']?.toString(),
      medianHrBpm: (json['median_hr_bpm'] as num?)?.toInt(),
      medianHrBpmExact: (json['median_hr_bpm_exact'] as num?)?.toDouble(),
      samsungAverageHrBpm:
          (json['samsung_average_hr_bpm'] as num?)?.toDouble(),
      samsungAverageSource: json['samsung_average_source']?.toString(),
      measurementPeriodStartUtc: parseDt(json['measurement_period_start_utc']),
      measurementPeriodEndUtc: parseDt(json['measurement_period_end_utc']),
      validMeasurementCount:
          (json['valid_measurement_count'] as num?)?.toInt() ?? 0,
      rawSubmittedCount: (json['raw_submitted_count'] as num?)?.toInt() ?? 0,
      excludedInvalidCount:
          (json['excluded_invalid_count'] as num?)?.toInt() ?? 0,
      excludedDuplicateCount:
          (json['excluded_duplicate_count'] as num?)?.toInt() ?? 0,
      temporalCoverageHours:
          (json['temporal_coverage_hours'] as num?)?.toDouble() ?? 0.0,
      coveredHourBuckets:
          (json['covered_hour_buckets'] as num?)?.toInt() ?? 0,
      totalHourBuckets: (json['total_hour_buckets'] as num?)?.toInt() ?? 24,
      coverageRatio: (json['coverage_ratio'] as num?)?.toDouble() ?? 0.0,
      completenessStatus:
          json['completeness_status']?.toString() ?? 'not_found',
      completenessNote: json['completeness_note']?.toString() ?? '',
      computedAtUtc: parseDt(json['computed_at_utc']),
    );
  }
}

/// HR-03: Authoritative valid HR point inside a single Backend WorkoutSession.
class WorkoutSessionTelemetryPointDto {
  final DateTime measuredAtUtc;
  final int pulse;
  final String? externalRecordId;
  final String source;

  const WorkoutSessionTelemetryPointDto({
    required this.measuredAtUtc,
    required this.pulse,
    this.externalRecordId,
    this.source = 'watch_sensor',
  });

  factory WorkoutSessionTelemetryPointDto.fromJson(Map<String, dynamic> json) {
    return WorkoutSessionTelemetryPointDto(
      measuredAtUtc: DateTime.parse(json['measured_at_utc'].toString()).toUtc(),
      pulse: (json['pulse'] as num).toInt(),
      externalRecordId: json['external_record_id']?.toString(),
      source: json['source']?.toString() ?? 'watch_sensor',
    );
  }
}

/// HR-03: Authoritative full-session telemetry and statistics from Backend
/// `GET /api/v1/vitals/workout/session/{session_id}/telemetry`.
class WorkoutSessionTelemetryResponseDto {
  final String sessionId;
  final String cycleId;
  final String status;
  final DateTime startedAtUtc;
  final DateTime? activityConfirmedAtUtc;
  final DateTime? workoutCompletedAtUtc;
  final int totalValidCount;
  final int? minBpm;
  final int? avgBpm;
  final double? avgBpmExact;
  final int? maxBpm;
  final DateTime? lastMeasuredAtUtc;
  final DateTime generatedAtUtc;
  final List<WorkoutSessionTelemetryPointDto> points;

  const WorkoutSessionTelemetryResponseDto({
    required this.sessionId,
    required this.cycleId,
    required this.status,
    required this.startedAtUtc,
    this.activityConfirmedAtUtc,
    this.workoutCompletedAtUtc,
    this.totalValidCount = 0,
    this.minBpm,
    this.avgBpm,
    this.avgBpmExact,
    this.maxBpm,
    this.lastMeasuredAtUtc,
    required this.generatedAtUtc,
    this.points = const <WorkoutSessionTelemetryPointDto>[],
  });

  factory WorkoutSessionTelemetryResponseDto.fromJson(Map<String, dynamic> json) {
    DateTime? parseDt(dynamic raw) =>
        raw != null ? DateTime.tryParse(raw.toString())?.toUtc() : null;

    final rawPoints = json['points'];
    final parsedPoints = <WorkoutSessionTelemetryPointDto>[];
    if (rawPoints is List) {
      for (final item in rawPoints) {
        if (item is Map) {
          try {
            parsedPoints.add(
              WorkoutSessionTelemetryPointDto.fromJson(
                Map<String, dynamic>.from(item),
              ),
            );
          } catch (_) {}
        }
      }
    }

    return WorkoutSessionTelemetryResponseDto(
      sessionId: json['session_id']?.toString() ?? '',
      cycleId: json['cycle_id']?.toString() ?? '',
      status: json['status']?.toString() ?? 'active',
      startedAtUtc: parseDt(json['started_at_utc']) ?? DateTime.now().toUtc(),
      activityConfirmedAtUtc: parseDt(json['activity_confirmed_at_utc']),
      workoutCompletedAtUtc: parseDt(json['workout_completed_at_utc']),
      totalValidCount: (json['total_valid_count'] as num?)?.toInt() ?? parsedPoints.length,
      minBpm: (json['min_bpm'] as num?)?.toInt(),
      avgBpm: (json['avg_bpm'] as num?)?.toInt(),
      avgBpmExact: (json['avg_bpm_exact'] as num?)?.toDouble(),
      maxBpm: (json['max_bpm'] as num?)?.toInt(),
      lastMeasuredAtUtc: parseDt(json['last_measured_at_utc']),
      generatedAtUtc: parseDt(json['generated_at_utc']) ?? DateTime.now().toUtc(),
      points: List<WorkoutSessionTelemetryPointDto>.unmodifiable(parsedPoints),
    );
  }
}
