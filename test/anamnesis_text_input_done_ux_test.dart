import 'package:flutter/material.dart';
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
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('AEGIS UNIVERSAL TEXT INPUT UX: DONE & KEYBOARD DISMISS', () {
    testWidgets(
      '1. Single-line & numeric fields (Cards 1 & 10) use TextInputAction.done, hide no duplicate DONE button, unfocus cleanly & preserve text',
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

        // Card 1 Bio Profile: numeric Age field
        _jumpToPage(tester, 1);
        await tester.pumpAndSettle();

        final ageFieldFinder = find.descendant(
          of: find.byKey(const Key('bio_profile_age_input')),
          matching: find.byType(TextField),
        );
        final TextField ageTextField = tester.widget<TextField>(ageFieldFinder);
        expect(ageTextField.textInputAction, TextInputAction.done);
        expect(
          ageTextField.keyboardType,
          const TextInputType.numberWithOptions(decimal: true),
        );

        await tester.ensureVisible(ageFieldFinder);
        await tester.tap(ageFieldFinder);
        await tester.pumpAndSettle();
        expect(ageTextField.focusNode!.hasFocus, isTrue);
        // No duplicate UI DONE button for single-line / numeric field
        expect(find.text('DONE'), findsNothing);

        await tester.enterText(ageFieldFinder, '34');
        await tester.testTextInput.receiveAction(TextInputAction.done);
        await tester.pumpAndSettle();

        expect(ageTextField.focusNode!.hasFocus, isFalse);
        expect(ageTextField.controller!.text, '34');

        // Re-tap allows continuing editing
        await tester.tap(ageFieldFinder);
        await tester.pumpAndSettle();
        expect(ageTextField.focusNode!.hasFocus, isTrue);

        // Card 10 Work single-line Occupation field
        _jumpToPage(tester, 10);
        await tester.pumpAndSettle();
        final occFinder = find.byType(TextField).first;
        final occField = tester.widget<TextField>(occFinder);
        expect(occField.textInputAction, TextInputAction.done);
        await tester.tap(occFinder);
        await tester.pumpAndSettle();
        expect(find.text('DONE'), findsNothing);
        await tester.enterText(occFinder, 'Surgeon');
        await tester.testTextInput.receiveAction(TextInputAction.done);
        await tester.pumpAndSettle();
        expect(occField.focusNode!.hasFocus, isFalse);
        expect(occField.controller!.text, 'Surgeon');

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '2. Multiline obsidian fields (Card 10 notes on 360x640): compact DONE visible ONLY while editing, keeps newlines, dismisses keyboard & coexists with Clear text',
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

        _jumpToPage(tester, 10);
        await tester.pumpAndSettle();

        // Initially DONE is hidden
        expect(find.text('DONE'), findsNothing);

        final notesFinder = find.byType(TextField).at(1);
        final notesField = tester.widget<TextField>(notesFinder);
        expect(notesField.textInputAction, TextInputAction.newline);

        await tester.ensureVisible(notesFinder);
        await tester.tap(notesFinder);
        await tester.pumpAndSettle();

        expect(notesField.focusNode!.hasFocus, isTrue);
        expect(find.text('DONE'), findsOneWidget);

        // Verify Deep Obsidian / Bio-Cyan styling of DONE
        final doneText = tester.widget<Text>(find.text('DONE'));
        expect(doneText.style!.color, const Color(0xFFE6FCFF));

        // Multiline text with newlines + Clear text visible simultaneously with ZERO overflow
        await tester.enterText(notesFinder, 'Line 1\nLine 2');
        await tester.pumpAndSettle();
        expect(find.text('Clear text'), findsOneWidget);
        expect(find.text('DONE'), findsOneWidget);
        expect(tester.takeException(), isNull);

        // Tap DONE -> unfocuses, hides DONE, preserves text & newlines, does NOT save to Vault
        await tester.ensureVisible(find.text('DONE'));
        await tester.tap(find.text('DONE'));
        await tester.pumpAndSettle();
        expect(notesField.focusNode!.hasFocus, isFalse);
        expect(find.text('DONE'), findsNothing);
        expect(notesField.controller!.text, 'Line 1\nLine 2');
        expect(vault.getSystemContext('global')['user_text_work'], isNull);

        // Clear text still works cleanly
        await tester.ensureVisible(find.text('Clear text'));
        await tester.tap(find.text('Clear text'));
        await tester.pumpAndSettle();
        expect(notesField.controller!.text, '');
        expect(find.text('Clear text'), findsNothing);
        expect(tester.takeException(), isNull);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '3. Legacy Cards 12–16 (Card 12 single-line & Card 16 multiline Matryoshka): DONE stays inside expanded drawer, keeps newlines & preserves Save and collapse',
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

        // Card 12 Chronic single-line notes field -> TextInputAction.done
        _jumpToPage(tester, 12);
        await tester.pumpAndSettle();
        final chronicNotesFinder = find.byType(TextField).last;
        final chronicNotes = tester.widget<TextField>(chronicNotesFinder);
        expect(chronicNotes.textInputAction, TextInputAction.done);
        await tester.ensureVisible(chronicNotesFinder);
        await tester.tap(chronicNotesFinder);
        await tester.pumpAndSettle();
        expect(find.text('DONE'), findsNothing);
        await tester.enterText(chronicNotesFinder, 'Stable condition');
        await tester.testTextInput.receiveAction(TextInputAction.done);
        await tester.pumpAndSettle();
        expect(chronicNotes.focusNode!.hasFocus, isFalse);
        expect(chronicNotes.controller!.text, 'Stable condition');

        // Card 16 Medications multiline Matryoshka drawer
        _jumpToPage(tester, 16);
        await tester.pumpAndSettle();
        await tester.tap(find.text('Yes'));
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.text('Vitamins'));
        await tester.tap(find.text('Vitamins'));
        await tester.pumpAndSettle();

        final medNameFinder = find.byType(TextField).at(0);
        final medNameField = tester.widget<TextField>(medNameFinder);
        expect(medNameField.textInputAction, TextInputAction.newline);

        await tester.ensureVisible(medNameFinder);
        await tester.tap(medNameFinder);
        await tester.pumpAndSettle();
        expect(find.text('DONE'), findsOneWidget);

        await tester.enterText(medNameFinder, 'Vitamin D3\nMagnesium');
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.text('DONE'));
        await tester.tap(find.text('DONE'));
        await tester.pumpAndSettle();

        // Matryoshka remains OPEN and Save & collapse / text preserved!
        expect(medNameField.focusNode!.hasFocus, isFalse);
        expect(find.text('DONE'), findsNothing);
        expect(medNameField.controller!.text, 'Vitamin D3\nMagnesium');
        expect(find.text('Save and collapse'), findsOneWidget);

        // Save and collapse still works cleanly
        await tester.ensureVisible(find.text('Save and collapse'));
        await tester.tap(find.text('Save and collapse'));
        await tester.pumpAndSettle();
        expect(find.text('Save and collapse'), findsNothing);

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4. Tap outside unfocuses keyboard without blocking option cards, scroll or inline NEXT validation',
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

        _jumpToPage(tester, 10);
        await tester.pumpAndSettle();

        final occFinder = find.byType(TextField).first;
        final occField = tester.widget<TextField>(occFinder);
        await tester.tap(occFinder);
        await tester.pumpAndSettle();
        expect(occField.focusNode!.hasFocus, isTrue);

        // Tap on non-interactive card title -> unfocuses cleanly
        await tester.tap(find.text('Work & Daily Routine'));
        await tester.pumpAndSettle();
        expect(occField.focusNode!.hasFocus, isFalse);

        // Selecting option card still works immediately
        await tester.ensureVisible(find.text('Mostly sitting'));
        await tester.tap(find.text('Mostly sitting'));
        await tester.pumpAndSettle();

        // Inline NEXT validation still triggers cleanly without error
        await tester.tap(find.byKey(const Key('work_next_button')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('work_schedule_error_badge')),
          findsOneWidget,
        );

        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
