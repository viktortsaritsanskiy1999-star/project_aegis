// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c4a_test',
  List<String> scopes = const [
    'chat:read',
    'chat:write',
    'cycle:read',
    'vitals:read',
  ],
}) {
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
            'scope': scopes.join(' '),
            'scopes': scopes,
            'type': 'access',
            'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
            'exp': DateTime.now()
                    .toUtc()
                    .add(const Duration(hours: 2))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.c4a_mock_sig';
}

AuthSession _buildSession({
  required String patientId,
  String deviceId = 'dev_c4a_test',
}) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId, deviceId: deviceId),
    refreshToken: 'refresh_$patientId',
    expiresIn: 3600,
    expiresAt: now.add(const Duration(hours: 1)),
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope: 'chat:read chat:write cycle:read vitals:read',
  );
}

AuthSessionManager _buildAuthManager({
  required AegisApiClient apiClient,
  required InMemoryAuthTokenStorage storage,
  required String patientId,
}) {
  final auth = AuthSessionManager(apiClient: apiClient, storage: storage);
  auth.setSessionForTesting(
    _buildSession(patientId: patientId),
    status: AuthSessionStatus.authenticated,
  );
  return auth;
}

Widget _buildC4AChatHarness({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  TimeService? timeService,
  String? initialChatId,
  Duration emergencyTransitionTickDuration =
      CuratorChatScreen.defaultEmergencyTransitionTickDuration,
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
        initialChatId: initialChatId,
        emergencyTransitionTickDuration: emergencyTransitionTickDuration,
      ),
    ),
  );
}

Future<void> _switchThreadViaDrawer(
  WidgetTester tester,
  String targetChatId,
) async {
  await tester.tap(find.byKey(const Key('chat_thread_switcher_button')));
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 20));
  expect(find.byKey(const Key('chat_navigation_drawer')), findsOneWidget);
  final itemFinder = find.byKey(Key('chat_thread_item_$targetChatId'));
  await tester.ensureVisible(itemFinder);
  await tester.pump();
  await tester.tap(itemFinder);
  await tester.pumpAndSettle();
}

Map<String, dynamic> _buildQuotaJson({
  required String cycleId,
  int used = 1,
  int limit = 5,
  bool freeFirstAnswerAvailable = true,
  bool freeFirstAnswerUsedToday = false,
  String? activeEmergencyChatId,
  String? activeEpisodeId,
}) {
  final remaining = (limit - used).clamp(0, limit);
  return {
    'cycle_id': cycleId,
    'daily_message_limit': limit,
    'daily_messages_used': used,
    'daily_messages_remaining': remaining,
    'quota_local_date': '2026-11-29',
    'quota_timezone': 'Europe/Berlin',
    'quota_resets_at_utc': '2026-11-29T23:00:00Z',
    'used': used,
    'limit': limit,
    'remaining': remaining,
    'quota_date': '2026-11-29',
    'timezone': 'Europe/Berlin',
    'resets_at_utc': '2026-11-29T23:00:00Z',
    'quota_exceeded': remaining <= 0,
    'free_first_answer_available': freeFirstAnswerAvailable,
    'free_first_answer_available_today': freeFirstAnswerAvailable,
    'free_first_answer_used_today': freeFirstAnswerUsedToday,
    'active_first_question_id': 'q_day1_first',
    'active_emergency_chat_id': activeEmergencyChatId,
    'active_episode_id': activeEpisodeId,
    'sos_available': true,
  };
}

List<Map<String, dynamic>> _sampleFourThreads(String cycleId) {
  return [
    {
      'chat_id': 'athena_chat_${cycleId}_week_2',
      'chat_type': 'weekly',
      'title': 'Week 2 Chat',
      'cycle_id': cycleId,
      'week_number': 2,
      'status': 'active',
      'created_at_utc': '2026-11-22T08:00:00Z',
    },
    {
      'chat_id': 'athena_chat_${cycleId}_week_1',
      'chat_type': 'weekly',
      'title': 'Week 1 Chat',
      'cycle_id': cycleId,
      'week_number': 1,
      'status': 'archived_read_only',
      'created_at_utc': '2026-11-15T08:00:00Z',
      'archived_at_utc': '2026-11-22T07:59:59Z',
    },
    {
      'chat_id': 'athena_emergency_${cycleId}_ep_active',
      'chat_type': 'emergency',
      'title': 'Emergency Chat #2',
      'cycle_id': cycleId,
      'episode_id': 'ep_active',
      'status': 'active',
      'created_at_utc': '2026-11-29T07:00:00Z',
    },
    {
      'chat_id': 'athena_emergency_${cycleId}_ep_closed',
      'chat_type': 'emergency',
      'title': 'Emergency Chat #1',
      'cycle_id': cycleId,
      'episode_id': 'ep_closed',
      'status': 'archived_read_only',
      'created_at_utc': '2026-11-18T12:00:00Z',
      'archived_at_utc': '2026-11-18T13:00:00Z',
    },
  ];
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;
  late InMemoryAuthTokenStorage authStorage;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    vaultStorage = InMemoryVaultStorage();
    authStorage = InMemoryAuthTokenStorage();
    VaultService.resetWriteQueueForTesting();
    CuratorChatScreen.resetInFlightInitialGreetingsForTesting();
  });

  group('AEGIS — C4-A: Athena Flutter Contract Integration', () {
    test(
      '1. AegisApiClient supports all 6 Athena server endpoints with exact Pydantic contract serialization and DeviceSession JWT attribution',
      () async {
        final recordedRequests = <String>[];
        final mockClient = MockClient((request) async {
          recordedRequests.add('${request.method} ${request.url.path}${request.url.hasQuery ? '?${request.url.query}' : ''}');
          expect(request.headers['Authorization'], startsWith('Bearer '));
          expect(request.url.queryParameters.containsKey('patient_id'), isFalse);

          if (request.url.path == '/api/v1/client/chat/athena/threads' &&
              request.method == 'GET') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_c4a_1',
                'threads': _sampleFourThreads('cycle_c4a_1'),
                'active_weekly_chat_id': 'athena_chat_cycle_c4a_1_week_2',
                'active_weekly_week_number': 2,
                'active_emergency_chat_id':
                    'athena_emergency_cycle_c4a_1_ep_active',
                'weekly_rollover_pending': false,
                'weekly_rollover_status': 'completed',
                'quota_status': _buildQuotaJson(cycleId: 'cycle_c4a_1', used: 2),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.url.path == '/api/v1/client/chat/athena/history' &&
              request.method == 'GET') {
            final qChatId = request.url.queryParameters['chat_id'] ??
                'athena_chat_cycle_c4a_1_week_2';
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_c4a_1',
                'chat_id': qChatId,
                'chat_type': qChatId.contains('emergency') ? 'emergency' : 'weekly',
                'thread_status': qChatId.endsWith('week_1') || qChatId.endsWith('ep_closed')
                    ? 'archived_read_only'
                    : 'active',
                'messages': [
                  {
                    'message_id': 'msg_hist_1',
                    'sender': 'curator',
                    'text': 'History for $qChatId',
                    'timestamp': '2026-11-29T08:00:00Z',
                    'chat_id': qChatId,
                  },
                ],
                'threads': _sampleFourThreads('cycle_c4a_1'),
                'active_weekly_chat_id': 'athena_chat_cycle_c4a_1_week_2',
                'quota_status': _buildQuotaJson(cycleId: 'cycle_c4a_1', used: 2),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            expect(body.containsKey('patient_id'), isFalse);
            expect(body['chat_id'], equals('athena_chat_cycle_c4a_1_week_2'));
            return http.Response(
              json.encode({
                'reply': 'Confirmed weekly turn.',
                'emergency_trigger': false,
                'cycle_id': 'cycle_c4a_1',
                'message_id': 'msg_turn_1',
                'chat_id': 'athena_chat_cycle_c4a_1_week_2',
                'chat_type': 'weekly',
                'created_at': '2026-11-29T08:05:00Z',
                'daily_message_limit': 5,
                'daily_messages_used': 3,
                'daily_messages_remaining': 2,
                'free_first_answer_applied': false,
                'message_counted': true,
                'quota_status': _buildQuotaJson(cycleId: 'cycle_c4a_1', used: 3),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.url.path == '/api/v1/client/chat/athena/quota' &&
              request.method == 'GET') {
            return http.Response(
              json.encode(_buildQuotaJson(cycleId: 'cycle_c4a_1', used: 3)),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.url.path == '/api/v1/client/chat/athena/emergency/sos' &&
              request.method == 'POST') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            expect(body['confirmed'], isTrue);
            return http.Response(
              json.encode({
                'status': 'started',
                'confirmed': true,
                'started': true,
                'episode_created': true,
                'gemini_called': true,
                'cycle_id': 'cycle_c4a_1',
                'episode_id': 'ep_sos_01',
                'target_chat_id': 'athena_emergency_cycle_c4a_1_ep_sos_01',
                'chat_type': 'emergency',
                'thread_status': 'active',
                'reply': 'Emergency Athena SOS active. Describe your symptoms.',
                'message_id': 'msg_sos_greeting',
                'created_at': '2026-11-29T08:06:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.url.path ==
                  '/api/v1/client/chat/athena/emergency/close' &&
              request.method == 'POST') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            expect(body['episode_id'], equals('ep_sos_01'));
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_c4a_1',
                'episode_id': 'ep_sos_01',
                'chat_id': 'athena_emergency_cycle_c4a_1_ep_sos_01',
                'thread_status': 'archived_read_only',
                'episode_status': 'closed',
                'trigger_kind': 'manual_sos',
                'closure_reason': 'patient_initiated_exit',
                'closure_initiator': 'patient',
                'medical_resolution_status': 'resolved_stable',
                'closing_message_id': 'msg_sos_close_1',
                'reply': 'Emergency episode closed and archived.',
                'closed_at_utc': '2026-11-29T08:10:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
        _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_c4a_api',
        );

        // 1. GET /threads
        final threadsResp = await client.getAthenaChatThreads();
        expect(threadsResp.threads.length, equals(4));
        expect(threadsResp.activeWeeklyChatId,
            equals('athena_chat_cycle_c4a_1_week_2'));

        // 2. GET /history?chat_id=...
        final histResp = await client.getAthenaHistory(
          chatId: 'athena_chat_cycle_c4a_1_week_1',
        );
        expect(histResp.chatId, equals('athena_chat_cycle_c4a_1_week_1'));
        expect(histResp.threadStatus, equals('archived_read_only'));

        // 3. POST /athena
        final chatResp = await client.sendAthenaMessage(
          AthenaChatRequest.createTurn(
            message: 'Checking my week 2 plan',
            chatId: 'athena_chat_cycle_c4a_1_week_2',
          ),
        );
        expect(chatResp.reply, equals('Confirmed weekly turn.'));
        expect(chatResp.dailyMessagesUsed, equals(3));

        // 4. GET /quota
        final quotaResp = await client.getAthenaDailyQuota();
        expect(quotaResp.dailyMessagesUsed, equals(3));
        expect(quotaResp.dailyMessagesRemaining, equals(2));

        // 5. POST /emergency/sos
        final sosResp = await client.initiateAthenaManualSos(
          AthenaManualSosRequest.confirm(cycleId: 'cycle_c4a_1'),
        );
        expect(sosResp.resolvedEmergencyChatId,
            equals('athena_emergency_cycle_c4a_1_ep_sos_01'));
        expect(sosResp.episodeId, equals('ep_sos_01'));

        // 6. POST /emergency/close
        final closeResp = await client.closeAthenaEmergencyEpisode(
          const AthenaEmergencyEpisodeCloseRequest(
            episodeId: 'ep_sos_01',
            chatId: 'athena_emergency_cycle_c4a_1_ep_sos_01',
          ),
        );
        expect(closeResp.threadStatus, equals('archived_read_only'));
        expect(closeResp.episodeStatus, equals('closed'));

        expect(
          recordedRequests,
          containsAll([
            'GET /api/v1/client/chat/athena/threads',
            'GET /api/v1/client/chat/athena/history?chat_id=athena_chat_cycle_c4a_1_week_1',
            'POST /api/v1/client/chat/athena',
            'GET /api/v1/client/chat/athena/quota',
            'POST /api/v1/client/chat/athena/emergency/sos',
            'POST /api/v1/client/chat/athena/emergency/close',
          ]),
        );
      },
    );

    testWidgets(
      '2. Thread management: switches between Active Weekly, Archived Weekly (read-only), Active Emergency, and Archived Emergency (read-only)',
      (tester) async {
        const cycleId = 'cycle_threads_c4a';
        int postChatCalls = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/threads') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'threads': _sampleFourThreads(cycleId),
                'active_weekly_chat_id': 'athena_chat_${cycleId}_week_2',
                'active_emergency_chat_id':
                    'athena_emergency_${cycleId}_ep_active',
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 1),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena/quota') {
            return http.Response(
              json.encode(_buildQuotaJson(cycleId: cycleId, used: 1)),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            final chatId = request.url.queryParameters['chat_id'] ??
                'athena_chat_${cycleId}_week_2';
            final isArchived =
                chatId.endsWith('week_1') || chatId.endsWith('ep_closed');
            final isEmergency = chatId.contains('emergency');
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': chatId,
                'chat_type': isEmergency ? 'emergency' : 'weekly',
                'thread_status': isArchived ? 'archived_read_only' : 'active',
                'threads': _sampleFourThreads(cycleId),
                'active_weekly_chat_id': 'athena_chat_${cycleId}_week_2',
                'active_emergency_chat_id':
                    'athena_emergency_${cycleId}_ep_active',
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 1),
                'messages': [
                  {
                    'message_id': 'msg_$chatId',
                    'sender': 'curator',
                    'text': 'Welcome to thread $chatId',
                    'timestamp': '2026-11-29T08:00:00Z',
                    'chat_id': chatId,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            postChatCalls++;
            return http.Response('{}', 200);
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_threads',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: 'athena_chat_${cycleId}_week_2',
          ),
        );
        await tester.pumpAndSettle();

        // Active Weekly Chat (Week 2) is loaded initially
        expect(
          find.text('Welcome to thread athena_chat_${cycleId}_week_2'),
          findsOneWidget,
        );
        expect(find.byKey(const Key('chat_read_only_banner')), findsNothing);
        expect(
          tester.widget<TextField>(find.byKey(const Key('chat_input_field'))).enabled,
          isTrue,
        );

        // Open 'Your Chats' Navigation Drawer and switch to Archived Weekly Chat (Week 1)
        await _switchThreadViaDrawer(
          tester,
          'athena_chat_${cycleId}_week_1',
        );

        expect(
          find.text('Welcome to thread athena_chat_${cycleId}_week_1'),
          findsOneWidget,
        );
        expect(find.byKey(const Key('chat_read_only_banner')), findsOneWidget);
        expect(
          tester.widget<TextField>(find.byKey(const Key('chat_input_field'))).enabled,
          isFalse,
        );
        expect(
          tester.widget<IconButton>(find.byKey(const Key('chat_send_button'))).onPressed,
          isNull,
        );
        expect(postChatCalls, equals(0));

        // Switch to Active Emergency Chat via Navigation Drawer
        await _switchThreadViaDrawer(
          tester,
          'athena_emergency_${cycleId}_ep_active',
        );

        expect(
          find.text('Welcome to thread athena_emergency_${cycleId}_ep_active'),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('chat_active_emergency_banner')),
          findsOneWidget,
        );
        expect(find.byKey(const Key('chat_read_only_banner')), findsNothing);
        expect(
          tester.widget<TextField>(find.byKey(const Key('chat_input_field'))).enabled,
          isTrue,
        );

        // Switch to Archived Emergency Chat (#1) -> strictly read-only
        await _switchThreadViaDrawer(
          tester,
          'athena_emergency_${cycleId}_ep_closed',
        );

        expect(
          find.text('Welcome to thread athena_emergency_${cycleId}_ep_closed'),
          findsOneWidget,
        );
        expect(find.byKey(const Key('chat_read_only_banner')), findsOneWidget);
        expect(
          find.byKey(const Key('chat_active_emergency_banner')),
          findsNothing,
        );
        expect(
          tester.widget<TextField>(find.byKey(const Key('chat_input_field'))).enabled,
          isFalse,
        );
      },
    );

    testWidgets(
      '3. Manual SOS: Cancel in modal makes 0 backend calls and creates no episode; Confirm calls /emergency/sos and opens target_chat_id',
      (tester) async {
        const cycleId = 'cycle_sos_c4a';
        const emergencyChatId = 'athena_emergency_${cycleId}_ep_sos_99';
        int sosPostCalls = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            final qChatId = request.url.queryParameters['chat_id'] ??
                'athena_chat_${cycleId}_week_1';
            if (qChatId == emergencyChatId) {
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'chat_id': emergencyChatId,
                  'chat_type': 'emergency',
                  'thread_status': 'active',
                  'messages': [
                    {
                      'message_id': 'msg_sos_99',
                      'sender': 'curator',
                      'text': 'Emergency Athena SOS active. How are you feeling right now?',
                      'timestamp': '2026-11-29T08:15:00Z',
                      'chat_id': emergencyChatId,
                      'episode_id': 'ep_sos_99',
                    },
                  ],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': 'athena_chat_${cycleId}_week_1',
                'chat_type': 'weekly',
                'thread_status': 'active',
                'messages': [
                  {
                    'message_id': 'msg_w1',
                    'sender': 'curator',
                    'text': 'Regular weekly chat greeting.',
                    'timestamp': '2026-11-29T08:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.url.path == '/api/v1/client/chat/athena/emergency/sos' &&
              request.method == 'POST') {
            sosPostCalls++;
            return http.Response(
              json.encode({
                'status': 'started',
                'confirmed': true,
                'started': true,
                'episode_created': true,
                'gemini_called': true,
                'cycle_id': cycleId,
                'episode_id': 'ep_sos_99',
                'target_chat_id': emergencyChatId,
                'chat_type': 'emergency',
                'thread_status': 'active',
                'reply':
                    'Emergency Athena SOS active. How are you feeling right now?',
                'message_id': 'msg_sos_99',
                'created_at': '2026-11-29T08:15:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_sos',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        // 1. Tap SOS button -> modal opens -> tap Cancel -> 0 backend calls!
        await tester.tap(find.byKey(const Key('chat_appbar_sos_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('chat_manual_sos_dialog')), findsOneWidget);

        await tester.tap(find.byKey(const Key('chat_manual_sos_cancel_button')));
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('chat_manual_sos_dialog')), findsNothing);
        expect(sosPostCalls, equals(0));
        expect(find.text('Regular weekly chat greeting.'), findsOneWidget);

        // 2. Tap SOS button -> modal opens -> tap Confirm -> calls /emergency/sos and opens target_chat_id
        await tester.tap(find.byKey(const Key('chat_appbar_sos_button')));
        await tester.pumpAndSettle();
        await tester.tap(
          find.byKey(const Key('chat_manual_sos_confirm_button')),
        );
        await tester.pumpAndSettle();

        expect(sosPostCalls, equals(1));
        expect(
          find.text(
            'Emergency Athena SOS active. How are you feeling right now?',
          ),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('chat_active_emergency_banner')),
          findsOneWidget,
        );
      },
    );

    testWidgets(
      '4. Conversational emergency: displays immediate_emergency_guidance immediately (0s delay) and auto-transitions to target_chat_id after 5 ticks',
      (tester) async {
        const cycleId = 'cycle_conv_emerg';
        const weeklyChatId = 'athena_chat_${cycleId}_week_1';
        const emergencyChatId = 'athena_emergency_${cycleId}_ep_conv_1';
        final requestedHistoryChats = <String?>[];

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            final qChatId = request.url.queryParameters['chat_id'];
            requestedHistoryChats.add(qChatId);
            if (qChatId == emergencyChatId) {
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'chat_id': emergencyChatId,
                  'chat_type': 'emergency',
                  'thread_status': 'active',
                  'messages': [
                    {
                      'message_id': 'msg_emerg_init',
                      'sender': 'curator',
                      'text': 'Emergency Episode opened for radiating chest pressure.',
                      'timestamp': '2026-11-29T08:20:05Z',
                      'chat_id': emergencyChatId,
                      'episode_id': 'ep_conv_1',
                    },
                  ],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': weeklyChatId,
                'chat_type': 'weekly',
                'thread_status': 'active',
                'messages': [
                  {
                    'message_id': 'msg_w1_init',
                    'sender': 'curator',
                    'text': 'Good morning! How did you sleep?',
                    'timestamp': '2026-11-29T08:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            return http.Response(
              json.encode({
                'reply':
                    'Stop all physical activity immediately and sit or lie down. Transitioning you to Emergency Athena Chat.',
                'emergency_trigger': true,
                'emergency_notice':
                    'IMMEDIATE GUIDANCE: Call 112/911 if crushing chest pain persists.',
                'cycle_id': cycleId,
                'message_id': 'msg_transfer_01',
                'chat_id': weeklyChatId,
                'chat_type': 'weekly',
                'episode_id': 'ep_conv_1',
                'emergency_transition_required': true,
                'target_chat_id': emergencyChatId,
                'delay_seconds': 5,
                'source_chat_id': weeklyChatId,
                'transfer_message_id': 'msg_transfer_01',
                'emergency_transition': {
                  'emergency_transition_required': true,
                  'target_chat_id': emergencyChatId,
                  'episode_id': 'ep_conv_1',
                  'delay_seconds': 5,
                  'source_chat_id': weeklyChatId,
                  'transfer_message_id': 'msg_transfer_01',
                  'trigger_kind': 'conversational_emergency',
                  'immediate_emergency_guidance':
                      'IMMEDIATE GUIDANCE: Call 112/911 if crushing chest pain persists.',
                },
                'message_intents': ['emergency'],
                'created_at': '2026-11-29T08:20:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_conv_emerg',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'I have sudden chest pressure radiating to my left arm',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pump();

        // Immediate emergency guidance MUST appear immediately without waiting 5 seconds
        expect(
          find.byKey(const Key('chat_emergency_transition_banner')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('chat_immediate_emergency_guidance_text')),
          findsOneWidget,
        );
        expect(
          find.text(
            'IMMEDIATE GUIDANCE: Call 112/911 if crushing chest pain persists.',
          ),
          findsOneWidget,
        );
        expect(
          find.text('Switching to Emergency Athena Chat in 5s...'),
          findsOneWidget,
        );
        expect(requestedHistoryChats.contains(emergencyChatId), isFalse);

        // Advance 4 seconds: still in weekly chat showing countdown
        await tester.pump(const Duration(seconds: 4));
        expect(
          find.text('Switching to Emergency Athena Chat in 1s...'),
          findsOneWidget,
        );
        expect(requestedHistoryChats.contains(emergencyChatId), isFalse);

        // Advance final 1 second (total 5s): automatically transitions to target_chat_id!
        await tester.pump(const Duration(seconds: 1));
        await tester.pumpAndSettle();

        expect(requestedHistoryChats.contains(emergencyChatId), isTrue);
        expect(
          find.text('Emergency Episode opened for radiating chest pressure.'),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('chat_active_emergency_banner')),
          findsOneWidget,
        );
      },
    );

    testWidgets(
      '5. Leaving screen never auto-closes active emergency episode; explicit CLOSE EPISODE button calls /emergency/close and archives thread read-only',
      (tester) async {
        const cycleId = 'cycle_close_ep';
        const emergencyChatId = 'athena_emergency_${cycleId}_ep_active';
        int closeEpisodeCalls = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': emergencyChatId,
                'chat_type': 'emergency',
                'thread_status': 'active',
                'messages': [
                  {
                    'message_id': 'msg_ep_1',
                    'sender': 'curator',
                    'text': 'Active emergency episode message.',
                    'timestamp': '2026-11-29T08:00:00Z',
                    'chat_id': emergencyChatId,
                    'episode_id': 'ep_active',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path ==
                  '/api/v1/client/chat/athena/emergency/close' &&
              request.method == 'POST') {
            closeEpisodeCalls++;
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'episode_id': 'ep_active',
                'chat_id': emergencyChatId,
                'thread_status': 'archived_read_only',
                'episode_status': 'closed',
                'trigger_kind': 'manual_sos',
                'closure_reason': 'patient_initiated_exit',
                'closure_initiator': 'patient',
                'medical_resolution_status': 'resolved_stable',
                'closing_message_id': 'msg_ep_closed_1',
                'reply':
                    'Emergency episode closed. This thread is now archived and read-only.',
                'closed_at_utc': '2026-11-29T08:30:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_close_ep',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: emergencyChatId,
          ),
        );
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('chat_active_emergency_banner')),
          findsOneWidget,
        );
        expect(closeEpisodeCalls, equals(0));

        // 1. Unmount/leave screen -> MUST NOT call /emergency/close
        await tester.pumpWidget(const MaterialApp(home: Scaffold()));
        await tester.pumpAndSettle();
        expect(closeEpisodeCalls, equals(0));

        // 2. Re-open screen and tap CLOSE EPISODE -> calls /emergency/close and archives thread read-only
        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: emergencyChatId,
          ),
        );
        await tester.pumpAndSettle();

        await tester.tap(find.byKey(const Key('chat_close_emergency_button')));
        await tester.pumpAndSettle();

        expect(closeEpisodeCalls, equals(1));
        expect(find.byKey(const Key('chat_read_only_banner')), findsOneWidget);
        expect(
          find.text(
            'Emergency episode closed. This thread is now archived and read-only.',
          ),
          findsOneWidget,
        );
        expect(
          tester.widget<TextField>(find.byKey(const Key('chat_input_field'))).enabled,
          isFalse,
        );
      },
    );

    testWidgets(
      '6. Daily quota (5/day), free first answer indicator, quota_exceeded state, and 409 conflict handling (archived_read_only & weekly_rollover_pending)',
      (tester) async {
        const cycleId = 'cycle_quota_c4a';
        const weeklyChatId = 'athena_chat_${cycleId}_week_1';
        int postTurnNumber = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': weeklyChatId,
                'chat_type': 'weekly',
                'thread_status': 'active',
                'quota_status': _buildQuotaJson(
                  cycleId: cycleId,
                  used: 0,
                  limit: 5,
                  freeFirstAnswerAvailable: true,
                ),
                'messages': [
                  {
                    'message_id': 'msg_q1',
                    'sender': 'curator',
                    'text': 'Daily Question #1: How was your morning blood pressure?',
                    'timestamp': '2026-11-29T07:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            postTurnNumber++;
            if (postTurnNumber == 1) {
              // Turn 1: Free first answer applied (0/5 used)
              return http.Response(
                json.encode({
                  'reply': 'Thank you for reporting 120/78. Recorded as your free daily reply.',
                  'cycle_id': cycleId,
                  'message_id': 'msg_reply_free',
                  'chat_id': weeklyChatId,
                  'chat_type': 'weekly',
                  'created_at': '2026-11-29T07:05:00Z',
                  'daily_message_limit': 5,
                  'daily_messages_used': 0,
                  'daily_messages_remaining': 5,
                  'free_first_answer_applied': true,
                  'message_counted': false,
                  'quota_status': _buildQuotaJson(
                    cycleId: cycleId,
                    used: 0,
                    limit: 5,
                    freeFirstAnswerAvailable: false,
                    freeFirstAnswerUsedToday: true,
                  ),
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (postTurnNumber == 2) {
              // Turn 2: Server returns 5/5 quota_exceeded
              return http.Response(
                json.encode({
                  'reply':
                      'You have reached your 5 regular messages for today. Emergency help remains available 24/7.',
                  'cycle_id': cycleId,
                  'message_id': 'msg_reply_quota_5',
                  'chat_id': weeklyChatId,
                  'chat_type': 'weekly',
                  'created_at': '2026-11-29T07:10:00Z',
                  'daily_message_limit': 5,
                  'daily_messages_used': 5,
                  'daily_messages_remaining': 0,
                  'quota_exceeded': true,
                  'free_first_answer_applied': false,
                  'message_counted': false,
                  'quota_status': _buildQuotaJson(
                    cycleId: cycleId,
                    used: 5,
                    limit: 5,
                    freeFirstAnswerAvailable: false,
                    freeFirstAnswerUsedToday: true,
                  ),
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (postTurnNumber == 3) {
              // Turn 3: 409 athena_weekly_rollover_pending -> keeps pending message retryable
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'athena_weekly_rollover_pending',
                    'message': 'Weekly Consilium rollover is currently in progress.',
                    'weekly_rollover_pending': true,
                    'weekly_rollover_status': 'weekly_consilium_in_progress',
                    'rollover_from_week': 1,
                    'rollover_to_week': 2,
                  },
                }),
                409,
                headers: {'content-type': 'application/json'},
              );
            }
            // Turn 4: 409 athena_chat_archived_read_only -> marks thread read-only and discards pending bubble
            return http.Response(
              json.encode({
                'detail': {
                  'code': 'athena_chat_archived_read_only',
                  'message': 'Week 1 Chat has been archived and is now read-only.',
                  'chat_id': weeklyChatId,
                },
              }),
              409,
              headers: {'content-type': 'application/json'},
            );
          }

          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8000', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_quota',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        // Initial quota bar: 0/5 and free first answer badge visible
        expect(find.byKey(const Key('chat_quota_status_bar')), findsOneWidget);
        expect(find.text('Daily Quota: 0/5 (5 left)'), findsOneWidget);
        expect(
          find.byKey(const Key('chat_free_first_answer_badge')),
          findsOneWidget,
        );

        // Turn 1: Send answer to first daily question -> free first answer applied (0/5 used)
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'My morning BP was 120/78',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(find.text('Daily Quota: 0/5 (5 left)'), findsOneWidget);
        expect(
          find.byKey(const Key('chat_free_first_answer_used_badge')),
          findsOneWidget,
        );

        // Turn 2: Quota reaches 5/5 -> quota exceeded banner shown, input still enabled for emergency bypass
        // C4-A.1 (ISSUE-03): Rejected regular message MUST NOT be marked 'sent' in history and MUST be restored to input field.
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Another regular question',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(find.text('Daily Quota: 5/5 (0 left)'), findsOneWidget);
        expect(
          find.byKey(const Key('chat_quota_exceeded_banner')),
          findsOneWidget,
        );
        final inputAfterQuotaExceeded = tester.widget<TextField>(
          find.byKey(const Key('chat_input_field')),
        );
        expect(inputAfterQuotaExceeded.enabled, isTrue);
        expect(
          inputAfterQuotaExceeded.controller?.text,
          equals('Another regular question'),
        );
        expect(
          vault
              .getCuratorChatHistory(chatId: weeklyChatId)
              .any((m) => m['text'] == 'Another regular question'),
          isFalse,
        );
        expect(
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_quota',
            cycleId: cycleId,
            chatId: weeklyChatId,
          ),
          isNull,
        );

        // Turn 3: 409 athena_weekly_rollover_pending -> shows rollover banner & RETRY button
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Message during rollover',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('chat_weekly_rollover_banner')),
          findsOneWidget,
        );
        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);

        // Turn 4: Tap RETRY -> server now returns 409 athena_chat_archived_read_only -> marks thread read-only
        await tester.tap(find.byKey(const Key('chat_retry_button')));
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('chat_read_only_banner')), findsOneWidget);
        expect(
          tester.widget<TextField>(find.byKey(const Key('chat_input_field'))).enabled,
          isFalse,
        );
      },
    );

    test(
      '7. Patient isolation: switching from Patient A to Patient B strictly isolates threads, quota status, and per-thread messages in VaultService',
      () async {
        final vault = VaultService(storage: vaultStorage);
        await vault.initFuture;
        await vault.setActivePatientId('patient_c4a_A');

        final threadsA = _sampleFourThreads('cycle_A')
            .map((e) => AthenaChatThreadRecord.fromJson(e))
            .toList();
        final quotaA = AthenaDailyQuotaStatusResponse.fromJson(
          _buildQuotaJson(cycleId: 'cycle_A', used: 4, limit: 5),
        );

        vault.syncAthenaChatThreads(
          threads: threadsA,
          activeWeeklyChatId: 'athena_chat_cycle_A_week_2',
          activeEmergencyChatId: 'athena_emergency_cycle_A_ep_active',
          quotaStatus: quotaA,
          selectedChatId: 'athena_chat_cycle_A_week_2',
          expectedPatientId: 'patient_c4a_A',
        );
        vault.syncCuratorChatHistory(
          [
            {
              'sender': 'curator',
              'text': 'Confidential Patient A Week 2 message',
              'chat_id': 'athena_chat_cycle_A_week_2',
            },
          ],
          cycleId: 'cycle_A',
          chatId: 'athena_chat_cycle_A_week_2',
          expectedPatientId: 'patient_c4a_A',
        );

        expect(vault.athenaChatThreads.length, equals(4));
        expect(vault.athenaDailyQuotaStatus?.dailyMessagesUsed, equals(4));
        expect(
          vault.getCuratorChatHistory(chatId: 'athena_chat_cycle_A_week_2').single['text'],
          equals('Confidential Patient A Week 2 message'),
        );

        // Switch to Patient B -> Patient A's threads, quota, and messages MUST NOT leak
        await vault.setActivePatientId('patient_c4a_B');
        expect(vault.athenaChatThreads, isEmpty);
        expect(vault.athenaDailyQuotaStatus, isNull);
        expect(
          vault.getCuratorChatHistory(chatId: 'athena_chat_cycle_A_week_2'),
          isEmpty,
        );
        expect(vault.getCuratorChatHistory(), isEmpty);

        // Switch back to Patient A -> restores Patient A's encrypted threads, quota, and messages
        await vault.setActivePatientId('patient_c4a_A');
        expect(vault.athenaChatThreads.length, equals(4));
        expect(vault.athenaDailyQuotaStatus?.dailyMessagesUsed, equals(4));
        expect(
          vault.getCuratorChatHistory(chatId: 'athena_chat_cycle_A_week_2').single['text'],
          equals('Confidential Patient A Week 2 message'),
        );
      },
    );

    testWidgets(
      '8. [ISSUE-01] Neo Cycle isolation: transitionToNeoCycle purges all C4-A thread/quota/per-thread caches and CuratorChatScreen recovers from 404 stale chat_id of previous cycle',
      (tester) async {
        const oldCycleId = 'cycle_old_1';
        const newCycleId = 'cycle_neo_2';
        const oldWeek1ChatId = 'athena_chat_cycle_old_1_week_1';
        const newWeek1ChatId = 'athena_chat_cycle_neo_2_week_1';

        int stale404Count = 0;
        int newHistoryCount = 0;

        final mockClient = MockClient((request) async {
          final path = request.url.path;
          final query = request.url.queryParameters;

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/history') {
            final requestedChatId = query['chat_id'];
            if (requestedChatId == oldWeek1ChatId) {
              stale404Count += 1;
              return http.Response(
                json.encode({
                  'detail': 'Chat thread not found in active medical cycle.',
                }),
                404,
                headers: {'content-type': 'application/json'},
              );
            }
            newHistoryCount += 1;
            return http.Response(
              json.encode({
                'cycle_id': newCycleId,
                'chat_id': newWeek1ChatId,
                'chat_type': 'weekly',
                'thread_title': 'Week 1 Chat',
                'thread_status': 'active',
                'week_number': 1,
                'active_weekly_chat_id': newWeek1ChatId,
                'active_emergency_chat_id': null,
                'threads': [
                  {
                    'chat_id': newWeek1ChatId,
                    'chat_type': 'weekly',
                    'title': 'Week 1 Chat',
                    'status': 'active',
                    'cycle_id': newCycleId,
                    'week_number': 1,
                    'created_at_utc': '2026-11-29T08:00:00Z',
                  },
                ],
                'quota_status': _buildQuotaJson(
                  cycleId: newCycleId,
                  used: 0,
                  limit: 5,
                ),
                'messages': [
                  {
                    'message_id': 'msg_neo2_welcome',
                    'sender': 'curator',
                    'text': 'Welcome to Neo Cycle 2 Week 1!',
                    'timestamp': '2026-11-29T08:00:01Z',
                    'chat_id': newWeek1ChatId,
                    'chat_type': 'weekly',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/threads') {
            return http.Response(
              json.encode({
                'cycle_id': newCycleId,
                'active_weekly_chat_id': newWeek1ChatId,
                'active_emergency_chat_id': null,
                'weekly_rollover_pending': false,
                'threads': [
                  {
                    'chat_id': newWeek1ChatId,
                    'chat_type': 'weekly',
                    'title': 'Week 1 Chat',
                    'status': 'active',
                    'cycle_id': newCycleId,
                    'week_number': 1,
                    'created_at_utc': '2026-11-29T08:00:00Z',
                  },
                ],
                'quota_status': _buildQuotaJson(
                  cycleId: newCycleId,
                  used: 0,
                  limit: 5,
                ),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/quota') {
            return http.Response(
              json.encode(
                _buildQuotaJson(cycleId: newCycleId, used: 0, limit: 5),
              ),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_neo_cycle',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        // Seed Cycle 1 threads, quota, and messages
        final oldThreads = _sampleFourThreads(oldCycleId)
            .map((e) => AthenaChatThreadRecord.fromJson(e))
            .toList();
        vault.syncAthenaChatThreads(
          threads: oldThreads,
          activeWeeklyChatId: oldWeek1ChatId,
          activeEmergencyChatId: 'athena_emergency_cycle_old_1_ep_active',
          weeklyRolloverPending: true,
          weeklyRolloverStatus: 'weekly_consilium_in_progress',
          quotaStatus: AthenaDailyQuotaStatusResponse.fromJson(
            _buildQuotaJson(cycleId: oldCycleId, used: 4, limit: 5),
          ),
          selectedChatId: oldWeek1ChatId,
          expectedPatientId: 'pat_neo_cycle',
        );
        vault.syncCuratorChatHistory(
          [
            {
              'sender': 'curator',
              'text': 'Old Cycle 1 Week 1 secret message',
              'chat_id': oldWeek1ChatId,
            },
          ],
          cycleId: oldCycleId,
          chatId: oldWeek1ChatId,
          expectedPatientId: 'pat_neo_cycle',
        );

        expect(vault.athenaChatThreads, isNotEmpty);
        expect(vault.selectedAthenaChatId, equals(oldWeek1ChatId));
        expect(
          vault.getCuratorChatHistory(chatId: oldWeek1ChatId),
          isNotEmpty,
        );

        // Transition to Neo Cycle 2 -> must clear all C4-A thread/quota/per-thread caches
        await vault.transitionToNeoCycle(
          newCycleId,
          previousCycleId: oldCycleId,
        );

        expect(vault.consiliumCycleId, equals(newCycleId));
        expect(vault.athenaChatThreads, isEmpty);
        expect(vault.selectedAthenaChatId, isNull);
        expect(vault.activeWeeklyChatId, isNull);
        expect(vault.activeEmergencyChatId, isNull);
        expect(vault.weeklyRolloverPending, isFalse);
        expect(vault.weeklyRolloverStatus, equals('idle'));
        expect(vault.athenaDailyQuotaStatus, isNull);
        expect(vault.getCuratorChatHistory(chatId: oldWeek1ChatId), isEmpty);
        expect(vault.getCuratorChatHistory(), isEmpty);
        // Historical cycle archive remains intact
        expect(
          vault.archivedChatHistoryByCycle[oldCycleId]?.single['text'],
          equals('Old Cycle 1 Week 1 secret message'),
        );

        // Now test 404 stale chat_id recovery when CuratorChatScreen opens with stale oldWeek1ChatId
        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: oldWeek1ChatId,
          ),
        );
        await tester.pumpAndSettle();

        expect(stale404Count, equals(1));
        expect(newHistoryCount, greaterThanOrEqualTo(1));
        expect(
          find.text('Welcome to Neo Cycle 2 Week 1!'),
          findsOneWidget,
        );
        expect(
          find.text('Old Cycle 1 Week 1 secret message'),
          findsNothing,
        );
        expect(vault.selectedAthenaChatId, equals(newWeek1ChatId));
      },
    );

    testWidgets(
      '9. [ISSUE-02] Strict per-thread history isolation by chat_id: non-empty Week 1 -> empty Week 2, uncached Emergency while offline, and late async completion after thread switch',
      (tester) async {
        const cycleId = 'cycle_strict_iso';
        const week1ChatId = 'athena_chat_cycle_strict_iso_week_1';
        const week2ChatId = 'athena_chat_cycle_strict_iso_week_2';
        const emergChatId = 'athena_emergency_cycle_strict_iso_ep_1';

        bool simulateOfflineForEmerg = true;
        final Completer<http.Response> week1PostCompleter =
            Completer<http.Response>();

        final threadsJson = [
          {
            'chat_id': week1ChatId,
            'chat_type': 'weekly',
            'title': 'Week 1 Chat',
            'status': 'active',
            'cycle_id': cycleId,
            'week_number': 1,
            'created_at_utc': '2026-11-15T08:00:00Z',
          },
          {
            'chat_id': week2ChatId,
            'chat_type': 'weekly',
            'title': 'Week 2 Chat',
            'status': 'active',
            'cycle_id': cycleId,
            'week_number': 2,
            'created_at_utc': '2026-11-22T08:00:00Z',
          },
          {
            'chat_id': emergChatId,
            'chat_type': 'emergency',
            'title': 'Emergency Chat',
            'status': 'active',
            'cycle_id': cycleId,
            'episode_id': 'ep_1',
            'created_at_utc': '2026-11-25T11:30:00Z',
          },
        ];

        final mockClient = MockClient((request) async {
          final path = request.url.path;
          final query = request.url.queryParameters;

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/threads') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'active_weekly_chat_id': week2ChatId,
                'active_emergency_chat_id': emergChatId,
                'weekly_rollover_pending': false,
                'threads': threadsJson,
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 1),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/quota') {
            return http.Response(
              json.encode(_buildQuotaJson(cycleId: cycleId, used: 1)),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/history') {
            final requestedChatId = query['chat_id'] ?? week1ChatId;
            if (requestedChatId == week1ChatId) {
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'chat_id': week1ChatId,
                  'chat_type': 'weekly',
                  'thread_title': 'Week 1 Chat',
                  'thread_status': 'active',
                  'week_number': 1,
                  'active_weekly_chat_id': week2ChatId,
                  'active_emergency_chat_id': emergChatId,
                  'threads': threadsJson,
                  'quota_status': _buildQuotaJson(cycleId: cycleId, used: 1),
                  'messages': [
                    {
                      'message_id': 'msg_w1_only',
                      'sender': 'curator',
                      'text': 'Week 1 exclusive message content',
                      'timestamp': '2026-11-15T08:01:00Z',
                      'chat_id': week1ChatId,
                      'chat_type': 'weekly',
                    },
                  ],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (requestedChatId == week2ChatId) {
              // Empty Week 2
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'chat_id': week2ChatId,
                  'chat_type': 'weekly',
                  'thread_title': 'Week 2 Chat',
                  'thread_status': 'active',
                  'week_number': 2,
                  'active_weekly_chat_id': week2ChatId,
                  'active_emergency_chat_id': emergChatId,
                  'threads': threadsJson,
                  'quota_status': _buildQuotaJson(cycleId: cycleId, used: 1),
                  'messages': [],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (requestedChatId == emergChatId) {
              if (simulateOfflineForEmerg) {
                throw SocketException('Simulated offline network failure');
              }
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'chat_id': emergChatId,
                  'chat_type': 'emergency',
                  'thread_title': 'Emergency Chat',
                  'thread_status': 'active',
                  'episode_id': 'ep_1',
                  'active_weekly_chat_id': week2ChatId,
                  'active_emergency_chat_id': emergChatId,
                  'threads': threadsJson,
                  'messages': [],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
          }

          if (request.method == 'POST' &&
              path == '/api/v1/client/chat/athena') {
            return week1PostCompleter.future;
          }

          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_strict_iso',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: week1ChatId,
          ),
        );
        await tester.pumpAndSettle();

        // 1. Week 1 loads with its message
        expect(find.text('Week 1 exclusive message content'), findsOneWidget);

        // 2. Switch from non-empty Week 1 to empty Week 2 -> Week 1 message MUST NOT leak
        await _switchThreadViaDrawer(tester, week2ChatId);

        expect(find.text('Week 1 exclusive message content'), findsNothing);
        expect(vault.getCuratorChatHistory(chatId: week2ChatId), isEmpty);
        expect(
          vault.getCuratorChatHistory(chatId: week1ChatId).single['text'],
          equals('Week 1 exclusive message content'),
        );

        // 3. Switch back to Week 1 -> Week 1 message is still intact
        await _switchThreadViaDrawer(tester, week1ChatId);
        expect(find.text('Week 1 exclusive message content'), findsOneWidget);

        // 4. Switch from non-empty Week 1 to uncached Emergency while offline -> MUST NOT show Week 1 messages
        await _switchThreadViaDrawer(tester, emergChatId);

        expect(find.text('Week 1 exclusive message content'), findsNothing);
        expect(vault.getCuratorChatHistory(chatId: emergChatId), isEmpty);

        // 4b. Restore network and switch from Week 1 to uncached Emergency online -> still 0 leaked messages
        await _switchThreadViaDrawer(tester, week1ChatId);
        expect(find.text('Week 1 exclusive message content'), findsOneWidget);
        simulateOfflineForEmerg = false;
        await _switchThreadViaDrawer(tester, emergChatId);
        expect(find.text('Week 1 exclusive message content'), findsNothing);

        // 5. Switch back to Week 1, start an async send, then switch to empty Week 2 before completion
        await _switchThreadViaDrawer(tester, week1ChatId);
        expect(find.text('Week 1 exclusive message content'), findsOneWidget);

        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'In-flight question for Week 1',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pump();

        // Switch to Week 2 while Week 1 POST is still in flight
        await tester.tap(find.byKey(const Key('chat_thread_switcher_button')));
        await tester.pump();
        await tester.tap(find.byKey(const Key('chat_thread_item_$week2ChatId')));
        await tester.pumpAndSettle();
        expect(find.text('Week 1 exclusive message content'), findsNothing);

        // Complete the late Week 1 response
        week1PostCompleter.complete(
          http.Response(
            json.encode({
              'reply': 'Late reply belonging exclusively to Week 1',
              'cycle_id': cycleId,
              'message_id': 'msg_w1_late_reply',
              'user_message_id': 'msg_w1_late_user',
              'chat_id': week1ChatId,
              'chat_type': 'weekly',
              'created_at': '2026-11-15T08:05:00Z',
              'quota_status': _buildQuotaJson(cycleId: cycleId, used: 2),
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await tester.pumpAndSettle();

        // Week 2 UI MUST NOT display Week 1's late reply
        expect(
          find.text('Late reply belonging exclusively to Week 1'),
          findsNothing,
        );
        expect(vault.getCuratorChatHistory(chatId: week2ChatId), isEmpty);

        // Week 1 cache in VaultService MUST contain the completed user + assistant turn
        final week1History = vault.getCuratorChatHistory(chatId: week1ChatId);
        expect(
          week1History.any((m) => m['text'] == 'In-flight question for Week 1'),
          isTrue,
        );
        expect(
          week1History.any(
            (m) => m['text'] == 'Late reply belonging exclusively to Week 1',
          ),
          isTrue,
        );
      },
    );

    testWidgets(
      '10. [ISSUE-03] Quota exceeded at 5/5: regular message is rejected without sent status and restored to input field, whereas emergency message at 5/5 bypasses quota',
      (tester) async {
        const cycleId = 'cycle_quota_bypass_c4a1';
        const weeklyChatId = 'athena_chat_cycle_quota_bypass_c4a1_week_1';
        const emergChatId = 'athena_emergency_cycle_quota_bypass_c4a1_ep_1';
        int postTurn = 0;

        final mockClient = MockClient((request) async {
          final path = request.url.path;

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': weeklyChatId,
                'chat_type': 'weekly',
                'thread_title': 'Week 1 Chat',
                'thread_status': 'active',
                'week_number': 1,
                'active_weekly_chat_id': weeklyChatId,
                'threads': [
                  {
                    'chat_id': weeklyChatId,
                    'chat_type': 'weekly',
                    'title': 'Week 1 Chat',
                    'status': 'active',
                    'cycle_id': cycleId,
                    'week_number': 1,
                    'created_at_utc': '2026-11-29T07:00:00Z',
                  },
                ],
                'quota_status': _buildQuotaJson(
                  cycleId: cycleId,
                  used: 5,
                  limit: 5,
                  freeFirstAnswerAvailable: false,
                  freeFirstAnswerUsedToday: true,
                ),
                'messages': [
                  {
                    'message_id': 'msg_init_q5',
                    'sender': 'curator',
                    'text': 'Good morning! How are you feeling?',
                    'timestamp': '2026-11-29T07:01:00Z',
                    'chat_id': weeklyChatId,
                    'chat_type': 'weekly',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'POST' &&
              path == '/api/v1/client/chat/athena') {
            postTurn += 1;
            if (postTurn == 1) {
              // Regular message at 5/5 -> rejected by server with quota_exceeded: true
              return http.Response(
                json.encode({
                  'reply':
                      'Daily limit of 5 regular messages reached. Emergency symptoms are still accepted.',
                  'cycle_id': cycleId,
                  'message_id': 'msg_refusal_5_5',
                  'chat_id': weeklyChatId,
                  'chat_type': 'weekly',
                  'created_at': '2026-11-29T09:00:00Z',
                  'daily_message_limit': 5,
                  'daily_messages_used': 5,
                  'daily_messages_remaining': 0,
                  'quota_exceeded': true,
                  'free_first_answer_applied': false,
                  'message_counted': false,
                  'emergency_transition_required': false,
                  'quota_status': _buildQuotaJson(
                    cycleId: cycleId,
                    used: 5,
                    limit: 5,
                    freeFirstAnswerAvailable: false,
                    freeFirstAnswerUsedToday: true,
                  ),
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            // Turn 2: Emergency symptom message at 5/5 -> accepted by server with emergency bypass
            return http.Response(
              json.encode({
                'reply':
                    'URGENT: Severe chest pain requires immediate emergency evaluation.',
                'cycle_id': cycleId,
                'message_id': 'msg_emerg_bypass_5_5',
                'user_message_id': 'msg_user_emerg_5_5',
                'chat_id': weeklyChatId,
                'chat_type': 'weekly',
                'created_at': '2026-11-29T09:01:00Z',
                'daily_message_limit': 5,
                'daily_messages_used': 5,
                'daily_messages_remaining': 0,
                'quota_exceeded': true,
                'free_first_answer_applied': false,
                'message_counted': false,
                'emergency_detected': true,
                'emergency_transition_required': true,
                'episode_id': 'ep_q5_emerg',
                'immediate_emergency_guidance':
                    'Call 112/911 immediately and sit down.',
                'emergency_transition': {
                  'transition_required': true,
                  'target_chat_id': emergChatId,
                  'target_chat_type': 'emergency',
                  'episode_id': 'ep_q5_emerg',
                  'delay_seconds': 5,
                  'countdown_auto_switch': true,
                  'immediate_emergency_guidance':
                      'Call 112/911 immediately and sit down.',
                },
                'quota_status': _buildQuotaJson(
                  cycleId: cycleId,
                  used: 5,
                  limit: 5,
                  freeFirstAnswerAvailable: false,
                  freeFirstAnswerUsedToday: true,
                ),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_quota_bypass',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            emergencyTransitionTickDuration: const Duration(hours: 1),
          ),
        );
        await tester.pumpAndSettle();

        // Turn 1: Send regular message at 5/5 -> rejected
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Can I drink green tea tonight?',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        // Must NOT be stored as 'sent' in VaultService
        final historyAfterRefusal =
            vault.getCuratorChatHistory(chatId: weeklyChatId);
        expect(
          historyAfterRefusal.any(
            (m) => m['text'] == 'Can I drink green tea tonight?',
          ),
          isFalse,
        );
        expect(
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_quota_bypass',
            cycleId: cycleId,
            chatId: weeklyChatId,
          ),
          isNull,
        );
        // Original text restored in input field
        expect(
          tester
              .widget<TextField>(find.byKey(const Key('chat_input_field')))
              .controller
              ?.text,
          equals('Can I drink green tea tonight?'),
        );

        // Turn 2: Send emergency message at 5/5 -> accepted & bypasses quota
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Sudden crushing chest pain radiating to left arm',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        final historyAfterEmerg =
            vault.getCuratorChatHistory(chatId: weeklyChatId);
        expect(
          historyAfterEmerg.any(
            (m) =>
                m['text'] ==
                    'Sudden crushing chest pain radiating to left arm' &&
                m['delivery_status'] == 'sent',
          ),
          isTrue,
        );
        expect(
          find.byKey(const Key('chat_emergency_quota_bypass_badge')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('chat_emergency_transition_banner')),
          findsOneWidget,
        );
      },
    );

    testWidgets(
      '11. [ISSUE-04] Safe RETRY after 409 athena_weekly_rollover_pending completes into Week 2: preserves user message text, refreshes threads, and sends to Week 2 with a new idempotencyKey',
      (tester) async {
        const cycleId = 'cycle_rollover_c4a1';
        const week1ChatId = 'athena_chat_cycle_rollover_c4a1_week_1';
        const week2ChatId = 'athena_chat_cycle_rollover_c4a1_week_2';

        bool rolloverFinishedOnServer = false;
        final List<Map<String, dynamic>> sentPostBodies = [];

        final mockClient = MockClient((request) async {
          final path = request.url.path;
          final query = request.url.queryParameters;

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/history') {
            final requestedChatId = query['chat_id'] ??
                (rolloverFinishedOnServer ? week2ChatId : week1ChatId);
            if (requestedChatId == week2ChatId) {
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'chat_id': week2ChatId,
                  'chat_type': 'weekly',
                  'thread_title': 'Week 2 Chat',
                  'thread_status': 'active',
                  'week_number': 2,
                  'active_weekly_chat_id': week2ChatId,
                  'weekly_rollover_pending': false,
                  'threads': [
                    {
                      'chat_id': week1ChatId,
                      'chat_type': 'weekly',
                      'title': 'Week 1 Chat',
                      'status': 'archived_read_only',
                      'cycle_id': cycleId,
                      'week_number': 1,
                      'created_at_utc': '2026-11-15T08:00:00Z',
                    },
                    {
                      'chat_id': week2ChatId,
                      'chat_type': 'weekly',
                      'title': 'Week 2 Chat',
                      'status': 'active',
                      'cycle_id': cycleId,
                      'week_number': 2,
                      'created_at_utc': '2026-11-22T08:00:00Z',
                    },
                  ],
                  'quota_status': _buildQuotaJson(cycleId: cycleId, used: 0),
                  'messages': [
                    {
                      'message_id': 'msg_w2_greeting',
                      'sender': 'curator',
                      'text': 'Welcome to Week 2! Ready for your message.',
                      'timestamp': '2026-11-22T08:00:01Z',
                      'chat_id': week2ChatId,
                      'chat_type': 'weekly',
                    },
                  ],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': week1ChatId,
                'chat_type': 'weekly',
                'thread_title': 'Week 1 Chat',
                'thread_status':
                    rolloverFinishedOnServer ? 'archived_read_only' : 'active',
                'week_number': 1,
                'active_weekly_chat_id':
                    rolloverFinishedOnServer ? week2ChatId : week1ChatId,
                'weekly_rollover_pending': false,
                'threads': [
                  {
                    'chat_id': week1ChatId,
                    'chat_type': 'weekly',
                    'title': 'Week 1 Chat',
                    'status': rolloverFinishedOnServer
                        ? 'archived_read_only'
                        : 'active',
                    'cycle_id': cycleId,
                    'week_number': 1,
                    'created_at_utc': '2026-11-15T08:00:00Z',
                  },
                ],
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 0),
                'messages': [
                  {
                    'message_id': 'msg_w1_init',
                    'sender': 'curator',
                    'text': 'Week 1 conversation in progress.',
                    'timestamp': '2026-11-15T08:00:01Z',
                    'chat_id': week1ChatId,
                    'chat_type': 'weekly',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/threads') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'active_weekly_chat_id':
                    rolloverFinishedOnServer ? week2ChatId : week1ChatId,
                'active_emergency_chat_id': null,
                'weekly_rollover_pending': false,
                'threads': [
                  {
                    'chat_id': week1ChatId,
                    'chat_type': 'weekly',
                    'title': 'Week 1 Chat',
                    'status': rolloverFinishedOnServer
                        ? 'archived_read_only'
                        : 'active',
                    'cycle_id': cycleId,
                    'week_number': 1,
                    'created_at_utc': '2026-11-15T08:00:00Z',
                  },
                  if (rolloverFinishedOnServer)
                    {
                      'chat_id': week2ChatId,
                      'chat_type': 'weekly',
                      'title': 'Week 2 Chat',
                      'status': 'active',
                      'cycle_id': cycleId,
                      'week_number': 2,
                      'created_at_utc': '2026-11-22T08:00:00Z',
                    },
                ],
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 0),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/quota') {
            return http.Response(
              json.encode(_buildQuotaJson(cycleId: cycleId, used: 0)),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'POST' &&
              path == '/api/v1/client/chat/athena') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            sentPostBodies.add(body);

            if (sentPostBodies.length == 1) {
              // Step 1: 409 athena_weekly_rollover_pending
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'athena_weekly_rollover_pending',
                    'message': 'Weekly Consilium rollover is in progress.',
                    'weekly_rollover_pending': true,
                    'weekly_rollover_status': 'weekly_consilium_in_progress',
                  },
                }),
                409,
                headers: {'content-type': 'application/json'},
              );
            }
            if (sentPostBodies.length == 2) {
              // Step 2: Rollover completed on server; Week 1 is now archived_read_only
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'athena_chat_archived_read_only',
                    'message':
                        'Week 1 Chat has been archived after Weekly Consilium.',
                    'chat_id': week1ChatId,
                  },
                }),
                409,
                headers: {'content-type': 'application/json'},
              );
            }
            // Step 3: Sent in Week 2 with a new idempotencyKey -> 200 OK
            return http.Response(
              json.encode({
                'reply': 'Received your preserved message in Week 2!',
                'cycle_id': cycleId,
                'message_id': 'msg_w2_reply_1',
                'user_message_id': 'msg_w2_user_1',
                'chat_id': week2ChatId,
                'chat_type': 'weekly',
                'created_at': '2026-11-22T08:02:00Z',
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 1),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_rollover_retry',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        const importantPatientMessage =
            'My evening blood pressure after walking was 126/82.';

        // 1. Send message in Week 1 -> 409 athena_weekly_rollover_pending
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          importantPatientMessage,
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('chat_weekly_rollover_banner')),
          findsOneWidget,
        );
        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);

        // 2. Server completes Weekly Consilium & opens Week 2; user taps RETRY -> 409 athena_chat_archived_read_only
        rolloverFinishedOnServer = true;
        await tester.tap(find.byKey(const Key('chat_retry_button')));
        await tester.pumpAndSettle();

        // Old pending bubble discarded, message text preserved in input field, Week 1 marked read-only,
        // and ACTIVE CHAT button (chat_switch_to_active_weekly_button) available to switch to Week 2!
        expect(
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_rollover_retry',
            cycleId: cycleId,
            chatId: week1ChatId,
          ),
          isNull,
        );
        expect(
          tester
              .widget<TextField>(find.byKey(const Key('chat_input_field')))
              .controller
              ?.text,
          equals(importantPatientMessage),
        );
        expect(find.byKey(const Key('chat_read_only_banner')), findsOneWidget);
        expect(
          find.byKey(const Key('chat_switch_to_active_weekly_button')),
          findsOneWidget,
        );

        // 3. User taps ACTIVE CHAT to switch to Week 2 -> preserved text remains in input field
        await tester.tap(
          find.byKey(const Key('chat_switch_to_active_weekly_button')),
        );
        await tester.pumpAndSettle();

        expect(
          find.text('Welcome to Week 2! Ready for your message.'),
          findsOneWidget,
        );
        expect(
          tester
              .widget<TextField>(find.byKey(const Key('chat_input_field')))
              .controller
              ?.text,
          equals(importantPatientMessage),
        );

        // 4. User taps Send in Week 2 -> sends with a NEW idempotencyKey and succeeds
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(sentPostBodies.length, equals(3));
        final firstKey = sentPostBodies[0]['idempotency_key'] as String;
        final retryKey = sentPostBodies[1]['idempotency_key'] as String;
        final week2NewKey = sentPostBodies[2]['idempotency_key'] as String;
        expect(retryKey, equals(firstKey));
        expect(week2NewKey, isNot(equals(firstKey)));
        expect(sentPostBodies[2]['chat_id'], equals(week2ChatId));
        expect(
          find.text('Received your preserved message in Week 2!'),
          findsOneWidget,
        );
      },
    );

    testWidgets(
      '12. [ISSUE-05] Complete 409 conflict handling: athena_chat_in_flight (same_key), athena_chat_idempotency_conflict, and athena_chat_lease_lost',
      (tester) async {
        const cycleId = 'cycle_409_all';
        const weeklyChatId = 'athena_chat_cycle_409_all_week_1';
        int postAttempt = 0;
        final List<String> usedKeys = [];

        final mockClient = MockClient((request) async {
          final path = request.url.path;

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': weeklyChatId,
                'chat_type': 'weekly',
                'thread_title': 'Week 1 Chat',
                'thread_status': 'active',
                'week_number': 1,
                'active_weekly_chat_id': weeklyChatId,
                'threads': [
                  {
                    'chat_id': weeklyChatId,
                    'chat_type': 'weekly',
                    'title': 'Week 1 Chat',
                    'status': 'active',
                    'cycle_id': cycleId,
                    'week_number': 1,
                    'created_at_utc': '2026-11-29T07:00:00Z',
                  },
                ],
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 1),
                'messages': [
                  {
                    'message_id': 'msg_init_409',
                    'sender': 'curator',
                    'text': 'Ready to test all 409 conflicts.',
                    'timestamp': '2026-11-29T07:00:01Z',
                    'chat_id': weeklyChatId,
                    'chat_type': 'weekly',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'POST' &&
              path == '/api/v1/client/chat/athena') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            usedKeys.add(body['idempotency_key'] as String);
            postAttempt += 1;

            if (postAttempt == 1) {
              // 1. athena_chat_in_flight with server's `same_key: true` field
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'athena_chat_in_flight',
                    'message': 'This request is still being processed.',
                    'same_key': true,
                  },
                }),
                409,
                headers: {'content-type': 'application/json'},
              );
            }
            if (postAttempt == 2) {
              // 2. athena_chat_lease_lost -> keeps same idempotencyKey retryable
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'athena_chat_lease_lost',
                    'message': 'Turn lease expired; safe to retry.',
                  },
                }),
                409,
                headers: {'content-type': 'application/json'},
              );
            }
            if (postAttempt == 3) {
              // 3. athena_chat_idempotency_conflict -> discards conflicting key & restores text to input
              return http.Response(
                json.encode({
                  'detail': {
                    'code': 'athena_chat_idempotency_conflict',
                    'message':
                        'Idempotency key already used with a different payload.',
                  },
                }),
                409,
                headers: {'content-type': 'application/json'},
              );
            }
            // 4. Fresh send with new idempotencyKey -> 200 OK
            return http.Response(
              json.encode({
                'reply': 'Successfully delivered after conflict recovery.',
                'cycle_id': cycleId,
                'message_id': 'msg_409_ok',
                'user_message_id': 'msg_user_409_ok',
                'chat_id': weeklyChatId,
                'chat_type': 'weekly',
                'created_at': '2026-11-29T07:05:00Z',
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 2),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_409_all',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        // Attempt 1 -> 409 athena_chat_in_flight (same_key: true)
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Checking conflict handling',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);
        expect(
          find.textContaining('Athena is still processing this message'),
          findsOneWidget,
        );

        // Attempt 2 (tap RETRY) -> 409 athena_chat_lease_lost (same key preserved)
        await tester.tap(find.byKey(const Key('chat_retry_button')));
        await tester.pumpAndSettle();

        expect(usedKeys[1], equals(usedKeys[0]));
        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);

        // Attempt 3 (tap RETRY) -> 409 athena_chat_idempotency_conflict (discards key, restores text)
        await tester.tap(find.byKey(const Key('chat_retry_button')));
        await tester.pumpAndSettle();

        expect(usedKeys[2], equals(usedKeys[0]));
        expect(
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_409_all',
            cycleId: cycleId,
            chatId: weeklyChatId,
          ),
          isNull,
        );
        expect(
          tester
              .widget<TextField>(find.byKey(const Key('chat_input_field')))
              .controller
              ?.text,
          equals('Checking conflict handling'),
        );

        // Attempt 4 (tap Send with restored text) -> uses a brand-new idempotencyKey and succeeds
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(usedKeys.length, equals(4));
        expect(usedKeys[3], isNot(equals(usedKeys[0])));
        expect(
          find.text('Successfully delivered after conflict recovery.'),
          findsOneWidget,
        );
      },
    );

    testWidgets(
      '13. [ISSUE-06 & Cold Restart] Manual thread switch cancels 5s emergency countdown, closeResp.activeWeeklyChatId enables ACTIVE CHAT button, and cold restart restores VaultService without history mixing',
      (tester) async {
        const cycleId = 'cycle_hygiene_cold';
        const week1ChatId = 'athena_chat_cycle_hygiene_cold_week_1';
        const week2ChatId = 'athena_chat_cycle_hygiene_cold_week_2';
        const emergChatId = 'athena_emergency_cycle_hygiene_cold_ep_1';

        final threadsJson = [
          {
            'chat_id': week1ChatId,
            'chat_type': 'weekly',
            'title': 'Week 1 Chat',
            'status': 'archived_read_only',
            'cycle_id': cycleId,
            'week_number': 1,
            'created_at_utc': '2026-11-15T08:00:00Z',
          },
          {
            'chat_id': week2ChatId,
            'chat_type': 'weekly',
            'title': 'Week 2 Chat',
            'status': 'active',
            'cycle_id': cycleId,
            'week_number': 2,
            'created_at_utc': '2026-11-22T08:00:00Z',
          },
          {
            'chat_id': emergChatId,
            'chat_type': 'emergency',
            'title': 'Emergency Chat',
            'status': 'active',
            'cycle_id': cycleId,
            'episode_id': 'ep_1',
            'created_at_utc': '2026-11-25T11:30:00Z',
          },
        ];

        final mockClient = MockClient((request) async {
          final path = request.url.path;
          final query = request.url.queryParameters;

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/threads') {
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'active_weekly_chat_id': week2ChatId,
                'active_emergency_chat_id': emergChatId,
                'weekly_rollover_pending': false,
                'threads': threadsJson,
                'quota_status': _buildQuotaJson(cycleId: cycleId, used: 1),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/quota') {
            return http.Response(
              json.encode(_buildQuotaJson(cycleId: cycleId, used: 1)),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'GET' &&
              path == '/api/v1/client/chat/athena/history') {
            final requestedChatId = query['chat_id'] ?? week2ChatId;
            if (requestedChatId == week1ChatId) {
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'chat_id': week1ChatId,
                  'chat_type': 'weekly',
                  'thread_title': 'Week 1 Chat',
                  'thread_status': 'archived_read_only',
                  'week_number': 1,
                  'active_weekly_chat_id': week2ChatId,
                  'threads': threadsJson,
                  'messages': [
                    {
                      'message_id': 'msg_w1_arch',
                      'sender': 'curator',
                      'text': 'Archived Week 1 message',
                      'timestamp': '2026-11-15T08:01:00Z',
                      'chat_id': week1ChatId,
                      'chat_type': 'weekly',
                    },
                  ],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (requestedChatId == emergChatId) {
              return http.Response(
                json.encode({
                  'cycle_id': cycleId,
                  'chat_id': emergChatId,
                  'chat_type': 'emergency',
                  'thread_title': 'Emergency Chat',
                  'thread_status': 'active',
                  'episode_id': 'ep_1',
                  'active_weekly_chat_id': null,
                  'threads': threadsJson,
                  'messages': [
                    {
                      'message_id': 'msg_em_1',
                      'sender': 'curator',
                      'text': 'Emergency episode active.',
                      'timestamp': '2026-11-25T11:30:05Z',
                      'chat_id': emergChatId,
                      'chat_type': 'emergency',
                      'episode_id': 'ep_1',
                    },
                  ],
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({
                'cycle_id': cycleId,
                'chat_id': week2ChatId,
                'chat_type': 'weekly',
                'thread_title': 'Week 2 Chat',
                'thread_status': 'active',
                'week_number': 2,
                'active_weekly_chat_id': week2ChatId,
                'threads': threadsJson,
                'messages': [
                  {
                    'message_id': 'msg_w2_active',
                    'sender': 'curator',
                    'text': 'Active Week 2 message',
                    'timestamp': '2026-11-22T08:01:00Z',
                    'chat_id': week2ChatId,
                    'chat_type': 'weekly',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'POST' &&
              path == '/api/v1/client/chat/athena') {
            return http.Response(
              json.encode({
                'reply': 'Emergency transition triggered.',
                'cycle_id': cycleId,
                'message_id': 'msg_trig_em',
                'user_message_id': 'msg_user_trig_em',
                'chat_id': week2ChatId,
                'chat_type': 'weekly',
                'created_at': '2026-11-25T11:30:00Z',
                'emergency_detected': true,
                'emergency_transition_required': true,
                'episode_id': 'ep_1',
                'immediate_emergency_guidance': 'Stay calm and rest.',
                'emergency_transition': {
                  'transition_required': true,
                  'target_chat_id': emergChatId,
                  'target_chat_type': 'emergency',
                  'episode_id': 'ep_1',
                  'delay_seconds': 5,
                  'countdown_auto_switch': true,
                  'immediate_emergency_guidance': 'Stay calm and rest.',
                },
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (request.method == 'POST' &&
              path == '/api/v1/client/chat/athena/emergency/close') {
            return http.Response(
              json.encode({
                'status': 'closed',
                'cycle_id': cycleId,
                'episode_id': 'ep_1',
                'episode_status': 'closed',
                'chat_id': emergChatId,
                'chat_type': 'emergency',
                'thread_status': 'archived_read_only',
                'closed_at_utc': '2026-11-25T12:00:00Z',
                'closed_by': 'patient',
                'closing_message_id': 'msg_close_ep_1',
                'closing_warning_message': 'Episode closed safely.',
                'reply': 'Episode closed safely.',
                'active_weekly_chat_id': week2ChatId,
                'active_emergency_chat_id': null,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          return http.Response('Not Found', 404);
        });

        final client = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8000',
          client: mockClient,
        );
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_cold_restart',
        );
        final vault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;
        await vault.markConsiliumPending(cycleId: 'cycle_previous_0');
        vault.syncCuratorChatHistory(
          [
            {
              'sender': 'curator',
              'text': 'Previous Neo Cycle 0 archived message',
              'chat_id': 'athena_chat_cycle_previous_0_week_1',
            },
          ],
          cycleId: 'cycle_previous_0',
          chatId: 'athena_chat_cycle_previous_0_week_1',
          expectedPatientId: 'pat_cold_restart',
        );
        await vault.transitionToNeoCycle(
          cycleId,
          previousCycleId: 'cycle_previous_0',
        );

        await tester.pumpWidget(
          _buildC4AChatHarness(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
            initialChatId: week2ChatId,
            emergencyTransitionTickDuration: const Duration(milliseconds: 100),
          ),
        );
        await tester.pumpAndSettle();

        // Trigger 5s emergency countdown in Week 2
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Severe dizziness and chest pressure',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 20));

        expect(
          find.byKey(const Key('chat_emergency_transition_banner')),
          findsOneWidget,
        );

        // Manually switch to Week 1 during countdown -> cancels timer so it does NOT hijack navigation
        await _switchThreadViaDrawer(tester, week1ChatId);

        expect(
          find.byKey(const Key('chat_emergency_transition_banner')),
          findsNothing,
        );
        // Advance past 5 ticks (600ms) -> must remain on Week 1
        await tester.pump(const Duration(milliseconds: 700));
        expect(find.text('Archived Week 1 message'), findsOneWidget);

        // Switch to Emergency chat and close episode -> closeResp.activeWeeklyChatId enables ACTIVE CHAT button
        await _switchThreadViaDrawer(tester, emergChatId);

        await tester.tap(
          find.byKey(const Key('chat_close_emergency_button')),
        );
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('chat_read_only_banner')), findsOneWidget);
        expect(
          find.byKey(const Key('chat_switch_to_active_weekly_button')),
          findsOneWidget,
        );

        // Seed a pending message tied to week2ChatId before cold restart
        await vault.beginPendingAthenaChatMessage(
          patientId: 'pat_cold_restart',
          text: 'Pending question saved before cold restart',
          idempotencyKey: 'idem_cold_restart_w2',
          cycleId: cycleId,
          chatId: week2ChatId,
        );

        // Simulate Cold Restart: create a brand-new VaultService from the persisted InMemoryVaultStorage
        final coldVault = VaultService(
          storage: vaultStorage,
          authSessionManager: auth,
        );
        await coldVault.initFuture;

        expect(coldVault.consiliumCycleId, equals(cycleId));
        expect(coldVault.athenaChatThreads.length, equals(3));
        expect(
          coldVault.getCuratorChatHistory(chatId: week1ChatId).single['text'],
          equals('Archived Week 1 message'),
        );
        expect(
          coldVault
              .getCuratorChatHistory(chatId: week2ChatId)
              .any((m) => m['text'] == 'Active Week 2 message'),
          isTrue,
        );
        expect(
          coldVault
              .getCuratorChatHistory(chatId: emergChatId)
              .any((m) => m['text'] == 'Episode closed safely.'),
          isTrue,
        );
        // Pending message restored with exact chatId attribution
        final restoredPending = coldVault.getPendingAthenaChatMessageForCycle(
          expectedPatientId: 'pat_cold_restart',
          cycleId: cycleId,
          chatId: week2ChatId,
        );
        expect(restoredPending?.chatId, equals(week2ChatId));
        expect(restoredPending?.idempotencyKey, equals('idem_cold_restart_w2'));
      },
    );
  });
}
