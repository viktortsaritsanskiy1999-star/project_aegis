import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../models/health_dashboard_models.dart';

/// Mandatory one-time frosted Glass Welcome HUD for Athena (C4-G.4).
///
/// Replaces the legacy `AthenaWelcomeSheet` ModalBottomSheet completely.
///
/// Choreography timeline (relative to `3100 ms` start, total `550 ms`):
/// - `0–250 ms` (`3100–3350 ms`): Full-screen `#080B10` scrim (`0.0 -> 0.45`) +
///   center `2px` cyan horizontal line stretching outward from center to edges.
/// - `150–430 ms` (`3250–3530 ms`, `280 ms` duration): Symmetric frosted glass
///   card expansion via `ClipRect` + `Align(heightFactor)` (zero `scaleY` text
///   distortion) with luminous cyan top & bottom edges gliding smoothly apart.
/// - `300–550 ms` (`3400–3650 ms`): Inner content fades in, concentric cyan
///   emblem rings pulse gently (`2400 ms` period), `HapticFeedback.lightImpact()`
///   fires, and `MEET ATHENA` becomes interactive.
///
/// Mandatory dismissal rules:
/// - Cannot be dismissed by tapping outside, swiping, or system Back (`PopScope`).
/// - Single action exit: `MEET ATHENA`.
class AthenaWelcomeHud extends StatefulWidget {
  const AthenaWelcomeHud({
    super.key,
    required this.onMeetAthena,
    this.isSubmitting = false,
    this.errorMessage,
    this.debugFixedEntranceProgress,
  });

  final VoidCallback onMeetAthena;
  final bool isSubmitting;
  final String? errorMessage;

  /// Optional fixed entrance progress (`0.0..1.0`) for deterministic frame renders
  /// and widget tests. When `null`, drives its own `550 ms` entrance controller.
  @visibleForTesting
  final double? debugFixedEntranceProgress;

  static const Duration entranceDuration = Duration(milliseconds: 550);
  static const Duration pulseDuration = Duration(milliseconds: 2400);

  static const String briefingTag = 'AEGIS // ATHENA BRIEFING';
  static const String briefingTitle = 'Clinical Map Active';
  static const String briefingBody =
      'The consilium has synthesized your vitals and reports across all eight systems. '
      'Athena has reviewed every finding and is ready to walk you through your priorities.';
  static const String meetAthenaButtonLabel = 'MEET ATHENA';

  @override
  State<AthenaWelcomeHud> createState() => _AthenaWelcomeHudState();
}

class _AthenaWelcomeHudState extends State<AthenaWelcomeHud>
    with TickerProviderStateMixin {
  late final AnimationController _entranceController;
  late final AnimationController _pulseController;
  bool _didStartEntrance = false;
  bool _didFireReadyHaptic = false;

  @override
  void initState() {
    super.initState();
    _entranceController = AnimationController(
      vsync: this,
      duration: AthenaWelcomeHud.entranceDuration,
    )..addListener(_onEntranceTick);

    _pulseController = AnimationController(
      vsync: this,
      duration: AthenaWelcomeHud.pulseDuration,
    );

    if (widget.debugFixedEntranceProgress != null) {
      _entranceController.value =
          widget.debugFixedEntranceProgress!.clamp(0.0, 1.0);
      _didStartEntrance = true;
    }
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (_didStartEntrance || widget.debugFixedEntranceProgress != null) {
      return;
    }
    _didStartEntrance = true;
    final bool reduceMotion =
        MediaQuery.maybeOf(context)?.disableAnimations ?? false;
    if (reduceMotion) {
      _entranceController.value = 1.0;
      _fireReadyHapticOnce();
    } else {
      _entranceController.forward(from: 0.0);
    }
  }

  void _onEntranceTick() {
    final double ms =
        _entranceController.value * AthenaWelcomeHud.entranceDuration.inMilliseconds;
    // Start gentle 2400 ms emblem pulse once content begins fading in (300 ms / 3400 ms total)
    if (ms >= 300.0 && !_pulseController.isAnimating) {
      final bool reduceMotion =
          MediaQuery.maybeOf(context)?.disableAnimations ?? false;
      if (!reduceMotion && widget.debugFixedEntranceProgress == null) {
        _pulseController.repeat(reverse: true);
      }
    }
    if (_entranceController.value >= 0.99) {
      _fireReadyHapticOnce();
    }
  }

  void _fireReadyHapticOnce() {
    if (_didFireReadyHaptic) return;
    _didFireReadyHaptic = true;
    try {
      HapticFeedback.lightImpact();
    } catch (_) {}
  }

  @override
  void didUpdateWidget(covariant AthenaWelcomeHud oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.debugFixedEntranceProgress != null &&
        widget.debugFixedEntranceProgress !=
            oldWidget.debugFixedEntranceProgress) {
      _entranceController.value =
          widget.debugFixedEntranceProgress!.clamp(0.0, 1.0);
    }
  }

  @override
  void dispose() {
    _entranceController.removeListener(_onEntranceTick);
    _entranceController.dispose();
    _pulseController.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final Size viewportSize = MediaQuery.sizeOf(context);
    final double cardWidth = (viewportSize.width * 0.88).clamp(280.0, 420.0);
    final double maxCardHeight = (viewportSize.height * 0.82).clamp(320.0, 620.0);

    return PopScope(
      key: const Key('athena_welcome_hud_pop_scope'),
      canPop: false,
      child: AnimatedBuilder(
        animation: Listenable.merge(<Listenable>[
          _entranceController,
          _pulseController,
        ]),
        builder: (BuildContext context, _) {
          final double progress = widget.debugFixedEntranceProgress != null
              ? widget.debugFixedEntranceProgress!.clamp(0.0, 1.0)
              : _entranceController.value;
          final double ms =
              progress * AthenaWelcomeHud.entranceDuration.inMilliseconds;

          // 0-250 ms (3100-3350 ms): Scrim 0.0 -> 0.45 & horizontal cyan line stretch
          final double scrimT = Curves.easeOut.transform(
            (ms / 250.0).clamp(0.0, 1.0),
          );
          final double scrimOpacity = 0.45 * scrimT;

          final double axisWidthFactor = Curves.easeOutCubic.transform(
            (ms / 220.0).clamp(0.0, 1.0),
          );
          final double axisOpacity = ms < 170.0
              ? Curves.easeOut.transform((ms / 110.0).clamp(0.0, 1.0))
              : (1.0 -
                      Curves.easeIn.transform(
                        ((ms - 170.0) / 140.0).clamp(0.0, 1.0),
                      ))
                  .clamp(0.0, 1.0);

          // 150-430 ms (3250-3530 ms, 280 ms): Symmetric glass expansion via ClipRect + Align
          final double sheetHeightFactor = Curves.easeOutCubic.transform(
            ((ms - 150.0) / 280.0).clamp(0.0, 1.0),
          );

          // 300-550 ms (3400-3650 ms): Inner content fade-in
          final double contentOpacity = Curves.easeOut.transform(
            ((ms - 300.0) / 250.0).clamp(0.0, 1.0),
          );

          final bool isButtonReady = progress >= 0.99 && !widget.isSubmitting;
          final double pulseValue = _pulseController.value;

          return Stack(
            key: const Key('athena_welcome_hud_root'),
            fit: StackFit.expand,
            children: <Widget>[
              // Mandatory full-screen non-dismissible scrim (#080B10, 0.45)
              Positioned.fill(
                child: GestureDetector(
                  key: const Key('athena_welcome_hud_scrim'),
                  behavior: HitTestBehavior.opaque,
                  onTap: () {},
                  onVerticalDragStart: (_) {},
                  onHorizontalDragStart: (_) {},
                  child: ColoredBox(
                    color: HealthDashboardPalette.bgPrimary
                        .withValues(alpha: scrimOpacity),
                  ),
                ),
              ),

              // 3100-3350 ms: Center 2px glowing cyan horizontal axis line
              if (axisOpacity > 0.001 && axisWidthFactor > 0.001)
                IgnorePointer(
                  child: Center(
                    child: Opacity(
                      opacity: axisOpacity,
                      child: SizedBox(
                        width: cardWidth,
                        height: 14.0,
                        child: Center(
                          child: FractionallySizedBox(
                            widthFactor: axisWidthFactor,
                            child: Container(
                              key: const Key('athena_welcome_hud_axis_line'),
                              height: 2.0,
                              decoration: BoxDecoration(
                                color: HealthDashboardPalette.accentCyan
                                    .withValues(alpha: 0.95),
                                borderRadius: BorderRadius.circular(1.0),
                                boxShadow: <BoxShadow>[
                                  BoxShadow(
                                    color: HealthDashboardPalette.accentCyan
                                        .withValues(alpha: 0.65),
                                    blurRadius: 12.0,
                                    spreadRadius: 1.5,
                                  ),
                                ],
                              ),
                            ),
                          ),
                        ),
                      ),
                    ),
                  ),
                ),

              // 3250-3550 ms: Symmetric Frosted Glass HUD Card
              if (sheetHeightFactor > 0.001)
                Center(
                  child: SizedBox(
                    key: const Key('athena_welcome_hud_card'),
                    width: cardWidth,
                    child: ConstrainedBox(
                      constraints: BoxConstraints(maxHeight: maxCardHeight),
                      child: ClipRRect(
                        borderRadius: BorderRadius.circular(18.0),
                        child: BackdropFilter(
                          filter: ui.ImageFilter.blur(
                            sigmaX: 18.0,
                            sigmaY: 18.0,
                          ),
                          child: Container(
                            decoration: BoxDecoration(
                              borderRadius: BorderRadius.circular(18.0),
                              gradient: LinearGradient(
                                begin: Alignment.topCenter,
                                end: Alignment.bottomCenter,
                                colors: <Color>[
                                  HealthDashboardPalette.bgPrimary
                                      .withValues(alpha: 0.78),
                                  HealthDashboardPalette.bgPrimary
                                      .withValues(alpha: 0.85),
                                  HealthDashboardPalette.bgPrimary
                                      .withValues(alpha: 0.85),
                                  HealthDashboardPalette.bgPrimary
                                      .withValues(alpha: 0.78),
                                ],
                                stops: const <double>[0.0, 0.24, 0.76, 1.0],
                              ),
                              border: const Border.symmetric(
                                vertical: BorderSide(
                                  color: HealthDashboardPalette.borderSubtle,
                                  width: 1.0,
                                ),
                              ),
                            ),
                            child: Stack(
                              children: <Widget>[
                                // Symmetric ClipRect + Align(heightFactor): ZERO scaleY text distortion
                                ClipRect(
                                  key: const Key('athena_welcome_hud_clip'),
                                  child: Align(
                                    key: const Key(
                                      'athena_welcome_hud_height_align',
                                    ),
                                    alignment: Alignment.center,
                                    widthFactor: 1.0,
                                    heightFactor: sheetHeightFactor,
                                    child: Opacity(
                                      key: const Key(
                                        'athena_welcome_hud_content_opacity',
                                      ),
                                      opacity: contentOpacity,
                                      child: SingleChildScrollView(
                                        physics: const ClampingScrollPhysics(),
                                        padding: const EdgeInsets.fromLTRB(
                                          24.0,
                                          28.0,
                                          24.0,
                                          26.0,
                                        ),
                                        child: Column(
                                          mainAxisSize: MainAxisSize.min,
                                          crossAxisAlignment:
                                              CrossAxisAlignment.center,
                                          children: <Widget>[
                                            // Concentric Cyan Rings Emblem (2400 ms outer ring pulse)
                                            SizedBox(
                                              key: const Key(
                                                'athena_welcome_hud_emblem',
                                              ),
                                              width: 84.0,
                                              height: 84.0,
                                              child: CustomPaint(
                                                painter:
                                                    _AthenaConcentricRingsPainter(
                                                  pulse: pulseValue,
                                                ),
                                              ),
                                            ),
                                            const SizedBox(height: 20.0),

                                            // Tag: AEGIS // ATHENA BRIEFING
                                            const Text(
                                              AthenaWelcomeHud.briefingTag,
                                              key: Key(
                                                'athena_welcome_hud_tag',
                                              ),
                                              textAlign: TextAlign.center,
                                              style: TextStyle(
                                                color: HealthDashboardPalette
                                                    .accentCyan,
                                                fontSize: 11.0,
                                                fontWeight: FontWeight.w600,
                                                fontFamily: 'monospace',
                                                letterSpacing: 1.6,
                                                height: 1.2,
                                              ),
                                            ),
                                            const SizedBox(height: 10.0),

                                            // Title: Clinical Map Active
                                            const Text(
                                              AthenaWelcomeHud.briefingTitle,
                                              key: Key(
                                                'athena_welcome_hud_title',
                                              ),
                                              textAlign: TextAlign.center,
                                              style: TextStyle(
                                                color: Colors.white,
                                                fontSize: 24.0,
                                                fontWeight: FontWeight.w600,
                                                letterSpacing: 0.2,
                                                height: 1.2,
                                              ),
                                            ),
                                            const SizedBox(height: 14.0),

                                            // Exact briefing paragraph
                                            const Text(
                                              AthenaWelcomeHud.briefingBody,
                                              key: Key(
                                                'athena_welcome_hud_body',
                                              ),
                                              textAlign: TextAlign.center,
                                              style: TextStyle(
                                                color: HealthDashboardPalette
                                                    .textPrimary,
                                                fontSize: 15.0,
                                                fontWeight: FontWeight.w400,
                                                height: 1.55,
                                              ),
                                            ),

                                            if (widget.errorMessage != null &&
                                                widget.errorMessage!
                                                    .trim()
                                                    .isNotEmpty) ...<Widget>[
                                              const SizedBox(height: 14.0),
                                              Container(
                                                key: const Key(
                                                  'athena_welcome_hud_error',
                                                ),
                                                width: double.infinity,
                                                padding:
                                                    const EdgeInsets.symmetric(
                                                  horizontal: 12.0,
                                                  vertical: 8.0,
                                                ),
                                                decoration: BoxDecoration(
                                                  color: HealthDashboardPalette
                                                      .statusPriority
                                                      .withValues(alpha: 0.14),
                                                  borderRadius:
                                                      BorderRadius.circular(
                                                    10.0,
                                                  ),
                                                  border: Border.all(
                                                    color:
                                                        HealthDashboardPalette
                                                            .statusPriority
                                                            .withValues(
                                                      alpha: 0.5,
                                                    ),
                                                  ),
                                                ),
                                                child: Text(
                                                  widget.errorMessage!,
                                                  textAlign: TextAlign.center,
                                                  style: const TextStyle(
                                                    color: Color(0xFFFFB3BC),
                                                    fontSize: 12.5,
                                                    height: 1.35,
                                                  ),
                                                ),
                                              ),
                                            ],

                                            const SizedBox(height: 24.0),

                                            // Single Action Button: MEET ATHENA (height 54px, #2CE8F5, soft glow)
                                            IgnorePointer(
                                              ignoring: !isButtonReady,
                                              child: GestureDetector(
                                                key: const Key(
                                                  'athena_welcome_meet_btn',
                                                ),
                                                behavior:
                                                    HitTestBehavior.opaque,
                                                onTap: isButtonReady
                                                    ? widget.onMeetAthena
                                                    : null,
                                                child: AnimatedOpacity(
                                                  duration: const Duration(
                                                    milliseconds: 140,
                                                  ),
                                                  opacity: widget.isSubmitting
                                                      ? 0.72
                                                      : 1.0,
                                                  child: Container(
                                                    width: double.infinity,
                                                    height: 54.0,
                                                    decoration: BoxDecoration(
                                                      gradient:
                                                          const LinearGradient(
                                                        begin:
                                                            Alignment.topCenter,
                                                        end: Alignment
                                                            .bottomCenter,
                                                        colors: <Color>[
                                                          Color(0xFF3BF0FC),
                                                          HealthDashboardPalette
                                                              .accentCyan,
                                                          Color(0xFF20DAE8),
                                                        ],
                                                      ),
                                                      borderRadius:
                                                          BorderRadius.circular(
                                                        14.0,
                                                      ),
                                                      boxShadow: <BoxShadow>[
                                                        BoxShadow(
                                                          color:
                                                              HealthDashboardPalette
                                                                  .accentCyan
                                                                  .withValues(
                                                            alpha: 0.42,
                                                          ),
                                                          blurRadius: 20.0,
                                                          spreadRadius: 1.0,
                                                        ),
                                                        BoxShadow(
                                                          color:
                                                              HealthDashboardPalette
                                                                  .accentCyan
                                                                  .withValues(
                                                            alpha: 0.16,
                                                          ),
                                                          blurRadius: 34.0,
                                                          spreadRadius: 2.0,
                                                        ),
                                                      ],
                                                    ),
                                                    alignment: Alignment.center,
                                                    child: widget.isSubmitting
                                                        ? const SizedBox(
                                                            width: 20.0,
                                                            height: 20.0,
                                                            child:
                                                                CircularProgressIndicator(
                                                              strokeWidth: 2.2,
                                                              color:
                                                                  HealthDashboardPalette
                                                                      .bgPrimary,
                                                            ),
                                                          )
                                                        : const Text(
                                                            AthenaWelcomeHud
                                                                .meetAthenaButtonLabel,
                                                            maxLines: 1,
                                                            softWrap: false,
                                                            style: TextStyle(
                                                              color:
                                                                  HealthDashboardPalette
                                                                      .bgPrimary,
                                                              fontSize: 15.0,
                                                              fontWeight:
                                                                  FontWeight
                                                                      .w700,
                                                              letterSpacing:
                                                                  1.2,
                                                              height: 1.0,
                                                            ),
                                                          ),
                                                  ),
                                                ),
                                              ),
                                            ),
                                          ],
                                        ),
                                      ),
                                    ),
                                  ),
                                ),

                                // Top luminous cyan bar (1.5px, stays glued to expanding glass top)
                                Positioned(
                                  top: 0.0,
                                  left: 0.0,
                                  right: 0.0,
                                  child: IgnorePointer(
                                    child: Container(
                                      key: const Key(
                                        'athena_welcome_hud_top_edge',
                                      ),
                                      height: 1.5,
                                      decoration: BoxDecoration(
                                        color: HealthDashboardPalette.accentCyan
                                            .withValues(alpha: 0.90),
                                        boxShadow: <BoxShadow>[
                                          BoxShadow(
                                            color: HealthDashboardPalette
                                                .accentCyan
                                                .withValues(alpha: 0.55),
                                            blurRadius: 12.0,
                                            spreadRadius: 1.0,
                                          ),
                                        ],
                                      ),
                                    ),
                                  ),
                                ),

                                // Bottom luminous cyan bar (1.5px, stays glued to expanding glass bottom)
                                Positioned(
                                  bottom: 0.0,
                                  left: 0.0,
                                  right: 0.0,
                                  child: IgnorePointer(
                                    child: Container(
                                      key: const Key(
                                        'athena_welcome_hud_bottom_edge',
                                      ),
                                      height: 1.5,
                                      decoration: BoxDecoration(
                                        color: HealthDashboardPalette.accentCyan
                                            .withValues(alpha: 0.90),
                                        boxShadow: <BoxShadow>[
                                          BoxShadow(
                                            color: HealthDashboardPalette
                                                .accentCyan
                                                .withValues(alpha: 0.55),
                                            blurRadius: 12.0,
                                            spreadRadius: 1.0,
                                          ),
                                        ],
                                      ),
                                    ),
                                  ),
                                ),
                              ],
                            ),
                          ),
                        ),
                      ),
                    ),
                  ),
                ),
            ],
          );
        },
      ),
    );
  }
}

/// CustomPainter emblem for Athena Welcome HUD: 4 concentric cyan rings
/// with soft biometric glow and a 2400 ms breathing pulse on the outer ring.
class _AthenaConcentricRingsPainter extends CustomPainter {
  const _AthenaConcentricRingsPainter({required this.pulse});

  final double pulse;

  @override
  void paint(Canvas canvas, Size size) {
    final Offset center = Offset(size.width / 2.0, size.height / 2.0);
    final double maxR = size.shortestSide / 2.0;
    const Color cyan = HealthDashboardPalette.accentCyan;
    const Color coreCyan = Color(0xFFE6FCFF);
    final double easedPulse = Curves.easeInOutSine.transform(
      pulse.clamp(0.0, 1.0),
    );

    // Subtle ambient cyan radial glow behind emblem
    final Paint ambientGlow = Paint()
      ..shader = RadialGradient(
        colors: <Color>[
          cyan.withValues(alpha: 0.22 + 0.08 * easedPulse),
          cyan.withValues(alpha: 0.05),
          Colors.transparent,
        ],
        stops: const <double>[0.0, 0.55, 1.0],
      ).createShader(Rect.fromCircle(center: center, radius: maxR));
    canvas.drawCircle(center, maxR, ambientGlow);

    // Ring 4 (outermost): gently pulses radius and alpha on 2400 ms cycle
    final double outerRadius = maxR * (0.86 + 0.08 * easedPulse);
    final double outerAlpha = 0.24 + 0.34 * easedPulse;
    canvas.drawCircle(
      center,
      outerRadius,
      Paint()
        ..color = cyan.withValues(alpha: outerAlpha * 0.65)
        ..style = PaintingStyle.stroke
        ..strokeWidth = 3.0
        ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 5.0),
    );
    canvas.drawCircle(
      center,
      outerRadius,
      Paint()
        ..color = cyan.withValues(alpha: outerAlpha)
        ..style = PaintingStyle.stroke
        ..strokeWidth = 1.2,
    );

    // Ring 3
    canvas.drawCircle(
      center,
      maxR * 0.66,
      Paint()
        ..color = cyan.withValues(alpha: 0.52)
        ..style = PaintingStyle.stroke
        ..strokeWidth = 1.35,
    );

    // Ring 2
    canvas.drawCircle(
      center,
      maxR * 0.45,
      Paint()
        ..color = cyan.withValues(alpha: 0.78)
        ..style = PaintingStyle.stroke
        ..strokeWidth = 1.6,
    );

    // Ring 1 (inner luminous ring)
    canvas.drawCircle(
      center,
      maxR * 0.25,
      Paint()
        ..color = cyan.withValues(alpha: 0.35)
        ..style = PaintingStyle.stroke
        ..strokeWidth = 3.5
        ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 4.0),
    );
    canvas.drawCircle(
      center,
      maxR * 0.25,
      Paint()
        ..color = coreCyan.withValues(alpha: 0.92)
        ..style = PaintingStyle.stroke
        ..strokeWidth = 1.6,
    );

    // Center core node
    canvas.drawCircle(
      center,
      maxR * 0.095,
      Paint()
        ..color = coreCyan
        ..style = PaintingStyle.fill,
    );
  }

  @override
  bool shouldRepaint(covariant _AthenaConcentricRingsPainter oldDelegate) {
    return oldDelegate.pulse != pulse;
  }
}
