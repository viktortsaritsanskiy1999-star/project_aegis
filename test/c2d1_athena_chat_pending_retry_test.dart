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
  String deviceId = 'dev_c2d1',
  List<String> scopes = const [
    'chat:read',
    'chat:write',
    'cycle:read',
    'vitals:read',
  ],
  String? jti,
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
            'jti': jti ?? 'jti_${DateTime.now().microsecondsSinceEpoch}',
            'exp': DateTime.now()
                    .add(const Duration(hours: 1))
                    .millisecondsSinceEpoch ~/
                1000,
          }),
        ),
      )
      .replaceAll('=', '');
  return '$header.$payload.signature_mock_bytes';
}

AuthSession _buildSession(String patientId, {String deviceId = 'dev_c2d1'}) {
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId, deviceId: deviceId),
    refreshToken: 'ref_$patientId',
    expiresIn: 3600,
    expiresAt: DateTime.now().toUtc().add(const Duration(hours: 1)),
    refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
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
    _buildSession(patientId),
    status: AuthSessionStatus.authenticated,
  );
  return auth;
}

Widget _buildChatApp({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  Widget? home,
}) {
  final time = TimeService();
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
      home: home ??
          CuratorChatScreen(
            apiClient: apiClient,
            authSessionManager: authManager,
            vaultService: vaultService,
            timeService: time,
          ),
    ),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;
  late InMemoryAuthTokenStorage authStorage;

  setUp(() async {
    SharedPreferences.setMockInitialValues({});
    vaultStorage = InMemoryVaultStorage();
    authStorage = InMemoryAuthTokenStorage();
    VaultService.resetWriteQueueForTesting();
  });

  group('C2-D1: Athena Chat Pending Message Persistence & Safe Retry', () {
    // -------------------------------------------------------------------------
    // TEST 1 & 13: Successful send clears pending + Encrypted Vault only (zero SharedPreferences)
    // -------------------------------------------------------------------------
    testWidgets(
      '1 & 13. Successful send persists pending in encrypted Vault before HTTP, clears only after confirmed completion, and writes zero medical text to SharedPreferences',
      (tester) async {
        final sendCompleter = Completer<http.Response>();
        String? capturedKey;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_d1_01',
                'messages': [
                  {
                    'sender': 'curator',
                    'text': 'Welcome back!',
                    'timestamp': '2026-11-19T10:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            capturedKey = body['idempotency_key'] as String?;
            return sendCompleter.future;
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_d1_01',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        const secretMedicalText = 'Sensitive symptom: mild evening dizziness';
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          secretMedicalText,
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pump();

        // While HTTP is in-flight, pending record MUST already be persisted in encrypted Vault
        final pendingInFlight = vault.getPendingAthenaChatMessageForCycle(
          expectedPatientId: 'pat_d1_01',
          cycleId: 'cycle_d1_01',
        );
        expect(pendingInFlight, isNotNull);
        expect(pendingInFlight!.state, equals('sending'));
        expect(pendingInFlight.idempotencyKey, equals(capturedKey));
        expect(pendingInFlight.cycleId, equals('cycle_d1_01'));
        expect(find.byKey(const Key('chat_pending_status_badge')), findsOneWidget);

        // Verify encrypted patient Vault snapshot stores pending metadata WITHOUT duplicating text,
        // and SharedPreferences contains ZERO chat text or pending keys!
        final storageKey =
            VaultStorageService.derivePatientStorageKey('pat_d1_01');
        final rawSnapshot = await vaultStorage.loadPatientVault(storageKey);
        expect(rawSnapshot['pending_athena_chat_message'], isA<Map>());
        final pendingJson =
            rawSnapshot['pending_athena_chat_message'] as Map<String, dynamic>;
        expect(pendingJson['client_message_id'],
            equals(pendingInFlight.clientMessageId));
        expect(pendingJson['idempotency_key'], equals(capturedKey));
        expect(pendingJson.containsKey('text'), isFalse);
        expect(pendingJson.containsKey('message_text'), isFalse);

        final prefs = await SharedPreferences.getInstance();
        expect(prefs.getKeys(), isEmpty);

        // Complete server response
        sendCompleter.complete(
          http.Response(
            json.encode({
              'reply': 'Thank you for sharing. Let us monitor hydration.',
              'emergency_trigger': false,
              'cycle_id': 'cycle_d1_01',
              'message_id': 'msg_srv_01',
              'created_at': '2026-11-19T10:01:00Z',
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await tester.pumpAndSettle();

        // Pending cleared ONLY after confirmed response & persistence
        expect(
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_d1_01',
            cycleId: 'cycle_d1_01',
          ),
          isNull,
        );
        expect(find.byKey(const Key('chat_pending_status_badge')), findsNothing);
        expect(
          find.text('Thank you for sharing. Let us monitor hydration.'),
          findsOneWidget,
        );

        final afterSnapshot = await vaultStorage.loadPatientVault(storageKey);
        expect(afterSnapshot.containsKey('pending_athena_chat_message'), isFalse);
      },
    );

    // -------------------------------------------------------------------------
    // TEST 2, 3, 5 & 12: Timeout with server continuing + Close/Reopen + RETRY same key + Zero Duplicates
    // -------------------------------------------------------------------------
    testWidgets(
      '2, 3, 5 & 12. Timeout marks timeout_uncertain, survives closing & reopening CuratorChatScreen, does NOT guess completion from GET /history text, and RETRY replays exact key with zero duplicates',
      (tester) async {
        int postCalls = 0;
        final sentKeys = <String?>[];
        bool serverCommittedInBackground = false;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            final msgs = <Map<String, dynamic>>[
              {
                'sender': 'curator',
                'text': 'How do you feel today?',
                'timestamp': '2026-11-19T10:00:00Z',
              },
              if (serverCommittedInBackground) ...[
                {
                  'sender': 'user',
                  'text': 'My blood pressure was 128/82 this morning',
                  'timestamp': '2026-11-19T10:01:00Z',
                },
                {
                  'sender': 'curator',
                  'text': 'That reading is mildly elevated but stable.',
                  'timestamp': '2026-11-19T10:01:05Z',
                },
              ],
            ];
            return http.Response(
              json.encode({'cycle_id': 'cycle_d1_02', 'messages': msgs}),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            postCalls++;
            final body = json.decode(request.body) as Map<String, dynamic>;
            sentKeys.add(body['idempotency_key'] as String?);
            if (postCalls == 1) {
              // Simulate client timeout while server actually finishes & commits in background
              serverCommittedInBackground = true;
              throw TimeoutException('Client HTTP timeout after 90s');
            }
            // Retry with exact same key hits server _find_idempotent_turn replay!
            return http.Response(
              json.encode({
                'reply': 'That reading is mildly elevated but stable.',
                'emergency_trigger': false,
                'cycle_id': 'cycle_d1_02',
                'message_id': 'msg_replay_02',
                'created_at': '2026-11-19T10:01:05Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_d1_02',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        // Open CuratorChatScreen via Navigator so we can close & reopen it
        final navKey = GlobalKey<NavigatorState>();
        final time = TimeService();
        final vitals = VitalsMonitorService(time, vault);

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
              Provider<AegisApiClient>.value(value: client),
              ChangeNotifierProvider<TimeService>.value(value: time),
              ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
            ],
            child: MaterialApp(
              navigatorKey: navKey,
              home: const Scaffold(body: Text('Atlas Home')),
            ),
          ),
        );
        await tester.pumpAndSettle();

        navKey.currentState!.push(
          MaterialPageRoute(builder: (_) => const CuratorChatScreen()),
        );
        await tester.pumpAndSettle();

        // Send message -> times out
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'My blood pressure was 128/82 this morning',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(postCalls, equals(1));
        final pendingAfterTimeout = vault.getPendingAthenaChatMessageForCycle(
          expectedPatientId: 'pat_d1_02',
          cycleId: 'cycle_d1_02',
        );
        expect(pendingAfterTimeout, isNotNull);
        expect(pendingAfterTimeout!.state, equals('timeout_uncertain'));
        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);
        expect(find.byKey(const Key('chat_pending_status_badge')), findsOneWidget);
        expect(
          find.textContaining('Pending delivery (timed out)'),
          findsOneWidget,
        );

        // Close CuratorChatScreen completely (dispose widget State)
        navKey.currentState!.pop();
        await tester.pumpAndSettle();
        expect(find.text('Atlas Home'), findsOneWidget);

        // Reopen brand-new CuratorChatScreen
        navKey.currentState!.push(
          MaterialPageRoute(builder: (_) => const CuratorChatScreen()),
        );
        await tester.pumpAndSettle();

        // Must NOT auto-send blindly on reopen AND must NOT assume completion from similar text in GET /history!
        expect(postCalls, equals(1));
        final restoredPending = vault.getPendingAthenaChatMessageForCycle(
          expectedPatientId: 'pat_d1_02',
          cycleId: 'cycle_d1_02',
        );
        expect(restoredPending, isNotNull);
        expect(
          restoredPending!.idempotencyKey,
          equals(pendingAfterTimeout.idempotencyKey),
        );
        expect(
          restoredPending.clientMessageId,
          equals(pendingAfterTimeout.clientMessageId),
        );
        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);

        // Tap RETRY -> sends EXACT same idempotency_key -> server replays -> deduplicates cleanly!
        await tester.tap(find.byKey(const Key('chat_retry_button')));
        await tester.pumpAndSettle();

        expect(postCalls, equals(2));
        expect(sentKeys.length, equals(2));
        expect(sentKeys[0], equals(sentKeys[1]));
        expect(
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_d1_02',
            cycleId: 'cycle_d1_02',
          ),
          isNull,
        );

        // Zero duplicates in UI AND zero duplicates in Vault history!
        expect(
          find.text('My blood pressure was 128/82 this morning'),
          findsOneWidget,
        );
        expect(
          find.text('That reading is mildly elevated but stable.'),
          findsOneWidget,
        );
        final finalHistory = vault.getCuratorChatHistory();
        expect(
          finalHistory
              .where(
                (m) =>
                    m['sender'] == 'user' &&
                    m['text'] == 'My blood pressure was 128/82 this morning',
              )
              .length,
          equals(1),
        );
        expect(
          finalHistory
              .where(
                (m) =>
                    m['sender'] == 'curator' &&
                    m['text'] == 'That reading is mildly elevated but stable.',
              )
              .length,
          equals(1),
        );
      },
    );

    // -------------------------------------------------------------------------
    // TEST 4: Full App Restart restores encrypted pending message & safe RETRY
    // -------------------------------------------------------------------------
    testWidgets(
      '4. Full app restart restores pending message from encrypted Vault with exact idempotencyKey and completes safely on RETRY',
      (tester) async {
        int postCalls = 0;
        final sentKeys = <String?>[];
        final sentTexts = <String?>[];

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_d1_restart',
                'messages': [
                  {
                    'sender': 'curator',
                    'text': 'Good morning!',
                    'timestamp': '2026-11-19T08:00:00Z',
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
            final body = json.decode(request.body) as Map<String, dynamic>;
            sentKeys.add(body['idempotency_key'] as String?);
            sentTexts.add(body['message'] as String?);
            if (postCalls == 1) {
              throw TimeoutException('App killed / timeout during first send');
            }
            return http.Response(
              json.encode({
                'reply': 'Recovered cleanly after app restart!',
                'emergency_trigger': false,
                'cycle_id': 'cycle_d1_restart',
                'message_id': 'msg_after_restart',
                'created_at': '2026-11-19T08:05:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client1 =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth1 = _buildAuthManager(
          apiClient: client1,
          storage: authStorage,
          patientId: 'pat_restart',
        );
        final vault1 =
            VaultService(storage: vaultStorage, authSessionManager: auth1);
        await vault1.initFuture;

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client1,
            authManager: auth1,
            vaultService: vault1,
          ),
        );
        await tester.pumpAndSettle();

        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Slept 7.5 hours with low stress',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(postCalls, equals(1));
        final firstPending = vault1.getPendingAthenaChatMessageForCycle(
          expectedPatientId: 'pat_restart',
          cycleId: 'cycle_d1_restart',
        );
        expect(firstPending, isNotNull);
        await vault1.flushPendingWrites(patientId: 'pat_restart');

        // Unmount app & dispose old instances (simulating cold process restart)
        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pumpAndSettle();
        vault1.dispose();
        auth1.dispose();

        final client2 =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth2 = _buildAuthManager(
          apiClient: client2,
          storage: authStorage,
          patientId: 'pat_restart',
        );
        final restartedVault =
            VaultService(storage: vaultStorage, authSessionManager: auth2);
        await restartedVault.initFuture;

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client2,
            authManager: auth2,
            vaultService: restartedVault,
          ),
        );
        await tester.pumpAndSettle();

        // No automatic blind POST on restart
        expect(postCalls, equals(1));
        expect(find.text('Slept 7.5 hours with low stress'), findsOneWidget);
        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);
        expect(find.byKey(const Key('chat_pending_status_badge')), findsOneWidget);

        // Tap RETRY -> uses exact persisted idempotencyKey and original text
        await tester.tap(find.byKey(const Key('chat_retry_button')));
        await tester.pumpAndSettle();

        expect(postCalls, equals(2));
        expect(sentKeys[0], equals(sentKeys[1]));
        expect(sentTexts, equals([
          'Slept 7.5 hours with low stress',
          'Slept 7.5 hours with low stress',
        ]));
        expect(
          find.text('Recovered cleanly after app restart!'),
          findsOneWidget,
        );
        expect(find.text('Slept 7.5 hours with low stress'), findsOneWidget);
        expect(
          restartedVault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_restart',
            cycleId: 'cycle_d1_restart',
          ),
          isNull,
        );
      },
    );

    // -------------------------------------------------------------------------
    // TEST 6: 10 rapid taps on RETRY produce strictly 1 HTTP turn
    // -------------------------------------------------------------------------
    testWidgets(
      '6. Ten rapid taps on RETRY execute strictly 1 HTTP POST with original idempotency_key',
      (tester) async {
        int postCalls = 0;
        final retryCompleter = Completer<http.Response>();
        final sentKeys = <String?>[];

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_rapid_retry',
                'messages': [
                  {
                    'sender': 'curator',
                    'text': 'Hello!',
                    'timestamp': '2026-11-19T10:00:00Z',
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
            final body = json.decode(request.body) as Map<String, dynamic>;
            sentKeys.add(body['idempotency_key'] as String?);
            if (postCalls == 1) {
              throw const SocketException('Temporary drop');
            }
            return retryCompleter.future;
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_rapid_retry',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Pulse is 72 bpm',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(postCalls, equals(1));
        final retryBtn = find.byKey(const Key('chat_retry_button'));
        expect(retryBtn, findsOneWidget);

        // Tap RETRY 10 times rapidly before server responds
        for (int i = 0; i < 10; i++) {
          await tester.tap(retryBtn, warnIfMissed: false);
        }
        await tester.pump();

        // Strictly 1 retry HTTP POST dispatched (total = 2: 1 initial + 1 retry)
        expect(postCalls, equals(2));
        expect(sentKeys[0], equals(sentKeys[1]));

        retryCompleter.complete(
          http.Response(
            json.encode({
              'reply': 'Great resting heart rate!',
              'emergency_trigger': false,
              'cycle_id': 'cycle_rapid_retry',
              'message_id': 'msg_rapid_ok',
              'created_at': '2026-11-19T10:02:00Z',
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await tester.pumpAndSettle();

        expect(postCalls, equals(2));
        expect(find.text('Pulse is 72 bpm'), findsOneWidget);
        expect(find.text('Great resting heart rate!'), findsOneWidget);
      },
    );

    // -------------------------------------------------------------------------
    // TEST 7: Two intentionally identical user messages get independent keys & IDs
    // -------------------------------------------------------------------------
    testWidgets(
      '7. Two intentionally sent identical user messages receive independent clientMessageIds and distinct idempotencyKeys',
      (tester) async {
        final sentKeys = <String>[];
        int turn = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_identical',
                'messages': [
                  {
                    'sender': 'curator',
                    'text': 'Did you take your walk today?',
                    'timestamp': '2026-11-19T10:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            turn++;
            final body = json.decode(request.body) as Map<String, dynamic>;
            sentKeys.add(body['idempotency_key'] as String);
            return http.Response(
              json.encode({
                'reply': 'Reply #$turn received.',
                'emergency_trigger': false,
                'cycle_id': 'cycle_identical',
                'message_id': 'msg_ident_$turn',
                'created_at': '2026-11-19T10:0$turn:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_identical',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        // First intentional "Yes"
        await tester.enterText(find.byKey(const Key('chat_input_field')), 'Yes');
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        // Second intentional "Yes"
        await tester.enterText(find.byKey(const Key('chat_input_field')), 'Yes');
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(sentKeys.length, equals(2));
        expect(sentKeys[0], isNot(equals(sentKeys[1])));
        expect(AthenaChatRequest.isValidUuidV4(sentKeys[0]), isTrue);
        expect(AthenaChatRequest.isValidUuidV4(sentKeys[1]), isTrue);

        final userMessages = vault
            .getCuratorChatHistory()
            .where((m) => m['sender'] == 'user' && m['text'] == 'Yes')
            .toList();
        expect(userMessages.length, equals(2));
        expect(
          userMessages[0]['client_message_id'],
          isNot(equals(userMessages[1]['client_message_id'])),
        );
      },
    );

    // -------------------------------------------------------------------------
    // TEST 8: Patient A -> logout -> Patient B -> Patient A + late response fencing
    // -------------------------------------------------------------------------
    testWidgets(
      '8. Patient A -> logout -> Patient B -> re-login Patient A isolates pending messages completely and discards late responses after switch',
      (tester) async {
        final lateCompleter = Completer<http.Response>();
        int patAPostCount = 0;
        final patAKeys = <String?>[];
        int patBPostCount = 0;

        late AuthSessionManager authRef;

        final mockClient = MockClient((request) async {
          final activePat = authRef.confirmedAttributionPatientId;
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': activePat == 'pat_A' ? 'cycle_A1' : 'cycle_B1',
                'messages': [
                  {
                    'sender': 'curator',
                    'text': activePat == 'pat_A'
                        ? 'Hello Patient A'
                        : 'Hello Patient B',
                    'timestamp': '2026-11-19T10:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            if (activePat == 'pat_B') {
              patBPostCount++;
              return http.Response('{}', 500);
            }
            patAPostCount++;
            patAKeys.add(body['idempotency_key'] as String?);
            if (patAPostCount == 1) {
              // Hold in-flight to test late completion after switching to Patient B
              return lateCompleter.future;
            }
            return http.Response(
              json.encode({
                'reply': 'Patient A confirmed reply!',
                'emergency_trigger': false,
                'cycle_id': 'cycle_A1',
                'message_id': 'msg_patA_ok',
                'created_at': '2026-11-19T10:05:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_A',
        );
        authRef = auth;
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        // Patient A sends a confidential message (request held in-flight)
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Patient A private symptom',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pump();

        expect(patAPostCount, equals(1));
        final patAKey1 = patAKeys.first;
        expect(patAKey1, isNotNull);

        // Logout Patient A -> Login Patient B
        auth.setSessionForTesting(null, status: AuthSessionStatus.unauthenticated);
        await vault.setActivePatientId(null);
        auth.setSessionForTesting(
          _buildSession('pat_B'),
          status: AuthSessionStatus.authenticated,
        );
        await vault.setActivePatientId('pat_B');
        await tester.pumpAndSettle();

        // Late HTTP response from Patient A completes while Patient B is active -> MUST be discarded!
        lateCompleter.complete(
          http.Response(
            json.encode({
              'reply': 'Confidential Patient A reply',
              'emergency_trigger': false,
              'cycle_id': 'cycle_A1',
              'message_id': 'msg_leak_check',
              'created_at': '2026-11-19T10:02:00Z',
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await tester.pumpAndSettle();

        // Patient B MUST see ZERO traces of Patient A's message, reply, or pending retry!
        expect(patBPostCount, equals(0));
        expect(find.text('Hello Patient B'), findsOneWidget);
        expect(find.text('Patient A private symptom'), findsNothing);
        expect(find.text('Confidential Patient A reply'), findsNothing);
        expect(find.byKey(const Key('chat_retry_button')), findsNothing);
        expect(vault.pendingAthenaChatMessage, isNull);

        // Re-login Patient A -> encrypted Vault reloads Patient A's pending message intact!
        auth.setSessionForTesting(
          _buildSession('pat_A'),
          status: AuthSessionStatus.authenticated,
        );
        await vault.setActivePatientId('pat_A');
        await tester.pumpAndSettle();

        expect(find.text('Patient A private symptom'), findsOneWidget);
        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);
        final reloadedPending = vault.getPendingAthenaChatMessageForCycle(
          expectedPatientId: 'pat_A',
          cycleId: 'cycle_A1',
        );
        expect(reloadedPending, isNotNull);
        expect(reloadedPending!.idempotencyKey, equals(patAKey1));

        // Patient A taps RETRY -> sends exact original key and completes cleanly
        await tester.tap(find.byKey(const Key('chat_retry_button')));
        await tester.pumpAndSettle();

        expect(patAPostCount, equals(2));
        expect(patAKeys[0], equals(patAKeys[1]));
        expect(find.text('Patient A confirmed reply!'), findsOneWidget);
      },
    );

    // -------------------------------------------------------------------------
    // TEST 9: Cycle 1 vs Neo Cycle 2 isolation
    // -------------------------------------------------------------------------
    testWidgets(
      '9. Pending message from Cycle 1 is NEVER transferred or retried in Neo Cycle 2, while Cycle 1 history remains archived',
      (tester) async {
        int postCalls = 0;
        bool inNeoCycle2 = false;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': inNeoCycle2 ? 'cycle_neo_2' : 'cycle_1',
                'messages': [
                  {
                    'sender': 'curator',
                    'text': inNeoCycle2
                        ? 'Welcome to Cycle 2 reassessment!'
                        : 'Cycle 1 greeting',
                    'timestamp': '2026-11-19T10:00:00Z',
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
            throw TimeoutException('Cycle 1 message timed out');
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_cycle_iso',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        // Cycle 1: user sends message -> times out -> persisted as pending for cycle_1
        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Old Cycle 1 question',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        expect(postCalls, equals(1));
        expect(
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_cycle_iso',
            cycleId: 'cycle_1',
          ),
          isNotNull,
        );

        // Transition Vault to Neo Cycle 2 (archives Cycle 1 chat, sets cycle_neo_2)
        inNeoCycle2 = true;
        await vault.prepareForNeoReassessment(
          newCycleId: 'cycle_neo_2',
          previousCycleId: 'cycle_1',
          expectedPatientId: 'pat_cycle_iso',
        );

        // Archived Cycle 1 history is preserved (NOT erased!)
        expect(
          vault.archivedChatHistoryByCycle['cycle_1']?.any(
            (m) => m['text'] == 'Old Cycle 1 question',
          ),
          isTrue,
        );
        // Active pending getter for Cycle 2 MUST return null!
        expect(
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: 'pat_cycle_iso',
            cycleId: 'cycle_neo_2',
          ),
          isNull,
        );

        // Open CuratorChatScreen in Cycle 2 -> NO Cycle 1 pending message or RETRY shown!
        await tester.pumpWidget(const SizedBox.shrink());
        await tester.pumpAndSettle();
        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        expect(postCalls, equals(1)); // Zero automatic retry into Cycle 2
        expect(find.text('Welcome to Cycle 2 reassessment!'), findsOneWidget);
        expect(find.text('Old Cycle 1 question'), findsNothing);
        expect(find.byKey(const Key('chat_retry_button')), findsNothing);
      },
    );

    // -------------------------------------------------------------------------
    // TEST 10: Token refresh (401 during RETRY + proactive refresh for same patient)
    // -------------------------------------------------------------------------
    testWidgets(
      '10. Token refresh for the same patient preserves pending state and exact idempotency_key across 401 refresh retry',
      (tester) async {
        int postCalls = 0;
        int refreshCalls = 0;
        final sentKeys = <String?>[];

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_refresh',
                'messages': [
                  {
                    'sender': 'curator',
                    'text': 'Ready to chat',
                    'timestamp': '2026-11-19T10:00:00Z',
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/auth/refresh') {
            refreshCalls++;
            final now = DateTime.now().toUtc();
            return http.Response(
              json.encode({
                'access_token': _buildTestJwt(
                  patientId: 'pat_refresh',
                  jti: 'jti_refreshed_$refreshCalls',
                ),
                'token_type': 'bearer',
                'expires_in': 3600,
                'expires_at': now.add(const Duration(hours: 1)).toIso8601String(),
                'refresh_token': 'ref_new_$refreshCalls',
                'refresh_expires_at':
                    now.add(const Duration(days: 30)).toIso8601String(),
                'patient_id': 'pat_refresh',
                'device_id': 'dev_c2d1',
                'scope': 'chat:read chat:write cycle:read vitals:read',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            postCalls++;
            final body = json.decode(request.body) as Map<String, dynamic>;
            sentKeys.add(body['idempotency_key'] as String?);
            if (postCalls == 1) {
              throw TimeoutException('Initial send timed out');
            }
            if (postCalls == 2) {
              return http.Response(
                json.encode({'detail': 'Access token expired'}),
                401,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({
                'reply': 'Delivered cleanly after token refresh!',
                'emergency_trigger': false,
                'cycle_id': 'cycle_refresh',
                'message_id': 'msg_refresh_ok',
                'created_at': '2026-11-19T10:05:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_refresh',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        await tester.enterText(
          find.byKey(const Key('chat_input_field')),
          'Check after token refresh',
        );
        await tester.tap(find.byKey(const Key('chat_send_button')));
        await tester.pumpAndSettle();

        // Proactive token refresh for the SAME patient must NOT clear pending state
        auth.setSessionForTesting(
          _buildSession('pat_refresh'),
          status: AuthSessionStatus.authenticated,
        );
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);

        // Tap RETRY -> hits 401 -> automatic refresh -> retries with EXACT same idempotency_key!
        await tester.tap(find.byKey(const Key('chat_retry_button')));
        await tester.pumpAndSettle();

        expect(refreshCalls, equals(1));
        expect(postCalls, equals(3));
        expect(sentKeys[0], equals(sentKeys[1]));
        expect(sentKeys[1], equals(sentKeys[2]));
        expect(
          find.text('Delivered cleanly after token refresh!'),
          findsOneWidget,
        );
        expect(vault.pendingAthenaChatMessage, isNull);
      },
    );

    // -------------------------------------------------------------------------
    // TEST 11: Uncertain state when backend is completely unreachable on reopen
    // -------------------------------------------------------------------------
    testWidgets(
      '11. When backend is unreachable on reopen, uncertain pending state and RETRY remain preserved with zero automatic POSTs',
      (tester) async {
        int postCalls = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/chat/athena/history') {
            throw const SocketException('Backend unreachable');
          }
          if (request.url.path == '/api/v1/client/chat/athena' &&
              request.method == 'POST') {
            postCalls++;
            throw TimeoutException('Timed out');
          }
          return http.Response('Not Found', 404);
        });

        final client =
            AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final auth = _buildAuthManager(
          apiClient: client,
          storage: authStorage,
          patientId: 'pat_offline_pending',
        );
        final vault =
            VaultService(storage: vaultStorage, authSessionManager: auth);
        await vault.initFuture;

        // Pre-seed an existing pending message from an earlier timeout
        vault.saveCuratorChatMessage({
          'sender': 'curator',
          'text': 'Earlier cached greeting',
        });
        final pending = await vault.beginPendingAthenaChatMessage(
          patientId: 'pat_offline_pending',
          cycleId: 'cycle_off_1',
          text: 'Pending while backend offline',
        );
        await vault.updatePendingAthenaChatMessageState(
          clientMessageId: pending!.clientMessageId,
          expectedPatientId: 'pat_offline_pending',
          state: 'timeout_uncertain',
          lastError: 'Timed out; server status uncertain.',
        );

        await tester.pumpWidget(
          _buildChatApp(
            apiClient: client,
            authManager: auth,
            vaultService: vault,
          ),
        );
        await tester.pumpAndSettle();

        // Must NOT auto-send blindly when backend status is unknown/unreachable!
        expect(postCalls, equals(0));
        expect(find.text('Earlier cached greeting'), findsOneWidget);
        expect(find.text('Pending while backend offline'), findsOneWidget);
        expect(find.byKey(const Key('chat_pending_status_badge')), findsOneWidget);
        expect(find.byKey(const Key('chat_retry_button')), findsOneWidget);
        expect(
          vault
              .getPendingAthenaChatMessageForCycle(
                expectedPatientId: 'pat_offline_pending',
                cycleId: 'cycle_off_1',
              )
              ?.idempotencyKey,
          equals(pending.idempotencyKey),
        );
      },
    );
  });
}
