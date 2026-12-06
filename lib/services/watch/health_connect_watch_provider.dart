import 'package:flutter/services.dart';
import '../baseline_vitals_median_calculator.dart';
import '../health_data_provider.dart';
import '../watch_vitals_provider.dart';
import 'watch_connection_state.dart';

/// Low-level transport interface over Android's `com.hai.aegis/health_connect`
/// MethodChannel so [HealthConnectWatchProvider] is 100% unit-testable.
abstract class HealthConnectChannelClient {
  Future<Map<String, dynamic>> getStatus();
  Future<Map<String, dynamic>> requestBaselinePermissions();
  Future<bool> openHealthConnectSettings();
  Future<Map<String, dynamic>> readBaselineVitals({
    required int startEpochMs,
    required int endEpochMs,
  });
}

/// Production MethodChannel implementation backed by `HealthConnectBridge.kt`.
class MethodChannelHealthConnectClient implements HealthConnectChannelClient {
  static const MethodChannel _channel =
      MethodChannel('com.hai.aegis/health_connect');

  const MethodChannelHealthConnectClient();

  @override
  Future<Map<String, dynamic>> getStatus() async {
    final raw = await _channel.invokeMethod<dynamic>('getStatus');
    return _normalizeMap(raw);
  }

  @override
  Future<Map<String, dynamic>> requestBaselinePermissions() async {
    final raw =
        await _channel.invokeMethod<dynamic>('requestBaselinePermissions');
    return _normalizeMap(raw);
  }

  @override
  Future<bool> openHealthConnectSettings() async {
    final raw =
        await _channel.invokeMethod<dynamic>('openHealthConnectSettings');
    return raw == true;
  }

  @override
  Future<Map<String, dynamic>> readBaselineVitals({
    required int startEpochMs,
    required int endEpochMs,
  }) async {
    final raw = await _channel.invokeMethod<dynamic>(
      'readBaselineVitals',
      <String, dynamic>{
        'startEpochMs': startEpochMs,
        'endEpochMs': endEpochMs,
      },
    );
    return _normalizeMap(raw);
  }

  static Map<String, dynamic> _normalizeMap(dynamic raw) {
    if (raw is Map) {
      return raw.map((k, v) => MapEntry(k.toString(), v));
    }
    return const <String, dynamic>{};
  }
}

/// Real Android Health Connect implementation of [WatchVitalsProvider] (S2 Contour A).
///
/// Guarantees:
/// - Authentic `HealthDataSource.watchSensor` attribution for sensor-recorded readings
///   and strict `isSimulated == false`.
/// - Manual entries stored in Health Connect (`recordingMethod == 'manual_entry'`) are
///   explicitly tagged as `HealthDataSource.manualInput` with `isReliableQuality = false`
///   so they are NEVER impersonated as smartwatch sensor telemetry during Auto-Fill.
/// - Preserves exact UTC sensor `measured_at` timestamps (never import time).
/// - Never fabricates default Pulse or SpO2 values when Health Connect has no records.
/// - Gracefully degrades on non-Android platforms or when Health Connect is unavailable.
class HealthConnectWatchProvider implements WatchVitalsProvider {
  static const Duration staleThreshold = Duration(hours: 24);
  static const Duration maxFutureClockSkew =
      BaselineVitalsMedianCalculator.maxFutureClockSkew;

  final HealthConnectChannelClient _client;
  final bool autoRequestPermissions;
  final void Function(WatchConnectionState state)? onConnectionStateChanged;

  WatchConnectionState _lastConnectionState =
      const WatchConnectionState.disconnected();

  HealthConnectWatchProvider({
    HealthConnectChannelClient? client,
    this.autoRequestPermissions = true,
    this.onConnectionStateChanged,
  }) : _client = client ?? const MethodChannelHealthConnectClient();

  WatchConnectionState get lastConnectionState => _lastConnectionState;

  @override
  String get providerName => 'HealthConnectWatchProvider';

  @override
  HealthDataSource get dataSource => HealthDataSource.watchSensor;

  @override
  bool get isSimulated => false;

  void _emitConnectionState(WatchConnectionState state) {
    _lastConnectionState = state;
    onConnectionStateChanged?.call(state);
  }

  /// Clears patient-scoped cached telemetry metadata (`lastSyncAtUtc`, `deviceName`,
  /// and `stale` status) on patient switch / logout so Patient A's watch state never
  /// leaks into Patient B.
  void resetPatientScopedState() {
    final prev = _lastConnectionState;
    final nextStatus = prev.status == WatchConnectionStatus.stale
        ? (prev.hasHeartRatePermission || prev.hasSpo2Permission
            ? WatchConnectionStatus.healthConnectLinked
            : WatchConnectionStatus.disconnected)
        : prev.status;
    final next = prev.copyWith(
      status: nextStatus,
      clearLastSyncAtUtc: true,
      clearDeviceName: true,
    );
    _emitConnectionState(next);
  }

  /// Queries Health Connect availability and granted permissions without
  /// launching any permission UI. Safe to call on app start / lifecycle resume.
  Future<WatchConnectionState> refreshConnectionState({DateTime? now}) async {
    try {
      final raw = await _client.getStatus();
      final state = _mapStatusResponse(
        raw,
        previousSyncAtUtc: _lastConnectionState.lastSyncAtUtc,
        previousDeviceName: _lastConnectionState.deviceName,
        nowUtc: (now ?? DateTime.now()).toUtc(),
      );
      _emitConnectionState(state);
      return state;
    } on MissingPluginException {
      const state = WatchConnectionState.unavailable(
        statusMessage: 'Health Connect is available on Android devices.',
      );
      _emitConnectionState(state);
      return state;
    } on PlatformException catch (e) {
      final state = WatchConnectionState.unavailable(
        statusMessage: e.message ?? 'Health Connect unavailable.',
      );
      _emitConnectionState(state);
      return state;
    } catch (e) {
      final state = WatchConnectionState.unavailable(
        statusMessage: 'Health Connect status check failed: $e',
      );
      _emitConnectionState(state);
      return state;
    }
  }

  /// Launches the native Android Health Connect permission dialog for
  /// Heart Rate and SpO2 read permissions.
  Future<WatchConnectionState> requestBaselinePermissions() async {
    try {
      final raw = await _client.requestBaselinePermissions();
      final granted = _parseStringList(raw['grantedPermissions']);
      final hasHr = raw['hasHeartRatePermission'] == true;
      final hasSpo2 = raw['hasSpo2Permission'] == true;
      final bool hasAny = hasHr || hasSpo2;
      final state = hasAny
          ? WatchConnectionState(
              status: WatchConnectionStatus.healthConnectLinked,
              lastSyncAtUtc: _lastConnectionState.lastSyncAtUtc,
              sourceName: 'Health Connect',
              deviceName: _lastConnectionState.deviceName,
              grantedPermissions: granted,
              hasHeartRatePermission: hasHr,
              hasSpo2Permission: hasSpo2,
              samsungHealthInstalled:
                  _lastConnectionState.samsungHealthInstalled,
            )
          : WatchConnectionState.permissionsRequired(
              grantedPermissions: granted,
              hasHeartRatePermission: hasHr,
              hasSpo2Permission: hasSpo2,
              samsungHealthInstalled:
                  _lastConnectionState.samsungHealthInstalled,
              statusMessage:
                  'Health Connect permissions are required to sync smartwatch vitals.',
            );
      _emitConnectionState(state);
      return state;
    } on MissingPluginException {
      const state = WatchConnectionState.unavailable(
        statusMessage: 'Health Connect is available on Android devices.',
      );
      _emitConnectionState(state);
      return state;
    } on PlatformException catch (e) {
      final state = WatchConnectionState.permissionsRequired(
        samsungHealthInstalled: _lastConnectionState.samsungHealthInstalled,
        statusMessage: e.message ?? 'Health Connect permission request failed.',
      );
      _emitConnectionState(state);
      return state;
    }
  }

  Future<bool> openHealthConnectSettings() async {
    try {
      return await _client.openHealthConnectSettings();
    } catch (_) {
      return false;
    }
  }

  @override
  Future<List<WatchVitalSample>> fetchPulseSeries({
    Duration window = BaselineVitalsMedianCalculator.defaultWindow,
    DateTime? now,
  }) async {
    final res = await readBaselineVitals(window: window, now: now);
    return res.pulseSamples;
  }

  @override
  Future<List<WatchVitalSample>> fetchSpo2Series({
    Duration window = BaselineVitalsMedianCalculator.defaultWindow,
    DateTime? now,
  }) async {
    final res = await readBaselineVitals(window: window, now: now);
    return res.spo2Samples;
  }

  @override
  Future<WatchVitalsReadResult> readBaselineVitals({
    Duration window = BaselineVitalsMedianCalculator.defaultWindow,
    DateTime? now,
  }) async {
    final DateTime refUtc = (now ?? DateTime.now()).toUtc();
    final DateTime startUtc = refUtc.subtract(window);

    try {
      final statusRaw = await _client.getStatus();
      final sdkStatus = statusRaw['sdkStatus']?.toString() ?? 'unavailable';
      final samsungInstalled = statusRaw['samsungHealthInstalled'] == true;

      if (sdkStatus != 'available') {
        final msg = sdkStatus == 'provider_update_required'
            ? 'Health Connect update required on this device. Manual entry remains available.'
            : 'Health Connect is unavailable on this device. Manual entry remains available.';
        _emitConnectionState(
          WatchConnectionState.unavailable(statusMessage: msg),
        );
        return WatchVitalsReadResult.unavailable(
          providerName: providerName,
          message: msg,
        );
      }

      bool hasHr = statusRaw['hasHeartRatePermission'] == true;
      bool hasSpo2 = statusRaw['hasSpo2Permission'] == true;
      List<String> grantedPermissions =
          _parseStringList(statusRaw['grantedPermissions']);

      if (!hasHr && !hasSpo2) {
        if (autoRequestPermissions) {
          final permRaw = await _client.requestBaselinePermissions();
          hasHr = permRaw['hasHeartRatePermission'] == true;
          hasSpo2 = permRaw['hasSpo2Permission'] == true;
          grantedPermissions = _parseStringList(permRaw['grantedPermissions']);
        }

        if (!hasHr && !hasSpo2) {
          const msg =
              'Health Connect permissions are required to read Galaxy Watch Pulse and SpO2. Manual entry remains available.';
          _emitConnectionState(
            WatchConnectionState.permissionsRequired(
              grantedPermissions: grantedPermissions,
              hasHeartRatePermission: false,
              hasSpo2Permission: false,
              samsungHealthInstalled: samsungInstalled,
              statusMessage: msg,
            ),
          );
          return WatchVitalsReadResult.unavailable(
            providerName: providerName,
            message: msg,
          );
        }
      }

      final readRaw = await _client.readBaselineVitals(
        startEpochMs: startUtc.millisecondsSinceEpoch,
        endEpochMs: refUtc.millisecondsSinceEpoch,
      );

      final readSdkStatus = readRaw['sdkStatus']?.toString() ?? sdkStatus;
      if (readSdkStatus != 'available') {
        const msg =
            'Health Connect became unavailable during read. Manual entry remains available.';
        _emitConnectionState(
          const WatchConnectionState.unavailable(statusMessage: msg),
        );
        return WatchVitalsReadResult.unavailable(
          providerName: providerName,
          message: msg,
        );
      }

      final bool readHasHr = readRaw['hasHeartRatePermission'] == true;
      final bool readHasSpo2 = readRaw['hasSpo2Permission'] == true;
      if (!readHasHr && !readHasSpo2) {
        const msg =
            'Health Connect permissions were revoked. Manual entry remains available.';
        _emitConnectionState(
          WatchConnectionState.permissionsRequired(
            samsungHealthInstalled: samsungInstalled,
            statusMessage: msg,
          ),
        );
        return WatchVitalsReadResult.unavailable(
          providerName: providerName,
          message: msg,
        );
      }

      final pulseSamples = _parseSamples(
        readRaw['pulseSamples'],
        metric: WatchVitalMetric.pulse,
        referenceUtc: refUtc,
        window: window,
      );
      final spo2Samples = _parseSamples(
        readRaw['spo2Samples'],
        metric: WatchVitalMetric.spo2,
        referenceUtc: refUtc,
        window: window,
      );

      final String? detectedDevice = _detectDeviceName([
        ...pulseSamples,
        ...spo2Samples,
      ]);

      final DateTime? latestSampleTs = _latestTimestamp([
        ...pulseSamples,
        ...spo2Samples,
      ]);

      _emitConnectionState(
        WatchConnectionState(
          status: WatchConnectionStatus.healthConnectLinked,
          lastSyncAtUtc: latestSampleTs ?? _lastConnectionState.lastSyncAtUtc,
          sourceName: 'Health Connect',
          deviceName: detectedDevice ?? _lastConnectionState.deviceName,
          grantedPermissions: grantedPermissions,
          hasHeartRatePermission: readHasHr,
          hasSpo2Permission: readHasSpo2,
          samsungHealthInstalled: samsungInstalled,
        ),
      );

      final double? samsungAvgHrBpm =
          readRaw['samsungAverageHrBpm'] is num
              ? (readRaw['samsungAverageHrBpm'] as num).toDouble()
              : null;
      final String? rawSamsungAvgSrc =
          readRaw['samsungAverageSource']?.toString().trim();
      final String? samsungAvgSource =
          (rawSamsungAvgSrc != null && rawSamsungAvgSrc.isNotEmpty)
              ? rawSamsungAvgSrc
              : null;

      if (pulseSamples.isEmpty && spo2Samples.isEmpty) {
        final String windowLabel = window.inHours >= 1
            ? 'last ${window.inHours}h'
            : 'last ${window.inMinutes} min';
        final String hint = samsungInstalled
            ? 'No recent Pulse or SpO2 records found in Health Connect ($windowLabel). Measure on Galaxy Watch and allow Samsung Health to sync, or enter manually.'
            : 'No recent Pulse or SpO2 records found in Health Connect ($windowLabel). Enable Health Connect sync in Samsung Health or enter manually.';
        return WatchVitalsReadResult.noData(
          providerName: providerName,
          source: HealthDataSource.watchSensor,
          isSimulated: false,
          message: hint,
        );
      }

      return WatchVitalsReadResult(
        status: WatchVitalsReadStatus.available,
        pulseSamples: List<WatchVitalSample>.unmodifiable(pulseSamples),
        spo2Samples: List<WatchVitalSample>.unmodifiable(spo2Samples),
        source: HealthDataSource.watchSensor,
        isSimulated: false,
        providerName: providerName,
        samsungAverageHrBpm: samsungAvgHrBpm,
        samsungAverageSource: samsungAvgSource,
      );
    } on MissingPluginException {
      const msg =
          'Health Connect is only available on Android devices. Manual entry remains available.';
      _emitConnectionState(
        const WatchConnectionState.unavailable(statusMessage: msg),
      );
      return WatchVitalsReadResult.unavailable(
        providerName: providerName,
        message: msg,
      );
    } on PlatformException catch (e) {
      final msg = e.message ?? 'Health Connect read error.';
      if (e.code == 'HC_PERMISSION_DENIED') {
        _emitConnectionState(
          WatchConnectionState.permissionsRequired(
            samsungHealthInstalled: _lastConnectionState.samsungHealthInstalled,
            statusMessage: msg,
          ),
        );
        return WatchVitalsReadResult.unavailable(
          providerName: providerName,
          message: '$msg Manual entry remains available.',
        );
      }
      return WatchVitalsReadResult.error(
        providerName: providerName,
        source: HealthDataSource.watchSensor,
        isSimulated: false,
        message: '$msg Manual entry remains available.',
      );
    } catch (e) {
      return WatchVitalsReadResult.error(
        providerName: providerName,
        source: HealthDataSource.watchSensor,
        isSimulated: false,
        message: 'Health Connect read failed: $e. Manual entry remains available.',
      );
    }
  }

  static WatchConnectionState _mapStatusResponse(
    Map<String, dynamic> raw, {
    required DateTime? previousSyncAtUtc,
    required String? previousDeviceName,
    required DateTime nowUtc,
  }) {
    final sdkStatus = raw['sdkStatus']?.toString() ?? 'unavailable';
    final samsungInstalled = raw['samsungHealthInstalled'] == true;
    final granted = _parseStringList(raw['grantedPermissions']);
    final hasHr = raw['hasHeartRatePermission'] == true;
    final hasSpo2 = raw['hasSpo2Permission'] == true;

    if (sdkStatus != 'available') {
      return WatchConnectionState.unavailable(
        statusMessage: sdkStatus == 'provider_update_required'
            ? 'Health Connect update required.'
            : 'Health Connect unavailable on this device.',
      );
    }

    if (!hasHr && !hasSpo2) {
      return WatchConnectionState.permissionsRequired(
        grantedPermissions: granted,
        hasHeartRatePermission: false,
        hasSpo2Permission: false,
        samsungHealthInstalled: samsungInstalled,
        statusMessage: 'Grant Health Connect permissions to link smartwatch.',
      );
    }

    final bool isStale = previousSyncAtUtc != null &&
        nowUtc.difference(previousSyncAtUtc) > staleThreshold;

    return WatchConnectionState(
      status: isStale
          ? WatchConnectionStatus.stale
          : WatchConnectionStatus.healthConnectLinked,
      lastSyncAtUtc: previousSyncAtUtc,
      sourceName: 'Health Connect',
      deviceName: previousDeviceName,
      grantedPermissions: granted,
      hasHeartRatePermission: hasHr,
      hasSpo2Permission: hasSpo2,
      samsungHealthInstalled: samsungInstalled,
    );
  }

  static List<WatchVitalSample> _parseSamples(
    dynamic rawList, {
    required WatchVitalMetric metric,
    required DateTime referenceUtc,
    required Duration window,
  }) {
    if (rawList is! List) return const <WatchVitalSample>[];
    final samples = <WatchVitalSample>[];

    for (final entry in rawList) {
      if (entry is! Map) continue;
      final map = entry.map((k, v) => MapEntry(k.toString(), v));

      final int? value = (map['value'] as num?)?.round();
      final int? epochMs = (map['timestampEpochMs'] as num?)?.toInt();
      if (value == null || epochMs == null || epochMs <= 0) {
        continue;
      }

      final DateTime timestamp =
          DateTime.fromMillisecondsSinceEpoch(epochMs, isUtc: true);

      // Guard against fabricated/corrupted timestamps outside the requested window
      // or beyond future clock skew.
      if (!BaselineVitalsMedianCalculator.isValidTimestamp(
        timestamp,
        referenceUtc: referenceUtc,
        window: window,
      )) {
        continue;
      }

      final String dataOrigin =
          (map['dataOrigin']?.toString() ?? '').trim();
      final String recordingMethod =
          (map['recordingMethod']?.toString() ?? 'unknown').trim().toLowerCase();
      final String deviceType =
          (map['deviceType']?.toString() ?? 'unknown').trim().toLowerCase();
      final String? manufacturer =
          _nonEmptyString(map['deviceManufacturer']);
      final String? model = _nonEmptyString(map['deviceModel']);
      final String? sampleId = _nonEmptyString(map['sampleId']);

      // Provenance integrity: manual entries inside Health Connect are NEVER
      // misattributed as smartwatch sensor telemetry.
      final bool isManualRecording = recordingMethod == 'manual_entry';
      final HealthDataSource resolvedSource = isManualRecording
          ? HealthDataSource.manualInput
          : HealthDataSource.watchSensor;
      final bool isReliable = !isManualRecording;

      final String sourceDevice = _formatSourceDevice(
        manufacturer: manufacturer,
        model: model,
        deviceType: deviceType,
        dataOrigin: dataOrigin,
      );

      samples.add(
        WatchVitalSample(
          value: value,
          timestamp: timestamp,
          source: resolvedSource,
          isSimulated: false,
          isReliableQuality: isReliable,
          sampleId: sampleId,
          sourceDevice: sourceDevice,
          metadata: <String, dynamic>{
            'health_connect': true,
            'metric': metric == WatchVitalMetric.pulse ? 'pulse' : 'spo2',
            if (dataOrigin.isNotEmpty) 'data_origin': dataOrigin,
            'recording_method': recordingMethod,
            'device_type': deviceType,
            'device_manufacturer': ?manufacturer,
            'device_model': ?model,
          },
        ),
      );
    }

    samples.sort((a, b) => a.timestamp.compareTo(b.timestamp));
    return samples;
  }

  static String _formatSourceDevice({
    required String? manufacturer,
    required String? model,
    required String deviceType,
    required String dataOrigin,
  }) {
    final parts = <String>[
      ?manufacturer,
      ?model,
    ];
    final hwLabel = parts.join(' ').trim();
    if (hwLabel.isNotEmpty && dataOrigin.isNotEmpty) {
      return '$hwLabel ($dataOrigin)';
    }
    if (hwLabel.isNotEmpty) return hwLabel;
    if (dataOrigin.isNotEmpty) {
      return deviceType != 'unknown' ? '$deviceType ($dataOrigin)' : dataOrigin;
    }
    return 'Health Connect';
  }

  static String? _detectDeviceName(List<WatchVitalSample> samples) {
    for (final s in samples.reversed) {
      if (!s.isReliableQuality) continue;
      final manufacturer = _nonEmptyString(s.metadata['device_manufacturer']);
      final model = _nonEmptyString(s.metadata['device_model']);
      final combined = [
        ?manufacturer,
        ?model,
      ].join(' ').trim();
      if (combined.isNotEmpty) return combined;
      if (s.sourceDevice != null && s.sourceDevice!.trim().isNotEmpty) {
        return s.sourceDevice!.trim();
      }
    }
    return null;
  }

  static DateTime? _latestTimestamp(List<WatchVitalSample> samples) {
    DateTime? latest;
    for (final s in samples) {
      if (!s.isReliableQuality) continue;
      final ts = s.timestamp.toUtc();
      if (latest == null || ts.isAfter(latest)) {
        latest = ts;
      }
    }
    return latest;
  }

  static List<String> _parseStringList(dynamic raw) {
    if (raw is List) {
      return raw.map((e) => e.toString()).toList(growable: false);
    }
    return const <String>[];
  }

  static String? _nonEmptyString(dynamic raw) {
    if (raw == null) return null;
    final s = raw.toString().trim();
    return s.isEmpty ? null : s;
  }
}
