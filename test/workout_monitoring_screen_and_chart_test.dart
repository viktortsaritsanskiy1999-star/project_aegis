import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/services/vitals_alert_context.dart';
import 'package:aegis_health/services/watch/watch_connection_state.dart';
import 'package:aegis_health/screens/curator_chat_screen.dart';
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
import 'package:aegis_health/services/watch/wear_sensor_sync_service.dart';
import 'package:aegis_health/widgets/vitals_activity_check_modal.dart';
import 'package:aegis_health/widgets/workout_session_modal.dart';
import 'package:aegis_health/widgets/workout_telemetry_chart.dart';

class _FakeWearChannel implements WearTransportChannelClient {
  @override
  void setIncomingEventHandler(
    Future<void> Function(String method, Map<String, dynamic> arguments)? handler,
  ) {}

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
  Future<Map<String, dynamic>> getTransportStatus() async => const <String, dynamic>{
        'watchLiveConnected': true,
        'capableWatchNodes': [
          {'displayName': 'Galaxy Watch8 Classic'}
        ],
      };

  @override
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int? cadenceSeconds,
    int ttlSeconds = 120,
    Map<String, dynamic>? extraPayload,
  }) async =>
      const <String, dynamic>{'sent': true};
}

String _jwt(String patientId) {
  final h = base64Url.encode(utf8.encode('{"alg":"HS256"}')).replaceAll('=', '');
  final p = base64Url
      .encode(utf8.encode(jsonEncode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': 'dev_wm_test',
        'did': 'dev_wm_test',
        'type': 'access',
        'exp': DateTime.now().toUtc().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/ 1000,
      })))
      .replaceAll('=', '');
  return '$h.$p.sig';
}

PulseRecord _rec(
  int minuteOffset,
  int pulse, {
  String sessionId = 'ws_test_1',
  String cycleId = 'cyc_test_1',
  String phase = 'workout',
  String source = 'watch_sensor',
  bool isSimulated = false,
  String? extId,
}) {
  return PulseRecord(
    timestamp: DateTime.utc(2026, 12, 5, 10, 0).add(Duration(minutes: minuteOffset)),
    pulse: pulse,
    phase: phase,
    source: source,
    isSimulated: isSimulated,
    sessionId: sessionId,
    cycleId: cycleId,
    externalRecordId: extId,
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
  });

  group('Part 1 & 3 — WorkoutTelemetrySeries math, filtering, gaps & downsampling', () {
    test('Control dataset [100, 120, 150, 130, 110] -> MIN=100, AVG=122, MAX=150', () {
      final series = WorkoutTelemetrySeries.fromRecords(
        records: [
          _rec(0, 100),
          _rec(1, 120),
          _rec(2, 150),
          _rec(3, 130),
          _rec(4, 110),
        ],
        activeSessionId: 'ws_test_1',
        activeCycleId: 'cyc_test_1',
        allowSimulated: false,
      );

      expect(series.points.length, 5);
      expect(series.minBpm, 100);
      expect(series.avgBpm, 122);
      expect(series.maxBpm, 150);
      expect(series.latestPoint?.pulse, 110);
      expect(series.segments.length, 1);
    });

    test('Empty (0 samples) and single sample (1 point) behave safely', () {
      final empty = WorkoutTelemetrySeries.fromRecords(
        records: const [],
        activeSessionId: 'ws_test_1',
        activeCycleId: 'cyc_test_1',
      );
      expect(empty.isEmpty, isTrue);
      expect(empty.minBpm, isNull);
      expect(empty.avgBpm, isNull);
      expect(empty.maxBpm, isNull);
      expect(empty.segments, isEmpty);

      final single = WorkoutTelemetrySeries.fromRecords(
        records: [_rec(0, 118)],
        activeSessionId: 'ws_test_1',
        activeCycleId: 'cyc_test_1',
      );
      expect(single.points.length, 1);
      expect(single.minBpm, 118);
      expect(single.avgBpm, 118);
      expect(single.maxBpm, 118);
      expect(single.segments.length, 1);
      expect(single.segments.first.length, 1);
    });

    test('Deduplication, delayed out-of-order ASC sort, and >3 min gap splitting', () {
      final series = WorkoutTelemetrySeries.fromRecords(
        records: [
          _rec(10, 140, extId: 'rec_10'), // delayed out of order after 8 min gap
          _rec(2, 120, extId: 'rec_2'),
          _rec(2, 120, extId: 'rec_2'), // duplicate by externalRecordId
          _rec(0, 100, extId: 'rec_0'),
          _rec(0, 100), // duplicate by exact timestamp + pulse
          _rec(11, 130, extId: 'rec_11'),
          _rec(1, 110, extId: 'rec_1'),
        ],
        activeSessionId: 'ws_test_1',
        activeCycleId: 'cyc_test_1',
      );

      expect(series.points.map((p) => p.pulse).toList(), [100, 110, 120, 140, 130]);
      expect(series.minBpm, 100);
      expect(series.avgBpm, 120); // (100+110+120+140+130)/5 = 120
      expect(series.maxBpm, 140);
      // Gap between min 2 and min 10 (8 min > 3 min) splits into 2 continuous segments
      expect(series.segments.length, 2);
      expect(series.segments[0].map((p) => p.pulse).toList(), [100, 110, 120]);
      expect(series.segments[1].map((p) => p.pulse).toList(), [140, 130]);
    });

    test('Strict isolation: excludes HR=0, invalid bounds, non-workout phases, other sessions/cycles, and synthetic triggers', () {
      final series = WorkoutTelemetrySeries.fromRecords(
        records: [
          _rec(0, 115),
          _rec(1, 0), // sensor lost
          _rec(2, 15), // below 20 bpm
          _rec(3, 310), // above 300 bpm
          _rec(4, 135, phase: 'recovery_0_10 (каждые 2 мин)'),
          _rec(5, 132, phase: 'standby'),
          _rec(6, 145, sessionId: 'ws_other_session'),
          _rec(7, 148, cycleId: 'cyc_other_patient'),
          _rec(8, 160, source: 'test_chip', isSimulated: true),
          _rec(9, 155, source: 'simulated', isSimulated: false),
          _rec(10, 125),
        ],
        activeSessionId: 'ws_test_1',
        activeCycleId: 'cyc_test_1',
        allowSimulated: false,
      );

      expect(series.points.map((p) => p.pulse).toList(), [115, 125]);
      expect(series.minBpm, 115);
      expect(series.avgBpm, 120);
      expect(series.maxBpm, 125);
    });

    test('Long session (240 points) with brief peak/trough: full MIN/AVG/MAX + extrema-preserving downsampling', () {
      final records = <PulseRecord>[];
      int sum = 0;
      for (int i = 0; i < 240; i++) {
        int bpm = 120 + (i % 10);
        if (i == 73) bpm = 178; // brief 1-sample spike
        if (i == 164) bpm = 92; // brief 1-sample trough
        sum += bpm;
        records.add(_rec(i, bpm, extId: 'long_$i'));
      }
      final series = WorkoutTelemetrySeries.fromRecords(
        records: records,
        activeSessionId: 'ws_test_1',
        activeCycleId: 'cyc_test_1',
      );

      expect(series.points.length, 240);
      expect(series.minBpm, 92);
      expect(series.maxBpm, 178);
      expect(series.avgBpm, (sum / 240).round());

      final downsampled = WorkoutTelemetrySeries.downsamplePreservingExtrema(
        series.points,
        maxPoints: 80,
      );
      expect(downsampled.length, lessThanOrEqualTo(82));
      expect(downsampled.first.timestampUtc, series.points.first.timestampUtc);
      expect(downsampled.last.timestampUtc, series.points.last.timestampUtc);
      expect(downsampled.any((p) => p.pulse == 178), isTrue);
      expect(downsampled.any((p) => p.pulse == 92), isTrue);
    });

    test('Watch connection & freshness status resolver (LIVE / OFFLINE / SIGNAL LOST)', () {
      final now = DateTime.utc(2026, 12, 5, 10, 30);

      final live = resolveWorkoutWatchStatus(
        isWatchLiveConnected: true,
        latestValidPoint: WorkoutTelemetryPoint(
          timestampUtc: now.subtract(const Duration(seconds: 40)),
          pulse: 134,
        ),
        nowUtc: now,
        isSignalLostZeroPulse: false,
      );
      expect(live.status, WorkoutWatchLinkStatus.live);
      expect(live.label, 'WATCH • LIVE');
      expect(live.isCurrentHrFresh, isTrue);

      final offline = resolveWorkoutWatchStatus(
        isWatchLiveConnected: false,
        latestValidPoint: WorkoutTelemetryPoint(
          timestampUtc: now.subtract(const Duration(seconds: 20)),
          pulse: 134,
        ),
        nowUtc: now,
        isSignalLostZeroPulse: false,
      );
      expect(offline.status, WorkoutWatchLinkStatus.offline);
      expect(offline.label, 'WATCH • OFFLINE');
      expect(offline.isCurrentHrFresh, isFalse);

      final staleConnected = resolveWorkoutWatchStatus(
        isWatchLiveConnected: true,
        latestValidPoint: WorkoutTelemetryPoint(
          timestampUtc: now.subtract(const Duration(minutes: 6)),
          pulse: 134,
        ),
        nowUtc: now,
        isSignalLostZeroPulse: false,
      );
      expect(staleConnected.status, WorkoutWatchLinkStatus.signalLost);
      expect(staleConnected.label, 'SIGNAL LOST');
      expect(staleConnected.isCurrentHrFresh, isFalse);

      final zeroSignal = resolveWorkoutWatchStatus(
        isWatchLiveConnected: true,
        latestValidPoint: WorkoutTelemetryPoint(
          timestampUtc: now.subtract(const Duration(seconds: 10)),
          pulse: 134,
        ),
        nowUtc: now,
        isSignalLostZeroPulse: true,
      );
      expect(zeroSignal.status, WorkoutWatchLinkStatus.signalLost);
      expect(zeroSignal.isCurrentHrFresh, isFalse);
    });

    test('Reconnect buffered Watch restoration via recordBufferedWorkoutPulse adds delayed samples by original measured_at without triggering Mode 2', () async {
      final vault = VaultService(storage: InMemoryVaultStorage());
      await vault.initFuture;
      vault.saveVitalsThresholds(
        const VitalsThresholds(
          minPessimumBpm: 48,
          maxPessimumBpm: 118,
          maxSpikeDeltaBpm: 28,
          clinicalRationale: 'test',
        ).toJson(),
      );
      final timeService = TimeService();
      final monitor = VitalsMonitorService(timeService, vault);
      final t0 = DateTime.utc(2026, 12, 5, 10, 0);

      monitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_buf_1',
        episodeId: 'ep_buf_1',
        triggerPulse: 120,
        baselinePulse: 70,
        measuredAtUtc: t0,
      );
      monitor.applyExternalWorkoutResolution(
        requestId: 'wc_buf_1',
        isWorkout: true,
        episodeId: 'ep_buf_1',
        sessionId: 'ws_buf_1',
      );
      expect(monitor.currentState, AlertState.workoutActive);

      monitor.recordBufferedWorkoutPulse(
        pulse: 150,
        timestamp: t0.add(const Duration(minutes: 4)),
        externalRecordId: 'buf_m4',
      );
      monitor.recordBufferedWorkoutPulse(
        pulse: 130,
        timestamp: t0.add(const Duration(minutes: 2)),
        externalRecordId: 'buf_m2',
      );
      monitor.recordBufferedWorkoutPulse(
        pulse: 110,
        timestamp: t0.add(const Duration(minutes: 1)),
        externalRecordId: 'buf_m1',
      );
      // Duplicate packet ignored
      monitor.recordBufferedWorkoutPulse(
        pulse: 130,
        timestamp: t0.add(const Duration(minutes: 2)),
        externalRecordId: 'buf_m2',
      );

      expect(monitor.currentState, AlertState.workoutActive);
      final series = WorkoutTelemetrySeries.fromRecords(
        records: monitor.workoutPulseLog,
        activeSessionId: monitor.currentSessionId,
        activeCycleId: monitor.activeCycleId,
      );
      expect(series.points.map((p) => p.pulse).toList(), [120, 110, 130, 150]);
      expect(series.minBpm, 110);
      expect(series.maxBpm, 150);
      expect(series.avgBpm, 128);

      monitor.dispose();
      vault.dispose();
    });
  });

  group('Part 1 & 2 — WorkoutSessionModal UI & Repeated Spike YES/NO E2E', () {
    testWidgets('Workout Monitoring Screen displays control stats (100/122/150), LIVE pill, no back arrow, no debug controls, and survives 1.4x font scale', (tester) async {
      tester.view.physicalSize = const Size(412, 915);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      final vault = VaultService(storage: InMemoryVaultStorage());
      await vault.initFuture;
      vault.saveVitalsThresholds(
        const VitalsThresholds(
          minPessimumBpm: 48,
          maxPessimumBpm: 118,
          maxSpikeDeltaBpm: 28,
          clinicalRationale: 'test',
        ).toJson(),
      );
      final timeService = TimeService();
      final monitor = VitalsMonitorService(timeService, vault);
      final now = timeService.now;

      monitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_ui_1',
        episodeId: 'ep_ui_1',
        triggerPulse: 100,
        baselinePulse: 68,
        measuredAtUtc: now.subtract(const Duration(minutes: 4)).toUtc(),
      );
      monitor.applyExternalWorkoutResolution(
        requestId: 'wc_ui_1',
        isWorkout: true,
        episodeId: 'ep_ui_1',
        sessionId: 'ws_ui_1',
      );
      for (final pair in [
        (3, 120),
        (2, 150),
        (1, 130),
        (0, 110),
      ]) {
        monitor.recordBufferedWorkoutPulse(
          pulse: pair.$2,
          timestamp: now.subtract(Duration(minutes: pair.$1)).toUtc(),
          externalRecordId: 'ui_${pair.$1}_${pair.$2}',
        );
      }

      final healthProvider = HealthDataProvider(
        vitalsMonitorService: monitor,
        vaultService: vault,
      );
      healthProvider.updateWatchConnectionState(
        const WatchConnectionState(
          status: WatchConnectionStatus.watchLiveConnected,
          sourceName: 'Samsung Health Sensor SDK',
          deviceName: 'Galaxy Watch8 Classic',
        ),
      );

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: monitor),
            ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
          ],
          child: const MaterialApp(
            home: WorkoutSessionModal(debugToolsEnabledOverride: false),
          ),
        ),
      );
      await tester.pump();

      expect(find.text('AEGIS // TELEMETRY'), findsOneWidget);
      expect(find.text('Workout Monitoring'), findsOneWidget);
      expect(find.text('WATCH • LIVE'), findsOneWidget);
      expect(find.text('ELAPSED TIME'), findsOneWidget);
      expect(find.text('CURRENT HEART RATE'), findsOneWidget);
      expect((tester.widget<Text>(find.byKey(const Key('workout_current_hr_value')))).data, '110');
      expect(find.descendant(of: find.byKey(const Key('workout_stat_min')), matching: find.text('100')), findsOneWidget);
      expect(find.descendant(of: find.byKey(const Key('workout_stat_avg')), matching: find.text('122')), findsOneWidget);
      expect(find.descendant(of: find.byKey(const Key('workout_stat_max')), matching: find.text('150')), findsOneWidget);
      expect(find.text('FINISH WORKOUT'), findsOneWidget);
      expect(find.text('Recovery monitoring will begin automatically.'), findsOneWidget);
      expect(find.byIcon(Icons.arrow_back), findsNothing);
      expect(find.byKey(const Key('workout_debug_pulse_sim_section')), findsNothing);

      // Re-pump under elevated system font scale (1.4x) -> zero overflow exceptions!
      await tester.pumpWidget(
        MediaQuery(
          data: const MediaQueryData(
            size: Size(360, 740),
            textScaler: TextScaler.linear(1.4),
          ),
          child: MultiProvider(
            providers: [
              ChangeNotifierProvider<TimeService>.value(value: timeService),
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<VitalsMonitorService>.value(value: monitor),
              ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
            ],
            child: const MaterialApp(
              home: WorkoutSessionModal(debugToolsEnabledOverride: false),
            ),
          ),
        ),
      );
      await tester.pump();
      expect(tester.takeException(), isNull);
      expect(find.text('FINISH WORKOUT'), findsOneWidget);

      monitor.dispose();
      healthProvider.dispose();
      vault.dispose();
    });

    testWidgets('Part 2 E2E (Flutter): Repeated spike during active WorkoutSessionModal -> YES preserves session/timer/chart; NO closes both modals cleanly (0 duplicate workout-finish) & opens CuratorChatScreen', (tester) async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      tester.view.physicalSize = const Size(412, 915);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      int workoutFinishPosts = 0;
      bool workoutStillActive = true;
      final postedResponses = <Map<String, dynamic>>[];

      final mockHttp = MockClient((request) async {
        final body = request.body.isNotEmpty
            ? json.decode(request.body) as Map<String, dynamic>
            : <String, dynamic>{};
        if (request.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            json.encode({
              'cycle_id': 'cyc_rep_ui',
              'patient_id': 'pat_rep_ui',
              'status': 'active',
              'created_at': '2026-12-03T10:00:00Z',
            }),
            200,
          );
        }
        if (request.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
          return http.Response(
            json.encode({
              'cycle_id': 'cyc_rep_ui',
              'mode': workoutStillActive ? 'workout' : 'mode2',
              'hr_upload_cadence_seconds': workoutStillActive ? 60 : 30,
              'hr_observation_enabled': true,
              'request_spo2': !workoutStillActive,
              'active_episode_id': workoutStillActive ? null : 'ep_reconfirm_no',
              'active_session_id': workoutStillActive ? 'ws_orig_01' : null,
              'active_emergency_chat_id':
                  workoutStillActive ? null : 'chat_cyc_rep_ui_emg_ep_reconfirm_no',
              'workout_completion_reason':
                  workoutStillActive ? null : 'emergency_escalation',
              'workout_confirmation': null,
              'generated_at_utc': DateTime.now().toUtc().toIso8601String(),
            }),
            200,
            headers: const {'content-type': 'application/json; charset=utf-8'},
          );
        }
        if (request.url.path.endsWith('/api/v1/vitals/mode2/workout-finish')) {
          workoutFinishPosts++;
          workoutStillActive = false;
          return http.Response(json.encode({'status': 'recovery'}), 200);
        }
        if (request.url.path.endsWith('/api/v1/vitals/mode2/workout-response')) {
          postedResponses.add({
            'key': request.headers['Idempotency-Key'],
            'body': body,
          });
          final bool isW = body['is_workout'] == true;
          if (!isW) {
            workoutStillActive = false;
          }
          return http.Response(
            json.encode({
              'episode_id': isW ? 'ep_reconfirm_yes' : 'ep_reconfirm_no',
              'cycle_id': 'cyc_rep_ui',
              'session_id': body['session_id'] ?? 'ws_orig_01',
              'status': isW ? 'closed' : 'active',
              'workout_context': isW ? 'confirmed_workout' : 'not_working_out',
              'emergency_chat_id': isW ? null : 'chat_cyc_rep_ui_emg_ep_reconfirm_no',
              'emergency_trigger': false,
              'last_athena_reply': isW ? null : 'Пожалуйста, сядьте спокойно и сделайте глубокий вдох.',
              'monitoring_directive': {
                'cycle_id': 'cyc_rep_ui',
                'mode': isW ? 'workout' : 'mode2',
                'hr_upload_cadence_seconds': isW ? 60 : 30,
                'hr_observation_enabled': true,
                'request_spo2': !isW,
                'active_episode_id': isW ? null : 'ep_reconfirm_no',
                'active_session_id': isW ? 'ws_orig_01' : null,
                'active_emergency_chat_id': isW ? null : 'chat_cyc_rep_ui_emg_ep_reconfirm_no',
                'workout_completion_reason': isW ? null : 'emergency_escalation',
                'workout_confirmation': null,
                'generated_at_utc': DateTime.now().toUtc().toIso8601String(),
              },
            }),
            200,
            headers: const {'content-type': 'application/json; charset=utf-8'},
          );
        }
        if (request.url.path.contains('/chat/athena/history')) {
          return http.Response(json.encode({'messages': [], 'chats': []}), 200);
        }
        return http.Response(json.encode({'ok': true}), 200);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8086', client: mockHttp);
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);
      final tokenStorage = InMemoryAuthTokenStorage();
      final session = AuthSession(
        deviceId: 'dev_wm_test',
        patientId: 'pat_rep_ui',
        accessToken: _jwt('pat_rep_ui'),
        refreshToken: 'ref',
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
      vault.saveVitalsThresholds(
        const VitalsThresholds(
          minPessimumBpm: 48,
          maxPessimumBpm: 118,
          maxSpikeDeltaBpm: 28,
          clinicalRationale: 'test',
        ).toJson(),
      );

      final timeService = TimeService();
      final monitor = VitalsMonitorService(
        timeService,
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
      monitor.bindSyncQueue(syncQueue);

      final healthProvider = HealthDataProvider(
        vitalsMonitorService: monitor,
        vaultService: vault,
        syncQueue: syncQueue,
      );
      final wearSync = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: syncQueue,
        authSessionManager: authManager,
        vitalsMonitorService: monitor,
        channelClient: _FakeWearChannel(),
      );

      // Start initial confirmed workout session
      final tStart = timeService.now.subtract(const Duration(minutes: 45));
      monitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_init_1',
        episodeId: 'ep_init_1',
        triggerPulse: 120,
        baselinePulse: 70,
        measuredAtUtc: tStart.toUtc(),
      );
      monitor.applyExternalWorkoutResolution(
        requestId: 'wc_init_1',
        isWorkout: true,
        episodeId: 'ep_init_1',
        sessionId: 'ws_orig_01',
      );
      monitor.recordBufferedWorkoutPulse(
        pulse: 140,
        timestamp: tStart.add(const Duration(minutes: 10)).toUtc(),
        externalRecordId: 'orig_m10',
      );
      final originalStart = monitor.workoutStartTime;
      final originalSessionId = monitor.currentSessionId;
      expect(originalSessionId, 'ws_orig_01');

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: monitor),
            ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
            ChangeNotifierProvider<WearSensorSyncService>.value(value: wearSync),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (ctx) => Scaffold(
                body: ElevatedButton(
                  onPressed: () => WorkoutSessionModal.show(
                    ctx,
                    debugToolsEnabledOverride: false,
                  ),
                  child: const Text('Launch Workout'),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Launch Workout'));
      await tester.pumpAndSettle();
      expect(find.byType(WorkoutSessionModal), findsOneWidget);

      // --- PART 2A: Repeated non-critical spike during workout -> YES ---
      monitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_ep_reconfirm_yes',
        episodeId: 'ep_reconfirm_yes',
        triggerPulse: 126,
        baselinePulse: 72,
        measuredAtUtc: timeService.now.toUtc(),
      );
      await tester.pumpAndSettle();

      // Live Telemetry Alert HUD opens cleanly on top of WorkoutSessionModal showing 126 BPM!
      expect(find.byType(VitalsActivityCheckModal), findsOneWidget);
      expect(find.byType(WorkoutSessionModal), findsOneWidget);
      expect(find.text('126'), findsOneWidget);

      // Tap YES -> closes ONLY VitalsActivityCheckModal, keeps original WorkoutSession intact!
      await tester.tap(find.byKey(const Key('mode2_yes_button')));
      await tester.pumpAndSettle();

      expect(find.byType(VitalsActivityCheckModal), findsNothing);
      expect(find.byType(WorkoutSessionModal), findsOneWidget);
      expect(find.byType(CuratorChatScreen), findsNothing);
      expect(monitor.currentState, AlertState.workoutActive);
      expect(monitor.currentSessionId, originalSessionId);
      expect(monitor.workoutStartTime, originalStart);
      expect(monitor.workoutPulseLog.length, greaterThanOrEqualTo(2));
      expect(postedResponses.last['key'], 'wc_ep_reconfirm_yes');
      expect(postedResponses.last['body']['is_workout'], isTrue);
      expect(postedResponses.last['body']['session_id'], originalSessionId);

      // --- PART 2B: Another repeated non-critical spike during workout -> NO ---
      monitor.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_ep_reconfirm_no',
        episodeId: 'ep_reconfirm_no',
        triggerPulse: 128,
        baselinePulse: 72,
        measuredAtUtc: timeService.now.toUtc(),
      );
      await tester.pumpAndSettle();
      expect(find.byType(VitalsActivityCheckModal), findsOneWidget);

      await tester.tap(find.byKey(const Key('mode2_no_button')));
      await tester.pumpAndSettle();

      // Both confirmation HUD & WorkoutSessionModal closed; CuratorChatScreen opened; 0 workout-finish POSTs!
      expect(find.byType(VitalsActivityCheckModal), findsNothing);
      expect(find.byType(WorkoutSessionModal), findsNothing);
      expect(find.byType(CuratorChatScreen), findsOneWidget);
      expect(monitor.currentState, AlertState.inChatWithAthena);
      expect(workoutFinishPosts, 0);
      expect(postedResponses.last['key'], 'wc_ep_reconfirm_no');
      expect(postedResponses.last['body']['is_workout'], isFalse);

      // Vault preserved workout measurements & marked completion_reason='emergency_escalation'
      final savedWs = vault.getWorkoutSession('ws_orig_01');
      expect(savedWs, isNotNull);
      expect(savedWs!['completion_reason'], 'emergency_escalation');
      expect((savedWs['workout_samples'] as List).isNotEmpty, isTrue);

      await tester.pumpWidget(const SizedBox.shrink());
      wearSync.dispose();
      syncQueue.dispose();
      healthProvider.dispose();
      monitor.dispose();
      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });
  });
}
