import 'dart:async';
import 'dart:collection';
import 'dart:convert';
import 'dart:math';
import 'package:flutter/foundation.dart';
import 'api/aegis_api_client.dart';
import 'api/medical_ai_api_models.dart';
import 'api/vitals_api_models.dart';
import 'auth/auth_models.dart';
import 'auth/auth_session_manager.dart';
import 'vault_storage_service.dart';
import 'vitals_alert_context.dart';

/// Synchronization status of raw anamnesis questionnaire with Aegis Server M1.
enum AnamnesisSyncStatus {
  idle,
  draftSaved,
  syncing,
  inFlight,
  synced,
  offline,
  uncertain,
  unauthorized,
  insufficientScopes,
  error,
}

/// Result of an anamnesis synchronization attempt with server M1.
class AnamnesisSyncResult {
  final bool isSuccess;
  final AnamnesisSyncStatus status;
  final AnamnesisIntakeClientResponse? response;
  final String? errorMessage;
  final String? blockerCode;

  const AnamnesisSyncResult._({
    required this.isSuccess,
    required this.status,
    this.response,
    this.errorMessage,
    this.blockerCode,
  });

  factory AnamnesisSyncResult.success(AnamnesisIntakeClientResponse response) =>
      AnamnesisSyncResult._(
        isSuccess: true,
        status: AnamnesisSyncStatus.synced,
        response: response,
      );

  factory AnamnesisSyncResult.failure(
    AnamnesisSyncStatus status,
    String errorMessage, {
    String? blockerCode,
  }) =>
      AnamnesisSyncResult._(
        isSuccess: false,
        status: status,
        errorMessage: errorMessage,
        blockerCode: blockerCode,
      );
}

/// Encrypted-vault record for an active/timed-out/in-flight M1 FINISH operation.
/// Preserves the stable `Idempotency-Key` and immutable snapshot of what was sent
/// so retries and post-timeout recovery never mutate or silently forge answers.
@immutable
class PendingM1Submission {
  final String idempotencyKey;
  final String patientId;
  final String? expectedCycleId;
  final String? inFlightCycleId;
  final bool isNeoCycle;
  final Map<String, dynamic> answersSnapshotJson;
  final String answersSnapshotHash;
  final String? serverPayloadHash;
  final String state;
  final String? lastBlockerCode;
  final String? lastBlockerMessage;
  final String? expiresAtUtc;
  final String createdAtUtc;
  final String updatedAtUtc;

  const PendingM1Submission({
    required this.idempotencyKey,
    required this.patientId,
    this.expectedCycleId,
    this.inFlightCycleId,
    this.isNeoCycle = false,
    required this.answersSnapshotJson,
    required this.answersSnapshotHash,
    this.serverPayloadHash,
    this.state = 'submitting',
    this.lastBlockerCode,
    this.lastBlockerMessage,
    this.expiresAtUtc,
    required this.createdAtUtc,
    required this.updatedAtUtc,
  });

  PendingM1Submission copyWith({
    String? idempotencyKey,
    String? patientId,
    String? expectedCycleId,
    bool clearExpectedCycleId = false,
    String? inFlightCycleId,
    bool? isNeoCycle,
    Map<String, dynamic>? answersSnapshotJson,
    String? answersSnapshotHash,
    String? serverPayloadHash,
    String? state,
    String? lastBlockerCode,
    bool clearBlocker = false,
    String? lastBlockerMessage,
    String? expiresAtUtc,
    String? updatedAtUtc,
  }) {
    return PendingM1Submission(
      idempotencyKey: idempotencyKey ?? this.idempotencyKey,
      patientId: patientId ?? this.patientId,
      expectedCycleId: clearExpectedCycleId
          ? null
          : (expectedCycleId ?? this.expectedCycleId),
      inFlightCycleId: inFlightCycleId ?? this.inFlightCycleId,
      isNeoCycle: isNeoCycle ?? this.isNeoCycle,
      answersSnapshotJson: answersSnapshotJson ?? this.answersSnapshotJson,
      answersSnapshotHash: answersSnapshotHash ?? this.answersSnapshotHash,
      serverPayloadHash: serverPayloadHash ?? this.serverPayloadHash,
      state: state ?? this.state,
      lastBlockerCode:
          clearBlocker ? null : (lastBlockerCode ?? this.lastBlockerCode),
      lastBlockerMessage:
          clearBlocker ? null : (lastBlockerMessage ?? this.lastBlockerMessage),
      expiresAtUtc: expiresAtUtc ?? this.expiresAtUtc,
      createdAtUtc: createdAtUtc,
      updatedAtUtc: updatedAtUtc ?? this.updatedAtUtc,
    );
  }

  Map<String, dynamic> toJson() => {
    'idempotency_key': idempotencyKey,
    'patient_id': patientId,
    if (expectedCycleId != null) 'expected_cycle_id': expectedCycleId,
    if (inFlightCycleId != null) 'in_flight_cycle_id': inFlightCycleId,
    'is_neo_cycle': isNeoCycle,
    'answers_snapshot': answersSnapshotJson,
    'answers_snapshot_hash': answersSnapshotHash,
    if (serverPayloadHash != null) 'server_payload_hash': serverPayloadHash,
    'state': state,
    if (lastBlockerCode != null) 'last_blocker_code': lastBlockerCode,
    if (lastBlockerMessage != null) 'last_blocker_message': lastBlockerMessage,
    if (expiresAtUtc != null) 'expires_at_utc': expiresAtUtc,
    'created_at_utc': createdAtUtc,
    'updated_at_utc': updatedAtUtc,
  };

  static PendingM1Submission? fromJson(Map<dynamic, dynamic> jsonMap) {
    final key = jsonMap['idempotency_key']?.toString().trim();
    final patId = jsonMap['patient_id']?.toString().trim();
    final snapHash = jsonMap['answers_snapshot_hash']?.toString().trim();
    final rawSnap = jsonMap['answers_snapshot'];
    if (key == null ||
        key.isEmpty ||
        patId == null ||
        patId.isEmpty ||
        snapHash == null ||
        snapHash.isEmpty ||
        rawSnap is! Map) {
      return null;
    }
    return PendingM1Submission(
      idempotencyKey: key,
      patientId: patId,
      expectedCycleId: jsonMap['expected_cycle_id']?.toString().trim(),
      inFlightCycleId: jsonMap['in_flight_cycle_id']?.toString().trim(),
      isNeoCycle: jsonMap['is_neo_cycle'] == true,
      answersSnapshotJson: Map<String, dynamic>.from(
        json.decode(json.encode(rawSnap)) as Map,
      ),
      answersSnapshotHash: snapHash,
      serverPayloadHash: jsonMap['server_payload_hash']?.toString().trim(),
      state: jsonMap['state']?.toString().trim() ?? 'timed_out',
      lastBlockerCode: jsonMap['last_blocker_code']?.toString().trim(),
      lastBlockerMessage: jsonMap['last_blocker_message']?.toString(),
      expiresAtUtc: jsonMap['expires_at_utc']?.toString().trim(),
      createdAtUtc: jsonMap['created_at_utc']?.toString() ?? '',
      updatedAtUtc: jsonMap['updated_at_utc']?.toString() ?? '',
    );
  }
}

/// Encrypted-vault record for an unfinished / timed-out Athena Chat user turn.
/// Stored strictly inside the patient-isolated encrypted [VaultService] snapshot
/// (never in SharedPreferences) and linked to the single user message entry in
/// `_curatorChatHistory` via [clientMessageId] so the medical text is never
/// duplicated in unencrypted storage.
@immutable
class PendingAthenaChatMessage {
  final String patientId;
  final String? cycleId;
  final String? chatId;
  final String? episodeId;
  final String clientMessageId;
  final String idempotencyKey;
  final String createdAtUtc;
  final String updatedAtUtc;

  /// Lifecycle state:
  /// - `sending`: HTTP request currently in-flight
  /// - `timeout_uncertain`: HTTP timed out; server may still be processing
  /// - `retry_ready`: network/server failure before confirmed completion
  /// - `blocked_forbidden`: 403 insufficient scope
  final String state;
  final String? lastError;
  final int retryCount;

  const PendingAthenaChatMessage({
    required this.patientId,
    this.cycleId,
    this.chatId,
    this.episodeId,
    required this.clientMessageId,
    required this.idempotencyKey,
    required this.createdAtUtc,
    required this.updatedAtUtc,
    this.state = 'sending',
    this.lastError,
    this.retryCount = 0,
  });

  PendingAthenaChatMessage copyWith({
    String? cycleId,
    String? chatId,
    String? episodeId,
    String? state,
    String? lastError,
    bool clearLastError = false,
    String? updatedAtUtc,
    int? retryCount,
  }) {
    return PendingAthenaChatMessage(
      patientId: patientId,
      cycleId: cycleId ?? this.cycleId,
      chatId: chatId ?? this.chatId,
      episodeId: episodeId ?? this.episodeId,
      clientMessageId: clientMessageId,
      idempotencyKey: idempotencyKey,
      createdAtUtc: createdAtUtc,
      updatedAtUtc: updatedAtUtc ?? this.updatedAtUtc,
      state: state ?? this.state,
      lastError: clearLastError ? null : (lastError ?? this.lastError),
      retryCount: retryCount ?? this.retryCount,
    );
  }

  Map<String, dynamic> toJson() => {
    'patient_id': patientId,
    if (cycleId != null && cycleId!.isNotEmpty) 'cycle_id': cycleId,
    if (chatId != null && chatId!.isNotEmpty) 'chat_id': chatId,
    if (episodeId != null && episodeId!.isNotEmpty) 'episode_id': episodeId,
    'client_message_id': clientMessageId,
    'idempotency_key': idempotencyKey,
    'created_at_utc': createdAtUtc,
    'updated_at_utc': updatedAtUtc,
    'state': state,
    if (lastError != null) 'last_error': lastError,
    'retry_count': retryCount,
  };

  static PendingAthenaChatMessage? fromJson(Map<dynamic, dynamic> jsonMap) {
    final patId = jsonMap['patient_id']?.toString().trim();
    final msgId = jsonMap['client_message_id']?.toString().trim();
    final idemKey = jsonMap['idempotency_key']?.toString().trim();
    if (patId == null ||
        patId.isEmpty ||
        msgId == null ||
        msgId.isEmpty ||
        idemKey == null ||
        idemKey.isEmpty) {
      return null;
    }
    final rawCycle = jsonMap['cycle_id']?.toString().trim();
    final rawChatId = jsonMap['chat_id']?.toString().trim();
    final rawEpisodeId = jsonMap['episode_id']?.toString().trim();
    final rawState = jsonMap['state']?.toString().trim();
    final normalizedState =
        (rawState == null || rawState.isEmpty || rawState == 'sending')
            ? 'timeout_uncertain'
            : rawState;
    return PendingAthenaChatMessage(
      patientId: patId,
      cycleId: (rawCycle != null && rawCycle.isNotEmpty) ? rawCycle : null,
      chatId: (rawChatId != null && rawChatId.isNotEmpty) ? rawChatId : null,
      episodeId:
          (rawEpisodeId != null && rawEpisodeId.isNotEmpty)
              ? rawEpisodeId
              : null,
      clientMessageId: msgId,
      idempotencyKey: idemKey,
      createdAtUtc: jsonMap['created_at_utc']?.toString() ?? '',
      updatedAtUtc: jsonMap['updated_at_utc']?.toString() ?? '',
      state: normalizedState,
      lastError: jsonMap['last_error']?.toString(),
      retryCount: (jsonMap['retry_count'] as num?)?.toInt() ?? 0,
    );
  }
}

/// Encrypted patient-scoped metadata for an unfinished Weekly Consilium operation (C2-D3).
/// Persisted exclusively inside encrypted Vault storage (never SharedPreferences).
class PendingWeeklyOperation {
  final String patientId;
  final String cycleId;
  final String sprintId;
  final int? sprintNumber;
  final String idempotencyKey;
  final String status; // 'in_flight' | 'uncertain_timeout' | 'step_a_completed_followups_pending'
  final String startedAtUtc;
  final String updatedAtUtc;
  final String? lastError;

  const PendingWeeklyOperation({
    required this.patientId,
    required this.cycleId,
    required this.sprintId,
    this.sprintNumber,
    required this.idempotencyKey,
    required this.status,
    required this.startedAtUtc,
    required this.updatedAtUtc,
    this.lastError,
  });

  PendingWeeklyOperation copyWith({
    String? status,
    int? sprintNumber,
    String? updatedAtUtc,
    String? lastError,
    bool clearLastError = false,
  }) {
    return PendingWeeklyOperation(
      patientId: patientId,
      cycleId: cycleId,
      sprintId: sprintId,
      sprintNumber: sprintNumber ?? this.sprintNumber,
      idempotencyKey: idempotencyKey,
      status: status ?? this.status,
      startedAtUtc: startedAtUtc,
      updatedAtUtc: updatedAtUtc ?? this.updatedAtUtc,
      lastError: clearLastError ? null : (lastError ?? this.lastError),
    );
  }

  Map<String, dynamic> toJson() => {
        'patient_id': patientId,
        'cycle_id': cycleId,
        'sprint_id': sprintId,
        if (sprintNumber != null) 'sprint_number': sprintNumber,
        'idempotency_key': idempotencyKey,
        'status': status,
        'started_at_utc': startedAtUtc,
        'updated_at_utc': updatedAtUtc,
        if (lastError != null) 'last_error': lastError,
      };

  static PendingWeeklyOperation? fromJson(Map<dynamic, dynamic> jsonMap) {
    final pid = jsonMap['patient_id']?.toString().trim() ?? '';
    final cid = jsonMap['cycle_id']?.toString().trim() ?? '';
    final sid = jsonMap['sprint_id']?.toString().trim() ?? '';
    final idem = jsonMap['idempotency_key']?.toString().trim() ?? '';
    if (pid.isEmpty || cid.isEmpty || sid.isEmpty || idem.isEmpty) return null;
    final rawStatus = jsonMap['status']?.toString().trim() ?? 'uncertain_timeout';
    const allowed = {'in_flight', 'uncertain_timeout', 'step_a_completed_followups_pending'};
    return PendingWeeklyOperation(
      patientId: pid,
      cycleId: cid,
      sprintId: sid,
      sprintNumber: (jsonMap['sprint_number'] as num?)?.toInt(),
      idempotencyKey: idem,
      status: allowed.contains(rawStatus) ? rawStatus : 'uncertain_timeout',
      startedAtUtc: jsonMap['started_at_utc']?.toString() ?? '',
      updatedAtUtc: jsonMap['updated_at_utc']?.toString() ?? '',
      lastError: jsonMap['last_error']?.toString(),
    );
  }
}

/// Encrypted patient-scoped metadata for an unfinished ECG upload operation (C2-D3 / C2-D3.3).
/// Stores ONLY metadata + SHA-256 fingerprint + stable Idempotency-Key — NEVER raw ECG image bytes.
/// Backward-compatible with legacy records serialized before C2-D3.3 (where [idempotencyKey] is null).
class PendingEcgOperation {
  final String patientId;
  final String? cycleId;
  final String operationId;
  final String? idempotencyKey;
  final String? reportId;
  final String? recordDate;
  final String fileSha256;
  final String filename;
  final int baselineIntakeVersion;
  final String? baselineCreatedAtUtc;
  final String status; // 'in_flight' | 'uncertain_timeout' | 'mismatch_blocked' | 'conflict_blocked'
  final String startedAtUtc;
  final String updatedAtUtc;
  final String? lastError;
  final String? errorCode;

  const PendingEcgOperation({
    required this.patientId,
    this.cycleId,
    required this.operationId,
    this.idempotencyKey,
    this.reportId,
    this.recordDate,
    required this.fileSha256,
    required this.filename,
    required this.baselineIntakeVersion,
    this.baselineCreatedAtUtc,
    required this.status,
    required this.startedAtUtc,
    required this.updatedAtUtc,
    this.lastError,
    this.errorCode,
  });

  PendingEcgOperation copyWith({
    String? cycleId,
    String? idempotencyKey,
    String? reportId,
    String? recordDate,
    String? status,
    String? updatedAtUtc,
    String? lastError,
    String? errorCode,
    bool clearLastError = false,
  }) {
    return PendingEcgOperation(
      patientId: patientId,
      cycleId: cycleId ?? this.cycleId,
      operationId: operationId,
      idempotencyKey: idempotencyKey ?? this.idempotencyKey,
      reportId: reportId ?? this.reportId,
      recordDate: recordDate ?? this.recordDate,
      fileSha256: fileSha256,
      filename: filename,
      baselineIntakeVersion: baselineIntakeVersion,
      baselineCreatedAtUtc: baselineCreatedAtUtc,
      status: status ?? this.status,
      startedAtUtc: startedAtUtc,
      updatedAtUtc: updatedAtUtc ?? this.updatedAtUtc,
      lastError: clearLastError ? null : (lastError ?? this.lastError),
      errorCode: clearLastError ? null : (errorCode ?? this.errorCode),
    );
  }

  Map<String, dynamic> toJson() => {
        'patient_id': patientId,
        if (cycleId != null) 'cycle_id': cycleId,
        'operation_id': operationId,
        if (idempotencyKey != null && idempotencyKey!.trim().isNotEmpty)
          'idempotency_key': idempotencyKey!.trim(),
        if (reportId != null && reportId!.trim().isNotEmpty)
          'report_id': reportId!.trim(),
        if (recordDate != null && recordDate!.trim().isNotEmpty)
          'record_date': recordDate!.trim(),
        'file_sha256': fileSha256,
        'filename': filename,
        'baseline_intake_version': baselineIntakeVersion,
        if (baselineCreatedAtUtc != null) 'baseline_created_at_utc': baselineCreatedAtUtc,
        'status': status,
        'started_at_utc': startedAtUtc,
        'updated_at_utc': updatedAtUtc,
        if (lastError != null) 'last_error': lastError,
        if (errorCode != null) 'error_code': errorCode,
      };

  static PendingEcgOperation? fromJson(Map<dynamic, dynamic> jsonMap) {
    final pid = jsonMap['patient_id']?.toString().trim() ?? '';
    final opId = jsonMap['operation_id']?.toString().trim() ?? '';
    final hash = jsonMap['file_sha256']?.toString().trim() ?? '';
    if (pid.isEmpty || opId.isEmpty || hash.isEmpty) return null;
    final rawCycle = jsonMap['cycle_id']?.toString().trim();
    // Strictly preserve null when legacy record has no idempotency_key (never fabricate a fake key!)
    final rawIdem = jsonMap['idempotency_key']?.toString().trim();
    final rawRepId = jsonMap['report_id']?.toString().trim();
    final rawRecDate = jsonMap['record_date']?.toString().trim();
    final rawStatus = jsonMap['status']?.toString().trim() ?? 'uncertain_timeout';
    const allowed = {
      'in_flight',
      'uncertain_timeout',
      'mismatch_blocked',
      'conflict_blocked',
    };
    return PendingEcgOperation(
      patientId: pid,
      cycleId: (rawCycle != null && rawCycle.isNotEmpty) ? rawCycle : null,
      operationId: opId,
      idempotencyKey: (rawIdem != null && rawIdem.isNotEmpty) ? rawIdem : null,
      reportId: (rawRepId != null && rawRepId.isNotEmpty) ? rawRepId : null,
      recordDate: (rawRecDate != null && rawRecDate.isNotEmpty) ? rawRecDate : null,
      fileSha256: hash,
      filename: jsonMap['filename']?.toString() ?? 'ecg_image',
      baselineIntakeVersion: (jsonMap['baseline_intake_version'] as num?)?.toInt() ?? 0,
      baselineCreatedAtUtc: jsonMap['baseline_created_at_utc']?.toString(),
      status: allowed.contains(rawStatus) ? rawStatus : 'uncertain_timeout',
      startedAtUtc: jsonMap['started_at_utc']?.toString() ?? '',
      updatedAtUtc: jsonMap['updated_at_utc']?.toString() ?? '',
      lastError: jsonMap['last_error']?.toString(),
      errorCode: jsonMap['error_code']?.toString(),
    );
  }
}

/// Encrypted patient-scoped metadata for an unfinished or awaiting-review Lab OCR operation (C2-D3 / C2-D3.3).
/// Stores ONLY metadata, file hashes, operation identity, and recovered marker/document descriptors —
/// NEVER raw PDF/image bytes. Backward-compatible with legacy records without [idempotencyKey].
class PendingLabOcrOperation {
  final String patientId;
  final String? cycleId;
  final String operationId;
  final String? serverOperationId;
  final String? idempotencyKey;
  final String? reportId;
  final String batchFingerprint;
  final String? serverDocumentFingerprint;
  final List<String> fileHashes;
  final List<String> filenames;
  final List<String> fileMimeTypes;
  final int fileCount;
  final bool isCorrection;
  final String? sampleDate;
  final bool baselineKnown;
  final int baselineLedgerVersion;
  final List<String> baselineObservationIds;
  /// Lifecycle status:
  /// - `in_flight`: POST sent / in-flight
  /// - `uncertain_timeout`: client timed out or offline; status unconfirmed
  /// - `server_processing`: server confirmed `is_lab_ocr_in_flight=true`
  /// - `awaiting_user_review`: OCR finished with `unconfirmed_markers` or `partial_success` needing user review/action
  /// - `mismatch_blocked`: HTTP 409 `idempotency_key_payload_mismatch` / `invalid_idempotency_key`
  /// - `error`: terminal operation failure
  final String status;
  final bool hasPartialErrors;
  final List<VisionOcrMarkerItem> confirmedMarkers;
  final List<VisionOcrMarkerItem> unconfirmedMarkers;
  final List<LabDocumentStatusSummary> documents;
  final String startedAtUtc;
  final String updatedAtUtc;
  final String? lastError;
  final String? errorCode;

  const PendingLabOcrOperation({
    required this.patientId,
    this.cycleId,
    required this.operationId,
    this.serverOperationId,
    this.idempotencyKey,
    this.reportId,
    required this.batchFingerprint,
    this.serverDocumentFingerprint,
    this.fileHashes = const [],
    required this.filenames,
    this.fileMimeTypes = const [],
    required this.fileCount,
    this.isCorrection = false,
    this.sampleDate,
    required this.baselineKnown,
    required this.baselineLedgerVersion,
    required this.baselineObservationIds,
    required this.status,
    this.hasPartialErrors = false,
    this.confirmedMarkers = const [],
    this.unconfirmedMarkers = const [],
    this.documents = const [],
    required this.startedAtUtc,
    required this.updatedAtUtc,
    this.lastError,
    this.errorCode,
  });

  PendingLabOcrOperation copyWith({
    String? cycleId,
    String? serverOperationId,
    String? idempotencyKey,
    String? reportId,
    String? serverDocumentFingerprint,
    List<String>? fileHashes,
    List<String>? filenames,
    List<String>? fileMimeTypes,
    int? fileCount,
    bool? isCorrection,
    String? sampleDate,
    String? status,
    bool? hasPartialErrors,
    List<VisionOcrMarkerItem>? confirmedMarkers,
    List<VisionOcrMarkerItem>? unconfirmedMarkers,
    List<LabDocumentStatusSummary>? documents,
    String? updatedAtUtc,
    String? lastError,
    String? errorCode,
    bool clearLastError = false,
  }) {
    return PendingLabOcrOperation(
      patientId: patientId,
      cycleId: cycleId ?? this.cycleId,
      operationId: operationId,
      serverOperationId: serverOperationId ?? this.serverOperationId,
      idempotencyKey: idempotencyKey ?? this.idempotencyKey,
      reportId: reportId ?? this.reportId,
      batchFingerprint: batchFingerprint,
      serverDocumentFingerprint:
          serverDocumentFingerprint ?? this.serverDocumentFingerprint,
      fileHashes: fileHashes ?? this.fileHashes,
      filenames: filenames ?? this.filenames,
      fileMimeTypes: fileMimeTypes ?? this.fileMimeTypes,
      fileCount: fileCount ?? this.fileCount,
      isCorrection: isCorrection ?? this.isCorrection,
      sampleDate: sampleDate ?? this.sampleDate,
      baselineKnown: baselineKnown,
      baselineLedgerVersion: baselineLedgerVersion,
      baselineObservationIds: baselineObservationIds,
      status: status ?? this.status,
      hasPartialErrors: hasPartialErrors ?? this.hasPartialErrors,
      confirmedMarkers: confirmedMarkers ?? this.confirmedMarkers,
      unconfirmedMarkers: unconfirmedMarkers ?? this.unconfirmedMarkers,
      documents: documents ?? this.documents,
      startedAtUtc: startedAtUtc,
      updatedAtUtc: updatedAtUtc ?? this.updatedAtUtc,
      lastError: clearLastError ? null : (lastError ?? this.lastError),
      errorCode: clearLastError ? null : (errorCode ?? this.errorCode),
    );
  }

  Map<String, dynamic> toJson() => {
        'patient_id': patientId,
        if (cycleId != null) 'cycle_id': cycleId,
        'operation_id': operationId,
        if (serverOperationId != null && serverOperationId!.trim().isNotEmpty)
          'server_operation_id': serverOperationId!.trim(),
        if (idempotencyKey != null && idempotencyKey!.trim().isNotEmpty)
          'idempotency_key': idempotencyKey!.trim(),
        if (reportId != null && reportId!.trim().isNotEmpty)
          'report_id': reportId!.trim(),
        'batch_fingerprint': batchFingerprint,
        if (serverDocumentFingerprint != null &&
            serverDocumentFingerprint!.trim().isNotEmpty)
          'server_document_fingerprint': serverDocumentFingerprint!.trim(),
        if (fileHashes.isNotEmpty) 'file_hashes': fileHashes,
        'filenames': filenames,
        if (fileMimeTypes.isNotEmpty) 'file_mime_types': fileMimeTypes,
        'file_count': fileCount,
        'is_correction': isCorrection,
        if (sampleDate != null && sampleDate!.trim().isNotEmpty)
          'sample_date': sampleDate!.trim(),
        'baseline_known': baselineKnown,
        'baseline_ledger_version': baselineLedgerVersion,
        'baseline_observation_ids': baselineObservationIds,
        'status': status,
        'has_partial_errors': hasPartialErrors,
        if (confirmedMarkers.isNotEmpty)
          'confirmed_markers': confirmedMarkers.map((m) => m.toJson()).toList(),
        if (unconfirmedMarkers.isNotEmpty)
          'unconfirmed_markers':
              unconfirmedMarkers.map((m) => m.toJson()).toList(),
        if (documents.isNotEmpty)
          'documents': documents.map((d) => d.toJson()).toList(),
        'started_at_utc': startedAtUtc,
        'updated_at_utc': updatedAtUtc,
        if (lastError != null) 'last_error': lastError,
        if (errorCode != null) 'error_code': errorCode,
      };

  static PendingLabOcrOperation? fromJson(Map<dynamic, dynamic> jsonMap) {
    final pid = jsonMap['patient_id']?.toString().trim() ?? '';
    final opId = jsonMap['operation_id']?.toString().trim() ?? '';
    final fp = jsonMap['batch_fingerprint']?.toString().trim() ?? '';
    if (pid.isEmpty || opId.isEmpty || fp.isEmpty) return null;
    final rawCycle = jsonMap['cycle_id']?.toString().trim();
    final rawSrvOpId = jsonMap['server_operation_id']?.toString().trim();
    // Preserve null for legacy records without idempotency_key
    final rawIdem = jsonMap['idempotency_key']?.toString().trim();
    final rawRepId = jsonMap['report_id']?.toString().trim();
    final rawSrvFp = jsonMap['server_document_fingerprint']?.toString().trim();
    final rawSampleDate = jsonMap['sample_date']?.toString().trim();
    final rawStatus = jsonMap['status']?.toString().trim() ?? 'uncertain_timeout';
    const allowed = {
      'in_flight',
      'uncertain_timeout',
      'server_processing',
      'awaiting_user_review',
      'mismatch_blocked',
      'error',
    };
    final rawHashes = jsonMap['file_hashes'];
    final hashes = rawHashes is List
        ? rawHashes.map((e) => e.toString().trim()).where((e) => e.isNotEmpty).toList()
        : <String>[];
    final rawNames = jsonMap['filenames'];
    final names = rawNames is List
        ? rawNames.map((e) => e.toString()).toList()
        : <String>[];
    final rawMimes = jsonMap['file_mime_types'];
    final mimes = rawMimes is List
        ? rawMimes.map((e) => e.toString()).toList()
        : <String>[];
    final rawObsIds = jsonMap['baseline_observation_ids'];
    final obsIds = rawObsIds is List
        ? rawObsIds.map((e) => e.toString()).toList()
        : <String>[];

    List<VisionOcrMarkerItem> parseMarkers(dynamic raw) {
      if (raw is! List) return const [];
      return raw
          .whereType<Map>()
          .map((m) => VisionOcrMarkerItem.fromJson(Map<String, dynamic>.from(m)))
          .toList();
    }

    final rawDocs = jsonMap['documents'];
    final docs = rawDocs is List
        ? rawDocs
            .whereType<Map>()
            .map((d) => LabDocumentStatusSummary.fromJson(Map<String, dynamic>.from(d)))
            .toList()
        : const <LabDocumentStatusSummary>[];

    return PendingLabOcrOperation(
      patientId: pid,
      cycleId: (rawCycle != null && rawCycle.isNotEmpty) ? rawCycle : null,
      operationId: opId,
      serverOperationId:
          (rawSrvOpId != null && rawSrvOpId.isNotEmpty) ? rawSrvOpId : null,
      idempotencyKey:
          (rawIdem != null && rawIdem.isNotEmpty) ? rawIdem : null,
      reportId: (rawRepId != null && rawRepId.isNotEmpty) ? rawRepId : null,
      batchFingerprint: fp,
      serverDocumentFingerprint:
          (rawSrvFp != null && rawSrvFp.isNotEmpty) ? rawSrvFp : null,
      fileHashes: hashes,
      filenames: names,
      fileMimeTypes: mimes,
      fileCount: (jsonMap['file_count'] as num?)?.toInt() ?? names.length,
      isCorrection: jsonMap['is_correction'] == true,
      sampleDate:
          (rawSampleDate != null && rawSampleDate.isNotEmpty) ? rawSampleDate : null,
      baselineKnown: jsonMap['baseline_known'] == true,
      baselineLedgerVersion: (jsonMap['baseline_ledger_version'] as num?)?.toInt() ?? 0,
      baselineObservationIds: obsIds,
      status: allowed.contains(rawStatus) ? rawStatus : 'uncertain_timeout',
      hasPartialErrors: jsonMap['has_partial_errors'] == true,
      confirmedMarkers: parseMarkers(jsonMap['confirmed_markers']),
      unconfirmedMarkers: parseMarkers(jsonMap['unconfirmed_markers']),
      documents: docs,
      startedAtUtc: jsonMap['started_at_utc']?.toString() ?? '',
      updatedAtUtc: jsonMap['updated_at_utc']?.toString() ?? '',
      lastError: jsonMap['last_error']?.toString(),
      errorCode: jsonMap['error_code']?.toString(),
    );
  }
}

/// Encrypted patient-scoped pending operation for an explicit Mode 2 activity response
/// (`POST /api/v1/vitals/mode2/workout-response`) (C3-C1).
/// Persists the stable `idempotency_key` and exact original triggering context inside the
/// encrypted per-patient Vault (NEVER plaintext SharedPreferences) so retries, token refreshes,
/// timeouts, and app restarts preserve exact identity without duplicating AI calls.
class PendingMode2ResponseOperation {
  final String patientId;
  final String? cycleId;
  final String idempotencyKey;
  final bool isWorkout;
  final String? sessionId;
  final int triggerPulse;
  final int? baselinePulse;
  final int? spo2;
  final String measuredAtUtc;
  final String? source;
  final bool? isSimulated;
  final String? userMessage;
  final String? symptoms;
  final String status; // 'in_flight' | 'timeout_uncertain' | 'retry_ready' | 'in_flight_conflict' | 'conflict_blocked' | 'validation_rejected'
  final String createdAtUtc;
  final String updatedAtUtc;
  final String? lastError;
  final String? errorCode;
  final int retryCount;
  final String? serverEpisodeId;

  const PendingMode2ResponseOperation({
    required this.patientId,
    this.cycleId,
    required this.idempotencyKey,
    required this.isWorkout,
    this.sessionId,
    required this.triggerPulse,
    this.baselinePulse,
    this.spo2,
    required this.measuredAtUtc,
    this.source,
    this.isSimulated,
    this.userMessage,
    this.symptoms,
    required this.status,
    required this.createdAtUtc,
    required this.updatedAtUtc,
    this.lastError,
    this.errorCode,
    this.retryCount = 0,
    this.serverEpisodeId,
  });

  bool get isProvenanceSimulated {
    final norm = source?.trim().toLowerCase();
    return isSimulated == true || norm == 'test_chip' || norm == 'simulated';
  }

  bool get isRetryable =>
      !isProvenanceSimulated &&
      (status == 'in_flight' ||
          status == 'timeout_uncertain' ||
          status == 'retry_ready' ||
          status == 'in_flight_conflict');

  bool get isBlocked =>
      isProvenanceSimulated ||
      status == 'conflict_blocked' ||
      status == 'validation_rejected';

  DateTime? get measuredAtDateTime => DateTime.tryParse(measuredAtUtc)?.toUtc();

  PendingMode2ResponseOperation copyWith({
    String? cycleId,
    String? sessionId,
    String? status,
    String? updatedAtUtc,
    String? lastError,
    String? errorCode,
    int? retryCount,
    String? serverEpisodeId,
    bool clearLastError = false,
  }) {
    return PendingMode2ResponseOperation(
      patientId: patientId,
      cycleId: cycleId ?? this.cycleId,
      idempotencyKey: idempotencyKey,
      isWorkout: isWorkout,
      sessionId: sessionId ?? this.sessionId,
      triggerPulse: triggerPulse,
      baselinePulse: baselinePulse,
      spo2: spo2,
      measuredAtUtc: measuredAtUtc,
      source: source,
      isSimulated: isSimulated,
      userMessage: userMessage,
      symptoms: symptoms,
      status: status ?? this.status,
      createdAtUtc: createdAtUtc,
      updatedAtUtc: updatedAtUtc ?? this.updatedAtUtc,
      lastError: clearLastError ? null : (lastError ?? this.lastError),
      errorCode: clearLastError ? null : (errorCode ?? this.errorCode),
      retryCount: retryCount ?? this.retryCount,
      serverEpisodeId: serverEpisodeId ?? this.serverEpisodeId,
    );
  }

  Map<String, dynamic> toJson() => {
        'patient_id': patientId,
        if (cycleId != null && cycleId!.trim().isNotEmpty) 'cycle_id': cycleId!.trim(),
        'idempotency_key': idempotencyKey,
        'is_workout': isWorkout,
        if (sessionId != null && sessionId!.trim().isNotEmpty) 'session_id': sessionId!.trim(),
        'trigger_pulse': triggerPulse,
        if (baselinePulse != null) 'baseline_pulse': baselinePulse,
        if (spo2 != null) 'spo2': spo2,
        'measured_at_utc': measuredAtUtc,
        if (source != null && source!.trim().isNotEmpty) 'source': source!.trim(),
        if (isSimulated != null) 'is_simulated': isSimulated,
        if (userMessage != null && userMessage!.trim().isNotEmpty)
          'user_message': userMessage!.trim(),
        if (symptoms != null && symptoms!.trim().isNotEmpty)
          'symptoms': symptoms!.trim(),
        'status': status,
        'created_at_utc': createdAtUtc,
        'updated_at_utc': updatedAtUtc,
        if (lastError != null) 'last_error': lastError,
        if (errorCode != null) 'error_code': errorCode,
        'retry_count': retryCount,
        if (serverEpisodeId != null && serverEpisodeId!.trim().isNotEmpty)
          'server_episode_id': serverEpisodeId!.trim(),
      };

  static PendingMode2ResponseOperation? fromJson(Map<dynamic, dynamic> jsonMap) {
    final pid = jsonMap['patient_id']?.toString().trim() ?? '';
    final idem = jsonMap['idempotency_key']?.toString().trim() ?? '';
    final measured = jsonMap['measured_at_utc']?.toString().trim() ?? '';
    final triggerPulse = (jsonMap['trigger_pulse'] as num?)?.toInt();
    final isWorkoutRaw = jsonMap['is_workout'];
    if (pid.isEmpty ||
        idem.isEmpty ||
        measured.isEmpty ||
        triggerPulse == null ||
        isWorkoutRaw is! bool) {
      return null;
    }
    final rawCycle = jsonMap['cycle_id']?.toString().trim();
    final rawSession = jsonMap['session_id']?.toString().trim();
    final rawStatus = jsonMap['status']?.toString().trim() ?? 'timeout_uncertain';
    const allowed = {
      'in_flight',
      'timeout_uncertain',
      'retry_ready',
      'in_flight_conflict',
      'conflict_blocked',
      'validation_rejected',
    };
    final rawUserMessage = jsonMap['user_message']?.toString().trim();
    final rawSymptoms = jsonMap['symptoms']?.toString().trim();
    final rawEpisodeId = jsonMap['server_episode_id']?.toString().trim();
    final rawSource = jsonMap['source']?.toString().trim();
    final rawIsSimulated = jsonMap['is_simulated'];
    return PendingMode2ResponseOperation(
      patientId: pid,
      cycleId: (rawCycle != null && rawCycle.isNotEmpty) ? rawCycle : null,
      idempotencyKey: idem,
      isWorkout: isWorkoutRaw,
      sessionId: (rawSession != null && rawSession.isNotEmpty) ? rawSession : null,
      triggerPulse: triggerPulse,
      baselinePulse: (jsonMap['baseline_pulse'] as num?)?.toInt(),
      spo2: (jsonMap['spo2'] as num?)?.toInt(),
      measuredAtUtc: measured,
      // Strictly preserve null for legacy pending records without provenance (never fabricate watch_sensor / false!)
      source: (rawSource != null && rawSource.isNotEmpty) ? rawSource : null,
      isSimulated: rawIsSimulated is bool ? rawIsSimulated : null,
      userMessage: (rawUserMessage != null && rawUserMessage.isNotEmpty)
          ? rawUserMessage
          : null,
      symptoms:
          (rawSymptoms != null && rawSymptoms.isNotEmpty) ? rawSymptoms : null,
      status: allowed.contains(rawStatus) ? rawStatus : 'timeout_uncertain',
      createdAtUtc: jsonMap['created_at_utc']?.toString() ?? '',
      updatedAtUtc: jsonMap['updated_at_utc']?.toString() ?? '',
      lastError: jsonMap['last_error']?.toString(),
      errorCode: jsonMap['error_code']?.toString(),
      retryCount: (jsonMap['retry_count'] as num?)?.toInt() ?? 0,
      serverEpisodeId: (rawEpisodeId != null && rawEpisodeId.isNotEmpty)
          ? rawEpisodeId
          : null,
    );
  }
}

/// Encrypted patient-scoped metadata for an active, prepared, failed, or interrupted
/// Primary Consilium / Neo Reassessment execution (C4-D.2).
/// Persisted strictly inside the encrypted per-patient Vault (never SharedPreferences)
/// so app backgrounding, cold restarts, and network drops recover technical progress
/// without launching a duplicate 10-model cascade.
@immutable
class PendingConsiliumOperation {
  final String patientId;
  final String cycleId;
  final String idempotencyKey;
  /// Technical status:
  /// - `launching`: user tapped LAUNCH CONSILIUM
  /// - `in_flight`: server lease active / executing
  /// - `prepared`: Neo Reassessment prepared (`prepared != completed`)
  /// - `uncertain_timeout`: client timed out / disconnected; server status pending verification
  /// - `failed`: server attempt failed (`primary_consilium_status == 'failed'`)
  /// - `interrupted`: server attempt interrupted (`primary_consilium_status == 'interrupted'`)
  /// - `completed`: consilium completed and reports persisted
  final String status;
  final String stage;
  final List<String> completedSpecialists;
  final bool deputyCompleted;
  final bool chiefCompleted;
  final String? failedStage;
  final String? errorCode;
  final String? lastError;
  final bool isNeoReassessment;
  final String startedAtUtc;
  final String updatedAtUtc;

  const PendingConsiliumOperation({
    required this.patientId,
    required this.cycleId,
    required this.idempotencyKey,
    this.status = 'in_flight',
    this.stage = 'specialists_running',
    this.completedSpecialists = const [],
    this.deputyCompleted = false,
    this.chiefCompleted = false,
    this.failedStage,
    this.errorCode,
    this.lastError,
    this.isNeoReassessment = false,
    required this.startedAtUtc,
    required this.updatedAtUtc,
  });

  PendingConsiliumOperation copyWith({
    String? cycleId,
    String? idempotencyKey,
    String? status,
    String? stage,
    List<String>? completedSpecialists,
    bool? deputyCompleted,
    bool? chiefCompleted,
    String? failedStage,
    bool clearFailedStage = false,
    String? errorCode,
    bool clearErrorCode = false,
    String? lastError,
    bool clearLastError = false,
    bool? isNeoReassessment,
    String? updatedAtUtc,
  }) {
    return PendingConsiliumOperation(
      patientId: patientId,
      cycleId: cycleId ?? this.cycleId,
      idempotencyKey: idempotencyKey ?? this.idempotencyKey,
      status: status ?? this.status,
      stage: stage ?? this.stage,
      completedSpecialists: completedSpecialists ?? this.completedSpecialists,
      deputyCompleted: deputyCompleted ?? this.deputyCompleted,
      chiefCompleted: chiefCompleted ?? this.chiefCompleted,
      failedStage:
          clearFailedStage ? null : (failedStage ?? this.failedStage),
      errorCode: clearErrorCode ? null : (errorCode ?? this.errorCode),
      lastError: clearLastError ? null : (lastError ?? this.lastError),
      isNeoReassessment: isNeoReassessment ?? this.isNeoReassessment,
      startedAtUtc: startedAtUtc,
      updatedAtUtc: updatedAtUtc ?? this.updatedAtUtc,
    );
  }

  Map<String, dynamic> toJson() => {
        'patient_id': patientId,
        'cycle_id': cycleId,
        'idempotency_key': idempotencyKey,
        'status': status,
        'stage': stage,
        'completed_specialists': completedSpecialists,
        'deputy_completed': deputyCompleted,
        'chief_completed': chiefCompleted,
        if (failedStage != null && failedStage!.trim().isNotEmpty)
          'failed_stage': failedStage!.trim(),
        if (errorCode != null && errorCode!.trim().isNotEmpty)
          'error_code': errorCode!.trim(),
        if (lastError != null && lastError!.trim().isNotEmpty)
          'last_error': lastError,
        'is_neo_reassessment': isNeoReassessment,
        'started_at_utc': startedAtUtc,
        'updated_at_utc': updatedAtUtc,
      };

  static PendingConsiliumOperation? fromJson(Map<dynamic, dynamic> jsonMap) {
    final pid = jsonMap['patient_id']?.toString().trim() ?? '';
    final cid = jsonMap['cycle_id']?.toString().trim() ?? '';
    final idem = jsonMap['idempotency_key']?.toString().trim() ?? '';
    if (pid.isEmpty || cid.isEmpty || idem.isEmpty) return null;
    final rawStatus =
        jsonMap['status']?.toString().trim() ?? 'uncertain_timeout';
    const allowedStatuses = {
      'idle',
      'launching',
      'running',
      'in_flight',
      'prepared',
      'uncertain_timeout',
      'failed',
      'interrupted',
      'completed',
    };
    final normalizedStatus = allowedStatuses.contains(rawStatus)
        ? rawStatus
        : 'uncertain_timeout';
    final rawStage = jsonMap['stage']?.toString().trim();
    final rawSpecs = jsonMap['completed_specialists'];
    final List<String> specs = rawSpecs is List
        ? rawSpecs
            .map((e) => e?.toString().trim() ?? '')
            .where((s) => s.isNotEmpty)
            .toList(growable: false)
        : const [];
    final rawFailedStage = jsonMap['failed_stage']?.toString().trim();
    final rawErrorCode = jsonMap['error_code']?.toString().trim();
    final rawLastError = jsonMap['last_error']?.toString();
    return PendingConsiliumOperation(
      patientId: pid,
      cycleId: cid,
      idempotencyKey: idem,
      status: normalizedStatus,
      stage: (rawStage != null && rawStage.isNotEmpty)
          ? rawStage
          : normalizedStatus,
      completedSpecialists: specs,
      deputyCompleted: jsonMap['deputy_completed'] == true,
      chiefCompleted: jsonMap['chief_completed'] == true,
      failedStage: (rawFailedStage != null && rawFailedStage.isNotEmpty)
          ? rawFailedStage
          : null,
      errorCode: (rawErrorCode != null && rawErrorCode.isNotEmpty)
          ? rawErrorCode
          : null,
      lastError: (rawLastError != null && rawLastError.isNotEmpty)
          ? rawLastError
          : null,
      isNeoReassessment: jsonMap['is_neo_reassessment'] == true,
      startedAtUtc: jsonMap['started_at_utc']?.toString() ?? '',
      updatedAtUtc: jsonMap['updated_at_utc']?.toString() ?? '',
    );
  }
}

class VaultService extends ChangeNotifier {
  // Your data for Atlas
  final Map<String, dynamic> _data = {
    "health_systems": {
      "cvs": {
        "name": "Cardiovascular",
        "completeness": 0.0,
        "color": "0xFFFF0000",
        "markers": {
          "smart_watch": {
            "workout_sessions": <Map<String, dynamic>>[],
            "heart_rate_samples": <Map<String, dynamic>>[],
            "workout_context": <String, dynamic>{},
            "workout_analysis_reports": <Map<String, dynamic>>[],
          }
        }
      },
      "gi_tract": {"name": "GI Tract", "completeness": 0.0, "color": "0xFFFFA500", "markers": {}},
      "respiratory": {"name": "Respiratory", "completeness": 0.0, "color": "0xFF00FFFF", "markers": {}},
      "nervous": {"name": "Nervous", "completeness": 0.0, "color": "0xFF8A2BE2", "markers": {}},
      "musculoskeletal": {"name": "Musculoskeletal", "completeness": 0.0, "color": "0xFFB0C4DE", "markers": {}},
      "kidneys": {"name": "Renal", "completeness": 0.0, "color": "0xFF0000FF", "markers": {}},
      "immune": {"name": "Immune and Blood", "completeness": 0.0, "color": "0xFF32CD32", "markers": {}},
      "endocrine": {"name": "Endocrine", "completeness": 0.0, "color": "0xFFEE82EE", "markers": {}},
    }
  };

  // C3-C2.2: Separated internal unread causes whose union drives the red badge.
  // Keeping local, routine-question, and general server-curator unread states
  // distinct ensures viewing one source never silently erases another.
  bool _hasLocalUnreadAthenaMessage = false;
  bool _hasUnreadRoutineQuestion = false;
  bool _hasUnreadCuratorMessage = false;

  bool get hasLocalUnreadAthenaMessage => _hasLocalUnreadAthenaMessage;
  bool get hasUnreadRoutineQuestion => _hasUnreadRoutineQuestion;
  bool get hasUnreadCuratorMessage => _hasUnreadCuratorMessage;
  bool get hasUnreadAthenaMessage =>
      _hasLocalUnreadAthenaMessage ||
      _hasUnreadRoutineQuestion ||
      _hasUnreadCuratorMessage;

  static const int _maxTrackedSeenIdsPerCycle = 64;

  // C3-C2: Encrypted per-patient, per-cycle seen-marker for server routine questions.
  // Maps cycleId -> last seen server `activeRoutineQuestionId` so `unread` is
  // strictly separated from `unanswered` across polls, app resume, and app restarts.
  final Map<String, String> _seenRoutineQuestionIdByCycle = {};
  final Map<String, List<String>> _seenRoutineQuestionIdsHistoryByCycle = {};
  String? _latestKnownActiveRoutineQuestionId;
  String? _latestKnownRoutineQuestionCycleId;

  // C3-C2.2: Encrypted per-patient, per-cycle seen-marker for all server-originated
  // Athena ('curator') messages (`latest_curator_message_id` / `message_id`).
  // Maps cycleId -> last confirmed displayed curator message_id (opaque IDs only,
  // zero medical text, never compared lexicographically).
  final Map<String, String> _seenCuratorMessageIdByCycle = {};
  // Bounded per-cycle history of confirmed seen opaque curator message_ids so
  // stale GET /cascade/status responses returning an older already-seen ID never
  // re-enable the unread badge.
  final Map<String, List<String>> _seenCuratorMessageIdsHistoryByCycle = {};
  String? _latestKnownCuratorMessageId;
  String? _latestKnownCuratorMessageCycleId;

  String? getSeenRoutineQuestionId(String? cycleId) {
    final normalized = cycleId?.trim();
    if (normalized == null || normalized.isEmpty) return null;
    return _seenRoutineQuestionIdByCycle[normalized];
  }

  Map<String, String> get seenRoutineQuestionIdsByCycle =>
      Map.unmodifiable(_seenRoutineQuestionIdByCycle);

  String? get latestKnownActiveRoutineQuestionId =>
      _latestKnownActiveRoutineQuestionId;

  String? get latestKnownRoutineQuestionCycleId =>
      _latestKnownRoutineQuestionCycleId;

  String? getSeenCuratorMessageId(String? cycleId) {
    final normalized = cycleId?.trim();
    if (normalized == null || normalized.isEmpty) return null;
    return _seenCuratorMessageIdByCycle[normalized];
  }

  Map<String, String> get seenCuratorMessageIdsByCycle =>
      Map.unmodifiable(_seenCuratorMessageIdByCycle);

  String? get latestKnownCuratorMessageId => _latestKnownCuratorMessageId;

  String? get latestKnownCuratorMessageCycleId =>
      _latestKnownCuratorMessageCycleId;

  bool isRoutineQuestionSeen(String? cycleId, String? questionId) {
    final normalizedCycle = cycleId?.trim();
    final normalizedQuestion = questionId?.trim();
    if (normalizedCycle == null ||
        normalizedCycle.isEmpty ||
        normalizedQuestion == null ||
        normalizedQuestion.isEmpty) {
      return false;
    }
    if (_seenRoutineQuestionIdByCycle[normalizedCycle] == normalizedQuestion) {
      return true;
    }
    final history = _seenRoutineQuestionIdsHistoryByCycle[normalizedCycle];
    return history != null && history.contains(normalizedQuestion);
  }

  bool isCuratorMessageSeen(String? cycleId, String? messageId) {
    final normalizedCycle = cycleId?.trim();
    final normalizedMsg = messageId?.trim();
    if (normalizedCycle == null ||
        normalizedCycle.isEmpty ||
        normalizedMsg == null ||
        normalizedMsg.isEmpty) {
      return false;
    }
    if (_seenCuratorMessageIdByCycle[normalizedCycle] == normalizedMsg) {
      return true;
    }
    final history = _seenCuratorMessageIdsHistoryByCycle[normalizedCycle];
    return history != null && history.contains(normalizedMsg);
  }

  /// NOTIF-01: Read-only snapshot of already-seen curator message IDs for [cycleId]
  /// so native Android notification deduplication reuses VaultService directly
  /// without creating any parallel seen-state registry.
  Set<String> getSeenCuratorMessageIds(String? cycleId) {
    final normalizedCycle = cycleId?.trim() ?? '';
    if (normalizedCycle.isEmpty) return const <String>{};
    final out = <String>{};
    final primary = _seenCuratorMessageIdByCycle[normalizedCycle]?.trim();
    if (primary != null && primary.isNotEmpty) {
      out.add(primary);
    }
    final history = _seenCuratorMessageIdsHistoryByCycle[normalizedCycle];
    if (history != null) {
      for (final id in history) {
        final clean = id.trim();
        if (clean.isNotEmpty) out.add(clean);
      }
    }
    return Set<String>.unmodifiable(out);
  }

  /// NOTIF-01: Optional observer notified strictly after [markCuratorMessagesSeen]
  /// confirms displayed message IDs for `(patientId, cycleId)`.
  void Function(String patientId, String cycleId, List<String> messageIds)?
      onCuratorMessagesSeenCallback;

  void _recordSeenIdInBoundedHistory(
    Map<String, List<String>> map,
    String cycleId,
    String opaqueId,
  ) {
    final list = map.putIfAbsent(cycleId, () => <String>[]);
    list.remove(opaqueId);
    list.add(opaqueId);
    if (list.length > _maxTrackedSeenIdsPerCycle) {
      list.removeRange(0, list.length - _maxTrackedSeenIdsPerCycle);
    }
  }

  // Storage for Curator chat history
  final List<Map<String, String>> _curatorChatHistory = [];
  final Map<String, List<Map<String, String>>> _curatorChatHistoryByThreadId = {};
  final List<AthenaChatThreadRecord> _athenaChatThreads = [];
  String? _selectedAthenaChatId;
  String? _activeWeeklyChatId;
  String? _activeEmergencyChatId;
  bool _weeklyRolloverPending = false;
  String _weeklyRolloverStatus = 'idle';
  AthenaDailyQuotaStatusResponse? _athenaDailyQuotaStatus;
  PendingAthenaChatMessage? _pendingAthenaChatMessage;
  PendingWeeklyOperation? _pendingWeeklyOperation;
  PendingEcgOperation? _pendingEcgOperation;
  PendingLabOcrOperation? _pendingLabOcrOperation;
  PendingMode2ResponseOperation? _pendingMode2ResponseOperation;

  // System folders + Training sandbox + New shelves according to cascade plan + DEDICATED FOLDER FOR NOTES
  final Map<String, Map<String, dynamic>> _systemFolders = {
    'respiratory': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'immune': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'cvs': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'gi_tract': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'kidneys': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'endocrine': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'nervous': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'musculoskeletal': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },

    // COMMON FOLDER FOR MAIN MODELS (4 new shelves at the top of the interface)
    'core_cascade': {
      'flash_general_shelf': 'Waiting for Gemini Flash output...',
      'flash_training_shelf': 'Gemini Flash deficiency logs...',
      'pro_general_shelf': 'Waiting for Gemini Pro output...',
      'pro_training_shelf': 'Gemini Pro deficiency logs...',
    },

    // DEDICATED FOLDER FOR NOTES MIRRORING
    'notes_export': <String, dynamic>{},

    'global': {'labs': <String, dynamic>{}},
    'training_sandbox': {
      'raw_predictions': [],
      'missing_data': [],
      'risk_analysis': "PENDING...",
    },
  };

  String? _selectedSystem;

  final IVaultStorage _storage;
  AuthSessionManager? _authSessionManager;
  String? _activePatientId;
  int _sessionEpoch = 0;
  int _hydrationRevision = 0;
  LegacyVaultStatus _legacyVaultStatus = LegacyVaultStatus.none;
  bool _isInitialized = false;
  bool _isLoadingPatientVault = false;
  bool _isDisposed = false;

  /// Monotonic write sequence counter across instances.
  static int _writeSequence = 0;

  /// Chains of pending/active writes per storage key to guarantee sequential execution across instances.
  static final Map<String, Future<void>> _writeChains = {};

  /// Tracks highest committed write sequence number per storage key to prevent stale overwrites across instances.
  static final Map<String, int> _lastCommittedSeqByKey = {};

  /// Map of errors by storage key to ensure independent error accounting across keys.
  static final Map<String, Object> _persistenceErrorsByKey = {};

  Future<void>? _initFuture;
  Future<void>? get initFuture => _initFuture;

  String? get activePatientId => _activePatientId;
  bool get isAuthenticated => _activePatientId != null;
  int get sessionEpoch => _sessionEpoch;
  int get hydrationRevision => _hydrationRevision;

  /// Reads a patient-scoped encrypted auxiliary JSON record from [IVaultStorage]
  /// (used by S3 HealthConnectSyncService for per-patient ChangesToken & sync cursor).
  Future<Map<String, dynamic>> readPatientScopedAuxState(
    String namespace, {
    String? patientIdOverride,
  }) async {
    final pid = (patientIdOverride ?? _activePatientId)?.trim();
    if (pid == null || pid.isEmpty) return const <String, dynamic>{};
    final key = 'aegis_aux_${sha256Hex('$pid|$namespace').substring(0, 32)}';
    try {
      return await _storage.loadPatientVault(key);
    } catch (e) {
      debugPrint('[VaultService] Warning: failed to read aux state "$namespace": $e');
      return const <String, dynamic>{};
    }
  }

  /// Writes (or clears when [data] is null/empty) a patient-scoped encrypted auxiliary JSON record.
  Future<void> writePatientScopedAuxState(
    String namespace,
    Map<String, dynamic>? data, {
    String? patientIdOverride,
  }) async {
    final pid = (patientIdOverride ?? _activePatientId)?.trim();
    if (pid == null || pid.isEmpty) return;
    final key = 'aegis_aux_${sha256Hex('$pid|$namespace').substring(0, 32)}';
    try {
      if (data == null || data.isEmpty) {
        await _storage.clearPatientVault(key);
      } else {
        await _storage.savePatientVault(key, data);
      }
    } catch (e) {
      debugPrint('[VaultService] Warning: failed to write aux state "$namespace": $e');
    }
  }

  // Client-facing Primary Consilium reports
  final Map<String, ClientModelReportResponse> _clientSystemReports = {};
  ClientModelReportResponse? _clientOverallReport;
  bool _isConsiliumCompleted = false;
  String? _consiliumCycleId;
  final Map<String, Map<String, dynamic>> _consiliumHistory = {};

  // C4-D.2: Cycle-scoped navigation separation between clinical completion and Dashboard open
  String? _consiliumAwaitingDashboardOpenCycleId;
  final Map<String, bool> _dashboardOpenConfirmedByCycle = {};
  PendingConsiliumOperation? _pendingConsiliumOperation;

  String? get consiliumAwaitingDashboardOpenCycleId =>
      _consiliumAwaitingDashboardOpenCycleId;
  Map<String, bool> get dashboardOpenConfirmedByCycle =>
      Map<String, bool>.unmodifiable(_dashboardOpenConfirmedByCycle);
  PendingConsiliumOperation? get pendingConsiliumOperation =>
      (_pendingConsiliumOperation != null &&
              (_activePatientId == null ||
                  _pendingConsiliumOperation!.patientId == _activePatientId))
          ? _pendingConsiliumOperation
          : null;

  // Stage 8B / NEO-03: Neo Reassessment State
  bool _isNeoReassessment = false;
  bool _needsNeoWelcome = false;
  String? _neoPreviousCycleId;
  String? _neoReturningBannerDismissedCycleId;
  String? _neoPrefillSourceCycleId;
  final Map<String, List<Map<String, String>>> _archivedChatHistoryByCycle = {};

  // C4-G.4: Per-patient persisted Athena Briefing & First Dashboard Reveal state
  bool _hasSeenAthenaBriefing = false;
  bool _hasCompletedFirstDashboardReveal = false;
  bool _pendingCinematicDashboardReveal = false;

  bool get isNeoReassessment => _isNeoReassessment;
  bool get needsNeoWelcome => _needsNeoWelcome;
  String? get neoPreviousCycleId => _neoPreviousCycleId;
  String? get neoReturningBannerDismissedCycleId =>
      _neoReturningBannerDismissedCycleId;
  String? get neoPrefillSourceCycleId => _neoPrefillSourceCycleId;

  /// Authoritative returning-cycle eligibility for the NEO-03 Returning Cycle Banner
  /// on STEP 01 / 16. Strictly false on initial onboarding, after any decision
  /// (Keep/Edit/NEXT) in this cycle, or once M1/Consilium is finalized.
  bool get isReturningCycleBannerEligible {
    final String? activeCycle = _consiliumCycleId?.trim();
    if (!_isNeoReassessment || _isConsiliumCompleted || isAnamnesisSynced) {
      return false;
    }
    if (activeCycle == null || activeCycle.isEmpty) {
      return false;
    }
    if (_neoReturningBannerDismissedCycleId == activeCycle) {
      return false;
    }
    if (_draftServerVersion != null && _draftServerVersion! > 0) {
      return false;
    }
    if (_draftClientSequence > 0 || _draftConfirmedCard > 0) {
      return false;
    }
    return true;
  }

  /// Persists the user's dismissal of the Returning Cycle Banner for the current
  /// patient & cycle locally and optionally synchronizes the decision to Backend
  /// via the existing `PUT /api/v1/client/anamnesis/draft` pipeline.
  Future<void> dismissReturningCycleBanner({
    AegisApiClient? apiClient,
    AuthSessionManager? authSessionManager,
    bool syncToServer = true,
  }) async {
    final String? activeCycle = _consiliumCycleId?.trim();
    if (activeCycle == null || activeCycle.isEmpty) return;
    if (_neoReturningBannerDismissedCycleId != activeCycle) {
      _neoReturningBannerDismissedCycleId = activeCycle;
      await _persist();
      notifyListeners();
    }
    if (syncToServer &&
        _isNeoReassessment &&
        !isAnamnesisSynced &&
        _draftClientSequence == 0) {
      await enqueueConfirmedAnamnesisDraftSync(
        completedCard: _draftConfirmedCard,
        apiClient: apiClient,
        authSessionManager: authSessionManager,
      );
    }
  }
  Map<String, List<Map<String, String>>> get archivedChatHistoryByCycle =>
      Map.unmodifiable(_archivedChatHistoryByCycle);

  /// Persisted per-patient flag confirming the user completed the mandatory
  /// Athena Welcome HUD (`MEET ATHENA`). Backward-compatible with legacy
  /// `global['athena_welcomed'] == true`.
  bool get hasSeenAthenaBriefing =>
      _hasSeenAthenaBriefing ||
      _systemFolders['global']?['athena_welcomed'] == true;

  /// Persisted per-patient flag indicating the 1600 ms first-time Dashboard
  /// materialization has finished at least once.
  bool get hasCompletedFirstDashboardReveal =>
      _hasCompletedFirstDashboardReveal;

  /// Transient handoff armed when `OPEN HEALTH DASHBOARD` launches the
  /// first-time Core Shockwave transition from Consilium Active into Atlas.
  bool get hasPendingCinematicDashboardReveal =>
      _pendingCinematicDashboardReveal;

  void armPendingCinematicDashboardReveal() {
    _pendingCinematicDashboardReveal = true;
  }

  bool consumePendingCinematicDashboardReveal() {
    final bool wasArmed = _pendingCinematicDashboardReveal;
    _pendingCinematicDashboardReveal = false;
    return wasArmed;
  }

  /// Durably persists `hasSeenAthenaBriefing = true` for the active patient.
  /// Strictly patient- and sessionEpoch-fenced; never leaks across patients.
  Future<bool> markAthenaBriefingSeen({
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId.trim() != activeId) {
      return false;
    }
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) {
      return false;
    }
    final int capturedEpoch = _sessionEpoch;
    _hasSeenAthenaBriefing = true;
    _hasCompletedFirstDashboardReveal = true;
    _needsNeoWelcome = false;
    final global = _systemFolders['global'] ??= <String, dynamic>{};
    global['athena_welcomed'] = true;

    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
        if (_isDisposed ||
            _sessionEpoch != capturedEpoch ||
            _activePatientId != activeId) {
          return false;
        }
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  /// Durably persists completion of the 1600 ms first Dashboard materialization
  /// without marking `hasSeenAthenaBriefing` complete.
  Future<bool> markFirstDashboardRevealCompleted({
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId.trim() != activeId) {
      return false;
    }
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) {
      return false;
    }
    if (_hasCompletedFirstDashboardReveal) return true;
    final int capturedEpoch = _sessionEpoch;
    _hasCompletedFirstDashboardReveal = true;

    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != activeId) {
        return false;
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  void setNeedsNeoWelcome(bool value) {
    _needsNeoWelcome = value;
    _persist();
    notifyListeners();
  }

  void markNeoWelcomeShown() {
    _needsNeoWelcome = false;
    _persist();
    notifyListeners();
  }

  // Client-facing Weekly Consilium reports
  String? _activeWeeklySprintId;
  int? _activeWeeklySprintNumber;
  String? _activeWeeklyReportDate;
  ClientModelReportResponse? _activeWeeklyOverallReport;
  final Map<String, ClientModelReportResponse> _activeWeeklySystemReports = {};
  final Map<String, Map<String, dynamic>> _weeklyConsiliumHistory = {};
  final Set<String> _viewedReferralDocumentIds = {};

  String? get activeWeeklySprintId => _activeWeeklySprintId;
  int? get activeWeeklySprintNumber => _activeWeeklySprintNumber;
  String? get activeWeeklyReportDate => _activeWeeklyReportDate;
  ClientModelReportResponse? get activeWeeklyOverallReport => _activeWeeklyOverallReport;
  Map<String, ClientModelReportResponse> get activeWeeklySystemReports =>
      Map.unmodifiable(_activeWeeklySystemReports);
  Map<String, Map<String, dynamic>> get weeklyConsiliumHistory =>
      Map.unmodifiable(_weeklyConsiliumHistory);
  Set<String> get viewedReferralDocumentIds =>
      Set.unmodifiable(_viewedReferralDocumentIds);
  bool get isWeeklyConsiliumCompleted =>
      _activeWeeklyOverallReport != null && _activeWeeklySystemReports.length == 8;
  LegacyVaultStatus get legacyVaultStatus => _legacyVaultStatus;
  bool get hasQuarantinedLegacyData => _legacyVaultStatus == LegacyVaultStatus.quarantined;
  bool get isInitialized => _isInitialized;
  bool get isLoadingPatientVault => _isLoadingPatientVault;
  bool get isPatientVaultReady => _isInitialized && !_isLoadingPatientVault;

  /// Active medical cycle ID for onboarding progression (prefers server-confirmed M1 cycle).
  String? get activeOnboardingCycleId {
    final m1Cycle = _anamnesisCycleId?.trim();
    if (m1Cycle != null && m1Cycle.isNotEmpty) return m1Cycle;
    final consCycle = _consiliumCycleId?.trim();
    if (consCycle != null && consCycle.isNotEmpty) return consCycle;
    return null;
  }

  /// Whether Telemetry step was completed or explicitly skipped for [cycleId]
  /// (patient-isolated inside active patient's Vault and scoped to cycleId).
  bool isOnboardingTelemetryDoneForCycle([String? cycleId]) {
    final targetCycle = (cycleId ?? activeOnboardingCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return false;
    final global = _systemFolders['global'];
    if (global == null) return false;
    if (global['onboarding_telemetry_cycle_id']?.toString().trim() != targetCycle) {
      return false;
    }
    final status = global['onboarding_telemetry_status']?.toString();
    return status == 'completed' || status == 'skipped';
  }

  /// Whether Labs step was completed or explicitly skipped for [cycleId]
  /// (patient-isolated inside active patient's Vault and scoped to cycleId).
  /// C4-D.2: Extracted OCR markers (`_cachedLabLedgerState!.activeMarkers.isNotEmpty`)
  /// do NOT automatically complete the Labs step before the user explicitly confirms
  /// launching the consilium (`markOnboardingLabsDone` or `markConsiliumLaunchedForCycle`).
  bool isOnboardingLabsDoneForCycle([String? cycleId]) {
    final targetCycle = (cycleId ?? activeOnboardingCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return false;
    final global = _systemFolders['global'];
    if (global != null &&
        global['onboarding_labs_cycle_id']?.toString().trim() == targetCycle) {
      final status = global['onboarding_labs_status']?.toString();
      if (status == 'completed' || status == 'skipped') {
        return true;
      }
    }
    if (_consiliumAwaitingDashboardOpenCycleId == targetCycle) {
      return true;
    }
    if (getPendingConsiliumOperationForCycle(targetCycle) != null) {
      return true;
    }
    return false;
  }

  /// Returns true if Primary Consilium for [cycleId] was launched under the manual
  /// dashboard-confirmation contract (`Data & Consilium -> Consilium Active`) and is
  /// still waiting for the user's explicit `OPEN HEALTH DASHBOARD` confirmation.
  bool isConsiliumAwaitingDashboardOpenForCycle([String? cycleId]) {
    final targetCycle =
        (cycleId ?? _consiliumCycleId ?? activeOnboardingCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return false;
    if (_dashboardOpenConfirmedByCycle[targetCycle] == true) {
      return false;
    }
    if (_consiliumAwaitingDashboardOpenCycleId == targetCycle) {
      return true;
    }
    if (_dashboardOpenConfirmedByCycle.containsKey(targetCycle) &&
        _dashboardOpenConfirmedByCycle[targetCycle] == false) {
      return true;
    }
    return false;
  }

  /// Returns true if opening the Atlas Health Dashboard has been confirmed for [cycleId],
  /// or if [cycleId] is a legacy completed cycle without an unconfirmed manual-gate marker.
  /// Never mutates clinical `isConsiliumCompleted`.
  bool isDashboardOpenConfirmedForCycle([String? cycleId]) {
    final targetCycle =
        (cycleId ?? _consiliumCycleId ?? activeOnboardingCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return false;
    if (_dashboardOpenConfirmedByCycle.containsKey(targetCycle)) {
      return _dashboardOpenConfirmedByCycle[targetCycle] == true;
    }
    if (_consiliumAwaitingDashboardOpenCycleId == targetCycle) {
      return false;
    }
    // Legacy backward compatibility: completed cycles in pre-C4-D.2 Vault snapshots
    // without an explicit awaiting-dashboard marker open Atlas directly.
    if (_isConsiliumCompleted && _consiliumCycleId?.trim() == targetCycle) {
      return true;
    }
    return false;
  }

  /// Marks Primary Consilium as explicitly launched by the user for [cycleId]:
  /// - Completes/skips the laboratory onboarding step for [cycleId];
  /// - Sets `consilium_awaiting_dashboard_open_cycle_id = cycleId` and
  ///   `dashboard_open_confirmed_by_cycle[cycleId] = false`;
  /// - Persists `PendingConsiliumOperation` in the encrypted per-patient Vault.
  Future<bool> markConsiliumLaunchedForCycle({
    String? cycleId,
    bool? hasLabs,
    String? idempotencyKey,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId.trim() != activeId) {
      return false;
    }
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) {
      return false;
    }
    final targetCycle =
        (cycleId ?? activeOnboardingCycleId ?? _consiliumCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return false;

    final int capturedEpoch = _sessionEpoch;
    final bool effectiveHasLabs = hasLabs ??
        (_cachedLabLedgerState != null &&
            _cachedLabLedgerState!.cycleId.trim() == targetCycle &&
            _cachedLabLedgerState!.activeMarkers.isNotEmpty);

    final global = _systemFolders['global'] ??= <String, dynamic>{};
    global['onboarding_labs_cycle_id'] = targetCycle;
    global['onboarding_labs_status'] =
        effectiveHasLabs ? 'completed' : 'skipped';

    _consiliumAwaitingDashboardOpenCycleId = targetCycle;
    _dashboardOpenConfirmedByCycle[targetCycle] = false;

    final nowIso = DateTime.now().toUtc().toIso8601String();
    final resolvedIdemKey =
        (idempotencyKey != null && idempotencyKey.trim().isNotEmpty)
            ? idempotencyKey.trim()
            : 'run_primary_$targetCycle';
    final existingOp = getPendingConsiliumOperationForCycle(targetCycle);
    _pendingConsiliumOperation = PendingConsiliumOperation(
      patientId: activeId ?? existingOp?.patientId ?? 'guest',
      cycleId: targetCycle,
      idempotencyKey: resolvedIdemKey,
      status: existingOp?.status == 'completed' ? 'completed' : 'in_flight',
      stage: existingOp?.stage ?? 'specialists_running',
      completedSpecialists: existingOp?.completedSpecialists ?? const [],
      deputyCompleted: existingOp?.deputyCompleted ?? false,
      chiefCompleted: existingOp?.chiefCompleted ?? false,
      isNeoReassessment: _isNeoReassessment,
      startedAtUtc: existingOp?.startedAtUtc ?? nowIso,
      updatedAtUtc: nowIso,
    );

    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
        if (_isDisposed ||
            _sessionEpoch != capturedEpoch ||
            _activePatientId != activeId) {
          return false;
        }
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  /// C4-E.4: Safely rolls back an unstarted Consilium launch intent when the server
  /// rejects execution due to missing clinical readiness (`missing_vitals`,
  /// `invalid_vitals`, `missing_verified_labs`, `labs_processing`, `missing_anamnesis`),
  /// allowing RootGate to return directly to `Data & Consilium` or `Baseline Vitals`
  /// without trapping the user in `Consilium Active`.
  Future<bool> rollbackConsiliumLaunchForMissingReadiness({
    String? cycleId,
    bool resetTelemetry = false,
    String? expectedPatientId,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId.trim() != activeId) {
      return false;
    }
    final targetCycle =
        (cycleId ?? _consiliumCycleId ?? activeOnboardingCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return false;

    final int capturedEpoch = _sessionEpoch;
    final global = _systemFolders['global'] ??= <String, dynamic>{};
    if (global['onboarding_labs_cycle_id'] == targetCycle) {
      global.remove('onboarding_labs_status');
      global.remove('onboarding_labs_cycle_id');
    }
    if (resetTelemetry &&
        global['onboarding_telemetry_cycle_id'] == targetCycle) {
      global.remove('onboarding_telemetry_status');
      global.remove('onboarding_telemetry_cycle_id');
    }
    if (_consiliumAwaitingDashboardOpenCycleId == targetCycle &&
        !_isConsiliumCompleted) {
      _consiliumAwaitingDashboardOpenCycleId = null;
      _dashboardOpenConfirmedByCycle.remove(targetCycle);
    }
    if (_pendingConsiliumOperation != null &&
        _pendingConsiliumOperation!.cycleId == targetCycle &&
        !_isConsiliumCompleted) {
      _pendingConsiliumOperation = null;
    }

    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != activeId) {
        return false;
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  /// Explicitly records the user's manual confirmation to open the Atlas Health Dashboard
  /// (`OPEN HEALTH DASHBOARD`) for [cycleId]. Idempotent and patient/epoch-fenced.
  Future<bool> confirmDashboardOpenForCycle({
    String? cycleId,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId.trim() != activeId) {
      return false;
    }
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) {
      return false;
    }
    final targetCycle =
        (cycleId ?? _consiliumCycleId ?? activeOnboardingCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return false;

    final int capturedEpoch = _sessionEpoch;
    _dashboardOpenConfirmedByCycle[targetCycle] = true;
    if (_consiliumAwaitingDashboardOpenCycleId == targetCycle) {
      _consiliumAwaitingDashboardOpenCycleId = null;
    }
    if (_pendingConsiliumOperation != null &&
        _pendingConsiliumOperation!.cycleId == targetCycle) {
      _pendingConsiliumOperation = null;
    }

    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
        if (_isDisposed ||
            _sessionEpoch != capturedEpoch ||
            _activePatientId != activeId) {
          return false;
        }
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  PendingConsiliumOperation? getPendingConsiliumOperationForCycle(
      String? cycleId) {
    final op = pendingConsiliumOperation;
    if (op == null) return null;
    if (cycleId != null &&
        cycleId.trim().isNotEmpty &&
        op.cycleId != cycleId.trim()) {
      return null;
    }
    return op;
  }

  Future<bool> savePendingConsiliumOperation(
    PendingConsiliumOperation operation, {
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId.trim() != activeId) {
      return false;
    }
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) {
      return false;
    }
    if (activeId != null && operation.patientId != activeId) return false;
    final int capturedEpoch = _sessionEpoch;
    _pendingConsiliumOperation = operation;
    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  Future<bool> clearPendingConsiliumOperation({
    String? cycleId,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId.trim() != activeId) {
      return false;
    }
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) {
      return false;
    }
    if (_pendingConsiliumOperation == null) return true;
    if (cycleId != null &&
        cycleId.trim().isNotEmpty &&
        _pendingConsiliumOperation!.cycleId != cycleId.trim()) {
      return true;
    }
    final int capturedEpoch = _sessionEpoch;
    _pendingConsiliumOperation = null;
    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  /// Persists Telemetry completion or explicit skip bound to the active patient and cycle.
  Future<void> markOnboardingTelemetryDone({
    String? cycleId,
    bool skipped = false,
  }) async {
    final targetCycle = (cycleId ?? activeOnboardingCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return;
    _systemFolders['global']?['onboarding_telemetry_cycle_id'] = targetCycle;
    _systemFolders['global']?['onboarding_telemetry_status'] =
        skipped ? 'skipped' : 'completed';
    if (_systemFolders['global']?['server_missing_preparatory_vitals_cycle_id'] ==
        targetCycle) {
      _systemFolders['global']
          ?.remove('server_missing_preparatory_vitals_cycle_id');
    }
    await _persist();
    notifyListeners();
  }

  /// Persists Labs completion or explicit skip bound to the active patient and cycle.
  Future<void> markOnboardingLabsDone({
    String? cycleId,
    bool skipped = false,
  }) async {
    final targetCycle = (cycleId ?? activeOnboardingCycleId)?.trim();
    if (targetCycle == null || targetCycle.isEmpty) return;
    _systemFolders['global']?['onboarding_labs_cycle_id'] = targetCycle;
    _systemFolders['global']?['onboarding_labs_status'] =
        skipped ? 'skipped' : 'completed';
    await _persist();
    notifyListeners();
  }

  /// Synchronizes onboarding progression flags from authoritative backend cascade status
  /// while preserving strict patient attribution and cycle isolation.
  Future<bool> syncOnboardingStateFromServerStatus(
    ClientCascadeStatusResponse status, {
    String? expectedPatientId,
  }) async {
    if (_isDisposed) return false;
    if (expectedPatientId != null && _activePatientId != expectedPatientId) {
      return false;
    }
    final statusPatientId = status.patientId.trim();
    if (statusPatientId.isNotEmpty &&
        _activePatientId != null &&
        statusPatientId != _activePatientId) {
      return false;
    }
    final cycleId = status.activeCycleId?.trim();
    if (!status.hasActiveCycle || cycleId == null || cycleId.isEmpty) {
      return false;
    }
    if (_isNeoReassessment &&
        ((_neoPreviousCycleId != null && cycleId == _neoPreviousCycleId) ||
            !status.isNeoReassessment ||
            _consiliumHistory.containsKey(cycleId))) {
      return false;
    }

    bool changed = false;

    // Align cold-restart / cross-device Neo reassessment cycle metadata cleanly
    // without accepting old Cycle 1 M1 as Cycle 2 M1.
    if (status.isNeoReassessment && !status.isPrimaryConsiliumCompleted) {
      final global = _systemFolders['global'] ??= <String, dynamic>{};
      if (!_isNeoReassessment || _consiliumCycleId != cycleId) {
        if (_consiliumCycleId != null && _consiliumCycleId != cycleId) {
          _archiveAndResetAthenaStateForCycleSwitch(
            previousCycleId: _consiliumCycleId,
            newCycleId: cycleId,
          );
        }
        _isNeoReassessment = true;
        _consiliumCycleId = cycleId;
        _isConsiliumCompleted = false;
        global['age_confirmation'] = 'Confirmed';
        changed = true;
      }
      if (!status.hasPreparatoryAnamnesis &&
          _anamnesisSyncStatus == AnamnesisSyncStatus.synced &&
          _anamnesisCycleId != cycleId) {
        _anamnesisSyncStatus = AnamnesisSyncStatus.idle;
        _anamnesisCycleId = null;
        _anamnesisIntakeVersion = null;
        _anamnesisPayloadHash = null;
        _anamnesisSyncedAt = null;
        _anamnesisSyncError = null;
        changed = true;
      }
    }

    if (status.hasPreparatoryAnamnesis) {
      final bool pendingEdited = hasPendingM1EditedSinceSubmit;
      final bool pendingHashMismatch =
          _pendingM1Submission != null &&
          status.preparatoryAnamnesisPayloadHash != null &&
          status.preparatoryAnamnesisPayloadHash !=
              (_pendingM1Submission!.serverPayloadHash ??
                  _pendingM1Submission!.answersSnapshotHash);
      if (!pendingEdited && !pendingHashMismatch) {
        if (_anamnesisSyncStatus != AnamnesisSyncStatus.synced ||
            _anamnesisCycleId != cycleId) {
          _anamnesisSyncStatus = AnamnesisSyncStatus.synced;
          _anamnesisCycleId = cycleId;
          _anamnesisIntakeVersion =
              status.preparatoryAnamnesisVersion ?? _anamnesisIntakeVersion;
          _anamnesisPayloadHash =
              status.preparatoryAnamnesisPayloadHash ?? _anamnesisPayloadHash;
          _anamnesisSyncError = null;
          _pendingM1Submission = null;
          _m1PendingRecoveryCheck = false;
          _m1PendingRecoveryPatientId = null;
          _m1PendingRecoveryDraftHash = null;
          _systemFolders['global']?['age_confirmation'] = 'Confirmed';
          changed = true;
        }
      }
      if (status.hasPreparatoryEcg) {
        _systemFolders['global']?['server_has_preparatory_ecg_cycle_id'] = cycleId;
        if (status.hasPreparatoryVitals != false &&
            !isOnboardingTelemetryDoneForCycle(cycleId)) {
          _systemFolders['global']?['onboarding_telemetry_cycle_id'] = cycleId;
          _systemFolders['global']?['onboarding_telemetry_status'] = 'completed';
          changed = true;
        }
      } else if (_systemFolders['global']?['server_has_preparatory_ecg_cycle_id'] ==
          cycleId) {
        _systemFolders['global']?.remove('server_has_preparatory_ecg_cycle_id');
      }
      if (status.hasPreparatoryVitals == true) {
        _systemFolders['global']?['server_has_preparatory_vitals_cycle_id'] =
            cycleId;
        if (_systemFolders['global']
                ?['server_missing_preparatory_vitals_cycle_id'] ==
            cycleId) {
          _systemFolders['global']
              ?.remove('server_missing_preparatory_vitals_cycle_id');
        }
        if (!isOnboardingTelemetryDoneForCycle(cycleId)) {
          _systemFolders['global']?['onboarding_telemetry_cycle_id'] = cycleId;
          _systemFolders['global']?['onboarding_telemetry_status'] =
              status.hasPreparatoryEcg ? 'completed' : 'skipped';
          changed = true;
        }
      } else if (status.hasPreparatoryVitals == false ||
          status.consiliumMissingRequirements.contains('missing_vitals') ||
          status.consiliumMissingRequirements.contains('invalid_vitals')) {
        _systemFolders['global']
            ?['server_missing_preparatory_vitals_cycle_id'] = cycleId;
        if (_systemFolders['global']?['server_has_preparatory_vitals_cycle_id'] ==
            cycleId) {
          _systemFolders['global']
              ?.remove('server_has_preparatory_vitals_cycle_id');
        }
      }
      if (status.hasPreparatoryLabs) {
        _systemFolders['global']?['server_has_preparatory_labs_cycle_id'] = cycleId;
      } else if (_systemFolders['global']?['server_has_preparatory_labs_cycle_id'] ==
          cycleId) {
        _systemFolders['global']?.remove('server_has_preparatory_labs_cycle_id');
      }

      // C4-D.2: Do NOT mark onboarding_labs_status = 'completed' merely because
      // `status.hasPreparatoryLabs == true` (user may still be reviewing OCR markers or
      // adding pages on Data & Consilium). Only auto-advance past Labs when the server
      // confirms Primary Consilium has already been launched, is in-flight, is prepared,
      // failed/interrupted, or completed for this cycle.
      final bool isServerConsiliumActiveOrConcluded =
          status.isPrimaryConsiliumInFlight ||
          status.isPrimaryConsiliumCompleted ||
          status.primaryConsiliumStatus == 'in_flight' ||
          status.primaryConsiliumStatus == 'prepared' ||
          status.primaryConsiliumStatus == 'completed' ||
          status.primaryConsiliumStatus == 'failed' ||
          status.primaryConsiliumStatus == 'interrupted' ||
          (status.isNeoReassessment &&
              (status.reassessmentStatus == 'prepared' ||
                  status.reassessmentStatus == 'activated'));

      if (isServerConsiliumActiveOrConcluded) {
        if (!isOnboardingTelemetryDoneForCycle(cycleId)) {
          _systemFolders['global']?['onboarding_telemetry_cycle_id'] = cycleId;
          _systemFolders['global']?['onboarding_telemetry_status'] =
              status.hasPreparatoryEcg ? 'completed' : 'skipped';
          changed = true;
        }
        if (!isOnboardingLabsDoneForCycle(cycleId)) {
          _systemFolders['global']?['onboarding_labs_cycle_id'] = cycleId;
          _systemFolders['global']?['onboarding_labs_status'] =
              status.hasPreparatoryLabs ? 'completed' : 'skipped';
          changed = true;
        }
      }

      if (status.isPrimaryConsiliumInFlight ||
          status.primaryConsiliumStatus == 'in_flight' ||
          status.isNeoPreparedAwaitingActivation ||
          status.isPrimaryConsiliumFailedOrInterrupted) {
        if (status.isPrimaryConsiliumInFlight ||
            status.primaryConsiliumStatus == 'in_flight' ||
            status.isNeoPreparedAwaitingActivation) {
          if (_dashboardOpenConfirmedByCycle[cycleId] != true) {
            if (_consiliumAwaitingDashboardOpenCycleId != cycleId ||
                _dashboardOpenConfirmedByCycle[cycleId] != false) {
              _consiliumAwaitingDashboardOpenCycleId = cycleId;
              _dashboardOpenConfirmedByCycle[cycleId] = false;
              changed = true;
            }
          }
        }
        final String nowIso = DateTime.now().toUtc().toIso8601String();
        final existingOp = getPendingConsiliumOperationForCycle(cycleId);
        final String resolvedIdem = status.primaryConsiliumInFlightIdempotencyKey ??
            status.primaryConsiliumLastIdempotencyKey ??
            existingOp?.idempotencyKey ??
            'run_primary_$cycleId';
        _pendingConsiliumOperation = PendingConsiliumOperation(
          patientId: _activePatientId ?? statusPatientId,
          cycleId: cycleId,
          idempotencyKey: resolvedIdem,
          status: status.primaryConsiliumStatus,
          stage: status.primaryConsiliumStage,
          completedSpecialists: status.primaryConsiliumCompletedSpecialists,
          deputyCompleted: status.primaryConsiliumDeputyCompleted,
          chiefCompleted: status.primaryConsiliumChiefCompleted,
          failedStage: status.primaryConsiliumFailedStage,
          errorCode: status.primaryConsiliumErrorCode,
          isNeoReassessment: status.isNeoReassessment || _isNeoReassessment,
          startedAtUtc: existingOp?.startedAtUtc ??
              status.primaryConsiliumUpdatedAtUtc ??
              nowIso,
          updatedAtUtc: status.primaryConsiliumUpdatedAtUtc ?? nowIso,
        );
        changed = true;
      }
    }

    if (changed) {
      _hydrationRevision++;
      await _persist();
      notifyListeners();
    }
    return changed;
  }

  AnamnesisSyncStatus _anamnesisSyncStatus = AnamnesisSyncStatus.idle;
  String? _anamnesisCycleId;
  int? _anamnesisIntakeVersion;
  String? _anamnesisPayloadHash;
  DateTime? _anamnesisSyncedAt;
  String? _anamnesisSyncError;
  String? _m1InFlightStatusMessage;
  bool _isAnamnesisSyncing = false;
  bool _m1PendingRecoveryCheck = false;
  String? _m1PendingRecoveryPatientId;
  String? _m1PendingRecoveryDraftHash;
  PendingM1Submission? _pendingM1Submission;
  static int _idempotencyKeySeq = 0;

  static const Duration defaultM1RetryAfterDelay = Duration(seconds: 3);
  static const int defaultM1MaxStatusPolls = 8;

  bool get hasPendingM1Submission =>
      _pendingM1Submission != null &&
      _activePatientId != null &&
      _pendingM1Submission!.patientId == _activePatientId;

  PendingM1Submission? get pendingM1Submission =>
      hasPendingM1Submission ? _pendingM1Submission : null;

  String? get pendingM1IdempotencyKey => pendingM1Submission?.idempotencyKey;

  String? get anamnesisPayloadHash => _anamnesisPayloadHash;

  String? get m1InFlightStatusMessage => _m1InFlightStatusMessage;

  String? get m1RecoveryBlockerCode => pendingM1Submission?.lastBlockerCode;

  String? get m1RecoveryBlockerMessage =>
      pendingM1Submission?.lastBlockerMessage;

  bool get isM1InFlightOnServer =>
      _anamnesisSyncStatus == AnamnesisSyncStatus.inFlight ||
      pendingM1Submission?.state == 'in_flight';

  bool get hasPendingM1EditedSinceSubmit {
    final pending = pendingM1Submission;
    if (pending == null) return false;
    final current = buildAnamnesisAnswers();
    if (current == null) return true;
    final currentHash = computeCanonicalM1AnswersHash(current.toJson());
    return currentHash != pending.answersSnapshotHash;
  }

  // Stage 3: Server-side progressive Anamnesis Draft sync state (patient-isolated)
  int _draftClientSequence = 0;
  int? _draftServerVersion;
  int _draftConfirmedCard = 0;
  String? _draftLastSyncedHash;
  String? _draftPendingHash;
  int _draftPendingSequence = 0;
  String? _draftLastSyncError;
  bool _isDraftSyncInFlight = false;
  Future<void>? _activeDraftSyncFuture;
  bool _draftHasConflict = false;
  int? _draftConflictServerVersion;
  int _draftConflictServerSequence = 0;
  int _draftConflictServerCard = 0;
  Map<String, dynamic>? _draftConflictServerAnswers;
  String? _draftConflictServerHash;
  String? _draftConflictUpdatedAt;

  int get draftClientSequence => _draftClientSequence;
  int? get draftServerVersion => _draftServerVersion;
  int get draftConfirmedCard => _draftConfirmedCard;
  bool get hasPendingAnamnesisDraftSync =>
      _draftPendingHash != null && _draftPendingHash != _draftLastSyncedHash;
  bool get isDraftSyncInFlight => _isDraftSyncInFlight;
  String? get draftLastSyncError => _draftLastSyncError;
  bool get hasDraftSyncConflict => _draftHasConflict;
  int? get draftConflictServerVersion => _draftConflictServerVersion;
  int get draftConflictServerCard => _draftConflictServerCard;
  Map<String, dynamic>? get draftConflictServerAnswers =>
      _draftConflictServerAnswers != null
          ? Map<String, dynamic>.unmodifiable(_draftConflictServerAnswers!)
          : null;
  String? get draftConflictUpdatedAt => _draftConflictUpdatedAt;

  /// Current synchronization status of anamnesis with Aegis Server M1.
  AnamnesisSyncStatus get anamnesisSyncStatus => _anamnesisSyncStatus;

  /// Active medical cycle ID returned by server intake confirmation.
  String? get anamnesisCycleId => _anamnesisCycleId;

  /// Intake version returned by server intake confirmation.
  int? get anamnesisIntakeVersion => _anamnesisIntakeVersion;

  /// UTC timestamp of confirmed server intake synchronization.
  DateTime? get anamnesisSyncedAt => _anamnesisSyncedAt;

  /// Most recent anamnesis sync error message, if any.
  String? get anamnesisSyncError => _anamnesisSyncError;

  /// Whether an anamnesis synchronization request is currently in-flight.
  bool get isAnamnesisSyncing => _isAnamnesisSyncing;

  /// Whether anamnesis has been confirmed by the server for the active patient profile.
  bool get isAnamnesisSynced => _anamnesisSyncStatus == AnamnesisSyncStatus.synced;

  /// Most recent persistence error encountered for active patient or unauthenticated storage.
  Object? get lastPersistenceError {
    if (_activePatientId != null) {
      final key = VaultStorageService.derivePatientStorageKey(_activePatientId!);
      return _persistenceErrorsByKey[key];
    }
    return _persistenceErrorsByKey[VaultStorageService.unauthenticatedStorageKey] ??
        _persistenceErrorsByKey[VaultStorageService.guestDraftStorageKey];
  }

  /// Whether the active patient or unauthenticated storage encountered a persistence error.
  bool get hasPersistenceError {
    if (_activePatientId != null) {
      final key = VaultStorageService.derivePatientStorageKey(_activePatientId!);
      return _persistenceErrorsByKey.containsKey(key);
    }
    return _persistenceErrorsByKey.containsKey(VaultStorageService.unauthenticatedStorageKey) ||
        _persistenceErrorsByKey.containsKey(VaultStorageService.guestDraftStorageKey);
  }

  /// Whether any storage key has an unhandled persistence error.
  bool get hasAnyPersistenceError => _persistenceErrorsByKey.isNotEmpty;

  /// Gets the persistence error for a specific [patientId] or [storageKey].
  Object? getPersistenceError({String? patientId, String? storageKey}) {
    if (storageKey != null) return _persistenceErrorsByKey[storageKey];
    if (patientId != null) {
      final key = VaultStorageService.derivePatientStorageKey(patientId);
      return _persistenceErrorsByKey[key];
    }
    return lastPersistenceError;
  }

  /// Clears recorded persistence errors.
  void clearPersistenceError({String? patientId, String? storageKey}) {
    if (storageKey != null) {
      _persistenceErrorsByKey.remove(storageKey);
    } else if (patientId != null) {
      final key = VaultStorageService.derivePatientStorageKey(patientId);
      _persistenceErrorsByKey.remove(key);
    } else {
      _persistenceErrorsByKey.clear();
    }
  }

  /// Resets write queue state for tests.
  @visibleForTesting
  static void resetWriteQueueForTesting() {
    _writeChains.clear();
    _lastCommittedSeqByKey.clear();
    _persistenceErrorsByKey.clear();
    _writeSequence = 0;
  }

  /// Awaits all pending writes for all storage keys or a specific patient.
  /// Throws the persistence error for the target patient/storage key if one occurred.
  Future<void> flushPendingWrites({String? patientId}) async {
    if (patientId != null) {
      final key = VaultStorageService.derivePatientStorageKey(patientId);
      final chain = _writeChains[key];
      if (chain != null) {
        try {
          await chain;
        } catch (_) {}
      }
      final error = _persistenceErrorsByKey[key];
      if (error != null) {
        throw error;
      }
    } else {
      final chains = _writeChains.values.toList();
      if (chains.isNotEmpty) {
        await Future.wait(chains.map((c) => c.catchError((_) {})));
      }
      if (_activePatientId != null) {
        final activeKey = VaultStorageService.derivePatientStorageKey(_activePatientId!);
        final activeError = _persistenceErrorsByKey[activeKey];
        if (activeError != null) throw activeError;
      } else {
        final unauthKey = VaultStorageService.unauthenticatedStorageKey;
        final guestKey = VaultStorageService.guestDraftStorageKey;
        final error = _persistenceErrorsByKey[unauthKey] ?? _persistenceErrorsByKey[guestKey];
        if (error != null) throw error;
      }
    }
  }

  VaultService({
    AuthSessionManager? authSessionManager,
    IVaultStorage? storage,
  })  : _storage = storage ?? VaultStorageService.activeStorage,
        _authSessionManager = authSessionManager {
    if (_authSessionManager != null) {
      _authSessionManager!.addListener(_onAuthSessionChanged);
      _activePatientId = _authSessionManager!.confirmedAttributionPatientId;
    }
    _initFuture = _initVault();
  }

  /// Binds an [AuthSessionManager] to synchronize active patient attribution.
  void bindAuthSessionManager(AuthSessionManager? manager) {
    if (identical(_authSessionManager, manager)) return;
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    _authSessionManager = manager;
    if (manager != null) {
      manager.addListener(_onAuthSessionChanged);
      _onAuthSessionChanged();
    }
  }

  void _onAuthSessionChanged() {
    final manager = _authSessionManager;
    if (manager == null) return;
    final confirmedId = manager.confirmedAttributionPatientId;
    setActivePatientId(confirmedId);
  }

  /// Switches active patient profile with immediate synchronous memory wipe
  /// and epoch-fenced asynchronous restoration from secure storage.
  Future<void> setActivePatientId(String? newPatientId) async {
    if (_isDisposed) return;
    final trimmed = (newPatientId != null && newPatientId.trim().isNotEmpty)
        ? newPatientId.trim()
        : null;

    if (_activePatientId == trimmed) {
      return;
    }

    _sessionEpoch++;
    final currentEpoch = _sessionEpoch;
    _activePatientId = trimmed;
    _isLoadingPatientVault = true;

    // 1. SYNCHRONOUS PURGE: Old patient data MUST IMMEDIATELY disappear from memory
    _clearSensitiveMemoryData();
    notifyListeners();

    // 2. ASYNCHRONOUS LOAD for the new profile
    if (trimmed != null) {
      await _loadPatientVaultAsync(trimmed, currentEpoch);
    } else {
      await _loadGuestVaultAsync(currentEpoch);
    }
  }

  static Map<String, dynamic> _createDefaultHealthSystems() => {
    "cvs": {
      "name": "Cardiovascular",
      "completeness": 0.0,
      "color": "0xFFFF0000",
      "markers": {
        "smart_watch": {
          "workout_sessions": <Map<String, dynamic>>[],
          "heart_rate_samples": <Map<String, dynamic>>[],
          "workout_context": <String, dynamic>{},
          "workout_analysis_reports": <Map<String, dynamic>>[],
        }
      }
    },
    "gi_tract": {"name": "GI Tract", "completeness": 0.0, "color": "0xFFFFA500", "markers": {}},
    "respiratory": {"name": "Respiratory", "completeness": 0.0, "color": "0xFF00FFFF", "markers": {}},
    "nervous": {"name": "Nervous", "completeness": 0.0, "color": "0xFF8A2BE2", "markers": {}},
    "musculoskeletal": {"name": "Musculoskeletal", "completeness": 0.0, "color": "0xFFB0C4DE", "markers": {}},
    "kidneys": {"name": "Renal", "completeness": 0.0, "color": "0xFF0000FF", "markers": {}},
    "immune": {"name": "Immune and Blood", "completeness": 0.0, "color": "0xFF32CD32", "markers": {}},
    "endocrine": {"name": "Endocrine", "completeness": 0.0, "color": "0xFFEE82EE", "markers": {}},
  };

  static Map<String, Map<String, dynamic>> _createDefaultSystemFolders() => {
    'respiratory': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'immune': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'cvs': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'gi_tract': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'kidneys': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'endocrine': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'nervous': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'musculoskeletal': {
      'labs': <String, dynamic>{},
      'system_general_shelf': 'Analysis not performed',
      'system_training_shelf': 'Logs are empty',
    },
    'core_cascade': {
      'flash_general_shelf': 'Waiting for Gemini Flash output...',
      'flash_training_shelf': 'Gemini Flash deficiency logs...',
      'pro_general_shelf': 'Waiting for Gemini Pro output...',
      'pro_training_shelf': 'Gemini Pro deficiency logs...',
    },
    'notes_export': <String, dynamic>{},
    'global': {'labs': <String, dynamic>{}},
    'training_sandbox': {
      'raw_predictions': [],
      'missing_data': [],
      'risk_analysis': "PENDING...",
    },
  };

  void _clearSensitiveMemoryData() {
    _selectedSystem = null;
    _hasLocalUnreadAthenaMessage = false;
    _hasUnreadRoutineQuestion = false;
    _hasUnreadCuratorMessage = false;
    _seenRoutineQuestionIdByCycle.clear();
    _seenRoutineQuestionIdsHistoryByCycle.clear();
    _latestKnownActiveRoutineQuestionId = null;
    _latestKnownRoutineQuestionCycleId = null;
    _seenCuratorMessageIdByCycle.clear();
    _seenCuratorMessageIdsHistoryByCycle.clear();
    _latestKnownCuratorMessageId = null;
    _latestKnownCuratorMessageCycleId = null;
    _curatorChatHistory.clear();
    _curatorChatHistoryByThreadId.clear();
    _athenaChatThreads.clear();
    _selectedAthenaChatId = null;
    _activeWeeklyChatId = null;
    _activeEmergencyChatId = null;
    _weeklyRolloverPending = false;
    _weeklyRolloverStatus = 'idle';
    _athenaDailyQuotaStatus = null;
    _pendingAthenaChatMessage = null;
    _pendingWeeklyOperation = null;
    _pendingEcgOperation = null;
    _pendingLabOcrOperation = null;
    _pendingMode2ResponseOperation = null;
    _pendingConsiliumOperation = null;
    _consiliumAwaitingDashboardOpenCycleId = null;
    _dashboardOpenConfirmedByCycle.clear();
    _athenaClinicalLogs.clear();

    _data.clear();
    _data.addAll({
      'health_systems': _createDefaultHealthSystems(),
    });

    _systemFolders.clear();
    _systemFolders.addAll(_createDefaultSystemFolders());

    _anamnesisSyncStatus = AnamnesisSyncStatus.idle;
    _anamnesisCycleId = null;
    _anamnesisIntakeVersion = null;
    _anamnesisPayloadHash = null;
    _anamnesisSyncedAt = null;
    _anamnesisSyncError = null;
    _m1InFlightStatusMessage = null;
    _isAnamnesisSyncing = false;
    _m1PendingRecoveryCheck = false;
    _m1PendingRecoveryPatientId = null;
    _m1PendingRecoveryDraftHash = null;
    _pendingM1Submission = null;
    _draftClientSequence = 0;
    _draftServerVersion = null;
    _draftConfirmedCard = 0;
    _draftLastSyncedHash = null;
    _draftPendingHash = null;
    _draftPendingSequence = 0;
    _draftLastSyncError = null;
    _isDraftSyncInFlight = false;
    _activeDraftSyncFuture = null;
    _draftHasConflict = false;
    _draftConflictServerVersion = null;
    _draftConflictServerSequence = 0;
    _draftConflictServerCard = 0;
    _draftConflictServerAnswers = null;
    _draftConflictServerHash = null;
    _draftConflictUpdatedAt = null;
    _cachedLabLedgerState = null;
    _labLedgerHistoryByCycle.clear();
    _clientSystemReports.clear();
    _clientOverallReport = null;
    _isConsiliumCompleted = false;
    _consiliumCycleId = null;
    _consiliumHistory.clear();
    _activeWeeklySprintId = null;
    _activeWeeklySprintNumber = null;
    _activeWeeklyReportDate = null;
    _activeWeeklyOverallReport = null;
    _activeWeeklySystemReports.clear();
    _weeklyConsiliumHistory.clear();
    _viewedReferralDocumentIds.clear();
    _isNeoReassessment = false;
    _needsNeoWelcome = false;
    _neoPreviousCycleId = null;
    _neoReturningBannerDismissedCycleId = null;
    _neoPrefillSourceCycleId = null;
    _archivedChatHistoryByCycle.clear();
    _hasSeenAthenaBriefing = false;
    _hasCompletedFirstDashboardReveal = false;
    _pendingCinematicDashboardReveal = false;
  }

  Future<void> _initVault() async {
    final hasLegacy = await _storage.hasLegacyVault();
    if (hasLegacy) {
      _legacyVaultStatus = LegacyVaultStatus.quarantined;
    }

    final inMemorySessions = getWorkoutSessions();
    final inMemorySamples = getHeartRateSamples();
    final currentEpoch = _sessionEpoch;

    if (_activePatientId != null) {
      await _loadPatientVaultAsync(_activePatientId!, currentEpoch);
    } else {
      final pendingUnauthed = _writeChains[VaultStorageService.unauthenticatedStorageKey];
      if (pendingUnauthed != null) {
        try {
          await pendingUnauthed;
        } catch (_) {}
      }
      final unauthed = await _storage.loadUnauthenticatedVault();
      if (_sessionEpoch == currentEpoch && _activePatientId == null && unauthed.isNotEmpty) {
        _applyLoadedSnapshot(unauthed);
      } else {
        await _loadGuestVaultAsync(currentEpoch);
      }
    }

    _ensureSmartWatchStructure();

    // Preserve any in-memory workout sessions/samples if created before storage finished loading
    if (inMemorySessions.isNotEmpty) {
      final sw = _smartWatchData;
      final existingSessions = (sw['workout_sessions'] as List<dynamic>? ?? []).toList();
      for (var s in inMemorySessions) {
        if (!existingSessions.any((e) => e is Map && e['session_id'] == s['session_id'])) {
          existingSessions.add(s);
        }
      }
      sw['workout_sessions'] = existingSessions;
    }
    if (inMemorySamples.isNotEmpty) {
      final sw = _smartWatchData;
      final existingSamples = (sw['heart_rate_samples'] as List<dynamic>? ?? []).toList();
      for (var s in inMemorySamples) {
        existingSamples.add(s);
      }
      sw['heart_rate_samples'] = existingSamples;
    }

    if (_isDisposed) return;
    _isLoadingPatientVault = false;
    _isInitialized = true;
    _hydrationRevision++;
    notifyListeners();
  }

  Future<void> _loadPatientVaultAsync(String patientId, int epoch) async {
    final storageKey = VaultStorageService.derivePatientStorageKey(patientId);

    // Drain any pending write for this patient first to ensure we read the latest state
    final pendingChain = _writeChains[storageKey];
    if (pendingChain != null) {
      try {
        await pendingChain;
      } catch (_) {}
    }

    // FENCE CHECK before read
    if (_isDisposed || _sessionEpoch != epoch || _activePatientId != patientId) {
      return;
    }

    Map<String, dynamic> loadedData = {};
    try {
      loadedData = await _storage.loadPatientVault(storageKey);
    } catch (e) {
      _persistenceErrorsByKey[storageKey] = e;
      debugPrint('[VaultService] Error loading patient vault: $e');
    }

    // FENCE CHECK after read: Discard stale completion if patient or epoch changed or disposed
    if (_isDisposed || _sessionEpoch != epoch || _activePatientId != patientId) {
      return;
    }

    if (loadedData.isNotEmpty) {
      _applyLoadedSnapshot(loadedData);
    }
    _ensureSmartWatchStructure();
    _isLoadingPatientVault = false;
    _hydrationRevision++;
    notifyListeners();
  }

  Future<void> _loadGuestVaultAsync(int epoch) async {
    final pendingChain = _writeChains[VaultStorageService.guestDraftStorageKey];
    if (pendingChain != null) {
      try {
        await pendingChain;
      } catch (_) {}
    }

    // FENCE CHECK before read
    if (_isDisposed || _sessionEpoch != epoch || _activePatientId != null) {
      return;
    }

    Map<String, dynamic> guestDraft = {};
    try {
      guestDraft = await _storage.loadGuestDraft();
    } catch (e) {
      _persistenceErrorsByKey[VaultStorageService.guestDraftStorageKey] = e;
      debugPrint('[VaultService] Error loading guest draft: $e');
    }

    // FENCE CHECK after read: Discard stale completion if patient or epoch changed or disposed
    if (_isDisposed || _sessionEpoch != epoch || _activePatientId != null) {
      return;
    }

    if (guestDraft.isNotEmpty) {
      _applyGuestDraft(guestDraft);
    }
    _ensureSmartWatchStructure();
    _isLoadingPatientVault = false;
    _hydrationRevision++;
    notifyListeners();
  }

  void _applyLoadedSnapshot(Map<String, dynamic> loadedData) {
    if (loadedData.containsKey('health_systems')) {
      _data['health_systems'] = loadedData['health_systems'];
    }
    if (loadedData.containsKey('system_folders')) {
      final savedFolders = loadedData['system_folders'] as Map<String, dynamic>;
      savedFolders.forEach((key, value) {
        if (_systemFolders.containsKey(key) && value is Map) {
          _systemFolders[key] = Map<String, dynamic>.from(value);
        }
      });
    }
    final bool hasGranularUnreadFlags =
        loadedData.containsKey('has_local_unread_athena_message') ||
        loadedData.containsKey('has_unread_routine_question') ||
        loadedData.containsKey('has_unread_curator_message');
    if (hasGranularUnreadFlags) {
      _hasLocalUnreadAthenaMessage =
          loadedData['has_local_unread_athena_message'] == true;
      _hasUnreadRoutineQuestion =
          loadedData['has_unread_routine_question'] == true;
      _hasUnreadCuratorMessage =
          loadedData['has_unread_curator_message'] == true;
    } else if (loadedData['has_unread_athena_message'] is bool) {
      // Backward compatibility with pre-C3-C2.2 encrypted Vault snapshots
      _hasLocalUnreadAthenaMessage =
          loadedData['has_unread_athena_message'] as bool;
      _hasUnreadRoutineQuestion = false;
      _hasUnreadCuratorMessage = false;
    } else {
      _hasLocalUnreadAthenaMessage = false;
      _hasUnreadRoutineQuestion = false;
      _hasUnreadCuratorMessage = false;
    }
    _seenRoutineQuestionIdByCycle.clear();
    _seenRoutineQuestionIdsHistoryByCycle.clear();
    if (loadedData['seen_routine_question_by_cycle'] is Map) {
      final rawSeen = loadedData['seen_routine_question_by_cycle'] as Map;
      rawSeen.forEach((k, v) {
        final cycleKey = k?.toString().trim() ?? '';
        final questionVal = v?.toString().trim() ?? '';
        if (cycleKey.isNotEmpty && questionVal.isNotEmpty) {
          _seenRoutineQuestionIdByCycle[cycleKey] = questionVal;
          _recordSeenIdInBoundedHistory(
            _seenRoutineQuestionIdsHistoryByCycle,
            cycleKey,
            questionVal,
          );
        }
      });
    }
    if (loadedData['seen_routine_question_ids_by_cycle'] is Map) {
      final rawHist = loadedData['seen_routine_question_ids_by_cycle'] as Map;
      rawHist.forEach((k, v) {
        final cycleKey = k?.toString().trim() ?? '';
        if (cycleKey.isNotEmpty && v is List) {
          for (final item in v) {
            final qId = item?.toString().trim() ?? '';
            if (qId.isNotEmpty) {
              _recordSeenIdInBoundedHistory(
                _seenRoutineQuestionIdsHistoryByCycle,
                cycleKey,
                qId,
              );
            }
          }
        }
      });
    }
    _seenCuratorMessageIdByCycle.clear();
    _seenCuratorMessageIdsHistoryByCycle.clear();
    if (loadedData['seen_curator_message_by_cycle'] is Map) {
      final rawSeenCurator = loadedData['seen_curator_message_by_cycle'] as Map;
      rawSeenCurator.forEach((k, v) {
        final cycleKey = k?.toString().trim() ?? '';
        final msgVal = v?.toString().trim() ?? '';
        if (cycleKey.isNotEmpty && msgVal.isNotEmpty) {
          _seenCuratorMessageIdByCycle[cycleKey] = msgVal;
          _recordSeenIdInBoundedHistory(
            _seenCuratorMessageIdsHistoryByCycle,
            cycleKey,
            msgVal,
          );
        }
      });
    }
    if (loadedData['seen_curator_message_ids_by_cycle'] is Map) {
      final rawCuratorHist =
          loadedData['seen_curator_message_ids_by_cycle'] as Map;
      rawCuratorHist.forEach((k, v) {
        final cycleKey = k?.toString().trim() ?? '';
        if (cycleKey.isNotEmpty && v is List) {
          for (final item in v) {
            final mId = item?.toString().trim() ?? '';
            if (mId.isNotEmpty) {
              _recordSeenIdInBoundedHistory(
                _seenCuratorMessageIdsHistoryByCycle,
                cycleKey,
                mId,
              );
            }
          }
        }
      });
    }
    if (loadedData.containsKey('curator_chat_history')) {
      final savedChat = loadedData['curator_chat_history'] as List;
      _curatorChatHistory.clear();
      for (var item in savedChat) {
        if (item is Map) {
          _curatorChatHistory.add(Map<String, String>.from(item));
        }
      }
    }
    _curatorChatHistoryByThreadId.clear();
    if (loadedData['curator_chat_history_by_thread'] is Map) {
      final rawByThread = loadedData['curator_chat_history_by_thread'] as Map;
      rawByThread.forEach((k, v) {
        final threadKey = k?.toString().trim() ?? '';
        if (threadKey.isNotEmpty && v is List) {
          _curatorChatHistoryByThreadId[threadKey] = v
              .whereType<Map>()
              .map((m) => Map<String, String>.from(m))
              .toList();
        }
      });
    }
    _athenaChatThreads.clear();
    if (loadedData['athena_chat_threads'] is List) {
      for (final item in loadedData['athena_chat_threads'] as List) {
        if (item is Map) {
          try {
            _athenaChatThreads.add(
              AthenaChatThreadRecord.fromJson(Map<String, dynamic>.from(item)),
            );
          } catch (_) {}
        }
      }
    }
    _selectedAthenaChatId = loadedData['selected_athena_chat_id'] as String?;
    _activeWeeklyChatId = loadedData['active_weekly_chat_id'] as String?;
    _activeEmergencyChatId = loadedData['active_emergency_chat_id'] as String?;
    _weeklyRolloverPending = loadedData['weekly_rollover_pending'] == true;
    _weeklyRolloverStatus =
        loadedData['weekly_rollover_status'] as String? ?? 'idle';
    if (loadedData['athena_daily_quota_status'] is Map) {
      try {
        _athenaDailyQuotaStatus = AthenaDailyQuotaStatusResponse.fromJson(
          Map<String, dynamic>.from(
            loadedData['athena_daily_quota_status'] as Map,
          ),
        );
      } catch (_) {
        _athenaDailyQuotaStatus = null;
      }
    } else {
      _athenaDailyQuotaStatus = null;
    }
    if (loadedData['pending_athena_chat_message'] is Map) {
      final parsedPendingChat = PendingAthenaChatMessage.fromJson(
        loadedData['pending_athena_chat_message'] as Map,
      );
      if (parsedPendingChat != null &&
          (_activePatientId == null ||
              parsedPendingChat.patientId == _activePatientId)) {
        _pendingAthenaChatMessage = parsedPendingChat;
      } else {
        _pendingAthenaChatMessage = null;
      }
    } else {
      _pendingAthenaChatMessage = null;
    }
    if (loadedData['pending_weekly_operation'] is Map) {
      final parsedPendingWeekly = PendingWeeklyOperation.fromJson(
        loadedData['pending_weekly_operation'] as Map,
      );
      if (parsedPendingWeekly != null &&
          (_activePatientId == null ||
              parsedPendingWeekly.patientId == _activePatientId)) {
        _pendingWeeklyOperation = parsedPendingWeekly;
      } else {
        _pendingWeeklyOperation = null;
      }
    } else {
      _pendingWeeklyOperation = null;
    }
    if (loadedData['pending_ecg_operation'] is Map) {
      final parsedPendingEcg = PendingEcgOperation.fromJson(
        loadedData['pending_ecg_operation'] as Map,
      );
      if (parsedPendingEcg != null &&
          (_activePatientId == null ||
              parsedPendingEcg.patientId == _activePatientId)) {
        _pendingEcgOperation = parsedPendingEcg;
      } else {
        _pendingEcgOperation = null;
      }
    } else {
      _pendingEcgOperation = null;
    }
    if (loadedData['pending_lab_ocr_operation'] is Map) {
      final parsedPendingLabOcr = PendingLabOcrOperation.fromJson(
        loadedData['pending_lab_ocr_operation'] as Map,
      );
      if (parsedPendingLabOcr != null &&
          (_activePatientId == null ||
              parsedPendingLabOcr.patientId == _activePatientId)) {
        _pendingLabOcrOperation = parsedPendingLabOcr;
      } else {
        _pendingLabOcrOperation = null;
      }
    } else {
      _pendingLabOcrOperation = null;
    }
    if (loadedData['pending_mode2_response_op'] is Map) {
      final parsedPendingMode2 = PendingMode2ResponseOperation.fromJson(
        loadedData['pending_mode2_response_op'] as Map,
      );
      if (parsedPendingMode2 != null &&
          (_activePatientId == null ||
              parsedPendingMode2.patientId == _activePatientId)) {
        _pendingMode2ResponseOperation = parsedPendingMode2;
      } else {
        _pendingMode2ResponseOperation = null;
      }
    } else {
      _pendingMode2ResponseOperation = null;
    }
    if (loadedData['pending_consilium_operation'] is Map) {
      final parsedPendingConsilium = PendingConsiliumOperation.fromJson(
        loadedData['pending_consilium_operation'] as Map,
      );
      if (parsedPendingConsilium != null &&
          (_activePatientId == null ||
              parsedPendingConsilium.patientId == _activePatientId)) {
        _pendingConsiliumOperation = parsedPendingConsilium;
      } else {
        _pendingConsiliumOperation = null;
      }
    } else {
      _pendingConsiliumOperation = null;
    }
    final rawAwaitingCycle =
        loadedData['consilium_awaiting_dashboard_open_cycle_id']
            ?.toString()
            .trim();
    _consiliumAwaitingDashboardOpenCycleId =
        (rawAwaitingCycle != null && rawAwaitingCycle.isNotEmpty)
            ? rawAwaitingCycle
            : null;
    _dashboardOpenConfirmedByCycle.clear();
    if (loadedData['dashboard_open_confirmed_by_cycle'] is Map) {
      final rawMap = loadedData['dashboard_open_confirmed_by_cycle'] as Map;
      rawMap.forEach((k, v) {
        final cycleKey = k?.toString().trim() ?? '';
        if (cycleKey.isNotEmpty && v is bool) {
          _dashboardOpenConfirmedByCycle[cycleKey] = v;
        }
      });
    }
    if (loadedData.containsKey('athena_clinical_logs')) {
      final savedLogs = loadedData['athena_clinical_logs'] as List;
      _athenaClinicalLogs.clear();
      for (var item in savedLogs) {
        if (item is Map) {
          _athenaClinicalLogs.add(Map<String, dynamic>.from(item));
        }
      }
    }

    if (loadedData.containsKey('vitals_thresholds')) {
      _systemFolders['global']?['vitals_thresholds'] = loadedData['vitals_thresholds'];
    }

    if (loadedData.containsKey('anamnesis_sync') && loadedData['anamnesis_sync'] is Map) {
      final syncMap = loadedData['anamnesis_sync'] as Map;
      _anamnesisCycleId = syncMap['cycle_id'] as String?;
      _anamnesisIntakeVersion = syncMap['intake_version'] as int?;
      _anamnesisPayloadHash = syncMap['payload_hash'] as String?;
      if (syncMap['synced_at'] != null) {
        _anamnesisSyncedAt = DateTime.tryParse(syncMap['synced_at'].toString());
      }
      final statusStr = syncMap['status'] as String?;
      if (statusStr != null) {
        _anamnesisSyncStatus = AnamnesisSyncStatus.values.firstWhere(
          (e) => e.name == statusStr,
          orElse: () => AnamnesisSyncStatus.idle,
        );
      }
      final rawPending = syncMap['pending_m1'];
      if (rawPending is Map) {
        final parsed = PendingM1Submission.fromJson(rawPending);
        if (parsed != null &&
            (_activePatientId == null || parsed.patientId == _activePatientId)) {
          _pendingM1Submission = parsed;
          _m1PendingRecoveryCheck = true;
          _m1PendingRecoveryPatientId = parsed.patientId;
        } else {
          _pendingM1Submission = null;
          _m1PendingRecoveryCheck = false;
        }
      } else {
        _pendingM1Submission = null;
        _m1PendingRecoveryCheck = false;
      }
    } else {
      _anamnesisCycleId = null;
      _anamnesisIntakeVersion = null;
      _anamnesisPayloadHash = null;
      _anamnesisSyncedAt = null;
      _anamnesisSyncStatus = AnamnesisSyncStatus.idle;
      _pendingM1Submission = null;
      _m1PendingRecoveryCheck = false;
    }

    if (loadedData.containsKey('anamnesis_draft_sync') &&
        loadedData['anamnesis_draft_sync'] is Map) {
      final draftMap = loadedData['anamnesis_draft_sync'] as Map;
      _draftClientSequence =
          (draftMap['client_sequence'] as num?)?.toInt() ?? 0;
      _draftServerVersion = (draftMap['server_version'] as num?)?.toInt();
      _draftConfirmedCard = (draftMap['confirmed_card'] as num?)?.toInt() ?? 0;
      _draftLastSyncedHash = draftMap['last_synced_hash'] as String?;
      _draftPendingHash = draftMap['pending_hash'] as String?;
      _draftPendingSequence =
          (draftMap['pending_sequence'] as num?)?.toInt() ?? 0;
    } else {
      _draftClientSequence = 0;
      _draftServerVersion = null;
      _draftConfirmedCard = 0;
      _draftLastSyncedHash = null;
      _draftPendingHash = null;
      _draftPendingSequence = 0;
    }

    if (_systemFolders['global']?['lab_ledger_snapshot'] is Map) {
      try {
        _cachedLabLedgerState = LabLedgerStateResponse.fromJson(
          Map<String, dynamic>.from(_systemFolders['global']!['lab_ledger_snapshot'] as Map),
        );
      } catch (_) {
        _cachedLabLedgerState = null;
      }
    } else {
      _cachedLabLedgerState = null;
    }

    _labLedgerHistoryByCycle.clear();
    if (_systemFolders['global']?['lab_ledger_history_by_cycle'] is Map) {
      final rawHistMap = _systemFolders['global']!['lab_ledger_history_by_cycle'] as Map;
      rawHistMap.forEach((k, v) {
        if (v is Map) {
          try {
            _labLedgerHistoryByCycle[k.toString()] = LabLedgerStateResponse.fromJson(
              Map<String, dynamic>.from(v),
            );
          } catch (_) {}
        }
      });
    }

    if (loadedData.containsKey('client_consilium') && loadedData['client_consilium'] is Map) {
      final consiliumMap = loadedData['client_consilium'] as Map;
      _isConsiliumCompleted = consiliumMap['is_completed'] == true;
      _consiliumCycleId = consiliumMap['cycle_id'] as String?;
      if (consiliumMap['overall_report'] is Map) {
        try {
          _clientOverallReport = ClientModelReportResponse.fromJson(
            Map<String, dynamic>.from(consiliumMap['overall_report'] as Map),
          );
        } catch (_) {
          _clientOverallReport = null;
        }
      } else {
        _clientOverallReport = null;
      }

      _clientSystemReports.clear();
      if (consiliumMap['system_reports'] is Map) {
        (consiliumMap['system_reports'] as Map).forEach((k, v) {
          if (v is Map) {
            try {
              _clientSystemReports[k.toString()] = ClientModelReportResponse.fromJson(
                Map<String, dynamic>.from(v),
              );
            } catch (_) {}
          }
        });
      }

      _consiliumHistory.clear();
      if (consiliumMap['history'] is Map) {
        (consiliumMap['history'] as Map).forEach((k, v) {
          if (v is Map) {
            _consiliumHistory[k.toString()] = Map<String, dynamic>.from(v);
          }
        });
      }
    } else {
      _isConsiliumCompleted = false;
      _consiliumCycleId = null;
      _clientOverallReport = null;
      _clientSystemReports.clear();
      _consiliumHistory.clear();
    }

    if (loadedData.containsKey('weekly_consilium') && loadedData['weekly_consilium'] is Map) {
      final weeklyMap = loadedData['weekly_consilium'] as Map;
      _activeWeeklySprintId = weeklyMap['active_sprint_id'] as String?;
      _activeWeeklySprintNumber = weeklyMap['active_sprint_number'] as int?;
      _activeWeeklyReportDate = weeklyMap['active_report_date'] as String?;

      if (weeklyMap['overall_report'] is Map) {
        try {
          _activeWeeklyOverallReport = ClientModelReportResponse.fromJson(
            Map<String, dynamic>.from(weeklyMap['overall_report'] as Map),
          );
        } catch (_) {
          _activeWeeklyOverallReport = null;
        }
      } else {
        _activeWeeklyOverallReport = null;
      }

      _activeWeeklySystemReports.clear();
      if (weeklyMap['system_reports'] is Map) {
        (weeklyMap['system_reports'] as Map).forEach((k, v) {
          if (v is Map) {
            try {
              _activeWeeklySystemReports[k.toString()] =
                  ClientModelReportResponse.fromJson(
                Map<String, dynamic>.from(v),
              );
            } catch (_) {}
          }
        });
      }

      _weeklyConsiliumHistory.clear();
      if (weeklyMap['history'] is Map) {
        (weeklyMap['history'] as Map).forEach((k, v) {
          if (v is Map) {
            _weeklyConsiliumHistory[k.toString()] =
                Map<String, dynamic>.from(v);
          }
        });
      }
    } else {
      _activeWeeklySprintId = null;
      _activeWeeklySprintNumber = null;
      _activeWeeklyReportDate = null;
      _activeWeeklyOverallReport = null;
      _activeWeeklySystemReports.clear();
      _weeklyConsiliumHistory.clear();
    }

    _isNeoReassessment = loadedData['is_neo_reassessment'] == true;
    _needsNeoWelcome = loadedData['needs_neo_welcome'] == true;
    _neoPreviousCycleId = loadedData['neo_previous_cycle_id'] as String?;
    _neoReturningBannerDismissedCycleId =
        loadedData['neo_returning_banner_dismissed_cycle_id'] as String?;
    _neoPrefillSourceCycleId =
        loadedData['neo_prefill_source_cycle_id'] as String?;
    // E2E-01 Defect #6 self-heal on storage hydration: if Vault is currently in an
    // uncompleted NEO reassessment cycle, archive any stale prior-cycle cachedLabLedgerState
    // into _labLedgerHistoryByCycle and drop stale prior-cycle pendingLabOcrOperation.
    if (_isNeoReassessment &&
        !_isConsiliumCompleted &&
        _consiliumCycleId != null &&
        _consiliumCycleId!.trim().isNotEmpty) {
      _archiveStaleLabStateForCycle(_consiliumCycleId!.trim());
    }
    _viewedReferralDocumentIds.clear();
    final rawViewedDocs = loadedData['viewed_referral_document_ids'];
    if (rawViewedDocs is List) {
      for (final item in rawViewedDocs) {
        final id = item?.toString().trim() ?? '';
        if (id.isNotEmpty) {
          _viewedReferralDocumentIds.add(id);
        }
      }
    }
    _hasSeenAthenaBriefing = loadedData['has_seen_athena_briefing'] == true ||
        (_systemFolders['global']?['athena_welcomed'] == true);
    _hasCompletedFirstDashboardReveal =
        loadedData['has_completed_first_dashboard_reveal'] == true ||
            _hasSeenAthenaBriefing;
    _pendingCinematicDashboardReveal = false;
    if (loadedData['archived_chat_history_by_cycle'] is Map) {
      _archivedChatHistoryByCycle.clear();
      (loadedData['archived_chat_history_by_cycle'] as Map).forEach((k, v) {
        if (v is List) {
          _archivedChatHistoryByCycle[k.toString()] = v
              .whereType<Map>()
              .map((m) => Map<String, String>.from(m))
              .toList();
        }
      });
    }
  }

  Map<String, dynamic> _createSnapshot() {
    final raw = {
      'health_systems': _data['health_systems'],
      'system_folders': _systemFolders,
      'has_unread_athena_message': hasUnreadAthenaMessage,
      'has_local_unread_athena_message': _hasLocalUnreadAthenaMessage,
      'has_unread_routine_question': _hasUnreadRoutineQuestion,
      'has_unread_curator_message': _hasUnreadCuratorMessage,
      if (_seenRoutineQuestionIdByCycle.isNotEmpty)
        'seen_routine_question_by_cycle':
            Map<String, String>.from(_seenRoutineQuestionIdByCycle),
      if (_seenRoutineQuestionIdsHistoryByCycle.isNotEmpty)
        'seen_routine_question_ids_by_cycle': _seenRoutineQuestionIdsHistoryByCycle
            .map((k, v) => MapEntry(k, List<String>.from(v))),
      if (_seenCuratorMessageIdByCycle.isNotEmpty)
        'seen_curator_message_by_cycle':
            Map<String, String>.from(_seenCuratorMessageIdByCycle),
      if (_seenCuratorMessageIdsHistoryByCycle.isNotEmpty)
        'seen_curator_message_ids_by_cycle': _seenCuratorMessageIdsHistoryByCycle
            .map((k, v) => MapEntry(k, List<String>.from(v))),
      'curator_chat_history': _curatorChatHistory,
      if (_curatorChatHistoryByThreadId.isNotEmpty)
        'curator_chat_history_by_thread': _curatorChatHistoryByThreadId.map(
          (k, v) => MapEntry(k, List<Map<String, String>>.from(v)),
        ),
      if (_athenaChatThreads.isNotEmpty)
        'athena_chat_threads':
            _athenaChatThreads.map((t) => t.toJson()).toList(),
      if (_selectedAthenaChatId != null)
        'selected_athena_chat_id': _selectedAthenaChatId,
      if (_activeWeeklyChatId != null)
        'active_weekly_chat_id': _activeWeeklyChatId,
      if (_activeEmergencyChatId != null)
        'active_emergency_chat_id': _activeEmergencyChatId,
      'weekly_rollover_pending': _weeklyRolloverPending,
      'weekly_rollover_status': _weeklyRolloverStatus,
      if (_athenaDailyQuotaStatus != null)
        'athena_daily_quota_status': _athenaDailyQuotaStatus!.toJson(),
      if (_pendingAthenaChatMessage != null)
        'pending_athena_chat_message': _pendingAthenaChatMessage!.toJson(),
      if (_pendingWeeklyOperation != null)
        'pending_weekly_operation': _pendingWeeklyOperation!.toJson(),
      if (_pendingEcgOperation != null)
        'pending_ecg_operation': _pendingEcgOperation!.toJson(),
      if (_pendingLabOcrOperation != null)
        'pending_lab_ocr_operation': _pendingLabOcrOperation!.toJson(),
      if (_pendingMode2ResponseOperation != null)
        'pending_mode2_response_op': _pendingMode2ResponseOperation!.toJson(),
      if (_pendingConsiliumOperation != null)
        'pending_consilium_operation': _pendingConsiliumOperation!.toJson(),
      if (_consiliumAwaitingDashboardOpenCycleId != null &&
          _consiliumAwaitingDashboardOpenCycleId!.trim().isNotEmpty)
        'consilium_awaiting_dashboard_open_cycle_id':
            _consiliumAwaitingDashboardOpenCycleId!.trim(),
      if (_dashboardOpenConfirmedByCycle.isNotEmpty)
        'dashboard_open_confirmed_by_cycle':
            Map<String, bool>.from(_dashboardOpenConfirmedByCycle),
      'vitals_thresholds': _systemFolders['global']?['vitals_thresholds'],
      'athena_clinical_logs': _athenaClinicalLogs,
      'is_neo_reassessment': _isNeoReassessment,
      'needs_neo_welcome': _needsNeoWelcome,
      'has_seen_athena_briefing': _hasSeenAthenaBriefing,
      'has_completed_first_dashboard_reveal': _hasCompletedFirstDashboardReveal,
      'neo_previous_cycle_id': _neoPreviousCycleId,
      'neo_returning_banner_dismissed_cycle_id':
          _neoReturningBannerDismissedCycleId,
      'neo_prefill_source_cycle_id': _neoPrefillSourceCycleId,
      'archived_chat_history_by_cycle': _archivedChatHistoryByCycle,
      'anamnesis_sync': {
        'status': _anamnesisSyncStatus.name,
        'cycle_id': _anamnesisCycleId,
        'intake_version': _anamnesisIntakeVersion,
        if (_anamnesisPayloadHash != null) 'payload_hash': _anamnesisPayloadHash,
        'synced_at': _anamnesisSyncedAt?.toIso8601String(),
        if (_pendingM1Submission != null)
          'pending_m1': _pendingM1Submission!.toJson(),
      },
      'anamnesis_draft_sync': {
        'client_sequence': _draftClientSequence,
        'server_version': _draftServerVersion,
        'confirmed_card': _draftConfirmedCard,
        'last_synced_hash': _draftLastSyncedHash,
        'pending_hash': _draftPendingHash,
        'pending_sequence': _draftPendingSequence,
      },
      'client_consilium': {
        'is_completed': _isConsiliumCompleted,
        'cycle_id': _consiliumCycleId,
        'overall_report': _clientOverallReport?.toJson(),
        'system_reports': _clientSystemReports.map((k, v) => MapEntry(k, v.toJson())),
        'history': _consiliumHistory,
      },
      'weekly_consilium': {
        'active_sprint_id': _activeWeeklySprintId,
        'active_sprint_number': _activeWeeklySprintNumber,
        'active_report_date': _activeWeeklyReportDate,
        'overall_report': _activeWeeklyOverallReport?.toJson(),
        'system_reports': _activeWeeklySystemReports.map((k, v) => MapEntry(k, v.toJson())),
        'history': _weeklyConsiliumHistory,
      },
      'viewed_referral_document_ids': _viewedReferralDocumentIds.toList(),
    };
    // Deep clone to isolate snapshot from subsequent in-memory mutations (e.g. profile wipe)
    return json.decode(json.encode(raw)) as Map<String, dynamic>;
  }

  /// Persists current vault snapshot to secure storage.
  /// Enforces sequential write ordering per storage key and prevents stale overwrites.
  Future<void> _persist() {
    if (_isDisposed) return Future.value();

    final currentPatientId = _activePatientId;
    final int currentEpoch = _sessionEpoch;
    final int writeSeq = ++_writeSequence;
    final snapshot = _createSnapshot();

    if (currentPatientId != null) {
      final storageKey = VaultStorageService.derivePatientStorageKey(currentPatientId);
      return _enqueueWrite(
        storageKey: storageKey,
        writeSeq: writeSeq,
        patientId: currentPatientId,
        epoch: currentEpoch,
        writeAction: () => _storage.savePatientVault(storageKey, snapshot),
        errorContext: 'patient vault ($currentPatientId)',
      );
    } else {
      final draft = _createGuestDraftSnapshot();
      Future<void> guestFuture = Future.value();
      if (draft.isNotEmpty) {
        guestFuture = _enqueueWrite(
          storageKey: VaultStorageService.guestDraftStorageKey,
          writeSeq: writeSeq,
          patientId: null,
          epoch: currentEpoch,
          writeAction: () => _storage.saveGuestDraft(draft),
          errorContext: 'guest draft',
        );
      }
      final unauthedFuture = _enqueueWrite(
        storageKey: VaultStorageService.unauthenticatedStorageKey,
        writeSeq: writeSeq,
        patientId: null,
        epoch: currentEpoch,
        writeAction: () => _storage.saveUnauthenticatedVault(snapshot),
        errorContext: 'unauthenticated vault',
      );
      return Future.wait([guestFuture, unauthedFuture]);
    }
  }

  Future<void> _enqueueWrite({
    required String storageKey,
    required int writeSeq,
    required String? patientId,
    required int epoch,
    required Future<void> Function() writeAction,
    required String errorContext,
  }) {
    final completer = Completer<void>();
    // Attach error listener so unawaited futures never produce unhandled errors in the zone
    completer.future.catchError((_) {});

    Future<void> runTask() async {
      final lastCommitted = _lastCommittedSeqByKey[storageKey] ?? 0;
      if (writeSeq <= lastCommitted) {
        debugPrint(
          '[VaultService] Skipping obsolete write #$writeSeq for $storageKey (already committed #$lastCommitted)',
        );
        if (!completer.isCompleted) completer.complete();
        return;
      }

      try {
        await writeAction();
        _lastCommittedSeqByKey[storageKey] = writeSeq;
        _persistenceErrorsByKey.remove(storageKey);
        if (!completer.isCompleted) completer.complete();
      } catch (e) {
        _persistenceErrorsByKey[storageKey] = e;
        debugPrint('[VaultService] Failed to persist $errorContext: $e');
        if (!completer.isCompleted) completer.completeError(e);
      }
    }

    final activeChain = _writeChains[storageKey];
    if (activeChain == null) {
      // No write in flight for this storage key: start immediately
      late final Future<void> immediateFuture;
      immediateFuture = runTask().whenComplete(() {
        if (identical(_writeChains[storageKey], immediateFuture)) {
          _writeChains.remove(storageKey);
        }
      });
      _writeChains[storageKey] = immediateFuture;
    } else {
      // Write already in flight: serialize behind previous write
      late final Future<void> nextChain;
      nextChain = activeChain
          .catchError((_) {})
          .then((_) => runTask())
          .whenComplete(() {
            if (identical(_writeChains[storageKey], nextChain)) {
              _writeChains.remove(storageKey);
            }
          });
      _writeChains[storageKey] = nextChain;
    }

    return completer.future;
  }

  Map<String, dynamic> _createGuestDraftSnapshot() {
    final global = _systemFolders['global'] ?? {};
    final notes = _systemFolders['notes_export'] ?? {};

    final anamnesisGlobal = <String, dynamic>{};
    for (final entry in global.entries) {
      final k = entry.key;
      if (k == 'vitals_thresholds' || k == 'athena_sprint_day' || k == 'athena_last_prompt_time') {
        continue;
      }
      anamnesisGlobal[k] = entry.value;
    }

    if (anamnesisGlobal.isEmpty) {
      return {};
    }

    final raw = {
      'version': 1,
      'global': anamnesisGlobal,
      'notes_export': notes,
      'timestamp': DateTime.now().toUtc().toIso8601String(),
    };
    return json.decode(json.encode(raw)) as Map<String, dynamic>;
  }

  void _applyGuestDraft(Map<String, dynamic> draft) {
    final globalDraft = draft['global'];
    if (globalDraft is Map) {
      final currentGlobal = _systemFolders['global'] ??= <String, dynamic>{};
      globalDraft.forEach((k, v) {
        final keyStr = k.toString();
        currentGlobal[keyStr] = v;
        _applySingleAnamnesisDerivation(keyStr, v);
      });
    }
    final notesDraft = draft['notes_export'];
    if (notesDraft is Map) {
      final currentNotes = _systemFolders['notes_export'] ??= <String, dynamic>{};
      notesDraft.forEach((k, v) {
        currentNotes[k.toString()] = v;
      });
    }
  }

  /// Checks if a guest anamnesis draft is stored locally.
  Future<bool> hasGuestAnamnesisDraft() async {
    final pendingChain = _writeChains[VaultStorageService.guestDraftStorageKey];
    if (pendingChain != null) {
      try {
        await pendingChain;
      } catch (_) {}
    }
    final draft = await _storage.loadGuestDraft();
    return draft.isNotEmpty;
  }

  /// Retrieves the guest anamnesis draft, if any.
  Future<Map<String, dynamic>?> getGuestAnamnesisDraft() async {
    final pendingChain = _writeChains[VaultStorageService.guestDraftStorageKey];
    if (pendingChain != null) {
      try {
        await pendingChain;
      } catch (_) {}
    }
    final draft = await _storage.loadGuestDraft();
    return draft.isNotEmpty ? draft : null;
  }

  /// Associates the existing guest anamnesis draft with the currently active confirmed patient.
  /// Does NOT delete the original draft until confirmed server synchronization.
  Future<bool> associateGuestDraftToActivePatient({bool overwriteExisting = false}) async {
    if (_isDisposed) return false;

    // 1. Capture confirmed patientId and sessionEpoch BEFORE await
    final confirmedPatientId = _activePatientId;
    final capturedEpoch = _sessionEpoch;

    if (confirmedPatientId == null) {
      return false;
    }

    // Await any pending guest draft write to ensure reading the latest state
    final pendingGuestChain = _writeChains[VaultStorageService.guestDraftStorageKey];
    if (pendingGuestChain != null) {
      try {
        await pendingGuestChain;
      } catch (_) {}
    }

    final draft = await _storage.loadGuestDraft();

    // 2. RE-VERIFY BOTH VALUES AFTER ASYNC READ
    // If session changed, user logged out, pairing cancelled, or switched to another patient:
    if (_isDisposed ||
        _sessionEpoch != capturedEpoch ||
        _activePatientId != confirmedPatientId) {
      debugPrint('[VaultService] Aborting guest draft association: session changed during read.');
      return false;
    }

    if (draft.isEmpty) {
      return false;
    }
    final globalDraft = draft['global'];
    if (globalDraft is! Map) {
      return false;
    }

    final currentGlobal = _systemFolders['global'] ??= <String, dynamic>{};
    globalDraft.forEach((k, v) {
      final keyStr = k.toString();
      if (overwriteExisting || !currentGlobal.containsKey(keyStr)) {
        currentGlobal[keyStr] = v;
        _mirrorToNotesExport('anamnesis_$keyStr', v);
      }
    });
    _rebuildAnamnesisDerivations();

    // 3. Persist to active patient secure vault and verify success
    final activeKey = VaultStorageService.derivePatientStorageKey(confirmedPatientId);
    try {
      await _persist();
    } catch (e) {
      debugPrint('[VaultService] Storage failure during guest draft association: $e');
      return false;
    }

    if (_persistenceErrorsByKey.containsKey(activeKey)) {
      return false;
    }

    _hydrationRevision++;
    notifyListeners();
    return true;
  }

  /// Validates and constructs typed [AnamnesisQuestionnaireAnswers] from vault data.
  /// Returns null if any of the mandatory 17 card answers are missing or invalid.
  AnamnesisQuestionnaireAnswers? buildAnamnesisAnswers() {
    final global = _systemFolders['global'];
    if (global == null) return null;

    final ageConf = global['age_confirmation']?.toString().trim();
    if (ageConf == null || ageConf.isEmpty) return null;

    final gender = global['gender']?.toString().trim();
    if (gender == null || gender.isEmpty) return null;

    final ageRaw = global['age'];
    final int? age = ageRaw is int ? ageRaw : int.tryParse(ageRaw?.toString().trim() ?? '');
    if (age == null || age < 18 || age > 120) return null;

    final heightRaw = global['height'];
    final num? height = heightRaw is num
        ? heightRaw
        : num.tryParse(heightRaw?.toString().replaceAll(',', '.').trim() ?? '');
    if (height == null || height < 50 || height > 260) return null;

    final weightRaw = global['weight'];
    final num? weight = weightRaw is num
        ? weightRaw
        : num.tryParse(weightRaw?.toString().replaceAll(',', '.').trim() ?? '');
    if (weight == null || weight < 20 || weight > 500) return null;

    final nicotineStatus = global['nicotine_status']?.toString().trim();
    if (nicotineStatus == null || nicotineStatus.isEmpty) return null;

    final alcoholStatus = global['alcohol_status']?.toString().trim();
    if (alcoholStatus == null || alcoholStatus.isEmpty) return null;

    String? specFactors = global['spec_factors']?.toString().trim();
    if (specFactors == null || specFactors.isEmpty) {
      if (global['substance_types'] is List && (global['substance_types'] as List).isNotEmpty) {
        specFactors = (global['substance_types'] as List).join(', ');
      } else {
        specFactors = 'None';
      }
    }

    final sleepQuality = global['sleep_quality']?.toString().trim();
    if (sleepQuality == null || sleepQuality.isEmpty) return null;

    final dietTypes = global['diet_types']?.toString().trim();
    if (dietTypes == null || dietTypes.isEmpty) return null;

    String? dietHabits = global['diet_habits']?.toString().trim();
    if (dietHabits == null || dietHabits.isEmpty) {
      if (global['diet_meals_per_day'] != null) {
        dietHabits = '${global['diet_meals_per_day']} meals/day';
      } else {
        dietHabits = 'Regular meals';
      }
    }

    final giSignals = global['gi_signals']?.toString().trim();
    if (giSignals == null || giSignals.isEmpty) return null;

    final workType = global['work_type']?.toString().trim();
    if (workType == null || workType.isEmpty) return null;

    final chronicDiseases = global['chronic_diseases']?.toString().trim();
    if (chronicDiseases == null || chronicDiseases.isEmpty) return null;

    final recentIllness = global['recent_illness']?.toString().trim();
    if (recentIllness == null || recentIllness.isEmpty) return null;

    final criticalInfections = global['critical_infections']?.toString().trim();
    if (criticalInfections == null || criticalInfections.isEmpty) return null;

    final heredityRisks = global['heredity_risks']?.toString().trim();
    if (heredityRisks == null || heredityRisks.isEmpty) return null;

    final medications = global['medications']?.toString().trim();
    if (medications == null || medications.isEmpty) return null;

    final pregWeeksRaw = global['pregnancy_weeks'];
    final num? pregWeeks = pregWeeksRaw is num
        ? pregWeeksRaw
        : num.tryParse(pregWeeksRaw?.toString().replaceAll(',', '.').trim() ?? '');

    final wtChangeAmtRaw = global['weight_change_amount'];
    final num? wtChangeAmt = wtChangeAmtRaw is num
        ? wtChangeAmtRaw
        : num.tryParse(wtChangeAmtRaw?.toString().replaceAll(',', '.').trim() ?? '');

    List<String>? nicotineProducts;
    if (global['nicotine_products'] is List) {
      nicotineProducts = (global['nicotine_products'] as List).map((e) => e.toString()).toList();
    }

    Map<String, String>? nicotineProductTenure;
    if (global['nicotine_product_tenure'] is Map) {
      nicotineProductTenure = (global['nicotine_product_tenure'] as Map).map((k, v) => MapEntry(k.toString(), v.toString()));
    }

    Map<String, dynamic>? nicotineQuantities;
    if (global['nicotine_quantities'] is Map) {
      nicotineQuantities = Map<String, dynamic>.from(global['nicotine_quantities'] as Map);
    }

    List<String>? alcoholTypes;
    if (global['alcohol_types'] is List) {
      alcoholTypes = (global['alcohol_types'] as List).map((e) => e.toString()).toList();
    }

    Map<String, String>? alcoholVolumes;
    if (global['alcohol_volumes'] is Map) {
      alcoholVolumes = (global['alcohol_volumes'] as Map).map((k, v) => MapEntry(k.toString(), v.toString()));
    }

    List<String>? substanceTypes;
    if (global['substance_types'] is List) {
      substanceTypes = (global['substance_types'] as List).map((e) => e.toString()).toList();
    }

    List<String>? sleepSymptoms;
    if (global['sleep_symptoms'] is List) {
      sleepSymptoms = (global['sleep_symptoms'] as List).map((e) => e.toString()).toList();
    }

    List<String>? dietStaples;
    if (global['diet_staples'] is List) {
      dietStaples = (global['diet_staples'] as List).map((e) => e.toString()).toList();
    }

    List<String>? dietOccasionalFoods;
    if (global['diet_occasional_foods'] is List) {
      dietOccasionalFoods = (global['diet_occasional_foods'] as List).map((e) => e.toString()).toList();
    }

    Map<String, String>? dietFoodFrequencies;
    if (global['diet_food_frequencies'] is Map) {
      dietFoodFrequencies = (global['diet_food_frequencies'] as Map).map((k, v) => MapEntry(k.toString(), v.toString()));
    }

    List<String>? drinksTypes;
    if (global['drinks_types'] is List) {
      drinksTypes = (global['drinks_types'] as List).map((e) => e.toString()).toList();
    }

    List<String>? drinksCoffeeTypes;
    if (global['drinks_coffee_types'] is List) {
      drinksCoffeeTypes = (global['drinks_coffee_types'] as List).map((e) => e.toString()).toList();
    }

    List<String>? giSymptoms;
    if (global['gi_symptoms'] is List) {
      giSymptoms = (global['gi_symptoms'] as List).map((e) => e.toString()).toList();
    }

    Map<String, Map<String, String>>? giSymptomDetails;
    if (global['gi_symptom_details'] is Map) {
      giSymptomDetails = (global['gi_symptom_details'] as Map).map(
        (k, v) => MapEntry(
          k.toString(),
          (v is Map)
              ? v.map((ik, iv) => MapEntry(ik.toString(), iv.toString()))
              : <String, String>{},
        ),
      );
    }

    List<String>? activityTypes;
    if (global['activity_types'] is List) {
      activityTypes = (global['activity_types'] as List).map((e) => e.toString()).toList();
    }

    List<String>? chronicCategories;
    if (global['chronic_categories'] is List) {
      chronicCategories = (global['chronic_categories'] as List).map((e) => e.toString()).toList();
    }

    Map<String, Map<String, String>>? chronicConditionDetails;
    if (global['chronic_condition_details'] is Map) {
      chronicConditionDetails = (global['chronic_condition_details'] as Map).map(
        (k, v) => MapEntry(
          k.toString(),
          (v is Map)
              ? v.map((ik, iv) => MapEntry(ik.toString(), iv.toString()))
              : <String, String>{},
        ),
      );
    }

    List<String>? recentEvents;
    if (global['recent_events'] is List) {
      recentEvents = (global['recent_events'] as List).map((e) => e.toString()).toList();
    }

    Map<String, Map<String, String>>? recentEventDetails;
    if (global['recent_event_details'] is Map) {
      recentEventDetails = (global['recent_event_details'] as Map).map(
        (k, v) => MapEntry(
          k.toString(),
          (v is Map)
              ? v.map((ik, iv) => MapEntry(ik.toString(), iv.toString()))
              : <String, String>{},
        ),
      );
    }

    List<String>? infectiousDiagnosed;
    if (global['infectious_diagnosed'] is List) {
      infectiousDiagnosed = (global['infectious_diagnosed'] as List).map((e) => e.toString()).toList();
    }

    List<String>? infectiousTestedNegative;
    if (global['infectious_tested_negative'] is List) {
      infectiousTestedNegative = (global['infectious_tested_negative'] as List).map((e) => e.toString()).toList();
    }

    List<String>? familyHistoryRelatives;
    if (global['family_history_relatives'] is List) {
      familyHistoryRelatives = (global['family_history_relatives'] as List).map((e) => e.toString()).toList();
    }

    Map<String, Map<String, dynamic>>? familyHistoryDetails;
    if (global['family_history_details'] is Map) {
      familyHistoryDetails = (global['family_history_details'] as Map).map((k, v) {
        final normalized = <String, dynamic>{};
        if (v is Map) {
          if (v['conditions'] is List) {
            normalized['conditions'] = (v['conditions'] as List).map((e) => e.toString()).toList();
          }
          if (v['relationship_detail'] != null) {
            normalized['relationship_detail'] = v['relationship_detail'].toString();
          }
          if (v['details'] != null) {
            normalized['details'] = v['details'].toString();
          }
        }
        return MapEntry(k.toString(), normalized);
      });
    }

    List<String>? medicationCategories;
    if (global['medication_categories'] is List) {
      medicationCategories = (global['medication_categories'] as List).map((e) => e.toString()).toList();
    }

    Map<String, Map<String, String>>? medicationDetails;
    if (global['medication_details'] is Map) {
      medicationDetails = (global['medication_details'] as Map).map(
        (k, v) => MapEntry(
          k.toString(),
          (v is Map)
              ? v.map((ik, iv) => MapEntry(ik.toString(), iv.toString()))
              : <String, String>{},
        ),
      );
    }

    return AnamnesisQuestionnaireAnswers(
      ageConfirmation: ageConf,
      gender: gender,
      age: age,
      height: height,
      weight: weight,
      nicotineStatus: nicotineStatus,
      nicotineYears: global['nicotine_years']?.toString().trim(),
      nicotineFreq: global['nicotine_freq']?.toString().trim(),
      alcoholStatus: alcoholStatus,
      alcoholType: global['alcohol_type']?.toString().trim(),
      specFactors: specFactors,
      sleepQuality: sleepQuality,
      dietTypes: dietTypes,
      dietHabits: dietHabits,
      giSignals: giSignals,
      workType: workType,
      workSchedule: global['work_schedule']?.toString().trim(),
      sportLevel: global['sport_level']?.toString().trim(),
      chronicDiseases: chronicDiseases,
      oncoStatus: global['onco_status']?.toString().trim(),
      recentIllness: recentIllness,
      criticalInfections: criticalInfections,
      heredityRisks: heredityRisks,
      medications: medications,
      userTextMedications: global['user_text_medications']?.toString().trim() ?? global['text_medications']?.toString().trim(),
      userTextHeredityRisks: global['user_text_heredity_risks']?.toString().trim() ?? global['text_heredity_risks']?.toString().trim(),
      userTextChronicDiseases: global['user_text_chronic_diseases']?.toString().trim() ?? global['text_chronic_diseases']?.toString().trim(),
      userTextRecentIllness: global['user_text_recent_illness']?.toString().trim() ?? global['text_recent_illness']?.toString().trim(),
      userTextCriticalInfections: global['user_text_critical_infections']?.toString().trim() ?? global['text_critical_infections']?.toString().trim(),
      userTextSpecFactors: global['user_text_spec_factors']?.toString().trim() ?? global['text_spec_factors']?.toString().trim(),
      userTextDietHabits: global['user_text_diet_habits']?.toString().trim() ?? global['text_diet_habits']?.toString().trim(),
      userTextGiSignals: global['user_text_gi_signals']?.toString().trim() ?? global['text_gi_signals']?.toString().trim(),
      ageConfirmedUnusual: global['age_confirmed_unusual'] == true,
      pregnancyStatus: global['pregnancy_status']?.toString().trim(),
      pregnancyTrimester: global['pregnancy_trimester']?.toString().trim(),
      pregnancyWeeks: pregWeeks,
      breastfeedingStatus: global['breastfeeding_status']?.toString().trim(),
      heightConfirmedUnusual: global['height_confirmed_unusual'] == true,
      weightConfirmedUnusual: global['weight_confirmed_unusual'] == true,
      weightChangeStatus: global['weight_change_status']?.toString().trim(),
      weightChangeAmount: wtChangeAmt,
      weightChangeIntentional: global['weight_change_intentional']?.toString().trim(),
      nicotineProducts: nicotineProducts,
      nicotineProductTenure: nicotineProductTenure,
      nicotineCurrentFrequency: global['nicotine_current_frequency']?.toString().trim(),
      nicotineQuantities: nicotineQuantities,
      nicotineQuitWhen: global['nicotine_quit_when']?.toString().trim(),
      alcoholTypes: alcoholTypes,
      alcoholVolumes: alcoholVolumes,
      alcoholComment: global['alcohol_comment']?.toString().trim(),
      userTextAlcohol: global['user_text_alcohol']?.toString().trim() ?? global['text_alcohol']?.toString().trim(),
      substanceTypes: substanceTypes,
      substanceLastUse: global['substance_last_use']?.toString().trim(),
      substanceNotes: global['substance_notes']?.toString().trim() ?? global['text_spec_factors']?.toString().trim(),
      sleepDuration: global['sleep_duration']?.toString().trim(),
      sleepSymptoms: sleepSymptoms,
      sleepSchedule: global['sleep_schedule']?.toString().trim(),
      sleepScheduleNotes: global['sleep_schedule_notes']?.toString().trim(),
      userTextSleep: global['user_text_sleep']?.toString().trim() ?? global['text_sleep']?.toString().trim(),
      dietCustomDetails: global['diet_custom_details']?.toString().trim(),
      dietMealsPerDay: global['diet_meals_per_day']?.toString().trim(),
      dietSnacksPerDay: global['diet_snacks_per_day']?.toString().trim(),
      dietStaples: dietStaples,
      dietOccasionalFoods: dietOccasionalFoods,
      dietFoodFrequencies: dietFoodFrequencies,
      dietExcludedFoodsText: global['diet_excluded_foods_text']?.toString().trim(),
      dietDayDescription: global['diet_day_description']?.toString().trim() ?? global['text_diet_day']?.toString().trim(),
      drinksTotalVolume: global['drinks_total_volume']?.toString().trim(),
      drinksTypes: drinksTypes,
      drinksCoffeeTypes: drinksCoffeeTypes,
      drinksCoffeeFrequency: global['drinks_coffee_frequency']?.toString().trim(),
      drinksCaffeineFrequency: global['drinks_caffeine_frequency']?.toString().trim(),
      drinksDayDescription: global['drinks_day_description']?.toString().trim() ?? global['text_drinks']?.toString().trim(),
      userTextDrinks: global['user_text_drinks']?.toString().trim() ?? global['text_drinks']?.toString().trim(),
      giSymptoms: giSymptoms,
      giSymptomDetails: giSymptomDetails,
      workOccupation: global['work_occupation']?.toString().trim(),
      workStress: global['work_stress']?.toString().trim(),
      userTextWork: global['user_text_work']?.toString().trim() ?? global['text_work']?.toString().trim(),
      activityDaysPerWeek: global['activity_days_per_week']?.toString().trim(),
      activityDurationMinutes: global['activity_duration_minutes']?.toString().trim(),
      activityTypes: activityTypes,
      activityOtherDetails: global['activity_other_details']?.toString().trim(),
      userTextSport: global['user_text_sport']?.toString().trim() ?? global['text_sport']?.toString().trim(),
      chronicCategories: chronicCategories,
      chronicConditionDetails: chronicConditionDetails,
      recentEvents: recentEvents,
      recentEventDetails: recentEventDetails,
      infectiousHistoryStatus: global['infectious_history_status']?.toString().trim(),
      infectiousDiagnosed: infectiousDiagnosed,
      infectiousTestedNegative: infectiousTestedNegative,
      infectiousLastTested: global['infectious_last_tested']?.toString().trim(),
      familyHistoryStatus: global['family_history_status']?.toString().trim(),
      familyHistoryRelatives: familyHistoryRelatives,
      familyHistoryDetails: familyHistoryDetails,
      medicationsStatus: global['medications_status']?.toString().trim(),
      medicationCategories: medicationCategories,
      medicationDetails: medicationDetails,
    );
  }

  /// Whether the anamnesis questionnaire is fully answered and ready for server intake.
  bool get isAnamnesisComplete => buildAnamnesisAnswers() != null;

  static const Set<String> _allowedDraftAnswerKeys = {
    'anamnesis_last_page',
    'age_confirmation',
    'gender',
    'age',
    'age_confirmed_unusual',
    'pregnancy_status',
    'pregnancy_trimester',
    'pregnancy_weeks',
    'breastfeeding_status',
    'height',
    'weight',
    'height_confirmed_unusual',
    'weight_confirmed_unusual',
    'weight_change_status',
    'weight_change_amount',
    'weight_change_intentional',
    'nicotine_status',
    'nicotine_years',
    'nicotine_freq',
    'nicotine_products',
    'nicotine_product_tenure',
    'nicotine_current_frequency',
    'nicotine_quantities',
    'nicotine_quit_when',
    'alcohol_status',
    'alcohol_type',
    'alcohol_types',
    'alcohol_volumes',
    'alcohol_comment',
    'user_text_alcohol',
    'text_alcohol',
    'spec_factors',
    'substance_types',
    'substance_last_use',
    'substance_notes',
    'user_text_spec_factors',
    'text_spec_factors',
    'sleep_quality',
    'sleep_duration',
    'sleep_symptoms',
    'sleep_schedule',
    'sleep_schedule_notes',
    'user_text_sleep',
    'text_sleep',
    'diet_types',
    'diet_custom_details',
    'diet_meals_per_day',
    'diet_snacks_per_day',
    'diet_staples',
    'diet_occasional_foods',
    'diet_food_frequencies',
    'diet_excluded_foods_text',
    'diet_day_description',
    'diet_habits',
    'user_text_diet_habits',
    'text_diet_habits',
    'text_diet_day',
    'drinks_total_volume',
    'drinks_types',
    'drinks_coffee_types',
    'drinks_coffee_frequency',
    'drinks_caffeine_frequency',
    'drinks_day_description',
    'user_text_drinks',
    'text_drinks',
    'gi_signals',
    'gi_symptoms',
    'gi_symptom_details',
    'user_text_gi_signals',
    'text_gi_signals',
    'work_type',
    'work_occupation',
    'work_schedule',
    'work_stress',
    'user_text_work',
    'text_work',
    'sport_level',
    'activity_days_per_week',
    'activity_duration_minutes',
    'activity_types',
    'activity_other_details',
    'user_text_sport',
    'text_sport',
    'chronic_diseases',
    'onco_status',
    'chronic_categories',
    'chronic_condition_details',
    'user_text_chronic_diseases',
    'text_chronic_diseases',
    'recent_illness',
    'recent_events',
    'recent_event_details',
    'user_text_recent_illness',
    'text_recent_illness',
    'critical_infections',
    'infectious_history_status',
    'infectious_diagnosed',
    'infectious_tested_negative',
    'infectious_last_tested',
    'user_text_critical_infections',
    'text_critical_infections',
    'heredity_risks',
    'family_history_status',
    'family_history_relatives',
    'family_history_details',
    'user_text_heredity_risks',
    'text_heredity_risks',
    'medications',
    'medications_status',
    'medication_categories',
    'medication_details',
    'user_text_medications',
    'text_medications',
  };

  static dynamic _canonicalizeJsonValue(dynamic value) {
    if (value is Map) {
      final sorted = SplayTreeMap<String, dynamic>();
      for (final entry in value.entries) {
        if (entry.value != null) {
          sorted[entry.key.toString()] = _canonicalizeJsonValue(entry.value);
        }
      }
      return sorted;
    }
    if (value is List) {
      return value.map(_canonicalizeJsonValue).toList();
    }
    return value;
  }

  static const Set<String> _draftNavigationOnlyKeys = {
    'anamnesis_last_page',
  };

  /// Computes a canonical SHA-256 digest matching backend `compute_canonical_draft_hash`.
  static String computeCanonicalDraftHash(
    Map<String, dynamic> answers,
    int lastCompletedCard,
  ) {
    final canonical = SplayTreeMap<String, dynamic>()
      ..['answers'] = _canonicalizeJsonValue(answers)
      ..['last_completed_card'] = lastCompletedCard;
    return sha256Hex(json.encode(canonical));
  }

  /// Computes a canonical SHA-256 digest of medical draft answers only,
  /// excluding ephemeral UI navigation state (`anamnesis_last_page`), so local
  /// BACK/FORWARD navigation without medical answer edits never raises a false
  /// draft conflict on app restart or server reconciliation.
  static String computeCanonicalDraftMedicalAnswersHash(
    Map<String, dynamic> answers,
  ) {
    final medicalOnly = <String, dynamic>{};
    answers.forEach((key, value) {
      if (!_allowedDraftAnswerKeys.contains(key)) return;
      if (_draftNavigationOnlyKeys.contains(key)) return;
      if (value == null) return;
      if (value is String && value.trim().isEmpty) return;
      medicalOnly[key] = value;
    });
    return sha256Hex(json.encode(_canonicalizeM1Value(medicalOnly)));
  }

  static dynamic _canonicalizeM1Value(dynamic value) {
    if (value is Map) {
      final sorted = SplayTreeMap<String, dynamic>();
      for (final entry in value.entries) {
        if (entry.value != null) {
          sorted[entry.key.toString()] = _canonicalizeM1Value(entry.value);
        }
      }
      return sorted;
    }
    if (value is List) {
      return value.map(_canonicalizeM1Value).toList();
    }
    if (value is double && value.isFinite && value == value.truncateToDouble()) {
      return value.toInt();
    }
    if (value is String) {
      return value.trim();
    }
    return value;
  }

  /// Computes the canonical SHA-256 digest of validated M1 questionnaire answers,
  /// aligned with backend `compute_canonical_m1_payload_hash` (strictly distinct
  /// from `computeCanonicalDraftHash`, which hashes progressive draft structure).
  static String computeCanonicalM1AnswersHash(Map<String, dynamic> answersJson) {
    final canonical = _canonicalizeM1Value(answersJson);
    return sha256Hex(json.encode(canonical));
  }

  /// Generates an opaque, patient-bound, cycle-independent Idempotency-Key for a
  /// single logical M1 FINISH operation. Contains zero plaintext medical answers.
  static String generateM1IdempotencyKey({
    required String patientId,
    required String answersSnapshotHash,
    String? expectedCycleId,
  }) {
    final rng = Random.secure();
    final nonce = '${DateTime.now().microsecondsSinceEpoch}_'
        '${++_idempotencyKeySeq}_'
        '${rng.nextInt(1 << 30)}_${rng.nextInt(1 << 30)}';
    final patientTag = sha256Hex('aegis_m1_patient:$patientId').substring(0, 12);
    final cycleTag =
        (expectedCycleId != null && expectedCycleId.trim().isNotEmpty)
            ? expectedCycleId.trim()
            : 'auto';
    final opTag = sha256Hex(
      'aegis_m1_op:$patientId:$cycleTag:$answersSnapshotHash:$nonce',
    ).substring(0, 24);
    return 'm1_${patientTag}_$opTag';
  }

  /// Extracts an allowlisted snapshot of confirmed anamnesis fields for server draft sync.
  Map<String, dynamic> buildAnamnesisDraftPayload() {
    final global = _systemFolders['global'];
    if (global == null) return <String, dynamic>{};
    final result = <String, dynamic>{};
    for (final key in _allowedDraftAnswerKeys) {
      if (global.containsKey(key) && global[key] != null) {
        final rawVal = global[key];
        if (rawVal is String && rawVal.trim().isEmpty) continue;
        result[key] = json.decode(json.encode(rawVal));
      }
    }
    return result;
  }

  /// Enqueues an asynchronous background server draft update after a card passes
  /// client validation and user presses NEXT. Never blocks UI transitions.
  Future<void> enqueueConfirmedAnamnesisDraftSync({
    required int completedCard,
    AegisApiClient? apiClient,
    AuthSessionManager? authSessionManager,
  }) async {
    if (_isDisposed || isAnamnesisSynced) return;
    final int card = completedCard.clamp(0, 16);
    _draftClientSequence += 1;
    if (card > _draftConfirmedCard) {
      _draftConfirmedCard = card;
    }
    final payload = buildAnamnesisDraftPayload();
    final hash = computeCanonicalDraftHash(payload, _draftConfirmedCard);
    _draftPendingHash = hash;
    _draftPendingSequence = _draftClientSequence;
    _draftLastSyncError = null;
    await _persist();

    if (apiClient != null) {
      unawaited(
        _drainAnamnesisDraftSyncQueue(
          apiClient: apiClient,
          authSessionManager: authSessionManager,
        ),
      );
    }
  }

  /// Attempts to flush any pending local draft updates to the server (used on
  /// reconnect, app startup recovery, or explicit retry).
  Future<void> flushPendingAnamnesisDraftSync({
    required AegisApiClient apiClient,
    AuthSessionManager? authSessionManager,
  }) async {
    if (_isDisposed || isAnamnesisSynced || _draftHasConflict) return;
    if (!hasPendingAnamnesisDraftSync) return;
    await _drainAnamnesisDraftSyncQueue(
      apiClient: apiClient,
      authSessionManager: authSessionManager,
    );
  }

  Future<void> _drainAnamnesisDraftSyncQueue({
    required AegisApiClient apiClient,
    AuthSessionManager? authSessionManager,
  }) {
    if (_activeDraftSyncFuture != null) {
      return _activeDraftSyncFuture!;
    }
    final future = _runDraftSyncLoop(
      apiClient: apiClient,
      authSessionManager: authSessionManager,
    ).whenComplete(() {
      _activeDraftSyncFuture = null;
      _isDraftSyncInFlight = false;
    });
    _activeDraftSyncFuture = future;
    return future;
  }

  void _setDraftConflict({
    required int serverVersion,
    required int serverSequence,
    required int serverCard,
    required String serverHash,
    required Map<String, dynamic> serverAnswers,
    String? updatedAtUtc,
  }) {
    _draftHasConflict = true;
    _draftConflictServerVersion = serverVersion;
    _draftConflictServerSequence = serverSequence;
    _draftConflictServerCard = serverCard;
    _draftConflictServerHash = serverHash;
    _draftConflictServerAnswers = Map<String, dynamic>.from(serverAnswers);
    _draftConflictUpdatedAt = updatedAtUtc;
    notifyListeners();
  }

  void _applyDraftAnswersMap(Map<String, dynamic> rawAnswers) {
    final global = _systemFolders['global'] ??= <String, dynamic>{};
    for (final k in _allowedDraftAnswerKeys) {
      global.remove(k);
    }
    if (_systemFolders['notes_export'] != null) {
      for (final k in _allowedDraftAnswerKeys) {
        _systemFolders['notes_export']!.remove('anamnesis_$k');
        _systemFolders['notes_export']!.remove('anamnesis_text_$k');
      }
    }
    rawAnswers.forEach((key, value) {
      if (_allowedDraftAnswerKeys.contains(key) && value != null) {
        global[key] = json.decode(json.encode(value));
      }
    });
    _rebuildAnamnesisDerivations();
    _hydrationRevision++;
  }

  /// Reconciles server draft fetched via `GET /api/v1/client/anamnesis/draft`.
  /// Restores seamlessly when local device has no draft; raises an explicit
  /// conflict state when local and server drafts have diverged.
  Future<void> reconcileServerAnamnesisDraft(
    AnamnesisDraftResponse serverDraft, {
    String? expectedPatientId,
  }) async {
    if (_isDisposed || isAnamnesisSynced) return;
    if (expectedPatientId != null && _activePatientId != expectedPatientId) {
      return;
    }
    if (!serverDraft.exists || serverDraft.isFinalized) return;

    final localPayload = buildAnamnesisDraftPayload();
    final localHash =
        computeCanonicalDraftHash(localPayload, _draftConfirmedCard);
    final serverHash = serverDraft.payloadHash ??
        computeCanonicalDraftHash(
            serverDraft.answers, serverDraft.lastCompletedCard);

    const pristineDraftKeys = {'age_confirmation', 'anamnesis_last_page'};
    final bool isLocalPristine = _draftClientSequence == 0 &&
        localPayload.keys.every(pristineDraftKeys.contains);

    if (serverDraft.isReturningCycle) {
      final String? serverCycleId = serverDraft.cycleId?.trim();
      if (serverCycleId != null &&
          serverCycleId.isNotEmpty &&
          !_isConsiliumCompleted) {
        _isNeoReassessment = true;
        if (_consiliumCycleId == null || _consiliumCycleId!.isEmpty) {
          _consiliumCycleId = serverCycleId;
        }
      }
      if (serverDraft.returningBannerDismissed &&
          serverCycleId != null &&
          serverCycleId.isNotEmpty) {
        _neoReturningBannerDismissedCycleId = serverCycleId;
      }
      if (serverDraft.prefilledFromCycleId != null &&
          serverDraft.prefilledFromCycleId!.trim().isNotEmpty) {
        _neoPrefillSourceCycleId = serverDraft.prefilledFromCycleId!.trim();
      }
    }

    // Freshly initialized empty Neo server draft (draft_version == 0, empty answers):
    // align server version without wiping age_confirmation or raising a false conflict.
    if (serverDraft.answers.isEmpty && serverDraft.draftVersion == 0) {
      if (isLocalPristine) {
        _draftServerVersion = 0;
        _draftHasConflict = false;
        await _persist();
        notifyListeners();
      }
      return;
    }

    if (isLocalPristine) {
      final bool hadConfirmedAge =
          _systemFolders['global']?['age_confirmation'] == 'Confirmed';
      _applyDraftAnswersMap(serverDraft.answers);
      final global = _systemFolders['global'] ??= <String, dynamic>{};
      if (hadConfirmedAge && global['age_confirmation'] == null) {
        global['age_confirmation'] = 'Confirmed';
      }
      if ((global['anamnesis_last_page'] == null ||
              (_isNeoReassessment && serverDraft.lastCompletedCard > 0)) &&
          (global['age_confirmation'] == 'Confirmed' ||
              serverDraft.lastCompletedCard >= 0)) {
        global['anamnesis_last_page'] =
            (serverDraft.lastCompletedCard + 1).clamp(1, 16);
      }
      _draftServerVersion = serverDraft.draftVersion;
      _draftClientSequence = serverDraft.clientSequence;
      _draftConfirmedCard = serverDraft.lastCompletedCard;
      _draftLastSyncedHash = serverHash;
      _draftPendingHash = null;
      _draftHasConflict = false;
      await _persist();
      notifyListeners();
      return;
    }

    final Map<String, dynamic> normalizedServerAnswers =
        Map<String, dynamic>.from(serverDraft.answers);
    if (localPayload['age_confirmation'] == 'Confirmed' &&
        !normalizedServerAnswers.containsKey('age_confirmation')) {
      normalizedServerAnswers['age_confirmation'] = 'Confirmed';
    }

    final String localMedicalHash =
        computeCanonicalDraftMedicalAnswersHash(localPayload);
    final String serverMedicalHash =
        computeCanonicalDraftMedicalAnswersHash(normalizedServerAnswers);

    if (localHash == serverHash || localMedicalHash == serverMedicalHash) {
      final bool wasFreshLocalSequence = _draftClientSequence == 0;
      _draftServerVersion = serverDraft.draftVersion;
      _draftClientSequence = _draftClientSequence < serverDraft.clientSequence
          ? serverDraft.clientSequence
          : _draftClientSequence;
      _draftConfirmedCard = _draftConfirmedCard < serverDraft.lastCompletedCard
          ? serverDraft.lastCompletedCard
          : _draftConfirmedCard;
      if (wasFreshLocalSequence &&
          _isNeoReassessment &&
          serverDraft.lastCompletedCard > 0) {
        final global = _systemFolders['global'] ??= <String, dynamic>{};
        global['anamnesis_last_page'] =
            (serverDraft.lastCompletedCard + 1).clamp(1, 16);
      }
      _draftLastSyncedHash = serverHash;
      _draftPendingHash = null;
      _draftHasConflict = false;
      await _persist();
      notifyListeners();
      return;
    }

    // Explicit non-silent divergence policy
    _setDraftConflict(
      serverVersion: serverDraft.draftVersion,
      serverSequence: serverDraft.clientSequence,
      serverCard: serverDraft.lastCompletedCard,
      serverHash: serverHash,
      serverAnswers: serverDraft.answers,
      updatedAtUtc: serverDraft.updatedAtUtc,
    );
  }

  Future<void> resolveDraftConflictUseServer() async {
    if (!_draftHasConflict || _draftConflictServerAnswers == null) return;
    _applyDraftAnswersMap(_draftConflictServerAnswers!);
    _draftServerVersion = _draftConflictServerVersion;
    _draftClientSequence = _draftClientSequence > _draftConflictServerSequence
        ? _draftClientSequence
        : _draftConflictServerSequence;
    _draftConfirmedCard = _draftConflictServerCard;
    _draftLastSyncedHash = _draftConflictServerHash;
    _draftPendingHash = null;
    _draftHasConflict = false;
    _draftConflictServerAnswers = null;
    _draftConflictServerVersion = null;
    await _persist();
    notifyListeners();
  }

  Future<void> resolveDraftConflictKeepLocal({
    required AegisApiClient apiClient,
    AuthSessionManager? authSessionManager,
  }) async {
    if (!_draftHasConflict) return;
    _draftServerVersion = _draftConflictServerVersion;
    _draftClientSequence = (_draftClientSequence > _draftConflictServerSequence
            ? _draftClientSequence
            : _draftConflictServerSequence) +
        1;
    final payload = buildAnamnesisDraftPayload();
    _draftPendingHash = computeCanonicalDraftHash(payload, _draftConfirmedCard);
    _draftPendingSequence = _draftClientSequence;
    _draftHasConflict = false;
    _draftConflictServerAnswers = null;
    _draftConflictServerVersion = null;
    await _persist();
    notifyListeners();
    await _drainAnamnesisDraftSyncQueue(
      apiClient: apiClient,
      authSessionManager: authSessionManager,
    );
  }

  Future<void> _runDraftSyncLoop({
    required AegisApiClient apiClient,
    AuthSessionManager? authSessionManager,
  }) async {
    _isDraftSyncInFlight = true;
    while (!_isDisposed) {
      if (isAnamnesisSynced || _draftHasConflict) break;

      final sessionManager = authSessionManager ?? _authSessionManager;
      final String? confirmedPatientId =
          sessionManager?.confirmedAttributionPatientId ?? _activePatientId;
      final bool isAuthenticated =
          (sessionManager?.isAuthenticated ?? false) &&
              confirmedPatientId != null &&
              confirmedPatientId.isNotEmpty;
      if (!isAuthenticated) break;

      final session = sessionManager?.currentSession;
      if (session != null && !session.hasScope('cascade:intake')) {
        break;
      }

      final int capturedEpoch = _sessionEpoch;
      final String capturedPatientId = confirmedPatientId;

      final int targetSeq = _draftClientSequence;
      final int targetCard = _draftConfirmedCard;
      final Map<String, dynamic> payload = buildAnamnesisDraftPayload();
      final String targetHash = computeCanonicalDraftHash(payload, targetCard);

      if (_draftPendingHash == null && _draftLastSyncedHash == targetHash) {
        break;
      }

      await flushPendingWrites(patientId: capturedPatientId);
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != capturedPatientId ||
          isAnamnesisSynced) {
        break;
      }

      try {
        final response = await apiClient.saveAnamnesisDraft(
          AnamnesisDraftPutRequest(
            answers: payload,
            lastCompletedCard: targetCard,
            clientSequence: targetSeq,
            payloadHash: targetHash,
            expectedVersion: _draftServerVersion,
          ),
        );

        // Post-network patient/epoch/finalization fencing
        if (_isDisposed ||
            _sessionEpoch != capturedEpoch ||
            _activePatientId != capturedPatientId ||
            isAnamnesisSynced) {
          break;
        }

        if (response.isFinalized) {
          _draftPendingHash = null;
          await _persist();
          break;
        }

        if (response.staleIgnored && !response.applied) {
          // Server had a higher client_sequence (e.g. from another device)
          if (_draftClientSequence == targetSeq &&
              response.payloadHash != null &&
              response.payloadHash != targetHash) {
            final bool medicalAnswersEqual =
                computeCanonicalDraftMedicalAnswersHash(payload) ==
                    computeCanonicalDraftMedicalAnswersHash(response.answers);
            if (!medicalAnswersEqual) {
              _setDraftConflict(
                serverVersion: response.draftVersion,
                serverSequence: response.clientSequence,
                serverCard: response.lastCompletedCard,
                serverHash: response.payloadHash!,
                serverAnswers: response.answers,
                updatedAtUtc: response.updatedAtUtc,
              );
            } else {
              _draftServerVersion = response.draftVersion;
              _draftClientSequence =
                  _draftClientSequence < response.clientSequence
                      ? response.clientSequence
                      : _draftClientSequence;
              _draftConfirmedCard =
                  _draftConfirmedCard < response.lastCompletedCard
                      ? response.lastCompletedCard
                      : _draftConfirmedCard;
              _draftLastSyncedHash = response.payloadHash;
              _draftPendingHash = null;
              _draftHasConflict = false;
              await _persist();
              notifyListeners();
            }
          } else {
            _draftServerVersion = response.draftVersion;
          }
          break;
        }

        // Only update synced hash if no newer local edits superseded this sequence
        _draftServerVersion = response.draftVersion;
        _draftLastSyncedHash = targetHash;
        _draftLastSyncError = null;

        if (_draftClientSequence == targetSeq) {
          _draftPendingHash = null;
          await _persist();
          notifyListeners();
          break;
        }
        // Newer card edits occurred while in-flight -> coalesce & continue loop
        await _persist();
      } on AnamnesisDraftConflictException catch (conflict) {
        if (_isDisposed ||
            _sessionEpoch != capturedEpoch ||
            _activePatientId != capturedPatientId ||
            isAnamnesisSynced) {
          break;
        }
        if (conflict.reason == 'already_finalized') {
          _draftLastSyncError = conflict.message;
          break;
        }
        final bool medicalAnswersEqual =
            computeCanonicalDraftMedicalAnswersHash(payload) ==
                computeCanonicalDraftMedicalAnswersHash(conflict.serverAnswers);
        if (medicalAnswersEqual) {
          _draftServerVersion = conflict.serverDraftVersion;
          _draftClientSequence =
              _draftClientSequence < conflict.serverClientSequence
                  ? conflict.serverClientSequence
                  : _draftClientSequence;
          _draftConfirmedCard =
              _draftConfirmedCard < conflict.serverLastCompletedCard
                  ? conflict.serverLastCompletedCard
                  : _draftConfirmedCard;
          _draftLastSyncedHash = conflict.serverPayloadHash;
          _draftPendingHash = null;
          _draftHasConflict = false;
          await _persist();
          notifyListeners();
          break;
        }
        _setDraftConflict(
          serverVersion: conflict.serverDraftVersion,
          serverSequence: conflict.serverClientSequence,
          serverCard: conflict.serverLastCompletedCard,
          serverHash: conflict.serverPayloadHash,
          serverAnswers: conflict.serverAnswers,
          updatedAtUtc: conflict.updatedAtUtc,
        );
        break;
      } on AegisApiException catch (e) {
        if (_isDisposed ||
            _sessionEpoch != capturedEpoch ||
            _activePatientId != capturedPatientId) {
          break;
        }
        _draftLastSyncError = e.message;
        notifyListeners();
        break;
      } catch (e) {
        if (_isDisposed ||
            _sessionEpoch != capturedEpoch ||
            _activePatientId != capturedPatientId) {
          break;
        }
        _draftLastSyncError = e.toString();
        notifyListeners();
        break;
      }
    }
  }

  Future<void> _persistBestEffort() async {
    try {
      await _persist();
    } catch (_) {}
  }

  bool _isFenceBroken(
    int capturedEpoch,
    String capturedPatientId, [
    bool Function()? shouldContinuePolling,
  ]) {
    if (_isDisposed ||
        _sessionEpoch != capturedEpoch ||
        _activePatientId != capturedPatientId) {
      return true;
    }
    if (shouldContinuePolling != null && !shouldContinuePolling()) {
      return true;
    }
    return false;
  }

  static Duration _resolveM1PollDelay(
    Duration? retryAfter,
    Duration? pollDelayOverride,
  ) {
    if (pollDelayOverride != null) return pollDelayOverride;
    if (retryAfter != null && retryAfter.inSeconds >= 0) {
      // Respect server Retry-After bounded safely between 1s and 10s (or 0 in tests).
      if (retryAfter == Duration.zero) return Duration.zero;
      if (retryAfter > const Duration(seconds: 10)) {
        return const Duration(seconds: 10);
      }
      return retryAfter;
    }
    return defaultM1RetryAfterDelay;
  }

  /// Evaluates server `GET /cascade/status` against [pending] and current local answers,
  /// enforcing patient attribution, Initial vs Neo cycle isolation, and snapshot identity.
  ({
    String kind, // completed | in_flight | not_started | blocker
    AnamnesisIntakeClientResponse? response,
    String? blockerCode,
    String? blockerMessage,
    String? inFlightCycleId,
    String? inFlightHash,
    String? expiresAtUtc,
  }) _evaluateServerStatusForPending(
    ClientCascadeStatusResponse status, {
    required PendingM1Submission pending,
    required String? currentAnswersHash,
    required bool allowEditedSnapshotComparison,
  }) {
    final statusPatient = status.patientId.trim();
    if (statusPatient.isNotEmpty && statusPatient != pending.patientId) {
      return (
        kind: 'blocker',
        response: null,
        blockerCode: 'patient_mismatch',
        blockerMessage:
            'Server cascade status belongs to a different patient session.',
        inFlightCycleId: null,
        inFlightHash: null,
        expiresAtUtc: null,
      );
    }

    if (!allowEditedSnapshotComparison &&
        currentAnswersHash != null &&
        currentAnswersHash != pending.answersSnapshotHash) {
      return (
        kind: 'blocker',
        response: null,
        blockerCode: 'changed_answers_while_pending',
        blockerMessage:
            'Anamnesis answers were edited after the previous submission. Review and tap FINISH to submit updated answers.',
        inFlightCycleId: null,
        inFlightHash: null,
        expiresAtUtc: null,
      );
    }

    final statusCycleId = status.activeCycleId?.trim();
    final bool hasCycleId =
        status.hasActiveCycle && statusCycleId != null && statusCycleId.isNotEmpty;

    final bool isNeoContext = pending.isNeoCycle || _isNeoReassessment;
    if (hasCycleId && isNeoContext) {
      final bool matchesPreviousCycle1 =
          _neoPreviousCycleId != null && statusCycleId == _neoPreviousCycleId;
      final bool inCompletedHistory = _consiliumHistory.containsKey(statusCycleId);
      if (matchesPreviousCycle1 ||
          !status.isNeoReassessment ||
          inCompletedHistory) {
        return (
          kind: 'blocker',
          response: null,
          blockerCode: 'stale_cycle1_result_for_neo',
          blockerMessage:
              'Server returned Cycle 1 status instead of active Neo Cycle 2; refusing to mark Neo M1 complete.',
          inFlightCycleId: null,
          inFlightHash: null,
          expiresAtUtc: null,
        );
      }
    }

    if (pending.expectedCycleId != null &&
        hasCycleId &&
        statusCycleId != pending.expectedCycleId) {
      return (
        kind: 'blocker',
        response: null,
        blockerCode: 'cycle_mismatch',
        blockerMessage:
            'Server active cycle ($statusCycleId) does not match expected cycle (${pending.expectedCycleId}).',
        inFlightCycleId: null,
        inFlightHash: null,
        expiresAtUtc: null,
      );
    }

    if (hasCycleId && status.isM1InFlight) {
      return (
        kind: 'in_flight',
        response: null,
        blockerCode: null,
        blockerMessage: null,
        inFlightCycleId: statusCycleId,
        inFlightHash: status.inFlightM1PayloadHash,
        expiresAtUtc: status.m1LeaseExpiresAtUtc,
      );
    }

    if (hasCycleId && status.hasPreparatoryAnamnesis) {
      final String? srvHash = status.preparatoryAnamnesisPayloadHash?.trim();
      final String expectedHash =
          pending.serverPayloadHash ?? pending.answersSnapshotHash;

      if (srvHash != null && srvHash.isNotEmpty) {
        if (srvHash != pending.answersSnapshotHash &&
            srvHash != pending.serverPayloadHash) {
          return (
            kind: 'blocker',
            response: null,
            blockerCode: 'm1_result_snapshot_mismatch',
            blockerMessage:
                'Server completed M1 for a different answer snapshot (hash mismatch); cannot confirm this submission automatically.',
            inFlightCycleId: null,
            inFlightHash: null,
            expiresAtUtc: null,
          );
        }
      } else if (pending.serverPayloadHash != null) {
        return (
          kind: 'blocker',
          response: null,
          blockerCode: 'missing_server_payload_hash',
          blockerMessage:
              'Cannot verify completed M1 snapshot ownership without server payload hash.',
          inFlightCycleId: null,
          inFlightHash: null,
          expiresAtUtc: null,
        );
      }

      return (
        kind: 'completed',
        response: AnamnesisIntakeClientResponse(
          cycleId: statusCycleId,
          status: 'processed',
          intakeVersion:
              status.preparatoryAnamnesisVersion ?? _anamnesisIntakeVersion ?? 1,
          createdAtUtc: DateTime.now().toUtc().toIso8601String(),
          payloadHash: srvHash ?? expectedHash,
          idempotentReplay: true,
          privacyNotice: 'Recovered completed M1 intake status from server',
        ),
        blockerCode: null,
        blockerMessage: null,
        inFlightCycleId: statusCycleId,
        inFlightHash: srvHash,
        expiresAtUtc: null,
      );
    }

    return (
      kind: 'not_started',
      response: null,
      blockerCode: null,
      blockerMessage: null,
      inFlightCycleId: statusCycleId,
      inFlightHash: null,
      expiresAtUtc: null,
    );
  }

  Future<AnamnesisIntakeClientResponse?> _performSafeIdempotentReplay({
    required AegisApiClient apiClient,
    required PendingM1Submission pending,
    required int capturedEpoch,
    required String capturedPatientId,
  }) async {
    final frozenAnswers =
        AnamnesisQuestionnaireAnswers.fromMap(pending.answersSnapshotJson);
    final resp = await apiClient.submitAnamnesisIntake(
      AnamnesisIntakeRequest(answers: frozenAnswers),
      idempotencyKey: pending.idempotencyKey,
    );
    if (_isDisposed ||
        _sessionEpoch != capturedEpoch ||
        _activePatientId != capturedPatientId) {
      return null;
    }
    return resp;
  }

  /// Queries `GET /api/v1/client/cascade/status` before dispatching a retry of M1 intake
  /// to avoid re-invoking M1 if the backend already completed it during a timed-out request.
  Future<AnamnesisIntakeClientResponse?> _tryRecoverCompletedM1FromServer({
    required AegisApiClient apiClient,
    required String capturedPatientId,
    required int capturedEpoch,
    PendingM1Submission? pending,
    String? currentAnswersHash,
  }) async {
    try {
      final status = await apiClient.getCascadeStatus();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          _activePatientId != capturedPatientId) {
        return null;
      }
      final effectivePending = pending ?? _pendingM1Submission;
      if (effectivePending == null) {
        final statusPatient = status.patientId.trim();
        if (statusPatient.isNotEmpty && statusPatient != capturedPatientId) {
          return null;
        }
        final activeCycleId = status.activeCycleId?.trim();
        if (_isNeoReassessment &&
            ((_neoPreviousCycleId != null &&
                    activeCycleId == _neoPreviousCycleId) ||
                !status.isNeoReassessment ||
                (activeCycleId != null &&
                    _consiliumHistory.containsKey(activeCycleId)))) {
          return null;
        }
        if (status.hasActiveCycle &&
            !status.isM1InFlight &&
            status.hasPreparatoryAnamnesis &&
            activeCycleId != null &&
            activeCycleId.isNotEmpty) {
          return AnamnesisIntakeClientResponse(
            cycleId: activeCycleId,
            status: 'processed',
            intakeVersion:
                status.preparatoryAnamnesisVersion ?? _anamnesisIntakeVersion ?? 1,
            createdAtUtc: DateTime.now().toUtc().toIso8601String(),
            payloadHash: status.preparatoryAnamnesisPayloadHash,
            idempotentReplay: true,
            privacyNotice: 'Recovered completed M1 intake status from server',
          );
        }
        return null;
      }

      final outcome = _evaluateServerStatusForPending(
        status,
        pending: effectivePending,
        currentAnswersHash: currentAnswersHash,
        allowEditedSnapshotComparison: false,
      );
      if (outcome.kind == 'completed') {
        return outcome.response;
      }
      return null;
    } on AegisCycleNotFoundException {
      // Legacy unit mocks may not mock GET /cascade/status; allow normal POST fallback.
      return null;
    }
  }

  /// Bounded polling loop when server reports `m1_in_flight` (`HTTP 409` or `status.isM1InFlight`).
  /// Never issues blind duplicate POST requests; respects `Retry-After` (default 3s);
  /// stops immediately on patient switch, disposal, or screen destruction.
  Future<({
    AnamnesisIntakeClientResponse? completedResponse,
    AnamnesisSyncStatus? failureStatus,
    String? failureMessage,
    String? blockerCode,
  })> _pollCascadeStatusDuringM1InFlight({
    required AegisApiClient apiClient,
    required PendingM1Submission pending,
    required int capturedEpoch,
    required String capturedPatientId,
    required String? currentAnswersHash,
    Duration? initialRetryAfter,
    Duration? pollDelayOverride,
    int? maxStatusPollsOverride,
    bool performIdempotentReplay = false,
    bool Function()? shouldContinuePolling,
  }) async {
    final int maxPolls = (maxStatusPollsOverride ?? defaultM1MaxStatusPolls).clamp(1, 30);
    final Duration delay = _resolveM1PollDelay(initialRetryAfter, pollDelayOverride);
    PendingM1Submission workingPending = pending;

    for (int poll = 0; poll < maxPolls; poll++) {
      if (_isFenceBroken(capturedEpoch, capturedPatientId, shouldContinuePolling)) {
        return (
          completedResponse: null,
          failureStatus: AnamnesisSyncStatus.inFlight,
          failureMessage:
              'Polling stopped cleanly; pending anamnesis submission is preserved.',
          blockerCode: 'polling_cancelled',
        );
      }

      _anamnesisSyncStatus = AnamnesisSyncStatus.inFlight;
      _m1InFlightStatusMessage =
          'Server is analyzing your anamnesis (${poll + 1}/$maxPolls)...';
      _anamnesisSyncError = null;
      notifyListeners();

      if (delay > Duration.zero) {
        await Future<void>.delayed(delay);
      }

      if (_isFenceBroken(capturedEpoch, capturedPatientId, shouldContinuePolling)) {
        return (
          completedResponse: null,
          failureStatus: AnamnesisSyncStatus.inFlight,
          failureMessage:
              'Polling stopped cleanly; pending anamnesis submission is preserved.',
          blockerCode: 'polling_cancelled',
        );
      }

      ClientCascadeStatusResponse status;
      try {
        status = await apiClient.getCascadeStatus();
      } on AegisCycleNotFoundException {
        workingPending = workingPending.copyWith(
          state: 'uncertain',
          lastBlockerCode: 'status_endpoint_not_found',
          lastBlockerMessage:
              'Unable to verify server M1 status (status endpoint unavailable).',
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
        );
        _pendingM1Submission = workingPending;
        _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
        _m1InFlightStatusMessage = null;
        await _persistBestEffort();
        return (
          completedResponse: null,
          failureStatus: AnamnesisSyncStatus.uncertain,
          failureMessage: workingPending.lastBlockerMessage,
          blockerCode: workingPending.lastBlockerCode,
        );
      } on AegisAuthException catch (e) {
        _anamnesisSyncStatus = AnamnesisSyncStatus.unauthorized;
        _m1InFlightStatusMessage = null;
        return (
          completedResponse: null,
          failureStatus: AnamnesisSyncStatus.unauthorized,
          failureMessage: 'Session expired during status verification: ${e.message}',
          blockerCode: 'unauthorized',
        );
      } on AegisForbiddenException catch (e) {
        _anamnesisSyncStatus = AnamnesisSyncStatus.insufficientScopes;
        _m1InFlightStatusMessage = null;
        return (
          completedResponse: null,
          failureStatus: AnamnesisSyncStatus.insufficientScopes,
          failureMessage: 'Forbidden during status verification: ${e.message}',
          blockerCode: 'insufficient_scopes',
        );
      } on AegisApiException catch (e) {
        // Transient GET /status network, timeout, or 5xx error:
        // NEVER treat GET failure as completion or trigger duplicate POST!
        if (poll < maxPolls - 1 &&
            (e is AegisNetworkException ||
                e is AegisTimeoutException ||
                e is AegisServiceUnavailableException)) {
          continue;
        }
        workingPending = workingPending.copyWith(
          state: 'uncertain',
          lastBlockerCode: 'status_unavailable',
          lastBlockerMessage:
              'Server is temporarily unreachable while verifying anamnesis status. Your submission key is preserved safely.',
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
        );
        _pendingM1Submission = workingPending;
        _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
        _m1InFlightStatusMessage = null;
        await _persistBestEffort();
        return (
          completedResponse: null,
          failureStatus: AnamnesisSyncStatus.uncertain,
          failureMessage: workingPending.lastBlockerMessage,
          blockerCode: 'status_unavailable',
        );
      }

      if (_isFenceBroken(capturedEpoch, capturedPatientId, shouldContinuePolling)) {
        return (
          completedResponse: null,
          failureStatus: AnamnesisSyncStatus.inFlight,
          failureMessage:
              'Polling stopped cleanly; pending anamnesis submission is preserved.',
          blockerCode: 'polling_cancelled',
        );
      }

      final outcome = _evaluateServerStatusForPending(
        status,
        pending: workingPending,
        currentAnswersHash: currentAnswersHash,
        allowEditedSnapshotComparison: false,
      );

      if (outcome.kind == 'completed') {
        var finalResp = outcome.response!;
        if (performIdempotentReplay) {
          final replayed = await _performSafeIdempotentReplay(
            apiClient: apiClient,
            pending: workingPending,
            capturedEpoch: capturedEpoch,
            capturedPatientId: capturedPatientId,
          );
          if (_isFenceBroken(
              capturedEpoch, capturedPatientId, shouldContinuePolling)) {
            return (
              completedResponse: null,
              failureStatus: AnamnesisSyncStatus.inFlight,
              failureMessage: 'Patient or screen changed during replay.',
              blockerCode: 'polling_cancelled',
            );
          }
          if (replayed != null) {
            finalResp = replayed;
          }
        }
        _m1InFlightStatusMessage = null;
        return (
          completedResponse: finalResp,
          failureStatus: null,
          failureMessage: null,
          blockerCode: null,
        );
      }

      if (outcome.kind == 'in_flight') {
        workingPending = workingPending.copyWith(
          inFlightCycleId: outcome.inFlightCycleId,
          serverPayloadHash: outcome.inFlightHash,
          expiresAtUtc: outcome.expiresAtUtc,
          state: 'in_flight',
          clearBlocker: true,
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
        );
        _pendingM1Submission = workingPending;
        await _persistBestEffort();
        continue;
      }

      if (outcome.kind == 'blocker') {
        workingPending = workingPending.copyWith(
          state: 'uncertain',
          lastBlockerCode: outcome.blockerCode,
          lastBlockerMessage: outcome.blockerMessage,
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
        );
        _pendingM1Submission = workingPending;
        _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
        _m1InFlightStatusMessage = null;
        await _persistBestEffort();
        return (
          completedResponse: null,
          failureStatus: AnamnesisSyncStatus.uncertain,
          failureMessage: outcome.blockerMessage,
          blockerCode: outcome.blockerCode,
        );
      }

      // outcome.kind == 'not_started': server lease cleared without saved M1 (e.g. server crash).
      workingPending = workingPending.copyWith(
        state: 'timed_out',
        lastBlockerCode: 'server_in_flight_cleared_without_result',
        lastBlockerMessage:
            'Previous server processing did not finish. Draft and Idempotency-Key saved — tap FINISH to retry.',
        updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
      );
      _pendingM1Submission = workingPending;
      _anamnesisSyncStatus = AnamnesisSyncStatus.offline;
      _m1InFlightStatusMessage = null;
      await _persistBestEffort();
      return (
        completedResponse: null,
        failureStatus: AnamnesisSyncStatus.offline,
        failureMessage: workingPending.lastBlockerMessage,
        blockerCode: workingPending.lastBlockerCode,
      );
    }

    // Bounded poll budget exhausted while server still reported is_m1_in_flight=true.
    workingPending = workingPending.copyWith(
      state: 'in_flight',
      lastBlockerCode: 'poll_budget_exhausted',
      lastBlockerMessage:
          'Server is still analyzing your anamnesis. You can safely continue using the app and return later.',
      updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
    );
    _pendingM1Submission = workingPending;
    _anamnesisSyncStatus = AnamnesisSyncStatus.inFlight;
    _m1InFlightStatusMessage = workingPending.lastBlockerMessage;
    await _persistBestEffort();
    return (
      completedResponse: null,
      failureStatus: AnamnesisSyncStatus.inFlight,
      failureMessage: workingPending.lastBlockerMessage,
      blockerCode: 'poll_budget_exhausted',
    );
  }

  /// Passively verifies a preserved pending M1 submission via `GET /api/v1/client/cascade/status`.
  /// NEVER triggers a blind `POST /intake/anamnesis`. Used when reopening AnamnesisScreen
  /// or returning to the flow while an M1 submission is pending.
  Future<AnamnesisSyncResult?> checkPendingM1RecoveryStatus({
    required AegisApiClient apiClient,
    AuthSessionManager? authSessionManager,
    bool performIdempotentReplay = false,
    bool pollIfInFlight = false,
    Duration? pollDelayOverride,
    int? maxStatusPollsOverride,
    bool Function()? shouldContinuePolling,
  }) async {
    final sessionManager = authSessionManager ?? _authSessionManager;
    final String? confirmedPatientId =
        sessionManager?.confirmedAttributionPatientId ?? _activePatientId;
    if (confirmedPatientId == null || !hasPendingM1Submission) {
      return null;
    }
    final PendingM1Submission pending = _pendingM1Submission!;
    final int capturedEpoch = _sessionEpoch;
    final String capturedPatientId = confirmedPatientId;

    final currentAnswers = buildAnamnesisAnswers();
    final String? currentAnswersHash = currentAnswers != null
        ? computeCanonicalM1AnswersHash(currentAnswers.toJson())
        : null;

    if (currentAnswersHash == null ||
        currentAnswersHash != pending.answersSnapshotHash) {
      final blocked = pending.copyWith(
        state: 'uncertain',
        lastBlockerCode: 'changed_answers_while_pending',
        lastBlockerMessage:
            'Anamnesis answers changed after the previous submission. Review and tap FINISH to submit a new version.',
        updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
      );
      _pendingM1Submission = blocked;
      _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
      _anamnesisSyncError = blocked.lastBlockerMessage;
      await _persistBestEffort();
      notifyListeners();
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.uncertain,
        blocked.lastBlockerMessage!,
        blockerCode: blocked.lastBlockerCode,
      );
    }

    try {
      final status = await apiClient.getCascadeStatus();
      if (_isFenceBroken(
          capturedEpoch, capturedPatientId, shouldContinuePolling)) {
        return AnamnesisSyncResult.failure(
          AnamnesisSyncStatus.idle,
          'Patient switched or screen closed during recovery status check.',
        );
      }

      final outcome = _evaluateServerStatusForPending(
        status,
        pending: pending,
        currentAnswersHash: currentAnswersHash,
        allowEditedSnapshotComparison: false,
      );

      if (outcome.kind == 'completed') {
        var finalResp = outcome.response!;
        if (performIdempotentReplay) {
          final replayed = await _performSafeIdempotentReplay(
            apiClient: apiClient,
            pending: pending,
            capturedEpoch: capturedEpoch,
            capturedPatientId: capturedPatientId,
          );
          if (_isFenceBroken(
              capturedEpoch, capturedPatientId, shouldContinuePolling)) {
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.idle,
              'Patient switched during safe replay.',
            );
          }
          if (replayed != null) {
            finalResp = replayed;
          }
        }
        return await _completeM1SyncSuccess(
          response: finalResp,
          capturedEpoch: capturedEpoch,
          capturedPatientId: capturedPatientId,
          finalDraftHash: computeCanonicalDraftHash(buildAnamnesisDraftPayload(), 16),
        );
      }

      if (outcome.kind == 'in_flight') {
        final updatedPending = pending.copyWith(
          inFlightCycleId: outcome.inFlightCycleId,
          serverPayloadHash: outcome.inFlightHash,
          expiresAtUtc: outcome.expiresAtUtc,
          state: 'in_flight',
          clearBlocker: true,
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
        );
        _pendingM1Submission = updatedPending;
        _anamnesisSyncStatus = AnamnesisSyncStatus.inFlight;
        _m1InFlightStatusMessage =
            'Server is finishing anamnesis analysis on cycle ${outcome.inFlightCycleId ?? "active"}...';
        await _persistBestEffort();
        notifyListeners();

        if (pollIfInFlight) {
          final pollResult = await _pollCascadeStatusDuringM1InFlight(
            apiClient: apiClient,
            pending: updatedPending,
            capturedEpoch: capturedEpoch,
            capturedPatientId: capturedPatientId,
            currentAnswersHash: currentAnswersHash,
            pollDelayOverride: pollDelayOverride,
            maxStatusPollsOverride: maxStatusPollsOverride,
            performIdempotentReplay: performIdempotentReplay,
            shouldContinuePolling: shouldContinuePolling,
          );
          if (pollResult.completedResponse != null) {
            return await _completeM1SyncSuccess(
              response: pollResult.completedResponse!,
              capturedEpoch: capturedEpoch,
              capturedPatientId: capturedPatientId,
              finalDraftHash:
                  computeCanonicalDraftHash(buildAnamnesisDraftPayload(), 16),
            );
          }
          return AnamnesisSyncResult.failure(
            pollResult.failureStatus ?? AnamnesisSyncStatus.inFlight,
            pollResult.failureMessage ??
                'Server is still analyzing your anamnesis.',
            blockerCode: pollResult.blockerCode,
          );
        }

        return AnamnesisSyncResult.failure(
          AnamnesisSyncStatus.inFlight,
          _m1InFlightStatusMessage!,
          blockerCode: 'm1_in_flight',
        );
      }

      if (outcome.kind == 'blocker') {
        final blocked = pending.copyWith(
          state: 'uncertain',
          lastBlockerCode: outcome.blockerCode,
          lastBlockerMessage: outcome.blockerMessage,
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
        );
        _pendingM1Submission = blocked;
        _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
        _anamnesisSyncError = blocked.lastBlockerMessage;
        await _persistBestEffort();
        notifyListeners();
        return AnamnesisSyncResult.failure(
          AnamnesisSyncStatus.uncertain,
          blocked.lastBlockerMessage!,
          blockerCode: blocked.lastBlockerCode,
        );
      }

      // not_started on server: preserve pending key/snapshot for manual tap, do NOT auto-POST.
      final readyForRetry = pending.copyWith(
        state: 'timed_out',
        clearBlocker: true,
        updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
      );
      _pendingM1Submission = readyForRetry;
      _anamnesisSyncStatus = AnamnesisSyncStatus.offline;
      _anamnesisSyncError =
          'Previous submission was not completed on server. Tap FINISH to retry safely.';
      await _persistBestEffort();
      notifyListeners();
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.offline,
        _anamnesisSyncError!,
        blockerCode: 'ready_for_manual_retry',
      );
    } on AegisCycleNotFoundException {
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.offline,
        'Server status endpoint unavailable. Tap FINISH to retry safely.',
        blockerCode: 'status_endpoint_not_found',
      );
    } on AegisApiException catch (e) {
      if (_isFenceBroken(
          capturedEpoch, capturedPatientId, shouldContinuePolling)) {
        return AnamnesisSyncResult.failure(
          AnamnesisSyncStatus.idle,
          'Patient switched during status recovery.',
        );
      }
      final uncertain = pending.copyWith(
        state: 'uncertain',
        lastBlockerCode: 'status_unavailable',
        lastBlockerMessage:
            'Could not verify server status (${e.message}). Pending operation saved safely.',
        updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
      );
      _pendingM1Submission = uncertain;
      _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
      _anamnesisSyncError = uncertain.lastBlockerMessage;
      await _persistBestEffort();
      notifyListeners();
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.uncertain,
        uncertain.lastBlockerMessage!,
        blockerCode: 'status_unavailable',
      );
    }
  }

  Future<AnamnesisSyncResult> _completeM1SyncSuccess({
    required AnamnesisIntakeClientResponse response,
    required int capturedEpoch,
    required String capturedPatientId,
    required String finalDraftHash,
  }) async {
    if (_isDisposed ||
        _sessionEpoch != capturedEpoch ||
        _activePatientId != capturedPatientId) {
      debugPrint(
          '[VaultService] Discarding anamnesis response: active patient or session epoch changed during request.');
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.idle,
        'Patient switched during network dispatch; response discarded.',
      );
    }

    _m1PendingRecoveryCheck = false;
    _m1PendingRecoveryPatientId = null;
    _m1PendingRecoveryDraftHash = null;
    _pendingM1Submission = null;
    _m1InFlightStatusMessage = null;
    _anamnesisCycleId = response.cycleId;
    _anamnesisIntakeVersion = response.intakeVersion;
    if (response.payloadHash != null && response.payloadHash!.isNotEmpty) {
      _anamnesisPayloadHash = response.payloadHash;
    }
    _anamnesisSyncedAt = DateTime.now().toUtc();
    _anamnesisSyncStatus = AnamnesisSyncStatus.synced;
    _anamnesisSyncError = null;
    _draftPendingHash = null;
    _draftHasConflict = false;
    _draftLastSyncedHash = finalDraftHash;

    _systemFolders['core_cascade']?['flash_general_shelf'] =
        'Anamnesis processed by server (Cycle ${response.cycleId}, v${response.intakeVersion})';

    // Persist confirmed sync state in patient secure vault and VERIFY PERSISTENCE
    // BEFORE guest draft deletion.
    try {
      await _persist();
      await flushPendingWrites(patientId: capturedPatientId);
    } catch (storageError) {
      debugPrint(
          '[VaultService] Secure storage failed to persist sync metadata: $storageError');
      _anamnesisSyncStatus = AnamnesisSyncStatus.error;
      _anamnesisSyncError =
          'Failed to securely persist sync confirmation: $storageError';
      notifyListeners();
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.error,
        'Failed to securely persist intake confirmation: $storageError',
      );
    }

    if (_isDisposed ||
        _sessionEpoch != capturedEpoch ||
        _activePatientId != capturedPatientId) {
      debugPrint(
          '[VaultService] Patient changed during persistence; aborting draft cleanup.');
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.idle,
        'Patient switched during storage write; cleanup aborted.',
      );
    }

    await clearGuestDraftAfterServerSync();

    if (_isDisposed ||
        _sessionEpoch != capturedEpoch ||
        _activePatientId != capturedPatientId) {
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.idle,
        'Patient switched after draft clear; response discarded.',
      );
    }

    notifyListeners();
    return AnamnesisSyncResult.success(response);
  }

  /// Synchronizes complete raw anamnesis questionnaire with Aegis Server M1.
  /// Follows strict C2-B.2 idempotency & recovery contract:
  /// 1. Concurrency guard prevents duplicate in-flight requests.
  /// 2. Persists opaque patient-bound `Idempotency-Key` & immutable answer snapshot in encrypted Vault.
  /// 3. Checks `GET /cascade/status` before any technical retry (`m1_in_flight`, completed M1, Initial vs Neo).
  /// 4. On HTTP 409 `m1_in_flight`, never immediately re-POSTs; runs bounded status polling with `Retry-After`.
  /// 5. On HTTP 409 `idempotency_key_payload_mismatch`, stops with blocker without retrying same key.
  /// 6. Verifies storage persistence BEFORE clearing guest draft on HTTP 200 / verified recovery.
  Future<AnamnesisSyncResult> syncAnamnesisToServer({
    required AegisApiClient apiClient,
    AuthSessionManager? authSessionManager,
    Duration? pollDelayOverride,
    int? maxStatusPollsOverride,
    bool performIdempotentReplayOnRecovery = false,
    bool Function()? shouldContinuePolling,
  }) async {
    // 1. Guard against parallel concurrent submissions
    if (_isAnamnesisSyncing) {
      debugPrint(
          '[VaultService] Anamnesis sync already in progress. Ignoring concurrent call.');
      return AnamnesisSyncResult.failure(
        _anamnesisSyncStatus,
        'Sync already in progress',
      );
    }

    // 2. Completeness validation: do not submit incomplete anamnesis
    final answers = buildAnamnesisAnswers();
    if (answers == null) {
      _anamnesisSyncStatus = AnamnesisSyncStatus.draftSaved;
      _anamnesisSyncError = 'Anamnesis questionnaire is incomplete.';
      notifyListeners();
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.draftSaved,
        'Cannot submit incomplete anamnesis: all 17 cards must be completed.',
      );
    }

    // 3. Authorization check
    final sessionManager = authSessionManager ?? _authSessionManager;
    final String? confirmedPatientId =
        sessionManager?.confirmedAttributionPatientId ?? _activePatientId;
    final bool isAuthenticated =
        (sessionManager?.isAuthenticated ?? false) && confirmedPatientId != null;

    if (!isAuthenticated) {
      _anamnesisSyncStatus = AnamnesisSyncStatus.unauthorized;
      _anamnesisSyncError =
          'Device pairing required to synchronize anamnesis with server.';
      notifyListeners();
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.unauthorized,
        'Device pairing required to synchronize anamnesis with Aegis server.',
      );
    }

    // 4. Capture session epoch and patient attribution
    final int capturedEpoch = _sessionEpoch;
    final String capturedPatientId = confirmedPatientId;

    _isAnamnesisSyncing = true;
    _anamnesisSyncStatus = AnamnesisSyncStatus.syncing;
    _anamnesisSyncError = null;
    _m1InFlightStatusMessage = null;
    notifyListeners();

    String? recoveryDraftHash;
    PendingM1Submission? activePending;
    try {
      // 5. Scope check & planned upgrade: cascade:intake required
      final session = sessionManager?.currentSession;
      if (session != null && !session.hasScope('cascade:intake')) {
        if (sessionManager != null) {
          final upgraded = await sessionManager.ensureRequiredScopes(
            requiredScopes: const [AegisScopes.cascadeIntake],
          );
          if (_isFenceBroken(
              capturedEpoch, capturedPatientId, shouldContinuePolling)) {
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.idle,
              'Patient switched during scope upgrade; aborting sync.',
            );
          }
          if (!upgraded ||
              sessionManager.currentSession == null ||
              !sessionManager.currentSession!.hasScope('cascade:intake')) {
            _anamnesisSyncStatus = AnamnesisSyncStatus.insufficientScopes;
            _anamnesisSyncError =
                'Access denied: session lacks required scope (cascade:intake).';
            notifyListeners();
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.insufficientScopes,
              'Access denied: session lacks required scope (cascade:intake).',
            );
          }
        } else {
          _anamnesisSyncStatus = AnamnesisSyncStatus.insufficientScopes;
          _anamnesisSyncError =
              'Access denied: session lacks required scope (cascade:intake).';
          notifyListeners();
          return AnamnesisSyncResult.failure(
            AnamnesisSyncStatus.insufficientScopes,
            'Access denied: session lacks required scope (cascade:intake).',
          );
        }
      }

      // 6. Ensure all pending local storage writes are committed before network call
      await flushPendingWrites(patientId: capturedPatientId);

      if (_isFenceBroken(
          capturedEpoch, capturedPatientId, shouldContinuePolling)) {
        return AnamnesisSyncResult.failure(
          AnamnesisSyncStatus.idle,
          'Patient switched during local write flush; aborting sync.',
        );
      }

      // 6b. Ensure any in-flight background draft sync settles BEFORE final M1 intake
      if (_activeDraftSyncFuture != null) {
        try {
          await _activeDraftSyncFuture;
        } catch (_) {}
        if (_isFenceBroken(
            capturedEpoch, capturedPatientId, shouldContinuePolling)) {
          return AnamnesisSyncResult.failure(
            AnamnesisSyncStatus.idle,
            'Patient switched during draft alignment; aborting sync.',
          );
        }
      }

      // 6c. Build canonical snapshot + resolve/preserve stable Idempotency-Key
      final finalDraftPayload = buildAnamnesisDraftPayload();
      final finalDraftHash = computeCanonicalDraftHash(finalDraftPayload, 16);
      recoveryDraftHash = finalDraftHash;

      final Map<String, dynamic> currentSnapshotJson =
          Map<String, dynamic>.from(
        json.decode(json.encode(answers.toJson())) as Map,
      );
      final String currentSnapshotHash =
          computeCanonicalM1AnswersHash(currentSnapshotJson);
      final String? expectedCycleId =
          (_isNeoReassessment ? _consiliumCycleId : activeOnboardingCycleId)
              ?.trim();
      final String nowIso = DateTime.now().toUtc().toIso8601String();

      AnamnesisIntakeClientResponse? response;
      final existingPending =
          (_pendingM1Submission != null &&
                  _pendingM1Submission!.patientId == capturedPatientId)
              ? _pendingM1Submission
              : null;

      if (existingPending != null &&
          existingPending.answersSnapshotHash != currentSnapshotHash) {
        // Answers were intentionally modified after an earlier pending/timed-out operation!
        // Never reuse the old Idempotency-Key for different answers; check cycle rules first.
        try {
          final status = await apiClient.getCascadeStatus();
          if (_isFenceBroken(
              capturedEpoch, capturedPatientId, shouldContinuePolling)) {
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.idle,
              'Patient switched during cycle validation for modified answers.',
            );
          }

          final bool isCycleLocked =
              status.isPrimaryConsiliumCompleted ||
              (status.isNeoReassessment &&
                  (status.reassessmentStatus == 'prepared' ||
                      status.reassessmentStatus == 'activated'));
          if (status.isM1InFlight) {
            final blocked = existingPending.copyWith(
              state: 'in_flight',
              inFlightCycleId: status.activeCycleId,
              serverPayloadHash: status.inFlightM1PayloadHash,
              expiresAtUtc: status.m1LeaseExpiresAtUtc,
              lastBlockerCode: 'previous_m1_still_in_flight',
              lastBlockerMessage:
                  'Your previous submission is still being processed on the server. Please wait before submitting edited answers.',
              updatedAtUtc: nowIso,
            );
            _pendingM1Submission = blocked;
            _anamnesisSyncStatus = AnamnesisSyncStatus.inFlight;
            _anamnesisSyncError = blocked.lastBlockerMessage;
            await _persistBestEffort();
            notifyListeners();
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.inFlight,
              blocked.lastBlockerMessage!,
              blockerCode: blocked.lastBlockerCode,
            );
          }
          if (isCycleLocked) {
            final blocked = existingPending.copyWith(
              state: 'conflict_blocked',
              lastBlockerCode: 'already_finalized',
              lastBlockerMessage:
                  'Baseline anamnesis cannot be modified because the medical consilium is already prepared/completed for this cycle.',
              updatedAtUtc: nowIso,
            );
            _pendingM1Submission = blocked;
            _anamnesisSyncStatus = AnamnesisSyncStatus.error;
            _anamnesisSyncError = blocked.lastBlockerMessage;
            await _persistBestEffort();
            notifyListeners();
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.error,
              blocked.lastBlockerMessage!,
              blockerCode: 'already_finalized',
            );
          }

          // Cycle allows submitting edited answers -> issue NEW Idempotency-Key!
          activePending = PendingM1Submission(
            idempotencyKey: generateM1IdempotencyKey(
              patientId: capturedPatientId,
              answersSnapshotHash: currentSnapshotHash,
              expectedCycleId: status.activeCycleId ?? expectedCycleId,
            ),
            patientId: capturedPatientId,
            expectedCycleId:
                status.activeCycleId?.trim().isNotEmpty == true
                    ? status.activeCycleId!.trim()
                    : (expectedCycleId?.isNotEmpty == true
                        ? expectedCycleId
                        : null),
            isNeoCycle: _isNeoReassessment,
            answersSnapshotJson: currentSnapshotJson,
            answersSnapshotHash: currentSnapshotHash,
            state: 'submitting',
            createdAtUtc: nowIso,
            updatedAtUtc: nowIso,
          );
        } on AegisCycleNotFoundException {
          activePending = PendingM1Submission(
            idempotencyKey: generateM1IdempotencyKey(
              patientId: capturedPatientId,
              answersSnapshotHash: currentSnapshotHash,
              expectedCycleId: expectedCycleId,
            ),
            patientId: capturedPatientId,
            expectedCycleId:
                (expectedCycleId != null && expectedCycleId.isNotEmpty)
                    ? expectedCycleId
                    : null,
            isNeoCycle: _isNeoReassessment,
            answersSnapshotJson: currentSnapshotJson,
            answersSnapshotHash: currentSnapshotHash,
            state: 'submitting',
            createdAtUtc: nowIso,
            updatedAtUtc: nowIso,
          );
        } on AegisApiException catch (e) {
          // Do not discard original pending snapshot or trigger blind POST if status is unreachable
          final uncertain = existingPending.copyWith(
            state: 'uncertain',
            lastBlockerCode: 'status_unavailable',
            lastBlockerMessage:
                'Cannot verify previous submission before sending updated answers (${e.message}).',
            updatedAtUtc: nowIso,
          );
          _pendingM1Submission = uncertain;
          _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
          _anamnesisSyncError = uncertain.lastBlockerMessage;
          await _persistBestEffort();
          notifyListeners();
          return AnamnesisSyncResult.failure(
            AnamnesisSyncStatus.uncertain,
            uncertain.lastBlockerMessage!,
            blockerCode: 'status_unavailable',
          );
        }
      } else if (existingPending != null) {
        if (existingPending.state == 'mismatch_blocked') {
          _anamnesisSyncStatus = AnamnesisSyncStatus.error;
          _anamnesisSyncError = existingPending.lastBlockerMessage ??
              'Idempotency key mismatch detected. Automatic retry with the rejected key is blocked.';
          notifyListeners();
          return AnamnesisSyncResult.failure(
            AnamnesisSyncStatus.error,
            _anamnesisSyncError!,
            blockerCode: existingPending.lastBlockerCode ??
                'idempotency_key_payload_mismatch',
          );
        }
        // Unchanged answers: strictly preserve original Idempotency-Key & immutable snapshot!
        activePending = existingPending.copyWith(
          state: existingPending.state,
          updatedAtUtc: nowIso,
        );
      } else {
        activePending = PendingM1Submission(
          idempotencyKey: generateM1IdempotencyKey(
            patientId: capturedPatientId,
            answersSnapshotHash: currentSnapshotHash,
            expectedCycleId: expectedCycleId,
          ),
          patientId: capturedPatientId,
          expectedCycleId:
              (expectedCycleId != null && expectedCycleId.isNotEmpty)
                  ? expectedCycleId
                  : null,
          isNeoCycle: _isNeoReassessment,
          answersSnapshotJson: currentSnapshotJson,
          answersSnapshotHash: currentSnapshotHash,
          state: 'submitting',
          createdAtUtc: nowIso,
          updatedAtUtc: nowIso,
        );
      }

      PendingM1Submission resolvedPending = activePending;
      _pendingM1Submission = resolvedPending;
      await _persistBestEffort();

      // 6d. Before any technical retry of the SAME unchanged M1 submission,
      // verify server state via GET /cascade/status first.
      // (If user intentionally submitted edited answers for v2, Step 6c already
      // checked cycle lock / in-flight status and generated a fresh key.)
      final bool isIntentionalEditSubmission =
          existingPending != null &&
          existingPending.answersSnapshotHash != currentSnapshotHash;
      final bool shouldCheckStatusBeforePost =
          !isIntentionalEditSubmission &&
          (existingPending != null ||
              (_m1PendingRecoveryCheck &&
                  _m1PendingRecoveryPatientId == capturedPatientId &&
                  _m1PendingRecoveryDraftHash == finalDraftHash));

      if (shouldCheckStatusBeforePost) {
        try {
          final status = await apiClient.getCascadeStatus();
          if (_isFenceBroken(
              capturedEpoch, capturedPatientId, shouldContinuePolling)) {
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.idle,
              'Patient switched during server M1 verification; response discarded.',
            );
          }
          final outcome = _evaluateServerStatusForPending(
            status,
            pending: resolvedPending,
            currentAnswersHash: currentSnapshotHash,
            allowEditedSnapshotComparison: false,
          );
          if (outcome.kind == 'completed') {
            response = outcome.response;
            if (performIdempotentReplayOnRecovery) {
              final replayed = await _performSafeIdempotentReplay(
                apiClient: apiClient,
                pending: resolvedPending,
                capturedEpoch: capturedEpoch,
                capturedPatientId: capturedPatientId,
              );
              if (_isFenceBroken(
                  capturedEpoch, capturedPatientId, shouldContinuePolling)) {
                return AnamnesisSyncResult.failure(
                  AnamnesisSyncStatus.idle,
                  'Patient switched during safe replay; response discarded.',
                );
              }
              if (replayed != null) {
                response = replayed;
              }
            }
          } else if (outcome.kind == 'in_flight') {
            resolvedPending = resolvedPending.copyWith(
              inFlightCycleId: outcome.inFlightCycleId,
              serverPayloadHash: outcome.inFlightHash,
              expiresAtUtc: outcome.expiresAtUtc,
              state: 'in_flight',
              clearBlocker: true,
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            );
            activePending = resolvedPending;
            _pendingM1Submission = resolvedPending;
            await _persistBestEffort();

            final pollRes = await _pollCascadeStatusDuringM1InFlight(
              apiClient: apiClient,
              pending: resolvedPending,
              capturedEpoch: capturedEpoch,
              capturedPatientId: capturedPatientId,
              currentAnswersHash: currentSnapshotHash,
              pollDelayOverride: pollDelayOverride,
              maxStatusPollsOverride: maxStatusPollsOverride,
              performIdempotentReplay: performIdempotentReplayOnRecovery,
              shouldContinuePolling: shouldContinuePolling,
            );
            if (pollRes.completedResponse != null) {
              response = pollRes.completedResponse;
            } else {
              _anamnesisSyncStatus =
                  pollRes.failureStatus ?? AnamnesisSyncStatus.inFlight;
              _anamnesisSyncError = pollRes.failureMessage;
              notifyListeners();
              return AnamnesisSyncResult.failure(
                _anamnesisSyncStatus,
                pollRes.failureMessage ??
                    'Server is continuing M1 processing.',
                blockerCode: pollRes.blockerCode,
              );
            }
          } else if (outcome.kind == 'blocker') {
            final blocked = resolvedPending.copyWith(
              state: 'uncertain',
              lastBlockerCode: outcome.blockerCode,
              lastBlockerMessage: outcome.blockerMessage,
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            );
            _pendingM1Submission = blocked;
            _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
            _anamnesisSyncError = blocked.lastBlockerMessage;
            await _persistBestEffort();
            notifyListeners();
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.uncertain,
              blocked.lastBlockerMessage!,
              blockerCode: blocked.lastBlockerCode,
            );
          }
          // outcome.kind == 'not_started': safe to proceed with preserved resolvedPending.idempotencyKey!
        } on AegisCycleNotFoundException {
          // Legacy mock without /cascade/status: allow controlled POST with same key
        } on AegisAuthException {
          rethrow;
        } on AegisForbiddenException {
          rethrow;
        } on AegisApiException catch (e) {
          // GET /status temporarily unavailable during recovery check -> DO NOT fire blind POST!
          final uncertain = resolvedPending.copyWith(
            state: 'uncertain',
            lastBlockerCode: 'status_unavailable',
            lastBlockerMessage:
                'Could not verify server M1 status (${e.message}). Pending operation and key preserved safely.',
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          );
          _pendingM1Submission = uncertain;
          _anamnesisSyncStatus = AnamnesisSyncStatus.uncertain;
          _anamnesisSyncError = uncertain.lastBlockerMessage;
          await _persistBestEffort();
          notifyListeners();
          return AnamnesisSyncResult.failure(
            AnamnesisSyncStatus.uncertain,
            uncertain.lastBlockerMessage!,
            blockerCode: 'status_unavailable',
          );
        }
      }

      if (response == null &&
          finalDraftHash != _draftLastSyncedHash &&
          !_draftHasConflict) {
        try {
          _draftClientSequence += 1;
          _draftConfirmedCard = 16;
          final draftResp = await apiClient.saveAnamnesisDraft(
            AnamnesisDraftPutRequest(
              answers: finalDraftPayload,
              lastCompletedCard: 16,
              clientSequence: _draftClientSequence,
              payloadHash: finalDraftHash,
              expectedVersion: _draftServerVersion,
            ),
          );
          if (_isFenceBroken(
              capturedEpoch, capturedPatientId, shouldContinuePolling)) {
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.idle,
              'Patient switched during final draft alignment; response discarded.',
            );
          }
          if (draftResp.applied) {
            _draftServerVersion = draftResp.draftVersion;
            _draftLastSyncedHash = finalDraftHash;
            _draftPendingHash = null;
          }
        } on AnamnesisDraftConflictException catch (e) {
          if (e.isFinalized) {
            response = await _tryRecoverCompletedM1FromServer(
              apiClient: apiClient,
              capturedPatientId: capturedPatientId,
              capturedEpoch: capturedEpoch,
              pending: resolvedPending,
              currentAnswersHash: currentSnapshotHash,
            );
            if (_isFenceBroken(
                capturedEpoch, capturedPatientId, shouldContinuePolling)) {
              return AnamnesisSyncResult.failure(
                AnamnesisSyncStatus.idle,
                'Patient switched during finalized draft recovery; response discarded.',
              );
            }
          }
        } on AegisNetworkException {
          rethrow;
        } on AegisTimeoutException {
          rethrow;
        } catch (_) {
          // Mock/legacy endpoints returning 404 on /draft must not block M1 intake
        }
      }

      // 7. Dispatch immutable snapshot with stable Idempotency-Key if not already completed
      if (response == null) {
        final frozenAnswers = AnamnesisQuestionnaireAnswers.fromMap(
          resolvedPending.answersSnapshotJson,
        );
        final request = AnamnesisIntakeRequest(answers: frozenAnswers);
        try {
          response = await apiClient.submitAnamnesisIntake(
            request,
            idempotencyKey: resolvedPending.idempotencyKey,
          );
        } on AegisConflictException catch (conflict) {
          if (_isFenceBroken(
              capturedEpoch, capturedPatientId, shouldContinuePolling)) {
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.idle,
              'Patient switched during conflict handling; response discarded.',
            );
          }

          if (conflict.isM1InFlight) {
            resolvedPending = resolvedPending.copyWith(
              inFlightCycleId:
                  conflict.cycleId ?? resolvedPending.inFlightCycleId,
              serverPayloadHash: conflict.samePayload == false
                  ? resolvedPending.serverPayloadHash
                  : (conflict.inFlightPayloadHash ??
                      resolvedPending.serverPayloadHash),
              expiresAtUtc: conflict.expiresAtUtc,
              state: 'in_flight',
              clearBlocker: true,
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            );
            activePending = resolvedPending;
            _pendingM1Submission = resolvedPending;
            await _persistBestEffort();

            final pollRes = await _pollCascadeStatusDuringM1InFlight(
              apiClient: apiClient,
              pending: resolvedPending,
              capturedEpoch: capturedEpoch,
              capturedPatientId: capturedPatientId,
              currentAnswersHash: currentSnapshotHash,
              initialRetryAfter: conflict.retryAfter,
              pollDelayOverride: pollDelayOverride,
              maxStatusPollsOverride: maxStatusPollsOverride,
              performIdempotentReplay: performIdempotentReplayOnRecovery,
              shouldContinuePolling: shouldContinuePolling,
            );
            if (pollRes.completedResponse != null) {
              response = pollRes.completedResponse;
            } else {
              _anamnesisSyncStatus =
                  pollRes.failureStatus ?? AnamnesisSyncStatus.inFlight;
              _anamnesisSyncError = pollRes.failureMessage;
              notifyListeners();
              return AnamnesisSyncResult.failure(
                _anamnesisSyncStatus,
                pollRes.failureMessage ??
                    'Server is continuing M1 processing.',
                blockerCode: pollRes.blockerCode,
              );
            }
          } else if (conflict.isIdempotencyKeyPayloadMismatch) {
            final blocked = resolvedPending.copyWith(
              state: 'mismatch_blocked',
              lastBlockerCode:
                  conflict.errorCode ?? 'idempotency_key_payload_mismatch',
              lastBlockerMessage: conflict.message,
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            );
            _pendingM1Submission = blocked;
            _anamnesisSyncStatus = AnamnesisSyncStatus.error;
            _anamnesisSyncError = blocked.lastBlockerMessage;
            await _persistBestEffort();
            notifyListeners();
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.error,
              blocked.lastBlockerMessage!,
              blockerCode: blocked.lastBlockerCode,
            );
          } else {
            final code = conflict.errorCode ?? 'conflict';
            final blocked = resolvedPending.copyWith(
              state: 'conflict_blocked',
              lastBlockerCode: code,
              lastBlockerMessage: conflict.message,
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            );
            _pendingM1Submission = blocked;
            _anamnesisSyncStatus = AnamnesisSyncStatus.error;
            _anamnesisSyncError = conflict.message;
            await _persistBestEffort();
            notifyListeners();
            return AnamnesisSyncResult.failure(
              AnamnesisSyncStatus.error,
              conflict.message,
              blockerCode: code,
            );
          }
        }
      }

      // 8. Complete confirmed / recovered M1
      return await _completeM1SyncSuccess(
        response: response!,
        capturedEpoch: capturedEpoch,
        capturedPatientId: capturedPatientId,
        finalDraftHash: finalDraftHash,
      );
    } on AegisForbiddenException catch (e) {
      if (_sessionEpoch == capturedEpoch) {
        if (_pendingM1Submission?.state == 'submitting') {
          _pendingM1Submission = null;
        }
        _anamnesisSyncStatus = AnamnesisSyncStatus.insufficientScopes;
        _anamnesisSyncError = 'Access denied: ${e.message}';
        _m1InFlightStatusMessage = null;
        notifyListeners();
      }
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.insufficientScopes,
        'Forbidden: missing cascade:intake scope.',
      );
    } on AegisAuthException catch (e) {
      if (_sessionEpoch == capturedEpoch) {
        if (_pendingM1Submission?.state == 'submitting') {
          _pendingM1Submission = null;
        }
        _anamnesisSyncStatus = AnamnesisSyncStatus.unauthorized;
        _anamnesisSyncError = 'Session expired: ${e.message}';
        _m1InFlightStatusMessage = null;
        notifyListeners();
      }
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.unauthorized,
        'Unauthorized: session expired or token invalid.',
      );
    } on AegisTimeoutException catch (e) {
      if (_sessionEpoch == capturedEpoch &&
          _activePatientId == capturedPatientId) {
        _m1PendingRecoveryCheck = true;
        _m1PendingRecoveryPatientId = capturedPatientId;
        _m1PendingRecoveryDraftHash = recoveryDraftHash;
        if (activePending != null) {
          _pendingM1Submission = activePending.copyWith(
            state: 'timed_out',
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          );
          await _persistBestEffort();
        }
        _anamnesisSyncStatus = AnamnesisSyncStatus.offline;
        _m1InFlightStatusMessage = null;
        _anamnesisSyncError =
            'Connection timed out. Draft and submission key saved securely. Tap FINISH to check status and recover.';
        notifyListeners();
      }
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.offline,
        'Timeout during intake submission: ${e.message}',
      );
    } on AegisNetworkException catch (e) {
      if (_sessionEpoch == capturedEpoch &&
          _activePatientId == capturedPatientId) {
        _m1PendingRecoveryCheck = true;
        _m1PendingRecoveryPatientId = capturedPatientId;
        _m1PendingRecoveryDraftHash = recoveryDraftHash;
        if (activePending != null) {
          _pendingM1Submission = activePending.copyWith(
            state: 'timed_out',
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          );
          await _persistBestEffort();
        }
        _anamnesisSyncStatus = AnamnesisSyncStatus.offline;
        _m1InFlightStatusMessage = null;
        _anamnesisSyncError =
            'Network connection failed. Draft saved securely. Tap FINISH to retry.';
        notifyListeners();
      }
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.offline,
        'Network error: ${e.message}',
      );
    } catch (e) {
      if (_sessionEpoch == capturedEpoch) {
        if (_pendingM1Submission?.state == 'submitting') {
          _pendingM1Submission = null;
          await _persistBestEffort();
        }
        _anamnesisSyncStatus = AnamnesisSyncStatus.error;
        _anamnesisSyncError = 'Sync failed: $e';
        _m1InFlightStatusMessage = null;
        notifyListeners();
      }
      return AnamnesisSyncResult.failure(
        AnamnesisSyncStatus.error,
        'Intake submission failed: $e',
      );
    } finally {
      _isAnamnesisSyncing = false;
    }
  }

  /// Clears the guest anamnesis draft ONLY after confirmed server persistence.
  /// Enqueued through the write queue so any in-flight write finishes before clearing.
  Future<void> clearGuestDraftAfterServerSync() async {
    final clearSeq = ++_writeSequence;
    await _enqueueWrite(
      storageKey: VaultStorageService.guestDraftStorageKey,
      writeSeq: clearSeq,
      patientId: null,
      epoch: _sessionEpoch,
      writeAction: () => _storage.clearGuestDraft(),
      errorContext: 'clear guest draft',
    );
  }

  /// Clears persisted vault data for [patientId] (or active patient).
  /// Serialized through write queue: awaits pending writes before clearing,
  /// and prevents subsequent writes from bypassing the clear operation.
  Future<void> clearPatientVault([String? patientId]) async {
    final targetId = patientId ?? _activePatientId;
    final String storageKey = targetId != null
        ? VaultStorageService.derivePatientStorageKey(targetId)
        : VaultStorageService.unauthenticatedStorageKey;

    final clearSeq = ++_writeSequence;
    await _enqueueWrite(
      storageKey: storageKey,
      writeSeq: clearSeq,
      patientId: targetId,
      epoch: _sessionEpoch,
      writeAction: () async {
        if (targetId != null) {
          await _storage.clearPatientVault(storageKey);
        } else {
          await _storage.clearUnauthenticatedVault();
        }
      },
      errorContext: 'clear patient vault ($storageKey)',
    );

    if (targetId == _activePatientId) {
      _clearSensitiveMemoryData();
      notifyListeners();
    }
  }

  /// Inspects quarantined legacy vault data without attributing it to any patient.
  Future<Map<String, dynamic>?> inspectQuarantinedLegacyData() async {
    return await _storage.loadLegacyVault();
  }

  @override
  void dispose() {
    _isDisposed = true;
    _isAnamnesisSyncing = false;
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    super.dispose();
  }

  String? get selectedSystem => _selectedSystem;
  Map<String, dynamic> get vaultData => _data;

  // Internal helper for automatic mirroring to the notes folder
  void _mirrorToNotesExport(String key, dynamic value) {
    _systemFolders['notes_export']?[key] = {
      'value': value,
      'timestamp': DateTime.now().toIso8601String(),
    };
  }

  // Getter for retrieving context
  Map<String, dynamic> getSystemContext(String systemKey) {
    return _systemFolders[systemKey] ?? {};
  }

  void selectSystem(String? key) {
    _selectedSystem = key;
    notifyListeners();
  }

  // Getters for quick reading of vital markers from smart watch / Atlas
  Map<String, dynamic> get _smartWatchData {
    try {
      final cvs = _data['health_systems']?['cvs'] as Map<String, dynamic>?;
      final markers = cvs?['markers'] as Map<String, dynamic>?;
      return markers?['smart_watch'] as Map<String, dynamic>? ?? {};
    } catch (_) {
      return {};
    }
  }

  int? get systolic => _smartWatchData['pressure']?['systolic'] as int?;
  int? get diastolic => _smartWatchData['pressure']?['diastolic'] as int?;
  int? get pulse => _smartWatchData['pulse']?['value'] as int?;
  int? get spo2 => _smartWatchData['spo2']?['value'] as int?;
  String? get ecgSummary => _smartWatchData['ecg_status']?['value'] as String?;

  // METHOD FOR SAVING ANAMNESIS
  void saveAnamnesis(String cardId, dynamic value, {String userText = ""}) {
    if (_systemFolders['global'] == null) {
      _systemFolders['global'] = {};
    }
    _systemFolders['global']![cardId] = value;
    if (userText.isNotEmpty) {
      _systemFolders['global']!['text_$cardId'] = userText;
    } else {
      _systemFolders['global']!.remove('text_$cardId');
    }

    _mirrorToNotesExport('anamnesis_$cardId', value);
    if (userText.isNotEmpty) {
      _mirrorToNotesExport('anamnesis_text_$cardId', userText);
    } else if (_systemFolders['notes_export'] != null) {
      _systemFolders['notes_export']!.remove('anamnesis_text_$cardId');
    }

    _rebuildAnamnesisDerivations();

    _persist();
    notifyListeners();
  }

  /// Removes specific anamnesis keys and their text companions from global and notes_export.
  void removeAnamnesisKeys(List<String> keys) {
    if (_systemFolders['global'] != null) {
      for (final k in keys) {
        _systemFolders['global']!.remove(k);
        _systemFolders['global']!.remove('text_$k');
      }
    }
    if (_systemFolders['notes_export'] != null) {
      for (final k in keys) {
        _systemFolders['notes_export']!.remove('anamnesis_$k');
        _systemFolders['notes_export']!.remove('anamnesis_text_$k');
      }
    }
    _rebuildAnamnesisDerivations();
    _persist();
    notifyListeners();
  }

  static const Map<String, Set<String>> _derivedAnamnesisKeysByFolder = {
    'respiratory': {
      'alveolar_stress',
      'hypoventilation_risk',
      'sleep_apnea_risk',
      'bronchial_hyperreactivity',
      'residual_lung_markers',
      'tbc_lung_lesions',
    },
    'cvs': {
      'user_gender',
      'pregnancy_status',
      'weight_dynamics',
      'cardiomyopathy_risk',
      'arrhythmia_risk',
      'vasoconstriction_tachy_response',
      'nocturnal_hypoxemia_risk',
      'endothelial_lipid_damage',
      'omega3_cardioprotection',
      'hyperhomocysteinemia_endothelial_destruction',
      'volemic_hypertension_load',
      'arrhythmogenic_potential_bp_fluctuation',
      'hemoconcentration_viscosity_load',
      'cardio_adaptation_index',
      'macroangiopathy_accelerated_atherosclerosis',
      'chronic_cvs_pathology',
      'mesoaortitis_vascular_risk',
      'genetic_dyslipidemia_atherosclerosis',
      'estrogen_hypercoagulation_thrombosis_risk',
      'lipid_management_pharmacology',
      'nsaid_hypertension_thrombotic_shift',
    },
    'immune': {
      'broncho_local_imm_disruption',
      'leukopoiesis_deficiency_risk',
      'th2_atopic_shif_ige',
      'antitumor_surveillance_deficit',
      'postviral_exhaustion_formula_shift',
      'chronic_viral_persistence_hep',
      'cd4_destruction_immunodeficiency',
      'specific_cellular_response',
      'specific_treponema_antibodies',
      'genetic_tumor_surveillance_weakness',
    },
    'gi_tract': {
      'liver_tox_load',
      'mucosal_ischemia_hyperacidity',
      'protease_load',
      'microbiome_substrate',
      'lactase_check',
      'gastric_acid_stimulation',
      'nocturnal_reflux_risk',
      'symptoms_motility_sibr',
      'mucosal_barrier_destruction_malabsorption',
      'hepatocyte_cytolysis_fibrosis',
      'statin_liver_transaminase_control',
      'cox1_inhibition_gastropathy_erosion',
    },
    'kidneys': {
      'user_gender',
      'pregnancy_status',
      'uric_acid_risk',
      'nitrogen_waste_load',
      'tubular_osmotic_load',
      'hypersthenuria_urolithiasis_risk',
      'diabetic_nephropathy_hyperfiltration',
      'prerenal_dehydration_risk',
      'membranous_nephropathy_immune_complex',
      'prostaglandin_block_afferent_arteriole_spasm',
    },
    'endocrine': {
      'user_gender',
      'pregnancy_status',
      'breastfeeding_status',
      'weight_dynamics',
      'visceral_adipose_trigger',
      'circadian_desynchronosis',
      'insulin_spike_risk',
      'carb_metabolism_glycation',
      'nocturnal_sth_blockade',
      'adrenal_distress_cortisol',
      'primary_defect_db',
      'polygenic_diabetes_predisposition',
      'exogenous_hormonal_background',
    },
    'nervous': {
      'gaba_neuro_load',
      'synaptic_overdrive',
      'cns_stabilization_mod',
      'heb_psych_effect',
      'opioid_receptor_modulation',
      'receptor_downregulation_history',
      'glymphatic_clearance_disruption',
      'adenosine_receptor_blockade',
      'sympathicotonia_stress',
      'chronic_cns_pns_pathology',
      'neurosyphilis_organic_risk',
      'tau_amyloidosis_genetic_risk',
    },
    'musculoskeletal': {
      'minor_calcium_source',
      'chronic_degradation_inflammation',
    },
  };

  static const Map<String, List<String>> _derivedAnamnesisPrefixesByFolder = {
    'respiratory': ['smoking_'],
    'cvs': ['load_', 'vessel_'],
    'endocrine': ['physical_'],
    'musculoskeletal': ['axial_load_', 'biomechanics_'],
  };

  void _clearAnamnesisDerivations() {
    _derivedAnamnesisKeysByFolder.forEach((folderName, exactKeys) {
      final folder = _systemFolders[folderName];
      if (folder == null) return;
      final prefixes = _derivedAnamnesisPrefixesByFolder[folderName] ?? const <String>[];
      final toRemove = folder.keys.where((k) {
        if (exactKeys.contains(k)) return true;
        for (final p in prefixes) {
          if (k.startsWith(p)) return true;
        }
        return false;
      }).toList();
      for (final k in toRemove) {
        folder.remove(k);
      }
    });
  }

  void _rebuildAnamnesisDerivations() {
    _clearAnamnesisDerivations();
    final global = _systemFolders['global'];
    if (global == null) return;
    global.forEach((key, value) {
      if (value == null || key.startsWith('text_') || key.startsWith('user_text_')) {
        return;
      }
      _applySingleAnamnesisDerivation(key, value);
    });
  }

  bool _isNegativeOrEmptyAnamnesisValue(String valueLower) {
    final trimmed = valueLower.trim();
    return trimmed.isEmpty ||
        trimmed == '[]' ||
        trimmed == '{}' ||
        trimmed == 'none' ||
        trimmed == 'no' ||
        trimmed == 'нет' ||
        trimmed == 'non-user' ||
        trimmed == 'never' ||
        trimmed == 'non-drinker' ||
        trimmed == 'no symptoms' ||
        trimmed == 'нет симптомов' ||
        trimmed == 'prefer not to say' ||
        trimmed == 'prefer not to answer' ||
        trimmed == 'prefer_not_to_say' ||
        trimmed == 'предпочитаю не отвечать' ||
        trimmed == 'не употребляю' ||
        trimmed.startsWith('no diagnosed') ||
        trimmed.startsWith('no recent') ||
        trimmed.startsWith('ничего из перечисленного');
  }

  void _applySingleAnamnesisDerivation(String cardId, dynamic value) {
    if (value == null) return;
    final String valueString = value.toString().toLowerCase();

    switch (cardId) {
      case 'gender':
        _systemFolders['endocrine']?['user_gender'] = value;
        _systemFolders['kidneys']?['user_gender'] = value;
        _systemFolders['cvs']?['user_gender'] = value;
        break;

      case 'age':
        break;

      case 'pregnancy_status':
        _systemFolders['endocrine']?['pregnancy_status'] = value;
        _systemFolders['cvs']?['pregnancy_status'] = value;
        _systemFolders['kidneys']?['pregnancy_status'] = value;
        break;

      case 'breastfeeding_status':
        _systemFolders['endocrine']?['breastfeeding_status'] = value;
        break;

      case 'height':
      case 'weight':
        _systemFolders['endocrine']?['physical_$cardId'] = value;
        _systemFolders['cvs']?['load_$cardId'] = value;
        _systemFolders['musculoskeletal']?['axial_load_$cardId'] = value;
        break;

      case 'weight_change_status':
        _systemFolders['endocrine']?['weight_dynamics'] = value;
        _systemFolders['cvs']?['weight_dynamics'] = value;
        break;

      case 'nicotine_status':
      case 'nicotine_years':
      case 'nicotine_freq':
      case 'nicotine_products':
      case 'nicotine_product_tenure':
      case 'nicotine_current_frequency':
      case 'nicotine_quantities':
        _systemFolders['respiratory']?['smoking_$cardId'] = value;
        _systemFolders['cvs']?['vessel_$cardId'] = value;
        if (!_isNegativeOrEmptyAnamnesisValue(valueString)) {
          _systemFolders['immune']?['broncho_local_imm_disruption'] = true;
        }
        break;

      case 'alcohol_status':
      case 'alcohol_type':
      case 'alcohol_types':
      case 'alcohol_volumes':
        if (_isNegativeOrEmptyAnamnesisValue(valueString)) break;
        _systemFolders['gi_tract']?['liver_tox_load'] = "Alcohol consumption recorded";
        _systemFolders['nervous']?['gaba_neuro_load'] = "Ethanol-induced GABA modulation";

        if (valueString.contains('пиво') || valueString.contains('beer')) {
          _systemFolders['kidneys']?['uric_acid_risk'] = true;
          _systemFolders['endocrine']?['visceral_adipose_trigger'] = true;
        }
        if (valueString.contains('крепкое') || valueString.contains('вино') || valueString.contains('vodka') || valueString.contains('spirits')) {
          _systemFolders['cvs']?['cardiomyopathy_risk'] = true;
        }
        if (valueString.contains('энергетик') || valueString.contains('energy')) {
          _systemFolders['cvs']?['arrhythmia_risk'] = true;
        }
        break;

      case 'substance_types':
      case 'substance_last_use':
      case 'spec_factors':
        if (valueString.contains('стимуля') || valueString.contains('кофеин') || valueString.contains('предтреник')) {
          _systemFolders['nervous']?['synaptic_overdrive'] = "Stimulation";
          _systemFolders['cvs']?['vasoconstriction_tachy_response'] = "Vasoconstrictor potential";
          _systemFolders['gi_tract']?['mucosal_ischemia_hyperacidity'] = "Risk of hyperacidity / mucosal ischemia";
        }
        if (valueString.contains('седатив') || valueString.contains('антидепрессант')) {
          _systemFolders['nervous']?['cns_stabilization_mod'] = "Pharmacological sedation";
        }
        if (valueString.contains('ингаляц') || valueString.contains('вейп') || valueString.contains('каннабис') || valueString.contains('cannabis')) {
          _systemFolders['respiratory']?['alveolar_stress'] = "Aerosol / respiratory alveolar stress";
          _systemFolders['nervous']?['heb_psych_effect'] = "Active psychoactive components";
        }
        if (valueString.contains('опиоид') || valueString.contains('opioid')) {
          _systemFolders['respiratory']?['hypoventilation_risk'] = true;
          _systemFolders['nervous']?['opioid_receptor_modulation'] = true;
        }
        if (valueString.contains('раньше') || valueString.contains('former') || valueString.contains('восстановление')) {
          _systemFolders['nervous']?['receptor_downregulation_history'] = "Receptor apparatus recovery period";
        }
        break;

      case 'sleep_quality':
      case 'sleep_duration':
      case 'sleep_symptoms':
        _systemFolders['endocrine']?['circadian_desynchronosis'] = "Circadian desynchronosis ($value)";
        if (valueString.contains('бессонница') || valueString.contains('insomnia') || valueString.contains('сбит режим') || valueString.contains('awakenings') || valueString.contains('fragmented')) {
          _systemFolders['nervous']?['glymphatic_clearance_disruption'] = true;
        }
        if (valueString.contains('apnea') || valueString.contains('snoring') || valueString.contains('храп') || valueString.contains('апноэ')) {
          _systemFolders['respiratory']?['sleep_apnea_risk'] = true;
          _systemFolders['cvs']?['nocturnal_hypoxemia_risk'] = true;
        }
        break;

      case 'diet_staples':
      case 'diet_types':
        if (valueString.contains('мясо') || valueString.contains('meat') || valueString.contains('poultry') || valueString.contains('птиц')) {
          _systemFolders['gi_tract']?['protease_load'] = "High protease demand (meat diet)";
          _systemFolders['kidneys']?['nitrogen_waste_load'] = "Increased nitrogen waste load";
        }
        if (valueString.contains('овощи') || valueString.contains('vegetables') || valueString.contains('greens')) {
          _systemFolders['gi_tract']?['microbiome_substrate'] = "Sufficient dietary fiber";
        }
        if (valueString.contains('фастфуд') || valueString.contains('fastfood') || valueString.contains('fast food')) {
          _systemFolders['endocrine']?['insulin_spike_risk'] = "High glycemic load index (fast food)";
          _systemFolders['cvs']?['endothelial_lipid_damage'] = "Atherogenic dietary profile (trans fats)";
        }
        if (valueString.contains('рыба') || valueString.contains('fish') || valueString.contains('seafood')) {
          _systemFolders['cvs']?['omega3_cardioprotection'] = "Omega-3 protection active";
        }
        if (valueString.contains('молочн') || valueString.contains('milk') || valueString.contains('dairy')) {
          _systemFolders['gi_tract']?['lactase_check'] = "Consumption of lactose-containing products";
          _systemFolders['musculoskeletal']?['minor_calcium_source'] = "Dietary calcium source in the diet";
        }
        if (valueString.contains('vegan') || valueString.contains('веган')) {
          _systemFolders['immune']?['leukopoiesis_deficiency_risk'] = true;
          _systemFolders['cvs']?['hyperhomocysteinemia_endothelial_destruction'] = true;
        }
        break;

      case 'diet_occasional_foods':
      case 'diet_habits':
        if (valueString.contains('сладкое') || valueString.contains('sugar') || valueString.contains('dessert') || valueString.contains('sweet')) {
          _systemFolders['endocrine']?['carb_metabolism_glycation'] = "Excess simple carbohydrates (glycation risk)";
        }
        if (valueString.contains('солен') || valueString.contains('salt') || valueString.contains('chips') || valueString.contains('snacks')) {
          _systemFolders['cvs']?['volemic_hypertension_load'] = "Sodium-dependent volemic load";
          _systemFolders['kidneys']?['tubular_osmotic_load'] = "Increased tubular osmotic load";
        }
        if (valueString.contains('кофе') || valueString.contains('coffee')) {
          _systemFolders['nervous']?['adenosine_receptor_blockade'] = "Chronic adenosine receptor blockade";
          _systemFolders['cvs']?['arrhythmogenic_potential_bp_fluctuation'] = "Catecholamine blood pressure shift (caffeine)";
          _systemFolders['gi_tract']?['gastric_acid_stimulation'] = "Stimulation of HCl secretion by parietal cells";
        }
        if (valueString.contains('дожор') || valueString.contains('night')) {
          _systemFolders['gi_tract']?['nocturnal_reflux_risk'] = "Risk of nocturnal reflux";
          _systemFolders['endocrine']?['nocturnal_sth_blockade'] = "Risk of suppressing nocturnal GH (STH) secretion";
        }
        if (valueString.contains('мало воды') || valueString.contains('water') || valueString.contains('< 1')) {
          _systemFolders['kidneys']?['hypersthenuria_urolithiasis_risk'] = "Risk of hypersthenuria and urolithiasis";
          _systemFolders['cvs']?['hemoconcentration_viscosity_load'] = "Hemoconcentration syndrome (circulating blood volume deficit)";
        }
        break;

      case 'drinks_total_volume':
      case 'drinks_types':
      case 'drinks_coffee_types':
        if (valueString.contains('< 1') || valueString.contains('low water')) {
          _systemFolders['kidneys']?['hypersthenuria_urolithiasis_risk'] = "Risk of hypersthenuria and urolithiasis";
          _systemFolders['cvs']?['hemoconcentration_viscosity_load'] = "Hemoconcentration syndrome (circulating blood volume deficit)";
        }
        if (valueString.contains('coffee') || valueString.contains('кофе') || valueString.contains('energy') || valueString.contains('энергетик')) {
          _systemFolders['nervous']?['adenosine_receptor_blockade'] = "Chronic adenosine receptor blockade";
          _systemFolders['cvs']?['arrhythmogenic_potential_bp_fluctuation'] = "Catecholamine blood pressure shift (caffeine)";
          _systemFolders['gi_tract']?['gastric_acid_stimulation'] = "Stimulation of HCl secretion by parietal cells";
        }
        if (valueString.contains('soda') || valueString.contains('sugary') || valueString.contains('сладк')) {
          _systemFolders['endocrine']?['carb_metabolism_glycation'] = "Excess simple carbohydrates (glycation risk)";
        }
        break;

      case 'gi_signals':
        if (_isNegativeOrEmptyAnamnesisValue(valueString)) break;
        _systemFolders['gi_tract']?['symptoms_motility_sibr'] = "Dyspepsia symptoms / GI motility disorders recorded";
        break;

      case 'work_type':
      case 'work_schedule':
      case 'sport_level':
        _systemFolders['musculoskeletal']?['biomechanics_$cardId'] = "Biomechanics specificity: $value";
        _systemFolders['cvs']?['cardio_adaptation_index'] = "Physiological adaptation level: $value";
        if (valueString.contains('смен') || valueString.contains('ноч') || valueString.contains('без выходных')) {
          _systemFolders['nervous']?['sympathicotonia_stress'] = "Chronic sympathicotonia (stress-induced)";
          _systemFolders['endocrine']?['adrenal_distress_cortisol'] = "Signs of adrenal distress (cortisol shift)";
        }
        break;

      case 'chronic_diseases':
        if (valueString.contains('диабет') || valueString.contains('diabetes')) {
          _systemFolders['endocrine']?['primary_defect_db'] = "History of diabetes mellitus";
          _systemFolders['cvs']?['macroangiopathy_accelerated_atherosclerosis'] = "Accelerated atherosclerosis (diabetic macroangiopathy)";
          _systemFolders['kidneys']?['diabetic_nephropathy_hyperfiltration'] = "Risk of diabetic nephropathy / hyperfiltration";
        }
        if (valueString.contains('давлен') || valueString.contains('гипертенз') || valueString.contains('сердце')) {
          _systemFolders['cvs']?['chronic_cvs_pathology'] = "Arterial hypertension / Chronic cardiovascular pathology";
        }
        if (valueString.contains('астма') || valueString.contains('аллерг')) {
          _systemFolders['respiratory']?['bronchial_hyperreactivity'] = "Bronchial hyperreactivity";
          _systemFolders['immune']?['th2_atopic_shif_ige'] = "Atopic immune formula shift (Th2-profile)";
        }
        if (valueString.contains('сустав') || valueString.contains('спина') || valueString.contains('позвоночник')) {
          _systemFolders['musculoskeletal']?['chronic_degradation_inflammation'] = "Chronic degenerative-inflammatory musculoskeletal lesion";
        }
        if (valueString.contains('невролог') || valueString.contains('эпилепси')) {
          _systemFolders['nervous']?['chronic_cns_pns_pathology'] = "Organic or functional CNS/PNS pathology";
        }
        break;

      case 'onco_status':
        if (_isNegativeOrEmptyAnamnesisValue(valueString)) break;
        _systemFolders['immune']?['antitumor_surveillance_deficit'] = "Increased oncological alertness";
        break;

      case 'recent_illness':
        if (_isNegativeOrEmptyAnamnesisValue(valueString)) break;
        _systemFolders['immune']?['postviral_exhaustion_formula_shift'] = "Post-viral asthenia syndrome / leukogram shift";
        _systemFolders['respiratory']?['residual_lung_markers'] = "Residual lung tissue changes";
        if (valueString.contains('отравление') || valueString.contains('кишечная')) {
          _systemFolders['gi_tract']?['mucosal_barrier_destruction_malabsorption'] = "Destruction of the small intestine mucosal barrier";
          _systemFolders['kidneys']?['prerenal_dehydration_risk'] = true;
        }
        break;

      case 'critical_infections':
        if (valueString.contains('гепатит') || valueString.contains('hepatitis')) {
          _systemFolders['gi_tract']?['hepatocyte_cytolysis_fibrosis'] = "Chronic viral hepatitis (risk of liver fibrosis)";
          _systemFolders['immune']?['chronic_viral_persistence_hep'] = "Prolonged viral persistence";
        }
        if (valueString.contains('вич') || valueString.contains('hiv')) {
          _systemFolders['immune']?['cd4_destruction_immunodeficiency'] = "HIV-positive status (risk of T-cell deficiency)";
        }
        if (valueString.contains('туберкулез') || valueString.contains('tbc')) {
          _systemFolders['respiratory']?['tbc_lung_lesions'] = "History of specific pulmonary tuberculosis";
          _systemFolders['immune']?['specific_cellular_response'] = "Activation of specific cellular response";
        }
        if (valueString.contains('сифилис') || valueString.contains('syphilis')) {
          _systemFolders['immune']?['specific_treponema_antibodies'] = "Specific antibodies to Treponema pallidum";
          _systemFolders['nervous']?['neurosyphilis_organic_risk'] = true;
          _systemFolders['cvs']?['mesoaortitis_vascular_risk'] = true;
          _systemFolders['kidneys']?['membranous_nephropathy_immune_complex'] = true;
        }
        break;

      case 'heredity_risks':
        if (valueString.contains('инфаркт') || valueString.contains('инсульт')) {
          _systemFolders['cvs']?['genetic_dyslipidemia_atherosclerosis'] = "Burdened family history of CVD (early myocardial infarctions/strokes)";
        }
        if (valueString.contains('онко') || valueString.contains('рак')) {
          _systemFolders['immune']?['genetic_tumor_surveillance_weakness'] = "Family oncological history";
        }
        if (valueString.contains('диабет')) {
          _systemFolders['endocrine']?['polygenic_diabetes_predisposition'] = "Polygenic predisposition to carbohydrate metabolism disorders";
        }
        if (valueString.contains('альцгеймер') || valueString.contains('деменци')) {
          _systemFolders['nervous']?['tau_amyloidosis_genetic_risk'] = "Genetic risk of early neurodegeneration";
        }
        break;

      case 'medications':
        if (valueString.contains('кок') || valueString.contains('гормон')) {
          _systemFolders['endocrine']?['exogenous_hormonal_background'] = "Exogenous steroid intake / hormone therapy";
          _systemFolders['cvs']?['estrogen_hypercoagulation_thrombosis_risk'] = "Estrogen-induced hypercoagulability (risk of thrombosis)";
        }
        if (valueString.contains('статин')) {
          _systemFolders['cvs']?['lipid_management_pharmacology'] = "Pharmacological lipid profile control (statins)";
          _systemFolders['gi_tract']?['statin_liver_transaminase_control'] = "Transaminase monitoring (risk of drug-induced hepatitis)";
        }
        if (valueString.contains('нпвс') || valueString.contains('обезбол') || valueString.contains('ибупрофен') || valueString.contains('аспирин')) {
          _systemFolders['gi_tract']?['cox1_inhibition_gastropathy_erosion'] = "NSAID-induced gastropathy (COX-1 blockade)";
          _systemFolders['kidneys']?['prostaglandin_block_afferent_arteriole_spasm'] = "Afferent arteriole spasm (risk of GFR decrease)";
          _systemFolders['cvs']?['nsaid_hypertension_thrombotic_shift'] = "Prohypertensive effect of NSAIDs / sodium retention";
        }
        break;
    }
  }

// ==========================================
// CHIEF PHYSICIAN THRESHOLD METHODS
// ==========================================

  /// Saving individual vital sign thresholds from the Chief Physician
  void saveVitalsThresholds(Map<String, dynamic> thresholdsJson) {
    if (_systemFolders['global'] == null) {
      _systemFolders['global'] = {};
    }
    _systemFolders['global']!['vitals_thresholds'] = thresholdsJson;
    _mirrorToNotesExport('vitals_thresholds', thresholdsJson);
    _persist();
    notifyListeners();
    debugPrint("✅ [VaultService]: Chief Physician vital sign thresholds saved!");
  }

  /// Retrieving established thresholds (returns null if the Chief Physician hasn't issued a verdict yet)
  VitalsThresholds? getVitalsThresholds() {
    final rawData = _systemFolders['global']?['vitals_thresholds'];
    if (rawData == null || rawData is! Map<String, dynamic>) {
      return null;
    }

    try {
      return VitalsThresholds.fromJson(rawData);
    } catch (e) {
      debugPrint("❌ [VaultService Error]: VitalsThresholds parsing error: $e");
      return null;
    }
  }

// METHOD FOR GEMINI
  void updateSystemFolder(String systemKey, Map<String, dynamic> data) {
    if (_systemFolders.containsKey(systemKey)) {
      _systemFolders[systemKey]!.addAll(data);
      _mirrorToNotesExport('system_update_$systemKey', data);
      _persist();
      notifyListeners();
    }
  }

// Progress calculation
  void calculateProgress(String key) {
    var markers = _data['health_systems'][key]['markers'] as Map;
    if (markers.isEmpty) return;
    int filled = markers.values.where((v) => v != 0 && v != null).length;
    _data['health_systems'][key]['completeness'] = (filled / markers.length) * 100;
  }

// Method for automatic injection of lab markers
  void injectLabMarker(String systemKey, String markerKey, double value, String unit) {
    final systems = _data['health_systems'] as Map<String, dynamic>;
    if (systems.containsKey(systemKey)) {
      final markers = systems[systemKey]['markers'] as Map<String, dynamic>;
      if (markers.containsKey(markerKey)) {
        markers[markerKey]['value'] = value;
        markers[markerKey]['unit'] = unit;
        markers[markerKey]['date'] = DateTime.now().toIso8601String().substring(0, 10);
      }
    }

    if (_systemFolders.containsKey(systemKey)) {
      final markerData = {
        'value': value,
        'unit': unit,
        'timestamp': DateTime.now().toIso8601String(),
      };
      _systemFolders[systemKey]!['lab_$markerKey'] = markerData;
      _mirrorToNotesExport('lab_${systemKey}_$markerKey', markerData);
    }
    notifyListeners();
  }

  /// Records a confirmed electrocardiogram Vision intake result into the patient vault.
  /// Preserves previous ECG history records without overwriting past versions.
  /// Returns `true` only after local secure persistence is fully confirmed.
  /// Returns `false` if local secure persistence fails.
  Future<bool> recordEcgIntake({
    required EcgVisionIntakeClientResponse response,
    String? recordDate,
    String? localFilename,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) {
      debugPrint('[VaultService] Patient attribution mismatch when recording ECG intake. Discarding.');
      return false;
    }
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) {
      debugPrint('[VaultService] Session epoch mismatch when recording ECG intake. Discarding.');
      return false;
    }
    final int capturedEpoch = _sessionEpoch;

    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});

    final Map<String, dynamic> smartWatch = markers.containsKey('smart_watch') && markers['smart_watch'] != null
        ? Map<String, dynamic>.from(markers['smart_watch'])
        : <String, dynamic>{};

    final qualityLabel = response.isUnreadable
        ? 'Unreadable'
        : (response.isPoorQuality ? 'Poor quality' : 'Accepted');
    final statusSummary = 'ECG $qualityLabel (v${response.intakeVersion})';

    smartWatch['ecg_status'] = <String, dynamic>{
      "value": statusSummary,
      "date": recordDate ?? DateTime.now().toIso8601String().split('T')[0],
      "cycle_id": response.cycleId,
      if (response.reportId != null) "report_id": response.reportId,
      if (response.imageHash != null) "image_hash": response.imageHash,
      if (response.idempotencyKey != null)
        "idempotency_key": response.idempotencyKey,
      "intake_version": response.intakeVersion,
      "recording_type": response.recordingType,
      "recording_quality": response.recordingQuality,
      "created_at_utc": response.createdAtUtc,
      "primary_consilium_concluded": response.primaryConsiliumConcluded,
      ...? (localFilename != null ? {"local_path": localFilename} : null),
    };

    // Append to versioned history (ecg_records) with deterministic deduplication
    // across idempotent replays / recovery checks (report_id / image_hash / idempotency_key / version).
    final List<dynamic> existingHistory = smartWatch['ecg_records'] is List
        ? List<dynamic>.from(smartWatch['ecg_records'])
        : <dynamic>[];

    final newEntry = {
      'cycle_id': response.cycleId,
      if (response.reportId != null) 'report_id': response.reportId,
      if (response.imageHash != null) 'image_hash': response.imageHash,
      if (response.idempotencyKey != null)
        'idempotency_key': response.idempotencyKey,
      'version': response.intakeVersion,
      'recording_type': response.recordingType,
      'recording_quality': response.recordingQuality,
      'created_at_utc': response.createdAtUtc,
      ...? (recordDate != null ? {'record_date': recordDate} : null),
      ...? (localFilename != null ? {'local_filename': localFilename} : null),
      'status': response.status,
    };

    final existingIndex = existingHistory.indexWhere(
      (e) {
        if (e is! Map) return false;
        final bool sameCycle =
            e['cycle_id'] == null || e['cycle_id'] == response.cycleId;
        if (!sameCycle) return false;
        if (response.reportId != null &&
            response.reportId!.isNotEmpty &&
            e['report_id'] == response.reportId) {
          return true;
        }
        if (response.idempotencyKey != null &&
            response.idempotencyKey!.isNotEmpty &&
            e['idempotency_key'] == response.idempotencyKey) {
          return true;
        }
        if (response.imageHash != null &&
            response.imageHash!.isNotEmpty &&
            e['image_hash'] == response.imageHash) {
          return true;
        }
        return e['version'] == response.intakeVersion;
      },
    );
    if (existingIndex >= 0) {
      existingHistory[existingIndex] = newEntry;
    } else {
      existingHistory.add(newEntry);
    }
    smartWatch['ecg_records'] = existingHistory;

    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    // Clear matching pending ECG operation once confirmed from server
    if (_pendingEcgOperation != null &&
        (_pendingEcgOperation!.cycleId == null ||
            _pendingEcgOperation!.cycleId == response.cycleId)) {
      _pendingEcgOperation = null;
    }

    _mirrorToNotesExport('vitals_smart_watch', smartWatch);

    if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
      return false;
    }

    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      await flushPendingWrites(patientId: _activePatientId);
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (hasPersistenceError) {
        return false;
      }
    } catch (e) {
      debugPrint('[VaultService] Failed to persist ECG intake to storage: $e');
      return false;
    }

    notifyListeners();
    return true;
  }

  /// Returns versioned history of recorded ECG intake documents.
  List<Map<String, dynamic>> get ecgRecords {
    final sw = _smartWatchData;
    final records = sw['ecg_records'];
    if (records is List) {
      return records.whereType<Map<String, dynamic>>().toList();
    }
    return [];
  }

  /// Returns latest recorded ECG status metadata or null if not yet uploaded.
  Map<String, dynamic>? get latestEcgRecord {
    final sw = _smartWatchData;
    final status = sw['ecg_status'];
    if (status is Map<String, dynamic>) {
      return status;
    }
    return null;
  }

  // =========================================================================
  // PRIMARY CONSILIUM CLIENT REPORTS (Stage 5.4E-2)
  // =========================================================================

  /// Whether Primary Consilium has been completed on the server and synced to vault.
  bool get isConsiliumCompleted => _isConsiliumCompleted;

  /// Identifier of the medical cycle for which consilium was generated.
  String? get consiliumCycleId => _consiliumCycleId;

  /// Cached client-facing overall report (`user_overall_report`).
  ClientModelReportResponse? get cachedOverallReport => _clientOverallReport;

  /// Read-only map of system reports (`system_user_report_<systemKey>`).
  Map<String, ClientModelReportResponse> get cachedSystemReports =>
      Map.unmodifiable(_clientSystemReports);

  /// Retrieves client-facing report for a specific organ system (e.g. 'cvs', 'gi_tract').
  ClientModelReportResponse? getClientReportForSystem(String systemKey) =>
      _clientSystemReports[systemKey];

  /// Read-only map of historical consilium conclusions by cycleId.
  Map<String, Map<String, dynamic>> get consiliumHistory =>
      Map.unmodifiable(_consiliumHistory);

  /// Retrieves historical consilium snapshot for a past medical cycle if available.
  Map<String, dynamic>? getHistoricalConsilium(String cycleId) =>
      _consiliumHistory[cycleId];

  /// Retrieves client-facing Weekly Consilium report for a specific organ system.
  /// If [sprintId] is omitted or matches the active sprint, returns from active weekly reports.
  /// If a specific [sprintId] is requested, looks up historical reports for that sprint.
  /// Never falls back to a different sprint's data.
  ClientModelReportResponse? getWeeklyReportForSystem(String systemKey, {String? sprintId}) {
    if (sprintId == null || sprintId == _activeWeeklySprintId) {
      return _activeWeeklySystemReports[systemKey];
    }
    final hist = _weeklyConsiliumHistory[sprintId];
    if (hist != null && hist['system_reports'] is Map) {
      final sysMap = hist['system_reports'] as Map;
      final raw = sysMap[systemKey];
      if (raw is Map) {
        try {
          return ClientModelReportResponse.fromJson(Map<String, dynamic>.from(raw));
        } catch (_) {}
      }
    }
    return null;
  }

  /// Retrieves historical weekly consilium snapshot for a past sprint if available.
  Map<String, dynamic>? getHistoricalWeeklyConsilium(String sprintId) =>
      _weeklyConsiliumHistory[sprintId];

  /// Atomically records published client-facing Weekly Consilium reports in local vault.
  /// Enforces epoch check and patient attribution fencing.
  /// Strictly requires weekly overall report and all 8 system reports.
  /// If weekly reports are incomplete, rejects persistence and NEVER substitutes data from prior weeks.
  /// Isolates weekly sprints from Primary Consilium and from other weekly sprints.
  /// Returns true only after local secure persistence is fully confirmed.
  Future<bool> recordWeeklyClientReports({
    required String cycleId,
    required String sprintId,
    required int sprintNumber,
    required String reportDate,
    required ClientModelReportResponse overallReport,
    required Map<String, ClientModelReportResponse> systemReports,
    String? expectedPatientId,
  }) async {
    if (_isDisposed) return false;

    // 1. Patient fencing: verify attribution if provided or active
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) {
      debugPrint('[VaultService] Patient attribution mismatch when recording weekly reports. Discarding.');
      return false;
    }

    final int capturedEpoch = _sessionEpoch;

    // 2. Strict completeness validation:
    // Requires overall client-facing report
    if (overallReport.privacyLevel != 'client_facing') {
      debugPrint('[VaultService] Security violation: non-client_facing weekly overall report.');
      return false;
    }

    // Require strictly: overallReport.sprintId == sprintId (null sprintId rejected)
    if (overallReport.sprintId != sprintId) {
      debugPrint(
        '[VaultService] Weekly overall report sprint mismatch: report has "${overallReport.sprintId}", expected "$sprintId". Null or mismatched sprintId rejected.',
      );
      return false;
    }

    // Must contain exactly all 8 system reports; do not accept partial or substitute previous week
    const requiredSystems = [
      'cvs',
      'gi_tract',
      'respiratory',
      'nervous',
      'musculoskeletal',
      'kidneys',
      'immune',
      'endocrine',
    ];

    if (systemReports.length != 8) {
      debugPrint(
        '[VaultService] Incomplete weekly reports rejected: received ${systemReports.length} systems, expected 8.',
      );
      return false;
    }

    for (final sysKey in requiredSystems) {
      final rep = systemReports[sysKey];
      if (rep == null || rep.privacyLevel != 'client_facing') {
        debugPrint(
          '[VaultService] Missing or non-client_facing report for system "$sysKey". Weekly reports rejected.',
        );
        return false;
      }
      // Require strictly: rep.sprintId == sprintId for all 8 reports (null sprintId rejected)
      if (rep.sprintId != sprintId) {
        debugPrint(
          '[VaultService] System report for "$sysKey" has sprintId "${rep.sprintId}", expected "$sprintId". Null or cross-sprint sprintId strictly forbidden.',
        );
        return false;
      }
    }

    // 3. Preserve history: archive previous active sprint if different
    if (_activeWeeklySprintId != null &&
        _activeWeeklySprintId != sprintId &&
        _activeWeeklyOverallReport != null) {
      _weeklyConsiliumHistory[_activeWeeklySprintId!] = {
        'cycle_id': cycleId,
        'sprint_id': _activeWeeklySprintId,
        'sprint_number': _activeWeeklySprintNumber,
        'report_date': _activeWeeklyReportDate,
        'overall_report': _activeWeeklyOverallReport!.toJson(),
        'system_reports': _activeWeeklySystemReports.map((k, v) => MapEntry(k, v.toJson())),
        'archived_at': DateTime.now().toUtc().toIso8601String(),
      };
    }

    // 4. Update in-memory state: isolate new sprint
    _activeWeeklySprintId = sprintId;
    _activeWeeklySprintNumber = sprintNumber;
    _activeWeeklyReportDate = reportDate;
    _activeWeeklyOverallReport = overallReport;
    _activeWeeklySystemReports.clear();
    _activeWeeklySystemReports.addAll(systemReports);

    // Record new sprint into history as well
    _weeklyConsiliumHistory[sprintId] = {
      'cycle_id': cycleId,
      'sprint_id': sprintId,
      'sprint_number': sprintNumber,
      'report_date': reportDate,
      'overall_report': overallReport.toJson(),
      'system_reports': systemReports.map((k, v) => MapEntry(k, v.toJson())),
      'recorded_at': DateTime.now().toUtc().toIso8601String(),
    };

    // Clear matching pending weekly operation once Step A reports are confirmed & recorded
    if (_pendingWeeklyOperation != null &&
        _pendingWeeklyOperation!.cycleId == cycleId &&
        _pendingWeeklyOperation!.sprintId == sprintId) {
      _pendingWeeklyOperation = null;
    }

    // 5. Epoch fencing check before persistence
    if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
      return false;
    }

    // 6. Persist to storage with post-persist fence
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
        if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
          return false;
        }
      }
      notifyListeners();
      return true;
    } catch (e) {
      debugPrint('[VaultService] Failed to securely persist weekly client reports: $e');
      notifyListeners();
      return false;
    }
  }

  /// Atomically records published client-facing Primary Consilium reports in local vault.
  /// Enforces epoch check and patient attribution fencing.
  /// Requires user_overall_report to mark consilium completed.
  /// Archives previous cycle consilium and cleans old active shelves to avoid cross-cycle mixing.
  /// Returns 	rue only after local secure persistence is fully confirmed.
  Future<bool> recordClientReports({
    required String cycleId,
    required List<ClientModelReportResponse> reports,
    String? expectedPatientId,
    bool confirmDashboardOpen = true,
  }) async {
    if (_isDisposed) return false;

    // 1. Patient fencing: verify attribution if provided or active
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) {
      debugPrint('[VaultService] Patient attribution mismatch when recording client reports. Discarding.');
      return false;
    }

    final int capturedEpoch = _sessionEpoch;

    // 2. Parse and assign Primary vs Weekly reports cleanly without cross-mixing
    ClientModelReportResponse? overall;
    final Map<String, ClientModelReportResponse> primarySystems = {};
    final Map<String, ClientModelReportResponse> fallbackSystems = {};
    final Map<String, ClientModelReportResponse> weeklyOverallBySprint = {};
    final Map<String, Map<String, ClientModelReportResponse>> weeklySystemsBySprint = {};

    bool isNewerReport(
      ClientModelReportResponse candidate,
      ClientModelReportResponse? existing,
    ) {
      if (existing == null) return true;
      if (candidate.version != existing.version) {
        return candidate.version > existing.version;
      }
      return !candidate.createdAt.isBefore(existing.createdAt);
    }

    for (final rep in reports) {
      if (rep.privacyLevel != 'client_facing') {
        debugPrint('[VaultService] Security violation: non-client_facing report ignored: ');
        continue;
      }

      if (rep.cycleId.isNotEmpty && rep.cycleId != cycleId) {
        continue;
      }

      final String? repSprintId = rep.sprintId?.trim();
      final bool hasSprint = repSprintId != null && repSprintId.isNotEmpty;

      if (rep.reportType == 'user_overall_report') {
        if (isNewerReport(rep, overall)) {
          overall = rep;
        }
      } else if (rep.reportType == 'weekly_user_overall_report' && hasSprint) {
        if (isNewerReport(rep, weeklyOverallBySprint[repSprintId])) {
          weeklyOverallBySprint[repSprintId] = rep;
        }
      } else if (rep.reportType.startsWith('system_user_report_')) {
        final sysKey = rep.reportType.substring('system_user_report_'.length);
        if (hasSprint) {
          final map = weeklySystemsBySprint.putIfAbsent(repSprintId, () => {});
          if (isNewerReport(rep, map[sysKey])) {
            map[sysKey] = rep;
          }
          if (isNewerReport(rep, fallbackSystems[sysKey])) {
            fallbackSystems[sysKey] = rep;
          }
        } else {
          if (isNewerReport(rep, primarySystems[sysKey])) {
            primarySystems[sysKey] = rep;
          }
        }
      } else if (rep.content.systemKey != null && rep.content.systemKey!.isNotEmpty) {
        final sysKey = rep.content.systemKey!;
        if (hasSprint) {
          final map = weeklySystemsBySprint.putIfAbsent(repSprintId, () => {});
          if (isNewerReport(rep, map[sysKey])) {
            map[sysKey] = rep;
          }
          if (isNewerReport(rep, fallbackSystems[sysKey])) {
            fallbackSystems[sysKey] = rep;
          }
        } else {
          if (isNewerReport(rep, primarySystems[sysKey])) {
            primarySystems[sysKey] = rep;
          }
        }
      }
    }

    final Map<String, ClientModelReportResponse> systems = {
      ...fallbackSystems,
      ...primarySystems,
    };

    // Require user_overall_report: consilium cannot be marked completed without overall synthesis
    if (overall == null) {
      debugPrint('[VaultService] Cannot record consilium: missing required user_overall_report.');
      return false;
    }

    // 3. Preserve history: archive previous completed cycle if different
    final bool isSwitchingCycle = _consiliumCycleId != null && _consiliumCycleId != cycleId;
    if (_isConsiliumCompleted && isSwitchingCycle && _clientOverallReport != null) {
      _consiliumHistory[_consiliumCycleId!] = {
        'cycle_id': _consiliumCycleId,
        'is_completed': true,
        'overall_report': _clientOverallReport!.toJson(),
        'system_reports': _clientSystemReports.map((k, v) => MapEntry(k, v.toJson())),
        'archived_at': DateTime.now().toUtc().toIso8601String(),
      };
    }

    // Isolate active weekly state & Athena thread/quota state on cycle switch (Cycle 1 -> Neo Cycle 2)
    // so previous cycle weekly reports and chat threads never leak.
    if (isSwitchingCycle) {
      _archiveAndResetAthenaStateForCycleSwitch(
        previousCycleId: _consiliumCycleId,
        newCycleId: cycleId,
      );
      if (_activeWeeklySprintId != null && _activeWeeklyOverallReport != null) {
        _weeklyConsiliumHistory[_activeWeeklySprintId!] = {
          'cycle_id': _consiliumCycleId,
          'sprint_id': _activeWeeklySprintId,
          'sprint_number': _activeWeeklySprintNumber,
          'report_date': _activeWeeklyReportDate,
          'overall_report': _activeWeeklyOverallReport!.toJson(),
          'system_reports': _activeWeeklySystemReports.map((k, v) => MapEntry(k, v.toJson())),
          'archived_at': DateTime.now().toUtc().toIso8601String(),
        };
      }
      _activeWeeklySprintId = null;
      _activeWeeklySprintNumber = null;
      _activeWeeklyReportDate = null;
      _activeWeeklyOverallReport = null;
      _activeWeeklySystemReports.clear();
      if (_pendingWeeklyOperation != null && _pendingWeeklyOperation!.cycleId != cycleId) {
        _pendingWeeklyOperation = null;
      }
    } else if (_activeWeeklyOverallReport != null &&
        _activeWeeklyOverallReport!.cycleId.isNotEmpty &&
        _activeWeeklyOverallReport!.cycleId != cycleId) {
      // Defensive cycle fence: never allow a foreign cycle's active weekly report to remain attached.
      _activeWeeklySprintId = null;
      _activeWeeklySprintNumber = null;
      _activeWeeklyReportDate = null;
      _activeWeeklyOverallReport = null;
      _activeWeeklySystemReports.clear();
    }

    // 4. Update in-memory state: isolate new cycle and clear previous active shelves
    final String normalizedCycle = cycleId.trim();
    final bool alreadyAwaitingManualOpen =
        isConsiliumAwaitingDashboardOpenForCycle(normalizedCycle);
    _clientSystemReports.clear();
    _clientOverallReport = overall;
    _isConsiliumCompleted = true;
    _consiliumCycleId = cycleId;
    final String? overallStage =
        overall.content.metrics['consilium_stage']?.toString().trim();
    if (overallStage == 'neo_consilium') {
      _isNeoReassessment = true;
    }

    // C4-D.2: Preserve cycle-scoped manual dashboard-open gate.
    // A cycle that is explicitly awaiting manual `OPEN HEALTH DASHBOARD` confirmation
    // (or where `confirmDashboardOpen == false` is passed) MUST NEVER be accidentally
    // flipped to `dashboard_open_confirmed = true` by a parallel or legacy recovery call.
    if (normalizedCycle.isNotEmpty) {
      if (!confirmDashboardOpen || alreadyAwaitingManualOpen) {
        _consiliumAwaitingDashboardOpenCycleId = normalizedCycle;
        _dashboardOpenConfirmedByCycle[normalizedCycle] = false;
        if (_pendingConsiliumOperation != null &&
            _pendingConsiliumOperation!.cycleId == normalizedCycle) {
          _pendingConsiliumOperation = _pendingConsiliumOperation!.copyWith(
            status: 'completed',
            stage: 'completed',
            deputyCompleted: true,
            chiefCompleted: true,
            clearFailedStage: true,
            clearErrorCode: true,
            clearLastError: true,
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          );
        }
      } else {
        _dashboardOpenConfirmedByCycle[normalizedCycle] = true;
        if (_consiliumAwaitingDashboardOpenCycleId == normalizedCycle) {
          _consiliumAwaitingDashboardOpenCycleId = null;
        }
        if (_pendingConsiliumOperation != null &&
            _pendingConsiliumOperation!.cycleId == normalizedCycle) {
          _pendingConsiliumOperation = null;
        }
      }
    }

    // Clean all 8 organ shelves and core cascade to prevent stale remnants of previous cycles
    for (final sysKey in _systemFolders.keys) {
      if (sysKey != 'notes_export' && sysKey != 'global' && sysKey != 'core_cascade') {
        _systemFolders[sysKey]?.remove('system_user_report');
        _systemFolders[sysKey]?['system_general_shelf'] = null;
      }
    }

    _systemFolders['core_cascade']?['pro_general_shelf'] = overall.content.summary;
    _systemFolders['core_cascade']?['flash_general_shelf'] = overall.content.summary;

    if (overall.content.metrics.isNotEmpty) {
      _systemFolders['global']?['vitals_thresholds'] = overall.content.metrics;
    }

    for (final entry in systems.entries) {
      final key = entry.key;
      final rep = entry.value;
      _clientSystemReports[key] = rep;
      if (_systemFolders.containsKey(key)) {
        _systemFolders[key]!['system_general_shelf'] = rep.content.summary;
        _systemFolders[key]!['system_user_report'] = rep.toJson();
      }
    }

    // Record new cycle to history as well
    _consiliumHistory[cycleId] = {
      'cycle_id': cycleId,
      'is_completed': true,
      'overall_report': overall.toJson(),
      'system_reports': systems.map((k, v) => MapEntry(k, v.toJson())),
      'recorded_at': DateTime.now().toUtc().toIso8601String(),
    };

    // 4b. Hydrate complete client-facing Weekly Consilium reports directly from GET /reports/client
    // Enables clean reinstall / lost local cache recovery of `weekly_user_overall_report` with 0 POST calls.
    const requiredWeeklySystems = [
      'cvs',
      'gi_tract',
      'respiratory',
      'nervous',
      'musculoskeletal',
      'kidneys',
      'immune',
      'endocrine',
    ];
    String? latestRecoveredSprintId;
    int latestRecoveredSprintNum = -1;
    String latestRecoveredReportDate = '';
    ClientModelReportResponse? latestRecoveredOverall;
    Map<String, ClientModelReportResponse>? latestRecoveredSystems;

    for (final entry in weeklyOverallBySprint.entries) {
      final String sprintId = entry.key;
      final ClientModelReportResponse weeklyOverall = entry.value;
      final Map<String, ClientModelReportResponse>? sysMap = weeklySystemsBySprint[sprintId];
      final int sprintNum = resolveWeeklySprintNumber(weeklyOverall, sprintId: sprintId);
      final String reportDate = weeklyOverall.content.reportDate ?? '';

      bool allEightValid = sysMap != null && sysMap.length == 8;
      if (allEightValid) {
        for (final sysKey in requiredWeeklySystems) {
          final sRep = sysMap[sysKey];
          if (sRep == null || sRep.privacyLevel != 'client_facing' || sRep.sprintId != sprintId) {
            allEightValid = false;
            break;
          }
        }
      }

      // Always record valid client_facing weekly overall synthesis for Summary archive
      _weeklyConsiliumHistory[sprintId] = {
        'cycle_id': cycleId,
        'sprint_id': sprintId,
        'sprint_number': sprintNum,
        'report_date': reportDate,
        'overall_report': weeklyOverall.toJson(),
        if (allEightValid && sysMap != null)
          'system_reports': sysMap.map((k, v) => MapEntry(k, v.toJson())),
        'recorded_at': DateTime.now().toUtc().toIso8601String(),
      };

      if (allEightValid && sysMap != null && sprintNum >= latestRecoveredSprintNum) {
        latestRecoveredSprintNum = sprintNum;
        latestRecoveredSprintId = sprintId;
        latestRecoveredReportDate = reportDate;
        latestRecoveredOverall = weeklyOverall;
        latestRecoveredSystems = Map<String, ClientModelReportResponse>.from(sysMap);
      }
    }

    if (latestRecoveredSprintId != null &&
        latestRecoveredOverall != null &&
        latestRecoveredSystems != null) {
      _activeWeeklySprintId = latestRecoveredSprintId;
      _activeWeeklySprintNumber = latestRecoveredSprintNum;
      _activeWeeklyReportDate = latestRecoveredReportDate;
      _activeWeeklyOverallReport = latestRecoveredOverall;
      _activeWeeklySystemReports
        ..clear()
        ..addAll(latestRecoveredSystems);
      if (_pendingWeeklyOperation != null &&
          _pendingWeeklyOperation!.cycleId == cycleId &&
          _weeklyConsiliumHistory.containsKey(_pendingWeeklyOperation!.sprintId)) {
        _pendingWeeklyOperation = null;
      }
    }

    // 5. Epoch fencing check before persistence
    if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
      return false;
    }

    // 6. Persist to storage with post-persist fence
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
        if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
          return false;
        }
      }
      notifyListeners();
      return true;
    } catch (e) {
      debugPrint('[VaultService] Failed to securely persist client reports: $e');
      notifyListeners();
      return false;
    }
  }

  /// Resolves a deterministic positive sprint number from a `weekly_user_overall_report`.
  static int resolveWeeklySprintNumber(
    ClientModelReportResponse report, {
    String? sprintId,
  }) {
    final dynamic rawNum = report.content.metrics['sprint_number'];
    if (rawNum is int && rawNum > 0) return rawNum;
    if (rawNum is num && rawNum.toInt() > 0) return rawNum.toInt();
    final String sid = (sprintId ?? report.sprintId ?? '').trim();
    final Match? match = RegExp(r'_w(\d+)$', caseSensitive: false).firstMatch(sid);
    if (match != null) {
      final parsed = int.tryParse(match.group(1) ?? '');
      if (parsed != null && parsed > 0) return parsed;
    }
    return report.version > 0 ? report.version : 1;
  }

  /// Returns the published `user_overall_report` for [cycleId] (defaults to active cycle).
  /// Supports reading the previous completed cycle's cached baseline while a NEO cycle
  /// is still `pending_reassessment` or `prepared` (not yet activated).
  ClientModelReportResponse? getOverallReportForCycle(String? cycleId) {
    final String target = (cycleId ?? _consiliumCycleId ?? '').trim();
    if (target.isEmpty) return _clientOverallReport;
    if (_consiliumCycleId?.trim() == target && _clientOverallReport != null) {
      return _clientOverallReport;
    }
    final histEntry = _consiliumHistory[target];
    if (histEntry != null && histEntry['overall_report'] is Map) {
      try {
        final rep = ClientModelReportResponse.fromJson(
          Map<String, dynamic>.from(histEntry['overall_report'] as Map),
        );
        if (rep.privacyLevel == 'client_facing' &&
            (rep.cycleId.isEmpty || rep.cycleId == target)) {
          return rep;
        }
      } catch (_) {}
    }
    return null;
  }

  /// Returns true strictly when [cycleId]'s published BASELINE belongs to an activated NEO cycle.
  bool isCycleBaselineNeo(String? cycleId) {
    final overall = getOverallReportForCycle(cycleId);
    if (overall != null) {
      final stage = overall.content.metrics['consilium_stage']?.toString().trim();
      if (stage == 'neo_consilium') return true;
      if (stage == 'primary_consilium') return false;
    }
    final String target = (cycleId ?? _consiliumCycleId ?? '').trim();
    return target.isNotEmpty &&
        _consiliumCycleId?.trim() == target &&
        _isNeoReassessment &&
        _isConsiliumCompleted;
  }

  /// Returns all completed `weekly_user_overall_report` records strictly for [cycleId],
  /// deduplicated by sprint number (keeping highest version / latest createdAt) and
  /// ordered descending (`Week 04 → Week 03 → Week 02 → Week 01`).
  List<ClientModelReportResponse> getWeeklyOverallReportsForCycle(String? cycleId) {
    final String target = (cycleId ?? _consiliumCycleId ?? '').trim();
    if (target.isEmpty) return const <ClientModelReportResponse>[];

    final Map<int, ClientModelReportResponse> bySprintNumber = {};

    void consider(ClientModelReportResponse rep, {String? hintSprintId}) {
      if (rep.privacyLevel != 'client_facing') return;
      if (rep.reportType != 'weekly_user_overall_report') return;
      if (rep.cycleId.isNotEmpty && rep.cycleId != target) return;
      final int sprintNum = resolveWeeklySprintNumber(
        rep,
        sprintId: hintSprintId ?? rep.sprintId,
      );
      final existing = bySprintNumber[sprintNum];
      if (existing == null ||
          rep.version > existing.version ||
          (rep.version == existing.version &&
              !rep.createdAt.isBefore(existing.createdAt))) {
        bySprintNumber[sprintNum] = rep;
      }
    }

    for (final entry in _weeklyConsiliumHistory.entries) {
      final map = entry.value;
      final entryCycleId = map['cycle_id']?.toString().trim() ?? '';
      if (entryCycleId != target) continue;
      final rawOverall = map['overall_report'];
      if (rawOverall is! Map) continue;
      try {
        final rep = ClientModelReportResponse.fromJson(
          Map<String, dynamic>.from(rawOverall),
        );
        consider(rep, hintSprintId: map['sprint_id']?.toString() ?? entry.key);
      } catch (_) {}
    }

    if (_consiliumCycleId?.trim() == target && _activeWeeklyOverallReport != null) {
      consider(_activeWeeklyOverallReport!, hintSprintId: _activeWeeklySprintId);
    }

    final sortedNums = bySprintNumber.keys.toList()
      ..sort((int a, int b) => b.compareTo(a));
    return sortedNums.map((int n) => bySprintNumber[n]!).toList(growable: false);
  }

  /// Caches published client-facing reports for a completed historical cycle (e.g., Cycle 1
  /// while a new NEO Cycle 2 is still `pending_reassessment` or `prepared`) WITHOUT altering
  /// active `_consiliumCycleId` or premature NEO state.
  Future<bool> recordArchivedCycleSummaryReports({
    required String cycleId,
    required List<ClientModelReportResponse> reports,
    String? expectedPatientId,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) {
      return false;
    }
    final String normalizedCycle = cycleId.trim();
    if (normalizedCycle.isEmpty) return false;
    final int capturedEpoch = _sessionEpoch;

    ClientModelReportResponse? overall;
    final Map<String, ClientModelReportResponse> weeklyBySprint = {};

    bool isNewer(
      ClientModelReportResponse candidate,
      ClientModelReportResponse? existing,
    ) {
      if (existing == null) return true;
      if (candidate.version != existing.version) {
        return candidate.version > existing.version;
      }
      return !candidate.createdAt.isBefore(existing.createdAt);
    }

    for (final rep in reports) {
      if (rep.privacyLevel != 'client_facing') continue;
      if (rep.cycleId.isNotEmpty && rep.cycleId != normalizedCycle) continue;
      if (rep.reportType == 'user_overall_report') {
        if (isNewer(rep, overall)) overall = rep;
      } else if (rep.reportType == 'weekly_user_overall_report') {
        final sid = rep.sprintId?.trim() ?? '';
        if (sid.isNotEmpty && isNewer(rep, weeklyBySprint[sid])) {
          weeklyBySprint[sid] = rep;
        }
      }
    }

    if (overall != null) {
      final prevMap = _consiliumHistory[normalizedCycle];
      _consiliumHistory[normalizedCycle] = {
        if (prevMap != null) ...prevMap,
        'cycle_id': normalizedCycle,
        'is_completed': true,
        'overall_report': overall.toJson(),
        'recorded_at': DateTime.now().toUtc().toIso8601String(),
      };
    }

    for (final entry in weeklyBySprint.entries) {
      final sid = entry.key;
      final rep = entry.value;
      final sprintNum = resolveWeeklySprintNumber(rep, sprintId: sid);
      final prevWeekly = _weeklyConsiliumHistory[sid];
      _weeklyConsiliumHistory[sid] = {
        if (prevWeekly != null) ...prevWeekly,
        'cycle_id': normalizedCycle,
        'sprint_id': sid,
        'sprint_number': sprintNum,
        'report_date': rep.content.reportDate ?? '',
        'overall_report': rep.toJson(),
        'recorded_at': DateTime.now().toUtc().toIso8601String(),
      };
    }

    if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
      return false;
    }

    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      notifyListeners();
      return true;
    } catch (_) {
      notifyListeners();
      return false;
    }
  }

  /// Marks a Clinical Document (`referral_doctor_document` report_id) as viewed
  /// inside the active patient's encrypted Vault (patient-isolated).
  Future<void> markReferralDocumentViewed(
    String reportId, {
    String? expectedPatientId,
  }) async {
    if (_isDisposed) return;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return;
    final cleanId = reportId.trim();
    if (cleanId.isEmpty) return;
    if (_viewedReferralDocumentIds.contains(cleanId)) return;

    final int capturedEpoch = _sessionEpoch;
    _viewedReferralDocumentIds.add(cleanId);
    notifyListeners();

    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return;
      }
    } catch (e) {
      debugPrint('[VaultService] Failed to persist viewed referral document id: $e');
    }
  }

  /// Safely transitions the active consilium view to pending state for a cycle.
  /// Archives any previous completed consilium into history to prevent mixing cycles
  /// or showing stale conclusions for a pending cycle.
  Future<bool> markConsiliumPending({
    required String cycleId,
    String? expectedPatientId,
  }) async {
    if (_isDisposed) return false;

    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) {
      debugPrint('[VaultService] Patient attribution mismatch when marking consilium pending. Discarding.');
      return false;
    }

    final int capturedEpoch = _sessionEpoch;

    // Archive previous completed consilium if present
    final bool isSwitchingCycle = _consiliumCycleId != null && _consiliumCycleId != cycleId;
    if (_isConsiliumCompleted && _consiliumCycleId != null && _clientOverallReport != null) {
      _consiliumHistory[_consiliumCycleId!] = {
        'cycle_id': _consiliumCycleId,
        'is_completed': true,
        'overall_report': _clientOverallReport!.toJson(),
        'system_reports': _clientSystemReports.map((k, v) => MapEntry(k, v.toJson())),
        'archived_at': DateTime.now().toUtc().toIso8601String(),
      };
    }

    if (isSwitchingCycle) {
      _archiveAndResetAthenaStateForCycleSwitch(
        previousCycleId: _consiliumCycleId,
        newCycleId: cycleId,
      );
      if (_activeWeeklySprintId != null && _activeWeeklyOverallReport != null) {
        _weeklyConsiliumHistory[_activeWeeklySprintId!] = {
          'cycle_id': _consiliumCycleId,
          'sprint_id': _activeWeeklySprintId,
          'sprint_number': _activeWeeklySprintNumber,
          'report_date': _activeWeeklyReportDate,
          'overall_report': _activeWeeklyOverallReport!.toJson(),
          'system_reports': _activeWeeklySystemReports.map((k, v) => MapEntry(k, v.toJson())),
          'archived_at': DateTime.now().toUtc().toIso8601String(),
        };
      }
      _activeWeeklySprintId = null;
      _activeWeeklySprintNumber = null;
      _activeWeeklyReportDate = null;
      _activeWeeklyOverallReport = null;
      _activeWeeklySystemReports.clear();
      if (_pendingWeeklyOperation != null && _pendingWeeklyOperation!.cycleId != cycleId) {
        _pendingWeeklyOperation = null;
      }
      if (_pendingEcgOperation != null &&
          _pendingEcgOperation!.cycleId != null &&
          _pendingEcgOperation!.cycleId != cycleId) {
        _pendingEcgOperation = null;
      }
      if (_pendingLabOcrOperation != null &&
          _pendingLabOcrOperation!.cycleId != null &&
          _pendingLabOcrOperation!.cycleId != cycleId) {
        _pendingLabOcrOperation = null;
      }
      if (_pendingConsiliumOperation != null &&
          _pendingConsiliumOperation!.cycleId != cycleId) {
        _pendingConsiliumOperation = null;
      }
    }

    _isConsiliumCompleted = false;
    _consiliumCycleId = cycleId.isNotEmpty ? cycleId : null;
    _clientOverallReport = null;
    _clientSystemReports.clear();

    // Reset active shelves
    for (final sysKey in _systemFolders.keys) {
      if (sysKey != 'notes_export' && sysKey != 'global' && sysKey != 'core_cascade') {
        _systemFolders[sysKey]?.remove('system_user_report');
        _systemFolders[sysKey]?['system_general_shelf'] = null;
      }
    }
    _systemFolders['core_cascade']?['pro_general_shelf'] = null;
    _systemFolders['core_cascade']?['flash_general_shelf'] = null;

    if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
      return false;
    }

    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
        if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
          return false;
        }
      }
      notifyListeners();
      return true;
    } catch (e) {
      debugPrint('[VaultService] Failed to securely persist pending consilium state: $e');
      notifyListeners();
      return false;
    }
  }

  void _archiveAndResetAthenaStateForCycleSwitch({
    required String? previousCycleId,
    required String newCycleId,
  }) {
    final prevCycle = previousCycleId?.trim() ?? '';
    final normalizedNewCycle = newCycleId.trim();
    if (prevCycle.isNotEmpty && prevCycle != normalizedNewCycle) {
      if (_curatorChatHistory.isNotEmpty) {
        _archivedChatHistoryByCycle[prevCycle] = List.from(_curatorChatHistory);
      } else if (_activeWeeklyChatId != null &&
          _curatorChatHistoryByThreadId[_activeWeeklyChatId!]?.isNotEmpty ==
              true) {
        _archivedChatHistoryByCycle[prevCycle] = List.from(
          _curatorChatHistoryByThreadId[_activeWeeklyChatId!]!,
        );
      }
    }
    _curatorChatHistory.clear();
    _curatorChatHistoryByThreadId.clear();
    _athenaChatThreads.clear();
    _selectedAthenaChatId = null;
    _activeWeeklyChatId = null;
    _activeEmergencyChatId = null;
    _weeklyRolloverPending = false;
    _weeklyRolloverStatus = 'idle';
    _athenaDailyQuotaStatus = null;
    if (_pendingAthenaChatMessage != null &&
        _pendingAthenaChatMessage!.cycleId != normalizedNewCycle) {
      _pendingAthenaChatMessage = null;
    }
    _athenaClinicalLogs.clear();
    _hasLocalUnreadAthenaMessage = false;
    _hasUnreadRoutineQuestion = false;
    _hasUnreadCuratorMessage = false;
    _latestKnownActiveRoutineQuestionId = null;
    _latestKnownRoutineQuestionCycleId = null;
    _latestKnownCuratorMessageId = null;
    _latestKnownCuratorMessageCycleId = null;
    if (normalizedNewCycle.isNotEmpty) {
      _seenRoutineQuestionIdByCycle.remove(normalizedNewCycle);
      _seenRoutineQuestionIdsHistoryByCycle.remove(normalizedNewCycle);
      _seenCuratorMessageIdByCycle.remove(normalizedNewCycle);
      _seenCuratorMessageIdsHistoryByCycle.remove(normalizedNewCycle);
    }
  }

  /// Convenience alias for [prepareForNeoReassessment] that transitions Vault
  /// to a new Neo Cycle (`newCycleId`) while archiving the active previous cycle.
  Future<bool> transitionToNeoCycle(
    String newCycleId, {
    String? previousCycleId,
    int? serverDraftVersion,
    String? expectedPatientId,
  }) {
    return prepareForNeoReassessment(
      newCycleId: newCycleId,
      previousCycleId: previousCycleId ?? (_consiliumCycleId ?? ''),
      serverDraftVersion: serverDraftVersion,
      expectedPatientId: expectedPatientId,
    );
  }

  /// Safely transitions Vault to Neo reassessment for a new cycle:
  /// - Archives previous completed consilium into `_consiliumHistory`
  /// - Archives previous cycle's chat into `_archivedChatHistoryByCycle`
  /// - Clears active chat & clinical logs for the new cycle
  /// - Sets active consiliumCycleId = newCycleId, resets isConsiliumCompleted = false
  /// - Performs a complete safe draft/onboarding working reset (`_draftServerVersion`,
  ///   `_draftClientSequence`, `_draftConfirmedCard`, hashes, conflicts, `anamnesis_last_page = 1`,
  ///   temporary onboarding telemetry/labs flags, and old Cycle 1 anamnesis draft answers)
  /// - Is strictly idempotent when called again for the same already-active Neo cycle:
  ///   NEVER wipes partially filled Neo draft answers or an active pending M1 submission
  /// - Preserves all Doctor documents, historical consiliums, labs, ECG, vitals, workouts,
  ///   thresholds, patient pairing and identity
  /// - Never deletes Vault or touches resetVault()
  Future<bool> prepareForNeoReassessment({
    required String newCycleId,
    required String previousCycleId,
    int? serverDraftVersion,
    Map<String, dynamic>? prefilledAnswers,
    String? prefillSourceCycleId,
    bool returningBannerDismissed = false,
    String? expectedPatientId,
  }) async {
    if (_isDisposed) return false;

    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) {
      debugPrint('[VaultService] Patient attribution mismatch for Neo transition. Discarding.');
      return false;
    }

    final String normalizedNewCycle = newCycleId.trim();
    if (normalizedNewCycle.isEmpty) {
      return false;
    }

    final int capturedEpoch = _sessionEpoch;
    final String normalizedPrev = previousCycleId.trim();

    // Idempotent re-entry guard: if already in this exact active Neo reassessment cycle,
    // NEVER wipe partially filled new-cycle draft cards or an active pending M1 submission.
    final bool isSameActiveNeoCycle =
        _isNeoReassessment &&
        !_isConsiliumCompleted &&
        _consiliumCycleId == normalizedNewCycle;

    if (isSameActiveNeoCycle) {
      final global = _systemFolders['global'] ??= <String, dynamic>{};
      final localPayload = buildAnamnesisDraftPayload();
      const pristineKeys = {'age_confirmation', 'anamnesis_last_page'};
      final bool isLocalPristine = _draftClientSequence == 0 &&
          localPayload.keys.every(pristineKeys.contains);
      if (isLocalPristine &&
          prefilledAnswers != null &&
          prefilledAnswers.isNotEmpty) {
        _applyDraftAnswersMap(prefilledAnswers);
      }
      if (global['age_confirmation'] != 'Confirmed') {
        global['age_confirmation'] = 'Confirmed';
      }
      if (global['anamnesis_last_page'] == null) {
        global['anamnesis_last_page'] =
            _draftConfirmedCard > 0 ? (_draftConfirmedCard + 1).clamp(1, 16) : 1;
      }
      // E2E-01 Defect #6: Archive stale prior-cycle lab cache & clear stale pending OCR op on re-entry too.
      _archiveStaleLabStateForCycle(normalizedNewCycle);
      if (serverDraftVersion != null &&
          _draftServerVersion == null &&
          _draftClientSequence == 0) {
        _draftServerVersion = serverDraftVersion;
      }
      if ((_neoPreviousCycleId == null || _neoPreviousCycleId!.isEmpty) &&
          normalizedPrev.isNotEmpty) {
        _neoPreviousCycleId = normalizedPrev;
      }
      if (prefillSourceCycleId != null && prefillSourceCycleId.trim().isNotEmpty) {
        _neoPrefillSourceCycleId = prefillSourceCycleId.trim();
      }
      if (returningBannerDismissed) {
        _neoReturningBannerDismissedCycleId = normalizedNewCycle;
      }
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      try {
        await _persist();
        if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
          return false;
        }
        if (activeId != null) {
          await flushPendingWrites(patientId: activeId);
          if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
            return false;
          }
        }
        notifyListeners();
        return true;
      } catch (e) {
        debugPrint('[VaultService] Failed to persist idempotent Neo re-entry: $e');
        notifyListeners();
        return false;
      }
    }

    // 1. Archive previous consilium if present
    final prevCycle = normalizedPrev.isNotEmpty ? normalizedPrev : (_consiliumCycleId ?? '');
    if (_isConsiliumCompleted && prevCycle.isNotEmpty && _clientOverallReport != null) {
      _consiliumHistory[prevCycle] = {
        'cycle_id': prevCycle,
        'is_completed': true,
        'overall_report': _clientOverallReport!.toJson(),
        'system_reports': _clientSystemReports.map((k, v) => MapEntry(k, v.toJson())),
        'archived_at': DateTime.now().toUtc().toIso8601String(),
      };
    }

    // 2. Archive previous cycle's curator chat and reset all cycle-scoped Athena thread/quota state
    _archiveAndResetAthenaStateForCycleSwitch(
      previousCycleId: prevCycle,
      newCycleId: normalizedNewCycle,
    );

    // 3. Reset active consilium state
    _isConsiliumCompleted = false;
    _consiliumCycleId = normalizedNewCycle;
    _clientOverallReport = null;
    _clientSystemReports.clear();

    // 4. Reset active shelves and temporary onboarding/draft working keys ONLY
    // (Preserves labs, shared_labs_shelf, lab_ledger_snapshot, vitals_thresholds,
    // latest_clinical_report, smart_watch/ECG/vitals/workouts, and all historical records.)
    for (final sysKey in _systemFolders.keys) {
      if (sysKey != 'notes_export' && sysKey != 'global' && sysKey != 'core_cascade') {
        _systemFolders[sysKey]?.remove('system_user_report');
        _systemFolders[sysKey]?['system_general_shelf'] = null;
      }
    }
    _systemFolders['core_cascade']?['pro_general_shelf'] = null;
    _systemFolders['core_cascade']?['flash_general_shelf'] = null;

    final global = _systemFolders['global'] ??= <String, dynamic>{};
    global.remove('athena_welcomed');
    global.remove('onboarding_telemetry_cycle_id');
    global.remove('onboarding_telemetry_status');
    global.remove('onboarding_labs_cycle_id');
    global.remove('onboarding_labs_status');

    // Clear old Cycle 1 anamnesis draft answers while keeping 18+ confirmation,
    // then hydrate authoritative server-prefilled NEO-03 answers BEFORE notifyListeners().
    for (final key in _allowedDraftAnswerKeys) {
      if (key == 'age_confirmation') continue;
      global.remove(key);
    }
    if (_systemFolders['notes_export'] != null) {
      for (final key in _allowedDraftAnswerKeys) {
        if (key == 'age_confirmation') continue;
        _systemFolders['notes_export']!.remove('anamnesis_$key');
        _systemFolders['notes_export']!.remove('anamnesis_text_$key');
      }
    }
    if (prefilledAnswers != null && prefilledAnswers.isNotEmpty) {
      _applyDraftAnswersMap(prefilledAnswers);
    }
    global['age_confirmation'] = 'Confirmed';
    global['anamnesis_last_page'] = 1;
    _rebuildAnamnesisDerivations();

    // 5. Reset anamnesis & draft sync metadata for fresh assessment
    _anamnesisSyncStatus = AnamnesisSyncStatus.idle;
    _anamnesisCycleId = null;
    _anamnesisIntakeVersion = null;
    _anamnesisPayloadHash = null;
    _anamnesisSyncedAt = null;
    _anamnesisSyncError = null;
    _m1InFlightStatusMessage = null;
    _isAnamnesisSyncing = false;
    _m1PendingRecoveryCheck = false;
    _m1PendingRecoveryPatientId = null;
    _m1PendingRecoveryDraftHash = null;
    if (_pendingM1Submission != null &&
        _pendingM1Submission!.expectedCycleId != normalizedNewCycle) {
      _pendingM1Submission = null;
    }

    _draftServerVersion = serverDraftVersion;
    _draftClientSequence = 0;
    _draftConfirmedCard = 0;
    _draftLastSyncedHash =
        (prefilledAnswers != null && prefilledAnswers.isNotEmpty)
            ? computeCanonicalDraftHash(buildAnamnesisDraftPayload(), 0)
            : null;
    _draftPendingHash = null;
    _draftPendingSequence = 0;
    _draftLastSyncError = null;
    _isDraftSyncInFlight = false;
    _activeDraftSyncFuture = null;
    _draftHasConflict = false;
    _draftConflictServerVersion = null;
    _draftConflictServerSequence = 0;
    _draftConflictServerCard = 0;
    _draftConflictServerAnswers = null;
    _draftConflictServerHash = null;
    _draftConflictUpdatedAt = null;

    // 6. Reset active weekly sprint & previous-cycle pending ECG/Lab OCR state for new cycle (historical reports preserved)
    _activeWeeklySprintId = null;
    _activeWeeklySprintNumber = null;
    _activeWeeklyReportDate = null;
    _activeWeeklyOverallReport = null;
    _activeWeeklySystemReports.clear();
    if (_pendingWeeklyOperation != null &&
        _pendingWeeklyOperation!.cycleId != normalizedNewCycle) {
      _pendingWeeklyOperation = null;
    }
    if (_pendingEcgOperation != null &&
        _pendingEcgOperation!.cycleId != normalizedNewCycle) {
      _pendingEcgOperation = null;
    }
    if (_pendingLabOcrOperation != null &&
        _pendingLabOcrOperation!.cycleId != normalizedNewCycle) {
      _pendingLabOcrOperation = null;
    }
    // E2E-01 Defect #6: Archive prior-cycle cachedLabLedgerState into _labLedgerHistoryByCycle
    // and clear temporary active-cycle snapshot so NEO Cycle 2 never reads Cycle 1's cycleId
    // while preserving 100% of prior-cycle lab history.
    _archiveStaleLabStateForCycle(normalizedNewCycle);
    if (_pendingConsiliumOperation != null &&
        _pendingConsiliumOperation!.cycleId != normalizedNewCycle) {
      _pendingConsiliumOperation = null;
    }
    if (_consiliumAwaitingDashboardOpenCycleId != null &&
        _consiliumAwaitingDashboardOpenCycleId != normalizedNewCycle) {
      _consiliumAwaitingDashboardOpenCycleId = null;
    }
    _dashboardOpenConfirmedByCycle.remove(normalizedNewCycle);

    // 7. Mark Neo state
    _isNeoReassessment = true;
    _neoPreviousCycleId = prevCycle;
    _neoPrefillSourceCycleId =
        (prefillSourceCycleId != null && prefillSourceCycleId.trim().isNotEmpty)
            ? prefillSourceCycleId.trim()
            : (prefilledAnswers != null && prefilledAnswers.isNotEmpty
                ? prevCycle
                : null);
    _neoReturningBannerDismissedCycleId =
        returningBannerDismissed ? normalizedNewCycle : null;
    _needsNeoWelcome = false;
    _hydrationRevision++;

    if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
      return false;
    }

    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
        if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
          return false;
        }
      }
      notifyListeners();
      return true;
    } catch (e) {
      debugPrint('[VaultService] Failed to securely persist Neo reassessment state: $e');
      notifyListeners();
      return false;
    }
  }

  // Direct saving method for vital parameters
  void updateSmartWatchMetrics({
    int? systolic,
    int? diastolic,
    int? pulse,
    int? spo2,
    String? ecgSummary,
    bool clearUnverifiedEcgStatus = false,
  }) {
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});

    final Map<String, dynamic> smartWatch = markers.containsKey('smart_watch') && markers['smart_watch'] != null
        ? Map<String, dynamic>.from(markers['smart_watch'])
        : <String, dynamic>{};

    final String currentDate = DateTime.now().toIso8601String().split('T')[0];
    final String? activeCycle = activeOnboardingCycleId;

    if (systolic != null && diastolic != null) {
      smartWatch['pressure'] = <String, dynamic>{
        "systolic": systolic,
        "diastolic": diastolic,
        "date": currentDate,
        if (activeCycle != null && activeCycle.isNotEmpty)
          "cycle_id": activeCycle,
      };
    }

    if (pulse != null) {
      smartWatch['pulse'] = <String, dynamic>{
        "value": pulse,
        "date": currentDate,
        "unit": "bpm",
        if (activeCycle != null && activeCycle.isNotEmpty)
          "cycle_id": activeCycle,
      };
    }

    if (spo2 != null) {
      smartWatch['spo2'] = <String, dynamic>{
        "value": spo2,
        "date": currentDate,
        "unit": "%",
        if (activeCycle != null && activeCycle.isNotEmpty)
          "cycle_id": activeCycle,
      };
    }

    if (ecgSummary != null) {
      final existingEcgStatus = smartWatch['ecg_status'];
      if (existingEcgStatus is Map) {
        smartWatch['ecg_status'] = <String, dynamic>{
          ...Map<String, dynamic>.from(existingEcgStatus),
          "value": ecgSummary,
          "date": currentDate,
        };
      } else {
        smartWatch['ecg_status'] = <String, dynamic>{
          "value": ecgSummary,
          "date": currentDate,
          if (activeCycle != null && activeCycle.isNotEmpty)
            "cycle_id": activeCycle,
        };
      }
    } else if (clearUnverifiedEcgStatus) {
      smartWatch.remove('ecg_status');
    }

    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    _mirrorToNotesExport('vitals_smart_watch', smartWatch);
    _persist();
    notifyListeners();
  }

  // ==========================================
  // SMART WATCH WORKOUT STORAGE (CVS MARKERS)
  // Section: health_systems -> cvs -> markers -> smart_watch
  // ==========================================

  void _ensureSmartWatchStructure() {
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});

    smartWatch.putIfAbsent('workout_sessions', () => <Map<String, dynamic>>[]);
    smartWatch.putIfAbsent('heart_rate_samples', () => <Map<String, dynamic>>[]);
    smartWatch.putIfAbsent('workout_context', () => <String, dynamic>{});
    smartWatch.putIfAbsent('workout_analysis_reports', () => <Map<String, dynamic>>[]);

    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;
  }

  Map<String, dynamic> getSmartWatchData() {
    _ensureSmartWatchStructure();
    return _smartWatchData;
  }

  List<Map<String, dynamic>> getWorkoutSessions() {
    _ensureSmartWatchStructure();
    final sw = _smartWatchData;
    final list = sw['workout_sessions'] as List<dynamic>? ?? [];
    return list.map((e) => Map<String, dynamic>.from(e as Map)).toList();
  }

  Map<String, dynamic>? getWorkoutSession(String sessionId) {
    final sessions = getWorkoutSessions();
    for (var s in sessions) {
      if (s['session_id'] == sessionId) {
        return s;
      }
    }
    return null;
  }

  List<Map<String, dynamic>> getHeartRateSamples({String? sessionId}) {
    _ensureSmartWatchStructure();
    final sw = _smartWatchData;
    final list = sw['heart_rate_samples'] as List<dynamic>? ?? [];
    final mapped = list.map((e) => Map<String, dynamic>.from(e as Map));
    if (sessionId != null) {
      return mapped.where((e) => e['session_id'] == sessionId).toList();
    }
    return mapped.toList();
  }

  Map<String, dynamic> getWorkoutContext() {
    _ensureSmartWatchStructure();
    final sw = _smartWatchData;
    return Map<String, dynamic>.from(sw['workout_context'] as Map<String, dynamic>? ?? {});
  }

  List<Map<String, dynamic>> getWorkoutAnalysisReports({String? sessionId}) {
    _ensureSmartWatchStructure();
    final sw = _smartWatchData;
    final list = sw['workout_analysis_reports'] as List<dynamic>? ?? [];
    final mapped = list.map((e) => Map<String, dynamic>.from(e as Map));
    if (sessionId != null) {
      return mapped.where((e) => e['session_id'] == sessionId).toList();
    }
    return mapped.toList();
  }

  Map<String, dynamic>? getLatestWorkoutReport(String sessionId) {
    final reports = getWorkoutAnalysisReports(sessionId: sessionId);
    if (reports.isEmpty) return null;
    reports.sort((a, b) => ((b['version'] as num?) ?? 0).compareTo((a['version'] as num?) ?? 0));
    return reports.first;
  }

  void createWorkoutSession({
    required String sessionId,
    required DateTime anomalyDetectedAt,
    required DateTime activityConfirmedAt,
    int? baselinePulse,
    int? peakPulse,
    String? triggerReason,
    Map<String, dynamic>? doctorThresholds,
    DateTime? initialTimestamp,
    int? initialPulse,
    String? initialPhase,
    String initialSource = 'watch_sensor',
    bool initialIsSimulated = false,
    String initialNote = '',
  }) {
    _ensureSmartWatchStructure();
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});
    final List<dynamic> sessions = (smartWatch['workout_sessions'] as List<dynamic>? ?? []).toList();

    // Idempotency guard (C3-C1): never create a duplicate WorkoutSession with the same session_id
    if (sessions.any((s) => s is Map && s['session_id'] == sessionId)) {
      debugPrint("ℹ️ [createWorkoutSession] session $sessionId already exists; skipping duplicate creation.");
      return;
    }

    final sessionContext = <String, dynamic>{
      'baseline_pulse': baselinePulse,
      'peak_pulse': peakPulse,
      'trigger_reason': triggerReason,
      'doctor_thresholds': doctorThresholds ?? <String, dynamic>{},
      'activity_confirmed': true,
      'confirmed_at': activityConfirmedAt.toIso8601String(),
    };

    final bool sessionIsSimulated = initialIsSimulated ||
        initialSource.trim().toLowerCase() == 'test_chip' ||
        initialSource.trim().toLowerCase() == 'simulated';

    final newSession = <String, dynamic>{
      'session_id': sessionId,
      'anomaly_detected_at': anomalyDetectedAt.toIso8601String(),
      'activity_confirmed_at': activityConfirmedAt.toIso8601String(),
      'workout_completed_at': null,
      'physiological_end_time': null,
      'status': 'active',
      'is_data_collection_finished': false,
      'source': initialSource,
      'is_simulated': sessionIsSimulated,
      'workout_context': sessionContext,
      'workout_samples': <Map<String, dynamic>>[],
      'recovery_samples': <Map<String, dynamic>>[],
      'missed_samples': <Map<String, dynamic>>[],
      'reports': <Map<String, dynamic>>[],
    };

    sessions.add(newSession);
    smartWatch['workout_sessions'] = sessions;
    smartWatch['workout_context'] = sessionContext;

    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;
    debugPrint("💾 [createWorkoutSession] saved session count = ${sessions.length}, _data sessions = ${((_data['health_systems'] as Map)['cvs']['markers']['smart_watch']['workout_sessions'] as List).length}");

    if (initialTimestamp != null && initialPulse != null) {
      addHeartRateSample(
        sessionId: sessionId,
        timestamp: initialTimestamp,
        pulse: initialPulse,
        phase: initialPhase ?? 'workout',
        source: initialSource,
        isSimulated: initialIsSimulated,
        note: initialNote,
      );
    } else {
      _persist();
      notifyListeners();
    }
  }

  void addHeartRateSample({
    String? sessionId,
    required DateTime timestamp,
    required int pulse,
    required String phase,
    String source = 'watch_sensor',
    bool isSimulated = false,
    String note = '',
    DateTime? ingestedAt,
  }) {
    _ensureSmartWatchStructure();
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});
    final List<dynamic> samples = (smartWatch['heart_rate_samples'] as List<dynamic>? ?? []).toList();

    final sampleJson = <String, dynamic>{
      'timestamp': timestamp.toIso8601String(),
      'ingested_at': (ingestedAt ?? DateTime.now()).toIso8601String(),
      'pulse': pulse,
      'phase': phase,
      'source': source,
      'is_simulated': isSimulated,
      'note': note,
    };
    if (sessionId != null) {
      sampleJson['session_id'] = sessionId;
    }

    samples.add(sampleJson);
    smartWatch['heart_rate_samples'] = samples;

    if (sessionId != null) {
      final List<dynamic> sessions = (smartWatch['workout_sessions'] as List<dynamic>? ?? []).toList();
      for (int i = 0; i < sessions.length; i++) {
        final s = Map<String, dynamic>.from(sessions[i] as Map);
        if (s['session_id'] == sessionId) {
          if (phase.startsWith('recovery')) {
            final recList = (s['recovery_samples'] as List<dynamic>? ?? []).toList();
            recList.add(sampleJson);
            s['recovery_samples'] = recList;
          } else {
            final wList = (s['workout_samples'] as List<dynamic>? ?? []).toList();
            wList.add(sampleJson);
            s['workout_samples'] = wList;
          }
          sessions[i] = s;
          break;
        }
      }
      smartWatch['workout_sessions'] = sessions;
    }

    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    _persist();
    notifyListeners();
  }

  /// HR-02A: Atomically appends a batch of heart-rate samples (and optionally updates
  /// top-level latest pulse/SpO2) with ONE single vault persistence write and notification
  /// instead of rewriting storage on every 1-Hz measurement.
  void addHeartRateSamplesBatch(
    List<Map<String, dynamic>> sampleEntries, {
    int? latestPulse,
    int? latestSpo2,
    int maxRetainedSamples = 3600,
  }) {
    if (sampleEntries.isEmpty && latestPulse == null && latestSpo2 == null) return;
    _ensureSmartWatchStructure();
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});
    final List<dynamic> samples = (smartWatch['heart_rate_samples'] as List<dynamic>? ?? []).toList();

    for (final entry in sampleEntries) {
      samples.add(entry);
    }
    if (samples.length > maxRetainedSamples) {
      samples.removeRange(0, samples.length - maxRetainedSamples);
    }
    smartWatch['heart_rate_samples'] = samples;

    final String currentDate = DateTime.now().toIso8601String().split('T')[0];
    final String? activeCycle = activeOnboardingCycleId;
    if (latestPulse != null) {
      smartWatch['pulse'] = <String, dynamic>{
        'value': latestPulse,
        'date': currentDate,
        'unit': 'bpm',
        if (activeCycle != null && activeCycle.isNotEmpty) 'cycle_id': activeCycle,
      };
    }
    if (latestSpo2 != null) {
      smartWatch['spo2'] = <String, dynamic>{
        'value': latestSpo2,
        'date': currentDate,
        'unit': '%',
        if (activeCycle != null && activeCycle.isNotEmpty) 'cycle_id': activeCycle,
      };
    }

    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    if (latestPulse != null || latestSpo2 != null) {
      _mirrorToNotesExport('vitals_smart_watch', smartWatch);
    }
    _persist();
    notifyListeners();
  }

  void recordMissedSamples({
    required String sessionId,
    required DateTime from,
    required DateTime to,
    required int expectedIntervalMinutes,
    required int missedCount,
    String reason = 'time_jump_or_no_signal',
  }) {
    if (missedCount <= 0) return;
    _ensureSmartWatchStructure();
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});
    final List<dynamic> sessions = (smartWatch['workout_sessions'] as List<dynamic>? ?? []).toList();

    for (int i = 0; i < sessions.length; i++) {
      final s = Map<String, dynamic>.from(sessions[i] as Map);
      if (s['session_id'] == sessionId) {
        final missedList = (s['missed_samples'] as List<dynamic>? ?? []).toList();
        missedList.add(<String, dynamic>{
          'from': from.toIso8601String(),
          'to': to.toIso8601String(),
          'expected_interval_minutes': expectedIntervalMinutes,
          'missed_count': missedCount,
          'reason': reason,
        });
        s['missed_samples'] = missedList;
        sessions[i] = s;
        break;
      }
    }

    smartWatch['workout_sessions'] = sessions;
    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    _persist();
    notifyListeners();
  }


  void completeWorkoutSession({
    required String sessionId,
    required DateTime workoutCompletedAt,
    String completionReason = 'manual',
    bool isActivityEndTimeVerified = true,
  }) {
    _ensureSmartWatchStructure();
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});
    final List<dynamic> sessions = (smartWatch['workout_sessions'] as List<dynamic>? ?? []).toList();

    for (int i = 0; i < sessions.length; i++) {
      final s = Map<String, dynamic>.from(sessions[i] as Map);
      if (s['session_id'] == sessionId) {
        s['workout_completed_at'] = workoutCompletedAt.toIso8601String();
        s['status'] = 'recovering';
        s['completion_reason'] = completionReason;
        s['is_activity_end_time_verified'] = isActivityEndTimeVerified;
        sessions[i] = s;
        break;
      }
    }

    smartWatch['workout_sessions'] = sessions;
    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    _persist();
    notifyListeners();
  }


  void recordPhysiologicalEnd({
    required String sessionId,
    required DateTime physiologicalEndTime,
  }) {
    _ensureSmartWatchStructure();
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});
    final List<dynamic> sessions = (smartWatch['workout_sessions'] as List<dynamic>? ?? []).toList();

    for (int i = 0; i < sessions.length; i++) {
      final s = Map<String, dynamic>.from(sessions[i] as Map);
      if (s['session_id'] == sessionId) {
        s['physiological_end_time'] = physiologicalEndTime.toIso8601String();
        sessions[i] = s;
        break;
      }
    }

    smartWatch['workout_sessions'] = sessions;
    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    _persist();
    notifyListeners();
  }


  void finishDataCollection({
    required String sessionId,
    String reason = 'recovery_period_elapsed',
  }) {
    _ensureSmartWatchStructure();
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});
    final List<dynamic> sessions = (smartWatch['workout_sessions'] as List<dynamic>? ?? []).toList();

    for (int i = 0; i < sessions.length; i++) {
      final s = Map<String, dynamic>.from(sessions[i] as Map);
      if (s['session_id'] == sessionId) {
        s['is_data_collection_finished'] = true;
        s['status'] = 'completed';
        s['completion_reason'] = reason;
        sessions[i] = s;
        break;
      }
    }

    smartWatch['workout_sessions'] = sessions;
    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    _persist();
    notifyListeners();
  }


  void saveWorkoutReport({
    required String sessionId,
    Map<String, dynamic>? internalAnalysis,
    Map<String, dynamic>? userWorkoutReport,
    Map<String, dynamic>? athenaHandoff,
  }) {
    _ensureSmartWatchStructure();
    final healthSystems = Map<String, dynamic>.from(_data['health_systems'] ?? <String, dynamic>{});
    final cvs = Map<String, dynamic>.from(healthSystems['cvs'] ?? <String, dynamic>{});
    final markers = Map<String, dynamic>.from(cvs['markers'] ?? <String, dynamic>{});
    final smartWatch = Map<String, dynamic>.from(markers['smart_watch'] ?? <String, dynamic>{});
    final List<dynamic> reports = (smartWatch['workout_analysis_reports'] as List<dynamic>? ?? []).toList();

    final existingCount = reports.where((r) => r is Map && r['session_id'] == sessionId).length;
    final int newVersion = existingCount + 1;

    final reportMap = <String, dynamic>{
      'report_id': 'rep_${sessionId}_v$newVersion',
      'session_id': sessionId,
      'version': newVersion,
      'created_at': DateTime.now().toIso8601String(),
      'internal_analysis': internalAnalysis,
      'user_workout_report': userWorkoutReport,
      'athena_handoff': athenaHandoff,
    };

    reports.add(reportMap);
    smartWatch['workout_analysis_reports'] = reports;

    final List<dynamic> sessions = (smartWatch['workout_sessions'] as List<dynamic>? ?? []).toList();
    for (int i = 0; i < sessions.length; i++) {
      final s = Map<String, dynamic>.from(sessions[i] as Map);
      if (s['session_id'] == sessionId) {
        final sessionReports = (s['reports'] as List<dynamic>? ?? []).toList();
        sessionReports.add(reportMap);
        s['reports'] = sessionReports;
        sessions[i] = s;
        break;
      }
    }
    smartWatch['workout_sessions'] = sessions;

    markers['smart_watch'] = smartWatch;
    cvs['markers'] = markers;
    healthSystems['cvs'] = cvs;
    _data['health_systems'] = healthSystems;

    _persist();
    notifyListeners();
  }


// LABORATORIES
  LabLedgerStateResponse? _cachedLabLedgerState;
  final Map<String, LabLedgerStateResponse> _labLedgerHistoryByCycle = {};

  /// Archives any cached active-cycle lab ledger snapshot belonging to a different cycle
  /// into [_labLedgerHistoryByCycle] and clears only temporary active-cycle lab cache &
  /// stale pending OCR operation. Never deletes historical lab observations.
  void _archiveStaleLabStateForCycle(String targetCycleId) {
    final cleanTarget = targetCycleId.trim();
    if (cleanTarget.isEmpty) return;

    final cached = _cachedLabLedgerState;
    if (cached != null) {
      final cachedCycle = cached.cycleId.trim();
      if (cachedCycle.isNotEmpty && cachedCycle != cleanTarget) {
        if (cached.activeMarkers.isNotEmpty ||
            cached.observationsHistory.isNotEmpty) {
          _labLedgerHistoryByCycle[cachedCycle] = cached;
        }
        _cachedLabLedgerState = null;
        final global = _systemFolders['global'] ??= <String, dynamic>{};
        global.remove('lab_ledger_snapshot');
        global['lab_ledger_history_by_cycle'] = _labLedgerHistoryByCycle.map(
          (k, v) => MapEntry(k, v.toJson()),
        );
      }
    }

    final pending = _pendingLabOcrOperation;
    if (pending != null) {
      final pendingCycle = pending.cycleId?.trim() ?? '';
      if (pendingCycle.isNotEmpty && pendingCycle != cleanTarget) {
        _pendingLabOcrOperation = null;
      }
    }
  }

  /// Authoritative laboratory ledger state snapshot retrieved from the server.
  LabLedgerStateResponse? get cachedLabLedgerState => _cachedLabLedgerState;

  /// Historical laboratory ledger snapshots archived from previous cycles for the active patient.
  Map<String, LabLedgerStateResponse> get labLedgerHistoryByCycle =>
      Map.unmodifiable(_labLedgerHistoryByCycle);

  /// Complete list of laboratory observations across all historical studies in the active cycle.
  List<LabObservationEntry> get labObservationsHistory =>
      _cachedLabLedgerState?.observationsHistory ?? const [];

  /// Complete list of laboratory observations across active and archived previous cycles
  /// for the current patient (deduplicated by observationId).
  List<LabObservationEntry> get allHistoricalLabObservations {
    final result = <LabObservationEntry>[];
    final seenIds = <String>{};
    for (final archived in _labLedgerHistoryByCycle.values) {
      for (final obs in archived.observationsHistory) {
        if (obs.observationId.isEmpty || seenIds.add(obs.observationId)) {
          result.add(obs);
        }
      }
    }
    for (final obs in labObservationsHistory) {
      if (obs.observationId.isEmpty || seenIds.add(obs.observationId)) {
        result.add(obs);
      }
    }
    return result;
  }

  /// Current active laboratory markers from the authoritative ledger.
  Map<String, LabObservationEntry> get activeLabMarkers =>
      _cachedLabLedgerState?.activeMarkers ?? const {};

  /// Updates the local Vault cache of the server-authoritative laboratory ledger state.
  /// Preserves patient isolation, session epoch fencing, and historical lab analyses
  /// across updates and cycle transitions.
  /// Updates shared_labs_shelf with active markers for backward compatibility.
  bool updateLabLedgerSnapshot(
    LabLedgerStateResponse ledgerState, {
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) {
    if (expectedPatientId != null &&
        expectedPatientId.trim().isNotEmpty &&
        _activePatientId != expectedPatientId.trim()) {
      return false;
    }
    if (expectedSessionEpoch != null && _sessionEpoch != expectedSessionEpoch) {
      return false;
    }

    final previous = _cachedLabLedgerState;
    LabLedgerStateResponse effectiveState = ledgerState;

    if (previous != null) {
      final prevCycle = previous.cycleId.trim();
      final nextCycle = ledgerState.cycleId.trim();
      if (prevCycle.isNotEmpty && nextCycle.isNotEmpty && prevCycle != nextCycle) {
        // Archive previous cycle ledger snapshot so historical analyses are never destroyed.
        if (previous.activeMarkers.isNotEmpty || previous.observationsHistory.isNotEmpty) {
          _labLedgerHistoryByCycle[prevCycle] = previous;
        }
      } else if (prevCycle == nextCycle && previous.observationsHistory.isNotEmpty) {
        // Within the same cycle, preserve any prior observations not overwritten by incoming history.
        final mergedHistory = <LabObservationEntry>[];
        final incomingById = <String, LabObservationEntry>{};
        for (final obs in ledgerState.observationsHistory) {
          if (obs.observationId.isNotEmpty) {
            incomingById[obs.observationId] = obs;
          }
        }
        final addedIds = <String>{};
        for (final oldObs in previous.observationsHistory) {
          if (oldObs.observationId.isNotEmpty) {
            final replacement = incomingById[oldObs.observationId];
            mergedHistory.add(replacement ?? oldObs);
            addedIds.add(oldObs.observationId);
          } else {
            mergedHistory.add(oldObs);
          }
        }
        for (final newObs in ledgerState.observationsHistory) {
          if (newObs.observationId.isEmpty || addedIds.add(newObs.observationId)) {
            mergedHistory.add(newObs);
          }
        }
        effectiveState = LabLedgerStateResponse(
          cycleId: ledgerState.cycleId,
          patientId: ledgerState.patientId ?? previous.patientId,
          ledgerVersion: ledgerState.ledgerVersion,
          lastEvaluatedLedgerVersion: ledgerState.lastEvaluatedLedgerVersion,
          hasUnreviewedLabChanges: ledgerState.hasUnreviewedLabChanges,
          evaluationStatus: ledgerState.evaluationStatus,
          evaluationNotice: ledgerState.evaluationNotice,
          hasCriticalFlags: ledgerState.hasCriticalFlags,
          safetyNotice: ledgerState.safetyNotice,
          activeMarkers: ledgerState.activeMarkers,
          observationsHistory: mergedHistory,
          isLabOcrInFlight: ledgerState.isLabOcrInFlight,
          inFlightLabOcrOperationId: ledgerState.inFlightLabOcrOperationId,
          inFlightLabOcrDocumentFingerprint:
              ledgerState.inFlightLabOcrDocumentFingerprint,
          inFlightLabOcrIdempotencyKey: ledgerState.inFlightLabOcrIdempotencyKey,
          labOcrLeaseExpiresAtUtc: ledgerState.labOcrLeaseExpiresAtUtc,
          latestOcrOperationId: ledgerState.latestOcrOperationId,
          latestOcrReportId: ledgerState.latestOcrReportId,
          latestOcrDocumentFingerprint: ledgerState.latestOcrDocumentFingerprint,
          latestOcrOperationSignature: ledgerState.latestOcrOperationSignature,
          latestOcrIdempotencyKey: ledgerState.latestOcrIdempotencyKey,
          latestOcrStatus: ledgerState.latestOcrStatus,
          latestOcrHasPartialErrors: ledgerState.latestOcrHasPartialErrors,
          latestOcrExtractedCount: ledgerState.latestOcrExtractedCount,
          latestOcrConfirmedCount: ledgerState.latestOcrConfirmedCount,
          latestOcrRequiresVerificationCount:
              ledgerState.latestOcrRequiresVerificationCount,
          latestOcrDocumentMetadata: ledgerState.latestOcrDocumentMetadata,
          latestOcrConfirmedMarkers: ledgerState.latestOcrConfirmedMarkers,
          latestOcrUnconfirmedMarkers: ledgerState.latestOcrUnconfirmedMarkers,
          latestOcrMarkers: ledgerState.latestOcrMarkers,
          matchedOcrOperationFound: ledgerState.matchedOcrOperationFound,
          documents: ledgerState.documents,
          categoryCatalog: ledgerState.categoryCatalog,
        );
      }
    }

    _cachedLabLedgerState = effectiveState;

    final sharedLabs = <String, dynamic>{};
    for (final entry in effectiveState.activeMarkers.entries) {
      sharedLabs[entry.key] = entry.value.toJson();
    }
    _systemFolders['global']!['shared_labs_shelf'] = sharedLabs;
    _systemFolders['global']!['lab_ledger_snapshot'] = effectiveState.toJson();
    if (_labLedgerHistoryByCycle.isNotEmpty) {
      _systemFolders['global']!['lab_ledger_history_by_cycle'] =
          _labLedgerHistoryByCycle.map((k, v) => MapEntry(k, v.toJson()));
    }
    _mirrorToNotesExport('shared_labs_shelf', sharedLabs);
    _persist();
    notifyListeners();
    return true;
  }

  /// Safely updates the local Vault cache from a successful [LabVisionIntakeClientResponse]
  /// when fetching the full ledger state fails or is deferred.
  /// Preserves multi-study history by appending new confirmed markers to [labObservationsHistory].
  void updateLabLedgerFromIntakeResponse(LabVisionIntakeClientResponse intake) {
    final existingHistory = labObservationsHistory;
    final activeMap = Map<String, LabObservationEntry>.from(_cachedLabLedgerState?.activeMarkers ?? {});

    final newEntries = <LabObservationEntry>[];
    final nowIso = DateTime.now().toUtc().toIso8601String();
    final String opPrefix = (intake.operationId ?? intake.reportId ?? intake.cycleId)
        .replaceAll(RegExp(r'[^a-zA-Z0-9_-]'), '_');
    for (int idx = 0; idx < intake.confirmedMarkers.length; idx++) {
      final m = intake.confirmedMarkers[idx];
      final entry = LabObservationEntry(
        observationId: 'obs_ocr_${opPrefix}_${m.markerKey}_v${intake.ledgerVersion}_$idx',
        markerKey: m.markerKey,
        displayName: m.originalName,
        value: m.rawValue,
        numericValue: m.numericValue,
        unit: m.unit,
        sampleDate: m.sampleDate,
        referenceRange: m.referenceRange,
        eventType: 'initial',
        isActive: true,
        isCriticalFlag: m.isCriticalFlag,
        isUncertain: m.isUncertain,
        uncertaintyNote: m.uncertaintyNote,
        isRecognitionAmbiguous: m.isRecognitionAmbiguous,
        recordedAt: m.sampleDate ?? nowIso,
        categoryId: m.categoryId,
      );
      activeMap[m.markerKey] = entry;
      newEntries.add(entry);
    }

    final fallbackState = LabLedgerStateResponse(
      cycleId: intake.cycleId,
      patientId: intake.patientId ?? _cachedLabLedgerState?.patientId ?? _activePatientId,
      ledgerVersion: intake.ledgerVersion,
      lastEvaluatedLedgerVersion: _cachedLabLedgerState?.lastEvaluatedLedgerVersion ?? 0,
      hasUnreviewedLabChanges: intake.hasUnreviewedLabChanges,
      evaluationStatus: 'pending',
      evaluationNotice: 'Extracted from OCR intake confirmation',
      hasCriticalFlags: intake.confirmedMarkers.any((m) => m.isCriticalFlag),
      safetyNotice: 'All parameters extracted from intake confirmation',
      activeMarkers: activeMap,
      observationsHistory: [...existingHistory, ...newEntries],
      isLabOcrInFlight: intake.isInFlight,
      latestOcrOperationId: intake.operationId,
      latestOcrReportId: intake.reportId,
      latestOcrDocumentFingerprint: intake.documentFingerprint,
      latestOcrOperationSignature: intake.operationSignature,
      latestOcrIdempotencyKey: intake.idempotencyKey,
      latestOcrStatus: intake.status,
      latestOcrHasPartialErrors: intake.hasPartialErrors,
      latestOcrExtractedCount: intake.extractedCount,
      latestOcrConfirmedCount: intake.confirmedCount,
      latestOcrRequiresVerificationCount: intake.requiresVerificationCount,
      latestOcrDocumentMetadata: intake.documentMetadata,
      latestOcrConfirmedMarkers: intake.confirmedMarkers,
      latestOcrUnconfirmedMarkers: intake.unconfirmedMarkers,
      latestOcrMarkers: intake.markers,
      documents: intake.documents,
      categoryCatalog: _cachedLabLedgerState?.categoryCatalog ??
          LabCategoryDescriptor.canonicalDefaults,
    );

    updateLabLedgerSnapshot(fallbackState);
  }

  void injectParsedLaboratories(Map<String, dynamic> parsedJson) {
    _systemFolders['global']!['shared_labs_shelf'] = parsedJson;
    _mirrorToNotesExport('shared_labs_shelf', parsedJson);
    notifyListeners();
  }

  Map<String, dynamic> getSharedLabs() {
    return Map<String, dynamic>.from(_systemFolders['global']?['shared_labs_shelf'] ?? <String, dynamic>{});
  }

// Distribute data across specific system shelves
  void updateSystemCascadeShelves({
    required String systemKey,
    required Map<String, dynamic> selectedLabs,
    required String generalOutput,
    required String trainingOutput,
  }) {
    if (_systemFolders.containsKey(systemKey)) {
      _systemFolders[systemKey]!['labs'] = selectedLabs;
      _systemFolders[systemKey]!['system_general_shelf'] = generalOutput;
      _systemFolders[systemKey]!['system_training_shelf'] = trainingOutput;

      _mirrorToNotesExport('cascade_system_$systemKey', {
        'labs': selectedLabs,
        'general': generalOutput,
        'training': trainingOutput,
      });

      notifyListeners();
    }
  }

// ==========================================
// MODEL CASCADE (FINAL VAULT LOGIC)
// ==========================================

// Recording Gemini Flash results (Deputy Chief Physician)
  void updateFlashShelves({required String general, required String training}) {
    if (_systemFolders.containsKey('core_cascade')) {
      _systemFolders['core_cascade']!['flash_general_shelf'] = general;
      _systemFolders['core_cascade']!['flash_training_shelf'] = training;

      _mirrorToNotesExport('cascade_flash', {
        'general': general,
        'training': training,
      });

      _persist();
      notifyListeners();
    }
  }
  // Recording Gemini Pro results (Chief Physician)
  void updateProShelves({required String general, required String training}) {
    if (_systemFolders.containsKey('core_cascade')) {
      _systemFolders['core_cascade']!['pro_general_shelf'] = general;
      _systemFolders['core_cascade']!['pro_training_shelf'] = training;
      _mirrorToNotesExport('cascade_pro', {'general': general, 'training': training});
      _persist();
      notifyListeners();
    }
  }

  // Assembly of basic context for the master
  String getAggregatedContextForMaster() {
    final StringBuffer buffer = StringBuffer();
    buffer.writeln("=== ANAMNESIS AND INPUT DATA ===");
    final globalData = getSystemContext('global');
    buffer.writeln(globalData.toString());
    buffer.writeln();
    buffer.writeln("=== VITAL MARKERS (SMART WATCH / LIVE) ===");
    buffer.writeln("Blood pressure: ${systolic ?? '--'}/${diastolic ?? '--'} mmHg");
    buffer.writeln("Heart rate (Pulse): ${pulse ?? '--'} bpm");
    buffer.writeln("Oxygen saturation (SpO2): ${spo2 ?? '--'}%");
    buffer.writeln("ECG status: ${ecgSummary ?? 'Not performed'}");
    buffer.writeln();
    buffer.writeln("=== CONCLUSIONS OF 8 ORGAN SYSTEM AGENTS ===");
    final List<String> systemKeys = ['cvs', 'gi_tract', 'kidneys', 'endocrine', 'immune', 'nervous', 'respiratory', 'musculoskeletal'];
    for (String key in systemKeys) {
      final folder = getSystemContext(key);
      buffer.writeln("--- BLOCK: ${key.toUpperCase()} ---");
      buffer.writeln("Main conclusion: ${folder['system_general_shelf'] ?? 'No data'}");
      buffer.writeln("Training log: ${folder['system_training_shelf'] ?? 'No data'}");
      buffer.writeln();
    }
    return buffer.toString();
  }

  // Assembly of extended context, including Gemini Flash outputs from the vault
  String getAggregatedContextForMasterWithFlash() {
    final StringBuffer buffer = StringBuffer();
    buffer.writeln(getAggregatedContextForMaster());
    final coreCascade = getSystemContext('core_cascade');
    buffer.writeln("=== SYNTHESIS (GEMINI FLASH) ===");
    buffer.writeln("Main conclusion:");
    buffer.writeln(coreCascade['flash_general_shelf'] ?? 'Missing');
    buffer.writeln();
    buffer.writeln("Training output:");
    buffer.writeln(coreCascade['flash_training_shelf'] ?? 'Missing');
    buffer.writeln();
    return buffer.toString();
  }

  // Context for Curator / Pro
  String getCuratorContext() {
    final coreCascade = getSystemContext('core_cascade');
    final StringBuffer buffer = StringBuffer();
    buffer.writeln("=== GUIDELINES AND CLINICAL ROUTE FROM CHIEF PHYSICIAN (PRO) ===");
    buffer.writeln(coreCascade['pro_general_shelf'] ?? 'Route not formed');
    buffer.writeln();
    buffer.writeln("=== DEEP CLINICAL ANALYSIS AND SYNDROMES (PRO TRAINING) ===");
    buffer.writeln(coreCascade['pro_training_shelf'] ?? 'No data available');
    buffer.writeln();
    buffer.writeln("=== PRIMARY SYNTHESIS (FLASH) ===");
    buffer.writeln(coreCascade['flash_general_shelf'] ?? 'No data available');
    buffer.writeln(getAthenaLogsSummaryForPro());
    return buffer.toString();
  }

  String? get lastProGeneralOutput => _systemFolders['core_cascade']?['pro_general_shelf'] as String?;
  String? get lastProTrainingOutput => _systemFolders['core_cascade']?['pro_training_shelf'] as String?;

  // ==========================================
  // CURATOR CHAT METHODS
  // ==========================================

  List<AthenaChatThreadRecord> get athenaChatThreads =>
      List.unmodifiable(_athenaChatThreads);

  String? get selectedAthenaChatId => _selectedAthenaChatId;

  String? get activeWeeklyChatId => _activeWeeklyChatId;

  String? get activeEmergencyChatId => _activeEmergencyChatId;

  bool get weeklyRolloverPending => _weeklyRolloverPending;

  String get weeklyRolloverStatus => _weeklyRolloverStatus;

  AthenaDailyQuotaStatusResponse? get athenaDailyQuotaStatus =>
      _athenaDailyQuotaStatus;

  AthenaChatThreadRecord? getAthenaChatThreadById(String? chatId) {
    final normalized = chatId?.trim();
    if (normalized == null || normalized.isEmpty) return null;
    for (final thread in _athenaChatThreads) {
      if (thread.chatId == normalized) {
        return thread;
      }
    }
    return null;
  }

  bool _doesLegacyHistoryMatchThread(String normalizedChatId) {
    if (_curatorChatHistory.isEmpty) return false;
    final bool allExplicitlyMatch = _curatorChatHistory.every(
      (m) => m['chat_id']?.trim() == normalizedChatId,
    );
    if (allExplicitlyMatch) return true;
    final bool anyHasDifferentChatId = _curatorChatHistory.any((m) {
      final cid = m['chat_id']?.trim();
      return cid != null && cid.isNotEmpty && cid != normalizedChatId;
    });
    if (anyHasDifferentChatId) return false;
    // Legacy un-tagged messages (no chat_id) can only match when per-thread map is empty
    // and normalizedChatId is the initial/default active weekly thread.
    return _curatorChatHistoryByThreadId.isEmpty &&
        (_selectedAthenaChatId == null ||
            _selectedAthenaChatId == normalizedChatId ||
            _activeWeeklyChatId == normalizedChatId);
  }

  void setSelectedAthenaChatId(
    String? chatId, {
    String? expectedPatientId,
  }) {
    if (expectedPatientId != null &&
        expectedPatientId.trim().isNotEmpty &&
        _activePatientId != null &&
        _activePatientId != expectedPatientId.trim()) {
      return;
    }
    final normalized =
        (chatId != null && chatId.trim().isNotEmpty) ? chatId.trim() : null;
    final prevSelected = _selectedAthenaChatId;
    if (prevSelected != null &&
        prevSelected.isNotEmpty &&
        prevSelected != normalized &&
        !_curatorChatHistoryByThreadId.containsKey(prevSelected) &&
        _curatorChatHistory.isNotEmpty &&
        _doesLegacyHistoryMatchThread(prevSelected)) {
      _curatorChatHistoryByThreadId[prevSelected] = _curatorChatHistory
          .map((m) => Map<String, String>.from(m))
          .toList();
    }

    _selectedAthenaChatId = normalized;
    if (normalized != null) {
      if (_curatorChatHistoryByThreadId.containsKey(normalized)) {
        _curatorChatHistory
          ..clear()
          ..addAll(
            _curatorChatHistoryByThreadId[normalized]!
                .map((m) => Map<String, String>.from(m)),
          );
      } else if (!_doesLegacyHistoryMatchThread(normalized)) {
        _curatorChatHistory.clear();
      }
    }
    _persist();
    notifyListeners();
  }

  void updateAthenaDailyQuotaStatus(
    AthenaDailyQuotaStatusResponse quotaStatus, {
    String? expectedPatientId,
  }) {
    if (expectedPatientId != null &&
        expectedPatientId.trim().isNotEmpty &&
        _activePatientId != null &&
        _activePatientId != expectedPatientId.trim()) {
      return;
    }
    _athenaDailyQuotaStatus = quotaStatus;
    _persist();
    notifyListeners();
  }

  void syncAthenaChatThreads({
    required List<AthenaChatThreadRecord> threads,
    String? cycleId,
    String? activeWeeklyChatId,
    String? activeEmergencyChatId,
    bool? weeklyRolloverPending,
    String? weeklyRolloverStatus,
    AthenaDailyQuotaStatusResponse? quotaStatus,
    String? selectedChatId,
    String? expectedPatientId,
  }) {
    if (expectedPatientId != null &&
        expectedPatientId.trim().isNotEmpty &&
        _activePatientId != null &&
        _activePatientId != expectedPatientId.trim()) {
      debugPrint(
        '[VaultService] Patient attribution mismatch when syncing Athena chat threads. Discarding.',
      );
      return;
    }
    final String? incomingCycleId =
        (cycleId != null && cycleId.trim().isNotEmpty)
            ? cycleId.trim()
            : (threads.isNotEmpty && threads.first.cycleId.trim().isNotEmpty
                ? threads.first.cycleId.trim()
                : (quotaStatus != null && quotaStatus.cycleId.trim().isNotEmpty
                    ? quotaStatus.cycleId.trim()
                    : null));

    if (incomingCycleId != null &&
        _athenaChatThreads.isNotEmpty &&
        _athenaChatThreads.first.cycleId.trim().isNotEmpty &&
        _athenaChatThreads.first.cycleId.trim() != incomingCycleId) {
      _curatorChatHistory.clear();
      _curatorChatHistoryByThreadId.clear();
      _athenaChatThreads.clear();
      _selectedAthenaChatId = null;
      _activeWeeklyChatId = null;
      _activeEmergencyChatId = null;
    }

    if (threads.isNotEmpty) {
      _athenaChatThreads
        ..clear()
        ..addAll(threads);
    }
    if (activeWeeklyChatId != null && activeWeeklyChatId.trim().isNotEmpty) {
      _activeWeeklyChatId = activeWeeklyChatId.trim();
    }
    if (activeEmergencyChatId != null) {
      _activeEmergencyChatId = activeEmergencyChatId.trim().isNotEmpty
          ? activeEmergencyChatId.trim()
          : null;
    }
    if (weeklyRolloverPending != null) {
      _weeklyRolloverPending = weeklyRolloverPending;
    }
    if (weeklyRolloverStatus != null && weeklyRolloverStatus.trim().isNotEmpty) {
      _weeklyRolloverStatus = weeklyRolloverStatus.trim();
    }
    if (quotaStatus != null) {
      _athenaDailyQuotaStatus = quotaStatus;
    }
    if (selectedChatId != null && selectedChatId.trim().isNotEmpty) {
      final target = selectedChatId.trim();
      final bool isForeignThread = _athenaChatThreads.isNotEmpty &&
          _athenaChatThreads.every((t) => t.chatId != target);
      if (!isForeignThread) {
        _selectedAthenaChatId = target;
      } else if (_activeWeeklyChatId != null) {
        _selectedAthenaChatId = _activeWeeklyChatId;
      }
    } else if (_selectedAthenaChatId != null &&
        _athenaChatThreads.isNotEmpty &&
        _athenaChatThreads.every((t) => t.chatId != _selectedAthenaChatId)) {
      _selectedAthenaChatId =
          _activeWeeklyChatId ?? _athenaChatThreads.first.chatId;
    } else if (_selectedAthenaChatId == null && _activeWeeklyChatId != null) {
      _selectedAthenaChatId = _activeWeeklyChatId;
    }
    _persist();
    notifyListeners();
  }

  List<Map<String, String>> getCuratorChatHistory({String? chatId}) {
    final normalizedChatId =
        (chatId != null && chatId.trim().isNotEmpty) ? chatId.trim() : null;
    if (normalizedChatId != null) {
      final threadList = _curatorChatHistoryByThreadId[normalizedChatId];
      if (threadList != null) {
        return List.unmodifiable(threadList);
      }
      if (_doesLegacyHistoryMatchThread(normalizedChatId)) {
        return List.unmodifiable(_curatorChatHistory);
      }
      return const <Map<String, String>>[];
    }
    if (_selectedAthenaChatId != null &&
        _curatorChatHistoryByThreadId.containsKey(_selectedAthenaChatId!)) {
      return List.unmodifiable(
        _curatorChatHistoryByThreadId[_selectedAthenaChatId!]!,
      );
    }
    return List.unmodifiable(_curatorChatHistory);
  }

  /// Active pending Athena Chat message for the currently attributed patient and cycle,
  /// or `null` if none exists, belongs to another patient/cycle, or its local text
  /// reference is no longer present in the active cycle's encrypted chat history.
  PendingAthenaChatMessage? get pendingAthenaChatMessage =>
      getPendingAthenaChatMessageForCycle(
        expectedPatientId: _activePatientId,
        cycleId: _consiliumCycleId,
      );

  /// Resolves the active pending Athena Chat message scoped strictly to
  /// [expectedPatientId], [cycleId], and optional [chatId]. Never leaks messages across patients, cycles, or threads.
  PendingAthenaChatMessage? getPendingAthenaChatMessageForCycle({
    String? expectedPatientId,
    String? cycleId,
    String? chatId,
  }) {
    final pending = _pendingAthenaChatMessage;
    if (pending == null) return null;

    final activePatient = _activePatientId?.trim();
    if (activePatient == null ||
        activePatient.isEmpty ||
        pending.patientId != activePatient) {
      return null;
    }
    if (expectedPatientId != null &&
        expectedPatientId.trim().isNotEmpty &&
        pending.patientId != expectedPatientId.trim()) {
      return null;
    }

    final pendingCycle = pending.cycleId?.trim();
    final targetCycle = (cycleId != null && cycleId.trim().isNotEmpty)
        ? cycleId.trim()
        : _consiliumCycleId?.trim();
    if (pendingCycle != null &&
        pendingCycle.isNotEmpty &&
        targetCycle != null &&
        targetCycle.isNotEmpty &&
        pendingCycle != targetCycle) {
      return null;
    }

    final pendingChatId = pending.chatId?.trim();
    final targetChatId =
        (chatId != null && chatId.trim().isNotEmpty) ? chatId.trim() : null;
    if (pendingChatId != null &&
        pendingChatId.isNotEmpty &&
        targetChatId != null &&
        targetChatId.isNotEmpty &&
        pendingChatId != targetChatId) {
      return null;
    }

    // Verify the referenced message text still exists in this cycle's encrypted history
    // (automatically isolates archived Cycle 1 messages when Neo Cycle 2 starts).
    final linkedText = resolvePendingAthenaMessageText(pending);
    if (linkedText == null || linkedText.trim().isEmpty) {
      return null;
    }

    return pending;
  }

  /// Resolves the original user message text for [pending] from the encrypted
  /// `_curatorChatHistory` or per-thread history by stable [PendingAthenaChatMessage.clientMessageId].
  String? resolvePendingAthenaMessageText(PendingAthenaChatMessage pending) {
    for (int i = _curatorChatHistory.length - 1; i >= 0; i--) {
      final msg = _curatorChatHistory[i];
      if (msg['client_message_id'] == pending.clientMessageId) {
        return msg['text'];
      }
    }
    final pendingChatId = pending.chatId?.trim();
    if (pendingChatId != null && pendingChatId.isNotEmpty) {
      final threadList = _curatorChatHistoryByThreadId[pendingChatId];
      if (threadList != null) {
        for (int i = threadList.length - 1; i >= 0; i--) {
          final msg = threadList[i];
          if (msg['client_message_id'] == pending.clientMessageId) {
            return msg['text'];
          }
        }
      }
    }
    for (final threadList in _curatorChatHistoryByThreadId.values) {
      for (int i = threadList.length - 1; i >= 0; i--) {
        final msg = threadList[i];
        if (msg['client_message_id'] == pending.clientMessageId) {
          return msg['text'];
        }
      }
    }
    return null;
  }

  /// Atomically creates and persists a new pending Athena Chat message operation
  /// inside the encrypted patient Vault BEFORE the HTTP turn is dispatched.
  /// Always mints a fresh [clientMessageId] and [idempotencyKey] per new logical
  /// user message so two intentionally identical user messages remain independent.
  Future<PendingAthenaChatMessage?> beginPendingAthenaChatMessage({
    required String patientId,
    String? cycleId,
    String? chatId,
    String? episodeId,
    required String text,
    String? idempotencyKey,
    String? clientMessageId,
  }) async {
    if (_isDisposed) return null;
    final cleanPatientId = patientId.trim();
    final cleanText = text.trim();
    if (cleanPatientId.isEmpty || cleanText.isEmpty) return null;
    if (_activePatientId != null && _activePatientId != cleanPatientId) {
      debugPrint(
        '[VaultService] Patient attribution mismatch when starting pending Athena chat message. Discarding.',
      );
      return null;
    }

    final int capturedEpoch = _sessionEpoch;
    final String? resolvedCycle =
        (cycleId != null && cycleId.trim().isNotEmpty)
            ? cycleId.trim()
            : (_consiliumCycleId != null && _consiliumCycleId!.trim().isNotEmpty
                ? _consiliumCycleId!.trim()
                : null);
    final String? resolvedChatId =
        (chatId != null && chatId.trim().isNotEmpty)
            ? chatId.trim()
            : (_selectedAthenaChatId != null &&
                    _selectedAthenaChatId!.trim().isNotEmpty
                ? _selectedAthenaChatId!.trim()
                : null);
    final String? resolvedEpisodeId =
        (episodeId != null && episodeId.trim().isNotEmpty)
            ? episodeId.trim()
            : null;

    final String msgId =
        (clientMessageId != null && clientMessageId.trim().isNotEmpty)
            ? clientMessageId.trim()
            : 'cmsg_${AthenaChatRequest.generateUuidV4()}';
    final String idemKey =
        (idempotencyKey != null && idempotencyKey.trim().isNotEmpty)
            ? idempotencyKey.trim()
            : AthenaChatRequest.generateUuidV4();
    final String nowIso = DateTime.now().toUtc().toIso8601String();

    final pending = PendingAthenaChatMessage(
      patientId: cleanPatientId,
      cycleId: resolvedCycle,
      chatId: resolvedChatId,
      episodeId: resolvedEpisodeId,
      clientMessageId: msgId,
      idempotencyKey: idemKey,
      createdAtUtc: nowIso,
      updatedAtUtc: nowIso,
      state: 'sending',
      retryCount: 0,
    );

    final pendingBubble = <String, String>{
      'sender': 'user',
      'text': cleanText,
      'client_message_id': msgId,
      'delivery_status': 'pending',
      'chat_id': ?resolvedChatId,
      'episode_id': ?resolvedEpisodeId,
    };
    if (resolvedChatId != null) {
      final threadList = _curatorChatHistoryByThreadId.putIfAbsent(
        resolvedChatId,
        () => <Map<String, String>>[],
      );
      threadList.add(Map<String, String>.from(pendingBubble));
    }
    if (resolvedChatId == null ||
        _selectedAthenaChatId == null ||
        resolvedChatId == _selectedAthenaChatId) {
      _curatorChatHistory.add(Map<String, String>.from(pendingBubble));
    }
    _pendingAthenaChatMessage = pending;

    if (_isDisposed || _sessionEpoch != capturedEpoch) {
      return null;
    }

    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          (_activePatientId != null && _activePatientId != cleanPatientId)) {
        return null;
      }
      notifyListeners();
      return pending;
    } catch (e) {
      debugPrint('[VaultService] Failed to persist pending Athena chat message: $e');
      notifyListeners();
      return pending;
    }
  }

  /// Updates the persisted lifecycle state (e.g. `sending`, `timeout_uncertain`,
  /// `retry_ready`, `blocked_forbidden`) of an active pending Athena Chat message
  /// without mutating its `clientMessageId` or `idempotencyKey`.
  Future<bool> updatePendingAthenaChatMessageState({
    required String clientMessageId,
    required String expectedPatientId,
    required String state,
    String? lastError,
    bool clearLastError = false,
    String? cycleId,
    String? chatId,
    String? episodeId,
    bool incrementRetryCount = false,
  }) async {
    if (_isDisposed) return false;
    final cleanPatientId = expectedPatientId.trim();
    if (_activePatientId != null && _activePatientId != cleanPatientId) {
      return false;
    }
    final current = _pendingAthenaChatMessage;
    if (current == null ||
        current.clientMessageId != clientMessageId ||
        current.patientId != cleanPatientId) {
      return false;
    }

    final int capturedEpoch = _sessionEpoch;
    final String? effectiveCycle =
        (current.cycleId == null || current.cycleId!.isEmpty) &&
                cycleId != null &&
                cycleId.trim().isNotEmpty
            ? cycleId.trim()
            : current.cycleId;
    final String? effectiveChatId =
        (current.chatId == null || current.chatId!.isEmpty) &&
                chatId != null &&
                chatId.trim().isNotEmpty
            ? chatId.trim()
            : current.chatId;
    final String? effectiveEpisodeId =
        (current.episodeId == null || current.episodeId!.isEmpty) &&
                episodeId != null &&
                episodeId.trim().isNotEmpty
            ? episodeId.trim()
            : current.episodeId;

    _pendingAthenaChatMessage = current.copyWith(
      cycleId: effectiveCycle,
      chatId: effectiveChatId,
      episodeId: effectiveEpisodeId,
      state: state,
      lastError: lastError,
      clearLastError: clearLastError,
      updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
      retryCount: incrementRetryCount ? current.retryCount + 1 : current.retryCount,
    );

    if (_isDisposed || _sessionEpoch != capturedEpoch) {
      return false;
    }

    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          (_activePatientId != null && _activePatientId != cleanPatientId)) {
        return false;
      }
      notifyListeners();
      return true;
    } catch (e) {
      debugPrint('[VaultService] Failed to persist pending Athena chat state: $e');
      notifyListeners();
      return false;
    }
  }

  void _applyCompletedTurnToMessageList(
    List<Map<String, String>> targetList, {
    required String clientMessageId,
    required String replyText,
    String? serverMessageId,
    String? chatId,
    String? episodeId,
  }) {
    final int pendingIdx =
        targetList.lastIndexWhere((m) => m['client_message_id'] == clientMessageId);

    if (pendingIdx >= 0) {
      final pendingText = targetList[pendingIdx]['text'] ?? '';

      // If GET /history already synced [user(pendingText), curator(replyText)] right before
      // our re-attached pending bubble (e.g. server committed before timeout, then user tapped RETRY
      // and received an idempotent replay), remove the temporary pending bubble instead of duplicating.
      final bool alreadySyncedFromServerHistory =
          pendingIdx >= 2 &&
          targetList[pendingIdx - 2]['sender'] == 'user' &&
          targetList[pendingIdx - 2]['text'] == pendingText &&
          targetList[pendingIdx - 1]['sender'] == 'curator' &&
          targetList[pendingIdx - 1]['text'] == replyText;

      if (alreadySyncedFromServerHistory) {
        targetList.removeAt(pendingIdx);
      } else {
        final updatedUser = Map<String, String>.from(targetList[pendingIdx]);
        updatedUser['delivery_status'] = 'sent';
        if (chatId != null && chatId.trim().isNotEmpty) {
          updatedUser['chat_id'] = chatId.trim();
        }
        targetList[pendingIdx] = updatedUser;
        targetList.add({
          'sender': 'curator',
          'text': replyText,
          if (serverMessageId != null && serverMessageId.trim().isNotEmpty)
            'message_id': serverMessageId.trim(),
          if (chatId != null && chatId.trim().isNotEmpty)
            'chat_id': chatId.trim(),
          if (episodeId != null && episodeId.trim().isNotEmpty)
            'episode_id': episodeId.trim(),
        });
      }
    } else {
      targetList.add({
        'sender': 'curator',
        'text': replyText,
        if (serverMessageId != null && serverMessageId.trim().isNotEmpty)
          'message_id': serverMessageId.trim(),
        if (chatId != null && chatId.trim().isNotEmpty)
          'chat_id': chatId.trim(),
        if (episodeId != null && episodeId.trim().isNotEmpty)
          'episode_id': episodeId.trim(),
      });
    }
  }

  /// Finalizes a confirmed Athena Chat turn ONLY after server confirmation (HTTP 200)
  /// and durable local persistence. Deduplicates cleanly if server history already
  /// contained the committed turn before an idempotent retry replay.
  Future<bool> completePendingAthenaChatMessage({
    required String clientMessageId,
    required String expectedPatientId,
    required String replyText,
    String? serverMessageId,
    String? cycleId,
    String? chatId,
    String? episodeId,
    int? lastPromptTimeMs,
  }) async {
    if (_isDisposed) return false;
    final cleanPatientId = expectedPatientId.trim();
    if (_activePatientId != null && _activePatientId != cleanPatientId) {
      debugPrint(
        '[VaultService] Patient attribution mismatch completing pending Athena chat message. Discarding.',
      );
      return false;
    }

    final current = _pendingAthenaChatMessage;
    if (current == null ||
        current.clientMessageId != clientMessageId ||
        current.patientId != cleanPatientId) {
      return false;
    }

    final String? targetCycle = cycleId?.trim();
    if (current.cycleId != null &&
        current.cycleId!.isNotEmpty &&
        targetCycle != null &&
        targetCycle.isNotEmpty &&
        current.cycleId != targetCycle) {
      debugPrint(
        '[VaultService] Cycle mismatch completing pending Athena chat message (${current.cycleId} vs $targetCycle). Discarding.',
      );
      return false;
    }

    final int capturedEpoch = _sessionEpoch;
    final String? resolvedChatId =
        (chatId != null && chatId.trim().isNotEmpty)
            ? chatId.trim()
            : current.chatId;
    final String? resolvedEpisodeId =
        (episodeId != null && episodeId.trim().isNotEmpty)
            ? episodeId.trim()
            : current.episodeId;

    if (resolvedChatId != null && resolvedChatId.isNotEmpty) {
      final threadList = _curatorChatHistoryByThreadId.putIfAbsent(
        resolvedChatId,
        () => <Map<String, String>>[],
      );
      _applyCompletedTurnToMessageList(
        threadList,
        clientMessageId: clientMessageId,
        replyText: replyText,
        serverMessageId: serverMessageId,
        chatId: resolvedChatId,
        episodeId: resolvedEpisodeId,
      );
    }

    if (resolvedChatId == null ||
        _selectedAthenaChatId == null ||
        resolvedChatId == _selectedAthenaChatId) {
      if (resolvedChatId != null &&
          _curatorChatHistoryByThreadId.containsKey(resolvedChatId)) {
        _curatorChatHistory
          ..clear()
          ..addAll(
            _curatorChatHistoryByThreadId[resolvedChatId]!
                .map((m) => Map<String, String>.from(m)),
          );
      } else {
        _applyCompletedTurnToMessageList(
          _curatorChatHistory,
          clientMessageId: clientMessageId,
          replyText: replyText,
          serverMessageId: serverMessageId,
          chatId: resolvedChatId,
          episodeId: resolvedEpisodeId,
        );
      }
    }

    if (lastPromptTimeMs != null) {
      _systemFolders['global'] ??= <String, dynamic>{};
      _systemFolders['global']!['athena_last_prompt_time'] = lastPromptTimeMs;
    }

    // Clear pending state ONLY alongside confirmed history update and persistence
    _pendingAthenaChatMessage = null;

    if (_isDisposed ||
        _sessionEpoch != capturedEpoch ||
        (_activePatientId != null && _activePatientId != cleanPatientId)) {
      return false;
    }

    try {
      await _persist();
      if (_isDisposed ||
          _sessionEpoch != capturedEpoch ||
          (_activePatientId != null && _activePatientId != cleanPatientId)) {
        return false;
      }
      if (_activePatientId != null) {
        await flushPendingWrites(patientId: _activePatientId);
        if (_isDisposed ||
            _sessionEpoch != capturedEpoch ||
            _activePatientId != cleanPatientId) {
          return false;
        }
      }
      notifyListeners();
      return true;
    } catch (e) {
      debugPrint('[VaultService] Failed to securely persist completed Athena chat turn: $e');
      // Restore pending state on storage failure so operation is not lost
      _pendingAthenaChatMessage = current;
      notifyListeners();
      return false;
    }
  }

  /// Discards an unaccepted pending Athena Chat message (for example when the server
  /// rejects a message with `409 athena_chat_archived_read_only` or `quota_exceeded == true`).
  Future<bool> discardPendingAthenaChatMessage({
    required String clientMessageId,
    required String expectedPatientId,
    String? chatId,
  }) async {
    if (_isDisposed) return false;
    final cleanPatientId = expectedPatientId.trim();
    if (_activePatientId != null && _activePatientId != cleanPatientId) {
      return false;
    }
    final current = _pendingAthenaChatMessage;
    final String? resolvedChatId =
        (chatId != null && chatId.trim().isNotEmpty)
            ? chatId.trim()
            : current?.chatId;

    _curatorChatHistory.removeWhere(
      (m) => m['client_message_id'] == clientMessageId,
    );
    if (resolvedChatId != null && resolvedChatId.isNotEmpty) {
      _curatorChatHistoryByThreadId[resolvedChatId]?.removeWhere(
        (m) => m['client_message_id'] == clientMessageId,
      );
    }
    for (final list in _curatorChatHistoryByThreadId.values) {
      list.removeWhere((m) => m['client_message_id'] == clientMessageId);
    }
    if (current != null && current.clientMessageId == clientMessageId) {
      _pendingAthenaChatMessage = null;
    }
    await _persist();
    notifyListeners();
    return true;
  }

  void saveCuratorChatMessage(
    Map<String, String> message, {
    String? chatId,
  }) {
    final normalizedChatId =
        (chatId != null && chatId.trim().isNotEmpty)
            ? chatId.trim()
            : (message['chat_id']?.trim().isNotEmpty == true
                ? message['chat_id']!.trim()
                : _selectedAthenaChatId);
    final taggedMessage = <String, String>{
      ...message,
      'chat_id': ?normalizedChatId,
    };
    if (normalizedChatId != null && normalizedChatId.isNotEmpty) {
      final threadList = _curatorChatHistoryByThreadId.putIfAbsent(
        normalizedChatId,
        () => <Map<String, String>>[],
      );
      threadList.add(Map<String, String>.from(taggedMessage));
    }
    if (normalizedChatId == null ||
        _selectedAthenaChatId == null ||
        normalizedChatId == _selectedAthenaChatId) {
      _curatorChatHistory.add(Map<String, String>.from(taggedMessage));
    }
    _persist();
    notifyListeners();
  }

  /// Synchronizes sanitized curator chat history from server for active patient.
  /// Strictly checks [expectedPatientId] against active patient attribution to prevent cross-patient contamination.
  /// Preserves local history if incoming history is empty or if patient attribution does not match.
  /// Preserves any active cycle-matched pending user message without guessing completion from similar text.
  bool syncCuratorChatHistory(
    List<Map<String, String>> history, {
    String? cycleId,
    String? chatId,
    String? expectedPatientId,
  }) {
    if (expectedPatientId != null && _activePatientId != expectedPatientId) {
      debugPrint('[VaultService] Patient attribution mismatch when syncing curator chat history. Discarding.');
      return false;
    }
    final normalizedChatId =
        (chatId != null && chatId.trim().isNotEmpty) ? chatId.trim() : null;
    final List<Map<String, String>> existingThreadHistory =
        normalizedChatId != null
            ? (_curatorChatHistoryByThreadId[normalizedChatId] ??
                (_doesLegacyHistoryMatchThread(normalizedChatId)
                    ? _curatorChatHistory
                    : const <Map<String, String>>[]))
            : _curatorChatHistory;

    // If incoming history is empty, only preserve local history if it belongs to the same cycle and thread
    if (history.isEmpty && existingThreadHistory.isNotEmpty) {
      final isSameCycle = cycleId == null || _consiliumCycleId == null || cycleId == _consiliumCycleId;
      if (isSameCycle) {
        debugPrint('[VaultService] Incoming history is empty while local vault has history. Preserving local history.');
        return false;
      }
    }

    // Preserve active pending user message entry for this patient, cycle, & thread so GET /history
    // never silently drops an unconfirmed local pending operation.
    Map<String, String>? preservedPendingBubble;
    final activePending = getPendingAthenaChatMessageForCycle(
      expectedPatientId: expectedPatientId ?? _activePatientId,
      cycleId: cycleId,
      chatId: normalizedChatId,
    );
    if (activePending != null) {
      final idx = existingThreadHistory.lastIndexWhere(
        (m) => m['client_message_id'] == activePending.clientMessageId,
      );
      if (idx >= 0) {
        preservedPendingBubble = Map<String, String>.from(existingThreadHistory[idx]);
        preservedPendingBubble['delivery_status'] = 'pending';
      } else {
        final fallbackIdx = _curatorChatHistory.lastIndexWhere(
          (m) => m['client_message_id'] == activePending.clientMessageId,
        );
        if (fallbackIdx >= 0) {
          preservedPendingBubble =
              Map<String, String>.from(_curatorChatHistory[fallbackIdx]);
          preservedPendingBubble['delivery_status'] = 'pending';
        }
      }
    }

    final merged = <Map<String, String>>[
      for (final item in history)
        <String, String>{
          ...item,
          if (normalizedChatId != null &&
              (item['chat_id'] == null || item['chat_id']!.trim().isEmpty))
            'chat_id': normalizedChatId,
        },
      ?preservedPendingBubble,
    ];

    if (normalizedChatId != null) {
      _curatorChatHistoryByThreadId[normalizedChatId] =
          merged.map((m) => Map<String, String>.from(m)).toList();
    }
    if (normalizedChatId == null ||
        _selectedAthenaChatId == null ||
        normalizedChatId == _selectedAthenaChatId) {
      _curatorChatHistory
        ..clear()
        ..addAll(merged.map((m) => Map<String, String>.from(m)));
    }
    _persist();
    notifyListeners();
    return true;
  }

  // ==========================================
  // STORAGE FOR ATHENA'S HIDDEN CLINICAL REPORTS
  // ==========================================
  final List<Map<String, dynamic>> _athenaClinicalLogs = [];

  List<Map<String, dynamic>> getAthenaClinicalLogs() {
    return List.unmodifiable(_athenaClinicalLogs);
  }

  String getAthenaLogsSummaryForPro() {
    if (_athenaClinicalLogs.isEmpty) {
      return "Athena's hidden clinical logs are missing.";
    }
    final buffer = StringBuffer();
    buffer.writeln("=== CURATOR CLINICAL OBSERVATION DIARY (ATHENA LOGS) ===");
    for (var log in _athenaClinicalLogs) {
      buffer.writeln("⏱ Timestamp: ${log['timestamp']}");
      buffer.writeln("📊 Status: ${log['status']}");
      buffer.writeln("🚩 Symptoms: ${(log['symptoms_mentioned'] as List?)?.join(', ') ?? 'None'}");
      buffer.writeln("⚠️ Red Flags: ${log['red_flags']}");
      buffer.writeln("📝 Summary for Chief Physician: ${log['summary_for_master']}");
      buffer.writeln("--------------------------------------------------");
    }
    return buffer.toString();
  }

  void saveAthenaClinicalReport(Map<String, dynamic> reportJson) {
    reportJson['timestamp'] = DateTime.now().toIso8601String();
    _athenaClinicalLogs.add(reportJson);
    if (_systemFolders['global'] == null) {
      _systemFolders['global'] = {};
    }
    _systemFolders['global']!['latest_clinical_report'] = reportJson;
    _mirrorToNotesExport('athena_daily_report', reportJson);
    _persist();
    notifyListeners();
  }

  // 🗑️ Absolute reset of all device data and memory
  Future<void> resetVault({bool keepWorkoutHistory = true}) async {
    final String? currentPatientId = _activePatientId;
    final int currentEpoch = _sessionEpoch;

    List<dynamic> preservedWorkoutSessions = [];
    List<dynamic> preservedHeartRateSamples = [];
    Map<String, dynamic> preservedWorkoutContext = {};
    List<dynamic> preservedWorkoutReports = [];

    if (keepWorkoutHistory) {
      _ensureSmartWatchStructure();
      final sw = _smartWatchData;
      preservedWorkoutSessions = (sw['workout_sessions'] as List<dynamic>? ?? []).toList();
      preservedHeartRateSamples = (sw['heart_rate_samples'] as List<dynamic>? ?? []).toList();
      preservedWorkoutContext = Map<String, dynamic>.from(sw['workout_context'] as Map<String, dynamic>? ?? {});
      preservedWorkoutReports = (sw['workout_analysis_reports'] as List<dynamic>? ?? []).toList();
    }

    // 1. Immediately wipe all sensitive clinical memory data synchronously
    _clearSensitiveMemoryData();

    // 2. Restore workout data if explicitly requested by contract
    if (keepWorkoutHistory) {
      _ensureSmartWatchStructure();
      final sw = _smartWatchData;
      sw['workout_sessions'] = preservedWorkoutSessions;
      sw['heart_rate_samples'] = preservedHeartRateSamples;
      sw['workout_context'] = preservedWorkoutContext;
      sw['workout_analysis_reports'] = preservedWorkoutReports;
    }

    if (_systemFolders['global'] == null) {
      _systemFolders['global'] = <String, dynamic>{};
    }
    _systemFolders['global']!['athena_sprint_day'] = 1;

    // 3. Clear persistent storage under sequential queue
    if (currentPatientId != null) {
      final key = VaultStorageService.derivePatientStorageKey(currentPatientId);
      final clearSeq = ++_writeSequence;
      await _enqueueWrite(
        storageKey: key,
        writeSeq: clearSeq,
        patientId: currentPatientId,
        epoch: currentEpoch,
        writeAction: () => _storage.clearPatientVault(key),
        errorContext: 'clear patient vault ($currentPatientId)',
      );
    } else {
      final clearSeq = ++_writeSequence;
      await Future.wait([
        _enqueueWrite(
          storageKey: VaultStorageService.guestDraftStorageKey,
          writeSeq: clearSeq,
          patientId: null,
          epoch: currentEpoch,
          writeAction: () => _storage.clearGuestDraft(),
          errorContext: 'clear guest draft',
        ),
        _enqueueWrite(
          storageKey: VaultStorageService.unauthenticatedStorageKey,
          writeSeq: clearSeq,
          patientId: null,
          epoch: currentEpoch,
          writeAction: () => _storage.clearUnauthenticatedVault(),
          errorContext: 'clear unauthenticated vault',
        ),
      ]);
    }

    // 4. Epoch & patient isolation check: abort if patient changed or session disposed
    if (_isDisposed || _sessionEpoch != currentEpoch || _activePatientId != currentPatientId) {
      return;
    }

    // 5. Persist clean default snapshot (with preserved workouts if kept)
    await _persist();

    if (_isDisposed || _sessionEpoch != currentEpoch || _activePatientId != currentPatientId) {
      return;
    }

    notifyListeners();
  }

  // ==========================================
  // METHODS FOR ATHENA'S DAILY TRIGGER
  // ==========================================

  int? getAthenaLastPromptTime() {
    return _systemFolders['global']?['athena_last_prompt_time'] as int?;
  }

  void updateAthenaLastPromptTime(int timestamp) {
    if (_systemFolders['global'] == null) {
      _systemFolders['global'] = {};
    }
    _systemFolders['global']!['athena_last_prompt_time'] = timestamp;
    _persist();
    notifyListeners();
  }

  void setUnreadAthenaMessage(bool value) {
    final changed = _hasLocalUnreadAthenaMessage != value;
    _hasLocalUnreadAthenaMessage = value;
    if (changed) {
      _persist();
    }
    notifyListeners();
  }

  /// Clears only the local (non-server-tracked) unread Athena flag, strictly
  /// respecting patientId/sessionEpoch fencing and never erasing pending
  /// server routine-question or general curator unread states.
  void clearLocalUnreadAthenaMessage({
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) {
    if (expectedSessionEpoch != null && _sessionEpoch != expectedSessionEpoch) {
      return;
    }
    if (expectedPatientId != null && expectedPatientId.trim().isNotEmpty) {
      final activePat = _activePatientId?.trim();
      if (activePat != null &&
          activePat.isNotEmpty &&
          activePat != expectedPatientId.trim()) {
        return;
      }
    }
    if (_hasLocalUnreadAthenaMessage) {
      _hasLocalUnreadAthenaMessage = false;
      _persist();
      notifyListeners();
    }
  }

  /// C3-C2 / C3-C2.2: Reconciles server routine-question status from
  /// `GET /api/v1/client/cascade/status` against the encrypted per-patient,
  /// per-cycle `seenRoutineQuestionId` marker.
  ///
  /// Strictly separates `unread` from `unanswered`, preserves unrelated unread
  /// sources (`_hasUnreadCuratorMessage`, `_hasLocalUnreadAthenaMessage`), and
  /// rejects stale status responses carrying older already-seen question IDs.
  bool reconcileServerRoutineQuestionUnread({
    required String cycleId,
    required bool hasUnansweredRoutineQuestion,
    required String? activeRoutineQuestionId,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) {
    final normalizedCycle = cycleId.trim();
    if (normalizedCycle.isEmpty) return false;

    if (expectedSessionEpoch != null && _sessionEpoch != expectedSessionEpoch) {
      return false;
    }
    if (expectedPatientId != null && expectedPatientId.trim().isNotEmpty) {
      final activePat = _activePatientId?.trim();
      if (activePat != null &&
          activePat.isNotEmpty &&
          activePat != expectedPatientId.trim()) {
        return false;
      }
    }

    final normalizedQuestionId = activeRoutineQuestionId?.trim();
    if (hasUnansweredRoutineQuestion &&
        normalizedQuestionId != null &&
        normalizedQuestionId.isNotEmpty) {
      if (isRoutineQuestionSeen(normalizedCycle, normalizedQuestionId)) {
        // Stale or already-seen unanswered routine question: never re-enable badge,
        // and never overwrite a newer unseen active routine question pointer.
        if (_latestKnownRoutineQuestionCycleId != normalizedCycle ||
            _latestKnownActiveRoutineQuestionId == null ||
            isRoutineQuestionSeen(
                normalizedCycle, _latestKnownActiveRoutineQuestionId)) {
          _latestKnownActiveRoutineQuestionId = normalizedQuestionId;
          _latestKnownRoutineQuestionCycleId = normalizedCycle;
          if (_hasUnreadRoutineQuestion) {
            _hasUnreadRoutineQuestion = false;
            _persist();
            notifyListeners();
          }
        }
        return false;
      }

      _latestKnownActiveRoutineQuestionId = normalizedQuestionId;
      _latestKnownRoutineQuestionCycleId = normalizedCycle;
      if (!_hasUnreadRoutineQuestion) {
        _hasUnreadRoutineQuestion = true;
        _persist();
        notifyListeners();
      }
      return true;
    }

    if (_latestKnownRoutineQuestionCycleId == normalizedCycle) {
      _latestKnownActiveRoutineQuestionId = null;
      _latestKnownRoutineQuestionCycleId = null;
      if (_hasUnreadRoutineQuestion) {
        _hasUnreadRoutineQuestion = false;
        _persist();
        notifyListeners();
      }
    }
    return false;
  }

  /// C3-C2 / C3-C2.2: Persists [questionId] as seen for `(patientId, cycleId)`
  /// inside the encrypted per-patient Vault. Clears ONLY `_hasUnreadRoutineQuestion`
  /// (when no newer unseen routine question is pending) and NEVER erases
  /// `_hasUnreadCuratorMessage` or `_hasLocalUnreadAthenaMessage`.
  Future<bool> markRoutineQuestionSeen({
    required String cycleId,
    required String questionId,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    final normalizedCycle = cycleId.trim();
    final normalizedQuestion = questionId.trim();
    if (normalizedCycle.isEmpty || normalizedQuestion.isEmpty) return false;

    if (expectedSessionEpoch != null && _sessionEpoch != expectedSessionEpoch) {
      return false;
    }
    if (expectedPatientId != null && expectedPatientId.trim().isNotEmpty) {
      final activePat = _activePatientId?.trim();
      if (activePat != null &&
          activePat.isNotEmpty &&
          activePat != expectedPatientId.trim()) {
        return false;
      }
    }

    final bool wasSeen = isRoutineQuestionSeen(normalizedCycle, normalizedQuestion);
    _recordSeenIdInBoundedHistory(
      _seenRoutineQuestionIdsHistoryByCycle,
      normalizedCycle,
      normalizedQuestion,
    );
    bool changed = !wasSeen;
    if (_seenRoutineQuestionIdByCycle[normalizedCycle] != normalizedQuestion &&
        (_latestKnownRoutineQuestionCycleId != normalizedCycle ||
            _latestKnownActiveRoutineQuestionId == null ||
            _latestKnownActiveRoutineQuestionId == normalizedQuestion ||
            isRoutineQuestionSeen(
                normalizedCycle, _latestKnownActiveRoutineQuestionId))) {
      _seenRoutineQuestionIdByCycle[normalizedCycle] = normalizedQuestion;
      changed = true;
    }

    final bool latestRoutineStillUnseen =
        _latestKnownRoutineQuestionCycleId == normalizedCycle &&
            _latestKnownActiveRoutineQuestionId != null &&
            !isRoutineQuestionSeen(
                normalizedCycle, _latestKnownActiveRoutineQuestionId);

    if (!latestRoutineStillUnseen && _hasUnreadRoutineQuestion) {
      _hasUnreadRoutineQuestion = false;
      changed = true;
    }

    if (changed) {
      await _persist();
      notifyListeners();
    }
    return true;
  }

  /// C3-C2.2: Reconciles server `latest_curator_message_id` from
  /// `GET /api/v1/client/cascade/status` against the encrypted per-patient,
  /// per-cycle `seen_curator_message_by_cycle` marker.
  ///
  /// - Treats `latestCuratorMessageId` as an opaque identifier (never compared
  ///   lexicographically, never fabricated from text or timestamps).
  /// - Enables `_hasUnreadCuratorMessage` when a new unseen server curator message
  ///   appears (initial_greeting, routine question, weekly_wrapup, referral_reminder,
  ///   Mode 2 reply, legacy `msg_leg_*`).
  /// - Never re-enables the badge for already-seen IDs (including stale status
  ///   responses returning an older seen ID).
  /// - Never erases `_hasUnreadRoutineQuestion` or `_hasLocalUnreadAthenaMessage`.
  bool reconcileServerCuratorMessageUnread({
    required String cycleId,
    required String? latestCuratorMessageId,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) {
    final normalizedCycle = cycleId.trim();
    if (normalizedCycle.isEmpty) return false;

    if (expectedSessionEpoch != null && _sessionEpoch != expectedSessionEpoch) {
      return false;
    }
    if (expectedPatientId != null && expectedPatientId.trim().isNotEmpty) {
      final activePat = _activePatientId?.trim();
      if (activePat != null &&
          activePat.isNotEmpty &&
          activePat != expectedPatientId.trim()) {
        return false;
      }
    }

    final normalizedMsgId = latestCuratorMessageId?.trim();
    if (normalizedMsgId == null || normalizedMsgId.isEmpty) {
      // Null / omitted latest_curator_message_id: backward compatible no-op.
      // Never erases unrelated unread causes without confirmed reason.
      if (_latestKnownCuratorMessageCycleId == normalizedCycle) {
        _latestKnownCuratorMessageId = null;
        _latestKnownCuratorMessageCycleId = null;
      }
      return false;
    }

    if (isCuratorMessageSeen(normalizedCycle, normalizedMsgId)) {
      // Already confirmed seen for this (patientId, cycleId).
      // Protect against stale GET /cascade/status overwriting a newer unseen ID.
      if (_latestKnownCuratorMessageCycleId != normalizedCycle ||
          _latestKnownCuratorMessageId == null ||
          isCuratorMessageSeen(normalizedCycle, _latestKnownCuratorMessageId)) {
        _latestKnownCuratorMessageId = normalizedMsgId;
        _latestKnownCuratorMessageCycleId = normalizedCycle;
        if (_hasUnreadCuratorMessage) {
          _hasUnreadCuratorMessage = false;
          _persist();
          notifyListeners();
        }
      }
      return false;
    }

    _latestKnownCuratorMessageId = normalizedMsgId;
    _latestKnownCuratorMessageCycleId = normalizedCycle;
    if (!_hasUnreadCuratorMessage) {
      _hasUnreadCuratorMessage = true;
      _persist();
      notifyListeners();
    }
    return true;
  }

  /// C3-C2.2: Marks one or more actually displayed server curator [messageIds]
  /// (in server chronological order) as seen for `(patientId, cycleId)` inside
  /// the encrypted per-patient Vault.
  ///
  /// Async-race safe:
  /// - Only clears `_hasUnreadCuratorMessage` if the latest known server
  ///   `latest_curator_message_id` for [cycleId] is now confirmed seen.
  ///   If a stale GET /history returned `[A]` after Atlas already learned about
  ///   newer unseen message `B`, `_hasUnreadCuratorMessage` remains `true`!
  /// - Never wipes `_hasUnreadRoutineQuestion` or `_hasLocalUnreadAthenaMessage`.
  Future<bool> markCuratorMessagesSeen({
    required String cycleId,
    required Iterable<String> messageIds,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    final normalizedCycle = cycleId.trim();
    if (normalizedCycle.isEmpty) return false;

    if (expectedSessionEpoch != null && _sessionEpoch != expectedSessionEpoch) {
      return false;
    }
    if (expectedPatientId != null && expectedPatientId.trim().isNotEmpty) {
      final activePat = _activePatientId?.trim();
      if (activePat != null &&
          activePat.isNotEmpty &&
          activePat != expectedPatientId.trim()) {
        return false;
      }
    }

    final cleanIds = messageIds
        .map((id) => id.trim())
        .where((id) => id.isNotEmpty)
        .toList();
    if (cleanIds.isEmpty) return false;

    bool changed = false;
    for (final msgId in cleanIds) {
      if (!isCuratorMessageSeen(normalizedCycle, msgId)) {
        changed = true;
      }
      _recordSeenIdInBoundedHistory(
        _seenCuratorMessageIdsHistoryByCycle,
        normalizedCycle,
        msgId,
      );
    }

    final String lastDisplayedId = cleanIds.last;
    final bool latestKnownStillUnseen =
        _latestKnownCuratorMessageCycleId == normalizedCycle &&
            _latestKnownCuratorMessageId != null &&
            !isCuratorMessageSeen(normalizedCycle, _latestKnownCuratorMessageId);

    // Update the primary seen-marker to the last displayed curator ID unless
    // this response was strictly older than an already-recorded newer seen ID
    // (or a known unseen newer ID is still pending and a marker already exists).
    final String? existingPrimary = _seenCuratorMessageIdByCycle[normalizedCycle];
    if (existingPrimary == null ||
        existingPrimary.isEmpty ||
        (!latestKnownStillUnseen && existingPrimary != lastDisplayedId)) {
      _seenCuratorMessageIdByCycle[normalizedCycle] = lastDisplayedId;
      changed = true;
    }

    if (!latestKnownStillUnseen && _hasUnreadCuratorMessage) {
      _hasUnreadCuratorMessage = false;
      changed = true;
    }

    if (changed) {
      await _persist();
      notifyListeners();
    }
    final String? effectivePatientId =
        (expectedPatientId?.trim().isNotEmpty == true)
            ? expectedPatientId!.trim()
            : _activePatientId?.trim();
    if (effectivePatientId != null &&
        effectivePatientId.isNotEmpty &&
        cleanIds.isNotEmpty) {
      try {
        onCuratorMessagesSeenCallback?.call(
          effectivePatientId,
          normalizedCycle,
          List<String>.unmodifiable(cleanIds),
        );
      } catch (_) {}
    }
    return true;
  }

  /// Convenience wrapper for marking a single displayed curator message seen.
  Future<bool> markCuratorMessageSeen({
    required String cycleId,
    required String messageId,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) {
    return markCuratorMessagesSeen(
      cycleId: cycleId,
      messageIds: [messageId],
      expectedPatientId: expectedPatientId,
      expectedSessionEpoch: expectedSessionEpoch,
    );
  }

  // ==========================================
  // SPRINT COUNTER METHODS (1..7 DAYS)
  // ==========================================

  int getAthenaSprintDay() {
    return (_systemFolders['global']?['athena_sprint_day'] as int?) ?? 1;
  }

  void setAthenaSprintDay(int day) {
    if (_systemFolders['global'] == null) {
      _systemFolders['global'] = {};
    }
    _systemFolders['global']!['athena_sprint_day'] = day;
    _persist();
    notifyListeners();
  }

  int incrementAthenaSprintDay() {
    int currentDay = getAthenaSprintDay();
    if (currentDay >= 7) {
      currentDay = 1;
    } else {
      currentDay++;
    }
    setAthenaSprintDay(currentDay);
    return currentDay;
  }

  // =========================================================================
  // C2-D3: ENCRYPTED PENDING OPERATION METADATA (WEEKLY / ECG / LAB OCR)
  // Never stores raw medical PDF/image bytes. Patient- & cycle-fenced.
  // =========================================================================

  PendingWeeklyOperation? get pendingWeeklyOperation => _pendingWeeklyOperation;

  PendingWeeklyOperation? getPendingWeeklyOperationForCycle(String? cycleId) {
    final op = _pendingWeeklyOperation;
    if (op == null) return null;
    if (_activePatientId != null && op.patientId != _activePatientId) return null;
    if (cycleId != null && cycleId.trim().isNotEmpty && op.cycleId != cycleId.trim()) {
      return null;
    }
    return op;
  }

  Future<bool> savePendingWeeklyOperation(
    PendingWeeklyOperation operation, {
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return false;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return false;
    if (activeId != null && operation.patientId != activeId) return false;
    final capturedEpoch = _sessionEpoch;
    _pendingWeeklyOperation = operation;
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  Future<bool> clearPendingWeeklyOperation({
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return false;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return false;
    if (_pendingWeeklyOperation == null) return true;
    final capturedEpoch = _sessionEpoch;
    _pendingWeeklyOperation = null;
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  PendingEcgOperation? get pendingEcgOperation => _pendingEcgOperation;

  PendingEcgOperation? getPendingEcgOperationForCycle(String? cycleId) {
    final op = _pendingEcgOperation;
    if (op == null) return null;
    if (_activePatientId != null && op.patientId != _activePatientId) return null;
    if (cycleId != null &&
        cycleId.trim().isNotEmpty &&
        op.cycleId != null &&
        op.cycleId!.isNotEmpty &&
        op.cycleId != cycleId.trim()) {
      return null;
    }
    return op;
  }

  Future<bool> savePendingEcgOperation(
    PendingEcgOperation operation, {
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return false;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return false;
    if (activeId != null && operation.patientId != activeId) return false;
    final capturedEpoch = _sessionEpoch;
    _pendingEcgOperation = operation;
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  Future<bool> clearPendingEcgOperation({
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return false;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return false;
    if (_pendingEcgOperation == null) return true;
    final capturedEpoch = _sessionEpoch;
    _pendingEcgOperation = null;
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  PendingLabOcrOperation? get pendingLabOcrOperation => _pendingLabOcrOperation;

  PendingLabOcrOperation? getPendingLabOcrOperationForCycle(String? cycleId) {
    final op = _pendingLabOcrOperation;
    if (op == null) return null;
    if (_activePatientId != null && op.patientId != _activePatientId) return null;
    if (cycleId != null &&
        cycleId.trim().isNotEmpty &&
        op.cycleId != null &&
        op.cycleId!.isNotEmpty &&
        op.cycleId != cycleId.trim()) {
      return null;
    }
    return op;
  }

  Future<bool> savePendingLabOcrOperation(
    PendingLabOcrOperation operation, {
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return false;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return false;
    if (activeId != null && operation.patientId != activeId) return false;
    final capturedEpoch = _sessionEpoch;
    _pendingLabOcrOperation = operation;
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  Future<bool> clearPendingLabOcrOperation({
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return false;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return false;
    if (_pendingLabOcrOperation == null) return true;
    final capturedEpoch = _sessionEpoch;
    _pendingLabOcrOperation = null;
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  /// Checks whether a local WorkoutSession with [sessionId] already exists in Vault.
  bool hasWorkoutSession(String sessionId) {
    final sessions = getWorkoutSessions();
    return sessions.any((s) => s['session_id'] == sessionId);
  }

  /// Returns true if the local WorkoutSession with [sessionId] originated from simulated/test telemetry.
  bool isWorkoutSessionSimulated(String sessionId) {
    final sessions = getWorkoutSessions();
    for (final s in sessions) {
      if (s['session_id'] == sessionId) {
        if (s['is_simulated'] == true) return true;
        final src = s['source']?.toString().trim().toLowerCase();
        if (src == 'test_chip' || src == 'simulated') return true;
        return false;
      }
    }
    return false;
  }

  /// Marks an existing local WorkoutSession as simulated (e.g. after server 422 rejection).
  void markWorkoutSessionSimulated(
    String sessionId, {
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) {
    if (_isDisposed) return;
    if (expectedPatientId != null && expectedPatientId != _activePatientId) return;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return;

    _ensureSmartWatchStructure();
    final sessions = (_smartWatchData['workout_sessions'] as List<dynamic>? ?? []);
    bool updated = false;
    for (final item in sessions) {
      if (item is Map && item['session_id'] == sessionId) {
        item['is_simulated'] = true;
        item['server_confirmed'] = false;
        updated = true;
        break;
      }
    }
    if (updated) {
      _persist();
      notifyListeners();
    }
  }

  /// Marks an existing local WorkoutSession as confirmed by the backend Mode 2 episode.
  void markWorkoutSessionServerConfirmed(
    String sessionId, {
    String? serverEpisodeId,
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) {
    if (_isDisposed) return;
    if (expectedPatientId != null && expectedPatientId != _activePatientId) return;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return;

    _ensureSmartWatchStructure();
    final sessions = (_smartWatchData['workout_sessions'] as List<dynamic>? ?? []);
    bool updated = false;
    for (final item in sessions) {
      if (item is Map && item['session_id'] == sessionId) {
        item['server_confirmed'] = true;
        if (serverEpisodeId != null && serverEpisodeId.trim().isNotEmpty) {
          item['server_episode_id'] = serverEpisodeId.trim();
        }
        updated = true;
        break;
      }
    }
    if (updated) {
      _persist();
      notifyListeners();
    }
  }

  PendingMode2ResponseOperation? get pendingMode2ResponseOperation =>
      _pendingMode2ResponseOperation;

  PendingMode2ResponseOperation? getPendingMode2ResponseOperationForCycle(
    String? cycleId, {
    String? expectedPatientId,
  }) {
    final op = _pendingMode2ResponseOperation;
    if (op == null) return null;
    final activeId = expectedPatientId ?? _activePatientId;
    if (activeId != null && op.patientId != activeId) return null;
    if (cycleId != null &&
        cycleId.trim().isNotEmpty &&
        op.cycleId != null &&
        op.cycleId!.isNotEmpty &&
        op.cycleId != cycleId.trim()) {
      return null;
    }
    return op;
  }

  Future<bool> savePendingMode2ResponseOperation(
    PendingMode2ResponseOperation operation, {
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return false;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return false;
    if (activeId != null && operation.patientId != activeId) return false;
    final capturedEpoch = _sessionEpoch;
    _pendingMode2ResponseOperation = operation;
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }

  Future<bool> clearPendingMode2ResponseOperation({
    String? expectedPatientId,
    int? expectedSessionEpoch,
  }) async {
    if (_isDisposed) return false;
    final activeId = _activePatientId;
    if (expectedPatientId != null && expectedPatientId != activeId) return false;
    if (expectedSessionEpoch != null && expectedSessionEpoch != _sessionEpoch) return false;
    if (_pendingMode2ResponseOperation == null) return true;
    final capturedEpoch = _sessionEpoch;
    _pendingMode2ResponseOperation = null;
    try {
      await _persist();
      if (_isDisposed || _sessionEpoch != capturedEpoch || _activePatientId != activeId) {
        return false;
      }
      if (activeId != null) {
        await flushPendingWrites(patientId: activeId);
      }
      notifyListeners();
      return true;
    } catch (_) {
      return false;
    }
  }
}