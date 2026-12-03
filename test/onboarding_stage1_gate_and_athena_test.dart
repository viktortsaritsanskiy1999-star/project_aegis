import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/widgets/athena_welcome_hud.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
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

String _buildTestJwt({
  required String patientId,
  required String deviceId,
  String scope = 'cascade:intake cascade:run cycle:read reports:read',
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
        'exp': DateTime.now().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/ 1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

ClientModelReportResponse _sampleOverallReport({
  required String cycleId,
  String summary = 'Primary clinical synthesis verified and complete.',
}) {
  return ClientModelReportResponse.fromJson({
    'report_id': 'rep_${cycleId}_overall',
    'cycle_id': cycleId,
    'model': 'gemini-3.1-pro-preview',
    'report_type': 'user_overall_report',
    'privacy_level': 'client_facing',
    'version': 1,
    'content': {
      'title': 'Integral Consilium Report',
      'summary': summary,
      'report_date': '2026-11-16',
      'highlights': ['Baseline verified.'],
    },
    'created_at': '2026-11-16T08:00:00Z',
  });
}

Widget _buildStage1TestApp({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  required VitalsSyncQueue syncQueue,
  required Widget home,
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
    child: MaterialApp(home: home),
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

  group('Stage 1 Onboarding Gate & Athena Guard', () {
    testWidgets(
      '1. New user without M1 does NOT open AtlasScreen',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final mockClient = MockClient((_) async => http.Response('{}', 200));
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
          _buildStage1TestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            home: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byType(AtlasScreen), findsNothing);
        expect(find.byType(AnamnesisScreen), findsNothing);
        expect(find.text('Sign In to AEGIS'), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. User after M1 intake (isAnamnesisSynced & flash_general_shelf updated) without Primary Consilium does NOT open AtlasScreen',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final mockClient = MockClient((request) async {
          if (request.url.path.contains('/api/v1/client/cascade/intake/anamnesis')) {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_m1_only',
                'intake_version': 1,
                'status': 'processed',
                'created_at_utc': '2026-11-16T08:00:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.contains('/api/v1/client/cascade/status')) {
            return http.Response(
              json.encode({
                'patient_id': 'pat_m1_only',
                'device_id': 'dev_m1_only',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_m1_only',
                'has_preparatory_anamnesis': true,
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
        final sessionM1 = AuthSession(
          accessToken: _buildTestJwt(
            patientId: 'pat_m1_only',
            deviceId: 'dev_m1_only',
            scope: 'cascade:intake cycle:read',
          ),
          refreshToken: 'ref_m1_only',
          expiresIn: 7200,
          expiresAt: nowUtc.add(const Duration(hours: 2)),
          refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
          patientId: 'pat_m1_only',
          deviceId: 'dev_m1_only',
          scope: 'cascade:intake cycle:read',
        );
        await memoryAuthStorage.saveSession(sessionM1);
        await authManager.initialize();

        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId('pat_m1_only');
        vault.saveAnamnesis('age_confirmation', 'Confirmed');
        vault.saveAnamnesis('gender', 'Male');
        vault.saveAnamnesis('age', '34');
        vault.saveAnamnesis('height', '180');
        vault.saveAnamnesis('weight', '78');
        vault.saveAnamnesis('nicotine_status', 'Active');
        vault.saveAnamnesis('nicotine_years', '1-5 years');
        vault.saveAnamnesis('nicotine_freq', 'Daily');
        vault.saveAnamnesis('alcohol_status', 'Frequently');
        vault.saveAnamnesis('alcohol_type', 'Wine');
        vault.saveAnamnesis('spec_factors', 'Coffee');
        vault.saveAnamnesis('sleep_quality', 'Schedule off');
        vault.saveAnamnesis('diet_types', 'Balanced');
        vault.saveAnamnesis('diet_habits', 'Regular');
        vault.saveAnamnesis('gi_signals', 'Heartburn');
        vault.saveAnamnesis('work_type', 'Sedentary');
        vault.saveAnamnesis('work_schedule', '5/2');
        vault.saveAnamnesis('sport_level', 'Light');
        vault.saveAnamnesis('chronic_diseases', 'None');
        vault.saveAnamnesis('recent_illness', 'ARVI');
        vault.saveAnamnesis('critical_infections', 'No chronic infections (Negative)');
        vault.saveAnamnesis('heredity_risks', 'Nothing serious');
        vault.saveAnamnesis('medications', 'Vitamins');

        final syncResult = await vault.syncAnamnesisToServer(apiClient: apiClient);
        expect(syncResult.isSuccess, isTrue);
        expect(vault.isAnamnesisSynced, isTrue);
        expect(
          vault.getSystemContext('core_cascade')['flash_general_shelf'],
          contains('Anamnesis processed by server'),
        );
        expect(vault.isConsiliumCompleted, isFalse);

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage1TestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            home: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byType(AtlasScreen), findsNothing);
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '3. Placeholder Waiting for Gemini Pro output does NOT open Meet Athena on AtlasScreen',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final mockClient = MockClient((_) async => http.Response('{}', 200));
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

        expect(
          vault.lastProGeneralOutput,
          equals('Waiting for Gemini Pro output...'),
        );
        expect(vault.isConsiliumCompleted, isFalse);
        expect(vault.getSystemContext('global')['athena_welcomed'], isNot(true));

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage1TestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            home: const AtlasScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byType(AthenaWelcomeHud), findsNothing);
        expect(find.text('MEET ATHENA'), findsNothing);
        expect(vault.hasSeenAthenaBriefing, isFalse);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4. Confirmed Primary Consilium opens AtlasScreen and shows Meet Athena ONCE',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final mockClient = MockClient((request) async {
          if (request.url.path.contains('/api/v1/client/cascade/status')) {
            return http.Response(
              json.encode({
                'patient_id': 'pat_done_01',
                'device_id': 'dev_done_01',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_done_01',
                'has_preparatory_anamnesis': true,
                'is_primary_consilium_completed': true,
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
        final sessionDone = AuthSession(
          accessToken: _buildTestJwt(
            patientId: 'pat_done_01',
            deviceId: 'dev_done_01',
            scope: 'cycle:read reports:read',
          ),
          refreshToken: 'ref_done_01',
          expiresIn: 7200,
          expiresAt: nowUtc.add(const Duration(hours: 2)),
          refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
          patientId: 'pat_done_01',
          deviceId: 'dev_done_01',
          scope: 'cycle:read reports:read',
        );
        await memoryAuthStorage.saveSession(sessionDone);
        await authManager.initialize();

        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId('pat_done_01');
        await vault.recordClientReports(
          cycleId: 'cycle_done_01',
          expectedPatientId: 'pat_done_01',
          reports: [_sampleOverallReport(cycleId: 'cycle_done_01')],
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage1TestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            home: const RootGateScreen(),
          ),
        );
        for (int i = 0; i < 22; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.byType(AthenaWelcomeHud), findsOneWidget);
        expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);
        // C4-G.4: Briefing is mandatory and NOT marked seen until user taps MEET ATHENA
        expect(vault.hasSeenAthenaBriefing, isFalse);

        // Outside tap must NOT dismiss AthenaWelcomeHud
        await tester.tapAt(const Offset(20, 20));
        await tester.pump(const Duration(milliseconds: 200));
        expect(find.byType(AthenaWelcomeHud), findsOneWidget);

        // Tap MEET ATHENA -> launches CuratorChatScreen and persists hasSeenAthenaBriefing == true
        await tester.tap(find.byKey(const Key('athena_welcome_meet_btn')));
        for (int i = 0; i < 8; i++) {
          await tester.pump(const Duration(milliseconds: 100));
        }
        expect(find.byType(CuratorChatScreen), findsOneWidget);
        expect(vault.hasSeenAthenaBriefing, isTrue);

        // Re-mounting RootGateScreen opens AtlasScreen cleanly WITHOUT re-showing AthenaWelcomeHud
        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pumpWidget(
          _buildStage1TestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            home: const RootGateScreen(),
          ),
        );
        for (int i = 0; i < 15; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.byType(AthenaWelcomeHud), findsNothing);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '5. Authenticated user with server-completed Consilium recovers reports via RootGateScreen status check',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final mockClient = MockClient((request) async {
          if (request.url.path.contains('/api/v1/client/cascade/status')) {
            return http.Response(
              json.encode({
                'patient_id': 'pat_srv_01',
                'device_id': 'dev_srv_01',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_srv_01',
                'has_preparatory_anamnesis': true,
                'is_primary_consilium_completed': true,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.contains('/api/v1/reports/client')) {
            return http.Response(
              json.encode([
                _sampleOverallReport(cycleId: 'cycle_srv_01').toJson(),
              ]),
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
        final sessionSrv = AuthSession(
          accessToken: _buildTestJwt(
            patientId: 'pat_srv_01',
            deviceId: 'dev_srv_01',
            scope: 'cycle:read reports:read',
          ),
          refreshToken: 'ref_srv_01',
          expiresIn: 7200,
          expiresAt: nowUtc.add(const Duration(hours: 2)),
          refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
          patientId: 'pat_srv_01',
          deviceId: 'dev_srv_01',
          scope: 'cycle:read reports:read',
        );
        await memoryAuthStorage.saveSession(sessionSrv);
        await authManager.initialize();

        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId('pat_srv_01');
        expect(vault.isConsiliumCompleted, isFalse);

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage1TestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            home: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(vault.isConsiliumCompleted, isTrue);
        expect(find.byType(AtlasScreen), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '6. Neo Reassessment (needsNeoWelcome == true) clears flag cleanly for already-briefed patient without duplicate AthenaWelcomeHud',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final mockClient = MockClient((_) async => http.Response('{}', 200));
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
        await vault.markAthenaBriefingSeen();
        vault.setNeedsNeoWelcome(true);
        expect(vault.needsNeoWelcome, isTrue);

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildStage1TestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            home: const AtlasScreen(),
          ),
        );
        for (int i = 0; i < 15; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.byType(AthenaWelcomeHud), findsNothing);
        expect(vault.needsNeoWelcome, isFalse);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
