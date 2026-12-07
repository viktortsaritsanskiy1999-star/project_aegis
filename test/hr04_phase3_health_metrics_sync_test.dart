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
import 'package:aegis_health/services/watch/health_connect_sync_service.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _InMemorySecureStorage extends FlutterSecureStorage {
  final Map<String, String> store = <String, String>{};
  bool failNextWrite = false;

  _InMemorySecureStorage();

  @override
  Future<String?> read({
    required String key,
    AppleOptions? iOptions,
    AndroidOptions? aOptions,
    LinuxOptions? lOptions,
    WebOptions? webOptions,
    AppleOptions? mOptions,
    WindowsOptions? wOptions,
  }) async =>
      store[key];

  @override
  Future<void> write({
    required String key,
    required String? value,
    AppleOptions? iOptions,
    AndroidOptions? aOptions,
    LinuxOptions? lOptions,
    WebOptions? webOptions,
    AppleOptions? mOptions,
    WindowsOptions? wOptions,
  }) async {
    if (failNextWrite) {
      failNextWrite = false;
      throw StateError('Simulated Keystore write failure');
    }
    if (value == null) {
      store.remove(key);
    } else {
      store[key] = value;
    }
  }

  @override
  Future<void> delete({
    required String key,
    AppleOptions? iOptions,
    AndroidOptions? aOptions,
    LinuxOptions? lOptions,
    WebOptions? webOptions,
    AppleOptions? mOptions,
    WindowsOptions? wOptions,
  }) async {
    store.remove(key);
  }
}

class _FakeUnifiedChannelClient implements UnifiedHealthMetricsChannelClient {
  int bindCalls = 0;
  int? lastBindIntervalMinutes;
  int? lastBindCycleFloorUtcMs;
  String? lastBoundPatientId;
  String? lastBoundCycleId;
  String? lastBoundToken;
  final List<String> callLog = <String>[];
  String pullSyncMode = 'initial_backfill';
  int runNowCalls = 0;
  int clearCalls = 0;
  Map<String, dynamic> statusResponse;
  List<Map<String, dynamic>> pullRecords;

  _FakeUnifiedChannelClient({
    Map<String, dynamic>? statusResponse,
    List<Map<String, dynamic>>? pullRecords,
  })  : statusResponse = statusResponse ??
            <String, dynamic>{
              'sdkStatus': 'available',
              'samsungHealthInstalled': true,
              'deviceTimezone': 'UTC',
              'hasAnyReadPermission': false,
              'hasBackgroundPermission': false,
              'metricPermissions': <String, bool>{},
              'workerStatus': <String, dynamic>{
                'scheduled': true,
                'bufferedRecordCount': 0,
              },
            },
        pullRecords = pullRecords ?? <Map<String, dynamic>>[];

  @override
  Future<bool> bindHealthMetricsSession({
    required String patientId,
    required String cycleId,
    required String apiBaseUrl,
    required String accessToken,
    int? cycleFloorUtcMs,
    int intervalMinutes = 60,
    bool schedulePeriodic = true,
  }) async {
    bindCalls++;
    lastBoundPatientId = patientId;
    lastBoundCycleId = cycleId;
    lastBoundToken = accessToken;
    lastBindIntervalMinutes = intervalMinutes;
    lastBindCycleFloorUtcMs = cycleFloorUtcMs;
    callLog.add('bind:$cycleId');
    return true;
  }

  @override
  Future<Map<String, dynamic>> getHealthMetricsSyncStatus() async =>
      <String, dynamic>{'targetIntervalMinutes': 60};

  @override
  Future<Map<String, dynamic>> requestSamsungDataPermissions() async =>
      <String, dynamic>{'available': true, 'grantedCount': 13};

  @override
  Future<bool> runHealthMetricsSyncNow({int delaySeconds = 0}) async {
    runNowCalls++;
    return true;
  }

  @override
  Future<Map<String, dynamic>> getWellnessSyncStatus() async => statusResponse;

  @override
  Future<Map<String, dynamic>> requestWellnessPermissions() async =>
      statusResponse;

  @override
  Future<Map<String, dynamic>> pullIncrementalChanges({
    String? changesToken,
    String? previousGrantedTypesSignature,
    int fallbackLookbackHours = 48,
    String? patientId,
  }) async =>
      <String, dynamic>{
        'sdkStatus': 'available',
        'syncMode': pullSyncMode,
        'deviceTimezone': 'UTC',
        'nextChangesToken': 'tok_1',
        'grantedTypesSignature': 'distance,floors_climbed,hydration,nutrition,weight',
        'records': pullRecords,
        'deletedRecordIds': <String>[],
        'upsertedRecordIds': <String>[],
      };

  @override
  Future<bool> scheduleBackgroundSync({
    required String patientId,
    int intervalMinutes = 60,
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
      <String, dynamic>{
        'patientMatched': false,
        'records': <Map<String, dynamic>>[],
        'deletedRecordIds': <String>[],
        'upsertedRecordIds': <String>[],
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
    clearCalls++;
    callLog.add('clear');
    return true;
  }

  @override
  Future<bool> runBackgroundWorkerNow({
    required String patientId,
    String? seedChangesToken,
    String? seedGrantedSignature,
  }) async =>
      true;
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  group('HR-04 Phase 3 — Encrypted VitalsSyncQueue Snapshot & Migration', () {
    test('persists snapshot strictly in FlutterSecureStorage with ZERO plaintext SharedPreferences', () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      final secure = _InMemorySecureStorage();
      final client = AegisApiClient(
        baseUrl: 'https://test.aegis.local',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final queue = VitalsSyncQueue(
        apiClient: client,
        activeCycleId: 'cyc_sec_1',
        activePatientId: 'pat_sec_1',
        enforcePatientIsolation: true,
        snapshotStorage: SecureVitalsQueueStorage(
          secureStorage: secure,
          forceSecureInTest: true,
        ),
      );
      await queue.init();

      await queue.enqueue(
        HealthMeasurement(
          timestamp: DateTime.utc(2026, 11, 11, 9, 0),
          pulse: 68,
          source: HealthDataSource.watchSensor,
        ),
        cycleId: 'cyc_sec_1',
      );

      // Encrypted secure store holds snapshot; plaintext SharedPreferences has ZERO PHI!
      expect(secure.store.containsKey(SecureVitalsQueueStorage.snapshotKey), isTrue);
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.getString(SecureVitalsQueueStorage.snapshotKey), isNull);

      // Fresh queue instance restores from encrypted storage cleanly
      final queue2 = VitalsSyncQueue(
        apiClient: client,
        activePatientId: 'pat_sec_1',
        enforcePatientIsolation: true,
        snapshotStorage: SecureVitalsQueueStorage(
          secureStorage: secure,
          forceSecureInTest: true,
        ),
      );
      await queue2.init();
      expect(queue2.pendingCount, 1);
      expect(queue2.pendingItems.first.dto.pulse, 68);
    });

    test('migrates legacy plaintext SharedPreferences snapshot to encrypted storage and scrubs plaintext', () async {
      final legacySnapshot = <String, dynamic>{
        'version': 2,
        'active_cycle_id': 'cyc_mig_1',
        'active_patient_id': 'pat_mig_1',
        'event_counter': 3,
        'pending': <Map<String, dynamic>>[
          <String, dynamic>{
            'event_id': 'ev_legacy_1',
            'idempotency_key': 'idem_legacy_1',
            'cycle_id': 'cyc_mig_1',
            'patient_id': 'pat_mig_1',
            'enqueued_at': '2026-11-11T08:00:00.000Z',
            'retry_count': 0,
            'is_quarantined': false,
            'dto': <String, dynamic>{
              'cycle_id': 'cyc_mig_1',
              'measured_at': '2026-11-11T08:00:00.000Z',
              'source': 'watch_sensor',
              'pulse': 71,
              'is_simulated': false,
              'is_historical': false,
            },
          },
        ],
        'quarantine': <Map<String, dynamic>>[],
      };
      SharedPreferences.setMockInitialValues(<String, Object>{
        SecureVitalsQueueStorage.snapshotKey: json.encode(legacySnapshot),
      });

      final secure = _InMemorySecureStorage();
      final client = AegisApiClient(
        baseUrl: 'https://test.aegis.local',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final queue = VitalsSyncQueue(
        apiClient: client,
        activePatientId: 'pat_mig_1',
        enforcePatientIsolation: true,
        snapshotStorage: SecureVitalsQueueStorage(
          secureStorage: secure,
          forceSecureInTest: true,
        ),
      );
      await queue.init();

      expect(queue.pendingCount, 1);
      expect(queue.pendingItems.first.dto.pulse, 71);
      // Migrated into secure storage AND scrubbed from plaintext SharedPreferences!
      expect(secure.store.containsKey(SecureVitalsQueueStorage.snapshotKey), isTrue);
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.getString(SecureVitalsQueueStorage.snapshotKey), isNull);
    });

    test('fail-closed on Keystore write error: rolls back memory and never falls back to plaintext', () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      final secure = _InMemorySecureStorage();
      final client = AegisApiClient(
        baseUrl: 'https://test.aegis.local',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final queue = VitalsSyncQueue(
        apiClient: client,
        activeCycleId: 'cyc_fc_1',
        activePatientId: 'pat_fc_1',
        enforcePatientIsolation: true,
        snapshotStorage: SecureVitalsQueueStorage(
          secureStorage: secure,
          forceSecureInTest: true,
        ),
      );
      await queue.init();

      secure.failNextWrite = true;
      await expectLater(
        queue.enqueue(
          HealthMeasurement(
            timestamp: DateTime.utc(2026, 11, 11, 9, 15),
            pulse: 75,
            source: HealthDataSource.watchSensor,
          ),
          cycleId: 'cyc_fc_1',
        ),
        throwsA(isA<VitalsQueuePersistenceException>()),
      );

      expect(queue.pendingCount, 0);
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.getString(SecureVitalsQueueStorage.snapshotKey), isNull);
    });
  });

  group('HR-04 Phase 3 — Unified 60m Session Binding & Extended HC Fallback Mapping', () {
    test('binds unified 60m session even when HC permissions are absent (Samsung Data SDK primary)', () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      VaultService.resetWriteQueueForTesting();
      AuthSessionManager.resetActiveInstancesForTesting();
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);

      final apiClient = AegisApiClient(
        baseUrl: 'https://api.aegis.test',
        client: MockClient((request) async {
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cyc_u_1',
                'patient_id': 'pat_u_1',
                'status': 'active',
                'created_at': '2026-11-10T00:00:00Z',
              }),
              200,
            );
          }
          return http.Response('{}', 200);
        }),
      );
      String buildTestJwt(String patientId) {
        final header = base64Url.encode(utf8.encode('{"alg":"HS256","typ":"JWT"}')).replaceAll('=', '');
        final payload = base64Url
            .encode(
              utf8.encode(
                json.encode({
                  'sub': patientId,
                  'device_id': 'dev_u_1',
                  'exp': DateTime.now().toUtc().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/ 1000,
                }),
              ),
            )
            .replaceAll('=', '');
        return '$header.$payload.sig_mock';
      }

      final tokenStorage = InMemoryAuthTokenStorage();
      final jwtToken = buildTestJwt('pat_u_1');
      final testSession = AuthSession(
        accessToken: jwtToken,
        refreshToken: 'ref_hr04_test_token',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        patientId: 'pat_u_1',
        deviceId: 'dev_u_1',
        scope: 'vitals:read vitals:write cycle:read reports:read',
      );
      await tokenStorage.saveSession(testSession);

      final authMgr = AuthSessionManager(
        apiClient: apiClient,
        storage: tokenStorage,
      );
      authMgr.setSessionForTesting(
        testSession,
        status: AuthSessionStatus.authenticated,
      );

      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: authMgr,
      );
      await vault.initFuture;

      final monitor = VitalsMonitorService(TimeService(), vault);
      monitor.bindApiClient(apiClient);
      monitor.bindAuthSessionManager(authMgr);

      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authMgr,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      await syncQueue.resolveActiveCycle();

      final provider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: monitor,
        syncQueue: syncQueue,
      );

      final fakeChannel = _FakeUnifiedChannelClient();
      final hcSvc = HealthConnectSyncService(
        channelClient: fakeChannel,
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: provider,
        syncQueue: syncQueue,
        authSessionManager: authMgr,
        nowProvider: () => DateTime.utc(2026, 11, 11, 10, 0),
      );

      await hcSvc.onActiveSessionReady(force: true);

      expect(fakeChannel.bindCalls, 1);
      expect(fakeChannel.lastBoundPatientId, 'pat_u_1');
      expect(fakeChannel.lastBoundCycleId, 'cyc_u_1');
      expect(fakeChannel.lastBoundToken, jwtToken);
      expect(fakeChannel.lastBindIntervalMinutes, 60);

      // Triggering controlled production worker sync works cleanly
      final ran = await hcSvc.runUnifiedHealthMetricsSyncNow(delaySeconds: 10);
      expect(ran, isTrue);
      expect(fakeChannel.runNowCalls, 1);

      hcSvc.dispose();
    });

    test('HIGH-3 NEO cycle rollover re-binds 60m worker with cycleFloorUtcMs even when HC returns no_permissions', () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      VaultService.resetWriteQueueForTesting();
      AuthSessionManager.resetActiveInstancesForTesting();
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);

      String serverCycle = 'cyc_neo_2';
      final apiClient = AegisApiClient(
        baseUrl: 'https://api.aegis.test',
        client: MockClient((request) async {
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': serverCycle,
                'patient_id': 'pat_neo_h3',
                'status': 'active',
                'created_at': '2026-11-11T00:00:00Z',
              }),
              200,
            );
          }
          return http.Response('{}', 200);
        }),
      );
      final header = base64Url.encode(utf8.encode('{"alg":"HS256","typ":"JWT"}')).replaceAll('=', '');
      final payload = base64Url
          .encode(utf8.encode(json.encode({
            'sub': 'pat_neo_h3',
            'device_id': 'dev_h3',
            'exp': DateTime.now().toUtc().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/ 1000,
          })))
          .replaceAll('=', '');
      final jwt = '$header.$payload.sig_mock';

      final tokenStorage = InMemoryAuthTokenStorage();
      final testSession = AuthSession(
        accessToken: jwt,
        refreshToken: 'ref_h3',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        patientId: 'pat_neo_h3',
        deviceId: 'dev_h3',
        scope: 'vitals:read vitals:write cycle:read reports:read',
      );
      await tokenStorage.saveSession(testSession);

      final authMgr = AuthSessionManager(apiClient: apiClient, storage: tokenStorage);
      authMgr.setSessionForTesting(testSession, status: AuthSessionStatus.authenticated);

      final vault = VaultService(storage: memoryVaultStorage, authSessionManager: authMgr);
      await vault.initFuture;
      // Seed prior Cycle 1 persisted state so syncNow() detects isCycleRollover == true
      await vault.writePatientScopedAuxState(
        'hc_sync_s3_v1',
        <String, dynamic>{'patient_id': 'pat_neo_h3', 'cycle_id': 'cyc_neo_1'},
        patientIdOverride: 'pat_neo_h3',
      );

      final monitor = VitalsMonitorService(TimeService(), vault);
      monitor.bindApiClient(apiClient);
      monitor.bindAuthSessionManager(authMgr);
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authMgr,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      await syncQueue.resolveActiveCycle();

      final provider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: monitor,
        syncQueue: syncQueue,
      );

      final fakeChannel = _FakeUnifiedChannelClient()..pullSyncMode = 'no_permissions';
      final hcSvc = HealthConnectSyncService(
        channelClient: fakeChannel,
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: provider,
        syncQueue: syncQueue,
        authSessionManager: authMgr,
        nowProvider: () => DateTime.utc(2026, 11, 11, 12, 0),
      );

      final res = await hcSvc.syncNow();
      expect(res.syncMode, 'no_permissions');
      // Critical HIGH-3 invariant: clear MUST be followed by immediate re-bind for cyc_neo_2 with cycleFloorUtcMs!
      expect(fakeChannel.callLog, <String>['clear', 'bind:cyc_neo_2']);
      expect(fakeChannel.lastBoundCycleId, 'cyc_neo_2');
      expect(fakeChannel.lastBindCycleFloorUtcMs, DateTime.utc(2026, 11, 11, 12, 0).millisecondsSinceEpoch);

      hcSvc.dispose();
    });
  });
}
