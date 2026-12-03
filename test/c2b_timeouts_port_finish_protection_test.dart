// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/main.dart' show RootGateScreen;
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/api/vitals_api_models.dart';
import 'package:aegis_health/services/athena_trigger_service.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/anamnesis_obsidian_ui.dart';

const String _testScopes =
    'vitals:read vitals:write cycle:read cascade:intake cascade:run reports:read chat:read chat:write';

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c2b_01',
}) {
  final headerJson = json.encode({'alg': 'HS256', 'typ': 'JWT'});
  final payloadJson = json.encode({
    'sub': patientId,
    'patient_id': patientId,
    'did': deviceId,
    'scope': _testScopes,
    'type': 'access',
  });
  final h = base64Url.encode(utf8.encode(headerJson)).replaceAll('=', '');
  final p = base64Url.encode(utf8.encode(payloadJson)).replaceAll('=', '');
  const s = 'c2lnbmF0dXJlX2MyYl90ZXN0';
  return '$h.$p.$s';
}

AuthSession _buildAuthSession({
  required String patientId,
  String deviceId = 'dev_c2b_01',
}) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId, deviceId: deviceId),
    expiresIn: 1800,
    expiresAt: now.add(const Duration(minutes: 30)),
    refreshToken: 'refresh_$patientId',
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope: _testScopes,
  );
}

AnamnesisQuestionnaireAnswers _buildSampleAnswers() {
  return const AnamnesisQuestionnaireAnswers(
    ageConfirmation: 'Confirmed',
    gender: 'Male',
    age: 35,
    height: 180,
    weight: 78,
    nicotineStatus: 'Never',
    alcoholStatus: 'Never',
    specFactors: 'None',
    sleepQuality: 'Normal',
    dietTypes: 'Balanced',
    dietHabits: 'Regular',
    giSignals: 'None',
    workType: 'Office',
    workSchedule: '5/2',
    sportLevel: 'Moderate',
    chronicDiseases: 'None',
    recentIllness: 'None',
    criticalInfections: 'No chronic infections (Negative)',
    heredityRisks: 'Nothing serious',
    medications: 'No',
  );
}

void _seedAll17CardsForFinish(VaultService vault) {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  vault.saveAnamnesis('gender', 'Male');
  vault.saveAnamnesis('age', '35');
  vault.saveAnamnesis('height', '180');
  vault.saveAnamnesis('weight', '78');
  vault.saveAnamnesis('nicotine_status', 'Never');
  vault.saveAnamnesis('alcohol_status', 'Never');
  vault.saveAnamnesis('spec_factors', 'None');
  vault.saveAnamnesis('sleep_quality', 'Normal');
  vault.saveAnamnesis('diet_types', 'Balanced');
  vault.saveAnamnesis('diet_habits', 'Regular');
  vault.saveAnamnesis('gi_signals', 'None');
  vault.saveAnamnesis('work_type', 'Office');
  vault.saveAnamnesis('work_schedule', '5/2');
  vault.saveAnamnesis('sport_level', 'Moderate');
  vault.saveAnamnesis('chronic_diseases', 'None');
  vault.saveAnamnesis('recent_illness', 'None');
  vault.saveAnamnesis('critical_infections', 'No chronic infections (Negative)');
  vault.saveAnamnesis('heredity_risks', 'Nothing serious');
  vault.saveAnamnesis('medications_status', 'No');
  vault.saveAnamnesis('medications', 'No');
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;

  setUp(() {
    SharedPreferences.resetStatic();
    SharedPreferences.setMockInitialValues({});
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
    vaultStorage = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(vaultStorage);
  });

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('C2-B Part 1 & 2: AegisApiClient Timeout Profiles & Debug Port 8080', () {
    test('Default role-based timeouts (15s CRUD / 90s M1 & Chat / 120s ECG / 180s OCR & Consilium) and legacy priority', () {
      final defaultClient = AegisApiClient(
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      expect(defaultClient.timeout, equals(const Duration(seconds: 15)));
      expect(defaultClient.crudTimeout, equals(const Duration(seconds: 15)));
      expect(defaultClient.m1Timeout, equals(const Duration(seconds: 90)));
      expect(defaultClient.chatTimeout, equals(const Duration(seconds: 90)));
      expect(defaultClient.ecgTimeout, equals(const Duration(seconds: 120)));
      expect(defaultClient.ocrTimeout, equals(const Duration(seconds: 180)));
      expect(defaultClient.consiliumTimeout, equals(const Duration(seconds: 180)));

      // Short constructor `timeout` overrides ALL default operation profiles when no specific override is given
      final shortClient = AegisApiClient(
        timeout: const Duration(milliseconds: 100),
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      expect(shortClient.timeout, equals(const Duration(milliseconds: 100)));
      expect(shortClient.crudTimeout, equals(const Duration(milliseconds: 100)));
      expect(shortClient.m1Timeout, equals(const Duration(milliseconds: 100)));
      expect(shortClient.chatTimeout, equals(const Duration(milliseconds: 100)));
      expect(shortClient.ecgTimeout, equals(const Duration(milliseconds: 100)));
      expect(shortClient.ocrTimeout, equals(const Duration(milliseconds: 100)));
      expect(shortClient.consiliumTimeout, equals(const Duration(milliseconds: 100)));

      // Explicit operation-specific timeout takes precedence over constructor `timeout`
      final mixedClient = AegisApiClient(
        timeout: const Duration(milliseconds: 100),
        chatTimeout: const Duration(milliseconds: 250),
        ocrTimeout: const Duration(milliseconds: 350),
        ecgTimeout: const Duration(milliseconds: 300),
        consiliumTimeout: const Duration(milliseconds: 400),
        m1Timeout: const Duration(milliseconds: 220),
        crudTimeout: const Duration(milliseconds: 80),
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      expect(mixedClient.crudTimeout, equals(const Duration(milliseconds: 80)));
      expect(mixedClient.timeout, equals(const Duration(milliseconds: 80)));
      expect(mixedClient.m1Timeout, equals(const Duration(milliseconds: 220)));
      expect(mixedClient.chatTimeout, equals(const Duration(milliseconds: 250)));
      expect(mixedClient.ecgTimeout, equals(const Duration(milliseconds: 300)));
      expect(mixedClient.ocrTimeout, equals(const Duration(milliseconds: 350)));
      expect(mixedClient.consiliumTimeout, equals(const Duration(milliseconds: 400)));
    });

    test('Short constructor `timeout` is enforced at runtime across Chat, OCR, ECG, M1, Consilium, and CRUD without waiting 90-180s', () async {
      final hangingMock = MockClient((_) => Completer<http.Response>().future);
      final client = AegisApiClient(
        timeout: const Duration(milliseconds: 50),
        client: hangingMock,
      );

      final sw = Stopwatch()..start();

      await expectLater(
        () => client.getCascadeStatus(),
        throwsA(isA<AegisTimeoutException>()),
      );
      await expectLater(
        () => client.submitAnamnesisIntake(
          AnamnesisIntakeRequest(answers: _buildSampleAnswers()),
        ),
        throwsA(isA<AegisTimeoutException>()),
      );
      await expectLater(
        () => client.sendAthenaMessage(
          AthenaChatRequest.createTurn(message: 'Hello'),
        ),
        throwsA(isA<AegisTimeoutException>()),
      );
      await expectLater(
        () => client.uploadEcgDocument(
          file: EcgUploadFileItem(
            filename: 'ecg.jpg',
            bytes: Uint8List.fromList([0xFF, 0xD8, 0xFF, 0xE0, 1, 2, 3]),
          ),
        ),
        throwsA(isA<AegisTimeoutException>()),
      );
      await expectLater(
        () => client.uploadLabDocuments(
          files: [
            LabUploadFileItem(
              filename: 'lab.jpg',
              bytes: Uint8List.fromList([0xFF, 0xD8, 0xFF, 0xE0, 1, 2, 3]),
            ),
          ],
        ),
        throwsA(isA<AegisTimeoutException>()),
      );
      await expectLater(
        () => client.runPrimaryConsilium(idempotencyKey: 'k1'),
        throwsA(isA<AegisTimeoutException>()),
      );
      await expectLater(
        () => client.runWeeklyConsilium(idempotencyKey: 'k2'),
        throwsA(isA<AegisTimeoutException>()),
      );

      sw.stop();
      // 7 calls at 50ms each must complete well under 3 seconds (never 90-180s)
      expect(sw.elapsedMilliseconds, lessThan(3000));
    });

    test('Explicit operation-specific timeout wins over constructor `timeout` in live HTTP dispatch', () async {
      final client = AegisApiClient(
        timeout: const Duration(milliseconds: 30),
        consiliumTimeout: const Duration(milliseconds: 250),
        chatTimeout: const Duration(milliseconds: 250),
        client: MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/run-primary') {
            await Future<void>.delayed(const Duration(milliseconds: 90));
            return http.Response(
              json.encode({
                'cycle_id': 'c1',
                'mode': 'initial',
                'report_date': '2026-11-18',
                'overall_report': {
                  'report_id': 'rep_1',
                  'cycle_id': 'c1',
                  'report_type': 'user_overall_report',
                  'agent_name': 'Chief',
                  'privacy_level': 'client_facing',
                  'version': 1,
                  'content': {'summary': 'OK', 'metrics': {}},
                  'created_at': '2026-11-18T12:00:00Z',
                },
                'system_reports': {},
                'vitals_thresholds': {
                  'min_pessimum_bpm': 45,
                  'max_pessimum_bpm': 115,
                  'max_spike_delta_bpm': 25,
                },
              }),
              200,
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena') {
            await Future<void>.delayed(const Duration(milliseconds: 90));
            return http.Response(
              json.encode({
                'reply': 'Hi!',
                'cycle_id': 'c1',
                'clinical_status': 'NORMAL',
                'emergency_trigger': false,
              }),
              200,
            );
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            await Future<void>.delayed(const Duration(milliseconds: 90));
            return http.Response('{}', 200);
          }
          return http.Response('Not Found', 404);
        }),
      );

      // Consilium & Chat wait 90ms and SUCCEED (ignoring 30ms generic constructor timeout)
      final consiliumResp = await client.runPrimaryConsilium(idempotencyKey: 'k_p');
      expect(consiliumResp.cycleId, equals('c1'));

      final chatResp = await client.sendAthenaMessage(
        AthenaChatRequest.createTurn(message: 'Ping'),
      );
      expect(chatResp.reply, equals('Hi!'));

      // Standard CRUD call uses constructor timeout (30ms) and times out at 90ms server delay
      await expectLater(
        () => client.getCascadeStatus(),
        throwsA(isA<AegisTimeoutException>()),
      );
    });

    test('Debug baseUrl resolves to port 8080 for emulator, localhost, and Samsung adb reverse override', () {
      // Localhost (desktop / iOS / Flutter test)
      expect(
        AegisApiClient.resolveDefaultBaseUrl(
          configuredOverride: '',
          isRelease: false,
          isAndroidOverride: false,
        ),
        equals('http://127.0.0.1:8080'),
      );

      // Android Emulator loopback
      expect(
        AegisApiClient.resolveDefaultBaseUrl(
          configuredOverride: '',
          isRelease: false,
          isAndroidOverride: true,
        ),
        equals('http://10.0.2.2:8080'),
      );

      // Physical Samsung via `adb reverse tcp:8080 tcp:8080` + `--dart-define=AEGIS_API_BASE_URL=http://127.0.0.1:8080`
      expect(
        AegisApiClient.resolveDefaultBaseUrl(
          configuredOverride: 'http://127.0.0.1:8080',
          isRelease: false,
          isAndroidOverride: true,
        ),
        equals('http://127.0.0.1:8080'),
      );

      // Release enforces HTTPS fail-closed
      expect(
        () => AegisApiClient.resolveDefaultBaseUrl(
          configuredOverride: 'http://127.0.0.1:8080',
          isRelease: true,
          isAndroidOverride: true,
        ),
        throwsA(isA<AegisConfigurationException>()),
      );
      expect(
        AegisApiClient.resolveDefaultBaseUrl(
          configuredOverride: 'https://aegis.local:8443',
          isRelease: true,
          isAndroidOverride: true,
        ),
        equals('https://aegis.local:8443'),
      );
    });
  });

  group('C2-B Part 3 & 4: Card 16 FINISH Full Protection & M1 Recovery', () {
    Future<({
      VaultService vault,
      AuthSessionManager authManager,
      AegisApiClient apiClient,
    })> createHarness(http.Client mockHttpClient, {Duration? timeout}) async {
      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8080',
        timeout: timeout,
        client: mockHttpClient,
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_c2b'),
        status: AuthSessionStatus.authenticated,
      );
      final vault = VaultService(
        storage: vaultStorage,
        authSessionManager: authManager,
      );
      await vault.initFuture;
      await vault.setActivePatientId('patient_c2b');
      _seedAll17CardsForFinish(vault);
      await vault.flushPendingWrites(patientId: 'patient_c2b');
      return (vault: vault, authManager: authManager, apiClient: apiClient);
    }

    testWidgets('10 rapid FINISH taps -> spinner shown, button disabled, 1 M1 request, 1 navigation', (tester) async {
      tester.view.physicalSize = const Size(1080, 2400);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(() => tester.view.resetPhysicalSize());

      int intakeCalls = 0;
      final intakeCompleter = Completer<http.Response>();

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response(
            json.encode({
              'applied': true,
              'draft_version': 2,
              'client_sequence': 1,
              'last_completed_card': 16,
              'payload_hash': 'hash_16',
              'is_finalized': false,
              'answers': {},
            }),
            200,
          );
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          return await intakeCompleter.future;
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient);
      int onM1CompletedCalls = 0;

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: h.vault),
            ChangeNotifierProvider<AuthSessionManager>.value(value: h.authManager),
            Provider<AegisApiClient>.value(value: h.apiClient),
          ],
          child: MaterialApp(
            home: AnamnesisScreen(
              initialPage: 16,
              onM1Completed: () => onM1CompletedCalls++,
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // 1st tap starts M1 submission
      await tester.tap(find.byKey(const Key('meds_finish_button')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 50));

      // Loading indicator is visible and button is physically disabled
      expect(find.byKey(const Key('meds_finish_loading_indicator')), findsOneWidget);
      final btnDuringSubmit = tester.widget<AnamnesisObsidianActionButton>(
        find.byType(AnamnesisObsidianActionButton),
      );
      expect(btnDuringSubmit.enabled, isFalse);
      expect(btnDuringSubmit.isLoading, isTrue);
      expect(btnDuringSubmit.onPressed, isNull);
      final tapTargetDuringSubmit = tester.widget<GestureDetector>(
        find.byKey(const Key('meds_finish_button')),
      );
      expect(tapTargetDuringSubmit.onTap, isNull);

      // 9 additional rapid taps -> total 10 rapid taps
      for (int i = 0; i < 9; i++) {
        await tester.tap(find.byKey(const Key('meds_finish_button')));
        await tester.pump(const Duration(milliseconds: 10));
      }
      expect(intakeCalls, equals(1));

      // Complete M1 intake response
      intakeCompleter.complete(
        http.Response(
          json.encode({
            'cycle_id': 'cycle_c2b_01',
            'status': 'processed',
            'intake_version': 1,
            'created_at_utc': '2026-11-18T12:00:00Z',
            'privacy_notice': 'Blind mode',
          }),
          200,
        ),
      );
      await tester.pumpAndSettle();

      expect(intakeCalls, equals(1));
      expect(onM1CompletedCalls, equals(1));
      expect(find.byType(SmartWatchImportScreen), findsOneWidget);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    testWidgets('Header Back arrow & Android system Back (PopScope) are disabled during submit and restored on failure', (tester) async {
      tester.view.physicalSize = const Size(1080, 2400);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(() => tester.view.resetPhysicalSize());

      final intakeCompleter = Completer<http.Response>();
      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          return await intakeCompleter.future;
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(mockClient);

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: h.vault),
            ChangeNotifierProvider<AuthSessionManager>.value(value: h.authManager),
            Provider<AegisApiClient>.value(value: h.apiClient),
          ],
          child: MaterialApp(
            home: Builder(
              builder: (rootCtx) => Scaffold(
                body: Center(
                  child: ElevatedButton(
                    onPressed: () {
                      Navigator.of(rootCtx).push(
                        MaterialPageRoute<void>(
                          builder: (_) => const AnamnesisScreen(initialPage: 16),
                        ),
                      );
                    },
                    child: const Text('Push Anamnesis'),
                  ),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.text('Push Anamnesis'));
      await tester.pumpAndSettle();
      expect(find.text('Medications and Supplements'), findsOneWidget);

      // Start FINISH
      await tester.tap(find.byKey(const Key('meds_finish_button')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 50));

      // Header Back button has onBack == null and IconButton disabled
      final headerDuringSubmit = tester.widget<AnamnesisStepHeader>(
        find.byType(AnamnesisStepHeader),
      );
      expect(headerDuringSubmit.onBack, isNull);
      await tester.tap(find.byKey(const Key('anamnesis_header_back_button')));
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.text('Medications and Supplements'), findsOneWidget);

      // System Back / Android back gesture via PopScope(canPop: false)
      final popScopeDuringSubmit = tester.widget<PopScope<dynamic>>(
        find.byWidgetPredicate((w) => w is PopScope),
      );
      expect(popScopeDuringSubmit.canPop, isFalse);

      // Simulate Android system back gesture AND Navigator.maybePop during active submit
      await tester.binding.handlePopRoute();
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.byType(AnamnesisScreen), findsOneWidget);
      expect(find.text('Push Anamnesis'), findsNothing);

      final navState = tester.state<NavigatorState>(find.byType(Navigator));
      await navState.maybePop();
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.byType(AnamnesisScreen), findsOneWidget);
      expect(find.text('Push Anamnesis'), findsNothing);

      // Finish fails with timeout -> full screen control restored
      intakeCompleter.completeError(TimeoutException('Simulated timeout'));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 250));

      expect(find.byKey(const Key('meds_finish_loading_indicator')), findsNothing);
      final btnAfterError = tester.widget<AnamnesisObsidianActionButton>(
        find.byType(AnamnesisObsidianActionButton),
      );
      expect(btnAfterError.enabled, isTrue);
      expect(
        tester.widget<GestureDetector>(find.byKey(const Key('meds_finish_button'))).onTap,
        isNotNull,
      );

      final headerAfterError = tester.widget<AnamnesisStepHeader>(
        find.byType(AnamnesisStepHeader),
      );
      expect(headerAfterError.onBack, isNotNull);

      // On STEP 16, PopScope intercepts system Back so it navigates step-by-step
      // (STEP 16 -> 15 -> 14) instead of popping the whole AnamnesisScreen.
      final popScopeAfterError = tester.widget<PopScope<dynamic>>(
        find.byWidgetPredicate((w) => w is PopScope),
      );
      expect(popScopeAfterError.canPop, isFalse);

      // Tapping Back now navigates to Card 15 (Family History)
      await tester.tap(find.byKey(const Key('anamnesis_header_back_button')));
      await tester.pumpAndSettle();
      expect(find.text('STEP 15 / 16 :: FAMILY HISTORY'), findsOneWidget);

      // System Back on STEP 15 is handled by PopScope and navigates to Card 14 (Infectious History)
      final bool handledByRoute = await navState.maybePop();
      await tester.pumpAndSettle();
      expect(handledByRoute, isTrue);
      expect(find.byType(AnamnesisScreen), findsOneWidget);
      expect(find.text('STEP 14 / 16 :: INFECTIOUS HISTORY'), findsOneWidget);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    testWidgets('No duplicate M1 call after client timeout when backend already completed M1', (tester) async {
      tester.view.physicalSize = const Size(1080, 2400);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(() => tester.view.resetPhysicalSize());

      int intakeCalls = 0;
      int statusChecks = 0;
      bool serverCompletedM1 = false;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          intakeCalls++;
          // Backend processes M1 cleanly, but client socket times out reading response
          serverCompletedM1 = true;
          throw TimeoutException('Client timed out after 100ms');
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          statusChecks++;
          return http.Response(
            json.encode({
              'patient_id': 'patient_c2b',
              'device_id': 'dev_c2b_01',
              'has_active_cycle': serverCompletedM1,
              'active_cycle_id': serverCompletedM1 ? 'cycle_srv_done_01' : null,
              'has_preparatory_anamnesis': serverCompletedM1,
              'has_preparatory_labs': false,
              'has_preparatory_ecg': false,
              'is_primary_consilium_completed': false,
              'has_unreviewed_lab_changes': false,
              'is_weekly_consilium_completed': false,
              'can_start_next_sprint': false,
              'has_unanswered_routine_question': false,
              'routine_question_reminders_count': 0,
              'can_send_routine_reminder': false,
              'has_active_referral': false,
              'referral_status': {
                'has_active_referral': false,
                'status': 'none',
                'document_generation_state': 'none',
                'target_specialties': [],
              },
              'is_neo_reassessment': false,
            }),
            200,
          );
        }
        return http.Response('Not Found', 404);
      });

      final h = await createHarness(
        mockClient,
        timeout: const Duration(milliseconds: 100),
      );
      int onM1CompletedCalls = 0;

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: h.vault),
            ChangeNotifierProvider<AuthSessionManager>.value(value: h.authManager),
            Provider<AegisApiClient>.value(value: h.apiClient),
          ],
          child: MaterialApp(
            home: AnamnesisScreen(
              initialPage: 16,
              onM1Completed: () => onM1CompletedCalls++,
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // 1st FINISH attempt: hits client timeout after backend completed M1
      await tester.tap(find.byKey(const Key('meds_finish_button')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 250));

      expect(intakeCalls, equals(1));
      expect(h.vault.isAnamnesisSynced, isFalse);
      expect(find.byKey(const Key('anamnesis_error_banner')), findsOneWidget);
      expect(find.byKey(const Key('meds_finish_loading_indicator')), findsNothing);

      // 2nd FINISH attempt (retry): must check backend status FIRST and recover WITHOUT re-calling POST intake/anamnesis
      await tester.tap(find.byKey(const Key('meds_finish_button')));
      await tester.pumpAndSettle();

      expect(statusChecks, equals(1));
      expect(intakeCalls, equals(1)); // Strictly 1 M1 call total!
      expect(h.vault.isAnamnesisSynced, isTrue);
      expect(h.vault.anamnesisCycleId, equals('cycle_srv_done_01'));
      expect(onM1CompletedCalls, equals(1));
      expect(find.byType(SmartWatchImportScreen), findsOneWidget);

      h.vault.dispose();
      h.authManager.dispose();
      h.apiClient.close();
    });

    testWidgets('PopScope on AnamnesisScreen works cleanly inside RootGateScreen', (tester) async {
      tester.view.physicalSize = const Size(1080, 2400);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(() => tester.view.resetPhysicalSize());

      final intakeCompleter = Completer<http.Response>();
      bool serverM1Done = false;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode({
              'patient_id': 'patient_rg',
              'device_id': 'dev_rg_01',
              'has_active_cycle': serverM1Done,
              'active_cycle_id': serverM1Done ? 'cycle_rg_01' : null,
              'has_preparatory_anamnesis': serverM1Done,
              'has_preparatory_labs': false,
              'has_preparatory_ecg': false,
              'is_primary_consilium_completed': false,
              'has_unreviewed_lab_changes': false,
              'is_weekly_consilium_completed': false,
              'can_start_next_sprint': false,
              'has_unanswered_routine_question': false,
              'routine_question_reminders_count': 0,
              'can_send_routine_reminder': false,
              'has_active_referral': false,
              'referral_status': {
                'has_active_referral': false,
                'status': 'none',
                'document_generation_state': 'none',
                'target_specialties': [],
              },
              'is_neo_reassessment': false,
            }),
            200,
          );
        }
        if (request.url.path == '/api/v1/client/anamnesis/draft') {
          return http.Response('Not Found', 404);
        }
        if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
          serverM1Done = true;
          return await intakeCompleter.future;
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8080',
        client: mockClient,
      );
      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: InMemoryAuthTokenStorage(),
      );
      await authManager.initialize();
      authManager.setSessionForTesting(
        _buildAuthSession(patientId: 'patient_rg', deviceId: 'dev_rg_01'),
        status: AuthSessionStatus.authenticated,
      );

      final timeService = TimeService();
      timeService.resetToRealTime();
      final vault = VaultService(
        storage: vaultStorage,
        authSessionManager: authManager,
      );
      await vault.initFuture;
      await vault.setActivePatientId('patient_rg');
      _seedAll17CardsForFinish(vault);
      vault.saveAnamnesis('anamnesis_last_page', 16);
      await vault.flushPendingWrites(patientId: 'patient_rg');

      final vitalsMonitor = VitalsMonitorService(
        timeService,
        vault,
        authSessionManager: authManager,
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: authManager,
        enforcePatientIsolation: true,
      );
      await syncQueue.init();
      final athenaService = AthenaTriggerService();

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsMonitor),
            ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
            Provider<AthenaTriggerService>.value(value: athenaService),
          ],
          child: const MaterialApp(
            home: RootGateScreen(key: Key('test_root_gate')),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // RootGateScreen resolves to Card 16 of AnamnesisScreen
      expect(find.byType(AnamnesisScreen), findsOneWidget);
      expect(find.text('Medications and Supplements'), findsOneWidget);

      await tester.tap(find.byKey(const Key('meds_finish_button')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 50));

      expect(find.byKey(const Key('meds_finish_loading_indicator')), findsOneWidget);
      expect(
        tester
            .widget<PopScope<dynamic>>(find.byWidgetPredicate((w) => w is PopScope))
            .canPop,
        isFalse,
      );

      intakeCompleter.complete(
        http.Response(
          json.encode({
            'cycle_id': 'cycle_rg_01',
            'status': 'processed',
            'intake_version': 1,
            'created_at_utc': '2026-11-18T12:00:00Z',
            'privacy_notice': 'Blind mode',
          }),
          200,
        ),
      );
      await tester.pumpAndSettle();

      // RootGateScreen stays alive and cleanly transitions to SmartWatchImportScreen
      expect(find.byKey(const Key('test_root_gate')), findsOneWidget);
      expect(find.byType(SmartWatchImportScreen), findsOneWidget);

      syncQueue.dispose();
      vitalsMonitor.dispose();
      athenaService.dispose();
      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });
  });
}
