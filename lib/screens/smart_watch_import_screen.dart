import 'dart:async';
import 'dart:convert';
import 'dart:math' as math;
import 'dart:ui' show ImageFilter;

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:image_picker/image_picker.dart';
import 'package:provider/provider.dart';
import '../services/api/aegis_api_client.dart';
import '../services/api/medical_ai_api_models.dart';
import '../services/api/vitals_api_models.dart';
import '../services/auth/auth_models.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/baseline_vitals_median_calculator.dart';
import '../services/health_data_provider.dart';
import '../services/sync/vitals_sync_queue.dart';
import '../services/vault_service.dart';
import '../services/vault_storage_service.dart';
import '../services/watch_vitals_provider.dart';
import 'upload_analysis_screen.dart';

/// Approved C4-C / C4-E.1 design tokens for the Baseline Vitals calibration screen.
class BaselineVitalsDesignTokens {
  static const Color bgPrimary = Color(0xFF080B10);
  static const Color surfaceCard = Color(0xFF0E131A);
  static const Color bgCard = surfaceCard;
  static const Color surfaceInput = Color(0xFF11161F);
  static const Color bgInput = surfaceInput;
  static const Color borderDefault = Color(0xFF222B38);
  static const Color borderStandard = borderDefault;
  static const Color borderAccent = Color(0xFF1B4952);
  static const Color borderDashedEcg = Color(0xFF2B3B47);
  static const Color borderModalNo = Color(0xFF263242);
  static const Color accentCyan = Color(0xFF2CE8F5);
  static const Color cyanCore = Color(0xFFE6FCFF);
  static const Color textPrimary = Color(0xFFFFFFFF);
  static const Color textSecondary = Color(0xFF8A94A6);
  static const Color textMuted = Color(0xFF566070);
  static const Color errorRed = Color(0xFFFF3B4E);
  static const Color errorPersistent = Color(0xFF8F1D28);
  static const Color warningAmber = Color(0xFFFFB020);
  static const Color successGreen = Color(0xFF2ED573);
}

/// Authoritative C4-E.1 status of the optional ECG (Lead I) upload card.
enum BaselineEcgStatus {
  empty,
  analyzing,
  verified,
  invalid,
}

class SmartWatchImportScreen extends StatefulWidget {
  final AegisApiClient? apiClient;
  final AuthSessionManager? authSessionManager;
  final XFile? initialEcgFile;
  final HealthDataProvider? healthDataProvider;
  final VitalsSyncQueue? syncQueue;
  final WatchVitalsProvider? watchVitalsProvider;
  final DateTime? watchReferenceTime;
  final VoidCallback? onNavigateToAtlas;
  final VoidCallback? onBack;
  final bool managedByRootGate;

  const SmartWatchImportScreen({
    super.key,
    this.apiClient,
    this.authSessionManager,
    this.initialEcgFile,
    this.healthDataProvider,
    this.syncQueue,
    this.watchVitalsProvider,
    this.watchReferenceTime,
    this.onNavigateToAtlas,
    this.onBack,
    this.managedByRootGate = false,
  });

  static const Duration clinicalBaselineHrWindow = Duration(hours: 24);
  static const int maxTelemetryEcgPhotos = 3;

  static bool isValidBloodPressure(int? sys, int? dia) {
    if (sys == null || dia == null) return false;
    return sys >= 40 && sys <= 300 && dia >= 20 && dia <= 200 && sys > dia;
  }

  static bool isValidPulse(int? pulse) {
    if (pulse == null) return false;
    return pulse >= 20 && pulse <= 300;
  }

  static bool isValidSpo2(int? spo2) {
    if (spo2 == null) return false;
    return spo2 >= 50 && spo2 <= 100;
  }

  @override
  State<SmartWatchImportScreen> createState() => SmartWatchImportScreenState();
}

class SmartWatchImportScreenState extends State<SmartWatchImportScreen>
    with TickerProviderStateMixin {
  final TextEditingController _systolicController = TextEditingController();
  final TextEditingController _diastolicController = TextEditingController();
  final TextEditingController _pulseController = TextEditingController();
  final TextEditingController _spo2Controller = TextEditingController();

  final FocusNode _sysFocusNode = FocusNode();
  final FocusNode _diaFocusNode = FocusNode();
  final FocusNode _pulseFocusNode = FocusNode();
  final FocusNode _spo2FocusNode = FocusNode();

  final GlobalKey _bpCardScrollKey = GlobalKey();
  final GlobalKey _pulseSpo2CardScrollKey = GlobalKey();
  final GlobalKey _ecgCardScrollKey = GlobalKey();

  String _ecgStatusText = "Upload ECG (Lead I)";
  bool _isEcgUploaded = false;
  bool _isEcgAnalyzing = false;
  bool _isEcgInvalidOrRejected = false;
  bool _isLocalPersistenceFailed = false;
  bool _isEcgStatusUncertain = false;
  bool _serverEcgInProgress = false;
  bool _isEcgMismatchBlocked = false;
  int _serverTelemetryEcgAttemptsUsed = 0;
  int _serverTelemetryEcgAttemptsMax =
      SmartWatchImportScreen.maxTelemetryEcgPhotos;
  bool _hasAuthoritativeServerEcgQuota = false;
  bool _serverEcgLimitReached = false;
  String? _ecgLimitNotice;
  PendingEcgOperation? _pendingEcgOp;
  String? _errorMessage;
  bool _isRetryable = false;
  XFile? _selectedImageFile;
  EcgVisionIntakeClientResponse? _latestEcgResponse;

  bool _isSaving = false;
  bool _isOptionalEcgModalOpen = false;
  String? _lastSavedSignature;
  bool _missingFieldsHighlighted = false;

  // C4-E.1 per-card error flash & shake state
  bool _bpErrorHighlighted = false;
  bool _isBpErrorFlashActive = false;
  Timer? _bpErrorFlashTimer;

  bool _pulseSpo2ErrorHighlighted = false;
  bool _isPulseSpo2ErrorFlashActive = false;
  Timer? _pulseSpo2ErrorFlashTimer;

  bool _isWatchSyncedFlashActive = false;
  Timer? _watchSyncedFlashTimer;

  bool _isEcgInvalidFlashActive = false;
  Timer? _ecgInvalidFlashTimer;

  bool _isEcgAnalyzingCyanHighlightActive = false;
  Timer? _ecgAnalyzingCyanHighlightTimer;

  late final AnimationController _bpShakeController;
  late final AnimationController _pulseSpo2ShakeController;
  late final AnimationController _ecgShakeController;
  late final AnimationController _ecgPulseController;
  late final AnimationController _ctaScaleController;

  bool _wasNumericallyReady = false;
  bool _isRestoringFromVault = false;

  // Watch Auto-Fill & HR-01 Authoritative Clinical Baseline state
  bool _isAutoFillingWatch = false;
  bool _isApplyingWatchAutoFill = false;
  int? _autoFilledPulseMedian;
  ClinicalBaselineResponseDto? _authoritativePulseBaseline;
  int? _autoFilledSpo2Median;
  BaselineMetricMedianResult? _autoFilledSpo2Result;
  String? _watchStatusMessage;
  bool _watchStatusIsError = false;

  /// Latest server-computed authoritative clinical HR baseline (HR-01).
  ClinicalBaselineResponseDto? get authoritativePulseBaseline =>
      _authoritativePulseBaseline;

  // Session/cycle isolation tracking
  VaultService? _observedVault;
  String? _boundPatientId;
  int? _boundSessionEpoch;
  String? _boundCycleId;

  @override
  void initState() {
    super.initState();
    _bpShakeController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 280),
    );
    _pulseSpo2ShakeController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 280),
    );
    _ecgShakeController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 280),
    );
    _ecgPulseController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 1400),
    );
    _ctaScaleController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 220),
    );

    _systolicController.addListener(_onBpInputChanged);
    _diastolicController.addListener(_onBpInputChanged);
    _pulseController.addListener(_onPulseTextChanged);
    _spo2Controller.addListener(_onSpo2TextChanged);

    _sysFocusNode.addListener(_onFocusChanged);
    _diaFocusNode.addListener(_onFocusChanged);
    _pulseFocusNode.addListener(_onFocusChanged);
    _spo2FocusNode.addListener(_onFocusChanged);

    if (widget.initialEcgFile != null) {
      _selectedImageFile = widget.initialEcgFile;
      _processSelectedEcgFile(widget.initialEcgFile!);
    } else {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted) return;
        _restoreSavedCycleVitalsAndEcgIfAny();
        _restorePendingEcgStateIfAny();
        unawaited(_hydrateAuthoritativeClinicalBaselineIfAny());
        unawaited(_hydrateServerTelemetryEcgQuotaIfAny());
      });
    }
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    try {
      final vault = Provider.of<VaultService>(context, listen: false);
      if (!identical(_observedVault, vault)) {
        _observedVault?.removeListener(_onVaultStateChanged);
        _observedVault = vault;
        _boundPatientId = vault.activePatientId;
        _boundSessionEpoch = vault.sessionEpoch;
        _boundCycleId = vault.activeOnboardingCycleId ?? vault.consiliumCycleId;
        vault.addListener(_onVaultStateChanged);
      }
    } catch (_) {}
  }

  void _onFocusChanged() {
    if (!mounted) return;
    setState(() {});
  }

  void _onVaultStateChanged() {
    final vault = _observedVault;
    if (vault == null || !mounted) return;
    final currentPatient = vault.activePatientId;
    final currentEpoch = vault.sessionEpoch;
    final currentCycle =
        vault.activeOnboardingCycleId ?? vault.consiliumCycleId;

    final bool patientOrEpochChanged =
        currentPatient != _boundPatientId || currentEpoch != _boundSessionEpoch;
    final bool cycleChanged = _boundCycleId != null &&
        currentCycle != null &&
        currentCycle != _boundCycleId;

    if (patientOrEpochChanged || cycleChanged) {
      _boundPatientId = currentPatient;
      _boundSessionEpoch = currentEpoch;
      _boundCycleId = currentCycle;
      _isApplyingWatchAutoFill = true;
      try {
        _systolicController.clear();
        _diastolicController.clear();
        _pulseController.clear();
        _spo2Controller.clear();
      } finally {
        _isApplyingWatchAutoFill = false;
      }
      _bpErrorFlashTimer?.cancel();
      _pulseSpo2ErrorFlashTimer?.cancel();
      _watchSyncedFlashTimer?.cancel();
      _ecgInvalidFlashTimer?.cancel();
      _ecgAnalyzingCyanHighlightTimer?.cancel();
      _stopEcgPulse();
      setState(() {
        _autoFilledPulseMedian = null;
        _authoritativePulseBaseline = null;
        _autoFilledSpo2Median = null;
        _autoFilledSpo2Result = null;
        _watchStatusMessage = null;
        _watchStatusIsError = false;
        _isAutoFillingWatch = false;
        _lastSavedSignature = null;
        _missingFieldsHighlighted = false;
        _bpErrorHighlighted = false;
        _isBpErrorFlashActive = false;
        _pulseSpo2ErrorHighlighted = false;
        _isPulseSpo2ErrorFlashActive = false;
        _isWatchSyncedFlashActive = false;
        _isEcgInvalidFlashActive = false;
        _isEcgAnalyzingCyanHighlightActive = false;
        _isEcgUploaded = false;
        _isEcgAnalyzing = false;
        _isEcgInvalidOrRejected = false;
        _isLocalPersistenceFailed = false;
        _isEcgStatusUncertain = false;
        _serverEcgInProgress = false;
        _isEcgMismatchBlocked = false;
        _serverTelemetryEcgAttemptsUsed = 0;
        _serverTelemetryEcgAttemptsMax =
            SmartWatchImportScreen.maxTelemetryEcgPhotos;
        _hasAuthoritativeServerEcgQuota = false;
        _serverEcgLimitReached = false;
        _ecgLimitNotice = null;
        _pendingEcgOp = null;
        _selectedImageFile = null;
        _latestEcgResponse = null;
        _ecgStatusText = "Upload ECG (Lead I)";
        _errorMessage = null;
        _wasNumericallyReady = false;
      });
    } else {
      _boundCycleId = currentCycle;
    }
  }

  bool get _isCurrentlyNumericallyReady {
    final int? rawSys = int.tryParse(_systolicController.text.trim());
    final int? rawDia = int.tryParse(_diastolicController.text.trim());
    final int? rawPulse = int.tryParse(_pulseController.text.trim());
    final int? rawSpo2 = int.tryParse(_spo2Controller.text.trim());
    return SmartWatchImportScreen.isValidBloodPressure(rawSys, rawDia) &&
        SmartWatchImportScreen.isValidPulse(rawPulse) &&
        SmartWatchImportScreen.isValidSpo2(rawSpo2);
  }

  void _checkAndTriggerActiveCtaFeedback() {
    final bool readyNow =
        _isCurrentlyNumericallyReady && !_isEcgAnalyzing && !_isSaving;
    if (readyNow && !_wasNumericallyReady) {
      _wasNumericallyReady = true;
      if (!_isRestoringFromVault) {
        HapticFeedback.lightImpact();
        _ctaScaleController.forward(from: 0.0);
      }
    } else if (!readyNow && !_isEcgAnalyzing && !_isSaving) {
      _wasNumericallyReady = false;
    }
  }

  void _persistDraftVitalsInVault() {
    if (_isRestoringFromVault) return;
    try {
      final vault = Provider.of<VaultService>(context, listen: false);
      final String? activeCycle =
          vault.activeOnboardingCycleId ?? vault.consiliumCycleId;
      final global = vault.getSystemContext('global');
      global['baseline_draft_cycle_id'] = activeCycle ?? '';
      global['baseline_draft_sys'] = _systolicController.text.trim();
      global['baseline_draft_dia'] = _diastolicController.text.trim();
      global['baseline_draft_pulse'] = _pulseController.text.trim();
      global['baseline_draft_spo2'] = _spo2Controller.text.trim();
    } catch (_) {}
  }

  void _onBpInputChanged() {
    if (!mounted) return;
    if (!_isRestoringFromVault) {
      _bpErrorHighlighted = false;
      _isBpErrorFlashActive = false;
      _bpErrorFlashTimer?.cancel();
      if (_isCurrentlyNumericallyReady) {
        _missingFieldsHighlighted = false;
      }
      _persistDraftVitalsInVault();
    }
    _checkAndTriggerActiveCtaFeedback();
    setState(() {});
  }

  void _onPulseTextChanged() {
    if (_isApplyingWatchAutoFill) return;
    final String trimmed = _pulseController.text.trim();
    if (_autoFilledPulseMedian != null &&
        trimmed != _autoFilledPulseMedian.toString()) {
      _autoFilledPulseMedian = null;
      _authoritativePulseBaseline = null;
    }
    if (!_isRestoringFromVault) {
      _pulseSpo2ErrorHighlighted = false;
      _isPulseSpo2ErrorFlashActive = false;
      _pulseSpo2ErrorFlashTimer?.cancel();
      if (_isCurrentlyNumericallyReady) {
        _missingFieldsHighlighted = false;
      }
      _persistDraftVitalsInVault();
    }
    _checkAndTriggerActiveCtaFeedback();
    if (mounted) {
      setState(() {});
    }
  }

  void _onSpo2TextChanged() {
    if (_isApplyingWatchAutoFill) return;
    final String trimmed = _spo2Controller.text.trim();
    if (_autoFilledSpo2Median != null &&
        trimmed != _autoFilledSpo2Median.toString()) {
      _autoFilledSpo2Median = null;
      _autoFilledSpo2Result = null;
    }
    if (!_isRestoringFromVault) {
      _pulseSpo2ErrorHighlighted = false;
      _isPulseSpo2ErrorFlashActive = false;
      _pulseSpo2ErrorFlashTimer?.cancel();
      if (_isCurrentlyNumericallyReady) {
        _missingFieldsHighlighted = false;
      }
      _persistDraftVitalsInVault();
    }
    _checkAndTriggerActiveCtaFeedback();
    if (mounted) {
      setState(() {});
    }
  }

  void _restoreSavedCycleVitalsAndEcgIfAny() {
    try {
      final vault = Provider.of<VaultService>(context, listen: false);
      final String? activeCycle =
          vault.activeOnboardingCycleId ?? vault.consiliumCycleId;

      final bool fieldsEmpty = _systolicController.text.trim().isEmpty &&
          _diastolicController.text.trim().isEmpty &&
          _pulseController.text.trim().isEmpty &&
          _spo2Controller.text.trim().isEmpty;

      if (fieldsEmpty) {
        final global = vault.getSystemContext('global');
        final String? draftCycle =
            global['baseline_draft_cycle_id']?.toString();
        final bool hasMatchingDraft = draftCycle != null &&
            ((activeCycle == null && draftCycle.isEmpty) ||
                (activeCycle != null && draftCycle == activeCycle));

        String? restoredSys;
        String? restoredDia;
        String? restoredPulse;
        String? restoredSpo2;

        if (hasMatchingDraft) {
          restoredSys = global['baseline_draft_sys']?.toString();
          restoredDia = global['baseline_draft_dia']?.toString();
          restoredPulse = global['baseline_draft_pulse']?.toString();
          restoredSpo2 = global['baseline_draft_spo2']?.toString();
        } else {
          final sw = vault.getSmartWatchData();
          final pressureMap = sw['pressure'] is Map ? sw['pressure'] as Map : null;
          final pulseMap = sw['pulse'] is Map ? sw['pulse'] as Map : null;
          final spo2Map = sw['spo2'] is Map ? sw['spo2'] as Map : null;

          final bool cycleMatches = activeCycle == null ||
              activeCycle.isEmpty ||
              (pressureMap != null && pressureMap['cycle_id'] == activeCycle) ||
              (pulseMap != null && pulseMap['cycle_id'] == activeCycle) ||
              (spo2Map != null && spo2Map['cycle_id'] == activeCycle);

          if (cycleMatches) {
            restoredSys = vault.systolic?.toString();
            restoredDia = vault.diastolic?.toString();
            restoredPulse = vault.pulse?.toString();
            restoredSpo2 = vault.spo2?.toString();
          }
        }

        if ((restoredSys != null && restoredSys.isNotEmpty) ||
            (restoredDia != null && restoredDia.isNotEmpty) ||
            (restoredPulse != null && restoredPulse.isNotEmpty) ||
            (restoredSpo2 != null && restoredSpo2.isNotEmpty)) {
          _isRestoringFromVault = true;
          try {
            if (restoredSys != null && restoredSys.isNotEmpty) {
              _systolicController.text = restoredSys;
            }
            if (restoredDia != null && restoredDia.isNotEmpty) {
              _diastolicController.text = restoredDia;
            }
            if (restoredPulse != null && restoredPulse.isNotEmpty) {
              _pulseController.text = restoredPulse;
            }
            if (restoredSpo2 != null && restoredSpo2.isNotEmpty) {
              _spo2Controller.text = restoredSpo2;
            }
            _wasNumericallyReady = _isCurrentlyNumericallyReady;
          } finally {
            _isRestoringFromVault = false;
          }
        }
      }

      // Restore verified ECG for the active cycle if present in Vault
      if (!_isEcgUploaded && !_isEcgAnalyzing && _latestEcgResponse == null) {
        final latestRec = vault.latestEcgRecord;
        if (latestRec != null &&
            latestRec['intake_version'] != null &&
            (activeCycle == null ||
                activeCycle.isEmpty ||
                latestRec['cycle_id'] == null ||
                latestRec['cycle_id'].toString().isEmpty ||
                latestRec['cycle_id'] == activeCycle)) {
          final restoredResponse = EcgVisionIntakeClientResponse(
            cycleId: latestRec['cycle_id']?.toString() ?? (activeCycle ?? ''),
            status: 'processed',
            intakeVersion: (latestRec['intake_version'] as num?)?.toInt() ?? 1,
            reportId: latestRec['report_id']?.toString(),
            imageHash: latestRec['image_hash']?.toString(),
            idempotencyKey: latestRec['idempotency_key']?.toString(),
            recordingType:
                latestRec['recording_type']?.toString() ?? 'single_lead_smartwatch',
            recordingQuality:
                latestRec['recording_quality']?.toString() ?? 'good',
            createdAtUtc: latestRec['created_at_utc']?.toString() ?? '',
            primaryConsiliumConcluded:
                latestRec['primary_consilium_concluded'] == true,
            privacyNotice: latestRec['privacy_notice']?.toString() ??
                'Raw ECG image purged immediately after Vision analysis',
          );
          final bool isPoorOrUnreadable =
              restoredResponse.isUnreadable || restoredResponse.isPoorQuality;
          final int attemptsUsed = _computeEffectiveEcgAttemptsUsed(
            vault,
            fallbackCount: restoredResponse.intakeVersion,
          );
          final bool limitReached =
              attemptsUsed >= _serverTelemetryEcgAttemptsMax;
          setState(() {
            _isEcgUploaded = true;
            _isEcgInvalidOrRejected = isPoorOrUnreadable;
            _latestEcgResponse = restoredResponse;
            _serverTelemetryEcgAttemptsUsed =
                math.max(_serverTelemetryEcgAttemptsUsed, attemptsUsed);
            _serverEcgLimitReached = _serverEcgLimitReached || limitReached;
            if (limitReached) {
              _ecgLimitNotice = _buildLimitReachedNotice(hasAcceptedEcg: true);
            }
            _ecgStatusText = isPoorOrUnreadable
                ? "ECG recorded (${restoredResponse.qualityDisplay}) ⚠️"
                : "ECG recorded on server (v${restoredResponse.intakeVersion}) ✓";
          });
        } else {
          // Even when 0 valid ECGs are stored (e.g. 3 unrelated attempts), restore local cycle attempt count
          final int persistedAttempts = _readPersistedCycleEcgAttempts(vault);
          if (persistedAttempts > 0) {
            final bool limitReached =
                persistedAttempts >= _serverTelemetryEcgAttemptsMax;
            setState(() {
              _serverTelemetryEcgAttemptsUsed =
                  math.max(_serverTelemetryEcgAttemptsUsed, persistedAttempts);
              _serverEcgLimitReached = _serverEcgLimitReached || limitReached;
              if (limitReached) {
                _ecgLimitNotice =
                    _buildLimitReachedNotice(hasAcceptedEcg: false);
              }
            });
          }
        }
      }
    } catch (_) {}
  }

  String _buildLimitReachedNotice({required bool hasAcceptedEcg}) {
    final int maxAttempts = _serverTelemetryEcgAttemptsMax;
    if (hasAcceptedEcg) {
      return 'All $maxAttempts ECG analysis attempts used for this cycle. Your uploaded ECG remains saved.';
    }
    return 'All $maxAttempts ECG analysis attempts used for this cycle. You can continue telemetry without ECG.';
  }

  String? _activeEcgCycleId(VaultService vault) {
    final String? raw = vault.consiliumCycleId ?? vault.activeOnboardingCycleId;
    if (raw == null) return null;
    final String trimmed = raw.trim();
    return trimmed.isEmpty ? null : trimmed;
  }

  int _readPersistedCycleEcgAttempts(VaultService vault) {
    final String? activeCycle = _activeEcgCycleId(vault);
    final global = vault.getSystemContext('global');
    final String? savedCycle =
        global['telemetry_ecg_attempts_cycle_id']?.toString().trim();
    final bool cycleMatches =
        (activeCycle == null && (savedCycle == null || savedCycle.isEmpty)) ||
            (activeCycle != null && savedCycle == activeCycle);
    if (!cycleMatches) return 0;
    return (global['telemetry_ecg_attempts_used'] as num?)?.toInt() ?? 0;
  }

  void _persistCycleEcgAttemptsInVault(
    VaultService vault, {
    required int attemptsUsed,
    int? attemptsMax,
  }) {
    try {
      final String? activeCycle = _activeEcgCycleId(vault);
      final global = vault.getSystemContext('global');
      global['telemetry_ecg_attempts_cycle_id'] = activeCycle ?? '';
      global['telemetry_ecg_attempts_used'] = attemptsUsed;
      if (attemptsMax != null && attemptsMax > 0) {
        global['telemetry_ecg_attempts_max'] = attemptsMax;
      }
    } catch (_) {}
  }

  ({int? used, int? max}) _extractAttemptQuotaFromBadRequest(
    AegisBadRequestException e,
  ) {
    try {
      final dynamic rawBody = e.responseBody;
      final dynamic decoded =
          rawBody is String ? json.decode(rawBody) : rawBody;
      if (decoded is Map) {
        final dynamic detail = decoded['detail'];
        final Map structured = detail is Map ? detail : decoded;
        final int? used =
            (structured['attempts_used'] as num?)?.toInt() ??
                (structured['accepted_count'] as num?)?.toInt();
        final int? maxAttempts =
            (structured['attempts_max'] as num?)?.toInt() ??
                (structured['max_photos'] as num?)?.toInt();
        return (used: used, max: maxAttempts);
      }
    } catch (_) {}
    return (used: null, max: null);
  }

  int _computeEffectiveEcgAttemptsUsed(
    VaultService vault, {
    int fallbackCount = 0,
  }) {
    final String? activeCycle = _activeEcgCycleId(vault);
    int cycleRecordCount = 0;
    int maxObserved = math.max(
      math.max(_serverTelemetryEcgAttemptsUsed, fallbackCount),
      _readPersistedCycleEcgAttempts(vault),
    );

    for (final rec in vault.ecgRecords) {
      final String? recCycle = rec['cycle_id']?.toString().trim();
      final bool matchesCycle = activeCycle == null ||
          recCycle == null ||
          recCycle.isEmpty ||
          recCycle == activeCycle;
      if (!matchesCycle) continue;
      cycleRecordCount++;
      final int ver =
          (rec['version'] as num?)?.toInt() ??
              (rec['intake_version'] as num?)?.toInt() ??
              0;
      if (ver > maxObserved) {
        maxObserved = ver;
      }
    }

    final Map<String, dynamic>? latestRec = vault.latestEcgRecord;
    if (latestRec != null) {
      final String? latestCycle = latestRec['cycle_id']?.toString().trim();
      final bool matchesCycle = activeCycle == null ||
          latestCycle == null ||
          latestCycle.isEmpty ||
          latestCycle == activeCycle;
      if (matchesCycle) {
        final int latestVer =
            (latestRec['intake_version'] as num?)?.toInt() ?? 0;
        if (latestVer > maxObserved) {
          maxObserved = latestVer;
        }
      }
    }

    final EcgVisionIntakeClientResponse? latestResp = _latestEcgResponse;
    if (latestResp != null) {
      final String respCycle = latestResp.cycleId.trim();
      final bool matchesCycle = activeCycle == null ||
          respCycle.isEmpty ||
          respCycle == activeCycle;
      if (matchesCycle) {
        final int respCount = latestResp.telemetryEcgAttemptsUsed ??
            latestResp.intakeVersion;
        if (respCount > maxObserved) {
          maxObserved = respCount;
        }
      }
    }

    return math.max(cycleRecordCount, maxObserved);
  }

  bool _isTelemetryEcgLimitReachedForVault(VaultService vault) {
    return _serverEcgLimitReached ||
        _computeEffectiveEcgAttemptsUsed(vault) >=
            _serverTelemetryEcgAttemptsMax;
  }

  int _remainingTelemetryEcgAttemptsForVault(VaultService vault) {
    final int used = _computeEffectiveEcgAttemptsUsed(vault);
    return math.max(0, _serverTelemetryEcgAttemptsMax - used);
  }

  bool _hasAcceptedEcgHashInVault(VaultService vault, String sha256Hex) {
    final String target = sha256Hex.trim().toLowerCase();
    if (target.isEmpty) return false;
    final String? activeCycle = _activeEcgCycleId(vault);

    for (final rec in vault.ecgRecords) {
      final String? recCycle = rec['cycle_id']?.toString().trim();
      final bool matchesCycle = activeCycle == null ||
          recCycle == null ||
          recCycle.isEmpty ||
          recCycle == activeCycle;
      if (!matchesCycle) continue;
      final String? hash = rec['image_hash']?.toString().trim().toLowerCase();
      if (hash != null && hash == target) {
        return true;
      }
    }

    final Map<String, dynamic>? latestRec = vault.latestEcgRecord;
    if (latestRec != null) {
      final String? latestCycle = latestRec['cycle_id']?.toString().trim();
      final bool matchesCycle = activeCycle == null ||
          latestCycle == null ||
          latestCycle.isEmpty ||
          latestCycle == activeCycle;
      if (matchesCycle) {
        final String? hash =
            latestRec['image_hash']?.toString().trim().toLowerCase();
        if (hash != null && hash == target) {
          return true;
        }
      }
    }

    final EcgVisionIntakeClientResponse? latestResp = _latestEcgResponse;
    if (latestResp != null) {
      final String respCycle = latestResp.cycleId.trim();
      final bool matchesCycle = activeCycle == null ||
          respCycle.isEmpty ||
          respCycle == activeCycle;
      final String? hash = latestResp.imageHash?.trim().toLowerCase();
      if (matchesCycle && hash != null && hash == target) {
        return true;
      }
    }

    return false;
  }

  Future<void> _hydrateServerTelemetryEcgQuotaIfAny() async {
    if (!mounted) return;
    final apiClient = _tryReadApiClient();
    if (apiClient == null) return;
    final VaultService vault;
    try {
      vault = Provider.of<VaultService>(context, listen: false);
    } catch (_) {
      return;
    }
    if (vault.getPendingEcgOperationForCycle(vault.consiliumCycleId) != null) {
      return;
    }

    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    final String? expectedCycleId = _activeEcgCycleId(vault);

    try {
      final cascadeStatus = await apiClient.getCascadeStatus();
      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        return;
      }
      final String statusPid = cascadeStatus.patientId.trim();
      if (capturedPatientId != null &&
          statusPid.isNotEmpty &&
          statusPid != capturedPatientId) {
        return;
      }
      final String? serverCycleId = cascadeStatus.activeCycleId?.trim();
      if (expectedCycleId != null &&
          serverCycleId != null &&
          serverCycleId.isNotEmpty &&
          serverCycleId != expectedCycleId) {
        return;
      }

      final bool hasExplicitQuota =
          cascadeStatus.telemetryEcgAttemptsUsed != null;
      final int serverMax = (cascadeStatus.telemetryEcgAttemptsMax != null &&
              cascadeStatus.telemetryEcgAttemptsMax! > 0)
          ? cascadeStatus.telemetryEcgAttemptsMax!
          : _serverTelemetryEcgAttemptsMax;
      final int? serverUsed = cascadeStatus.telemetryEcgAttemptsUsed ??
          (cascadeStatus.hasPreparatoryEcg
              ? (cascadeStatus.preparatoryEcgVersion ?? 1)
              : null);

      if (serverUsed != null) {
        final bool serverLimitReached = serverUsed >= serverMax;
        _persistCycleEcgAttemptsInVault(
          vault,
          attemptsUsed: serverUsed,
          attemptsMax: serverMax,
        );
        if (mounted) {
          setState(() {
            _serverTelemetryEcgAttemptsMax = serverMax;
            _serverTelemetryEcgAttemptsUsed =
                hasExplicitQuota ? serverUsed : math.max(_serverTelemetryEcgAttemptsUsed, serverUsed);
            if (hasExplicitQuota) {
              _hasAuthoritativeServerEcgQuota = true;
            }
            _serverEcgLimitReached = serverLimitReached;
            if (serverLimitReached) {
              _ecgLimitNotice = _buildLimitReachedNotice(
                hasAcceptedEcg:
                    cascadeStatus.hasPreparatoryEcg || _isEcgUploaded,
              );
            }
          });
        }
      }

      if (!cascadeStatus.hasPreparatoryEcg) {
        return;
      }

      if (!_isEcgUploaded && _latestEcgResponse == null && !_isEcgAnalyzing) {
        final latest = await apiClient.getLatestEcg();
        if (!mounted) return;
        if (vault.activePatientId != capturedPatientId ||
            vault.sessionEpoch != capturedEpoch) {
          return;
        }
        if (latest.createdAtUtc.trim().isEmpty) {
          return;
        }
        if (capturedPatientId != null &&
            latest.patientId != null &&
            latest.patientId!.trim().isNotEmpty &&
            latest.patientId!.trim() != capturedPatientId) {
          return;
        }
        if (expectedCycleId != null &&
            latest.cycleId.trim().isNotEmpty &&
            latest.cycleId.trim() != expectedCycleId) {
          return;
        }
        await vault.recordEcgIntake(
          response: latest,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
        if (!mounted) return;
        if (vault.activePatientId != capturedPatientId ||
            vault.sessionEpoch != capturedEpoch) {
          return;
        }
        final bool isPoorOrUnreadable =
            latest.isUnreadable || latest.isPoorQuality;
        final int effectiveMax = (latest.telemetryEcgAttemptsMax != null &&
                latest.telemetryEcgAttemptsMax! > 0)
            ? latest.telemetryEcgAttemptsMax!
            : serverMax;
        final int effectiveUsed = _computeEffectiveEcgAttemptsUsed(
          vault,
          fallbackCount: latest.telemetryEcgAttemptsUsed ??
              math.max(serverUsed ?? 0, latest.intakeVersion),
        );
        final bool limitReached = effectiveUsed >= effectiveMax;
        _persistCycleEcgAttemptsInVault(
          vault,
          attemptsUsed: effectiveUsed,
          attemptsMax: effectiveMax,
        );
        setState(() {
          _isEcgUploaded = true;
          _isEcgInvalidOrRejected = isPoorOrUnreadable;
          _latestEcgResponse = latest;
          _serverTelemetryEcgAttemptsMax = effectiveMax;
          _serverTelemetryEcgAttemptsUsed =
              math.max(_serverTelemetryEcgAttemptsUsed, effectiveUsed);
          if (latest.telemetryEcgAttemptsUsed != null) {
            _hasAuthoritativeServerEcgQuota = true;
          }
          _serverEcgLimitReached = _serverEcgLimitReached || limitReached;
          if (limitReached) {
            _ecgLimitNotice = _buildLimitReachedNotice(hasAcceptedEcg: true);
          }
          _ecgStatusText = isPoorOrUnreadable
              ? "ECG recorded (${latest.qualityDisplay}) ⚠️"
              : "ECG recorded on server (v${latest.intakeVersion}) ✓";
        });
      }
    } catch (_) {
      // Soft read-only hydration; local Vault + Backend intake remain authoritative.
    }
  }

  void _restorePendingEcgStateIfAny() {
    try {
      final vault = Provider.of<VaultService>(context, listen: false);
      final pending =
          vault.getPendingEcgOperationForCycle(vault.consiliumCycleId);
      if (pending != null && !_isEcgUploaded && !_isEcgAnalyzing) {
        final bool isMismatch = pending.status == 'mismatch_blocked';
        final bool isInFlight = pending.status == 'in_flight';
        setState(() {
          _pendingEcgOp = pending;
          _isEcgStatusUncertain = !isMismatch;
          _serverEcgInProgress = isInFlight;
          _isEcgMismatchBlocked = isMismatch;
          _isEcgInvalidOrRejected = isMismatch;
          _isRetryable = false;
          _ecgStatusText = isMismatch
              ? "ECG key conflict — select file again"
              : (isInFlight
                  ? "ECG analysis in progress on server..."
                  : "ECG status unconfirmed — check server");
          _errorMessage = isMismatch
              ? (pending.lastError ??
                  'Previous ECG operation had an Idempotency-Key payload mismatch. Select an ECG image to start a new upload.')
              : 'Previous ECG upload ("${pending.filename}") did not receive server confirmation before interruption. Tap "Check Server Status" to verify without re-uploading.';
        });
      }
    } catch (_) {}
  }

  @override
  void dispose() {
    _bpErrorFlashTimer?.cancel();
    _pulseSpo2ErrorFlashTimer?.cancel();
    _watchSyncedFlashTimer?.cancel();
    _ecgInvalidFlashTimer?.cancel();
    _ecgAnalyzingCyanHighlightTimer?.cancel();
    _observedVault?.removeListener(_onVaultStateChanged);
    _systolicController.removeListener(_onBpInputChanged);
    _diastolicController.removeListener(_onBpInputChanged);
    _pulseController.removeListener(_onPulseTextChanged);
    _spo2Controller.removeListener(_onSpo2TextChanged);
    _sysFocusNode.removeListener(_onFocusChanged);
    _diaFocusNode.removeListener(_onFocusChanged);
    _pulseFocusNode.removeListener(_onFocusChanged);
    _spo2FocusNode.removeListener(_onFocusChanged);
    _systolicController.dispose();
    _diastolicController.dispose();
    _pulseController.dispose();
    _spo2Controller.dispose();
    _sysFocusNode.dispose();
    _diaFocusNode.dispose();
    _pulseFocusNode.dispose();
    _spo2FocusNode.dispose();
    _bpShakeController.dispose();
    _pulseSpo2ShakeController.dispose();
    _ecgShakeController.dispose();
    _ecgPulseController.dispose();
    _ctaScaleController.dispose();
    super.dispose();
  }

  void _startEcgPulse() {
    if (!_ecgPulseController.isAnimating) {
      _ecgPulseController.repeat(reverse: true);
    }
  }

  void _stopEcgPulse() {
    if (_ecgPulseController.isAnimating) {
      _ecgPulseController.stop();
      _ecgPulseController.value = 0.0;
    }
  }

  void _triggerEcgInvalidFeedback() {
    _stopEcgPulse();
    _ecgInvalidFlashTimer?.cancel();
    setState(() {
      _isEcgInvalidOrRejected = true;
      _isEcgInvalidFlashActive = true;
    });
    _ecgShakeController.forward(from: 0.0);
    _ecgInvalidFlashTimer = Timer(const Duration(milliseconds: 600), () {
      if (!mounted) return;
      setState(() {
        _isEcgInvalidFlashActive = false;
      });
    });
  }

  void _triggerWatchSyncedFlash() {
    _watchSyncedFlashTimer?.cancel();
    setState(() {
      _isWatchSyncedFlashActive = true;
    });
    _watchSyncedFlashTimer = Timer(const Duration(milliseconds: 500), () {
      if (!mounted) return;
      setState(() {
        _isWatchSyncedFlashActive = false;
      });
    });
  }

  void _triggerBpErrorFeedback() {
    _bpErrorFlashTimer?.cancel();
    setState(() {
      _missingFieldsHighlighted = true;
      _bpErrorHighlighted = true;
      _isBpErrorFlashActive = true;
    });
    _bpShakeController.forward(from: 0.0);
    _bpErrorFlashTimer = Timer(const Duration(milliseconds: 600), () {
      if (!mounted) return;
      setState(() {
        _isBpErrorFlashActive = false;
      });
    });
  }

  void _triggerPulseSpo2ErrorFeedback() {
    _pulseSpo2ErrorFlashTimer?.cancel();
    setState(() {
      _missingFieldsHighlighted = true;
      _pulseSpo2ErrorHighlighted = true;
      _isPulseSpo2ErrorFlashActive = true;
    });
    _pulseSpo2ShakeController.forward(from: 0.0);
    _pulseSpo2ErrorFlashTimer = Timer(const Duration(milliseconds: 600), () {
      if (!mounted) return;
      setState(() {
        _isPulseSpo2ErrorFlashActive = false;
      });
    });
  }

  void _triggerEcgAnalyzingCyanHighlight() {
    _ecgAnalyzingCyanHighlightTimer?.cancel();
    setState(() {
      _isEcgAnalyzingCyanHighlightActive = true;
    });
    final ctx = _ecgCardScrollKey.currentContext;
    if (ctx != null) {
      Scrollable.ensureVisible(
        ctx,
        duration: const Duration(milliseconds: 220),
        curve: Curves.easeOutCubic,
      );
    }
    _ecgAnalyzingCyanHighlightTimer =
        Timer(const Duration(milliseconds: 550), () {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzingCyanHighlightActive = false;
      });
    });
  }

  BaselineEcgStatus get currentEcgStatus {
    if (_isEcgAnalyzing) {
      return BaselineEcgStatus.analyzing;
    }
    if (_isEcgUploaded &&
        _latestEcgResponse != null &&
        !_isLocalPersistenceFailed &&
        !_isEcgStatusUncertain &&
        !_isEcgMismatchBlocked &&
        !_latestEcgResponse!.isUnreadable &&
        !_latestEcgResponse!.isPoorQuality) {
      return BaselineEcgStatus.verified;
    }
    if (_isEcgInvalidOrRejected ||
        _isLocalPersistenceFailed ||
        _isEcgMismatchBlocked ||
        (_latestEcgResponse != null &&
            (_latestEcgResponse!.isUnreadable ||
                _latestEcgResponse!.isPoorQuality))) {
      return BaselineEcgStatus.invalid;
    }
    return BaselineEcgStatus.empty;
  }

  AuthSessionManager? _tryReadAuthManager() {
    try {
      return Provider.of<AuthSessionManager>(context, listen: false);
    } catch (_) {
      return null;
    }
  }

  HealthDataProvider? _tryReadHealthDataProvider() {
    if (widget.healthDataProvider != null) return widget.healthDataProvider;
    try {
      return Provider.of<HealthDataProvider>(context, listen: false);
    } catch (_) {
      return null;
    }
  }

  VitalsSyncQueue? _tryReadSyncQueue() {
    if (widget.syncQueue != null) return widget.syncQueue;
    try {
      return Provider.of<VitalsSyncQueue>(context, listen: false);
    } catch (_) {
      return null;
    }
  }

  WatchVitalsProvider _resolveWatchVitalsProvider() {
    WatchVitalsProvider? candidate = widget.watchVitalsProvider;
    if (candidate == null) {
      try {
        candidate = Provider.of<WatchVitalsProvider>(context, listen: false);
      } catch (_) {
        candidate = null;
      }
    }
    if (candidate == null) {
      return const UnconnectedWatchVitalsProvider();
    }
    // Production safety guard: never allow simulated mock provider in release mode
    if (kReleaseMode &&
        (candidate is MockWatchVitalsProvider || candidate.isSimulated)) {
      return const UnconnectedWatchVitalsProvider();
    }
    return candidate;
  }

  AegisApiClient? _tryReadApiClient() {
    if (widget.apiClient != null) return widget.apiClient;
    try {
      return Provider.of<AegisApiClient>(context, listen: false);
    } catch (_) {
      return null;
    }
  }

  Future<String?> _resolveBaselineCycleId({
    required VaultService vault,
    required VitalsSyncQueue? syncQueue,
  }) async {
    final String? direct = syncQueue?.activeCycleId?.trim().isNotEmpty == true
        ? syncQueue!.activeCycleId!.trim()
        : (vault.activeOnboardingCycleId?.trim().isNotEmpty == true
            ? vault.activeOnboardingCycleId!.trim()
            : (vault.consiliumCycleId?.trim().isNotEmpty == true
                ? vault.consiliumCycleId!.trim()
                : null));
    if (direct != null) return direct;
    if (syncQueue != null) {
      try {
        await syncQueue.resolveActiveCycle();
        final resolved = syncQueue.activeCycleId?.trim();
        if (resolved != null && resolved.isNotEmpty) return resolved;
      } catch (_) {}
    }
    return null;
  }

  Future<void> _hydrateAuthoritativeClinicalBaselineIfAny() async {
    if (!mounted) return;
    final apiClient = _tryReadApiClient();
    if (apiClient == null) return;
    final vault = Provider.of<VaultService>(context, listen: false);
    final syncQueue = _tryReadSyncQueue();
    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    final String? cycleId = await _resolveBaselineCycleId(
      vault: vault,
      syncQueue: syncQueue,
    );
    if (!mounted || cycleId == null || cycleId.isEmpty) return;

    try {
      final resp = await apiClient.getClinicalBaseline(cycleId: cycleId);
      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        return;
      }
      if (resp.isReady && resp.medianHrBpm != null) {
        final bool shouldFillField = _pulseController.text.trim().isEmpty ||
            _pulseController.text.trim() == resp.medianHrBpm.toString();
        if (shouldFillField) {
          _isApplyingWatchAutoFill = true;
          try {
            _authoritativePulseBaseline = resp;
            _autoFilledPulseMedian =
                resp.isWatch24hOrigin ? resp.medianHrBpm : null;
            if (_pulseController.text.trim().isEmpty) {
              _pulseController.text = resp.medianHrBpm.toString();
            }
          } finally {
            _isApplyingWatchAutoFill = false;
          }
          setState(() {});
          _checkAndTriggerActiveCtaFeedback();
        }
      }
    } catch (_) {
      // Best-effort hydration; never blocks manual entry or navigation.
    }
  }

  bool get isPulseCurrentlyAutoFilled {
    final int? parsed = int.tryParse(_pulseController.text.trim());
    return parsed != null &&
        _autoFilledPulseMedian != null &&
        _authoritativePulseBaseline != null &&
        _authoritativePulseBaseline!.isReady &&
        _authoritativePulseBaseline!.isWatch24hOrigin &&
        parsed == _autoFilledPulseMedian;
  }

  bool get isSpo2CurrentlyAutoFilled {
    final int? parsed = int.tryParse(_spo2Controller.text.trim());
    return parsed != null &&
        _autoFilledSpo2Median != null &&
        _autoFilledSpo2Result != null &&
        parsed == _autoFilledSpo2Median;
  }

  /// One-shot Baseline Vitals Sync from WatchVitalsProvider (HR-01).
  ///
  /// - Reads raw 24-hour smartwatch HR samples (plus optional Samsung Health average HR
  ///   when available via existing Health Connect integration) and submits them to Backend
  ///   `POST /api/v1/vitals/clinical-baseline`, which is the SINGLE authoritative source
  ///   of truth for the clinical median HR baseline.
  /// - Eliminates independent client-side HR median calculation as baseline source.
  /// - Preserves existing SpO2 auto-fill and manual editing flows intact.
  Future<void> autoFillFromWatch() async {
    if (_isAutoFillingWatch || _isEcgAnalyzing || _isSaving) return;

    final vault = Provider.of<VaultService>(context, listen: false);
    final authMgr =
        widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);
    final provider = _resolveWatchVitalsProvider();
    final apiClient = _tryReadApiClient();
    final syncQueue = _tryReadSyncQueue();

    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    final String? capturedCycleId = vault.consiliumCycleId;
    final String? capturedAuthPatientId =
        authMgr?.confirmedAttributionPatientId;

    _pulseSpo2ErrorFlashTimer?.cancel();
    setState(() {
      _isAutoFillingWatch = true;
      _pulseSpo2ErrorHighlighted = false;
      _isPulseSpo2ErrorFlashActive = false;
      _watchStatusMessage = null;
      _watchStatusIsError = false;
    });

    try {
      final DateTime refUtc = (widget.watchReferenceTime ?? DateTime.now()).toUtc();
      final DateTime windowStartUtc =
          refUtc.subtract(SmartWatchImportScreen.clinicalBaselineHrWindow);

      final readResult = await provider.readBaselineVitals(
        window: SmartWatchImportScreen.clinicalBaselineHrWindow,
        now: refUtc,
      );

      if (!mounted) return;

      // Patient session & medical cycle fencing check
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch ||
          vault.consiliumCycleId != capturedCycleId ||
          (authMgr != null &&
              authMgr.confirmedAttributionPatientId != capturedAuthPatientId)) {
        setState(() {
          _isAutoFillingWatch = false;
          _watchStatusIsError = true;
          _watchStatusMessage =
              'Patient session changed during watch read. Auto-fill discarded.';
        });
        return;
      }

      if (!readResult.isAvailable) {
        setState(() {
          _isAutoFillingWatch = false;
          _watchStatusIsError =
              readResult.status == WatchVitalsReadStatus.error;
          _watchStatusMessage = readResult.message ??
              'Smartwatch not connected. Manual entry remains available.';
        });
        return;
      }

      // 1. HR-01: Submit raw 24-hour HR samples to Backend for authoritative median calculation
      ClinicalBaselineResponseDto? serverHrBaseline;
      String? serverHrWarning;
      if (readResult.pulseSamples.isNotEmpty) {
        final String? cycleId = await _resolveBaselineCycleId(
          vault: vault,
          syncQueue: syncQueue,
        );
        if (!mounted) return;
        if (apiClient == null || cycleId == null || cycleId.isEmpty) {
          serverHrWarning =
              'Server baseline service unavailable — enter Pulse manually.';
        } else {
          final List<ClinicalBaselineHrSampleDto> rawHrDtos =
              <ClinicalBaselineHrSampleDto>[];
          for (final sample in readResult.pulseSamples) {
            if (kReleaseMode &&
                (sample.isSimulated ||
                    sample.source == HealthDataSource.simulated)) {
              continue;
            }
            rawHrDtos.add(
              ClinicalBaselineHrSampleDto(
                bpm: sample.value,
                measuredAt: sample.timestamp.toUtc(),
                sampleId: sample.sampleId,
                dataOrigin: sample.metadata['data_origin']?.toString(),
                recordingMethod:
                    sample.metadata['recording_method']?.toString(),
                sourceDevice: sample.sourceDevice,
                isReliableQuality: sample.isReliableQuality,
                isSimulated: sample.isSimulated ||
                    sample.source == HealthDataSource.simulated,
              ),
            );
          }

          serverHrBaseline = await apiClient.submitClinicalBaseline(
            ClinicalBaselineCreateRequestDto(
              cycleId: cycleId,
              mode: 'watch_24h_history',
              samples: rawHrDtos,
              windowStartUtc: windowStartUtc,
              windowEndUtc: refUtc,
              samsungAverageHrBpm: readResult.samsungAverageHrBpm,
              samsungAverageSource: readResult.samsungAverageSource,
            ),
          );

          if (!mounted) return;
          if (vault.activePatientId != capturedPatientId ||
              vault.sessionEpoch != capturedEpoch ||
              vault.consiliumCycleId != capturedCycleId ||
              (authMgr != null &&
                  authMgr.confirmedAttributionPatientId !=
                      capturedAuthPatientId)) {
            setState(() {
              _isAutoFillingWatch = false;
              _watchStatusIsError = true;
              _watchStatusMessage =
                  'Patient session changed during baseline calculation. Auto-fill discarded.';
            });
            return;
          }
        }
      }

      // 2. SpO2: preserve existing auto-fill mechanism unchanged
      final BaselineMetricMedianResult spo2Result =
          BaselineVitalsMedianCalculator.calculateSpo2Median(
        readResult.spo2Samples,
        referenceTime: refUtc,
        window: SmartWatchImportScreen.clinicalBaselineHrWindow,
      );

      final bool hasServerPulse =
          serverHrBaseline != null && serverHrBaseline.isReady;
      final bool hasSpo2 = spo2Result.hasValidMedian;

      if (!hasServerPulse && !hasSpo2) {
        setState(() {
          _isAutoFillingWatch = false;
          _watchStatusIsError = serverHrWarning != null;
          _watchStatusMessage = serverHrWarning ??
              'No admissible watch measurements in 24h window. Manual entry remains available.';
        });
        return;
      }

      _isApplyingWatchAutoFill = true;
      try {
        if (hasServerPulse) {
          _authoritativePulseBaseline = serverHrBaseline;
          _autoFilledPulseMedian = serverHrBaseline.medianHrBpm;
          _pulseController.text = serverHrBaseline.medianHrBpm.toString();
        }
        if (hasSpo2) {
          _autoFilledSpo2Median = spo2Result.medianValue;
          _autoFilledSpo2Result = spo2Result;
          _spo2Controller.text = spo2Result.medianValue.toString();
        }
      } finally {
        _isApplyingWatchAutoFill = false;
      }

      _persistDraftVitalsInVault();

      final List<String> appliedParts = <String>[];
      if (hasServerPulse) {
        appliedParts.add(
          'Pulse ${serverHrBaseline.medianHrBpm} bpm (${serverHrBaseline.validMeasurementCount} samples)',
        );
      }
      if (hasSpo2) {
        appliedParts.add(
          'SpO2 ${spo2Result.medianValue}% (${spo2Result.admissibleSamples.length} samples)',
        );
      }
      final String missingHint = !hasServerPulse
          ? (serverHrWarning != null
              ? ' $serverHrWarning'
              : ' Pulse unavailable — enter manually.')
          : (!hasSpo2 ? ' SpO2 unavailable — enter manually.' : '');

      setState(() {
        _isAutoFillingWatch = false;
        _watchStatusIsError = false;
        if (_isCurrentlyNumericallyReady) {
          _missingFieldsHighlighted = false;
        }
        _watchStatusMessage =
            'Watch median applied: ${appliedParts.join(', ')}.$missingHint';
      });
      _triggerWatchSyncedFlash();
      _checkAndTriggerActiveCtaFeedback();
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isAutoFillingWatch = false;
        _watchStatusIsError = true;
        _watchStatusMessage =
            'Smartwatch baseline sync failed: $e. Manual entry remains available.';
      });
    }
  }

  /// Main C4-E.1 interactive CTA handler implementing the Section 7 & 8 matrix:
  /// - Missing / invalid 4 numeric vitals -> highlight & shake first problematic card, haptic medium, no navigation.
  /// - Valid 4 numeric vitals + ECG Analyzing -> highlight ECG card in cyan, no red error, no navigation.
  /// - Valid 4 numeric vitals + ECG Verified (PATH A) -> save vitals and proceed directly without modal.
  /// - Valid 4 numeric vitals + ECG Empty or Invalid (PATH B) -> show `Continue without ECG?` modal.
  Future<void> _handleMainCtaPressed() async {
    if (_isSaving || _isAutoFillingWatch || _isOptionalEcgModalOpen) return;

    final int? rawSys = int.tryParse(_systolicController.text.trim());
    final int? rawDia = int.tryParse(_diastolicController.text.trim());
    final int? rawPulse = int.tryParse(_pulseController.text.trim());
    final int? rawSpo2 = int.tryParse(_spo2Controller.text.trim());

    final bool bpValid =
        SmartWatchImportScreen.isValidBloodPressure(rawSys, rawDia);
    final bool pulseValid = SmartWatchImportScreen.isValidPulse(rawPulse);
    final bool spo2Valid = SmartWatchImportScreen.isValidSpo2(rawSpo2);
    final bool allVitalsComplete = bpValid && pulseValid && spo2Valid;

    // 1. Numeric values missing or invalid -> find first problematic card top-to-bottom
    if (!allVitalsComplete) {
      HapticFeedback.mediumImpact();
      if (!bpValid) {
        _triggerBpErrorFeedback();
        if (!pulseValid || !spo2Valid) {
          setState(() {
            _pulseSpo2ErrorHighlighted = true;
          });
        }
        final ctx = _bpCardScrollKey.currentContext;
        if (ctx != null) {
          Scrollable.ensureVisible(
            ctx,
            duration: const Duration(milliseconds: 240),
            curve: Curves.easeOutCubic,
          );
        }
      } else {
        _triggerPulseSpo2ErrorFeedback();
        final ctx = _pulseSpo2CardScrollKey.currentContext;
        if (ctx != null) {
          Scrollable.ensureVisible(
            ctx,
            duration: const Duration(milliseconds: 240),
            curve: Curves.easeOutCubic,
          );
        }
      }
      return;
    }

    // 2. All 4 numeric values valid, but ECG is currently analyzing -> soft cyan highlight, no red error
    if (_isEcgAnalyzing) {
      _triggerEcgAnalyzingCyanHighlight();
      return;
    }

    // 3. PATH A: ECG is Verified on server -> direct save & transition without modal
    if (currentEcgStatus == BaselineEcgStatus.verified) {
      await saveMarkersAndProceed(confirmedWithoutEcg: false);
      return;
    }

    // 4. PATH B: ECG is Empty or Invalid/Rejected -> open `Continue without ECG?` confirmation modal
    await _showContinueWithoutEcgModal();
  }

  Future<void> _showContinueWithoutEcgModal() async {
    if (_isOptionalEcgModalOpen || _isSaving || !mounted) return;

    setState(() {
      _isOptionalEcgModalOpen = true;
    });

    bool isYesSubmitted = false;
    bool? confirmed;
    try {
      confirmed = await showGeneralDialog<bool>(
        context: context,
        barrierDismissible: true,
        barrierLabel: 'Continue without ECG?',
        barrierColor: Colors.black.withValues(alpha: 0.65),
        transitionDuration: const Duration(milliseconds: 180),
        pageBuilder: (modalContext, animation, secondaryAnimation) {
          return BackdropFilter(
            filter: ImageFilter.blur(sigmaX: 5, sigmaY: 5),
            child: Center(
              child: Material(
                color: Colors.transparent,
                child: Container(
                  key: const Key('continue_without_ecg_modal'),
                  width: 356,
                  margin: const EdgeInsets.symmetric(horizontal: 20),
                  clipBehavior: Clip.antiAlias,
                  decoration: BoxDecoration(
                    color: BaselineVitalsDesignTokens.surfaceCard,
                    borderRadius: BorderRadius.circular(16),
                    border: Border.all(
                      color: BaselineVitalsDesignTokens.borderAccent,
                      width: 1,
                    ),
                    boxShadow: [
                      BoxShadow(
                        color: BaselineVitalsDesignTokens.accentCyan
                            .withValues(alpha: 0.16),
                        blurRadius: 24,
                        spreadRadius: 1,
                      ),
                    ],
                  ),
                  child: IntrinsicHeight(
                    child: Row(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        // Left inner vertical glowing cyan bar (3.5 px)
                        Container(
                          key: const Key('ecg_optional_modal_accent_bar'),
                          width: 3.5,
                          decoration: BoxDecoration(
                            color: BaselineVitalsDesignTokens.accentCyan,
                            boxShadow: [
                              BoxShadow(
                                color: BaselineVitalsDesignTokens.accentCyan
                                    .withValues(alpha: 0.55),
                                blurRadius: 10,
                                spreadRadius: 1,
                              ),
                            ],
                          ),
                        ),
                        Expanded(
                          child: Padding(
                            padding: const EdgeInsets.fromLTRB(20, 20, 20, 20),
                            child: Column(
                              mainAxisSize: MainAxisSize.min,
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                const Text(
                                  'AEGIS // ECG OPTIONAL',
                                  key: Key('ecg_optional_modal_header'),
                                  style: TextStyle(
                                    fontFamily: 'Courier',
                                    color:
                                        BaselineVitalsDesignTokens.accentCyan,
                                    fontSize: 11,
                                    fontWeight: FontWeight.w600,
                                    letterSpacing: 1.2,
                                  ),
                                ),
                                const SizedBox(height: 10),
                                const Text(
                                  'Continue without ECG?',
                                  key: Key('ecg_optional_modal_title'),
                                  style: TextStyle(
                                    color:
                                        BaselineVitalsDesignTokens.textPrimary,
                                    fontSize: 20,
                                    fontWeight: FontWeight.w600,
                                    height: 1.2,
                                  ),
                                ),
                                const SizedBox(height: 8),
                                const Text(
                                  'Uploading an ECG is optional. Are you sure you want to proceed without it?',
                                  key: Key('ecg_optional_modal_description'),
                                  style: TextStyle(
                                    color: BaselineVitalsDesignTokens
                                        .textSecondary,
                                    fontSize: 14,
                                    height: 1.4,
                                  ),
                                ),
                                const SizedBox(height: 22),
                                Row(
                                  children: [
                                    // NO button
                                    Expanded(
                                      child: SizedBox(
                                        height: 46,
                                        child: OutlinedButton(
                                          key: const Key(
                                              'ecg_optional_modal_no_button'),
                                          style: OutlinedButton.styleFrom(
                                            backgroundColor:
                                                BaselineVitalsDesignTokens
                                                    .surfaceInput,
                                            foregroundColor:
                                                BaselineVitalsDesignTokens
                                                    .textSecondary,
                                            side: const BorderSide(
                                              color: BaselineVitalsDesignTokens
                                                  .borderModalNo,
                                              width: 1,
                                            ),
                                            shape: RoundedRectangleBorder(
                                              borderRadius:
                                                  BorderRadius.circular(23),
                                            ),
                                          ),
                                          onPressed: () {
                                            if (modalContext.mounted) {
                                              Navigator.of(modalContext)
                                                  .pop(false);
                                            }
                                          },
                                          child: const Text(
                                            'NO',
                                            style: TextStyle(
                                              color: BaselineVitalsDesignTokens
                                                  .textSecondary,
                                              fontSize: 13.5,
                                              fontWeight: FontWeight.w600,
                                              letterSpacing: 0.9,
                                            ),
                                          ),
                                        ),
                                      ),
                                    ),
                                    const SizedBox(width: 12),
                                    // YES button
                                    Expanded(
                                      child: Container(
                                        height: 46,
                                        decoration: BoxDecoration(
                                          borderRadius:
                                              BorderRadius.circular(23),
                                          boxShadow: [
                                            BoxShadow(
                                              color: BaselineVitalsDesignTokens
                                                  .accentCyan
                                                  .withValues(alpha: 0.35),
                                              blurRadius: 14,
                                              spreadRadius: 0.5,
                                            ),
                                          ],
                                        ),
                                        child: ElevatedButton(
                                          key: const Key(
                                              'ecg_optional_modal_yes_button'),
                                          style: ElevatedButton.styleFrom(
                                            backgroundColor:
                                                BaselineVitalsDesignTokens
                                                    .accentCyan,
                                            foregroundColor:
                                                BaselineVitalsDesignTokens
                                                    .bgPrimary,
                                            elevation: 0,
                                            shape: RoundedRectangleBorder(
                                              borderRadius:
                                                  BorderRadius.circular(23),
                                            ),
                                          ),
                                          onPressed: () {
                                            if (isYesSubmitted) return;
                                            isYesSubmitted = true;
                                            if (modalContext.mounted) {
                                              Navigator.of(modalContext)
                                                  .pop(true);
                                            }
                                          },
                                          child: const Text(
                                            'YES',
                                            style: TextStyle(
                                              color: BaselineVitalsDesignTokens
                                                  .bgPrimary,
                                              fontSize: 13.5,
                                              fontWeight: FontWeight.w700,
                                              letterSpacing: 0.9,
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
                        ),
                      ],
                    ),
                  ),
                ),
              ),
            ),
          );
        },
        transitionBuilder: (context, animation, secondaryAnimation, child) {
          final curved = CurvedAnimation(
            parent: animation,
            curve: Curves.easeOutCubic,
          );
          return FadeTransition(
            opacity: curved,
            child: ScaleTransition(
              scale: Tween<double>(begin: 0.96, end: 1.0).animate(curved),
              child: child,
            ),
          );
        },
      );
    } finally {
      if (mounted) {
        setState(() {
          _isOptionalEcgModalOpen = false;
        });
      }
    }

    if (confirmed == true && mounted) {
      await saveMarkersAndProceed(confirmedWithoutEcg: true);
    }
  }

  /// Persists validated Baseline Vitals to [VaultService] and [VitalsSyncQueue],
  /// marks onboarding telemetry completed for the active cycle, and transitions to `Data & Consilium`.
  /// When [confirmedWithoutEcg] is true (or when ECG is not `verified`), strictly makes
  /// ZERO ECG API calls and ZERO Gemini Vision calls, recording ECG as absent/unverified.
  Future<void> saveMarkersAndProceed({
    bool confirmedWithoutEcg = false,
  }) async {
    if (_isEcgAnalyzing || _isSaving || _isAutoFillingWatch) return;

    final vault = Provider.of<VaultService>(context, listen: false);
    final authMgr =
        widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);

    // 1. Capture patient and session epoch before any async boundary
    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    final String? capturedCycleId = vault.consiliumCycleId;
    final String? capturedAuthPatientId =
        authMgr?.confirmedAttributionPatientId;

    // 2. Parse and validate inputs against technical bounds
    final int? rawSys = int.tryParse(_systolicController.text.trim());
    final int? rawDia = int.tryParse(_diastolicController.text.trim());
    final int? rawPulse = int.tryParse(_pulseController.text.trim());
    final int? rawSpo2 = int.tryParse(_spo2Controller.text.trim());

    final bool bpValid =
        SmartWatchImportScreen.isValidBloodPressure(rawSys, rawDia);
    final int? validSys = bpValid ? rawSys : null;
    final int? validDia = bpValid ? rawDia : null;
    final int? validPulse =
        SmartWatchImportScreen.isValidPulse(rawPulse) ? rawPulse : null;
    final int? validSpo2 =
        SmartWatchImportScreen.isValidSpo2(rawSpo2) ? rawSpo2 : null;

    final bool allVitalsComplete =
        bpValid && validPulse != null && validSpo2 != null;
    final bool hasValidVitals =
        bpValid || validPulse != null || validSpo2 != null;

    setState(() {
      _missingFieldsHighlighted = !allVitalsComplete;
      if (bpValid) {
        _bpErrorHighlighted = false;
        _isBpErrorFlashActive = false;
      }
      if (validPulse != null && validSpo2 != null) {
        _pulseSpo2ErrorHighlighted = false;
        _isPulseSpo2ErrorFlashActive = false;
      }
    });

    final bool isEcgVerifiedNow =
        !confirmedWithoutEcg && currentEcgStatus == BaselineEcgStatus.verified;
    final String? ecgSummary = isEcgVerifiedNow && _latestEcgResponse != null
        ? "ECG recorded on server (v${_latestEcgResponse!.intakeVersion}, ${_latestEcgResponse!.qualityDisplay})"
        : null;

    // 3. Preserve local Vault behavior (stores baseline summary values; clears unverified ECG status when absent)
    vault.updateSmartWatchMetrics(
      systolic: validSys,
      diastolic: validDia,
      pulse: validPulse,
      spo2: validSpo2,
      ecgSummary: ecgSummary,
      clearUnverifiedEcgStatus: !isEcgVerifiedNow,
    );

    if (confirmedWithoutEcg &&
        !_isEcgAnalyzing &&
        !_serverEcgInProgress &&
        capturedPatientId != null) {
      await vault.clearPendingEcgOperation(
        expectedPatientId: capturedPatientId,
        expectedSessionEpoch: capturedEpoch,
      );
      _pendingEcgOp = null;
    }

    // 4. Determine source attribution for Pulse and SpO2 (HR-01 Authoritative Backend Baseline vs Manual Input)
    final bool pulseFromWatch = validPulse != null &&
        _autoFilledPulseMedian != null &&
        _authoritativePulseBaseline != null &&
        _authoritativePulseBaseline!.isReady &&
        _authoritativePulseBaseline!.isWatch24hOrigin &&
        validPulse == _autoFilledPulseMedian;
    final bool spo2FromWatch = validSpo2 != null &&
        _autoFilledSpo2Median != null &&
        _autoFilledSpo2Result != null &&
        validSpo2 == _autoFilledSpo2Median;

    final int? manualPulse = pulseFromWatch ? null : validPulse;
    final int? manualSpo2 = spo2FromWatch ? null : validSpo2;
    final bool hasManualVitals =
        bpValid || manualPulse != null || manualSpo2 != null;

    // 5. Dispatch to server sync queue if valid vitals are present
    if (hasValidVitals) {
      final String pulseSourceTag = pulseFromWatch
          ? 'server_baseline_v${_authoritativePulseBaseline!.version}:${_authoritativePulseBaseline!.validMeasurementCount}'
          : 'manual';
      final String spo2SourceTag = spo2FromWatch
          ? 'watch:${_autoFilledSpo2Result!.admissibleSamples.length}'
          : 'manual';
      final signature =
          '$validSys/$validDia-$validPulse($pulseSourceTag)-$validSpo2($spo2SourceTag)';
      if (_lastSavedSignature == signature) {
        // Repeated save with exact same data: do not create duplicate measurements
        await vault.markOnboardingTelemetryDone(skipped: false);
        if (!mounted) return;
        _navigateToAtlas();
        return;
      }

      setState(() {
        _isSaving = true;
        _errorMessage = null;
      });

      try {
        final healthProvider = _tryReadHealthDataProvider();
        final syncQueue = _tryReadSyncQueue();
        final apiClient = _tryReadApiClient();

        if (healthProvider != null &&
            healthProvider.syncQueue == null &&
            syncQueue != null) {
          healthProvider.syncQueue = syncQueue;
        }

        // 5A-HR01. For manual or manually-edited Pulse, explicitly persist
        // `origin='manual_input'` on Backend so it has distinct provenance and
        // is never misrepresented as a 24-hour smartwatch median.
        if (manualPulse != null && apiClient != null) {
          final String? cycleId = await _resolveBaselineCycleId(
            vault: vault,
            syncQueue: syncQueue,
          );
          if (cycleId != null && cycleId.isNotEmpty) {
            try {
              final manualBaselineResp = await apiClient.submitClinicalBaseline(
                ClinicalBaselineCreateRequestDto(
                  cycleId: cycleId,
                  mode: 'manual_input',
                  manualPulseBpm: manualPulse,
                  measuredAt: DateTime.now().toUtc(),
                ),
              );
              if (manualBaselineResp.isReady) {
                _authoritativePulseBaseline = manualBaselineResp;
              }
            } catch (e) {
              debugPrint(
                '[SmartWatchImportScreen] Manual clinical baseline API submit deferred to VitalsSyncQueue: $e',
              );
            }
          }
        }

        // 5A. Ingest raw watch samples for unmodified auto-filled SpO2
        // (Pulse raw 24h watch samples were already persisted by Backend
        //  in `POST /api/v1/vitals/clinical-baseline` as historical, zero Mode 2).
        final List<HealthMeasurement> rawWatchMeasurements =
            <HealthMeasurement>[];
        if (spo2FromWatch) {
          for (final sample in _autoFilledSpo2Result!.admissibleSamples) {
            if (kReleaseMode &&
                (sample.isSimulated ||
                    sample.source == HealthDataSource.simulated)) {
              continue;
            }
            rawWatchMeasurements.add(
              HealthMeasurement(
                timestamp: sample.timestamp,
                spo2: sample.value,
                source: sample.source,
                isSimulated: sample.isSimulated,
                isHistorical: true,
                note: 'baseline_watch_autofill',
                metadata: {
                  ...sample.metadata,
                  if (sample.sampleId != null)
                    'watch_sample_id': sample.sampleId,
                  if (sample.sampleId != null)
                    'external_record_id': sample.sampleId,
                  if (sample.sourceDevice != null)
                    'source_device': sample.sourceDevice,
                  'ingestion_mode': 'historical',
                  'metric': 'spo2',
                },
              ),
            );
          }
        }

        for (final rawMeasurement in rawWatchMeasurements) {
          if (healthProvider != null) {
            final bool ok = await healthProvider.ingestHistoricalMeasurement(
              rawMeasurement,
            );
            if (!ok && healthProvider.hasEnqueueError) {
              if (!mounted) return;
              setState(() {
                _isSaving = false;
                _errorMessage =
                    "Sync queue error: ${healthProvider.lastEnqueueErrorMessage}";
              });
              return;
            }
          } else if (syncQueue != null) {
            await syncQueue.enqueue(
              rawMeasurement,
              phase: 'historical',
            );
            syncQueue.scheduleFlush();
          }
        }

        // 5B. Dispatch manual or manually-adjusted values as HealthDataSource.manualInput
        // with triggerLiveMonitoring: false so Baseline Vitals never launches Mode 2.
        if (hasManualVitals) {
          if (healthProvider != null) {
            final bool success = await healthProvider.dispatchManualInput(
              systolic: validSys,
              diastolic: validDia,
              pulse: manualPulse,
              spo2: manualSpo2,
              ecgStatus: ecgSummary,
              triggerLiveMonitoring: false,
            );
            if (!success && healthProvider.hasEnqueueError) {
              if (!mounted) return;
              setState(() {
                _isSaving = false;
                _errorMessage =
                    "Sync queue error: ${healthProvider.lastEnqueueErrorMessage}";
              });
              return;
            }
          } else if (syncQueue != null) {
            final measurement = HealthMeasurement(
              timestamp: DateTime.now(),
              pulse: manualPulse,
              systolic: validSys,
              diastolic: validDia,
              spo2: manualSpo2,
              ecgStatus: ecgSummary,
              source: HealthDataSource.manualInput,
              isSimulated: false,
            );
            await syncQueue.enqueue(
              measurement,
              phase: 'standby',
            );
            syncQueue.scheduleFlush();
          }
        }

        _lastSavedSignature = signature;
      } catch (e) {
        if (!mounted) return;
        setState(() {
          _isSaving = false;
          _errorMessage = "Failed to sync manual vitals: $e";
        });
        return;
      } finally {
        if (mounted) {
          setState(() {
            _isSaving = false;
          });
        }
      }
    }

    if (!mounted) return;

    // 6. Patient session epoch & cycle fencing check
    if (vault.activePatientId != capturedPatientId ||
        vault.sessionEpoch != capturedEpoch ||
        vault.consiliumCycleId != capturedCycleId ||
        (authMgr != null &&
            authMgr.confirmedAttributionPatientId != capturedAuthPatientId)) {
      setState(() {
        _isSaving = false;
        _errorMessage =
            "Patient session changed during save. Operation aborted.";
      });
      return;
    }

    await vault.markOnboardingTelemetryDone(
      skipped: !hasValidVitals && !isEcgVerifiedNow,
    );
    if (!mounted) return;
    _navigateToAtlas();
  }

  @visibleForTesting
  Future<void> submitEcgFileForTesting(XFile image) =>
      _processSelectedEcgFile(image);

  Future<void> _pickAndAnalyzeEcg() async {
    if (_isEcgAnalyzing) return;

    try {
      final vault = Provider.of<VaultService>(context, listen: false);
      if (_isTelemetryEcgLimitReachedForVault(vault)) {
        _restoreSavedCycleVitalsAndEcgIfAny();
        if (!mounted) return;
        setState(() {
          _serverEcgLimitReached = true;
          _isRetryable = false;
          _ecgLimitNotice = _buildLimitReachedNotice(
            hasAcceptedEcg: _isEcgUploaded && _latestEcgResponse != null,
          );
        });
        return;
      }
    } catch (_) {}

    final ImagePicker picker = ImagePicker();
    final XFile? image = await picker.pickImage(source: ImageSource.gallery);

    if (image == null) return;
    _selectedImageFile = image;
    await _processSelectedEcgFile(image);
  }

  Future<void> _processSelectedEcgFile(XFile image) async {
    if (_isEcgAnalyzing) return;

    final String previousEcgStatusText = _ecgStatusText;
    final bool hadAcceptedEcgBefore =
        _isEcgUploaded && _latestEcgResponse != null;

    _ecgInvalidFlashTimer?.cancel();
    _startEcgPulse();
    setState(() {
      _isEcgAnalyzing = true;
      _isEcgInvalidOrRejected = false;
      _isEcgInvalidFlashActive = false;
      _isEcgStatusUncertain = false;
      _serverEcgInProgress = false;
      _ecgStatusText = "Analyzing ECG with server Vision...";
      _errorMessage = null;
      _ecgLimitNotice = null;
      _isRetryable = false;
    });

    VaultService? capturedVault;
    String? capturedPatientId;
    int capturedEpoch = 0;
    PendingEcgOperation? activePendingOp;

    try {
      final client = widget.apiClient ?? context.read<AegisApiClient>();
      final authMgr =
          widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);
      final vault = context.read<VaultService>();
      capturedVault = vault;

      // 1. Client-side pre-validation
      final imageBytes = await image.readAsBytes();
      if (imageBytes.isEmpty) {
        throw const AegisValidationException(
            'Selected ECG image file is empty.');
      }
      if (imageBytes.length > 10 * 1024 * 1024) {
        throw AegisValidationException(
          'Selected image exceeds the maximum allowed size of 10 MB (${(imageBytes.length / (1024 * 1024)).toStringAsFixed(1)} MB).',
        );
      }
      final filename = image.name.isNotEmpty
          ? image.name
          : (image.path.isNotEmpty
              ? image.path.split(RegExp(r'[\\/]')).last
              : 'ecg_strip.jpg');

      if (!EcgUploadFileItem.isSupportedFormat(filename, imageBytes)) {
        throw AegisValidationException(
          'File "$filename" has an unsupported format. Supported formats: JPEG, PNG, WEBP, HEIC.',
        );
      }

      // 2. Ensure cascade:intake scope if session is authenticated
      if (authMgr != null && authMgr.isAuthenticated) {
        final session = authMgr.currentSession;
        if (session != null && !session.hasScope(AegisScopes.cascadeIntake)) {
          final upgraded = await authMgr.ensureRequiredScopes(
            requiredScopes: const [AegisScopes.cascadeIntake],
          );
          if (!upgraded && mounted) {
            setState(() {
              _isEcgAnalyzing = false;
              _errorMessage =
                  "Access denied: device session lacks required permission (cascade:intake).";
              _isRetryable = false;
              _ecgStatusText = "Access denied (403)";
            });
            _triggerEcgInvalidFeedback();
            return;
          }
        }
      }

      // 3. Capture patient session epoch & pre-upload ECG baseline before network call
      capturedPatientId = vault.activePatientId;
      capturedEpoch = vault.sessionEpoch;
      final String? baselineCycleId = vault.consiliumCycleId;
      final Map<String, dynamic>? latestRec = vault.latestEcgRecord;
      final bool latestMatchesCycle = latestRec != null &&
          (baselineCycleId == null ||
              latestRec['cycle_id'] == null ||
              latestRec['cycle_id'] == baselineCycleId);
      final int baselineVersion = latestMatchesCycle
          ? ((latestRec['intake_version'] as num?)?.toInt() ?? 0)
          : 0;
      final String? baselineCreatedAtUtc =
          latestMatchesCycle ? latestRec['created_at_utc']?.toString() : null;

      final ecgItem = EcgUploadFileItem(
        filename: filename,
        bytes: imageBytes,
      );
      final String fileSha256 = sha256BytesHex(ecgItem.bytes);

      // 3b. PROMPT-04: Enforce max 3 ECG AI analysis attempts at telemetry intake stage before network/Gemini call,
      // while preserving identical SHA-256 idempotent replay for already-accepted photos.
      if (_isTelemetryEcgLimitReachedForVault(vault) &&
          !_hasAcceptedEcgHashInVault(vault, fileSha256)) {
        _stopEcgPulse();
        if (!mounted) return;
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _isRetryable = false;
          _serverEcgLimitReached = true;
          _ecgLimitNotice = _buildLimitReachedNotice(
            hasAcceptedEcg: hadAcceptedEcgBefore,
          );
          if (hadAcceptedEcgBefore) {
            _ecgStatusText = previousEcgStatusText;
            _isEcgInvalidOrRejected = _latestEcgResponse!.isUnreadable ||
                _latestEcgResponse!.isPoorQuality;
          } else {
            _ecgStatusText = "ECG attempt limit reached";
          }
        });
        if (!hadAcceptedEcgBefore) {
          _restoreSavedCycleVitalsAndEcgIfAny();
        }
        return;
      }

      String? resolvedIdempotencyKey;

      if (capturedPatientId != null && capturedPatientId.isNotEmpty) {
        final existingPending =
            vault.getPendingEcgOperationForCycle(baselineCycleId);
        if (existingPending != null &&
            existingPending.fileSha256 == fileSha256 &&
            existingPending.status == 'mismatch_blocked') {
          if (!mounted) return;
          setState(() {
            _isEcgAnalyzing = false;
            _isEcgMismatchBlocked = true;
            _isEcgStatusUncertain = false;
            _isRetryable = false;
            _ecgStatusText = "Idempotency-Key conflict blocked";
            _errorMessage = existingPending.lastError ??
                'Idempotency-Key payload mismatch detected. Automatic retry with the rejected key is blocked.';
          });
          _triggerEcgInvalidFeedback();
          return;
        }

        final bool canReuseExistingOperation = existingPending != null &&
            existingPending.fileSha256 == fileSha256 &&
            existingPending.status != 'mismatch_blocked';
        final String nowIso = DateTime.now().toUtc().toIso8601String();
        resolvedIdempotencyKey = (canReuseExistingOperation &&
                existingPending.idempotencyKey != null &&
                existingPending.idempotencyKey!.trim().isNotEmpty)
            ? existingPending.idempotencyKey!.trim()
            : 'ecg_idem_${AthenaChatRequest.generateUuidV4()}';

        activePendingOp = PendingEcgOperation(
          patientId: capturedPatientId,
          cycleId: baselineCycleId,
          operationId: canReuseExistingOperation
              ? existingPending.operationId
              : 'ecg_${fileSha256.substring(0, 16)}_${DateTime.now().toUtc().millisecondsSinceEpoch}',
          idempotencyKey: resolvedIdempotencyKey,
          fileSha256: fileSha256,
          filename: filename,
          baselineIntakeVersion: canReuseExistingOperation
              ? existingPending.baselineIntakeVersion
              : baselineVersion,
          baselineCreatedAtUtc: canReuseExistingOperation
              ? existingPending.baselineCreatedAtUtc
              : baselineCreatedAtUtc,
          status: 'in_flight',
          startedAtUtc: canReuseExistingOperation
              ? existingPending.startedAtUtc
              : nowIso,
          updatedAtUtc: nowIso,
        );
        _pendingEcgOp = activePendingOp;
        _isEcgMismatchBlocked = false;
        await vault.savePendingEcgOperation(
          activePendingOp,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      } else {
        resolvedIdempotencyKey =
            'ecg_idem_${AthenaChatRequest.generateUuidV4()}';
      }

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        _stopEcgPulse();
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage =
              "Patient session changed before upload. Upload aborted.";
          _isRetryable = false;
        });
        return;
      }

      // 4. Dispatch upload to server with stable Idempotency-Key
      final response = await client.uploadEcgDocument(
        file: ecgItem,
        idempotencyKey: resolvedIdempotencyKey,
      );

      if (!mounted) return;

      // 5. Patient session epoch & response patientId fencing check
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch ||
          (capturedPatientId != null &&
              response.patientId != null &&
              response.patientId!.trim().isNotEmpty &&
              response.patientId!.trim() != capturedPatientId)) {
        _stopEcgPulse();
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage =
              "Patient session changed during upload. Upload discarded.";
          _isRetryable = false;
        });
        return;
      }

      // Reject cross-cycle ECG response if expected cycle was explicitly known
      if (baselineCycleId != null &&
          baselineCycleId.isNotEmpty &&
          response.cycleId.isNotEmpty &&
          response.cycleId != baselineCycleId) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _errorMessage =
              "Received ECG response for a different medical cycle (${response.cycleId} vs $baselineCycleId). Discarded.";
          _isRetryable = false;
        });
        _triggerEcgInvalidFeedback();
        return;
      }

      // 6. Persist to Vault with local confirmation check
      final bool savedLocally = await vault.recordEcgIntake(
        response: response,
        localFilename: filename,
        expectedPatientId: capturedPatientId,
        expectedSessionEpoch: capturedEpoch,
      );

      if (!mounted) return;

      // Re-verify patient session epoch after local persistence
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        _stopEcgPulse();
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage =
              "Patient session changed during persistence. Upload discarded.";
          _isRetryable = false;
          _isLocalPersistenceFailed = false;
        });
        return;
      }

      _stopEcgPulse();
      if (savedLocally) {
        final bool isPoorOrUnreadable =
            response.isUnreadable || response.isPoorQuality;
        final int effectiveMax = (response.telemetryEcgAttemptsMax != null &&
                response.telemetryEcgAttemptsMax! > 0)
            ? response.telemetryEcgAttemptsMax!
            : _serverTelemetryEcgAttemptsMax;
        final int attemptsUsed = response.telemetryEcgAttemptsUsed ??
            _computeEffectiveEcgAttemptsUsed(
              vault,
              fallbackCount: response.intakeVersion,
            );
        final bool limitReached = attemptsUsed >= effectiveMax;
        _persistCycleEcgAttemptsInVault(
          vault,
          attemptsUsed: attemptsUsed,
          attemptsMax: effectiveMax,
        );
        setState(() {
          _isEcgUploaded = true;
          _isEcgAnalyzing = false;
          _isEcgInvalidOrRejected = isPoorOrUnreadable;
          _isLocalPersistenceFailed = false;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _isEcgMismatchBlocked = false;
          _pendingEcgOp = null;
          _latestEcgResponse = response;
          _serverTelemetryEcgAttemptsMax = effectiveMax;
          _serverTelemetryEcgAttemptsUsed =
              math.max(_serverTelemetryEcgAttemptsUsed, attemptsUsed);
          if (response.telemetryEcgAttemptsUsed != null) {
            _hasAuthoritativeServerEcgQuota = true;
          }
          _serverEcgLimitReached = _serverEcgLimitReached || limitReached;
          _ecgLimitNotice = limitReached
              ? _buildLimitReachedNotice(hasAcceptedEcg: true)
              : null;
          _errorMessage = null;
          _isRetryable = false;
          if (isPoorOrUnreadable) {
            _ecgStatusText = "ECG recorded (${response.qualityDisplay}) ⚠️";
          } else {
            _ecgStatusText =
                "ECG recorded on server (v${response.intakeVersion}) ✓";
          }
        });
        if (isPoorOrUnreadable) {
          _triggerEcgInvalidFeedback();
        }
      } else {
        setState(() {
          _isEcgUploaded = false;
          _isEcgAnalyzing = false;
          _isLocalPersistenceFailed = true;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _latestEcgResponse = response;
          _errorMessage =
              "ECG processed on server (v${response.intakeVersion}), but local secure vault save failed.";
          _isRetryable = false;
          _ecgStatusText = "Server OK, local save failed ⚠️";
        });
        _triggerEcgInvalidFeedback();
      }
      _checkAndTriggerActiveCtaFeedback();
    } on AegisConflictException catch (conflict) {
      if (capturedVault != null &&
          activePendingOp != null &&
          capturedVault.activePatientId == capturedPatientId &&
          capturedVault.sessionEpoch == capturedEpoch) {
        if (conflict.isEcgInFlight) {
          final updated = activePendingOp.copyWith(
            status: 'in_flight',
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            lastError: conflict.message,
            errorCode: conflict.errorCode ?? 'ecg_in_flight',
          );
          _pendingEcgOp = updated;
          await capturedVault.savePendingEcgOperation(
            updated,
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedEpoch,
          );
        } else if (conflict.isIdempotencyKeyPayloadMismatch) {
          final updated = activePendingOp.copyWith(
            status: 'mismatch_blocked',
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            lastError: conflict.message,
            errorCode: conflict.errorCode ?? 'idempotency_key_payload_mismatch',
          );
          _pendingEcgOp = updated;
          await capturedVault.savePendingEcgOperation(
            updated,
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedEpoch,
          );
        }
      }
      if (!mounted) return;
      _stopEcgPulse();
      if (capturedVault != null &&
          (capturedVault.activePatientId != capturedPatientId ||
              capturedVault.sessionEpoch != capturedEpoch)) {
        setState(() {
          _isEcgAnalyzing = false;
        });
        return;
      }
      if (conflict.isEcgInFlight) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _serverEcgInProgress = true;
          _isEcgMismatchBlocked = false;
          _isRetryable = false;
          _isLocalPersistenceFailed = false;
          _ecgStatusText = "ECG analysis in progress on server...";
          _errorMessage =
              "ECG analysis is currently in progress on the server (${conflict.message}). Tap \"Check Server Status\" to verify completion without sending a duplicate request.";
        });
      } else if (conflict.isIdempotencyKeyPayloadMismatch) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _isEcgMismatchBlocked = true;
          _isRetryable = false;
          _isLocalPersistenceFailed = false;
          _ecgStatusText = "Idempotency-Key conflict blocked";
          _errorMessage =
              "Idempotency-Key conflict (409): ${conflict.message}. Automatic retry with this key is blocked. Select the ECG file again to start a new operation.";
        });
        _triggerEcgInvalidFeedback();
      } else {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _serverEcgInProgress = false;
          _isRetryable = false;
          _isLocalPersistenceFailed = false;
          _ecgStatusText = "Conflict (409)";
          _errorMessage = "ECG conflict (409): ${conflict.message}";
        });
        _triggerEcgInvalidFeedback();
      }
    } on AegisBadRequestException catch (e) {
      if (capturedVault != null && capturedPatientId != null) {
        await capturedVault.clearPendingEcgOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      }
      if (!mounted) return;
      _stopEcgPulse();
      final parsedQuota = _extractAttemptQuotaFromBadRequest(e);
      final int effectiveMax = (parsedQuota.max != null && parsedQuota.max! > 0)
          ? parsedQuota.max!
          : _serverTelemetryEcgAttemptsMax;
      if (e.errorCode == 'ecg_upload_limit_exceeded') {
        final int resolvedUsed = math.max(
          _serverTelemetryEcgAttemptsUsed,
          parsedQuota.used ?? effectiveMax,
        );
        if (capturedVault != null) {
          _persistCycleEcgAttemptsInVault(
            capturedVault,
            attemptsUsed: resolvedUsed,
            attemptsMax: effectiveMax,
          );
        }
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _pendingEcgOp = null;
          _isRetryable = false;
          _isLocalPersistenceFailed = false;
          _serverTelemetryEcgAttemptsMax = effectiveMax;
          _serverTelemetryEcgAttemptsUsed = resolvedUsed;
          _hasAuthoritativeServerEcgQuota = true;
          _serverEcgLimitReached = true;
          _errorMessage = null;
          _ecgLimitNotice = _buildLimitReachedNotice(
            hasAcceptedEcg: hadAcceptedEcgBefore,
          );
          if (hadAcceptedEcgBefore) {
            _ecgStatusText = previousEcgStatusText;
            _isEcgInvalidOrRejected = _latestEcgResponse!.isUnreadable ||
                _latestEcgResponse!.isPoorQuality;
          } else {
            _ecgStatusText = "ECG attempt limit reached";
          }
        });
        if (!hadAcceptedEcgBefore) {
          _restoreSavedCycleVitalsAndEcgIfAny();
          unawaited(_hydrateServerTelemetryEcgQuotaIfAny());
        }
      } else {
        final bool isUnrelatedImage = e.errorCode == 'ecg_unrelated_image';
        final int resolvedUsed = parsedQuota.used != null
            ? math.max(_serverTelemetryEcgAttemptsUsed, parsedQuota.used!)
            : (isUnrelatedImage
                ? math.min(effectiveMax, _serverTelemetryEcgAttemptsUsed + 1)
                : _serverTelemetryEcgAttemptsUsed);
        final bool limitReached =
            isUnrelatedImage && resolvedUsed >= effectiveMax;
        if (isUnrelatedImage && capturedVault != null) {
          _persistCycleEcgAttemptsInVault(
            capturedVault,
            attemptsUsed: resolvedUsed,
            attemptsMax: effectiveMax,
          );
        }
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _pendingEcgOp = null;
          _errorMessage = e.message;
          _isRetryable = false;
          _isLocalPersistenceFailed = false;
          if (isUnrelatedImage) {
            _serverTelemetryEcgAttemptsMax = effectiveMax;
            _serverTelemetryEcgAttemptsUsed = resolvedUsed;
            if (parsedQuota.used != null) {
              _hasAuthoritativeServerEcgQuota = true;
            }
            if (limitReached) {
              _serverEcgLimitReached = true;
              _ecgLimitNotice = _buildLimitReachedNotice(
                hasAcceptedEcg: hadAcceptedEcgBefore,
              );
            }
          }
          if (hadAcceptedEcgBefore) {
            _ecgStatusText = previousEcgStatusText;
            _isEcgInvalidOrRejected = _latestEcgResponse!.isUnreadable ||
                _latestEcgResponse!.isPoorQuality;
          } else {
            _ecgStatusText = limitReached
                ? "ECG attempt limit reached"
                : (isUnrelatedImage
                    ? "Not an ECG image. Select an ECG recording."
                    : "Invalid ECG image. Select another image.");
          }
        });
        if (!hadAcceptedEcgBefore) {
          _triggerEcgInvalidFeedback();
        }
        if (isUnrelatedImage && parsedQuota.used == null) {
          unawaited(_hydrateServerTelemetryEcgQuotaIfAny());
        }
      }
    } on AegisValidationException catch (e) {
      if (capturedVault != null &&
          capturedPatientId != null &&
          activePendingOp != null) {
        await capturedVault.clearPendingEcgOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      }
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = false;
        _pendingEcgOp = null;
        _errorMessage = e.message;
        _isRetryable = false;
        _isLocalPersistenceFailed = false;
        if (hadAcceptedEcgBefore) {
          _ecgStatusText = previousEcgStatusText;
          _isEcgInvalidOrRejected = _latestEcgResponse!.isUnreadable ||
              _latestEcgResponse!.isPoorQuality;
        } else {
          _ecgStatusText = "Invalid file. Select another image.";
        }
      });
      if (!hadAcceptedEcgBefore) {
        _triggerEcgInvalidFeedback();
      }
    } on AegisForbiddenException catch (e) {
      if (capturedVault != null && capturedPatientId != null) {
        await capturedVault.clearPendingEcgOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      }
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = false;
        _pendingEcgOp = null;
        _errorMessage = "Access denied (403): ${e.message}";
        _isRetryable = false;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Access denied (403)";
      });
      _triggerEcgInvalidFeedback();
    } on AegisAuthException {
      if (capturedVault != null && capturedPatientId != null) {
        await capturedVault.clearPendingEcgOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      }
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = false;
        _pendingEcgOp = null;
        _errorMessage =
            "Authentication failed (401). Please pair your device.";
        _isRetryable = false;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Unauthorized (401)";
      });
      _triggerEcgInvalidFeedback();
    } on AegisTimeoutException catch (e) {
      if (capturedVault != null &&
          activePendingOp != null &&
          capturedVault.activePatientId == capturedPatientId &&
          capturedVault.sessionEpoch == capturedEpoch) {
        final updated = activePendingOp.copyWith(
          status: 'uncertain_timeout',
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          lastError: e.message,
        );
        _pendingEcgOp = updated;
        await capturedVault.savePendingEcgOperation(
          updated,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      }
      if (!mounted) return;
      if (capturedVault != null &&
          (capturedVault.activePatientId != capturedPatientId ||
              capturedVault.sessionEpoch != capturedEpoch)) {
        _stopEcgPulse();
        setState(() {
          _isEcgAnalyzing = false;
        });
        return;
      }
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _errorMessage =
            "Upload timed out: ${e.message}. Server processing status is unconfirmed — tap \"Check Server Status\" first to avoid duplicate processing. Selected image is preserved.";
        _isRetryable = true;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Timeout — status unconfirmed.";
      });
      _triggerEcgInvalidFeedback();
    } on AegisNetworkException catch (e) {
      if (capturedVault != null &&
          activePendingOp != null &&
          capturedVault.activePatientId == capturedPatientId &&
          capturedVault.sessionEpoch == capturedEpoch) {
        final updated = activePendingOp.copyWith(
          status: 'uncertain_timeout',
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          lastError: e.message,
        );
        _pendingEcgOp = updated;
        await capturedVault.savePendingEcgOperation(
          updated,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      }
      if (!mounted) return;
      if (capturedVault != null &&
          (capturedVault.activePatientId != capturedPatientId ||
              capturedVault.sessionEpoch != capturedEpoch)) {
        _stopEcgPulse();
        setState(() {
          _isEcgAnalyzing = false;
        });
        return;
      }
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _errorMessage =
            "Network connection failed: ${e.message}. Server status is unconfirmed — tap \"Check Server Status\" before retrying. Selected image is preserved.";
        _isRetryable = true;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Offline — status unconfirmed.";
      });
      _triggerEcgInvalidFeedback();
    } on AegisServerException catch (e) {
      if (!mounted) return;
      final retryable =
          e.statusCode == 502 || e.statusCode == 503 || e.statusCode == 504;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = retryable;
        _errorMessage = "Server error (${e.statusCode}): ${e.message}";
        _isRetryable = retryable;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Server error (${e.statusCode})";
      });
      _triggerEcgInvalidFeedback();
      unawaited(_hydrateServerTelemetryEcgQuotaIfAny());
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _errorMessage = "ECG upload error: $e";
        _isRetryable = true;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Error during upload";
      });
      _triggerEcgInvalidFeedback();
    }
  }

  /// Read-only status check via GET /cascade/ecg/latest (0 POST calls).
  Future<void> _checkEcgStatusFromServer() async {
    if (_isEcgAnalyzing) return;

    final client = widget.apiClient ?? context.read<AegisApiClient>();
    final vault = context.read<VaultService>();
    final authMgr =
        widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);

    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    final PendingEcgOperation? pendingOp = _pendingEcgOp ??
        vault.getPendingEcgOperationForCycle(vault.consiliumCycleId);
    final String? expectedCycleId = pendingOp?.cycleId ?? vault.consiliumCycleId;
    final int baselineVersion = pendingOp?.baselineIntakeVersion ?? 0;
    final String? expectedFileSha256 = pendingOp?.fileSha256;
    final String? expectedIdemKey = pendingOp?.idempotencyKey;

    _startEcgPulse();
    setState(() {
      _isEcgAnalyzing = true;
      _ecgStatusText = "Checking ECG status on server...";
      _errorMessage = null;
    });

    try {
      try {
        final cascadeStatus = await client.getCascadeStatus();
        if (!mounted) return;
        if (vault.activePatientId != capturedPatientId ||
            vault.sessionEpoch != capturedEpoch ||
            (authMgr != null &&
                capturedPatientId != null &&
                authMgr.confirmedAttributionPatientId != capturedPatientId)) {
          _stopEcgPulse();
          setState(() {
            _isEcgAnalyzing = false;
            _errorMessage =
                "Patient session changed during ECG status check. Aborted.";
          });
          return;
        }
        final statusPid = cascadeStatus.patientId.trim();
        if (capturedPatientId != null &&
            statusPid.isNotEmpty &&
            statusPid != capturedPatientId) {
          _stopEcgPulse();
          setState(() {
            _isEcgAnalyzing = false;
            _isEcgStatusUncertain = true;
            _errorMessage =
                "Server status belongs to a different patient. Discarded.";
          });
          return;
        }
        if (expectedCycleId != null &&
            expectedCycleId.isNotEmpty &&
            cascadeStatus.hasActiveCycle &&
            cascadeStatus.activeCycleId != null &&
            cascadeStatus.activeCycleId != expectedCycleId) {
          _stopEcgPulse();
          setState(() {
            _isEcgAnalyzing = false;
            _isEcgStatusUncertain = true;
            _serverEcgInProgress = false;
            _isRetryable = false;
            _ecgStatusText = "Active cycle changed";
            _errorMessage =
                "Active medical cycle changed (${cascadeStatus.activeCycleId} vs $expectedCycleId). Previous cycle ECG cannot be applied.";
          });
          return;
        }
        if (cascadeStatus.isEcgInFlight) {
          final String? inFlightHash =
              cascadeStatus.inFlightEcgImageHash?.trim();
          final String? inFlightIdem =
              cascadeStatus.inFlightEcgIdempotencyKey?.trim();
          final bool matchesInFlight = (expectedFileSha256 == null ||
                  inFlightHash == null ||
                  inFlightHash.isEmpty ||
                  inFlightHash == expectedFileSha256) ||
              (expectedIdemKey != null &&
                  inFlightIdem != null &&
                  inFlightIdem.isNotEmpty &&
                  inFlightIdem == expectedIdemKey);
          if (matchesInFlight) {
            if (pendingOp != null && capturedPatientId != null) {
              final updated = pendingOp.copyWith(
                status: 'in_flight',
                updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
              );
              _pendingEcgOp = updated;
              await vault.savePendingEcgOperation(
                updated,
                expectedPatientId: capturedPatientId,
                expectedSessionEpoch: capturedEpoch,
              );
            }
            if (!mounted) return;
            _stopEcgPulse();
            setState(() {
              _isEcgAnalyzing = false;
              _isEcgStatusUncertain = true;
              _serverEcgInProgress = true;
              _isRetryable = false;
              _ecgStatusText = "ECG analysis in progress on server...";
              _errorMessage =
                  "Server Vision ECG analysis is still in progress. Do not re-upload yet.";
            });
            return;
          }
        }
      } on AegisApiException {
        // Optional soft check
      }

      final latestResponse = await client.getLatestEcg(
        imageHash: expectedFileSha256,
        idempotencyKey: expectedIdemKey,
      );

      if (!mounted) return;
      _stopEcgPulse();
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch ||
          (authMgr != null &&
              capturedPatientId != null &&
              authMgr.confirmedAttributionPatientId != capturedPatientId)) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage =
              "Patient session changed during ECG status check. Discarded.";
        });
        return;
      }

      if (capturedPatientId != null &&
          latestResponse.patientId != null &&
          latestResponse.patientId!.trim().isNotEmpty &&
          latestResponse.patientId!.trim() != capturedPatientId) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _isRetryable = false;
          _ecgStatusText = "Patient mismatch — discarded";
          _errorMessage =
              "Server ECG belongs to a different patient session. Discarded.";
        });
        return;
      }

      if (expectedCycleId != null &&
          expectedCycleId.isNotEmpty &&
          latestResponse.cycleId.isNotEmpty &&
          latestResponse.cycleId != expectedCycleId) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _isRetryable = false;
          _ecgStatusText = "Cycle mismatch — status unconfirmed";
          _errorMessage =
              "Server ECG belongs to cycle ${latestResponse.cycleId}, not expected cycle $expectedCycleId. Discarded.";
        });
        return;
      }

      final String? respImageHash = latestResponse.imageHash?.trim();
      final String? respIdemKey = latestResponse.idempotencyKey?.trim();
      final bool hasServerImageHash =
          respImageHash != null && respImageHash.isNotEmpty;
      final bool hasServerIdemKey =
          respIdemKey != null && respIdemKey.isNotEmpty;

      if (expectedFileSha256 != null &&
          expectedFileSha256.isNotEmpty &&
          hasServerImageHash &&
          respImageHash != expectedFileSha256) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _serverEcgInProgress = false;
          _ecgStatusText = "ECG hash mismatch — not this ECG";
          _errorMessage =
              "Latest ECG on server (v${latestResponse.intakeVersion}) has a different image hash than the pending ECG upload. Refusing to mark this ECG as completed.";
        });
        return;
      }

      if (expectedIdemKey != null &&
          expectedIdemKey.isNotEmpty &&
          hasServerIdemKey &&
          respIdemKey != expectedIdemKey &&
          (!hasServerImageHash || respImageHash != expectedFileSha256)) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _serverEcgInProgress = false;
          _ecgStatusText = "ECG operation mismatch — not confirmed";
          _errorMessage =
              "Latest ECG on server belongs to a different operation key. Refusing to mark this ECG as completed.";
        });
        return;
      }

      final bool verifiedByHashOrKey = (expectedFileSha256 != null &&
              expectedFileSha256.isNotEmpty &&
              hasServerImageHash &&
              respImageHash == expectedFileSha256) ||
          (expectedIdemKey != null &&
              expectedIdemKey.isNotEmpty &&
              hasServerIdemKey &&
              respIdemKey == expectedIdemKey);

      if (!verifiedByHashOrKey &&
          latestResponse.intakeVersion <= baselineVersion) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _serverEcgInProgress = false;
          _ecgStatusText = "ECG status unknown — not confirmed yet";
          _errorMessage =
              "No newer ECG version found on server (latest v${latestResponse.intakeVersion}, pre-upload v$baselineVersion). Processing may still be in progress or failed; no automatic retry performed.";
        });
        return;
      }

      final bool saved = await vault.recordEcgIntake(
        response: latestResponse,
        localFilename: _selectedImageFile?.name ?? pendingOp?.filename,
        expectedPatientId: capturedPatientId,
        expectedSessionEpoch: capturedEpoch,
      );

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage =
              "Patient session changed during ECG persistence. Discarded.";
        });
        return;
      }

      if (saved) {
        final bool isPoorOrUnreadable =
            latestResponse.isUnreadable || latestResponse.isPoorQuality;
        final int effectiveMax =
            (latestResponse.telemetryEcgAttemptsMax != null &&
                    latestResponse.telemetryEcgAttemptsMax! > 0)
                ? latestResponse.telemetryEcgAttemptsMax!
                : _serverTelemetryEcgAttemptsMax;
        final int attemptsUsed = latestResponse.telemetryEcgAttemptsUsed ??
            _computeEffectiveEcgAttemptsUsed(
              vault,
              fallbackCount: latestResponse.intakeVersion,
            );
        final bool limitReached = attemptsUsed >= effectiveMax;
        _persistCycleEcgAttemptsInVault(
          vault,
          attemptsUsed: attemptsUsed,
          attemptsMax: effectiveMax,
        );
        setState(() {
          _isEcgUploaded = true;
          _isEcgAnalyzing = false;
          _isEcgInvalidOrRejected = isPoorOrUnreadable;
          _isLocalPersistenceFailed = false;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _isEcgMismatchBlocked = false;
          _pendingEcgOp = null;
          _latestEcgResponse = latestResponse;
          _serverTelemetryEcgAttemptsMax = effectiveMax;
          _serverTelemetryEcgAttemptsUsed =
              math.max(_serverTelemetryEcgAttemptsUsed, attemptsUsed);
          if (latestResponse.telemetryEcgAttemptsUsed != null) {
            _hasAuthoritativeServerEcgQuota = true;
          }
          _serverEcgLimitReached = _serverEcgLimitReached || limitReached;
          _ecgLimitNotice = limitReached
              ? _buildLimitReachedNotice(hasAcceptedEcg: true)
              : null;
          _errorMessage = null;
          _isRetryable = false;
          if (isPoorOrUnreadable) {
            _ecgStatusText =
                "ECG recorded (${latestResponse.qualityDisplay}) ⚠️";
          } else {
            _ecgStatusText =
                "ECG recorded on server (v${latestResponse.intakeVersion}) ✓";
          }
        });
      } else {
        setState(() {
          _isEcgUploaded = false;
          _isEcgAnalyzing = false;
          _isLocalPersistenceFailed = true;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _latestEcgResponse = latestResponse;
          _errorMessage =
              "ECG confirmed on server (v${latestResponse.intakeVersion}), but local secure vault save failed.";
          _ecgStatusText = "Server OK, local save failed ⚠️";
        });
      }
      _checkAndTriggerActiveCtaFeedback();
    } on AegisConflictException catch (conflict) {
      if (conflict.isEcgInFlight &&
          pendingOp != null &&
          capturedPatientId != null) {
        final updated = pendingOp.copyWith(
          status: 'in_flight',
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          lastError: conflict.message,
          errorCode: 'ecg_in_flight',
        );
        _pendingEcgOp = updated;
        await vault.savePendingEcgOperation(
          updated,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      }
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _serverEcgInProgress = conflict.isEcgInFlight;
        _isRetryable = false;
        _ecgStatusText = conflict.isEcgInFlight
            ? "ECG analysis in progress on server..."
            : "Conflict (409)";
        _errorMessage = conflict.isEcgInFlight
            ? "Server Vision ECG analysis is still in progress (${conflict.message}). Do not re-upload yet."
            : "ECG status conflict (409): ${conflict.message}";
      });
    } on AegisForbiddenException catch (e) {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = false;
        _errorMessage = "Access denied (403): ${e.message}";
      });
    } on AegisAuthException {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = false;
        _errorMessage =
            "Authentication failed (401). Please pair your device.";
      });
    } on AegisNetworkException catch (e) {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _ecgStatusText = "Offline — ECG status unknown";
        _errorMessage =
            "Network error while checking ECG status: ${e.message}. No automatic retry performed.";
      });
    } on AegisTimeoutException catch (e) {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _ecgStatusText = "Timeout — ECG status unknown";
        _errorMessage =
            "Timed out checking ECG status: ${e.message}. No automatic retry performed.";
      });
    } on AegisApiException catch (e) {
      if (!mounted) return;
      _stopEcgPulse();
      if (e.statusCode == 404) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _serverEcgInProgress = false;
          _isRetryable = _selectedImageFile != null && !_isEcgMismatchBlocked;
          _ecgStatusText = "ECG status unknown on server";
          _errorMessage =
              "No completed ECG found on server yet (404). Analysis may still be running or the upload did not reach the server; no automatic retry performed.";
        });
      } else {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _serverEcgInProgress = false;
          _errorMessage =
              "Could not verify ECG status on server: ${e.message}.";
        });
      }
    } catch (e) {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _serverEcgInProgress = false;
        _errorMessage = "ECG status check error: $e";
      });
    }
  }

  @visibleForTesting
  Future<void> checkEcgStatusFromServerForTesting() =>
      _checkEcgStatusFromServer();

  @visibleForTesting
  Future<void> processSelectedEcgFileForTesting(XFile image) =>
      _processSelectedEcgFile(image);

  Future<void> _recoverLatestEcg() async {
    if (_isEcgAnalyzing) return;

    _startEcgPulse();
    setState(() {
      _isEcgAnalyzing = true;
      _ecgStatusText = "Recovering latest ECG from server...";
      _errorMessage = null;
    });

    try {
      final client = widget.apiClient ?? context.read<AegisApiClient>();
      final vault = context.read<VaultService>();
      final capturedPatientId = vault.activePatientId;
      final capturedEpoch = vault.sessionEpoch;

      final latestResponse = await client.getLatestEcg();

      if (!mounted) return;
      _stopEcgPulse();
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage = "Patient session changed during recovery.";
          _isLocalPersistenceFailed = false;
        });
        return;
      }

      final bool saved = await vault.recordEcgIntake(
        response: latestResponse,
        localFilename: _selectedImageFile?.name,
      );

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage = "Patient session changed during storage save.";
          _isLocalPersistenceFailed = false;
        });
        return;
      }

      if (saved) {
        final bool isPoorOrUnreadable =
            latestResponse.isUnreadable || latestResponse.isPoorQuality;
        setState(() {
          _isEcgUploaded = true;
          _isEcgAnalyzing = false;
          _isEcgInvalidOrRejected = isPoorOrUnreadable;
          _isLocalPersistenceFailed = false;
          _latestEcgResponse = latestResponse;
          _errorMessage = null;
          _isRetryable = false;
          if (isPoorOrUnreadable) {
            _ecgStatusText =
                "ECG recorded (${latestResponse.qualityDisplay}) ⚠️";
          } else {
            _ecgStatusText =
                "ECG recorded on server (v${latestResponse.intakeVersion}) ✓";
          }
        });
      } else {
        setState(() {
          _isEcgUploaded = false;
          _isEcgAnalyzing = false;
          _isLocalPersistenceFailed = true;
          _latestEcgResponse = latestResponse;
          _errorMessage =
              "Local secure vault save failed again. Please check device storage.";
          _ecgStatusText = "Server OK, local save failed ⚠️";
        });
      }
      _checkAndTriggerActiveCtaFeedback();
    } on AegisForbiddenException catch (e) {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _errorMessage = "Access denied (403): ${e.message}";
        _isLocalPersistenceFailed = false;
      });
    } on AegisAuthException {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _errorMessage =
            "Authentication failed (401). Please pair your device.";
        _isLocalPersistenceFailed = false;
      });
    } on AegisNetworkException catch (e) {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _errorMessage = "Network connection failed: ${e.message}";
      });
    } catch (e) {
      if (!mounted) return;
      _stopEcgPulse();
      setState(() {
        _isEcgAnalyzing = false;
        _errorMessage = "Recovery error: $e";
      });
    }
  }

  void _handleBackNavigation() {
    if (widget.onBack != null) {
      widget.onBack!();
      return;
    }
    Navigator.of(context).maybePop();
  }

  double _computeShakeOffset(AnimationController controller) {
    if (!controller.isAnimating && controller.value == 0.0) return 0.0;
    final double t = controller.value;
    return math.sin(t * math.pi * 3.0) * 4.0 * (1.0 - t);
  }

  double _computeCtaScale() {
    if (!_ctaScaleController.isAnimating && _ctaScaleController.value == 0.0) {
      return 1.0;
    }
    final double t = _ctaScaleController.value;
    return 1.0 + 0.02 * math.sin(t * math.pi);
  }

  String? _resolveBpValidationError({
    required String sysText,
    required String diaText,
    required int? rawSys,
    required int? rawDia,
    required bool bpValid,
    required bool showEmptyCommand,
  }) {
    if (bpValid) return null;
    final bool sysHasText = sysText.isNotEmpty;
    final bool diaHasText = diaText.isNotEmpty;

    if (sysHasText && rawSys == null) {
      return 'SYS must be a valid integer (40–300 mmHg)';
    }
    if (diaHasText && rawDia == null) {
      return 'DIA must be a valid integer (20–200 mmHg)';
    }
    if (rawSys != null && (rawSys < 40 || rawSys > 300)) {
      return 'SYS must be 40–300 mmHg';
    }
    if (rawDia != null && (rawDia < 20 || rawDia > 200)) {
      return 'DIA must be 20–200 mmHg';
    }
    if (rawSys != null && rawDia != null && rawSys <= rawDia) {
      return 'SYS must be greater than DIA';
    }
    if (showEmptyCommand) {
      return 'ENTER SYS / DIA';
    }
    return null;
  }

  String? _resolvePulseSpo2ValidationError({
    required String pulseText,
    required String spo2Text,
    required int? rawPulse,
    required int? rawSpo2,
    required bool pulseValid,
    required bool spo2Valid,
    required bool showEmptyCommand,
  }) {
    if (pulseValid && spo2Valid) return null;
    if (pulseText.isNotEmpty && rawPulse == null) {
      return 'Pulse must be a valid integer (20–300 bpm)';
    }
    if (rawPulse != null && !pulseValid) {
      return 'Pulse must be 20–300 bpm';
    }
    if (spo2Text.isNotEmpty && rawSpo2 == null) {
      return 'SpO2 must be a valid integer (50–100%)';
    }
    if (rawSpo2 != null && !spo2Valid) {
      return 'SpO2 must be 50–100%';
    }
    if (showEmptyCommand) {
      return 'ENTER OR SYNC';
    }
    return null;
  }

  @override
  Widget build(BuildContext context) {
    final String sysText = _systolicController.text.trim();
    final String diaText = _diastolicController.text.trim();
    final String pulseText = _pulseController.text.trim();
    final String spo2Text = _spo2Controller.text.trim();

    final int? rawSys = int.tryParse(sysText);
    final int? rawDia = int.tryParse(diaText);
    final int? rawPulse = int.tryParse(pulseText);
    final int? rawSpo2 = int.tryParse(spo2Text);

    final bool bpValid =
        SmartWatchImportScreen.isValidBloodPressure(rawSys, rawDia);
    final bool pulseValid = SmartWatchImportScreen.isValidPulse(rawPulse);
    final bool spo2Valid = SmartWatchImportScreen.isValidSpo2(rawSpo2);
    final bool allVitalsComplete = bpValid && pulseValid && spo2Valid;

    final String? bpErrorHint = _resolveBpValidationError(
      sysText: sysText,
      diaText: diaText,
      rawSys: rawSys,
      rawDia: rawDia,
      bpValid: bpValid,
      showEmptyCommand: _bpErrorHighlighted || _missingFieldsHighlighted,
    );

    final String? pulseSpo2ErrorHint = _resolvePulseSpo2ValidationError(
      pulseText: pulseText,
      spo2Text: spo2Text,
      rawPulse: rawPulse,
      rawSpo2: rawSpo2,
      pulseValid: pulseValid,
      spo2Valid: spo2Valid,
      showEmptyCommand:
          _pulseSpo2ErrorHighlighted || _missingFieldsHighlighted,
    );

    final bool isBusy = _isEcgAnalyzing || _isSaving;
    final bool isCtaActive = allVitalsComplete && !isBusy;
    final String ctaLabel = _isEcgAnalyzing
        ? 'ANALYZING ECG...'
        : (_isSaving
            ? 'SAVING VITALS...'
            : (allVitalsComplete ? 'CONTINUE' : 'COMPLETE ALL VITALS'));

    return Scaffold(
      backgroundColor: BaselineVitalsDesignTokens.bgPrimary,
      body: SafeArea(
        child: SingleChildScrollView(
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              // HEADER: Left arrow_back (text_secondary) + Centered AEGIS // CALIBRATION (monospace 11sp)
              Row(
                children: [
                  InkWell(
                    key: const Key('baseline_vitals_back_button'),
                    borderRadius: BorderRadius.circular(10),
                    onTap: isBusy ? null : _handleBackNavigation,
                    child: Container(
                      width: 34,
                      height: 34,
                      alignment: Alignment.center,
                      decoration: BoxDecoration(
                        color: BaselineVitalsDesignTokens.surfaceCard,
                        borderRadius: BorderRadius.circular(10),
                        border: Border.all(
                          color: BaselineVitalsDesignTokens.borderDefault,
                          width: 1,
                        ),
                      ),
                      child: const Icon(
                        Icons.arrow_back,
                        size: 17,
                        color: BaselineVitalsDesignTokens.textSecondary,
                      ),
                    ),
                  ),
                  const Expanded(
                    child: Center(
                      child: Text(
                        'AEGIS // CALIBRATION',
                        key: Key('baseline_vitals_header_label'),
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontFamily: 'Courier',
                          color: BaselineVitalsDesignTokens.textSecondary,
                          fontSize: 11,
                          fontWeight: FontWeight.w600,
                          letterSpacing: 1.2,
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 34),
                ],
              ),
              const SizedBox(height: 10),

              // SCREEN TITLE: Baseline Vitals (32 sp, weight 400, white, left-aligned)
              const Text(
                'Baseline Vitals',
                key: Key('baseline_vitals_title'),
                textAlign: TextAlign.left,
                style: TextStyle(
                  color: BaselineVitalsDesignTokens.textPrimary,
                  fontSize: 32,
                  fontWeight: FontWeight.w400,
                  height: 1.08,
                ),
              ),
              const SizedBox(height: 12),

              // CARD 1: BLOOD PRESSURE (mmHg)
              KeyedSubtree(
                key: _bpCardScrollKey,
                child: _buildBloodPressureCard(
                  bpValid: bpValid,
                  bpErrorHint: bpErrorHint,
                  isBusy: isBusy,
                ),
              ),
              const SizedBox(height: 10),

              // CARD 2: PULSE & SpO2
              KeyedSubtree(
                key: _pulseSpo2CardScrollKey,
                child: _buildPulseSpo2Card(
                  pulseValid: pulseValid,
                  spo2Valid: spo2Valid,
                  pulseError: (!pulseValid &&
                      (_pulseSpo2ErrorHighlighted ||
                          _missingFieldsHighlighted ||
                          pulseText.isNotEmpty)),
                  spo2Error: (!spo2Valid &&
                      (_pulseSpo2ErrorHighlighted ||
                          _missingFieldsHighlighted ||
                          spo2Text.isNotEmpty)),
                  pulseSpo2ErrorHint: pulseSpo2ErrorHint,
                  isBusy: isBusy,
                ),
              ),
              const SizedBox(height: 10),

              // CARD 3: Upload ECG (Lead I)
              KeyedSubtree(
                key: _ecgCardScrollKey,
                child: _buildEcgUploadCard(isBusy: isBusy),
              ),

              const SizedBox(height: 16),

              // BOTTOM CAPSULE CTA (54 px height, 27 px radius, interactive in all non-saving states)
              AnimatedBuilder(
                animation: Listenable.merge([
                  _ctaScaleController,
                  _ecgPulseController,
                ]),
                builder: (context, _) {
                  final double scale = _computeCtaScale();
                  final double ecgPulse = _ecgPulseController.value;
                  return Transform.scale(
                    scale: scale,
                    child: AnimatedContainer(
                      duration: const Duration(milliseconds: 350),
                      curve: Curves.easeOutCubic,
                      width: double.infinity,
                      height: 54,
                      decoration: BoxDecoration(
                        borderRadius: BorderRadius.circular(27),
                        boxShadow: isCtaActive
                            ? [
                                BoxShadow(
                                  color: BaselineVitalsDesignTokens.accentCyan
                                      .withValues(alpha: 0.45),
                                  blurRadius: 18,
                                  spreadRadius: 1,
                                ),
                              ]
                            : const [],
                      ),
                      child: ElevatedButton(
                        key: const Key('telemetry_save_button'),
                        style: ElevatedButton.styleFrom(
                          backgroundColor: isCtaActive
                              ? BaselineVitalsDesignTokens.accentCyan
                              : BaselineVitalsDesignTokens.surfaceInput,
                          foregroundColor: isCtaActive
                              ? BaselineVitalsDesignTokens.bgPrimary
                              : BaselineVitalsDesignTokens.textMuted,
                          disabledBackgroundColor:
                              BaselineVitalsDesignTokens.surfaceInput,
                          disabledForegroundColor:
                              BaselineVitalsDesignTokens.textMuted,
                          elevation: 0,
                          minimumSize: const Size(double.infinity, 54),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(27),
                            side: BorderSide(
                              color: isCtaActive
                                  ? BaselineVitalsDesignTokens.accentCyan
                                  : (_isEcgAnalyzing && allVitalsComplete
                                      ? BaselineVitalsDesignTokens.borderAccent
                                      : BaselineVitalsDesignTokens
                                          .borderDefault),
                              width: 1,
                            ),
                          ),
                        ),
                        onPressed: (_isSaving ||
                                (_isEcgAnalyzing && !allVitalsComplete))
                            ? null
                            : _handleMainCtaPressed,
                        child: AnimatedSwitcher(
                          duration: const Duration(milliseconds: 180),
                          child: _isEcgAnalyzing || _isSaving
                              ? Row(
                                  key: ValueKey<String>(ctaLabel),
                                  mainAxisAlignment: MainAxisAlignment.center,
                                  children: [
                                    const SizedBox(
                                      width: 16,
                                      height: 16,
                                      child: CircularProgressIndicator(
                                        strokeWidth: 2,
                                        color: BaselineVitalsDesignTokens
                                            .accentCyan,
                                      ),
                                    ),
                                    const SizedBox(width: 10),
                                    Flexible(
                                      child: Text(
                                        ctaLabel,
                                        overflow: TextOverflow.ellipsis,
                                        style: TextStyle(
                                          color: Color.lerp(
                                            BaselineVitalsDesignTokens
                                                .textSecondary,
                                            BaselineVitalsDesignTokens
                                                .accentCyan,
                                            0.25 + 0.45 * ecgPulse,
                                          ),
                                          fontSize: 14.5,
                                          fontWeight: FontWeight.w600,
                                          letterSpacing: 1.0,
                                        ),
                                      ),
                                    ),
                                  ],
                                )
                              : Text(
                                  ctaLabel,
                                  key: ValueKey<String>(ctaLabel),
                                  overflow: TextOverflow.ellipsis,
                                  style: TextStyle(
                                    color: isCtaActive
                                        ? BaselineVitalsDesignTokens.bgPrimary
                                        : BaselineVitalsDesignTokens.textMuted,
                                    fontSize: 15,
                                    fontWeight: FontWeight.w600,
                                    letterSpacing: 1.0,
                                  ),
                                ),
                        ),
                      ),
                    ),
                  );
                },
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildBloodPressureCard({
    required bool bpValid,
    required String? bpErrorHint,
    required bool isBusy,
  }) {
    final bool hasError = bpErrorHint != null || _bpErrorHighlighted;
    final Color borderColor = _isBpErrorFlashActive
        ? BaselineVitalsDesignTokens.errorRed
        : (hasError
            ? BaselineVitalsDesignTokens.errorPersistent
            : BaselineVitalsDesignTokens.borderDefault);

    final bool sysFocused = _sysFocusNode.hasFocus;
    final bool diaFocused = _diaFocusNode.hasFocus;

    return AnimatedBuilder(
      animation: _bpShakeController,
      builder: (context, child) {
        return Transform.translate(
          offset: Offset(_computeShakeOffset(_bpShakeController), 0),
          child: child,
        );
      },
      child: AnimatedContainer(
        key: const Key('baseline_bp_card'),
        duration: const Duration(milliseconds: 150),
        curve: Curves.easeOutCubic,
        padding: const EdgeInsets.all(16),
        decoration: BoxDecoration(
          color: BaselineVitalsDesignTokens.surfaceCard,
          borderRadius: BorderRadius.circular(14),
          border: Border.all(
            color: borderColor,
            width: _isBpErrorFlashActive ? 1.5 : 1.0,
          ),
          boxShadow: _isBpErrorFlashActive
              ? [
                  BoxShadow(
                    color: BaselineVitalsDesignTokens.errorRed
                        .withValues(alpha: 0.40),
                    blurRadius: 14,
                  ),
                ]
              : const [],
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                const Flexible(
                  child: Text(
                    'BLOOD PRESSURE (mmHg)',
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      color: BaselineVitalsDesignTokens.textSecondary,
                      fontSize: 11,
                      fontWeight: FontWeight.w600,
                      letterSpacing: 1.1,
                    ),
                  ),
                ),
                if (bpErrorHint != null) ...[
                  const SizedBox(width: 8),
                  Flexible(
                    child: Text(
                      bpErrorHint,
                      key: const Key('baseline_bp_error_hint'),
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        color: BaselineVitalsDesignTokens.errorRed,
                        fontSize: 10.5,
                        fontWeight: FontWeight.w700,
                        letterSpacing: 0.6,
                      ),
                    ),
                  ),
                ],
              ],
            ),
            const SizedBox(height: 10),
            Row(
              crossAxisAlignment: CrossAxisAlignment.center,
              children: [
                // TextField index 0: SYS
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      TextFormField(
                        key: const Key('baseline_sys_input'),
                        controller: _systolicController,
                        focusNode: _sysFocusNode,
                        keyboardType: TextInputType.number,
                        enabled: !isBusy,
                        style: const TextStyle(
                          color: BaselineVitalsDesignTokens.textPrimary,
                          fontSize: 36,
                          fontWeight: FontWeight.w400,
                          height: 1.1,
                        ),
                        decoration: const InputDecoration(
                          hintText: '125',
                          hintStyle: TextStyle(
                            color: BaselineVitalsDesignTokens.textMuted,
                            fontSize: 36,
                            fontWeight: FontWeight.w300,
                          ),
                          isDense: true,
                          contentPadding: EdgeInsets.symmetric(vertical: 2),
                          border: InputBorder.none,
                          enabledBorder: InputBorder.none,
                          focusedBorder: InputBorder.none,
                          disabledBorder: InputBorder.none,
                        ),
                      ),
                      const SizedBox(height: 4),
                      Text(
                        'SYS',
                        style: TextStyle(
                          color: sysFocused
                              ? BaselineVitalsDesignTokens.accentCyan
                              : BaselineVitalsDesignTokens.textSecondary,
                          fontSize: 11,
                          fontWeight: FontWeight.w600,
                          letterSpacing: 1.1,
                        ),
                      ),
                    ],
                  ),
                ),
                const Padding(
                  padding: EdgeInsets.symmetric(horizontal: 14, vertical: 8),
                  child: Text(
                    '/',
                    style: TextStyle(
                      color: BaselineVitalsDesignTokens.textMuted,
                      fontSize: 28,
                      fontWeight: FontWeight.w300,
                    ),
                  ),
                ),
                // TextField index 1: DIA
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      TextFormField(
                        key: const Key('baseline_dia_input'),
                        controller: _diastolicController,
                        focusNode: _diaFocusNode,
                        keyboardType: TextInputType.number,
                        enabled: !isBusy,
                        style: const TextStyle(
                          color: BaselineVitalsDesignTokens.textPrimary,
                          fontSize: 36,
                          fontWeight: FontWeight.w400,
                          height: 1.1,
                        ),
                        decoration: const InputDecoration(
                          hintText: '75',
                          hintStyle: TextStyle(
                            color: BaselineVitalsDesignTokens.textMuted,
                            fontSize: 36,
                            fontWeight: FontWeight.w300,
                          ),
                          isDense: true,
                          contentPadding: EdgeInsets.symmetric(vertical: 2),
                          border: InputBorder.none,
                          enabledBorder: InputBorder.none,
                          focusedBorder: InputBorder.none,
                          disabledBorder: InputBorder.none,
                        ),
                      ),
                      const SizedBox(height: 4),
                      Text(
                        'DIA',
                        style: TextStyle(
                          color: diaFocused
                              ? BaselineVitalsDesignTokens.accentCyan
                              : BaselineVitalsDesignTokens.textSecondary,
                          fontSize: 11,
                          fontWeight: FontWeight.w600,
                          letterSpacing: 1.1,
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
            const SizedBox(height: 10),
            // Split bottom focus indicator (Left half = SYS, Right half = DIA)
            SizedBox(
              key: const Key('baseline_bp_focus_indicator'),
              height: 4,
              child: Stack(
                alignment: Alignment.centerLeft,
                children: [
                  Container(
                    width: double.infinity,
                    height: 1.5,
                    color: BaselineVitalsDesignTokens.borderDefault,
                  ),
                  AnimatedAlign(
                    duration: const Duration(milliseconds: 220),
                    curve: Curves.easeOutCubic,
                    alignment: diaFocused
                        ? Alignment.centerRight
                        : Alignment.centerLeft,
                    child: FractionallySizedBox(
                      widthFactor: 0.5,
                      child: AnimatedContainer(
                        duration: const Duration(milliseconds: 180),
                        height: 2,
                        decoration: BoxDecoration(
                          color: (sysFocused || diaFocused)
                              ? BaselineVitalsDesignTokens.accentCyan
                              : (_isBpErrorFlashActive
                                  ? BaselineVitalsDesignTokens.errorRed
                                  : Colors.transparent),
                          boxShadow: (sysFocused || diaFocused)
                              ? [
                                  BoxShadow(
                                    color: BaselineVitalsDesignTokens.accentCyan
                                        .withValues(alpha: 0.45),
                                    blurRadius: 12,
                                    offset: const Offset(0, 2),
                                  ),
                                ]
                              : const [],
                        ),
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildPulseSpo2Card({
    required bool pulseValid,
    required bool spo2Valid,
    required bool pulseError,
    required bool spo2Error,
    required String? pulseSpo2ErrorHint,
    required bool isBusy,
  }) {
    final bool hasCardError =
        pulseSpo2ErrorHint != null || _pulseSpo2ErrorHighlighted;
    final Color cardBorderColor = _isPulseSpo2ErrorFlashActive
        ? BaselineVitalsDesignTokens.errorRed
        : (hasCardError
            ? BaselineVitalsDesignTokens.errorPersistent
            : BaselineVitalsDesignTokens.borderAccent);

    final bool pulseFocused = _pulseFocusNode.hasFocus;
    final bool spo2Focused = _spo2FocusNode.hasFocus;

    final Color pulseCellBorder = pulseError
        ? (_isPulseSpo2ErrorFlashActive
            ? BaselineVitalsDesignTokens.errorRed
            : BaselineVitalsDesignTokens.errorPersistent)
        : ((pulseFocused ||
                _isWatchSyncedFlashActive ||
                isPulseCurrentlyAutoFilled)
            ? BaselineVitalsDesignTokens.accentCyan
            : BaselineVitalsDesignTokens.borderDefault);

    final Color spo2CellBorder = spo2Error
        ? (_isPulseSpo2ErrorFlashActive
            ? BaselineVitalsDesignTokens.errorRed
            : BaselineVitalsDesignTokens.errorPersistent)
        : ((spo2Focused ||
                _isWatchSyncedFlashActive ||
                isSpo2CurrentlyAutoFilled)
            ? BaselineVitalsDesignTokens.accentCyan
            : BaselineVitalsDesignTokens.borderDefault);

    return AnimatedBuilder(
      animation: _pulseSpo2ShakeController,
      builder: (context, child) {
        return Transform.translate(
          offset: Offset(_computeShakeOffset(_pulseSpo2ShakeController), 0),
          child: child,
        );
      },
      child: AnimatedContainer(
        key: const Key('baseline_pulse_spo2_card'),
        duration: const Duration(milliseconds: 150),
        curve: Curves.easeOutCubic,
        padding: const EdgeInsets.all(16),
        decoration: BoxDecoration(
          color: BaselineVitalsDesignTokens.surfaceCard,
          borderRadius: BorderRadius.circular(14),
          border: Border.all(
            color: cardBorderColor,
            width: _isPulseSpo2ErrorFlashActive ? 1.5 : 1.0,
          ),
          boxShadow: _isPulseSpo2ErrorFlashActive
              ? [
                  BoxShadow(
                    color: BaselineVitalsDesignTokens.errorRed
                        .withValues(alpha: 0.40),
                    blurRadius: 14,
                  ),
                ]
              : const [],
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Expanded(
                  child: Text(
                    'PULSE & SpO2',
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      color: BaselineVitalsDesignTokens.textSecondary,
                      fontSize: 11,
                      fontWeight: FontWeight.w600,
                      letterSpacing: 1.1,
                    ),
                  ),
                ),
                const SizedBox(width: 8),
                Flexible(
                  child: InkWell(
                    key: const Key('baseline_autofill_watch_button'),
                    borderRadius: BorderRadius.circular(20),
                    onTap: (isBusy || _isAutoFillingWatch)
                        ? null
                        : autoFillFromWatch,
                    child: Container(
                      padding: const EdgeInsets.symmetric(
                        horizontal: 10,
                        vertical: 5,
                      ),
                      decoration: BoxDecoration(
                        color: const Color(0x192CE8F5),
                        borderRadius: BorderRadius.circular(20),
                        border: Border.all(
                          color: BaselineVitalsDesignTokens.accentCyan,
                          width: 1,
                        ),
                      ),
                      child: Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          if (_isAutoFillingWatch)
                            const SizedBox(
                              width: 12,
                              height: 12,
                              child: CircularProgressIndicator(
                                strokeWidth: 1.8,
                                color: BaselineVitalsDesignTokens.accentCyan,
                              ),
                            )
                          else
                            const Icon(
                              Icons.watch_outlined,
                              size: 13,
                              color: BaselineVitalsDesignTokens.accentCyan,
                            ),
                          const SizedBox(width: 6),
                          Flexible(
                            child: Text(
                              _isAutoFillingWatch ? 'SYNCING...' : 'SYNC WATCH',
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(
                                color: BaselineVitalsDesignTokens.accentCyan,
                                fontSize: 10.5,
                                fontWeight: FontWeight.w700,
                                letterSpacing: 0.7,
                              ),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                ),
              ],
            ),
            if (pulseSpo2ErrorHint != null) ...[
              const SizedBox(height: 6),
              Text(
                pulseSpo2ErrorHint,
                key: const Key('baseline_pulse_spo2_error_hint'),
                style: const TextStyle(
                  color: BaselineVitalsDesignTokens.errorRed,
                  fontSize: 10.5,
                  fontWeight: FontWeight.w700,
                  letterSpacing: 0.6,
                ),
              ),
            ],
            const SizedBox(height: 10),
            Row(
              children: [
                // TextField index 2: PULSE (bpm)
                Expanded(
                  child: AnimatedContainer(
                    key: const Key('baseline_pulse_cell'),
                    duration: const Duration(milliseconds: 180),
                    padding: const EdgeInsets.symmetric(
                      horizontal: 12,
                      vertical: 10,
                    ),
                    decoration: BoxDecoration(
                      color: BaselineVitalsDesignTokens.surfaceInput,
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                        color: pulseCellBorder,
                        width: (pulseFocused || _isWatchSyncedFlashActive)
                            ? 1.3
                            : 1.0,
                      ),
                      boxShadow: _isWatchSyncedFlashActive
                          ? [
                              BoxShadow(
                                color: BaselineVitalsDesignTokens.accentCyan
                                    .withValues(alpha: 0.35),
                                blurRadius: 10,
                              ),
                            ]
                          : const [],
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          mainAxisAlignment: MainAxisAlignment.spaceBetween,
                          children: [
                            const Flexible(
                              child: Text(
                                'PULSE',
                                overflow: TextOverflow.ellipsis,
                                style: TextStyle(
                                  color:
                                      BaselineVitalsDesignTokens.textSecondary,
                                  fontSize: 10,
                                  fontWeight: FontWeight.w600,
                                  letterSpacing: 1.0,
                                ),
                              ),
                            ),
                            if (isPulseCurrentlyAutoFilled) ...[
                              const SizedBox(width: 4),
                              const Text(
                                'MEDIAN • bpm',
                                style: TextStyle(
                                  color: BaselineVitalsDesignTokens.accentCyan,
                                  fontSize: 9.5,
                                  fontWeight: FontWeight.w600,
                                ),
                              ),
                            ],
                          ],
                        ),
                        const SizedBox(height: 4),
                        Row(
                          crossAxisAlignment: CrossAxisAlignment.baseline,
                          textBaseline: TextBaseline.alphabetic,
                          children: [
                            Expanded(
                              child: TextFormField(
                                key: const Key('baseline_pulse_input'),
                                controller: _pulseController,
                                focusNode: _pulseFocusNode,
                                keyboardType: TextInputType.number,
                                enabled: !isBusy && !_isAutoFillingWatch,
                                style: const TextStyle(
                                  color: BaselineVitalsDesignTokens.textPrimary,
                                  fontSize: 30,
                                  fontWeight: FontWeight.w400,
                                  height: 1.05,
                                ),
                                decoration: const InputDecoration(
                                  hintText: '61',
                                  hintStyle: TextStyle(
                                    color: BaselineVitalsDesignTokens.textMuted,
                                    fontSize: 30,
                                    fontWeight: FontWeight.w300,
                                  ),
                                  isDense: true,
                                  contentPadding:
                                      EdgeInsets.symmetric(vertical: 2),
                                  border: InputBorder.none,
                                  enabledBorder: InputBorder.none,
                                  focusedBorder: InputBorder.none,
                                ),
                              ),
                            ),
                            const SizedBox(width: 4),
                            const Text(
                              'bpm',
                              style: TextStyle(
                                color: BaselineVitalsDesignTokens.textSecondary,
                                fontSize: 12,
                                fontWeight: FontWeight.w500,
                              ),
                            ),
                          ],
                        ),
                      ],
                    ),
                  ),
                ),
                const SizedBox(width: 12),
                // TextField index 3: SpO2 (%)
                Expanded(
                  child: AnimatedContainer(
                    key: const Key('baseline_spo2_cell'),
                    duration: const Duration(milliseconds: 180),
                    padding: const EdgeInsets.symmetric(
                      horizontal: 12,
                      vertical: 10,
                    ),
                    decoration: BoxDecoration(
                      color: BaselineVitalsDesignTokens.surfaceInput,
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                        color: spo2CellBorder,
                        width: (spo2Focused || _isWatchSyncedFlashActive)
                            ? 1.3
                            : 1.0,
                      ),
                      boxShadow: _isWatchSyncedFlashActive
                          ? [
                              BoxShadow(
                                color: BaselineVitalsDesignTokens.accentCyan
                                    .withValues(alpha: 0.35),
                                blurRadius: 10,
                              ),
                            ]
                          : const [],
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          mainAxisAlignment: MainAxisAlignment.spaceBetween,
                          children: [
                            const Flexible(
                              child: Text(
                                'SpO2',
                                overflow: TextOverflow.ellipsis,
                                style: TextStyle(
                                  color:
                                      BaselineVitalsDesignTokens.textSecondary,
                                  fontSize: 10,
                                  fontWeight: FontWeight.w600,
                                  letterSpacing: 1.0,
                                ),
                              ),
                            ),
                            if (isSpo2CurrentlyAutoFilled) ...[
                              const SizedBox(width: 4),
                              const Text(
                                'MEDIAN • %',
                                style: TextStyle(
                                  color: BaselineVitalsDesignTokens.accentCyan,
                                  fontSize: 9.5,
                                  fontWeight: FontWeight.w600,
                                ),
                              ),
                            ],
                          ],
                        ),
                        const SizedBox(height: 4),
                        Row(
                          crossAxisAlignment: CrossAxisAlignment.baseline,
                          textBaseline: TextBaseline.alphabetic,
                          children: [
                            Expanded(
                              child: TextFormField(
                                key: const Key('baseline_spo2_input'),
                                controller: _spo2Controller,
                                focusNode: _spo2FocusNode,
                                keyboardType: TextInputType.number,
                                enabled: !isBusy && !_isAutoFillingWatch,
                                style: const TextStyle(
                                  color: BaselineVitalsDesignTokens.textPrimary,
                                  fontSize: 30,
                                  fontWeight: FontWeight.w400,
                                  height: 1.05,
                                ),
                                decoration: const InputDecoration(
                                  hintText: '99',
                                  hintStyle: TextStyle(
                                    color: BaselineVitalsDesignTokens.textMuted,
                                    fontSize: 30,
                                    fontWeight: FontWeight.w300,
                                  ),
                                  isDense: true,
                                  contentPadding:
                                      EdgeInsets.symmetric(vertical: 2),
                                  border: InputBorder.none,
                                  enabledBorder: InputBorder.none,
                                  focusedBorder: InputBorder.none,
                                ),
                              ),
                            ),
                            const SizedBox(width: 4),
                            const Text(
                              '%',
                              style: TextStyle(
                                color: BaselineVitalsDesignTokens.textSecondary,
                                fontSize: 12,
                                fontWeight: FontWeight.w500,
                              ),
                            ),
                          ],
                        ),
                      ],
                    ),
                  ),
                ),
              ],
            ),
            if (_watchStatusMessage != null) ...[
              const SizedBox(height: 8),
              Container(
                key: const Key('baseline_watch_status_text'),
                width: double.infinity,
                padding:
                    const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
                decoration: BoxDecoration(
                  color: BaselineVitalsDesignTokens.surfaceInput,
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(
                    color: _watchStatusIsError
                        ? BaselineVitalsDesignTokens.errorRed
                        : BaselineVitalsDesignTokens.borderAccent,
                    width: 1,
                  ),
                ),
                child: Text(
                  _watchStatusMessage!,
                  style: TextStyle(
                    color: _watchStatusIsError
                        ? BaselineVitalsDesignTokens.errorRed
                        : BaselineVitalsDesignTokens.textSecondary,
                    fontSize: 11,
                    height: 1.25,
                  ),
                ),
              ),
            ],
          ],
        ),
      ),
    );
  }

  Widget _buildEcgUploadCard({required bool isBusy}) {
    final BaselineEcgStatus ecgStatus = currentEcgStatus;
    final bool isVerified = ecgStatus == BaselineEcgStatus.verified;
    final bool isAnalyzing = ecgStatus == BaselineEcgStatus.analyzing;
    final bool isInvalid = ecgStatus == BaselineEcgStatus.invalid;

    final String primaryTitle;
    switch (ecgStatus) {
      case BaselineEcgStatus.empty:
        primaryTitle = 'Upload ECG (Lead I)';
        break;
      case BaselineEcgStatus.analyzing:
        primaryTitle = 'Analyzing ECG...';
        break;
      case BaselineEcgStatus.verified:
        primaryTitle = 'ECG Verified';
        break;
      case BaselineEcgStatus.invalid:
        primaryTitle = 'Invalid ECG • Tap to retry';
        break;
    }

    return AnimatedBuilder(
      animation: Listenable.merge([
        _ecgShakeController,
        _ecgPulseController,
      ]),
      builder: (context, _) {
        final double shakeDx = _computeShakeOffset(_ecgShakeController);
        final double pulse = _ecgPulseController.value;

        final Color outerBorderColor = _isEcgInvalidFlashActive
            ? BaselineVitalsDesignTokens.errorRed
            : (_isEcgAnalyzingCyanHighlightActive
                ? BaselineVitalsDesignTokens.accentCyan
                : (isAnalyzing
                    ? Color.lerp(
                        BaselineVitalsDesignTokens.borderDashedEcg,
                        BaselineVitalsDesignTokens.accentCyan,
                        0.35 + 0.65 * pulse,
                      )!
                    : (isVerified
                        ? BaselineVitalsDesignTokens.borderAccent
                        : (isInvalid
                            ? BaselineVitalsDesignTokens.errorPersistent
                            : BaselineVitalsDesignTokens.borderDashedEcg))));

        final Color innerBorderColor = _isEcgInvalidFlashActive
            ? BaselineVitalsDesignTokens.errorRed
            : (_isEcgAnalyzingCyanHighlightActive
                ? BaselineVitalsDesignTokens.accentCyan
                : (isVerified
                    ? BaselineVitalsDesignTokens.borderAccent
                    : BaselineVitalsDesignTokens.borderDefault));

        final Color iconColor = (_isEcgInvalidFlashActive || isInvalid)
            ? BaselineVitalsDesignTokens.errorRed
            : BaselineVitalsDesignTokens.accentCyan;

        final VaultService? vaultForQuota = _observedVault;
        final int effectiveAttemptsUsed = vaultForQuota != null
            ? _computeEffectiveEcgAttemptsUsed(vaultForQuota)
            : _serverTelemetryEcgAttemptsUsed;
        final int remainingAttempts = vaultForQuota != null
            ? _remainingTelemetryEcgAttemptsForVault(vaultForQuota)
            : math.max(0, _serverTelemetryEcgAttemptsMax - effectiveAttemptsUsed);
        final bool showRemainingAttemptsIndicator =
            _hasAuthoritativeServerEcgQuota &&
                remainingAttempts > 0 &&
                _ecgLimitNotice == null;

        final bool hasExpandedDetails =
            _latestEcgResponse != null ||
                _errorMessage != null ||
                _ecgLimitNotice != null ||
                showRemainingAttemptsIndicator;
        final Widget innerCard = Container(
          padding: EdgeInsets.symmetric(
            horizontal: 16,
            vertical: hasExpandedDetails ? 12 : 18,
          ),
          decoration: BoxDecoration(
            color: BaselineVitalsDesignTokens.surfaceCard,
            borderRadius: BorderRadius.circular(12),
            border: Border.all(color: innerBorderColor, width: 1),
            boxShadow: _isEcgAnalyzingCyanHighlightActive
                ? [
                    BoxShadow(
                      color: BaselineVitalsDesignTokens.accentCyan
                          .withValues(alpha: 0.32),
                      blurRadius: 14,
                    ),
                  ]
                : const [],
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              InkWell(
                key: const Key('baseline_ecg_upload_button'),
                borderRadius: BorderRadius.circular(10),
                onTap: isAnalyzing ? null : _pickAndAnalyzeEcg,
                child: Row(
                  children: [
                    // Left: signature ECG waveform icon with glow
                    Container(
                      width: 34,
                      height: 34,
                      alignment: Alignment.center,
                      decoration: BoxDecoration(
                        color: BaselineVitalsDesignTokens.surfaceInput,
                        borderRadius: BorderRadius.circular(9),
                        border: Border.all(
                          color: iconColor.withValues(alpha: 0.45),
                          width: 1,
                        ),
                        boxShadow: [
                          BoxShadow(
                            color: iconColor.withValues(alpha: 0.28),
                            blurRadius: 10,
                          ),
                        ],
                      ),
                      child: Icon(
                        Icons.monitor_heart_outlined,
                        size: 18,
                        color: iconColor,
                      ),
                    ),
                    const SizedBox(width: 12),
                    // Center: primary state title + technical subtitle when present
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            primaryTitle,
                            key: const Key('baseline_ecg_primary_label'),
                            overflow: TextOverflow.ellipsis,
                            style: TextStyle(
                              color: isInvalid
                                  ? BaselineVitalsDesignTokens.errorRed
                                  : (isVerified
                                      ? BaselineVitalsDesignTokens.accentCyan
                                      : BaselineVitalsDesignTokens.textPrimary),
                              fontSize: 14,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                          if (_ecgStatusText != primaryTitle &&
                              _ecgStatusText != 'Upload ECG (Lead I)' &&
                              _ecgStatusText != 'Upload ECG image') ...[
                            const SizedBox(height: 2),
                            Text(
                              _ecgStatusText,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                color: isInvalid
                                    ? BaselineVitalsDesignTokens.warningAmber
                                    : BaselineVitalsDesignTokens.textSecondary,
                                fontSize: 11,
                              ),
                            ),
                          ],
                        ],
                      ),
                    ),
                    const SizedBox(width: 10),
                    // Right: status indicator / spinner / upload icon
                    if (isAnalyzing)
                      const SizedBox(
                        width: 18,
                        height: 18,
                        child: CircularProgressIndicator(
                          strokeWidth: 2,
                          color: BaselineVitalsDesignTokens.accentCyan,
                        ),
                      )
                    else if (isVerified)
                      Container(
                        key: const Key('baseline_ecg_verified_dot'),
                        width: 10,
                        height: 10,
                        decoration: BoxDecoration(
                          color: BaselineVitalsDesignTokens.accentCyan,
                          shape: BoxShape.circle,
                          boxShadow: [
                            BoxShadow(
                              color: BaselineVitalsDesignTokens.accentCyan
                                  .withValues(alpha: 0.65),
                              blurRadius: 8,
                              spreadRadius: 1,
                            ),
                          ],
                        ),
                      )
                    else if (isInvalid)
                      const Icon(
                        Icons.refresh_rounded,
                        size: 19,
                        color: BaselineVitalsDesignTokens.errorRed,
                      )
                    else
                      const Icon(
                        Icons.file_upload_outlined,
                        size: 19,
                        color: BaselineVitalsDesignTokens.textSecondary,
                      ),
                  ],
                ),
              ),

              // ECG DETAILS CARD (ONLY SERVER-CONFIRMED CLIENT-PERMITTED METADATA)
              if (_latestEcgResponse != null) ...[
                const SizedBox(height: 6),
                Container(
                  width: double.infinity,
                  padding:
                      const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
                  decoration: BoxDecoration(
                    color: BaselineVitalsDesignTokens.surfaceInput,
                    borderRadius: BorderRadius.circular(10),
                    border: Border.all(
                      color: _latestEcgResponse!.requiresVerification
                          ? BaselineVitalsDesignTokens.warningAmber
                          : BaselineVitalsDesignTokens.borderAccent,
                      width: 1,
                    ),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        children: [
                          Icon(
                            _latestEcgResponse!.requiresVerification
                                ? Icons.info_outline
                                : Icons.verified_outlined,
                            size: 14,
                            color: _latestEcgResponse!.requiresVerification
                                ? BaselineVitalsDesignTokens.warningAmber
                                : BaselineVitalsDesignTokens.accentCyan,
                          ),
                          const SizedBox(width: 6),
                          Expanded(
                            child: Text(
                              "ECG Intake Record (v${_latestEcgResponse!.intakeVersion})",
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(
                                color: BaselineVitalsDesignTokens.textPrimary,
                                fontWeight: FontWeight.w600,
                                fontSize: 12,
                              ),
                            ),
                          ),
                        ],
                      ),
                      const SizedBox(height: 2),
                      Text(
                        "• Type: ${_latestEcgResponse!.recordingTypeDisplay}",
                        style: const TextStyle(
                          color: BaselineVitalsDesignTokens.textSecondary,
                          fontSize: 11,
                          height: 1.15,
                        ),
                      ),
                      Text(
                        "• Technical Quality: ${_latestEcgResponse!.qualityDisplay}",
                        style: TextStyle(
                          color: _latestEcgResponse!.requiresVerification
                              ? BaselineVitalsDesignTokens.warningAmber
                              : BaselineVitalsDesignTokens.textSecondary,
                          fontSize: 11,
                          height: 1.15,
                        ),
                      ),
                      Text(
                        "• Server Upload Time: ${_latestEcgResponse!.createdAtUtc}",
                        style: const TextStyle(
                          color: BaselineVitalsDesignTokens.textMuted,
                          fontSize: 10,
                          height: 1.15,
                        ),
                      ),
                      Text(
                        "• Consilium Status: ${_latestEcgResponse!.primaryConsiliumConcluded ? 'Concluded' : 'Pending Consilium synthesis'}",
                        style: const TextStyle(
                          color: BaselineVitalsDesignTokens.textMuted,
                          fontSize: 10,
                          height: 1.15,
                        ),
                      ),
                      if (_latestEcgResponse!.requiresVerification) ...[
                        const SizedBox(height: 4),
                        Container(
                          padding: const EdgeInsets.all(6),
                          decoration: BoxDecoration(
                            color: const Color(0xFF2B2012),
                            borderRadius: BorderRadius.circular(6),
                          ),
                          child: Text(
                            "Low technical quality or noise detected. Analysis during consilium may be limited. Please verify or take a clearer recording.",
                            style: TextStyle(
                              color: Colors.amber.shade200,
                              fontSize: 10,
                              height: 1.15,
                            ),
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
              ],

              // AUTHORITATIVE TELEMETRY ECG REMAINING ATTEMPTS INDICATOR
              if (showRemainingAttemptsIndicator) ...[
                const SizedBox(height: 6),
                Align(
                  alignment: Alignment.centerLeft,
                  child: Text(
                    'ECG analysis attempts left: $remainingAttempts of $_serverTelemetryEcgAttemptsMax',
                    key: const Key('baseline_ecg_attempts_remaining_text'),
                    style: const TextStyle(
                      color: BaselineVitalsDesignTokens.textMuted,
                      fontSize: 10.5,
                      height: 1.2,
                    ),
                  ),
                ),
              ],

              // TELEMETRY ECG 3-ATTEMPT LIMIT NOTICE (NON-DESTRUCTIVE; PRESERVES ACCEPTED ECG)
              if (_ecgLimitNotice != null) ...[
                const SizedBox(height: 6),
                Align(
                  alignment: Alignment.centerLeft,
                  child: Text(
                    _ecgLimitNotice!,
                    key: const Key('baseline_ecg_limit_notice'),
                    style: const TextStyle(
                      color: BaselineVitalsDesignTokens.warningAmber,
                      fontSize: 11,
                      height: 1.2,
                    ),
                  ),
                ),
              ],

              // ERROR MESSAGE DISPLAY
              if (_errorMessage != null) ...[
                const SizedBox(height: 6),
                Align(
                  alignment: Alignment.centerLeft,
                  child: Text(
                    _errorMessage!,
                    style: const TextStyle(
                      color: BaselineVitalsDesignTokens.errorRed,
                      fontSize: 11,
                      height: 1.2,
                    ),
                  ),
                ),
              ],

              // ACTION BUTTONS ROW (CHECK STATUS / RETRY UPLOAD / RECOVER FROM SERVER)
              if ((_isEcgStatusUncertain &&
                      !_isEcgAnalyzing &&
                      !_isLocalPersistenceFailed) ||
                  (_errorMessage != null &&
                      _isRetryable &&
                      !_serverEcgInProgress &&
                      !_isEcgMismatchBlocked &&
                      !_isEcgAnalyzing &&
                      _selectedImageFile != null) ||
                  (_isLocalPersistenceFailed && !_isEcgAnalyzing)) ...[
                const SizedBox(height: 4),
                Wrap(
                  spacing: 8,
                  runSpacing: 0,
                  children: [
                    if (_isEcgStatusUncertain &&
                        !_isEcgAnalyzing &&
                        !_isLocalPersistenceFailed)
                      TextButton.icon(
                        key: const Key('ecg_check_status_btn'),
                        style: TextButton.styleFrom(
                          foregroundColor:
                              BaselineVitalsDesignTokens.accentCyan,
                          visualDensity: VisualDensity.compact,
                          tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                          padding: const EdgeInsets.symmetric(
                            horizontal: 8,
                            vertical: 2,
                          ),
                        ),
                        onPressed: _checkEcgStatusFromServer,
                        icon: const Icon(Icons.fact_check_outlined, size: 15),
                        label: const Text(
                          "Check Server Status",
                          style: TextStyle(fontSize: 12),
                        ),
                      ),
                    if (_errorMessage != null &&
                        _isRetryable &&
                        !_serverEcgInProgress &&
                        !_isEcgMismatchBlocked &&
                        !_isEcgAnalyzing &&
                        _selectedImageFile != null)
                      TextButton.icon(
                        key: const Key('ecg_retry_upload_btn'),
                        style: TextButton.styleFrom(
                          foregroundColor:
                              BaselineVitalsDesignTokens.accentCyan,
                          visualDensity: VisualDensity.compact,
                          tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                          padding: const EdgeInsets.symmetric(
                            horizontal: 8,
                            vertical: 2,
                          ),
                        ),
                        onPressed: () =>
                            _processSelectedEcgFile(_selectedImageFile!),
                        icon: const Icon(Icons.refresh, size: 15),
                        label: const Text(
                          "Retry Upload",
                          style: TextStyle(fontSize: 12),
                        ),
                      ),
                    if (_isLocalPersistenceFailed && !_isEcgAnalyzing)
                      TextButton.icon(
                        style: TextButton.styleFrom(
                          foregroundColor:
                              BaselineVitalsDesignTokens.warningAmber,
                          visualDensity: VisualDensity.compact,
                          tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                          padding: const EdgeInsets.symmetric(
                            horizontal: 8,
                            vertical: 2,
                          ),
                        ),
                        onPressed: _recoverLatestEcg,
                        icon: const Icon(Icons.sync, size: 15),
                        label: const Text(
                          "Recover from Server (GET Latest)",
                          style: TextStyle(fontSize: 12),
                        ),
                      ),
                  ],
                ),
              ],
            ],
          ),
        );

        return Transform.translate(
          offset: Offset(shakeDx, 0),
          child: isVerified
              ? Container(
                  key: const Key('baseline_ecg_card'),
                  padding: const EdgeInsets.all(6),
                  decoration: BoxDecoration(
                    borderRadius: BorderRadius.circular(16),
                    border: Border.all(
                      color: outerBorderColor,
                      width: 1.2,
                    ),
                  ),
                  child: innerCard,
                )
              : CustomPaint(
                  key: const Key('baseline_ecg_card'),
                  painter: _DashedRRectPainter(
                    color: outerBorderColor,
                    radius: 16,
                    strokeWidth:
                        (_isEcgInvalidFlashActive || isAnalyzing) ? 1.4 : 1.1,
                    dashPattern: const <double>[6, 5],
                  ),
                  child: Padding(
                    padding: const EdgeInsets.all(6),
                    child: innerCard,
                  ),
                ),
        );
      },
    );
  }

  void _navigateToAtlas() {
    if (widget.onNavigateToAtlas != null) {
      widget.onNavigateToAtlas!();
      return;
    }
    if (widget.managedByRootGate) {
      // RootGateScreen listens to VaultService telemetry marker and transitions cleanly.
      return;
    }
    Navigator.pushReplacement(
      context,
      MaterialPageRoute(builder: (context) => const UploadAnalysisScreen()),
    );
  }
}

class _DashedRRectPainter extends CustomPainter {
  final Color color;
  final double radius;
  final double strokeWidth;
  final List<double> dashPattern;

  const _DashedRRectPainter({
    required this.color,
    this.radius = 16,
    this.strokeWidth = 1.1,
    this.dashPattern = const <double>[6, 5],
  });

  @override
  void paint(Canvas canvas, Size size) {
    if (size.isEmpty) return;
    final Paint paint = Paint()
      ..color = color
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeWidth;

    final RRect rrect = RRect.fromRectAndRadius(
      Offset.zero & size,
      Radius.circular(radius),
    );
    final Path path = Path()..addRRect(rrect);
    final double dashLen = dashPattern.isNotEmpty ? dashPattern[0] : 6.0;
    final double gapLen = dashPattern.length > 1 ? dashPattern[1] : 5.0;

    for (final metric in path.computeMetrics()) {
      double distance = 0.0;
      while (distance < metric.length) {
        final double next = math.min(distance + dashLen, metric.length);
        canvas.drawPath(metric.extractPath(distance, next), paint);
        distance += dashLen + gapLen;
      }
    }
  }

  @override
  bool shouldRepaint(covariant _DashedRRectPainter oldDelegate) {
    return oldDelegate.color != color ||
        oldDelegate.radius != radius ||
        oldDelegate.strokeWidth != strokeWidth;
  }
}
