import 'dart:convert';

import 'package:aegis_health/models/health_dashboard_models.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/baseline_vitals_median_calculator.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/services/watch/health_connect_watch_provider.dart';
import 'package:aegis_health/services/watch/watch_connection_state.dart';
import 'package:aegis_health/services/watch_vitals_provider.dart';
import 'package:aegis_health/widgets/health_dashboard_scene.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _FakeHealthConnectClient implements HealthConnectChannelClient {
  Map<String, dynamic> statusResponse;
  Map<String, dynamic> permissionResponse;
  Map<String, dynamic> readResponse;
  bool throwMissingPlugin;
  int requestPermissionCalls = 0;
  int readCalls = 0;

  _FakeHealthConnectClient({
    Map<String, dynamic>? statusResponse,
    Map<String, dynamic>? permissionResponse,
    Map<String, dynamic>? readResponse,
    this.throwMissingPlugin = false,
  })  : statusResponse = statusResponse ??
            <String, dynamic>{
              'sdkStatus': 'available',
              'grantedPermissions': <String>[
                'android.permission.health.READ_HEART_RATE',
                'android.permission.health.READ_OXYGEN_SATURATION',
              ],
              'hasHeartRatePermission': true,
              'hasSpo2Permission': true,
              'hasBaselineVitalsPermissions': true,
              'samsungHealthInstalled': true,
            },
        permissionResponse = permissionResponse ??
            <String, dynamic>{
              'grantedPermissions': <String>[],
              'hasHeartRatePermission': false,
              'hasSpo2Permission': false,
              'hasBaselineVitalsPermissions': false,
            },
        readResponse = readResponse ??
            <String, dynamic>{
              'sdkStatus': 'available',
              'hasHeartRatePermission': true,
              'hasSpo2Permission': true,
              'pulseSamples': <Map<String, dynamic>>[],
              'spo2Samples': <Map<String, dynamic>>[],
            };

  @override
  Future<Map<String, dynamic>> getStatus() async {
    if (throwMissingPlugin) {
      throw MissingPluginException('No implementation found for getStatus');
    }
    return statusResponse;
  }

  @override
  Future<Map<String, dynamic>> requestBaselinePermissions() async {
    requestPermissionCalls++;
    if (throwMissingPlugin) {
      throw MissingPluginException('No implementation found');
    }
    return permissionResponse;
  }

  @override
  Future<bool> openHealthConnectSettings() async => !throwMissingPlugin;

  @override
  Future<Map<String, dynamic>> readBaselineVitals({
    required int startEpochMs,
    required int endEpochMs,
  }) async {
    readCalls++;
    if (throwMissingPlugin) {
      throw MissingPluginException('No implementation found');
    }
    return readResponse;
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  group('S2 — HealthConnectWatchProvider & Provenance Integrity', () {
    test('gracefully reports unavailable on non-Android / MissingPluginException',
        () async {
      final client = _FakeHealthConnectClient(throwMissingPlugin: true);
      WatchConnectionState? emitted;
      final provider = HealthConnectWatchProvider(
        client: client,
        onConnectionStateChanged: (s) => emitted = s,
      );

      final res = await provider.readBaselineVitals();
      expect(res.status, WatchVitalsReadStatus.unavailable);
      expect(res.hasAnySamples, isFalse);
      expect(res.isSimulated, isFalse);
      expect(emitted?.status, WatchConnectionStatus.unavailable);
      expect(emitted?.pillLabel, 'SMART WATCH  •  OFFLINE');
    });

    test('requests permissions once when missing and reports permissionsRequired if denied',
        () async {
      final client = _FakeHealthConnectClient(
        statusResponse: <String, dynamic>{
          'sdkStatus': 'available',
          'grantedPermissions': <String>[],
          'hasHeartRatePermission': false,
          'hasSpo2Permission': false,
          'samsungHealthInstalled': true,
        },
        permissionResponse: <String, dynamic>{
          'grantedPermissions': <String>[],
          'hasHeartRatePermission': false,
          'hasSpo2Permission': false,
        },
      );
      WatchConnectionState? emitted;
      final provider = HealthConnectWatchProvider(
        client: client,
        onConnectionStateChanged: (s) => emitted = s,
      );

      final res = await provider.readBaselineVitals();
      expect(client.requestPermissionCalls, 1);
      expect(client.readCalls, 0);
      expect(res.status, WatchVitalsReadStatus.unavailable);
      expect(emitted?.status, WatchConnectionStatus.permissionsRequired);
      expect(emitted?.pillLabel, 'SMART WATCH  •  SETUP');
    });

    test(
        'preserves exact sensor measured_at, authentic Samsung provenance, and blocks manual_entry spoofing',
        () async {
      final refTime = DateTime.utc(2026, 6, 15, 10, 30, 0);
      final t1 = refTime.subtract(const Duration(minutes: 6));
      final t2 = refTime.subtract(const Duration(minutes: 4));
      final t3 = refTime.subtract(const Duration(minutes: 2));
      final tManual = refTime.subtract(const Duration(minutes: 1));
      final tStale = refTime.subtract(const Duration(minutes: 45));
      final tFuture = refTime.add(const Duration(minutes: 20));

      final client = _FakeHealthConnectClient(
        readResponse: <String, dynamic>{
          'sdkStatus': 'available',
          'hasHeartRatePermission': true,
          'hasSpo2Permission': true,
          'pulseSamples': <Map<String, dynamic>>[
            <String, dynamic>{
              'sampleId': 'hc:hr:rec1:${t1.millisecondsSinceEpoch}',
              'value': 68,
              'timestampEpochMs': t1.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'deviceManufacturer': 'Samsung',
              'deviceModel': 'Galaxy Watch8 Classic',
            },
            <String, dynamic>{
              'sampleId': 'hc:hr:rec1:${t2.millisecondsSinceEpoch}',
              'value': 72,
              'timestampEpochMs': t2.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'deviceManufacturer': 'Samsung',
              'deviceModel': 'Galaxy Watch8 Classic',
            },
            <String, dynamic>{
              'sampleId': 'hc:hr:rec1:${t3.millisecondsSinceEpoch}',
              'value': 70,
              'timestampEpochMs': t3.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'active_recorded',
              'deviceType': 'watch',
              'deviceManufacturer': 'Samsung',
              'deviceModel': 'Galaxy Watch8 Classic',
            },
            // Manual entry inside Health Connect MUST NOT pass as watch_sensor!
            <String, dynamic>{
              'sampleId': 'hc:hr:manual:${tManual.millisecondsSinceEpoch}',
              'value': 160,
              'timestampEpochMs': tManual.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'manual_entry',
              'deviceType': 'phone',
            },
            // Out-of-window stale & future timestamps MUST be dropped!
            <String, dynamic>{
              'sampleId': 'hc:hr:stale:${tStale.millisecondsSinceEpoch}',
              'value': 140,
              'timestampEpochMs': tStale.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
            },
            <String, dynamic>{
              'sampleId': 'hc:hr:future:${tFuture.millisecondsSinceEpoch}',
              'value': 150,
              'timestampEpochMs': tFuture.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
            },
          ],
          'spo2Samples': <Map<String, dynamic>>[
            <String, dynamic>{
              'sampleId': 'hc:spo2:rec2:${t2.millisecondsSinceEpoch}',
              'value': 98,
              'timestampEpochMs': t2.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'active_recorded',
              'deviceType': 'watch',
              'deviceManufacturer': 'Samsung',
              'deviceModel': 'Galaxy Watch8 Classic',
            },
          ],
        },
      );

      WatchConnectionState? emitted;
      final provider = HealthConnectWatchProvider(
        client: client,
        onConnectionStateChanged: (s) => emitted = s,
      );

      final result = await provider.readBaselineVitals(now: refTime);
      expect(result.status, WatchVitalsReadStatus.available);
      expect(result.isSimulated, isFalse);
      expect(result.source, HealthDataSource.watchSensor);

      // 3 genuine watch HR samples + 1 manual_entry (marked unreliable/manualInput); stale & future dropped
      expect(result.pulseSamples.length, 4);
      final manualSample = result.pulseSamples.firstWhere(
        (s) => s.sampleId == 'hc:hr:manual:${tManual.millisecondsSinceEpoch}',
      );
      expect(manualSample.source, HealthDataSource.manualInput);
      expect(manualSample.isReliableQuality, isFalse);

      // Median calculator rejects manual_entry and computes exact median of [68, 70, 72] = 70
      final summary = BaselineVitalsMedianCalculator.calculateFromReadResult(
        result,
        referenceTime: refTime,
      );
      expect(summary.pulse.medianValue, 70);
      expect(summary.pulse.admissibleSamples.length, 3);
      expect(summary.pulse.admissibleSamples.first.timestamp, t1);
      expect(
        summary.pulse.admissibleSamples.first.metadata['data_origin'],
        'com.sec.android.app.shealth',
      );
      expect(summary.spo2.medianValue, 98);
      expect(summary.spo2.admissibleSamples.single.timestamp, t2);

      // Honest linked state emitted
      expect(emitted?.status, WatchConnectionStatus.healthConnectLinked);
      expect(emitted?.deviceName, 'Samsung Galaxy Watch8 Classic');
      expect(emitted?.lastSyncAtUtc, t3);
      expect(emitted?.pillLabel, 'SMART WATCH  •  LINKED');

      // Refresh > 24h later -> honestly transitions to STALE
      final staleState = await provider.refreshConnectionState(
        now: refTime.add(const Duration(hours: 25)),
      );
      expect(staleState.status, WatchConnectionStatus.stale);
      expect(staleState.pillLabel, 'SMART WATCH  •  STALE');
    });

    test('never fabricates missing SpO2 when only Pulse is available', () async {
      final refTime = DateTime.utc(2026, 6, 15, 10, 30, 0);
      final t1 = refTime.subtract(const Duration(minutes: 3));
      final client = _FakeHealthConnectClient(
        readResponse: <String, dynamic>{
          'sdkStatus': 'available',
          'hasHeartRatePermission': true,
          'hasSpo2Permission': true,
          'pulseSamples': <Map<String, dynamic>>[
            <String, dynamic>{
              'sampleId': 'hc:hr:only:${t1.millisecondsSinceEpoch}',
              'value': 74,
              'timestampEpochMs': t1.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
            },
          ],
          'spo2Samples': <Map<String, dynamic>>[],
        },
      );

      final provider = HealthConnectWatchProvider(client: client);
      final res = await provider.readBaselineVitals(now: refTime);
      expect(res.status, WatchVitalsReadStatus.available);
      expect(res.pulseSamples.length, 1);
      expect(res.spo2Samples, isEmpty);
    });

    test('returns noData honestly when Health Connect window is empty', () async {
      final client = _FakeHealthConnectClient();
      final provider = HealthConnectWatchProvider(client: client);
      final res = await provider.readBaselineVitals();
      expect(res.status, WatchVitalsReadStatus.noData);
      expect(res.hasAnySamples, isFalse);
    });
  });

  group('S2 — VitalsSyncQueue External Dedup & IngestionMode', () {
    setUp(() {
      SharedPreferences.setMockInitialValues(<String, Object>{});
    });

    test('deduplicates identical external_record_id and preserves ingestionMode',
        () async {
      final queue = VitalsSyncQueue(
        apiClient: AegisApiClient(baseUrl: 'http://127.0.0.1:9'),
        enforcePatientIsolation: false,
      );
      await queue.init();

      final t = DateTime.utc(2026, 6, 15, 10, 0, 0);
      final m = HealthMeasurement(
        timestamp: t,
        pulse: 72,
        source: HealthDataSource.watchSensor,
        isSimulated: false,
        isHistorical: true,
        note: 'baseline_watch_autofill',
        metadata: const <String, dynamic>{
          'external_record_id': 'hc:hr:rec_abc:1781517600000',
          'ingestion_mode': 'historical',
          'data_origin': 'com.sec.android.app.shealth',
        },
      );

      final item1 = await queue.enqueue(m, cycleId: 'cyc-s2-01', phase: 'historical');
      final item2 = await queue.enqueue(m, cycleId: 'cyc-s2-01', phase: 'historical');

      expect(item1.eventId, item2.eventId);
      expect(item1.eventId, startsWith('ext_hist_'));
      expect(queue.pendingCount, 1);
      expect(item1.dto.ingestionMode, 'historical');
      expect(item1.dto.toJson()['ingestion_mode'], 'historical');
      expect(item1.dto.measuredAt, t);
    });

    test(
        'P1-3: scopes external eventId by patient, ingestion mode, and full SHA-256 (zero truncation or cross-mode collision)',
        () async {
      final queue = VitalsSyncQueue(
        apiClient: AegisApiClient(baseUrl: 'http://127.0.0.1:9'),
        enforcePatientIsolation: false,
      );
      await queue.init();

      final t = DateTime.utc(2026, 6, 15, 10, 0, 0);
      final longPrefix = 'hc:hr:${'a' * 110}';

      // 1. Long external IDs differing only in trailing timestamp must NEVER collide
      final longA = HealthMeasurement(
        timestamp: t,
        pulse: 70,
        source: HealthDataSource.watchSensor,
        isHistorical: true,
        metadata: <String, dynamic>{
          'external_record_id': '$longPrefix:1781517600001',
          'ingestion_mode': 'historical',
        },
      );
      final longB = HealthMeasurement(
        timestamp: t.add(const Duration(seconds: 1)),
        pulse: 71,
        source: HealthDataSource.watchSensor,
        isHistorical: true,
        metadata: <String, dynamic>{
          'external_record_id': '$longPrefix:1781517600002',
          'ingestion_mode': 'historical',
        },
      );
      final iLongA = await queue.enqueue(longA, cycleId: 'cyc-s2-01', phase: 'historical');
      final iLongB = await queue.enqueue(longB, cycleId: 'cyc-s2-01', phase: 'historical');
      expect(iLongA.eventId, isNot(iLongB.eventId));
      expect(queue.pendingCount, 2);

      // 2. Same HC record in historical auto-fill vs sync_backfill must get distinct eventId & idempotencyKey
      final histM = HealthMeasurement(
        timestamp: t,
        pulse: 74,
        source: HealthDataSource.watchSensor,
        isHistorical: true,
        metadata: const <String, dynamic>{
          'external_record_id': 'hc:hr:shared_rec:1781517600000',
          'ingestion_mode': 'historical',
        },
      );
      final syncM = HealthMeasurement(
        timestamp: t,
        pulse: 74,
        source: HealthDataSource.watchSensor,
        isHistorical: false,
        metadata: const <String, dynamic>{
          'external_record_id': 'hc:hr:shared_rec:1781517600000',
          'ingestion_mode': 'sync_backfill',
        },
      );
      final iHist = await queue.enqueue(histM, cycleId: 'cyc-s2-01', phase: 'historical');
      final iSync = await queue.enqueue(syncM, cycleId: 'cyc-s2-01', phase: 'standby');
      expect(iHist.eventId, startsWith('ext_hist_'));
      expect(iSync.eventId, startsWith('ext_sync_'));
      expect(iHist.eventId, isNot(iSync.eventId));
      expect(iHist.idempotencyKey, isNot(iSync.idempotencyKey));
      expect(queue.pendingCount, 4);
    });

    test(
        'P1-2: resetPatientScopedState purges Patient A lastSyncAtUtc, deviceName, and stale status before Patient B refresh',
        () async {
      final refTime = DateTime.utc(2026, 6, 15, 10, 30, 0);
      final t1 = refTime.subtract(const Duration(minutes: 2));
      final hcClient = _FakeHealthConnectClient(
        readResponse: <String, dynamic>{
          'sdkStatus': 'available',
          'hasHeartRatePermission': true,
          'hasSpo2Permission': true,
          'pulseSamples': <Map<String, dynamic>>[
            <String, dynamic>{
              'sampleId': 'hc:hr:pA:${t1.millisecondsSinceEpoch}',
              'value': 68,
              'timestampEpochMs': t1.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'deviceManufacturer': 'Samsung',
              'deviceModel': 'Galaxy Watch8 Classic',
            },
          ],
          'spo2Samples': <Map<String, dynamic>>[],
        },
      );

      final vault = VaultService();
      final timeService = TimeService();
      final vitalsMonitor = VitalsMonitorService(timeService, vault);
      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
      );
      final hcProvider = HealthConnectWatchProvider(
        client: hcClient,
        onConnectionStateChanged: healthProvider.updateWatchConnectionState,
      );
      healthProvider.onPatientSessionReset = hcProvider.resetPatientScopedState;

      await hcProvider.readBaselineVitals(now: refTime);
      // Force stale state for Patient A (> 24h later)
      await hcProvider.refreshConnectionState(
        now: refTime.add(const Duration(hours: 26)),
      );
      expect(healthProvider.watchConnectionState.status, WatchConnectionStatus.stale);
      expect(healthProvider.watchConnectionState.deviceName, 'Samsung Galaxy Watch8 Classic');
      expect(healthProvider.watchConnectionState.lastSyncAtUtc, t1);

      // Patient switch -> resetPatientScopedState + refresh for Patient B
      hcProvider.resetPatientScopedState();
      final stateForB = await hcProvider.refreshConnectionState(
        now: refTime.add(const Duration(hours: 26)),
      );
      expect(stateForB.lastSyncAtUtc, isNull);
      expect(stateForB.deviceName, isNull);
      expect(stateForB.status, WatchConnectionStatus.healthConnectLinked);
      expect(healthProvider.watchConnectionState.lastSyncAtUtc, isNull);
      expect(healthProvider.watchConnectionState.deviceName, isNull);

      healthProvider.dispose();
      vitalsMonitor.dispose();
      vault.dispose();
    });
  });

  group('S2 — SmartWatchImportScreen Real Auto-Fill + Zero Mode 2 Trigger', () {
    setUp(() {
      SharedPreferences.setMockInitialValues(<String, Object>{});
    });

    testWidgets(
        'SYNC WATCH fills real Health Connect median and saves historical samples without triggering Mode 2',
        (WidgetTester tester) async {
      final refTime = DateTime.utc(2026, 6, 15, 11, 0, 0);
      final t1 = refTime.subtract(const Duration(minutes: 5));
      final t2 = refTime.subtract(const Duration(minutes: 2));

      final hcClient = _FakeHealthConnectClient(
        readResponse: <String, dynamic>{
          'sdkStatus': 'available',
          'hasHeartRatePermission': true,
          'hasSpo2Permission': true,
          'pulseSamples': <Map<String, dynamic>>[
            <String, dynamic>{
              'sampleId': 'hc:hr:w1:${t1.millisecondsSinceEpoch}',
              'value': 148,
              'timestampEpochMs': t1.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'deviceManufacturer': 'Samsung',
              'deviceModel': 'Galaxy Watch8 Classic',
            },
            <String, dynamic>{
              'sampleId': 'hc:hr:w1:${t2.millisecondsSinceEpoch}',
              'value': 152,
              'timestampEpochMs': t2.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'automatically_recorded',
              'deviceType': 'watch',
              'deviceManufacturer': 'Samsung',
              'deviceModel': 'Galaxy Watch8 Classic',
            },
          ],
          'spo2Samples': <Map<String, dynamic>>[
            <String, dynamic>{
              'sampleId': 'hc:spo2:w2:${t2.millisecondsSinceEpoch}',
              'value': 98,
              'timestampEpochMs': t2.millisecondsSinceEpoch,
              'dataOrigin': 'com.sec.android.app.shealth',
              'recordingMethod': 'active_recorded',
              'deviceType': 'watch',
              'deviceManufacturer': 'Samsung',
              'deviceModel': 'Galaxy Watch8 Classic',
            },
          ],
        },
      );

      Map<String, dynamic>? capturedBaselinePost;
      final mockHttp = MockClient((http.Request req) async {
        if (req.url.path.endsWith('/api/v1/vitals/clinical-baseline')) {
          if (req.method == 'GET') {
            return http.Response(
              jsonEncode({
                'patient_id': 'pat_s2_hc',
                'cycle_id': 'cyc_s2_hc',
                'version': 0,
                'status': 'not_found',
                'completeness_status': 'not_found',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (req.method == 'POST') {
            capturedBaselinePost =
                jsonDecode(req.body) as Map<String, dynamic>;
            final samples =
                (capturedBaselinePost!['samples'] as List).cast<Map<String, dynamic>>();
            final values = samples.map((s) => s['bpm'] as int).toList()..sort();
            final double exact = values.length.isOdd
                ? values[values.length ~/ 2].toDouble()
                : (values[values.length ~/ 2 - 1] + values[values.length ~/ 2]) / 2.0;
            return http.Response(
              jsonEncode({
                'schema_version': 1,
                'patient_id': 'pat_s2_hc',
                'cycle_id': 'cyc_s2_hc',
                'version': 1,
                'status': 'ready',
                'origin': 'watch_24h_history',
                'median_hr_bpm': exact.round(),
                'median_hr_bpm_exact': exact,
                'valid_measurement_count': values.length,
                'completeness_status': 'minimal',
              }),
              201,
              headers: {'content-type': 'application/json'},
            );
          }
        }
        return http.Response('{}', 200);
      });
      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:9',
        client: mockHttp,
      );

      final vault = VaultService();
      final timeService = TimeService();
      final vitalsMonitor = VitalsMonitorService(timeService, vault);
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        activeCycleId: 'cyc_s2_hc',
        enforcePatientIsolation: false,
      );
      await syncQueue.init();
      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
        syncQueue: syncQueue,
      );
      final hcProvider = HealthConnectWatchProvider(
        client: hcClient,
        onConnectionStateChanged: healthProvider.updateWatchConnectionState,
      );

      addTearDown(() {
        syncQueue.cancelScheduledFlush();
        syncQueue.dispose();
        healthProvider.dispose();
        vitalsMonitor.dispose();
        vault.dispose();
      });

      final screenKey = GlobalKey<SmartWatchImportScreenState>();
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VitalsMonitorService>.value(
              value: vitalsMonitor,
            ),
            ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
            ChangeNotifierProvider<HealthDataProvider>.value(
              value: healthProvider,
            ),
            Provider<WatchVitalsProvider>.value(value: hcProvider),
          ],
          child: MaterialApp(
            home: SmartWatchImportScreen(
              key: screenKey,
              apiClient: apiClient,
              watchReferenceTime: refTime,
              onNavigateToAtlas: () {},
            ),
          ),
        ),
      );
      await tester.pump();

      await screenKey.currentState!.autoFillFromWatch();
      await tester.pumpAndSettle();

      // Server-computed median of [148, 152] = 150, SpO2 = 98
      expect(screenKey.currentState!.isPulseCurrentlyAutoFilled, isTrue);
      expect(screenKey.currentState!.isSpo2CurrentlyAutoFilled, isTrue);
      expect(capturedBaselinePost, isNotNull);
      final sentPulseSamples =
          (capturedBaselinePost!['samples'] as List).cast<Map<String, dynamic>>();
      expect(sentPulseSamples.length, 2);
      for (final s in sentPulseSamples) {
        expect(s['is_simulated'], isFalse);
        expect(s['data_origin'], 'com.sec.android.app.shealth');
      }
      expect(
        healthProvider.watchConnectionState.status,
        WatchConnectionStatus.healthConnectLinked,
      );

      // Even with high baseline pulse (148/152 bpm), saving historical auto-fill MUST NOT trigger Mode 2!
      await screenKey.currentState!.saveMarkersAndProceed(
        confirmedWithoutEcg: true,
      );
      await tester.pump();

      expect(vitalsMonitor.currentState, AlertState.idle);
      // 1 raw SpO2 sample queued in VitalsSyncQueue (the 2 raw pulse samples were persisted by Backend via /clinical-baseline)
      expect(syncQueue.pendingCount, 1);
      for (final item in syncQueue.pendingItems) {
        expect(item.dto.isHistorical, isTrue);
        expect(item.dto.ingestionMode, 'historical');
        expect(item.dto.isSimulated, isFalse);
        expect(item.dto.source, 'watch_sensor');
        expect(item.dto.rawMetadata?['data_origin'], 'com.sec.android.app.shealth');
        expect(item.eventId, startsWith('ext_hist_'));
      }

      // Cancel debounce flush timer before testWidgets binding checks pending timers
      syncQueue.cancelScheduledFlush();
    });
  });

  group('S2 — Honest WatchConnectionState on HealthDashboardTopBar', () {
    testWidgets('renders honest pill labels for all WatchConnectionStatus values',
        (WidgetTester tester) async {
      final cases = <WatchConnectionState, String>{
        const WatchConnectionState.disconnected(): 'SMART WATCH  •  OFFLINE',
        const WatchConnectionState.unavailable(): 'SMART WATCH  •  OFFLINE',
        const WatchConnectionState.permissionsRequired(): 'SMART WATCH  •  SETUP',
        const WatchConnectionState(
          status: WatchConnectionStatus.healthConnectLinked,
          hasHeartRatePermission: true,
        ): 'SMART WATCH  •  LINKED',
        const WatchConnectionState(
          status: WatchConnectionStatus.stale,
          hasHeartRatePermission: true,
        ): 'SMART WATCH  •  STALE',
        const WatchConnectionState(
          status: WatchConnectionStatus.watchLiveConnected,
          hasHeartRatePermission: true,
        ): 'SMART WATCH  •  LIVE',
      };

      for (final entry in cases.entries) {
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              backgroundColor: HealthDashboardPalette.bgPrimary,
              body: HealthDashboardTopBar(
                formattedTime: '12:00',
                watchConnectionState: entry.key,
              ),
            ),
          ),
        );
        await tester.pump();
        expect(find.text(entry.value), findsOneWidget);
        expect(tester.takeException(), isNull);
      }
    });
  });
}
