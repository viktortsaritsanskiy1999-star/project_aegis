import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:aegis_health/screens/curator_chat_screen.dart';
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
import 'package:aegis_health/widgets/athena_welcome_hud.dart';
import 'package:aegis_health/widgets/clinical_system_hud.dart';

import 'support/managed_mock_backend.dart';

/// Real Frontend <-> Local FastAPI Backend HTTP Smoke-Test (Stage 1 Section 7).
///
/// Requires the temporary local mock FastAPI server running on `http://127.0.0.1:18081`
/// (backed by `Stage1DeterministicMockTransport` with ZERO live AI API calls).
/// Uses REAL TCP HTTP (`HttpOverrides.global = null`) and REAL `AegisApiClient`,
/// `AuthSessionManager`, `VaultService`, `RootGateScreen`, `AegisConsiliumScreen`,
/// `AtlasScreen`, `AthenaWelcomeHud`, `CuratorChatScreen`, and `ClinicalSystemHud`.
void main() {
  const String liveBaseUrl = 'http://127.0.0.1:18081';

  // Minimal valid 1x1 PNG for multipart Lab OCR upload over real HTTP
  final Uint8List tinyPng = Uint8List.fromList(const <int>[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D,
    0x49, 0x48, 0x44, 0x52, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
    0x08, 0x02, 0x00, 0x00, 0x00, 0x90, 0x77, 0x53, 0xDE, 0x00, 0x00, 0x00,
    0x0C, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0xF8, 0xFF, 0xFF, 0x3F,
    0x00, 0x05, 0xFE, 0x02, 0xFE, 0x41, 0x89, 0x18, 0xEB, 0x00, 0x00, 0x00,
    0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE, 0x42, 0x60, 0x82,
  ]);

  HttpOverrides? savedHttpOverrides;

  setUp(() {
    savedHttpOverrides = HttpOverrides.current;
    HttpOverrides.global = null; // Enable REAL localhost TCP HTTP inside flutter_test
    SharedPreferences.setMockInitialValues({});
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
    'Stage 1 Section 7: Real Flutter <-> Local FastAPI HTTP Smoke-Test (Pairing -> M1/Vitals/Labs -> Primary Consilium -> Manual OPEN -> Reveal -> AthenaWelcomeHud -> Real CuratorChatScreen -> Return -> ClinicalSystemHud)',
    (WidgetTester tester) async {
      final managedBackend = await tester.runAsync(
        () => ManagedMockBackend.ensureStarted(
          port: 18081,
          healthPath: '/__stage1_smoke__/stats',
          scriptRelativePath:
              'backend/tests/live_smoke_servers/stage1_live_local_server.py',
        ),
      );
      expect(managedBackend, isNotNull);
      addTearDown(() => managedBackend!.dispose());

      tester.view.physicalSize = const Size(412, 915);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(() {
        tester.view.resetPhysicalSize();
        tester.view.resetDevicePixelRatio();
      });

      final memoryVaultStorage = InMemoryVaultStorage();
      final memoryAuthStorage = InMemoryAuthTokenStorage();
      VaultStorageService.setStorageForTesting(memoryVaultStorage);

      final realHttpClient = http.Client();
      addTearDown(realHttpClient.close);
      late AuthSessionManager authManager;
      final apiClient = AegisApiClient(
        baseUrl: liveBaseUrl,
        client: realHttpClient,
        tokenProvider: () => authManager.getValidAccessToken(),
      );
      authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: memoryAuthStorage,
      );
      await tester.runAsync(() => authManager.initialize());

      // 1. Real Device Pairing over localhost TCP HTTP
      await tester.runAsync(
        () => authManager.pairDevice(
          DevicePairRequest(
            pairingCode: '918273',
            deviceName: 'Flutter S24+ Live Smoke',
            platform: 'android',
          ),
        ),
      );
      expect(authManager.isAuthenticated, isTrue);
      expect(authManager.lastKnownPatientId, equals('patient_live_smoke_001'));

      final vault = VaultService(
        storage: memoryVaultStorage,
        authSessionManager: authManager,
      );
      await tester.runAsync(() async {
        await vault.initFuture;
        await vault.setActivePatientId('patient_live_smoke_001');
      });

      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      await tester.runAsync(() => syncQueue.init());

      // 2. Submit real M1 Anamnesis + Baseline Vitals + Labs OCR over real HTTP to FastAPI!
      late String cycleId;
      await tester.runAsync(() async {
        final token = await authManager.getValidAccessToken();
        final m1 = await apiClient.submitAnamnesisIntake(
          AnamnesisIntakeRequest(
            answers: AnamnesisQuestionnaireAnswers.fromMap(
              const <String, dynamic>{
                'age_confirmation': 'Confirmed',
                'gender': 'Male',
                'age': 38,
                'height': 180,
                'weight': 82,
                'weight_change_status': 'Stable',
                'nicotine_status': 'Never smoked',
                'alcohol_status': 'Rarely',
                'spec_factors': 'None',
                'sleep_quality': 'Fair',
                'diet_types': 'Balanced',
                'diet_habits': '3 regular meals',
                'gi_signals': 'None',
                'work_type': 'Sedentary office work',
                'chronic_diseases': 'None',
                'recent_illness': 'None',
                'critical_infections': 'None',
                'heredity_risks': 'Father hypertension',
                'medications': 'None',
              },
            ),
          ),
          idempotencyKey: 'live_smoke_m1_001',
          accessToken: token,
        );
        cycleId = m1.cycleId;

        final vitResp = await realHttpClient.post(
          Uri.parse('$liveBaseUrl/api/v1/vitals/batch'),
          headers: <String, String>{
            'Authorization': 'Bearer $token',
            'Content-Type': 'application/json',
          },
          body: json.encode(<String, dynamic>{
            'cycle_id': cycleId,
            'measurements': <Map<String, dynamic>>[
              <String, dynamic>{
                'measured_at': DateTime.now().toUtc().toIso8601String(),
                'pulse': 72,
                'systolic': 132,
                'diastolic': 84,
                'spo2': 98,
                'source': 'watch_sensor',
                'phase': 'standard',
              },
            ],
          }),
        );
        expect(vitResp.statusCode, anyOf(200, 201));

        final labsReq = http.MultipartRequest(
          'POST',
          Uri.parse('$liveBaseUrl/api/v1/client/cascade/intake/labs'),
        );
        labsReq.headers['Authorization'] = 'Bearer $token';
        labsReq.headers['Idempotency-Key'] = 'live_smoke_labs_001';
        labsReq.fields['sample_date'] =
            DateTime.now().toUtc().toIso8601String().substring(0, 10);
        labsReq.files.add(
          http.MultipartFile.fromBytes(
            'files',
            tinyPng,
            filename: 'live_smoke_labs.png',
          ),
        );
        final labsStreamed = await realHttpClient.send(labsReq);
        final labsBody = await labsStreamed.stream.bytesToString();
        expect(labsStreamed.statusCode, equals(200), reason: labsBody);

        final preStatus = await apiClient.getCascadeStatus(accessToken: token);
        expect(preStatus.isConsiliumReady, isTrue);
        expect(preStatus.consiliumMissingRequirements, isEmpty);

        // Mark local onboarding steps synced so RootGateScreen lands directly on AegisConsiliumScreen
        await vault.syncOnboardingStateFromServerStatus(
          preStatus,
          expectedPatientId: 'patient_live_smoke_001',
        );
        await vault.markOnboardingTelemetryDone(cycleId: cycleId);
        await vault.markOnboardingLabsDone(cycleId: cycleId);
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: 'patient_live_smoke_001',
          idempotencyKey: 'run_primary_$cycleId',
        );
      });

      // 3. Mount real RootGateScreen -> AegisConsiliumScreen calls REAL local FastAPI /run-primary!
      final timeService = TimeService();
      final vitalsMonitor = VitalsMonitorService(timeService, vault);

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<VitalsMonitorService>.value(
              value: vitalsMonitor,
            ),
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
            ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
            ChangeNotifierProvider<HealthDataProvider>(
              create: (_) => HealthDataProvider(
                vaultService: vault,
                vitalsMonitorService: vitalsMonitor,
                syncQueue: syncQueue,
              ),
            ),
            Provider<AthenaTriggerService>(
              create: (_) => AthenaTriggerService(),
            ),
          ],
          child: const MaterialApp(
            debugShowCheckedModeBanner: false,
            home: RootGateScreen(),
          ),
        ),
      );

      // Pump real async HTTP round-trips until AegisConsiliumScreen reaches CONSENSUS REACHED
      for (int i = 0; i < 80; i++) {
        await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 100)),
        );
        await tester.pump(const Duration(milliseconds: 150));
        if (find.byKey(const Key('goto_atlas_btn')).evaluate().isNotEmpty) {
          break;
        }
      }

      // 4. Verify manual CONSENSUS REACHED gate (zero auto-transition to AtlasScreen)
      expect(find.byType(AegisConsiliumScreen), findsOneWidget);
      expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
      expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);
      expect(find.byType(AtlasScreen), findsNothing);

      // Trigger real backend worker POST_PRIMARY_INIT so Athena greeting & Week 1 thread exist in SQLite!
      await tester.runAsync(() async {
        final drainClient = http.Client();
        try {
          final drainResp = await drainClient
              .post(Uri.parse('$liveBaseUrl/__stage1_smoke__/drain_worker'))
              .timeout(const Duration(seconds: 20));
          expect(drainResp.statusCode, equals(200));
        } finally {
          drainClient.close();
        }
      });

      // 5. Manual tap on OPEN HEALTH DASHBOARD -> Reveal + 1500ms Pause + AthenaWelcomeHud
      await tester.tap(find.byKey(const Key('goto_atlas_btn')));
      for (int i = 0; i < 28; i++) {
        await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 25)),
        );
        await tester.pump(const Duration(milliseconds: 200));
      }

      expect(find.byType(AtlasScreen), findsOneWidget);
      expect(find.byType(AthenaWelcomeHud), findsOneWidget);
      expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
      expect(find.text('Clinical Map Active'), findsOneWidget);
      expect(find.text('MEET ATHENA'), findsOneWidget);
      expect(vault.hasSeenAthenaBriefing, isFalse);

      // 6. Tap MEET ATHENA -> opens REAL CuratorChatScreen loading real server greeting from FastAPI!
      await tester.tap(find.byKey(const Key('athena_welcome_meet_btn')));
      for (int i = 0; i < 12; i++) {
        await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 40)),
        );
        await tester.pump(const Duration(milliseconds: 150));
      }

      expect(find.byType(CuratorChatScreen), findsOneWidget);
      expect(find.textContaining('ATHENA'), findsWidgets);
      expect(
        find.textContaining(RegExp(r'Athena|energy levels')),
        findsWidgets,
      );
      expect(vault.hasSeenAthenaBriefing, isTrue);

      // 7. Return from CuratorChatScreen to AtlasScreen -> no repeat HUD -> open Cardiovascular C4-G.3 Clinical HUD!
      Navigator.of(tester.element(find.byType(CuratorChatScreen))).pop();
      for (int i = 0; i < 12; i++) {
        await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 30)),
        );
        await tester.pump(const Duration(milliseconds: 150));
      }

      expect(find.byType(AtlasScreen), findsOneWidget);
      expect(find.byType(AthenaWelcomeHud), findsNothing);
      expect(find.text('ATHENA'), findsOneWidget);

      // Open Cardiovascular ClinicalSystemHud populated from real FastAPI GET /reports/client!
      await tester.tap(find.text('CARDIOVASCULAR'));
      for (int i = 0; i < 12; i++) {
        await tester.pump(const Duration(milliseconds: 100));
      }

      expect(find.byType(ClinicalSystemHud), findsOneWidget);
      expect(find.textContaining('ATTENTION'), findsWidgets);
      expect(
        find.textContaining('INITIAL synthetic Neon clinical synthesis for cvs'),
        findsOneWidget,
      );

      // 8. Verify ZERO live AI network calls occurred on the FastAPI Backend!
      await tester.runAsync(() async {
        final statsClient = http.Client();
        try {
          final statsResp = await statsClient
              .get(Uri.parse('$liveBaseUrl/__stage1_smoke__/stats'))
              .timeout(const Duration(seconds: 10));
          expect(statsResp.statusCode, equals(200));
          final stats = json.decode(statsResp.body) as Map<String, dynamic>;
          expect(stats['live_network_attempts'], equals(0));
          expect((stats['total_mock_ai_invocations'] as int) >= 13, isTrue);
        } finally {
          statsClient.close();
        }
      });

      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump(const Duration(seconds: 2));
      syncQueue.dispose();
      vault.dispose();
      authManager.dispose();
      apiClient.close();
      realHttpClient.close();
    },
  );
}
