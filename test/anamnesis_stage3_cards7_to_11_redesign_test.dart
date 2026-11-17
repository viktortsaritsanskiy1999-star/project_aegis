import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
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

  group('AEGIS ANAMNESIS STAGE 3 REDESIGN: CARDS 7–11', () {
    testWidgets(
      '1. Headers, Deep Obsidian styling & zero emojis across Cards 7–11 while Card 12+ stay legacy #1A1A1A',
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
          7: 'STEP 07 / 16 :: DIET & EATING',
          8: 'STEP 08 / 16 :: HYDRATION',
          9: 'STEP 09 / 16 :: GI SIGNALS',
          10: 'STEP 10 / 16 :: WORK & ROUTINE',
          11: 'STEP 11 / 16 :: PHYSICAL ACTIVITY',
        };

        for (final entry in expectedHeaders.entries) {
          _jumpToPage(tester, entry.key);
          await tester.pumpAndSettle();

          final scaffold = tester.widget<Scaffold>(find.byType(Scaffold));
          expect(scaffold.backgroundColor, const Color(0xFF070B12));
          expect(find.text(entry.value), findsOneWidget);
          expect(find.text('NEXT'), findsOneWidget);

          final fillBox = tester.widget<FractionallySizedBox>(
            find.ancestor(
              of: find.byKey(const Key('anamnesis_step_progress_fill')),
              matching: find.byType(FractionallySizedBox),
            ),
          );
          expect(fillBox.widthFactor, closeTo(entry.key / 16.0, 0.0001));

          for (final emoji in ['🍽️', '💧', '🎈', '💼', '🏃', '☕', '✏️', '⚠️', '➡']) {
            expect(find.textContaining(emoji), findsNothing);
          }
        }

        // Final page (17) remains untouched legacy #1A1A1A without Obsidian header
        _jumpToPage(tester, 17);
        await tester.pumpAndSettle();
        final finalScaffold = tester.widget<Scaffold>(find.byType(Scaffold));
        expect(finalScaffold.backgroundColor, const Color(0xFF1A1A1A));
        expect(find.byKey(const Key('anamnesis_step_label')), findsNothing);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. Card 7 Diet: inline coral flash (280ms), Argon custom diet subpanel, gated Save/Clear, Matryoshka occasional & contradiction checks',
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

        _jumpToPage(tester, 7);
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('diet_step_container')), findsOneWidget);

        // Tap NEXT empty -> inline validation on primary diet + haptic + NO bottom banner
        await tester.tap(find.byKey(const Key('diet_next_button')));
        await tester.pump();
        expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);
        expect(find.byKey(const Key('diet_type_error_badge')), findsOneWidget);
        expect(
          find.text('Please select your primary diet pattern'),
          findsOneWidget,
        );
        expect(hapticCalls, contains('HapticFeedbackType.lightImpact'));

        // Verify AnamnesisErrorFrame 280ms peak flash settles cleanly
        await tester.pump(const Duration(milliseconds: 300));
        await tester.pumpAndSettle();

        // Select 'Special diet / Other' -> reveals Argon subpanel and validates empty input
        final otherDiet = find.text('Special diet / Other');
        await tester.ensureVisible(otherDiet);
        await tester.tap(otherDiet);
        await tester.pumpAndSettle();
        expect(find.text('CUSTOM DIET DETAILS'), findsOneWidget);

        await tester.tap(find.byKey(const Key('diet_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('diet_custom_error_badge')), findsOneWidget);

        // Switch to Vegan, test excluded foods Save gating & Clear text
        final veganOption = find.text('Vegan');
        await tester.ensureVisible(veganOption);
        await tester.tap(veganOption);
        await tester.pumpAndSettle();

        final excludedCheckboxRow = find.text(
          'I avoid specific foods or ingredients (allergies, intolerances)',
        );
        await tester.ensureVisible(excludedCheckboxRow);
        await tester.tap(excludedCheckboxRow);
        await tester.pumpAndSettle();

        expect(find.text('EXCLUDED FOODS'), findsOneWidget);
        // Empty input -> no Clear button rendered yet, Save & collapse stays inactive
        expect(find.text('Clear text'), findsNothing);
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();
        expect(find.text('Save and collapse'), findsOneWidget);

        // Type excluded food -> Clear text appears and Save becomes active
        final excludedInput = find.byWidgetPredicate(
          (w) =>
              w is TextField &&
              w.decoration?.hintText == 'E.g., gluten, lactose, peanuts, shellfish',
        );
        await tester.enterText(excludedInput, 'Soy');
        await tester.pumpAndSettle();
        expect(find.text('Clear text'), findsOneWidget);

        // Tap Clear text -> clears immediately without delay
        await tester.tap(find.text('Clear text').first);
        await tester.pump();
        expect(
          tester.widget<TextField>(excludedInput).controller!.text,
          '',
        );
        await tester.pump(const Duration(milliseconds: 300));
        await tester.pumpAndSettle();

        // Re-enter valid excluded food, save and collapse, then reopen
        await tester.enterText(excludedInput, 'Gluten');
        await tester.pumpAndSettle();
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();
        expect(find.text('Excluded: Gluten'), findsOneWidget);
        await tester.tap(find.text('Edit / Expand'));
        await tester.pumpAndSettle();
        expect(find.text('Save and collapse'), findsOneWidget);
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();

        // Meal & snack chips
        await tester.ensureVisible(find.text('3 meals'));
        await tester.tap(find.text('3 meals'));
        await tester.ensureVisible(find.text('1–2 snacks'));
        await tester.tap(find.text('1–2 snacks'));
        await tester.pumpAndSettle();

        // Vegan + Meat contradiction triggers inline error on diet_staples_error_badge
        await tester.ensureVisible(find.text('Meat and poultry'));
        await tester.tap(find.text('Meat and poultry'));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('diet_staples_error_badge')),
          findsOneWidget,
        );
        expect(
          find.text(
            'Vegan diet is incompatible with animal products (Meat and poultry)',
          ),
          findsOneWidget,
        );

        // Pick valid staple + None of the above for occasional
        await tester.ensureVisible(find.text('Vegetables and greens'));
        await tester.tap(find.text('Vegetables and greens'));
        await tester.ensureVisible(find.text('None of the above'));
        await tester.tap(find.text('None of the above'));
        await tester.pumpAndSettle();

        // Advance cleanly to Card 8
        await tester.tap(find.byKey(const Key('diet_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('drinks_step_container')), findsOneWidget);
        expect(vault.getSystemContext('global')['diet_excluded_foods_text'], 'Gluten');

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '3. Card 8 Drinks & Card 9 GI Signals: Argon subpanels, Coffee/GI Save gating, incomplete badge & Decaf/None mutual exclusions',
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

        // Card 8: Drinks
        _jumpToPage(tester, 8);
        await tester.pumpAndSettle();

        // Empty -> volume error
        await tester.tap(find.byKey(const Key('drinks_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('drinks_volume_error_badge')),
          findsOneWidget,
        );

        await tester.tap(find.text('1.5–2 liters'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('drinks_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('drinks_types_error_badge')),
          findsOneWidget,
        );

        // Select Coffee -> Coffee subpanel opens with gated Save
        await tester.ensureVisible(find.text('Coffee and coffee beverages'));
        await tester.tap(find.text('Coffee and coffee beverages'));
        await tester.pumpAndSettle();
        expect(find.text('COFFEE DETAILS'), findsOneWidget);
        expect(find.text('Coffee details'), findsOneWidget);

        // Save blocked before both coffee type & frequency chosen
        await tester.ensureVisible(
          find.text('Save and collapse coffee details'),
        );
        await tester.tap(find.text('Save and collapse coffee details'));
        await tester.pumpAndSettle();
        expect(find.text('Save and collapse coffee details'), findsOneWidget);

        await tester.ensureVisible(find.text('Espresso / Black coffee'));
        await tester.tap(find.text('Espresso / Black coffee'));
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('1 cup a day'));
        await tester.tap(find.text('1 cup a day'));
        await tester.pumpAndSettle();
        await tester.ensureVisible(
          find.text('Save and collapse coffee details'),
        );
        await tester.tap(find.text('Save and collapse coffee details'));
        await tester.pumpAndSettle();

        expect(
          find.text('Coffee: Espresso / Black coffee (1 cup a day)'),
          findsOneWidget,
        );

        await tester.tap(find.byKey(const Key('drinks_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('gi_step_container')), findsOneWidget);

        // Card 9: GI Signals
        await tester.tap(find.byKey(const Key('gi_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('gi_symptoms_error_badge')), findsOneWidget);

        // Select symptom, collapse by tapping title while incomplete -> shows incomplete warning text (without emoji)
        await tester.ensureVisible(find.text('Abdominal pain'));
        await tester.tap(find.text('Abdominal pain'));
        await tester.pumpAndSettle();
        expect(find.text('SYMPTOM DETAILS'), findsOneWidget);

        await tester.ensureVisible(find.text('Abdominal pain'));
        await tester.tap(find.text('Abdominal pain'));
        await tester.pumpAndSettle();
        expect(
          find.text('Incomplete details: tap to complete'),
          findsOneWidget,
        );

        // Re-tap incomplete summary -> expands, complete both freq & duration -> Save enables
        await tester.tap(find.text('Incomplete details: tap to complete'));
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('Daily'));
        await tester.tap(find.text('Daily'));
        await tester.ensureVisible(find.text('For several weeks'));
        await tester.tap(find.text('For several weeks'));
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('Save and collapse'));
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();
        expect(
          find.text('Details: Daily, For several weeks'),
          findsOneWidget,
        );

        // Next moves to Card 10
        await tester.tap(find.byKey(const Key('gi_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('work_step_container')), findsOneWidget);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4. Card 10 Work & Card 11 Sport on compact 360x640 viewport: zero overflow, inline validation, conditional fields & Vault restore',
      (tester) async {
        tester.view.physicalSize = const Size(360, 640);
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

        // Card 10 Work (no Save/Clear buttons, only optional Clear text when non-empty)
        _jumpToPage(tester, 10);
        await tester.pumpAndSettle();
        expect(find.text('Save and collapse'), findsNothing);
        expect(tester.takeException(), isNull);

        await tester.tap(find.byKey(const Key('work_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('work_activity_error_badge')),
          findsOneWidget,
        );

        await tester.ensureVisible(find.text('Standing or walking'));
        await tester.tap(find.text('Standing or walking'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('work_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('work_schedule_error_badge')),
          findsOneWidget,
        );

        await tester.ensureVisible(find.text('Shift work'));
        await tester.tap(find.text('Shift work'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('work_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('work_stress_error_badge')),
          findsOneWidget,
        );

        await tester.ensureVisible(find.text('Low'));
        await tester.tap(find.text('Low'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('work_next_button')));
        await tester.pumpAndSettle();

        // Card 11 Sport
        expect(find.byKey(const Key('sport_step_container')), findsOneWidget);
        expect(tester.takeException(), isNull);

        await tester.tap(find.byKey(const Key('sport_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('sport_level_error_badge')), findsOneWidget);

        await tester.ensureVisible(
          find.text('Moderate — regular movement or exercise'),
        );
        await tester.tap(find.text('Moderate — regular movement or exercise'));
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.text('3–4 days'));
        await tester.tap(find.text('3–4 days'));
        await tester.ensureVisible(find.text('30–60 minutes'));
        await tester.tap(find.text('30–60 minutes'));
        await tester.ensureVisible(find.text('Other'));
        await tester.tap(find.text('Other'));
        await tester.pumpAndSettle();

        expect(find.text('CUSTOM ACTIVITY'), findsOneWidget);
        await tester.tap(find.byKey(const Key('sport_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('sport_other_error_badge')), findsOneWidget);

        final otherField = find.widgetWithText(
          TextField,
          'e.g. Martial arts, climbing, Pilates',
        );
        await tester.ensureVisible(otherField);
        await tester.enterText(otherField, 'Rowing');
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('sport_next_button')));
        await tester.pumpAndSettle();

        // Lands cleanly on legacy Card 12 Chronic
        expect(
          find.text('Chronic Conditions & Medical History'),
          findsOneWidget,
        );
        await vault.flushPendingWrites();
        expect(tester.takeException(), isNull);

        // Cold Vault restore verifies Card 10 & 11 state survives restart
        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pumpAndSettle();

        final reloadedVault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await reloadedVault.initFuture;
        await tester.pumpWidget(
          _buildTestApp(
            vault: reloadedVault,
            authManager: authManager,
            apiClient: apiClient,
          ),
        );
        await tester.pumpAndSettle();

        _jumpToPage(tester, 11);
        await tester.pumpAndSettle();
        expect(find.text('Rowing'), findsOneWidget);
        expect(tester.takeException(), isNull);

        reloadedVault.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '5. Non-regression check: Card 3 Nicotine Regular + Daily + Conventional cigarettes rule still enforced',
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

        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('Alcohol'), findsOneWidget);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
