import 'dart:async';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import '../api/aegis_api_client.dart';
import '../auth/auth_session_manager.dart';
import '../health_data_provider.dart';
import '../sync/vitals_sync_queue.dart';
import '../vault_service.dart';
import 'watch_connection_state.dart';

/// Low-level transport contract over `com.hai.aegis/health_connect` S3 methods
/// so [HealthConnectSyncService] is 100% unit-testable.
abstract class HealthConnectSyncChannelClient {
  Future<Map<String, dynamic>> getWellnessSyncStatus();
  Future<Map<String, dynamic>> requestWellnessPermissions();
  Future<Map<String, dynamic>> pullIncrementalChanges({
    String? changesToken,
    String? previousGrantedTypesSignature,
    int fallbackLookbackHours = 48,
    String? patientId,
  });
  Future<bool> scheduleBackgroundSync({
    required String patientId,
    int intervalMinutes = 30,
    String? seedChangesToken,
    String? seedGrantedSignature,
  });
  Future<bool> cancelBackgroundSync();
  Future<Map<String, dynamic>> drainBackgroundBuffer({
    required String patientId,
  });
  Future<bool> acknowledgeBackgroundBuffer({
    required String patientId,
    required int snapshotSeq,
    String? nextChangesToken,
    String? nextGrantedSignature,
  });
  Future<bool> clearPatientBackgroundState();
  Future<bool> runBackgroundWorkerNow({
    required String patientId,
    String? seedChangesToken,
    String? seedGrantedSignature,
  });
}

/// HR-04 Phase 3 extension over `com.hai.aegis/health_connect` for the unified 60m
/// Samsung Health Data SDK (primary) + Health Connect (fallback) background sync worker.
abstract class UnifiedHealthMetricsChannelClient
    implements HealthConnectSyncChannelClient {
  Future<bool> bindHealthMetricsSession({
    required String patientId,
    required String cycleId,
    required String apiBaseUrl,
    required String accessToken,
    int? cycleFloorUtcMs,
    int intervalMinutes = 60,
    bool schedulePeriodic = true,
  });

  Future<Map<String, dynamic>> getHealthMetricsSyncStatus();

  Future<Map<String, dynamic>> requestSamsungDataPermissions();

  Future<bool> runHealthMetricsSyncNow({int delaySeconds = 0});
}

/// Production MethodChannel client backed by Android's `HealthConnectBridge.kt`.
class MethodChannelHealthConnectSyncClient
    implements UnifiedHealthMetricsChannelClient {
  static const MethodChannel _channel =
      MethodChannel('com.hai.aegis/health_connect');

  const MethodChannelHealthConnectSyncClient();

  @override
  Future<Map<String, dynamic>> getWellnessSyncStatus() async {
    final raw = await _channel.invokeMethod<dynamic>('getWellnessSyncStatus');
    return _normalizeMap(raw);
  }

  @override
  Future<Map<String, dynamic>> requestWellnessPermissions() async {
    final raw =
        await _channel.invokeMethod<dynamic>('requestWellnessPermissions');
    return _normalizeMap(raw);
  }

  @override
  Future<Map<String, dynamic>> pullIncrementalChanges({
    String? changesToken,
    String? previousGrantedTypesSignature,
    int fallbackLookbackHours = 48,
    String? patientId,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'pullIncrementalChanges',
      <String, dynamic>{
        'changesToken': ?changesToken,
        'previousGrantedTypesSignature': ?previousGrantedTypesSignature,
        'fallbackLookbackHours': fallbackLookbackHours,
        'patientId': ?patientId,
      },
    );
    return _normalizeMap(raw);
  }

  @override
  Future<bool> scheduleBackgroundSync({
    required String patientId,
    int intervalMinutes = 30,
    String? seedChangesToken,
    String? seedGrantedSignature,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'scheduleBackgroundSync',
      <String, dynamic>{
        'patientId': patientId,
        'intervalMinutes': intervalMinutes,
        'seedChangesToken': ?seedChangesToken,
        'seedGrantedSignature': ?seedGrantedSignature,
      },
    );
    return raw == true;
  }

  @override
  Future<bool> cancelBackgroundSync() async {
    final raw = await _channel.invokeMethod<dynamic>('cancelBackgroundSync');
    return raw == true;
  }

  @override
  Future<Map<String, dynamic>> drainBackgroundBuffer({
    required String patientId,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'drainBackgroundBuffer',
      <String, dynamic>{'patientId': patientId},
    );
    return _normalizeMap(raw);
  }

  @override
  Future<bool> acknowledgeBackgroundBuffer({
    required String patientId,
    required int snapshotSeq,
    String? nextChangesToken,
    String? nextGrantedSignature,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'acknowledgeBackgroundBuffer',
      <String, dynamic>{
        'patientId': patientId,
        'snapshotSeq': snapshotSeq,
        'nextChangesToken': ?nextChangesToken,
        'nextGrantedSignature': ?nextGrantedSignature,
      },
    );
    return raw == true;
  }

  @override
  Future<bool> clearPatientBackgroundState() async {
    final raw =
        await _channel.invokeMethod<dynamic>('clearPatientBackgroundState');
    return raw == true;
  }

  @override
  Future<bool> runBackgroundWorkerNow({
    required String patientId,
    String? seedChangesToken,
    String? seedGrantedSignature,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'runBackgroundWorkerNow',
      <String, dynamic>{
        'patientId': patientId,
        'seedChangesToken': ?seedChangesToken,
        'seedGrantedSignature': ?seedGrantedSignature,
      },
    );
    return raw == true;
  }

  @override
  Future<bool> bindHealthMetricsSession({
    required String patientId,
    required String cycleId,
    required String apiBaseUrl,
    required String accessToken,
    int? cycleFloorUtcMs,
    int intervalMinutes = 60,
    bool schedulePeriodic = true,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'bindHealthMetricsSession',
      <String, dynamic>{
        'patientId': patientId,
        'cycleId': cycleId,
        'apiBaseUrl': apiBaseUrl,
        'accessToken': accessToken,
        if (cycleFloorUtcMs != null) 'cycleFloorUtcMs': cycleFloorUtcMs,
        'intervalMinutes': intervalMinutes,
        'schedulePeriodic': schedulePeriodic,
      },
    );
    return raw == true;
  }

  @override
  Future<Map<String, dynamic>> getHealthMetricsSyncStatus() async {
    final raw =
        await _channel.invokeMethod<dynamic>('getHealthMetricsSyncStatus');
    return _normalizeMap(raw);
  }

  @override
  Future<Map<String, dynamic>> requestSamsungDataPermissions() async {
    final raw =
        await _channel.invokeMethod<dynamic>('requestSamsungDataPermissions');
    return _normalizeMap(raw);
  }

  @override
  Future<bool> runHealthMetricsSyncNow({int delaySeconds = 0}) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'runHealthMetricsSyncNow',
      <String, dynamic>{'delaySeconds': delaySeconds},
    );
    return raw == true;
  }

  static Map<String, dynamic> _normalizeMap(dynamic raw) {
    if (raw is Map) {
      return raw.map((k, v) => MapEntry(k.toString(), v));
    }
    return const <String, dynamic>{};
  }
}

/// Immutable diagnostic & UI snapshot of S3 Health Connect background synchronization.
@immutable
class HealthConnectSyncState {
  final bool isSyncing;
  final String sdkStatus;
  final bool samsungHealthInstalled;
  final bool hasAnyReadPermission;
  final bool hasBackgroundPermission;
  final bool backgroundSyncScheduled;
  final DateTime? lastSyncAtUtc;
  final String? lastSyncMode;
  final String? lastSyncedTimezone;
  final int lastSyncedRecordCount;
  final int lastReconciledCount;
  final int bufferedWorkerRecordCount;
  final String? lastError;
  final Map<String, bool> metricPermissions;
  final Map<String, int> metricSyncedCounts;

  const HealthConnectSyncState({
    this.isSyncing = false,
    this.sdkStatus = 'unknown',
    this.samsungHealthInstalled = false,
    this.hasAnyReadPermission = false,
    this.hasBackgroundPermission = false,
    this.backgroundSyncScheduled = false,
    this.lastSyncAtUtc,
    this.lastSyncMode,
    this.lastSyncedTimezone,
    this.lastSyncedRecordCount = 0,
    this.lastReconciledCount = 0,
    this.bufferedWorkerRecordCount = 0,
    this.lastError,
    this.metricPermissions = const <String, bool>{},
    this.metricSyncedCounts = const <String, int>{},
  });

  HealthConnectSyncState copyWith({
    bool? isSyncing,
    String? sdkStatus,
    bool? samsungHealthInstalled,
    bool? hasAnyReadPermission,
    bool? hasBackgroundPermission,
    bool? backgroundSyncScheduled,
    DateTime? lastSyncAtUtc,
    bool clearLastSyncAtUtc = false,
    String? lastSyncMode,
    bool clearLastSyncMode = false,
    String? lastSyncedTimezone,
    bool clearLastSyncedTimezone = false,
    int? lastSyncedRecordCount,
    int? lastReconciledCount,
    int? bufferedWorkerRecordCount,
    String? lastError,
    bool clearLastError = false,
    Map<String, bool>? metricPermissions,
    Map<String, int>? metricSyncedCounts,
  }) {
    return HealthConnectSyncState(
      isSyncing: isSyncing ?? this.isSyncing,
      sdkStatus: sdkStatus ?? this.sdkStatus,
      samsungHealthInstalled:
          samsungHealthInstalled ?? this.samsungHealthInstalled,
      hasAnyReadPermission: hasAnyReadPermission ?? this.hasAnyReadPermission,
      hasBackgroundPermission:
          hasBackgroundPermission ?? this.hasBackgroundPermission,
      backgroundSyncScheduled:
          backgroundSyncScheduled ?? this.backgroundSyncScheduled,
      lastSyncAtUtc:
          clearLastSyncAtUtc ? null : (lastSyncAtUtc ?? this.lastSyncAtUtc),
      lastSyncMode:
          clearLastSyncMode ? null : (lastSyncMode ?? this.lastSyncMode),
      lastSyncedTimezone: clearLastSyncedTimezone
          ? null
          : (lastSyncedTimezone ?? this.lastSyncedTimezone),
      lastSyncedRecordCount:
          lastSyncedRecordCount ?? this.lastSyncedRecordCount,
      lastReconciledCount: lastReconciledCount ?? this.lastReconciledCount,
      bufferedWorkerRecordCount:
          bufferedWorkerRecordCount ?? this.bufferedWorkerRecordCount,
      lastError: clearLastError ? null : (lastError ?? this.lastError),
      metricPermissions: metricPermissions ?? this.metricPermissions,
      metricSyncedCounts: metricSyncedCounts ?? this.metricSyncedCounts,
    );
  }
}

/// Summary of one S3 sync execution.
@immutable
class HealthConnectSyncResult {
  final bool performed;
  final String syncMode;
  final int enqueuedCount;
  final int reconciledCount;
  final bool timezoneSynced;
  final bool tokenExpiredRecovered;
  final String? errorMessage;

  const HealthConnectSyncResult({
    required this.performed,
    required this.syncMode,
    this.enqueuedCount = 0,
    this.reconciledCount = 0,
    this.timezoneSynced = false,
    this.tokenExpiredRecovered = false,
    this.errorMessage,
  });
}

/// S3 Automatic Background Health Connect Sync Coordinator.
///
/// Integrates native `HealthConnectSyncEngine` + `HealthConnectBackgroundWorker` with
/// existing `VaultService`, `HealthDataProvider`, `VitalsSyncQueue`, and `AegisApiClient`.
///
/// Key Safety Invariants:
/// - Strict patient/cycle/epoch fencing across every async step.
/// - Per-patient encrypted persistence of `changesToken`, `grantedTypesSignature`,
///   pending reconciliation IDs, and timezone state in `VaultService`.
/// - All synced measurements use `isHistorical: false`, `isSimulated: false`,
///   `ingestion_mode: 'sync_backfill'`, `triggerLiveMonitoring: false`, and
///   `attachActiveWorkoutSession: false` -> ZERO false Mode 2 triggers!
/// - Preserves authentic UTC timestamps and honest `hardware_origin_verified` provenance.
/// - Automatically reconciles Health Connect `DeletionChange` and `UpsertionChange`
///   via `POST /api/v1/vitals/sync-reconcile` without touching S2 historical baselines.
class HealthConnectSyncService extends ChangeNotifier {
  static const String _vaultAuxNamespace = 'hc_sync_s3_v1';
  static const Duration defaultAutoSyncDebounce = Duration(seconds: 60);
  static const Duration maxFutureClockSkew = Duration(seconds: 60);

  final HealthConnectSyncChannelClient _channelClient;
  final AegisApiClient _apiClient;
  final VaultService _vaultService;
  final HealthDataProvider _healthDataProvider;
  final VitalsSyncQueue _syncQueue;
  final AuthSessionManager _authSessionManager;
  final DateTime Function() _nowProvider;
  final Duration autoSyncDebounce;

  HealthConnectSyncState _state = const HealthConnectSyncState();
  HealthConnectSyncState get state => _state;

  bool _isDisposed = false;
  bool _syncInFlight = false;
  int _fenceEpoch = 0;
  DateTime? _lastAutoSyncAttemptUtc;
  String? _observedPatientId;
  String? _observedCycleId;
  bool _clearedUnauthenticatedWorker = false;

  HealthConnectSyncService({
    HealthConnectSyncChannelClient? channelClient,
    required AegisApiClient apiClient,
    required VaultService vaultService,
    required HealthDataProvider healthDataProvider,
    required VitalsSyncQueue syncQueue,
    required AuthSessionManager authSessionManager,
    DateTime Function()? nowProvider,
    this.autoSyncDebounce = defaultAutoSyncDebounce,
  })  : _channelClient =
            channelClient ?? const MethodChannelHealthConnectSyncClient(),
        _apiClient = apiClient,
        _vaultService = vaultService,
        _healthDataProvider = healthDataProvider,
        _syncQueue = syncQueue,
        _authSessionManager = authSessionManager,
        _nowProvider = nowProvider ?? (() => DateTime.now().toUtc()) {
    _syncQueue.addListener(_onDependenciesChanged);
    _authSessionManager.addListener(_onDependenciesChanged);
  }

  void _emit(HealthConnectSyncState next) {
    if (_isDisposed) return;
    _state = next;
    notifyListeners();
  }

  void _onDependenciesChanged() {
    if (_isDisposed) return;
    // HR-03A (CRITICAL-1): Wait until AuthSessionManager has finished loading persisted
    // session before treating null patient as logged-out on cold start.
    if (!_authSessionManager.isInitialized) {
      return;
    }
    final currentPatient = _activePatientId;
    final currentCycle = _activeConfirmedCycleId;

    // P2-1: Cold-start unauthenticated/expired cleanup — cancel any lingering WorkManager job
    // from a prior session so background worker does not keep waking up while logged out.
    if (currentPatient == null) {
      if (_observedPatientId != null ||
          (!_clearedUnauthenticatedWorker &&
              (_authSessionManager.status == AuthSessionStatus.unauthenticated ||
                  _authSessionManager.status == AuthSessionStatus.expired))) {
        _clearedUnauthenticatedWorker = true;
        unawaited(resetForPatientSwitch());
      }
      _observedPatientId = null;
      _observedCycleId = null;
      return;
    }

    _clearedUnauthenticatedWorker = false;

    // Detect patient switch -> immediate reset & native worker cancel
    if (_observedPatientId != null && currentPatient != _observedPatientId) {
      unawaited(resetForPatientSwitch());
      _observedPatientId = currentPatient;
      _observedCycleId = currentCycle;
      return;
    }

    final bool becameReady = currentCycle != null &&
        (_observedPatientId != currentPatient ||
            _observedCycleId != currentCycle);

    _observedPatientId = currentPatient;
    _observedCycleId = currentCycle;

    if (becameReady) {
      unawaited(onActiveSessionReady());
    }
  }

  String? get _activePatientId {
    if (_authSessionManager.status != AuthSessionStatus.authenticated) {
      return null;
    }
    final pid = _authSessionManager.confirmedAttributionPatientId?.trim();
    if (pid == null || pid.isEmpty) return null;
    return pid;
  }

  String? get _activeConfirmedCycleId {
    if (!_syncQueue.isCycleConfirmedByServer) return null;
    final cid = _syncQueue.activeCycleId?.trim();
    if (cid == null || cid.isEmpty) return null;
    return cid;
  }

  bool _isFenceValid({
    required int expectedEpoch,
    required String expectedPatientId,
    required String expectedCycleId,
  }) {
    if (_isDisposed || _fenceEpoch != expectedEpoch) return false;
    return _activePatientId == expectedPatientId &&
        _activeConfirmedCycleId == expectedCycleId;
  }

  /// Called automatically when an authenticated patient has a server-confirmed active cycle
  /// or when the app resumes into foreground.
  Future<void> onActiveSessionReady({bool force = false}) async {
    if (_isDisposed) return;
    final pid = _activePatientId;
    final cid = _activeConfirmedCycleId;
    if (pid == null || cid == null) return;

    final nowUtc = _nowProvider().toUtc();
    if (!force &&
        _lastAutoSyncAttemptUtc != null &&
        nowUtc.difference(_lastAutoSyncAttemptUtc!) < autoSyncDebounce) {
      return;
    }
    _lastAutoSyncAttemptUtc = nowUtc;

    await _bindUnifiedHealthMetricsSession(
      patientId: pid,
      cycleId: cid,
    );

    await refreshStatus();
    if (_state.hasAnyReadPermission) {
      await syncNow();
    }
  }

  /// HR-04 Phase 3: Binds active patient/cycle/auth credentials to Android's hardware-encrypted
  /// [HealthMetricsCursorStore] and schedules the single unified 60m [HealthMetricsSyncWorker]
  /// (Samsung Health Data SDK primary + Health Connect automatic fallback).
  Future<bool> _bindUnifiedHealthMetricsSession({
    required String patientId,
    required String cycleId,
    DateTime? cycleFloorUtc,
  }) async {
    final client = _channelClient;
    if (client is! UnifiedHealthMetricsChannelClient) return false;
    try {
      String? token = await _authSessionManager.getValidAccessToken();
      token ??= await _apiClient.getAuthToken();
      if (token == null || token.trim().isEmpty) return false;
      final baseUrl = _apiClient.baseUrl.trim();
      if (baseUrl.isEmpty) return false;
      return await client.bindHealthMetricsSession(
        patientId: patientId,
        cycleId: cycleId,
        apiBaseUrl: baseUrl,
        accessToken: token.trim(),
        cycleFloorUtcMs: cycleFloorUtc?.toUtc().millisecondsSinceEpoch,
        intervalMinutes: 60,
        schedulePeriodic: true,
      );
    } on MissingPluginException {
      return false;
    } catch (e) {
      debugPrint('[HealthConnectSyncService] Unified session bind warning: $e');
      return false;
    }
  }

  /// Requests strictly READ-ONLY Samsung Health Data SDK permissions (13 approved metrics).
  Future<Map<String, dynamic>> requestSamsungHealthDataPermissions() async {
    final client = _channelClient;
    if (client is! UnifiedHealthMetricsChannelClient) {
      return const <String, dynamic>{'available': false, 'error': 'unsupported_client'};
    }
    try {
      return await client.requestSamsungDataPermissions();
    } on MissingPluginException {
      return const <String, dynamic>{'available': false, 'error': 'missing_plugin'};
    } catch (e) {
      return <String, dynamic>{'available': false, 'error': '$e'};
    }
  }

  /// Queries unified HR-04 status (Samsung Health Data SDK + 60m production worker).
  Future<Map<String, dynamic>> getUnifiedHealthMetricsStatus() async {
    final client = _channelClient;
    if (client is! UnifiedHealthMetricsChannelClient) {
      return const <String, dynamic>{};
    }
    try {
      return await client.getHealthMetricsSyncStatus();
    } on MissingPluginException {
      return const <String, dynamic>{};
    } catch (_) {
      return const <String, dynamic>{};
    }
  }

  /// Controlled trigger for the EXACT SAME production 60m worker without waiting 60 minutes.
  Future<bool> runUnifiedHealthMetricsSyncNow({int delaySeconds = 0}) async {
    final client = _channelClient;
    if (client is! UnifiedHealthMetricsChannelClient) return false;
    final pid = _activePatientId;
    final cid = _activeConfirmedCycleId;
    if (pid != null && cid != null) {
      await _bindUnifiedHealthMetricsSession(patientId: pid, cycleId: cid);
    }
    try {
      return await client.runHealthMetricsSyncNow(delaySeconds: delaySeconds);
    } on MissingPluginException {
      return false;
    } catch (_) {
      return false;
    }
  }

  /// Queries Health Connect S3 permission & WorkManager status without prompting UI.
  Future<HealthConnectSyncState> refreshStatus() async {
    try {
      final raw = await _channelClient.getWellnessSyncStatus();
      final sdkStatus = raw['sdkStatus']?.toString() ?? 'unavailable';
      final samsungInstalled = raw['samsungHealthInstalled'] == true;
      final hasAny = raw['hasAnyReadPermission'] == true;
      final hasBg = raw['hasBackgroundPermission'] == true;
      final metricPerms = _parseBoolMap(raw['metricPermissions']);
      final workerMap = _asStringMap(raw['workerStatus']);
      final scheduled = workerMap['scheduled'] == true;
      final bufferedCount =
          (workerMap['bufferedRecordCount'] as num?)?.toInt() ?? 0;

      final next = _state.copyWith(
        sdkStatus: sdkStatus,
        samsungHealthInstalled: samsungInstalled,
        hasAnyReadPermission: hasAny,
        hasBackgroundPermission: hasBg,
        backgroundSyncScheduled: scheduled,
        bufferedWorkerRecordCount: bufferedCount,
        metricPermissions: metricPerms,
        clearLastError: true,
      );
      _emit(next);
      return next;
    } on MissingPluginException {
      final next = _state.copyWith(
        sdkStatus: 'unavailable',
        hasAnyReadPermission: false,
        hasBackgroundPermission: false,
        backgroundSyncScheduled: false,
      );
      _emit(next);
      return next;
    } catch (e) {
      final next = _state.copyWith(lastError: 'Status check failed: $e');
      _emit(next);
      return next;
    }
  }

  /// Launches the native Android Health Connect permission dialog for all S3 wellness metrics
  /// plus `READ_HEALTH_DATA_IN_BACKGROUND`. Automatically schedules WorkManager and pulls data
  /// if permissions are granted.
  Future<HealthConnectSyncState> requestWellnessPermissions() async {
    try {
      final raw = await _channelClient.requestWellnessPermissions();
      final hasAny = raw['hasAnyReadPermission'] == true;
      final hasBg = raw['hasBackgroundPermission'] == true;
      final metricPerms = _parseBoolMap(raw['metricPermissions']);

      final next = _state.copyWith(
        sdkStatus: 'available',
        hasAnyReadPermission: hasAny,
        hasBackgroundPermission: hasBg,
        metricPermissions: metricPerms,
        clearLastError: true,
      );
      _emit(next);

      if (hasAny && _activePatientId != null && _activeConfirmedCycleId != null) {
        await syncNow();
      }
      return _state;
    } on MissingPluginException {
      final next = _state.copyWith(
        sdkStatus: 'unavailable',
        lastError: 'Health Connect is only available on Android devices.',
      );
      _emit(next);
      return next;
    } catch (e) {
      final next = _state.copyWith(
        lastError: 'Permission request failed: $e',
      );
      _emit(next);
      return next;
    }
  }

  /// Triggers an immediate one-shot WorkManager background worker run (for diagnostics & verification).
  Future<bool> runBackgroundWorkerNow() async {
    final pid = _activePatientId;
    if (pid == null) return false;
    final persisted = await _vaultService.readPatientScopedAuxState(
      _vaultAuxNamespace,
      patientIdOverride: pid,
    );
    try {
      return await _channelClient.runBackgroundWorkerNow(
        patientId: pid,
        seedChangesToken: persisted['changes_token']?.toString(),
        seedGrantedSignature: persisted['granted_types_signature']?.toString(),
      );
    } on MissingPluginException {
      return false;
    } catch (_) {
      return false;
    }
  }

  /// Executes a complete S3 incremental sync pass:
  /// 1. Drains private WorkManager background buffer (strictly patient-matched).
  /// 2. Pulls incremental Health Connect changes via `ChangesToken` (or bounded fallback).
  /// 3. Synchronizes patient's IANA timezone when changed.
  /// 4. Reconciles Health Connect `DeletionChange` / `UpsertionChange` on Backend.
  /// 5. Maps & enqueues canonical `HealthMeasurement`s with `ingestion_mode='sync_backfill'`
  ///    and `triggerLiveMonitoring=false` (ZERO Mode 2 triggers).
  /// 6. Persists updated per-patient sync state into encrypted `VaultService` and ensures
  ///    WorkManager periodic sync is scheduled.
  Future<HealthConnectSyncResult> syncNow({
    bool forceBackfill = false,
    int fallbackLookbackHours = 48,
  }) async {
    if (_isDisposed) {
      return const HealthConnectSyncResult(
        performed: false,
        syncMode: 'disposed',
      );
    }
    if (_syncInFlight) {
      return const HealthConnectSyncResult(
        performed: false,
        syncMode: 'in_flight',
      );
    }

    final patientId = _activePatientId;
    final cycleId = _activeConfirmedCycleId;
    if (patientId == null || cycleId == null) {
      return const HealthConnectSyncResult(
        performed: false,
        syncMode: 'session_not_ready',
      );
    }

    final int expectedEpoch = _fenceEpoch;
    _syncInFlight = true;
    _emit(_state.copyWith(isSyncing: true, clearLastError: true));

    try {
      // 1. Load encrypted per-patient sync cursor from VaultService
      final persisted = Map<String, dynamic>.from(
        await _vaultService.readPatientScopedAuxState(
          _vaultAuxNamespace,
          patientIdOverride: patientId,
        ),
      );
      if (!_isFenceValid(
        expectedEpoch: expectedEpoch,
        expectedPatientId: patientId,
        expectedCycleId: cycleId,
      )) {
        return const HealthConnectSyncResult(
          performed: false,
          syncMode: 'fenced_out',
        );
      }

      final String? persistedCycleId = persisted['cycle_id']?.toString().trim();
      final bool isCycleRollover = persistedCycleId != null &&
          persistedCycleId.isNotEmpty &&
          persistedCycleId != cycleId;

      DateTime? cycleFloorUtc;
      String? currentToken;
      String? currentSig;
      final Set<String> pendingDeleted;
      final Set<String> pendingReplaced;
      final Map<String, int> cumulativeCounts;

      if (isCycleRollover) {
        // HR-03A (G-04B / M-02): NEO cycle transition for the SAME patient!
        // Clear native WorkManager buffer & changes_token so Cycle N Health Connect samples
        // can NEVER drain into Cycle N+1, and establish a strict `cycle_floor_utc` boundary.
        cycleFloorUtc = _nowProvider().toUtc();
        currentToken = null;
        currentSig = null;
        pendingDeleted = <String>{};
        pendingReplaced = <String>{};
        cumulativeCounts = <String, int>{};
        try {
          await _channelClient.clearPatientBackgroundState();
        } on MissingPluginException {
          // Non-Android / unit test environment
        } catch (e) {
          debugPrint('[HealthConnectSyncService] Cycle-rollover native clear warning: $e');
        }
        // HIGH-3 fix: Immediately re-bind the unified 60m HealthMetricsSyncWorker with the new
        // cycleId and strict cycleFloorUtc so early returns below (e.g. HC no_permissions /
        // unavailable / error) NEVER leave the unified worker cancelled or unbound!
        await _bindUnifiedHealthMetricsSession(
          patientId: patientId,
          cycleId: cycleId,
          cycleFloorUtc: cycleFloorUtc,
        );
      } else {
        cycleFloorUtc = DateTime.tryParse(
          persisted['cycle_floor_utc']?.toString().trim() ?? '',
        )?.toUtc();
        currentToken =
            forceBackfill ? null : persisted['changes_token']?.toString();
        currentSig =
            forceBackfill ? null : persisted['granted_types_signature']?.toString();
        pendingDeleted =
            _parseStringList(persisted['pending_deleted_record_ids']).toSet();
        pendingReplaced =
            _parseStringList(persisted['pending_replaced_record_ids']).toSet();
        cumulativeCounts = _parseIntMap(persisted['metric_synced_counts']);
      }
      final String? lastSyncedTz = persisted['last_synced_timezone']?.toString();
      final String? lastSyncedTzCycle =
          persisted['last_synced_timezone_cycle_id']?.toString();

      // 2. Non-destructive peek of WorkManager private buffer (P1-2: acknowledged only after enqueue + Vault write!)
      final workerRecords = <Map<String, dynamic>>[];
      final workerDeletedIds = <String>{};
      final workerUpsertedIds = <String>{};
      bool workerBufferMatched = false;
      int workerSnapshotSeq = 0;
      String? deviceTimezone;
      try {
        final drained = await _channelClient.drainBackgroundBuffer(
          patientId: patientId,
        );
        if (drained['patientMatched'] == true) {
          workerBufferMatched = true;
          workerSnapshotSeq = (drained['snapshotSeq'] as num?)?.toInt() ?? 0;
          workerRecords.addAll(_parseListOfMaps(drained['records']));
          workerDeletedIds.addAll(_parseStringList(drained['deletedRecordIds']));
          workerUpsertedIds.addAll(_parseStringList(drained['upsertedRecordIds']));
          final workerToken = drained['changesToken']?.toString();
          final workerSig = drained['grantedTypesSignature']?.toString();
          if (!forceBackfill && workerToken != null && workerToken.isNotEmpty) {
            currentToken = workerToken;
          }
          if (!forceBackfill && workerSig != null && workerSig.isNotEmpty) {
            currentSig = workerSig;
          }
          final workerTz = drained['deviceTimezone']?.toString();
          if (workerTz != null && workerTz.trim().isNotEmpty) {
            deviceTimezone = workerTz.trim();
          }
        }
      } on MissingPluginException {
        return const HealthConnectSyncResult(
          performed: false,
          syncMode: 'unavailable',
        );
      } catch (e) {
        debugPrint('[HealthConnectSyncService] Background buffer peek warning: $e');
      }

      if (!_isFenceValid(
        expectedEpoch: expectedEpoch,
        expectedPatientId: patientId,
        expectedCycleId: cycleId,
      )) {
        return const HealthConnectSyncResult(
          performed: false,
          syncMode: 'fenced_out',
        );
      }

      // 3. Pull incremental changes from Health Connect (ChangesToken or fallback recovery)
      final pull = await _channelClient.pullIncrementalChanges(
        changesToken: currentToken,
        previousGrantedTypesSignature: currentSig,
        fallbackLookbackHours: fallbackLookbackHours,
        patientId: patientId,
      );

      if (!_isFenceValid(
        expectedEpoch: expectedEpoch,
        expectedPatientId: patientId,
        expectedCycleId: cycleId,
      )) {
        return const HealthConnectSyncResult(
          performed: false,
          syncMode: 'fenced_out',
        );
      }

      final String sdkStatus = pull['sdkStatus']?.toString() ?? 'unavailable';
      final String syncMode = pull['syncMode']?.toString() ?? 'unknown';
      final bool tokenExpiredRecovered = pull['tokenExpiredRecovered'] == true;
      final String? nextToken = pull['nextChangesToken']?.toString();
      final String? nextSig = pull['grantedTypesSignature']?.toString();
      final String? pullTz = pull['deviceTimezone']?.toString();
      if (pullTz != null && pullTz.trim().isNotEmpty) {
        deviceTimezone = pullTz.trim();
      }

      if (sdkStatus != 'available' || syncMode == 'no_permissions') {
        _emit(
          _state.copyWith(
            isSyncing: false,
            sdkStatus: sdkStatus,
            hasAnyReadPermission: syncMode != 'no_permissions' && sdkStatus == 'available',
            lastSyncMode: syncMode,
          ),
        );
        return HealthConnectSyncResult(
          performed: false,
          syncMode: syncMode,
        );
      }

      final fgRecords = _parseListOfMaps(pull['records']);
      final fgDeletedIds = _parseStringList(pull['deletedRecordIds']).toSet();
      final fgUpsertedIds = (syncMode == 'incremental')
          ? _parseStringList(pull['upsertedRecordIds']).toSet()
          : <String>{};

      // P1-4: Respect chronological change order across worker buffer -> foreground pull
      // so a DeletionChange NEVER gets resurrected by a stale UpsertionChange in the same sync!
      final effectiveDeletedIds = <String>{
        ...pendingDeleted,
        ...workerDeletedIds.difference(fgUpsertedIds),
        ...fgDeletedIds,
      };
      pendingDeleted
        ..clear()
        ..addAll(effectiveDeletedIds);

      pendingReplaced
        ..addAll(workerUpsertedIds)
        ..addAll(fgUpsertedIds)
        ..removeAll(effectiveDeletedIds);

      // Filter out any record superseded by a DeletionChange (or older worker copy replaced by fg copy)
      final fgUpsertedRecordIds = fgRecords
          .map((r) => r['hcRecordId']?.toString().trim() ?? '')
          .where((id) => id.isNotEmpty)
          .toSet();
      final combinedRecords = <Map<String, dynamic>>[
        for (final r in workerRecords)
          if (!effectiveDeletedIds.contains(r['hcRecordId']?.toString().trim()) &&
              !fgUpsertedRecordIds.contains(r['hcRecordId']?.toString().trim()))
            r,
        for (final r in fgRecords)
          if (!effectiveDeletedIds.contains(r['hcRecordId']?.toString().trim()))
            r,
      ];

      // P2-4: Sort ascending by measuredAtEpochMs so _latestMeasurement & Vault smartWatchMetrics
      // always reflect the chronologically newest reading (never overwritten by older backfill rows).
      combinedRecords.sort((a, b) {
        final tsA = (a['measuredAtEpochMs'] as num?)?.toInt() ?? 0;
        final tsB = (b['measuredAtEpochMs'] as num?)?.toInt() ?? 0;
        return tsA.compareTo(tsB);
      });

      // 4. Sync patient's IANA timezone if changed or new cycle.
      // E2E-01 Defect #5: Defer PUT /api/v1/client/wellness/timezone while a NEO cycle is
      // still in `pending_reassessment` (backend rejects with 409 Conflict until active),
      // leaving `effectiveSyncedTzCycle` unchanged so timezone syncs immediately upon activation.
      bool timezoneSynced = false;
      String? effectiveSyncedTz = lastSyncedTz;
      String? effectiveSyncedTzCycle = lastSyncedTzCycle;
      final bool isCycleActiveInVault = _vaultService.isConsiliumCompleted &&
          (_vaultService.consiliumCycleId?.trim() == cycleId);
      final bool isPendingReassessmentCycle = !isCycleActiveInVault &&
          (_syncQueue.activeCycleServerStatus == 'pending_reassessment' ||
              (_vaultService.isNeoReassessment &&
                  !_vaultService.isConsiliumCompleted));
      if (!isPendingReassessmentCycle &&
          deviceTimezone != null &&
          deviceTimezone.isNotEmpty &&
          (deviceTimezone != lastSyncedTz || cycleId != lastSyncedTzCycle)) {
        try {
          await _apiClient.updateWellnessTimezone(deviceTimezone);
          timezoneSynced = true;
          effectiveSyncedTz = deviceTimezone;
          effectiveSyncedTzCycle = cycleId;
        } catch (e) {
          debugPrint('[HealthConnectSyncService] Timezone sync retryable error: $e');
        }
      }

      if (!_isFenceValid(
        expectedEpoch: expectedEpoch,
        expectedPatientId: patientId,
        expectedCycleId: cycleId,
      )) {
        return const HealthConnectSyncResult(
          performed: false,
          syncMode: 'fenced_out',
        );
      }

      // 5. Reconcile deletions & upserted replacements BEFORE enqueueing updated versions
      int reconciledCount = 0;
      bool replaceReconcileBlocked = false;
      if (pendingDeleted.isNotEmpty || pendingReplaced.isNotEmpty) {
        try {
          final recResp = await _apiClient.reconcileVitalsSync(
            cycleId: cycleId,
            deletedRecordIds: pendingDeleted.toList(),
            replacedRecordIds: pendingReplaced.toList(),
          );
          reconciledCount =
              ((recResp['soft_deleted_count'] as num?)?.toInt() ?? 0) +
                  ((recResp['replaced_count'] as num?)?.toInt() ?? 0);
          pendingDeleted.clear();
          pendingReplaced.clear();
        } catch (e) {
          // P1-1: If UpsertionChange replacement reconciliation failed (e.g. offline/503),
          // DO NOT enqueue the updated replacement records and DO NOT advance changesToken/ack buffer!
          // Otherwise VitalsSyncQueue could upload the new version before reconcile runs on reconnect,
          // causing the retried reconcile to soft-delete the newly uploaded version.
          if (pendingReplaced.isNotEmpty) {
            replaceReconcileBlocked = true;
          }
          debugPrint(
            '[HealthConnectSyncService] Sync reconciliation deferred (will retry): $e',
          );
        }
      }

      if (!_isFenceValid(
        expectedEpoch: expectedEpoch,
        expectedPatientId: patientId,
        expectedCycleId: cycleId,
      )) {
        return const HealthConnectSyncResult(
          performed: false,
          syncMode: 'fenced_out',
        );
      }

      // 6. Deduplicate merged worker+foreground batch by (sampleKey, lastModifiedEpochMs)
      //    and map into canonical HealthMeasurements with ZERO Mode 2 triggering!
      final nowUtc = _nowProvider().toUtc();
      final maxAllowedUtc = nowUtc.add(maxFutureClockSkew);
      final seenKeys = <String>{};
      int enqueuedCount = 0;
      bool anyEnqueueFailed = false;
      DateTime? newestMeasurementUtc;

      for (final rawRec in combinedRecords) {
        if (!_isFenceValid(
          expectedEpoch: expectedEpoch,
          expectedPatientId: patientId,
          expectedCycleId: cycleId,
        )) {
          return const HealthConnectSyncResult(
            performed: false,
            syncMode: 'fenced_out',
          );
        }

        final recId = rawRec['hcRecordId']?.toString().trim() ?? '';
        // P1-1: Hold back replacement records until their backend soft-delete reconciliation succeeds!
        if (replaceReconcileBlocked && pendingReplaced.contains(recId)) {
          continue;
        }

        final sampleKey = rawRec['sampleKey']?.toString().trim() ?? '';
        final lastModMs = (rawRec['lastModifiedEpochMs'] as num?)?.toInt() ?? 0;
        final dedupKey = '$sampleKey@$lastModMs';
        if (sampleKey.isEmpty || !seenKeys.add(dedupKey)) {
          continue;
        }

        final mapped = _mapRawRecordToMeasurement(
          rawRec,
          ingestedAtUtc: nowUtc,
          maxAllowedUtc: maxAllowedUtc,
        );
        if (mapped == null) continue;
        // HR-03A (G-04B / M-02): On NEO cycles (`cycleFloorUtc != null`), strictly exclude
        // pre-transition Health Connect samples (even on expired-token 48h fallback), while
        // preserving Cycle 1's initial 48h `sync_backfill` (`cycleFloorUtc == null`).
        if (cycleFloorUtc != null &&
            !mapped.measurement.timestamp.isAfter(cycleFloorUtc)) {
          continue;
        }

        final ok = await _healthDataProvider.ingestMeasurement(
          mapped.measurement,
          triggerLiveMonitoring: false,
          externalEventId: dedupKey,
          phaseOverride: mapped.phase,
          attachActiveWorkoutSession: false,
        );
        if (ok) {
          enqueuedCount++;
          final mType = mapped.metricType;
          cumulativeCounts[mType] = (cumulativeCounts[mType] ?? 0) + 1;
          if (newestMeasurementUtc == null ||
              mapped.measurement.timestamp.isAfter(newestMeasurementUtc)) {
            newestMeasurementUtc = mapped.measurement.timestamp;
          }
        } else {
          anyEnqueueFailed = true;
        }
      }

      // 7. Persist encrypted per-patient sync state ONLY if fence holds;
      //    NEVER advance changesToken or acknowledge background buffer if enqueue failed
      //    or UpsertionChange reconciliation was deferred (P1-1 + P1-2)!
      final bool safeToAdvanceCursor = !anyEnqueueFailed && !replaceReconcileBlocked;
      final String? tokenToPersist =
          safeToAdvanceCursor ? (nextToken ?? currentToken) : currentToken;
      final String? sigToPersist =
          safeToAdvanceCursor ? (nextSig ?? currentSig) : currentSig;

      if (_isFenceValid(
        expectedEpoch: expectedEpoch,
        expectedPatientId: patientId,
        expectedCycleId: cycleId,
      )) {
        await _vaultService.writePatientScopedAuxState(
          _vaultAuxNamespace,
          <String, dynamic>{
            'patient_id': patientId,
            'cycle_id': cycleId,
            if (cycleFloorUtc != null)
              'cycle_floor_utc': cycleFloorUtc.toIso8601String(),
            if (tokenToPersist != null && tokenToPersist.isNotEmpty)
              'changes_token': tokenToPersist,
            if (sigToPersist != null && sigToPersist.isNotEmpty)
              'granted_types_signature': sigToPersist,
            'last_sync_at_utc': nowUtc.toIso8601String(),
            'last_sync_mode': syncMode,
            'last_synced_timezone': ?effectiveSyncedTz,
            'last_synced_timezone_cycle_id': ?effectiveSyncedTzCycle,
            'pending_deleted_record_ids': pendingDeleted.toList(),
            'pending_replaced_record_ids': pendingReplaced.toList(),
            'metric_synced_counts': cumulativeCounts,
          },
          patientIdOverride: patientId,
        );

        // P2-1: Re-verify fence after async Vault write before touching WorkManager or UI state!
        if (!_isFenceValid(
          expectedEpoch: expectedEpoch,
          expectedPatientId: patientId,
          expectedCycleId: cycleId,
        )) {
          return const HealthConnectSyncResult(
            performed: false,
            syncMode: 'fenced_out',
          );
        }

        // P1-2: Second phase of safe buffer drain — acknowledge WorkManager buffer ONLY AFTER
        // enqueue & Vault persistence succeed!
        if (workerBufferMatched && safeToAdvanceCursor) {
          try {
            await _channelClient.acknowledgeBackgroundBuffer(
              patientId: patientId,
              snapshotSeq: workerSnapshotSeq,
              nextChangesToken: tokenToPersist,
              nextGrantedSignature: sigToPersist,
            );
          } catch (_) {}
        }

        // 8. Ensure unified 60m WorkManager periodic background sync is bound & scheduled for this patient
        await _bindUnifiedHealthMetricsSession(
          patientId: patientId,
          cycleId: cycleId,
          cycleFloorUtc: cycleFloorUtc,
        );
        bool scheduled = _state.backgroundSyncScheduled;
        try {
          scheduled = await _channelClient.scheduleBackgroundSync(
            patientId: patientId,
            intervalMinutes: 60,
            seedChangesToken: tokenToPersist,
            seedGrantedSignature: sigToPersist,
          );
        } catch (_) {}

        // P2-1: Re-verify fence after async WorkManager schedule before updating UI state!
        if (!_isFenceValid(
          expectedEpoch: expectedEpoch,
          expectedPatientId: patientId,
          expectedCycleId: cycleId,
        )) {
          return const HealthConnectSyncResult(
            performed: false,
            syncMode: 'fenced_out',
          );
        }

        // 9. Update WatchConnectionState lastSyncAtUtc if we received genuine watch data
        if (enqueuedCount > 0) {
          final currentConn = _healthDataProvider.watchConnectionState;
          if (currentConn.status == WatchConnectionStatus.healthConnectLinked ||
              currentConn.status == WatchConnectionStatus.stale) {
            _healthDataProvider.updateWatchConnectionState(
              currentConn.copyWith(
                status: WatchConnectionStatus.healthConnectLinked,
                lastSyncAtUtc: newestMeasurementUtc ?? nowUtc,
              ),
            );
          }
          // Kick outbound queue flush cleanly
          unawaited(
            _syncQueue.flush().catchError((_) {
              return const SyncResult(status: SyncStatus.retryableError);
            }),
          );
        }

        _emit(
          _state.copyWith(
            isSyncing: false,
            sdkStatus: sdkStatus,
            hasAnyReadPermission: true,
            backgroundSyncScheduled: scheduled,
            lastSyncAtUtc: nowUtc,
            lastSyncMode: syncMode,
            lastSyncedTimezone: effectiveSyncedTz ?? deviceTimezone,
            lastSyncedRecordCount: enqueuedCount,
            lastReconciledCount: reconciledCount,
            bufferedWorkerRecordCount: safeToAdvanceCursor ? 0 : _state.bufferedWorkerRecordCount,
            metricSyncedCounts: Map<String, int>.unmodifiable(cumulativeCounts),
            clearLastError: safeToAdvanceCursor,
            lastError: anyEnqueueFailed
                ? 'Some Health Connect records failed local queue persistence and will retry.'
                : (replaceReconcileBlocked
                    ? 'Updated Health Connect records deferred until server reconciliation succeeds.'
                    : null),
          ),
        );
      }

      return HealthConnectSyncResult(
        performed: true,
        syncMode: syncMode,
        enqueuedCount: enqueuedCount,
        reconciledCount: reconciledCount,
        timezoneSynced: timezoneSynced,
        tokenExpiredRecovered: tokenExpiredRecovered,
      );
    } on MissingPluginException {
      _emit(_state.copyWith(isSyncing: false, sdkStatus: 'unavailable'));
      return const HealthConnectSyncResult(
        performed: false,
        syncMode: 'unavailable',
      );
    } catch (e) {
      _emit(
        _state.copyWith(
          isSyncing: false,
          lastError: 'Health Connect sync failed: $e',
        ),
      );
      return HealthConnectSyncResult(
        performed: false,
        syncMode: 'error',
        errorMessage: '$e',
      );
    } finally {
      _syncInFlight = false;
      if (!_isDisposed && _state.isSyncing) {
        _emit(_state.copyWith(isSyncing: false));
      }
    }
  }

  /// Strict patient-switch / logout reset:
  /// Cancels WorkManager jobs, wipes native private background buffer, and resets in-memory state.
  Future<void> resetForPatientSwitch() async {
    _fenceEpoch++;
    _lastAutoSyncAttemptUtc = null;
    try {
      await _channelClient.clearPatientBackgroundState();
    } catch (_) {}
    _emit(
      HealthConnectSyncState(
        sdkStatus: _state.sdkStatus,
        samsungHealthInstalled: _state.samsungHealthInstalled,
        hasAnyReadPermission: _state.hasAnyReadPermission,
        hasBackgroundPermission: _state.hasBackgroundPermission,
        backgroundSyncScheduled: false,
        metricPermissions: _state.metricPermissions,
      ),
    );
  }

  _MappedHealthConnectRecord? _mapRawRecordToMeasurement(
    Map<String, dynamic> raw, {
    required DateTime ingestedAtUtc,
    required DateTime maxAllowedUtc,
  }) {
    final metricType = raw['metricType']?.toString().trim() ?? '';
    final hcRecordId = raw['hcRecordId']?.toString().trim() ?? '';
    final measuredMs = (raw['measuredAtEpochMs'] as num?)?.toInt();
    if (metricType.isEmpty || hcRecordId.isEmpty || measuredMs == null || measuredMs <= 0) {
      return null;
    }

    final measuredAtUtc =
        DateTime.fromMillisecondsSinceEpoch(measuredMs, isUtc: true);
    if (measuredAtUtc.isAfter(maxAllowedUtc)) {
      return null;
    }

    final recordingMethod = raw['recordingMethod']?.toString().trim() ?? 'unknown';
    final dataOrigin = raw['dataOrigin']?.toString().trim() ?? 'unknown';
    final deviceType = raw['deviceType']?.toString().trim() ?? 'unknown';
    final bool hardwareOriginVerified = raw['hardwareOriginVerified'] == true;

    final HealthDataSource source = recordingMethod == 'manual_entry'
        ? HealthDataSource.manualInput
        : HealthDataSource.watchSensor;

    // Compact, canonical provenance shared across all S3 records
    final meta = <String, dynamic>{
      'ingestion_mode': 'sync_backfill',
      'hc_record_id': hcRecordId,
      'data_origin': dataOrigin,
      'recording_method': recordingMethod,
      'hardware_origin_verified': hardwareOriginVerified,
      if (deviceType != 'unknown') 'device_type': deviceType,
    };

    int? pulse;
    int? systolic;
    int? diastolic;
    int? spo2;
    String phase = 'standby';

    switch (metricType) {
      case 'heart_rate':
        final bpm = (raw['pulse'] as num?)?.toInt();
        if (bpm == null || bpm < 20 || bpm > 300) return null;
        pulse = bpm;
        final workoutSid = raw['workoutSessionId']?.toString().trim();
        final workoutType = raw['workoutType']?.toString().trim();
        if (workoutSid != null && workoutSid.isNotEmpty) {
          phase = 'workout';
          meta['context'] = 'workout';
          meta['workout_session_id'] = workoutSid;
          if (workoutType != null && workoutType.isNotEmpty) {
            meta['workout_type'] = workoutType;
          }
        }
        break;

      case 'resting_heart_rate':
        final bpm = (raw['pulse'] as num?)?.toInt();
        if (bpm == null || bpm < 20 || bpm > 300) return null;
        pulse = bpm;
        phase = 'resting';
        meta['context'] = 'resting';
        break;

      case 'oxygen_saturation':
        final val = (raw['spo2'] as num?)?.toInt();
        if (val == null || val < 50 || val > 100) return null;
        spo2 = val;
        break;

      case 'blood_pressure':
        final sys = (raw['systolic'] as num?)?.toInt();
        final dia = (raw['diastolic'] as num?)?.toInt();
        if (sys == null || dia == null || sys < 40 || sys > 300 || dia < 20 || dia > 200 || sys < dia) {
          return null;
        }
        systolic = sys;
        diastolic = dia;
        break;

      case 'sleep':
        final startMs = (raw['sleepStartEpochMs'] as num?)?.toInt();
        final endMs = (raw['sleepEndEpochMs'] as num?)?.toInt();
        final sleepHours = (raw['sleepHours'] as num?)?.toDouble();
        if (sleepHours == null || sleepHours <= 0 || sleepHours > 24.0) return null;
        meta['sleep_session_id'] = 'hc:sleep:$hcRecordId';
        if (startMs != null && startMs > 0) {
          meta['sleep_start'] =
              DateTime.fromMillisecondsSinceEpoch(startMs, isUtc: true)
                  .toIso8601String();
        }
        if (endMs != null && endMs > 0) {
          meta['sleep_end'] =
              DateTime.fromMillisecondsSinceEpoch(endMs, isUtc: true)
                  .toIso8601String();
        }
        meta['sleep_hours'] = sleepHours;
        final deep = (raw['deepHours'] as num?)?.toDouble();
        final rem = (raw['remHours'] as num?)?.toDouble();
        final light = (raw['lightHours'] as num?)?.toDouble();
        final awake = (raw['awakeHours'] as num?)?.toDouble();
        final awakenings = (raw['awakeningsCount'] as num?)?.toInt();
        if (deep != null && deep >= 0) meta['deep_hours'] = deep;
        if (rem != null && rem >= 0) meta['rem_hours'] = rem;
        if (light != null && light >= 0) meta['light_hours'] = light;
        if (awake != null && awake >= 0) meta['awake_hours'] = awake;
        if (awakenings != null && awakenings >= 0) {
          meta['awakenings_count'] = awakenings;
        }
        meta['event'] = 'sleep_end';
        meta['status'] = 'completed';
        meta['is_complete'] = true;
        break;

      case 'steps':
        final steps = (raw['steps'] as num?)?.toInt();
        if (steps == null || steps <= 0 || steps > 300000) return null;
        meta['steps'] = steps;
        meta['step_record_id'] = 'hc:steps:$hcRecordId';
        final wStart = (raw['windowStartEpochMs'] as num?)?.toInt();
        final wEnd = (raw['windowEndEpochMs'] as num?)?.toInt();
        if (wStart != null && wStart > 0) {
          meta['steps_window_start'] =
              DateTime.fromMillisecondsSinceEpoch(wStart, isUtc: true)
                  .toIso8601String();
        }
        if (wEnd != null && wEnd > 0) {
          meta['steps_window_end'] =
              DateTime.fromMillisecondsSinceEpoch(wEnd, isUtc: true)
                  .toIso8601String();
        }
        break;

      case 'exercise':
        final durMin = (raw['workoutDurationMinutes'] as num?)?.toInt();
        if (durMin == null || durMin <= 0 || durMin > 1440) return null;
        final wType = raw['workoutType']?.toString().trim();
        phase = 'workout';
        meta['canonical_metric'] = 'exercise_session';
        meta['workout_session_id'] = 'hc:exercise:$hcRecordId';
        meta['activity_record_id'] = 'hc:exercise:$hcRecordId';
        meta['workout_type'] = (wType != null && wType.isNotEmpty) ? wType : 'workout';
        meta['workout_duration_minutes'] = durMin;
        meta['activity_minutes'] = durMin;
        final exStart = (raw['windowStartEpochMs'] as num?)?.toInt();
        final exEnd = (raw['windowEndEpochMs'] as num?)?.toInt();
        if (exStart != null && exStart > 0) {
          meta['window_start'] =
              DateTime.fromMillisecondsSinceEpoch(exStart, isUtc: true)
                  .toIso8601String();
        }
        if (exEnd != null && exEnd > 0) {
          meta['window_end'] =
              DateTime.fromMillisecondsSinceEpoch(exEnd, isUtc: true)
                  .toIso8601String();
        }
        break;

      case 'active_calories':
        final kcal = (raw['activeCaloriesKcal'] as num?)?.toDouble();
        if (kcal == null || kcal <= 0 || kcal > 25000) return null;
        meta['canonical_metric'] = 'activity_summary';
        meta['extra_metrics'] = <String, dynamic>{
          'active_calories_kcal': <String, dynamic>{
            'value': kcal,
            'unit': 'kcal',
          },
        };
        final acStart = (raw['windowStartEpochMs'] as num?)?.toInt();
        final acEnd = (raw['windowEndEpochMs'] as num?)?.toInt();
        if (acStart != null && acStart > 0) {
          meta['window_start'] =
              DateTime.fromMillisecondsSinceEpoch(acStart, isUtc: true)
                  .toIso8601String();
        }
        if (acEnd != null && acEnd > 0) {
          meta['window_end'] =
              DateTime.fromMillisecondsSinceEpoch(acEnd, isUtc: true)
                  .toIso8601String();
        }
        break;

      case 'total_calories':
        final kcal = (raw['totalCaloriesKcal'] as num?)?.toDouble();
        if (kcal == null || kcal <= 0 || kcal > 25000) return null;
        meta['canonical_metric'] = 'activity_summary';
        meta['extra_metrics'] = <String, dynamic>{
          'total_calories_kcal': <String, dynamic>{
            'value': kcal,
            'unit': 'kcal',
          },
        };
        final tcStart = (raw['windowStartEpochMs'] as num?)?.toInt();
        final tcEnd = (raw['windowEndEpochMs'] as num?)?.toInt();
        if (tcStart != null && tcStart > 0) {
          meta['window_start'] =
              DateTime.fromMillisecondsSinceEpoch(tcStart, isUtc: true)
                  .toIso8601String();
        }
        if (tcEnd != null && tcEnd > 0) {
          meta['window_end'] =
              DateTime.fromMillisecondsSinceEpoch(tcEnd, isUtc: true)
                  .toIso8601String();
        }
        break;

      case 'distance':
        final meters = (raw['distanceMeters'] as num?)?.toDouble();
        if (meters == null || meters < 0 || meters > 500000) return null;
        meta['canonical_metric'] = 'activity_summary';
        meta['distance_meters'] = meters;
        break;

      case 'floors_climbed':
        final floors = (raw['floorsClimbed'] as num?)?.toDouble();
        if (floors == null || floors < 0 || floors > 5000) return null;
        meta['canonical_metric'] = 'floors_climbed';
        meta['floors_climbed'] = floors;
        break;

      case 'weight':
      case 'height':
      case 'body_fat':
      case 'lean_body_mass':
      case 'body_water_mass':
      case 'basal_metabolic_rate':
        final bc = <String, dynamic>{};
        if (raw['weightKg'] is num) bc['weight_kg'] = (raw['weightKg'] as num).toDouble();
        if (raw['heightCm'] is num) bc['height_cm'] = (raw['heightCm'] as num).toDouble();
        if (raw['bodyFatPct'] is num) bc['body_fat_pct'] = (raw['bodyFatPct'] as num).toDouble();
        if (raw['fatFreeMassKg'] is num) bc['fat_free_mass_kg'] = (raw['fatFreeMassKg'] as num).toDouble();
        if (raw['totalBodyWaterL'] is num) bc['total_body_water_l'] = (raw['totalBodyWaterL'] as num).toDouble();
        if (raw['basalMetabolicRateKcal'] is num) {
          bc['basal_metabolic_rate_kcal'] = (raw['basalMetabolicRateKcal'] as num).toInt();
        }
        if (bc.isEmpty) return null;
        meta['canonical_metric'] = 'body_composition';
        meta['body_composition'] = bc;
        break;

      case 'nutrition':
        final nutRaw = raw['nutrition'];
        if (nutRaw is! Map || nutRaw.isEmpty) return null;
        meta['canonical_metric'] = 'nutrition_intake';
        meta['nutrition'] = nutRaw.map((k, v) => MapEntry(k.toString(), v));
        break;

      case 'hydration':
        final ml = (raw['waterIntakeMl'] as num?)?.toDouble();
        if (ml == null || ml < 0 || ml > 50000) return null;
        meta['canonical_metric'] = 'water_intake';
        meta['water_intake_ml'] = ml;
        break;

      case 'respiratory_rate':
        final rate = (raw['respiratoryRate'] as num?)?.toDouble();
        if (rate == null || rate < 4.0 || rate > 80.0) return null;
        meta['respiratory_rate'] = rate;
        break;

      case 'skin_temperature':
        final tempC = (raw['skinTemperatureC'] as num?)?.toDouble();
        if (tempC == null || tempC < 25.0 || tempC > 45.0) return null;
        meta['canonical_metric'] = 'skin_temperature';
        meta['skin_temperature_c'] = tempC;
        break;

      case 'body_temperature':
        final tempC = (raw['bodyTemperatureC'] as num?)?.toDouble();
        if (tempC == null || tempC < 30.0 || tempC > 45.0) return null;
        meta['canonical_metric'] = 'body_temperature';
        meta['body_temperature_c'] = tempC;
        break;

      case 'blood_glucose':
        final mmol = (raw['bloodGlucoseMmolL'] as num?)?.toDouble();
        if (mmol == null || mmol <= 0.0 || mmol > 60.0) return null;
        meta['canonical_metric'] = 'blood_glucose';
        meta['blood_glucose_mmol_l'] = mmol;
        break;

      case 'hrv_rmssd':
        final rmssd = (raw['hrvRmssdMs'] as num?)?.toDouble();
        if (rmssd == null || rmssd < 1.0 || rmssd > 500.0) return null;
        meta['hrv_rmssd_ms'] = rmssd;
        break;

      default:
        return null;
    }

    return _MappedHealthConnectRecord(
      metricType: metricType,
      phase: phase,
      measurement: HealthMeasurement(
        timestamp: measuredAtUtc,
        ingestedAt: ingestedAtUtc,
        pulse: pulse,
        systolic: systolic,
        diastolic: diastolic,
        spo2: spo2,
        source: source,
        isSimulated: false,
        isHistorical: false,
        note: 'health_connect_s3_sync',
        metadata: meta,
      ),
    );
  }

  static Map<String, dynamic> _asStringMap(dynamic raw) {
    if (raw is Map) {
      return raw.map((k, v) => MapEntry(k.toString(), v));
    }
    return const <String, dynamic>{};
  }

  static List<Map<String, dynamic>> _parseListOfMaps(dynamic raw) {
    if (raw is! List) return const <Map<String, dynamic>>[];
    final out = <Map<String, dynamic>>[];
    for (final item in raw) {
      if (item is Map) {
        out.add(item.map((k, v) => MapEntry(k.toString(), v)));
      }
    }
    return out;
  }

  static List<String> _parseStringList(dynamic raw) {
    if (raw is! List) return const <String>[];
    return raw
        .map((e) => e?.toString().trim() ?? '')
        .where((s) => s.isNotEmpty)
        .toList();
  }

  static Map<String, bool> _parseBoolMap(dynamic raw) {
    if (raw is! Map) return const <String, bool>{};
    final out = <String, bool>{};
    raw.forEach((k, v) {
      out[k.toString()] = v == true;
    });
    return out;
  }

  static Map<String, int> _parseIntMap(dynamic raw) {
    if (raw is! Map) return <String, int>{};
    final out = <String, int>{};
    raw.forEach((k, v) {
      final parsed = (v as num?)?.toInt();
      if (parsed != null) out[k.toString()] = parsed;
    });
    return out;
  }

  @override
  void dispose() {
    _isDisposed = true;
    _syncQueue.removeListener(_onDependenciesChanged);
    _authSessionManager.removeListener(_onDependenciesChanged);
    super.dispose();
  }
}

class _MappedHealthConnectRecord {
  final String metricType;
  final String phase;
  final HealthMeasurement measurement;

  const _MappedHealthConnectRecord({
    required this.metricType,
    required this.phase,
    required this.measurement,
  });
}
