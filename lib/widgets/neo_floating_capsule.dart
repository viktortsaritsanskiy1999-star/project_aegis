import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'neo_cycle_confirmation_hud.dart';

/// Slim floating Dashboard capsule (`New clinical cycle ready`) displayed in the
/// free horizontal corridor above `ATHENA` strictly when `NeoCycleUiState.floating`
/// is active (§4).
///
/// Geometry & Styling:
/// - Visual capsule height: 36px; outer hit target: 44px (does not distort capsule).
/// - Width: `MainAxisSize.min`, horizontal padding 14px, borderRadius 19px.
/// - Surface: `#0E131A` @ 0.88 opacity with `BackdropFilter(sigmaX: 10, sigmaY: 10)`.
/// - Border: 1px `#2CE8F5` @ 0.45 opacity; glow `#2CE8F5` @ 0.15 opacity, blur 10.
/// - Single row: 6px cyan dot → 8px gap → `New clinical cycle ready` (13sp w500 #FFF)
///   → 8px gap → vector chevron `>` (14px, `#7CEFF8`).
/// - Entrance: `FadeTransition + SlideTransition` from +8px below, 260ms, `Curves.easeOutCubic`.
class NeoFloatingCapsule extends StatefulWidget {
  const NeoFloatingCapsule({
    super.key,
    required this.onTap,
    this.capsuleAnchorKey,
    this.hiddenForFlight = false,
  });

  final VoidCallback onTap;

  /// Key attached directly to the visual 36px capsule so `Move to Summary` can
  /// read its exact screen-space `Rect` via `RenderBox.localToGlobal`.
  final GlobalKey? capsuleAnchorKey;

  /// True strictly AFTER the `OverlayEntry` clone has been mounted so the real
  /// capsule hides seamlessly without flicker during the flight animation.
  final bool hiddenForFlight;

  @override
  State<NeoFloatingCapsule> createState() => _NeoFloatingCapsuleState();
}

class _NeoFloatingCapsuleState extends State<NeoFloatingCapsule>
    with SingleTickerProviderStateMixin {
  late final AnimationController _entranceController;
  late final Animation<double> _fade;
  late final Animation<Offset> _slide;

  @override
  void initState() {
    super.initState();
    _entranceController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 260),
    );
    final CurvedAnimation curved = CurvedAnimation(
      parent: _entranceController,
      curve: Curves.easeOutCubic,
    );
    _fade = curved;
    // Slide upward from +8px below (8 / 44 ≈ 0.1818 fractional Y)
    _slide = Tween<Offset>(
      begin: const Offset(0.0, 8.0 / 44.0),
      end: Offset.zero,
    ).animate(curved);
    _entranceController.forward();
  }

  @override
  void dispose() {
    _entranceController.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final bool reduceMotion =
        MediaQuery.maybeOf(context)?.disableAnimations ?? false;

    final Widget pill = IgnorePointer(
      ignoring: widget.hiddenForFlight,
      child: Opacity(
        opacity: widget.hiddenForFlight ? 0.0 : 1.0,
        child: Semantics(
          button: true,
          label: 'New clinical cycle ready',
          child: GestureDetector(
            key: const Key('dashboard_neo_floating_capsule'),
            behavior: HitTestBehavior.opaque,
            onTap: () {
              try {
                HapticFeedback.selectionClick();
              } catch (_) {}
              widget.onTap();
            },
            child: SizedBox(
              height: 44.0, // Minimum 44px touch target without changing 36px pill geometry
              child: Center(
                child: _NeoCapsuleVisualShell(
                  key: widget.capsuleAnchorKey,
                  textOpacity: 1.0,
                  dropletProgress: 0.0,
                ),
              ),
            ),
          ),
        ),
      ),
    );

    if (reduceMotion) {
      return pill;
    }

    return FadeTransition(
      opacity: _fade,
      child: SlideTransition(
        position: _slide,
        child: pill,
      ),
    );
  }
}

/// Visual shell shared between the live Dashboard capsule and the flying overlay clone.
class _NeoCapsuleVisualShell extends StatelessWidget {
  const _NeoCapsuleVisualShell({
    super.key,
    required this.textOpacity,
    required this.dropletProgress,
    this.fixedSize,
  });

  final double textOpacity;
  final double dropletProgress;
  final Size? fixedSize;

  @override
  Widget build(BuildContext context) {
    final Color fillColor = Color.lerp(
      NeoCycleHudPalette.cardSurface.withValues(alpha: 0.88),
      NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.96),
      dropletProgress.clamp(0.0, 1.0),
    )!;
    final Color borderColor = Color.lerp(
      NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.45),
      NeoCycleHudPalette.cyanAccent,
      dropletProgress.clamp(0.0, 1.0),
    )!;
    final double glowAlpha = ui.lerpDouble(0.15, 0.72, dropletProgress) ?? 0.15;
    final double glowBlur = ui.lerpDouble(10.0, 18.0, dropletProgress) ?? 10.0;

    return Container(
      width: fixedSize?.width,
      height: fixedSize?.height ?? 36.0,
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(19.0),
        boxShadow: <BoxShadow>[
          BoxShadow(
            color: NeoCycleHudPalette.cyanAccent.withValues(alpha: glowAlpha),
            blurRadius: glowBlur,
          ),
        ],
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(19.0),
        child: BackdropFilter(
          filter: ui.ImageFilter.blur(sigmaX: 10.0, sigmaY: 10.0),
          child: Container(
            padding: const EdgeInsets.symmetric(horizontal: 14.0),
            decoration: BoxDecoration(
              color: fillColor,
              borderRadius: BorderRadius.circular(19.0),
              border: Border.all(
                color: borderColor,
                width: 1.0,
              ),
            ),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              mainAxisAlignment: MainAxisAlignment.center,
              children: <Widget>[
                // 6px glowing cyan indicator dot
                Container(
                  width: 6.0,
                  height: 6.0,
                  decoration: BoxDecoration(
                    color: NeoCycleHudPalette.cyanAccent,
                    shape: BoxShape.circle,
                    boxShadow: <BoxShadow>[
                      BoxShadow(
                        color: NeoCycleHudPalette.cyanAccent
                            .withValues(alpha: 0.75),
                        blurRadius: 6.0,
                      ),
                    ],
                  ),
                ),
                const SizedBox(width: 8.0),
                Flexible(
                  child: Opacity(
                    opacity: textOpacity.clamp(0.0, 1.0),
                    child: const Text(
                      'New clinical cycle ready',
                      maxLines: 1,
                      softWrap: false,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        fontSize: 13.0,
                        fontWeight: FontWeight.w500,
                        color: NeoCycleHudPalette.textPrimary,
                        height: 1.1,
                      ),
                    ),
                  ),
                ),
                const SizedBox(width: 8.0),
                Opacity(
                  opacity: textOpacity.clamp(0.0, 1.0),
                  child: const SizedBox(
                    width: 14.0,
                    height: 14.0,
                    child: CustomPaint(
                      painter: _NeoCapsuleChevronPainter(),
                    ),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// Overlay-hosted quadratic Bézier flight animation for `Move to Summary` (§6).
///
/// Phase 2 (`180–520ms`, duration `340ms`, `Curves.easeInOutCubic`):
/// - Compresses clone `scale 1.0 → 0.18`.
/// - Fades out text in the first `90ms`.
/// - Morphs capsule into a glowing cyan droplet along a smooth quadratic Bézier
///   arc into the center of the bottom-right `Summary` DNA icon.
class NeoMoveToSummaryFlightWidget extends StatefulWidget {
  const NeoMoveToSummaryFlightWidget({
    super.key,
    required this.sourceRect,
    required this.targetCenter,
    required this.onFlightComplete,
  });

  final Rect sourceRect;
  final Offset targetCenter;
  final VoidCallback onFlightComplete;

  @override
  State<NeoMoveToSummaryFlightWidget> createState() =>
      _NeoMoveToSummaryFlightWidgetState();
}

class _NeoMoveToSummaryFlightWidgetState
    extends State<NeoMoveToSummaryFlightWidget>
    with SingleTickerProviderStateMixin {
  static const Duration _kFlightDuration = Duration(milliseconds: 340);

  late final AnimationController _controller;
  late final Animation<double> _curved;
  bool _completed = false;

  @override
  void initState() {
    super.initState();
    _controller = AnimationController(
      vsync: this,
      duration: _kFlightDuration,
    );
    _curved = CurvedAnimation(
      parent: _controller,
      curve: Curves.easeInOutCubic,
    );
    _controller.addStatusListener((AnimationStatus status) {
      if (status == AnimationStatus.completed && !_completed) {
        _completed = true;
        widget.onFlightComplete();
      }
    });
    _controller.forward();
  }

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final Offset start = widget.sourceRect.center;
    final Offset end = widget.targetCenter;
    // Elevated smooth quadratic Bézier control point curving gently toward Summary
    final Offset control = Offset(
      start.dx + (end.dx - start.dx) * 0.62,
      (start.dy < end.dy ? start.dy : end.dy) - 42.0,
    );

    return IgnorePointer(
      child: Material(
        type: MaterialType.transparency,
        child: AnimatedBuilder(
          animation: _controller,
          builder: (BuildContext context, _) {
            final double t = _curved.value.clamp(0.0, 1.0);
            final double invT = 1.0 - t;
            final Offset pos = Offset(
              invT * invT * start.dx +
                  2 * invT * t * control.dx +
                  t * t * end.dx,
              invT * invT * start.dy +
                  2 * invT * t * control.dy +
                  t * t * end.dy,
            );

            // Scale 1.0 -> 0.18 across 340ms flight
            final double scale = ui.lerpDouble(1.0, 0.18, t) ?? 1.0;

            // Text fades out over the first 90ms (90 / 340 ≈ 0.265 raw progress)
            final double raw = _controller.value;
            final double textOpacity =
                (1.0 - (raw / (90.0 / 340.0))).clamp(0.0, 1.0);

            // Droplet morph intensifies as capsule compresses
            final double dropletProgress =
                ((t - 0.18) / 0.65).clamp(0.0, 1.0);

            final double w = widget.sourceRect.width;
            final double h = widget.sourceRect.height;

            return Stack(
              key: const Key('neo_move_to_summary_flight_overlay'),
              children: <Widget>[
                Positioned(
                  left: pos.dx - w / 2.0,
                  top: pos.dy - h / 2.0,
                  width: w,
                  height: h,
                  child: Transform.scale(
                    scale: scale,
                    alignment: Alignment.center,
                    child: _NeoCapsuleVisualShell(
                      textOpacity: textOpacity,
                      dropletProgress: dropletProgress,
                      fixedSize: Size(w, h),
                    ),
                  ),
                ),
              ],
            );
          },
        ),
      ),
    );
  }
}

class _NeoCapsuleChevronPainter extends CustomPainter {
  const _NeoCapsuleChevronPainter();

  @override
  void paint(Canvas canvas, Size size) {
    final Paint paint = Paint()
      ..color = NeoCycleHudPalette.cyanTag
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.5
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;
    final Path path = Path()
      ..moveTo(size.width * 0.34, size.height * 0.20)
      ..lineTo(size.width * 0.68, size.height * 0.50)
      ..lineTo(size.width * 0.34, size.height * 0.80);
    canvas.drawPath(path, paint);
  }

  @override
  bool shouldRepaint(covariant _NeoCapsuleChevronPainter oldDelegate) => false;
}
