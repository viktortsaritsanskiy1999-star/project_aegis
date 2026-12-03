import 'package:flutter/material.dart';

/// Approved Gemini Returning Cycle Banner displayed strictly on STEP 01 / 16
/// (Biological Profile) during an active returning NEO clinical cycle before
/// the user decides between `Keep & Skip to Telemetry >`, `Edit`, or `NEXT`.
class ReturningCycleBanner extends StatelessWidget {
  const ReturningCycleBanner({
    super.key,
    required this.visible,
    required this.isBusy,
    required this.onKeepAndSkip,
    required this.onEdit,
  });

  /// Controls smooth 240 ms (`Curves.easeOutCubic`) collapse via
  /// [AnimatedSize] + [AnimatedOpacity].
  final bool visible;

  /// Locks repeated taps while Keep submission / shutter transition is running.
  final bool isBusy;

  final VoidCallback onKeepAndSkip;
  final VoidCallback onEdit;

  // Approved Gemini Design Tokens (§4.3–4.6)
  static const Color surfaceBg = Color(0xFF0E131A);
  static const double surfaceOpacity = 0.92;
  static const Color cyanAccent = Color(0xFF2CE8F5);
  static const double borderOpacity = 0.45;
  static const double borderRadius = 14.0;
  static const double containerPadding = 16.0;

  static const Color titleColor = Color(0xFFFFFFFF);
  static const Color descriptionColor = Color(0xFF8A94A6);

  static const double keepFillOpacity = 0.12;
  static const double keepBorderOpacity = 0.75;
  static const double keepGlowOpacity = 0.20;
  static const double keepGlowBlurRadius = 10.0;
  static const Color keepTextColor = Color(0xFF7CEFF8);

  static const Color editFillColor = Color(0xFF141A24);
  static const Color editBorderColor = Color(0xFF222B38);
  static const Color editTextColor = Color(0xFF9AA4B5);

  static const Duration collapseDuration = Duration(milliseconds: 240);

  @override
  Widget build(BuildContext context) {
    return AnimatedSize(
      key: const Key('returning_cycle_banner_animated_size'),
      duration: collapseDuration,
      curve: Curves.easeOutCubic,
      alignment: Alignment.topCenter,
      clipBehavior: Clip.hardEdge,
      child: AnimatedOpacity(
        key: const Key('returning_cycle_banner_animated_opacity'),
        opacity: visible ? 1.0 : 0.0,
        duration: collapseDuration,
        curve: Curves.easeOutCubic,
        child: visible
            ? Padding(
                key: const Key('returning_cycle_banner_spacing'),
                padding: const EdgeInsets.only(top: 18.0, bottom: 16.0),
                child: Container(
                  key: const Key('returning_cycle_banner_container'),
                  padding: const EdgeInsets.all(containerPadding),
                  decoration: BoxDecoration(
                    color: surfaceBg.withValues(alpha: surfaceOpacity),
                    borderRadius: BorderRadius.circular(borderRadius),
                    border: Border.all(
                      color: cyanAccent.withValues(alpha: borderOpacity),
                      width: 1.0,
                    ),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    mainAxisSize: MainAxisSize.min,
                    children: <Widget>[
                      // Header Row: 8x8 cyan dot + title
                      Row(
                        children: <Widget>[
                          Container(
                            key: const Key('returning_cycle_banner_cyan_dot'),
                            width: 8.0,
                            height: 8.0,
                            decoration: const BoxDecoration(
                              color: cyanAccent,
                              shape: BoxShape.circle,
                              boxShadow: <BoxShadow>[
                                BoxShadow(
                                  color: cyanAccent,
                                  blurRadius: 6.0,
                                ),
                              ],
                            ),
                          ),
                          const SizedBox(width: 10.0),
                          const Expanded(
                            child: Text(
                              'Keep previous anamnesis?',
                              key: Key('returning_cycle_banner_title'),
                              style: TextStyle(
                                fontSize: 16.0,
                                fontWeight: FontWeight.w600,
                                color: titleColor,
                              ),
                            ),
                          ),
                        ],
                      ),

                      // Description
                      const SizedBox(height: 8.0),
                      const Text(
                        'Nothing changed? Skip all 16 steps straight to telemetry, or review your saved answers below.',
                        key: Key('returning_cycle_banner_description'),
                        style: TextStyle(
                          fontSize: 13.5,
                          height: 1.45,
                          color: descriptionColor,
                        ),
                      ),

                      // Action Buttons Row (flex 68 / 32, gap 10 px, margin top 14 px)
                      const SizedBox(height: 14.0),
                      Row(
                        children: <Widget>[
                          Expanded(
                            flex: 68,
                            child: Container(
                              height: 44.0,
                              decoration: BoxDecoration(
                                color: cyanAccent.withValues(
                                  alpha: keepFillOpacity,
                                ),
                                borderRadius: BorderRadius.circular(22.0),
                                border: Border.all(
                                  color: cyanAccent.withValues(
                                    alpha: keepBorderOpacity,
                                  ),
                                  width: 1.0,
                                ),
                                boxShadow: <BoxShadow>[
                                  BoxShadow(
                                    color: cyanAccent.withValues(
                                      alpha: keepGlowOpacity,
                                    ),
                                    blurRadius: keepGlowBlurRadius,
                                  ),
                                ],
                              ),
                              child: Material(
                                type: MaterialType.transparency,
                                child: InkWell(
                                  key: const Key('returning_cycle_keep_button'),
                                  borderRadius: BorderRadius.circular(22.0),
                                  onTap: isBusy ? null : onKeepAndSkip,
                                  child: Padding(
                                    padding: const EdgeInsets.symmetric(
                                      horizontal: 12.0,
                                    ),
                                    child: Center(
                                      child: isBusy
                                          ? const SizedBox(
                                              key: Key(
                                                'returning_cycle_keep_loading',
                                              ),
                                              width: 18.0,
                                              height: 18.0,
                                              child: CircularProgressIndicator(
                                                strokeWidth: 2.0,
                                                color: keepTextColor,
                                              ),
                                            )
                                          : const FittedBox(
                                              fit: BoxFit.scaleDown,
                                              child: Text(
                                                'Keep & Skip to Telemetry >',
                                                maxLines: 1,
                                                style: TextStyle(
                                                  fontSize: 13.5,
                                                  fontWeight: FontWeight.w600,
                                                  color: keepTextColor,
                                                ),
                                              ),
                                            ),
                                    ),
                                  ),
                                ),
                              ),
                            ),
                          ),
                          const SizedBox(width: 10.0),
                          Expanded(
                            flex: 32,
                            child: Container(
                              height: 44.0,
                              decoration: BoxDecoration(
                                color: editFillColor,
                                borderRadius: BorderRadius.circular(22.0),
                                border: Border.all(
                                  color: editBorderColor,
                                  width: 1.0,
                                ),
                              ),
                              child: Material(
                                type: MaterialType.transparency,
                                child: InkWell(
                                  key: const Key('returning_cycle_edit_button'),
                                  borderRadius: BorderRadius.circular(22.0),
                                  onTap: isBusy ? null : onEdit,
                                  child: const Center(
                                    child: FittedBox(
                                      fit: BoxFit.scaleDown,
                                      child: Text(
                                        'Edit',
                                        maxLines: 1,
                                        style: TextStyle(
                                          fontSize: 13.5,
                                          fontWeight: FontWeight.w500,
                                          color: editTextColor,
                                        ),
                                      ),
                                    ),
                                  ),
                                ),
                              ),
                            ),
                          ),
                        ],
                      ),
                    ],
                  ),
                ),
              )
            : const SizedBox.shrink(
                key: Key('returning_cycle_banner_collapsed'),
              ),
      ),
    );
  }
}
