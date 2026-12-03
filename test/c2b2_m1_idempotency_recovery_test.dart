// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/widgets/anamnesis_obsidian_ui.dart';

const String _testScopes =
    'vitals:read vitals:write cycle:read cascade:intake cascade:run reports:read chat:read chat:write';

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c2b2_01',
}) {
  final headerJson = json.encode({'alg': 'HS256', 'typ': 'JWT'});
  final payloadJson = json.encode({
    'sub': patientId,
    'patient_id': patientId,
    'did': deviceId,
    'scope': _testScopes,
    'type': 'access',
  });
  final h = base64Url.encode(utf8.encode(headerJson)).replaceAll('=', '');
  final p = base64Url.encode(utf8.encode(payloadJson)).replaceAll('=', '');
  const s = 'c2lnbmF0dXJlX2MyYjJfdGVzdA';
  return '$h.$p.$s';
}

AuthSession _buildAuthSession({
  required String patientId,
  String deviceId = 'dev_c2b2_01',
}) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId, deviceId: deviceId),
    expiresIn: 1800,
    expiresAt: now.add(const Duration(minutes: 30)),
    refreshToken: 'refresh_$patientId',
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope: _testScopes,
  );
}

void _seedAll17CardsForFinish(VaultService vault, {String weight = '78'}) {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  vault.saveAnamnesis('gender', 'Male');
  vault.saveAnamnesis('age', '35');
  vault.saveAnamnesis('height', '180');
  vault.saveAnamnesis('weight', weight);
  vault.saveAnamnesis('nicotine_status', 'Never');
  vault.saveAnamnesis('alcohol_status', 'Never');
  vault.saveAnamnesis('spec_factors', 'None');
  vault.saveAnamnesis('sleep_quality', 'Normal');
  vault.saveAnamnesis('diet_types', 'Balanced');
  vault.saveAnamnesis('diet_habits', 'Regular');
  vault.saveAnamnesis('gi_signals', 'None');
  vault.saveAnamnesis('work_type', 'Office');
  vault.saveAnamnesis('work_schedule', '5/2');
  vault.saveAnamnesis('sport_level', 'Moderate');
  vault.saveAnamnesis('chronic_diseases', 'None');
  vault.saveAnamnesis('recent_illness', 'None');
  vault.saveAnamnesis('critical_infections', 'No chronic infections (Negative)');
  vault.saveAnamnesis('heredity_risks', 'Nothing serious');
  vault.saveAnamnesis('medications_status', 'No');
  vault.saveAnamnesis('medications', 'No');
}

Map<String, dynamic> _buildStatusJson({
  required String patientId,
  String deviceId = 'dev_c2b2_01',
  bool hasActiveCycle = false,
  String? activeCycleId,
  String? activeCycleStatus,
  bool hasPreparatoryAnamnesis = false,
  bool isM1InFlight = false,
  int? preparatoryAnamnesisVersion,
  String? preparatoryAnamnesisPayloadHash,
  String? inFlightM1PayloadHash,
  String? m1LeaseExpiresAtUtc,
  bool isPrimaryConsiliumCompleted = false,
  bool isNeoReassessment = false,
  String? reassessmentStatus,
}) {
  return {
    'patient_id': patientId,
    'device_id': deviceId,
    'has_active_cycle': hasActiveCycle,
    if (activeCycleId != null) 'active_cycle_id': activeCycleId,
    if (activeCycleStatus != null) 'active_cycle_status': activeCycleStatus,
    'has_preparatory_anamnesis': hasPreparatoryAnamnesis,
    'has_preparatory_labs': false,
    'has_preparatory_ecg': false,
    'is_primary_consilium_completed': isPrimaryConsiliumCompleted,
    'has_unreviewed_lab_changes': false,
    'is_weekly_consilium_completed': false,
    'can_start_next_sprint': false,
    'has_unanswered_routine_question': false,
    'routine_question_reminders_count': 0,
    'can_send_routine_reminder': false,
    'has_active_referral': false,
    'referral_status': {
      'has_active_referral': false,
      'status': 'none',
      'document_generation_state': 'none',
      'target_specialties': <String>[],
    },
    'is_neo_reassessment': isNeoReassessment,
    if (reassessmentStatus != null) 'reassessment_status': reassessmentStatus,
    'is_m1_in_flight': isM1InFlight,
    if (preparatoryAnamnesisVersion != null)
      'preparatory_anamnesis_version': preparatoryAnamnesisVersion,
    if (preparatoryAnamnesisPayloadHash != null)
      'preparatory_anamnesis_payload_hash': preparatoryAnamnesisPayloadHash,
    if (inFlightM1PayloadHash != null)
      'in_flight_m1_payload_hash': inFlightM1PayloadHash,
    if (m1LeaseExpiresAtUtc != null)
      'm1_lease_expires_at_utc': m1LeaseExpiresAtUtc,
  };
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;

  setUp(() {
    SharedPreferences.resetStatic();
    SharedPreferences.setMockInitialValues({});
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
    vaultStorage = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(vaultStorage);
  });

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  Future<({
    VaultService vault,
    AuthSessionManager authManager,
    AegisApiClient apiClient,
  })> createHarness(
    http.Client mockHttpClient, {
    String patientId = 'pat_c2b2_01',
    Duration? timeout,
    bool seedCards = true,
  }) async {
    final apiClient = AegisApiClient(
      baseUrl: 'http://127.0.0.1:8080',
      timeout: timeout,
      client: mockHttpClient,
    );
    final authManager = AuthSessionManager(
      apiClient: apiClient,
      storage: InMemoryAuthTokenStorage(),
    );
    await authManager.initialize();
    authManager.setSessionForTesting(
      _buildAuthSession(patientId: patientId),
      status: AuthSessionStatus.authenticated,
    );
    final vault = VaultService(
      storage: vaultStorage,
      authSessionManager: authManager,
    );
    await vault.initFuture;
    await vault.setActivePatientId(patientId);
    if (seedCards) {
      _seedAll17CardsForFinish(vault);
      await vault.flushPendingWrites(patientId: patientId);
    }
    return (vault: vault, authManager: authManager, apiClient: apiClient);
  }

  group('C2-B.2 Flutter M1 Idempotency & Safe Recovery', () {
    test('1 & 14. First FINISH without known cycleId sends opaque patient-bound Idempotency-Key and preserves exact key on retry', () async {
      final List<Map<String, String>> observedHeaders = [];
      final List<Map<String, dynamic>> observedBodies = [];
      int intakeCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_key_1',
                hasActiveCycle: false,
                hasPreparatoryAnamnesis: false,
                isM1InFlight: false,
              ),
            ),
            200,
          );
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          observedHeaders.add(Map<String, String>.from(request.headers));
          observedBodies.add(
            Map<String, dynamic>.from(json.decode(request.body) as Map),
          );
          if (intakeCalls == 1) {
            throw TimeoutException('Network timeout before response received');
          }
          final canonicalHash = VaultService.computeCanonicalM1AnswersHash(
            Map<String, dynamic>.from(
              (json.decode(request.body) as Map)['answers'] as Map,
            ),
          );
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_srv_001',
              'status': 'processed',
              'intake_version': 1,
              'created_at_utc': '2026-11-19T06:00:00Z',
              'payload_hash': canonicalHash,
              'idempotent_replay': false,
              'privacy_notice': 'Blind mode',
            }),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_key_1');
      expect(h.vault.anamnesisCycleId, isNull);
      expect(h.vault.activeOnboardingCycleId, isNull);

      // 1st attempt: times out without known cycleId
      final r1 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r1.isSuccess, isFalse);
      expect(r1.status, AnamnesisSyncStatus.offline);
      expect(h.vault.hasPendingM1Submission, isTrue);

      final String? savedKeyAfterTimeout = h.vault.pendingM1IdempotencyKey;
      expect(savedKeyAfterTimeout, isNotNull);
      expect(savedKeyAfterTimeout!.startsWith('m1_'), isTrue);
      expect(savedKeyAfterTimeout.length, lessThanOrEqualTo(128));
      // Must NOT contain raw PHI / medical answers or raw patientId
      expect(savedKeyAfterTimeout.contains('pat_key_1'), isFalse);
      expect(savedKeyAfterTimeout.contains('Balanced'), isFalse);
      // SharedPreferences must NOT contain pending M1 key or medical snapshot
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.getKeys(), isEmpty);

      // Body never contains cycle_id on client intake request
      expect(observedBodies[0].containsKey('cycle_id'), isFalse);
      expect(observedHeaders[0]['Idempotency-Key'], equals(savedKeyAfterTimeout));

      // 2nd attempt (retry with unchanged answers): preserves exact same Idempotency-Key!
      final r2 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r2.isSuccess, isTrue);
      expect(r2.status, AnamnesisSyncStatus.synced);
      expect(r2.response!.cycleId, equals('cycle_srv_001'));
      expect(intakeCalls, equals(2));
      expect(observedHeaders[1]['Idempotency-Key'], equals(savedKeyAfterTimeout));
      expect(h.vault.hasPendingM1Submission, isFalse);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    testWidgets('2, 3, 4, 5 & 15. 10 rapid FINISH taps, HTTP 409 m1_in_flight with Retry-After, bounded status polling without generic error, then recovery with 0 extra POSTs', (tester) async {
      tester.view.physicalSize = const Size(1080, 2400);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(() => tester.view.resetPhysicalSize());

      int intakeCalls = 0;
      int statusCalls = 0;
      String? expectedHash;
      final List<String> sentKeys = [];

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          final key = request.headers['Idempotency-Key'] ?? '';
          sentKeys.add(key);
          final bodyMap = json.decode(request.body) as Map<String, dynamic>;
          expectedHash = VaultService.computeCanonicalM1AnswersHash(
            Map<String, dynamic>.from(bodyMap['answers'] as Map),
          );
          return http.Response(
            json.encode({
              'detail': {
                'code': 'm1_in_flight',
                'error': 'm1_in_flight',
                'reason': 'm1_in_flight',
                'message': 'Anamnesis M1 synthesis is currently in flight.',
                'cycle_id': 'cycle_inflight_01',
                'in_flight': true,
                'same_payload': true,
                'payload_hash': expectedHash,
                'in_flight_payload_hash': expectedHash,
                'target_version': 1,
                'expires_at_utc': '2026-11-19T06:05:00Z',
                'retry_after_seconds': 3,
              }
            }),
            409,
            headers: {
              'Retry-After': '3',
              'X-Aegis-Error-Code': 'm1_in_flight',
              'content-type': 'application/json',
            },
          );
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          statusCalls++;
          final bool done = statusCalls >= 3; // 2x in_flight, 3rd completed
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_inflight_ui',
                hasActiveCycle: true,
                activeCycleId: 'cycle_inflight_01',
                activeCycleStatus: 'active',
                isM1InFlight: !done,
                hasPreparatoryAnamnesis: done,
                preparatoryAnamnesisVersion: done ? 1 : null,
                preparatoryAnamnesisPayloadHash: done ? expectedHash : null,
                inFlightM1PayloadHash: done ? null : expectedHash,
                m1LeaseExpiresAtUtc: done ? null : '2026-11-19T06:05:00Z',
              ),
            ),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_inflight_ui');
      int onM1CompletedCalls = 0;

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: h.vault),
            ChangeNotifierProvider<AuthSessionManager>.value(value: h.authManager),
            Provider<AegisApiClient>.value(value: h.apiClient),
          ],
          child: MaterialApp(
            home: AnamnesisScreen(
              initialPage: 16,
              onM1Completed: () => onM1CompletedCalls++,
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // 10 rapid FINISH taps -> only 1 POST issued, Back & PopScope locked
      for (int i = 0; i < 10; i++) {
        await tester.tap(find.byKey(const Key('meds_finish_button')));
        await tester.pump(const Duration(milliseconds: 5));
      }
      await tester.pump(const Duration(milliseconds: 20));

      expect(intakeCalls, equals(1));
      expect(sentKeys.length, equals(1));
      expect(find.byKey(const Key('meds_finish_loading_indicator')), findsOneWidget);
      expect(find.byKey(const Key('anamnesis_in_flight_banner')), findsOneWidget);
      // Must NOT show ordinary red error banner on m1_in_flight
      expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);
      expect(
        tester.widget<PopScope<dynamic>>(find.byWidgetPredicate((w) => w is PopScope)).canPop,
        isFalse,
      );
      expect(
        tester.widget<AnamnesisStepHeader>(find.byType(AnamnesisStepHeader)).onBack,
        isNull,
      );

      // Advance FakeAsync for Retry-After=3s -> Poll #1 (is_m1_in_flight=true)
      await tester.pump(const Duration(seconds: 3));
      expect(statusCalls, equals(1));
      expect(intakeCalls, equals(1)); // Never re-POSTed!
      expect(find.byKey(const Key('anamnesis_in_flight_banner')), findsOneWidget);
      expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);

      // Poll #2 (is_m1_in_flight=true)
      await tester.pump(const Duration(seconds: 3));
      expect(statusCalls, equals(2));
      expect(intakeCalls, equals(1));

      // Poll #3 (is_m1_in_flight=false, has_preparatory_anamnesis=true) -> completes recovery!
      await tester.pump(const Duration(seconds: 3));
      await tester.pumpAndSettle();

      expect(statusCalls, equals(3));
      expect(intakeCalls, equals(1)); // Strictly ZERO duplicate AI calls!
      expect(h.vault.isAnamnesisSynced, isTrue);
      expect(h.vault.anamnesisCycleId, equals('cycle_inflight_01'));
      expect(h.vault.hasPendingM1Submission, isFalse);
      expect(onM1CompletedCalls, equals(1));
      expect(find.byType(SmartWatchImportScreen), findsOneWidget);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    test('6. HTTP 200 idempotent_replay=true & X-Aegis-Idempotent-Replay header handled cleanly', () async {
      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          final bodyMap = json.decode(request.body) as Map<String, dynamic>;
          final hash = VaultService.computeCanonicalM1AnswersHash(
            Map<String, dynamic>.from(bodyMap['answers'] as Map),
          );
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_replay_200',
              'status': 'processed',
              'intake_version': 1,
              'created_at_utc': '2026-11-19T06:01:00Z',
              'payload_hash': hash,
              'idempotent_replay': true,
              'privacy_notice': 'Blind mode',
            }),
            200,
            headers: {
              'X-Aegis-Idempotent-Replay': 'true',
              'content-type': 'application/json',
            },
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_replay');
      final res = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(res.isSuccess, isTrue);
      expect(res.response!.idempotentReplay, isTrue);
      expect(res.response!.cycleId, equals('cycle_replay_200'));
      expect(res.response!.payloadHash, isNotNull);
      expect(h.vault.isAnamnesisSynced, isTrue);
      expect(h.vault.anamnesisPayloadHash, equals(res.response!.payloadHash));
      expect(h.vault.hasPendingM1Submission, isFalse);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    test('7 & 8. Network timeout followed by GET status recovery vs temporary GET status unavailability (uncertain state, no blind POST)', () async {
      int intakeCalls = 0;
      int statusCalls = 0;
      bool statusUnavailable = true;
      String? recordedHash;
      final List<String> sentKeys = [];

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          sentKeys.add(request.headers['Idempotency-Key'] ?? '');
          final bodyMap = json.decode(request.body) as Map<String, dynamic>;
          recordedHash = VaultService.computeCanonicalM1AnswersHash(
            Map<String, dynamic>.from(bodyMap['answers'] as Map),
          );
          throw TimeoutException('Simulated M1 timeout');
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          statusCalls++;
          if (statusUnavailable) {
            return http.Response(
              json.encode({'detail': 'Temporary gateway unavailable'}),
              503,
            );
          }
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_status_err',
                hasActiveCycle: true,
                activeCycleId: 'cycle_recovered_after_503',
                activeCycleStatus: 'active',
                hasPreparatoryAnamnesis: true,
                isM1InFlight: false,
                preparatoryAnamnesisVersion: 1,
                preparatoryAnamnesisPayloadHash: recordedHash,
              ),
            ),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_status_err');

      // 1. Timeout on initial POST -> offline + pending preserved
      final r1 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r1.isSuccess, isFalse);
      expect(r1.status, AnamnesisSyncStatus.offline);
      expect(intakeCalls, equals(1));
      final savedKey = h.vault.pendingM1IdempotencyKey!;

      // 2. Temporary 503 on GET /status -> MUST enter uncertain state & MUST NOT call POST blindly!
      final r2 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r2.isSuccess, isFalse);
      expect(r2.status, AnamnesisSyncStatus.uncertain);
      expect(r2.blockerCode, equals('status_unavailable'));
      expect(statusCalls, equals(1));
      expect(intakeCalls, equals(1)); // Strictly 0 new POSTs while GET /status failed!
      expect(h.vault.hasPendingM1Submission, isTrue);
      expect(h.vault.pendingM1IdempotencyKey, equals(savedKey));

      // 3. GET /status recovers -> confirms M1 without calling POST again!
      statusUnavailable = false;
      final r3 = await h.vault.checkPendingM1RecoveryStatus(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r3, isNotNull);
      expect(r3!.isSuccess, isTrue);
      expect(r3.status, AnamnesisSyncStatus.synced);
      expect(r3.response!.cycleId, equals('cycle_recovered_after_503'));
      expect(intakeCalls, equals(1)); // Still strictly 1 POST total!
      expect(h.vault.hasPendingM1Submission, isFalse);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    testWidgets('9 & 15b. Reopening AnamnesisScreen with pending M1 auto-checks status cleanly, and bounded poll exit unlocks screen without losing pending op', (tester) async {
      tester.view.physicalSize = const Size(1080, 2400);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(() => tester.view.resetPhysicalSize());

      int intakeCalls = 0;
      int statusCalls = 0;
      bool serverDone = false;
      String? expectedHash;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          final bodyMap = json.decode(request.body) as Map<String, dynamic>;
          expectedHash = VaultService.computeCanonicalM1AnswersHash(
            Map<String, dynamic>.from(bodyMap['answers'] as Map),
          );
          return http.Response(
            json.encode({
              'detail': {
                'code': 'm1_in_flight',
                'cycle_id': 'cycle_reopen_01',
                'in_flight': true,
                'same_payload': true,
                'in_flight_payload_hash': expectedHash,
              }
            }),
            409,
            headers: {
              'Retry-After': '1',
              'X-Aegis-Error-Code': 'm1_in_flight',
            },
          );
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          statusCalls++;
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_reopen',
                hasActiveCycle: true,
                activeCycleId: 'cycle_reopen_01',
                isM1InFlight: !serverDone,
                hasPreparatoryAnamnesis: serverDone,
                preparatoryAnamnesisVersion: serverDone ? 1 : null,
                preparatoryAnamnesisPayloadHash: serverDone ? expectedHash : null,
                inFlightM1PayloadHash: serverDone ? null : expectedHash,
              ),
            ),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_reopen');

      // Exhaust bounded polling (2 polls) on first attempt -> does NOT hang infinitely!
      final rBounded = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
        pollDelayOverride: Duration.zero,
        maxStatusPollsOverride: 2,
      );
      expect(rBounded.isSuccess, isFalse);
      expect(rBounded.status, AnamnesisSyncStatus.inFlight);
      expect(rBounded.blockerCode, equals('poll_budget_exhausted'));
      expect(intakeCalls, equals(1));
      expect(statusCalls, equals(2));
      final preservedKey = h.vault.pendingM1IdempotencyKey!;

      // Simulate cold restart / reopening AnamnesisScreen from encrypted storage
      h.vault.dispose();
      final vaultReopened = VaultService(
        storage: vaultStorage,
        authSessionManager: h.authManager,
      );
      await vaultReopened.initFuture;
      await vaultReopened.setActivePatientId('pat_reopen');
      expect(vaultReopened.hasPendingM1Submission, isTrue);
      expect(vaultReopened.pendingM1IdempotencyKey, equals(preservedKey));

      // Server finishes M1 before user reopens screen
      serverDone = true;
      int completedCount = 0;

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: vaultReopened),
            ChangeNotifierProvider<AuthSessionManager>.value(value: h.authManager),
            Provider<AegisApiClient>.value(value: h.apiClient),
          ],
          child: MaterialApp(
            home: AnamnesisScreen(
              initialPage: 16,
              onM1Completed: () => completedCount++,
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // Reopened screen checked GET /cascade/status once and recovered with 0 extra POST calls!
      expect(statusCalls, equals(3));
      expect(intakeCalls, equals(1));
      expect(vaultReopened.isAnamnesisSynced, isTrue);
      expect(completedCount, equals(1));
      expect(find.byType(SmartWatchImportScreen), findsOneWidget);

      vaultReopened.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    test('10. Patient A -> Patient B switch during polling stops polling immediately and isolates vaults', () async {
      int statusCallsForA = 0;
      final firstPollStarted = Completer<void>();

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          return http.Response(
            json.encode({
              'detail': {
                'code': 'm1_in_flight',
                'cycle_id': 'cycle_A1',
                'in_flight': true,
                'same_payload': true,
              }
            }),
            409,
            headers: {
              'Retry-After': '1',
              'X-Aegis-Error-Code': 'm1_in_flight',
            },
          );
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          statusCallsForA++;
          if (!firstPollStarted.isCompleted) {
            firstPollStarted.complete();
          }
          // Even if status completes for A right after switch, Patient B MUST reject it
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_A',
                hasActiveCycle: true,
                activeCycleId: 'cycle_A1',
                isM1InFlight: true,
              ),
            ),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_A');

      // Start sync + bounded polling for Patient A
      final syncFuture = h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
        pollDelayOverride: const Duration(milliseconds: 25),
        maxStatusPollsOverride: 10,
      );

      await firstPollStarted.future;
      final callsAtSwitch = statusCallsForA;

      // Switch session to Patient B while Patient A is polling!
      h.authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'pat_B', deviceId: 'dev_B'),
        status: AuthSessionStatus.authenticated,
      );

      final result = await syncFuture;
      expect(result.isSuccess, isFalse);
      // Allow a couple ticks to prove polling stopped cleanly after switch
      await Future<void>.delayed(const Duration(milliseconds: 80));
      expect(statusCallsForA, lessThanOrEqualTo(callsAtSwitch + 1));

      // Patient B's vault has ZERO Patient A state or pending submission
      expect(h.vault.activePatientId, equals('pat_B'));
      expect(h.vault.isAnamnesisSynced, isFalse);
      expect(h.vault.hasPendingM1Submission, isFalse);
      expect(h.vault.anamnesisCycleId, isNull);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    test('11. Neo Cycle 2 MUST NOT treat Cycle 1 completed M1 as Cycle 2 completion', () async {
      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          throw TimeoutException('Neo Cycle 2 M1 timeout');
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          // Stale Cycle 1 returned (has_preparatory_anamnesis: true, is_neo_reassessment: false)
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_neo',
                hasActiveCycle: true,
                activeCycleId: 'cycle_1',
                activeCycleStatus: 'active',
                hasPreparatoryAnamnesis: true,
                isPrimaryConsiliumCompleted: true,
                isNeoReassessment: false,
              ),
            ),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_neo');
      // Transition patient vault from Cycle 1 to Neo Cycle 2
      final ok = await h.vault.prepareForNeoReassessment(
        newCycleId: 'cycle_2_neo',
        previousCycleId: 'cycle_1',
        expectedPatientId: 'pat_neo',
      );
      expect(ok, isTrue);
      _seedAll17CardsForFinish(h.vault, weight: '74');
      await h.vault.flushPendingWrites(patientId: 'pat_neo');

      // 1. Neo Cycle 2 M1 intake times out
      final r1 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r1.isSuccess, isFalse);
      expect(r1.status, AnamnesisSyncStatus.offline);

      // 2. Recovery check gets stale Cycle 1 status -> MUST block and NOT mark Cycle 2 synced!
      final rCheck = await h.vault.checkPendingM1RecoveryStatus(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(rCheck, isNotNull);
      expect(rCheck!.isSuccess, isFalse);
      expect(rCheck.blockerCode, equals('stale_cycle1_result_for_neo'));
      expect(h.vault.isAnamnesisSynced, isFalse);
      expect(h.vault.anamnesisCycleId, isNull);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    test('12. Modified answers after timeout preserve original snapshot, block silent completion, and issue NEW Idempotency-Key when explicit submit allowed by cycle', () async {
      int intakeCalls = 0;
      String? hashV1;
      bool allowCycleEdit = true;
      final List<String> sentKeys = [];
      final List<num> sentWeights = [];

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          sentKeys.add(request.headers['Idempotency-Key'] ?? '');
          final answersMap = Map<String, dynamic>.from(
            (json.decode(request.body) as Map)['answers'] as Map,
          );
          sentWeights.add(answersMap['weight'] as num);
          final hVal = VaultService.computeCanonicalM1AnswersHash(answersMap);
          if (intakeCalls == 1) {
            hashV1 = hVal;
            throw TimeoutException('Timeout on v1');
          }
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_edit_01',
              'status': 'processed',
              'intake_version': 2,
              'created_at_utc': '2026-11-19T06:10:00Z',
              'payload_hash': hVal,
              'idempotent_replay': false,
              'privacy_notice': 'Blind mode',
            }),
            200,
          );
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_edit',
                hasActiveCycle: true,
                activeCycleId: 'cycle_edit_01',
                hasPreparatoryAnamnesis: hashV1 != null,
                preparatoryAnamnesisVersion: 1,
                preparatoryAnamnesisPayloadHash: hashV1,
                isM1InFlight: false,
                isPrimaryConsiliumCompleted: !allowCycleEdit,
              ),
            ),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_edit');

      // Submit v1 (weight 78) -> times out
      final r1 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r1.isSuccess, isFalse);
      final keyV1 = h.vault.pendingM1IdempotencyKey!;

      // User edits weight 78 -> 84 AFTER timeout
      h.vault.saveAnamnesis('weight', '84');
      await h.vault.flushPendingWrites(patientId: 'pat_edit');

      // Original frozen snapshot MUST remain weight 78 (not overwritten by 84)
      expect(h.vault.hasPendingM1EditedSinceSubmit, isTrue);
      expect(
        h.vault.pendingM1Submission!.answersSnapshotJson['weight'],
        equals(78),
      );

      // Passive recovery check MUST NOT declare v2 (weight 84) synced from v1's result!
      final rPassive = await h.vault.checkPendingM1RecoveryStatus(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(rPassive!.isSuccess, isFalse);
      expect(rPassive.blockerCode, equals('changed_answers_while_pending'));
      expect(h.vault.isAnamnesisSynced, isFalse);
      expect(intakeCalls, equals(1));

      // If Primary Consilium already finalized cycle -> explicit FINISH blocked without POST
      allowCycleEdit = false;
      final rLocked = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(rLocked.isSuccess, isFalse);
      expect(rLocked.blockerCode, equals('already_finalized'));
      expect(intakeCalls, equals(1));

      // When cycle permits v2 -> explicit FINISH generates a NEW Idempotency-Key != keyV1
      allowCycleEdit = true;
      final r2 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r2.isSuccess, isTrue);
      expect(intakeCalls, equals(2));
      expect(sentWeights, equals([78, 84]));
      expect(sentKeys[1], isNot(equals(keyV1)));

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    test('13 & 3b. HTTP 409 idempotency_key_payload_mismatch stops with blocker and does NOT auto-retry', () async {
      int intakeCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          return http.Response(
            json.encode({
              'detail': {
                'code': 'idempotency_key_payload_mismatch',
                'error': 'idempotency_key_payload_mismatch',
                'reason': 'idempotency_key_payload_mismatch',
                'message': 'Idempotency-Key already used with different payload hash.',
                'cycle_id': 'cycle_mm_01',
                'expected_payload_hash': 'hash_old',
                'actual_payload_hash': 'hash_new',
              }
            }),
            409,
            headers: {'X-Aegis-Error-Code': 'idempotency_key_payload_mismatch'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_mismatch');

      final r1 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r1.isSuccess, isFalse);
      expect(r1.status, AnamnesisSyncStatus.error);
      expect(r1.blockerCode, equals('idempotency_key_payload_mismatch'));
      expect(intakeCalls, equals(1)); // Strictly NO auto-retry!
      expect(h.vault.m1RecoveryBlockerCode, equals('idempotency_key_payload_mismatch'));

      // Even tapping sync again with same unchanged state does NOT replay rejected key
      final r2 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r2.isSuccess, isFalse);
      expect(r2.blockerCode, equals('idempotency_key_payload_mismatch'));
      expect(intakeCalls, equals(1));

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    test('3c. HTTP 409 distinguishes already_finalized and version_conflict cleanly', () async {
      final mockFinalized = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          return http.Response(
            json.encode({
              'detail': {
                'code': 'already_finalized',
                'message': 'Primary Consilium already executed.',
              }
            }),
            409,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h1 = await createHarness(mockFinalized, patientId: 'pat_fin_409');
      final rFin = await h1.vault.syncAnamnesisToServer(
        apiClient: h1.apiClient,
        authSessionManager: h1.authManager,
      );
      expect(rFin.isSuccess, isFalse);
      expect(rFin.blockerCode, equals('already_finalized'));
      h1.vault.dispose();
      h1.authManager.dispose();
      h1.apiClient.close();

      final mockVersion = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          return http.Response(
            json.encode({
              'detail': {
                'code': 'version_conflict',
                'message': 'Concurrent report version conflict.',
              }
            }),
            409,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h2 = await createHarness(mockVersion, patientId: 'pat_ver_409');
      final rVer = await h2.vault.syncAnamnesisToServer(
        apiClient: h2.apiClient,
        authSessionManager: h2.authManager,
      );
      expect(rVer.isSuccess, isFalse);
      expect(rVer.blockerCode, equals('version_conflict'));
      h2.vault.dispose();
      h2.authManager.dispose();
      h2.apiClient.close();
    });

    testWidgets('15c. Bounded poll exhaustion on AnamnesisScreen unlocks Back/PopScope cleanly and unmounting mid-poll stops polling with zero UI errors', (tester) async {
      tester.view.physicalSize = const Size(1080, 2400);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(() => tester.view.resetPhysicalSize());

      int intakeCalls = 0;
      int statusCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          return http.Response(
            json.encode({
              'detail': {
                'code': 'm1_in_flight',
                'cycle_id': 'cycle_bounded_ui',
                'in_flight': true,
                'same_payload': true,
              }
            }),
            409,
            headers: {
              'Retry-After': '3',
              'X-Aegis-Error-Code': 'm1_in_flight',
            },
          );
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          statusCalls++;
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_bounded_ui',
                hasActiveCycle: true,
                activeCycleId: 'cycle_bounded_ui',
                isM1InFlight: true,
              ),
            ),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_bounded_ui');

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: h.vault),
            ChangeNotifierProvider<AuthSessionManager>.value(value: h.authManager),
            Provider<AegisApiClient>.value(value: h.apiClient),
          ],
          child: const MaterialApp(
            home: AnamnesisScreen(initialPage: 16),
          ),
        ),
      );
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('meds_finish_button')));
      await tester.pump(const Duration(milliseconds: 50));
      expect(intakeCalls, equals(1));
      expect(
        tester.widget<PopScope<dynamic>>(find.byWidgetPredicate((w) => w is PopScope)).canPop,
        isFalse,
      );

      // Exhaust all 8 bounded 3s polls in FakeAsync (no real wall-clock wait!)
      for (int i = 0; i < VaultService.defaultM1MaxStatusPolls; i++) {
        await tester.pump(const Duration(seconds: 3));
      }
      await tester.pump();

      expect(statusCalls, equals(VaultService.defaultM1MaxStatusPolls));
      expect(intakeCalls, equals(1)); // Never auto-restarted!
      // Screen is UNLOCKED (on-screen Back restored; on STEP 16 PopScope keeps
      // canPop=false so system Back steps backward via _previousPage()) and pending op preserved!
      expect(
        tester.widget<PopScope<dynamic>>(find.byWidgetPredicate((w) => w is PopScope)).canPop,
        isFalse,
      );
      expect(
        tester.widget<AnamnesisStepHeader>(find.byType(AnamnesisStepHeader)).onBack,
        isNotNull,
      );
      expect(h.vault.hasPendingM1Submission, isTrue);
      expect(h.vault.m1RecoveryBlockerCode, equals('poll_budget_exhausted'));

      // Now test screen destruction mid-polling: start a fresh poll cycle then unmount screen
      await tester.tap(find.byKey(const Key('meds_finish_button')));
      await tester.pump(const Duration(seconds: 3));
      final callsBeforeDestroy = statusCalls;

      await tester.pumpWidget(const MaterialApp(home: SizedBox.shrink()));
      await tester.pump(const Duration(seconds: 12));
      expect(statusCalls, lessThanOrEqualTo(callsBeforeDestroy + 1));

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    test('5b. Safe idempotent replay sends exact preserved Idempotency-Key & unchanged snapshot when full intake response requested', () async {
      int intakeCalls = 0;
      String? recordedHash;
      final List<String> sentKeys = [];

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          sentKeys.add(request.headers['Idempotency-Key'] ?? '');
          final answersMap = Map<String, dynamic>.from(
            (json.decode(request.body) as Map)['answers'] as Map,
          );
          recordedHash = VaultService.computeCanonicalM1AnswersHash(answersMap);
          if (intakeCalls == 1) {
            throw TimeoutException('Timed out waiting for M1 response');
          }
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_safe_replay',
              'status': 'processed',
              'intake_version': 1,
              'created_at_utc': '2026-11-19T06:20:00Z',
              'payload_hash': recordedHash,
              'idempotent_replay': true,
              'privacy_notice': 'Blind mode',
            }),
            200,
            headers: {'X-Aegis-Idempotent-Replay': 'true'},
          );
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _buildStatusJson(
                patientId: 'pat_safe_replay',
                hasActiveCycle: true,
                activeCycleId: 'cycle_safe_replay',
                hasPreparatoryAnamnesis: true,
                preparatoryAnamnesisVersion: 1,
                preparatoryAnamnesisPayloadHash: recordedHash,
              ),
            ),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient, patientId: 'pat_safe_replay');

      // Ensure M1 canonical hash and progressive draft hash remain distinct (different schemas/wrappers)
      final draftPayload = h.vault.buildAnamnesisDraftPayload();
      final draftHash = VaultService.computeCanonicalDraftHash(draftPayload, 16);
      final m1Hash = VaultService.computeCanonicalM1AnswersHash(
        h.vault.buildAnamnesisAnswers()!.toJson(),
      );
      expect(draftHash, isNot(equals(m1Hash)));

      final r1 = await h.vault.syncAnamnesisToServer(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );
      expect(r1.isSuccess, isFalse);
      final k1 = h.vault.pendingM1IdempotencyKey!;

      final rReplay = await h.vault.checkPendingM1RecoveryStatus(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
        performIdempotentReplay: true,
      );
      expect(rReplay, isNotNull);
      expect(rReplay!.isSuccess, isTrue);
      expect(rReplay.response!.idempotentReplay, isTrue);
      expect(rReplay.response!.cycleId, equals('cycle_safe_replay'));
      expect(sentKeys, equals([k1, k1]));

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });
  });
}
