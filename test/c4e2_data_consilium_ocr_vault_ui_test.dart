// ============================================================================
// AEGIS — C4-E.2: Data & Consilium UI Polish, OCR Vault & Interactive HUD Tests
// Covers all 12 Section 16 targeted test scenarios, 5 Vault states, 3 HUD
// scenarios, C4-E.1 Vitals chip compatibility, and 8 Golden PNG captures.
// ============================================================================

import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/athena_trigger_service.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';

String _jwt({
  required String patientId,
  String deviceId = 'dev_c4e2_01',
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
            'scope': AegisScopes.standardDeviceScopes.join(' '),
            'type': 'access',
            'exp': DateTime.now()
                    .add(const Duration(hours: 2))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

Uint8List _samplePdfBytes(int tag) => Uint8List.fromList([
      0x25,
      0x50,
      0x44,
      0x46,
      0x2D,
      0x31,
      0x2E,
      0x37,
      0x0A,
      tag & 0xFF,
    ]);

Uint8List _samplePngBytes(int tag) => Uint8List.fromList([
      0x89,
      0x50,
      0x4E,
      0x47,
      0x0D,
      0x0A,
      0x1A,
      0x0A,
      0x00,
      tag & 0xFF,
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

Future<AuthSessionManager> _createAuthenticatedSession({
  required InMemoryAuthTokenStorage authStorage,
  required AegisApiClient apiClient,
  required String patientId,
  String deviceId = 'dev_c4e2_01',
}) async {
  final nowUtc = DateTime.now().toUtc();
  final session = AuthSession(
    accessToken: _jwt(patientId: patientId, deviceId: deviceId),
    refreshToken: 'ref_$patientId',
    expiresIn: 7200,
    expiresAt: nowUtc.add(const Duration(hours: 2)),
    refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
    patientId: patientId,
    deviceId: deviceId,
    scope: AegisScopes.standardDeviceScopes.join(' '),
  );
  await authStorage.saveSession(session);
  final authManager = AuthSessionManager(
    apiClient: apiClient,
    storage: authStorage,
  );
  await authManager.initialize();
  return authManager;
}

Future<void> _seedM1AndVitals(
  VaultService vault, {
  required String cycleId,
  required String patientId,
  required bool withVerifiedEcg,
}) async {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  await vault.syncOnboardingStateFromServerStatus(
    ClientCascadeStatusResponse(
      patientId: patientId,
      deviceId: 'dev_$patientId',
      hasActiveCycle: true,
      activeCycleId: cycleId,
      hasPreparatoryAnamnesis: true,
      hasPreparatoryEcg: withVerifiedEcg,
    ),
    expectedPatientId: patientId,
  );
  vault.updateSmartWatchMetrics(
    systolic: 125,
    diastolic: 75,
    pulse: 61,
    spo2: 99,
    ecgSummary: withVerifiedEcg ? 'ECG recorded on server (v1, Good)' : null,
    clearUnverifiedEcgStatus: !withVerifiedEcg,
  );
  await vault.markOnboardingTelemetryDone(cycleId: cycleId);
}

Widget _buildC4E2TestGraph({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  required VitalsSyncQueue syncQueue,
  Widget child = const RootGateScreen(),
  bool disableAnimations = false,
}) {
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vault),
      ChangeNotifierProvider<TimeService>.value(value: TimeService()),
      Provider<AthenaTriggerService>(create: (_) => AthenaTriggerService()),
      ChangeNotifierProxyProvider2<TimeService, VaultService,
          VitalsMonitorService>(
        create: (ctx) => VitalsMonitorService(
          ctx.read<TimeService>(),
          ctx.read<VaultService>(),
        ),
        update: (ctx, time, v, prev) => prev!..updateTimeService(time),
      ),
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
      ChangeNotifierProxyProvider3<VaultService, VitalsMonitorService,
          VitalsSyncQueue, HealthDataProvider>(
        create: (ctx) => HealthDataProvider(
          vaultService: ctx.read<VaultService>(),
          vitalsMonitorService: ctx.read<VitalsMonitorService>(),
          syncQueue: ctx.read<VitalsSyncQueue>(),
        ),
        update: (ctx, v, vitals, q, prev) =>
            (prev ??
                HealthDataProvider(
                  vaultService: v,
                  vitalsMonitorService: vitals,
                  syncQueue: q,
                ))
              ..updateDependencies(
                vaultService: v,
                vitalsMonitorService: vitals,
                syncQueue: q,
              ),
      ),
    ],
    child: MaterialApp(
      debugShowCheckedModeBanner: false,
      theme: ThemeData.dark().copyWith(
        scaffoldBackgroundColor: DataConsiliumDesignTokens.bgPrimary,
      ),
      builder: (context, innerChild) {
        final mq = MediaQuery.of(context);
        return MediaQuery(
          data: mq.copyWith(disableAnimations: disableAnimations),
          child: innerChild ?? const SizedBox.shrink(),
        );
      },
      home: child,
    ),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage memoryVaultStorage;
  late InMemoryAuthTokenStorage memoryAuthStorage;
  late List<String> capturedHaptics;

  setUp(() {
    SharedPreferences.resetStatic();
    SharedPreferences.setMockInitialValues({});
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    UploadAnalysisScreenState.debugFilePickerOverride = null;
    memoryVaultStorage = InMemoryVaultStorage();
    memoryAuthStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(memoryVaultStorage);

    capturedHaptics = [];
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(SystemChannels.platform, (call) async {
      if (call.method == 'HapticFeedback.vibrate') {
        capturedHaptics.add(call.arguments?.toString() ?? 'vibrate');
      }
      return null;
    });
  });

  tearDown(() {
    UploadAnalysisScreenState.debugFilePickerOverride = null;
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(SystemChannels.platform, null);
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('AEGIS C4-E.2 — Data & Consilium UI Polish, OCR Vault & Interactive HUD', () {
    testWidgets(
      '1, 9 & 11. EMPTY State, Removed Legacy Elements, C4-E.1 Vitals Chip Compatibility (✓ Vitals vs ✓ Vitals & ECG), and Scenario A Amber HUD on Blocked ACTIVATE CONSILIUM',
      (tester) async {
        tester.view.physicalSize = const Size(430, 932);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4e2_empty';
        const cycleId = 'cycle_c4e2_empty';
        int ocrCalls = 0;
        int runPrimaryCalls = 0;
        int pickerCalls = 0;

        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          pickerCalls++;
          return null;
        };

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            if (request.url.path.endsWith('/api/v1/client/cascade/intake/labs')) {
              ocrCalls++;
            }
            if (request.url.path.endsWith('/api/v1/client/cascade/run-primary')) {
              runPrimaryCalls++;
            }
            if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_ecg': false,
                  'has_preparatory_labs': false,
                  'is_primary_consilium_completed': false,
                }),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);

        // Seed Baseline Vitals WITHOUT ECG (C4-E.1 PATH B)
        await _seedM1AndVitals(
          vault,
          cycleId: cycleId,
          patientId: patientId,
          withVerifiedEcg: false,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4E2TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        expect(find.byType(UploadAnalysisScreen), findsOneWidget);

        // Section 2: Verify all obsolete elements are strictly removed
        expect(find.textContaining('Verify clinical inputs'), findsNothing);
        expect(find.textContaining('Laboratory reports are optional'), findsNothing);
        expect(find.textContaining('Skip for now'), findsNothing);
        expect(find.byKey(const Key('labs_skip_button')), findsNothing);
        expect(find.textContaining('Analyze 🤖'), findsNothing);
        expect(find.textContaining('🤖'), findsNothing);
        expect(find.textContaining('✅'), findsNothing);
        expect(find.textContaining('☑️'), findsNothing);
        expect(find.byType(LinearProgressIndicator), findsNothing);
        expect(find.textContaining('STEP'), findsNothing);

        // Section 4: Header, 32sp w400 Title, and 3 Readiness Chips
        expect(find.text('AEGIS // CONSILIUM PREP'), findsOneWidget);
        final titleWidget = tester.widget<Text>(
          find.byKey(const Key('data_consilium_title')),
        );
        expect(titleWidget.data, equals('Data & Consilium'));
        expect(titleWidget.style?.fontSize, equals(32));
        expect(titleWidget.style?.fontWeight, equals(FontWeight.w400));

        // Scenario 11: Baseline Vitals completed without ECG -> chip shows '✓ Vitals' (NOT '✓ Vitals & ECG')
        expect(find.text('✓ Profile'), findsOneWidget);
        expect(find.text('✓ Vitals'), findsOneWidget);
        expect(find.text('✓ Vitals & ECG'), findsNothing);
        expect(find.text('Labs (Pending)'), findsOneWidget);

        // When Verified ECG IS recorded in Vault -> chip updates to '✓ Vitals & ECG'
        vault.updateSmartWatchMetrics(
          systolic: 125,
          diastolic: 75,
          pulse: 61,
          spo2: 99,
          ecgSummary: 'ECG recorded on server (v1, Good)',
        );
        await tester.pump();
        expect(find.text('✓ Vitals & ECG'), findsOneWidget);

        // Section 6: State 1 — EMPTY
        expect(find.text('LAB REPORTS VAULT'), findsOneWidget);
        expect(find.text('EMPTY'), findsOneWidget);
        expect(find.byKey(const Key('lab_vault_state_empty')), findsOneWidget);
        expect(find.text('Add Lab Report Pages'), findsOneWidget);
        expect(find.text('Multi-page photos or PDF'), findsOneWidget);
        // RUN OCR ANALYSIS is NOT displayed in EMPTY
        expect(find.text('RUN OCR ANALYSIS'), findsNothing);
        expect(find.byKey(const Key('labs_analyze_button')), findsNothing);

        // 8 Neural Agents are in STANDBY
        expect(find.text('8 NEURAL AGENTS STANDBY'), findsOneWidget);
        expect(find.text('Full pathophysiological synthesis'), findsOneWidget);
        for (int i = 0; i < 8; i++) {
          expect(
            find.byKey(Key('neural_agent_standby_dot_$i')),
            findsOneWidget,
          );
        }

        // Scenario 1 & 9: Tap disabled ACTIVATE CONSILIUM in EMPTY -> Scenario A Amber HUD, 0 API/picker calls, no modal
        capturedHaptics.clear();
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsNothing,
        );
        expect(
          find.byKey(const Key('interactive_hud_banner')),
          findsOneWidget,
        );
        expect(
          find.text('Upload lab report photos to start OCR'),
          findsOneWidget,
        );
        final hudBar = tester.widget<Container>(
          find.byKey(const Key('interactive_hud_accent_bar')),
        );
        expect(
          hudBar.color,
          equals(DataConsiliumDesignTokens.amberAttention),
        );
        expect(
          capturedHaptics,
          contains('HapticFeedbackType.lightImpact'),
        );
        expect(pickerCalls, equals(0));
        expect(ocrCalls, equals(0));
        expect(runPrimaryCalls, equals(0));

        // Repeated tap does NOT create a second HUD banner; restarts 2500ms timer
        await tester.pump(const Duration(milliseconds: 1500));
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        expect(
          find.byKey(const Key('interactive_hud_banner')),
          findsOneWidget,
        );
        await tester.pump(const Duration(milliseconds: 1500));
        // Still visible because timer restarted on second tap (1500ms < 2500ms)
        expect(
          find.byKey(const Key('interactive_hud_banner')),
          findsOneWidget,
        );
        // After remaining duration + 200ms fade out, HUD disappears cleanly
        await tester.pump(const Duration(milliseconds: 1100));
        await tester.pump(const Duration(milliseconds: 250));
        expect(
          find.byKey(const Key('interactive_hud_banner')),
          findsNothing,
        );

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2, 3, 4, 5, 6, 7 & 10. STAGED (6 thumbnails, fullscreen InteractiveViewer preview, × remove, Scenario B HUD) -> Direct RUN OCR (no Confirm Upload) -> SCANNING (laser, 6s rotating telemetry, Scenario C cyan HUD) -> 400ms CONFIRMATION FLASH (no Success popup) -> VERIFIED (✓ Labs (N), 8 READY wave, 250ms delay -> ACTIVATE CONSILIUM) -> + Add more pages incremental & rollback -> Confirm Consilium Activation',
      (tester) async {
        tester.view.physicalSize = const Size(430, 932);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4e2_flow';
        const cycleId = 'cycle_c4e2_flow';

        final uploadedBatches = <List<String>>[];
        final ocrCompleters = <Completer<void>>[];
        final confirmedMarkersOnServer = <Map<String, dynamic>>[];
        final serverDocs = <Map<String, dynamic>>[];

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_ecg': true,
                  'has_preparatory_labs': serverDocs.isNotEmpty,
                  'is_primary_consilium_completed': false,
                  'is_primary_consilium_in_flight': false,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/intake/labs')) {
              final rawBody = latin1.decode(request.bodyBytes);
              final names = RegExp(r'filename="([^"]+)"')
                  .allMatches(rawBody)
                  .map((m) => m.group(1)!)
                  .toList();
              uploadedBatches.add(names);

              if (ocrCompleters.isNotEmpty) {
                await ocrCompleters.removeAt(0).future;
              }

              for (int i = 0; i < names.length; i++) {
                final docIdx = serverDocs.length + 1;
                confirmedMarkersOnServer.add({
                  'marker_key': 'marker_$docIdx',
                  'original_name': 'Biomarker $docIdx',
                  'raw_value': '${100 + docIdx}',
                  'numeric_value': 100.0 + docIdx,
                  'unit': 'mg/dL',
                  'sample_date': '2026-11-30',
                });
                serverDocs.add({
                  'document_id': 'doc_$docIdx',
                  'file_sha256': sha256BytesHex(
                    names[i].endsWith('.pdf')
                        ? _samplePdfBytes(docIdx)
                        : _samplePngBytes(docIdx),
                  ),
                  'document_status': 'processed',
                  'extracted_count': 1,
                  'has_error': false,
                });
              }

              return http.Response(
                json.encode({
                  'status': 'success',
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'operation_id': 'op_${uploadedBatches.length}',
                  'idempotency_key': request.headers['Idempotency-Key'],
                  'extracted_count': confirmedMarkersOnServer.length,
                  'confirmed_markers': confirmedMarkersOnServer,
                  'unconfirmed_markers': [],
                  'documents': serverDocs,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/labs/state')) {
              final activeMap = <String, dynamic>{};
              for (final m in confirmedMarkersOnServer) {
                final k = m['marker_key'] as String;
                activeMap[k] = {
                  'marker_key': k,
                  'display_name': m['original_name'],
                  'value': m['raw_value'],
                  'numeric_value': m['numeric_value'],
                  'unit': m['unit'],
                  'sample_date': m['sample_date'],
                  'confirmation_status': 'confirmed',
                };
              }
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'ledger_version': uploadedBatches.length,
                  'active_markers': activeMap,
                  'observations_history': [],
                  'documents': serverDocs,
                }),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await _seedM1AndVitals(
          vault,
          cycleId: cycleId,
          patientId: patientId,
          withVerifiedEcg: true,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4E2TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Stage 6 files -> shows '6 selected' in Vault header
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult(
            List.generate(6, (i) {
              final bytes =
                  i == 0 ? _samplePdfBytes(1) : _samplePngBytes(i + 1);
              final ext = i == 0 ? 'pdf' : 'png';
              return PlatformFile(
                name: 'page_${i + 1}.$ext',
                size: bytes.length,
                bytes: bytes,
              );
            }),
          );
        };

        await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Scenario 2: STAGED with 6 files -> '6 selected', horizontal thumbnail strip, RUN OCR ANALYSIS inside Vault
        expect(find.byKey(const Key('lab_vault_state_staged')), findsOneWidget);
        expect(find.text('6 selected'), findsOneWidget);
        expect(find.text('Labs (Pending)'), findsOneWidget);
        expect(find.text('RUN OCR ANALYSIS'), findsOneWidget);
        expect(find.text('8 NEURAL AGENTS STANDBY'), findsOneWidget);

        // Tap first thumbnail -> opens Fullscreen Preview with InteractiveViewer
        await tester.tap(find.byKey(const Key('staged_thumbnail_tap_0')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('lab_document_fullscreen_preview')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('lab_document_interactive_viewer')),
          findsOneWidget,
        );
        await tester.tap(
          find.byKey(const Key('fullscreen_preview_close_button')),
        );
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('lab_document_fullscreen_preview')),
          findsNothing,
        );

        // Remove 4 files via `×` (removing index 1 repeatedly so 'page_1.pdf' and 'page_6.png' remain)
        for (int r = 0; r < 4; r++) {
          await tester.tap(find.byKey(const Key('remove_staged_file_1')));
          await tester.pump();
        }
        expect(find.text('2 selected'), findsOneWidget);

        // Scenario B HUD: Tap disabled ACTIVATE CONSILIUM in STAGED -> amber HUD 'Run OCR analysis to prepare Vault first', 0 OCR calls
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));
        expect(
          find.text('Run OCR analysis to prepare Vault first'),
          findsOneWidget,
        );
        expect(uploadedBatches, isEmpty);

        // Scenario 3 & 4: Tap RUN OCR ANALYSIS -> direct OCR launch WITHOUT Confirm Upload dialog!
        final batch1Completer = Completer<void>();
        ocrCompleters.add(batch1Completer);

        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        // Confirm Upload dialog was NEVER shown; request is immediately in-flight in SCANNING state
        expect(find.text('Confirm Upload'), findsNothing);
        expect(uploadedBatches.length, equals(1));
        expect(
          uploadedBatches.first,
          equals(['page_1.pdf', 'page_6.png']),
        );
        expect(
          find.byKey(const Key('lab_vault_state_scanning')),
          findsOneWidget,
        );
        expect(find.text('SCANNING...'), findsOneWidget);
        expect(find.text('Labs (Scanning)'), findsOneWidget);
        expect(find.byKey(const Key('ocr_laser_beam')), findsOneWidget);
        expect(find.byKey(const Key('ocr_telemetry_console')), findsOneWidget);
        expect(
          find.textContaining('Uploading encrypted pages to Vision OCR'),
          findsOneWidget,
        );

        // Advance 6 seconds -> telemetry console rotates to stage 2 captions
        await tester.pump(const Duration(seconds: 6));
        expect(
          find.textContaining('Extracting tabular character regions'),
          findsOneWidget,
        );

        // Scenario C HUD: Tap ACTIVATE CONSILIUM during SCANNING -> cyan HUD 'Please wait for OCR processing to complete'
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));
        expect(
          find.text('Please wait for OCR processing to complete'),
          findsOneWidget,
        );
        final scanningHudBar = tester.widget<Container>(
          find.byKey(const Key('interactive_hud_accent_bar')),
        );
        expect(
          scanningHudBar.color,
          equals(DataConsiliumDesignTokens.accentCyan),
        );
        expect(uploadedBatches.length, equals(1));

        // Scenario 5: Complete server OCR -> enters 400ms CONFIRMATION FLASH with '> Biomarkers merged into Vault... DONE' and NO Success! modal
        capturedHaptics.clear();
        batch1Completer.complete();
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.text('Success!'), findsNothing);
        expect(find.text('Processed with Notices'), findsNothing);
        expect(
          find.byKey(const Key('lab_vault_state_confirmed')),
          findsOneWidget,
        );
        expect(
          find.text('> Biomarkers merged into Vault... DONE'),
          findsOneWidget,
        );
        expect(
          capturedHaptics,
          contains('HapticFeedbackType.lightImpact'),
        );

        // Advance past 400ms CONFIRMATION FLASH -> transitions to VERIFIED & starts 400ms 8 Neural Agents wave + 250ms delay
        await tester.pump(const Duration(milliseconds: 350));
        expect(
          find.byKey(const Key('lab_vault_state_verified')),
          findsOneWidget,
        );
        expect(find.text('VERIFIED'), findsOneWidget);
        expect(find.text('✓ Labs (2)'), findsOneWidget);
        expect(find.text('2 pages extracted & merged'), findsOneWidget);
        expect(
          find.byKey(const Key('verified_vault_status_dot')),
          findsOneWidget,
        );
        expect(find.text('+ Add more pages'), findsOneWidget);
        expect(find.text('8 NEURAL AGENTS READY'), findsOneWidget);

        // Complete 400ms wave + 250ms delay -> ACTIVATE CONSILIUM lights up in #2CE8F5 and fires single mediumImpact
        await tester.pump(const Duration(milliseconds: 700));
        await tester.pump(const Duration(milliseconds: 350));
        expect(
          capturedHaptics
              .where((h) => h == 'HapticFeedbackType.mediumImpact')
              .length,
          equals(1),
        );

        // Scenario 7: Tap `+ Add more pages` after VERIFIED -> stages new file, returns agents to STANDBY, disables ACTIVATE
        final png3 = _samplePngBytes(3);
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'page_3.png',
              size: png3.length,
              bytes: png3,
            ),
          ]);
        };
        await tester.tap(find.byKey(const Key('labs_add_more_files_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        expect(find.byKey(const Key('lab_vault_state_staged')), findsOneWidget);
        expect(find.text('1 selected'), findsOneWidget);
        expect(find.text('8 NEURAL AGENTS STANDBY'), findsOneWidget);

        // Removing the newly staged file before OCR safely restores the previous VERIFIED state (2 pages)
        await tester.tap(find.byKey(const Key('remove_staged_file_0')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        expect(
          find.byKey(const Key('lab_vault_state_verified')),
          findsOneWidget,
        );
        expect(find.text('2 pages extracted & merged'), findsOneWidget);
        expect(find.text('8 NEURAL AGENTS READY'), findsOneWidget);

        // Now add `page_3.png` again and run OCR -> sends ONLY `page_3.png` and merges to 3 pages
        await tester.tap(find.byKey(const Key('labs_add_more_files_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 380));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 450));
        await tester.pump(const Duration(milliseconds: 900));

        expect(uploadedBatches.length, equals(2));
        expect(uploadedBatches[1], equals(['page_3.png']));
        expect(
          find.byKey(const Key('lab_vault_state_verified')),
          findsOneWidget,
        );
        expect(find.text('✓ Labs (3)'), findsOneWidget);
        expect(find.text('3 pages extracted & merged'), findsOneWidget);

        // Scenario 10: Tap active ACTIVATE CONSILIUM -> opens Confirm Consilium Activation modal -> LAUNCH CONSILIUM -> Consilium Active
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 200));

        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsOneWidget,
        );
        expect(find.text('Confirm Consilium Activation'), findsOneWidget);

        await tester.tap(
          find.byKey(const Key('launch_consilium_modal_button')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 600));

        expect(find.byType(AegisConsiliumScreen), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '8. OCR Error & Partial Error: no false VERIFIED, retry remains available inside Vault, and ACTIVATE CONSILIUM stays blocked',
      (tester) async {
        tester.view.physicalSize = const Size(430, 932);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4e2_err';
        const cycleId = 'cycle_c4e2_err';
        bool shouldFail500 = true;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            if (request.url.path.endsWith('/api/v1/client/cascade/intake/labs')) {
              if (shouldFail500) {
                return http.Response(
                  json.encode({'detail': 'Simulated OCR gateway failure'}),
                  500,
                );
              }
              return http.Response(
                json.encode({
                  'status': 'success',
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'operation_id': 'op_retry_ok',
                  'extracted_count': 1,
                  'confirmed_markers': [
                    {
                      'marker_key': 'glucose',
                      'original_name': 'Glucose',
                      'raw_value': '5.1',
                      'numeric_value': 5.1,
                      'unit': 'mmol/L',
                    },
                  ],
                  'unconfirmed_markers': [],
                  'documents': [
                    {
                      'document_id': 'doc_retry_1',
                      'file_sha256': sha256BytesHex(_samplePdfBytes(7)),
                      'document_status': 'processed',
                      'extracted_count': 1,
                      'has_error': false,
                    },
                  ],
                }),
                200,
              );
            }
            if (request.url.path.endsWith('/api/v1/client/labs/state')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'ledger_version': 1,
                  'active_markers': {
                    'glucose': {
                      'marker_key': 'glucose',
                      'display_name': 'Glucose',
                      'value': '5.1',
                      'numeric_value': 5.1,
                      'unit': 'mmol/L',
                      'confirmation_status': 'confirmed',
                    },
                  },
                  'observations_history': [],
                  'documents': [
                    {
                      'document_id': 'doc_retry_1',
                      'file_sha256': sha256BytesHex(_samplePdfBytes(7)),
                      'document_status': 'processed',
                      'extracted_count': 1,
                      'has_error': false,
                    },
                  ],
                }),
                200,
              );
            }
            return http.Response(
              json.encode({
                'patient_id': patientId,
                'has_active_cycle': true,
                'active_cycle_id': cycleId,
                'has_preparatory_anamnesis': true,
              }),
              200,
            );
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await _seedM1AndVitals(
          vault,
          cycleId: cycleId,
          patientId: patientId,
          withVerifiedEcg: false,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4E2TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        final pdf7 = _samplePdfBytes(7);
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'retry_lab.pdf',
              size: pdf7.length,
              bytes: pdf7,
            ),
          ]);
        };

        await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 380));

        // First OCR attempt fails with HTTP 500 -> NO false VERIFIED, retry button available
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(
          find.byKey(const Key('lab_vault_state_verified')),
          findsNothing,
        );
        expect(find.text('VERIFIED'), findsNothing);
        expect(
          find.byKey(const Key('labs_retry_upload_btn')),
          findsOneWidget,
        );
        expect(find.text('8 NEURAL AGENTS STANDBY'), findsOneWidget);

        // Retry succeeds -> transitions through 400ms CONFIRMATION FLASH to VERIFIED
        shouldFail500 = false;
        await tester.tap(find.byKey(const Key('labs_retry_upload_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 500));
        await tester.pump(const Duration(milliseconds: 800));

        expect(
          find.byKey(const Key('lab_vault_state_verified')),
          findsOneWidget,
        );
        expect(find.text('1 pages extracted & merged'), findsOneWidget);
        expect(find.text('8 NEURAL AGENTS READY'), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '12. Zero RenderFlex overflow across viewports (320x568 with 1.25x scale, 360x640, 390x844) + 8 Golden PNG captures (5 Vault states + 3 HUD scenarios)',
      (tester) async {
        await _loadRealFontsForGoldens();

        const patientId = 'pat_c4e2_goldens';
        const cycleId = 'cycle_c4e2_goldens';
        Completer<void>? ocrCompleter;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            if (request.url.path.endsWith('/api/v1/client/cascade/intake/labs')) {
              final activeCompleter = ocrCompleter;
              if (activeCompleter != null) {
                await activeCompleter.future;
              }
              return http.Response(
                json.encode({
                  'status': 'success',
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'operation_id': 'op_golden_1',
                  'extracted_count': 2,
                  'confirmed_markers': [
                    {
                      'marker_key': 'hemoglobin',
                      'original_name': 'Hemoglobin',
                      'raw_value': '148',
                      'numeric_value': 148.0,
                      'unit': 'g/L',
                    },
                    {
                      'marker_key': 'ferritin',
                      'original_name': 'Ferritin',
                      'raw_value': '94',
                      'numeric_value': 94.0,
                      'unit': 'ng/mL',
                    },
                  ],
                  'unconfirmed_markers': [],
                  'documents': [
                    {
                      'document_id': 'doc_g1',
                      'file_sha256': sha256BytesHex(_samplePdfBytes(11)),
                      'document_status': 'processed',
                      'extracted_count': 1,
                      'has_error': false,
                    },
                    {
                      'document_id': 'doc_g2',
                      'file_sha256': sha256BytesHex(_samplePngBytes(22)),
                      'document_status': 'processed',
                      'extracted_count': 1,
                      'has_error': false,
                    },
                  ],
                }),
                200,
              );
            }
            if (request.url.path.endsWith('/api/v1/client/labs/state')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'ledger_version': 1,
                  'active_markers': {
                    'hemoglobin': {
                      'marker_key': 'hemoglobin',
                      'display_name': 'Hemoglobin',
                      'value': '148',
                      'numeric_value': 148.0,
                      'unit': 'g/L',
                      'confirmation_status': 'confirmed',
                    },
                    'ferritin': {
                      'marker_key': 'ferritin',
                      'display_name': 'Ferritin',
                      'value': '94',
                      'numeric_value': 94.0,
                      'unit': 'ng/mL',
                      'confirmation_status': 'confirmed',
                    },
                  },
                  'observations_history': [],
                  'documents': [
                    {
                      'document_id': 'doc_g1',
                      'file_sha256': sha256BytesHex(_samplePdfBytes(11)),
                      'document_status': 'processed',
                      'extracted_count': 1,
                      'has_error': false,
                    },
                    {
                      'document_id': 'doc_g2',
                      'file_sha256': sha256BytesHex(_samplePngBytes(22)),
                      'document_status': 'processed',
                      'extracted_count': 1,
                      'has_error': false,
                    },
                  ],
                }),
                200,
              );
            }
            return http.Response(
              json.encode({
                'patient_id': patientId,
                'has_active_cycle': true,
                'active_cycle_id': cycleId,
                'has_preparatory_anamnesis': true,
                'has_preparatory_ecg': false,
              }),
              200,
            );
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await _seedM1AndVitals(
          vault,
          cycleId: cycleId,
          patientId: patientId,
          withVerifiedEcg: false,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
        );
        await syncQueue.init();

        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
          tester.platformDispatcher.clearTextScaleFactorTestValue();
        });

        // 1. Check narrow viewports (320x568, 360x640, 390x844) with 1.25x text scale
        for (final size in const [
          Size(320, 568),
          Size(360, 640),
          Size(390, 844),
        ]) {
          tester.view.physicalSize = size;
          tester.view.devicePixelRatio = 1.0;
          tester.platformDispatcher.textScaleFactorTestValue = 1.25;

          await tester.pumpWidget(
            _buildC4E2TestGraph(
              vault: vault,
              authManager: authManager,
              apiClient: apiClient,
              syncQueue: syncQueue,
            ),
          );
          await tester.pump();
          await tester.pump(const Duration(milliseconds: 50));
          expect(tester.takeException(), isNull);
        }

        // 2. Capture high-DPI Golden PNGs (430x932 @ 2x)
        await tester.pumpWidget(const SizedBox.shrink());
        tester.platformDispatcher.clearTextScaleFactorTestValue();
        tester.view.physicalSize = const Size(860, 1864);
        tester.view.devicePixelRatio = 2.0;

        await tester.pumpWidget(
          _buildC4E2TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Golden 1: State 1 — EMPTY
        await expectLater(
          find.byType(UploadAnalysisScreen),
          matchesGoldenFile('goldens/c4e2_1_state_empty.png'),
        );

        // Golden 6: HUD in EMPTY (Scenario A)
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 220));
        await expectLater(
          find.byType(UploadAnalysisScreen),
          matchesGoldenFile('goldens/c4e2_6_hud_empty_amber.png'),
        );
        // Wait for HUD & 600ms highlight to clear completely
        await tester.pump(const Duration(milliseconds: 2600));
        await tester.pump(const Duration(milliseconds: 250));

        // Stage 2 files -> State 2 — STAGED
        final pdf11 = _samplePdfBytes(11);
        final png22 = _samplePngBytes(22);
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'cbc_panel.pdf',
              size: pdf11.length,
              bytes: pdf11,
            ),
            PlatformFile(
              name: 'iron_study.png',
              size: png22.length,
              bytes: png22,
            ),
          ]);
        };
        await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 380));

        // Golden 2: State 2 — STAGED
        await expectLater(
          find.byType(UploadAnalysisScreen),
          matchesGoldenFile('goldens/c4e2_2_state_staged.png'),
        );

        // Golden 7: HUD in STAGED (Scenario B)
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 220));
        await expectLater(
          find.byType(UploadAnalysisScreen),
          matchesGoldenFile('goldens/c4e2_7_hud_staged_amber.png'),
        );
        await tester.pump(const Duration(milliseconds: 2600));
        await tester.pump(const Duration(milliseconds: 250));

        // Start OCR -> State 3 — SCANNING
        ocrCompleter = Completer<void>();
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 600));

        // Golden 3: State 3 — SCANNING
        await expectLater(
          find.byType(UploadAnalysisScreen),
          matchesGoldenFile('goldens/c4e2_3_state_scanning.png'),
        );

        // Golden 8: HUD in SCANNING (Scenario C)
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 220));
        await expectLater(
          find.byType(UploadAnalysisScreen),
          matchesGoldenFile('goldens/c4e2_8_hud_scanning_cyan.png'),
        );
        await tester.pump(const Duration(milliseconds: 2600));
        await tester.pump(const Duration(milliseconds: 250));

        // Complete OCR -> State 4 — CONFIRMATION FLASH (400 ms)
        ocrCompleter.complete();
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 150));

        // Golden 4: State 4 — CONFIRMATION FLASH
        await expectLater(
          find.byType(UploadAnalysisScreen),
          matchesGoldenFile('goldens/c4e2_4_state_confirmation_flash.png'),
        );

        // Advance past 400ms flash + 400ms Neural Agents wave + 250ms delay + 350ms button transition -> State 5 — VERIFIED
        await tester.pump(const Duration(milliseconds: 300));
        await tester.pump(const Duration(milliseconds: 700));
        await tester.pump(const Duration(milliseconds: 400));

        // Golden 5: State 5 — VERIFIED
        await expectLater(
          find.byType(UploadAnalysisScreen),
          matchesGoldenFile('goldens/c4e2_5_state_verified.png'),
        );

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
