import 'dart:math' as math;
import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import '../services/api/vitals_api_models.dart';
import '../services/vitals_monitor_service.dart';

/// Live connectivity & freshness status for the Workout Monitoring header pill.
enum WorkoutWatchLinkStatus {
  live,
  offline,
  signalLost,
}

@immutable
class WorkoutWatchStatusSnapshot {
  final WorkoutWatchLinkStatus status;
  final String label;
  final bool isCurrentHrFresh;
  final DateTime? lastValidMeasuredAtUtc;

  const WorkoutWatchStatusSnapshot({
    required this.status,
    required this.label,
    required this.isCurrentHrFresh,
    this.lastValidMeasuredAtUtc,
  });
}

/// Authoritative, deduplicated physiological HR sample belonging strictly to a single WorkoutSession.
@immutable
class WorkoutTelemetryPoint {
  final DateTime timestampUtc;
  final int pulse;
  final String? externalRecordId;
  final String source;

  const WorkoutTelemetryPoint({
    required this.timestampUtc,
    required this.pulse,
    this.externalRecordId,
    this.source = 'watch_sensor',
  });
}

/// Immutable telemetry series and full-fidelity statistics derived strictly from valid,
/// deduplicated measurements of the active WorkoutSession (never computed from downsampled points).
@immutable
class WorkoutTelemetrySeries {
  static const int minValidPulseBpm = 20;
  static const int maxValidPulseBpm = 300;
  static const Duration defaultGapThreshold = Duration(minutes: 3);
  static const int defaultMaxPlottedPointsPerSegment = 96;

  /// Full deduplicated chronologically sorted (original `measured_at` ASC) valid points.
  final List<WorkoutTelemetryPoint> points;

  /// Continuous line segments split wherever a telemetry gap exceeds [gapThreshold].
  final List<List<WorkoutTelemetryPoint>> segments;

  /// Extrema-preserving plotted segments for rendering long sessions without hiding spikes.
  final List<List<WorkoutTelemetryPoint>> plottedSegments;

  /// Exact statistics computed over the full [points] list (null when [points] is empty).
  final int? minBpm;
  final int? avgBpm;
  final int? maxBpm;

  const WorkoutTelemetrySeries({
    required this.points,
    required this.segments,
    required this.plottedSegments,
    this.minBpm,
    this.avgBpm,
    this.maxBpm,
  });

  bool get isEmpty => points.isEmpty;
  WorkoutTelemetryPoint? get latestPoint => points.isNotEmpty ? points.last : null;

  /// Builds a clean, session-isolated, deduplicated series from authoritative [PulseRecord]s.
  ///
  /// Enforces:
  /// - Strictly matches [activeSessionId] and (when present) [activeCycleId].
  /// - Strictly `phase == 'workout'` (excludes Normal, Recovery, standby, and historical samples).
  /// - Excludes invalid readings and HR=0 sensor loss (`pulse < 20 || pulse > 300`).
  /// - Excludes simulated/synthetic points when [allowSimulated] is false.
  /// - Deduplicates by `externalRecordId` (when present) and by `(timestampUtcMs, pulse)`.
  /// - Sorts strictly by original `measured_at` ASC.
  /// - Computes MIN / AVG / MAX over the full valid dataset (never over downsampled points).
  factory WorkoutTelemetrySeries.fromRecords({
    required Iterable<PulseRecord> records,
    required String? activeSessionId,
    String? activeCycleId,
    bool allowSimulated = false,
    Duration gapThreshold = defaultGapThreshold,
    int maxPlottedPointsPerSegment = defaultMaxPlottedPointsPerSegment,
  }) {
    final cleanSession = activeSessionId?.trim();
    if (cleanSession == null || cleanSession.isEmpty) {
      return const WorkoutTelemetrySeries(
        points: <WorkoutTelemetryPoint>[],
        segments: <List<WorkoutTelemetryPoint>>[],
        plottedSegments: <List<WorkoutTelemetryPoint>>[],
      );
    }
    final cleanCycle = activeCycleId?.trim();

    final seenExternalIds = <String>{};
    final seenTimePulseKeys = <String>{};
    final validPoints = <WorkoutTelemetryPoint>[];

    for (final rec in records) {
      // Strictly isolate to the active WorkoutSession
      final recSession = rec.sessionId?.trim();
      if (recSession != cleanSession) continue;

      // Strictly isolate to active MedicalCycle when present on both sides
      final recCycle = rec.cycleId?.trim();
      if (cleanCycle != null &&
          cleanCycle.isNotEmpty &&
          recCycle != null &&
          recCycle.isNotEmpty &&
          recCycle != cleanCycle) {
        continue;
      }

      // Strictly workout phase only (exclude Normal, Recovery, standby, historical)
      if (rec.phase.trim().toLowerCase() != 'workout') continue;

      // Exclude HR=0 sensor loss and technically invalid values
      if (rec.pulse < minValidPulseBpm || rec.pulse > maxValidPulseBpm) continue;

      // Never mix synthetic/simulated points into real telemetry graphs
      final normSource = rec.source.trim().toLowerCase();
      final isSynthetic = rec.isSimulated ||
          normSource == 'simulated' ||
          normSource == 'test_chip' ||
          normSource == 'time_simulation';
      if (!allowSimulated && isSynthetic) continue;

      final utcTs = rec.timestamp.toUtc();
      final extId = rec.externalRecordId?.trim();
      if (extId != null && extId.isNotEmpty) {
        if (!seenExternalIds.add(extId)) continue;
      }
      final tpKey = '${utcTs.millisecondsSinceEpoch}|${rec.pulse}';
      if (!seenTimePulseKeys.add(tpKey)) continue;

      validPoints.add(
        WorkoutTelemetryPoint(
          timestampUtc: utcTs,
          pulse: rec.pulse,
          externalRecordId: (extId != null && extId.isNotEmpty) ? extId : null,
          source: rec.source,
        ),
      );
    }

    if (validPoints.isEmpty) {
      return const WorkoutTelemetrySeries(
        points: <WorkoutTelemetryPoint>[],
        segments: <List<WorkoutTelemetryPoint>>[],
        plottedSegments: <List<WorkoutTelemetryPoint>>[],
      );
    }

    // Sort strictly by original measurement timestamp ASC (handles delayed / out-of-order deliveries)
    validPoints.sort((a, b) => a.timestampUtc.compareTo(b.timestampUtc));

    // Collapse exact same-timestamp duplicates (keeping last unique pulse only if distinct)
    int minVal = validPoints.first.pulse;
    int maxVal = validPoints.first.pulse;
    int sumVal = 0;
    for (final p in validPoints) {
      if (p.pulse < minVal) minVal = p.pulse;
      if (p.pulse > maxVal) maxVal = p.pulse;
      sumVal += p.pulse;
    }
    final int avgVal = (sumVal / validPoints.length).round();

    // Split into continuous segments wherever a gap exceeds gapThreshold (never bridge gaps!)
    final segments = <List<WorkoutTelemetryPoint>>[];
    var currentSegment = <WorkoutTelemetryPoint>[validPoints.first];
    for (int i = 1; i < validPoints.length; i++) {
      final prev = validPoints[i - 1];
      final cur = validPoints[i];
      if (cur.timestampUtc.difference(prev.timestampUtc) > gapThreshold) {
        segments.add(List<WorkoutTelemetryPoint>.unmodifiable(currentSegment));
        currentSegment = <WorkoutTelemetryPoint>[cur];
      } else {
        currentSegment.add(cur);
      }
    }
    segments.add(List<WorkoutTelemetryPoint>.unmodifiable(currentSegment));

    // Extrema-preserving downsampling per segment (never averages away brief peaks or troughs!)
    final plotted = segments
        .map((seg) => downsamplePreservingExtrema(seg, maxPoints: maxPlottedPointsPerSegment))
        .toList(growable: false);

    return WorkoutTelemetrySeries(
      points: List<WorkoutTelemetryPoint>.unmodifiable(validPoints),
      segments: List<List<WorkoutTelemetryPoint>>.unmodifiable(segments),
      plottedSegments: List<List<WorkoutTelemetryPoint>>.unmodifiable(plotted),
      minBpm: minVal,
      avgBpm: avgVal,
      maxBpm: maxVal,
    );
  }

  /// HR-03: Builds the authoritative WorkoutSession chart series directly from Backend's
  /// `GET /api/v1/vitals/workout/session/{session_id}/telemetry` full-session snapshot.
  ///
  /// Enforces:
  /// - Zero rolling-window truncation (uses full authoritative server session).
  /// - Preserves Backend-computed full-session MIN / AVG / MAX when present.
  /// - Never bridges telemetry gaps > 180 seconds ([gapThreshold]).
  /// - Never fabricates chart points.
  factory WorkoutTelemetrySeries.fromServerSnapshot(
    WorkoutSessionTelemetryResponseDto snapshot, {
    Duration gapThreshold = defaultGapThreshold,
    int maxPlottedPointsPerSegment = defaultMaxPlottedPointsPerSegment,
  }) {
    final seenExternalIds = <String>{};
    final seenTimePulseKeys = <String>{};
    final validPoints = <WorkoutTelemetryPoint>[];

    for (final pt in snapshot.points) {
      if (pt.pulse < minValidPulseBpm || pt.pulse > maxValidPulseBpm) continue;
      final utcTs = pt.measuredAtUtc.toUtc();
      final extId = pt.externalRecordId?.trim();
      if (extId != null && extId.isNotEmpty) {
        if (!seenExternalIds.add(extId)) continue;
      }
      final tpKey = '${utcTs.millisecondsSinceEpoch}|${pt.pulse}';
      if (!seenTimePulseKeys.add(tpKey)) continue;
      validPoints.add(
        WorkoutTelemetryPoint(
          timestampUtc: utcTs,
          pulse: pt.pulse,
          externalRecordId: (extId != null && extId.isNotEmpty) ? extId : null,
          source: pt.source,
        ),
      );
    }

    if (validPoints.isEmpty) {
      return WorkoutTelemetrySeries(
        points: const <WorkoutTelemetryPoint>[],
        segments: const <List<WorkoutTelemetryPoint>>[],
        plottedSegments: const <List<WorkoutTelemetryPoint>>[],
        minBpm: snapshot.minBpm,
        avgBpm: snapshot.avgBpm,
        maxBpm: snapshot.maxBpm,
      );
    }

    validPoints.sort((a, b) => a.timestampUtc.compareTo(b.timestampUtc));

    int minVal = validPoints.first.pulse;
    int maxVal = validPoints.first.pulse;
    int sumVal = 0;
    for (final p in validPoints) {
      if (p.pulse < minVal) minVal = p.pulse;
      if (p.pulse > maxVal) maxVal = p.pulse;
      sumVal += p.pulse;
    }
    final int avgVal = (sumVal / validPoints.length).round();

    final segments = <List<WorkoutTelemetryPoint>>[];
    var currentSegment = <WorkoutTelemetryPoint>[validPoints.first];
    for (int i = 1; i < validPoints.length; i++) {
      final prev = validPoints[i - 1];
      final cur = validPoints[i];
      if (cur.timestampUtc.difference(prev.timestampUtc) > gapThreshold) {
        segments.add(List<WorkoutTelemetryPoint>.unmodifiable(currentSegment));
        currentSegment = <WorkoutTelemetryPoint>[cur];
      } else {
        currentSegment.add(cur);
      }
    }
    segments.add(List<WorkoutTelemetryPoint>.unmodifiable(currentSegment));

    final plotted = segments
        .map((seg) => downsamplePreservingExtrema(seg, maxPoints: maxPlottedPointsPerSegment))
        .toList(growable: false);

    return WorkoutTelemetrySeries(
      points: List<WorkoutTelemetryPoint>.unmodifiable(validPoints),
      segments: List<List<WorkoutTelemetryPoint>>.unmodifiable(segments),
      plottedSegments: List<List<WorkoutTelemetryPoint>>.unmodifiable(plotted),
      minBpm: snapshot.minBpm ?? minVal,
      avgBpm: snapshot.avgBpm ?? avgVal,
      maxBpm: snapshot.maxBpm ?? maxVal,
    );
  }

  /// Extrema-preserving downsampling (min/max bucket preservation).
  /// Guarantees that the first point, last point, and the exact local minimum & maximum
  /// of every bucket are preserved in strict chronological order without averaging.
  static List<WorkoutTelemetryPoint> downsamplePreservingExtrema(
    List<WorkoutTelemetryPoint> source, {
    int maxPoints = defaultMaxPlottedPointsPerSegment,
  }) {
    if (source.length <= maxPoints || maxPoints < 4) {
      return source;
    }

    final int interiorCount = source.length - 2;
    final int bucketCount = math.max(1, (maxPoints - 2) ~/ 2);
    final double bucketSize = interiorCount / bucketCount;

    final out = <WorkoutTelemetryPoint>[source.first];
    for (int b = 0; b < bucketCount; b++) {
      final int startIdx = 1 + (b * bucketSize).floor();
      final int endIdx = math.min(
        source.length - 1,
        1 + ((b + 1) * bucketSize).floor(),
      );
      if (startIdx >= endIdx) continue;

      int minIdx = startIdx;
      int maxIdx = startIdx;
      for (int i = startIdx + 1; i < endIdx; i++) {
        if (source[i].pulse < source[minIdx].pulse) minIdx = i;
        if (source[i].pulse > source[maxIdx].pulse) maxIdx = i;
      }

      if (minIdx == maxIdx) {
        out.add(source[minIdx]);
      } else if (minIdx < maxIdx) {
        out.add(source[minIdx]);
        out.add(source[maxIdx]);
      } else {
        out.add(source[maxIdx]);
        out.add(source[minIdx]);
      }
    }
    out.add(source.last);
    return List<WorkoutTelemetryPoint>.unmodifiable(out);
  }
}

/// Resolves honest watch connectivity & HR freshness state for the Workout Monitoring HUD.
/// Never presents stale HR as live current HR and never fabricates `WATCH • LIVE`.
///
/// HR-03: When [directLiveStreamEnabled] is true (live Watch -> Phone `/aegis/s4b/live_bpm`
/// stream active), LIVE status requires a genuinely fresh direct BPM (`<= liveFreshnessWindow`,
/// default 15s) rather than treating a 60s–150s old batch tail as live.
WorkoutWatchStatusSnapshot resolveWorkoutWatchStatus({
  required bool isWatchLiveConnected,
  required bool isSignalLostZeroPulse,
  required WorkoutTelemetryPoint? latestValidPoint,
  required DateTime nowUtc,
  DateTime? workoutStartUtc,
  Duration freshnessWindow = const Duration(seconds: 150),
  int? directLiveBpm,
  DateTime? directLiveBpmMeasuredAtUtc,
  bool directLiveStreamEnabled = false,
  Duration liveFreshnessWindow = const Duration(seconds: 15),
}) {
  if (isSignalLostZeroPulse) {
    return WorkoutWatchStatusSnapshot(
      status: WorkoutWatchLinkStatus.signalLost,
      label: 'SIGNAL LOST',
      isCurrentHrFresh: false,
      lastValidMeasuredAtUtc: directLiveBpmMeasuredAtUtc ?? latestValidPoint?.timestampUtc,
    );
  }

  if (!isWatchLiveConnected) {
    return WorkoutWatchStatusSnapshot(
      status: WorkoutWatchLinkStatus.offline,
      label: 'WATCH • OFFLINE',
      isCurrentHrFresh: false,
      lastValidMeasuredAtUtc: directLiveBpmMeasuredAtUtc ?? latestValidPoint?.timestampUtc,
    );
  }

  if (directLiveStreamEnabled) {
    final bool validDirectValue = directLiveBpm != null &&
        directLiveBpm >= WorkoutTelemetrySeries.minValidPulseBpm &&
        directLiveBpm <= WorkoutTelemetrySeries.maxValidPulseBpm &&
        directLiveBpmMeasuredAtUtc != null;
    if (validDirectValue) {
      final Duration liveAge = nowUtc.difference(directLiveBpmMeasuredAtUtc.toUtc());
      final bool liveFresh =
          liveAge <= liveFreshnessWindow && liveAge >= const Duration(seconds: -10);
      if (liveFresh) {
        return WorkoutWatchStatusSnapshot(
          status: WorkoutWatchLinkStatus.live,
          label: 'WATCH • LIVE',
          isCurrentHrFresh: true,
          lastValidMeasuredAtUtc: directLiveBpmMeasuredAtUtc.toUtc(),
        );
      }
    }
    return WorkoutWatchStatusSnapshot(
      status: WorkoutWatchLinkStatus.signalLost,
      label: 'SIGNAL LOST',
      isCurrentHrFresh: false,
      lastValidMeasuredAtUtc: directLiveBpmMeasuredAtUtc ?? latestValidPoint?.timestampUtc,
    );
  }

  if (latestValidPoint == null) {
    final bool waitedTooLong = workoutStartUtc != null &&
        nowUtc.difference(workoutStartUtc.toUtc()) > freshnessWindow;
    if (waitedTooLong) {
      return const WorkoutWatchStatusSnapshot(
        status: WorkoutWatchLinkStatus.signalLost,
        label: 'SIGNAL LOST',
        isCurrentHrFresh: false,
      );
    }
    return const WorkoutWatchStatusSnapshot(
      status: WorkoutWatchLinkStatus.live,
      label: 'WATCH • LIVE',
      isCurrentHrFresh: false,
    );
  }

  final Duration age = nowUtc.difference(latestValidPoint.timestampUtc);
  final bool fresh = age <= freshnessWindow && age >= const Duration(minutes: -5);
  if (!fresh) {
    return WorkoutWatchStatusSnapshot(
      status: WorkoutWatchLinkStatus.signalLost,
      label: 'SIGNAL LOST',
      isCurrentHrFresh: false,
      lastValidMeasuredAtUtc: latestValidPoint.timestampUtc,
    );
  }

  return WorkoutWatchStatusSnapshot(
    status: WorkoutWatchLinkStatus.live,
    label: 'WATCH • LIVE',
    isCurrentHrFresh: true,
    lastValidMeasuredAtUtc: latestValidPoint.timestampUtc,
  );
}

/// Functional real-telemetry heart rate chart rendered with `CustomPainter`.
///
/// Design & mathematical invariants:
/// - Cyan `#2CE8F5`, `2.5 dp` stroke, moderate vertical gradient fill.
/// - Monotone cubic Hermite spline (Fritsch-Carlson) — mathematically zero overshoot.
/// - Dynamic Y-axis range with 4 horizontal dashed guides.
/// - 3 real `HH:MM` timestamps on X-axis.
/// - Luminous marker on the latest actual measurement (only highlighted as active when fresh).
/// - Clean line breaks across telemetry gaps; single glowing dot for 1 measurement.
class WorkoutTelemetryChart extends StatelessWidget {
  final WorkoutTelemetrySeries series;
  final bool highlightLatestAsLive;
  final DateTime? fallbackStartLocal;

  const WorkoutTelemetryChart({
    super.key,
    required this.series,
    required this.highlightLatestAsLive,
    this.fallbackStartLocal,
  });

  @override
  Widget build(BuildContext context) {
    final String? labelFontFamily = DefaultTextStyle.of(context).style.fontFamily;
    return RepaintBoundary(
      child: CustomPaint(
        painter: _WorkoutTelemetryChartPainter(
          series: series,
          highlightLatestAsLive: highlightLatestAsLive,
          fallbackStartLocal: fallbackStartLocal,
          labelFontFamily: labelFontFamily,
        ),
        child: const SizedBox.expand(),
      ),
    );
  }
}

class _WorkoutTelemetryChartPainter extends CustomPainter {
  final WorkoutTelemetrySeries series;
  final bool highlightLatestAsLive;
  final DateTime? fallbackStartLocal;
  final String? labelFontFamily;

  static const Color _cyan = Color(0xFF2CE8F5);
  static const Color _muted = Color(0xFF8A94A6);
  static const Color _guide = Color(0xFF222B38);
  static const Color _amber = Color(0xFFF5A623);

  _WorkoutTelemetryChartPainter({
    required this.series,
    required this.highlightLatestAsLive,
    this.fallbackStartLocal,
    this.labelFontFamily,
  });

  @override
  void paint(Canvas canvas, Size size) {
    if (size.width <= 40 || size.height <= 40) return;

    const double leftPad = 34.0;
    const double rightPad = 12.0;
    const double topPad = 10.0;
    const double bottomPad = 24.0;

    final Rect plotRect = Rect.fromLTWH(
      leftPad,
      topPad,
      size.width - leftPad - rightPad,
      size.height - topPad - bottomPad,
    );
    if (plotRect.width <= 10 || plotRect.height <= 10) return;

    // 1. Dynamic Y-axis bounds (always 4 evenly spaced horizontal dashed guides)
    final _YAxisBounds yBounds = _computeYBounds(series);

    final Paint dashPaint = Paint()
      ..color = _guide
      ..strokeWidth = 1.0
      ..style = PaintingStyle.stroke;

    for (int i = 0; i < 4; i++) {
      final double frac = i / 3.0; // 0 = top (maxY), 1 = bottom (minY)
      final double y = plotRect.top + frac * plotRect.height;
      final int labelVal = (yBounds.maxY - frac * (yBounds.maxY - yBounds.minY)).round();

      _drawDashedLine(canvas, Offset(plotRect.left, y), Offset(plotRect.right, y), dashPaint);
      _drawText(
        canvas,
        '$labelVal',
        Offset(0, y - 6.5),
        maxWidth: leftPad - 6,
        align: TextAlign.right,
        color: _muted,
        fontSize: 11,
      );
    }

    // 2. Empty state: clean guides + honest placeholder, zero fake points
    if (series.isEmpty) {
      _drawText(
        canvas,
        'Waiting for real-time watch telemetry...',
        Offset(plotRect.left, plotRect.center.dy - 7),
        maxWidth: plotRect.width,
        align: TextAlign.center,
        color: _muted.withValues(alpha: 0.75),
        fontSize: 12,
      );
      if (fallbackStartLocal != null) {
        _drawText(
          canvas,
          _fmtHm(fallbackStartLocal!),
          Offset(plotRect.left, plotRect.bottom + 7),
          maxWidth: 48,
          align: TextAlign.left,
          color: _muted,
          fontSize: 11,
        );
      }
      return;
    }

    // 3. Time axis (original measured_at) & 3 real HH:MM labels
    final DateTime startUtc = series.points.first.timestampUtc;
    final DateTime endUtc = series.points.last.timestampUtc;
    final int spanMs = endUtc.millisecondsSinceEpoch - startUtc.millisecondsSinceEpoch;

    double mapX(DateTime utc) {
      if (spanMs <= 0) return plotRect.center.dx;
      final double t = (utc.millisecondsSinceEpoch - startUtc.millisecondsSinceEpoch) / spanMs;
      return plotRect.left + t.clamp(0.0, 1.0) * plotRect.width;
    }

    double mapY(int pulse) {
      final double range = (yBounds.maxY - yBounds.minY).toDouble();
      if (range <= 0) return plotRect.center.dy;
      final double norm = (pulse - yBounds.minY) / range;
      return plotRect.bottom - norm.clamp(0.0, 1.0) * plotRect.height;
    }

    // Draw 3 real HH:MM timestamps along bottom
    final DateTime startLocal = startUtc.toLocal();
    final DateTime endLocal = endUtc.toLocal();
    if (spanMs <= 0) {
      _drawText(
        canvas,
        _fmtHm(startLocal),
        Offset(plotRect.center.dx - 24, plotRect.bottom + 7),
        maxWidth: 48,
        align: TextAlign.center,
        color: _muted,
        fontSize: 11,
      );
    } else {
      final DateTime midLocal = DateTime.fromMillisecondsSinceEpoch(
        startUtc.millisecondsSinceEpoch + spanMs ~/ 2,
        isUtc: true,
      ).toLocal();
      _drawText(
        canvas,
        _fmtHm(startLocal),
        Offset(plotRect.left, plotRect.bottom + 7),
        maxWidth: 50,
        align: TextAlign.left,
        color: _muted,
        fontSize: 11,
      );
      _drawText(
        canvas,
        _fmtHm(midLocal),
        Offset(plotRect.center.dx - 25, plotRect.bottom + 7),
        maxWidth: 50,
        align: TextAlign.center,
        color: _muted,
        fontSize: 11,
      );
      _drawText(
        canvas,
        _fmtHm(endLocal),
        Offset(plotRect.right - 50, plotRect.bottom + 7),
        maxWidth: 50,
        align: TextAlign.right,
        color: _muted,
        fontSize: 11,
      );
    }

    // 4. Plot each continuous segment (gaps leave clean visual breaks!)
    final Paint lineGlowPaint = Paint()
      ..color = _cyan.withValues(alpha: 0.28)
      ..strokeWidth = 6.5
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;

    final Paint linePaint = Paint()
      ..color = _cyan
      ..strokeWidth = 2.5
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;

    final Paint fillPaint = Paint()
      ..shader = ui.Gradient.linear(
        Offset(0, plotRect.top),
        Offset(0, plotRect.bottom),
        <Color>[
          _cyan.withValues(alpha: 0.30),
          _cyan.withValues(alpha: 0.08),
          _cyan.withValues(alpha: 0.0),
        ],
        const <double>[0.0, 0.65, 1.0],
      )
      ..style = PaintingStyle.fill;

    Offset? latestOffset;
    for (final segment in series.plottedSegments) {
      if (segment.isEmpty) continue;
      final offsets = segment
          .map((p) => Offset(mapX(p.timestampUtc), mapY(p.pulse)))
          .toList(growable: false);
      latestOffset = offsets.last;

      if (offsets.length == 1) {
        // Single valid sample -> clean isolated point (no fake line)
        canvas.drawCircle(
          offsets.first,
          6.0,
          Paint()..color = _cyan.withValues(alpha: 0.25),
        );
        canvas.drawCircle(offsets.first, 3.5, Paint()..color = _cyan);
        continue;
      }

      final Path strokePath = _buildMonotoneCubicPath(offsets);
      final Path fillPath = Path.from(strokePath)
        ..lineTo(offsets.last.dx, plotRect.bottom)
        ..lineTo(offsets.first.dx, plotRect.bottom)
        ..close();

      canvas.drawPath(fillPath, fillPaint);
      canvas.drawPath(strokePath, lineGlowPaint);
      canvas.drawPath(strokePath, linePaint);
    }

    // 5. Luminous marker on latest actual measurement
    if (latestOffset != null) {
      final Color markerColor = highlightLatestAsLive ? _cyan : _amber;
      canvas.drawCircle(
        latestOffset,
        11.0,
        Paint()..color = markerColor.withValues(alpha: 0.16),
      );
      canvas.drawCircle(
        latestOffset,
        6.5,
        Paint()..color = markerColor.withValues(alpha: 0.38),
      );
      canvas.drawCircle(
        latestOffset,
        3.8,
        Paint()..color = highlightLatestAsLive ? const Color(0xFF7CEFF8) : _amber,
      );
    }
  }

  /// Fritsch-Carlson monotone cubic Hermite spline.
  /// Mathematically guaranteed to never overshoot local extrema or create artificial peaks/dips.
  static Path _buildMonotoneCubicPath(List<Offset> pts) {
    final path = Path()..moveTo(pts.first.dx, pts.first.dy);
    final int n = pts.length;
    if (n == 2) {
      path.lineTo(pts[1].dx, pts[1].dy);
      return path;
    }

    final dx = List<double>.filled(n - 1, 0.0);
    final dy = List<double>.filled(n - 1, 0.0);
    final slopes = List<double>.filled(n - 1, 0.0);
    for (int i = 0; i < n - 1; i++) {
      dx[i] = pts[i + 1].dx - pts[i].dx;
      dy[i] = pts[i + 1].dy - pts[i].dy;
      slopes[i] = dx[i].abs() < 1e-6 ? 0.0 : dy[i] / dx[i];
    }

    final tangents = List<double>.filled(n, 0.0);
    tangents[0] = slopes[0];
    tangents[n - 1] = slopes[n - 2];
    for (int i = 1; i < n - 1; i++) {
      if (slopes[i - 1] * slopes[i] <= 0.0) {
        tangents[i] = 0.0;
      } else {
        final double w1 = 2 * dx[i] + dx[i - 1];
        final double w2 = dx[i] + 2 * dx[i - 1];
        tangents[i] = (w1 + w2) / (w1 / slopes[i - 1] + w2 / slopes[i]);
      }
    }

    // Fritsch-Carlson monotonicity clamp
    for (int i = 0; i < n - 1; i++) {
      if (slopes[i].abs() < 1e-6) {
        tangents[i] = 0.0;
        tangents[i + 1] = 0.0;
      } else {
        final double alpha = tangents[i] / slopes[i];
        final double beta = tangents[i + 1] / slopes[i];
        final double hypotSq = alpha * alpha + beta * beta;
        if (hypotSq > 9.0) {
          final double tau = 3.0 / math.sqrt(hypotSq);
          tangents[i] = tau * alpha * slopes[i];
          tangents[i + 1] = tau * beta * slopes[i];
        }
      }
    }

    for (int i = 0; i < n - 1; i++) {
      final double h = dx[i];
      if (h.abs() < 1e-6) {
        path.lineTo(pts[i + 1].dx, pts[i + 1].dy);
        continue;
      }
      final double cp1x = pts[i].dx + h / 3.0;
      final double cp1y = pts[i].dy + tangents[i] * h / 3.0;
      final double cp2x = pts[i + 1].dx - h / 3.0;
      final double cp2y = pts[i + 1].dy - tangents[i + 1] * h / 3.0;
      path.cubicTo(cp1x, cp1y, cp2x, cp2y, pts[i + 1].dx, pts[i + 1].dy);
    }

    return path;
  }

  static _YAxisBounds _computeYBounds(WorkoutTelemetrySeries s) {
    if (s.isEmpty || s.minBpm == null || s.maxBpm == null) {
      return const _YAxisBounds(minY: 100, maxY: 160);
    }
    int minVal = s.minBpm!;
    int maxVal = s.maxBpm!;
    // Pad slightly and snap to multiples of 10 with at least 30 BPM span so 4 integer guides look crisp
    int lower = ((minVal - 8) ~/ 10) * 10;
    int upper = (((maxVal + 8) + 9) ~/ 10) * 10;
    if (lower < 30) lower = 30;
    if (upper - lower < 30) {
      final int center = ((minVal + maxVal) ~/ 20) * 10;
      lower = math.max(30, center - 15);
      upper = lower + 30;
    }
    // Snap span to a multiple of 30 (step 10/20/30 per 3 intervals) for clean integer tick labels
    final int span = upper - lower;
    final int step = math.max(10, ((span / 3.0) / 10.0).ceil() * 10);
    final int snappedUpper = lower + step * 3;
    return _YAxisBounds(minY: lower, maxY: snappedUpper);
  }

  static void _drawDashedLine(Canvas canvas, Offset a, Offset b, Paint paint) {
    const double dash = 4.0;
    const double gap = 4.0;
    double x = a.dx;
    while (x < b.dx) {
      final double endX = math.min(x + dash, b.dx);
      canvas.drawLine(Offset(x, a.dy), Offset(endX, b.dy), paint);
      x += dash + gap;
    }
  }

  void _drawText(
    Canvas canvas,
    String text,
    Offset offset, {
    required double maxWidth,
    required TextAlign align,
    required Color color,
    required double fontSize,
  }) {
    final tp = TextPainter(
      text: TextSpan(
        text: text,
        style: TextStyle(
          fontFamily: labelFontFamily,
          color: color,
          fontSize: fontSize,
          fontFeatures: const [ui.FontFeature.tabularFigures()],
        ),
      ),
      textAlign: align,
      textDirection: TextDirection.ltr,
      maxLines: 1,
    )..layout(minWidth: maxWidth, maxWidth: maxWidth);
    tp.paint(canvas, offset);
  }

  static String _fmtHm(DateTime dt) {
    final h = dt.hour.toString().padLeft(2, '0');
    final m = dt.minute.toString().padLeft(2, '0');
    return '$h:$m';
  }

  @override
  bool shouldRepaint(covariant _WorkoutTelemetryChartPainter oldDelegate) {
    if (oldDelegate.highlightLatestAsLive != highlightLatestAsLive ||
        oldDelegate.fallbackStartLocal != fallbackStartLocal ||
        oldDelegate.series.minBpm != series.minBpm ||
        oldDelegate.series.maxBpm != series.maxBpm ||
        oldDelegate.series.avgBpm != series.avgBpm ||
        oldDelegate.series.points.length != series.points.length) {
      return true;
    }
    for (int i = 0; i < series.points.length; i++) {
      final a = oldDelegate.series.points[i];
      final b = series.points[i];
      if (a.pulse != b.pulse || a.timestampUtc != b.timestampUtc) {
        return true;
      }
    }
    return false;
  }
}

class _YAxisBounds {
  final int minY;
  final int maxY;
  const _YAxisBounds({required this.minY, required this.maxY});
}
