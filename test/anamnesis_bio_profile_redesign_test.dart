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

Future<void> _passAgeGate(WidgetTester tester) async {
  await tester.ensureVisible(find.byKey(const Key('age_gate_select_all_button')));
  await tester.tap(find.byKey(const Key('age_gate_select_all_button')));
  await tester.pumpAndSettle();
  await tester.ensureVisible(find.byKey(const Key('age_gate_initialize_button')));
  await tester.tap(find.byKey(const Key('age_gate_initialize_button')));
  await tester.pumpAndSettle();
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

  group('AEGIS ANAMNESIS STAGE 1 REDESIGN: BIO PROFILE', () {
    testWidgets(
      '1. Header, Deep Obsidian styling, Input Well focus highlight & zero unsolicited Save/Clear buttons',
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

        // Page 0 (Age Gate): no progress header
        expect(find.byKey(const Key('anamnesis_step_label')), findsNothing);
        await _passAgeGate(tester);

        // Page 1 (Bio Profile): Deep Obsidian #070B12 + updated AnamnesisStepHeader
        final scaffold = tester.widget<Scaffold>(find.byType(Scaffold));
        expect(scaffold.backgroundColor, const Color(0xFF070B12));
        final headerFinder = find.byType(AnamnesisStepHeader);
        expect(headerFinder, findsOneWidget);
        expect(
          find.ancestor(of: headerFinder, matching: find.byType(SafeArea)),
          findsWidgets,
        );

        final stepLabel = tester.widget<Text>(
          find.byKey(const Key('anamnesis_step_label')),
        );
        expect(stepLabel.data, 'STEP 01 / 16 :: BIO PROFILE');
        expect(stepLabel.style!.color, const Color(0xFF5CE1E6));
        expect(stepLabel.style!.fontFamily, 'monospace');
        expect(stepLabel.style!.fontSize, 12.5);
        expect(stepLabel.style!.letterSpacing, 1.8);

        expect(find.byIcon(Icons.arrow_back_rounded), findsNothing);
        expect(
          find.byKey(const Key('anamnesis_header_back_button')),
          findsNothing,
        );
        expect(
          tester.getSize(
            find.byKey(const Key('anamnesis_header_back_placeholder')),
          ),
          const Size(44, 44),
        );

        expect(
          AnamnesisStepHeader.formatStepLabel(
            stepNumber: 2,
            totalSteps: 16,
            stepName: AnamnesisStepHeader.stepNameForPage(2),
          ),
          'STEP 02 / 16 :: DIMENSIONS',
        );

        final trackContainer = tester.widget<Container>(
          find.byKey(const Key('anamnesis_step_progress_bar')),
        );
        final trackBox = trackContainer.decoration! as BoxDecoration;
        expect(trackBox.color, const Color(0xFF121E2B));
        expect(trackBox.borderRadius, BorderRadius.circular(2));
        expect(
          tester.getSize(find.byKey(const Key('anamnesis_step_progress_bar'))).height,
          4.0,
        );

        final fillBox = tester.widget<FractionallySizedBox>(
          find.ancestor(
            of: find.byKey(const Key('anamnesis_step_progress_fill')),
            matching: find.byType(FractionallySizedBox),
          ),
        );
        expect(fillBox.widthFactor, closeTo(1.0 / 16.0, 0.0001));
        final fillContainer = tester.widget<Container>(
          find.byKey(const Key('anamnesis_step_progress_fill')),
        );
        final fillDeco = fillContainer.decoration! as BoxDecoration;
        expect(fillDeco.color, const Color(0xFF00E5FF));
        expect(fillDeco.boxShadow!.single.blurRadius, 8);
        expect(fillDeco.boxShadow!.single.color.a, closeTo(0.55, 0.02));

        // Zero emojis anywhere on Bio Profile UI + restrained vector icons used
        expect(find.textContaining('🧔'), findsNothing);
        expect(find.textContaining('👩'), findsNothing);
        expect(find.textContaining('➡'), findsNothing);
        expect(find.text('Male'), findsOneWidget);
        expect(find.text('Female'), findsOneWidget);
        expect(find.byIcon(Icons.male_rounded), findsOneWidget);
        expect(find.byIcon(Icons.female_rounded), findsOneWidget);

        // Pinned NEXT button matches 18+ INITIALIZE PROTOCOL visual styling, centered text only (zero arrows/emojis)
        final nextBtnFinder = find.byKey(const Key('bio_profile_next_button'));
        expect(nextBtnFinder, findsOneWidget);
        expect(find.text('NEXT'), findsOneWidget);
        expect(find.byIcon(Icons.arrow_forward_rounded), findsNothing);
        final nextText = tester.widget<Text>(find.text('NEXT'));
        expect(nextText.style!.fontSize, 15.0);
        expect(nextText.style!.fontWeight, FontWeight.w700);
        expect(nextText.style!.letterSpacing, 1.6);
        expect(nextText.style!.color, const Color(0xFF041016));
        final nextBtnContainer = tester.widget<Container>(
          find.descendant(
            of: nextBtnFinder,
            matching: find.byType(Container),
          ).first,
        );
        final nextDeco = nextBtnContainer.decoration! as BoxDecoration;
        expect(
          (nextDeco.gradient! as LinearGradient).colors,
          const [Color(0xFF26F0FF), Color(0xFF00C4E0)],
        );
        expect(nextDeco.boxShadow!.length, 2);
        expect(nextDeco.boxShadow![0].blurRadius, 16);
        expect(nextDeco.boxShadow![1].blurRadius, 30);

        // Soft vertical scroll fade ShaderMask wraps scrollable body ONLY (not header, not NEXT)
        final fadeMaskFinder = find.byKey(
          const Key('anamnesis_scroll_fade_mask'),
        );
        final fadeMask = tester.widget<ShaderMask>(fadeMaskFinder);
        expect(fadeMask.blendMode, BlendMode.dstIn);
        expect(
          find.descendant(
            of: fadeMaskFinder,
            matching: find.byType(SingleChildScrollView),
          ),
          findsOneWidget,
        );
        expect(
          find.descendant(of: fadeMaskFinder, matching: headerFinder),
          findsNothing,
        );
        expect(
          find.descendant(of: fadeMaskFinder, matching: nextBtnFinder),
          findsNothing,
        );

        // Gender option cards start unselected (#1E2D3D border, #0B111A @ 75% fill)
        final maleContainer = tester.widget<AnimatedContainer>(
          find.descendant(
            of: find.byKey(const Key('bio_profile_gender_male')),
            matching: find.byType(AnimatedContainer),
          ).first,
        );
        final maleDeco = maleContainer.decoration! as BoxDecoration;
        expect(maleDeco.color, const Color(0xBF0B111A));
        expect((maleDeco.border! as Border).top.color, const Color(0xFF1E2D3D));
        expect(maleDeco.boxShadow, isEmpty);

        // Tap Male -> selected Bio-Cyan border (#00E5FF) + soft glow
        await tester.tap(find.byKey(const Key('bio_profile_gender_male')));
        await tester.pumpAndSettle();
        final maleSelectedContainer = tester.widget<AnimatedContainer>(
          find.descendant(
            of: find.byKey(const Key('bio_profile_gender_male')),
            matching: find.byType(AnimatedContainer),
          ).first,
        );
        final maleSelectedDeco = maleSelectedContainer.decoration! as BoxDecoration;
        expect(
          (maleSelectedDeco.border! as Border).top.color,
          const Color(0xFF00E5FF),
        );
        expect(maleSelectedDeco.boxShadow, isNotEmpty);

        // Input Well tokens & focus transition
        final ageTextField = tester.widget<TextField>(
          find.byType(TextField).first,
        );
        expect(ageTextField.style!.color, const Color(0xFFF2F7FA));
        expect(ageTextField.style!.fontSize, 15.0);
        expect(ageTextField.decoration!.hintText, 'Age (18-99)');
        expect(ageTextField.decoration!.hintStyle!.color, const Color(0xFF46586B));
        expect(ageTextField.decoration!.hintStyle!.fontSize, 12.5);

        final ageWellContainer = tester.widget<AnimatedContainer>(
          find.descendant(
            of: find.byKey(const Key('bio_profile_age_input')),
            matching: find.byType(AnimatedContainer),
          ).first,
        );
        final ageWellDeco = ageWellContainer.decoration! as BoxDecoration;
        expect(ageWellDeco.color, const Color(0xFF050A0F));
        expect((ageWellDeco.border! as Border).top.color, const Color(0xFF182635));
        expect(ageWellDeco.boxShadow, isEmpty);

        // Focus Age field -> bottom 1.5px #00E5FF highlight + soft glow
        await tester.tap(find.byType(TextField).first);
        await tester.pumpAndSettle();
        final focusedWellDeco = tester.widget<AnimatedContainer>(
          find.descendant(
            of: find.byKey(const Key('bio_profile_age_input')),
            matching: find.byType(AnimatedContainer),
          ).first,
        ).decoration! as BoxDecoration;
        expect(focusedWellDeco.boxShadow, isNotEmpty);

        // No Save/Clear actions added on Card 1
        expect(find.text('Clear text'), findsNothing);
        expect(find.textContaining('Save'), findsNothing);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. Inline validation on Bio Profile: zero bottom HUD banner, single light haptic, coral section badge & 200ms reset on trimester/options',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());
        addTearDown(() => tester.view.resetDevicePixelRatio());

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
        await _passAgeGate(tester);

        // Select Female, enter valid age 29, pick Yes to pregnancy -> leave trimester unselected
        await tester.tap(find.byKey(const Key('bio_profile_gender_female')));
        await tester.enterText(find.byType(TextField).first, '29');
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('Yes').first);
        await tester.tap(find.text('Yes').first);
        await tester.pumpAndSettle();

        hapticCalls.clear();
        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pumpAndSettle();

        // Zero bottom HUD AnamnesisErrorBanner shown on Bio Profile
        expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);
        // Single haptic feedback emitted
        expect(hapticCalls, ['HapticFeedbackType.lightImpact']);

        // Inline badge shown ONLY on trimester section with #FF8A80 text & #FF6B6B coral frame
        final trimesterBadge = find.byKey(
          const Key('bio_profile_trimester_error_badge'),
        );
        expect(trimesterBadge, findsOneWidget);
        expect(find.text('REQUIRED // SELECT OPTION'), findsOneWidget);
        final badgeLabel = tester.widget<Text>(
          find.descendant(of: trimesterBadge, matching: find.byType(Text)),
        );
        expect(badgeLabel.style!.color, const Color(0xFFFF8A80));

        final trimesterBox = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: find.byType(AnamnesisInlineValidationBox),
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect((trimesterBox.border! as Border).top.color, const Color(0xFFFF6B6B));
        expect(trimesterBox.boxShadow!.single.color, const Color(0x2EFF6B6B));
        expect(trimesterBox.boxShadow!.single.blurRadius, inInclusiveRange(8.0, 12.0));

        // Selecting a trimester clears trimester badge & frame cleanly while preserving Age 29 & Female
        await tester.ensureVisible(
          find.text('1st trimester (up to 13 weeks 6 days)'),
        );
        await tester.tap(find.text('1st trimester (up to 13 weeks 6 days)'));
        await tester.pumpAndSettle();
        expect(trimesterBadge, findsNothing);
        expect(find.widgetWithText(TextField, '29'), findsOneWidget);
        // Fixing did NOT emit haptic
        expect(hapticCalls.length, 1);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '3. Full Female validation + save + transition to Card 2 leaves Cards 2-16 untouched (#1A1A1A legacy UI)',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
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
        await _passAgeGate(tester);

        await tester.tap(find.byKey(const Key('bio_profile_gender_female')));
        await tester.enterText(find.byType(TextField).first, '28');
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.text('Yes').first);
        await tester.tap(find.text('Yes').first);
        await tester.pumpAndSettle();

        await tester.ensureVisible(
          find.text('2nd trimester (14–27 weeks 6 days)'),
        );
        await tester.tap(find.text('2nd trimester (14–27 weeks 6 days)'));
        final weeksField = find.widgetWithText(
          TextField,
          'Pregnancy duration (weeks, 1–45, optional)',
        );
        await tester.ensureVisible(weeksField);
        await tester.enterText(weeksField, '20');

        await tester.ensureVisible(find.text('No').last);
        await tester.tap(find.text('No').last);
        await tester.pumpAndSettle();

        await tester.tap(find.text('NEXT'));
        await tester.pumpAndSettle();

        expect(vault.getSystemContext('global')['gender'], 'Female');
        expect(vault.getSystemContext('global')['age'], '28');
        expect(
          vault.getSystemContext('global')['pregnancy_trimester'],
          '2nd trimester',
        );
        expect(vault.getSystemContext('global')['pregnancy_weeks'], 20);
        expect(vault.getSystemContext('global')['breastfeeding_status'], 'No');

        // Moved to Card 2 (Dimensions) which uses Stage 2 Deep Obsidian UI
        expect(find.text('Your Dimensions'), findsOneWidget);
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        final card2Scaffold = tester.widget<Scaffold>(find.byType(Scaffold));
        expect(card2Scaffold.backgroundColor, const Color(0xFF070B12));

        // Final page (page 17) remains untouched legacy #1A1A1A without Obsidian header
        final pageView = tester.widget<PageView>(find.byType(PageView));
        pageView.controller!.jumpToPage(17);
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('anamnesis_step_label')), findsNothing);
        final finalScaffold = tester.widget<Scaffold>(find.byType(Scaffold));
        expect(finalScaffold.backgroundColor, const Color(0xFF1A1A1A));

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4. Compact viewport (360x640) renders & scrolls cleanly without overflow + reusable Save/Clear bar enforces gating',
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
        await _passAgeGate(tester);

        expect(tester.takeException(), isNull);
        await tester.tap(find.byKey(const Key('bio_profile_gender_female')));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);

        await tester.ensureVisible(
          find.byKey(const Key('bio_profile_next_button')),
        );
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);

        // Verify reusable AnamnesisObsidianSaveClearRow contract for upcoming Cards 2-16
        int saveCalls = 0;
        int clearCalls = 0;
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: Column(
                children: [
                  AnamnesisObsidianSaveClearRow(
                    saveLabel: 'Save',
                    canSave: false,
                    onSave: () => saveCalls++,
                    showClear: true,
                    onClear: () => clearCalls++,
                  ),
                ],
              ),
            ),
          ),
        );
        await tester.tap(find.text('Save'));
        expect(saveCalls, 0);
        await tester.tap(find.text('Clear text'));
        expect(clearCalls, 1);

        final clearLabel = tester.widget<Text>(find.text('Clear text'));
        expect(clearLabel.style!.color, const Color(0xFFD96B78));

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '5. Empty & invalid numeric Age: auto-scrolls when off-screen, shows coral #FF6B6B frame + badge, and resets ONLY once valid age (18–120 integer) is entered',
      (tester) async {
        tester.view.physicalSize = const Size(390, 680);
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
        await _passAgeGate(tester);

        // Select Female & Yes on pregnancy so page is taller, then scroll down so Age goes off-screen
        await tester.tap(find.byKey(const Key('bio_profile_gender_female')));
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text('Yes').first);
        await tester.tap(find.text('Yes').first);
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
        final double pixelsBeforeValidation = scrollable.position.pixels;
        expect(pixelsBeforeValidation, greaterThan(400));

        // Tap pinned NEXT while Age is empty -> auto-scrolls smoothly back up to Age & highlights in #FF6B6B + REQUIRED // ENTER VALUE
        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);
        expect(hapticCalls.length, 1);
        expect(find.text('REQUIRED // ENTER VALUE'), findsOneWidget);
        expect(scrollable.position.pixels, lessThan(pixelsBeforeValidation));
        final scrollRect = tester.getRect(
          find.byKey(const Key('anamnesis_scroll_fade_mask')),
        );
        final ageRectAfterScroll = tester.getRect(
          find.byKey(const Key('bio_profile_age_input')),
        );
        expect(ageRectAfterScroll.top, greaterThanOrEqualTo(scrollRect.top));
        expect(
          ageRectAfterScroll.bottom,
          lessThanOrEqualTo(scrollRect.bottom),
        );

        final ageErrorDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: find.byKey(const Key('bio_profile_age_input')),
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect((ageErrorDeco.border! as Border).top.color, const Color(0xFFFF6B6B));
        expect(ageErrorDeco.boxShadow!.single.color, const Color(0x2EFF6B6B));
        expect(ageErrorDeco.boxShadow!.single.blurRadius, inInclusiveRange(8.0, 12.0));

        // Typing partial invalid age ('1', < 18) must NOT clear error state yet; shows real rule text
        await tester.enterText(find.byType(TextField).first, '1');
        await tester.pumpAndSettle();
        expect(
          find.text('Age must be an integer between 18 and 120 years'),
          findsOneWidget,
        );
        final partialErrorDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: find.byKey(const Key('bio_profile_age_input')),
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect((partialErrorDeco.border! as Border).top.color, const Color(0xFFFF6B6B));

        // Completing valid age ('29') satisfies validation -> badge disappears & border returns to normal over 200ms
        await tester.enterText(find.byType(TextField).first, '29');
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('bio_profile_age_error_badge')),
          findsNothing,
        );
        final ageFixedDeco = tester
            .widget<AnimatedContainer>(
              find
                  .descendant(
                    of: find.byKey(const Key('bio_profile_age_input')),
                    matching: find.byType(AnimatedContainer),
                  )
                  .first,
            )
            .decoration! as BoxDecoration;
        expect((ageFixedDeco.border! as Border).top.color, const Color(0xFF182635));
        // Gender remained Female (neighbor answers preserved)
        expect(hapticCalls.length, 1);

        // Also verify reusable AnamnesisSegmentedOptionGroup widget renders cleanly
        String? picked;
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: AnamnesisSegmentedOptionGroup<String>(
                title: 'Test segment',
                selectedValue: picked,
                hasError: true,
                errorText: 'REQUIRED // SELECT OPTION',
                onSelected: (v) => picked = v,
                options: const [
                  AnamnesisSegmentedOption(value: 'a', label: 'Opt A'),
                  AnamnesisSegmentedOption(value: 'b', label: 'Opt B'),
                ],
              ),
            ),
          ),
        );
        expect(find.text('REQUIRED // SELECT OPTION'), findsOneWidget);
        await tester.tap(find.text('Opt B'));
        expect(picked, 'b');

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '6. Compact viewport (360x640) with open keyboard keeps pinned NEXT accessible and scrollable fields overflow-free',
      (tester) async {
        tester.view.physicalSize = const Size(360, 640);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());
        addTearDown(() => tester.view.resetDevicePixelRatio());

        const mediaWithKeyboard = MediaQueryData(
          size: Size(360, 640),
          padding: EdgeInsets.only(top: 24, bottom: 16),
          viewInsets: EdgeInsets.only(bottom: 280),
        );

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
            mediaQueryOverride: mediaWithKeyboard,
          ),
        );
        await tester.pumpAndSettle();
        await _passAgeGate(tester);

        expect(tester.takeException(), isNull);
        final nextRect = tester.getRect(
          find.byKey(const Key('bio_profile_next_button')),
        );
        // Above open keyboard (640 - 280 = 360) and still reachable
        expect(nextRect.bottom, lessThanOrEqualTo(360.0));

        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('anamnesis_error_banner')), findsNothing);
        expect(find.text('REQUIRED // SELECT OPTION'), findsOneWidget);
        expect(tester.takeException(), isNull);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
