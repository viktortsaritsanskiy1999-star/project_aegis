import 'dart:async';
import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../services/api/aegis_api_client.dart';
import '../services/api/medical_ai_api_models.dart';
import '../services/api/vitals_api_models.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/vault_service.dart';
import '../services/time_service.dart';
import '../services/vitals_monitor_service.dart';
import '../widgets/emergency_medical_modal.dart';

class CuratorChatScreen extends StatefulWidget {
  static const int maxPostPrimaryInitHistoryChecks = 3;
  static const Duration defaultInitialGreetingPollDelay =
      Duration(milliseconds: 1500);

  static String buildCanonicalInitialGreetingKey(String cycleId) =>
      'athena_init_greeting_${cycleId.trim()}';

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

  const CuratorChatScreen({
    super.key,
    this.apiClient,
    this.authSessionManager,
    this.vaultService,
    this.timeService,
    this.initialEmergencyTrigger = false,
    this.initialGreetingPollDelay = defaultInitialGreetingPollDelay,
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

  int _chatEpoch = 0;
  String? _trackedPatientId;

  VaultService? _vaultService;
  AuthSessionManager? _authSessionManager;
  VitalsMonitorService? _vitalsService;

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

      _trackedPatientId = _authSessionManager?.confirmedAttributionPatientId;
      _authSessionManager?.addListener(_onAuthChanged);
      _vaultService?.addListener(_onVaultUpdated);

      _loadChatHistoryAndInitialize();

      if (widget.initialEmergencyTrigger && mounted) {
        _vitalsService?.acknowledgePendingEmergencyTrigger();
        EmergencyMedicalModal.show(context);
      }
    });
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
  }) {
    if (vault == null || patientId == null || patientId.trim().isEmpty) {
      return _activePendingMessage;
    }
    final restored = vault.getPendingAthenaChatMessageForCycle(
      expectedPatientId: patientId,
      cycleId: cycleId ?? _activeServerCycleId,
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
      setState(() {
        _messages = [];
        _isSending = false;
        _errorMessage = null;
      });
      _loadChatHistoryAndInitialize();
    }
  }

  void _onVaultUpdated() {
    if (_vaultService == null || !mounted) return;

    final patientId = _authSessionManager?.confirmedAttributionPatientId;
    final updatedHistory = _vaultService!.getCuratorChatHistory();
    final updatedPending = patientId != null
        ? _vaultService!.getPendingAthenaChatMessageForCycle(
            expectedPatientId: patientId,
            cycleId: _activeServerCycleId,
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
  Future<void> _loadChatHistoryAndInitialize() async {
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
      final cached = vault.getCuratorChatHistory();
      final restoredPending = _restorePendingFromVault(
        vault: vault,
        patientId: patientId,
        cycleId: _activeServerCycleId,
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
      final historyResponse = await apiClient.getAthenaHistory();

      if (!isLoadFenceIntact()) {
        return;
      }

      String resolvedCycleId = historyResponse.cycleId.trim().isNotEmpty
          ? historyResponse.cycleId.trim()
          : (vault?.consiliumCycleId?.trim() ?? '');
      _activeServerCycleId = resolvedCycleId.isNotEmpty ? resolvedCycleId : null;

      if (historyResponse.messages.isNotEmpty) {
        final serverMessages = historyResponse.messages
            .map((m) => {
                  'sender': m.sender,
                  'text': m.text,
                  if (m.messageId != null && m.messageId!.trim().isNotEmpty)
                    'message_id': m.messageId!.trim(),
                })
            .toList();
        final displayedCuratorIds =
            _extractConfirmedCuratorMessageIds(historyResponse.messages);

        vault?.syncCuratorChatHistory(
          serverMessages,
          cycleId: historyResponse.cycleId,
          expectedPatientId: patientId,
        );

        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          cycleId: _activeServerCycleId,
        );

        setState(() {
          _messages = vault != null
              ? List.from(vault.getCuratorChatHistory())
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
        // If server history is empty, check if local vault already has messages for THIS cycle
        final currentConsiliumCycle = vault?.consiliumCycleId?.trim();
        final isCycleMatch =
            currentConsiliumCycle == null ||
            currentConsiliumCycle.isEmpty ||
            resolvedCycleId.isEmpty ||
            currentConsiliumCycle == resolvedCycleId;
        final localHistory =
            (isCycleMatch ? vault?.getCuratorChatHistory() : null) ?? [];
        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
          cycleId: _activeServerCycleId,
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

          final polledHistory = await apiClient.getAthenaHistory();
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

          if (polledHistory.messages.isNotEmpty) {
            final serverMessages = polledHistory.messages
                .map((m) => {
                      'sender': m.sender,
                      'text': m.text,
                      if (m.messageId != null && m.messageId!.trim().isNotEmpty)
                        'message_id': m.messageId!.trim(),
                    })
                .toList();
            final displayedCuratorIds =
                _extractConfirmedCuratorMessageIds(polledHistory.messages);

            vault?.syncCuratorChatHistory(
              serverMessages,
              cycleId: polledHistory.cycleId,
              expectedPatientId: patientId,
            );

            final postPollPending = _restorePendingFromVault(
              vault: vault,
              patientId: patientId,
              cycleId: _activeServerCycleId,
            );

            setState(() {
              _messages = vault != null
                  ? List.from(vault.getCuratorChatHistory())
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
            (isCycleMatch ? vault?.getCuratorChatHistory() : null) ?? [];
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

        final greetingMsgId = greetingResponse.messageId.trim();
        final initialMsg = {
          'sender': 'curator',
          'text': greetingResponse.reply,
          if (greetingMsgId.isNotEmpty) 'message_id': greetingMsgId,
        };
        if (vault != null) {
          final existingHistory = vault.getCuratorChatHistory();
          final alreadySaved = existingHistory.isNotEmpty &&
              existingHistory.last['sender'] == 'curator' &&
              existingHistory.last['text'] == greetingResponse.reply;
          if (!alreadySaved) {
            vault.saveCuratorChatMessage(initialMsg);
          }
          final nowMs = timeService != null
              ? timeService.now.millisecondsSinceEpoch
              : DateTime.now().millisecondsSinceEpoch;
          vault.updateAthenaLastPromptTime(nowMs);
        }

        setState(() {
          _messages = vault != null
              ? List.from(vault.getCuratorChatHistory())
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
        );
        setState(() {
          _isInitializing = false;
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
        final restoredPending = _restorePendingFromVault(
          vault: vault,
          patientId: patientId,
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
        _messages = List.from(vault.getCuratorChatHistory());
      });
    } else {
      final nowIso = DateTime.now().toUtc().toIso8601String();
      pending = PendingAthenaChatMessage(
        patientId: patientId,
        cycleId: _activeServerCycleId,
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

    try {
      final request = AthenaChatRequest.createTurn(
        message: text,
        eventType: 'user_message',
        idempotencyKey: pending.idempotencyKey,
        sprintDay: vault?.getAthenaSprintDay() ?? 1,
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
          lastPromptTimeMs: nowMs,
        );
      }

      if (!isUiFenceIntact()) {
        return;
      }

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
      }

      final replyMsgId = response.messageId.trim();
      final curatorMsg = {
        'sender': 'curator',
        'text': response.reply,
        if (replyMsgId.isNotEmpty) 'message_id': replyMsgId,
      };

      setState(() {
        _messages = vault != null
            ? List.from(vault.getCuratorChatHistory())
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

      if (response.emergencyTrigger) {
        _showEmergencyModal();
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
        _restorePendingFromVault(vault: vault, patientId: patientId);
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
        _restorePendingFromVault(vault: vault, patientId: patientId);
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
        _restorePendingFromVault(vault: vault, patientId: patientId);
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
        _restorePendingFromVault(vault: vault, patientId: patientId);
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
        _restorePendingFromVault(vault: vault, patientId: patientId);
        setState(() {
          _isSending = false;
          _errorMessage = errMsg;
        });
      }
    }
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
    return Scaffold(
      backgroundColor: const Color(0xFF0D1117),
      appBar: AppBar(
        backgroundColor: const Color(0xFF161B22),
        elevation: 0,
        iconTheme: const IconThemeData(color: Colors.cyanAccent),
        title: const Row(
          children: [
            Icon(Icons.support_agent_rounded, color: Colors.blueAccent, size: 20),
            SizedBox(width: 8),
            Text(
              "ATHENA CHAT",
              style: TextStyle(
                color: Colors.white,
                fontSize: 14,
                fontWeight: FontWeight.bold,
                letterSpacing: 1.1,
              ),
            ),
          ],
        ),
        actions: [
          IconButton(
            key: const Key('chat_appbar_refresh_button'),
            tooltip: 'Refresh chat history',
            icon: const Icon(Icons.refresh_rounded, color: Colors.cyanAccent, size: 20),
            onPressed: (_isInitializing || _isSending)
                ? null
                : _loadChatHistoryAndInitialize,
          ),
        ],
        bottom: PreferredSize(
          preferredSize: const Size.fromHeight(1.0),
          child: Container(color: Colors.blueAccent.withValues(alpha: 0.3), height: 1.0),
        ),
      ),
      body: _isInitializing
          ? const Center(
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  CircularProgressIndicator(
                    key: Key('chat_initializing_indicator'),
                    color: Colors.cyanAccent,
                  ),
                  SizedBox(height: 16),
                  Text(
                    'ANALYZING VERDICT AND RECOMMENDATIONS...',
                    style: TextStyle(
                      color: Colors.white70,
                      fontSize: 11,
                      fontFamily: 'Courier',
                      letterSpacing: 1.0,
                    ),
                  ),
                ],
              ),
            )
          : Column(
              children: [
                Expanded(
                  child: ListView.builder(
                    key: const Key('chat_messages_list'),
                    controller: _scrollController,
                    padding: const EdgeInsets.all(16),
                    itemCount: _messages.length,
                    itemBuilder: (context, indexVal) {
                      final msg = _messages[indexVal];
                      final isUser = msg['sender'] == 'user';
                      final bool isPendingBubble = isUser &&
                          ((_activePendingMessage != null &&
                                  msg['client_message_id'] ==
                                      _activePendingMessage!.clientMessageId) ||
                              msg['delivery_status'] == 'pending');
                      final String pendingLabel = _isSending
                          ? 'Sending...'
                          : (_activePendingMessage?.state == 'timeout_uncertain'
                              ? 'Pending delivery (timed out) — tap RETRY'
                              : 'Not delivered — tap RETRY');
                      return Align(
                        alignment: isUser ? Alignment.centerRight : Alignment.centerLeft,
                        child: Container(
                          key: Key('chat_bubble_${indexVal}_${isUser ? 'user' : 'curator'}'),
                          margin: const EdgeInsets.symmetric(vertical: 6),
                          constraints: BoxConstraints(
                            maxWidth: MediaQuery.of(context).size.width * 0.8,
                          ),
                          padding: const EdgeInsets.all(12),
                          decoration: BoxDecoration(
                            color: isPendingBubble
                                ? Colors.amberAccent.withValues(alpha: 0.12)
                                : (isUser
                                    ? Colors.blueAccent.withValues(alpha: 0.2)
                                    : const Color(0xFF161B22)),
                            borderRadius: BorderRadius.circular(12),
                            border: Border.all(
                              color: isPendingBubble
                                  ? Colors.amberAccent.withValues(alpha: 0.75)
                                  : (isUser
                                      ? Colors.blueAccent.withValues(alpha: 0.6)
                                      : Colors.cyanAccent.withValues(alpha: 0.3)),
                              width: 1,
                            ),
                          ),
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Text(
                                isUser ? "YOU" : "ATHENA",
                                style: TextStyle(
                                  color: isPendingBubble
                                      ? Colors.amberAccent
                                      : (isUser ? Colors.blueAccent : Colors.cyanAccent),
                                  fontSize: 9,
                                  fontWeight: FontWeight.bold,
                                  letterSpacing: 1.0,
                                ),
                              ),
                              const SizedBox(height: 4),
                              Text(
                                msg['text'] ?? '',
                                style: const TextStyle(
                                  color: Colors.white,
                                  fontSize: 13,
                                  height: 1.3,
                                ),
                              ),
                              if (isPendingBubble) ...[
                                const SizedBox(height: 6),
                                Row(
                                  mainAxisSize: MainAxisSize.min,
                                  children: [
                                    Icon(
                                      _isSending
                                          ? Icons.schedule_rounded
                                          : Icons.warning_amber_rounded,
                                      color: Colors.amberAccent,
                                      size: 12,
                                    ),
                                    const SizedBox(width: 4),
                                    Flexible(
                                      child: Text(
                                        pendingLabel,
                                        key: const Key('chat_pending_status_badge'),
                                        style: const TextStyle(
                                          color: Colors.amberAccent,
                                          fontSize: 10,
                                          fontWeight: FontWeight.w500,
                                        ),
                                      ),
                                    ),
                                  ],
                                ),
                              ],
                            ],
                          ),
                        ),
                      );
                    },
                  ),
                ),
                if (_isSending)
                  const Padding(
                    padding: EdgeInsets.symmetric(horizontal: 16, vertical: 4),
                    child: Align(
                      alignment: Alignment.centerLeft,
                      child: Text(
                        "Athena is typing...",
                        key: Key('chat_typing_indicator'),
                        style: TextStyle(
                          color: Colors.white38,
                          fontSize: 11,
                          fontStyle: FontStyle.italic,
                        ),
                      ),
                    ),
                  ),
                if (_errorMessage != null || _activePendingMessage != null)
                  Container(
                    key: const Key('chat_error_banner'),
                    padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
                    color: Colors.redAccent.withValues(alpha: 0.15),
                    child: Row(
                      children: [
                        const Icon(Icons.error_outline_rounded, color: Colors.redAccent, size: 16),
                        const SizedBox(width: 8),
                        Expanded(
                          child: Text(
                            _errorMessage ??
                                _pendingBannerMessageFor(_activePendingMessage!),
                            style: const TextStyle(color: Colors.redAccent, fontSize: 12),
                          ),
                        ),
                        if (_activePendingMessage != null)
                          TextButton(
                            key: const Key('chat_retry_button'),
                            onPressed: _isSending ? null : _retryPendingMessage,
                            child: const Text(
                              'RETRY',
                              style: TextStyle(
                                color: Colors.cyanAccent,
                                fontWeight: FontWeight.bold,
                                fontSize: 12,
                              ),
                            ),
                          )
                        else
                          TextButton(
                            key: const Key('chat_reload_button'),
                            onPressed: _isInitializing ? null : _loadChatHistoryAndInitialize,
                            child: const Text(
                              'RELOAD',
                              style: TextStyle(
                                color: Colors.cyanAccent,
                                fontWeight: FontWeight.bold,
                                fontSize: 12,
                              ),
                            ),
                          ),
                      ],
                    ),
                  ),
                Container(
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: const Color(0xFF161B22),
                    border: Border(
                      top: BorderSide(color: Colors.white.withValues(alpha: 0.1)),
                    ),
                  ),
                  child: Row(
                    children: [
                      Expanded(
                        child: TextField(
                          key: const Key('chat_input_field'),
                          controller: _textController,
                          enabled: !_isSending,
                          style: const TextStyle(color: Colors.white, fontSize: 13),
                          decoration: InputDecoration(
                            hintText: 'Type your response or question...',
                            hintStyle: const TextStyle(color: Colors.white38, fontSize: 12),
                            filled: true,
                            fillColor: const Color(0xFF0D1117),
                            contentPadding:
                                const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                            border: OutlineInputBorder(
                              borderRadius: BorderRadius.circular(10),
                              borderSide: BorderSide(color: Colors.white.withValues(alpha: 0.1)),
                            ),
                            focusedBorder: OutlineInputBorder(
                              borderRadius: BorderRadius.circular(10),
                              borderSide: const BorderSide(color: Colors.cyanAccent),
                            ),
                          ),
                          onSubmitted: (_) => _sendMessage(),
                        ),
                      ),
                      const SizedBox(width: 8),
                      IconButton(
                        key: const Key('chat_send_button'),
                        icon: const Icon(Icons.send_rounded, color: Colors.cyanAccent),
                        onPressed: _isSending ? null : _sendMessage,
                      ),
                    ],
                  ),
                ),
              ],
            ),
    );
  }
}
