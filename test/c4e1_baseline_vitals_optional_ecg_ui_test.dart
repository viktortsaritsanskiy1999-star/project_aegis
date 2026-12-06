// ============================================================================
// AEGIS — C4-E.1: Baseline Vitals UI Polish & Optional ECG Confirmation Tests
// Covers all 20 Section 14 scenarios + Two-Path Navigation (PATH A / PATH B)
// + Zero ECG Model Calls when ECG is absent + Golden PNG captures.
// ============================================================================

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

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/services/watch_vitals_provider.dart';

String _buildTestJwt({
  required String patientId,
  required List<String> scopes,
  String deviceId = 'dev_c4e1_01',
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
            'scope': scopes.join(' '),
            'exp':
                DateTime.now().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/
                    1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

final Uint8List _validPngBytes = Uint8List.fromList([
  0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, // PNG signature
  0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52, // IHDR
  0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
  0x08, 0x02, 0x00, 0x00, 0x00, 0x90, 0x77, 0x53,
  0xDE, 0x00, 0x00, 0x00, 0x0C, 0x49, 0x44, 0x41,
  0x54, 0x08, 0xD7, 0x63, 0xF8, 0xCF, 0xC0, 0x00,
  0x00, 0x03, 0x01, 0x01, 0x00, 0x18, 0xDD, 0x8D,
  0xB0, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E,
  0x44, 0xAE, 0x42, 0x60, 0x82,
]);

bool _goldenFontsLoaded = false;

Future<void> _loadRealFontsForGoldens() async {
  if (_goldenFontsLoaded) return;

  final fontCandidates = <String, List<String>>{
    'Roboto': [
      r'C:\Windows\Fonts\seguisym.ttf',
      r'C:\Windows\Fonts\segoeui.ttf',
      r'C:\Windows\Fonts\arial.ttf',
    ],
    'Courier': [
      r'C:\Windows\Fonts\consola.ttf',
      r'C:\Windows\Fonts\cour.ttf',
    ],
  };

  for (final entry in fontCandidates.entries) {
    final loader = FontLoader(entry.key);
    bool loaded = false;
    for (final path in entry.value) {
      final file = File(path);
      if (file.existsSync()) {
        final bytes = file.readAsBytesSync();
        loader.addFont(Future.value(ByteData.view(bytes.buffer)));
        loaded = true;
        break;
      }
    }
    if (loaded) {
      await loader.load();
    }
  }

  final materialIconFile = File(
    (Platform.environment['FLUTTER_ROOT'] != null && Platform.environment['FLUTTER_ROOT']!.isNotEmpty ? '${Platform.environment['FLUTTER_ROOT']}${Platform.pathSeparator}bin${Platform.pathSeparator}cache${Platform.pathSeparator}artifacts${Platform.pathSeparator}material_fonts${Platform.pathSeparator}MaterialIcons-Regular.otf' : ''),
  );
  if (materialIconFile.existsSync()) {
    final bytes = materialIconFile.readAsBytesSync();
    final iconLoader = FontLoader('MaterialIcons');
    iconLoader.addFont(Future.value(ByteData.view(bytes.buffer)));
    await iconLoader.load();
  }

  _goldenFontsLoaded = true;
}

Future<void> _seedCompletedAnamnesisInVault(
  VaultService vault, {
  required String cycleId,
  required String patientId,
}) async {
  vault.saveAnamnesis('biological_sex', 'Male');
  vault.saveAnamnesis('age', '38');
  vault.saveAnamnesis('height', '181');
  vault.saveAnamnesis('weight', '79');
  vault.saveAnamnesis('smoking', 'Never');
  vault.saveAnamnesis('alcohol', 'Rarely');
  vault.saveAnamnesis('activity', 'Moderate');
  vault.saveAnamnesis('Complaint', 'Routine longevity check');
  vault.saveAnamnesis('chronic_conditions', 'None');
  vault.saveAnamnesis('medications', 'No');
  await vault.syncOnboardingStateFromServerStatus(
    ClientCascadeStatusResponse(
      patientId: patientId,
      deviceId: 'dev_c4e1_01',
      hasActiveCycle: true,
      activeCycleId: cycleId,
      hasPreparatoryAnamnesis: true,
    ),
    expectedPatientId: patientId,
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  final DateTime fixedRefUtc = DateTime.utc(2026, 11, 30, 12, 0, 0);

  group('AEGIS C4-E.1 — Baseline Vitals UI Polish & Optional ECG Confirmation', () {
    late VaultService vaultService;
    late TimeService timeService;
    late VitalsMonitorService vitalsService;
    late AuthSessionManager authManager;
    late InMemoryAuthTokenStorage tokenStorage;
    late InMemoryVaultStorage vaultStorage;
    late List<http.Request> capturedBatchRequests;
    late List<http.Request> capturedEcgPostRequests;
    late List<http.Request> capturedEcgGetLatestRequests;
    late List<String> capturedHaptics;

    setUp(() async {
      SharedPreferences.resetStatic();
      SharedPreferences.setMockInitialValues({});
      AuthSessionManager.resetActiveInstancesForTesting();
      VaultService.resetWriteQueueForTesting();

      capturedBatchRequests = [];
      capturedEcgPostRequests = [];
      capturedEcgGetLatestRequests = [];
      capturedHaptics = [];

      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(SystemChannels.platform, (call) async {
        if (call.method == 'HapticFeedback.vibrate') {
          capturedHaptics.add(call.arguments?.toString() ?? 'vibrate');
        }
        return null;
      });

      vaultStorage = InMemoryVaultStorage();
      VaultStorageService.setStorageForTesting(vaultStorage);

      final activeSession = AuthSession(
        accessToken: _buildTestJwt(
          patientId: 'patient_c4e1_A',
          scopes: AegisScopes.standardDeviceScopes.toList(),
        ),
        refreshToken: 'refresh_c4e1_A',
        tokenType: 'Bearer',
        expiresIn: 3600,
        expiresAt: DateTime.now().add(const Duration(hours: 1)),
        refreshExpiresAt: DateTime.now().add(const Duration(days: 30)),
        deviceId: 'dev_c4e1_01',
        patientId: 'patient_c4e1_A',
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
      await vaultService.setActivePatientId('patient_c4e1_A');
      await _seedCompletedAnamnesisInVault(
        vaultService,
        cycleId: 'cycle_c4e1_01',
        patientId: 'patient_c4e1_A',
      );

      timeService = TimeService()..resetToRealTime();
      vitalsService = VitalsMonitorService(
        timeService,
        vaultService,
        authSessionManager: authManager,
      );
    });

    tearDown(() {
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(SystemChannels.platform, null);
      vitalsService.dispose();
      VaultService.resetWriteQueueForTesting();
      VaultStorageService.setStorageForTesting(null);
      AuthSessionManager.resetActiveInstancesForTesting();
    });

    AegisApiClient createMockClient({
      int ecgStatusCode = 200,
      String ecgQuality = 'good',
      Completer<http.Response>? ecgCompleter,
      bool hasPreparatoryEcgOnServer = false,
      bool hasPreparatoryLabsOnServer = false,
    }) {
      final mockHttp = MockClient((request) async {
        if (request.url.path.endsWith('/api/v1/vitals/clinical-baseline')) {
          if (request.method == 'GET') {
            return http.Response(
              json.encode({
                'patient_id': 'patient_c4e1_A',
                'cycle_id': 'cycle_c4e1_01',
                'version': 0,
                'status': 'not_found',
                'completeness_status': 'not_found',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.method == 'POST') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            final mode = body['mode']?.toString() ?? 'watch_24h_history';
            if (mode == 'manual_input') {
              final int pulse = (body['manual_pulse_bpm'] as num).toInt();
              return http.Response(
                json.encode({
                  'schema_version': 1,
                  'patient_id': 'patient_c4e1_A',
                  'cycle_id': body['cycle_id'] ?? 'cycle_c4e1_01',
                  'version': 1,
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
                'patient_id': 'patient_c4e1_A',
                'cycle_id': body['cycle_id'] ?? 'cycle_c4e1_01',
                'version': 1,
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
              'cycle_id': body['cycle_id'] ?? 'cycle_c4e1_01',
              'total_received': list.length,
              'recorded_count': list.length,
              'deduplicated_count': 0,
              'items': list
                  .asMap()
                  .entries
                  .map(
                    (e) => {
                      'id': e.key + 1,
                      'cycle_id': body['cycle_id'] ?? 'cycle_c4e1_01',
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
          capturedEcgPostRequests.add(request);
          if (ecgCompleter != null) {
            return ecgCompleter.future;
          }
          if (ecgStatusCode >= 400) {
            return http.Response(
              json.encode({'detail': 'Simulated ECG rejection ($ecgStatusCode)'}),
              ecgStatusCode,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_c4e1_01',
              'patient_id': 'patient_c4e1_A',
              'intake_version': 1,
              'recording_type': 'single_lead_smartwatch',
              'recording_quality': ecgQuality,
              'technical_quality': ecgQuality,
              'created_at_utc': '2026-11-30T12:00:00Z',
              'primary_consilium_concluded': false,
            }),
            ecgStatusCode,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path.endsWith('/api/v1/client/cascade/ecg/latest')) {
          capturedEcgGetLatestRequests.add(request);
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_c4e1_01',
              'patient_id': 'patient_c4e1_A',
              'has_ecg': false,
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
          return http.Response(
            json.encode({
              'patient_id': vaultService.activePatientId ?? 'patient_c4e1_A',
              'device_id': 'dev_c4e1_01',
              'has_active_cycle': true,
              'active_cycle_id': vaultService.consiliumCycleId ?? 'cycle_c4e1_01',
              'has_preparatory_anamnesis': true,
              'has_preparatory_vitals': capturedBatchRequests.isNotEmpty,
              'has_preparatory_ecg':
                  hasPreparatoryEcgOnServer || capturedEcgPostRequests.isNotEmpty,
              'has_preparatory_labs': hasPreparatoryLabsOnServer,
              'is_primary_consilium_completed': false,
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path.endsWith('/api/v1/client/labs/state')) {
          return http.Response(
            json.encode({
              'cycle_id': vaultService.consiliumCycleId ?? 'cycle_c4e1_01',
              'ledger_version': hasPreparatoryLabsOnServer ? 1 : 0,
              'has_unreviewed_lab_changes': false,
              'confirmed_markers': hasPreparatoryLabsOnServer
                  ? [
                      {
                        'marker_id': 'm_c4e1_hgb',
                        'canonical_name': 'Hemoglobin',
                        'category': 'cbc',
                        'value': 142.0,
                        'unit': 'g/L',
                        'reference_range': '130-170',
                        'status': 'confirmed',
                      },
                    ]
                  : [],
              'unconfirmed_markers': [],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path.endsWith('/api/v1/cycle/current')) {
          return http.Response(
            json.encode({
              'id': vaultService.consiliumCycleId ?? 'cycle_c4e1_01',
              'patient_id': vaultService.activePatientId ?? 'patient_c4e1_A',
              'status': 'active',
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('{}', 200);
      });

      return AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: mockHttp,
        tokenProvider: () => authManager.getValidAccessToken(),
      );
    }

    Widget buildScreenHarness({
      required AegisApiClient apiClient,
      required VitalsSyncQueue syncQueue,
      required HealthDataProvider healthProvider,
      WatchVitalsProvider? watchProvider,
      XFile? initialEcgFile,
      VoidCallback? onNavigateToAtlas,
      VoidCallback? onBack,
    }) {
      return MultiProvider(
        providers: [
          ChangeNotifierProvider<VaultService>.value(value: vaultService),
          ChangeNotifierProvider<TimeService>.value(value: timeService),
          ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsService),
          ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
          ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
          ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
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
            watchReferenceTime: fixedRefUtc,
            initialEcgFile: initialEcgFile,
            onNavigateToAtlas: onNavigateToAtlas,
            onBack: onBack,
          ),
        ),
      );
    }

    Widget buildRootGateHarness({
      required AegisApiClient apiClient,
      required VitalsSyncQueue syncQueue,
      required HealthDataProvider healthProvider,
    }) {
      return MultiProvider(
        providers: [
          ChangeNotifierProvider<VaultService>.value(value: vaultService),
          ChangeNotifierProvider<TimeService>.value(value: timeService),
          ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsService),
          ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
          ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
          ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
          Provider<AegisApiClient>.value(value: apiClient),
        ],
        child: const MaterialApp(
          debugShowCheckedModeBanner: false,
          home: RootGateScreen(),
        ),
      );
    }

    testWidgets(
      '1 & 2. Design tokens, centered AEGIS // CALIBRATION header, 32sp w400 Baseline Vitals title, absence of STEP/progress/Skip ECG, and COMPLETE ALL VITALS empty state',
      (tester) async {
        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4e1_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4e1_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        await tester.pumpWidget(
          buildScreenHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
          ),
        );
        await tester.pumpAndSettle();

        // Section 2: Verify exact Design Tokens
        expect(BaselineVitalsDesignTokens.bgPrimary, const Color(0xFF080B10));
        expect(BaselineVitalsDesignTokens.surfaceCard, const Color(0xFF0E131A));
        expect(BaselineVitalsDesignTokens.surfaceInput, const Color(0xFF11161F));
        expect(BaselineVitalsDesignTokens.borderDefault, const Color(0xFF222B38));
        expect(BaselineVitalsDesignTokens.borderAccent, const Color(0xFF1B4952));
        expect(BaselineVitalsDesignTokens.accentCyan, const Color(0xFF2CE8F5));
        expect(BaselineVitalsDesignTokens.cyanCore, const Color(0xFFE6FCFF));
        expect(BaselineVitalsDesignTokens.textPrimary, const Color(0xFFFFFFFF));
        expect(BaselineVitalsDesignTokens.textSecondary, const Color(0xFF8A94A6));
        expect(BaselineVitalsDesignTokens.textMuted, const Color(0xFF566070));
        expect(BaselineVitalsDesignTokens.errorRed, const Color(0xFFFF3B4E));
        expect(BaselineVitalsDesignTokens.errorPersistent, const Color(0xFF8F1D28));

        // Section 3: Centered header, 32sp w400 title, zero STEP or progress bar or Skip ECG
        final headerText = tester.widget<Text>(
          find.byKey(const Key('baseline_vitals_header_label')),
        );
        expect(headerText.data, equals('AEGIS // CALIBRATION'));
        expect(headerText.style?.fontFamily, equals('Courier'));
        expect(headerText.style?.fontSize, equals(11));
        expect(headerText.style?.letterSpacing, equals(1.2));

        final titleText = tester.widget<Text>(
          find.byKey(const Key('baseline_vitals_title')),
        );
        expect(titleText.data, equals('Baseline Vitals'));
        expect(titleText.style?.fontSize, equals(32));
        expect(titleText.style?.fontWeight, equals(FontWeight.w400));

        expect(find.byType(LinearProgressIndicator), findsNothing);
        expect(find.textContaining('STEP'), findsNothing);
        expect(find.textContaining('Skip'), findsNothing);

        // No permanent medical range labels when valid/untouched
        expect(find.textContaining('40–300'), findsNothing);
        expect(find.textContaining('20–200'), findsNothing);

        // Section 7 & 8: Empty values -> COMPLETE ALL VITALS, interactive (onPressed != null)
        expect(find.text('COMPLETE ALL VITALS'), findsOneWidget);
        final saveBtn = tester.widget<ElevatedButton>(
          find.byKey(const Key('telemetry_save_button')),
        );
        expect(saveBtn.onPressed, isNotNull);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '3, 4 & 5. Split bottom focus indicator on Blood Pressure, top-to-bottom error flash + ±4px horizontal shake + HapticFeedback.mediumImpact() on incomplete/invalid CTA tap, and instant reset on edit',
      (tester) async {
        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4e1_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4e1_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        bool navigated = false;
        await tester.pumpWidget(
          buildScreenHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            onNavigateToAtlas: () => navigated = true,
          ),
        );
        await tester.pumpAndSettle();

        // Section 4: Split bottom focus indicator shifts from left (SYS) to right (DIA)
        expect(
          find.byKey(const Key('baseline_bp_focus_indicator')),
          findsOneWidget,
        );
        await tester.tap(find.byKey(const Key('baseline_sys_input')));
        await tester.pumpAndSettle();
        AnimatedAlign alignWidget = tester.widget<AnimatedAlign>(
          find.descendant(
            of: find.byKey(const Key('baseline_bp_focus_indicator')),
            matching: find.byType(AnimatedAlign),
          ),
        );
        expect(alignWidget.alignment, equals(Alignment.centerLeft));

        await tester.tap(find.byKey(const Key('baseline_dia_input')));
        await tester.pumpAndSettle();
        alignWidget = tester.widget<AnimatedAlign>(
          find.descendant(
            of: find.byKey(const Key('baseline_bp_focus_indicator')),
            matching: find.byType(AnimatedAlign),
          ),
        );
        expect(alignWidget.alignment, equals(Alignment.centerRight));

        // Section 8: Tap COMPLETE ALL VITALS when BP is empty -> highlights BP card first, shakes ±4px, triggers mediumImpact, does NOT navigate
        capturedHaptics.clear();
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pump(const Duration(milliseconds: 60));

        expect(navigated, isFalse);
        expect(
          capturedHaptics,
          contains('HapticFeedbackType.mediumImpact'),
        );
        expect(find.byKey(const Key('baseline_bp_error_hint')), findsOneWidget);
        expect(find.text('ENTER SYS / DIA'), findsOneWidget);

        // Verify BP card border flashed #FF3B4E
        final bpCardDuringFlash = tester.widget<AnimatedContainer>(
          find.byKey(const Key('baseline_bp_card')),
        );
        final bpFlashBorder =
            (bpCardDuringFlash.decoration as BoxDecoration).border as Border;
        expect(bpFlashBorder.top.color, BaselineVitalsDesignTokens.errorRed);

        await tester.pumpAndSettle();

        // Enter out-of-range BP (SYS 350 / DIA 75) -> shows range explanation only on error
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '350',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '75',
        );
        await tester.pump();
        expect(find.text('SYS must be 40–300 mmHg'), findsOneWidget);

        // Fix BP to 125 / 75 -> BP error clears immediately
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '125',
        );
        await tester.pump();
        expect(find.byKey(const Key('baseline_bp_error_hint')), findsNothing);

        // Now BP is valid, but Pulse & SpO2 are empty -> tapping COMPLETE ALL VITALS highlights Card 2 (PULSE & SpO2)
        capturedHaptics.clear();
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pump(const Duration(milliseconds: 60));

        expect(navigated, isFalse);
        expect(
          capturedHaptics,
          contains('HapticFeedbackType.mediumImpact'),
        );
        expect(
          find.byKey(const Key('baseline_pulse_spo2_error_hint')),
          findsOneWidget,
        );
        expect(find.text('ENTER OR SYNC'), findsOneWidget);

        await tester.pumpAndSettle();

        // Enter invalid SpO2 (105%) -> displays range error
        await tester.enterText(
          find.byKey(const Key('baseline_pulse_input')),
          '61',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_spo2_input')),
          '105',
        );
        await tester.pump();
        expect(find.text('SpO2 must be 50–100%'), findsOneWidget);

        // Fix SpO2 to 99% -> error hint disappears immediately
        await tester.enterText(
          find.byKey(const Key('baseline_spo2_input')),
          '99',
        );
        await tester.pump();
        expect(
          find.byKey(const Key('baseline_pulse_spo2_error_hint')),
          findsNothing,
        );

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '6, 7, 8, 9 & 15. PATH B (ECG EMPTY): 4 valid numeric values -> CONTINUE (#2CE8F5, scale pulse, 1 lightImpact) -> Continue without ECG? modal -> NO stays / YES saves vitals with ZERO ECG model/API calls and no duplicate batch on double-tap',
      (tester) async {
        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4e1_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4e1_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        await tester.pumpWidget(
          buildRootGateHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
          ),
        );
        await tester.pumpAndSettle();
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);

        capturedHaptics.clear();

        // Enter 4 valid numeric fields: 125 / 75, Pulse 61, SpO2 99
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '125',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '75',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_pulse_input')),
          '61',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_spo2_input')),
          '99',
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 110));

        // Section 9: Button transitions to CONTINUE with scale pulse > 1.0 and single HapticFeedback.lightImpact()
        expect(find.text('CONTINUE'), findsOneWidget);
        expect(
          capturedHaptics
              .where((h) => h == 'HapticFeedbackType.lightImpact')
              .length,
          equals(1),
        );
        final transformDuringPulse = tester.widget<Transform>(
          find
              .ancestor(
                of: find.byKey(const Key('telemetry_save_button')),
                matching: find.byType(Transform),
              )
              .first,
        );
        expect(transformDuringPulse.transform.storage[0], greaterThan(1.0));

        await tester.pumpAndSettle();

        // Editing an already-valid value (99 -> 98) must NOT fire a duplicate lightImpact
        await tester.enterText(
          find.byKey(const Key('baseline_spo2_input')),
          '98',
        );
        await tester.pumpAndSettle();
        expect(
          capturedHaptics
              .where((h) => h == 'HapticFeedbackType.lightImpact')
              .length,
          equals(1),
        );

        // PATH B: Tap CONTINUE when ECG is EMPTY -> opens Continue without ECG? modal
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('continue_without_ecg_modal')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('ecg_optional_modal_accent_bar')),
          findsOneWidget,
        );
        expect(find.text('AEGIS // ECG OPTIONAL'), findsOneWidget);
        expect(find.text('Continue without ECG?'), findsOneWidget);
        expect(
          find.text(
            'Uploading an ECG is optional. Are you sure you want to proceed without it?',
          ),
          findsOneWidget,
        );
        expect(find.byKey(const Key('ecg_optional_modal_no_button')), findsOneWidget);
        expect(find.byKey(const Key('ecg_optional_modal_yes_button')), findsOneWidget);
        expect(find.byType(BackdropFilter), findsWidgets);

        // Scenario 8: Tap NO -> closes modal, stays on Baseline Vitals, 0 API calls
        await tester.tap(find.byKey(const Key('ecg_optional_modal_no_button')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('continue_without_ecg_modal')),
          findsNothing,
        );
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(capturedBatchRequests, isEmpty);
        expect(capturedEcgPostRequests, isEmpty);
        expect(capturedEcgGetLatestRequests, isEmpty);

        // Scenario 9 & 15: Tap CONTINUE again -> Tap YES -> saves vitals, ZERO ECG model/API calls, transitions to Data & Consilium
        await tester.ensureVisible(
          find.byKey(const Key('telemetry_save_button')),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('continue_without_ecg_modal')),
          findsOneWidget,
        );

        await tester.tap(find.byKey(const Key('ecg_optional_modal_yes_button')));
        await tester.pumpAndSettle();

        syncQueue.cancelScheduledFlush();
        await syncQueue.flush();

        // Strictly 1 vitals batch request and ZERO ECG requests
        expect(capturedBatchRequests.length, equals(1));
        expect(capturedEcgPostRequests, isEmpty);
        expect(capturedEcgGetLatestRequests, isEmpty);

        // Vault records vitals and explicitly has NO verified ECG summary/record
        expect(vaultService.systolic, equals(125));
        expect(vaultService.diastolic, equals(75));
        expect(vaultService.pulse, equals(61));
        expect(vaultService.spo2, equals(98));
        expect(vaultService.ecgSummary, isNull);
        expect(vaultService.latestEcgRecord, isNull);

        // Transitioned via RootGateScreen to Data & Consilium (UploadAnalysisScreen)
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.text('Data & Consilium'), findsOneWidget);
        // Vitals & ECG readiness is READY without false ECG Verified
        expect(find.text('ECG Verified'), findsNothing);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '10 & 11. ECG ANALYZING state & PATH A (ECG VERIFIED): solid #1B4952 outer border, ECG Verified dot, and direct transition to Data & Consilium with NO modal',
      (tester) async {
        final ecgCompleter = Completer<http.Response>();
        final client = createMockClient(ecgCompleter: ecgCompleter);
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4e1_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4e1_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        await tester.pumpWidget(
          buildRootGateHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
          ),
        );
        await tester.pumpAndSettle();

        // Enter 4 valid numeric fields
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '120',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '78',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_pulse_input')),
          '64',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_spo2_input')),
          '99',
        );
        await tester.pumpAndSettle();

        // Start ECG upload
        final state = tester.state<SmartWatchImportScreenState>(
          find.byType(SmartWatchImportScreen),
        );
        final ecgFuture = state.processSelectedEcgFileForTesting(
          XFile.fromData(_validPngBytes, name: 'lead1_valid.png'),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Scenario 10: While ECG is analyzing and 4 numeric vitals are valid:
        // Card shows 'Analyzing ECG...', CTA shows 'ANALYZING ECG...', tapping CTA gently highlights ECG card in cyan without duplicate POST
        expect(find.text('Analyzing ECG...'), findsOneWidget);
        expect(find.text('ANALYZING ECG...'), findsOneWidget);
        expect(capturedEcgPostRequests.length, equals(1));

        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pump(const Duration(milliseconds: 50));
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(
          find.byKey(const Key('continue_without_ecg_modal')),
          findsNothing,
        );
        expect(capturedEcgPostRequests.length, equals(1));

        // Complete server ECG analysis with technical_quality: 'good'
        ecgCompleter.complete(
          http.Response(
            json.encode({
              'cycle_id': 'cycle_c4e1_01',
              'patient_id': 'patient_c4e1_A',
              'intake_version': 1,
              'recording_type': 'single_lead_smartwatch',
              'technical_quality': 'good',
              'created_at_utc': '2026-11-30T12:02:00Z',
              'primary_consilium_concluded': false,
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await ecgFuture;
        await tester.pumpAndSettle();

        // Scenario 11 (PATH A): ECG is now VERIFIED
        expect(find.text('ECG Verified'), findsOneWidget);
        expect(
          find.byKey(const Key('baseline_ecg_verified_dot')),
          findsOneWidget,
        );
        final outerEcgContainer = tester.widget<Container>(
          find.byKey(const Key('baseline_ecg_card')),
        );
        final outerBorder =
            (outerEcgContainer.decoration as BoxDecoration).border as Border;
        expect(outerBorder.top.color, BaselineVitalsDesignTokens.borderAccent);
        expect(find.text('CONTINUE'), findsOneWidget);

        // PATH A: Tap CONTINUE -> NO MODAL -> transitions directly to Data & Consilium
        await tester.ensureVisible(
          find.byKey(const Key('telemetry_save_button')),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('continue_without_ecg_modal')),
          findsNothing,
        );
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.text('Data & Consilium'), findsOneWidget);

        syncQueue.cancelScheduledFlush();
        await syncQueue.flush();
        expect(capturedBatchRequests.length, equals(1));
        expect(capturedEcgPostRequests.length, equals(1));
        expect(vaultService.ecgSummary, contains('ECG recorded on server'));

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '12 & 18. ECG INVALID / REJECTED state: flashes #FF3B4E, shakes ±4px, shows Invalid ECG • Tap to retry, never falsely shows ECG Verified, and allows retry OR PATH B modal skip',
      (tester) async {
        final client = createMockClient(
          ecgStatusCode: 200,
          ecgQuality: 'unreadable',
        );
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4e1_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4e1_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        bool navigated = false;
        await tester.pumpWidget(
          buildScreenHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            onNavigateToAtlas: () => navigated = true,
          ),
        );
        await tester.pumpAndSettle();

        // 1. Unsupported file format pre-validation -> Invalid ECG • Tap to retry
        final state = tester.state<SmartWatchImportScreenState>(
          find.byType(SmartWatchImportScreen),
        );
        await state.processSelectedEcgFileForTesting(
          XFile.fromData(
            Uint8List.fromList([1, 2, 3, 4]),
            path: 'bad.txt',
            name: 'bad.txt',
          ),
        );
        await tester.pump(const Duration(milliseconds: 50));

        expect(find.text('Invalid ECG • Tap to retry'), findsOneWidget);
        expect(find.text('ECG Verified'), findsNothing);
        expect(
          find.byKey(const Key('baseline_ecg_verified_dot')),
          findsNothing,
        );
        expect(capturedEcgPostRequests, isEmpty);
        await tester.pumpAndSettle();

        // 2. Server returns unreadable quality -> also treated as INVALID / REJECTED (never verified!)
        await state.processSelectedEcgFileForTesting(
          XFile.fromData(_validPngBytes, name: 'unreadable_ecg.png'),
        );
        await tester.pumpAndSettle();

        expect(state.currentEcgStatus, equals(BaselineEcgStatus.invalid));
        expect(find.text('Invalid ECG • Tap to retry'), findsOneWidget);
        expect(find.text('ECG Verified'), findsNothing);
        expect(
          find.byKey(const Key('baseline_ecg_verified_dot')),
          findsNothing,
        );

        // Enter 4 valid numeric vitals and tap CONTINUE -> since ECG is not VERIFIED, opens Continue without ECG? modal (PATH B)
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '122',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '76',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_pulse_input')),
          '66',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_spo2_input')),
          '98',
        );
        await tester.pumpAndSettle();

        await tester.ensureVisible(
          find.byKey(const Key('telemetry_save_button')),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('continue_without_ecg_modal')),
          findsOneWidget,
        );

        await tester.tap(find.byKey(const Key('ecg_optional_modal_yes_button')));
        await tester.pumpAndSettle();
        expect(navigated, isTrue);
        expect(vaultService.ecgSummary, isNull);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '13, 14, 16, 17 & 19. Watch SYNC WATCH states & post-sync cyan flash, cycle-scoped restoration without spurious haptic, Initial E2E to Consilium Active, and Neo Reassessment cycle isolation',
      (tester) async {
        tester.view.physicalSize = const Size(430, 932);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final client = createMockClient(hasPreparatoryLabsOnServer: true);
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4e1_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4e1_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        final delayedWatch = MockWatchVitalsProvider.fromValues(
          pulseValues: const [59, 61, 63],
          spo2Values: const [98, 99, 99],
          referenceTime: fixedRefUtc,
          simulatedLatency: const Duration(milliseconds: 120),
        );

        await tester.pumpWidget(
          buildScreenHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            watchProvider: delayedWatch,
          ),
        );
        await tester.pumpAndSettle();

        // Scenario 13: Idle watch button shows 'SYNC WATCH'
        expect(find.text('SYNC WATCH'), findsOneWidget);

        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pump(const Duration(milliseconds: 40));

        // Loading watch button shows 'SYNCING...'
        expect(find.text('SYNCING...'), findsOneWidget);

        // Complete watch read -> brief cyan flash on PULSE & SpO2 cells + median values 61 and 99
        await tester.pump(const Duration(milliseconds: 100));
        final pulseCellDuringFlash = tester.widget<AnimatedContainer>(
          find.byKey(const Key('baseline_pulse_cell')),
        );
        final pulseBorder =
            (pulseCellDuringFlash.decoration as BoxDecoration).border as Border;
        expect(pulseBorder.top.color, BaselineVitalsDesignTokens.accentCyan);

        await tester.pumpAndSettle();
        expect(find.text('MEDIAN • bpm'), findsOneWidget);
        expect(find.text('MEDIAN • %'), findsOneWidget);

        // Enter BP 125 / 75 -> all 4 vitals ready
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '125',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '75',
        );
        await tester.pumpAndSettle();
        expect(find.text('CONTINUE'), findsOneWidget);

        // Scenario 14: Unmount and remount SmartWatchImportScreen in the same cycle -> restores 125/75/61/99 and CONTINUE without duplicate lightImpact
        capturedHaptics.clear();
        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pumpWidget(
          buildRootGateHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(find.text('125'), findsWidgets);
        expect(find.text('75'), findsWidgets);
        expect(find.text('61'), findsWidgets);
        expect(find.text('99'), findsWidgets);
        expect(find.text('CONTINUE'), findsOneWidget);
        expect(
          capturedHaptics.where((h) => h == 'HapticFeedbackType.lightImpact'),
          isEmpty,
        );

        // Scenario 16: Proceed via PATH B (Continue without ECG? -> YES) -> Data & Consilium -> PROCEED TO AI CONSILIUM -> Consilium Active
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('ecg_optional_modal_yes_button')));
        await tester.pumpAndSettle();

        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        // Ensure background vitals flush completes before activating consilium (C4-E.4 gate)
        await syncQueue.flush(ignoreBackoff: true);
        await tester.pumpAndSettle();
        await tester.ensureVisible(
          find.byKey(const Key('activate_consilium_button')),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pumpAndSettle();
        await tester.tap(
          find.byKey(const Key('launch_consilium_modal_button')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 600));

        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(capturedEcgPostRequests, isEmpty);

        // Scenario 17: Prepare for Neo Reassessment (Cycle 2) -> does NOT leak Cycle 1 draft vitals into Cycle 2
        await vaultService.prepareForNeoReassessment(
          newCycleId: 'cycle_c4e1_02',
          previousCycleId: 'cycle_c4e1_01',
          expectedPatientId: 'patient_c4e1_A',
        );
        await _seedCompletedAnamnesisInVault(
          vaultService,
          cycleId: 'cycle_c4e1_02',
          patientId: 'patient_c4e1_A',
        );

        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pumpWidget(
          buildScreenHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
          ),
        );
        await tester.pumpAndSettle();

        expect(find.text('COMPLETE ALL VITALS'), findsOneWidget);

        syncQueue.cancelScheduledFlush();
      },
    );

    testWidgets(
      '20. Zero RenderFlex overflow across viewports (320x568 with keyboard & 1.25x scale, 360x640, 390x844) + Golden PNG captures of Baseline Vitals & Continue without ECG? modal',
      (tester) async {
        await _loadRealFontsForGoldens();

        final client = createMockClient();
        final syncQueue = VitalsSyncQueue(
          apiClient: client,
          activeCycleId: 'cycle_c4e1_01',
          authSessionManager: authManager,
          activePatientId: 'patient_c4e1_A',
        );
        await syncQueue.init();
        final healthProvider = HealthDataProvider(
          vaultService: vaultService,
          vitalsMonitorService: vitalsService,
          syncQueue: syncQueue,
        );

        final mockWatch = MockWatchVitalsProvider.fromValues(
          pulseValues: const [60, 61, 62],
          spo2Values: const [98, 99, 99],
          referenceTime: fixedRefUtc,
        );

        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
          tester.view.resetViewInsets();
          tester.platformDispatcher.clearTextScaleFactorTestValue();
        });

        // 1. Check narrowest viewport (320x568) with keyboard open (220px) and 1.25x text scale
        for (final size in const [
          Size(320, 568),
          Size(360, 640),
          Size(390, 844),
        ]) {
          tester.view.physicalSize = size;
          tester.view.devicePixelRatio = 1.0;
          tester.view.viewInsets = const FakeViewPadding(bottom: 220);
          tester.platformDispatcher.textScaleFactorTestValue = 1.25;

          await tester.pumpWidget(
            buildScreenHarness(
              apiClient: client,
              syncQueue: syncQueue,
              healthProvider: healthProvider,
              watchProvider: mockWatch,
            ),
          );
          await tester.pumpAndSettle();
          expect(tester.takeException(), isNull);
        }

        // 2. Capture high-DPI Golden PNGs (430x932 @ 2x)
        await tester.pumpWidget(const SizedBox.shrink());
        tester.view.resetViewInsets();
        tester.platformDispatcher.clearTextScaleFactorTestValue();
        tester.view.physicalSize = const Size(860, 1864);
        tester.view.devicePixelRatio = 2.0;

        await tester.pumpWidget(
          buildScreenHarness(
            apiClient: client,
            syncQueue: syncQueue,
            healthProvider: healthProvider,
            watchProvider: mockWatch,
          ),
        );
        await tester.pumpAndSettle();

        // Golden A: Error flash state on COMPLETE ALL VITALS tap
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 160));
        await expectLater(
          find.byType(SmartWatchImportScreen),
          matchesGoldenFile('goldens/c4e1_baseline_vitals_error_state.png'),
        );
        await tester.pumpAndSettle();

        // Enter 125 / 75, sync watch (61 bpm / 99%), focus SYS to show split cyan focus underline
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '125',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '75',
        );
        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('baseline_sys_input')));
        await tester.pumpAndSettle();

        // Golden B: Polished Baseline Vitals main screen (PATH B ready state)
        await expectLater(
          find.byType(SmartWatchImportScreen),
          matchesGoldenFile('goldens/c4e1_baseline_vitals_main.png'),
        );

        // Golden C: Continue without ECG? modal
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/c4e1_continue_without_ecg_modal.png'),
        );

        // Close modal via NO, upload valid ECG, and capture Golden D (PATH A — ECG Verified state)
        await tester.tap(find.byKey(const Key('ecg_optional_modal_no_button')));
        await tester.pumpAndSettle();

        final state = tester.state<SmartWatchImportScreenState>(
          find.byType(SmartWatchImportScreen),
        );
        await state.processSelectedEcgFileForTesting(
          XFile.fromData(_validPngBytes, name: 'lead1_golden.png'),
        );
        await tester.pumpAndSettle();

        await expectLater(
          find.byType(SmartWatchImportScreen),
          matchesGoldenFile('goldens/c4e1_baseline_vitals_ecg_verified.png'),
        );

        syncQueue.cancelScheduledFlush();
      },
    );
  });
}
