// ignore_for_file: depend_on_referenced_packages
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/main.dart';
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

/// Live isolated FastAPI backend URL injected exclusively during C3-C3.C.1 integration gate:
/// `--dart-define=AEGIS_INTEGRATION_URL=http://127.0.0.1:18765`
const String kLiveIntegrationUrl = String.fromEnvironment(
  'AEGIS_INTEGRATION_URL',
  defaultValue: '',
);

Future<Map<String, dynamic>> _ctrlPost(
  http.Client client,
  String path,
  Map<String, dynamic> body,
) async {
  final resp = await client.post(
    Uri.parse('$kLiveIntegrationUrl/__test__$path'),
    headers: {'content-type': 'application/json'},
    body: json.encode(body),
  );
  if (resp.statusCode != 200) {
    throw StateError('Control POST $path failed (${resp.statusCode}): ${resp.body}');
  }
  return json.decode(resp.body) as Map<String, dynamic>;
}

Future<Map<String, dynamic>> _ctrlGet(
  http.Client client,
  String pathWithQuery,
) async {
  final resp = await client.get(
    Uri.parse('$kLiveIntegrationUrl/__test__$pathWithQuery'),
  );
  if (resp.statusCode != 200) {
    throw StateError('Control GET $pathWithQuery failed (${resp.statusCode}): ${resp.body}');
  }
  return json.decode(resp.body) as Map<String, dynamic>;
}

AuthSession _liveSession({
  required String patientId,
  required String deviceId,
  required String accessToken,
}) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: accessToken,
    refreshToken: 'live_gate_refresh_token',
    expiresIn: 7200,
    expiresAt: now.add(const Duration(hours: 2)),
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope:
        'vitals:read vitals:write cycle:read cascade:intake cascade:run reports:read chat:read chat:write',
  );
}

List<ClientModelReportResponse> _primaryReportsForVault(String cycleId) {
  return [
    ClientModelReportResponse.fromJson({
      'report_id': 'rep_${cycleId}_user_overall_v1',
      'cycle_id': cycleId,
      'model': 'aegis-primary-pro',
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Первичный консилиум',
        'summary': 'Базовое обследование завершено.',
      },
      'created_at': '2026-11-10T08:00:00Z',
    }),
  ];
}

Widget _buildRealAtlasApp({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  required TimeService timeService,
}) {
  final vitals = VitalsMonitorService(timeService, vaultService);
  final health = HealthDataProvider(
    vaultService: vaultService,
    vitalsMonitorService: vitals,
  );
  // IMPORTANT: Uses compile-time AEGIS_SERVER_ATHENA_DAILY_QUESTIONS directly (NO override!)
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<TimeService>.value(value: timeService),
      ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
      ChangeNotifierProvider<HealthDataProvider>.value(value: health),
      ChangeNotifierProvider<BrainService>(create: (_) => BrainService()),
      Provider<AthenaTriggerService>(create: (_) => AthenaTriggerService()),
      ChangeNotifierProvider<VitalsSyncQueue>(
        create: (_) => VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
        ),
      ),
    ],
    child: const MaterialApp(
      home: AtlasScreen(),
    ),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  final bool runLiveGate = kLiveIntegrationUrl.isNotEmpty;
  final bool isServerOwnedBuild =
      AthenaTriggerService.defaultServerOwnedDailyQuestions;

  HttpOverrides? previousOverrides;

  setUpAll(() {
    if (runLiveGate) {
      previousOverrides = HttpOverrides.current;
      // Allow real TCP HTTP calls to isolated localhost FastAPI backend
      HttpOverrides.global = null;
    }
  });

  tearDownAll(() {
    if (runLiveGate) {
      HttpOverrides.global = previousOverrides;
    }
  });

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    VaultService.resetWriteQueueForTesting();
    TimeService().resetToRealTime();
  });

  group(
    'AEGIS — C3-C3.C.1: LIVE SERVER-OWNED INTEGRATION GATE (AEGIS_SERVER_ATHENA_DAILY_QUESTIONS=true)',
    () {
      testWidgets(
        'Gate 1 & 2: Full live Day 1 -> Day 2 -> Day 5 -> Day 6 lifecycle, unread, ACTIVE/DEFERRED preservation, 3-question cap, 23h reply, parallel idempotency & worker restart',
        timeout: const Timeout(Duration(seconds: 45)),
        (tester) async {
          expect(AthenaTriggerService.defaultServerOwnedDailyQuestions, isTrue);

          Future<T> live<T>(Future<T> Function() fn) async {
            final res = await tester.runAsync(fn);
            return res as T;
          }

          final ctrlHttp = await live(() async => http.Client());
          final apiHttp = await live(() async => http.Client());
          addTearDown(() {
            ctrlHttp.close();
            apiHttp.close();
          });

          Future<void> settleLive({int delayMs = 250}) async {
            await tester.pump();
            await tester.runAsync(() => Future<void>.delayed(Duration(milliseconds: delayMs)));
            await tester.pump();
            await tester.runAsync(() => Future<void>.delayed(const Duration(milliseconds: 80)));
            await tester.pump();
          }

          Future<void> waitUntil(bool Function() condition, {int maxTicks = 40}) async {
            for (int i = 0; i < maxTicks; i++) {
              await tester.pump();
              if (condition()) return;
              await tester.runAsync(() => Future<void>.delayed(const Duration(milliseconds: 50)));
            }
            await tester.pump();
          }

          const patientId = 'pat_gate_s1';
          const cycleId = 'cyc_gate_s1';

          // 1. Reset isolated temp SQLite backend with server flags ON
          final init = await live(() => _ctrlPost(ctrlHttp, '/reset', {
                'patient_id': patientId,
                'cycle_id': cycleId,
                'device_id': 'dev_gate_s1',
                'start_iso': '2026-11-10T08:00:00+00:00',
                'enable_weekly_plan': true,
                'enable_server_daily_questions': true,
                'enable_automatic_weekly': false,
                'num_goals': 5,
              }));
          final accessToken = init['access_token'] as String;

          // 2. Worker executes POST_PRIMARY_INIT (Weekly Plan + initial_greeting) at T0
          final run1 = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {
                'discover': true,
              }));
          expect(run1['gemini_calls_delta'], equals(2)); // 1 weekly plan + 1 initial_greeting

          // 3. Advance T0 + 30s -> Worker executes FIRST_PLANNED_QUESTION (Day 1 Q1)
          await live(() => _ctrlPost(ctrlHttp, '/clock', {'advance_seconds': 30}));
          final run2 = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {
                'discover': true,
              }));
          expect(run2['gemini_calls_delta'], equals(1)); // 1 first planned question

          // Queue Stage 2 Goal Progression decisions for Day 1 replies:
          // - Reply 1 -> COMPLETED goal_1 + ask_next_goal -> Question #2 (goal_2)
          // - Reply 2 -> CLARIFY goal_2 + ask_clarification -> Question #3 (goal_2)
          // - Reply 3 -> tries to ask_clarification (4th question) -> server MUST enforce 3-question cap!
          await live(() => _ctrlPost(ctrlHttp, '/progression/enqueue', {
                'items': [
                  {
                    'goal_id': 'w1_goal_1',
                    'is_sufficient': true,
                    'decision': 'completed',
                    'reasoning': 'Цель 1 выполнена',
                    'next_action': 'ask_next_goal',
                    '_reply_text': 'Отлично, цель 1 закрыта! Вопрос №2 по цели 2: как прошло ваше утро?',
                  },
                  {
                    'goal_id': 'w1_goal_2',
                    'is_sufficient': false,
                    'decision': 'clarify',
                    'reasoning': 'Нужно уточнение по цели 2',
                    'next_action': 'ask_clarification',
                    '_reply_text': 'Вопрос №3 (уточнение по цели 2): измеряли ли вы пульс в покое?',
                  },
                  {
                    'goal_id': 'w1_goal_2',
                    'is_sufficient': false,
                    'decision': 'clarify',
                    'reasoning': 'Попытка 4-го вопроса сверх лимита',
                    'next_action': 'ask_clarification',
                    '_reply_text': 'Спасибо за ответы, на сегодня всё! До завтра.',
                  },
                ],
              }));

          // 4. Mount REAL Flutter AtlasScreen connected via real HTTP to live isolated backend
          final apiClient = AegisApiClient(
            baseUrl: kLiveIntegrationUrl,
            client: apiHttp,
            timeout: const Duration(seconds: 10),
          );
          final auth = AuthSessionManager(
            apiClient: apiClient,
            storage: InMemoryAuthTokenStorage(),
          );
          auth.setSessionForTesting(
            _liveSession(
              patientId: patientId,
              deviceId: 'dev_gate_s1',
              accessToken: accessToken,
            ),
            status: AuthSessionStatus.authenticated,
          );
          final vault = VaultService(storage: InMemoryVaultStorage());
          await live<void>(() async => await vault.initFuture);
          await live<void>(() => vault.setActivePatientId(patientId));
          await live<bool>(() => vault.recordClientReports(
                cycleId: cycleId,
                reports: _primaryReportsForVault(cycleId),
                expectedPatientId: patientId,
              ));
          vault.updateSystemFolder('global', {'athena_welcomed': true});
          final timeService = TimeService();

          await tester.pumpWidget(
            _buildRealAtlasApp(
              apiClient: apiClient,
              authManager: auth,
              vaultService: vault,
              timeService: timeService,
            ),
          );
          await waitUntil(() => vault.hasUnreadAthenaMessage);

          // 5 & 6. Atlas fetched real GET /cascade/status -> red unread indicator is ON, 0 client daily_pulse!
          expect(vault.hasUnreadAthenaMessage, isTrue);
          expect(vault.hasUnreadRoutineQuestion, isTrue);

          // Open CuratorChatScreen -> real GET /history loads initial_greeting + Day 1 Q1 (0 extra initial_greeting POSTs)
          await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
          await tester.pump();
          await tester.pump(const Duration(milliseconds: 350));
          await waitUntil(() => find.textContaining('Плановый вопрос Афины').evaluate().isNotEmpty);

          expect(find.textContaining('Меня зовут Афина'), findsOneWidget);
          expect(find.textContaining('Плановый вопрос Афины'), findsOneWidget);

          // 7 & 8. Patient sends 3 replies via real UI -> Stage 2 Goal Progression + ACTIVE-only selection + 3-question cap
          for (final msg in [
            'Список лекарств проверю дома позже.',
            'Утреннее давление 120/78, пульс 64.',
            'Спал 7 часов, проснулся бодрым.',
          ]) {
            await tester.enterText(find.byKey(const Key('chat_input_field')), msg);
            await tester.pump();
            await tester.tap(find.byKey(const Key('chat_send_button')));
            await tester.pump();
            await waitUntil(
              () => find.byKey(const Key('chat_typing_indicator')).evaluate().isEmpty,
              maxTicks: 50,
            );
            await settleLive(delayMs: 100);
          }

          final teleDay1 = await live(() => _ctrlGet(ctrlHttp, '/telemetry?cycle_id=$cycleId'));
          expect(teleDay1['client_daily_pulse_posts_count'], equals(0));
          expect(teleDay1['daily_planned_questions_count'], equals(3));
          expect(teleDay1['active_routine_question'], isNull); // 4th question strictly blocked!
          // Goal 1 completed; Goal 2 reached max 2 questions/goal -> UNRESOLVED; Goal 3 is now ACTIVE and carries over to Day 2
          expect(teleDay1['active_goal']['goal_id'], equals('w1_goal_3'));
          expect(teleDay1['active_goal']['status'], equals('active'));
          final planGoals = (teleDay1['weekly_plan']['goals'] as List).cast<Map<String, dynamic>>();
          final goal1Status = planGoals.firstWhere((g) => g['goal_id'] == 'w1_goal_1')['status'];
          expect(goal1Status, equals('completed'));

          // Return to Atlas -> unread is OFF
          await tester.pageBack();
          await tester.pump();
          await tester.pump(const Duration(milliseconds: 350));
          await waitUntil(() => !vault.hasUnreadAthenaMessage);
          expect(vault.hasUnreadAthenaMessage, isFalse);

          // 9a. Advance to T0 + 23h 59m (before 24h from Q1 at T0+30s) -> 0 new questions, 0 Gemini calls
          await live(() => _ctrlPost(ctrlHttp, '/clock', {'set_iso': '2026-11-11T07:59:00+00:00'}));
          final runEarly = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {'discover': true}));
          expect(runEarly['gemini_calls_delta'], equals(0));
          expect(runEarly['processed_jobs'], isEmpty);

          // 9b. Advance to T0 + 24h 01m (24h+ from Day 1 Q1) -> server creates Day 2 Q1
          await live(() => _ctrlPost(ctrlHttp, '/clock', {'set_iso': '2026-11-11T08:01:00+00:00'}));
          final runDay2 = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {'discover': true}));
          expect(runDay2['gemini_calls_delta'], equals(1));
          expect(
            (runDay2['processed_jobs'] as List).single['idempotency_key'],
            equals('athena_daily_pulse_${cycleId}_w1_d2'),
          );

          // 10. Flutter app resume gets Day 2 Q1 via GET /cascade/status -> unread ON, 0 client daily_pulse!
          tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
          await tester.pump();
          tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.hidden);
          await tester.pump();
          tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
          await tester.pump();
          tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.hidden);
          await tester.pump();
          tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
          await tester.pump();
          tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
          await waitUntil(() => vault.hasUnreadAthenaMessage);
          expect(vault.hasUnreadAthenaMessage, isTrue);

          // 11. Unanswered Day 2 Q1 blocks Day 3 and Day 4 sessions (0 Gemini calls)
          for (final ts in [
            '2026-11-12T10:00:00+00:00',
            '2026-11-13T10:00:00+00:00',
          ]) {
            await live(() => _ctrlPost(ctrlHttp, '/clock', {'set_iso': ts}));
            final runBlocked = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {'discover': true}));
            expect(runBlocked['gemini_calls_delta'], equals(0));
            expect(runBlocked['processed_jobs'], isEmpty);
          }

          // 12. Missed days do NOT create backlog: patient answers Day 2 Q1 (goal_3) on Day 5 with DEFERRED ->
          // Verify DEFERRED goal_3 (priority 3) is NOT selected as active goal; ACTIVE goal_4 (priority 4) is selected!
          // And ONLY w1_d5 is created (0 backlog for missed Days 3-4)!
          await live(() => _ctrlPost(ctrlHttp, '/clock', {'set_iso': '2026-11-14T10:00:00+00:00'}));
          await live(() => _ctrlPost(ctrlHttp, '/progression/enqueue', {
                'items': [
                  {
                    'goal_id': 'w1_goal_3',
                    'is_sufficient': false,
                    'decision': 'deferred',
                    'reasoning': 'Пациент в командировке, цель 3 отложена',
                    'next_action': 'conclude_day',
                    '_reply_text': 'Хорошо, отложим цель 3 и продолжим по следующей активной цели!',
                  },
                ],
              }));
          // Dedicated non-widget client (ctrlHttp) so direct Day 5/6 HTTP calls inside
          // runAsync never share IOClient keep-alive sockets with FakeAsync widget calls.
          final directApiClient = AegisApiClient(
            baseUrl: kLiveIntegrationUrl,
            client: ctrlHttp,
            timeout: const Duration(seconds: 10),
          );
          final directAuth = AuthSessionManager(
            apiClient: directApiClient,
            storage: InMemoryAuthTokenStorage(),
          );
          directAuth.setSessionForTesting(
            _liveSession(
              patientId: patientId,
              deviceId: 'dev_gate_s1',
              accessToken: accessToken,
            ),
            status: AuthSessionStatus.authenticated,
          );

          await live(() => directApiClient.sendAthenaMessage(
                AthenaChatRequest.createTurn(
                  eventType: 'routine_answer',
                  message: 'Был в командировке, данные по цели 3 пришлю позже.',
                  idempotencyKey: 'gate_ans_day5_01',
                ),
              ));

          final teleAfterDefer = await live(() => _ctrlGet(ctrlHttp, '/telemetry?cycle_id=$cycleId'));
          final deferredGoals =
              (teleAfterDefer['weekly_plan']['goals'] as List).cast<Map<String, dynamic>>();
          expect(
            deferredGoals.firstWhere((g) => g['goal_id'] == 'w1_goal_3')['status'],
            equals('deferred'),
          );
          // STRICT C3-C3.B.1 PRESERVATION: get_current_active_goal selects ACTIVE w1_goal_4 (priority 4), NOT DEFERRED w1_goal_3 (priority 3)!
          expect(teleAfterDefer['active_goal']['goal_id'], equals('w1_goal_4'));
          expect(teleAfterDefer['active_goal']['status'], equals('active'));

          final runDay5 = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {'discover': true}));
          expect(runDay5['gemini_calls_delta'], equals(1));
          expect((runDay5['processed_jobs'] as List).length, equals(1));
          expect(
            (runDay5['processed_jobs'] as List).single['idempotency_key'],
            equals('athena_daily_pulse_${cycleId}_w1_d5'),
          );

          // Section 3: Reply 23h after Day 5 Q1 (Day 5 Q1 was at 2026-11-14T10:00:00Z -> reply at 2026-11-15T09:00:00Z)
          await live(() => _ctrlPost(ctrlHttp, '/clock', {'set_iso': '2026-11-15T09:00:00+00:00'}));
          await live(() => _ctrlPost(ctrlHttp, '/progression/enqueue', {
                'items': [
                  {
                    'goal_id': 'w1_goal_4',
                    'is_sufficient': true,
                    'decision': 'completed',
                    'reasoning': 'Цель 4 закрыта через 23ч',
                    'next_action': 'conclude_day',
                    '_reply_text': 'Спасибо за ответ!',
                  },
                ],
              }));
          await live(() => directApiClient.sendAthenaMessage(
                AthenaChatRequest.createTurn(
                  eventType: 'routine_answer',
                  message: 'Ответ спустя 23 часа.',
                  idempotencyKey: 'gate_ans_23h_01',
                ),
              ));

          // At 23h 30m since Day 5 Q1 -> still blocked!
          await live(() => _ctrlPost(ctrlHttp, '/clock', {'set_iso': '2026-11-15T09:30:00+00:00'}));
          final run23h30 = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {'discover': true}));
          expect(run23h30['gemini_calls_delta'], equals(0));

          // At 24h 00m since Day 5 Q1 (1h after 23h reply!) -> Day 6 starts cleanly, proving reply did NOT restart 24h timer!
          // Also restart server worker instance to verify restart persistence!
          await live(() => _ctrlPost(ctrlHttp, '/clock', {'set_iso': '2026-11-15T10:00:00+00:00'}));
          final runDay6Restart = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {
                'discover': true,
                'restart_worker': true,
              }));
          expect(runDay6Restart['restarted'], isTrue);
          expect(runDay6Restart['gemini_calls_delta'], equals(1));
          expect(
            (runDay6Restart['processed_jobs'] as List).single['idempotency_key'],
            equals('athena_daily_pulse_${cycleId}_w1_d6'),
          );

          // Second worker run after restart -> 0 duplicates, 0 Gemini calls
          final runDay6Repeat = await live(() => _ctrlPost(ctrlHttp, '/worker/run_once', {
                'discover': true,
                'restart_worker': true,
              }));
          expect(runDay6Repeat['gemini_calls_delta'], equals(0));

          // Parallel identical idempotent replay of Day 6 key -> 0 extra Gemini calls
          final teleBeforeReplay = await live(() => _ctrlGet(ctrlHttp, '/telemetry?cycle_id=$cycleId'));
          final geminiBeforeReplay = teleBeforeReplay['total_gemini_calls'] as int;
          await live(() => Future.wait([
                directApiClient.sendAthenaMessage(
                  AthenaChatRequest.createTurn(
                    eventType: 'daily_pulse',
                    idempotencyKey: 'athena_daily_pulse_${cycleId}_w1_d6',
                  ),
                ),
                directApiClient.sendAthenaMessage(
                  AthenaChatRequest.createTurn(
                    eventType: 'daily_pulse',
                    idempotencyKey: 'athena_daily_pulse_${cycleId}_w1_d6',
                  ),
                ),
              ]));
          final teleAfterReplay = await live(() => _ctrlGet(ctrlHttp, '/telemetry?cycle_id=$cycleId'));
          expect(teleAfterReplay['total_gemini_calls'], equals(geminiBeforeReplay));

          // Confirm 0 client daily_pulse were initiated by AtlasScreen / AthenaTriggerService throughout
          final httpLog = (teleAfterReplay['http_log'] as List).cast<Map<String, dynamic>>();
          final autoDailyPulses = httpLog.where((e) =>
              e['event_type'] == 'daily_pulse' &&
              e['idempotency_key'] != 'athena_daily_pulse_${cycleId}_w1_d6');
          expect(autoDailyPulses, isEmpty);

          // Verify zero Daily Journal or Wellness jobs were created
          final allJobs = (teleAfterReplay['jobs'] as List).cast<Map<String, dynamic>>();
          expect(
            allJobs.where((j) =>
                (j['job_type'] as String).contains('daily_journal') ||
                (j['job_type'] as String).contains('wellness')),
            isEmpty,
          );

          // Unmount Atlas & close HTTP clients cleanly so dart:io 15s keep-alive timers are cancelled before testWidgets teardown
          await tester.pumpWidget(const SizedBox.shrink());
          ctrlHttp.close();
          apiHttp.close();
          await tester.pump(const Duration(seconds: 16));

          // Emit concise forensic summary for C3-C3.C.1 report
          // ignore: avoid_print
          print(
            '[GATE1_2_SUMMARY] total_gemini=${teleAfterReplay['total_gemini_calls']} '
            'http_calls=${httpLog.length} auto_daily_pulse=${autoDailyPulses.length} '
            'jobs=${allJobs.length} history=${teleAfterReplay['history_count']}',
          );
        },
      );

      test(
        'Gate 3, 4 & 5: Incompatible flags (0 questions, 0 fallback), Week 1->Week 2 boundary (T0+168h), and Mode 2 independence',
        () async {
          expect(AthenaTriggerService.defaultServerOwnedDailyQuestions, isTrue);

          final rawHttp = http.Client();
          addTearDown(rawHttp.close);

          const patientId = 'pat_gate_s2';
          const cycleId = 'cyc_gate_s2';

          final init = await _ctrlPost(rawHttp, '/reset', {
            'patient_id': patientId,
            'cycle_id': cycleId,
            'device_id': 'dev_gate_s2',
            'start_iso': '2026-11-10T08:00:00+00:00',
            'enable_weekly_plan': true,
            'enable_server_daily_questions': true,
            'enable_automatic_weekly': false,
            'num_goals': 3,
          });
          final accessToken = init['access_token'] as String;

          final apiClient = AegisApiClient(
            baseUrl: kLiveIntegrationUrl,
            client: rawHttp,
          );
          final auth = AuthSessionManager(
            apiClient: apiClient,
            storage: InMemoryAuthTokenStorage(),
          );
          auth.setSessionForTesting(
            _liveSession(
              patientId: patientId,
              deviceId: 'dev_gate_s2',
              accessToken: accessToken,
            ),
            status: AuthSessionStatus.authenticated,
          );
          final vault = VaultService(storage: InMemoryVaultStorage());
          await vault.initFuture;
          await vault.setActivePatientId(patientId);
          await vault.recordClientReports(
            cycleId: cycleId,
            reports: _primaryReportsForVault(cycleId),
            expectedPatientId: patientId,
          );
          final timeService = TimeService();

          // Complete Day 1
          await _ctrlPost(rawHttp, '/worker/run_once', {'discover': true});
          await _ctrlPost(rawHttp, '/clock', {'advance_seconds': 30});
          await _ctrlPost(rawHttp, '/worker/run_once', {'discover': true});
          await _ctrlPost(rawHttp, '/progression/enqueue', {
            'items': [
              {
                'goal_id': 'w1_goal_1',
                'is_sufficient': true,
                'decision': 'completed',
                'next_action': 'conclude_day',
              },
            ],
          });
          await apiClient.sendAthenaMessage(
            AthenaChatRequest.createTurn(
              eventType: 'routine_answer',
              message: 'Ответ Дня 1',
              idempotencyKey: 'gate_s2_d1_ans',
            ),
          );

          // -----------------------------------------------------------------
          // Section 4: Incompatible configuration (Flutter server-owned=true, Backend flags=False)
          // -----------------------------------------------------------------
          await _ctrlPost(rawHttp, '/config', {
            'enable_weekly_plan': false,
            'enable_server_daily_questions': false,
          });
          await _ctrlPost(rawHttp, '/clock', {'set_iso': '2026-11-11T12:00:00+00:00'});
          final runIncompat = await _ctrlPost(rawHttp, '/worker/run_once', {'discover': true});
          expect(runIncompat['gemini_calls_delta'], equals(0));
          expect(runIncompat['processed_jobs'], isEmpty);

          final trigger = AthenaTriggerService();
          addTearDown(trigger.dispose);
          expect(trigger.serverOwnedDailyQuestions, isTrue);
          final clientSent = await trigger.checkAndTrigger(
            vaultService: vault,
            timeService: timeService,
            apiClient: apiClient,
            authSessionManager: auth,
          );
          expect(clientSent, isFalse);

          final teleIncompat = await _ctrlGet(rawHttp, '/telemetry?cycle_id=$cycleId');
          expect(teleIncompat['client_daily_pulse_posts_count'], equals(0));
          expect(teleIncompat['active_routine_question'], isNull);

          // -----------------------------------------------------------------
          // Section 5: Week 1 -> Week 2 boundary (T0 + 168h)
          // -----------------------------------------------------------------
          await _ctrlPost(rawHttp, '/config', {
            'enable_weekly_plan': true,
            'enable_server_daily_questions': true,
            'enable_automatic_weekly': false,
          });
          await _ctrlPost(rawHttp, '/clock', {'set_iso': '2026-11-17T09:00:00+00:00'}); // T0 + 169h (Week 2 Day 1)

          final statusW2 = await apiClient.getCascadeStatus();
          expect(statusW2.currentCalendarWeek, equals(2));
          expect(statusW2.currentCalendarDay, equals(1));

          // Week 2 plan does NOT exist yet + enable_automatic_weekly=False ->
          // 0 Weekly Consilium auto-runs, 0 invented goals, 0 Gemini calls!
          final runNoW2Plan = await _ctrlPost(rawHttp, '/worker/run_once', {'discover': true});
          expect(runNoW2Plan['gemini_calls_delta'], equals(0));
          expect(runNoW2Plan['processed_jobs'], isEmpty);

          // Create Week 2 weekly plan cleanly -> daily sessions resume immediately!
          final createdW2 = await _ctrlPost(rawHttp, '/weekly_plan/create', {
            'cycle_id': cycleId,
            'week_number': 2,
            'num_goals': 4,
          });
          expect(createdW2['week_number'], equals(2));

          final runW2Resume = await _ctrlPost(rawHttp, '/worker/run_once', {'discover': true});
          expect(runW2Resume['gemini_calls_delta'], equals(1));
          expect(
            (runW2Resume['processed_jobs'] as List).single['idempotency_key'],
            equals('athena_daily_pulse_${cycleId}_w2_d1'),
          );

          // -----------------------------------------------------------------
          // Section 6: Mode 2 independence from Athena daily calendar
          // -----------------------------------------------------------------
          final mode2Resp = await rawHttp.post(
            Uri.parse('$kLiveIntegrationUrl/api/v1/vitals/mode2/workout-response'),
            headers: {
              'content-type': 'application/json',
              'Authorization': 'Bearer $accessToken',
              'Idempotency-Key': 'gate_mode2_indep_001',
            },
            body: json.encode({
              'cycle_id': cycleId,
              'trigger_pulse': 128,
              'spo2': 98,
              'is_workout': false,
              'source': 'watch_sensor',
              'is_simulated': false,
              'measured_at': '2026-11-17T09:05:00+00:00',
              'idempotency_key': 'gate_mode2_indep_001',
            }),
          );
          expect(mode2Resp.statusCode, equals(200), reason: mode2Resp.body);
          final mode2Json = json.decode(mode2Resp.body) as Map<String, dynamic>;
          expect(mode2Json['workout_context'], equals('not_working_out'));
          expect((mode2Json['last_athena_reply'] as String?)?.isNotEmpty, isTrue);

          final teleFinal = await _ctrlGet(rawHttp, '/telemetry?cycle_id=$cycleId');
          expect(teleFinal['client_daily_pulse_posts_count'], equals(0));
          // ignore: avoid_print
          print(
            '[GATE3_4_5_SUMMARY] total_gemini=${teleFinal['total_gemini_calls']} '
            'client_daily_pulse=${teleFinal['client_daily_pulse_posts_count']} '
            'mode2_context=${mode2Json['workout_context']}',
          );
        },
      );
    },
    skip: !runLiveGate
        ? 'Live isolated backend required (--dart-define=AEGIS_INTEGRATION_URL=...)'
        : (!isServerOwnedBuild
            ? 'Skipped during legacy-build pass (AEGIS_SERVER_ATHENA_DAILY_QUESTIONS=false)'
            : null),
  );

  group(
    'AEGIS — C3-C3.C.1: LIVE LEGACY FLUTTER + NEW BACKEND INTEROPERABILITY GATE (AEGIS_SERVER_ATHENA_DAILY_QUESTIONS=false)',
    () {
      test(
        'Gate 6: Legacy Flutter premature daily_pulse gets real HTTP 409 cooldown (0 Gemini, no Vault corruption) and coordinates idempotently at eligible_start_utc',
        () async {
          expect(AthenaTriggerService.defaultServerOwnedDailyQuestions, isFalse);

          final rawHttp = http.Client();
          addTearDown(rawHttp.close);

          const patientId = 'pat_gate_legacy';
          const cycleId = 'cyc_gate_legacy';

          // Reset isolated backend with NEW server-owned flags ON
          final init = await _ctrlPost(rawHttp, '/reset', {
            'patient_id': patientId,
            'cycle_id': cycleId,
            'device_id': 'dev_gate_legacy',
            'start_iso': '2026-11-10T08:00:00+00:00',
            'enable_weekly_plan': true,
            'enable_server_daily_questions': true,
            'enable_automatic_weekly': false,
            'num_goals': 3,
          });
          final accessToken = init['access_token'] as String;

          final apiClient = AegisApiClient(
            baseUrl: kLiveIntegrationUrl,
            client: rawHttp,
          );
          final auth = AuthSessionManager(
            apiClient: apiClient,
            storage: InMemoryAuthTokenStorage(),
          );
          auth.setSessionForTesting(
            _liveSession(
              patientId: patientId,
              deviceId: 'dev_gate_legacy',
              accessToken: accessToken,
            ),
            status: AuthSessionStatus.authenticated,
          );
          final vault = VaultService(storage: InMemoryVaultStorage());
          await vault.initFuture;
          await vault.setActivePatientId(patientId);
          await vault.recordClientReports(
            cycleId: cycleId,
            reports: _primaryReportsForVault(cycleId),
            expectedPatientId: patientId,
          );
          final timeService = TimeService();

          // T0 = 08:00: POST_PRIMARY_INIT runs
          await _ctrlPost(rawHttp, '/worker/run_once', {'discover': true});
          // Delay Day 1 Q1 until 14:00 (T0 + 6h)
          await _ctrlPost(rawHttp, '/clock', {'set_iso': '2026-11-10T14:00:00+00:00'});
          await _ctrlPost(rawHttp, '/worker/run_once', {'discover': true});

          // Answer Day 1 Q1 at 15:00
          await _ctrlPost(rawHttp, '/clock', {'set_iso': '2026-11-10T15:00:00+00:00'});
          await _ctrlPost(rawHttp, '/progression/enqueue', {
            'items': [
              {
                'goal_id': 'w1_goal_1',
                'is_sufficient': true,
                'decision': 'completed',
                'next_action': 'conclude_day',
              },
            ],
          });
          await apiClient.sendAthenaMessage(
            AthenaChatRequest.createTurn(
              eventType: 'routine_answer',
              message: 'Ответ Дня 1',
              idempotencyKey: 'gate_legacy_d1_ans',
            ),
          );

          // Seed local legacy Vault as if Day 1 happened 22 hours ago (across midnight -> triggers legacy Flutter!)
          vault.saveCuratorChatMessage({
            'sender': 'curator',
            'text': 'Initial greeting',
          });
          final anchor22hAgo = timeService.now.subtract(const Duration(hours: 22));
          vault.updateAthenaLastPromptTime(anchor22hAgo.millisecondsSinceEpoch);
          vault.setAthenaSprintDay(1);

          // Move server clock to Day 2, 10:00:00Z (w1_d2 window started at 08:00, BUT < 24h from Q1 at 14:00!)
          await _ctrlPost(rawHttp, '/clock', {'set_iso': '2026-11-11T10:00:00+00:00'});
          final teleBefore409 = await _ctrlGet(rawHttp, '/telemetry?cycle_id=$cycleId');
          final geminiBefore409 = teleBefore409['total_gemini_calls'] as int;

          // Legacy Flutter triggers premature daily_pulse -> REAL HTTP 409 Conflict from backend C3-C3.B.1 guard!
          final legacyTrigger = AthenaTriggerService();
          addTearDown(legacyTrigger.dispose);
          expect(legacyTrigger.serverOwnedDailyQuestions, isFalse);

          final prematureResult = await legacyTrigger.checkAndTrigger(
            vaultService: vault,
            timeService: timeService,
            apiClient: apiClient,
            authSessionManager: auth,
          );
          expect(prematureResult, isFalse);
          expect(vault.getCuratorChatHistory().length, equals(1)); // No false message saved!
          expect(vault.hasUnreadAthenaMessage, isFalse);
          expect(vault.getAthenaLastPromptTime(), equals(anchor22hAgo.millisecondsSinceEpoch));
          expect(vault.getSystemContext('global')['last_daily_pulse_key'], isNull);

          final teleAfter409 = await _ctrlGet(rawHttp, '/telemetry?cycle_id=$cycleId');
          expect(teleAfter409['total_gemini_calls'], equals(geminiBefore409)); // 0 Gemini calls!
          final http409 = (teleAfter409['http_log'] as List)
              .cast<Map<String, dynamic>>()
              .lastWhere((e) => e['event_type'] == 'daily_pulse');
          expect(http409['status_code'], equals(409));
          expect(http409['idempotency_key'], equals('athena_daily_pulse_${cycleId}_w1_d2'));

          // Advance server clock to eligible_start_utc = Day 2, 14:00:00Z:
          // Server worker creates Day 2 Q1 FIRST (1 Gemini call), then legacy Flutter retries with SAME key ->
          // idempotent replay, 0 extra Gemini calls, 0 duplicate questions!
          await _ctrlPost(rawHttp, '/clock', {'set_iso': '2026-11-11T14:00:00+00:00'});
          final runEligible = await _ctrlPost(rawHttp, '/worker/run_once', {'discover': true});
          expect(runEligible['gemini_calls_delta'], equals(1));

          final teleBeforeLegacyRetry = await _ctrlGet(rawHttp, '/telemetry?cycle_id=$cycleId');
          final geminiBeforeLegacyRetry = teleBeforeLegacyRetry['total_gemini_calls'] as int;

          // Wait: since server created Day 2 Q1 as unanswered, legacy Flutter checks GET /cascade/status first
          // and skips sending daily_pulse cleanly because hasUnansweredRoutineQuestion == true!
          final legacyAfterWorker = await legacyTrigger.checkAndTrigger(
            vaultService: vault,
            timeService: timeService,
            apiClient: apiClient,
            authSessionManager: auth,
          );
          expect(legacyAfterWorker, isFalse);

          // Also verify direct concurrent/race retry with exact same canonical key replays idempotently with 0 extra Gemini calls!
          final directReplay = await apiClient.sendAthenaMessage(
            AthenaChatRequest.createTurn(
              eventType: 'daily_pulse',
              idempotencyKey: 'athena_daily_pulse_${cycleId}_w1_d2',
            ),
          );
          expect(directReplay.reply.isNotEmpty, isTrue);

          final teleFinal = await _ctrlGet(rawHttp, '/telemetry?cycle_id=$cycleId');
          expect(teleFinal['total_gemini_calls'], equals(geminiBeforeLegacyRetry)); // 0 extra Gemini calls!
        },
      );
    },
    skip: !runLiveGate
        ? 'Live isolated backend required (--dart-define=AEGIS_INTEGRATION_URL=...)'
        : (isServerOwnedBuild
            ? 'Skipped during server-owned pass (AEGIS_SERVER_ATHENA_DAILY_QUESTIONS=true)'
            : null),
  );
}
