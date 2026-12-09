import 'dart:async';
import 'dart:math' as math;
import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../services/api/wellness_api_models.dart';
import '../services/wellness_read_state_store.dart';

/// Exact approved first-day pending copy from `AEGIS_SMART_WATCH_WELLNESS_HUD_FINAL_GUIDE_RU.md` §6.3.
const String kWellnessFirstDayPendingCopy =
    '24-hour telemetry cycle in progress. Your first Wellness synthesis will appear here once baseline analysis is complete.';

/// Visual palette constants matching `AEGIS_SMART_WATCH_WELLNESS_HUD_FINAL_GUIDE_RU.md`,
/// `ClinicalReportsHudPalette`, and `UploadsLabsHudPalette`.
class SmartWatchWellnessHudPalette {
  const SmartWatchWellnessHudPalette._();

  static const Color bgObsidian = Color(0xFF080B10);
  static const Color cardSurface = Color(0xFF0E131A);
  static const Color controlSurface = Color(0xFF11161F);
  static const Color borderSubtle = Color(0xFF222B38);
  static const Color cyanAccent = Color(0xFF2CE8F5);
  static const Color cyanTag = Color(0xFF7CEFF8);
  static const Color textPrimary = Color(0xFFFFFFFF);
  static const Color textBody = Color(0xFFEAECEF);
  static const Color textMuted = Color(0xFF8A94A6);
  static const Color textDim = Color(0xFF566070);
}

/// Callback signature for fetching a specific day's CLIENT_FACING Wellness report from Backend.
typedef WellnessFetchDailyReportCallback = Future<WellnessDailyReportDetailResponse>
    Function(int calendarWeek, int calendarDay);

/// Callback signature for refreshing the active Wellness Journal & sync status from Backend.
typedef WellnessRefreshJournalCallback = Future<void> Function();

/// Callback signature for marking a real CLIENT_FACING report as read after successful display.
typedef WellnessMarkReportReadCallback = Future<void> Function({
  required String cycleId,
  required int calendarWeek,
  required int calendarDay,
  required String reportId,
  String? updatedAtUtc,
});

/// Internal navigation depth inside [SmartWatchWellnessHud].
enum _WellnessHudLevel {
  weeks, // Level 1: WEEKLY LOGS
  days, // Level 2: Daily Reports
  report, // Level 3: Wellness Report
}

/// Smart Watch / Wellness Journal HUD — 3-level Obsidian Glass overlay.
///
/// Architectural guarantees:
/// - Dashboard stays at 1.0x scale (zero anatomical camera zoom).
/// - Scrim `#080B10` at 0.58 opacity; tap scrim closes HUD from any level.
/// - Centered glass container: width `min(90% screen, screen - 36px)` (never overflows S24+),
///   height 78% of safe area, radius 18, `BackdropFilter(sigmaX: 18, sigmaY: 18)`,
///   `#080B10` at 0.84 opacity, 1px `#222B38` side borders, 2px glowing `#2CE8F5` top/bottom edges.
/// - Symmetric Y-axis reveal via `ClipRect + Align(heightFactor)` (280ms, `Curves.easeOutCubic`,
///   NEVER `Transform.scaleY`).
/// - Stationary outer glass container and stationary top-right `×` button across all 3 levels.
/// - Horizontal inner slide + fade transitions (`280ms`, `Curves.easeOutCubic`) inside `ClipRect`.
/// - System Back via `PopScope`: Level 3 → Level 2 → Level 1 → close HUD.
/// - Strictly read-only consumer of existing Wellness Backend APIs (`Week → Day → User Report`).
class SmartWatchWellnessHud extends StatefulWidget {
  const SmartWatchWellnessHud({
    super.key,
    required this.patientId,
    required this.journal,
    this.syncStatus,
    this.isLoadingJournal = false,
    this.journalErrorMessage,
    required this.readStateStore,
    required this.onCloseComplete,
    required this.onRefreshJournal,
    required this.onFetchDailyReport,
    required this.onMarkReportRead,
    this.initialCalendarWeek,
    this.initialCalendarDay,
  });

  final String? patientId;
  final WellnessJournalResponse? journal;
  final WellnessSyncStatusResponse? syncStatus;
  final bool isLoadingJournal;
  final String? journalErrorMessage;
  final WellnessReadStateStore readStateStore;
  final VoidCallback onCloseComplete;
  final WellnessRefreshJournalCallback onRefreshJournal;
  final WellnessFetchDailyReportCallback onFetchDailyReport;
  final WellnessMarkReportReadCallback onMarkReportRead;
  final int? initialCalendarWeek;
  final int? initialCalendarDay;

  @override
  State<SmartWatchWellnessHud> createState() => _SmartWatchWellnessHudState();
}

class _SmartWatchWellnessHudState extends State<SmartWatchWellnessHud>
    with TickerProviderStateMixin {
  /// Open/Close choreography:
  /// - Scrim fade:       0..35%
  /// - Cyan axis line:   5..48%
  /// - Glass Y expand:   28..95% of 420ms (~280ms, Curves.easeOutCubic) via ClipRect + Align
  /// - Content fade:     60..100%
  late final AnimationController _shellController;
  late final Animation<double> _scrimOpacity;
  late final Animation<double> _axisWidthFactor;
  late final Animation<double> _axisFadeIn;
  late final Animation<double> _axisFadeOut;
  late final Animation<double> _sheetHeightFactor;
  late final Animation<double> _contentOpacity;

  /// Horizontal inner slide between Level 1 ↔ Level 2 ↔ Level 3 (280ms, Curves.easeOutCubic).
  late final AnimationController _slideController;
  late final Animation<double> _slideProgress;

  final ScrollController _weeksScrollController = ScrollController();
  final ScrollController _daysScrollController = ScrollController();
  final ScrollController _reportScrollController = ScrollController();

  _WellnessHudLevel _currentLevel = _WellnessHudLevel.weeks;
  _WellnessHudLevel? _outgoingLevel;
  bool _slideForward = true;
  bool _isHorizontalAnimating = false;
  bool _isClosing = false;

  int? _selectedWeekNumber;
  int? _outgoingWeekNumber;
  WellnessJournalDayEntry? _selectedDayEntry;
  WellnessJournalDayEntry? _outgoingDayEntry;

  // Level 3 remote detail state
  WellnessDailyReportDetailResponse? _activeReportDetail;
  WellnessDailyReportDetailResponse? _outgoingReportDetail;
  bool _isLoadingReportDetail = false;
  String? _reportDetailError;
  int _reportFetchEpoch = 0;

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
      duration: const Duration(milliseconds: 420),
      reverseDuration: const Duration(milliseconds: 340),
    );

    _scrimOpacity = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.0, 0.35, curve: Curves.easeOut),
      reverseCurve: const Interval(0.0, 0.40, curve: Curves.easeIn),
    );

    _axisWidthFactor = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.08, 0.32, curve: Curves.easeOutCubic),
      reverseCurve: const Interval(0.08, 0.32, curve: Curves.easeInCubic),
    );

    _axisFadeIn = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.05, 0.22, curve: Curves.easeOut),
    );

    _axisFadeOut = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.32, 0.48, curve: Curves.easeIn),
    );

    // 0.28..0.95 of 420ms == 281ms (280ms Curves.easeOutCubic Y-axis reveal)
    _sheetHeightFactor = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.28, 0.95, curve: Curves.easeOutCubic),
      reverseCurve: const Interval(0.28, 0.95, curve: Curves.easeInCubic),
    );

    _contentOpacity = CurvedAnimation(
      parent: _shellController,
      curve: const Interval(0.60, 1.0, curve: Curves.easeOut),
      reverseCurve: const Interval(0.60, 1.0, curve: Curves.easeIn),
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

    widget.readStateStore.addListener(_onReadStateChanged);
    _shellController.forward();

    // NOTIF-01: If opened from a Wellness Daily notification deep link, navigate directly
    // to Level 3 for the requested `(initialCalendarWeek, initialCalendarDay)` report.
    if (widget.initialCalendarWeek != null && widget.initialCalendarDay != null) {
      final int targetW = widget.initialCalendarWeek!;
      final int targetD = widget.initialCalendarDay!;
      final existingDay = widget.journal != null
          ? _findDayInJournal(widget.journal!, targetW, targetD)
          : null;
      final syntheticDay = existingDay ??
          WellnessJournalDayEntry(
            calendarWeek: targetW,
            calendarDay: targetD,
            status: WellnessDayStatus.ready,
          );
      _selectedWeekNumber = targetW;
      _selectedDayEntry = syntheticDay;
      _currentLevel = _WellnessHudLevel.report;
      _isLoadingReportDetail = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted || _isClosing) return;
        unawaited(_fetchAndDisplayDayReport(syntheticDay));
      });
    }
  }

  @override
  void didUpdateWidget(covariant SmartWatchWellnessHud oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (!identical(oldWidget.readStateStore, widget.readStateStore)) {
      oldWidget.readStateStore.removeListener(_onReadStateChanged);
      widget.readStateStore.addListener(_onReadStateChanged);
    }

    // If active patient or cycle changed (e.g., NEO cycle activated or patient switched), reset safely to Level 1
    final oldPatient = (oldWidget.patientId ?? '').trim();
    final newPatient = (widget.patientId ?? '').trim();
    final oldCycle = (oldWidget.journal?.cycleId ?? '').trim();
    final newCycle = (widget.journal?.cycleId ?? '').trim();
    final bool patientChanged = oldPatient != newPatient;
    final bool cycleChanged =
        oldCycle.isNotEmpty && newCycle.isNotEmpty && oldCycle != newCycle;
    if (patientChanged || cycleChanged) {
      _reportFetchEpoch++;
      setState(() {
        _currentLevel = _WellnessHudLevel.weeks;
        _outgoingLevel = null;
        _selectedWeekNumber = null;
        _selectedDayEntry = null;
        _activeReportDetail = null;
        _isLoadingReportDetail = false;
        _reportDetailError = null;
      });
    } else if (_selectedDayEntry != null && widget.journal != null) {
      // Refresh selected day snapshot from updated journal without resetting reader
      final updated = _findDayInJournal(
        widget.journal!,
        _selectedDayEntry!.calendarWeek,
        _selectedDayEntry!.calendarDay,
      );
      if (updated != null) {
        _selectedDayEntry = updated;
      }
    }
  }

  void _onReadStateChanged() {
    if (mounted) {
      setState(() {});
    }
  }

  @override
  void dispose() {
    widget.readStateStore.removeListener(_onReadStateChanged);
    _shellController.dispose();
    _slideController.dispose();
    _weeksScrollController.dispose();
    _daysScrollController.dispose();
    _reportScrollController.dispose();
    super.dispose();
  }

  WellnessJournalWeekGroup? _findWeekInJournal(
    WellnessJournalResponse? journal,
    int? weekNumber,
  ) {
    if (journal == null || weekNumber == null) return null;
    for (final w in journal.weeks) {
      if (w.weekNumber == weekNumber) return w;
    }
    return null;
  }

  WellnessJournalDayEntry? _findDayInJournal(
    WellnessJournalResponse journal,
    int weekNumber,
    int dayNumber,
  ) {
    final w = _findWeekInJournal(journal, weekNumber);
    if (w == null) return null;
    for (final d in w.days) {
      if (d.calendarDay == dayNumber) return d;
    }
    return null;
  }

  Future<void> _closeHud() async {
    if (_isClosing) return;
    _isClosing = true;
    _reportFetchEpoch++;
    try {
      HapticFeedback.lightImpact();
    } catch (_) {}
    await _shellController.reverse();
    if (!mounted) return;
    widget.onCloseComplete();
  }

  Future<void> _handleBackNavigation() async {
    if (_isBusyAnimating) return;
    if (_currentLevel == _WellnessHudLevel.report) {
      // Cancel any in-flight report fetch immediately so it can NEVER mark read
      // after the user has navigated away from Level 3.
      _reportFetchEpoch++;
      await _animateToLevel(
        targetLevel: _WellnessHudLevel.days,
        forward: false,
      );
    } else if (_currentLevel == _WellnessHudLevel.days) {
      await _animateToLevel(
        targetLevel: _WellnessHudLevel.weeks,
        forward: false,
      );
    } else {
      await _closeHud();
    }
  }

  Future<void> _openWeek(WellnessJournalWeekGroup week) async {
    if (_isBusyAnimating) return;
    try {
      HapticFeedback.selectionClick();
    } catch (_) {}
    _selectedWeekNumber = week.weekNumber;
    if (_daysScrollController.hasClients) {
      _daysScrollController.jumpTo(0.0);
    }
    await _animateToLevel(
      targetLevel: _WellnessHudLevel.days,
      forward: true,
    );
  }

  Future<void> _openDayReport(WellnessJournalDayEntry day) async {
    if (_isBusyAnimating) return;
    try {
      HapticFeedback.selectionClick();
    } catch (_) {}

    _selectedWeekNumber = day.calendarWeek;
    _selectedDayEntry = day;
    _activeReportDetail = null;
    _reportDetailError = null;
    _isLoadingReportDetail = true;

    if (_reportScrollController.hasClients) {
      _reportScrollController.jumpTo(0.0);
    }

    // Transition synchronously into Level 3 first so `_currentLevel == report`
    // is established before the fetch begins.
    final Future<void> slideFuture = _animateToLevel(
      targetLevel: _WellnessHudLevel.report,
      forward: true,
    );
    final Future<void> fetchFuture = _fetchAndDisplayDayReport(day);
    await Future.wait<void>(<Future<void>>[slideFuture, fetchFuture]);
  }

  Future<void> _fetchAndDisplayDayReport(WellnessJournalDayEntry day) async {
    final int fetchEpoch = ++_reportFetchEpoch;
    final String expectedCycleId = widget.journal?.cycleId ?? '';
    if (mounted) {
      setState(() {
        _isLoadingReportDetail = true;
        _reportDetailError = null;
      });
    }

    try {
      final detail = await widget.onFetchDailyReport(
        day.calendarWeek,
        day.calendarDay,
      );
      if (!mounted ||
          _reportFetchEpoch != fetchEpoch ||
          _currentLevel != _WellnessHudLevel.report ||
          _isClosing) {
        return;
      }
      if (expectedCycleId.isNotEmpty &&
          detail.cycleId.trim().isNotEmpty &&
          detail.cycleId.trim() != expectedCycleId) {
        return;
      }

      setState(() {
        _activeReportDetail = detail;
        _isLoadingReportDetail = false;
        _reportDetailError = null;
      });

      // Reset scroll position strictly to top (0.0) when report content renders
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted ||
            _reportFetchEpoch != fetchEpoch ||
            _currentLevel != _WellnessHudLevel.report) {
          return;
        }
        if (_reportScrollController.hasClients) {
          _reportScrollController.jumpTo(0.0);
        }
      });

      // Mark read ONLY after successful fetch and actual display on Level 3
      // of a real CLIENT_FACING ready report.
      final String? resolvedReportId =
          (detail.reportId ?? day.reportId)?.trim();
      final String resolvedCycleId =
          detail.cycleId.trim().isNotEmpty ? detail.cycleId.trim() : expectedCycleId;
      if (detail.status == WellnessDayStatus.ready &&
          detail.report != null &&
          resolvedReportId != null &&
          resolvedReportId.isNotEmpty &&
          resolvedCycleId.isNotEmpty) {
        await widget.onMarkReportRead(
          cycleId: resolvedCycleId,
          calendarWeek: detail.calendarWeek,
          calendarDay: detail.calendarDay,
          reportId: resolvedReportId,
          updatedAtUtc: detail.createdAtUtc ?? day.updatedAtUtc,
        );
        // If server published a newer report version than the cached journal snapshot,
        // refresh the journal so Level 1/2 badges & dots reflect the latest version.
        final bool reportVersionChanged =
            (day.reportId != null &&
                day.reportId!.trim().isNotEmpty &&
                day.reportId!.trim() != resolvedReportId) ||
            (detail.createdAtUtc != null &&
                day.updatedAtUtc != null &&
                detail.createdAtUtc!.trim() != day.updatedAtUtc!.trim());
        if (reportVersionChanged && mounted && !_isClosing) {
          unawaited(widget.onRefreshJournal());
        }
      }
    } catch (_) {
      // NEVER mark read on load error!
      if (!mounted ||
          _reportFetchEpoch != fetchEpoch ||
          _currentLevel != _WellnessHudLevel.report ||
          _isClosing) {
        return;
      }
      setState(() {
        _isLoadingReportDetail = false;
        _reportDetailError =
            'Unable to load this Wellness report right now. Please try again.';
      });
    }
  }

  Future<void> _animateToLevel({
    required _WellnessHudLevel targetLevel,
    required bool forward,
  }) async {
    if (_isHorizontalAnimating || _currentLevel == targetLevel) return;

    if (_currentLevel == _WellnessHudLevel.report &&
        targetLevel != _WellnessHudLevel.report) {
      _reportFetchEpoch++;
    }

    setState(() {
      _outgoingLevel = _currentLevel;
      _outgoingWeekNumber = _selectedWeekNumber;
      _outgoingDayEntry = _selectedDayEntry;
      _outgoingReportDetail = _activeReportDetail;
      _currentLevel = targetLevel;
      _slideForward = forward;
      _isHorizontalAnimating = true;
    });

    _slideController.value = 0.0;
    await _slideController.forward();
    if (!mounted) return;

    setState(() {
      _outgoingLevel = null;
      _outgoingWeekNumber = null;
      _outgoingDayEntry = null;
      _outgoingReportDetail = null;
      _isHorizontalAnimating = false;
      if (targetLevel == _WellnessHudLevel.weeks) {
        _selectedDayEntry = null;
        _activeReportDetail = null;
        _isLoadingReportDetail = false;
        _reportDetailError = null;
      } else if (targetLevel == _WellnessHudLevel.days) {
        _activeReportDetail = null;
        _isLoadingReportDetail = false;
        _reportDetailError = null;
      }
    });
  }

  @override
  Widget build(BuildContext context) {
    final MediaQueryData mq = MediaQuery.of(context);
    final double screenWidth = mq.size.width;
    final double safeHeight =
        math.max(1.0, mq.size.height - mq.padding.top - mq.padding.bottom);

    // Guarantee <= 90% screen width AND >= 18px horizontal margin on each side,
    // while safely guarding narrow / landscape / multi-window split-screen bounds
    // so `clamp` can never throw ArgumentError.
    final double maxHudWidth = math.max(
      1.0,
      math.min(screenWidth * 0.90, screenWidth - 36.0),
    );
    final double minHudWidth = math.min(260.0, maxHudWidth);
    final double hudWidth = maxHudWidth.clamp(minHudWidth, maxHudWidth);

    final double maxHudHeight = math.max(1.0, safeHeight - 24.0);
    final double minHudHeight = math.min(360.0, maxHudHeight);
    final double hudHeight =
        (safeHeight * 0.78).clamp(minHudHeight, maxHudHeight);

    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (bool didPop, Object? result) {
        if (didPop) return;
        _handleBackNavigation();
      },
      child: Material(
        type: MaterialType.transparency,
        child: Stack(
          fit: StackFit.expand,
          children: <Widget>[
            // Scrim over Dashboard (0.58 opacity); tap closes HUD from any level
            AnimatedBuilder(
              animation: _scrimOpacity,
              builder: (BuildContext context, _) {
                return GestureDetector(
                  key: const Key('wellness_hud_scrim'),
                  behavior: HitTestBehavior.opaque,
                  onTap: _closeHud,
                  child: Container(
                    color: SmartWatchWellnessHudPalette.bgObsidian
                        .withValues(alpha: 0.58 * _scrimOpacity.value),
                  ),
                );
              },
            ),

            // Centered HUD Shell
            SafeArea(
              child: Center(
                child: SizedBox(
                  width: hudWidth,
                  height: hudHeight,
                  child: AnimatedBuilder(
                    animation: _shellController,
                    builder: (BuildContext context, _) {
                      final double axisOpacity =
                          (_axisFadeIn.value * (1.0 - _axisFadeOut.value))
                              .clamp(0.0, 1.0);
                      final double hFactor =
                          _sheetHeightFactor.value.clamp(0.0, 1.0);

                      return Stack(
                        alignment: Alignment.center,
                        children: <Widget>[
                          // Vertical reveal via ClipRect + Align(heightFactor) — NO Transform.scaleY!
                          if (hFactor > 0.001)
                            ClipRect(
                              key: const Key('wellness_hud_clip_reveal'),
                              child: Align(
                                alignment: Alignment.center,
                                heightFactor: hFactor,
                                child: SizedBox(
                                  width: hudWidth,
                                  height: hudHeight,
                                  child: _buildObsidianGlassContainer(
                                    child: Opacity(
                                      opacity: _contentOpacity.value
                                          .clamp(0.0, 1.0),
                                      child: _buildHudInterior(),
                                    ),
                                  ),
                                ),
                              ),
                            ),

                          // Central horizontal cyan axis line at open start
                          if (axisOpacity > 0.01)
                            IgnorePointer(
                              child: Opacity(
                                opacity: axisOpacity,
                                child: FractionallySizedBox(
                                  widthFactor: _axisWidthFactor.value
                                      .clamp(0.0, 1.0),
                                  child: Container(
                                    height: 2.0,
                                    decoration: BoxDecoration(
                                      color: SmartWatchWellnessHudPalette
                                          .cyanAccent,
                                      boxShadow: <BoxShadow>[
                                        BoxShadow(
                                          color: SmartWatchWellnessHudPalette
                                              .cyanAccent
                                              .withValues(alpha: 0.55),
                                          blurRadius: 12.0,
                                          spreadRadius: 1.0,
                                        ),
                                      ],
                                    ),
                                  ),
                                ),
                              ),
                            ),
                        ],
                      );
                    },
                  ),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildObsidianGlassContainer({required Widget child}) {
    return Container(
      key: const Key('wellness_hud_glass_shell'),
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(18.0),
        boxShadow: <BoxShadow>[
          BoxShadow(
            color: Colors.black.withValues(alpha: 0.55),
            blurRadius: 24.0,
            offset: const Offset(0.0, 12.0),
          ),
        ],
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(18.0),
        child: BackdropFilter(
          filter: ui.ImageFilter.blur(sigmaX: 18.0, sigmaY: 18.0),
          child: Container(
            decoration: BoxDecoration(
              color: SmartWatchWellnessHudPalette.bgObsidian
                  .withValues(alpha: 0.84),
              borderRadius: BorderRadius.circular(18.0),
              border: Border.all(
                color: SmartWatchWellnessHudPalette.borderSubtle,
                width: 1.0,
              ),
            ),
            child: Stack(
              fit: StackFit.expand,
              children: <Widget>[
                // Main HUD content
                child,

                // Top 2px glowing cyan edge
                Positioned(
                  top: 0.0,
                  left: 0.0,
                  right: 0.0,
                  child: IgnorePointer(
                    child: Container(
                      height: 2.0,
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          colors: <Color>[
                            SmartWatchWellnessHudPalette.cyanAccent
                                .withValues(alpha: 0.15),
                            SmartWatchWellnessHudPalette.cyanAccent
                                .withValues(alpha: 0.85),
                            SmartWatchWellnessHudPalette.cyanAccent
                                .withValues(alpha: 0.15),
                          ],
                        ),
                        boxShadow: <BoxShadow>[
                          BoxShadow(
                            color: SmartWatchWellnessHudPalette.cyanAccent
                                .withValues(alpha: 0.45),
                            blurRadius: 10.0,
                            spreadRadius: 0.5,
                          ),
                        ],
                      ),
                    ),
                  ),
                ),

                // Bottom 2px glowing cyan edge
                Positioned(
                  bottom: 0.0,
                  left: 0.0,
                  right: 0.0,
                  child: IgnorePointer(
                    child: Container(
                      height: 2.0,
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          colors: <Color>[
                            SmartWatchWellnessHudPalette.cyanAccent
                                .withValues(alpha: 0.15),
                            SmartWatchWellnessHudPalette.cyanAccent
                                .withValues(alpha: 0.85),
                            SmartWatchWellnessHudPalette.cyanAccent
                                .withValues(alpha: 0.15),
                          ],
                        ),
                        boxShadow: <BoxShadow>[
                          BoxShadow(
                            color: SmartWatchWellnessHudPalette.cyanAccent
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

  Widget _buildHudInterior() {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        _buildStationaryHeader(),
        Container(
          height: 1.0,
          color: SmartWatchWellnessHudPalette.borderSubtle,
        ),
        Expanded(
          child: ClipRect(
            child: AnimatedBuilder(
              animation: _slideProgress,
              builder: (BuildContext context, _) {
                final double t = _slideProgress.value;
                if (!_isHorizontalAnimating || _outgoingLevel == null) {
                  return _buildLevelBody(
                    level: _currentLevel,
                    weekNumber: _selectedWeekNumber,
                    dayEntry: _selectedDayEntry,
                    reportDetail: _activeReportDetail,
                    isActive: true,
                  );
                }

                // Going deeper: outgoing 0.0 -> -0.28, incoming 1.0 -> 0.0
                // Going back:   outgoing 0.0 -> 1.0,   incoming -0.28 -> 0.0
                final Offset outgoingOffset = _slideForward
                    ? Offset(-0.28 * t, 0.0)
                    : Offset(1.0 * t, 0.0);
                final Offset incomingOffset = _slideForward
                    ? Offset(1.0 - t, 0.0)
                    : Offset(-0.28 * (1.0 - t), 0.0);
                final double outgoingAlpha = (1.0 - t).clamp(0.0, 1.0);
                final double incomingAlpha = t.clamp(0.0, 1.0);

                return Stack(
                  fit: StackFit.expand,
                  children: <Widget>[
                    IgnorePointer(
                      child: FractionalTranslation(
                        translation: outgoingOffset,
                        child: Opacity(
                          opacity: outgoingAlpha,
                          child: _buildLevelBody(
                            level: _outgoingLevel!,
                            weekNumber: _outgoingWeekNumber,
                            dayEntry: _outgoingDayEntry,
                            reportDetail: _outgoingReportDetail,
                            isActive: false,
                          ),
                        ),
                      ),
                    ),
                    FractionalTranslation(
                      translation: incomingOffset,
                      child: Opacity(
                        opacity: incomingAlpha,
                        child: _buildLevelBody(
                          level: _currentLevel,
                          weekNumber: _selectedWeekNumber,
                          dayEntry: _selectedDayEntry,
                          reportDetail: _activeReportDetail,
                          isActive: true,
                        ),
                      ),
                    ),
                  ],
                );
              },
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildStationaryHeader() {
    final bool showBack = _currentLevel != _WellnessHudLevel.weeks;
    final String weekPad =
        (_selectedWeekNumber ?? 1).toString().padLeft(2, '0');
    final String dayPad =
        (_selectedDayEntry?.calendarDay ?? 1).toString().padLeft(2, '0');

    final String tagText;
    final String titleText;
    final double titleFontSize;
    switch (_currentLevel) {
      case _WellnessHudLevel.weeks:
        tagText = 'AEGIS // WELLNESS';
        titleText = 'Smart Watch';
        titleFontSize = 23.0;
        break;
      case _WellnessHudLevel.days:
        tagText = 'WELLNESS // WEEK $weekPad';
        titleText = 'Daily Reports';
        titleFontSize = 20.0;
        break;
      case _WellnessHudLevel.report:
        tagText = 'WEEK $weekPad • DAY $dayPad';
        titleText = 'Wellness Report';
        titleFontSize = 20.0;
        break;
    }

    return Padding(
      padding: const EdgeInsets.fromLTRB(16.0, 14.0, 12.0, 12.0),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.center,
        children: <Widget>[
          if (showBack) ...<Widget>[
            _buildCircularIconButton(
              key: const Key('wellness_hud_back_button'),
              icon: Icons.chevron_left_rounded,
              semanticLabel: 'Back',
              onTap: _handleBackNavigation,
            ),
            const SizedBox(width: 8.0),
          ],
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: <Widget>[
                Text(
                  tagText,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                    fontFamily: 'monospace',
                    fontSize: 11.0,
                    fontWeight: FontWeight.w500,
                    letterSpacing: 1.2,
                    color: SmartWatchWellnessHudPalette.cyanTag,
                    height: 1.15,
                  ),
                ),
                const SizedBox(height: 3.0),
                Text(
                  titleText,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontSize: titleFontSize,
                    fontWeight: FontWeight.w600,
                    color: SmartWatchWellnessHudPalette.textPrimary,
                    height: 1.18,
                    letterSpacing: -0.2,
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(width: 8.0),
          // Stationary close button × (32x32 visible, >= 44x44 tap target)
          _buildCircularIconButton(
            key: const Key('wellness_hud_close_button'),
            icon: Icons.close_rounded,
            semanticLabel: 'Close Wellness Journal',
            onTap: _closeHud,
          ),
        ],
      ),
    );
  }

  Widget _buildCircularIconButton({
    required Key key,
    required IconData icon,
    required String semanticLabel,
    required VoidCallback onTap,
  }) {
    return Semantics(
      button: true,
      label: semanticLabel,
      child: GestureDetector(
        key: key,
        behavior: HitTestBehavior.opaque,
        onTap: onTap,
        child: SizedBox(
          width: 44.0,
          height: 44.0,
          child: Center(
            child: Container(
              width: 32.0,
              height: 32.0,
              decoration: BoxDecoration(
                color: SmartWatchWellnessHudPalette.controlSurface,
                shape: BoxShape.circle,
                border: Border.all(
                  color: SmartWatchWellnessHudPalette.borderSubtle,
                  width: 1.0,
                ),
              ),
              child: Icon(
                icon,
                size: 18.0,
                color: SmartWatchWellnessHudPalette.textPrimary,
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildLevelBody({
    required _WellnessHudLevel level,
    required int? weekNumber,
    required WellnessJournalDayEntry? dayEntry,
    required WellnessDailyReportDetailResponse? reportDetail,
    required bool isActive,
  }) {
    switch (level) {
      case _WellnessHudLevel.weeks:
        return _buildWeeksLevel(isActive: isActive);
      case _WellnessHudLevel.days:
        return _buildDaysLevel(weekNumber: weekNumber, isActive: isActive);
      case _WellnessHudLevel.report:
        return _buildReportLevel(
          dayEntry: dayEntry,
          reportDetail: reportDetail,
          isActive: isActive,
        );
    }
  }

  // ===========================================================================
  // LEVEL 1: WEEKLY LOGS
  // ===========================================================================

  Widget _buildWeeksLevel({required bool isActive}) {
    final WellnessJournalResponse? journal = widget.journal;
    final bool isSyncProcessing =
        widget.syncStatus?.journalState == WellnessDayStatus.processing;

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        Padding(
          padding: const EdgeInsets.fromLTRB(18.0, 14.0, 18.0, 8.0),
          child: Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: <Widget>[
              const Text(
                'WEEKLY LOGS',
                style: TextStyle(
                  fontSize: 11.0,
                  fontWeight: FontWeight.w600,
                  letterSpacing: 1.3,
                  color: SmartWatchWellnessHudPalette.textMuted,
                ),
              ),
              if (isSyncProcessing || widget.isLoadingJournal)
                Row(
                  mainAxisSize: MainAxisSize.min,
                  children: <Widget>[
                    SizedBox(
                      width: 10.0,
                      height: 10.0,
                      child: CircularProgressIndicator(
                        strokeWidth: 1.5,
                        valueColor: AlwaysStoppedAnimation<Color>(
                          SmartWatchWellnessHudPalette.cyanAccent
                              .withValues(alpha: 0.75),
                        ),
                      ),
                    ),
                    const SizedBox(width: 6.0),
                    const Text(
                      'Syncing',
                      style: TextStyle(
                        fontSize: 11.0,
                        color: SmartWatchWellnessHudPalette.textMuted,
                      ),
                    ),
                  ],
                ),
            ],
          ),
        ),
        Expanded(
          child: _buildWeeksListContent(journal, isActive: isActive),
        ),
      ],
    );
  }

  Widget _buildWeeksListContent(
    WellnessJournalResponse? journal, {
    required bool isActive,
  }) {
    if (journal == null && widget.isLoadingJournal) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: <Widget>[
            SizedBox(
              width: 24.0,
              height: 24.0,
              child: CircularProgressIndicator(
                strokeWidth: 2.0,
                valueColor: const AlwaysStoppedAnimation<Color>(
                  SmartWatchWellnessHudPalette.cyanAccent,
                ),
              ),
            ),
            const SizedBox(height: 12.0),
            const Text(
              'Loading Wellness Journal...',
              style: TextStyle(
                fontSize: 13.0,
                color: SmartWatchWellnessHudPalette.textMuted,
              ),
            ),
          ],
        ),
      );
    }

    if (journal == null && widget.journalErrorMessage != null) {
      return _buildCenteredNotice(
        message: widget.journalErrorMessage!,
        onRetry: widget.onRefreshJournal,
      );
    }

    final List<WellnessJournalWeekGroup> weeks =
        journal?.weeks ?? const <WellnessJournalWeekGroup>[];
    if (weeks.isEmpty) {
      return _buildCenteredNotice(
        message: kWellnessFirstDayPendingCopy,
        onRetry: widget.onRefreshJournal,
      );
    }

    final String cycleId = journal?.cycleId ?? '';
    return _buildFadedScrollContainer(
      controller: isActive ? _weeksScrollController : null,
      child: ListView.separated(
        key: const Key('wellness_weeks_list'),
        controller: isActive ? _weeksScrollController : null,
        physics: const BouncingScrollPhysics(
          parent: AlwaysScrollableScrollPhysics(),
        ),
        padding: const EdgeInsets.fromLTRB(16.0, 6.0, 16.0, 20.0),
        itemCount: weeks.length,
        separatorBuilder: (_, _) => const SizedBox(height: 10.0),
        itemBuilder: (BuildContext context, int index) {
          final week = weeks[index];
          return _buildWeekCard(week: week, cycleId: cycleId);
        },
      ),
    );
  }

  Widget _buildWeekCard({
    required WellnessJournalWeekGroup week,
    required String cycleId,
  }) {
    final bool hasUnread = widget.readStateStore.weekHasUnread(
      patientId: widget.patientId,
      cycleId: cycleId,
      week: week,
    );

    final String subtitle;
    if (hasUnread) {
      subtitle = 'New daily report ready';
    } else if (week.readyDaysCount > 0) {
      subtitle = week.readyDaysCount == 1
          ? '1 daily report'
          : '${week.readyDaysCount} daily reports';
    } else if (week.days.any((d) => d.status == WellnessDayStatus.pending)) {
      subtitle = 'Baseline cycle in progress';
    } else if (week.days.any((d) => d.status == WellnessDayStatus.processing)) {
      subtitle = 'Preparing daily report';
    } else {
      subtitle = 'No daily reports yet';
    }

    return GestureDetector(
      key: Key('wellness_week_card_${week.weekNumber}'),
      behavior: HitTestBehavior.opaque,
      onTap: () => _openWeek(week),
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 200),
        curve: Curves.easeOut,
        padding: const EdgeInsets.symmetric(horizontal: 16.0, vertical: 14.0),
        decoration: BoxDecoration(
          color: SmartWatchWellnessHudPalette.cardSurface
              .withValues(alpha: 0.90),
          borderRadius: BorderRadius.circular(12.0),
          border: Border.all(
            color: hasUnread
                ? SmartWatchWellnessHudPalette.cyanAccent
                    .withValues(alpha: 0.40)
                : SmartWatchWellnessHudPalette.borderSubtle,
            width: 1.0,
          ),
        ),
        child: Row(
          children: <Widget>[
            if (hasUnread) ...<Widget>[
              _buildUnreadDot(key: Key('wellness_week_dot_${week.weekNumber}')),
              const SizedBox(width: 12.0),
            ],
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                mainAxisSize: MainAxisSize.min,
                children: <Widget>[
                  Text(
                    week.formattedWeekTitle,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontSize: 16.0,
                      fontWeight: FontWeight.w600,
                      color: SmartWatchWellnessHudPalette.textPrimary,
                      height: 1.2,
                    ),
                  ),
                  const SizedBox(height: 4.0),
                  Text(
                    subtitle,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      fontSize: 12.5,
                      fontWeight: FontWeight.w400,
                      color: hasUnread
                          ? SmartWatchWellnessHudPalette.cyanTag
                          : SmartWatchWellnessHudPalette.textMuted,
                      height: 1.2,
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(width: 8.0),
            const Icon(
              Icons.chevron_right_rounded,
              size: 20.0,
              color: SmartWatchWellnessHudPalette.textMuted,
            ),
          ],
        ),
      ),
    );
  }

  // ===========================================================================
  // LEVEL 2: DAILY REPORTS
  // ===========================================================================

  Widget _buildDaysLevel({
    required int? weekNumber,
    required bool isActive,
  }) {
    final WellnessJournalResponse? journal = widget.journal;
    final WellnessJournalWeekGroup? week =
        _findWeekInJournal(journal, weekNumber);

    if (week == null || week.days.isEmpty) {
      return _buildCenteredNotice(
        message: 'No daily entries available for this week yet.',
      );
    }

    final String cycleId = journal?.cycleId ?? '';
    // Days are already sorted descending by calendar_day from WellnessJournalWeekGroup.fromJson
    final List<WellnessJournalDayEntry> days = week.days;

    return _buildFadedScrollContainer(
      controller: isActive ? _daysScrollController : null,
      child: ListView.separated(
        key: Key('wellness_days_list_w${week.weekNumber}'),
        controller: isActive ? _daysScrollController : null,
        physics: const BouncingScrollPhysics(
          parent: AlwaysScrollableScrollPhysics(),
        ),
        padding: const EdgeInsets.fromLTRB(16.0, 14.0, 16.0, 20.0),
        itemCount: days.length,
        separatorBuilder: (_, _) => const SizedBox(height: 10.0),
        itemBuilder: (BuildContext context, int index) {
          return _buildDayCard(day: days[index], cycleId: cycleId);
        },
      ),
    );
  }

  Widget _buildDayCard({
    required WellnessJournalDayEntry day,
    required String cycleId,
  }) {
    final String cleanPatient = (widget.patientId ?? '').trim();
    final bool isUnread = cleanPatient.isNotEmpty &&
        cycleId.isNotEmpty &&
        widget.readStateStore.isDayUnread(
          patientId: cleanPatient,
          cycleId: cycleId,
          day: day,
        );

    final String subtitle;
    final Color subtitleColor;
    if (isUnread) {
      subtitle = 'New report ready';
      subtitleColor = SmartWatchWellnessHudPalette.cyanTag;
    } else if (day.isReadyReport) {
      final dateLabel = _formatDisplayDate(day.reportDate);
      subtitle = dateLabel.isNotEmpty ? '$dateLabel • Viewed' : 'Viewed';
      subtitleColor = SmartWatchWellnessHudPalette.textMuted;
    } else {
      switch (day.status) {
        case WellnessDayStatus.pending:
          subtitle = 'Pending • 24h cycle';
          subtitleColor = SmartWatchWellnessHudPalette.textDim;
          break;
        case WellnessDayStatus.processing:
          subtitle = 'Preparing report...';
          subtitleColor = SmartWatchWellnessHudPalette.textMuted;
          break;
        case WellnessDayStatus.noData:
          subtitle = 'Insufficient data';
          subtitleColor = SmartWatchWellnessHudPalette.textMuted;
          break;
        case WellnessDayStatus.failedRetryable:
          subtitle = 'Temporarily unavailable';
          subtitleColor = SmartWatchWellnessHudPalette.textMuted;
          break;
        case WellnessDayStatus.ready:
          final dateLabel = _formatDisplayDate(day.reportDate);
          subtitle = dateLabel.isNotEmpty ? '$dateLabel • Viewed' : 'Viewed';
          subtitleColor = SmartWatchWellnessHudPalette.textMuted;
          break;
      }
    }

    return GestureDetector(
      key: Key('wellness_day_card_w${day.calendarWeek}_d${day.calendarDay}'),
      behavior: HitTestBehavior.opaque,
      onTap: () => _openDayReport(day),
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 200),
        curve: Curves.easeOut,
        padding: const EdgeInsets.symmetric(horizontal: 16.0, vertical: 14.0),
        decoration: BoxDecoration(
          color: SmartWatchWellnessHudPalette.cardSurface
              .withValues(alpha: 0.90),
          borderRadius: BorderRadius.circular(12.0),
          border: Border.all(
            color: isUnread
                ? SmartWatchWellnessHudPalette.cyanAccent
                    .withValues(alpha: 0.45)
                : SmartWatchWellnessHudPalette.borderSubtle,
            width: 1.0,
          ),
        ),
        child: Row(
          children: <Widget>[
            if (isUnread) ...<Widget>[
              _buildUnreadDot(
                key: Key(
                  'wellness_day_dot_w${day.calendarWeek}_d${day.calendarDay}',
                ),
              ),
              const SizedBox(width: 12.0),
            ],
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                mainAxisSize: MainAxisSize.min,
                children: <Widget>[
                  Text(
                    day.formattedDayTitle,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontSize: 16.0,
                      fontWeight: FontWeight.w600,
                      color: SmartWatchWellnessHudPalette.textPrimary,
                      height: 1.2,
                    ),
                  ),
                  const SizedBox(height: 4.0),
                  Text(
                    subtitle,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      fontSize: 12.5,
                      fontWeight: FontWeight.w400,
                      color: subtitleColor,
                      height: 1.2,
                    ),
                  ),
                ],
              ),
            ),
            const SizedBox(width: 8.0),
            const Icon(
              Icons.chevron_right_rounded,
              size: 20.0,
              color: SmartWatchWellnessHudPalette.textMuted,
            ),
          ],
        ),
      ),
    );
  }

  // ===========================================================================
  // LEVEL 3: WELLNESS REPORT READER
  // ===========================================================================

  Widget _buildReportLevel({
    required WellnessJournalDayEntry? dayEntry,
    required WellnessDailyReportDetailResponse? reportDetail,
    required bool isActive,
  }) {
    if (isActive && _isLoadingReportDetail && reportDetail == null) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: <Widget>[
            SizedBox(
              width: 24.0,
              height: 24.0,
              child: CircularProgressIndicator(
                strokeWidth: 2.0,
                valueColor: const AlwaysStoppedAnimation<Color>(
                  SmartWatchWellnessHudPalette.cyanAccent,
                ),
              ),
            ),
            const SizedBox(height: 12.0),
            const Text(
              'Loading Wellness Report...',
              style: TextStyle(
                fontSize: 13.0,
                color: SmartWatchWellnessHudPalette.textMuted,
              ),
            ),
          ],
        ),
      );
    }

    if (isActive && _reportDetailError != null && reportDetail == null) {
      return _buildCenteredNotice(
        message: _reportDetailError!,
        onRetry: dayEntry != null
            ? () => _fetchAndDisplayDayReport(dayEntry)
            : null,
      );
    }

    final WellnessDayStatus effectiveStatus =
        reportDetail?.status ?? dayEntry?.status ?? WellnessDayStatus.pending;

    // Ready real CLIENT_FACING report
    if (effectiveStatus == WellnessDayStatus.ready &&
        reportDetail?.report != null) {
      return _buildReadyUserReportReader(
        report: reportDetail!.report!,
        isActive: isActive,
      );
    }

    // Non-ready states (pending, processing, no_data, failed_retryable)
    final String message;
    switch (effectiveStatus) {
      case WellnessDayStatus.pending:
        final bool isInitialDay =
            (reportDetail?.isPlaceholder == true) ||
                (dayEntry?.isPlaceholder == true) ||
                ((dayEntry?.calendarWeek ?? 1) == 1 &&
                    (dayEntry?.calendarDay ?? 1) == 1);
        message = isInitialDay
            ? kWellnessFirstDayPendingCopy
            : '24-hour telemetry cycle in progress. This Wellness summary will appear here once daily analysis is complete.';
        break;
      case WellnessDayStatus.processing:
        message =
            'Your daily Wellness synthesis is being prepared. Please check back shortly.';
        break;
      case WellnessDayStatus.noData:
        final serverSummary = (reportDetail?.report?.summary ??
                dayEntry?.summary ??
                '')
            .trim();
        message = serverSummary.isNotEmpty
            ? serverSummary
            : 'Insufficient watch or manual measurements were recorded during this day to prepare a Wellness report.';
        break;
      case WellnessDayStatus.failedRetryable:
        message =
            'This Wellness report is temporarily unavailable and will be retried automatically.';
        break;
      case WellnessDayStatus.ready:
        message =
            'This Wellness report is not available yet. Please refresh shortly.';
        break;
    }

    return Center(
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 28.0),
        child: Text(
          message,
          key: Key('wellness_report_state_${effectiveStatus.rawValue}'),
          textAlign: TextAlign.center,
          style: const TextStyle(
            fontSize: 14.0,
            height: 1.5,
            color: SmartWatchWellnessHudPalette.textMuted,
          ),
        ),
      ),
    );
  }

  /// Renders the approved CLIENT_FACING User Wellness Report as a single cohesive
  /// readable prose flow inside the glass HUD (ZERO raw JSON, ZERO telemetry tables,
  /// ZERO internal ATHENA fields).
  Widget _buildReadyUserReportReader({
    required ClientUserWellnessReport report,
    required bool isActive,
  }) {
    final List<_ReportParagraph> paragraphs = _composeReadableParagraphs(report);
    final String dateLabel = _formatDisplayDate(report.reportDate);

    return _buildFadedScrollContainer(
      controller: isActive ? _reportScrollController : null,
      child: SingleChildScrollView(
        key: ValueKey<String>(
          'wellness_report_scroll_w${report.calendarWeek}_d${report.calendarDay}',
        ),
        controller: isActive ? _reportScrollController : null,
        physics: const BouncingScrollPhysics(
          parent: AlwaysScrollableScrollPhysics(),
        ),
        padding: const EdgeInsets.fromLTRB(20.0, 16.0, 20.0, 24.0),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: <Widget>[
            if (report.title.trim().isNotEmpty) ...<Widget>[
              Text(
                report.title.trim(),
                style: const TextStyle(
                  fontSize: 17.0,
                  fontWeight: FontWeight.w600,
                  color: SmartWatchWellnessHudPalette.textPrimary,
                  height: 1.3,
                ),
              ),
              if (dateLabel.isNotEmpty) ...<Widget>[
                const SizedBox(height: 4.0),
                Text(
                  dateLabel,
                  style: const TextStyle(
                    fontFamily: 'monospace',
                    fontSize: 11.5,
                    color: SmartWatchWellnessHudPalette.textMuted,
                    letterSpacing: 0.6,
                  ),
                ),
              ],
              const SizedBox(height: 16.0),
            ],
            for (int i = 0; i < paragraphs.length; i++) ...<Widget>[
              if (paragraphs[i].label != null) ...<Widget>[
                Text(
                  paragraphs[i].label!.toUpperCase(),
                  style: const TextStyle(
                    fontFamily: 'monospace',
                    fontSize: 10.5,
                    fontWeight: FontWeight.w600,
                    letterSpacing: 1.1,
                    color: SmartWatchWellnessHudPalette.cyanTag,
                    height: 1.3,
                  ),
                ),
                const SizedBox(height: 5.0),
              ],
              Text(
                paragraphs[i].body,
                style: TextStyle(
                  fontSize: paragraphs[i].isMutedNotice ? 13.0 : 15.0,
                  height: 1.58,
                  color: paragraphs[i].isMutedNotice
                      ? SmartWatchWellnessHudPalette.textMuted
                      : SmartWatchWellnessHudPalette.textBody,
                ),
              ),
              if (i < paragraphs.length - 1) const SizedBox(height: 16.0),
            ],
          ],
        ),
      ),
    );
  }

  List<_ReportParagraph> _composeReadableParagraphs(
    ClientUserWellnessReport report,
  ) {
    final List<_ReportParagraph> out = <_ReportParagraph>[];
    final Set<String> seenNormalized = <String>{};

    void addSection(
      String? rawText, {
      String? label,
      bool isMutedNotice = false,
    }) {
      final clean = (rawText ?? '').trim();
      if (clean.isEmpty) return;
      final norm = clean.toLowerCase();
      if (!seenNormalized.add(norm)) return;
      out.add(
        _ReportParagraph(
          label: label,
          body: clean,
          isMutedNotice: isMutedNotice,
        ),
      );
    }

    addSection(report.summary);

    final List<String> uniqueHighlights = <String>[];
    for (final h in report.highlights) {
      final clean = h.trim();
      if (clean.isEmpty) continue;
      final norm = clean.toLowerCase();
      if (seenNormalized.add(norm)) {
        uniqueHighlights.add('• $clean');
      }
    }
    if (uniqueHighlights.isNotEmpty) {
      out.add(
        _ReportParagraph(
          label: 'Key Highlights',
          body: uniqueHighlights.join('\n'),
        ),
      );
    }

    addSection(report.heartRateOverview, label: 'Heart Rate');
    addSection(report.sleepOverview, label: 'Sleep');
    addSection(report.oxygenationOverview, label: 'Oxygenation');
    addSection(report.activityOverview, label: 'Activity');
    addSection(report.dailyTakeaway, label: 'Daily Takeaway');
    addSection(report.coverageNotice, isMutedNotice: true);

    return out;
  }

  // ===========================================================================
  // SHARED VISUAL PRIMITIVES
  // ===========================================================================

  Widget _buildUnreadDot({Key? key}) {
    return Container(
      key: key,
      width: 7.0,
      height: 7.0,
      decoration: BoxDecoration(
        color: SmartWatchWellnessHudPalette.cyanAccent,
        shape: BoxShape.circle,
        boxShadow: <BoxShadow>[
          BoxShadow(
            color: SmartWatchWellnessHudPalette.cyanAccent
                .withValues(alpha: 0.65),
            blurRadius: 6.0,
            spreadRadius: 1.0,
          ),
        ],
      ),
    );
  }

  Widget _buildFadedScrollContainer({
    required ScrollController? controller,
    required Widget child,
  }) {
    final Widget scrolled = RawScrollbar(
      controller: controller,
      thumbColor:
          SmartWatchWellnessHudPalette.cyanAccent.withValues(alpha: 0.35),
      radius: const Radius.circular(4.0),
      thickness: 2.5,
      mainAxisMargin: 12.0,
      crossAxisMargin: 4.0,
      child: child,
    );

    return ShaderMask(
      shaderCallback: (Rect bounds) {
        final double h = bounds.height;
        if (h <= 32.0) {
          return const LinearGradient(
            colors: <Color>[Colors.white, Colors.white],
          ).createShader(bounds);
        }
        final double fadeStop = (16.0 / h).clamp(0.02, 0.12);
        return LinearGradient(
          begin: Alignment.topCenter,
          end: Alignment.bottomCenter,
          colors: const <Color>[
            Colors.transparent,
            Colors.white,
            Colors.white,
            Colors.transparent,
          ],
          stops: <double>[0.0, fadeStop, 1.0 - fadeStop, 1.0],
        ).createShader(bounds);
      },
      blendMode: BlendMode.dstIn,
      child: scrolled,
    );
  }

  Widget _buildCenteredNotice({
    required String message,
    VoidCallback? onRetry,
  }) {
    return Center(
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 28.0),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: <Widget>[
            Text(
              message,
              textAlign: TextAlign.center,
              style: const TextStyle(
                fontSize: 14.0,
                height: 1.5,
                color: SmartWatchWellnessHudPalette.textMuted,
              ),
            ),
            if (onRetry != null) ...<Widget>[
              const SizedBox(height: 14.0),
              GestureDetector(
                key: const Key('wellness_hud_retry_button'),
                onTap: onRetry,
                child: Container(
                  padding: const EdgeInsets.symmetric(
                    horizontal: 16.0,
                    vertical: 8.0,
                  ),
                  decoration: BoxDecoration(
                    color: SmartWatchWellnessHudPalette.controlSurface,
                    borderRadius: BorderRadius.circular(10.0),
                    border: Border.all(
                      color: SmartWatchWellnessHudPalette.cyanAccent
                          .withValues(alpha: 0.45),
                      width: 1.0,
                    ),
                  ),
                  child: const Text(
                    'Retry',
                    style: TextStyle(
                      fontSize: 12.5,
                      fontWeight: FontWeight.w600,
                      color: SmartWatchWellnessHudPalette.cyanTag,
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

  static String _formatDisplayDate(String? rawIsoDate) {
    final clean = (rawIsoDate ?? '').trim();
    if (clean.isEmpty) return '';
    final parsed = DateTime.tryParse(clean);
    if (parsed == null) return clean;
    const months = <String>[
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
    final monthStr = months[(parsed.month - 1).clamp(0, 11)];
    return '$monthStr ${parsed.day}, ${parsed.year}';
  }
}

@immutable
class _ReportParagraph {
  final String? label;
  final String body;
  final bool isMutedNotice;

  const _ReportParagraph({
    this.label,
    required this.body,
    this.isMutedNotice = false,
  });
}
