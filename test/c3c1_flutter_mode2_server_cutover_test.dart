// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/athena_trigger_service.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_alert_context.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/emergency_medical_modal.dart';
import 'package:aegis_health/widgets/vitals_activity_check_modal.dart';
import 'package:aegis_health/widgets/workout_session_modal.dart';

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c3c1_01',
  int tokenSeq = 1,
}) {
  final headerJson = json.encode({'alg': 'HS256', 'typ': 'JWT'});
  final payloadJson = json.encode({
    'sub': patientId,
    'patient_id': patientId,
    'did': deviceId,
    'type': 'access',
    'jti': 'jti_${patientId}_$tokenSeq',
  });
  final h = base64Url.encode(utf8.encode(headerJson)).replaceAll('=', '');
  final p = base64Url.encode(utf8.encode(payloadJson)).replaceAll('=', '');
  const s = 'c2lnbmF0dXJlX2MzYzFfdGVzdF90b2tlbg';
  return '$h.$p.$s';
}

AuthSession _buildAuthSession({
  required String patientId,
  String deviceId = 'dev_c3c1_01',
  int tokenSeq = 1,
}) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildTestJwt(
      patientId: patientId,
      deviceId: deviceId,
      tokenSeq: tokenSeq,
    ),
    expiresIn: 1800,
    expiresAt: now.add(const Duration(minutes: 30)),
    refreshToken: 'refresh_${patientId}_$tokenSeq',
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope:
        'vitals:read vitals:write cycle:read cascade:intake cascade:run reports:read chat:read chat:write',
  );
}

Map<String, dynamic> _episodeResponseJson({
  String episodeId = 'ep_c3c1_001',
  String cycleId = 'cycle_A',
  String? sessionId,
  String status = 'monitoring',
  int baselinePulse = 68,
  int triggerPulse = 148,
  int? latestSpo2,
  String? workoutContext,
  String? lastAthenaReply,
  bool emergencyTrigger = false,
  bool idempotentReplay = false,
}) {
  return {
    'episode_id': episodeId,
    'cycle_id': cycleId,
    'session_id': ?sessionId,
    'status': status,
    'started_at_utc': '2026-11-19T12:00:00Z',
    'baseline_pulse': baselinePulse,
    'trigger_pulse': triggerPulse,
    'min_pulse': baselinePulse,
    'max_pulse': triggerPulse,
    'latest_pulse': triggerPulse,
    'latest_spo2': ?latestSpo2,
    'workout_context': ?workoutContext,
    'samples_count': 1,
    'events_count': 1,
    'user_statements_count': 1,
    'last_athena_reply': ?lastAthenaReply,
    'emergency_trigger': emergencyTrigger,
    'idempotent_replay': idempotentReplay,
  };
}

Future<({
  TimeService timeService,
  VaultService vaultService,
  AuthSessionManager authManager,
  AegisApiClient apiClient,
  VitalsMonitorService vitalsService,
  InMemoryAuthTokenStorage tokenStorage,
})> _buildTestHarness({
  required Future<http.Response> Function(http.Request) handler,
  String patientId = 'patient_A',
  String cycleId = 'cycle_A',
  Duration? chatTimeout,
}) async {
  final tokenStorage = InMemoryAuthTokenStorage();
  await tokenStorage.saveSession(_buildAuthSession(patientId: patientId));

  final apiClient = AegisApiClient(
    baseUrl: 'http://127.0.0.1:8000',
    client: MockClient(handler),
    chatTimeout: chatTimeout ?? const Duration(seconds: 5),
  );
  final authManager = AuthSessionManager(
    apiClient: apiClient,
    storage: tokenStorage,
  );
  await authManager.initialize();

  final timeService = TimeService();
  final vaultService = VaultService();
  vaultService.bindAuthSessionManager(authManager);
  await vaultService.initFuture;
  await vaultService.setActivePatientId(patientId);
  vaultService.saveVitalsThresholds(
    const VitalsThresholds(
      minPessimumBpm: 45,
      maxPessimumBpm: 130,
      maxSpikeDeltaBpm: 35,
      clinicalRationale: 'Chief Doctor C3-C1 test thresholds',
    ).toJson(),
  );

  // Set cycleId + consilium completion in VaultService without invoking backend
  await vaultService.recordClientReports(
    cycleId: cycleId,
    reports: [
      ClientModelReportResponse.fromJson({
        'report_id': 'rep_c3c1_$cycleId',
        'cycle_id': cycleId,
        'model': 'gemini-3.1-pro',
        'report_type': 'user_overall_report',
        'privacy_level': 'client_facing',
        'version': 1,
        'content': {
          'title': 'Primary Consilium',
          'summary': 'Baseline established.',
          'report_date': '2026-11-19',
        },
        'created_at': '2026-11-19T10:00:00Z',
      }),
    ],
    expectedPatientId: patientId,
  );

  final vitalsService = VitalsMonitorService(
    timeService,
    vaultService,
    authSessionManager: authManager,
    apiClient: apiClient,
  );

  return (
    timeService: timeService,
    vaultService: vaultService,
    authManager: authManager,
    apiClient: apiClient,
    vitalsService: vitalsService,
    tokenStorage: tokenStorage,
  );
}

void _triggerRealSpike(
  VitalsMonitorService vitalsService, {
  required DateTime spikeTime,
  int baseline = 68,
  int spikePulse = 148,
  int? spo2,
  String source = 'watch_sensor',
  bool isSimulated = false,
}) {
  vitalsService.onNewPulseRead(
    baseline,
    timestamp: spikeTime.subtract(const Duration(minutes: 2)),
    source: source,
    isSimulated: isSimulated,
  );
  vitalsService.onNewPulseRead(
    baseline + 2,
    timestamp: spikeTime.subtract(const Duration(minutes: 1)),
    source: source,
    isSimulated: isSimulated,
  );
  vitalsService.onNewPulseRead(
    spikePulse,
    timestamp: spikeTime,
    source: source,
    isSimulated: isSimulated,
    spo2: spo2,
  );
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

  group('C3-C1: Flutter Mode 2 Server Cutover (Scenarios A-W)', () {
    test('A, C, D, K. Yes -> single POST /mode2/workout-response, NO /chat/athena, NO CuratorAgent, exact trigger context & no fabricated SpO2', () async {
      final recordedRequests = <http.Request>[];
      final recordedBodies = <Map<String, dynamic>>[];

      final h = await _buildTestHarness(
        handler: (request) async {
          recordedRequests.add(request);
          final body = request.body.isNotEmpty
              ? json.decode(request.body) as Map<String, dynamic>
              : <String, dynamic>{};
          recordedBodies.add(body);
          return http.Response(
            json.encode(_episodeResponseJson(
              episodeId: 'ep_yes_01',
              cycleId: 'cycle_A',
              sessionId: body['session_id'] as String?,
              status: 'workout_confirmed',
              workoutContext: 'workout_confirmed',
            )),
            200,
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      final spikeTime = DateTime.utc(2026, 11, 19, 12, 0, 0);

      // Trigger spike WITHOUT SpO2 -> SpO2 must NOT be fabricated!
      _triggerRealSpike(h.vitalsService, spikeTime: spikeTime, baseline: 68, spikePulse: 148);
      expect(h.vitalsService.currentState, AlertState.waitingUserResponse);

      final result = await h.vitalsService.handleUserActivityResponse(
        isActivity: true,
      );

      expect(result.succeeded, isTrue);
      expect(result.isWorkout, isTrue);
      expect(h.vitalsService.currentState, AlertState.workoutActive);
      expect(h.vitalsService.isWorkoutServerConfirmed, isTrue);
      expect(h.vitalsService.confirmedServerEpisodeId, 'ep_yes_01');
      expect(h.vitalsService.hasPendingMode2Response, isFalse);

      // Exactly 1 POST to /api/v1/vitals/mode2/workout-response
      expect(recordedRequests.length, 1);
      expect(recordedRequests.single.method, 'POST');
      expect(recordedRequests.single.url.path, '/api/v1/vitals/mode2/workout-response');
      expect(
        recordedRequests.any((r) => r.url.path.contains('/client/chat/athena')),
        isFalse,
      );
      expect(
        h.vaultService.getCuratorChatHistory(),
        isEmpty,
        reason: 'Workout confirmation must not fabricate local AI/Athena chat messages',
      );

      // Exact payload verification
      final body = recordedBodies.single;
      expect(body['is_workout'], isTrue);
      expect(body['cycle_id'], 'cycle_A');
      expect(body['trigger_pulse'], 148);
      expect(body['baseline_pulse'], 68);
      expect(body.containsKey('spo2'), isFalse, reason: 'Unavailable SpO2 must NOT be fabricated');
      expect(body['measured_at'], spikeTime.toIso8601String());
      expect(body['session_id'], h.vitalsService.currentSessionId);
      expect(recordedRequests.single.headers['Idempotency-Key'], isNotEmpty);
      expect(recordedRequests.single.headers['Idempotency-Key'], body['idempotency_key']);

      // Exactly 1 WorkoutSession in Vault, marked server_confirmed
      final sessions = h.vaultService.getWorkoutSessions();
      expect(sessions.length, 1);
      expect(sessions.single['session_id'], h.vitalsService.currentSessionId);
      expect(sessions.single['server_confirmed'], isTrue);
    });

    test('B, C, D, J. No -> single POST /mode2/workout-response, NO /chat/athena, NO CuratorAgent, saves last_athena_reply and passes real SpO2 when available', () async {
      final recordedRequests = <http.Request>[];
      final recordedBodies = <Map<String, dynamic>>[];

      final h = await _buildTestHarness(
        handler: (request) async {
          recordedRequests.add(request);
          final body = json.decode(request.body) as Map<String, dynamic>;
          recordedBodies.add(body);
          return http.Response(
            json.encode(_episodeResponseJson(
              episodeId: 'ep_existing_02',
              cycleId: 'cycle_A',
              status: 'awaiting_patient_response',
              latestSpo2: 96,
              workoutContext: 'not_workout',
              lastAthenaReply: 'I see your pulse rose to 152 bpm at rest. Are you feeling dizzy or short of breath?',
              emergencyTrigger: false,
            )),
            200,
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      final spikeTime = DateTime.utc(2026, 11, 19, 12, 10, 0);

      // Trigger spike WITH real SpO2 = 96
      _triggerRealSpike(
        h.vitalsService,
        spikeTime: spikeTime,
        baseline: 66,
        spikePulse: 152,
        spo2: 96,
      );

      final result = await h.vitalsService.handleUserActivityResponse(
        isActivity: false,
      );

      expect(result.succeeded, isTrue);
      expect(result.isWorkout, isFalse);
      expect(result.emergencyTrigger, isFalse);
      expect(result.lastAthenaReply, contains('152 bpm at rest'));
      expect(h.vitalsService.currentState, AlertState.inChatWithAthena);
      expect(h.vitalsService.hasPendingMode2Response, isFalse);

      // Verify exactly 1 POST to /mode2/workout-response and 0 calls to /client/chat/athena or local AI
      expect(recordedRequests.length, 1);
      expect(recordedRequests.single.url.path, '/api/v1/vitals/mode2/workout-response');
      expect(
        recordedRequests.any((r) => r.url.path.contains('/client/chat/athena')),
        isFalse,
      );

      final body = recordedBodies.single;
      expect(body['is_workout'], isFalse);
      expect(body['spo2'], 96);
      expect(body['trigger_pulse'], 152);
      expect(body['baseline_pulse'], 66);
      expect(body['measured_at'], spikeTime.toIso8601String());
      expect(body.containsKey('session_id'), isFalse);

      // Exactly 1 server-originated Athena reply saved to Vault chat history (no duplicate/local AI fallback)
      final chatHistory = h.vaultService.getCuratorChatHistory();
      expect(chatHistory, hasLength(1));
      expect(chatHistory.last['sender'], 'curator');
      expect(chatHistory.last['text'], contains('152 bpm at rest'));
    });

    test('E. 10 rapid taps -> strictly 1 POST /mode2/workout-response with single Idempotency-Key', () async {
      int postCount = 0;
      final completer = Completer<http.Response>();

      final h = await _buildTestHarness(
        handler: (request) async {
          postCount++;
          return completer.future;
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 12, 15, 0),
      );

      // Fire 10 rapid concurrent submissions
      final futures = List.generate(
        10,
        (_) => h.vitalsService.handleUserActivityResponse(isActivity: false),
      );

      completer.complete(
        http.Response(
          json.encode(_episodeResponseJson(
            episodeId: 'ep_rapid_10',
            lastAthenaReply: 'Checking in after pulse spike.',
          )),
          200,
        ),
      );

      final results = await Future.wait(futures);
      expect(postCount, 1);
      for (final r in results) {
        expect(r.succeeded, isTrue);
        expect(r.episode?.episodeId, 'ep_rapid_10');
      }
    });

    test('F, G. Timeout -> encrypted Vault pending with original key; Retry -> exact same Idempotency-Key & original measured_at; silent Yes<->No flip blocked', () async {
      int attempt = 0;
      final sentKeys = <String>[];
      final sentBodies = <Map<String, dynamic>>[];

      final h = await _buildTestHarness(
        chatTimeout: const Duration(milliseconds: 80),
        handler: (request) async {
          attempt++;
          sentKeys.add(request.headers['Idempotency-Key'] ?? '');
          sentBodies.add(json.decode(request.body) as Map<String, dynamic>);
          if (attempt == 1) {
            await Future<void>.delayed(const Duration(milliseconds: 250));
          }
          return http.Response(
            json.encode(_episodeResponseJson(
              episodeId: 'ep_retry_ok',
              sessionId: sentBodies.last['session_id'] as String?,
              status: 'workout_confirmed',
              workoutContext: 'workout_confirmed',
              idempotentReplay: true,
            )),
            200,
            headers: {'x-aegis-idempotent-replay': 'true'},
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      final originalSpikeTime = DateTime.utc(2026, 11, 19, 12, 20, 0);
      _triggerRealSpike(
        h.vitalsService,
        spikeTime: originalSpikeTime,
        baseline: 65,
        spikePulse: 150,
        spo2: 97,
      );

      // First attempt times out
      final firstResult = await h.vitalsService.handleUserActivityResponse(isActivity: true);
      expect(firstResult.succeeded, isFalse);
      expect(firstResult.isPending, isTrue);
      expect(firstResult.errorCode, 'timeout');
      expect(h.vitalsService.currentState, AlertState.workoutActive);
      expect(h.vitalsService.isWorkoutServerConfirmed, isFalse);
      expect(h.vitalsService.hasUnconfirmedWorkout, isTrue);

      // Pending operation is stored in encrypted Vault, NEVER plaintext SharedPreferences
      final pending = h.vaultService.pendingMode2ResponseOperation;
      expect(pending, isNotNull);
      expect(pending!.status, 'timeout_uncertain');
      expect(pending.idempotencyKey, sentKeys.first);
      expect(pending.measuredAtUtc, originalSpikeTime.toIso8601String());

      final prefs = await SharedPreferences.getInstance();
      final allPrefValues = prefs.getKeys().map((k) => prefs.get(k).toString()).join(' ');
      expect(allPrefValues, isNot(contains(pending.idempotencyKey)));

      // Trying to silently flip Yes -> No on the same spike event MUST be blocked!
      final flipResult = await h.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(flipResult.succeeded, isFalse);
      expect(flipResult.isConflictBlocked, isTrue);
      expect(flipResult.errorCode, 'mode2_decision_conflict');
      expect(attempt, 1, reason: 'Silent Yes<->No switch must NOT fire a new POST');

      // Advance clock by 5 minutes before retrying -> measured_at MUST remain originalSpikeTime!
      h.timeService.fastForward(const Duration(minutes: 5));

      final retryResult = await h.vitalsService.retryPendingMode2Response();
      expect(retryResult.succeeded, isTrue);
      expect(retryResult.episode?.idempotentReplay, isTrue);
      expect(h.vitalsService.isWorkoutServerConfirmed, isTrue);
      expect(h.vitalsService.hasPendingMode2Response, isFalse);

      // Verify exact same Idempotency-Key and unchanged payload across retry
      expect(attempt, 2);
      expect(sentKeys[1], sentKeys[0]);
      expect(sentBodies[1]['measured_at'], originalSpikeTime.toIso8601String());
      expect(sentBodies[1]['trigger_pulse'], 150);
      expect(sentBodies[1]['baseline_pulse'], 65);
      expect(sentBodies[1]['spo2'], 97);
      expect(sentBodies[1]['session_id'], sentBodies[0]['session_id']);
      expect(sentBodies[1]['is_workout'], isTrue);

      // Still strictly 1 local WorkoutSession (no duplicate created on retry)
      expect(h.vaultService.getWorkoutSessions().length, 1);
    });

    test('H. App restart -> restores encrypted pending without blindly firing AI; manual retry uses original Idempotency-Key', () async {
      int postCount = 0;
      final sentKeys = <String>[];
      bool shouldFailNetwork = true;

      Future<http.Response> handler(http.Request request) async {
        postCount++;
        sentKeys.add(request.headers['Idempotency-Key'] ?? '');
        if (shouldFailNetwork) {
          throw http.ClientException('Offline during Mode 2 No response');
        }
        return http.Response(
          json.encode(_episodeResponseJson(
            episodeId: 'ep_restarted_01',
            lastAthenaReply: 'Recovered after restart.',
            idempotentReplay: true,
          )),
          200,
          headers: {'x-aegis-idempotent-replay': 'true'},
        );
      }

      // --- Session 1: Network fails during No response ---
      final h1 = await _buildTestHarness(handler: handler);
      final spikeTime = DateTime.utc(2026, 11, 19, 12, 30, 0);
      _triggerRealSpike(h1.vitalsService, spikeTime: spikeTime, spikePulse: 155);

      final failResult = await h1.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(failResult.succeeded, isFalse);
      expect(failResult.isPending, isTrue);
      expect(postCount, 1);
      final originalKey = sentKeys.single;
      await h1.vaultService.flushPendingWrites(patientId: 'patient_A');

      h1.vitalsService.dispose();
      h1.vaultService.dispose();
      h1.authManager.dispose();
      h1.apiClient.close();
      AuthSessionManager.resetActiveInstancesForTesting();

      // --- Session 2: Simulated App Restart using same InMemoryVaultStorage ---
      shouldFailNetwork = false;
      final h2 = await _buildTestHarness(handler: handler);
      addTearDown(() {
        h2.vitalsService.dispose();
        h2.vaultService.dispose();
        h2.authManager.dispose();
        h2.apiClient.close();
      });

      // Restart MUST NOT auto-fire any network/AI request!
      expect(postCount, 1);
      expect(h2.vitalsService.hasPendingMode2Response, isTrue);
      final restored = h2.vitalsService.pendingMode2ResponseOperation!;
      expect(restored.idempotencyKey, originalKey);
      expect(restored.isWorkout, isFalse);
      expect(restored.triggerPulse, 155);
      expect(restored.measuredAtUtc, spikeTime.toIso8601String());

      // Explicit user retry after restart replays with the EXACT original key
      final retryResult = await h2.vitalsService.retryPendingMode2Response();
      expect(retryResult.succeeded, isTrue);
      expect(postCount, 2);
      expect(sentKeys[1], originalKey);
      expect(h2.vitalsService.hasPendingMode2Response, isFalse);
    });

    test('I. HTTP 401 -> token refresh -> retry preserves exact same Idempotency-Key', () async {
      int mode2Attempts = 0;
      int refreshAttempts = 0;
      final mode2AuthHeaders = <String>[];
      final mode2Keys = <String>[];

      final refreshedJwt = _buildTestJwt(patientId: 'patient_A', tokenSeq: 2);

      final h = await _buildTestHarness(
        handler: (request) async {
          if (request.url.path == '/api/v1/auth/refresh') {
            refreshAttempts++;
            final nowUtc = DateTime.now().toUtc();
            return http.Response(
              json.encode({
                'access_token': refreshedJwt,
                'token_type': 'Bearer',
                'expires_in': 1800,
                'expires_at': nowUtc.add(const Duration(minutes: 30)).toIso8601String(),
                'refresh_token': 'refresh_patient_A_2',
                'refresh_expires_at': nowUtc.add(const Duration(days: 30)).toIso8601String(),
                'patient_id': 'patient_A',
                'device_id': 'dev_c3c1_01',
                'scope': 'vitals:read vitals:write cycle:read chat:read chat:write',
              }),
              200,
            );
          }
          if (request.url.path == '/api/v1/vitals/mode2/workout-response') {
            mode2Attempts++;
            mode2AuthHeaders.add(request.headers['Authorization'] ?? '');
            mode2Keys.add(request.headers['Idempotency-Key'] ?? '');
            if (mode2Attempts == 1) {
              return http.Response(json.encode({'detail': 'Token expired'}), 401);
            }
            return http.Response(
              json.encode(_episodeResponseJson(
                episodeId: 'ep_refreshed_01',
                lastAthenaReply: 'Response after token refresh.',
              )),
              200,
            );
          }
          return http.Response('{}', 404);
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 12, 35, 0),
      );

      final result = await h.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(result.succeeded, isTrue);
      expect(refreshAttempts, 1);
      expect(mode2Attempts, 2);
      expect(mode2Keys[0], isNotEmpty);
      expect(mode2Keys[1], mode2Keys[0], reason: '401 retry MUST preserve exact Idempotency-Key');
      expect(mode2AuthHeaders[1], 'Bearer $refreshedJwt');
      expect(mode2AuthHeaders[1], isNot(mode2AuthHeaders[0]));
    });

    test('L. Delayed measurement batch for an already-handled spike does NOT re-trigger modal or duplicate request', () async {
      int postCount = 0;
      final h = await _buildTestHarness(
        handler: (request) async {
          postCount++;
          return http.Response(
            json.encode(_episodeResponseJson(
              episodeId: 'ep_delayed_01',
              lastAthenaReply: 'Handled spike.',
            )),
            200,
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      final spikeTime = DateTime.utc(2026, 11, 19, 12, 40, 0);
      _triggerRealSpike(h.vitalsService, spikeTime: spikeTime, spikePulse: 152);
      final result = await h.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(result.succeeded, isTrue);
      expect(postCount, 1);

      // User leaves chat -> back to idle
      h.vitalsService.resetToIdle();
      expect(h.vitalsService.currentState, AlertState.idle);

      // Delayed / out-of-order reading arrives with the SAME or EARLIER timestamp
      h.vitalsService.onNewPulseRead(152, timestamp: spikeTime);
      h.vitalsService.onNewPulseRead(
        149,
        timestamp: spikeTime.subtract(const Duration(seconds: 15)),
      );

      expect(h.vitalsService.currentState, AlertState.idle);
      expect(postCount, 1);
    });

    test('M. Yes -> single shared session_id across local WorkoutSession, POST /mode2/workout-response, and POST /mode2/workout-finish', () async {
      String? startSessionId;
      String? finishSessionId;

      final h = await _buildTestHarness(
        handler: (request) async {
          final body = request.body.isNotEmpty
              ? json.decode(request.body) as Map<String, dynamic>
              : <String, dynamic>{};
          if (request.url.path == '/api/v1/vitals/mode2/workout-response') {
            startSessionId = body['session_id'] as String?;
            return http.Response(
              json.encode(_episodeResponseJson(
                episodeId: 'ep_session_sync',
                sessionId: startSessionId,
                status: 'workout_confirmed',
                workoutContext: 'workout_confirmed',
              )),
              200,
            );
          }
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_A',
                'patient_id': 'patient_A',
                'status': 'active',
              }),
              200,
            );
          }
          if (request.url.path == '/api/v1/vitals/mode2/workout-finish') {
            finishSessionId = body['session_id'] as String?;
            return http.Response(json.encode({'status': 'recovery'}), 200);
          }
          return http.Response('{}', 200);
        },
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
        activeCycleId: 'cycle_A',
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      h.vitalsService.bindSyncQueue(syncQueue);
      addTearDown(() {
        syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 12, 45, 0),
      );

      final yesResult = await h.vitalsService.handleUserActivityResponse(isActivity: true);
      expect(yesResult.succeeded, isTrue);
      final localSessionId = h.vitalsService.currentSessionId;
      expect(localSessionId, isNotNull);
      expect(startSessionId, localSessionId);

      // Finish workout and notify backend via VitalsSyncQueue
      h.vitalsService.finishWorkout();
      await syncQueue.notifyWorkoutFinished(
        cycleId: 'cycle_A',
        sessionId: localSessionId,
        patientId: 'patient_A',
        apiClient: h.apiClient,
      );

      expect(finishSessionId, localSessionId);
      expect(h.vaultService.getWorkoutSessions().length, 1);
      expect(h.vaultService.getWorkoutSessions().single['session_id'], localSessionId);
    });

    testWidgets('N, Q (No). VitalsActivityCheckModal No -> closes safely, navigates to CuratorChatScreen, shows last_athena_reply AND shows EmergencyMedicalModal on top when emergency_trigger=true', (tester) async {
      final h = await _buildTestHarness(
        handler: (request) async {
          if (request.url.path == '/api/v1/vitals/mode2/workout-response') {
            return http.Response(
              json.encode(_episodeResponseJson(
                episodeId: 'ep_emerg_no',
                lastAthenaReply: 'Urgent: your heart rate spiked to 176 bpm at rest. Please seek help immediately.',
                emergencyTrigger: true,
              )),
              200,
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_A',
                'messages': [
                  {
                    'sender': 'curator',
                    'text': 'Urgent: your heart rate spiked to 176 bpm at rest. Please seek help immediately.',
                    'timestamp': '2026-11-19T12:50:00Z',
                  },
                ],
              }),
              200,
            );
          }
          return http.Response('{}', 200);
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 12, 50, 0),
        spikePulse: 176,
      );

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider.value(value: h.timeService),
            ChangeNotifierProvider.value(value: h.vaultService),
            ChangeNotifierProvider.value(value: h.authManager),
            Provider.value(value: h.apiClient),
            ChangeNotifierProvider.value(value: h.vitalsService),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) => Scaffold(
                body: ElevatedButton(
                  onPressed: () => VitalsActivityCheckModal.show(ctx),
                  child: const Text('Open Alert'),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Open Alert'));
      await tester.pumpAndSettle();
      expect(find.byType(VitalsActivityCheckModal), findsOneWidget);

      await tester.tap(find.byKey(const Key('mode2_no_button')));
      await tester.pumpAndSettle();

      // Modal closed, navigated safely to CuratorChatScreen, AND EmergencyMedicalModal is visible on top!
      expect(find.byType(VitalsActivityCheckModal), findsNothing);
      expect(find.byType(CuratorChatScreen), findsOneWidget);
      expect(find.byType(EmergencyMedicalModal), findsOneWidget);

      // Dismiss emergency modal -> chat screen underneath displays last_athena_reply
      await tester.tap(find.text('Return to Athena'));
      await tester.pumpAndSettle();
      expect(find.byType(EmergencyMedicalModal), findsNothing);
      expect(find.textContaining('176 bpm at rest'), findsOneWidget);
    });

    testWidgets('Q (Yes). EmergencyMedicalModal is shown and NOT lost when bottom sheet closes after Yes with emergency_trigger=true', (tester) async {
      final h = await _buildTestHarness(
        handler: (request) async {
          final body = json.decode(request.body) as Map<String, dynamic>;
          return http.Response(
            json.encode(_episodeResponseJson(
              episodeId: 'ep_emerg_yes',
              sessionId: body['session_id'] as String?,
              status: 'workout_confirmed',
              emergencyTrigger: true,
            )),
            200,
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 12, 52, 0),
        spikePulse: 195,
      );

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider.value(value: h.timeService),
            ChangeNotifierProvider.value(value: h.vaultService),
            ChangeNotifierProvider.value(value: h.authManager),
            Provider.value(value: h.apiClient),
            ChangeNotifierProvider.value(value: h.vitalsService),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) => Scaffold(
                body: ElevatedButton(
                  onPressed: () => VitalsActivityCheckModal.show(ctx),
                  child: const Text('Open Alert'),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Open Alert'));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('mode2_yes_button')));
      await tester.pumpAndSettle();

      expect(find.byType(VitalsActivityCheckModal), findsNothing);
      expect(find.byType(EmergencyMedicalModal), findsOneWidget);
    });

    testWidgets('O. Bottom sheet closed/unmounted while POST is in flight -> zero unmounted context exceptions', (tester) async {
      final completer = Completer<http.Response>();
      final h = await _buildTestHarness(
        handler: (request) async {
          if (request.url.path == '/api/v1/vitals/mode2/workout-response') {
            return completer.future;
          }
          return http.Response(json.encode({'cycle_id': 'cycle_A', 'messages': []}), 200);
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 12, 55, 0),
      );

      late NavigatorState capturedRootNav;
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider.value(value: h.timeService),
            ChangeNotifierProvider.value(value: h.vaultService),
            ChangeNotifierProvider.value(value: h.authManager),
            Provider.value(value: h.apiClient),
            ChangeNotifierProvider.value(value: h.vitalsService),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) {
                capturedRootNav = Navigator.of(ctx);
                return Scaffold(
                  body: ElevatedButton(
                    onPressed: () => VitalsActivityCheckModal.show(ctx),
                    child: const Text('Open Alert'),
                  ),
                );
              },
            ),
          ),
        ),
      );

      await tester.tap(find.text('Open Alert'));
      await tester.pumpAndSettle();

      // Tap No -> POST is now in-flight
      await tester.tap(find.byKey(const Key('mode2_no_button')));
      await tester.pump();

      // Force-dismiss the bottom sheet route BEFORE the network response arrives
      capturedRootNav.pop();
      await tester.pumpAndSettle();
      expect(find.byType(VitalsActivityCheckModal), findsNothing);

      // Now complete the in-flight HTTP response -> MUST NOT throw any unmounted context error!
      completer.complete(
        http.Response(
          json.encode(_episodeResponseJson(
            episodeId: 'ep_unmounted_sheet',
            lastAthenaReply: 'Safe completion after sheet closed.',
          )),
          200,
        ),
      );
      await tester.pumpAndSettle();

      expect(tester.takeException(), isNull);
      expect(find.byType(CuratorChatScreen), findsOneWidget);
    });

    test('P. Patient A -> Patient B switch during in-flight request -> late response for Patient A is completely discarded', () async {
      final completer = Completer<http.Response>();
      final h = await _buildTestHarness(
        patientId: 'patient_A',
        handler: (request) => completer.future,
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 13, 0, 0),
        spikePulse: 168,
      );

      final inFlightFuture = h.vitalsService.handleUserActivityResponse(isActivity: false);

      // Switch active patient from Patient A -> Patient B while request is still in-flight!
      await h.tokenStorage.saveSession(_buildAuthSession(patientId: 'patient_B'));
      h.authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_B'),
        status: AuthSessionStatus.authenticated,
      );
      await h.vaultService.setActivePatientId('patient_B');
      h.vitalsService.setActivePatientId('patient_B');

      // Late emergency response for Patient A arrives now
      completer.complete(
        http.Response(
          json.encode(_episodeResponseJson(
            episodeId: 'ep_patient_A_late',
            cycleId: 'cycle_A',
            lastAthenaReply: 'Patient A private emergency message',
            emergencyTrigger: true,
          )),
          200,
        ),
      );

      final result = await inFlightFuture;
      expect(result.succeeded, isFalse);
      expect(result.discardedDueToSessionSwitch, isTrue);

      // Verify zero cross-patient contamination into Patient B!
      expect(h.vitalsService.activePatientId, 'patient_B');
      expect(h.vitalsService.currentState, AlertState.idle);
      expect(h.vitalsService.pendingEmergencyTrigger, isFalse);
      expect(h.vitalsService.hasPendingMode2Response, isFalse);
      expect(
        h.vaultService.getCuratorChatHistory().any(
          (m) => (m['text'] ?? '').contains('Patient A'),
        ),
        isFalse,
      );
    });

    test('R. HTTP 409 mode2_in_flight -> no new AI request / no new key, preserves pending with original Idempotency-Key', () async {
      int postCount = 0;
      String? firstKey;

      final h = await _buildTestHarness(
        handler: (request) async {
          postCount++;
          firstKey = request.headers['Idempotency-Key'];
          return http.Response(
            json.encode({
              'detail': {
                'code': 'mode2_in_flight',
                'message': 'Another Mode 2 response is already in flight.',
                'retry_after_seconds': 2,
              },
            }),
            409,
            headers: {
              'x-aegis-error-code': 'mode2_in_flight',
              'retry-after': '2',
            },
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(h.vitalsService, spikeTime: DateTime.utc(2026, 11, 19, 13, 5, 0));
      final result = await h.vitalsService.handleUserActivityResponse(isActivity: false);

      expect(postCount, 1, reason: '409 mode2_in_flight must NOT spawn a new request with a new key');
      expect(result.succeeded, isFalse);
      expect(result.isPending, isTrue);
      expect(result.isConflictBlocked, isFalse);
      expect(result.errorCode, 'mode2_in_flight');
      expect(h.vitalsService.pendingMode2ResponseOperation?.status, 'in_flight_conflict');
      expect(h.vitalsService.pendingMode2ResponseOperation?.idempotencyKey, firstKey);
    });

    test('S. HTTP 409 mode2_idempotency_conflict -> blocks unsafe retry completely', () async {
      int postCount = 0;

      final h = await _buildTestHarness(
        handler: (request) async {
          postCount++;
          return http.Response(
            json.encode({
              'detail': {
                'code': 'mode2_idempotency_conflict',
                'message': 'Idempotency key already used with different payload.',
              },
            }),
            409,
            headers: {'x-aegis-error-code': 'mode2_idempotency_conflict'},
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(h.vitalsService, spikeTime: DateTime.utc(2026, 11, 19, 13, 10, 0));
      final result = await h.vitalsService.handleUserActivityResponse(isActivity: false);

      expect(postCount, 1);
      expect(result.succeeded, isFalse);
      expect(result.isConflictBlocked, isTrue);
      expect(result.errorCode, 'mode2_idempotency_conflict');
      expect(h.vitalsService.pendingMode2ResponseOperation?.status, 'conflict_blocked');

      // Calling retryPendingMode2Response MUST be blocked (0 additional HTTP requests)
      final blockedRetry = await h.vitalsService.retryPendingMode2Response();
      expect(blockedRetry.succeeded, isFalse);
      expect(blockedRetry.isConflictBlocked, isTrue);
      expect(postCount, 1);
    });

    test('T. HTTP 422 mode2_trigger_not_deviated & HTTP 400 mode2_invalid_timestamp -> NO fallback to CuratorAgent', () async {
      int call = 0;
      final recordedPaths = <String>[];
      final h = await _buildTestHarness(
        handler: (request) async {
          call++;
          recordedPaths.add(request.url.path);
          if (call == 1) {
            return http.Response(
              json.encode({
                'detail': {
                  'code': 'mode2_trigger_not_deviated',
                  'message': 'Trigger pulse does not deviate from clinical baseline.',
                },
              }),
              422,
              headers: {'x-aegis-error-code': 'mode2_trigger_not_deviated'},
            );
          }
          return http.Response(
            json.encode({
              'detail': {
                'code': 'mode2_invalid_timestamp',
                'message': 'Timestamp is invalid or outside allowed window.',
              },
            }),
            400,
            headers: {'x-aegis-error-code': 'mode2_invalid_timestamp'},
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // 422 mode2_trigger_not_deviated
      _triggerRealSpike(h.vitalsService, spikeTime: DateTime.utc(2026, 11, 19, 13, 15, 0));
      final r422 = await h.vitalsService.handleUserActivityResponse(
        isActivity: false,
      );
      expect(r422.succeeded, isFalse);
      expect(r422.isValidationRejected, isTrue);
      expect(r422.errorCode, 'mode2_trigger_not_deviated');
      expect(h.vitalsService.hasPendingMode2Response, isFalse);
      expect(h.vaultService.getCuratorChatHistory(), isEmpty);

      // 400 mode2_invalid_timestamp
      _triggerRealSpike(h.vitalsService, spikeTime: DateTime.utc(2026, 11, 19, 13, 20, 0));
      final r400 = await h.vitalsService.handleUserActivityResponse(
        isActivity: false,
      );
      expect(r400.succeeded, isFalse);
      expect(r400.isValidationRejected, isTrue);
      expect(r400.errorCode, 'mode2_invalid_timestamp');
      expect(recordedPaths, ['/api/v1/vitals/mode2/workout-response', '/api/v1/vitals/mode2/workout-response']);
      expect(h.vaultService.getCuratorChatHistory(), isEmpty);
      expect(h.vitalsService.pendingEmergencyTrigger, isFalse);
    });

    test('U. No automatic background Mode 2 POST on startup or normal monitoring without explicit user response', () async {
      int mode2Calls = 0;
      final h = await _buildTestHarness(
        handler: (request) async {
          if (request.url.path.contains('/mode2/')) {
            mode2Calls++;
          }
          return http.Response('{}', 200);
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // Normal resting pulse readings and even a spike before user taps Yes/No MUST NOT auto-POST Mode 2
      _triggerRealSpike(h.vitalsService, spikeTime: DateTime.utc(2026, 11, 19, 13, 25, 0));
      expect(h.vitalsService.currentState, AlertState.waitingUserResponse);
      expect(mode2Calls, 0);
    });

    test('V. Existing AthenaTriggerService daily_pulse scheduler remains intact and untouched by C3-C1', () async {
      final hitPaths = <String>[];
      final h = await _buildTestHarness(
        handler: (request) async {
          hitPaths.add(request.url.path);
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'patient_A',
                'device_id': 'dev_c3c1_01',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_A',
                'is_primary_consilium_completed': true,
                'weekly_sprint_number': 1,
                'current_calendar_week': 1,
                'current_calendar_day': 2,
                'is_weekly_consilium_completed': false,
              }),
              200,
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            expect(body['event_type'], 'daily_pulse');
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_A',
                'patient_id': 'patient_A',
                'reply': 'Good morning! How is your energy level today?',
                'emergency_trigger': false,
              }),
              200,
            );
          }
          return http.Response('{}', 200);
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // Ensure Vault has a consilium cycle, initial greeting anchor, and last prompt was > 24h ago
      h.vaultService.saveCuratorChatMessage({
        'sender': 'curator',
        'text': 'Welcome to Aegis!',
      });
      h.vaultService.updateAthenaLastPromptTime(
        h.timeService.now.subtract(const Duration(hours: 25)).millisecondsSinceEpoch,
      );

      final triggerService = AthenaTriggerService();
      final sent = await triggerService.checkAndTrigger(
        vaultService: h.vaultService,
        timeService: h.timeService,
        apiClient: h.apiClient,
        authSessionManager: h.authManager,
      );

      expect(sent, isTrue);
      expect(hitPaths, contains('/api/v1/client/chat/athena'));
      expect(h.vaultService.hasUnreadAthenaMessage, isTrue);
    });

    testWidgets('W (UI pending banner). Offline real workout displays pending sync banner with RETRY and confirms on retry', (tester) async {
      bool failFirst = true;
      int postCount = 0;

      final h = await _buildTestHarness(
        handler: (request) async {
          postCount++;
          if (failFirst) {
            throw http.ClientException('Temporary offline');
          }
          final body = json.decode(request.body) as Map<String, dynamic>;
          return http.Response(
            json.encode(_episodeResponseJson(
              episodeId: 'ep_real_confirmed',
              sessionId: body['session_id'] as String?,
              status: 'workout_confirmed',
            )),
            200,
          );
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // Trigger real watch_sensor spike -> provenance preserved
      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 13, 30, 0),
        source: 'watch_sensor',
        isSimulated: false,
      );
      expect(h.vitalsService.currentEvent?.source, 'watch_sensor');
      expect(h.vitalsService.currentEvent?.isSimulated, isFalse);

      // Start workout while offline -> local workout starts, pending server confirmation
      final offlineYes = await h.vitalsService.handleUserActivityResponse(isActivity: true);
      expect(offlineYes.succeeded, isFalse);
      expect(offlineYes.isPending, isTrue);
      expect(h.vitalsService.hasUnconfirmedWorkout, isTrue);

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider.value(value: h.timeService),
            ChangeNotifierProvider.value(value: h.vaultService),
            ChangeNotifierProvider.value(value: h.authManager),
            Provider.value(value: h.apiClient),
            ChangeNotifierProvider.value(value: h.vitalsService),
          ],
          child: const MaterialApp(
            home: Scaffold(
              body: WorkoutSessionModal(debugToolsEnabledOverride: false),
            ),
          ),
        ),
      );
      await tester.pump();

      // Must show pending server sync banner (NOT falsely confirmed!)
      expect(find.byKey(const Key('workout_server_sync_pending_banner')), findsOneWidget);
      expect(find.byKey(const Key('workout_retry_mode2_btn')), findsOneWidget);

      // Restore network & tap RETRY button in WorkoutSessionModal
      failFirst = false;
      await tester.tap(find.byKey(const Key('workout_retry_mode2_btn')));
      await tester.pumpAndSettle();

      expect(postCount, 2);
      expect(h.vitalsService.isWorkoutServerConfirmed, isTrue);
      expect(find.byKey(const Key('workout_server_sync_pending_banner')), findsNothing);
    });

    testWidgets('E (UI) + S (UI). 10 rapid button taps in VitalsActivityCheckModal -> 1 POST; 409 conflict hides Retry button', (tester) async {
      int postCount = 0;
      final completer = Completer<http.Response>();

      final h = await _buildTestHarness(
        handler: (request) async {
          postCount++;
          return completer.future;
        },
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerRealSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 19, 13, 35, 0),
        source: 'watch_sensor',
        isSimulated: false,
      );

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider.value(value: h.timeService),
            ChangeNotifierProvider.value(value: h.vaultService),
            ChangeNotifierProvider.value(value: h.authManager),
            Provider.value(value: h.apiClient),
            ChangeNotifierProvider.value(value: h.vitalsService),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) => Scaffold(
                body: ElevatedButton(
                  onPressed: () => VitalsActivityCheckModal.show(ctx),
                  child: const Text('Open Alert'),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Open Alert'));
      await tester.pumpAndSettle();

      // 10 rapid taps on No button
      for (int i = 0; i < 10; i++) {
        await tester.tap(find.byKey(const Key('mode2_no_button')), warnIfMissed: false);
        await tester.pump();
      }
      expect(postCount, 1);

      // Server returns 409 mode2_idempotency_conflict -> error banner shown, Retry button MUST NOT appear
      completer.complete(
        http.Response(
          json.encode({
            'detail': {
              'code': 'mode2_idempotency_conflict',
              'message': 'Conflict: idempotency key mismatch.',
            },
          }),
          409,
          headers: {'x-aegis-error-code': 'mode2_idempotency_conflict'},
        ),
      );
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('mode2_modal_error_banner')), findsOneWidget);
      expect(find.byKey(const Key('mode2_modal_retry_btn')), findsNothing);
    });
  });
}
