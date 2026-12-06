import 'dart:convert';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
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
import 'package:aegis_health/services/watch/wear_sensor_sync_service.dart';

String _jwt(String patientId) {
  final header = base64Url.encode(utf8.encode('{"alg":"HS256","typ":"JWT"}')).replaceAll('=', '');
  final payload = base64Url
      .encode(utf8.encode('{"sub":"$patientId","device_id":"dev_hr02","exp":4102444800}'))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

class _FakeWearChannel implements WearScenarioChannelClient {
  Future<void> Function(String method, Map<String, dynamic> args)? _handler;
  final List<Map<String, dynamic>> incomingBuffer = <Map<String, dynamic>>[];
  int _seq = 0;

  @override
  void setIncomingEventHandler(
    Future<void> Function(String method, Map<String, dynamic> args)? handler,
  ) {
    _handler = handler;
  }

  Future<void> emitBatch(List<Map<String, dynamic>> records) async {
    incomingBuffer.addAll(records);
    await _handler?.call('onWatchTelemetryAvailable', const <String, dynamic>{});
  }

  @override
  Future<Map<String, dynamic>> getTransportStatus() async => <String, dynamic>{
        'connected': true,
        'watch_model': 'SM-L500',
        'signing_cert_sha256': 'AA:BB',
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
      <String, dynamic>{'sent': true};

  bool ackCalled = false;

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({required String patientId}) async {
    _seq++;
    final copy = List<Map<String, dynamic>>.from(incomingBuffer);
    return <String, dynamic>{
      'patient_id': patientId,
      'snapshotSeq': _seq,
      'records': copy,
    };
  }

  @override
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  }) async {
    ackCalled = true;
    incomingBuffer.clear();
    return true;
  }

  @override
  Future<bool> applyBackendDirective({required String directiveJson}) async => true;

  @override
  Future<bool> notifyWorkoutConfirmationResolved({
    required String requestId,
    required bool isWorkout,
  }) async =>
      true;

  @override
  Future<String?> consumePendingAthenaDeepLink() async => null;
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('HR-02: Flutter eliminates local min() baseline, enforces 20..300 bounds, preserves critical guardrails, and isolates patient baseline', () async {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    final memVault = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVault);

    final vault = VaultService(storage: memVault);
    await vault.initFuture;
    vault.setActivePatientId('pat_hr02_a');

    final time = TimeService();
    final monitor = VitalsMonitorService(time, vault);
    monitor.setActivePatientId('pat_hr02_a');

    // 1. Default normal cadence is 5 minutes (300s), NOT 10 minutes
    expect(monitor.getRequiredIntervalMinutes(), 5);

    // 2. Without Backend directive, authoritative baseline is explicitly unavailable
    expect(monitor.authoritativeParametersAvailable, isFalse);
    expect(monitor.authoritativeBaselinePulse, isNull);
    expect(monitor.authoritativeBaselineSource, 'unavailable');

    // 3. Incoming low pulse 55 -> 90 MUST NOT create a local min() baseline or trigger a fake spike alert
    monitor.onNewPulseRead(55, source: 'watch_sensor');
    monitor.onNewPulseRead(90, source: 'watch_sensor');
    expect(monitor.authoritativeBaselinePulse, isNull);
    expect(monitor.currentState, AlertState.idle);

    // 4. Glitch bpm=15 is rejected BEFORE buffer or clinical alert
    final int bufLenBefore = monitor.pulseBuffer.length;
    monitor.onNewPulseRead(15, source: 'watch_sensor');
    expect(monitor.pulseBuffer.length, bufLenBefore);
    expect(monitor.currentState, AlertState.idle);

    // 5. Hard critical guardrail (>= 140) STILL works even when authoritative baseline is unavailable
    monitor.onNewPulseRead(145, source: 'watch_sensor');
    expect(monitor.currentState, AlertState.waitingUserResponse);

    // Reset back to idle and sync authoritative baseline from Backend directive
    monitor.setActivePatientId('pat_hr02_b');
    expect(monitor.authoritativeParametersAvailable, isFalse);
    expect(monitor.authoritativeBaselinePulse, isNull);

    monitor.syncAuthoritativeMonitoringParameters(
      referenceBaselineBpm: 77,
      referenceBaselineSource: 'authoritative_clinical_baseline',
      authoritativeParametersAvailable: true,
    );
    expect(monitor.authoritativeParametersAvailable, isTrue);
    expect(monitor.authoritativeBaselinePulse, 77);
    expect(monitor.baselinePulse, 77);
    expect(monitor.authoritativeBaselineSource, 'authoritative_clinical_baseline');

    // 6. Incoming readings NEVER overwrite authoritative baseline
    monitor.onNewPulseRead(62, source: 'watch_sensor');
    monitor.onNewPulseRead(95, source: 'watch_sensor');
    expect(monitor.authoritativeBaselinePulse, 77);
    expect(monitor.baselinePulse, 77);

    // 7. Switching patient clears authoritative baseline cleanly
    monitor.setActivePatientId('pat_hr02_c');
    expect(monitor.authoritativeParametersAvailable, isFalse);
    expect(monitor.authoritativeBaselinePulse, isNull);
    expect(monitor.authoritativeBaselineSource, 'unavailable');

    monitor.dispose();
  });

  test('HR-02: WearSensorSyncService syncs authoritative baseline, keeps 5-min scheduled_batch intact, preserves diagnostics, and rejects bpm=15', () async {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    final DateTime nowUtc = DateTime.utc(2026, 12, 6, 12, 0, 0);
    final List<Map<String, dynamic>> postedBatches = <Map<String, dynamic>>[];

    final mockHttp = MockClient((http.Request req) async {
      if (req.url.path.endsWith('/api/v1/cycle/current')) {
        return http.Response(
          jsonEncode(<String, dynamic>{
            'cycle_id': 'cyc_hr02_f1',
            'patient_id': 'pat_hr02_f1',
            'status': 'active',
            'created_at': '2026-12-06T09:00:00Z',
          }),
          200,
        );
      }
      if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
        return http.Response(
          jsonEncode(<String, dynamic>{
            'cycle_id': 'cyc_hr02_f1',
            'mode': 'normal',
            'hr_upload_cadence_seconds': 300,
            'hr_observation_enabled': true,
            'authoritative_baseline_bpm': 77,
            'authoritative_baseline_source': 'authoritative_clinical_baseline',
            'authoritative_baseline_origin': 'samsung_health_24h_median',
            'authoritative_parameters_available': true,
            'observation_thresholds': <String, dynamic>{
              'min_bpm': 48,
              'max_bpm': 115,
              'spike_delta_bpm': 25,
              'critical_low_bpm': 40,
              'critical_high_bpm': 140,
              'source': 'pro',
              'reference_baseline_bpm': 77,
              'reference_baseline_source': 'authoritative_clinical_baseline',
              'reference_baseline_origin': 'samsung_health_24h_median',
              'authoritative_parameters_available': true,
            },
            'generated_at_utc': nowUtc.toIso8601String(),
          }),
          200,
        );
      }
      if (req.url.path.endsWith('/api/v1/vitals/batch')) {
        postedBatches.add(jsonDecode(req.body) as Map<String, dynamic>);
        return http.Response(
          jsonEncode(<String, dynamic>{
            'status': 'success',
            'recorded_count': 2,
            'deduplicated_count': 0,
          }),
          201,
        );
      }
      return http.Response('{}', 200);
    });

    final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8099', client: mockHttp);
    final memVault = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(memVault);
    final tokenStorage = InMemoryAuthTokenStorage();
    final session = AuthSession(
      deviceId: 'dev_hr02',
      patientId: 'pat_hr02_f1',
      accessToken: _jwt('pat_hr02_f1'),
      refreshToken: 'ref_hr02',
      expiresIn: 3600,
      expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
      refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
      scope: 'vitals:read vitals:write cycle:read reports:read',
    );
    await tokenStorage.saveSession(session);
    final authManager = AuthSessionManager(apiClient: apiClient, storage: tokenStorage);
    authManager.setSessionForTesting(session, status: AuthSessionStatus.authenticated);

    final vault = VaultService(storage: memVault, authSessionManager: authManager);
    await vault.initFuture;
    final time = TimeService();
    final monitor = VitalsMonitorService(time, vault, authSessionManager: authManager, apiClient: apiClient);
    final syncQueue = VitalsSyncQueue(
      apiClient: apiClient,
      authSessionManager: authManager,
      enforcePatientIsolation: true,
    );
    await syncQueue.init();
    await syncQueue.resolveActiveCycle();
    final healthProvider = HealthDataProvider(
      vaultService: vault,
      vitalsMonitorService: monitor,
      syncQueue: syncQueue,
    );
    final channel = _FakeWearChannel();
    final wearSync = WearSensorSyncService(
      apiClient: apiClient,
      vaultService: vault,
      healthDataProvider: healthProvider,
      syncQueue: syncQueue,
      authSessionManager: authManager,
      vitalsMonitorService: monitor,
      channelClient: channel,
      enableLiveMedicalTriggers: true,
      nowProvider: () => nowUtc,
    );

    await wearSync.syncMonitoringDirectiveFromBackend();
    expect(monitor.authoritativeParametersAvailable, isTrue);
    expect(monitor.authoritativeBaselinePulse, 77);
    expect(monitor.authoritativeBaselineSource, 'authoritative_clinical_baseline');

    // Emit a routine 5-minute scheduled_batch where earliest reading is 295s old (would be demoted under old 180s rule!)
    // plus an invalid bpm=15 glitch that MUST be rejected before enqueueing.
    final int tStart = nowUtc.subtract(const Duration(seconds: 295)).millisecondsSinceEpoch;
    final int tEnd = nowUtc.subtract(const Duration(seconds: 2)).millisecondsSinceEpoch;
    await channel.emitBatch(<Map<String, dynamic>>[
      <String, dynamic>{
        'record_id': 'wsdk:hr:p:early:74',
        'metric_type': 'heart_rate',
        'measured_at_utc_ms': tStart,
        'pulse_bpm': 74,
        'sensor_status_code': 1,
        'sensor_quality': 'valid',
        'delivery_mode': 'delayed_batch',
        'batch_delivery_mode': 'scheduled_batch',
        'batch_id': 'batch_hr02_001',
        'monitoring_mode': 'normal',
        'planned_cadence_seconds': 300,
        'scheduler_delay_ms': 420,
        'sdk_callback_delay_ms': 110,
        'watch_to_phone_delay_ms': 85,
        'received_at_utc_ms': nowUtc.subtract(const Duration(milliseconds: 200)).millisecondsSinceEpoch,
      },
      <String, dynamic>{
        'record_id': 'wsdk:hr:p:glitch:15',
        'metric_type': 'heart_rate',
        'measured_at_utc_ms': tStart + 5000,
        'pulse_bpm': 15,
        'sensor_status_code': 1,
        'sensor_quality': 'valid',
        'batch_delivery_mode': 'scheduled_batch',
        'batch_id': 'batch_hr02_001',
      },
      <String, dynamic>{
        'record_id': 'wsdk:hr:p:tail:82',
        'metric_type': 'heart_rate',
        'measured_at_utc_ms': tEnd,
        'pulse_bpm': 82,
        'sensor_status_code': 1,
        'sensor_quality': 'valid',
        'delivery_mode': 'live',
        'batch_delivery_mode': 'scheduled_batch',
        'batch_id': 'batch_hr02_001',
        'monitoring_mode': 'normal',
        'planned_cadence_seconds': 300,
        'scheduler_delay_ms': 420,
        'sdk_callback_delay_ms': 110,
        'watch_to_phone_delay_ms': 85,
        'received_at_utc_ms': nowUtc.subtract(const Duration(milliseconds: 200)).millisecondsSinceEpoch,
      },
    ]);

    await syncQueue.flush();
    expect(postedBatches, isNotEmpty);
    final List<dynamic> items = postedBatches.last['measurements'] as List<dynamic>;
    // Only the 2 technically valid items (74 and 82) were queued; bpm=15 was rejected!
    expect(items.length, 2);
    for (final dynamic item in items) {
      final Map<String, dynamic> m = item as Map<String, dynamic>;
      expect(m['ingestion_mode'], 'scheduled_batch');
      expect(m['is_historical'], isFalse);
      final Map<String, dynamic> meta = m['raw_metadata'] as Map<String, dynamic>;
      expect(meta['batch_id'], 'batch_hr02_001');
      expect(meta['scheduler_delay_ms'], 420);
      expect(meta['sdk_callback_delay_ms'], 110);
      expect(meta['watch_to_phone_delay_ms'], 85);
      expect(meta['phone_received_at_utc'], isNotNull);
    }
    expect(channel.ackCalled, isTrue);

    wearSync.dispose();
    syncQueue.dispose();
    monitor.dispose();
    apiClient.close();
  });
}
