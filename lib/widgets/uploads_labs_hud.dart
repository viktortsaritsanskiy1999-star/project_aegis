import 'dart:async';
import 'dart:math' as math;
import 'dart:ui' as ui;

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../services/api/medical_ai_api_models.dart';

/// Visual palette constants matching `AEGIS_UPLOADS_LABS_FINAL_GUIDE_FOR_NEON.md`
/// and `ClinicalReportsHudPalette`.
class UploadsLabsHudPalette {
  const UploadsLabsHudPalette._();

  static const Color bgObsidian = Color(0xFF080B10);
  static const Color cardSurface = Color(0xFF0E131A);
  static const Color cardExpandedSurface = Color(0xFF101620);
  static const Color inputSurface = Color(0xFF080B10);
  static const Color searchSurface = Color(0xFF0B0F15);
  static const Color controlSurface = Color(0xFF11161F);
  static const Color borderSubtle = Color(0xFF222B38);
  static const Color cyanAccent = Color(0xFF2CE8F5);
  static const Color cyanTag = Color(0xFF7CEFF8);
  static const Color textPrimary = Color(0xFFFFFFFF);
  static const Color textValue = Color(0xFFEAECEF);
  static const Color textMuted = Color(0xFF8A94A6);
  static const Color textDim = Color(0xFF566070);
  static const Color errorAccent = Color(0xFFFF6B6B);
}

/// Callback signature for saving a manual edit or adding a new biomarker on Backend.
typedef LabManualMutationCallback = Future<void> Function(
  List<Map<String, dynamic>> mutations,
);

/// Callback signature for requesting a photo/PDF upload to Backend OCR intake.
typedef LabUploadRequestCallback = Future<void> Function();

/// Callback signature for refreshing authoritative ledger & scheduling status from Backend.
typedef LabRefreshCallback = Future<void> Function();

/// Uploads & Labs / Lab Ledger HUD overlay.
///
/// Architectural guarantees:
/// - Dashboard stays at 1.0x scale (zero anatomical camera zoom).
/// - Obsidian glass container matching Clinical Reports HUD (`BackdropFilter(sigmaX: 18, sigmaY: 18)`,
///   `#080B10` at 0.85 opacity, radius 18, 1px `#222B38` side borders, dim glowing `#2CE8F5` top/bottom edges).
/// - Expand along Y from central horizontal cyan line via `ClipRect + Align(heightFactor)` (280ms, NO `scaleY`).
/// - Backend is the sole source of truth for categories (`category_id` + `category_catalog`) and values.
/// - Root shows only nonempty canonical category folders in fixed server order, global search, and upload strip.
/// - Collapsed marker rows are strictly single-line with neutral white values and pencil-only editing.
/// - Inline Edit expands in place (`AnimatedSize`, 220ms, `autofocus: false`) with VALUE, UNIT, SAMPLE DATE, Cancel, Save.
/// - Supports manually adding an omitted biomarker to any of the 10 server categories with user provenance.
class UploadsLabsHud extends StatefulWidget {
  const UploadsLabsHud({
    super.key,
    required this.ledgerState,
    this.schedulingStatus,
    this.isLoadingLedger = false,
    this.isUploadingFiles = false,
    this.uploadingFilesCount = 0,
    this.syncErrorMessage,
    required this.onCloseComplete,
    required this.onUploadRequested,
    required this.onSubmitMutation,
    required this.onRefreshRequested,
  });

  final LabLedgerStateResponse? ledgerState;
  final LabSchedulingStatusResponse? schedulingStatus;
  final bool isLoadingLedger;
  final bool isUploadingFiles;
  final int uploadingFilesCount;
  final String? syncErrorMessage;
  final VoidCallback onCloseComplete;
  final LabUploadRequestCallback onUploadRequested;
  final LabManualMutationCallback onSubmitMutation;
  final LabRefreshCallback onRefreshRequested;

  @override
  State<UploadsLabsHud> createState() => _UploadsLabsHudState();
}

class _UploadsLabsHudState extends State<UploadsLabsHud>
    with TickerProviderStateMixin {
  /// Open/Close choreography:
  /// - Scrim fade: 0..160ms
  /// - Central cyan axis line: 60..200ms
  /// - Glass Y expand via ClipRect+Align(heightFactor): 280ms (Curves.easeOutCubic)
  late final AnimationController _shellController;
  late final Animation<double> _scrimOpacity;
  late final Animation<double> _axisWidthFactor;
  late final Animation<double> _axisFadeIn;
  late final Animation<double> _axisFadeOut;
  late final Animation<double> _sheetHeightFactor;
  late final Animation<double> _contentOpacity;

  /// Horizontal inner slide between Root and Category Folder (280ms, Curves.easeOutCubic).
  late final AnimationController _slideController;
  late final Animation<double> _slideProgress;
  late final Animation<double> _backButtonOpacity;

  /// Soft pulsating cyan dot while server OCR sync is in flight.
  late final AnimationController _syncPulseController;

  final TextEditingController _searchController = TextEditingController();
  final FocusNode _searchFocusNode = FocusNode();
  final ScrollController _rootScrollController = ScrollController();
  final ScrollController _folderScrollController = ScrollController();

  // Inline edit state (at most one row expanded)
  String? _editingMarkerKey;
  final TextEditingController _editValueController = TextEditingController();
  final TextEditingController _editUnitController = TextEditingController();
  String? _editSampleDate;
  bool _isSavingEdit = false;
  String? _editErrorMessage;

  // Add missing biomarker inline panel state
  bool _isAddingMarker = false;
  String _addCategoryId = 'biochemistry';
  final TextEditingController _addNameController = TextEditingController();
  final TextEditingController _addValueController = TextEditingController();
  final TextEditingController _addUnitController = TextEditingController();
  String? _addSampleDate;
  bool _isSavingNewMarker = false;
  String? _addErrorMessage;

  // Folder navigation state
  String? _activeCategoryId;
  String? _renderedCategoryId;
  bool _isClosing = false;
  bool _isHorizontalAnimating = false;
  String _searchQuery = '';

  // Transient confirmation notice (non-blocking)
  String? _statusNotice;
  bool _statusNoticeIsError = false;
  Timer? _statusNoticeTimer;
  Timer? _inFlightPollTimer;

  bool get _isBusyAnimating =>
      _isClosing ||
      _shellController.isAnimating ||
      _isHorizontalAnimating ||
      _slideController.isAnimating;

  bool get _isServerSyncInFlight {
    final bool localUploading = widget.isUploadingFiles;
    final bool ledgerInFlight = widget.ledgerState?.isLabOcrInFlight ?? false;
    final bool schedInFlight =
        (widget.schedulingStatus?.isLabOcrInFlight ?? false) ||
        (widget.schedulingStatus?.hasPendingOcr ?? false);
    return localUploading || ledgerInFlight || schedInFlight;
  }

  int get _effectiveSyncFileCount {
    if (widget.uploadingFilesCount > 0) return widget.uploadingFilesCount;
    final pendingDocs = (widget.ledgerState?.documents ?? const [])
        .where((d) {
          final st = d.status.toLowerCase();
          return st == 'uploaded' || st == 'processing';
        })
        .length;
    if (pendingDocs > 0) return pendingDocs;
    return 0;
  }

  List<LabCategoryDescriptor> get _categoryCatalog {
    final serverCatalog = widget.ledgerState?.categoryCatalog;
    if (serverCatalog != null && serverCatalog.isNotEmpty) {
      return serverCatalog;
    }
    return LabCategoryDescriptor.canonicalDefaults;
  }

  String _categoryDisplayName(String categoryId) {
    for (final cat in _categoryCatalog) {
      if (cat.categoryId == categoryId) return cat.displayName;
    }
    for (final cat in LabCategoryDescriptor.canonicalDefaults) {
      if (cat.categoryId == categoryId) return cat.displayName;
    }
    return 'Other & Specialized';
  }

  Map<String, List<LabObservationEntry>> _groupActiveMarkersByCategory() {
    final Map<String, LabObservationEntry> activeMap =
        widget.ledgerState?.activeMarkers ?? const {};
    final Set<String> allowedIds =
        _categoryCatalog.map((c) => c.categoryId).toSet();
    final Map<String, List<LabObservationEntry>> grouped = {};
    for (final obs in activeMap.values) {
      final String catId =
          allowedIds.contains(obs.categoryId) ? obs.categoryId : 'other';
      grouped.putIfAbsent(catId, () => <LabObservationEntry>[]).add(obs);
    }
    for (final list in grouped.values) {
      list.sort(
        (a, b) => a.displayName.toLowerCase().compareTo(
              b.displayName.toLowerCase(),
            ),
      );
    }
    return grouped;
  }

  List<LabObservationEntry> _searchAllMarkers(String query) {
    final q = query.trim().toLowerCase();
    if (q.isEmpty) return const [];
    final Map<String, LabObservationEntry> activeMap =
        widget.ledgerState?.activeMarkers ?? const {};
    final matches = activeMap.values.where((obs) {
      final name = obs.displayName.toLowerCase();
      final key = obs.markerKey.toLowerCase();
      final catName = _categoryDisplayName(obs.categoryId).toLowerCase();
      return name.contains(q) || key.contains(q) || catName.contains(q);
    }).toList();
    matches.sort(
      (a, b) => a.displayName.toLowerCase().compareTo(
            b.displayName.toLowerCase(),
          ),
    );
    return matches;
  }

  @override
  void initState() {
    super.initState();

    // Total 420ms with Y-expansion interval occupying exactly ~280ms (0.28..0.95)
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

    // 0.28..0.95 of 420ms == 281ms (matches 280ms Curves.easeOutCubic guide spec)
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

    _backButtonOpacity = CurvedAnimation(
      parent: _slideController,
      curve: const Interval(0.0, 0.65, curve: Curves.easeOut),
      reverseCurve: const Interval(0.0, 0.65, curve: Curves.easeIn),
    );

    _syncPulseController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 1100),
    );
    if (_isServerSyncInFlight) {
      _syncPulseController.repeat(reverse: true);
    }
    _syncPollingState();

    _shellController.forward();
  }

  @override
  void didUpdateWidget(covariant UploadsLabsHud oldWidget) {
    super.didUpdateWidget(oldWidget);
    final bool nowInFlight = _isServerSyncInFlight;
    if (nowInFlight && !_syncPulseController.isAnimating) {
      _syncPulseController.repeat(reverse: true);
    } else if (!nowInFlight && _syncPulseController.isAnimating) {
      _syncPulseController.stop();
      _syncPulseController.value = 1.0;
    }
    _syncPollingState();

    // If the currently open category became empty after an external refresh, return smoothly to root.
    if (_activeCategoryId != null && !_isHorizontalAnimating) {
      final grouped = _groupActiveMarkersByCategory();
      if ((grouped[_activeCategoryId!] ?? const []).isEmpty &&
          !_isAddingMarker) {
        _navigateBackToRoot();
      }
    }
  }

  void _syncPollingState() {
    final bool serverInFlight = (widget.ledgerState?.isLabOcrInFlight ?? false) ||
        (widget.schedulingStatus?.isLabOcrInFlight ?? false) ||
        (widget.schedulingStatus?.hasPendingOcr ?? false);
    if (serverInFlight && _inFlightPollTimer == null) {
      _inFlightPollTimer = Timer.periodic(const Duration(seconds: 4), (_) {
        if (!mounted || _isClosing) return;
        widget.onRefreshRequested();
      });
    } else if (!serverInFlight && _inFlightPollTimer != null) {
      _inFlightPollTimer?.cancel();
      _inFlightPollTimer = null;
    }
  }

  @override
  void dispose() {
    _statusNoticeTimer?.cancel();
    _inFlightPollTimer?.cancel();
    _shellController.dispose();
    _slideController.dispose();
    _syncPulseController.dispose();
    _searchController.dispose();
    _searchFocusNode.dispose();
    _rootScrollController.dispose();
    _folderScrollController.dispose();
    _editValueController.dispose();
    _editUnitController.dispose();
    _addNameController.dispose();
    _addValueController.dispose();
    _addUnitController.dispose();
    super.dispose();
  }

  void _showStatusNotice(String message, {bool isError = false}) {
    _statusNoticeTimer?.cancel();
    if (!mounted) return;
    setState(() {
      _statusNotice = message;
      _statusNoticeIsError = isError;
    });
    _statusNoticeTimer = Timer(const Duration(seconds: 4), () {
      if (!mounted) return;
      setState(() {
        _statusNotice = null;
      });
    });
  }

  Future<void> _openCategoryFolder(String categoryId) async {
    if (_isBusyAnimating) return;
    HapticFeedback.selectionClick();
    FocusScope.of(context).unfocus();
    _cancelInlineEdit(silent: true);
    _cancelAddMarker(silent: true);

    if (_folderScrollController.hasClients) {
      _folderScrollController.jumpTo(0.0);
    }

    setState(() {
      _activeCategoryId = categoryId;
      _renderedCategoryId = categoryId;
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
    if (_activeCategoryId == null) return;

    HapticFeedback.selectionClick();
    FocusScope.of(context).unfocus();
    _cancelInlineEdit(silent: true);
    _cancelAddMarker(silent: true);

    setState(() {
      _isHorizontalAnimating = true;
    });

    await _slideController.reverse();
    if (!mounted) return;
    setState(() {
      _activeCategoryId = null;
      _renderedCategoryId = null;
      _isHorizontalAnimating = false;
    });
  }

  Future<void> _requestCloseHud() async {
    if (_isClosing || _shellController.isAnimating || _isHorizontalAnimating) {
      return;
    }
    HapticFeedback.selectionClick();
    FocusScope.of(context).unfocus();
    setState(() {
      _isClosing = true;
    });

    await _shellController.reverse();
    if (!mounted) return;
    widget.onCloseComplete();
  }

  void _handleHardwareBack() {
    if (_isBusyAnimating) return;
    if (_editingMarkerKey != null) {
      _cancelInlineEdit();
      return;
    }
    if (_isAddingMarker) {
      _cancelAddMarker();
      return;
    }
    if (_activeCategoryId != null) {
      _navigateBackToRoot();
    } else {
      _requestCloseHud();
    }
  }

  void _openInlineEdit(LabObservationEntry obs) {
    if (_isSavingEdit) return;
    HapticFeedback.selectionClick();
    FocusScope.of(context).unfocus();

    if (_editingMarkerKey == obs.markerKey) {
      _cancelInlineEdit();
      return;
    }

    setState(() {
      _isAddingMarker = false;
      _addErrorMessage = null;
      _editingMarkerKey = obs.markerKey;
      _editValueController.text = _formatEditableValue(obs);
      _editUnitController.text = (obs.unit ?? '').trim();
      _editSampleDate = _cleanIsoDateOrNull(obs.sampleDate);
      _editErrorMessage = null;
      _isSavingEdit = false;
    });
  }

  void _cancelInlineEdit({bool silent = false}) {
    if (!silent) {
      FocusScope.of(context).unfocus();
    }
    if (_editingMarkerKey == null && _editErrorMessage == null) return;
    setState(() {
      _editingMarkerKey = null;
      _editErrorMessage = null;
      _isSavingEdit = false;
      _editSampleDate = null;
    });
  }

  void _openAddMarker({String? defaultCategoryId}) {
    if (_isSavingNewMarker) return;
    HapticFeedback.selectionClick();
    FocusScope.of(context).unfocus();
    setState(() {
      _editingMarkerKey = null;
      _editErrorMessage = null;
      _isAddingMarker = true;
      _addCategoryId = defaultCategoryId ?? _activeCategoryId ?? 'biochemistry';
      _addNameController.clear();
      _addValueController.clear();
      _addUnitController.clear();
      _addSampleDate = null;
      _addErrorMessage = null;
      _isSavingNewMarker = false;
    });
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      if (_activeCategoryId == null) {
        if (_rootScrollController.hasClients) {
          _rootScrollController.animateTo(
            0.0,
            duration: const Duration(milliseconds: 220),
            curve: Curves.easeOutCubic,
          );
        }
      } else {
        if (_folderScrollController.hasClients) {
          _folderScrollController.animateTo(
            _folderScrollController.position.maxScrollExtent,
            duration: const Duration(milliseconds: 220),
            curve: Curves.easeOutCubic,
          );
        }
      }
    });
  }

  void _cancelAddMarker({bool silent = false}) {
    if (!silent) {
      FocusScope.of(context).unfocus();
    }
    if (!_isAddingMarker && _addErrorMessage == null) return;
    setState(() {
      _isAddingMarker = false;
      _addErrorMessage = null;
      _isSavingNewMarker = false;
    });
  }

  static String? _cleanIsoDateOrNull(String? raw) {
    final trimmed = (raw ?? '').trim();
    if (trimmed.isEmpty) return null;
    final match = RegExp(r'^(\d{4}-\d{2}-\d{2})').firstMatch(trimmed);
    return match?.group(1);
  }

  static String _formatEditableValue(LabObservationEntry obs) {
    if (obs.value != null && obs.value.toString().trim().isNotEmpty) {
      final raw = obs.value.toString().trim();
      // Preserve qualitative strings and exact formatting; strip trailing .0 on integers
      if (obs.value is num) {
        final d = (obs.value as num).toDouble();
        if (d == d.roundToDouble()) return d.toInt().toString();
      }
      return raw;
    }
    if (obs.numericValue != null) {
      final d = obs.numericValue!;
      if (d == d.roundToDouble()) return d.toInt().toString();
      return d.toString();
    }
    return '';
  }

  static String _formatCollapsedValueUnit(LabObservationEntry obs) {
    final String valStr = _formatEditableValue(obs);
    final String unitStr = (obs.unit ?? '').trim();
    if (valStr.isEmpty) return '—';
    if (unitStr.isEmpty) return valStr;
    return '$valStr $unitStr';
  }

  static String? _formatReferenceRange(LabReferenceRange? ref) {
    if (ref == null) return null;
    final text = (ref.textRange ?? '').trim();
    if (text.isNotEmpty) return text;
    if (ref.low != null && ref.high != null) {
      return '${_fmtNum(ref.low!)} – ${_fmtNum(ref.high!)}';
    }
    if (ref.low != null) return '>= ${_fmtNum(ref.low!)}';
    if (ref.high != null) return '<= ${_fmtNum(ref.high!)}';
    return null;
  }

  static String _fmtNum(double v) =>
      v == v.roundToDouble() ? v.toInt().toString() : v.toString();

  static bool _looksPurelyNumeric(String raw) {
    final trimmed = raw.trim();
    if (trimmed.isEmpty) return true;
    return RegExp(r'^-?\d+([.,]\d+)?$').hasMatch(trimmed);
  }

  /// Parses value for backend mutation without corrupting qualitative results
  /// (`negative`, `<0.05`, `1:80`, `++`) or local decimal commas.
  static dynamic _parseValuePreservingQualitative(String rawInput) {
    final trimmed = rawInput.trim();
    if (RegExp(r'^-?\d+([.,]\d+)?$').hasMatch(trimmed)) {
      final parsed = double.tryParse(trimmed.replaceAll(',', '.'));
      if (parsed != null && parsed.isFinite) {
        return parsed;
      }
    }
    return trimmed;
  }

  static String _slugifyMarkerName(String name) {
    final cleaned = name
        .trim()
        .toLowerCase()
        .replaceAll(RegExp(r'[^a-z0-9]+'), '_')
        .replaceAll(RegExp(r'^_+|_+$'), '');
    if (cleaned.isNotEmpty) {
      return cleaned.length > 60 ? cleaned.substring(0, 60) : cleaned;
    }
    // Deterministic ASCII slug for non-Latin display names so backend normalize_marker_slug
    // does not collapse two distinct Cyrillic manually-added markers into "marker".
    final int hash = name.trim().toLowerCase().codeUnits.fold<int>(
          5381,
          (acc, c) => ((acc * 33) ^ c) & 0x7FFFFFFF,
        );
    return 'custom_${hash.toRadixString(16)}';
  }

  Future<String?> _pickSampleDate(String? currentIsoDate) async {
    FocusScope.of(context).unfocus();
    final DateTime now = DateTime.now();
    DateTime initialDate = now;
    if (currentIsoDate != null) {
      final parsed = DateTime.tryParse(currentIsoDate);
      if (parsed != null) {
        initialDate = parsed;
      }
    }
    if (initialDate.isAfter(now)) {
      initialDate = now;
    }

    final DateTime? picked = await showDatePicker(
      context: context,
      initialDate: initialDate,
      firstDate: DateTime(1950, 1, 1),
      lastDate: now,
      helpText: 'SELECT SAMPLE DATE',
      builder: (BuildContext ctx, Widget? child) {
        return Theme(
          data: ThemeData.dark().copyWith(
            colorScheme: const ColorScheme.dark(
              primary: UploadsLabsHudPalette.cyanAccent,
              onPrimary: UploadsLabsHudPalette.bgObsidian,
              surface: UploadsLabsHudPalette.cardSurface,
              onSurface: UploadsLabsHudPalette.textPrimary,
            ),
            dialogTheme: const DialogThemeData(
              backgroundColor: UploadsLabsHudPalette.cardSurface,
            ),
          ),
          child: child ?? const SizedBox.shrink(),
        );
      },
    );

    if (picked == null) return null;
    final y = picked.year.toString().padLeft(4, '0');
    final m = picked.month.toString().padLeft(2, '0');
    final d = picked.day.toString().padLeft(2, '0');
    return '$y-$m-$d';
  }

  Future<void> _saveInlineEdit(LabObservationEntry obs) async {
    if (_isSavingEdit) return;
    final rawVal = _editValueController.text.trim();
    if (rawVal.isEmpty) {
      setState(() {
        _editErrorMessage = 'Please enter a biomarker value.';
      });
      return;
    }

    final String trimmedUnit = _editUnitController.text.trim();
    final String? trimmedDate = _cleanIsoDateOrNull(_editSampleDate);

    FocusScope.of(context).unfocus();
    setState(() {
      _isSavingEdit = true;
      _editErrorMessage = null;
    });

    final Map<String, dynamic> mutation = <String, dynamic>{
      'marker_key': obs.markerKey,
      'display_name': obs.displayName,
      'event_type': 'correction',
      'value': _parseValuePreservingQualitative(rawVal),
      'unit': trimmedUnit.isEmpty ? null : trimmedUnit,
      'sample_date': ?trimmedDate,
      if (obs.referenceRange != null)
        'reference_range': obs.referenceRange!.toApiJson(),
      if (obs.observationId.isNotEmpty)
        'supersedes_observation_id': obs.observationId,
      if (obs.studyId != null && obs.studyId!.trim().isNotEmpty)
        'study_id': obs.studyId,
      'category_id': obs.categoryId,
      'is_user_corrected': true,
      'correction_reason': 'Manual user edit via Lab Ledger HUD',
    };

    try {
      await widget.onSubmitMutation(<Map<String, dynamic>>[mutation]);
      if (!mounted) return;
      setState(() {
        _isSavingEdit = false;
        _editingMarkerKey = null;
        _editErrorMessage = null;
      });
      _showStatusNotice('Saved changes to server.');
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isSavingEdit = false;
        _editErrorMessage = _friendlyError(e);
      });
    }
  }

  static bool _hasUrineStoolSlugCue(String slug) {
    const cues = <String>[
      'urine',
      'stool',
      'fecal',
      'faecal',
      'uacr',
      'microalbumin',
      'calprotectin',
      'copro',
      'occult',
    ];
    for (final cue in cues) {
      if (slug.contains(cue)) return true;
    }
    return false;
  }

  Future<void> _saveNewMarker() async {
    if (_isSavingNewMarker) return;
    final name = _addNameController.text.trim();
    final rawVal = _addValueController.text.trim();
    final unit = _addUnitController.text.trim();

    if (name.isEmpty) {
      setState(() {
        _addErrorMessage = 'Enter a biomarker name.';
      });
      return;
    }
    if (rawVal.isEmpty) {
      setState(() {
        _addErrorMessage = 'Enter a value.';
      });
      return;
    }

    // Disambiguate specimen-specific keys so adding Urine Glucose/Creatinine/Protein
    // never collides with or overwrites serum biomarkers in Biochemistry.
    String effectiveKey = _slugifyMarkerName(name);
    if (_addCategoryId == 'urinalysis_stool' &&
        !_hasUrineStoolSlugCue(effectiveKey)) {
      effectiveKey = 'urine_$effectiveKey';
      if (effectiveKey.length > 60) {
        effectiveKey = effectiveKey.substring(0, 60);
      }
    }

    final Map<String, LabObservationEntry> activeMap =
        widget.ledgerState?.activeMarkers ?? const {};
    final LabObservationEntry? existing = activeMap[effectiveKey];
    if (existing != null) {
      if (existing.categoryId == _addCategoryId) {
        setState(() {
          _addErrorMessage =
              'This biomarker already exists here. Tap its pencil icon to edit, or enter a distinct name.';
        });
        return;
      }
      final String disambiguated = '${effectiveKey}_$_addCategoryId';
      effectiveKey = disambiguated.length > 60
          ? disambiguated.substring(0, 60)
          : disambiguated;
      if (activeMap.containsKey(effectiveKey)) {
        setState(() {
          _addErrorMessage =
              'This biomarker already exists here. Tap its pencil icon to edit, or enter a distinct name.';
        });
        return;
      }
    }

    FocusScope.of(context).unfocus();
    setState(() {
      _isSavingNewMarker = true;
      _addErrorMessage = null;
    });

    final Map<String, dynamic> mutation = <String, dynamic>{
      'marker_key': effectiveKey,
      'display_name': name,
      'event_type': 'new_study',
      'value': _parseValuePreservingQualitative(rawVal),
      if (unit.isNotEmpty) 'unit': unit,
      'sample_date': ?_addSampleDate,
      'category_id': _addCategoryId,
      'is_user_corrected': true,
      'correction_reason': 'Manually added by patient',
    };

    try {
      await widget.onSubmitMutation(<Map<String, dynamic>>[mutation]);
      if (!mounted) return;
      setState(() {
        _isSavingNewMarker = false;
        _isAddingMarker = false;
        _addErrorMessage = null;
      });
      _showStatusNotice('Biomarker saved to server.');
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isSavingNewMarker = false;
        _addErrorMessage = _friendlyError(e);
      });
    }
  }

  static String _friendlyError(Object e) {
    final s = e.toString().replaceFirst('Exception: ', '').trim();
    if (s.isEmpty) return 'Unable to save changes. Please retry.';
    return s.length > 160 ? '${s.substring(0, 157)}...' : s;
  }

  /// Debug-build-only redacted technical diagnostics (ZERO raw patient PHI).
  void _openRedactedDebugDiagnostics() {
    if (!kDebugMode) return;
    final ledger = widget.ledgerState;
    final sched = widget.schedulingStatus;
    final grouped = _groupActiveMarkersByCategory();
    showDialog<void>(
      context: context,
      builder: (ctx) => AlertDialog(
        backgroundColor: UploadsLabsHudPalette.cardSurface,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(14),
          side: const BorderSide(color: UploadsLabsHudPalette.borderSubtle),
        ),
        title: const Text(
          'LAB LEDGER DIAGNOSTICS (REDACTED)',
          style: TextStyle(
            color: UploadsLabsHudPalette.cyanTag,
            fontSize: 13,
            fontFamily: 'monospace',
            letterSpacing: 1.0,
          ),
        ),
        content: SingleChildScrollView(
          child: DefaultTextStyle(
            style: const TextStyle(
              color: UploadsLabsHudPalette.textValue,
              fontSize: 12,
              fontFamily: 'monospace',
              height: 1.45,
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: <Widget>[
                Text('ledger_version: ${ledger?.ledgerVersion ?? 0}'),
                Text(
                  'last_evaluated_version: ${ledger?.lastEvaluatedLedgerVersion ?? 0}',
                ),
                Text(
                  'has_unreviewed_changes: ${ledger?.hasUnreviewedLabChanges ?? false}',
                ),
                Text('ocr_in_flight: $_isServerSyncInFlight'),
                Text('active_markers_count: ${ledger?.activeMarkers.length ?? 0}'),
                Text(
                  'history_entries_count: ${ledger?.observationsHistory.length ?? 0}',
                ),
                Text('documents_count: ${ledger?.documents.length ?? 0}'),
                Text(
                  'pending_revision_task: ${sched?.hasPendingTask ?? false}',
                ),
                Text(
                  'ready_for_revision: ${sched?.isReadyForRevision ?? false}',
                ),
                const SizedBox(height: 8),
                const Text(
                  'category_counts:',
                  style: TextStyle(color: UploadsLabsHudPalette.textMuted),
                ),
                for (final cat in _categoryCatalog)
                  if ((grouped[cat.categoryId] ?? const []).isNotEmpty)
                    Text(
                      '  ${cat.categoryId}: ${grouped[cat.categoryId]!.length}',
                    ),
              ],
            ),
          ),
        ),
        actions: <Widget>[
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(),
            child: const Text(
              'Close',
              style: TextStyle(color: UploadsLabsHudPalette.cyanAccent),
            ),
          ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final double keyboardInset = MediaQuery.viewInsetsOf(context).bottom;

    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (bool didPop, Object? _) {
        if (!didPop) {
          _handleHardwareBack();
        }
      },
      child: LayoutBuilder(
        builder: (BuildContext context, BoxConstraints constraints) {
          final Size mediaSize = MediaQuery.sizeOf(context);
          final double viewportWidth = constraints.hasBoundedWidth &&
                  constraints.maxWidth.isFinite &&
                  constraints.maxWidth > 0
              ? constraints.maxWidth
              : mediaSize.width;
          final double viewportHeight = constraints.hasBoundedHeight &&
                  constraints.maxHeight.isFinite &&
                  constraints.maxHeight > 0
              ? constraints.maxHeight
              : mediaSize.height;

          final double maxHudWidth = math.max(1.0, viewportWidth * 0.90);
          final double minHudWidth = math.min(280.0, maxHudWidth);
          final double hudWidth =
              (viewportWidth - 36.0).clamp(minHudWidth, maxHudWidth);
          final double maxHudHeight = math.max(1.0, viewportHeight * 0.82);
          final double minHudHeight = math.min(360.0, maxHudHeight);
          final double hudHeight =
              (viewportHeight * 0.80).clamp(minHudHeight, maxHudHeight);

          return Material(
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
                final double contentAlpha =
                    _contentOpacity.value.clamp(0.0, 1.0);
                final bool isInteractive =
                    !_isClosing && _shellController.value >= 0.99;

                return Stack(
                  fit: StackFit.expand,
                  children: <Widget>[
                    // 1. Dark scrim over 1.0x Dashboard (zero background zoom)
                    Positioned.fill(
                      child: GestureDetector(
                        key: const Key('uploads_labs_hud_scrim'),
                        behavior: HitTestBehavior.opaque,
                        onTap: isInteractive ? _requestCloseHud : null,
                        child: ColoredBox(
                          color: UploadsLabsHudPalette.bgObsidian
                              .withValues(alpha: scrimAlpha),
                        ),
                      ),
                    ),

                    // 2. Center horizontal cyan axis line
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
                                    key: const Key('uploads_labs_axis_line'),
                                    height: 2.0,
                                    decoration: BoxDecoration(
                                      color: UploadsLabsHudPalette.cyanAccent
                                          .withValues(alpha: 0.72),
                                      borderRadius: BorderRadius.circular(1.0),
                                      boxShadow: <BoxShadow>[
                                        BoxShadow(
                                          color: UploadsLabsHudPalette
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
                      AnimatedPadding(
                        duration: const Duration(milliseconds: 180),
                        curve: Curves.easeOutCubic,
                        padding: EdgeInsets.only(bottom: keyboardInset * 0.45),
                        child: Center(
                          child: IgnorePointer(
                            ignoring: !isInteractive,
                            child: SizedBox(
                              key: const Key('uploads_labs_hud_container'),
                              width: hudWidth,
                              height: (hudHeight * heightFactor)
                                  .clamp(4.0, hudHeight),
                              child: _buildGlassShell(
                                fullWidth: hudWidth,
                                fullHeight: hudHeight,
                                heightFactor: heightFactor,
                                contentOpacity: contentAlpha,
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
        },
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
              color: UploadsLabsHudPalette.bgObsidian.withValues(alpha: 0.85),
              borderRadius: BorderRadius.circular(18.0),
              border: const Border.symmetric(
                vertical: BorderSide(
                  color: UploadsLabsHudPalette.borderSubtle,
                  width: 1.0,
                ),
              ),
            ),
            child: Stack(
              fit: StackFit.expand,
              children: <Widget>[
                // Symmetric Y reveal via ClipRect + Align(heightFactor) — ZERO scaleY!
                ClipRect(
                  key: const Key('uploads_labs_clip_rect'),
                  child: OverflowBox(
                    alignment: Alignment.center,
                    minWidth: fullWidth,
                    maxWidth: fullWidth,
                    minHeight: fullHeight,
                    maxHeight: fullHeight,
                    child: Align(
                      key: const Key('uploads_labs_height_align'),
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

                // Top luminous cyan bar (height 2px, blur 10px, opacity 0.45)
                Positioned(
                  top: 0,
                  left: 0,
                  right: 0,
                  child: IgnorePointer(
                    child: Container(
                      key: const Key('uploads_labs_top_edge'),
                      height: 2.0,
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          colors: <Color>[
                            UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.12),
                            UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.68),
                            UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.68),
                            UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.12),
                          ],
                          stops: const <double>[0.0, 0.14, 0.86, 1.0],
                        ),
                        boxShadow: <BoxShadow>[
                          BoxShadow(
                            color: UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.45),
                            blurRadius: 10.0,
                            spreadRadius: 0.5,
                          ),
                        ],
                      ),
                    ),
                  ),
                ),

                // Bottom luminous cyan bar (height 2px, blur 10px, opacity 0.45)
                Positioned(
                  bottom: 0,
                  left: 0,
                  right: 0,
                  child: IgnorePointer(
                    child: Container(
                      key: const Key('uploads_labs_bottom_edge'),
                      height: 2.0,
                      decoration: BoxDecoration(
                        gradient: LinearGradient(
                          colors: <Color>[
                            UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.12),
                            UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.68),
                            UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.68),
                            UploadsLabsHudPalette.cyanAccent
                                .withValues(alpha: 0.12),
                          ],
                          stops: const <double>[0.0, 0.14, 0.86, 1.0],
                        ),
                        boxShadow: <BoxShadow>[
                          BoxShadow(
                            color: UploadsLabsHudPalette.cyanAccent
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

  Widget _buildHudInnerLayout() {
    final grouped = _groupActiveMarkersByCategory();
    final double t = _slideProgress.value;
    final bool showFolderLayer = _renderedCategoryId != null || t > 0.001;

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        _buildFixedHeader(grouped: grouped, slideT: t),
        const Divider(
          height: 1.0,
          thickness: 1.0,
          color: UploadsLabsHudPalette.borderSubtle,
        ),
        Expanded(
          child: ClipRect(
            key: const Key('uploads_labs_slide_clip'),
            child: Stack(
              fit: StackFit.expand,
              children: <Widget>[
                // State 1 — Root layer (slides gently left and fades fully to 0.0 during folder transition)
                FractionalTranslation(
                  translation: Offset(-0.28 * t, 0.0),
                  child: Opacity(
                    opacity: (1.0 - t).clamp(0.0, 1.0),
                    child: IgnorePointer(
                      ignoring: t > 0.05,
                      child: _buildRootView(grouped),
                    ),
                  ),
                ),

                // State 2 — Category Folder layer (slides in from right)
                if (showFolderLayer && _renderedCategoryId != null)
                  FractionalTranslation(
                    translation: Offset(1.0 - t, 0.0),
                    child: IgnorePointer(
                      ignoring: t < 0.95,
                      child: _buildCategoryFolderView(
                        categoryId: _renderedCategoryId!,
                        markers: grouped[_renderedCategoryId!] ?? const [],
                      ),
                    ),
                  ),
              ],
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildFixedHeader({
    required Map<String, List<LabObservationEntry>> grouped,
    required double slideT,
  }) {
    final bool inFolder = _renderedCategoryId != null && slideT > 0.01;
    final String folderId = _renderedCategoryId ?? '';
    final int folderMarkerCount =
        inFolder ? (grouped[folderId]?.length ?? 0) : 0;

    return Padding(
      padding: const EdgeInsets.fromLTRB(18.0, 16.0, 10.0, 12.0),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.center,
        children: <Widget>[
          // Animated circular back button when inside folder
          if (inFolder)
            Opacity(
              opacity: _backButtonOpacity.value.clamp(0.0, 1.0),
              child: Padding(
                padding: const EdgeInsets.only(right: 6.0),
                child: SizedBox(
                  width: 44.0,
                  height: 44.0,
                  child: Center(
                    child: Material(
                      color: Colors.transparent,
                      child: InkWell(
                        key: const Key('uploads_labs_back_button'),
                        borderRadius: BorderRadius.circular(18.0),
                        onTap: _navigateBackToRoot,
                        child: Container(
                          width: 32.0,
                          height: 32.0,
                          decoration: BoxDecoration(
                            color: UploadsLabsHudPalette.controlSurface,
                            shape: BoxShape.circle,
                            border: Border.all(
                              color: UploadsLabsHudPalette.borderSubtle,
                              width: 1.0,
                            ),
                          ),
                          child: const Icon(
                            Icons.chevron_left_rounded,
                            color: UploadsLabsHudPalette.textPrimary,
                            size: 20.0,
                          ),
                        ),
                      ),
                    ),
                  ),
                ),
              ),
            ),

          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: <Widget>[
                GestureDetector(
                  behavior: HitTestBehavior.opaque,
                  onLongPress:
                      kDebugMode ? _openRedactedDebugDiagnostics : null,
                  child: Text(
                    inFolder
                        ? 'LAB LEDGER • $folderMarkerCount ${folderMarkerCount == 1 ? 'MARKER' : 'MARKERS'}'
                        : 'AEGIS // LAB LEDGER',
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontFamily: 'monospace',
                      fontSize: 11.0,
                      letterSpacing: 1.4,
                      fontWeight: FontWeight.w500,
                      color: UploadsLabsHudPalette.cyanTag,
                    ),
                  ),
                ),
                const SizedBox(height: 4.0),
                Text(
                  inFolder ? _categoryDisplayName(folderId) : 'Uploads & Labs',
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontSize: inFolder ? 20.0 : 23.0,
                    fontWeight: FontWeight.w500,
                    color: UploadsLabsHudPalette.textPrimary,
                    letterSpacing: -0.2,
                  ),
                ),
              ],
            ),
          ),

          // Stationary round × close button (32x32 visual, 44x44 tap target)
          SizedBox(
            width: 44.0,
            height: 44.0,
            child: Center(
              child: Material(
                color: Colors.transparent,
                child: InkWell(
                  key: const Key('uploads_labs_close_button'),
                  borderRadius: BorderRadius.circular(20.0),
                  onTap: _requestCloseHud,
                  child: Container(
                    width: 32.0,
                    height: 32.0,
                    decoration: BoxDecoration(
                      color: UploadsLabsHudPalette.controlSurface,
                      shape: BoxShape.circle,
                      border: Border.all(
                        color: UploadsLabsHudPalette.borderSubtle,
                        width: 1.0,
                      ),
                    ),
                    child: const Icon(
                      Icons.close_rounded,
                      color: UploadsLabsHudPalette.textMuted,
                      size: 17.0,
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

  Widget _buildRootView(Map<String, List<LabObservationEntry>> grouped) {
    final List<LabCategoryDescriptor> nonEmptyCategories = _categoryCatalog
        .where((c) => (grouped[c.categoryId] ?? const []).isNotEmpty)
        .toList(growable: false);

    final bool isSearching = _searchQuery.trim().isNotEmpty;
    final List<LabObservationEntry> searchResults =
        isSearching ? _searchAllMarkers(_searchQuery) : const [];

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        // Fixed upload strip (D2)
        Padding(
          padding: const EdgeInsets.fromLTRB(16.0, 14.0, 16.0, 10.0),
          child: _buildUploadStrip(),
        ),

        // Fixed global search + compact Add Marker entry (D3 + F1)
        Padding(
          padding: const EdgeInsets.fromLTRB(16.0, 0.0, 16.0, 12.0),
          child: Row(
            children: <Widget>[
              Expanded(child: _buildSearchField()),
              const SizedBox(width: 8.0),
              _buildAddMarkerTriggerButton(defaultCategoryId: null),
            ],
          ),
        ),

        // Non-blocking transient feedback or sync error banner
        if (_statusNotice != null ||
            (widget.syncErrorMessage != null &&
                widget.syncErrorMessage!.trim().isNotEmpty))
          Padding(
            padding: const EdgeInsets.fromLTRB(16.0, 0.0, 16.0, 10.0),
            child: _buildFeedbackBanner(
              message: _statusNotice ?? widget.syncErrorMessage!,
              isError: _statusNotice != null ? _statusNoticeIsError : true,
            ),
          ),

        // Scrollable folders OR flat global search results
        Expanded(
          child: ListView(
            controller: _rootScrollController,
            padding: const EdgeInsets.fromLTRB(16.0, 2.0, 16.0, 18.0),
            children: <Widget>[
              if (_isAddingMarker && _activeCategoryId == null)
                Padding(
                  padding: const EdgeInsets.only(bottom: 12.0),
                  child: _buildAddMarkerInlineCard(),
                ),
              if (isSearching) ...<Widget>[
                if (searchResults.isEmpty)
                  const Padding(
                    padding: EdgeInsets.symmetric(vertical: 36.0),
                    child: Text(
                      'No matching biomarkers found.',
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        fontSize: 13.0,
                        color: UploadsLabsHudPalette.textDim,
                      ),
                    ),
                  )
                else
                  for (final obs in searchResults)
                    Padding(
                      padding: const EdgeInsets.only(bottom: 8.0),
                      child: _buildMarkerRowCard(
                        obs,
                        showSubduedCategoryTag: true,
                      ),
                    ),
              ] else ...<Widget>[
                if (widget.isLoadingLedger && nonEmptyCategories.isEmpty)
                  const Padding(
                    padding: EdgeInsets.symmetric(vertical: 42.0),
                    child: Center(
                      child: SizedBox(
                        width: 22.0,
                        height: 22.0,
                        child: CircularProgressIndicator(
                          strokeWidth: 2.0,
                          color: UploadsLabsHudPalette.cyanAccent,
                        ),
                      ),
                    ),
                  )
                else if (nonEmptyCategories.isEmpty)
                  const Padding(
                    padding: EdgeInsets.symmetric(
                      horizontal: 14.0,
                      vertical: 42.0,
                    ),
                    child: Text(
                      'No lab markers recorded yet. Upload a photo or PDF above to build your ledger.',
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        fontSize: 13.0,
                        height: 1.45,
                        color: UploadsLabsHudPalette.textDim,
                      ),
                    ),
                  )
                else
                  for (final cat in nonEmptyCategories)
                    Padding(
                      padding: const EdgeInsets.only(bottom: 10.0),
                      child: _buildCategoryFolderCard(
                        descriptor: cat,
                        markerCount: grouped[cat.categoryId]?.length ?? 0,
                      ),
                    ),
              ],
            ],
          ),
        ),
      ],
    );
  }

  Widget _buildUploadStrip() {
    final bool syncing = _isServerSyncInFlight;
    final int count = _effectiveSyncFileCount;
    final String syncTitle = count > 0
        ? 'Syncing $count ${count == 1 ? 'file' : 'files'} on server...'
        : 'Syncing lab results on server...';

    return Material(
      color: Colors.transparent,
      child: InkWell(
        key: const Key('uploads_labs_upload_strip'),
        borderRadius: BorderRadius.circular(12.0),
        onTap: syncing ? null : () => widget.onUploadRequested(),
        child: ClipRRect(
          borderRadius: BorderRadius.circular(12.0),
          child: Container(
            decoration: BoxDecoration(
              color: UploadsLabsHudPalette.cardSurface,
              borderRadius: BorderRadius.circular(12.0),
              border: Border.all(
                color: UploadsLabsHudPalette.cyanAccent.withValues(
                  alpha: syncing ? 0.45 : 0.35,
                ),
                width: 1.0,
              ),
            ),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: <Widget>[
                Padding(
                  padding: const EdgeInsets.symmetric(
                    horizontal: 16.0,
                    vertical: 12.0,
                  ),
                  child: syncing
                      ? Row(
                          children: <Widget>[
                            AnimatedBuilder(
                              animation: _syncPulseController,
                              builder: (BuildContext context, _) {
                                final pulse =
                                    0.45 + (_syncPulseController.value * 0.55);
                                return Container(
                                  key: const Key('uploads_labs_sync_dot'),
                                  width: 8.0,
                                  height: 8.0,
                                  decoration: BoxDecoration(
                                    color: UploadsLabsHudPalette.cyanAccent
                                        .withValues(alpha: pulse),
                                    shape: BoxShape.circle,
                                    boxShadow: <BoxShadow>[
                                      BoxShadow(
                                        color: UploadsLabsHudPalette.cyanAccent
                                            .withValues(alpha: pulse * 0.65),
                                        blurRadius: 8.0,
                                        spreadRadius: 1.0,
                                      ),
                                    ],
                                  ),
                                );
                              },
                            ),
                            const SizedBox(width: 14.0),
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                mainAxisSize: MainAxisSize.min,
                                children: <Widget>[
                                  Text(
                                    syncTitle,
                                    maxLines: 1,
                                    overflow: TextOverflow.ellipsis,
                                    style: const TextStyle(
                                      fontSize: 15.0,
                                      fontWeight: FontWeight.w500,
                                      color: UploadsLabsHudPalette.textPrimary,
                                    ),
                                  ),
                                  const SizedBox(height: 2.0),
                                  const Text(
                                    'Ledger will update automatically.',
                                    maxLines: 1,
                                    overflow: TextOverflow.ellipsis,
                                    style: TextStyle(
                                      fontSize: 12.0,
                                      color: UploadsLabsHudPalette.textMuted,
                                    ),
                                  ),
                                ],
                              ),
                            ),
                          ],
                        )
                      : Row(
                          children: const <Widget>[
                            Icon(
                              Icons.upload_outlined,
                              color: UploadsLabsHudPalette.cyanAccent,
                              size: 20.0,
                            ),
                            SizedBox(width: 12.0),
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                mainAxisSize: MainAxisSize.min,
                                children: <Widget>[
                                  Text(
                                    'Upload Lab Results',
                                    maxLines: 1,
                                    overflow: TextOverflow.ellipsis,
                                    style: TextStyle(
                                      fontSize: 15.0,
                                      fontWeight: FontWeight.w500,
                                      color: UploadsLabsHudPalette.textPrimary,
                                    ),
                                  ),
                                  SizedBox(height: 2.0),
                                  Text(
                                    'Photo or PDF • Syncs on server',
                                    maxLines: 1,
                                    overflow: TextOverflow.ellipsis,
                                    style: TextStyle(
                                      fontSize: 12.0,
                                      color: UploadsLabsHudPalette.textMuted,
                                    ),
                                  ),
                                ],
                              ),
                            ),
                            SizedBox(width: 8.0),
                            Icon(
                              Icons.add_rounded,
                              color: UploadsLabsHudPalette.cyanAccent,
                              size: 18.0,
                            ),
                          ],
                        ),
                ),
                if (syncing)
                  SizedBox(
                    height: 2.0,
                    child: LinearProgressIndicator(
                      key: const Key('uploads_labs_sync_progress'),
                      backgroundColor: UploadsLabsHudPalette.cyanAccent
                          .withValues(alpha: 0.14),
                      valueColor: AlwaysStoppedAnimation<Color>(
                        UploadsLabsHudPalette.cyanAccent.withValues(alpha: 0.78),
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

  Widget _buildSearchField() {
    return Container(
      height: 42.0,
      decoration: BoxDecoration(
        color: UploadsLabsHudPalette.searchSurface,
        borderRadius: BorderRadius.circular(10.0),
        border: Border.all(
          color: UploadsLabsHudPalette.borderSubtle,
          width: 1.0,
        ),
      ),
      child: TextField(
        key: const Key('uploads_labs_search_field'),
        controller: _searchController,
        focusNode: _searchFocusNode,
        autofocus: false,
        style: const TextStyle(
          fontSize: 14.0,
          color: UploadsLabsHudPalette.textPrimary,
        ),
        cursorColor: UploadsLabsHudPalette.cyanAccent,
        decoration: InputDecoration(
          isDense: true,
          border: InputBorder.none,
          contentPadding: const EdgeInsets.symmetric(
            horizontal: 10.0,
            vertical: 11.0,
          ),
          prefixIcon: const Icon(
            Icons.search_rounded,
            size: 18.0,
            color: UploadsLabsHudPalette.textDim,
          ),
          prefixIconConstraints: const BoxConstraints(
            minWidth: 36.0,
            minHeight: 42.0,
          ),
          hintText: 'Search biomarkers...',
          hintStyle: const TextStyle(
            fontSize: 14.0,
            color: UploadsLabsHudPalette.textDim,
          ),
          suffixIcon: _searchQuery.isNotEmpty
              ? IconButton(
                  key: const Key('uploads_labs_search_clear'),
                  icon: const Icon(
                    Icons.close_rounded,
                    size: 16.0,
                    color: UploadsLabsHudPalette.textMuted,
                  ),
                  onPressed: () {
                    _searchController.clear();
                    setState(() {
                      _searchQuery = '';
                    });
                  },
                )
              : null,
        ),
        onChanged: (value) {
          setState(() {
            _searchQuery = value;
          });
        },
      ),
    );
  }

  Widget _buildAddMarkerTriggerButton({required String? defaultCategoryId}) {
    final bool active = _isAddingMarker;
    return Material(
      color: Colors.transparent,
      child: InkWell(
        key: Key(
          defaultCategoryId == null
              ? 'uploads_labs_add_marker_root_btn'
              : 'uploads_labs_add_marker_folder_btn',
        ),
        borderRadius: BorderRadius.circular(10.0),
        onTap: () {
          if (_isAddingMarker) {
            _cancelAddMarker();
          } else {
            _openAddMarker(defaultCategoryId: defaultCategoryId);
          }
        },
        child: Container(
          height: 42.0,
          padding: const EdgeInsets.symmetric(horizontal: 11.0),
          decoration: BoxDecoration(
            color: active
                ? UploadsLabsHudPalette.cardExpandedSurface
                : UploadsLabsHudPalette.cardSurface,
            borderRadius: BorderRadius.circular(10.0),
            border: Border.all(
              color: active
                  ? UploadsLabsHudPalette.cyanAccent.withValues(alpha: 0.55)
                  : UploadsLabsHudPalette.borderSubtle,
              width: 1.0,
            ),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: const <Widget>[
              Icon(
                Icons.add_rounded,
                size: 16.0,
                color: UploadsLabsHudPalette.cyanAccent,
              ),
              SizedBox(width: 4.0),
              Text(
                'Add',
                style: TextStyle(
                  fontSize: 13.0,
                  fontWeight: FontWeight.w500,
                  color: UploadsLabsHudPalette.textValue,
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildCategoryFolderCard({
    required LabCategoryDescriptor descriptor,
    required int markerCount,
  }) {
    return Material(
      color: Colors.transparent,
      child: InkWell(
        key: Key('uploads_labs_folder_${descriptor.categoryId}'),
        borderRadius: BorderRadius.circular(12.0),
        onTap: () => _openCategoryFolder(descriptor.categoryId),
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 16.0, vertical: 14.0),
          decoration: BoxDecoration(
            color: UploadsLabsHudPalette.cardSurface.withValues(alpha: 0.90),
            borderRadius: BorderRadius.circular(12.0),
            border: Border.all(
              color: UploadsLabsHudPalette.borderSubtle,
              width: 1.0,
            ),
          ),
          child: Row(
            children: <Widget>[
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: <Widget>[
                    Text(
                      descriptor.displayName,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        fontSize: 16.0,
                        fontWeight: FontWeight.w500,
                        color: UploadsLabsHudPalette.textPrimary,
                      ),
                    ),
                    const SizedBox(height: 3.0),
                    Text(
                      '$markerCount ${markerCount == 1 ? 'marker' : 'markers'}',
                      style: const TextStyle(
                        fontSize: 12.0,
                        color: UploadsLabsHudPalette.textMuted,
                      ),
                    ),
                  ],
                ),
              ),
              const SizedBox(width: 8.0),
              const Icon(
                Icons.chevron_right_rounded,
                size: 18.0,
                color: UploadsLabsHudPalette.textMuted,
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildCategoryFolderView({
    required String categoryId,
    required List<LabObservationEntry> markers,
  }) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: <Widget>[
        if (_statusNotice != null)
          Padding(
            padding: const EdgeInsets.fromLTRB(16.0, 12.0, 16.0, 0.0),
            child: _buildFeedbackBanner(
              message: _statusNotice!,
              isError: _statusNoticeIsError,
            ),
          ),
        Expanded(
          child: ListView(
            controller: _folderScrollController,
            padding: const EdgeInsets.fromLTRB(16.0, 12.0, 16.0, 18.0),
            children: <Widget>[
              for (final obs in markers)
                Padding(
                  padding: const EdgeInsets.only(bottom: 8.0),
                  child: _buildMarkerRowCard(obs),
                ),
              // Render inline Add card in place at bottom of folder so it never opens off-screen
              if (_isAddingMarker && _activeCategoryId == categoryId)
                Padding(
                  padding: const EdgeInsets.only(top: 4.0, bottom: 8.0),
                  child: _buildAddMarkerInlineCard(),
                )
              else
                Padding(
                  padding: const EdgeInsets.only(top: 6.0),
                  child: Align(
                    alignment: Alignment.centerRight,
                    child: _buildAddMarkerTriggerButton(
                      defaultCategoryId: categoryId,
                    ),
                  ),
                ),
            ],
          ),
        ),
      ],
    );
  }

  Widget _buildMarkerRowCard(
    LabObservationEntry obs, {
    bool showSubduedCategoryTag = false,
  }) {
    final bool isExpanded = _editingMarkerKey == obs.markerKey;
    final String? refText = _formatReferenceRange(obs.referenceRange);

    return AnimatedContainer(
      duration: const Duration(milliseconds: 220),
      curve: Curves.easeOutCubic,
      decoration: BoxDecoration(
        color: isExpanded
            ? UploadsLabsHudPalette.cardExpandedSurface
            : UploadsLabsHudPalette.cardSurface.withValues(alpha: 0.90),
        borderRadius: BorderRadius.circular(10.0),
        border: Border.all(
          color: isExpanded
              ? UploadsLabsHudPalette.cyanAccent.withValues(alpha: 0.55)
              : UploadsLabsHudPalette.borderSubtle,
          width: 1.0,
        ),
      ),
      child: AnimatedSize(
        duration: const Duration(milliseconds: 220),
        curve: Curves.easeOutCubic,
        alignment: Alignment.topCenter,
        child: isExpanded
            ? _buildExpandedEditContent(obs: obs, refText: refText)
            : _buildCollapsedRowContent(
                obs: obs,
                showSubduedCategoryTag: showSubduedCategoryTag,
              ),
      ),
    );
  }

  /// State 2 — Single-line collapsed marker row (E2).
  /// Strictly NO date, NO reference range, NO traffic-light coloring, NO full-row tap-to-edit.
  Widget _buildCollapsedRowContent({
    required LabObservationEntry obs,
    required bool showSubduedCategoryTag,
  }) {
    final String valueUnit = _formatCollapsedValueUnit(obs);
    return Padding(
      key: Key('uploads_labs_marker_row_${obs.markerKey}'),
      padding: const EdgeInsets.fromLTRB(14.0, 6.0, 6.0, 6.0),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        mainAxisSize: MainAxisSize.min,
        children: <Widget>[
          if (showSubduedCategoryTag)
            Padding(
              padding: const EdgeInsets.only(top: 4.0, bottom: 1.0),
              child: Text(
                _categoryDisplayName(obs.categoryId),
                maxLines: 1,
                overflow: TextOverflow.ellipsis,
                style: const TextStyle(
                  fontSize: 10.5,
                  color: UploadsLabsHudPalette.textDim,
                  letterSpacing: 0.2,
                ),
              ),
            ),
          Row(
            children: <Widget>[
              Expanded(
                child: Text(
                  obs.displayName,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                    fontSize: 15.0,
                    fontWeight: FontWeight.w400,
                    color: UploadsLabsHudPalette.textPrimary,
                  ),
                ),
              ),
              const SizedBox(width: 10.0),
              ConstrainedBox(
                constraints: const BoxConstraints(maxWidth: 132.0),
                child: Text(
                  valueUnit,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  textAlign: TextAlign.right,
                  style: const TextStyle(
                    fontSize: 15.0,
                    fontWeight: FontWeight.w500,
                    color: UploadsLabsHudPalette.textValue,
                    fontFeatures: <FontFeature>[FontFeature.tabularFigures()],
                  ),
                ),
              ),
              const SizedBox(width: 4.0),
              // Pencil-only edit trigger in its own 40x40px tap target
              SizedBox(
                width: 40.0,
                height: 40.0,
                child: Material(
                  color: Colors.transparent,
                  child: InkWell(
                    key: Key('uploads_labs_pencil_${obs.markerKey}'),
                    borderRadius: BorderRadius.circular(20.0),
                    onTap: () => _openInlineEdit(obs),
                    child: const Center(
                      child: Icon(
                        Icons.edit_outlined,
                        size: 16.0,
                        color: UploadsLabsHudPalette.textMuted,
                      ),
                    ),
                  ),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  /// State 3 — Inline Edit card (F). `autofocus: false` on all inputs!
  Widget _buildExpandedEditContent({
    required LabObservationEntry obs,
    required String? refText,
  }) {
    final bool useNumericKeyboard =
        _looksPurelyNumeric(_formatEditableValue(obs));

    return Padding(
      key: Key('uploads_labs_inline_edit_${obs.markerKey}'),
      padding: const EdgeInsets.fromLTRB(14.0, 14.0, 14.0, 14.0),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: <Widget>[
          Text(
            obs.displayName,
            maxLines: 2,
            overflow: TextOverflow.ellipsis,
            style: const TextStyle(
              fontSize: 15.0,
              fontWeight: FontWeight.w500,
              color: UploadsLabsHudPalette.textPrimary,
            ),
          ),
          if (refText != null) ...<Widget>[
            const SizedBox(height: 3.0),
            Text(
              'Ref: $refText',
              style: const TextStyle(
                fontSize: 12.0,
                color: UploadsLabsHudPalette.textMuted,
              ),
            ),
          ],
          const SizedBox(height: 12.0),

          // Row 1: VALUE (65%) + UNIT (35%)
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: <Widget>[
              Expanded(
                flex: 65,
                child: _buildLabeledDarkInput(
                  fieldKey: Key('uploads_labs_edit_value_${obs.markerKey}'),
                  label: 'VALUE',
                  controller: _editValueController,
                  keyboardType: useNumericKeyboard
                      ? const TextInputType.numberWithOptions(decimal: true)
                      : TextInputType.text,
                  enabled: !_isSavingEdit,
                ),
              ),
              const SizedBox(width: 10.0),
              Expanded(
                flex: 35,
                child: _buildLabeledDarkInput(
                  fieldKey: Key('uploads_labs_edit_unit_${obs.markerKey}'),
                  label: 'UNIT',
                  controller: _editUnitController,
                  keyboardType: TextInputType.text,
                  enabled: !_isSavingEdit,
                ),
              ),
            ],
          ),
          const SizedBox(height: 10.0),

          // Row 2: SAMPLE DATE picker button (full width)
          _buildSampleDatePickerField(
            fieldKey: Key('uploads_labs_edit_date_${obs.markerKey}'),
            isoDate: _editSampleDate,
            enabled: !_isSavingEdit,
            onTap: () async {
              final picked = await _pickSampleDate(_editSampleDate);
              if (picked != null && mounted) {
                setState(() {
                  _editSampleDate = picked;
                });
              }
            },
          ),

          if (_editErrorMessage != null) ...<Widget>[
            const SizedBox(height: 8.0),
            Text(
              _editErrorMessage!,
              style: const TextStyle(
                fontSize: 12.0,
                color: UploadsLabsHudPalette.errorAccent,
              ),
            ),
          ],

          const SizedBox(height: 12.0),

          // Actions bottom-right: Cancel + cyan capsule Save
          Row(
            mainAxisAlignment: MainAxisAlignment.end,
            children: <Widget>[
              TextButton(
                key: Key('uploads_labs_edit_cancel_${obs.markerKey}'),
                onPressed: _isSavingEdit ? null : () => _cancelInlineEdit(),
                style: TextButton.styleFrom(
                  foregroundColor: UploadsLabsHudPalette.textMuted,
                  padding: const EdgeInsets.symmetric(
                    horizontal: 12.0,
                    vertical: 8.0,
                  ),
                ),
                child: const Text(
                  'Cancel',
                  style: TextStyle(
                    fontSize: 13.0,
                    fontWeight: FontWeight.w400,
                    color: UploadsLabsHudPalette.textMuted,
                  ),
                ),
              ),
              const SizedBox(width: 12.0),
              SizedBox(
                height: 36.0,
                child: ElevatedButton(
                  key: Key('uploads_labs_edit_save_${obs.markerKey}'),
                  onPressed:
                      _isSavingEdit ? null : () => _saveInlineEdit(obs),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: UploadsLabsHudPalette.cyanAccent,
                    foregroundColor: UploadsLabsHudPalette.bgObsidian,
                    disabledBackgroundColor: UploadsLabsHudPalette.cyanAccent
                        .withValues(alpha: 0.45),
                    elevation: 0,
                    padding: const EdgeInsets.symmetric(horizontal: 20.0),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(18.0),
                    ),
                  ),
                  child: _isSavingEdit
                      ? const SizedBox(
                          width: 14.0,
                          height: 14.0,
                          child: CircularProgressIndicator(
                            strokeWidth: 2.0,
                            color: UploadsLabsHudPalette.bgObsidian,
                          ),
                        )
                      : const Text(
                          'Save',
                          style: TextStyle(
                            fontSize: 13.0,
                            fontWeight: FontWeight.w600,
                            color: UploadsLabsHudPalette.bgObsidian,
                          ),
                        ),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  /// Inline Add Missing Biomarker card (F1), visually unified with Inline Edit.
  Widget _buildAddMarkerInlineCard() {
    return Container(
      key: const Key('uploads_labs_add_marker_card'),
      padding: const EdgeInsets.all(14.0),
      decoration: BoxDecoration(
        color: UploadsLabsHudPalette.cardExpandedSurface,
        borderRadius: BorderRadius.circular(12.0),
        border: Border.all(
          color: UploadsLabsHudPalette.cyanAccent.withValues(alpha: 0.55),
          width: 1.0,
        ),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: <Widget>[
          const Text(
            'Add Missing Biomarker',
            style: TextStyle(
              fontSize: 15.0,
              fontWeight: FontWeight.w500,
              color: UploadsLabsHudPalette.textPrimary,
            ),
          ),
          const SizedBox(height: 2.0),
          const Text(
            'Saved as patient-entered observation on server',
            style: TextStyle(
              fontSize: 11.5,
              color: UploadsLabsHudPalette.textMuted,
            ),
          ),
          const SizedBox(height: 12.0),

          // Category selector (strictly the 10 server categories)
          Container(
            padding: const EdgeInsets.fromLTRB(12.0, 6.0, 10.0, 4.0),
            decoration: BoxDecoration(
              color: UploadsLabsHudPalette.inputSurface,
              borderRadius: BorderRadius.circular(8.0),
              border: Border.all(
                color: UploadsLabsHudPalette.borderSubtle,
                width: 1.0,
              ),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: <Widget>[
                const Text(
                  'CATEGORY',
                  style: TextStyle(
                    fontSize: 10.0,
                    letterSpacing: 0.8,
                    fontWeight: FontWeight.w500,
                    color: UploadsLabsHudPalette.textMuted,
                  ),
                ),
                DropdownButtonHideUnderline(
                  child: DropdownButton<String>(
                    key: const Key('uploads_labs_add_category_dropdown'),
                    value: _categoryCatalog
                            .any((c) => c.categoryId == _addCategoryId)
                        ? _addCategoryId
                        : _categoryCatalog.first.categoryId,
                    isExpanded: true,
                    isDense: true,
                    dropdownColor: UploadsLabsHudPalette.cardSurface,
                    iconEnabledColor: UploadsLabsHudPalette.textMuted,
                    style: const TextStyle(
                      fontSize: 14.0,
                      color: UploadsLabsHudPalette.textPrimary,
                    ),
                    items: _categoryCatalog
                        .map(
                          (cat) => DropdownMenuItem<String>(
                            value: cat.categoryId,
                            child: Text(
                              cat.displayName,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                            ),
                          ),
                        )
                        .toList(growable: false),
                    onChanged: _isSavingNewMarker
                        ? null
                        : (String? val) {
                            if (val != null) {
                              setState(() {
                                _addCategoryId = val;
                              });
                            }
                          },
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(height: 10.0),

          _buildLabeledDarkInput(
            fieldKey: const Key('uploads_labs_add_name_field'),
            label: 'BIOMARKER NAME',
            controller: _addNameController,
            hintText: 'e.g. Ferritin',
            keyboardType: TextInputType.text,
            enabled: !_isSavingNewMarker,
          ),
          const SizedBox(height: 10.0),

          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: <Widget>[
              Expanded(
                flex: 65,
                child: _buildLabeledDarkInput(
                  fieldKey: const Key('uploads_labs_add_value_field'),
                  label: 'VALUE',
                  controller: _addValueController,
                  hintText: 'e.g. 68 or negative',
                  keyboardType: TextInputType.text,
                  enabled: !_isSavingNewMarker,
                ),
              ),
              const SizedBox(width: 10.0),
              Expanded(
                flex: 35,
                child: _buildLabeledDarkInput(
                  fieldKey: const Key('uploads_labs_add_unit_field'),
                  label: 'UNIT',
                  controller: _addUnitController,
                  hintText: 'ng/mL',
                  keyboardType: TextInputType.text,
                  enabled: !_isSavingNewMarker,
                ),
              ),
            ],
          ),
          const SizedBox(height: 10.0),

          _buildSampleDatePickerField(
            fieldKey: const Key('uploads_labs_add_date_field'),
            isoDate: _addSampleDate,
            enabled: !_isSavingNewMarker,
            onTap: () async {
              final picked = await _pickSampleDate(_addSampleDate);
              if (picked != null && mounted) {
                setState(() {
                  _addSampleDate = picked;
                });
              }
            },
          ),

          if (_addErrorMessage != null) ...<Widget>[
            const SizedBox(height: 8.0),
            Text(
              _addErrorMessage!,
              style: const TextStyle(
                fontSize: 12.0,
                color: UploadsLabsHudPalette.errorAccent,
              ),
            ),
          ],

          const SizedBox(height: 12.0),

          Row(
            mainAxisAlignment: MainAxisAlignment.end,
            children: <Widget>[
              TextButton(
                key: const Key('uploads_labs_add_cancel_btn'),
                onPressed: _isSavingNewMarker ? null : () => _cancelAddMarker(),
                child: const Text(
                  'Cancel',
                  style: TextStyle(
                    fontSize: 13.0,
                    color: UploadsLabsHudPalette.textMuted,
                  ),
                ),
              ),
              const SizedBox(width: 12.0),
              SizedBox(
                height: 36.0,
                child: ElevatedButton(
                  key: const Key('uploads_labs_add_save_btn'),
                  onPressed: _isSavingNewMarker ? null : _saveNewMarker,
                  style: ElevatedButton.styleFrom(
                    backgroundColor: UploadsLabsHudPalette.cyanAccent,
                    foregroundColor: UploadsLabsHudPalette.bgObsidian,
                    elevation: 0,
                    padding: const EdgeInsets.symmetric(horizontal: 20.0),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(18.0),
                    ),
                  ),
                  child: _isSavingNewMarker
                      ? const SizedBox(
                          width: 14.0,
                          height: 14.0,
                          child: CircularProgressIndicator(
                            strokeWidth: 2.0,
                            color: UploadsLabsHudPalette.bgObsidian,
                          ),
                        )
                      : const Text(
                          'Save',
                          style: TextStyle(
                            fontSize: 13.0,
                            fontWeight: FontWeight.w600,
                            color: UploadsLabsHudPalette.bgObsidian,
                          ),
                        ),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _buildLabeledDarkInput({
    required Key fieldKey,
    required String label,
    required TextEditingController controller,
    String? hintText,
    required TextInputType keyboardType,
    required bool enabled,
  }) {
    return TextField(
      key: fieldKey,
      controller: controller,
      autofocus: false,
      enabled: enabled,
      keyboardType: keyboardType,
      cursorColor: UploadsLabsHudPalette.cyanAccent,
      style: const TextStyle(
        fontSize: 15.0,
        fontWeight: FontWeight.w500,
        color: UploadsLabsHudPalette.textPrimary,
        fontFeatures: <FontFeature>[FontFeature.tabularFigures()],
      ),
      decoration: InputDecoration(
        labelText: label,
        labelStyle: const TextStyle(
          fontSize: 10.0,
          letterSpacing: 0.8,
          fontWeight: FontWeight.w500,
          color: UploadsLabsHudPalette.textMuted,
        ),
        floatingLabelBehavior: FloatingLabelBehavior.always,
        hintText: hintText,
        hintStyle: const TextStyle(
          fontSize: 13.5,
          fontWeight: FontWeight.w400,
          color: UploadsLabsHudPalette.textDim,
        ),
        filled: true,
        fillColor: UploadsLabsHudPalette.inputSurface,
        isDense: true,
        contentPadding: const EdgeInsets.fromLTRB(12.0, 14.0, 12.0, 10.0),
        enabledBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(8.0),
          borderSide: const BorderSide(
            color: UploadsLabsHudPalette.borderSubtle,
            width: 1.0,
          ),
        ),
        focusedBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(8.0),
          borderSide: const BorderSide(
            color: UploadsLabsHudPalette.cyanAccent,
            width: 1.2,
          ),
        ),
        disabledBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(8.0),
          borderSide: const BorderSide(
            color: UploadsLabsHudPalette.borderSubtle,
            width: 1.0,
          ),
        ),
      ),
    );
  }

  Widget _buildSampleDatePickerField({
    required Key fieldKey,
    required String? isoDate,
    required bool enabled,
    required VoidCallback onTap,
  }) {
    return Material(
      color: Colors.transparent,
      child: InkWell(
        key: fieldKey,
        borderRadius: BorderRadius.circular(8.0),
        onTap: enabled ? onTap : null,
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 12.0, vertical: 9.0),
          decoration: BoxDecoration(
            color: UploadsLabsHudPalette.inputSurface,
            borderRadius: BorderRadius.circular(8.0),
            border: Border.all(
              color: UploadsLabsHudPalette.borderSubtle,
              width: 1.0,
            ),
          ),
          child: Row(
            children: <Widget>[
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: <Widget>[
                    const Text(
                      'SAMPLE DATE',
                      style: TextStyle(
                        fontSize: 10.0,
                        letterSpacing: 0.8,
                        fontWeight: FontWeight.w500,
                        color: UploadsLabsHudPalette.textMuted,
                      ),
                    ),
                    const SizedBox(height: 3.0),
                    Text(
                      isoDate ?? 'Not specified',
                      style: TextStyle(
                        fontSize: 14.5,
                        fontWeight: FontWeight.w500,
                        color: isoDate != null
                            ? UploadsLabsHudPalette.textPrimary
                            : UploadsLabsHudPalette.textDim,
                        fontFeatures: const <FontFeature>[
                          FontFeature.tabularFigures(),
                        ],
                      ),
                    ),
                  ],
                ),
              ),
              const Icon(
                Icons.calendar_today_outlined,
                size: 16.0,
                color: UploadsLabsHudPalette.textMuted,
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildFeedbackBanner({
    required String message,
    required bool isError,
  }) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 12.0, vertical: 8.0),
      decoration: BoxDecoration(
        color: isError
            ? UploadsLabsHudPalette.errorAccent.withValues(alpha: 0.12)
            : UploadsLabsHudPalette.cyanAccent.withValues(alpha: 0.10),
        borderRadius: BorderRadius.circular(8.0),
        border: Border.all(
          color: isError
              ? UploadsLabsHudPalette.errorAccent.withValues(alpha: 0.45)
              : UploadsLabsHudPalette.cyanAccent.withValues(alpha: 0.35),
          width: 1.0,
        ),
      ),
      child: Text(
        message,
        style: TextStyle(
          fontSize: 12.0,
          color: isError
              ? UploadsLabsHudPalette.errorAccent
              : UploadsLabsHudPalette.cyanTag,
        ),
      ),
    );
  }
}
