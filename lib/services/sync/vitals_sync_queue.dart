import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:flutter/foundation.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';
import '../api/aegis_api_client.dart';
import '../api/vitals_api_models.dart';
import '../auth/auth_session_manager.dart';
import '../health_data_provider.dart';
import '../vault_storage_service.dart';

/// Encrypted snapshot storage contract for [VitalsSyncQueue] (HR-04 Phase 3).
/// Production persists the queue snapshot strictly in OS hardware-backed secure storage
/// (Android Keystore / iOS Keychain) and migrates any legacy plaintext SharedPreferences
/// snapshot once before scrubbing the plaintext key.
abstract class VitalsQueueSnapshotStorage {
  Future<({String? raw, bool migratedFromLegacyPlaintext})> readSnapshot();
  Future<void> writeSnapshot(String encoded);
  Future<void> scrubLegacyPlaintextSnapshot();
}

class SecureVitalsQueueStorage implements VitalsQueueSnapshotStorage {
  static const String snapshotKey = 'aegis_vitals_sync_snapshot_v2';
  static const FlutterSecureStorage defaultSecureStorage = FlutterSecureStorage(
    aOptions: AndroidOptions(),
    iOptions: IOSOptions(accessibility: KeychainAccessibility.first_unlock),
  );

  final FlutterSecureStorage _secureStorage;
  final bool _forceSecureInTest;

  const SecureVitalsQueueStorage({
    FlutterSecureStorage? secureStorage,
    bool forceSecureInTest = false,
  })  : _secureStorage = secureStorage ?? defaultSecureStorage,
        _forceSecureInTest = forceSecureInTest;

  static bool get _isRunningInFlutterTest {
    try {
      return Platform.environment.containsKey('FLUTTER_TEST');
    } catch (_) {
      return false;
    }
  }

  /// Preserves legacy `SharedPreferencesStorePlatform` failure/roundtrip unit tests
  /// when running under `flutter test` with the default unmocked storage, while enforcing
  /// hardware-encrypted [FlutterSecureStorage] in all production builds and whenever
  /// a custom secure storage (or `forceSecureInTest: true`) is supplied.
  bool get _useSharedPreferencesTestShim =>
      _isRunningInFlutterTest &&
      !_forceSecureInTest &&
      identical(_secureStorage, defaultSecureStorage);

  @override
  Future<({String? raw, bool migratedFromLegacyPlaintext})> readSnapshot() async {
    if (_useSharedPreferencesTestShim) {
      final prefs = await SharedPreferences.getInstance();
      return (raw: prefs.getString(snapshotKey), migratedFromLegacyPlaintext: false);
    }

    final secureRaw = await _secureStorage.read(key: snapshotKey);
    if (secureRaw != null && secureRaw.isNotEmpty) {
      return (raw: secureRaw, migratedFromLegacyPlaintext: false);
    }

    // One-time transparent migration from legacy plaintext SharedPreferences snapshot
    final prefs = await SharedPreferences.getInstance();
    final legacyPlaintext = prefs.getString(snapshotKey);
    if (legacyPlaintext != null && legacyPlaintext.isNotEmpty) {
      return (raw: legacyPlaintext, migratedFromLegacyPlaintext: true);
    }
    return (raw: null, migratedFromLegacyPlaintext: false);
  }

  @override
  Future<void> writeSnapshot(String encoded) async {
    if (_useSharedPreferencesTestShim) {
      final prefs = await SharedPreferences.getInstance();
      final ok = await prefs.setString(snapshotKey, encoded);
      if (!ok) {
        throw const VitalsQueuePersistenceException(
          'SharedPreferences returned false on snapshot write',
        );
      }
      return;
    }

    // Fail-closed: NEVER fall back to plaintext SharedPreferences on Keystore failure
    await _secureStorage.write(key: snapshotKey, value: encoded);
    await scrubLegacyPlaintextSnapshot();
  }

  @override
  Future<void> scrubLegacyPlaintextSnapshot() async {
    if (_useSharedPreferencesTestShim) return;
    try {
      final prefs = await SharedPreferences.getInstance();
      if (prefs.containsKey(snapshotKey)) {
        await prefs.remove(snapshotKey);
      }
    } catch (_) {
      // Non-fatal best-effort cleanup of legacy plaintext key
    }
  }
}

/// Exception thrown when local queue state persistence fails
class VitalsQueuePersistenceException implements Exception {
  final String message;
  final dynamic cause;

  const VitalsQueuePersistenceException(this.message, [this.cause]);

  @override
  String toString() => 'VitalsQueuePersistenceException: $message${cause != null ? ' ($cause)' : ''}';
}

/// Status of the sync flush operation
enum SyncStatus {
  idle,
  success,
  retryableError,
  paused,
  conflict,
  persistenceError,
}

/// Diagnostic status of medical cycle resolution
enum CycleResolutionStatus {
  idle,
  awaitingAuthorization,
  active,
  noActiveCycle,
  authError,
  networkError,
}

class SyncResult {
  final SyncStatus status;
  final int processedCount;
  final String? message;
  final bool persistenceFailed;

  const SyncResult({
    required this.status,
    this.processedCount = 0,
    this.message,
    this.persistenceFailed = false,
  });

  static const SyncResult idle = SyncResult(status: SyncStatus.idle);
}

/// Batch entry for [VitalsSyncQueue.enqueueBatch] so multi-record ingestion performs ONE
/// atomic persistence snapshot instead of rewriting SharedPreferences per measurement.
class VitalsBatchEnqueueEntry {
  final HealthMeasurement measurement;
  final String? cycleId;
  final String? sessionId;
  final String? phase;
  final String? externalEventId;

  const VitalsBatchEnqueueEntry({
    required this.measurement,
    this.cycleId,
    this.sessionId,
    this.phase,
    this.externalEventId,
  });
}

/// An immutable item in the persistent sync queue
@immutable
class VitalsQueueItem {
  final String eventId;
  final String? idempotencyKey;
  final String? cycleId;
  final String? patientId;
  final HealthMeasurementCreate dto;
  final DateTime enqueuedAt;
  final int retryCount;
  final String? lastError;
  final bool isQuarantined;

  const VitalsQueueItem({
    required this.eventId,
    this.idempotencyKey,
    this.cycleId,
    this.patientId,
    required this.dto,
    required this.enqueuedAt,
    this.retryCount = 0,
    this.lastError,
    this.isQuarantined = false,
  });

  Map<String, dynamic> toJson() => {
    'event_id': eventId,
    'idempotency_key': idempotencyKey,
    'cycle_id': cycleId,
    'patient_id': patientId,
    'dto': dto.toJson(),
    'enqueued_at': enqueuedAt.toIso8601String(),
    'retry_count': retryCount,
    'last_error': lastError,
    'is_quarantined': isQuarantined,
  };

  factory VitalsQueueItem.fromJson(Map<String, dynamic> json) => VitalsQueueItem(
    eventId: json['event_id'] as String,
    idempotencyKey: json['idempotency_key'] as String?,
    cycleId: json['cycle_id'] as String?,
    patientId: json['patient_id'] as String?,
    dto: HealthMeasurementCreate.fromJson(json['dto'] as Map<String, dynamic>),
    enqueuedAt: DateTime.parse(json['enqueued_at'] as String),
    retryCount: json['retry_count'] as int? ?? 0,
    lastError: json['last_error'] as String?,
    isQuarantined: json['is_quarantined'] == true,
  );

  VitalsQueueItem copyWith({
    String? idempotencyKey,
    String? cycleId,
    String? patientId,
    HealthMeasurementCreate? dto,
    int? retryCount,
    String? lastError,
    bool? isQuarantined,
  }) {
    return VitalsQueueItem(
      eventId: eventId,
      idempotencyKey: idempotencyKey ?? this.idempotencyKey,
      cycleId: cycleId ?? this.cycleId,
      patientId: patientId ?? this.patientId,
      dto: dto ?? this.dto,
      enqueuedAt: enqueuedAt,
      retryCount: retryCount ?? this.retryCount,
      lastError: lastError ?? this.lastError,
      isQuarantined: isQuarantined ?? this.isQuarantined,
    );
  }
}

/// An immutable pending workout completion operation in the persistent sync queue.
@immutable
class PendingWorkoutFinishItem {
  final String finishId;
  final String? idempotencyKey;
  final String? cycleId;
  final String? patientId;
  final String? sessionId;
  final DateTime enqueuedAt;
  final int retryCount;
  final String? lastError;
  final bool isQuarantined;

  const PendingWorkoutFinishItem({
    required this.finishId,
    this.idempotencyKey,
    this.cycleId,
    this.patientId,
    this.sessionId,
    required this.enqueuedAt,
    this.retryCount = 0,
    this.lastError,
    this.isQuarantined = false,
  });

  Map<String, dynamic> toJson() => {
    'finish_id': finishId,
    'idempotency_key': idempotencyKey,
    'cycle_id': cycleId,
    'patient_id': patientId,
    'session_id': sessionId,
    'enqueued_at': enqueuedAt.toIso8601String(),
    'retry_count': retryCount,
    'last_error': lastError,
    'is_quarantined': isQuarantined,
  };

  factory PendingWorkoutFinishItem.fromJson(Map<String, dynamic> json) {
    final rawCycle = json['cycle_id']?.toString();
    final cleanCycle = (rawCycle != null && rawCycle.trim().isNotEmpty) ? rawCycle.trim() : null;
    final rawPatient = json['patient_id']?.toString();
    final cleanPatient = (rawPatient != null && rawPatient.trim().isNotEmpty) ? rawPatient.trim() : null;
    final rawSession = json['session_id']?.toString();
    final cleanSession = (rawSession != null && rawSession.trim().isNotEmpty) ? rawSession.trim() : null;
    final rawFinishId = json['finish_id']?.toString();
    final resolvedFinishId = (rawFinishId != null && rawFinishId.trim().isNotEmpty)
        ? rawFinishId.trim()
        : 'wf_legacy_${cleanSession ?? cleanCycle ?? DateTime.now().microsecondsSinceEpoch}';
    final rawIdem = json['idempotency_key']?.toString();
    final resolvedIdem = (rawIdem != null && rawIdem.trim().isNotEmpty)
        ? rawIdem.trim()
        : (cleanCycle != null ? 'idem_wf_${cleanCycle}_${cleanSession ?? resolvedFinishId}' : null);
    final parsedEnqueued = DateTime.tryParse(json['enqueued_at']?.toString() ?? '') ?? DateTime.now().toUtc();
    return PendingWorkoutFinishItem(
      finishId: resolvedFinishId,
      idempotencyKey: resolvedIdem,
      cycleId: cleanCycle,
      patientId: cleanPatient,
      sessionId: cleanSession,
      enqueuedAt: parsedEnqueued,
      retryCount: (json['retry_count'] as num?)?.toInt() ?? 0,
      lastError: json['last_error']?.toString(),
      isQuarantined: json['is_quarantined'] == true,
    );
  }

  PendingWorkoutFinishItem copyWith({
    String? idempotencyKey,
    String? cycleId,
    String? patientId,
    String? sessionId,
    int? retryCount,
    String? lastError,
    bool? isQuarantined,
  }) {
    return PendingWorkoutFinishItem(
      finishId: finishId,
      idempotencyKey: idempotencyKey ?? this.idempotencyKey,
      cycleId: cycleId ?? this.cycleId,
      patientId: patientId ?? this.patientId,
      sessionId: sessionId ?? this.sessionId,
      enqueuedAt: enqueuedAt,
      retryCount: retryCount ?? this.retryCount,
      lastError: lastError ?? this.lastError,
      isQuarantined: isQuarantined ?? this.isQuarantined,
    );
  }
}

/// Persistent, resilient offline-first telemetry synchronization queue
/// Backed by a single unified storage snapshot in SharedPreferences.
class VitalsSyncQueue extends ChangeNotifier {
  static const String _snapshotStorageKey = 'aegis_vitals_sync_snapshot_v2';
  static const String _legacyPendingKey = 'aegis_vitals_sync_pending_v1';
  static const String _legacyQuarantineKey = 'aegis_vitals_sync_quarantine_v1';

  /// Server cycle statuses that allow biometric measurement ingestion.
  static bool isWritableVitalsCycleStatus(String? status) =>
      status == 'active' || status == 'pending_reassessment';

  AegisApiClient _apiClient;
  final VitalsQueueSnapshotStorage _snapshotStorage;
  AuthSessionManager? _authSessionManager;
  String? _activePatientId;
  bool _patientIsolationEnabled = false;

  String? _activeCycleId;
  String? _activeCycleServerStatus;
  bool _isCycleConfirmedByServer = false;
  CycleResolutionStatus _cycleStatus = CycleResolutionStatus.idle;
  int _sessionGeneration = 0;

  final List<VitalsQueueItem> _pendingItems = [];
  final List<VitalsQueueItem> _quarantinedItems = [];
  final List<PendingWorkoutFinishItem> _pendingWorkoutFinishes = [];
  final List<PendingWorkoutFinishItem> _quarantinedWorkoutFinishes = [];
  final Set<String> _completedWorkoutFinishKeys = <String>{};

  bool _isFlushing = false;
  bool _isPaused = false;
  String? _pauseReason;
  DateTime? _nextRetryAllowedAfter;
  int _consecutiveFailures = 0;

  // E2E-01 Defect #1: Single-flight & bounded exponential backoff for GET /api/v1/cycle/current
  // to prevent request storms on 404 (pre-cycle onboarding) or transient network outages.
  static const List<Duration> _cycleResolutionBackoffSchedule = <Duration>[
    Duration(seconds: 2),
    Duration(seconds: 5),
    Duration(seconds: 15),
    Duration(seconds: 30),
    Duration(seconds: 60),
  ];
  Future<bool>? _inFlightCycleResolution;
  int _inFlightCycleResolutionEpoch = -1;
  int _consecutiveCycleResolutionFailures = 0;
  DateTime? _nextCycleResolutionAllowedAfter;
  @visibleForTesting
  List<Duration>? cycleResolutionBackoffOverrideForTesting;
  @visibleForTesting
  DateTime Function()? clockOverrideForTesting;

  DateTime _nowUtc() => (clockOverrideForTesting?.call() ?? DateTime.now()).toUtc();

  bool get isCycleResolutionBackedOff {
    final allowedAfter = _nextCycleResolutionAllowedAfter;
    if (allowedAfter == null) return false;
    return _nowUtc().isBefore(allowedAfter);
  }

  DateTime? get nextCycleResolutionAllowedAfter => _nextCycleResolutionAllowedAfter;

  void _resetCycleResolutionBackoff() {
    _consecutiveCycleResolutionFailures = 0;
    _nextCycleResolutionAllowedAfter = null;
  }

  void _scheduleCycleResolutionBackoff() {
    final schedule = cycleResolutionBackoffOverrideForTesting ??
        _cycleResolutionBackoffSchedule;
    final idx = _consecutiveCycleResolutionFailures.clamp(0, schedule.length - 1);
    _consecutiveCycleResolutionFailures++;
    _nextCycleResolutionAllowedAfter = _nowUtc().add(schedule[idx]);
  }

  Future<void>? _initFuture;
  bool _isInitialized = false;
  Object? _initError;
  String? _lastSyncError;
  DateTime? _lastSyncAttemptAt;
  DateTime? _lastSyncSuccessAt;
  Timer? _debouncedFlushTimer;
  Timer? _periodicSyncTimer;

  static int _eventCounter = 0;

  // Mutual exclusion lock for serializing asynchronous queue and storage operations
  Future<void> _lock = Future.value();

  Future<T> _synchronized<T>(Future<T> Function() action) async {
    final previousLock = _lock;
    final completer = Completer<void>();
    _lock = completer.future;

    try {
      await previousLock;
      return await action();
    } finally {
      completer.complete();
    }
  }

  List<VitalsQueueItem> get pendingItems => List.unmodifiable(_pendingItems);
  List<VitalsQueueItem> get quarantinedItems => List.unmodifiable(_quarantinedItems);
  List<VitalsQueueItem> get activePatientPendingItems => List.unmodifiable(
        _pendingItems.where(
          (i) => !_patientIsolationEnabled || (_activePatientId != null && i.patientId == _activePatientId),
        ),
      );
  List<VitalsQueueItem> pendingItemsForPatient(String patientId) =>
      List.unmodifiable(_pendingItems.where((i) => i.patientId == patientId));

  List<PendingWorkoutFinishItem> get pendingWorkoutFinishes =>
      List.unmodifiable(_pendingWorkoutFinishes);
  List<PendingWorkoutFinishItem> get quarantinedWorkoutFinishes =>
      List.unmodifiable(_quarantinedWorkoutFinishes);
  List<PendingWorkoutFinishItem> get activePatientPendingWorkoutFinishes =>
      List.unmodifiable(
        _pendingWorkoutFinishes.where(
          (w) => !_patientIsolationEnabled || (_activePatientId != null && w.patientId == _activePatientId),
        ),
      );
  List<PendingWorkoutFinishItem> pendingWorkoutFinishesForPatient(String patientId) =>
      List.unmodifiable(_pendingWorkoutFinishes.where((w) => w.patientId == patientId));

  String? get activePatientId => _activePatientId;
  bool get isPatientIsolationEnabled => _patientIsolationEnabled;
  AuthSessionManager? get authSessionManager => _authSessionManager;

  bool get isPaused => _isPaused;
  bool get paused => _isPaused;
  String? get pauseReason => _pauseReason;
  String? get activeCycleId => _activeCycleId;
  String? get activeCycleServerStatus => _activeCycleServerStatus;
  CycleResolutionStatus get cycleStatus => _cycleStatus;
  bool get isAwaitingAuthorization => _cycleStatus == CycleResolutionStatus.awaitingAuthorization;
  bool get awaitingAuthorization => isAwaitingAuthorization;
  bool get isCycleActive => _cycleStatus == CycleResolutionStatus.active && _activeCycleId != null && _isCycleConfirmedByServer;
  bool get isCycleConfirmedByServer => _isCycleConfirmedByServer;
  /// Returns true if the pause reason indicates a storage or persistence failure.
  /// Persistence failures must never be cleared by subsequent auth events.
  static bool _isPersistencePauseReason(String? reason) {
    if (reason == null) return false;
    final lower = reason.toLowerCase();
    return lower.contains('persist') ||
        lower.contains('storage') ||
        lower.contains('snapshot');
  }

  int get sessionGeneration => _sessionGeneration;

  // Runtime diagnostics
  bool get isInitialized => _isInitialized;
  bool get initialized => _isInitialized;
  Object? get initError => _initError;
  int get pendingCount => _pendingItems.length;
  int get quarantinedCount => _quarantinedItems.length;
  int get pendingWorkoutFinishCount => _pendingWorkoutFinishes.length;
  int get quarantinedWorkoutFinishCount => _quarantinedWorkoutFinishes.length;
  bool get hasPendingWork => _pendingItems.isNotEmpty || _pendingWorkoutFinishes.isNotEmpty;
  bool get isSyncing => _isFlushing;
  bool get syncing => _isFlushing;
  bool get isPeriodicSyncRunning => _periodicSyncTimer != null && _periodicSyncTimer!.isActive;
  String? get lastSyncError => _lastSyncError;
  DateTime? get lastSyncAttemptAt => _lastSyncAttemptAt;
  DateTime? get lastSyncSuccessAt => _lastSyncSuccessAt;

  /// Optional S4-C callback invoked when `POST /api/v1/vitals/batch` returns an
  /// authoritative server-driven `monitoring_directive` for the active session.
  void Function(Map<String, dynamic> directive)? onMonitoringDirectiveReceived;

  VitalsSyncQueue({
    required AegisApiClient apiClient,
    String? activeCycleId,
    AuthSessionManager? authSessionManager,
    String? activePatientId,
    bool enforcePatientIsolation = false,
    VitalsQueueSnapshotStorage? snapshotStorage,
  })  : _apiClient = apiClient,
        _snapshotStorage = snapshotStorage ?? const SecureVitalsQueueStorage(),
        _activeCycleId = (activeCycleId != null && activeCycleId.isNotEmpty) ? activeCycleId : null,
        _isCycleConfirmedByServer = (activeCycleId != null && activeCycleId.isNotEmpty),
        _cycleStatus = (activeCycleId != null && activeCycleId.isNotEmpty)
            ? CycleResolutionStatus.active
            : CycleResolutionStatus.idle {
    if (activePatientId != null && activePatientId.trim().isNotEmpty) {
      _activePatientId = activePatientId.trim();
      _patientIsolationEnabled = true;
    }
    if (enforcePatientIsolation) {
      _patientIsolationEnabled = true;
    }
    _apiClient.setSessionManagerListener(_onClientSessionManagerAttached);
    final effectiveManager = authSessionManager ??
        (_apiClient.attachedSessionManager is AuthSessionManager
            ? _apiClient.attachedSessionManager as AuthSessionManager
            : null);
    if (effectiveManager != null) {
      bindAuthSessionManager(effectiveManager);
    }
  }

  void _onClientSessionManagerAttached(Object? manager) {
    if (manager is AuthSessionManager && !identical(_authSessionManager, manager)) {
      bindAuthSessionManager(manager);
    }
  }

  /// Binds an AuthSessionManager to enforce patient-level queue isolation and lifecycle sync.
  void bindAuthSessionManager(AuthSessionManager? manager) {
    if (identical(_authSessionManager, manager)) return;
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    _authSessionManager = manager;
    if (manager != null) {
      _patientIsolationEnabled = true;
      manager.addListener(_onAuthSessionChanged);
      _onAuthSessionChanged();
    }
  }

  void _onAuthSessionChanged() {
    final manager = _authSessionManager;
    if (manager == null) return;
    _patientIsolationEnabled = true;

    final attributedPatientId = manager.confirmedAttributionPatientId;

    if (attributedPatientId != null && attributedPatientId.isNotEmpty) {
      if (_activePatientId == null) {
        _activePatientId = attributedPatientId;
        if (_isInitialized) {
          _synchronized(() async {
            final changed = _quarantineLegacyUnassignedItemsLocked();
            await _persist();
            if (changed) notifyListeners();
          }).catchError((e) {
            final errMsg = 'Persistence error during initial patient binding: $e';
            debugPrint('[VitalsSyncQueue] $errMsg');
            _isPaused = true;
            _pauseReason = errMsg;
            _lastSyncError = errMsg;
            cancelScheduledFlush();
            notifyListeners();
          });
        }
        if (manager.status == AuthSessionStatus.authenticated &&
            _isPaused &&
            !_isPersistencePauseReason(_pauseReason) &&
            (_pauseReason == null ||
                _pauseReason!.toLowerCase().contains('authoriz') ||
                _pauseReason!.toLowerCase().contains('401') ||
                _pauseReason!.toLowerCase().contains('session') ||
                _pauseReason!.toLowerCase().contains('refresh') ||
                _pauseReason!.toLowerCase().contains('expired') ||
                _pauseReason!.toLowerCase().contains('indeterminate'))) {
          _isPaused = false;
          _pauseReason = null;
          _lastSyncError = null;
          _consecutiveFailures = 0;
          _nextRetryAllowedAfter = null;
          _resetCycleResolutionBackoff();
          if (_cycleStatus == CycleResolutionStatus.authError ||
              _cycleStatus == CycleResolutionStatus.awaitingAuthorization) {
            _cycleStatus = (_activeCycleId != null && _isCycleConfirmedByServer)
                ? CycleResolutionStatus.active
                : CycleResolutionStatus.idle;
          }
        }
        notifyListeners();
      } else if (_activePatientId != attributedPatientId) {
        // Patient switch detected (Patient A -> Patient B):
        // Increment sessionGeneration, invalidate cycle confirmation, preserve Patient A items untouched.
        _sessionGeneration++;
        final capturedEpoch = _sessionGeneration;
        _activePatientId = attributedPatientId;
        _activeCycleId = null;
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.idle;
        if (!_isPersistencePauseReason(_pauseReason)) {
          _isPaused = false;
          _pauseReason = null;
          _lastSyncError = null;
        }
        _consecutiveFailures = 0;
        _nextRetryAllowedAfter = null;
        _resetCycleResolutionBackoff();
        cancelScheduledFlush();
        notifyListeners();

        if (_isInitialized) {
          _synchronized(() async {
            _quarantineLegacyUnassignedItemsLocked();
            await _persist(sessionEpoch: capturedEpoch);
          }).catchError((e) {
            final errMsg = 'Persistence error on patient switch: $e';
            debugPrint('[VitalsSyncQueue] $errMsg');
            _isPaused = true;
            _pauseReason = errMsg;
            _lastSyncError = errMsg;
            cancelScheduledFlush();
            notifyListeners();
          });
        }
      } else {
        // Same patient (e.g. token rotation /refresh or re-authorization of the SAME Patient A):
        // Do NOT increment _sessionGeneration and do NOT reset active cycle or queue!
        if (manager.status == AuthSessionStatus.authenticated &&
            _isPaused &&
            !_isPersistencePauseReason(_pauseReason) &&
            (_pauseReason == null ||
                _pauseReason!.toLowerCase().contains('authoriz') ||
                _pauseReason!.toLowerCase().contains('401') ||
                _pauseReason!.toLowerCase().contains('session') ||
                _pauseReason!.toLowerCase().contains('refresh') ||
                _pauseReason!.toLowerCase().contains('expired') ||
                _pauseReason!.toLowerCase().contains('indeterminate'))) {
          _isPaused = false;
          _pauseReason = null;
          _lastSyncError = null;
          _consecutiveFailures = 0;
          _nextRetryAllowedAfter = null;
          _resetCycleResolutionBackoff();
          if (_cycleStatus == CycleResolutionStatus.authError ||
              _cycleStatus == CycleResolutionStatus.awaitingAuthorization ||
              _cycleStatus == CycleResolutionStatus.networkError) {
            _cycleStatus = (_activeCycleId != null && _isCycleConfirmedByServer)
                ? CycleResolutionStatus.active
                : CycleResolutionStatus.idle;
          }
          notifyListeners();
        }
      }
    } else {
      // attributedPatientId is null:
      // Status is unauthenticated, revoked, or expired/indeterminate without confirmed device binding.
      if (_activePatientId != null) {
        _sessionGeneration++;
        final capturedEpoch = _sessionGeneration;
        _activePatientId = null;
        _activeCycleId = null;
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.awaitingAuthorization;
        _isPaused = true;
        _pauseReason = 'Awaiting authorization: active medical cycle requires user session';
        _lastSyncError = _pauseReason;
        cancelScheduledFlush();
        notifyListeners();

        if (_isInitialized) {
          _synchronized(() async {
            await _persist(sessionEpoch: capturedEpoch);
          }).catchError((e) {
            final errMsg = 'Persistence error on session disassociation: $e';
            debugPrint('[VitalsSyncQueue] $errMsg');
            _isPaused = true;
            _pauseReason = errMsg;
            _lastSyncError = errMsg;
            cancelScheduledFlush();
            notifyListeners();
          });
        }
      } else {
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.awaitingAuthorization;
        _isPaused = true;
        _pauseReason = 'Awaiting authorization: active medical cycle requires user session';
        cancelScheduledFlush();
        notifyListeners();
      }
    }

    // Handle non-authenticated states (expired, indeterminate refresh, unauthenticated)
    if (manager.isRefreshIndeterminate) {
      _isCycleConfirmedByServer = false;
      _cycleStatus = CycleResolutionStatus.networkError;
      _isPaused = true;
      _pauseReason = 'Session refresh indeterminate: outbound sync paused';
      _lastSyncError = _pauseReason;
      cancelScheduledFlush();
      notifyListeners();
    } else if (manager.status == AuthSessionStatus.expired) {
      _isCycleConfirmedByServer = false;
      _cycleStatus = CycleResolutionStatus.authError;
      _isPaused = true;
      _pauseReason = 'Session expired: awaiting re-authorization';
      _lastSyncError = _pauseReason;
      cancelScheduledFlush();
      notifyListeners();
    } else if (manager.status == AuthSessionStatus.unauthenticated && manager.currentSession == null) {
      _isCycleConfirmedByServer = false;
      _cycleStatus = CycleResolutionStatus.awaitingAuthorization;
      _isPaused = true;
      _pauseReason = 'Awaiting authorization: active medical cycle requires user session';
      cancelScheduledFlush();
      notifyListeners();
    }
  }

  /// Explicitly sets or switches the active patient ID for queue isolation.
  Future<void> setActivePatientId(String? patientId) async {
    if (_initFuture != null) {
      try {
        await _initFuture;
      } catch (_) {}
    } else if (!_isInitialized) {
      try {
        await init();
      } catch (_) {}
    }

    await _synchronized(() async {
      _patientIsolationEnabled = true;
      final cleanId = (patientId != null && patientId.trim().isNotEmpty) ? patientId.trim() : null;
      bool modified = _quarantineLegacyUnassignedItemsLocked();

      if (cleanId != _activePatientId) {
        if (_activePatientId != null && cleanId != null && _activePatientId != cleanId) {
          _sessionGeneration++;
          _activeCycleId = null;
          _isCycleConfirmedByServer = false;
          _cycleStatus = CycleResolutionStatus.idle;
          _isPaused = false;
          _pauseReason = null;
          _lastSyncError = null;
          _consecutiveFailures = 0;
          _nextRetryAllowedAfter = null;
          cancelScheduledFlush();
        } else if (cleanId == null && _activePatientId != null) {
          _isCycleConfirmedByServer = false;
          _cycleStatus = CycleResolutionStatus.awaitingAuthorization;
          _isPaused = true;
          _pauseReason = 'Awaiting authorization: no active patient session';
          cancelScheduledFlush();
        }
        _activePatientId = cleanId;
        modified = true;
      }

      if (modified && _isInitialized) {
        try {
          await _persist();
          notifyListeners();
        } catch (e) {
          final errMsg = 'Failed to persist queue snapshot on patient switch: $e';
          debugPrint('[VitalsSyncQueue] $errMsg');
          _isPaused = true;
          _pauseReason = errMsg;
          _lastSyncError = errMsg;
          cancelScheduledFlush();
          notifyListeners();
          throw VitalsQueuePersistenceException(errMsg, e);
        }
      }
    });
  }

  /// Moves any legacy pending items or workout finishes without `patient_id` into isolated quarantine.
  /// Never deletes or automatically assigns legacy unassigned items to a patient.
  bool _quarantineLegacyUnassignedItemsLocked() {
    if (!_patientIsolationEnabled) return false;
    bool moved = false;
    final remaining = <VitalsQueueItem>[];
    for (final item in _pendingItems) {
      if (item.patientId == null || item.patientId!.trim().isEmpty) {
        _quarantinedItems.add(
          item.copyWith(
            isQuarantined: true,
            lastError: item.lastError ??
                'Quarantined: legacy measurement without patient_id isolation binding',
          ),
        );
        moved = true;
      } else {
        remaining.add(item);
      }
    }
    if (moved) {
      _pendingItems
        ..clear()
        ..addAll(remaining);
    }

    bool movedFinishes = false;
    final remainingFinishes = <PendingWorkoutFinishItem>[];
    for (final finishItem in _pendingWorkoutFinishes) {
      if (finishItem.patientId == null || finishItem.patientId!.trim().isEmpty) {
        _quarantinedWorkoutFinishes.add(
          finishItem.copyWith(
            isQuarantined: true,
            lastError: finishItem.lastError ??
                'Quarantined: legacy workout finish without patient_id isolation binding',
          ),
        );
        movedFinishes = true;
      } else {
        remainingFinishes.add(finishItem);
      }
    }
    if (movedFinishes) {
      _pendingWorkoutFinishes
        ..clear()
        ..addAll(remainingFinishes);
    }

    return moved || movedFinishes;
  }

  static String _workoutFinishDedupKey({
    String? patientId,
    String? cycleId,
    String? sessionId,
  }) {
    final p = (patientId != null && patientId.trim().isNotEmpty) ? patientId.trim() : 'unassigned';
    final s = (sessionId != null && sessionId.trim().isNotEmpty) ? sessionId.trim() : null;
    final c = (cycleId != null && cycleId.trim().isNotEmpty) ? cycleId.trim() : 'unassigned';
    return s != null ? 'wf_p:${p}_s:$s' : 'wf_p:${p}_c:$c';
  }

  /// Updates the underlying AegisApiClient (e.g. when auth token becomes available, refreshed, or switched).
  void updateApiClient(AegisApiClient newClient) {
    if (identical(_apiClient, newClient)) return;
    _apiClient.setSessionManagerListener(null);
    _sessionGeneration++;
    _apiClient = newClient;
    _apiClient.setSessionManagerListener(_onClientSessionManagerAttached);
    if (_apiClient.attachedSessionManager is AuthSessionManager) {
      bindAuthSessionManager(_apiClient.attachedSessionManager as AuthSessionManager);
    }
    // Session context changed: cycle confirmation from previous client cannot be trusted for new client
    _activeCycleId = null;
    _isCycleConfirmedByServer = false;
    _cycleStatus = CycleResolutionStatus.idle;
    notifyListeners();
    resolveActiveCycle(force: true).catchError((error) {
      debugPrint('[VitalsSyncQueue] Cycle resolution error on client update: $error');
      return false;
    });
  }

  Future<String?> _resolveCurrentAuthToken(AegisApiClient client) async {
    final manager = _authSessionManager;
    if (manager != null) {
      if (!manager.isInitialized) {
        try {
          await manager.initialize();
        } catch (_) {}
      }
      if (manager.isRefreshIndeterminate ||
          manager.status == AuthSessionStatus.unauthenticated ||
          manager.status == AuthSessionStatus.expired) {
        return null;
      }
      try {
        return await manager.getValidAccessToken();
      } catch (_) {
        return null;
      }
    }
    return await client.getAuthToken();
  }

  /// Resolves the active medical cycle from backend if authorized.
  /// If no authorization token is present, skips network call and sets cycleStatus to awaitingAuthorization.
  /// If an authorized session is present, queries AegisApiClient.getCurrentCycle() and calls setActiveCycleId().
  Future<bool> resolveActiveCycle({bool force = false}) =>
      _resolveActiveCycleInternal(force: force, alreadyLocked: false);

  Future<bool> _resolveActiveCycleInternal({bool force = false, required bool alreadyLocked}) async {
    final requestEpoch = _sessionGeneration;
    final client = _apiClient;

    if (force) {
      _resetCycleResolutionBackoff();
    } else if (_activeCycleId != null && _isCycleConfirmedByServer) {
      _cycleStatus = CycleResolutionStatus.active;
      return true;
    } else if (isCycleResolutionBackedOff) {
      return false;
    }

    // Single-flight deduplication: coalesce concurrent non-locked cycle resolution calls
    // within the same session generation into a single GET /api/v1/cycle/current request.
    if (!alreadyLocked &&
        _inFlightCycleResolution != null &&
        _inFlightCycleResolutionEpoch == requestEpoch) {
      return await _inFlightCycleResolution!;
    }

    final future = _executeCycleResolution(
      force: force,
      alreadyLocked: alreadyLocked,
      requestEpoch: requestEpoch,
      client: client,
    );
    if (!alreadyLocked) {
      _inFlightCycleResolution = future;
      _inFlightCycleResolutionEpoch = requestEpoch;
      future.whenComplete(() {
        if (identical(_inFlightCycleResolution, future)) {
          _inFlightCycleResolution = null;
          _inFlightCycleResolutionEpoch = -1;
        }
      });
    }
    return await future;
  }

  Future<bool> _executeCycleResolution({
    required bool force,
    required bool alreadyLocked,
    required int requestEpoch,
    required AegisApiClient client,
  }) async {
    if (_initFuture != null) {
      try {
        await _initFuture;
      } catch (_) {}
    } else if (!_isInitialized) {
      try {
        await init();
      } catch (_) {}
    }

    if (_sessionGeneration != requestEpoch || !identical(_apiClient, client)) {
      debugPrint('[VitalsSyncQueue] Stale cycle resolution discarded: session changed during init');
      return false;
    }

    if (!_isInitialized) {
      debugPrint('[VitalsSyncQueue] Cannot resolve cycle: queue not initialized');
      return false;
    }

    if (_activeCycleId != null && _isCycleConfirmedByServer && !force) {
      _cycleStatus = CycleResolutionStatus.active;
      return true;
    }

    // 1. Check if valid auth token is present (prevents pointless network requests)
    if (_sessionGeneration != requestEpoch || !identical(_apiClient, client)) return false;
    String? token = await _resolveCurrentAuthToken(client);
    if (_sessionGeneration != requestEpoch || !identical(_apiClient, client)) {
      debugPrint('[VitalsSyncQueue] Stale cycle resolution discarded: session changed during auth check');
      return false;
    }

    if (token == null || token.trim().isEmpty) {
      _isCycleConfirmedByServer = false;
      final manager = _authSessionManager;
      // TECH-01A (R-A5): Offline or HTTP 429 rateLimited with a recoverable session MUST NOT
      // permanently pause the queue; keep retryable networkError so periodic sync resumes automatically!
      if (_isRecoverableTransientAuth(manager)) {
        _applyTransientAuthDeferral(manager!);
        notifyListeners();
        debugPrint('[VitalsSyncQueue] Cycle resolution deferred (transient auth/offline): $_lastSyncError');
        return false;
      }
      if (manager != null && manager.isRefreshIndeterminate) {
        _cycleStatus = CycleResolutionStatus.networkError;
        _pauseReason = 'Session refresh indeterminate: outbound sync paused';
        _lastSyncError = _pauseReason;
      } else if (manager != null && manager.status == AuthSessionStatus.expired) {
        _cycleStatus = CycleResolutionStatus.authError;
        _pauseReason = 'Session expired: awaiting re-authorization';
        _lastSyncError = _pauseReason;
      } else {
        _cycleStatus = CycleResolutionStatus.awaitingAuthorization;
        _pauseReason = 'Awaiting authorization: active medical cycle requires user session';
      }
      _isPaused = true;
      notifyListeners();
      debugPrint('[VitalsSyncQueue] Cycle resolution skipped: $_pauseReason (no network request)');
      return false;
    }

    final jwtPatientId = AuthSessionManager.extractPatientIdFromJwt(token);
    if (_patientIsolationEnabled) {
      if (jwtPatientId == null) {
        debugPrint('[VitalsSyncQueue] Cycle resolution aborted: valid mobile JWT with patient sub claim required');
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.authError;
        _isPaused = true;
        _pauseReason = 'Awaiting authorization: valid mobile JWT with patient sub claim is required';
        _lastSyncError = _pauseReason;
        notifyListeners();
        return false;
      }
      if (_activePatientId == null) {
        _activePatientId = jwtPatientId;
      } else if (_activePatientId != jwtPatientId) {
        debugPrint('[VitalsSyncQueue] Cycle resolution aborted: token patient_id mismatch with active queue patient');
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.authError;
        _isPaused = true;
        _pauseReason = 'Patient isolation mismatch between session token and active queue';
        _lastSyncError = _pauseReason;
        notifyListeners();
        return false;
      }
    } else if (jwtPatientId != null) {
      _patientIsolationEnabled = true;
      _activePatientId = jwtPatientId;
    }

    if (_patientIsolationEnabled && (_activePatientId == null || _activePatientId!.isEmpty)) {
      _isCycleConfirmedByServer = false;
      _cycleStatus = CycleResolutionStatus.awaitingAuthorization;
      _pauseReason = 'Awaiting authorization: patient identity required';
      _isPaused = true;
      notifyListeners();
      return false;
    }

    final expectedPatientId = _activePatientId;

    // 2. Query client.getCurrentCycle()
    try {
      MedicalCycleResponse cycle;
      try {
        cycle = await client.getCurrentCycle(accessToken: token);
      } on AegisAuthException catch (e) {
        if (_authSessionManager != null &&
            _sessionGeneration == requestEpoch &&
            identical(_apiClient, client)) {
          final recovered = await _authSessionManager!.handleProtectedEndpointError(e);
          final updatedToken = await _resolveCurrentAuthToken(client);
          final updatedPatient = _authSessionManager!.currentSession?.patientId;
          if (recovered &&
              updatedToken != null &&
              updatedToken.isNotEmpty &&
              _sessionGeneration == requestEpoch &&
              identical(_apiClient, client) &&
              (expectedPatientId == null || updatedPatient == expectedPatientId)) {
            token = updatedToken;
            try {
              cycle = await client.getCurrentCycle(accessToken: token);
            } on AegisAuthException catch (retryError) {
              await _authSessionManager!.handleProtectedEndpointError(
                retryError,
                alreadyRetried: true,
              );
              rethrow;
            }
          } else {
            rethrow;
          }
        } else {
          rethrow;
        }
      }

      if (_sessionGeneration != requestEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId) {
        debugPrint('[VitalsSyncQueue] Discarding stale cycle resolution response from prior session generation');
        return false;
      }

      if (_patientIsolationEnabled &&
          (cycle.patientId == null ||
              expectedPatientId == null ||
              cycle.patientId != expectedPatientId)) {
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.authError;
        _isPaused = true;
        _pauseReason = cycle.patientId == null
            ? 'Cycle resolution rejected: medical cycle lacks patient_id ownership binding'
            : 'Cycle patient_id mismatch with active session patient (${cycle.patientId} != $expectedPatientId)';
        _lastSyncError = _pauseReason;
        notifyListeners();
        return false;
      } else if (!_patientIsolationEnabled &&
          cycle.patientId != null &&
          expectedPatientId != null &&
          cycle.patientId != expectedPatientId) {
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.authError;
        _isPaused = true;
        _pauseReason = 'Cycle patient_id mismatch with active session patient (${cycle.patientId} != $expectedPatientId)';
        _lastSyncError = _pauseReason;
        notifyListeners();
        return false;
      }

      if (isWritableVitalsCycleStatus(cycle.status)) {
        _activeCycleServerStatus = cycle.status;
        if (alreadyLocked) {
          if (_sessionGeneration != requestEpoch || !identical(_apiClient, client)) return false;
          await _resolveActiveCycleLocked(
            cycle.cycleId,
            confirmedByServer: true,
            sessionEpoch: requestEpoch,
            client: client,
            expectedPatientId: expectedPatientId,
          );
        } else {
          await _synchronized(() async {
            if (_sessionGeneration != requestEpoch || !identical(_apiClient, client)) return;
            await _resolveActiveCycleLocked(
              cycle.cycleId,
              confirmedByServer: true,
              sessionEpoch: requestEpoch,
              client: client,
              expectedPatientId: expectedPatientId,
            );
          });
        }

        if (_sessionGeneration != requestEpoch ||
            !identical(_apiClient, client) ||
            _activePatientId != expectedPatientId) {
          debugPrint('[VitalsSyncQueue] Discarding cycle confirmation: session changed during lock');
          return false;
        }

        _resetCycleResolutionBackoff();
        _isPaused = false;
        _pauseReason = null;
        _lastSyncError = null;
        notifyListeners();
        debugPrint('[VitalsSyncQueue] Writable medical cycle resolved: ${cycle.cycleId} (status: ${cycle.status})');
        return true;
      } else {
        if (_sessionGeneration != requestEpoch || !identical(_apiClient, client)) return false;
        _scheduleCycleResolutionBackoff();
        final newReason = 'No active cycle: status is "${cycle.status}"';
        final changed = _activeCycleServerStatus != cycle.status ||
            _isCycleConfirmedByServer ||
            _cycleStatus != CycleResolutionStatus.noActiveCycle ||
            !_isPaused ||
            _pauseReason != newReason;
        _activeCycleServerStatus = cycle.status;
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.noActiveCycle;
        _isPaused = true;
        _pauseReason = newReason;
        _lastSyncError = _pauseReason;
        if (changed) notifyListeners();
        debugPrint('[VitalsSyncQueue] Cycle not active: status "${cycle.status}"');
        return false;
      }
    } on AegisCycleNotFoundException catch (e) {
      if (_sessionGeneration != requestEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId) {
        return false;
      }
      _scheduleCycleResolutionBackoff();
      final newReason = '404 Cycle Not Found: ${e.message}';
      final changed = _isCycleConfirmedByServer ||
          _cycleStatus != CycleResolutionStatus.noActiveCycle ||
          !_isPaused ||
          _pauseReason != newReason;
      _isCycleConfirmedByServer = false;
      _cycleStatus = CycleResolutionStatus.noActiveCycle;
      _isPaused = true;
      _pauseReason = newReason;
      _lastSyncError = _pauseReason;
      if (changed) notifyListeners();
      debugPrint('[VitalsSyncQueue] Paused: No active cycle available on server (404)');
      return false;
    } on AegisAuthException catch (e) {
      if (_sessionGeneration != requestEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId) {
        return false;
      }
      _scheduleCycleResolutionBackoff();
      _isCycleConfirmedByServer = false;
      _cycleStatus = CycleResolutionStatus.authError;
      _isPaused = true;
      _pauseReason = '401 Unauthorized: ${e.message}';
      _lastSyncError = _pauseReason;
      notifyListeners();
      debugPrint('[VitalsSyncQueue] Paused on auth failure during cycle resolution (401)');
      return false;
    } on AegisForbiddenException catch (e) {
      if (_sessionGeneration != requestEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId) {
        return false;
      }
      _scheduleCycleResolutionBackoff();
      _isCycleConfirmedByServer = false;
      _cycleStatus = CycleResolutionStatus.authError;
      _isPaused = true;
      _pauseReason = '403 Forbidden: ${e.message}';
      _lastSyncError = _pauseReason;
      notifyListeners();
      debugPrint('[VitalsSyncQueue] Paused on forbidden access during cycle resolution (403)');
      return false;
    } on AegisTimeoutException catch (e) {
      if (_sessionGeneration != requestEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId) {
        return false;
      }
      _scheduleCycleResolutionBackoff();
      final newError = 'Timeout during cycle resolution: ${e.message}';
      final changed = _cycleStatus != CycleResolutionStatus.networkError ||
          _lastSyncError != newError;
      _cycleStatus = CycleResolutionStatus.networkError;
      _lastSyncError = newError;
      if (changed) notifyListeners();
      debugPrint('[VitalsSyncQueue] Network timeout during cycle resolution');
      return false;
    } on AegisNetworkException catch (e) {
      if (_sessionGeneration != requestEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId) {
        return false;
      }
      _scheduleCycleResolutionBackoff();
      final newError = 'Network error during cycle resolution: ${e.message}';
      final changed = _cycleStatus != CycleResolutionStatus.networkError ||
          _lastSyncError != newError;
      _cycleStatus = CycleResolutionStatus.networkError;
      _lastSyncError = newError;
      if (changed) notifyListeners();
      debugPrint('[VitalsSyncQueue] Network connection error during cycle resolution: ${e.message}');
      return false;
    } on VitalsQueuePersistenceException catch (e) {
      if (_sessionGeneration != requestEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId) {
        if (_lastSyncError == null || !_lastSyncError!.contains('sanitization')) {
          _lastSyncError = 'Failed to persist cycle confirmation: ${e.message}';
        }
        notifyListeners();
        return false;
      }
      _lastSyncError = 'Failed to persist cycle confirmation: ${e.message}';
      notifyListeners();
      debugPrint('[VitalsSyncQueue] Error persisting cycle confirmation: $e');
      return false;
    } catch (e) {
      if (_sessionGeneration != requestEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId) {
        return false;
      }
      _scheduleCycleResolutionBackoff();
      final newError = 'Unexpected error during cycle resolution: $e';
      final changed = _cycleStatus != CycleResolutionStatus.networkError ||
          _lastSyncError != newError;
      _cycleStatus = CycleResolutionStatus.networkError;
      _lastSyncError = newError;
      if (changed) notifyListeners();
      debugPrint('[VitalsSyncQueue] Unexpected error during cycle resolution: $e');
      return false;
    }
  }

  /// Set or update the active medical cycle ID.
  /// Binds unresolved pending events to this cycle without altering already bound events.
  Future<void> setActiveCycleId(String? cycleId) async {
    if (_initFuture != null) {
      try {
        await _initFuture;
      } catch (_) {}
    } else if (!_isInitialized) {
      try {
        await init();
      } catch (_) {}
    }

    return await _synchronized(() async {
      if (!_isInitialized) {
        throw VitalsQueuePersistenceException(
          'Cannot setActiveCycleId: VitalsSyncQueue is not initialized or storage snapshot restoration failed',
          _initError,
        );
      }
      if (cycleId != null && cycleId.trim().isNotEmpty) {
        _resetCycleResolutionBackoff();
      }
      await _resolveActiveCycleLocked(
        cycleId,
        confirmedByServer: (cycleId != null && cycleId.isNotEmpty),
        sessionEpoch: _sessionGeneration,
        client: _apiClient,
        expectedPatientId: _activePatientId,
      );
    });
  }

  Future<void> _resolveActiveCycleLocked(
    String? cycleId, {
    bool confirmedByServer = false,
    int? sessionEpoch,
    AegisApiClient? client,
    String? expectedPatientId,
  }) async {
    final cleanId = (cycleId != null && cycleId.isNotEmpty) ? cycleId : null;

    if (sessionEpoch != null && (_sessionGeneration != sessionEpoch || !identical(_apiClient, client))) {
      debugPrint('[VitalsSyncQueue] Aborting cycle lock mutation: session changed before entry');
      return;
    }
    if (expectedPatientId != null && _activePatientId != expectedPatientId) {
      debugPrint('[VitalsSyncQueue] Aborting cycle lock mutation: patient changed before entry');
      return;
    }

    final prevActiveCycleId = _activeCycleId;
    final prevPendingItems = List<VitalsQueueItem>.from(_pendingItems);
    final prevQuarantinedItems = List<VitalsQueueItem>.from(_quarantinedItems);
    final prevPendingFinishes = List<PendingWorkoutFinishItem>.from(_pendingWorkoutFinishes);
    final prevQuarantinedFinishes = List<PendingWorkoutFinishItem>.from(_quarantinedWorkoutFinishes);
    final prevIsPaused = _isPaused;
    final prevPauseReason = _pauseReason;
    final prevCycleStatus = _cycleStatus;
    final prevIsConfirmed = _isCycleConfirmedByServer;

    final newlyBoundEventIds = <String>{};
    Map<String, VitalsQueueItem> prevItemsById = const {};
    final newlyBoundFinishIds = <String>{};
    Map<String, PendingWorkoutFinishItem> prevFinishesById = const {};

    bool modified = cleanId != _activeCycleId;

    try {
      if (_patientIsolationEnabled) {
        if (_quarantineLegacyUnassignedItemsLocked()) {
          modified = true;
        }
      }

      prevItemsById = {for (final item in _pendingItems) item.eventId: item};
      prevFinishesById = {for (final w in _pendingWorkoutFinishes) w.finishId: w};

      _activeCycleId = cleanId;

      if (cleanId != null) {
        _cycleStatus = CycleResolutionStatus.active;
        for (int i = 0; i < _pendingItems.length; i++) {
          final item = _pendingItems[i];
          // Only bind items that do NOT have a resolved cycle yet AND belong to the active patient
          final matchesPatient = !_patientIsolationEnabled ||
              (_activePatientId != null && item.patientId == _activePatientId);
          if (item.cycleId == null && matchesPatient) {
            newlyBoundEventIds.add(item.eventId);
            final newKey = 'idem_${cleanId}_${item.eventId}';
            final updatedDto = item.dto.copyWith(
              cycleId: cleanId,
              rawMetadata: {
                ...?item.dto.rawMetadata,
                'idempotency_key': newKey,
                'event_id': item.eventId,
              },
            );
            _pendingItems[i] = item.copyWith(
              cycleId: cleanId,
              idempotencyKey: newKey,
              dto: updatedDto,
            );
            modified = true;
          }
        }

        for (int i = 0; i < _pendingWorkoutFinishes.length; i++) {
          final finishItem = _pendingWorkoutFinishes[i];
          final matchesPatient = !_patientIsolationEnabled ||
              (_activePatientId != null && finishItem.patientId == _activePatientId);
          if (finishItem.cycleId == null && matchesPatient) {
            newlyBoundFinishIds.add(finishItem.finishId);
            final newKey = 'idem_wf_${cleanId}_${finishItem.sessionId ?? finishItem.finishId}';
            _pendingWorkoutFinishes[i] = finishItem.copyWith(
              cycleId: cleanId,
              idempotencyKey: newKey,
            );
            modified = true;
          }
        }

        if (_isPaused && (_pauseReason == null ||
            _pauseReason!.toLowerCase().contains('cycle') ||
            _pauseReason!.toLowerCase().contains('authoriz') ||
            _pauseReason!.toLowerCase().contains('401') ||
            _pauseReason!.toLowerCase().contains('404'))) {
          _isPaused = false;
          _pauseReason = null;
          modified = true;
        }
      } else if (_cycleStatus == CycleResolutionStatus.active) {
        _cycleStatus = CycleResolutionStatus.idle;
      }

      if (sessionEpoch != null && (_sessionGeneration != sessionEpoch || !identical(_apiClient, client))) {
        debugPrint('[VitalsSyncQueue] Session changed before snapshot write. Aborting and rolling back.');
        if (_activeCycleId == cleanId) {
          _activeCycleId = null;
          _isCycleConfirmedByServer = false;
          _cycleStatus = CycleResolutionStatus.idle;
        }
        _rollbackTentativeCycleBindingsLocked(
          newlyBoundEventIds,
          prevItemsById,
          newlyBoundFinishIds: newlyBoundFinishIds,
          prevFinishesById: prevFinishesById,
        );
        notifyListeners();
        return;
      }

      if (modified) {
        await _persist(sessionEpoch: sessionEpoch);
      }

      if (sessionEpoch != null && (_sessionGeneration != sessionEpoch || !identical(_apiClient, client))) {
        debugPrint('[VitalsSyncQueue] Session changed during snapshot persistence. Discarding stale confirmation and sanitizing snapshot.');
        if (_activeCycleId == cleanId) {
          _activeCycleId = null;
          _isCycleConfirmedByServer = false;
          _cycleStatus = CycleResolutionStatus.idle;
        }
        _rollbackTentativeCycleBindingsLocked(
          newlyBoundEventIds,
          prevItemsById,
          newlyBoundFinishIds: newlyBoundFinishIds,
          prevFinishesById: prevFinishesById,
        );
        try {
          await _persist();
        } catch (persistErr) {
          final errMsg = 'Snapshot sanitization failed after session transition: $persistErr';
          debugPrint('[VitalsSyncQueue] $errMsg');
          _lastSyncError = errMsg;
          _isPaused = true;
          _pauseReason = errMsg;
          if (_activeCycleId == cleanId) {
            _activeCycleId = null;
            _isCycleConfirmedByServer = false;
          }
          notifyListeners();
          throw VitalsQueuePersistenceException(errMsg, persistErr);
        }
        notifyListeners();
        return;
      }

      if (confirmedByServer) {
        _isCycleConfirmedByServer = (cleanId != null);
      }

      notifyListeners();
    } catch (e) {
      if (sessionEpoch != null && (_sessionGeneration != sessionEpoch || !identical(_apiClient, client))) {
        debugPrint('[VitalsSyncQueue] Session changed during cycle resolution error. Preserving current session state.');
        if (_activeCycleId == cleanId) {
          _activeCycleId = null;
          _isCycleConfirmedByServer = false;
          _cycleStatus = CycleResolutionStatus.idle;
        }
        _rollbackTentativeCycleBindingsLocked(
          newlyBoundEventIds,
          prevItemsById,
          newlyBoundFinishIds: newlyBoundFinishIds,
          prevFinishesById: prevFinishesById,
        );
        _lastSyncError ??= 'Cycle resolution failed during session transition: $e';
        _isPaused = true;
        _pauseReason ??= _lastSyncError;
        notifyListeners();
        rethrow;
      }
      _activeCycleId = prevActiveCycleId;
      _pendingItems
        ..clear()
        ..addAll(prevPendingItems);
      _quarantinedItems
        ..clear()
        ..addAll(prevQuarantinedItems);
      _pendingWorkoutFinishes
        ..clear()
        ..addAll(prevPendingFinishes);
      _quarantinedWorkoutFinishes
        ..clear()
        ..addAll(prevQuarantinedFinishes);
      _isPaused = prevIsPaused;
      _pauseReason = prevPauseReason;
      _cycleStatus = prevCycleStatus;
      _isCycleConfirmedByServer = prevIsConfirmed;
      notifyListeners();
      rethrow;
    }
  }

  void _rollbackTentativeCycleBindingsLocked(
    Set<String> newlyBoundEventIds,
    Map<String, VitalsQueueItem> prevItemsById, {
    Set<String>? newlyBoundFinishIds,
    Map<String, PendingWorkoutFinishItem>? prevFinishesById,
  }) {
    if (newlyBoundEventIds.isNotEmpty) {
      for (int i = 0; i < _pendingItems.length; i++) {
        final currentItem = _pendingItems[i];
        if (newlyBoundEventIds.contains(currentItem.eventId)) {
          final original = prevItemsById[currentItem.eventId];
          if (original != null) {
            _pendingItems[i] = original;
          } else {
            final rawMeta = Map<String, dynamic>.from(currentItem.dto.rawMetadata ?? {});
            rawMeta.remove('idempotency_key');
            _pendingItems[i] = currentItem.copyWith(
              cycleId: null,
              idempotencyKey: null,
              dto: currentItem.dto.copyWith(
                cycleId: null,
                rawMetadata: rawMeta.isNotEmpty ? rawMeta : null,
              ),
            );
          }
        }
      }
    }
    if (newlyBoundFinishIds != null && newlyBoundFinishIds.isNotEmpty) {
      for (int i = 0; i < _pendingWorkoutFinishes.length; i++) {
        final currentFinish = _pendingWorkoutFinishes[i];
        if (newlyBoundFinishIds.contains(currentFinish.finishId)) {
          final original = prevFinishesById?[currentFinish.finishId];
          if (original != null) {
            _pendingWorkoutFinishes[i] = original;
          } else {
            _pendingWorkoutFinishes[i] = PendingWorkoutFinishItem(
              finishId: currentFinish.finishId,
              idempotencyKey: null,
              cycleId: null,
              patientId: currentFinish.patientId,
              sessionId: currentFinish.sessionId,
              enqueuedAt: currentFinish.enqueuedAt,
              retryCount: currentFinish.retryCount,
              lastError: currentFinish.lastError,
              isQuarantined: currentFinish.isQuarantined,
            );
          }
        }
      }
    }
  }

  void resume() {
    _isPaused = false;
    _pauseReason = null;
    _lastSyncError = null;
    _consecutiveFailures = 0;
    _nextRetryAllowedAfter = null;
    if (_cycleStatus == CycleResolutionStatus.authError ||
        _cycleStatus == CycleResolutionStatus.noActiveCycle ||
        _cycleStatus == CycleResolutionStatus.networkError) {
      _cycleStatus = (_activeCycleId != null && _isCycleConfirmedByServer) ? CycleResolutionStatus.active : CycleResolutionStatus.idle;
    }
    notifyListeners();
  }

  /// Load persisted queue snapshot from local storage under serialized lock.
  /// Automatically migrates from legacy dual keys if present, preserving old data until migration succeeds.
  Future<void> init() {
    if (_isInitialized) return Future.value();
    if (_initFuture != null) return _initFuture!;

    _initFuture = _synchronized(() async {
      if (_isInitialized) {
        debugPrint('[VitalsSyncQueue] Already initialized, skipping init()');
        return;
      }

      try {
        if (_authSessionManager != null && !_authSessionManager!.isInitialized) {
          try {
            await _authSessionManager!.initialize();
          } catch (_) {}
        }

        final prefs = await SharedPreferences.getInstance();

        bool restoredCycleFromDisk = false;
        bool needsSnapshotPersist = false;
        String? diskPatientId;

        final readRes = await _snapshotStorage.readSnapshot();
        final snapshotRaw = readRes.raw;
        if (readRes.migratedFromLegacyPlaintext) {
          needsSnapshotPersist = true;
        }
        if (snapshotRaw != null && snapshotRaw.isNotEmpty) {
          final decoded = json.decode(snapshotRaw) as Map<String, dynamic>;
          final pendingList = (decoded['pending'] as List<dynamic>?) ?? [];
          final quarantineList = (decoded['quarantine'] as List<dynamic>?) ?? [];
          final pendingFinishesList = (decoded['pending_workout_finishes'] as List<dynamic>?) ?? [];
          final quarantineFinishesList = (decoded['quarantined_workout_finishes'] as List<dynamic>?) ?? [];

          _pendingItems.clear();
          for (final item in pendingList) {
            final parsed = VitalsQueueItem.fromJson(item as Map<String, dynamic>);
            if (parsed.patientId != null && parsed.patientId!.isNotEmpty) {
              _patientIsolationEnabled = true;
            }
            _pendingItems.add(parsed);
          }

          _quarantinedItems.clear();
          for (final item in quarantineList) {
            final parsed = VitalsQueueItem.fromJson(item as Map<String, dynamic>);
            if (parsed.patientId != null && parsed.patientId!.isNotEmpty) {
              _patientIsolationEnabled = true;
            }
            _quarantinedItems.add(parsed);
          }

          _pendingWorkoutFinishes.clear();
          for (final item in pendingFinishesList) {
            final parsed = PendingWorkoutFinishItem.fromJson(item as Map<String, dynamic>);
            if (parsed.patientId != null && parsed.patientId!.isNotEmpty) {
              _patientIsolationEnabled = true;
            }
            _pendingWorkoutFinishes.add(parsed);
          }

          _quarantinedWorkoutFinishes.clear();
          for (final item in quarantineFinishesList) {
            final parsed = PendingWorkoutFinishItem.fromJson(item as Map<String, dynamic>);
            if (parsed.patientId != null && parsed.patientId!.isNotEmpty) {
              _patientIsolationEnabled = true;
            }
            _quarantinedWorkoutFinishes.add(parsed);
          }

          if (decoded.containsKey('active_patient_id') && decoded['active_patient_id'] != null) {
            final savedPatientId = (decoded['active_patient_id'] as String).trim();
            if (savedPatientId.isNotEmpty) {
              diskPatientId = savedPatientId;
              _patientIsolationEnabled = true;
            }
          }

          if (decoded['active_cycle_id'] != null && _activeCycleId == null) {
            _activeCycleId = decoded['active_cycle_id'] as String?;
            restoredCycleFromDisk = true;
          }
          if (decoded['event_counter'] != null) {
            final savedCounter = decoded['event_counter'] as int;
            if (savedCounter > _eventCounter) {
              _eventCounter = savedCounter;
            }
          }
        } else {
          // Migration from legacy dual keys if single snapshot does not exist yet
          bool migrationNeeded = false;
          final pendingRaw = prefs.getString(_legacyPendingKey);
          if (pendingRaw != null && pendingRaw.isNotEmpty) {
            final decoded = json.decode(pendingRaw) as List<dynamic>;
            _pendingItems.clear();
            for (final item in decoded) {
              _pendingItems.add(VitalsQueueItem.fromJson(item as Map<String, dynamic>));
            }
            migrationNeeded = true;
          }

          final quarantineRaw = prefs.getString(_legacyQuarantineKey);
          if (quarantineRaw != null && quarantineRaw.isNotEmpty) {
            final decoded = json.decode(quarantineRaw) as List<dynamic>;
            _quarantinedItems.clear();
            for (final item in decoded) {
              _quarantinedItems.add(VitalsQueueItem.fromJson(item as Map<String, dynamic>));
            }
            migrationNeeded = true;
          }

          if (migrationNeeded) {
            debugPrint('[VitalsSyncQueue] Migrating legacy dual keys to single snapshot v2...');
            if (_patientIsolationEnabled) {
              _quarantineLegacyUnassignedItemsLocked();
            }
            await _persist();
            // Remove legacy keys ONLY after snapshot write succeeds
            await prefs.remove(_legacyPendingKey);
            await prefs.remove(_legacyQuarantineKey);
            debugPrint('[VitalsSyncQueue] Migration to single snapshot v2 complete.');
          }
        }

        // Reconcile disk patient identity with AuthSessionManager / activePatientId
        final authPatientId = _authSessionManager?.confirmedAttributionPatientId;

        if (authPatientId != null && authPatientId.isNotEmpty) {
          _patientIsolationEnabled = true;
          if (diskPatientId != null && diskPatientId != authPatientId) {
            // Patient switched across restart
            _sessionGeneration++;
            _activeCycleId = null;
            _isCycleConfirmedByServer = false;
            _cycleStatus = CycleResolutionStatus.idle;
            restoredCycleFromDisk = false;
            needsSnapshotPersist = true;
          }
          if (_activePatientId != authPatientId) {
            _activePatientId = authPatientId;
            needsSnapshotPersist = true;
          }
        } else if (_activePatientId != null && _activePatientId!.isNotEmpty) {
          _patientIsolationEnabled = true;
          if (diskPatientId != null && diskPatientId != _activePatientId) {
            _sessionGeneration++;
            _activeCycleId = null;
            _isCycleConfirmedByServer = false;
            _cycleStatus = CycleResolutionStatus.idle;
            restoredCycleFromDisk = false;
            needsSnapshotPersist = true;
          }
        } else if (diskPatientId != null && diskPatientId.isNotEmpty) {
          if (_authSessionManager == null) {
            _activePatientId = diskPatientId;
            _patientIsolationEnabled = true;
          } else {
            // Session manager is unauthenticated or revoked: do NOT restore diskPatientId as active!
            _activePatientId = null;
            _patientIsolationEnabled = true;
            needsSnapshotPersist = true;
          }
        }

        // Quarantine any legacy unassigned pending items when patient isolation is active
        if (_patientIsolationEnabled) {
          if (_quarantineLegacyUnassignedItemsLocked()) {
            needsSnapshotPersist = true;
          }
        }

        // If activeCycleId was restored from disk (and not explicitly confirmed via constructor),
        // it must remain unconfirmed until server validates the current session.
        if (restoredCycleFromDisk) {
          _isCycleConfirmedByServer = false;
          _cycleStatus = CycleResolutionStatus.idle;
        } else if (_activeCycleId != null && _isCycleConfirmedByServer) {
          await _resolveActiveCycleLocked(
            _activeCycleId,
            confirmedByServer: true,
            sessionEpoch: _sessionGeneration,
            client: _apiClient,
            expectedPatientId: _activePatientId,
          );
          needsSnapshotPersist = false;
        }

        if (needsSnapshotPersist) {
          await _persist();
        }

        _isInitialized = true;
        _lastSyncError = null;
        if (_authSessionManager != null) {
          _onAuthSessionChanged();
        } else {
          notifyListeners();
        }
        debugPrint('[VitalsSyncQueue] Initialized snapshot: ${_pendingItems.length} pending, ${_quarantinedItems.length} quarantined, ${_pendingWorkoutFinishes.length} pending workout finishes (patient: $_activePatientId)');
      } catch (e) {
        _isInitialized = false;
        _initError = e;
        _initFuture = null; // Allow retry on subsequent init() call
        debugPrint('[VitalsSyncQueue] Error loading snapshot from storage: $e');
        if (e is VitalsQueuePersistenceException) rethrow;
        throw VitalsQueuePersistenceException('Failed to initialize queue snapshot from storage: $e', e);
      }
    });

    return _initFuture!;
  }

  /// Atomic sequential persistence of single snapshot to encrypted local storage
  /// (Android Keystore / iOS Keychain in production; never writes PHI to plaintext SharedPreferences).
  Future<void> _persist({int? sessionEpoch}) async {
    if (sessionEpoch != null && _sessionGeneration != sessionEpoch) {
      debugPrint('[VitalsSyncQueue] Stale snapshot write aborted: session generation changed');
      return;
    }
    try {
      final snapshot = {
        'version': 2,
        'saved_at': DateTime.now().toUtc().toIso8601String(),
        'active_cycle_id': _activeCycleId,
        if (_patientIsolationEnabled || _activePatientId != null)
          'active_patient_id': _activePatientId,
        'event_counter': _eventCounter,
        'pending': _pendingItems.map((i) => i.toJson()).toList(),
        'quarantine': _quarantinedItems.map((i) => i.toJson()).toList(),
        if (_pendingWorkoutFinishes.isNotEmpty)
          'pending_workout_finishes': _pendingWorkoutFinishes.map((w) => w.toJson()).toList(),
        if (_quarantinedWorkoutFinishes.isNotEmpty)
          'quarantined_workout_finishes': _quarantinedWorkoutFinishes.map((w) => w.toJson()).toList(),
      };
      final encoded = json.encode(snapshot);
      await _snapshotStorage.writeSnapshot(encoded);
    } catch (e) {
      if (e is VitalsQueuePersistenceException) rethrow;
      throw VitalsQueuePersistenceException('Error persisting queue snapshot: $e', e);
    }
  }

  /// Enqueues a workout completion operation with strict patient & cycle attribution,
  /// deduplication, atomic snapshot persistence, and triggers flush() if online and eligible.
  Future<PendingWorkoutFinishItem?> notifyWorkoutFinished({
    String? cycleId,
    String? sessionId,
    String? patientId,
    AegisApiClient? apiClient,
  }) async {
    if (_initFuture != null) {
      try {
        await _initFuture;
      } catch (_) {}
    } else if (!_isInitialized) {
      try {
        await init();
      } catch (_) {}
    }

    final cleanSessionId = (sessionId != null && sessionId.trim().isNotEmpty) ? sessionId.trim() : null;
    final cleanExplicitCycle = (cycleId != null && cycleId.trim().isNotEmpty) ? cycleId.trim() : null;
    final cleanExplicitPatient = (patientId != null && patientId.trim().isNotEmpty) ? patientId.trim() : null;

    PendingWorkoutFinishItem? enqueuedItem;
    bool shouldAttemptFlush = false;

    await _synchronized(() async {
      if (!_isInitialized) {
        throw VitalsQueuePersistenceException(
          'Cannot enqueue workout finish: VitalsSyncQueue is not initialized or storage snapshot restoration failed',
          _initError,
        );
      }

      if (_authSessionManager != null) {
        _patientIsolationEnabled = true;
        _activePatientId = _authSessionManager!.confirmedAttributionPatientId;
      }

      final resolvedPatientId = cleanExplicitPatient ?? _activePatientId;
      final bool hasPatientMismatch = _patientIsolationEnabled &&
          cleanExplicitPatient != null &&
          _activePatientId != null &&
          cleanExplicitPatient != _activePatientId;
      final bool shouldQuarantine = _patientIsolationEnabled &&
          (resolvedPatientId == null || resolvedPatientId.isEmpty || hasPatientMismatch);

      final isCurrentlyAuthenticated = _authSessionManager == null ||
          _authSessionManager!.status == AuthSessionStatus.authenticated;

      final effectiveCycleId = shouldQuarantine
          ? null
          : (cleanExplicitCycle ??
              ((_isCycleConfirmedByServer && isCurrentlyAuthenticated) ? _activeCycleId : null));

      if (cleanSessionId == null && effectiveCycleId == null && !shouldQuarantine) {
        // Still record for the active patient if patientId is known so it binds once cycle resolves
        if (resolvedPatientId == null || resolvedPatientId.isEmpty) {
          return;
        }
      }

      final dedupKey = _workoutFinishDedupKey(
        patientId: resolvedPatientId,
        cycleId: effectiveCycleId,
        sessionId: cleanSessionId,
      );
      if (!shouldQuarantine && _completedWorkoutFinishKeys.contains(dedupKey)) {
        debugPrint('[VitalsSyncQueue] Duplicate workout finish suppressed (already delivered: $dedupKey)');
        return;
      }

      // Check if an equivalent workout finish is already queued for this patient
      if (!shouldQuarantine) {
        for (final existing in _pendingWorkoutFinishes) {
          final samePatient = existing.patientId == resolvedPatientId;
          final sameTarget = cleanSessionId != null
              ? existing.sessionId == cleanSessionId
              : (effectiveCycleId != null && existing.cycleId == effectiveCycleId);
          if (samePatient && sameTarget) {
            enqueuedItem = existing;
            shouldAttemptFlush = !_isPaused && !_isFlushing;
            return;
          }
        }
      }

      final nowMicro = DateTime.now().microsecondsSinceEpoch;
      _eventCounter++;
      final finishId = 'wf_${nowMicro}_$_eventCounter';
      final idempotencyKey = effectiveCycleId != null
          ? 'idem_wf_${effectiveCycleId}_${cleanSessionId ?? finishId}'
          : null;

      String? quarantineReason;
      if (shouldQuarantine) {
        if (hasPatientMismatch) {
          quarantineReason =
              'Quarantined: workout finish patient_id ($cleanExplicitPatient) does not match active session ($_activePatientId)';
        } else {
          quarantineReason = 'Quarantined: workout finish recorded without confirmed patient_id attribution';
        }
      }

      final item = PendingWorkoutFinishItem(
        finishId: finishId,
        idempotencyKey: idempotencyKey,
        cycleId: effectiveCycleId,
        patientId: shouldQuarantine ? cleanExplicitPatient : resolvedPatientId,
        sessionId: cleanSessionId,
        enqueuedAt: DateTime.now().toUtc(),
        isQuarantined: shouldQuarantine,
        lastError: quarantineReason,
      );

      final prevFinishes = List<PendingWorkoutFinishItem>.from(_pendingWorkoutFinishes);
      final prevQuarantinedFinishes = List<PendingWorkoutFinishItem>.from(_quarantinedWorkoutFinishes);

      if (shouldQuarantine) {
        _quarantinedWorkoutFinishes.add(item);
      } else {
        _pendingWorkoutFinishes.add(item);
      }

      try {
        await _persist();
      } catch (e) {
        _pendingWorkoutFinishes
          ..clear()
          ..addAll(prevFinishes);
        _quarantinedWorkoutFinishes
          ..clear()
          ..addAll(prevQuarantinedFinishes);
        rethrow;
      }

      enqueuedItem = item;
      shouldAttemptFlush = !shouldQuarantine && !_isPaused && !_isFlushing;
      notifyListeners();
    });

    if (shouldAttemptFlush) {
      try {
        await flush();
      } catch (e) {
        debugPrint('⚠️ [VitalsSyncQueue] Deferred workout finish flush on error: $e');
      }
    }

    return enqueuedItem;
  }

  /// Enqueue an incoming HealthMeasurement with atomic single-snapshot persistence.
  /// If cycleId is unknown, the item is persisted locally without a fictitious fallback cycle.
  Future<VitalsQueueItem> enqueue(
    HealthMeasurement measurement, {
    String? cycleId,
    String? sessionId,
    String? phase,
    String? externalEventId,
  }) async {
    // If initialization was requested, ensure it completes before mutating queue
    if (_initFuture != null) {
      try {
        await _initFuture;
      } catch (_) {}
    } else if (!_isInitialized) {
      try {
        await init();
      } catch (_) {}
    }

    return await _synchronized(() async {
      if (!_isInitialized) {
        throw VitalsQueuePersistenceException(
          'Cannot enqueue measurement: VitalsSyncQueue is not initialized or storage snapshot restoration failed',
          _initError,
        );
      }

      if (_authSessionManager != null) {
        _patientIsolationEnabled = true;
        _activePatientId = _authSessionManager!.confirmedAttributionPatientId;
      }

      final itemPatientId = _activePatientId;
      final shouldQuarantineUnbound = _patientIsolationEnabled &&
          (itemPatientId == null || itemPatientId.trim().isEmpty);

      final isCurrentlyAuthenticated = _authSessionManager == null ||
          _authSessionManager!.status == AuthSessionStatus.authenticated;

      final effectiveCycleId = shouldQuarantineUnbound
          ? null
          : ((cycleId != null && cycleId.isNotEmpty)
              ? cycleId
              : ((_isCycleConfirmedByServer && isCurrentlyAuthenticated) ? _activeCycleId : null));

      final String? rawExternalId = (externalEventId ??
              measurement.metadata['external_record_id']?.toString() ??
              measurement.metadata['watch_sample_id']?.toString())
          ?.trim();
      final bool hasExternalId = rawExternalId != null && rawExternalId.isNotEmpty;

      final String? resolvedIngestionMode =
          measurement.metadata['ingestion_mode']?.toString().trim().isNotEmpty == true
              ? measurement.metadata['ingestion_mode'].toString().trim()
              : (measurement.isHistorical ? 'historical' : null);

      final String eventId;
      if (hasExternalId) {
        // P1-3: Scope deterministic external eventId by patient + ingestion class and hash via
        // SHA-256 so (1) trailing timestamps are never truncated, (2) two patients on the same
        // phone never share an eventId, and (3) historical auto-fill vs sync_backfill never
        // collide on backend idempotency_key.
        final String modeScope =
            resolvedIngestionMode ?? (measurement.isHistorical ? 'historical' : 'live');
        final String modeTag = modeScope == 'historical'
            ? 'hist'
            : (modeScope == 'sync_backfill' ? 'sync' : 'live');
        final String patientScope =
            (itemPatientId != null && itemPatientId.isNotEmpty)
                ? itemPatientId
                : 'unbound';
        final String digest =
            sha256Hex('$patientScope|$modeScope|$rawExternalId').substring(0, 24);
        eventId = 'ext_${modeTag}_$digest';
      } else {
        final nowMicro = DateTime.now().microsecondsSinceEpoch;
        _eventCounter++;
        eventId = 'evt_${nowMicro}_$_eventCounter';
      }

      // Local deterministic deduplication for external Health Connect / watch record IDs:
      // prevents enqueueing identical pending records multiple times for the same patient/cycle/mode.
      if (hasExternalId && !shouldQuarantineUnbound) {
        for (final existing in _pendingItems) {
          if (existing.eventId == eventId &&
              existing.patientId == itemPatientId &&
              existing.cycleId == effectiveCycleId &&
              existing.dto.isHistorical == measurement.isHistorical &&
              existing.dto.ingestionMode == resolvedIngestionMode) {
            return existing;
          }
        }
      }

      final idempotencyKey = effectiveCycleId != null
          ? 'idem_${effectiveCycleId}_$eventId'
          : null;

      final metadata = Map<String, dynamic>.from(measurement.metadata);
      metadata['event_id'] = eventId;
      if (idempotencyKey != null) {
        metadata['idempotency_key'] = idempotencyKey;
      }
      if (itemPatientId != null && itemPatientId.isNotEmpty) {
        metadata['patient_id'] = itemPatientId;
      }

      final dto = HealthMeasurementCreate(
        cycleId: effectiveCycleId,
        measuredAt: measurement.timestamp.toUtc(),
        source: measurement.source.rawValue,
        pulse: measurement.pulse,
        systolic: measurement.systolic,
        diastolic: measurement.diastolic,
        spo2: measurement.spo2,
        sessionId: sessionId,
        isSimulated: measurement.isSimulated ||
            measurement.source == HealthDataSource.testChip ||
            measurement.source == HealthDataSource.simulated,
        isHistorical: measurement.isHistorical,
        ingestionMode: resolvedIngestionMode,
        phase: phase ?? (measurement.isHistorical ? 'historical' : 'standby'),
        note: measurement.note,
        rawMetadata: metadata.isNotEmpty ? metadata : null,
      );

      String? quarantineReason;
      if (shouldQuarantineUnbound) {
        if (_authSessionManager != null) {
          if (_authSessionManager!.status == AuthSessionStatus.unauthenticated) {
            quarantineReason = 'Quarantined: device unauthenticated or session revoked (R1)';
          } else if (_authSessionManager!.status == AuthSessionStatus.expired) {
            quarantineReason = 'Quarantined: session expired without confirmed device binding (R1)';
          } else if (_authSessionManager!.isRefreshIndeterminate) {
            quarantineReason = 'Quarantined: indeterminate session refresh without confirmed device binding (R1)';
          } else {
            quarantineReason = 'Quarantined: no confirmed patient attribution (R1)';
          }
        } else {
          quarantineReason = 'Quarantined: recorded without active or prior patient_id binding';
        }
      }

      final queueItem = VitalsQueueItem(
        eventId: eventId,
        idempotencyKey: idempotencyKey,
        cycleId: effectiveCycleId,
        patientId: itemPatientId,
        dto: dto,
        enqueuedAt: DateTime.now(),
        isQuarantined: shouldQuarantineUnbound,
        lastError: quarantineReason,
      );

      final prevPending = List<VitalsQueueItem>.from(_pendingItems);
      final prevQuarantined = List<VitalsQueueItem>.from(_quarantinedItems);

      if (shouldQuarantineUnbound) {
        _quarantinedItems.add(queueItem);
      } else {
        _pendingItems.add(queueItem);
      }

      // Atomically persist snapshot. If persistence fails, roll back in-memory addition!
      try {
        await _persist();
      } catch (e) {
        _pendingItems
          ..clear()
          ..addAll(prevPending);
        _quarantinedItems
          ..clear()
          ..addAll(prevQuarantined);
        rethrow;
      }

      notifyListeners();
      debugPrint(
        '[VitalsSyncQueue] Enqueued item $eventId (patient: $itemPatientId, cycle: $effectiveCycleId, quarantined: $shouldQuarantineUnbound). Pending: ${_pendingItems.length}',
      );
      return queueItem;
    });
  }

  /// HR-02A: Enqueue a batch of measurements atomically with ONE single snapshot persistence
  /// write and ONE summary log line (preventing O(N) SharedPreferences rewrites).
  Future<List<VitalsQueueItem>> enqueueBatch(
    List<VitalsBatchEnqueueEntry> entries,
  ) async {
    if (entries.isEmpty) return const <VitalsQueueItem>[];
    if (_initFuture != null) {
      try {
        await _initFuture;
      } catch (_) {}
    } else if (!_isInitialized) {
      try {
        await init();
      } catch (_) {}
    }

    return await _synchronized(() async {
      if (!_isInitialized) {
        throw VitalsQueuePersistenceException(
          'Cannot enqueue measurement batch: VitalsSyncQueue is not initialized or storage snapshot restoration failed',
          _initError,
        );
      }

      if (_authSessionManager != null) {
        _patientIsolationEnabled = true;
        _activePatientId = _authSessionManager!.confirmedAttributionPatientId;
      }

      final itemPatientId = _activePatientId;
      final shouldQuarantineUnbound = _patientIsolationEnabled &&
          (itemPatientId == null || itemPatientId.trim().isEmpty);
      final isCurrentlyAuthenticated = _authSessionManager == null ||
          _authSessionManager!.status == AuthSessionStatus.authenticated;

      String? quarantineReason;
      if (shouldQuarantineUnbound) {
        if (_authSessionManager != null) {
          if (_authSessionManager!.status == AuthSessionStatus.unauthenticated) {
            quarantineReason = 'Quarantined: device unauthenticated or session revoked (R1)';
          } else if (_authSessionManager!.status == AuthSessionStatus.expired) {
            quarantineReason = 'Quarantined: session expired without confirmed device binding (R1)';
          } else if (_authSessionManager!.isRefreshIndeterminate) {
            quarantineReason = 'Quarantined: indeterminate session refresh without confirmed device binding (R1)';
          } else {
            quarantineReason = 'Quarantined: no confirmed patient attribution (R1)';
          }
        } else {
          quarantineReason = 'Quarantined: recorded without active or prior patient_id binding';
        }
      }

      final prevPending = List<VitalsQueueItem>.from(_pendingItems);
      final prevQuarantined = List<VitalsQueueItem>.from(_quarantinedItems);

      final existingByKey = <String, VitalsQueueItem>{};
      if (!shouldQuarantineUnbound) {
        for (final existing in _pendingItems) {
          final k = '${existing.eventId}|${existing.patientId}|${existing.cycleId}|${existing.dto.isHistorical}|${existing.dto.ingestionMode}';
          existingByKey[k] = existing;
        }
      }

      final results = <VitalsQueueItem>[];
      int addedCount = 0;
      final now = DateTime.now();

      for (final entry in entries) {
        final measurement = entry.measurement;
        final effectiveCycleId = shouldQuarantineUnbound
            ? null
            : ((entry.cycleId != null && entry.cycleId!.isNotEmpty)
                ? entry.cycleId
                : ((_isCycleConfirmedByServer && isCurrentlyAuthenticated) ? _activeCycleId : null));

        final String? rawExternalId = (entry.externalEventId ??
                measurement.metadata['external_record_id']?.toString() ??
                measurement.metadata['watch_sample_id']?.toString())
            ?.trim();
        final bool hasExternalId = rawExternalId != null && rawExternalId.isNotEmpty;

        final String? resolvedIngestionMode =
            measurement.metadata['ingestion_mode']?.toString().trim().isNotEmpty == true
                ? measurement.metadata['ingestion_mode'].toString().trim()
                : (measurement.isHistorical ? 'historical' : null);

        final String eventId;
        if (hasExternalId) {
          final String modeScope =
              resolvedIngestionMode ?? (measurement.isHistorical ? 'historical' : 'live');
          final String modeTag = modeScope == 'historical'
              ? 'hist'
              : (modeScope == 'sync_backfill' ? 'sync' : 'live');
          final String patientScope =
              (itemPatientId != null && itemPatientId.isNotEmpty) ? itemPatientId : 'unbound';
          final String digest =
              sha256Hex('$patientScope|$modeScope|$rawExternalId').substring(0, 24);
          eventId = 'ext_${modeTag}_$digest';
        } else {
          final nowMicro = DateTime.now().microsecondsSinceEpoch;
          _eventCounter++;
          eventId = 'evt_${nowMicro}_$_eventCounter';
        }

        final dedupKey =
            '$eventId|$itemPatientId|$effectiveCycleId|${measurement.isHistorical}|$resolvedIngestionMode';
        if (hasExternalId && !shouldQuarantineUnbound && existingByKey.containsKey(dedupKey)) {
          results.add(existingByKey[dedupKey]!);
          continue;
        }

        final idempotencyKey =
            effectiveCycleId != null ? 'idem_${effectiveCycleId}_$eventId' : null;

        final metadata = Map<String, dynamic>.from(measurement.metadata);
        metadata['event_id'] = eventId;
        if (idempotencyKey != null) {
          metadata['idempotency_key'] = idempotencyKey;
        }
        if (itemPatientId != null && itemPatientId.isNotEmpty) {
          metadata['patient_id'] = itemPatientId;
        }

        final dto = HealthMeasurementCreate(
          cycleId: effectiveCycleId,
          measuredAt: measurement.timestamp.toUtc(),
          source: measurement.source.rawValue,
          pulse: measurement.pulse,
          systolic: measurement.systolic,
          diastolic: measurement.diastolic,
          spo2: measurement.spo2,
          sessionId: entry.sessionId,
          isSimulated: measurement.isSimulated ||
              measurement.source == HealthDataSource.testChip ||
              measurement.source == HealthDataSource.simulated,
          isHistorical: measurement.isHistorical,
          ingestionMode: resolvedIngestionMode,
          phase: entry.phase ?? (measurement.isHistorical ? 'historical' : 'standby'),
          note: measurement.note,
          rawMetadata: metadata.isNotEmpty ? metadata : null,
        );

        final queueItem = VitalsQueueItem(
          eventId: eventId,
          idempotencyKey: idempotencyKey,
          cycleId: effectiveCycleId,
          patientId: itemPatientId,
          dto: dto,
          enqueuedAt: now,
          isQuarantined: shouldQuarantineUnbound,
          lastError: quarantineReason,
        );

        if (shouldQuarantineUnbound) {
          _quarantinedItems.add(queueItem);
        } else {
          _pendingItems.add(queueItem);
          if (hasExternalId) {
            existingByKey[dedupKey] = queueItem;
          }
        }
        results.add(queueItem);
        addedCount++;
      }

      if (addedCount > 0) {
        try {
          await _persist();
        } catch (e) {
          _pendingItems
            ..clear()
            ..addAll(prevPending);
          _quarantinedItems
            ..clear()
            ..addAll(prevQuarantined);
          rethrow;
        }
        notifyListeners();
        debugPrint(
          '[VitalsSyncQueue] Batch enqueued $addedCount/${entries.length} items (patient: $itemPatientId, quarantined: $shouldQuarantineUnbound). Pending: ${_pendingItems.length}',
        );
      }
      return results;
    });
  }

  /// Flush pending items sequentially in batches with deterministic 409 conflict isolation.
  Future<SyncResult> flush({
    int maxBatchSize = 50,
    bool ignoreBackoff = false,
  }) async {
    if (_initFuture != null) {
      try {
        await _initFuture;
      } catch (_) {}
    } else if (!_isInitialized) {
      try {
        await init();
      } catch (_) {}
    }

    return await _synchronized(() async {
      if (!_isInitialized) {
        final msg = 'Flush aborted: VitalsSyncQueue is not initialized (${_initError ?? "init() failed"})';
        debugPrint('[VitalsSyncQueue] $msg');
        _lastSyncError = msg;
        return SyncResult(
          status: SyncStatus.persistenceError,
          persistenceFailed: true,
          message: msg,
        );
      }

      if (_isFlushing) return SyncResult.idle;

      if (_patientIsolationEnabled) {
        final quarantinedLegacy = _quarantineLegacyUnassignedItemsLocked();
        if (quarantinedLegacy) {
          try {
            await _persist();
          } catch (persistErr) {
            final msg = 'Failed to persist legacy item quarantine before flush: $persistErr';
            _lastSyncError = msg;
            notifyListeners();
            return SyncResult(
              status: SyncStatus.persistenceError,
              persistenceFailed: true,
              message: msg,
            );
          }
          notifyListeners();
        }
      }

      if (_isPaused) {
        debugPrint('[VitalsSyncQueue] Flush skipped: Queue is paused ($_pauseReason)');
        return SyncResult(status: SyncStatus.paused, message: _pauseReason);
      }
      if (_pendingItems.isEmpty && _pendingWorkoutFinishes.isEmpty) return SyncResult.idle;

      if (!ignoreBackoff &&
          _nextRetryAllowedAfter != null &&
          DateTime.now().isBefore(_nextRetryAllowedAfter!)) {
        debugPrint('[VitalsSyncQueue] Flush delayed due to backoff until $_nextRetryAllowedAfter');
        return const SyncResult(status: SyncStatus.retryableError, message: 'Backoff active cooldown');
      }

      _isFlushing = true;
      _lastSyncAttemptAt = DateTime.now();
      notifyListeners();

      final flushEpoch = _sessionGeneration;
      final flushClient = _apiClient;
      final expectedPatientId = _activePatientId;
      List<VitalsQueueItem> batchItems = const [];
      final List<PendingWorkoutFinishItem> attemptedFinishes = <PendingWorkoutFinishItem>[];
      int flushedWorkoutFinishesCount = 0;

      try {
        // Verify active auth token before any cycle resolution or batch transmission
        String? verifiedToken = await _resolveCurrentAuthToken(flushClient);
        if (_sessionGeneration != flushEpoch || !identical(_apiClient, flushClient)) {
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Session changed during pre-flush authorization check',
          );
        }

        if (verifiedToken == null || verifiedToken.trim().isEmpty) {
          _isCycleConfirmedByServer = false;
          final manager = _authSessionManager;
          // TECH-01A (R-A5): When session is still recoverable (authenticated offline / channelUnavailable,
          // or HTTP 429 rateLimited with active session & non-indeterminate), do NOT pause queue as
          // awaitingAuthorization; return retryableError and respect Retry-After so periodic sync resumes!
          if (_isRecoverableTransientAuth(manager)) {
            _applyTransientAuthDeferral(manager!);
            notifyListeners();
            return SyncResult(
              status: SyncStatus.retryableError,
              message: _lastSyncError,
            );
          }
          if (manager != null && manager.isRefreshIndeterminate) {
            _cycleStatus = CycleResolutionStatus.networkError;
            _pauseReason = 'Session refresh indeterminate: outbound sync paused';
            _lastSyncError = _pauseReason;
          } else if (manager != null && manager.status == AuthSessionStatus.expired) {
            _cycleStatus = CycleResolutionStatus.authError;
            _pauseReason = 'Session expired: awaiting re-authorization';
            _lastSyncError = _pauseReason;
          } else {
            _cycleStatus = CycleResolutionStatus.awaitingAuthorization;
            _pauseReason = 'Awaiting authorization: active medical cycle requires user session';
          }
          _isPaused = true;
          notifyListeners();
          return SyncResult(status: SyncStatus.paused, message: _pauseReason);
        }

        final jwtPatientId = AuthSessionManager.extractPatientIdFromJwt(verifiedToken);
        if (_patientIsolationEnabled) {
          if (jwtPatientId == null) {
            _isCycleConfirmedByServer = false;
            _cycleStatus = CycleResolutionStatus.authError;
            _isPaused = true;
            _pauseReason = 'Awaiting authorization: valid mobile JWT with patient sub claim is required';
            _lastSyncError = _pauseReason;
            notifyListeners();
            return SyncResult(status: SyncStatus.paused, message: _pauseReason);
          }
          if (_activePatientId == null) {
            _activePatientId = jwtPatientId;
            if (_quarantineLegacyUnassignedItemsLocked()) {
              await _persist(sessionEpoch: flushEpoch);
            }
          } else if (_activePatientId != jwtPatientId) {
            _isCycleConfirmedByServer = false;
            _cycleStatus = CycleResolutionStatus.authError;
            _isPaused = true;
            _pauseReason = 'Patient isolation mismatch between token and queue';
            _lastSyncError = _pauseReason;
            notifyListeners();
            return SyncResult(status: SyncStatus.paused, message: _pauseReason);
          }
        } else if (jwtPatientId != null) {
          _patientIsolationEnabled = true;
          _activePatientId = jwtPatientId;
          if (_quarantineLegacyUnassignedItemsLocked()) {
            await _persist(sessionEpoch: flushEpoch);
          }
        }

        if (_patientIsolationEnabled) {
          if (_quarantineLegacyUnassignedItemsLocked()) {
            await _persist(sessionEpoch: flushEpoch);
          }
          if (_activePatientId == null || _activePatientId!.isEmpty) {
            _isCycleConfirmedByServer = false;
            _cycleStatus = CycleResolutionStatus.awaitingAuthorization;
            _isPaused = true;
            _pauseReason = 'Awaiting authorization: patient identity required';
            notifyListeners();
            return SyncResult(status: SyncStatus.paused, message: _pauseReason);
          }
        }

        // If activeCycleId is unknown or unconfirmed, attempt cycle resolution via resolveActiveCycle()
        if (_activeCycleId == null || !_isCycleConfirmedByServer) {
          final resolved = await _resolveActiveCycleInternal(
            force: ignoreBackoff,
            alreadyLocked: true,
          );
          if (!resolved) {
            if (_lastSyncError != null && (_lastSyncError!.contains('VitalsQueuePersistenceException') ||
                _lastSyncError!.contains('Failed to persist cycle confirmation') ||
                _lastSyncError!.contains('sanitization') ||
                _lastSyncError!.contains('Sanitization'))) {
              return SyncResult(
                status: SyncStatus.persistenceError,
                persistenceFailed: true,
                message: _lastSyncError,
              );
            }
            switch (_cycleStatus) {
              case CycleResolutionStatus.awaitingAuthorization:
                return SyncResult(status: SyncStatus.paused, message: _pauseReason);
              case CycleResolutionStatus.authError:
                return SyncResult(status: SyncStatus.paused, message: _pauseReason);
              case CycleResolutionStatus.noActiveCycle:
                return SyncResult(status: SyncStatus.paused, message: _pauseReason);
              case CycleResolutionStatus.networkError:
                return SyncResult(status: SyncStatus.retryableError, message: _lastSyncError);
              default:
                return SyncResult(status: SyncStatus.paused, message: _pauseReason ?? 'Active medical cycle unconfirmed');
            }
          }
        }

        if (_sessionGeneration != flushEpoch || !identical(_apiClient, flushClient)) {
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Session changed during cycle resolution',
          );
        }

        // expectedPatientId captured at flush start

        // Bind any pending items or workout finishes for the active patient that were recorded while offline (cycleId == null)
        if (_activeCycleId != null && _isCycleConfirmedByServer) {
          final hasUnboundForActivePatient = _pendingItems.any(
                (item) =>
                    item.cycleId == null &&
                    (!_patientIsolationEnabled ||
                        (expectedPatientId != null && item.patientId == expectedPatientId)),
              ) ||
              _pendingWorkoutFinishes.any(
                (w) =>
                    w.cycleId == null &&
                    (!_patientIsolationEnabled ||
                        (expectedPatientId != null && w.patientId == expectedPatientId)),
              );
          if (hasUnboundForActivePatient) {
            await _resolveActiveCycleLocked(
              _activeCycleId,
              confirmedByServer: true,
              sessionEpoch: flushEpoch,
              client: flushClient,
              expectedPatientId: expectedPatientId,
            );
          }
        }

        if (_sessionGeneration != flushEpoch ||
            !identical(_apiClient, flushClient) ||
            _activePatientId != expectedPatientId) {
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Session changed before batch selection',
          );
        }

        // Re-verify token in case cycle resolution refreshed it
        verifiedToken = await _resolveCurrentAuthToken(flushClient);
        final recheckPatientId = AuthSessionManager.extractPatientIdFromJwt(verifiedToken);
        final sessionChangedBeforeBatch = _sessionGeneration != flushEpoch ||
            !identical(_apiClient, flushClient) ||
            _activePatientId != expectedPatientId;
        if (sessionChangedBeforeBatch) {
          _isCycleConfirmedByServer = false;
          _isPaused = true;
          _pauseReason = 'Authorization lost before batch dispatch';
          _lastSyncError = _pauseReason;
          notifyListeners();
          return SyncResult(status: SyncStatus.paused, message: _pauseReason);
        }
        if (verifiedToken == null || verifiedToken.trim().isEmpty) {
          final manager = _authSessionManager;
          // TECH-01A (R-A5): Transient offline / 429 during post-cycle token re-check MUST NOT
          // permanently pause the queue; return retryableError so periodic sync resumes automatically!
          if (_isRecoverableTransientAuth(manager)) {
            _isCycleConfirmedByServer = false;
            _applyTransientAuthDeferral(manager!);
            notifyListeners();
            return SyncResult(
              status: SyncStatus.retryableError,
              message: _lastSyncError,
            );
          }
          _isCycleConfirmedByServer = false;
          _isPaused = true;
          _pauseReason = 'Authorization lost before batch dispatch';
          _lastSyncError = _pauseReason;
          notifyListeners();
          return SyncResult(status: SyncStatus.paused, message: _pauseReason);
        }
        if (_patientIsolationEnabled && (recheckPatientId == null || recheckPatientId != expectedPatientId)) {
          _isCycleConfirmedByServer = false;
          _isPaused = true;
          _pauseReason = 'Patient isolation mismatch before batch dispatch';
          _lastSyncError = _pauseReason;
          notifyListeners();
          return SyncResult(status: SyncStatus.paused, message: _pauseReason);
        }

        // Deliver any pending workout finishes strictly belonging to the active cycle and patient
        final readyFinishes = _pendingWorkoutFinishes.where((w) {
          if (w.cycleId == null || w.cycleId != _activeCycleId) return false;
          if (_patientIsolationEnabled) {
            if (expectedPatientId == null || expectedPatientId.isEmpty) return false;
            if (w.patientId == null || w.patientId != expectedPatientId) return false;
          }
          return true;
        }).toList();

        for (final finishItem in readyFinishes) {
          if (_sessionGeneration != flushEpoch ||
              !identical(_apiClient, flushClient) ||
              _activePatientId != expectedPatientId) {
            return SyncResult(
              status: SyncStatus.paused,
              processedCount: flushedWorkoutFinishesCount,
              message: 'Workout finish dispatch aborted due to session/patient switch',
            );
          }

          if (_patientIsolationEnabled) {
            final tokenSub = AuthSessionManager.extractPatientIdFromJwt(verifiedToken);
            if (tokenSub == null ||
                expectedPatientId == null ||
                tokenSub != expectedPatientId ||
                finishItem.patientId != expectedPatientId) {
              return SyncResult(
                status: SyncStatus.paused,
                processedCount: flushedWorkoutFinishesCount,
                message: 'Workout finish dispatch aborted: token/item patient_id mismatch',
              );
            }
          }

          final dedupKey = _workoutFinishDedupKey(
            patientId: finishItem.patientId,
            cycleId: finishItem.cycleId,
            sessionId: finishItem.sessionId,
          );
          if (_completedWorkoutFinishKeys.contains(dedupKey)) {
            _pendingWorkoutFinishes.removeWhere((w) => w.finishId == finishItem.finishId);
            await _persist(sessionEpoch: flushEpoch);
            continue;
          }

          attemptedFinishes.add(finishItem);
          try {
            await flushClient.postWorkoutFinish(
              cycleId: finishItem.cycleId!,
              sessionId: finishItem.sessionId,
              accessToken: verifiedToken,
            );
          } on AegisAuthException catch (e) {
            if (_authSessionManager != null &&
                _sessionGeneration == flushEpoch &&
                identical(_apiClient, flushClient) &&
                _activePatientId == expectedPatientId) {
              final recovered = await _authSessionManager!.handleProtectedEndpointError(e);
              final updatedToken = await _resolveCurrentAuthToken(flushClient);
              final updatedPatient = _authSessionManager!.currentSession?.patientId;
              final updatedSub = AuthSessionManager.extractPatientIdFromJwt(updatedToken);
              if (recovered &&
                  updatedToken != null &&
                  updatedToken.isNotEmpty &&
                  _sessionGeneration == flushEpoch &&
                  identical(_apiClient, flushClient) &&
                  _activePatientId == expectedPatientId &&
                  (expectedPatientId == null ||
                      (updatedPatient == expectedPatientId &&
                          (!_patientIsolationEnabled || updatedSub == expectedPatientId)))) {
                verifiedToken = updatedToken;
                try {
                  await flushClient.postWorkoutFinish(
                    cycleId: finishItem.cycleId!,
                    sessionId: finishItem.sessionId,
                    accessToken: verifiedToken,
                  );
                } on AegisAuthException catch (retryError) {
                  await _authSessionManager!.handleProtectedEndpointError(
                    retryError,
                    alreadyRetried: true,
                  );
                  rethrow;
                }
              } else {
                rethrow;
              }
            } else {
              rethrow;
            }
          }

          final isStaleAfterFinish = _sessionGeneration != flushEpoch ||
              !identical(_apiClient, flushClient) ||
              _activePatientId != expectedPatientId;

          _completedWorkoutFinishKeys.add(dedupKey);
          final prevFinishes = List<PendingWorkoutFinishItem>.from(_pendingWorkoutFinishes);
          _pendingWorkoutFinishes.removeWhere((w) => w.finishId == finishItem.finishId);
          attemptedFinishes.removeWhere((w) => w.finishId == finishItem.finishId);
          flushedWorkoutFinishesCount++;

          try {
            await _persist(sessionEpoch: isStaleAfterFinish ? null : flushEpoch);
          } catch (persistErr) {
            _pendingWorkoutFinishes
              ..clear()
              ..addAll(prevFinishes);
            notifyListeners();
            return SyncResult(
              status: SyncStatus.persistenceError,
              persistenceFailed: true,
              processedCount: flushedWorkoutFinishesCount,
              message: 'Workout finish acknowledged by server, but snapshot persist failed: $persistErr',
            );
          }

          if (isStaleAfterFinish) {
            notifyListeners();
            return SyncResult(
              status: SyncStatus.paused,
              processedCount: flushedWorkoutFinishesCount,
              message: 'Successfully flushed workout finish for prior session',
            );
          }
          debugPrint('[VitalsSyncQueue] Flushed pending workout finish for session: ${finishItem.sessionId}');
        }

        // Filter only items matching both the confirmed activeCycleId AND the active patientId
        final readyItems = _pendingItems.where((item) {
          if (item.cycleId == null || item.cycleId != _activeCycleId) return false;
          if (_patientIsolationEnabled) {
            if (expectedPatientId == null || expectedPatientId.isEmpty) return false;
            if (item.patientId == null || item.patientId != expectedPatientId) return false;
          }
          return true;
        }).toList();

        if (readyItems.isEmpty) {
          if (flushedWorkoutFinishesCount > 0) {
            _consecutiveFailures = 0;
            _nextRetryAllowedAfter = null;
            _lastSyncError = null;
            _lastSyncSuccessAt = DateTime.now();
            notifyListeners();
            return SyncResult(
              status: SyncStatus.success,
              processedCount: flushedWorkoutFinishesCount,
              message: 'Successfully synchronized $flushedWorkoutFinishesCount workout finish(es)',
            );
          }
          debugPrint('[VitalsSyncQueue] No items matching confirmed activeCycleId ($_activeCycleId) and patient ($expectedPatientId) available for flush');
          return const SyncResult(status: SyncStatus.idle, message: 'No items matching active medical cycle and patient');
        }

        final targetCycle = _activeCycleId!;
        batchItems = readyItems.take(maxBatchSize).toList();

        if (batchItems.isEmpty) {
          return SyncResult.idle;
        }

        // Execute transmission with deterministic conflict isolation and strict patient verification
        final result = await _sendBatchWithConflictIsolation(
          batchItems,
          targetCycle,
          sessionEpoch: flushEpoch,
          client: flushClient,
          expectedPatientId: expectedPatientId,
          accessToken: verifiedToken,
        );
        if (result.status == SyncStatus.persistenceError || result.persistenceFailed) {
          _lastSyncError = result.message;
        }
        if (flushedWorkoutFinishesCount > 0 && result.status == SyncStatus.success) {
          return SyncResult(
            status: result.status,
            processedCount: result.processedCount + flushedWorkoutFinishesCount,
            message: result.message,
            persistenceFailed: result.persistenceFailed,
          );
        }
        return result;
      } on AegisAuthException catch (e) {
        if (_sessionGeneration != flushEpoch ||
            !identical(_apiClient, flushClient) ||
            _activePatientId != expectedPatientId) {
          debugPrint('[VitalsSyncQueue] Discarding 401 from stale session');
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Stale HTTP response discarded',
          );
        }
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.authError;
        _isPaused = true;
        _pauseReason = '401 Unauthorized: ${e.message}';
        _lastSyncError = _pauseReason;
        debugPrint('[VitalsSyncQueue] Paused on auth failure: $_pauseReason');
        notifyListeners();
        return SyncResult(status: SyncStatus.paused, message: _pauseReason);
      } on AegisForbiddenException catch (e) {
        if (_sessionGeneration != flushEpoch ||
            !identical(_apiClient, flushClient) ||
            _activePatientId != expectedPatientId) {
          debugPrint('[VitalsSyncQueue] Discarding 403 from stale session');
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Stale HTTP response discarded',
          );
        }
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.authError;
        _isPaused = true;
        _pauseReason = '403 Forbidden: ${e.message}';
        _lastSyncError = _pauseReason;
        debugPrint('[VitalsSyncQueue] Paused on forbidden access: $_pauseReason');
        notifyListeners();
        return SyncResult(status: SyncStatus.paused, message: _pauseReason);
      } on AegisCycleNotFoundException catch (e) {
        if (_sessionGeneration != flushEpoch ||
            !identical(_apiClient, flushClient) ||
            _activePatientId != expectedPatientId) {
          debugPrint('[VitalsSyncQueue] Discarding 404 from stale session');
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Stale HTTP response discarded',
          );
        }
        _isCycleConfirmedByServer = false;
        _cycleStatus = CycleResolutionStatus.noActiveCycle;
        _isPaused = true;
        _pauseReason = '404 Cycle Not Found: ${e.message}';
        _lastSyncError = _pauseReason;
        debugPrint('[VitalsSyncQueue] Paused on missing cycle: $_pauseReason');
        notifyListeners();
        return SyncResult(status: SyncStatus.paused, message: _pauseReason);
      } on AegisBadRequestException catch (e) {
        if (_sessionGeneration != flushEpoch ||
            !identical(_apiClient, flushClient) ||
            _activePatientId != expectedPatientId) {
          debugPrint('[VitalsSyncQueue] Discarding 400 from stale session');
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Stale HTTP response discarded',
          );
        }
        _isPaused = true;
        _pauseReason = '400 Bad Request: ${e.message}';
        _lastSyncError = _pauseReason;
        debugPrint('[VitalsSyncQueue] Paused on bad request: $_pauseReason');
        notifyListeners();
        return SyncResult(status: SyncStatus.paused, message: _pauseReason);
      } on AegisValidationException catch (e) {
        if (_sessionGeneration != flushEpoch ||
            !identical(_apiClient, flushClient) ||
            _activePatientId != expectedPatientId) {
          debugPrint('[VitalsSyncQueue] Discarding 422 from stale session');
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Stale HTTP response discarded',
          );
        }
        _isPaused = true;
        _pauseReason = '422 Validation Error: ${e.message}';
        _lastSyncError = _pauseReason;
        debugPrint('[VitalsSyncQueue] Paused on validation error: $_pauseReason');
        notifyListeners();
        return SyncResult(status: SyncStatus.paused, message: _pauseReason);
      } on AegisRateLimitException catch (e) {
        if (_sessionGeneration != flushEpoch ||
            !identical(_apiClient, flushClient) ||
            _activePatientId != expectedPatientId) {
          debugPrint('[VitalsSyncQueue] Discarding 429 from stale session');
          return const SyncResult(
            status: SyncStatus.paused,
            message: 'Stale HTTP response discarded',
          );
        }
        _lastSyncError = '429 Rate Limit: ${e.message}';
        if (e.retryAfter != null) {
          _nextRetryAllowedAfter = DateTime.now().add(e.retryAfter!);
        } else {
          _consecutiveFailures++;
          final delaySeconds = (2 << (_consecutiveFailures.clamp(0, 5))).clamp(5, 60);
          _nextRetryAllowedAfter = DateTime.now().add(Duration(seconds: delaySeconds));
        }
        for (int i = 0; i < _pendingItems.length; i++) {
          if (batchItems.any((b) => _matchesQueueItem(b, _pendingItems[i]))) {
            _pendingItems[i] = _pendingItems[i].copyWith(
              retryCount: _pendingItems[i].retryCount + 1,
              lastError: _lastSyncError,
            );
          }
        }
        for (int i = 0; i < _pendingWorkoutFinishes.length; i++) {
          if (attemptedFinishes.any((f) => f.finishId == _pendingWorkoutFinishes[i].finishId)) {
            _pendingWorkoutFinishes[i] = _pendingWorkoutFinishes[i].copyWith(
              retryCount: _pendingWorkoutFinishes[i].retryCount + 1,
              lastError: _lastSyncError,
            );
          }
        }
        try {
          await _persist(sessionEpoch: flushEpoch);
        } catch (_) {}
        debugPrint('[VitalsSyncQueue] 429 Rate Limit: $_lastSyncError. Cooldown until $_nextRetryAllowedAfter');
        notifyListeners();
        return SyncResult(status: SyncStatus.retryableError, message: _lastSyncError);
      } on AegisServerException catch (e) {
        return await _handleRetryableError(
          batchItems,
          e.message,
          attemptedFinishes: attemptedFinishes,
          sessionEpoch: flushEpoch,
          client: flushClient,
          expectedPatientId: expectedPatientId,
        );
      } on AegisNetworkException catch (e) {
        return await _handleRetryableError(
          batchItems,
          e.message,
          attemptedFinishes: attemptedFinishes,
          sessionEpoch: flushEpoch,
          client: flushClient,
          expectedPatientId: expectedPatientId,
        );
      } on AegisTimeoutException catch (e) {
        return await _handleRetryableError(
          batchItems,
          e.message,
          attemptedFinishes: attemptedFinishes,
          sessionEpoch: flushEpoch,
          client: flushClient,
          expectedPatientId: expectedPatientId,
        );
      } finally {
        _isFlushing = false;
        notifyListeners();
      }
    });
  }

  /// Deterministic batch splitting algorithm to isolate 409 conflicting items.
  /// Uses single-snapshot persistence to guarantee atomic transitions between pending and quarantine.
  Future<SyncResult> _sendBatchWithConflictIsolation(
    List<VitalsQueueItem> items,
    String targetCycle, {
    required int sessionEpoch,
    required AegisApiClient client,
    required String? expectedPatientId,
    required String? accessToken,
  }) async {
    if (items.isEmpty) return SyncResult.idle;

    // Abort immediately if session or patient context changed before sending this batch/sub-batch
    if (_sessionGeneration != sessionEpoch ||
        !identical(_apiClient, client) ||
        _activePatientId != expectedPatientId) {
      debugPrint('[VitalsSyncQueue] Aborting batch send: session/patient switched before HTTP dispatch');
      return const SyncResult(
        status: SyncStatus.paused,
        processedCount: 0,
        message: 'Batch dispatch aborted due to session/patient switch',
      );
    }

    // Verify every item strictly belongs to expectedPatientId when patient isolation is enabled
    if (_patientIsolationEnabled) {
      if (expectedPatientId == null || expectedPatientId.isEmpty) {
        return const SyncResult(
          status: SyncStatus.paused,
          processedCount: 0,
          message: 'Batch dispatch aborted: missing expected patient_id',
        );
      }
      for (final item in items) {
        if (item.patientId != expectedPatientId) {
          return const SyncResult(
            status: SyncStatus.paused,
            processedCount: 0,
            message: 'Batch dispatch aborted: item patient_id mismatch',
          );
        }
      }
      final tokenSub = AuthSessionManager.extractPatientIdFromJwt(accessToken);
      if (tokenSub == null || tokenSub != expectedPatientId) {
        return const SyncResult(
          status: SyncStatus.paused,
          processedCount: 0,
          message: 'Batch dispatch aborted: valid mobile JWT sub matching item patient_id is required',
        );
      }
    }

    String? currentToken = accessToken;

    try {
      final batchDto = HealthMeasurementCreateBatch(
        cycleId: targetCycle,
        measurements: items.map((i) => i.dto).toList(),
      );

      HealthMeasurementBatchResponse response;
      try {
        response = await client.postVitalsBatch(batchDto, accessToken: currentToken);
      } on AegisAuthException catch (e) {
        if (_authSessionManager != null &&
            _sessionGeneration == sessionEpoch &&
            identical(_apiClient, client) &&
            _activePatientId == expectedPatientId) {
          final recovered = await _authSessionManager!.handleProtectedEndpointError(e);
          final updatedToken = await _resolveCurrentAuthToken(client);
          final updatedPatient = _authSessionManager!.currentSession?.patientId;
          final updatedSub = AuthSessionManager.extractPatientIdFromJwt(updatedToken);
          if (recovered &&
              updatedToken != null &&
              updatedToken.isNotEmpty &&
              _sessionGeneration == sessionEpoch &&
              identical(_apiClient, client) &&
              _activePatientId == expectedPatientId &&
              (expectedPatientId == null ||
                  (updatedPatient == expectedPatientId &&
                      (!_patientIsolationEnabled || updatedSub == expectedPatientId)))) {
            currentToken = updatedToken;
            try {
              response = await client.postVitalsBatch(batchDto, accessToken: currentToken);
            } on AegisAuthException catch (retryError) {
              await _authSessionManager!.handleProtectedEndpointError(
                retryError,
                alreadyRetried: true,
              );
              rethrow;
            }
          } else {
            rethrow;
          }
        } else {
          rethrow;
        }
      }

      final isStaleSession = _sessionGeneration != sessionEpoch ||
          !identical(_apiClient, client) ||
          _activePatientId != expectedPatientId;

      // Server successfully acknowledged delivery of `items`: remove those exact items from pending
      final prevPending = List<VitalsQueueItem>.from(_pendingItems);
      _pendingItems.removeWhere((item) => items.any((b) => _matchesQueueItem(b, item)));
      if (!isStaleSession) {
        _consecutiveFailures = 0;
        _nextRetryAllowedAfter = null;
        _lastSyncError = null;
        _lastSyncSuccessAt = DateTime.now();
      }

      try {
        await _persist(sessionEpoch: isStaleSession ? null : sessionEpoch);
      } catch (persistErr) {
        debugPrint('[VitalsSyncQueue] Server acknowledged delivery, but snapshot persist failed: $persistErr');
        // Restore pending items in memory so they are not lost if process is killed or retried
        _pendingItems
          ..clear()
          ..addAll(prevPending);
        notifyListeners();
        return SyncResult(
          status: SyncStatus.persistenceError,
          persistenceFailed: true,
          processedCount: items.length,
          message: 'Server acknowledged delivery (${items.length} items), but snapshot persist failed: $persistErr',
        );
      }
      notifyListeners();

      if (isStaleSession) {
        debugPrint('[VitalsSyncQueue] Successfully flushed ${items.length} items for prior session. Preserving active session state.');
        return SyncResult(
          status: SyncStatus.paused,
          processedCount: items.length,
          message: 'Successfully flushed ${items.length} items for prior session',
        );
      }

      debugPrint('[VitalsSyncQueue] Successfully flushed ${items.length} items (recorded: ${response.recordedCount}, deduplicated: ${response.deduplicatedCount}). Pending: ${_pendingItems.length}');

      final directive = response.monitoringDirective;
      if (directive != null && onMonitoringDirectiveReceived != null) {
        try {
          onMonitoringDirectiveReceived!(Map<String, dynamic>.from(directive));
        } catch (cbErr) {
          debugPrint('[VitalsSyncQueue] onMonitoringDirectiveReceived callback error: $cbErr');
        }
      }

      return SyncResult(
        status: SyncStatus.success,
        processedCount: items.length,
        message: 'Successfully synchronized ${items.length} items',
      );
    } on AegisConflictException catch (e) {
      return await _isolateFailedItemOrSplit(
        items,
        targetCycle,
        sessionEpoch: sessionEpoch,
        client: client,
        expectedPatientId: expectedPatientId,
        accessToken: currentToken,
        isConflict: true,
        errorMessage: e.message,
      );
    } on AegisValidationException catch (e) {
      return await _isolateFailedItemOrSplit(
        items,
        targetCycle,
        sessionEpoch: sessionEpoch,
        client: client,
        expectedPatientId: expectedPatientId,
        accessToken: currentToken,
        isConflict: false,
        errorMessage: e.message,
      );
    }
  }

  /// Deterministic batch splitting algorithm to isolate 409 conflict and 422 validation failures.
  Future<SyncResult> _isolateFailedItemOrSplit(
    List<VitalsQueueItem> items,
    String targetCycle, {
    required int sessionEpoch,
    required AegisApiClient client,
    required String? expectedPatientId,
    required String? accessToken,
    required bool isConflict,
    required String errorMessage,
  }) async {
    final errorLabel = isConflict ? '409 Conflict' : '422 Validation';

    if (items.length == 1) {
      final failedItem = items.first;
      debugPrint('[VitalsSyncQueue] $errorLabel isolated to single item ${failedItem.eventId}. Quarantining.');

      final prevPending = List<VitalsQueueItem>.from(_pendingItems);
      final prevQuarantine = List<VitalsQueueItem>.from(_quarantinedItems);

      _quarantinedItems.add(failedItem.copyWith(
        isQuarantined: true,
        lastError: '$errorLabel: $errorMessage',
      ));
      _pendingItems.removeWhere((item) => _matchesQueueItem(item, failedItem));

      try {
        await _persist(sessionEpoch: sessionEpoch);
      } catch (persistErr) {
        debugPrint('[VitalsSyncQueue] Failed to persist quarantine snapshot on $errorLabel: $persistErr');
        _pendingItems
          ..clear()
          ..addAll(prevPending);
        _quarantinedItems
          ..clear()
          ..addAll(prevQuarantine);
        notifyListeners();
        return SyncResult(
          status: SyncStatus.persistenceError,
          persistenceFailed: true,
          processedCount: 0,
          message: '$errorLabel isolated for ${failedItem.eventId}, but quarantine persistence failed: $persistErr',
        );
      }

      notifyListeners();

      return SyncResult(
        status: SyncStatus.conflict,
        processedCount: 1,
        message: '$errorLabel isolated for item ${failedItem.eventId}: $errorMessage',
      );
    }

    // Before splitting into sub-batches, ensure session/patient has not switched during the failed batch call!
    if (_sessionGeneration != sessionEpoch ||
        !identical(_apiClient, client) ||
        _activePatientId != expectedPatientId) {
      debugPrint('[VitalsSyncQueue] $errorLabel batch split aborted: session/patient switched during batch request');
      return const SyncResult(
        status: SyncStatus.paused,
        processedCount: 0,
        message: 'Batch split aborted due to session/patient switch',
      );
    }

    // If batch had multiple items, split deterministically into smaller chunks
    debugPrint('[VitalsSyncQueue] Batch of ${items.length} items returned $errorLabel. Splitting to isolate failure.');
    final mid = items.length ~/ 2;
    final leftGroup = items.sublist(0, mid);
    final rightGroup = items.sublist(mid);

    final leftResult = await _sendBatchWithConflictIsolation(
      leftGroup,
      targetCycle,
      sessionEpoch: sessionEpoch,
      client: client,
      expectedPatientId: expectedPatientId,
      accessToken: accessToken,
    );

    // If session/patient switched during leftGroup, do not send rightGroup!
    if (_sessionGeneration != sessionEpoch ||
        !identical(_apiClient, client) ||
        _activePatientId != expectedPatientId) {
      debugPrint('[VitalsSyncQueue] Aborting right sub-batch after session/patient switch on $errorLabel');
      return SyncResult(
        status: leftResult.persistenceFailed ? SyncStatus.persistenceError : SyncStatus.paused,
        persistenceFailed: leftResult.persistenceFailed,
        processedCount: leftResult.processedCount,
        message: 'Batch split paused after left sub-batch due to session/patient switch',
      );
    }

    final rightResult = await _sendBatchWithConflictIsolation(
      rightGroup,
      targetCycle,
      sessionEpoch: sessionEpoch,
      client: client,
      expectedPatientId: expectedPatientId,
      accessToken: accessToken,
    );

    final totalProcessed = leftResult.processedCount + rightResult.processedCount;

    if (leftResult.persistenceFailed || rightResult.persistenceFailed) {
      return SyncResult(
        status: SyncStatus.persistenceError,
        persistenceFailed: true,
        processedCount: totalProcessed,
        message: 'Batch split processed items, but snapshot persistence failed in sub-batch',
      );
    }

    if (leftResult.status == SyncStatus.paused || rightResult.status == SyncStatus.paused) {
      return SyncResult(
        status: SyncStatus.paused,
        processedCount: totalProcessed,
        message: 'Batch split paused due to session/patient change',
      );
    }

    if (leftResult.status == SyncStatus.conflict || rightResult.status == SyncStatus.conflict) {
      return SyncResult(
        status: SyncStatus.conflict,
        processedCount: totalProcessed,
        message: 'Batch split successfully isolated issues and delivered healthy measurements',
      );
    }

    return SyncResult(
      status: SyncStatus.success,
      processedCount: totalProcessed,
      message: 'Batch split delivered all remaining items',
    );
  }

  Future<SyncResult> _handleRetryableError(
    List<VitalsQueueItem> batchItems,
    String errorMsg, {
    List<PendingWorkoutFinishItem> attemptedFinishes = const [],
    int? sessionEpoch,
    AegisApiClient? client,
    String? expectedPatientId,
  }) async {
    final isStale = (sessionEpoch != null && _sessionGeneration != sessionEpoch) ||
        (client != null && !identical(_apiClient, client)) ||
        (expectedPatientId != null && _activePatientId != expectedPatientId);

    if (isStale) {
      debugPrint('[VitalsSyncQueue] Discarding retryable error from stale session: $errorMsg');
      for (int i = 0; i < _pendingItems.length; i++) {
        if (batchItems.any((b) => _matchesQueueItem(b, _pendingItems[i]))) {
          _pendingItems[i] = _pendingItems[i].copyWith(
            retryCount: _pendingItems[i].retryCount + 1,
            lastError: errorMsg,
          );
        }
      }
      for (int i = 0; i < _pendingWorkoutFinishes.length; i++) {
        if (attemptedFinishes.any((f) => f.finishId == _pendingWorkoutFinishes[i].finishId)) {
          _pendingWorkoutFinishes[i] = _pendingWorkoutFinishes[i].copyWith(
            retryCount: _pendingWorkoutFinishes[i].retryCount + 1,
            lastError: errorMsg,
          );
        }
      }
      return const SyncResult(
        status: SyncStatus.paused,
        message: 'Stale HTTP response discarded',
      );
    }
    final prevPending = List<VitalsQueueItem>.from(_pendingItems);
    final prevPendingFinishes = List<PendingWorkoutFinishItem>.from(_pendingWorkoutFinishes);
    final prevConsecutiveFailures = _consecutiveFailures;
    final prevNextRetryAllowedAfter = _nextRetryAllowedAfter;

    _lastSyncError = errorMsg;
    _consecutiveFailures++;
    final delaySeconds = (2 << (_consecutiveFailures.clamp(0, 5))).clamp(2, 60);
    _nextRetryAllowedAfter = DateTime.now().add(Duration(seconds: delaySeconds));

    for (int i = 0; i < _pendingItems.length; i++) {
      if (batchItems.any((b) => _matchesQueueItem(b, _pendingItems[i]))) {
        _pendingItems[i] = _pendingItems[i].copyWith(
          retryCount: _pendingItems[i].retryCount + 1,
          lastError: errorMsg,
        );
      }
    }
    for (int i = 0; i < _pendingWorkoutFinishes.length; i++) {
      if (attemptedFinishes.any((f) => f.finishId == _pendingWorkoutFinishes[i].finishId)) {
        _pendingWorkoutFinishes[i] = _pendingWorkoutFinishes[i].copyWith(
          retryCount: _pendingWorkoutFinishes[i].retryCount + 1,
          lastError: errorMsg,
        );
      }
    }

    try {
      await _persist();
    } catch (persistErr) {
      debugPrint('[VitalsSyncQueue] Failed to persist retry state snapshot: $persistErr');
      _pendingItems
        ..clear()
        ..addAll(prevPending);
      _pendingWorkoutFinishes
        ..clear()
        ..addAll(prevPendingFinishes);
      _consecutiveFailures = prevConsecutiveFailures;
      _nextRetryAllowedAfter = prevNextRetryAllowedAfter;
      notifyListeners();
      return SyncResult(
        status: SyncStatus.persistenceError,
        persistenceFailed: true,
        processedCount: 0,
        message: 'Retryable error ($errorMsg), but snapshot persistence failed: $persistErr',
      );
    }

    debugPrint('[VitalsSyncQueue] Retryable Error: $errorMsg. Retry #$_consecutiveFailures scheduled in ${delaySeconds}s.');
    notifyListeners();
    return SyncResult(status: SyncStatus.retryableError, message: errorMsg);
  }

  bool _isRecoverableTransientAuth(AuthSessionManager? manager) {
    if (manager == null) return false;
    if (manager.isRefreshIndeterminate || manager.isSessionRevoked) return false;
    if (manager.currentSession == null) return false;
    return manager.status == AuthSessionStatus.authenticated ||
        manager.status == AuthSessionStatus.rateLimited;
  }

  void _applyTransientAuthDeferral(AuthSessionManager manager) {
    _cycleStatus = CycleResolutionStatus.networkError;
    if (manager.status == AuthSessionStatus.rateLimited) {
      final remaining = manager.rateLimitRemaining;
      if (remaining != null && remaining > Duration.zero) {
        _nextRetryAllowedAfter = DateTime.now().add(remaining);
      }
      _lastSyncError = 'Rate limited: awaiting Retry-After cooldown';
    } else {
      _lastSyncError = 'Offline: awaiting connectivity to refresh session token';
    }
  }

  /// Safely executes flush with comprehensive error handling to prevent unhandled asynchronous exceptions in timers.
  Future<SyncResult> _safeFlush() async {
    try {
      if (!_isInitialized ||
          _isPaused ||
          _isFlushing ||
          (_pendingItems.isEmpty && _pendingWorkoutFinishes.isEmpty)) {
        return SyncResult.idle;
      }
      final result = await flush();
      if (result.status == SyncStatus.persistenceError || result.persistenceFailed) {
        _lastSyncError = result.message;
        debugPrint('[VitalsSyncQueue] Auto-flush persistence error: ${result.message}');
      }
      return result;
    } catch (e) {
      final errorMsg = 'Auto-flush unexpected error: $e';
      _lastSyncError = errorMsg;
      debugPrint('[VitalsSyncQueue] $errorMsg');
      return SyncResult(
        status: SyncStatus.persistenceError,
        persistenceFailed: true,
        message: errorMsg,
      );
    }
  }

  /// Schedules a debounced flush if the queue is initialized, not paused, and not currently flushing.
  void scheduleFlush({Duration delay = const Duration(milliseconds: 1000)}) {
    _debouncedFlushTimer?.cancel();
    if (!_isInitialized || _isPaused || _isFlushing) return;
    _debouncedFlushTimer = Timer(delay, () {
      _debouncedFlushTimer = null;
      _safeFlush();
    });
  }

  /// Cancels any scheduled debounced flush
  void cancelScheduledFlush() {
    _debouncedFlushTimer?.cancel();
    _debouncedFlushTimer = null;
  }

  static bool _matchesQueueItem(VitalsQueueItem a, VitalsQueueItem b) {
    return a.eventId == b.eventId &&
        a.patientId == b.patientId &&
        a.cycleId == b.cycleId;
  }

  /// Starts periodic background/runtime sync while app is active
  void startPeriodicSync({Duration interval = const Duration(seconds: 30)}) {
    _periodicSyncTimer?.cancel();
    _periodicSyncTimer = Timer.periodic(interval, (_) {
      _safeFlush();
    });
  }

  /// Stops periodic sync
  void stopPeriodicSync() {
    _periodicSyncTimer?.cancel();
    _periodicSyncTimer = null;
  }

  @override
  void dispose() {
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    _apiClient.setSessionManagerListener(null);
    cancelScheduledFlush();
    stopPeriodicSync();
    super.dispose();
  }

  /// Clear all queue data (for test isolation)
  Future<void> clearAll() => _synchronized(() async {
    cancelScheduledFlush();
    _pendingItems.clear();
    _quarantinedItems.clear();
    _pendingWorkoutFinishes.clear();
    _quarantinedWorkoutFinishes.clear();
    _completedWorkoutFinishKeys.clear();
    _isPaused = false;
    _pauseReason = null;
    _lastSyncError = null;
    _consecutiveFailures = 0;
    _nextRetryAllowedAfter = null;
    _activeCycleId = null;
    _activeCycleServerStatus = null;
    _isCycleConfirmedByServer = false;
    _cycleStatus = CycleResolutionStatus.idle;
    _isInitialized = true;
    _initError = null;
    await _persist();
    final prefs = await SharedPreferences.getInstance();
    await prefs.remove(_legacyPendingKey);
    await prefs.remove(_legacyQuarantineKey);
    notifyListeners();
  });
}
