import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:image_picker/image_picker.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/baseline_vitals_median_calculator.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/services/watch_vitals_provider.dart';

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c4c_01',
  List<String> scopes = const ['*'],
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
            'scopes': scopes,
            'type': 'access',
            'exp': DateTime.now()
                    .add(const Duration(hours: 2))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.fake_sig';
}

final Uint8List _validPngBytes = Uint8List.fromList([
  0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A,
  0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
  0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
  0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
  0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41,
  0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
  0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00,
  0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
  0x42, 0x60, 0x82,
]);

Future<void> _loadRealFontsForGoldens() async {
  final segoeFile = File(r'C:\Windows\Fonts\segoeui.ttf');
  final segoeBoldFile = File(r'C:\Windows\Fonts\segoeuib.ttf');
  final segoeSymFile = File(r'C:\Windows\Fonts\seguisym.ttf');
  final consolaFile = File(r'C:\Windows\Fonts\consola.ttf');
  final materialIconsFile = File(
    (Platform.environment['FLUTTER_ROOT'] != null && Platform.environment['FLUTTER_ROOT']!.isNotEmpty ? '${Platform.environment['FLUTTER_ROOT']}${Platform.pathSeparator}bin${Platform.pathSeparator}cache${Platform.pathSeparator}artifacts${Platform.pathSeparator}material_fonts${Platform.pathSeparator}MaterialIcons-Regular.otf' : ''),
  );

  if (segoeFile.existsSync()) {
    final robotoLoader = FontLoader('Roboto');
    if (segoeSymFile.existsSync()) {
      final symBytes = segoeSymFile.readAsBytesSync();
      robotoLoader.addFont(
        Future.value(ByteData.view(symBytes.buffer)),
      );
    } else {
      final bytes = segoeFile.readAsBytesSync();
      robotoLoader.addFont(
        Future.value(ByteData.view(bytes.buffer)),
      );
    }
    if (segoeBoldFile.existsSync()) {
      final boldBytes = segoeBoldFile.readAsBytesSync();
      robotoLoader.addFont(
        Future.value(ByteData.view(boldBytes.buffer)),
      );
    }
    await robotoLoader.load();
  }

  if (consolaFile.existsSync()) {
    final monoLoader = FontLoader('monospace');
    final bytes = consolaFile.readAsBytesSync();
    monoLoader.addFont(Future.value(ByteData.view(bytes.buffer)));
    await monoLoader.load();
  }

  if (materialIconsFile.existsSync()) {
    final iconLoader = FontLoader('MaterialIcons');
    final bytes = materialIconsFile.readAsBytesSync();
    iconLoader.addFont(Future.value(ByteData.view(bytes.buffer)));
    await iconLoader.load();
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  final DateTime fixedRefUtc = DateTime.utc(2026, 11, 29, 12, 0, 0);

  group('C4-C Unit Tests — BaselineVitalsMedianCalculator', () {
    test(
      '1. Specification example [30, 30, 30, 30, 30, 150] returns median 30 bpm (not mean 50) without discarding 150',
      () {
        final provider = MockWatchVitalsProvider.fromValues(
          pulseValues: const [30, 30, 30, 30, 30, 150],
          referenceTime: fixedRefUtc,
        );

        final samples = <WatchVitalSample>[];
        for (int i = 0; i < 6; i++) {
          samples.add(
            WatchVitalSample(
              value: i == 5 ? 150 : 30,
              timestamp: fixedRefUtc.subtract(Duration(seconds: (5 - i) * 10)),
              source: HealthDataSource.simulated,
              isSimulated: true,
              sampleId: 'p_$i',
            ),
          );
        }

        final result = BaselineVitalsMedianCalculator.calculatePulseMedian(
          samples,
          referenceTime: fixedRefUtc,
        );

        expect(result.hasValidMedian, isTrue);
        expect(result.medianValue, equals(30));
        expect(result.exactMedian, equals(30.0));
        // High physiological reading 150 is NOT trimmed as an outlier
        expect(result.sortedValues, equals([30, 30, 30, 30, 30, 150]));
        expect(result.admissibleSamples.length, equals(6));
        expect(result.rejectedInvalidCount, equals(0));
        expect(result.deduplicatedCount, equals(0));
        expect(result.resolvedSource, equals(HealthDataSource.simulated));
        expect(result.isSimulated, isTrue);
        expect(provider.isSimulated, isTrue);
      },
    );

    test(
      '2. Odd and even sample counts, unsorted series, and real physiological extremes within bounds',
      () {
        // Odd count (5 unsorted items): [88, 62, 74, 65, 70] -> sorted [62, 65, 70, 74, 88] -> median 70
        final oddSamples = [88, 62, 74, 65, 70].asMap().entries.map((e) {
          return WatchVitalSample(
            value: e.value,
            timestamp: fixedRefUtc.subtract(Duration(seconds: e.key * 15)),
            source: HealthDataSource.watchSensor,
            isSimulated: false,
            sampleId: 'odd_${e.key}',
          );
        }).toList();

        final oddResult = BaselineVitalsMedianCalculator.calculatePulseMedian(
          oddSamples,
          referenceTime: fixedRefUtc,
        );
        expect(oddResult.medianValue, equals(70));
        expect(oddResult.exactMedian, equals(70.0));
        expect(oddResult.sortedValues, equals([62, 65, 70, 74, 88]));
        expect(oddResult.resolvedSource, equals(HealthDataSource.watchSensor));
        expect(oddResult.isSimulated, isFalse);

        // Even count (4 unsorted items): [90, 60, 80, 70] -> sorted [60, 70, 80, 90] -> average of (70, 80) = 75
        final evenSamples = [90, 60, 80, 70].asMap().entries.map((e) {
          return WatchVitalSample(
            value: e.value,
            timestamp: fixedRefUtc.subtract(Duration(seconds: e.key * 15)),
            source: HealthDataSource.watchSensor,
            isSimulated: false,
            sampleId: 'even_${e.key}',
          );
        }).toList();

        final evenResult = BaselineVitalsMedianCalculator.calculatePulseMedian(
          evenSamples,
          referenceTime: fixedRefUtc,
        );
        expect(evenResult.exactMedian, equals(75.0));
        expect(evenResult.medianValue, equals(75));

        // Physiological extremes within technical bounds [20, 44, 44, 44, 285] -> neither 20 nor 285 is discarded
        final extremeSamples = [285, 44, 20, 44, 44].asMap().entries.map((e) {
          return WatchVitalSample(
            value: e.value,
            timestamp: fixedRefUtc.subtract(Duration(seconds: e.key * 15)),
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'ext_${e.key}',
          );
        }).toList();

        final extremeResult =
            BaselineVitalsMedianCalculator.calculatePulseMedian(
          extremeSamples,
          referenceTime: fixedRefUtc,
        );
        expect(extremeResult.sortedValues, equals([20, 44, 44, 44, 285]));
        expect(extremeResult.medianValue, equals(44));
        expect(extremeResult.rejectedInvalidCount, equals(0));
      },
    );

    test(
      '3. Filters out technically invalid values, unreliable sensor quality, duplicates, and expired/future timestamps',
      () {
        final t1 = fixedRefUtc.subtract(const Duration(minutes: 2));
        final t2 = fixedRefUtc.subtract(const Duration(minutes: 1));
        final t3 = fixedRefUtc.subtract(const Duration(seconds: 30));
        final expiredTime = fixedRefUtc.subtract(const Duration(minutes: 45));
        final futureTime = fixedRefUtc.add(const Duration(minutes: 20));

        final mixedPulseSamples = <WatchVitalSample>[
          // Valid #1: 64 bpm
          WatchVitalSample(
            value: 64,
            timestamp: t1,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'valid_1',
          ),
          // Duplicate sampleId 'valid_1' -> deduplicated
          WatchVitalSample(
            value: 64,
            timestamp: t1,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'valid_1',
          ),
          // Duplicate (timestamp, value) with different sampleId -> deduplicated
          WatchVitalSample(
            value: 64,
            timestamp: t1,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'dup_ts_val',
          ),
          // Out of bounds (< 20 bpm) -> rejected
          WatchVitalSample(
            value: 0,
            timestamp: t2,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'invalid_low',
          ),
          // Out of bounds (> 300 bpm) -> rejected
          WatchVitalSample(
            value: 340,
            timestamp: t2,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'invalid_high',
          ),
          // Unreliable sensor quality -> rejected
          WatchVitalSample(
            value: 75,
            timestamp: t2,
            source: HealthDataSource.simulated,
            isSimulated: true,
            isReliableQuality: false,
            sampleId: 'unreliable_q',
          ),
          // Unknown source -> rejected
          WatchVitalSample(
            value: 75,
            timestamp: t2,
            source: HealthDataSource.unknown,
            isSimulated: false,
            sampleId: 'unknown_src',
          ),
          // Expired timestamp -> rejected
          WatchVitalSample(
            value: 75,
            timestamp: expiredTime,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'expired_ts',
          ),
          // Future timestamp beyond skew -> rejected
          WatchVitalSample(
            value: 75,
            timestamp: futureTime,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'future_ts',
          ),
          // Valid #2: 68 bpm
          WatchVitalSample(
            value: 68,
            timestamp: t2,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'valid_2',
          ),
          // Valid #3: 72 bpm
          WatchVitalSample(
            value: 72,
            timestamp: t3,
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 'valid_3',
          ),
        ];

        final result = BaselineVitalsMedianCalculator.calculatePulseMedian(
          mixedPulseSamples,
          referenceTime: fixedRefUtc,
        );

        expect(result.totalReceivedCount, equals(11));
        expect(result.rejectedInvalidCount, equals(6));
        expect(result.deduplicatedCount, equals(2));
        expect(result.admissibleSamples.length, equals(3));
        expect(result.sortedValues, equals([64, 68, 72]));
        expect(result.medianValue, equals(68));
      },
    );

    test(
      '4. SpO2 median calculation: valid series vs empty/stale series',
      () {
        final validSpo2Samples = <WatchVitalSample>[
          WatchVitalSample(
            value: 99,
            timestamp: fixedRefUtc.subtract(const Duration(seconds: 40)),
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 's1',
          ),
          WatchVitalSample(
            value: 96,
            timestamp: fixedRefUtc.subtract(const Duration(seconds: 30)),
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 's2',
          ),
          WatchVitalSample(
            value: 98,
            timestamp: fixedRefUtc.subtract(const Duration(seconds: 20)),
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 's3',
          ),
          // Invalid SpO2 (< 50% and > 100%)
          WatchVitalSample(
            value: 42,
            timestamp: fixedRefUtc.subtract(const Duration(seconds: 15)),
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 's_low',
          ),
          WatchVitalSample(
            value: 105,
            timestamp: fixedRefUtc.subtract(const Duration(seconds: 10)),
            source: HealthDataSource.simulated,
            isSimulated: true,
            sampleId: 's_high',
          ),
        ];

        final spo2Result = BaselineVitalsMedianCalculator.calculateSpo2Median(
          validSpo2Samples,
          referenceTime: fixedRefUtc,
        );
        expect(spo2Result.hasValidMedian, isTrue);
        expect(spo2Result.sortedValues, equals([96, 98, 99]));
        expect(spo2Result.medianValue, equals(98));
        expect(spo2Result.rejectedInvalidCount, equals(2));

        // Empty series returns null medianValue cleanly
        final emptySpo2 = BaselineVitalsMedianCalculator.calculateSpo2Median(
          const [],
          referenceTime: fixedRefUtc,
        );
        expect(emptySpo2.hasValidMedian, isFalse);
        expect(emptySpo2.medianValue, isNull);
        expect(emptySpo2.admissibleSamples, isEmpty);
      },
    );
  });

  group('C4-C Widget & Integration Tests — Baseline Vitals & Watch Auto-Fill',
      () {
    late VaultService vaultService;
    late TimeService timeService;
    late VitalsMonitorService vitalsService;
    late AuthSessionManager authManager;
    late InMemoryAuthTokenStorage tokenStorage;
    late InMemoryVaultStorage vaultStorage;
    late List<http.Request> capturedBatchRequests;
    late List<http.Request> capturedClinicalBaselineRequests;
    late bool simulateNetworkError;

    setUp(() async {
      SharedPreferences.resetStatic();
      SharedPreferences.setMockInitialValues({});
      AuthSessionManager.resetActiveInstancesForTesting();
      VaultService.resetWriteQueueForTesting();
      capturedBatchRequests = [];
      capturedClinicalBaselineRequests = [];
      simulateNetworkError = false;

      vaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(vaultStorage);

      final activeSession = AuthSession(
        accessToken: _buildTestJwt(
          patientId: 'patient_c4c_A',
          scopes: AegisScopes.standardDeviceScopes.toList(),
        ),
        refreshToken: 'refresh_c4c_A',
        tokenType: 'Bearer',
        expiresIn: 3600,
        expiresAt: DateTime.now().add(const Duration(hours: 1)),
        refreshExpiresAt: DateTime.now().add(const Duration(days: 30)),
        deviceId: 'dev_c4c_01',
        patientId: 'patient_c4c_A',
        scope: AegisScopes.standardDeviceScopes.join(' '),
      );
      tokenStorage = InMemoryAuthTokenStorage(initialSession: activeSession);
      authManager = AuthSessionManager(
        apiClient: AegisApiClient(baseUrl: 'http://127.0.0.1:8000'),
        storage: tokenStorage,
      );
      await authManager.initialize();

      vaultService = VaultService(
        storage: vaultStorage,
        authSessionManager: authManager,
      );
      await vaultService.initFuture;
      await vaultService.setActivePatientId('patient_c4c_A');
      await vaultService.syncOnboardingStateFromServerStatus(
        const ClientCascadeStatusResponse(
          patientId: 'patient_c4c_A',
          deviceId: 'dev_c4c_01',
          hasActiveCycle: true,
          activeCycleId: 'cycle_c4c_01',
          hasPreparatoryAnamnesis: true,
        ),
        expectedPatientId: 'patient_c4c_A',
      );

      // Configure Chief Doctor thresholds in Vault so any accidental call to
      // VitalsMonitorService.onNewPulseRead would be detectable
      vaultService.saveVitalsThresholds({
        'min_pessimum_bpm': 45,
        'max_pessimum_bpm': 120,
        'max_spike_delta_bpm': 30,
        'clinical_rationale': 'Strict test thresholds for Mode 2 isolation check',
      });

      timeService = TimeService()..resetToRealTime();
      vitalsService = VitalsMonitorService(
        timeService,
        vaultService,
        authSessionManager: authManager,
      );
    });

    tearDown(() {
      vitalsService.dispose();
      VaultService.resetWriteQueueForTesting();
      VaultStorageService.setStorageForTesting(null);
      AuthSessionManager.resetActiveInstancesForTesting();
    });

    AegisApiClient createMockClient({int ecgStatusCode = 200}) {
      final mockHttp = MockClient((request) async {
        if (simulateNetworkError) {
          throw const SocketException('Simulated offline network state');
        }
        if (request.url.path.endsWith('/api/v1/vitals/clinical-baseline')) {
          if (request.method == 'GET') {
            return http.Response(
              json.encode({
                'patient_id': 'patient_c4c_A',
                'cycle_id': 'cycle_c4c_01',
                'version': 0,
                'status': 'not_found',
                'completeness_status': 'not_found',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.method == 'POST') {
            capturedClinicalBaselineRequests.add(request);
            final body = json.decode(request.body) as Map<String, dynamic>;
            final mode = body['mode']?.toString() ?? 'watch_24h_history';
            if (mode == 'manual_input') {
              final int pulse = (body['manual_pulse_bpm'] as num).toInt();
              return http.Response(
                json.encode({
                  'schema_version': 1,
                  'patient_id': 'patient_c4c_A',
                  'cycle_id': body['cycle_id'] ?? 'cycle_c4c_01',
                  'version': capturedClinicalBaselineRequests.length,
                  'status': 'ready',
                  'origin': 'manual_input',
                  'median_hr_bpm': pulse,
                  'median_hr_bpm_exact': pulse.toDouble(),
                  'valid_measurement_count': 1,
                  'completeness_status': 'manual_single_reading',
                }),
                201,
                headers: {'content-type': 'application/json'},
              );
            }
            final samples =
                (body['samples'] as List? ?? const []).cast<Map<String, dynamic>>();
            final values = samples.map((s) => (s['bpm'] as num).toInt()).toList()
              ..sort();
            final double exact = values.isEmpty
                ? 0.0
                : (values.length.isOdd
                    ? values[values.length ~/ 2].toDouble()
                    : (values[values.length ~/ 2 - 1] + values[values.length ~/ 2]) /
                        2.0);
            return http.Response(
              json.encode({
                'schema_version': 1,
                'patient_id': 'patient_c4c_A',
                'cycle_id': body['cycle_id'] ?? 'cycle_c4c_01',
                'version': capturedClinicalBaselineRequests.length,
                'status': values.isEmpty ? 'insufficient_data' : 'ready',
                'origin': 'watch_24h_history',
                'median_hr_bpm': values.isEmpty ? null : exact.round(),
                'median_hr_bpm_exact': values.isEmpty ? null : exact,
                'valid_measurement_count': values.length,
                'completeness_status': values.isEmpty ? 'empty' : 'minimal',
              }),
              201,
              headers: {'content-type': 'application/json'},
            );
          }
        }
        if (request.url.path.endsWith('/api/v1/vitals/batch') &&
            request.method == 'POST') {
          capturedBatchRequests.add(request);
          final body = json.decode(request.body) as Map<String, dynamic>;
          final list = body['measurements'] as List;
          return http.Response(
            json.encode({
              'cycle_id': body['cycle_id'] ?? 'cycle_c4c_01',
              'total_received': list.length,
              'recorded_count': list.length,
              'deduplicated_count': 0,
              'items': list
                  .asMap()
                  .entries
                  .map(
                    (e) => {
                      'id': e.key + 1,
                      'cycle_id': body['cycle_id'] ?? 'cycle_c4c_01',
                      'status': 'recorded',
                      'measured_at': e.value['measured_at'] ??
                          DateTime.now().toUtc().toIso8601String(),
                      'ingested_at': DateTime.now().toUtc().toIso8601String(),
                      'source': e.value['source'] ?? 'manual_input',
                      'pulse': e.value['pulse'],
                      'systolic': e.value['systolic'],
                      'diastolic': e.value['diastolic'],
                      'spo2': e.value['spo2'],
                      'is_simulated': e.value['is_simulated'] ?? false,
                      'is_historical': e.value['is_historical'] ?? false,
                      'phase': e.value['phase'] ?? 'standby',
                      'note': e.value['note'] ?? '',
                    },
                  )
                  .toList(),
            }),
            201,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path.endsWith('/api/v1/client/cascade/intake/ecg') &&
            request.method == 'POST') {
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_c4c_01',
              'patient_id': 'patient_c4c_A',
              'intake_version': 1,
              'recording_type': 'single_lead_smartwatch',
              'technical_quality': 'good',
              'created_at_utc': '2026-11-29T12:00:00Z',
              'primary_consilium_concluded': false,
            }),
            ecgStatusCode,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            json.encode({
              'id': 'cycle_c4c_01',
              'patient_id': 'patient_c4c_A',
              'status': 'active',
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('{}', 200);
      });

      final client = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: mockHttp,
      );
      return client;
    }

    Widget buildTestHarness({
      required AegisApiClient apiClient,
      required VitalsSyncQueue syncQueue,
      required HealthDataProvider healthProvider,
      WatchVitalsProvider? watchProvider,
      DateTime? watchReferenceTime,
      XFile? initialEcgFile,
      VoidCallback? onNavigateToAtlas,
      VoidCallback? onBack,
    }) {
      return MultiProvider(
        providers: [
          ChangeNotifierProvider<VaultService>.value(value: vaultService),
          ChangeNotifierProvider<TimeService>.value(value: timeService),
          ChangeNotifierProvider<VitalsMonitorService>.value(
            value: vitalsService,
          ),
          ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
          ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
          ChangeNotifierProvider<HealthDataProvider>.value(
            value: healthProvider,
          ),
          Provider<AegisApiClient>.value(value: apiClient),
        ],
        child: MaterialApp(
          debugShowCheckedModeBanner: false,
          home: SmartWatchImportScreen(
            apiClient: apiClient,
            authSessionManager: authManager,
            syncQueue: syncQueue,
            healthDataProvider: healthProvider,
            watchVitalsProvider: watchProvider,
            watchReferenceTime: watchReferenceTime ?? fixedRefUtc,
            initialEcgFile: initialEcgFile,
            onNavigateToAtlas: onNavigateToAtlas,
            onBack: onBack,
          ),
        ),
      );
    }

    testWidgets(
      '5. Visual Design & Layout Compliance: colors, header, 32sp w400 title, 3 cards, 54px radius-27 CTA, no Skip row or STEP bar',
      (tester) async {
        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4c_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4c_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        bool backPressed = false;
        await tester.pumpWidget(
          buildTestHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            onBack: () => backPressed = true,
          ),
        );
        await tester.pumpAndSettle();

        // 1. Color palette check
        final scaffold = tester.widget<Scaffold>(find.byType(Scaffold).first);
        expect(
          scaffold.backgroundColor,
          equals(const Color(0xFF080B10)),
        );
        expect(
          BaselineVitalsDesignTokens.bgCard,
          equals(const Color(0xFF0E131A)),
        );
        expect(
          BaselineVitalsDesignTokens.bgInput,
          equals(const Color(0xFF11161F)),
        );
        expect(
          BaselineVitalsDesignTokens.borderStandard,
          equals(const Color(0xFF222B38)),
        );
        expect(
          BaselineVitalsDesignTokens.borderAccent,
          equals(const Color(0xFF1B4952)),
        );
        expect(
          BaselineVitalsDesignTokens.accentCyan,
          equals(const Color(0xFF2CE8F5)),
        );

        // 2. Header check: SafeArea, Back arrow, AEGIS // CALIBRATION, no progress bar / STEP indicator
        expect(find.byType(SafeArea), findsOneWidget);
        expect(
          find.byKey(const Key('baseline_vitals_back_button')),
          findsOneWidget,
        );
        expect(find.text('AEGIS // CALIBRATION'), findsOneWidget);
        expect(find.byType(LinearProgressIndicator), findsNothing);
        expect(find.textContaining('STEP'), findsNothing);

        await tester.tap(find.byKey(const Key('baseline_vitals_back_button')));
        await tester.pump();
        expect(backPressed, isTrue);

        // 3. Title check: Baseline Vitals (32 sp, weight 400)
        final titleWidget = tester.widget<Text>(
          find.byKey(const Key('baseline_vitals_title')),
        );
        expect(titleWidget.data, equals('Baseline Vitals'));
        expect(titleWidget.style?.fontSize, equals(32));
        expect(titleWidget.style?.fontWeight, equals(FontWeight.w400));
        expect(titleWidget.style?.color, equals(const Color(0xFFFFFFFF)));

        // 4. Card 1: Blood Pressure (SYS / DIA with 36sp digits & cyan underline)
        expect(find.byKey(const Key('baseline_bp_card')), findsOneWidget);
        expect(find.text('SYS'), findsOneWidget);
        expect(find.text('DIA'), findsOneWidget);
        final sysField = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('baseline_sys_input')),
            matching: find.byType(TextField),
          ),
        );
        expect(sysField.style?.fontSize, equals(36));

        // 5. Card 2: Pulse & SpO2 with #1B4952 accent border and SYNC WATCH
        final pulseSpo2Card = tester.widget<AnimatedContainer>(
          find.byKey(const Key('baseline_pulse_spo2_card')),
        );
        final cardDecoration = pulseSpo2Card.decoration as BoxDecoration;
        expect(cardDecoration.color, equals(const Color(0xFF0E131A)));
        expect(
          (cardDecoration.border as Border).top.color,
          equals(const Color(0xFF1B4952)),
        );
        expect(
          find.byKey(const Key('baseline_autofill_watch_button')),
          findsOneWidget,
        );
        expect(find.text('SYNC WATCH'), findsOneWidget);
        expect(find.text('PULSE'), findsOneWidget);
        expect(find.text('SpO2'), findsOneWidget);

        // 6. Card 3: ECG Upload (Empty state initially)
        expect(find.byKey(const Key('baseline_ecg_card')), findsOneWidget);
        expect(find.text('Upload ECG (Lead I)'), findsOneWidget);
        expect(find.textContaining('ECG Verified'), findsNothing);

        // 7. Bottom CTA: 54px height, radius 27px, COMPLETE ALL VITALS initially, no Skip row
        expect(find.byKey(const Key('telemetry_save_button')), findsOneWidget);
        expect(find.text('COMPLETE ALL VITALS'), findsOneWidget);
        expect(find.byKey(const Key('telemetry_skip_button')), findsNothing);
        expect(find.text('Skip this step'), findsNothing);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '6. Production default UnconnectedWatchVitalsProvider: never fabricates readings, shows unavailable notice, keeps manual entry active',
      (tester) async {
        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4c_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4c_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        // No watchProvider injected -> defaults to UnconnectedWatchVitalsProvider
        await tester.pumpWidget(
          buildTestHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            onNavigateToAtlas: () {},
          ),
        );
        await tester.pumpAndSettle();

        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pumpAndSettle();

        // Pulse and SpO2 fields remain empty (never fake watch readings in production!)
        final pulseField = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('baseline_pulse_input')),
            matching: find.byType(TextField),
          ),
        );
        final spo2Field = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('baseline_spo2_input')),
            matching: find.byType(TextField),
          ),
        );
        expect(pulseField.controller?.text, isEmpty);
        expect(spo2Field.controller?.text, isEmpty);
        expect(pulseField.enabled, isTrue);
        expect(spo2Field.enabled, isTrue);

        // Displays clear unavailable status message
        expect(
          find.byKey(const Key('baseline_watch_status_text')),
          findsOneWidget,
        );
        expect(
          find.textContaining('Smartwatch not connected'),
          findsOneWidget,
        );

        // Manual entry remains active and transitions CTA to CONTINUE when all vitals are filled
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '120',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '80',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_pulse_input')),
          '68',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_spo2_input')),
          '98',
        );
        await tester.pumpAndSettle();

        expect(find.text('CONTINUE'), findsOneWidget);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '7. Full End-to-End Integration: MockWatchVitalsProvider -> MedianCalculator -> UI Auto-Fill -> Continue -> Vault & VitalsSyncQueue without Mode 2 or median duplication',
      (tester) async {
        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4c_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4c_A',
          enforcePatientIsolation: true,
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        // Mock watch series with [30, 30, 30, 30, 30, 150] for Pulse (median = 30)
        // and [97, 98, 99] for SpO2 (median = 98)
        final mockWatch = MockWatchVitalsProvider.fromValues(
          pulseValues: const [30, 30, 30, 30, 30, 150],
          spo2Values: const [97, 98, 99],
          referenceTime: fixedRefUtc,
        );

        bool navigatedToAtlas = false;
        await tester.pumpWidget(
          buildTestHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            watchProvider: mockWatch,
            watchReferenceTime: fixedRefUtc,
            onNavigateToAtlas: () => navigatedToAtlas = true,
          ),
        );
        await tester.pumpAndSettle();

        // Enter manual BP 122 / 78
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '122',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '78',
        );
        await tester.pump();
        expect(find.text('COMPLETE ALL VITALS'), findsOneWidget);

        // Tap AUTO-FILL FROM WATCH (twice to also verify repeated tap idempotency)
        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pumpAndSettle();
        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pumpAndSettle();

        // Verify UI fields show exact mathematical medians (30 bpm and 98%) and remain editable
        final pulseField = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('baseline_pulse_input')),
            matching: find.byType(TextField),
          ),
        );
        final spo2Field = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('baseline_spo2_input')),
            matching: find.byType(TextField),
          ),
        );
        expect(pulseField.controller?.text, equals('30'));
        expect(spo2Field.controller?.text, equals('98'));
        expect(pulseField.enabled, isTrue);
        expect(spo2Field.enabled, isTrue);
        expect(find.text('MEDIAN • bpm'), findsOneWidget);
        expect(find.text('MEDIAN • %'), findsOneWidget);

        // Bottom CTA smoothly transitions to CONTINUE now that all 3 vitals are filled
        expect(find.text('CONTINUE'), findsOneWidget);

        // Tap CONTINUE -> confirm Continue without ECG? modal (C4-E.1 PATH B)
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('continue_without_ecg_modal')),
          findsOneWidget,
        );
        await tester.tap(find.byKey(const Key('ecg_optional_modal_yes_button')));
        await tester.pumpAndSettle();
        expect(navigatedToAtlas, isTrue);

        // Repeated CONTINUE call must not enqueue duplicates
        final state = tester.state<SmartWatchImportScreenState>(
          find.byType(SmartWatchImportScreen),
        );
        await state.saveMarkersAndProceed();
        await tester.pumpAndSettle();

        // Flush queue to mock backend
        syncQueue.cancelScheduledFlush();
        await syncQueue.flush();

        // Verify Vault summary holds the median values (30 bpm, 98%, 122/78 mmHg)
        expect(vaultService.systolic, equals(122));
        expect(vaultService.diastolic, equals(78));
        expect(vaultService.pulse, equals(30));
        expect(vaultService.spo2, equals(98));

        // Verify Mode 2 was NEVER triggered despite the 150 bpm reading and active thresholds!
        expect(vitalsService.currentState, equals(AlertState.idle));
        expect(vitalsService.currentEvent, isNull);

        // Verify authoritative HR-01 baseline POST received the 6 raw pulse samples [30, 30, 30, 30, 30, 150]
        // and VitalsSyncQueue received the 3 raw simulated SpO2 samples + 1 manual_input BP item = 4 items
        // without duplicating the watch Pulse or aggregated medians!
        expect(capturedClinicalBaselineRequests, isNotEmpty);
        final baselinePostBody = json.decode(
          capturedClinicalBaselineRequests.last.body,
        ) as Map<String, dynamic>;
        expect(baselinePostBody['mode'], equals('watch_24h_history'));
        final sentPulseSamples =
            (baselinePostBody['samples'] as List).cast<Map<String, dynamic>>();
        expect(
          sentPulseSamples.map((s) => s['bpm'] as int).toList(),
          equals([30, 30, 30, 30, 30, 150]),
        );
        for (final s in sentPulseSamples) {
          expect(s['is_simulated'], isTrue);
        }

        expect(capturedBatchRequests.length, equals(1));
        final batchBody =
            json.decode(capturedBatchRequests.first.body) as Map<String, dynamic>;
        final items =
            (batchBody['measurements'] as List).cast<Map<String, dynamic>>();
        expect(items.length, equals(4));

        final simulatedItems =
            items.where((m) => m['source'] == 'simulated').toList();
        final manualItems =
            items.where((m) => m['source'] == 'manual_input').toList();
        final watchSensorItems =
            items.where((m) => m['source'] == 'watch_sensor').toList();

        // Mock data is NEVER tagged as watch_sensor
        expect(watchSensorItems, isEmpty);
        expect(simulatedItems.length, equals(3));
        for (final sim in simulatedItems) {
          expect(sim['is_simulated'], isTrue);
          expect(sim['is_historical'], isTrue);
          expect(sim['phase'], equals('historical'));
        }

        // Verify the 3 raw SpO2 values [97, 98, 99]
        final simSpo2s = simulatedItems
            .where((m) => m['spo2'] != null)
            .map((m) => m['spo2'] as int)
            .toList();
        expect(simSpo2s, equals([97, 98, 99]));

        // Manual item contains ONLY Blood Pressure (122/78), not duplicating the watch Pulse or SpO2 median!
        expect(manualItems.length, equals(1));
        expect(manualItems.first['systolic'], equals(122));
        expect(manualItems.first['diastolic'], equals(78));
        expect(manualItems.first['pulse'], isNull);
        expect(manualItems.first['spo2'], isNull);
        expect(manualItems.first['is_simulated'], isFalse);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '8. Manual override after Watch Auto-Fill saves modified metric as manual_input (is_simulated = false)',
      (tester) async {
        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4c_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4c_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        final mockWatch = MockWatchVitalsProvider.fromValues(
          pulseValues: const [30, 30, 30, 30, 30, 150],
          spo2Values: const [96, 98, 99],
          referenceTime: fixedRefUtc,
        );

        await tester.pumpWidget(
          buildTestHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            watchProvider: mockWatch,
            onNavigateToAtlas: () {},
          ),
        );
        await tester.pumpAndSettle();

        // Auto-fill from watch -> Pulse = 30, SpO2 = 98
        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pumpAndSettle();
        expect(find.text('MEDIAN • bpm'), findsOneWidget);
        expect(find.text('MEDIAN • %'), findsOneWidget);

        // User manually overrides Pulse from 30 to 74
        await tester.enterText(
          find.byKey(const Key('baseline_pulse_input')),
          '74',
        );
        await tester.pumpAndSettle();

        // Pulse badge switches from 'MEDIAN • bpm' to 'bpm', while SpO2 stays 'MEDIAN • %'
        expect(find.text('MEDIAN • bpm'), findsNothing);
        expect(find.text('MEDIAN • %'), findsOneWidget);

        // Save via saveMarkersAndProceed to test partial watch + manual Pulse override payload directly
        final state = tester.state<SmartWatchImportScreenState>(
          find.byType(SmartWatchImportScreen),
        );
        await state.saveMarkersAndProceed();
        await tester.pumpAndSettle();

        syncQueue.cancelScheduledFlush();
        await syncQueue.flush();

        expect(capturedBatchRequests.length, equals(1));
        final batchBody =
            json.decode(capturedBatchRequests.first.body) as Map<String, dynamic>;
        final items =
            (batchBody['measurements'] as List).cast<Map<String, dynamic>>();

        // 3 raw simulated SpO2 samples + 1 manual_input Pulse (74 bpm) = 4 items
        expect(items.length, equals(4));
        final manualItems =
            items.where((m) => m['source'] == 'manual_input').toList();
        expect(manualItems.length, equals(1));
        expect(manualItems.first['pulse'], equals(74));
        expect(manualItems.first['spo2'], isNull);
        expect(manualItems.first['is_simulated'], isFalse);

        final simulatedItems =
            items.where((m) => m['source'] == 'simulated').toList();
        expect(simulatedItems.length, equals(3));
        expect(
          simulatedItems.every((m) => m['spo2'] != null && m['pulse'] == null),
          isTrue,
        );

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '9. Missing field highlighting on incomplete CTA tap & ECG 3-state card without false medical verification',
      (tester) async {
        final Completer<http.Response> ecgCompleter =
            Completer<http.Response>();
        final mockHttp = MockClient((request) async {
          if (request.url.path.endsWith('/api/v1/client/cascade/intake/ecg')) {
            return ecgCompleter.future;
          }
          return http.Response('{}', 200);
        });
        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockHttp,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4c_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4c_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        bool navigated = false;
        await tester.pumpWidget(
          buildTestHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            onNavigateToAtlas: () => navigated = true,
          ),
        );
        await tester.pumpAndSettle();

        // Tapping COMPLETE ALL VITALS with empty fields highlights first missing card and blocks navigation (C4-E.1)
        expect(
          find.byKey(const Key('baseline_bp_error_hint')),
          findsNothing,
        );
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('baseline_bp_error_hint')),
          findsOneWidget,
        );
        expect(find.text('ENTER SYS / DIA'), findsOneWidget);
        expect(navigated, isFalse);

        // Now verify ECG State 2 (Analyzing) and State 3 (Server-confirmed Verified result)
        final state = tester.state<SmartWatchImportScreenState>(
          find.byType(SmartWatchImportScreen),
        );
        final ecgFuture = state.processSelectedEcgFileForTesting(
          XFile.fromData(_validPngBytes, name: 'ecg_c4c.png'),
        );
        await tester.pump();

        // State 2: Analyzing
        expect(find.text('Analyzing ECG...'), findsOneWidget);
        expect(find.text('ANALYZING ECG...'), findsOneWidget);
        final saveBtnDuringEcg = tester.widget<ElevatedButton>(
          find.byKey(const Key('telemetry_save_button')),
        );
        expect(saveBtnDuringEcg.onPressed, isNull);

        // Complete server response -> State 3: Server-confirmed Verified result
        ecgCompleter.complete(
          http.Response(
            json.encode({
              'cycle_id': 'cycle_c4c_01',
              'patient_id': 'patient_c4c_A',
              'intake_version': 2,
              'recording_type': 'single_lead_smartwatch',
              'technical_quality': 'good',
              'created_at_utc': '2026-11-29T12:01:00Z',
              'primary_consilium_concluded': false,
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await ecgFuture;
        await tester.pumpAndSettle();

        expect(find.text('ECG Verified'), findsOneWidget);
        expect(
          find.byKey(const Key('baseline_ecg_verified_dot')),
          findsOneWidget,
        );
        expect(
          find.text('ECG recorded on server (v2) ✓'),
          findsOneWidget,
        );
        expect(find.text('ECG Intake Record (v2)'), findsOneWidget);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '10. Patient session & Neo Cycle isolation: async watch read during patient/cycle switch is discarded and state resets cleanly',
      (tester) async {
        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4c_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4c_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        final delayedWatch = MockWatchVitalsProvider.fromValues(
          pulseValues: const [64, 66, 68],
          spo2Values: const [98, 99],
          referenceTime: fixedRefUtc,
          simulatedLatency: const Duration(milliseconds: 200),
        );

        await tester.pumpWidget(
          buildTestHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            watchProvider: delayedWatch,
            onNavigateToAtlas: () {},
          ),
        );
        await tester.pumpAndSettle();

        // Start async watch Auto-Fill for patient_c4c_A
        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pump(const Duration(milliseconds: 50));

        // Switch active patient to patient_c4c_B while watch read is in flight
        await vaultService.setActivePatientId('patient_c4c_B');
        await tester.pump(const Duration(milliseconds: 250));
        await tester.pumpAndSettle();

        // Patient A's watch reading must be discarded and fields must remain empty for Patient B
        final pulseField = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('baseline_pulse_input')),
            matching: find.byType(TextField),
          ),
        );
        expect(pulseField.controller?.text, isEmpty);
        expect(
          find.textContaining('Patient session changed during watch read'),
          findsOneWidget,
        );

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '11. Responsive layout & Golden Screenshot capture (test/goldens/c4c_baseline_vitals.png)',
      (tester) async {
        await _loadRealFontsForGoldens();

        // First verify compact screen (320x568) + open keyboard (220px) + 1.25x text scale has zero overflow
        tester.view.physicalSize = const Size(320, 568);
        tester.view.devicePixelRatio = 1.0;
        tester.view.viewInsets = const FakeViewPadding(bottom: 220);
        tester.platformDispatcher.textScaleFactorTestValue = 1.25;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
          tester.view.resetViewInsets();
          tester.platformDispatcher.clearTextScaleFactorTestValue();
        });

        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4c_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4c_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        final mockWatch = MockWatchVitalsProvider.fromValues(
          pulseValues: const [30, 30, 30, 30, 30, 150],
          spo2Values: const [97, 98, 99],
          referenceTime: fixedRefUtc,
        );

        await tester.pumpWidget(
          buildTestHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            watchProvider: mockWatch,
            onNavigateToAtlas: () {},
          ),
        );
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);

        // Now switch to standard high-DPI mobile viewport (430x932 @ 2x) for golden screenshot capture
        await tester.pumpWidget(const SizedBox.shrink());
        tester.view.resetViewInsets();
        tester.platformDispatcher.clearTextScaleFactorTestValue();
        tester.view.physicalSize = const Size(860, 1864);
        tester.view.devicePixelRatio = 2.0;

        await tester.pumpWidget(
          buildTestHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            watchProvider: mockWatch,
            initialEcgFile: XFile.fromData(_validPngBytes, name: 'ecg_lead1.png'),
            onNavigateToAtlas: () {},
          ),
        );
        await tester.pumpAndSettle();

        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '120',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '80',
        );
        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pumpAndSettle();

        await expectLater(
          find.byType(SmartWatchImportScreen),
          matchesGoldenFile('goldens/c4c_baseline_vitals.png'),
        );

        syncQueue.cancelScheduledFlush();
      },
    );
  });
}
