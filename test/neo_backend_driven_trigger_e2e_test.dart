import 'dart:convert';
import 'dart:io';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/main.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/neo_cycle_ui_controller.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'support/managed_mock_backend.dart';

/// Real Backend-Driven NEO Trigger End-to-End Integration Test.
///
/// Connects real Flutter (`RootGateScreen` -> `AtlasScreen` -> `ClinicalReportsHud` ->
/// `NeoCycleConfirmationHud` -> `AnamnesisScreen`) over REAL localhost TCP HTTP
/// (`HttpOverrides.global = null`) to the isolated FastAPI Backend on
/// `http://127.0.0.1:18091` (backed by `Stage1DeterministicMockTransport`,
/// `live_network_attempts == 0`).
void main() {
  const String liveBaseUrl = 'http://127.0.0.1:18091';
  final String framesDir = Platform.environment['AEGIS_NEO_FRAMES_DIR'] ??
      '${Directory.systemTemp.path}${Platform.pathSeparator}aegis_neo_cycle_ui_frames';

  Future<void> loadRealFontsIfCapturing() async {
    if (Platform.environment['AEGIS_CAPTURE_NEO_GOLDENS'] != 'true') return;
    final String? flutterRoot = Platform.environment['FLUTTER_ROOT'];
    if (flutterRoot == null || flutterRoot.isEmpty) return;
    final fontDir =
        '$flutterRoot${Platform.pathSeparator}bin${Platform.pathSeparator}cache${Platform.pathSeparator}artifacts${Platform.pathSeparator}material_fonts';
    final roboto = FontLoader('Roboto');
    for (final name in [
      'Roboto-Regular.ttf',
      'Roboto-Medium.ttf',
      'Roboto-Bold.ttf',
      'Roboto-Light.ttf',
    ]) {
      final f = File('$fontDir${Platform.pathSeparator}$name');
      if (f.existsSync()) {
        final bytes = await f.readAsBytes();
        roboto.addFont(Future.value(ByteData.sublistView(bytes)));
      }
    }
    await roboto.load();

    final mono = FontLoader('monospace');
    final robotoRegular = File('$fontDir\\Roboto-Regular.ttf');
    if (robotoRegular.existsSync()) {
      final bytes = await robotoRegular.readAsBytes();
      mono.addFont(Future.value(ByteData.sublistView(bytes)));
    }
    await mono.load();

    final icons = FontLoader('MaterialIcons');
    final iconFile = File('$fontDir\\MaterialIcons-Regular.otf');
    if (iconFile.existsSync()) {
      final bytes = await iconFile.readAsBytes();
      icons.addFont(Future.value(ByteData.sublistView(bytes)));
    }
    await icons.load();
  }

  Future<void> captureIfEnabled(
    WidgetTester tester,
    GlobalKey boundaryKey,
    String fileName,
  ) async {
    if (Platform.environment['AEGIS_CAPTURE_NEO_GOLDENS'] != 'true') return;
    await expectLater(
      find.byKey(boundaryKey),
      matchesGoldenFile(Uri.file('$framesDir\\$fileName')),
    );
  }

  HttpOverrides? savedHttpOverrides;

  setUp(() {
    savedHttpOverrides = HttpOverrides.current;
    HttpOverrides.global = null;
    SharedPreferences.setMockInitialValues(<String, Object>{});
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
  });

  tearDown(() {
    HttpOverrides.global = savedHttpOverrides;
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  testWidgets(
    'Backend-Driven NEO Trigger E2E: Real ReferralDocumentService publication -> Floating -> NEXT STEP -> Move to Summary -> Cyan Dot -> Start New Cycle -> Reset to none',
    (WidgetTester tester) async {
      final managedBackend = await tester.runAsync(
        () => ManagedMockBackend.ensureStarted(
          port: 18091,
          healthPath: '/__neo_e2e__/stats',
          scriptRelativePath:
              'backend/tests/live_smoke_servers/neo_backend_e2e_server.py',
        ),
      );
      expect(managedBackend, isNotNull);
      addTearDown(() => managedBackend!.dispose());
      final Map<String, dynamic> initialStats = managedBackend!.initialStats;

      await tester.runAsync(loadRealFontsIfCapturing);

      tester.view.physicalSize = const Size(412 * 2, 915 * 2);
      tester.view.devicePixelRatio = 2.0;
      addTearDown(() {
        tester.view.resetPhysicalSize();
        tester.view.resetDevicePixelRatio();
      });

      final String pairingCode = initialStats['pairing_code'] as String;
      final String baseCycleId = initialStats['base_cycle_id'] as String;
      final String patientId = initialStats['patient_id'] as String;

      final prefs = await SharedPreferences.getInstance();
      final neoUiStore = NeoCycleUiStateStore(prefs: prefs);
      await neoUiStore.load();

      final vaultStorage = InMemoryVaultStorage();
      final tokenStorage = InMemoryAuthTokenStorage();
      final realHttpClient = http.Client();
      late AuthSessionManager authManager;
      final apiClient = AegisApiClient(
        baseUrl: liveBaseUrl,
        client: realHttpClient,
        tokenProvider: () => authManager.getValidAccessToken(),
      );
      authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: tokenStorage,
      );
      await tester.runAsync(() => authManager.initialize());

      // Step 1: REAL JWT pairing against FastAPI Backend
      await tester.runAsync(() async {
        await authManager.pairDevice(
          DevicePairRequest(
            pairingCode: pairingCode,
            deviceName: 'S24+ NEO Backend E2E',
            platform: 'android',
          ),
        );
      });
      expect(authManager.isAuthenticated, isTrue);
      expect(authManager.lastKnownPatientId, equals(patientId));

      final vault = VaultService(
        storage: vaultStorage,
        authSessionManager: authManager,
      );
      final time = TimeService();
      final vitals = VitalsMonitorService(time, vault);
      await tester.runAsync(() async {
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        vault.saveAnamnesis('age_confirmation', 'Confirmed');
        vault.saveAnamnesis('anamnesis_last_page', 16);
        await vault.recordClientReports(
          cycleId: baseCycleId,
          reports: <ClientModelReportResponse>[
            ClientModelReportResponse.fromJson(<String, dynamic>{
              'report_id': 'rep_overall_e2e_1',
              'cycle_id': baseCycleId,
              'model': 'gemini-2.5-pro',
              'report_type': 'user_overall_report',
              'privacy_level': 'client_facing',
              'version': 1,
              'content': <String, dynamic>{
                'title': 'Primary Consilium',
                'summary': 'Initial cycle complete.',
                'report_date': '2026-11-24',
                'highlights': const <String>[],
                'metrics': const <String, dynamic>{},
                'entries': const <dynamic>[],
              },
              'created_at': '2026-11-24T10:00:00Z',
            }),
          ],
          expectedPatientId: patientId,
          confirmDashboardOpen: true,
        );
        await vault.markAthenaBriefingSeen();
      });
      vitals.bindApiClient(apiClient);
      vitals.bindAuthSessionManager(authManager);

      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      vitals.bindSyncQueue(syncQueue);
      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitals,
        syncQueue: syncQueue,
      );
      addTearDown(() {
        syncQueue.dispose();
        vitals.dispose();
        authManager.dispose();
        apiClient.close();
        neoUiStore.dispose();
      });

      final boundaryKey = GlobalKey();
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<TimeService>.value(value: time),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
            ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
            ChangeNotifierProvider<HealthDataProvider>.value(
              value: healthProvider,
            ),
          ],
          child: MaterialApp(
            debugShowCheckedModeBanner: false,
            theme: ThemeData.dark(useMaterial3: true).copyWith(
              textTheme: ThemeData.dark(useMaterial3: true).textTheme.apply(
                fontFamily: 'Roboto',
              ),
            ),
            home: RepaintBoundary(
              key: boundaryKey,
              child: const RootGateScreen(),
            ),
          ),
        ),
      );

      // Wait for real HTTP GET /api/v1/client/cascade/status to complete
      await tester.runAsync(
        () => Future<void>.delayed(const Duration(milliseconds: 900)),
      );
      await tester.pump(const Duration(milliseconds: 500));
      await tester.pump(const Duration(milliseconds: 500));

      // =======================================================================
      // PHASE 0: Before doctor document publication -> state MUST be `none`
      // =======================================================================
      expect(find.byType(AtlasScreen), findsOneWidget);
      expect(
        find.byKey(const Key('dashboard_neo_floating_capsule')),
        findsNothing,
      );
      expect(
        find.byKey(const Key('dashboard_summary_neo_docked_dot')),
        findsNothing,
      );

      // Open Summary and confirm NO NEXT STEP card before publication
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pump(const Duration(milliseconds: 100));
      await tester.runAsync(
        () => Future<void>.delayed(const Duration(milliseconds: 500)),
      );
      await tester.pump(const Duration(milliseconds: 500));
      await tester.pump(const Duration(milliseconds: 500));
      expect(
        find.byKey(const Key('clinical_reports_neo_next_step_card')),
        findsNothing,
      );

      // Close Summary
      await tester.tap(find.byKey(const Key('clinical_reports_close_btn')));
      await tester.pump(const Duration(milliseconds: 400));
      await tester.pump(const Duration(milliseconds: 400));

      // =======================================================================
      // PHASE 1: Publish real doctor document via ReferralDocumentService
      // =======================================================================
      late Map<String, dynamic> publishResult;
      late int pdfStatusCode;
      late int pdfByteLength;
      late String pdfHeader;
      await tester.runAsync(() async {
        final client = http.Client();
        try {
          final pubResp = await client.post(
            Uri.parse('$liveBaseUrl/__neo_e2e__/publish-doctor-document'),
          );
          expect(pubResp.statusCode, equals(200));
          publishResult = jsonDecode(pubResp.body) as Map<String, dynamic>;
          final String docId = publishResult['document_report_id'] as String;
          expect(docId, isNotEmpty);
          expect(publishResult['status'], equals('document_ready'));

          // Verify real PDF export works over authenticated API
          final token = await authManager.getValidAccessToken();
          final pdfResp = await client.get(
            Uri.parse(
              '$liveBaseUrl/api/v1/client/referral/documents/$docId/export?format=pdf',
            ),
            headers: <String, String>{'Authorization': 'Bearer $token'},
          );
          pdfStatusCode = pdfResp.statusCode;
          pdfByteLength = pdfResp.bodyBytes.length;
          pdfHeader = String.fromCharCodes(pdfResp.bodyBytes.take(5));
        } finally {
          client.close();
        }
      });
      expect(pdfStatusCode, equals(200));
      expect(pdfHeader, equals('%PDF-'));
      expect(pdfByteLength, greaterThan(1000));
      debugPrint(
        '[NEO_BACKEND_E2E] Published doc=${publishResult['document_report_id']} '
        'status=${publishResult['status']} pdf=$pdfHeader ($pdfByteLength bytes)',
      );

      // =======================================================================
      // PHASE 2: Real Frontend refreshes from Backend -> floating -> NEXT STEP
      //          -> Move to Summary -> cyan dot -> Start New Cycle?
      // =======================================================================
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      // Allow HTTP #1 (GET /api/v1/client/cascade/status) to complete over real TCP
      await tester.runAsync(
        () => Future<void>.delayed(const Duration(milliseconds: 800)),
      );
      await tester.pump(const Duration(milliseconds: 300));
      // Allow HTTP #2 (auto-triggered GET /api/v1/client/referral/documents) to complete over real TCP
      await tester.runAsync(
        () => Future<void>.delayed(const Duration(milliseconds: 800)),
      );
      await tester.pump(const Duration(milliseconds: 500));
      await tester.pump(const Duration(milliseconds: 500));

      // 2a. Dashboard floating capsule appeared purely from real Backend status + docs
      expect(
        find.byKey(const Key('dashboard_neo_floating_capsule')),
        findsOneWidget,
      );
      expect(find.text('New clinical cycle ready'), findsOneWidget);
      await captureIfEnabled(
        tester,
        boundaryKey,
        '05_backend_e2e_floating_dashboard.png',
      );

      // 2b. Summary shows NEXT STEP above BASELINE -> DOCUMENTS -> WEEKLY REPORTS
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pump(const Duration(milliseconds: 100));
      await tester.runAsync(
        () => Future<void>.delayed(const Duration(milliseconds: 700)),
      );
      await tester.pump(const Duration(milliseconds: 500));
      await tester.pump(const Duration(milliseconds: 500));
      expect(
        find.byKey(const Key('clinical_reports_neo_next_step_card')),
        findsOneWidget,
      );
      expect(find.text('NEXT STEP'), findsOneWidget);
      expect(find.text('Start New Clinical Cycle'), findsOneWidget);
      await captureIfEnabled(
        tester,
        boundaryKey,
        '06_backend_e2e_summary_next_step.png',
      );

      // Close Summary -> back to Dashboard with floating capsule
      await tester.tap(find.byKey(const Key('clinical_reports_close_btn')));
      await tester.pump(const Duration(milliseconds: 50));
      await tester.pump(const Duration(milliseconds: 450));
      await tester.pump(const Duration(milliseconds: 450));
      expect(find.byKey(const Key('clinical_reports_root_view')), findsNothing);

      // 2c. Tap floating capsule -> shared Start New Cycle? HUD (with Move to Summary)
      await tester.tap(find.byKey(const Key('dashboard_neo_floating_capsule')));
      await tester.pump(const Duration(milliseconds: 450));
      await tester.pump(const Duration(milliseconds: 450));
      expect(
        find.byKey(const Key('neo_confirmation_glass_shell')),
        findsOneWidget,
      );
      expect(find.text('Move to Summary'), findsOneWidget);
      await captureIfEnabled(
        tester,
        boundaryKey,
        '07_backend_e2e_confirm_from_dashboard.png',
      );

      // 2d. Tap Move to Summary -> capsule hides, glowing 8x8 cyan dot appears on Summary
      await tester.tap(find.text('Move to Summary'));
      await tester.pump(const Duration(milliseconds: 50));
      await tester.pump(const Duration(milliseconds: 300));
      await tester.pump(const Duration(milliseconds: 450));
      await tester.pump(const Duration(milliseconds: 300));
      await tester.pump(const Duration(milliseconds: 300));
      expect(
        find.byKey(const Key('dashboard_neo_floating_capsule')),
        findsNothing,
      );
      expect(
        find.byKey(const Key('dashboard_summary_neo_docked_dot')),
        findsOneWidget,
      );
      await captureIfEnabled(
        tester,
        boundaryKey,
        '08_backend_e2e_docked_cyan_dot.png',
      );

      // 2e. Open Summary -> tap Start New Clinical Cycle -> SAME HUD without Move to Summary
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pump(const Duration(milliseconds: 100));
      await tester.runAsync(
        () => Future<void>.delayed(const Duration(milliseconds: 400)),
      );
      await tester.pump(const Duration(milliseconds: 500));
      await tester.pump(const Duration(milliseconds: 500));
      await tester.tap(
        find.byKey(const Key('clinical_reports_neo_next_step_card')),
      );
      await tester.pump(const Duration(milliseconds: 450));
      await tester.pump(const Duration(milliseconds: 450));
      expect(
        find.byKey(const Key('neo_confirmation_glass_shell')),
        findsOneWidget,
      );
      expect(find.text('Move to Summary'), findsNothing);
      expect(find.byKey(const Key('neo_confirmation_start_btn')), findsOneWidget);
      expect(
        find.byKey(const Key('neo_confirmation_cancel_btn')),
        findsOneWidget,
      );
      await captureIfEnabled(
        tester,
        boundaryKey,
        '09_backend_e2e_confirm_from_summary.png',
      );

      // =======================================================================
      // PHASE 3: Tap START NEW CYCLE -> REAL POST /api/v1/cycles/start-neo-reassessment
      //          -> RootGateScreen mounts AnamnesisScreen -> Backend resets trigger to `none`
      // =======================================================================
      await tester.tap(find.byKey(const Key('neo_confirmation_start_btn')));
      for (int i = 0;
          i < 24 && find.byType(AnamnesisScreen).evaluate().isEmpty;
          i++) {
        await tester.pump(const Duration(milliseconds: 100));
        await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 250)),
        );
      }
      await tester.pump(const Duration(milliseconds: 300));

      // RootGateScreen transitioned seamlessly to AnamnesisScreen (real NEO flow!)
      expect(find.byType(AnamnesisScreen), findsOneWidget);
      expect(find.byType(AtlasScreen), findsNothing);

      // Query real Backend cascade/status & stats after NEO start using a fresh HTTP client
      late final ClientCascadeStatusResponse postNeoStatus;
      late final ClientReferralDocumentListResponse postNeoDocs;
      late final Map<String, dynamic> finalStats;
      await tester.runAsync(() async {
        final token = await authManager.getValidAccessToken();
        final probeHttp = http.Client();
        final probeApi = AegisApiClient(
          baseUrl: liveBaseUrl,
          client: probeHttp,
        );
        try {
          postNeoStatus = await probeApi.getCascadeStatus(accessToken: token!);
          postNeoDocs = await probeApi.getReferralDocuments(accessToken: token);
          final stResp = await probeHttp.get(
            Uri.parse('$liveBaseUrl/__neo_e2e__/stats'),
          );
          finalStats = jsonDecode(stResp.body) as Map<String, dynamic>;
        } finally {
          probeApi.close();
        }
      });

      // Verify Backend switched active cycle to new NEO pending_reassessment & cleared trigger
      expect(postNeoStatus.activeCycleId, isNot(equals(baseCycleId)));
      expect(postNeoStatus.isNeoReassessment, isTrue);
      expect(postNeoStatus.reassessmentStatus, equals('pending_reassessment'));
      expect(postNeoStatus.referralStatus.status, equals('none'));
      expect(
        postNeoStatus.referralStatus.documentGenerationState,
        equals('none'),
      );
      expect(postNeoStatus.referralStatus.documentReportId, isNull);

      // Verify NeoCycleUiStateStore resolves strictly back to `none`!
      final postResolution = neoUiStore.resolveOffer(
        activePatientId: patientId,
        cascadeStatus: postNeoStatus,
        scopedDocuments: postNeoDocs.documents,
      );
      expect(postResolution.uiState, equals(NeoCycleUiState.none));
      expect(postResolution.isOfferActive, isFalse);

      // Verify ZERO live/paid Gemini calls
      expect(finalStats['live_network_attempts'], equals(0));
      debugPrint(
        '[NEO_BACKEND_E2E] PASS: base=$baseCycleId -> neo=${postNeoStatus.activeCycleId} '
        'reassessment=${postNeoStatus.reassessmentStatus} '
        'postUiState=${postResolution.uiState} live_network_attempts=${finalStats['live_network_attempts']}',
      );

      // Cleanly unmount widget tree & close keep-alive HTTP timers before FakeAsync teardown
      await tester.pumpWidget(const SizedBox.shrink());
      apiClient.close();
      await tester.pump(const Duration(seconds: 20));
    },
  );
}
