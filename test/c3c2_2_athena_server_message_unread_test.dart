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
            'device_id': 'dev_c3c2_2',
            'exp': DateTime.now()
                    .toUtc()
                    .add(const Duration(hours: 2))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.c3c2_2_mock_sig';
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
    deviceId: 'dev_c3c2_2',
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
        'summary': 'Synthetic Primary Consilium summary for $cycleId',
        'recommendations': ['Maintain steady sleep schedule'],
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
  String? latestCuratorMessageId,
  bool includeLatestCuratorField = true,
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
    if (includeLatestCuratorField)
      'latest_curator_message_id': latestCuratorMessageId,
    'is_weekly_consilium_completed': false,
    'can_start_next_sprint': false,
  };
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

Widget _buildChatApp({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  TimeService? timeService,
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
        initialGreetingPollDelay: const Duration(milliseconds: 5),
      ),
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

  group('C3-C2.2: Server-Originated Athena Message Unread Integration (A-U)', () {
    // -------------------------------------------------------------------------
    // A, B, C, S. initial_greeting -> badge ON -> view -> badge OFF ->
    //             return to Atlas -> badge stays OFF -> newer message B
    //             (even with lexicographically smaller opaque ID) -> badge ON
    // -------------------------------------------------------------------------
    testWidgets(
        'A, B, C, S. initial_greeting enables badge; viewing marks seen & turns off; return keeps off; newer message B (lexicographically smaller ID) turns badge ON',
        (tester) async {
      String? latestCuratorId = 'msg_zzzz_greeting_001';
      List<Map<String, dynamic>> serverHistory = [
        {
          'message_id': 'msg_u_init_000',
          'sender': 'user',
          'text': '[Initialization]: First introduction',
          'timestamp': '2026-11-20T09:00:00Z',
        },
        {
          'message_id': 'msg_zzzz_greeting_001',
          'sender': 'curator',
          'text': 'Welcome! Primary Consilium finished and I am ready to guide you.',
          'timestamp': '2026-11-20T09:00:00Z',
        },
      ];
      int chatPostCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_abcs',
                cycleId: 'cycle_abcs',
                latestCuratorMessageId: latestCuratorId,
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/reports/client') {
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_abcs',
              'reports': [
                _samplePrimaryReports('cycle_abcs').first.toJson(),
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_abcs', 'documents': [], 'unconfirmed_markers': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_abcs', 'messages': serverHistory}),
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
      auth.setSessionForTesting(_buildSession('pat_abcs'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      // (A) New initial_greeting from server turns red badge ON
      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(vault.hasUnreadAthenaMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);

      // (B) User opens chat and actually displays initial_greeting -> badge turns OFF
      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      expect(
        find.text('Welcome! Primary Consilium finished and I am ready to guide you.'),
        findsOneWidget,
      );
      expect(vault.getSeenCuratorMessageId('cycle_abcs'), equals('msg_zzzz_greeting_001'));
      expect(vault.hasUnreadCuratorMessage, isFalse);
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // (C) Return to Atlas with unchanged latest_curator_message_id -> badge stays OFF
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(vault.hasUnreadAthenaMessage, isFalse);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsNothing);

      // (S) Server creates newer curator message B with lexicographically SMALLER ID -> badge ON!
      latestCuratorId = 'msg_0001_followup_002';
      serverHistory = [
        ...serverHistory,
        {
          'message_id': 'msg_0001_followup_002',
          'sender': 'curator',
          'text': 'New follow-up update from Athena.',
          'timestamp': '2026-11-20T10:00:00Z',
        },
      ];
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();

      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);
      expect(chatPostCalls, equals(0));
    });

    // -------------------------------------------------------------------------
    // D, E, F, G, H, O. Routine question (viewed/unanswered stays OFF),
    //                   weekly_wrapup, referral_reminder, Mode 2 reply,
    //                   and app resume with ZERO AI POSTs
    // -------------------------------------------------------------------------
    testWidgets(
        'D, E, F, G, H, O. Routine question, weekly_wrapup, referral_reminder, and Mode 2 server messages trigger badge on Atlas & app resume with 0 AI POSTs',
        (tester) async {
      bool hasUnansweredRoutine = true;
      String? activeRoutineQId = 'rq_d_001';
      String? latestCuratorId = 'msg_routine_d_001';
      List<Map<String, dynamic>> serverHistory = [
        {
          'message_id': 'msg_routine_d_001',
          'sender': 'curator',
          'text': 'Routine check-in: how did you sleep?',
          'timestamp': '2026-11-20T09:00:00Z',
        },
      ];
      int aiPostCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_defgho',
                cycleId: 'cycle_defgho',
                hasUnansweredRoutineQuestion: hasUnansweredRoutine,
                activeRoutineQuestionId: activeRoutineQId,
                latestCuratorMessageId: latestCuratorId,
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/reports/client') {
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_defgho',
              'reports': [_samplePrimaryReports('cycle_defgho').first.toJson()],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_defgho', 'documents': [], 'unconfirmed_markers': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_defgho', 'messages': serverHistory}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.method == 'POST') {
          aiPostCalls++;
          return http.Response('Unexpected POST', 500);
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_defgho'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      // (D) Routine question -> badge ON
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);

      // (E) Open & view without answering -> return to Atlas -> badge stays OFF
      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsNothing);
      expect(vault.getSeenRoutineQuestionId('cycle_defgho'), equals('rq_d_001'));
      expect(vault.getSeenCuratorMessageId('cycle_defgho'), equals('msg_routine_d_001'));

      // (F) Server creates weekly_wrapup (non-routine!) -> app resume (O) -> badge ON with 0 POST
      hasUnansweredRoutine = false;
      activeRoutineQId = null;
      latestCuratorId = 'msg_weekly_wrapup_f';
      serverHistory = [
        ...serverHistory,
        {
          'message_id': 'msg_weekly_wrapup_f',
          'sender': 'curator',
          'text': 'Week 1 summary is ready in your Safe.',
          'timestamp': '2026-11-27T09:00:00Z',
        },
      ];
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);
      expect(aiPostCalls, equals(0));

      // View weekly_wrapup -> clears badge
      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsNothing);

      // (G) Server creates referral_reminder -> app resume -> badge ON
      latestCuratorId = 'msg_referral_rem_g';
      serverHistory = [
        ...serverHistory,
        {
          'message_id': 'msg_referral_rem_g',
          'sender': 'curator',
          'text': 'Friendly reminder about your specialist referral.',
          'timestamp': '2026-12-04T09:00:00Z',
        },
      ];
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);

      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsNothing);

      // (H) Server creates Mode 2 reply in background -> app resume -> badge ON
      latestCuratorId = 'msg_mode2_reply_h';
      serverHistory = [
        ...serverHistory,
        {
          'message_id': 'msg_mode2_reply_h',
          'sender': 'curator',
          'text': 'I noticed an elevated pulse spike. Please sit down and rest.',
          'timestamp': '2026-12-04T11:00:00Z',
        },
      ];
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);
      expect(aiPostCalls, equals(0));
    });

    // -------------------------------------------------------------------------
    // I & J. User message does NOT trigger Athena badge; Athena reply displayed
    //        in open chat does NOT trigger false unread after returning to Atlas
    // -------------------------------------------------------------------------
    testWidgets(
        'I & J. User message does not trigger badge, and Athena reply displayed in open chat causes zero false unread upon return to Atlas',
        (tester) async {
      String? latestCuratorId = 'msg_init_ij_1';
      final serverHistory = <Map<String, dynamic>>[
        {
          'message_id': 'msg_init_ij_1',
          'sender': 'curator',
          'text': 'Hello! How are you feeling today?',
          'timestamp': '2026-11-20T09:00:00Z',
        },
      ];

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_ij',
                cycleId: 'cycle_ij',
                latestCuratorMessageId: latestCuratorId,
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/reports/client') {
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_ij',
              'reports': [_samplePrimaryReports('cycle_ij').first.toJson()],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_ij', 'documents': [], 'unconfirmed_markers': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_ij', 'messages': serverHistory}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena' &&
            request.method == 'POST') {
          latestCuratorId = 'msg_reply_ij_2';
          serverHistory.add({
            'message_id': 'msg_u_patient_ij_2',
            'sender': 'user',
            'text': 'Feeling great after a walk!',
            'timestamp': '2026-11-20T09:05:00Z',
          });
          serverHistory.add({
            'message_id': 'msg_reply_ij_2',
            'sender': 'curator',
            'text': 'Wonderful to hear! Keep up the steady walking pace.',
            'timestamp': '2026-11-20T09:05:00Z',
          });
          return http.Response(
            json.encode({
              'reply': 'Wonderful to hear! Keep up the steady walking pace.',
              'emergency_trigger': false,
              'cycle_id': 'cycle_ij',
              'sprint_day': 1,
              'message_id': 'msg_reply_ij_2',
              'created_at': '2026-11-20T09:05:00Z',
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_ij'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      // Open chat -> views initial greeting
      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      expect(vault.getSeenCuratorMessageId('cycle_ij'), equals('msg_init_ij_1'));

      // User sends a message while chat is open -> Athena reply is rendered immediately
      await tester.enterText(
        find.byKey(const Key('chat_input_field')),
        'Feeling great after a walk!',
      );
      await tester.tap(find.byKey(const Key('chat_send_button')));
      await tester.pumpAndSettle();

      expect(
        find.text('Wonderful to hear! Keep up the steady walking pace.'),
        findsOneWidget,
      );
      // (I) User message ID is NOT stored as seen curator ID; (J) curator reply IS stored
      expect(vault.getSeenCuratorMessageId('cycle_ij'), equals('msg_reply_ij_2'));
      expect(vault.isCuratorMessageSeen('cycle_ij', 'msg_u_patient_ij_2'), isFalse);

      // Return to Atlas -> /cascade/status reports latest_curator_message_id == msg_reply_ij_2
      // Badge MUST remain OFF (zero false unread!)
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(vault.hasUnreadAthenaMessage, isFalse);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsNothing);
    });

    // -------------------------------------------------------------------------
    // K & P. Failed GET /history (500/offline) does NOT mark message read;
    //        Atlas offline/500 preserves last reliable unread state
    // -------------------------------------------------------------------------
    testWidgets(
        'K & P. Failed GET /history does not mark curator message seen; offline/500 preserves last reliable unread state',
        (tester) async {
      bool failHistory500 = true;
      bool failStatusOffline = false;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          if (failStatusOffline) {
            throw const SocketException('Offline');
          }
          return http.Response(
            json.encode(
              _cascadeStatusJson(
                patientId: 'pat_kp',
                cycleId: 'cycle_kp',
                latestCuratorMessageId: 'msg_unseen_kp_1',
              ),
            ),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/reports/client') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_kp', 'reports': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode({'cycle_id': 'cycle_kp', 'documents': [], 'unconfirmed_markers': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          if (failHistory500) {
            return http.Response(
              json.encode({'detail': 'Internal error'}),
              500,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_kp',
              'messages': [
                {
                  'message_id': 'msg_unseen_kp_1',
                  'sender': 'curator',
                  'text': 'Important unread server message.',
                  'timestamp': '2026-11-20T09:00:00Z',
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_kp'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);

      // (K) Tap CURATOR CHAT -> GET /history returns 500 -> must NOT mark read or clear badge!
      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('chat_error_banner')), findsOneWidget);
      expect(vault.getSeenCuratorMessageId('cycle_kp'), isNull);
      expect(vault.hasUnreadCuratorMessage, isTrue);

      // (P) Return to Atlas while offline -> last reliable unread state preserved!
      failStatusOffline = true;
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(find.byKey(const Key('atlas_athena_unread_badge')), findsOneWidget);

      // Recover connectivity -> open chat -> message loads & displays -> NOW marked seen!
      failHistory500 = false;
      failStatusOffline = false;
      await tester.tap(find.byKey(const Key('atlas_curator_chat_button')));
      await tester.pumpAndSettle();
      expect(find.text('Important unread server message.'), findsOneWidget);
      expect(vault.getSeenCuratorMessageId('cycle_kp'), equals('msg_unseen_kp_1'));
      expect(vault.hasUnreadCuratorMessage, isFalse);
    });

    // -------------------------------------------------------------------------
    // L. Late GET /history response after patient switch is discarded
    // -------------------------------------------------------------------------
    testWidgets('L. Late GET /history response after patient switch is discarded and never leaks seen-marker',
        (tester) async {
      final patAHistoryCompleter = Completer<http.Response>();
      int historyCalls = 0;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/chat/athena/history') {
          historyCalls++;
          if (historyCalls == 1) {
            return patAHistoryCompleter.future;
          }
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_B_l',
              'messages': [
                {
                  'message_id': 'msg_B_only',
                  'sender': 'curator',
                  'text': 'Hello Patient B',
                  'timestamp': '2026-11-20T09:10:00Z',
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final api = AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_A_l'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      await tester.pumpWidget(_buildChatApp(
        apiClient: api,
        authManager: auth,
        vaultService: vault,
      ));
      await tester.pump();

      // Switch patient to Patient B while Patient A's GET /history is still in-flight!
      auth.setSessionForTesting(_buildSession('pat_B_l'), status: AuthSessionStatus.authenticated);
      await vault.setActivePatientId('pat_B_l');
      await tester.pumpAndSettle();

      // Now complete Patient A's late response -> MUST be discarded!
      patAHistoryCompleter.complete(
        http.Response(
          json.encode({
            'cycle_id': 'cycle_A_l',
            'messages': [
              {
                'message_id': 'msg_A_late',
                'sender': 'curator',
                'text': 'Late secret message for Patient A',
                'timestamp': '2026-11-20T09:00:00Z',
              },
            ],
          }),
          200,
          headers: {'content-type': 'application/json'},
        ),
      );
      await tester.pumpAndSettle();

      // Patient B sees only msg_B_only and NEVER receives msg_A_late!
      expect(find.text('Hello Patient B'), findsOneWidget);
      expect(find.text('Late secret message for Patient A'), findsNothing);
      expect(vault.getSeenCuratorMessageId('cycle_B_l'), equals('msg_B_only'));
      expect(vault.getSeenCuratorMessageId('cycle_A_l'), isNull);
    });

    // -------------------------------------------------------------------------
    // M & N. Patient A -> B -> A isolation & Initial Cycle -> Neo Cycle isolation
    // -------------------------------------------------------------------------
    testWidgets(
        'M & N. Patient A -> B -> A and Initial Cycle -> Neo Cycle strictly isolate seen_curator_message_by_cycle and unread flags',
        (tester) async {
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_A_mn'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      // Patient A sees msg_A_1 in cycle_1
      final epochA = vault.sessionEpoch;
      expect(
        vault.reconcileServerCuratorMessageUnread(
          cycleId: 'cycle_shared',
          latestCuratorMessageId: 'msg_A_1',
          expectedPatientId: 'pat_A_mn',
          expectedSessionEpoch: epochA,
        ),
        isTrue,
      );
      await vault.markCuratorMessageSeen(
        cycleId: 'cycle_shared',
        messageId: 'msg_A_1',
        expectedPatientId: 'pat_A_mn',
        expectedSessionEpoch: epochA,
      );
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // Switch to Patient B
      auth.setSessionForTesting(_buildSession('pat_B_mn'), status: AuthSessionStatus.authenticated);
      await vault.setActivePatientId('pat_B_mn');
      expect(vault.getSeenCuratorMessageId('cycle_shared'), isNull);
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // Patient B gets unread msg_B_1
      expect(
        vault.reconcileServerCuratorMessageUnread(
          cycleId: 'cycle_shared',
          latestCuratorMessageId: 'msg_B_1',
          expectedPatientId: 'pat_B_mn',
          expectedSessionEpoch: vault.sessionEpoch,
        ),
        isTrue,
      );
      expect(vault.hasUnreadCuratorMessage, isTrue);

      // Switch back to Patient A -> msg_A_1 is still seen, ZERO leak from Patient B
      auth.setSessionForTesting(_buildSession('pat_A_mn'), status: AuthSessionStatus.authenticated);
      await vault.setActivePatientId('pat_A_mn');
      expect(vault.getSeenCuratorMessageId('cycle_shared'), equals('msg_A_1'));
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // (N) Initial Cycle -> Neo Cycle isolation
      await vault.recordClientReports(
        cycleId: 'cycle_shared',
        reports: _samplePrimaryReports('cycle_shared'),
        expectedPatientId: 'pat_A_mn',
      );
      vault.reconcileServerCuratorMessageUnread(
        cycleId: 'cycle_shared',
        latestCuratorMessageId: 'msg_A_unseen_in_c1',
        expectedPatientId: 'pat_A_mn',
      );
      expect(vault.hasUnreadCuratorMessage, isTrue);

      await vault.prepareForNeoReassessment(
        newCycleId: 'cycle_neo_mn',
        previousCycleId: 'cycle_shared',
        expectedPatientId: 'pat_A_mn',
      );

      expect(vault.hasUnreadAthenaMessage, isFalse);
      expect(vault.getSeenCuratorMessageId('cycle_neo_mn'), isNull);
      expect(vault.getSeenCuratorMessageId('cycle_shared'), equals('msg_A_1'));
      // Even an ID previously seen in Cycle 1 is NOT treated as seen in Neo Cycle 2!
      expect(
        vault.reconcileServerCuratorMessageUnread(
          cycleId: 'cycle_neo_mn',
          latestCuratorMessageId: 'msg_A_1',
          expectedPatientId: 'pat_A_mn',
        ),
        isTrue,
      );
      expect(vault.hasUnreadCuratorMessage, isTrue);
    });

    // -------------------------------------------------------------------------
    // Q & R. Legacy `msg_leg_*` stability across restart + backward compatibility
    //        when `message_id` / `latest_curator_message_id` or old Vault fields
    //        are absent
    // -------------------------------------------------------------------------
    testWidgets(
        'Q & R. Legacy msg_leg_* persists across cold restart; missing message_id / latest_curator_message_id and legacy Vault snapshots never break the app',
        (tester) async {
      // 1. Model backward compatibility with missing fields
      final legacyStatus = ClientCascadeStatusResponse.fromJson({
        'patient_id': 'pat_qr',
        'device_id': 'dev_qr',
        'has_active_cycle': true,
        'active_cycle_id': 'cycle_qr',
      });
      expect(legacyStatus.latestCuratorMessageId, isNull);

      final legacyMsg = AthenaChatMessageItem.fromJson({
        'sender': 'curator',
        'text': 'Legacy message without ID',
        'timestamp': '2026-11-01T10:00:00Z',
      });
      expect(legacyMsg.messageId, isNull);

      // 2. Old Vault snapshot without `seen_curator_message_by_cycle` loads safely
      final storageKey = VaultStorageService.derivePatientStorageKey('pat_qr');
      await vaultStorage.savePatientVault(storageKey, {
        'has_unread_athena_message': true,
        'curator_chat_history': [
          {'sender': 'curator', 'text': 'Old cached message without message_id'},
        ],
      });

      final api1 = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final auth1 = AuthSessionManager(apiClient: api1, storage: authStorage);
      auth1.setSessionForTesting(_buildSession('pat_qr'), status: AuthSessionStatus.authenticated);
      final vault1 = VaultService(storage: vaultStorage, authSessionManager: auth1);
      await vault1.initFuture;

      expect(vault1.hasUnreadAthenaMessage, isTrue);
      expect(vault1.getSeenCuratorMessageId('cycle_qr'), isNull);

      // Reconcile legacy `msg_leg_*` server ID -> mark seen -> restart -> stays read!
      expect(
        vault1.reconcileServerCuratorMessageUnread(
          cycleId: 'cycle_qr',
          latestCuratorMessageId: 'msg_leg_0123456789abcdef',
          expectedPatientId: 'pat_qr',
        ),
        isTrue,
      );
      await vault1.markCuratorMessageSeen(
        cycleId: 'cycle_qr',
        messageId: 'msg_leg_0123456789abcdef',
        expectedPatientId: 'pat_qr',
      );
      vault1.clearLocalUnreadAthenaMessage(expectedPatientId: 'pat_qr');
      expect(vault1.hasUnreadAthenaMessage, isFalse);

      // Verify zero plaintext leakage in SharedPreferences
      final prefs = await SharedPreferences.getInstance();
      final prefsDump = json.encode({for (final k in prefs.getKeys()) k: prefs.get(k)});
      expect(prefsDump.contains('msg_leg_0123456789abcdef'), isFalse);

      vault1.dispose();
      auth1.dispose();

      // Cold restart: new VaultService loads `seen_curator_message_by_cycle` from encrypted storage
      final auth2 = AuthSessionManager(apiClient: api1, storage: authStorage);
      auth2.setSessionForTesting(_buildSession('pat_qr'), status: AuthSessionStatus.authenticated);
      final vault2 = VaultService(storage: vaultStorage, authSessionManager: auth2);
      await vault2.initFuture;

      expect(vault2.getSeenCuratorMessageId('cycle_qr'), equals('msg_leg_0123456789abcdef'));
      expect(
        vault2.reconcileServerCuratorMessageUnread(
          cycleId: 'cycle_qr',
          latestCuratorMessageId: 'msg_leg_0123456789abcdef',
          expectedPatientId: 'pat_qr',
        ),
        isFalse,
      );
      expect(vault2.hasUnreadAthenaMessage, isFalse);

      // Null latestCuratorMessageId must NOT wipe an active local unread flag
      vault2.setUnreadAthenaMessage(true);
      vault2.reconcileServerCuratorMessageUnread(
        cycleId: 'cycle_qr',
        latestCuratorMessageId: null,
        expectedPatientId: 'pat_qr',
      );
      expect(vault2.hasUnreadAthenaMessage, isTrue);

      vault2.dispose();
      auth2.dispose();
    });

    // -------------------------------------------------------------------------
    // T. Async race protection: stale GET /history or stale GET /cascade/status
    //    NEVER erases unread for newer message B and NEVER resurrects seen A
    // -------------------------------------------------------------------------
    testWidgets(
        'T. Stale GET /history ([A]) and stale GET /cascade/status (A) never erase unread for newer message B or resurrect already-seen A',
        (tester) async {
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_t'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      // 1. Atlas receives A -> user views A
      vault.reconcileServerCuratorMessageUnread(
        cycleId: 'cycle_t',
        latestCuratorMessageId: 'msg_A',
        expectedPatientId: 'pat_t',
      );
      await vault.markCuratorMessageSeen(
        cycleId: 'cycle_t',
        messageId: 'msg_A',
        expectedPatientId: 'pat_t',
      );
      expect(vault.hasUnreadCuratorMessage, isFalse);

      // 2. Server creates newer message B -> Atlas learns B -> badge ON
      vault.reconcileServerCuratorMessageUnread(
        cycleId: 'cycle_t',
        latestCuratorMessageId: 'msg_B',
        expectedPatientId: 'pat_t',
      );
      expect(vault.hasUnreadCuratorMessage, isTrue);

      // 3. Stale GET /history finishes late containing only [msg_A] -> MUST keep B unread!
      await vault.markCuratorMessagesSeen(
        cycleId: 'cycle_t',
        messageIds: ['msg_A'],
        expectedPatientId: 'pat_t',
      );
      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(vault.hasUnreadAthenaMessage, isTrue);

      // 4. Stale GET /cascade/status finishes late returning msg_A -> MUST keep B unread!
      vault.reconcileServerCuratorMessageUnread(
        cycleId: 'cycle_t',
        latestCuratorMessageId: 'msg_A',
        expectedPatientId: 'pat_t',
      );
      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(vault.hasUnreadAthenaMessage, isTrue);

      // 5. Up-to-date GET /history arrives with [msg_A, msg_B] -> badge turns OFF!
      await vault.markCuratorMessagesSeen(
        cycleId: 'cycle_t',
        messageIds: ['msg_A', 'msg_B'],
        expectedPatientId: 'pat_t',
      );
      expect(vault.hasUnreadCuratorMessage, isFalse);
      expect(vault.hasUnreadAthenaMessage, isFalse);

      // 6. Late stale GET /cascade/status returning old already-seen msg_A -> MUST stay OFF!
      vault.reconcileServerCuratorMessageUnread(
        cycleId: 'cycle_t',
        latestCuratorMessageId: 'msg_A',
        expectedPatientId: 'pat_t',
      );
      expect(vault.hasUnreadCuratorMessage, isFalse);
      expect(vault.hasUnreadAthenaMessage, isFalse);
    });

    // -------------------------------------------------------------------------
    // U. Routine unread and general curator unread do NOT erase each other
    // -------------------------------------------------------------------------
    testWidgets(
        'U. Routine unread, general curator unread, and local unread are independent and never erase one another',
        (tester) async {
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final auth = AuthSessionManager(apiClient: api, storage: authStorage);
      auth.setSessionForTesting(_buildSession('pat_u'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: auth);
      await vault.initFuture;

      // Enable BOTH routine unread AND general curator unread
      vault.reconcileServerRoutineQuestionUnread(
        cycleId: 'cycle_u',
        hasUnansweredRoutineQuestion: true,
        activeRoutineQuestionId: 'rq_u_1',
        expectedPatientId: 'pat_u',
      );
      vault.reconcileServerCuratorMessageUnread(
        cycleId: 'cycle_u',
        latestCuratorMessageId: 'msg_wrapup_u_1',
        expectedPatientId: 'pat_u',
      );
      expect(vault.hasUnreadRoutineQuestion, isTrue);
      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(vault.hasUnreadAthenaMessage, isTrue);

      // Calling setUnreadAthenaMessage(false) clears ONLY local flag, NOT server unread!
      vault.setUnreadAthenaMessage(false);
      expect(vault.hasUnreadRoutineQuestion, isTrue);
      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(vault.hasUnreadAthenaMessage, isTrue);

      // Marking ONLY routine question seen must NOT clear general curator unread!
      await vault.markRoutineQuestionSeen(
        cycleId: 'cycle_u',
        questionId: 'rq_u_1',
        expectedPatientId: 'pat_u',
      );
      expect(vault.hasUnreadRoutineQuestion, isFalse);
      expect(vault.hasUnreadCuratorMessage, isTrue);
      expect(vault.hasUnreadAthenaMessage, isTrue);

      // Now enable a second routine question, then mark ONLY general curator seen ->
      // routine unread MUST stay ON!
      vault.reconcileServerRoutineQuestionUnread(
        cycleId: 'cycle_u',
        hasUnansweredRoutineQuestion: true,
        activeRoutineQuestionId: 'rq_u_2',
        expectedPatientId: 'pat_u',
      );
      await vault.markCuratorMessageSeen(
        cycleId: 'cycle_u',
        messageId: 'msg_wrapup_u_1',
        expectedPatientId: 'pat_u',
      );
      expect(vault.hasUnreadCuratorMessage, isFalse);
      expect(vault.hasUnreadRoutineQuestion, isTrue);
      expect(vault.hasUnreadAthenaMessage, isTrue);

      // Finally mark second routine question seen -> badge cleanly turns OFF
      await vault.markRoutineQuestionSeen(
        cycleId: 'cycle_u',
        questionId: 'rq_u_2',
        expectedPatientId: 'pat_u',
      );
      expect(vault.hasUnreadRoutineQuestion, isFalse);
      expect(vault.hasUnreadCuratorMessage, isFalse);
      expect(vault.hasUnreadAthenaMessage, isFalse);
    });
  });
}
