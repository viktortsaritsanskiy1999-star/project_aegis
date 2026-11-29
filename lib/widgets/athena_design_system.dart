import 'dart:ui';
import 'package:flutter/material.dart';
import '../services/api/medical_ai_api_models.dart';

/// Unified Design System & Theme Tokens for AEGIS Athena (C4-B).
///
/// Single source of truth for Standard Athena (`#2CE8F5`) and Emergency Athena
/// (`#FF3B4E`), sharing identical geometry, spacing, and typography.
@immutable
class AthenaDesignTokens {
  // Base Colors
  static const Color scaffoldBackground = Color(0xFF080B10);
  static const Color cardSurfaceSolid = Color(0xFF0E131A);
  static const Color cardSurface = Color(0xE60E131A); // #0E131A, opacity 0.90
  static const Color interactiveSurface = Color(0xFF11161F);
  static const Color primaryText = Color(0xFFEAECEF);
  static const Color secondaryText = Color(0xFF8A94A6);
  static const Color systemHint = Color(0xFF566070);
  static const Color baseBorder = Color(0xFF222B38);
  static const Color appBarDivider = Color(0xFF1A222D);
  static const Color composerBorder = Color(0xFF263242);

  // Interactive Option Tile Colors
  static const Color optionTileBackground = Color(0xFF121822);
  static const Color optionTileStandardBorder = Color(0xFF263242);
  static const Color optionTileEmergencyBorder = Color(0xFF4A2027);

  // SOS Capsule Colors
  static const Color sosCapsuleFill = Color(0xFF1F0D12);
  static const Color sosCapsuleBorder = Color(0xFF8F1D28);

  // Standard Athena Tokens
  static const Color standardAccent = Color(0xFF2CE8F5);
  static const Color standardMutedAccent = Color(0xFF167C85);
  static const Color standardMessageBorder = Color(0xFF1B4952);

  // Emergency Athena Tokens
  static const Color emergencyAccent = Color(0xFFFF3B4E);
  static const Color emergencyMutedAccent = Color(0xFF8F1D28);
  static const Color emergencyMessageBorder = Color(0xFF5A1E26);

  // Warning / Pending Accent
  static const Color pendingAmber = Color(0xFFFFC857);

  static const List<String> monoFontFallback = <String>[
    'JetBrains Mono',
    'Roboto Mono',
    'Share Tech Mono',
    'Consolas',
    'Courier New',
    'monospace',
  ];

  static const List<String> sansFontFallback = <String>[
    'Inter',
    'Roboto',
    'Segoe UI',
    'sans-serif',
  ];

  final bool isEmergency;

  const AthenaDesignTokens({required this.isEmergency});

  static const AthenaDesignTokens standard =
      AthenaDesignTokens(isEmergency: false);
  static const AthenaDesignTokens emergency =
      AthenaDesignTokens(isEmergency: true);

  factory AthenaDesignTokens.of({required bool isEmergency}) =>
      isEmergency ? emergency : standard;

  Color get accent => isEmergency ? emergencyAccent : standardAccent;

  Color get mutedAccent =>
      isEmergency ? emergencyMutedAccent : standardMutedAccent;

  Color get messageBorder =>
      isEmergency ? emergencyMessageBorder : standardMessageBorder;

  Color get optionTileBorder =>
      isEmergency ? optionTileEmergencyBorder : optionTileStandardBorder;

  List<BoxShadow> get accentGlow => <BoxShadow>[
        BoxShadow(
          color: accent.withValues(alpha: 0.35),
          blurRadius: 14.0,
        ),
      ];

  List<BoxShadow> get hamburgerGlow => <BoxShadow>[
        BoxShadow(
          color: accent.withValues(alpha: 0.35),
          blurRadius: 8.0,
        ),
      ];

  List<BoxShadow> get messageStripGlow => <BoxShadow>[
        BoxShadow(
          color: accent.withValues(alpha: 0.35),
          blurRadius: 12.0,
        ),
      ];

  List<BoxShadow> get sendButtonGlow => <BoxShadow>[
        BoxShadow(
          color: accent.withValues(alpha: 0.45),
          blurRadius: 14.0,
          spreadRadius: 1.0,
        ),
      ];

  static TextStyle monoHeader({
    Color color = primaryText,
    double fontSize = 12.0,
    FontWeight fontWeight = FontWeight.w700,
    double letterSpacing = 1.2,
  }) {
    return TextStyle(
      fontFamily: 'JetBrains Mono',
      fontFamilyFallback: monoFontFallback,
      color: color,
      fontSize: fontSize,
      fontWeight: fontWeight,
      letterSpacing: letterSpacing,
    );
  }

  static TextStyle bodyText({
    Color color = primaryText,
    double fontSize = 15.5,
    FontWeight fontWeight = FontWeight.w400,
    double height = 1.45,
  }) {
    return TextStyle(
      fontFamily: 'Inter',
      fontFamilyFallback: sansFontFallback,
      color: color,
      fontSize: fontSize,
      fontWeight: fontWeight,
      height: height,
    );
  }

  static TextStyle technicalHint({
    Color color = secondaryText,
    double fontSize = 13.0,
    bool italic = true,
  }) {
    return TextStyle(
      fontFamily: 'Inter',
      fontFamilyFallback: sansFontFallback,
      color: color,
      fontSize: fontSize,
      fontStyle: italic ? FontStyle.italic : FontStyle.normal,
      height: 1.35,
    );
  }
}

/// Custom Hamburger button with three horizontal rounded bars of unequal length
/// and thematic glow blur 8.
class AthenaHamburgerButton extends StatelessWidget {
  final AthenaDesignTokens tokens;
  final VoidCallback onPressed;

  const AthenaHamburgerButton({
    super.key,
    required this.tokens,
    required this.onPressed,
  });

  @override
  Widget build(BuildContext context) {
    return Semantics(
      button: true,
      label: 'Your Chats',
      child: Tooltip(
        message: 'Your Chats',
        child: InkWell(
          borderRadius: BorderRadius.circular(10),
          onTap: onPressed,
          child: Container(
            width: 44,
            height: 44,
            alignment: Alignment.center,
            child: Container(
              decoration: BoxDecoration(
                boxShadow: tokens.hamburgerGlow,
              ),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  _buildBar(width: 20.0, color: tokens.accent),
                  const SizedBox(height: 4.5),
                  _buildBar(width: 14.0, color: tokens.accent),
                  const SizedBox(height: 4.5),
                  _buildBar(width: 17.0, color: tokens.accent),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildBar({required double width, required Color color}) {
    return Container(
      width: width,
      height: 2.2,
      decoration: BoxDecoration(
        color: color,
        borderRadius: BorderRadius.circular(2.0),
      ),
    );
  }
}

/// Custom painted clinical ECG pulse icon used in the SOS Capsule and
/// Emergency Drawer cards.
class AthenaEcgIcon extends StatelessWidget {
  final Color color;
  final double size;
  final double strokeWidth;

  const AthenaEcgIcon({
    super.key,
    required this.color,
    this.size = 14.0,
    this.strokeWidth = 1.6,
  });

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      width: size,
      height: size,
      child: CustomPaint(
        painter: _AthenaEcgIconPainter(
          color: color,
          strokeWidth: strokeWidth,
        ),
      ),
    );
  }
}

class _AthenaEcgIconPainter extends CustomPainter {
  final Color color;
  final double strokeWidth;

  const _AthenaEcgIconPainter({
    required this.color,
    required this.strokeWidth,
  });

  @override
  void paint(Canvas canvas, Size size) {
    final paint = Paint()
      ..color = color
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeWidth
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;

    final path = Path();
    final midY = size.height * 0.55;
    path.moveTo(0, midY);
    path.lineTo(size.width * 0.22, midY);
    path.lineTo(size.width * 0.36, size.height * 0.15);
    path.lineTo(size.width * 0.52, size.height * 0.88);
    path.lineTo(size.width * 0.68, size.height * 0.35);
    path.lineTo(size.width * 0.78, midY);
    path.lineTo(size.width, midY);

    canvas.drawPath(path, paint);
  }

  @override
  bool shouldRepaint(covariant _AthenaEcgIconPainter oldDelegate) =>
      oldDelegate.color != color || oldDelegate.strokeWidth != strokeWidth;
}

/// Mandatory right-hand AppBar SOS Capsule:
/// - Height: 30 px
/// - Horizontal padding: 10 px
/// - Radius: 15 px
/// - Fill: `#1F0D12`
/// - Border: `#8F1D28`, 1 px
/// - Crimson glow
/// - Small ECG icon + `SOS` text
class AthenaSosCapsuleButton extends StatelessWidget {
  final VoidCallback? onPressed;
  final bool isEmergencyActive;

  const AthenaSosCapsuleButton({
    super.key,
    required this.onPressed,
    this.isEmergencyActive = false,
  });

  @override
  Widget build(BuildContext context) {
    return Center(
      child: Padding(
        padding: const EdgeInsets.only(right: 12.0),
        child: Material(
          color: Colors.transparent,
          child: InkWell(
            borderRadius: BorderRadius.circular(15.0),
            onTap: onPressed,
            child: Container(
              height: 30.0,
              padding: const EdgeInsets.symmetric(horizontal: 10.0),
              decoration: BoxDecoration(
                color: AthenaDesignTokens.sosCapsuleFill,
                borderRadius: BorderRadius.circular(15.0),
                border: Border.all(
                  color: isEmergencyActive
                      ? AthenaDesignTokens.emergencyAccent
                      : AthenaDesignTokens.sosCapsuleBorder,
                  width: 1.0,
                ),
                boxShadow: <BoxShadow>[
                  BoxShadow(
                    color: AthenaDesignTokens.emergencyAccent
                        .withValues(alpha: 0.35),
                    blurRadius: 14.0,
                  ),
                ],
              ),
              child: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  const AthenaEcgIcon(
                    color: AthenaDesignTokens.emergencyAccent,
                    size: 13.0,
                    strokeWidth: 1.6,
                  ),
                  const SizedBox(width: 6.0),
                  Text(
                    'SOS',
                    style: AthenaDesignTokens.monoHeader(
                      color: AthenaDesignTokens.emergencyAccent,
                      fontSize: 11.0,
                      fontWeight: FontWeight.w700,
                      letterSpacing: 1.2,
                    ),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

/// Technical status bar directly beneath the AppBar:
/// - Bottom line `#1A222D`
/// - Thin thematic central glow
/// - Truthful connection status (`UPLINK ESTABLISHED // ...` when connected;
///   degraded/offline status when an error or offline condition is active)
/// - Font 10.5 sp, vertical padding 12 px
class AthenaUplinkStatusBar extends StatelessWidget {
  final AthenaDesignTokens tokens;
  final bool isConnected;
  final bool isReadOnly;
  final String? customStatusLabel;

  const AthenaUplinkStatusBar({
    super.key,
    required this.tokens,
    required this.isConnected,
    this.isReadOnly = false,
    this.customStatusLabel,
  });

  @override
  Widget build(BuildContext context) {
    final String statusText = customStatusLabel ??
        (!isConnected
            ? 'UPLINK DEGRADED // LOCAL VAULT TELEMETRY BUFFER'
            : (tokens.isEmergency
                ? (isReadOnly
                    ? 'UPLINK ESTABLISHED // ARCHIVED EMERGENCY LOG'
                    : 'UPLINK ESTABLISHED // EMERGENCY TRIAGE CHANNEL')
                : (isReadOnly
                    ? 'UPLINK ESTABLISHED // ARCHIVED WEEKLY LOG'
                    : 'UPLINK ESTABLISHED // CLINICAL TELEMETRY SYNC')));

    final Color dotColor = !isConnected
        ? AthenaDesignTokens.pendingAmber
        : (isReadOnly ? AthenaDesignTokens.secondaryText : tokens.accent);

    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        // Top divider with central thematic glow
        SizedBox(
          height: 2.0,
          width: double.infinity,
          child: Stack(
            alignment: Alignment.center,
            children: [
              Container(
                height: 1.0,
                width: double.infinity,
                color: AthenaDesignTokens.appBarDivider,
              ),
              FractionallySizedBox(
                widthFactor: 0.55,
                child: Container(
                  height: 1.5,
                  decoration: BoxDecoration(
                    gradient: LinearGradient(
                      colors: [
                        tokens.accent.withValues(alpha: 0.0),
                        tokens.accent.withValues(alpha: 0.75),
                        tokens.accent.withValues(alpha: 0.0),
                      ],
                    ),
                    boxShadow: <BoxShadow>[
                      BoxShadow(
                        color: tokens.accent.withValues(alpha: 0.35),
                        blurRadius: 8.0,
                      ),
                    ],
                  ),
                ),
              ),
            ],
          ),
        ),
        Container(
          width: double.infinity,
          padding: const EdgeInsets.symmetric(vertical: 12.0, horizontal: 16.0),
          decoration: const BoxDecoration(
            color: AthenaDesignTokens.scaffoldBackground,
            border: Border(
              bottom: BorderSide(
                color: AthenaDesignTokens.appBarDivider,
                width: 1.0,
              ),
            ),
          ),
          child: Row(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              Container(
                width: 5.5,
                height: 5.5,
                decoration: BoxDecoration(
                  color: dotColor,
                  shape: BoxShape.circle,
                  boxShadow: <BoxShadow>[
                    BoxShadow(
                      color: dotColor.withValues(alpha: 0.5),
                      blurRadius: 6.0,
                    ),
                  ],
                ),
              ),
              const SizedBox(width: 8.0),
              Flexible(
                child: Text(
                  statusText,
                  key: const Key('chat_uplink_status_text'),
                  overflow: TextOverflow.ellipsis,
                  textAlign: TextAlign.center,
                  style: AthenaDesignTokens.monoHeader(
                    color: !isConnected
                        ? AthenaDesignTokens.pendingAmber
                        : AthenaDesignTokens.secondaryText,
                    fontSize: 10.5,
                    fontWeight: FontWeight.w600,
                    letterSpacing: 1.2,
                  ),
                ),
              ),
            ],
          ),
        ),
      ],
    );
  }
}

/// Data model for an explicit server-provided interactive option tile.
@immutable
class AthenaOptionTileData {
  final String id;
  final String title;
  final String? description;

  const AthenaOptionTileData({
    required this.id,
    required this.title,
    this.description,
  });
}

/// Interactive Option Tile (rendered ONLY when Athena explicitly provides options):
/// - Vertical gap: 10 px
/// - Background: `#121822`
/// - Standard border: `#263242`
/// - Emergency border: `#4A2027`
/// - Radius: 10 px
/// - Horizontal padding: 16 px, vertical padding: 14 px
/// - Left: `01 //`, `02 //`, `03 //` + white semi-bold title + muted description
/// - Right: 20 px radio outline, 1.5 px stroke, thematic accent center when selected
class AthenaOptionTile extends StatelessWidget {
  final int index;
  final AthenaOptionTileData option;
  final bool isSelected;
  final AthenaDesignTokens tokens;
  final VoidCallback? onTap;

  const AthenaOptionTile({
    super.key,
    required this.index,
    required this.option,
    required this.isSelected,
    required this.tokens,
    this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final String indexPrefix = '${(index + 1).toString().padLeft(2, '0')} //';
    final Color borderColor =
        isSelected ? tokens.accent : tokens.optionTileBorder;

    return Padding(
      padding: const EdgeInsets.only(top: 10.0),
      child: Material(
        color: Colors.transparent,
        child: InkWell(
          borderRadius: BorderRadius.circular(10.0),
          onTap: onTap,
          child: Container(
            padding: const EdgeInsets.symmetric(
              horizontal: 16.0,
              vertical: 14.0,
            ),
            decoration: BoxDecoration(
              color: AthenaDesignTokens.optionTileBackground,
              borderRadius: BorderRadius.circular(10.0),
              border: Border.all(
                color: borderColor,
                width: 1.0,
              ),
            ),
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.center,
              children: [
                Text(
                  indexPrefix,
                  style: AthenaDesignTokens.monoHeader(
                    color: tokens.accent,
                    fontSize: 11.5,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 1.2,
                  ),
                ),
                const SizedBox(width: 10.0),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        option.title,
                        style: AthenaDesignTokens.bodyText(
                          color: AthenaDesignTokens.primaryText,
                          fontSize: 15.0,
                          fontWeight: FontWeight.w600,
                          height: 1.35,
                        ),
                      ),
                      if (option.description != null &&
                          option.description!.trim().isNotEmpty) ...[
                        const SizedBox(height: 3.0),
                        Text(
                          option.description!.trim(),
                          style: AthenaDesignTokens.technicalHint(
                            color: AthenaDesignTokens.secondaryText,
                            fontSize: 13.0,
                            italic: false,
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
                const SizedBox(width: 12.0),
                Container(
                  width: 20.0,
                  height: 20.0,
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    shape: BoxShape.circle,
                    border: Border.all(
                      color: isSelected
                          ? tokens.accent
                          : AthenaDesignTokens.secondaryText,
                      width: 1.5,
                    ),
                  ),
                  child: isSelected
                      ? Container(
                          width: 10.0,
                          height: 10.0,
                          decoration: BoxDecoration(
                            color: tokens.accent,
                            shape: BoxShape.circle,
                            boxShadow: tokens.hamburgerGlow,
                          ),
                        )
                      : null,
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// Unified Message Card for Standard and Emergency Athena:
/// - Horizontal margin: 16 px
/// - Inner padding: 20 px
/// - Border radius: 16 px
/// - Border: 1 px thematic color (`#1B4952` Standard / `#5A1E26` Emergency)
/// - Left vertical accent strip: 3.5 px with glow blur 12 px
/// - Header: `SENDER // ATHENA` (12 sp, accent color)
/// - 8 px spacing before main message text (15.5 sp, line height 1.45)
class AthenaMessageCard extends StatelessWidget {
  final String text;
  final bool isUser;
  final bool isPendingBubble;
  final bool isSending;
  final String pendingLabel;
  final AthenaDesignTokens tokens;
  final List<AthenaOptionTileData> options;
  final String? selectedOptionId;
  final ValueChanged<AthenaOptionTileData>? onOptionSelected;

  const AthenaMessageCard({
    super.key,
    required this.text,
    required this.isUser,
    required this.isPendingBubble,
    required this.isSending,
    required this.pendingLabel,
    required this.tokens,
    this.options = const [],
    this.selectedOptionId,
    this.onOptionSelected,
  });

  @override
  Widget build(BuildContext context) {
    final Color cardBorderColor = isPendingBubble
        ? AthenaDesignTokens.pendingAmber.withValues(alpha: 0.75)
        : (isUser ? AthenaDesignTokens.baseBorder : tokens.messageBorder);
    final Color stripColor = isPendingBubble
        ? AthenaDesignTokens.pendingAmber
        : (isUser ? tokens.mutedAccent : tokens.accent);
    final String senderHeader =
        isUser ? 'SENDER // PATIENT' : 'SENDER // ATHENA';
    final Color headerColor = isPendingBubble
        ? AthenaDesignTokens.pendingAmber
        : (isUser ? AthenaDesignTokens.secondaryText : tokens.accent);

    return Container(
      margin: const EdgeInsets.symmetric(horizontal: 16.0, vertical: 6.0),
      decoration: BoxDecoration(
        color: isUser
            ? AthenaDesignTokens.interactiveSurface.withValues(alpha: 0.92)
            : AthenaDesignTokens.cardSurface,
        borderRadius: BorderRadius.circular(16.0),
        border: Border.all(
          color: cardBorderColor,
          width: 1.0,
        ),
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(15.0),
        child: IntrinsicHeight(
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              // Left vertical accent strip 3.5 px with glow blur 12 px
              Container(
                width: 3.5,
                decoration: BoxDecoration(
                  color: stripColor,
                  boxShadow: <BoxShadow>[
                    BoxShadow(
                      color: stripColor.withValues(alpha: 0.35),
                      blurRadius: 12.0,
                    ),
                  ],
                ),
              ),
              Expanded(
                child: Padding(
                  padding: const EdgeInsets.all(20.0),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        senderHeader,
                        style: AthenaDesignTokens.monoHeader(
                          color: headerColor,
                          fontSize: 12.0,
                          fontWeight: FontWeight.w700,
                          letterSpacing: 1.2,
                        ),
                      ),
                      const SizedBox(height: 8.0),
                      Text(
                        text,
                        style: AthenaDesignTokens.bodyText(
                          color: AthenaDesignTokens.primaryText,
                          fontSize: 15.5,
                          height: 1.45,
                        ),
                      ),
                      if (!isUser && options.isNotEmpty) ...[
                        const SizedBox(height: 6.0),
                        for (int i = 0; i < options.length; i++)
                          AthenaOptionTile(
                            key: Key('chat_option_tile_${options[i].id}'),
                            index: i,
                            option: options[i],
                            isSelected: selectedOptionId == options[i].id,
                            tokens: tokens,
                            onTap: onOptionSelected != null
                                ? () => onOptionSelected!(options[i])
                                : null,
                          ),
                      ],
                      if (isPendingBubble) ...[
                        const SizedBox(height: 10.0),
                        Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            Icon(
                              isSending
                                  ? Icons.schedule_rounded
                                  : Icons.warning_amber_rounded,
                              color: AthenaDesignTokens.pendingAmber,
                              size: 13.0,
                            ),
                            const SizedBox(width: 6.0),
                            Flexible(
                              child: Text(
                                pendingLabel,
                                key: const Key('chat_pending_status_badge'),
                                style: AthenaDesignTokens.technicalHint(
                                  color: AthenaDesignTokens.pendingAmber,
                                  fontSize: 12.0,
                                  italic: true,
                                ),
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
      ),
    );
  }
}

/// Bottom Composer fixed at the bottom of the screen inside SafeArea:
/// - Horizontal margin: 16 px, vertical margin: 12 px
/// - Height: 56 px for single-line state
/// - Radius: 28 px
/// - Background: `#0E131A`
/// - Border: `#263242`
/// - Standard placeholder: `Transmit response or query...`
/// - Emergency placeholder: `Transmit emergency message...`
/// - Embedded right send button: diameter 46 px, right inset 5 px, mode accent fill,
///   glow opacity 45% / blur 14 / spread 1, arrow icon `#080B10`
class AthenaBottomComposer extends StatelessWidget {
  final TextEditingController controller;
  final AthenaDesignTokens tokens;
  final bool isSending;
  final bool isReadOnly;
  final VoidCallback onSend;

  const AthenaBottomComposer({
    super.key,
    required this.controller,
    required this.tokens,
    required this.isSending,
    required this.isReadOnly,
    required this.onSend,
  });

  @override
  Widget build(BuildContext context) {
    final bool isEnabled = !isSending && !isReadOnly;
    final String placeholder = isReadOnly
        ? 'Archived thread (read-only)...'
        : (tokens.isEmergency
            ? 'Transmit emergency message...'
            : 'Transmit response or query...');

    return SafeArea(
      top: false,
      child: Container(
        margin: const EdgeInsets.symmetric(horizontal: 16.0, vertical: 12.0),
        constraints: const BoxConstraints(minHeight: 56.0),
        decoration: BoxDecoration(
          color: AthenaDesignTokens.cardSurfaceSolid,
          borderRadius: BorderRadius.circular(28.0),
          border: Border.all(
            color: AthenaDesignTokens.composerBorder,
            width: 1.0,
          ),
        ),
        child: Row(
          crossAxisAlignment: CrossAxisAlignment.center,
          children: [
            Expanded(
              child: Padding(
                padding: const EdgeInsets.only(left: 20.0, right: 8.0),
                child: TextField(
                  key: const Key('chat_input_field'),
                  controller: controller,
                  enabled: isEnabled,
                  minLines: 1,
                  maxLines: 4,
                  textInputAction: TextInputAction.send,
                  style: AthenaDesignTokens.bodyText(
                    color: AthenaDesignTokens.primaryText,
                    fontSize: 15.0,
                    height: 1.4,
                  ),
                  decoration: InputDecoration(
                    hintText: placeholder,
                    hintMaxLines: 1,
                    hintStyle: AthenaDesignTokens.technicalHint(
                      color: AthenaDesignTokens.systemHint,
                      fontSize: 13.5,
                      italic: false,
                    ),
                    isDense: true,
                    border: InputBorder.none,
                    enabledBorder: InputBorder.none,
                    focusedBorder: InputBorder.none,
                    disabledBorder: InputBorder.none,
                    contentPadding: const EdgeInsets.symmetric(vertical: 8.0),
                  ),
                  onSubmitted: isEnabled ? (_) => onSend() : null,
                ),
              ),
            ),
            Padding(
              padding: const EdgeInsets.only(right: 5.0),
              child: Container(
                width: 46.0,
                height: 46.0,
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color:
                      isEnabled ? tokens.accent : AthenaDesignTokens.baseBorder,
                  boxShadow: isEnabled ? tokens.sendButtonGlow : null,
                ),
                child: IconButton(
                  key: const Key('chat_send_button'),
                  padding: EdgeInsets.zero,
                  constraints: const BoxConstraints.tightFor(
                    width: 46.0,
                    height: 46.0,
                  ),
                  icon: SizedBox(
                    width: 20.0,
                    height: 20.0,
                    child: CustomPaint(
                      painter: _AthenaSendArrowPainter(
                        color: isEnabled
                            ? AthenaDesignTokens.scaffoldBackground
                            : AthenaDesignTokens.systemHint,
                      ),
                    ),
                  ),
                  onPressed: isEnabled ? onSend : null,
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class _AthenaSendArrowPainter extends CustomPainter {
  final Color color;

  const _AthenaSendArrowPainter({required this.color});

  @override
  void paint(Canvas canvas, Size size) {
    final paint = Paint()
      ..color = color
      ..style = PaintingStyle.stroke
      ..strokeWidth = 2.2
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;

    final double cx = size.width * 0.5;
    final double topY = size.height * 0.2;
    final double bottomY = size.height * 0.8;
    final double wingOffset = size.width * 0.28;

    // Vertical shaft
    canvas.drawLine(Offset(cx, bottomY), Offset(cx, topY), paint);

    // Arrowhead wings
    final headPath = Path()
      ..moveTo(cx - wingOffset, topY + wingOffset)
      ..lineTo(cx, topY)
      ..lineTo(cx + wingOffset, topY + wingOffset);
    canvas.drawPath(headPath, paint);
  }

  @override
  bool shouldRepaint(covariant _AthenaSendArrowPainter oldDelegate) =>
      oldDelegate.color != color;
}

/// Final Navigation Drawer ("Your Chats" — `AEGIS // CHRONOLOGICAL LOGS`):
/// - Width ~82% of screen
/// - Obsidian background `#080B10`
/// - Backdrop black blur sigma 4
/// - Rounded right corners 20 px
/// - Thin Cyan line on top and right
/// - Main chat remains partially visible behind Drawer
class AthenaChronologicalLogsDrawer extends StatelessWidget {
  final List<AthenaChatThreadRecord> threads;
  final String? selectedChatId;
  final AthenaDailyQuotaStatusResponse? quotaStatus;
  final bool isConnected;
  final ValueChanged<String> onSelectThread;
  final VoidCallback onClose;

  const AthenaChronologicalLogsDrawer({
    super.key,
    required this.threads,
    required this.selectedChatId,
    required this.quotaStatus,
    required this.isConnected,
    required this.onSelectThread,
    required this.onClose,
  });

  static String formatWeeklyCardTitle(AthenaChatThreadRecord thread) {
    if (thread.weekNumber != null && thread.weekNumber! > 0) {
      return 'WEEK ${thread.weekNumber!.toString().padLeft(2, '0')}';
    }
    final match = RegExp(r'week[_\s-]*(\d+)', caseSensitive: false)
        .firstMatch('${thread.title} ${thread.chatId}');
    if (match != null) {
      final parsed = int.tryParse(match.group(1) ?? '');
      if (parsed != null && parsed > 0) {
        return 'WEEK ${parsed.toString().padLeft(2, '0')}';
      }
    }
    return thread.title.trim().isNotEmpty
        ? thread.title.trim().toUpperCase()
        : 'WEEK 01';
  }

  static String? formatIsoTimestampShort(String? isoUtc) {
    if (isoUtc == null || isoUtc.trim().isEmpty) return null;
    final parsed = DateTime.tryParse(isoUtc.trim());
    if (parsed == null) return null;
    final utc = parsed.toUtc();
    final yyyy = utc.year.toString().padLeft(4, '0');
    final mm = utc.month.toString().padLeft(2, '0');
    final dd = utc.day.toString().padLeft(2, '0');
    final hh = utc.hour.toString().padLeft(2, '0');
    final min = utc.minute.toString().padLeft(2, '0');
    return '$yyyy-$mm-$dd $hh:$min UTC';
  }

  @override
  Widget build(BuildContext context) {
    final emergencyThreads = threads.where((t) => t.isEmergency).toList();
    final weeklyThreads = threads.where((t) => !t.isEmergency).toList();

    return LayoutBuilder(
      builder: (context, constraints) {
        final double availableWidth = constraints.maxWidth.isFinite
            ? constraints.maxWidth
            : MediaQuery.of(context).size.width;
        final double availableHeight = constraints.maxHeight.isFinite
            ? constraints.maxHeight
            : MediaQuery.of(context).size.height;
        final double drawerWidth = availableWidth * 0.82;
        final bool isCompactHeight = availableHeight < 380.0;

        return Stack(
          key: const Key('chat_navigation_drawer_overlay'),
          children: [
        // Backdrop black blur sigma 4 keeping main chat partially visible
        Positioned.fill(
          child: GestureDetector(
            key: const Key('chat_navigation_drawer_scrim'),
            behavior: HitTestBehavior.opaque,
            onTap: onClose,
            child: BackdropFilter(
              filter: ImageFilter.blur(sigmaX: 4.0, sigmaY: 4.0),
              child: Container(
                color: Colors.black.withValues(alpha: 0.58),
              ),
            ),
          ),
        ),
        Align(
          alignment: Alignment.centerLeft,
          child: SizedBox(
            width: drawerWidth,
            height: double.infinity,
            child: Material(
              color: Colors.transparent,
              child: CustomPaint(
                foregroundPainter: const _AthenaDrawerCyanBorderPainter(),
                child: Container(
                  key: const Key('chat_navigation_drawer'),
                  decoration: BoxDecoration(
                    color: AthenaDesignTokens.scaffoldBackground,
                    borderRadius: const BorderRadius.only(
                      topRight: Radius.circular(20.0),
                      bottomRight: Radius.circular(20.0),
                    ),
                    boxShadow: <BoxShadow>[
                      BoxShadow(
                        color: AthenaDesignTokens.standardAccent
                            .withValues(alpha: 0.14),
                        blurRadius: 18.0,
                      ),
                    ],
                  ),
                  child: ClipRRect(
                    borderRadius: const BorderRadius.only(
                      topRight: Radius.circular(20.0),
                      bottomRight: Radius.circular(20.0),
                    ),
                    child: SafeArea(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      // Header
                      Padding(
                        padding: EdgeInsets.fromLTRB(
                          20.0,
                          isCompactHeight ? 10.0 : 20.0,
                          16.0,
                          isCompactHeight ? 8.0 : 16.0,
                        ),
                        child: Row(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(
                                    'AEGIS // CHRONOLOGICAL LOGS',
                                    key: const Key('chat_drawer_header_title'),
                                    style: AthenaDesignTokens.monoHeader(
                                      color: AthenaDesignTokens.standardAccent,
                                      fontSize: 12.5,
                                      fontWeight: FontWeight.w700,
                                      letterSpacing: 1.2,
                                    ),
                                  ),
                                  const SizedBox(height: 6.0),
                                  Text(
                                    'Automated system threads',
                                    key: const Key(
                                      'chat_drawer_header_subtitle',
                                    ),
                                    style: AthenaDesignTokens.technicalHint(
                                      color: AthenaDesignTokens.secondaryText,
                                      fontSize: 13.0,
                                      italic: false,
                                    ),
                                  ),
                                ],
                              ),
                            ),
                            IconButton(
                              key: const Key('chat_drawer_close_button'),
                              onPressed: onClose,
                              icon: const Icon(
                                Icons.close_rounded,
                                color: AthenaDesignTokens.secondaryText,
                                size: 20.0,
                              ),
                            ),
                          ],
                        ),
                      ),
                      Container(
                        height: 1.0,
                        width: double.infinity,
                        color: AthenaDesignTokens.appBarDivider,
                      ),
                      Expanded(
                        child: threads.isEmpty
                            ? SingleChildScrollView(
                                padding: const EdgeInsets.all(20.0),
                                child: Text(
                                  'No active system threads synced yet.',
                                  style: AthenaDesignTokens.technicalHint(
                                    color: AthenaDesignTokens.systemHint,
                                    fontSize: 13.0,
                                  ),
                                ),
                              )
                            : ListView(
                                key: const Key('chat_threads_list'),
                                padding: const EdgeInsets.symmetric(
                                  horizontal: 16.0,
                                  vertical: 16.0,
                                ),
                                children: [
                                  if (emergencyThreads.isNotEmpty) ...[
                                    Padding(
                                      padding:
                                          const EdgeInsets.only(bottom: 10.0),
                                      child: Text(
                                        'EMERGENCY CHANNEL',
                                        style: AthenaDesignTokens.monoHeader(
                                          color: AthenaDesignTokens
                                              .emergencyAccent,
                                          fontSize: 11.0,
                                          fontWeight: FontWeight.w700,
                                          letterSpacing: 1.2,
                                        ),
                                      ),
                                    ),
                                    for (final thread in emergencyThreads)
                                      _buildEmergencyThreadCard(thread),
                                    const SizedBox(height: 16.0),
                                  ],
                                  if (weeklyThreads.isNotEmpty) ...[
                                    Padding(
                                      padding:
                                          const EdgeInsets.only(bottom: 10.0),
                                      child: Text(
                                        'WEEKLY OBSERVATION THREADS',
                                        style: AthenaDesignTokens.monoHeader(
                                          color:
                                              AthenaDesignTokens.secondaryText,
                                          fontSize: 11.0,
                                          fontWeight: FontWeight.w700,
                                          letterSpacing: 1.2,
                                        ),
                                      ),
                                    ),
                                    for (final thread in weeklyThreads)
                                      _buildWeeklyThreadCard(thread),
                                  ],
                                ],
                              ),
                      ),
                      Container(
                        height: 1.0,
                        width: double.infinity,
                        color: AthenaDesignTokens.appBarDivider,
                      ),
                      Padding(
                        padding: EdgeInsets.symmetric(
                          horizontal: 20.0,
                          vertical: isCompactHeight ? 8.0 : 14.0,
                        ),
                        child: Row(
                          children: [
                            Container(
                              width: 6.0,
                              height: 6.0,
                              decoration: BoxDecoration(
                                shape: BoxShape.circle,
                                color: isConnected
                                    ? AthenaDesignTokens.standardAccent
                                    : AthenaDesignTokens.pendingAmber,
                              ),
                            ),
                            const SizedBox(width: 8.0),
                            Expanded(
                              child: Text(
                                isConnected
                                    ? 'CONNECTED // AEGIS HEALTH NETWORK'
                                    : 'OFFLINE // LOCAL VAULT CACHE',
                                key: const Key('chat_drawer_footer_text'),
                                overflow: TextOverflow.ellipsis,
                                style: AthenaDesignTokens.monoHeader(
                                  color: AthenaDesignTokens.secondaryText,
                                  fontSize: 10.5,
                                  fontWeight: FontWeight.w600,
                                  letterSpacing: 1.2,
                                ),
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
          ),
        ),
      ),
    ),
  ],
);
      },
    );
  }

  Widget _buildEmergencyThreadCard(AthenaChatThreadRecord thread) {
    final bool isSelected = thread.chatId == selectedChatId;
    final bool isArchived = thread.isArchivedReadOnly;
    final String statusText =
        isArchived ? 'CLOSED · READ-ONLY' : 'ACTIVE EPISODE';
    final String? createdLabel = formatIsoTimestampShort(thread.createdAtUtc);
    final String? archivedLabel = formatIsoTimestampShort(thread.archivedAtUtc);

    return Padding(
      padding: const EdgeInsets.only(bottom: 10.0),
      child: InkWell(
        key: Key('chat_thread_item_${thread.chatId}'),
        borderRadius: BorderRadius.circular(14.0),
        onTap: () => onSelectThread(thread.chatId),
        child: Container(
          padding: const EdgeInsets.all(14.0),
          decoration: BoxDecoration(
            color: AthenaDesignTokens.sosCapsuleFill.withValues(
              alpha: isArchived ? 0.55 : 0.92,
            ),
            borderRadius: BorderRadius.circular(14.0),
            border: Border.all(
              color: isSelected || !isArchived
                  ? AthenaDesignTokens.emergencyAccent
                  : AthenaDesignTokens.emergencyMessageBorder,
              width: isSelected ? 1.4 : 1.0,
            ),
            boxShadow: !isArchived
                ? <BoxShadow>[
                    BoxShadow(
                      color: AthenaDesignTokens.emergencyAccent
                          .withValues(alpha: 0.28),
                      blurRadius: 12.0,
                    ),
                  ]
                : null,
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  const AthenaEcgIcon(
                    color: AthenaDesignTokens.emergencyAccent,
                    size: 15.0,
                    strokeWidth: 1.8,
                  ),
                  const SizedBox(width: 8.0),
                  Expanded(
                    child: Text(
                      'EMERGENCY // ACUTE TRIAGE',
                      style: AthenaDesignTokens.monoHeader(
                        color: AthenaDesignTokens.primaryText,
                        fontSize: 12.0,
                        fontWeight: FontWeight.w700,
                        letterSpacing: 1.2,
                      ),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 8.0),
              Row(
                children: [
                  Container(
                    padding: const EdgeInsets.symmetric(
                      horizontal: 8.0,
                      vertical: 3.0,
                    ),
                    decoration: BoxDecoration(
                      color: isArchived
                          ? AthenaDesignTokens.baseBorder
                          : AthenaDesignTokens.emergencyAccent
                              .withValues(alpha: 0.2),
                      borderRadius: BorderRadius.circular(6.0),
                      border: Border.all(
                        color: isArchived
                            ? AthenaDesignTokens.systemHint
                            : AthenaDesignTokens.emergencyAccent,
                        width: 1.0,
                      ),
                    ),
                    child: Text(
                      statusText,
                      style: AthenaDesignTokens.monoHeader(
                        color: isArchived
                            ? AthenaDesignTokens.secondaryText
                            : AthenaDesignTokens.emergencyAccent,
                        fontSize: 10.0,
                        fontWeight: FontWeight.w700,
                        letterSpacing: 1.1,
                      ),
                    ),
                  ),
                  if (thread.episodeId != null &&
                      thread.episodeId!.trim().isNotEmpty) ...[
                    const SizedBox(width: 8.0),
                    Flexible(
                      child: Text(
                        'ID: ${thread.episodeId}',
                        overflow: TextOverflow.ellipsis,
                        style: AthenaDesignTokens.monoHeader(
                          color: AthenaDesignTokens.secondaryText,
                          fontSize: 10.0,
                          fontWeight: FontWeight.w500,
                        ),
                      ),
                    ),
                  ],
                ],
              ),
              if (createdLabel != null || archivedLabel != null) ...[
                const SizedBox(height: 6.0),
                Text(
                  archivedLabel != null
                      ? 'Resolved: $archivedLabel'
                      : 'Opened: $createdLabel',
                  style: AthenaDesignTokens.technicalHint(
                    color: AthenaDesignTokens.secondaryText,
                    fontSize: 11.5,
                    italic: false,
                  ),
                ),
              ],
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildWeeklyThreadCard(AthenaChatThreadRecord thread) {
    final bool isSelected = thread.chatId == selectedChatId;
    final bool isArchived = thread.isArchivedReadOnly;
    final bool isActiveWeekly = !isArchived;
    final String weekLabel = formatWeeklyCardTitle(thread);
    final String? createdLabel = formatIsoTimestampShort(thread.createdAtUtc);

    return Padding(
      padding: const EdgeInsets.only(bottom: 10.0),
      child: InkWell(
        key: Key('chat_thread_item_${thread.chatId}'),
        borderRadius: BorderRadius.circular(14.0),
        onTap: () => onSelectThread(thread.chatId),
        child: Container(
          padding: const EdgeInsets.all(14.0),
          decoration: BoxDecoration(
            color: isArchived
                ? AthenaDesignTokens.cardSurfaceSolid.withValues(alpha: 0.55)
                : AthenaDesignTokens.cardSurface,
            borderRadius: BorderRadius.circular(14.0),
            border: Border.all(
              color: isActiveWeekly
                  ? AthenaDesignTokens.standardAccent
                  : (isSelected
                      ? AthenaDesignTokens.secondaryText
                      : AthenaDesignTokens.baseBorder),
              width: (isActiveWeekly || isSelected) ? 1.2 : 1.0,
            ),
            boxShadow: isActiveWeekly
                ? <BoxShadow>[
                    BoxShadow(
                      color: AthenaDesignTokens.standardAccent
                          .withValues(alpha: 0.25),
                      blurRadius: 12.0,
                    ),
                  ]
                : null,
          ),
          child: Row(
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      weekLabel,
                      style: AthenaDesignTokens.monoHeader(
                        color: isArchived
                            ? AthenaDesignTokens.secondaryText
                            : AthenaDesignTokens.primaryText,
                        fontSize: 12.5,
                        fontWeight: FontWeight.w700,
                        letterSpacing: 1.2,
                      ),
                    ),
                    const SizedBox(height: 4.0),
                    Text(
                      isArchived
                          ? 'Archived thread · Read-only'
                          : (createdLabel ?? 'Active weekly observation'),
                      style: AthenaDesignTokens.technicalHint(
                        color: isArchived
                            ? AthenaDesignTokens.systemHint
                            : AthenaDesignTokens.secondaryText,
                        fontSize: 12.0,
                        italic: false,
                      ),
                    ),
                  ],
                ),
              ),
              const SizedBox(width: 8.0),
              Container(
                padding: const EdgeInsets.symmetric(
                  horizontal: 8.0,
                  vertical: 3.5,
                ),
                decoration: BoxDecoration(
                  color: isActiveWeekly
                      ? AthenaDesignTokens.standardAccent
                          .withValues(alpha: 0.16)
                      : AthenaDesignTokens.interactiveSurface,
                  borderRadius: BorderRadius.circular(8.0),
                  border: Border.all(
                    color: isActiveWeekly
                        ? AthenaDesignTokens.standardAccent
                        : AthenaDesignTokens.baseBorder,
                    width: 1.0,
                  ),
                ),
                child: Text(
                  isActiveWeekly ? 'ACTIVE' : 'READ-ONLY',
                  style: AthenaDesignTokens.monoHeader(
                    color: isActiveWeekly
                        ? AthenaDesignTokens.standardAccent
                        : AthenaDesignTokens.systemHint,
                    fontSize: 10.0,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 1.1,
                  ),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

class _AthenaDrawerCyanBorderPainter extends CustomPainter {
  const _AthenaDrawerCyanBorderPainter();

  @override
  void paint(Canvas canvas, Size size) {
    const double radius = 20.0;
    final cyanPaint = Paint()
      ..color = AthenaDesignTokens.standardAccent.withValues(alpha: 0.65)
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.0;

    final path = Path()
      ..moveTo(0, 0.5)
      ..lineTo(size.width - radius, 0.5)
      ..arcToPoint(
        Offset(size.width - 0.5, radius),
        radius: const Radius.circular(radius),
      )
      ..lineTo(size.width - 0.5, size.height - radius)
      ..arcToPoint(
        Offset(size.width - radius, size.height - 0.5),
        radius: const Radius.circular(radius),
      );

    canvas.drawPath(path, cyanPaint);
  }

  @override
  bool shouldRepaint(covariant _AthenaDrawerCyanBorderPainter oldDelegate) =>
      false;
}

/// Manual SOS Confirmation Dialog (C4-B clinical HUD visual shell):
/// - Black 65% opacity overlay + Blur sigma 5
/// - Dark Obsidian surface `#0E131A`
/// - Crimson border `#5A1E26`
/// - Glowing left accent strip
/// - Heading: `PRIORITY OVERRIDE // EMERGENCY CHANNEL`
/// - Exact warning text required by specification
/// - Full-width primary button: `I UNDERSTAND — ENTER CHAT` (Crimson fill, dark text)
/// - Full-width secondary button: `CANCEL` (Dark fill, border `#263242`)
class AthenaManualSosDialog extends StatelessWidget {
  final VoidCallback onConfirm;
  final VoidCallback onCancel;

  static const String exactWarningText =
      'This channel is strictly reserved for genuine acute physical or psychological distress. '
      'Please do not trigger it casually or for testing—use it only if you truly feel unwell and need immediate assistance.';

  const AthenaManualSosDialog({
    super.key,
    required this.onConfirm,
    required this.onCancel,
  });

  @override
  Widget build(BuildContext context) {
    return BackdropFilter(
      filter: ImageFilter.blur(sigmaX: 5.0, sigmaY: 5.0),
      child: Dialog(
        key: const Key('chat_manual_sos_dialog'),
        backgroundColor: Colors.transparent,
        elevation: 0,
        insetPadding: const EdgeInsets.symmetric(
          horizontal: 20.0,
          vertical: 24.0,
        ),
        child: Container(
          constraints: const BoxConstraints(maxWidth: 420.0),
          decoration: BoxDecoration(
            color: AthenaDesignTokens.cardSurfaceSolid,
            borderRadius: BorderRadius.circular(16.0),
            border: Border.all(
              color: AthenaDesignTokens.emergencyMessageBorder,
              width: 1.0,
            ),
            boxShadow: <BoxShadow>[
              BoxShadow(
                color:
                    AthenaDesignTokens.emergencyAccent.withValues(alpha: 0.25),
                blurRadius: 24.0,
              ),
            ],
          ),
          child: ClipRRect(
            borderRadius: BorderRadius.circular(15.0),
            child: Stack(
              children: [
                // Glowing left Crimson accent strip
                Positioned(
                  left: 0,
                  top: 0,
                  bottom: 0,
                  width: 4.0,
                  child: Container(
                    decoration: BoxDecoration(
                      color: AthenaDesignTokens.emergencyAccent,
                      boxShadow: <BoxShadow>[
                        BoxShadow(
                          color: AthenaDesignTokens.emergencyAccent
                              .withValues(alpha: 0.45),
                          blurRadius: 12.0,
                        ),
                      ],
                    ),
                  ),
                ),
                Padding(
                  padding: const EdgeInsets.only(left: 4.0),
                  child: SingleChildScrollView(
                    padding: const EdgeInsets.all(22.0),
                    child: Column(
                      mainAxisSize: MainAxisSize.min,
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          children: [
                            const AthenaEcgIcon(
                              color: AthenaDesignTokens.emergencyAccent,
                              size: 18.0,
                              strokeWidth: 1.8,
                            ),
                            const SizedBox(width: 10.0),
                            Expanded(
                              child: Text(
                                'PRIORITY OVERRIDE // EMERGENCY CHANNEL',
                                key: const Key('chat_manual_sos_title_text'),
                                style: AthenaDesignTokens.monoHeader(
                                  color: AthenaDesignTokens.emergencyAccent,
                                  fontSize: 12.0,
                                  fontWeight: FontWeight.w700,
                                  letterSpacing: 1.2,
                                ),
                              ),
                            ),
                          ],
                        ),
                        const SizedBox(height: 14.0),
                        Text(
                          exactWarningText,
                          key: const Key('chat_manual_sos_warning_text'),
                          style: AthenaDesignTokens.bodyText(
                            color: AthenaDesignTokens.primaryText,
                            fontSize: 15.0,
                            height: 1.45,
                          ),
                        ),
                        const SizedBox(height: 22.0),
                        SizedBox(
                          width: double.infinity,
                          child: ElevatedButton(
                            key: const Key('chat_manual_sos_confirm_button'),
                            style: ElevatedButton.styleFrom(
                              backgroundColor:
                                  AthenaDesignTokens.emergencyAccent,
                              foregroundColor:
                                  AthenaDesignTokens.scaffoldBackground,
                              minimumSize: const Size(double.infinity, 46.0),
                              padding: const EdgeInsets.symmetric(
                                horizontal: 14.0,
                                vertical: 12.0,
                              ),
                              elevation: 0,
                              shape: RoundedRectangleBorder(
                                borderRadius: BorderRadius.circular(10.0),
                              ),
                            ),
                            onPressed: onConfirm,
                            child: Text(
                              'I UNDERSTAND — ENTER CHAT',
                              textAlign: TextAlign.center,
                              style: AthenaDesignTokens.monoHeader(
                                color: AthenaDesignTokens.scaffoldBackground,
                                fontSize: 12.0,
                                fontWeight: FontWeight.w700,
                                letterSpacing: 1.2,
                              ),
                            ),
                          ),
                        ),
                        const SizedBox(height: 10.0),
                        SizedBox(
                          width: double.infinity,
                          child: OutlinedButton(
                            key: const Key('chat_manual_sos_cancel_button'),
                            style: OutlinedButton.styleFrom(
                              backgroundColor:
                                  AthenaDesignTokens.interactiveSurface,
                              foregroundColor: AthenaDesignTokens.secondaryText,
                              minimumSize: const Size(double.infinity, 44.0),
                              padding: const EdgeInsets.symmetric(
                                horizontal: 14.0,
                                vertical: 10.0,
                              ),
                              side: const BorderSide(
                                color: AthenaDesignTokens.composerBorder,
                                width: 1.0,
                              ),
                              shape: RoundedRectangleBorder(
                                borderRadius: BorderRadius.circular(10.0),
                              ),
                            ),
                            onPressed: onCancel,
                            child: Text(
                              'CANCEL',
                              textAlign: TextAlign.center,
                              style: AthenaDesignTokens.monoHeader(
                                color: AthenaDesignTokens.secondaryText,
                                fontSize: 12.0,
                                fontWeight: FontWeight.w700,
                                letterSpacing: 1.2,
                              ),
                            ),
                          ),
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
    );
  }
}
