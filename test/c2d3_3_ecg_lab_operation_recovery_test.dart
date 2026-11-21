// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:image_picker/image_picker.dart';
import 'package:provider/provider.dart';

import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';

final Uint8List _validPdfBytes = Uint8List.fromList(
  utf8.encode('%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n'),
);

final Uint8List _validJpegBytesA = Uint8List.fromList([
  0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46,
  0x49, 0x46, 0x00, 0x01, 0x01, 0x01, 0x00, 0x60,
  0x00, 0x60, 0x00, 0x00, 0x11, 0xFF, 0xD9,
]);

final Uint8List _validJpegBytesB = Uint8List.fromList([
  0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46,
  0x49, 0x46, 0x00, 0x01, 0x01, 0x01, 0x00, 0x60,
  0x00, 0x60, 0x00, 0x00, 0x22, 0xFF, 0xD9,
]);

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c2d3_3',
  List<String> scopes = const [
    'cascade:intake',
    'cascade:run',
    'cycle:read',
    'reports:read',
    'vitals:write',
  ],
}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(utf8.encode(json.encode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': deviceId,
        'did': deviceId,
        'scope': scopes.join(' '),
        'scopes': scopes,
        'type': 'access',
        'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
        'exp': DateTime.now().add(const Duration(hours: 1)).millisecondsSinceEpoch ~/ 1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig_c2d3_3';
}

AuthSession _buildSession(String patientId) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId),
    refreshToken: 'rf_$patientId',
    expiresIn: 3600,
    expiresAt: now.add(const Duration(hours: 1)),
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: 'dev_c2d3_3',
    scope: 'cascade:intake cascade:run cycle:read reports:read vitals:write',
  );
}

Map<String, dynamic> _cascadeStatusJson({
  required String patientId,
  required String cycleId,
  bool isNeo = false,
  bool isEcgInFlight = false,
  String? inFlightEcgHash,
  String? inFlightEcgIdemKey,
  bool isLabOcrInFlight = false,
  String? inFlightLabOpId,
  String? inFlightLabIdemKey,
}) {
  return {
    'patient_id': patientId,
    'device_id': 'dev_c2d3_3',
    'has_active_cycle': true,
    'active_cycle_id': cycleId,
    'has_preparatory_anamnesis': true,
    'has_preparatory_labs': true,
    'has_preparatory_ecg': true,
    'is_primary_consilium_completed': false,
    'has_unreviewed_lab_changes': false,
    'is_weekly_consilium_completed': false,
    'can_start_next_sprint': false,
    'is_neo_reassessment': isNeo,
    'is_ecg_in_flight': isEcgInFlight,
    'in_flight_ecg_image_hash': ?inFlightEcgHash,
    'in_flight_ecg_idempotency_key': ?inFlightEcgIdemKey,
    'is_lab_ocr_in_flight': isLabOcrInFlight,
    'in_flight_lab_ocr_operation_id': ?inFlightLabOpId,
    'in_flight_lab_ocr_idempotency_key': ?inFlightLabIdemKey,
  };
}

Map<String, dynamic> _ecgC2D31Json({
  required String cycleId,
  required String patientId,
  required String reportId,
  required int intakeVersion,
  required String imageHash,
  required String idempotencyKey,
  bool idempotentReplay = false,
  String createdAtUtc = '2026-11-19T10:00:00Z',
}) {
  return {
    'cycle_id': cycleId,
    'patient_id': patientId,
    'report_id': reportId,
    'status': 'processed',
    'intake_version': intakeVersion,
    'recording_type': 'single_lead_smartwatch',
    'recording_quality': 'good',
    'created_at_utc': createdAtUtc,
    'image_hash': imageHash,
    'idempotency_key': idempotencyKey,
    'idempotent_replay': idempotentReplay,
    'is_in_flight': false,
    'primary_consilium_concluded': false,
    'privacy_notice': 'Server-only ECG processed.',
  };
}

Map<String, dynamic> _labObs({
  required String observationId,
  required String markerKey,
  required String displayName,
  required dynamic value,
  String unit = 'mmol/L',
  String sampleDate = '2026-11-19',
}) {
  return {
    'observation_id': observationId,
    'marker_key': markerKey,
    'display_name': displayName,
    'value': value,
    'numeric_value': value is num ? value.toDouble() : double.tryParse(value.toString()),
    'unit': unit,
    'sample_date': sampleDate,
    'event_type': 'initial',
    'is_active': true,
    'is_critical_flag': false,
    'is_uncertain': false,
    'is_recognition_ambiguous': false,
    'is_user_corrected': false,
    'recorded_at': '2026-11-19T10:00:00Z',
  };
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;
  late InMemoryAuthTokenStorage authStorage;

  setUp(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    vaultStorage = InMemoryVaultStorage();
    authStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(vaultStorage);
  });

  tearDown(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
  });

  group('C2-D3.3: Flutter ECG & Lab OCR Operation-Level Recovery Integration (Scenarios A–S)', () {
    // -------------------------------------------------------------------------
    // A, B, C, E, F: ECG Idempotency-Key generation before POST, query params on GET /ecg/latest,
    //                409 ecg_in_flight handling (0 duplicate POSTs), 404 when another ECG exists,
    //                and idempotent_replay=true deduplication
    // -------------------------------------------------------------------------
    testWidgets(
      'A, B, C, E, F: ECG mints stable Idempotency-Key before POST, sends image_hash & idempotency_key to GET /ecg/latest, handles 409 ecg_in_flight & 404 without false success, and deduplicates idempotent_replay=true',
      (tester) async {
        final String expectedSha256 = sha256BytesHex(_validJpegBytesA);
        final List<String?> capturedPostIdemHeaders = [];
        final List<Map<String, String>> capturedLatestQueryParams = [];
        int ecgPostCalls = 0;

        // Server simulation mode for GET /ecg/latest:
        // 'in_flight_409' -> 'not_found_404' -> 'completed_200'
        String serverLatestMode = 'in_flight_409';
        // POST mode: 'timeout' -> 'replay_200'
        String serverPostMode = 'timeout';

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(
                patientId: 'pat_ecg_abcef',
                cycleId: 'cycle_ecg_1',
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/ecg') {
            ecgPostCalls++;
            final idem = request.headers['Idempotency-Key'] ??
                request.headers['idempotency-key'];
            capturedPostIdemHeaders.add(idem);
            if (serverPostMode == 'timeout') {
              throw TimeoutException('ECG upload timed out while server Vision is running');
            }
            if (serverPostMode == 'in_flight_409') {
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'ecg_in_flight',
                    'message': 'ECG analysis is currently in flight',
                    'cycle_id': 'cycle_ecg_1',
                    'same_image': true,
                    'same_idempotency_key': true,
                    'image_hash': expectedSha256,
                    'in_flight_image_hash': expectedSha256,
                    'idempotency_key': idem,
                    'in_flight_idempotency_key': idem,
                    'retry_after_seconds': 3,
                  },
                }),
                409,
                headers: {
                  'content-type': 'application/json',
                  'x-aegis-error-code': 'ecg_in_flight',
                  'retry-after': '3',
                },
              );
            }
            return http.Response(
              json.encode(_ecgC2D31Json(
                cycleId: 'cycle_ecg_1',
                patientId: 'pat_ecg_abcef',
                reportId: 'rep_ecg_v2',
                intakeVersion: 2,
                imageHash: expectedSha256,
                idempotencyKey: idem ?? '',
                idempotentReplay: true,
              )),
              200,
              headers: {
                'content-type': 'application/json',
                'x-aegis-idempotent-replay': 'true',
              },
            );
          }
          if (request.url.path == '/api/v1/client/cascade/ecg/latest') {
            capturedLatestQueryParams.add(Map<String, String>.from(request.url.queryParameters));
            final qHash = request.url.queryParameters['image_hash'];
            final qIdem = request.url.queryParameters['idempotency_key'];

            if (serverLatestMode == 'in_flight_409') {
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'ecg_in_flight',
                    'message': 'Matching ECG operation is still in flight',
                    'cycle_id': 'cycle_ecg_1',
                    'same_image': true,
                    'same_idempotency_key': true,
                    'image_hash': qHash,
                    'in_flight_image_hash': qHash,
                    'idempotency_key': qIdem,
                    'in_flight_idempotency_key': qIdem,
                  },
                }),
                409,
                headers: {
                  'content-type': 'application/json',
                  'x-aegis-error-code': 'ecg_in_flight',
                },
              );
            }
            if (serverLatestMode == 'not_found_404') {
              // Server has an older ECG (v1) in the cycle, but NOT for this image_hash/idempotency_key -> returns 404!
              return http.Response(
                json.encode({'detail': 'No ECG matching requested image_hash/idempotency_key'}),
                404,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode(_ecgC2D31Json(
                cycleId: 'cycle_ecg_1',
                patientId: 'pat_ecg_abcef',
                reportId: 'rep_ecg_v2',
                intakeVersion: 2,
                imageHash: qHash ?? expectedSha256,
                idempotencyKey: qIdem ?? '',
                idempotentReplay: true,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_ecg_abcef'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;
        // Pre-existing ECG v1 with a different hash
        await vault.recordEcgIntake(
          response: EcgVisionIntakeClientResponse.fromJson(_ecgC2D31Json(
            cycleId: 'cycle_ecg_1',
            patientId: 'pat_ecg_abcef',
            reportId: 'rep_ecg_v1',
            intakeVersion: 1,
            imageHash: sha256BytesHex(_validJpegBytesB),
            idempotencyKey: 'old_idem_v1',
          )),
          localFilename: 'old_v1.jpg',
          expectedPatientId: 'pat_ecg_abcef',
        );
        expect(vault.ecgRecords.length, equals(1));

        final ecgFile = XFile.fromData(_validJpegBytesA, name: 'ecg_a.jpg', path: 'ecg_a.jpg');

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialEcgFile: ecgFile,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // A: Stable Idempotency-Key minted & persisted in Vault BEFORE POST, with exact fileSha256
        expect(ecgPostCalls, equals(1));
        expect(capturedPostIdemHeaders.first, isNotNull);
        expect(capturedPostIdemHeaders.first, startsWith('ecg_idem_'));
        final String mintedKey = capturedPostIdemHeaders.first!;
        expect(vault.pendingEcgOperation, isNotNull);
        expect(vault.pendingEcgOperation!.idempotencyKey, equals(mintedKey));
        expect(vault.pendingEcgOperation!.fileSha256, equals(expectedSha256));

        // C: Check status while server returns 409 ecg_in_flight -> query params sent, 0 extra POSTs, Retry hidden!
        await tester.tap(find.byKey(const Key('ecg_check_status_btn')));
        await tester.pumpAndSettle();

        expect(ecgPostCalls, equals(1), reason: 'Must NOT send a second POST on 409 ecg_in_flight');
        expect(capturedLatestQueryParams.last['image_hash'], equals(expectedSha256));
        expect(capturedLatestQueryParams.last['idempotency_key'], equals(mintedKey));
        expect(vault.pendingEcgOperation!.status, equals('in_flight'));
        expect(find.textContaining('still in progress'), findsOneWidget);
        expect(find.byKey(const Key('ecg_retry_upload_btn')), findsNothing);

        // E: GET /ecg/latest returns 404 for this image_hash/idempotency_key even though v1 exists in cycle ->
        //    must NOT declare success, keeps pending operation!
        serverLatestMode = 'not_found_404';
        await tester.tap(find.byKey(const Key('ecg_check_status_btn')));
        await tester.pumpAndSettle();

        expect(ecgPostCalls, equals(1));
        expect(vault.pendingEcgOperation, isNotNull);
        expect(vault.latestEcgRecord!['intake_version'], equals(1));
        expect(find.textContaining('No completed ECG found on server yet (404)'), findsOneWidget);

        // F: User taps Retry Upload -> reuses the EXACT same Idempotency-Key -> server returns 200 idempotent_replay=true
        serverPostMode = 'replay_200';
        await tester.tap(find.byKey(const Key('ecg_retry_upload_btn')));
        await tester.pumpAndSettle();

        expect(ecgPostCalls, equals(2));
        expect(capturedPostIdemHeaders.last, equals(mintedKey), reason: 'Must reuse the exact same Idempotency-Key');
        expect(vault.pendingEcgOperation, isNull);
        expect(vault.latestEcgRecord!['intake_version'], equals(2));
        expect(vault.latestEcgRecord!['report_id'], equals('rep_ecg_v2'));
        expect(vault.ecgRecords.length, equals(2), reason: 'v1 + v2 without duplicate entries');

        // B: Subsequent GET /ecg/latest recovery with the same response does NOT create duplicate ecgRecords
        serverLatestMode = 'completed_200';
        await vault.recordEcgIntake(
          response: EcgVisionIntakeClientResponse.fromJson(_ecgC2D31Json(
            cycleId: 'cycle_ecg_1',
            patientId: 'pat_ecg_abcef',
            reportId: 'rep_ecg_v2',
            intakeVersion: 2,
            imageHash: expectedSha256,
            idempotencyKey: mintedKey,
            idempotentReplay: true,
          )),
          expectedPatientId: 'pat_ecg_abcef',
        );
        expect(vault.ecgRecords.length, equals(2), reason: 'Idempotent replay must never duplicate ecgRecords');
      },
    );

    // -------------------------------------------------------------------------
    // D: ECG recovery when GET /ecg/latest returns another ECG with higher version but DIFFERENT image_hash
    // -------------------------------------------------------------------------
    testWidgets(
      'D: GET /cascade/ecg/latest returning a higher intake_version with a different image_hash is REJECTED as not this ECG',
      (tester) async {
        final String pendingHash = sha256BytesHex(_validJpegBytesA);
        final String otherDeviceHash = sha256BytesHex(_validJpegBytesB);

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(patientId: 'pat_ecg_d', cycleId: 'cycle_d')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/ecg/latest') {
            // Simulate a server response that has intake_version: 2 (higher than baseline 1),
            // but its image_hash belongs to a different ECG image!
            return http.Response(
              json.encode(_ecgC2D31Json(
                cycleId: 'cycle_d',
                patientId: 'pat_ecg_d',
                reportId: 'rep_other_v2',
                intakeVersion: 2,
                imageHash: otherDeviceHash,
                idempotencyKey: 'other_idem_key',
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_ecg_d'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;
        await vault.savePendingEcgOperation(
          PendingEcgOperation(
            patientId: 'pat_ecg_d',
            cycleId: 'cycle_d',
            operationId: 'op_ecg_d',
            idempotencyKey: 'idem_pending_d',
            fileSha256: pendingHash,
            filename: 'my_ecg.jpg',
            baselineIntakeVersion: 1,
            status: 'uncertain_timeout',
            startedAtUtc: '2026-11-19T10:00:00Z',
            updatedAtUtc: '2026-11-19T10:01:00Z',
          ),
          expectedPatientId: 'pat_ecg_d',
        );

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(apiClient: apiClient, authSessionManager: authManager),
            ),
          ),
        );
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('ecg_check_status_btn')));
        await tester.pumpAndSettle();

        expect(find.textContaining('different image hash'), findsOneWidget);
        expect(vault.pendingEcgOperation, isNotNull, reason: 'Pending operation must not be cleared on hash mismatch');
        expect(vault.latestEcgRecord, isNull, reason: 'Mismatched ECG must not be recorded as this upload');
      },
    );

    // -------------------------------------------------------------------------
    // G, H, I, J, O: Lab OCR Idempotency-Key generation before POST, query params on GET /labs/state
    //                & /scheduling-status, 409 lab_ocr_in_flight handling, idempotent_replay=true,
    //                and PDF recovery where server document_fingerprint != client batchFingerprint
    // -------------------------------------------------------------------------
    testWidgets(
      'G, H, I, J, O: Lab OCR mints stable Idempotency-Key before POST, handles 409 lab_ocr_in_flight with 0 extra POSTs, recovers PDF when server page document_fingerprint differs from client batchFingerprint, and handles idempotent_replay=true',
      (tester) async {
        final String clientRawPdfSha = sha256BytesHex(_validPdfBytes);
        final String clientBatchFp = sha256Hex(clientRawPdfSha);
        // Server splits PDF via pypdf and produces a DIFFERENT page-level document_fingerprint!
        const String serverSplitPdfPageFingerprint =
            'server_pypdf_split_page_fp_99999999999999999999999999999999';

        final List<String?> capturedPostIdemHeaders = [];
        final List<Map<String, String>> capturedStateQueryParams = [];
        final List<Map<String, String>> capturedSchedQueryParams = [];
        int labPostCalls = 0;

        // Modes: 'conflict_in_flight' -> 'Completed via GET'
        String serverMode = 'conflict_in_flight';

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(patientId: 'pat_lab_ghijo', cycleId: 'cycle_lab_1')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            labPostCalls++;
            final idem = request.headers['Idempotency-Key'] ??
                request.headers['idempotency-key'];
            capturedPostIdemHeaders.add(idem);

            if (serverMode == 'conflict_in_flight') {
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'lab_ocr_in_flight',
                    'message': 'Lab Vision OCR is currently in flight on another worker',
                    'cycle_id': 'cycle_lab_1',
                    'same_document': true,
                    'same_idempotency_key': true,
                    'in_flight_operation_id': 'srv_op_pdf_1',
                    'in_flight_document_fingerprint': serverSplitPdfPageFingerprint,
                    'idempotency_key': idem,
                    'in_flight_idempotency_key': idem,
                    'retry_after_seconds': 3,
                  },
                }),
                409,
                headers: {
                  'content-type': 'application/json',
                  'x-aegis-error-code': 'lab_ocr_in_flight',
                  'retry-after': '3',
                },
              );
            }

            return http.Response(
              json.encode({
                'cycle_id': 'cycle_lab_1',
                'patient_id': 'pat_lab_ghijo',
                'operation_id': 'srv_op_pdf_1',
                'report_id': 'rep_ocr_pdf_1',
                'document_fingerprint': serverSplitPdfPageFingerprint,
                'idempotency_key': idem,
                'idempotent_replay': true,
                'is_in_flight': false,
                'status': 'processed',
                'has_partial_errors': false,
                'processed_documents_count': 1,
                'failed_documents_count': 0,
                'ledger_version': 2,
                'extracted_count': 1,
                'confirmed_count': 1,
                'requires_verification_count': 0,
                'has_unreviewed_lab_changes': true,
                'markers': [
                  {
                    'marker_key': 'hemoglobin',
                    'original_name': 'Hemoglobin',
                    'raw_value': '145',
                    'numeric_value': 145.0,
                    'unit': 'g/L',
                  },
                ],
                'confirmed_markers': [
                  {
                    'marker_key': 'hemoglobin',
                    'original_name': 'Hemoglobin',
                    'raw_value': '145',
                    'numeric_value': 145.0,
                    'unit': 'g/L',
                  },
                ],
                'unconfirmed_markers': [],
                'documents': [
                  {
                    'document_id': 'doc_pdf_1',
                    'file_sha256': clientRawPdfSha,
                    'document_fingerprint': serverSplitPdfPageFingerprint,
                    'mime_type': 'application/pdf',
                    'status': 'processed',
                    'has_error': false,
                    'extracted_markers_count': 1,
                    'confirmed_markers_count': 1,
                    'requires_verification_count': 0,
                    'operation_id': 'srv_op_pdf_1',
                  },
                ],
              }),
              200,
              headers: {
                'content-type': 'application/json',
                'x-aegis-idempotent-replay': 'true',
              },
            );
          }
          if (request.url.path == '/api/v1/client/cascade/labs/scheduling-status') {
            capturedSchedQueryParams.add(Map<String, String>.from(request.url.queryParameters));
            final bool isInFlight = serverMode == 'conflict_in_flight';
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_lab_1',
                'patient_id': 'pat_lab_ghijo',
                'has_pending_task': false,
                'is_ready_for_revision': false,
                'has_pending_ocr': isInFlight,
                'is_lab_ocr_in_flight': isInFlight,
                'in_flight_lab_ocr_operation_id': isInFlight ? 'srv_op_pdf_1' : null,
                'in_flight_lab_ocr_document_fingerprint':
                    isInFlight ? serverSplitPdfPageFingerprint : null,
                'in_flight_lab_ocr_idempotency_key':
                    isInFlight ? request.url.queryParameters['idempotency_key'] : null,
                'accumulated_changes_count': isInFlight ? 0 : 1,
                'unread_documents_count': isInFlight ? 1 : 0,
                'evaluation_status': 'pending',
                'readiness_reason': isInFlight ? 'OCR in flight' : 'Ready',
                'latest_ocr_operation_id': isInFlight ? null : 'srv_op_pdf_1',
                'latest_ocr_idempotency_key':
                    isInFlight ? null : request.url.queryParameters['idempotency_key'],
                'latest_ocr_document_fingerprint':
                    isInFlight ? null : serverSplitPdfPageFingerprint,
                'latest_ocr_status': isInFlight ? 'in_flight' : 'processed',
                'matched_ocr_operation_found': true,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/labs/state') {
            capturedStateQueryParams.add(Map<String, String>.from(request.url.queryParameters));
            final obs = _labObs(
              observationId: 'obs_hgb_1',
              markerKey: 'hemoglobin',
              displayName: 'Hemoglobin',
              value: 145.0,
              unit: 'g/L',
            );
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_lab_1',
                'patient_id': 'pat_lab_ghijo',
                'ledger_version': 2,
                'last_evaluated_ledger_version': 1,
                'has_unreviewed_lab_changes': true,
                'evaluation_status': 'pending',
                'evaluation_notice': 'Updated',
                'safety_notice': 'Safe',
                'active_markers': {'hemoglobin': obs},
                'observations_history': [obs],
                'is_lab_ocr_in_flight': false,
                'latest_ocr_operation_id': 'srv_op_pdf_1',
                'latest_ocr_report_id': 'rep_ocr_pdf_1',
                'latest_ocr_document_fingerprint': serverSplitPdfPageFingerprint,
                'latest_ocr_idempotency_key':
                    request.url.queryParameters['idempotency_key'] ?? capturedPostIdemHeaders.first,
                'latest_ocr_status': 'processed',
                'latest_ocr_has_partial_errors': false,
                'latest_ocr_extracted_count': 1,
                'latest_ocr_confirmed_count': 1,
                'latest_ocr_requires_verification_count': 0,
                'latest_ocr_confirmed_markers': [
                  {
                    'marker_key': 'hemoglobin',
                    'original_name': 'Hemoglobin',
                    'raw_value': '145',
                    'numeric_value': 145.0,
                    'unit': 'g/L',
                  },
                ],
                'latest_ocr_unconfirmed_markers': [],
                'matched_ocr_operation_found': true,
                'documents': [
                  {
                    'document_id': 'doc_pdf_1',
                    'file_sha256': clientRawPdfSha,
                    'document_fingerprint': serverSplitPdfPageFingerprint,
                    'mime_type': 'application/pdf',
                    'status': 'processed',
                    'has_error': false,
                    'extracted_markers_count': 1,
                    'confirmed_markers_count': 1,
                    'requires_verification_count': 0,
                    'operation_id': 'srv_op_pdf_1',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_lab_ghijo'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;

        final pdfFile = XFile.fromData(
          _validPdfBytes,
          name: 'blood_panel.pdf',
          path: 'blood_panel.pdf',
          mimeType: 'application/pdf',
        );

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialFiles: [pdfFile],
                managedByRootGate: true,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // G & I: Start upload -> mints Idempotency-Key before POST -> receives 409 lab_ocr_in_flight
        await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Upload'));
        await tester.pumpAndSettle();

        expect(labPostCalls, equals(1));
        final String mintedKey = capturedPostIdemHeaders.first!;
        expect(mintedKey, startsWith('lab_ocr_idem_'));
        expect(vault.pendingLabOcrOperation, isNotNull);
        expect(vault.pendingLabOcrOperation!.idempotencyKey, equals(mintedKey));
        expect(vault.pendingLabOcrOperation!.batchFingerprint, equals(clientBatchFp));
        expect(vault.pendingLabOcrOperation!.fileHashes, equals([clientRawPdfSha]));
        expect(vault.pendingLabOcrOperation!.serverOperationId, equals('srv_op_pdf_1'));
        expect(vault.pendingLabOcrOperation!.status, equals('server_processing'));
        expect(find.byKey(const Key('labs_retry_upload_btn')), findsNothing,
            reason: 'Retry button must be hidden while server OCR is in flight');

        // H & O: Now server completes PDF OCR (with serverSplitPdfPageFingerprint != clientBatchFp!)
        serverMode = 'completed';
        await tester.ensureVisible(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.tap(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.pumpAndSettle();

        expect(labPostCalls, equals(1), reason: 'Recovery must make 0 additional POST calls');
        expect(capturedSchedQueryParams.last['idempotency_key'], equals(mintedKey));
        expect(capturedSchedQueryParams.last['operation_id'], equals('srv_op_pdf_1'));
        expect(capturedStateQueryParams.last['idempotency_key'], equals(mintedKey));
        expect(capturedStateQueryParams.last['operation_id'], equals('srv_op_pdf_1'));
        // Even though server document_fingerprint != clientBatchFp, recovery succeeds via idempotency_key/operation_id!
        expect(clientBatchFp, isNot(equals(serverSplitPdfPageFingerprint)));
        expect(vault.pendingLabOcrOperation, isNull);
        expect(vault.activeLabMarkers.containsKey('hemoglobin'), isTrue);
        expect(vault.activeLabMarkers['hemoglobin']!.numericValue, equals(145.0));
      },
    );

    // -------------------------------------------------------------------------
    // K & N: Lab OCR completed with confirmed_count == 0 and unconfirmed_markers > 0
    //        (ledger_version UNCHANGED!) -> recovers unconfirmed_markers into confirmation UI,
    //        persists across app restart without re-running OCR, and NEVER auto-confirms them!
    // -------------------------------------------------------------------------
    testWidgets(
      'K, N: Lab OCR with confirmed_count == 0 and unconfirmed_markers > 0 (unchanged ledger_version) recovers unconfirmed markers, survives app restart with 0 OCR POSTs, and never auto-confirms without user action',
      (tester) async {
        int ocrPostCalls = 0;
        int manualEditPostCalls = 0;
        final String pdfSha = sha256BytesHex(_validPdfBytes);

        // Pre-existing observation in LabLedger v1
        final existingObs = _labObs(
          observationId: 'obs_base_1',
          markerKey: 'glucose',
          displayName: 'Glucose',
          value: 5.0,
        );
        List<Map<String, dynamic>> currentObservations = [existingObs];
        int currentLedgerVersion = 1;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(patientId: 'pat_unconf_kn', cycleId: 'cycle_kn')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            ocrPostCalls++;
            throw TimeoutException('Timed out while server extracted ambiguous marker');
          }
          if (request.url.path == '/api/v1/client/cascade/labs/scheduling-status') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_kn',
                'patient_id': 'pat_unconf_kn',
                'has_pending_task': false,
                'is_ready_for_revision': false,
                'has_pending_ocr': false,
                'is_lab_ocr_in_flight': false,
                'accumulated_changes_count': 0,
                'unread_documents_count': 0,
                'evaluation_status': 'pending',
                'readiness_reason': 'Awaiting user verification',
                'latest_ocr_operation_id': 'op_unconf_1',
                'latest_ocr_idempotency_key': request.url.queryParameters['idempotency_key'],
                'latest_ocr_status': 'processed',
                'latest_ocr_confirmed_count': 0,
                'latest_ocr_requires_verification_count': 1,
                'matched_ocr_operation_found': true,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/labs/state') {
            final active = <String, dynamic>{};
            for (final o in currentObservations) {
              active[o['marker_key'] as String] = o;
            }
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_kn',
                'patient_id': 'pat_unconf_kn',
                // Notice: ledger_version is STILL 1 (unchanged from baseline!) because confirmed_count == 0!
                'ledger_version': currentLedgerVersion,
                'last_evaluated_ledger_version': 1,
                'has_unreviewed_lab_changes': false,
                'evaluation_status': 'pending',
                'evaluation_notice': 'Unconfirmed markers require verification',
                'safety_notice': 'Safe',
                'active_markers': active,
                'observations_history': currentObservations,
                'is_lab_ocr_in_flight': false,
                'latest_ocr_operation_id': 'op_unconf_1',
                'latest_ocr_report_id': 'rep_unconf_1',
                'latest_ocr_document_fingerprint': 'srv_fp_unconf_1',
                'latest_ocr_idempotency_key': request.url.queryParameters['idempotency_key'],
                'latest_ocr_status': 'processed',
                'latest_ocr_has_partial_errors': false,
                'latest_ocr_extracted_count': 1,
                'latest_ocr_confirmed_count': 0,
                'latest_ocr_requires_verification_count': 1,
                'latest_ocr_confirmed_markers': [],
                'latest_ocr_unconfirmed_markers': [
                  {
                    'marker_key': 'tsh',
                    'original_name': 'TSH (blurred)',
                    'raw_value': '4.8',
                    'numeric_value': 4.8,
                    'unit': 'mIU/L',
                    'is_uncertain': true,
                    'uncertainty_note': 'Digit 8 slightly blurred',
                    'requires_user_verification': true,
                  },
                ],
                'latest_ocr_markers': [
                  {
                    'marker_key': 'tsh',
                    'original_name': 'TSH (blurred)',
                    'raw_value': '4.8',
                    'numeric_value': 4.8,
                    'unit': 'mIU/L',
                    'is_uncertain': true,
                    'uncertainty_note': 'Digit 8 slightly blurred',
                    'requires_user_verification': true,
                  },
                ],
                'matched_ocr_operation_found': true,
                'documents': [
                  {
                    'document_id': 'doc_unconf_1',
                    'file_sha256': pdfSha,
                    'document_fingerprint': 'srv_fp_unconf_1',
                    'mime_type': 'application/pdf',
                    'status': 'processed',
                    'has_error': false,
                    'extracted_markers_count': 1,
                    'confirmed_markers_count': 0,
                    'requires_verification_count': 1,
                    'operation_id': 'op_unconf_1',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/labs/manual-edit') {
            manualEditPostCalls++;
            currentLedgerVersion = 2;
            currentObservations = [
              ...currentObservations,
              _labObs(
                observationId: 'obs_confirmed_tsh',
                markerKey: 'tsh',
                displayName: 'TSH (blurred)',
                value: 4.8,
                unit: 'mIU/L',
              ),
            ];
            return http.Response(
              json.encode({'status': 'updated', 'ledger_version': 2}),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_unconf_kn'), status: AuthSessionStatus.authenticated);

        final vault1 = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault1.initFuture;
        vault1.updateLabLedgerSnapshot(
          LabLedgerStateResponse(
            cycleId: 'cycle_kn',
            ledgerVersion: 1,
            lastEvaluatedLedgerVersion: 1,
            hasUnreviewedLabChanges: false,
            evaluationStatus: 'ready',
            evaluationNotice: '',
            safetyNotice: '',
            activeMarkers: {'glucose': LabObservationEntry.fromJson(existingObs)},
            observationsHistory: [LabObservationEntry.fromJson(existingObs)],
          ),
          expectedPatientId: 'pat_unconf_kn',
        );

        final pdfFile = XFile.fromData(_validPdfBytes, name: 'ambiguous_tsh.pdf', path: 'ambiguous_tsh.pdf', mimeType: 'application/pdf');

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault1),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialFiles: [pdfFile],
                managedByRootGate: true,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // 1. Upload times out
        await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Upload'));
        await tester.pumpAndSettle();
        expect(ocrPostCalls, equals(1));

        // 2. Tap Check Server OCR Status -> server has confirmed_count == 0, unconfirmed_markers == [tsh], ledger_version == 1
        await tester.ensureVisible(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.tap(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(1), reason: '0 additional OCR POSTs');
        // Dialog shows Processed with Notices & unconfirmed marker
        expect(find.text('Processed with Notices'), findsOneWidget);
        expect(find.textContaining('TSH (blurred): 4.8'), findsAtLeastNWidgets(1));
        // Unconfirmed marker MUST NOT be automatically written to activeLabMarkers!
        expect(vault1.activeLabMarkers.containsKey('tsh'), isFalse,
            reason: 'Unconfirmed markers must NEVER be auto-written to confirmed LabLedger');
        // Close dialog to inspect screen & simulate app restart
        await tester.tap(find.byKey(const Key('labs_to_consilium_button')));
        await tester.pumpAndSettle();

        // Pending operation is preserved in awaiting_user_review state with unconfirmedMarkers
        expect(vault1.pendingLabOcrOperation, isNotNull);
        expect(vault1.pendingLabOcrOperation!.status, equals('awaiting_user_review'));
        expect(vault1.pendingLabOcrOperation!.unconfirmedMarkers.length, equals(1));
        expect(vault1.pendingLabOcrOperation!.unconfirmedMarkers.first.markerKey, equals('tsh'));
        vault1.dispose();

        // N: Simulate cold app restart -> new VaultService loads from encrypted storage
        final vault2 = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault2.initFuture;
        expect(vault2.pendingLabOcrOperation, isNotNull);
        expect(vault2.pendingLabOcrOperation!.status, equals('awaiting_user_review'));
        expect(vault2.pendingLabOcrOperation!.unconfirmedMarkers.first.markerKey, equals('tsh'));
        expect(vault2.activeLabMarkers.containsKey('tsh'), isFalse);

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault2),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                key: const Key('restarted_upload_analysis_screen'),
                apiClient: apiClient,
                authSessionManager: authManager,
                managedByRootGate: true,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(1), reason: 'App restart must make 0 OCR POSTs');
        expect(find.byKey(const Key('labs_unconfirmed_markers_card')), findsOneWidget);
        expect(find.textContaining('TSH (blurred): 4.8'), findsOneWidget);

        // User explicitly taps "Confirm" on the unconfirmed marker -> commits via manual-edit without re-running OCR
        await tester.ensureVisible(find.byKey(const Key('confirm_unconfirmed_marker_tsh')));
        await tester.tap(find.byKey(const Key('confirm_unconfirmed_marker_tsh')));
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(1), reason: 'Confirming marker must NOT re-run Vision OCR');
        expect(manualEditPostCalls, equals(1));
        expect(vault2.activeLabMarkers.containsKey('tsh'), isTrue);
        expect(vault2.pendingLabOcrOperation, isNull);
      },
    );

    // -------------------------------------------------------------------------
    // L & M: Multi-file Lab OCR partial_success (1 processed, 1 error) ->
    //        shows succeeded and failed documents separately;
    //        retrying ONLY the failed document mints a NEW Idempotency-Key (no 409 payload mismatch!)
    // -------------------------------------------------------------------------
    testWidgets(
      'L, M: Multi-file Lab OCR partial_success displays succeeded and failed documents separately, and retrying only the failed document mints a NEW Idempotency-Key',
      (tester) async {
        final String pdfSha = sha256BytesHex(_validPdfBytes);
        final String jpgSha = sha256BytesHex(_validJpegBytesA);
        final List<String?> capturedIdemKeys = [];
        int ocrPostCalls = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            ocrPostCalls++;
            final idem = request.headers['Idempotency-Key'] ??
                request.headers['idempotency-key'];
            capturedIdemKeys.add(idem);

            if (ocrPostCalls == 1) {
              // Batch of 2 files: PDF succeeds, JPG fails
              return http.Response(
                json.encode({
                  'cycle_id': 'cycle_lm',
                  'patient_id': 'pat_lm',
                  'operation_id': 'op_batch_partial',
                  'report_id': 'rep_batch_partial',
                  'document_fingerprint': 'srv_fp_batch_partial',
                  'idempotency_key': idem,
                  'idempotent_replay': false,
                  'is_in_flight': false,
                  'status': 'partial_success',
                  'has_partial_errors': true,
                  'processed_documents_count': 1,
                  'failed_documents_count': 1,
                  'ledger_version': 2,
                  'extracted_count': 1,
                  'confirmed_count': 1,
                  'requires_verification_count': 0,
                  'has_unreviewed_lab_changes': true,
                  'markers': [
                    {
                      'marker_key': 'ferritin',
                      'original_name': 'Ferritin',
                      'raw_value': '75',
                      'numeric_value': 75.0,
                      'unit': 'ng/mL',
                    },
                  ],
                  'confirmed_markers': [
                    {
                      'marker_key': 'ferritin',
                      'original_name': 'Ferritin',
                      'raw_value': '75',
                      'numeric_value': 75.0,
                      'unit': 'ng/mL',
                    },
                  ],
                  'unconfirmed_markers': [],
                  'documents': [
                    {
                      'document_id': 'doc_ok_1',
                      'file_sha256': pdfSha,
                      'document_fingerprint': 'srv_fp_pdf',
                      'mime_type': 'application/pdf',
                      'status': 'processed',
                      'has_error': false,
                      'extracted_markers_count': 1,
                      'confirmed_markers_count': 1,
                      'requires_verification_count': 0,
                      'operation_id': 'op_batch_partial',
                    },
                    {
                      'document_id': 'doc_err_2',
                      'file_sha256': jpgSha,
                      'document_fingerprint': jpgSha,
                      'mime_type': 'image/jpeg',
                      'status': 'error',
                      'has_error': true,
                      'error_message': 'Gemini Vision timeout on page 2',
                      'extracted_markers_count': 0,
                      'confirmed_markers_count': 0,
                      'requires_verification_count': 0,
                      'operation_id': 'op_batch_partial',
                    },
                  ],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }

            // Call 2: Retry of ONLY the failed JPG file -> must have a NEW Idempotency-Key!
            if (idem == capturedIdemKeys.first) {
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'idempotency_key_payload_mismatch',
                    'message': 'Reused batch Idempotency-Key for single file retry!',
                  },
                }),
                409,
                headers: {'content-type': 'application/json'},
              );
            }

            return http.Response(
              json.encode({
                'cycle_id': 'cycle_lm',
                'patient_id': 'pat_lm',
                'operation_id': 'op_single_retry',
                'report_id': 'rep_single_retry',
                'document_fingerprint': jpgSha,
                'idempotency_key': idem,
                'idempotent_replay': false,
                'is_in_flight': false,
                'status': 'processed',
                'has_partial_errors': false,
                'processed_documents_count': 1,
                'failed_documents_count': 0,
                'ledger_version': 3,
                'extracted_count': 1,
                'confirmed_count': 1,
                'requires_verification_count': 0,
                'has_unreviewed_lab_changes': true,
                'markers': [
                  {
                    'marker_key': 'crp',
                    'original_name': 'CRP',
                    'raw_value': '1.2',
                    'numeric_value': 1.2,
                    'unit': 'mg/L',
                  },
                ],
                'confirmed_markers': [
                  {
                    'marker_key': 'crp',
                    'original_name': 'CRP',
                    'raw_value': '1.2',
                    'numeric_value': 1.2,
                    'unit': 'mg/L',
                  },
                ],
                'unconfirmed_markers': [],
                'documents': [
                  {
                    'document_id': 'doc_retried_2',
                    'file_sha256': jpgSha,
                    'document_fingerprint': jpgSha,
                    'mime_type': 'image/jpeg',
                    'status': 'processed',
                    'has_error': false,
                    'extracted_markers_count': 1,
                    'confirmed_markers_count': 1,
                    'requires_verification_count': 0,
                    'operation_id': 'op_single_retry',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/labs/state') {
            final obs1 = _labObs(
              observationId: 'obs_ferritin',
              markerKey: 'ferritin',
              displayName: 'Ferritin',
              value: 75.0,
              unit: 'ng/mL',
            );
            final obs2 = _labObs(
              observationId: 'obs_crp',
              markerKey: 'crp',
              displayName: 'CRP',
              value: 1.2,
              unit: 'mg/L',
            );
            final list = ocrPostCalls >= 2 ? [obs1, obs2] : [obs1];
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_lm',
                'patient_id': 'pat_lm',
                'ledger_version': ocrPostCalls >= 2 ? 3 : 2,
                'last_evaluated_ledger_version': 1,
                'has_unreviewed_lab_changes': true,
                'evaluation_status': 'pending',
                'evaluation_notice': '',
                'safety_notice': '',
                'active_markers': {
                  for (final o in list) o['marker_key'] as String: o,
                },
                'observations_history': list,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_lm'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;

        final files = [
          XFile.fromData(_validPdfBytes, name: 'good_page.pdf', path: 'good_page.pdf', mimeType: 'application/pdf'),
          XFile.fromData(_validJpegBytesA, name: 'failed_page.jpg', path: 'failed_page.jpg', mimeType: 'image/jpeg'),
        ];

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialFiles: files,
                managedByRootGate: true,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // L: Upload batch of 2 -> receives partial_success
        await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Upload'));
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(1), reason: 'No automatic retry on partial_success');
        // Dismiss dialog
        await tester.tap(find.byKey(const Key('labs_to_consilium_button')));
        await tester.pumpAndSettle();

        // Verify partial batch card shows both succeeded and failed document with error message
        expect(find.byKey(const Key('labs_partial_batch_summary_card')), findsOneWidget);
        expect(find.textContaining('good_page.pdf — Processed (1 confirmed'), findsOneWidget);
        expect(find.textContaining('failed_page.jpg — Failed: Gemini Vision timeout on page 2'), findsOneWidget);
        expect(vault.activeLabMarkers.containsKey('ferritin'), isTrue);

        // M: User taps "Retry Failed Document(s) Only" -> mints a NEW Idempotency-Key for the modified batch
        await tester.ensureVisible(find.byKey(const Key('labs_retry_failed_docs_btn')));
        await tester.tap(find.byKey(const Key('labs_retry_failed_docs_btn')));
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(2));
        expect(capturedIdemKeys.length, equals(2));
        expect(capturedIdemKeys[0], isNotNull);
        expect(capturedIdemKeys[1], isNotNull);
        expect(capturedIdemKeys[1], isNot(equals(capturedIdemKeys[0])),
            reason: 'Retrying subset of failed documents MUST mint a new Idempotency-Key');
        expect(vault.activeLabMarkers.containsKey('ferritin'), isTrue);
        expect(vault.activeLabMarkers.containsKey('crp'), isTrue);
      },
    );

    // -------------------------------------------------------------------------
    // P: HTTP 409 idempotency_key_payload_mismatch -> blocks automatic retry with old key
    // -------------------------------------------------------------------------
    testWidgets(
      'P: HTTP 409 idempotency_key_payload_mismatch blocks automatic retry and hides Retry Upload for the mismatched key',
      (tester) async {
        int labPosts = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            labPosts++;
            return http.Response(
              json.encode({
                'detail': {
                  'code': 'idempotency_key_payload_mismatch',
                  'message': 'Idempotency-Key was already used for a different batch signature',
                },
              }),
              409,
              headers: {
                'content-type': 'application/json',
                'x-aegis-error-code': 'idempotency_key_payload_mismatch',
              },
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_mismatch_p'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;

        final pdfFile = XFile.fromData(_validPdfBytes, name: 'conflict.pdf', path: 'conflict.pdf', mimeType: 'application/pdf');

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialFiles: [pdfFile],
                managedByRootGate: true,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Upload'));
        await tester.pumpAndSettle();

        expect(labPosts, equals(1));
        expect(find.textContaining('Idempotency-Key conflict (409)'), findsOneWidget);
        expect(find.byKey(const Key('labs_retry_upload_btn')), findsNothing,
            reason: 'Unsafe retry with mismatched Idempotency-Key must be blocked');
        expect(vault.pendingLabOcrOperation, isNotNull);
        expect(vault.pendingLabOcrOperation!.status, equals('mismatch_blocked'));
      },
    );

    // -------------------------------------------------------------------------
    // Q & R: Patient A -> Patient B isolation & Cycle 1 -> Neo Cycle 2 isolation
    // -------------------------------------------------------------------------
    test(
      'Q, R: PendingEcgOperation and PendingLabOcrOperation enforce strict Patient A -> Patient B and Cycle 1 -> Neo Cycle 2 isolation',
      () async {
        final vault = VaultService(storage: vaultStorage);
        await vault.initFuture;
        await vault.setActivePatientId('patient_A');

        await vault.savePendingEcgOperation(
          const PendingEcgOperation(
            patientId: 'patient_A',
            cycleId: 'cycle_1',
            operationId: 'op_ecg_a_c1',
            idempotencyKey: 'idem_ecg_a_c1',
            fileSha256: 'hash_ecg_a',
            filename: 'a_ecg.jpg',
            baselineIntakeVersion: 1,
            status: 'in_flight',
            startedAtUtc: '2026-11-19T08:00:00Z',
            updatedAtUtc: '2026-11-19T08:01:00Z',
          ),
          expectedPatientId: 'patient_A',
        );
        await vault.savePendingLabOcrOperation(
          const PendingLabOcrOperation(
            patientId: 'patient_A',
            cycleId: 'cycle_1',
            operationId: 'op_lab_a_c1',
            idempotencyKey: 'idem_lab_a_c1',
            batchFingerprint: 'fp_lab_a',
            fileHashes: ['fhash_1'],
            filenames: ['a_labs.pdf'],
            fileMimeTypes: ['application/pdf'],
            fileCount: 1,
            baselineKnown: true,
            baselineLedgerVersion: 1,
            baselineObservationIds: [],
            status: 'awaiting_user_review',
            startedAtUtc: '2026-11-19T08:00:00Z',
            updatedAtUtc: '2026-11-19T08:01:00Z',
          ),
          expectedPatientId: 'patient_A',
        );

        expect(vault.getPendingEcgOperationForCycle('cycle_1'), isNotNull);
        expect(vault.getPendingLabOcrOperationForCycle('cycle_1'), isNotNull);
        // R1: Querying for Neo cycle_2 returns null
        expect(vault.getPendingEcgOperationForCycle('cycle_2_neo'), isNull);
        expect(vault.getPendingLabOcrOperationForCycle('cycle_2_neo'), isNull);

        // Q: Switch to Patient B -> synchronous memory purge & zero leakage
        await vault.setActivePatientId('patient_B');
        expect(vault.pendingEcgOperation, isNull);
        expect(vault.pendingLabOcrOperation, isNull);
        expect(vault.getPendingEcgOperationForCycle('cycle_1'), isNull);
        expect(vault.getPendingLabOcrOperationForCycle('cycle_1'), isNull);

        // Switch back to Patient A -> restored from Patient A's encrypted vault
        await vault.setActivePatientId('patient_A');
        expect(vault.getPendingEcgOperationForCycle('cycle_1')?.idempotencyKey, equals('idem_ecg_a_c1'));
        expect(vault.getPendingLabOcrOperationForCycle('cycle_1')?.idempotencyKey, equals('idem_lab_a_c1'));

        // R2: Transition Patient A to Neo Cycle 2 -> old Cycle 1 pending ECG & Lab OCR operations are cleared
        await vault.prepareForNeoReassessment(
          newCycleId: 'cycle_2_neo',
          previousCycleId: 'cycle_1',
          expectedPatientId: 'patient_A',
        );
        expect(vault.pendingEcgOperation, isNull);
        expect(vault.pendingLabOcrOperation, isNull);
      },
    );

    // -------------------------------------------------------------------------
    // S: Backward compatibility with legacy PendingEcgOperation & PendingLabOcrOperation
    //    records saved before C2-D3.3 (without idempotency_key)
    // -------------------------------------------------------------------------
    test(
      'S: Legacy PendingEcgOperation and PendingLabOcrOperation records without idempotency_key deserialize safely with null idempotencyKey (never fabricating a fake key)',
      () {
        final legacyEcgJson = <String, dynamic>{
          'patient_id': 'pat_legacy',
          'cycle_id': 'cycle_legacy',
          'operation_id': 'ecg_legacy_op_1',
          'file_sha256': 'legacy_sha256_abc',
          'filename': 'legacy_ecg.jpg',
          'baseline_intake_version': 1,
          'status': 'uncertain_timeout',
          'started_at_utc': '2026-11-18T10:00:00Z',
          'updated_at_utc': '2026-11-18T10:01:00Z',
        };

        final parsedEcg = PendingEcgOperation.fromJson(legacyEcgJson);
        expect(parsedEcg, isNotNull);
        expect(parsedEcg!.patientId, equals('pat_legacy'));
        expect(parsedEcg.operationId, equals('ecg_legacy_op_1'));
        expect(parsedEcg.fileSha256, equals('legacy_sha256_abc'));
        expect(parsedEcg.idempotencyKey, isNull,
            reason: 'Must NOT fabricate a fake Idempotency-Key for legacy pending ECG records');
        expect(parsedEcg.toJson().containsKey('idempotency_key'), isFalse);

        final legacyLabJson = <String, dynamic>{
          'patient_id': 'pat_legacy',
          'cycle_id': 'cycle_legacy',
          'operation_id': 'lab_legacy_op_1',
          'batch_fingerprint': 'legacy_batch_fp_xyz',
          'filenames': ['legacy_report.pdf'],
          'file_count': 1,
          'baseline_known': true,
          'baseline_ledger_version': 2,
          'baseline_observation_ids': ['obs_1'],
          'status': 'uncertain_timeout',
          'started_at_utc': '2026-11-18T10:00:00Z',
          'updated_at_utc': '2026-11-18T10:01:00Z',
        };

        final parsedLab = PendingLabOcrOperation.fromJson(legacyLabJson);
        expect(parsedLab, isNotNull);
        expect(parsedLab!.patientId, equals('pat_legacy'));
        expect(parsedLab.operationId, equals('lab_legacy_op_1'));
        expect(parsedLab.batchFingerprint, equals('legacy_batch_fp_xyz'));
        expect(parsedLab.idempotencyKey, isNull,
            reason: 'Must NOT fabricate a fake Idempotency-Key for legacy pending Lab OCR records');
        expect(parsedLab.toJson().containsKey('idempotency_key'), isFalse);
      },
    );
  });
}
