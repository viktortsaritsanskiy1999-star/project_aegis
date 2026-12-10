// ignore_for_file: depend_on_referenced_packages
import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:image_picker/image_picker.dart';
import 'package:provider/provider.dart';

import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_prompt04',
  List<String> scopes = const [
    'cascade:intake',
    'cascade:run',
    'cycle:read',
    'reports:read',
  ],
}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(
        utf8.encode(
          json.encode({
            'sub': patientId,
            'patient_id': patientId,
            'device_id': deviceId,
            'did': deviceId,
            'scope': scopes.join(' '),
            'scopes': scopes,
            'type': 'access',
            'jti': 'jti_${DateTime.now().microsecondsSinceEpoch}',
            'exp': DateTime.now()
                    .add(const Duration(hours: 1))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.signature_prompt04';
}

Uint8List _distinctFakeJpegBytes(int seed) {
  return Uint8List.fromList([
    0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46,
    0x49, 0x46, 0x00, 0x01, 0x01, 0x01, 0x00, 0x60,
    0x00, 0x60, 0x00, seed & 0xFF, (seed * 7) & 0xFF, 0xFF, 0xD9,
  ]);
}

Map<String, dynamic> _ecgResponseJson({
  required String cycleId,
  required String patientId,
  required int intakeVersion,
  required String imageHash,
  int? attemptsUsed,
  int attemptsMax = 3,
  bool idempotentReplay = false,
  String quality = 'good',
}) {
  final used = attemptsUsed ?? intakeVersion;
  return {
    'cycle_id': cycleId,
    'patient_id': patientId,
    'report_id': 'rep_ecg_${cycleId}_v$intakeVersion',
    'status': 'processed',
    'intake_version': intakeVersion,
    'image_hash': imageHash,
    'idempotent_replay': idempotentReplay,
    'recording_type': 'single_lead_smartwatch',
    'recording_quality': quality,
    'created_at_utc': '2026-12-10T08:00:00.000000+00:00',
    'primary_consilium_concluded': false,
    'telemetry_ecg_attempts_used': used,
    'telemetry_ecg_attempts_max': attemptsMax,
    'telemetry_ecg_attempts_remaining':
        (attemptsMax - used) < 0 ? 0 : (attemptsMax - used),
    'privacy_notice':
        'Electrocardiogram securely accepted and analyzed on the server under server_only privacy level.',
  };
}

Widget _buildApp({
  required GlobalKey<SmartWatchImportScreenState> screenKey,
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  XFile? initialEcgFile,
  VoidCallback? onNavigateToAtlas,
}) {
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
    ],
    child: MaterialApp(
      home: SmartWatchImportScreen(
        key: screenKey,
        apiClient: apiClient,
        authSessionManager: authManager,
        initialEcgFile: initialEcgFile,
        onNavigateToAtlas: onNavigateToAtlas,
      ),
    ),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage memoryVaultStorage;
  late InMemoryAuthTokenStorage memoryAuthStorage;

  setUp(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    memoryVaultStorage = InMemoryVaultStorage();
    memoryAuthStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(memoryVaultStorage);
  });

  tearDown(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  Future<({VaultService vault, AuthSessionManager auth})> seedSession({
    required AegisApiClient apiClient,
    required String patientId,
    required String cycleId,
  }) async {
    final auth = AuthSessionManager(
      apiClient: apiClient,
      storage: memoryAuthStorage,
    );
    final vault = VaultService(
      storage: memoryVaultStorage,
      authSessionManager: auth,
    );
    await vault.initFuture;
    auth.setSessionForTesting(
      AuthSession(
        accessToken: _buildTestJwt(patientId: patientId),
        refreshToken: 'refresh_$patientId',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 1)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        patientId: patientId,
        deviceId: 'dev_prompt04',
        scope: 'cascade:intake cycle:read reports:read',
      ),
      status: AuthSessionStatus.authenticated,
    );
    await vault.setActivePatientId(patientId);
    await vault.syncOnboardingStateFromServerStatus(
      ClientCascadeStatusResponse(
        patientId: patientId,
        deviceId: 'dev_prompt04',
        hasActiveCycle: true,
        activeCycleId: cycleId,
        hasPreparatoryAnamnesis: true,
      ),
      expectedPatientId: patientId,
    );
    return (vault: vault, auth: auth);
  }

  group('PROMPT-04 — Authoritative 3-Attempt Telemetry ECG Limit & Unrelated Image Flow', () {
    testWidgets(
      '1. Displays remaining attempts from server, accepts 3 ECGs, blocks 4th before network call, and preserves identical SHA-256 replay',
      (tester) async {
        const patientId = 'pat_p04_ui_1';
        const cycleId = 'cyc_p04_ui_1';

        final img1Bytes = _distinctFakeJpegBytes(1);
        final img2Bytes = _distinctFakeJpegBytes(2);
        final img3Bytes = _distinctFakeJpegBytes(3);
        final img4Bytes = _distinctFakeJpegBytes(4);
        final hash1 = sha256BytesHex(img1Bytes);
        final hash2 = sha256BytesHex(img2Bytes);
        final hash3 = sha256BytesHex(img3Bytes);

        int postUploadCalls = 0;
        int serverAttemptsUsed = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': patientId,
                'device_id': 'dev_prompt04',
                'has_active_cycle': true,
                'active_cycle_id': cycleId,
                'has_preparatory_ecg': serverAttemptsUsed > 0,
                'preparatory_ecg_version':
                    serverAttemptsUsed == 0 ? null : serverAttemptsUsed,
                'telemetry_ecg_attempts_used': serverAttemptsUsed,
                'telemetry_ecg_attempts_max': 3,
                'telemetry_ecg_attempts_remaining': 3 - serverAttemptsUsed,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/ecg') {
            postUploadCalls++;
            if (postUploadCalls <= 3) {
              serverAttemptsUsed = postUploadCalls;
              final h = [hash1, hash2, hash3][postUploadCalls - 1];
              return http.Response(
                json.encode(
                  _ecgResponseJson(
                    cycleId: cycleId,
                    patientId: patientId,
                    intakeVersion: postUploadCalls,
                    imageHash: h,
                    attemptsUsed: serverAttemptsUsed,
                  ),
                ),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            // Identical replay of photo #2 after 3/3 reached
            return http.Response(
              json.encode(
                _ecgResponseJson(
                  cycleId: cycleId,
                  patientId: patientId,
                  intakeVersion: 2,
                  imageHash: hash2,
                  attemptsUsed: 3,
                  idempotentReplay: true,
                ),
              ),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 404);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final seeded = await seedSession(
          apiClient: apiClient,
          patientId: patientId,
          cycleId: cycleId,
        );

        final screenKey = GlobalKey<SmartWatchImportScreenState>();
        await tester.pumpWidget(
          _buildApp(
            screenKey: screenKey,
            apiClient: apiClient,
            authManager: seeded.auth,
            vaultService: seeded.vault,
          ),
        );
        await tester.pumpAndSettle();

        // Initial authoritative server quota shows 3 of 3 remaining
        expect(find.text('ECG analysis attempts left: 3 of 3'), findsOneWidget);

        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(img1Bytes, name: 'ecg1.jpg', mimeType: 'image/jpeg'),
        );
        await tester.pumpAndSettle();
        expect(find.text('ECG analysis attempts left: 2 of 3'), findsOneWidget);

        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(img2Bytes, name: 'ecg2.jpg', mimeType: 'image/jpeg'),
        );
        await tester.pumpAndSettle();
        expect(find.text('ECG analysis attempts left: 1 of 3'), findsOneWidget);

        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(img3Bytes, name: 'ecg3.jpg', mimeType: 'image/jpeg'),
        );
        await tester.pumpAndSettle();
        expect(postUploadCalls, 3);
        expect(find.byKey(const Key('baseline_ecg_limit_notice')), findsOneWidget);
        expect(screenKey.currentState!.currentEcgStatus, BaselineEcgStatus.verified);

        // 4th distinct photo MUST be blocked cleanly BEFORE any POST call
        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(img4Bytes, name: 'ecg4.jpg', mimeType: 'image/jpeg'),
        );
        await tester.pumpAndSettle();
        expect(postUploadCalls, 3);
        expect(screenKey.currentState!.currentEcgStatus, BaselineEcgStatus.verified);
        expect(find.textContaining('ECG Intake Record (v3)'), findsOneWidget);

        // Identical SHA-256 replay of photo #2 still reaches server idempotently!
        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(img2Bytes, name: 'ecg2_dup.jpg', mimeType: 'image/jpeg'),
        );
        await tester.pumpAndSettle();
        expect(postUploadCalls, 4);
        expect(screenKey.currentState!.currentEcgStatus, BaselineEcgStatus.verified);

        apiClient.close();
        seeded.auth.dispose();
        seeded.vault.dispose();
      },
    );

    testWidgets(
      '2. Three unrelated images exhaust limit (0 saved ECGs), persists after reopen, and patient can continue telemetry without ECG',
      (tester) async {
        const patientId = 'pat_p04_3unrel_ui';
        const cycleId = 'cyc_p04_3unrel_ui';
        int postUploadCalls = 0;
        int serverAttemptsUsed = 0;
        bool navigatedToAtlas = false;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': patientId,
                'device_id': 'dev_prompt04',
                'has_active_cycle': true,
                'active_cycle_id': cycleId,
                'has_preparatory_ecg': false,
                'preparatory_ecg_version': null,
                'telemetry_ecg_attempts_used': serverAttemptsUsed,
                'telemetry_ecg_attempts_max': 3,
                'telemetry_ecg_attempts_remaining': 3 - serverAttemptsUsed,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/ecg') {
            postUploadCalls++;
            serverAttemptsUsed++;
            return http.Response(
              json.encode({
                'detail': {
                  'code': 'ecg_unrelated_image',
                  'message':
                      'The uploaded image does not appear to contain an electrocardiogram (ECG) recording.',
                  'cycle_id': cycleId,
                  'attempts_used': serverAttemptsUsed,
                  'attempts_max': 3,
                  'attempts_remaining': 3 - serverAttemptsUsed,
                }
              }),
              400,
              headers: {
                'content-type': 'application/json',
                'x-aegis-error-code': 'ecg_unrelated_image',
              },
            );
          }
          return http.Response('{}', 404);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final seeded = await seedSession(
          apiClient: apiClient,
          patientId: patientId,
          cycleId: cycleId,
        );

        final screenKey = GlobalKey<SmartWatchImportScreenState>();
        await tester.pumpWidget(
          _buildApp(
            screenKey: screenKey,
            apiClient: apiClient,
            authManager: seeded.auth,
            vaultService: seeded.vault,
            onNavigateToAtlas: () => navigatedToAtlas = true,
          ),
        );
        await tester.pumpAndSettle();

        // 3 unrelated images exhaust all 3 attempts
        for (int i = 1; i <= 3; i++) {
          await screenKey.currentState!.submitEcgFileForTesting(
            XFile.fromData(
              _distinctFakeJpegBytes(40 + i),
              name: 'cat_$i.jpg',
              mimeType: 'image/jpeg',
            ),
          );
          await tester.pumpAndSettle();
        }
        expect(postUploadCalls, 3);
        expect(seeded.vault.ecgRecords, isEmpty);
        expect(seeded.vault.latestEcgRecord, isNull);
        expect(find.byKey(const Key('baseline_ecg_limit_notice')), findsOneWidget);
        expect(find.textContaining('continue telemetry without ECG'), findsOneWidget);

        // 4th attempt is blocked BEFORE network call
        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(
            _distinctFakeJpegBytes(99),
            name: 'ecg_4th.jpg',
            mimeType: 'image/jpeg',
          ),
        );
        await tester.pumpAndSettle();
        expect(postUploadCalls, 3);

        // Reopen screen (fresh widget state, authoritative server reports 3/3 used & 0 ECGs)
        final reopenedKey = GlobalKey<SmartWatchImportScreenState>();
        await tester.pumpWidget(
          _buildApp(
            screenKey: reopenedKey,
            apiClient: apiClient,
            authManager: seeded.auth,
            vaultService: seeded.vault,
            onNavigateToAtlas: () => navigatedToAtlas = true,
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('baseline_ecg_limit_notice')), findsOneWidget);
        await reopenedKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(
            _distinctFakeJpegBytes(100),
            name: 'ecg_after_reopen.jpg',
            mimeType: 'image/jpeg',
          ),
        );
        await tester.pumpAndSettle();
        expect(postUploadCalls, 3);

        // Patient fills required baseline vitals and continues telemetry WITHOUT ECG!
        await tester.enterText(
            find.byKey(const Key('baseline_sys_input')), '120');
        await tester.enterText(
            find.byKey(const Key('baseline_dia_input')), '80');
        await tester.enterText(
            find.byKey(const Key('baseline_pulse_input')), '64');
        await tester.enterText(
            find.byKey(const Key('baseline_spo2_input')), '98');
        await tester.pumpAndSettle();

        await tester.ensureVisible(
            find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();

        expect(
            find.byKey(const Key('continue_without_ecg_modal')), findsOneWidget);
        await tester.tap(find.byKey(const Key('ecg_optional_modal_yes_button')));
        await tester.pumpAndSettle();

        expect(navigatedToAtlas, isTrue);
        expect(seeded.vault.latestEcgRecord, isNull);
        expect(seeded.vault.ecgRecords, isEmpty);

        apiClient.close();
        seeded.auth.dispose();
        seeded.vault.dispose();
      },
    );

    testWidgets(
      '3. Unrelated image after valid ECG preserves valid ECG, updates remaining attempts, and cycle switch resets to 3',
      (tester) async {
        const patientId = 'pat_p04_mixed_ui';
        const cycle1 = 'cyc_p04_mixed_1';
        const cycle2 = 'cyc_p04_mixed_2';
        final validBytes = _distinctFakeJpegBytes(11);
        final catBytes = _distinctFakeJpegBytes(77);
        final c2Bytes = _distinctFakeJpegBytes(201);
        int uploadAttempt = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': patientId,
                'device_id': 'dev_prompt04',
                'has_active_cycle': true,
                'active_cycle_id': cycle1,
                'has_preparatory_ecg': false,
                'telemetry_ecg_attempts_used': 0,
                'telemetry_ecg_attempts_max': 3,
                'telemetry_ecg_attempts_remaining': 3,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/ecg') {
            uploadAttempt++;
            if (uploadAttempt == 1) {
              return http.Response(
                json.encode(
                  _ecgResponseJson(
                    cycleId: cycle1,
                    patientId: patientId,
                    intakeVersion: 1,
                    imageHash: sha256BytesHex(validBytes),
                    attemptsUsed: 1,
                  ),
                ),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (uploadAttempt == 2) {
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'ecg_unrelated_image',
                    'message':
                        'The submitted image does not appear to be an electrocardiogram (ECG) recording.',
                    'cycle_id': cycle1,
                    'attempts_used': 2,
                    'attempts_max': 3,
                    'attempts_remaining': 1,
                  }
                }),
                400,
                headers: {
                  'content-type': 'application/json',
                  'x-aegis-error-code': 'ecg_unrelated_image',
                },
              );
            }
            return http.Response(
              json.encode(
                _ecgResponseJson(
                  cycleId: cycle2,
                  patientId: patientId,
                  intakeVersion: 1,
                  imageHash: sha256BytesHex(c2Bytes),
                  attemptsUsed: 1,
                ),
              ),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 404);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final seeded = await seedSession(
          apiClient: apiClient,
          patientId: patientId,
          cycleId: cycle1,
        );

        final screenKey = GlobalKey<SmartWatchImportScreenState>();
        await tester.pumpWidget(
          _buildApp(
            screenKey: screenKey,
            apiClient: apiClient,
            authManager: seeded.auth,
            vaultService: seeded.vault,
          ),
        );
        await tester.pumpAndSettle();

        // Attempt 1: valid ECG -> Verified, 2 of 3 left
        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(validBytes, name: 'valid.jpg', mimeType: 'image/jpeg'),
        );
        await tester.pumpAndSettle();
        expect(screenKey.currentState!.currentEcgStatus, BaselineEcgStatus.verified);
        expect(find.text('ECG analysis attempts left: 2 of 3'), findsOneWidget);

        // Attempt 2: unrelated photo -> Verified ECG preserved, 1 of 3 left
        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(catBytes, name: 'cat.jpg', mimeType: 'image/jpeg'),
        );
        await tester.pumpAndSettle();
        expect(screenKey.currentState!.currentEcgStatus, BaselineEcgStatus.verified);
        expect(find.textContaining('ECG Intake Record (v1)'), findsOneWidget);
        expect(find.text('ECG analysis attempts left: 1 of 3'), findsOneWidget);

        // Switch to cycle 2 (NEO) -> fresh 3-attempt budget!
        await seeded.vault.syncOnboardingStateFromServerStatus(
          const ClientCascadeStatusResponse(
            patientId: patientId,
            deviceId: 'dev_prompt04',
            hasActiveCycle: true,
            activeCycleId: cycle2,
            hasPreparatoryAnamnesis: true,
            isNeoReassessment: true,
          ),
          expectedPatientId: patientId,
        );
        await tester.pumpAndSettle();

        await screenKey.currentState!.submitEcgFileForTesting(
          XFile.fromData(c2Bytes, name: 'c2.jpg', mimeType: 'image/jpeg'),
        );
        await tester.pumpAndSettle();
        expect(uploadAttempt, 3);
        expect(find.text('ECG analysis attempts left: 2 of 3'), findsOneWidget);

        apiClient.close();
        seeded.auth.dispose();
        seeded.vault.dispose();
      },
    );
  });
}
