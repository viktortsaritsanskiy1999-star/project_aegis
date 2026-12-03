import 'package:flutter/material.dart';

/// Shared Deep Obsidian / Bio-Cyan visual tokens for the redesigned AEGIS Anamnesis cards.
abstract final class AegisAnamnesisTokens {
  static const Color bgDeepObsidian = Color(0xFF070B12);
  static const Color cardSurfaceUnselected = Color(0xBF0B111A); // #0B111A @ 75%
  static const Color sectionSurface = Color(0xB3091018); // Dark glass group container
  static const Color glassSelectedStart = Color(0xD90D222B); // #0D222B @ 85%
  static const Color glassSelectedEnd = Color(0xE609131C); // #09131C @ 90%

  static const Color inputWellBg = Color(0xFF050A0F);
  static const Color inputBorderInactive = Color(0xFF182635);
  static const Color borderInactive = Color(0xFF1E2D3D);

  static const Color bioCyan = Color(0xFF00E5FF);
  static const Color secondaryCyan = Color(0xFF40F2FF);
  static const Color stepHeaderCyan = Color(0xFF5CE1E6);
  static const Color ctaGradientStart = Color(0xFF26F0FF);
  static const Color ctaGradientEnd = Color(0xFF00C4E0);

  static const Color textPrimary = Color(0xFFF2F7FA);
  static const Color textSecondary = Color(0xFF7E92A6);
  static const Color textMuted = Color(0xFF73899E);
  static const Color placeholder = Color(0xFF46586B);
  static const Color ctaDarkText = Color(0xFF041016);

  static const Color errorCoral = Color(0xFFFF5252);
  static const Color inlineErrorBorder = Color(0xFFFF6B6B);
  static const Color inlineErrorGlow = Color(0x2EFF6B6B); // #FF6B6B @ 18%
  static const Color inlineErrorBadgeText = Color(0xFFFF8A80);
  static const Color inlineErrorBadgeBg = Color(0x1FFF6B6B);
  static const Color inlineErrorBadgeBorder = Color(0x59FF6B6B);
  static const Color argonSurface = Color(0xEB081119); // #081119 @ 92%
  static const Color argonBorder = Color(0x7300E5FF); // #00E5FF @ 45%
  static const Color argonGlow = Color(0x1F00E5FF); // #00E5FF @ 12%
  static const Color argonDivider = Color(0x4000E5FF); // #00E5FF @ 25%

  static const Color saveActiveStart = Color(0xFF0E2E3A);
  static const Color saveActiveEnd = Color(0xFF091E26);
  static const Color saveActiveBorder = Color(0xCC00E5FF); // #00E5FF @ 80%
  static const Color saveActiveText = Color(0xFFE6FCFF);

  static const Color clearCoral = Color(0xFFD96B78);
  static const Color clearFlashPeakText = Color(0xFFFFD6D6);
  static const Color warningBg = Color(0x26FFB300);
  static const Color warningBorder = Color(0x99FFD740);
  static const Color warningText = Color(0xFFFFE082);

  static const Color progressTrack = Color(0xFF121E2B);

  static const double cardRadius = 16.0;
  static const double inputRadius = 10.0;
}

/// Canonical short inline validation labels shared across redesigned Anamnesis cards.
abstract final class AegisAnamnesisValidationLabels {
  static const String enterValue = 'REQUIRED // ENTER VALUE';
  static const String selectOption = 'REQUIRED // SELECT OPTION';
}

/// Compact technical inline badge (`#FF8A80`) rendered inside invalid cards/scopes.
class AnamnesisInlineValidationBadge extends StatelessWidget {
  const AnamnesisInlineValidationBadge({
    super.key,
    required this.text,
    this.badgeKey,
  });

  final String text;
  final Key? badgeKey;

  @override
  Widget build(BuildContext context) {
    return Container(
      key: badgeKey,
      padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 5),
      decoration: BoxDecoration(
        color: AegisAnamnesisTokens.inlineErrorBadgeBg,
        borderRadius: BorderRadius.circular(8),
        border: Border.all(
          color: AegisAnamnesisTokens.inlineErrorBadgeBorder,
          width: 1.0,
        ),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.center,
        children: [
          const Icon(
            Icons.error_outline_rounded,
            size: 13,
            color: AegisAnamnesisTokens.inlineErrorBadgeText,
          ),
          const SizedBox(width: 6),
          Flexible(
            child: Text(
              text,
              style: const TextStyle(
                color: AegisAnamnesisTokens.inlineErrorBadgeText,
                fontFamily: 'monospace',
                fontSize: 11,
                fontWeight: FontWeight.w700,
                letterSpacing: 0.85,
                height: 1.25,
              ),
            ),
          ),
        ],
      ),
    );
  }
}

/// Top navigation bar and thin Bio-Cyan progress indicator for Anamnesis cards 1–16
/// (excluding Page 0 Age Gate).
class AnamnesisStepHeader extends StatelessWidget {
  const AnamnesisStepHeader({
    super.key,
    required this.stepNumber,
    required this.totalSteps,
    required this.stepName,
    required this.progress,
    required this.onBack,
  });

  final int stepNumber;
  final int totalSteps;
  final String stepName;
  final double progress;
  final VoidCallback? onBack;

  static const Map<int, String> stepNamesByPage = {
    1: 'BIO PROFILE',
    2: 'DIMENSIONS',
    3: 'NICOTINE',
    4: 'ALCOHOL',
    5: 'ADDITIONAL FACTORS',
    6: 'SLEEP & RECOVERY',
    7: 'DIET & EATING',
    8: 'HYDRATION',
    9: 'GI SIGNALS',
    10: 'WORK & ROUTINE',
    11: 'PHYSICAL ACTIVITY',
    12: 'CHRONIC CONDITIONS',
    13: 'RECENT EVENTS',
    14: 'INFECTIOUS HISTORY',
    15: 'FAMILY HISTORY',
    16: 'MEDICATIONS',
  };

  static String stepNameForPage(int pageIndex) {
    return stepNamesByPage[pageIndex] ?? 'PROFILE';
  }

  static String formatStepLabel({
    required int stepNumber,
    required int totalSteps,
    required String stepName,
  }) {
    final stepPadded = stepNumber.toString().padLeft(2, '0');
    final totalPadded = totalSteps.toString().padLeft(2, '0');
    return 'STEP $stepPadded / $totalPadded :: ${stepName.toUpperCase()}';
  }

  @override
  Widget build(BuildContext context) {
    final formattedLabel = formatStepLabel(
      stepNumber: stepNumber,
      totalSteps: totalSteps,
      stepName: stepName,
    );
    final double clampedProgress = progress.clamp(0.0, 1.0);

    return Padding(
      padding: const EdgeInsets.only(top: 4, bottom: 8),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          SizedBox(
            height: 44,
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 8),
              child: Row(
                children: [
                  if (stepNumber <= 1)
                    const SizedBox(
                      key: Key('anamnesis_header_back_placeholder'),
                      width: 44,
                      height: 44,
                    )
                  else
                    SizedBox(
                      width: 44,
                      height: 44,
                      child: IconButton(
                        key: const Key('anamnesis_header_back_button'),
                        padding: EdgeInsets.zero,
                        constraints: const BoxConstraints(
                          minWidth: 44,
                          minHeight: 44,
                        ),
                        icon: Icon(
                          Icons.arrow_back_rounded,
                          color: onBack != null
                              ? AegisAnamnesisTokens.textSecondary
                              : AegisAnamnesisTokens.textSecondary
                                  .withValues(alpha: 0.35),
                          size: 22,
                        ),
                        onPressed: onBack,
                        tooltip: 'Back',
                      ),
                    ),
                  const SizedBox(width: 4),
                  Expanded(
                    child: Padding(
                      padding: const EdgeInsets.only(right: 8),
                      child: Text(
                        formattedLabel,
                        key: const Key('anamnesis_step_label'),
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: const TextStyle(
                          color: AegisAnamnesisTokens.stepHeaderCyan,
                          fontFamily: 'monospace',
                          fontSize: 12.5,
                          fontWeight: FontWeight.w600,
                          letterSpacing: 1.8,
                        ),
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 10),
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 16),
            child: Semantics(
              label: 'Step progress',
              value: '${(clampedProgress * 100).round()}%',
              child: Container(
                key: const Key('anamnesis_step_progress_bar'),
                height: 4,
                decoration: BoxDecoration(
                  color: AegisAnamnesisTokens.progressTrack,
                  borderRadius: BorderRadius.circular(2),
                ),
                alignment: Alignment.centerLeft,
                child: FractionallySizedBox(
                  widthFactor: clampedProgress,
                  heightFactor: 1.0,
                  child: Container(
                    key: const Key('anamnesis_step_progress_fill'),
                    decoration: BoxDecoration(
                      color: AegisAnamnesisTokens.bioCyan,
                      borderRadius: BorderRadius.circular(2),
                      boxShadow: [
                        BoxShadow(
                          color: AegisAnamnesisTokens.bioCyan
                              .withValues(alpha: 0.55),
                          blurRadius: 8,
                          spreadRadius: 0,
                        ),
                      ],
                    ),
                  ),
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }
}

/// Scrollable obsidian card body container with soft vertical fade mask,
/// optional pinned bottom action bar inside [SafeArea], and keyboard safety.
class AnamnesisObsidianStepContainer extends StatelessWidget {
  const AnamnesisObsidianStepContainer({
    super.key,
    required this.title,
    required this.subtitle,
    required this.children,
    this.bottomBar,
    this.headerBanner,
    this.headerBannerVisible = false,
  });

  final String title;
  final String subtitle;
  final List<Widget> children;
  final Widget? bottomBar;
  final Widget? headerBanner;
  final bool headerBannerVisible;

  @override
  Widget build(BuildContext context) {
    return Stack(
      fit: StackFit.expand,
      children: [
        Positioned.fill(
          child: IgnorePointer(
            child: Align(
              alignment: const Alignment(0, -0.35),
              child: Container(
                width: 280,
                height: 280,
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  gradient: RadialGradient(
                    colors: [
                      const Color(0xFF003B4D).withValues(alpha: 0.14),
                      const Color(0xFF003B4D).withValues(alpha: 0.0),
                    ],
                  ),
                ),
              ),
            ),
          ),
        ),
        Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Expanded(
              child: ShaderMask(
                key: const Key('anamnesis_scroll_fade_mask'),
                blendMode: BlendMode.dstIn,
                shaderCallback: (bounds) => const LinearGradient(
                  begin: Alignment.topCenter,
                  end: Alignment.bottomCenter,
                  colors: [
                    Colors.transparent,
                    Colors.black,
                    Colors.black,
                    Colors.transparent,
                  ],
                  stops: [0.0, 0.04, 0.96, 1.0],
                ).createShader(bounds),
                child: SingleChildScrollView(
                  padding: EdgeInsets.fromLTRB(
                    24,
                    22,
                    24,
                    bottomBar != null
                        ? 32
                        : MediaQuery.of(context).viewInsets.bottom + 28,
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      Text(
                        title,
                        textAlign: TextAlign.center,
                        style: const TextStyle(
                          color: AegisAnamnesisTokens.textPrimary,
                          fontSize: 26,
                          fontWeight: FontWeight.w600,
                          letterSpacing: -0.3,
                          height: 1.2,
                        ),
                      ),
                      const SizedBox(height: 10),
                      Text(
                        subtitle,
                        textAlign: TextAlign.center,
                        style: const TextStyle(
                          color: AegisAnamnesisTokens.textSecondary,
                          fontSize: 14.5,
                          fontWeight: FontWeight.w400,
                          height: 1.4,
                        ),
                      ),
                      if (headerBanner != null) ...[
                        headerBanner!,
                        AnimatedContainer(
                          duration: const Duration(milliseconds: 240),
                          curve: Curves.easeOutCubic,
                          height: headerBannerVisible ? 0 : 24,
                        ),
                      ] else
                        const SizedBox(height: 24),
                      ...children,
                    ],
                  ),
                ),
              ),
            ),
            if (bottomBar != null)
              Padding(
                padding: const EdgeInsets.fromLTRB(24, 12, 24, 16),
                child: bottomBar!,
              ),
          ],
        ),
      ],
    );
  }
}

/// Shared decorated Obsidian surface frame with optional one-shot coral flash
/// on initial error appearance (`#FF6B6B`, peak 52% opacity / 20 px blur over 280 ms,
/// settling to calm static 18% opacity / 10 px blur) and 200 ms reset on clear.
class AnamnesisErrorFrame extends StatefulWidget {
  const AnamnesisErrorFrame({
    super.key,
    required this.child,
    this.hasError = false,
    this.flashOnError = true,
    this.surfaceColor = AegisAnamnesisTokens.sectionSurface,
    this.errorSurfaceColor,
    this.inactiveBorderColor = AegisAnamnesisTokens.borderInactive,
    this.inactiveBorderWidth = 1.0,
    this.borderRadius = AegisAnamnesisTokens.cardRadius,
    this.padding = EdgeInsets.zero,
    this.normalBoxShadow = const [],
  });

  final Widget child;
  final bool hasError;
  final bool flashOnError;
  final Color? surfaceColor;
  final Color? errorSurfaceColor;
  final Color inactiveBorderColor;
  final double inactiveBorderWidth;
  final double borderRadius;
  final EdgeInsetsGeometry padding;
  final List<BoxShadow> normalBoxShadow;

  @override
  State<AnamnesisErrorFrame> createState() => _AnamnesisErrorFrameState();
}

class _AnamnesisErrorFrameState extends State<AnamnesisErrorFrame>
    with SingleTickerProviderStateMixin {
  late final AnimationController _flashController;
  late final Animation<double> _flashCurve;

  @override
  void initState() {
    super.initState();
    _flashController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 280),
    );
    _flashCurve = CurvedAnimation(
      parent: _flashController,
      curve: Curves.easeOutCubic,
    );
    if (widget.hasError && widget.flashOnError) {
      _flashController.value = 1.0;
      _flashController.reverse(from: 1.0);
    }
  }

  @override
  void didUpdateWidget(covariant AnamnesisErrorFrame oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.hasError && !oldWidget.hasError) {
      if (widget.flashOnError) {
        _flashController.reverse(from: 1.0);
      }
    } else if (!widget.hasError && oldWidget.hasError) {
      _flashController.stop();
      _flashController.value = 0.0;
    }
  }

  @override
  void dispose() {
    _flashController.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AnimatedBuilder(
      animation: _flashCurve,
      builder: (context, child) {
        final double flash = widget.hasError && widget.flashOnError
            ? _flashCurve.value
            : 0.0;
        final double glowOpacity = 0.18 + (0.34 * flash); // 0.52 peak -> 0.18 calm
        final double glowBlur = 10.0 + (10.0 * flash); // 20.0 peak -> 10.0 calm
        final double glowSpread = 1.5 * flash;

        return AnimatedContainer(
          duration: const Duration(milliseconds: 200),
          curve: Curves.easeOutCubic,
          padding: widget.padding,
          decoration: BoxDecoration(
            color: widget.hasError
                ? (widget.errorSurfaceColor ?? widget.surfaceColor)
                : widget.surfaceColor,
            borderRadius: BorderRadius.circular(widget.borderRadius),
            border: Border.all(
              color: widget.hasError
                  ? AegisAnamnesisTokens.inlineErrorBorder
                  : widget.inactiveBorderColor,
              width: widget.hasError ? 1.2 : widget.inactiveBorderWidth,
            ),
            boxShadow: widget.hasError
                ? [
                    BoxShadow(
                      color: flash > 0.001
                          ? AegisAnamnesisTokens.inlineErrorBorder
                              .withValues(alpha: glowOpacity)
                          : AegisAnamnesisTokens.inlineErrorGlow,
                      blurRadius: glowBlur,
                      spreadRadius: glowSpread,
                    ),
                  ]
                : widget.normalBoxShadow,
          ),
          child: child,
        );
      },
      child: widget.child,
    );
  }
}

/// Dark obsidian glass card wrapper with built-in animated inline error framing (`#FF6B6B`).
class AnamnesisSectionCard extends StatelessWidget {
  const AnamnesisSectionCard({
    super.key,
    this.title,
    this.titleColor = AegisAnamnesisTokens.textPrimary,
    required this.child,
    this.padding = const EdgeInsets.all(16),
    this.hasError = false,
    this.errorText,
    this.errorBadgeKey,
    this.flashOnError = true,
    this.autofocus = false,
  });

  final String? title;
  final Color titleColor;
  final Widget child;
  final EdgeInsetsGeometry padding;
  final bool hasError;
  final String? errorText;
  final Key? errorBadgeKey;
  final bool flashOnError;
  final bool autofocus;

  @override
  Widget build(BuildContext context) {
    final bool showBadge = hasError && errorText != null && errorText!.isNotEmpty;

    return AnamnesisErrorFrame(
      hasError: hasError,
      flashOnError: flashOnError,
      padding: padding,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          if (title != null) ...[
            Text(
              title!,
              style: TextStyle(
                color: titleColor,
                fontSize: 15.5,
                fontWeight: FontWeight.w600,
                height: 1.3,
              ),
            ),
            if (!showBadge) const SizedBox(height: 12),
          ],
          AnimatedSize(
            duration: const Duration(milliseconds: 200),
            curve: Curves.easeOutCubic,
            alignment: Alignment.topLeft,
            child: showBadge
                ? Padding(
                    padding: EdgeInsets.only(
                      top: title != null ? 8 : 0,
                      bottom: 12,
                    ),
                    child: Align(
                      alignment: Alignment.centerLeft,
                      child: AnamnesisInlineValidationBadge(
                        badgeKey: errorBadgeKey,
                        text: errorText!,
                      ),
                    ),
                  )
                : const SizedBox.shrink(),
          ),
          child,
        ],
      ),
    );
  }
}

/// Reusable inline validation scope for nested sub-sections, segmented option groups,
/// or secondary input wells inside a parent card (`16 px` radius, `#FF6B6B` 1.2 px border).
class AnamnesisInlineValidationBox extends StatelessWidget {
  const AnamnesisInlineValidationBox({
    super.key,
    required this.child,
    this.hasError = false,
    this.errorText,
    this.title,
    this.titleColor = AegisAnamnesisTokens.secondaryCyan,
    this.errorBadgeKey,
    this.padding,
    this.flashOnError = true,
  });

  final Widget child;
  final bool hasError;
  final String? errorText;
  final String? title;
  final Color titleColor;
  final Key? errorBadgeKey;
  final EdgeInsetsGeometry? padding;
  final bool flashOnError;

  @override
  Widget build(BuildContext context) {
    final bool showBadge = hasError && errorText != null && errorText!.isNotEmpty;

    return AnamnesisErrorFrame(
      hasError: hasError,
      flashOnError: flashOnError,
      surfaceColor: Colors.transparent,
      errorSurfaceColor: const Color(0x0AFF6B6B),
      inactiveBorderColor: Colors.transparent,
      padding: padding ?? (hasError ? const EdgeInsets.all(12) : EdgeInsets.zero),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          if (title != null) ...[
            Text(
              title!,
              style: TextStyle(
                color: titleColor,
                fontSize: 13.5,
                fontWeight: FontWeight.w600,
                letterSpacing: 0.4,
              ),
            ),
            if (!showBadge) const SizedBox(height: 10),
          ],
          AnimatedSize(
            duration: const Duration(milliseconds: 200),
            curve: Curves.easeOutCubic,
            alignment: Alignment.topLeft,
            child: showBadge
                ? Padding(
                    padding: EdgeInsets.only(
                      top: title != null ? 8 : 0,
                      bottom: 10,
                    ),
                    child: Align(
                      alignment: Alignment.centerLeft,
                      child: AnamnesisInlineValidationBadge(
                        badgeKey: errorBadgeKey,
                        text: errorText!,
                      ),
                    ),
                  )
                : const SizedBox.shrink(),
          ),
          child,
        ],
      ),
    );
  }
}

/// Connected Argon expandable detail sub-panel (`#081119` @ 92%, `#00E5FF` @ 45% 1px border,
/// 12% cyan glow blur 12, cyan 25% internal divider, and cold cyan `#5CE1E6` header tag).
class AnamnesisArgonSubpanel extends StatelessWidget {
  const AnamnesisArgonSubpanel({
    super.key,
    required this.headerTag,
    required this.child,
    this.padding = const EdgeInsets.all(14),
    this.showConnectorStem = true,
  });

  final String headerTag;
  final Widget child;
  final EdgeInsetsGeometry padding;
  final bool showConnectorStem;

  @override
  Widget build(BuildContext context) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        if (showConnectorStem)
          Padding(
            padding: const EdgeInsets.only(left: 20),
            child: Align(
              alignment: Alignment.centerLeft,
              child: Container(
                width: 2,
                height: 10,
                color: AegisAnamnesisTokens.argonBorder,
              ),
            ),
          ),
        Container(
          padding: padding,
          decoration: BoxDecoration(
            color: AegisAnamnesisTokens.argonSurface,
            borderRadius: BorderRadius.circular(14),
            border: Border.all(
              color: AegisAnamnesisTokens.argonBorder,
              width: 1.0,
            ),
            boxShadow: const [
              BoxShadow(
                color: AegisAnamnesisTokens.argonGlow,
                blurRadius: 12,
                spreadRadius: 0,
              ),
            ],
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(
                headerTag,
                style: const TextStyle(
                  color: AegisAnamnesisTokens.stepHeaderCyan,
                  fontFamily: 'monospace',
                  fontSize: 11,
                  fontWeight: FontWeight.w700,
                  letterSpacing: 1.2,
                ),
              ),
              const SizedBox(height: 8),
              Container(
                height: 1,
                color: AegisAnamnesisTokens.argonDivider,
              ),
              const SizedBox(height: 12),
              child,
            ],
          ),
        ),
      ],
    );
  }
}

/// Deep Obsidian compact choice chip for wrapped preset selections (volumes, tenure, durations).
class AnamnesisObsidianChip extends StatelessWidget {
  const AnamnesisObsidianChip({
    super.key,
    required this.label,
    required this.isSelected,
    required this.onTap,
    this.chipKey,
  });

  final String label;
  final bool isSelected;
  final VoidCallback onTap;
  final Key? chipKey;

  @override
  Widget build(BuildContext context) {
    return Semantics(
      button: true,
      toggled: isSelected,
      label: label,
      child: GestureDetector(
        key: chipKey,
        behavior: HitTestBehavior.opaque,
        onTap: onTap,
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 180),
          curve: Curves.easeOutCubic,
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 9),
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(10),
            color: isSelected
                ? null
                : AegisAnamnesisTokens.cardSurfaceUnselected,
            gradient: isSelected
                ? const LinearGradient(
                    begin: Alignment.topLeft,
                    end: Alignment.bottomRight,
                    colors: [
                      AegisAnamnesisTokens.glassSelectedStart,
                      AegisAnamnesisTokens.glassSelectedEnd,
                    ],
                  )
                : null,
            border: Border.all(
              color: isSelected
                  ? AegisAnamnesisTokens.bioCyan
                  : AegisAnamnesisTokens.borderInactive,
              width: isSelected ? 1.2 : 1.0,
            ),
            boxShadow: isSelected
                ? const [
                    BoxShadow(
                      color: Color(0x2600E5FF),
                      blurRadius: 10,
                      spreadRadius: 0,
                    ),
                  ]
                : const [],
          ),
          child: Text(
            label,
            style: TextStyle(
              color: isSelected
                  ? AegisAnamnesisTokens.textPrimary
                  : AegisAnamnesisTokens.textSecondary,
              fontSize: 13,
              fontWeight: isSelected ? FontWeight.w600 : FontWeight.w500,
              height: 1.2,
            ),
          ),
        ),
      ),
    );
  }
}

/// Descriptor for a single item in [AnamnesisSegmentedOptionGroup].
class AnamnesisSegmentedOption<T> {
  const AnamnesisSegmentedOption({
    required this.value,
    required this.label,
    this.leadingIcon,
    this.optionKey,
  });

  final T value;
  final String label;
  final IconData? leadingIcon;
  final Key? optionKey;
}

/// Reusable horizontal segmented choice group with Bio-Cyan selection and inline `#FF6B6B` error state.
class AnamnesisSegmentedOptionGroup<T> extends StatelessWidget {
  const AnamnesisSegmentedOptionGroup({
    super.key,
    this.title,
    required this.options,
    required this.selectedValue,
    required this.onSelected,
    this.hasError = false,
    this.errorText,
    this.errorBadgeKey,
  });

  final String? title;
  final List<AnamnesisSegmentedOption<T>> options;
  final T? selectedValue;
  final ValueChanged<T> onSelected;
  final bool hasError;
  final String? errorText;
  final Key? errorBadgeKey;

  @override
  Widget build(BuildContext context) {
    return AnamnesisSectionCard(
      title: title,
      hasError: hasError,
      errorText: errorText,
      errorBadgeKey: errorBadgeKey,
      child: Row(
        children: [
          for (int i = 0; i < options.length; i++) ...[
            if (i > 0) const SizedBox(width: 10),
            Expanded(
              child: AnamnesisObsidianOptionCard(
                cardKey: options[i].optionKey,
                label: options[i].label,
                leadingIcon: options[i].leadingIcon,
                isSelected: selectedValue == options[i].value,
                compact: true,
                onTap: () => onSelected(options[i].value),
              ),
            ),
          ],
        ],
      ),
    );
  }
}

/// Selectable 16px dark obsidian glass card with Bio-Cyan active border and soft local glow.
class AnamnesisObsidianOptionCard extends StatelessWidget {
  const AnamnesisObsidianOptionCard({
    super.key,
    required this.label,
    required this.isSelected,
    required this.onTap,
    this.cardKey,
    this.compact = false,
    this.leadingIcon,
  });

  final String label;
  final bool isSelected;
  final VoidCallback onTap;
  final Key? cardKey;
  final bool compact;
  final IconData? leadingIcon;

  @override
  Widget build(BuildContext context) {
    return Semantics(
      button: true,
      toggled: isSelected,
      label: label,
      child: GestureDetector(
        key: cardKey,
        behavior: HitTestBehavior.opaque,
        onTap: onTap,
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 200),
          curve: Curves.easeOutCubic,
          padding: EdgeInsets.symmetric(
            horizontal: compact ? 14 : 16,
            vertical: compact ? 14 : 15,
          ),
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(AegisAnamnesisTokens.cardRadius),
            color: isSelected
                ? null
                : AegisAnamnesisTokens.cardSurfaceUnselected,
            gradient: isSelected
                ? const LinearGradient(
                    begin: Alignment.topLeft,
                    end: Alignment.bottomRight,
                    colors: [
                      AegisAnamnesisTokens.glassSelectedStart,
                      AegisAnamnesisTokens.glassSelectedEnd,
                    ],
                  )
                : null,
            border: Border.all(
              color: isSelected
                  ? AegisAnamnesisTokens.bioCyan
                  : AegisAnamnesisTokens.borderInactive,
              width: isSelected ? 1.2 : 1.0,
            ),
            boxShadow: isSelected
                ? const [
                    BoxShadow(
                      color: Color(0x2E00E5FF), // #00E5FF @ 18%
                      blurRadius: 14,
                      spreadRadius: 0,
                    ),
                  ]
                : const [],
          ),
          child: Row(
            children: [
              if (leadingIcon != null) ...[
                Icon(
                  leadingIcon,
                  size: 18,
                  color: isSelected
                      ? AegisAnamnesisTokens.bioCyan
                      : AegisAnamnesisTokens.textSecondary,
                ),
                const SizedBox(width: 8),
              ],
              Expanded(
                child: Text(
                  label,
                  style: TextStyle(
                    color: isSelected
                        ? AegisAnamnesisTokens.textPrimary
                        : AegisAnamnesisTokens.textSecondary,
                    fontSize: compact ? 15 : 15.5,
                    fontWeight: isSelected ? FontWeight.w600 : FontWeight.w500,
                    height: 1.25,
                  ),
                ),
              ),
              const SizedBox(width: 10),
              AnimatedContainer(
                duration: const Duration(milliseconds: 180),
                curve: Curves.easeOutCubic,
                width: 22,
                height: 22,
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: isSelected
                      ? const Color(0x2600E5FF)
                      : Colors.transparent,
                  border: Border.all(
                    color: isSelected
                        ? AegisAnamnesisTokens.bioCyan
                        : AegisAnamnesisTokens.borderInactive,
                    width: 1.5,
                  ),
                ),
                child: isSelected
                    ? const Center(
                        child: Icon(
                          Icons.check_rounded,
                          size: 14,
                          color: Color(0xFFB8FBFF),
                        ),
                      )
                    : null,
              ),
            ],
          ),
        ),
      ),
    );
  }
}

/// Deep Input Well (`#050A0F`, radius `10`, inactive border `#182635` 1px,
/// focused bottom cyan highlight `#00E5FF` 1.5px + soft glow,
/// and coral `#FF6B6B` 1.2px error highlight + soft local glow + optional inline badge).
class AnamnesisObsidianInputWell extends StatefulWidget {
  const AnamnesisObsidianInputWell({
    super.key,
    required this.controller,
    required this.hintText,
    this.caption,
    this.keyboardType,
    this.maxLines = 1,
    this.onChanged,
    this.onSubmitted,
    this.showClearAction = false,
    this.onClear,
    this.hasError = false,
    this.errorText,
    this.errorBadgeKey,
    this.flashOnError = true,
    this.autofocus = false,
  });

  final TextEditingController controller;
  final String hintText;
  final String? caption;
  final TextInputType? keyboardType;
  final int? maxLines;
  final ValueChanged<String>? onChanged;
  final ValueChanged<String>? onSubmitted;
  final bool showClearAction;
  final VoidCallback? onClear;
  final bool hasError;
  final String? errorText;
  final Key? errorBadgeKey;
  final bool flashOnError;
  final bool autofocus;

  @override
  State<AnamnesisObsidianInputWell> createState() =>
      _AnamnesisObsidianInputWellState();
}

class _AnamnesisObsidianInputWellState
    extends State<AnamnesisObsidianInputWell> {
  final FocusNode _focusNode = FocusNode();
  bool _isFocused = false;

  @override
  void initState() {
    super.initState();
    _focusNode.addListener(_handleFocusChange);
  }

  void _handleFocusChange() {
    if (!mounted) return;
    if (_isFocused != _focusNode.hasFocus) {
      setState(() {
        _isFocused = _focusNode.hasFocus;
      });
    }
  }

  @override
  void dispose() {
    _focusNode.removeListener(_handleFocusChange);
    _focusNode.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final bool showInlineBadge = widget.hasError &&
        widget.errorText != null &&
        widget.errorText!.isNotEmpty;
    final bool isMultiline = widget.maxLines == null || widget.maxLines! > 1;
    final bool showDoneAction = isMultiline && _isFocused;

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        if (widget.caption != null) ...[
          Text(
            widget.caption!,
            style: const TextStyle(
              color: AegisAnamnesisTokens.textMuted,
              fontSize: 12,
              fontWeight: FontWeight.w600,
              letterSpacing: 0.5,
            ),
          ),
          const SizedBox(height: 8),
        ],
        AnimatedSize(
          duration: const Duration(milliseconds: 200),
          curve: Curves.easeOutCubic,
          alignment: Alignment.topLeft,
          child: showInlineBadge
              ? Padding(
                  padding: const EdgeInsets.only(bottom: 8),
                  child: Align(
                    alignment: Alignment.centerLeft,
                    child: AnamnesisInlineValidationBadge(
                      badgeKey: widget.errorBadgeKey,
                      text: widget.errorText!,
                    ),
                  ),
                )
              : const SizedBox.shrink(),
        ),
        AnamnesisErrorFrame(
          hasError: widget.hasError,
          flashOnError: widget.flashOnError,
          surfaceColor: AegisAnamnesisTokens.inputWellBg,
          inactiveBorderColor: AegisAnamnesisTokens.inputBorderInactive,
          borderRadius: AegisAnamnesisTokens.inputRadius,
          normalBoxShadow: _isFocused
              ? [
                  BoxShadow(
                    color: AegisAnamnesisTokens.bioCyan.withValues(alpha: 0.24),
                    blurRadius: 12,
                    spreadRadius: 0,
                    offset: const Offset(0, 2),
                  ),
                ]
              : const [],
          child: ClipRRect(
            borderRadius:
                BorderRadius.circular(AegisAnamnesisTokens.inputRadius - 1),
            child: Stack(
              children: [
                TextField(
                  controller: widget.controller,
                  focusNode: _focusNode,
                  autofocus: widget.autofocus,
                  keyboardType: widget.keyboardType,
                  textInputAction: isMultiline
                      ? TextInputAction.newline
                      : TextInputAction.done,
                  maxLines: widget.maxLines,
                  cursorColor: AegisAnamnesisTokens.bioCyan,
                  style: const TextStyle(
                    color: AegisAnamnesisTokens.textPrimary,
                    fontSize: 15.0,
                    fontWeight: FontWeight.w500,
                    height: 1.35,
                  ),
                  onChanged: widget.onChanged,
                  onSubmitted: (value) {
                    widget.onSubmitted?.call(value);
                    if (!isMultiline) {
                      _focusNode.unfocus();
                      FocusScope.of(context).unfocus();
                    }
                  },
                  decoration: InputDecoration(
                    hintText: widget.hintText,
                    hintStyle: const TextStyle(
                      color: AegisAnamnesisTokens.placeholder,
                      fontSize: 12.5,
                      fontWeight: FontWeight.w400,
                    ),
                    border: InputBorder.none,
                    isDense: true,
                    contentPadding: const EdgeInsets.symmetric(
                      horizontal: 14,
                      vertical: 14,
                    ),
                  ),
                ),
                Positioned(
                  left: 0,
                  right: 0,
                  bottom: 0,
                  child: AnimatedContainer(
                    duration: const Duration(milliseconds: 180),
                    curve: Curves.easeOutCubic,
                    height: (!widget.hasError && _isFocused) ? 1.5 : 0.0,
                    color: (!widget.hasError && _isFocused)
                        ? AegisAnamnesisTokens.bioCyan
                        : Colors.transparent,
                  ),
                ),
              ],
            ),
          ),
        ),
        if (widget.showClearAction || showDoneAction)
          ValueListenableBuilder<TextEditingValue>(
            valueListenable: widget.controller,
            builder: (context, value, _) {
              return Align(
                alignment: Alignment.centerRight,
                child: Wrap(
                  alignment: WrapAlignment.end,
                  crossAxisAlignment: WrapCrossAlignment.center,
                  spacing: 8,
                  runSpacing: 4,
                  children: [
                    if (widget.showClearAction)
                      AnamnesisClearFlashButton(
                        label: 'Clear text',
                        enabled: value.text.isNotEmpty,
                        onClear: () {
                          widget.controller.clear();
                          widget.onClear?.call();
                        },
                      ),
                    if (showDoneAction)
                      AnamnesisDoneKeyboardButton(
                        onPressed: () {
                          _focusNode.unfocus();
                          FocusScope.of(context).unfocus();
                        },
                      ),
                  ],
                ),
              );
            },
          ),
      ],
    );
  }
}

/// Compact Deep Obsidian / Bio-Cyan button that closes the keyboard cleanly
/// without altering field text, validation state, or container expansion.
class AnamnesisDoneKeyboardButton extends StatelessWidget {
  const AnamnesisDoneKeyboardButton({
    super.key,
    required this.onPressed,
  });

  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.only(top: 6),
      child: GestureDetector(
        behavior: HitTestBehavior.opaque,
        onTap: onPressed,
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 11, vertical: 5),
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(8),
            gradient: const LinearGradient(
              begin: Alignment.topLeft,
              end: Alignment.bottomRight,
              colors: [
                AegisAnamnesisTokens.saveActiveStart,
                AegisAnamnesisTokens.saveActiveEnd,
              ],
            ),
            border: Border.all(
              color: AegisAnamnesisTokens.bioCyan.withValues(alpha: 0.75),
              width: 1.0,
            ),
          ),
          child: const Text(
            'DONE',
            style: TextStyle(
              color: AegisAnamnesisTokens.saveActiveText,
              fontSize: 11.5,
              fontWeight: FontWeight.w700,
              letterSpacing: 0.9,
            ),
          ),
        ),
      ),
    );
  }
}

/// Reusable Clear action button (`#D96B78` resting text with zero constant glow;
/// fires a single 280 ms coral flash `#FF6B6B` @ 60% opacity / blur 20 on tap
/// while clearing data immediately without delay and ignoring empty taps).
class AnamnesisClearFlashButton extends StatefulWidget {
  const AnamnesisClearFlashButton({
    super.key,
    required this.enabled,
    required this.onClear,
    this.label = 'Clear text',
    this.hideWhenDisabled = true,
  });

  final bool enabled;
  final VoidCallback? onClear;
  final String label;
  final bool hideWhenDisabled;

  @override
  State<AnamnesisClearFlashButton> createState() =>
      _AnamnesisClearFlashButtonState();
}

class _AnamnesisClearFlashButtonState extends State<AnamnesisClearFlashButton>
    with SingleTickerProviderStateMixin {
  late final AnimationController _flashController;
  late final Animation<double> _flashCurve;

  @override
  void initState() {
    super.initState();
    _flashController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 280),
    )..addStatusListener((status) {
        if (status == AnimationStatus.dismissed && mounted) {
          setState(() {});
        }
      });
    _flashCurve = CurvedAnimation(
      parent: _flashController,
      curve: Curves.easeOutCubic,
    );
  }

  @override
  void dispose() {
    _flashController.dispose();
    super.dispose();
  }

  void _handleTap() {
    if (!widget.enabled || widget.onClear == null) return;
    widget.onClear!();
    _flashController.reverse(from: 1.0);
  }

  @override
  Widget build(BuildContext context) {
    final bool isFlashing = _flashController.isAnimating || _flashController.value > 0.0;
    if (widget.hideWhenDisabled && !widget.enabled && !isFlashing) {
      return const SizedBox.shrink();
    }

    return AnimatedBuilder(
      animation: _flashCurve,
      builder: (context, _) {
        final double flash = _flashCurve.value;
        final Color textColor = flash > 0
            ? Color.lerp(
                AegisAnamnesisTokens.clearCoral,
                AegisAnamnesisTokens.clearFlashPeakText,
                flash,
              )!
            : (widget.enabled
                ? AegisAnamnesisTokens.clearCoral
                : AegisAnamnesisTokens.placeholder);

        return Padding(
          padding: const EdgeInsets.only(top: 6),
          child: IgnorePointer(
            ignoring: !widget.enabled,
            child: GestureDetector(
              behavior: HitTestBehavior.opaque,
              onTap: widget.enabled ? _handleTap : null,
              child: Container(
                padding:
                    const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
                decoration: BoxDecoration(
                  borderRadius: BorderRadius.circular(8),
                  color: flash > 0.001
                      ? AegisAnamnesisTokens.inlineErrorBorder
                          .withValues(alpha: 0.22 * flash)
                      : Colors.transparent,
                  border: flash > 0.001
                      ? Border.all(
                          color: AegisAnamnesisTokens.inlineErrorBorder
                              .withValues(alpha: 0.65 * flash),
                          width: 1.0,
                        )
                      : null,
                  boxShadow: flash > 0.001
                      ? [
                          BoxShadow(
                            color: AegisAnamnesisTokens.inlineErrorBorder
                                .withValues(alpha: 0.60 * flash),
                            blurRadius: 20.0,
                            spreadRadius: 1.0 * flash,
                          ),
                        ]
                      : const [],
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(
                      Icons.close_rounded,
                      size: 15,
                      color: textColor,
                    ),
                    const SizedBox(width: 5),
                    Text(
                      widget.label,
                      style: TextStyle(
                        color: textColor,
                        fontSize: 12.5,
                        fontWeight: FontWeight.w500,
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
        );
      },
    );
  }
}

/// Reusable Save / Clear bar for upcoming Anamnesis cards with
/// data-valid save gating (`#0E2E3A -> #091E26`, cyan 80% 1.2px border) and flashing Clear.
class AnamnesisObsidianSaveClearRow extends StatelessWidget {
  const AnamnesisObsidianSaveClearRow({
    super.key,
    required this.saveLabel,
    required this.canSave,
    required this.onSave,
    this.showClear = false,
    this.clearLabel = 'Clear text',
    this.onClear,
  });

  final String saveLabel;
  final bool canSave;
  final VoidCallback? onSave;
  final bool showClear;
  final String clearLabel;
  final VoidCallback? onClear;

  @override
  Widget build(BuildContext context) {
    final Widget saveButton = GestureDetector(
      behavior: HitTestBehavior.opaque,
      onTap: canSave ? onSave : null,
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 180),
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 9),
        decoration: BoxDecoration(
          borderRadius: BorderRadius.circular(10),
          color: canSave ? null : AegisAnamnesisTokens.cardSurfaceUnselected,
          gradient: canSave
              ? const LinearGradient(
                  begin: Alignment.topLeft,
                  end: Alignment.bottomRight,
                  colors: [
                    AegisAnamnesisTokens.saveActiveStart,
                    AegisAnamnesisTokens.saveActiveEnd,
                  ],
                )
              : null,
          border: Border.all(
            color: canSave
                ? AegisAnamnesisTokens.saveActiveBorder
                : AegisAnamnesisTokens.borderInactive,
            width: canSave ? 1.2 : 1.0,
          ),
        ),
        child: Text(
          saveLabel,
          textAlign: TextAlign.center,
          softWrap: true,
          style: TextStyle(
            color: canSave
                ? AegisAnamnesisTokens.saveActiveText
                : AegisAnamnesisTokens.textMuted,
            fontSize: 13,
            fontWeight: FontWeight.w600,
          ),
        ),
      ),
    );

    return SizedBox(
      width: double.infinity,
      child: Wrap(
        alignment: WrapAlignment.spaceBetween,
        crossAxisAlignment: WrapCrossAlignment.center,
        spacing: 10,
        runSpacing: 8,
        children: [
          AnamnesisClearFlashButton(
            label: clearLabel,
            enabled: showClear && onClear != null,
            onClear: onClear,
          ),
          saveButton,
        ],
      ),
    );
  }
}

/// Primary Bio-Cyan CTA button shared across redesigned Anamnesis steps,
/// matching the visual parameters of the 18+ INITIALIZE PROTOCOL CTA.
class AnamnesisObsidianActionButton extends StatelessWidget {
  const AnamnesisObsidianActionButton({
    super.key,
    required this.label,
    required this.onPressed,
    this.enabled = true,
    this.isLoading = false,
    this.loadingIndicatorKey,
    this.buttonKey,
    this.trailingIcon,
    this.letterSpacing = 1.6,
  });

  final String label;
  final VoidCallback? onPressed;
  final bool enabled;
  final bool isLoading;
  final Key? loadingIndicatorKey;
  final Key? buttonKey;
  final IconData? trailingIcon;
  final double letterSpacing;

  @override
  Widget build(BuildContext context) {
    final bool active = enabled && !isLoading && onPressed != null;
    final Color foregroundColor = active
        ? AegisAnamnesisTokens.ctaDarkText
        : AegisAnamnesisTokens.textSecondary;

    return Semantics(
      button: true,
      enabled: active,
      label: label,
      child: GestureDetector(
        key: buttonKey,
        behavior: HitTestBehavior.opaque,
        onTap: active ? onPressed : null,
        child: Container(
          height: 56,
          decoration: BoxDecoration(
            borderRadius: BorderRadius.circular(28),
            color: active ? null : AegisAnamnesisTokens.borderInactive,
            gradient: active
                ? const LinearGradient(
                    begin: Alignment.topLeft,
                    end: Alignment.bottomRight,
                    colors: [
                      AegisAnamnesisTokens.ctaGradientStart,
                      AegisAnamnesisTokens.ctaGradientEnd,
                    ],
                  )
                : null,
            boxShadow: active
                ? const [
                    BoxShadow(
                      color: Color(0x5900E5FF), // #00E5FF @ 35% opacity
                      blurRadius: 16,
                      spreadRadius: 1,
                      offset: Offset.zero,
                    ),
                    BoxShadow(
                      color: Color(0x2E00E5FF), // #00E5FF @ 18% opacity
                      blurRadius: 30,
                      spreadRadius: 0,
                      offset: Offset(0, 3),
                    ),
                  ]
                : const [],
          ),
          child: Center(
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (isLoading) ...[
                  SizedBox(
                    key: loadingIndicatorKey ??
                        const Key('anamnesis_action_loading_indicator'),
                    width: 18,
                    height: 18,
                    child: CircularProgressIndicator(
                      strokeWidth: 2.2,
                      valueColor: AlwaysStoppedAnimation<Color>(foregroundColor),
                    ),
                  ),
                  const SizedBox(width: 10),
                ],
                Text(
                  label,
                  style: TextStyle(
                    color: foregroundColor,
                    fontSize: 15,
                    fontWeight: FontWeight.w700,
                    letterSpacing: letterSpacing,
                  ),
                ),
                if (!isLoading && trailingIcon != null) ...[
                  const SizedBox(width: 8),
                  Icon(
                    trailingIcon,
                    size: 18,
                    color: foregroundColor,
                  ),
                ],
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// Reusable Deep Obsidian Matryoshka expandable card with explicit checkbox toggle,
/// title re-expand trigger, collapsed summary badge, and connected Argon detail drawer.
class AnamnesisObsidianMatryoshkaCard extends StatefulWidget {
  const AnamnesisObsidianMatryoshkaCard({
    super.key,
    required this.label,
    required this.isSelected,
    required this.isExpanded,
    required this.onToggleCheckbox,
    required this.onTapTitle,
    this.checkboxKey,
    this.collapsedSummary,
    this.isSummaryIncomplete = false,
    this.editLabel = 'Edit',
    this.expandedHeaderTag = 'DETAILS',
    this.expandedChild,
  });

  final String label;
  final bool isSelected;
  final bool isExpanded;
  final VoidCallback onToggleCheckbox;
  final VoidCallback onTapTitle;
  final Key? checkboxKey;
  final String? collapsedSummary;
  final bool isSummaryIncomplete;
  final String editLabel;
  final String expandedHeaderTag;
  final Widget? expandedChild;

  @override
  State<AnamnesisObsidianMatryoshkaCard> createState() =>
      AnamnesisObsidianMatryoshkaCardState();
}

class AnamnesisObsidianMatryoshkaCardState
    extends State<AnamnesisObsidianMatryoshkaCard> {
  final GlobalKey _headerKey = GlobalKey();

  /// Context of the fixed-height parent header container (above the collapsible [AnimatedSize] drawer).
  BuildContext? get headerContext => _headerKey.currentContext;

  @override
  Widget build(BuildContext context) {
    final bool showCollapsedSummary = widget.isSelected &&
        !widget.isExpanded &&
        widget.collapsedSummary != null &&
        widget.collapsedSummary!.isNotEmpty;
    final bool showExpanded =
        widget.isSelected && widget.isExpanded && widget.expandedChild != null;

    return Padding(
      padding: const EdgeInsets.only(bottom: 10),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          AnimatedContainer(
            key: _headerKey,
            duration: const Duration(milliseconds: 180),
            curve: Curves.easeOutCubic,
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(14),
              color: widget.isSelected
                  ? null
                  : AegisAnamnesisTokens.cardSurfaceUnselected,
              gradient: widget.isSelected
                  ? const LinearGradient(
                      begin: Alignment.topLeft,
                      end: Alignment.bottomRight,
                      colors: [
                        AegisAnamnesisTokens.glassSelectedStart,
                        AegisAnamnesisTokens.glassSelectedEnd,
                      ],
                    )
                  : null,
              border: Border.all(
                color: widget.isSelected
                    ? AegisAnamnesisTokens.bioCyan
                    : AegisAnamnesisTokens.borderInactive,
                width: widget.isSelected ? 1.5 : 1.0,
              ),
              boxShadow: widget.isSelected
                  ? [
                      BoxShadow(
                        color: AegisAnamnesisTokens.bioCyan
                            .withValues(alpha: 0.14),
                        blurRadius: 12,
                        spreadRadius: 0,
                      ),
                    ]
                  : const [],
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              mainAxisSize: MainAxisSize.min,
              children: [
                Row(
                  children: [
                    Checkbox(
                      key: widget.checkboxKey,
                      value: widget.isSelected,
                      activeColor: AegisAnamnesisTokens.bioCyan,
                      checkColor: AegisAnamnesisTokens.ctaDarkText,
                      side: BorderSide(
                        color: widget.isSelected
                            ? AegisAnamnesisTokens.bioCyan
                            : AegisAnamnesisTokens.textMuted,
                        width: 1.5,
                      ),
                      onChanged: (_) => widget.onToggleCheckbox(),
                    ),
                    Expanded(
                      child: InkWell(
                        onTap: widget.onTapTitle,
                        borderRadius: BorderRadius.circular(14),
                        child: Padding(
                          padding: const EdgeInsets.fromLTRB(4, 14, 14, 14),
                          child: Row(
                            children: [
                              Expanded(
                                child: Text(
                                  widget.label,
                                  style: TextStyle(
                                    color: widget.isSelected
                                        ? AegisAnamnesisTokens.textPrimary
                                        : AegisAnamnesisTokens.textSecondary,
                                    fontSize: 14.5,
                                    fontWeight: widget.isSelected
                                        ? FontWeight.w600
                                        : FontWeight.w500,
                                  ),
                                ),
                              ),
                              if (widget.isSelected &&
                                  widget.expandedChild != null)
                                Icon(
                                  widget.isExpanded
                                      ? Icons.keyboard_arrow_up_rounded
                                      : Icons.keyboard_arrow_down_rounded,
                                  size: 20,
                                  color: AegisAnamnesisTokens.secondaryCyan,
                                ),
                            ],
                          ),
                        ),
                      ),
                    ),
                  ],
                ),
                if (showCollapsedSummary)
                  InkWell(
                    onTap: widget.onTapTitle,
                    borderRadius: const BorderRadius.vertical(
                      bottom: Radius.circular(14),
                    ),
                    child: Padding(
                      padding: const EdgeInsets.fromLTRB(48, 0, 14, 12),
                      child: Row(
                        children: [
                          if (widget.isSummaryIncomplete) ...[
                            const Icon(
                              Icons.warning_amber_rounded,
                              size: 15,
                              color: AegisAnamnesisTokens.warningText,
                            ),
                            const SizedBox(width: 6),
                          ],
                          Expanded(
                            child: Text(
                              widget.collapsedSummary!,
                              maxLines: 2,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                color: widget.isSummaryIncomplete
                                    ? AegisAnamnesisTokens.warningText
                                    : AegisAnamnesisTokens.stepHeaderCyan,
                                fontSize: 12.5,
                                fontWeight: FontWeight.w500,
                              ),
                            ),
                          ),
                          if (!widget.isSummaryIncomplete) ...[
                            const SizedBox(width: 8),
                            Row(
                              mainAxisSize: MainAxisSize.min,
                              children: [
                                const Icon(
                                  Icons.edit_outlined,
                                  size: 13,
                                  color: AegisAnamnesisTokens.textSecondary,
                                ),
                                const SizedBox(width: 4),
                                Text(
                                  widget.editLabel,
                                  style: const TextStyle(
                                    color: AegisAnamnesisTokens.textSecondary,
                                    fontSize: 12,
                                    fontWeight: FontWeight.w600,
                                  ),
                                ),
                              ],
                            ),
                          ],
                        ],
                      ),
                    ),
                  ),
              ],
            ),
          ),
          AnimatedSize(
            duration: const Duration(milliseconds: 220),
            curve: Curves.easeOutCubic,
            alignment: Alignment.topCenter,
            child: showExpanded
                ? Padding(
                    padding: const EdgeInsets.only(bottom: 4),
                    child: AnamnesisArgonSubpanel(
                      headerTag: widget.expandedHeaderTag,
                      showConnectorStem: true,
                      child: widget.expandedChild!,
                    ),
                  )
                : const SizedBox.shrink(),
          ),
        ],
      ),
    );
  }
}
