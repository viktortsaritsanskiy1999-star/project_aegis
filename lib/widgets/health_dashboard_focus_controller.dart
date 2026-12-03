import 'package:flutter/material.dart';
import '../models/health_dashboard_models.dart';
import 'health_dashboard_scene.dart';

/// Reusable interaction state machine for Health Dashboard camera, organ glow,
/// and 4-phase Glass HUD choreography (Spec Section 5).
enum HealthDashboardFocusPhase {
  idle,
  focusing,
  focused,
  returning,
}

/// Unified controller orchestrating smooth `Matrix4Tween` camera focus/return,
/// procedural organ `glowIntensity`, fixed UI chrome fade transitions, and
/// symmetric Glass HUD opening/closing choreography.
///
/// Full 4-phase timing contract (`enableHudChoreography == true`, Spec Section 5):
/// - **Opening (`0..720 ms` forward):**
///   - `0..420 ms`: Camera `Matrix4Tween` (`Curves.easeInOutCubic`), organ glow `0.0 -> 1.0` (`Curves.easeOutCubic`).
///   - `0..180 ms`: Fixed overlay chrome (8 capsules, lines, top/bottom bars) fades `1.0 -> 0.0`.
///   - `360..480 ms`: Center horizontal glowing axis line stretches `0.0 -> 1.0`.
///   - `460..700 ms`: Glass HUD expands symmetrically (`heightFactor 0.0 -> 1.0`, `Curves.easeOutCubic`)
///     while organ glow smoothly dims **`1.0 -> 0.35`** (`Curves.easeInOut`).
///   - `560..720 ms`: HUD header & conclusion text fade in (`0.0 -> 1.0`).
/// - **Closing (`0..440 ms` strictly via `AnimationController.reverse()`):**
///   - `0..120 ms`: HUD content fades out (`1.0 -> 0.0`).
///   - `80..300 ms`: Glass HUD collapses symmetrically back to the horizontal line (`heightFactor 1.0 -> 0.0`, `Curves.easeInCubic`).
///   - `240..320 ms`: Horizontal axis line dissolves (`1.0 -> 0.0`).
///   - `40..440 ms`: Camera smoothly pulls back via `Matrix4Tween` (`Curves.easeInOutCubic`) to `Matrix4.identity()`.
///   - `40..400 ms`: Organ glow fades smoothly from **`0.35 -> 0.0`** (`Curves.easeInOut`).
///   - `260..440 ms`: Fixed overlay chrome restores (`0.0 -> 1.0`).
class HealthDashboardFocusController extends ChangeNotifier {
  HealthDashboardFocusController({
    required TickerProvider vsync,
    this.enableHudChoreography = true,
    Duration? focusDuration,
    Duration returnDuration = const Duration(milliseconds: 440),
  })  : _focusDurationMs = (focusDuration ??
                (enableHudChoreography
                    ? const Duration(milliseconds: 720)
                    : const Duration(milliseconds: 420)))
            .inMilliseconds
            .toDouble(),
        _returnDurationMs = returnDuration.inMilliseconds.toDouble(),
        _controller = AnimationController(
          vsync: vsync,
          duration: focusDuration ??
              (enableHudChoreography
                  ? const Duration(milliseconds: 720)
                  : const Duration(milliseconds: 420)),
          reverseDuration: returnDuration,
        ) {
    _controller.addListener(_handleTick);
    _controller.addStatusListener(_handleStatusChanged);
  }

  /// Peak organ glow intensity held behind the open Glass HUD sheet (Spec Section 5).
  static const double kHudDimmedGlowIntensity = 0.35;

  final bool enableHudChoreography;
  final double _focusDurationMs;
  final double _returnDurationMs;
  final AnimationController _controller;

  HealthDashboardFocusPhase _phase = HealthDashboardFocusPhase.idle;
  OrganSystemId? _selectedSystem;
  double _hudGlowMultiplier = 1.0;

  HealthDashboardFocusPhase get phase => _phase;
  OrganSystemId? get selectedSystem => _selectedSystem;

  bool get isIdle => _phase == HealthDashboardFocusPhase.idle;
  bool get isFocused => _phase == HealthDashboardFocusPhase.focused;
  bool get isTransitioning =>
      _phase == HealthDashboardFocusPhase.focusing ||
      _phase == HealthDashboardFocusPhase.returning;

  /// Raw animation progress `0.0..1.0` (0.0 = IDLE, 1.0 = FOCUSED).
  double get rawProgress => _controller.value;

  double get _forwardElapsedMs => _controller.value * _focusDurationMs;
  double get _reverseElapsedMs => (1.0 - _controller.value) * _returnDurationMs;

  /// Curved camera interpolation progress (`0.0..1.0`, `Curves.easeInOutCubic`).
  /// - Forward: completes at `420 ms` (held at `1.0` while HUD opens `420..720 ms`).
  /// - Reverse: smoothly returns over `40..440 ms` when HUD choreography is enabled.
  double get cameraProgress {
    if (_phase == HealthDashboardFocusPhase.idle) return 0.0;
    if (_phase == HealthDashboardFocusPhase.focused) return 1.0;

    if (!enableHudChoreography) {
      return Curves.easeInOutCubic.transform(_controller.value);
    }

    if (_phase == HealthDashboardFocusPhase.returning) {
      final double elapsed = _reverseElapsedMs;
      final double t = ((elapsed - 40.0) / 400.0).clamp(0.0, 1.0);
      return 1.0 - Curves.easeInOutCubic.transform(t);
    }

    final double t = (_forwardElapsedMs / 420.0).clamp(0.0, 1.0);
    return Curves.easeInOutCubic.transform(t);
  }

  /// External glow multiplier hook (defaults to `1.0`).
  double get hudGlowMultiplier => _hudGlowMultiplier;

  void setHudGlowMultiplier(double value) {
    final clamped = value.clamp(0.0, 1.0);
    if ((_hudGlowMultiplier - clamped).abs() > 0.0005) {
      _hudGlowMultiplier = clamped;
      notifyListeners();
    }
  }

  /// Synchronized procedural organ glow intensity (`0.0..1.0`).
  /// - Always `0.0` in IDLE.
  /// - Forward (`enableHudChoreography == true`):
  ///   - `0..420 ms`: climbs `0.0 -> 1.0` (`Curves.easeOutCubic`).
  ///   - `420..460 ms`: holds at peak `1.0`.
  ///   - `460..700 ms`: smoothly dims `1.0 -> 0.35` (`Curves.easeInOut`).
  /// - Focused (`enableHudChoreography == true`): holds at `0.35 * hudGlowMultiplier`.
  /// - Reverse: smoothly fades from `0.35 -> 0.0` over `40..400 ms`.
  double get glowIntensity {
    if (_selectedSystem == null || _phase == HealthDashboardFocusPhase.idle) {
      return 0.0;
    }

    if (!enableHudChoreography) {
      final double v = _controller.value;
      if (_phase == HealthDashboardFocusPhase.returning) {
        final double elapsedReturn = 1.0 - v;
        const double fadeStart = 40.0 / 440.0;
        const double fadeEnd = 400.0 / 440.0;
        final double t =
            ((elapsedReturn - fadeStart) / (fadeEnd - fadeStart)).clamp(0.0, 1.0);
        final double remaining = 1.0 - Curves.easeInOut.transform(t);
        return (remaining * _hudGlowMultiplier).clamp(0.0, 1.0);
      }
      final double eased = Curves.easeOutCubic.transform(v);
      return (eased * _hudGlowMultiplier).clamp(0.0, 1.0);
    }

    if (_phase == HealthDashboardFocusPhase.focused) {
      return (kHudDimmedGlowIntensity * _hudGlowMultiplier).clamp(0.0, 1.0);
    }

    if (_phase == HealthDashboardFocusPhase.returning) {
      final double elapsed = _reverseElapsedMs;
      final double t = ((elapsed - 40.0) / 360.0).clamp(0.0, 1.0);
      final double remaining =
          kHudDimmedGlowIntensity * (1.0 - Curves.easeInOut.transform(t));
      return (remaining * _hudGlowMultiplier).clamp(0.0, 1.0);
    }

    // Focusing forward (0..720 ms)
    final double elapsed = _forwardElapsedMs;
    if (elapsed <= 420.0) {
      final double rise = Curves.easeOutCubic.transform((elapsed / 420.0).clamp(0.0, 1.0));
      return (rise * _hudGlowMultiplier).clamp(0.0, 1.0);
    }
    if (elapsed < 460.0) {
      return (1.0 * _hudGlowMultiplier).clamp(0.0, 1.0);
    }
    final double dimT = ((elapsed - 460.0) / 240.0).clamp(0.0, 1.0);
    final double dimmed =
        1.0 - (1.0 - kHudDimmedGlowIntensity) * Curves.easeInOut.transform(dimT);
    return (dimmed * _hudGlowMultiplier).clamp(0.0, 1.0);
  }

  /// Fixed UI overlay opacity (8 capsules, leader lines, top & bottom bars).
  /// - Forward: fades `1.0 -> 0.0` over `0..180 ms`.
  /// - Reverse: restores `0.0 -> 1.0` over `260..440 ms`.
  double get overlayOpacity {
    if (_phase == HealthDashboardFocusPhase.idle) return 1.0;
    if (_phase == HealthDashboardFocusPhase.focused) return 0.0;

    if (_phase == HealthDashboardFocusPhase.returning) {
      final double elapsed = _reverseElapsedMs;
      final double t = ((elapsed - 260.0) / 180.0).clamp(0.0, 1.0);
      return Curves.easeOutCubic.transform(t);
    }

    final double elapsed = _forwardElapsedMs;
    final double t = (elapsed / 180.0).clamp(0.0, 1.0);
    return 1.0 - Curves.easeOutCubic.transform(t);
  }

  /// Horizontal luminous axis line width factor (`0.0..1.0`).
  /// - Forward: expands `0.0 -> 1.0` over `360..480 ms`.
  /// - Reverse: stays `1.0` while sheet collapses (`0..240 ms`), then shrinks `1.0 -> 0.0` (`240..320 ms`).
  double get hudAxisWidthFactor {
    if (!enableHudChoreography || _phase == HealthDashboardFocusPhase.idle) {
      return 0.0;
    }
    if (_phase == HealthDashboardFocusPhase.focused) return 1.0;

    if (_phase == HealthDashboardFocusPhase.returning) {
      final double elapsed = _reverseElapsedMs;
      if (elapsed <= 240.0) return 1.0;
      final double t = ((elapsed - 240.0) / 80.0).clamp(0.0, 1.0);
      return 1.0 - Curves.easeIn.transform(t);
    }

    final double elapsed = _forwardElapsedMs;
    final double t = ((elapsed - 360.0) / 120.0).clamp(0.0, 1.0);
    return Curves.easeOutCubic.transform(t);
  }

  /// Opacity of the horizontal axis line (visible during opening 360..520 ms
  /// and while the sheet finishes collapsing on return).
  double get hudAxisOpacity {
    if (!enableHudChoreography || _phase == HealthDashboardFocusPhase.idle) {
      return 0.0;
    }
    if (_phase == HealthDashboardFocusPhase.focused) {
      return 0.0;
    }
    if (_phase == HealthDashboardFocusPhase.returning) {
      final double elapsed = _reverseElapsedMs;
      if (elapsed < 220.0) return 0.0;
      if (elapsed < 260.0) {
        return ((elapsed - 220.0) / 40.0).clamp(0.0, 1.0);
      }
      final double fadeOut = ((elapsed - 260.0) / 70.0).clamp(0.0, 1.0);
      return 1.0 - Curves.easeIn.transform(fadeOut);
    }

    final double elapsed = _forwardElapsedMs;
    if (elapsed < 360.0) return 0.0;
    if (elapsed <= 480.0) return 1.0;
    final double fadeIntoEdges = ((elapsed - 480.0) / 80.0).clamp(0.0, 1.0);
    return 1.0 - Curves.easeOut.transform(fadeIntoEdges);
  }

  /// Symmetric Glass HUD height factor (`0.0..1.0`) for `ClipRect` + `Align(heightFactor)`.
  /// - Forward: expands `0.0 -> 1.0` over `460..700 ms` (`Curves.easeOutCubic`).
  /// - Reverse: collapses `1.0 -> 0.0` over `80..300 ms` (`Curves.easeInCubic`).
  double get hudSheetHeightFactor {
    if (!enableHudChoreography || _phase == HealthDashboardFocusPhase.idle) {
      return 0.0;
    }
    if (_phase == HealthDashboardFocusPhase.focused) return 1.0;

    if (_phase == HealthDashboardFocusPhase.returning) {
      final double elapsed = _reverseElapsedMs;
      final double t = ((elapsed - 80.0) / 220.0).clamp(0.0, 1.0);
      return 1.0 - Curves.easeInCubic.transform(t);
    }

    final double elapsed = _forwardElapsedMs;
    final double t = ((elapsed - 460.0) / 240.0).clamp(0.0, 1.0);
    return Curves.easeOutCubic.transform(t);
  }

  /// Opacity of the HUD header & scrollable conclusion text (`0.0..1.0`).
  /// - Forward: fades in `0.0 -> 1.0` over `560..720 ms`.
  /// - Reverse: fades out `1.0 -> 0.0` over `0..120 ms`.
  double get hudContentOpacity {
    if (!enableHudChoreography || _phase == HealthDashboardFocusPhase.idle) {
      return 0.0;
    }
    if (_phase == HealthDashboardFocusPhase.focused) return 1.0;

    if (_phase == HealthDashboardFocusPhase.returning) {
      final double elapsed = _reverseElapsedMs;
      final double t = (elapsed / 120.0).clamp(0.0, 1.0);
      return 1.0 - Curves.easeIn.transform(t);
    }

    final double elapsed = _forwardElapsedMs;
    final double t = ((elapsed - 560.0) / 160.0).clamp(0.0, 1.0);
    return Curves.easeOut.transform(t);
  }

  /// Whether any part of the HUD overlay (axis line or glass sheet) is visible.
  bool get isHudVisible =>
      enableHudChoreography &&
      _selectedSystem != null &&
      (hudSheetHeightFactor > 0.001 || hudAxisOpacity > 0.001);

  /// Initiates smooth camera focus, organ glow, and (when enabled) HUD choreography.
  /// Strictly ignored unless currently [HealthDashboardFocusPhase.idle].
  Future<void> focusSystem(OrganSystemId systemId) async {
    if (_phase != HealthDashboardFocusPhase.idle) {
      return;
    }
    _selectedSystem = systemId;
    _hudGlowMultiplier = 1.0;
    _phase = HealthDashboardFocusPhase.focusing;
    notifyListeners();

    try {
      await _controller.forward(from: 0.0).orCancel;
    } on TickerCanceled {
      // Controller disposed during animation
    }
  }

  /// Smoothly collapses HUD, returns camera to identity (`scale = 1.0`, `offset = (0,0)`),
  /// extinguishes organ glow (`0.35 -> 0.0`), and restores all fixed UI elements.
  /// Strictly uses `_controller.reverse()` (zero teleports or `jumpTo`).
  Future<void> returnToIdle() async {
    if (_phase != HealthDashboardFocusPhase.focused) {
      return;
    }
    _phase = HealthDashboardFocusPhase.returning;
    notifyListeners();

    try {
      await _controller.reverse().orCancel;
    } on TickerCanceled {
      // Controller disposed during animation
    }
  }

  /// Computes the target `Matrix4` that zooms `config.cameraFocusNormalized`
  /// to the center of [geometry.viewportSize] at `config.cameraZoomScale`,
  /// clamped safely so the focused anatomical area never exits the viewport.
  static Matrix4 computeTargetCameraMatrix({
    required OrganSystemConfig config,
    required HealthDashboardLayoutGeometry geometry,
  }) {
    final double scale = config.cameraZoomScale;
    final Offset focusScreen =
        geometry.normalizedToScreen(config.cameraFocusNormalized);
    final Size viewport = geometry.viewportSize;
    final Offset viewportCenter = Offset(
      viewport.width / 2.0,
      viewport.height / 2.0,
    );

    double tx = viewportCenter.dx - scale * focusScreen.dx;
    double ty = viewportCenter.dy - scale * focusScreen.dy;

    final double marginX = (viewport.width * 0.12).clamp(24.0, 80.0);
    final double marginY = (viewport.height * 0.12).clamp(32.0, 110.0);

    final double minTx = marginX - scale * focusScreen.dx;
    final double maxTx = (viewport.width - marginX) - scale * focusScreen.dx;
    if (minTx <= maxTx) {
      tx = tx.clamp(minTx, maxTx);
    }

    final double minTy = marginY - scale * focusScreen.dy;
    final double maxTy = (viewport.height - marginY) - scale * focusScreen.dy;
    if (minTy <= maxTy) {
      ty = ty.clamp(minTy, maxTy);
    }

    return Matrix4.identity()
      ..translateByDouble(tx, ty, 0.0, 1.0)
      ..scaleByDouble(scale, scale, 1.0, 1.0);
  }

  /// Computes the current interpolated `Matrix4` via `Matrix4Tween` for the
  /// active [geometry]. Always returns [Matrix4.identity] when idle.
  Matrix4 computeCameraMatrix(HealthDashboardLayoutGeometry geometry) {
    final OrganSystemId? system = _selectedSystem;
    if (system == null || _controller.value <= 0.0001) {
      return Matrix4.identity();
    }
    final OrganSystemConfig config = kOrganSystemConfigs.firstWhere(
      (c) => c.id == system,
    );
    final Matrix4 target = computeTargetCameraMatrix(
      config: config,
      geometry: geometry,
    );
    return Matrix4Tween(
      begin: Matrix4.identity(),
      end: target,
    ).transform(cameraProgress);
  }

  void _handleTick() {
    notifyListeners();
  }

  void _handleStatusChanged(AnimationStatus status) {
    if (status == AnimationStatus.completed &&
        _phase == HealthDashboardFocusPhase.focusing) {
      _phase = HealthDashboardFocusPhase.focused;
      notifyListeners();
    } else if (status == AnimationStatus.dismissed &&
        _phase == HealthDashboardFocusPhase.returning) {
      _phase = HealthDashboardFocusPhase.idle;
      _selectedSystem = null;
      _hudGlowMultiplier = 1.0;
      notifyListeners();
    }
  }

  @override
  void dispose() {
    _controller.removeListener(_handleTick);
    _controller.removeStatusListener(_handleStatusChanged);
    _controller.dispose();
    super.dispose();
  }
}
