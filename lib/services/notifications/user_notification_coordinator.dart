import 'dart:async';
import 'dart:convert';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

import '../api/aegis_api_client.dart';
import '../auth/auth_session_manager.dart';
import '../vault_service.dart';
import '../wellness_read_state_store.dart';

/// Parsed deep-link navigation request originating from one of the three NOTIF-01
/// user notifications (Phone tap or Wear OS "Open on phone").
class UserNotificationNavigationRequest {
  final String notificationType; // athena_message | wellness_daily | weekly_medical_update
  final String notificationId;
  final String cycleId;
  final String? chatId;
  final String? messageId;
  final String? reportId;
  final int? calendarWeek;
  final int? calendarDay;
  final String? sprintId;
  final int? sprintNumber;
  final String source;

  const UserNotificationNavigationRequest({
    required this.notificationType,
    required this.notificationId,
    required this.cycleId,
    this.chatId,
    this.messageId,
    this.reportId,
    this.calendarWeek,
    this.calendarDay,
    this.sprintId,
    this.sprintNumber,
    this.source = 'user_notif',
  });

  static UserNotificationNavigationRequest? tryParseJson(String? rawJson) {
    if (rawJson == null || rawJson.trim().isEmpty) return null;
    try {
      final decoded = json.decode(rawJson);
      if (decoded is! Map) return null;
      final type = decoded['notification_type']?.toString().trim() ?? '';
      if (type != 'athena_message' &&
          type != 'wellness_daily' &&
          type != 'weekly_medical_update') {
        return null;
      }
      String? optStr(String key) {
        final v = decoded[key]?.toString().trim();
        return (v != null && v.isNotEmpty) ? v : null;
      }

      int? optInt(String key) {
        final v = decoded[key];
        if (v is int) return v;
        if (v is num) return v.toInt();
        return int.tryParse(v?.toString() ?? '');
      }

      return UserNotificationNavigationRequest(
        notificationType: type,
        notificationId: decoded['notification_id']?.toString().trim() ?? '',
        cycleId: decoded['cycle_id']?.toString().trim() ?? '',
        chatId: optStr('chat_id'),
        messageId: optStr('message_id'),
        reportId: optStr('report_id'),
        calendarWeek: optInt('calendar_week'),
        calendarDay: optInt('calendar_day'),
        sprintId: optStr('sprint_id'),
        sprintNumber: optInt('sprint_number'),
        source: optStr('source') ?? 'user_notif',
      );
    } catch (_) {
      return null;
    }
  }
}

/// Platform abstraction for Android `UserNotificationBridge` (`com.hai.aegis/user_notifications`),
/// allowing full unit/widget testing without a live Android MethodChannel.
abstract class UserNotificationPlatformClient {
  Future<String?> getFcmToken();
  Future<void> syncPendingNotifications();
  Future<void> setActiveAthenaChat({
    required String? patientId,
    required String? cycleId,
    required String? chatId,
  });
  Future<int> markCuratorMessagesSeen({
    required String patientId,
    required String cycleId,
    required List<String> messageIds,
  });
  Future<void> hydrateSeenCuratorMessages({
    required String patientId,
    required String cycleId,
    required List<String> messageIds,
  });
  Future<int> markWellnessReportRead({
    required String patientId,
    required String cycleId,
    required String reportId,
    int? calendarWeek,
    int? calendarDay,
  });
  Future<void> hydrateReadWellnessReports({
    required String patientId,
    required String cycleId,
    required List<String> reportIds,
  });
  Future<void> cancelNotificationById(String notificationId);
  Future<String?> consumePendingUserNotificationLink();
  Future<void> clearForPatientSwitchOrLogout();
  void setIncomingLinkHandler(void Function(String payloadJson)? handler);
}

class MethodChannelUserNotificationClient implements UserNotificationPlatformClient {
  static const MethodChannel _channel =
      MethodChannel('com.hai.aegis/user_notifications');

  void Function(String payloadJson)? _incomingHandler;

  MethodChannelUserNotificationClient() {
    _channel.setMethodCallHandler((call) async {
      if (call.method == 'onOpenUserNotificationLink') {
        final payload = call.arguments?.toString();
        if (payload != null && payload.trim().isNotEmpty) {
          _incomingHandler?.call(payload);
        }
      }
      return null;
    });
  }

  @override
  void setIncomingLinkHandler(void Function(String payloadJson)? handler) {
    _incomingHandler = handler;
  }

  @override
  Future<String?> getFcmToken() async {
    try {
      final token = await _channel.invokeMethod<String>('getFcmToken');
      return token?.trim().isNotEmpty == true ? token!.trim() : null;
    } catch (_) {
      return null;
    }
  }

  @override
  Future<void> syncPendingNotifications() async {
    try {
      await _channel.invokeMethod<dynamic>('syncPendingNotifications');
    } catch (_) {}
  }

  @override
  Future<void> setActiveAthenaChat({
    required String? patientId,
    required String? cycleId,
    required String? chatId,
  }) async {
    try {
      await _channel.invokeMethod<dynamic>('setActiveAthenaChat', {
        'patientId': patientId,
        'cycleId': cycleId,
        'chatId': chatId,
      });
    } catch (_) {}
  }

  @override
  Future<int> markCuratorMessagesSeen({
    required String patientId,
    required String cycleId,
    required List<String> messageIds,
  }) async {
    try {
      final res = await _channel.invokeMethod<int>('markCuratorMessagesSeen', {
        'patientId': patientId,
        'cycleId': cycleId,
        'messageIds': messageIds,
      });
      return res ?? 0;
    } catch (_) {
      return 0;
    }
  }

  @override
  Future<void> hydrateSeenCuratorMessages({
    required String patientId,
    required String cycleId,
    required List<String> messageIds,
  }) async {
    try {
      await _channel.invokeMethod<dynamic>('hydrateSeenCuratorMessages', {
        'patientId': patientId,
        'cycleId': cycleId,
        'messageIds': messageIds,
      });
    } catch (_) {}
  }

  @override
  Future<int> markWellnessReportRead({
    required String patientId,
    required String cycleId,
    required String reportId,
    int? calendarWeek,
    int? calendarDay,
  }) async {
    try {
      final res = await _channel.invokeMethod<int>('markWellnessReportRead', {
        'patientId': patientId,
        'cycleId': cycleId,
        'reportId': reportId,
        'calendarWeek': calendarWeek,
        'calendarDay': calendarDay,
      });
      return res ?? 0;
    } catch (_) {
      return 0;
    }
  }

  @override
  Future<void> hydrateReadWellnessReports({
    required String patientId,
    required String cycleId,
    required List<String> reportIds,
  }) async {
    try {
      await _channel.invokeMethod<dynamic>('hydrateReadWellnessReports', {
        'patientId': patientId,
        'cycleId': cycleId,
        'reportIds': reportIds,
      });
    } catch (_) {}
  }

  @override
  Future<void> cancelNotificationById(String notificationId) async {
    try {
      await _channel.invokeMethod<dynamic>('cancelNotificationById', {
        'notificationId': notificationId,
      });
    } catch (_) {}
  }

  @override
  Future<String?> consumePendingUserNotificationLink() async {
    try {
      final raw = await _channel.invokeMethod<dynamic>('consumePendingUserNotificationLink');
      final str = raw?.toString().trim();
      return (str != null && str.isNotEmpty) ? str : null;
    } catch (_) {
      return null;
    }
  }

  @override
  Future<void> clearForPatientSwitchOrLogout() async {
    try {
      await _channel.invokeMethod<dynamic>('clearForPatientSwitchOrLogout');
    } catch (_) {}
  }
}

/// NOTIF-01 — Flutter Coordinator bridging Backend FCM registration, existing Vault/Wellness
/// read state (`markCuratorMessagesSeen`, `WellnessReadStateStore`), active chat visibility,
/// and Android/Wear notification deep-link routing.
///
/// Strictly reuses existing read-state stores; creates ZERO parallel unread tracking and
/// ZERO polling timers.
class UserNotificationCoordinator extends ChangeNotifier {
  final AegisApiClient _apiClient;
  final AuthSessionManager _authSessionManager;
  final VaultService _vaultService;
  final UserNotificationPlatformClient _platform;

  String? _lastRegisteredScope;
  String? _lastBoundPatientId;
  Object? _activeChatOwnerToken;
  bool _isSyncingToken = false;
  bool _isDisposed = false;

  UserNotificationNavigationRequest? _pendingLink;
  void Function(UserNotificationNavigationRequest request)? onOpenUserNotificationLink;

  UserNotificationCoordinator({
    required AegisApiClient apiClient,
    required AuthSessionManager authSessionManager,
    required VaultService vaultService,
    UserNotificationPlatformClient? platformClient,
  })  : _apiClient = apiClient,
        _authSessionManager = authSessionManager,
        _vaultService = vaultService,
        _platform = platformClient ?? MethodChannelUserNotificationClient() {
    _platform.setIncomingLinkHandler(_handleIncomingRawLink);
    _vaultService.onCuratorMessagesSeenCallback = _handleVaultCuratorMessagesSeen;
    _authSessionManager.addListener(_onSessionOrVaultChanged);
    _vaultService.addListener(_onSessionOrVaultChanged);
    unawaited(_syncSessionAndRegistration());
  }

  UserNotificationNavigationRequest? takePendingLink() {
    final p = _pendingLink;
    _pendingLink = null;
    return p;
  }

  Future<void> checkPendingUserNotificationLink() async {
    if (_isDisposed) return;
    final raw = await _platform.consumePendingUserNotificationLink();
    if (raw != null && raw.isNotEmpty) {
      _handleIncomingRawLink(raw);
    }
  }

  void _handleIncomingRawLink(String rawJson) {
    if (_isDisposed) return;
    final parsed = UserNotificationNavigationRequest.tryParseJson(rawJson);
    if (parsed == null) return;
    final cb = onOpenUserNotificationLink;
    if (cb != null) {
      cb(parsed);
    } else {
      _pendingLink = parsed;
    }
  }

  void _handleVaultCuratorMessagesSeen(
    String patientId,
    String cycleId,
    List<String> messageIds,
  ) {
    if (_isDisposed || messageIds.isEmpty) return;
    unawaited(
      _platform.markCuratorMessagesSeen(
        patientId: patientId,
        cycleId: cycleId,
        messageIds: messageIds,
      ),
    );
  }

  Future<void> onWellnessReportMarkedRead({
    required String patientId,
    required String cycleId,
    required String reportId,
    int? calendarWeek,
    int? calendarDay,
  }) async {
    if (_isDisposed) return;
    await _platform.markWellnessReportRead(
      patientId: patientId,
      cycleId: cycleId,
      reportId: reportId,
      calendarWeek: calendarWeek,
      calendarDay: calendarDay,
    );
  }

  Future<void> hydrateReadWellnessStateFromStore({
    required String patientId,
    required String cycleId,
    required WellnessReadStateStore readStateStore,
  }) async {
    if (_isDisposed) return;
    final cleanPatient = patientId.trim();
    final cleanCycle = cycleId.trim();
    if (cleanPatient.isEmpty || cleanCycle.isEmpty) return;
    final prefix = '$cleanPatient|$cleanCycle|';
    final reportIds = <String>{};
    for (final key in readStateStore.readKeys) {
      if (!key.startsWith(prefix)) continue;
      final parts = key.split('|');
      if (parts.length >= 5 && parts[4].trim().isNotEmpty) {
        reportIds.add(parts[4].trim());
      }
    }
    if (reportIds.isNotEmpty) {
      await _platform.hydrateReadWellnessReports(
        patientId: cleanPatient,
        cycleId: cleanCycle,
        reportIds: reportIds.toList(growable: false),
      );
    }
  }

  Future<void> setActiveAthenaChat({
    required String? patientId,
    required String? cycleId,
    required String? chatId,
    Object? ownerToken,
  }) async {
    if (_isDisposed) return;
    final hasTarget = (patientId?.trim().isNotEmpty == true) &&
        (cycleId?.trim().isNotEmpty == true) &&
        (chatId?.trim().isNotEmpty == true);
    if (hasTarget) {
      _activeChatOwnerToken = ownerToken;
    } else if (ownerToken != null && !identical(_activeChatOwnerToken, ownerToken)) {
      // Another newer CuratorChatScreen already owns active-chat visibility; do NOT wipe it.
      return;
    } else {
      _activeChatOwnerToken = null;
    }
    await _platform.setActiveAthenaChat(
      patientId: hasTarget ? patientId : null,
      cycleId: hasTarget ? cycleId : null,
      chatId: hasTarget ? chatId : null,
    );
  }

  Future<void> clearActiveAthenaChatIfOwner(Object ownerToken) async {
    if (_isDisposed) return;
    if (!identical(_activeChatOwnerToken, ownerToken)) {
      return;
    }
    _activeChatOwnerToken = null;
    await _platform.setActiveAthenaChat(
      patientId: null,
      cycleId: null,
      chatId: null,
    );
  }

  Future<void> onAppResumed() async {
    if (_isDisposed) return;
    await _syncSessionAndRegistration(forcePendingSync: true);
    await checkPendingUserNotificationLink();
  }

  Future<void> resetForPatientSwitchOrLogout({bool notifyBackendUnregister = true}) async {
    _lastRegisteredScope = null;
    _lastBoundPatientId = null;
    _activeChatOwnerToken = null;
    _pendingLink = null;
    if (notifyBackendUnregister && _authSessionManager.isAuthenticated) {
      try {
        await _apiClient.unregisterNotificationPushToken();
      } catch (_) {}
    }
    await _platform.clearForPatientSwitchOrLogout();
  }

  void _onSessionOrVaultChanged() {
    if (_isDisposed) return;
    unawaited(_syncSessionAndRegistration());
  }

  Future<void> _syncSessionAndRegistration({bool forcePendingSync = false}) async {
    if (_isDisposed) return;
    final isAuth = _authSessionManager.isAuthenticated;
    final patientId = _authSessionManager.confirmedAttributionPatientId?.trim() ?? '';

    if (!isAuth || patientId.isEmpty) {
      if (_lastBoundPatientId != null) {
        _lastBoundPatientId = null;
        _lastRegisteredScope = null;
        _pendingLink = null;
        await _platform.clearForPatientSwitchOrLogout();
      }
      return;
    }

    if (_lastBoundPatientId != null && _lastBoundPatientId != patientId) {
      _lastRegisteredScope = null;
      _pendingLink = null;
      await _platform.clearForPatientSwitchOrLogout();
    }
    _lastBoundPatientId = patientId;

    final cycleId = (_vaultService.consiliumCycleId ??
            _vaultService.activeOnboardingCycleId ??
            '')
        .trim();

    // Hydrate native seen curator message IDs strictly from existing VaultService state
    if (cycleId.isNotEmpty) {
      final seenIds = _vaultService.getSeenCuratorMessageIds(cycleId);
      if (seenIds.isNotEmpty) {
        await _platform.hydrateSeenCuratorMessages(
          patientId: patientId,
          cycleId: cycleId,
          messageIds: seenIds.toList(growable: false),
        );
      }
    }

    if (_isSyncingToken) {
      if (forcePendingSync) {
        await _platform.syncPendingNotifications();
      }
      return;
    }

    _isSyncingToken = true;
    try {
      final fcmToken = await _platform.getFcmToken();
      if (_isDisposed) return;
      if (_authSessionManager.confirmedAttributionPatientId?.trim() != patientId) {
        return;
      }
      if (fcmToken != null && fcmToken.isNotEmpty) {
        final scope = '$patientId|$fcmToken';
        if (_lastRegisteredScope != scope) {
          try {
            await _apiClient.registerNotificationPushToken(
              fcmToken: fcmToken,
              platform: 'android',
            );
            _lastRegisteredScope = scope;
          } catch (e) {
            debugPrint('[UserNotificationCoordinator] FCM token registration deferred: $e');
          }
        }
      }
      if (forcePendingSync) {
        await _platform.syncPendingNotifications();
      }
    } finally {
      _isSyncingToken = false;
    }
  }

  @override
  void dispose() {
    _isDisposed = true;
    _platform.setIncomingLinkHandler(null);
    if (identical(_vaultService.onCuratorMessagesSeenCallback, _handleVaultCuratorMessagesSeen)) {
      _vaultService.onCuratorMessagesSeenCallback = null;
    }
    _authSessionManager.removeListener(_onSessionOrVaultChanged);
    _vaultService.removeListener(_onSessionOrVaultChanged);
    super.dispose();
  }
}
