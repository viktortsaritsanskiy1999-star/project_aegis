import 'dart:async';
import 'dart:math' as math;
import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../services/api/medical_ai_api_models.dart';
import '../services/clinical_document_downloader.dart';

/// Internal navigation state inside [ClinicalReportsHud].
enum ClinicalReportsHudView {
  root,
  reportReader,
  documents,
}

/// Visual palette constants strictly matching `AEGIS_Clinical_Reports_HUD_Final.md`.
class ClinicalReportsHudPalette {
  const ClinicalReportsHudPalette._();

  static const Color bgObsidian = Color(0xFF080B10);
  static const Color cardSurface = Color(0xFF0E131A);
  static const Color controlSurface = Color(0xFF11161F);
  static const Color borderSubtle = Color(0xFF222B38);
  static const Color emptyCardBorder = Color(0xFF1A222E);
  static const Color cyanAccent = Color(0xFF2CE8F5);
  static const Color cyanTag = Color(0xFF7CEFF8);
  static const Color textPrimary = Color(0xFFFFFFFF);
  static const Color textBody = Color(0xFFEAECEF);
  static const Color textMuted = Color(0xFF8A94A6);
  static const Color textDim = Color(0xFF566070);
  static const Color errorAccent = Color(0xFFFF6B6B);
}

/// Read-only representation of a single Weekly Report card/item in the HUD.
@immutable
class ClinicalWeeklyReportEntry {
  final ClientModelReportResponse report;
  final int sprintNumber;
  final String sprintId;
  final String? displayDate;

  const ClinicalWeeklyReportEntry({
    required this.report,
    required this.sprintNumber,
    required this.sprintId,
    this.displayDate,
  });

  String get formattedTitle =>
      'Week ${sprintNumber.toString().padLeft(2, '0')} Report';
}

/// Clinical Reports HUD (`Summary`) — Final read-only medical archive overlay.
///
/// Architectural guarantees:
/// - Dashboard stays at 1.0x scale (zero anatomical camera zoom).
/// - Scrim `#080B10` (opacity 0.58), centered 90% width × 78% height obsidian glass
///   (`BackdropFilter(sigmaX: 18, sigmaY: 18)`, surface `#080B10` at 0.84, radius 18,
///   `1px solid #222B38` side border, muted `#2CE8F5` luminous top/bottom edges).
/// - Symmetric Y-axis reveal via `ClipRect + Align(heightFactor)` (never `Transform.scale(scaleY)`).
/// - Single 280ms horizontal slide `AnimationController` inside `ClipRect` for
///   `Root ↔ Report Reader` and `Root ↔ Clinical Documents`, keeping outer glass
///   container and top-right `×` completely stationary.
/// - Strictly read-only: ZERO manual consilium trigger buttons, ZERO duplicated
///   `ORGAN SYSTEMS STATUS` block, ZERO fake weeks, ZERO internal Deputy/Chief reasoning.
/// - Clinical Documents: tapping a row opens the existing medical document viewer;
///   tapping the right-hand linear downward Download arrow fetches and saves the
///   real PDF via the authenticated Backend export endpoint.
class ClinicalReportsHud extends StatefulWidget {
  const ClinicalReportsHud({
    super.key,
    required this.baselineReport,
    required this.isBaselineNeo,
    required this.isLoadingReports,
    required this.weeklyReports,
    required this.documents,
    required this.isLoadingDocuments,
    this.documentsErrorMessage,
    this.reportsErrorMessage,
    required this.viewedDocumentIds,
    required this.onCloseComplete,
    required this.onOpenDocument,
    required this.onDownloadDocumentPdf,
    this.onRetryDocuments,
    this.showNeoNextStep = false,
    this.onStartNewCycleTap,
    this.suppressHardwareBack = false,
  });

  /// Active cycle's `user_overall_report` (or previous active cycle while NEO is unactivated).
  final ClientModelReportResponse? baselineReport;

  /// True strictly when the displayed BASELINE belongs to an activated NEO cycle.
  final bool isBaselineNeo;

  /// True while cycle reports are loading or switching (prevents stale data flash).
  final bool isLoadingReports;

  /// Real completed `weekly_user_overall_report` records for the active published cycle,
  /// deduplicated and sorted descending (`Week 04 → Week 03 → Week 02 → Week 01`).
  final List<ClinicalWeeklyReportEntry> weeklyReports;

  /// Permanent archive of Chief referral PDF documents across all cycles of this patient.
  final List<ClientReferralDocumentItem> documents;

  /// True while fetching `GET /api/v1/client/referral/documents`.
  final bool isLoadingDocuments;

  /// Optional non-fatal error message if documents list request failed.
  final String? documentsErrorMessage;

  /// Optional non-fatal error message if reports refresh failed.
  final String? reportsErrorMessage;

  /// Patient-scoped set of already-opened referral `report_id`s (for unread cyan dot).
  final Set<String> viewedDocumentIds;

  /// Invoked after the reverse close animation completes.
  final VoidCallback onCloseComplete;

  /// Invoked when the user taps a Clinical Document row to preview it.
  final Future<void> Function(ClientReferralDocumentItem doc) onOpenDocument;

  /// Invoked when the user taps the linear Download arrow on a Clinical Document row.
  final Future<ClinicalDocumentSaveResult?> Function(
    ClientReferralDocumentItem doc,
  ) onDownloadDocumentPdf;

  /// Optional retry callback when Clinical Documents list fails to load.
  final VoidCallback? onRetryDocuments;

  /// True strictly when a verified published doctor document for the active source
  /// cycle makes the New Clinical Cycle (NEO) offer active (`floating` or `dockedInSummary`).
  final bool showNeoNextStep;

  /// Invoked when the user taps the `Start New Clinical Cycle` card in `NEXT STEP`.
  /// Opens the shared `NeoCycleConfirmationHud` with `showMoveToSummary: false`.
  final VoidCallback? onStartNewCycleTap;

  /// Suppresses hardware Back handling while a higher overlay modal (e.g.
  /// `NeoCycleConfirmationHud`) is mounted above `ClinicalReportsHud` in the same route.
  final bool suppressHardwareBack;

  @override
  State<ClinicalReportsHud> createState() => _ClinicalReportsHudState();
}

class _ClinicalReportsHudState extends State<ClinicalReportsHud>
    with TickerProviderStateMixin {
  /// Open/Close choreography:
  /// - Scrim fade:       0..200ms  (0.00 -> 0.32)
  /// - Cyan axis X line: 120..260ms (0.19 -> 0.42), fades out 260..340ms
  /// - Glass Y expand:   240..520ms (0.39 -> 0.84, easeOutCubic)
  /// - Content fade:     440..620ms (0.71 -> 1.00)
  late final AnimationController _shellController;
  late final Animation<double> _scrimOpacity;
  late final Animation<double> _axisWidthFactor;
  late final Animation<double> _axisFadeIn;
  late final Animation<double> _axisFadeOut;
  late final Animation<double> _sheetHeightFactor;
  late final Animation<double> _contentOpacity;

  /// Horizontal inner slide choreography (`280ms`, `Curves.easeOutCubic`).
  late final AnimationController _slideController;
  late final Animation<double> _slideProgress;
  late final Animation<double> _backButtonOpacity;

  final ScrollController _rootScrollController = ScrollController();
  final ScrollController _readerScrollController = ScrollController();
  final ScrollController _documentsScrollController = ScrollController();

  ClinicalReportsHudView _activeSubView = ClinicalReportsHudView.root;
  ClinicalReportsHudView _renderedSubView = ClinicalReportsHudView.root;
  _SelectedReportData? _selectedReport;

  bool _isClosing = false;
  bool _isHorizontalAnimating = false;
  String? _highlightedCardId;
  Timer? _highlightTimer;

  final Set<String> _downloadingDocIds = <String>{};
  String? _downloadFeedbackMessage;
  bool _downloadFeedbackIsError = false;
  Timer? _feedbackTimer;

  bool get _isBusyAnimating =>
      _isClosing ||
      _shellController.isAnimating ||
      _isHorizontalAnimating ||
      _slideController.isAnimating;

  @override
  void initState() {
    super.initState();

    _shellController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 620),
      reverseDuration: const Duration(milliseconds: 460),
    );

    _scrimOpacity = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.0, 0.32, curve: Curves.easeOut),
      reverseCurve: const Interval(0.0, 0.40, curve: Curves.easeIn),
    );

    _axisWidthFactor = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.18, 0.42, curve: Curves.easeOutCubic),
      reverseCurve: const Interval(0.18, 0.42, curve: Curves.easeInCubic),
    );

    _axisFadeIn = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.15, 0.28, curve: Curves.easeOut),
    );

    _axisFadeOut = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.42, 0.56, curve: Curves.easeIn),
    );

    _sheetHeightFactor = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.38, 0.84, curve: Curves.easeOutCubic),
      reverseCurve: const Interval(0.38, 0.84, curve: Curves.easeInCubic),
    );

    _contentOpacity = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.71, 1.0, curve: Curves.easeOut),
      reverseCurve: const Interval(0.70, 1.0, curve: Curves.easeIn),
    );

    _slideController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 280),
      reverseDuration: const Duration(milliseconds: 280),
    );

    _slideProgress = CurvedAnimation(
      parent: _slideController,
      curve: Curves.easeOutCubic,
      reverseCurve: Curves.easeOutCubic,
    );

    _backButtonOpacity = CurvedAnimation(
      parent: _slideController,
      curve: const Interval(0.0, 0.65, curve: Curves.easeOut),
      reverseCurve: const Interval(0.0, 0.65, curve: Curves.easeIn),
    );

    _shellController.forward();
  }

  @override
  void didUpdateWidget(covariant ClinicalReportsHud oldWidget) {
    super.didUpdateWidget(oldWidget);
    // Keep currently open reader synchronized if baseline/weekly data updates (e.g., NEO switch).
    if (_selectedReport != null) {
      if (_selectedReport!.isBaseline) {
        final nextBaseline = widget.baselineReport;
        if (nextBaseline == null) {
          // Cycle switched to loading/pending: return safely to root to avoid showing stale report.
          _snapBackToRootIfNeeded();
        } else if (nextBaseline.reportId != _selectedReport!.report.reportId ||
            nextBaseline.cycleId != _selectedReport!.report.cycleId ||
            widget.isBaselineNeo != _selectedReport!.isNeo) {
          _selectedReport = _SelectedReportData.baseline(
            report: nextBaseline,
            isNeo: widget.isBaselineNeo,
          );
        }
      } else {
        final match = widget.weeklyReports.where(
          (w) =>
              w.sprintId == _selectedReport!.sprintId &&
              w.report.cycleId == _selectedReport!.report.cycleId,
        );
        if (match.isEmpty) {
          // Active cycle switched (e.g., NEO activated) and old Weekly disappeared: return to root.
          _snapBackToRootIfNeeded();
        } else {
          final updated = match.first;
          if (updated.report.reportId != _selectedReport!.report.reportId) {
            _selectedReport = _SelectedReportData.weekly(updated);
          }
        }
      }
    }
  }

  void _snapBackToRootIfNeeded() {
    if (_activeSubView == ClinicalReportsHudView.reportReader) {
      _slideController.value = 0.0;
      _activeSubView = ClinicalReportsHudView.root;
      _renderedSubView = ClinicalReportsHudView.root;
      _selectedReport = null;
      _isHorizontalAnimating = false;
    }
  }

  @override
  void dispose() {
    _highlightTimer?.cancel();
    _feedbackTimer?.cancel();
    _rootScrollController.dispose();
    _readerScrollController.dispose();
    _documentsScrollController.dispose();
    _slideController.dispose();
    _shellController.dispose();
    super.dispose();
  }

  void _triggerCardHighlight(String cardId) {
    HapticFeedback.selectionClick();
    _highlightTimer?.cancel();
    setState(() {
      _highlightedCardId = cardId;
    });
    _highlightTimer = Timer(const Duration(milliseconds: 180), () {
      if (!mounted) return;
      setState(() {
        if (_highlightedCardId == cardId) {
          _highlightedCardId = null;
        }
      });
    });
  }

  Future<void> _openBaselineReport() async {
    if (_isBusyAnimating) return;
    final report = widget.baselineReport;
    if (report == null || widget.isLoadingReports) return;
    _triggerCardHighlight('baseline_card');

    if (_readerScrollController.hasClients) {
      _readerScrollController.jumpTo(0.0);
    }

    setState(() {
      _selectedReport = _SelectedReportData.baseline(
        report: report,
        isNeo: widget.isBaselineNeo,
      );
      _activeSubView = ClinicalReportsHudView.reportReader;
      _renderedSubView = ClinicalReportsHudView.reportReader;
      _isHorizontalAnimating = true;
    });

    await _slideController.forward(from: 0.0);
    if (!mounted) return;
    if (_readerScrollController.hasClients) {
      _readerScrollController.jumpTo(0.0);
    }
    setState(() {
      _isHorizontalAnimating = false;
    });
  }

  Future<void> _openWeeklyReport(ClinicalWeeklyReportEntry entry) async {
    if (_isBusyAnimating) return;
    _triggerCardHighlight('weekly_${entry.sprintId}');

    if (_readerScrollController.hasClients) {
      _readerScrollController.jumpTo(0.0);
    }

    setState(() {
      _selectedReport = _SelectedReportData.weekly(entry);
      _activeSubView = ClinicalReportsHudView.reportReader;
      _renderedSubView = ClinicalReportsHudView.reportReader;
      _isHorizontalAnimating = true;
    });

    await _slideController.forward(from: 0.0);
    if (!mounted) return;
    if (_readerScrollController.hasClients) {
      _readerScrollController.jumpTo(0.0);
    }
    setState(() {
      _isHorizontalAnimating = false;
    });
  }

  Future<void> _openDocumentsFolder() async {
    if (_isBusyAnimating) return;
    _triggerCardHighlight('documents_card');

    if (_documentsScrollController.hasClients) {
      _documentsScrollController.jumpTo(0.0);
    }

    setState(() {
      _activeSubView = ClinicalReportsHudView.documents;
      _renderedSubView = ClinicalReportsHudView.documents;
      _isHorizontalAnimating = true;
    });

    await _slideController.forward(from: 0.0);
    if (!mounted) return;
    setState(() {
      _isHorizontalAnimating = false;
    });
  }

  Future<void> _navigateBackToRoot() async {
    if (_isBusyAnimating) return;
    if (_activeSubView == ClinicalReportsHudView.root) return;

    HapticFeedback.selectionClick();
    setState(() {
      _isHorizontalAnimating = true;
    });

    await _slideController.reverse();
    if (!mounted) return;
    setState(() {
      _activeSubView = ClinicalReportsHudView.root;
      _renderedSubView = ClinicalReportsHudView.root;
      _isHorizontalAnimating = false;
    });
  }

  Future<void> _requestCloseHud() async {
    if (_isClosing || _shellController.isAnimating || _isHorizontalAnimating) {
      return;
    }
    HapticFeedback.selectionClick();
    setState(() {
      _isClosing = true;
    });

    await _shellController.reverse();
    if (!mounted) return;
    widget.onCloseComplete();
  }

  void _handleHardwareBack() {
    if (_isBusyAnimating) return;
    if (_activeSubView != ClinicalReportsHudView.root) {
      _navigateBackToRoot();
    } else {
      _requestCloseHud();
    }
  }

  void _showDownloadFeedback(String message, {required bool isError}) {
    _feedbackTimer?.cancel();
    if (!mounted) return;
    setState(() {
      _downloadFeedbackMessage = message;
      _downloadFeedbackIsError = isError;
    });
    _feedbackTimer = Timer(const Duration(seconds: 4), () {
      if (!mounted) return;
      setState(() {
        _downloadFeedbackMessage = null;
      });
    });
  }

  Future<void> _handleDownloadPdf(ClientReferralDocumentItem doc) async {
    if (_downloadingDocIds.contains(doc.reportId)) return;
    HapticFeedback.selectionClick();
    setState(() {
      _downloadingDocIds.add(doc.reportId);
    });
    try {
      final result = await widget.onDownloadDocumentPdf(doc);
      if (!mounted) return;
      if (result != null) {
        final String displayLocation = result.location.contains(result.fileName)
            ? result.location
            : '${result.location}/${result.fileName}';
        _showDownloadFeedback(
          'Saved PDF to $displayLocation',
          isError: false,
        );
      }
    } catch (e) {
      if (!mounted) return;
      _showDownloadFeedback(
        'PDF download failed: $e',
        isError: true,
      );
    } finally {
      if (mounted) {
        setState(() {
          _downloadingDocIds.remove(doc.reportId);
        });
      }
    }
  }

  Future<void> _handleOpenDocument(ClientReferralDocumentItem doc) async {
    if (_isBusyAnimating) return;
    _triggerCardHighlight('doc_${doc.reportId}');
    await widget.onOpenDocument(doc);
  }

  bool get _hasUnviewedDocuments {
    for (final doc in widget.documents) {
      if (!widget.viewedDocumentIds.contains(doc.reportId)) {
        return true;
      }
    }
    return false;
  }

  @override
  Widget build(BuildContext context) {
    final Size viewportSize = MediaQuery.sizeOf(context);
    final double maxHudWidth = math.max(1.0, viewportSize.width * 0.90);
    final double minHudWidth = math.min(280.0, maxHudWidth);
    final double hudWidth =
        (viewportSize.width - 36.0).clamp(minHudWidth, maxHudWidth);
    final double maxHudHeight = math.max(1.0, viewportSize.height * 0.80);
    final double minHudHeight = math.min(360.0, maxHudHeight);
    final double hudHeight =
        (viewportSize.height * 0.78).clamp(minHudHeight, maxHudHeight);

    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (bool didPop, Object? _) {
        if (!didPop && !widget.suppressHardwareBack) {
          _handleHardwareBack();
        }
      },
      child: Material(
        type: MaterialType.transparency,
        child: AnimatedBuilder(
          animation: Listenable.merge(<Listenable>[
            _shellController,
            _slideController,
          ]),
          builder: (BuildContext context, Widget? _) {
            final double scrimAlpha = 0.58 * _scrimOpacity.value;
            final double axisOpacity =
                (_axisFadeIn.value * (1.0 - _axisFadeOut.value))
                    .clamp(0.0, 1.0);
            final double heightFactor =
                _sheetHeightFactor.value.clamp(0.0, 1.0);
            final double contentAlpha = _contentOpacity.value.clamp(0.0, 1.0);
            final bool isInteractive =
                !_isClosing && _shellController.value >= 0.99;

            return Stack(
              fit: StackFit.expand,
              children: <Widget>[
                // 1. Dark scrim over 1.0x Dashboard (no anatomical camera zoom)
                Positioned.fill(
                  child: GestureDetector(
                    key: const Key('clinical_reports_hud_scrim'),
                    behavior: HitTestBehavior.opaque,
                    onTap: isInteractive ? _requestCloseHud : null,
                    child: ColoredBox(
                      color: ClinicalReportsHudPalette.bgObsidian
                          .withValues(alpha: scrimAlpha),
                    ),
                  ),
                ),

                // 2. Center horizontal cyan axis line (140ms X stretch)
                if (axisOpacity > 0.001 && _axisWidthFactor.value > 0.001)
                  IgnorePointer(
                    child: Center(
                      child: Opacity(
                        opacity: axisOpacity,
                        child: SizedBox(
                          width: hudWidth,
                          height: 14.0,
                          child: Center(
                            child: FractionallySizedBox(
                              widthFactor:
                                  _axisWidthFactor.value.clamp(0.0, 1.0),
                              child: Container(
                                key: const Key('clinical_reports_axis_line'),
                                height: 2.0,
                                decoration: BoxDecoration(
                                  color: ClinicalReportsHudPalette.cyanAccent
                                      .withValues(alpha: 0.72),
                                  borderRadius: BorderRadius.circular(1.0),
                                  boxShadow: <BoxShadow>[
                                    BoxShadow(
                                      color: ClinicalReportsHudPalette
                                          .cyanAccent
                                          .withValues(alpha: 0.45),
                                      blurRadius: 10.0,
                                      spreadRadius: 0.5,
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

                // 3. Centered Obsidian Glass HUD Container (`ClipRect + Align(heightFactor)`)
                if (heightFactor > 0.001)
                  Center(
                    child: IgnorePointer(
                      ignoring: !isInteractive,
                      child: SizedBox(
                        key: const Key('clinical_reports_hud_container'),
                        width: hudWidth,
                        height: (hudHeight * heightFactor).clamp(4.0, hudHeight),
                        child: _buildGlassShell(
                          fullWidth: hudWidth,
                          fullHeight: hudHeight,
                          heightFactor: heightFactor,
                          contentOpacity: contentAlpha,
                        ),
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

  Widget _buildGlassShell({
    required double fullWidth,
    required double fullHeight,
    required double heightFactor,
    required double contentOpacity,
  }) {
    return Container(
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(18.0),
        boxShadow: <BoxShadow>[
          BoxShadow(
            color: Colors.black.withValues(alpha: 0.52),
            blurRadius: 28.0,
            offset: const Offset(0, 12),
          ),
        ],
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(18.0),
        child: BackdropFilter(
          filter: ui.ImageFilter.blur(sigmaX: 18.0, sigmaY: 18.0),
          child: Container(
            decoration: BoxDecoration(
              color: ClinicalReportsHudPalette.bgObsidian
                  .withValues(alpha: 0.84),
              borderRadius: BorderRadius.circular(18.0),
              border: const Border.symmetric(
                vertical: BorderSide(
                  color: ClinicalReportsHudPalette.borderSubtle,
                  width: 1.0,
                ),
              ),
            ),
            child: Stack(
              fit: StackFit.expand,
              children: <Widget>[
                // Symmetric Y reveal via ClipRect + Align(heightFactor) — ZERO scaleY!
                ClipRect(
                  key: const Key('clinical_reports_clip_rect'),
                  child: OverflowBox(
                    alignment: Alignment.center,
                    minWidth: fullWidth,
                    maxWidth: fullWidth,
                    minHeight: fullHeight,
                    maxHeight: fullHeight,
                    child: Align(
                      key: const Key('clinical_reports_height_align'),
                      alignment: Alignment.center,
                      widthFactor: 1.0,
                      heightFactor: heightFactor,
                      child: SizedBox(
                        width: fullWidth,
                        height: fullHeight,
                        child: Opacity(
                          opacity: contentOpacity,
                          child: _buildHudInnerLayout(),
                        ),
                      ),
                    ),
                  ),
                ),

                // Top luminous cyan edge (2px, muted 65-70% core, blur 10, opacity 0.45)
                Positioned(
                  top: 0,
                  left: 0,
                  right: 0,
                  child: IgnorePointer(
                    child: Container(
                      key: const Key('clinical_reports_top_edge'),
                      height: 2.0,
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          colors: <Color>[
                            ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.12),
                            ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.68),
                            ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.68),
                            ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.12),
                          ],
                          stops: const <double>[0.0, 0.14, 0.86, 1.0],
                        ),
                        boxShadow: <BoxShadow>[
                          BoxShadow(
                            color: ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.45),
                            blurRadius: 10.0,
                            spreadRadius: 0.5,
                          ),
                        ],
                      ),
                    ),
                  ),
                ),

                // Bottom luminous cyan edge (2px, muted 65-70% core, blur 10, opacity 0.45)
                Positioned(
                  bottom: 0,
                  left: 0,
                  right: 0,
                  child: IgnorePointer(
                    child: Container(
                      key: const Key('clinical_reports_bottom_edge'),
                      height: 2.0,
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          colors: <Color>[
                            ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.12),
                            ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.68),
                            ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.68),
                            ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.12),
                          ],
                          stops: const <double>[0.0, 0.14, 0.86, 1.0],
                        ),
                        boxShadow: <BoxShadow>[
                          BoxShadow(
                            color: ClinicalReportsHudPalette.cyanAccent
                                .withValues(alpha: 0.45),
                            blurRadius: 10.0,
                            spreadRadius: 0.5,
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
    );
  }

  /// Stationary top-right `×` + horizontally sliding inner header & body wrapped in `ClipRect`.
  Widget _buildHudInnerLayout() {
    final double slideT = _slideProgress.value;
    final bool showSubView =
        _renderedSubView != ClinicalReportsHudView.root && slideT > 0.001;
    final bool showRootView = slideT < 0.999;

    return Stack(
      children: <Widget>[
        // Horizontally sliding layers clipped strictly to glass interior
        Positioned.fill(
          child: ClipRect(
            key: const Key('clinical_reports_slide_clip'),
            child: Stack(
              fit: StackFit.expand,
              children: <Widget>[
                // Layer 1: Root Archive Menu
                if (showRootView)
                  IgnorePointer(
                    ignoring:
                        _activeSubView != ClinicalReportsHudView.root ||
                        _isHorizontalAnimating,
                    child: FractionalTranslation(
                      translation: Offset(-0.28 * slideT, 0.0),
                      child: Opacity(
                        opacity: (1.0 - slideT).clamp(0.0, 1.0),
                        child: _buildRootScreen(),
                      ),
                    ),
                  ),

                // Layer 2: Subview (Report Reader OR Clinical Documents)
                if (showSubView)
                  IgnorePointer(
                    ignoring:
                        _activeSubView == ClinicalReportsHudView.root ||
                        _isHorizontalAnimating,
                    child: FractionalTranslation(
                      translation: Offset(1.0 - slideT, 0.0),
                      child: Opacity(
                        opacity: slideT.clamp(0.0, 1.0),
                        child: _renderedSubView ==
                                ClinicalReportsHudView.documents
                            ? _buildDocumentsScreen()
                            : _buildReportReaderScreen(),
                      ),
                    ),
                  ),
              ],
            ),
          ),
        ),

        // Stationary top-right circular Close `×` button (32x32 visual, 44x44 tap target)
        Positioned(
          top: 16.0,
          right: 12.0,
          child: Semantics(
            button: true,
            label: 'Close Clinical Reports',
            child: GestureDetector(
              key: const Key('clinical_reports_close_btn'),
              behavior: HitTestBehavior.opaque,
              onTap: _requestCloseHud,
              child: SizedBox(
                width: 44.0,
                height: 44.0,
                child: Center(
                  child: Container(
                    width: 32.0,
                    height: 32.0,
                    decoration: BoxDecoration(
                      color: ClinicalReportsHudPalette.controlSurface,
                      shape: BoxShape.circle,
                      border: Border.all(
                        color: ClinicalReportsHudPalette.borderSubtle,
                        width: 1.0,
                      ),
                    ),
                    child: const Icon(
                      Icons.close_rounded,
                      size: 16.0,
                      color: ClinicalReportsHudPalette.textMuted,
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

  // ---------------------------------------------------------------------------
  // STATE 1 — ROOT MENU (`AEGIS // ARCHIVE` / `Clinical Reports`)
  // ---------------------------------------------------------------------------

  Widget _buildRootScreen() {
    return Column(
      key: const Key('clinical_reports_root_view'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        // Pinned header (right padding reserves space for stationary × button)
        Padding(
          padding: const EdgeInsets.fromLTRB(20.0, 20.0, 62.0, 16.0),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: const <Widget>[
              Text(
                'AEGIS // ARCHIVE',
                style: TextStyle(
                  fontFamily: 'monospace',
                  fontSize: 11.0,
                  letterSpacing: 1.4,
                  fontWeight: FontWeight.w500,
                  color: ClinicalReportsHudPalette.cyanTag,
                ),
              ),
              SizedBox(height: 5.0),
              Text(
                'Clinical Reports',
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: TextStyle(
                  fontSize: 23.0,
                  fontWeight: FontWeight.w500,
                  color: ClinicalReportsHudPalette.textPrimary,
                  height: 1.15,
                ),
              ),
            ],
          ),
        ),
        const Divider(
          height: 1.0,
          thickness: 1.0,
          color: ClinicalReportsHudPalette.borderSubtle,
        ),

        // Scrollable 3-zone body with 3px cyan scrollbar + 16px top/bottom ShaderMask fade
        Expanded(
          child: _buildFadedScrollArea(
            controller: _rootScrollController,
            child: SingleChildScrollView(
              key: const Key('clinical_reports_root_scroll'),
              controller: _rootScrollController,
              physics: const BouncingScrollPhysics(
                parent: AlwaysScrollableScrollPhysics(),
              ),
              padding: const EdgeInsets.fromLTRB(18.0, 18.0, 18.0, 24.0),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: <Widget>[
                  // Optional Zone 0: NEXT STEP (strictly visible when verified doctor document
                  // is published for the active source cycle; appears before BASELINE).
                  if (widget.showNeoNextStep &&
                      widget.onStartNewCycleTap != null) ...<Widget>[
                    _buildNextStepSection(),
                    const SizedBox(height: 20.0),
                  ],

                  // Zone 1: BASELINE (permanent single card)
                  _buildSectionLabel('BASELINE'),
                  const SizedBox(height: 10.0),
                  _buildBaselineCard(),

                  // Zone 2: DOCUMENTS (permanent Clinical Documents card)
                  const SizedBox(height: 20.0),
                  _buildSectionLabel('DOCUMENTS'),
                  const SizedBox(height: 10.0),
                  _buildDocumentsEntryCard(),

                  // Zone 3: WEEKLY REPORTS (strictly dynamic descending list)
                  const SizedBox(height: 22.0),
                  _buildSectionLabel('WEEKLY REPORTS'),
                  const SizedBox(height: 10.0),
                  _buildWeeklyReportsList(),
                ],
              ),
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildNextStepSection() {
    return Column(
      key: const Key('clinical_reports_neo_next_step_section'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        const Text(
          'NEXT STEP',
          style: TextStyle(
            fontFamily: 'monospace',
            fontSize: 11.0,
            letterSpacing: 1.2,
            fontWeight: FontWeight.w500,
            color: ClinicalReportsHudPalette.cyanTag,
          ),
        ),
        const SizedBox(height: 10.0),
        GestureDetector(
          key: const Key('clinical_reports_neo_next_step_card'),
          behavior: HitTestBehavior.opaque,
          onTap: () {
            try {
              HapticFeedback.selectionClick();
            } catch (_) {}
            widget.onStartNewCycleTap?.call();
          },
          child: Container(
            padding: const EdgeInsets.symmetric(
              horizontal: 16.0,
              vertical: 14.0,
            ),
            decoration: BoxDecoration(
              color: ClinicalReportsHudPalette.cardSurface
                  .withValues(alpha: 0.92),
              borderRadius: BorderRadius.circular(12.0),
              border: Border.all(
                color: ClinicalReportsHudPalette.cyanAccent
                    .withValues(alpha: 0.45),
                width: 1.0,
              ),
              boxShadow: <BoxShadow>[
                BoxShadow(
                  color: ClinicalReportsHudPalette.cyanAccent
                      .withValues(alpha: 0.10),
                  blurRadius: 12.0,
                ),
              ],
            ),
            child: Row(
              children: <Widget>[
                // Left 7px glowing cyan indicator dot
                Container(
                  key: const Key('clinical_reports_neo_next_step_dot'),
                  width: 7.0,
                  height: 7.0,
                  decoration: BoxDecoration(
                    color: ClinicalReportsHudPalette.cyanAccent,
                    shape: BoxShape.circle,
                    boxShadow: <BoxShadow>[
                      BoxShadow(
                        color: ClinicalReportsHudPalette.cyanAccent
                            .withValues(alpha: 0.70),
                        blurRadius: 7.0,
                      ),
                    ],
                  ),
                ),
                const SizedBox(width: 12.0),
                const Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    mainAxisSize: MainAxisSize.min,
                    children: <Widget>[
                      Text(
                        'Start New Clinical Cycle',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontSize: 16.0,
                          fontWeight: FontWeight.w500,
                          color: ClinicalReportsHudPalette.textPrimary,
                          height: 1.2,
                        ),
                      ),
                      SizedBox(height: 4.0),
                      Text(
                        'Recommended • Tap when new labs are ready',
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontSize: 12.0,
                          color: ClinicalReportsHudPalette.textMuted,
                          height: 1.3,
                        ),
                      ),
                    ],
                  ),
                ),
                const SizedBox(width: 10.0),
                const Icon(
                  Icons.chevron_right_rounded,
                  size: 16.0,
                  color: ClinicalReportsHudPalette.cyanTag,
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildSectionLabel(String label) {
    return Text(
      label,
      style: const TextStyle(
        fontFamily: 'monospace',
        fontSize: 11.0,
        letterSpacing: 1.2,
        fontWeight: FontWeight.w500,
        color: ClinicalReportsHudPalette.textMuted,
      ),
    );
  }

  Widget _buildBaselineCard() {
    final report = widget.baselineReport;
    final bool isNeo = widget.isBaselineNeo;
    final String title = isNeo ? 'NEO Consilium' : 'Primary Consilium';
    final bool isHighlighted = _highlightedCardId == 'baseline_card';
    final bool canOpen = !widget.isLoadingReports && report != null;

    String subtitle;
    if (widget.isLoadingReports && report == null) {
      subtitle = 'Synchronizing clinical synthesis…';
    } else if (report != null) {
      final formattedDate = _formatClinicalDate(
        report.content.reportDate,
        fallbackUtc: report.createdAt,
      );
      final roleLabel =
          isNeo ? 'NEO Chief Synthesis' : 'Initial Chief Synthesis';
      subtitle = formattedDate.isNotEmpty
          ? '$formattedDate • $roleLabel'
          : roleLabel;
    } else if (widget.reportsErrorMessage != null) {
      subtitle = 'Unable to load clinical synthesis';
    } else {
      subtitle = 'Awaiting Chief clinical synthesis';
    }

    return GestureDetector(
      key: const Key('clinical_reports_baseline_card'),
      behavior: HitTestBehavior.opaque,
      onTap: canOpen ? _openBaselineReport : null,
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 140),
        padding: const EdgeInsets.symmetric(horizontal: 16.0, vertical: 14.0),
        decoration: BoxDecoration(
          color: ClinicalReportsHudPalette.cardSurface.withValues(alpha: 0.90),
          borderRadius: BorderRadius.circular(12.0),
          border: Border.all(
            color: isHighlighted
                ? ClinicalReportsHudPalette.cyanAccent.withValues(alpha: 0.45)
                : ClinicalReportsHudPalette.borderSubtle,
            width: 1.0,
          ),
        ),
        child: Row(
          children: <Widget>[
            // Left glowing 7px cyan dot
            Container(
              width: 7.0,
              height: 7.0,
              decoration: BoxDecoration(
                color: canOpen
                    ? ClinicalReportsHudPalette.cyanAccent
                    : ClinicalReportsHudPalette.textDim,
                shape: BoxShape.circle,
                boxShadow: canOpen
                    ? const <BoxShadow>[
                        BoxShadow(
                          color: ClinicalReportsHudPalette.cyanAccent,
                          blurRadius: 6.0,
                        ),
                      ]
                    : null,
              ),
            ),
            const SizedBox(width: 12.0),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: <Widget>[
                  Text(
                    title,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontSize: 16.0,
                      fontWeight: FontWeight.w500,
                      color: ClinicalReportsHudPalette.textPrimary,
                    ),
                  ),
                  const SizedBox(height: 3.0),
                  Text(
                    subtitle,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontSize: 12.0,
                      color: ClinicalReportsHudPalette.textMuted,
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(width: 10.0),
            if (widget.isLoadingReports && report == null)
              const SizedBox(
                width: 16.0,
                height: 16.0,
                child: CircularProgressIndicator(
                  strokeWidth: 1.8,
                  color: ClinicalReportsHudPalette.cyanAccent,
                ),
              )
            else
              Icon(
                Icons.chevron_right_rounded,
                size: 18.0,
                color: canOpen
                    ? ClinicalReportsHudPalette.textMuted
                    : ClinicalReportsHudPalette.textDim,
              ),
          ],
        ),
      ),
    );
  }

  Widget _buildDocumentsEntryCard() {
    final int count = widget.documents.length;
    final bool isHighlighted = _highlightedCardId == 'documents_card';
    final bool hasUnread = !widget.isLoadingDocuments && _hasUnviewedDocuments;

    final String subtitle;
    final Color subtitleColor;
    if (widget.isLoadingDocuments && count == 0) {
      subtitle = 'Checking PDF archive…';
      subtitleColor = ClinicalReportsHudPalette.textMuted;
    } else if (widget.documentsErrorMessage != null && count == 0) {
      subtitle = 'Tap to view clinical documents';
      subtitleColor = ClinicalReportsHudPalette.textMuted;
    } else if (count == 0) {
      subtitle = 'No PDF files yet';
      subtitleColor = ClinicalReportsHudPalette.textDim;
    } else if (count == 1) {
      subtitle = '1 PDF file';
      subtitleColor = ClinicalReportsHudPalette.textMuted;
    } else {
      subtitle = '$count PDF files';
      subtitleColor = ClinicalReportsHudPalette.textMuted;
    }

    return GestureDetector(
      key: const Key('clinical_reports_documents_card'),
      behavior: HitTestBehavior.opaque,
      onTap: _openDocumentsFolder,
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 140),
        padding: const EdgeInsets.symmetric(horizontal: 16.0, vertical: 14.0),
        decoration: BoxDecoration(
          color: ClinicalReportsHudPalette.cardSurface.withValues(alpha: 0.90),
          borderRadius: BorderRadius.circular(12.0),
          border: Border.all(
            color: isHighlighted
                ? ClinicalReportsHudPalette.cyanAccent.withValues(alpha: 0.45)
                : ClinicalReportsHudPalette.borderSubtle,
            width: 1.0,
          ),
        ),
        child: Row(
          children: <Widget>[
            _buildPdfBadge(),
            const SizedBox(width: 12.0),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: <Widget>[
                  Row(
                    children: <Widget>[
                      const Flexible(
                        child: Text(
                          'Clinical Documents',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: TextStyle(
                            fontSize: 16.0,
                            fontWeight: FontWeight.w500,
                            color: ClinicalReportsHudPalette.textPrimary,
                          ),
                        ),
                      ),
                      if (hasUnread) ...<Widget>[
                        const SizedBox(width: 7.0),
                        Container(
                          key: const Key('clinical_documents_unread_dot'),
                          width: 6.0,
                          height: 6.0,
                          decoration: const BoxDecoration(
                            color: ClinicalReportsHudPalette.cyanAccent,
                            shape: BoxShape.circle,
                          ),
                        ),
                      ],
                    ],
                  ),
                  const SizedBox(height: 3.0),
                  Text(
                    subtitle,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      fontSize: 12.0,
                      color: subtitleColor,
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(width: 10.0),
            const Icon(
              Icons.chevron_right_rounded,
              size: 18.0,
              color: ClinicalReportsHudPalette.textMuted,
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildWeeklyReportsList() {
    if (widget.isLoadingReports && widget.weeklyReports.isEmpty) {
      return Container(
        key: const Key('clinical_reports_weekly_loading'),
        padding: const EdgeInsets.all(16.0),
        decoration: BoxDecoration(
          color: ClinicalReportsHudPalette.cardSurface.withValues(alpha: 0.55),
          borderRadius: BorderRadius.circular(12.0),
          border: Border.all(
            color: ClinicalReportsHudPalette.emptyCardBorder,
            width: 1.0,
          ),
        ),
        child: const Row(
          children: <Widget>[
            SizedBox(
              width: 14.0,
              height: 14.0,
              child: CircularProgressIndicator(
                strokeWidth: 1.8,
                color: ClinicalReportsHudPalette.cyanAccent,
              ),
            ),
            SizedBox(width: 10.0),
            Expanded(
              child: Text(
                'Loading weekly synthesis reports…',
                style: TextStyle(
                  fontSize: 13.0,
                  color: ClinicalReportsHudPalette.textDim,
                ),
              ),
            ),
          ],
        ),
      );
    }

    if (widget.weeklyReports.isEmpty) {
      return Container(
        key: const Key('clinical_reports_weekly_empty_state'),
        padding: const EdgeInsets.all(16.0),
        decoration: BoxDecoration(
          color: ClinicalReportsHudPalette.cardSurface.withValues(alpha: 0.55),
          borderRadius: BorderRadius.circular(12.0),
          border: Border.all(
            color: ClinicalReportsHudPalette.emptyCardBorder,
            width: 1.0,
          ),
        ),
        child: const Text(
          'Weekly synthesis reports will appear here after your first 7-day cycle.',
          style: TextStyle(
            fontSize: 13.0,
            height: 1.45,
            color: ClinicalReportsHudPalette.textDim,
          ),
        ),
      );
    }

    return Column(
      key: const Key('clinical_reports_weekly_list'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        for (int i = 0; i < widget.weeklyReports.length; i++) ...<Widget>[
          if (i > 0) const SizedBox(height: 10.0),
          _buildWeeklyCard(widget.weeklyReports[i]),
        ],
      ],
    );
  }

  Widget _buildWeeklyCard(ClinicalWeeklyReportEntry entry) {
    final String cardId = 'weekly_${entry.sprintId}';
    final bool isHighlighted = _highlightedCardId == cardId;
    final String dateSubtitle = _formatClinicalDate(
      entry.displayDate ?? entry.report.content.reportDate,
      fallbackUtc: entry.report.createdAt,
    );

    return GestureDetector(
      key: Key('clinical_reports_weekly_card_${entry.sprintNumber}'),
      behavior: HitTestBehavior.opaque,
      onTap: () => _openWeeklyReport(entry),
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 140),
        padding: const EdgeInsets.symmetric(horizontal: 16.0, vertical: 14.0),
        decoration: BoxDecoration(
          color: ClinicalReportsHudPalette.cardSurface.withValues(alpha: 0.90),
          borderRadius: BorderRadius.circular(12.0),
          border: Border.all(
            color: isHighlighted
                ? ClinicalReportsHudPalette.cyanAccent.withValues(alpha: 0.45)
                : ClinicalReportsHudPalette.borderSubtle,
            width: 1.0,
          ),
        ),
        child: Row(
          children: <Widget>[
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: <Widget>[
                  Text(
                    entry.formattedTitle,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontSize: 16.0,
                      fontWeight: FontWeight.w500,
                      color: ClinicalReportsHudPalette.textBody,
                    ),
                  ),
                  if (dateSubtitle.isNotEmpty) ...<Widget>[
                    const SizedBox(height: 3.0),
                    Text(
                      dateSubtitle,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        fontSize: 12.0,
                        color: ClinicalReportsHudPalette.textMuted,
                      ),
                    ),
                  ],
                ],
              ),
            ),
            const SizedBox(width: 10.0),
            const Icon(
              Icons.chevron_right_rounded,
              size: 18.0,
              color: ClinicalReportsHudPalette.textMuted,
            ),
          ],
        ),
      ),
    );
  }

  // ---------------------------------------------------------------------------
  // STATE 2A — REPORT READER (`Primary Consilium` / `NEO Consilium` / `Weekly`)
  // ---------------------------------------------------------------------------

  Widget _buildReportReaderScreen() {
    final selected = _selectedReport;
    if (selected == null) {
      return const SizedBox.shrink();
    }

    final content = selected.report.content;
    final String summaryText = content.summary.trim();
    final List<String> highlights = content.highlights
        .map((String e) => e.trim())
        .where((String e) => e.isNotEmpty)
        .toList();

    return Column(
      key: const Key('clinical_reports_reader_view'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        _buildSubViewHeader(
          tag: selected.headerTag,
          title: selected.headerTitle,
        ),
        const Divider(
          height: 1.0,
          thickness: 1.0,
          color: ClinicalReportsHudPalette.borderSubtle,
        ),
        Expanded(
          child: _buildFadedScrollArea(
            controller: _readerScrollController,
            child: SingleChildScrollView(
              key: const Key('clinical_reports_reader_scroll'),
              controller: _readerScrollController,
              physics: const BouncingScrollPhysics(
                parent: AlwaysScrollableScrollPhysics(),
              ),
              padding: const EdgeInsets.fromLTRB(20.0, 16.0, 20.0, 24.0),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: <Widget>[
                  _buildReaderSubheading('CLINICAL OVERVIEW', isFirst: true),
                  if (summaryText.isEmpty)
                    const Text(
                      'No clinical summary text available for this report.',
                      style: TextStyle(
                        fontSize: 15.0,
                        fontWeight: FontWeight.w400,
                        height: 1.58,
                        color: ClinicalReportsHudPalette.textMuted,
                      ),
                    )
                  else
                    ..._buildFormattedReportParagraphs(summaryText),
                  if (highlights.isNotEmpty) ...<Widget>[
                    _buildReaderSubheading('KEY HIGHLIGHTS', isFirst: false),
                    for (int i = 0; i < highlights.length; i++) ...<Widget>[
                      if (i > 0) const SizedBox(height: 8.0),
                      _buildBulletLine(highlights[i]),
                    ],
                  ],
                ],
              ),
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildReaderSubheading(String text, {required bool isFirst}) {
    return Padding(
      padding: EdgeInsets.only(top: isFirst ? 2.0 : 20.0, bottom: 8.0),
      child: Text(
        text.toUpperCase(),
        style: const TextStyle(
          fontFamily: 'monospace',
          fontSize: 11.5,
          letterSpacing: 1.2,
          fontWeight: FontWeight.w500,
          color: ClinicalReportsHudPalette.cyanTag,
        ),
      ),
    );
  }

  List<Widget> _buildFormattedReportParagraphs(String rawText) {
    final List<Widget> widgets = <Widget>[];
    final List<String> blocks = rawText
        .split(RegExp(r'\r?\n\s*\r?\n'))
        .map((String b) => b.trim())
        .where((String b) => b.isNotEmpty)
        .toList();

    for (int bIdx = 0; bIdx < blocks.length; bIdx++) {
      if (bIdx > 0) {
        widgets.add(const SizedBox(height: 12.0));
      }
      final lines = blocks[bIdx]
          .split(RegExp(r'\r?\n'))
          .map((String l) => l.trim())
          .where((String l) => l.isNotEmpty)
          .toList();

      for (int lIdx = 0; lIdx < lines.length; lIdx++) {
        final String line = lines[lIdx];
        if (line.startsWith('### ') ||
            line.startsWith('## ') ||
            line.startsWith('# ')) {
          final cleanHeading = line.replaceFirst(RegExp(r'^#+\s*'), '').trim();
          widgets.add(
            _buildReaderSubheading(
              cleanHeading,
              isFirst: bIdx == 0 && lIdx == 0,
            ),
          );
        } else if (line.startsWith('- ') ||
            line.startsWith('• ') ||
            line.startsWith('* ')) {
          if (lIdx > 0) widgets.add(const SizedBox(height: 6.0));
          final cleanBullet = line.substring(2).trim();
          widgets.add(_buildBulletLine(cleanBullet));
        } else {
          if (lIdx > 0) widgets.add(const SizedBox(height: 8.0));
          widgets.add(
            Text(
              line,
              style: const TextStyle(
                fontSize: 15.0,
                fontWeight: FontWeight.w400,
                height: 1.58,
                color: ClinicalReportsHudPalette.textBody,
              ),
            ),
          );
        }
      }
    }

    return widgets;
  }

  Widget _buildBulletLine(String text) {
    return Row(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: <Widget>[
        const Padding(
          padding: EdgeInsets.only(top: 1.0),
          child: Text(
            '•',
            style: TextStyle(
              fontSize: 15.0,
              height: 1.58,
              color: ClinicalReportsHudPalette.cyanAccent,
              fontWeight: FontWeight.w600,
            ),
          ),
        ),
        const SizedBox(width: 8.0),
        Expanded(
          child: Text(
            text,
            style: const TextStyle(
              fontSize: 15.0,
              fontWeight: FontWeight.w400,
              height: 1.58,
              color: ClinicalReportsHudPalette.textBody,
            ),
          ),
        ),
      ],
    );
  }

  // ---------------------------------------------------------------------------
  // STATE 2B — CLINICAL DOCUMENTS FOLDER (`SUMMARY // DOCUMENTS`)
  // ---------------------------------------------------------------------------

  Widget _buildDocumentsScreen() {
    return Column(
      key: const Key('clinical_reports_documents_view'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        _buildSubViewHeader(
          tag: 'SUMMARY // DOCUMENTS',
          title: 'Clinical Documents',
        ),
        const Divider(
          height: 1.0,
          thickness: 1.0,
          color: ClinicalReportsHudPalette.borderSubtle,
        ),
        if (_downloadFeedbackMessage != null)
          Container(
            key: const Key('clinical_documents_feedback_banner'),
            margin: const EdgeInsets.fromLTRB(18.0, 12.0, 18.0, 0.0),
            padding: const EdgeInsets.symmetric(
              horizontal: 12.0,
              vertical: 10.0,
            ),
            decoration: BoxDecoration(
              color: ClinicalReportsHudPalette.cardSurface,
              borderRadius: BorderRadius.circular(10.0),
              border: Border.all(
                color: _downloadFeedbackIsError
                    ? ClinicalReportsHudPalette.errorAccent
                        .withValues(alpha: 0.55)
                    : ClinicalReportsHudPalette.cyanAccent
                        .withValues(alpha: 0.45),
                width: 1.0,
              ),
            ),
            child: Row(
              children: <Widget>[
                Icon(
                  _downloadFeedbackIsError
                      ? Icons.error_outline_rounded
                      : Icons.check_circle_outline_rounded,
                  size: 16.0,
                  color: _downloadFeedbackIsError
                      ? ClinicalReportsHudPalette.errorAccent
                      : ClinicalReportsHudPalette.cyanAccent,
                ),
                const SizedBox(width: 8.0),
                Expanded(
                  child: Text(
                    _downloadFeedbackMessage!,
                    style: const TextStyle(
                      fontSize: 12.0,
                      height: 1.35,
                      color: ClinicalReportsHudPalette.textBody,
                    ),
                  ),
                ),
              ],
            ),
          ),
        Expanded(
          child: _buildDocumentsBody(),
        ),
      ],
    );
  }

  Widget _buildDocumentsBody() {
    if (widget.isLoadingDocuments && widget.documents.isEmpty) {
      return const Center(
        child: SizedBox(
          width: 24.0,
          height: 24.0,
          child: CircularProgressIndicator(
            strokeWidth: 2.0,
            color: ClinicalReportsHudPalette.cyanAccent,
          ),
        ),
      );
    }

    if (widget.documentsErrorMessage != null && widget.documents.isEmpty) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 28.0),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: <Widget>[
              Text(
                widget.documentsErrorMessage!,
                textAlign: TextAlign.center,
                style: const TextStyle(
                  fontSize: 13.0,
                  height: 1.45,
                  color: ClinicalReportsHudPalette.textMuted,
                ),
              ),
              if (widget.onRetryDocuments != null) ...<Widget>[
                const SizedBox(height: 14.0),
                GestureDetector(
                  key: const Key('clinical_documents_retry_btn'),
                  onTap: widget.onRetryDocuments,
                  child: Container(
                    padding: const EdgeInsets.symmetric(
                      horizontal: 14.0,
                      vertical: 8.0,
                    ),
                    decoration: BoxDecoration(
                      color: ClinicalReportsHudPalette.controlSurface,
                      borderRadius: BorderRadius.circular(8.0),
                      border: Border.all(
                        color: ClinicalReportsHudPalette.cyanAccent
                            .withValues(alpha: 0.45),
                      ),
                    ),
                    child: const Text(
                      'Retry',
                      style: TextStyle(
                        fontSize: 12.0,
                        color: ClinicalReportsHudPalette.cyanTag,
                        fontWeight: FontWeight.w500,
                      ),
                    ),
                  ),
                ),
              ],
            ],
          ),
        ),
      );
    }

    if (widget.documents.isEmpty) {
      return const Center(
        child: Padding(
          padding: EdgeInsets.symmetric(horizontal: 28.0),
          child: Text(
            'No clinical PDFs generated yet. Formal reports and dossiers issued by the Chief model will appear here.',
            key: Key('clinical_documents_empty_state'),
            textAlign: TextAlign.center,
            style: TextStyle(
              fontSize: 13.0,
              height: 1.5,
              color: ClinicalReportsHudPalette.textDim,
            ),
          ),
        ),
      );
    }

    return _buildFadedScrollArea(
      controller: _documentsScrollController,
      child: SingleChildScrollView(
        key: const Key('clinical_documents_list_scroll'),
        controller: _documentsScrollController,
        physics: const BouncingScrollPhysics(
          parent: AlwaysScrollableScrollPhysics(),
        ),
        padding: const EdgeInsets.fromLTRB(18.0, 16.0, 18.0, 24.0),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: <Widget>[
            for (int i = 0; i < widget.documents.length; i++) ...<Widget>[
              if (i > 0) const SizedBox(height: 10.0),
              _buildDocumentRow(widget.documents[i]),
            ],
          ],
        ),
      ),
    );
  }

  Widget _buildDocumentRow(ClientReferralDocumentItem doc) {
    final bool isDownloading = _downloadingDocIds.contains(doc.reportId);
    final bool isUnviewed = !widget.viewedDocumentIds.contains(doc.reportId);
    final bool isHighlighted = _highlightedCardId == 'doc_${doc.reportId}';
    final String formattedDate = _formatClinicalDate(
      doc.reportDate,
      fallbackIso: doc.createdAtUtc,
    );
    final String metaLine = formattedDate.isNotEmpty
        ? '$formattedDate • Chief Model Brief'
        : 'Chief Model Brief';

    return AnimatedContainer(
      key: Key('clinical_doc_row_${doc.reportId}'),
      duration: const Duration(milliseconds: 140),
      decoration: BoxDecoration(
        color: ClinicalReportsHudPalette.cardSurface.withValues(alpha: 0.90),
        borderRadius: BorderRadius.circular(12.0),
        border: Border.all(
          color: isHighlighted
              ? ClinicalReportsHudPalette.cyanAccent.withValues(alpha: 0.45)
              : ClinicalReportsHudPalette.borderSubtle,
          width: 1.0,
        ),
      ),
      child: Row(
        children: <Widget>[
          // Main document tap zone -> preview in existing medical document viewer
          Expanded(
            child: GestureDetector(
              key: Key('clinical_doc_open_${doc.reportId}'),
              behavior: HitTestBehavior.opaque,
              onTap: () => _handleOpenDocument(doc),
              child: Padding(
                padding: const EdgeInsets.fromLTRB(14.0, 12.0, 8.0, 12.0),
                child: Row(
                  children: <Widget>[
                    _buildPdfBadge(),
                    const SizedBox(width: 12.0),
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: <Widget>[
                          Row(
                            children: <Widget>[
                              Expanded(
                                child: Text(
                                  doc.title.trim().isNotEmpty
                                      ? doc.title.trim()
                                      : 'Clinical Observation Summary',
                                  maxLines: 2,
                                  overflow: TextOverflow.ellipsis,
                                  style: const TextStyle(
                                    fontSize: 15.0,
                                    fontWeight: FontWeight.w500,
                                    height: 1.25,
                                    color:
                                        ClinicalReportsHudPalette.textPrimary,
                                  ),
                                ),
                              ),
                              if (isUnviewed) ...<Widget>[
                                const SizedBox(width: 6.0),
                                Container(
                                  width: 6.0,
                                  height: 6.0,
                                  decoration: const BoxDecoration(
                                    color: ClinicalReportsHudPalette.cyanAccent,
                                    shape: BoxShape.circle,
                                  ),
                                ),
                              ],
                            ],
                          ),
                          const SizedBox(height: 4.0),
                          Text(
                            metaLine,
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(
                              fontSize: 12.0,
                              color: ClinicalReportsHudPalette.textMuted,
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

          // Right-hand recognizable linear downward Download arrow button
          Padding(
            padding: const EdgeInsets.only(right: 6.0),
            child: Semantics(
              button: true,
              label: 'Download PDF',
              child: GestureDetector(
                key: Key('clinical_doc_download_${doc.reportId}'),
                behavior: HitTestBehavior.opaque,
                onTap: isDownloading ? null : () => _handleDownloadPdf(doc),
                child: SizedBox(
                  width: 44.0,
                  height: 44.0,
                  child: Center(
                    child: Container(
                      width: 36.0,
                      height: 36.0,
                      decoration: BoxDecoration(
                        color: ClinicalReportsHudPalette.controlSurface
                            .withValues(alpha: 0.85),
                        borderRadius: BorderRadius.circular(10.0),
                        border: Border.all(
                          color: isDownloading
                              ? ClinicalReportsHudPalette.cyanAccent
                                  .withValues(alpha: 0.45)
                              : ClinicalReportsHudPalette.borderSubtle,
                          width: 1.0,
                        ),
                      ),
                      child: Center(
                        child: isDownloading
                            ? const SizedBox(
                                width: 15.0,
                                height: 15.0,
                                child: CircularProgressIndicator(
                                  strokeWidth: 1.8,
                                  color: ClinicalReportsHudPalette.cyanAccent,
                                ),
                              )
                            : const CustomPaint(
                                size: Size(17.0, 17.0),
                                painter: _LinearDownloadArrowPainter(
                                  color: ClinicalReportsHudPalette.textMuted,
                                ),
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
    );
  }

  // ---------------------------------------------------------------------------
  // SHARED SUB-HEADER & VISUAL PRIMITIVES
  // ---------------------------------------------------------------------------

  Widget _buildSubViewHeader({
    required String tag,
    required String title,
  }) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(12.0, 16.0, 62.0, 14.0),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.center,
        children: <Widget>[
          FadeTransition(
            opacity: _backButtonOpacity,
            child: Semantics(
              button: true,
              label: 'Back to Clinical Reports',
              child: GestureDetector(
                key: const Key('clinical_reports_back_btn'),
                behavior: HitTestBehavior.opaque,
                onTap: _navigateBackToRoot,
                child: SizedBox(
                  width: 44.0,
                  height: 44.0,
                  child: Center(
                    child: Container(
                      width: 32.0,
                      height: 32.0,
                      decoration: BoxDecoration(
                        color: ClinicalReportsHudPalette.controlSurface,
                        shape: BoxShape.circle,
                        border: Border.all(
                          color: ClinicalReportsHudPalette.borderSubtle,
                          width: 1.0,
                        ),
                      ),
                      child: const Icon(
                        Icons.chevron_left_rounded,
                        size: 20.0,
                        color: ClinicalReportsHudPalette.textMuted,
                      ),
                    ),
                  ),
                ),
              ),
            ),
          ),
          const SizedBox(width: 6.0),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: <Widget>[
                Text(
                  tag,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                    fontFamily: 'monospace',
                    fontSize: 11.0,
                    letterSpacing: 1.3,
                    fontWeight: FontWeight.w500,
                    color: ClinicalReportsHudPalette.cyanTag,
                  ),
                ),
                const SizedBox(height: 3.0),
                Text(
                  title,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                    fontSize: 20.0,
                    fontWeight: FontWeight.w500,
                    color: ClinicalReportsHudPalette.textPrimary,
                    height: 1.15,
                  ),
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildPdfBadge() {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 7.0, vertical: 4.0),
      decoration: BoxDecoration(
        color: ClinicalReportsHudPalette.bgObsidian,
        borderRadius: BorderRadius.circular(6.0),
        border: Border.all(
          color: ClinicalReportsHudPalette.cyanAccent.withValues(alpha: 0.40),
          width: 1.0,
        ),
      ),
      child: const Text(
        'PDF',
        style: TextStyle(
          fontFamily: 'monospace',
          fontSize: 10.0,
          letterSpacing: 0.8,
          fontWeight: FontWeight.w600,
          color: ClinicalReportsHudPalette.cyanTag,
        ),
      ),
    );
  }

  Widget _buildFadedScrollArea({
    required ScrollController controller,
    required Widget child,
  }) {
    return ShaderMask(
      shaderCallback: (Rect bounds) {
        final double h = bounds.height <= 0 ? 1.0 : bounds.height;
        final double edgeStop = (16.0 / h).clamp(0.02, 0.14);
        return LinearGradient(
          begin: Alignment.topCenter,
          end: Alignment.bottomCenter,
          colors: const <Color>[
            Colors.transparent,
            Colors.white,
            Colors.white,
            Colors.transparent,
          ],
          stops: <double>[0.0, edgeStop, 1.0 - edgeStop, 1.0],
        ).createShader(bounds);
      },
      blendMode: BlendMode.dstIn,
      child: RawScrollbar(
        controller: controller,
        thumbVisibility: true,
        thickness: 3.0,
        radius: const Radius.circular(2.0),
        padding: const EdgeInsets.only(right: 4.0, top: 10.0, bottom: 10.0),
        thumbColor:
            ClinicalReportsHudPalette.cyanAccent.withValues(alpha: 0.40),
        child: child,
      ),
    );
  }
}

/// Internal view-model for the currently open report in State 2A.
class _SelectedReportData {
  final ClientModelReportResponse report;
  final bool isBaseline;
  final bool isNeo;
  final String? sprintId;
  final String headerTag;
  final String headerTitle;

  const _SelectedReportData({
    required this.report,
    required this.isBaseline,
    required this.isNeo,
    this.sprintId,
    required this.headerTag,
    required this.headerTitle,
  });

  factory _SelectedReportData.baseline({
    required ClientModelReportResponse report,
    required bool isNeo,
  }) {
    final date = _formatClinicalDate(
      report.content.reportDate,
      fallbackUtc: report.createdAt,
    ).toUpperCase();
    final prefix = isNeo ? 'NEO' : 'BASELINE';
    return _SelectedReportData(
      report: report,
      isBaseline: true,
      isNeo: isNeo,
      headerTag: date.isNotEmpty ? '$prefix • $date' : prefix,
      headerTitle: isNeo ? 'NEO Consilium' : 'Primary Consilium',
    );
  }

  factory _SelectedReportData.weekly(ClinicalWeeklyReportEntry entry) {
    final date = _formatClinicalDate(
      entry.displayDate ?? entry.report.content.reportDate,
      fallbackUtc: entry.report.createdAt,
    ).toUpperCase();
    return _SelectedReportData(
      report: entry.report,
      isBaseline: false,
      isNeo: false,
      sprintId: entry.sprintId,
      headerTag: date.isNotEmpty ? 'WEEKLY • $date' : 'WEEKLY',
      headerTitle: entry.formattedTitle,
    );
  }
}

/// Minimalist thin linear downward arrow Download icon (arrow shaft + V-head + tray).
class _LinearDownloadArrowPainter extends CustomPainter {
  const _LinearDownloadArrowPainter({required this.color});

  final Color color;

  @override
  void paint(Canvas canvas, Size size) {
    final Paint paint = Paint()
      ..color = color
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.65
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round;

    final double cx = size.width * 0.5;
    final double topY = size.height * 0.14;
    final double tipY = size.height * 0.66;
    final double headSpread = size.width * 0.24;
    final double headStartY = size.height * 0.44;
    final double trayY = size.height * 0.86;
    final double trayLeft = size.width * 0.18;
    final double trayRight = size.width * 0.82;

    // Vertical downward shaft
    canvas.drawLine(Offset(cx, topY), Offset(cx, tipY), paint);

    // Downward arrowhead
    final Path head = Path()
      ..moveTo(cx - headSpread, headStartY)
      ..lineTo(cx, tipY)
      ..lineTo(cx + headSpread, headStartY);
    canvas.drawPath(head, paint);

    // Crisp horizontal download base line
    canvas.drawLine(Offset(trayLeft, trayY), Offset(trayRight, trayY), paint);
  }

  @override
  bool shouldRepaint(covariant _LinearDownloadArrowPainter oldDelegate) =>
      oldDelegate.color != color;
}

const List<String> _kShortMonths = <String>[
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
];

/// Formats real Backend date strings (`YYYY-MM-DD` or ISO-8601) as `Dec 01, 2026`.
/// Never fabricates dates or ranges when unavailable.
String _formatClinicalDate(
  String? rawDate, {
  DateTime? fallbackUtc,
  String? fallbackIso,
}) {
  final String trimmed = (rawDate ?? '').trim();
  if (trimmed.isNotEmpty) {
    final parsed = DateTime.tryParse(trimmed);
    if (parsed != null) {
      return _formatDateTime(parsed);
    }
    // Preserve non-ISO date label verbatim if Backend returned one
    return trimmed;
  }

  if (fallbackIso != null && fallbackIso.trim().isNotEmpty) {
    final parsed = DateTime.tryParse(fallbackIso.trim());
    if (parsed != null) {
      return _formatDateTime(parsed);
    }
  }

  if (fallbackUtc != null) {
    return _formatDateTime(fallbackUtc);
  }

  return '';
}

String _formatDateTime(DateTime dt) {
  final String month = _kShortMonths[(dt.month - 1).clamp(0, 11)];
  final String day = dt.day.toString().padLeft(2, '0');
  return '$month $day, ${dt.year}';
}
