import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/vault_service.dart';

String _jwt({
  required String patientId,
  required String deviceId,
  int expSecondsFromNow = 7200,
  String scope =
      'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write',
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
        'exp': DateTime.now()
                .add(Duration(seconds: expSecondsFromNow))
                .millisecondsSinceEpoch ~/
            1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

List<Map<String, dynamic>> _sampleReportsJson(String cycleId) {
  return [
    {
      'report_id': 'rep_${cycleId}_overall',
      'cycle_id': cycleId,
      'model': 'gemini-3.1-pro-preview',
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Integral Consilium Summary',
        'summary': 'Baseline physiological profile confirmed and verified.',
        'report_date': '2026-11-30',
        'highlights': ['Baseline verified.'],
      },
      'created_at': '2026-11-30T08:00:00Z',
    },
    {
      'report_id': 'rep_${cycleId}_cvs',
      'cycle_id': cycleId,
      'model': 'gemini-3.6-flash',
      'report_type': 'system_user_report_cvs',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Cardiovascular System',
        'summary': 'Sinus rhythm stable.',
        'report_date': '2026-11-30',
        'system_key': 'cvs',
        'has_changes': false,
        'highlights': ['Resting HR optimal'],
        'entries': [],
      },
      'created_at': '2026-11-30T08:00:00Z',
    },
  ];
}

Future<AuthSessionManager> _createAuthenticatedSession({
  required InMemoryAuthTokenStorage authStorage,
  required AegisApiClient apiClient,
  required String patientId,
  String? deviceId,
}) async {
  final String resolvedDeviceId = deviceId ?? 'dev_s24_$patientId';
  final nowUtc = DateTime.now().toUtc();
  final session = AuthSession(
    accessToken: _jwt(patientId: patientId, deviceId: resolvedDeviceId),
    refreshToken: 'ref_$patientId',
    expiresIn: 7200,
    expiresAt: nowUtc.add(const Duration(hours: 2)),
    refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
    patientId: patientId,
    deviceId: resolvedDeviceId,
    scope: AegisScopes.standardDeviceScopes.join(' '),
  );
  await authStorage.saveSession(session);
  final authManager = AuthSessionManager(
    apiClient: apiClient,
    storage: authStorage,
  );
  await authManager.initialize();
  return authManager;
}

Future<void> _seedVaultForConsilium(
  VaultService vault, {
  required String cycleId,
  required String patientId,
}) async {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  await vault.syncOnboardingStateFromServerStatus(
    ClientCascadeStatusResponse(
      patientId: patientId,
      deviceId: 'dev_$patientId',
      hasActiveCycle: true,
      activeCycleId: cycleId,
      hasPreparatoryAnamnesis: true,
      hasPreparatoryEcg: true,
      hasPreparatoryLabs: true,
    ),
    expectedPatientId: patientId,
  );
  await vault.markOnboardingTelemetryDone(cycleId: cycleId);
  await vault.markConsiliumLaunchedForCycle(
    cycleId: cycleId,
    hasLabs: true,
    expectedPatientId: patientId,
  );
}

Widget _buildConsiliumHarness({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
}) {
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      Provider<AegisApiClient>.value(value: apiClient),
    ],
    child: MaterialApp(
      debugShowCheckedModeBanner: false,
      home: AegisConsiliumScreen(
        apiClient: apiClient,
        authSessionManager: authManager,
        vaultService: vaultService,
        managedByRootGate: true,
      ),
    ),
  );
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
  });

  group('AEGIS C4-E.3 — Consilium Active Targeted Bugfixes', () {
    testWidgets(
      '1, 2, 3 & 5. Samsung Galaxy S24+ viewport (412x892): No "Running Primary Consilium..." spinner plate; '
      'BACKGROUND SAFE is fully visible with zero overlap; DEPUTY -> CHIEF -> delayed DEPUTY -> COMPLETED '
      'never rolls back visually; CONSENSUS REACHED replaces BACKGROUND SAFE with OPEN HEALTH DASHBOARD via AnimatedSwitcher',
      (WidgetTester tester) async {
        // Set Samsung Galaxy S24+ logical viewport (412 x 892)
        await tester.binding.setSurfaceSize(const Size(412, 892));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        const String patientId = 'pat_c4e3_s24';
        const String cycleId = 'cycle_c4e3_1';
        const List<String> all8Specs = <String>[
          'cvs',
          'gi_tract',
          'respiratory',
          'nervous',
          'musculoskeletal',
          'kidneys',
          'immune',
          'endocrine',
        ];

        // Sequence of status snapshots returned by GET /api/v1/client/cascade/status:
        // Poll 1 (initial _checkReadiness): in-flight at DEPUTY (`deputy_review`)
        // Poll 2 (+2s): advances to CHIEF (`chief_synthesis`)
        // Poll 3 (+2s): STALE / OUT-OF-ORDER response reporting DEPUTY (`deputy_review`, deputy_completed: false)
        // Poll 4 (+2s): server finished Chief synthesis (`completed`) -> CONSENSUS REACHED
        int statusCallIndex = 0;

        final authStorage = InMemoryAuthTokenStorage();
        final mockHttp = MockClient((http.Request request) async {
          if (request.url.path.endsWith('/client/cascade/status')) {
            statusCallIndex++;
            if (statusCallIndex == 1) {
              // 1. DEPUTY stage
              return http.Response(
                jsonEncode(<String, dynamic>{
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_type': 'INITIAL',
                  'cycle_state': 'ACTIVE',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': false,
                  'primary_consilium_status': 'running',
                  'primary_consilium_stage': 'deputy_review',
                  'primary_consilium_in_flight': true,
                  'primary_consilium_in_flight_idempotency_key':
                      'run_primary_$cycleId',
                  'primary_consilium_completed_specialists': all8Specs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': false,
                  'primary_consilium_chief_completed': false,
                }),
                200,
                headers: <String, String>{'content-type': 'application/json'},
              );
            } else if (statusCallIndex == 2) {
              // 2. CHIEF stage
              return http.Response(
                jsonEncode(<String, dynamic>{
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_type': 'INITIAL',
                  'cycle_state': 'ACTIVE',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': false,
                  'primary_consilium_status': 'running',
                  'primary_consilium_stage': 'chief_synthesis',
                  'primary_consilium_in_flight': true,
                  'primary_consilium_in_flight_idempotency_key':
                      'run_primary_$cycleId',
                  'primary_consilium_completed_specialists': all8Specs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': true,
                  'primary_consilium_chief_completed': false,
                }),
                200,
                headers: <String, String>{'content-type': 'application/json'},
              );
            } else if (statusCallIndex == 3) {
              // 3. DELAYED / STALE DEPUTY response arriving AFTER CHIEF!
              return http.Response(
                jsonEncode(<String, dynamic>{
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_type': 'INITIAL',
                  'cycle_state': 'ACTIVE',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': false,
                  'primary_consilium_status': 'running',
                  'primary_consilium_stage': 'deputy_review',
                  'primary_consilium_in_flight': true,
                  'primary_consilium_in_flight_idempotency_key':
                      'run_primary_$cycleId',
                  'primary_consilium_completed_specialists': all8Specs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': false,
                  'primary_consilium_chief_completed': false,
                }),
                200,
                headers: <String, String>{'content-type': 'application/json'},
              );
            } else {
              // 4. COMPLETED on server
              return http.Response(
                jsonEncode(<String, dynamic>{
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_type': 'INITIAL',
                  'cycle_state': 'ACTIVE',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': true,
                  'is_neo_reassessment': false,
                  'primary_consilium_status': 'completed',
                  'primary_consilium_stage': 'completed',
                  'primary_consilium_in_flight': false,
                  'primary_consilium_completed_specialists': all8Specs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': true,
                  'primary_consilium_chief_completed': true,
                }),
                200,
                headers: <String, String>{'content-type': 'application/json'},
              );
            }
          }

          if (request.url.path.endsWith('/reports/client')) {
            return http.Response(
              jsonEncode(_sampleReportsJson(cycleId)),
              200,
              headers: <String, String>{'content-type': 'application/json'},
            );
          }

          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockHttp,
        );
        final auth = await _createAuthenticatedSession(
          authStorage: authStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(authSessionManager: auth);
        await _seedVaultForConsilium(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );

        await tester.pumpWidget(
          _buildConsiliumHarness(
            apiClient: apiClient,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));
        expect(tester.takeException(), isNull);

        // Check 1: During active execution (at DEPUTY stage), "Running Primary Consilium..." is completely absent
        expect(find.textContaining('Running Primary Consilium'), findsNothing);
        expect(
          find.byKey(const Key('consilium_executing_indicator')),
          findsNothing,
        );

        // BACKGROUND SAFE notice and INSIGHT CARD are both completely visible with zero overlap
        final Finder insightFinder =
            find.byKey(const Key('consilium_insight_card'));
        final Finder bgNoticeFinder =
            find.byKey(const Key('consilium_background_notice'));
        expect(insightFinder, findsOneWidget);
        expect(bgNoticeFinder, findsOneWidget);
        expect(find.text('BACKGROUND SAFE'), findsOneWidget);
        expect(
          find.text(
            'Analysis continues on the server if you leave the app. Check progress when you return.',
          ),
          findsOneWidget,
        );
        final Rect insightRect = tester.getRect(insightFinder);
        final Rect bgNoticeRect = tester.getRect(bgNoticeFinder);
        expect(insightRect.overlaps(bgNoticeRect), isFalse);
        expect(bgNoticeRect.bottom, lessThanOrEqualTo(892.0));

        // Verify initial stage is DEPUTY
        expect(find.text('DEPUTY'), findsOneWidget);
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_02_status')))
              .data,
          equals('active'),
        );
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_03_status')))
              .data,
          equals('queued'),
        );

        // Advance timer by 2s -> Poll 2 arrives (CHIEF stage)
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 50));
        expect(tester.takeException(), isNull);

        expect(find.text('CHIEF'), findsOneWidget);
        expect(find.text('DEPUTY'), findsNothing);
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_02_status')))
              .data,
          equals('done'),
        );
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_03_status')))
              .data,
          equals('active'),
        );

        // Check 3: Advance timer by 2s -> Poll 3 arrives (delayed DEPUTY response!)
        // Must NOT roll back to DEPUTY!
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 50));
        expect(tester.takeException(), isNull);

        expect(find.text('CHIEF'), findsOneWidget);
        expect(find.text('DEPUTY'), findsNothing);
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_02_status')))
              .data,
          equals('done'),
        );
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_03_status')))
              .data,
          equals('active'),
        );
        expect(
          find.text(
            'Chief Physician synthesizing integral clinical strategy...',
          ),
          findsOneWidget,
        );

        // Check 2: Advance timer by 2s -> Poll 4 arrives (COMPLETED -> CONSENSUS REACHED)
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 350));
        expect(tester.takeException(), isNull);

        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(
          find.byKey(const Key('consensus_reached_check_icon')),
          findsOneWidget,
        );
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_03_status')))
              .data,
          equals('done'),
        );

        // AnimatedSwitcher replaced BACKGROUND SAFE with OPEN HEALTH DASHBOARD without overlap
        expect(
          find.byKey(const Key('consilium_background_notice')),
          findsNothing,
        );
        final Finder openDashboardFinder =
            find.byKey(const Key('goto_atlas_btn'));
        expect(openDashboardFinder, findsOneWidget);
        expect(find.text('OPEN HEALTH DASHBOARD'), findsOneWidget);

        final Rect insightFinalRect = tester.getRect(insightFinder);
        final Rect buttonFinalRect = tester.getRect(openDashboardFinder);
        expect(insightFinalRect.overlaps(buttonFinalRect), isFalse);
        expect(buttonFinalRect.bottom, lessThanOrEqualTo(892.0));
      },
    );

    testWidgets(
      '4. Failure / Interruption transition works from CHIEF, RETRY CONSILIUM resets displayed progress for the new attempt, '
      'and a late polling response from the old attempt cannot mutate the new attempt stage',
      (WidgetTester tester) async {
        await tester.binding.setSurfaceSize(const Size(412, 892));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        const String patientId = 'pat_c4e3_retry';
        const String cycleId = 'cycle_c4e3_retry_1';
        const List<String> all8Specs = <String>[
          'cvs',
          'gi_tract',
          'respiratory',
          'nervous',
          'musculoskeletal',
          'kidneys',
          'immune',
          'endocrine',
        ];

        int statusCallIndex = 0;
        final Completer<http.Response> runPrimaryCompleter =
            Completer<http.Response>();

        final authStorage = InMemoryAuthTokenStorage();
        final mockHttp = MockClient((http.Request request) async {
          if (request.url.path.endsWith('/client/cascade/status')) {
            statusCallIndex++;
            if (statusCallIndex == 1) {
              // Attempt 1: In-flight at CHIEF
              return http.Response(
                jsonEncode(<String, dynamic>{
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_type': 'INITIAL',
                  'cycle_state': 'ACTIVE',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': false,
                  'primary_consilium_status': 'running',
                  'primary_consilium_stage': 'chief_synthesis',
                  'primary_consilium_in_flight': true,
                  'primary_consilium_in_flight_idempotency_key':
                      'run_primary_attempt_1',
                  'primary_consilium_completed_specialists': all8Specs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': true,
                  'primary_consilium_chief_completed': false,
                }),
                200,
                headers: <String, String>{'content-type': 'application/json'},
              );
            } else if (statusCallIndex == 2) {
              // Attempt 1 fails at chief_synthesis
              return http.Response(
                jsonEncode(<String, dynamic>{
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_type': 'INITIAL',
                  'cycle_state': 'ACTIVE',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': false,
                  'primary_consilium_status': 'failed',
                  'primary_consilium_stage': 'chief_synthesis',
                  'primary_consilium_failed_stage': 'chief_synthesis',
                  'primary_consilium_error_code': 'MODEL_TIMEOUT',
                  'primary_consilium_in_flight': false,
                  'primary_consilium_completed_specialists': all8Specs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': true,
                  'primary_consilium_chief_completed': false,
                }),
                200,
                headers: <String, String>{'content-type': 'application/json'},
              );
            } else if (statusCallIndex == 3) {
              // Pre-flight status check on RETRY CONSILIUM (server still shows previous failed state before POST /run-primary arrives)
              return http.Response(
                jsonEncode(<String, dynamic>{
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_type': 'INITIAL',
                  'cycle_state': 'ACTIVE',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': false,
                  'primary_consilium_status': 'failed',
                  'primary_consilium_stage': 'chief_synthesis',
                  'primary_consilium_failed_stage': 'chief_synthesis',
                  'primary_consilium_error_code': 'MODEL_TIMEOUT',
                  'primary_consilium_in_flight': false,
                  'primary_consilium_completed_specialists': all8Specs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': true,
                  'primary_consilium_chief_completed': false,
                }),
                200,
                headers: <String, String>{'content-type': 'application/json'},
              );
            } else {
              // Attempt 2 live poll after POST /run-primary starts:
              // New attempt is at 3/8 specialists (`specialists_parallel`)
              return http.Response(
                jsonEncode(<String, dynamic>{
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'cycle_type': 'INITIAL',
                  'cycle_state': 'ACTIVE',
                  'has_preparatory_anamnesis': true,
                  'has_preparatory_labs': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': false,
                  'primary_consilium_status': 'running',
                  'primary_consilium_stage': 'specialists_parallel',
                  'primary_consilium_in_flight': true,
                  'primary_consilium_in_flight_idempotency_key':
                      'run_primary_attempt_2',
                  'primary_consilium_completed_specialists': const <String>[
                    'cvs',
                    'nervous',
                    'kidneys',
                  ],
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': false,
                  'primary_consilium_chief_completed': false,
                }),
                200,
                headers: <String, String>{'content-type': 'application/json'},
              );
            }
          }

          if (request.url.path.endsWith('/client/cascade/run-primary')) {
            return runPrimaryCompleter.future;
          }

          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockHttp,
        );
        final auth = await _createAuthenticatedSession(
          authStorage: authStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(authSessionManager: auth);
        await _seedVaultForConsilium(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );

        await tester.pumpWidget(
          _buildConsiliumHarness(
            apiClient: apiClient,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        // Initially at CHIEF
        expect(find.text('CHIEF'), findsOneWidget);

        // Poll 2 arrives: FAILED at chief_synthesis
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.byKey(const Key('retry_consilium_btn')), findsOneWidget);
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_03_status')))
              .data,
          equals('failed'),
        );

        // User taps RETRY CONSILIUM -> new attempt starts and immediately clears the old failed CHIEF stage!
        await tester.tap(find.byKey(const Key('retry_consilium_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        // Immediately upon starting retry, old CHIEF stage is reset to 0/8 specialists (never stuck on old CHIEF!)
        expect(find.text('0/8'), findsOneWidget);
        expect(find.text('CHIEF'), findsNothing);
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_01_status')))
              .data,
          equals('active'),
        );
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_02_status')))
              .data,
          equals('queued'),
        );
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_03_status')))
              .data,
          equals('queued'),
        );

        // Advance 2s for first live poll of Attempt 2 -> updates to 3/8 specialists
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.text('3/8'), findsOneWidget);
        expect(find.text('CHIEF'), findsNothing);
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_01_status')))
              .data,
          equals('active'),
        );
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_02_status')))
              .data,
          equals('queued'),
        );
        expect(
          tester
              .widget<Text>(find.byKey(const Key('pipeline_stage_03_status')))
              .data,
          equals('queued'),
        );

        // Cleanly complete the pending POST /run-primary request so no HTTP timeout timers remain pending
        final reportsJson = _sampleReportsJson(cycleId);
        runPrimaryCompleter.complete(
          http.Response(
            jsonEncode(<String, dynamic>{
              'cycle_id': cycleId,
              'is_neo_reassessment': false,
              'overall_report': reportsJson[0],
              'system_reports': <String, dynamic>{
                'cvs': reportsJson[1],
              },
            }),
            200,
            headers: <String, String>{'content-type': 'application/json'},
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 350));
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);
      },
    );
  });
}
