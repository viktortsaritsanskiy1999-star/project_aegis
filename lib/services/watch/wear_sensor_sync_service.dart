import 'dart:async';
import 'dart:convert';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import '../api/aegis_api_client.dart';
import '../auth/auth_session_manager.dart';
import '../health_data_provider.dart';
import '../sync/vitals_sync_queue.dart';
import '../vault_service.dart';
import '../vitals_monitor_service.dart';
import 'watch_connection_state.dart';

/// Low-level transport contract over `com.hai.aegis/wear_transport` (S4-B)
/// so [WearSensorSyncService] is 100% unit-testable without platform channels.
abstract class WearTransportChannelClient {
  void setIncomingEventHandler(
    Future<void> Function(String method, Map<String, dynamic> args)? handler,
  );
  Future<Map<String, dynamic>> getTransportStatus();
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  });
  Future<bool> clearPatientRelay();
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int cadenceSeconds = 300,
    int ttlSeconds = 300,
  });
  Future<Map<String, dynamic>> drainReceivedBuffer({required String patientId});
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  });
}

/// Optional S4-C extension implemented by [MethodChannelWearTransportClient]
/// for authoritative Backend directive execution, interactive workout confirmation
/// notification sync, and ATHENA chat deep link handoff.
abstract class WearScenarioChannelClient implements WearTransportChannelClient {
  Future<bool> applyBackendDirective({required String directiveJson});
  Future<bool> notifyWorkoutConfirmationResolved({
    required String requestId,
    required bool isWorkout,
  });
  Future<String?> consumePendingAthenaDeepLink();
}

/// Production MethodChannel client backed by Android's `WearDataLayerBridge.kt`.
class MethodChannelWearTransportClient implements WearScenarioChannelClient {
  static const MethodChannel _channel =
      MethodChannel('com.hai.aegis/wear_transport');

  MethodChannelWearTransportClient();

  @override
  void setIncomingEventHandler(
    Future<void> Function(String method, Map<String, dynamic> args)? handler,
  ) {
    if (handler == null) {
      _channel.setMethodCallHandler(null);
      return;
    }
    _channel.setMethodCallHandler((call) async {
      final args = _normalizeMap(call.arguments);
      await handler(call.method, args);
    });
  }

  @override
  Future<Map<String, dynamic>> getTransportStatus() async {
    final raw = await _channel.invokeMethod<dynamic>('getTransportStatus');
    return _normalizeMap(raw);
  }

  @override
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'bindPatientRelay',
      <String, dynamic>{
        'patientId': patientId,
        'apiBaseUrl': apiBaseUrl,
        'accessToken': accessToken,
        'cycleId': cycleId,
      },
    );
    return _normalizeMap(raw);
  }

  @override
  Future<bool> clearPatientRelay() async {
    final raw = await _channel.invokeMethod<dynamic>('clearPatientRelay');
    return raw == true;
  }

  @override
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int cadenceSeconds = 300,
    int ttlSeconds = 300,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'sendCommand',
      <String, dynamic>{
        'commandType': commandType,
        'cadenceSeconds': cadenceSeconds,
        'ttlSeconds': ttlSeconds,
      },
    );
    return _normalizeMap(raw);
  }

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({
    required String patientId,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'drainReceivedBuffer',
      <String, dynamic>{'patientId': patientId},
    );
    return _normalizeMap(raw);
  }

  @override
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'acknowledgeReceivedBuffer',
      <String, dynamic>{
        'patientId': patientId,
        'snapshotSeq': snapshotSeq,
      },
    );
    return raw == true;
  }

  @override
  Future<bool> applyBackendDirective({required String directiveJson}) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'applyBackendDirective',
      <String, dynamic>{'directiveJson': directiveJson},
    );
    return raw == true;
  }

  @override
  Future<bool> notifyWorkoutConfirmationResolved({
    required String requestId,
    required bool isWorkout,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'notifyWorkoutConfirmationResolved',
      <String, dynamic>{
        'requestId': requestId,
        'isWorkout': isWorkout,
      },
    );
    return raw == true;
  }

  @override
  Future<String?> consumePendingAthenaDeepLink() async {
    final raw = await _channel.invokeMethod<dynamic>('consumePendingAthenaDeepLink');
    final s = raw?.toString().trim();
    return (s != null && s.isNotEmpty) ? s : null;
  }

  static Map<String, dynamic> _normalizeMap(dynamic raw) {
    if (raw is Map) {
      return raw.map((k, v) => MapEntry(k.toString(), _normalizeValue(v)));
    }
    return <String, dynamic>{};
  }

  static dynamic _normalizeValue(dynamic value) {
    if (value is Map) return _normalizeMap(value);
    if (value is List) return value.map(_normalizeValue).toList();
    return value;
  }
}

/// Summary of an incoming Wear OS command ACK from Galaxy Watch.
class WearCommandAckSummary {
  final String commandId;
  final String commandType;
  final String status;
  final String detail;
  final bool hrActive;
  final bool spo2Active;
  final bool screenInteractive;
  final DateTime timestampUtc;

  const WearCommandAckSummary({
    required this.commandId,
    required this.commandType,
    required this.status,
    required this.detail,
    required this.hrActive,
    required this.spo2Active,
    required this.screenInteractive,
    required this.timestampUtc,
  });

  static WearCommandAckSummary? tryParseJson(String rawJson) {
    try {
      final decoded = jsonDecode(rawJson);
      if (decoded is! Map) return null;
      final tsMs = (decoded['timestamp_utc_ms'] as num?)?.toInt() ?? 0;
      return WearCommandAckSummary(
        commandId: decoded['command_id']?.toString() ?? '',
        commandType: decoded['command_type']?.toString() ?? '',
        status: decoded['status']?.toString() ?? '',
        detail: decoded['detail']?.toString() ?? '',
        hrActive: decoded['hr_active'] == true,
        spo2Active: decoded['spo2_active'] == true,
        screenInteractive: decoded['screen_interactive'] == true,
        timestampUtc: tsMs > 0
            ? DateTime.fromMillisecondsSinceEpoch(tsMs, isUtc: true)
            : DateTime.now().toUtc(),
      );
    } catch (_) {
      return null;
    }
  }
}

/// Parsed S4-C deep link payload targeting an existing ATHENA emergency/routine chat thread.
class AthenaChatDeepLinkRequest {
  final String? chatId;
  final String? episodeId;
  final String? requestId;
  final bool emergencyTrigger;
  final String source;

  const AthenaChatDeepLinkRequest({
    this.chatId,
    this.episodeId,
    this.requestId,
    this.emergencyTrigger = false,
    this.source = 'deep_link',
  });

  static AthenaChatDeepLinkRequest? tryParseJson(String? raw) {
    if (raw == null || raw.trim().isEmpty) return null;
    try {
      final decoded = jsonDecode(raw);
      if (decoded is! Map) return null;
      final chatId = decoded['chat_id']?.toString().trim();
      final episodeId = decoded['episode_id']?.toString().trim();
      final requestId = decoded['request_id']?.toString().trim();
      return AthenaChatDeepLinkRequest(
        chatId: (chatId != null && chatId.isNotEmpty) ? chatId : null,
        episodeId: (episodeId != null && episodeId.isNotEmpty) ? episodeId : null,
        requestId: (requestId != null && requestId.isNotEmpty) ? requestId : null,
        emergencyTrigger: decoded['emergency_trigger'] == true,
        source: decoded['source']?.toString().trim().isNotEmpty == true
            ? decoded['source'].toString().trim()
            : 'deep_link',
      );
    } catch (_) {
      return null;
    }
  }
}

/// HR-03: Ephemeral UI-only Live BPM sample pushed directly Watch -> Phone via
/// Wear OS Data Layer `/aegis/s4b/live_bpm` while the Workout Monitoring screen is open.
class WatchLiveBpmSample {
  final int? bpm;
  final DateTime? measuredAtUtc;
  final DateTime receivedAtUtc;
  final bool valid;
  final int statusCode;
  final String? activeSessionId;
  final bool watchScreenInteractive;
  final String? patientId;
  final String? patientHash;
  final String? reason;

  const WatchLiveBpmSample({
    required this.bpm,
    required this.measuredAtUtc,
    required this.receivedAtUtc,
    required this.valid,
    required this.statusCode,
    this.activeSessionId,
    this.watchScreenInteractive = false,
    this.patientId,
    this.patientHash,
    this.reason,
  });

  static WatchLiveBpmSample? tryParseJson(
    String? raw, {
    required DateTime receivedAtUtc,
    String? patientId,
  }) {
    if (raw == null || raw.trim().isEmpty) return null;
    try {
      final decoded = jsonDecode(raw);
      if (decoded is! Map) return null;
      final rawBpm = (decoded['bpm'] as num?)?.toInt();
      final validBpm = (rawBpm != null && rawBpm >= 20 && rawBpm <= 300) ? rawBpm : null;
      final measMs = (decoded['measured_at_utc_ms'] as num?)?.toInt();
      final measuredAt = (measMs != null && measMs > 0)
          ? DateTime.fromMillisecondsSinceEpoch(measMs, isUtc: true)
          : null;
      final sid = decoded['active_session_id']?.toString().trim();
      final pHash = decoded['patient_hash']?.toString().trim();
      final reason = decoded['reason']?.toString().trim();
      final isValid = decoded['valid'] == true && validBpm != null && measuredAt != null;
      return WatchLiveBpmSample(
        bpm: isValid ? validBpm : null,
        measuredAtUtc: measuredAt,
        receivedAtUtc: receivedAtUtc.toUtc(),
        valid: isValid,
        statusCode: (decoded['status_code'] as num?)?.toInt() ?? 0,
        activeSessionId: (sid != null && sid.isNotEmpty && sid.toLowerCase() != 'null') ? sid : null,
        watchScreenInteractive: decoded['watch_screen_interactive'] == true,
        patientId: patientId,
        patientHash: (pHash != null && pHash.isNotEmpty && pHash.toLowerCase() != 'null') ? pHash : null,
        reason: (reason != null && reason.isNotEmpty && reason.toLowerCase() != 'null') ? reason : null,
      );
    } catch (_) {
      return null;
    }
  }
}

/// S4-B / S4-C Watch <-> Phone Live Sensor Data Layer Coordinator.
///
/// Strictly scoped to Samsung Health Sensor SDK HR Continuous, IBI (diagnostic non-validated RMSSD),
/// and SpO2 On-Demand transport, wired into existing Backend Mode 2 / Workout / Recovery directives
/// and interactive workout confirmation notifications. Does NOT alter medical prompts, clinical
/// thresholds, Wellness algorithms, or Health Connect S2/S3.
class WearSensorSyncService extends ChangeNotifier {
  final AegisApiClient _apiClient;
  final VaultService _vaultService;
  final HealthDataProvider _healthDataProvider;
  final VitalsSyncQueue _syncQueue;
  final AuthSessionManager _authSessionManager;
  final VitalsMonitorService? _vitalsMonitorService;
  final WearTransportChannelClient _channelClient;
  final DateTime Function() _nowProvider;

  /// Controls whether fresh (`<= 180s`, `live`) Watch SDK measurements trigger live
  /// [VitalsMonitorService] monitoring (true in S4-C production runtime; false in S4-B transport-only tests).
  final bool enableLiveMedicalTriggers;

  /// Callback invoked when Android notification NO or Wear OS `RemoteActivityHelper`
  /// requests opening an existing ATHENA chat thread in Flutter.
  void Function(AthenaChatDeepLinkRequest request)? onOpenAthenaChatDeepLink;

  /// HR-03: Ephemeral UI-only Live BPM sample received directly Watch -> Phone
  /// while the Workout Monitoring screen is actively open.
  WatchLiveBpmSample? _latestLiveBpm;
  bool _workoutLiveBpmStreamActive = false;
  String? _workoutLiveBpmSessionId;
  Timer? _workoutLiveBpmPollTimer;
  Timer? _awaitingActivationPollTimer;
  int _awaitingActivationPollAttempts = 0;
  String? _awaitingActivationPollCycleId;
  bool _clearedUnauthenticatedRelayOnBoot = false;
  int _telemetryAvailableRevision = 0;

  bool _isDisposed = false;
  bool _isResolvingCycle = false;
  Future<int>? _inFlightDrainFuture;
  bool _drainRequestedAgain = false;
  bool _isWatchLiveConnected = false;
  bool _stoppedMonitoringForRevocation = false;
  String? _lastBoundSignature;
  String? _boundPatientHash;
  bool _suppressNextWorkoutCompletedDirectiveSync = false;
  String? _lastDirectiveSyncedScope;
  DateTime? _lastAppliedDirectiveGeneratedAtUtc;
  String? _lastWatchModel;
  String? _signingCertSha256;
  WearCommandAckSummary? _lastCommandAck;
  DateTime? _lastTelemetryReceivedUtc;
  int _ingestedRecordCount = 0;
  Map<String, dynamic>? _lastBackendDirective;
  AthenaChatDeepLinkRequest? _pendingDeepLink;
  bool _monitoringDegraded = false;
  bool _schedulerDegraded = false;
  String? _schedulerDegradationReason;
  Map<String, dynamic>? _queueDegradation;
  Map<String, dynamic>? _pipelineDiagnostics;
  int _pendingBackgroundUploadCount = 0;
  void Function(String? sessionId, DateTime completedAt)? _previousWorkoutCompletedCb;

  WearSensorSyncService({
    required AegisApiClient apiClient,
    required VaultService vaultService,
    required HealthDataProvider healthDataProvider,
    required VitalsSyncQueue syncQueue,
    required AuthSessionManager authSessionManager,
    VitalsMonitorService? vitalsMonitorService,
    WearTransportChannelClient? channelClient,
    DateTime Function()? nowProvider,
    this.enableLiveMedicalTriggers = false,
  })  : _apiClient = apiClient,
        _vaultService = vaultService,
        _healthDataProvider = healthDataProvider,
        _syncQueue = syncQueue,
        _authSessionManager = authSessionManager,
        _vitalsMonitorService = vitalsMonitorService,
        _channelClient = channelClient ?? MethodChannelWearTransportClient(),
        _nowProvider = nowProvider ?? (() => DateTime.now().toUtc()) {
    _channelClient.setIncomingEventHandler(_handleNativePushEvent);
    _authSessionManager.addListener(_onSessionOrQueueChanged);
    _syncQueue.addListener(_onSessionOrQueueChanged);
    if (enableLiveMedicalTriggers) {
      _syncQueue.onMonitoringDirectiveReceived = _onBatchMonitoringDirectiveReceived;
    }
    if (_vitalsMonitorService != null) {
      _vitalsMonitorService.onWorkoutConfirmationSubmitted =
          _onFlutterWorkoutConfirmationSubmitted;
      _previousWorkoutCompletedCb = _vitalsMonitorService.onWorkoutCompleted;
      _vitalsMonitorService.onWorkoutCompleted = (sessionId, completedAt) {
        _previousWorkoutCompletedCb?.call(sessionId, completedAt);
        if (_suppressNextWorkoutCompletedDirectiveSync) {
          _suppressNextWorkoutCompletedDirectiveSync = false;
          return;
        }
        unawaited(syncMonitoringDirectiveFromBackend());
      };
    }
    unawaited(initialize());
  }

  bool get isWatchLiveConnected => _isWatchLiveConnected;
  String? get lastWatchModel => _lastWatchModel;
  String? get signingCertSha256 => _signingCertSha256;
  WearCommandAckSummary? get lastCommandAck => _lastCommandAck;
  DateTime? get lastTelemetryReceivedUtc => _lastTelemetryReceivedUtc;
  int get ingestedRecordCount => _ingestedRecordCount;
  Map<String, dynamic>? get lastBackendDirective => _lastBackendDirective;
  AthenaChatDeepLinkRequest? get pendingDeepLink => _pendingDeepLink;
  bool get isMonitoringDegraded => _monitoringDegraded || _schedulerDegraded;
  bool get isSchedulerDegraded => _schedulerDegraded;
  String? get schedulerDegradationReason => _schedulerDegradationReason;
  Map<String, dynamic>? get queueDegradation => _queueDegradation;
  Map<String, dynamic>? get pipelineDiagnostics => _pipelineDiagnostics;
  int get pendingBackgroundUploadCount => _pendingBackgroundUploadCount;
  WatchLiveBpmSample? get latestLiveBpm => _latestLiveBpm;
  bool get isWorkoutLiveBpmStreamActive => _workoutLiveBpmStreamActive;
  int get telemetryAvailableRevision => _telemetryAvailableRevision;

  /// HR-03: Returns the current direct Watch -> Phone live BPM strictly when it is
  /// valid (`20..300`, `valid == true`), belongs to the active patient, the Watch is
  /// connected, and the measurement is fresh within [maxAge] (default 15s).
  /// Never falls back to baseline, stale history, or artificial values.
  WatchLiveBpmSample? getFreshLiveBpm({
    DateTime? nowUtc,
    Duration maxAge = const Duration(seconds: 15),
  }) {
    final sample = _latestLiveBpm;
    if (sample == null || !sample.valid) return null;
    if (!_isWatchLiveConnected) return null;
    final bpm = sample.bpm;
    if (bpm == null || bpm < 20 || bpm > 300) return null;
    final activePatientId = _authSessionManager.confirmedAttributionPatientId?.trim();
    if (activePatientId != null &&
        activePatientId.isNotEmpty &&
        sample.patientId != null &&
        sample.patientId!.isNotEmpty &&
        sample.patientId != activePatientId) {
      return null;
    }
    final measuredAt = sample.measuredAtUtc;
    if (measuredAt == null) return null;
    final now = (nowUtc ?? _nowProvider()).toUtc();
    final age = now.difference(measuredAt);
    if (age > maxAge || age < const Duration(seconds: -10)) {
      return null;
    }
    return sample;
  }

  /// HR-03: Prevents a premature `GET /monitoring/directive` inside `onWorkoutCompleted`
  /// when `WorkoutSessionModal` is about to dispatch `POST /mode2/workout-finish` first
  /// and sync the directive right after the POST completes.
  void suppressNextWorkoutCompletedDirectiveSync() {
    _suppressNextWorkoutCompletedDirectiveSync = true;
  }

  /// HR-03: Starts the ephemeral UI-only Watch -> Phone Live BPM stream strictly while
  /// the Workout Monitoring screen is visible in foreground. Does NOT start a second
  /// HR tracker, does NOT create a competing background scheduler, and does NOT upload
  /// duplicate records to Backend.
  void startWorkoutLiveBpmStream({
    String? sessionId,
    Duration pollInterval = const Duration(seconds: 3),
  }) {
    if (_isDisposed) return;
    _workoutLiveBpmSessionId = sessionId?.trim();
    if (_workoutLiveBpmStreamActive && _workoutLiveBpmPollTimer != null) {
      return;
    }
    _workoutLiveBpmStreamActive = true;
    unawaited(_dispatchLiveBpmPoll());
    _workoutLiveBpmPollTimer?.cancel();
    _workoutLiveBpmPollTimer = Timer.periodic(pollInterval, (_) {
      if (_isDisposed || !_workoutLiveBpmStreamActive) {
        _workoutLiveBpmPollTimer?.cancel();
        _workoutLiveBpmPollTimer = null;
        return;
      }
      unawaited(_dispatchLiveBpmPoll());
    });
    _safeNotify();
  }

  /// HR-03: Immediately stops the additional UI Live BPM stream when the user leaves
  /// or backgrounds the Workout Monitoring screen. Authoritative HR-02 / HR-02B
  /// background monitoring continues completely untouched.
  void stopWorkoutLiveBpmStream({
    bool clearSample = false,
    bool notify = true,
  }) {
    final wasActive = _workoutLiveBpmStreamActive || _workoutLiveBpmPollTimer != null;
    _workoutLiveBpmStreamActive = false;
    _workoutLiveBpmSessionId = null;
    _workoutLiveBpmPollTimer?.cancel();
    _workoutLiveBpmPollTimer = null;
    if (clearSample) {
      _latestLiveBpm = null;
    }
    if (wasActive && !_isDisposed) {
      unawaited(
        _channelClient
            .sendCommand(
              commandType: 'STOP_LIVE_BPM',
              ttlSeconds: 30,
            )
            .catchError((_) => const <String, dynamic>{'sent': false}),
      );
      if (notify) {
        _safeNotify();
      }
    }
  }

  Future<void> _dispatchLiveBpmPoll() async {
    if (_isDisposed || !_workoutLiveBpmStreamActive) return;
    try {
      await _channelClient.sendCommand(
        commandType: 'POLL_LIVE_BPM',
        ttlSeconds: 30,
      );
    } on MissingPluginException {
      // Non-Android / unit test environment
    } catch (_) {}
  }

  Future<void> initialize() async {
    if (_isDisposed) return;
    await syncPatientRelayBinding();
    await refreshTransportStatus();
    // HR-02A (HIGH-2): Load authoritative Backend monitoring directive (baseline, thresholds,
    // active Mode 2 / workout state) BEFORE draining incoming Watch records on cold start.
    if (enableLiveMedicalTriggers) {
      final pid = _authSessionManager.confirmedAttributionPatientId?.trim() ?? '';
      final cid = _syncQueue.activeCycleId?.trim() ?? '';
      if (pid.isNotEmpty && cid.isNotEmpty) {
        _lastDirectiveSyncedScope = '$pid|$cid';
      }
      await syncMonitoringDirectiveFromBackend();
      await checkPendingAthenaDeepLink();
    }
    await drainIncomingWatchBuffer();
  }

  /// HR-02A (MEDIUM-6): Called on Android warm app resume to recover any Wear batches
  /// that paused on HTTP 401/403 while Flutter was backgrounded, and drain newly confirmed UI updates.
  Future<void> onAppResumed() async {
    if (_isDisposed || !_authSessionManager.isAuthenticated) return;
    await refreshTransportStatus();
    if (_pendingBackgroundUploadCount > 0) {
      await _refreshRelayAuthAndRetryPending();
    }
    if (enableLiveMedicalTriggers) {
      await syncMonitoringDirectiveFromBackend();
      await checkPendingAthenaDeepLink();
    }
    await drainIncomingWatchBuffer();
  }

  Future<void> _refreshRelayAuthAndRetryPending() async {
    if (_isDisposed || !_authSessionManager.isAuthenticated) return;
    try {
      await _authSessionManager.getValidAccessToken();
    } catch (_) {}
    await syncPatientRelayBinding(force: true);
  }

  void _onSessionOrQueueChanged() {
    if (_isDisposed) return;
    unawaited(_syncBindingAndDirective());
  }

  Future<void> _syncBindingAndDirective() async {
    await syncPatientRelayBinding();
    if (!enableLiveMedicalTriggers) return;
    if (!_authSessionManager.isAuthenticated) {
      _lastDirectiveSyncedScope = null;
      _boundPatientHash = null;
      stopWorkoutLiveBpmStream(clearSample: true);
      return;
    }
    final patientId = _authSessionManager.confirmedAttributionPatientId?.trim() ?? '';
    var cycleId = _syncQueue.activeCycleId?.trim() ?? '';
    if (patientId.isEmpty) {
      _lastDirectiveSyncedScope = null;
      return;
    }
    if (cycleId.isEmpty) {
      _lastDirectiveSyncedScope = null;
      if (!_isResolvingCycle && !_syncQueue.isCycleResolutionBackedOff) {
        _isResolvingCycle = true;
        try {
          await _syncQueue.resolveActiveCycle();
        } catch (e) {
          debugPrint('[WearSensorSyncService] resolveActiveCycle error: $e');
        } finally {
          _isResolvingCycle = false;
        }
        if (_isDisposed) return;
        cycleId = _syncQueue.activeCycleId?.trim() ?? '';
        if (cycleId.isNotEmpty) {
          await syncPatientRelayBinding();
        }
      }
      if (cycleId.isEmpty) return;
    }
    final scope = '$patientId|$cycleId';
    if (scope == _lastDirectiveSyncedScope) {
      return;
    }
    _lastDirectiveSyncedScope = scope;
    _lastAppliedDirectiveGeneratedAtUtc = null;
    await syncMonitoringDirectiveFromBackend();
  }

  void _onFlutterWorkoutConfirmationSubmitted(String requestId, bool isWorkout) {
    final scenarioClient = _channelClient;
    if (scenarioClient is WearScenarioChannelClient) {
      unawaited(
        scenarioClient
            .notifyWorkoutConfirmationResolved(
              requestId: requestId,
              isWorkout: isWorkout,
            )
            .catchError((_) => false),
      );
    }
    unawaited(syncMonitoringDirectiveFromBackend());
  }

  bool get isMonitoringActivationPermitted =>
      _lastBackendDirective?['hr_observation_enabled'] == true;

  String? get activationGateStatus =>
      _lastBackendDirective?['activation_gate_status']?.toString().trim();

  void _cancelAwaitingActivationPoll() {
    _awaitingActivationPollTimer?.cancel();
    _awaitingActivationPollTimer = null;
    _awaitingActivationPollAttempts = 0;
    _awaitingActivationPollCycleId = null;
  }

  void _reconcileAwaitingActivationPoll(Map<String, dynamic> directive) {
    final bool hrEnabled = directive['hr_observation_enabled'] == true;
    final String gateStatus =
        directive['activation_gate_status']?.toString().trim() ?? '';
    final String dirCycleId = directive['cycle_id']?.toString().trim() ?? '';
    final bool shouldPoll = !hrEnabled &&
        enableLiveMedicalTriggers &&
        _authSessionManager.isAuthenticated &&
        dirCycleId.isNotEmpty &&
        (gateStatus == 'awaiting_athena_stage1' ||
            gateStatus == 'awaiting_athena_stage2');
    if (!shouldPoll) {
      _cancelAwaitingActivationPoll();
      return;
    }
    if (_awaitingActivationPollCycleId != dirCycleId) {
      _cancelAwaitingActivationPoll();
      _awaitingActivationPollCycleId = dirCycleId;
    }
    if (_awaitingActivationPollTimer?.isActive == true) {
      return;
    }
    if (_awaitingActivationPollAttempts >= 18) {
      return;
    }
    final int delaySec = _awaitingActivationPollAttempts < 6 ? 10 : 20;
    _awaitingActivationPollAttempts += 1;
    _awaitingActivationPollTimer = Timer(Duration(seconds: delaySec), () {
      _awaitingActivationPollTimer = null;
      if (_isDisposed || !_authSessionManager.isAuthenticated) {
        _cancelAwaitingActivationPoll();
        return;
      }
      final currentCycleId = _syncQueue.activeCycleId?.trim() ?? '';
      if (currentCycleId.isEmpty ||
          currentCycleId != _awaitingActivationPollCycleId) {
        _cancelAwaitingActivationPoll();
        return;
      }
      unawaited(syncMonitoringDirectiveFromBackend());
    });
  }

  void _onBatchMonitoringDirectiveReceived(Map<String, dynamic> directive) {
    if (_isDisposed || !enableLiveMedicalTriggers) return;
    _lastBackendDirective = directive;
    // HR-03A (G-16): Increment once when Flutter's VitalsSyncQueue uploads a batch directly
    // (native WearBackgroundUploadWorker batches increment strictly in onWatchTelemetryAvailable).
    _telemetryAvailableRevision += 1;
    final scenarioClient = _channelClient;
    if (scenarioClient is WearScenarioChannelClient) {
      unawaited(
        scenarioClient
            .applyBackendDirective(directiveJson: jsonEncode(directive))
            .catchError((_) => false),
      );
    }
    _applyDirectiveToFlutterMonitor(directive);
    _reconcileAwaitingActivationPoll(directive);
    _safeNotify();
  }

  /// Queries Backend's authoritative `GET /api/v1/vitals/monitoring/directive` and forwards it
  /// to native [PhoneScenarioCoordinator] (Watch cadence + SpO2 + Android/Wear notifications)
  /// while synchronizing Flutter's [VitalsMonitorService] when a pending workout check exists.
  Future<Map<String, dynamic>?> syncMonitoringDirectiveFromBackend() async {
    if (_isDisposed || !_authSessionManager.isAuthenticated) return null;
    final cycleId = _syncQueue.activeCycleId?.trim();
    if (cycleId == null || cycleId.isEmpty) return null;
    try {
      final directive =
          await _apiClient.getWatchMonitoringDirective(cycleId: cycleId);
      if (directive == null || _isDisposed) return null;
      _lastBackendDirective = directive;

      final scenarioClient = _channelClient;
      if (scenarioClient is WearScenarioChannelClient) {
        try {
          await scenarioClient.applyBackendDirective(
            directiveJson: jsonEncode(directive),
          );
        } on MissingPluginException {
          // Non-Android / unit-test environment
        }
      }

      _applyDirectiveToFlutterMonitor(directive);
      _reconcileAwaitingActivationPoll(directive);
      _safeNotify();
      return directive;
    } catch (e) {
      debugPrint('[WearSensorSyncService] syncMonitoringDirectiveFromBackend error: $e');
      return null;
    }
  }

  void _applyDirectiveToFlutterMonitor(Map<String, dynamic> directive) {
    final monitor = _vitalsMonitorService;
    if (monitor == null) return;

    // Fence against directives from another patient/cycle or out-of-order stale directives.
    final activePatientId = _authSessionManager.confirmedAttributionPatientId?.trim();
    final activeCycleId = _syncQueue.activeCycleId?.trim();
    final dirCycleId = directive['cycle_id']?.toString().trim() ?? '';
    if (activeCycleId != null &&
        activeCycleId.isNotEmpty &&
        dirCycleId.isNotEmpty &&
        dirCycleId != activeCycleId) {
      return;
    }
    final generatedAtUtc = DateTime.tryParse(
      directive['generated_at_utc']?.toString().trim() ?? '',
    )?.toUtc();
    if (generatedAtUtc != null &&
        _lastAppliedDirectiveGeneratedAtUtc != null &&
        generatedAtUtc.isBefore(_lastAppliedDirectiveGeneratedAtUtc!)) {
      return;
    }
    if (generatedAtUtc != null) {
      _lastAppliedDirectiveGeneratedAtUtc = generatedAtUtc;
    }

    final bool hrObservationEnabled = directive['hr_observation_enabled'] == true;
    final mode = directive['mode']?.toString().trim().toLowerCase() ?? '';
    final activeEpisodeId = directive['active_episode_id']?.toString().trim() ?? '';
    final activeSessionId = directive['active_session_id']?.toString().trim();
    final activeEmergencyChatId =
        directive['active_emergency_chat_id']?.toString().trim();
    final emergencyTrigger = directive['emergency_trigger'] == true;
    final completionReason =
        directive['workout_completion_reason']?.toString().trim();
    final completedAtUtc = DateTime.tryParse(
      directive['workout_completed_at_utc']?.toString().trim() ?? '',
    )?.toUtc();

    // HR-02: Synchronize authoritative server baseline strictly from Backend monitoring directive
    final obsThresholds = directive['observation_thresholds'];
    if (obsThresholds is Map) {
      final int? refBaseline =
          (obsThresholds['reference_baseline_bpm'] as num?)?.toInt() ??
              (directive['authoritative_baseline_bpm'] as num?)?.toInt();
      final String refSource =
          obsThresholds['reference_baseline_source']?.toString().trim().isNotEmpty == true
              ? obsThresholds['reference_baseline_source'].toString().trim()
              : (directive['authoritative_baseline_source']?.toString().trim() ?? 'unavailable');
      final bool authAvail = obsThresholds['authoritative_parameters_available'] == true ||
          directive['authoritative_parameters_available'] == true;
      monitor.syncAuthoritativeMonitoringParameters(
        referenceBaselineBpm: refBaseline,
        referenceBaselineSource: refSource,
        authoritativeParametersAvailable: authAvail,
      );
    }

    // HR-02A: Reflect explicit monitoring degradation / data-gap status from Backend
    if (directive['monitoring_degraded'] == true) {
      _monitoringDegraded = true;
      final gap = directive['data_gap_summary'];
      if (gap is Map) {
        _queueDegradation = gap.map((k, v) => MapEntry(k.toString(), v));
      }
    }

    // HR-03A (G-09): When Backend disables active monitoring (`hr_observation_enabled == false`),
    // stop any live BPM stream and clear stale local workout/recovery/confirmation UI immediately.
    if (!hrObservationEnabled) {
      stopWorkoutLiveBpmStream(clearSample: true);
      monitor.resetForMonitoringDisabled();
      return;
    }

    final wc = directive['workout_confirmation'];
    String wcStatus = '';
    if (wc is Map) {
      final map = wc.map((k, v) => MapEntry(k.toString(), v));
      final reqId = map['request_id']?.toString().trim() ?? '';
      final epId = map['episode_id']?.toString().trim() ?? '';
      wcStatus = map['status']?.toString().trim().toLowerCase() ?? '';
      if (wcStatus == 'pending' && reqId.isNotEmpty && epId.isNotEmpty) {
        final triggerPulse = (map['trigger_pulse'] as num?)?.toInt() ?? 0;
        final baselinePulse = (map['baseline_pulse'] as num?)?.toInt() ?? 70;
        final measuredAt = DateTime.tryParse(
                  map['measured_at_utc']?.toString() ?? '',
                )?.toUtc() ??
            _nowProvider().toUtc();
        monitor.syncFromServerWorkoutConfirmationDirective(
          requestId: reqId,
          episodeId: epId,
          triggerPulse: triggerPulse,
          baselinePulse: baselinePulse,
          measuredAtUtc: measuredAt,
        );
      } else if ((wcStatus == 'answered' || wcStatus == 'expired') &&
          reqId.isNotEmpty) {
        if (wcStatus == 'expired') {
          monitor.dismissWorkoutConfirmationIfMatches(reqId);
        } else if (monitor.isAwaitingWorkoutConfirmation) {
          monitor.applyExternalWorkoutResolution(
            requestId: reqId,
            isWorkout: map['answered_is_workout'] == true,
            episodeId: epId.isNotEmpty ? epId : null,
            sessionId: map['session_id']?.toString(),
            emergencyChatId: map['emergency_chat_id']?.toString() ?? activeEmergencyChatId,
            emergencyTrigger: emergencyTrigger,
          );
        }
      }
    } else if (monitor.isAwaitingWorkoutConfirmation) {
      // Step 2 & Part 2: Backend no longer has an active workout confirmation (e.g. confirmed YES
      // on Watch/Android notification, normalized, or closed) -> clear stale Flutter modal state.
      if (mode == 'workout') {
        monitor.applyExternalWorkoutResolution(
          requestId: monitor.activeWorkoutConfirmationRequestId ?? '',
          isWorkout: true,
          sessionId: activeSessionId,
        );
      } else {
        monitor.dismissWorkoutConfirmationIfMatches('');
      }
    }

    // HR-03: Cold-start / app-relaunch recovery when Backend is ALREADY in `mode == 'workout'`
    // (e.g., patient confirmed YES via Watch or Android notification while Flutter was terminated).
    // Restores AlertState.workoutActive + canonical session_id so WorkoutSessionModal opens cleanly,
    // starts POLL_LIVE_BPM, and displays FINISH WORKOUT + authoritative full-session chart.
    if (mode == 'workout' &&
        activeSessionId != null &&
        activeSessionId.isNotEmpty &&
        monitor.currentState != AlertState.workoutActive &&
        !monitor.isAwaitingWorkoutConfirmation &&
        monitor.currentState != AlertState.inChatWithAthena) {
      final bool justFinishedLocally =
          (monitor.currentState == AlertState.postWorkoutRecovery &&
              monitor.currentSessionId == activeSessionId) ||
          _syncQueue.pendingWorkoutFinishes.any(
            (item) => item.sessionId == activeSessionId,
          );
      if (!justFinishedLocally) {
        monitor.applyExternalWorkoutResolution(
          requestId: '',
          isWorkout: true,
          episodeId: activeEpisodeId.isNotEmpty ? activeEpisodeId : null,
          sessionId: activeSessionId,
        );
      }
    }

    // Reconcile active WorkoutSession against authoritative Backend monitoring directive:
    // - workoutActive -> mode2 (critical medical escalation during workout)
    // - workoutActive -> recovery / normal (3h server timeout or server-confirmed completion)
    if (monitor.currentState == AlertState.workoutActive) {
      if (mode == 'mode2' &&
          wcStatus != 'pending' &&
          activeEpisodeId.isNotEmpty) {
        monitor.applyServerMode2EscalationDuringWorkout(
          episodeId: activeEpisodeId,
          emergencyChatId: activeEmergencyChatId,
          emergencyTrigger: emergencyTrigger,
          escalatedAtUtc: generatedAtUtc ?? _nowProvider().toUtc(),
          expectedCycleId: dirCycleId.isNotEmpty ? dirCycleId : activeCycleId,
          expectedPatientId: activePatientId,
        );
      } else if (mode == 'recovery' || mode == 'normal') {
        monitor.applyServerWorkoutAutoFinish(
          targetMode: mode,
          completionReason: (completionReason != null && completionReason.isNotEmpty)
              ? completionReason
              : 'timeout',
          completedAtUtc: completedAtUtc,
          directiveGeneratedAtUtc: generatedAtUtc,
          serverSessionId: activeSessionId,
          expectedCycleId: dirCycleId.isNotEmpty ? dirCycleId : activeCycleId,
          expectedPatientId: activePatientId,
        );
      }
    }
  }

  Future<void> checkPendingAthenaDeepLink() async {
    final scenarioClient = _channelClient;
    if (scenarioClient is! WearScenarioChannelClient) return;
    try {
      final raw = await scenarioClient.consumePendingAthenaDeepLink();
      final parsed = AthenaChatDeepLinkRequest.tryParseJson(raw);
      if (parsed != null) {
        _dispatchDeepLink(parsed);
      }
    } on MissingPluginException {
      // Ignore outside Android
    } catch (e) {
      debugPrint('[WearSensorSyncService] checkPendingAthenaDeepLink error: $e');
    }
  }

  void _dispatchDeepLink(AthenaChatDeepLinkRequest req) {
    final cb = onOpenAthenaChatDeepLink;
    if (cb != null) {
      _pendingDeepLink = null;
      cb(req);
    } else {
      _pendingDeepLink = req;
      _safeNotify();
    }
  }

  AthenaChatDeepLinkRequest? takePendingDeepLink() {
    final p = _pendingDeepLink;
    _pendingDeepLink = null;
    return p;
  }

  Future<void> _handleNativePushEvent(
    String method,
    Map<String, dynamic> args,
  ) async {
    if (_isDisposed) return;
    switch (method) {
      case 'onWatchTelemetryAvailable':
        _telemetryAvailableRevision += 1;
        await drainIncomingWatchBuffer();
        _safeNotify();
        break;
      case 'onWatchLiveBpm':
        // HR-03: Fail-closed patient isolation, stream-active gating, and session matching.
        // Drop any in-flight live BPM packet when logged out, unbound, stream stopped, or mismatched.
        final activePatientId = _authSessionManager.confirmedAttributionPatientId?.trim() ?? '';
        if (!_authSessionManager.isAuthenticated ||
            activePatientId.isEmpty ||
            !_workoutLiveBpmStreamActive) {
          break;
        }
        final argPatientId = args['boundPatientId']?.toString().trim() ?? '';
        if (argPatientId.isNotEmpty && argPatientId != activePatientId) {
          break;
        }
        final argBoundHash = args['boundPatientHash']?.toString().trim() ?? '';
        final rawLive = args['liveBpmJson']?.toString();
        if (rawLive != null && rawLive.isNotEmpty) {
          final parsed = WatchLiveBpmSample.tryParseJson(
            rawLive,
            receivedAtUtc: _nowProvider().toUtc(),
            patientId: activePatientId,
          );
          final payloadHash = parsed?.patientHash?.trim() ?? '';
          if (parsed == null || payloadHash.isEmpty) {
            break;
          }
          if (argBoundHash.isNotEmpty && payloadHash != argBoundHash) {
            break;
          }
          if (_boundPatientHash != null &&
              _boundPatientHash!.isNotEmpty &&
              payloadHash != _boundPatientHash) {
            break;
          }
          final expectedSessionId = _workoutLiveBpmSessionId?.trim() ?? '';
          final packetSessionId = parsed.activeSessionId?.trim() ?? '';
          if (expectedSessionId.isNotEmpty &&
              packetSessionId.isNotEmpty &&
              packetSessionId != expectedSessionId) {
            break;
          }
          _latestLiveBpm = parsed;
          if (!_isWatchLiveConnected) {
            _isWatchLiveConnected = true;
          }
          _safeNotify();
        }
        break;
      case 'onBackendMonitoringDirective':
        final rawBackendDir = args['directiveJson']?.toString();
        if (rawBackendDir != null && rawBackendDir.isNotEmpty) {
          try {
            final decoded = jsonDecode(rawBackendDir);
            if (decoded is Map) {
              final map = decoded.map((k, v) => MapEntry(k.toString(), v));
              _lastBackendDirective = map;
              // HR-03A (G-16): Do NOT increment `_telemetryAvailableRevision` here —
              // WearBackgroundUploadWorker already emits `onWatchTelemetryAvailable` right after,
              // so incrementing in both caused duplicate `GET /vitals/workout/session/{id}/telemetry`.
              _applyDirectiveToFlutterMonitor(map);
              _reconcileAwaitingActivationPoll(map);
              _safeNotify();
            }
          } catch (_) {}
        }
        break;
      case 'onRelayAuthRefreshNeeded':
        await _refreshRelayAuthAndRetryPending();
        break;
      case 'onWatchCommandAck':
        final rawAck = args['ackJson']?.toString();
        if (rawAck != null && rawAck.isNotEmpty) {
          final parsed = WearCommandAckSummary.tryParseJson(rawAck);
          if (parsed != null) {
            _lastCommandAck = parsed;
            _safeNotify();
          }
        }
        break;
      case 'onWatchConnectionChanged':
        await refreshTransportStatus();
        break;
      case 'onWorkoutConfirmationDirective':
        final rawDir = args['directiveJson']?.toString();
        if (rawDir != null && rawDir.isNotEmpty) {
          try {
            final decoded = jsonDecode(rawDir);
            if (decoded is Map) {
              final m = decoded.map((k, v) => MapEntry(k.toString(), v));
              final reqId = m['request_id']?.toString().trim() ?? '';
              final epId = m['episode_id']?.toString().trim() ?? '';
              final pulse = (m['trigger_pulse'] as num?)?.toInt() ?? 0;
              final base = (m['baseline_pulse'] as num?)?.toInt() ?? 70;
              final measMs = (m['measured_at_utc_ms'] as num?)?.toInt();
              final measAt = (measMs != null && measMs > 0)
                  ? DateTime.fromMillisecondsSinceEpoch(measMs, isUtc: true)
                  : _nowProvider().toUtc();
              if (reqId.isNotEmpty && epId.isNotEmpty) {
                _vitalsMonitorService?.syncFromServerWorkoutConfirmationDirective(
                  requestId: reqId,
                  episodeId: epId,
                  triggerPulse: pulse,
                  baselinePulse: base,
                  measuredAtUtc: measAt,
                );
              }
            }
          } catch (_) {}
        }
        break;
      case 'onWorkoutConfirmationResolved':
        final rawRes = args['resolvedJson']?.toString();
        if (rawRes != null && rawRes.isNotEmpty) {
          try {
            final decoded = jsonDecode(rawRes);
            if (decoded is Map) {
              final m = decoded.map((k, v) => MapEntry(k.toString(), v));
              final reqId = m['request_id']?.toString().trim() ?? '';
              final isWorkout = m['is_workout'] == true;
              _vitalsMonitorService?.applyExternalWorkoutResolution(
                requestId: reqId,
                isWorkout: isWorkout,
                episodeId: m['episode_id']?.toString(),
                sessionId: m['session_id']?.toString(),
                lastAthenaReply: m['last_athena_reply']?.toString(),
                emergencyTrigger: m['emergency_trigger'] == true,
                emergencyChatId: m['emergency_chat_id']?.toString(),
              );
            }
          } catch (_) {}
        }
        break;
      case 'onWorkoutConfirmationDismissed':
        final reqId = args['requestId']?.toString().trim() ?? '';
        if (reqId.isNotEmpty) {
          _vitalsMonitorService?.dismissWorkoutConfirmationIfMatches(reqId);
        }
        break;
      case 'onOpenAthenaChatDeepLink':
        final parsed = AthenaChatDeepLinkRequest.tryParseJson(
          args['deepLinkJson']?.toString(),
        );
        if (parsed != null) {
          _dispatchDeepLink(parsed);
        }
        break;
      default:
        break;
    }
  }

  /// Synchronizes encrypted Phone-side relay binding (`patientId`, `apiBaseUrl`, `accessToken`, `cycleId`)
  /// so `AegisWearableListenerService` + `WearBackgroundUploadWorker` can upload Watch batches
  /// securely even when BOTH screens are off and Flutter is closed.
  Future<void> syncPatientRelayBinding({bool force = false}) async {
    if (_isDisposed) return;
    // HR-03A (CRITICAL-1): NEVER treat uninitialized AuthSessionManager as logged out during
    // cold start! `WearSensorSyncService` is `lazy: false` in MultiProvider and initializes
    // before `RootGateScreen` runs `auth.initialize()`. Calling `clearPatientRelay()` prior to
    // auth initialization would wipe Phone/Watch SQLite queues and kill active Watch monitoring
    // on every launch of an already-logged-in user.
    if (!_authSessionManager.isInitialized) {
      return;
    }
    final patientId = _authSessionManager.confirmedAttributionPatientId;
    final session = _authSessionManager.currentSession;
    final accessToken = session?.accessToken.trim() ?? '';
    final cycleId = _syncQueue.activeCycleId?.trim() ?? '';

    final authStatus = _authSessionManager.status;
    final effectivePatientId = (patientId != null && patientId.isNotEmpty)
        ? patientId
        : _authSessionManager.lastKnownPatientId;
    // TECH-01A (A-5): Preserve Watch SQLite queue, native refresh state, and Watch binding during
    // temporary auth degradation (rateLimited / indeterminate reauthRequired) for the SAME patient!
    // Clear native relay ONLY on explicit logout / unauthenticated / confirmed revoked / missing patient.
    final bool isTemporaryAuthDegradation =
        authStatus == AuthSessionStatus.rateLimited ||
        (authStatus == AuthSessionStatus.expired && _authSessionManager.isRefreshIndeterminate);
    if (isTemporaryAuthDegradation &&
        effectivePatientId != null &&
        effectivePatientId.isNotEmpty) {
      return;
    }

    // TECH-01A (R-A6a + repeated 401): On expired authorization for a known patient
    // (whether confirmed server revocation or persistent protected-endpoint 401 after refresh),
    // stop active monitoring and local polling WITHOUT calling `clearPatientRelay()` (so we do
    // NOT destroy isolated unuploaded Watch/Phone telemetry, send unjustified RESET_PATIENT_BINDING,
    // or wipe NativeAuthCoordinator protection). Explicit logout sets `unauthenticated`.
    final bool isExpiredAuthPreserveRelay =
        authStatus == AuthSessionStatus.expired &&
        (_authSessionManager.isSessionRevoked ||
            (effectivePatientId != null && effectivePatientId.isNotEmpty));
    if (isExpiredAuthPreserveRelay) {
      _boundPatientHash = null;
      _lastBoundSignature = null;
      _cancelAwaitingActivationPoll();
      stopWorkoutLiveBpmStream(clearSample: true);
      if (!_stoppedMonitoringForRevocation) {
        _stoppedMonitoringForRevocation = true;
        try {
          await _channelClient.sendCommand(
            commandType: 'STOP_HR_MONITORING',
            ttlSeconds: 600,
          );
        } catch (_) {}
      }
      return;
    }

    if (!_authSessionManager.isAuthenticated ||
        patientId == null ||
        patientId.isEmpty ||
        accessToken.isEmpty) {
      _boundPatientHash = null;
      _stoppedMonitoringForRevocation = false;
      _cancelAwaitingActivationPoll();
      stopWorkoutLiveBpmStream(clearSample: true);
      // HR-03A (G-13): Also clear any stale native relay on cold start when logged out/expired.
      if (_lastBoundSignature != null || !_clearedUnauthenticatedRelayOnBoot) {
        _lastBoundSignature = null;
        _clearedUnauthenticatedRelayOnBoot = true;
        try {
          await _channelClient.clearPatientRelay();
        } catch (_) {}
      }
      return;
    }
    _clearedUnauthenticatedRelayOnBoot = false;
    _stoppedMonitoringForRevocation = false;

    final sig = '$patientId|${_apiClient.baseUrl}|$cycleId|${accessToken.hashCode}';
    if (!force && sig == _lastBoundSignature) return;
    _lastBoundSignature = sig;

    try {
      final res = await _channelClient.bindPatientRelay(
        patientId: patientId,
        apiBaseUrl: _apiClient.baseUrl,
        accessToken: accessToken,
        cycleId: cycleId,
      );
      final returnedHash = res['patientHash']?.toString().trim();
      if (returnedHash != null && returnedHash.isNotEmpty) {
        _boundPatientHash = returnedHash;
      }
    } on MissingPluginException {
      // Non-Android / unit test environment without native channel
    } catch (e) {
      debugPrint('[WearSensorSyncService] bindPatientRelay error: $e');
    }
  }

  Future<void> resetForPatientSwitch() async {
    _cancelAwaitingActivationPoll();
    stopWorkoutLiveBpmStream(clearSample: true);
    _lastBoundSignature = null;
    _boundPatientHash = null;
    _suppressNextWorkoutCompletedDirectiveSync = false;
    _lastDirectiveSyncedScope = null;
    _lastAppliedDirectiveGeneratedAtUtc = null;
    _lastBackendDirective = null;
    _pendingDeepLink = null;
    _lastCommandAck = null;
    _lastTelemetryReceivedUtc = null;
    _ingestedRecordCount = 0;
    _monitoringDegraded = false;
    _schedulerDegraded = false;
    _schedulerDegradationReason = null;
    _queueDegradation = null;
    _pipelineDiagnostics = null;
    _pendingBackgroundUploadCount = 0;

    // TECH-01A (R-A6a #2 + repeated 401): On expired authorization for a known patient
    // (confirmed server revocation OR persistent protected-endpoint 401 after refresh),
    // do NOT call clearPatientRelay() (which wipes isolated unuploaded Watch/Phone telemetry,
    // sends unjustified RESET_PATIENT_BINDING, and erases NativeAuthCoordinator state).
    // Stop Watch monitoring while preserving queued telemetry; explicit logout (`unauthenticated`)
    // still clears relay cleanly.
    final lastPatient = _authSessionManager.lastKnownPatientId?.trim();
    final bool isExpiredAuthPreserveRelay =
        _authSessionManager.status == AuthSessionStatus.expired &&
        (_authSessionManager.isSessionRevoked ||
            (lastPatient != null && lastPatient.isNotEmpty));
    if (isExpiredAuthPreserveRelay) {
      if (!_stoppedMonitoringForRevocation) {
        _stoppedMonitoringForRevocation = true;
        try {
          await _channelClient.sendCommand(
            commandType: 'STOP_HR_MONITORING',
            ttlSeconds: 600,
          );
        } catch (_) {}
      }
      _safeNotify();
      return;
    }

    _stoppedMonitoringForRevocation = false;
    try {
      await _channelClient.clearPatientRelay();
    } catch (_) {}
    _safeNotify();
  }

  Future<Map<String, dynamic>> refreshTransportStatus() async {
    try {
      final status = await _channelClient.getTransportStatus();
      _isWatchLiveConnected = status['watchLiveConnected'] == true;
      _signingCertSha256 = status['signingCertSha256']?.toString();
      final model = status['lastWatchModel']?.toString();
      if (model != null && model.isNotEmpty) {
        _lastWatchModel = model;
      }
      final lastMs = (status['lastTelemetryReceivedUtcMs'] as num?)?.toInt();
      if (lastMs != null && lastMs > 0) {
        _lastTelemetryReceivedUtc =
            DateTime.fromMillisecondsSinceEpoch(lastMs, isUtc: true);
      }
      _pendingBackgroundUploadCount =
          (status['pendingBackgroundUploadCount'] as num?)?.toInt() ?? 0;
      if (status['monitoringDegraded'] == true) {
        _monitoringDegraded = true;
      }
      _schedulerDegraded = status['schedulerDegraded'] == true;
      final schedReason = status['schedulerDegradationReason']?.toString().trim();
      _schedulerDegradationReason =
          (schedReason != null && schedReason.isNotEmpty) ? schedReason : null;
      final rawDeg = status['queueDegradationJson']?.toString();
      if (rawDeg != null && rawDeg.isNotEmpty) {
        try {
          final parsed = jsonDecode(rawDeg);
          if (parsed is Map) {
            _queueDegradation = parsed.map((k, v) => MapEntry(k.toString(), v));
            if (_queueDegradation!['monitoring_degraded'] == true) {
              _monitoringDegraded = true;
            }
          }
        } catch (_) {}
      }
      final rawDiag = status['pipelineDiagnosticsJson']?.toString();
      if (rawDiag != null && rawDiag.isNotEmpty) {
        try {
          final parsed = jsonDecode(rawDiag);
          if (parsed is Map) {
            _pipelineDiagnostics = parsed.map((k, v) => MapEntry(k.toString(), v));
          }
        } catch (_) {}
      }

      // Update HealthDataProvider watch pill honestly ONLY when Watch8 companion node is live.
      if (_isWatchLiveConnected) {
        final prev = _healthDataProvider.watchConnectionState;
        final nodes = status['capableWatchNodes'] as List? ?? const [];
        final watchName = nodes.isNotEmpty && nodes.first is Map
            ? (nodes.first as Map)['displayName']?.toString()
            : _lastWatchModel;
        _healthDataProvider.updateWatchConnectionState(
          prev.copyWith(
            status: WatchConnectionStatus.watchLiveConnected,
            sourceName: 'Samsung Health Sensor SDK',
            deviceName: watchName ?? prev.deviceName,
            lastSyncAtUtc: _lastTelemetryReceivedUtc ?? prev.lastSyncAtUtc,
          ),
        );
      } else if (_healthDataProvider.watchConnectionState.status ==
          WatchConnectionStatus.watchLiveConnected) {
        final prev = _healthDataProvider.watchConnectionState;
        final fallbackStatus =
            (prev.hasHeartRatePermission || prev.hasSpo2Permission)
                ? WatchConnectionStatus.healthConnectLinked
                : WatchConnectionStatus.disconnected;
        _healthDataProvider.updateWatchConnectionState(
          prev.copyWith(status: fallbackStatus),
        );
      }
      _safeNotify();
      return status;
    } on MissingPluginException {
      return const <String, dynamic>{'available': false};
    } catch (e) {
      debugPrint('[WearSensorSyncService] refreshTransportStatus error: $e');
      return <String, dynamic>{'available': false, 'error': '$e'};
    }
  }

  Future<Map<String, dynamic>> startHeartRateMonitoring({
    int cadenceSeconds = 300,
  }) async {
    // HR-03A §3: Direct START_HR_MONITORING is disabled; synchronize with authoritative Backend directive instead.
    if (!isMonitoringActivationPermitted) {
      return const <String, dynamic>{
        'sent': false,
        'rejected': 'awaiting_backend_monitoring_gate',
      };
    }
    final directive = await syncMonitoringDirectiveFromBackend();
    return <String, dynamic>{
      'sent': directive?['hr_observation_enabled'] == true,
      'mode': directive?['mode'] ?? 'normal',
    };
  }

  Future<Map<String, dynamic>> stopHeartRateMonitoring() =>
      _sendCommandSafe('STOP_HR_MONITORING');

  Future<Map<String, dynamic>> flushHeartRate() =>
      _sendCommandSafe('FLUSH_HR');

  Future<Map<String, dynamic>> requestSpO2Measurement({
    int ttlSeconds = 120,
  }) =>
      _sendCommandSafe('MEASURE_SPO2', ttlSeconds: ttlSeconds);

  Future<Map<String, dynamic>> cancelSpO2Measurement() =>
      _sendCommandSafe('CANCEL_SPO2');

  Future<Map<String, dynamic>> pingWatchStatus() =>
      _sendCommandSafe('PING_STATUS');

  Future<Map<String, dynamic>> _sendCommandSafe(
    String commandType, {
    int cadenceSeconds = 300,
    int ttlSeconds = 300,
  }) async {
    await syncPatientRelayBinding();
    try {
      return await _channelClient.sendCommand(
        commandType: commandType,
        cadenceSeconds: cadenceSeconds,
        ttlSeconds: ttlSeconds,
      );
    } on MissingPluginException {
      return <String, dynamic>{'sent': false, 'error': 'channel_unavailable'};
    } catch (e) {
      return <String, dynamic>{'sent': false, 'error': '$e'};
    }
  }

  /// Drains Watch sensor records from the encrypted native relay buffer into
  /// [HealthDataProvider] & [VitalsSyncQueue], preserving original UTC timestamps,
  /// sensor quality, provenance, and `live` vs `sync_backfill` delivery mode.
  Future<int> drainIncomingWatchBuffer() async {
    if (_isDisposed) return 0;
    final inFlight = _inFlightDrainFuture;
    if (inFlight != null) {
      _drainRequestedAgain = true;
      return await inFlight;
    }
    final completer = Completer<int>();
    _inFlightDrainFuture = completer.future;
    int totalIngested = 0;
    try {
      do {
        _drainRequestedAgain = false;
        totalIngested += await _drainIncomingWatchBufferOnce();
      } while (_drainRequestedAgain && !_isDisposed);
      completer.complete(totalIngested);
      return totalIngested;
    } catch (e, st) {
      completer.completeError(e, st);
      rethrow;
    } finally {
      _inFlightDrainFuture = null;
    }
  }

  Future<int> _drainIncomingWatchBufferOnce() async {
    if (_isDisposed) return 0;
    final patientId = _authSessionManager.confirmedAttributionPatientId;
    if (patientId == null || patientId.isEmpty) return 0;
    if (!_vaultService.isPatientVaultReady) return 0;

    int ingested = 0;
    try {
      final drained =
          await _channelClient.drainReceivedBuffer(patientId: patientId);
      final snapshotSeq = (drained['snapshotSeq'] as num?)?.toInt() ?? 0;
      final rawRecords = drained['records'] as List? ?? const [];
      if (rawRecords.isEmpty) return 0;

      // S4-C Live Data Safety: sort batched Watch records strictly in chronological
      // original `measured_at_utc_ms ASC` order before feeding live monitoring!
      final sortedMaps = <Map<String, dynamic>>[];
      for (final raw in rawRecords) {
        if (raw is Map) {
          sortedMaps.add(raw.map((k, v) => MapEntry(k.toString(), v)));
        }
      }
      sortedMaps.sort((a, b) {
        final ams = (a['measured_at_utc_ms'] as num?)?.toInt() ?? 0;
        final bms = (b['measured_at_utc_ms'] as num?)?.toInt() ?? 0;
        return ams.compareTo(bms);
      });

      final nowUtc = _nowProvider().toUtc();
      bool allIngested = true;

      // HR-02 §6 (MED-2): Evaluate packet-level tail freshness strictly over `scheduled_batch`
      // records so co-mingled old reconnect `delayed_batch` records never inflate the span and
      // falsely demote a fresh 300s routine packet to `sync_backfill`.
      int newestMeasMs = 0;
      int oldestMeasMs = 0;
      for (final r in sortedMaps) {
        final rDm = r['delivery_mode']?.toString() ?? 'delayed_batch';
        final bDm = r['batch_delivery_mode']?.toString() ?? rDm;
        if (rDm != 'scheduled_batch' && bDm != 'scheduled_batch') continue;
        final ms = (r['measured_at_utc_ms'] as num?)?.toInt() ?? 0;
        if (ms <= 0) continue;
        if (oldestMeasMs == 0 || ms < oldestMeasMs) oldestMeasMs = ms;
        if (ms > newestMeasMs) newestMeasMs = ms;
      }
      final int tailAgeSec = newestMeasMs > 0
          ? nowUtc
              .difference(DateTime.fromMillisecondsSinceEpoch(newestMeasMs, isUtc: true))
              .inSeconds
          : 999999;
      final int spanSec =
          (newestMeasMs > 0 && oldestMeasMs > 0) ? ((newestMeasMs - oldestMeasMs) ~/ 1000) : 999999;
      final bool isFreshScheduledChunk =
          newestMeasMs > 0 && tailAgeSec >= -60 && tailAgeSec <= 600 && spanSec >= 0 && spanSec <= 900;

      // HR-02A Single Owner: partition records into:
      //  1) ALREADY confirmed on Backend by native WearBackgroundUploadWorker (`uploaded_in_bg == true`)
      //     -> NEVER re-enqueued into Flutter VitalsSyncQueue (zero double upload, zero O(N) Prefs rewrite)
      //  2) Unsynced fallback records (legacy/non-Android/test channels) -> ONE atomic enqueueBatch()
      final alreadyUploadedActive = <HealthMeasurement>[];
      final alreadyUploadedBackfill = <HealthMeasurement>[];
      final unsyncedActive = <HealthMeasurement>[];
      final unsyncedBackfill = <HealthMeasurement>[];
      DateTime? latestIngestedAtUtc;

      for (final rec in sortedMaps) {
        final recordId = rec['record_id']?.toString().trim() ?? '';
        final measMs = (rec['measured_at_utc_ms'] as num?)?.toInt() ?? 0;
        if (recordId.isEmpty || measMs <= 0) continue;

        final measuredAtUtc =
            DateTime.fromMillisecondsSinceEpoch(measMs, isUtc: true);
        final recvMs = (rec['received_at_utc_ms'] as num?)?.toInt();
        final ingestedAtUtc = (recvMs != null && recvMs > 0)
            ? DateTime.fromMillisecondsSinceEpoch(recvMs, isUtc: true)
            : nowUtc;

        final metricType = rec['metric_type']?.toString() ?? 'heart_rate';
        final rawPulse = (rec['pulse_bpm'] as num?)?.toInt();
        final rawSpo2 = (rec['spo2_percent'] as num?)?.toInt();
        // HR-02: Enforce technical bounds (pulse 20..300, spo2 50..100) BEFORE queueing/monitoring
        final pulse = (metricType == 'spo2' || rawPulse == null || rawPulse < 20 || rawPulse > 300)
            ? null
            : rawPulse;
        final spo2 = (rawSpo2 == null || rawSpo2 < 50 || rawSpo2 > 100) ? null : rawSpo2;
        if (pulse == null && spo2 == null) continue;
        final rawDeliveryMode = rec['delivery_mode']?.toString() ?? 'delayed_batch';
        final batchDeliveryMode =
            rec['batch_delivery_mode']?.toString() ?? rawDeliveryMode;
        final ageSec = nowUtc.difference(measuredAtUtc).inSeconds;
        final isFreshScheduled =
            (rawDeliveryMode == 'scheduled_batch' || batchDeliveryMode == 'scheduled_batch') &&
                isFreshScheduledChunk;
        final isFreshLive =
            !isFreshScheduled && rawDeliveryMode == 'live' && ageSec >= -60 && ageSec <= 180;
        final String effectiveDeliveryMode = isFreshScheduled
            ? 'scheduled_batch'
            : (isFreshLive ? 'live' : 'delayed_batch');
        final String ingestionMode = isFreshScheduled
            ? 'scheduled_batch'
            : (isFreshLive ? 'live' : 'sync_backfill');
        final bool isActiveMonitoringPacket = isFreshLive || isFreshScheduled;
        final bool alreadyUploadedByNative =
            rec['uploaded_in_bg'] == true || rec['persisted_on_backend'] == true;

        final rawActiveSession = rec['active_session_id']?.toString().trim();
        final cleanActiveSession = (rawActiveSession != null &&
                rawActiveSession.isNotEmpty &&
                rawActiveSession.toLowerCase() != 'null')
            ? rawActiveSession
            : null;
        final rawFlushCycleId = rec['flush_cycle_id']?.toString().trim();
        final cleanFlushCycleId = (rawFlushCycleId != null &&
                rawFlushCycleId.isNotEmpty &&
                rawFlushCycleId.toLowerCase() != 'null')
            ? rawFlushCycleId
            : null;

        final metadata = <String, dynamic>{
          'idempotency_key': recordId,
          'external_record_id': recordId,
          'transport_origin': 'samsung_health_sensor_sdk',
          'delivery_mode': effectiveDeliveryMode,
          'ingestion_mode': ingestionMode,
          'measured_at_original_utc': measuredAtUtc.toIso8601String(),
          'metric_type': metricType,
          'unit': rec['unit']?.toString() ?? (metricType == 'spo2' ? '%' : 'bpm'),
          'sensor_status_code': (rec['sensor_status_code'] as num?)?.toInt() ?? 0,
          'sensor_quality': rec['sensor_quality']?.toString() ?? 'unknown',
          'hardware_origin_verified': true,
          'watch_model': rec['watch_model']?.toString() ?? '',
          'sdk_version': rec['sdk_version']?.toString() ?? '1.4.01.00',
          'screen_interactive_at_capture':
              rec['screen_interactive_at_capture'] == true,
          if (rec['batch_id'] != null && rec['batch_id'].toString().isNotEmpty)
            'batch_id': rec['batch_id'].toString(),
          if (cleanFlushCycleId != null) 'flush_cycle_id': cleanFlushCycleId,
          if (rec['monitoring_mode'] != null &&
              rec['monitoring_mode'].toString().isNotEmpty)
            'monitoring_mode': rec['monitoring_mode'].toString(),
          if (rec['planned_cadence_seconds'] != null)
            'planned_cadence_seconds': (rec['planned_cadence_seconds'] as num).toInt(),
          if (cleanActiveSession != null) 'active_session_id': cleanActiveSession,
          if (rec['scheduled_flush_at_utc_ms'] != null)
            'scheduled_flush_at_utc_ms': (rec['scheduled_flush_at_utc_ms'] as num).toInt(),
          if (rec['actual_flush_at_utc_ms'] != null)
            'actual_flush_at_utc_ms': (rec['actual_flush_at_utc_ms'] as num).toInt(),
          if (rec['scheduler_delay_ms'] != null)
            'scheduler_delay_ms': (rec['scheduler_delay_ms'] as num).toInt(),
          if (rec['sdk_callback_at_utc_ms'] != null)
            'sdk_callback_at_utc_ms': (rec['sdk_callback_at_utc_ms'] as num).toInt(),
          if (rec['sdk_callback_delay_ms'] != null)
            'sdk_callback_delay_ms': (rec['sdk_callback_delay_ms'] as num).toInt(),
          if (rec['sdk_flush_completed_delay_ms'] != null)
            'sdk_flush_completed_delay_ms':
                (rec['sdk_flush_completed_delay_ms'] as num).toInt(),
          if (rec['sdk_callback_count'] != null)
            'sdk_callback_count': (rec['sdk_callback_count'] as num).toInt(),
          if (rec['watch_to_phone_delay_ms'] != null)
            'watch_to_phone_delay_ms': (rec['watch_to_phone_delay_ms'] as num).toInt(),
          if (recvMs != null && recvMs > 0) ...<String, dynamic>{
            'received_at_utc_ms': recvMs,
            'phone_received_at_utc':
                DateTime.fromMillisecondsSinceEpoch(recvMs, isUtc: true).toIso8601String(),
          },
          if (rec['delivery_latency_ms'] != null)
            'delivery_latency_ms': (rec['delivery_latency_ms'] as num).toInt(),
          if (rec['ibi_ms_list'] is List && (rec['ibi_ms_list'] as List).isNotEmpty)
            'ibi_ms_list': (rec['ibi_ms_list'] as List)
                .map((e) => (e as num).toInt())
                .toList(),
          if (rec['ibi_valid_count'] != null)
            'ibi_valid_count': (rec['ibi_valid_count'] as num).toInt(),
          if (rec['diagnostic_rmssd_ms'] != null) ...<String, dynamic>{
            'diagnostic_rmssd_ms': (rec['diagnostic_rmssd_ms'] as num).toDouble(),
            'diagnostic_rmssd_unit': 'ms',
            'diagnostic_rmssd_clinical_validated': false,
          },
          if (rec['accuracy_flag'] != null)
            'accuracy_flag': (rec['accuracy_flag'] as num).toInt(),
          if (metricType == 'spo2' && rawPulse != null)
            'heart_rate_during_spo2_bpm': rawPulse,
          if (rec['command_id'] != null &&
              rec['command_id'].toString().trim().isNotEmpty &&
              rec['command_id'].toString().trim().toLowerCase() != 'null')
            'command_id': rec['command_id'].toString(),
        };

        // Guard against mid-drain patient switch
        if (_authSessionManager.confirmedAttributionPatientId != patientId) {
          allIngested = false;
          break;
        }

        final measurement = HealthMeasurement(
          timestamp: measuredAtUtc,
          ingestedAt: ingestedAtUtc,
          pulse: pulse,
          spo2: spo2,
          source: HealthDataSource.watchSensor,
          isSimulated: false,
          isHistorical: false,
          note: 'wear_sensor_sdk_$metricType',
          metadata: metadata,
        );

        latestIngestedAtUtc = ingestedAtUtc;
        if (alreadyUploadedByNative) {
          if (isActiveMonitoringPacket) {
            alreadyUploadedActive.add(measurement);
          } else {
            alreadyUploadedBackfill.add(measurement);
          }
        } else {
          if (isActiveMonitoringPacket) {
            unsyncedActive.add(measurement);
          } else {
            unsyncedBackfill.add(measurement);
          }
        }
      }

      if (allIngested) {
        // 1. Display-only batch ingestion for Native-uploaded records (HR-02A HIGH-2):
        //    - ZERO VitalsSyncQueue enqueues / ZERO duplicate HTTP POSTs.
        //    - NEVER replay into local VitalsMonitorService._triggerSpikeAlert() because Backend
        //      already evaluated the full packet authoritatively and returned `monitoring_directive`.
        //    - Always persist ALL valid HR samples into Vault in ONE batch write, and append into
        //      active WorkoutSession telemetry series if server-confirmed workout is active.
        if (alreadyUploadedActive.isNotEmpty) {
          final ok = await _healthDataProvider.ingestWatchBatch(
            alreadyUploadedActive,
            enqueueToSyncQueue: false,
            triggerLiveMonitoring: false,
            attachActiveWorkoutSession: false,
            phaseOverride: _vitalsMonitorService?.currentState == AlertState.workoutActive
                ? 'workout'
                : (enableLiveMedicalTriggers ? null : 'standby'),
          );
          if (ok) {
            ingested += alreadyUploadedActive.length;
            _ingestedRecordCount += alreadyUploadedActive.length;
            if (enableLiveMedicalTriggers &&
                _vitalsMonitorService?.currentState == AlertState.workoutActive) {
              for (final m in alreadyUploadedActive) {
                if (m.pulse != null && m.pulse! >= 20) {
                  _vitalsMonitorService!.recordBufferedWorkoutPulse(
                    pulse: m.pulse!,
                    timestamp: m.timestamp,
                    source: 'watch_sensor',
                    isSimulated: false,
                    externalRecordId: m.metadata['external_record_id']?.toString(),
                  );
                }
              }
            }
          } else {
            allIngested = false;
          }
        }
        if (alreadyUploadedBackfill.isNotEmpty) {
          final ok = await _healthDataProvider.ingestWatchBatch(
            alreadyUploadedBackfill,
            enqueueToSyncQueue: false,
            triggerLiveMonitoring: false,
            attachActiveWorkoutSession: false,
            phaseOverride: enableLiveMedicalTriggers ? null : 'standby',
          );
          if (ok) {
            ingested += alreadyUploadedBackfill.length;
            _ingestedRecordCount += alreadyUploadedBackfill.length;
            // HR-03: sync_backfill Watch batches MUST NEVER pollute local WorkoutSession telemetry.
          } else {
            allIngested = false;
          }
        }

        // 2. Fallback atomic batch enqueue ONLY for records NOT yet confirmed by Native worker.
        // HR-03A (G-09): NEVER allow fallback unsynced drain to fire local Mode 2/spike alerts
        // while Backend monitoring activation gate is OFF (`hr_observation_enabled != true`).
        final bool liveTriggersAuthorized =
            enableLiveMedicalTriggers && isMonitoringActivationPermitted;
        if (unsyncedActive.isNotEmpty) {
          final ok = await _healthDataProvider.ingestWatchBatch(
            unsyncedActive,
            enqueueToSyncQueue: true,
            triggerLiveMonitoring: liveTriggersAuthorized,
            attachActiveWorkoutSession: liveTriggersAuthorized,
            phaseOverride: liveTriggersAuthorized ? null : 'standby',
          );
          if (ok) {
            ingested += unsyncedActive.length;
            _ingestedRecordCount += unsyncedActive.length;
          } else {
            allIngested = false;
          }
        }
        if (unsyncedBackfill.isNotEmpty) {
          final ok = await _healthDataProvider.ingestWatchBatch(
            unsyncedBackfill,
            enqueueToSyncQueue: true,
            triggerLiveMonitoring: false,
            attachActiveWorkoutSession: false,
            phaseOverride: enableLiveMedicalTriggers ? null : 'standby',
          );
          if (ok) {
            ingested += unsyncedBackfill.length;
            _ingestedRecordCount += unsyncedBackfill.length;
            // HR-03: sync_backfill Watch batches MUST NEVER pollute local WorkoutSession telemetry.
          } else {
            allIngested = false;
          }
        }

        if (latestIngestedAtUtc != null && ingested > 0) {
          _lastTelemetryReceivedUtc = latestIngestedAtUtc;
        }
      }

      if (allIngested && snapshotSeq > 0) {
        await _channelClient.acknowledgeReceivedBuffer(
          patientId: patientId,
          snapshotSeq: snapshotSeq,
        );
      }
      if (ingested > 0) {
        _safeNotify();
      }
      return ingested;
    } on MissingPluginException {
      return 0;
    } catch (e) {
      debugPrint('[WearSensorSyncService] drainIncomingWatchBuffer error: $e');
      return ingested;
    }
  }

  void _safeNotify() {
    if (!_isDisposed) {
      notifyListeners();
    }
  }

  @override
  void dispose() {
    _cancelAwaitingActivationPoll();
    _workoutLiveBpmStreamActive = false;
    _workoutLiveBpmPollTimer?.cancel();
    _workoutLiveBpmPollTimer = null;
    _latestLiveBpm = null;
    _isDisposed = true;
    _channelClient.setIncomingEventHandler(null);
    _authSessionManager.removeListener(_onSessionOrQueueChanged);
    _syncQueue.removeListener(_onSessionOrQueueChanged);
    if (identical(_syncQueue.onMonitoringDirectiveReceived, _onBatchMonitoringDirectiveReceived)) {
      _syncQueue.onMonitoringDirectiveReceived = null;
    }
    final monitor = _vitalsMonitorService;
    if (monitor != null) {
      if (identical(monitor.onWorkoutConfirmationSubmitted, _onFlutterWorkoutConfirmationSubmitted)) {
        monitor.onWorkoutConfirmationSubmitted = null;
      }
      monitor.onWorkoutCompleted = _previousWorkoutCompletedCb;
    }
    super.dispose();
  }
}
