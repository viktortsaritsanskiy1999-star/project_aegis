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
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _FakeSyncChannelClient implements HealthConnectSyncChannelClient {
  Map<String, dynamic> statusResponse;
  Map<String, dynamic> permissionResponse;
  Map<String, dynamic> drainResponse;
  Map<String, dynamic> Function(
    String? token,
    String? sig,
    int lookbackHours,
    String? patientId,
  ) onPull;

  int scheduleCalls = 0;
  int cancelCalls = 0;
  int ackBufferCalls = 0;
  int clearPatientCalls = 0;
  int runWorkerNowCalls = 0;
  String? lastScheduledPatientId;
  String? lastScheduledSeedToken;
  int? lastAckSnapshotSeq;
  final List<String?> receivedPullTokens = [];

  _FakeSyncChannelClient({
    Map<String, dynamic>? statusResponse,
    Map<String, dynamic>? permissionResponse,
    Map<String, dynamic>? drainResponse,
    required this.onPull,
  })  : statusResponse = statusResponse ??
            <String, dynamic>{
              'sdkStatus': 'available',
              'samsungHealthInstalled': true,
              'deviceTimezone': 'Europe/Moscow',
              'hasAnyReadPermission': true,
              'hasBackgroundPermission': true,
              'metricPermissions': <String, bool>{
                'heart_rate': true,
                'oxygen_saturation': true,
                'sleep': true,
                'steps': true,
                'exercise': true,
                'active_calories': true,
                'background_read': true,
              },
              'workerStatus': <String, dynamic>{
                'scheduled': true,
                'bufferedRecordCount': 0,
              },
            },
        permissionResponse = permissionResponse ??
            <String, dynamic>{
              'hasAnyReadPermission': true,
              'hasBackgroundPermission': true,
              'metricPermissions': <String, bool>{
                'heart_rate': true,
                'sleep': true,
                'steps': true,
                'background_read': true,
              },
            },
        drainResponse = drainResponse ??
            <String, dynamic>{
              'patientMatched': false,
              'records': <Map<String, dynamic>>[],
              'deletedRecordIds': <String>[],
              'upsertedRecordIds': <String>[],
            };

  @override
  Future<Map<String, dynamic>> getWellnessSyncStatus() async => statusResponse;

  @override
  Future<Map<String, dynamic>> requestWellnessPermissions() async =>
      permissionResponse;

  @override
  Future<Map<String, dynamic>> pullIncrementalChanges({
    String? changesToken,
    String? previousGrantedTypesSignature,
    int fallbackLookbackHours = 48,
    String? patientId,
  }) async {
    receivedPullTokens.add(changesToken);
    return onPull(
      changesToken,
      previousGrantedTypesSignature,
      fallbackLookbackHours,
      patientId,
    );
  }

  @override
  Future<bool> scheduleBackgroundSync({
    required String patientId,
    int intervalMinutes = 30,
    String? seedChangesToken,
    String? seedGrantedSignature,
  }) async {
    scheduleCalls++;
    lastScheduledPatientId = patientId;
    lastScheduledSeedToken = seedChangesToken;
    return true;
  }

  @override
  Future<bool> cancelBackgroundSync() async {
    cancelCalls++;
    return true;
  }

  @override
  Future<Map<String, dynamic>> drainBackgroundBuffer({
    required String patientId,
  }) async =>
      drainResponse;

  @override
  Future<bool> acknowledgeBackgroundBuffer({
    required String patientId,
    required int snapshotSeq,
    String? nextChangesToken,
    String? nextGrantedSignature,
  }) async {
    ackBufferCalls++;
    lastAckSnapshotSeq = snapshotSeq;
    return true;
  }

  @override
  Future<bool> clearPatientBackgroundState() async {
    clearPatientCalls++;
    return true;
  }

  @override
  Future<bool> runBackgroundWorkerNow({
    required String patientId,
    String? seedChangesToken,
    String? seedGrantedSignature,
  }) async {
    runWorkerNowCalls++;
    return true;
  }
}

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_s3_s24',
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
            'type': 'access',
            'jti': 'jti_${DateTime.now().microsecondsSinceEpoch}',
            'scope': 'vitals:read vitals:write cycle:read reports:read',
            'scopes': ['vitals:read', 'vitals:write', 'cycle:read', 'reports:read'],
            'exp': DateTime.now().toUtc().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/ 1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.sig_mock';
}

Future<({
  AegisApiClient apiClient,
  AuthSessionManager authManager,
  VaultService vaultService,
  VitalsMonitorService vitalsMonitor,
  VitalsSyncQueue syncQueue,
  HealthDataProvider healthProvider,
  List<Map<String, dynamic>> postedBatches,
  List<Map<String, dynamic>> reconciledRequests,
  List<String> syncedTimezones,
})> _buildTestHarness({
  required String patientId,
  required String cycleId,
  bool failReconcileOnce = false,
}) async {
  SharedPreferences.setMockInitialValues({});
  VaultService.resetWriteQueueForTesting();
  AuthSessionManager.resetActiveInstancesForTesting();
  final memoryVaultStorage = InMemoryVaultStorage();
  VaultStorageService.setStorageForTesting(memoryVaultStorage);

  final postedBatches = <Map<String, dynamic>>[];
  final reconciledRequests = <Map<String, dynamic>>[];
  final syncedTimezones = <String>[];
  bool shouldFailReconcile = failReconcileOnce;

  final mockHttp = MockClient((request) async {
    final path = request.url.path;
    if (path == '/api/v1/cycle/current') {
      return http.Response(
        json.encode({
          'cycle_id': cycleId,
          'patient_id': patientId,
          'status': 'active',
          'created_at': '2026-10-18T00:00:00Z',
        }),
        200,
      );
    }
    if (path == '/api/v1/client/wellness/timezone' && request.method == 'PUT') {
      final body = json.decode(request.body) as Map<String, dynamic>;
      syncedTimezones.add(body['timezone'].toString());
      return http.Response(
        json.encode({
          'cycle_id': cycleId,
          'timezone': body['timezone'],
          'updated_at_utc': '2026-10-19T00:00:00Z',
        }),
        200,
      );
    }
    if (path == '/api/v1/vitals/sync-reconcile' && request.method == 'POST') {
      if (shouldFailReconcile) {
        shouldFailReconcile = false;
        return http.Response(json.encode({'detail': 'temporary error'}), 503);
      }
      final body = json.decode(request.body) as Map<String, dynamic>;
      reconciledRequests.add(body);
      return http.Response(
        json.encode({
          'cycle_id': cycleId,
          'soft_deleted_count': (body['deleted_record_ids'] as List).length,
          'replaced_count': (body['replaced_record_ids'] as List).length,
        }),
        200,
      );
    }
    if (path == '/api/v1/vitals/batch' && request.method == 'POST') {
      final body = json.decode(request.body) as Map<String, dynamic>;
      postedBatches.add(body);
      final items = (body['measurements'] as List);
      return http.Response(
        json.encode({
          'cycle_id': cycleId,
          'total_received': items.length,
          'recorded_count': items.length,
          'deduplicated_count': 0,
          'items': List.generate(
            items.length,
            (i) => {
              'id': i + 1,
              'cycle_id': cycleId,
              'source': (items[i] as Map)['source'],
              'is_simulated': false,
              'is_historical': false,
              'measured_at': (items[i] as Map)['measured_at'],
              'ingested_at': '2026-10-19T00:00:00Z',
              'phase': (items[i] as Map)['phase'] ?? 'standby',
              'note': '',
              'status': 'recorded',
            },
          ),
        }),
        201,
      );
    }
    return http.Response(json.encode({'detail': 'not found: $path'}), 404);
  });

  final apiClient = AegisApiClient(
    baseUrl: 'http://127.0.0.1:8085',
    client: mockHttp,
  );
  final memoryAuthStorage = InMemoryAuthTokenStorage();
  final testSession = AuthSession(
    accessToken: _buildTestJwt(patientId: patientId),
    refreshToken: 'ref_s3_tok',
    expiresIn: 3600,
    expiresAt: DateTime.now().toUtc().add(const Duration(hours: 1)),
    refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: 'dev_s3_s24',
    scope: 'vitals:read vitals:write cycle:read reports:read',
  );
  await memoryAuthStorage.saveSession(testSession);

  final authManager = AuthSessionManager(
    apiClient: apiClient,
    storage: memoryAuthStorage,
  );
  authManager.setSessionForTesting(
    testSession,
    status: AuthSessionStatus.authenticated,
  );

  final vaultService = VaultService(
    storage: memoryVaultStorage,
    authSessionManager: authManager,
  );
  await vaultService.initFuture;

  final timeService = TimeService();
  final vitalsMonitor = VitalsMonitorService(timeService, vaultService);
  vitalsMonitor.bindApiClient(apiClient);
  vitalsMonitor.bindAuthSessionManager(authManager);

  final syncQueue = VitalsSyncQueue(
    apiClient: apiClient,
    authSessionManager: authManager,
    enforcePatientIsolation: true,
  );
  await syncQueue.init();
  await syncQueue.resolveActiveCycle();

  final healthProvider = HealthDataProvider(
    vaultService: vaultService,
    vitalsMonitorService: vitalsMonitor,
    syncQueue: syncQueue,
  );

  return (
    apiClient: apiClient,
    authManager: authManager,
    vaultService: vaultService,
    vitalsMonitor: vitalsMonitor,
    syncQueue: syncQueue,
    healthProvider: healthProvider,
    postedBatches: postedBatches,
    reconciledRequests: reconciledRequests,
    syncedTimezones: syncedTimezones,
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  tearDown(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
  });

  test(
    'S3-1: Initial backfill maps all metrics canonically, syncs timezone, schedules WorkManager, and NEVER triggers Mode 2',
    () async {
      final h = await _buildTestHarness(
        patientId: 'pat_s3_01',
        cycleId: 'cyc_s3_01',
      );
      final fixedNow = DateTime.utc(2026, 10, 19, 10, 0, 0);
      final recentTs = fixedNow.subtract(const Duration(seconds: 5)).millisecondsSinceEpoch;

      final fakeChannel = _FakeSyncChannelClient(
        onPull: (token, sig, lookback, pid) => <String, dynamic>{
          'sdkStatus': 'available',
          'syncMode': 'initial_backfill',
          'deviceTimezone': 'Europe/Moscow',
          'nextChangesToken': 'tok_v1_abc',
          'grantedTypesSignature': 'active_calories,exercise,heart_rate,oxygen_saturation,resting_heart_rate,sleep,steps',
          'tokenExpiredRecovered': false,
          'deletedRecordIds': <String>[],
          'upsertedRecordIds': <String>[],
          'records': <Map<String, dynamic>>[
            // Extreme recent pulse (172 bpm, 5s ago) with unknown Samsung Health metadata -> ZERO Mode 2!
            {
              'metricType': 'heart_rate',
              'hcRecordId': 'hc_hr_1',
              'sampleKey': 'hc:hr:hc_hr_1:$recentTs',
              'measuredAtEpochMs': recentTs,
              'lastModifiedEpochMs': recentTs,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'unknown',
              'deviceType': 'unknown',
              'hardwareOriginVerified': false,
              'pulse': 172,
              'workoutSessionId': 'hc:exercise:hc_ex_1',
              'workoutType': 'walking',
            },
            // Resting HR
            {
              'metricType': 'resting_heart_rate',
              'hcRecordId': 'hc_rhr_1',
              'sampleKey': 'hc:rhr:hc_rhr_1:${recentTs - 60000}',
              'measuredAtEpochMs': recentTs - 60000,
              'lastModifiedEpochMs': recentTs - 60000,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'hardwareOriginVerified': true,
              'pulse': 61,
            },
            // Sleep + stages
            {
              'metricType': 'sleep',
              'hcRecordId': 'hc_sleep_1',
              'sampleKey': 'hc:sleep:hc_sleep_1',
              'measuredAtEpochMs': fixedNow.subtract(const Duration(hours: 2)).millisecondsSinceEpoch,
              'lastModifiedEpochMs': fixedNow.subtract(const Duration(hours: 2)).millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'hardwareOriginVerified': true,
              'sleepStartEpochMs': fixedNow.subtract(const Duration(hours: 9, minutes: 30)).millisecondsSinceEpoch,
              'sleepEndEpochMs': fixedNow.subtract(const Duration(hours: 2)).millisecondsSinceEpoch,
              'sleepHours': 7.5,
              'deepHours': 1.5,
              'remHours': 1.8,
              'lightHours': 3.9,
              'awakeHours': 0.3,
              'awakeningsCount': 2,
            },
            // Incremental steps
            {
              'metricType': 'steps',
              'hcRecordId': 'hc_steps_1',
              'sampleKey': 'hc:steps:hc_steps_1',
              'measuredAtEpochMs': fixedNow.subtract(const Duration(minutes: 30)).millisecondsSinceEpoch,
              'lastModifiedEpochMs': fixedNow.subtract(const Duration(minutes: 30)).millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'hardwareOriginVerified': true,
              'steps': 2750,
              'windowStartEpochMs': fixedNow.subtract(const Duration(hours: 1)).millisecondsSinceEpoch,
              'windowEndEpochMs': fixedNow.subtract(const Duration(minutes: 30)).millisecondsSinceEpoch,
            },
            // Active calories
            {
              'metricType': 'active_calories',
              'hcRecordId': 'hc_cal_1',
              'sampleKey': 'hc:active_cal:hc_cal_1',
              'measuredAtEpochMs': fixedNow.subtract(const Duration(minutes: 20)).millisecondsSinceEpoch,
              'lastModifiedEpochMs': fixedNow.subtract(const Duration(minutes: 20)).millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'hardwareOriginVerified': true,
              'activeCaloriesKcal': 340.5,
            },
            // Manual entry in Health Connect -> MUST be attributed to manual_input (not watch_sensor!)
            {
              'metricType': 'blood_pressure',
              'hcRecordId': 'hc_bp_manual_1',
              'sampleKey': 'hc:bp:hc_bp_manual_1:${recentTs - 120000}',
              'measuredAtEpochMs': recentTs - 120000,
              'lastModifiedEpochMs': recentTs - 120000,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'manual_entry',
              'deviceType': 'unknown',
              'hardwareOriginVerified': false,
              'systolic': 121,
              'diastolic': 79,
            },
          ],
        },
      );

      final syncService = HealthConnectSyncService(
        channelClient: fakeChannel,
        apiClient: h.apiClient,
        vaultService: h.vaultService,
        healthDataProvider: h.healthProvider,
        syncQueue: h.syncQueue,
        authSessionManager: h.authManager,
        nowProvider: () => fixedNow,
      );

      final res = await syncService.syncNow();
      expect(res.performed, isTrue);
      expect(res.syncMode, 'initial_backfill');
      expect(res.enqueuedCount, 6);
      expect(res.timezoneSynced, isTrue);
      expect(h.syncedTimezones, ['Europe/Moscow']);
      expect(fakeChannel.scheduleCalls, 1);
      expect(fakeChannel.lastScheduledPatientId, 'pat_s3_01');
      expect(fakeChannel.lastScheduledSeedToken, 'tok_v1_abc');

      // Wait for async flush triggered by syncNow
      await Future<void>.delayed(const Duration(milliseconds: 50));
      await h.syncQueue.flush();

      // Mode 2 MUST remain completely idle despite 172 bpm 5s ago!
      expect(h.vitalsMonitor.currentState, AlertState.idle);

      // Verify serialized payload sent to Backend /api/v1/vitals/batch
      final sent = h.postedBatches
          .expand((b) => (b['measurements'] as List).cast<Map<String, dynamic>>())
          .toList();
      expect(sent.length, 6);

      final hrItem = sent.firstWhere((m) => m['pulse'] == 172);
      expect(hrItem['is_historical'], isFalse);
      expect(hrItem['ingestion_mode'], 'sync_backfill');
      expect(hrItem['phase'], 'workout');
      expect(hrItem['session_id'], isNull);
      expect((hrItem['raw_metadata'] as Map)['hardware_origin_verified'], isFalse);
      expect((hrItem['raw_metadata'] as Map)['workout_session_id'], 'hc:exercise:hc_ex_1');

      final rhrItem = sent.firstWhere((m) => m['pulse'] == 61);
      expect(rhrItem['phase'], 'resting');
      expect((rhrItem['raw_metadata'] as Map)['hardware_origin_verified'], isTrue);

      final sleepItem = sent.firstWhere(
        (m) => (m['raw_metadata'] as Map?)?.containsKey('sleep_hours') == true,
      );
      expect(sleepItem['pulse'], isNull);
      expect((sleepItem['raw_metadata'] as Map)['sleep_hours'], 7.5);
      expect((sleepItem['raw_metadata'] as Map)['deep_hours'], 1.5);
      expect((sleepItem['raw_metadata'] as Map)['event'], 'sleep_end');

      final calItem = sent.firstWhere(
        (m) => (m['raw_metadata'] as Map?)?.containsKey('extra_metrics') == true,
      );
      expect(
        ((calItem['raw_metadata'] as Map)['extra_metrics'] as Map)['active_calories_kcal']['value'],
        340.5,
      );

      final manualBp = sent.firstWhere((m) => m['systolic'] == 121);
      expect(manualBp['source'], 'manual_input');

      syncService.dispose();
    },
  );

  test(
    'S3-2: Incremental ChangesToken, DeletionChange/UpsertionChange reconciliation, background buffer drain & tokenExpired recovery',
    () async {
      final h = await _buildTestHarness(
        patientId: 'pat_s3_02',
        cycleId: 'cyc_s3_02',
        failReconcileOnce: true, // First reconcile returns 503 -> must persist & retry on next sync!
      );
      final fixedNow = DateTime.utc(2026, 10, 19, 12, 0, 0);
      final ts1 = fixedNow.subtract(const Duration(minutes: 10)).millisecondsSinceEpoch;
      final ts2 = fixedNow.subtract(const Duration(minutes: 5)).millisecondsSinceEpoch;

      int pullIndex = 0;
      final fakeChannel = _FakeSyncChannelClient(
        drainResponse: <String, dynamic>{
          'patientMatched': true,
          'snapshotSeq': 7,
          'changesToken': 'tok_from_worker',
          'grantedTypesSignature': 'steps',
          'deviceTimezone': 'Europe/Moscow',
          'deletedRecordIds': <String>['hc_del_worker_1'],
          'upsertedRecordIds': <String>[],
          'records': <Map<String, dynamic>>[
            {
              'metricType': 'steps',
              'hcRecordId': 'hc_steps_bg_1',
              'sampleKey': 'hc:steps:hc_steps_bg_1',
              'measuredAtEpochMs': ts1,
              'lastModifiedEpochMs': ts1,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'hardwareOriginVerified': true,
              'steps': 900,
            },
            // P1-4: Record buffered in worker, then deleted in foreground pull -> MUST NOT resurrect!
            {
              'metricType': 'steps',
              'hcRecordId': 'hc_del_fg_1',
              'sampleKey': 'hc:steps:hc_del_fg_1',
              'measuredAtEpochMs': ts1 + 1000,
              'lastModifiedEpochMs': ts1 + 1000,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'hardwareOriginVerified': true,
              'steps': 450,
            },
          ],
        },
        onPull: (token, sig, lookback, pid) {
          pullIndex++;
          if (pullIndex == 1 || pullIndex == 2) {
            return <String, dynamic>{
              'sdkStatus': 'available',
              'syncMode': 'incremental',
              'deviceTimezone': 'Europe/Moscow',
              'nextChangesToken': 'tok_v2',
              'grantedTypesSignature': 'steps',
              'tokenExpiredRecovered': false,
              'deletedRecordIds': <String>['hc_del_fg_1'],
              'upsertedRecordIds': <String>['hc_upsert_1'],
              'records': <Map<String, dynamic>>[
                {
                  'metricType': 'steps',
                  'hcRecordId': 'hc_upsert_1',
                  'sampleKey': 'hc:steps:hc_upsert_1',
                  'measuredAtEpochMs': ts2,
                  'lastModifiedEpochMs': ts2 + 5000,
                  'dataOrigin': 'com.sec.android.app.shealth',
                  'recordingMethod': 'automatically_recorded',
                  'deviceType': 'watch',
                  'hardwareOriginVerified': true,
                  'steps': 1500,
                },
              ],
            };
          }
          // Third pull simulates changesTokenExpired recovery!
          return <String, dynamic>{
            'sdkStatus': 'available',
            'syncMode': 'token_expired_fallback',
            'deviceTimezone': 'Europe/Moscow',
            'nextChangesToken': 'tok_recovered_v3',
            'grantedTypesSignature': 'steps',
            'tokenExpiredRecovered': true,
            'deletedRecordIds': <String>[],
            'upsertedRecordIds': <String>[],
            'records': <Map<String, dynamic>>[],
          };
        },
      );

      final syncService = HealthConnectSyncService(
        channelClient: fakeChannel,
        apiClient: h.apiClient,
        vaultService: h.vaultService,
        healthDataProvider: h.healthProvider,
        syncQueue: h.syncQueue,
        authSessionManager: h.authManager,
        nowProvider: () => fixedNow,
      );

      // Run 1: peeks worker buffer (passing tok_from_worker to pull), hits 503 on reconcile ->
      // P1-1: holds back hc_upsert_1 & holds changesToken at tok_from_worker!
      // P1-2: does NOT acknowledge worker buffer!
      // P1-4: drops hc_del_fg_1 so it is NEVER enqueued/resurrected!
      final r1 = await syncService.syncNow();
      expect(r1.performed, isTrue);
      expect(r1.enqueuedCount, 1); // ONLY hc_steps_bg_1 (hc_del_fg_1 dropped; hc_upsert_1 held back!)
      expect(fakeChannel.receivedPullTokens.first, 'tok_from_worker');
      expect(fakeChannel.ackBufferCalls, 0); // P1-2: NOT acknowledged while reconcile failed!
      expect(fakeChannel.lastScheduledSeedToken, 'tok_from_worker'); // P1-1: token NOT advanced!
      expect(h.reconciledRequests, isEmpty); // Failed with 503 -> retained in encrypted Vault

      // Run 2 (reconnect): reconcile succeeds FIRST, then hc_upsert_1 is enqueued, token advances to tok_v2,
      // and worker buffer IS acknowledged with snapshotSeq=7!
      final r2 = await syncService.syncNow();
      expect(r2.performed, isTrue);
      expect(r2.reconciledCount, 3); // hc_del_worker_1 + hc_del_fg_1 + hc_upsert_1
      expect(h.reconciledRequests.length, 1);
      expect(
        Set<String>.from(h.reconciledRequests.first['deleted_record_ids'] as List),
        {'hc_del_worker_1', 'hc_del_fg_1'},
      );
      expect(
        Set<String>.from(h.reconciledRequests.first['replaced_record_ids'] as List),
        {'hc_upsert_1'},
      );
      expect(fakeChannel.ackBufferCalls, 1);
      expect(fakeChannel.lastAckSnapshotSeq, 7);
      expect(fakeChannel.lastScheduledSeedToken, 'tok_v2');

      // Clear worker drain for Run 3 (simulates post-ack empty buffer) & verify tokenExpired recovery
      fakeChannel.drainResponse = <String, dynamic>{
        'patientMatched': true,
        'snapshotSeq': 7,
        'changesToken': 'tok_v2',
        'records': <Map<String, dynamic>>[],
        'deletedRecordIds': <String>[],
        'upsertedRecordIds': <String>[],
      };

      final r3 = await syncService.syncNow();
      expect(r3.performed, isTrue);
      expect(r3.tokenExpiredRecovered, isTrue);
      expect(fakeChannel.lastScheduledSeedToken, 'tok_recovered_v3');

      syncService.dispose();
    },
  );

  test(
    'S3-3: Patient switch cancels WorkManager, clears native buffer, and isolates per-patient encrypted ChangesToken',
    () async {
      final h = await _buildTestHarness(
        patientId: 'pat_s3_alpha',
        cycleId: 'cyc_s3_alpha',
      );
      final fixedNow = DateTime.utc(2026, 10, 19, 14, 0, 0);

      final fakeChannel = _FakeSyncChannelClient(
        onPull: (token, sig, lookback, pid) => <String, dynamic>{
          'sdkStatus': 'available',
          'syncMode': 'initial_backfill',
          'deviceTimezone': 'UTC',
          'nextChangesToken': 'tok_alpha_secret',
          'grantedTypesSignature': 'steps',
          'records': <Map<String, dynamic>>[],
          'deletedRecordIds': <String>[],
          'upsertedRecordIds': <String>[],
        },
      );

      final syncService = HealthConnectSyncService(
        channelClient: fakeChannel,
        apiClient: h.apiClient,
        vaultService: h.vaultService,
        healthDataProvider: h.healthProvider,
        syncQueue: h.syncQueue,
        authSessionManager: h.authManager,
        nowProvider: () => fixedNow,
      );

      await syncService.syncNow();
      expect(fakeChannel.lastScheduledSeedToken, 'tok_alpha_secret');

      // Patient switch / logout -> MUST clear native background state & in-memory state
      await syncService.resetForPatientSwitch();
      expect(fakeChannel.clearPatientCalls, 1);
      expect(syncService.state.backgroundSyncScheduled, isFalse);
      expect(syncService.state.lastSyncAtUtc, isNull);

      // Patient B's encrypted Vault aux state MUST be empty (zero token leakage from Patient A!)
      final patBState = await h.vaultService.readPatientScopedAuxState(
        'hc_sync_s3_v1',
        patientIdOverride: 'pat_s3_beta',
      );
      expect(patBState, isEmpty);

      syncService.dispose();
    },
  );
}
