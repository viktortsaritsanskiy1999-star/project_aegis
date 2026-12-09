import 'dart:convert';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/notifications/user_notification_coordinator.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/wellness_read_state_store.dart';

class _FakePlatformClient implements UserNotificationPlatformClient {
  String? fakeFcmToken = 'fcm_fake_device_token_0123456789abcdef';
  final List<Map<String, dynamic>> markedSeenCalls = [];
  final List<Map<String, dynamic>> hydratedSeenCalls = [];
  final List<Map<String, dynamic>> markedWellnessCalls = [];
  final List<Map<String, dynamic>> hydratedWellnessCalls = [];
  final List<Map<String, String?>> activeChatCalls = [];
  int syncPendingCalls = 0;
  int clearCalls = 0;
  String? pendingColdStartJson;
  void Function(String payloadJson)? _handler;

  void simulateWarmStartLink(Map<String, dynamic> payload) {
    _handler?.call(json.encode(payload));
  }

  @override
  Future<void> cancelNotificationById(String notificationId) async {}

  @override
  Future<void> clearForPatientSwitchOrLogout() async {
    clearCalls++;
  }

  @override
  Future<String?> consumePendingUserNotificationLink() async {
    final p = pendingColdStartJson;
    pendingColdStartJson = null;
    return p;
  }

  @override
  Future<String?> getFcmToken() async => fakeFcmToken;

  @override
  Future<void> hydrateReadWellnessReports({
    required String patientId,
    required String cycleId,
    required List<String> reportIds,
  }) async {
    hydratedWellnessCalls.add({
      'patientId': patientId,
      'cycleId': cycleId,
      'reportIds': reportIds,
    });
  }

  @override
  Future<void> hydrateSeenCuratorMessages({
    required String patientId,
    required String cycleId,
    required List<String> messageIds,
  }) async {
    hydratedSeenCalls.add({
      'patientId': patientId,
      'cycleId': cycleId,
      'messageIds': messageIds,
    });
  }

  @override
  Future<int> markCuratorMessagesSeen({
    required String patientId,
    required String cycleId,
    required List<String> messageIds,
  }) async {
    markedSeenCalls.add({
      'patientId': patientId,
      'cycleId': cycleId,
      'messageIds': messageIds,
    });
    return messageIds.length;
  }

  @override
  Future<int> markWellnessReportRead({
    required String patientId,
    required String cycleId,
    required String reportId,
    int? calendarWeek,
    int? calendarDay,
  }) async {
    markedWellnessCalls.add({
      'patientId': patientId,
      'cycleId': cycleId,
      'reportId': reportId,
      'calendarWeek': calendarWeek,
      'calendarDay': calendarDay,
    });
    return 1;
  }

  @override
  Future<void> setActiveAthenaChat({
    required String? patientId,
    required String? cycleId,
    required String? chatId,
  }) async {
    activeChatCalls.add({
      'patientId': patientId,
      'cycleId': cycleId,
      'chatId': chatId,
    });
  }

  @override
  void setIncomingLinkHandler(void Function(String payloadJson)? handler) {
    _handler = handler;
  }

  @override
  Future<void> syncPendingNotifications() async {
    syncPendingCalls++;
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues({});
  });

  group('NOTIF-01 — UserNotificationCoordinator & Existing Read-State Reuse', () {
    test('registers FCM token, cancels simultaneous read Athena messages, and routes all 3 deep links', () async {
      final List<String> apiRequests = [];
      final mockHttp = MockClient((req) async {
        apiRequests.add('${req.method} ${req.url.path}');
        if (req.method == 'POST' && req.url.path.endsWith('/notifications/device-token')) {
          return http.Response(
            json.encode({
              'registered': true,
              'device_id': 'dev_test',
              'platform': 'android',
              'updated_at_utc': '2026-12-09T12:00:00Z',
            }),
            200,
          );
        }
        if (req.method == 'DELETE' && req.url.path.endsWith('/notifications/device-token')) {
          return http.Response(
            json.encode({'unregistered': true, 'device_id': 'dev_test'}),
            200,
          );
        }
        return http.Response('{}', 200);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8080',
        client: mockHttp,
      );
      final String testJwt = [
        base64Url.encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'}))).replaceAll('=', ''),
        base64Url.encode(utf8.encode(json.encode({
          'sub': 'dev_test',
          'patient_id': 'pat_notif_1',
          'exp': DateTime.now().toUtc().add(const Duration(hours: 1)).millisecondsSinceEpoch ~/ 1000,
        }))).replaceAll('=', ''),
        'testsignature0001',
      ].join('.');
      final tokenStorage = InMemoryAuthTokenStorage();
      await tokenStorage.saveSession(
        AuthSession(
          deviceId: 'dev_test',
          patientId: 'pat_notif_1',
          accessToken: testJwt,
          expiresIn: 3600,
          expiresAt: DateTime.now().toUtc().add(const Duration(hours: 1)),
          refreshToken: 'refresh_valid_001',
          refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
          scope: 'reports:read vitals:write',
        ),
      );
      final auth = AuthSessionManager(
        apiClient: apiClient,
        storage: tokenStorage,
      );
      await auth.initialize();

      final vault = VaultService(storage: InMemoryVaultStorage());
      await vault.setActivePatientId('pat_notif_1');
      final platform = _FakePlatformClient();

      final coord = UserNotificationCoordinator(
        apiClient: apiClient,
        authSessionManager: auth,
        vaultService: vault,
        platformClient: platform,
      );

      // Allow async initial registration
      await Future<void>.delayed(const Duration(milliseconds: 50));
      expect(apiRequests, contains('POST /api/v1/client/notifications/device-token'));

      // Simultaneous read of 2 Athena messages via existing VaultService.markCuratorMessagesSeen
      // MUST notify platform to cancel BOTH corresponding notifications
      await vault.markCuratorMessagesSeen(
        cycleId: 'cyc_notif_1',
        messageIds: const ['msg_a1', 'msg_a2'],
        expectedPatientId: 'pat_notif_1',
      );
      await Future<void>.delayed(const Duration(milliseconds: 20));
      expect(platform.markedSeenCalls.length, equals(1));
      expect(platform.markedSeenCalls.first['patientId'], equals('pat_notif_1'));
      expect(platform.markedSeenCalls.first['cycleId'], equals('cyc_notif_1'));
      expect(platform.markedSeenCalls.first['messageIds'], equals(['msg_a1', 'msg_a2']));

      // Existing VaultService.isCuratorMessageSeen & getSeenCuratorMessageIds remain authoritative
      expect(vault.isCuratorMessageSeen('cyc_notif_1', 'msg_a1'), isTrue);
      expect(vault.isCuratorMessageSeen('cyc_notif_1', 'msg_a2'), isTrue);
      expect(vault.getSeenCuratorMessageIds('cyc_notif_1'), containsAll(['msg_a1', 'msg_a2']));

      // Marking Wellness Daily report read cancels ONLY that Wellness notification
      final readStore = WellnessReadStateStore();
      await readStore.markReportRead(
        patientId: 'pat_notif_1',
        cycleId: 'cyc_notif_1',
        calendarWeek: 1,
        calendarDay: 2,
        reportId: 'rep_uwell_1',
      );
      await coord.onWellnessReportMarkedRead(
        patientId: 'pat_notif_1',
        cycleId: 'cyc_notif_1',
        reportId: 'rep_uwell_1',
        calendarWeek: 1,
        calendarDay: 2,
      );
      expect(platform.markedWellnessCalls.length, equals(1));
      expect(platform.markedWellnessCalls.first['reportId'], equals('rep_uwell_1'));

      // Warm-start deep links for all 3 approved types parse and route cleanly
      final receivedLinks = <UserNotificationNavigationRequest>[];
      coord.onOpenUserNotificationLink = receivedLinks.add;

      platform.simulateWarmStartLink({
        'notification_type': 'athena_message',
        'notification_id': 'ntf_1',
        'cycle_id': 'cyc_notif_1',
        'chat_id': 'chat_cyc_notif_1_w1',
        'message_id': 'msg_a3',
      });
      platform.simulateWarmStartLink({
        'notification_type': 'wellness_daily',
        'notification_id': 'ntf_2',
        'cycle_id': 'cyc_notif_1',
        'report_id': 'rep_uwell_2',
        'calendar_week': 1,
        'calendar_day': 3,
      });
      platform.simulateWarmStartLink({
        'notification_type': 'weekly_medical_update',
        'notification_id': 'ntf_3',
        'cycle_id': 'cyc_notif_1',
        'sprint_id': 'spr_1',
        'sprint_number': 1,
      });
      // Invalid type is rejected
      platform.simulateWarmStartLink({
        'notification_type': 'unknown_type',
        'notification_id': 'ntf_bad',
        'cycle_id': 'cyc_notif_1',
      });

      expect(receivedLinks.map((e) => e.notificationType).toList(), equals([
        'athena_message',
        'wellness_daily',
        'weekly_medical_update',
      ]));
      expect(receivedLinks[0].chatId, equals('chat_cyc_notif_1_w1'));
      expect(receivedLinks[1].calendarWeek, equals(1));
      expect(receivedLinks[1].calendarDay, equals(3));
      expect(receivedLinks[2].sprintId, equals('spr_1'));

      // Carbon High Defect #1 regression: Chat A -> Chat B handoff via notification tap
      // Disposing Chat A MUST NOT wipe Chat B's active foreground visibility.
      final ownerA = Object();
      final ownerB = Object();
      await coord.setActiveAthenaChat(
        patientId: 'pat_notif_1',
        cycleId: 'cyc_notif_1',
        chatId: 'chat_A',
        ownerToken: ownerA,
      );
      await coord.setActiveAthenaChat(
        patientId: 'pat_notif_1',
        cycleId: 'cyc_notif_1',
        chatId: 'chat_B',
        ownerToken: ownerB,
      );
      await coord.clearActiveAthenaChatIfOwner(ownerA);
      // Last call MUST still be chat_B (ownerA's stale dispose was ignored)
      expect(platform.activeChatCalls.last['chatId'], equals('chat_B'));
      // When Chat B itself disposes, active chat clears cleanly to null
      await coord.clearActiveAthenaChatIfOwner(ownerB);
      expect(platform.activeChatCalls.last['chatId'], isNull);

      // Logout / patient switch unregisters push token and clears native user notifications
      await coord.resetForPatientSwitchOrLogout();
      expect(apiRequests, contains('DELETE /api/v1/client/notifications/device-token'));
      expect(platform.clearCalls, greaterThanOrEqualTo(1));

      coord.dispose();
    });
  });
}
