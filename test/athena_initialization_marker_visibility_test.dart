// ignore_for_file: depend_on_referenced_packages
import 'dart:convert';

import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

String _buildTestJwt({required String patientId, required String deviceId}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(utf8.encode(json.encode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': deviceId,
        'did': deviceId,
        'scope': 'cycle:read chat:read chat:write reports:read vitals:read',
        'type': 'access',
        'jti': 'jti_${patientId}_init_marker',
        'exp': DateTime.now()
                .add(const Duration(hours: 2))
                .millisecondsSinceEpoch ~/
            1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

AuthSession _buildTestSession({
  required String patientId,
  required String deviceId,
}) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId, deviceId: deviceId),
    expiresIn: 3600,
    expiresAt: now.add(const Duration(hours: 2)),
    refreshToken: 'ref_$patientId',
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope: 'cycle:read chat:read chat:write reports:read vitals:read',
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;

  setUp(() {
    SharedPreferences.resetStatic();
    SharedPreferences.setMockInitialValues({});
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
    CuratorChatScreen.resetInFlightInitialGreetingsForTesting();
    vaultStorage = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(vaultStorage);
  });

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
    CuratorChatScreen.resetInFlightInitialGreetingsForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('CuratorChatScreen.isTechnicalInitializationMarker', () {
    test('detects synthetic server initialization markers strictly for user sender', () {
      expect(
        CuratorChatScreen.isTechnicalInitializationMarker({
          'sender': 'user',
          'text': '[Initialization]: First introduction',
        }),
        isTrue,
      );
      expect(
        CuratorChatScreen.isTechnicalInitializationMarker({
          'sender': 'user',
          'text': '[Initialization]: Neo reassessment introduction',
        }),
        isTrue,
      );
      expect(
        CuratorChatScreen.isTechnicalInitializationMarker({
          'sender': 'user',
          'text': '  [Initialization]: Custom bootstrap marker',
        }),
        isTrue,
      );
    });

    test('never hides curator messages or genuine user messages', () {
      expect(
        CuratorChatScreen.isTechnicalInitializationMarker({
          'sender': 'curator',
          'text': '[Initialization]: First introduction',
        }),
        isFalse,
      );
      expect(
        CuratorChatScreen.isTechnicalInitializationMarker({
          'sender': 'user',
          'text': 'My blood test Initialization summary looks normal.',
        }),
        isFalse,
      );
      expect(
        CuratorChatScreen.isTechnicalInitializationMarker({
          'sender': 'user',
          'text': 'Feeling rested after 8 hours of sleep.',
        }),
        isFalse,
      );
    });
  });

  testWidgets(
    'Phase 3: CuratorChatScreen hides [Initialization]: technical markers while preserving Vault history and visible bubbles',
    (WidgetTester tester) async {
      const patientId = 'pat_init_marker_ui';
      const deviceId = 'dev_init_marker_ui';
      const cycleId = 'cyc_init_marker_ui';
      const chatId = 'chat_${cycleId}_w1';

      final tokenStorage = InMemoryAuthTokenStorage();
      await tokenStorage.saveSession(
        _buildTestSession(patientId: patientId, deviceId: deviceId),
      );

      final serverMessages = [
        {
          'message_id': 'msg_u_init_1',
          'sender': 'user',
          'text': '[Initialization]: First introduction',
          'timestamp': '2026-11-20T08:00:00Z',
          'chat_id': chatId,
        },
        {
          'message_id': 'msg_c_greet_1',
          'sender': 'curator',
          'text': 'Добро пожаловать! Я Афина, ваш персональный куратор.',
          'timestamp': '2026-11-20T08:00:01Z',
          'chat_id': chatId,
        },
        {
          'message_id': 'msg_u_real_1',
          'sender': 'user',
          'text': 'Здравствуйте! Сегодня спал 7.5 часов, чувствую себя бодро.',
          'timestamp': '2026-11-20T08:05:00Z',
          'chat_id': chatId,
        },
        {
          'message_id': 'msg_u_init_neo',
          'sender': 'user',
          'text': '[Initialization]: Neo reassessment introduction',
          'timestamp': '2026-11-20T09:00:00Z',
          'chat_id': chatId,
        },
        {
          'message_id': 'msg_c_greet_neo',
          'sender': 'curator',
          'text': 'С возвращением в новый цикл наблюдения NEO!',
          'timestamp': '2026-11-20T09:00:01Z',
          'chat_id': chatId,
        },
      ];

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8080',
        client: MockClient((http.Request req) async {
          final path = req.url.path;
          if (path == '/api/v1/client/chat/athena/threads') {
            return http.Response(
              jsonEncode({
                'cycle_id': cycleId,
                'active_weekly_chat_id': chatId,
                'threads': [
                  {
                    'chat_id': chatId,
                    'cycle_id': cycleId,
                    'chat_type': 'weekly',
                    'status': 'active',
                    'week_number': 1,
                    'title': 'Week 1',
                    'created_at_utc': '2026-11-20T08:00:00Z',
                    'updated_at_utc': '2026-11-20T09:00:01Z',
                    'message_count': serverMessages.length,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              jsonEncode({
                'cycle_id': cycleId,
                'chat_id': chatId,
                'chat_type': 'weekly',
                'thread_status': 'active',
                'messages': serverMessages,
              }),
              200,
              headers: {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (path == '/api/v1/client/cascade/status') {
            return http.Response(
              jsonEncode({
                'cycle_id': cycleId,
                'is_primary_consilium_completed': true,
                'has_active_primary': true,
                'status': 'active',
              }),
              200,
              headers: {'content-type': 'application/json; charset=utf-8'},
            );
          }
          return http.Response('{}', 200);
        }),
      );

      final authManager = AuthSessionManager(
        apiClient: apiClient,
        storage: tokenStorage,
      );
      await authManager.initialize();

      final vault = VaultService();
      vault.bindAuthSessionManager(authManager);
      await vault.initFuture;
      await vault.setActivePatientId(patientId);

      final timeService = TimeService();

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
            Provider<AegisApiClient>.value(value: apiClient),
          ],
          child: MaterialApp(
            home: CuratorChatScreen(
              apiClient: apiClient,
              authSessionManager: authManager,
              vaultService: vault,
              timeService: timeService,
            ),
          ),
        ),
      );

      await tester.pumpAndSettle();

      // Technical [Initialization]: markers MUST NOT appear in visible UI bubbles
      expect(find.text('[Initialization]: First introduction'), findsNothing);
      expect(
        find.text('[Initialization]: Neo reassessment introduction'),
        findsNothing,
      );

      // Genuine curator greetings and patient reply MUST render normally
      expect(
        find.text('Добро пожаловать! Я Афина, ваш персональный куратор.'),
        findsOneWidget,
      );
      expect(
        find.text('Здравствуйте! Сегодня спал 7.5 часов, чувствую себя бодро.'),
        findsOneWidget,
      );
      expect(
        find.text('С возвращением в новый цикл наблюдения NEO!'),
        findsOneWidget,
      );

      // Underlying persisted Vault history stays intact (deterministic IDs untouched)
      final persisted = vault.getCuratorChatHistory(chatId: chatId);
      expect(persisted.length, equals(5));
      expect(persisted.first['text'], equals('[Initialization]: First introduction'));
      expect(persisted.first['message_id'], equals('msg_u_init_1'));
    },
  );
}
