import 'dart:async';
import 'dart:convert';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import '../api/aegis_api_client.dart';
import '../auth/auth_session_manager.dart';
import '../health_data_provider.dart';
import '../sync/vitals_sync_queue.dart';
import '../vault_service.dart';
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
    int cadenceSeconds = 60,
    int ttlSeconds = 300,
  });
  Future<Map<String, dynamic>> drainReceivedBuffer({required String patientId});
  Future<bool> acknowledgeReceivedBuffer({
    required String patientId,
    required int snapshotSeq,
  });
}

/// Production MethodChannel client backed by Android's `WearDataLayerBridge.kt`.
class MethodChannelWearTransportClient implements WearTransportChannelClient {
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
    int cadenceSeconds = 60,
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

/// S4-B Watch <-> Phone Live Sensor Data Layer Coordinator.
///
/// Strictly scoped to Samsung Health Sensor SDK HR Continuous, IBI (diagnostic non-validated RMSSD),
/// and SpO2 On-Demand transport. Does NOT alter medical prompts, clinical thresholds, Mode 2,
/// Workout, Recovery, Wellness algorithms, or Health Connect S2/S3.
class WearSensorSyncService extends ChangeNotifier {
  final AegisApiClient _apiClient;
  final VaultService _vaultService;
  final HealthDataProvider _healthDataProvider;
  final VitalsSyncQueue _syncQueue;
  final AuthSessionManager _authSessionManager;
  final WearTransportChannelClient _channelClient;
  final DateTime Function() _nowProvider;

  /// In S4-B transport foundation, live Mode 2 clinical triggers remain OFF by default so
  /// transport verification never launches operational medical alerts.
  final bool enableLiveMedicalTriggers;

  bool _isDisposed = false;
  Future<int>? _inFlightDrainFuture;
  bool _drainRequestedAgain = false;
  bool _isWatchLiveConnected = false;
  String? _lastBoundSignature;
  String? _lastWatchModel;
  String? _signingCertSha256;
  WearCommandAckSummary? _lastCommandAck;
  DateTime? _lastTelemetryReceivedUtc;
  int _ingestedRecordCount = 0;

  WearSensorSyncService({
    required AegisApiClient apiClient,
    required VaultService vaultService,
    required HealthDataProvider healthDataProvider,
    required VitalsSyncQueue syncQueue,
    required AuthSessionManager authSessionManager,
    WearTransportChannelClient? channelClient,
    DateTime Function()? nowProvider,
    this.enableLiveMedicalTriggers = false,
  })  : _apiClient = apiClient,
        _vaultService = vaultService,
        _healthDataProvider = healthDataProvider,
        _syncQueue = syncQueue,
        _authSessionManager = authSessionManager,
        _channelClient = channelClient ?? MethodChannelWearTransportClient(),
        _nowProvider = nowProvider ?? (() => DateTime.now().toUtc()) {
    _channelClient.setIncomingEventHandler(_handleNativePushEvent);
    _authSessionManager.addListener(_onSessionOrQueueChanged);
    _syncQueue.addListener(_onSessionOrQueueChanged);
    unawaited(initialize());
  }

  bool get isWatchLiveConnected => _isWatchLiveConnected;
  String? get lastWatchModel => _lastWatchModel;
  String? get signingCertSha256 => _signingCertSha256;
  WearCommandAckSummary? get lastCommandAck => _lastCommandAck;
  DateTime? get lastTelemetryReceivedUtc => _lastTelemetryReceivedUtc;
  int get ingestedRecordCount => _ingestedRecordCount;

  Future<void> initialize() async {
    if (_isDisposed) return;
    await syncPatientRelayBinding();
    await refreshTransportStatus();
    await drainIncomingWatchBuffer();
  }

  void _onSessionOrQueueChanged() {
    if (_isDisposed) return;
    unawaited(syncPatientRelayBinding());
  }

  Future<void> _handleNativePushEvent(
    String method,
    Map<String, dynamic> args,
  ) async {
    if (_isDisposed) return;
    switch (method) {
      case 'onWatchTelemetryAvailable':
        await drainIncomingWatchBuffer();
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
      default:
        break;
    }
  }

  /// Synchronizes encrypted Phone-side relay binding (`patientId`, `apiBaseUrl`, `accessToken`, `cycleId`)
  /// so `AegisWearableListenerService` + `WearBackgroundUploadWorker` can upload Watch batches
  /// securely even when BOTH screens are off and Flutter is closed.
  Future<void> syncPatientRelayBinding() async {
    if (_isDisposed) return;
    final patientId = _authSessionManager.confirmedAttributionPatientId;
    final session = _authSessionManager.currentSession;
    final accessToken = session?.accessToken.trim() ?? '';
    final cycleId = _syncQueue.activeCycleId?.trim() ?? '';

    if (!_authSessionManager.isAuthenticated ||
        patientId == null ||
        patientId.isEmpty ||
        accessToken.isEmpty) {
      if (_lastBoundSignature != null) {
        _lastBoundSignature = null;
        try {
          await _channelClient.clearPatientRelay();
        } catch (_) {}
      }
      return;
    }

    final sig = '$patientId|${_apiClient.baseUrl}|$cycleId|${accessToken.hashCode}';
    if (sig == _lastBoundSignature) return;
    _lastBoundSignature = sig;

    try {
      await _channelClient.bindPatientRelay(
        patientId: patientId,
        apiBaseUrl: _apiClient.baseUrl,
        accessToken: accessToken,
        cycleId: cycleId,
      );
    } on MissingPluginException {
      // Non-Android / unit test environment without native channel
    } catch (e) {
      debugPrint('[WearSensorSyncService] bindPatientRelay error: $e');
    }
  }

  Future<void> resetForPatientSwitch() async {
    _lastBoundSignature = null;
    _lastCommandAck = null;
    _lastTelemetryReceivedUtc = null;
    _ingestedRecordCount = 0;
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
    int cadenceSeconds = 60,
  }) =>
      _sendCommandSafe('START_HR_MONITORING', cadenceSeconds: cadenceSeconds);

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
    int cadenceSeconds = 60,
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

      final nowUtc = _nowProvider().toUtc();
      bool allIngested = true;

      for (final raw in rawRecords) {
        if (raw is! Map) continue;
        final rec = raw.map((k, v) => MapEntry(k.toString(), v));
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
        final spo2 = (rec['spo2_percent'] as num?)?.toInt();
        final pulse = metricType == 'spo2' ? null : rawPulse;
        if (pulse == null && spo2 == null) continue;
        final rawDeliveryMode = rec['delivery_mode']?.toString() ?? 'delayed_batch';
        final ageSec = nowUtc.difference(measuredAtUtc).inSeconds;
        final isFreshLive = rawDeliveryMode == 'live' && ageSec <= 180;
        final ingestionMode = isFreshLive ? 'live' : 'sync_backfill';

        final metadata = <String, dynamic>{
          'idempotency_key': recordId,
          'external_record_id': recordId,
          'transport_origin': 'samsung_health_sensor_sdk',
          'delivery_mode': isFreshLive ? 'live' : 'delayed_batch',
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
          if (rec['command_id'] != null)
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

        final ok = await _healthDataProvider.ingestMeasurement(
          measurement,
          triggerLiveMonitoring: enableLiveMedicalTriggers && isFreshLive,
          externalEventId: recordId,
          phaseOverride: 'standby',
          attachActiveWorkoutSession: false,
        );
        if (ok) {
          ingested++;
          _ingestedRecordCount++;
          _lastTelemetryReceivedUtc = ingestedAtUtc;
        } else {
          allIngested = false;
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
    _isDisposed = true;
    _channelClient.setIncomingEventHandler(null);
    _authSessionManager.removeListener(_onSessionOrQueueChanged);
    _syncQueue.removeListener(_onSessionOrQueueChanged);
    super.dispose();
  }
}
