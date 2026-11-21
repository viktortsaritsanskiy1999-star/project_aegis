import 'dart:async';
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

String _buildTestJwt({required String patientId}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(
        utf8.encode(
          json.encode({
            'sub': patientId,
            'patient_id': patientId,
            'device_id': 'dev_c3c2',
            'exp': DateTime.now()
                    .toUtc()
                    .add(const Duration(hours: 2))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.c3c2_mock_sig';
}

AuthSession _buildSession(String patientId) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId),
    refreshToken: 'ref_$patientId',
    expiresIn: 3600,
    expiresAt: now.add(const Duration(hours: 1)),
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: 'dev_c3c2',
    scope: 'chat:read chat:write cycle:read vitals:read labs:read',
  );
}

List<ClientModelReportResponse> _samplePrimaryReports(String cycleId) {
  return [
    ClientModelReportResponse.fromJson({
      'report_id': 'rep_overall_$cycleId',
      'cycle_id': cycleId,
      'model': 'overall_summary',
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'summary': 'Synthetic Primary Consilium overall report for $cycleId',
        'recommendations': ['Maintain steady hydration'],
      },
      'created_at': '2026-11-20T09:00:00Z',
    }),
  ];
}

Map<String, dynamic> _cascadeStatusJson({
  required String patientId,
  required String cycleId,
  bool hasActiveCycle = true,
  bool isPrimaryCompleted = true,
  bool isNeoReassessment = false,
  bool hasUnansweredRoutineQuestion = false,
  String? activeRoutineQuestionId,
  String? activeRoutineQuestionText,
}) {
  return {
    'patient_id': patientId,
    'has_active_cycle': hasActiveCycle,
    'active_cycle_id': cycleId,
    'is_primary_consilium_completed': isPrimaryCompleted,
    'is_neo_reassessment': isNeoReassessment,
    'has_unanswered_routine_question': hasUnansweredRoutineQuestion,
    'active_routine_question_id': activeRoutineQuestionId,
    'active_routine_question_text': activeRoutineQuestionText,
    'routine_question_reminders_count': 0,
    'can_send_routine_reminder': false,
    'is_weekly_consilium_completed': false,
    'can_start_next_sprint': false,
  };
}

Widget _buildChatApp({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  TimeService? timeService,
  Duration pollDelay = const Duration(milliseconds: 5),
}) {
  final time = timeService ?? TimeService();
  final vitals = VitalsMonitorService(time, vaultService);
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<TimeService>.value(value: time),
      ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
    ],
    child: MaterialApp(
      home: CuratorChatScreen(
        apiClient: apiClient,
        authSessionManager: authManager,
        vaultService: vaultService,
        timeService: time,
        initialGreetingPollDelay: pollDelay,
      ),
    ),
  );
}

Widget _buildAtlasApp({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  TimeService? timeService,
}) {
  final time = timeService ?? TimeService();
  final vitals = VitalsMonitorService(time, vaultService);
  final health = HealthDataProvider(
    vaultService: vaultService,
    vitalsMonitorService: vitals,
  );
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<TimeService>.value(value: time),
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

  late InMemoryVaultStorage vaultStorage;
  late InMemoryAuthTokenStorage authStorage;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    CuratorChatScreen.resetInFlightInitialGreetingsForTesting();
    vaultStorage = InMemoryVaultStorage();
    authStorage = InMemoryAuthTokenStorage();
  });

  group('C3-C2: Athena Initial Greeting & Bounded Post-Primary Wait (A-H)', () {
    // -------------------------------------------------------------------------
    // A. Initial Cycle: greeting already exists -> 0 POST initial_greeting
    // -------------------------------------------------------------------------
    testWidgets('A. Initial Cycle: existing server greeting -> 0 POST initial_greeting',
        (tester) async {
      int historyCalls = 0;
      int postCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_init_a',
              'messages': [
                {
                  'sender': 'curator',
                  'text': 'Hello! Your Initial Primary Consilium greeting is ready.',
                  'timestamp': '2026-11-20T09:00:00Z',
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          return http.Response('Unexpected POST', 500);
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_a'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      await vault.recordClientReports(
        cycleId: 'cycle_init_a',
        reports: _samplePrimaryReports('cycle_init_a'),
        expectedPatientId: 'pat_a',
      );

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      expect(historyCalls, equals(1));
      expect(postCalls, equals(0));
      expect(find.byKey(const Key('chat_initializing_indicator')), findsNothing);
      expect(
        find.text('Hello! Your Initial Primary Consilium greeting is ready.'),
        findsOneWidget,
      );
    });

    // -------------------------------------------------------------------------
    // B. Neo Cycle: greeting already exists -> 0 POST initial_greeting
    // -------------------------------------------------------------------------
    testWidgets('B. Neo Cycle: existing server greeting -> 0 POST initial_greeting',
        (tester) async {
      int historyCalls = 0;
      int postCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_neo_b',
              'messages': [
                {
                  'sender': 'curator',
                  'text': 'Welcome back! Your Neo reassessment guidance is ready.',
                  'timestamp': '2026-11-20T09:05:00Z',
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          return http.Response('Unexpected POST', 500);
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_b'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      await vault.prepareForNeoReassessment(
        newCycleId: 'cycle_neo_b',
        previousCycleId: 'cycle_old_b',
        expectedPatientId: 'pat_b',
      );
      await vault.recordClientReports(
        cycleId: 'cycle_neo_b',
        reports: _samplePrimaryReports('cycle_neo_b'),
        expectedPatientId: 'pat_b',
      );

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      expect(historyCalls, equals(1));
      expect(postCalls, equals(0));
      expect(find.byKey(const Key('chat_initializing_indicator')), findsNothing);
      expect(
        find.text('Welcome back! Your Neo reassessment guidance is ready.'),
        findsOneWidget,
      );
    });

    // -------------------------------------------------------------------------
    // C. Initial: slow worker -> at most 3 extra checks, then canonical fallback
    //    (plus sub-check: if worker delivers on check #2 -> stops with 0 POST)
    // -------------------------------------------------------------------------
    testWidgets(
        'C1. Initial: slow worker delivers on 2nd extra check -> 0 POST initial_greeting',
        (tester) async {
      int historyCalls = 0;
      int postCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          // Initial GET (#1) + extra check #1 (#2) are empty; extra check #2 (#3) has greeting
          final msgs = historyCalls >= 3
              ? [
                  {
                    'sender': 'curator',
                    'text': 'Worker delivered greeting on check #2.',
                    'timestamp': '2026-11-20T09:00:03Z',
                  }
                ]
              : [];
          return http.Response(
            json.encode({'cycle_id': 'cycle_slow_c1', 'messages': msgs}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          return http.Response('Unexpected POST', 500);
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_c1'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      await vault.recordClientReports(
        cycleId: 'cycle_slow_c1',
        reports: _samplePrimaryReports('cycle_slow_c1'),
        expectedPatientId: 'pat_c1',
      );

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
        pollDelay: const Duration(milliseconds: 5),
      ));
      await tester.pumpAndSettle(const Duration(milliseconds: 20));

      expect(historyCalls, equals(3)); // 1 initial + 2 extra checks
      expect(postCalls, equals(0));
      expect(find.text('Worker delivered greeting on check #2.'), findsOneWidget);
    });

    testWidgets(
        'C2. Initial: worker remains empty -> max 3 extra checks (4 GETs total), then fallback POST',
        (tester) async {
      int historyCalls = 0;
      int postCalls = 0;
      String? capturedKey;
      String? capturedEventType;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          return http.Response(
            json.encode({'cycle_id': 'cycle_slow_c2', 'messages': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          final body = json.decode(request.body) as Map<String, dynamic>;
          capturedKey = body['idempotency_key'] as String?;
          capturedEventType = body['event_type'] as String?;
          return http.Response(
            json.encode({
              'reply': 'Fallback Initial greeting confirmed by server.',
              'emergency_trigger': false,
              'cycle_id': 'cycle_slow_c2',
              'sprint_day': 1,
              'message_id': 'msg_c2_fallback',
              'created_at': '2026-11-20T09:00:05Z',
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_c2'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      await vault.recordClientReports(
        cycleId: 'cycle_slow_c2',
        reports: _samplePrimaryReports('cycle_slow_c2'),
        expectedPatientId: 'pat_c2',
      );

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
        pollDelay: const Duration(milliseconds: 5),
      ));
      await tester.pumpAndSettle(const Duration(milliseconds: 25));

      expect(historyCalls, equals(4)); // 1 initial + exactly 3 bounded extra checks
      expect(postCalls, equals(1));
      expect(capturedEventType, equals('initial_greeting'));
      expect(capturedKey, equals('athena_init_greeting_cycle_slow_c2'));
      expect(find.byKey(const Key('chat_initializing_indicator')), findsNothing);
      expect(
        find.text('Fallback Initial greeting confirmed by server.'),
        findsOneWidget,
      );
    });

    // -------------------------------------------------------------------------
    // D & E. Neo: worker stopped -> bounded wait, NO infinite spinner, canonical
    //        fallback key `athena_init_greeting_${cycleId}`
    // -------------------------------------------------------------------------
    testWidgets(
        'D & E. Neo: worker stopped -> bounded 3 extra checks, NO infinite spinner, fallback uses ONLY athena_init_greeting_\${cycleId}',
        (tester) async {
      int historyCalls = 0;
      int postCalls = 0;
      final List<String?> sentKeys = [];

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          return http.Response(
            json.encode({'cycle_id': 'cycle_neo_stopped_d', 'messages': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          final body = json.decode(request.body) as Map<String, dynamic>;
          sentKeys.add(body['idempotency_key'] as String?);
          return http.Response(
            json.encode({
              'reply': 'Neo fallback greeting confirmed by server.',
              'emergency_trigger': false,
              'cycle_id': 'cycle_neo_stopped_d',
              'sprint_day': 1,
              'message_id': 'msg_neo_d',
              'created_at': '2026-11-20T09:10:00Z',
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_d'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      await vault.prepareForNeoReassessment(
        newCycleId: 'cycle_neo_stopped_d',
        previousCycleId: 'cycle_old_d',
        expectedPatientId: 'pat_d',
      );
      await vault.recordClientReports(
        cycleId: 'cycle_neo_stopped_d',
        reports: _samplePrimaryReports('cycle_neo_stopped_d'),
        expectedPatientId: 'pat_d',
      );
      expect(vault.isNeoReassessment, isTrue);

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
        pollDelay: const Duration(milliseconds: 5),
      ));
      await tester.pumpAndSettle(const Duration(milliseconds: 25));

      // No infinite polling in Neo! Exactly 1 initial + 3 bounded extra checks.
      expect(historyCalls, equals(4));
      expect(postCalls, equals(1));
      expect(sentKeys, equals(['athena_init_greeting_cycle_neo_stopped_d']));
      expect(find.byKey(const Key('chat_initializing_indicator')), findsNothing);
      expect(
        find.text('Neo fallback greeting confirmed by server.'),
        findsOneWidget,
      );
    });

    testWidgets(
        'D2. Neo: worker stopped & fallback fails 500 -> NO infinite spinner, chat screen stays usable with RELOAD',
        (tester) async {
      int historyCalls = 0;
      int postCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          return http.Response(
            json.encode({'cycle_id': 'cycle_neo_err_d2', 'messages': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          return http.Response(
            json.encode({'detail': 'Temporary backend failure'}),
            500,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_d2'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      await vault.prepareForNeoReassessment(
        newCycleId: 'cycle_neo_err_d2',
        previousCycleId: 'cycle_old_d2',
        expectedPatientId: 'pat_d2',
      );
      await vault.recordClientReports(
        cycleId: 'cycle_neo_err_d2',
        reports: _samplePrimaryReports('cycle_neo_err_d2'),
        expectedPatientId: 'pat_d2',
      );

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
        pollDelay: const Duration(milliseconds: 5),
      ));
      await tester.pumpAndSettle(const Duration(milliseconds: 25));

      expect(historyCalls, equals(4));
      expect(postCalls, equals(1));
      // Spinner is GONE, chat input + non-blocking banner + RELOAD button are accessible
      expect(find.byKey(const Key('chat_initializing_indicator')), findsNothing);
      expect(find.byKey(const Key('chat_input_field')), findsOneWidget);
      expect(find.byKey(const Key('chat_error_banner')), findsOneWidget);
      expect(find.byKey(const Key('chat_reload_button')), findsOneWidget);
      // Greeting must NOT be falsely saved without server confirmation
      expect(vault.getCuratorChatHistory(), isEmpty);
    });

    // -------------------------------------------------------------------------
    // F. Two rapid opens of CuratorChatScreen -> NO duplicate fallback POST
    // -------------------------------------------------------------------------
    testWidgets(
        'F. Two rapid opens of CuratorChatScreen deduplicate fallback POST to strictly 1 call',
        (tester) async {
      int postCalls = 0;
      final List<String?> sentKeys = [];
      final postCompleter = Completer<http.Response>();

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_rapid_f', 'messages': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          final body = json.decode(request.body) as Map<String, dynamic>;
          sentKeys.add(body['idempotency_key'] as String?);
          return postCompleter.future;
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_f'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      await vault.recordClientReports(
        cycleId: 'cycle_rapid_f',
        reports: _samplePrimaryReports('cycle_rapid_f'),
        expectedPatientId: 'pat_f',
      );

      final time = TimeService();
      final vitals = VitalsMonitorService(time, vault);

      // Mount two CuratorChatScreen instances simultaneously for the same (patientId, cycleId)
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
            Provider<AegisApiClient>.value(value: api),
            ChangeNotifierProvider<TimeService>.value(value: time),
            ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
          ],
          child: MaterialApp(
            home: Row(
              children: [
                Expanded(
                  child: CuratorChatScreen(
                    key: const Key('chat_open_1'),
                    apiClient: api,
                    authSessionManager: auth,
                    vaultService: vault,
                    timeService: time,
                    initialGreetingPollDelay: const Duration(milliseconds: 5),
                  ),
                ),
                Expanded(
                  child: CuratorChatScreen(
                    key: const Key('chat_open_2'),
                    apiClient: api,
                    authSessionManager: auth,
                    vaultService: vault,
                    timeService: time,
                    initialGreetingPollDelay: const Duration(milliseconds: 5),
                  ),
                ),
              ],
            ),
          ),
        ),
      );

      // Advance past the 3 bounded polls so both screens reach fallback concurrently
      for (int i = 0; i < 6; i++) {
        await tester.pump(const Duration(milliseconds: 10));
      }

      expect(postCalls, equals(1));
      expect(sentKeys, equals(['athena_init_greeting_cycle_rapid_f']));

      // Complete the single in-flight POST and confirm both render once without duplicates
      postCompleter.complete(
        http.Response(
          json.encode({
            'reply': 'Single-flight deduplicated greeting.',
            'emergency_trigger': false,
            'cycle_id': 'cycle_rapid_f',
            'sprint_day': 1,
            'message_id': 'msg_rapid_f',
            'created_at': '2026-11-20T09:15:00Z',
          }),
          200,
          headers: {'content-type': 'application/json'},
        ),
      );
      await tester.pumpAndSettle();

      expect(postCalls, equals(1));
      expect(vault.getCuratorChatHistory().length, equals(1));
      expect(find.text('Single-flight deduplicated greeting.'), findsNWidgets(2));
    });

    // -------------------------------------------------------------------------
    // G. HTTP 409 athena_chat_in_flight -> no infinite retries, no new key,
    //    non-blocking RELOAD keeps canonical key / loads completed history
    // -------------------------------------------------------------------------
    testWidgets(
        'G. HTTP 409 athena_chat_in_flight stops cleanly without infinite retries or new key, and manual RELOAD recovers',
        (tester) async {
      int historyCalls = 0;
      int postCalls = 0;
      final List<String?> sentKeys = [];
      bool serverFinishedGreeting = false;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          final msgs = serverFinishedGreeting
              ? [
                  {
                    'sender': 'curator',
                    'text': 'POST_PRIMARY_INIT finished on server!',
                    'timestamp': '2026-11-20T09:20:05Z',
                  }
                ]
              : [];
          return http.Response(
            json.encode({'cycle_id': 'cycle_409_g', 'messages': msgs}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          final body = json.decode(request.body) as Map<String, dynamic>;
          sentKeys.add(body['idempotency_key'] as String?);
          return http.Response(
            json.encode({
              'detail': {
                'code': 'athena_chat_in_flight',
                'message': 'An Athena chat request with this idempotency key is already in flight.',
                'cycle_id': 'cycle_409_g',
                'idempotency_key': body['idempotency_key'],
                'retry_after_seconds': 3,
              },
            }),
            409,
            headers: {
              'content-type': 'application/json',
              'retry-after': '3',
              'x-aegis-error-code': 'athena_chat_in_flight',
            },
          );
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_g'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      await vault.recordClientReports(
        cycleId: 'cycle_409_g',
        reports: _samplePrimaryReports('cycle_409_g'),
        expectedPatientId: 'pat_g',
      );

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
        pollDelay: const Duration(milliseconds: 5),
      ));
      await tester.pumpAndSettle(const Duration(milliseconds: 30));

      // 1 initial + 3 bounded polls + 1 fallback POST that got 409 -> STOPPED!
      expect(historyCalls, equals(4));
      expect(postCalls, equals(1));
      expect(sentKeys, equals(['athena_init_greeting_cycle_409_g']));
      expect(find.byKey(const Key('chat_initializing_indicator')), findsNothing);
      expect(find.byKey(const Key('chat_error_banner')), findsOneWidget);
      expect(find.byKey(const Key('chat_reload_button')), findsOneWidget);

      // Pump extra time: confirm ZERO automatic retry loops after 409
      await tester.pump(const Duration(milliseconds: 200));
      expect(historyCalls, equals(4));
      expect(postCalls, equals(1));

      // Tap RELOAD while server is STILL 409 -> reuses EXACT SAME canonical key
      await tester.tap(find.byKey(const Key('chat_reload_button')));
      await tester.pumpAndSettle(const Duration(milliseconds: 30));
      expect(postCalls, equals(2));
      expect(
        sentKeys,
        equals([
          'athena_init_greeting_cycle_409_g',
          'athena_init_greeting_cycle_409_g',
        ]),
      );

      // Now server finishes POST_PRIMARY_INIT -> manual RELOAD loads history with 0 extra POST
      serverFinishedGreeting = true;
      await tester.tap(find.byKey(const Key('chat_reload_button')));
      await tester.pumpAndSettle();

      expect(postCalls, equals(2)); // Zero extra POST!
      expect(find.text('POST_PRIMARY_INIT finished on server!'), findsOneWidget);
      expect(find.byKey(const Key('chat_error_banner')), findsNothing);
    });

    // -------------------------------------------------------------------------
    // H. Primary Consilium NOT completed -> NO premature initial_greeting
    // -------------------------------------------------------------------------
    testWidgets(
        'H. Primary Consilium not completed -> 0 extra polls and 0 POST initial_greeting',
        (tester) async {
      int historyCalls = 0;
      int statusCalls = 0;
      int postCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          return http.Response(
            json.encode({'cycle_id': 'cycle_unfin_h', 'messages': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          statusCalls++;
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_h',
                cycleId: 'cycle_unfin_h',
                isPrimaryCompleted: false,
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          postCalls++;
          return http.Response('Must not call POST', 500);
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_h'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;
      expect(vault.isConsiliumCompleted, isFalse);

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
        pollDelay: const Duration(milliseconds: 5),
      ));
      await tester.pumpAndSettle(const Duration(milliseconds: 30));

      expect(historyCalls, equals(1)); // No extra polls when Primary incomplete
      expect(statusCalls, equals(1));
      expect(postCalls, equals(0)); // Zero premature initial_greeting!
      expect(find.byKey(const Key('chat_initializing_indicator')), findsNothing);
      expect(find.byKey(const Key('chat_error_banner')), findsOneWidget);
      expect(find.byKey(const Key('chat_reload_button')), findsOneWidget);
    });
  });

  group('C3-C2: Atlas Unread Badge, Seen-Marker & Lifecycle Isolation (I-P)', () {
    // -------------------------------------------------------------------------
    // I, J, K. Atlas receives new activeRoutineQuestionId -> badge ON ->
    //          patient opens & views chat (without answering) -> badge stays OFF
    //          across polls -> new question arrives -> badge turns ON again!
    // -------------------------------------------------------------------------
    testWidgets(
        'I, J, K. New activeRoutineQuestionId turns badge ON; viewing without answering keeps badge OFF; next question turns badge ON again',
        (tester) async {
      String? activeQuestionId = 'rq_w1_d1_001';
      bool hasUnanswered = true;
      int chatPostCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_ijk',
                cycleId: 'cycle_ijk',
                isPrimaryCompleted: true,
                hasUnansweredRoutineQuestion: hasUnanswered,
                activeRoutineQuestionId: activeQuestionId,
                activeRoutineQuestionText: 'How is your morning energy?',
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/reports/client') {
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_ijk',
              'reports': [
                {
                  'report_id': 'rep_ijk',
                  'cycle_id': 'cycle_ijk',
                  'model': 'overall_summary',
                  'report_type': 'user_overall_report',
                  'privacy_level': 'client_facing',
                  'version': 1,
                  'content': {'summary': 'Primary summary'},
                  'created_at': '2026-11-20T09:00:00Z',
                }
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_ijk', 'documents': [], 'unconfirmed_markers': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_ijk',
              'messages': [
                {
                  'sender': 'curator',
                  'text': 'How is your morning energy?',
                  'timestamp': '2026-11-20T09:30:00Z',
                }
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          chatPostCalls++;
          return http.Response('Unexpected POST', 500);
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_ijk'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      // (I) Atlas received new server routine question -> red badge is ON!
      expect(vault.hasUnreadAthenaMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);
      expect(vault.getSeenRoutineQuestionId('cycle_ijk'), isNull);

      // (J) Patient opens CuratorChatScreen, views the question, does NOT answer, goes back
      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();

      expect(find.text('How is your morning energy?'), findsOneWidget);
      expect(vault.getSeenRoutineQuestionId('cycle_ijk'), equals('rq_w1_d1_001'));
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // Navigate back to Atlas -> Atlas re-fetches /cascade/status where rq_w1_d1_001
      // is STILL unanswered (`has_unanswered_routine_question: true`)!
      await tester.pageBack();
      await tester.pumpAndSettle();

      // Badge MUST stay OFF because rq_w1_d1_001 was already viewed!
      expect(vault.hasUnreadAthenaMessage, isFalse);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsNothing);

      // (K) A brand-new routine question arrives on the server -> trigger resume refresh
      activeQuestionId = 'rq_w1_d2_002';
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();

      // Badge MUST turn ON again for the new question!
      expect(vault.hasUnreadAthenaMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);
      expect(chatPostCalls, equals(0));
    });

    // -------------------------------------------------------------------------
    // L. Patient A -> B -> A isolation + late response fencing
    // -------------------------------------------------------------------------
    testWidgets(
        'L. Patient A -> B -> A: seen-marker and unread badge are strictly isolated and late responses are rejected',
        (tester) async {
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_A'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      // Patient A sees question rq_A_1
      final epochA1 = vault.sessionEpoch;
      expect(
        vault.reconcileServerRoutineQuestionUnread(
          cycleId: 'cycle_shared_id',
          hasUnansweredRoutineQuestion: true,
          activeRoutineQuestionId: 'rq_A_1',
          expectedPatientId: 'pat_A',
          expectedSessionEpoch: epochA1,
        ),
        isTrue,
      );
      expect(vault.hasUnreadAthenaMessage, isTrue);

      await vault.markRoutineQuestionSeen(
        cycleId: 'cycle_shared_id',
        questionId: 'rq_A_1',
        expectedPatientId: 'pat_A',
        expectedSessionEpoch: epochA1,
      );
      expect(vault.hasUnreadAthenaMessage, isFalse);
      expect(vault.getSeenRoutineQuestionId('cycle_shared_id'), equals('rq_A_1'));

      // Switch to Patient B
      auth.setSessionForTesting(_buildSession('pat_B'), status: AuthSessionStatus.authenticated);
      await vault.setActivePatientId('pat_B');

      // Patient B must have ZERO seen-marker from Patient A
      expect(vault.getSeenRoutineQuestionId('cycle_shared_id'), isNull);
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // Late response belonging to Patient A (old epoch / old patientId) MUST be rejected!
      expect(
        vault.reconcileServerRoutineQuestionUnread(
          cycleId: 'cycle_shared_id',
          hasUnansweredRoutineQuestion: true,
          activeRoutineQuestionId: 'rq_A_late',
          expectedPatientId: 'pat_A',
          expectedSessionEpoch: epochA1,
        ),
        isFalse,
      );
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // Patient B gets their own unread question rq_B_1
      final epochB = vault.sessionEpoch;
      expect(
        vault.reconcileServerRoutineQuestionUnread(
          cycleId: 'cycle_shared_id',
          hasUnansweredRoutineQuestion: true,
          activeRoutineQuestionId: 'rq_B_1',
          expectedPatientId: 'pat_B',
          expectedSessionEpoch: epochB,
        ),
        isTrue,
      );
      expect(vault.hasUnreadAthenaMessage, isTrue);

      // Switch back to Patient A
      auth.setSessionForTesting(_buildSession('pat_A'), status: AuthSessionStatus.authenticated);
      await vault.setActivePatientId('pat_A');

      // Patient A still remembers rq_A_1 as seen, and has NO unread leak from Patient B!
      expect(vault.getSeenRoutineQuestionId('cycle_shared_id'), equals('rq_A_1'));
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // Re-checking rq_A_1 for Patient A keeps badge OFF
      expect(
        vault.reconcileServerRoutineQuestionUnread(
          cycleId: 'cycle_shared_id',
          hasUnansweredRoutineQuestion: true,
          activeRoutineQuestionId: 'rq_A_1',
          expectedPatientId: 'pat_A',
          expectedSessionEpoch: vault.sessionEpoch,
        ),
        isFalse,
      );
      expect(vault.hasUnreadAthenaMessage, isFalse);
    });

    // -------------------------------------------------------------------------
    // M. Cycle 1 -> Neo Cycle 2: seen-marker is NOT transferred across cycles
    // -------------------------------------------------------------------------
    testWidgets('M. Cycle 1 -> Neo Cycle 2: seen-marker and unread do not leak into Neo cycle',
        (tester) async {
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_m'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await vault.recordClientReports(
        cycleId: 'cycle_1_m',
        reports: _samplePrimaryReports('cycle_1_m'),
        expectedPatientId: 'pat_m',
      );
      await vault.markRoutineQuestionSeen(
        cycleId: 'cycle_1_m',
        questionId: 'rq_cycle1_q1',
        expectedPatientId: 'pat_m',
      );
      // Suppose Cycle 1 also had a local unread notification
      vault.setUnreadAthenaMessage(true);

      // Transition to Neo Cycle 2
      await vault.prepareForNeoReassessment(
        newCycleId: 'cycle_neo_2_m',
        previousCycleId: 'cycle_1_m',
        expectedPatientId: 'pat_m',
      );

      // Old Cycle 1 unread badge does NOT bleed into Neo Cycle 2,
      // and Neo Cycle 2 has NO inherited seen-marker!
      expect(vault.hasUnreadAthenaMessage, isFalse);
      expect(vault.getSeenRoutineQuestionId('cycle_neo_2_m'), isNull);
      expect(vault.getSeenRoutineQuestionId('cycle_1_m'), equals('rq_cycle1_q1'));

      // Even if Neo Cycle 2 had a routine question (same or new ID), badge turns ON for Neo
      expect(
        vault.reconcileServerRoutineQuestionUnread(
          cycleId: 'cycle_neo_2_m',
          hasUnansweredRoutineQuestion: true,
          activeRoutineQuestionId: 'rq_cycle1_q1',
          expectedPatientId: 'pat_m',
        ),
        isTrue,
      );
      expect(vault.hasUnreadAthenaMessage, isTrue);
    });

    // -------------------------------------------------------------------------
    // N. Offline / HTTP 500 -> preserves last reliable local state without hanging
    // -------------------------------------------------------------------------
    testWidgets(
        'N. Offline / HTTP 500 preserves last reliable unread/seen state and chat does not hang or falsely mark unseen question seen',
        (tester) async {
      bool simulateOffline = false;
      bool simulateServer500 = false;

      final mockClient = MockClient((request) async {
        if (simulateOffline) {
          throw const SocketException('Network unreachable');
        }
        if (simulateServer500) {
          return http.Response(
            json.encode({'detail': 'Internal server error'}),
            500,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_n',
                cycleId: 'cycle_n',
                isPrimaryCompleted: true,
                hasUnansweredRoutineQuestion: true,
                activeRoutineQuestionId: 'rq_offline_n1',
                activeRoutineQuestionText: 'Offline test question',
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/reports/client') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_n', 'reports': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_n', 'documents': [], 'unconfirmed_markers': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_n'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      // Online: badge turned ON for rq_offline_n1
      expect(vault.hasUnreadAthenaMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);

      // Go OFFLINE -> app resume must preserve badge ON without hanging or wiping
      simulateOffline = true;
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(vault.hasUnreadAthenaMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);

      // Open CuratorChatScreen while OFFLINE -> fails cleanly without infinite spinner,
      // AND does NOT falsely mark rq_offline_n1 as seen or wipe unread badge!
      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('chat_initializing_indicator')), findsNothing);
      expect(find.byKey(const Key('chat_error_banner')), findsOneWidget);
      expect(vault.getSeenRoutineQuestionId('cycle_n'), isNull);
      expect(vault.hasUnreadAthenaMessage, isTrue);

      // Return to Atlas while server returns HTTP 500 -> badge still preserved
      simulateOffline = false;
      simulateServer500 = true;
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(vault.hasUnreadAthenaMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);
    });

    // -------------------------------------------------------------------------
    // O. App resume -> refreshes cascade status & unread badge with ZERO AI calls
    // -------------------------------------------------------------------------
    testWidgets('O. App resume updates status and unread badge with ZERO AI generation calls',
        (tester) async {
      int statusCalls = 0;
      int aiPostCalls = 0;
      bool newQuestionArrived = false;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          statusCalls++;
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_o',
                cycleId: 'cycle_o',
                isPrimaryCompleted: true,
                hasUnansweredRoutineQuestion: newQuestionArrived,
                activeRoutineQuestionId: newQuestionArrived ? 'rq_resume_o1' : null,
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/reports/client') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_o', 'reports': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_o', 'documents': [], 'unconfirmed_markers': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.method == 'POST') {
          aiPostCalls++;
          return http.Response('Unexpected POST on resume', 500);
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_o'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      final initialStatusCalls = statusCalls;
      expect(vault.hasUnreadAthenaMessage, isFalse);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsNothing);

      // Simulate server creating a routine question while app is paused
      newQuestionArrived = true;
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();

      expect(statusCalls, greaterThan(initialStatusCalls));
      expect(aiPostCalls, equals(0));
      expect(vault.hasUnreadAthenaMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);
    });

    // -------------------------------------------------------------------------
    // P. App restart -> previously seen question stays read from encrypted Vault,
    //    with ZERO plaintext chat/question ID leakage in SharedPreferences
    // -------------------------------------------------------------------------
    testWidgets(
        'P. App restart restores encrypted seen-marker so seen question stays read, with zero plaintext SharedPreferences leakage',
        (tester) async {
      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_p',
                cycleId: 'cycle_p',
                isPrimaryCompleted: true,
                hasUnansweredRoutineQuestion: true,
                activeRoutineQuestionId: 'rq_secret_p_999',
                activeRoutineQuestionText: 'Confidential symptom follow-up',
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/reports/client') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_p', 'reports': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_p', 'documents': [], 'unconfirmed_markers': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_p',
              'messages': [
                {
                  'sender': 'curator',
                  'text': 'Confidential symptom follow-up',
                  'timestamp': '2026-11-20T09:40:00Z',
                }
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final api1 = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth1 = AuthSessionManager(apiClient: api1, storage: authStorage);
      auth1.setSessionForTesting(_buildSession('pat_p'), status: AuthSessionStatus.authenticated);
      final vault1 = VaultService(storage: vaultStorage, authSessionManager: auth1);
      await vault1.initFuture;

      // Session 1: Atlas gets rq_secret_p_999 -> opens chat -> marks seen in encrypted Vault
      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api1,
        authManager: auth1,
        vaultService: vault1,
      ));
      await tester.pumpAndSettle();
      expect(vault1.hasUnreadAthenaMessage, isTrue);

      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      expect(find.text('Confidential symptom follow-up'), findsOneWidget);
      expect(vault1.getSeenRoutineQuestionId('cycle_p'), equals('rq_secret_p_999'));
      expect(vault1.hasUnreadAthenaMessage, isFalse);

      // Tear down app (simulate cold restart)
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pumpAndSettle();
      vault1.dispose();
      auth1.dispose();

      // Verify ZERO plaintext leakage in SharedPreferences
      final prefs = await SharedPreferences.getInstance();
      final allPrefsJson = json.encode({
        for (final k in prefs.getKeys()) k: prefs.get(k),
      });
      expect(allPrefsJson.contains('rq_secret_p_999'), isFalse);
      expect(allPrefsJson.contains('Confidential symptom follow-up'), isFalse);

      // Session 2: Brand-new VaultService backed by the same encrypted VaultStorageService
      final api2 = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth2 = AuthSessionManager(apiClient: api2, storage: authStorage);
      auth2.setSessionForTesting(_buildSession('pat_p'), status: AuthSessionStatus.authenticated);
      final vault2 = VaultService(storage: vaultStorage, authSessionManager: auth2);
      await vault2.initFuture;

      expect(vault2.getSeenRoutineQuestionId('cycle_p'), equals('rq_secret_p_999'));

      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api2,
        authManager: auth2,
        vaultService: vault2,
      ));
      await tester.pumpAndSettle();

      // Server still reports rq_secret_p_999 unanswered, yet badge MUST stay OFF after restart!
      expect(vault2.hasUnreadAthenaMessage, isFalse);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsNothing);
    });
  });
}
