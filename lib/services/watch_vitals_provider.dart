import 'package:flutter/foundation.dart';
import 'health_data_provider.dart';

/// Biometric metric type read from a smartwatch provider during Baseline Vitals calibration.
enum WatchVitalMetric {
  pulse,
  spo2,
}

/// Outcome status of a one-shot Baseline Vitals watch read request.
enum WatchVitalsReadStatus {
  available,
  unavailable,
  noData,
  error,
}

/// Single timestamped biometric reading returned by a [WatchVitalsProvider].
@immutable
class WatchVitalSample {
  final int value;
  final DateTime timestamp;
  final HealthDataSource source;
  final bool isSimulated;
  final bool isReliableQuality;
  final String? sampleId;
  final String? sourceDevice;
  final Map<String, dynamic> metadata;

  const WatchVitalSample({
    required this.value,
    required this.timestamp,
    this.source = HealthDataSource.watchSensor,
    this.isSimulated = false,
    this.isReliableQuality = true,
    this.sampleId,
    this.sourceDevice,
    this.metadata = const {},
  });

  WatchVitalSample copyWith({
    int? value,
    DateTime? timestamp,
    HealthDataSource? source,
    bool? isSimulated,
    bool? isReliableQuality,
    String? sampleId,
    String? sourceDevice,
    Map<String, dynamic>? metadata,
  }) {
    return WatchVitalSample(
      value: value ?? this.value,
      timestamp: timestamp ?? this.timestamp,
      source: source ?? this.source,
      isSimulated: isSimulated ?? this.isSimulated,
      isReliableQuality: isReliableQuality ?? this.isReliableQuality,
      sampleId: sampleId ?? this.sampleId,
      sourceDevice: sourceDevice ?? this.sourceDevice,
      metadata: metadata ?? this.metadata,
    );
  }
}

/// Result envelope returned by [WatchVitalsProvider.readBaselineVitals].
@immutable
class WatchVitalsReadResult {
  final WatchVitalsReadStatus status;
  final List<WatchVitalSample> pulseSamples;
  final List<WatchVitalSample> spo2Samples;
  final HealthDataSource source;
  final bool isSimulated;
  final String providerName;
  final String? message;
  final double? samsungAverageHrBpm;
  final String? samsungAverageSource;

  const WatchVitalsReadResult({
    required this.status,
    this.pulseSamples = const [],
    this.spo2Samples = const [],
    required this.source,
    required this.isSimulated,
    required this.providerName,
    this.message,
    this.samsungAverageHrBpm,
    this.samsungAverageSource,
  });

  bool get isAvailable => status == WatchVitalsReadStatus.available;

  bool get hasAnySamples => pulseSamples.isNotEmpty || spo2Samples.isNotEmpty;

  factory WatchVitalsReadResult.unavailable({
    String providerName = 'UnconnectedWatchVitalsProvider',
    String message =
        'Smartwatch sensor unavailable. Enter Pulse and SpO2 manually.',
  }) {
    return WatchVitalsReadResult(
      status: WatchVitalsReadStatus.unavailable,
      source: HealthDataSource.watchSensor,
      isSimulated: false,
      providerName: providerName,
      message: message,
    );
  }

  factory WatchVitalsReadResult.noData({
    required String providerName,
    required HealthDataSource source,
    required bool isSimulated,
    String message =
        'No recent smartwatch measurements found. Enter Pulse and SpO2 manually.',
  }) {
    return WatchVitalsReadResult(
      status: WatchVitalsReadStatus.noData,
      source: source,
      isSimulated: isSimulated,
      providerName: providerName,
      message: message,
    );
  }

  factory WatchVitalsReadResult.error({
    required String providerName,
    required HealthDataSource source,
    required bool isSimulated,
    required String message,
  }) {
    return WatchVitalsReadResult(
      status: WatchVitalsReadStatus.error,
      source: source,
      isSimulated: isSimulated,
      providerName: providerName,
      message: message,
    );
  }
}

/// Minimal watch-ready abstraction for one-shot Baseline Vitals Auto-Fill (C4-C).
///
/// Implementations:
/// - [UnconnectedWatchVitalsProvider]: production default when no real watch
///   provider is connected (never fabricates or simulates watch readings).
/// - [MockWatchVitalsProvider]: used strictly in tests or via explicit DI,
///   tagging all samples with `source = HealthDataSource.simulated` and `isSimulated = true`.
/// - Future Samsung Health provider will implement this exact interface with
///   `source = HealthDataSource.watchSensor` and `isSimulated = false`.
abstract class WatchVitalsProvider {
  String get providerName;

  HealthDataSource get dataSource;

  bool get isSimulated;

  /// Fetches a short series of recent Pulse (bpm) measurements.
  Future<List<WatchVitalSample>> fetchPulseSeries({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  });

  /// Fetches available recent SpO2 (%) measurements.
  Future<List<WatchVitalSample>> fetchSpo2Series({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  });

  /// Performs a one-shot read of Pulse and SpO2 sample series for Baseline Vitals calibration.
  Future<WatchVitalsReadResult> readBaselineVitals({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  });
}

/// Default production provider when no physical smartwatch provider is connected.
/// Never fakes a successful watch read; reports an explicit unavailable state
/// while keeping manual input fully functional.
class UnconnectedWatchVitalsProvider implements WatchVitalsProvider {
  const UnconnectedWatchVitalsProvider();

  @override
  String get providerName => 'UnconnectedWatchVitalsProvider';

  @override
  HealthDataSource get dataSource => HealthDataSource.watchSensor;

  @override
  bool get isSimulated => false;

  @override
  Future<List<WatchVitalSample>> fetchPulseSeries({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  }) async =>
      const [];

  @override
  Future<List<WatchVitalSample>> fetchSpo2Series({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  }) async =>
      const [];

  @override
  Future<WatchVitalsReadResult> readBaselineVitals({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  }) async {
    return WatchVitalsReadResult.unavailable(
      providerName: providerName,
      message: 'Smartwatch not connected. Manual entry remains available.',
    );
  }
}

/// Mock implementation of [WatchVitalsProvider] used strictly in tests or via
/// explicit dependency injection.
///
/// Enforces that every sample returned is tagged with:
/// - `source: HealthDataSource.simulated`
/// - `isSimulated: true`
/// so mock measurements are never misattributed as real `watch_sensor` data.
class MockWatchVitalsProvider implements WatchVitalsProvider {
  final List<WatchVitalSample> _pulseSamples;
  final List<WatchVitalSample> _spo2Samples;
  final WatchVitalsReadStatus? statusOverride;
  final String? customMessage;
  final Duration simulatedLatency;
  final bool throwOnRead;

  MockWatchVitalsProvider({
    List<WatchVitalSample> pulseSamples = const [],
    List<WatchVitalSample> spo2Samples = const [],
    this.statusOverride,
    this.customMessage,
    this.simulatedLatency = Duration.zero,
    this.throwOnRead = false,
  })  : _pulseSamples = pulseSamples
            .map(
              (s) => s.copyWith(
                source: HealthDataSource.simulated,
                isSimulated: true,
              ),
            )
            .toList(growable: false),
        _spo2Samples = spo2Samples
            .map(
              (s) => s.copyWith(
                source: HealthDataSource.simulated,
                isSimulated: true,
              ),
            )
            .toList(growable: false);

  /// Convenience factory for building a mock provider from raw integer values
  /// spaced backwards from [referenceTime].
  factory MockWatchVitalsProvider.fromValues({
    required List<int> pulseValues,
    List<int> spo2Values = const [],
    DateTime? referenceTime,
    Duration sampleInterval = const Duration(seconds: 10),
    Duration simulatedLatency = Duration.zero,
  }) {
    final DateTime baseTime = (referenceTime ?? DateTime.now()).toUtc();
    final pulseList = <WatchVitalSample>[];
    for (int i = 0; i < pulseValues.length; i++) {
      final offset = sampleInterval * (pulseValues.length - 1 - i);
      pulseList.add(
        WatchVitalSample(
          value: pulseValues[i],
          timestamp: baseTime.subtract(offset),
          source: HealthDataSource.simulated,
          isSimulated: true,
          isReliableQuality: true,
          sampleId: 'mock_pulse_$i',
          sourceDevice: 'MockWatchVitalsProvider',
        ),
      );
    }

    final spo2List = <WatchVitalSample>[];
    for (int i = 0; i < spo2Values.length; i++) {
      final offset = sampleInterval * (spo2Values.length - 1 - i);
      spo2List.add(
        WatchVitalSample(
          value: spo2Values[i],
          timestamp: baseTime.subtract(offset),
          source: HealthDataSource.simulated,
          isSimulated: true,
          isReliableQuality: true,
          sampleId: 'mock_spo2_$i',
          sourceDevice: 'MockWatchVitalsProvider',
        ),
      );
    }

    return MockWatchVitalsProvider(
      pulseSamples: pulseList,
      spo2Samples: spo2List,
      simulatedLatency: simulatedLatency,
    );
  }

  @override
  String get providerName => 'MockWatchVitalsProvider';

  @override
  HealthDataSource get dataSource => HealthDataSource.simulated;

  @override
  bool get isSimulated => true;

  @override
  Future<List<WatchVitalSample>> fetchPulseSeries({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  }) async {
    if (simulatedLatency > Duration.zero) {
      await Future<void>.delayed(simulatedLatency);
    }
    if (throwOnRead) {
      throw StateError(customMessage ?? 'Mock watch sensor read error');
    }
    return List<WatchVitalSample>.unmodifiable(_pulseSamples);
  }

  @override
  Future<List<WatchVitalSample>> fetchSpo2Series({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  }) async {
    if (simulatedLatency > Duration.zero) {
      await Future<void>.delayed(simulatedLatency);
    }
    if (throwOnRead) {
      throw StateError(customMessage ?? 'Mock watch sensor read error');
    }
    return List<WatchVitalSample>.unmodifiable(_spo2Samples);
  }

  @override
  Future<WatchVitalsReadResult> readBaselineVitals({
    Duration window = const Duration(minutes: 15),
    DateTime? now,
  }) async {
    if (simulatedLatency > Duration.zero) {
      await Future<void>.delayed(simulatedLatency);
    }
    if (throwOnRead) {
      return WatchVitalsReadResult.error(
        providerName: providerName,
        source: HealthDataSource.simulated,
        isSimulated: true,
        message: customMessage ?? 'Failed to read watch measurements.',
      );
    }
    if (statusOverride == WatchVitalsReadStatus.unavailable) {
      return WatchVitalsReadResult(
        status: WatchVitalsReadStatus.unavailable,
        source: HealthDataSource.simulated,
        isSimulated: true,
        providerName: providerName,
        message:
            customMessage ?? 'Watch sensor unavailable. Enter values manually.',
      );
    }
    if (statusOverride == WatchVitalsReadStatus.error) {
      return WatchVitalsReadResult.error(
        providerName: providerName,
        source: HealthDataSource.simulated,
        isSimulated: true,
        message: customMessage ?? 'Watch sensor communication error.',
      );
    }
    if (statusOverride == WatchVitalsReadStatus.noData ||
        (_pulseSamples.isEmpty && _spo2Samples.isEmpty)) {
      return WatchVitalsReadResult.noData(
        providerName: providerName,
        source: HealthDataSource.simulated,
        isSimulated: true,
        message:
            customMessage ?? 'No recent watch measurements found in window.',
      );
    }
    return WatchVitalsReadResult(
      status: WatchVitalsReadStatus.available,
      pulseSamples: List<WatchVitalSample>.unmodifiable(_pulseSamples),
      spo2Samples: List<WatchVitalSample>.unmodifiable(_spo2Samples),
      source: HealthDataSource.simulated,
      isSimulated: true,
      providerName: providerName,
      message: customMessage,
    );
  }
}
