import 'dart:math' as math;
import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

/// Approved verbatim body copy from `AEGIS_NEO_CYCLE_UI_FINAL_GUIDE_RU_v2.md` §5.
const String kNeoConfirmationBodyCopy =
    'Your Chief model recommends updating your baseline with fresh labs. '
    'No rush — start whenever your new results are ready. Previous reports and PDFs will stay in your archive.';

/// Visual palette constants matching `AEGIS_NEO_CYCLE_UI_FINAL_GUIDE_RU_v2.md` §5.
class NeoCycleHudPalette {
  const NeoCycleHudPalette._();

  static const Color bgObsidian = Color(0xFF080B10);
  static const Color cardSurface = Color(0xFF0E131A);
  static const Color controlSurface = Color(0xFF11161F);
  static const Color borderSubtle = Color(0xFF222B38);
  static const Color cyanAccent = Color(0xFF2CE8F5);
  static const Color cyanTag = Color(0xFF7CEFF8);
  static const Color textPrimary = Color(0xFFFFFFFF);
  static const Color textBody = Color(0xFFD0D6E0);
  static const Color textButtonGlass = Color(0xFFEAECEF);
  static const Color textMuted = Color(0xFF8A94A6);
  static const Color errorAccent = Color(0xFFFF6B6B);
}

/// Single reusable compact Obsidian Glass confirmation HUD `Start New Cycle?`.
///
/// Invoked identically from both entry points:
/// - Dashboard floating capsule (`showMoveToSummary: true`)
/// - Clinical Reports (`Summary`) `NEXT STEP` card (`showMoveToSummary: false`)
///
/// Architectural guarantees (§5):
/// - Scrim `#080B10` at 0.58 opacity; Dashboard stays at 1.0x scale.
/// - Compact content-sized glass container, ~90% screen width with adaptive guards,
///   radius 18, `#080B10` at 0.86 opacity, `BackdropFilter(sigmaX: 18, sigmaY: 18)`,
///   1px `#222B38` side borders, soft glowing 2px `#2CE8F5` top & bottom edges.
/// - Reveal animation strictly via `ClipRect + Align(heightFactor: 0 -> 1)` (280ms,
///   `Curves.easeOutCubic`) — NEVER `Transform.scaleY`.
/// - `Move to Summary` collapses the modal in 180ms (`heightFactor: 1 -> 0`) + fades
///   scrim before triggering the caller's overlay flight choreography.
/// - Re-entrancy protection while `START NEW CYCLE` is executing, with calm inline
///   loading / error / retry UI and zero false success.
class NeoCycleConfirmationHud extends StatefulWidget {
  const NeoCycleConfirmationHud({
    super.key,
    required this.showMoveToSummary,
    required this.onStartNewCycle,
    required this.onCloseComplete,
    this.onMoveToSummaryCollapsed,
  });

  /// True when opened from the Dashboard floating capsule; false when opened from Summary.
  final bool showMoveToSummary;

  /// Invoked when the user taps `START NEW CYCLE`.
  /// Returns `null` on confirmed server success (or fence abort), or a calm user-facing
  /// error message if Pre-Reset sync, local persistence, or server validation failed.
  final Future<String?> Function() onStartNewCycle;

  /// Invoked after the modal finishes closing via Cancel, `×`, scrim tap, or Back.
  final VoidCallback onCloseComplete;

  /// Invoked strictly after the 180ms collapse completes when the user taps `Move to Summary`.
  final VoidCallback? onMoveToSummaryCollapsed;

  @override
  State<NeoCycleConfirmationHud> createState() =>
      _NeoCycleConfirmationHudState();
}

class _NeoCycleConfirmationHudState extends State<NeoCycleConfirmationHud>
    with SingleTickerProviderStateMixin {
  late final AnimationController _controller;
  late final Animation<double> _heightFactor;
  late final Animation<double> _scrimOpacity;

  bool _isClosing = false;
  bool _isSubmitting = false;
  String? _errorMessage;

  @override
  void initState() {
    super.initState();
    _controller = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 280),
      reverseDuration: const Duration(milliseconds: 220),
    );
    _heightFactor = CurvedAnimation(
      parent: _controller,
      curve: Curves.easeOutCubic,
      reverseCurve: Curves.easeInCubic,
    );
    _scrimOpacity = CurvedAnimation(
      parent: _controller,
      curve: Curves.easeOut,
      reverseCurve: Curves.easeIn,
    );
    _controller.forward();
  }

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  Future<void> _dismiss() async {
    if (_isClosing || _isSubmitting) return;
    _isClosing = true;
    try {
      HapticFeedback.lightImpact();
    } catch (_) {}
    _controller.reverseDuration = const Duration(milliseconds: 220);
    await _controller.reverse();
    if (!mounted) return;
    widget.onCloseComplete();
  }

  Future<void> _handleMoveToSummary() async {
    if (_isClosing || _isSubmitting || !widget.showMoveToSummary) return;
    _isClosing = true;
    try {
      HapticFeedback.selectionClick();
    } catch (_) {}
    // Phase 1 of Move to Summary (§6): 0–180ms Y-axis collapse + scrim fade
    _controller.reverseDuration = const Duration(milliseconds: 180);
    await _controller.reverse();
    if (!mounted) return;
    if (widget.onMoveToSummaryCollapsed != null) {
      widget.onMoveToSummaryCollapsed!();
    } else {
      widget.onCloseComplete();
    }
  }

  Future<void> _handleStartPressed() async {
    if (_isClosing || _isSubmitting) return;
    try {
      HapticFeedback.mediumImpact();
    } catch (_) {}
    setState(() {
      _isSubmitting = true;
      _errorMessage = null;
    });

    try {
      final String? error = await widget.onStartNewCycle();
      if (!mounted) return;
      if (error != null && error.trim().isNotEmpty) {
        setState(() {
          _isSubmitting = false;
          _errorMessage = error.trim();
        });
      } else {
        setState(() {
          _isSubmitting = false;
        });
      }
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isSubmitting = false;
        _errorMessage =
            'Unable to start a new clinical cycle right now. Your data has been preserved.';
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final MediaQueryData mq = MediaQuery.of(context);
    final double screenWidth = mq.size.width;
    final double safeHeight =
        math.max(1.0, mq.size.height - mq.padding.top - mq.padding.bottom);

    final double maxHudWidth = math.max(
      1.0,
      math.min(420.0, math.min(screenWidth * 0.90, screenWidth - 32.0)),
    );
    final double maxHudHeight = math.max(1.0, safeHeight - 32.0);

    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (bool didPop, Object? _) {
        if (didPop) return;
        _dismiss();
      },
      child: Material(
        type: MaterialType.transparency,
        child: Stack(
          fit: StackFit.expand,
          children: <Widget>[
            // Scrim (#080B10 at 0.58 opacity); tap dismisses when not submitting
            AnimatedBuilder(
              animation: _scrimOpacity,
              builder: (BuildContext context, _) {
                return GestureDetector(
                  key: const Key('neo_confirmation_scrim'),
                  behavior: HitTestBehavior.opaque,
                  onTap: _isSubmitting ? null : _dismiss,
                  child: ColoredBox(
                    color: NeoCycleHudPalette.bgObsidian.withValues(
                      alpha: 0.58 * _scrimOpacity.value,
                    ),
                  ),
                );
              },
            ),

            // Centered compact Obsidian Glass modal with symmetric Y-axis ClipRect+Align reveal
            SafeArea(
              child: Center(
                child: ConstrainedBox(
                  constraints: BoxConstraints(
                    maxWidth: maxHudWidth,
                    maxHeight: maxHudHeight,
                  ),
                  child: AnimatedBuilder(
                    animation: _heightFactor,
                    builder: (BuildContext context, Widget? child) {
                      final double factor = _heightFactor.value.clamp(0.0, 1.0);
                      return ClipRect(
                        key: const Key('neo_confirmation_clip_reveal'),
                        child: Align(
                          alignment: Alignment.center,
                          heightFactor: math.max(0.001, factor),
                          child: Opacity(
                            opacity: (factor * 1.4).clamp(0.0, 1.0),
                            child: child,
                          ),
                        ),
                      );
                    },
                    child: _buildGlassCard(maxHudWidth),
                  ),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildGlassCard(double width) {
    return Container(
      key: const Key('neo_confirmation_glass_shell'),
      width: width,
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(18.0),
        boxShadow: <BoxShadow>[
          BoxShadow(
            color: Colors.black.withValues(alpha: 0.65),
            blurRadius: 30.0,
            offset: const Offset(0.0, 12.0),
          ),
          BoxShadow(
            color: NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.14),
            blurRadius: 22.0,
          ),
        ],
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(18.0),
        child: BackdropFilter(
          filter: ui.ImageFilter.blur(sigmaX: 18.0, sigmaY: 18.0),
          child: Container(
            decoration: BoxDecoration(
              color: NeoCycleHudPalette.bgObsidian.withValues(alpha: 0.86),
              borderRadius: BorderRadius.circular(18.0),
              border: Border.all(
                color: NeoCycleHudPalette.borderSubtle,
                width: 1.0,
              ),
            ),
            child: Stack(
              children: <Widget>[
                // Soft glowing top cyan edge (2px)
                Positioned(
                  top: 0.0,
                  left: 14.0,
                  right: 14.0,
                  child: IgnorePointer(
                    child: Container(
                      height: 2.0,
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          colors: <Color>[
                            NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.05),
                            NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.85),
                            NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.05),
                          ],
                        ),
                        boxShadow: <BoxShadow>[
                          BoxShadow(
                            color: NeoCycleHudPalette.cyanAccent
                                .withValues(alpha: 0.45),
                            blurRadius: 10.0,
                          ),
                        ],
                      ),
                    ),
                  ),
                ),

                // Soft glowing bottom cyan edge (2px)
                Positioned(
                  bottom: 0.0,
                  left: 14.0,
                  right: 14.0,
                  child: IgnorePointer(
                    child: Container(
                      height: 2.0,
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          colors: <Color>[
                            NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.05),
                            NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.85),
                            NeoCycleHudPalette.cyanAccent.withValues(alpha: 0.05),
                          ],
                        ),
                        boxShadow: <BoxShadow>[
                          BoxShadow(
                            color: NeoCycleHudPalette.cyanAccent
                                .withValues(alpha: 0.45),
                            blurRadius: 10.0,
                          ),
                        ],
                      ),
                    ),
                  ),
                ),

                // Scroll-safe compact content (handles landscape / large text cleanly)
                SingleChildScrollView(
                  physics: const ClampingScrollPhysics(),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: <Widget>[
                      // Header: AEGIS // NEW CYCLE + Start New Cycle? + circular ×
                      Padding(
                        padding: const EdgeInsets.fromLTRB(20.0, 18.0, 12.0, 14.0),
                        child: Row(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: <Widget>[
                            const Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                mainAxisSize: MainAxisSize.min,
                                children: <Widget>[
                                  Text(
                                    'AEGIS // NEW CYCLE',
                                    style: TextStyle(
                                      fontFamily: 'monospace',
                                      fontSize: 11.0,
                                      fontWeight: FontWeight.w500,
                                      letterSpacing: 1.4,
                                      color: NeoCycleHudPalette.cyanTag,
                                    ),
                                  ),
                                  SizedBox(height: 5.0),
                                  Text(
                                    'Start New Cycle?',
                                    style: TextStyle(
                                      fontSize: 22.0,
                                      fontWeight: FontWeight.w600,
                                      color: NeoCycleHudPalette.textPrimary,
                                      height: 1.18,
                                      letterSpacing: -0.2,
                                    ),
                                  ),
                                ],
                              ),
                            ),
                            const SizedBox(width: 8.0),
                            Semantics(
                              button: true,
                              label: 'Close',
                              child: GestureDetector(
                                key: const Key('neo_confirmation_close_btn'),
                                behavior: HitTestBehavior.opaque,
                                onTap: _isSubmitting ? null : _dismiss,
                                child: SizedBox(
                                  width: 44.0,
                                  height: 44.0,
                                  child: Center(
                                    child: Container(
                                      width: 32.0,
                                      height: 32.0,
                                      decoration: BoxDecoration(
                                        color: NeoCycleHudPalette.controlSurface,
                                        shape: BoxShape.circle,
                                        border: Border.all(
                                          color: NeoCycleHudPalette.borderSubtle,
                                          width: 1.0,
                                        ),
                                      ),
                                      child: Icon(
                                        Icons.close_rounded,
                                        size: 16.0,
                                        color: _isSubmitting
                                            ? NeoCycleHudPalette.textMuted
                                                .withValues(alpha: 0.4)
                                            : NeoCycleHudPalette.textMuted,
                                      ),
                                    ),
                                  ),
                                ),
                              ),
                            ),
                          ],
                        ),
                      ),

                      const Divider(
                        height: 1.0,
                        thickness: 1.0,
                        color: NeoCycleHudPalette.borderSubtle,
                      ),

                      // Body + Actions
                      Padding(
                        padding: const EdgeInsets.fromLTRB(20.0, 16.0, 20.0, 20.0),
                        child: Column(
                          mainAxisSize: MainAxisSize.min,
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          children: <Widget>[
                            const Text(
                              kNeoConfirmationBodyCopy,
                              style: TextStyle(
                                fontSize: 14.5,
                                height: 1.52,
                                color: NeoCycleHudPalette.textBody,
                              ),
                            ),

                            if (_errorMessage != null) ...<Widget>[
                              const SizedBox(height: 14.0),
                              Container(
                                key: const Key('neo_confirmation_error_banner'),
                                padding: const EdgeInsets.symmetric(
                                  horizontal: 12.0,
                                  vertical: 10.0,
                                ),
                                decoration: BoxDecoration(
                                  color: NeoCycleHudPalette.errorAccent
                                      .withValues(alpha: 0.10),
                                  borderRadius: BorderRadius.circular(10.0),
                                  border: Border.all(
                                    color: NeoCycleHudPalette.errorAccent
                                        .withValues(alpha: 0.45),
                                    width: 1.0,
                                  ),
                                ),
                                child: Text(
                                  _errorMessage!,
                                  style: const TextStyle(
                                    fontSize: 12.5,
                                    height: 1.4,
                                    color: NeoCycleHudPalette.textButtonGlass,
                                  ),
                                ),
                              ),
                            ],

                            const SizedBox(height: 20.0),

                            // Primary CTA: START NEW CYCLE (48px, radius 24, #2CE8F5)
                            GestureDetector(
                              key: const Key('neo_confirmation_start_btn'),
                              behavior: HitTestBehavior.opaque,
                              onTap: _isSubmitting ? null : _handleStartPressed,
                              child: AnimatedContainer(
                                duration: const Duration(milliseconds: 160),
                                height: 48.0,
                                decoration: BoxDecoration(
                                  color: _isSubmitting
                                      ? NeoCycleHudPalette.cyanAccent
                                          .withValues(alpha: 0.65)
                                      : NeoCycleHudPalette.cyanAccent,
                                  borderRadius: BorderRadius.circular(24.0),
                                  boxShadow: <BoxShadow>[
                                    BoxShadow(
                                      color: NeoCycleHudPalette.cyanAccent
                                          .withValues(alpha: 0.35),
                                      blurRadius: 18.0,
                                      spreadRadius: 0.5,
                                    ),
                                  ],
                                ),
                                alignment: Alignment.center,
                                child: _isSubmitting
                                    ? const SizedBox(
                                        width: 20.0,
                                        height: 20.0,
                                        child: CircularProgressIndicator(
                                          strokeWidth: 2.2,
                                          valueColor:
                                              AlwaysStoppedAnimation<Color>(
                                            NeoCycleHudPalette.bgObsidian,
                                          ),
                                        ),
                                      )
                                    : const Text(
                                        'START NEW CYCLE',
                                        maxLines: 1,
                                        softWrap: false,
                                        style: TextStyle(
                                          fontSize: 14.0,
                                          fontWeight: FontWeight.w700,
                                          letterSpacing: 0.6,
                                          color: NeoCycleHudPalette.bgObsidian,
                                        ),
                                      ),
                              ),
                            ),

                            const SizedBox(height: 10.0),

                            // Secondary row: [Move to Summary (60%) | Cancel (40%)] OR full-width [Cancel]
                            if (widget.showMoveToSummary)
                              Row(
                                children: <Widget>[
                                  Expanded(
                                    flex: 60,
                                    child: GestureDetector(
                                      key: const Key(
                                        'neo_confirmation_move_to_summary_btn',
                                      ),
                                      behavior: HitTestBehavior.opaque,
                                      onTap: _isSubmitting
                                          ? null
                                          : _handleMoveToSummary,
                                      child: Container(
                                        height: 42.0,
                                        padding: const EdgeInsets.symmetric(
                                          horizontal: 12.0,
                                        ),
                                        decoration: BoxDecoration(
                                          color:
                                              NeoCycleHudPalette.controlSurface,
                                          borderRadius:
                                              BorderRadius.circular(21.0),
                                          border: Border.all(
                                            color:
                                                NeoCycleHudPalette.borderSubtle,
                                            width: 1.0,
                                          ),
                                        ),
                                        child: Row(
                                          mainAxisAlignment:
                                              MainAxisAlignment.center,
                                          children: <Widget>[
                                            const SizedBox(
                                              width: 14.0,
                                              height: 14.0,
                                              child: CustomPaint(
                                                painter:
                                                    _DownRightArrowIconPainter(),
                                              ),
                                            ),
                                            const SizedBox(width: 6.0),
                                            Flexible(
                                              child: Text(
                                                'Move to Summary',
                                                maxLines: 1,
                                                overflow: TextOverflow.ellipsis,
                                                style: TextStyle(
                                                  fontSize: 13.0,
                                                  fontWeight: FontWeight.w500,
                                                  color: _isSubmitting
                                                      ? NeoCycleHudPalette
                                                          .textMuted
                                                      : NeoCycleHudPalette
                                                          .textButtonGlass,
                                                ),
                                              ),
                                            ),
                                          ],
                                        ),
                                      ),
                                    ),
                                  ),
                                  const SizedBox(width: 10.0),
                                  Expanded(
                                    flex: 40,
                                    child: _buildCancelButton(),
                                  ),
                                ],
                              )
                            else
                              _buildCancelButton(),
                          ],
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildCancelButton() {
    return GestureDetector(
      key: const Key('neo_confirmation_cancel_btn'),
      behavior: HitTestBehavior.opaque,
      onTap: _isSubmitting ? null : _dismiss,
      child: Container(
        height: 42.0,
        alignment: Alignment.center,
        decoration: BoxDecoration(
          color: NeoCycleHudPalette.controlSurface.withValues(alpha: 0.72),
          borderRadius: BorderRadius.circular(21.0),
          border: Border.all(
            color: NeoCycleHudPalette.borderSubtle,
            width: 1.0,
          ),
        ),
        child: const Text(
          'Cancel',
          maxLines: 1,
          softWrap: false,
          style: TextStyle(
            fontSize: 13.0,
            fontWeight: FontWeight.w500,
            color: NeoCycleHudPalette.textMuted,
          ),
        ),
      ),
    );
  }
}

/// Crisp vector down-right return arrow matching the `Move to Summary` reference.
class _DownRightArrowIconPainter extends CustomPainter {
  const _DownRightArrowIconPainter();

  @override
  void paint(Canvas canvas, Size size) {
    final Paint paint = Paint()
      ..color = NeoCycleHudPalette.textButtonGlass
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.4
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;

    final double w = size.width;
    final double h = size.height;
    final Path shaft = Path()
      ..moveTo(w * 0.22, h * 0.22)
      ..lineTo(w * 0.22, h * 0.62)
      ..quadraticBezierTo(w * 0.22, h * 0.72, w * 0.34, h * 0.72)
      ..lineTo(w * 0.80, h * 0.72);
    canvas.drawPath(shaft, paint);

    final Path head = Path()
      ..moveTo(w * 0.60, h * 0.50)
      ..lineTo(w * 0.82, h * 0.72)
      ..lineTo(w * 0.60, h * 0.92);
    canvas.drawPath(head, paint);
  }

  @override
  bool shouldRepaint(covariant _DownRightArrowIconPainter oldDelegate) => false;
}
