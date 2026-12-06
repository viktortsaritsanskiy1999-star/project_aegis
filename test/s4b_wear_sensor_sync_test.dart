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
import 'package:aegis_health/services/watch/watch_connection_state.dart';
import 'package:aegis_health/services/watch/wear_sensor_sync_service.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _FakeWearTransportClient implements WearTransportChannelClient {
  Future<void> Function(String method, Map<String, dynamic> args)? _handler;
  bool watchLiveConnected = true;
  int snapshotSeq = 0;
  final List<Map<String, dynamic>> buffer = <Map<String, dynamic>>[];
  final List<Map<String, dynamic>> sentCommands = <Map<String, dynamic>>[];
  final List<Map<String, dynamic>> relayBindings = <Map<String, dynamic>>[];
  int clearCalls = 0;
  int ackedSeq = 0;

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
        'applicationId': 'com.hai.aegis',
        'signingCertSha256': 'AA:BB:CC',
        'watchLiveConnected': watchLiveConnected,
        'capableWatchNodes': watchLiveConnected
            ? <Map<String, dynamic>>[
                <String, dynamic>{
                  'id': 'node_watch8',
                  'displayName': 'Galaxy Watch8 Classic',
                  'isNearby': true,
                }
              ]
            : const <Map<String, dynamic>>[],
        'lastWatchModel': 'SM-L500',
      };

  @override
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  }) async {
    relayBindings.add(<String, dynamic>{
      'patientId': patientId,
      'apiBaseUrl': apiBaseUrl,
      'accessToken': accessToken,
      'cycleId': cycleId,
    });
    return <String, dynamic>{'bound': true, 'patientChanged': false};
  }

  @override
  Future<bool> clearPatientRelay() async {
    clearCalls++;
    buffer.clear();
    return true;
  }

  @override
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int cadenceSeconds = 60,
    int ttlSeconds = 300,
  }) async {
    final cmd = <String, dynamic>{
      'commandId': 'cmd_${sentCommands.length + 1}',
      'commandType': commandType,
      'cadenceSeconds': cadenceSeconds,
      'ttlSeconds': ttlSeconds,
      'sent': true,
    };
    sentCommands.add(cmd);
    return cmd;
  }

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({
    required String patientId,
  }) async {
    return <String, dynamic>{
      'snapshotSeq': snapshotSeq,
      'records': List<Map<String, dynamic>>.from(buffer),
    };
  }

  @override
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  }) async {
    if (snapshotSeq == this.snapshotSeq) {
      ackedSeq = snapshotSeq;
      buffer.clear();
      return true;
    }
    return false;
  }
}

String _buildTestJwt({required String patientId}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(
        utf8.encode(
          json.encode({
            'sub': patientId,
            'patient_id': patientId,
            'device_id': 'dev_s4b_s24',
            'did': 'dev_s4b_s24',
            'type': 'access',
            'jti': 'jti_${DateTime.now().microsecondsSinceEpoch}',
            'scope': 'vitals:read vitals:write cycle:read reports:read',
            'scopes': ['vitals:read', 'vitals:write', 'cycle:read', 'reports:read'],
            'exp': DateTime.now()
                    .toUtc()
                    .add(const Duration(hours: 2))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.sig_mock';
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
  });

  test(
    'S4-B: ingests live HR/IBI + SpO2, separates delayed_batch, labels RMSSD non-clinical, zero Mode 2 trigger',
    () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      VaultService.resetWriteQueueForTesting();
      AuthSessionManager.resetActiveInstancesForTesting();
      final memoryVaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);

      final postedBatches = <Map<String, dynamic>>[];
      final nowUtc = DateTime.utc(2026, 12, 4, 16, 30, 0);

      final mockHttp = MockClient((req) async {
        if (req.url.path == '/api/v1/cycle/current') {
          return http.Response(
            jsonEncode(<String, dynamic>{
              'cycle_id': 'cyc_s4b_01',
              'patient_id': 'pat_s4b_01',
              'status': 'active',
              'created_at': '2026-12-03T10:00:00Z',
            }),
            200,
          );
        }
        if (req.url.path == '/api/v1/vitals/batch') {
          final body = jsonDecode(req.body) as Map<String, dynamic>;
          postedBatches.add(body);
          final items = body['measurements'] as List;
          return http.Response(
            jsonEncode(<String, dynamic>{
              'cycle_id': 'cyc_s4b_01',
              'total_received': items.length,
              'recorded_count': items.length,
              'deduplicated_count': 0,
              'items': List.generate(
                items.length,
                (i) => <String, dynamic>{
                  'id': i + 1,
                  'cycle_id': 'cyc_s4b_01',
                  'source': (items[i] as Map)['source'],
                  'is_simulated': false,
                  'is_historical': false,
                  'measured_at': (items[i] as Map)['measured_at'],
                  'ingested_at': nowUtc.toIso8601String(),
                  'phase': 'standby',
                  'note': '',
                  'status': 'recorded',
                },
              ),
            }),
            201,
          );
        }
        return http.Response('{}', 200);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8086',
        client: mockHttp,
      );
      final memoryAuthStorage = InMemoryAuthTokenStorage();
      final session = AuthSession(
        accessToken: _buildTestJwt(patientId: 'pat_s4b_01'),
        refreshToken: 'ref_s4b_tok',
        expiresIn: 3600,
        expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
        refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
        patientId: 'pat_s4b_01',
        deviceId: 'dev_s4b_s24',
        scope: 'vitals:read vitals:write cycle:read reports:read',
      );
      await memoryAuthStorage.saveSession(session);

      final auth = AuthSessionManager(
        apiClient: apiClient,
        storage: memoryAuthStorage,
      );
      auth.setSessionForTesting(
        session,
        status: AuthSessionStatus.authenticated,
      );

      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: auth,
      );
      await vault.initFuture;

      final timeService = TimeService();
      final vitalsMonitor = VitalsMonitorService(timeService, vault);
      vitalsMonitor.bindApiClient(apiClient);
      vitalsMonitor.bindAuthSessionManager(auth);

      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: auth,
        enforcePatientIsolation: true,
      );
      await queue.init();
      await queue.resolveActiveCycle();

      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
        syncQueue: queue,
      );

      final fakeClient = _FakeWearTransportClient();
      final freshHrTime = nowUtc.subtract(const Duration(seconds: 20));
      final delayedHrTime = nowUtc.subtract(const Duration(minutes: 10));
      final freshSpO2Time = nowUtc.subtract(const Duration(seconds: 12));

      fakeClient.snapshotSeq = 1;
      fakeClient.buffer.addAll(<Map<String, dynamic>>[
        <String, dynamic>{
          'record_id': 'wsdk:hr:pat_s4b_01:${freshHrTime.millisecondsSinceEpoch}:148',
          'metric_type': 'heart_rate',
          'measured_at_utc_ms': freshHrTime.millisecondsSinceEpoch,
          'received_at_utc_ms': nowUtc.millisecondsSinceEpoch,
          'delivery_mode': 'live',
          'pulse_bpm': 148, // High HR must NOT trigger Mode 2 during S4-B transport mode!
          'unit': 'bpm',
          'sensor_status_code': 1,
          'sensor_quality': 'valid',
          'ibi_ms_list': <int>[405, 410],
          'ibi_valid_count': 2,
          'diagnostic_rmssd_ms': 5.0,
          'watch_model': 'SM-L500',
          'sdk_version': '1.4.01.00',
          'delivery_latency_ms': 20000,
        },
        <String, dynamic>{
          'record_id': 'wsdk:hr:pat_s4b_01:${delayedHrTime.millisecondsSinceEpoch}:71',
          'metric_type': 'heart_rate',
          'measured_at_utc_ms': delayedHrTime.millisecondsSinceEpoch,
          'received_at_utc_ms': nowUtc.millisecondsSinceEpoch,
          'delivery_mode': 'live', // >180s old must be classified sync_backfill!
          'pulse_bpm': 71,
          'unit': 'bpm',
          'sensor_status_code': 1,
          'sensor_quality': 'valid',
          'watch_model': 'SM-L500',
        },
        <String, dynamic>{
          'record_id': 'wsdk:spo2:pat_s4b_01:${freshSpO2Time.millisecondsSinceEpoch}:99',
          'metric_type': 'spo2',
          'measured_at_utc_ms': freshSpO2Time.millisecondsSinceEpoch,
          'received_at_utc_ms': nowUtc.millisecondsSinceEpoch,
          'delivery_mode': 'live',
          'spo2_percent': 99,
          'pulse_bpm': 68,
          'unit': '%',
          'sensor_status_code': 2,
          'sensor_quality': 'valid',
          'accuracy_flag': 0,
          'command_id': 'cmd_1',
          'watch_model': 'SM-L500',
        },
      ]);

      final wearSync = WearSensorSyncService(
        apiClient: apiClient,
        vaultService: vault,
        healthDataProvider: healthProvider,
        syncQueue: queue,
        authSessionManager: auth,
        channelClient: fakeClient,
        nowProvider: () => nowUtc,
        enableLiveMedicalTriggers: false,
      );

      await wearSync.initialize();
      await queue.flush();

      expect(wearSync.isWatchLiveConnected, isTrue);
      expect(
        healthProvider.watchConnectionState.status,
        WatchConnectionStatus.watchLiveConnected,
      );
      expect(fakeClient.ackedSeq, 1);
      expect(wearSync.ingestedRecordCount, 3);
      // Zero Mode 2 escalation during transport verification!
      expect(vitalsMonitor.currentState, AlertState.idle);

      // Inspect exact outbound backend batch payloads
      expect(postedBatches, isNotEmpty);
      final sentItems = postedBatches
          .expand((b) => (b['measurements'] as List).cast<Map<String, dynamic>>())
          .toList();
      expect(sentItems.length, 3);

      final liveHr = sentItems.firstWhere((m) => m['pulse'] == 148);
      expect(liveHr['ingestion_mode'], 'live');
      expect(liveHr['measured_at'], freshHrTime.toIso8601String());
      final liveMeta = liveHr['raw_metadata'] as Map<String, dynamic>;
      expect(liveMeta['transport_origin'], 'samsung_health_sensor_sdk');
      expect(liveMeta['diagnostic_rmssd_ms'], 5.0);
      expect(liveMeta['diagnostic_rmssd_clinical_validated'], isFalse);
      expect(liveMeta.containsKey('hrv_rmssd_ms'), isFalse);

      final delayedHr = sentItems.firstWhere((m) => m['pulse'] == 71);
      expect(delayedHr['ingestion_mode'], 'sync_backfill');
      expect((delayedHr['raw_metadata'] as Map)['delivery_mode'], 'delayed_batch');

      final spo2Item = sentItems.firstWhere((m) => m['spo2'] == 99);
      expect(spo2Item['ingestion_mode'], 'live');
      expect(spo2Item['pulse'], isNull);
      expect((spo2Item['raw_metadata'] as Map)['accuracy_flag'], 0);
      expect((spo2Item['raw_metadata'] as Map)['heart_rate_during_spo2_bpm'], 68);

      // SpO2 command + ACK handling
      final cmdResp = await wearSync.requestSpO2Measurement();
      expect(cmdResp['sent'], isTrue);
      expect(fakeClient.sentCommands.last['commandType'], 'MEASURE_SPO2');

      await fakeClient.emitPush('onWatchCommandAck', <String, dynamic>{
        'ackJson': jsonEncode(<String, dynamic>{
          'command_id': 'cmd_1',
          'command_type': 'MEASURE_SPO2',
          'status': 'completed',
          'detail': 'SpO2 completed and HR resumed',
          'hr_active': true,
          'spo2_active': false,
          'screen_interactive': false,
          'timestamp_utc_ms': nowUtc.millisecondsSinceEpoch,
        }),
      });
      expect(wearSync.lastCommandAck?.status, 'completed');
      expect(wearSync.lastCommandAck?.hrActive, isTrue);

      // Patient reset clears relay binding cleanly
      await wearSync.resetForPatientSwitch();
      expect(fakeClient.clearCalls, greaterThanOrEqualTo(1));
      expect(wearSync.ingestedRecordCount, 0);

      wearSync.dispose();
      queue.dispose();
    },
  );
}
