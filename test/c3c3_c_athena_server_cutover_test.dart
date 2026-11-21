// ignore_for_file: depend_on_referenced_packages
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/athena_trigger_service.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/brain_service.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';

String _buildJwt(String patientId, {String deviceId = 'dev_c3c3c'}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(
        utf8.encode(
          json.encode({
            'sub': patientId,
            'patient_id': patientId,
            'device_id': deviceId,
            'did': deviceId,
            'scope':
                'cascade:intake cascade:run cycle:read reports:read chat:read chat:write labs:read vitals:read',
            'exp': DateTime.now()
                    .toUtc()
                    .add(const Duration(hours: 2))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.c3c3c_mock_sig';
}

AuthSession _buildSession(String patientId, {String deviceId = 'dev_c3c3c'}) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildJwt(patientId, deviceId: deviceId),
    refreshToken: 'ref_$patientId',
    expiresIn: 3600,
    expiresAt: now.add(const Duration(hours: 1)),
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope:
        'cascade:intake cascade:run cycle:read reports:read chat:read chat:write labs:read vitals:read',
  );
}

List<ClientModelReportResponse> _samplePrimaryReports(String cycleId) {
  return [
    ClientModelReportResponse.fromJson({
      'report_id': 'rep_overall_$cycleId',
      'cycle_id': cycleId,
      'model': 'gemini-3.1-pro',
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Primary Consilium',
        'summary': 'Baseline established for $cycleId.',
        'report_date': '2026-11-18',
      },
      'created_at': '2026-11-18T08:00:00Z',
    }),
  ];
}

Map<String, dynamic> _statusJson({
  required String patientId,
  required String cycleId,
  bool hasActiveCycle = true,
  bool isPrimaryCompleted = true,
  bool isNeoReassessment = false,
  bool isWeeklyCompleted = false,
  bool canStartNextSprint = false,
  int? currentCalendarWeek = 1,
  int? currentCalendarDay = 2,
  bool hasUnansweredRoutineQuestion = false,
  String? activeRoutineQuestionId,
  String? activeRoutineQuestionText,
  String? latestCuratorMessageId,
}) {
  return {
    'patient_id': patientId,
    'device_id': 'dev_c3c3c',
    'has_active_cycle': hasActiveCycle,
    'active_cycle_id': cycleId,
    'is_primary_consilium_completed': isPrimaryCompleted,
    'is_neo_reassessment': isNeoReassessment,
    'current_weekly_sprint_id': 'sprint_${cycleId}_w${currentCalendarWeek ?? 1}',
    'weekly_sprint_number': currentCalendarWeek ?? 1,
    'is_weekly_consilium_completed': isWeeklyCompleted,
    'can_start_next_sprint': canStartNextSprint,
    'current_calendar_week': currentCalendarWeek,
    'current_calendar_day': currentCalendarDay,
    'has_unanswered_routine_question': hasUnansweredRoutineQuestion,
    'active_routine_question_id': activeRoutineQuestionId,
    'active_routine_question_text': activeRoutineQuestionText,
    'routine_question_reminders_count': 0,
    'can_send_routine_reminder': false,
    'latest_curator_message_id': latestCuratorMessageId,
  };
}

Widget _buildAtlasHarness({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  required TimeService timeService,
  required bool serverOwnedDailyQuestions,
}) {
  final vitals = VitalsMonitorService(timeService, vaultService);
  final health = HealthDataProvider(
    vaultService: vaultService,
    vitalsMonitorService: vitals,
  );
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<TimeService>.value(value: timeService),
      ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
      ChangeNotifierProvider<HealthDataProvider>.value(value: health),
      ChangeNotifierProvider<BrainService>(create: (_) => BrainService()),
      Provider<AthenaTriggerService>(
        create: (_) => AthenaTriggerService(
          serverOwnedDailyQuestions: serverOwnedDailyQuestions,
        ),
      ),
      ChangeNotifierProvider<VitalsSyncQueue>(
        create: (_) => VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
        ),
      ),
    ],
    child: MaterialApp(
      home: AtlasScreen(
        serverOwnedAthenaDailyQuestionsOverride: serverOwnedDailyQuestions,
      ),
    ),
  );
}

Future<void> _seedCompletedPrimaryInVault({
  required VaultService vault,
  required String patientId,
  required String cycleId,
  required int lastPromptTimeMs,
  int sprintDay = 1,
  String greetingText = 'Здравствуйте! Я Афина.',
  bool markWelcomed = true,
}) async {
  await vault.recordClientReports(
    cycleId: cycleId,
    reports: _samplePrimaryReports(cycleId),
    expectedPatientId: patientId,
  );
  if (markWelcomed) {
    vault.updateSystemFolder('global', {'athena_welcomed': true});
  }
  vault.saveCuratorChatMessage({
    'sender': 'curator',
    'text': greetingText,
  });
  vault.updateAthenaLastPromptTime(lastPromptTimeMs);
  vault.setAthenaSprintDay(sprintDay);
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  const patientA = 'patient_c3c3c_alpha';
  const patientB = 'patient_c3c3c_beta';
  const cycleA = 'cycle_c3c3c_alpha_1';
  const cycleANeo = 'cycle_c3c3c_alpha_neo_2';
  const cycleB = 'cycle_c3c3c_beta_1';

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    VaultService.resetWriteQueueForTesting();
    CuratorChatScreen.resetInFlightInitialGreetingsForTesting();
    TimeService().resetToRealTime();
  });

  tearDown(() {
    TimeService().resetToRealTime();
  });

  group('AEGIS — C3-C3.C: Retire Client Athena Daily Triggering & Safe Server Cutover', () {
    test(
      'Build-time flag AEGIS_SERVER_ATHENA_DAILY_QUESTIONS honors dart-define and defaults to false when unset',
      () {
        const hasExplicitDefine = bool.hasEnvironment(
          'AEGIS_SERVER_ATHENA_DAILY_QUESTIONS',
        );
        const expectedBuildFlag = bool.fromEnvironment(
          'AEGIS_SERVER_ATHENA_DAILY_QUESTIONS',
          defaultValue: false,
        );

        if (!hasExplicitDefine) {
          expect(
            AthenaTriggerService.defaultServerOwnedDailyQuestions,
            isFalse,
            reason:
                'Without --dart-define, AEGIS_SERVER_ATHENA_DAILY_QUESTIONS must default to false (legacy safe default)',
          );
        }

        expect(
          AthenaTriggerService.defaultServerOwnedDailyQuestions,
          expectedBuildFlag,
        );

        final defaultSvc = AthenaTriggerService();
        expect(defaultSvc.serverOwnedDailyQuestions, expectedBuildFlag);
        expect(defaultSvc.isLegacyDailyTriggerActive, !expectedBuildFlag);
        defaultSvc.dispose();

        final legacySvc = AthenaTriggerService(serverOwnedDailyQuestions: false);
        expect(legacySvc.serverOwnedDailyQuestions, isFalse);
        expect(legacySvc.isLegacyDailyTriggerActive, isTrue);
        legacySvc.dispose();

        final serverOwnedSvc = AthenaTriggerService(
          serverOwnedDailyQuestions: true,
        );
        expect(serverOwnedSvc.serverOwnedDailyQuestions, isTrue);
        expect(serverOwnedSvc.isLegacyDailyTriggerActive, isFalse);
        serverOwnedSvc.dispose();
      },
    );

    // -------------------------------------------------------------------------
    // A. Legacy mode preserves existing daily_pulse
    // -------------------------------------------------------------------------
    test(
      'A. Legacy mode (serverOwnedDailyQuestions=false) preserves existing daily_pulse trigger',
      () async {
        final vault = VaultService(storage: InMemoryVaultStorage());
        await vault.initFuture;
        await vault.setActivePatientId(patientA);
        final timeService = TimeService();
        final t0 = timeService.now.subtract(const Duration(hours: 25));

        await _seedCompletedPrimaryInVault(
          vault: vault,
          patientId: patientA,
          cycleId: cycleA,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
        );

        final chatPosts = <Map<String, dynamic>>[];
        final mockHttp = MockClient((request) async {
          if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
            return http.Response(
              json.encode(_statusJson(
                patientId: patientA,
                cycleId: cycleA,
                currentCalendarWeek: 1,
                currentCalendarDay: 2,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/chat/athena')) {
            final body = json.decode(request.body) as Map<String, dynamic>;
            chatPosts.add(body);
            return http.Response(
              json.encode({
                'reply': 'День 2: как прошло ваше утро?',
                'emergency_trigger': false,
                'cycle_id': cycleA,
                'sprint_day': 2,
                'message_id': 'msg_legacy_d2',
                'created_at': '2026-11-19T09:00:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
        final auth = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth.setSessionForTesting(
          _buildSession(patientA),
          status: AuthSessionStatus.authenticated,
        );

        final trigger = AthenaTriggerService(serverOwnedDailyQuestions: false);
        addTearDown(trigger.dispose);

        final triggered = await trigger.checkAndTrigger(
          vaultService: vault,
          timeService: timeService,
          apiClient: apiClient,
          authSessionManager: auth,
        );

        expect(triggered, isTrue);
        expect(chatPosts.length, equals(1));
        expect(chatPosts.single['event_type'], equals('daily_pulse'));
        expect(
          chatPosts.single['idempotency_key'],
          equals('athena_daily_pulse_${cycleA}_w1_d2'),
        );
        expect(vault.getCuratorChatHistory().last['text'], equals('День 2: как прошло ваше утро?'));
        expect(vault.hasUnreadAthenaMessage, isTrue);
        expect(
          vault.getSystemContext('global')['last_daily_pulse_key'],
          equals('athena_daily_pulse_${cycleA}_w1_d2'),
        );
      },
    );

    // -------------------------------------------------------------------------
    // B, C, D. Server-owned mode: 0 daily_pulse, ignores 20h+midnight & 24h+, 0 periodic timer
    // -------------------------------------------------------------------------
    test(
      'B/C/D. Server-owned mode never sends daily_pulse at 20h+midnight or 24h+, starts no periodic timer, and preserves legacy Vault keys',
      () async {
        final vault = VaultService(storage: InMemoryVaultStorage());
        await vault.initFuture;
        await vault.setActivePatientId(patientA);
        final timeService = TimeService();

        // Set anchor 21 hours ago across midnight (satisfies legacy 20h + new calendar day)
        final anchor21hAgo = DateTime(
          timeService.now.year,
          timeService.now.month,
          timeService.now.day,
          0,
          30,
        ).subtract(const Duration(hours: 21));
        await _seedCompletedPrimaryInVault(
          vault: vault,
          patientId: patientA,
          cycleId: cycleA,
          lastPromptTimeMs: anchor21hAgo.millisecondsSinceEpoch,
        );

        int statusGets = 0;
        int chatPosts = 0;
        final mockHttp = MockClient((request) async {
          if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
            statusGets++;
            return http.Response(
              json.encode(_statusJson(
                patientId: patientA,
                cycleId: cycleA,
                currentCalendarWeek: 1,
                currentCalendarDay: 2,
                hasUnansweredRoutineQuestion: false,
                latestCuratorMessageId: 'msg_init_greeting',
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/chat/athena')) {
            chatPosts++;
            return http.Response('{}', 200);
          }
          return http.Response('Not Found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
        final auth = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth.setSessionForTesting(
          _buildSession(patientA),
          status: AuthSessionStatus.authenticated,
        );

        final trigger = AthenaTriggerService(serverOwnedDailyQuestions: true);
        addTearDown(trigger.dispose);

        // B: startMonitoring does NOT start Timer.periodic and sends 0 AI POSTs
        trigger.startMonitoring(
          vaultService: vault,
          timeService: timeService,
          apiClient: apiClient,
          authSessionManager: auth,
        );
        expect(trigger.hasActivePeriodicTimer, isFalse);

        // C: 20h + local midnight check -> 0 daily_pulse POSTs
        final res20h = await trigger.checkAndTrigger();
        expect(res20h, isFalse);
        expect(chatPosts, equals(0));
        expect(statusGets, equals(1));

        // D: Advance past 24h (and 30h) via TimeService -> 0 daily_pulse POSTs
        timeService.fastForward(const Duration(hours: 26));
        await Future<void>.delayed(const Duration(milliseconds: 20));
        final res26h = await trigger.checkAndTrigger();
        expect(res26h, isFalse);
        expect(chatPosts, equals(0));

        // Legacy Vault field athena_last_prompt_time is NOT erased or mutated
        expect(
          vault.getAthenaLastPromptTime(),
          equals(anchor21hAgo.millisecondsSinceEpoch),
        );
        expect(vault.getSystemContext('global')['last_daily_pulse_key'], isNull);
        expect(vault.getCuratorChatHistory().length, equals(1));
      },
    );

    // -------------------------------------------------------------------------
    // E, F, G, H. Atlas + CuratorChat end-to-end in server-owned mode:
    //   E: Server creates Day 2 Q1 -> Atlas shows unread via GET status
    //   F: Read question -> no repeat unread; patient reply works
    //   G: Unanswered question -> Flutter initiates 0 new daily_pulse
    //   H: App resume -> GET status without AI POST
    // -------------------------------------------------------------------------
    testWidgets(
      'E/F/G/H. Server-owned Atlas shows unread on server Day 2 Q1, clears after reading, keeps unanswered without new daily_pulse, and app resume only runs GET status',
      (tester) async {
        final vault = VaultService(storage: InMemoryVaultStorage());
        await vault.initFuture;
        await vault.setActivePatientId(patientA);
        final timeService = TimeService();
        final t0 = timeService.now.subtract(const Duration(hours: 28));

        await _seedCompletedPrimaryInVault(
          vault: vault,
          patientId: patientA,
          cycleId: cycleA,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
        );
        // Mark Day 1 greeting as already seen
        await vault.markCuratorMessagesSeen(
          cycleId: cycleA,
          messageIds: ['msg_init_d1'],
          expectedPatientId: patientA,
        );

        int statusGets = 0;
        final chatPosts = <Map<String, dynamic>>[];
        bool day2QuestionCreatedByServer = true;
        bool day2QuestionUnanswered = true;
        String latestCuratorId = 'msg_d2_q1';
        String? activeRoutineId = 'rq_d2_q1';

        final historyMessages = <Map<String, dynamic>>[
          {
            'sender': 'curator',
            'text': 'Здравствуйте! Я Афина.',
            'timestamp': '2026-11-18T08:00:00Z',
            'message_id': 'msg_init_d1',
          },
          {
            'sender': 'curator',
            'text': 'День 2, вопрос №1: как вы спали сегодня ночью?',
            'timestamp': '2026-11-19T08:00:00Z',
            'message_id': 'msg_d2_q1',
          },
        ];

        final mockHttp = MockClient((request) async {
          if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
            statusGets++;
            return http.Response(
              json.encode(_statusJson(
                patientId: patientA,
                cycleId: cycleA,
                currentCalendarWeek: 1,
                currentCalendarDay: 2,
                hasUnansweredRoutineQuestion:
                    day2QuestionCreatedByServer && day2QuestionUnanswered,
                activeRoutineQuestionId:
                    day2QuestionCreatedByServer && day2QuestionUnanswered
                        ? activeRoutineId
                        : null,
                latestCuratorMessageId: latestCuratorId,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/reports')) {
            return http.Response(
              json.encode({
                'cycle_id': cycleA,
                'reports': [
                  {
                    'report_id': 'rep_overall_$cycleA',
                    'cycle_id': cycleA,
                    'model': 'gemini-3.1-pro',
                    'report_type': 'user_overall_report',
                    'privacy_level': 'client_facing',
                    'version': 1,
                    'content': {
                      'title': 'Primary Consilium',
                      'summary': 'Baseline established.',
                      'report_date': '2026-11-18',
                    },
                    'created_at': '2026-11-18T08:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/labs/ledger')) {
            return http.Response(
              json.encode({'cycle_id': cycleA, 'tests': []}),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/chat/athena/history')) {
            return http.Response(
              json.encode({
                'cycle_id': cycleA,
                'messages': historyMessages,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/chat/athena')) {
            final body = json.decode(request.body) as Map<String, dynamic>;
            chatPosts.add(body);
            // Only explicit patient reply should ever hit POST chat
            day2QuestionUnanswered = false;
            latestCuratorId = 'msg_d2_reply_q2';
            activeRoutineId = 'rq_d2_q2';
            day2QuestionUnanswered = true;
            historyMessages.add({
              'sender': 'user',
              'text': body['message'],
              'timestamp': '2026-11-19T08:15:00Z',
            });
            historyMessages.add({
              'sender': 'curator',
              'text': 'Спасибо! Уточните: просыпались ли вы ночью?',
              'timestamp': '2026-11-19T08:15:05Z',
              'message_id': 'msg_d2_reply_q2',
            });
            return http.Response(
              json.encode({
                'reply': 'Спасибо! Уточните: просыпались ли вы ночью?',
                'emergency_trigger': false,
                'cycle_id': cycleA,
                'sprint_day': 2,
                'message_id': 'msg_d2_reply_q2',
                'question_id': 'rq_d2_q2',
                'routine_question_status': 'unanswered',
                'created_at': '2026-11-19T08:15:05Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
        final auth = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth.setSessionForTesting(
          _buildSession(patientA),
          status: AuthSessionStatus.authenticated,
        );

        await tester.pumpWidget(
          _buildAtlasHarness(
            apiClient: apiClient,
            authManager: auth,
            vaultService: vault,
            timeService: timeService,
            serverOwnedDailyQuestions: true,
          ),
        );
        await tester.pumpAndSettle();

        // E: Atlas fetched GET status, set unread badge for server Day 2 Q1, with 0 AI POSTs
        expect(statusGets, greaterThanOrEqualTo(1));
        expect(chatPosts, isEmpty);
        expect(vault.hasUnreadAthenaMessage, isTrue);
        expect(vault.hasUnreadRoutineQuestion, isTrue);
        expect(vault.hasUnreadCuratorMessage, isTrue);

        // F & G: Open CuratorChatScreen -> question is read (marked seen), still unanswered -> return to Atlas
        await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
        await tester.pumpAndSettle();
        expect(find.text('День 2, вопрос №1: как вы спали сегодня ночью?'), findsOneWidget);
        expect(chatPosts, isEmpty);

        // Return to Atlas without answering yet (question is seen, still unanswered on server)
        await tester.pageBack();
        await tester.pumpAndSettle();

        // F: Read question does NOT re-trigger unread; G: unanswered question causes 0 daily_pulse POSTs
        expect(vault.hasUnreadAthenaMessage, isFalse);
        expect(chatPosts, isEmpty);

        // H: App resume triggers GET /cascade/status with 0 AI POSTs, and picks up a newly created server question!
        final statusBeforeResume = statusGets;
        latestCuratorId = 'msg_d3_q1';
        activeRoutineId = 'rq_d3_q1';
        day2QuestionUnanswered = true;

        tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
        await tester.pump();
        tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
        await tester.pumpAndSettle();

        expect(statusGets, greaterThan(statusBeforeResume));
        expect(chatPosts, isEmpty);
        expect(vault.hasUnreadAthenaMessage, isTrue);

        // Verify explicit patient reply still works normally in server-owned mode
        historyMessages.add({
          'sender': 'curator',
          'text': 'День 3, вопрос №1: измерили ли вы давление?',
          'timestamp': '2026-11-20T08:00:00Z',
          'message_id': 'msg_d3_q1',
        });
        await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
        await tester.pumpAndSettle();

        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Спал хорошо, давление 120/78.',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(chatPosts.length, equals(1));
        expect(chatPosts.single['event_type'], isNot(equals('daily_pulse')));
        expect(chatPosts.single['message'], equals('Спал хорошо, давление 120/78.'));
      },
    );

    // -------------------------------------------------------------------------
    // I. Server-owned mode + offline -> no local AI / CuratorAgent fallback
    // -------------------------------------------------------------------------
    test(
      'I. Server-owned mode + offline network error makes 0 local AI fallback and preserves Vault state',
      () async {
        final vault = VaultService(storage: InMemoryVaultStorage());
        await vault.initFuture;
        await vault.setActivePatientId(patientA);
        final timeService = TimeService();
        final t0 = timeService.now.subtract(const Duration(hours: 30));

        await _seedCompletedPrimaryInVault(
          vault: vault,
          patientId: patientA,
          cycleId: cycleA,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
        );

        int postAttempts = 0;
        final mockHttp = MockClient((request) async {
          if (request.method == 'POST') {
            postAttempts++;
          }
          throw const SocketException('No route to host (offline)');
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
        final auth = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth.setSessionForTesting(
          _buildSession(patientA),
          status: AuthSessionStatus.authenticated,
        );

        final trigger = AthenaTriggerService(serverOwnedDailyQuestions: true);
        addTearDown(trigger.dispose);

        final result = await trigger.checkAndTrigger(
          vaultService: vault,
          timeService: timeService,
          apiClient: apiClient,
          authSessionManager: auth,
        );

        expect(result, isFalse);
        expect(postAttempts, equals(0));
        expect(vault.getCuratorChatHistory().length, equals(1));
        expect(vault.hasUnreadAthenaMessage, isFalse);
        expect(vault.getAthenaLastPromptTime(), equals(t0.millisecondsSinceEpoch));
      },
    );

    // -------------------------------------------------------------------------
    // J. Server-owned mode + server flags disabled -> NO silent fallback to client AI
    // -------------------------------------------------------------------------
    test(
      'J. Server-owned mode + server daily questions disabled does NOT silently fall back to client daily_pulse',
      () async {
        final vault = VaultService(storage: InMemoryVaultStorage());
        await vault.initFuture;
        await vault.setActivePatientId(patientA);
        final timeService = TimeService();
        final t0 = timeService.now.subtract(const Duration(hours: 50));

        await _seedCompletedPrimaryInVault(
          vault: vault,
          patientId: patientA,
          cycleId: cycleA,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
        );
        await vault.markCuratorMessagesSeen(
          cycleId: cycleA,
          messageIds: ['msg_init_d1'],
          expectedPatientId: patientA,
        );

        int chatPosts = 0;
        final mockHttp = MockClient((request) async {
          if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
            // Backend has AEGIS_ENABLE_SERVER_DAILY_QUESTIONS=False: Day 3 arrived,
            // but backend created no new routine question and no new curator message.
            return http.Response(
              json.encode(_statusJson(
                patientId: patientA,
                cycleId: cycleA,
                currentCalendarWeek: 1,
                currentCalendarDay: 3,
                hasUnansweredRoutineQuestion: false,
                activeRoutineQuestionId: null,
                latestCuratorMessageId: 'msg_init_d1',
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/chat/athena')) {
            chatPosts++;
            return http.Response('{}', 200);
          }
          return http.Response('Not Found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
        final auth = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth.setSessionForTesting(
          _buildSession(patientA),
          status: AuthSessionStatus.authenticated,
        );

        final trigger = AthenaTriggerService(serverOwnedDailyQuestions: true);
        addTearDown(trigger.dispose);

        for (int i = 0; i < 3; i++) {
          final sent = await trigger.checkAndTrigger(
            vaultService: vault,
            timeService: timeService,
            apiClient: apiClient,
            authSessionManager: auth,
          );
          expect(sent, isFalse);
        }

        expect(chatPosts, equals(0));
        expect(vault.hasUnreadAthenaMessage, isFalse);
        expect(vault.getCuratorChatHistory().length, equals(1));
      },
    );

    // -------------------------------------------------------------------------
    // K. Legacy mode + HTTP 409 from server cooldown -> no false message, same Idempotency-Key
    // -------------------------------------------------------------------------
    test(
      'K. Legacy mode + HTTP 409 from server 24h cooldown persists no false message and preserves deterministic Idempotency-Key for retry',
      () async {
        final vault = VaultService(storage: InMemoryVaultStorage());
        await vault.initFuture;
        await vault.setActivePatientId(patientA);
        final timeService = TimeService();
        final t0 = timeService.now.subtract(const Duration(hours: 22));

        await _seedCompletedPrimaryInVault(
          vault: vault,
          patientId: patientA,
          cycleId: cycleA,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
        );

        bool cooldownActive = true;
        final recordedKeys = <String?>[];
        final mockHttp = MockClient((request) async {
          if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
            return http.Response(
              json.encode(_statusJson(
                patientId: patientA,
                cycleId: cycleA,
                currentCalendarWeek: 1,
                currentCalendarDay: 2,
                hasUnansweredRoutineQuestion: false,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/chat/athena')) {
            final body = json.decode(request.body) as Map<String, dynamic>;
            recordedKeys.add(body['idempotency_key'] as String?);
            if (cooldownActive) {
              return http.Response(
                json.encode({
                  'detail':
                      "Cannot start new daily session before 24-hour cooldown from previous session's first question.",
                }),
                409,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({
                'reply': 'День 2: теперь 24 часа прошли, как ваше самочувствие?',
                'emergency_trigger': false,
                'cycle_id': cycleA,
                'sprint_day': 2,
                'message_id': 'msg_d2_after_cooldown',
                'created_at': '2026-11-19T14:00:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
        final auth = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth.setSessionForTesting(
          _buildSession(patientA),
          status: AuthSessionStatus.authenticated,
        );

        final trigger = AthenaTriggerService(serverOwnedDailyQuestions: false);
        addTearDown(trigger.dispose);

        // 1) Cooldown active -> HTTP 409 Conflict
        final attempt1 = await trigger.checkAndTrigger(
          vaultService: vault,
          timeService: timeService,
          apiClient: apiClient,
          authSessionManager: auth,
        );
        expect(attempt1, isFalse);
        expect(recordedKeys.length, equals(1));
        expect(recordedKeys.first, equals('athena_daily_pulse_${cycleA}_w1_d2'));
        // No false message, no unread badge, no prompt time shift, no last_daily_pulse_key saved
        expect(vault.getCuratorChatHistory().length, equals(1));
        expect(vault.hasUnreadAthenaMessage, isFalse);
        expect(vault.getAthenaLastPromptTime(), equals(t0.millisecondsSinceEpoch));
        expect(vault.getSystemContext('global')['last_daily_pulse_key'], isNull);

        // 2) Cooldown expires -> retry reuses the EXACT SAME Idempotency-Key and succeeds
        cooldownActive = false;
        final attempt2 = await trigger.checkAndTrigger(
          vaultService: vault,
          timeService: timeService,
          apiClient: apiClient,
          authSessionManager: auth,
        );
        expect(attempt2, isTrue);
        expect(recordedKeys.length, equals(2));
        expect(recordedKeys[1], equals(recordedKeys[0]));
        expect(vault.getCuratorChatHistory().length, equals(2));
        expect(
          vault.getSystemContext('global')['last_daily_pulse_key'],
          equals('athena_daily_pulse_${cycleA}_w1_d2'),
        );
      },
    );

    // -------------------------------------------------------------------------
    // L. Two devices / repeated Atlas reloads + patient/cycle isolation & restart
    // -------------------------------------------------------------------------
    testWidgets(
      'L. Two devices / repeated Atlas mounts in server-owned mode send 0 AI POSTs and preserve Patient A/B & Initial/Neo unread isolation across restart',
      (tester) async {
        final sharedStorage = InMemoryVaultStorage();
        final vault1 = VaultService(storage: sharedStorage);
        await vault1.initFuture;
        await vault1.setActivePatientId(patientA);
        final timeService = TimeService();
        final t0 = timeService.now.subtract(const Duration(hours: 26));

        await _seedCompletedPrimaryInVault(
          vault: vault1,
          patientId: patientA,
          cycleId: cycleA,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
        );

        String activePatient = patientA;
        String activeCycle = cycleA;
        String activeQid = 'rq_patA_c1';
        String activeMsgId = 'msg_patA_c1';
        bool activeIsNeo = false;
        int chatPosts = 0;

        final mockHttp = MockClient((request) async {
          if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
            return http.Response(
              json.encode(_statusJson(
                patientId: activePatient,
                cycleId: activeCycle,
                isNeoReassessment: activeIsNeo,
                hasUnansweredRoutineQuestion: true,
                activeRoutineQuestionId: activeQid,
                latestCuratorMessageId: activeMsgId,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/reports')) {
            return http.Response(
              json.encode({
                'cycle_id': activeCycle,
                'reports': [
                  {
                    'report_id': 'rep_overall_$activeCycle',
                    'cycle_id': activeCycle,
                    'model': 'gemini-3.1-pro',
                    'report_type': 'user_overall_report',
                    'privacy_level': 'client_facing',
                    'version': 1,
                    'content': {
                      'title': 'Primary Consilium',
                      'summary': 'Baseline established.',
                      'report_date': '2026-11-18',
                    },
                    'created_at': '2026-11-18T08:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/labs/ledger')) {
            return http.Response(
              json.encode({'cycle_id': activeCycle, 'tests': []}),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/chat/athena')) {
            chatPosts++;
            return http.Response('{}', 200);
          }
          return http.Response('Not Found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
        final auth1 = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth1.setSessionForTesting(
          _buildSession(patientA, deviceId: 'dev_phone_1'),
          status: AuthSessionStatus.authenticated,
        );

        // Device 1 opens Atlas
        await tester.pumpWidget(
          _buildAtlasHarness(
            apiClient: apiClient,
            authManager: auth1,
            vaultService: vault1,
            timeService: timeService,
            serverOwnedDailyQuestions: true,
          ),
        );
        await tester.pumpAndSettle();
        expect(chatPosts, equals(0));
        expect(vault1.hasUnreadAthenaMessage, isTrue);

        // Mark Patient A Initial cycle seen, then switch to Neo cycle -> new unread appears
        await vault1.markCuratorMessagesSeen(
          cycleId: cycleA,
          messageIds: [activeMsgId],
          expectedPatientId: patientA,
        );
        await vault1.markRoutineQuestionSeen(
          cycleId: cycleA,
          questionId: activeQid,
          expectedPatientId: patientA,
        );
        expect(vault1.hasUnreadAthenaMessage, isFalse);

        // Initial -> Neo cycle transition
        activeCycle = cycleANeo;
        activeIsNeo = true;
        activeQid = 'rq_patA_neo';
        activeMsgId = 'msg_patA_neo';
        await _seedCompletedPrimaryInVault(
          vault: vault1,
          patientId: patientA,
          cycleId: cycleANeo,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
        );
        // Simulate Device 2 / reload Atlas (unmount + remount with a fresh VaultService backed by same storage)
        final vault2 = VaultService(storage: sharedStorage);
        await vault2.initFuture;
        await vault2.setActivePatientId(patientA);
        final auth2 = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth2.setSessionForTesting(
          _buildSession(patientA, deviceId: 'dev_tablet_2'),
          status: AuthSessionStatus.authenticated,
        );

        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pumpAndSettle();
        await tester.pumpWidget(
          _buildAtlasHarness(
            apiClient: apiClient,
            authManager: auth2,
            vaultService: vault2,
            timeService: timeService,
            serverOwnedDailyQuestions: true,
          ),
        );
        await tester.pumpAndSettle();
        expect(chatPosts, equals(0));
        expect(vault2.hasUnreadAthenaMessage, isTrue);

        // Patient A -> Patient B -> Patient A isolation
        activePatient = patientB;
        activeCycle = cycleB;
        activeIsNeo = false;
        activeQid = 'rq_patB_c1';
        activeMsgId = 'msg_patB_c1';
        await vault2.setActivePatientId(patientB);
        await _seedCompletedPrimaryInVault(
          vault: vault2,
          patientId: patientB,
          cycleId: cycleB,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
        );
        auth2.setSessionForTesting(
          _buildSession(patientB, deviceId: 'dev_tablet_2'),
          status: AuthSessionStatus.authenticated,
        );
        await tester.pumpAndSettle();
        expect(vault2.hasUnreadAthenaMessage, isTrue);
        expect(chatPosts, equals(0));

        // Switch back to Patient A: Patient A's Neo unread state preserved, 0 AI POSTs
        activePatient = patientA;
        activeCycle = cycleANeo;
        activeIsNeo = true;
        activeQid = 'rq_patA_neo';
        activeMsgId = 'msg_patA_neo';
        await vault2.setActivePatientId(patientA);
        auth2.setSessionForTesting(
          _buildSession(patientA, deviceId: 'dev_tablet_2'),
          status: AuthSessionStatus.authenticated,
        );
        await tester.pumpAndSettle();
        expect(vault2.hasUnreadAthenaMessage, isTrue);
        expect(chatPosts, equals(0));
      },
    );

    // -------------------------------------------------------------------------
    // M. Initial and Neo greeting flow in CuratorChatScreen unchanged
    // -------------------------------------------------------------------------
    testWidgets(
      'M. Initial and Neo greeting flows in CuratorChatScreen remain intact with canonical key and 0 daily_pulse',
      (tester) async {
        for (final cycleId in [cycleA, cycleANeo]) {
          final vault = VaultService(storage: InMemoryVaultStorage());
          await vault.initFuture;
          await vault.setActivePatientId(patientA);
          await vault.recordClientReports(
            cycleId: cycleId,
            reports: _samplePrimaryReports(cycleId),
            expectedPatientId: patientA,
          );

          final chatPosts = <Map<String, dynamic>>[];
          final mockHttp = MockClient((request) async {
            if (request.url.path.endsWith('/api/v1/client/chat/athena/history')) {
              return http.Response(
                json.encode({'cycle_id': cycleId, 'messages': []}),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode(_statusJson(
                  patientId: patientA,
                  cycleId: cycleId,
                  isNeoReassessment: cycleId == cycleANeo,
                )),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path.endsWith('/api/v1/client/chat/athena')) {
              final body = json.decode(request.body) as Map<String, dynamic>;
              chatPosts.add(body);
              return http.Response(
                json.encode({
                  'reply': 'Приветствие Афины для $cycleId',
                  'emergency_trigger': false,
                  'cycle_id': cycleId,
                  'sprint_day': 1,
                  'message_id': 'msg_greeting_$cycleId',
                  'created_at': '2026-11-18T08:00:05Z',
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response('Not Found', 404);
          });

          final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
          final auth = AuthSessionManager(
            apiClient: apiClient,
            storage: InMemoryAuthTokenStorage(),
          );
          auth.setSessionForTesting(
            _buildSession(patientA),
            status: AuthSessionStatus.authenticated,
          );
          final timeService = TimeService();
          final vitals = VitalsMonitorService(timeService, vault);

          await tester.pumpWidget(
            MultiProvider(
              key: ValueKey('provider_$cycleId'),
              providers: [
                ChangeNotifierProvider<VaultService>.value(value: vault),
                ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
                Provider<AegisApiClient>.value(value: apiClient),
                ChangeNotifierProvider<TimeService>.value(value: timeService),
                ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
              ],
              child: MaterialApp(
                home: CuratorChatScreen(
                  key: ValueKey('chat_$cycleId'),
                  apiClient: apiClient,
                  authSessionManager: auth,
                  vaultService: vault,
                  timeService: timeService,
                  initialGreetingPollDelay: const Duration(milliseconds: 5),
                ),
              ),
            ),
          );
          await tester.pumpAndSettle();

          expect(find.text('Приветствие Афины для $cycleId'), findsOneWidget);
          expect(chatPosts.length, equals(1));
          expect(chatPosts.single['event_type'], equals('initial_greeting'));
          expect(
            chatPosts.single['idempotency_key'],
            equals('athena_init_greeting_$cycleId'),
          );

          await tester.pumpWidget(const SizedBox.shrink());
          await tester.pumpAndSettle();
        }
      },
    );

    // -------------------------------------------------------------------------
    // N. onWeekly continues to work in server-owned mode (0 AI POSTs)
    // -------------------------------------------------------------------------
    test(
      'N. onWeeklyConsiliumAvailable continues to fire in server-owned mode via passive status check with 0 AI POSTs',
      () async {
        final vault = VaultService(storage: InMemoryVaultStorage());
        await vault.initFuture;
        await vault.setActivePatientId(patientA);
        final timeService = TimeService();
        // Even if only 2 hours passed (would be blocked by legacy 20h gate),
        // server-owned passive check still signals onWeekly when server says weekly is eligible!
        final t0 = timeService.now.subtract(const Duration(hours: 2));

        await _seedCompletedPrimaryInVault(
          vault: vault,
          patientId: patientA,
          cycleId: cycleA,
          lastPromptTimeMs: t0.millisecondsSinceEpoch,
          sprintDay: 1,
        );

        int chatPosts = 0;
        int onWeeklyCalls = 0;
        final mockHttp = MockClient((request) async {
          if (request.url.path.endsWith('/api/v1/client/cascade/status')) {
            return http.Response(
              json.encode(_statusJson(
                patientId: patientA,
                cycleId: cycleA,
                currentCalendarWeek: 1,
                currentCalendarDay: 7,
                canStartNextSprint: true,
                isWeeklyCompleted: false,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path.endsWith('/api/v1/client/chat/athena')) {
            chatPosts++;
            return http.Response('{}', 200);
          }
          return http.Response('Not Found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockHttp);
        final auth = AuthSessionManager(
          apiClient: apiClient,
          storage: InMemoryAuthTokenStorage(),
        );
        auth.setSessionForTesting(
          _buildSession(patientA),
          status: AuthSessionStatus.authenticated,
        );

        final trigger = AthenaTriggerService(serverOwnedDailyQuestions: true);
        addTearDown(trigger.dispose);

        trigger.startMonitoring(
          vaultService: vault,
          timeService: timeService,
          apiClient: apiClient,
          authSessionManager: auth,
          onWeeklyConsiliumAvailable: () {
            onWeeklyCalls++;
          },
        );
        expect(trigger.hasActivePeriodicTimer, isFalse);

        final triggered = await trigger.checkAndTrigger();
        expect(triggered, isFalse);
        expect(onWeeklyCalls, equals(1));
        expect(chatPosts, equals(0));

        // TimeService notification also triggers passive onWeekly check with 0 AI POSTs
        timeService.fastForward(const Duration(hours: 1));
        await Future<void>.delayed(const Duration(milliseconds: 20));
        expect(onWeeklyCalls, equals(2));
        expect(chatPosts, equals(0));
      },
    );
  });
}
