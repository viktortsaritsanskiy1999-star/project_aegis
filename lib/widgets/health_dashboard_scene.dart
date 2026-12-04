import 'dart:async';
import 'dart:math' as math;
import 'dart:ui' as ui;
import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../models/health_dashboard_models.dart';
import '../services/time_service.dart';
import '../services/watch/watch_connection_state.dart';
import 'clinical_system_hud.dart';
import 'health_dashboard_focus_controller.dart';
import 'neo_floating_capsule.dart';
import 'organ_glow_painter.dart';

/// Geometry of a single callout leader line connecting a screen-space capsule
/// to its anatomical target point on `anatomy_base.png`.
@immutable
class LeaderLineGeometry {
  const LeaderLineGeometry({
    required this.systemId,
    required this.startPoint,
    required this.endPoint,
    this.elbowPoint,
  });

  final OrganSystemId systemId;

  /// Position of the 3px micro-dot adjacent to the capsule's inner edge.
  final Offset startPoint;

  /// Optional bend point used for angled leaders (e.g. IMMUNE & BLOOD).
  final Offset? elbowPoint;

  /// Position of the 5px glowing status dot on the anatomical silhouette.
  final Offset endPoint;

  List<Offset> get points => elbowPoint == null
      ? <Offset>[startPoint, endPoint]
      : <Offset>[startPoint, elbowPoint!, endPoint];
}

/// Deterministic layout geometry computed from the dashboard viewport size.
/// Keeps the anatomical silhouette (`AspectRatio(kAnatomyBaseAspectRatio)` with
/// `BoxFit.contain`), all 8 anatomical anchor points, all 8 capsules, and all
/// 8 leader lines mathematically locked together across all screen aspect ratios.
@immutable
class HealthDashboardLayoutGeometry {
  const HealthDashboardLayoutGeometry({
    required this.viewportSize,
    required this.sceneRect,
    required this.capsuleRects,
    required this.anchorPointsScreen,
    required this.leaderLines,
  });

  final Size viewportSize;

  /// Exact rectangle occupied by `anatomy_base.png` (`BoxFit.contain`) inside
  /// the viewport coordinate space.
  final Rect sceneRect;

  /// Screen-space bounding rectangles for all 8 fixed UI capsules.
  final Map<OrganSystemId, Rect> capsuleRects;

  /// Screen-space positions of all 8 anatomical dots on the silhouette.
  final Map<OrganSystemId, Offset> anchorPointsScreen;

  /// Screen-space leader line paths connecting capsules to anatomical anchors.
  final Map<OrganSystemId, LeaderLineGeometry> leaderLines;

  static const double topBarTopPadding = 12.0;
  static const double topBarHeight = 36.0;
  static const double bottomBarButtonSize = 54.0;
  static const double bottomBarLabelGap = 7.0;
  static const double bottomBarLabelHeight = 16.0;
  static const double bottomBarHeight =
      bottomBarButtonSize + bottomBarLabelGap + bottomBarLabelHeight;
  static const double bottomBarBottomPadding = 14.0;
  static const double capsuleHeight = 34.0;
  static const double capsuleHorizontalMargin = 14.0;
  static const double capsuleMicroDotGap = 6.0;

  /// Maps a normalized `(0.0..1.0)` point in `anatomy_base.png` coordinates
  /// into dashboard viewport coordinates.
  Offset normalizedToScreen(Offset normalized) {
    return Offset(
      sceneRect.left + normalized.dx * sceneRect.width,
      sceneRect.top + normalized.dy * sceneRect.height,
    );
  }

  /// Computes exact `BoxFit.contain` rectangle for [aspectRatio] inside [bounds].
  /// [verticalAlignmentFraction] defaults to `0.38` on tall portrait screens so
  /// the silhouette sits with balanced framing between top bar and bottom bar.
  static Rect computeContainedRect(
    Rect bounds,
    double aspectRatio, {
    double verticalAlignmentFraction = 0.38,
  }) {
    if (bounds.width <= 0 || bounds.height <= 0) {
      return Rect.zero;
    }
    final double boundsAspect = bounds.width / bounds.height;
    if (boundsAspect > aspectRatio) {
      final double height = bounds.height;
      final double width = height * aspectRatio;
      return Rect.fromLTWH(
        bounds.left + (bounds.width - width) / 2.0,
        bounds.top,
        width,
        height,
      );
    } else {
      final double width = bounds.width;
      final double height = width / aspectRatio;
      return Rect.fromLTWH(
        bounds.left,
        bounds.top + (bounds.height - height) * verticalAlignmentFraction,
        width,
        height,
      );
    }
  }

  /// Computes complete static dashboard geometry for [viewportSize].
  factory HealthDashboardLayoutGeometry.compute({
    required Size viewportSize,
    required TextDirection textDirection,
    TextScaler textScaler = TextScaler.noScaling,
    TextStyle? baseLabelStyle,
  }) {
    final double topBarBottom = topBarTopPadding + topBarHeight;
    final double bottomBarTop =
        viewportSize.height - bottomBarBottomPadding - bottomBarHeight;

    // `anatomy_base.png` contains ~13.2% dark headroom above the skull and
    // ~7.0% dark space below the feet; allowing those pure-dark margins to
    // tuck slightly behind top/bottom bars frames the silhouette identically
    // to the design reference while preserving 100% BoxFit.contain proportions.
    final double stageTop = topBarTopPadding + 4.0;
    final double stageBottom = math.max(
      stageTop + 120.0,
      bottomBarTop + 18.0,
    );
    final Rect stageBounds = Rect.fromLTRB(
      0.0,
      stageTop,
      viewportSize.width,
      stageBottom,
    );
    final Rect sceneRect = computeContainedRect(
      stageBounds,
      kAnatomyBaseAspectRatio,
    );

    final Map<OrganSystemId, Offset> anchorPointsScreen =
        <OrganSystemId, Offset>{};
    for (final config in kOrganSystemConfigs) {
      anchorPointsScreen[config.id] = Offset(
        sceneRect.left + config.anchorNormalized.dx * sceneRect.width,
        sceneRect.top + config.anchorNormalized.dy * sceneRect.height,
      );
    }

    final double minCenterY = topBarBottom + 10.0 + capsuleHeight / 2.0;
    final double maxCenterY = math.max(
      minCenterY,
      bottomBarTop - 10.0 - capsuleHeight / 2.0,
    );
    const double minCenterSpacing = capsuleHeight + 6.0;

    final leftConfigs = kOrganSystemConfigs
        .where((c) => c.side == OrganCapsuleSide.left)
        .toList(growable: false);
    final rightConfigs = kOrganSystemConfigs
        .where((c) => c.side == OrganCapsuleSide.right)
        .toList(growable: false);

    final Map<OrganSystemId, double> resolvedCenterY = <OrganSystemId, double>{
      ..._resolveColumnCenterYs(
        configs: leftConfigs,
        sceneRect: sceneRect,
        minCenterY: minCenterY,
        maxCenterY: maxCenterY,
        minSpacing: minCenterSpacing,
      ),
      ..._resolveColumnCenterYs(
        configs: rightConfigs,
        sceneRect: sceneRect,
        minCenterY: minCenterY,
        maxCenterY: maxCenterY,
        minSpacing: minCenterSpacing,
      ),
    };

    final Map<OrganSystemId, Rect> capsuleRects = <OrganSystemId, Rect>{};
    final Map<OrganSystemId, LeaderLineGeometry> leaderLines =
        <OrganSystemId, LeaderLineGeometry>{};

    final TextStyle labelMeasureStyle = (baseLabelStyle ?? const TextStyle())
        .copyWith(
      fontSize: 11.0,
      fontWeight: FontWeight.w500,
      letterSpacing: 0.6,
      height: 1.0,
    );

    for (final config in kOrganSystemConfigs) {
      final Offset anchor = anchorPointsScreen[config.id]!;
      final double centerY = resolvedCenterY[config.id]!;

      final TextPainter tp = TextPainter(
        text: TextSpan(text: config.label, style: labelMeasureStyle),
        maxLines: 1,
        textDirection: textDirection,
        textScaler: textScaler,
      )..layout();

      // 11px horizontal padding each side + 7px status dot + 7px dot gap + 2px border + 2px safety
      final double naturalWidth = tp.width + 22.0 + 7.0 + 7.0 + 4.0;
      final double globalMaxWidth = (viewportSize.width * 0.345).clamp(80.0, 152.0);

      // Keep at least 26px horizontal clearance between capsule inner edge and
      // anatomical target dot so leader lines remain clearly legible and never collide.
      final double sideClearanceCap = config.side == OrganCapsuleSide.left
          ? (anchor.dx - capsuleHorizontalMargin - 26.0)
          : (viewportSize.width - capsuleHorizontalMargin - anchor.dx - 26.0);
      final double effectiveMaxWidth = math.min(
        globalMaxWidth,
        math.max(76.0, sideClearanceCap),
      );
      final double capsuleWidth = naturalWidth.clamp(72.0, effectiveMaxWidth);

      final double left = config.side == OrganCapsuleSide.left
          ? capsuleHorizontalMargin
          : viewportSize.width - capsuleHorizontalMargin - capsuleWidth;
      final Rect rect = Rect.fromLTWH(
        left,
        centerY - capsuleHeight / 2.0,
        capsuleWidth,
        capsuleHeight,
      );
      capsuleRects[config.id] = rect;

      final Offset startPoint = config.side == OrganCapsuleSide.left
          ? Offset(rect.right + capsuleMicroDotGap, rect.center.dy)
          : Offset(rect.left - capsuleMicroDotGap, rect.center.dy);

      Offset? elbowPoint;
      if (config.usesAngledLeader) {
        // Short horizontal stem matching reference IMMUNE & BLOOD angled callout,
        // passing cleanly in the gap between the left hand and thigh.
        final double stemDx = config.side == OrganCapsuleSide.left ? 10.0 : -10.0;
        elbowPoint = Offset(startPoint.dx + stemDx, startPoint.dy);
      } else if ((startPoint.dy - anchor.dy).abs() > 1.0) {
        // Fallback elbow only if an unusually short viewport nudged a capsule vertically.
        final double stemDx = config.side == OrganCapsuleSide.left ? 12.0 : -12.0;
        elbowPoint = Offset(startPoint.dx + stemDx, startPoint.dy);
      }

      leaderLines[config.id] = LeaderLineGeometry(
        systemId: config.id,
        startPoint: startPoint,
        elbowPoint: elbowPoint,
        endPoint: anchor,
      );
    }

    return HealthDashboardLayoutGeometry(
      viewportSize: viewportSize,
      sceneRect: sceneRect,
      capsuleRects: capsuleRects,
      anchorPointsScreen: anchorPointsScreen,
      leaderLines: leaderLines,
    );
  }

  static Map<OrganSystemId, double> _resolveColumnCenterYs({
    required List<OrganSystemConfig> configs,
    required Rect sceneRect,
    required double minCenterY,
    required double maxCenterY,
    required double minSpacing,
  }) {
    final List<double> ys = configs
        .map(
          (c) => (sceneRect.top + c.capsuleYNormalized * sceneRect.height)
              .clamp(minCenterY, maxCenterY),
        )
        .toList();

    // Forward pass: enforce minimum spacing top -> bottom
    for (int i = 1; i < ys.length; i++) {
      if (ys[i] < ys[i - 1] + minSpacing) {
        ys[i] = ys[i - 1] + minSpacing;
      }
    }

    // Backward pass: clamp bottom and push upward if needed
    if (ys.isNotEmpty && ys.last > maxCenterY) {
      ys[ys.length - 1] = maxCenterY;
      for (int i = ys.length - 2; i >= 0; i--) {
        if (ys[i] > ys[i + 1] - minSpacing) {
          ys[i] = math.max(minCenterY, ys[i + 1] - minSpacing);
        }
      }
    }

    return <OrganSystemId, double>{
      for (int i = 0; i < configs.length; i++) configs[i].id: ys[i],
    };
  }
}

/// Interactive Health Dashboard UI (C4-G.1 static layout + C4-G.2 camera & procedural organ glow).
///
/// Architectural separation (ready for C4-G.3 HUD sheet):
/// - Layer 1 ([AnatomicalSceneStage]): Transformable anatomical scene containing
///   `anatomy_base.png` (`BoxFit.contain`) inside `AspectRatio(kAnatomyBaseAspectRatio)`
///   and the non-RepaintBoundary `OrganGlowPainter` slot. Wrapped in a dedicated
///   `Transform(transform: cameraTransform)` so `Matrix4Tween` camera zooms
///   only transform the anatomical scene.
/// - Layer 2 (`health_dashboard_fixed_overlay`): Fixed screen-space leader lines,
///   8 organ capsules, top bar, and bottom navigation bar. Never scaled by
///   [cameraTransform].
class HealthDashboardView extends StatefulWidget {
  const HealthDashboardView({
    super.key,
    required this.systemStatuses,
    this.systemData,
    this.focusController,
    this.enableInteractiveFocus = true,
    this.enableTapToReturn = true,
    this.cameraTransform,
    this.organGlowPainter,
    this.overlayOpacity,
    this.hasUnreadAthenaMessage = false,
    this.wellnessUnreadCount = 0,
    this.watchConnectionState = const WatchConnectionState.disconnected(),
    this.onSmartWatchTap,
    this.onTimeTap,
    this.onUploadsTap,
    this.onCuratorChatTap,
    this.onSummaryTap,
    this.onSystemTap,
    this.showNeoFloatingCapsule = false,
    this.hideNeoFloatingCapsuleForFlight = false,
    this.onNeoFloatingCapsuleTap,
    this.neoFloatingCapsuleKey,
    this.showSummaryNeoDockedDot = false,
    this.summaryIconAnchorKey,
    this.summaryLandingPulse,
    this.revealElapsedMs,
    this.lockInteractions = false,
  });

  final Map<OrganSystemId, SystemStatus> systemStatuses;

  /// Optional cycle-scoped organ data (Chief status + Neon clinical conclusion)
  /// displayed inside [ClinicalSystemHud]. When omitted, falls back cleanly to
  /// [systemStatuses] with no conclusion text (`kNoDataConclusionPlaceholder`).
  final Map<OrganSystemId, OrganSystemDashboardData>? systemData;

  /// Optional external controller for camera zoom & organ glow (prepared for C4-G.3 HUD).
  /// When omitted, [HealthDashboardView] owns and disposes an internal controller.
  final HealthDashboardFocusController? focusController;

  /// Enables interactive camera zoom & procedural glow when tapping any of the 8 capsules.
  final bool enableInteractiveFocus;

  /// Temporary C4-G.2 return trigger: tapping anywhere while focused smoothly returns
  /// the camera to idle (C4-G.3 will coordinate this with HUD dismissal).
  final bool enableTapToReturn;

  /// Optional explicit camera matrix override (e.g. for static/golden tests).
  final Matrix4? cameraTransform;

  /// Optional explicit procedural organ glow painter override.
  final CustomPainter? organGlowPainter;

  /// Optional explicit overlay opacity override (`0.0..1.0`).
  final double? overlayOpacity;

  final bool hasUnreadAthenaMessage;
  final int wellnessUnreadCount;
  final WatchConnectionState watchConnectionState;
  final VoidCallback? onSmartWatchTap;
  final VoidCallback? onTimeTap;
  final VoidCallback? onUploadsTap;
  final VoidCallback? onCuratorChatTap;
  final VoidCallback? onSummaryTap;
  final ValueChanged<OrganSystemId>? onSystemTap;

  /// True strictly when `NeoCycleUiState == floating` (verified published doctor
  /// document in active source cycle, not yet docked into Summary).
  final bool showNeoFloatingCapsule;

  /// True while the `Move to Summary` overlay clone is airborne (hides the real
  /// capsule cleanly without losing layout).
  final bool hideNeoFloatingCapsuleForFlight;

  /// Opens the shared `NeoCycleConfirmationHud(showMoveToSummary: true)`.
  final VoidCallback? onNeoFloatingCapsuleTap;

  /// Screen-space geometry key for the visual 36px floating capsule.
  final GlobalKey? neoFloatingCapsuleKey;

  /// True strictly when `NeoCycleUiState == dockedInSummary` (renders the 8x8px
  /// cyan dot in the top-right corner of the Summary icon).
  final bool showSummaryNeoDockedDot;

  /// Screen-space geometry key for the bottom-right Summary DNA circular button.
  final GlobalKey? summaryIconAnchorKey;

  /// Optional 160ms pulse animation (`0.0 -> 1.0`, peaking at 0.5 for scale 1.12
  /// + brief cyan flash) triggered when the `Move to Summary` droplet lands.
  final Animation<double>? summaryLandingPulse;

  /// Optional C4-G.4 first-reveal timeline position in milliseconds (`0..1600`).
  /// When `null` or `>= 1600`, renders the standard settled G.1–G.3 Dashboard
  /// identically with zero reveal overhead.
  final double? revealElapsedMs;

  /// Locks all Dashboard interactions (and Back pop) during first-time reveal
  /// and the mandatory 1500 ms pre-Athena pause.
  final bool lockInteractions;

  @override
  State<HealthDashboardView> createState() => _HealthDashboardViewState();
}

class _HealthDashboardViewState extends State<HealthDashboardView>
    with SingleTickerProviderStateMixin {
  Timer? _clockTimer;
  DateTime _lastClockTick = DateTime.now();
  HealthDashboardFocusController? _ownedFocusController;

  HealthDashboardFocusController get _focusController =>
      widget.focusController ?? _ownedFocusController!;

  @override
  void initState() {
    super.initState();
    if (widget.focusController == null) {
      _ownedFocusController = HealthDashboardFocusController(vsync: this);
    }
    _clockTimer = Timer.periodic(const Duration(seconds: 15), (_) {
      final now = DateTime.now();
      if (mounted &&
          (now.minute != _lastClockTick.minute ||
              now.hour != _lastClockTick.hour)) {
        setState(() {
          _lastClockTick = now;
        });
      }
    });
  }

  @override
  void didUpdateWidget(covariant HealthDashboardView oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.focusController != widget.focusController) {
      if (widget.focusController == null && _ownedFocusController == null) {
        _ownedFocusController = HealthDashboardFocusController(vsync: this);
      } else if (widget.focusController != null &&
          _ownedFocusController != null) {
        _ownedFocusController!.dispose();
        _ownedFocusController = null;
      }
    }
  }

  @override
  void dispose() {
    _clockTimer?.cancel();
    _ownedFocusController?.dispose();
    super.dispose();
  }

  void _handleCapsuleTap(OrganSystemId systemId) {
    if (widget.enableInteractiveFocus) {
      if (!_focusController.isIdle) {
        return;
      }
      unawaited(_focusController.focusSystem(systemId));
    }
    widget.onSystemTap?.call(systemId);
  }

  void _handleDismissFocusTap() {
    if (!widget.enableTapToReturn || !_focusController.isFocused) {
      return;
    }
    unawaited(_focusController.returnToIdle());
  }

  OrganSystemDashboardData _resolveSystemData(OrganSystemId systemId) {
    final OrganSystemDashboardData? explicit = widget.systemData?[systemId];
    if (explicit != null) {
      return explicit;
    }
    return OrganSystemDashboardData(
      systemId: systemId,
      status: widget.systemStatuses[systemId] ?? SystemStatus.noData,
    );
  }

  String _formatClock(BuildContext context) {
    DateTime current = DateTime.now();
    try {
      final timeService = Provider.of<TimeService>(context, listen: true);
      current = timeService.now;
    } catch (_) {
      // Standalone widget tests may omit TimeService; fallback to local system clock.
    }
    final hh = current.hour.toString().padLeft(2, '0');
    final mm = current.minute.toString().padLeft(2, '0');
    return '$hh:$mm';
  }

  @override
  Widget build(BuildContext context) {
    final String formattedTime = _formatClock(context);
    final TextDirection textDirection = Directionality.of(context);
    final TextScaler textScaler = MediaQuery.textScalerOf(context);
    final TextStyle baseLabelStyle = DefaultTextStyle.of(context).style;

    return ListenableBuilder(
      listenable: _focusController,
      builder: (BuildContext context, _) {
        final bool isIdle = _focusController.isIdle;
        final bool isFocused = _focusController.isFocused;
        final double? revealMs = widget.revealElapsedMs;
        final bool isRevealing = revealMs != null && revealMs < 1600.0;
        final bool isInputLocked = widget.lockInteractions || isRevealing;

        // C4-G.4 Reveal phase calculations (all default to 1.0 when settled)
        final double anatomyRevealT = isRevealing
            ? Curves.easeOutCubic.transform(
                ((revealMs - 300.0) / 650.0).clamp(0.0, 1.0),
              )
            : 1.0;
        final double anatomyRevealScale =
            isRevealing ? (0.96 + 0.04 * anatomyRevealT) : 1.0;

        final List<double>? lineRevealList = isRevealing
            ? List<double>.generate(kOrganSystemConfigs.length, (int i) {
                final double start = 850.0 + i * 32.0;
                return Curves.easeOutCubic.transform(
                  ((revealMs - start) / 250.0).clamp(0.0, 1.0),
                );
              })
            : null;

        final List<double>? capsuleRevealList = isRevealing
            ? List<double>.generate(kOrganSystemConfigs.length, (int i) {
                final double start = 930.0 + i * 45.0;
                return Curves.easeOutCubic.transform(
                  ((revealMs - start) / 220.0).clamp(0.0, 1.0),
                );
              })
            : null;

        final List<double>? dotRevealList = isRevealing
            ? List<double>.generate(kOrganSystemConfigs.length, (int i) {
                final double start = 1020.0 + i * 45.0;
                return Curves.easeOutCubic.transform(
                  ((revealMs - start) / 200.0).clamp(0.0, 1.0),
                );
              })
            : null;

        final double barsRevealT = isRevealing
            ? Curves.easeOutCubic.transform(
                ((revealMs - 1250.0) / 300.0).clamp(0.0, 1.0),
              )
            : 1.0;

        return PopScope(
          canPop: isIdle && !isInputLocked,
          onPopInvokedWithResult: (bool didPop, Object? _) {
            if (!didPop && !isInputLocked && _focusController.isFocused) {
              unawaited(_focusController.returnToIdle());
            }
          },
          child: ColoredBox(
            color: HealthDashboardPalette.bgPrimary,
            child: Stack(
              fit: StackFit.expand,
              children: <Widget>[
                SafeArea(
                  child: LayoutBuilder(
                    builder:
                        (BuildContext context, BoxConstraints constraints) {
                      final Size viewportSize = Size(
                        constraints.maxWidth,
                        constraints.maxHeight,
                      );
                      final HealthDashboardLayoutGeometry geometry =
                          HealthDashboardLayoutGeometry.compute(
                        viewportSize: viewportSize,
                        textDirection: textDirection,
                        textScaler: textScaler,
                        baseLabelStyle: baseLabelStyle,
                      );

                      final Matrix4 effectiveCameraMatrix =
                          widget.cameraTransform ??
                              _focusController.computeCameraMatrix(geometry);

                      final double effectiveOverlayOpacity =
                          (widget.overlayOpacity ??
                                  _focusController.overlayOpacity)
                              .clamp(0.0, 1.0);

                      final CustomPainter? effectiveGlowPainter =
                          widget.organGlowPainter ??
                              (_focusController.selectedSystem != null &&
                                      _focusController.glowIntensity > 0.001
                                  ? OrganGlowPainter(
                                      activeSystem:
                                          _focusController.selectedSystem,
                                      glowIntensity:
                                          _focusController.glowIntensity,
                                    )
                                  : null);

                      // Anatomical silhouette is strictly non-clickable: it NEVER
                      // intercepts taps or opens legacy sheets. Organ system capsules
                      // remain independently interactive in Layer 2.
                      Widget anatomyStage = AnatomicalSceneStage(
                        organGlowPainter: effectiveGlowPainter,
                      );

                      if (isRevealing) {
                        final double scanFrontY =
                            (1.0 - anatomyRevealT).clamp(0.0, 1.0);
                        final double scanLineOpacity =
                            anatomyRevealT <= 0.005 || anatomyRevealT >= 0.995
                                ? 0.0
                                : (anatomyRevealT < 0.08
                                    ? (anatomyRevealT / 0.08)
                                    : (anatomyRevealT > 0.88
                                        ? ((1.0 - anatomyRevealT) / 0.12)
                                        : 1.0));
                        anatomyStage = Transform.scale(
                          key: const Key('dashboard_reveal_anatomy_scale'),
                          scale: anatomyRevealScale,
                          alignment: Alignment.center,
                          child: Stack(
                            fit: StackFit.expand,
                            children: <Widget>[
                              ShaderMask(
                                key: const Key('dashboard_reveal_anatomy_mask'),
                                blendMode: BlendMode.dstIn,
                                shaderCallback: (Rect bounds) {
                                  if (anatomyRevealT <= 0.001) {
                                    return const LinearGradient(
                                      colors: <Color>[
                                        Colors.transparent,
                                        Colors.transparent,
                                      ],
                                    ).createShader(bounds);
                                  }
                                  final double edgeStart =
                                      (scanFrontY - 0.04).clamp(0.0, 1.0);
                                  final double edgeEnd =
                                      (scanFrontY + 0.05).clamp(0.0, 1.0);
                                  return LinearGradient(
                                    begin: Alignment.topCenter,
                                    end: Alignment.bottomCenter,
                                    colors: const <Color>[
                                      Colors.transparent,
                                      Colors.transparent,
                                      Colors.white,
                                      Colors.white,
                                    ],
                                    stops: <double>[
                                      0.0,
                                      edgeStart,
                                      edgeEnd,
                                      1.0,
                                    ],
                                  ).createShader(bounds);
                                },
                                child: anatomyStage,
                              ),
                              if (scanLineOpacity > 0.01)
                                Positioned(
                                  left: 0.0,
                                  right: 0.0,
                                  top: (geometry.sceneRect.height * scanFrontY -
                                          1.0)
                                      .clamp(
                                    0.0,
                                    math.max(
                                      0.0,
                                      geometry.sceneRect.height - 2.0,
                                    ),
                                  ),
                                  child: IgnorePointer(
                                    child: Opacity(
                                      opacity: scanLineOpacity.clamp(0.0, 1.0),
                                      child: Container(
                                        key: const Key(
                                          'dashboard_reveal_scan_line',
                                        ),
                                        height: 2.0,
                                        decoration: BoxDecoration(
                                          gradient: LinearGradient(
                                            colors: <Color>[
                                              HealthDashboardPalette.accentCyan
                                                  .withValues(alpha: 0.0),
                                              HealthDashboardPalette.accentCyan
                                                  .withValues(alpha: 0.92),
                                              const Color(0xFFE6FCFF),
                                              HealthDashboardPalette.accentCyan
                                                  .withValues(alpha: 0.92),
                                              HealthDashboardPalette.accentCyan
                                                  .withValues(alpha: 0.0),
                                            ],
                                            stops: const <double>[
                                              0.0,
                                              0.22,
                                              0.5,
                                              0.78,
                                              1.0,
                                            ],
                                          ),
                                          boxShadow: <BoxShadow>[
                                            BoxShadow(
                                              color: HealthDashboardPalette
                                                  .accentCyan
                                                  .withValues(alpha: 0.72),
                                              blurRadius: 12.0,
                                              spreadRadius: 1.5,
                                            ),
                                          ],
                                        ),
                                      ),
                                    ),
                                  ),
                                ),
                            ],
                          ),
                        );
                      }

                      return Stack(
                        key: const Key('health_dashboard_root_stack'),
                        clipBehavior: Clip.none,
                        children: <Widget>[
                          // =====================================================
                          // LAYER 1: TRANSFORMABLE ANATOMICAL SCENE
                          // Isolated from fixed capsules & navigation bars so
                          // Matrix4Tween camera zooms NEVER scale UI chrome.
                          // =====================================================
                          Positioned.fill(
                            child: Transform(
                              key: const Key(
                                'health_dashboard_camera_transform',
                              ),
                              transform: effectiveCameraMatrix,
                              alignment: Alignment.topLeft,
                              child: Stack(
                                clipBehavior: Clip.none,
                                children: <Widget>[
                                  Positioned.fromRect(
                                    rect: geometry.sceneRect,
                                    child: anatomyStage,
                                  ),
                                ],
                              ),
                            ),
                          ),

                          // =====================================================
                          // LAYER 2: FIXED SCREEN-SPACE UI OVERLAY
                          // Leader lines, anatomical anchor dots, 8 organ capsules,
                          // top status bar, and bottom navigation bar.
                          // =====================================================
                          Positioned.fill(
                            child: IgnorePointer(
                              ignoring: !isIdle ||
                                  isInputLocked ||
                                  effectiveOverlayOpacity <= 0.01,
                              child: Opacity(
                                opacity: effectiveOverlayOpacity,
                                child: Stack(
                                  key: const Key(
                                    'health_dashboard_fixed_overlay',
                                  ),
                                  clipBehavior: Clip.none,
                                  children: <Widget>[
                                    // Leader lines & glowing anchor dots locked to sceneRect
                                    Positioned.fill(
                                      child: IgnorePointer(
                                        child: CustomPaint(
                                          key: const Key(
                                            'health_dashboard_leader_lines_paint',
                                          ),
                                          painter: OrganLeaderLinesPainter(
                                            geometry: geometry,
                                            systemStatuses:
                                                widget.systemStatuses,
                                            lineRevealProgressByIndex:
                                                lineRevealList,
                                            dotRevealProgressByIndex:
                                                dotRevealList,
                                          ),
                                        ),
                                      ),
                                    ),

                                    // 8 System Capsules (4 left, 4 right)
                                    for (int i = 0;
                                        i < kOrganSystemConfigs.length;
                                        i++)
                                      Builder(
                                        builder: (BuildContext context) {
                                          final OrganSystemConfig config =
                                              kOrganSystemConfigs[i];
                                          final double capOpacity =
                                              capsuleRevealList != null
                                                  ? capsuleRevealList[i]
                                                  : 1.0;
                                          final double dotGlow =
                                              dotRevealList != null
                                                  ? dotRevealList[i]
                                                  : 1.0;
                                          final double slideDx =
                                              capsuleRevealList != null
                                                  ? ((config.side ==
                                                              OrganCapsuleSide
                                                                  .left
                                                          ? 6.0
                                                          : -6.0) *
                                                      (1.0 - capOpacity))
                                                  : 0.0;
                                          Widget capsuleWidget =
                                              OrganSystemCapsule(
                                            key: Key(
                                              'dashboard_capsule_${config.id.canonicalId}',
                                            ),
                                            config: config,
                                            status: widget.systemStatuses[
                                                    config.id] ??
                                                SystemStatus.noData,
                                            statusDotGlowFactor: dotGlow,
                                            onTap: (!isInputLocked &&
                                                    (widget.enableInteractiveFocus ||
                                                        widget.onSystemTap !=
                                                            null))
                                                ? () => _handleCapsuleTap(
                                                      config.id,
                                                    )
                                                : null,
                                          );
                                          if (isRevealing) {
                                            capsuleWidget = Transform.translate(
                                              offset: Offset(slideDx, 0.0),
                                              child: Opacity(
                                                opacity: capOpacity,
                                                child: capsuleWidget,
                                              ),
                                            );
                                          }
                                          return Positioned.fromRect(
                                            rect: geometry
                                                .capsuleRects[config.id]!,
                                            child: capsuleWidget,
                                          );
                                        },
                                      ),

                                    // Top Bar: SMART WATCH • ACTIVE (left) + HH:mm (right)
                                    Positioned(
                                      top: HealthDashboardLayoutGeometry
                                          .topBarTopPadding,
                                      left: 16.0,
                                      right: 16.0,
                                      child: Opacity(
                                        opacity: barsRevealT,
                                        child: HealthDashboardTopBar(
                                          formattedTime: formattedTime,
                                          wellnessUnreadCount:
                                              widget.wellnessUnreadCount,
                                          watchConnectionState:
                                              widget.watchConnectionState,
                                          onSmartWatchTap:
                                              widget.onSmartWatchTap,
                                          onTimeTap: widget.onTimeTap,
                                        ),
                                      ),
                                    ),

                                    // Floating NEO Capsule (`New clinical cycle ready`) strictly
                                    // centered in the free corridor 13px above ATHENA (below feet).
                                    if (widget.showNeoFloatingCapsule &&
                                        widget.onNeoFloatingCapsuleTap != null)
                                      Positioned(
                                        left: 16.0,
                                        right: 16.0,
                                        bottom: HealthDashboardLayoutGeometry
                                                .bottomBarBottomPadding +
                                            HealthDashboardLayoutGeometry
                                                .bottomBarHeight +
                                            9.0, // +4px touch inset = exact 13px visual gap above ATHENA
                                        child: Opacity(
                                          opacity: barsRevealT,
                                          child: Center(
                                            child: ConstrainedBox(
                                              constraints: BoxConstraints(
                                                maxWidth: math.max(
                                                  120.0,
                                                  viewportSize.width - 32.0,
                                                ),
                                              ),
                                              child: NeoFloatingCapsule(
                                                capsuleAnchorKey: widget
                                                    .neoFloatingCapsuleKey,
                                                hiddenForFlight: widget
                                                    .hideNeoFloatingCapsuleForFlight,
                                                onTap: widget
                                                    .onNeoFloatingCapsuleTap!,
                                              ),
                                            ),
                                          ),
                                        ),
                                      ),

                                    // Bottom Navigation Bar: Uploads | ATHENA | Summary
                                    Positioned(
                                      left: 20.0,
                                      right: 20.0,
                                      bottom: HealthDashboardLayoutGeometry
                                          .bottomBarBottomPadding,
                                      child: Opacity(
                                        opacity: barsRevealT,
                                        child: HealthDashboardBottomBar(
                                          hasUnreadAthenaMessage:
                                              widget.hasUnreadAthenaMessage,
                                          showSummaryNeoDockedDot:
                                              widget.showSummaryNeoDockedDot,
                                          summaryIconAnchorKey:
                                              widget.summaryIconAnchorKey,
                                          summaryLandingPulse:
                                              widget.summaryLandingPulse,
                                          onUploadsTap: widget.onUploadsTap,
                                          onCuratorChatTap:
                                              widget.onCuratorChatTap,
                                          onSummaryTap: widget.onSummaryTap,
                                        ),
                                      ),
                                    ),
                                  ],
                                ),
                              ),
                            ),
                          ),

                          // =====================================================
                          // LAYER 3: TRANSLUCENT GLASS CLINICAL HUD (C4-G.3)
                          // Opens symmetrically over the focused 35%-glowing organ
                          // without altering camera mechanics or G.1 geometry.
                          // =====================================================
                          if (_focusController.isHudVisible)
                            Positioned.fill(
                              child: ClinicalSystemHud(
                                data: _resolveSystemData(
                                  _focusController.selectedSystem!,
                                ),
                                viewportSize: viewportSize,
                                axisWidthFactor:
                                    _focusController.hudAxisWidthFactor,
                                axisOpacity: _focusController.hudAxisOpacity,
                                sheetHeightFactor:
                                    _focusController.hudSheetHeightFactor,
                                contentOpacity:
                                    _focusController.hudContentOpacity,
                                isInteractive: isFocused && !isInputLocked,
                                onClose: _handleDismissFocusTap,
                              ),
                            )
                          else if (isFocused &&
                              widget.enableTapToReturn &&
                              !_focusController.enableHudChoreography)
                            Positioned.fill(
                              child: GestureDetector(
                                key: const Key(
                                  'health_dashboard_focus_dismiss_surface',
                                ),
                                behavior: HitTestBehavior.opaque,
                                onTap: _handleDismissFocusTap,
                              ),
                            ),

                          // Block accidental taps during focusing/returning animations
                          if (_focusController.isTransitioning)
                            const Positioned.fill(
                              child: AbsorbPointer(
                                key: Key(
                                  'health_dashboard_transition_input_guard',
                                ),
                                absorbing: true,
                              ),
                            ),

                          // Block accidental taps during first reveal & mandatory 1500 ms pre-Athena pause
                          if (isInputLocked)
                            const Positioned.fill(
                              child: AbsorbPointer(
                                key: Key(
                                  'health_dashboard_reveal_input_guard',
                                ),
                                absorbing: true,
                              ),
                            ),
                        ],
                      );
                    },
                  ),
                ),
              ],
            ),
          ),
        );
      },
    );
  }
}

/// Transformable anatomical stage holding the single `anatomy_base.png` asset
/// and the future procedural `OrganGlowPainter` slot in a shared normalized
/// `(0.0..1.0)` coordinate system without an isolating `RepaintBoundary`
/// between Layer 1 (base) and Layer 2 (glow).
class AnatomicalSceneStage extends StatelessWidget {
  const AnatomicalSceneStage({
    super.key,
    this.organGlowPainter,
  });

  final CustomPainter? organGlowPainter;

  @override
  Widget build(BuildContext context) {
    return IgnorePointer(
      key: const Key('health_dashboard_anatomy_stage'),
      ignoring: true,
      child: AspectRatio(
        aspectRatio: kAnatomyBaseAspectRatio,
        child: Stack(
          fit: StackFit.expand,
          children: <Widget>[
            // Sub-layer 1: Single anatomical base asset (no organ_overlay PNGs)
            Image.asset(
              kAnatomyBaseAssetPath,
              key: const Key('health_dashboard_anatomy_image'),
              fit: BoxFit.contain,
              filterQuality: FilterQuality.high,
            ),

            // Sub-layer 2: Prepared non-RepaintBoundary slot for
            // C4-G.2 OrganGlowPainter (BlendMode.color + BlendMode.screen).
            if (organGlowPainter != null)
              CustomPaint(
                key: const Key('health_dashboard_organ_glow_slot'),
                painter: organGlowPainter,
              ),

            // Subtle outer edge feathering so `anatomy_base.png`'s dark corners
            // (#090E12) blend invisibly into #080B10 on all displays.
            const CustomPaint(
              painter: _SceneEdgeFeatherPainter(),
            ),
          ],
        ),
      ),
    );
  }
}

/// Softly blends the outer 5% edge of `anatomy_base.png` into `#080B10`
/// without altering any interior anatomical detail.
class _SceneEdgeFeatherPainter extends CustomPainter {
  const _SceneEdgeFeatherPainter();

  @override
  void paint(Canvas canvas, Size size) {
    if (size.isEmpty) return;
    const Color bg = HealthDashboardPalette.bgPrimary;
    const Color transparent = Color(0x00080B10);
    final double edgeX = size.width * 0.08;
    final double edgeY = size.height * 0.12;

    final Paint paint = Paint();

    // Left edge
    paint.shader = const LinearGradient(
      begin: Alignment.centerLeft,
      end: Alignment.centerRight,
      colors: <Color>[bg, transparent],
    ).createShader(Rect.fromLTWH(0, 0, edgeX, size.height));
    canvas.drawRect(Rect.fromLTWH(0, 0, edgeX, size.height), paint);

    // Right edge
    paint.shader = const LinearGradient(
      begin: Alignment.centerRight,
      end: Alignment.centerLeft,
      colors: <Color>[bg, transparent],
    ).createShader(Rect.fromLTWH(size.width - edgeX, 0, edgeX, size.height));
    canvas.drawRect(
      Rect.fromLTWH(size.width - edgeX, 0, edgeX, size.height),
      paint,
    );

    // Top edge
    paint.shader = const LinearGradient(
      begin: Alignment.topCenter,
      end: Alignment.bottomCenter,
      colors: <Color>[bg, transparent],
    ).createShader(Rect.fromLTWH(0, 0, size.width, edgeY));
    canvas.drawRect(Rect.fromLTWH(0, 0, size.width, edgeY), paint);

    // Bottom edge
    paint.shader = const LinearGradient(
      begin: Alignment.bottomCenter,
      end: Alignment.topCenter,
      colors: <Color>[bg, transparent],
    ).createShader(Rect.fromLTWH(0, size.height - edgeY, size.width, edgeY));
    canvas.drawRect(
      Rect.fromLTWH(0, size.height - edgeY, size.width, edgeY),
      paint,
    );
  }

  @override
  bool shouldRepaint(covariant _SceneEdgeFeatherPainter oldDelegate) => false;
}

/// Paints all 8 callout leader lines (1px `#8A94A6` at 0.45 opacity),
/// 3px micro-dots adjacent to each capsule, and 5px glowing status dots
/// at the exact anatomical coordinates on the silhouette.
class OrganLeaderLinesPainter extends CustomPainter {
  const OrganLeaderLinesPainter({
    required this.geometry,
    required this.systemStatuses,
    this.lineRevealProgressByIndex,
    this.dotRevealProgressByIndex,
  });

  final HealthDashboardLayoutGeometry geometry;
  final Map<OrganSystemId, SystemStatus> systemStatuses;

  /// Optional per-system reveal progress (`0.0..1.0`) for C4-G.4 cascade.
  /// When `null`, all 8 lines render at full settled progress (`1.0`).
  final List<double>? lineRevealProgressByIndex;

  /// Optional per-system dot illumination progress (`0.0..1.0`) for C4-G.4 cascade.
  final List<double>? dotRevealProgressByIndex;

  @override
  void paint(Canvas canvas, Size size) {
    final Paint linePaint = Paint()
      ..color = HealthDashboardPalette.textSecondary.withValues(alpha: 0.45)
      ..strokeWidth = 1.0
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;

    final Paint microDotStrokePaint = Paint()
      ..color = HealthDashboardPalette.textSecondary.withValues(alpha: 0.65)
      ..strokeWidth = 1.0
      ..style = PaintingStyle.stroke;

    final Paint microDotFillPaint = Paint()
      ..color = HealthDashboardPalette.bgPrimary
      ..style = PaintingStyle.fill;

    for (int i = 0; i < kOrganSystemConfigs.length; i++) {
      final OrganSystemConfig config = kOrganSystemConfigs[i];
      final LeaderLineGeometry? line = geometry.leaderLines[config.id];
      if (line == null) continue;

      final double lineProgress = lineRevealProgressByIndex != null
          ? lineRevealProgressByIndex![i].clamp(0.0, 1.0)
          : 1.0;
      final double dotProgress = dotRevealProgressByIndex != null
          ? dotRevealProgressByIndex![i].clamp(0.0, 1.0)
          : 1.0;

      final SystemStatus status =
          systemStatuses[config.id] ?? SystemStatus.noData;
      final Color statusColor = status.color;

      // 1. Leader polyline (drawn outward from body anchor -> capsule during reveal)
      if (lineProgress > 0.001) {
        final Path fullPath = Path()
          ..moveTo(line.endPoint.dx, line.endPoint.dy);
        if (line.elbowPoint != null) {
          fullPath.lineTo(line.elbowPoint!.dx, line.elbowPoint!.dy);
        }
        fullPath.lineTo(line.startPoint.dx, line.startPoint.dy);

        if (lineProgress >= 0.999) {
          canvas.drawPath(fullPath, linePaint);
        } else {
          final Path partialPath = Path();
          for (final ui.PathMetric metric in fullPath.computeMetrics()) {
            partialPath.addPath(
              metric.extractPath(0.0, metric.length * lineProgress),
              Offset.zero,
            );
          }
          canvas.drawPath(partialPath, linePaint);
        }
      }

      // 2. Micro-dot (3px diameter -> 1.5px radius) at capsule side
      if (lineProgress >= 0.85) {
        final double microAlpha =
            ((lineProgress - 0.85) / 0.15).clamp(0.0, 1.0);
        if (microAlpha >= 0.99) {
          canvas.drawCircle(line.startPoint, 1.5, microDotFillPaint);
          canvas.drawCircle(line.startPoint, 1.5, microDotStrokePaint);
        } else {
          canvas.drawCircle(
            line.startPoint,
            1.5,
            Paint()
              ..color =
                  HealthDashboardPalette.bgPrimary.withValues(alpha: microAlpha)
              ..style = PaintingStyle.fill,
          );
          canvas.drawCircle(
            line.startPoint,
            1.5,
            Paint()
              ..color = HealthDashboardPalette.textSecondary
                  .withValues(alpha: 0.65 * microAlpha)
              ..strokeWidth = 1.0
              ..style = PaintingStyle.stroke,
          );
        }
      }

      // 3. Glowing status dot (5px diameter -> 2.5px radius) on silhouette
      if (dotProgress > 0.001) {
        final double glowAlpha =
            (status == SystemStatus.noData ? 0.25 : 0.65) * dotProgress;
        final Paint glowPaint = Paint()
          ..color = statusColor.withValues(alpha: glowAlpha)
          ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 5.5);
        canvas.drawCircle(line.endPoint, 4.5 * (0.6 + 0.4 * dotProgress), glowPaint);

        final Paint corePaint = Paint()
          ..color = statusColor.withValues(alpha: dotProgress)
          ..style = PaintingStyle.fill;
        canvas.drawCircle(line.endPoint, 2.5 * (0.65 + 0.35 * dotProgress), corePaint);

        if (status != SystemStatus.noData) {
          final Paint hotCenterPaint = Paint()
            ..color = Colors.white.withValues(alpha: 0.55 * dotProgress)
            ..style = PaintingStyle.fill;
          canvas.drawCircle(line.endPoint, 1.0, hotCenterPaint);
        }
      }
    }
  }

  @override
  bool shouldRepaint(covariant OrganLeaderLinesPainter oldDelegate) {
    return oldDelegate.geometry.viewportSize != geometry.viewportSize ||
        oldDelegate.geometry.sceneRect != geometry.sceneRect ||
        oldDelegate.systemStatuses != systemStatuses ||
        oldDelegate.lineRevealProgressByIndex != lineRevealProgressByIndex ||
        oldDelegate.dotRevealProgressByIndex != dotRevealProgressByIndex;
  }
}

/// Single organ system capsule pill styled strictly to the AEGIS spec:
/// `#0E131A` (opacity 0.90), `1px solid #222B38`, `borderRadius: 18`, `height: 34`,
/// single-line label (`11sp`, `letterSpacing: 0.6`, `w500`, `#EAECEF`),
/// and `7px` status dot with soft halo.
class OrganSystemCapsule extends StatelessWidget {
  const OrganSystemCapsule({
    super.key,
    required this.config,
    required this.status,
    this.statusDotGlowFactor = 1.0,
    this.onTap,
  });

  final OrganSystemConfig config;
  final SystemStatus status;
  final double statusDotGlowFactor;
  final VoidCallback? onTap;

  @override
  Widget build(BuildContext context) {
    final bool isLeft = config.side == OrganCapsuleSide.left;
    final double clampedDot = statusDotGlowFactor.clamp(0.0, 1.0);
    final Color statusColor = Color.lerp(
      HealthDashboardPalette.statusNoData,
      status.color,
      clampedDot,
    )!;
    final double glowAlpha =
        (status == SystemStatus.noData ? 0.22 : 0.65) * clampedDot;

    final Widget statusDot = Container(
      key: Key('dashboard_status_dot_${config.id.canonicalId}'),
      width: 7.0,
      height: 7.0,
      decoration: BoxDecoration(
        color: statusColor,
        shape: BoxShape.circle,
        boxShadow: <BoxShadow>[
          BoxShadow(
            color: statusColor.withValues(alpha: glowAlpha),
            blurRadius: 6.0,
            spreadRadius: 0.8,
          ),
        ],
      ),
    );

    final Widget label = Flexible(
      child: FittedBox(
        fit: BoxFit.scaleDown,
        alignment: isLeft ? Alignment.centerLeft : Alignment.centerRight,
        child: Text(
          config.label,
          maxLines: 1,
          softWrap: false,
          overflow: TextOverflow.visible,
          style: const TextStyle(
            color: HealthDashboardPalette.textPrimary,
            fontSize: 11.0,
            fontWeight: FontWeight.w500,
            letterSpacing: 0.6,
            height: 1.0,
          ),
        ),
      ),
    );

    return GestureDetector(
      behavior: HitTestBehavior.opaque,
      onTap: onTap,
      child: Container(
        height: HealthDashboardLayoutGeometry.capsuleHeight,
        padding: const EdgeInsets.symmetric(horizontal: 11.0),
        decoration: BoxDecoration(
          color: HealthDashboardPalette.surfacePill.withValues(alpha: 0.90),
          borderRadius: BorderRadius.circular(18.0),
          border: Border.all(
            color: HealthDashboardPalette.borderSubtle,
            width: 1.0,
          ),
          boxShadow: const <BoxShadow>[
            BoxShadow(
              color: Colors.black54,
              blurRadius: 8.0,
              offset: Offset(0.0, 3.0),
            ),
          ],
        ),
        child: Row(
          mainAxisSize: MainAxisSize.max,
          mainAxisAlignment:
              isLeft ? MainAxisAlignment.start : MainAxisAlignment.end,
          crossAxisAlignment: CrossAxisAlignment.center,
          children: isLeft
              ? <Widget>[
                  statusDot,
                  const SizedBox(width: 7.0),
                  label,
                ]
              : <Widget>[
                  label,
                  const SizedBox(width: 7.0),
                  statusDot,
                ],
        ),
      ),
    );
  }
}

/// Top matte status bar: honest `SMART WATCH • <STATUS>` on the left and device time `HH:mm` on the right.
class HealthDashboardTopBar extends StatelessWidget {
  const HealthDashboardTopBar({
    super.key,
    required this.formattedTime,
    this.wellnessUnreadCount = 0,
    this.watchConnectionState = const WatchConnectionState.disconnected(),
    this.onSmartWatchTap,
    this.onTimeTap,
  });

  final String formattedTime;
  final int wellnessUnreadCount;
  final WatchConnectionState watchConnectionState;
  final VoidCallback? onSmartWatchTap;
  final VoidCallback? onTimeTap;

  static const Color _kWellnessCyan = Color(0xFF2CE8F5);
  static const Color _kWellnessBadgeText = Color(0xFF080B10);

  @override
  Widget build(BuildContext context) {
    final bool hasUnread = wellnessUnreadCount > 0;
    final bool isWatchLinked = watchConnectionState.isLinked;
    return Row(
      mainAxisAlignment: MainAxisAlignment.spaceBetween,
      crossAxisAlignment: CrossAxisAlignment.center,
      children: <Widget>[
        // Left: honest SMART WATCH status matte pill (tight-fitting like reference)
        // Wrapped in Stack(clipBehavior: Clip.none) so the top-right cyan unread badge is never clipped.
        Flexible(
          child: Align(
            alignment: Alignment.centerLeft,
            widthFactor: 1.0,
            child: Stack(
              clipBehavior: Clip.none,
              children: <Widget>[
                GestureDetector(
                  key: const Key('dashboard_smart_watch_pill'),
                  behavior: HitTestBehavior.opaque,
                  onTap: onSmartWatchTap,
                  child: AnimatedContainer(
                    duration: const Duration(milliseconds: 200),
                    curve: Curves.easeOut,
                    height: HealthDashboardLayoutGeometry.topBarHeight,
                    padding: const EdgeInsets.symmetric(horizontal: 14.0),
                    decoration: BoxDecoration(
                      color: HealthDashboardPalette.surfacePill
                          .withValues(alpha: 0.90),
                      borderRadius: BorderRadius.circular(18.0),
                      border: Border.all(
                        color: hasUnread
                            ? _kWellnessCyan.withValues(alpha: 0.45)
                            : (isWatchLinked
                                ? _kWellnessCyan.withValues(alpha: 0.25)
                                : HealthDashboardPalette.borderSubtle),
                        width: 1.0,
                      ),
                      boxShadow: const <BoxShadow>[
                        BoxShadow(
                          color: Colors.black54,
                          blurRadius: 8.0,
                          offset: Offset(0.0, 2.0),
                        ),
                      ],
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      crossAxisAlignment: CrossAxisAlignment.center,
                      children: <Widget>[
                        Flexible(
                          child: FittedBox(
                            fit: BoxFit.scaleDown,
                            child: Text(
                              watchConnectionState.pillLabel,
                              maxLines: 1,
                              softWrap: false,
                              style: const TextStyle(
                                color: HealthDashboardPalette.textSecondary,
                                fontSize: 12.0,
                                fontWeight: FontWeight.w500,
                                fontFamily: 'monospace',
                                letterSpacing: 0.8,
                                height: 1.0,
                              ),
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
                Positioned(
                  top: -4.0,
                  right: -4.0,
                  child: IgnorePointer(
                    child: AnimatedSwitcher(
                      duration: const Duration(milliseconds: 200),
                      switchInCurve: Curves.easeOut,
                      switchOutCurve: Curves.easeIn,
                      transitionBuilder:
                          (Widget child, Animation<double> anim) {
                        return FadeTransition(
                          opacity: anim,
                          child: ScaleTransition(scale: anim, child: child),
                        );
                      },
                      child: hasUnread
                          ? Container(
                              key: const Key(
                                'dashboard_smart_watch_unread_badge',
                              ),
                              constraints: const BoxConstraints(
                                minWidth: 20.0,
                                minHeight: 20.0,
                              ),
                              padding: const EdgeInsets.symmetric(
                                horizontal: 5.0,
                              ),
                              alignment: Alignment.center,
                              decoration: BoxDecoration(
                                color: _kWellnessCyan,
                                borderRadius: BorderRadius.circular(10.0),
                                boxShadow: <BoxShadow>[
                                  BoxShadow(
                                    color:
                                        _kWellnessCyan.withValues(alpha: 0.45),
                                    blurRadius: 8.0,
                                  ),
                                ],
                              ),
                              child: Text(
                                wellnessUnreadCount > 99
                                    ? '99+'
                                    : '$wellnessUnreadCount',
                                maxLines: 1,
                                softWrap: false,
                                style: const TextStyle(
                                  color: _kWellnessBadgeText,
                                  fontSize: 11.0,
                                  fontWeight: FontWeight.w700,
                                  height: 1.0,
                                ),
                              ),
                            )
                          : const SizedBox.shrink(
                              key: Key('dashboard_smart_watch_no_badge'),
                            ),
                    ),
                  ),
                ),
              ],
            ),
          ),
        ),

        const SizedBox(width: 12.0),

        // Right: HH:mm matte pill (preserves atlas_time_oval key & debug tap)
        GestureDetector(
          key: const Key('atlas_time_oval'),
          behavior: HitTestBehavior.opaque,
          onTap: onTimeTap,
          child: Container(
            height: HealthDashboardLayoutGeometry.topBarHeight,
            padding: const EdgeInsets.symmetric(horizontal: 14.0),
            decoration: BoxDecoration(
              color: HealthDashboardPalette.surfacePill.withValues(alpha: 0.90),
              borderRadius: BorderRadius.circular(18.0),
              border: Border.all(
                color: HealthDashboardPalette.borderSubtle,
                width: 1.0,
              ),
              boxShadow: const <BoxShadow>[
                BoxShadow(
                  color: Colors.black54,
                  blurRadius: 8.0,
                  offset: Offset(0.0, 2.0),
                ),
              ],
            ),
            alignment: Alignment.center,
            child: Text(
              formattedTime,
              maxLines: 1,
              softWrap: false,
              style: const TextStyle(
                color: HealthDashboardPalette.textPrimary,
                fontSize: 13.0,
                fontWeight: FontWeight.w500,
                fontFamily: 'monospace',
                letterSpacing: 1.0,
                height: 1.0,
              ),
            ),
          ),
        ),
      ],
    );
  }
}

/// Bottom navigation bar matching the reference composition:
/// - Left: 54x54 circular glass button + `Uploads`
/// - Center: glowing cyan `CURATOR CHAT` capsule (text only, NO robot icon)
/// - Right: 54x54 circular glass button with neon DNA helix + `Summary`
class HealthDashboardBottomBar extends StatelessWidget {
  const HealthDashboardBottomBar({
    super.key,
    required this.hasUnreadAthenaMessage,
    this.showSummaryNeoDockedDot = false,
    this.summaryIconAnchorKey,
    this.summaryLandingPulse,
    this.onUploadsTap,
    this.onCuratorChatTap,
    this.onSummaryTap,
  });

  final bool hasUnreadAthenaMessage;
  final bool showSummaryNeoDockedDot;
  final GlobalKey? summaryIconAnchorKey;
  final Animation<double>? summaryLandingPulse;
  final VoidCallback? onUploadsTap;
  final VoidCallback? onCuratorChatTap;
  final VoidCallback? onSummaryTap;

  @override
  Widget build(BuildContext context) {
    return Row(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: <Widget>[
        // Left: Uploads
        _BottomGlassCircleAction(
          buttonKey: const Key('anamnesis_vault_fab'),
          label: 'Uploads',
          onTap: onUploadsTap,
          icon: const SizedBox(
            width: 24.0,
            height: 24.0,
            child: CustomPaint(
              painter: _UploadsFolderIconPainter(),
            ),
          ),
        ),

        const SizedBox(width: 16.0),

        // Center: ATHENA (strictly typography only, no robot icon)
        Expanded(
          child: Align(
            alignment: Alignment.topCenter,
            child: GestureDetector(
              key: const Key('atlas_curator_chat_button'),
              behavior: HitTestBehavior.opaque,
              onTap: onCuratorChatTap,
              child: Stack(
                clipBehavior: Clip.none,
                children: <Widget>[
                  Container(
                    height: HealthDashboardLayoutGeometry.bottomBarButtonSize,
                    width: double.infinity,
                    constraints: const BoxConstraints(maxWidth: 236.0),
                    padding: const EdgeInsets.symmetric(horizontal: 18.0),
                    decoration: BoxDecoration(
                      gradient: const LinearGradient(
                        begin: Alignment.topCenter,
                        end: Alignment.bottomCenter,
                        colors: <Color>[
                          Color(0xFF3BF0FC),
                          HealthDashboardPalette.accentCyan,
                          Color(0xFF20DAE8),
                        ],
                      ),
                      borderRadius: BorderRadius.circular(27.0),
                      boxShadow: <BoxShadow>[
                        BoxShadow(
                          color: HealthDashboardPalette.accentCyan
                              .withValues(alpha: 0.45),
                          blurRadius: 20.0,
                          spreadRadius: 1.0,
                        ),
                        BoxShadow(
                          color: HealthDashboardPalette.accentCyan
                              .withValues(alpha: 0.18),
                          blurRadius: 34.0,
                          spreadRadius: 2.0,
                        ),
                      ],
                    ),
                    alignment: Alignment.center,
                    child: const FittedBox(
                      fit: BoxFit.scaleDown,
                      child: Text(
                        'ATHENA',
                        maxLines: 1,
                        softWrap: false,
                        style: TextStyle(
                          color: HealthDashboardPalette.bgPrimary,
                          fontSize: 15.0,
                          fontWeight: FontWeight.w700,
                          letterSpacing: 1.0,
                          height: 1.0,
                        ),
                      ),
                    ),
                  ),

                  // Preserved unread Athena notification badge
                  if (hasUnreadAthenaMessage)
                    Positioned(
                      top: -2.0,
                      right: 4.0,
                      child: Container(
                        key: const Key('atlas_athena_unread_badge'),
                        width: 12.0,
                        height: 12.0,
                        decoration: BoxDecoration(
                          color: HealthDashboardPalette.statusPriority,
                          shape: BoxShape.circle,
                          border: Border.all(
                            color: HealthDashboardPalette.bgPrimary,
                            width: 2.0,
                          ),
                          boxShadow: const <BoxShadow>[
                            BoxShadow(
                              color: HealthDashboardPalette.statusPriority,
                              blurRadius: 6.0,
                              spreadRadius: 1.0,
                            ),
                          ],
                        ),
                      ),
                    ),
                ],
              ),
            ),
          ),
        ),

        const SizedBox(width: 16.0),

        // Right: Summary with neon cyan vector DNA double-helix + optional NEO docked dot & landing pulse
        _BottomGlassCircleAction(
          buttonKey: const Key('cascade_vault_fab'),
          iconCircleKey: summaryIconAnchorKey,
          label: 'Summary',
          onTap: onSummaryTap,
          hasCyanAccentTint: true,
          showCyanDockedDot: showSummaryNeoDockedDot,
          landingPulse: summaryLandingPulse,
          icon: const SizedBox(
            width: 28.0,
            height: 28.0,
            child: CustomPaint(
              painter: _DnaHelixIconPainter(),
            ),
          ),
        ),
      ],
    );
  }
}

class _BottomGlassCircleAction extends StatelessWidget {
  const _BottomGlassCircleAction({
    required this.buttonKey,
    required this.label,
    required this.icon,
    this.iconCircleKey,
    this.onTap,
    this.hasCyanAccentTint = false,
    this.showCyanDockedDot = false,
    this.landingPulse,
  });

  final Key buttonKey;
  final GlobalKey? iconCircleKey;
  final String label;
  final Widget icon;
  final VoidCallback? onTap;
  final bool hasCyanAccentTint;
  final bool showCyanDockedDot;
  final Animation<double>? landingPulse;

  @override
  Widget build(BuildContext context) {
    Widget buildIconCircle(double pulseValue) {
      // Smooth bell curve peaking at pulseValue == 0.5 (1 -> 1.12 -> 1)
      final double bell = math.sin(pulseValue.clamp(0.0, 1.0) * math.pi);
      final double scale = 1.0 + 0.12 * bell;
      final Color borderColor = Color.lerp(
        HealthDashboardPalette.borderSubtle,
        HealthDashboardPalette.accentCyan,
        bell * 0.85,
      )!;

      return Transform.scale(
        scale: scale,
        alignment: Alignment.center,
        child: Stack(
          clipBehavior: Clip.none,
          children: <Widget>[
            Container(
              key: iconCircleKey,
              width: HealthDashboardLayoutGeometry.bottomBarButtonSize,
              height: HealthDashboardLayoutGeometry.bottomBarButtonSize,
              decoration: BoxDecoration(
                shape: BoxShape.circle,
                gradient: LinearGradient(
                  begin: Alignment.topLeft,
                  end: Alignment.bottomRight,
                  colors: hasCyanAccentTint
                      ? const <Color>[
                          Color(0xFF1A2533),
                          Color(0xFF0E1620),
                          Color(0xFF0B1017),
                        ]
                      : const <Color>[
                          Color(0xFF1C232E),
                          Color(0xFF10161F),
                          Color(0xFF0B1017),
                        ],
                ),
                border: Border.all(
                  color: borderColor,
                  width: 1.0 + 0.6 * bell,
                ),
                boxShadow: <BoxShadow>[
                  const BoxShadow(
                    color: Colors.black54,
                    blurRadius: 12.0,
                    offset: Offset(0.0, 4.0),
                  ),
                  if (hasCyanAccentTint || bell > 0.01)
                    BoxShadow(
                      color: HealthDashboardPalette.accentCyan.withValues(
                        alpha: (0.14 + 0.45 * bell).clamp(0.0, 1.0),
                      ),
                      blurRadius: 14.0 + 10.0 * bell,
                      spreadRadius: 0.5 + 1.5 * bell,
                    ),
                ],
              ),
              alignment: Alignment.center,
              child: icon,
            ),

            // Permanent 8x8px glowing cyan dot strictly when NEO offer is dockedInSummary (§8)
            if (showCyanDockedDot)
              Positioned(
                top: 1.0,
                right: 1.0,
                child: Container(
                  key: const Key('dashboard_summary_neo_docked_dot'),
                  width: 8.0,
                  height: 8.0,
                  decoration: const BoxDecoration(
                    color: HealthDashboardPalette.accentCyan,
                    shape: BoxShape.circle,
                    boxShadow: <BoxShadow>[
                      BoxShadow(
                        color: HealthDashboardPalette.accentCyan,
                        blurRadius: 8.0,
                        spreadRadius: 0.5,
                      ),
                    ],
                  ),
                ),
              ),
          ],
        ),
      );
    }

    return GestureDetector(
      key: buttonKey,
      behavior: HitTestBehavior.opaque,
      onTap: onTap,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: <Widget>[
          if (landingPulse != null)
            AnimatedBuilder(
              animation: landingPulse!,
              builder: (BuildContext context, _) =>
                  buildIconCircle(landingPulse!.value),
            )
          else
            buildIconCircle(0.0),
          const SizedBox(height: HealthDashboardLayoutGeometry.bottomBarLabelGap),
          SizedBox(
            height: HealthDashboardLayoutGeometry.bottomBarLabelHeight,
            child: Center(
              child: Text(
                label,
                maxLines: 1,
                softWrap: false,
                style: const TextStyle(
                  color: HealthDashboardPalette.textSecondary,
                  fontSize: 12.0,
                  fontWeight: FontWeight.w400,
                  letterSpacing: 0.2,
                  height: 1.0,
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }
}

/// Crisp linear vector folder outline icon for the `Uploads` glass button.
class _UploadsFolderIconPainter extends CustomPainter {
  const _UploadsFolderIconPainter();

  @override
  void paint(Canvas canvas, Size size) {
    final double w = size.width;
    final double h = size.height;

    final Paint strokePaint = Paint()
      ..color = const Color(0xFF9AA5B7)
      ..strokeWidth = 1.6
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;

    final Path folder = Path()
      ..moveTo(w * 0.12, h * 0.30)
      ..quadraticBezierTo(w * 0.12, h * 0.21, w * 0.21, h * 0.21)
      ..lineTo(w * 0.40, h * 0.21)
      ..lineTo(w * 0.48, h * 0.31)
      ..lineTo(w * 0.79, h * 0.31)
      ..quadraticBezierTo(w * 0.88, h * 0.31, w * 0.88, h * 0.40)
      ..lineTo(w * 0.88, h * 0.72)
      ..quadraticBezierTo(w * 0.88, h * 0.81, w * 0.79, h * 0.81)
      ..lineTo(w * 0.21, h * 0.81)
      ..quadraticBezierTo(w * 0.12, h * 0.81, w * 0.12, h * 0.72)
      ..close();

    canvas.drawPath(folder, strokePaint);

    // Subtle horizontal inner tab crease matching reference folder icon
    canvas.drawLine(
      Offset(w * 0.13, h * 0.41),
      Offset(w * 0.87, h * 0.41),
      strokePaint..strokeWidth = 1.35,
    );
  }

  @override
  bool shouldRepaint(covariant _UploadsFolderIconPainter oldDelegate) => false;
}

/// Neon cyan vector DNA double-helix icon tilted at -45 deg for the `Summary` button.
class _DnaHelixIconPainter extends CustomPainter {
  const _DnaHelixIconPainter();

  @override
  void paint(Canvas canvas, Size size) {
    canvas.save();
    canvas.translate(size.width / 2.0, size.height / 2.0);
    canvas.rotate(-math.pi / 4.0);

    final double halfLength = size.width * 0.44;
    final double amp = size.height * 0.19;
    const int steps = 40;

    final Path strandA = Path();
    final Path strandB = Path();

    for (int i = 0; i <= steps; i++) {
      final double t = i / steps;
      final double x = -halfLength + t * (2.0 * halfLength);
      final double phase = (t - 0.5) * 2.2 * math.pi;
      final double yA = math.sin(phase) * amp;
      final double yB = -math.sin(phase) * amp;
      if (i == 0) {
        strandA.moveTo(x, yA);
        strandB.moveTo(x, yB);
      } else {
        strandA.lineTo(x, yA);
        strandB.lineTo(x, yB);
      }
    }

    // Soft cyan outer glow
    final Paint glowPaint = Paint()
      ..color = HealthDashboardPalette.accentCyan.withValues(alpha: 0.55)
      ..strokeWidth = 3.6
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round
      ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 3.8);

    // Crisp neon strands
    final Paint strandPaint = Paint()
      ..color = HealthDashboardPalette.accentCyan
      ..strokeWidth = 1.85
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round;

    final Paint highlightPaint = Paint()
      ..color = const Color(0xFFC8FDFF)
      ..strokeWidth = 0.8
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round;

    // Base-pair rungs
    final Paint rungPaint = Paint()
      ..color = HealthDashboardPalette.accentCyan.withValues(alpha: 0.78)
      ..strokeWidth = 1.2
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round;

    const List<double> rungTs = <double>[0.14, 0.27, 0.40, 0.60, 0.73, 0.86];
    for (final double t in rungTs) {
      final double x = -halfLength + t * (2.0 * halfLength);
      final double phase = (t - 0.5) * 2.2 * math.pi;
      final double yA = math.sin(phase) * amp;
      final double yB = -math.sin(phase) * amp;
      if ((yA - yB).abs() > 2.2) {
        canvas.drawLine(Offset(x, yA), Offset(x, yB), rungPaint);
      }
    }

    canvas.drawPath(strandA, glowPaint);
    canvas.drawPath(strandB, glowPaint);
    canvas.drawPath(strandA, strandPaint);
    canvas.drawPath(strandB, strandPaint);
    canvas.drawPath(strandA, highlightPaint);
    canvas.drawPath(strandB, highlightPaint);

    canvas.restore();
  }

  @override
  bool shouldRepaint(covariant _DnaHelixIconPainter oldDelegate) => false;
}
