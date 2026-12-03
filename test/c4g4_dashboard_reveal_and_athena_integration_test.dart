import 'dart:async';
import 'dart:convert';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/models/health_dashboard_models.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:aegis_health/screens/curator_chat_screen.dart';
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
import 'package:aegis_health/widgets/athena_welcome_hud.dart';
import 'package:aegis_health/widgets/clinical_system_hud.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

String _jwt({
  required String patientId,
  required String deviceId,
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
        'scope':
            'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write athena:chat',
        'type': 'access',
        'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
        'exp': DateTime.now()
                .add(const Duration(hours: 2))
                .millisecondsSinceEpoch ~/
            1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

const Map<OrganSystemId, SystemStatus> _kChiefStatuses =
    <OrganSystemId, SystemStatus>{
  OrganSystemId.nervous: SystemStatus.optimal,
  OrganSystemId.respiratory: SystemStatus.optimal,
  OrganSystemId.giTract: SystemStatus.attention,
  OrganSystemId.immuneBlood: SystemStatus.optimal,
  OrganSystemId.endocrine: SystemStatus.noData,
  OrganSystemId.cardiovascular: SystemStatus.attention,
  OrganSystemId.renal: SystemStatus.optimal,
  OrganSystemId.musculoskeletal: SystemStatus.priority,
};

List<Map<String, dynamic>> _buildMockReportsPayload(
  String cycleId, {
  String conclusionTag = 'INITIAL',
}) {
  final List<Map<String, dynamic>> reports = <Map<String, dynamic>>[
    <String, dynamic>{
      'report_id': 'rep_${cycleId}_overall',
      'cycle_id': cycleId,
      'model': 'gemini-3.1-pro-preview',
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': <String, dynamic>{
        'title': 'Integral Consilium Summary',
        'summary': 'Verified $conclusionTag clinical synthesis for $cycleId.',
        'report_date': '2026-12-01',
        'highlights': <String>['Clinical map synthesized across 8 systems.'],
      },
      'created_at': '2026-12-01T10:00:00Z',
    },
  ];
  for (final id in OrganSystemId.values) {
    final status = _kChiefStatuses[id] ?? SystemStatus.noData;
    final hasText = status != SystemStatus.noData;
    reports.add(<String, dynamic>{
      'report_id': 'rep_${cycleId}_${id.canonicalId}',
      'cycle_id': cycleId,
      'model': 'gemini-3.6-flash',
      'report_type': 'system_user_report_${id.vaultLegacyKey}',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': <String, dynamic>{
        'title': '${id.displayName} Synthesis',
        'summary': hasText
            ? '$conclusionTag Neon conclusion for ${id.displayName}: stable metrics with structured follow-up.'
            : 'No relevant laboratory markers available.',
        'report_date': '2026-12-01',
        'system_key': id.vaultLegacyKey,
        'dashboard_system_id': id.canonicalId,
        'system_status': status.name,
        'metrics': <String, dynamic>{
          'system_status': status.name,
          'dashboard_system_id': id.canonicalId,
        },
        'highlights': const <String>[],
        'entries': const <dynamic>[],
      },
      'created_at': '2026-12-01T10:00:00Z',
    });
  }
  return reports;
}

class _C4G4MockHarness {
  _C4G4MockHarness({
    required this.patientId,
    required this.cycleId,
    required this.vaultStorage,
    required this.tokenStorage,
    this.isConsiliumCompletedOnServer = false,
  });

  final String patientId;
  final String cycleId;
  final InMemoryVaultStorage vaultStorage;
  final InMemoryAuthTokenStorage tokenStorage;
  bool isConsiliumCompletedOnServer;

  int runPrimaryPostCount = 0;
  int getReportsCount = 0;
  int athenaChatHistoryCalls = 0;
  int athenaChatPostCalls = 0;

  late AegisApiClient apiClient;
  late AuthSessionManager authManager;
  late VaultService vaultService;
  late TimeService timeService;
  late VitalsMonitorService vitalsService;
  late VitalsSyncQueue syncQueue;
  late HealthDataProvider healthDataProvider;

  Future<void> init({
    bool markConsiliumLaunched = true,
  }) async {
    final nowUtc = DateTime.now().toUtc();
    final String deviceId = 'dev_s24_$patientId';
    final session = AuthSession(
      accessToken: _jwt(patientId: patientId, deviceId: deviceId),
      refreshToken: 'refresh_$patientId',
      expiresIn: 7200,
      expiresAt: nowUtc.add(const Duration(hours: 2)),
      refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
      patientId: patientId,
      deviceId: deviceId,
      scope: AegisScopes.standardDeviceScopes.join(' '),
    );
    await tokenStorage.saveSession(session);

    final mockHttp = MockClient((http.Request request) async {
      final path = request.url.path;

      if (path.endsWith('/client/cascade/status') && request.method == 'GET') {
        return http.Response(
          json.encode(<String, dynamic>{
            'patient_id': patientId,
            'has_active_cycle': true,
            'active_cycle_id': cycleId,
            'has_preparatory_anamnesis': true,
            'has_preparatory_vitals': true,
            'has_preparatory_labs': true,
            'is_consilium_ready': true,
            'consilium_missing_requirements': const <String>[],
            'is_lab_ocr_in_flight': false,
            'is_primary_consilium_completed': isConsiliumCompletedOnServer,
            'primary_consilium_status':
                isConsiliumCompletedOnServer ? 'completed' : 'idle',
            'primary_consilium_stage':
                isConsiliumCompletedOnServer ? 'completed' : 'idle',
            'primary_consilium_completed_specialists':
                isConsiliumCompletedOnServer
                    ? AegisConsiliumScreenStateTestKeys.allSpecialists
                    : const <String>[],
            'primary_consilium_deputy_completed': isConsiliumCompletedOnServer,
            'primary_consilium_chief_completed': isConsiliumCompletedOnServer,
            'is_weekly_consilium_completed': false,
            'is_neo_reassessment': false,
          }),
          200,
          headers: <String, String>{'content-type': 'application/json'},
        );
      }

      if (path.endsWith('/client/cascade/run-primary') &&
          request.method == 'POST') {
        runPrimaryPostCount++;
        isConsiliumCompletedOnServer = true;
        final reports = _buildMockReportsPayload(cycleId);
        final overall = reports.first;
        final systemMap = <String, dynamic>{};
        for (final r in reports.skip(1)) {
          final k = (r['content'] as Map<String, dynamic>)['system_key']
              as String;
          systemMap[k] = r;
        }
        return http.Response(
          json.encode(<String, dynamic>{
            'cycle_id': cycleId,
            'patient_id': patientId,
            'is_neo_reassessment': false,
            'overall_report': overall,
            'system_reports': systemMap,
          }),
          200,
          headers: <String, String>{'content-type': 'application/json'},
        );
      }

      if ((path.endsWith('/reports/client') ||
              path.endsWith('/client/reports')) &&
          request.method == 'GET') {
        getReportsCount++;
        return http.Response(
          json.encode(_buildMockReportsPayload(cycleId)),
          200,
          headers: <String, String>{'content-type': 'application/json'},
        );
      }

      if ((path.endsWith('/client/labs/ledger') ||
              path.endsWith('/client/labs/state')) &&
          request.method == 'GET') {
        return http.Response(
          json.encode(<String, dynamic>{
            'patient_id': patientId,
            'cycle_id': cycleId,
            'active_markers': const <String, dynamic>{},
            'historical_observations': const <dynamic>[],
          }),
          200,
          headers: <String, String>{'content-type': 'application/json'},
        );
      }

      if ((path.contains('/chat/athena/threads') ||
              path.contains('/athena/chat/threads')) &&
          request.method == 'GET') {
        return http.Response(
          json.encode(<String, dynamic>{
            'cycle_id': cycleId,
            'active_weekly_chat_id': 'chat_week_01_$cycleId',
            'threads': <Map<String, dynamic>>[
              <String, dynamic>{
                'chat_id': 'chat_week_01_$cycleId',
                'cycle_id': cycleId,
                'chat_type': 'weekly',
                'status': 'active',
                'week_number': 1,
                'title': 'Week 01',
                'created_at': '2026-12-01T10:00:00Z',
                'updated_at': '2026-12-01T10:00:00Z',
              },
            ],
          }),
          200,
          headers: <String, String>{'content-type': 'application/json'},
        );
      }

      if ((path.contains('/chat/athena/history') ||
              path.contains('/athena/chat/history')) &&
          request.method == 'GET') {
        athenaChatHistoryCalls++;
        return http.Response(
          json.encode(<String, dynamic>{
            'cycle_id': cycleId,
            'chat_id': 'chat_week_01_$cycleId',
            'chat_type': 'weekly',
            'status': 'active',
            'messages': <Map<String, dynamic>>[
              <String, dynamic>{
                'message_id': 'msg_athena_welcome_1',
                'sender': 'curator',
                'text':
                    'Welcome! I am Athena. Your clinical map is active — let us review your top priorities together.',
                'created_at': '2026-12-01T10:01:00Z',
              },
            ],
            'quota': <String, dynamic>{
              'daily_messages_used': 0,
              'daily_message_limit': 5,
              'daily_messages_remaining': 5,
              'quota_exceeded': false,
              'free_first_answer_available': true,
            },
          }),
          200,
          headers: <String, String>{'content-type': 'application/json'},
        );
      }

      if (path.contains('/athena/chat') && request.method == 'POST') {
        athenaChatPostCalls++;
        return http.Response(
          json.encode(<String, dynamic>{
            'message_id': 'msg_athena_reply',
            'cycle_id': cycleId,
            'chat_id': 'chat_week_01_$cycleId',
            'reply': 'Athena clinical reply.',
          }),
          200,
          headers: <String, String>{'content-type': 'application/json'},
        );
      }

      return http.Response(
        json.encode(<String, dynamic>{'detail': 'Mock 404 for $path'}),
        404,
        headers: <String, String>{'content-type': 'application/json'},
      );
    });

    apiClient = AegisApiClient(
      baseUrl: 'http://mock.aegis.local',
      client: mockHttp,
    );
    authManager = AuthSessionManager(
      apiClient: apiClient,
      storage: tokenStorage,
    );
    await authManager.initialize();

    timeService = TimeService();
    vaultService = VaultService(storage: vaultStorage);
    vaultService.bindAuthSessionManager(authManager);
    await vaultService.setActivePatientId(patientId);

    // Seed confirmed M1 + telemetry + labs so RootGate places user at Consilium Active
    vaultService.saveAnamnesis('age_confirmation', 'Confirmed');
    await vaultService.syncOnboardingStateFromServerStatus(
      ClientCascadeStatusResponse(
        patientId: patientId,
        deviceId: 'dev_s24',
        hasActiveCycle: true,
        activeCycleId: cycleId,
        hasPreparatoryAnamnesis: true,
        hasPreparatoryEcg: true,
      ),
      expectedPatientId: patientId,
    );
    await vaultService.markOnboardingTelemetryDone(cycleId: cycleId);
    if (markConsiliumLaunched && !isConsiliumCompletedOnServer) {
      await vaultService.markConsiliumLaunchedForCycle(
        cycleId: cycleId,
        hasLabs: true,
        expectedPatientId: patientId,
      );
    }

    vitalsService = VitalsMonitorService(timeService, vaultService);
    vitalsService.bindApiClient(apiClient);
    vitalsService.bindAuthSessionManager(authManager);
    syncQueue = VitalsSyncQueue(
      apiClient: apiClient,
      authSessionManager: authManager,
      enforcePatientIsolation: true,
    );
    vitalsService.bindSyncQueue(syncQueue);
    healthDataProvider = HealthDataProvider(
      vaultService: vaultService,
      vitalsMonitorService: vitalsService,
      syncQueue: syncQueue,
    );
  }

  Widget wrapApp(Widget home) {
    return MultiProvider(
      providers: [
        ChangeNotifierProvider<VaultService>.value(value: vaultService),
        ChangeNotifierProvider<TimeService>.value(value: timeService),
        ChangeNotifierProvider<VitalsMonitorService>.value(
          value: vitalsService,
        ),
        Provider<AegisApiClient>.value(value: apiClient),
        ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
        ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
        ChangeNotifierProvider<HealthDataProvider>.value(
          value: healthDataProvider,
        ),
      ],
      child: MaterialApp(
        debugShowCheckedModeBanner: false,
        theme: ThemeData.dark(),
        home: home,
      ),
    );
  }

  void dispose() {
    apiClient.close();
    vitalsService.dispose();
    syncQueue.dispose();
    authManager.dispose();
    vaultService.dispose();
    healthDataProvider.dispose();
  }
}

class AegisConsiliumScreenStateTestKeys {
  static const List<String> allSpecialists = <String>[
    'cvs',
    'gi_tract',
    'respiratory',
    'nervous',
    'musculoskeletal',
    'kidneys',
    'immune',
    'endocrine',
  ];
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    CuratorChatScreen.resetInFlightInitialGreetingsForTesting();
  });

  group('C4-G.4 Cinematic Dashboard Reveal & Athena Welcome Integration', () {
    testWidgets(
      'E2E Mock Smoke-Test: Consilium completion stays manual -> OPEN triggers Shockwave + 1600ms Reveal -> 1500ms Pause -> mandatory AthenaWelcomeHud (AEGIS // ATHENA BRIEFING) -> MEET ATHENA opens real CuratorChatScreen -> return shows interactive Dashboard with ATHENA button and G.3 HUD',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final storage = InMemoryVaultStorage();
        final tokenStorage = InMemoryAuthTokenStorage();
        final harness = _C4G4MockHarness(
          patientId: 'patient_c4g4_e2e',
          cycleId: 'cycle_init_c4g4',
          vaultStorage: storage,
          tokenStorage: tokenStorage,
          isConsiliumCompletedOnServer: false,
        );
        await harness.init(markConsiliumLaunched: true);
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapApp(const RootGateScreen()));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 250));
        await tester.pump(const Duration(milliseconds: 250));

        // 1. After Primary Consilium finishes, NO automatic transition occurs!
        expect(harness.runPrimaryPostCount, 1);
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(find.text('OPEN HEALTH DASHBOARD'), findsOneWidget);

        // Even waiting 2 seconds MUST NOT auto-navigate away from Consilium Active
        await tester.pump(const Duration(seconds: 2));
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        // 2. Tap OPEN HEALTH DASHBOARD -> launches Core Shockwave (0-380 ms), 0 new POST /run-primary
        await tester.tap(find.byKey(const Key('goto_atlas_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 180));
        expect(
          find.byKey(const Key('consilium_core_shockwave_ring')),
          findsOneWidget,
        );
        expect(harness.runPrimaryPostCount, 1);

        // 3. Hand off at ~300 ms -> AtlasScreen mounts & plays 300-1600 ms Dashboard Reveal
        await tester.pump(const Duration(milliseconds: 160)); // ~340 ms total
        await tester.pump(const Duration(milliseconds: 200)); // ~540 ms total
        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(
          find.byKey(const Key('dashboard_reveal_anatomy_mask')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('health_dashboard_reveal_input_guard')),
          findsOneWidget,
        );
        expect(find.byType(AthenaWelcomeHud), findsNothing);

        // Still revealing at 1200 ms of 1300 ms remaining (t ~ 1500 ms < 1600 ms)
        await tester.pump(const Duration(milliseconds: 1200));
        expect(
          find.byKey(const Key('dashboard_reveal_anatomy_mask')),
          findsOneWidget,
        );
        // Finishes cleanly past 1600 ms total reveal (1300 ms remaining + settle frame)
        await tester.pump(const Duration(milliseconds: 150));
        await tester.pump();
        expect(
          find.byKey(const Key('dashboard_reveal_anatomy_mask')),
          findsNothing,
        );

        // 4. Verify Additional UI Naming Requirement: ATHENA button (NOT CURATOR CHAT)
        expect(find.text('ATHENA'), findsOneWidget);
        expect(find.text('CURATOR CHAT'), findsNothing);

        // 5. During 1500 ms pre-Athena pause (1600..3100 ms): clean Dashboard, HUD NOT yet shown, input locked!
        expect(find.byType(AthenaWelcomeHud), findsNothing);
        expect(
          find.byKey(const Key('health_dashboard_reveal_input_guard')),
          findsOneWidget,
        );
        // Attempting to tap Cardiovascular capsule during pause is absorbed
        await tester.tap(
          find.byKey(const Key('dashboard_capsule_cardiovascular')),
          warnIfMissed: false,
        );
        await tester.pump(const Duration(milliseconds: 100));
        expect(find.byType(ClinicalSystemHud), findsNothing);

        // 6. Advance past end of 1500 ms pause -> AthenaWelcomeHud appears!
        await tester.pump(const Duration(milliseconds: 1500)); // timer fires -> mounts AthenaWelcomeHud
        await tester.pump(); // start entrance frame
        await tester.pump(const Duration(milliseconds: 260)); // mid-expansion (sheetHeightFactor > 0)
        expect(find.byType(AthenaWelcomeHud), findsOneWidget);

        // Verify ClipRect + Align(heightFactor) without vertical text squashing (scaleY == 1.0)
        expect(
          find.byKey(const Key('athena_welcome_hud_height_align')),
          findsOneWidget,
        );
        final bodyElement = tester.element(
          find.byKey(const Key('athena_welcome_hud_body')),
        );
        bodyElement.visitAncestorElements((Element ancestor) {
          if (ancestor.widget is Transform) {
            final Transform t = ancestor.widget as Transform;
            expect(t.transform.storage[5], closeTo(1.0, 0.0001));
          }
          return true;
        });

        // Finish 550 ms entrance animation -> MEET ATHENA becomes ready
        await tester.pump(const Duration(milliseconds: 450));
        expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
        expect(find.text('AEGIS // CURATOR BRIEFING'), findsNothing);
        expect(find.text('Clinical Map Active'), findsOneWidget);
        expect(find.text(AthenaWelcomeHud.briefingBody), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);
        // Old ModalBottomSheet / forbidden reference strings strictly absent
        expect(find.text('Data processed!'), findsNothing);
        expect(find.text('Explore Main Screen'), findsNothing);
        expect(find.text('Explore Dashboard'), findsNothing);

        // 7. Mandatory non-dismissibility: tap outside scrim & system Back CANNOT close HUD!
        await tester.tapAt(const Offset(10, 10));
        await tester.pump(const Duration(milliseconds: 100));
        expect(find.byType(AthenaWelcomeHud), findsOneWidget);

        final PopScope hudPopScope = tester.widget<PopScope>(
          find.byKey(const Key('athena_welcome_hud_pop_scope')),
        );
        expect(hudPopScope.canPop, isFalse);
        expect(harness.vaultService.hasSeenAthenaBriefing, isFalse);

        // 8. Tap MEET ATHENA -> opens REAL CuratorChatScreen, persists hasSeenAthenaBriefing == true, 0 new consilium POSTs!
        await tester.tap(find.byKey(const Key('athena_welcome_meet_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 400));
        await tester.pump(const Duration(milliseconds: 400));

        expect(find.byType(CuratorChatScreen), findsOneWidget);
        expect(find.text('ATHENA // WEEK 01'), findsOneWidget);
        expect(harness.vaultService.hasSeenAthenaBriefing, isTrue);
        expect(harness.runPrimaryPostCount, 1);
        expect(harness.athenaChatHistoryCalls, greaterThanOrEqualTo(1));

        // 9. Pop back from CuratorChatScreen -> clean interactive Dashboard, NO repeat AthenaWelcomeHud!
        Navigator.of(tester.element(find.byType(CuratorChatScreen))).pop();
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 400));
        await tester.pump(const Duration(milliseconds: 100));
        expect(find.byType(CuratorChatScreen), findsNothing);
        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.byType(AthenaWelcomeHud), findsNothing);
        expect(
          find.byKey(const Key('health_dashboard_reveal_input_guard')),
          findsNothing,
        );

        // 10. Existing G.1-G.3 functionality remains 100% intact: tap Cardiovascular capsule -> ClinicalSystemHud opens!
        await tester.tap(
          find.byKey(const Key('dashboard_capsule_cardiovascular')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 760));
        await tester.pump();
        expect(find.byType(ClinicalSystemHud), findsOneWidget);
        expect(find.text('ATTENTION'), findsOneWidget);
        expect(
          find.textContaining('INITIAL Neon conclusion for Cardiovascular'),
          findsOneWidget,
        );
        expect(harness.runPrimaryPostCount, 1);
      },
    );

    testWidgets(
      'Interruption recovery: closing app after reveal finished but BEFORE tapping MEET ATHENA restores directly to mandatory AthenaWelcomeHud without re-running consilium',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final storage = InMemoryVaultStorage();
        final tokenStorage = InMemoryAuthTokenStorage();
        final harness = _C4G4MockHarness(
          patientId: 'patient_interrupted',
          cycleId: 'cycle_int_1',
          vaultStorage: storage,
          tokenStorage: tokenStorage,
          isConsiliumCompletedOnServer: true,
        );
        await harness.init(markConsiliumLaunched: false);
        addTearDown(harness.dispose);

        // Simulate app closed right after 1600 ms reveal finished (during 1500 ms pause),
        // BEFORE user tapped MEET ATHENA:
        final reports = await harness.apiClient.getClientReports(
          cycleId: 'cycle_int_1',
        );
        await harness.vaultService.recordClientReports(
          cycleId: 'cycle_int_1',
          reports: reports,
          expectedPatientId: 'patient_interrupted',
          confirmDashboardOpen: true,
        );
        await harness.vaultService.markFirstDashboardRevealCompleted(
          expectedPatientId: 'patient_interrupted',
        );
        expect(harness.vaultService.hasCompletedFirstDashboardReveal, isTrue);
        expect(harness.vaultService.hasSeenAthenaBriefing, isFalse);

        // Reopen RootGateScreen -> mounts AtlasScreen directly & restores mandatory AthenaWelcomeHud!
        await tester.pumpWidget(harness.wrapApp(const RootGateScreen()));
        await tester.pump(); // postFrameCallback sets _introStage = athenaHud
        await tester.pump(); // mounts AthenaWelcomeHud and starts entrance
        await tester.pump(const Duration(milliseconds: 650)); // completes 550ms entrance

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.byType(AthenaWelcomeHud), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);
        expect(harness.runPrimaryPostCount, 0);
      },
    );

    testWidgets(
      'Patient isolation & NEO cycle: Patient A hasSeenAthenaBriefing persists across restart and NEO reassessment without repeating HUD, while Patient B still gets mandatory briefing',
      (WidgetTester tester) async {
        final storage = InMemoryVaultStorage();
        final tokenStorage = InMemoryAuthTokenStorage();

        // Patient A completes briefing and runs NEO reassessment
        final harnessA = _C4G4MockHarness(
          patientId: 'patient_A',
          cycleId: 'cycle_a_1',
          vaultStorage: storage,
          tokenStorage: tokenStorage,
          isConsiliumCompletedOnServer: true,
        );
        await harnessA.init(markConsiliumLaunched: false);
        addTearDown(harnessA.dispose);

        final reportsA1 = await harnessA.apiClient.getClientReports(
          cycleId: 'cycle_a_1',
        );
        await harnessA.vaultService.recordClientReports(
          cycleId: 'cycle_a_1',
          reports: reportsA1,
          expectedPatientId: 'patient_A',
          confirmDashboardOpen: true,
        );
        await harnessA.vaultService.markAthenaBriefingSeen(
          expectedPatientId: 'patient_A',
        );
        expect(harnessA.vaultService.hasSeenAthenaBriefing, isTrue);

        // Start NEO reassessment on Patient A -> hasSeenAthenaBriefing MUST remain true!
        await harnessA.vaultService.prepareForNeoReassessment(
          newCycleId: 'cycle_a_neo_2',
          previousCycleId: 'cycle_a_1',
          expectedPatientId: 'patient_A',
        );
        expect(harnessA.vaultService.hasSeenAthenaBriefing, isTrue);

        // Switch to Patient B on same VaultStorage -> Patient B MUST have hasSeenAthenaBriefing == false!
        await harnessA.vaultService.setActivePatientId('patient_B');
        expect(harnessA.vaultService.hasSeenAthenaBriefing, isFalse);

        // Switch back to Patient A -> persisted true restored from encrypted Vault!
        await harnessA.vaultService.setActivePatientId('patient_A');
        expect(harnessA.vaultService.hasSeenAthenaBriefing, isTrue);
      },
    );

    testWidgets(
      'Resilient MEET ATHENA navigation failure: failed push does NOT set hasSeenAthenaBriefing, keeps HUD open with error notice, and allows clean retry',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        final storage = InMemoryVaultStorage();
        final tokenStorage = InMemoryAuthTokenStorage();
        final harness = _C4G4MockHarness(
          patientId: 'patient_retry',
          cycleId: 'cycle_retry_1',
          vaultStorage: storage,
          tokenStorage: tokenStorage,
          isConsiliumCompletedOnServer: true,
        );
        await harness.init(markConsiliumLaunched: false);
        addTearDown(harness.dispose);

        final reports = await harness.apiClient.getClientReports(
          cycleId: 'cycle_retry_1',
        );
        await harness.vaultService.recordClientReports(
          cycleId: 'cycle_retry_1',
          reports: reports,
          expectedPatientId: 'patient_retry',
          confirmDashboardOpen: true,
        );
        await harness.vaultService.markFirstDashboardRevealCompleted(
          expectedPatientId: 'patient_retry',
        );

        int pushAttempts = 0;
        await tester.pumpWidget(
          harness.wrapApp(
            AtlasScreen(
              debugMeetAthenaNavigatorOverride: (BuildContext ctx) {
                pushAttempts++;
                if (pushAttempts == 1) {
                  throw StateError('Simulated navigation route failure');
                }
                return Navigator.of(ctx).push<void>(
                  MaterialPageRoute<void>(
                    builder: (_) => const CuratorChatScreen(),
                  ),
                );
              },
            ),
          ),
        );
        await tester.pump(); // postFrameCallback sets _introStage = athenaHud
        await tester.pump(); // mounts AthenaWelcomeHud and starts entrance
        await tester.pump(const Duration(milliseconds: 650)); // completes 550ms entrance

        expect(find.byType(AthenaWelcomeHud), findsOneWidget);

        // Attempt 1 throws -> briefing MUST NOT be marked seen; inline error displayed; HUD stays open!
        await tester.tap(find.byKey(const Key('athena_welcome_meet_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));
        expect(pushAttempts, 1);
        expect(harness.vaultService.hasSeenAthenaBriefing, isFalse);
        expect(find.byType(AthenaWelcomeHud), findsOneWidget);
        expect(find.byKey(const Key('athena_welcome_hud_error')), findsOneWidget);

        // Attempt 2 succeeds -> opens real CuratorChatScreen and persists hasSeenAthenaBriefing = true!
        await tester.tap(find.byKey(const Key('athena_welcome_meet_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 400));
        expect(pushAttempts, 2);
        expect(find.byType(CuratorChatScreen), findsOneWidget);
        expect(harness.vaultService.hasSeenAthenaBriefing, isTrue);
      },
    );
  });
}
