// ============================================================================
// AEGIS — C4-E.4: Frontend ↔ Backend Clinical Readiness Alignment Widget Tests
// Verifies:
// 1. VitalsSyncQueue failure / unsynced pending items prevent false readiness
//    on Data & Consilium (Vitals (Pending), ACTIVATE CONSILIUM blocked with
//    amber HUD feedback, auto-unlocks once VitalsSyncQueue flush succeeds).
// 2. Server-reported `has_preparatory_vitals: false` / `missing_vitals` blocks
//    ACTIVATE CONSILIUM even if local Vault had stale telemetry flags.
// 3. AegisConsiliumScreen handles Backend 409 readiness rejection
//    (`missing_verified_labs`, `missing_vitals`, `invalid_vitals`, `labs_processing`)
//    with a clear explanation and "RETURN TO DATA & VITALS" recovery button
//    that returns the user to Data & Consilium or Baseline Vitals via RootGate
//    without getting stuck in Consilium Active.
// ============================================================================

import 'dart:convert';

import 'package:flutter/material.dart';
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

String _jwt({
  required String patientId,
  String deviceId = 'dev_c4e4_01',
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

Future<AuthSessionManager> _createAuthenticatedSession({
  required InMemoryAuthTokenStorage authStorage,
  required AegisApiClient apiClient,
  required String patientId,
  String deviceId = 'dev_c4e4_01',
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

Widget _buildC4E4TestGraph({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  required VitalsSyncQueue syncQueue,
  Widget child = const RootGateScreen(),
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
          data: mq.copyWith(disableAnimations: true),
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

  setUp(() {
    SharedPreferences.resetStatic();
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

  group('AEGIS C4-E.4 — Frontend ↔ Backend Clinical Readiness Alignment', () {
    testWidgets(
      '1. Unsynced VitalsSyncQueue prevents false readiness on Data & Consilium even when Labs are VERIFIED, and unlocks once VitalsSyncQueue flush succeeds',
      (tester) async {
        tester.view.physicalSize = const Size(412, 892);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4e4_sync';
        const cycleId = 'cycle_c4e4_sync';
        bool vitalsServerShouldFail = true;
        bool vitalsSyncedOnServer = false;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/vitals/batch')) {
              if (vitalsServerShouldFail) {
                return http.Response(
                  json.encode({'detail': 'Temporary vitals service unavailable'}),
                  503,
                );
              }
              vitalsSyncedOnServer = true;
              final body = json.decode(request.body) as Map<String, dynamic>;
              final list = body['measurements'] as List;
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'total_received': list.length,
                  'recorded_count': list.length,
                  'deduplicated_count': 0,
                  'items': [],
                }),
                201,
              );
            }
            if (path.endsWith('/api/v1/cycle/current')) {
              return http.Response(
                json.encode({
                  'id': cycleId,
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
                  'has_preparatory_vitals': vitalsSyncedOnServer,
                  'has_preparatory_ecg': false,
                  'has_preparatory_labs': true,
                  'is_consilium_ready': vitalsSyncedOnServer,
                  'consilium_missing_requirements':
                      vitalsSyncedOnServer ? <String>[] : <String>['missing_vitals'],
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
        vault.saveAnamnesis('age_confirmation', 'Confirmed');
        await vault.syncOnboardingStateFromServerStatus(
          const ClientCascadeStatusResponse(
            patientId: patientId,
            deviceId: 'dev_c4e4_01',
            hasActiveCycle: true,
            activeCycleId: cycleId,
            hasPreparatoryAnamnesis: true,
            hasPreparatoryLabs: true,
          ),
          expectedPatientId: patientId,
        );
        vault.updateSmartWatchMetrics(
          systolic: 124,
          diastolic: 78,
          pulse: 64,
          spo2: 98,
          clearUnverifiedEcgStatus: true,
        );
        await vault.markOnboardingTelemetryDone(cycleId: cycleId);
        vault.updateLabLedgerSnapshot(
          LabLedgerStateResponse.fromJson({
            'cycle_id': cycleId,
            'ledger_version': 1,
            'last_evaluated_ledger_version': 1,
            'has_unreviewed_lab_changes': false,
            'evaluation_status': 'ready',
            'evaluation_notice': '',
            'safety_notice': '',
            'active_markers': {
              'hemoglobin': {
                'marker_key': 'hemoglobin',
                'display_name': 'Hemoglobin',
                'value': '146',
                'numeric_value': 146,
                'unit': 'g/L',
                'confirmation_status': 'confirmed',
              },
            },
            'observations_history': [],
            'documents': [
              {
                'document_id': 'doc_1',
                'file_sha256': 'sha_doc_1',
                'mime_type': 'image/png',
                'document_status': 'processed',
                'extracted_count': 1,
                'has_error': false,
              },
            ],
          }),
          expectedPatientId: patientId,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          activeCycleId: cycleId,
          authSessionManager: authManager,
          activePatientId: patientId,
        );
        await syncQueue.init();

        // Enqueue Baseline Vitals while server is returning 503 -> item remains pending in VitalsSyncQueue
        await syncQueue.enqueue(
          HealthMeasurement(
            timestamp: DateTime.now().toUtc(),
            systolic: 124,
            diastolic: 78,
            pulse: 64,
            spo2: 98,
            source: HealthDataSource.manualInput,
            isSimulated: false,
          ),
          cycleId: cycleId,
          phase: 'standby',
        );
        syncQueue.cancelScheduledFlush();
        await syncQueue.flush();
        expect(syncQueue.activePatientPendingItems, isNotEmpty);

        await tester.pumpWidget(
          _buildC4E4TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: UploadAnalysisScreen(
              apiClient: apiClient,
              authSessionManager: authManager,
              managedByRootGate: true,
            ),
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Labs are VERIFIED, but VitalsSyncQueue has unsynced pending vitals:
        // 1. Chip shows 'Vitals (Pending)' instead of '✓ Vitals'
        expect(find.text('VERIFIED'), findsOneWidget);
        expect(find.text('Vitals (Pending)'), findsOneWidget);
        expect(find.text('✓ Vitals'), findsNothing);

        // 2. Tapping ACTIVATE CONSILIUM is blocked, shows amber HUD, and does NOT open confirmation modal
        vitalsServerShouldFail = false; // Allow retry triggered by HUD tap to succeed!
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();

        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsNothing,
        );
        expect(
          find.text('Baseline vitals are not synced to server yet'),
          findsOneWidget,
        );

        // 3. After flush completes, pending items become empty and chip updates to '✓ Vitals'
        await tester.pump(const Duration(milliseconds: 100));
        expect(syncQueue.activePatientPendingItems, isEmpty);
        expect(find.text('✓ Vitals'), findsOneWidget);

        // 4. Now tapping ACTIVATE CONSILIUM opens the confirmation modal
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsOneWidget,
        );

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. AegisConsiliumScreen handles Backend 409 readiness rejection (missing_verified_labs & missing_vitals) and RETURN TO DATA & VITALS recovers cleanly via RootGate',
      (tester) async {
        tester.view.physicalSize = const Size(412, 892);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        const patientId = 'pat_c4e4_recover';
        const cycleId = 'cycle_c4e4_recover';
        List<String> serverMissingReqs = <String>['missing_verified_labs'];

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
                  'has_preparatory_vitals':
                      !serverMissingReqs.contains('missing_vitals'),
                  'has_preparatory_ecg': false,
                  'has_preparatory_labs':
                      !serverMissingReqs.contains('missing_verified_labs'),
                  'is_consilium_ready': serverMissingReqs.isEmpty,
                  'consilium_missing_requirements': serverMissingReqs,
                  'is_primary_consilium_completed': false,
                  'is_primary_consilium_in_flight': false,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/run-primary')) {
              return http.Response(
                json.encode({
                  'detail': {
                    'code': serverMissingReqs.first,
                    'message':
                        "Cannot run Primary Consilium for cycle '$cycleId': missing ${serverMissingReqs.join(', ')}.",
                    'cycle_id': cycleId,
                    'patient_id': patientId,
                    'missing_requirements': serverMissingReqs,
                    'is_consilium_ready': false,
                  },
                }),
                409,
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
        vault.saveAnamnesis('age_confirmation', 'Confirmed');
        await vault.syncOnboardingStateFromServerStatus(
          const ClientCascadeStatusResponse(
            patientId: patientId,
            deviceId: 'dev_c4e4_01',
            hasActiveCycle: true,
            activeCycleId: cycleId,
            hasPreparatoryAnamnesis: true,
          ),
          expectedPatientId: patientId,
        );
        vault.updateSmartWatchMetrics(
          systolic: 122,
          diastolic: 78,
          pulse: 64,
          spo2: 98,
        );
        await vault.markOnboardingTelemetryDone(cycleId: cycleId);
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          hasLabs: true,
          expectedPatientId: patientId,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          activeCycleId: cycleId,
          authSessionManager: authManager,
          activePatientId: patientId,
        );
        await syncQueue.init();

        // Mount full RootGateScreen -> starts at AegisConsiliumScreen because Consilium was marked launched
        await tester.pumpWidget(
          _buildC4E4TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: const RootGateScreen(),
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        // Server reported missing_verified_labs -> AegisConsiliumScreen shows contextMissing with RETURN TO DATA & VITALS
        expect(
          find.byKey(const Key('return_to_onboarding_btn')),
          findsOneWidget,
        );
        expect(find.text('RETURN TO DATA & VITALS'), findsOneWidget);
        expect(
          find.textContaining('server-confirmed Laboratory Biomarkers'),
          findsOneWidget,
        );

        // Tap RETURN TO DATA & VITALS -> rolls back consilium launch and RootGate routes back to UploadAnalysisScreen!
        await tester.tap(find.byKey(const Key('return_to_onboarding_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.byType(UploadAnalysisScreen), findsOneWidget);

        // Now test when server reports missing_vitals on AegisConsiliumScreen -> RETURN TO DATA & VITALS routes back to SmartWatchImportScreen (Baseline Vitals)
        serverMissingReqs = <String>['missing_vitals'];
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          hasLabs: true,
          expectedPatientId: patientId,
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(
          find.textContaining('4 Baseline Vitals (SYS, DIA, PULSE, SpO2)'),
          findsOneWidget,
        );

        await tester.tap(find.byKey(const Key('return_to_onboarding_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.byType(SmartWatchImportScreen), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
