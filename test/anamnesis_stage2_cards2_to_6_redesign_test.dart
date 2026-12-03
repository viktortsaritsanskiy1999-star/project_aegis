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
import 'package:aegis_health/widgets/anamnesis_obsidian_ui.dart';

Widget _buildTestApp({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  MediaQueryData? mediaQueryOverride,
}) {
  final Widget app = MaterialApp(
    builder: mediaQueryOverride != null
        ? (context, appChild) => MediaQuery(
              data: mediaQueryOverride,
              child: appChild!,
            )
        : null,
    home: AnamnesisScreen(),
  );
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vault),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
    ],
    child: app,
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
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('AEGIS ANAMNESIS STAGE 2 REDESIGN: CARDS 2–6', () {
    testWidgets(
      '1. Headers, Deep Obsidian styling & zero emojis across Cards 2–6 while Card 7+ stay legacy #1A1A1A',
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

        const expectedHeaders = {
          2: 'STEP 02 / 16 :: DIMENSIONS',
          3: 'STEP 03 / 16 :: NICOTINE',
          4: 'STEP 04 / 16 :: ALCOHOL',
          5: 'STEP 05 / 16 :: ADDITIONAL FACTORS',
          6: 'STEP 06 / 16 :: SLEEP & RECOVERY',
        };

        for (final entry in expectedHeaders.entries) {
          _jumpToPage(tester, entry.key);
          await tester.pumpAndSettle();

          final scaffold = tester.widget<Scaffold>(find.byType(Scaffold));
          expect(scaffold.backgroundColor, const Color(0xFF070B12));
          expect(find.text(entry.value), findsOneWidget);

          final fillBox = tester.widget<FractionallySizedBox>(
            find.ancestor(
              of: find.byKey(const Key('anamnesis_step_progress_fill')),
              matching: find.byType(FractionallySizedBox),
            ),
          );
          expect(fillBox.widthFactor, closeTo(entry.key / 16.0, 0.0001));

          for (final emoji in ['🚬', '🍷', '🛡️', '🌙', '🚫', '🤐', '1️⃣', '➡']) {
            expect(find.textContaining(emoji), findsNothing);
          }
        }

        // Final page (17) remains legacy untouched #1A1A1A without Obsidian header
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
      '2. Card 2 Dimensions: initial coral error flash (280ms -> calm 18%/10px), numerical validation reset, Argon weight-change subpanel & zero Save/Clear buttons',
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
        addTearDown(() {
          TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
              .setMockMethodCallHandler(SystemChannels.platform, null);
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
        _jumpToPage(tester, 2);
        await tester.pumpAndSettle();

        expect(find.text('Clear text'), findsNothing);
        expect(find.text('SAVE & COLLAPSE'), findsNothing);
        expect(find.byIcon(Icons.arrow_forward_rounded), findsNothing);

        // Trigger validation error on empty Height -> verify noticeable initial flash at 10ms, then calm static glow after 320ms
        await tester.tap(find.byKey(const Key('dimensions_next_button')));
        await tester.pump(const Duration(milliseconds: 10));

        expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);
        expect(hapticCalls, ['HapticFeedbackType.lightImpact']);
        expect(find.byKey(const Key('dim_height_error_badge')), findsOneWidget);

        final peakDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: find.byKey(const Key('dim_height_input')),
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect((peakDeco.border! as Border).top.color, const Color(0xFFFF6B6B));
        expect(peakDeco.boxShadow!.single.color.a, greaterThan(0.42));
        expect(peakDeco.boxShadow!.single.blurRadius, greaterThanOrEqualTo(18.0));

        // Let flash settle (320ms) -> returns to calm static 18% opacity & 10px blur
        await tester.pumpAndSettle();
        final calmDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: find.byKey(const Key('dim_height_input')),
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect(calmDeco.boxShadow!.single.color.a, closeTo(0.18, 0.02));
        expect(calmDeco.boxShadow!.single.blurRadius, closeTo(10.0, 0.1));

        // Entering invalid height '20' (<50) must NOT dismiss error; entering '180' clears it cleanly
        await tester.enterText(
          find.descendant(
            of: find.byKey(const Key('dim_height_input')),
            matching: find.byType(TextField),
          ),
          '20',
        );
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('dim_height_error_badge')), findsOneWidget);

        await tester.enterText(
          find.descendant(
            of: find.byKey(const Key('dim_height_input')),
            matching: find.byType(TextField),
          ),
          '180',
        );
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('dim_height_error_badge')), findsNothing);

        // Fill weight 75 -> tapping NEXT without weight change status must block and show dim_weight_change_status_error_badge
        await tester.enterText(
          find.descendant(
            of: find.byKey(const Key('dim_weight_input')),
            matching: find.byType(TextField),
          ),
          '75',
        );
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('dimensions_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        expect(
          find.byKey(const Key('dim_weight_change_status_error_badge')),
          findsOneWidget,
        );
        expect(find.text('REQUIRED // SELECT OPTION'), findsOneWidget);

        // Selecting "Not sure / don't track" ('Unknown') clears error and is accepted as a valid answer
        await tester.ensureVisible(find.text("Not sure / don't track"));
        await tester.tap(find.text("Not sure / don't track"));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('dim_weight_change_status_error_badge')),
          findsNothing,
        );

        await tester.tap(find.byKey(const Key('dimensions_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 03 / 16 :: NICOTINE'), findsOneWidget);
        expect(
          vault.getSystemContext('global')['weight_change_status'],
          'Unknown',
        );

        // Return to Step 02 and verify Gained weight subpanel + mandatory sub-fields
        await tester.tap(find.byTooltip('Back'));
        await tester.pumpAndSettle();
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);

        await tester.ensureVisible(find.text('Gained weight'));
        await tester.tap(find.text('Gained weight'));
        await tester.pumpAndSettle();
        expect(find.text('PARAMETERS // WEIGHT DYNAMICS'), findsOneWidget);
        expect(find.byType(AnamnesisArgonSubpanel), findsOneWidget);

        await tester.enterText(
          find.descendant(
            of: find.byKey(const Key('dim_weight_change_amount_input')),
            matching: find.byType(TextField),
          ),
          '4',
        );
        await tester.ensureVisible(find.text('Yes'));
        await tester.tap(find.text('Yes'));
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('dimensions_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 03 / 16 :: NICOTINE'), findsOneWidget);
        expect(vault.getSystemContext('global')['height'], '180');
        expect(vault.getSystemContext('global')['weight'], '75');
        expect(vault.getSystemContext('global')['weight_change_status'], 'Gained');
        expect(vault.getSystemContext('global')['weight_change_amount'], 4);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '3. Card 4 Alcohol & Card 5 Factors: Argon serving-volume subpanel + Clear expressive 280ms coral flash (no delay, no false flash when empty)',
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
        _jumpToPage(tester, 4);
        await tester.pumpAndSettle();

        await tester.tap(find.text('1–2 times a week'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Wine'));
        await tester.pumpAndSettle();
        expect(find.text('PARAMETERS // SERVING VOLUME'), findsOneWidget);
        await tester.tap(find.text('150 ml (glass)'));
        await tester.pumpAndSettle();

        // Enter comment -> Clear text appears -> tap Clear triggers immediate clear + expressive 280ms coral flash
        vault.saveAnamnesis('alcohol_comment', 'Old note');
        final commentField = find.descendant(
          of: find.byKey(const Key('alc_comment_input')),
          matching: find.byType(TextField),
        );
        await tester.ensureVisible(commentField);
        await tester.enterText(commentField, 'Weekend dinner');
        await tester.pumpAndSettle();
        expect(find.text('Clear text'), findsOneWidget);

        await tester.tap(find.text('Clear text'));
        await tester.pump(const Duration(milliseconds: 20));
        // Text & Vault cleared immediately without delaying cleanup for the animation
        expect(find.widgetWithText(TextField, 'Weekend dinner'), findsNothing);
        expect(vault.getSystemContext('global')['alcohol_comment'], isNull);

        // Flash halo is bright around Clear text right after tap
        final flashDecorated = tester.widget<Container>(
          find
              .descendant(
                of: find.byType(AnamnesisClearFlashButton),
                matching: find.byType(Container),
              )
              .first,
        );
        final flashDeco = flashDecorated.decoration! as BoxDecoration;
        expect(flashDeco.boxShadow!.single.color.a, greaterThan(0.45));
        expect(flashDeco.boxShadow!.single.blurRadius, 20.0);

        // Settles and hides cleanly when text is empty
        await tester.pumpAndSettle();
        expect(find.text('Clear text'), findsNothing);

        // Save/Clear gating & no false flash when disabled
        int saveCount = 0;
        int clearCount = 0;
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: AnamnesisObsidianSaveClearRow(
                saveLabel: 'SAVE & COLLAPSE',
                canSave: false,
                showClear: false,
                onSave: () => saveCount++,
                onClear: () => clearCount++,
              ),
            ),
          ),
        );
        await tester.tap(find.text('SAVE & COLLAPSE'));
        expect(saveCount, 0);
        expect(clearCount, 0);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4. Card 6 Sleep & Recovery (360x640 compact + keyboard): auto-scrolls to first off-screen error and completes with zero overflow',
      (tester) async {
        tester.view.physicalSize = const Size(360, 640);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());
        addTearDown(() => tester.view.resetDevicePixelRatio());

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
        _jumpToPage(tester, 6);
        await tester.pumpAndSettle();

        final scrollable = tester.state<ScrollableState>(
          find
              .descendant(
                of: find.byType(AnamnesisObsidianStepContainer),
                matching: find.byType(Scrollable),
              )
              .first,
        );
        scrollable.position.jumpTo(scrollable.position.maxScrollExtent);
        await tester.pump();
        final pixelsBefore = scrollable.position.pixels;
        expect(pixelsBefore, greaterThan(200));

        // Tap pinned NEXT while scrolled to bottom -> scrolls up cleanly to first error (Sleep duration)
        await tester.tap(find.byKey(const Key('sleep_next_button')));
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('sleep_duration_error_badge')), findsOneWidget);
        expect(scrollable.position.pixels, lessThan(pixelsBefore));
        expect(tester.takeException(), isNull);

        // Complete Card 6 -> advances cleanly to Card 7
        await tester.tap(find.text('7–8 hours'));
        await tester.ensureVisible(find.text('Great'));
        await tester.tap(find.text('Great'));
        await tester.ensureVisible(find.text('None of the above'));
        await tester.tap(find.text('None of the above'));
        await tester.ensureVisible(find.text('Regular schedule'));
        await tester.tap(find.text('Regular schedule'));
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('sleep_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('Your Diet'), findsOneWidget);
        expect(tester.takeException(), isNull);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '5. Card 3 Nicotine regression: Cigarettes without quantity proceeds when tenure/frequency present; Cigarettes + Vape simultaneous panels, toggle/deselect cleanup & restore',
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

        // Select Conventional cigarettes + Vape simultaneously in Regularly
        await tester.tap(find.text('Conventional cigarettes'));
        await tester.tap(find.text('E-cigarettes / vape'));
        await tester.pumpAndSettle();

        // In Regularly, only '4–6 days a week' and 'Daily' frequencies exist, and Cigarettes per day is mandatory
        expect(find.text('Less than 1 day a month'), findsNothing);
        expect(find.text('1–3 days a month'), findsNothing);
        expect(find.text('1–3 days a week'), findsNothing);
        expect(find.text('1–4 days a week'), findsNothing);
        expect(find.text('4–6 days a week'), findsOneWidget);
        expect(find.text('Daily'), findsOneWidget);

        expect(
          find.text('PARAMETERS // INTAKE QUANTITIES'),
          findsOneWidget,
        );
        expect(find.text('Cigarettes per day:'), findsOneWidget);
        expect(find.text('Vape nicotine type:'), findsOneWidget);

        // Omitting duration for Cigarettes must block & highlight cigarette tenure
        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.text('Select duration for «Conventional cigarettes»'),
          findsOneWidget,
        );

        // Pick durations for both + Daily frequency, intentionally omitting Cigarettes per day -> blocked!
        await tester.ensureVisible(find.text('1–3 years').first);
        await tester.tap(find.text('1–3 years').first);
        await tester.ensureVisible(find.text('1–3 years').last);
        await tester.tap(find.text('1–3 years').last);
        await tester.ensureVisible(find.text('Daily'));
        await tester.tap(find.text('Daily'));
        await tester.pumpAndSettle();

        expect(find.text('PARAMETERS // INTAKE QUANTITIES'), findsOneWidget);

        // Missing Cigarettes per day on Regular + Daily must block transition, flash coral border & show REQUIRED // ENTER VALUE (zero HUD banner)
        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pump(const Duration(milliseconds: 15));
        expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);
        expect(
          find.byKey(const Key('nic_cigarettes_per_day_error_badge')),
          findsOneWidget,
        );
        expect(find.text('REQUIRED // ENTER VALUE'), findsOneWidget);
        final qtyBoxFinder = find.ancestor(
          of: find.text('Cigarettes per day:'),
          matching: find.byType(AnamnesisInlineValidationBox),
        );
        final peakQtyDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: qtyBoxFinder,
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect(peakQtyDeco.boxShadow!.single.color.a, greaterThan(0.42));
        expect(peakQtyDeco.boxShadow!.single.blurRadius, greaterThanOrEqualTo(18.0));

        await tester.pumpAndSettle();
        final calmQtyDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: qtyBoxFinder,
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect(calmQtyDeco.boxShadow!.single.color.a, closeTo(0.18, 0.02));
        expect(calmQtyDeco.boxShadow!.single.blurRadius, closeTo(10.0, 0.1));

        // Selecting '6–10' clears inline error; Vape remains optional and NEXT succeeds cleanly
        await tester.ensureVisible(find.text('6–10').first);
        await tester.tap(find.text('6–10').first);
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('nic_cigarettes_per_day_error_badge')),
          findsNothing,
        );

        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 04 / 16 :: ALCOHOL'), findsOneWidget);
        expect(vault.getSystemContext('global')['nicotine_status'], 'Regular');
        expect(
          vault.getSystemContext('global')['nicotine_products'],
          ['Conventional cigarettes', 'E-cigarettes / vape'],
        );
        expect(
          vault.getSystemContext('global')['nicotine_quantities'],
          {'cigarettes_per_day': '6–10'},
        );

        // Now go back, enter sub-step 1, pick Salt nicotine for Vape, then uncheck Cigarettes -> Cigarettes qty removed & Vape survives
        await tester.tap(find.byTooltip('Back'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Regularly'));
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('Salt nicotine'));
        await tester.tap(find.text('Salt nicotine'));
        await tester.ensureVisible(find.text('Conventional cigarettes'));
        await tester.tap(find.text('Conventional cigarettes'));
        await tester.pumpAndSettle();
        expect(find.text('Cigarettes per day:'), findsNothing);
        expect(find.text('Vape nicotine type:'), findsOneWidget);

        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(
          vault.getSystemContext('global')['nicotine_quantities'],
          {'vape_nicotine_type': 'Salt nicotine'},
        );

        // Cold restore in a new Vault instance preserves saved Nicotine answers
        final vault2 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault2.initFuture;
        expect(vault2.getSystemContext('global')['nicotine_status'], 'Regular');
        expect(
          vault2.getSystemContext('global')['nicotine_quantities'],
          {'vape_nicotine_type': 'Salt nicotine'},
        );

        vault2.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '5b. Card 3 Nicotine Occasionally vs Regularly rules: Regularly requires Cigarettes per day for both 4–6 days a week and Daily; Occasionally shows 1–4 days a week, hides Cigarettes per day, and switching cleans incompatible state',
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

        // 1. Regularly: only '4–6 days a week' and 'Daily' are displayed; both require Cigarettes per day
        await tester.tap(find.text('Regularly'));
        await tester.pumpAndSettle();
        expect(find.text('Less than 1 day a month'), findsNothing);
        expect(find.text('1–3 days a month'), findsNothing);
        expect(find.text('1–3 days a week'), findsNothing);
        expect(find.text('1–4 days a week'), findsNothing);
        expect(find.text('4–6 days a week'), findsOneWidget);
        expect(find.text('Daily'), findsOneWidget);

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

        // Switching to '4–6 days a week' in Regularly STILL requires Cigarettes per day
        await tester.ensureVisible(find.text('4–6 days a week'));
        await tester.tap(find.text('4–6 days a week'));
        await tester.pumpAndSettle();
        expect(
          find.text('PARAMETERS // INTAKE QUANTITIES'),
          findsOneWidget,
        );

        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 03 / 16 :: NICOTINE'), findsOneWidget);
        expect(
          find.byKey(const Key('nic_cigarettes_per_day_error_badge')),
          findsOneWidget,
        );

        // Select '11–20' cigarettes per day -> advances cleanly
        await tester.ensureVisible(find.text('11–20'));
        await tester.tap(find.text('11–20'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 04 / 16 :: ALCOHOL'), findsOneWidget);
        expect(vault.getSystemContext('global')['nicotine_status'], 'Regular');
        expect(
          vault.getSystemContext('global')['nicotine_current_frequency'],
          '4–6 days a week',
        );
        expect(
          vault.getSystemContext('global')['nicotine_quantities'],
          {'cigarettes_per_day': '11–20'},
        );

        // 2. Switch to Occasionally -> incompatible frequency ('4–6 days a week') and 'cigarettes_per_day' are cleared;
        // UI shows 'Less than 1 day a month', '1–3 days a month', '1–4 days a week', and hides '4–6 days a week', 'Daily', and 'Cigarettes per day:'
        await tester.tap(find.byTooltip('Back'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Occasionally'));
        await tester.pumpAndSettle();

        expect(find.text('Less than 1 day a month'), findsOneWidget);
        expect(find.text('1–3 days a month'), findsOneWidget);
        expect(find.text('1–4 days a week'), findsOneWidget);
        expect(find.text('1–3 days a week'), findsNothing);
        expect(find.text('4–6 days a week'), findsNothing);
        expect(find.text('Daily'), findsNothing);
        expect(find.text('Cigarettes per day:'), findsNothing);

        // Tapping NEXT before picking an Occasional frequency blocks with frequency error (proving old '4–6 days a week' was cleared)
        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('nic_freq_error_badge')), findsOneWidget);

        await tester.ensureVisible(find.text('1–4 days a week'));
        await tester.tap(find.text('1–4 days a week'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 04 / 16 :: ALCOHOL'), findsOneWidget);
        expect(vault.getSystemContext('global')['nicotine_status'], 'Occasional');
        expect(
          vault.getSystemContext('global')['nicotine_current_frequency'],
          '1–4 days a week',
        );
        expect(
          vault.getSystemContext('global')['nicotine_freq'],
          '1–4 days a week',
        );
        expect(vault.getSystemContext('global')['nicotine_quantities'], isNull);

        // 3. Switch back from Occasionally ('1–4 days a week') to Regularly -> incompatible '1–4 days a week' is cleared
        await tester.tap(find.byTooltip('Back'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Regularly'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('nic_freq_error_badge')), findsOneWidget);

        // 4. Former smoker with Conventional cigarettes -> original rule (quit_when required, no Cigarettes per day, nicotine_quantities cleared)
        await tester.tap(find.byTooltip('Back'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Former smoker / user'));
        await tester.pumpAndSettle();
        expect(find.text('Cigarettes per day:'), findsNothing);
        await tester.ensureVisible(find.text('1–5 years ago'));
        await tester.tap(find.text('1–5 years ago'));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('nicotine_next_button')));
        await tester.pumpAndSettle();
        expect(vault.getSystemContext('global')['nicotine_status'], 'Quit');
        expect(
          vault.getSystemContext('global')['nicotine_quit_when'],
          '1–5 years ago',
        );
        expect(vault.getSystemContext('global')['nicotine_quantities'], isNull);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '6. Card 5 Special Factors regression: multi-select updates shared Last Exposure summary, deselecting & cold restore preserve answers cleanly',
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
        _jumpToPage(tester, 5);
        await tester.pumpAndSettle();

        // Select multiple factors -> shared subpanel opens right below substances and lists ALL selected factors
        await tester.tap(find.text('Cannabis / Marijuana'));
        await tester.tap(find.text('Stimulants'));
        await tester.tap(find.text('Non-prescribed opioids'));
        await tester.pumpAndSettle();

        expect(find.text('PARAMETERS // LAST EXPOSURE (SHARED)'), findsOneWidget);
        expect(
          find.text(
            'Applies to selected (3): Cannabis / Marijuana, Stimulants, Non-prescribed opioids',
          ),
          findsOneWidget,
        );

        // Deselect Stimulants -> shared subpanel stays open and reflects remaining 2 factors
        await tester.tap(find.text('Stimulants'));
        await tester.pumpAndSettle();
        expect(
          find.text(
            'Applies to selected (2): Cannabis / Marijuana, Non-prescribed opioids',
          ),
          findsOneWidget,
        );

        // Select shared last use + note -> Next saves cleanly
        await tester.ensureVisible(find.text('7 days to 1 month ago'));
        await tester.tap(find.text('7 days to 1 month ago'));
        final noteField = find.descendant(
          of: find.byKey(const Key('spec_notes_input')),
          matching: find.byType(TextField),
        );
        await tester.ensureVisible(noteField);
        await tester.enterText(noteField, 'Post-surgery analgesia');
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('spec_factors_next_button')));
        await tester.pumpAndSettle();

        expect(find.text('STEP 06 / 16 :: SLEEP & RECOVERY'), findsOneWidget);
        expect(
          vault.getSystemContext('global')['substance_types'],
          ['Cannabis / Marijuana', 'Non-prescribed opioids'],
        );
        expect(
          vault.getSystemContext('global')['substance_last_use'],
          '7 days to 1 month ago',
        );
        expect(
          vault.getSystemContext('global')['substance_notes'],
          'Post-surgery analgesia',
        );

        // Cold restore in a fresh AnamnesisScreen restores both selected factors, shared last use & notes
        await tester.pumpWidget(
          _buildTestApp(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
          ),
        );
        await tester.pumpAndSettle();
        _jumpToPage(tester, 5);
        await tester.pumpAndSettle();
        expect(
          find.text(
            'Applies to selected (2): Cannabis / Marijuana, Non-prescribed opioids',
          ),
          findsOneWidget,
        );
        expect(
          find.widgetWithText(TextField, 'Post-surgery analgesia'),
          findsOneWidget,
        );

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '7. Unified AnamnesisErrorFrame coral flash applies to Bio Profile as well (52%/20px peak -> 18%/10px calm -> 200ms reset)',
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
        _jumpToPage(tester, 1);
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('bio_profile_gender_male')));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pump(const Duration(milliseconds: 10));

        final peakAgeDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: find.byKey(const Key('bio_profile_age_input')),
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect(peakAgeDeco.boxShadow!.single.color.a, greaterThan(0.42));
        expect(peakAgeDeco.boxShadow!.single.blurRadius, greaterThanOrEqualTo(18.0));

        await tester.pumpAndSettle();
        final calmAgeDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: find.byKey(const Key('bio_profile_age_input')),
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect(calmAgeDeco.boxShadow!.single.color.a, closeTo(0.18, 0.02));
        expect(calmAgeDeco.boxShadow!.single.blurRadius, closeTo(10.0, 0.1));

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
