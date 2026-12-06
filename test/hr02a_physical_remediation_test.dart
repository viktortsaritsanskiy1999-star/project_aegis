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
      .encode(utf8.encode('{"sub":"$patientId","device_id":"dev_hr02a","exp":4102444800}'))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

class _FakeHr02aWearChannel implements WearScenarioChannelClient {
  Future<void> Function(String method, Map<String, dynamic> args)? _handler;
  final List<Map<String, dynamic>> buffer = <Map<String, dynamic>>[];
  int _seq = 0;
  int ackCalls = 0;
  int lastAckedSeq = 0;

  @override
  void setIncomingEventHandler(
    Future<void> Function(String method, Map<String, dynamic> args)? handler,
  ) {
    _handler = handler;
  }

  Future<void> emitUploadedBatch(List<Map<String, dynamic>> records) async {
    buffer.addAll(records);
    _seq++;
    await _handler?.call('onWatchTelemetryAvailable', <String, dynamic>{'addedCount': records.length});
  }

  Future<void> emitNativeBackendDirective(Map<String, dynamic> directive) async {
    await _handler?.call(
      'onBackendMonitoringDirective',
      <String, dynamic>{'directiveJson': jsonEncode(directive)},
    );
  }

  int pendingBackgroundUploadCount = 0;
  int bindPatientRelayCalls = 0;

  @override
  Future<Map<String, dynamic>> getTransportStatus() async => <String, dynamic>{
        'available': true,
        'watchLiveConnected': true,
        'lastWatchModel': 'SM-L500',
        'pendingBackgroundUploadCount': pendingBackgroundUploadCount,
        'monitoringDegraded': false,
      };

  @override
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  }) async {
    bindPatientRelayCalls++;
    return <String, dynamic>{'bound': true};
  }

  @override
  Future<bool> clearPatientRelay() async => true;

  @override
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int cadenceSeconds = 300,
    int ttlSeconds = 300,
  }) async =>
      <String, dynamic>{'sent': true};

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({required String patientId}) async {
    return <String, dynamic>{
      'snapshotSeq': _seq,
      'records': List<Map<String, dynamic>>.from(buffer),
    };
  }

  @override
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  }) async {
    ackCalls++;
    lastAckedSeq = snapshotSeq;
    buffer.clear();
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

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
  });

  test(
    'HR-02A Task 2: 1210 measurements already uploaded by WearBackgroundUploadWorker cause ZERO VitalsSyncQueue re-enqueues, ZERO duplicate HTTP POSTs, and preserve Manual + Health Connect',
    () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      final nowUtc = DateTime.utc(2026, 12, 6, 15, 0, 0);
      int vitalsBatchHttpPosts = 0;
      final List<Map<String, dynamic>> postedBatches = <Map<String, dynamic>>[];

      final mockHttp = MockClient((http.Request req) async {
        if (req.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            jsonEncode(<String, dynamic>{
              'cycle_id': 'cyc_hr02a_01',
              'patient_id': 'pat_hr02a_01',
              'status': 'active',
              'created_at': '2026-12-06T12:00:00Z',
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/monitoring/directive')) {
          return http.Response(
            jsonEncode(<String, dynamic>{
              'cycle_id': 'cyc_hr02a_01',
              'mode': 'normal',
              'hr_upload_cadence_seconds': 300,
              'hr_observation_enabled': true,
              'authoritative_baseline_bpm': 77,
              'authoritative_baseline_source': 'authoritative_clinical_baseline',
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
                'authoritative_parameters_available': true,
              },
              'generated_at_utc': nowUtc.toIso8601String(),
            }),
            200,
          );
        }
        if (req.url.path.endsWith('/api/v1/vitals/batch')) {
          vitalsBatchHttpPosts++;
          final decoded = jsonDecode(req.body) as Map<String, dynamic>;
          postedBatches.add(decoded);
          final items = decoded['measurements'] as List;
          return http.Response(
            jsonEncode(<String, dynamic>{
              'cycle_id': 'cyc_hr02a_01',
              'total_received': items.length,
              'recorded_count': items.length,
              'deduplicated_count': 0,
              'persisted_count': items.length,
              'items': List.generate(
                items.length,
                (i) => <String, dynamic>{
                  'id': i + 1,
                  'cycle_id': 'cyc_hr02a_01',
                  'source': (items[i] as Map)['source'],
                  'is_simulated': false,
                  'is_historical': false,
                  'measured_at': (items[i] as Map)['measured_at'],
                  'ingested_at': nowUtc.toIso8601String(),
                  'status': 'recorded',
                },
              ),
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
        deviceId: 'dev_hr02a',
        patientId: 'pat_hr02a_01',
        accessToken: _jwt('pat_hr02a_01'),
        refreshToken: 'ref_hr02a',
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
      final channel = _FakeHr02aWearChannel();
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

      // Build exact 1,210-measurement payload matching physical Galaxy Watch8 run,
      // INCLUDING a transient 155 bpm peak at index 500 followed by 709 normal readings,
      // already confirmed uploaded to Backend by native WearBackgroundUploadWorker!
      final int startMs = nowUtc.subtract(const Duration(seconds: 1210)).millisecondsSinceEpoch;
      final List<Map<String, dynamic>> batch1210 = List.generate(1210, (i) {
        final ts = startMs + i * 1000;
        final bpm = (i == 500) ? 155 : (74 + (i % 12));
        return <String, dynamic>{
          'record_id': 'wsdk:hr:pat_hr02a_01:$ts:$bpm',
          'metric_type': 'heart_rate',
          'measured_at_utc_ms': ts,
          'pulse_bpm': bpm,
          'sensor_status_code': 1,
          'sensor_quality': 'valid',
          'delivery_mode': 'scheduled_batch',
          'batch_delivery_mode': 'scheduled_batch',
          'batch_id': 'wb_phys_${i ~/ 140}',
          'flush_cycle_id': 'fc_1_${startMs + 300000}',
          'active_session_id': 'null', // must be sanitized out!
          'uploaded_in_bg': true,
          'persisted_on_backend': true,
          'received_at_utc_ms': nowUtc.millisecondsSinceEpoch,
        };
      });

      final sw = Stopwatch()..start();
      await channel.emitUploadedBatch(batch1210);
      sw.stop();

      // 1. ZERO items added to VitalsSyncQueue, ZERO HTTP POSTs from Flutter!
      expect(syncQueue.pendingCount, 0);
      expect(vitalsBatchHttpPosts, 0);
      final prefs = await SharedPreferences.getInstance();
      final snapshotRaw = prefs.getString('aegis_vitals_sync_snapshot_v2');
      if (snapshotRaw != null) {
        final snap = jsonDecode(snapshotRaw) as Map<String, dynamic>;
        expect((snap['pending'] as List).length, 0);
      }

      // 2. HIGH-2: ZERO phantom local waitingUserResponse modal on already-Backend-analyzed peak,
      //    AND ALL 1,210 samples persisted intact into Vault (zero trailing samples dropped)!
      expect(monitor.currentState, AlertState.idle);
      final savedSamples = vault.getHeartRateSamples();
      expect(savedSamples.length, 1210);
      expect(wearSync.ingestedRecordCount, 1210);
      expect(healthProvider.latestMeasurement, isNotNull);
      expect(healthProvider.latestMeasurement!.pulse, 74 + (1209 % 12));
      expect(healthProvider.latestMeasurement!.metadata.containsKey('active_session_id'), isFalse);
      expect(channel.ackCalls, greaterThanOrEqualTo(1));
      expect(channel.buffer, isEmpty);

      // 2b. MEDIUM-6: Warm resume with pendingBackgroundUploadCount > 0 forces relay re-bind
      final bindsBefore = channel.bindPatientRelayCalls;
      channel.pendingBackgroundUploadCount = 140;
      await wearSync.onAppResumed();
      expect(channel.bindPatientRelayCalls, greaterThan(bindsBefore));
      channel.pendingBackgroundUploadCount = 0;

      // 3. Native-forwarded monitoring_directive updates Flutter monitor & degradation visibility
      await channel.emitNativeBackendDirective(<String, dynamic>{
        'cycle_id': 'cyc_hr02a_01',
        'mode': 'normal',
        'hr_upload_cadence_seconds': 300,
        'authoritative_baseline_bpm': 77,
        'authoritative_baseline_source': 'authoritative_clinical_baseline',
        'authoritative_parameters_available': true,
        'monitoring_degraded': true,
        'data_gap_summary': <String, dynamic>{
          'monitoring_degraded': true,
          'overflow_count': 42,
          'gap_from_utc_ms': startMs,
          'gap_to_utc_ms': startMs + 42000,
          'reason': 'watch_queue_capacity_exhausted',
        },
        'observation_thresholds': <String, dynamic>{
          'min_bpm': 48,
          'max_bpm': 115,
          'spike_delta_bpm': 25,
          'critical_low_bpm': 40,
          'critical_high_bpm': 140,
          'source': 'pro',
          'reference_baseline_bpm': 77,
          'reference_baseline_source': 'authoritative_clinical_baseline',
          'authoritative_parameters_available': true,
        },
        'generated_at_utc': nowUtc.add(const Duration(seconds: 1)).toIso8601String(),
      });
      expect(monitor.authoritativeBaselinePulse, 77);
      expect(wearSync.isMonitoringDegraded, isTrue);
      expect(wearSync.queueDegradation?['overflow_count'], 42);

      // 4. Manual measurement AND Health Connect ingestion STILL enqueue & flush normally!
      final manualOk = await healthProvider.dispatchManualInput(
        pulse: 84,
        systolic: 120,
        diastolic: 78,
        timestamp: nowUtc,
        note: 'manual_check',
      );
      expect(manualOk, isTrue);
      final hcOk = await healthProvider.ingestMeasurement(
        HealthMeasurement(
          timestamp: nowUtc.subtract(const Duration(minutes: 15)),
          pulse: 71,
          source: HealthDataSource.watchSensor,
          isSimulated: false,
          isHistorical: false,
          note: 'health_connect_hr',
          metadata: const <String, dynamic>{
            'ingestion_mode': 'sync_backfill',
            'external_record_id': 'hc_rec_001',
          },
        ),
        triggerLiveMonitoring: false,
        externalEventId: 'hc_rec_001',
      );
      expect(hcOk, isTrue);
      expect(syncQueue.pendingCount, 2);

      await syncQueue.flush();
      expect(vitalsBatchHttpPosts, 1);
      expect(syncQueue.pendingCount, 0);
      expect((postedBatches.single['measurements'] as List).length, 2);

      wearSync.dispose();
      syncQueue.dispose();
      monitor.dispose();
      apiClient.close();
    },
  );
}
