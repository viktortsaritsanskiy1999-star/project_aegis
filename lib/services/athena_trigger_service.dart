import 'package:flutter/material.dart';
import 'vault_service.dart';
import 'time_service.dart';
import 'auth/auth_session_manager.dart';
import 'api/aegis_api_client.dart';
import 'api/vitals_api_models.dart';
import 'api/medical_ai_api_models.dart';

class AthenaTriggerService {
  VoidCallback? _timeListener;
  TimeService? _timeServiceRef;
  VaultService? _vaultServiceRef;
  AegisApiClient? _apiClientRef;
  AuthSessionManager? _authSessionManagerRef;
  VoidCallback? _onWeeklyConsiliumAvailable;
  bool _isProcessing = false;

  AthenaTriggerService();

  bool get isProcessing => _isProcessing;

  void startMonitoring({
    required VaultService vaultService,
    required TimeService timeService,
    required AegisApiClient apiClient,
    required AuthSessionManager authSessionManager,
    VoidCallback? onWeeklyConsiliumAvailable,
  }) {
    _cancelSubscriptions();

    _vaultServiceRef = vaultService;
    _timeServiceRef = timeService;
    _apiClientRef = apiClient;
    _authSessionManagerRef = authSessionManager;
    _onWeeklyConsiliumAvailable = onWeeklyConsiliumAvailable;

    // Server-owned Athena scheduling:
    // AtlasScreen handles passive GET /cascade/status refresh on open, chat return,
    // and app resume. Retain read-only TimeService listener solely for passive
    // status/onWeekly reconciliation without any AI POST calls.
    _timeListener = () {
      debugPrint(
        "⏰ [AthenaTriggerService]: Time change caught in server-owned mode (passive status sync only).",
      );
      checkPassiveServerStatus();
    };
    _timeServiceRef?.addListener(_timeListener!);
  }

  /// Evaluates whether Weekly Consilium availability should be signaled from
  /// authoritative server cascade status and current sprint day.
  static bool isWeeklyConsiliumEligible({
    required ClientCascadeStatusResponse status,
    required int currentSprintDay,
  }) {
    return currentSprintDay >= 7 ||
        status.canStartNextSprint ||
        (status.currentCalendarDay != null &&
            status.currentCalendarDay! >= 7 &&
            !status.isWeeklyConsiliumCompleted) ||
        (status.currentCalendarWeek != null &&
            status.currentCalendarWeek! > 1 &&
            !status.isWeeklyConsiliumCompleted);
  }

  /// Passive server-owned status synchronization (C3-C3.C / C4-A.3).
  /// Strictly read-only (`GET /api/v1/client/cascade/status`):
  /// - Never sends `POST /api/v1/client/chat/athena`.
  /// - Never falls back to `CuratorAgent` or any local AI generation.
  /// - Reconciles C3-C2.2 unread state and triggers `onWeeklyConsiliumAvailable`.
  Future<void> checkPassiveServerStatus({
    VaultService? vaultService,
    AegisApiClient? apiClient,
    AuthSessionManager? authSessionManager,
    VoidCallback? onWeeklyConsiliumAvailable,
  }) async {
    final vault = vaultService ?? _vaultServiceRef;
    final api = apiClient ?? _apiClientRef;
    final auth = authSessionManager ?? _authSessionManagerRef;
    final onWeekly = onWeeklyConsiliumAvailable ?? _onWeeklyConsiliumAvailable;

    if (vault == null || api == null || auth == null) {
      return;
    }

    if (_isProcessing) {
      return;
    }

    if (!auth.isAuthenticated) {
      return;
    }

    final String? startingPatientId = auth.confirmedAttributionPatientId?.trim();
    if (startingPatientId == null || startingPatientId.isEmpty) {
      return;
    }

    final int startingEpoch = vault.sessionEpoch;
    final String? startingCycleId = vault.consiliumCycleId?.trim();
    if (!vault.isConsiliumCompleted ||
        startingCycleId == null ||
        startingCycleId.isEmpty) {
      return;
    }

    _isProcessing = true;
    try {
      final status = await api.getCascadeStatus();

      // Post-async fencing: abort if auth, patient, vault epoch, or cycle changed
      if (!auth.isAuthenticated ||
          auth.confirmedAttributionPatientId?.trim() != startingPatientId ||
          vault.sessionEpoch != startingEpoch ||
          vault.consiliumCycleId?.trim() != startingCycleId) {
        return;
      }

      final statusPatient = status.patientId.trim();
      if (statusPatient.isNotEmpty && statusPatient != startingPatientId) {
        return;
      }

      final statusCycle = status.activeCycleId?.trim();
      if (!status.hasActiveCycle ||
          !status.isPrimaryConsiliumCompleted ||
          statusCycle != startingCycleId) {
        return;
      }

      // Preserve C3-C2.2 unread reconciliation from authoritative server status
      vault.reconcileServerRoutineQuestionUnread(
        cycleId: startingCycleId,
        hasUnansweredRoutineQuestion: status.hasUnansweredRoutineQuestion,
        activeRoutineQuestionId: status.activeRoutineQuestionId,
        expectedPatientId: startingPatientId,
        expectedSessionEpoch: startingEpoch,
      );
      vault.reconcileServerCuratorMessageUnread(
        cycleId: startingCycleId,
        latestCuratorMessageId: status.latestCuratorMessageId,
        expectedPatientId: startingPatientId,
        expectedSessionEpoch: startingEpoch,
      );

      final int currentSprintDay = vault.getAthenaSprintDay();
      if (isWeeklyConsiliumEligible(
        status: status,
        currentSprintDay: currentSprintDay,
      )) {
        debugPrint(
          "🏁 [AthenaTriggerService]: Weekly Consilium eligible (passive server-owned check). Notifying availability.",
        );
        onWeekly?.call();
      }
    } on AegisNetworkException catch (e) {
      debugPrint(
        "📡 [AthenaTriggerService Passive Network Error]: ${e.message}",
      );
    } on AegisTimeoutException catch (e) {
      debugPrint(
        "⏱️ [AthenaTriggerService Passive Timeout Error]: ${e.message}",
      );
    } on AegisApiException catch (e) {
      debugPrint(
        "❌ [AthenaTriggerService Passive API Error]: ${e.statusCode} ${e.message}",
      );
    } catch (e) {
      debugPrint("❌ [AthenaTriggerService Passive Error]: $e");
    } finally {
      _isProcessing = false;
    }
  }

  /// Performs passive read-only status sync with the server and returns `false`
  /// (server-owned Athena scheduling never initiates client-side AI turns).
  Future<bool> checkAndTrigger({
    VaultService? vaultService,
    TimeService? timeService,
    AegisApiClient? apiClient,
    AuthSessionManager? authSessionManager,
    VoidCallback? onWeeklyConsiliumAvailable,
  }) async {
    await checkPassiveServerStatus(
      vaultService: vaultService,
      apiClient: apiClient,
      authSessionManager: authSessionManager,
      onWeeklyConsiliumAvailable: onWeeklyConsiliumAvailable,
    );
    return false;
  }

  void _cancelSubscriptions() {
    if (_timeListener != null && _timeServiceRef != null) {
      _timeServiceRef!.removeListener(_timeListener!);
      _timeListener = null;
    }
  }

  void dispose() {
    _cancelSubscriptions();
    _timeServiceRef = null;
    _vaultServiceRef = null;
    _apiClientRef = null;
    _authSessionManagerRef = null;
    _onWeeklyConsiliumAvailable = null;
  }
}
