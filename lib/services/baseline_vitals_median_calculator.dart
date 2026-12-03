import 'package:flutter/foundation.dart';
import 'health_data_provider.dart';
import 'watch_vitals_provider.dart';

/// Result of calculating the mathematical median for a single Baseline Vitals
/// metric (Pulse or SpO2).
@immutable
class BaselineMetricMedianResult {
  final int? medianValue;
  final double? exactMedian;
  final List<WatchVitalSample> admissibleSamples;
  final List<int> sortedValues;
  final int totalReceivedCount;
  final int rejectedInvalidCount;
  final int deduplicatedCount;
  final DateTime? latestSampleTimestamp;
  final HealthDataSource? resolvedSource;
  final bool isSimulated;

  const BaselineMetricMedianResult({
    required this.medianValue,
    required this.exactMedian,
    required this.admissibleSamples,
    required this.sortedValues,
    required this.totalReceivedCount,
    required this.rejectedInvalidCount,
    required this.deduplicatedCount,
    required this.latestSampleTimestamp,
    required this.resolvedSource,
    required this.isSimulated,
  });

  bool get hasValidMedian => medianValue != null;
}

/// Combined median calculation summary for Baseline Vitals (Pulse & SpO2).
@immutable
class BaselineVitalsMedianSummary {
  final BaselineMetricMedianResult pulse;
  final BaselineMetricMedianResult spo2;

  const BaselineVitalsMedianSummary({
    required this.pulse,
    required this.spo2,
  });

  bool get hasAnyValidMedian => pulse.hasValidMedian || spo2.hasValidMedian;
}

/// Dedicated mathematical median calculator for Baseline Vitals Auto-Fill (C4-C).
///
/// Algorithm:
/// 1. Receive a series of measurements over a short time interval ([window]).
/// 2. Validate timestamps, technical equipment bounds (`Pulse: 20..300 bpm`,
///    `SpO2: 50..100 %`), and source quality ([WatchVitalSample.isReliableQuality]).
/// 3. Remove ONLY technically invalid records and exact duplicate sensor records.
///    NEVER discard real high or low physiological values (e.g. `30, 30, 30, 30, 30, 150`)
///    merely because they differ from other readings.
/// 4. Sort the admissible values in ascending order.
/// 5. Calculate the mathematical median (for even counts, the average of the two
///    central sorted values).
///
/// Strictly isolated from Mode 2, Wellness, Gemini, and Consilium. Performs zero
/// medical classification.
class BaselineVitalsMedianCalculator {
  static const int minPulseBpm = 20;
  static const int maxPulseBpm = 300;
  static const int minSpo2Percent = 50;
  static const int maxSpo2Percent = 100;

  static const Duration defaultWindow = Duration(minutes: 15);
  static const Duration maxFutureClockSkew = Duration(minutes: 5);

  const BaselineVitalsMedianCalculator();

  static bool isTechnicallyAdmissiblePulse(int value) =>
      value >= minPulseBpm && value <= maxPulseBpm;

  static bool isTechnicallyAdmissibleSpo2(int value) =>
      value >= minSpo2Percent && value <= maxSpo2Percent;

  static bool isValidTimestamp(
    DateTime timestamp, {
    required DateTime referenceUtc,
    required Duration window,
  }) {
    final utc = timestamp.toUtc();
    if (utc.year < 1970 || utc.year > 2100) return false;
    if (utc.isAfter(referenceUtc.add(maxFutureClockSkew))) return false;
    final windowStart = referenceUtc.subtract(window);
    if (utc.isBefore(windowStart)) return false;
    return true;
  }

  /// Calculates the mathematical median for a series of Pulse (`bpm`) samples.
  static BaselineMetricMedianResult calculatePulseMedian(
    List<WatchVitalSample> samples, {
    DateTime? referenceTime,
    Duration window = defaultWindow,
    int minRequiredSamples = 1,
  }) {
    return _calculateMetricMedian(
      samples: samples,
      minBound: minPulseBpm,
      maxBound: maxPulseBpm,
      referenceTime: referenceTime,
      window: window,
      minRequiredSamples: minRequiredSamples,
    );
  }

  /// Calculates the mathematical median for a series of SpO2 (`%`) samples.
  static BaselineMetricMedianResult calculateSpo2Median(
    List<WatchVitalSample> samples, {
    DateTime? referenceTime,
    Duration window = defaultWindow,
    int minRequiredSamples = 1,
  }) {
    return _calculateMetricMedian(
      samples: samples,
      minBound: minSpo2Percent,
      maxBound: maxSpo2Percent,
      referenceTime: referenceTime,
      window: window,
      minRequiredSamples: minRequiredSamples,
    );
  }

  /// Calculates both Pulse and SpO2 medians from a [WatchVitalsReadResult].
  static BaselineVitalsMedianSummary calculateFromReadResult(
    WatchVitalsReadResult readResult, {
    DateTime? referenceTime,
    Duration window = defaultWindow,
    int minPulseSamples = 1,
    int minSpo2Samples = 1,
  }) {
    return BaselineVitalsMedianSummary(
      pulse: calculatePulseMedian(
        readResult.pulseSamples,
        referenceTime: referenceTime,
        window: window,
        minRequiredSamples: minPulseSamples,
      ),
      spo2: calculateSpo2Median(
        readResult.spo2Samples,
        referenceTime: referenceTime,
        window: window,
        minRequiredSamples: minSpo2Samples,
      ),
    );
  }

  static BaselineMetricMedianResult _calculateMetricMedian({
    required List<WatchVitalSample> samples,
    required int minBound,
    required int maxBound,
    DateTime? referenceTime,
    required Duration window,
    required int minRequiredSamples,
  }) {
    final int totalReceived = samples.length;
    if (totalReceived == 0) {
      return const BaselineMetricMedianResult(
        medianValue: null,
        exactMedian: null,
        admissibleSamples: [],
        sortedValues: [],
        totalReceivedCount: 0,
        rejectedInvalidCount: 0,
        deduplicatedCount: 0,
        latestSampleTimestamp: null,
        resolvedSource: null,
        isSimulated: false,
      );
    }

    final DateTime refUtc = (referenceTime ?? DateTime.now()).toUtc();
    int rejectedInvalid = 0;
    int deduplicated = 0;

    final Set<String> seenSampleIds = <String>{};
    final Set<String> seenTimestampValueKeys = <String>{};
    final List<WatchVitalSample> admissible = <WatchVitalSample>[];

    for (final sample in samples) {
      // 1. Check source & technical sensor reliability flag
      if (!sample.isReliableQuality ||
          sample.source == HealthDataSource.unknown) {
        rejectedInvalid++;
        continue;
      }

      // 2. Check technical equipment bounds (never trim real physiological highs/lows within bounds!)
      if (sample.value < minBound || sample.value > maxBound) {
        rejectedInvalid++;
        continue;
      }

      // 3. Check timestamp sanity and interval window
      if (!isValidTimestamp(
        sample.timestamp,
        referenceUtc: refUtc,
        window: window,
      )) {
        rejectedInvalid++;
        continue;
      }

      // 4. Deduplicate technical duplicates (same sampleId or identical timestamp + value)
      final String? cleanId = sample.sampleId?.trim();
      if (cleanId != null && cleanId.isNotEmpty) {
        if (!seenSampleIds.add(cleanId)) {
          deduplicated++;
          continue;
        }
      }
      final String tsValueKey =
          '${sample.timestamp.toUtc().millisecondsSinceEpoch}_${sample.value}';
      if (!seenTimestampValueKeys.add(tsValueKey)) {
        deduplicated++;
        continue;
      }

      admissible.add(sample);
    }

    if (admissible.length < minRequiredSamples || admissible.isEmpty) {
      return BaselineMetricMedianResult(
        medianValue: null,
        exactMedian: null,
        admissibleSamples: List<WatchVitalSample>.unmodifiable(admissible),
        sortedValues: const [],
        totalReceivedCount: totalReceived,
        rejectedInvalidCount: rejectedInvalid,
        deduplicatedCount: deduplicated,
        latestSampleTimestamp: null,
        resolvedSource: null,
        isSimulated: false,
      );
    }

    // 5. Sort admissible values ascending
    final List<int> sorted =
        admissible.map((s) => s.value).toList(growable: false)..sort();

    // 6. Compute mathematical median
    final int n = sorted.length;
    final double exactMedian;
    if (n.isOdd) {
      exactMedian = sorted[n ~/ 2].toDouble();
    } else {
      final int leftCenter = sorted[(n ~/ 2) - 1];
      final int rightCenter = sorted[n ~/ 2];
      exactMedian = (leftCenter + rightCenter) / 2.0;
    }
    final int roundedMedian = exactMedian.round();

    DateTime latestTs = admissible.first.timestamp.toUtc();
    bool anySimulated = false;
    HealthDataSource resolvedSource = admissible.first.source;
    for (final s in admissible) {
      final ts = s.timestamp.toUtc();
      if (ts.isAfter(latestTs)) {
        latestTs = ts;
      }
      if (s.isSimulated ||
          s.source == HealthDataSource.simulated ||
          s.source == HealthDataSource.testChip) {
        anySimulated = true;
        resolvedSource = HealthDataSource.simulated;
      }
    }

    return BaselineMetricMedianResult(
      medianValue: roundedMedian,
      exactMedian: exactMedian,
      admissibleSamples: List<WatchVitalSample>.unmodifiable(admissible),
      sortedValues: List<int>.unmodifiable(sorted),
      totalReceivedCount: totalReceived,
      rejectedInvalidCount: rejectedInvalid,
      deduplicatedCount: deduplicated,
      latestSampleTimestamp: latestTs,
      resolvedSource: resolvedSource,
      isSimulated: anySimulated,
    );
  }
}
