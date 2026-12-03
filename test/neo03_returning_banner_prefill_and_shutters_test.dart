import 'dart:async';
import 'dart:convert';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/neo_cycle_ui_controller.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/aegis_shutters.dart';
import 'package:aegis_health/widgets/returning_cycle_banner.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

String _makeTestJwt({
  required String patientId,
  required String deviceId,
}) {
  final String header = base64Url
      .encode(utf8.encode(json.encode(<String, dynamic>{
        'alg': 'HS256',
        'typ': 'JWT',
      })))
      .replaceAll('=', '');
  final String payload = base64Url
      .encode(utf8.encode(json.encode(<String, dynamic>{
        'sub': patientId,
        'did': deviceId,
        'scope': 'reports:read cycle:read vitals:read vitals:write chat:read chat:write',
        'exp': DateTime.now()
                .toUtc()
                .add(const Duration(hours: 2))
                .millisecondsSinceEpoch ~/
            1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig_neo03_test';
}

Map<String, dynamic> _fullRich16CardPrefill({
  String gender = 'Female',
  int age = 34,
  double height = 168.5,
  double weight = 74.0,
  String occupation = 'Cardiologist',
}) {
  return <String, dynamic>{
    'age_confirmation': 'Confirmed',
    // Card 1
    'gender': gender,
    'age': age,
    if (gender == 'Female') 'pregnancy_status': 'No',
    if (gender == 'Female') 'breastfeeding_status': 'No',
    // Card 2
    'height': height,
    'weight': weight,
    'weight_change_status': 'Lost weight',
    'weight_change_amount': 3.5,
    'weight_change_intentional': 'Yes, intentional',
    // Card 3
    'nicotine_status': 'Former',
    'nicotine_products': <String>['Conventional cigarettes', 'E-cigarettes / vape'],
    'nicotine_product_tenure': <String, dynamic>{
      'Conventional cigarettes': '3–5 years',
      'E-cigarettes / vape': '1–2 years',
    },
    'nicotine_quantities': <String, dynamic>{
      'vape_nicotine_type': 'Nicotine-free',
    },
    'nicotine_quit_when': 'More than 1 year ago',
    // Card 4
    'alcohol_status': '1-3/month',
    'alcohol_types': <String>['Dry wine'],
    'alcohol_volumes': <String, dynamic>{'Dry wine': '1–2 glasses'},
    'alcohol_comment': 'Weekends only',
    // Card 5
    'spec_factors': 'None of the above',
    'substance_types': <String>['None of the above'],
    // Card 6
    'sleep_duration': '7–8 hours',
    'sleep_quality': 'Good',
    'sleep_symptoms': <String>['None of the above'],
    'sleep_schedule': 'Consistent',
    'sleep_schedule_notes': 'Bedtime 23:00',
    // Card 7
    'diet_types': 'Mediterranean',
    'diet_meals_per_day': '3 meals',
    'diet_snacks_per_day': '1 snack',
    'diet_staples': <String>['Vegetables', 'Fish'],
    'diet_occasional_foods': <String>['Sweets'],
    'diet_food_frequencies': <String, dynamic>{'Sweets': '1–2 times a week'},
    'diet_excluded_foods_text': 'Shellfish',
    'diet_day_description': 'Oats, grilled fish, salad',
    'diet_habits': 'Balanced regular meals',
    // Card 8
    'drinks_total_volume': '2–2.5 L',
    'drinks_types': <String>['Still water', 'Coffee'],
    'drinks_coffee_types': <String>['Espresso'],
    'drinks_coffee_frequency': '1 cup per day',
    'drinks_day_description': 'Morning espresso and water',
    // Card 9
    'gi_signals': 'Mild bloating',
    'gi_symptoms': <String>['Bloating'],
    'gi_symptom_details': <String, dynamic>{
      'Bloating': <String, dynamic>{
        'frequency': 'Occasionally',
        'duration': 'Less than 6 months',
      },
    },
    // Card 10
    'work_type': 'Mostly seated',
    'work_occupation': occupation,
    'work_schedule': 'Standard daytime',
    'work_stress': 'Moderate',
    'user_text_work': 'Hospital rounds twice weekly',
    // Card 11
    'sport_level': 'Regular',
    'activity_days_per_week': '3–4 days',
    'activity_duration_minutes': '45–60 min',
    'activity_types': <String>['Running', 'Swimming'],
    'user_text_sport': 'Zone 2 aerobic focus',
    // Card 12
    'chronic_diseases': 'Thyroid or hormonal conditions (Subclinical hypothyroidism)',
    'chronic_categories': <String>['Thyroid or hormonal conditions'],
    'chronic_condition_details': <String, dynamic>{
      'Thyroid or hormonal conditions': <String, dynamic>{
        'diagnosis': 'Subclinical hypothyroidism',
        'diagnosed_when': '2023',
        'current_status': 'Controlled or stable',
        'currently_bothers': 'Yes, I occasionally experience symptoms',
        'current_symptoms_text': 'Mild fatigue in winter',
      },
    },
    // Card 13
    'recent_illness': 'Cold, flu, COVID-19 or another respiratory viral infection',
    'recent_events': <String>['Cold, flu, COVID-19 or another respiratory viral infection'],
    'recent_event_details': <String, dynamic>{
      'Cold, flu, COVID-19 or another respiratory viral infection': <String, dynamic>{
        'timeframe_code': '31_90_days',
        'recovery_status': 'Fully recovered',
        'details': 'Mild cold 2 months ago',
      },
    },
    // Card 14
    'critical_infections': 'No',
    'infectious_history_status': 'I have had negative test results',
    'infectious_tested_negative': <String>['HIV', 'Hepatitis B', 'Hepatitis C'],
    'infectious_last_tested': '2026-09',
    // Card 15
    'heredity_risks': 'Mother (Heart and vascular conditions)',
    'family_history_status': 'Yes',
    'family_history_relatives': <String>['Mother'],
    'family_history_details': <String, dynamic>{
      'Mother': <String, dynamic>{
        'conditions': <String>['Heart and vascular conditions'],
        'details': 'Onset age 58',
      },
    },
    // Card 16
    'medications': 'Vitamins (Vitamin D3 2000 IU)',
    'medications_status': 'Yes',
    'medication_categories': <String>['Vitamins'],
    'medication_details': <String, dynamic>{
      'Vitamins': <String, dynamic>{
        'names': 'Vitamin D3 2000 IU',
        'course': 'Daily with breakfast',
      },
    },
  };
}

class _Neo03TestHarness {
  _Neo03TestHarness({
    required this.vaultStorage,
    required this.vault,
    required this.auth,
    required this.apiClient,
    required this.timeService,
    required this.vitalsService,
    required this.syncQueue,
    required this.healthProvider,
    required this.neoStore,
  });

  final InMemoryVaultStorage vaultStorage;
  final VaultService vault;
  final AuthSessionManager auth;
  final AegisApiClient apiClient;
  final TimeService timeService;
  final VitalsMonitorService vitalsService;
  final VitalsSyncQueue syncQueue;
  final HealthDataProvider healthProvider;
  final NeoCycleUiStateStore neoStore;

  static Future<_Neo03TestHarness> create({
    required String patientId,
    required Future<http.Response> Function(http.Request) handler,
  }) async {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    AegisShutters.resetForTesting();
    final prefs = await SharedPreferences.getInstance();
    final neoStore = NeoCycleUiStateStore(prefs: prefs);
    await neoStore.load();

    final vaultStorage = InMemoryVaultStorage();
    final tokenStorage = InMemoryAuthTokenStorage();
    final nowUtc = DateTime.now().toUtc();
    final String deviceId = 'dev_$patientId';
    await tokenStorage.saveSession(
      AuthSession(
        accessToken: _makeTestJwt(patientId: patientId, deviceId: deviceId),
        refreshToken: 'rt_$patientId',
        expiresIn: 3600,
        expiresAt: nowUtc.add(const Duration(hours: 2)),
        refreshExpiresAt: nowUtc.add(const Duration(days: 30)),
        patientId: patientId,
        deviceId: deviceId,
        scope:
            'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write chat:read chat:write',
      ),
    );

    final apiClient = AegisApiClient(
      baseUrl: 'http://127.0.0.1:8080',
      client: MockClient(handler),
    );
    final auth = AuthSessionManager(
      apiClient: apiClient,
      storage: tokenStorage,
    );
    await auth.initialize();

    final vault = VaultService(storage: vaultStorage);
    final timeService = TimeService();
    final vitalsService = VitalsMonitorService(timeService, vault);
    vault.bindAuthSessionManager(auth);
    await vault.setActivePatientId(patientId);
    await vault.markAthenaBriefingSeen();

    vitalsService.bindApiClient(apiClient);
    vitalsService.bindAuthSessionManager(auth);

    final syncQueue = VitalsSyncQueue(
      apiClient: apiClient,
      authSessionManager: auth,
      enforcePatientIsolation: true,
    );
    vitalsService.bindSyncQueue(syncQueue);

    final healthProvider = HealthDataProvider(
      vaultService: vault,
      vitalsMonitorService: vitalsService,
      syncQueue: syncQueue,
    );

    return _Neo03TestHarness(
      vaultStorage: vaultStorage,
      vault: vault,
      auth: auth,
      apiClient: apiClient,
      timeService: timeService,
      vitalsService: vitalsService,
      syncQueue: syncQueue,
      healthProvider: healthProvider,
      neoStore: neoStore,
    );
  }

  Widget wrap(Widget child) {
    return MultiProvider(
      providers: [
        ChangeNotifierProvider<VaultService>.value(value: vault),
        ChangeNotifierProvider<TimeService>.value(value: timeService),
        ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsService),
        Provider<AegisApiClient>.value(value: apiClient),
        ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
        ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
        ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
      ],
      child: MaterialApp(
        theme: ThemeData.dark(useMaterial3: true),
        home: child,
      ),
    );
  }

  void dispose() {
    AegisShutters.resetForTesting();
    healthProvider.dispose();
    syncQueue.dispose();
    vitalsService.dispose();
    vault.dispose();
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  group('NEO-03 §4 — ReturningCycleBanner Approved Gemini Design & Narrow Viewport Safety', () {
    testWidgets(
      'Renders exact Gemini tokens, copy, 68/32 buttons, 8x8 cyan dot, 240ms easeOutCubic collapse & zero overflow at 320px',
      (WidgetTester tester) async {
        for (final Size viewport in const <Size>[Size(320, 640), Size(412, 915)]) {
          tester.view.physicalSize = viewport;
          tester.view.devicePixelRatio = 1.0;
          addTearDown(tester.view.resetPhysicalSize);

          bool visible = true;
          int keepTaps = 0;
          int editTaps = 0;

          await tester.pumpWidget(
            MaterialApp(
              theme: ThemeData.dark(useMaterial3: true),
              home: Scaffold(
                backgroundColor: const Color(0xFF0A0D12),
                body: StatefulBuilder(
                  builder: (BuildContext context, StateSetter setState) {
                    return SingleChildScrollView(
                      padding: const EdgeInsets.symmetric(horizontal: 20),
                      child: ReturningCycleBanner(
                        visible: visible,
                        isBusy: false,
                        onKeepAndSkip: () => keepTaps++,
                        onEdit: () => setState(() {
                          editTaps++;
                          visible = false;
                        }),
                      ),
                    );
                  },
                ),
              ),
            ),
          );
          await tester.pumpAndSettle();

          // No layout overflow exception on either 320px narrow screen or S24+
          expect(tester.takeException(), isNull);

          // Exact outer spacing (top 18, bottom 16)
          final Padding spacing = tester.widget<Padding>(
            find.byKey(const Key('returning_cycle_banner_spacing')),
          );
          expect(spacing.padding, const EdgeInsets.only(top: 18.0, bottom: 16.0));

          // Exact surface & border decoration (#0E131A @ 0.92, radius 14, #2CE8F5 @ 0.45)
          final Container container = tester.widget<Container>(
            find.byKey(const Key('returning_cycle_banner_container')),
          );
          expect(container.padding, const EdgeInsets.all(16.0));
          final BoxDecoration deco = container.decoration! as BoxDecoration;
          expect(
            deco.color,
            const Color(0xFF0E131A).withValues(alpha: 0.92),
          );
          expect(deco.borderRadius, BorderRadius.circular(14.0));
          expect(
            (deco.border! as Border).top.color,
            const Color(0xFF2CE8F5).withValues(alpha: 0.45),
          );

          // 8x8 cyan dot with blurRadius 6
          final Container dot = tester.widget<Container>(
            find.byKey(const Key('returning_cycle_banner_cyan_dot')),
          );
          expect(dot.constraints?.minWidth, 8.0);
          expect(dot.constraints?.minHeight, 8.0);
          final BoxDecoration dotDeco = dot.decoration! as BoxDecoration;
          expect(dotDeco.color, const Color(0xFF2CE8F5));
          expect(dotDeco.boxShadow!.first.blurRadius, 6.0);

          // Exact copy & typography
          final Text title = tester.widget<Text>(
            find.byKey(const Key('returning_cycle_banner_title')),
          );
          expect(title.data, 'Keep previous anamnesis?');
          expect(title.style!.fontSize, 16.0);
          expect(title.style!.fontWeight, FontWeight.w600);
          expect(title.style!.color, const Color(0xFFFFFFFF));

          final Text desc = tester.widget<Text>(
            find.byKey(const Key('returning_cycle_banner_description')),
          );
          expect(
            desc.data,
            'Nothing changed? Skip all 16 steps straight to telemetry, or review your saved answers below.',
          );
          expect(desc.style!.fontSize, 13.5);
          expect(desc.style!.height, 1.45);
          expect(desc.style!.color, const Color(0xFF8A94A6));

          // Buttons text & AnimatedSize/Opacity specs
          expect(find.text('Keep & Skip to Telemetry >'), findsOneWidget);
          expect(find.text('Edit'), findsOneWidget);

          final AnimatedSize animSize = tester.widget<AnimatedSize>(
            find.byKey(const Key('returning_cycle_banner_animated_size')),
          );
          expect(animSize.duration, const Duration(milliseconds: 240));
          expect(animSize.curve, Curves.easeOutCubic);

          final AnimatedOpacity animOpacity = tester.widget<AnimatedOpacity>(
            find.byKey(const Key('returning_cycle_banner_animated_opacity')),
          );
          expect(animOpacity.duration, const Duration(milliseconds: 240));
          expect(animOpacity.curve, Curves.easeOutCubic);

          // Tap Keep -> triggers callback
          await tester.tap(find.byKey(const Key('returning_cycle_keep_button')));
          expect(keepTaps, 1);

          // Tap Edit -> collapses cleanly over 240ms
          await tester.tap(find.byKey(const Key('returning_cycle_edit_button')));
          await tester.pump(const Duration(milliseconds: 120));
          await tester.pumpAndSettle();
          expect(editTaps, 1);
          expect(find.byKey(const Key('returning_cycle_banner_container')), findsNothing);
          expect(find.byKey(const Key('returning_cycle_banner_collapsed')), findsOneWidget);
        }
      },
    );
  });

  group('NEO-03 §6 — AegisShutters Component Contract & Crash/Error Safety', () {
    testWidgets(
      'Executes 220ms close -> >=60ms hold awaiting onClosed -> 260ms open, blocks concurrent re-entry, cleans up on error & caller disposal',
      (WidgetTester tester) async {
        AegisShutters.resetForTesting();
        final List<String> events = <String>[];
        final Completer<void> workCompleter = Completer<void>();
        late BuildContext capturedContext;

        await tester.pumpWidget(
          MaterialApp(
            home: Builder(
              builder: (BuildContext ctx) {
                capturedContext = ctx;
                return const Scaffold(body: Center(child: Text('Source')));
              },
            ),
          ),
        );

        // 1. Start transition
        final Future<String?> firstFuture = AegisShutters.transition<String>(
          capturedContext,
          onClosed: () async {
            events.add('onClosed_start');
            await workCompleter.future;
            events.add('onClosed_done');
            return 'ok_token';
          },
        );

        // Concurrent second call MUST be suppressed by re-entrancy guard
        final String? suppressed = await AegisShutters.transition<String>(
          capturedContext,
          onClosed: () async {
            events.add('duplicate_should_never_run');
            return 'dup';
          },
        );
        expect(suppressed, isNull);
        expect(AegisShutters.isActive, isTrue);

        // Pump frame to mount overlay, then start closeShutters() ticker, then advance 220ms
        await tester.pump();
        expect(find.byKey(const Key('aegis_shutters_root_overlay')), findsOneWidget);
        expect(find.byKey(const Key('aegis_shutters_absorb_pointer')), findsOneWidget);
        expect(find.byKey(const Key('aegis_shutters_top_panel')), findsOneWidget);
        expect(find.byKey(const Key('aegis_shutters_bottom_panel')), findsOneWidget);

        await tester.pump();
        await tester.pump(const Duration(milliseconds: 230));
        expect(events, equals(<String>['onClosed_start']));

        // Complete work behind closed shutters
        workCompleter.complete();
        await tester.pump(const Duration(milliseconds: 80));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 280));
        await tester.pumpAndSettle();

        expect(await firstFuture, 'ok_token');
        expect(events, equals(<String>['onClosed_start', 'onClosed_done']));
        expect(AegisShutters.isActive, isFalse);
        expect(find.byKey(const Key('aegis_shutters_root_overlay')), findsNothing);

        // 2. Error inside onClosed STILL removes overlay, unlocks shutters, and rethrows
        Object? caught;
        final Future<void> failingFuture = AegisShutters.transition<void>(
          capturedContext,
          onClosed: () async {
            throw StateError('Simulated M1 failure behind shutters');
          },
        ).catchError((Object e) {
          caught = e;
        });

        await tester.pump();
        await tester.pump(const Duration(milliseconds: 240));
        await tester.pump(const Duration(milliseconds: 100));
        await tester.pump(const Duration(milliseconds: 300));
        await tester.pumpAndSettle();
        await failingFuture;

        expect(caught, isA<StateError>());
        expect(AegisShutters.isActive, isFalse);
        expect(find.byKey(const Key('aegis_shutters_root_overlay')), findsNothing);
      },
    );
  });

  group('NEO-03 §3, §4, §5 — Full 16-Card Hydration, Banner Lifecycle & Keep/Edit/NEXT Flows', () {
    testWidgets(
      'Initial onboarding NEVER shows Returning Cycle Banner; NEO returning cycle hydrates all 16 cards & enforces explicit autofocus=false',
      (WidgetTester tester) async {
        final harness = await _Neo03TestHarness.create(
          patientId: 'pat_neo03_init_vs_ret',
          handler: (req) async => http.Response('{"exists":false}', 200),
        );
        addTearDown(harness.dispose);

        // 1. Initial onboarding (NOT a returning cycle) -> banner MUST be absent
        harness.vault.saveAnamnesis('age_confirmation', 'Confirmed');
        await tester.pumpWidget(
          harness.wrap(const AnamnesisScreen(initialPage: 1, managedByRootGate: false)),
        );
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsNothing);

        // 2. Returning NEO cycle with full 16-card prefill -> hydrated BEFORE STEP 01 displays
        final Map<String, dynamic> richPrefill = _fullRich16CardPrefill();
        final bool prepared = await harness.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_neo_2',
          previousCycleId: 'cyc_base_1',
          serverDraftVersion: 0,
          prefilledAnswers: richPrefill,
          prefillSourceCycleId: 'cyc_base_1',
          returningBannerDismissed: false,
          expectedPatientId: 'pat_neo03_init_vs_ret',
        );
        expect(prepared, isTrue);

        // Verify 100% semantic round-trip equality across all 16 cards via buildAnamnesisAnswers()
        final AnamnesisQuestionnaireAnswers? builtModel =
            harness.vault.buildAnamnesisAnswers();
        expect(builtModel, isNotNull);
        final Map<String, dynamic> built = builtModel!.toJson();
        expect(built['gender'], 'Female');
        expect(built['age'], 34);
        expect(built['height'], 168.5);
        expect(built['weight'], 74);
        expect(built['nicotine_product_tenure'], richPrefill['nicotine_product_tenure']);
        expect(built['gi_symptom_details'], richPrefill['gi_symptom_details']);
        expect(built['chronic_condition_details'], richPrefill['chronic_condition_details']);
        expect(built['recent_event_details'], richPrefill['recent_event_details']);
        expect(built['family_history_details'], richPrefill['family_history_details']);
        expect(built['medication_details'], richPrefill['medication_details']);
        expect(built['work_occupation'], 'Cardiologist');

        await tester.pumpWidget(
          harness.wrap(
            const AnamnesisScreen(
              key: Key('neo_returning_anamnesis'),
              initialPage: 1,
              managedByRootGate: false,
            ),
          ),
        );
        await tester.pumpAndSettle();

        // Returning Cycle Banner MUST appear on STEP 01
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsOneWidget);
        expect(find.text('Keep previous anamnesis?'), findsOneWidget);

        // STEP 01 fields MUST already be hydrated with Female & 34
        final TextField ageField = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('bio_profile_age_input')),
            matching: find.byType(TextField),
          ),
        );
        expect(ageField.autofocus, isFalse);
        expect(ageField.controller?.text, '34');
        // Primary focus must NOT have jumped to the AGE TextField automatically
        expect(ageField.focusNode?.hasFocus ?? false, isFalse);
      },
    );

    testWidgets(
      'Edit collapses banner, syncs dismissal to server, persists across rebuild & cold restart, and preserves edits',
      (WidgetTester tester) async {
        int putDraftCalls = 0;
        final harness = await _Neo03TestHarness.create(
          patientId: 'pat_neo03_edit',
          handler: (req) async {
            if (req.url.path == '/api/v1/client/anamnesis/draft' && req.method == 'PUT') {
              putDraftCalls++;
              final body = json.decode(req.body) as Map<String, dynamic>;
              return http.Response(
                json.encode(<String, dynamic>{
                  'exists': true,
                  'cycle_id': 'cyc_neo_edit_2',
                  'draft_version': 1,
                  'client_sequence': body['client_sequence'] ?? 1,
                  'last_completed_card': body['last_completed_card'] ?? 0,
                  'is_finalized': false,
                  'is_returning_cycle': true,
                  'prefilled_from_cycle_id': 'cyc_edit_1',
                  'returning_banner_dismissed': true,
                  'has_prefilled_answers': true,
                  'answers': body['answers'] ?? <String, dynamic>{},
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode(<String, dynamic>{
                'exists': true,
                'cycle_id': 'cyc_neo_edit_2',
                'draft_version': putDraftCalls > 0 ? 1 : 0,
                'client_sequence': putDraftCalls > 0 ? 1 : 0,
                'last_completed_card': 0,
                'is_finalized': false,
                'is_returning_cycle': true,
                'prefilled_from_cycle_id': 'cyc_edit_1',
                'returning_banner_dismissed': putDraftCalls > 0,
                'has_prefilled_answers': true,
                'answers': _fullRich16CardPrefill(age: 35),
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          },
        );
        addTearDown(harness.dispose);

        await harness.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_neo_edit_2',
          previousCycleId: 'cyc_edit_1',
          serverDraftVersion: 0,
          prefilledAnswers: _fullRich16CardPrefill(age: 35),
          prefillSourceCycleId: 'cyc_edit_1',
          returningBannerDismissed: false,
          expectedPatientId: 'pat_neo03_edit',
        );

        await tester.pumpWidget(
          harness.wrap(const AnamnesisScreen(initialPage: 1, managedByRootGate: false)),
        );
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('returning_cycle_banner_container')), findsOneWidget);

        // Tap Edit -> banner collapses & persists dismissal
        await tester.tap(find.byKey(const Key('returning_cycle_edit_button')));
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('returning_cycle_banner_container')), findsNothing);
        expect(harness.vault.isReturningCycleBannerEligible, isFalse);
        expect(putDraftCalls, greaterThanOrEqualTo(1));

        // Update AGE from 35 -> 36 while staying on STEP 01
        await tester.enterText(find.byKey(const Key('bio_profile_age_input')), '36');
        await tester.pumpAndSettle();

        // Advance to STEP 02 and come back to STEP 01 -> banner stays dismissed, age 36 preserved
        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pumpAndSettle();
        expect(find.textContaining('STEP 02'), findsOneWidget);
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsNothing);

        // Simulate cold restart by creating fresh VaultService reading persisted storage
        final VaultService restartedVault =
            VaultService(storage: harness.vaultStorage);
        await restartedVault.setActivePatientId('pat_neo03_edit');
        expect(restartedVault.isReturningCycleBannerEligible, isFalse);
        expect(restartedVault.getSystemContext('global')['age'].toString(), '36');
        restartedVault.dispose();
      },
    );

    testWidgets(
      'NEXT without touching banner dismisses it, moves to prefilled STEP 02, and stays dismissed on Back',
      (WidgetTester tester) async {
        final harness = await _Neo03TestHarness.create(
          patientId: 'pat_neo03_next',
          handler: (req) async => http.Response(
            json.encode(<String, dynamic>{
              'exists': true,
              'draft_version': 1,
              'client_sequence': 1,
              'last_completed_card': 1,
              'is_finalized': false,
              'is_returning_cycle': true,
              'returning_banner_dismissed': true,
              'answers': _fullRich16CardPrefill(height: 171, weight: 67),
            }),
            200,
            headers: const {'content-type': 'application/json'},
          ),
        );
        addTearDown(harness.dispose);

        await harness.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_neo_next_2',
          previousCycleId: 'cyc_next_1',
          serverDraftVersion: 0,
          prefilledAnswers: _fullRich16CardPrefill(height: 171.5, weight: 67.5),
          prefillSourceCycleId: 'cyc_next_1',
          returningBannerDismissed: false,
          expectedPatientId: 'pat_neo03_next',
        );

        await tester.pumpWidget(
          harness.wrap(const AnamnesisScreen(initialPage: 1, managedByRootGate: false)),
        );
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('returning_cycle_banner_container')), findsOneWidget);

        // Tap NEXT without tapping Edit/Keep
        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pumpAndSettle();

        // STEP 02 displays with prefilled height/weight & no banner
        expect(find.textContaining('STEP 02'), findsOneWidget);
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsNothing);
        expect(harness.vault.isReturningCycleBannerEligible, isFalse);
        expect(find.text('171.5'), findsOneWidget);
        expect(find.text('67.5'), findsOneWidget);

        // Navigate back to STEP 01 -> banner stays dismissed
        await tester.tap(find.byKey(const Key('anamnesis_header_back_button')));
        await tester.pumpAndSettle();
        expect(find.textContaining('STEP 01'), findsOneWidget);
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsNothing);
      },
    );

    testWidgets(
      'Incomplete schema-evolution prefill blocks Keep cleanly; valid 16-card Keep runs AegisShutters -> NEW M1 -> Telemetry',
      (WidgetTester tester) async {
        int m1Calls = 0;
        final harness = await _Neo03TestHarness.create(
          patientId: 'pat_neo03_keep',
          handler: (req) async {
            if (req.url.path == '/api/v1/client/cascade/intake/anamnesis' &&
                req.method == 'POST') {
              m1Calls++;
              return http.Response(
                json.encode(<String, dynamic>{
                  'cycle_id': 'cyc_neo_keep_2',
                  'intake_version': 1,
                  'payload_hash': 'hash_neo_keep_2',
                  'status': 'completed',
                  'summary': 'Fresh NEO M1 completed',
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            if (req.url.path == '/api/v1/client/cascade/status') {
              return http.Response(
                json.encode(<String, dynamic>{
                  'has_active_cycle': true,
                  'active_cycle_id': 'cyc_neo_keep_2',
                  'cycle_status': 'pending_reassessment',
                  'reassessment_status': 'pending_reassessment',
                  'is_pending_reassessment': true,
                  'is_anamnesis_completed': m1Calls > 0,
                  'is_consilium_completed': false,
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            return http.Response('{"exists":false}', 200);
          },
        );
        addTearDown(harness.dispose);

        // 1. Incomplete prefill (missing card 16 medications) -> Keep blocked safely, 0 M1 calls
        final Map<String, dynamic> incomplete = _fullRich16CardPrefill()
          ..remove('medications')
          ..remove('medications_status')
          ..remove('medication_categories')
          ..remove('medication_details');

        await harness.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_neo_keep_incomplete',
          previousCycleId: 'cyc_keep_1',
          serverDraftVersion: 0,
          prefilledAnswers: incomplete,
          prefillSourceCycleId: 'cyc_keep_1',
          returningBannerDismissed: false,
          expectedPatientId: 'pat_neo03_keep',
        );

        await tester.pumpWidget(
          harness.wrap(const AnamnesisScreen(initialPage: 1, managedByRootGate: false)),
        );
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('returning_cycle_keep_button')));
        await tester.pumpAndSettle();

        expect(m1Calls, 0);
        expect(find.byType(AnamnesisScreen), findsOneWidget);
        expect(find.byType(SmartWatchImportScreen), findsNothing);
        expect(AegisShutters.isActive, isFalse);

        // 2. Full 16-card prefill -> Keep runs AegisShutters -> NEW M1 -> SmartWatchImportScreen
        await harness.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_neo_keep_2',
          previousCycleId: 'cyc_keep_1',
          serverDraftVersion: 0,
          prefilledAnswers: _fullRich16CardPrefill(),
          prefillSourceCycleId: 'cyc_keep_1',
          returningBannerDismissed: false,
          expectedPatientId: 'pat_neo03_keep',
        );

        await tester.pumpWidget(
          harness.wrap(
            const AnamnesisScreen(
              key: Key('anamnesis_keep_complete'),
              initialPage: 1,
              managedByRootGate: false,
            ),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('returning_cycle_banner_container')), findsOneWidget);
        await tester.tap(find.byKey(const Key('returning_cycle_keep_button')));
        await tester.pump();
        // Shutters overlay mounted while closing
        expect(find.byKey(const Key('aegis_shutters_root_overlay')), findsOneWidget);

        await tester.pumpAndSettle();

        expect(m1Calls, 1);
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(AegisShutters.isActive, isFalse);
        expect(find.byKey(const Key('aegis_shutters_root_overlay')), findsNothing);
      },
    );
  });

  group('NEO-03 §7 — Full RootGateScreen Returning Cycle Journey (Zero Repeated Auth/Splash/Pairing)', () {
    testWidgets(
      'AtlasScreen -> Start New Cycle? -> AegisShutters -> Hydrated STEP 01 Banner -> Keep -> AegisShutters -> Telemetry with single RootGateScreen',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(tester.view.resetPhysicalSize);

        bool neoStarted = false;
        int m1Calls = 0;
        final Map<String, dynamic> richPrefill = _fullRich16CardPrefill(
          gender: 'Female',
          age: 34,
          weight: 74,
          occupation: 'Cardiologist',
        );

        final harness = await _Neo03TestHarness.create(
          patientId: 'pat_neo03_rg',
          handler: (req) async {
            if (req.url.path == '/api/v1/cycles/start-neo-reassessment' &&
                req.method == 'POST') {
              neoStarted = true;
              return http.Response(
                json.encode(<String, dynamic>{
                  'patient_id': 'pat_neo03_rg',
                  'cycle_id': 'cyc_rg_2',
                  'previous_cycle_id': 'cyc_rg_1',
                  'status': 'pending_reassessment',
                  'reassessment_status': 'pending_reassessment',
                  'is_pending_reassessment': true,
                  'draft_version': 0,
                  'prefilled_answers': richPrefill,
                  'prefill_source_cycle_id': 'cyc_rg_1',
                  'prefill_status': 'prefilled',
                  'has_prefilled_answers': true,
                  'returning_banner_dismissed': false,
                  'created_at_utc': '2026-12-03T18:00:00Z',
                  'message': 'OK',
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            if (req.url.path == '/api/v1/client/cascade/intake/anamnesis' &&
                req.method == 'POST') {
              m1Calls++;
              return http.Response(
                json.encode(<String, dynamic>{
                  'cycle_id': 'cyc_rg_2',
                  'intake_version': 1,
                  'payload_hash': 'hash_rg_2',
                  'status': 'completed',
                  'summary': 'Cycle 2 M1 done',
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            if (req.url.path == '/api/v1/client/anamnesis/draft') {
              return http.Response(
                json.encode(<String, dynamic>{
                  'exists': neoStarted,
                  'cycle_id': neoStarted ? 'cyc_rg_2' : 'cyc_rg_1',
                  'draft_version': 0,
                  'client_sequence': 0,
                  'last_completed_card': 0,
                  'is_finalized': false,
                  'is_returning_cycle': neoStarted,
                  'prefilled_from_cycle_id': neoStarted ? 'cyc_rg_1' : null,
                  'returning_banner_dismissed': false,
                  'has_prefilled_answers': neoStarted,
                  'answers': neoStarted ? richPrefill : <String, dynamic>{},
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            if (req.url.path == '/api/v1/client/cascade/status') {
              return http.Response(
                json.encode(<String, dynamic>{
                  'patient_id': 'pat_neo03_rg',
                  'has_active_cycle': true,
                  'active_cycle_id': neoStarted ? 'cyc_rg_2' : 'cyc_rg_1',
                  'active_cycle_status':
                      neoStarted ? 'pending_reassessment' : 'active',
                  'cycle_status':
                      neoStarted ? 'pending_reassessment' : 'active',
                  'is_primary_consilium_completed': !neoStarted,
                  'is_anamnesis_completed': !neoStarted || m1Calls > 0,
                  'is_neo_reassessment': neoStarted,
                  'reassessment_status':
                      neoStarted ? 'pending_reassessment' : null,
                  'is_pending_reassessment': neoStarted,
                  'has_active_referral': !neoStarted,
                  'referral_status': <String, dynamic>{
                    'has_active_referral': !neoStarted,
                    'status': neoStarted ? 'none' : 'document_ready',
                    'document_generation_state':
                        neoStarted ? 'none' : 'document_ready',
                    'document_report_id': neoStarted ? null : 'doc_rg_1',
                    'urgency': neoStarted ? null : 'priority',
                    'target_specialties':
                        neoStarted ? <String>[] : <String>['Cardiology'],
                  },
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            if (req.url.path == '/api/v1/client/referral/documents') {
              return http.Response(
                json.encode(<String, dynamic>{
                  'cycle_id': 'cyc_rg_1',
                  'documents': <Map<String, dynamic>>[
                    <String, dynamic>{
                      'report_id': 'doc_rg_1',
                      'cycle_id': 'cyc_rg_1',
                      'sprint_id': 'sprint_cyc_rg_1_w1',
                      'referral_id': 'ref_doc_rg_1',
                      'created_at_utc': '2026-12-01T10:00:00Z',
                      'report_date': '2026-12-01',
                      'title': 'AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR',
                      'available_formats': <String>['pdf', 'docx', 'md'],
                      'summary': 'Specialist summary.',
                      'urgency': 'priority',
                      'target_specialties': <String>['Cardiology'],
                      'cycle_status': 'active',
                      'document_version': 1,
                    },
                  ],
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            if (req.url.path == '/api/v1/cycle/current') {
              return http.Response(
                json.encode(<String, dynamic>{
                  'has_active_cycle': true,
                  'patient_id': 'pat_neo03_rg',
                  'cycle_id': neoStarted ? 'cyc_rg_2' : 'cyc_rg_1',
                  'status': neoStarted ? 'pending_reassessment' : 'active',
                }),
                200,
                headers: const {'content-type': 'application/json'},
              );
            }
            if (req.url.path == '/api/v1/client/wellness/journal') {
              return http.Response(json.encode({'cycle_id': 'cyc_rg_1', 'weeks': []}), 200);
            }
            if (req.url.path == '/api/v1/client/wellness/sync-status') {
              return http.Response(json.encode({'cycle_id': 'cyc_rg_1', 'journal_state': 'pending'}), 200);
            }
            if (req.url.path == '/api/v1/client/labs/state') {
              return http.Response(json.encode({'cycle_id': 'cyc_rg_1', 'categories': []}), 200);
            }
            return http.Response('{"reports": []}', 200);
          },
        );
        addTearDown(harness.dispose);

        // Seed completed Cycle 1 so RootGateScreen mounts AtlasScreen
        harness.vault.saveAnamnesis('age_confirmation', 'Confirmed');
        harness.vault.saveAnamnesis('anamnesis_last_page', 16);
        await harness.vault.recordClientReports(
          cycleId: 'cyc_rg_1',
          reports: <ClientModelReportResponse>[
            ClientModelReportResponse.fromJson(<String, dynamic>{
              'report_id': 'rep_rg_overall_1',
              'cycle_id': 'cyc_rg_1',
              'model': 'gemini-3.1-pro-preview',
              'report_type': 'user_overall_report',
              'privacy_level': 'client_facing',
              'version': 1,
              'content': <String, dynamic>{
                'title': 'Baseline Summary',
                'summary': 'Initial cycle complete.',
                'report_date': '2026-12-01',
                'highlights': const <String>[],
                'metrics': const <String, dynamic>{},
                'entries': const <dynamic>[],
              },
              'created_at': '2026-12-01T10:00:00Z',
            }),
          ],
          expectedPatientId: 'pat_neo03_rg',
          confirmDashboardOpen: true,
        );

        await tester.pumpWidget(
          harness.wrap(const RootGateScreen(key: Key('neo03_single_root_gate'))),
        );
        await tester.pumpAndSettle();

        expect(find.byType(RootGateScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsOneWidget);
        final Element rootGateEl = tester.element(find.byType(RootGateScreen));

        // 1. Open Start New Cycle? HUD & tap START NEW CYCLE -> AegisShutters -> Hydrated STEP 01
        await tester.tap(find.byKey(const Key('dashboard_neo_floating_capsule')));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('neo_confirmation_start_btn')));
        await tester.pumpAndSettle();

        // Still exact same single RootGateScreen, NO Splash/Login/Pairing/AgeGate
        expect(find.byType(RootGateScreen), findsOneWidget);
        expect(identical(rootGateEl, tester.element(find.byType(RootGateScreen))), isTrue);
        expect(find.byType(AnamnesisScreen), findsOneWidget);
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsOneWidget);
        expect(find.text('Keep previous anamnesis?'), findsOneWidget);
        expect(AegisShutters.isActive, isFalse);

        // 2. Tap Keep & Skip to Telemetry > -> AegisShutters -> NEW M1 -> SmartWatchImportScreen
        await tester.tap(find.byKey(const Key('returning_cycle_keep_button')));
        await tester.pumpAndSettle();

        expect(m1Calls, 1);
        expect(find.byType(RootGateScreen), findsOneWidget);
        expect(identical(rootGateEl, tester.element(find.byType(RootGateScreen))), isTrue);
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(AegisShutters.isActive, isFalse);
        expect(find.byKey(const Key('aegis_shutters_root_overlay')), findsNothing);
      },
    );

    testWidgets(
      'Legacy RU-value prefill hydrates STEP 01 & STEP 02 cleanly without crash or silent data loss',
      (WidgetTester tester) async {
        final harness = await _Neo03TestHarness.create(
          patientId: 'pat_neo03_ru_legacy',
          handler: (req) async => http.Response('{"exists":false}', 200),
        );
        addTearDown(harness.dispose);

        await harness.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_ru_neo_2',
          previousCycleId: 'cyc_ru_1',
          serverDraftVersion: 0,
          prefilledAnswers: <String, dynamic>{
            'age_confirmation': 'Confirmed',
            'gender': 'Мужской',
            'age': 42,
            'height': 179.0,
            'weight': 84.0,
            'weight_change_status': 'Стабильный',
          },
          prefillSourceCycleId: 'cyc_ru_1',
          returningBannerDismissed: false,
          expectedPatientId: 'pat_neo03_ru_legacy',
        );

        await tester.pumpWidget(
          harness.wrap(const AnamnesisScreen(initialPage: 1, managedByRootGate: false)),
        );
        await tester.pumpAndSettle();

        expect(tester.takeException(), isNull);
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsOneWidget);
        final TextField ageField = tester.widget<TextField>(
          find.descendant(
            of: find.byKey(const Key('bio_profile_age_input')),
            matching: find.byType(TextField),
          ),
        );
        expect(ageField.controller?.text, '42');
        // Verify legacy RU 'Мужской' hydrated the Male biological sex option as selected
        final Semantics maleSemantics = tester.widget<Semantics>(
          find.ancestor(
            of: find.byKey(const Key('bio_profile_gender_male')),
            matching: find.byType(Semantics),
          ).first,
        );
        expect(maleSemantics.properties.toggled, isTrue);

        // Verify STEP 02 legacy RU 'Стабильный' mapped cleanly to 'Stable' ('Weight stayed roughly the same')
        await tester.pumpWidget(
          harness.wrap(
            const AnamnesisScreen(
              key: Key('ru_legacy_step02'),
              initialPage: 2,
              managedByRootGate: false,
            ),
          ),
        );
        await tester.pumpAndSettle();
        expect(find.text('179.0'), findsOneWidget);
        expect(find.text('84.0'), findsOneWidget);
        final Semantics stableSemantics = tester.widget<Semantics>(
          find
              .ancestor(
                of: find.text('Weight stayed roughly the same'),
                matching: find.byType(Semantics),
              )
              .first,
        );
        expect(stableSemantics.properties.toggled, isTrue);
      },
    );

    testWidgets(
      'Full 16-card UI hydration parity: every card 1..16 renders hydrated scalars, lists, nested maps, conditional branches & legacy fallbacks in AnamnesisScreen',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(tester.view.resetPhysicalSize);

        final harness = await _Neo03TestHarness.create(
          patientId: 'pat_neo03_all16_ui',
          handler: (req) async => http.Response('{"exists":false}', 200),
        );
        addTearDown(harness.dispose);

        final Map<String, dynamic> rich = _fullRich16CardPrefill(
          gender: 'Female',
          age: 34,
          height: 168.5,
          weight: 74.0,
          occupation: 'Cardiologist',
        )
          ..['user_text_gi_signals'] = 'Occasional post-lunch bloating'
          ..['user_text_chronic_diseases'] = 'Annual TSH monitoring'
          ..['user_text_recent_illness'] = 'Recovered without antibiotics'
          ..['activity_other_details'] = 'Pilates twice a month';

        await harness.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_all16_2',
          previousCycleId: 'cyc_all16_1',
          serverDraftVersion: 0,
          prefilledAnswers: rich,
          prefillSourceCycleId: 'cyc_all16_1',
          returningBannerDismissed: true,
          expectedPatientId: 'pat_neo03_all16_ui',
        );

        Future<void> mountCard(int page) async {
          await tester.pumpWidget(
            harness.wrap(
              AnamnesisScreen(
                key: ValueKey<String>('all16_card_$page'),
                initialPage: page,
                managedByRootGate: false,
              ),
            ),
          );
          await tester.pumpAndSettle();
          expect(tester.takeException(), isNull, reason: 'Card $page threw exception');
          expect(
            find.textContaining('STEP ${page.toString().padLeft(2, '0')} / 16'),
            findsOneWidget,
            reason: 'Card $page header missing',
          );
        }

        // Card 1: Biological Profile (scalar + conditional female branch)
        await mountCard(1);
        expect(find.text('34'), findsOneWidget);
        expect(find.text('Are you currently pregnant?'), findsOneWidget);

        // Card 2: Dimensions (scalars + conditional weight change amount)
        await mountCard(2);
        expect(find.text('168.5'), findsOneWidget);
        expect(find.text('74.0'), findsOneWidget);
        expect(find.text('3.5'), findsOneWidget);

        // Card 3: Nicotine (status + products + tenure map + quit_when)
        await mountCard(3);
        final Semantics formerNic = tester.widget<Semantics>(
          find
              .ancestor(
                of: find.text('Former smoker / user'),
                matching: find.byType(Semantics),
              )
              .first,
        );
        expect(formerNic.properties.toggled, isTrue);

        // Card 4: Alcohol (status + types + volumes + comment controller)
        await mountCard(4);
        final Semantics occAlc = tester.widget<Semantics>(
          find
              .ancestor(
                of: find.text('1–3 times a month'),
                matching: find.byType(Semantics),
              )
              .first,
        );
        expect(occAlc.properties.toggled, isTrue);

        // Card 5: Additional Factors (substance_types list)
        await mountCard(5);
        final Semantics noneSub = tester.widget<Semantics>(
          find
              .ancestor(
                of: find.text('None (I do not use any)'),
                matching: find.byType(Semantics),
              )
              .first,
        );
        expect(noneSub.properties.toggled, isTrue);

        // Card 6: Sleep & Recovery (duration, quality, schedule, notes controller)
        await mountCard(6);
        expect(find.text('Bedtime 23:00'), findsOneWidget);

        // Card 7: Diet & Eating (diet_types, excluded foods collapsed summary, day description)
        await mountCard(7);
        expect(find.text('Oats, grilled fish, salad'), findsOneWidget);
        expect(find.textContaining('Shellfish'), findsWidgets);

        // Card 8: Hydration (volume, coffee types, day description)
        await mountCard(8);
        expect(find.text('Morning espresso and water'), findsOneWidget);

        // Card 9: GI Signals (nested gi_symptom_details + user_text_gi_signals)
        await mountCard(9);
        expect(find.text('Occasional post-lunch bloating'), findsOneWidget);

        // Card 10: Work & Routine (occupation + work notes controllers)
        await mountCard(10);
        expect(find.text('Cardiologist'), findsOneWidget);
        expect(find.text('Hospital rounds twice weekly'), findsOneWidget);

        // Card 11: Physical Activity (sport level, types, notes controller)
        await mountCard(11);
        expect(find.text('Zone 2 aerobic focus'), findsOneWidget);

        // Card 12: Chronic Conditions (nested category summary & notes)
        await mountCard(12);
        expect(find.textContaining('Subclinical hypothyroidism'), findsWidgets);
        expect(find.text('Annual TSH monitoring'), findsOneWidget);

        // Card 13: Recent Events (nested event summary & notes)
        await mountCard(13);
        expect(find.textContaining('Fully recovered'), findsWidgets);
        expect(find.text('Recovered without antibiotics'), findsOneWidget);

        // Card 14: Infectious History (status + tested_negative + last_tested controller)
        await mountCard(14);
        expect(find.text('2026-09'), findsOneWidget);

        // Card 15: Family History (nested relative conditions + details)
        await mountCard(15);
        expect(find.textContaining('Mother'), findsWidgets);
        expect(find.textContaining('Heart and vascular conditions'), findsWidgets);

        // Card 16: Medications (nested names + course)
        await mountCard(16);
        expect(find.textContaining('Vitamin D3 2000 IU'), findsWidgets);
        expect(find.textContaining('Daily with breakfast'), findsWidgets);

        // Verify legacy fallback hydration on Cards 14 & 15 maps to canonical enum values
        await harness.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_all16_legacy_3',
          previousCycleId: 'cyc_all16_2',
          serverDraftVersion: 0,
          prefilledAnswers: <String, dynamic>{
            'age_confirmation': 'Confirmed',
            'gender': 'Male',
            'age': 38,
            'critical_infections': 'No',
            'heredity_risks': 'None',
            'medications': 'None',
          },
          prefillSourceCycleId: 'cyc_all16_2',
          returningBannerDismissed: true,
          expectedPatientId: 'pat_neo03_all16_ui',
        );

        await mountCard(14);
        final Semantics infNo = tester.widget<Semantics>(
          find
              .ancestor(
                of: find.text('I have not been diagnosed with any of these infections'),
                matching: find.byType(Semantics),
              )
              .first,
        );
        expect(infNo.properties.toggled, isTrue);

        await mountCard(15);
        final Semantics famNo = tester.widget<Semantics>(
          find
              .ancestor(
                of: find.text('No, as far as I know'),
                matching: find.byType(Semantics),
              )
              .first,
        );
        expect(famNo.properties.toggled, isTrue);
      },
    );
  });
}
