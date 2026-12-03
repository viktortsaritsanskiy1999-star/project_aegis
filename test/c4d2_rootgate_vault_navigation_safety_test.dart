import 'dart:convert';

import 'package:flutter/material.dart';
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

List<Map<String, dynamic>> _sampleReportsJson(String cycleId) {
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
        'summary': 'Baseline physiological profile confirmed and verified.',
        'report_date': '2026-11-29',
        'highlights': ['Baseline verified.'],
      },
      'created_at': '2026-11-29T08:00:00Z',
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
        'report_date': '2026-11-29',
        'system_key': 'cvs',
        'has_changes': false,
        'highlights': ['Resting HR optimal'],
        'entries': [],
      },
      'created_at': '2026-11-29T08:00:00Z',
    },
  ];
}

List<ClientModelReportResponse> _sampleReportModels(String cycleId) {
  return _sampleReportsJson(cycleId)
      .map((item) => ClientModelReportResponse.fromJson(item))
      .toList();
}

Future<AuthSessionManager> _createAuthenticatedSession({
  required InMemoryAuthTokenStorage authStorage,
  required AegisApiClient apiClient,
  required String patientId,
  String deviceId = 'dev_c4d2_01',
  AuthSessionStatus status = AuthSessionStatus.authenticated,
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
  if (status != AuthSessionStatus.authenticated) {
    authManager.setSessionForTesting(session, status: status);
  }
  return authManager;
}

Future<void> _seedCompletedM1AndTelemetry(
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
      hasPreparatoryEcg: true,
    ),
    expectedPatientId: patientId,
  );
  await vault.markOnboardingTelemetryDone(
    cycleId: cycleId,
  );
}

Widget _buildC4D2TestGraph({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  required VitalsSyncQueue syncQueue,
  required Widget child,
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
    child: MaterialApp(home: child),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage memoryVaultStorage;
  late InMemoryAuthTokenStorage memoryAuthStorage;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    memoryVaultStorage = InMemoryVaultStorage();
    memoryAuthStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(memoryVaultStorage);
  });

  tearDown(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('AEGIS C4-D.2 — RootGate & Vault Navigation Safety (12 Mandatory Scenarios)', () {
    test(
      '1 & 4 & 5. Initial onboarding & first Consilium: markConsiliumLaunchedForCycle + completed reports stay in primaryConsilium until confirmDashboardOpenForCycle transitions to atlas',
      () async {
        const patientId = 'pat_c4d2_1';
        const cycleId = 'cycle_c4d2_1';
        final apiClient = AegisApiClient(
          client: MockClient((_) async => http.Response('{}', 200)),
        );
        final auth = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);

        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );

        // Before labs completed -> stage is labs
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.labs,
        );

        // User launches consilium from Data & Consilium
        final launched = await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycleId',
        );
        expect(launched, isTrue);
        expect(vault.isOnboardingLabsDoneForCycle(cycleId), isTrue);
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleId), isTrue);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleId), isFalse);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.primaryConsilium,
        );

        // Consilium finishes on backend and reports are persisted with confirmDashboardOpen: false
        final saved = await vault.recordClientReports(
          cycleId: cycleId,
          reports: _sampleReportModels(cycleId),
          expectedPatientId: patientId,
          confirmDashboardOpen: false,
        );
        expect(saved, isTrue);
        expect(vault.isConsiliumCompleted, isTrue);
        expect(isPrimaryConsiliumConfirmed(vault: vault, auth: auth), isTrue);
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleId), isTrue);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleId), isFalse);

        // Stage MUST remain primaryConsilium (Consilium Active) until manual confirmation
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.primaryConsilium,
        );

        // Special requirement (Section 4): A parallel or recovery call to recordClientReports
        // with default confirmDashboardOpen=true MUST NOT accidentally flip awaiting cycle to true
        await vault.recordClientReports(
          cycleId: cycleId,
          reports: _sampleReportModels(cycleId),
          expectedPatientId: patientId,
        );
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleId), isTrue);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleId), isFalse);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.primaryConsilium,
        );

        // User explicitly confirms OPEN HEALTH DASHBOARD
        final confirmed = await vault.confirmDashboardOpenForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
        );
        expect(confirmed, isTrue);
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleId), isFalse);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleId), isTrue);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.atlas,
        );

        vault.dispose();
        auth.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. OCR completed (updateLabLedgerSnapshot + hasPreparatoryLabs=true), user has NOT tapped LAUNCH — UploadAnalysisScreen (labs stage) is NOT closed prematurely',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        const patientId = 'pat_c4d2_ocr';
        const cycleId = 'cycle_c4d2_ocr';
        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_status': 'active',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_ecg': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': false,
                  'primary_consilium_status': 'idle',
                }),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );
        final auth = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);

        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );
        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: auth,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        // Mount RootGateScreen: user is on UploadAnalysisScreen (AegisOnboardingStage.labs)
        await tester.pumpWidget(
          _buildC4D2TestGraph(
            vault: vault,
            authManager: auth,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: const RootGateScreen(),
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.byType(AegisConsiliumScreen), findsNothing);

        // Simulate Page 1 OCR completion populating activeMarkers in LabLedger
        vault.updateLabLedgerSnapshot(
          LabLedgerStateResponse.fromJson({
            'patient_id': patientId,
            'cycle_id': cycleId,
            'total_submissions': 1,
            'total_markers_recorded': 2,
            'active_markers': [
              {
                'canonical_key': 'hemoglobin',
                'display_name': 'Hemoglobin',
                'raw_name': 'HGB',
                'group': 'hematology',
                'value_text': '148',
                'numeric_value': 148.0,
                'unit': 'g/L',
                'flag': 'normal',
                'status': 'normal',
                'submission_id': 'sub_ocr_1',
                'recorded_at': '2026-11-29T10:00:00Z',
              },
            ],
            'updated_at': '2026-11-29T10:00:00Z',
          }),
          expectedPatientId: patientId,
        );
        await tester.pump();

        // Guardrail 1 verification: OCR completion MUST NOT auto-advance past labs!
        expect(vault.isOnboardingLabsDoneForCycle(cycleId), isFalse);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.labs,
        );
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.byType(AegisConsiliumScreen), findsNothing);

        // Simulate Page 2 OCR completion (adding more pages)
        vault.updateLabLedgerSnapshot(
          LabLedgerStateResponse.fromJson({
            'patient_id': patientId,
            'cycle_id': cycleId,
            'total_submissions': 2,
            'total_markers_recorded': 3,
            'active_markers': [
              {
                'canonical_key': 'hemoglobin',
                'display_name': 'Hemoglobin',
                'raw_name': 'HGB',
                'group': 'hematology',
                'value_text': '148',
                'numeric_value': 148.0,
                'unit': 'g/L',
                'flag': 'normal',
                'status': 'normal',
                'submission_id': 'sub_ocr_1',
                'recorded_at': '2026-11-29T10:00:00Z',
              },
              {
                'canonical_key': 'ferritin',
                'display_name': 'Ferritin',
                'raw_name': 'Ferritin',
                'group': 'biochemistry',
                'value_text': '85',
                'numeric_value': 85.0,
                'unit': 'ng/mL',
                'flag': 'normal',
                'status': 'normal',
                'submission_id': 'sub_ocr_2',
                'recorded_at': '2026-11-29T10:02:00Z',
              },
            ],
            'updated_at': '2026-11-29T10:02:00Z',
          }),
          expectedPatientId: patientId,
        );
        await tester.pump();

        expect(vault.isOnboardingLabsDoneForCycle(cycleId), isFalse);
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);

        // Even after server status sync with has_preparatory_labs=true and idle consilium,
        // user still stays in labs stage until explicit confirmation
        final serverStatus = await apiClient.getCascadeStatus();
        await vault.syncOnboardingStateFromServerStatus(
          serverStatus,
          expectedPatientId: patientId,
        );
        await tester.pump();
        expect(vault.isOnboardingLabsDoneForCycle(cycleId), isFalse);
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);

        // Now user explicitly confirms transition to consilium
        await vault.markOnboardingLabsDone(
          cycleId: cycleId,
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        expect(vault.isOnboardingLabsDoneForCycle(cycleId), isTrue);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.primaryConsilium,
        );
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        auth.dispose();
        apiClient.close();
      },
    );

    test(
      '3. Legacy completed Vault snapshot (without dashboard_open_confirmed_by_cycle) opens Atlas without regression',
      () async {
        const patientId = 'pat_c4d2_legacy';
        const cycleId = 'cycle_legacy_01';

        // Write a pre-C4-D.2 encrypted snapshot directly (no consilium_awaiting_dashboard_open_cycle_id
        // and no dashboard_open_confirmed_by_cycle keys)
        await memoryVaultStorage.savePatientVault(
          VaultStorageService.derivePatientStorageKey(patientId),
          {
            'client_consilium': {
              'is_completed': true,
              'cycle_id': cycleId,
              'overall_report': _sampleReportsJson(cycleId).first,
              'system_reports': {
                'cvs': _sampleReportsJson(cycleId).last,
              },
            },
            'system_folders': {
              'core_cascade': {
                'pro_general_shelf':
                    'Baseline physiological profile confirmed and verified.',
              },
            },
          },
        );

        final apiClient = AegisApiClient(
          client: MockClient((_) async => http.Response('{}', 200)),
        );
        final auth = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);

        expect(vault.isConsiliumCompleted, isTrue);
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleId), isFalse);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleId), isTrue);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.atlas,
        );

        vault.dispose();
        auth.dispose();
        apiClient.close();
      },
    );

    test(
      '6. App restart before and after Consilium completion persists PendingConsiliumOperation and parses C4-D.1 live progress fields',
      () async {
        const patientId = 'pat_c4d2_restart';
        const cycleId = 'cycle_c4d2_restart';
        final apiClient = AegisApiClient(
          client: MockClient((_) async => http.Response('{}', 200)),
        );
        final auth = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault1 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault1.initFuture;
        await vault1.setActivePatientId(patientId);

        await _seedCompletedM1AndTelemetry(
          vault1,
          cycleId: cycleId,
          patientId: patientId,
        );
        await vault1.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycleId',
        );

        // Server reports in-flight consilium with 5 completed specialists
        final inFlightStatus = ClientCascadeStatusResponse.fromJson({
          'patient_id': patientId,
          'has_active_cycle': true,
          'active_cycle_id': cycleId,
          'cycle_status': 'active',
          'has_preparatory_anamnesis': true,
          'has_preparatory_ecg': true,
          'has_preparatory_labs': true,
          'is_primary_consilium_completed': false,
          'is_primary_consilium_in_flight': true,
          'primary_consilium_status': 'running',
          'primary_consilium_stage': 'specialists_parallel',
          'primary_consilium_completed_specialists': [
            'cvs',
            'gi_tract',
            'respiratory',
            'nervous',
            'kidneys',
          ],
          'primary_consilium_total_specialists': 8,
          'primary_consilium_deputy_completed': false,
          'primary_consilium_chief_completed': false,
          'primary_consilium_in_flight_idempotency_key': 'run_primary_$cycleId',
          'primary_consilium_last_idempotency_key': 'run_primary_$cycleId',
          'primary_consilium_lease_expires_at_utc': '2026-11-29T12:05:00Z',
          'primary_consilium_updated_at_utc': '2026-11-29T12:00:10Z',
        });

        expect(inFlightStatus.isPrimaryConsiliumInFlight, isTrue);
        expect(inFlightStatus.primaryConsiliumStatus, 'running');
        expect(inFlightStatus.primaryConsiliumStage, 'specialists_parallel');
        expect(inFlightStatus.primaryConsiliumCompletedSpecialists.length, 5);
        expect(inFlightStatus.primaryConsiliumTotalSpecialists, 8);
        expect(inFlightStatus.primaryConsiliumDeputyCompleted, isFalse);
        expect(inFlightStatus.primaryConsiliumChiefCompleted, isFalse);

        await vault1.syncOnboardingStateFromServerStatus(
          inFlightStatus,
          expectedPatientId: patientId,
        );
        await vault1.flushPendingWrites();
        vault1.dispose();

        // Simulate cold restart before consilium completion
        final vault2 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault2.initFuture;
        await vault2.setActivePatientId(patientId);

        final pendingOp = vault2.getPendingConsiliumOperationForCycle(cycleId);
        expect(pendingOp, isNotNull);
        expect(pendingOp!.idempotencyKey, 'run_primary_$cycleId');
        expect(pendingOp.status, 'running');
        expect(pendingOp.stage, 'specialists_parallel');
        expect(pendingOp.completedSpecialists.length, 5);
        expect(vault2.isConsiliumAwaitingDashboardOpenForCycle(cycleId), isTrue);
        expect(vault2.isDashboardOpenConfirmedForCycle(cycleId), isFalse);

        vault2.dispose();
        auth.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '7 & 12. App restart after completed but before dashboard confirmation stays in primaryConsilium, and tapping VIEW IN ATLAS confirms and transitions single RootGateScreen ModalRoute to AtlasScreen',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        const patientId = 'pat_c4d2_7';
        const cycleId = 'cycle_c4d2_7';

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_status': 'active',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_ecg': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': true,
                  'primary_consilium_status': 'completed',
                  'primary_consilium_stage': 'completed',
                  'primary_consilium_completed_specialists': [
                    'cvs',
                    'gi_tract',
                    'respiratory',
                    'nervous',
                    'musculoskeletal',
                    'kidneys',
                    'immune',
                    'endocrine',
                  ],
                  'primary_consilium_deputy_completed': true,
                  'primary_consilium_chief_completed': true,
                }),
                200,
              );
            }
            if (request.url.path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(cycleId)),
                200,
              );
            }
            if (request.url.path.endsWith('/api/v1/client/labs/state')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'total_submissions': 0,
                  'total_markers_recorded': 0,
                  'active_markers': [],
                }),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );
        final auth = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );

        // Setup initial Vault where consilium was launched and user closed app before completion
        final vaultInit = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vaultInit.initFuture;
        await vaultInit.setActivePatientId(patientId);
        await _seedCompletedM1AndTelemetry(
          vaultInit,
          cycleId: cycleId,
          patientId: patientId,
        );
        await vaultInit.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycleId',
        );
        await vaultInit.flushPendingWrites();
        vaultInit.dispose();

        // Cold restart: server has now completed Primary Consilium
        final vaultRestarted = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vaultRestarted.initFuture;
        await vaultRestarted.setActivePatientId(patientId);

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: auth,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4D2TestGraph(
            vault: vaultRestarted,
            authManager: auth,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: const RootGateScreen(),
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 80));

        // RootGateScreen._verifyServerOnboardingStatus recovered reports with confirmDashboardOpen: false
        expect(vaultRestarted.isConsiliumCompleted, isTrue);
        expect(
          vaultRestarted.isConsiliumAwaitingDashboardOpenForCycle(cycleId),
          isTrue,
        );
        expect(
          vaultRestarted.isDashboardOpenConfirmedForCycle(cycleId),
          isFalse,
        );
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);

        // Capture the single RootGateScreen ModalRoute before tapping VIEW IN ATLAS
        final navigator = tester.state<NavigatorState>(find.byType(Navigator));
        final routeBefore = RootGateScreen.findMountedRouteIn(navigator);
        expect(routeBefore, isNotNull);

        // Tap VIEW IN ATLAS (manual dashboard open confirmation; C4-G.4 shockwave runs ~450ms)
        await tester.tap(find.byKey(const Key('goto_atlas_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 500));
        await tester.pump(const Duration(milliseconds: 100));

        expect(
          vaultRestarted.isDashboardOpenConfirmedForCycle(cycleId),
          isTrue,
        );
        expect(
          vaultRestarted.isConsiliumAwaitingDashboardOpenForCycle(cycleId),
          isFalse,
        );
        expect(find.byType(AtlasScreen), findsOneWidget);

        // Verify the exact same single RootGateScreen ModalRoute is preserved
        final routeAfter = RootGateScreen.findMountedRouteIn(navigator);
        expect(identical(routeBefore, routeAfter), isTrue);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vaultRestarted.dispose();
        auth.dispose();
        apiClient.close();
      },
    );

    test(
      '8. Neo Cycle 1 -> Cycle 2 does NOT inherit Cycle 1 dashboard confirmation, and Neo prepared is NOT treated as completed',
      () async {
        const patientId = 'pat_c4d2_neo';
        const cycle1 = 'cycle_neo_1';
        const cycle2 = 'cycle_neo_2';
        final apiClient = AegisApiClient(
          client: MockClient((_) async => http.Response('{}', 200)),
        );
        final auth = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);

        // Complete Cycle 1 and confirm dashboard open
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycle1,
          patientId: patientId,
        );
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycle1,
          expectedPatientId: patientId,
        );
        await vault.recordClientReports(
          cycleId: cycle1,
          reports: _sampleReportModels(cycle1),
          expectedPatientId: patientId,
          confirmDashboardOpen: false,
        );
        await vault.confirmDashboardOpenForCycle(
          cycleId: cycle1,
          expectedPatientId: patientId,
        );
        expect(vault.isDashboardOpenConfirmedForCycle(cycle1), isTrue);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.atlas,
        );

        // Start Neo Reassessment for Cycle 2
        final prepared = await vault.prepareForNeoReassessment(
          newCycleId: cycle2,
          previousCycleId: cycle1,
          expectedPatientId: patientId,
        );
        expect(prepared, isTrue);

        // Cycle 2 MUST NOT inherit Cycle 1's dashboard confirmation
        expect(vault.isDashboardOpenConfirmedForCycle(cycle1), isTrue);
        expect(vault.isDashboardOpenConfirmedForCycle(cycle2), isFalse);
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycle2), isFalse);

        // Complete M1, telemetry, and launch consilium for Cycle 2
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycle2,
          patientId: patientId,
        );
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycle2,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycle2',
        );

        // Backend reaches `prepared` for Neo Cycle 2 (is_primary_consilium_completed is false)
        final neoPreparedStatus = ClientCascadeStatusResponse.fromJson({
          'patient_id': patientId,
          'has_active_cycle': true,
          'active_cycle_id': cycle2,
          'cycle_status': 'active',
          'is_neo_reassessment': true,
          'reassessment_status': 'prepared',
          'has_preparatory_anamnesis': true,
          'has_preparatory_ecg': true,
          'has_preparatory_labs': true,
          'is_primary_consilium_completed': false,
          'primary_consilium_status': 'prepared',
          'primary_consilium_stage': 'prepared',
          'primary_consilium_deputy_completed': true,
          'primary_consilium_chief_completed': true,
        });

        expect(neoPreparedStatus.isNeoPreparedAwaitingActivation, isTrue);
        expect(neoPreparedStatus.isPrimaryConsiliumCompleted, isFalse);

        await vault.syncOnboardingStateFromServerStatus(
          neoPreparedStatus,
          expectedPatientId: patientId,
        );

        // Neo `prepared` MUST NOT be treated as completed!
        expect(vault.isConsiliumCompleted, isFalse);
        expect(isPrimaryConsiliumConfirmed(vault: vault, auth: auth), isFalse);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.primaryConsilium,
        );

        // Now Neo Cycle 2 activates and reports are saved with confirmDashboardOpen: false
        await vault.recordClientReports(
          cycleId: cycle2,
          reports: _sampleReportModels(cycle2),
          expectedPatientId: patientId,
          confirmDashboardOpen: false,
        );
        expect(vault.isConsiliumCompleted, isTrue);
        expect(vault.isDashboardOpenConfirmedForCycle(cycle2), isFalse);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.primaryConsilium,
        );

        // Manual confirmation for Cycle 2 unlocks Atlas for Cycle 2
        await vault.confirmDashboardOpenForCycle(
          cycleId: cycle2,
          expectedPatientId: patientId,
        );
        expect(vault.isDashboardOpenConfirmedForCycle(cycle2), isTrue);
        expect(
          resolveOnboardingStage(vault: vault, auth: auth),
          AegisOnboardingStage.atlas,
        );

        vault.dispose();
        auth.dispose();
        apiClient.close();
      },
    );

    test(
      '9 & 10. Patient switch during asynchronous save blocks cross-patient contamination, and repeated confirmDashboardOpenForCycle is idempotent',
      () async {
        const patientA = 'pat_c4d2_A';
        const patientB = 'pat_c4d2_B';
        const cycleA = 'cycle_c4d2_A';
        final vault = VaultService(storage: memoryVaultStorage);
        await vault.initFuture;
        await vault.setActivePatientId(patientA);

        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleA,
          patientId: patientA,
        );
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleA,
          expectedPatientId: patientA,
        );
        await vault.recordClientReports(
          cycleId: cycleA,
          reports: _sampleReportModels(cycleA),
          expectedPatientId: patientA,
          confirmDashboardOpen: false,
        );

        // Switch active patient to Patient B before Patient A's confirmation callback runs
        await vault.setActivePatientId(patientB);

        final staleConfirm = await vault.confirmDashboardOpenForCycle(
          cycleId: cycleA,
          expectedPatientId: patientA,
        );
        expect(staleConfirm, isFalse);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleA), isFalse);

        final staleLaunch = await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleA,
          expectedPatientId: patientA,
        );
        expect(staleLaunch, isFalse);

        // Switch back to Patient A: Patient A is still awaiting manual confirmation
        await vault.setActivePatientId(patientA);
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleA), isTrue);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleA), isFalse);

        // First confirmation succeeds
        final firstConfirm = await vault.confirmDashboardOpenForCycle(
          cycleId: cycleA,
          expectedPatientId: patientA,
        );
        expect(firstConfirm, isTrue);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleA), isTrue);

        // Scenario 10: Repeated confirmation is idempotent and returns true
        final secondConfirm = await vault.confirmDashboardOpenForCycle(
          cycleId: cycleA,
          expectedPatientId: patientA,
        );
        expect(secondConfirm, isTrue);
        expect(vault.isDashboardOpenConfirmedForCycle(cycleA), isTrue);
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleA), isFalse);

        vault.dispose();
      },
    );

    test(
      '11. Offline recovery and expired authentication before vs. after Consilium completion (and before vs. after dashboard confirmation)',
      () async {
        const patientId = 'pat_c4d2_offline';
        const cycleId = 'cycle_c4d2_offline';
        final apiClient = AegisApiClient(
          client: MockClient((_) async => http.Response('{}', 200)),
        );

        // Expired token session
        final expiredAuth = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
          status: AuthSessionStatus.expired,
        );
        expect(expiredAuth.isAuthenticated, isFalse);
        expect(expiredAuth.confirmedAttributionPatientId, patientId);

        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: expiredAuth,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);

        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
        );

        // Before Consilium completion with expired auth -> requires authentication
        expect(
          resolveOnboardingStage(vault: vault, auth: expiredAuth),
          AegisOnboardingStage.authentication,
        );

        // After Consilium completion (persisted locally), before dashboard confirmation,
        // even with expired token -> stays on primaryConsilium so user can confirm dashboard open
        await vault.recordClientReports(
          cycleId: cycleId,
          reports: _sampleReportModels(cycleId),
          expectedPatientId: patientId,
          confirmDashboardOpen: false,
        );
        expect(
          resolveOnboardingStage(vault: vault, auth: expiredAuth),
          AegisOnboardingStage.primaryConsilium,
        );

        // After dashboard confirmation with expired token -> opens cached offline Atlas
        await vault.confirmDashboardOpenForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
        );
        expect(
          resolveOnboardingStage(vault: vault, auth: expiredAuth),
          AegisOnboardingStage.atlas,
        );

        vault.dispose();
        expiredAuth.dispose();
        apiClient.close();
      },
    );
  });
}
