import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../services/api/aegis_api_client.dart';
import '../services/api/medical_ai_api_models.dart';
import '../services/api/vitals_api_models.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/vault_service.dart';
import '../services/time_service.dart';
import '../services/vitals_monitor_service.dart';
import '../services/notifications/user_notification_coordinator.dart';
import '../widgets/athena_design_system.dart';
import '../widgets/emergency_medical_modal.dart';

class CuratorChatScreen extends StatefulWidget {
  static const int maxPostPrimaryInitHistoryChecks = 3;
  static const Duration defaultInitialGreetingPollDelay =
      Duration(milliseconds: 1500);
  static const Duration defaultEmergencyTransitionTickDuration =
      Duration(seconds: 1);

  static String buildCanonicalInitialGreetingKey(String cycleId) =>
      'athena_init_greeting_${cycleId.trim()}';

  /// Exact backend-emitted synthetic technical user-turn prefixes that are kept
  /// intact in persisted history, Vault sync, and AI context, but excluded strictly
  /// from user-facing `SENDER // PATIENT` message bubbles.
  /// Real patient messages (including `[Out-of-turn]: ...`) are NEVER hidden.
  static const List<String> technicalServerMarkerPrefixes = <String>[
    '[Initialization]:',
    '[First Question]:',
    '[Daily Pulse]:',
    '[Manual SOS Activated]:',
    '[Wearable Event]:',
  ];

  /// Technical synthetic user turns stored by the server when initializing an
  /// ATHENA greeting, scheduled question, daily pulse, manual SOS, or wearable
  /// trigger remain untouched in persisted history and Vault sync, and are
  /// excluded strictly from user-facing message bubbles.
  static bool isTechnicalInitializationMarker(Map<String, String> message) {
    if (message['sender'] != 'user') return false;
    final String text = (message['text'] ?? '').trimLeft();
    for (final prefix in technicalServerMarkerPrefixes) {
      if (text.startsWith(prefix)) return true;
    }
    return false;
  }

  @visibleForTesting
  static void resetInFlightInitialGreetingsForTesting() {
    _CuratorChatScreenState._inFlightInitialGreetingFutures.clear();
  }

  final AegisApiClient? apiClient;
  final AuthSessionManager? authSessionManager;
  final VaultService? vaultService;
  final TimeService? timeService;
  final bool initialEmergencyTrigger;
  final Duration initialGreetingPollDelay;
  final String? initialChatId;
  final Duration emergencyTransitionTickDuration;

  const CuratorChatScreen({
    super.key,
    this.apiClient,
    this.authSessionManager,
    this.vaultService,
    this.timeService,
    this.initialEmergencyTrigger = false,
    this.initialGreetingPollDelay = defaultInitialGreetingPollDelay,
    this.initialChatId,
    this.emergencyTransitionTickDuration =
        defaultEmergencyTransitionTickDuration,
  });

  @override
  State<CuratorChatScreen> createState() => _CuratorChatScreenState();
}

class _CuratorChatScreenState extends State<CuratorChatScreen> {
  // Single-flight deduplication for fallback POST initial_greeting per (patientId, cycleId).
  // Prevents duplicate fallback POSTs on rapid double-opens or concurrent mounts.
  static final Map<String, Future<AthenaChatResponse>>
      _inFlightInitialGreetingFutures = {};

  final TextEditingController _textController = TextEditingController();
  final ScrollController _scrollController = ScrollController();

  List<Map<String, String>> _messages = [];
  bool _isInitializing = true;
  bool _isSending = false;
  String? _errorMessage;

  PendingAthenaChatMessage? _activePendingMessage;
  String? _activeServerCycleId;
  String? _ephemeralPendingText;

  // C4-A Multi-thread, Quota, Emergency Transition & Manual SOS state
  List<AthenaChatThreadRecord> _threads = [];
  String? _selectedChatId;
  String? _selectedChatType; // 'weekly' | 'emergency'
  String? _selectedThreadStatus; // 'active' | 'archived_read_only'
  String? _selectedEpisodeId;
  String? _activeWeeklyChatId;
  String? _activeEmergencyChatId;
  bool _hasExplicitThreadSelection = false;
  bool _weeklyRolloverPending = false;
  String _weeklyRolloverStatus = 'idle';
  AthenaDailyQuotaStatusResponse? _quotaStatus;
  bool _lastTurnConsumedFreeFirstAnswer = false;
  bool _lastTurnEmergencyBypassedQuota = false;

  AthenaEmergencyTransitionContract? _activeEmergencyTransition;
  String? _immediateEmergencyGuidanceText;
  int _emergencyTransitionRemainingSeconds = 0;
  Timer? _emergencyTransitionTimer;
  bool _isSosInFlight = false;
  bool _isClosingEmergencyEpisode = false;
  bool _isDrawerOpen = false;
  final Map<int, String> _selectedOptionByMessageIndex = {};

  int _chatEpoch = 0;
  String? _trackedPatientId;
  String? _trackedCycleId;

  VaultService? _vaultService;
  AuthSessionManager? _authSessionManager;
  VitalsMonitorService? _vitalsService;
  UserNotificationCoordinator? _notificationCoordinator;
  final Object _visibleChatOwnerToken = Object();
  String? _lastReportedVisibleChatKey;

  UserNotificationCoordinator? _resolveNotificationCoordinator() {
    try {
      return context.read<UserNotificationCoordinator>();
    } catch (_) {
      return null;
    }
  }

  void _reportVisibleChatToNotificationCoordinator() {
    final coord = _notificationCoordinator;
    if (coord == null) return;
    final pId = (_authSessionManager?.confirmedAttributionPatientId ??
            _trackedPatientId ??
            '')
        .trim();
    final cId = (_vaultService?.consiliumCycleId ??
            _vaultService?.activeOnboardingCycleId ??
            _trackedCycleId ??
            '')
        .trim();
    final chId = (_selectedChatId ?? _activeWeeklyChatId ?? '').trim();
    final key = '$pId|$cId|$chId';
    if (_lastReportedVisibleChatKey == key) return;
    _lastReportedVisibleChatKey = key;
    unawaited(
      coord.setActiveAthenaChat(
        patientId: pId.isEmpty ? null : pId,
        cycleId: cId.isEmpty ? null : cId,
        chatId: chId.isEmpty ? null : chId,
        ownerToken: _visibleChatOwnerToken,
      ),
    );
  }

  bool get _isSelectedThreadReadOnly =>
      _selectedThreadStatus == 'archived_read_only';

  bool get _isSelectedThreadEmergency =>
      _selectedChatType == 'emergency';

  AthenaDesignTokens get _themeTokens =>
      AthenaDesignTokens.of(isEmergency: _isSelectedThreadEmergency);

  AthenaChatThreadRecord? get _selectedThreadRecord {
    final target = _selectedChatId?.trim();
    if (target == null || target.isEmpty) return null;
    for (final t in _threads) {
      if (t.chatId == target) return t;
    }
    return null;
  }

  int get _resolvedActiveWeekNumber {
    final record = _selectedThreadRecord;
    if (record != null && record.weekNumber != null && record.weekNumber! > 0) {
      return record.weekNumber!;
    }
    final source = '${record?.title ?? ''} ${_selectedChatId ?? ''}';
    final match =
        RegExp(r'week[_\s-]*(\d+)', caseSensitive: false).firstMatch(source);
    if (match != null) {
      final parsed = int.tryParse(match.group(1) ?? '');
      if (parsed != null && parsed > 0) return parsed;
    }
    return 1;
  }

  String get _currentThreadAppBarTitle {
    if (_isSelectedThreadEmergency) {
      return 'ATHENA // EMERGENCY CHAT';
    }
    final String weekTwoDigits =
        _resolvedActiveWeekNumber.toString().padLeft(2, '0');
    return 'ATHENA // WEEK $weekTwoDigits';
  }

  AegisApiClient _resolveApiClient() {
    if (widget.apiClient != null) return widget.apiClient!;
    return context.read<AegisApiClient>();
  }

  AuthSessionManager? _resolveAuthManager() {
    if (widget.authSessionManager != null) return widget.authSessionManager;
    try {
      return context.read<AuthSessionManager>();
    } catch (_) {
      return null;
    }
  }

  VaultService? _resolveVaultService() {
    if (widget.vaultService != null) return widget.vaultService;
    try {
      return context.read<VaultService>();
    } catch (_) {
      return null;
    }
  }

  TimeService? _resolveTimeService() {
    if (widget.timeService != null) return widget.timeService;
    try {
      return context.read<TimeService>();
    } catch (_) {
      return null;
    }
  }

  VitalsMonitorService? _resolveVitalsService() {
    try {
      return context.read<VitalsMonitorService>();
    } catch (_) {
      return null;
    }
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      _vaultService = _resolveVaultService();
      _authSessionManager = _resolveAuthManager();
      _vitalsService = _resolveVitalsService();
      _notificationCoordinator = _resolveNotificationCoordinator();

      _trackedPatientId = _authSessionManager?.confirmedAttributionPatientId;
      _trackedCycleId = _vaultService?.consiliumCycleId?.trim();
      final bool vaultThreadsMatchActiveCycle = _vaultService == null ||
          _vaultService!.athenaChatThreads.isEmpty ||
          _trackedCycleId == null ||
          _trackedCycleId!.isEmpty ||
          _vaultService!.athenaChatThreads.first.cycleId.trim().isEmpty ||
          _vaultService!.athenaChatThreads.first.cycleId.trim() ==
              _trackedCycleId;

      if (widget.initialChatId != null &&
          widget.initialChatId!.trim().isNotEmpty) {
        _selectedChatId = widget.initialChatId!.trim();
        _hasExplicitThreadSelection = true;
        if (_selectedChatId!.contains('_emg_')) {
          _selectedChatType = 'emergency';
        }
      } else if (vaultThreadsMatchActiveCycle &&
          _vaultService?.activeEmergencyChatId != null &&
          _vaultService!.activeEmergencyChatId!.trim().isNotEmpty &&
          _vitalsService?.currentState == AlertState.inChatWithAthena) {
        _selectedChatId = _vaultService!.activeEmergencyChatId!.trim();
        _selectedChatType = 'emergency';
      } else if (vaultThreadsMatchActiveCycle &&
          _vaultService?.selectedAthenaChatId != null) {
        _selectedChatId = _vaultService!.selectedAthenaChatId;
      }
      if (_vaultService != null && vaultThreadsMatchActiveCycle) {
        _threads = List<AthenaChatThreadRecord>.from(
          _vaultService!.athenaChatThreads,
        );
        _activeWeeklyChatId = _vaultService!.activeWeeklyChatId;
        _activeEmergencyChatId = _vaultService!.activeEmergencyChatId;
        _weeklyRolloverPending = _vaultService!.weeklyRolloverPending;
        _weeklyRolloverStatus = _vaultService!.weeklyRolloverStatus;
        _quotaStatus = _vaultService!.athenaDailyQuotaStatus;
        _syncSelectedThreadFieldsFromThreadsList();
      }
      _authSessionManager?.addListener(_onAuthChanged);
      _vaultService?.addListener(_onVaultUpdated);

      _loadChatHistoryAndInitialize(targetChatId: _selectedChatId);

      if (widget.initialEmergencyTrigger && mounted) {
        _vitalsService?.acknowledgePendingEmergencyTrigger();
        EmergencyMedicalModal.show(context);
      }
    });
  }

  void _syncSelectedThreadFieldsFromThreadsList() {
    final record = _selectedThreadRecord;
    if (record != null) {
      _selectedChatType = record.chatType;
      _selectedThreadStatus = record.status;
      _selectedEpisodeId = record.isEmergency ? record.episodeId : null;
    } else if (_selectedChatType == 'weekly') {
      _selectedEpisodeId = null;
    }
  }

  void _cancelEmergencyTransitionCountdown() {
    _emergencyTransitionTimer?.cancel();
    _emergencyTransitionTimer = null;
  }

  String _pendingBannerMessageFor(PendingAthenaChatMessage pending) {
    if (pending.state == 'timeout_uncertain') {
      return pending.lastError ??
          'Previous message timed out; server status is uncertain. Tap RETRY to safely recover or resend without duplicating.';
    }
    if (pending.state == 'blocked_forbidden') {
      return pending.lastError ??
          'Access denied: session lacks required chat:write scope.';
    }
    return pending.lastError ??
        'Message was not delivered. Tap RETRY to safely resend without duplicating.';
  }

  PendingAthenaChatMessage? _restorePendingFromVault({
    required VaultService? vault,
    required String? patientId,
    String? cycleId,
    String? chatId,
  }) {
    if (vault == null || patientId == null || patientId.trim().isEmpty) {
      return _activePendingMessage;
    }
    final restored = vault.getPendingAthenaChatMessageForCycle(
      expectedPatientId: patientId,
      cycleId: cycleId ?? _activeServerCycleId,
      chatId: chatId ?? _selectedChatId,
    );
    _activePendingMessage = restored;
    return restored;
  }

  void _onAuthChanged() {
    if (!mounted) return;
    final currentId = _authSessionManager?.confirmedAttributionPatientId;
    if (currentId != _trackedPatientId) {
      _trackedPatientId = currentId;
      _activePendingMessage = null;
      _activeServerCycleId = null;
      _ephemeralPendingText = null;
      _cancelEmergencyTransitionCountdown();
      setState(() {
        _messages = [];
        _threads = [];
        _selectedChatId = null;
        _selectedChatType = null;
        _selectedThreadStatus = null;
        _selectedEpisodeId = null;
        _activeWeeklyChatId = null;
        _activeEmergencyChatId = null;
        _weeklyRolloverPending = false;
        _weeklyRolloverStatus = 'idle';
        _quotaStatus = null;
        _lastTurnConsumedFreeFirstAnswer = false;
        _lastTurnEmergencyBypassedQuota = false;
        _activeEmergencyTransition = null;
        _immediateEmergencyGuidanceText = null;
        _emergencyTransitionRemainingSeconds = 0;
        _isSending = false;
        _errorMessage = null;
        _isDrawerOpen = false;
        _selectedOptionByMessageIndex.clear();
      });
      _loadChatHistoryAndInitialize();
    }
  }

  void _onVaultUpdated() {
    if (_vaultService == null || !mounted) return;

    final currentVaultCycle = _vaultService!.consiliumCycleId?.trim();
    if (currentVaultCycle != null &&
        currentVaultCycle.isNotEmpty &&
        _trackedCycleId != null &&
        _trackedCycleId!.isNotEmpty &&
        currentVaultCycle != _trackedCycleId) {
      _trackedCycleId = currentVaultCycle;
      _activeServerCycleId = currentVaultCycle;
      _activePendingMessage = null;
      _ephemeralPendingText = null;
      _cancelEmergencyTransitionCountdown();
      setState(() {
        _messages = [];
        _threads = [];
        _selectedChatId = null;
        _selectedChatType = null;
        _selectedThreadStatus = null;
        _selectedEpisodeId = null;
        _activeWeeklyChatId = null;
        _activeEmergencyChatId = null;
        _weeklyRolloverPending = false;
        _weeklyRolloverStatus = 'idle';
        _quotaStatus = null;
        _lastTurnConsumedFreeFirstAnswer = false;
        _lastTurnEmergencyBypassedQuota = false;
        _activeEmergencyTransition = null;
        _immediateEmergencyGuidanceText = null;
        _emergencyTransitionRemainingSeconds = 0;
        _isSending = false;
        _errorMessage = null;
        _isDrawerOpen = false;
        _selectedOptionByMessageIndex.clear();
      });
      _loadChatHistoryAndInitialize(targetChatId: null);
      return;
    }
    _trackedCycleId = currentVaultCycle ?? _trackedCycleId;

    final patientId = _authSessionManager?.confirmedAttributionPatientId;
    final updatedHistory =
        _vaultService!.getCuratorChatHistory(chatId: _selectedChatId);
    final updatedPending = patientId != null
        ? _vaultService!.getPendingAthenaChatMessageForCycle(
            expectedPatientId: patientId,
            cycleId: _activeServerCycleId,
            chatId: _selectedChatId,
          )
        : null;

    final bool pendingChanged =
        updatedPending?.clientMessageId != _activePendingMessage?.clientMessageId ||
        updatedPending?.state != _activePendingMessage?.state;
    final bool historyChanged = updatedHistory.length != _messages.length ||
        (updatedHistory.isNotEmpty &&
            _messages.isNotEmpty &&
            (updatedHistory.last['text'] != _messages.last['text'] ||
                updatedHistory.last['delivery_status'] !=
                    _messages.last['delivery_status']));

    if (historyChanged || pendingChanged) {
      setState(() {
        _messages = List.from(updatedHistory);
        _activePendingMessage = updatedPending;
        if (updatedPending != null && !_isSending && _errorMessage == null) {
          _errorMessage = _pendingBannerMessageFor(updatedPending);
        }
      });
      if (historyChanged) {
        _scrollToBottom();
      }
    }
  }

  void _applyHistoryMetadata(
    AthenaChatHistoryResponse historyResponse, {
    String? requestedChatId,
    required VaultService? vault,
    required String patientId,
  }) {
    final respCycle = historyResponse.cycleId.trim();
    if (respCycle.isNotEmpty) {
      _trackedCycleId = respCycle;
    }
    if (historyResponse.threads.isNotEmpty) {
      _threads = List<AthenaChatThreadRecord>.from(historyResponse.threads);
    }
    if (historyResponse.activeWeeklyChatId != null &&
        historyResponse.activeWeeklyChatId!.trim().isNotEmpty) {
      _activeWeeklyChatId = historyResponse.activeWeeklyChatId!.trim();
    }
    if (historyResponse.activeEmergencyChatId != null &&
        historyResponse.activeEmergencyChatId!.trim().isNotEmpty) {
      _activeEmergencyChatId = historyResponse.activeEmergencyChatId!.trim();
    } else if (historyResponse.threads.isNotEmpty) {
      String? activeEmerg;
      for (final t in historyResponse.threads) {
        if (t.isEmergency && t.isActive) {
          activeEmerg = t.chatId;
          break;
        }
      }
      _activeEmergencyChatId = activeEmerg;
    }
    _weeklyRolloverPending = historyResponse.weeklyRolloverPending;
    _weeklyRolloverStatus = historyResponse.weeklyRolloverStatus;
    if (historyResponse.quotaStatus != null) {
      _quotaStatus = historyResponse.quotaStatus;
    }

    final resolvedChatId =
        (historyResponse.chatId != null &&
                historyResponse.chatId!.trim().isNotEmpty)
            ? historyResponse.chatId!.trim()
            : ((requestedChatId != null && requestedChatId.trim().isNotEmpty)
                ? requestedChatId.trim()
                : _activeWeeklyChatId);
    if (resolvedChatId != null && resolvedChatId.isNotEmpty) {
      _selectedChatId = resolvedChatId;
    }
    if (historyResponse.chatType != null &&
        historyResponse.chatType!.trim().isNotEmpty) {
      _selectedChatType = historyResponse.chatType!.trim();
    }
    if (historyResponse.threadStatus != null &&
        historyResponse.threadStatus!.trim().isNotEmpty) {
      _selectedThreadStatus = historyResponse.threadStatus!.trim();
    }
    _syncSelectedThreadFieldsFromThreadsList();
    if (_selectedChatType == 'weekly') {
      _selectedEpisodeId = null;
    } else if (_selectedEpisodeId == null &&
        historyResponse.messages.isNotEmpty) {
      for (final msg in historyResponse.messages) {
        if (msg.episodeId != null && msg.episodeId!.trim().isNotEmpty) {
          _selectedEpisodeId = msg.episodeId!.trim();
          break;
        }
      }
    }

    vault?.syncAthenaChatThreads(
      threads: _threads,
      cycleId: respCycle.isNotEmpty ? respCycle : null,
      activeWeeklyChatId: _activeWeeklyChatId,
      activeEmergencyChatId: _activeEmergencyChatId,
      weeklyRolloverPending: _weeklyRolloverPending,
      weeklyRolloverStatus: _weeklyRolloverStatus,
      quotaStatus: _quotaStatus,
      selectedChatId: _selectedChatId,
      expectedPatientId: patientId,
    );
  }

  Future<void> _refreshThreadsAndQuotaBestEffort({
    required AegisApiClient apiClient,
    required VaultService? vault,
    required String patientId,
    required bool Function() isFenceIntact,
    bool forceThreads = false,
    bool forceQuota = false,
  }) async {
    if (forceThreads || _threads.isEmpty) {
      try {
        final threadListResp = await apiClient.getAthenaChatThreads();
        if (!isFenceIntact()) return;
        setState(() {
          if (threadListResp.threads.isNotEmpty) {
            _threads =
                List<AthenaChatThreadRecord>.from(threadListResp.threads);
          }
          if (threadListResp.activeWeeklyChatId != null &&
              threadListResp.activeWeeklyChatId!.trim().isNotEmpty) {
            _activeWeeklyChatId = threadListResp.activeWeeklyChatId!.trim();
          }
          _activeEmergencyChatId =
              (threadListResp.activeEmergencyChatId != null &&
                      threadListResp.activeEmergencyChatId!.trim().isNotEmpty)
                  ? threadListResp.activeEmergencyChatId!.trim()
                  : null;
          _weeklyRolloverPending = threadListResp.weeklyRolloverPending;
          _weeklyRolloverStatus = threadListResp.weeklyRolloverStatus;
          if (threadListResp.quotaStatus != null) {
            _quotaStatus = threadListResp.quotaStatus;
          }
          _selectedChatId ??= _activeWeeklyChatId;
          _syncSelectedThreadFieldsFromThreadsList();
        });
        vault?.syncAthenaChatThreads(
          threads: _threads,
          activeWeeklyChatId: _activeWeeklyChatId,
          activeEmergencyChatId: _activeEmergencyChatId,
          weeklyRolloverPending: _weeklyRolloverPending,
          weeklyRolloverStatus: _weeklyRolloverStatus,
          quotaStatus: _quotaStatus,
          selectedChatId: _selectedChatId,
          expectedPatientId: patientId,
        );
      } catch (_) {
        // Non-blocking best-effort enrichment (e.g. legacy mock returning 404 on /threads).
      }
    }

    if (forceQuota || _quotaStatus == null) {
      try {
        final quotaResp = await apiClient.getAthenaDailyQuota();
        if (!isFenceIntact()) return;
        setState(() {
          _quotaStatus = quotaResp;
        });
        vault?.updateAthenaDailyQuotaStatus(
          quotaResp,
          expectedPatientId: patientId,
        );
      } catch (_) {
        // Non-blocking best-effort enrichment (e.g. legacy mock returning 404 on /quota).
      }
    }
  }

  /// Switches the active viewed Athena thread (`weekly` or `emergency`,
  /// `active` or `archived_read_only`) and fetches its server history.
  Future<void> selectChatThread(String chatId) async {
    final normalized = chatId.trim();
    if (normalized.isEmpty) return;

    if (_activeEmergencyTransition != null) {
      _cancelEmergencyTransitionCountdown();
      _activeEmergencyTransition = null;
      _immediateEmergencyGuidanceText = null;
      _emergencyTransitionRemainingSeconds = 0;
    }

    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();
    final patientId = auth?.confirmedAttributionPatientId;

    setState(() {
      _selectedChatId = normalized;
      _hasExplicitThreadSelection = true;
      _selectedEpisodeId = null;
      _errorMessage = null;
      _isDrawerOpen = false;
      _selectedOptionByMessageIndex.clear();
      _syncSelectedThreadFieldsFromThreadsList();
    });
    vault?.setSelectedAthenaChatId(
      normalized,
      expectedPatientId: patientId,
    );

    await _loadChatHistoryAndInitialize(targetChatId: normalized);
  }

  /// Extracts confirmed opaque server `message_id`s for `sender == 'curator'`
  /// messages only, preserving server chronological order. Never fabricates IDs.
  List<String> _extractConfirmedCuratorMessageIds(
    List<AthenaChatMessageItem> items,
  ) {
    final ids = <String>[];
    for (final item in items) {
      if (item.sender.trim().toLowerCase() != 'curator') continue;
      final id = item.messageId?.trim();
      if (id != null && id.isNotEmpty) {
        ids.add(id);
      }
    }
    return ids;
  }

  /// Marks any server-tracked active routine question for [cycleId] as seen in
  /// the encrypted per-patient Vault. Never wipes unrelated general curator unread.
  Future<void> _markActiveRoutineQuestionSeenIfPresent({
    required VaultService? vault,
    required String patientId,
    required String? cycleId,
    required int expectedSessionEpoch,
    String? explicitQuestionId,
  }) async {
    if (vault == null) return;
    final normalizedCycle = (cycleId ?? vault.consiliumCycleId ?? '').trim();
    final explicitQid = explicitQuestionId?.trim();
    final knownQid = vault.latestKnownActiveRoutineQuestionId?.trim();
    final knownCycle = vault.latestKnownRoutineQuestionCycleId?.trim();

    final String? targetQuestionId =
        (explicitQid != null && explicitQid.isNotEmpty)
            ? explicitQid
            : ((knownQid != null &&
                    knownQid.isNotEmpty &&
                    normalizedCycle.isNotEmpty &&
                    (knownCycle == null ||
                        knownCycle.isEmpty ||
                        knownCycle == normalizedCycle))
                ? knownQid
                : null);

    if (targetQuestionId != null && normalizedCycle.isNotEmpty) {
      await vault.markRoutineQuestionSeen(
        cycleId: normalizedCycle,
        questionId: targetQuestionId,
        expectedPatientId: patientId,
        expectedSessionEpoch: expectedSessionEpoch,
      );
    }
  }

  /// Schedules seen-marker persistence strictly AFTER the chat messages have
  /// been rendered to the user (post-frame) and fenced by patientId, cycleId,
  /// and sessionEpoch.
  ///
  /// Async-race safe:
  /// - Only marks server curator IDs that were actually returned in the displayed
  ///   history or turn response (never blindly marks `/cascade/status` IDs).
  /// - If the loaded history is stale relative to a newer unseen
  ///   `latestKnownCuratorMessageId`, marks only the displayed IDs and keeps
  ///   both curator unread and routine unread intact until up-to-date history loads.
  void _confirmDisplayedMessagesSeenPostFrame({
    required VaultService? vault,
    required String patientId,
    required String? cycleId,
    required int expectedSessionEpoch,
    required List<String> displayedCuratorMessageIds,
    required bool Function() isFenceIntact,
    String? explicitQuestionId,
    bool allowRoutineQuestionMark = true,
    bool clearLocalUnread = true,
  }) {
    if (vault == null) return;
    final normalizedCycle = (cycleId ?? vault.consiliumCycleId ?? '').trim();

    WidgetsBinding.instance.addPostFrameCallback((_) async {
      if (!isFenceIntact()) return;

      if (displayedCuratorMessageIds.isNotEmpty && normalizedCycle.isNotEmpty) {
        await vault.markCuratorMessagesSeen(
          cycleId: normalizedCycle,
          messageIds: displayedCuratorMessageIds,
          expectedPatientId: patientId,
          expectedSessionEpoch: expectedSessionEpoch,
        );
        if (!isFenceIntact()) return;
      }

      // Check whether the displayed payload is stale compared to a newer unseen
      // server curator message already reported by GET /cascade/status.
      final bool newerServerMessageStillUnseen = normalizedCycle.isNotEmpty &&
          vault.latestKnownCuratorMessageCycleId == normalizedCycle &&
          vault.latestKnownCuratorMessageId != null &&
          !vault.isCuratorMessageSeen(
            normalizedCycle,
            vault.latestKnownCuratorMessageId,
          );

      if (allowRoutineQuestionMark && !newerServerMessageStillUnseen) {
        await _markActiveRoutineQuestionSeenIfPresent(
          vault: vault,
          patientId: patientId,
          cycleId: normalizedCycle,
          expectedSessionEpoch: expectedSessionEpoch,
          explicitQuestionId: explicitQuestionId,
        );
        if (!isFenceIntact()) return;
      }

      if (clearLocalUnread && !newerServerMessageStillUnseen) {
        vault.clearLocalUnreadAthenaMessage(
          expectedPatientId: patientId,
          expectedSessionEpoch: expectedSessionEpoch,
        );
      }
    });
  }

  /// Verifies whether Primary Consilium is completed for [resolvedCycleId]
  /// before allowing bounded post_primary_init waiting or initial_greeting fallback.
  Future<bool> _isPrimaryConsiliumCompletedForCycle({
    required AegisApiClient apiClient,
    required VaultService? vault,
    required String patientId,
    required String resolvedCycleId,
    required int initialVaultEpoch,
    required bool Function() isLoadFenceIntact,
  }) async {
    final localCycle = vault?.consiliumCycleId?.trim();
    if (vault != null &&
        vault.isConsiliumCompleted &&
        (resolvedCycleId.isEmpty ||
            localCycle == null ||
            localCycle.isEmpty ||
            localCycle == resolvedCycleId)) {
      return true;
    }

    final status = await apiClient.getCascadeStatus();
    if (!isLoadFenceIntact()) {
      return false;
    }

    final statusPatient = status.patientId.trim();
    if (statusPatient.isNotEmpty && statusPatient != patientId) {
      return false;
    }

    final statusCycle = status.activeCycleId?.trim() ?? '';
    if (status.hasActiveCycle && statusCycle.isNotEmpty) {
      vault?.reconcileServerRoutineQuestionUnread(
        cycleId: statusCycle,
        hasUnansweredRoutineQuestion: status.hasUnansweredRoutineQuestion,
        activeRoutineQuestionId: status.activeRoutineQuestionId,
        expectedPatientId: patientId,
        expectedSessionEpoch: initialVaultEpoch,
      );
      vault?.reconcileServerCuratorMessageUnread(
        cycleId: statusCycle,
        latestCuratorMessageId: status.latestCuratorMessageId,
        expectedPatientId: patientId,
        expectedSessionEpoch: initialVaultEpoch,
      );
    }

    if (!status.hasActiveCycle || !status.isPrimaryConsiliumCompleted) {
      return false;
    }
    if (resolvedCycleId.isNotEmpty &&
        statusCycle.isNotEmpty &&
        statusCycle != resolvedCycleId) {
      return false;
    }
    return true;
  }

  /// Loads conversational history from server for authenticated patient.
  /// Uses a single bounded flow for BOTH Initial and Neo cycles:
  /// 1. Fetch history; if non-empty, render with 0 POST initial_greeting.
  /// 2. If empty, verify Primary Consilium is completed (never fire prematurely).
  /// 3. Wait up to 3 bounded additional history checks (~1500 ms each) for
  ///    server-side `POST_PRIMARY_INIT` without infinite spinners.
  /// 4. If still empty, run single-flight fallback `POST initial_greeting` with
  ///    canonical key `athena_init_greeting_${cycleId}`.
  /// 5. On 409 in-flight or network/server errors, stay non-blocking with manual RELOAD.
  /// Strictly enforces patientId, cycleId, and sessionEpoch fencing throughout.
  Future<void> _loadChatHistoryAndInitialize({
    String? targetChatId,
    bool allowStaleChat404Fallback = true,
  }) async {
    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();
    final timeService = _resolveTimeService();

    if (auth == null || !auth.isAuthenticated) {
      if (mounted) {
        setState(() {
          _isInitializing = false;
          _errorMessage = "Authentication required. Please pair your device.";
        });
      }
      return;
    }

    final patientId = auth.confirmedAttributionPatientId;
    if (patientId == null) {
      if (mounted) {
        setState(() {
          _isInitializing = false;
          _errorMessage = "Active patient attribution not found.";
        });
      }
      return;
    }

    final String? requestedChatId =
        (targetChatId != null && targetChatId.trim().isNotEmpty)
            ? targetChatId.trim()
            : ((_selectedChatId != null && _selectedChatId!.trim().isNotEmpty)
                ? _selectedChatId!.trim()
                : null);

    final epoch = ++_chatEpoch;
    final int initialVaultEpoch = vault?.sessionEpoch ?? 0;
    final String? initialVaultCycleId = vault?.consiliumCycleId?.trim();

    bool isLoadFenceIntact() =>
        mounted &&
        _chatEpoch == epoch &&
        auth.confirmedAttributionPatientId == patientId &&
        (vault == null ||
            (vault.sessionEpoch == initialVaultEpoch &&
                vault.activePatientId == patientId &&
                vault.consiliumCycleId?.trim() == initialVaultCycleId));

    // Show cached messages and any persisted pending message from encrypted Vault first
    if (vault != null) {
      final cached = vault.getCuratorChatHistory(chatId: requestedChatId);
      final restoredPending = _restorePendingFromVault(
        vault: vault,
        patientId: patientId,
        cycleId: _activeServerCycleId,
        chatId: requestedChatId,
      );
      if (cached.isNotEmpty) {
        setState(() {
          _messages = List.from(cached);
          _isInitializing = false;
          _errorMessage = restoredPending != null
              ? _pendingBannerMessageFor(restoredPending)
              : null;
        });
        _scrollToBottom();
      } else {
        setState(() {
          _messages = [];
          _isInitializing = true;
          _errorMessage = restoredPending != null
              ? _pendingBannerMessageFor(restoredPending)
              : null;
        });
      }
    } else {
      setState(() {
        _isInitializing = true;
        _errorMessage = null;
      });
    }

    final apiClient = _resolveApiClient();

    try {
      final historyResponse = await apiClient.getAthenaHistory(
        chatId: requestedChatId,
      );

      if (!isLoadFenceIntact()) {
        return;
      }

      String resolvedCycleId = historyResponse.cycleId.trim().isNotEmpty
          ? historyResponse.cycleId.trim()
          : (vault?.consiliumCycleId?.trim() ?? '');
      _activeServerCycleId = resolvedCycleId.isNotEmpty ? resolvedCycleId : null;

      _applyHistoryMetadata(
        historyResponse,
        requestedChatId: requestedChatId,
        vault: vault,
        patientId: patientId,
      );

      // If opened without an explicit thread selection (even when Vault cached a prior
      // weekly chat_id) while an active Emergency/Mode 2 thread exists, automatically
      // switch into the active Emergency thread so red Emergency UI & thread messages render cleanly.
      if (!_hasExplicitThreadSelection &&
          _activeEmergencyChatId != null &&
          _activeEmergencyChatId!.isNotEmpty &&
          _selectedChatId != _activeEmergencyChatId) {
        _selectedChatId = _activeEmergencyChatId;
        _selectedChatType = 'emergency';
        _hasExplicitThreadSelection = true;
        _syncSelectedThreadFieldsFromThreadsList();
        return _loadChatHistoryAndInitialize(
          targetChatId: _activeEmergencyChatId,
          allowStaleChat404Fallback: false,
        );
      }

      final String? effectiveChatId = _selectedChatId ?? requestedChatId;

      if (historyResponse.messages.isNotEmpty) {
        final serverMessages = historyResponse.messages
            .map((m) => {
                  'sender': m.sender,
                  'text': m.text,
                  if (m.messageId != null && m.messageId!.trim().isNotEmpty)
                    'message_id': m.messageId!.trim(),
                  if (m.chatId != null && m.chatId!.trim().isNotEmpty)
                    'chat_id': m.chatId!.trim(),
                  if (m.episodeId != null && m.episodeId!.trim().isNotEmpty)
                    'episode_id': m.episodeId!.trim(),
                })
            .toList();
        final displayedCuratorIds =
            _extractConfirmedCuratorMessageIds(historyResponse.messages);

        vault?.syncCuratorChatHistory(
          serverMessages,
          cycleId: historyResponse.cycleId,
          chatId: effectiveChatId,
          expectedPatientId: patientId,
        );

        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          cycleId: _activeServerCycleId,
          chatId: effectiveChatId,
        );

        setState(() {
          _messages = vault != null
              ? List.from(vault.getCuratorChatHistory(chatId: effectiveChatId))
              : List.from(serverMessages);
          _isInitializing = false;
          _errorMessage = restoredPending != null
              ? _pendingBannerMessageFor(restoredPending)
              : null;
        });
        _scrollToBottom();
        _confirmDisplayedMessagesSeenPostFrame(
          vault: vault,
          patientId: patientId,
          cycleId: resolvedCycleId,
          expectedSessionEpoch: initialVaultEpoch,
          displayedCuratorMessageIds: displayedCuratorIds,
          isFenceIntact: isLoadFenceIntact,
        );
      } else {
        // If viewing an archived read-only thread, an emergency thread, or a subsequent
        // weekly thread (Week 2+) and its server history is empty, render empty thread
        // without polling or posting initial_greeting.
        final bool isSubsequentWeeklyThread =
            (_selectedThreadRecord?.weekNumber != null &&
                _selectedThreadRecord!.weekNumber! > 1) ||
            (historyResponse.activeWeeklyWeekNumber != null &&
                historyResponse.activeWeeklyWeekNumber! > 1 &&
                effectiveChatId == historyResponse.activeWeeklyChatId) ||
            _threads.where((t) => t.isWeekly).length > 1;

        if (_isSelectedThreadReadOnly ||
            _isSelectedThreadEmergency ||
            isSubsequentWeeklyThread) {
          if (effectiveChatId != null &&
              (vault?.getCuratorChatHistory(chatId: effectiveChatId).isEmpty ??
                  true)) {
            vault?.syncCuratorChatHistory(
              const <Map<String, String>>[],
              cycleId: historyResponse.cycleId,
              chatId: effectiveChatId,
              expectedPatientId: patientId,
            );
          }
          final restoredPending = _restorePendingFromVault(
            vault: vault,
            patientId: patientId,
            cycleId: _activeServerCycleId,
            chatId: effectiveChatId,
          );
          setState(() {
            _messages = vault != null
                ? List.from(
                    vault.getCuratorChatHistory(chatId: effectiveChatId),
                  )
                : [];
            _isInitializing = false;
            _errorMessage = restoredPending != null
                ? _pendingBannerMessageFor(restoredPending)
                : null;
          });
          return;
        }

        // If server history is empty, check if local vault already has messages for THIS cycle
        final currentConsiliumCycle = vault?.consiliumCycleId?.trim();
        final isCycleMatch =
            currentConsiliumCycle == null ||
            currentConsiliumCycle.isEmpty ||
            resolvedCycleId.isEmpty ||
            currentConsiliumCycle == resolvedCycleId;
        final localHistory =
            (isCycleMatch
                ? vault?.getCuratorChatHistory(chatId: effectiveChatId)
                : null) ??
            [];
        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          cycleId: _activeServerCycleId,
          chatId: effectiveChatId,
        );
        if (localHistory.isNotEmpty) {
          setState(() {
            _messages = List.from(localHistory);
            _isInitializing = false;
            _errorMessage = restoredPending != null
                ? _pendingBannerMessageFor(restoredPending)
                : null;
          });
          _scrollToBottom();
          return;
        }

        // Guard: Never start bounded waiting or fallback initial_greeting before Primary Consilium is completed
        final primaryCompleted = await _isPrimaryConsiliumCompletedForCycle(
          apiClient: apiClient,
          vault: vault,
          patientId: patientId,
          resolvedCycleId: resolvedCycleId,
          initialVaultEpoch: initialVaultEpoch,
          isLoadFenceIntact: isLoadFenceIntact,
        );
        if (!isLoadFenceIntact()) {
          return;
        }
        if (!primaryCompleted) {
          setState(() {
            _isInitializing = false;
            _errorMessage = restoredPending != null
                ? _pendingBannerMessageFor(restoredPending)
                : 'Primary Consilium is not yet completed. Complete Primary Consilium to start Athena chat.';
          });
          return;
        }

        // Unified bounded wait for BOTH Initial and Neo cycles:
        // Perform at most 3 additional history checks spaced by ~1500ms for server POST_PRIMARY_INIT.
        for (int attempt = 1;
            attempt <= CuratorChatScreen.maxPostPrimaryInitHistoryChecks;
            attempt++) {
          await Future<void>.delayed(widget.initialGreetingPollDelay);
          if (!isLoadFenceIntact()) {
            return;
          }

          final polledHistory = await apiClient.getAthenaHistory(
            chatId: effectiveChatId,
          );
          if (!isLoadFenceIntact()) {
            return;
          }

          final polledCycle = polledHistory.cycleId.trim();
          if (resolvedCycleId.isNotEmpty &&
              polledCycle.isNotEmpty &&
              polledCycle != resolvedCycleId) {
            setState(() {
              _isInitializing = false;
              _errorMessage =
                  'Active medical cycle changed while waiting for greeting. Tap RELOAD to refresh.';
            });
            return;
          }
          if (resolvedCycleId.isEmpty && polledCycle.isNotEmpty) {
            resolvedCycleId = polledCycle;
            _activeServerCycleId = resolvedCycleId;
          }

          _applyHistoryMetadata(
            polledHistory,
            requestedChatId: effectiveChatId,
            vault: vault,
            patientId: patientId,
          );

          if (polledHistory.messages.isNotEmpty) {
            final serverMessages = polledHistory.messages
                .map((m) => {
                      'sender': m.sender,
                      'text': m.text,
                      if (m.messageId != null && m.messageId!.trim().isNotEmpty)
                        'message_id': m.messageId!.trim(),
                      if (m.chatId != null && m.chatId!.trim().isNotEmpty)
                        'chat_id': m.chatId!.trim(),
                    })
                .toList();
            final displayedCuratorIds =
                _extractConfirmedCuratorMessageIds(polledHistory.messages);

            vault?.syncCuratorChatHistory(
              serverMessages,
              cycleId: polledHistory.cycleId,
              chatId: _selectedChatId ?? effectiveChatId,
              expectedPatientId: patientId,
            );

            final postPollPending = _restorePendingFromVault(
              vault: vault,
              patientId: patientId,
              cycleId: _activeServerCycleId,
              chatId: _selectedChatId ?? effectiveChatId,
            );

            setState(() {
              _messages = vault != null
                  ? List.from(
                      vault.getCuratorChatHistory(
                        chatId: _selectedChatId ?? effectiveChatId,
                      ),
                    )
                  : List.from(serverMessages);
              _isInitializing = false;
              _errorMessage = postPollPending != null
                  ? _pendingBannerMessageFor(postPollPending)
                  : null;
            });
            _scrollToBottom();
            _confirmDisplayedMessagesSeenPostFrame(
              vault: vault,
              patientId: patientId,
              cycleId: resolvedCycleId,
              expectedSessionEpoch: initialVaultEpoch,
              displayedCuratorMessageIds: displayedCuratorIds,
              isFenceIntact: isLoadFenceIntact,
            );
            return;
          }
        }

        // Re-check local Vault right before issuing fallback in case a parallel screen
        // already persisted the greeting for this exact cycle.
        final postWaitLocal =
            (isCycleMatch
                ? vault?.getCuratorChatHistory(chatId: effectiveChatId)
                : null) ??
            [];
        if (postWaitLocal.isNotEmpty) {
          setState(() {
            _messages = List.from(postWaitLocal);
            _isInitializing = false;
            _errorMessage = restoredPending != null
                ? _pendingBannerMessageFor(restoredPending)
                : null;
          });
          _scrollToBottom();
          return;
        }

        if (resolvedCycleId.isEmpty) {
          setState(() {
            _isInitializing = false;
            _errorMessage =
                'Unable to identify active medical cycle for Athena greeting. Tap RELOAD to try again.';
          });
          return;
        }

        // Bounded wait exhausted without server POST_PRIMARY_INIT greeting:
        // Send single-flight fallback POST initial_greeting using canonical server key.
        final greetingKey =
            CuratorChatScreen.buildCanonicalInitialGreetingKey(resolvedCycleId);
        final opKey = '${patientId.trim()}::$resolvedCycleId';

        final Future<AthenaChatResponse> greetingFuture =
            _inFlightInitialGreetingFutures.putIfAbsent(opKey, () {
          final greetingRequest = AthenaChatRequest.createTurn(
            eventType: 'initial_greeting',
            idempotencyKey: greetingKey,
            sprintDay: vault?.getAthenaSprintDay() ?? 1,
            chatId: _selectedChatId,
          );
          late final Future<AthenaChatResponse> created;
          created = apiClient.sendAthenaMessage(greetingRequest).whenComplete(() {
            if (identical(_inFlightInitialGreetingFutures[opKey], created)) {
              _inFlightInitialGreetingFutures.remove(opKey);
            }
          });
          return created;
        });

        final greetingResponse = await greetingFuture;

        if (!isLoadFenceIntact()) {
          return;
        }

        final respCycle = greetingResponse.cycleId.trim();
        if (respCycle.isNotEmpty && respCycle != resolvedCycleId) {
          setState(() {
            _isInitializing = false;
            _errorMessage =
                'Active medical cycle changed before greeting confirmation. Tap RELOAD to refresh.';
          });
          return;
        }

        if (greetingResponse.reply.trim().isEmpty) {
          setState(() {
            _isInitializing = false;
            _errorMessage =
                'Athena greeting was not confirmed by server. Tap RELOAD to check again.';
          });
          return;
        }

        if (greetingResponse.quotaStatus != null) {
          _quotaStatus = greetingResponse.quotaStatus;
          vault?.updateAthenaDailyQuotaStatus(
            greetingResponse.quotaStatus!,
            expectedPatientId: patientId,
          );
        }

        final greetingMsgId = greetingResponse.messageId.trim();
        final initialMsg = {
          'sender': 'curator',
          'text': greetingResponse.reply,
          if (greetingMsgId.isNotEmpty) 'message_id': greetingMsgId,
          'chat_id': ?_selectedChatId,
        };
        if (vault != null) {
          final existingHistory =
              vault.getCuratorChatHistory(chatId: _selectedChatId);
          final alreadySaved = existingHistory.isNotEmpty &&
              existingHistory.last['sender'] == 'curator' &&
              existingHistory.last['text'] == greetingResponse.reply;
          if (!alreadySaved) {
            vault.saveCuratorChatMessage(
              initialMsg,
              chatId: _selectedChatId,
            );
          }
          final nowMs = timeService != null
              ? timeService.now.millisecondsSinceEpoch
              : DateTime.now().millisecondsSinceEpoch;
          vault.updateAthenaLastPromptTime(nowMs);
        }

        setState(() {
          _messages = vault != null
              ? List.from(vault.getCuratorChatHistory(chatId: _selectedChatId))
              : [initialMsg];
          _isInitializing = false;
          _errorMessage = null;
        });
        _scrollToBottom();
        _confirmDisplayedMessagesSeenPostFrame(
          vault: vault,
          patientId: patientId,
          cycleId: resolvedCycleId,
          expectedSessionEpoch: initialVaultEpoch,
          displayedCuratorMessageIds:
              greetingMsgId.isNotEmpty ? [greetingMsgId] : const [],
          explicitQuestionId: greetingResponse.questionId,
          isFenceIntact: isLoadFenceIntact,
        );

        if (greetingResponse.emergencyTrigger) {
          _showEmergencyModal();
        }
      }
    } on AegisConflictException catch (e) {
      if (isLoadFenceIntact()) {
        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          cycleId: _activeServerCycleId,
          chatId: requestedChatId,
        );
        setState(() {
          _isInitializing = false;
          if (e.isAthenaWeeklyRolloverPending) {
            _weeklyRolloverPending = true;
            _weeklyRolloverStatus =
                e.weeklyRolloverStatus ?? 'weekly_consilium_in_progress';
          }
          if (restoredPending != null) {
            _errorMessage = _pendingBannerMessageFor(restoredPending);
          } else if (e.isAthenaChatInFlight) {
            _errorMessage =
                'Athena is currently preparing your greeting on the server. Tap RELOAD in a moment to check again.';
          } else if (_messages.isEmpty) {
            _errorMessage = e.message;
          }
        });
      }
    } on AegisForbiddenException catch (e) {
      if (isLoadFenceIntact()) {
        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: requestedChatId,
        );
        setState(() {
          _isInitializing = false;
          _errorMessage = restoredPending != null
              ? _pendingBannerMessageFor(restoredPending)
              : "Access denied: session lacks required chat:read scope (${e.message}).";
        });
      }
    } on AegisTimeoutException catch (_) {
      if (isLoadFenceIntact()) {
        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: requestedChatId,
        );
        setState(() {
          _isInitializing = false;
          if (restoredPending != null) {
            _errorMessage = _pendingBannerMessageFor(restoredPending);
          } else if (_messages.isEmpty) {
            _errorMessage = "Request timed out while loading conversation history.";
          }
        });
      }
    } on AegisNetworkException catch (e) {
      if (isLoadFenceIntact()) {
        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: requestedChatId,
        );
        setState(() {
          _isInitializing = false;
          if (restoredPending != null) {
            _errorMessage = _pendingBannerMessageFor(restoredPending);
          } else if (_messages.isEmpty) {
            _errorMessage = "Network connection failed: ${e.message}";
          }
        });
      }
    } on AegisApiException catch (e) {
      if (isLoadFenceIntact()) {
        // ISSUE-01: If requestedChatId is stale (e.g. from a previous Neo Cycle) and the server
        // returns 404 Not Found, clear the stale chat selection, refresh threads, and load the
        // authoritative active chat of the current cycle (at most once to prevent loops).
        if (allowStaleChat404Fallback &&
            requestedChatId != null &&
            (e.statusCode == 404 || e is AegisCycleNotFoundException)) {
          vault?.setSelectedAthenaChatId(
            null,
            expectedPatientId: patientId,
          );
          setState(() {
            _selectedChatId = null;
            _selectedChatType = null;
            _selectedThreadStatus = null;
            _selectedEpisodeId = null;
            _messages = [];
          });
          await _refreshThreadsAndQuotaBestEffort(
            apiClient: apiClient,
            vault: vault,
            patientId: patientId,
            isFenceIntact: isLoadFenceIntact,
            forceThreads: true,
          );
          if (!isLoadFenceIntact()) return;
          await _loadChatHistoryAndInitialize(
            targetChatId: null,
            allowStaleChat404Fallback: false,
          );
          return;
        }

        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: requestedChatId,
        );
        setState(() {
          _isInitializing = false;
          if (restoredPending != null) {
            _errorMessage = _pendingBannerMessageFor(restoredPending);
          } else if (_messages.isEmpty) {
            _errorMessage = e.message;
          }
        });
      }
    } catch (e) {
      if (isLoadFenceIntact()) {
        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: requestedChatId,
        );
        setState(() {
          _isInitializing = false;
          if (restoredPending != null) {
            _errorMessage = _pendingBannerMessageFor(restoredPending);
          } else if (_messages.isEmpty) {
            _errorMessage = "Error loading chat: $e";
          }
        });
      }
    }
  }

  /// Sends a new user message via server chat API.
  /// Always allocates an independent operation identity (clientMessageId + UUID v4 idempotencyKey)
  /// persisted in encrypted Vault BEFORE dispatching the HTTP request.
  Future<void> _sendMessage() async {
    final text = _textController.text.trim();
    if (text.isEmpty || _isSending) return;

    if (_isSelectedThreadReadOnly) {
      setState(() {
        _errorMessage =
            'This chat is archived and read-only. Switch to an active chat to send a message.';
      });
      return;
    }

    final auth = _resolveAuthManager();
    if (auth == null || !auth.isAuthenticated) {
      setState(() {
        _errorMessage = "Authentication required. Please pair your device.";
      });
      return;
    }

    final patientId = auth.confirmedAttributionPatientId;
    if (patientId == null) {
      setState(() {
        _errorMessage = "Active patient attribution not found.";
      });
      return;
    }

    final vault = _resolveVaultService();
    final existingPending = _restorePendingFromVault(
      vault: vault,
      patientId: patientId,
      cycleId: _activeServerCycleId,
      chatId: _selectedChatId,
    );
    if (existingPending != null) {
      setState(() {
        _errorMessage =
            'You have an undelivered message. Tap RETRY to safely complete it before sending a new one.';
      });
      return;
    }

    final int initialVaultEpoch = vault?.sessionEpoch ?? 0;

    setState(() {
      _isSending = true;
      _errorMessage = null;
    });
    _textController.clear();

    PendingAthenaChatMessage pending;
    if (vault != null) {
      final created = await vault.beginPendingAthenaChatMessage(
        patientId: patientId,
        cycleId: _activeServerCycleId ?? vault.consiliumCycleId,
        chatId: _selectedChatId,
        episodeId: _selectedEpisodeId,
        text: text,
      );
      if (!mounted ||
          auth.confirmedAttributionPatientId != patientId ||
          vault.sessionEpoch != initialVaultEpoch ||
          vault.activePatientId != patientId ||
          created == null) {
        if (mounted) {
          setState(() {
            _isSending = false;
          });
        }
        return;
      }
      pending = created;
      setState(() {
        _activePendingMessage = pending;
        _messages = List.from(
          vault.getCuratorChatHistory(chatId: _selectedChatId),
        );
      });
    } else {
      final nowIso = DateTime.now().toUtc().toIso8601String();
      pending = PendingAthenaChatMessage(
        patientId: patientId,
        cycleId: _activeServerCycleId,
        chatId: _selectedChatId,
        episodeId: _selectedEpisodeId,
        clientMessageId: 'cmsg_${AthenaChatRequest.generateUuidV4()}',
        idempotencyKey: AthenaChatRequest.generateUuidV4(),
        createdAtUtc: nowIso,
        updatedAtUtc: nowIso,
        state: 'sending',
      );
      _ephemeralPendingText = text;
      setState(() {
        _activePendingMessage = pending;
        _messages = [
          ..._messages,
          {
            'sender': 'user',
            'text': text,
            'client_message_id': pending.clientMessageId,
            'delivery_status': 'pending',
            'chat_id': ?_selectedChatId,
          },
        ];
      });
    }
    _scrollToBottom();

    await _executeSendTurn(
      patientId: patientId,
      pending: pending,
      text: text,
    );
  }

  /// Retries sending the persisted pending message using its EXACT ORIGINAL
  /// `clientMessageId`, `idempotencyKey`, and saved payload text.
  /// Strictly guards against concurrent/rapid duplicate RETRY taps.
  Future<void> _retryPendingMessage() async {
    if (_isSending) return;

    final auth = _resolveAuthManager();
    if (auth == null ||
        !auth.isAuthenticated ||
        auth.confirmedAttributionPatientId == null) {
      setState(() {
        _errorMessage = "Authentication required. Please pair your device.";
      });
      return;
    }

    final patientId = auth.confirmedAttributionPatientId!;
    final vault = _resolveVaultService();
    final pending = _restorePendingFromVault(
      vault: vault,
      patientId: patientId,
      cycleId: _activeServerCycleId,
      chatId: _selectedChatId,
    );
    if (pending == null) return;

    final String? originalText = vault != null
        ? vault.resolvePendingAthenaMessageText(pending)
        : _ephemeralPendingText;
    if (originalText == null || originalText.trim().isEmpty) {
      setState(() {
        _errorMessage = "Unable to recover pending message text from secure storage.";
      });
      return;
    }

    // Lock synchronously BEFORE any await so 10 rapid taps produce exactly 1 HTTP turn
    setState(() {
      _isSending = true;
      _errorMessage = null;
    });

    final int initialVaultEpoch = vault?.sessionEpoch ?? 0;

    if (vault != null) {
      await vault.updatePendingAthenaChatMessageState(
        clientMessageId: pending.clientMessageId,
        expectedPatientId: patientId,
        state: 'sending',
        clearLastError: true,
        cycleId: _activeServerCycleId,
        chatId: _selectedChatId,
        episodeId: _selectedEpisodeId,
        incrementRetryCount: true,
      );
      if (!mounted ||
          auth.confirmedAttributionPatientId != patientId ||
          vault.sessionEpoch != initialVaultEpoch ||
          vault.activePatientId != patientId) {
        return;
      }
      _activePendingMessage =
          vault.getPendingAthenaChatMessageForCycle(
            expectedPatientId: patientId,
            cycleId: _activeServerCycleId,
            chatId: _selectedChatId,
          ) ??
          pending;
    }

    await _executeSendTurn(
      patientId: patientId,
      pending: _activePendingMessage ?? pending,
      text: originalText,
    );
  }

  Future<void> _executeSendTurn({
    required String patientId,
    required PendingAthenaChatMessage pending,
    required String text,
  }) async {
    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();
    final apiClient = _resolveApiClient();
    final timeService = _resolveTimeService();

    final epoch = ++_chatEpoch;
    final int initialVaultEpoch = vault?.sessionEpoch ?? 0;

    bool isVaultAttributionIntact() =>
        auth?.confirmedAttributionPatientId == patientId &&
        (vault == null ||
            (vault.sessionEpoch == initialVaultEpoch &&
                vault.activePatientId == patientId));

    bool isUiFenceIntact() =>
        mounted && _chatEpoch == epoch && isVaultAttributionIntact();

    final String? turnChatId = pending.chatId ?? _selectedChatId;
    final String? turnEpisodeId = pending.episodeId ?? _selectedEpisodeId;

    try {
      final request = AthenaChatRequest.createTurn(
        message: text,
        eventType: 'user_message',
        idempotencyKey: pending.idempotencyKey,
        sprintDay: vault?.getAthenaSprintDay() ?? 1,
        chatId: turnChatId,
        episodeId: turnEpisodeId,
      );

      final response = await apiClient.sendAthenaMessage(request);

      // Strict attribution & epoch fence check: never leak response across patients
      if (!isVaultAttributionIntact()) {
        return;
      }

      // Cycle isolation guard: reject response if cycle changed while in-flight
      final respCycle = response.cycleId.trim();
      if (pending.cycleId != null &&
          pending.cycleId!.isNotEmpty &&
          respCycle.isNotEmpty &&
          pending.cycleId != respCycle) {
        if (isUiFenceIntact()) {
          setState(() {
            _isSending = false;
            _errorMessage =
                'Active medical cycle changed before message confirmation. Old cycle message was not moved.';
          });
        }
        return;
      }

      final String? resolvedResponseChatId =
          (response.chatId != null && response.chatId!.trim().isNotEmpty)
              ? response.chatId!.trim()
              : turnChatId;

      if (response.quotaStatus != null) {
        vault?.updateAthenaDailyQuotaStatus(
          response.quotaStatus!,
          expectedPatientId: patientId,
        );
      }

      final bool isEmergencyBypassTurn =
          response.emergencyTrigger ||
          response.emergencyTransitionRequired ||
          response.messageIntents.contains('emergency');

      // ISSUE-03: If the server rejected a non-emergency message due to daily quota exhaustion
      // (`quota_exceeded == true`), do NOT complete/save the turn as `sent`!
      // Discard the temporary pending bubble, restore the patient's text to the input field,
      // update quota state, and display the server's explanation.
      if (response.quotaExceeded && !isEmergencyBypassTurn) {
        if (vault != null) {
          await vault.discardPendingAthenaChatMessage(
            clientMessageId: pending.clientMessageId,
            expectedPatientId: patientId,
            chatId: turnChatId,
          );
        }
        if (!isUiFenceIntact()) {
          return;
        }
        if (_textController.text.trim().isEmpty) {
          _textController.text = text;
        }
        setState(() {
          if (response.quotaStatus != null) {
            _quotaStatus = response.quotaStatus;
          }
          _lastTurnConsumedFreeFirstAnswer = false;
          _lastTurnEmergencyBypassedQuota = false;
          _activePendingMessage = null;
          _ephemeralPendingText = null;
          _isSending = false;
          _messages = vault != null
              ? List.from(
                  vault.getCuratorChatHistory(chatId: _selectedChatId),
                )
              : _messages
                  .where(
                    (m) => m['client_message_id'] != pending.clientMessageId,
                  )
                  .toList();
          _errorMessage = response.reply.trim().isNotEmpty
              ? response.reply.trim()
              : 'Daily regular message limit reached (5/5). Emergency help remains available 24/7.';
        });
        return;
      }

      final nowMs = timeService != null
          ? timeService.now.millisecondsSinceEpoch
          : DateTime.now().millisecondsSinceEpoch;

      bool persisted = true;
      if (vault != null) {
        persisted = await vault.completePendingAthenaChatMessage(
          clientMessageId: pending.clientMessageId,
          expectedPatientId: patientId,
          replyText: response.reply,
          serverMessageId: response.messageId,
          cycleId: respCycle.isNotEmpty ? respCycle : pending.cycleId,
          chatId: resolvedResponseChatId,
          episodeId: response.episodeId ?? turnEpisodeId,
          lastPromptTimeMs: nowMs,
        );
      }

      if (!isUiFenceIntact()) {
        return;
      }

      if (response.quotaStatus != null) {
        _quotaStatus = response.quotaStatus;
      }
      _lastTurnConsumedFreeFirstAnswer = response.freeFirstAnswerApplied;
      _lastTurnEmergencyBypassedQuota = isEmergencyBypassTurn;

      if (!persisted) {
        setState(() {
          _isSending = false;
          _errorMessage =
              'Failed to securely persist Athena response. Tap RETRY to recover safely.';
        });
        return;
      }

      _activePendingMessage = null;
      _ephemeralPendingText = null;
      if (respCycle.isNotEmpty) {
        _activeServerCycleId = respCycle;
        _trackedCycleId = respCycle;
      }
      if (resolvedResponseChatId != null && resolvedResponseChatId.isNotEmpty) {
        _selectedChatId ??= resolvedResponseChatId;
      }
      if (response.chatType != null && response.chatType!.trim().isNotEmpty) {
        _selectedChatType = response.chatType!.trim();
      }
      _syncSelectedThreadFieldsFromThreadsList();

      final replyMsgId = response.messageId.trim();
      final curatorMsg = {
        'sender': 'curator',
        'text': response.reply,
        if (replyMsgId.isNotEmpty) 'message_id': replyMsgId,
        'chat_id': ?resolvedResponseChatId,
      };

      setState(() {
        _messages = vault != null
            ? List.from(
                vault.getCuratorChatHistory(chatId: _selectedChatId),
              )
            : [..._messages, curatorMsg];
        _isSending = false;
        _errorMessage = null;
      });
      _scrollToBottom();

      // C3-C2.2: Mark Athena's confirmed reply as seen right after displaying it in
      // the open chat so returning to Atlas does not falsely treat it as unread.
      final effectiveReplyCycle =
          respCycle.isNotEmpty ? respCycle : (pending.cycleId ?? _activeServerCycleId);
      final hasReplyQuestionId =
          response.questionId != null && response.questionId!.trim().isNotEmpty;
      _confirmDisplayedMessagesSeenPostFrame(
        vault: vault,
        patientId: patientId,
        cycleId: effectiveReplyCycle,
        expectedSessionEpoch: initialVaultEpoch,
        displayedCuratorMessageIds:
            replyMsgId.isNotEmpty ? [replyMsgId] : const [],
        explicitQuestionId: response.questionId,
        allowRoutineQuestionMark: hasReplyQuestionId,
        clearLocalUnread: false,
        isFenceIntact: isUiFenceIntact,
      );

      // C3-B / C4-A: Automatic 5-second transition to Emergency Chat per AthenaEmergencyTransitionContract
      final AthenaEmergencyTransitionContract? transitionContract =
          response.emergencyTransition ??
              ((response.emergencyTransitionRequired &&
                      response.targetChatId != null &&
                      response.targetChatId!.trim().isNotEmpty)
                  ? AthenaEmergencyTransitionContract(
                      emergencyTransitionRequired: true,
                      targetChatId: response.targetChatId!.trim(),
                      episodeId: response.episodeId ?? '',
                      delaySeconds: response.delaySeconds ?? 5,
                      sourceChatId:
                          response.sourceChatId ?? (turnChatId ?? ''),
                      transferMessageId:
                          response.transferMessageId ?? response.messageId,
                      immediateEmergencyGuidance:
                          response.emergencyNotice ?? response.reply,
                    )
                  : null);

      if (transitionContract != null &&
          transitionContract.emergencyTransitionRequired &&
          transitionContract.targetChatId.trim().isNotEmpty) {
        _startEmergencyTransitionCountdown(
          transitionContract,
          immediateGuidance: transitionContract.immediateEmergencyGuidance ??
              response.emergencyNotice ??
              response.reply,
        );
      } else if (response.emergencyTrigger) {
        _showEmergencyModal();
      }
    } on AegisConflictException catch (e) {
      if (e.isAthenaChatArchivedReadOnly) {
        final String? archivedChatId =
            (e.chatId != null && e.chatId!.trim().isNotEmpty)
                ? e.chatId!.trim()
                : turnChatId;
        if (isVaultAttributionIntact()) {
          await vault?.discardPendingAthenaChatMessage(
            clientMessageId: pending.clientMessageId,
            expectedPatientId: patientId,
            chatId: turnChatId,
          );
        }
        if (isUiFenceIntact()) {
          // ISSUE-04 & ISSUE-05: Preserve the user's message text in the input field so it is
          // never lost when a weekly thread archives after rollover; sync thread status in
          // `_threads` and VaultService; and refresh threads to discover the new `activeWeeklyChatId`.
          if (_textController.text.trim().isEmpty) {
            _textController.text = text;
          }
          if (archivedChatId != null && archivedChatId.isNotEmpty) {
            for (int i = 0; i < _threads.length; i++) {
              if (_threads[i].chatId == archivedChatId) {
                _threads[i] = _threads[i].copyWith(
                  status: 'archived_read_only',
                );
              }
            }
          }
          setState(() {
            if (archivedChatId == null ||
                _selectedChatId == null ||
                archivedChatId == _selectedChatId) {
              _selectedThreadStatus = 'archived_read_only';
            }
            _activePendingMessage = null;
            _ephemeralPendingText = null;
            _isSending = false;
            _messages = vault != null
                ? List.from(
                    vault.getCuratorChatHistory(chatId: _selectedChatId),
                  )
                : _messages
                    .where(
                      (m) => m['client_message_id'] != pending.clientMessageId,
                    )
                    .toList();
            _errorMessage = e.message;
          });
          vault?.syncAthenaChatThreads(
            threads: _threads,
            cycleId: _activeServerCycleId,
            activeWeeklyChatId: _activeWeeklyChatId,
            activeEmergencyChatId: _activeEmergencyChatId,
            weeklyRolloverPending: _weeklyRolloverPending,
            weeklyRolloverStatus: _weeklyRolloverStatus,
            quotaStatus: _quotaStatus,
            selectedChatId: _selectedChatId,
            expectedPatientId: patientId,
          );
          await _refreshThreadsAndQuotaBestEffort(
            apiClient: apiClient,
            vault: vault,
            patientId: patientId,
            isFenceIntact: isUiFenceIntact,
            forceThreads: true,
          );
          if (isUiFenceIntact() &&
              _activeWeeklyChatId != null &&
              _activeWeeklyChatId != _selectedChatId) {
            setState(() {
              _errorMessage =
                  '${e.message} Your message text has been preserved — tap ACTIVE CHAT to switch to the new weekly chat and send it.';
            });
          }
        }
        return;
      }

      if (e.isAthenaWeeklyRolloverPending) {
        final errMsg = e.message;
        if (isVaultAttributionIntact()) {
          await vault?.updatePendingAthenaChatMessageState(
            clientMessageId: pending.clientMessageId,
            expectedPatientId: patientId,
            state: 'retry_ready',
            lastError: errMsg,
          );
        }
        if (isUiFenceIntact()) {
          _restorePendingFromVault(
            vault: vault,
            patientId: patientId,
            chatId: _selectedChatId,
          );
          setState(() {
            _weeklyRolloverPending = true;
            _weeklyRolloverStatus =
                e.weeklyRolloverStatus ?? 'weekly_consilium_in_progress';
            _isSending = false;
            _errorMessage = errMsg;
          });
          vault?.syncAthenaChatThreads(
            threads: _threads,
            cycleId: _activeServerCycleId,
            activeWeeklyChatId: _activeWeeklyChatId,
            activeEmergencyChatId: _activeEmergencyChatId,
            weeklyRolloverPending: _weeklyRolloverPending,
            weeklyRolloverStatus: _weeklyRolloverStatus,
            quotaStatus: _quotaStatus,
            selectedChatId: _selectedChatId,
            expectedPatientId: patientId,
          );
        }
        return;
      }

      if (e.isAthenaChatIdempotencyConflict ||
          e.isIdempotencyKeyPayloadMismatch) {
        if (isVaultAttributionIntact()) {
          await vault?.discardPendingAthenaChatMessage(
            clientMessageId: pending.clientMessageId,
            expectedPatientId: patientId,
            chatId: turnChatId,
          );
        }
        if (isUiFenceIntact()) {
          if (_textController.text.trim().isEmpty) {
            _textController.text = text;
          }
          setState(() {
            _activePendingMessage = null;
            _ephemeralPendingText = null;
            _isSending = false;
            _messages = vault != null
                ? List.from(
                    vault.getCuratorChatHistory(chatId: _selectedChatId),
                  )
                : _messages
                    .where(
                      (m) => m['client_message_id'] != pending.clientMessageId,
                    )
                    .toList();
            _errorMessage =
                'Idempotency conflict (${e.message}). Your message text has been restored — tap Send to submit as a new request.';
          });
        }
        return;
      }

      final String errMsg = e.isAthenaChatInFlight
          ? (e.sameIdempotencyKey == true
              ? 'Athena is still processing this message (${e.message}). Tap RETRY in a moment to safely recover the reply.'
              : 'Another Athena request is currently in progress (${e.message}). Tap RETRY shortly.')
          : e.message;
      if (isVaultAttributionIntact()) {
        await vault?.updatePendingAthenaChatMessageState(
          clientMessageId: pending.clientMessageId,
          expectedPatientId: patientId,
          state: 'retry_ready',
          lastError: errMsg,
        );
      }
      if (isUiFenceIntact()) {
        _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: _selectedChatId,
        );
        setState(() {
          _isSending = false;
          _errorMessage = errMsg;
        });
      }
    } on AegisForbiddenException catch (e) {
      final errMsg =
          "Access denied: session lacks required chat:write scope (${e.message}).";
      if (isVaultAttributionIntact()) {
        await vault?.updatePendingAthenaChatMessageState(
          clientMessageId: pending.clientMessageId,
          expectedPatientId: patientId,
          state: 'blocked_forbidden',
          lastError: errMsg,
        );
      }
      if (isUiFenceIntact()) {
        _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: _selectedChatId,
        );
        setState(() {
          _isSending = false;
          _errorMessage = errMsg;
        });
      }
    } on AegisTimeoutException catch (_) {
      const errMsg =
          "Message sending timed out; server status is uncertain. You can safely tap RETRY without duplicating.";
      if (isVaultAttributionIntact()) {
        await vault?.updatePendingAthenaChatMessageState(
          clientMessageId: pending.clientMessageId,
          expectedPatientId: patientId,
          state: 'timeout_uncertain',
          lastError: errMsg,
        );
      }
      if (isUiFenceIntact()) {
        _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: _selectedChatId,
        );
        setState(() {
          _isSending = false;
          _errorMessage = errMsg;
        });
      }
    } on AegisNetworkException catch (e) {
      final errMsg = "Network connection failed: ${e.message}";
      if (isVaultAttributionIntact()) {
        await vault?.updatePendingAthenaChatMessageState(
          clientMessageId: pending.clientMessageId,
          expectedPatientId: patientId,
          state: 'retry_ready',
          lastError: errMsg,
        );
      }
      if (isUiFenceIntact()) {
        _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: _selectedChatId,
        );
        setState(() {
          _isSending = false;
          _errorMessage = errMsg;
        });
      }
    } on AegisApiException catch (e) {
      final errMsg = e.message;
      if (isVaultAttributionIntact()) {
        await vault?.updatePendingAthenaChatMessageState(
          clientMessageId: pending.clientMessageId,
          expectedPatientId: patientId,
          state: 'retry_ready',
          lastError: errMsg,
        );
      }
      if (isUiFenceIntact()) {
        _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: _selectedChatId,
        );
        setState(() {
          _isSending = false;
          _errorMessage = errMsg;
        });
      }
    } catch (e) {
      final errMsg = "Error sending message: $e";
      if (isVaultAttributionIntact()) {
        await vault?.updatePendingAthenaChatMessageState(
          clientMessageId: pending.clientMessageId,
          expectedPatientId: patientId,
          state: 'retry_ready',
          lastError: errMsg,
        );
      }
      if (isUiFenceIntact()) {
        _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          chatId: _selectedChatId,
        );
        setState(() {
          _isSending = false;
          _errorMessage = errMsg;
        });
      }
    }
  }

  /// C3-B / C4-A: Starts the automatic 5-second countdown to transition to
  /// `contract.targetChatId`, while displaying `immediate_emergency_guidance`
  /// immediately with zero delay.
  ///
  /// C4-A.1 (ISSUE-06):
  /// - Do not prematurely set `_selectedEpisodeId` while still in the weekly chat.
  /// - Fence the 5s timer callback against `patientId`, `cycleId`, `vault.sessionEpoch`,
  ///   and `sourceChatId` so manual thread switches or session/cycle changes cancel the timer.
  void _startEmergencyTransitionCountdown(
    AthenaEmergencyTransitionContract contract, {
    String? immediateGuidance,
  }) {
    _cancelEmergencyTransitionCountdown();
    final int initialSeconds =
        contract.delaySeconds > 0 ? contract.delaySeconds : 5;
    final String? resolvedGuidance =
        (immediateGuidance != null && immediateGuidance.trim().isNotEmpty)
            ? immediateGuidance.trim()
            : contract.immediateEmergencyGuidance;

    _activeEmergencyChatId = contract.targetChatId.trim();

    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();
    final String? capturedPatientId =
        auth?.confirmedAttributionPatientId ?? _trackedPatientId;
    final String? capturedCycleId =
        _activeServerCycleId ?? vault?.consiliumCycleId ?? _trackedCycleId;
    final int capturedVaultEpoch = vault?.sessionEpoch ?? 0;
    final String? capturedSourceChatId = _selectedChatId;

    setState(() {
      _activeEmergencyTransition = contract;
      _immediateEmergencyGuidanceText = resolvedGuidance;
      _emergencyTransitionRemainingSeconds = initialSeconds;
    });

    _emergencyTransitionTimer = Timer.periodic(
      widget.emergencyTransitionTickDuration,
      (timer) {
        if (!mounted) {
          timer.cancel();
          return;
        }
        final currentAuth = _resolveAuthManager();
        final currentVault = _resolveVaultService();
        final currentPatientId =
            currentAuth?.confirmedAttributionPatientId ?? _trackedPatientId;
        final currentCycleId =
            _activeServerCycleId ??
            currentVault?.consiliumCycleId ??
            _trackedCycleId;
        final currentVaultEpoch = currentVault?.sessionEpoch ?? 0;

        if (currentPatientId != capturedPatientId ||
            currentCycleId != capturedCycleId ||
            currentVaultEpoch != capturedVaultEpoch ||
            _selectedChatId != capturedSourceChatId) {
          timer.cancel();
          _emergencyTransitionTimer = null;
          if (mounted) {
            setState(() {
              _activeEmergencyTransition = null;
              _emergencyTransitionRemainingSeconds = 0;
            });
          }
          return;
        }

        final nextRemaining = _emergencyTransitionRemainingSeconds - 1;
        if (nextRemaining <= 0) {
          timer.cancel();
          _emergencyTransitionTimer = null;
          final targetId = contract.targetChatId.trim();
          setState(() {
            _emergencyTransitionRemainingSeconds = 0;
            _activeEmergencyTransition = null;
          });
          selectChatThread(targetId);
        } else {
          setState(() {
            _emergencyTransitionRemainingSeconds = nextRemaining;
          });
        }
      },
    );
  }

  /// Opens the Manual SOS confirmation modal dialog (C4-B clinical HUD shell).
  /// - If already in an active Emergency Chat, does not create a duplicate episode.
  /// - Tapping "CANCEL" closes the dialog with ZERO backend requests and creates NO emergency episode.
  /// - Tapping "I UNDERSTAND — ENTER CHAT" confirms Manual SOS via
  ///   `POST /api/v1/client/chat/athena/emergency/sos` and opens the returned `target_chat_id`.
  Future<void> _handleSosCapsuleTap() async {
    if (_isSosInFlight) return;
    if (_isSelectedThreadEmergency && !_isSelectedThreadReadOnly) {
      // Already inside the active Emergency Chat: never create a duplicate episode.
      return;
    }
    await _openManualSosConfirmationDialog();
  }

  Future<void> _openManualSosConfirmationDialog() async {
    if (_isSosInFlight) return;
    if (_isSelectedThreadEmergency && !_isSelectedThreadReadOnly) return;

    final confirmed = await showGeneralDialog<bool>(
      context: context,
      barrierDismissible: false,
      barrierLabel: 'Manual SOS Confirmation',
      barrierColor: Colors.black.withValues(alpha: 0.65),
      transitionDuration: const Duration(milliseconds: 180),
      pageBuilder: (dialogContext, animation, secondaryAnimation) {
        return AthenaManualSosDialog(
          onCancel: () {
            // Cancel in modal MUST NOT call backend and MUST NOT create an episode.
            Navigator.of(dialogContext).pop(false);
          },
          onConfirm: () {
            Navigator.of(dialogContext).pop(true);
          },
        );
      },
    );

    if (confirmed == true && mounted) {
      await _confirmManualSos();
    }
  }

  Future<void> _confirmManualSos() async {
    if (_isSosInFlight) return;
    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();
    final apiClient = _resolveApiClient();
    final patientId = auth?.confirmedAttributionPatientId;
    if (auth == null || !auth.isAuthenticated || patientId == null) {
      setState(() {
        _errorMessage = 'Authentication required to start Manual SOS.';
      });
      return;
    }

    setState(() {
      _isSosInFlight = true;
      _errorMessage = null;
    });

    try {
      final sosRequest = AthenaManualSosRequest.confirm(
        cycleId: _activeServerCycleId ?? vault?.consiliumCycleId,
      );
      final sosResponse = await apiClient.initiateAthenaManualSos(sosRequest);
      if (!mounted || auth.confirmedAttributionPatientId != patientId) {
        return;
      }

      if (sosResponse.quotaStatus != null) {
        _quotaStatus = sosResponse.quotaStatus;
        vault?.updateAthenaDailyQuotaStatus(
          sosResponse.quotaStatus!,
          expectedPatientId: patientId,
        );
      }

      final targetChatId = sosResponse.resolvedEmergencyChatId;
      if (targetChatId != null && targetChatId.isNotEmpty) {
        _activeEmergencyChatId = targetChatId;
        _selectedEpisodeId = sosResponse.episodeId;

        final existingIdx =
            _threads.indexWhere((t) => t.chatId == targetChatId);
        final emergencyThreadRecord = AthenaChatThreadRecord(
          chatId: targetChatId,
          chatType: 'emergency',
          title: 'Emergency Chat',
          status: sosResponse.threadStatus ?? 'active',
          cycleId: sosResponse.cycleId.isNotEmpty
              ? sosResponse.cycleId
              : (_activeServerCycleId ?? ''),
          episodeId: sosResponse.episodeId,
          createdAtUtc: sosResponse.createdAt.isNotEmpty
              ? sosResponse.createdAt
              : DateTime.now().toUtc().toIso8601String(),
        );
        if (existingIdx >= 0) {
          _threads[existingIdx] = emergencyThreadRecord;
        } else {
          _threads = [emergencyThreadRecord, ..._threads];
        }

        setState(() {
          _isSosInFlight = false;
          _selectedChatId = targetChatId;
          _selectedChatType = 'emergency';
          _selectedThreadStatus = sosResponse.threadStatus ?? 'active';
        });

        await selectChatThread(targetChatId);

        if (mounted &&
            sosResponse.reply != null &&
            sosResponse.reply!.trim().isNotEmpty) {
          final hasReplyAlready = _messages.any(
            (m) =>
                m['sender'] == 'curator' &&
                m['text'] == sosResponse.reply!.trim(),
          );
          if (!hasReplyAlready) {
            final emergencyGreeting = <String, String>{
              'sender': 'curator',
              'text': sosResponse.reply!.trim(),
              if (sosResponse.messageId != null &&
                  sosResponse.messageId!.trim().isNotEmpty)
                'message_id': sosResponse.messageId!.trim(),
              'chat_id': targetChatId,
              if (sosResponse.episodeId != null &&
                  sosResponse.episodeId!.trim().isNotEmpty)
                'episode_id': sosResponse.episodeId!.trim(),
            };
            vault?.saveCuratorChatMessage(
              emergencyGreeting,
              chatId: targetChatId,
            );
            setState(() {
              _messages = vault != null
                  ? List.from(vault.getCuratorChatHistory(chatId: targetChatId))
                  : [..._messages, emergencyGreeting];
            });
            _scrollToBottom();
          }
        }
      } else {
        setState(() {
          _isSosInFlight = false;
        });
      }
    } on AegisApiException catch (e) {
      if (mounted) {
        setState(() {
          _isSosInFlight = false;
          _errorMessage = e.message;
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _isSosInFlight = false;
          _errorMessage = 'Failed to initiate Manual SOS: $e';
        });
      }
    }
  }

  /// Explicitly closes the active Emergency Episode via
  /// `POST /api/v1/client/chat/athena/emergency/close` and transitions the
  /// emergency thread to `archived_read_only`.
  Future<void> _closeActiveEmergencyEpisode() async {
    if (_isClosingEmergencyEpisode) return;
    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();
    final apiClient = _resolveApiClient();
    final patientId = auth?.confirmedAttributionPatientId;
    if (auth == null || !auth.isAuthenticated || patientId == null) {
      return;
    }

    setState(() {
      _isClosingEmergencyEpisode = true;
      _errorMessage = null;
    });

    try {
      final closeReq = AthenaEmergencyEpisodeCloseRequest(
        episodeId: _selectedEpisodeId,
        chatId: _selectedChatId,
      );
      final closeResp = await apiClient.closeAthenaEmergencyEpisode(closeReq);
      if (!mounted || auth.confirmedAttributionPatientId != patientId) {
        return;
      }

      final closedChatId =
          closeResp.chatId.trim().isNotEmpty ? closeResp.chatId.trim() : _selectedChatId;
      if (closedChatId != null && closedChatId.isNotEmpty) {
        for (int i = 0; i < _threads.length; i++) {
          if (_threads[i].chatId == closedChatId) {
            final t = _threads[i];
            _threads[i] = t.copyWith(
              status: closeResp.threadStatus,
              episodeId: t.episodeId ?? closeResp.episodeId,
              archivedAtUtc: closeResp.closedAtUtc.isNotEmpty
                  ? closeResp.closedAtUtc
                  : t.archivedAtUtc,
            );
          }
        }
      }

      final String closingText =
          (closeResp.reply != null && closeResp.reply!.trim().isNotEmpty)
              ? closeResp.reply!.trim()
              : ((closeResp.closingWarningMessage != null &&
                      closeResp.closingWarningMessage!.trim().isNotEmpty)
                  ? closeResp.closingWarningMessage!.trim()
                  : '');

      if (closingText.isNotEmpty && closedChatId != null) {
        final closeMsg = <String, String>{
          'sender': 'curator',
          'text': closingText,
          if (closeResp.closingMessageId != null &&
              closeResp.closingMessageId!.trim().isNotEmpty)
            'message_id': closeResp.closingMessageId!.trim(),
          'chat_id': closedChatId,
        };
        vault?.saveCuratorChatMessage(closeMsg, chatId: closedChatId);
      }

      setState(() {
        _isClosingEmergencyEpisode = false;
        _selectedThreadStatus = closeResp.threadStatus;
        if (_activeEmergencyChatId == closedChatId) {
          _activeEmergencyChatId = null;
        }
        if (closeResp.activeWeeklyChatId != null &&
            closeResp.activeWeeklyChatId!.trim().isNotEmpty) {
          _activeWeeklyChatId = closeResp.activeWeeklyChatId!.trim();
        }
        if (closedChatId != null) {
          _messages = vault != null
              ? List.from(vault.getCuratorChatHistory(chatId: closedChatId))
              : [
                  ..._messages,
                  if (closingText.isNotEmpty)
                    {
                      'sender': 'curator',
                      'text': closingText,
                      'chat_id': closedChatId,
                    },
                ];
        }
      });

      vault?.syncAthenaChatThreads(
        threads: _threads,
        activeWeeklyChatId: _activeWeeklyChatId,
        activeEmergencyChatId: _activeEmergencyChatId,
        weeklyRolloverPending: _weeklyRolloverPending,
        weeklyRolloverStatus: _weeklyRolloverStatus,
        quotaStatus: _quotaStatus,
        selectedChatId: _selectedChatId,
        expectedPatientId: patientId,
      );
      _scrollToBottom();
    } on AegisApiException catch (e) {
      if (mounted) {
        setState(() {
          _isClosingEmergencyEpisode = false;
          _errorMessage = e.message;
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _isClosingEmergencyEpisode = false;
          _errorMessage = 'Failed to close Emergency Episode: $e';
        });
      }
    }
  }

  Future<void> _openChronologicalLogsDrawer() async {
    if (!mounted) return;
    setState(() {
      _isDrawerOpen = true;
    });

    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();
    final apiClient = _resolveApiClient();
    final patientId = auth?.confirmedAttributionPatientId;
    if (patientId != null) {
      final epoch = _chatEpoch;
      await _refreshThreadsAndQuotaBestEffort(
        apiClient: apiClient,
        vault: vault,
        patientId: patientId,
        isFenceIntact: () =>
            mounted &&
            _chatEpoch == epoch &&
            auth?.confirmedAttributionPatientId == patientId,
        forceThreads: true,
        forceQuota: true,
      );
    }
  }

  List<AthenaOptionTileData> _parseExplicitMessageOptions(
    Map<String, String> msg,
  ) {
    final rawJson = msg['options_json'];
    if (rawJson == null || rawJson.trim().isEmpty) {
      return const [];
    }
    try {
      final decoded = json.decode(rawJson);
      if (decoded is List) {
        final result = <AthenaOptionTileData>[];
        for (int i = 0; i < decoded.length; i++) {
          final item = decoded[i];
          if (item is Map) {
            final title = item['title']?.toString().trim() ?? '';
            if (title.isEmpty) continue;
            final id = item['id']?.toString().trim().isNotEmpty == true
                ? item['id'].toString().trim()
                : 'opt_$i';
            final desc = item['description']?.toString().trim();
            result.add(
              AthenaOptionTileData(
                id: id,
                title: title,
                description:
                    (desc != null && desc.isNotEmpty) ? desc : null,
              ),
            );
          } else if (item is String && item.trim().isNotEmpty) {
            result.add(
              AthenaOptionTileData(
                id: 'opt_$i',
                title: item.trim(),
              ),
            );
          }
        }
        return result;
      }
    } catch (_) {}
    return const [];
  }

  void _showEmergencyModal() {
    Future.delayed(const Duration(milliseconds: 500), () {
      if (mounted) {
        EmergencyMedicalModal.show(context);
      }
    });
  }

  void _scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (_scrollController.hasClients) {
        _scrollController.animateTo(
          _scrollController.position.maxScrollExtent,
          duration: const Duration(milliseconds: 300),
          curve: Curves.easeOut,
        );
      }
    });
  }

  @override
  void dispose() {
    // Safety contract: leaving the screen MUST NOT automatically close an active emergency episode.
    _lastReportedVisibleChatKey = null;
    unawaited(
      _notificationCoordinator?.clearActiveAthenaChatIfOwner(
            _visibleChatOwnerToken,
          ) ??
          Future<void>.value(),
    );
    _cancelEmergencyTransitionCountdown();
    if (_vitalsService?.currentState == AlertState.inChatWithAthena) {
      _vitalsService?.resetToIdle();
    }
    _authSessionManager?.removeListener(_onAuthChanged);
    _vaultService?.removeListener(_onVaultUpdated);
    _textController.dispose();
    _scrollController.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    _reportVisibleChatToNotificationCoordinator();
    final AthenaDesignTokens tokens = _themeTokens;
    final Color themeAccent = tokens.accent;
    final bool canNavigateBack =
        ModalRoute.of(context)?.impliesAppBarDismissal ?? false;
    final bool isUplinkConnected =
        _errorMessage == null && (_authSessionManager?.isAuthenticated ?? true);

    return Scaffold(
      backgroundColor: AthenaDesignTokens.scaffoldBackground,
      appBar: AppBar(
        toolbarHeight: 56.0,
        backgroundColor: AthenaDesignTokens.scaffoldBackground,
        elevation: 0,
        automaticallyImplyLeading: false,
        leadingWidth: 56.0,
        leading: Center(
          child: AthenaHamburgerButton(
            key: const Key('chat_thread_switcher_button'),
            tokens: tokens,
            onPressed: _openChronologicalLogsDrawer,
          ),
        ),
        centerTitle: true,
        title: _isSelectedThreadEmergency
            ? Text.rich(
                TextSpan(
                  children: [
                    TextSpan(
                      text: 'ATHENA // ',
                      style: AthenaDesignTokens.monoHeader(
                        color: AthenaDesignTokens.primaryText,
                        fontSize: 12.5,
                        fontWeight: FontWeight.w700,
                        letterSpacing: 1.2,
                      ),
                    ),
                    TextSpan(
                      text: 'EMERGENCY CHAT',
                      style: AthenaDesignTokens.monoHeader(
                        color: AthenaDesignTokens.emergencyAccent,
                        fontSize: 12.5,
                        fontWeight: FontWeight.w700,
                        letterSpacing: 1.2,
                      ),
                    ),
                  ],
                ),
                key: const Key('chat_appbar_title_text'),
                overflow: TextOverflow.ellipsis,
                maxLines: 1,
              )
            : Text(
                _currentThreadAppBarTitle,
                key: const Key('chat_appbar_title_text'),
                overflow: TextOverflow.ellipsis,
                maxLines: 1,
                style: AthenaDesignTokens.monoHeader(
                  color: AthenaDesignTokens.primaryText,
                  fontSize: 12.5,
                  fontWeight: FontWeight.w700,
                  letterSpacing: 1.2,
                ),
              ),
        actions: [
          AthenaSosCapsuleButton(
            key: const Key('chat_appbar_sos_button'),
            isEmergencyActive:
                _isSelectedThreadEmergency && !_isSelectedThreadReadOnly,
            onPressed: _isSosInFlight ? null : _handleSosCapsuleTap,
          ),
        ],
        flexibleSpace: canNavigateBack
            ? Align(
                alignment: Alignment.topLeft,
                child: Tooltip(
                  message: 'Back',
                  child: InkWell(
                    key: const Key('chat_navigator_back_target'),
                    onTap: () => Navigator.of(context).maybePop(),
                    child: const SizedBox(width: 1.0, height: 1.0),
                  ),
                ),
              )
            : null,
      ),
      body: Stack(
        children: [
          Column(
            children: [
              AthenaUplinkStatusBar(
                key: const Key('chat_uplink_status_bar'),
                tokens: tokens,
                isConnected: isUplinkConnected,
                isReadOnly: _isSelectedThreadReadOnly,
              ),
              Expanded(
                child: _isInitializing
                    ? Center(
                        child: Column(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            CircularProgressIndicator(
                              key: const Key('chat_initializing_indicator'),
                              color: themeAccent,
                            ),
                            const SizedBox(height: 16),
                            Text(
                              'ESTABLISHING ATHENA CLINICAL UPLINK...',
                              style: AthenaDesignTokens.monoHeader(
                                color: AthenaDesignTokens.secondaryText,
                                fontSize: 11.0,
                                fontWeight: FontWeight.w600,
                                letterSpacing: 1.2,
                              ),
                            ),
                          ],
                        ),
                      )
                    : LayoutBuilder(
                        builder: (context, bodyConstraints) {
                          final double maxBannersHeight =
                              bodyConstraints.maxHeight.isFinite
                                  ? (bodyConstraints.maxHeight * 0.45)
                                      .clamp(48.0, 320.0)
                                  : 320.0;
                          return Column(
                            children: [
                              ConstrainedBox(
                                constraints: BoxConstraints(
                                  maxHeight: maxBannersHeight,
                                ),
                                child: SingleChildScrollView(
                                  child: Column(
                                    mainAxisSize: MainAxisSize.min,
                                    children: [
                          if (_quotaStatus != null)
                            Container(
                              key: const Key('chat_quota_status_bar'),
                              width: double.infinity,
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 6,
                              ),
                              color: AthenaDesignTokens.interactiveSurface,
                              child: Wrap(
                                spacing: 12,
                                runSpacing: 4,
                                crossAxisAlignment: WrapCrossAlignment.center,
                                children: [
                                  Text(
                                    'Daily Quota: ${_quotaStatus!.dailyMessagesUsed}/${_quotaStatus!.dailyMessageLimit} (${_quotaStatus!.dailyMessagesRemaining} left)',
                                    key: const Key('chat_quota_counter_text'),
                                    style: AthenaDesignTokens.monoHeader(
                                      color: _quotaStatus!.quotaExceeded
                                          ? AthenaDesignTokens.pendingAmber
                                          : tokens.accent,
                                      fontSize: 11.0,
                                      fontWeight: FontWeight.w600,
                                    ),
                                  ),
                                  if (_quotaStatus!.freeFirstAnswerAvailable)
                                    Text(
                                      '• Free first answer to daily question available',
                                      key: const Key(
                                        'chat_free_first_answer_badge',
                                      ),
                                      style: AthenaDesignTokens.technicalHint(
                                        color: AthenaDesignTokens.standardAccent,
                                        fontSize: 11.5,
                                        italic: false,
                                      ),
                                    ),
                                  if (_lastTurnConsumedFreeFirstAnswer)
                                    Text(
                                      '• Free first answer applied (0 quota used)',
                                      key: const Key(
                                        'chat_free_first_answer_used_badge',
                                      ),
                                      style: AthenaDesignTokens.technicalHint(
                                        color: AthenaDesignTokens.standardAccent,
                                        fontSize: 11.5,
                                        italic: false,
                                      ),
                                    ),
                                  if (_lastTurnEmergencyBypassedQuota)
                                    Text(
                                      '• Emergency safety bypass active',
                                      key: const Key(
                                        'chat_emergency_quota_bypass_badge',
                                      ),
                                      style: AthenaDesignTokens.monoHeader(
                                        color:
                                            AthenaDesignTokens.emergencyAccent,
                                        fontSize: 11.0,
                                        fontWeight: FontWeight.w700,
                                      ),
                                    ),
                                ],
                              ),
                            ),
                          if (_quotaStatus != null &&
                              _quotaStatus!.quotaExceeded &&
                              !_isSelectedThreadEmergency)
                            Container(
                              key: const Key('chat_quota_exceeded_banner'),
                              width: double.infinity,
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 6,
                              ),
                              color: AthenaDesignTokens.pendingAmber
                                  .withValues(alpha: 0.14),
                              child: Text(
                                'Daily regular message limit reached (5/5). Emergency messages & Manual SOS remain active 24/7.',
                                style: AthenaDesignTokens.technicalHint(
                                  color: AthenaDesignTokens.pendingAmber,
                                  fontSize: 12.0,
                                  italic: false,
                                ),
                              ),
                            ),
                          if (_activeEmergencyTransition != null)
                            Container(
                              key: const Key(
                                'chat_emergency_transition_banner',
                              ),
                              width: double.infinity,
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 10,
                              ),
                              color: AthenaDesignTokens.emergencyAccent
                                  .withValues(alpha: 0.18),
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Row(
                                    children: [
                                      const AthenaEcgIcon(
                                        color:
                                            AthenaDesignTokens.emergencyAccent,
                                        size: 16.0,
                                        strokeWidth: 1.8,
                                      ),
                                      const SizedBox(width: 8),
                                      Expanded(
                                        child: Text(
                                          'Switching to Emergency Athena Chat in ${_emergencyTransitionRemainingSeconds}s...',
                                          key: const Key(
                                            'chat_emergency_transition_countdown_text',
                                          ),
                                          style: AthenaDesignTokens.monoHeader(
                                            color:
                                                AthenaDesignTokens.primaryText,
                                            fontSize: 11.5,
                                            fontWeight: FontWeight.w700,
                                          ),
                                        ),
                                      ),
                                      TextButton(
                                        key: const Key(
                                          'chat_emergency_transition_now_button',
                                        ),
                                        onPressed: () {
                                          final targetId =
                                              _activeEmergencyTransition!
                                                  .targetChatId;
                                          selectChatThread(targetId);
                                        },
                                        child: Text(
                                          'OPEN NOW',
                                          style: AthenaDesignTokens.monoHeader(
                                            color: AthenaDesignTokens
                                                .emergencyAccent,
                                            fontSize: 11.0,
                                            fontWeight: FontWeight.w700,
                                          ),
                                        ),
                                      ),
                                    ],
                                  ),
                                  if (_immediateEmergencyGuidanceText != null &&
                                      _immediateEmergencyGuidanceText!
                                          .isNotEmpty) ...[
                                    const SizedBox(height: 4),
                                    Text(
                                      _immediateEmergencyGuidanceText!,
                                      key: const Key(
                                        'chat_immediate_emergency_guidance_text',
                                      ),
                                      style: AthenaDesignTokens.bodyText(
                                        color: AthenaDesignTokens.primaryText,
                                        fontSize: 13.5,
                                        height: 1.4,
                                      ),
                                    ),
                                  ],
                                ],
                              ),
                            ),
                          if (_isSelectedThreadEmergency &&
                              !_isSelectedThreadReadOnly)
                            Container(
                              key: const Key('chat_active_emergency_banner'),
                              width: double.infinity,
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 8,
                              ),
                              color: AthenaDesignTokens.sosCapsuleFill,
                              child: Row(
                                children: [
                                  const AthenaEcgIcon(
                                    color: AthenaDesignTokens.emergencyAccent,
                                    size: 15.0,
                                    strokeWidth: 1.7,
                                  ),
                                  const SizedBox(width: 8),
                                  Expanded(
                                    child: Text(
                                      'Emergency Athena episode active. Remains open until you explicitly close it.',
                                      style: AthenaDesignTokens.technicalHint(
                                        color: AthenaDesignTokens.primaryText,
                                        fontSize: 12.0,
                                        italic: false,
                                      ),
                                    ),
                                  ),
                                  TextButton(
                                    key: const Key(
                                      'chat_close_emergency_button',
                                    ),
                                    onPressed: _isClosingEmergencyEpisode
                                        ? null
                                        : _closeActiveEmergencyEpisode,
                                    child: Text(
                                      'CLOSE EPISODE',
                                      style: AthenaDesignTokens.monoHeader(
                                        color:
                                            AthenaDesignTokens.emergencyAccent,
                                        fontSize: 11.0,
                                        fontWeight: FontWeight.w700,
                                      ),
                                    ),
                                  ),
                                ],
                              ),
                            ),
                          if (_weeklyRolloverPending)
                            Container(
                              key: const Key('chat_weekly_rollover_banner'),
                              width: double.infinity,
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 6,
                              ),
                              color: AthenaDesignTokens.standardAccent
                                  .withValues(alpha: 0.12),
                              child: Text(
                                'Weekly Consilium transition in progress ($_weeklyRolloverStatus).',
                                style: AthenaDesignTokens.monoHeader(
                                  color: AthenaDesignTokens.standardAccent,
                                  fontSize: 11.0,
                                  fontWeight: FontWeight.w600,
                                ),
                              ),
                            ),
                          if (_isSelectedThreadReadOnly)
                            Container(
                              key: const Key('chat_read_only_banner'),
                              width: double.infinity,
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 8,
                              ),
                              color: AthenaDesignTokens.interactiveSurface,
                              child: Row(
                                children: [
                                  const Icon(
                                    Icons.lock_outline_rounded,
                                    color: AthenaDesignTokens.secondaryText,
                                    size: 15,
                                  ),
                                  const SizedBox(width: 8),
                                  Expanded(
                                    child: Text(
                                      'This chat is archived and read-only.',
                                      style: AthenaDesignTokens.technicalHint(
                                        color: AthenaDesignTokens.secondaryText,
                                        fontSize: 12.5,
                                        italic: false,
                                      ),
                                    ),
                                  ),
                                  if (_activeWeeklyChatId != null &&
                                      _activeWeeklyChatId != _selectedChatId)
                                    TextButton(
                                      key: const Key(
                                        'chat_switch_to_active_weekly_button',
                                      ),
                                      onPressed: () => selectChatThread(
                                        _activeWeeklyChatId!,
                                      ),
                                      child: Text(
                                        'ACTIVE CHAT',
                                        style: AthenaDesignTokens.monoHeader(
                                          color:
                                              AthenaDesignTokens.standardAccent,
                                          fontSize: 11.0,
                                          fontWeight: FontWeight.w700,
                                        ),
                                      ),
                                    ),
                                ],
                              ),
                            ),
                                    ],
                                  ),
                                ),
                              ),
                          Expanded(
                            child: Builder(
                              builder: (context) {
                                final List<Map<String, String>>
                                    visibleMessages = _messages
                                        .where(
                                          (m) => !CuratorChatScreen
                                              .isTechnicalInitializationMarker(
                                            m,
                                          ),
                                        )
                                        .toList(growable: false);
                                return ListView.builder(
                                  key: const Key('chat_messages_list'),
                                  controller: _scrollController,
                                  padding: const EdgeInsets.symmetric(
                                    vertical: 12.0,
                                  ),
                                  itemCount: visibleMessages.length,
                                  itemBuilder: (context, indexVal) {
                                    final msg = visibleMessages[indexVal];
                                    final isUser = msg['sender'] == 'user';
                                    final bool isPendingBubble = isUser &&
                                        ((_activePendingMessage != null &&
                                                msg['client_message_id'] ==
                                                    _activePendingMessage!
                                                        .clientMessageId) ||
                                            msg['delivery_status'] ==
                                                'pending');
                                    final String pendingLabel = _isSending
                                        ? 'Sending...'
                                        : (_activePendingMessage?.state ==
                                                'timeout_uncertain'
                                            ? 'Pending delivery (timed out) — tap RETRY'
                                            : 'Not delivered — tap RETRY');
                                    final options =
                                        _parseExplicitMessageOptions(
                                      msg,
                                    );

                                    return AthenaMessageCard(
                                      key: Key(
                                        'chat_bubble_${indexVal}_${isUser ? 'user' : 'curator'}',
                                      ),
                                      text: msg['text'] ?? '',
                                      isUser: isUser,
                                      isPendingBubble: isPendingBubble,
                                      isSending: _isSending,
                                      pendingLabel: pendingLabel,
                                      tokens: tokens,
                                      options: options,
                                      selectedOptionId:
                                          _selectedOptionByMessageIndex[
                                              indexVal],
                                      onOptionSelected: (_isSending ||
                                              _isSelectedThreadReadOnly)
                                          ? null
                                          : (selected) {
                                              setState(() {
                                                _selectedOptionByMessageIndex[
                                                    indexVal] = selected.id;
                                                _textController.text =
                                                    selected.title;
                                                _textController.selection =
                                                    TextSelection.fromPosition(
                                                  TextPosition(
                                                    offset: _textController
                                                        .text.length,
                                                  ),
                                                );
                                              });
                                            },
                                    );
                                  },
                                );
                              },
                            ),
                          ),
                          if (_isSending)
                            Padding(
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 4,
                              ),
                              child: Align(
                                alignment: Alignment.centerLeft,
                                child: Text(
                                  'Athena is synthesizing response...',
                                  key: const Key('chat_typing_indicator'),
                                  style: AthenaDesignTokens.technicalHint(
                                    color: AthenaDesignTokens.systemHint,
                                    fontSize: 13.0,
                                    italic: true,
                                  ),
                                ),
                              ),
                            ),
                          if (_errorMessage != null ||
                              _activePendingMessage != null)
                            Container(
                              key: const Key('chat_error_banner'),
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 8,
                              ),
                              color: AthenaDesignTokens.emergencyAccent
                                  .withValues(alpha: 0.14),
                              child: Row(
                                children: [
                                  const Icon(
                                    Icons.error_outline_rounded,
                                    color: AthenaDesignTokens.emergencyAccent,
                                    size: 16,
                                  ),
                                  const SizedBox(width: 8),
                                  Expanded(
                                    child: Text(
                                      _errorMessage ??
                                          _pendingBannerMessageFor(
                                            _activePendingMessage!,
                                          ),
                                      style: AthenaDesignTokens.technicalHint(
                                        color:
                                            AthenaDesignTokens.emergencyAccent,
                                        fontSize: 12.5,
                                        italic: false,
                                      ),
                                    ),
                                  ),
                                  if (_activePendingMessage != null)
                                    TextButton(
                                      key: const Key('chat_retry_button'),
                                      onPressed: _isSending
                                          ? null
                                          : _retryPendingMessage,
                                      child: Text(
                                        'RETRY',
                                        style: AthenaDesignTokens.monoHeader(
                                          color: tokens.accent,
                                          fontSize: 11.5,
                                          fontWeight: FontWeight.w700,
                                        ),
                                      ),
                                    )
                                  else
                                    TextButton(
                                      key: const Key('chat_reload_button'),
                                      onPressed: _isInitializing
                                          ? null
                                          : () => _loadChatHistoryAndInitialize(
                                                targetChatId: _selectedChatId,
                                              ),
                                      child: Text(
                                        'RELOAD',
                                        style: AthenaDesignTokens.monoHeader(
                                          color: tokens.accent,
                                          fontSize: 11.5,
                                          fontWeight: FontWeight.w700,
                                        ),
                                      ),
                                    ),
                                ],
                              ),
                            ),
                          AthenaBottomComposer(
                            controller: _textController,
                            tokens: tokens,
                            isSending: _isSending,
                            isReadOnly: _isSelectedThreadReadOnly,
                            onSend: _sendMessage,
                          ),
                        ],
                      );
                        },
                      ),
              ),
            ],
          ),
          if (_isDrawerOpen)
            AthenaChronologicalLogsDrawer(
              threads: _threads,
              selectedChatId: _selectedChatId,
              quotaStatus: _quotaStatus,
              isConnected: isUplinkConnected,
              onClose: () {
                setState(() {
                  _isDrawerOpen = false;
                });
              },
              onSelectThread: (chatId) {
                setState(() {
                  _isDrawerOpen = false;
                });
                selectChatThread(chatId);
              },
            ),
        ],
      ),
    );
  }
}
