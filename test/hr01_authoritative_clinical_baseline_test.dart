import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/services/watch/health_connect_watch_provider.dart';
import 'package:aegis_health/services/watch_vitals_provider.dart';

class _Hr01FakeHealthConnectClient implements HealthConnectChannelClient {
  int? lastStartEpochMs;
  int? lastEndEpochMs;
  final Map<String, dynamic> statusResponse;
  final Map<String, dynamic> readResponse;

  _Hr01FakeHealthConnectClient({
    required this.statusResponse,
    required this.readResponse,
  });

  @override
  Future<Map<String, dynamic>> getStatus() async => statusResponse;

  @override
  Future<Map<String, dynamic>> requestBaselinePermissions() async =>
      statusResponse;

  @override
  Future<bool> openHealthConnectSettings() async => true;

  @override
  Future<Map<String, dynamic>> readBaselineVitals({
    required int startEpochMs,
    required int endEpochMs,
  }) async {
    lastStartEpochMs = startEpochMs;
    lastEndEpochMs = endEpochMs;
    return readResponse;
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    VaultService.resetWriteQueueForTesting();
    VaultStorageService.setStorageForTesting(InMemoryVaultStorage());
  });

  tearDown(() {
    VaultService.resetWriteQueueForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('HR-01 — Authoritative Clinical Baseline (Frontend -> Backend Contract)',
      () {
    testWidgets(
      'SYNC WATCH reads 24h HR samples + Samsung average, submits raw samples to Backend, displays server median, and skips client median calculation',
      (WidgetTester tester) async {
        final refTime = DateTime.utc(2026, 12, 6, 11, 0, 0);
        final hcClient = _Hr01FakeHealthConnectClient(
          statusResponse: <String, dynamic>{
            'sdkStatus': 'available',
            'grantedPermissions': <String>[
              'android.permission.health.READ_HEART_RATE',
              'android.permission.health.READ_OXYGEN_SATURATION',
            ],
            'hasHeartRatePermission': true,
            'hasSpo2Permission': true,
            'samsungHealthInstalled': true,
          },
          readResponse: <String, dynamic>{
            'sdkStatus': 'available',
            'hasHeartRatePermission': true,
            'hasSpo2Permission': true,
            'samsungAverageHrBpm': 74.0,
            'samsungAverageSource':
                'health_connect_aggregate_bpm_avg:com.sec.android.app.shealth',
            'pulseSamples': <Map<String, dynamic>>[
              // Even count of 4 samples: [60, 70, 75, 80] -> server median = 73 (exact 72.5)
              {
                'sampleId': 'hc:hr:s1',
                'value': 60,
                'timestampEpochMs': refTime
                    .subtract(const Duration(hours: 20))
                    .millisecondsSinceEpoch,
                'dataOrigin': 'com.sec.android.app.shealth',
                'recordingMethod': 'automatically_recorded',
                'deviceType': 'watch',
                'deviceManufacturer': 'samsung',
                'deviceModel': 'SM-L500',
              },
              {
                'sampleId': 'hc:hr:s2',
                'value': 70,
                'timestampEpochMs': refTime
                    .subtract(const Duration(hours: 12))
                    .millisecondsSinceEpoch,
                'dataOrigin': 'com.sec.android.app.shealth',
                'recordingMethod': 'automatically_recorded',
                'deviceType': 'watch',
                'deviceManufacturer': 'samsung',
                'deviceModel': 'SM-L500',
              },
              {
                'sampleId': 'hc:hr:s3',
                'value': 75,
                'timestampEpochMs': refTime
                    .subtract(const Duration(hours: 6))
                    .millisecondsSinceEpoch,
                'dataOrigin': 'com.sec.android.app.shealth',
                'recordingMethod': 'automatically_recorded',
                'deviceType': 'watch',
                'deviceManufacturer': 'samsung',
                'deviceModel': 'SM-L500',
              },
              {
                'sampleId': 'hc:hr:s4',
                'value': 80,
                'timestampEpochMs': refTime
                    .subtract(const Duration(hours: 1))
                    .millisecondsSinceEpoch,
                'dataOrigin': 'com.sec.android.app.shealth',
                'recordingMethod': 'automatically_recorded',
                'deviceType': 'watch',
                'deviceManufacturer': 'samsung',
                'deviceModel': 'SM-L500',
              },
            ],
            'spo2Samples': <Map<String, dynamic>>[
              {
                'sampleId': 'hc:spo2:1',
                'value': 98,
                'timestampEpochMs': refTime
                    .subtract(const Duration(minutes: 10))
                    .millisecondsSinceEpoch,
                'dataOrigin': 'com.sec.android.app.shealth',
                'recordingMethod': 'automatically_recorded',
                'deviceType': 'watch',
                'deviceManufacturer': 'samsung',
                'deviceModel': 'SM-L500',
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
                  'patient_id': 'pat_hr01_ui',
                  'cycle_id': 'cyc_hr01_ui',
                  'version': 0,
                  'status': 'not_found',
                  'completeness_status': 'not_found',
                }),
                200,
              );
            }
            if (req.method == 'POST') {
              capturedBaselinePost =
                  jsonDecode(req.body) as Map<String, dynamic>;
              return http.Response(
                jsonEncode({
                  'schema_version': 1,
                  'patient_id': 'pat_hr01_ui',
                  'cycle_id': 'cyc_hr01_ui',
                  'version': 1,
                  'status': 'ready',
                  'origin': 'watch_24h_history',
                  'median_hr_bpm': 73,
                  'median_hr_bpm_exact': 72.5,
                  'samsung_average_hr_bpm': 74.0,
                  'samsung_average_source':
                      'health_connect_aggregate_bpm_avg:com.sec.android.app.shealth',
                  'valid_measurement_count': 4,
                  'temporal_coverage_hours': 19.0,
                  'covered_hour_buckets': 4,
                  'total_hour_buckets': 24,
                  'coverage_ratio': 0.167,
                  'completeness_status': 'minimal',
                  'completeness_note': '4 valid readings across 4/24 hours.',
                }),
                201,
              );
            }
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://mock-backend.invalid',
          client: mockHttp,
        );
        final vault = VaultService();
        final timeService = TimeService();
        final vitalsMonitor = VitalsMonitorService(timeService, vault);
        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          activeCycleId: 'cyc_hr01_ui',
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

        bool navigated = false;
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
                onNavigateToAtlas: () => navigated = true,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        await screenKey.currentState!.autoFillFromWatch();
        await tester.pumpAndSettle();

        // 1. Verify Health Connect queried a full 24-hour window!
        expect(
          hcClient.lastEndEpochMs! - hcClient.lastStartEpochMs!,
          const Duration(hours: 24).inMilliseconds,
        );

        // 2. Verify raw 24h samples + Samsung average were sent to Backend
        expect(capturedBaselinePost, isNotNull);
        expect(capturedBaselinePost!['mode'], 'watch_24h_history');
        expect(capturedBaselinePost!['cycle_id'], 'cyc_hr01_ui');
        expect((capturedBaselinePost!['samples'] as List).length, 4);
        expect(capturedBaselinePost!['samsung_average_hr_bpm'], 74.0);
        expect(
          capturedBaselinePost!['samsung_average_source'],
          'health_connect_aggregate_bpm_avg:com.sec.android.app.shealth',
        );

        // 3. Verify Frontend displays Backend's exact authoritative median (73)
        expect(screenKey.currentState!.isPulseCurrentlyAutoFilled, isTrue);
        expect(
          screenKey.currentState!.authoritativePulseBaseline?.medianHrBpm,
          73,
        );
        expect(screenKey.currentState!.isSpo2CurrentlyAutoFilled, isTrue);

        // 4. Save proceeds cleanly without triggering Mode 2 and without re-queuing HR samples
        await screenKey.currentState!.saveMarkersAndProceed(
          confirmedWithoutEcg: true,
        );
        await tester.pump();
        expect(vitalsMonitor.currentState, AlertState.idle);
        expect(navigated, isTrue);
        // Only the 1 SpO2 watch sample should be queued via VitalsSyncQueue (HR already persisted by Backend!)
        expect(syncQueue.pendingCount, 1);
        expect(syncQueue.pendingItems.first.dto.spo2, 98);
        expect(syncQueue.pendingItems.first.dto.pulse, isNull);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      'Manual Pulse entry submits explicit origin=manual_input and never uses client HR median fallback when Backend is absent',
      (WidgetTester tester) async {
        final postedPayloads = <Map<String, dynamic>>[];
        final mockHttp = MockClient((http.Request req) async {
          if (req.url.path.endsWith('/api/v1/vitals/clinical-baseline')) {
            if (req.method == 'GET') {
              return http.Response(
                jsonEncode({
                  'patient_id': 'pat_hr01_m',
                  'cycle_id': 'cyc_hr01_m',
                  'version': 0,
                  'status': 'not_found',
                  'completeness_status': 'not_found',
                }),
                200,
              );
            }
            if (req.method == 'POST') {
              final body = jsonDecode(req.body) as Map<String, dynamic>;
              postedPayloads.add(body);
              return http.Response(
                jsonEncode({
                  'schema_version': 1,
                  'patient_id': 'pat_hr01_m',
                  'cycle_id': 'cyc_hr01_m',
                  'version': 1,
                  'status': 'ready',
                  'origin': 'manual_input',
                  'median_hr_bpm': body['manual_pulse_bpm'],
                  'median_hr_bpm_exact':
                      (body['manual_pulse_bpm'] as num).toDouble(),
                  'valid_measurement_count': 1,
                  'completeness_status': 'manual_single_reading',
                }),
                201,
              );
            }
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://mock-backend.invalid',
          client: mockHttp,
        );
        final vault = VaultService();
        final timeService = TimeService();
        final vitalsMonitor = VitalsMonitorService(timeService, vault);
        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          activeCycleId: 'cyc_hr01_m',
          enforcePatientIsolation: false,
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vault,
          vitalsMonitorService: vitalsMonitor,
          syncQueue: syncQueue,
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
              Provider<WatchVitalsProvider>.value(
                value: const UnconnectedWatchVitalsProvider(),
              ),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(
                key: screenKey,
                apiClient: apiClient,
                onNavigateToAtlas: () {},
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // Enter manual vitals: 122/78, Pulse 66, SpO2 98
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '122',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '78',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_pulse_input')),
          '66',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_spo2_input')),
          '98',
        );
        await tester.pump();

        expect(screenKey.currentState!.isPulseCurrentlyAutoFilled, isFalse);

        await screenKey.currentState!.saveMarkersAndProceed(
          confirmedWithoutEcg: true,
        );
        await tester.pump();

        expect(postedPayloads.length, 1);
        expect(postedPayloads.first['mode'], 'manual_input');
        expect(postedPayloads.first['manual_pulse_bpm'], 66);
        expect(
          screenKey.currentState!.authoritativePulseBaseline?.origin,
          'manual_input',
        );
        expect(vitalsMonitor.currentState, AlertState.idle);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      'Zero client-side HR median fallback when Backend is absent, and GET hydration restores Backend median on remount',
      (WidgetTester tester) async {
        final refTime = DateTime.utc(2026, 12, 6, 12, 0, 0);
        final hcClient = _Hr01FakeHealthConnectClient(
          statusResponse: <String, dynamic>{
            'sdkStatus': 'available',
            'grantedPermissions': <String>[
              'android.permission.health.READ_HEART_RATE',
            ],
            'hasHeartRatePermission': true,
            'hasSpo2Permission': false,
          },
          readResponse: <String, dynamic>{
            'sdkStatus': 'available',
            'hasHeartRatePermission': true,
            'hasSpo2Permission': false,
            'pulseSamples': <Map<String, dynamic>>[
              {
                'sampleId': 'hc:hr:offline1',
                'value': 62,
                'timestampEpochMs': refTime
                    .subtract(const Duration(hours: 2))
                    .millisecondsSinceEpoch,
                'dataOrigin': 'com.sec.android.app.shealth',
                'recordingMethod': 'automatically_recorded',
              },
              {
                'sampleId': 'hc:hr:offline2',
                'value': 68,
                'timestampEpochMs': refTime
                    .subtract(const Duration(hours: 1))
                    .millisecondsSinceEpoch,
                'dataOrigin': 'com.sec.android.app.shealth',
                'recordingMethod': 'automatically_recorded',
              },
            ],
            'spo2Samples': <Map<String, dynamic>>[],
          },
        );

        final vault = VaultService();
        final timeService = TimeService();
        final vitalsMonitor = VitalsMonitorService(timeService, vault);
        final syncQueue = VitalsSyncQueue(
          apiClient: AegisApiClient(baseUrl: 'http://127.0.0.1:9'),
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

        // Part A: No AegisApiClient provided -> SYNC WATCH MUST NOT compute client-side HR median fallback
        final screenKeyA = GlobalKey<SmartWatchImportScreenState>();
        await tester.pumpWidget(
          MultiProvider(
            providers: [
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
                key: screenKeyA,
                watchReferenceTime: refTime,
                onNavigateToAtlas: () {},
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        await screenKeyA.currentState!.autoFillFromWatch();
        await tester.pumpAndSettle();

        expect(screenKeyA.currentState!.isPulseCurrentlyAutoFilled, isFalse);
        expect(screenKeyA.currentState!.authoritativePulseBaseline, isNull);
        final pulseFieldA = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('baseline_pulse_input')),
            matching: find.byType(TextField),
          ),
        );
        expect(pulseFieldA.controller?.text, isEmpty);
        expect(
          find.textContaining('Server baseline service unavailable'),
          findsOneWidget,
        );

        // Part B: Remount WITH Backend returning ready authoritative baseline via GET -> hydrates exact server median
        final hydrateHttp = MockClient((http.Request req) async {
          if (req.url.path.endsWith('/api/v1/vitals/clinical-baseline') &&
              req.method == 'GET') {
            return http.Response(
              jsonEncode({
                'schema_version': 1,
                'patient_id': 'pat_hr01_hyd',
                'cycle_id': 'cyc_hr01_hyd',
                'version': 2,
                'status': 'ready',
                'origin': 'watch_24h_history',
                'median_hr_bpm': 64,
                'median_hr_bpm_exact': 64.0,
                'samsung_average_hr_bpm': 66.0,
                'samsung_average_source':
                    'health_connect_aggregate_bpm_avg:com.sec.android.app.shealth',
                'valid_measurement_count': 48,
                'completeness_status': 'full',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });
        final hydrateClient = AegisApiClient(
          baseUrl: 'http://mock-backend.invalid',
          client: hydrateHttp,
        );
        final syncQueueB = VitalsSyncQueue(
          apiClient: hydrateClient,
          activeCycleId: 'cyc_hr01_hyd',
          enforcePatientIsolation: false,
        );
        await syncQueueB.init();
        addTearDown(() {
          syncQueueB.cancelScheduledFlush();
          syncQueueB.dispose();
        });

        final screenKeyB = GlobalKey<SmartWatchImportScreenState>();
        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              Provider<AegisApiClient>.value(value: hydrateClient),
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<TimeService>.value(value: timeService),
              ChangeNotifierProvider<VitalsMonitorService>.value(
                value: vitalsMonitor,
              ),
              ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueueB),
              ChangeNotifierProvider<HealthDataProvider>.value(
                value: healthProvider,
              ),
              Provider<WatchVitalsProvider>.value(value: hcProvider),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(
                key: screenKeyB,
                apiClient: hydrateClient,
                watchReferenceTime: refTime,
                onNavigateToAtlas: () {},
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        expect(screenKeyB.currentState!.isPulseCurrentlyAutoFilled, isTrue);
        expect(
          screenKeyB.currentState!.authoritativePulseBaseline?.medianHrBpm,
          64,
        );
        final pulseFieldB = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('baseline_pulse_input')),
            matching: find.byType(TextField),
          ),
        );
        expect(pulseFieldB.controller?.text, '64');
      },
    );
  });
}
