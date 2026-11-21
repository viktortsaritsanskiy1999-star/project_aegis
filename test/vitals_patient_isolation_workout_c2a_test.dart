// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/workout_session_modal.dart';

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c2a_01',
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
  const s = 'c2lnbmF0dXJlX2MyYV90ZXN0X3Rva2Vu';
  return '$h.$p.$s';
}

AuthSession _buildAuthSession({
  required String patientId,
  String deviceId = 'dev_c2a_01',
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

  group('C2-A: VitalsSyncQueue Patient Isolation & Workout State Safety (A-K)', () {
    test('A. Measurement queue is empty, but pending workout finish exists -> flush() dispatches workout finish', () async {
      bool isOffline = true;
      final dispatchedFinishes = <Map<String, dynamic>>[];

      final mockClient = MockClient((request) async {
        if (isOffline) {
          throw http.ClientException('Simulated offline network');
        }
        if (request.url.path == '/api/v1/vitals/mode2/workout-finish') {
          final body = json.decode(request.body) as Map<String, dynamic>;
          dispatchedFinishes.add({
            'body': body,
            'auth': request.headers['authorization'],
          });
          return http.Response(
            json.encode({
              'episode_id': 'ep_w_01',
              'cycle_id': body['cycle_id'],
              'session_id': body['session_id'],
              'status': 'completed',
              'workout_context': 'confirmed_workout',
            }),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: mockClient,
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );

      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        activeCycleId: 'cycle_A1',
        enforcePatientIsolation: true,
      );
      await queue.init();

      // Measurement queue is strictly empty
      expect(queue.pendingCount, equals(0));

      // Notify workout finished while offline -> stored in _pendingWorkoutFinishes
      final item = await queue.notifyWorkoutFinished(
        cycleId: 'cycle_A1',
        sessionId: 'ws_1001',
      );
      expect(item, isNotNull);
      expect(item!.patientId, equals('patient_A'));
      expect(item.cycleId, equals('cycle_A1'));
      expect(item.sessionId, equals('ws_1001'));
      expect(queue.pendingCount, equals(0));
      expect(queue.pendingWorkoutFinishCount, equals(1));
      expect(dispatchedFinishes, isEmpty);

      // Network recovers; reset backoff and call flush() while _pendingItems is STILL empty
      isOffline = false;
      queue.resume();
      final result = await queue.flush();

      expect(result.status, equals(SyncStatus.success));
      expect(result.processedCount, equals(1));
      expect(queue.pendingWorkoutFinishCount, equals(0));
      expect(dispatchedFinishes.length, equals(1));
      expect(dispatchedFinishes.first['body']['cycle_id'], equals('cycle_A1'));
      expect(dispatchedFinishes.first['body']['session_id'], equals('ws_1001'));

      queue.dispose();
      authManager.dispose();
    });

    test('B & C. Patient A logs out, Patient B logs in -> A data never sent as B; A logs back in -> A data restored and sent', () async {
      bool failForPatientAInitially = true;
      final sentBatches = <Map<String, dynamic>>[];
      final sentWorkoutFinishes = <Map<String, dynamic>>[];

      final mockClient = MockClient((request) async {
        final authHeader = request.headers['authorization'] ?? '';
        final token = authHeader.replaceFirst('Bearer ', '').trim();
        final tokenPatient = AuthSessionManager.extractPatientIdFromJwt(token);

        if (request.url.path == '/api/v1/cycle/current') {
          final cycleId = tokenPatient == 'patient_A' ? 'cycle_A1' : 'cycle_B1';
          return http.Response(
            json.encode({
              'cycle_id': cycleId,
              'patient_id': tokenPatient,
              'status': 'active',
              'started_at': DateTime.now().toUtc().toIso8601String(),
            }),
            200,
          );
        }

        if (tokenPatient == 'patient_A' && failForPatientAInitially) {
          throw http.ClientException('Offline while Patient A finishes workout');
        }

        if (request.url.path == '/api/v1/vitals/mode2/workout-finish') {
          final body = json.decode(request.body) as Map<String, dynamic>;
          sentWorkoutFinishes.add({
            'token_patient': tokenPatient,
            'cycle_id': body['cycle_id'],
            'session_id': body['session_id'],
          });
          return http.Response(
            json.encode({'status': 'completed', 'cycle_id': body['cycle_id']}),
            200,
          );
        }

        if (request.url.path == '/api/v1/vitals/batch') {
          final body = json.decode(request.body) as Map<String, dynamic>;
          sentBatches.add({
            'token_patient': tokenPatient,
            'cycle_id': body['cycle_id'],
            'measurements': body['measurements'],
          });
          return http.Response(
            json.encode({
              'status': 'success',
              'cycle_id': body['cycle_id'],
              'recorded_count': (body['measurements'] as List).length,
              'deduplicated_count': 0,
              'batch_size': (body['measurements'] as List).length,
              'received_at': DateTime.now().toUtc().toIso8601String(),
            }),
            201,
          );
        }

        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: mockClient,
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );

      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      await queue.init();
      await queue.setActiveCycleId('cycle_A1');

      // Patient A enqueues a measurement and a workout finish while offline
      await queue.enqueue(
        HealthMeasurement(
          timestamp: DateTime.utc(2026, 11, 18, 10, 0, 0),
          pulse: 138,
          source: HealthDataSource.watchSensor,
          note: 'Patient A workout sample',
        ),
        sessionId: 'ws_pat_A',
        phase: 'workout',
      );
      await queue.notifyWorkoutFinished(
        cycleId: 'cycle_A1',
        sessionId: 'ws_pat_A',
      );

      expect(queue.pendingItemsForPatient('patient_A').length, equals(1));
      expect(queue.pendingWorkoutFinishesForPatient('patient_A').length, equals(1));
      expect(sentBatches, isEmpty);
      expect(sentWorkoutFinishes, isEmpty);

      // Patient A logs out
      authManager.setSessionForTesting(
        null,
        status: AuthSessionStatus.unauthenticated,
      );
      expect(queue.activePatientId, isNull);
      expect(queue.activeCycleId, isNull);

      // Patient B logs in and flushes
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_B'),
        status: AuthSessionStatus.authenticated,
      );
      expect(queue.activePatientId, equals('patient_B'));
      expect(queue.activePatientPendingItems, isEmpty);
      expect(queue.activePatientPendingWorkoutFinishes, isEmpty);

      // Even if Patient B calls flush(), Patient A's measurement and workout finish are NEVER sent!
      final flushBEmpty = await queue.flush();
      expect(flushBEmpty.status, equals(SyncStatus.idle));
      expect(sentBatches, isEmpty);
      expect(sentWorkoutFinishes, isEmpty);

      // Patient B enqueues and flushes their own measurement
      await queue.enqueue(
        HealthMeasurement(
          timestamp: DateTime.utc(2026, 11, 18, 10, 5, 0),
          pulse: 68,
          source: HealthDataSource.watchSensor,
          note: 'Patient B resting sample',
        ),
      );
      final flushB = await queue.flush();
      expect(flushB.status, equals(SyncStatus.success));
      expect(sentBatches.length, equals(1));
      expect(sentBatches.first['token_patient'], equals('patient_B'));
      expect(sentBatches.first['cycle_id'], equals('cycle_B1'));
      expect(sentWorkoutFinishes, isEmpty, reason: 'Patient A workout finish must never be sent under Patient B');

      // Patient A's items remain safely preserved in the queue
      expect(queue.pendingItemsForPatient('patient_A').length, equals(1));
      expect(queue.pendingWorkoutFinishesForPatient('patient_A').length, equals(1));

      // Scenario C: Patient A logs back in while online
      failForPatientAInitially = false;
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A', tokenSeq: 2),
        status: AuthSessionStatus.authenticated,
      );
      expect(queue.activePatientId, equals('patient_A'));
      expect(queue.activePatientPendingItems.length, equals(1));
      expect(queue.activePatientPendingWorkoutFinishes.length, equals(1));

      final flushA = await queue.flush();
      expect(flushA.status, equals(SyncStatus.success));
      expect(flushA.processedCount, equals(2)); // 1 workout finish + 1 measurement
      expect(queue.pendingItemsForPatient('patient_A'), isEmpty);
      expect(queue.pendingWorkoutFinishesForPatient('patient_A'), isEmpty);

      expect(sentWorkoutFinishes.length, equals(1));
      expect(sentWorkoutFinishes.first['token_patient'], equals('patient_A'));
      expect(sentWorkoutFinishes.first['cycle_id'], equals('cycle_A1'));
      expect(sentWorkoutFinishes.first['session_id'], equals('ws_pat_A'));

      expect(sentBatches.length, equals(2));
      expect(sentBatches.last['token_patient'], equals('patient_A'));
      expect(sentBatches.last['cycle_id'], equals('cycle_A1'));

      queue.dispose();
      authManager.dispose();
    });

    testWidgets('D. Switching patient during an active workout resets VitalsMonitorService and dismisses WorkoutSessionModal', (WidgetTester tester) async {
      final timeService = TimeService();
      timeService.resetToRealTime();
      final vaultService = VaultService(storage: vaultStorage);
      await vaultService.initFuture;

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      vaultService.bindAuthSessionManager(authManager);

      final vitalsService = VitalsMonitorService(
        timeService,
        vaultService,
        authSessionManager: authManager,
      );

      // 1. Login as Patient A and start an active workout
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );
      await tester.pump();

      vaultService.saveVitalsThresholds({
        'min_pessimum_bpm': 50,
        'max_pessimum_bpm': 130,
        'max_spike_delta_bpm': 35,
      });

      vitalsService.onNewPulseRead(70);
      vitalsService.onNewPulseRead(72);
      vitalsService.onNewPulseRead(145);
      expect(vitalsService.currentState, equals(AlertState.waitingUserResponse));

      await vitalsService.handleUserActivityResponse(
        isActivity: true,
      );
      expect(vitalsService.currentState, equals(AlertState.workoutActive));
      expect(vitalsService.currentSessionId, isNotNull);
      expect(vitalsService.workoutPulseLog, isNotEmpty);

      // Mount UI and open WorkoutSessionModal
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VaultService>.value(value: vaultService),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsService),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (context) => Scaffold(
                body: Center(
                  child: ElevatedButton(
                    onPressed: () => WorkoutSessionModal.show(context),
                    child: const Text('Open Workout Modal'),
                  ),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Open Workout Modal'));
      await tester.pumpAndSettle();
      expect(find.text('WORKOUT IN PROGRESS'), findsOneWidget);

      // 2. Switch from Patient A to Patient B during active workout
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_B'),
        status: AuthSessionStatus.authenticated,
      );
      await tester.pumpAndSettle();

      // VitalsMonitorService state for Patient B is completely clean & idle
      expect(vitalsService.activePatientId, equals('patient_B'));
      expect(vitalsService.currentState, equals(AlertState.idle));
      expect(vitalsService.currentSessionId, isNull);
      expect(vitalsService.workoutStartTime, isNull);
      expect(vitalsService.currentEvent, isNull);
      expect(vitalsService.workoutPulseLog, isEmpty);
      expect(vitalsService.pulseBuffer, isEmpty);

      // WorkoutSessionModal was automatically dismissed
      expect(find.text('WORKOUT IN PROGRESS'), findsNothing);

      // 3. When Patient A logs back in, Patient A's historical workout pulse log is restored in idle mode
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A', tokenSeq: 2),
        status: AuthSessionStatus.authenticated,
      );
      await tester.pump();
      expect(vitalsService.activePatientId, equals('patient_A'));
      expect(vitalsService.currentState, equals(AlertState.idle));
      expect(vitalsService.workoutPulseLog, isNotEmpty);

      vitalsService.dispose();
      vaultService.dispose();
      authManager.dispose();
    });

    test('E. Patient switch during an in-flight HTTP request does not write old result into new patient state', () async {
      final cycleCompleter = Completer<http.Response>();

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/cycle/current') {
          return await cycleCompleter.future;
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: mockClient,
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );

      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      await queue.init();

      // Start resolving cycle for Patient A (in-flight HTTP request)
      final inFlightFuture = queue.resolveActiveCycle(force: true);

      // Switch to Patient B BEFORE Patient A's HTTP response arrives
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_B'),
        status: AuthSessionStatus.authenticated,
      );
      expect(queue.activePatientId, equals('patient_B'));
      expect(queue.activeCycleId, isNull);

      // Now complete the in-flight response for Patient A
      cycleCompleter.complete(
        http.Response(
          json.encode({
            'cycle_id': 'cycle_A_stale',
            'patient_id': 'patient_A',
            'status': 'active',
            'started_at': DateTime.now().toUtc().toIso8601String(),
          }),
          200,
        ),
      );

      final resolved = await inFlightFuture;
      expect(resolved, isFalse);
      // Patient B's state MUST NOT have received Patient A's cycle!
      expect(queue.activePatientId, equals('patient_B'));
      expect(queue.activeCycleId, isNull);
      expect(queue.isCycleConfirmedByServer, isFalse);

      queue.dispose();
      authManager.dispose();
    });

    test('F. Network timeout, retry, and repeated flush/notifyWorkoutFinished -> zero duplicate workout completions', () async {
      int finishRequestsCount = 0;
      bool shouldTimeout = true;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/vitals/mode2/workout-finish') {
          finishRequestsCount++;
          if (shouldTimeout) {
            throw TimeoutException('Simulated network timeout on workout finish');
          }
          return http.Response(
            json.encode({'status': 'completed', 'cycle_id': 'cycle_A1'}),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: mockClient,
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );

      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        activeCycleId: 'cycle_A1',
        enforcePatientIsolation: true,
      );
      await queue.init();

      // 1. First notifyWorkoutFinished times out -> stays in queue with retryCount == 1
      await queue.notifyWorkoutFinished(
        cycleId: 'cycle_A1',
        sessionId: 'ws_dedup_01',
      );
      expect(finishRequestsCount, equals(1));
      expect(queue.pendingWorkoutFinishCount, equals(1));
      expect(queue.pendingWorkoutFinishes.first.retryCount, equals(1));

      // 2. Repeated notifyWorkoutFinished for the same session while still queued does not create a 2nd entry
      await queue.notifyWorkoutFinished(
        cycleId: 'cycle_A1',
        sessionId: 'ws_dedup_01',
      );
      expect(queue.pendingWorkoutFinishCount, equals(1));

      // 3. Network recovers; resume and flush -> succeeds
      shouldTimeout = false;
      queue.resume();
      final res1 = await queue.flush();
      expect(res1.status, equals(SyncStatus.success));
      expect(res1.processedCount, equals(1));
      expect(queue.pendingWorkoutFinishCount, equals(0));
      expect(finishRequestsCount, equals(2)); // 1 timeout + 1 success

      // 4. Subsequent flushes and duplicate notifyWorkoutFinished for the same session send 0 extra requests
      final res2 = await queue.flush();
      expect(res2.status, equals(SyncStatus.idle));
      await queue.notifyWorkoutFinished(
        cycleId: 'cycle_A1',
        sessionId: 'ws_dedup_01',
      );
      expect(finishRequestsCount, equals(2));

      queue.dispose();
      authManager.dispose();
    });

    test('G. Flutter restart with pending queue items and workout finishes preserves patient ownership and cycle bindings', () async {
      final offlineClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => throw http.ClientException('Offline')),
      );
      final authManager1 = AuthSessionManager(
        apiClient: offlineClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager1.initialize();
      authManager1.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );

      final queue1 = VitalsSyncQueue(
        apiClient: offlineClient,
        authSessionManager: authManager1,
        activeCycleId: 'cycle_A_persist',
        enforcePatientIsolation: true,
      );
      await queue1.init();

      await queue1.enqueue(
        HealthMeasurement(
          timestamp: DateTime.utc(2026, 11, 18, 12, 0, 0),
          pulse: 128,
          source: HealthDataSource.watchSensor,
        ),
        sessionId: 'ws_restart_01',
        phase: 'workout',
      );
      await queue1.notifyWorkoutFinished(
        cycleId: 'cycle_A_persist',
        sessionId: 'ws_restart_01',
      );

      expect(queue1.pendingCount, equals(1));
      expect(queue1.pendingWorkoutFinishCount, equals(1));
      queue1.dispose();
      authManager1.dispose();

      // Simulate app restart with a fresh VitalsSyncQueue reading from SharedPreferences
      AuthSessionManager.resetActiveInstancesForTesting();
      final authManager2 = AuthSessionManager(
        apiClient: offlineClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager2.initialize();
      authManager2.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );

      final queue2 = VitalsSyncQueue(
        apiClient: offlineClient,
        authSessionManager: authManager2,
        enforcePatientIsolation: true,
      );
      await queue2.init();

      expect(queue2.activePatientId, equals('patient_A'));
      expect(queue2.activeCycleId, equals('cycle_A_persist'));
      expect(queue2.pendingCount, equals(1));
      expect(queue2.pendingItems.first.patientId, equals('patient_A'));
      expect(queue2.pendingItems.first.cycleId, equals('cycle_A_persist'));
      expect(queue2.pendingWorkoutFinishCount, equals(1));
      expect(queue2.pendingWorkoutFinishes.first.patientId, equals('patient_A'));
      expect(queue2.pendingWorkoutFinishes.first.cycleId, equals('cycle_A_persist'));
      expect(queue2.pendingWorkoutFinishes.first.sessionId, equals('ws_restart_01'));

      queue2.dispose();
      authManager2.dispose();
    });

    test('H. Legacy records without reliable patient_id are quarantined, never auto-assigned, and never sent under another session', () async {
      final legacySnapshot = {
        'version': 2,
        'saved_at': DateTime.utc(2026, 11, 18, 9, 0, 0).toIso8601String(),
        'active_cycle_id': 'cycle_legacy',
        'event_counter': 5,
        'pending': [
          {
            'event_id': 'evt_unattributed_1',
            'idempotency_key': 'idem_cycle_legacy_evt_unattributed_1',
            'cycle_id': 'cycle_legacy',
            'patient_id': null,
            'dto': {
              'cycle_id': 'cycle_legacy',
              'measured_at': DateTime.utc(2026, 11, 18, 9, 0, 0).toIso8601String(),
              'source': 'watch_sensor',
              'pulse': 82,
              'is_simulated': false,
              'is_historical': false,
              'phase': 'standby',
            },
            'enqueued_at': DateTime.utc(2026, 11, 18, 9, 0, 0).toIso8601String(),
            'retry_count': 0,
            'is_quarantined': false,
          }
        ],
        'quarantine': [],
        'pending_workout_finishes': [
          {
            'cycle_id': 'cycle_legacy',
            'session_id': 'ws_legacy_unattributed',
          }
        ],
      };

      SharedPreferences.setMockInitialValues({
        'aegis_vitals_sync_snapshot_v2': json.encode(legacySnapshot),
      });

      int networkDispatches = 0;
      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((request) async {
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_B1',
                'patient_id': 'patient_B',
                'status': 'active',
                'started_at': DateTime.now().toUtc().toIso8601String(),
              }),
              200,
            );
          }
          networkDispatches++;
          return http.Response('{}', 200);
        }),
      );

      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_B'),
        status: AuthSessionStatus.authenticated,
      );

      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      await queue.init();

      // Legacy items without patient_id are moved to quarantine (not deleted, not assigned to patient_B)
      expect(queue.pendingCount, equals(0));
      expect(queue.pendingWorkoutFinishCount, equals(0));
      expect(queue.quarantinedCount, equals(1));
      expect(queue.quarantinedItems.first.eventId, equals('evt_unattributed_1'));
      expect(queue.quarantinedItems.first.patientId, isNull);
      expect(queue.quarantinedWorkoutFinishCount, equals(1));
      expect(queue.quarantinedWorkoutFinishes.first.sessionId, equals('ws_legacy_unattributed'));
      expect(queue.quarantinedWorkoutFinishes.first.patientId, isNull);

      final flushRes = await queue.flush();
      expect(flushRes.status, equals(SyncStatus.idle));
      expect(networkDispatches, equals(0));

      queue.dispose();
      authManager.dispose();
    });

    test('I. Neo Reassessment: measurements in server status pending_reassessment are resolved and flushed without cross-cycle auto-migration', () async {
      final sentBatches = <Map<String, dynamic>>[];

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/cycle/current') {
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_neo_pending_2',
              'patient_id': 'patient_A',
              'status': 'pending_reassessment',
              'started_at': DateTime.now().toUtc().toIso8601String(),
            }),
            200,
          );
        }
        if (request.url.path == '/api/v1/vitals/batch') {
          final body = json.decode(request.body) as Map<String, dynamic>;
          sentBatches.add(body);
          return http.Response(
            json.encode({
              'status': 'success',
              'cycle_id': body['cycle_id'],
              'recorded_count': (body['measurements'] as List).length,
              'deduplicated_count': 0,
              'batch_size': (body['measurements'] as List).length,
              'received_at': DateTime.now().toUtc().toIso8601String(),
            }),
            201,
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: mockClient,
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );

      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      await queue.init();

      // 1. Enqueue an item explicitly bound to older cycle_1 and an unbound item recorded during Neo transition
      await queue.enqueue(
        HealthMeasurement(
          timestamp: DateTime.utc(2026, 11, 18, 8, 0, 0),
          pulse: 71,
          source: HealthDataSource.watchSensor,
          note: 'Bound to old cycle_1',
        ),
        cycleId: 'cycle_old_1',
      );
      final unboundNeoItem = await queue.enqueue(
        HealthMeasurement(
          timestamp: DateTime.utc(2026, 11, 18, 11, 0, 0),
          pulse: 79,
          source: HealthDataSource.watchSensor,
          note: 'Recorded during pending_reassessment',
        ),
      );
      expect(unboundNeoItem.cycleId, isNull);

      // 2. Flush resolves `cycle_neo_pending_2` (status: pending_reassessment) from server
      final result = await queue.flush();
      expect(result.status, equals(SyncStatus.success));
      expect(result.processedCount, equals(1));
      expect(queue.activeCycleId, equals('cycle_neo_pending_2'));
      expect(queue.activeCycleServerStatus, equals('pending_reassessment'));
      expect(queue.isCycleConfirmedByServer, isTrue);

      // Only the unbound item was bound and sent to `cycle_neo_pending_2`;
      // the item explicitly bound to `cycle_old_1` was NOT auto-migrated to `cycle_neo_pending_2`!
      expect(sentBatches.length, equals(1));
      expect(sentBatches.first['cycle_id'], equals('cycle_neo_pending_2'));
      expect((sentBatches.first['measurements'] as List).length, equals(1));
      expect(queue.pendingCount, equals(1));
      expect(queue.pendingItems.first.cycleId, equals('cycle_old_1'));

      queue.dispose();
      authManager.dispose();
    });

    test('J. Normal token refresh for the same patient does NOT reset active workout or VitalsSyncQueue', () async {
      final timeService = TimeService();
      timeService.resetToRealTime();
      final vaultService = VaultService(storage: vaultStorage);
      await vaultService.initFuture;

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A', tokenSeq: 1),
        status: AuthSessionStatus.authenticated,
      );
      vaultService.bindAuthSessionManager(authManager);

      final vitalsService = VitalsMonitorService(
        timeService,
        vaultService,
        authSessionManager: authManager,
      );
      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        activeCycleId: 'cycle_A1',
        enforcePatientIsolation: true,
      );
      await queue.init();

      vaultService.saveVitalsThresholds({
        'min_pessimum_bpm': 50,
        'max_pessimum_bpm': 130,
        'max_spike_delta_bpm': 35,
      });

      vitalsService.onNewPulseRead(70);
      vitalsService.onNewPulseRead(72);
      vitalsService.onNewPulseRead(144);
      await vitalsService.handleUserActivityResponse(
        isActivity: true,
      );

      final initialVitalsEpoch = vitalsService.sessionEpoch;
      final initialQueueGen = queue.sessionGeneration;
      final activeSessionId = vitalsService.currentSessionId;
      expect(vitalsService.currentState, equals(AlertState.workoutActive));
      expect(activeSessionId, isNotNull);

      // Simulate token refresh for the SAME patient_A (new accessToken & refreshToken)
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A', tokenSeq: 2),
        status: AuthSessionStatus.authenticated,
      );

      // Active workout and queue state are completely preserved!
      expect(vitalsService.sessionEpoch, equals(initialVitalsEpoch));
      expect(vitalsService.currentState, equals(AlertState.workoutActive));
      expect(vitalsService.currentSessionId, equals(activeSessionId));
      expect(vitalsService.workoutPulseLog, isNotEmpty);
      expect(queue.sessionGeneration, equals(initialQueueGen));
      expect(queue.activeCycleId, equals('cycle_A1'));
      expect(queue.isCycleConfirmedByServer, isTrue);

      queue.dispose();
      vitalsService.dispose();
      vaultService.dispose();
      authManager.dispose();
    });

    test('K. Watch sensor ingestion via HealthDataProvider and measurement queue flushing remain intact', () async {
      final sentBatches = <Map<String, dynamic>>[];
      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/vitals/batch') {
          final body = json.decode(request.body) as Map<String, dynamic>;
          sentBatches.add(body);
          return http.Response(
            json.encode({
              'status': 'success',
              'cycle_id': body['cycle_id'],
              'recorded_count': (body['measurements'] as List).length,
              'deduplicated_count': 0,
              'batch_size': (body['measurements'] as List).length,
              'received_at': DateTime.now().toUtc().toIso8601String(),
            }),
            201,
          );
        }
        return http.Response('Not Found', 404);
      });

      final timeService = TimeService();
      timeService.resetToRealTime();
      final vaultService = VaultService(storage: vaultStorage);
      await vaultService.initFuture;

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: mockClient,
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_A'),
        status: AuthSessionStatus.authenticated,
      );
      vaultService.bindAuthSessionManager(authManager);

      final vitalsService = VitalsMonitorService(
        timeService,
        vaultService,
        authSessionManager: authManager,
      );
      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        activeCycleId: 'cycle_A1',
        enforcePatientIsolation: true,
      );
      await queue.init();

      final provider = HealthDataProvider(
        vaultService: vaultService,
        vitalsMonitorService: vitalsService,
        syncQueue: queue,
      );

      final ok1 = await provider.dispatchWatchSensor(
        pulse: 72,
        spo2: 98,
        systolic: 118,
        diastolic: 76,
        note: 'Morning watch sync',
      );
      expect(ok1, isTrue);
      expect(queue.pendingCount, equals(1));
      expect(vaultService.pulse, equals(72));
      expect(vaultService.spo2, equals(98));

      final flushRes = await queue.flush();
      expect(flushRes.status, equals(SyncStatus.success));
      expect(flushRes.processedCount, equals(1));
      expect(queue.pendingCount, equals(0));
      expect(sentBatches.length, equals(1));
      expect((sentBatches.first['measurements'] as List).first['pulse'], equals(72));

      provider.dispose();
      queue.dispose();
      vitalsService.dispose();
      vaultService.dispose();
      authManager.dispose();
    });
  });
}
