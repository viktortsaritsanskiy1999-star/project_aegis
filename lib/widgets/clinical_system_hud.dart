import 'dart:ui' as ui;
import 'package:flutter/material.dart';
import '../models/health_dashboard_models.dart';

/// Reusable translucent Glass Clinical HUD sheet (Spec Section 5, C4-G.3).
///
/// Design & animation guarantees:
/// - Width: `viewportWidth - 32px`, maxHeight: `60%` of viewport height, centered.
/// - Opens/closes symmetrically via `ClipRect` + `Align(heightFactor)` so inner
///   typography is NEVER squashed or distorted by `Transform.scale(scaleY)`.
/// - Optical glass effect: `BackdropFilter(sigmaX: 18, sigmaY: 18)` over `#080B10`
///   with vertical opacity gradient (`0.74` top/bottom edges -> `0.86` center),
///   `1.5px` luminous top/bottom edges in `SystemStatus` color (`#2CE8F5` at `0.35`
///   for `noData`), and `1px` `#222B38` side borders.
/// - Pinned header (`status badge`, `system name`, `44x44` close tap target with `32x32` `×` button, divider).
/// - Scrollable Neon conclusion (`15sp`, `height: 1.55`, `#EAECEF`, `20/14/20/20` padding,
///   `3px` thin scrollbar, `16px` top/bottom `ShaderMask` edge fade).
/// - Zero extra action buttons, charts, or nested recommendation cards.
class ClinicalSystemHud extends StatefulWidget {
  const ClinicalSystemHud({
    super.key,
    required this.data,
    required this.viewportSize,
    required this.axisWidthFactor,
    required this.axisOpacity,
    required this.sheetHeightFactor,
    required this.contentOpacity,
    required this.isInteractive,
    required this.onClose,
  });

  final OrganSystemDashboardData data;
  final Size viewportSize;
  final double axisWidthFactor;
  final double axisOpacity;
  final double sheetHeightFactor;
  final double contentOpacity;
  final bool isInteractive;
  final VoidCallback onClose;

  @override
  State<ClinicalSystemHud> createState() => _ClinicalSystemHudState();
}

class _ClinicalSystemHudState extends State<ClinicalSystemHud> {
  final ScrollController _scrollController = ScrollController();

  @override
  void didUpdateWidget(covariant ClinicalSystemHud oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.data.systemId != widget.data.systemId &&
        _scrollController.hasClients) {
      _scrollController.jumpTo(0.0);
    }
  }

  @override
  void dispose() {
    _scrollController.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final SystemStatus status = widget.data.status;
    final Color edgeColor = status.hudEdgeColor;
    final double edgeOpacity = status.hudEdgeOpacity;
    final double hudWidth = (widget.viewportSize.width - 32.0).clamp(240.0, 680.0);
    final double hudMaxHeight =
        (widget.viewportSize.height * 0.60).clamp(180.0, 640.0);

    final double clampedAxisWidth = widget.axisWidthFactor.clamp(0.0, 1.0);
    final double clampedAxisOpacity = widget.axisOpacity.clamp(0.0, 1.0);
    final double clampedHeightFactor = widget.sheetHeightFactor.clamp(0.0, 1.0);
    final double clampedContentOpacity = widget.contentOpacity.clamp(0.0, 1.0);

    final bool hasRealConclusion = widget.data.hasConclusion;
    final String conclusionText = widget.data.effectiveConclusion;

    return Stack(
      fit: StackFit.expand,
      children: <Widget>[
        // Tap-outside dismiss surface (only active when HUD is fully open)
        if (widget.isInteractive)
          Positioned.fill(
            child: GestureDetector(
              key: const Key('clinical_hud_outside_scrim'),
              behavior: HitTestBehavior.opaque,
              onTap: widget.onClose,
            ),
          ),

        // Phase 3a / 4b: Center horizontal luminous axis line (2px)
        if (clampedAxisOpacity > 0.001 && clampedAxisWidth > 0.001)
          IgnorePointer(
            child: Center(
              child: Opacity(
                opacity: clampedAxisOpacity,
                child: SizedBox(
                  width: hudWidth,
                  height: 12.0,
                  child: Center(
                    child: FractionallySizedBox(
                      widthFactor: clampedAxisWidth,
                      child: Container(
                        key: const Key('clinical_hud_axis_line'),
                        height: 2.0,
                        decoration: BoxDecoration(
                          color: edgeColor.withValues(alpha: 0.92),
                          borderRadius: BorderRadius.circular(1.0),
                          boxShadow: <BoxShadow>[
                            BoxShadow(
                              color: edgeColor.withValues(alpha: edgeOpacity),
                              blurRadius: 10.0,
                              spreadRadius: 1.0,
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

        // Phase 3b: Symmetric Glass HUD sheet (`ClipRect` + `Align(heightFactor)`)
        // Outer glass shell + 1.5px luminous top/bottom edges wrap the growing
        // height so the two glowing edges visibly glide outward from the center
        // axis line during expansion and converge back during collapse, while
        // inner typography stays inside `ClipRect` + `Align` with zero `scaleY`.
        if (clampedHeightFactor > 0.001)
          Center(
            child: IgnorePointer(
              ignoring: !widget.isInteractive,
              child: SizedBox(
                key: const Key('clinical_system_hud'),
                width: hudWidth,
                child: ConstrainedBox(
                  constraints: BoxConstraints(
                    maxHeight: hudMaxHeight,
                  ),
                  child: ClipRRect(
                    borderRadius: BorderRadius.circular(16.0),
                    child: BackdropFilter(
                      filter: ui.ImageFilter.blur(
                        sigmaX: 18.0,
                        sigmaY: 18.0,
                      ),
                      child: Container(
                        decoration: BoxDecoration(
                          borderRadius: BorderRadius.circular(16.0),
                          gradient: LinearGradient(
                            begin: Alignment.topCenter,
                            end: Alignment.bottomCenter,
                            colors: <Color>[
                              HealthDashboardPalette.bgPrimary
                                  .withValues(alpha: 0.74),
                              HealthDashboardPalette.bgPrimary
                                  .withValues(alpha: 0.86),
                              HealthDashboardPalette.bgPrimary
                                  .withValues(alpha: 0.86),
                              HealthDashboardPalette.bgPrimary
                                  .withValues(alpha: 0.74),
                            ],
                            stops: const <double>[0.0, 0.25, 0.75, 1.0],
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
                            // Symmetric clip reveal: zero Transform.scale(scaleY)
                            ClipRect(
                              key: const Key('clinical_hud_clip_rect'),
                              child: Align(
                                key: const Key('clinical_hud_height_align'),
                                alignment: Alignment.center,
                                widthFactor: 1.0,
                                heightFactor: clampedHeightFactor,
                                child: Opacity(
                                  key: const Key(
                                    'clinical_hud_content_opacity',
                                  ),
                                  opacity: clampedContentOpacity,
                                  child: Column(
                                    mainAxisSize: MainAxisSize.min,
                                    crossAxisAlignment:
                                        CrossAxisAlignment.stretch,
                                    children: <Widget>[
                                      // Pinned header (does not scroll)
                                      Padding(
                                        padding: const EdgeInsets.fromLTRB(
                                          20.0,
                                          18.0,
                                          10.0,
                                          12.0,
                                        ),
                                        child: Row(
                                          crossAxisAlignment:
                                              CrossAxisAlignment.start,
                                          children: <Widget>[
                                            Expanded(
                                              child: Column(
                                                crossAxisAlignment:
                                                    CrossAxisAlignment.start,
                                                mainAxisSize: MainAxisSize.min,
                                                children: <Widget>[
                                                  // Status pill tag: ● OPTIMAL / ATTENTION / PRIORITY / NO DATA
                                                  Row(
                                                    mainAxisSize:
                                                        MainAxisSize.min,
                                                    children: <Widget>[
                                                      Container(
                                                        width: 6.5,
                                                        height: 6.5,
                                                        decoration:
                                                            BoxDecoration(
                                                          color: status.color,
                                                          shape:
                                                              BoxShape.circle,
                                                          boxShadow: <BoxShadow>[
                                                            BoxShadow(
                                                              color: status.color
                                                                  .withValues(
                                                                alpha: status ==
                                                                        SystemStatus
                                                                            .noData
                                                                    ? 0.25
                                                                    : 0.65,
                                                              ),
                                                              blurRadius: 5.0,
                                                              spreadRadius: 0.5,
                                                            ),
                                                          ],
                                                        ),
                                                      ),
                                                      const SizedBox(width: 7.0),
                                                      Text(
                                                        status.badgeLabel,
                                                        key: const Key(
                                                          'clinical_hud_status_badge',
                                                        ),
                                                        maxLines: 1,
                                                        softWrap: false,
                                                        style: TextStyle(
                                                          color: status.color,
                                                          fontSize: 11.0,
                                                          fontWeight:
                                                              FontWeight.w600,
                                                          fontFamily:
                                                              'monospace',
                                                          letterSpacing: 1.2,
                                                          height: 1.1,
                                                        ),
                                                      ),
                                                    ],
                                                  ),
                                                  const SizedBox(height: 6.0),
                                                  // Anatomical System Name (22sp, w500, #FFFFFF)
                                                  Text(
                                                    widget.data.systemId
                                                        .displayName,
                                                    key: const Key(
                                                      'clinical_hud_system_title',
                                                    ),
                                                    maxLines: 1,
                                                    overflow:
                                                        TextOverflow.ellipsis,
                                                    style: const TextStyle(
                                                      color: Colors.white,
                                                      fontSize: 22.0,
                                                      fontWeight:
                                                          FontWeight.w500,
                                                      letterSpacing: 0.2,
                                                      height: 1.2,
                                                    ),
                                                  ),
                                                ],
                                              ),
                                            ),

                                            // Close button × (44x44 tap target, 32x32 visual circle)
                                            GestureDetector(
                                              key: const Key(
                                                'clinical_hud_close_button',
                                              ),
                                              behavior: HitTestBehavior.opaque,
                                              onTap: widget.onClose,
                                              child: SizedBox(
                                                width: 44.0,
                                                height: 44.0,
                                                child: Center(
                                                  child: Container(
                                                    width: 32.0,
                                                    height: 32.0,
                                                    decoration: BoxDecoration(
                                                      color: const Color(
                                                        0xFF11161F,
                                                      ),
                                                      shape: BoxShape.circle,
                                                      border: Border.all(
                                                        color:
                                                            HealthDashboardPalette
                                                                .borderSubtle,
                                                        width: 1.0,
                                                      ),
                                                    ),
                                                    alignment: Alignment.center,
                                                    child: const Icon(
                                                      Icons.close_rounded,
                                                      color:
                                                          HealthDashboardPalette
                                                              .textSecondary,
                                                      size: 17.0,
                                                    ),
                                                  ),
                                                ),
                                              ),
                                            ),
                                          ],
                                        ),
                                      ),

                                      // Subtle 1px divider
                                      const Divider(
                                        height: 1.0,
                                        thickness: 1.0,
                                        color:
                                            HealthDashboardPalette.borderSubtle,
                                      ),

                                      // Scrollable Neon conclusion with 16px edge fade & 3px scrollbar
                                      Flexible(
                                        child: ShaderMask(
                                          blendMode: BlendMode.dstIn,
                                          shaderCallback: (Rect bounds) {
                                            final double h = bounds.height;
                                            final double fadeStop = h > 40.0
                                                ? (16.0 / h).clamp(0.02, 0.18)
                                                : 0.05;
                                            return LinearGradient(
                                              begin: Alignment.topCenter,
                                              end: Alignment.bottomCenter,
                                              colors: const <Color>[
                                                Colors.transparent,
                                                Colors.white,
                                                Colors.white,
                                                Colors.transparent,
                                              ],
                                              stops: <double>[
                                                0.0,
                                                fadeStop,
                                                1.0 - fadeStop,
                                                1.0,
                                              ],
                                            ).createShader(bounds);
                                          },
                                          child: RawScrollbar(
                                            controller: _scrollController,
                                            thumbVisibility: true,
                                            thickness: 3.0,
                                            radius: const Radius.circular(2.0),
                                            thumbColor: edgeColor.withValues(
                                              alpha: 0.45,
                                            ),
                                            padding: const EdgeInsets.symmetric(
                                              vertical: 8.0,
                                              horizontal: 4.0,
                                            ),
                                            child: SingleChildScrollView(
                                              key: const Key(
                                                'clinical_hud_scroll_view',
                                              ),
                                              controller: _scrollController,
                                              physics:
                                                  const BouncingScrollPhysics(),
                                              padding:
                                                  const EdgeInsets.fromLTRB(
                                                20.0,
                                                14.0,
                                                20.0,
                                                20.0,
                                              ),
                                              child: Text(
                                                conclusionText,
                                                key: const Key(
                                                  'clinical_hud_conclusion_text',
                                                ),
                                                style: TextStyle(
                                                  color: hasRealConclusion
                                                      ? HealthDashboardPalette
                                                          .textPrimary
                                                      : HealthDashboardPalette
                                                          .textSecondary,
                                                  fontSize: 15.0,
                                                  fontWeight: FontWeight.w400,
                                                  height: 1.55,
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

                            // Top luminous 1.5px edge in status color
                            Positioned(
                              top: 0.0,
                              left: 0.0,
                              right: 0.0,
                              child: IgnorePointer(
                                child: Container(
                                  key: const Key('clinical_hud_top_edge'),
                                  height: 1.5,
                                  decoration: BoxDecoration(
                                    color: edgeColor.withValues(
                                      alpha: (edgeOpacity + 0.35)
                                          .clamp(0.0, 1.0),
                                    ),
                                    boxShadow: <BoxShadow>[
                                      BoxShadow(
                                        color: edgeColor.withValues(
                                          alpha: edgeOpacity,
                                        ),
                                        blurRadius: 10.0,
                                        spreadRadius: 1.0,
                                      ),
                                    ],
                                  ),
                                ),
                              ),
                            ),

                            // Bottom luminous 1.5px edge in status color
                            Positioned(
                              bottom: 0.0,
                              left: 0.0,
                              right: 0.0,
                              child: IgnorePointer(
                                child: Container(
                                  key: const Key(
                                    'clinical_hud_bottom_edge',
                                  ),
                                  height: 1.5,
                                  decoration: BoxDecoration(
                                    color: edgeColor.withValues(
                                      alpha: (edgeOpacity + 0.35)
                                          .clamp(0.0, 1.0),
                                    ),
                                    boxShadow: <BoxShadow>[
                                      BoxShadow(
                                        color: edgeColor.withValues(
                                          alpha: edgeOpacity,
                                        ),
                                        blurRadius: 10.0,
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
          ),
      ],
    );
  }
}
