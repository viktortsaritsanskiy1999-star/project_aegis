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
import 'package:aegis_health/services/watch/health_connect_sync_service.dart';
import 'package:aegis_health/services/watch/wear_sensor_sync_service.dart';
import 'package:aegis_health/widgets/workout_session_modal.dart';

String _jwt(String patientId) {
  final h = base64Url.encode(utf8.encode('{"alg":"HS256","typ":"JWT"}')).replaceAll('=', '');
  final p = base64Url
      .encode(utf8.encode('{"sub":"$patientId","patient_id":"$patientId","exp":4102444800}'))
      .replaceAll('=', '');
  return '$h.$p.sig';
}

class _FakeWearChannel implements WearScenarioChannelClient {
  Future<void> Function(String method, Map<String, dynamic> args)? _handler;
  int clearPatientRelayCalls = 0;
  int bindPatientRelayCalls = 0;
  final List<String> appliedDirectives = <String>[];
  final List<String> sentCommands = <String>[];

  @override
  void setIncomingEventHandler(
    Future<void> Function(String method, Map<String, dynamic> args)? handler,
  ) {
    _handler = handler;
  }

  Future<void> emitNative(String method, Map<String, dynamic> args) async {
    await _handler?.call(method, args);
  }

  @override
  Future<Map<String, dynamic>> getTransportStatus() async => const <String, dynamic>{
        'available': true,
        'watchLiveConnected': true,
        'capableWatchNodes': <Map<String, dynamic>>[],
      };

  @override
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  }) async {
    bindPatientRelayCalls++;
    return <String, dynamic>{
      'bound': true,
      'patientChanged': false,
      'patientHash': 'hash_$patientId',
    };
  }

  @override
  Future<bool> clearPatientRelay() async {
    clearPatientRelayCalls++;
    return true;
  }

  @override
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int cadenceSeconds = 300,
    int ttlSeconds = 300,
  }) async {
    sentCommands.add(commandType);
    return const <String, dynamic>{'sent': true};
  }

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({
    required String patientId,
  }) async =>
      const <String, dynamic>{'snapshotSeq': 0, 'records': <Map<String, dynamic>>[]};

  @override
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  }) async =>
      true;

  @override
  Future<bool> applyBackendDirective({required String directiveJson}) async {
    appliedDirectives.add(directiveJson);
    return true;
  }

  @override
  Future<bool> notifyWorkoutConfirmationResolved({
    required String requestId,
    required bool isWorkout,
  }) async =>
      true;

  @override
  Future<String?> consumePendingAthenaDeepLink() async => null;
}

class _FakeHcChannel implements HealthConnectSyncChannelClient {
  int clearBackgroundCalls = 0;
  List<Map<String, dynamic>> nextRecords = <Map<String, dynamic>>[];

  @override
  Future<Map<String, dynamic>> getWellnessSyncStatus() async => const <String, dynamic>{
        'sdkStatus': 'available',
        'hasAnyPermission': true,
        'hasBackgroundPermission': true,
      };

  @override
  Future<Map<String, dynamic>> requestWellnessPermissions() async =>
      const <String, dynamic>{'sdkStatus': 'available'};

  @override
  Future<Map<String, dynamic>> pullIncrementalChanges({
    String? patientId,
    String? changesToken,
    String? previousGrantedTypesSignature,
    int fallbackLookbackHours = 48,
  }) async =>
      <String, dynamic>{
        'sdkStatus': 'available',
        'syncMode': changesToken == null ? 'fallback_window' : 'incremental',
        'nextChangesToken': 'tok_${DateTime.now().millisecondsSinceEpoch}',
        'grantedTypesSignature': 'heart_rate',
        'deviceTimezone': 'UTC',
        'records': nextRecords,
        'deletedRecordIds': const <String>[],
        'upsertedRecordIds': const <String>[],
      };

  @override
  Future<bool> scheduleBackgroundSync({
    required String patientId,
    int intervalMinutes = 30,
    String? seedChangesToken,
    String? seedGrantedSignature,
  }) async =>
      true;

  @override
  Future<bool> cancelBackgroundSync() async => true;

  @override
  Future<Map<String, dynamic>> drainBackgroundBuffer({
    required String patientId,
  }) async =>
      const <String, dynamic>{
        'patientMatched': false,
        'snapshotSeq': 0,
        'records': <Map<String, dynamic>>[],
      };

  @override
  Future<bool> acknowledgeBackgroundBuffer({
    required String patientId,
    required int snapshotSeq,
    String? nextChangesToken,
    String? nextGrantedSignature,
  }) async =>
      true;

  @override
  Future<bool> clearPatientBackgroundState() async {
    clearBackgroundCalls++;
    return true;
  }

  @override
  Future<bool> runBackgroundWorkerNow({
    required String patientId,
    String? seedChangesToken,
    String? seedGrantedSignature,
  }) async =>
      true;

  @override
  Future<bool> openHealthConnectSettings() async => true;
}

Future<AuthSessionManager> _buildAuthedManager({
  required String patientId,
  required AegisApiClient apiClient,
}) async {
  final storage = InMemoryAuthTokenStorage();
  final session = AuthSession(
    deviceId: 'dev_$patientId',
    patientId: patientId,
    accessToken: _jwt(patientId),
    refreshToken: 'ref_$patientId',
    expiresIn: 3600,
    expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
    refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
    scope: 'vitals:read vitals:write cycle:read',
  );
  await storage.saveSession(session);
  final mgr = AuthSessionManager(apiClient: apiClient, storage: storage);
  mgr.setSessionForTesting(session, status: AuthSessionStatus.authenticated);
  return mgr;
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
  });

  test('G-16: native directive + telemetry push increments telemetryAvailableRevision strictly ONCE', () async {
    final nowUtc = DateTime.now().toUtc();
    final mockHttp = MockClient((req) async {
      if (req.url.path.endsWith('/api/v1/cycle/current')) {
        return http.Response(
          jsonEncode({'cycle_id': 'cyc_g16', 'patient_id': 'pat_g16', 'status': 'active'}),
          200,
        );
      }
      if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
        return http.Response(
          jsonEncode({
            'cycle_id': 'cyc_g16',
            'mode': 'workout',
            'hr_upload_cadence_seconds': 60,
            'hr_observation_enabled': true,
            'activation_gate_status': 'active',
            'active_session_id': 'ws_g16',
            'observation_thresholds': {
              'min_bpm': 48,
              'max_bpm': 115,
              'spike_delta_bpm': 25,
              'critical_low_bpm': 40,
              'critical_high_bpm': 140,
              'source': 'pro',
            },
            'generated_at_utc': nowUtc.toIso8601String(),
          }),
          200,
        );
      }
      return http.Response('{}', 200);
    });

    final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:9999', client: mockHttp);
    final memVault = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVault);
    final auth = await _buildAuthedManager(patientId: 'pat_g16', apiClient: apiClient);
    final vault = VaultService(storage: memVault, authSessionManager: auth);
    await vault.initFuture;
    final queue = VitalsSyncQueue(apiClient: apiClient, authSessionManager: auth);
    await queue.init();
    await queue.resolveActiveCycle();
    final timeSvc = TimeService();
    final monitor = VitalsMonitorService(
      timeSvc,
      vault,
      authSessionManager: auth,
      apiClient: apiClient,
    );
    final provider = HealthDataProvider(
      vitalsMonitorService: monitor,
      vaultService: vault,
      syncQueue: queue,
    );
    final channel = _FakeWearChannel();

    final wearSync = WearSensorSyncService(
      apiClient: apiClient,
      vaultService: vault,
      healthDataProvider: provider,
      syncQueue: queue,
      authSessionManager: auth,
      vitalsMonitorService: monitor,
      channelClient: channel,
      enableLiveMedicalTriggers: true,
    );
    await Future<void>.delayed(const Duration(milliseconds: 50));

    final revBefore = wearSync.telemetryAvailableRevision;
    // 1. onBackendMonitoringDirective -> MUST NOT increment revision
    await channel.emitNative('onBackendMonitoringDirective', {
      'directiveJson': jsonEncode({
        'cycle_id': 'cyc_g16',
        'mode': 'workout',
        'hr_upload_cadence_seconds': 60,
        'hr_observation_enabled': true,
        'activation_gate_status': 'active',
        'active_session_id': 'ws_g16',
        'generated_at_utc': nowUtc.add(const Duration(seconds: 60)).toIso8601String(),
      }),
    });
    expect(wearSync.telemetryAvailableRevision, equals(revBefore));

    // 2. onWatchTelemetryAvailable -> increments revision strictly ONCE
    await channel.emitNative('onWatchTelemetryAvailable', {'count': 60});
    expect(wearSync.telemetryAvailableRevision, equals(revBefore + 1));

    wearSync.dispose();
    queue.dispose();
    monitor.dispose();
    provider.dispose();
    vault.dispose();
    auth.dispose();
  });

  test('G-06 / G-09 / G-13: hr_observation_enabled=false resets active workout UI, blocks direct start, and cold-start logged-out clears relay', () async {
    final nowUtc = DateTime.now().toUtc();
    var gateOpen = false;
    final mockHttp = MockClient((req) async {
      if (req.url.path.endsWith('/api/v1/cycle/current')) {
        return http.Response(
          jsonEncode({'cycle_id': 'cyc_g09', 'patient_id': 'pat_g09', 'status': 'active'}),
          200,
        );
      }
      if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
        return http.Response(
          jsonEncode({
            'cycle_id': 'cyc_g09',
            'mode': 'normal',
            'hr_upload_cadence_seconds': 300,
            'hr_observation_enabled': gateOpen,
            'activation_gate_status': gateOpen ? 'active' : 'awaiting_athena_stage2',
            'observation_thresholds': {
              'min_bpm': 48,
              'max_bpm': 115,
              'spike_delta_bpm': 25,
              'critical_low_bpm': 40,
              'critical_high_bpm': 140,
              'source': 'pro',
            },
            'generated_at_utc': nowUtc.add(Duration(seconds: gateOpen ? 30 : 0)).toIso8601String(),
          }),
          200,
        );
      }
      return http.Response('{}', 200);
    });

    final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:9999', client: mockHttp);

    // Part A: Cold start while unauthenticated MUST clear stale native relay (G-13)
    final memVault0 = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVault0);
    final unauthMgr = AuthSessionManager(apiClient: apiClient, storage: InMemoryAuthTokenStorage());
    await unauthMgr.initialize();
    final vault0 = VaultService(storage: memVault0, authSessionManager: unauthMgr);
    await vault0.initFuture;
    final q0 = VitalsSyncQueue(apiClient: apiClient, authSessionManager: unauthMgr);
    await q0.init();
    final m0 = VitalsMonitorService(TimeService(), vault0, authSessionManager: unauthMgr, apiClient: apiClient);
    final p0 = HealthDataProvider(vitalsMonitorService: m0, vaultService: vault0, syncQueue: q0);
    final ch0 = _FakeWearChannel();
    final ws0 = WearSensorSyncService(
      apiClient: apiClient,
      vaultService: vault0,
      healthDataProvider: p0,
      syncQueue: q0,
      authSessionManager: unauthMgr,
      vitalsMonitorService: m0,
      channelClient: ch0,
      enableLiveMedicalTriggers: true,
    );
    await Future<void>.delayed(const Duration(milliseconds: 50));
    expect(ch0.clearPatientRelayCalls, greaterThanOrEqualTo(1));
    ws0.dispose();
    q0.dispose();
    m0.dispose();
    p0.dispose();
    vault0.dispose();
    unauthMgr.dispose();

    // Part B: Authenticated pre-Stage-2 -> blocks direct START_HR_MONITORING & resets stale workout UI
    final memVault = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVault);
    final auth = await _buildAuthedManager(patientId: 'pat_g09', apiClient: apiClient);
    final vault = VaultService(storage: memVault, authSessionManager: auth);
    await vault.initFuture;
    final queue = VitalsSyncQueue(apiClient: apiClient, authSessionManager: auth);
    await queue.init();
    await queue.resolveActiveCycle();
    final monitor = VitalsMonitorService(TimeService(), vault, authSessionManager: auth, apiClient: apiClient);
    monitor.currentState = AlertState.workoutActive;
    final provider = HealthDataProvider(vitalsMonitorService: monitor, vaultService: vault, syncQueue: queue);
    final ch = _FakeWearChannel();
    final wearSync = WearSensorSyncService(
      apiClient: apiClient,
      vaultService: vault,
      healthDataProvider: provider,
      syncQueue: queue,
      authSessionManager: auth,
      vitalsMonitorService: monitor,
      channelClient: ch,
      enableLiveMedicalTriggers: true,
    );
    await Future<void>.delayed(const Duration(milliseconds: 50));

    expect(wearSync.isMonitoringActivationPermitted, isFalse);
    expect(wearSync.activationGateStatus, equals('awaiting_athena_stage2'));
    expect(monitor.currentState, equals(AlertState.idle));

    final directStart = await wearSync.startHeartRateMonitoring();
    expect(directStart['sent'], isFalse);
    expect(ch.sentCommands.contains('START_HR_MONITORING'), isFalse);

    // Stage 2 completes -> syncing directive opens monitoring automatically
    gateOpen = true;
    await wearSync.syncMonitoringDirectiveFromBackend();
    expect(wearSync.isMonitoringActivationPermitted, isTrue);
    expect(wearSync.activationGateStatus, equals('active'));

    // Logout / patient switch clears _lastBackendDirective
    await wearSync.resetForPatientSwitch();
    expect(wearSync.lastBackendDirective, isNull);

    wearSync.dispose();
    queue.dispose();
    monitor.dispose();
    provider.dispose();
    vault.dispose();
    auth.dispose();
  });

  test('G-04B: HealthConnectSyncService clears native buffer & filters pre-NEO samples on cycle switch while preserving Cycle 1 48h backfill', () async {
    final tCycle1 = DateTime.utc(2026, 12, 7, 10, 0, 0);
    var fakeNow = tCycle1;
    var activeCycleFromServer = 'cyc_hc_1';

    final postedByCycle = <String, List<Map<String, dynamic>>>{};
    final mockHttp = MockClient((req) async {
      if (req.url.path.endsWith('/api/v1/cycle/current')) {
        return http.Response(
          jsonEncode({
            'cycle_id': activeCycleFromServer,
            'patient_id': 'pat_hc_neo',
            'status': 'active',
          }),
          200,
        );
      }
      if (req.url.path.endsWith('/api/v1/vitals/batch')) {
        final body = jsonDecode(req.body) as Map<String, dynamic>;
        final cid = body['cycle_id']?.toString() ?? '';
        final items = (body['measurements'] as List).cast<Map<String, dynamic>>();
        postedByCycle.putIfAbsent(cid, () => <Map<String, dynamic>>[]).addAll(items);
        return http.Response(
          jsonEncode({
            'cycle_id': cid,
            'total_received': items.length,
            'recorded_count': items.length,
            'deduplicated_count': 0,
            'persisted_count': items.length,
            'items': const [],
          }),
          201,
        );
      }
      return http.Response('{}', 200);
    });
    final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:9999', client: mockHttp);
    final memVault = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVault);
    final auth = await _buildAuthedManager(patientId: 'pat_hc_neo', apiClient: apiClient);
    final vault = VaultService(storage: memVault, authSessionManager: auth);
    await vault.initFuture;
    final queue = VitalsSyncQueue(apiClient: apiClient, authSessionManager: auth);
    await queue.init();
    await queue.resolveActiveCycle();
    final monitor = VitalsMonitorService(TimeService(), vault, authSessionManager: auth, apiClient: apiClient);
    final provider = HealthDataProvider(vitalsMonitorService: monitor, vaultService: vault, syncQueue: queue);
    final hcChannel = _FakeHcChannel();

    final hcSync = HealthConnectSyncService(
      channelClient: hcChannel,
      apiClient: apiClient,
      vaultService: vault,
      healthDataProvider: provider,
      syncQueue: queue,
      authSessionManager: auth,
      nowProvider: () => fakeNow,
    );

    // Cycle 1: 24h earlier record MUST be accepted (Cycle 1 48h backfill preserved!)
    hcChannel.nextRecords = [
      {
        'hcRecordId': 'hc_c1_old',
        'sampleKey': 'hr:hc_c1_old',
        'metricType': 'heart_rate',
        'measuredAtEpochMs': tCycle1.subtract(const Duration(hours: 24)).millisecondsSinceEpoch,
        'lastModifiedEpochMs': tCycle1.millisecondsSinceEpoch,
        'pulse': 69,
        'dataOrigin': 'com.sec.android.app.shealth',
        'hardwareOriginVerified': true,
      },
    ];
    final res1 = await hcSync.syncNow();
    expect(res1.enqueuedCount, equals(1));

    // NEO Transition: switch to Cycle 2 at tCycle1 + 2h
    fakeNow = tCycle1.add(const Duration(hours: 2));
    // Feed BOTH a stale Cycle 1 record (before NEO transition) AND a fresh Cycle 2 record (after NEO transition)
    hcChannel.nextRecords = [
      {
        'hcRecordId': 'hc_stale_from_c1',
        'sampleKey': 'hr:hc_stale_from_c1',
        'metricType': 'heart_rate',
        'measuredAtEpochMs': tCycle1.add(const Duration(hours: 1)).millisecondsSinceEpoch,
        'lastModifiedEpochMs': fakeNow.millisecondsSinceEpoch,
        'pulse': 72,
        'dataOrigin': 'com.sec.android.app.shealth',
        'hardwareOriginVerified': true,
      },
      {
        'hcRecordId': 'hc_fresh_c2',
        'sampleKey': 'hr:hc_fresh_c2',
        'metricType': 'heart_rate',
        'measuredAtEpochMs': fakeNow.add(const Duration(seconds: 30)).millisecondsSinceEpoch,
        'lastModifiedEpochMs': fakeNow.add(const Duration(seconds: 30)).millisecondsSinceEpoch,
        'pulse': 76,
        'dataOrigin': 'com.sec.android.app.shealth',
        'hardwareOriginVerified': true,
      },
    ];
    activeCycleFromServer = 'cyc_hc_2';
    await queue.resolveActiveCycle(force: true);
    await Future<void>.delayed(const Duration(milliseconds: 50));
    await hcSync.syncNow();
    await queue.flush();
    expect(hcChannel.clearBackgroundCalls, greaterThanOrEqualTo(1));
    // Strictly 1 record in Cycle 1 (24h backfill preserved) and strictly 1 record in Cycle 2
    // (ONLY the post-NEO Cycle 2 sample; pre-NEO Cycle 1 sample was excluded!).
    expect(postedByCycle['cyc_hc_1']?.length, equals(1));
    expect(postedByCycle['cyc_hc_2']?.length, equals(1));
    expect(postedByCycle['cyc_hc_2']?.single['pulse'], equals(76));

    hcSync.dispose();
    queue.dispose();
    monitor.dispose();
    provider.dispose();
    vault.dispose();
    auth.dispose();
  });

  testWidgets('G-15: WorkoutSessionModal.show uses useSafeArea: true on modal bottom sheet', (tester) async {
    final mockHttp = MockClient((req) async => http.Response('{}', 200));
    final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:9999', client: mockHttp);
    final memVault = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVault);
    final auth = await _buildAuthedManager(patientId: 'pat_g15', apiClient: apiClient);
    final vault = VaultService(storage: memVault, authSessionManager: auth);
    await vault.initFuture;
    final queue = VitalsSyncQueue(apiClient: apiClient, authSessionManager: auth);
    await queue.init();
    final timeSvc = TimeService();
    final monitor = VitalsMonitorService(timeSvc, vault, authSessionManager: auth, apiClient: apiClient);
    monitor.currentState = AlertState.workoutActive;
    final provider = HealthDataProvider(vitalsMonitorService: monitor, vaultService: vault, syncQueue: queue);
    final wearSync = WearSensorSyncService(
      apiClient: apiClient,
      vaultService: vault,
      healthDataProvider: provider,
      syncQueue: queue,
      authSessionManager: auth,
      vitalsMonitorService: monitor,
      channelClient: _FakeWearChannel(),
      enableLiveMedicalTriggers: false,
    );

    late BuildContext hostContext;
    await tester.pumpWidget(
      MultiProvider(
        providers: [
          Provider<AegisApiClient>.value(value: apiClient),
          ChangeNotifierProvider<VitalsSyncQueue>.value(value: queue),
          ChangeNotifierProvider<TimeService>.value(value: timeSvc),
          ChangeNotifierProvider<VitalsMonitorService>.value(value: monitor),
          ChangeNotifierProvider<HealthDataProvider>.value(value: provider),
          ChangeNotifierProvider<WearSensorSyncService>.value(value: wearSync),
          ChangeNotifierProvider<VaultService>.value(value: vault),
          ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
        ],
        child: MaterialApp(
          builder: (ctx, child) => MediaQuery(
            data: MediaQuery.of(ctx).copyWith(
              padding: const EdgeInsets.only(top: 44),
              viewPadding: const EdgeInsets.only(top: 44),
            ),
            child: child ?? const SizedBox.shrink(),
          ),
          home: Builder(
            builder: (ctx) {
              hostContext = ctx;
              return const Scaffold(body: SizedBox.shrink());
            },
          ),
        ),
      ),
    );

    unawaited(WorkoutSessionModal.show(hostContext));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 350));

    expect(find.byType(WorkoutSessionModal), findsOneWidget);
    final modalRect = tester.getRect(find.byType(WorkoutSessionModal));
    expect(modalRect.top, greaterThanOrEqualTo(44.0));

    // Close modal cleanly before disposing providers so timers cancel cleanly
    Navigator.of(hostContext).pop();
    await tester.pump(const Duration(milliseconds: 350));

    wearSync.dispose();
    queue.dispose();
    monitor.dispose();
    provider.dispose();
    vault.dispose();
    auth.dispose();
  });

  test('CRITICAL-1 regression: cold-start WearSensorSyncService & HealthConnectSyncService NEVER wipe relay/buffers before auth.initialize()', () async {
    final mockHttp = MockClient((req) async {
      if (req.url.path.endsWith('/api/v1/cycle/current')) {
        return http.Response(
          jsonEncode({'cycle_id': 'cyc_cold_init', 'patient_id': 'pat_cold_init', 'status': 'active'}),
          200,
        );
      }
      if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
        return http.Response(
          jsonEncode({
            'cycle_id': 'cyc_cold_init',
            'mode': 'normal',
            'hr_upload_cadence_seconds': 300,
            'hr_observation_enabled': true,
            'activation_gate_status': 'active',
            'generated_at_utc': DateTime.now().toUtc().toIso8601String(),
          }),
          200,
        );
      }
      return http.Response('{}', 200);
    });
    final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:9999', client: mockHttp);

    // Part A: Persisted logged-in session on disk, services constructed BEFORE auth.initialize()
    // (mirrors MultiProvider where lazy: false WearSensorSyncService runs before auth completes).
    final storageA = InMemoryAuthTokenStorage();
    await storageA.saveSession(
      AuthSession(
        deviceId: 'dev_cold_init',
        patientId: 'pat_cold_init',
        accessToken: _jwt('pat_cold_init'),
        refreshToken: 'ref_cold_init',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read',
      ),
    );
    final authA = AuthSessionManager(apiClient: apiClient, storage: storageA);
    expect(authA.isInitialized, isFalse);

    final memVaultA = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVaultA);
    final vaultA = VaultService(storage: memVaultA, authSessionManager: authA);
    final queueA = VitalsSyncQueue(apiClient: apiClient, authSessionManager: authA);
    final monitorA = VitalsMonitorService(TimeService(), vaultA, authSessionManager: authA, apiClient: apiClient);
    final providerA = HealthDataProvider(vitalsMonitorService: monitorA, vaultService: vaultA, syncQueue: queueA);
    final wearChA = _FakeWearChannel();
    final hcChA = _FakeHcChannel();

    final wearSyncA = WearSensorSyncService(
      apiClient: apiClient,
      vaultService: vaultA,
      healthDataProvider: providerA,
      syncQueue: queueA,
      authSessionManager: authA,
      vitalsMonitorService: monitorA,
      channelClient: wearChA,
      enableLiveMedicalTriggers: true,
    );
    final hcSyncA = HealthConnectSyncService(
      channelClient: hcChA,
      apiClient: apiClient,
      vaultService: vaultA,
      healthDataProvider: providerA,
      syncQueue: queueA,
      authSessionManager: authA,
    );
    // Synchronously right after MultiProvider construction (before auth.initialize()):
    expect(authA.isInitialized, isFalse);
    expect(wearChA.clearPatientRelayCalls, equals(0));
    expect(hcChA.clearBackgroundCalls, equals(0));

    // Even after WearSensorSyncService.initialize() microtasks run before auth finishes:
    await Future<void>.delayed(const Duration(milliseconds: 50));
    expect(wearChA.clearPatientRelayCalls, equals(0));
    expect(hcChA.clearBackgroundCalls, equals(0));

    // Now RootGate runs auth.initialize() -> loads persisted session -> binds relay cleanly WITHOUT wiping!
    await authA.initialize();
    await vaultA.initFuture;
    await queueA.init();
    await Future<void>.delayed(const Duration(milliseconds: 50));
    expect(authA.isInitialized, isTrue);
    expect(authA.isAuthenticated, isTrue);
    expect(wearChA.clearPatientRelayCalls, equals(0));
    expect(hcChA.clearBackgroundCalls, equals(0));
    expect(wearChA.bindPatientRelayCalls, greaterThanOrEqualTo(1));

    wearSyncA.dispose();
    hcSyncA.dispose();
    queueA.dispose();
    monitorA.dispose();
    providerA.dispose();
    vaultA.dispose();
    authA.dispose();

    // Part B: Genuinely logged-out cold start -> stays idle BEFORE auth.initialize(), clears AFTER auth.initialize()
    final authB = AuthSessionManager(apiClient: apiClient, storage: InMemoryAuthTokenStorage());
    final memVaultB = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVaultB);
    final vaultB = VaultService(storage: memVaultB, authSessionManager: authB);
    final queueB = VitalsSyncQueue(apiClient: apiClient, authSessionManager: authB);
    final monitorB = VitalsMonitorService(TimeService(), vaultB, authSessionManager: authB, apiClient: apiClient);
    final providerB = HealthDataProvider(vitalsMonitorService: monitorB, vaultService: vaultB, syncQueue: queueB);
    final wearChB = _FakeWearChannel();
    final wearSyncB = WearSensorSyncService(
      apiClient: apiClient,
      vaultService: vaultB,
      healthDataProvider: providerB,
      syncQueue: queueB,
      authSessionManager: authB,
      vitalsMonitorService: monitorB,
      channelClient: wearChB,
      enableLiveMedicalTriggers: true,
    );
    expect(authB.isInitialized, isFalse);
    expect(wearChB.clearPatientRelayCalls, equals(0));

    await authB.initialize();
    await vaultB.initFuture;
    await queueB.init();
    await Future<void>.delayed(const Duration(milliseconds: 50));
    expect(authB.isInitialized, isTrue);
    expect(authB.isAuthenticated, isFalse);
    expect(wearChB.clearPatientRelayCalls, greaterThanOrEqualTo(1));

    wearSyncB.dispose();
    queueB.dispose();
    monitorB.dispose();
    providerB.dispose();
    vaultB.dispose();
    authB.dispose();
  });

  test('Physical cold-start regression: main.dart onPatientSessionReset wiring does NOT wipe relay on null->pat_A hydration, DOES wipe on logout & pat_A->pat_B switch', () async {
    var currentMockPatient = 'pat_wired_a';
    final mockHttp = MockClient((req) async {
      if (req.url.path.endsWith('/api/v1/cycle/current')) {
        return http.Response(
          jsonEncode({'cycle_id': 'cyc_$currentMockPatient', 'patient_id': currentMockPatient, 'status': 'active'}),
          200,
        );
      }
      if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
        return http.Response(
          jsonEncode({
            'cycle_id': 'cyc_$currentMockPatient',
            'mode': 'normal',
            'hr_upload_cadence_seconds': 300,
            'hr_observation_enabled': true,
            'activation_gate_status': 'active',
            'generated_at_utc': DateTime.now().toUtc().toIso8601String(),
          }),
          200,
        );
      }
      return http.Response('{}', 200);
    });
    final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:9999', client: mockHttp);

    final storage = InMemoryAuthTokenStorage();
    await storage.saveSession(
      AuthSession(
        deviceId: 'dev_wired_a',
        patientId: 'pat_wired_a',
        accessToken: _jwt('pat_wired_a'),
        refreshToken: 'ref_wired_a',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read',
      ),
    );
    final auth = AuthSessionManager(apiClient: apiClient, storage: storage);
    final memVault = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVault);
    final vault = VaultService(storage: memVault, authSessionManager: auth);
    final queue = VitalsSyncQueue(apiClient: apiClient, authSessionManager: auth);
    final monitor = VitalsMonitorService(TimeService(), vault, authSessionManager: auth, apiClient: apiClient);
    final provider = HealthDataProvider(vitalsMonitorService: monitor, vaultService: vault, syncQueue: queue);
    final wearCh = _FakeWearChannel();
    final hcCh = _FakeHcChannel();

    final hcSync = HealthConnectSyncService(
      channelClient: hcCh,
      apiClient: apiClient,
      vaultService: vault,
      healthDataProvider: provider,
      syncQueue: queue,
      authSessionManager: auth,
    );
    final wearSync = WearSensorSyncService(
      apiClient: apiClient,
      vaultService: vault,
      healthDataProvider: provider,
      syncQueue: queue,
      authSessionManager: auth,
      vitalsMonitorService: monitor,
      channelClient: wearCh,
      enableLiveMedicalTriggers: true,
    );
    // Exact production MultiProvider wiring from lib/main.dart:199-203
    provider.onPatientSessionReset = () {
      unawaited(hcSync.resetForPatientSwitch());
      unawaited(wearSync.resetForPatientSwitch());
    };

    // 1. Cold-start hydration: null -> pat_wired_a MUST NOT trigger resetForPatientSwitch / clearPatientRelay!
    await auth.initialize();
    await vault.initFuture;
    await queue.init();
    await Future<void>.delayed(const Duration(milliseconds: 50));
    expect(monitor.activePatientId, equals('pat_wired_a'));
    expect(wearCh.clearPatientRelayCalls, equals(0));
    expect(hcCh.clearBackgroundCalls, equals(0));
    expect(wearCh.bindPatientRelayCalls, greaterThanOrEqualTo(1));

    // 2. Real patient switch: pat_wired_a -> pat_wired_b MUST trigger onPatientSessionReset!
    currentMockPatient = 'pat_wired_b';
    auth.setSessionForTesting(
      AuthSession(
        deviceId: 'dev_wired_b',
        patientId: 'pat_wired_b',
        accessToken: _jwt('pat_wired_b'),
        refreshToken: 'ref_wired_b',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        scope: 'vitals:read vitals:write cycle:read',
      ),
      status: AuthSessionStatus.authenticated,
    );
    await Future<void>.delayed(const Duration(milliseconds: 50));
    expect(wearCh.clearPatientRelayCalls, greaterThanOrEqualTo(1));
    expect(hcCh.clearBackgroundCalls, greaterThanOrEqualTo(1));

    // 3. Real logout: pat_wired_b -> null MUST trigger onPatientSessionReset!
    final clearCountBeforeLogout = wearCh.clearPatientRelayCalls;
    final hcClearBeforeLogout = hcCh.clearBackgroundCalls;
    auth.setSessionForTesting(null, status: AuthSessionStatus.unauthenticated);
    await Future<void>.delayed(const Duration(milliseconds: 50));
    expect(wearCh.clearPatientRelayCalls, greaterThan(clearCountBeforeLogout));
    expect(hcCh.clearBackgroundCalls, greaterThan(hcClearBeforeLogout));

    wearSync.dispose();
    hcSync.dispose();
    queue.dispose();
    monitor.dispose();
    provider.dispose();
    vault.dispose();
    auth.dispose();
  });
}
