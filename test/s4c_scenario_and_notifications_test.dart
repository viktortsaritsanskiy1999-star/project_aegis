import 'dart:convert';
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
import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/services/watch/wear_sensor_sync_service.dart';
import 'package:aegis_health/widgets/emergency_medical_modal.dart';
import 'package:aegis_health/widgets/vitals_activity_check_modal.dart';
import 'package:aegis_health/widgets/workout_session_modal.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _FakeScenarioTransportClient implements WearScenarioChannelClient {
  Future<void> Function(String method, Map<String, dynamic> args)? _handler;
  int snapshotSeq = 0;
  final List<Map<String, dynamic>> buffer = <Map<String, dynamic>>[];
  final List<String> appliedDirectives = <String>[];
  final List<Map<String, dynamic>> resolvedNotifications = <Map<String, dynamic>>[];
  String? pendingDeepLink;

  @override
  void setIncomingEventHandler(
    Future<void> Function(String method, Map<String, dynamic> args)? handler,
  ) {
    _handler = handler;
  }

  Future<void> emitPush(String method, Map<String, dynamic> args) async {
    await _handler?.call(method, args);
  }

  @override
  Future<Map<String, dynamic>> getTransportStatus() async => <String, dynamic>{
        'available': true,
        'watchLiveConnected': true,
        'capableWatchNodes': [
          {'id': 'w1', 'displayName': 'Galaxy Watch8 Classic', 'isNearby': true},
        ],
      };

  @override
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  }) async =>
      <String, dynamic>{'bound': true};

  @override
  Future<bool> clearPatientRelay() async => true;

  @override
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int cadenceSeconds = 60,
    int ttlSeconds = 300,
  }) async =>
      <String, dynamic>{'sent': true, 'commandType': commandType};

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({
    required String patientId,
  }) async =>
      <String, dynamic>{
        'snapshotSeq': snapshotSeq,
        'records': List<Map<String, dynamic>>.from(buffer),
      };

  @override
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  }) async {
    buffer.clear();
    return true;
  }

  @override
  Future<bool> applyBackendDirective({required String directiveJson}) async {
    appliedDirectives.add(directiveJson);
    return true;
  }

  @override
  Future<bool> notifyWorkoutConfirmationResolved({
    required String requestId,
    required bool isWorkout,
  }) async {
    resolvedNotifications.add(<String, dynamic>{
      'requestId': requestId,
      'isWorkout': isWorkout,
    });
    return true;
  }

  @override
  Future<String?> consumePendingAthenaDeepLink() async {
    final p = pendingDeepLink;
    pendingDeepLink = null;
    return p;
  }
}

String _jwt(String patientId) {
  final h = base64Url.encode(utf8.encode('{"alg":"HS256"}')).replaceAll('=', '');
  final p = base64Url
      .encode(utf8.encode(jsonEncode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': 'dev_s4c',
        'did': 'dev_s4c',
        'type': 'access',
        'exp': DateTime.now().toUtc().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/ 1000,
      })))
      .replaceAll('=', '');
  return '$h.$p.sig';
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
  });

  test(
    'S4-C: sorts out-of-order Watch batch ASC, syncs directive, shares canonical request_id across surfaces, and routes deep links',
    () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      final nowUtc = DateTime.utc(2026, 12, 4, 18, 0, 0);
      final fakeClient = _FakeScenarioTransportClient();
      final List<Map<String, dynamic>> workoutPostBodies = [];
      final List<String?> workoutIdemHeaders = [];

      final mockHttp = MockClient((req) async {
        if (req.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            jsonEncode({
              'cycle_id': 'cyc_s4c_f1',
              'patient_id': 'pat_s4c_f1',
              'status': 'active',
              'created_at': '2026-12-03T10:00:00Z',
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
          return http.Response(
            jsonEncode({
              'cycle_id': 'cyc_s4c_f1',
              'mode': 'mode2',
              'hr_upload_cadence_seconds': 30,
              'hr_observation_enabled': true,
              'observation_thresholds': {
                'min_bpm': 48,
                'max_bpm': 118,
                'spike_delta_bpm': 28,
                'critical_low_bpm': 40,
                'critical_high_bpm': 140,
                'source': 'pro',
              },
              'request_spo2': true,
              'spo2_request_id': 'spo2_ep_s4c_1',
              'active_episode_id': 'ep_s4c_1',
              'workout_confirmation': {
                'request_id': 'wc_ep_s4c_1',
                'episode_id': 'ep_s4c_1',
                'cycle_id': 'cyc_s4c_f1',
                'status': 'pending',
                'trigger_pulse': 148,
                'baseline_pulse': 70,
                'measured_at_utc': nowUtc.subtract(const Duration(seconds: 25)).toIso8601String(),
                'expires_at_utc': nowUtc.add(const Duration(minutes: 9)).toIso8601String(),
                'emergency_chat_id': 'chat_cyc_s4c_f1_emg_ep_s4c_1',
              },
              'generated_at_utc': nowUtc.toIso8601String(),
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/mode2/workout-response')) {
          workoutIdemHeaders.add(req.headers['Idempotency-Key']);
          workoutPostBodies.add(Map<String, dynamic>.from(jsonDecode(req.body) as Map));
          return http.Response(
            jsonEncode({
              'episode_id': 'ep_s4c_1',
              'cycle_id': 'cyc_s4c_f1',
              'session_id': 'ws_s4c_1',
              'emergency_chat_id': 'chat_cyc_s4c_f1_emg_ep_s4c_1',
              'status': 'active',
              'started_at_utc': nowUtc.subtract(const Duration(seconds: 25)).toIso8601String(),
              'baseline_pulse': 70,
              'trigger_pulse': 148,
              'min_pulse': 70,
              'max_pulse': 148,
              'latest_pulse': 148,
              'workout_context': 'confirmed_workout',
              'samples_count': 2,
              'events_count': 1,
              'user_statements_count': 1,
              'emergency_trigger': false,
              'idempotent_replay': false,
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/batch')) {
          return http.Response(
            jsonEncode({
              'cycle_id': 'cyc_s4c_f1',
              'total_received': 1,
              'recorded_count': 1,
              'deduplicated_count': 0,
              'items': [],
              'monitoring_directive': {
                'cycle_id': 'cyc_s4c_f1',
                'mode': 'mode2',
                'hr_upload_cadence_seconds': 30,
                'hr_observation_enabled': true,
                'observation_thresholds': {
                  'min_bpm': 48,
                  'max_bpm': 118,
                  'spike_delta_bpm': 28,
                  'critical_low_bpm': 40,
                  'critical_high_bpm': 140,
                  'source': 'pro',
                },
                'request_spo2': true,
                'spo2_request_id': 'spo2_ep_s4c_batch',
                'active_episode_id': 'ep_s4c_batch',
                'workout_confirmation': {
                  'request_id': 'wc_ep_s4c_batch',
                  'episode_id': 'ep_s4c_batch',
                  'cycle_id': 'cyc_s4c_f1',
                  'status': 'pending',
                  'trigger_pulse': 150,
                  'baseline_pulse': 70,
                  'measured_at_utc': nowUtc.subtract(const Duration(seconds: 12)).toIso8601String(),
                  'expires_at_utc': nowUtc.add(const Duration(minutes: 10)).toIso8601String(),
                  'emergency_chat_id': 'chat_cyc_s4c_f1_emg_ep_s4c_batch',
                },
                'generated_at_utc': nowUtc.toIso8601String(),
              },
            }),
            201,
          );
        }
        return http.Response('{}', 200);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8086', client: mockHttp);
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);
      final tokenStorage = InMemoryAuthTokenStorage();
      final session = AuthSession(
        deviceId: 'dev_s4c',
        patientId: 'pat_s4c_f1',
        accessToken: _jwt('pat_s4c_f1'),
        refreshToken: 'ref',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read reports:read',
      );
      await tokenStorage.saveSession(session);
      final auth = AuthSessionManager(apiClient: apiClient, storage: tokenStorage);
      auth.setSessionForTesting(session, status: AuthSessionStatus.authenticated);

      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: auth,
      );
      await vault.initFuture;

      final time = TimeService();
      final vitalsMonitor = VitalsMonitorService(
        time,
        vault,
        authSessionManager: auth,
        apiClient: apiClient,
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: auth,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      await syncQueue.resolveActiveCycle();
      vitalsMonitor.bindSyncQueue(syncQueue);

      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
        syncQueue: syncQueue,
      );

      final seenPulsesInOrder = <int>[];
      healthProvider.vitalsStream.listen((m) {
        if (m.pulse != null) seenPulsesInOrder.add(m.pulse!);
      });

      final wearSync = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: syncQueue,
        authSessionManager: auth,
        vitalsMonitorService: vitalsMonitor,
        channelClient: fakeClient,
        nowProvider: () => nowUtc,
        enableLiveMedicalTriggers: true,
      );
      await wearSync.initialize();

      // 1. Directive synced to native & synchronized Flutter VitalsMonitorService with canonical request_id
      expect(fakeClient.appliedDirectives, isNotEmpty);
      expect(vitalsMonitor.currentState, AlertState.waitingUserResponse);
      expect(vitalsMonitor.activeWorkoutConfirmationRequestId, 'wc_ep_s4c_1');

      // 2. Answering YES in Flutter uses canonical Idempotency-Key == wc_ep_s4c_1 and notifies native to dismiss notifications
      final res = await vitalsMonitor.handleUserActivityResponse(isActivity: true);
      expect(res.succeeded, isTrue);
      expect(workoutIdemHeaders.first, 'wc_ep_s4c_1');
      expect(fakeClient.resolvedNotifications.length, 1);
      expect(fakeClient.resolvedNotifications.first['requestId'], 'wc_ep_s4c_1');
      expect(fakeClient.resolvedNotifications.first['isWorkout'], isTrue);
      expect(vitalsMonitor.currentState, AlertState.workoutActive);

      // 3. Out-of-order Watch batch is sorted chronologically by measured_at_utc_ms ASC!
      //    AND P1-1: foreground VitalsSyncQueue batch flush forwards monitoring_directive to native & VitalsMonitorService!
      final directivesBeforeFlush = fakeClient.appliedDirectives.length;
      fakeClient.snapshotSeq = 1;
      fakeClient.buffer.addAll([
        {
          'record_id': 'wsdk:hr:3',
          'metric_type': 'heart_rate',
          'measured_at_utc_ms': nowUtc.subtract(const Duration(seconds: 10)).millisecondsSinceEpoch,
          'pulse_bpm': 128,
          'delivery_mode': 'live',
        },
        {
          'record_id': 'wsdk:hr:1',
          'metric_type': 'heart_rate',
          'measured_at_utc_ms': nowUtc.subtract(const Duration(seconds: 50)).millisecondsSinceEpoch,
          'pulse_bpm': 112,
          'delivery_mode': 'live',
        },
        {
          'record_id': 'wsdk:hr:2',
          'metric_type': 'heart_rate',
          'measured_at_utc_ms': nowUtc.subtract(const Duration(seconds: 30)).millisecondsSinceEpoch,
          'pulse_bpm': 120,
          'delivery_mode': 'live',
        },
      ]);
      final drainedCount = await wearSync.drainIncomingWatchBuffer();
      expect(drainedCount, 3);
      await Future<void>.delayed(Duration.zero);
      expect(seenPulsesInOrder, [112, 120, 128]);
      await syncQueue.flush();
      await Future<void>.delayed(Duration.zero);
      expect(fakeClient.appliedDirectives.length, greaterThan(directivesBeforeFlush));
      expect(vitalsMonitor.activeWorkoutConfirmationRequestId, 'wc_ep_s4c_batch');

      // 4. External NO push from Watch + deep link routes directly to target ATHENA chat_id
      AthenaChatDeepLinkRequest? openedDeepLink;
      wearSync.onOpenAthenaChatDeepLink = (req) => openedDeepLink = req;
      await fakeClient.emitPush('onWorkoutConfirmationResolved', {
        'resolvedJson': jsonEncode({
          'request_id': 'wc_ep_s4c_2',
          'episode_id': 'ep_s4c_2',
          'is_workout': false,
          'emergency_chat_id': 'chat_cyc_s4c_f1_emg_ep_s4c_2',
          'emergency_trigger': true,
        }),
      });
      expect(vitalsMonitor.currentState, AlertState.inChatWithAthena);

      await fakeClient.emitPush('onOpenAthenaChatDeepLink', {
        'deepLinkJson': jsonEncode({
          'chat_id': 'chat_cyc_s4c_f1_emg_ep_s4c_2',
          'episode_id': 'ep_s4c_2',
          'request_id': 'wc_ep_s4c_2',
          'emergency_trigger': true,
          'source': 'wear',
        }),
      });
      expect(openedDeepLink, isNotNull);
      expect(openedDeepLink!.chatId, 'chat_cyc_s4c_f1_emg_ep_s4c_2');
      expect(openedDeepLink!.emergencyTrigger, isTrue);

      wearSync.dispose();
      healthProvider.dispose();
      syncQueue.dispose();
      vitalsMonitor.dispose();
      apiClient.close();
    },
  );

  test(
    'S4-C Step 2: wc == null directive reconciles stale Flutter waitingUserResponse modal on return (workout vs normal)',
    () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      final nowUtc = DateTime.utc(2026, 12, 5, 10, 0, 0);
      final fakeClient = _FakeScenarioTransportClient();
      Map<String, dynamic> serverDirective = <String, dynamic>{
        'cycle_id': 'cyc_s4c_step2',
        'mode': 'mode2',
        'hr_upload_cadence_seconds': 30,
        'hr_observation_enabled': true,
        'request_spo2': false,
        'active_episode_id': 'ep_step2_1',
        'workout_confirmation': {
          'request_id': 'wc_ep_step2_1',
          'episode_id': 'ep_step2_1',
          'cycle_id': 'cyc_s4c_step2',
          'status': 'pending',
          'trigger_pulse': 126,
          'baseline_pulse': 70,
          'measured_at_utc': nowUtc.subtract(const Duration(seconds: 20)).toIso8601String(),
          'expires_at_utc': nowUtc.add(const Duration(minutes: 9)).toIso8601String(),
          'emergency_chat_id': null,
        },
        'generated_at_utc': nowUtc.toIso8601String(),
      };

      final mockHttp = MockClient((req) async {
        if (req.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            jsonEncode({
              'cycle_id': 'cyc_s4c_step2',
              'patient_id': 'pat_s4c_step2',
              'status': 'active',
              'created_at': '2026-12-03T10:00:00Z',
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
          return http.Response(jsonEncode(serverDirective), 200);
        }
        return http.Response('{}', 200);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8086', client: mockHttp);
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);
      final tokenStorage = InMemoryAuthTokenStorage();
      final session = AuthSession(
        deviceId: 'dev_s4c_2',
        patientId: 'pat_s4c_step2',
        accessToken: _jwt('pat_s4c_step2'),
        refreshToken: 'ref',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read reports:read',
      );
      await tokenStorage.saveSession(session);
      final auth = AuthSessionManager(apiClient: apiClient, storage: tokenStorage);
      auth.setSessionForTesting(session, status: AuthSessionStatus.authenticated);

      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: auth,
      );
      await vault.initFuture;

      final time = TimeService();
      final vitalsMonitor = VitalsMonitorService(
        time,
        vault,
        authSessionManager: auth,
        apiClient: apiClient,
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: auth,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      await syncQueue.resolveActiveCycle();
      vitalsMonitor.bindSyncQueue(syncQueue);

      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
        syncQueue: syncQueue,
      );
      final wearSync = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: syncQueue,
        authSessionManager: auth,
        vitalsMonitorService: vitalsMonitor,
        channelClient: fakeClient,
        nowProvider: () => nowUtc,
        enableLiveMedicalTriggers: true,
      );
      await wearSync.initialize();

      // Initially pending -> Flutter enters waitingUserResponse
      expect(vitalsMonitor.currentState, AlertState.waitingUserResponse);
      expect(vitalsMonitor.activeWorkoutConfirmationRequestId, 'wc_ep_step2_1');

      // Case A: User confirmed YES on Watch while Flutter was backgrounded -> Backend returns mode=workout, wc=null
      serverDirective = <String, dynamic>{
        'cycle_id': 'cyc_s4c_step2',
        'mode': 'workout',
        'hr_upload_cadence_seconds': 60,
        'hr_observation_enabled': true,
        'request_spo2': false,
        'active_episode_id': null,
        'active_session_id': 'ws_watch_yes_01',
        'workout_confirmation': null,
        'generated_at_utc': nowUtc.toIso8601String(),
      };
      await wearSync.syncMonitoringDirectiveFromBackend();
      expect(vitalsMonitor.currentState, AlertState.workoutActive);
      expect(vitalsMonitor.activeWorkoutConfirmationRequestId, isNull);

      // Case B: Resting pending check arrives (outside active workout), then pulse normalizes while backgrounded -> Backend returns mode=normal, wc=null
      vitalsMonitor.finishWorkout();
      vitalsMonitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_ep_step2_2',
        episodeId: 'ep_step2_2',
        triggerPulse: 124,
        baselinePulse: 70,
        measuredAtUtc: nowUtc,
      );
      expect(vitalsMonitor.currentState, AlertState.waitingUserResponse);

      serverDirective = <String, dynamic>{
        'cycle_id': 'cyc_s4c_step2',
        'mode': 'normal',
        'hr_upload_cadence_seconds': 600,
        'hr_observation_enabled': true,
        'request_spo2': false,
        'active_episode_id': null,
        'active_session_id': null,
        'workout_confirmation': null,
        'generated_at_utc': nowUtc.toIso8601String(),
      };
      await wearSync.syncMonitoringDirectiveFromBackend();
      expect(vitalsMonitor.currentState, AlertState.idle);
      expect(vitalsMonitor.activeWorkoutConfirmationRequestId, isNull);

      wearSync.dispose();
      healthProvider.dispose();
      syncQueue.dispose();
      vitalsMonitor.dispose();
      apiClient.close();
    },
  );

  testWidgets(
    'S4-C Step 3 regression: external YES on Watch removes VitalsActivityCheckModal route without popping a route pushed on top',
    (WidgetTester tester) async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);
      final vault = VaultService(storage: memoryVaultStorage);
      await vault.initFuture;
      final time = TimeService();
      final vitalsMonitor = VitalsMonitorService(time, vault);

      // Register listener BEFORE modal opens (mirrors AtlasScreenState listener ordering!)
      late BuildContext hostContext;
      bool pushedTopOverlay = false;
      void onVitalsChanged() {
        if (vitalsMonitor.currentState == AlertState.workoutActive && !pushedTopOverlay) {
          pushedTopOverlay = true;
          WidgetsBinding.instance.addPostFrameCallback((_) {
            Navigator.of(hostContext).push(
              MaterialPageRoute<void>(
                builder: (_) => const Scaffold(
                  key: Key('top_workout_or_chat_route'),
                  body: Text('ACTIVE_WORKOUT_ROUTE'),
                ),
              ),
            );
          });
        }
      }

      vitalsMonitor.addListener(onVitalsChanged);

      await tester.pumpWidget(
        ChangeNotifierProvider<VitalsMonitorService>.value(
          value: vitalsMonitor,
          child: MaterialApp(
            home: Builder(
              builder: (ctx) {
                hostContext = ctx;
                return const Scaffold(body: Text('ATLAS_HOST'));
              },
            ),
          ),
        ),
      );

      // 1. Open VitalsActivityCheckModal when server sends pending confirmation
      vitalsMonitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_ep_route_race_1',
        episodeId: 'ep_route_race_1',
        triggerPulse: 126,
        baselinePulse: 70,
        measuredAtUtc: DateTime.utc(2026, 12, 5, 10, 0, 0),
      );
      VitalsActivityCheckModal.show(hostContext);
      await tester.pumpAndSettle();
      expect(find.byType(VitalsActivityCheckModal), findsOneWidget);

      // 2. External YES arrives from Watch -> Atlas listener pushes new route on top
      //    while VitalsActivityCheckModal closes itself via removeRoute(modalRoute)!
      vitalsMonitor.applyExternalWorkoutResolution(
        requestId: 'wc_ep_route_race_1',
        isWorkout: true,
        episodeId: 'ep_route_race_1',
        sessionId: 'ws_route_race_1',
      );
      await tester.pumpAndSettle();

      // VitalsActivityCheckModal MUST be gone AND the newly pushed top route MUST remain visible!
      expect(find.byType(VitalsActivityCheckModal), findsNothing);
      expect(find.byKey(const Key('top_workout_or_chat_route')), findsOneWidget);

      // Even a direct late conflicting NO for the already-resolved canonical request_id MUST be blocked!
      final lateConflict = await vitalsMonitor.handleUserActivityResponse(
        isActivity: false,
        explicitRequestId: 'wc_ep_route_race_1',
      );
      expect(lateConflict.succeeded, isFalse);
      expect(lateConflict.isConflictBlocked, isTrue);
      expect(vitalsMonitor.currentState, AlertState.workoutActive);

      vitalsMonitor.removeListener(onVitalsChanged);
      vitalsMonitor.dispose();
    },
  );

  testWidgets(
    'Workout Lifecycle: 3h timeout -> Recovery -> Normal closes WorkoutSessionModal cleanly (incl. background resume), 0 duplicate workout-finish POSTs, and guards stale/cross-patient directives',
    (WidgetTester tester) async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      int workoutFinishPosts = 0;
      Map<String, dynamic> serverDirective = <String, dynamic>{
        'cycle_id': 'cyc_wlc_1',
        'mode': 'workout',
        'hr_upload_cadence_seconds': 60,
        'hr_observation_enabled': true,
        'observation_thresholds': <String, dynamic>{
          'min_bpm': 48,
          'max_bpm': 118,
          'spike_delta_bpm': 28,
          'critical_low_bpm': 40,
          'critical_high_bpm': 140,
          'source': 'pro',
        },
        'request_spo2': false,
        'active_episode_id': null,
        'active_session_id': 'ws_wlc_1',
        'workout_confirmation': null,
        'generated_at_utc': DateTime.utc(2026, 12, 5, 10, 1, 0).toIso8601String(),
      };

      final mockHttp = MockClient((http.Request req) async {
        if (req.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            jsonEncode(<String, dynamic>{
              'cycle_id': 'cyc_wlc_1',
              'status': 'active',
              'patient_id': 'pat_wlc_1',
              'created_at': '2026-12-03T10:00:00Z',
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
          return http.Response(jsonEncode(serverDirective), 200);
        }
        if (req.url.path.endsWith('/api/v1/vitals/mode2/workout-finish')) {
          workoutFinishPosts++;
          return http.Response(jsonEncode(<String, dynamic>{'status': 'success'}), 200);
        }
        return http.Response(jsonEncode(<String, dynamic>{'status': 'ok'}), 200);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8086', client: mockHttp);
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);
      final tokenStorage = InMemoryAuthTokenStorage();
      final session = AuthSession(
        deviceId: 'dev_wlc_1',
        patientId: 'pat_wlc_1',
        accessToken: _jwt('pat_wlc_1'),
        refreshToken: 'ref_wlc_1',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read reports:read',
      );
      await tokenStorage.saveSession(session);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: tokenStorage);
      authManager.setSessionForTesting(session, status: AuthSessionStatus.authenticated);

      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: authManager,
      );
      await vault.initFuture;

      final time = TimeService();
      final vitalsMonitor = VitalsMonitorService(
        time,
        vault,
        authSessionManager: authManager,
        apiClient: apiClient,
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      await syncQueue.resolveActiveCycle();
      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
        syncQueue: syncQueue,
      );
      final DateTime workoutStartUtc = DateTime.now().toUtc();
      final transport = _FakeScenarioTransportClient();
      final wearSync = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: syncQueue,
        authSessionManager: authManager,
        vitalsMonitorService: vitalsMonitor,
        channelClient: transport,
        enableLiveMedicalTriggers: true,
        nowProvider: () => workoutStartUtc.add(const Duration(hours: 3, minutes: 5)),
      );

      // Start server-confirmed workout session ws_wlc_1
      vitalsMonitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_wlc_1',
        episodeId: 'ep_wlc_1',
        triggerPulse: 126,
        baselinePulse: 70,
        measuredAtUtc: workoutStartUtc,
      );
      vitalsMonitor.applyExternalWorkoutResolution(
        requestId: 'wc_wlc_1',
        isWorkout: true,
        episodeId: 'ep_wlc_1',
        sessionId: 'ws_wlc_1',
      );
      expect(vitalsMonitor.currentState, AlertState.workoutActive);
      expect(vault.getWorkoutSessions().length, 1);

      late BuildContext hostContext;
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<TimeService>.value(value: time),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsMonitor),
            ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
            ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
            Provider<AegisApiClient?>.value(value: apiClient),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) {
                hostContext = ctx;
                return const Scaffold(body: Text('ATLAS_HOME'));
              },
            ),
          ),
        ),
      );

      WorkoutSessionModal.show(hostContext, debugToolsEnabledOverride: false);
      await tester.pumpAndSettle();
      expect(find.byType(WorkoutSessionModal), findsOneWidget);

      // 1. Before 3h timeout (+2h 59m): mode='workout' keeps WorkoutSessionModal open
      serverDirective = <String, dynamic>{
        ...serverDirective,
        'mode': 'workout',
        'hr_upload_cadence_seconds': 60,
        'generated_at_utc': workoutStartUtc.add(const Duration(hours: 2, minutes: 59)).toIso8601String(),
      };
      await wearSync.syncMonitoringDirectiveFromBackend();
      await tester.pumpAndSettle();
      expect(vitalsMonitor.currentState, AlertState.workoutActive);
      expect(find.byType(WorkoutSessionModal), findsOneWidget);

      // 2. Stale older directive (generated_at_utc BEFORE +2h59m) or wrong cycle_id MUST be ignored!
      serverDirective = <String, dynamic>{
        ...serverDirective,
        'mode': 'normal',
        'hr_upload_cadence_seconds': 300,
        'active_session_id': null,
        'generated_at_utc': workoutStartUtc.add(const Duration(hours: 2, minutes: 50)).toIso8601String(),
      };
      await wearSync.syncMonitoringDirectiveFromBackend();
      await tester.pumpAndSettle();
      expect(vitalsMonitor.currentState, AlertState.workoutActive);
      expect(find.byType(WorkoutSessionModal), findsOneWidget);

      serverDirective = <String, dynamic>{
        ...serverDirective,
        'cycle_id': 'cyc_OTHER_PATIENT',
        'mode': 'normal',
        'generated_at_utc': workoutStartUtc.add(const Duration(hours: 3, minutes: 2)).toIso8601String(),
      };
      await wearSync.syncMonitoringDirectiveFromBackend();
      await tester.pumpAndSettle();
      expect(vitalsMonitor.currentState, AlertState.workoutActive);
      expect(find.byType(WorkoutSessionModal), findsOneWidget);

      // 3. Push a dummy top route to prove WorkoutSessionModal removes ONLY its own route
      //    (no blind Navigator.pop() race!) when 3h timeout recovery directive arrives on resume.
      Navigator.of(hostContext).push(
        MaterialPageRoute<void>(
          builder: (_) => const Scaffold(
            key: Key('top_overlay_preserved_route'),
            body: Text('TOP_ROUTE'),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // 4. After 3h timeout (+3h 02m, e.g. app returns from background): Backend returns
      //    mode='recovery', cadence=120s, workout_completion_reason='timeout'.
      serverDirective = <String, dynamic>{
        ...serverDirective,
        'cycle_id': 'cyc_wlc_1',
        'mode': 'recovery',
        'hr_upload_cadence_seconds': 120,
        'active_session_id': 'ws_wlc_1',
        'workout_completion_reason': 'timeout',
        'workout_completed_at_utc': workoutStartUtc.add(const Duration(hours: 3)).toIso8601String(),
        'generated_at_utc': workoutStartUtc.add(const Duration(hours: 3, minutes: 2)).toIso8601String(),
      };
      await wearSync.syncMonitoringDirectiveFromBackend();
      await tester.pumpAndSettle();

      expect(vitalsMonitor.currentState, AlertState.postWorkoutRecovery);
      expect(find.byType(WorkoutSessionModal), findsNothing);
      expect(find.byKey(const Key('top_overlay_preserved_route')), findsOneWidget);
      expect(workoutFinishPosts, 0, reason: 'Auto-finish MUST NOT send duplicate POST /workout-finish');
      expect(vault.getWorkoutSessions().length, 1, reason: 'MUST NOT create a duplicate WorkoutSession');
      final savedSession = vault.getWorkoutSession('ws_wlc_1');
      expect(savedSession?['status'], 'recovering');
      expect(savedSession?['completion_reason'], 'timeout');
      expect(savedSession?['is_activity_end_time_verified'], isFalse);
      expect(savedSession?['physiological_end_time'], isNull);

      wearSync.dispose();
      syncQueue.dispose();
      vitalsMonitor.dispose();
      apiClient.close();
    },
  );

  testWidgets(
    'Workout Lifecycle: critical server Mode 2 escalation during Workout shows EmergencyMedicalModal, closes WorkoutSessionModal cleanly, opens emergency ATHENA chat, and deduplicates repeat directives',
    (WidgetTester tester) async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      int workoutFinishPosts = 0;
      Map<String, dynamic> serverDirective = <String, dynamic>{
        'cycle_id': 'cyc_wesc_1',
        'mode': 'workout',
        'hr_upload_cadence_seconds': 60,
        'hr_observation_enabled': true,
        'observation_thresholds': <String, dynamic>{
          'min_bpm': 48,
          'max_bpm': 118,
          'spike_delta_bpm': 28,
          'critical_low_bpm': 40,
          'critical_high_bpm': 140,
          'source': 'pro',
        },
        'request_spo2': false,
        'spo2_request_id': null,
        'active_episode_id': null,
        'active_session_id': 'ws_wesc_1',
        'active_emergency_chat_id': null,
        'emergency_trigger': false,
        'workout_completion_reason': null,
        'workout_completed_at_utc': null,
        'workout_confirmation': null,
        'generated_at_utc': DateTime.utc(2026, 12, 5, 10, 1, 0).toIso8601String(),
      };

      final mockHttp = MockClient((http.Request req) async {
        if (req.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            jsonEncode(<String, dynamic>{
              'cycle_id': 'cyc_wesc_1',
              'status': 'active',
              'patient_id': 'pat_wesc_1',
              'created_at': '2026-12-03T10:00:00Z',
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
          return http.Response(jsonEncode(serverDirective), 200);
        }
        if (req.url.path.endsWith('/api/v1/vitals/mode2/workout-finish')) {
          workoutFinishPosts++;
          return http.Response(jsonEncode(<String, dynamic>{'status': 'success'}), 200);
        }
        if (req.url.path.contains('/api/v1/chat/threads')) {
          return http.Response(jsonEncode(<String, dynamic>{'threads': <dynamic>[]}), 200);
        }
        if (req.url.path.contains('/api/v1/chat/history')) {
          return http.Response(
            jsonEncode(<String, dynamic>{
              'chat_id': 'chat_cyc_wesc_1_emg_ep_crit_99',
              'messages': <dynamic>[],
            }),
            200,
          );
        }
        return http.Response(jsonEncode(<String, dynamic>{'status': 'ok'}), 200);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8086', client: mockHttp);
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);
      final tokenStorage = InMemoryAuthTokenStorage();
      final session = AuthSession(
        deviceId: 'dev_wesc_1',
        patientId: 'pat_wesc_1',
        accessToken: _jwt('pat_wesc_1'),
        refreshToken: 'ref_wesc_1',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read reports:read',
      );
      await tokenStorage.saveSession(session);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: tokenStorage);
      authManager.setSessionForTesting(session, status: AuthSessionStatus.authenticated);

      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: authManager,
      );
      await vault.initFuture;

      final time = TimeService();
      final vitalsMonitor = VitalsMonitorService(
        time,
        vault,
        authSessionManager: authManager,
        apiClient: apiClient,
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      await syncQueue.resolveActiveCycle();
      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
        syncQueue: syncQueue,
      );
      final transport = _FakeScenarioTransportClient();
      final wearSync = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: syncQueue,
        authSessionManager: authManager,
        vitalsMonitorService: vitalsMonitor,
        channelClient: transport,
        enableLiveMedicalTriggers: true,
        nowProvider: () => DateTime.utc(2026, 12, 5, 10, 30, 5),
      );

      // Start active server-confirmed workout & record mid-workout sample
      vitalsMonitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_wesc_1',
        episodeId: 'ep_wesc_start',
        triggerPulse: 124,
        baselinePulse: 68,
        measuredAtUtc: DateTime.utc(2026, 12, 5, 10, 0, 0),
      );
      vitalsMonitor.applyExternalWorkoutResolution(
        requestId: 'wc_wesc_1',
        isWorkout: true,
        episodeId: 'ep_wesc_start',
        sessionId: 'ws_wesc_1',
      );
      vitalsMonitor.onNewPulseRead(128, timestamp: DateTime.utc(2026, 12, 5, 10, 15, 0));

      late BuildContext hostContext;
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<TimeService>.value(value: time),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsMonitor),
            ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
            ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
            ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
            Provider<AegisApiClient?>.value(value: apiClient),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) {
                hostContext = ctx;
                return const Scaffold(body: Text('ATLAS_HOME'));
              },
            ),
          ),
        ),
      );

      WorkoutSessionModal.show(hostContext, debugToolsEnabledOverride: false);
      await tester.pumpAndSettle();
      expect(find.byType(WorkoutSessionModal), findsOneWidget);

      // Server critical Mode 2 escalation directive arrives during active workout!
      serverDirective = <String, dynamic>{
        ...serverDirective,
        'mode': 'mode2',
        'hr_upload_cadence_seconds': 30,
        'request_spo2': true,
        'spo2_request_id': 'spo2_ep_crit_99',
        'active_episode_id': 'ep_crit_99',
        'active_session_id': null,
        'active_emergency_chat_id': 'chat_cyc_wesc_1_emg_ep_crit_99',
        'emergency_trigger': true,
        'workout_completion_reason': 'emergency_escalation',
        'workout_completed_at_utc': DateTime.utc(2026, 12, 5, 10, 30, 0).toIso8601String(),
        'generated_at_utc': DateTime.utc(2026, 12, 5, 10, 30, 5).toIso8601String(),
      };
      await wearSync.syncMonitoringDirectiveFromBackend();
      await tester.pumpAndSettle();

      // 1. WorkoutSessionModal closed cleanly, EmergencyMedicalModal shown on top,
      //    and CuratorChatScreen pushed underneath with authoritative emergency_chat_id.
      expect(find.byType(WorkoutSessionModal), findsNothing);
      expect(find.byType(EmergencyMedicalModal), findsOneWidget);
      expect(vitalsMonitor.currentState, AlertState.inChatWithAthena);
      expect(workoutFinishPosts, 0);

      // Collected workout data preserved with reason='emergency_escalation' & unverified end time
      final savedSession = vault.getWorkoutSession('ws_wesc_1');
      expect(savedSession?['status'], 'completed');
      expect(savedSession?['completion_reason'], 'emergency_escalation');
      expect(savedSession?['is_activity_end_time_verified'], isFalse);
      expect(savedSession?['physiological_end_time'], isNull);
      expect((savedSession?['workout_samples'] as List?)?.isNotEmpty, isTrue);

      // Dismiss EmergencyMedicalModal -> user lands immediately in CuratorChatScreen
      await tester.tap(find.text('Return to Athena'));
      await tester.pumpAndSettle();
      expect(find.byType(EmergencyMedicalModal), findsNothing);
      expect(find.byType(CuratorChatScreen), findsOneWidget);

      // 2. Repeated 30s Mode 2 directive for same episode_id MUST NOT re-trigger modal or duplicate chat!
      expect(vitalsMonitor.hasHandledServerEscalationEpisode('ep_crit_99'), isTrue);
      expect(vitalsMonitor.hasHandledServerEscalationEpisode('ep_other'), isFalse);
      serverDirective = <String, dynamic>{
        ...serverDirective,
        'generated_at_utc': DateTime.utc(2026, 12, 5, 10, 30, 35).toIso8601String(),
      };
      await wearSync.syncMonitoringDirectiveFromBackend();
      await tester.pumpAndSettle();
      expect(find.byType(EmergencyMedicalModal), findsNothing);
      expect(find.byType(CuratorChatScreen), findsOneWidget);

      // Unmount widget tree before disposing providers so CuratorChatScreen.dispose runs cleanly
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump();
      wearSync.dispose();
      syncQueue.dispose();
      vitalsMonitor.dispose();
      apiClient.close();
    },
  );
}
