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
  String deviceId = 'dev_c3c1_2_01',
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
  const s = 'c2lnbmF0dXJlX2MzYzFfMl90ZXN0X3Rva2Vu';
  return '$h.$p.$s';
}

AuthSession _buildAuthSession({
  required String patientId,
  String deviceId = 'dev_c3c1_2_01',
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
  String episodeId = 'ep_c3c1_2_001',
  String cycleId = 'cycle_A',
  String? sessionId,
  String status = 'active',
  int baselinePulse = 68,
  int triggerPulse = 148,
  String? triggerSource,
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
    'started_at_utc': '2026-11-20T08:00:00Z',
    'baseline_pulse': baselinePulse,
    'trigger_pulse': triggerPulse,
    'trigger_source': ?triggerSource,
    'min_pulse': baselinePulse,
    'max_pulse': triggerPulse,
    'latest_pulse': triggerPulse,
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
  VitalsSyncQueue syncQueue,
  InMemoryAuthTokenStorage tokenStorage,
})> _buildHarness({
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
      clinicalRationale: 'C3-C1.2 test thresholds',
    ).toJson(),
  );
  await vaultService.recordClientReports(
    cycleId: cycleId,
    reports: [
      ClientModelReportResponse.fromJson({
        'report_id': 'rep_c3c1_2_$cycleId',
        'cycle_id': cycleId,
        'model': 'gemini-3.1-pro',
        'report_type': 'user_overall_report',
        'privacy_level': 'client_facing',
        'version': 1,
        'content': {
          'title': 'Primary Consilium',
          'summary': 'Baseline established.',
          'report_date': '2026-11-20',
        },
        'created_at': '2026-11-20T07:00:00Z',
      }),
    ],
    expectedPatientId: patientId,
  );

  final syncQueue = VitalsSyncQueue(
    apiClient: apiClient,
    authSessionManager: authManager,
    activeCycleId: cycleId,
    enforcePatientIsolation: true,
  );
  await syncQueue.init();

  final vitalsService = VitalsMonitorService(
    timeService,
    vaultService,
    authSessionManager: authManager,
    apiClient: apiClient,
    syncQueue: syncQueue,
  );

  return (
    timeService: timeService,
    vaultService: vaultService,
    authManager: authManager,
    apiClient: apiClient,
    vitalsService: vitalsService,
    syncQueue: syncQueue,
    tokenStorage: tokenStorage,
  );
}

void _triggerSpike(
  VitalsMonitorService vitals, {
  required DateTime spikeTime,
  int baseline = 68,
  int spikePulse = 150,
  String source = 'watch_sensor',
  bool isSimulated = false,
  int? spo2,
}) {
  vitals.onNewPulseRead(
    baseline,
    timestamp: spikeTime.subtract(const Duration(minutes: 2)),
    source: source,
    isSimulated: isSimulated,
  );
  vitals.onNewPulseRead(
    baseline + 2,
    timestamp: spikeTime.subtract(const Duration(minutes: 1)),
    source: source,
    isSimulated: isSimulated,
  );
  vitals.onNewPulseRead(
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

  group('C3-C1.2: Flutter Mode 2 Measurement Provenance Integration (1-13)', () {
    test('1 & 2. Real watch_sensor and manual_input serialize exact source and is_simulated=false and parse trigger_source', () async {
      final capturedBodies = <Map<String, dynamic>>[];

      final h = await _buildHarness(
        handler: (request) async {
          final body = json.decode(request.body) as Map<String, dynamic>;
          capturedBodies.add(body);
          return http.Response(
            json.encode(_episodeResponseJson(
              episodeId: 'ep_${capturedBodies.length}',
              sessionId: body['session_id'] as String?,
              triggerSource: body['source'] as String?,
              lastAthenaReply: 'Monitoring your heart rate.',
            )),
            200,
          );
        },
      );
      addTearDown(() {
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // 1. Real watch_sensor
      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 8, 0, 0),
        source: 'watch_sensor',
        isSimulated: false,
      );
      final rWatch = await h.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(rWatch.succeeded, isTrue);
      expect(rWatch.episode?.triggerSource, 'watch_sensor');
      expect(capturedBodies[0]['source'], 'watch_sensor');
      expect(capturedBodies[0]['is_simulated'], isFalse);

      // 2. Real manual_input (must NOT be rewritten to watch_sensor!)
      h.vitalsService.resetToIdle();
      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 8, 10, 0),
        source: 'manual_input',
        isSimulated: false,
      );
      final rManual = await h.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(rManual.succeeded, isTrue);
      expect(rManual.episode?.triggerSource, 'manual_input');
      expect(capturedBodies[1]['source'], 'manual_input');
      expect(capturedBodies[1]['is_simulated'], isFalse);
    });

    test('3, 4, 5. test_chip, simulated, and contradictory provenance combinations -> 0 clinical AI POSTs, 0 CuratorAgent, 0 emergency_trigger', () async {
      int httpCalls = 0;

      final h = await _buildHarness(
        handler: (request) async {
          httpCalls++;
          return http.Response(
            json.encode(_episodeResponseJson(emergencyTrigger: true)),
            200,
          );
        },
      );
      addTearDown(() {
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // Scenarios A, B, C, D from Section 5:
      final blockedCombos = [
        (source: 'test_chip', isSimulated: true, label: 'A: test_chip + isSimulated=true'),
        (source: 'simulated', isSimulated: true, label: 'B: simulated + isSimulated=true'),
        (source: 'watch_sensor', isSimulated: true, label: 'C: watch_sensor + isSimulated=true'),
        (source: 'test_chip', isSimulated: false, label: 'D1: test_chip + isSimulated=false'),
        (source: 'simulated', isSimulated: false, label: 'D2: simulated + isSimulated=false'),
      ];

      int minuteOffset = 0;
      for (final combo in blockedCombos) {
        minuteOffset += 5;
        h.vitalsService.reset();
        _triggerSpike(
          h.vitalsService,
          spikeTime: DateTime.utc(2026, 11, 20, 8, minuteOffset, 0),
          source: combo.source,
          isSimulated: combo.isSimulated,
        );

        final resNo = await h.vitalsService.handleUserActivityResponse(
          isActivity: false,
        );

        expect(resNo.succeeded, isFalse, reason: combo.label);
        expect(resNo.isSimulatedBlocked, isTrue, reason: combo.label);
        expect(resNo.isValidationRejected, isTrue, reason: combo.label);
        expect(resNo.emergencyTrigger, isFalse, reason: combo.label);
        expect(resNo.errorCode, 'mode2_simulated_measurement_not_allowed', reason: combo.label);
        expect(h.vitalsService.pendingEmergencyTrigger, isFalse, reason: combo.label);
        expect(h.vitalsService.hasPendingMode2Response, isFalse, reason: combo.label);
      }

      expect(httpCalls, 0, reason: 'No simulated or contradictory combination may fire a clinical Mode 2 POST');
      expect(
        h.vaultService.getCuratorChatHistory(),
        isEmpty,
        reason: 'No local AI fallback or Curator chat message allowed',
      );
      expect(
        h.vaultService.getWorkoutSessions(),
        isEmpty,
        reason: 'Blocked simulated spike must not create clinical workout session',
      );
    });

    testWidgets('6. Server HTTP 422 mode2_simulated_measurement_not_allowed -> clear UI error, 0 retries, 0 EmergencyMedicalModal, marks local workout simulated', (tester) async {
      int postCount = 0;
      int finishCount = 0;

      final h = await _buildHarness(
        handler: (request) async {
          if (request.url.path == '/api/v1/vitals/mode2/workout-response') {
            postCount++;
            return http.Response(
              json.encode({
                'detail': {
                  'code': 'mode2_simulated_measurement_not_allowed',
                  'message': 'Measurement matches a simulated record in DB and cannot trigger Mode 2.',
                },
              }),
              422,
              headers: {'x-aegis-error-code': 'mode2_simulated_measurement_not_allowed'},
            );
          }
          if (request.url.path == '/api/v1/vitals/mode2/workout-finish') {
            finishCount++;
            return http.Response(json.encode({'status': 'recovery'}), 200);
          }
          return http.Response('{}', 200);
        },
      );
      addTearDown(() {
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // Part 6a: No-response receives server 422 mode2_simulated_measurement_not_allowed
      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 8, 40, 0),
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
            ChangeNotifierProvider.value(value: h.syncQueue),
            ChangeNotifierProvider.value(value: h.vitalsService),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) => Scaffold(
                body: ElevatedButton(
                  onPressed: () => VitalsActivityCheckModal.show(ctx),
                  child: const Text('Open Modal'),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Open Modal'));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('mode2_no_button')));
      await tester.pumpAndSettle();

      expect(postCount, 1);
      expect(find.byKey(const Key('mode2_modal_error_banner')), findsOneWidget);
      expect(find.byKey(const Key('mode2_modal_retry_btn')), findsNothing);
      expect(find.byType(CuratorChatScreen), findsNothing);
      expect(find.byType(EmergencyMedicalModal), findsNothing);
      expect(h.vitalsService.hasPendingMode2Response, isFalse);
      expect(h.vaultService.getCuratorChatHistory(), isEmpty);

      // Part 6b: Yes-response receives server 422 mode2_simulated_measurement_not_allowed ->
      // existing local WorkoutSession is marked simulated and finishing it does NOT send workout-finish!
      h.vitalsService.reset();
      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 8, 45, 0),
        source: 'watch_sensor',
        isSimulated: false,
      );
      final yes422 = await h.vitalsService.handleUserActivityResponse(isActivity: true);
      expect(postCount, 2);
      expect(yes422.succeeded, isFalse);
      expect(yes422.isSimulatedBlocked, isTrue);
      expect(h.vitalsService.isWorkoutServerConfirmed, isFalse);
      expect(h.vitalsService.isCurrentWorkoutSimulated, isTrue);
      expect(h.vaultService.isWorkoutSessionSimulated(yes422.sessionId!), isTrue);
      expect(finishCount, 0);
    });

    testWidgets('7. Simulated local WorkoutSession (test_chip) -> 0 workout-response POST, local debug UI works, Finish sends 0 workout-finish POSTs', (tester) async {
      int workoutResponseCalls = 0;
      int workoutFinishCalls = 0;

      final h = await _buildHarness(
        handler: (request) async {
          if (request.url.path == '/api/v1/vitals/mode2/workout-response') {
            workoutResponseCalls++;
          }
          if (request.url.path == '/api/v1/vitals/mode2/workout-finish') {
            workoutFinishCalls++;
          }
          return http.Response(json.encode({'status': 'ok'}), 200);
        },
      );
      addTearDown(() {
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 8, 50, 0),
        source: 'test_chip',
        isSimulated: true,
      );

      final yesSim = await h.vitalsService.handleUserActivityResponse(isActivity: true);
      expect(yesSim.succeeded, isFalse);
      expect(yesSim.isSimulatedBlocked, isTrue);
      expect(workoutResponseCalls, 0);
      expect(h.vitalsService.currentState, AlertState.workoutActive);
      expect(h.vitalsService.isCurrentWorkoutSimulated, isTrue);
      expect(h.vitalsService.hasPendingMode2Response, isFalse);

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider.value(value: h.timeService),
            ChangeNotifierProvider.value(value: h.vaultService),
            ChangeNotifierProvider.value(value: h.authManager),
            Provider.value(value: h.apiClient),
            ChangeNotifierProvider.value(value: h.syncQueue),
            ChangeNotifierProvider.value(value: h.vitalsService),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) => Scaffold(
                body: ElevatedButton(
                  onPressed: () => WorkoutSessionModal.show(
                    ctx,
                    debugToolsEnabledOverride: false,
                  ),
                  child: const Text('Open Workout'),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Open Workout'));
      await tester.pumpAndSettle();

      // Shows simulated badge + local-only banner; MUST NOT show clinical server RETRY banner!
      expect(find.byKey(const Key('workout_simulated_badge')), findsOneWidget);
      expect(find.byKey(const Key('workout_simulated_local_only_banner')), findsOneWidget);
      expect(find.byKey(const Key('workout_server_sync_pending_banner')), findsNothing);
      expect(find.byKey(const Key('workout_retry_mode2_btn')), findsNothing);

      // Tap "FINISH WORKOUT" -> opens "Finish workout?" confirmation -> "Yes, finish"
      await tester.tap(find.text('FINISH WORKOUT'));
      await tester.pumpAndSettle();
      expect(find.text('Finish workout?'), findsOneWidget);
      expect(find.text('Yes, finish'), findsOneWidget);
      expect(find.text('Cancel'), findsOneWidget);

      await tester.tap(find.byKey(const Key('workout_finish_confirm_yes_button')));
      await tester.pumpAndSettle();

      expect(h.vitalsService.currentState, AlertState.postWorkoutRecovery);
      expect(workoutResponseCalls, 0);
      expect(workoutFinishCalls, 0);
      expect(h.syncQueue.pendingWorkoutFinishCount, 0);
    });

    testWidgets('8. Real watch_sensor workout -> sends workout-response AND workout-finish with identical session_id', (tester) async {
      String? startSessionId;
      String? finishSessionId;

      final h = await _buildHarness(
        handler: (request) async {
          final body = request.body.isNotEmpty
              ? json.decode(request.body) as Map<String, dynamic>
              : <String, dynamic>{};
          if (request.url.path == '/api/v1/vitals/mode2/workout-response') {
            startSessionId = body['session_id'] as String?;
            expect(body['source'], 'watch_sensor');
            expect(body['is_simulated'], isFalse);
            return http.Response(
              json.encode(_episodeResponseJson(
                sessionId: startSessionId,
                triggerSource: 'watch_sensor',
                workoutContext: 'confirmed_workout',
              )),
              200,
            );
          }
          if (request.url.path == '/api/v1/vitals/mode2/workout-finish') {
            finishSessionId = body['session_id'] as String?;
            return http.Response(json.encode({'status': 'recovery'}), 200);
          }
          return http.Response(
            json.encode({'cycle_id': 'cycle_A', 'patient_id': 'patient_A', 'status': 'active'}),
            200,
          );
        },
      );
      addTearDown(() {
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 9, 0, 0),
        source: 'watch_sensor',
        isSimulated: false,
      );

      final yesReal = await h.vitalsService.handleUserActivityResponse(isActivity: true);
      expect(yesReal.succeeded, isTrue);
      expect(startSessionId, isNotNull);

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider.value(value: h.timeService),
            ChangeNotifierProvider.value(value: h.vaultService),
            ChangeNotifierProvider.value(value: h.authManager),
            Provider.value(value: h.apiClient),
            ChangeNotifierProvider.value(value: h.syncQueue),
            ChangeNotifierProvider.value(value: h.vitalsService),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) => Scaffold(
                body: ElevatedButton(
                  onPressed: () => WorkoutSessionModal.show(
                    ctx,
                    debugToolsEnabledOverride: false,
                  ),
                  child: const Text('Open Workout'),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Open Workout'));
      await tester.pumpAndSettle();

      // Verify Cancel keeps workout open without sending workout-finish
      await tester.tap(find.text('FINISH WORKOUT'));
      await tester.pumpAndSettle();
      expect(find.text('Finish workout?'), findsOneWidget);
      await tester.tap(find.byKey(const Key('workout_finish_confirm_cancel_button')));
      await tester.pumpAndSettle();
      expect(finishSessionId, isNull);
      expect(h.vitalsService.currentState, AlertState.workoutActive);

      // Now confirm Yes, finish -> dispatches workout-finish with identical session_id
      await tester.tap(find.text('FINISH WORKOUT'));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('workout_finish_confirm_yes_button')));
      await tester.pumpAndSettle();

      expect(finishSessionId, startSessionId);
    });

    test('9. Timeout -> retry preserves unchanged source, is_simulated, measured_at, and Idempotency-Key', () async {
      int attempt = 0;
      final sentKeys = <String>[];
      final sentBodies = <Map<String, dynamic>>[];

      final h = await _buildHarness(
        chatTimeout: const Duration(milliseconds: 60),
        handler: (request) async {
          attempt++;
          sentKeys.add(request.headers['Idempotency-Key'] ?? '');
          sentBodies.add(json.decode(request.body) as Map<String, dynamic>);
          if (attempt == 1) {
            await Future<void>.delayed(const Duration(milliseconds: 200));
          }
          return http.Response(
            json.encode(_episodeResponseJson(
              triggerSource: 'manual_input',
              idempotentReplay: true,
            )),
            200,
            headers: {'x-aegis-idempotent-replay': 'true'},
          );
        },
      );
      addTearDown(() {
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      final spikeTime = DateTime.utc(2026, 11, 20, 9, 10, 0);
      _triggerSpike(
        h.vitalsService,
        spikeTime: spikeTime,
        source: 'manual_input',
        isSimulated: false,
      );

      final r1 = await h.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(r1.succeeded, isFalse);
      expect(r1.errorCode, 'timeout');

      h.timeService.fastForward(const Duration(minutes: 4));

      final r2 = await h.vitalsService.retryPendingMode2Response();
      expect(r2.succeeded, isTrue);
      expect(attempt, 2);
      expect(sentKeys[1], sentKeys[0]);
      expect(sentBodies[1]['source'], 'manual_input');
      expect(sentBodies[1]['is_simulated'], isFalse);
      expect(sentBodies[1]['measured_at'], spikeTime.toIso8601String());
    });

    test('10. Legacy PendingMode2ResponseOperation without source / is_simulated deserializes safely without fabricating watch_sensor or is_simulated=false', () async {
      final capturedBodies = <Map<String, dynamic>>[];

      final h = await _buildHarness(
        handler: (request) async {
          final body = json.decode(request.body) as Map<String, dynamic>;
          capturedBodies.add(body);
          return http.Response(
            json.encode(_episodeResponseJson(
              episodeId: 'ep_legacy_pending',
              triggerSource: 'unknown',
            )),
            200,
          );
        },
      );
      addTearDown(() {
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // Deserialize a legacy JSON record that had NO 'source' and NO 'is_simulated' fields
      final legacyOp = PendingMode2ResponseOperation.fromJson({
        'patient_id': 'patient_A',
        'cycle_id': 'cycle_A',
        'idempotency_key': 'mode2_legacy_key_01',
        'is_workout': false,
        'trigger_pulse': 146,
        'baseline_pulse': 68,
        'measured_at_utc': '2026-11-20T09:15:00.000Z',
        'status': 'timeout_uncertain',
        'created_at_utc': '2026-11-20T09:15:01.000Z',
        'updated_at_utc': '2026-11-20T09:15:01.000Z',
      });

      expect(legacyOp, isNotNull);
      expect(legacyOp!.source, isNull, reason: 'Legacy pending must NOT fabricate watch_sensor');
      expect(legacyOp.isSimulated, isNull, reason: 'Legacy pending must NOT fabricate is_simulated=false');
      expect(legacyOp.isProvenanceSimulated, isFalse);

      await h.vaultService.savePendingMode2ResponseOperation(
        legacyOp,
        expectedPatientId: 'patient_A',
      );

      final retryRes = await h.vitalsService.retryPendingMode2Response();
      expect(retryRes.succeeded, isTrue);
      expect(retryRes.episode?.triggerSource, 'unknown');
      expect(capturedBodies.single.containsKey('source'), isFalse);
      expect(capturedBodies.single.containsKey('is_simulated'), isFalse);
      expect(capturedBodies.single['idempotency_key'], 'mode2_legacy_key_01');

      // Scenario G: explicit source='unknown' is serialized as 'unknown', NEVER upgraded to 'watch_sensor'
      h.vitalsService.reset();
      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 9, 18, 0),
        source: 'unknown',
        isSimulated: false,
      );
      final unknownRes = await h.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(unknownRes.succeeded, isTrue);
      expect(capturedBodies.last['source'], 'unknown');
      expect(capturedBodies.last['is_simulated'], isFalse);
    });

    test('11 & 12. Patient A -> Patient B switch discards late response; Neo cycle switch isolates pending operation by cycleId', () async {
      final completer = Completer<http.Response>();

      final h = await _buildHarness(
        patientId: 'patient_A',
        cycleId: 'cycle_A1',
        handler: (request) => completer.future,
      );
      addTearDown(() {
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      // 12. Pending from cycle_A1 must NOT be returned when active cycle switches to Neo cycle_A2
      await h.vaultService.savePendingMode2ResponseOperation(
        const PendingMode2ResponseOperation(
          patientId: 'patient_A',
          cycleId: 'cycle_A1',
          idempotencyKey: 'mode2_cycle_A1_key',
          isWorkout: false,
          triggerPulse: 150,
          measuredAtUtc: '2026-11-20T09:20:00.000Z',
          source: 'watch_sensor',
          isSimulated: false,
          status: 'timeout_uncertain',
          createdAtUtc: '2026-11-20T09:20:01.000Z',
          updatedAtUtc: '2026-11-20T09:20:01.000Z',
        ),
        expectedPatientId: 'patient_A',
      );
      expect(
        h.vaultService.getPendingMode2ResponseOperationForCycle('cycle_A1', expectedPatientId: 'patient_A'),
        isNotNull,
      );
      expect(
        h.vaultService.getPendingMode2ResponseOperationForCycle('cycle_A2_neo', expectedPatientId: 'patient_A'),
        isNull,
        reason: 'Pending op from old Cycle 1 must NOT apply to Neo Cycle 2',
      );
      await h.vaultService.clearPendingMode2ResponseOperation(expectedPatientId: 'patient_A');

      // 11. Patient A -> Patient B switch while POST is in flight discards late response
      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 9, 25, 0),
        source: 'watch_sensor',
        isSimulated: false,
      );
      final inFlight = h.vitalsService.handleUserActivityResponse(isActivity: false);

      await h.tokenStorage.saveSession(_buildAuthSession(patientId: 'patient_B'));
      h.authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_B'),
        status: AuthSessionStatus.authenticated,
      );
      await h.vaultService.setActivePatientId('patient_B');
      h.vitalsService.setActivePatientId('patient_B');

      completer.complete(
        http.Response(
          json.encode(_episodeResponseJson(
            episodeId: 'ep_late_A',
            emergencyTrigger: true,
            lastAthenaReply: 'Private Patient A alert',
          )),
          200,
        ),
      );

      final res = await inFlight;
      expect(res.discardedDueToSessionSwitch, isTrue);
      expect(h.vitalsService.pendingEmergencyTrigger, isFalse);
      expect(h.vitalsService.currentState, AlertState.idle);
    });

    testWidgets('13. Real watch_sensor event with emergency_trigger=true still displays EmergencyMedicalModal on top of CuratorChatScreen', (tester) async {
      final h = await _buildHarness(
        handler: (request) async {
          if (request.url.path == '/api/v1/vitals/mode2/workout-response') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            expect(body['source'], 'watch_sensor');
            expect(body['is_simulated'], isFalse);
            return http.Response(
              json.encode(_episodeResponseJson(
                episodeId: 'ep_real_emerg',
                triggerSource: 'watch_sensor',
                lastAthenaReply: 'Emergency: critical pulse detected at rest.',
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
                    'text': 'Emergency: critical pulse detected at rest.',
                    'timestamp': '2026-11-20T09:30:00Z',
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
        h.syncQueue.dispose();
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
        h.apiClient.close();
      });

      _triggerSpike(
        h.vitalsService,
        spikeTime: DateTime.utc(2026, 11, 20, 9, 30, 0),
        spikePulse: 178,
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
            ChangeNotifierProvider.value(value: h.syncQueue),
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
      await tester.tap(find.byKey(const Key('mode2_no_button')));
      await tester.pumpAndSettle();

      expect(find.byType(CuratorChatScreen), findsOneWidget);
      expect(find.byType(EmergencyMedicalModal), findsOneWidget);
    });
  });
}
