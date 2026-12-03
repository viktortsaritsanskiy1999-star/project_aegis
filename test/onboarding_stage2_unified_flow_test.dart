import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:image_picker/image_picker.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:aegis_health/widgets/athena_welcome_hud.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/athena_trigger_service.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/auth/google_auth_service.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/aegis_device_pairing_modal.dart';

class _Stage2MockGoogleAuthService implements IGoogleAuthService {
  Future<String?> Function()? onSignIn;

  @override
  Future<String?> signInAndGetIdToken() async {
    return onSignIn != null ? await onSignIn!() : null;
  }

  @override
  Future<void> signOut() async {}
}

String _jwt({
  required String patientId,
  required String deviceId,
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
        'exp':
            DateTime.now().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/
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
        'report_date': '2026-11-17',
        'highlights': ['Baseline verified.'],
      },
      'created_at': '2026-11-17T08:00:00Z',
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
        'report_date': '2026-11-17',
        'system_key': 'cvs',
        'has_changes': false,
        'highlights': ['Resting HR optimal'],
        'entries': [],
      },
      'created_at': '2026-11-17T08:00:00Z',
    },
  ];
}

void _populateCards1To15(VaultService vault) {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  vault.saveAnamnesis('gender', 'Male');
  vault.saveAnamnesis('age', '34');
  vault.saveAnamnesis('height', '180');
  vault.saveAnamnesis('weight', '78');
  vault.saveAnamnesis('weight_change_status', 'Stable');
  vault.saveAnamnesis('nicotine_status', 'Never');
  vault.saveAnamnesis('alcohol_status', 'No');
  vault.saveAnamnesis('spec_factors', 'None');
  vault.saveAnamnesis('sleep_duration', '7–8 hours');
  vault.saveAnamnesis('sleep_quality', 'Good');
  vault.saveAnamnesis('sleep_symptoms', ['No issues']);
  vault.saveAnamnesis('sleep_schedule', 'Consistent');
  vault.saveAnamnesis('diet_types', 'Balanced');
  vault.saveAnamnesis('diet_habits', 'Regular');
  vault.saveAnamnesis('drinks_types', ['Water']);
  vault.saveAnamnesis('gi_signals', 'None');
  vault.saveAnamnesis('work_type', 'Sedentary');
  vault.saveAnamnesis('work_schedule', '5/2');
  vault.saveAnamnesis('sport_level', 'Light');
  vault.saveAnamnesis('chronic_diseases_status', 'No');
  vault.saveAnamnesis('chronic_diseases', 'No');
  vault.saveAnamnesis('recent_events_status', 'No');
  vault.saveAnamnesis('recent_illness', 'No');
  vault.saveAnamnesis('infectious_history_status', 'No');
  vault.saveAnamnesis('critical_infections', 'No chronic infections (Negative)');
  vault.saveAnamnesis('family_history_status', 'No');
  vault.saveAnamnesis('heredity_risks', 'No');
}

Widget _buildStage2Graph({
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
    child: child,
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage memoryVaultStorage;
  late InMemoryAuthTokenStorage memoryAuthStorage;
  late _Stage2MockGoogleAuthService mockGoogleAuth;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    memoryVaultStorage = InMemoryVaultStorage();
    memoryAuthStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(memoryVaultStorage);
    mockGoogleAuth = _Stage2MockGoogleAuthService();
    GoogleAuthService.instance = mockGoogleAuth;
  });

  tearDown(() {
    GoogleAuthService.instance = null;
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('Stage 2 Unified First-Run Onboarding Navigation', () {
    testWidgets(
      '1. Splash V4 -> Auth Screen (Google primary) -> Age Gate 18+ after sign-in',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        mockGoogleAuth.onSignIn = () async => 'google_id_token_stage2';

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/auth/google') {
            return http.Response(
              json.encode({
                'access_token': _jwt(patientId: 'pat_g_1', deviceId: 'dev_g_1'),
                'refresh_token': 'ref_g_1',
                'token_type': 'Bearer',
                'expires_in': 3600,
                'expires_at': DateTime.now()
                    .toUtc()
                    .add(const Duration(hours: 1))
                    .toIso8601String(),
                'refresh_expires_at': DateTime.now()
                    .toUtc()
                    .add(const Duration(days: 7))
                    .toIso8601String(),
                'patient_id': 'pat_g_1',
                'device_id': 'dev_g_1',
                'scope': AegisScopes.standardDeviceScopes.join(' '),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'patient_id': 'pat_save_01',
                'status': 'active',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/vitals/batch') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'total_received': 1,
                'recorded_count': 1,
                'deduplicated_count': 0,
                'items': [],
              }),
              201,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_g_1',
                'device_id': 'dev_g_1',
                'has_active_cycle': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final authManager = AuthSessionManager(
          apiClient: apiClient,
          storage: memoryAuthStorage,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage2Graph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: const AegisApp(
              debugSkipSplashVideoInitialization: true,
              debugSimulatedSplashVideoDuration: Duration(milliseconds: 200),
            ),
          ),
        );

        await tester.pump(const Duration(milliseconds: 220));
        await tester.pump(const Duration(milliseconds: 2100));
        await tester.pumpAndSettle();

        // Lands on Authentication-first screen (no Back button in root onboarding mode)
        expect(find.byType(AegisDevicePairingModal), findsOneWidget);
        expect(find.text('Sign In to AEGIS'), findsOneWidget);
        expect(find.byKey(const Key('pairing_back_button')), findsNothing);
        expect(find.byType(AtlasScreen), findsNothing);

        // Tap Continue with Google -> authenticates -> waits Vault -> moves to Age Gate 18+
        await tester.tap(find.byKey(const Key('continue_with_google_button')));
        await tester.pumpAndSettle();

        expect(authManager.isAuthenticated, isTrue);
        expect(vault.activePatientId, equals('pat_g_1'));
        expect(find.byType(AnamnesisScreen), findsOneWidget);
        expect(find.text('Clinical & Age Clearance'), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. Google Sign-In without OAuth configuration shows clear error and never simulates login; release hides 6-digit code',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        // Real GoogleAuthService with no AEGIS_GOOGLE_SERVER_CLIENT_ID configured
        GoogleAuthService.instance = GoogleAuthService(serverClientId: '');

        final mockClient = MockClient((_) async => http.Response('{}', 200));
        final apiClient = AegisApiClient(client: mockClient);
        final authManager = AuthSessionManager(
          apiClient: apiClient,
          storage: memoryAuthStorage,
        );
        await authManager.initialize();
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage2Graph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: const MaterialApp(
              home: AegisDevicePairingModal(
                isOnboardingMode: true,
                allowPairingCodeOverride: false,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // Release-mode auth UI hides 6-digit pairing code and keeps Google primary
        expect(find.byKey(const Key('continue_with_google_button')), findsOneWidget);
        expect(find.byKey(const Key('pairing_code_input')), findsNothing);
        expect(find.byKey(const Key('pair_device_button')), findsNothing);

        await tester.tap(find.byKey(const Key('continue_with_google_button')));
        await tester.pumpAndSettle();

        expect(authManager.isAuthenticated, isFalse);
        expect(find.byKey(const Key('pairing_error_banner')), findsOneWidget);
        expect(
          find.textContaining('Google Sign-In is not configured'),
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
      '3. Authenticated -> Card 16 FINISH -> M1 failure allows retry -> M1 success goes directly to Telemetry -> Labs -> Consilium -> Atlas -> Meet Athena',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        int intakeCalls = 0;
        bool failFirstIntake = true;
        bool m1Done = false;
        bool labsDone = false;
        bool consiliumDone = false;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
            intakeCalls++;
            if (failFirstIntake) {
              failFirstIntake = false;
              return http.Response(
                json.encode({'detail': 'Temporary upstream timeout'}),
                503,
                headers: {'content-type': 'application/json'},
              );
            }
            m1Done = true;
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_e2e_01',
                'status': 'processed',
                'intake_version': 1,
                'created_at_utc': '2026-11-17T08:00:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'patient_id': 'pat_save_01',
                'status': 'active',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/vitals/batch') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'total_received': 1,
                'recorded_count': 1,
                'deduplicated_count': 0,
                'items': [],
              }),
              201,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_e2e_01',
                'device_id': 'dev_e2e_01',
                'has_active_cycle': m1Done,
                'active_cycle_id': m1Done ? 'cycle_e2e_01' : null,
                'has_preparatory_anamnesis': m1Done,
                'has_preparatory_labs': labsDone,
                'has_preparatory_ecg': false,
                'has_valid_vitals': true,
                'is_consilium_ready': m1Done && labsDone,
                'consilium_missing_requirements': labsDone ? [] : ['labs'],
                'is_primary_consilium_completed': consiliumDone,
                'primary_consilium_status': consiliumDone ? 'completed' : 'idle',
                'primary_consilium_stage': consiliumDone ? 'completed' : 'idle',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/run-primary') {
            consiliumDone = true;
            final list = _sampleReportsJson('cycle_e2e_01');
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_e2e_01',
                'status': 'completed',
                'completed_at_utc': '2026-11-17T08:05:00Z',
                'overall_report': list[0],
                'system_reports': {'cvs': list[1]},
                'vitals_thresholds': {
                  'min_pessimum_bpm': 45,
                  'max_pessimum_bpm': 165,
                },
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/reports/client') {
            return http.Response(
              json.encode(_sampleReportsJson('cycle_e2e_01')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final authManager = AuthSessionManager(
          apiClient: apiClient,
          storage: memoryAuthStorage,
        );
        final nowUtc = DateTime.now().toUtc();
        await memoryAuthStorage.saveSession(
          AuthSession(
            accessToken: _jwt(patientId: 'pat_e2e_01', deviceId: 'dev_e2e_01'),
            refreshToken: 'ref_e2e_01',
            expiresIn: 7200,
            expiresAt: nowUtc.add(const Duration(hours: 2)),
            refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
            patientId: 'pat_e2e_01',
            deviceId: 'dev_e2e_01',
            scope: AegisScopes.standardDeviceScopes.join(' '),
          ),
        );
        await authManager.initialize();

        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId('pat_e2e_01');
        _populateCards1To15(vault);
        vault.saveAnamnesis('medications_status', 'No');
        vault.saveAnamnesis('medications', 'No');
        vault.saveAnamnesis('anamnesis_last_page', 16);

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage2Graph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: const AegisApp(enableStartupSplash: false),
          ),
        );
        await tester.pumpAndSettle();

        // Resumes cleanly on Card 16 (Medications) bypassing Age Gate
        expect(find.byType(AnamnesisScreen), findsOneWidget);
        expect(find.text('Clinical & Age Clearance'), findsNothing);
        expect(find.byKey(const Key('meds_finish_button')), findsOneWidget);

        // First FINISH fails on 503 -> stays on Card 16, preserves answers, no Pairing popup, no Atlas
        await tester.tap(find.byKey(const Key('meds_finish_button')));
        await tester.pumpAndSettle();
        expect(intakeCalls, 1);
        expect(find.byType(AegisDevicePairingModal), findsNothing);
        expect(find.byType(AtlasScreen), findsNothing);
        expect(find.byKey(const Key('meds_finish_button')), findsOneWidget);
        expect(vault.getSystemContext('global')['medications_status'], 'No');

        // Retry FINISH -> HTTP 200 -> skips legacy _stepFinal -> goes directly to SmartWatchImportScreen
        await tester.tap(find.byKey(const Key('meds_finish_button')));
        await tester.pumpAndSettle();
        expect(intakeCalls, 2);
        expect(find.text('Your Profile is Configured! 🚀'), findsNothing);
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        // Telemetry Continue with valid vitals & optional ECG modal (C4-E.1 PATH B) -> UploadAnalysisScreen
        await tester.enterText(find.byType(TextField).at(0), '120');
        await tester.enterText(find.byType(TextField).at(1), '80');
        await tester.enterText(find.byType(TextField).at(2), '72');
        await tester.enterText(find.byType(TextField).at(3), '98');
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('continue_without_ecg_modal')), findsOneWidget);
        await tester.tap(find.byKey(const Key('ecg_optional_modal_yes_button')));
        await tester.pumpAndSettle();
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        // C4-E.3/E.4: Labs are mandatory (no skip button); once labs are confirmed -> ACTIVATE CONSILIUM -> AegisConsiliumScreen -> CONSENSUS REACHED -> manual OPEN HEALTH DASHBOARD -> Atlas + AthenaWelcomeHud
        expect(find.byKey(const Key('labs_skip_button')), findsNothing);
        labsDone = true;
        await vault.markOnboardingLabsDone(cycleId: 'cycle_e2e_01');
        for (int i = 0; i < 6; i++) {
          await tester.pump(const Duration(milliseconds: 100));
        }

        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);
        // Either Consilium auto-launches via C4-D.3 or exposes run_consilium_btn -> completes to CONSENSUS REACHED
        if (find.byKey(const Key('run_consilium_btn')).evaluate().isNotEmpty) {
          await tester.tap(find.byKey(const Key('run_consilium_btn')));
        }
        for (int i = 0; i < 10; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(vault.isConsiliumCompleted, isTrue);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);
        await tester.tap(find.byKey(const Key('goto_atlas_btn')));
        for (int i = 0; i < 25; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.byType(AthenaWelcomeHud), findsOneWidget);
        expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4. Telemetry Save -> Labs Upload Analyze -> To Consilium transition',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        bool labsUploaded = false;
        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            labsUploaded = true;
            return http.Response(
              json.encode({
                'patient_id': 'pat_save_01',
                'cycle_id': 'cycle_save_01',
                'operation_id': 'op_save_01',
                'idempotency_key': request.headers['Idempotency-Key'],
                'status': 'success',
                'ledger_version': 2,
                'has_unreviewed_lab_changes': false,
                'extracted_count': 1,
                'confirmed_markers': [
                  {
                    'marker_key': 'glucose',
                    'original_name': 'Glucose',
                    'raw_value': '5.1',
                    'numeric_value': 5.1,
                    'unit': 'mmol/L',
                    'sample_date': '2026-11-17',
                    'is_critical_flag': false,
                    'is_uncertain': false,
                    'is_recognition_ambiguous': false,
                  }
                ],
                'unconfirmed_markers': [],
                'documents': [
                  {
                    'document_id': 'doc_save_01',
                    'document_status': 'processed',
                    'extracted_count': 1,
                    'has_error': false,
                  }
                ],
                'created_at_utc': '2026-11-17T08:02:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/labs/state' ||
              request.url.path == '/api/v1/client/cascade/labs/ledger') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'ledger_version': 2,
                'last_evaluated_ledger_version': 0,
                'has_unreviewed_lab_changes': false,
                'evaluation_status': 'ready',
                'evaluation_notice': 'Updated',
                'has_critical_flags': false,
                'safety_notice': 'OK',
                'active_markers': labsUploaded
                    ? {
                        'glucose': {
                          'marker_key': 'glucose',
                          'display_name': 'Glucose',
                          'value': '5.1',
                          'numeric_value': 5.1,
                          'unit': 'mmol/L',
                          'sample_date': '2026-11-17',
                          'confirmation_status': 'confirmed',
                        }
                      }
                    : {},
                'observations_history': [],
                'documents': labsUploaded
                    ? [
                        {
                          'document_id': 'doc_save_01',
                          'document_status': 'processed',
                          'extracted_count': 1,
                          'has_error': false,
                        }
                      ]
                    : [],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'patient_id': 'pat_save_01',
                'status': 'active',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/vitals/batch') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'total_received': 1,
                'recorded_count': 1,
                'deduplicated_count': 0,
                'items': [],
              }),
              201,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_save_01',
                'device_id': 'dev_save_01',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_save_01',
                'has_preparatory_anamnesis': true,
                'has_preparatory_labs': labsUploaded,
                'has_valid_vitals': true,
                'is_consilium_ready': labsUploaded,
                'consilium_missing_requirements': labsUploaded ? [] : ['labs'],
                'is_primary_consilium_completed': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final authManager = AuthSessionManager(
          apiClient: apiClient,
          storage: memoryAuthStorage,
        );
        final nowUtc = DateTime.now().toUtc();
        await memoryAuthStorage.saveSession(
          AuthSession(
            accessToken: _jwt(patientId: 'pat_save_01', deviceId: 'dev_save_01'),
            refreshToken: 'ref_save_01',
            expiresIn: 7200,
            expiresAt: nowUtc.add(const Duration(hours: 2)),
            refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
            patientId: 'pat_save_01',
            deviceId: 'dev_save_01',
            scope: AegisScopes.standardDeviceScopes.join(' '),
          ),
        );
        await authManager.initialize();

        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId('pat_save_01');
        _populateCards1To15(vault);
        vault.saveAnamnesis('medications', 'No');
        // Mark M1 completed in backend-synced vault state
        await vault.syncOnboardingStateFromServerStatus(
          const ClientCascadeStatusResponse(
            patientId: 'pat_save_01',
            deviceId: 'dev_save_01',
            hasActiveCycle: true,
            activeCycleId: 'cycle_save_01',
            hasPreparatoryAnamnesis: true,
          ),
          expectedPatientId: 'pat_save_01',
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage2Graph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: const MaterialApp(home: RootGateScreen()),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        await tester.enterText(find.byType(TextField).at(0), '120');
        await tester.enterText(find.byType(TextField).at(1), '80');
        await tester.enterText(find.byType(TextField).at(2), '72');
        await tester.enterText(find.byType(TextField).at(3), '98');
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.byKey(const Key('telemetry_save_button')));
        await tester.tap(find.byKey(const Key('telemetry_save_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('ecg_optional_modal_yes_button')));
        await tester.pumpAndSettle();

        expect(vault.isOnboardingTelemetryDoneForCycle('cycle_save_01'), isTrue);
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        // Verify Labs Analyze -> ACTIVATE CONSILIUM -> LAUNCH CONSILIUM -> AegisConsiliumScreen (under live RootGateScreen!)
        final pngBytes = Uint8List.fromList([
          0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A,
          0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
        ]);
        UploadAnalysisScreenState.debugFilePickerOverride = () async =>
            FilePickerResult([
              PlatformFile(
                name: 'lab_page.png',
                size: pngBytes.length,
                bytes: pngBytes,
              ),
            ]);
        addTearDown(() {
          UploadAnalysisScreenState.debugFilePickerOverride = null;
        });

        await tester.ensureVisible(find.byKey(const Key('labs_file_picker_dropzone')));
        await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
        for (int i = 0; i < 6; i++) {
          await tester.pump(const Duration(milliseconds: 100));
        }

        await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        for (int i = 0; i < 12; i++) {
          await tester.pump(const Duration(milliseconds: 100));
        }

        expect(labsUploaded, isTrue);
        expect(find.byKey(const Key('activate_consilium_button')), findsOneWidget);
        await tester.ensureVisible(find.byKey(const Key('activate_consilium_button')));
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        for (int i = 0; i < 6; i++) {
          await tester.pump(const Duration(milliseconds: 100));
        }
        expect(find.text('LAUNCH CONSILIUM'), findsOneWidget);
        await tester.tap(find.text('LAUNCH CONSILIUM'));
        for (int i = 0; i < 10; i++) {
          await tester.pump(const Duration(milliseconds: 100));
        }

        expect(vault.isOnboardingLabsDoneForCycle('cycle_save_01'), isTrue);
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '5. Cold-start resume for every intermediate stage + offline & expired session behavior',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final nowUtc = DateTime.now().toUtc();
        Future<void> verifyColdStage({
          required String patientId,
          required void Function(VaultService v) seedVault,
          required Type expectedScreen,
          AuthSessionStatus authStatus = AuthSessionStatus.authenticated,
          bool simulateOffline = false,
        }) async {
          VaultService.resetWriteQueueForTesting();
          AuthSessionManager.resetActiveInstancesForTesting();

          final mockClient = MockClient((request) async {
            if (simulateOffline) {
              throw Exception('Network unreachable');
            }
            if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'patient_id': 'pat_save_01',
                'status': 'active',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/vitals/batch') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'total_received': 1,
                'recorded_count': 1,
                'deduplicated_count': 0,
                'items': [],
              }),
              201,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
              return http.Response('{}', 404);
            }
            return http.Response('{}', 200);
          });
          final apiClient = AegisApiClient(client: mockClient);
          final authManager = AuthSessionManager(
            apiClient: apiClient,
            storage: memoryAuthStorage,
          );
          final session = AuthSession(
            accessToken: _jwt(patientId: patientId, deviceId: 'dev_$patientId'),
            refreshToken: 'ref_$patientId',
            expiresIn: 7200,
            expiresAt: nowUtc.add(const Duration(hours: 2)),
            refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
            patientId: patientId,
            deviceId: 'dev_$patientId',
            scope: AegisScopes.standardDeviceScopes.join(' '),
          );
          await memoryAuthStorage.saveSession(session);
          await authManager.initialize();
          if (authStatus == AuthSessionStatus.expired) {
            authManager.setSessionForTesting(
              session,
              status: AuthSessionStatus.expired,
            );
          }

          final vault = VaultService(
            storage: memoryVaultStorage,
            authSessionManager: authManager,
          );
          await vault.initFuture;
          await vault.setActivePatientId(patientId);
          seedVault(vault);
          await vault.flushPendingWrites();

          final syncQueue = VitalsSyncQueue(
            apiClient: apiClient,
            authSessionManager: authManager,
            enforcePatientIsolation: true,
          );
          await syncQueue.init();

          await tester.pumpWidget(
            _buildStage2Graph(
              vault: vault,
              authManager: authManager,
              apiClient: apiClient,
              syncQueue: syncQueue,
              child: const MaterialApp(home: RootGateScreen()),
            ),
          );
          await tester.pumpAndSettle();

          expect(
            find.byType(expectedScreen),
            findsOneWidget,
            reason: 'Expected $expectedScreen for $patientId',
          );
          if (expectedScreen != AtlasScreen) {
            expect(find.byType(AtlasScreen), findsNothing);
          }

          await tester.pumpWidget(const SizedBox.shrink());
          syncQueue.dispose();
          vault.dispose();
          authManager.dispose();
          apiClient.close();
        }

        // a) Authenticated, Age Gate not passed -> AnamnesisScreen at Page 0
        await verifyColdStage(
          patientId: 'pat_resume_age',
          seedVault: (_) {},
          expectedScreen: AnamnesisScreen,
        );

        // b) Authenticated, Age Gate passed + partial anamnesis -> AnamnesisScreen (never back to 18+)
        await verifyColdStage(
          patientId: 'pat_resume_partial',
          seedVault: (v) {
            v.saveAnamnesis('age_confirmation', 'Confirmed');
            v.saveAnamnesis('gender', 'Female');
            v.saveAnamnesis('anamnesis_last_page', 3);
          },
          expectedScreen: AnamnesisScreen,
        );

        // c) M1 completed (offline!), Telemetry not done -> SmartWatchImportScreen (not Age Gate!)
        await verifyColdStage(
          patientId: 'pat_resume_m1',
          simulateOffline: true,
          seedVault: (v) {
            v.syncOnboardingStateFromServerStatus(
              const ClientCascadeStatusResponse(
                patientId: 'pat_resume_m1',
                deviceId: 'dev_pat_resume_m1',
                hasActiveCycle: true,
                activeCycleId: 'cycle_res_m1',
                hasPreparatoryAnamnesis: true,
              ),
              expectedPatientId: 'pat_resume_m1',
            );
          },
          expectedScreen: SmartWatchImportScreen,
        );

        // d) Telemetry done, Labs not done -> UploadAnalysisScreen
        await verifyColdStage(
          patientId: 'pat_resume_labs',
          simulateOffline: true,
          seedVault: (v) {
            v.syncOnboardingStateFromServerStatus(
              const ClientCascadeStatusResponse(
                patientId: 'pat_resume_labs',
                deviceId: 'dev_pat_resume_labs',
                hasActiveCycle: true,
                activeCycleId: 'cycle_res_labs',
                hasPreparatoryAnamnesis: true,
                hasPreparatoryEcg: true,
              ),
              expectedPatientId: 'pat_resume_labs',
            );
          },
          expectedScreen: UploadAnalysisScreen,
        );

        // e) Labs skipped, waiting for Primary Consilium -> AegisConsiliumScreen
        await verifyColdStage(
          patientId: 'pat_resume_consilium',
          simulateOffline: true,
          seedVault: (v) {
            v.syncOnboardingStateFromServerStatus(
              const ClientCascadeStatusResponse(
                patientId: 'pat_resume_consilium',
                deviceId: 'dev_pat_resume_consilium',
                hasActiveCycle: true,
                activeCycleId: 'cycle_res_cons',
                hasPreparatoryAnamnesis: true,
                hasPreparatoryEcg: true,
              ),
              expectedPatientId: 'pat_resume_consilium',
            );
            v.markOnboardingLabsDone(cycleId: 'cycle_res_cons', skipped: true);
          },
          expectedScreen: AegisConsiliumScreen,
        );

        // f) Expired session before Primary Consilium -> Auth screen (blocks Atlas/clinical screens)
        await verifyColdStage(
          patientId: 'pat_resume_expired_mid',
          authStatus: AuthSessionStatus.expired,
          simulateOffline: true,
          seedVault: (v) {
            v.syncOnboardingStateFromServerStatus(
              const ClientCascadeStatusResponse(
                patientId: 'pat_resume_expired_mid',
                deviceId: 'dev_pat_resume_expired_mid',
                hasActiveCycle: true,
                activeCycleId: 'cycle_res_exp',
                hasPreparatoryAnamnesis: true,
              ),
              expectedPatientId: 'pat_resume_expired_mid',
            );
          },
          expectedScreen: AegisDevicePairingModal,
        );

        // g) Offline expired session AFTER Primary Consilium completed -> cached AtlasScreen preserved
        await verifyColdStage(
          patientId: 'pat_resume_expired_done',
          authStatus: AuthSessionStatus.expired,
          simulateOffline: true,
          seedVault: (v) {
            v.recordClientReports(
              cycleId: 'cycle_res_done',
              expectedPatientId: 'pat_resume_expired_done',
              reports: _sampleReportsJson('cycle_res_done')
                  .map(ClientModelReportResponse.fromJson)
                  .toList(),
            );
          },
          expectedScreen: AtlasScreen,
        );
      },
    );

    testWidgets(
      '6. Patient A -> Logout -> Patient B preserves strict isolation without leaking onboarding stages or clinical data',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/auth/revoke') {
            return http.Response(
              json.encode({
                'status': 'revoked',
                'device_id': 'dev_iso_A',
                'revoked': true,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'patient_id': 'pat_save_01',
                'status': 'active',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/vitals/batch') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'total_received': 1,
                'recorded_count': 1,
                'deduplicated_count': 0,
                'items': [],
              }),
              201,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_iso_B',
                'device_id': 'dev_iso_B',
                'has_active_cycle': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final authManager = AuthSessionManager(
          apiClient: apiClient,
          storage: memoryAuthStorage,
        );
        final nowUtc = DateTime.now().toUtc();
        final sessionA = AuthSession(
          accessToken: _jwt(patientId: 'pat_iso_A', deviceId: 'dev_iso_A'),
          refreshToken: 'ref_iso_A',
          expiresIn: 7200,
          expiresAt: nowUtc.add(const Duration(hours: 2)),
          refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
          patientId: 'pat_iso_A',
          deviceId: 'dev_iso_A',
          scope: AegisScopes.standardDeviceScopes.join(' '),
        );
        await memoryAuthStorage.saveSession(sessionA);
        await authManager.initialize();

        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId('pat_iso_A');

        // Patient A completed M1 and Telemetry -> sits on UploadAnalysisScreen
        vault.saveAnamnesis('age_confirmation', 'Confirmed');
        vault.saveAnamnesis('age', '42');
        await vault.syncOnboardingStateFromServerStatus(
          const ClientCascadeStatusResponse(
            patientId: 'pat_iso_A',
            deviceId: 'dev_iso_A',
            hasActiveCycle: true,
            activeCycleId: 'cycle_iso_A',
            hasPreparatoryAnamnesis: true,
            hasPreparatoryEcg: true,
          ),
          expectedPatientId: 'pat_iso_A',
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage2Graph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            child: const MaterialApp(home: RootGateScreen()),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byType(UploadAnalysisScreen), findsOneWidget);

        // Logout Patient A -> Auth screen, Vault memory cleared
        await authManager.revokeSession();
        await tester.pumpAndSettle();

        expect(find.byType(AegisDevicePairingModal), findsOneWidget);
        expect(find.byType(UploadAnalysisScreen), findsNothing);
        expect(vault.isAnamnesisSynced, isFalse);
        expect(vault.getSystemContext('global')['age'], isNull);

        // Login Patient B -> fresh empty Patient B lands on Age Gate 18+, zero Patient A leakage
        final sessionB = AuthSession(
          accessToken: _jwt(patientId: 'pat_iso_B', deviceId: 'dev_iso_B'),
          refreshToken: 'ref_iso_B',
          expiresIn: 7200,
          expiresAt: nowUtc.add(const Duration(hours: 2)),
          refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
          patientId: 'pat_iso_B',
          deviceId: 'dev_iso_B',
          scope: AegisScopes.standardDeviceScopes.join(' '),
        );
        await memoryAuthStorage.saveSession(sessionB);
        await authManager.initialize();
        await tester.pumpAndSettle();

        expect(vault.activePatientId, equals('pat_iso_B'));
        expect(vault.isAnamnesisSynced, isFalse);
        expect(vault.isOnboardingTelemetryDoneForCycle('cycle_iso_A'), isFalse);
        expect(vault.getSystemContext('global')['age'], isNull);
        expect(find.byType(AnamnesisScreen), findsOneWidget);
        expect(find.text('Clinical & Age Clearance'), findsOneWidget);
        expect(find.byType(UploadAnalysisScreen), findsNothing);
        expect(find.byType(AtlasScreen), findsNothing);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '7. Double-tapping Card 16 FINISH dispatches strictly 1 M1 request; Google User A draft restores to exact card and disconnects cleanly for Google User B',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        // Part A: Double-tap FINISH in-flight guard sends strictly 1 POST /intake/anamnesis
        int m1Calls = 0;
        final m1Completer = Completer<void>();
        final mockFinishClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
            m1Calls++;
            await m1Completer.future;
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_double_tap_01',
                'status': 'processed',
                'intake_version': 1,
                'created_at_utc': '2026-11-17T08:00:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/anamnesis/draft' &&
              request.method == 'PUT') {
            return http.Response(
              json.encode({
                'exists': true,
                'draft_version': 1,
                'client_sequence': 1,
                'last_completed_card': 16,
                'is_finalized': false,
                'applied': true,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiFinish = AegisApiClient(client: mockFinishClient);
        final authFinish = AuthSessionManager(
          apiClient: apiFinish,
          storage: memoryAuthStorage,
        );
        final nowUtc = DateTime.now().toUtc();
        await memoryAuthStorage.saveSession(
          AuthSession(
            accessToken: _jwt(patientId: 'pat_dt_01', deviceId: 'dev_dt_01'),
            refreshToken: 'ref_dt_01',
            expiresIn: 7200,
            expiresAt: nowUtc.add(const Duration(hours: 2)),
            refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
            patientId: 'pat_dt_01',
            deviceId: 'dev_dt_01',
            scope: AegisScopes.standardDeviceScopes.join(' '),
          ),
        );
        await authFinish.initialize();

        final vaultFinish = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authFinish,
        );
        await vaultFinish.initFuture;
        _populateCards1To15(vaultFinish);
        vaultFinish.saveAnamnesis('medications_status', 'No');
        vaultFinish.saveAnamnesis('medications', 'No');
        vaultFinish.saveAnamnesis('anamnesis_last_page', 16);

        final queueFinish = VitalsSyncQueue(
          apiClient: apiFinish,
          authSessionManager: authFinish,
          enforcePatientIsolation: true,
        );
        await queueFinish.init();

        await tester.pumpWidget(
          _buildStage2Graph(
            vault: vaultFinish,
            authManager: authFinish,
            apiClient: apiFinish,
            syncQueue: queueFinish,
            child: const MaterialApp(
              home: AnamnesisScreen(initialPage: 16),
            ),
          ),
        );
        await tester.pumpAndSettle();

        final finishBtn = find.byKey(const Key('meds_finish_button'));
        expect(finishBtn, findsOneWidget);
        await tester.tap(finishBtn);
        await tester.pump();
        await tester.tap(finishBtn);
        await tester.pump();

        expect(m1Calls, 1);
        m1Completer.complete();
        await tester.pumpAndSettle();

        expect(m1Calls, 1);
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        await tester.pumpWidget(const SizedBox.shrink());
        queueFinish.dispose();
        vaultFinish.dispose();
        authFinish.dispose();
        apiFinish.close();

        // Part B: Google User A server draft card restoration -> Disconnect -> Google User B fresh Age Gate
        VaultService.resetWriteQueueForTesting();
        AuthSessionManager.resetActiveInstancesForTesting();
        final freshVaultStorage = InMemoryVaultStorage();
        final freshAuthStorage = InMemoryAuthTokenStorage();
        VaultStorageService.setStorageForTesting(freshVaultStorage);

        bool useUserB = false;
        mockGoogleAuth.onSignIn = () async =>
            useUserB ? 'google_id_token_user_b' : 'google_id_token_user_a';

        final mockSwitchClient = MockClient((request) async {
          if (request.url.path == '/api/v1/auth/google') {
            final pid = useUserB ? 'pat_g_user_b' : 'pat_g_user_a';
            final did = useUserB ? 'dev_g_user_b' : 'dev_g_user_a';
            return http.Response(
              json.encode({
                'access_token': _jwt(patientId: pid, deviceId: did),
                'refresh_token': 'ref_$pid',
                'token_type': 'Bearer',
                'expires_in': 3600,
                'expires_at': DateTime.now()
                    .toUtc()
                    .add(const Duration(hours: 1))
                    .toIso8601String(),
                'refresh_expires_at': DateTime.now()
                    .toUtc()
                    .add(const Duration(days: 7))
                    .toIso8601String(),
                'patient_id': pid,
                'device_id': did,
                'scope': AegisScopes.standardDeviceScopes.join(' '),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/auth/revoke') {
            return http.Response(
              json.encode({
                'status': 'revoked',
                'device_id': 'dev_g_user_a',
                'revoked': true,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'patient_id': 'pat_save_01',
                'status': 'active',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/vitals/batch') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_save_01',
                'total_received': 1,
                'recorded_count': 1,
                'deduplicated_count': 0,
                'items': [],
              }),
              201,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            final pid = useUserB ? 'pat_g_user_b' : 'pat_g_user_a';
            final did = useUserB ? 'dev_g_user_b' : 'dev_g_user_a';
            return http.Response(
              json.encode({
                'patient_id': pid,
                'device_id': did,
                'has_active_cycle': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/anamnesis/draft' &&
              request.method == 'GET') {
            if (!useUserB) {
              return http.Response(
                json.encode({
                  'exists': true,
                  'draft_version': 2,
                  'client_sequence': 3,
                  'last_completed_card': 2,
                  'payload_hash': 'hash_user_a_c2',
                  'answers': {
                    'age_confirmation': 'Confirmed',
                    'gender': 'Female',
                    'age': '29',
                    'height': '168',
                    'weight': '60',
                  },
                  'is_finalized': false,
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({'exists': false}),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiSwitch = AegisApiClient(client: mockSwitchClient);
        final authSwitch = AuthSessionManager(
          apiClient: apiSwitch,
          storage: freshAuthStorage,
        );
        await authSwitch.initialize();
        final vaultSwitch = VaultService(
          storage: freshVaultStorage,
          authSessionManager: authSwitch,
        );
        await vaultSwitch.initFuture;
        final queueSwitch = VitalsSyncQueue(
          apiClient: apiSwitch,
          authSessionManager: authSwitch,
          enforcePatientIsolation: true,
        );
        await queueSwitch.init();

        await tester.pumpWidget(
          _buildStage2Graph(
            vault: vaultSwitch,
            authManager: authSwitch,
            apiClient: apiSwitch,
            syncQueue: queueSwitch,
            child: const AegisApp(enableStartupSplash: false),
          ),
        );
        await tester.pumpAndSettle();

        // User A signs in -> server draft (last_completed_card=2) restores directly to Card 3 (Nicotine), skipping Age Gate
        await tester.tap(find.byKey(const Key('continue_with_google_button')));
        await tester.pumpAndSettle();

        expect(vaultSwitch.activePatientId, 'pat_g_user_a');
        expect(find.text('STEP 03 / 16 :: NICOTINE'), findsOneWidget);
        expect(find.text('Clinical & Age Clearance'), findsNothing);
        expect(vaultSwitch.getSystemContext('global')['gender'], 'Female');

        // User A disconnects -> returns to Sign In and User B signs in -> lands on Age Gate 18+ with zero User A data
        useUserB = true;
        await authSwitch.revokeSession();
        await tester.pumpAndSettle();

        expect(find.byType(AegisDevicePairingModal), findsOneWidget);
        await tester.tap(find.byKey(const Key('continue_with_google_button')));
        await tester.pumpAndSettle();

        expect(vaultSwitch.activePatientId, 'pat_g_user_b');
        expect(find.text('Clinical & Age Clearance'), findsOneWidget);
        expect(vaultSwitch.getSystemContext('global')['gender'], isNull);

        await tester.pumpWidget(const SizedBox.shrink());
        queueSwitch.dispose();
        vaultSwitch.dispose();
        authSwitch.dispose();
        apiSwitch.close();
      },
    );
  });
}
