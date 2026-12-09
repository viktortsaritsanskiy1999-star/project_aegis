import 'dart:async';
import 'package:flutter/foundation.dart';
import 'vitals_alert_context.dart';
import '../services/time_service.dart';
import '../services/vault_service.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/api/aegis_api_client.dart';
import '../services/api/vitals_api_models.dart';
import '../services/health_data_provider.dart';
import '../services/sync/vitals_sync_queue.dart';

/// Pulse monitor operation states
enum AlertState {
  idle,                  // Standby / standard monitoring mode (every 10 min)
  waitingUserResponse,   // Spike detected, waiting for "Are you exercising?" response
  workoutActive,         // Workout in progress: 1-min interval, blocking screen active
  postWorkoutRecovery,   // Recovery mode: 0-10m: 2m, 10-50m: 5m, 50m+: 10m
  inChatWithAthena,      // User answered "No", control handed over to Athena
  criticalAnomaly,       // Pulse 0 for >= 2 minutes (sensor lost / detached)
  trackingInBackground,  // Kept for backward compatibility
}

/// Model for historical pulse sampling entries
class PulseRecord {
  final DateTime timestamp;
  final int pulse;
  final String phase; // 'workout', 'recovery_0_10', 'recovery_10_50', 'standard'
  final String note;
  final bool isSimulated;
  final String source; // 'watch_sensor', 'manual', 'test_chip', 'time_simulation'
  final String? sessionId;
  final String? externalRecordId;
  final String? cycleId;

  const PulseRecord({
    required this.timestamp,
    required this.pulse,
    required this.phase,
    this.note = '',
    this.isSimulated = false,
    this.source = 'watch_sensor',
    this.sessionId,
    this.externalRecordId,
    this.cycleId,
  });

  Map<String, dynamic> toJson() => {
    'timestamp': timestamp.toIso8601String(),
    'pulse': pulse,
    'phase': phase,
    'note': note,
    'is_simulated': isSimulated,
    'source': source,
    if (sessionId != null) 'session_id': sessionId,
    if (externalRecordId != null) 'external_record_id': externalRecordId,
    if (cycleId != null) 'cycle_id': cycleId,
  };

  factory PulseRecord.fromJson(Map<String, dynamic> json) => PulseRecord(
    timestamp: DateTime.tryParse(json['timestamp']?.toString() ?? '') ?? DateTime.now(),
    pulse: (json['pulse'] as num?)?.toInt() ?? 0,
    phase: json['phase']?.toString() ?? 'workout',
    note: json['note']?.toString() ?? '',
    isSimulated: json['is_simulated'] == true,
    source: json['source']?.toString() ?? 'watch_sensor',
    sessionId: json['session_id']?.toString(),
    externalRecordId: json['external_record_id']?.toString(),
    cycleId: json['cycle_id']?.toString(),
  );
}

/// Structured outcome of an explicit Mode 2 activity response (`Yes` / `No`)
/// routed through `POST /api/v1/vitals/mode2/workout-response` (C3-C1).
@immutable
class Mode2ActivityResponseResult {
  final bool succeeded;
  final bool isWorkout;
  final Mode2EpisodeSummaryResponse? episode;
  final bool emergencyTrigger;
  final String? lastAthenaReply;
  final String? idempotencyKey;
  final String? sessionId;
  final bool isPending;
  final bool isConflictBlocked;
  final bool isValidationRejected;
  final bool isSimulatedBlocked;
  final bool discardedDueToSessionSwitch;
  final String? errorCode;
  final String? errorMessage;

  const Mode2ActivityResponseResult({
    required this.succeeded,
    required this.isWorkout,
    this.episode,
    this.emergencyTrigger = false,
    this.lastAthenaReply,
    this.idempotencyKey,
    this.sessionId,
    this.isPending = false,
    this.isConflictBlocked = false,
    this.isValidationRejected = false,
    this.isSimulatedBlocked = false,
    this.discardedDueToSessionSwitch = false,
    this.errorCode,
    this.errorMessage,
  });
}

/// Immutable descriptor of a server-authoritative critical Mode 2 escalation
/// detected while a WorkoutSession was active.
@immutable
class WorkoutEmergencyEscalation {
  final String episodeId;
  final String? emergencyChatId;
  final bool emergencyTrigger;
  final DateTime escalatedAtUtc;

  const WorkoutEmergencyEscalation({
    required this.episodeId,
    this.emergencyChatId,
    this.emergencyTrigger = true,
    required this.escalatedAtUtc,
  });
}

/// Per-patient isolated runtime snapshot for workout pulse log preservation across logout/re-login.
class _PatientVitalsRuntimeSnapshot {
  final List<PulseRecord> workoutPulseLog;
  final String? cycleId;

  const _PatientVitalsRuntimeSnapshot({
    required this.workoutPulseLog,
    this.cycleId,
  });
}

/// Pulse analysis, workout tracking, and adaptive monitoring service
class VitalsMonitorService extends ChangeNotifier {
  TimeService _timeService;
  final VaultService _vaultService;
  AuthSessionManager? _authSessionManager;
  AegisApiClient? _apiClient;
  VitalsSyncQueue? _syncQueue;
  bool _isDisposed = false;

  String? _activePatientId;
  String? _activeCycleId;
  int _sessionEpoch = 0;
  final Map<String, _PatientVitalsRuntimeSnapshot> _patientSnapshots = {};

  String? get activePatientId => _activePatientId;
  String? get activeCycleId => _activeCycleId;
  int get sessionEpoch => _sessionEpoch;

  AlertState currentState = AlertState.idle;

  final List<int> _pulseBuffer = []; // Pulse measurement history (last 10 points, UI/diagnostics only)
  int _baselinePulse = 60;          // Display baseline (strictly synchronized from Backend authoritative baseline when available)
  int? _authoritativeBaselinePulse; // HR-02: Authoritative server baseline from HR-01 / monitoring directive
  String _authoritativeBaselineSource = 'unavailable';
  bool _authoritativeParametersAvailable = false;
  int _currentPulse = 70;           // Latest pulse reading
  String _lastPulseSource = 'unknown';
  bool _lastPulseIsSimulated = false;

  int get currentPulse => _currentPulse;
  int get baselinePulse => _authoritativeBaselinePulse ?? _baselinePulse;
  int? get authoritativeBaselinePulse => _authoritativeBaselinePulse;
  String get authoritativeBaselineSource => _authoritativeBaselineSource;
  bool get authoritativeParametersAvailable => _authoritativeParametersAvailable;
  List<int> get pulseBuffer => List.unmodifiable(_pulseBuffer);

  /// HR-02: Synchronizes read-only authoritative monitoring baseline strictly from Backend
  /// (`monitoring_directive.observation_thresholds` / HR-01 `authoritative_clinical_baseline`).
  /// Never computes a local fallback baseline from incoming telemetry.
  void syncAuthoritativeMonitoringParameters({
    int? referenceBaselineBpm,
    String referenceBaselineSource = 'unavailable',
    bool authoritativeParametersAvailable = false,
  }) {
    final int? validBaseline =
        (referenceBaselineBpm != null && referenceBaselineBpm >= 20 && referenceBaselineBpm <= 300)
            ? referenceBaselineBpm
            : null;
    _authoritativeBaselinePulse = validBaseline;
    _authoritativeBaselineSource =
        validBaseline != null ? referenceBaselineSource : 'unavailable';
    _authoritativeParametersAvailable =
        authoritativeParametersAvailable && validBaseline != null;
    if (validBaseline != null) {
      _baselinePulse = validBaseline;
    }
    if (!_isDisposed) notifyListeners();
  }

  VitalsAlertContext? currentEvent;

  // Workout timing & logging
  DateTime? _workoutStartTime;
  DateTime? _workoutEndTime;
  DateTime? _lastRecordedTime;
  DateTime? _zeroPulseStartTime;
  DateTime? _anomalyDetectedTime;
  DateTime? _activityConfirmedTime;
  String? _currentSessionId;
  String? criticalAnomalyReason;

  // Server Mode 2 coordination state (C3-C1 / C3-C1.2)
  bool _isSubmittingMode2Response = false;
  Future<Mode2ActivityResponseResult>? _activeMode2SubmissionFuture;
  bool _isWorkoutServerConfirmed = false;
  bool _isCurrentWorkoutSimulated = false;
  String? _confirmedServerEpisodeId;
  String? _activeWorkoutConfirmationRequestId;
  VitalsAlertContext? _reconfirmationAlertContext;
  final Set<String> _resolvedWorkoutConfirmationRequestIds = <String>{};
  final Set<String> _handledServerEscalationEpisodeIds = <String>{};
  WorkoutEmergencyEscalation? _pendingWorkoutEmergencyEscalation;
  bool _pendingEmergencyTrigger = false;
  String? _lastMode2ErrorMessage;
  String? _lastMode2ErrorCode;
  int? _lastHandledSpikeEpochMs;

  // TECH-01A Task B (Gap #7): Bounded automatic retry state for PendingMode2ResponseOperation.
  Timer? _mode2AutoRetryTimer;
  int _mode2AutoRetryAttempts = 0;
  String? _mode2AutoRetryKey;
  DateTime? _lastObservedSyncSuccessAt;
  final List<Duration> _mode2AutoRetryDelays;
  static const List<Duration> defaultMode2AutoRetryDelays = <Duration>[
    Duration(seconds: 15),
    Duration(seconds: 30),
    Duration(seconds: 60),
    Duration(seconds: 120),
  ];
  static const Duration nonWorkoutMode2MaxAge = Duration(minutes: 15);
  static const Duration inactiveWorkoutMode2MaxAge = Duration(minutes: 30);

  /// Optional S4-C hook notified whenever Flutter confirms YES/NO so Android & Wear OS
  /// notifications for the same canonical `request_id` are immediately synchronized.
  void Function(String requestId, bool isWorkout)? onWorkoutConfirmationSubmitted;

  String? get activeWorkoutConfirmationRequestId => _activeWorkoutConfirmationRequestId;
  bool get hasPendingWorkoutReconfirmation =>
      currentState == AlertState.workoutActive &&
      _reconfirmationAlertContext != null &&
      _activeWorkoutConfirmationRequestId != null;
  bool get isAwaitingWorkoutConfirmation =>
      currentState == AlertState.waitingUserResponse || hasPendingWorkoutReconfirmation;
  VitalsAlertContext? get activeConfirmationEvent => _reconfirmationAlertContext ?? currentEvent;

  DateTime? get workoutStartTime => _workoutStartTime;
  DateTime? get workoutEndTime => _workoutEndTime;
  String? get currentSessionId => _currentSessionId;

  bool get isSubmittingMode2Response => _isSubmittingMode2Response;
  bool get isWorkoutServerConfirmed => _isWorkoutServerConfirmed;
  bool get isCurrentWorkoutSimulated {
    if (_isCurrentWorkoutSimulated) return true;
    if (currentEvent?.isProvenanceSimulated == true) return true;
    final sid = _currentSessionId;
    if (sid != null && _vaultService.isWorkoutSessionSimulated(sid)) return true;
    return false;
  }
  bool get hasUnconfirmedWorkout =>
      currentState == AlertState.workoutActive &&
      !_isWorkoutServerConfirmed &&
      !isCurrentWorkoutSimulated;
  String? get confirmedServerEpisodeId => _confirmedServerEpisodeId;
  bool get pendingEmergencyTrigger => _pendingEmergencyTrigger;
  WorkoutEmergencyEscalation? get pendingWorkoutEmergencyEscalation =>
      _pendingWorkoutEmergencyEscalation;

  bool hasHandledServerEscalationEpisode(String? episodeId) {
    final clean = episodeId?.trim() ?? '';
    return clean.isNotEmpty && _handledServerEscalationEpisodeIds.contains(clean);
  }

  WorkoutEmergencyEscalation? consumePendingWorkoutEmergencyEscalation() {
    final pending = _pendingWorkoutEmergencyEscalation;
    _pendingWorkoutEmergencyEscalation = null;
    if (pending != null) {
      _pendingEmergencyTrigger = false;
    }
    return pending;
  }
  String? get lastMode2ErrorMessage => _lastMode2ErrorMessage;
  String? get lastMode2ErrorCode => _lastMode2ErrorCode;

  PendingMode2ResponseOperation? get pendingMode2ResponseOperation =>
      _vaultService.getPendingMode2ResponseOperationForCycle(
        _resolveEffectiveCycleId(),
        expectedPatientId: _activePatientId,
      );

  bool get hasPendingMode2Response => pendingMode2ResponseOperation != null;

  /// Clears the pending emergency flag once the UI has presented [EmergencyMedicalModal].
  void acknowledgePendingEmergencyTrigger() {
    if (!_pendingEmergencyTrigger) return;
    _pendingEmergencyTrigger = false;
    if (!_isDisposed) {
      notifyListeners();
    }
  }

  /// Optional listener notified when a workout finishes, receiving (sessionId, completedAt)
  void Function(String? sessionId, DateTime completedAt)? onWorkoutCompleted;

  final List<PulseRecord> _workoutPulseLog = [];
  List<PulseRecord> get workoutPulseLog => List.unmodifiable(_workoutPulseLog);

  /// Constructor accepts TimeService and VaultService
  VitalsMonitorService(
    this._timeService,
    this._vaultService, {
    AuthSessionManager? authSessionManager,
    AegisApiClient? apiClient,
    VitalsSyncQueue? syncQueue,
    List<Duration>? mode2AutoRetryDelays,
  })  : _apiClient = apiClient,
        _syncQueue = syncQueue,
        _mode2AutoRetryDelays =
            mode2AutoRetryDelays ?? defaultMode2AutoRetryDelays {
    _activePatientId = _normalizePatientId(
      authSessionManager?.confirmedAttributionPatientId ?? _vaultService.activePatientId,
    );
    _activeCycleId = _resolveAuthoritativeCycleId();
    _timeService.addListener(_onTimeShifted);
    _vaultService.addListener(_onVaultChanged);
    if (_syncQueue != null) {
      _lastObservedSyncSuccessAt = _syncQueue!.lastSyncSuccessAt;
      _syncQueue!.addListener(_onSyncQueueChanged);
    }
    if (authSessionManager != null) {
      bindAuthSessionManager(authSessionManager);
    }
  }

  /// Binds the production [AegisApiClient] used for server Mode 2 explicit responses.
  void bindApiClient(AegisApiClient? apiClient) {
    _apiClient = apiClient;
  }

  /// Binds [VitalsSyncQueue] so active server-confirmed `cycle_id` and connectivity recovery are coordinated.
  void bindSyncQueue(VitalsSyncQueue? syncQueue) {
    if (identical(_syncQueue, syncQueue)) return;
    _syncQueue?.removeListener(_onSyncQueueChanged);
    _syncQueue = syncQueue;
    _lastObservedSyncSuccessAt = syncQueue?.lastSyncSuccessAt;
    syncQueue?.addListener(_onSyncQueueChanged);
    _syncActiveCycleFromQueueIfAuthorized();
  }

  void _onSyncQueueChanged() {
    if (_isDisposed) return;
    _syncActiveCycleFromQueueIfAuthorized();
    final syncSuccessAt = _syncQueue?.lastSyncSuccessAt;
    if (syncSuccessAt != null && syncSuccessAt != _lastObservedSyncSuccessAt) {
      _lastObservedSyncSuccessAt = syncSuccessAt;
      unawaited(retryPendingMode2ResponseIfEligible(isAutomatic: true));
    }
  }

  /// Resolves the authoritative cycle ID strictly for [_activePatientId],
  /// preferring the live server-confirmed [VitalsSyncQueue.activeCycleId] (e.g. after NEO cycle switch)
  /// over an older cached [VaultService.activeOnboardingCycleId].
  String? _resolveAuthoritativeCycleId({String? forPatientId}) {
    final targetPatient = _normalizePatientId(forPatientId ?? _activePatientId);
    final queue = _syncQueue;
    if (queue != null) {
      final queueCycle = queue.activeCycleId?.trim();
      final queuePatient = _normalizePatientId(queue.activePatientId);
      final patientMatches = targetPatient == null ||
          queuePatient == null ||
          queuePatient == targetPatient;
      if (patientMatches && queueCycle != null && queueCycle.isNotEmpty) {
        return queueCycle;
      }
    }
    if (targetPatient == null ||
        targetPatient == _normalizePatientId(_vaultService.activePatientId)) {
      final vaultCycle = _vaultService.activeOnboardingCycleId?.trim();
      if (vaultCycle != null && vaultCycle.isNotEmpty) {
        return vaultCycle;
      }
    }
    return null;
  }

  void _syncActiveCycleFromQueueIfAuthorized() {
    final queue = _syncQueue;
    if (queue == null) return;
    final queueCycle = queue.activeCycleId?.trim();
    if (queueCycle == null || queueCycle.isEmpty) return;
    final queuePatient = _normalizePatientId(queue.activePatientId);
    if (_activePatientId != null &&
        queuePatient != null &&
        queuePatient != _activePatientId) {
      return;
    }
    if (_applyCycleTransitionIfNeeded(queueCycle) && !_isDisposed) {
      notifyListeners();
    }
  }

  bool _applyCycleTransitionIfNeeded(String? newCycleId) {
    final cleanNew = (newCycleId != null && newCycleId.trim().isNotEmpty)
        ? newCycleId.trim()
        : null;
    if (cleanNew == _activeCycleId) return false;
    final bool hadPriorCycle = _activeCycleId != null && _activeCycleId!.isNotEmpty;
    _activeCycleId = cleanNew;
    // HR-02 / HR-03A (G-09): Clear authoritative baseline AND stale workout/recovery/Mode 2
    // session state across cycle boundaries (e.g., Cycle 1 -> NEO Cycle 2).
    _authoritativeBaselinePulse = null;
    _authoritativeBaselineSource = 'unavailable';
    _authoritativeParametersAvailable = false;
    _baselinePulse = 60;
    if (hadPriorCycle) {
      _clearActiveMonitoringRuntimeStateLocked();
    }
    return true;
  }

  void _cancelMode2AutoRetryTimer({bool resetAttempts = false}) {
    _mode2AutoRetryTimer?.cancel();
    _mode2AutoRetryTimer = null;
    if (resetAttempts) {
      _mode2AutoRetryAttempts = 0;
      _mode2AutoRetryKey = null;
    }
  }

  void _scheduleMode2AutoRetryIfEligible(PendingMode2ResponseOperation op) {
    if (_isDisposed || _activePatientId == null || _apiClient == null) return;
    if (op.isBlocked ||
        op.isProvenanceSimulated ||
        op.errorCode == 'mode2_not_found' ||
        op.errorCode == 'auth_required') {
      _cancelMode2AutoRetryTimer(resetAttempts: true);
      return;
    }
    if (_mode2AutoRetryKey != op.idempotencyKey) {
      _mode2AutoRetryKey = op.idempotencyKey;
      _mode2AutoRetryAttempts = 0;
    }
    if (_mode2AutoRetryAttempts >= _mode2AutoRetryDelays.length) {
      return;
    }
    final delay = _mode2AutoRetryDelays[_mode2AutoRetryAttempts];
    _mode2AutoRetryTimer?.cancel();
    _mode2AutoRetryTimer = Timer(delay, () {
      _mode2AutoRetryTimer = null;
      if (_isDisposed) return;
      _mode2AutoRetryAttempts++;
      unawaited(retryPendingMode2ResponseIfEligible(isAutomatic: true));
    });
  }

  static String? _normalizePatientId(String? rawId) {
    if (rawId == null) return null;
    final trimmed = rawId.trim();
    return trimmed.isEmpty ? null : trimmed;
  }

  /// Binds an [AuthSessionManager] to enforce patient-level workout and monitoring state isolation.
  /// Normal token refreshes of the same patient do not reset workout state.
  void bindAuthSessionManager(AuthSessionManager? manager) {
    if (identical(_authSessionManager, manager)) return;
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    _authSessionManager = manager;
    if (manager != null) {
      manager.addListener(_onAuthSessionChanged);
      _onAuthSessionChanged();
    }
  }

  void _onAuthSessionChanged() {
    final manager = _authSessionManager;
    if (manager == null) return;
    final confirmedId = _normalizePatientId(manager.confirmedAttributionPatientId);
    final bool samePatient = confirmedId != null && confirmedId == _activePatientId;
    _handlePatientTransition(confirmedId);
    if (samePatient &&
        manager.status == AuthSessionStatus.authenticated &&
        pendingMode2ResponseOperation?.errorCode == 'auth_required') {
      unawaited(retryPendingMode2ResponseIfEligible(isAutomatic: true));
    }
  }

  void _onVaultChanged() {
    if (_authSessionManager != null) {
      final confirmedId = _normalizePatientId(_authSessionManager!.confirmedAttributionPatientId);
      if (confirmedId != _activePatientId) {
        _handlePatientTransition(confirmedId);
        return;
      }
    } else {
      final vaultPatientId = _normalizePatientId(_vaultService.activePatientId);
      if (vaultPatientId != _activePatientId) {
        _handlePatientTransition(vaultPatientId);
        return;
      }
    }
    if (_activePatientId == _normalizePatientId(_vaultService.activePatientId)) {
      final String? newCycleId = _resolveAuthoritativeCycleId();
      _applyCycleTransitionIfNeeded(newCycleId);
      // If a pending Mode 2 response was hydrated from encrypted Vault after app restart,
      // notify listeners without blindly firing any network/AI request.
      if (!_isDisposed && _vaultService.pendingMode2ResponseOperation != null) {
        final pending = _vaultService.pendingMode2ResponseOperation!;
        if (pending.isWorkout &&
            pending.sessionId != null &&
            _currentSessionId == null &&
            _vaultService.hasWorkoutSession(pending.sessionId!)) {
          _currentSessionId = pending.sessionId;
          _isWorkoutServerConfirmed = false;
        }
        notifyListeners();
      }
    }
  }

  /// HR-03A (G-09): Clears stale local workout / recovery / confirmation / Mode 2 UI state
  /// when Backend disables monitoring (`hr_observation_enabled == false`) or on cycle rollover.
  void resetForMonitoringDisabled() {
    final bool wasActive = currentState != AlertState.idle ||
        _currentSessionId != null ||
        _confirmedServerEpisodeId != null ||
        _activeWorkoutConfirmationRequestId != null ||
        _pendingWorkoutEmergencyEscalation != null;
    _clearActiveMonitoringRuntimeStateLocked();
    if (wasActive && !_isDisposed) {
      notifyListeners();
    }
  }

  void _clearActiveMonitoringRuntimeStateLocked() {
    _cancelMode2AutoRetryTimer(resetAttempts: true);
    currentState = AlertState.idle;
    currentEvent = null;
    criticalAnomalyReason = null;
    _workoutStartTime = null;
    _workoutEndTime = null;
    _lastRecordedTime = null;
    _zeroPulseStartTime = null;
    _anomalyDetectedTime = null;
    _activityConfirmedTime = null;
    _currentSessionId = null;
    _isSubmittingMode2Response = false;
    _activeMode2SubmissionFuture = null;
    _isWorkoutServerConfirmed = false;
    _isCurrentWorkoutSimulated = false;
    _confirmedServerEpisodeId = null;
    _activeWorkoutConfirmationRequestId = null;
    _reconfirmationAlertContext = null;
    _resolvedWorkoutConfirmationRequestIds.clear();
    _handledServerEscalationEpisodeIds.clear();
    _pendingWorkoutEmergencyEscalation = null;
    _pendingEmergencyTrigger = false;
    _lastMode2ErrorMessage = null;
    _lastMode2ErrorCode = null;
    _lastHandledSpikeEpochMs = null;
    _pulseBuffer.clear();
  }

  /// Explicitly updates active patient attribution (e.g. for testing or direct session transitions).
  /// If [patientId] equals the current [_activePatientId] (such as during a token refresh),
  /// active workout and monitoring state are preserved untouched.
  void setActivePatientId(String? patientId) {
    _handlePatientTransition(_normalizePatientId(patientId));
  }

  void _handlePatientTransition(String? newPatientId) {
    if (newPatientId == _activePatientId) {
      // Same patient (including token refresh / rotation): preserve active workout and pulse buffer!
      if (_activePatientId == _normalizePatientId(_vaultService.activePatientId)) {
        final resolved = _resolveAuthoritativeCycleId(forPatientId: _activePatientId);
        if (resolved != null && resolved.isNotEmpty) {
          _activeCycleId = resolved;
        }
      }
      return;
    }

    // If transitioning from an initial unattributed state into the first authenticated patient
    // while no workout/alert is active and no prior patient existed, bind without wiping if idle.
    final prevPatientId = _activePatientId;
    if (prevPatientId != null) {
      _patientSnapshots[prevPatientId] = _PatientVitalsRuntimeSnapshot(
        workoutPulseLog: List<PulseRecord>.from(_workoutPulseLog),
        cycleId: _activeCycleId,
      );
    }

    _sessionEpoch++;
    _activePatientId = newPatientId;
    _activeCycleId = _resolveAuthoritativeCycleId(forPatientId: newPatientId);

    // Immediately clear all active workout, alert, modal, and transient pulse state
    _cancelMode2AutoRetryTimer(resetAttempts: true);
    currentState = AlertState.idle;
    currentEvent = null;
    criticalAnomalyReason = null;
    _workoutStartTime = null;
    _workoutEndTime = null;
    _lastRecordedTime = null;
    _zeroPulseStartTime = null;
    _anomalyDetectedTime = null;
    _activityConfirmedTime = null;
    _currentSessionId = null;
    _isSubmittingMode2Response = false;
    _activeMode2SubmissionFuture = null;
    _isWorkoutServerConfirmed = false;
    _isCurrentWorkoutSimulated = false;
    _confirmedServerEpisodeId = null;
    _activeWorkoutConfirmationRequestId = null;
    _reconfirmationAlertContext = null;
    _resolvedWorkoutConfirmationRequestIds.clear();
    _handledServerEscalationEpisodeIds.clear();
    _pendingWorkoutEmergencyEscalation = null;
    _pendingEmergencyTrigger = false;
    _lastMode2ErrorMessage = null;
    _lastMode2ErrorCode = null;
    _lastHandledSpikeEpochMs = null;
    _pulseBuffer.clear();
    _workoutPulseLog.clear();
    _currentPulse = 70;
    _baselinePulse = 60;
    _authoritativeBaselinePulse = null;
    _authoritativeBaselineSource = 'unavailable';
    _authoritativeParametersAvailable = false;
    _lastPulseSource = 'unknown';
    _lastPulseIsSimulated = false;

    // If the returning patient has a saved snapshot in this runtime, restore only their pulse log history
    if (newPatientId != null && _patientSnapshots.containsKey(newPatientId)) {
      final restored = _patientSnapshots[newPatientId]!;
      _workoutPulseLog.addAll(restored.workoutPulseLog);
      _activeCycleId ??= restored.cycleId;
    }

    debugPrint(
      "🔐 [VitalsMonitor]: Patient transition ($prevPatientId -> $newPatientId), epoch=$_sessionEpoch. Active workout/alert state reset to AlertState.idle.",
    );
    notifyListeners();
  }

  /// Update TimeService reference on provider rebuild
  void updateTimeService(TimeService newTimeService) {
    _timeService.removeListener(_onTimeShifted);
    _timeService = newTimeService;
    _timeService.addListener(_onTimeShifted);
  }

  /// Helper to record a pulse point into the workout/recovery log
  void _recordLog(
    DateTime time,
    int pulse,
    String phase, [
    String note = '',
    bool isSimulated = false,
    String source = 'watch_sensor',
    String? sessionId,
    String? externalRecordId,
  ]) {
    final resolvedSid = sessionId ?? _currentSessionId;
    final cleanExt = externalRecordId?.trim();
    final int tsMs = time.toUtc().millisecondsSinceEpoch;
    final bool isDuplicate = _workoutPulseLog.any((existing) {
      if (cleanExt != null &&
          cleanExt.isNotEmpty &&
          existing.externalRecordId == cleanExt) {
        return true;
      }
      return existing.sessionId == resolvedSid &&
          existing.phase == phase &&
          existing.pulse == pulse &&
          existing.timestamp.toUtc().millisecondsSinceEpoch == tsMs;
    });
    if (isDuplicate) return;

    _workoutPulseLog.add(PulseRecord(
      timestamp: time,
      pulse: pulse,
      phase: phase,
      note: note,
      isSimulated: isSimulated,
      source: source,
      sessionId: resolvedSid,
      externalRecordId: (cleanExt != null && cleanExt.isNotEmpty) ? cleanExt : null,
      cycleId: _activeCycleId,
    ));
    _lastRecordedTime = time;
    debugPrint("📝 [VitalsMonitor Log]: $pulse bpm ($phase${note.isNotEmpty ? ', $note' : ''}${isSimulated ? ', SIMULATED' : ''}) at $time");
  }

  /// Restores a delayed / buffered watch measurement captured during the active WorkoutSession
  /// (e.g. after Bluetooth reconnect) strictly by original `measured_at` timestamp WITHOUT
  /// invoking live Mode 2 spike detection or fabricating synthetic data.
  bool recordBufferedWorkoutPulse({
    required int pulse,
    required DateTime timestamp,
    String source = 'watch_sensor',
    bool isSimulated = false,
    String? externalRecordId,
  }) {
    if (currentState != AlertState.workoutActive || _currentSessionId == null) {
      return false;
    }
    if (pulse < 20 || pulse > 300) return false;
    final DateTime? startUtc = _workoutStartTime?.toUtc();
    final DateTime sampleUtc = timestamp.toUtc();
    if (startUtc != null && sampleUtc.isBefore(startUtc)) {
      return false;
    }

    final int prevCount = _workoutPulseLog.length;
    _recordLog(
      timestamp,
      pulse,
      'workout',
      '',
      isSimulated,
      source,
      _currentSessionId,
      externalRecordId,
    );
    if (_workoutPulseLog.length == prevCount) {
      return false; // Deduplicated
    }

    _vaultService.addHeartRateSample(
      sessionId: _currentSessionId,
      timestamp: timestamp,
      pulse: pulse,
      phase: 'workout',
      source: source,
      isSimulated: isSimulated,
    );
    if (!_isDisposed) notifyListeners();
    return true;
  }

  /// Returns required batch delivery interval in minutes depending on the current phase (HR-02):
  /// - Workout: 1 min (60s)
  /// - Recovery 0–10 min: 2 min (120s)
  /// - Recovery 10–50 min: 5 min (300s)
  /// - Normal / 50+ min: 5 min (300s)
  int getRequiredIntervalMinutes() {
    if (currentState == AlertState.workoutActive) {
      return 1; // During workout: every 1 minute (60s)
    }
    if (currentState == AlertState.postWorkoutRecovery && _workoutEndTime != null) {
      final elapsed = _timeService.now.difference(_workoutEndTime!).inMinutes;
      if (elapsed < 10) {
        return 2; // 0 to 10 min: every 2 minutes (120s)
      } else if (elapsed < 50) {
        return 5; // 10 to 50 min: every 5 minutes (300s)
      } else {
        return 5; // 50+ min: normal monitoring (300s)
      }
    }
    return 5; // Default normal monitoring: every 5 minutes (300s)
  }

  /// Main entry method: called when a new pulse value arrives from the watch/panel/tests
  void onNewPulseRead(
    int newPulse, {
    DateTime? timestamp,
    String source = 'watch_sensor',
    bool isSimulated = false,
    int? spo2,
    String? externalRecordId,
  }) {
    final DateTime effectiveTime = timestamp ?? _timeService.now;

    // 1. Zero pulse check (sensor lost / detached anomaly) runs before technical 20..300 filter
    if (newPulse == 0) {
      _currentPulse = 0;
      _lastPulseSource = source;
      _lastPulseIsSimulated = isSimulated;
      _checkZeroPulseAnomaly(0, effectiveTime);
      notifyListeners();
      return;
    }

    // HR-02: Enforce technical admissibility bounds (20..300 BPM) BEFORE buffer or clinical analysis
    // so glitches such as bpm=15 can never pollute _pulseBuffer or trigger alerts.
    if (newPulse < 20 || newPulse > 300) {
      debugPrint("⚠️ [VitalsMonitor]: Technically invalid pulse ($newPulse bpm outside 20..300). Rejected.");
      return;
    }

    _currentPulse = newPulse;
    _lastPulseSource = source;
    _lastPulseIsSimulated = isSimulated;

    _pulseBuffer.add(newPulse);
    if (_pulseBuffer.length > 10) {
      _pulseBuffer.removeAt(0); // Keep last 10 valid points for diagnostics only (never baseline!)
    }

    debugPrint("📥 [VitalsMonitor]: New pulse: $newPulse bpm at $effectiveTime (Buffer: ${_pulseBuffer.length}, AuthBaseline: $_authoritativeBaselinePulse [$_authoritativeBaselineSource], State: $currentState, Source: $source, Simulated: $isSimulated)");

    _checkZeroPulseAnomaly(newPulse, effectiveTime);
    if (currentState == AlertState.criticalAnomaly) {
      notifyListeners();
      return;
    }

    final int sampleEpochMs = effectiveTime.toUtc().millisecondsSinceEpoch;
    final bool isStaleAlreadyHandledSpike = _lastHandledSpikeEpochMs != null &&
        sampleEpochMs <= _lastHandledSpikeEpochMs!;

    // 2. State-specific handling
    switch (currentState) {
      case AlertState.idle:
      case AlertState.trackingInBackground:
        if (isStaleAlreadyHandledSpike) {
          debugPrint(
            "⏭️ [VitalsMonitor]: Ignoring delayed/historical pulse ($newPulse bpm at $effectiveTime) at or before already-handled spike.",
          );
          notifyListeners();
          break;
        }
        if (newPulse >= 140) {
          // HR-02: Never compute a local min(previousValues) baseline; use authoritative server baseline if available.
          if (_authoritativeBaselinePulse != null) {
            _baselinePulse = _authoritativeBaselinePulse!;
          }
          _triggerSpikeAlert(
            newPulse,
            timestamp: effectiveTime,
            reason: "Высокий пульс ($newPulse bpm >= 140)",
            source: source,
            isSimulated: isSimulated,
            spo2: spo2,
          );
        } else {
          _analyzeForSpike(
            newPulse,
            timestamp: effectiveTime,
            source: source,
            isSimulated: isSimulated,
            spo2: spo2,
          );
        }
        break;

      case AlertState.workoutActive:
        _recordLog(
          effectiveTime,
          newPulse,
          'workout',
          '',
          isSimulated,
          source,
          _currentSessionId,
          externalRecordId,
        );
        if (_currentSessionId != null) {
          _vaultService.addHeartRateSample(
            sessionId: _currentSessionId,
            timestamp: effectiveTime,
            pulse: newPulse,
            phase: 'workout',
            source: source,
            isSimulated: isSimulated,
          );
        }
        notifyListeners();
        break;

      case AlertState.postWorkoutRecovery:
        // Anomaly: Pulse 140+ during recovery triggers the alert cycle again
        // (unless this is a delayed reading from the already-handled spike timestamp).
        if (newPulse >= 140 && !isStaleAlreadyHandledSpike) {
          debugPrint("🚨 [VitalsMonitor]: Pulse $newPulse bpm >= 140 during recovery! Restarting alert cycle.");
          _triggerSpikeAlert(
            newPulse,
            timestamp: effectiveTime,
            reason: "Скачок пульса после тренировки ($newPulse bpm)",
            source: source,
            isSimulated: isSimulated,
            spo2: spo2,
          );
          return;
        }

        // Check adaptive sampling interval
        final interval = getRequiredIntervalMinutes();
        if (_lastRecordedTime == null ||
            effectiveTime.difference(_lastRecordedTime!).inMinutes >= interval) {
          final elapsed = _workoutEndTime != null
              ? effectiveTime.difference(_workoutEndTime!).inMinutes
              : 0;
          final phase = elapsed < 10
              ? 'recovery_0_10 (каждые 2 мин)'
              : (elapsed < 50 ? 'recovery_10_50 (каждые 5 мин)' : 'standard (каждые 5 мин)');

          _recordLog(effectiveTime, newPulse, phase, '', isSimulated, source, _currentSessionId);
          if (_currentSessionId != null) {
            _vaultService.addHeartRateSample(
              sessionId: _currentSessionId,
              timestamp: effectiveTime,
              pulse: newPulse,
              phase: phase,
              source: source,
              isSimulated: isSimulated,
            );
          }
        }

        // Check physiological recovery end (HR-02: only when authoritative baseline is available)
        if (_authoritativeBaselinePulse != null &&
            newPulse <= (_authoritativeBaselinePulse! * 1.15) &&
            _currentSessionId != null) {
          _vaultService.recordPhysiologicalEnd(
            sessionId: _currentSessionId!,
            physiologicalEndTime: effectiveTime,
          );
        }
        notifyListeners();
        break;

      case AlertState.waitingUserResponse:
      case AlertState.inChatWithAthena:
      case AlertState.criticalAnomaly:
        notifyListeners();
        break;
    }
  }

  /// Checks if pulse has stayed at 0 bpm for 2 or more minutes
  void _checkZeroPulseAnomaly(int pulse, [DateTime? time]) {
    final effectiveTime = time ?? _timeService.now;
    if (pulse == 0) {
      _zeroPulseStartTime ??= effectiveTime;
      final minutesZero = effectiveTime.difference(_zeroPulseStartTime!).inMinutes;
      if (minutesZero >= 2) {
        _triggerCriticalAnomaly("Возможная потеря сигнала датчика: пульс 0 уд/мин зафиксирован в течение $minutesZero мин. Проверьте контакт устройства.");
      }
    } else {
      _zeroPulseStartTime = null;
    }
  }

  /// Triggers a critical medical anomaly (e.g. 0 pulse for 2 minutes)
  void _triggerCriticalAnomaly(String reason) {
    debugPrint("⚠️⚠️⚠️ [VitalsMonitor CRITICAL]: $reason");
    currentState = AlertState.criticalAnomaly;
    criticalAnomalyReason = reason;
    notifyListeners();
  }

  /// HR-02: Sharp spike detection algorithm strictly using Chief Doctor Argon thresholds
  /// and Backend authoritative baseline (NO independent client min-buffer baseline calculator).
  void _analyzeForSpike(
    int currentPulse, {
    DateTime? timestamp,
    String source = 'watch_sensor',
    bool isSimulated = false,
    int? spo2,
  }) {
    // Technical bounds check (20..300 BPM)
    if (currentPulse < 20 || currentPulse > 300) {
      return;
    }

    // Independent critical low guardrail (<= 40 bpm) works even when Argon thresholds/baseline unavailable
    if (currentPulse <= 40) {
      _triggerSpikeAlert(
        currentPulse,
        timestamp: timestamp,
        reason: "Критическая брадикардия ($currentPulse bpm <= 40)",
        source: source,
        isSimulated: isSimulated,
        spo2: spo2,
      );
      return;
    }

    final VitalsThresholds? doctorThresholds = _vaultService.getVitalsThresholds();

    if (doctorThresholds == null) {
      debugPrint("⏸️ [VitalsMonitor]: Chief Doctor thresholds are not formed yet. Analysis blocked.");
      return;
    }

    // HR-02: Use strictly authoritative Backend baseline when available.
    // NEVER calculate local min(previousValues) fallback baseline!
    final int? authBaseline = _authoritativeBaselinePulse;
    final bool isSpike;
    if (authBaseline != null) {
      _baselinePulse = authBaseline;
      isSpike = doctorThresholds.isSpikeDetected(
        currentPulse: currentPulse,
        baselinePulse: authBaseline,
      );
    } else {
      // Authoritative baseline unavailable -> check only Argon absolute bounds (no fabricated delta baseline)
      isSpike = currentPulse < doctorThresholds.minPessimumBpm ||
          currentPulse > doctorThresholds.maxPessimumBpm;
    }

    debugPrint("📊 [VitalsMonitor]: AuthoritativeBaseline: $authBaseline [$_authoritativeBaselineSource], Pulse: $currentPulse bpm | Thresholds: [Min: ${doctorThresholds.minPessimumBpm}, Max: ${doctorThresholds.maxPessimumBpm}, Delta: ${doctorThresholds.maxSpikeDeltaBpm}]");

    if (isSpike) {
      final String baseLabel = authBaseline != null ? '$authBaseline' : 'unavailable';
      _triggerSpikeAlert(
        currentPulse,
        timestamp: timestamp,
        reason: "Превышение порогов Главврача (Пик: $currentPulse, База: $baseLabel)",
        source: source,
        isSimulated: isSimulated,
        spo2: spo2,
      );
    }
  }

  /// Activates the spike alert and prepares context
  void _triggerSpikeAlert(
    int currentPulse, {
    DateTime? timestamp,
    String? reason,
    String source = 'watch_sensor',
    bool isSimulated = false,
    int? spo2,
  }) {
    final VitalsThresholds doctorThresholds = _vaultService.getVitalsThresholds() ??
        const VitalsThresholds(
          minPessimumBpm: 45,
          maxPessimumBpm: 140,
          maxSpikeDeltaBpm: 40,
          clinicalRationale: "Default safety thresholds",
        );

    // If a new workout starts during recovery of previous, close previous data collection cleanly
    if (currentState == AlertState.postWorkoutRecovery && _currentSessionId != null) {
      _vaultService.finishDataCollection(
        sessionId: _currentSessionId!,
        reason: 'interrupted_by_new_workout_session',
      );
    }

    // Workout start time is fixed at the EXACT moment the warning alert appears!
    final effectiveTime = timestamp ?? _timeService.now;
    _workoutStartTime = effectiveTime;
    _anomalyDetectedTime = _workoutStartTime;
    _currentSessionId = 'ws_${_workoutStartTime!.millisecondsSinceEpoch}';
    _isWorkoutServerConfirmed = false;
    _isCurrentWorkoutSimulated = isSimulated ||
        source.trim().toLowerCase() == 'test_chip' ||
        source.trim().toLowerCase() == 'simulated';
    _confirmedServerEpisodeId = null;
    _activeWorkoutConfirmationRequestId = null;
    _lastMode2ErrorMessage = null;
    _lastMode2ErrorCode = null;
    currentState = AlertState.waitingUserResponse;

    currentEvent = VitalsAlertContext(
      timestamp: _workoutStartTime!,
      baselinePulse: _baselinePulse,
      currentPulse: currentPulse,
      pulseHistoryLast5Min: List.from(_pulseBuffer),
      thresholds: doctorThresholds,
      source: source,
      isSimulated: isSimulated,
      spo2: spo2,
    );

    _lastRecordedTime = _workoutStartTime;

    debugPrint("🚨 [VitalsMonitor]: SPIKE DETECTED ($reason)! Session: $_currentSessionId, Workout start marked at $_workoutStartTime. Transition to AlertState.waitingUserResponse.");
    notifyListeners();
  }

  String? _resolveEffectiveCycleId([String? explicitCycleId, VitalsSyncQueue? overrideQueue]) {
    String? trustedQueueCycle(VitalsSyncQueue? q) {
      if (q == null) return null;
      final qPatient = q.activePatientId?.trim();
      final activePat = _activePatientId?.trim();
      if (activePat != null && activePat.isNotEmpty && qPatient != null && qPatient.isNotEmpty && qPatient != activePat) {
        return null;
      }
      return q.activeCycleId;
    }

    final candidates = [
      explicitCycleId,
      trustedQueueCycle(overrideQueue),
      trustedQueueCycle(_syncQueue),
      _activeCycleId,
      _vaultService.activeOnboardingCycleId,
    ];
    for (final c in candidates) {
      if (c != null && c.trim().isNotEmpty) {
        return c.trim();
      }
    }
    return null;
  }

  /// Returns true if provenance indicates simulated/synthetic telemetry or a
  /// contradictory combination (e.g. `test_chip`/`simulated` with `isSimulated=false`,
  /// or `watch_sensor` with `isSimulated=true`).
  static bool isSimulatedOrContradictoryProvenance({
    String? source,
    bool? isSimulated,
  }) {
    final norm = source?.trim().toLowerCase();
    return isSimulated == true || norm == 'test_chip' || norm == 'simulated';
  }

  /// Parses an optional raw source string into the existing [HealthDataSource] enum
  /// without fabricating `'watch_sensor'` when absent.
  static HealthDataSource? parseMode2Source(String? rawSource) {
    if (rawSource == null) return null;
    final trimmed = rawSource.trim().toLowerCase();
    if (trimmed.isEmpty) return null;
    return HealthDataSource.fromString(trimmed);
  }

  static String _buildStableMode2IdempotencyKey({
    required String? cycleId,
    required DateTime measuredAtUtc,
    required bool isWorkout,
  }) {
    final rawCycle = (cycleId != null && cycleId.trim().isNotEmpty)
        ? cycleId.trim()
        : 'active';
    final safeCycle = rawCycle.replaceAll(RegExp(r'[^a-zA-Z0-9_-]'), '_');
    return 'mode2_${safeCycle}_${measuredAtUtc.millisecondsSinceEpoch}_${isWorkout ? "yes" : "no"}';
  }

  void _ensureLocalWorkoutStarted({
    required VitalsAlertContext event,
    required String sessionId,
  }) {
    currentState = AlertState.workoutActive;
    _workoutStartTime ??= event.timestamp;
    _activityConfirmedTime ??= _timeService.now;
    _workoutEndTime = null;
    _currentSessionId = sessionId;

    final alreadyLoggedStart = _workoutPulseLog.any(
      (r) => r.sessionId == sessionId && r.phase == 'workout',
    );
    if (!alreadyLoggedStart) {
      _recordLog(
        _workoutStartTime!,
        event.currentPulse,
        'workout',
        'Старт тренировки',
        event.isSimulated,
        event.source,
        sessionId,
      );
      _lastRecordedTime = _workoutStartTime;
    }

    if (!_vaultService.hasWorkoutSession(sessionId)) {
      _vaultService.createWorkoutSession(
        sessionId: sessionId,
        anomalyDetectedAt: _anomalyDetectedTime ?? _workoutStartTime!,
        activityConfirmedAt: _activityConfirmedTime!,
        baselinePulse: event.baselinePulse,
        peakPulse: event.currentPulse,
        triggerReason: event.thresholds.clinicalRationale,
        doctorThresholds: event.thresholds.toJson(),
        initialTimestamp: _workoutStartTime!,
        initialPulse: event.currentPulse,
        initialPhase: 'workout',
        initialSource: event.source,
        initialIsSimulated: event.isSimulated,
        initialNote: 'Старт тренировки (алерт)',
      );
    }
  }

  void _persistAthenaReplyIfNew(String reply) {
    final trimmed = reply.trim();
    if (trimmed.isEmpty) return;
    final history = _vaultService.getCuratorChatHistory();
    final alreadyLast = history.isNotEmpty &&
        history.last['sender'] == 'curator' &&
        (history.last['text'] ?? '').trim() == trimmed;
    if (!alreadyLast) {
      _vaultService.saveCuratorChatMessage({
        'sender': 'curator',
        'text': trimmed,
      });
    }
    _vaultService.updateAthenaLastPromptTime(_timeService.now.millisecondsSinceEpoch);
  }

  /// Handling user response to the question: "Are you exercising?" (C3-C1 Server Cutover).
  /// Both Yes (`isActivity: true`) and No (`isActivity: false`) route EXCLUSIVELY to
  /// `POST /api/v1/vitals/mode2/workout-response`.
  /// Strictly NEVER invokes any local client-side AI fallback or `POST /api/v1/client/chat/athena`.
  Future<Mode2ActivityResponseResult> handleUserActivityResponse({
    required bool isActivity,
    AegisApiClient? apiClient,
    VitalsSyncQueue? syncQueue,
    String? cycleId,
    String? explicitRequestId,
    String? userMessage,
    String? symptoms,
  }) {
    final cleanExplicitReq = explicitRequestId?.trim();
    if (cleanExplicitReq != null &&
        cleanExplicitReq.isNotEmpty &&
        _resolvedWorkoutConfirmationRequestIds.contains(cleanExplicitReq)) {
      return Future.value(
        Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: isActivity,
          idempotencyKey: cleanExplicitReq,
          isConflictBlocked: true,
          errorCode: 'mode2_already_resolved',
          errorMessage: 'This activity confirmation was already resolved.',
        ),
      );
    }

    // Single-flight guard: 10 rapid taps coalesce into the exact same in-flight submission.
    if (_activeMode2SubmissionFuture != null) {
      return _activeMode2SubmissionFuture!;
    }

    final future = _submitMode2ActivityResponse(
      isActivity: isActivity,
      apiClient: apiClient ?? _apiClient,
      syncQueue: syncQueue ?? _syncQueue,
      explicitCycleId: cycleId,
      explicitRequestId: cleanExplicitReq,
      userMessage: userMessage,
      symptoms: symptoms,
    );

    _activeMode2SubmissionFuture = future;
    future.whenComplete(() {
      if (identical(_activeMode2SubmissionFuture, future)) {
        _activeMode2SubmissionFuture = null;
      }
    });
    return future;
  }

  /// TECH-01A Task B (Gap #7): Automatic bounded retry for [PendingMode2ResponseOperation]
  /// triggered on app resume, sync-queue connectivity recovery, auth recovery, or bounded backoff timer.
  ///
  /// Strictly enforces:
  /// - Patient & active NEO cycle fencing (discards stale pending op from a closed cycle).
  /// - Episode relevance / staleness window (never replays expired non-workout escalation or
  ///   stale inactive workout reply).
  /// - Blocked conflict / simulated / already-resolved suppression.
  /// - Exact original `Idempotency-Key` & `measured_at` preservation.
  Future<Mode2ActivityResponseResult?> retryPendingMode2ResponseIfEligible({
    bool isAutomatic = true,
    AegisApiClient? apiClient,
    VitalsSyncQueue? syncQueue,
  }) async {
    if (_isDisposed || _activeMode2SubmissionFuture != null) {
      return null;
    }
    final effectiveClient = apiClient ?? _apiClient;
    if (effectiveClient == null) {
      return null;
    }
    if (_authSessionManager != null &&
        _authSessionManager!.status != AuthSessionStatus.authenticated) {
      return null;
    }

    final effectiveQueue = syncQueue ?? _syncQueue;
    final effectiveCycleId = _resolveEffectiveCycleId(null, effectiveQueue);
    final requestPatientId = _activePatientId;
    final requestVaultEpoch = _vaultService.sessionEpoch;

    // 1. Cycle fencing: if Vault holds a pending Mode 2 op for a closed prior cycle of the
    //    same patient, discard it cleanly so it can never fire against a new NEO cycle.
    final rawPending = _vaultService.pendingMode2ResponseOperation;
    if (rawPending != null &&
        requestPatientId != null &&
        rawPending.patientId == requestPatientId &&
        rawPending.cycleId != null &&
        effectiveCycleId != null &&
        rawPending.cycleId != effectiveCycleId) {
      _cancelMode2AutoRetryTimer(resetAttempts: true);
      await _vaultService.clearPendingMode2ResponseOperation(
        expectedPatientId: requestPatientId,
        expectedSessionEpoch: requestVaultEpoch,
      );
      _lastMode2ErrorCode = 'mode2_pending_cycle_changed';
      _lastMode2ErrorMessage =
          'Pending Mode 2 response belonged to a previous cycle and was safely cleared.';
      if (!_isDisposed) notifyListeners();
      return null;
    }

    final pending = _vaultService.getPendingMode2ResponseOperationForCycle(
      effectiveCycleId,
      expectedPatientId: requestPatientId,
    );
    if (pending == null) {
      _cancelMode2AutoRetryTimer(resetAttempts: true);
      return null;
    }

    // 2. Never auto-retry blocked conflicts, simulated telemetry, or missing cycle errors.
    if (pending.isBlocked ||
        pending.isProvenanceSimulated ||
        pending.errorCode == 'mode2_not_found') {
      _cancelMode2AutoRetryTimer(resetAttempts: true);
      return null;
    }

    // 3. Skip if this canonical request/idempotency key was already resolved in this session.
    if (_resolvedWorkoutConfirmationRequestIds.contains(pending.idempotencyKey)) {
      _cancelMode2AutoRetryTimer(resetAttempts: true);
      if (requestPatientId != null) {
        await _vaultService.clearPendingMode2ResponseOperation(
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      if (!_isDisposed) notifyListeners();
      return null;
    }

    // 4. Episode relevance / expiry guard: do not replay stale clinical escalations or
    //    stale inactive workout confirmations after the clinical window has elapsed.
    final referenceUtc = pending.measuredAtDateTime ??
        DateTime.tryParse(pending.createdAtUtc)?.toUtc();
    if (referenceUtc != null) {
      final age = _timeService.now.toUtc().difference(referenceUtc);
      final bool isStaleNonWorkout = !pending.isWorkout && age > nonWorkoutMode2MaxAge;
      final bool isActiveLocalWorkout = pending.isWorkout &&
          currentState == AlertState.workoutActive &&
          pending.sessionId != null &&
          pending.sessionId == _currentSessionId;
      final bool isStaleInactiveWorkout =
          pending.isWorkout && !isActiveLocalWorkout && age > inactiveWorkoutMode2MaxAge;
      if (isStaleNonWorkout || isStaleInactiveWorkout) {
        _cancelMode2AutoRetryTimer(resetAttempts: true);
        if (requestPatientId != null) {
          await _vaultService.clearPendingMode2ResponseOperation(
            expectedPatientId: requestPatientId,
            expectedSessionEpoch: requestVaultEpoch,
          );
        }
        _lastMode2ErrorCode = 'mode2_pending_expired';
        _lastMode2ErrorMessage =
            'Pending Mode 2 episode expired before delivery; stale reply discarded.';
        if (!_isDisposed) notifyListeners();
        return null;
      }
    }

    return retryPendingMode2Response(
      apiClient: effectiveClient,
      syncQueue: effectiveQueue,
    );
  }

  /// Safely retries a persisted encrypted [PendingMode2ResponseOperation] using the
  /// exact original `Idempotency-Key`, `is_workout`, `session_id`, `trigger_pulse`,
  /// `baseline_pulse`, `spo2`, and `measured_at`.
  /// Strictly refuses to retry blocked conflicts (`409 mode2_idempotency_conflict`).
  Future<Mode2ActivityResponseResult> retryPendingMode2Response({
    AegisApiClient? apiClient,
    VitalsSyncQueue? syncQueue,
  }) {
    if (_activeMode2SubmissionFuture != null) {
      return _activeMode2SubmissionFuture!;
    }

    final effectiveClient = apiClient ?? _apiClient;
    final effectiveQueue = syncQueue ?? _syncQueue;
    final effectiveCycleId = _resolveEffectiveCycleId(null, effectiveQueue);
    final pending = _vaultService.getPendingMode2ResponseOperationForCycle(
      effectiveCycleId,
      expectedPatientId: _activePatientId,
    );

    if (pending == null) {
      return Future.value(
        const Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: false,
          errorCode: 'no_pending_operation',
          errorMessage: 'No pending Mode 2 response found to retry.',
        ),
      );
    }

    if (pending.isProvenanceSimulated) {
      return Future.value(
        Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: pending.isWorkout,
          idempotencyKey: pending.idempotencyKey,
          sessionId: pending.sessionId,
          isPending: false,
          isValidationRejected: true,
          isSimulatedBlocked: true,
          errorCode: 'mode2_simulated_measurement_not_allowed',
          errorMessage:
              'Simulated or synthetic test telemetry is not eligible for clinical Mode 2 AI processing.',
        ),
      );
    }

    if (pending.isBlocked) {
      return Future.value(
        Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: pending.isWorkout,
          idempotencyKey: pending.idempotencyKey,
          sessionId: pending.sessionId,
          isPending: true,
          isConflictBlocked: pending.status == 'conflict_blocked',
          isValidationRejected: pending.status == 'validation_rejected',
          errorCode: pending.errorCode ?? pending.status,
          errorMessage: pending.lastError ??
              'Retry is blocked because the server reported an idempotency conflict.',
        ),
      );
    }

    final future = _executeMode2ServerPost(
      operation: pending,
      apiClient: effectiveClient,
      requestEpoch: _sessionEpoch,
      requestPatientId: _activePatientId,
      requestVaultEpoch: _vaultService.sessionEpoch,
      isRetry: true,
    );

    _activeMode2SubmissionFuture = future;
    future.whenComplete(() {
      if (identical(_activeMode2SubmissionFuture, future)) {
        _activeMode2SubmissionFuture = null;
      }
    });
    return future;
  }

  Future<Mode2ActivityResponseResult> _submitMode2ActivityResponse({
    required bool isActivity,
    required AegisApiClient? apiClient,
    required VitalsSyncQueue? syncQueue,
    String? explicitCycleId,
    String? explicitRequestId,
    String? userMessage,
    String? symptoms,
  }) async {
    final bool isReconfirmation = hasPendingWorkoutReconfirmation;
    final event = isReconfirmation ? _reconfirmationAlertContext : currentEvent;
    if (event == null) {
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: isActivity,
        errorCode: 'no_active_event',
        errorMessage: 'No active pulse spike event to respond to.',
      );
    }

    final int requestEpoch = _sessionEpoch;
    final String? requestPatientId = _activePatientId;
    final int requestVaultEpoch = _vaultService.sessionEpoch;
    final String? effectiveCycleId =
        _resolveEffectiveCycleId(explicitCycleId, syncQueue);

    final DateTime originalMeasuredAtUtc = event.timestamp.toUtc();
    final String originalMeasuredAtIso = originalMeasuredAtUtc.toIso8601String();
    final VitalsAlertContext updatedEvent =
        event.copyWith(isPhysicalActivity: isActivity);
    if (isReconfirmation) {
      _reconfirmationAlertContext = updatedEvent;
    } else {
      currentEvent = updatedEvent;
    }

    // Provenance safety guard (C3-C1.2): simulated/test_chip or contradictory measurements
    // must NEVER invoke clinical Mode 2 AI POST, create clinical episodes, or trigger EmergencyMedicalModal.
    if (isSimulatedOrContradictoryProvenance(
      source: event.source,
      isSimulated: event.isSimulated,
    )) {
      _isWorkoutServerConfirmed = false;
      _pendingEmergencyTrigger = false;
      _lastMode2ErrorCode = 'mode2_simulated_measurement_not_allowed';

      if (isActivity) {
        if (_sessionEpoch != requestEpoch || _activePatientId != requestPatientId) {
          return Mode2ActivityResponseResult(
            succeeded: false,
            isWorkout: true,
            discardedDueToSessionSwitch: true,
          );
        }
        final simulatedSessionId = _currentSessionId ??
            'ws_${(_workoutStartTime ?? event.timestamp).millisecondsSinceEpoch}';
        _isCurrentWorkoutSimulated = true;
        _ensureLocalWorkoutStarted(
          event: updatedEvent.copyWith(isSimulated: true),
          sessionId: simulatedSessionId,
        );
        const msg =
            'Simulated measurement recorded locally for testing only. Clinical Mode 2 AI is disabled for simulated telemetry.';
        _lastMode2ErrorMessage = msg;
        debugPrint(
          "🧪 [VitalsMonitor]: Simulated workout started locally only (session: $simulatedSessionId); clinical Mode 2 POST suppressed.",
        );
        if (!_isDisposed) notifyListeners();
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: true,
          sessionId: simulatedSessionId,
          isPending: false,
          isValidationRejected: true,
          isSimulatedBlocked: true,
          emergencyTrigger: false,
          errorCode: 'mode2_simulated_measurement_not_allowed',
          errorMessage: msg,
        );
      } else {
        const msg =
            'Simulated or test measurement cannot initiate clinical Mode 2 AI guidance or emergency alerts.';
        _lastMode2ErrorMessage = msg;
        debugPrint(
          "🧪 [VitalsMonitor]: Blocked clinical Mode 2 No-response for simulated measurement (source: ${event.source}, isSimulated: ${event.isSimulated}).",
        );
        if (!_isDisposed) notifyListeners();
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: false,
          isPending: false,
          isValidationRejected: true,
          isSimulatedBlocked: true,
          emergencyTrigger: false,
          errorCode: 'mode2_simulated_measurement_not_allowed',
          errorMessage: msg,
        );
      }
    }

    // Check if an encrypted pending operation already exists for this exact pulse spike event
    final existingPending = _vaultService.getPendingMode2ResponseOperationForCycle(
      effectiveCycleId,
      expectedPatientId: requestPatientId,
    );

    PendingMode2ResponseOperation operationToSend;

    if (existingPending != null &&
        existingPending.measuredAtUtc == originalMeasuredAtIso) {
      // NEVER silently flip Yes <-> No with the same Idempotency-Key or mask a conflict!
      if (existingPending.isWorkout != isActivity) {
        const msg =
            'A different response is already pending for this pulse spike event. Please retry or resolve the original response first.';
        _lastMode2ErrorCode = 'mode2_decision_conflict';
        _lastMode2ErrorMessage = msg;
        if (!_isDisposed) notifyListeners();
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: isActivity,
          idempotencyKey: existingPending.idempotencyKey,
          sessionId: existingPending.sessionId,
          isPending: true,
          isConflictBlocked: true,
          errorCode: 'mode2_decision_conflict',
          errorMessage: msg,
        );
      }
      if (existingPending.isBlocked) {
        final msg = existingPending.lastError ??
            'Server reported an idempotency conflict for this event. Unsafe retry is blocked.';
        _lastMode2ErrorCode = existingPending.errorCode ?? existingPending.status;
        _lastMode2ErrorMessage = msg;
        if (!_isDisposed) notifyListeners();
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: isActivity,
          idempotencyKey: existingPending.idempotencyKey,
          sessionId: existingPending.sessionId,
          isPending: true,
          isConflictBlocked: existingPending.status == 'conflict_blocked',
          isValidationRejected: existingPending.status == 'validation_rejected',
          errorCode: existingPending.errorCode ?? existingPending.status,
          errorMessage: msg,
        );
      }
      // Reuse exact original Idempotency-Key and original payload context
      operationToSend = existingPending.copyWith(
        cycleId: existingPending.cycleId ?? effectiveCycleId,
        status: 'in_flight',
        updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
        retryCount: existingPending.retryCount + 1,
        clearLastError: true,
      );
    } else {
      final String? canonicalReqId =
          (explicitRequestId != null && explicitRequestId.isNotEmpty)
              ? explicitRequestId
              : (_activeWorkoutConfirmationRequestId != null &&
                      _activeWorkoutConfirmationRequestId!.trim().isNotEmpty)
                  ? _activeWorkoutConfirmationRequestId!.trim()
                  : null;
      final String stableKey = canonicalReqId ??
          _buildStableMode2IdempotencyKey(
            cycleId: effectiveCycleId,
            measuredAtUtc: originalMeasuredAtUtc,
            isWorkout: isActivity,
          );
      final String? resolvedSessionId = isActivity
          ? (_currentSessionId ??
              'ws_${(_workoutStartTime ?? event.timestamp).millisecondsSinceEpoch}')
          : null;
      final nowIso = _timeService.now.toUtc().toIso8601String();
      operationToSend = PendingMode2ResponseOperation(
        patientId: requestPatientId ?? _vaultService.activePatientId ?? 'local',
        cycleId: effectiveCycleId,
        idempotencyKey: stableKey,
        isWorkout: isActivity,
        sessionId: resolvedSessionId,
        triggerPulse: event.currentPulse,
        baselinePulse: _authoritativeBaselinePulse,
        spo2: event.spo2, // Strictly real value or null; never fabricated
        measuredAtUtc: originalMeasuredAtIso,
        source: event.source.trim().isNotEmpty ? event.source.trim().toLowerCase() : null,
        isSimulated: event.isSimulated,
        userMessage: userMessage,
        symptoms: symptoms,
        status: 'in_flight',
        createdAtUtc: nowIso,
        updatedAtUtc: nowIso,
      );
    }

    // For Yes (initial workout): preserve local workout flow immediately (offline-first,
    // no duplicate WorkoutSession creation, single shared session_id).
    // For repeated workout confirmation YES inside an already-active WorkoutSession:
    // NEVER reset workoutStartTime, session_id, server confirmation flag, or chart history!
    if (isActivity && !isReconfirmation) {
      if (_sessionEpoch != requestEpoch || _activePatientId != requestPatientId) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: true,
          discardedDueToSessionSwitch: true,
        );
      }
      final workoutSessionId = operationToSend.sessionId!;
      _isWorkoutServerConfirmed = false;
      _ensureLocalWorkoutStarted(
        event: updatedEvent,
        sessionId: workoutSessionId,
      );
      debugPrint(
        "🏃 [VitalsMonitor]: Local workout started (session: $workoutSessionId, awaiting server confirmation via Mode 2).",
      );
      notifyListeners();
    }

    // Persist pending operation into encrypted per-patient Vault BEFORE network POST
    if (requestPatientId != null) {
      await _vaultService.savePendingMode2ResponseOperation(
        operationToSend,
        expectedPatientId: requestPatientId,
        expectedSessionEpoch: requestVaultEpoch,
      );
      if (_isDisposed ||
          _sessionEpoch != requestEpoch ||
          _activePatientId != requestPatientId) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: isActivity,
          discardedDueToSessionSwitch: true,
        );
      }
    }

    // If no AegisApiClient is bound (e.g. offline local-only unit tests), preserve pending state cleanly.
    if (apiClient == null) {
      final pendingOffline = operationToSend.copyWith(
        status: 'retry_ready',
        updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
        lastError: 'Server connection unavailable; pending Mode 2 confirmation.',
        errorCode: 'client_unavailable',
      );
      if (requestPatientId != null) {
        await _vaultService.savePendingMode2ResponseOperation(
          pendingOffline,
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      _lastMode2ErrorCode = 'client_unavailable';
      _lastMode2ErrorMessage = pendingOffline.lastError;
      if (!_isDisposed) notifyListeners();
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: isActivity,
        idempotencyKey: pendingOffline.idempotencyKey,
        sessionId: pendingOffline.sessionId,
        isPending: true,
        errorCode: 'client_unavailable',
        errorMessage: pendingOffline.lastError,
      );
    }

    return _executeMode2ServerPost(
      operation: operationToSend,
      apiClient: apiClient,
      requestEpoch: requestEpoch,
      requestPatientId: requestPatientId,
      requestVaultEpoch: requestVaultEpoch,
      isRetry: false,
    );
  }

  Future<Mode2ActivityResponseResult> _executeMode2ServerPost({
    required PendingMode2ResponseOperation operation,
    required AegisApiClient? apiClient,
    required int requestEpoch,
    required String? requestPatientId,
    required int requestVaultEpoch,
    required bool isRetry,
  }) async {
    bool isFenceIntact() =>
        !_isDisposed &&
        _sessionEpoch == requestEpoch &&
        _activePatientId == requestPatientId;

    if (!isFenceIntact()) {
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: operation.isWorkout,
        discardedDueToSessionSwitch: true,
      );
    }

    if (apiClient == null) {
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: operation.isWorkout,
        idempotencyKey: operation.idempotencyKey,
        sessionId: operation.sessionId,
        isPending: true,
        errorCode: 'client_unavailable',
        errorMessage: 'API client unavailable for Mode 2 sync.',
      );
    }

    _isSubmittingMode2Response = true;
    _lastMode2ErrorMessage = null;
    _lastMode2ErrorCode = null;
    notifyListeners();

    final inFlightOp = isRetry
        ? operation.copyWith(
            status: 'in_flight',
            updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
            retryCount: operation.retryCount + 1,
            clearLastError: true,
          )
        : operation;

    if (isRetry && requestPatientId != null) {
      await _vaultService.savePendingMode2ResponseOperation(
        inFlightOp,
        expectedPatientId: requestPatientId,
        expectedSessionEpoch: requestVaultEpoch,
      );
      if (!isFenceIntact()) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: operation.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }
    }

    final DateTime? exactMeasuredAt = inFlightOp.measuredAtDateTime;
    final request = Mode2WorkoutResponseRequest(
      cycleId: inFlightOp.cycleId,
      isWorkout: inFlightOp.isWorkout,
      userMessage: inFlightOp.userMessage,
      symptoms: inFlightOp.symptoms,
      idempotencyKey: inFlightOp.idempotencyKey,
      sessionId: inFlightOp.isWorkout ? inFlightOp.sessionId : null,
      triggerPulse: inFlightOp.triggerPulse,
      baselinePulse: inFlightOp.baselinePulse,
      spo2: inFlightOp.spo2,
      measuredAt: exactMeasuredAt,
      source: parseMode2Source(inFlightOp.source),
      isSimulated: inFlightOp.isSimulated,
    );

    try {
      final response = await apiClient.postMode2WorkoutResponse(
        request,
        idempotencyKey: inFlightOp.idempotencyKey,
      );

      if (!isFenceIntact()) {
        debugPrint(
          "🛡️ [VitalsMonitor]: Discarded late Mode 2 response after patient/session switch (epoch $requestEpoch != $_sessionEpoch).",
        );
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }

      _isSubmittingMode2Response = false;
      _confirmedServerEpisodeId = response.episodeId;
      _lastMode2ErrorMessage = null;
      _lastMode2ErrorCode = null;
      if (exactMeasuredAt != null) {
        final ms = exactMeasuredAt.millisecondsSinceEpoch;
        if (_lastHandledSpikeEpochMs == null || ms > _lastHandledSpikeEpochMs!) {
          _lastHandledSpikeEpochMs = ms;
        }
      }

      if (inFlightOp.isWorkout) {
        _reconfirmationAlertContext = null;
        _isWorkoutServerConfirmed = true;
        final confirmedSessionId = inFlightOp.sessionId ?? response.sessionId;
        if (confirmedSessionId != null && confirmedSessionId.isNotEmpty) {
          _currentSessionId ??= confirmedSessionId;
          _vaultService.markWorkoutSessionServerConfirmed(
            confirmedSessionId,
            serverEpisodeId: response.episodeId,
            expectedPatientId: requestPatientId,
            expectedSessionEpoch: requestVaultEpoch,
          );
        }
      } else {
        // If user answered NO on a repeated workout confirmation inside an active WorkoutSession,
        // automatically finish the active local WorkoutSession preserving all collected data
        // (NO duplicate workout-finish POST) and transition cleanly to ATHENA emergency chat.
        if (currentState == AlertState.workoutActive && _currentSessionId != null) {
          final nowEnd = _timeService.now;
          _vaultService.completeWorkoutSession(
            sessionId: _currentSessionId!,
            workoutCompletedAt: nowEnd,
            completionReason: 'emergency_escalation',
            isActivityEndTimeVerified: false,
          );
          _vaultService.finishDataCollection(
            sessionId: _currentSessionId!,
            reason: 'emergency_escalation',
          );
          _workoutEndTime = nowEnd;
        }
        if (response.episodeId.trim().isNotEmpty) {
          _handledServerEscalationEpisodeIds.add(response.episodeId.trim());
        }
        _reconfirmationAlertContext = null;
        currentState = AlertState.inChatWithAthena;
      }

      if (response.lastAthenaReply != null &&
          response.lastAthenaReply!.trim().isNotEmpty) {
        _persistAthenaReplyIfNew(response.lastAthenaReply!);
      }

      if (response.emergencyTrigger) {
        _pendingEmergencyTrigger = true;
      }

      if (requestPatientId != null) {
        await _vaultService.clearPendingMode2ResponseOperation(
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      _cancelMode2AutoRetryTimer(resetAttempts: true);

      final resolvedReqId = _activeWorkoutConfirmationRequestId ?? inFlightOp.idempotencyKey;
      if (resolvedReqId.trim().isNotEmpty) {
        _resolvedWorkoutConfirmationRequestIds.add(resolvedReqId.trim());
      }
      _activeWorkoutConfirmationRequestId = null;
      onWorkoutConfirmationSubmitted?.call(resolvedReqId, inFlightOp.isWorkout);

      if (!isFenceIntact()) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }

      notifyListeners();
      return Mode2ActivityResponseResult(
        succeeded: true,
        isWorkout: inFlightOp.isWorkout,
        episode: response,
        emergencyTrigger: response.emergencyTrigger,
        lastAthenaReply: response.lastAthenaReply,
        idempotencyKey: inFlightOp.idempotencyKey,
        sessionId: inFlightOp.sessionId ?? response.sessionId,
      );
    } on AegisTimeoutException catch (e) {
      if (!isFenceIntact()) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }
      _isSubmittingMode2Response = false;
      final errMsg =
          'Request timed out; server status is uncertain. Retry safely with the same key.';
      final updated = inFlightOp.copyWith(
        status: 'timeout_uncertain',
        updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
        lastError: errMsg,
        errorCode: 'timeout',
      );
      if (requestPatientId != null) {
        await _vaultService.savePendingMode2ResponseOperation(
          updated,
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      _lastMode2ErrorCode = 'timeout';
      _lastMode2ErrorMessage = errMsg;
      _scheduleMode2AutoRetryIfEligible(updated);
      if (isFenceIntact()) notifyListeners();
      debugPrint("⏱️ [VitalsMonitor Mode2 Timeout]: ${e.message}");
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: inFlightOp.isWorkout,
        idempotencyKey: inFlightOp.idempotencyKey,
        sessionId: inFlightOp.sessionId,
        isPending: true,
        errorCode: 'timeout',
        errorMessage: errMsg,
      );
    } on AegisConflictException catch (e) {
      if (!isFenceIntact()) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }
      _isSubmittingMode2Response = false;

      if (e.isMode2InFlight) {
        final errMsg =
            'Server is already processing this Mode 2 response. Please wait a moment and retry safely.';
        final updated = inFlightOp.copyWith(
          status: 'in_flight_conflict',
          updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
          lastError: errMsg,
          errorCode: 'mode2_in_flight',
        );
        if (requestPatientId != null) {
          await _vaultService.savePendingMode2ResponseOperation(
            updated,
            expectedPatientId: requestPatientId,
            expectedSessionEpoch: requestVaultEpoch,
          );
        }
        _lastMode2ErrorCode = 'mode2_in_flight';
        _lastMode2ErrorMessage = errMsg;
        _scheduleMode2AutoRetryIfEligible(updated);
        if (isFenceIntact()) notifyListeners();
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          idempotencyKey: inFlightOp.idempotencyKey,
          sessionId: inFlightOp.sessionId,
          isPending: true,
          errorCode: 'mode2_in_flight',
          errorMessage: errMsg,
        );
      }

      if (e.isMode2LeaseLost) {
        final errMsg =
            'Server coordination lock changed during update. Tap Retry to safely resend with the same key.';
        final updated = inFlightOp.copyWith(
          status: 'retry_ready',
          updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
          lastError: errMsg,
          errorCode: 'mode2_lease_lost',
        );
        if (requestPatientId != null) {
          await _vaultService.savePendingMode2ResponseOperation(
            updated,
            expectedPatientId: requestPatientId,
            expectedSessionEpoch: requestVaultEpoch,
          );
        }
        _lastMode2ErrorCode = 'mode2_lease_lost';
        _lastMode2ErrorMessage = errMsg;
        _scheduleMode2AutoRetryIfEligible(updated);
        if (isFenceIntact()) notifyListeners();
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          idempotencyKey: inFlightOp.idempotencyKey,
          sessionId: inFlightOp.sessionId,
          isPending: true,
          errorCode: 'mode2_lease_lost',
          errorMessage: errMsg,
        );
      }

      // 409 mode2_idempotency_conflict or other unrecoverable conflict -> block unsafe retry
      final code = e.errorCode ?? 'mode2_idempotency_conflict';
      final errMsg = e.message.isNotEmpty
          ? e.message
          : 'Idempotency conflict: a different payload was already submitted with this key.';
      final updated = inFlightOp.copyWith(
        status: 'conflict_blocked',
        updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
        lastError: errMsg,
        errorCode: code,
      );
      if (requestPatientId != null) {
        await _vaultService.savePendingMode2ResponseOperation(
          updated,
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      _lastMode2ErrorCode = code;
      _lastMode2ErrorMessage = errMsg;
      _cancelMode2AutoRetryTimer(resetAttempts: true);
      if (isFenceIntact()) notifyListeners();
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: inFlightOp.isWorkout,
        idempotencyKey: inFlightOp.idempotencyKey,
        sessionId: inFlightOp.sessionId,
        isPending: true,
        isConflictBlocked: true,
        errorCode: code,
        errorMessage: errMsg,
      );
    } on AegisValidationException catch (e) {
      // HTTP 422 (e.g. mode2_trigger_not_deviated or mode2_simulated_measurement_not_allowed):
      // NEVER fall back to CuratorAgent, NEVER auto-retry, NEVER show EmergencyMedicalModal!
      if (!isFenceIntact()) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }
      _isSubmittingMode2Response = false;
      final bool isSimRejected = e.isMode2SimulatedMeasurementNotAllowed;
      final code = e.errorCode ?? 'mode2_trigger_not_deviated';
      final errMsg = e.message.isNotEmpty
          ? e.message
          : (isSimRejected
              ? 'Server rejected simulated/test measurement for clinical Mode 2 processing.'
              : 'Pulse measurement did not meet server Mode 2 deviation criteria.');
      if (isSimRejected) {
        _isWorkoutServerConfirmed = false;
        _pendingEmergencyTrigger = false;
        if (inFlightOp.isWorkout && inFlightOp.sessionId != null) {
          _isCurrentWorkoutSimulated = true;
          _vaultService.markWorkoutSessionSimulated(
            inFlightOp.sessionId!,
            expectedPatientId: requestPatientId,
            expectedSessionEpoch: requestVaultEpoch,
          );
        }
      }
      if (requestPatientId != null) {
        await _vaultService.clearPendingMode2ResponseOperation(
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      _cancelMode2AutoRetryTimer(resetAttempts: true);
      _lastMode2ErrorCode = code;
      _lastMode2ErrorMessage = errMsg;
      if (isFenceIntact()) notifyListeners();
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: inFlightOp.isWorkout,
        idempotencyKey: inFlightOp.idempotencyKey,
        sessionId: inFlightOp.sessionId,
        isPending: false,
        isValidationRejected: true,
        isSimulatedBlocked: isSimRejected,
        emergencyTrigger: false,
        errorCode: code,
        errorMessage: errMsg,
      );
    } on AegisBadRequestException catch (e) {
      // HTTP 400 (e.g. mode2_invalid_timestamp): do NOT fabricate DateTime.now()!
      if (!isFenceIntact()) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }
      _isSubmittingMode2Response = false;
      final code = e.errorCode ?? 'mode2_invalid_timestamp';
      final errMsg = e.message.isNotEmpty
          ? e.message
          : 'Server rejected the measurement timestamp.';
      if (requestPatientId != null) {
        await _vaultService.clearPendingMode2ResponseOperation(
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      _cancelMode2AutoRetryTimer(resetAttempts: true);
      _lastMode2ErrorCode = code;
      _lastMode2ErrorMessage = errMsg;
      if (isFenceIntact()) notifyListeners();
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: inFlightOp.isWorkout,
        idempotencyKey: inFlightOp.idempotencyKey,
        sessionId: inFlightOp.sessionId,
        isPending: false,
        isValidationRejected: true,
        errorCode: code,
        errorMessage: errMsg,
      );
    } on AegisApiException catch (e) {
      if (!isFenceIntact()) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }
      _isSubmittingMode2Response = false;
      final code = e is AegisAuthException
          ? 'auth_required'
          : (e is AegisCycleNotFoundException ? 'mode2_not_found' : 'network_error');
      final errMsg = e.message.isNotEmpty
          ? e.message
          : 'Unable to reach server. Tap Retry to safely resend with the same key.';
      final updated = inFlightOp.copyWith(
        status: 'retry_ready',
        updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
        lastError: errMsg,
        errorCode: code,
      );
      if (requestPatientId != null) {
        await _vaultService.savePendingMode2ResponseOperation(
          updated,
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      _lastMode2ErrorCode = code;
      _lastMode2ErrorMessage = errMsg;
      _scheduleMode2AutoRetryIfEligible(updated);
      if (isFenceIntact()) notifyListeners();
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: inFlightOp.isWorkout,
        idempotencyKey: inFlightOp.idempotencyKey,
        sessionId: inFlightOp.sessionId,
        isPending: true,
        errorCode: code,
        errorMessage: errMsg,
      );
    } catch (e) {
      if (!isFenceIntact()) {
        return Mode2ActivityResponseResult(
          succeeded: false,
          isWorkout: inFlightOp.isWorkout,
          discardedDueToSessionSwitch: true,
        );
      }
      _isSubmittingMode2Response = false;
      final errMsg = 'Failed to submit Mode 2 response: $e';
      final updated = inFlightOp.copyWith(
        status: 'retry_ready',
        updatedAtUtc: _timeService.now.toUtc().toIso8601String(),
        lastError: errMsg,
        errorCode: 'unexpected_error',
      );
      if (requestPatientId != null) {
        await _vaultService.savePendingMode2ResponseOperation(
          updated,
          expectedPatientId: requestPatientId,
          expectedSessionEpoch: requestVaultEpoch,
        );
      }
      _lastMode2ErrorCode = 'unexpected_error';
      _lastMode2ErrorMessage = errMsg;
      _scheduleMode2AutoRetryIfEligible(updated);
      if (isFenceIntact()) notifyListeners();
      return Mode2ActivityResponseResult(
        succeeded: false,
        isWorkout: inFlightOp.isWorkout,
        idempotencyKey: inFlightOp.idempotencyKey,
        sessionId: inFlightOp.sessionId,
        isPending: true,
        errorCode: 'unexpected_error',
        errorMessage: errMsg,
      );
    }
  }

  /// Called when user taps "ТРЕНИРОВКА ЗАВЕРШЕНА"
  void finishWorkout() {
    _workoutEndTime = _timeService.now;
    currentState = AlertState.postWorkoutRecovery;
    _lastRecordedTime = _workoutEndTime;

    final duration = _workoutStartTime != null
        ? _workoutEndTime!.difference(_workoutStartTime!)
        : Duration.zero;

    final bool wasSimulated = isCurrentWorkoutSimulated;
    final String finishSource = wasSimulated
        ? (currentEvent?.source ?? 'simulated')
        : (currentEvent?.source ?? 'watch_sensor');

    if (_currentSessionId != null) {
      _vaultService.completeWorkoutSession(
        sessionId: _currentSessionId!,
        workoutCompletedAt: _workoutEndTime!,
      );

      _vaultService.addHeartRateSample(
        sessionId: _currentSessionId,
        timestamp: _workoutEndTime!,
        pulse: _currentPulse,
        phase: 'recovery_0_10 (каждые 2 мин)',
        source: finishSource,
        isSimulated: wasSimulated,
        note: 'Тренировка завершена (${duration.inMinutes} мин)',
      );
    }

    _recordLog(
      _workoutEndTime!,
      _currentPulse,
      'recovery_0_10 (каждые 2 мин)',
      'Тренировка завершена (${duration.inMinutes} мин)',
      wasSimulated,
      finishSource,
      _currentSessionId,
    );

    _isCurrentWorkoutSimulated = false;
    debugPrint("🏁 [VitalsMonitor]: Workout ended at $_workoutEndTime. Session: $_currentSessionId, Simulated: $wasSimulated, Duration: ${duration.inMinutes}m ${duration.inSeconds % 60}s. Switched to AlertState.postWorkoutRecovery.");
    onWorkoutCompleted?.call(_currentSessionId, _workoutEndTime!);
    notifyListeners();
  }

  /// Time simulator listener (TimeService)
  void _onTimeShifted() {
    final now = _timeService.now;

    // 1. Check for zero pulse anomaly across time jumps
    if (_currentPulse == 0 && _zeroPulseStartTime != null) {
      final minutesZero = now.difference(_zeroPulseStartTime!).inMinutes;
      if (minutesZero >= 2) {
        _triggerCriticalAnomaly("Возможная потеря сигнала датчика: пульс 0 уд/мин зафиксирован в течение $minutesZero мин. Проверьте контакт устройства.");
        return;
      }
    }

    // 2. Active workout phase: record missed sample gaps across time jumps (NO synthetic measurement fabrication!)
    if (currentState == AlertState.workoutActive && _workoutStartTime != null && _currentSessionId != null) {
      final lastTime = _lastRecordedTime ?? _workoutStartTime!;
      final minutesElapsed = now.difference(lastTime).inMinutes;

      if (minutesElapsed > 1) {
        _vaultService.recordMissedSamples(
          sessionId: _currentSessionId!,
          from: lastTime,
          to: now,
          expectedIntervalMinutes: 1,
          missedCount: minutesElapsed - 1,
          reason: 'time_jump_no_sensor_reading',
        );
        _lastRecordedTime = now;
        notifyListeners();
      }
      return;
    }

    // 3. Post-workout recovery phase: adaptive sampling intervals and gap detection
    if (currentState == AlertState.postWorkoutRecovery && _workoutEndTime != null && _currentSessionId != null) {
      // Check if pulse surged to 140+ during time jump
      if (_currentPulse >= 140) {
        _triggerSpikeAlert(
          _currentPulse,
          reason: "Скачок пульса после тренировки ($_currentPulse bpm)",
          source: _lastPulseSource,
          isSimulated: _lastPulseIsSimulated,
        );
        return;
      }

      final interval = getRequiredIntervalMinutes();
      final lastTime = _lastRecordedTime ?? _workoutEndTime!;
      final minutesElapsed = now.difference(lastTime).inMinutes;

      if (minutesElapsed > interval) {
        final missedCount = (minutesElapsed / interval).floor() - 1;
        if (missedCount > 0) {
          _vaultService.recordMissedSamples(
            sessionId: _currentSessionId!,
            from: lastTime,
            to: now,
            expectedIntervalMinutes: interval,
            missedCount: missedCount,
            reason: 'time_jump_no_sensor_reading',
          );
        }
        _lastRecordedTime = now;
        notifyListeners();
      }

      // Check if recovery period elapsed (50+ min)
      final totalElapsedSinceEnd = now.difference(_workoutEndTime!).inMinutes;
      if (totalElapsedSinceEnd >= 50) {
        _vaultService.finishDataCollection(
          sessionId: _currentSessionId!,
          reason: 'standard_recovery_period_completed',
        );
      }
      return;
    }

    // 4. Standby idle mode
    if (currentState == AlertState.idle) {
      if (_currentPulse >= 140) {
        _triggerSpikeAlert(
          _currentPulse,
          reason: "Высокий пульс при перемотке ($_currentPulse bpm)",
          source: _lastPulseSource,
          isSimulated: _lastPulseIsSimulated,
        );
      } else if (_pulseBuffer.length >= 3) {
        _analyzeForSpike(
          _pulseBuffer.last,
          source: _lastPulseSource,
          isSimulated: _lastPulseIsSimulated,
        );
      }
    }
  }

  /// Synchronizes Flutter's existing `waitingUserResponse` state with an authoritative
  /// Backend Mode 2 workout confirmation directive (`request_id = wc_{episode_id}`)
  /// opened from a background Watch batch (S4-C).
  void syncFromServerWorkoutConfirmationDirective({
    required String requestId,
    required String episodeId,
    required int triggerPulse,
    required int baselinePulse,
    required DateTime measuredAtUtc,
  }) {
    final cleanReq = requestId.trim();
    if (cleanReq.isEmpty) return;
    if (_resolvedWorkoutConfirmationRequestIds.contains(cleanReq)) return;
    // P1-1: Never clobber an in-flight Mode 2 submission with a directive refresh!
    if (_isSubmittingMode2Response) return;
    if (_activeWorkoutConfirmationRequestId == cleanReq &&
        (currentState == AlertState.waitingUserResponse || hasPendingWorkoutReconfirmation)) {
      return;
    }
    if (_confirmedServerEpisodeId == episodeId &&
        (currentState == AlertState.workoutActive ||
            currentState == AlertState.inChatWithAthena)) {
      return;
    }

    _baselinePulse = baselinePulse > 0 ? baselinePulse : _baselinePulse;
    _currentPulse = triggerPulse > 0 ? triggerPulse : _currentPulse;

    // Part 2: Repeated non-critical HR deviation during an ALREADY active WorkoutSession.
    // Preserve AlertState.workoutActive, original session_id, workoutStartTime, and chart history;
    // surface VitalsActivityCheckModal cleanly on top of WorkoutSessionModal.
    if (currentState == AlertState.workoutActive) {
      final thresholds = _vaultService.getVitalsThresholds() ??
          const VitalsThresholds(
            minPessimumBpm: 45,
            maxPessimumBpm: 140,
            maxSpikeDeltaBpm: 40,
            clinicalRationale: 'Default safety thresholds',
          );
      _reconfirmationAlertContext = VitalsAlertContext(
        timestamp: measuredAtUtc,
        baselinePulse: _baselinePulse,
        currentPulse: _currentPulse,
        pulseHistoryLast5Min: List.from(_pulseBuffer),
        thresholds: thresholds,
        source: 'watch_sensor',
        isSimulated: false,
      );
      _activeWorkoutConfirmationRequestId = cleanReq;
      _confirmedServerEpisodeId = episodeId;
      notifyListeners();
      return;
    }

    _triggerSpikeAlert(
      _currentPulse,
      timestamp: measuredAtUtc,
      reason: 'Server Mode 2 workout confirmation ($cleanReq)',
      source: 'watch_sensor',
      isSimulated: false,
    );
    _activeWorkoutConfirmationRequestId = cleanReq;
    _confirmedServerEpisodeId = episodeId;
    notifyListeners();
  }

  /// Applies a YES / NO resolution already confirmed on Backend via Android notification
  /// or Wear OS notification so Flutter stays 100% synchronized without duplicate POSTs (S4-C).
  void applyExternalWorkoutResolution({
    required String requestId,
    required bool isWorkout,
    String? episodeId,
    String? sessionId,
    String? lastAthenaReply,
    bool emergencyTrigger = false,
    String? emergencyChatId,
  }) {
    final cleanReq = requestId.trim();
    if (cleanReq.isNotEmpty) {
      _resolvedWorkoutConfirmationRequestIds.add(cleanReq);
    }
    if (_activeWorkoutConfirmationRequestId != null &&
        _activeWorkoutConfirmationRequestId!.trim().isNotEmpty) {
      _resolvedWorkoutConfirmationRequestIds
          .add(_activeWorkoutConfirmationRequestId!.trim());
    }
    if (episodeId != null && episodeId.trim().isNotEmpty) {
      _confirmedServerEpisodeId = episodeId.trim();
    }
    final bool wasActiveWorkout = currentState == AlertState.workoutActive;
    _activeWorkoutConfirmationRequestId = null;
    _reconfirmationAlertContext = null;
    _lastMode2ErrorCode = null;
    _lastMode2ErrorMessage = null;

    if (isWorkout) {
      if (wasActiveWorkout) {
        // Part 2 repeated YES from Watch/Android notification: keep original session_id,
        // timer, and chart history completely intact without creating a new session!
        _isWorkoutServerConfirmed = true;
      } else {
        final resolvedSessionId = (sessionId != null && sessionId.trim().isNotEmpty)
            ? sessionId.trim()
            : (_currentSessionId ?? 'ws_${_timeService.now.millisecondsSinceEpoch}');
        final event = currentEvent ??
            VitalsAlertContext(
              timestamp: _timeService.now,
              baselinePulse: _baselinePulse,
              currentPulse: _currentPulse,
              pulseHistoryLast5Min: List.from(_pulseBuffer),
              thresholds: _vaultService.getVitalsThresholds() ??
                  const VitalsThresholds(
                    minPessimumBpm: 45,
                    maxPessimumBpm: 140,
                    maxSpikeDeltaBpm: 40,
                    clinicalRationale: 'Default safety thresholds',
                  ),
              source: 'watch_sensor',
              isSimulated: false,
            );
        _ensureLocalWorkoutStarted(
          event: event.copyWith(isPhysicalActivity: true),
          sessionId: resolvedSessionId,
        );
        _isWorkoutServerConfirmed = true;
      }
    } else {
      // Part 2 repeated NO from Watch/Android notification during active workout:
      // finish local WorkoutSession preserving collected data (NO duplicate workout-finish POST)
      // and transition to Emergency ATHENA flow.
      if (wasActiveWorkout && _currentSessionId != null) {
        final nowEnd = _timeService.now;
        _vaultService.completeWorkoutSession(
          sessionId: _currentSessionId!,
          workoutCompletedAt: nowEnd,
          completionReason: 'emergency_escalation',
          isActivityEndTimeVerified: false,
        );
        _vaultService.finishDataCollection(
          sessionId: _currentSessionId!,
          reason: 'emergency_escalation',
        );
        _workoutEndTime = nowEnd;
      }
      final cleanEp = episodeId?.trim() ?? '';
      final cleanChat = emergencyChatId?.trim() ?? '';
      if (wasActiveWorkout &&
          cleanEp.isNotEmpty &&
          !_handledServerEscalationEpisodeIds.contains(cleanEp)) {
        _handledServerEscalationEpisodeIds.add(cleanEp);
        _pendingWorkoutEmergencyEscalation = WorkoutEmergencyEscalation(
          episodeId: cleanEp,
          emergencyChatId: cleanChat.isNotEmpty ? cleanChat : null,
          emergencyTrigger: emergencyTrigger,
          escalatedAtUtc: _timeService.now.toUtc(),
        );
      }
      currentState = AlertState.inChatWithAthena;
    }

    if (lastAthenaReply != null && lastAthenaReply.trim().isNotEmpty) {
      _persistAthenaReplyIfNew(lastAthenaReply);
    }
    if (emergencyTrigger) {
      _pendingEmergencyTrigger = true;
    }
    if (!_isDisposed) notifyListeners();
  }

  /// Dismisses an active `waitingUserResponse` or repeated workout confirmation prompt
  /// if Backend marked the matching `requestId` expired or closed the underlying episode (S4-C).
  void dismissWorkoutConfirmationIfMatches(String requestId) {
    final cleanReq = requestId.trim();
    if (!isAwaitingWorkoutConfirmation) return;
    if (cleanReq.isNotEmpty &&
        _activeWorkoutConfirmationRequestId != null &&
        _activeWorkoutConfirmationRequestId != cleanReq) {
      return;
    }
    if (cleanReq.isNotEmpty) {
      _resolvedWorkoutConfirmationRequestIds.add(cleanReq);
    }
    if (_activeWorkoutConfirmationRequestId != null &&
        _activeWorkoutConfirmationRequestId!.trim().isNotEmpty) {
      _resolvedWorkoutConfirmationRequestIds
          .add(_activeWorkoutConfirmationRequestId!.trim());
    }
    _activeWorkoutConfirmationRequestId = null;
    if (hasPendingWorkoutReconfirmation || currentState == AlertState.workoutActive) {
      _reconfirmationAlertContext = null;
    } else {
      currentState = AlertState.idle;
      currentEvent = null;
    }
    if (!_isDisposed) notifyListeners();
  }

  /// Applies an authoritative Backend monitoring directive transition out of
  /// `AlertState.workoutActive` into `recovery` or `normal` (e.g. after the 3-hour
  /// server workout timeout or remote completion).
  ///
  /// Strictly does NOT emit `onWorkoutCompleted`, does NOT POST `workout-finish`,
  /// does NOT create a new `WorkoutSession`, and preserves all collected workout data.
  bool applyServerWorkoutAutoFinish({
    required String targetMode,
    String completionReason = 'timeout',
    DateTime? completedAtUtc,
    DateTime? directiveGeneratedAtUtc,
    String? serverSessionId,
    String? expectedCycleId,
    String? expectedPatientId,
  }) {
    if (currentState != AlertState.workoutActive) return false;
    if (isCurrentWorkoutSimulated) return false;
    // Protect offline / not-yet-server-confirmed workouts from stale pre-confirmation 'normal' directives.
    if (!_isWorkoutServerConfirmed) return false;
    // Protect newly confirmed workouts from in-flight directives generated BEFORE confirmation.
    if (directiveGeneratedAtUtc != null &&
        _activityConfirmedTime != null &&
        directiveGeneratedAtUtc.toUtc().isBefore(_activityConfirmedTime!.toUtc())) {
      return false;
    }

    final cleanPatient = expectedPatientId?.trim();
    if (cleanPatient != null &&
        cleanPatient.isNotEmpty &&
        _activePatientId != null &&
        _activePatientId!.isNotEmpty &&
        cleanPatient != _activePatientId) {
      return false;
    }
    final cleanCycle = expectedCycleId?.trim();
    final effectiveActiveCycle = _resolveEffectiveCycleId();
    if (cleanCycle != null &&
        cleanCycle.isNotEmpty &&
        effectiveActiveCycle != null &&
        effectiveActiveCycle.isNotEmpty &&
        cleanCycle != effectiveActiveCycle) {
      return false;
    }
    final cleanServerSession = serverSessionId?.trim();
    if (targetMode == 'recovery' &&
        cleanServerSession != null &&
        cleanServerSession.isNotEmpty &&
        _currentSessionId != null &&
        _currentSessionId!.isNotEmpty &&
        cleanServerSession != _currentSessionId) {
      // Do not close a newly started WorkoutSession using an older session's recovery directive.
      return false;
    }

    final normalizedMode = targetMode.trim().toLowerCase();
    if (normalizedMode != 'recovery' && normalizedMode != 'normal') {
      return false;
    }

    final normalizedReason = completionReason.trim().isNotEmpty
        ? completionReason.trim().toLowerCase()
        : 'timeout';
    final effectiveEnd = completedAtUtc?.toLocal() ?? _timeService.now;
    final bool verifiedEndTime = normalizedReason == 'manual';

    _workoutEndTime = effectiveEnd;
    _lastRecordedTime = effectiveEnd;

    if (_currentSessionId != null) {
      _vaultService.completeWorkoutSession(
        sessionId: _currentSessionId!,
        workoutCompletedAt: effectiveEnd,
        completionReason: normalizedReason,
        isActivityEndTimeVerified: verifiedEndTime,
      );
      if (normalizedMode == 'normal') {
        _vaultService.finishDataCollection(
          sessionId: _currentSessionId!,
          reason: normalizedReason,
        );
      }
    }

    final String logNote = normalizedReason == 'timeout'
        ? 'Автозавершение тренировки (таймаут 3 ч)'
        : 'Тренировка завершена ($normalizedReason)';
    final String logPhase = normalizedMode == 'recovery'
        ? 'recovery_0_10 (каждые 2 мин)'
        : 'standard';

    _recordLog(
      effectiveEnd,
      _currentPulse,
      logPhase,
      logNote,
      false,
      currentEvent?.source ?? 'watch_sensor',
      _currentSessionId,
    );

    if (normalizedMode == 'recovery') {
      currentState = AlertState.postWorkoutRecovery;
    } else {
      currentState = AlertState.idle;
      currentEvent = null;
      _activeWorkoutConfirmationRequestId = null;
    }

    _isCurrentWorkoutSimulated = false;
    debugPrint(
      "🏁 [VitalsMonitor]: Server-authoritative workout finish applied "
      "(mode=$normalizedMode, reason=$normalizedReason, session=$_currentSessionId, no duplicate workout-finish POST).",
    );
    if (!_isDisposed) notifyListeners();
    return true;
  }

  /// Applies a server-authoritative critical Mode 2 escalation received while
  /// `AlertState.workoutActive` is active.
  ///
  /// Automatically finishes the active local WorkoutSession while preserving all
  /// collected data (reason='emergency_escalation', NO duplicate workout-finish POST),
  /// transitions to `AlertState.inChatWithAthena`, and surfaces [WorkoutEmergencyEscalation]
  /// so UI displays EmergencyMedicalModal and opens the corresponding ATHENA emergency chat.
  bool applyServerMode2EscalationDuringWorkout({
    required String episodeId,
    String? emergencyChatId,
    bool emergencyTrigger = true,
    DateTime? escalatedAtUtc,
    String? expectedCycleId,
    String? expectedPatientId,
  }) {
    final cleanEp = episodeId.trim();
    if (cleanEp.isEmpty) return false;
    if (_handledServerEscalationEpisodeIds.contains(cleanEp)) return false;
    if (currentState != AlertState.workoutActive) return false;
    if (isCurrentWorkoutSimulated) return false;

    final cleanPatient = expectedPatientId?.trim();
    if (cleanPatient != null &&
        cleanPatient.isNotEmpty &&
        _activePatientId != null &&
        _activePatientId!.isNotEmpty &&
        cleanPatient != _activePatientId) {
      return false;
    }
    final cleanCycle = expectedCycleId?.trim();
    final effectiveActiveCycle = _resolveEffectiveCycleId();
    if (cleanCycle != null &&
        cleanCycle.isNotEmpty &&
        effectiveActiveCycle != null &&
        effectiveActiveCycle.isNotEmpty &&
        cleanCycle != effectiveActiveCycle) {
      return false;
    }

    _handledServerEscalationEpisodeIds.add(cleanEp);
    final effectiveAt = (escalatedAtUtc ?? _timeService.now).toUtc();

    if (_currentSessionId != null) {
      _vaultService.completeWorkoutSession(
        sessionId: _currentSessionId!,
        workoutCompletedAt: effectiveAt.toLocal(),
        completionReason: 'emergency_escalation',
        isActivityEndTimeVerified: false,
      );
      _vaultService.finishDataCollection(
        sessionId: _currentSessionId!,
        reason: 'emergency_escalation',
      );
    }

    _workoutEndTime = effectiveAt.toLocal();
    _confirmedServerEpisodeId = cleanEp;
    _activeWorkoutConfirmationRequestId = null;
    _isCurrentWorkoutSimulated = false;
    currentState = AlertState.inChatWithAthena;

    final cleanChatId = emergencyChatId?.trim();
    _pendingEmergencyTrigger = true;
    _pendingWorkoutEmergencyEscalation = WorkoutEmergencyEscalation(
      episodeId: cleanEp,
      emergencyChatId: (cleanChatId != null && cleanChatId.isNotEmpty) ? cleanChatId : null,
      emergencyTrigger: true,
      escalatedAtUtc: effectiveAt,
    );

    debugPrint(
      "🚨 [VitalsMonitor]: Server critical Mode 2 escalation during workout "
      "(episode=$cleanEp, chat=$cleanChatId, session=$_currentSessionId).",
    );
    if (!_isDisposed) notifyListeners();
    return true;
  }

  /// Resets state back to standby mode from chat or anomaly screens
  void resetToIdle() {
    currentState = AlertState.idle;
    currentEvent = null;
    criticalAnomalyReason = null;
    _zeroPulseStartTime = null;
    _activeWorkoutConfirmationRequestId = null;
    debugPrint("🔄 [VitalsMonitor]: State returned to AlertState.idle.");
    notifyListeners();
  }

  /// Complete state reset to default without deleting persistent workout history
  void reset() {
    _cancelMode2AutoRetryTimer(resetAttempts: true);
    currentState = AlertState.idle;
    currentEvent = null;
    _lastRecordedTime = null;
    _workoutStartTime = null;
    _workoutEndTime = null;
    _anomalyDetectedTime = null;
    _activityConfirmedTime = null;
    _currentSessionId = null;
    _zeroPulseStartTime = null;
    criticalAnomalyReason = null;
    _isSubmittingMode2Response = false;
    _activeMode2SubmissionFuture = null;
    _isWorkoutServerConfirmed = false;
    _isCurrentWorkoutSimulated = false;
    _confirmedServerEpisodeId = null;
    _activeWorkoutConfirmationRequestId = null;
    _reconfirmationAlertContext = null;
    _resolvedWorkoutConfirmationRequestIds.clear();
    _handledServerEscalationEpisodeIds.clear();
    _pendingWorkoutEmergencyEscalation = null;
    _pendingEmergencyTrigger = false;
    _lastMode2ErrorMessage = null;
    _lastMode2ErrorCode = null;
    _lastHandledSpikeEpochMs = null;
    // NOTE: We do NOT clear _workoutPulseLog and do NOT delete Vault history!
    _pulseBuffer.clear();
    _currentPulse = 70;
    _lastPulseSource = 'unknown';
    _lastPulseIsSimulated = false;
    debugPrint("🔄 [VitalsMonitor]: Service reset to standby mode (AlertState.idle). Workout history preserved.");
    notifyListeners();
  }

  @override
  void dispose() {
    _isDisposed = true;
    _cancelMode2AutoRetryTimer(resetAttempts: true);
    _timeService.removeListener(_onTimeShifted);
    _vaultService.removeListener(_onVaultChanged);
    _syncQueue?.removeListener(_onSyncQueueChanged);
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    super.dispose();
  }
}
