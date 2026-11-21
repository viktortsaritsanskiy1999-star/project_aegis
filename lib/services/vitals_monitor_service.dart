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

  const PulseRecord({
    required this.timestamp,
    required this.pulse,
    required this.phase,
    this.note = '',
    this.isSimulated = false,
    this.source = 'watch_sensor',
    this.sessionId,
  });

  Map<String, dynamic> toJson() => {
    'timestamp': timestamp.toIso8601String(),
    'pulse': pulse,
    'phase': phase,
    'note': note,
    'is_simulated': isSimulated,
    'source': source,
    if (sessionId != null) 'session_id': sessionId,
  };

  factory PulseRecord.fromJson(Map<String, dynamic> json) => PulseRecord(
    timestamp: DateTime.tryParse(json['timestamp']?.toString() ?? '') ?? DateTime.now(),
    pulse: (json['pulse'] as num?)?.toInt() ?? 0,
    phase: json['phase']?.toString() ?? 'workout',
    note: json['note']?.toString() ?? '',
    isSimulated: json['is_simulated'] == true,
    source: json['source']?.toString() ?? 'watch_sensor',
    sessionId: json['session_id']?.toString(),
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

  final List<int> _pulseBuffer = []; // Pulse measurement history (last 10 points)
  int _baselinePulse = 60;          // Baseline pulse level before spike
  int _currentPulse = 70;           // Latest pulse reading
  String _lastPulseSource = 'unknown';
  bool _lastPulseIsSimulated = false;

  int get currentPulse => _currentPulse;
  int get baselinePulse => _baselinePulse;
  List<int> get pulseBuffer => List.unmodifiable(_pulseBuffer);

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
  bool _pendingEmergencyTrigger = false;
  String? _lastMode2ErrorMessage;
  String? _lastMode2ErrorCode;
  int? _lastHandledSpikeEpochMs;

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
  })  : _apiClient = apiClient,
        _syncQueue = syncQueue {
    _activePatientId = _normalizePatientId(
      authSessionManager?.confirmedAttributionPatientId ?? _vaultService.activePatientId,
    );
    _activeCycleId = _vaultService.activeOnboardingCycleId;
    _timeService.addListener(_onTimeShifted);
    _vaultService.addListener(_onVaultChanged);
    if (authSessionManager != null) {
      bindAuthSessionManager(authSessionManager);
    }
  }

  /// Binds the production [AegisApiClient] used for server Mode 2 explicit responses.
  void bindApiClient(AegisApiClient? apiClient) {
    _apiClient = apiClient;
  }

  /// Binds [VitalsSyncQueue] so active server-confirmed `cycle_id` is coordinated.
  void bindSyncQueue(VitalsSyncQueue? syncQueue) {
    _syncQueue = syncQueue;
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
    _handlePatientTransition(confirmedId);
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
      _activeCycleId = _vaultService.activeOnboardingCycleId;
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
        _activeCycleId = _vaultService.activeOnboardingCycleId;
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
    _activeCycleId = (_normalizePatientId(_vaultService.activePatientId) == newPatientId)
        ? _vaultService.activeOnboardingCycleId
        : null;

    // Immediately clear all active workout, alert, modal, and transient pulse state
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
    _pendingEmergencyTrigger = false;
    _lastMode2ErrorMessage = null;
    _lastMode2ErrorCode = null;
    _lastHandledSpikeEpochMs = null;
    _pulseBuffer.clear();
    _workoutPulseLog.clear();
    _currentPulse = 70;
    _baselinePulse = 60;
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
  ]) {
    _workoutPulseLog.add(PulseRecord(
      timestamp: time,
      pulse: pulse,
      phase: phase,
      note: note,
      isSimulated: isSimulated,
      source: source,
      sessionId: sessionId ?? _currentSessionId,
    ));
    _lastRecordedTime = time;
    debugPrint("📝 [VitalsMonitor Log]: $pulse bpm ($phase${note.isNotEmpty ? ', $note' : ''}${isSimulated ? ', SIMULATED' : ''}) at $time");
  }

  /// Returns required sampling interval in minutes depending on the current phase
  int getRequiredIntervalMinutes() {
    if (currentState == AlertState.workoutActive) {
      return 1; // During workout: every 1 minute
    }
    if (currentState == AlertState.postWorkoutRecovery && _workoutEndTime != null) {
      final elapsed = _timeService.now.difference(_workoutEndTime!).inMinutes;
      if (elapsed < 10) {
        return 2; // 0 to 10 min: every 2 minutes
      } else if (elapsed < 50) {
        return 5; // 10 to 50 min: every 5 minutes
      } else {
        return 10; // 50+ min: standard Samsung Health mode (every 10 minutes)
      }
    }
    return 10; // Default standard mode: every 10 minutes
  }

  /// Main entry method: called when a new pulse value arrives from the watch/panel/tests
  void onNewPulseRead(
    int newPulse, {
    DateTime? timestamp,
    String source = 'watch_sensor',
    bool isSimulated = false,
    int? spo2,
  }) {
    final DateTime effectiveTime = timestamp ?? _timeService.now;
    _currentPulse = newPulse;
    _lastPulseSource = source;
    _lastPulseIsSimulated = isSimulated;

    if (newPulse > 0) {
      _pulseBuffer.add(newPulse);
      if (_pulseBuffer.length > 10) {
        _pulseBuffer.removeAt(0); // Keep only last 10 points
      }
    }

    debugPrint("📥 [VitalsMonitor]: New pulse: $newPulse bpm at $effectiveTime (Buffer: ${_pulseBuffer.length}, State: $currentState, Source: $source, Simulated: $isSimulated)");

    // 1. Zero pulse check (sensor lost / detached anomaly)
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
          if (_pulseBuffer.length >= 2) {
            final previousValues = _pulseBuffer.sublist(0, _pulseBuffer.length - 1);
            _baselinePulse = previousValues.reduce((a, b) => a < b ? a : b);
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
        _recordLog(effectiveTime, newPulse, 'workout', '', isSimulated, source, _currentSessionId);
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
              : (elapsed < 50 ? 'recovery_10_50 (каждые 5 мин)' : 'standard (каждые 10 мин)');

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

        // Check physiological recovery end
        if (newPulse <= (_baselinePulse * 1.15) && _currentSessionId != null) {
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

  /// Sharp spike detection algorithm based on Chief Doctor thresholds
  void _analyzeForSpike(
    int currentPulse, {
    DateTime? timestamp,
    String source = 'watch_sensor',
    bool isSimulated = false,
    int? spo2,
  }) {
    final VitalsThresholds? doctorThresholds = _vaultService.getVitalsThresholds();

    if (doctorThresholds == null) {
      debugPrint("⏸️ [VitalsMonitor]: Chief Doctor thresholds are not formed yet. Analysis blocked.");
      return;
    }

    // Ignore values below 30 bpm
    if (currentPulse < 30) {
      debugPrint("⚠️ [VitalsMonitor]: Pulse $currentPulse bpm is below artifact threshold (30). Skipping.");
      return;
    }

    // Need at least 3 measurements in buffer
    if (_pulseBuffer.length < 3) {
      debugPrint("⏳ [VitalsMonitor]: Accumulated ${_pulseBuffer.length}/3 points. Analysis not required yet.");
      return;
    }

    // Calculate baseline resting pulse
    final previousValues = _pulseBuffer.sublist(0, _pulseBuffer.length - 1);
    _baselinePulse = previousValues.reduce((a, b) => a < b ? a : b);

    final bool isSpike = doctorThresholds.isSpikeDetected(
      currentPulse: currentPulse,
      baselinePulse: _baselinePulse,
    );

    debugPrint("📊 [VitalsMonitor]: Baseline: $_baselinePulse bpm, Peak: $currentPulse bpm | Thresholds: [Min: ${doctorThresholds.minPessimumBpm}, Max: ${doctorThresholds.maxPessimumBpm}, Delta: ${doctorThresholds.maxSpikeDeltaBpm}]");

    if (isSpike) {
      _triggerSpikeAlert(
        currentPulse,
        timestamp: timestamp,
        reason: "Превышение порогов Главврача (Пик: $currentPulse, База: $_baselinePulse)",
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
    final candidates = [
      explicitCycleId,
      overrideQueue?.activeCycleId,
      _syncQueue?.activeCycleId,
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
    String? userMessage,
    String? symptoms,
  }) {
    // Single-flight guard: 10 rapid taps coalesce into the exact same in-flight submission.
    if (_activeMode2SubmissionFuture != null) {
      return _activeMode2SubmissionFuture!;
    }

    final future = _submitMode2ActivityResponse(
      isActivity: isActivity,
      apiClient: apiClient ?? _apiClient,
      syncQueue: syncQueue ?? _syncQueue,
      explicitCycleId: cycleId,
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
    String? userMessage,
    String? symptoms,
  }) async {
    final event = currentEvent;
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
    currentEvent = updatedEvent;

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
      final String stableKey = _buildStableMode2IdempotencyKey(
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
        baselinePulse: event.baselinePulse,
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

    // For Yes: preserve local workout flow immediately (offline-first, no local sample loss,
    // no duplicate WorkoutSession creation, single shared session_id).
    if (isActivity) {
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

  /// Resets state back to standby mode from chat or anomaly screens
  void resetToIdle() {
    currentState = AlertState.idle;
    currentEvent = null;
    criticalAnomalyReason = null;
    _zeroPulseStartTime = null;
    debugPrint("🔄 [VitalsMonitor]: State returned to AlertState.idle.");
    notifyListeners();
  }

  /// Complete state reset to default without deleting persistent workout history
  void reset() {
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
    _timeService.removeListener(_onTimeShifted);
    _vaultService.removeListener(_onVaultChanged);
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    super.dispose();
  }
}
