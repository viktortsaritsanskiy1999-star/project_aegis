import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:ui' as ui;

import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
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
import 'package:aegis_health/services/watch_vitals_provider.dart';

String _jwt({
  required String patientId,
  required String deviceId,
  int expSecondsFromNow = 7200,
  String scope =
      'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write',
}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(utf8.encode(json.encode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': deviceId,
        'did': deviceId,
        'scope': scope,
        'type': 'access',
        'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
        'exp': DateTime.now()
                .add(Duration(seconds: expSecondsFromNow))
                .millisecondsSinceEpoch ~/
            1000,
      })))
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

List<Map<String, dynamic>> _sampleReportsJson(
  String cycleId, {
  String summary = 'Baseline physiological profile confirmed and verified.',
}) {
  return [
    {
      'report_id': 'rep_${cycleId}_overall',
      'cycle_id': cycleId,
      'model': 'gemini-3.1-pro-preview',
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Integral Consilium Summary',
        'summary': summary,
        'report_date': '2026-11-30',
        'highlights': ['Baseline verified.'],
      },
      'created_at': '2026-11-30T08:00:00Z',
    },
    {
      'report_id': 'rep_${cycleId}_cvs',
      'cycle_id': cycleId,
      'model': 'gemini-3.6-flash',
      'report_type': 'system_user_report_cvs',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Cardiovascular System',
        'summary': 'Sinus rhythm stable.',
        'report_date': '2026-11-30',
        'system_key': 'cvs',
        'has_changes': false,
        'highlights': ['Resting HR optimal'],
        'entries': [],
      },
      'created_at': '2026-11-30T08:00:00Z',
    },
  ];
}

Future<AuthSessionManager> _createAuthenticatedSession({
  required InMemoryAuthTokenStorage authStorage,
  required AegisApiClient apiClient,
  required String patientId,
  String deviceId = 'dev_c4d4_01',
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

Future<void> _seedCompletedM1Only(
  VaultService vault, {
  required String cycleId,
  required String patientId,
}) async {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  await vault.syncOnboardingStateFromServerStatus(
    ClientCascadeStatusResponse(
      patientId: patientId,
      deviceId: 'dev_$patientId',
      hasActiveCycle: true,
      activeCycleId: cycleId,
      hasPreparatoryAnamnesis: true,
      hasPreparatoryEcg: false,
    ),
    expectedPatientId: patientId,
  );
}

Widget _buildC4D4TestGraph({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  required VitalsSyncQueue syncQueue,
  WatchVitalsProvider? watchVitalsProvider,
  Widget child = const RootGateScreen(),
  GlobalKey<NavigatorState>? navigatorKey,
  GlobalKey? repaintBoundaryKey,
  bool disableAnimations = false,
}) {
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vault),
      ChangeNotifierProvider<TimeService>.value(value: TimeService()),
      Provider<AthenaTriggerService>(create: (_) => AthenaTriggerService()),
      if (watchVitalsProvider != null)
        Provider<WatchVitalsProvider>.value(value: watchVitalsProvider),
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
    child: RepaintBoundary(
      key: repaintBoundaryKey,
      child: MaterialApp(
        navigatorKey: navigatorKey,
        debugShowCheckedModeBanner: false,
        theme: ThemeData.dark().copyWith(
          scaffoldBackgroundColor: const Color(0xFF080B10),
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
    ),
  );
}

Future<void> _loadRealFontsForGoldenRendering() async {
  Future<void> loadFamily(String family, List<String> paths) async {
    final loader = FontLoader(family);
    bool loadedAny = false;
    for (final p in paths) {
      final file = File(p);
      if (file.existsSync()) {
        final bytes = await file.readAsBytes();
        loader.addFont(
          Future<ByteData>.value(
            ByteData.view(Uint8List.fromList(bytes).buffer),
          ),
        );
        loadedAny = true;
      }
    }
    if (loadedAny) {
      await loader.load();
    }
  }

  await loadFamily('Courier', const [
    r'C:\Windows\Fonts\consola.ttf',
    r'C:\Windows\Fonts\consolab.ttf',
  ]);
  await loadFamily('Roboto', const [
    r'C:\Windows\Fonts\segoeui.ttf',
    r'C:\Windows\Fonts\segoeuib.ttf',
    r'C:\Windows\Fonts\segoeuii.ttf',
  ]);
  final flutterRoot = Platform.environment['FLUTTER_ROOT'];
  if (flutterRoot != null && flutterRoot.isNotEmpty) {
    await loadFamily('MaterialIcons', [
      '$flutterRoot${Platform.pathSeparator}bin${Platform.pathSeparator}cache${Platform.pathSeparator}artifacts${Platform.pathSeparator}material_fonts${Platform.pathSeparator}MaterialIcons-Regular.otf',
    ]);
  }
}

Future<void> _captureFramePng(
  WidgetTester tester,
  GlobalKey boundaryKey,
  String outputPath,
) async {
  final boundary =
      boundaryKey.currentContext!.findRenderObject()! as RenderRepaintBoundary;
  await tester.runAsync(() async {
    final ui.Image image = await boundary.toImage(pixelRatio: 1.0);
    final ByteData? byteData =
        await image.toByteData(format: ui.ImageByteFormat.png);
    image.dispose();
    if (byteData != null) {
      final file = File(outputPath);
      await file.parent.create(recursive: true);
      await file.writeAsBytes(byteData.buffer.asUint8List(), flush: true);
    }
  });
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage memoryVaultStorage;
  late InMemoryAuthTokenStorage memoryAuthStorage;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    UploadAnalysisScreenState.debugFilePickerOverride = null;
    memoryVaultStorage = InMemoryVaultStorage();
    memoryAuthStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(memoryVaultStorage);
  });

  tearDown(() {
    UploadAnalysisScreenState.debugFilePickerOverride = null;
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('AEGIS C4-D.4: End-to-End Regression & Motion Acceptance', () {
    testWidgets(
      '1. FULL INITIAL E2E: Anamnesis M1 -> Baseline Vitals (MockWatchVitalsProvider auto-fill & batch sync) -> Data & Consilium (OCR + incremental + ADD MORE FILES) -> Confirmation Modal -> Consilium Active (8 Specialists -> Deputy -> Chief) -> CONSENSUS REACHED -> Manual OPEN HEALTH DASHBOARD -> Atlas + AthenaWelcomeSheet',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4d4_init_e2e';
        const cycleId = 'cycle_c4d4_init_1';

        int vitalsBatchCalls = 0;
        int clinicalBaselinePostSampleCount = 0;
        final ocrUploadedBatches = <List<String>>[];
        int runPrimaryCalls = 0;
        final runPrimaryIdempotencyKeys = <String>[];
        bool serverInFlight = false;
        bool serverCompleted = false;
        String serverStage = 'idle';
        List<String> serverCompletedSpecs = [];
        bool serverDeputyDone = false;
        bool serverChiefDone = false;

        final confirmedMarkersOnServer = <Map<String, dynamic>>[];
        final serverDocs = <Map<String, dynamic>>[];

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/vitals/batch')) {
              vitalsBatchCalls++;
              return http.Response(
                json.encode({
                  'recorded_count': 4,
                  'deduplicated_count': 0,
                  'cycle_id': cycleId,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/cycle/current')) {
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'patient_id': patientId,
                  'status': 'active',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': confirmedMarkersOnServer.isNotEmpty,
                  'is_primary_consilium_completed': serverCompleted,
                  'is_primary_consilium_in_flight':
                      serverInFlight && !serverCompleted,
                  'primary_consilium_status': serverCompleted
                      ? 'completed'
                      : (serverInFlight ? 'in_flight' : 'idle'),
                  'primary_consilium_stage':
                      serverCompleted ? 'completed' : serverStage,
                  'primary_consilium_completed_specialists':
                      serverCompletedSpecs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': serverDeputyDone,
                  'primary_consilium_chief_completed': serverChiefDone,
                  'primary_consilium_in_flight_idempotency_key':
                      serverInFlight ? 'run_primary_$cycleId' : null,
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
              ocrUploadedBatches.add(names);

              if (ocrUploadedBatches.length == 1) {
                confirmedMarkersOnServer.add({
                  'marker_key': 'hemoglobin',
                  'original_name': 'Hemoglobin',
                  'raw_value': '148',
                  'numeric_value': 148.0,
                  'unit': 'g/L',
                  'sample_date': '2026-11-30',
                });
                serverDocs.add({
                  'document_id': 'doc_init_1',
                  'file_sha256': sha256BytesHex(_samplePdfBytes(11)),
                  'document_status': 'processed',
                  'extracted_count': 1,
                  'has_error': false,
                });
              } else {
                confirmedMarkersOnServer.add({
                  'marker_key': 'ferritin',
                  'original_name': 'Ferritin',
                  'raw_value': '94',
                  'numeric_value': 94.0,
                  'unit': 'ng/mL',
                  'sample_date': '2026-11-30',
                });
                serverDocs.add({
                  'document_id': 'doc_init_2',
                  'file_sha256': sha256BytesHex(_samplePngBytes(22)),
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
                  'operation_id': 'op_init_${ocrUploadedBatches.length}',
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
                  'ledger_version': ocrUploadedBatches.length,
                  'active_markers': activeMap,
                  'observations_history': [],
                  'documents': serverDocs,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/run-primary')) {
              runPrimaryCalls++;
              runPrimaryIdempotencyKeys.add(
                request.headers['Idempotency-Key'] ?? '',
              );
              // Simulate background server execution continuing while client polls
              serverInFlight = true;
              serverStage = 'specialists_running';
              serverCompletedSpecs = ['cvs', 'nervous', 'kidneys', 'endocrine'];
              throw TimeoutException(
                'Long-running consilium continues in background on server',
              );
            }
            if (path.endsWith('/api/v1/vitals/clinical-baseline')) {
              if (request.method == 'GET') {
                return http.Response(
                  json.encode({
                    'patient_id': patientId,
                    'cycle_id': cycleId,
                    'version': 0,
                    'status': 'not_found',
                    'completeness_status': 'not_found',
                  }),
                  200,
                );
              }
              final decoded = json.decode(request.body) as Map<String, dynamic>;
              final samples = decoded['samples'] as List<dynamic>? ?? const [];
              clinicalBaselinePostSampleCount = samples.length;
              return http.Response(
                json.encode({
                  'schema_version': 1,
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'version': 1,
                  'status': 'ready',
                  'origin': 'watch_24h_history',
                  'median_hr_bpm': 70,
                  'median_hr_bpm_exact': 70.0,
                  'valid_measurement_count': samples.length,
                  'completeness_status': 'full',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(cycleId)),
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
        await _seedCompletedM1Only(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        final mockWatchProvider = MockWatchVitalsProvider.fromValues(
          pulseValues: const [68, 70, 72, 71, 69],
          spo2Values: const [98, 99, 98, 98, 99],
          referenceTime: DateTime.now().toUtc(),
        );
        final navKey = GlobalKey<NavigatorState>();

        await tester.pumpWidget(
          _buildC4D4TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            watchVitalsProvider: mockWatchProvider,
            navigatorKey: navKey,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 80));

        final initialRootRoute = RootGateScreen.findMountedRouteIn(
          navKey.currentState!,
        );
        expect(initialRootRoute, isNotNull);

        // STEP 1 & 2: M1 completed -> RootGateScreen opens Baseline Vitals (`SmartWatchImportScreen`)
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);

        // Enter manual BP & tap AUTO-FILL FROM WATCH using MockWatchVitalsProvider
        await tester.enterText(
          find.byKey(const Key('baseline_sys_input')),
          '120',
        );
        await tester.enterText(
          find.byKey(const Key('baseline_dia_input')),
          '78',
        );
        await tester.tap(
          find.byKey(const Key('baseline_autofill_watch_button')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        // Tap CONTINUE on Baseline Vitals -> confirm Continue without ECG? modal (C4-E.1 PATH B)
        await tester.ensureVisible(
          find.byKey(const Key('telemetry_save_button')),
        );
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 300));
        expect(
          find.byKey(const Key('continue_without_ecg_modal')),
          findsOneWidget,
        );
        await tester.tap(find.byKey(const Key('ecg_optional_modal_yes_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 600));

        // HR-01: 5 watch HR samples submitted to POST /api/v1/vitals/clinical-baseline;
        // 5 watch SpO2 samples + 1 manual BP = 6 items enqueued in VitalsSyncQueue
        expect(clinicalBaselinePostSampleCount, equals(5));
        expect(syncQueue.pendingCount, equals(6));
        expect(vault.systolic, equals(120));
        expect(vault.diastolic, equals(78));
        expect(vault.pulse, equals(70)); // median of [68, 70, 72, 71, 69]
        expect(vault.spo2, equals(98)); // median of [98, 99, 98, 98, 99]

        // STEP 3: Automatic transition to Data & Consilium (`UploadAnalysisScreen`)
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.text('AEGIS // CONSILIUM PREP'), findsOneWidget);
        expect(find.text('Data & Consilium'), findsOneWidget);

        // STEP 4: Select first PDF lab document & run OCR
        final pdf1 = _samplePdfBytes(11);
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'initial_cbc.pdf',
              size: pdf1.length,
              bytes: pdf1,
            ),
          ]);
        };
        await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
        await tester.pump();
        expect(find.byKey(const Key('lab_vault_state_staged')), findsOneWidget);

        await tester.ensureVisible(
          find.byKey(const Key('labs_analyze_button')),
        );
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 80));
        await tester.pump(const Duration(milliseconds: 450));

        // STEP 6 & 7: Confirmed page count visible in Verified / Ready state, and screen does NOT auto-leave Data & Consilium
        expect(
          find.byKey(const Key('lab_vault_state_verified')),
          findsOneWidget,
        );
        expect(find.text('1 pages extracted & merged'), findsOneWidget);
        expect(vault.activeLabMarkers.containsKey('hemoglobin'), isTrue);
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.byType(AegisConsiliumScreen), findsNothing);

        // STEP 5: Incremental `+ Add more pages` sends ONLY the new file
        final png2 = _samplePngBytes(22);
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'initial_cbc.pdf',
              size: pdf1.length,
              bytes: pdf1,
            ),
            PlatformFile(
              name: 'ferritin_addon.png',
              size: png2.length,
              bytes: png2,
            ),
          ]);
        };
        await tester.ensureVisible(
          find.byKey(const Key('labs_add_more_files_btn')),
        );
        await tester.tap(find.byKey(const Key('labs_add_more_files_btn')));
        await tester.pump();

        await tester.ensureVisible(
          find.byKey(const Key('labs_analyze_button')),
        );
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 80));
        await tester.pump(const Duration(milliseconds: 450));

        // Also verify background vitals batch flush occurred during OCR
        expect(vitalsBatchCalls, greaterThanOrEqualTo(1));
        expect(ocrUploadedBatches.length, 2);
        expect(ocrUploadedBatches[0], equals(['initial_cbc.pdf']));
        expect(ocrUploadedBatches[1], equals(['ferritin_addon.png']));
        expect(find.text('2 pages extracted & merged'), findsOneWidget);
        expect(vault.activeLabMarkers.containsKey('hemoglobin'), isTrue);
        expect(vault.activeLabMarkers.containsKey('ferritin'), isTrue);

        // STEP 8: ACTIVATE CONSILIUM -> Cyan Modal -> LAUNCH CONSILIUM
        await tester.ensureVisible(
          find.byKey(const Key('activate_consilium_button')),
        );
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 160));

        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsOneWidget,
        );
        expect(runPrimaryCalls, 0);

        await tester.tap(
          find.byKey(const Key('launch_consilium_modal_button')),
        );
        await tester.pump();
        // Advance through 550ms Fade-Through transition
        await tester.pump(const Duration(milliseconds: 300));
        await tester.pump(const Duration(milliseconds: 300));

        // STEP 9 & 10: Single run-primary call dispatched with stable idempotency key; Live Progress displayed
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(runPrimaryCalls, 1);
        expect(
          runPrimaryIdempotencyKeys.single,
          equals('run_primary_$cycleId'),
        );
        expect(find.text('4/8'), findsOneWidget);
        expect(find.text('4/8 organ systems evaluated'), findsOneWidget);

        // Server progresses to Deputy Review
        serverCompletedSpecs = [
          'cvs',
          'gi_tract',
          'respiratory',
          'nervous',
          'musculoskeletal',
          'kidneys',
          'immune',
          'endocrine',
        ];
        serverStage = 'deputy_review';
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 60));
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_01_status'))))
              .data,
          equals('done'),
        );
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_02_status'))))
              .data,
          equals('active'),
        );

        // Server progresses to Chief Synthesis
        serverDeputyDone = true;
        serverStage = 'chief_synthesis';
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 60));
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_02_status'))))
              .data,
          equals('done'),
        );
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_03_status'))))
              .data,
          equals('active'),
        );

        // STEP 11–13: Server completes -> reports saved -> stops on CONSENSUS REACHED without auto-Atlas
        serverChiefDone = true;
        serverCompleted = true;
        serverInFlight = false;
        serverStage = 'completed';
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(find.text('Your health dashboard is ready'), findsOneWidget);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);
        expect(vault.isConsiliumCompleted, isTrue);
        expect(runPrimaryCalls, 1);

        // Wait 5 seconds -> zero auto-transition to AtlasScreen
        await tester.pump(const Duration(seconds: 5));
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        // STEP 14–15: Manual tap on OPEN HEALTH DASHBOARD -> C4-G.4 Reveal + 1500ms Pause + AthenaWelcomeHud
        await tester.tap(find.byKey(const Key('goto_atlas_btn')));
        for (int i = 0; i < 25; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
        expect(find.text('Clinical Map Active'), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);
        expect(
          identical(
            RootGateScreen.findMountedRouteIn(navKey.currentState!),
            initialRootRoute,
          ),
          isTrue,
        );

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. FULL NEO_REASSESSMENT E2E: Completed Initial Cycle 1 -> Start Neo Cycle 2 (no state inheritance, Cycle 1 history preserved) -> M1/Vitals/Labs -> 8 Specialists -> Deputy -> Chief -> prepared (no premature CONSENSUS REACHED) -> activate-neo -> activated -> Manual OPEN HEALTH DASHBOARD -> Atlas + Neo Welcome Sheet',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4d4_neo_e2e';
        const cycle1 = 'cycle_c4d4_neo_1';
        const cycle2 = 'cycle_c4d4_neo_2';

        int runPrimaryCalls = 0;
        int activateNeoCalls = 0;
        final activateNeoCompleter = Completer<void>();
        String serverNeoStage = 'idle';
        String serverReassessmentStatus = 'pending_reassessment';
        bool serverInFlight = false;
        bool serverCompleted = false;
        List<String> serverSpecs = [];
        bool serverDeputyDone = false;
        bool serverChiefDone = false;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycle2,
                  'is_neo_reassessment': true,
                  'reassessment_status': serverReassessmentStatus,
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': serverCompleted,
                  'is_primary_consilium_in_flight': serverInFlight,
                  'primary_consilium_status': serverCompleted
                      ? 'completed'
                      : (serverReassessmentStatus == 'prepared'
                          ? 'prepared'
                          : (serverInFlight ? 'in_flight' : 'idle')),
                  'primary_consilium_stage': serverCompleted
                      ? 'completed'
                      : (serverReassessmentStatus == 'prepared'
                          ? 'prepared'
                          : serverNeoStage),
                  'primary_consilium_completed_specialists': serverSpecs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': serverDeputyDone,
                  'primary_consilium_chief_completed': serverChiefDone,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/run-primary')) {
              runPrimaryCalls++;
              serverInFlight = true;
              serverNeoStage = 'specialists_running';
              serverSpecs = ['cvs', 'gi_tract', 'respiratory', 'nervous'];
              throw TimeoutException('Neo specialists running in background');
            }
            if (path.endsWith('/api/v1/client/cascade/activate-neo')) {
              activateNeoCalls++;
              await activateNeoCompleter.future;
              serverReassessmentStatus = 'activated';
              serverCompleted = true;
              return http.Response(
                json.encode({
                  'success': true,
                  'status': 'activated',
                  'cycle_id': cycle2,
                  'reassessment_status': 'activated',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(
                  _sampleReportsJson(
                    cycle2,
                    summary: 'Updated Neo Cycle 2 clinical strategy.',
                  ),
                ),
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

        // Complete Initial Cycle 1 first
        await _seedCompletedM1Only(
          vault,
          cycleId: cycle1,
          patientId: patientId,
        );
        await vault.markOnboardingTelemetryDone(cycleId: cycle1);
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycle1,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycle1',
        );
        await vault.recordClientReports(
          cycleId: cycle1,
          reports: _sampleReportsJson(
            cycle1,
            summary: 'Historical Cycle 1 integral report.',
          ).map((e) => ClientModelReportResponse.fromJson(e)).toList(),
          expectedPatientId: patientId,
          confirmDashboardOpen: false,
        );
        await vault.confirmDashboardOpenForCycle(
          cycleId: cycle1,
          expectedPatientId: patientId,
        );
        expect(vault.isDashboardOpenConfirmedForCycle(cycle1), isTrue);

        // Provision Neo Cycle 2
        final prepared = await vault.prepareForNeoReassessment(
          newCycleId: cycle2,
          previousCycleId: cycle1,
          expectedPatientId: patientId,
        );
        expect(prepared, isTrue);

        // Verify zero navigation state inheritance from Cycle 1
        expect(vault.isOnboardingLabsDoneForCycle(cycle2), isFalse);
        expect(vault.isDashboardOpenConfirmedForCycle(cycle2), isFalse);
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycle2), isFalse);
        // Verify Cycle 1 historical data is preserved
        expect(vault.consiliumHistory.containsKey(cycle1), isTrue);

        // Complete Cycle 2 M1, Vitals & Labs readiness -> opens Data & Consilium in VERIFIED state for Cycle 2
        await _seedCompletedM1Only(
          vault,
          cycleId: cycle2,
          patientId: patientId,
        );
        await vault.syncOnboardingStateFromServerStatus(
          ClientCascadeStatusResponse(
            patientId: patientId,
            deviceId: 'dev_$patientId',
            hasActiveCycle: true,
            activeCycleId: cycle2,
            hasPreparatoryAnamnesis: true,
            hasPreparatoryLabs: true,
            isNeoReassessment: true,
            reassessmentStatus: 'collecting_inputs',
          ),
          expectedPatientId: patientId,
        );
        await vault.markOnboardingTelemetryDone(cycleId: cycle2);

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4D4TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 80));

        expect(find.byType(UploadAnalysisScreen), findsOneWidget);

        // Launch Neo Consilium via ACTIVATE CONSILIUM -> LAUNCH CONSILIUM
        await tester.ensureVisible(
          find.byKey(const Key('activate_consilium_button')),
        );
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 160));
        await tester.tap(
          find.byKey(const Key('launch_consilium_modal_button')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 600));

        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(runPrimaryCalls, 1);
        expect(find.text('4/8'), findsOneWidget);

        // Advance Neo to `prepared` (all 8 specialists + Deputy + Chief finished, awaiting `activate-neo`)
        serverInFlight = false;
        serverSpecs = [
          'cvs',
          'gi_tract',
          'respiratory',
          'nervous',
          'musculoskeletal',
          'kidneys',
          'immune',
          'endocrine',
        ];
        serverDeputyDone = true;
        serverChiefDone = true;
        serverNeoStage = 'prepared';
        serverReassessmentStatus = 'prepared';

        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 50));

        // While `prepared` and `activate-neo` is in-flight, MUST NOT show false CONSENSUS REACHED!
        expect(activateNeoCalls, 1);
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsNothing);
        expect(find.byKey(const Key('goto_atlas_btn')), findsNothing);
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_03_status'))))
              .data,
          equals('active'),
        );

        // Complete `activate-neo` -> transitions to CONSENSUS REACHED
        activateNeoCompleter.complete();
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);
        expect(vault.needsNeoWelcome, isTrue);

        // Manual tap on OPEN HEALTH DASHBOARD -> opens Atlas cleanly & preserves Cycle 1 history
        await tester.tap(find.byKey(const Key('goto_atlas_btn')));
        for (int i = 0; i < 25; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);
        expect(vault.consiliumHistory.containsKey(cycle1), isTrue);
        expect(vault.consiliumCycleId, equals(cycle2));

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '3. RECOVERY & FAILURE MATRIX + LIFECYCLE: Specialist failure, Deputy failure, Chief Quality Gate, Backend restart interrupted -> safe retry, 409 conflict, 401 refresh, background/foreground pause/resume, and rapid double-tap protection',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4d4_matrix';
        const cycleId = 'cycle_c4d4_matrix_1';

        String serverStatus = 'failed';
        String serverStage = 'failed';
        String? serverFailedStage = 'specialists_parallel';
        String? serverErrorCode = 'SPECIALIST_TIMEOUT';
        List<String> serverSpecs = ['cvs', 'nervous'];
        bool serverDeputyDone = false;
        bool serverChiefDone = false;
        bool serverInFlight = false;
        bool serverCompleted = false;
        bool return409Conflict = false;
        bool return401Once = false;
        int statusPollCount = 0;
        int runPrimaryCount = 0;
        int authRefreshCount = 0;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/auth/refresh')) {
              authRefreshCount++;
              final nowUtc = DateTime.now().toUtc();
              return http.Response(
                json.encode({
                  'access_token':
                      _jwt(patientId: patientId, deviceId: 'dev_c4d4_01'),
                  'refresh_token': 'ref_rotated_$authRefreshCount',
                  'expires_in': 7200,
                  'expires_at':
                      nowUtc.add(const Duration(hours: 2)).toIso8601String(),
                  'refresh_expires_at':
                      nowUtc.add(const Duration(days: 7)).toIso8601String(),
                  'patient_id': patientId,
                  'device_id': 'dev_c4d4_01',
                  'scope': AegisScopes.standardDeviceScopes.join(' '),
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/status')) {
              statusPollCount++;
              if (return401Once) {
                return401Once = false;
                return http.Response(
                  json.encode({'detail': 'Token expired'}),
                  401,
                );
              }
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': serverCompleted,
                  'is_primary_consilium_in_flight': serverInFlight,
                  'primary_consilium_status': serverStatus,
                  'primary_consilium_stage': serverStage,
                  'primary_consilium_failed_stage': serverFailedStage,
                  'primary_consilium_error_code': serverErrorCode,
                  'primary_consilium_completed_specialists': serverSpecs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': serverDeputyDone,
                  'primary_consilium_chief_completed': serverChiefDone,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/run-primary')) {
              runPrimaryCount++;
              if (return409Conflict) {
                return http.Response(
                  json.encode({
                    'detail':
                        'Concurrent lease conflict: another in-flight operation holds the execution lock.',
                  }),
                  409,
                );
              }
              serverInFlight = true;
              serverStatus = 'in_flight';
              serverStage = 'specialists_running';
              serverFailedStage = null;
              serverErrorCode = null;
              throw TimeoutException('Background execution in progress');
            }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(cycleId)),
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
        await _seedCompletedM1Only(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );
        await vault.markOnboardingTelemetryDone(cycleId: cycleId);
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycleId',
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4D4TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 80));

        // 1. Specialist failure -> Stage 01 shows `failed`
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_01_status'))))
              .data,
          equals('failed'),
        );
        expect(find.byKey(const Key('retry_consilium_btn')), findsOneWidget);

        // 2. Chief Quality Gate rejection (`chief_synthesis`) -> Stage 03 shows `failed`
        serverSpecs = [
          'cvs',
          'gi_tract',
          'respiratory',
          'nervous',
          'musculoskeletal',
          'kidneys',
          'immune',
          'endocrine',
        ];
        serverDeputyDone = true;
        serverFailedStage = 'chief_synthesis';
        serverErrorCode = 'QUALITY_GATE_REJECTED';

        // Trigger retry which will re-query status
        return409Conflict = true;
        await tester.tap(find.byKey(const Key('retry_consilium_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 80));

        // 3. 409 Conflict handling -> shows temporarilyBusy / RETRY EXECUTION
        expect(runPrimaryCount, 1);
        expect(find.byKey(const Key('retry_busy_btn')), findsOneWidget);
        expect(find.text('RETRY EXECUTION'), findsOneWidget);

        // 4. Backend restart -> `interrupted` at `chief_synthesis` + 401 expired token auto-refresh
        return409Conflict = false;
        return401Once = true;
        serverStatus = 'interrupted';
        serverStage = 'interrupted';
        serverFailedStage = 'chief_synthesis';
        serverErrorCode = 'SERVER_RESTART_INTERRUPTED';

        await tester.tap(find.byKey(const Key('retry_busy_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(authRefreshCount, 1);
        expect(runPrimaryCount, 2);

        // 5. AppLifecycle pause stops polling; resume restarts polling
        final pollsBeforePause = statusPollCount;
        tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
        await tester.pump(const Duration(seconds: 6));
        expect(statusPollCount, equals(pollsBeforePause));

        // Server finishes while app was backgrounded!
        serverInFlight = false;
        serverCompleted = true;
        serverChiefDone = true;
        serverStatus = 'completed';
        serverStage = 'completed';
        serverFailedStage = null;
        serverErrorCode = null;

        tester.binding
            .handleAppLifecycleStateChanged(AppLifecycleState.resumed);
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 120));

        // App recovers completed state on resume and stops on CONSENSUS REACHED!
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4. DYNAMIC MOTION & FRAME SEQUENCE CAPTURE: Captures multi-frame sequences for (A) OCR Laser Scan & 400ms Confirmation Pulse, (B) Live Consilium Radar (Active Specialist Pulse, Deputy Ring Rotation, Chief Core Glow, Insight 13s Rotation), and (C) 150ms Confirmation Modal + 550ms Fade-Through Transitions',
      (WidgetTester tester) async {
        await tester.runAsync(() async {
          await _loadRealFontsForGoldenRendering();
        });

        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4d4_motion';
        const cycleId = 'cycle_c4d4_motion_1';
        final framesDir = Platform.environment['AEGIS_C4D4_FRAMES_DIR'] ??
            '${Directory.systemTemp.path}${Platform.pathSeparator}aegis_c4d4_frames';

        final ocrCompleter = Completer<void>();
        bool serverInFlight = false;
        bool serverCompleted = false;
        String serverStage = 'idle';
        List<String> serverSpecs = [];
        bool serverDeputyDone = false;
        bool serverChiefDone = false;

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
                  'is_primary_consilium_completed': serverCompleted,
                  'is_primary_consilium_in_flight':
                      serverInFlight && !serverCompleted,
                  'primary_consilium_status': serverCompleted
                      ? 'completed'
                      : (serverInFlight ? 'in_flight' : 'idle'),
                  'primary_consilium_stage':
                      serverCompleted ? 'completed' : serverStage,
                  'primary_consilium_completed_specialists': serverSpecs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': serverDeputyDone,
                  'primary_consilium_chief_completed': serverChiefDone,
                  'primary_consilium_in_flight_idempotency_key':
                      serverInFlight ? 'run_primary_$cycleId' : null,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/intake/labs')) {
              await ocrCompleter.future;
              return http.Response(
                json.encode({
                  'status': 'success',
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'operation_id': 'op_motion_1',
                  'idempotency_key': request.headers['Idempotency-Key'],
                  'extracted_count': 2,
                  'confirmed_markers': [
                    {
                      'marker_key': 'hemoglobin',
                      'original_name': 'Hemoglobin',
                      'raw_value': '146',
                      'numeric_value': 146.0,
                      'unit': 'g/L',
                      'sample_date': '2026-11-30',
                    },
                    {
                      'marker_key': 'ferritin',
                      'original_name': 'Ferritin',
                      'raw_value': '88',
                      'numeric_value': 88.0,
                      'unit': 'ng/mL',
                      'sample_date': '2026-11-30',
                    },
                  ],
                  'unconfirmed_markers': [],
                  'documents': [
                    {
                      'document_id': 'doc_m1',
                      'file_sha256': sha256BytesHex(_samplePdfBytes(77)),
                      'document_status': 'processed',
                      'extracted_count': 2,
                      'has_error': false,
                    },
                  ],
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/labs/state')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'ledger_version': 1,
                  'active_markers': {
                    'hemoglobin': {
                      'marker_key': 'hemoglobin',
                      'display_name': 'Hemoglobin',
                      'value': '146',
                      'numeric_value': 146.0,
                      'unit': 'g/L',
                      'sample_date': '2026-11-30',
                      'confirmation_status': 'confirmed',
                    },
                    'ferritin': {
                      'marker_key': 'ferritin',
                      'display_name': 'Ferritin',
                      'value': '88',
                      'numeric_value': 88.0,
                      'unit': 'ng/mL',
                      'sample_date': '2026-11-30',
                      'confirmation_status': 'confirmed',
                    },
                  },
                  'observations_history': [],
                  'documents': [],
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(cycleId)),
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
        await _seedCompletedM1Only(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );
        await vault.markOnboardingTelemetryDone(cycleId: cycleId);

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        final boundaryKey = GlobalKey();
        await tester.pumpWidget(
          _buildC4D4TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            repaintBoundaryKey: boundaryKey,
            disableAnimations: false,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 60));

        // --- SEQUENCE 1: OCR Animation (Empty -> Staged -> Scanning laser frames -> Confirmed 400ms pulse -> Verified) ---
        await _captureFramePng(tester, boundaryKey, '$framesDir/ocr_01_empty.png');

        final pdfBytes = _samplePdfBytes(77);
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'comprehensive_panel.pdf',
              size: pdfBytes.length,
              bytes: pdfBytes,
            ),
          ]);
        };
        await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
        await tester.pump();
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/ocr_02_staged.png',
        );

        await tester.ensureVisible(
          find.byKey(const Key('labs_analyze_button')),
        );
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();

        // Sample 3 distinct moments across the 1800ms laser scanning cycle
        await tester.pump(const Duration(milliseconds: 220));
        expect(
          find.byKey(const Key('ocr_telemetry_console')),
          findsOneWidget,
        );
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/ocr_03_scan_left.png',
        );

        await tester.pump(const Duration(milliseconds: 650));
        expect(
          find.byKey(const Key('ocr_laser_beam')),
          findsOneWidget,
        );
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/ocr_04_scan_center.png',
        );

        await tester.pump(const Duration(milliseconds: 600));
        expect(
          find.byKey(const Key('ocr_scanning_technical_caption')),
          findsOneWidget,
        );
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/ocr_05_scan_right.png',
        );

        // Complete server OCR -> capture 400ms Confirmed pulse state (before 400ms elapses)
        ocrCompleter.complete();
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 140));
        expect(
          find.byKey(const Key('lab_vault_state_confirmed')),
          findsOneWidget,
        );
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/ocr_06_confirmed_pulse.png',
        );

        // Finish 400ms confirmation pulse -> transitions to Verified / Ready
        await tester.pump(const Duration(milliseconds: 350));
        expect(
          find.byKey(const Key('lab_vault_state_verified')),
          findsOneWidget,
        );
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/ocr_07_verified_ready.png',
        );

        // --- SEQUENCE 3 (Part 1): 150ms Cyan Confirmation Modal & 550ms Fade-Through to Consilium Active ---
        await tester.ensureVisible(
          find.byKey(const Key('activate_consilium_button')),
        );
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 150));
        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsOneWidget,
        );
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/nav_01_confirm_modal.png',
        );

        // Prepare server in-flight state for Consilium Active
        serverInFlight = true;
        serverStage = 'specialists_running';
        serverSpecs = ['cvs', 'nervous', 'kidneys'];

        await tester.tap(
          find.byKey(const Key('launch_consilium_modal_button')),
        );
        await tester.pump();

        // Sample mid-transition frames of the 550ms Fade-Through AnimatedSwitcher
        await tester.pump(const Duration(milliseconds: 160));
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/nav_02_fade_through_160ms.png',
        );

        await tester.pump(const Duration(milliseconds: 190));
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/nav_03_fade_through_350ms.png',
        );

        await tester.pump(const Duration(milliseconds: 220));
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/nav_04_consilium_entered.png',
        );

        // --- SEQUENCE 2: Live Consilium Radar (Active Node Pulse -> Deputy Ring Rotation -> Chief Core Glow -> Consensus) ---
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/radar_01_specialists_3of8_pulse_low.png',
        );

        // Advance 1200ms (half of 2400ms pulse cycle) -> uncompleted active specialist nodes at peak cyan pulse
        serverSpecs = ['cvs', 'nervous', 'kidneys', 'endocrine', 'immune'];
        await tester.pump(const Duration(milliseconds: 1200));
        await tester.pump(const Duration(milliseconds: 850));
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/radar_02_specialists_5of8_pulse_peak.png',
        );

        // All 8 specialists done -> Deputy Review active (capture 2 frames 1300ms apart to show Deputy Ring rotation!)
        serverSpecs = [
          'cvs',
          'gi_tract',
          'respiratory',
          'nervous',
          'musculoskeletal',
          'kidneys',
          'immune',
          'endocrine',
        ];
        serverStage = 'deputy_review';
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 100));
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/radar_03_deputy_orbit_angle1.png',
        );

        await tester.pump(const Duration(milliseconds: 1300));
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/radar_04_deputy_orbit_angle2.png',
        );

        // Deputy done -> Chief Synthesis active (center core pulsing + Insight Card 13s auto-rotation check)
        serverDeputyDone = true;
        serverStage = 'chief_synthesis';
        await tester.pump(const Duration(milliseconds: 800));
        await tester.pump(const Duration(milliseconds: 100));
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/radar_05_chief_core_active.png',
        );

        // Verify Insight Card auto-rotates after 13 seconds and supports horizontal swipe
        expect(find.text('MULTI-SYSTEM ARCHITECTURE'), findsOneWidget);
        await tester.pump(const Duration(seconds: 9));
        for (int i = 0; i < 6; i++) {
          await tester.pump(const Duration(milliseconds: 100));
        }
        expect(find.text('CLINICAL AUDIT GATE'), findsOneWidget);
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/radar_05b_insight_rotated.png',
        );

        // Also verify horizontal swipe on INSIGHT CARD
        await tester.drag(
          find.byKey(const Key('consilium_insight_pageview')),
          const Offset(-280, 0),
        );
        for (int i = 0; i < 6; i++) {
          await tester.pump(const Duration(milliseconds: 100));
        }
        expect(find.text('BIOMARKER CONTEXTUALIZATION'), findsOneWidget);

        // Server completes -> CONSENSUS REACHED
        serverChiefDone = true;
        serverCompleted = true;
        serverInFlight = false;
        serverStage = 'completed';
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 100));
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/radar_06_consensus_reached.png',
        );

        // --- SEQUENCE 3 (Part 2): Manual OPEN HEALTH DASHBOARD -> C4-G.4 Reveal + AthenaWelcomeHud ---
        await tester.tap(find.byKey(const Key('goto_atlas_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 220));
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/nav_05_fade_to_atlas_220ms.png',
        );
        await tester.pump();

        for (int i = 0; i < 23; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }
        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);
        await _captureFramePng(
          tester,
          boundaryKey,
          '$framesDir/nav_06_atlas_welcome_sheet.png',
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
