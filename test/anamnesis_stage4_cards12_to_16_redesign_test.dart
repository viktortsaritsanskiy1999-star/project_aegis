import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';

Widget _buildTestApp({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
}) {
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vault),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
    ],
    child: MaterialApp(home: AnamnesisScreen()),
  );
}

void _jumpToPage(WidgetTester tester, int page) {
  final pageView = tester.widget<PageView>(find.byType(PageView));
  pageView.controller!.jumpToPage(page);
}

void _seedCards1To15(VaultService vault) {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  vault.saveAnamnesis('gender', 'Female');
  vault.saveAnamnesis('age', '32');
  vault.saveAnamnesis('height', '170');
  vault.saveAnamnesis('weight', '62');
  vault.saveAnamnesis('nicotine_status', 'Non-user');
  vault.saveAnamnesis('alcohol_status', 'Non-drinker');
  vault.saveAnamnesis('spec_factors', 'None');
  vault.saveAnamnesis('sleep_duration', '7–8 hours');
  vault.saveAnamnesis('sleep_quality', 'Great');
  vault.saveAnamnesis('diet_types', 'Balanced');
  vault.saveAnamnesis('diet_habits', 'Regular');
  vault.saveAnamnesis('drinks_total_volume', '1.5–2 liters');
  vault.saveAnamnesis('gi_signals', 'None');
  vault.saveAnamnesis('work_type', 'Mostly sitting');
  vault.saveAnamnesis('chronic_diseases', 'No diagnosed chronic conditions');
  vault.saveAnamnesis('recent_illness', 'None of the above');
  vault.saveAnamnesis('critical_infections', 'No diagnosed chronic infections');
  vault.saveAnamnesis('family_history_status', 'No, as far as I know');
  vault.saveAnamnesis('heredity_risks', 'No, as far as I know');
}

String _buildTestJwt({required String patientId, required String deviceId}) {
  final header = base64Url
      .encode(utf8.encode('{"alg":"HS256","typ":"JWT"}'))
      .replaceAll('=', '');
  final exp = DateTime.now().toUtc().add(const Duration(hours: 1)).millisecondsSinceEpoch ~/ 1000;
  final payload = base64Url
      .encode(
        utf8.encode(
          json.encode({
            'sub': deviceId,
            'patient_id': patientId,
            'device_id': deviceId,
            'scope': AegisScopes.standardDeviceScopes.join(' '),
            'exp': exp,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage memoryVaultStorage;
  late InMemoryAuthTokenStorage memoryAuthStorage;

  setUp(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    memoryVaultStorage = InMemoryVaultStorage();
    memoryAuthStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(memoryVaultStorage);
  });

  tearDown(() {
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(SystemChannels.platform, null);
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('AEGIS ANAMNESIS STAGE 4 REDESIGN: CARDS 12–16', () {
    testWidgets(
      '1. Headers, Deep Obsidian styling & zero emojis across Cards 12–16 while _stepFinal (17) stays untouched',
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

        await tester.pumpWidget(
          _buildTestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
          ),
        );
        await tester.pumpAndSettle();

        final expectedHeaders = <int, String>{
          12: 'STEP 12 / 16 :: CHRONIC CONDITIONS',
          13: 'STEP 13 / 16 :: RECENT EVENTS',
          14: 'STEP 14 / 16 :: INFECTIOUS HISTORY',
          15: 'STEP 15 / 16 :: FAMILY HISTORY',
          16: 'STEP 16 / 16 :: MEDICATIONS',
        };

        for (final entry in expectedHeaders.entries) {
          _jumpToPage(tester, entry.key);
          await tester.pumpAndSettle();

          final scaffold = tester.widget<Scaffold>(find.byType(Scaffold));
          expect(scaffold.backgroundColor, const Color(0xFF070B12));
          expect(find.text(entry.value), findsOneWidget);
          expect(
            find.text(entry.key == 16 ? 'FINISH' : 'NEXT'),
            findsOneWidget,
          );

          final fillBox = tester.widget<FractionallySizedBox>(
            find.ancestor(
              of: find.byKey(const Key('anamnesis_step_progress_fill')),
              matching: find.byType(FractionallySizedBox),
            ),
          );
          expect(fillBox.widthFactor, closeTo(entry.key / 16.0, 0.0001));

          for (final emoji in ['🌳', '💊', '🚀', '✏️', '⚠️', '➡']) {
            expect(find.textContaining(emoji), findsNothing);
          }
        }

        // _stepFinal (Page 17) remains untouched legacy screen
        _jumpToPage(tester, 17);
        await tester.pumpAndSettle();
        expect(find.text('Your Profile is Configured! 🚀'), findsOneWidget);
        expect(find.byKey(const Key('anamnesis_step_label')), findsNothing);
        final finalScaffold = tester.widget<Scaffold>(find.byType(Scaffold));
        expect(finalScaffold.backgroundColor, const Color(0xFF1A1A1A));

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. Card 12 Chronic & Card 13 Recent: inline coral flash (280ms), Argon Matryoshka gated Save, mutual exclusions & Back preservation',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final List<String?> hapticCalls = [];
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
            .setMockMethodCallHandler(SystemChannels.platform, (call) async {
          if (call.method == 'HapticFeedback.vibrate') {
            hapticCalls.add(call.arguments as String?);
          }
          return null;
        });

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

        await tester.pumpWidget(
          _buildTestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
          ),
        );
        await tester.pumpAndSettle();

        // Card 12 Chronic
        _jumpToPage(tester, 12);
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('chronic_step_container')), findsOneWidget);

        await tester.tap(find.byKey(const Key('chronic_next_button')));
        await tester.pump();
        expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);
        expect(find.byKey(const Key('chronic_error_badge')), findsOneWidget);
        expect(hapticCalls, contains('HapticFeedbackType.lightImpact'));
        await tester.pump(const Duration(milliseconds: 300));
        await tester.pumpAndSettle();

        // Select Diabetes -> opens Argon drawer, Save gated until diag + status + bothers
        await tester.ensureVisible(
          find.text('Diabetes or blood sugar disorders'),
        );
        await tester.tap(find.text('Diabetes or blood sugar disorders'));
        await tester.pumpAndSettle();
        expect(find.text('CONDITION DETAILS'), findsOneWidget);

        final diagField = find.byWidgetPredicate(
          (w) =>
              w is TextField &&
              w.decoration?.hintText ==
                  'e.g. Type 1 diabetes, type 2 diabetes, prediabetes',
        );
        await tester.ensureVisible(diagField);
        await tester.enterText(diagField, 'Type 2 diabetes');
        await tester.pumpAndSettle();

        // Save still gated until status & bothers chosen
        await tester.ensureVisible(find.text('Save and collapse'));
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();
        expect(find.text('Save and collapse'), findsOneWidget);

        await tester.ensureVisible(find.text('Controlled or stable'));
        await tester.tap(find.text('Controlled or stable'));
        await tester.ensureVisible(
          find.text("No, it doesn't currently bother me"),
        );
        await tester.tap(find.text("No, it doesn't currently bother me"));
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.text('Save and collapse'));
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();
        expect(
          find.text('Type 2 diabetes • Controlled or stable'),
          findsOneWidget,
        );

        await tester.tap(find.byKey(const Key('chronic_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('recent_step_container')), findsOneWidget);

        // Card 13 Recent
        await tester.tap(find.byKey(const Key('recent_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('recent_error_badge')), findsOneWidget);

        await tester.ensureVisible(find.text('None of the above'));
        await tester.tap(find.text('None of the above'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('recent_next_button')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('infectious_step_container')),
          findsOneWidget,
        );

        // Navigate back -> Card 13 & Card 12 answers preserved
        await tester.tap(find.byTooltip('Back'));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('recent_step_container')), findsOneWidget);
        await tester.tap(find.byTooltip('Back'));
        await tester.pumpAndSettle();
        expect(
          find.text('Type 2 diabetes • Controlled or stable'),
          findsOneWidget,
        );

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '3. Card 14 Infectious & Card 15 Family History: delicate card, Diagnosed inline error, independent drawers, DONE on multiline notes',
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

        await tester.pumpWidget(
          _buildTestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
          ),
        );
        await tester.pumpAndSettle();

        // Card 14
        _jumpToPage(tester, 14);
        await tester.pumpAndSettle();
        expect(find.byIcon(Icons.shield_outlined), findsOneWidget);

        await tester.tap(find.byKey(const Key('infectious_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('infectious_status_error_badge')),
          findsOneWidget,
        );

        await tester.ensureVisible(
          find.text('I have been diagnosed with one or more of these infections'),
        );
        await tester.tap(
          find.text('I have been diagnosed with one or more of these infections'),
        );
        await tester.pumpAndSettle();
        expect(find.text('DIAGNOSED INFECTIONS'), findsOneWidget);

        await tester.tap(find.byKey(const Key('infectious_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('infectious_diagnosed_error_badge')),
          findsOneWidget,
        );

        await tester.ensureVisible(find.text('Hepatitis C'));
        await tester.tap(find.text('Hepatitis C'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('infectious_next_button')));
        await tester.pumpAndSettle();

        // Card 15 Family History
        expect(find.byKey(const Key('family_step_container')), findsOneWidget);
        await tester.tap(find.byKey(const Key('family_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('family_status_error_badge')),
          findsOneWidget,
        );

        await tester.ensureVisible(find.text('Yes'));
        await tester.tap(find.text('Yes'));
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.text('Mother'));
        await tester.tap(find.text('Mother'));
        await tester.pumpAndSettle();
        expect(find.text('RELATIVE HISTORY'), findsOneWidget);

        // Select conditions -> drawer stays open until Save and collapse
        await tester.ensureVisible(find.text('Diabetes mellitus'));
        await tester.tap(find.text('Diabetes mellitus'));
        await tester.pumpAndSettle();
        expect(find.text('Save and collapse'), findsOneWidget);

        // Multiline details shows compact DONE strictly while focused and stays open on DONE tap
        final famDetailsFinder = find.byWidgetPredicate(
          (w) =>
              w is TextField &&
              w.decoration?.hintText ==
                  'e.g. Type 2 diabetes, hypertension, colon cancer, other details',
        );
        await tester.ensureVisible(famDetailsFinder);
        await tester.tap(famDetailsFinder);
        await tester.pumpAndSettle();
        expect(find.text('DONE'), findsOneWidget);

        await tester.enterText(famDetailsFinder, 'Diagnosed 2018\nOn metformin');
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('DONE'));
        await tester.tap(find.text('DONE'));
        await tester.pumpAndSettle();

        // DONE closed keyboard without collapsing Matryoshka!
        expect(find.text('DONE'), findsNothing);
        expect(find.text('Save and collapse'), findsOneWidget);
        expect(
          tester.widget<TextField>(famDetailsFinder).controller!.text,
          'Diagnosed 2018\nOn metformin',
        );

        await tester.ensureVisible(find.text('Save and collapse'));
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();
        expect(
          find.text('Diabetes mellitus • Diagnosed 2018\nOn metformin'),
          findsOneWidget,
        );

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4. Card 16 Medications on 360x640 compact viewport: zero overflow, DONE/Discard/Save, Vault restore & transition to _stepFinal',
      (tester) async {
        tester.view.physicalSize = const Size(360, 640);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_stage4_done',
                'status': 'processed',
                'intake_version': 1,
                'created_at_utc': '2026-11-16T12:00:00Z',
                'privacy_notice': 'Processed in blind mode',
              }),
              200,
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
        _seedCards1To15(vault);
        authManager.setSessionForTesting(
          AuthSession(
            accessToken: _buildTestJwt(
              patientId: 'pat_s4_final',
              deviceId: 'dev_s4',
            ),
            refreshToken: 'rt_s4',
            expiresIn: 3600,
            expiresAt: DateTime.now().toUtc().add(const Duration(hours: 1)),
            refreshExpiresAt:
                DateTime.now().toUtc().add(const Duration(days: 30)),
            patientId: 'pat_s4_final',
            deviceId: 'dev_s4',
            scope: AegisScopes.standardDeviceScopes.join(' '),
          ),
          status: AuthSessionStatus.authenticated,
        );
        await vault.setActivePatientId('pat_s4_final');
        await vault.associateGuestDraftToActivePatient();

        await tester.pumpWidget(
          _buildTestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
          ),
        );
        await tester.pumpAndSettle();

        _jumpToPage(tester, 16);
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('meds_step_container')), findsOneWidget);
        expect(tester.takeException(), isNull);

        await tester.tap(find.byKey(const Key('meds_finish_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('meds_status_error_badge')), findsOneWidget);

        await tester.ensureVisible(find.text('Yes'));
        await tester.tap(find.text('Yes'));
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.text('Vitamins'));
        await tester.tap(find.text('Vitamins'));
        await tester.pumpAndSettle();
        expect(find.text('MEDICATION DETAILS'), findsOneWidget);

        final vitField = find.byWidgetPredicate(
          (w) =>
              w is TextField &&
              w.decoration?.hintText ==
                  'e.g. Vitamin B6, intramuscular injections; Vitamin D, tablets',
        );
        await tester.ensureVisible(vitField);
        await tester.tap(vitField);
        await tester.pumpAndSettle();
        expect(find.text('DONE'), findsOneWidget);

        await tester.enterText(vitField, 'Vitamin D3 2000 IU\nOmega-3');
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('DONE'));
        await tester.tap(find.text('DONE'));
        await tester.pumpAndSettle();
        expect(find.text('DONE'), findsNothing);
        expect(find.text('Save and collapse'), findsOneWidget);

        await tester.ensureVisible(find.text('Save and collapse'));
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();
        expect(find.text('Vitamin D3 2000 IU\nOmega-3'), findsOneWidget);
        expect(tester.takeException(), isNull);

        // FINISH syncs and transitions directly to SmartWatchImportScreen (bypassing legacy _stepFinal)
        await tester.tap(find.byKey(const Key('meds_finish_button')));
        await tester.pumpAndSettle();
        expect(find.text('Your Profile is Configured! 🚀'), findsNothing);
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(tester.takeException(), isNull);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '5. Non-regression spot check: Card 3 Regular + Daily + Conventional cigarettes rule intact',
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

        await tester.pumpWidget(
          _buildTestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
          ),
        );
        await tester.pumpAndSettle();

        _jumpToPage(tester, 3);
        await tester.pumpAndSettle();
        await tester.tap(find.text('Regularly'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Conventional cigarettes'));
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('1–3 years'));
        await tester.tap(find.text('1–3 years'));
        await tester.ensureVisible(find.text('Daily'));
        await tester.tap(find.text('Daily'));
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('nic_cigarettes_per_day_error_badge')),
          findsOneWidget,
        );

        await tester.ensureVisible(find.text('6–10'));
        await tester.tap(find.text('6–10'));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('nic_cigarettes_per_day_error_badge')),
          findsNothing,
        );

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
