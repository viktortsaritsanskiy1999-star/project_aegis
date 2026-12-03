import 'dart:async';
import 'dart:convert';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/widgets/anamnesis_obsidian_ui.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

String _navTestJwt({required String patientId, required String deviceId}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(utf8.encode(json.encode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': deviceId,
        'did': deviceId,
        'scope':
            'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write',
        'type': 'access',
        'exp': DateTime.now()
                .toUtc()
                .add(const Duration(hours: 2))
                .millisecondsSinceEpoch ~/
            1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig_nav';
}

Future<({VaultService vault, AuthSessionManager auth, AegisApiClient api})>
    _createNavDeps({
  required String patientId,
  Future<http.Response> Function(http.Request)? handler,
}) async {
  SharedPreferences.setMockInitialValues(<String, Object>{});
  final tokenStorage = InMemoryAuthTokenStorage();
  final now = DateTime.now().toUtc();
  await tokenStorage.saveSession(
    AuthSession(
      accessToken: _navTestJwt(patientId: patientId, deviceId: 'dev_$patientId'),
      refreshToken: 'rt_$patientId',
      expiresIn: 3600,
      expiresAt: now.add(const Duration(hours: 2)),
      refreshExpiresAt: now.add(const Duration(days: 30)),
      patientId: patientId,
      deviceId: 'dev_$patientId',
      scope:
          'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write',
    ),
  );
  final api = AegisApiClient(
    baseUrl: 'http://127.0.0.1:8080',
    client: MockClient(
      handler ??
          (req) async => http.Response(
                json.encode(<String, dynamic>{
                  'exists': false,
                  'draft_version': 1,
                  'client_sequence': 1,
                  'last_completed_card': 1,
                  'is_finalized': false,
                  'answers': <String, dynamic>{},
                }),
                200,
                headers: const {'content-type': 'application/json'},
              ),
    ),
  );
  final auth = AuthSessionManager(apiClient: api, storage: tokenStorage);
  await auth.initialize();
  final vault = VaultService(storage: InMemoryVaultStorage());
  vault.bindAuthSessionManager(auth);
  await vault.setActivePatientId(patientId);
  return (vault: vault, auth: auth, api: api);
}

Widget _wrapAnamnesis({
  required VaultService vault,
  required AuthSessionManager auth,
  required AegisApiClient api,
  required Widget child,
}) {
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vault),
      Provider<AegisApiClient>.value(value: api),
      ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
    ],
    child: MaterialApp(
      theme: ThemeData.dark(useMaterial3: true),
      home: child,
    ),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  group('STEP 01–16 Anamnesis Back & System Back Navigation Contract', () {
    testWidgets(
      'Primary onboarding: Page 0 confirm -> STEP 01 hides Back (44x44 placeholder), system Back never returns to Age Gate; STEP 02 on-screen & system Back return to STEP 01',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(tester.view.resetPhysicalSize);

        final deps = await _createNavDeps(patientId: 'pat_nav_onb');
        addTearDown(() {
          deps.vault.dispose();
          deps.auth.dispose();
          deps.api.close();
        });

        await tester.pumpWidget(
          _wrapAnamnesis(
            vault: deps.vault,
            auth: deps.auth,
            api: deps.api,
            child: const AnamnesisScreen(
              initialPage: 0,
              managedByRootGate: true,
            ),
          ),
        );
        await tester.pumpAndSettle();

        // Accept Page 0 Age Gate / Consent
        expect(find.text('Clinical & Age Clearance'), findsOneWidget);
        await tester.tap(find.byKey(const Key('age_gate_card_0')));
        await tester.tap(find.byKey(const Key('age_gate_card_1')));
        await tester.tap(find.byKey(const Key('age_gate_card_2')));
        await tester.pumpAndSettle();
        await tester.ensureVisible(
          find.byKey(const Key('age_gate_initialize_button')),
        );
        await tester.tap(find.byKey(const Key('age_gate_initialize_button')));
        await tester.pumpAndSettle();

        // Arrived on STEP 01: NO visual Back button, 44x44 placeholder preserves alignment
        expect(find.text('STEP 01 / 16 :: BIO PROFILE'), findsOneWidget);
        expect(find.byKey(const Key('anamnesis_header_back_button')), findsNothing);
        expect(find.byIcon(Icons.arrow_back_rounded), findsNothing);
        expect(
          tester.getSize(find.byKey(const Key('anamnesis_header_back_placeholder'))),
          const Size(44, 44),
        );

        // Header label stays horizontally aligned with the 44px leading slot
        final double step1LabelLeft =
            tester.getTopLeft(find.byKey(const Key('anamnesis_step_label'))).dx;

        // System Android Back / gesture on STEP 01 MUST NOT navigate back to Page 0 Age Gate
        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.text('Clinical & Age Clearance'), findsNothing);
        expect(find.text('STEP 01 / 16 :: BIO PROFILE'), findsOneWidget);

        // Complete STEP 01 -> advance to STEP 02
        await tester.tap(find.byKey(const Key('bio_profile_gender_male')));
        await tester.enterText(
          find.descendant(
            of: find.byKey(const Key('bio_profile_age_input')),
            matching: find.byType(TextField),
          ),
          '32',
        );
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pumpAndSettle();

        // STEP 02 has visible Back button & identical horizontal label alignment
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        expect(find.byKey(const Key('anamnesis_header_back_button')), findsOneWidget);
        expect(find.byKey(const Key('anamnesis_header_back_placeholder')), findsNothing);
        final double step2LabelLeft =
            tester.getTopLeft(find.byKey(const Key('anamnesis_step_label'))).dx;
        expect(step2LabelLeft, equals(step1LabelLeft));

        // System Android Back / gesture on STEP 02 returns cleanly to STEP 01
        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.text('STEP 01 / 16 :: BIO PROFILE'), findsOneWidget);
        expect(find.byKey(const Key('anamnesis_header_back_button')), findsNothing);
        expect(find.text('Clinical & Age Clearance'), findsNothing);

        // Advance back to STEP 02 and verify on-screen Back button also returns to STEP 01
        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        await tester.tap(find.byKey(const Key('anamnesis_header_back_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 01 / 16 :: BIO PROFILE'), findsOneWidget);
        expect(find.text('Clinical & Age Clearance'), findsNothing);
      },
    );

    testWidgets(
      'Returning NEO cycle: STEP 01 hides Back (44x44 placeholder), system Back never returns to Age Gate; STEP 02 on-screen & system Back return to STEP 01',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(tester.view.resetPhysicalSize);

        final deps = await _createNavDeps(patientId: 'pat_nav_neo');
        addTearDown(() {
          deps.vault.dispose();
          deps.auth.dispose();
          deps.api.close();
        });

        await deps.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_nav_neo_2',
          previousCycleId: 'cyc_nav_neo_1',
          serverDraftVersion: 0,
          prefilledAnswers: <String, dynamic>{
            'age_confirmation': 'Confirmed',
            'gender': 'Male',
            'age': 35,
            'height': 180.0,
            'weight': 78.0,
            'weight_change_status': 'Stable',
          },
          prefillSourceCycleId: 'cyc_nav_neo_1',
          returningBannerDismissed: false,
          expectedPatientId: 'pat_nav_neo',
        );

        await tester.pumpWidget(
          _wrapAnamnesis(
            vault: deps.vault,
            auth: deps.auth,
            api: deps.api,
            child: const AnamnesisScreen(
              initialPage: 1,
              managedByRootGate: true,
            ),
          ),
        );
        await tester.pumpAndSettle();

        // STEP 01 in NEO: Returning Cycle Banner visible, NO Back button, 44x44 placeholder
        expect(find.text('STEP 01 / 16 :: BIO PROFILE'), findsOneWidget);
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsOneWidget);
        expect(find.byKey(const Key('anamnesis_header_back_button')), findsNothing);
        expect(find.byIcon(Icons.arrow_back_rounded), findsNothing);
        expect(
          tester.getSize(find.byKey(const Key('anamnesis_header_back_placeholder'))),
          const Size(44, 44),
        );

        // System Back on NEO STEP 01 MUST NOT return to Page 0 Age Gate
        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.text('Clinical & Age Clearance'), findsNothing);
        expect(find.text('STEP 01 / 16 :: BIO PROFILE'), findsOneWidget);

        // Advance to STEP 02 -> system Back returns to STEP 01 (with banner dismissed)
        await tester.tap(find.byKey(const Key('bio_profile_next_button')));
        await tester.pumpAndSettle();
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        expect(find.byKey(const Key('anamnesis_header_back_button')), findsOneWidget);

        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.text('STEP 01 / 16 :: BIO PROFILE'), findsOneWidget);
        expect(find.byKey(const Key('returning_cycle_banner_container')), findsNothing);
        expect(find.byKey(const Key('anamnesis_header_back_button')), findsNothing);
      },
    );

    testWidgets(
      'Submitting lock: during _isSubmitting on STEP 16, both on-screen Back and system Android Back remain strictly blocked',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(tester.view.resetPhysicalSize);

        final Completer<http.Response> m1Completer = Completer<http.Response>();
        final deps = await _createNavDeps(
          patientId: 'pat_nav_submit',
          handler: (req) async {
            if (req.url.path == '/api/v1/client/cascade/intake/anamnesis') {
              return m1Completer.future;
            }
            return http.Response(
              json.encode(<String, dynamic>{
                'exists': true,
                'draft_version': 2,
                'client_sequence': 2,
                'last_completed_card': 16,
                'is_finalized': false,
                'answers': <String, dynamic>{},
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          },
        );
        addTearDown(() {
          if (!m1Completer.isCompleted) {
            m1Completer.complete(http.Response('{"status":"ok"}', 200));
          }
          deps.vault.dispose();
          deps.auth.dispose();
          deps.api.close();
        });

        // Seed full valid 16-card payload so STEP 16 Finish enters _isSubmitting
        await deps.vault.prepareForNeoReassessment(
          newCycleId: 'cyc_nav_sub_2',
          previousCycleId: 'cyc_nav_sub_1',
          serverDraftVersion: 0,
          prefilledAnswers: <String, dynamic>{
            'age_confirmation': 'Confirmed',
            'gender': 'Male',
            'age': 35,
            'height': 180,
            'weight': 78,
            'weight_change_status': 'Stable',
            'nicotine_status': 'Never',
            'alcohol_status': 'Non-drinker',
            'spec_factors': 'None',
            'substance_types': <String>['None'],
            'sleep_duration': '7–8 hours',
            'sleep_quality': 'Good',
            'sleep_symptoms': <String>['None of the above'],
            'sleep_schedule': 'Consistent',
            'diet_types': 'Balanced',
            'diet_habits': 'Regular',
            'drinks_total_volume': '2 L',
            'gi_signals': 'None',
            'work_type': 'Mostly seated',
            'work_occupation': 'Engineer',
            'work_stress': 'Low',
            'sport_level': 'Regular',
            'chronic_diseases': 'No diagnosed chronic conditions',
            'chronic_categories': <String>['No diagnosed chronic conditions'],
            'recent_illness': 'None of the above',
            'recent_events': <String>['None of the above'],
            'critical_infections': 'I have not been diagnosed with any of these infections',
            'infectious_history_status':
                'I have not been diagnosed with any of these infections',
            'heredity_risks': 'No, as far as I know',
            'family_history_status': 'No, as far as I know',
            'medications': 'No',
            'medications_status': 'No',
          },
          prefillSourceCycleId: 'cyc_nav_sub_1',
          returningBannerDismissed: true,
          expectedPatientId: 'pat_nav_submit',
        );

        await tester.pumpWidget(
          _wrapAnamnesis(
            vault: deps.vault,
            auth: deps.auth,
            api: deps.api,
            child: const AnamnesisScreen(
              initialPage: 16,
              managedByRootGate: true,
            ),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.text('STEP 16 / 16 :: MEDICATIONS'), findsOneWidget);

        // Tap FINISH to enter _isSubmitting
        await tester.tap(find.byKey(const Key('meds_finish_button')));
        await tester.pump(const Duration(milliseconds: 50));

        // On-screen Back is disabled during submission
        final AnamnesisStepHeader header = tester.widget<AnamnesisStepHeader>(
          find.byType(AnamnesisStepHeader),
        );
        expect(header.onBack, isNull);

        // System Android Back / gesture is strictly blocked during submission
        await tester.binding.handlePopRoute();
        await tester.pump(const Duration(milliseconds: 50));
        expect(find.text('STEP 16 / 16 :: MEDICATIONS'), findsOneWidget);

        // Complete request cleanly
        m1Completer.complete(
          http.Response(
            json.encode(<String, dynamic>{
              'cycle_id': 'cyc_nav_sub_2',
              'intake_version': 1,
              'payload_hash': 'hash_nav_sub_2',
              'status': 'completed',
              'summary': 'OK',
            }),
            200,
            headers: const {'content-type': 'application/json'},
          ),
        );
        await tester.pumpAndSettle();
      },
    );
  });
}
