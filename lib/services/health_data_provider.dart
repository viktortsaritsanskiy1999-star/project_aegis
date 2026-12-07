import 'dart:async';
import 'package:flutter/foundation.dart';
import 'vault_service.dart';
import 'sync/vitals_sync_queue.dart';
import 'vitals_monitor_service.dart';
import 'watch/watch_connection_state.dart';

/// Explicit sources for all incoming biometric health data
enum HealthDataSource {
  watchSensor('watch_sensor'),
  manualInput('manual_input'),
  testChip('test_chip'),
  simulated('simulated'),
  unknown('unknown'); // Safe distinct status for unknown or invalid sources

  final String rawValue;
  const HealthDataSource(this.rawValue);

  static HealthDataSource fromString(String? value) {
    switch (value) {
      case 'manual_input':
        return HealthDataSource.manualInput;
      case 'test_chip':
        return HealthDataSource.testChip;
      case 'simulated':
        return HealthDataSource.simulated;
      case 'watch_sensor':
        return HealthDataSource.watchSensor;
      default:
        return HealthDataSource.unknown;
    }
  }
}

/// Standardized model representing a single or multi-metric biometric measurement
class HealthMeasurement {
  final DateTime timestamp; // Original measurement time
  final DateTime ingestedAt; // When app received/ingested the data
  final int? pulse;
  final int? systolic;
  final int? diastolic;
  final int? spo2;
  final String? ecgStatus;
  final HealthDataSource source;
  final bool isSimulated;
  final bool isHistorical;
  final String note;
  final Map<String, dynamic> metadata;

  HealthMeasurement({
    required this.timestamp,
    DateTime? ingestedAt,
    this.pulse,
    this.systolic,
    this.diastolic,
    this.spo2,
    this.ecgStatus,
    required this.source,
    this.isSimulated = false,
    this.isHistorical = false,
    this.note = '',
    this.metadata = const {},
  }) : ingestedAt = ingestedAt ?? DateTime.now();

  HealthMeasurement copyWith({
    DateTime? timestamp,
    DateTime? ingestedAt,
    int? pulse,
    int? systolic,
    int? diastolic,
    int? spo2,
    String? ecgStatus,
    HealthDataSource? source,
    bool? isSimulated,
    bool? isHistorical,
    String? note,
    Map<String, dynamic>? metadata,
  }) {
    return HealthMeasurement(
      timestamp: timestamp ?? this.timestamp,
      ingestedAt: ingestedAt ?? this.ingestedAt,
      pulse: pulse ?? this.pulse,
      systolic: systolic ?? this.systolic,
      diastolic: diastolic ?? this.diastolic,
      spo2: spo2 ?? this.spo2,
      ecgStatus: ecgStatus ?? this.ecgStatus,
      source: source ?? this.source,
      isSimulated: isSimulated ?? this.isSimulated,
      isHistorical: isHistorical ?? this.isHistorical,
      note: note ?? this.note,
      metadata: metadata ?? this.metadata,
    );
  }

  Map<String, dynamic> toJson() => {
    'timestamp': timestamp.toIso8601String(),
    'ingested_at': ingestedAt.toIso8601String(),
    if (pulse != null) 'pulse': pulse,
    if (systolic != null) 'systolic': systolic,
    if (diastolic != null) 'diastolic': diastolic,
    if (spo2 != null) 'spo2': spo2,
    if (ecgStatus != null) 'ecg_status': ecgStatus,
    'source': source.rawValue,
    'is_simulated': isSimulated,
    'is_historical': isHistorical,
    'note': note,
    if (metadata.isNotEmpty) 'metadata': metadata,
  };

  factory HealthMeasurement.fromJson(Map<String, dynamic> json) => HealthMeasurement(
    timestamp: DateTime.tryParse(json['timestamp']?.toString() ?? '') ?? DateTime.now(),
    ingestedAt: DateTime.tryParse(json['ingested_at']?.toString() ?? '') ?? DateTime.now(),
    pulse: (json['pulse'] as num?)?.toInt(),
    systolic: (json['systolic'] as num?)?.toInt(),
    diastolic: (json['diastolic'] as num?)?.toInt(),
    spo2: (json['spo2'] as num?)?.toInt(),
    ecgStatus: json['ecg_status']?.toString(),
    source: HealthDataSource.fromString(json['source']?.toString()),
    isSimulated: json['is_simulated'] == true,
    isHistorical: json['is_historical'] == true,
    note: json['note']?.toString() ?? '',
    metadata: Map<String, dynamic>.from(json['metadata'] as Map? ?? {}),
  );
}

/// Universal HealthDataProvider
/// Coordinates ingestion of biometric data from smartwatch sensors, user manual entry,
/// UI test chips, and simulation, without duplicating the persistent SmartWatch Vault storage.
class HealthDataProvider extends ChangeNotifier {
  VaultService _vaultService;
  VitalsMonitorService _vitalsMonitorService;
  VitalsMonitorService? _observedVitalsService;

  VitalsSyncQueue? _syncQueue;
  VitalsSyncQueue? _observedQueue;
  int? _trackedVitalsEpoch;
  String? _trackedVitalsPatientId;
  int? _trackedQueueGeneration;
  bool _isDisposed = false;

  /// Optional outbound persistent synchronization queue
  VitalsSyncQueue? get syncQueue => _syncQueue;
  set syncQueue(VitalsSyncQueue? newQueue) {
    if (identical(_syncQueue, newQueue)) return;
    _detachQueueListener();
    _syncQueue = newQueue;
    _attachQueueListener(_syncQueue);
    if (!_isDisposed) {
      notifyListeners();
    }
  }

  void _onQueueChanged() {
    if (_isDisposed) return;
    final currentGen = _syncQueue?.sessionGeneration;
    if (_trackedQueueGeneration != null && currentGen != null && currentGen != _trackedQueueGeneration) {
      _latestMeasurement = null;
      _lastEnqueueError = null;
      _lastEnqueueErrorAt = null;
      _resetPatientScopedWatchSyncState();
    }
    _trackedQueueGeneration = currentGen;
    notifyListeners();
  }

  void _onVitalsServiceChanged() {
    if (_isDisposed) return;
    final currentEpoch = _vitalsMonitorService.sessionEpoch;
    final currentPatientId = _vitalsMonitorService.activePatientId;
    if (_trackedVitalsEpoch != null && currentEpoch != _trackedVitalsEpoch) {
      // HR-03A (Physical Cold-Start Fix): Initial cold-start session hydration (`null -> pat_A`)
      // is NOT a logout or patient switch. Firing `onPatientSessionReset` on `null -> pat_A`
      // triggers `wearSync.resetForPatientSwitch()` -> `RESET_PATIENT_BINDING`, wiping Phone/Watch
      // SQLite buffers and interrupting active monitoring on every OS process kill / app launch.
      // Cross-restart foreign patient switches (`pat_X -> pat_A`) are independently enforced by
      // native `WearRelayStorage.bindPatientRelayWithDetails` (`prevHash != newHash`).
      final bool isInitialColdStartHydration =
          _trackedVitalsPatientId == null && currentPatientId != null;
      if (!isInitialColdStartHydration) {
        _latestMeasurement = null;
        _lastEnqueueError = null;
        _lastEnqueueErrorAt = null;
        _resetPatientScopedWatchSyncState();
        notifyListeners();
      }
    }
    _trackedVitalsEpoch = currentEpoch;
    _trackedVitalsPatientId = currentPatientId;
  }

  void Function()? _onPatientSessionReset;

  /// Optional callback invoked whenever the active patient session / queue generation
  /// changes so external watch providers can purge patient-scoped cached state.
  set onPatientSessionReset(void Function()? callback) {
    _onPatientSessionReset = callback;
  }

  void _resetPatientScopedWatchSyncState() {
    final prev = _watchConnectionState;
    final nextStatus = prev.status == WatchConnectionStatus.stale
        ? (prev.hasHeartRatePermission || prev.hasSpo2Permission
            ? WatchConnectionStatus.healthConnectLinked
            : WatchConnectionStatus.disconnected)
        : prev.status;
    if (prev.lastSyncAtUtc != null ||
        prev.deviceName != null ||
        prev.status != nextStatus) {
      _watchConnectionState = prev.copyWith(
        status: nextStatus,
        clearLastSyncAtUtc: true,
        clearDeviceName: true,
      );
    }
    _onPatientSessionReset?.call();
  }

  void _attachVitalsListener(VitalsMonitorService service) {
    _observedVitalsService = service;
    _trackedVitalsEpoch = service.sessionEpoch;
    _trackedVitalsPatientId = service.activePatientId;
    service.addListener(_onVitalsServiceChanged);
  }

  void _detachVitalsListener() {
    _observedVitalsService?.removeListener(_onVitalsServiceChanged);
    _observedVitalsService = null;
  }

  void _attachQueueListener(VitalsSyncQueue? queue) {
    if (queue == null) return;
    _observedQueue = queue;
    _trackedQueueGeneration = queue.sessionGeneration;
    queue.addListener(_onQueueChanged);
  }

  void _detachQueueListener() {
    _observedQueue?.removeListener(_onQueueChanged);
    _observedQueue = null;
  }

  final StreamController<HealthMeasurement> _vitalsStreamController =
      StreamController<HealthMeasurement>.broadcast();
  StreamSubscription<HealthMeasurement>? _activeSensorSubscription;

  HealthMeasurement? _latestMeasurement;
  HealthMeasurement? get latestMeasurement => _latestMeasurement;

  WatchConnectionState _watchConnectionState =
      const WatchConnectionState.disconnected();
  WatchConnectionState get watchConnectionState => _watchConnectionState;

  /// Updates the real smartwatch / Health Connect link state surfaced by Dashboard UI.
  void updateWatchConnectionState(WatchConnectionState state) {
    if (_isDisposed || _watchConnectionState == state) return;
    _watchConnectionState = state;
    notifyListeners();
  }

  Object? _lastEnqueueError;
  DateTime? _lastEnqueueErrorAt;

  /// Whether the most recent outbound sync queue enqueue attempt failed
  bool get hasEnqueueError => _lastEnqueueError != null;
  bool get enqueueError => _lastEnqueueError != null;

  /// Diagnostic status forwarders for testing and monitoring
  bool get isSyncQueueInitialized => _syncQueue?.isInitialized ?? false;

  /// Patient-oriented count of pending items for the currently active patient (R3)
  int get syncPendingCount => _syncQueue?.activePatientPendingItems.length ?? 0;

  /// Total count of all pending items in the queue across all sessions/patients (diagnostic)
  int get syncTotalPendingCount => _syncQueue?.pendingCount ?? 0;

  /// Total count of quarantined items in the queue (diagnostic)
  int get syncQuarantinedCount => _syncQueue?.quarantinedCount ?? 0;

  /// Active patient identity currently bound to the sync queue
  String? get activePatientId => _syncQueue?.activePatientId;

  /// Current pause reason of the sync queue
  String? get syncPauseReason => _syncQueue?.pauseReason;

  bool get isSyncing => _syncQueue?.isSyncing ?? false;
  bool get isSyncPaused => _syncQueue?.isPaused ?? false;
  String? get lastSyncError => _syncQueue?.lastSyncError;

  /// Active medical cycle ID currently bound to the sync queue
  String? get activeCycleId => _syncQueue?.activeCycleId;

  /// Current cycle resolution status of the sync queue
  CycleResolutionStatus get cycleStatus => _syncQueue?.cycleStatus ?? CycleResolutionStatus.idle;

  /// Whether the sync queue is currently waiting for user authorization to resolve medical cycle
  bool get isAwaitingCycleAuthorization => _syncQueue?.isAwaitingAuthorization ?? false;

  /// Whether the currently active medical cycle has been confirmed by the server for this session
  bool get isCycleConfirmedByServer => _syncQueue?.isCycleConfirmedByServer ?? false;

  /// Current session generation counter of the sync queue
  int get sessionGeneration => _syncQueue?.sessionGeneration ?? 0;

  /// The most recent error encountered when attempting to enqueue into syncQueue
  Object? get lastEnqueueError => _lastEnqueueError;

  /// Formatted message of the most recent enqueue error
  String? get lastEnqueueErrorMessage => _lastEnqueueError?.toString();

  /// Timestamp when the most recent enqueue error occurred
  DateTime? get lastEnqueueErrorAt => _lastEnqueueErrorAt;

  /// Clears any recorded enqueue error state
  void clearEnqueueError() {
    if (_isDisposed) return;
    if (_lastEnqueueError != null || _lastEnqueueErrorAt != null) {
      _lastEnqueueError = null;
      _lastEnqueueErrorAt = null;
      notifyListeners();
    }
  }

  /// Asynchronous broadcast stream for future smartwatch sensors and UI listeners
  Stream<HealthMeasurement> get vitalsStream => _vitalsStreamController.stream;

  /// Checks whether an external sensor stream is currently bound
  bool get isSensorStreamBound => _activeSensorSubscription != null;

  HealthDataProvider({
    required VaultService vaultService,
    required VitalsMonitorService vitalsMonitorService,
    VitalsSyncQueue? syncQueue,
  })  : _vaultService = vaultService,
        _vitalsMonitorService = vitalsMonitorService,
        _syncQueue = syncQueue {
    _attachVitalsListener(_vitalsMonitorService);
    _attachQueueListener(_syncQueue);
  }

  /// Updates service references on Provider rebuild
  void updateDependencies({
    required VaultService vaultService,
    required VitalsMonitorService vitalsMonitorService,
    VitalsSyncQueue? syncQueue,
  }) {
    _vaultService = vaultService;
    if (!identical(_vitalsMonitorService, vitalsMonitorService)) {
      _detachVitalsListener();
      _vitalsMonitorService = vitalsMonitorService;
      _attachVitalsListener(_vitalsMonitorService);
    }
    if (syncQueue != null) {
      this.syncQueue = syncQueue;
    }
  }

  /// Core ingestion pipeline for incoming biometric measurements
  Future<bool> ingestMeasurement(
    HealthMeasurement measurement, {
    bool triggerLiveMonitoring = true,
    String? externalEventId,
    String? phaseOverride,
    bool attachActiveWorkoutSession = true,
    bool enqueueToSyncQueue = true,
  }) async {
    // If tagged as historical data, route directly to historical ingestion
    if (measurement.isHistorical) {
      return await ingestHistoricalMeasurement(
        measurement,
        externalEventId: externalEventId,
      );
    }

    final bool isSyncBackfill =
        measurement.metadata['ingestion_mode']?.toString().trim() == 'sync_backfill';

    _latestMeasurement = measurement;

    // 1. Broadcast live measurement to any active async stream subscribers
    if (!_vitalsStreamController.isClosed) {
      _vitalsStreamController.add(measurement);
    }

    // 2. Route live pulse into VitalsMonitorService (with exact measurement timestamp).
    //    NEVER route delayed Health Connect sync_backfill into live Mode 2 monitoring!
    if (measurement.pulse != null) {
      if (triggerLiveMonitoring && !isSyncBackfill) {
        _vitalsMonitorService.onNewPulseRead(
          measurement.pulse!,
          timestamp: measurement.timestamp, // Original measurement timestamp
          source: measurement.source.rawValue,
          isSimulated: measurement.isSimulated,
          spo2: measurement.spo2,
          externalRecordId: externalEventId,
        );
      }

      // If in standby/idle mode or sync_backfill, persist the pulse sample to SmartWatch Vault heart_rate_samples
      if (!triggerLiveMonitoring ||
          isSyncBackfill ||
          _vitalsMonitorService.currentState == AlertState.idle ||
          _vitalsMonitorService.currentState == AlertState.trackingInBackground) {
        _vaultService.addHeartRateSample(
          timestamp: measurement.timestamp,
          ingestedAt: measurement.ingestedAt,
          pulse: measurement.pulse!,
          phase: phaseOverride ?? 'standby',
          source: measurement.source.rawValue,
          isSimulated: measurement.isSimulated,
          note: measurement.note,
        );
      }
    }

    // 3. Update top-level smart watch metrics in VaultService if pressure, SpO2, or ECG are present
    if (measurement.systolic != null ||
        measurement.diastolic != null ||
        measurement.pulse != null ||
        measurement.spo2 != null ||
        measurement.ecgStatus != null) {
      _vaultService.updateSmartWatchMetrics(
        systolic: measurement.systolic,
        diastolic: measurement.diastolic,
        pulse: measurement.pulse,
        spo2: measurement.spo2,
        ecgSummary: measurement.ecgStatus,
      );
    }

    // 4. Enqueue into persistent outbound sync queue if bound and not already uploaded natively
    bool enqueueSuccess = true;
    if (enqueueToSyncQueue && syncQueue != null) {
      try {
        final bool bindActiveSession = attachActiveWorkoutSession && !isSyncBackfill;
        final currentSessionId = bindActiveSession ? _vitalsMonitorService.currentSessionId : null;
        final phase = phaseOverride ??
            (bindActiveSession
                ? (_vitalsMonitorService.currentState == AlertState.workoutActive
                    ? 'workout'
                    : (_vitalsMonitorService.currentState == AlertState.postWorkoutRecovery
                        ? 'recovery'
                        : 'standby'))
                : 'standby');
        await syncQueue!.enqueue(
          measurement,
          sessionId: currentSessionId,
          phase: phase,
          externalEventId: externalEventId,
        );
        _lastEnqueueError = null;
        _lastEnqueueErrorAt = null;
        syncQueue!.scheduleFlush();
      } catch (e) {
        enqueueSuccess = false;
        _lastEnqueueError = e;
        _lastEnqueueErrorAt = DateTime.now();
        debugPrint('⚠️ [HealthDataProvider]: Outbound vitals enqueue failed: $e');
      }
    }

    if (!_isDisposed) {
      notifyListeners();
    }
    return enqueueSuccess;
  }

  /// HR-02A: Batch-ingests smartwatch SDK records with ONE Vault persistence write and
  /// (only when [enqueueToSyncQueue] is true) ONE atomic [VitalsSyncQueue.enqueueBatch] write.
  ///
  /// When [enqueueToSyncQueue] is `false` (records already confirmed on Backend by native
  /// `WearBackgroundUploadWorker`), ZERO items are added to [VitalsSyncQueue] and ZERO
  /// SharedPreferences sync rewrites occur, while preserving latest UI display, Vault samples,
  /// and active workout/monitoring continuity.
  Future<bool> ingestWatchBatch(
    List<HealthMeasurement> measurements, {
    required bool enqueueToSyncQueue,
    required bool triggerLiveMonitoring,
    required bool attachActiveWorkoutSession,
    String? phaseOverride,
  }) async {
    if (measurements.isEmpty) return true;

    final vaultSamples = <Map<String, dynamic>>[];
    final queueEntries = <VitalsBatchEnqueueEntry>[];
    int? latestPulse;
    int? latestSpo2;

    for (final m in measurements) {
      final bool isSyncBackfill =
          m.metadata['ingestion_mode']?.toString().trim() == 'sync_backfill';
      final String? extId = m.metadata['external_record_id']?.toString().trim();

      _latestMeasurement = m;
      if (!_vitalsStreamController.isClosed) {
        _vitalsStreamController.add(m);
      }

      if (m.pulse != null) {
        latestPulse = m.pulse;
        if (triggerLiveMonitoring && !isSyncBackfill) {
          _vitalsMonitorService.onNewPulseRead(
            m.pulse!,
            timestamp: m.timestamp,
            source: m.source.rawValue,
            isSimulated: m.isSimulated,
            spo2: m.spo2,
            externalRecordId: extId,
          );
        }
        if (!triggerLiveMonitoring ||
            isSyncBackfill ||
            _vitalsMonitorService.currentState == AlertState.idle ||
            _vitalsMonitorService.currentState == AlertState.trackingInBackground) {
          vaultSamples.add(<String, dynamic>{
            'timestamp': m.timestamp.toIso8601String(),
            'ingested_at': m.ingestedAt.toIso8601String(),
            'pulse': m.pulse!,
            'phase': phaseOverride ?? 'standby',
            'source': m.source.rawValue,
            'is_simulated': m.isSimulated,
            'note': m.note,
          });
        }
      }
      if (m.spo2 != null) {
        latestSpo2 = m.spo2;
      }

      if (enqueueToSyncQueue && syncQueue != null) {
        final bool bindActiveSession = attachActiveWorkoutSession && !isSyncBackfill;
        final currentSessionId = bindActiveSession ? _vitalsMonitorService.currentSessionId : null;
        final phase = phaseOverride ??
            (bindActiveSession
                ? (_vitalsMonitorService.currentState == AlertState.workoutActive
                    ? 'workout'
                    : (_vitalsMonitorService.currentState == AlertState.postWorkoutRecovery
                        ? 'recovery'
                        : 'standby'))
                : 'standby');
        queueEntries.add(
          VitalsBatchEnqueueEntry(
            measurement: m,
            sessionId: currentSessionId,
            phase: phase,
            externalEventId: extId,
          ),
        );
      }
    }

    // ONE Vault persistence write for the entire batch
    if (vaultSamples.isNotEmpty || latestPulse != null || latestSpo2 != null) {
      _vaultService.addHeartRateSamplesBatch(
        vaultSamples,
        latestPulse: latestPulse,
        latestSpo2: latestSpo2,
      );
    }

    // ONE atomic VitalsSyncQueue write ONLY for records NOT already confirmed by Native worker
    bool enqueueSuccess = true;
    if (enqueueToSyncQueue && syncQueue != null && queueEntries.isNotEmpty) {
      try {
        await syncQueue!.enqueueBatch(queueEntries);
        _lastEnqueueError = null;
        _lastEnqueueErrorAt = null;
        syncQueue!.scheduleFlush();
      } catch (e) {
        enqueueSuccess = false;
        _lastEnqueueError = e;
        _lastEnqueueErrorAt = DateTime.now();
        debugPrint('⚠️ [HealthDataProvider]: Batch outbound vitals enqueue failed: $e');
      }
    }

    if (!_isDisposed) {
      notifyListeners();
    }
    return enqueueSuccess;
  }

  /// Ingest an individual historical measurement directly into SmartWatch Vault
  /// Preserves measurement timestamp without launching current tachycardia alarms or workouts
  Future<bool> ingestHistoricalMeasurement(
    HealthMeasurement measurement, {
    String? externalEventId,
  }) async {
    // 1. Broadcast to any subscribers interested in historical stream
    if (!_vitalsStreamController.isClosed) {
      _vitalsStreamController.add(measurement);
    }

    // 2. Persist to VaultService's smart_watch heart_rate_samples directly for analytical review
    if (measurement.pulse != null) {
      _vaultService.addHeartRateSample(
        timestamp: measurement.timestamp, // Preserves original timestamp
        ingestedAt: measurement.ingestedAt, // App receipt timestamp
        pulse: measurement.pulse!,
        phase: 'historical',
        source: measurement.source.rawValue,
        isSimulated: measurement.isSimulated,
        note: measurement.note.isNotEmpty ? measurement.note : 'historical_import',
      );
    }

    // 3. Enqueue into persistent outbound sync queue if bound
    bool enqueueSuccess = true;
    if (syncQueue != null) {
      try {
        await syncQueue!.enqueue(
          measurement,
          phase: 'historical',
          externalEventId: externalEventId,
        );
        _lastEnqueueError = null;
        _lastEnqueueErrorAt = null;
        syncQueue!.scheduleFlush();
      } catch (e) {
        enqueueSuccess = false;
        _lastEnqueueError = e;
        _lastEnqueueErrorAt = DateTime.now();
        debugPrint('⚠️ [HealthDataProvider]: Outbound historical vitals enqueue failed: $e');
      }
    }

    if (!_isDisposed) {
      notifyListeners();
    }
    return enqueueSuccess;
  }


  /// Ingest a batch of measurements asynchronously.
  /// By default, batches are treated as historical data (asHistorical: true) so they are
  /// preserved for medical review without launching current alarms or re-creating workouts.
  Future<void> ingestBatch(
    List<HealthMeasurement> batch, {
    bool asHistorical = true,
  }) async {
    for (final measurement in batch) {
      if (asHistorical || measurement.isHistorical) {
        await ingestHistoricalMeasurement(
          measurement.isHistorical ? measurement : measurement.copyWith(isHistorical: true),
        );
      } else {
        await ingestMeasurement(measurement);
      }
    }
  }

  /// Bind an external asynchronous stream of measurements (e.g. future smartwatch Privileged SDK or mock stream).
  /// Cancels previous active subscription to prevent duplicate processing.
  void bindSensorStream(Stream<HealthMeasurement> stream) {
    _activeSensorSubscription?.cancel();
    _activeSensorSubscription = stream.listen(
      (measurement) => ingestMeasurement(measurement),
      onError: (error) {
        debugPrint("⚠️ [HealthDataProvider]: Stream error encountered: $error");
      },
    );
  }

  /// Cancel any active sensor stream subscription
  void unbindSensorStream() {
    _activeSensorSubscription?.cancel();
    _activeSensorSubscription = null;
  }

  /// Convenience dispatch for manual user inputs (e.g. manual vitals dialogs, forms)
  /// Explicitly marks source as HealthDataSource.manualInput, never defaulting to watch_sensor!
  Future<bool> dispatchManualInput({
    int? pulse,
    int? systolic,
    int? diastolic,
    int? spo2,
    String? ecgStatus,
    DateTime? timestamp,
    String note = '',
    bool isSimulated = false,
    bool triggerLiveMonitoring = true,
  }) async {
    final measurement = HealthMeasurement(
      timestamp: timestamp ?? DateTime.now(),
      pulse: pulse,
      systolic: systolic,
      diastolic: diastolic,
      spo2: spo2,
      ecgStatus: ecgStatus,
      source: HealthDataSource.manualInput,
      isSimulated: isSimulated,
      note: note,
    );
    return await ingestMeasurement(
      measurement,
      triggerLiveMonitoring: triggerLiveMonitoring,
    );
  }

  /// Convenience dispatch for quick test chips on UI
  Future<bool> dispatchTestChip({
    required int pulse,
    DateTime? timestamp,
    String note = '',
  }) async {
    final measurement = HealthMeasurement(
      timestamp: timestamp ?? DateTime.now(),
      pulse: pulse,
      source: HealthDataSource.testChip,
      isSimulated: true,
      note: note,
    );
    return await ingestMeasurement(measurement);
  }

  /// Convenience dispatch for simulated / virtual time measurements
  Future<bool> dispatchSimulated({
    required int pulse,
    DateTime? timestamp,
    String note = '',
  }) async {
    final measurement = HealthMeasurement(
      timestamp: timestamp ?? DateTime.now(),
      pulse: pulse,
      source: HealthDataSource.simulated,
      isSimulated: true,
      note: note,
    );
    return await ingestMeasurement(measurement);
  }

  /// Convenience dispatch for real smartwatch sensor readings
  Future<bool> dispatchWatchSensor({
    required int pulse,
    DateTime? timestamp,
    int? systolic,
    int? diastolic,
    int? spo2,
    String? ecgStatus,
    String note = '',
    Map<String, dynamic> metadata = const {},
  }) async {
    final measurement = HealthMeasurement(
      timestamp: timestamp ?? DateTime.now(),
      pulse: pulse,
      systolic: systolic,
      diastolic: diastolic,
      spo2: spo2,
      ecgStatus: ecgStatus,
      source: HealthDataSource.watchSensor,
      isSimulated: false,
      note: note,
      metadata: metadata,
    );
    return await ingestMeasurement(measurement);
  }

  @override
  void dispose() {
    _isDisposed = true;
    _detachVitalsListener();
    _detachQueueListener();
    _activeSensorSubscription?.cancel();
    _vitalsStreamController.close();
    super.dispose();
  }
}
