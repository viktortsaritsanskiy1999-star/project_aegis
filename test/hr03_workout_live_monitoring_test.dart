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
import 'package:aegis_health/services/watch/watch_connection_state.dart';
import 'package:aegis_health/services/watch/wear_sensor_sync_service.dart';
import 'package:aegis_health/widgets/workout_session_modal.dart';
import 'package:aegis_health/widgets/workout_telemetry_chart.dart';

class _Hr03FakeWearChannel implements WearTransportChannelClient {
  Future<void> Function(String method, Map<String, dynamic> arguments)? _handler;
  final List<String> sentCommands = <String>[];
  bool watchConnected = true;

  @override
  void setIncomingEventHandler(
    Future<void> Function(String method, Map<String, dynamic> arguments)? handler,
  ) {
    _handler = handler;
  }

  Future<void> emitNative(String method, Map<String, dynamic> args) async {
    await _handler?.call(method, args);
  }

  @override
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  }) async =>
      true;

  @override
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  }) async =>
      const <String, dynamic>{'bound': true};

  @override
  Future<bool> clearPatientRelay() async => true;

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({required String patientId}) async =>
      const <String, dynamic>{'snapshotSeq': 0, 'records': <dynamic>[]};

  @override
  Future<Map<String, dynamic>> getTransportStatus() async => <String, dynamic>{
        'watchLiveConnected': watchConnected,
        'capableWatchNodes': watchConnected
            ? const [
                {'displayName': 'Galaxy Watch8 Classic'}
              ]
            : const <dynamic>[],
      };

  @override
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int? cadenceSeconds,
    int ttlSeconds = 120,
    Map<String, dynamic>? extraPayload,
  }) async {
    sentCommands.add(commandType);
    return const <String, dynamic>{'sent': true};
  }
}

String _jwt(String patientId) {
  final h = base64Url.encode(utf8.encode('{"alg":"HS256"}')).replaceAll('=', '');
  final p = base64Url
      .encode(utf8.encode(jsonEncode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': 'dev_hr03_test',
        'did': 'dev_hr03_test',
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

  testWidgets(
    'HR-03: Direct Live BPM updates without Backend round-trip, stale/loss shows honest -- & SIGNAL LOST (never baseline/old), authoritative Backend chart updates after 60s packet, and live stream stops on leave/FINISH',
    (tester) async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      tester.view.physicalSize = const Size(412, 915);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      DateTime fakeNowUtc = DateTime.utc(2026, 12, 6, 10, 15, 0);
      final workoutStartUtc = DateTime.utc(2026, 12, 6, 10, 5, 0);
      int serverTelemetryGets = 0;
      int batchPosts = 0;
      int workoutFinishPosts = 0;

      // Server returns initial 3 points, then after 60s server packet arrives returns 5 points
      List<Map<String, dynamic>> serverPoints = [
        {'measured_at_utc': '2026-12-06T10:06:00Z', 'pulse': 100, 'external_record_id': 'srv_1', 'source': 'watch_sensor'},
        {'measured_at_utc': '2026-12-06T10:07:00Z', 'pulse': 120, 'external_record_id': 'srv_2', 'source': 'watch_sensor'},
        {'measured_at_utc': '2026-12-06T10:08:00Z', 'pulse': 140, 'external_record_id': 'srv_3', 'source': 'watch_sensor'},
      ];
      int serverMin = 100;
      int serverAvg = 120;
      int serverMax = 140;

      final mockHttp = MockClient((request) async {
        if (request.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            json.encode({
              'cycle_id': 'cyc_hr03_1',
              'patient_id': 'pat_hr03_1',
              'status': 'active',
              'created_at': '2026-12-06T00:00:00Z',
            }),
            200,
            headers: const {'content-type': 'application/json; charset=utf-8'},
          );
        }
        if (request.url.path.endsWith('/api/v1/vitals/batch')) {
          batchPosts++;
          return http.Response(json.encode({'recorded_count': 0}), 200);
        }
        if (request.url.path.endsWith('/api/v1/vitals/mode2/workout-finish')) {
          workoutFinishPosts++;
          return http.Response(json.encode({'status': 'success', 'workout_status': 'recovering'}), 200);
        }
        if (request.url.path.endsWith('/api/v1/vitals/workout/session/ws_hr03_1/telemetry')) {
          serverTelemetryGets++;
          return http.Response(
            json.encode({
              'session_id': 'ws_hr03_1',
              'cycle_id': 'cyc_hr03_1',
              'status': 'active',
              'started_at_utc': workoutStartUtc.toIso8601String(),
              'total_valid_count': serverPoints.length,
              'min_bpm': serverMin,
              'avg_bpm': serverAvg,
              'avg_bpm_exact': serverAvg.toDouble(),
              'max_bpm': serverMax,
              'last_measured_at_utc': serverPoints.last['measured_at_utc'],
              'generated_at_utc': fakeNowUtc.toIso8601String(),
              'points': serverPoints,
            }),
            200,
            headers: const {'content-type': 'application/json; charset=utf-8'},
          );
        }
        if (request.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
          return http.Response(
            json.encode({
              'cycle_id': 'cyc_hr03_1',
              'mode': 'workout',
              'hr_upload_cadence_seconds': 60,
              'hr_observation_enabled': true,
              'active_session_id': 'ws_hr03_1',
              'observation_thresholds': {
                'min_bpm': 48,
                'max_bpm': 115,
                'spike_delta_bpm': 25,
                'critical_low_bpm': 40,
                'critical_high_bpm': 140,
                'reference_baseline_bpm': 72,
                'reference_baseline_source': 'authoritative_clinical_baseline',
                'authoritative_parameters_available': true,
              },
              'generated_at_utc': fakeNowUtc.toIso8601String(),
            }),
            200,
            headers: const {'content-type': 'application/json; charset=utf-8'},
          );
        }
        return http.Response('{}', 200);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:18080',
        client: mockHttp,
      );
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);
      final tokenStorage = InMemoryAuthTokenStorage();
      final session = AuthSession(
        deviceId: 'dev_hr03_test',
        patientId: 'pat_hr03_1',
        accessToken: _jwt('pat_hr03_1'),
        refreshToken: 'ref_hr03_1',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read',
      );
      await tokenStorage.saveSession(session);
      final authMgr = AuthSessionManager(apiClient: apiClient, storage: tokenStorage);
      authMgr.setSessionForTesting(session, status: AuthSessionStatus.authenticated);

      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: authMgr,
      );
      await vault.initFuture;
      final timeService = TimeService();
      final monitor = VitalsMonitorService(
        timeService,
        vault,
        authSessionManager: authMgr,
        apiClient: apiClient,
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authMgr,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      await syncQueue.resolveActiveCycle();
      monitor.bindSyncQueue(syncQueue);
      monitor.syncAuthoritativeMonitoringParameters(
        referenceBaselineBpm: 72,
        referenceBaselineSource: 'authoritative_clinical_baseline',
        authoritativeParametersAvailable: true,
      );
      monitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_hr03_1',
        episodeId: 'ep_hr03_1',
        triggerPulse: 122,
        baselinePulse: 72,
        measuredAtUtc: workoutStartUtc,
      );
      monitor.applyExternalWorkoutResolution(
        requestId: 'wc_hr03_1',
        isWorkout: true,
        episodeId: 'ep_hr03_1',
        sessionId: 'ws_hr03_1',
      );

      final healthProvider = HealthDataProvider(
        vitalsMonitorService: monitor,
        vaultService: vault,
        syncQueue: syncQueue,
      );
      healthProvider.updateWatchConnectionState(
        const WatchConnectionState(
          status: WatchConnectionStatus.watchLiveConnected,
          sourceName: 'Samsung Health Sensor SDK',
          deviceName: 'Galaxy Watch8 Classic',
        ),
      );

      final fakeChannel = _Hr03FakeWearChannel();
      final wearSync = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: syncQueue,
        authSessionManager: authMgr,
        vitalsMonitorService: monitor,
        channelClient: fakeChannel,
        nowProvider: () => fakeNowUtc,
        enableLiveMedicalTriggers: true,
      );
      await wearSync.refreshTransportStatus();

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: monitor),
            ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
            ChangeNotifierProvider<WearSensorSyncService>.value(value: wearSync),
          ],
          child: const MaterialApp(
            home: WorkoutSessionModal(debugToolsEnabledOverride: false),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // 1. UI invariants & initial authoritative Backend stats (100 / 120 / 140)
      expect(find.text('Workout Monitoring'), findsOneWidget);
      expect(find.text('Workout in progress'), findsOneWidget);
      expect(find.byIcon(Icons.arrow_back), findsNothing);
      expect(find.text('FINISH WORKOUT'), findsOneWidget);
      expect(serverTelemetryGets, greaterThanOrEqualTo(1));
      expect(find.descendant(of: find.byKey(const Key('workout_stat_min')), matching: find.text('100')), findsOneWidget);
      expect(find.descendant(of: find.byKey(const Key('workout_stat_avg')), matching: find.text('120')), findsOneWidget);
      expect(find.descendant(of: find.byKey(const Key('workout_stat_max')), matching: find.text('140')), findsOneWidget);

      // Live BPM stream started via POLL_LIVE_BPM, and BEFORE any fresh live BPM arrives ->
      // honest '--' and SIGNAL LOST (NEVER substitutes baseline 72 or old chart 140!)
      expect(fakeChannel.sentCommands.contains('POLL_LIVE_BPM'), isTrue);
      expect((tester.widget<Text>(find.byKey(const Key('workout_current_hr_value')))).data, '--');
      expect(find.text('SIGNAL LOST'), findsOneWidget);

      // 2. Direct Watch -> Phone live BPM arrives -> updates BPM immediately with ZERO Backend calls!
      final getsBeforeLive = serverTelemetryGets;
      final nowMs = timeService.now.toUtc().millisecondsSinceEpoch;
      await fakeChannel.emitNative('onWatchLiveBpm', {
        'liveBpmJson': jsonEncode({
          'patient_hash': 'pat_hr03_1',
          'bpm': 128,
          'measured_at_utc_ms': nowMs - 2000,
          'valid': true,
          'status_code': 1,
          'active_session_id': 'ws_hr03_1',
          'watch_screen_interactive': false,
          'emitted_at_utc_ms': nowMs,
        }),
      });
      await tester.pump();

      expect((tester.widget<Text>(find.byKey(const Key('workout_current_hr_value')))).data, '128');
      expect(find.text('WATCH • LIVE'), findsOneWidget);
      expect(find.text('CURRENT HEART RATE'), findsOneWidget);
      expect(serverTelemetryGets, getsBeforeLive); // ZERO Backend round-trips for live BPM!
      expect(batchPosts, 0); // ZERO Backend duplicates!

      // 3. Stale live BPM (> 15s old) -> honestly drops LIVE & displays '--' (never 128, 140, or baseline 72!)
      await fakeChannel.emitNative('onWatchLiveBpm', {
        'liveBpmJson': jsonEncode({
          'patient_hash': 'pat_hr03_1',
          'bpm': 128,
          'measured_at_utc_ms': nowMs - 25000, // 25s stale (> 15s)
          'valid': true,
          'status_code': 1,
          'active_session_id': 'ws_hr03_1',
          'watch_screen_interactive': false,
          'emitted_at_utc_ms': nowMs,
        }),
      });
      await tester.pump();

      expect((tester.widget<Text>(find.byKey(const Key('workout_current_hr_value')))).data, '--');
      expect(find.text('SIGNAL LOST'), findsOneWidget);
      expect(find.text('WATCH • LIVE'), findsNothing);

      // 4. Authoritative 60s server packet completes upload -> onWatchTelemetryAvailable refreshes full-session chart & stats!
      serverPoints = [
        ...serverPoints,
        {'measured_at_utc': '2026-12-06T10:12:00Z', 'pulse': 150, 'external_record_id': 'srv_4', 'source': 'watch_sensor'}, // >180s gap
        {'measured_at_utc': '2026-12-06T10:13:00Z', 'pulse': 90, 'external_record_id': 'srv_5', 'source': 'watch_sensor'},
      ];
      serverMin = 90;
      serverAvg = 120; // (100+120+140+150+90)/5 = 120
      serverMax = 150;

      await fakeChannel.emitNative('onWatchTelemetryAvailable', {'addedCount': 2});
      await tester.pumpAndSettle();

      expect(serverTelemetryGets, greaterThan(getsBeforeLive));
      expect(find.descendant(of: find.byKey(const Key('workout_stat_min')), matching: find.text('90')), findsOneWidget);
      expect(find.descendant(of: find.byKey(const Key('workout_stat_max')), matching: find.text('150')), findsOneWidget);

      // Verify chart preserves >180s gap split (2 segments: [100,120,140] and [150,90])
      final chartWidget = tester.widget<WorkoutTelemetryChart>(find.byKey(const Key('workout_telemetry_chart')));
      expect(chartWidget.series.segments.length, 2);
      expect(chartWidget.series.points.length, 5);
      expect(batchPosts, 0);

      // 5. Backgrounding app stops UI live-BPM stream immediately (STOP_LIVE_BPM sent)
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      await tester.pump();
      expect(wearSync.isWorkoutLiveBpmStreamActive, isFalse);
      expect(fakeChannel.sentCommands.contains('STOP_LIVE_BPM'), isTrue);

      // Resuming app restarts UI live-BPM stream cleanly
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pump();
      expect(wearSync.isWorkoutLiveBpmStreamActive, isTrue);

      // 6. Verify fail-closed live BPM isolation: empty hash, mismatched hash/session, or
      //    arriving after STOP_LIVE_BPM are all dropped!
      await fakeChannel.emitNative('onWatchLiveBpm', {
        'liveBpmJson': jsonEncode({
          'patient_hash': '',
          'bpm': 177,
          'measured_at_utc_ms': nowMs,
          'valid': true,
          'status_code': 1,
          'active_session_id': 'ws_hr03_1',
        }),
      });
      await fakeChannel.emitNative('onWatchLiveBpm', {
        'boundPatientId': 'pat_other_patient',
        'liveBpmJson': jsonEncode({
          'patient_hash': 'pat_other_hash',
          'bpm': 178,
          'measured_at_utc_ms': nowMs,
          'valid': true,
          'status_code': 1,
          'active_session_id': 'ws_hr03_1',
        }),
      });
      await fakeChannel.emitNative('onWatchLiveBpm', {
        'liveBpmJson': jsonEncode({
          'patient_hash': 'pat_hr03_1',
          'bpm': 179,
          'measured_at_utc_ms': nowMs,
          'valid': true,
          'status_code': 1,
          'active_session_id': 'ws_other_session',
        }),
      });
      await tester.pump();
      expect((tester.widget<Text>(find.byKey(const Key('workout_current_hr_value')))).data, '--');

      // 7. Tapping FINISH WORKOUT opens "Finish workout?" confirmation; Cancel keeps workout active,
      //    Yes, finish stops live stream & dispatches finish lifecycle cleanly;
      //    any in-flight live BPM arriving after STOP_LIVE_BPM is dropped.
      await tester.tap(find.byKey(const Key('workout_finish_button')));
      await tester.pumpAndSettle();
      expect(find.text('Finish workout?'), findsOneWidget);
      await tester.tap(find.byKey(const Key('workout_finish_confirm_cancel_button')));
      await tester.pumpAndSettle();
      expect(monitor.currentState, AlertState.workoutActive);
      expect(workoutFinishPosts, 0);

      await tester.tap(find.byKey(const Key('workout_finish_button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('workout_finish_confirm_yes_button')));
      await tester.pumpAndSettle();
      expect(wearSync.isWorkoutLiveBpmStreamActive, isFalse);
      expect(monitor.currentState, AlertState.postWorkoutRecovery);
      expect(workoutFinishPosts, 1);

      await fakeChannel.emitNative('onWatchLiveBpm', {
        'liveBpmJson': jsonEncode({
          'patient_hash': 'pat_hr03_1',
          'bpm': 142,
          'measured_at_utc_ms': nowMs,
          'valid': true,
          'status_code': 1,
          'active_session_id': 'ws_hr03_1',
        }),
      });
      expect(wearSync.latestLiveBpm, isNull);

      wearSync.dispose();
      monitor.dispose();
      healthProvider.dispose();
      syncQueue.dispose();
      vault.dispose();
    },
  );

  test(
    'HR-03 Carbon High MEDIUM-2 & MEDIUM-5: Cold-start restores server-active workout from directive, and sync_backfill Watch batch never pollutes workoutPulseLog',
    () async {
      final fakeNowUtc = DateTime.utc(2026, 12, 6, 11, 0, 0);
      final mockClient = MockClient((req) async {
        if (req.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            jsonEncode({
              'cycle_id': 'cyc_cold_1',
              'patient_id': 'pat_cold_1',
              'status': 'active',
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
          return http.Response(
            jsonEncode({
              'cycle_id': 'cyc_cold_1',
              'patient_id': 'pat_cold_1',
              'mode': 'workout',
              'hr_upload_cadence_seconds': 60,
              'hr_observation_enabled': true,
              'activation_gate_status': 'active',
              'active_session_id': 'ws_cold_server_1',
              'active_episode_id': 'ep_cold_1',
              'generated_at_utc': fakeNowUtc.toIso8601String(),
              'authoritative_parameters_available': true,
              'reference_baseline_bpm': 70,
              'reference_baseline_source': 'authoritative_clinical_baseline',
            }),
            200,
          );
        }
        return http.Response('{}', 200);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8086', client: mockClient);
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);
      final tokenStorage = InMemoryAuthTokenStorage();
      final session = AuthSession(
        deviceId: 'dev_cold_1',
        patientId: 'pat_cold_1',
        accessToken: _jwt('pat_cold_1'),
        refreshToken: 'ref_cold_1',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read',
      );
      await tokenStorage.saveSession(session);
      final authMgr = AuthSessionManager(apiClient: apiClient, storage: tokenStorage);
      authMgr.setSessionForTesting(session, status: AuthSessionStatus.authenticated);
      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: authMgr,
      );
      await vault.initFuture;
      final timeService = TimeService();
      final monitor = VitalsMonitorService(
        timeService,
        vault,
        authSessionManager: authMgr,
        apiClient: apiClient,
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authMgr,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      await syncQueue.resolveActiveCycle();
      monitor.bindSyncQueue(syncQueue);
      final healthProvider = HealthDataProvider(
        vitalsMonitorService: monitor,
        vaultService: vault,
        syncQueue: syncQueue,
      );

      final fakeChannel = _Hr03FakeWearChannel();
      // Verify Flutter starts completely idle (cold launch after Watch YES confirmation)
      expect(monitor.currentState, AlertState.idle);

      final wearSync = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: syncQueue,
        authSessionManager: authMgr,
        vitalsMonitorService: monitor,
        channelClient: fakeChannel,
        nowProvider: () => fakeNowUtc,
        enableLiveMedicalTriggers: true,
      );
      await wearSync.syncMonitoringDirectiveFromBackend();

      // Cold-start MUST restore AlertState.workoutActive + canonical server session_id!
      expect(monitor.currentState, AlertState.workoutActive);
      expect(monitor.currentSessionId, 'ws_cold_server_1');
      expect(monitor.isWorkoutServerConfirmed, isTrue);

      final initialLogLen = monitor.workoutPulseLog.length;

      // Drain a delayed/sync_backfill Watch batch while workoutActive -> MUST NOT pollute workoutPulseLog!
      final backfillChannel = _Hr03BackfillWearChannel(fakeNowUtc);
      final wearSyncBackfill = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: syncQueue,
        authSessionManager: authMgr,
        vitalsMonitorService: monitor,
        channelClient: backfillChannel,
        nowProvider: () => fakeNowUtc,
        enableLiveMedicalTriggers: true,
      );
      await wearSyncBackfill.drainIncomingWatchBuffer();
      expect(monitor.workoutPulseLog.length, initialLogLen);

      wearSyncBackfill.dispose();
      wearSync.dispose();
      monitor.dispose();
      healthProvider.dispose();
      syncQueue.dispose();
      vault.dispose();
    },
  );
}

class _Hr03BackfillWearChannel extends _Hr03FakeWearChannel {
  final DateTime nowUtc;
  _Hr03BackfillWearChannel(this.nowUtc);

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({required String patientId}) async {
    return <String, dynamic>{
      'snapshotSeq': 1,
      'records': <Map<String, dynamic>>[
        <String, dynamic>{
          'record_id': 'bf_rec_1',
          'measured_at_utc_ms': nowUtc.subtract(const Duration(minutes: 45)).millisecondsSinceEpoch,
          'metric_type': 'heart_rate',
          'pulse_bpm': 64,
          'delivery_mode': 'delayed_batch',
          'batch_delivery_mode': 'delayed_batch',
          'uploaded_in_bg': true,
        },
      ],
    };
  }
}
