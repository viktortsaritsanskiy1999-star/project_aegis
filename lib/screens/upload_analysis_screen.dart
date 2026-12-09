import 'dart:async';
import 'dart:math' as math;
import 'dart:ui' as ui;

import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:image_picker/image_picker.dart';
import 'package:path/path.dart' as p;
import 'package:provider/provider.dart';

import '../services/api/aegis_api_client.dart';
import '../services/api/medical_ai_api_models.dart';
import '../services/api/vitals_api_models.dart';
import '../services/auth/auth_models.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/sync/vitals_sync_queue.dart';
import '../services/vault_service.dart';
import '../services/vault_storage_service.dart';
import 'aegis_consilium_screen.dart';

/// Authoritative visual states of the C4-E.2 LAB REPORTS VAULT card.
enum LabReportsVaultVisualState {
  empty,
  staged,
  activeScanning,
  confirmed,
  verifiedReady,
}

/// AEGIS C4-E.2 Design Tokens for Data & Consilium.
class DataConsiliumDesignTokens {
  static const Color bgPrimary = Color(0xFF080B10);
  static const Color surfaceCard = Color(0xFF0E131A);
  static const Color surfaceConsole = Color(0xFF0A0E14);
  static const Color surfaceDisabled = Color(0xFF11161F);
  static const Color borderDefault = Color(0xFF222B38);
  static const Color borderAccent = Color(0xFF1B4952);
  static const Color accentCyan = Color(0xFF2CE8F5);
  static const Color accentCore = Color(0xFFE6FCFF);
  static const Color textPrimary = Color(0xFFFFFFFF);
  static const Color textPrimarySoft = Color(0xFFEAECEF);
  static const Color textSecondary = Color(0xFF8A94A6);
  static const Color textMuted = Color(0xFF566070);
  static const Color amberAttention = Color(0xFFF5A623);
  static const Color errorRed = Color(0xFFFF3B4E);

  static const Color chipActiveBg = Color(0xFF0D1F26);
  static const Color runOcrGradientTop = Color(0xFF143B44);
  static const Color runOcrGradientBottom = Color(0xFF0B2229);
  static const Color agentStandbyFill = Color(0xFF1A242E);
  static const Color agentStandbyBorder = Color(0xFF2A3644);
  static const Color agentReadyHeader = Color(0xFFA9F4FA);
  static const Color telemetryText = Color(0xFF8EEEF7);
}

class UploadAnalysisScreen extends StatefulWidget {
  final AegisApiClient? apiClient;
  final AuthSessionManager? authSessionManager;
  final List<XFile>? initialFiles;
  final bool managedByRootGate;
  final VoidCallback? onBack;
  @visibleForTesting
  final Future<FilePickerResult?> Function()? filePickerOverride;

  const UploadAnalysisScreen({
    super.key,
    this.apiClient,
    this.authSessionManager,
    this.initialFiles,
    this.managedByRootGate = false,
    this.onBack,
    this.filePickerOverride,
  });

  @override
  State<UploadAnalysisScreen> createState() => UploadAnalysisScreenState();
}

class UploadAnalysisScreenState extends State<UploadAnalysisScreen>
    with TickerProviderStateMixin {
  static const Color _bgPrimary = DataConsiliumDesignTokens.bgPrimary;
  static const Color _cardSurface = DataConsiliumDesignTokens.surfaceCard;
  static const Color _techBlockBg = DataConsiliumDesignTokens.surfaceConsole;
  static const Color _borderStandard = DataConsiliumDesignTokens.borderDefault;
  static const Color _borderAccent = DataConsiliumDesignTokens.borderAccent;
  static const Color _cyanPrimary = DataConsiliumDesignTokens.accentCyan;

  bool _isLoading = false;
  bool _isActivationModalOpen = false;
  bool _isLaunchingConsilium = false;
  bool _isOcrStatusUncertain = false;
  bool _serverOcrInProgress = false;
  bool _isOcrMismatchBlocked = false;
  bool _isShowingConfirmedPulse = false;

  PendingLabOcrOperation? _pendingLabOcrOp;
  ClientCascadeStatusResponse? _serverCascadeStatus;
  String? _statusMessage;
  String? _errorMessage;
  bool _isRetryable = false;

  /// Files staged locally that have NOT yet completed confirmed server OCR.
  List<XFile> _pendingUploadFiles = [];

  /// Cached byte buffers for staged files so thumbnails and fullscreen previews render smoothly.
  final Map<int, Uint8List> _stagedFileBytesByIdentity = {};

  /// Snapshot of files sent in the most recent OCR batch (used for confirmation flash & partial-failure retry).
  List<XFile> _lastBatchUploadFiles = [];

  /// SHA-256 hashes of files that have already been confirmed by server OCR in the current cycle.
  final Set<String> _processedFileHashes = {};

  static const int _maxSingleFileBytes = 10 * 1024 * 1024;
  static const int _maxUploadFilesCount = 15;
  static const int _maxTotalUploadBytes = 30 * 1024 * 1024;

  String _fileName = "Add Lab Report Pages";
  String get currentFileSummaryLabel => _fileName;
  String? get latestOperationalNotice => _statusMessage;
  List<VisionOcrMarkerItem> _activeConfirmedMarkers = [];
  List<VisionOcrMarkerItem> _activeUnconfirmedMarkers = [];
  List<LabDocumentStatusSummary> _activeDocuments = [];
  bool _hasPartialErrors = false;
  Map<String, String> _filenameBySha256 = {};

  // Animations:
  // 1. 1800ms repeating reverse OCR laser & agent breathing during SCANNING
  late final AnimationController _scanController;
  // 2. 400ms CONFIRMATION FLASH controller
  late final AnimationController _confirmController;
  // 3. 400ms left-to-right 8 Neural Agents wave (45ms stagger between adjacent nodes)
  late final AnimationController _agentsWaveController;
  // 4. 220ms ACTIVATE CONSILIUM scale pulse (1.0 -> 1.02 -> 1.0)
  late final AnimationController _activateScaleController;
  // 5. 200ms Interactive HUD slide & fade controller
  late final AnimationController _hudAnimController;

  // Rotating technical telemetry captions every 6 seconds (within 5–7s spec window)
  Timer? _telemetryStepTimer;
  int _telemetryStepIndex = 0;

  // Post-wave 250ms activation delay timer
  Timer? _postWaveActivateTimer;
  bool _isActivateButtonVisuallyLit = false;
  int _lastAnimatedVerifiedSignature = 0;

  // Interactive HUD state & 600ms target highlight timers
  Timer? _hudHideTimer;
  String? _hudMessage;
  Color _hudAccentColor = DataConsiliumDesignTokens.amberAttention;
  bool _isHudVisible = false;

  Timer? _emptyDropzoneHighlightTimer;
  bool _isEmptyDropzoneAmberHighlighted = false;

  Timer? _runOcrHaloHighlightTimer;
  bool _isRunOcrHaloBoosted = false;

  Timer? _consoleHighlightTimer;
  bool _isTelemetryConsoleCyanHighlighted = false;

  static const List<List<String>> _telemetryStageLines = <List<String>>[
    <String>[
      '> Uploading encrypted pages to Vision OCR...',
      '> Normalizing optical layout & page orientation...',
    ],
    <String>[
      '> Extracting tabular character regions...',
      '> Aligning measurement units & reference intervals...',
    ],
    <String>[
      '> Verifying extraction schema integrity...',
      '> Awaiting authoritative LabLedger commit...',
    ],
  ];

  @override
  void initState() {
    super.initState();
    _scanController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 1800),
    );
    _confirmController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 400),
    )..addStatusListener((status) {
        if (status == AnimationStatus.completed && mounted) {
          setState(() {
            _isShowingConfirmedPulse = false;
          });
          _startVerifiedAgentsWaveAndActivateSequence(playHapticAndPulse: true);
        }
      });
    _agentsWaveController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 400),
    );
    _activateScaleController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 220),
    );
    _hudAnimController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 200),
    );

    if (widget.initialFiles != null && widget.initialFiles!.isNotEmpty) {
      _pendingUploadFiles = List<XFile>.from(widget.initialFiles!);
      _fileName = _formatSelectedFilesLabel(_pendingUploadFiles);
      _precacheStagedFileBytes(_pendingUploadFiles);
    }
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      _restorePendingLabOcrStateIfAny();
    });
  }

  @override
  void dispose() {
    _telemetryStepTimer?.cancel();
    _postWaveActivateTimer?.cancel();
    _hudHideTimer?.cancel();
    _emptyDropzoneHighlightTimer?.cancel();
    _runOcrHaloHighlightTimer?.cancel();
    _consoleHighlightTimer?.cancel();
    _scanController.dispose();
    _confirmController.dispose();
    _agentsWaveController.dispose();
    _activateScaleController.dispose();
    _hudAnimController.dispose();
    super.dispose();
  }

  bool get _reduceMotion =>
      MediaQuery.maybeOf(context)?.disableAnimations ?? false;

  Future<void> _precacheStagedFileBytes(List<XFile> files) async {
    for (final file in files) {
      final int id = identityHashCode(file);
      if (_stagedFileBytesByIdentity.containsKey(id)) continue;
      try {
        final bytes = await file.readAsBytes();
        if (bytes.isNotEmpty) {
          _stagedFileBytesByIdentity[id] = bytes;
        }
      } catch (_) {}
    }
    if (mounted) {
      setState(() {});
    }
  }

  void _startScanningAnimation() {
    _telemetryStepTimer?.cancel();
    _telemetryStepIndex = 0;
    _telemetryStepTimer = Timer.periodic(const Duration(seconds: 6), (_) {
      if (!mounted || !_isLoading) return;
      setState(() {
        _telemetryStepIndex =
            (_telemetryStepIndex + 1) % _telemetryStageLines.length;
      });
    });
    if (_reduceMotion) return;
    if (!_scanController.isAnimating) {
      _scanController.repeat(reverse: true);
    }
  }

  void _stopScanningAnimation() {
    _telemetryStepTimer?.cancel();
    _telemetryStepTimer = null;
    if (_scanController.isAnimating) {
      _scanController.stop();
      _scanController.reset();
    }
  }

  void _resetVerifiedWaveState() {
    _postWaveActivateTimer?.cancel();
    _agentsWaveController.stop();
    _agentsWaveController.reset();
    _activateScaleController.stop();
    _activateScaleController.reset();
    _isActivateButtonVisuallyLit = false;
  }

  void _startVerifiedAgentsWaveAndActivateSequence({
    required bool playHapticAndPulse,
  }) {
    _postWaveActivateTimer?.cancel();
    final vault = _tryReadVaultService();
    if (!_canActivateConsilium(vault)) {
      return;
    }

    final int sig = _computeVerifiedSignature(vault);
    final bool alreadyAnimatedThisBatch =
        _lastAnimatedVerifiedSignature == sig && sig > 0;

    if (_reduceMotion || !playHapticAndPulse || alreadyAnimatedThisBatch) {
      _agentsWaveController.value = 1.0;
      if (mounted) {
        setState(() {
          _isActivateButtonVisuallyLit = true;
          _lastAnimatedVerifiedSignature = sig;
        });
      }
      return;
    }

    _lastAnimatedVerifiedSignature = sig;
    _isActivateButtonVisuallyLit = false;
    _agentsWaveController.forward(from: 0.0);

    // Total wave is 400ms, followed by 250ms delay before ACTIVATE CONSILIUM lights up
    _postWaveActivateTimer = Timer(const Duration(milliseconds: 650), () {
      if (!mounted) return;
      final currentVault = _tryReadVaultService();
      if (!_canActivateConsilium(currentVault)) return;
      setState(() {
        _isActivateButtonVisuallyLit = true;
      });
      HapticFeedback.mediumImpact();
      _activateScaleController.forward(from: 0.0);
    });
  }

  int _computeVerifiedSignature(VaultService? vault) {
    final int pages = _confirmedServerCount(vault);
    final int markers = _confirmedBiomarkersCount(vault);
    final int hashes = _processedFileHashes.length;
    return pages * 1000 + markers * 10 + hashes;
  }

  void _triggerConfirmedPulseAnimation() {
    _stopScanningAnimation();
    HapticFeedback.lightImpact();
    if (_reduceMotion) {
      setState(() {
        _isShowingConfirmedPulse = false;
      });
      _startVerifiedAgentsWaveAndActivateSequence(playHapticAndPulse: false);
      return;
    }
    setState(() {
      _isShowingConfirmedPulse = true;
    });
    _confirmController.forward(from: 0.0);
  }

  void _showInteractiveHud({
    required String message,
    required Color accentColor,
  }) {
    HapticFeedback.lightImpact();
    _hudHideTimer?.cancel();
    setState(() {
      _hudMessage = message;
      _hudAccentColor = accentColor;
      _isHudVisible = true;
    });
    if (_reduceMotion) {
      _hudAnimController.value = 1.0;
    } else if (_hudAnimController.status != AnimationStatus.completed &&
        _hudAnimController.status != AnimationStatus.forward) {
      _hudAnimController.forward(from: 0.0);
    }

    _hudHideTimer = Timer(const Duration(milliseconds: 2500), () {
      if (!mounted) return;
      if (_reduceMotion) {
        setState(() {
          _isHudVisible = false;
        });
      } else {
        _hudAnimController.reverse().then((_) {
          if (mounted) {
            setState(() {
              _isHudVisible = false;
            });
          }
        });
      }
    });
  }

  void _triggerEmptyDropzoneAmberHighlight() {
    _emptyDropzoneHighlightTimer?.cancel();
    setState(() {
      _isEmptyDropzoneAmberHighlighted = true;
    });
    _emptyDropzoneHighlightTimer = Timer(const Duration(milliseconds: 600), () {
      if (!mounted) return;
      setState(() {
        _isEmptyDropzoneAmberHighlighted = false;
      });
    });
  }

  void _triggerRunOcrHaloBoost() {
    _runOcrHaloHighlightTimer?.cancel();
    setState(() {
      _isRunOcrHaloBoosted = true;
    });
    _runOcrHaloHighlightTimer = Timer(const Duration(milliseconds: 600), () {
      if (!mounted) return;
      setState(() {
        _isRunOcrHaloBoosted = false;
      });
    });
  }

  void _triggerTelemetryConsoleCyanHighlight() {
    _consoleHighlightTimer?.cancel();
    setState(() {
      _isTelemetryConsoleCyanHighlighted = true;
    });
    _consoleHighlightTimer = Timer(const Duration(milliseconds: 600), () {
      if (!mounted) return;
      setState(() {
        _isTelemetryConsoleCyanHighlighted = false;
      });
    });
  }

  /// E2E-01 Defect #6: Authoritative cycle ID resolution for lab OCR onboarding/uploads.
  /// Always prefers active onboarding / NEO cycle IDs over potentially stale
  /// `cachedLabLedgerState?.cycleId` left over from a prior completed cycle.
  String? _resolveAuthoritativeCycleId(VaultService vault) {
    final candidates = <String?>[
      vault.activeOnboardingCycleId,
      vault.consiliumCycleId,
      vault.anamnesisCycleId,
      vault.cachedLabLedgerState?.cycleId,
    ];
    for (final raw in candidates) {
      final clean = raw?.trim();
      if (clean != null && clean.isNotEmpty) {
        return clean;
      }
    }
    return null;
  }

  void _restorePendingLabOcrStateIfAny() {
    try {
      final vault = Provider.of<VaultService>(context, listen: false);
      final String? activeCycle = _resolveAuthoritativeCycleId(vault);

      // 1. Restore already confirmed biomarkers from Vault's LabLedger snapshot for the current cycle
      final cachedLedger = vault.cachedLabLedgerState;
      if (cachedLedger != null &&
          (activeCycle == null ||
              activeCycle.isEmpty ||
              cachedLedger.cycleId.isEmpty ||
              cachedLedger.cycleId.trim() == activeCycle)) {
        final restoredMarkers = <VisionOcrMarkerItem>[];
        cachedLedger.activeMarkers.forEach((key, entry) {
          restoredMarkers.add(
            VisionOcrMarkerItem(
              markerKey: entry.markerKey.isNotEmpty ? entry.markerKey : key,
              originalName: entry.displayName.isNotEmpty
                  ? entry.displayName
                  : (entry.markerKey.isNotEmpty ? entry.markerKey : key),
              rawValue: entry.value.toString(),
              numericValue: entry.numericValue,
              unit: entry.unit,
              sampleDate: entry.sampleDate,
            ),
          );
        });
        for (final doc in cachedLedger.documents) {
          if (!doc.hasError && doc.fileSha256.trim().isNotEmpty) {
            _processedFileHashes.add(doc.fileSha256.trim());
          }
        }
        if (restoredMarkers.isNotEmpty || cachedLedger.documents.isNotEmpty) {
          setState(() {
            if (_activeConfirmedMarkers.isEmpty) {
              _activeConfirmedMarkers = restoredMarkers;
            }
            if (_activeDocuments.isEmpty && cachedLedger.documents.isNotEmpty) {
              _activeDocuments =
                  List<LabDocumentStatusSummary>.from(cachedLedger.documents);
            }
          });
        }
      }

      // 2. Restore PendingLabOcrOperation strictly scoped to the authoritative current cycle
      final pending = vault.getPendingLabOcrOperationForCycle(activeCycle);
      if (pending != null && !_isLoading) {
        final namesSummary = pending.filenames.isNotEmpty
            ? pending.filenames.join(', ')
            : '${pending.fileCount} document(s)';
        final map = <String, String>{};
        for (int i = 0;
            i < pending.fileHashes.length && i < pending.filenames.length;
            i++) {
          map[pending.fileHashes[i]] = pending.filenames[i];
        }
        final bool isAwaitingReview = pending.status == 'awaiting_user_review' &&
            (pending.unconfirmedMarkers.isNotEmpty ||
                pending.hasPartialErrors ||
                pending.documents.any((d) => d.hasError));
        final bool isMismatch = pending.status == 'mismatch_blocked';
        setState(() {
          _pendingLabOcrOp = pending;
          _filenameBySha256 = map;
          if (isAwaitingReview) {
            _isOcrStatusUncertain = false;
            _serverOcrInProgress = false;
            _isOcrMismatchBlocked = false;
            _isRetryable = false;
            _activeConfirmedMarkers = _mergeConfirmedMarkers(
              _activeConfirmedMarkers,
              pending.confirmedMarkers,
            );
            _activeUnconfirmedMarkers = List.from(pending.unconfirmedMarkers);
            _activeDocuments = List.from(pending.documents);
            _hasPartialErrors =
                pending.hasPartialErrors || pending.documents.any((d) => d.hasError);
            _errorMessage = null;
            _statusMessage = pending.hasPartialErrors
                ? 'Restored partial OCR batch ($namesSummary): ${pending.confirmedMarkers.length} confirmed, ${pending.unconfirmedMarkers.length} require manual verification.'
                : 'Restored completed OCR ($namesSummary): ${pending.unconfirmedMarkers.length} indicator(s) require manual verification.';
          } else if (isMismatch) {
            _isOcrStatusUncertain = false;
            _serverOcrInProgress = false;
            _isOcrMismatchBlocked = true;
            _isRetryable = false;
            _errorMessage = pending.lastError ??
                'Idempotency-Key payload mismatch detected. Automatic retry with this key is blocked.';
          } else {
            _isOcrStatusUncertain = true;
            _serverOcrInProgress = pending.status == 'server_processing';
            _isOcrMismatchBlocked = false;
            _isRetryable = false;
            _errorMessage =
                'Previous lab upload ($namesSummary) did not receive server confirmation before interruption. Tap "Check Server OCR Status" before re-uploading.';
          }
        });
      }

      // 3. If restored state is already VERIFIED and ready, set Neural Agents READY without spurious haptic
      if (_canActivateConsilium(vault)) {
        _startVerifiedAgentsWaveAndActivateSequence(playHapticAndPulse: false);
      }
    } catch (_) {}
  }

  List<VisionOcrMarkerItem> _mergeConfirmedMarkers(
    List<VisionOcrMarkerItem> existing,
    List<VisionOcrMarkerItem> incoming,
  ) {
    final byKey = <String, VisionOcrMarkerItem>{};
    for (final m in existing) {
      final k = m.markerKey.trim().isNotEmpty
          ? m.markerKey.trim()
          : m.originalName.trim();
      byKey[k] = m;
    }
    for (final m in incoming) {
      final k = m.markerKey.trim().isNotEmpty
          ? m.markerKey.trim()
          : m.originalName.trim();
      byKey[k] = m;
    }
    return byKey.values.toList();
  }

  List<LabDocumentStatusSummary> _mergeProcessedDocuments(
    List<LabDocumentStatusSummary> existing,
    List<LabDocumentStatusSummary> incoming,
  ) {
    if (existing.isEmpty) return List<LabDocumentStatusSummary>.from(incoming);
    if (incoming.isEmpty) return List<LabDocumentStatusSummary>.from(existing);
    final bySha = <String, LabDocumentStatusSummary>{};
    for (final d in existing) {
      final key =
          d.fileSha256.trim().isNotEmpty ? d.fileSha256.trim() : d.documentId;
      bySha[key] = d;
    }
    for (final d in incoming) {
      final key =
          d.fileSha256.trim().isNotEmpty ? d.fileSha256.trim() : d.documentId;
      bySha[key] = d;
    }
    return bySha.values.toList();
  }

  String _displayNameForXFile(XFile file) {
    if (file.name.isNotEmpty) return p.basename(file.name);
    if (file.path.isNotEmpty) return p.basename(file.path);
    return 'document';
  }

  String _formatSelectedFilesLabel(List<XFile> files) {
    if (files.isEmpty) return "Add Lab Report Pages";
    if (files.length == 1) return _displayNameForXFile(files.first);
    return "${files.length} selected";
  }

  bool _isPdfFile(XFile file) {
    final mime = (file.mimeType ?? '').toLowerCase();
    if (mime == 'application/pdf') return true;
    final name = _displayNameForXFile(file).toLowerCase();
    return name.endsWith('.pdf');
  }

  @visibleForTesting
  static Future<FilePickerResult?> Function()? debugFilePickerOverride;

  Future<FilePickerResult?> _invokeFilePicker() async {
    if (widget.filePickerOverride != null) {
      return widget.filePickerOverride!();
    }
    if (debugFilePickerOverride != null) {
      return debugFilePickerOverride!();
    }
    try {
      return await FilePicker.platform.pickFiles(
        type: FileType.custom,
        allowedExtensions: LabUploadFileItem.supportedExtensions,
        allowMultiple: true,
        withData: true,
      );
    } on PlatformException {
      return FilePicker.platform.pickFiles(
        type: FileType.any,
        allowMultiple: true,
        withData: true,
      );
    }
  }

  Future<void> _pickFiles({bool appendToPending = false}) async {
    if (_isLoading) return;
    try {
      final FilePickerResult? result = await _invokeFilePicker();

      // User cancelled picker: preserve existing selected document queue untouched.
      if (result == null || result.files.isEmpty) {
        return;
      }

      final validFiles = <XFile>[];
      final rejectedNames = <String>[];
      final duplicateNames = <String>[];

      // Build existing hash set for duplicate prevention
      final existingPendingHashes = <String>{};
      if (appendToPending) {
        for (final existing in _pendingUploadFiles) {
          try {
            final cached = _stagedFileBytesByIdentity[identityHashCode(existing)];
            final existingBytes = cached ?? await existing.readAsBytes();
            if (existingBytes.isNotEmpty) {
              existingPendingHashes.add(sha256BytesHex(existingBytes));
            }
          } catch (_) {}
        }
      }

      for (final f in result.files) {
        final String resolvedName = f.name.trim().isNotEmpty
            ? f.name.trim()
            : (f.path != null && f.path!.trim().isNotEmpty
                ? p.basename(f.path!.trim())
                : 'unknown');

        if (!LabUploadFileItem.isSupportedExtension(resolvedName)) {
          rejectedNames.add(resolvedName);
          continue;
        }

        final Uint8List? bytes = f.bytes;
        if (bytes != null && bytes.isNotEmpty) {
          if (!LabUploadFileItem.isSupportedFormat(resolvedName, bytes)) {
            rejectedNames.add(resolvedName);
            continue;
          }
          if (bytes.length > _maxSingleFileBytes) {
            if (!mounted) return;
            setState(() {
              _errorMessage =
                  "File \"$resolvedName\" exceeds the maximum 10 MB limit.";
              _isRetryable = false;
            });
            return;
          }
          final fileHash = sha256BytesHex(bytes);
          if (_processedFileHashes.contains(fileHash) ||
              existingPendingHashes.contains(fileHash)) {
            duplicateNames.add(resolvedName);
            continue;
          }
          existingPendingHashes.add(fileHash);
          final mime = LabUploadFileItem.resolveMimeType(resolvedName, bytes);
          final xf = XFile.fromData(
            bytes,
            name: resolvedName,
            mimeType: mime,
            path: resolvedName,
          );
          _stagedFileBytesByIdentity[identityHashCode(xf)] = bytes;
          validFiles.add(xf);
          continue;
        }

        if (f.path != null && f.path!.trim().isNotEmpty) {
          final mime = LabUploadFileItem.resolveMimeType(resolvedName, const []);
          final xf = XFile(
            f.path!,
            name: resolvedName,
            mimeType: mime,
          );
          validFiles.add(xf);
          continue;
        }

        rejectedNames.add(resolvedName);
      }

      if (!mounted) return;

      if (validFiles.isEmpty) {
        setState(() {
          if (duplicateNames.isNotEmpty && rejectedNames.isEmpty) {
            _statusMessage =
                "Skipped already added/processed file(s): ${duplicateNames.join(', ')}.";
            _errorMessage = null;
          } else {
            _errorMessage = rejectedNames.isNotEmpty
                ? "Unsupported format: ${rejectedNames.join(', ')}. Supported formats: PDF, JPG, PNG, WEBP, HEIC."
                : "No readable supported files were selected. Supported formats: PDF, JPG, PNG, WEBP, HEIC.";
          }
          _isRetryable = false;
        });
        return;
      }

      final combined = appendToPending
          ? <XFile>[..._pendingUploadFiles, ...validFiles]
          : validFiles;

      if (combined.length > _maxUploadFilesCount) {
        setState(() {
          _errorMessage =
              "Maximum $_maxUploadFilesCount files/pages allowed per OCR upload batch.";
          _isRetryable = false;
        });
        return;
      }

      int totalBytes = 0;
      for (final xf in combined) {
        try {
          final cached = _stagedFileBytesByIdentity[identityHashCode(xf)];
          totalBytes += cached != null ? cached.length : await xf.length();
        } catch (_) {}
      }
      if (totalBytes > _maxTotalUploadBytes) {
        if (!mounted) return;
        setState(() {
          _errorMessage = "Total staged batch size exceeds the 30 MB limit.";
          _isRetryable = false;
        });
        return;
      }

      if (!mounted) return;
      _resetVerifiedWaveState();
      setState(() {
        _pendingUploadFiles = combined;
        _fileName = _formatSelectedFilesLabel(_pendingUploadFiles);
        _isOcrMismatchBlocked = false;
        _statusMessage = duplicateNames.isNotEmpty
            ? "Skipped duplicate file(s): ${duplicateNames.join(', ')}."
            : null;
        _errorMessage = rejectedNames.isNotEmpty
            ? "Skipped unsupported file(s): ${rejectedNames.join(', ')}. Supported formats: PDF, JPG, PNG, WEBP, HEIC."
            : null;
        _isRetryable = false;
      });
      unawaited(_precacheStagedFileBytes(_pendingUploadFiles));
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _errorMessage = "Error selecting files: $e";
        _isRetryable = false;
      });
    }
  }

  void _removeStagedFileAt(int index) {
    if (_isLoading || index < 0 || index >= _pendingUploadFiles.length) return;
    final removed = _pendingUploadFiles[index];
    _stagedFileBytesByIdentity.remove(identityHashCode(removed));
    setState(() {
      final updated = List<XFile>.from(_pendingUploadFiles)..removeAt(index);
      _pendingUploadFiles = updated;
      _fileName = _formatSelectedFilesLabel(_pendingUploadFiles);
      if (_pendingUploadFiles.isEmpty) {
        _isRetryable = false;
      }
    });
    // Section 11: If newly staged files were removed before starting OCR and previous VERIFIED data exists,
    // safely restore the previous VERIFIED state without repeating haptic.
    final vault = _tryReadVaultService();
    if (_pendingUploadFiles.isEmpty && _canActivateConsilium(vault)) {
      _startVerifiedAgentsWaveAndActivateSequence(playHapticAndPulse: false);
    }
  }

  /// C4-E.2 Section 7: Tapping RUN OCR ANALYSIS immediately starts the OCR upload flow
  /// without opening any `Confirm Upload` dialog.
  Future<void> _startParsing({bool forceNewOperationIdentity = false}) async {
    // 1. Double-click and empty guard
    if (_isLoading || _pendingUploadFiles.isEmpty) return;

    _lastBatchUploadFiles = List<XFile>.from(_pendingUploadFiles);
    _resetVerifiedWaveState();
    _startScanningAnimation();

    setState(() {
      _isLoading = true;
      _isShowingConfirmedPulse = false;
      _isOcrStatusUncertain = false;
      _serverOcrInProgress = false;
      _statusMessage =
          "Server Vision OCR is analyzing report pages (${_pendingUploadFiles.length})...";
      _errorMessage = null;
      _isRetryable = false;
    });

    VaultService? capturedVault;
    String? capturedPatientId;
    int capturedVaultEpoch = 0;
    PendingLabOcrOperation? activePendingOp;

    try {
      // 2. Resolve client and session dependencies
      final client = widget.apiClient ?? context.read<AegisApiClient>();
      final authMgr =
          widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);
      final vault = context.read<VaultService>();
      capturedVault = vault;

      // 3. Convert XFiles to typed LabUploadFileItem objects (ONLY new pending files!)
      final uploadItems = <LabUploadFileItem>[];
      for (final file in _pendingUploadFiles) {
        final item = await LabUploadFileItem.fromXFile(file);
        _stagedFileBytesByIdentity[identityHashCode(file)] =
            Uint8List.fromList(item.bytes);
        uploadItems.add(item);
      }

      // 4. Ensure required scope if session manager is available
      if (authMgr != null && authMgr.isAuthenticated) {
        final session = authMgr.currentSession;
        if (session != null && !session.hasScope(AegisScopes.cascadeIntake)) {
          final upgraded = await authMgr.ensureRequiredScopes(
            requiredScopes: const [AegisScopes.cascadeIntake],
          );
          if (!upgraded && mounted) {
            _stopScanningAnimation();
            setState(() {
              _isLoading = false;
              _errorMessage =
                  "Access denied: device session lacks required permission (cascade:intake).";
              _isRetryable = false;
            });
            return;
          }
        }
      }

      // 5. Patient attribution epoch fencing & pre-upload baseline capture
      capturedPatientId = vault.activePatientId;
      capturedVaultEpoch = vault.sessionEpoch;
      final String? baselineCycleId = _resolveAuthoritativeCycleId(vault);
      final LabLedgerStateResponse? rawCachedLedger = vault.cachedLabLedgerState;
      final bool cachedMatchesActiveCycle = rawCachedLedger != null &&
          (baselineCycleId == null ||
              baselineCycleId.isEmpty ||
              rawCachedLedger.cycleId.trim().isEmpty ||
              rawCachedLedger.cycleId.trim() == baselineCycleId);
      final LabLedgerStateResponse? cachedLedger =
          cachedMatchesActiveCycle ? rawCachedLedger : null;
      final bool baselineKnown = cachedLedger != null;
      final int baselineLedgerVersion = cachedLedger?.ledgerVersion ?? 0;
      final List<String> baselineObservationIds = cachedLedger != null
          ? cachedLedger.observationsHistory.map((o) => o.observationId).toList()
          : const <String>[];

      final List<String> rawFileHashes =
          uploadItems.map((item) => sha256BytesHex(item.bytes)).toList();
      final List<String> sortedHashes = List<String>.from(rawFileHashes)..sort();
      final String batchFingerprint = sha256Hex(sortedHashes.join('|'));
      final List<String> filenames =
          uploadItems.map((item) => item.filename).toList();
      final List<String> fileMimeTypes =
          uploadItems.map((item) => item.mimeType).toList();
      final map = <String, String>{..._filenameBySha256};
      for (int i = 0; i < rawFileHashes.length && i < filenames.length; i++) {
        map[rawFileHashes[i]] = filenames[i];
      }
      _filenameBySha256 = map;

      String? resolvedIdempotencyKey;

      if (capturedPatientId != null && capturedPatientId.isNotEmpty) {
        final existingPending =
            vault.getPendingLabOcrOperationForCycle(baselineCycleId);
        if (!forceNewOperationIdentity &&
            existingPending != null &&
            existingPending.batchFingerprint == batchFingerprint &&
            existingPending.status == 'mismatch_blocked') {
          if (!mounted) return;
          _stopScanningAnimation();
          setState(() {
            _isLoading = false;
            _isOcrMismatchBlocked = true;
            _isOcrStatusUncertain = false;
            _isRetryable = false;
            _statusMessage = null;
            _errorMessage = existingPending.lastError ??
                'Idempotency-Key payload mismatch detected. Automatic retry with the rejected key is blocked.';
          });
          return;
        }

        final bool sameBatch = !forceNewOperationIdentity &&
            existingPending != null &&
            existingPending.batchFingerprint == batchFingerprint &&
            existingPending.status != 'mismatch_blocked' &&
            existingPending.status != 'awaiting_user_review';
        final String nowIso = DateTime.now().toUtc().toIso8601String();
        resolvedIdempotencyKey = (sameBatch &&
                existingPending.idempotencyKey != null &&
                existingPending.idempotencyKey!.trim().isNotEmpty)
            ? existingPending.idempotencyKey!.trim()
            : 'lab_ocr_idem_${AthenaChatRequest.generateUuidV4()}';

        activePendingOp = PendingLabOcrOperation(
          patientId: capturedPatientId,
          cycleId: baselineCycleId,
          operationId: sameBatch
              ? existingPending.operationId
              : 'lab_ocr_${batchFingerprint.substring(0, 16)}_${DateTime.now().toUtc().millisecondsSinceEpoch}',
          serverOperationId:
              sameBatch ? existingPending.serverOperationId : null,
          idempotencyKey: resolvedIdempotencyKey,
          reportId: sameBatch ? existingPending.reportId : null,
          batchFingerprint: batchFingerprint,
          serverDocumentFingerprint:
              sameBatch ? existingPending.serverDocumentFingerprint : null,
          fileHashes: rawFileHashes,
          filenames: filenames,
          fileMimeTypes: fileMimeTypes,
          fileCount: uploadItems.length,
          isCorrection: false,
          baselineKnown:
              sameBatch ? existingPending.baselineKnown : baselineKnown,
          baselineLedgerVersion: sameBatch
              ? existingPending.baselineLedgerVersion
              : baselineLedgerVersion,
          baselineObservationIds: sameBatch
              ? existingPending.baselineObservationIds
              : baselineObservationIds,
          status: 'in_flight',
          startedAtUtc: sameBatch ? existingPending.startedAtUtc : nowIso,
          updatedAtUtc: nowIso,
        );
        _pendingLabOcrOp = activePendingOp;
        _isOcrMismatchBlocked = false;
        await vault.savePendingLabOcrOperation(
          activePendingOp,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
      } else {
        resolvedIdempotencyKey =
            'lab_ocr_idem_${AthenaChatRequest.generateUuidV4()}';
      }

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedVaultEpoch) {
        _stopScanningAnimation();
        setState(() {
          _isLoading = false;
          _statusMessage = null;
          _errorMessage =
              "Patient profile changed before upload; operation aborted.";
          _isRetryable = false;
        });
        return;
      }

      // 6. Server Vision OCR intake dispatch with stable Idempotency-Key
      final response = await client.uploadLabDocuments(
        files: uploadItems,
        idempotencyKey: resolvedIdempotencyKey,
      );

      // 7. Post-network epoch & patientId fence verification
      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedVaultEpoch ||
          (capturedPatientId != null &&
              response.patientId != null &&
              response.patientId!.trim().isNotEmpty &&
              response.patientId!.trim() != capturedPatientId)) {
        _stopScanningAnimation();
        setState(() {
          _isLoading = false;
          _statusMessage = null;
          _errorMessage =
              "Patient profile changed during upload; operation aborted.";
          _isRetryable = false;
        });
        return;
      }

      // Reject cross-cycle response if expected cycle was explicitly known
      if (baselineCycleId != null &&
          baselineCycleId.isNotEmpty &&
          response.cycleId.isNotEmpty &&
          response.cycleId != baselineCycleId) {
        _stopScanningAnimation();
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _statusMessage = null;
          _errorMessage =
              "Received OCR response for a different medical cycle (${response.cycleId} vs $baselineCycleId). Discarded.";
          _isRetryable = false;
        });
        return;
      }

      // 8. Server is authoritative source of truth: fetch updated ledger state
      LabLedgerStateResponse? ledgerState;
      try {
        ledgerState = await client.getLabLedgerState(
          operationId: response.operationId,
          idempotencyKey: response.idempotencyKey ?? resolvedIdempotencyKey,
        );
      } catch (e) {
        debugPrint(
            '[UploadAnalysisScreen] Warning: getLabLedgerState failed after upload: $e');
      }

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedVaultEpoch) {
        _stopScanningAnimation();
        return;
      }

      // 9. Update secure patient Vault snapshot (ONLY confirmed markers enter the active ledger!)
      if (ledgerState != null &&
          (response.cycleId.isEmpty ||
              ledgerState.cycleId.isEmpty ||
              ledgerState.cycleId == response.cycleId)) {
        vault.updateLabLedgerSnapshot(
          ledgerState,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
      } else {
        vault.updateLabLedgerFromIntakeResponse(response);
      }

      final bool hasUnconfirmed = response.unconfirmedMarkers.isNotEmpty;
      final bool isPartial = response.isPartialSuccess ||
          response.documents.any((d) => d.hasError);
      final bool allFailed = response.documents.isNotEmpty &&
          response.documents.every((d) => d.hasError) &&
          response.confirmedMarkers.isEmpty;
      final bool hasServerC2D32Identity =
          (response.operationId != null &&
                  response.operationId!.trim().isNotEmpty) ||
              (response.idempotencyKey != null &&
                  response.idempotencyKey!.trim().isNotEmpty) ||
              (response.reportId != null &&
                  response.reportId!.trim().isNotEmpty) ||
              response.documents.isNotEmpty;

      if (hasServerC2D32Identity &&
          (hasUnconfirmed || isPartial) &&
          activePendingOp != null &&
          capturedPatientId != null) {
        final reviewPending = activePendingOp.copyWith(
          cycleId: response.cycleId.isNotEmpty
              ? response.cycleId
              : activePendingOp.cycleId,
          serverOperationId:
              response.operationId ?? activePendingOp.serverOperationId,
          idempotencyKey: response.idempotencyKey ?? resolvedIdempotencyKey,
          reportId: response.reportId ?? activePendingOp.reportId,
          serverDocumentFingerprint: response.documentFingerprint ??
              activePendingOp.serverDocumentFingerprint,
          status: 'awaiting_user_review',
          hasPartialErrors: isPartial,
          confirmedMarkers: response.confirmedMarkers,
          unconfirmedMarkers: response.unconfirmedMarkers,
          documents: response.documents,
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          clearLastError: true,
        );
        _pendingLabOcrOp = reviewPending;
        await vault.savePendingLabOcrOperation(
          reviewPending,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
      } else {
        await vault.clearPendingLabOcrOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
        _pendingLabOcrOp = null;
      }

      if (!mounted) return;

      // Record processed file hashes and clear successfully processed files from _pendingUploadFiles
      // so subsequent `+ Add more pages` only sends new files!
      if (!isPartial) {
        _processedFileHashes.addAll(rawFileHashes);
        _pendingUploadFiles = [];
        _fileName = _formatSelectedFilesLabel(_pendingUploadFiles);
      } else {
        final succeededHashes = response.documents
            .where((d) => !d.hasError && d.fileSha256.trim().isNotEmpty)
            .map((d) => d.fileSha256.trim())
            .toSet();
        _processedFileHashes.addAll(succeededHashes);
        final remainingFailedFiles = <XFile>[];
        for (int i = 0;
            i < _lastBatchUploadFiles.length && i < rawFileHashes.length;
            i++) {
          if (!succeededHashes.contains(rawFileHashes[i])) {
            remainingFailedFiles.add(_lastBatchUploadFiles[i]);
          }
        }
        _pendingUploadFiles = remainingFailedFiles;
        _fileName = _formatSelectedFilesLabel(_pendingUploadFiles);
      }

      final String summaryMsg;
      if (isPartial) {
        final int okDocs = response.processedDocumentsCount > 0
            ? response.processedDocumentsCount
            : response.documents.where((d) => !d.hasError).length;
        final int errDocs = response.failedDocumentsCount > 0
            ? response.failedDocumentsCount
            : response.documents.where((d) => d.hasError).length;
        summaryMsg =
            "Partial batch result: $okDocs document(s) processed, $errDocs failed (${response.confirmedMarkers.length} confirmed, ${response.unconfirmedMarkers.length} require manual verification).";
      } else if (hasUnconfirmed) {
        summaryMsg =
            "Processed ${response.confirmedMarkers.length} confirmed indicator(s); ${response.unconfirmedMarkers.length} require manual verification.";
      } else {
        summaryMsg =
            "Successfully processed ${response.extractedCount} indicators.";
      }

      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = false;
        _serverOcrInProgress = false;
        _isOcrMismatchBlocked = false;
        _activeConfirmedMarkers = _mergeConfirmedMarkers(
          _activeConfirmedMarkers,
          response.confirmedMarkers,
        );
        _activeUnconfirmedMarkers = List.from(response.unconfirmedMarkers);
        _activeDocuments = _mergeProcessedDocuments(
          _activeDocuments,
          response.documents,
        );
        _hasPartialErrors = isPartial;
        _statusMessage = summaryMsg;
      });

      // C4-E.2 Section 9: Only trigger 400ms CONFIRMATION FLASH -> VERIFIED when server confirmed
      // valid extracted data without a complete batch failure. No Success! dialog popup!
      if (!allFailed && !isPartial) {
        _triggerConfirmedPulseAnimation();
      } else {
        _stopScanningAnimation();
      }
    } on AegisTimeoutException catch (_) {
      _stopScanningAnimation();
      if (capturedVault != null &&
          activePendingOp != null &&
          capturedVault.activePatientId == capturedPatientId &&
          capturedVault.sessionEpoch == capturedVaultEpoch) {
        final updated = activePendingOp.copyWith(
          status: 'uncertain_timeout',
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          lastError: 'Upload timed out',
        );
        _pendingLabOcrOp = updated;
        await capturedVault.savePendingLabOcrOperation(
          updated,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
      }
      if (mounted) {
        if (capturedVault != null &&
            (capturedVault.activePatientId != capturedPatientId ||
                capturedVault.sessionEpoch != capturedVaultEpoch)) {
          setState(() {
            _isLoading = false;
          });
          return;
        }
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _serverOcrInProgress = false;
          _errorMessage =
              "Upload timed out. Server OCR may still be processing — tap \"Check Server OCR Status\" before retrying. Selected files are preserved.";
          _isRetryable = true;
        });
      }
    } on AegisInsufficientScopeException catch (_) {
      _stopScanningAnimation();
      if (capturedVault != null && capturedPatientId != null) {
        await capturedVault.clearPendingLabOcrOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
      }
      if (mounted) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = false;
          _pendingLabOcrOp = null;
          _errorMessage =
              "Access denied: session lacks required scope (cascade:intake).";
          _isRetryable = false;
        });
      }
    } on AegisAuthException catch (_) {
      _stopScanningAnimation();
      if (capturedVault != null && capturedPatientId != null) {
        await capturedVault.clearPendingLabOcrOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
      }
      if (mounted) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = false;
          _pendingLabOcrOp = null;
          _errorMessage =
              "Authorization expired. Please re-pair your mobile device.";
          _isRetryable = false;
        });
      }
    } on AegisValidationException catch (e) {
      _stopScanningAnimation();
      if (capturedVault != null && capturedPatientId != null) {
        await capturedVault.clearPendingLabOcrOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
      }
      if (mounted) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = false;
          _pendingLabOcrOp = null;
          _errorMessage = "Validation error: ${e.message}";
          _isRetryable = false;
        });
      }
    } on AegisConflictException catch (conflict) {
      _stopScanningAnimation();
      if (capturedVault != null &&
          activePendingOp != null &&
          capturedVault.activePatientId == capturedPatientId &&
          capturedVault.sessionEpoch == capturedVaultEpoch) {
        if (conflict.isLabOcrInFlight) {
          final updated = activePendingOp.copyWith(
            serverOperationId: conflict.inFlightOperationId ??
                activePendingOp.serverOperationId,
            serverDocumentFingerprint: conflict.inFlightDocumentFingerprint ??
                activePendingOp.serverDocumentFingerprint,
            status: 'server_processing',
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            lastError: conflict.message,
            errorCode: conflict.errorCode ?? 'lab_ocr_in_flight',
          );
          _pendingLabOcrOp = updated;
          await capturedVault.savePendingLabOcrOperation(
            updated,
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedVaultEpoch,
          );
        } else if (conflict.isIdempotencyKeyPayloadMismatch) {
          final updated = activePendingOp.copyWith(
            status: 'mismatch_blocked',
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            lastError: conflict.message,
            errorCode:
                conflict.errorCode ?? 'idempotency_key_payload_mismatch',
          );
          _pendingLabOcrOp = updated;
          await capturedVault.savePendingLabOcrOperation(
            updated,
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedVaultEpoch,
          );
        }
      }
      if (mounted) {
        if (capturedVault != null &&
            (capturedVault.activePatientId != capturedPatientId ||
                capturedVault.sessionEpoch != capturedVaultEpoch)) {
          setState(() {
            _isLoading = false;
          });
          return;
        }
        if (conflict.isIdempotencyKeyPayloadMismatch) {
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = false;
            _serverOcrInProgress = false;
            _isOcrMismatchBlocked = true;
            _isRetryable = false;
            _statusMessage = null;
            _errorMessage =
                "Idempotency-Key conflict (409): ${conflict.message}. Automatic retry with this key is blocked. Select files again to start a new operation.";
          });
        } else {
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = true;
            _serverOcrInProgress = true;
            _isOcrMismatchBlocked = false;
            _statusMessage = null;
            _errorMessage =
                "A concurrent upload or revision is in progress on the server (${conflict.message}). Tap \"Check Server OCR Status\" before retrying.";
            _isRetryable = false;
          });
        }
      }
    } on AegisNetworkException catch (e) {
      _stopScanningAnimation();
      if (capturedVault != null &&
          activePendingOp != null &&
          capturedVault.activePatientId == capturedPatientId &&
          capturedVault.sessionEpoch == capturedVaultEpoch) {
        final updated = activePendingOp.copyWith(
          status: 'uncertain_timeout',
          updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          lastError: e.message,
        );
        _pendingLabOcrOp = updated;
        await capturedVault.savePendingLabOcrOperation(
          updated,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
      }
      if (mounted) {
        if (capturedVault != null &&
            (capturedVault.activePatientId != capturedPatientId ||
                capturedVault.sessionEpoch != capturedVaultEpoch)) {
          setState(() {
            _isLoading = false;
          });
          return;
        }
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _serverOcrInProgress = false;
          _errorMessage =
              "Network error: ${e.message}. Tap \"Check Server OCR Status\" before retrying. Selected files are preserved.";
          _isRetryable = true;
        });
      }
    } on AegisServerException catch (e) {
      _stopScanningAnimation();
      if (mounted) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain =
              e.statusCode == 502 || e.statusCode == 503 || e.statusCode == 504;
          _errorMessage = "Server error (${e.statusCode}): ${e.message}";
          _isRetryable = true;
        });
      }
    } catch (e) {
      _stopScanningAnimation();
      if (mounted) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _errorMessage = "Processing error: $e";
          _isRetryable = true;
        });
      }
    }
  }

  /// Read-only verification of server Lab OCR & LabLedger state after timeout or restart (0 OCR POST calls).
  Future<void> _checkLabOcrStatusFromServer() async {
    if (_isLoading) return;

    final client = widget.apiClient ?? context.read<AegisApiClient>();
    final authMgr =
        widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);
    final vault = context.read<VaultService>();

    final String? capturedPatientId = vault.activePatientId;
    final int capturedVaultEpoch = vault.sessionEpoch;
    final String? authoritativeCycleId = _resolveAuthoritativeCycleId(vault);
    final PendingLabOcrOperation? candidatePending = _pendingLabOcrOp ??
        vault.getPendingLabOcrOperationForCycle(authoritativeCycleId);
    final bool pendingBelongsToOtherCycle = candidatePending != null &&
        authoritativeCycleId != null &&
        authoritativeCycleId.isNotEmpty &&
        (candidatePending.cycleId?.trim().isNotEmpty ?? false) &&
        candidatePending.cycleId!.trim() != authoritativeCycleId;
    final PendingLabOcrOperation? pendingOp =
        pendingBelongsToOtherCycle ? null : candidatePending;
    if (pendingBelongsToOtherCycle) {
      _pendingLabOcrOp = null;
    }
    final String? expectedCycleId = authoritativeCycleId ?? pendingOp?.cycleId;

    final String? queryOperationId = pendingOp?.serverOperationId;
    final String? queryIdempotencyKey = pendingOp?.idempotencyKey;
    final String? queryDocumentFingerprint =
        (queryIdempotencyKey == null || queryIdempotencyKey.isEmpty)
            ? (pendingOp?.serverDocumentFingerprint ??
                (pendingOp != null && pendingOp.fileHashes.length == 1
                    ? pendingOp.fileHashes.first
                    : null))
            : null;

    _startScanningAnimation();
    setState(() {
      _isLoading = true;
      _statusMessage = "Checking server OCR and LabLedger status...";
      _errorMessage = null;
    });

    try {
      // 1. Soft check on /cascade/status to verify patient attribution & cycle consistency
      try {
        final cascadeStatus = await client.getCascadeStatus();
        if (!mounted) return;
        if (vault.activePatientId != capturedPatientId ||
            vault.sessionEpoch != capturedVaultEpoch ||
            (authMgr != null &&
                capturedPatientId != null &&
                authMgr.confirmedAttributionPatientId != capturedPatientId)) {
          _stopScanningAnimation();
          setState(() {
            _isLoading = false;
            _statusMessage = null;
            _errorMessage =
                "Patient profile changed during status check; aborted.";
          });
          return;
        }
        _serverCascadeStatus = cascadeStatus;
        final statusPid = cascadeStatus.patientId.trim();
        if (capturedPatientId != null &&
            statusPid.isNotEmpty &&
            statusPid != capturedPatientId) {
          _stopScanningAnimation();
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = true;
            _statusMessage = null;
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
          _stopScanningAnimation();
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = true;
            _serverOcrInProgress = false;
            _isRetryable = false;
            _statusMessage = null;
            _errorMessage =
                "Active medical cycle changed (${cascadeStatus.activeCycleId} vs $expectedCycleId). Previous cycle OCR status cannot be applied.";
          });
          return;
        }
      } on AegisApiException {
        // Optional soft check
      }

      // 2. Check /cascade/labs/scheduling-status for active in-flight OCR on server
      LabSchedulingStatusResponse? sched;
      try {
        final fetchedSched = await client.getLabSchedulingStatus(
          operationId: queryOperationId,
          idempotencyKey: queryIdempotencyKey,
          documentFingerprint: queryDocumentFingerprint,
        );
        sched = fetchedSched;
        if (!mounted) return;
        if (vault.activePatientId != capturedPatientId ||
            vault.sessionEpoch != capturedVaultEpoch) {
          _stopScanningAnimation();
          setState(() {
            _isLoading = false;
            _statusMessage = null;
          });
          return;
        }
        if (capturedPatientId != null &&
            fetchedSched.patientId != null &&
            fetchedSched.patientId!.trim().isNotEmpty &&
            fetchedSched.patientId!.trim() != capturedPatientId) {
          _stopScanningAnimation();
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = true;
            _isRetryable = false;
            _statusMessage = null;
            _errorMessage =
                "Scheduling status belongs to a different patient. Discarded.";
          });
          return;
        }
        if (expectedCycleId != null &&
            expectedCycleId.isNotEmpty &&
            fetchedSched.cycleId.isNotEmpty &&
            fetchedSched.cycleId != expectedCycleId) {
          _stopScanningAnimation();
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = true;
            _isRetryable = false;
            _statusMessage = null;
            _errorMessage =
                "Scheduling status belongs to cycle ${fetchedSched.cycleId}, not expected cycle $expectedCycleId. Discarded.";
          });
          return;
        }
        if (fetchedSched.hasPendingOcr ||
            fetchedSched.isLabOcrInFlight ||
            fetchedSched.latestOcrStatus == 'in_flight') {
          if (pendingOp != null && capturedPatientId != null) {
            final updated = pendingOp.copyWith(
              serverOperationId: fetchedSched.inFlightLabOcrOperationId ??
                  fetchedSched.latestOcrOperationId ??
                  pendingOp.serverOperationId,
              serverDocumentFingerprint:
                  fetchedSched.inFlightLabOcrDocumentFingerprint ??
                      fetchedSched.latestOcrDocumentFingerprint ??
                      pendingOp.serverDocumentFingerprint,
              status: 'server_processing',
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            );
            _pendingLabOcrOp = updated;
            await vault.savePendingLabOcrOperation(
              updated,
              expectedPatientId: capturedPatientId,
              expectedSessionEpoch: capturedVaultEpoch,
            );
          }
          if (!mounted) return;
          _stopScanningAnimation();
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = true;
            _serverOcrInProgress = true;
            _isRetryable = false;
            _statusMessage = null;
            _errorMessage =
                "Server Vision OCR is still processing (${fetchedSched.unreadDocumentsCount > 0 ? fetchedSched.unreadDocumentsCount : 1} document(s) in progress). Do not re-upload yet.";
          });
          return;
        }
      } on AegisApiException {
        // Scheduling status optional on older mocks; proceed to GET /labs/state
      }

      // 3. Query authoritative GET /api/v1/client/labs/state with operation-level selectors
      final ledgerState = await client.getLabLedgerState(
        operationId: queryOperationId,
        idempotencyKey: queryIdempotencyKey,
        documentFingerprint: queryDocumentFingerprint,
      );
      if (!mounted) return;
      _stopScanningAnimation();
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedVaultEpoch ||
          (authMgr != null &&
              capturedPatientId != null &&
              authMgr.confirmedAttributionPatientId != capturedPatientId)) {
        setState(() {
          _isLoading = false;
          _statusMessage = null;
        });
        return;
      }

      if (capturedPatientId != null &&
          ledgerState.patientId != null &&
          ledgerState.patientId!.trim().isNotEmpty &&
          ledgerState.patientId!.trim() != capturedPatientId) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _serverOcrInProgress = false;
          _isRetryable = false;
          _statusMessage = null;
          _errorMessage =
              "LabLedger belongs to a different patient session. Discarded.";
        });
        return;
      }

      if (expectedCycleId != null &&
          expectedCycleId.isNotEmpty &&
          ledgerState.cycleId.isNotEmpty &&
          ledgerState.cycleId != expectedCycleId) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _serverOcrInProgress = false;
          _isRetryable = false;
          _statusMessage = null;
          _errorMessage =
              "LabLedger belongs to cycle ${ledgerState.cycleId}, not expected cycle $expectedCycleId. Discarded.";
        });
        return;
      }

      if (ledgerState.isLabOcrInFlight ||
          ledgerState.latestOcrStatus == 'in_flight') {
        if (pendingOp != null && capturedPatientId != null) {
          final updated = pendingOp.copyWith(
            serverOperationId: ledgerState.inFlightLabOcrOperationId ??
                ledgerState.latestOcrOperationId ??
                pendingOp.serverOperationId,
            serverDocumentFingerprint:
                ledgerState.inFlightLabOcrDocumentFingerprint ??
                    ledgerState.latestOcrDocumentFingerprint ??
                    pendingOp.serverDocumentFingerprint,
            status: 'server_processing',
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          );
          _pendingLabOcrOp = updated;
          await vault.savePendingLabOcrOperation(
            updated,
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedVaultEpoch,
          );
        }
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _serverOcrInProgress = true;
          _isRetryable = false;
          _statusMessage = null;
          _errorMessage =
              "Server Vision OCR is still processing on server. Do not re-upload yet.";
        });
        return;
      }

      vault.updateLabLedgerSnapshot(
        ledgerState,
        expectedPatientId: capturedPatientId,
        expectedSessionEpoch: capturedVaultEpoch,
      );

      // 4. Operation-level verification (C2-D3.2 / C2-D3.3)
      final String? srvIdemKey = (ledgerState.latestOcrIdempotencyKey ??
              sched?.latestOcrIdempotencyKey)
          ?.trim();
      final String? srvOpId =
          (ledgerState.latestOcrOperationId ?? sched?.latestOcrOperationId)
              ?.trim();
      final String? srvStatus =
          (ledgerState.latestOcrStatus ?? sched?.latestOcrStatus)?.trim();
      final List<LabDocumentStatusSummary> recoveredDocs =
          ledgerState.documents.isNotEmpty
              ? ledgerState.documents
              : (sched?.documents ?? const []);
      final List<VisionOcrMarkerItem> recoveredConfirmed =
          ledgerState.latestOcrConfirmedMarkers.isNotEmpty
              ? ledgerState.latestOcrConfirmedMarkers
              : (sched?.latestOcrConfirmedMarkers ?? const []);
      final List<VisionOcrMarkerItem> recoveredUnconfirmed =
          ledgerState.latestOcrUnconfirmedMarkers.isNotEmpty
              ? ledgerState.latestOcrUnconfirmedMarkers
              : (sched?.latestOcrUnconfirmedMarkers ?? const []);
      final bool recoveredHasPartialErrors =
          ledgerState.latestOcrHasPartialErrors ||
              (sched?.latestOcrHasPartialErrors ?? false) ||
              srvStatus == 'partial_success' ||
              recoveredDocs.any((d) => d.hasError);

      final bool hasServerOperationFields =
          (srvIdemKey != null && srvIdemKey.isNotEmpty) ||
              (srvOpId != null && srvOpId.isNotEmpty) ||
              ledgerState.matchedOcrOperationFound ||
              (sched?.matchedOcrOperationFound ?? false);

      bool operationIdentityMatched = false;
      bool explicitOperationMismatch = false;

      if (pendingOp != null) {
        if (queryIdempotencyKey != null &&
            queryIdempotencyKey.isNotEmpty &&
            srvIdemKey != null &&
            srvIdemKey.isNotEmpty) {
          if (srvIdemKey == queryIdempotencyKey) {
            operationIdentityMatched = true;
          } else {
            explicitOperationMismatch = true;
          }
        }
        if (!operationIdentityMatched &&
            !explicitOperationMismatch &&
            queryOperationId != null &&
            queryOperationId.isNotEmpty &&
            srvOpId != null &&
            srvOpId.isNotEmpty) {
          if (srvOpId == queryOperationId) {
            operationIdentityMatched = true;
          } else {
            explicitOperationMismatch = true;
          }
        }
        if (!operationIdentityMatched &&
            !explicitOperationMismatch &&
            (ledgerState.matchedOcrOperationFound ||
                (sched?.matchedOcrOperationFound ?? false))) {
          operationIdentityMatched = true;
        }
        if (!operationIdentityMatched &&
            !explicitOperationMismatch &&
            pendingOp.fileHashes.isNotEmpty &&
            recoveredDocs.isNotEmpty) {
          final docHashes = recoveredDocs
              .map((d) => d.fileSha256.trim())
              .where((h) => h.isNotEmpty)
              .toSet();
          if (docHashes.isNotEmpty &&
              pendingOp.fileHashes.every((h) => docHashes.contains(h))) {
            operationIdentityMatched = true;
          }
        }
      }

      if (explicitOperationMismatch) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _serverOcrInProgress = false;
          _isRetryable = _pendingUploadFiles.isNotEmpty && !_isOcrMismatchBlocked;
          _statusMessage = null;
          _errorMessage =
              "Latest OCR operation on server belongs to a different upload batch. Completion of this pending upload is not confirmed.";
        });
        return;
      }

      if (operationIdentityMatched) {
        if (srvStatus == 'error') {
          final errDoc = recoveredDocs.where((d) => d.hasError).toList();
          final errDetail =
              errDoc.isNotEmpty && errDoc.first.errorMessage != null
                  ? errDoc.first.errorMessage!
                  : 'All documents in the batch failed OCR processing on the server.';
          if (pendingOp != null && capturedPatientId != null) {
            final updated = pendingOp.copyWith(
              serverOperationId: srvOpId ?? pendingOp.serverOperationId,
              serverDocumentFingerprint:
                  ledgerState.latestOcrDocumentFingerprint ??
                      pendingOp.serverDocumentFingerprint,
              status: 'error',
              documents: recoveredDocs,
              lastError: errDetail,
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            );
            _pendingLabOcrOp = updated;
            await vault.savePendingLabOcrOperation(
              updated,
              expectedPatientId: capturedPatientId,
              expectedSessionEpoch: capturedVaultEpoch,
            );
          }
          if (!mounted) return;
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = false;
            _serverOcrInProgress = false;
            _activeDocuments = List.from(recoveredDocs);
            _hasPartialErrors = true;
            _isRetryable = _pendingUploadFiles.isNotEmpty;
            _statusMessage = null;
            _errorMessage = "Server OCR operation failed: $errDetail";
          });
          return;
        }

        final bool hasUnconfirmed = recoveredUnconfirmed.isNotEmpty;
        final bool needsUserReview = hasUnconfirmed || recoveredHasPartialErrors;

        if (needsUserReview && pendingOp != null && capturedPatientId != null) {
          final reviewOp = pendingOp.copyWith(
            serverOperationId: srvOpId ?? pendingOp.serverOperationId,
            reportId: ledgerState.latestOcrReportId ??
                sched?.latestOcrReportId ??
                pendingOp.reportId,
            serverDocumentFingerprint:
                ledgerState.latestOcrDocumentFingerprint ??
                    sched?.latestOcrDocumentFingerprint ??
                    pendingOp.serverDocumentFingerprint,
            status: 'awaiting_user_review',
            hasPartialErrors: recoveredHasPartialErrors,
            confirmedMarkers: recoveredConfirmed,
            unconfirmedMarkers: recoveredUnconfirmed,
            documents: recoveredDocs,
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
            clearLastError: true,
          );
          _pendingLabOcrOp = reviewOp;
          await vault.savePendingLabOcrOperation(
            reviewOp,
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedVaultEpoch,
          );
        } else {
          await vault.clearPendingLabOcrOperation(
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedVaultEpoch,
          );
          _pendingLabOcrOp = null;
        }

        if (!mounted) return;

        if (!recoveredHasPartialErrors) {
          if (pendingOp != null) {
            _processedFileHashes.addAll(pendingOp.fileHashes);
          }
          _pendingUploadFiles = [];
          _fileName = _formatSelectedFilesLabel(_pendingUploadFiles);
        }

        final int okDocsCount = recoveredDocs.where((d) => !d.hasError).length;
        final int errDocsCount = recoveredDocs.where((d) => d.hasError).length;
        final String recoveredSummary;
        if (recoveredHasPartialErrors) {
          recoveredSummary =
              "Recovered partial OCR batch ($okDocsCount processed, $errDocsCount failed; ${recoveredConfirmed.length} confirmed, ${recoveredUnconfirmed.length} require manual verification).";
        } else if (hasUnconfirmed) {
          recoveredSummary =
              "Recovered OCR result (${recoveredConfirmed.length} confirmed, ${recoveredUnconfirmed.length} indicator(s) require manual verification).";
        } else {
          final Set<String> baselineObsIds =
              pendingOp?.baselineObservationIds.toSet() ?? const <String>{};
          final int newObsCount = ledgerState.observationsHistory
              .where((obs) => !baselineObsIds.contains(obs.observationId))
              .length;
          recoveredSummary =
              "Server LabLedger synchronized (v${ledgerState.ledgerVersion}, +$newObsCount new observation(s)). No re-upload needed.";
        }

        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = false;
          _serverOcrInProgress = false;
          _isOcrMismatchBlocked = false;
          _isRetryable = false;
          _errorMessage = null;
          _activeConfirmedMarkers = _mergeConfirmedMarkers(
            _activeConfirmedMarkers,
            recoveredConfirmed,
          );
          _activeUnconfirmedMarkers = List.from(recoveredUnconfirmed);
          _activeDocuments = _mergeProcessedDocuments(
            _activeDocuments,
            recoveredDocs,
          );
          _hasPartialErrors = recoveredHasPartialErrors;
          _statusMessage = recoveredSummary;
        });

        if (!recoveredHasPartialErrors && _canActivateConsilium(vault)) {
          _startVerifiedAgentsWaveAndActivateSequence(playHapticAndPulse: true);
        }
        return;
      }

      // 5. Fallback for legacy mocks / legacy pending records
      final Set<String> baselineObsIds =
          pendingOp?.baselineObservationIds.toSet() ?? const <String>{};
      final int newObsCount = ledgerState.observationsHistory
          .where((obs) => !baselineObsIds.contains(obs.observationId))
          .length;

      final bool legacyFallbackAllowed = !hasServerOperationFields &&
          (queryIdempotencyKey == null ||
              (ledgerState.latestOcrIdempotencyKey == null &&
                  ledgerState.latestOcrOperationId == null &&
                  ledgerState.latestOcrStatus == null));

      final bool confirmedNewLedgerChange = legacyFallbackAllowed &&
          pendingOp != null &&
          pendingOp.baselineKnown &&
          (ledgerState.ledgerVersion > pendingOp.baselineLedgerVersion ||
              newObsCount > 0);

      if (confirmedNewLedgerChange) {
        await vault.clearPendingLabOcrOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
        if (!mounted) return;
        _processedFileHashes.addAll(pendingOp.fileHashes);
        _pendingUploadFiles = [];
        _fileName = _formatSelectedFilesLabel(_pendingUploadFiles);
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = false;
          _serverOcrInProgress = false;
          _pendingLabOcrOp = null;
          _isRetryable = false;
          _errorMessage = null;
          _statusMessage =
              "Server LabLedger synchronized (v${ledgerState.ledgerVersion}, +$newObsCount new observation(s)). No re-upload needed.";
        });
        if (_canActivateConsilium(vault)) {
          _startVerifiedAgentsWaveAndActivateSequence(playHapticAndPulse: true);
        }
      } else {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _serverOcrInProgress = false;
          _isRetryable = _pendingUploadFiles.isNotEmpty && !_isOcrMismatchBlocked;
          _statusMessage = null;
          _errorMessage =
              "Existing LabLedger synced (v${ledgerState.ledgerVersion}), but completion of this specific upload could not be confirmed by server (no matching operation/fingerprint ID in /labs/state).";
        });
      }
    } on AegisNetworkException catch (e) {
      if (!mounted) return;
      _stopScanningAnimation();
      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = true;
        _statusMessage = null;
        _errorMessage =
            "Network error while checking OCR status: ${e.message}.";
      });
    } on AegisTimeoutException catch (e) {
      if (!mounted) return;
      _stopScanningAnimation();
      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = true;
        _statusMessage = null;
        _errorMessage = "Timed out checking OCR status: ${e.message}.";
      });
    } on AegisApiException catch (e) {
      if (!mounted) return;
      _stopScanningAnimation();
      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = true;
        _statusMessage = null;
        _errorMessage = "Could not verify OCR status on server: ${e.message}.";
      });
    } catch (e) {
      if (!mounted) return;
      _stopScanningAnimation();
      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = true;
        _statusMessage = null;
        _errorMessage = "OCR status check error: $e";
      });
    }
  }

  @visibleForTesting
  Future<void> checkLabOcrStatusFromServerForTesting() =>
      _checkLabOcrStatusFromServer();

  @visibleForTesting
  Future<void> retryFailedDocumentsForTesting() => _retryFailedDocumentsOnly();

  String _resolveDocDisplayName(LabDocumentStatusSummary doc, int index) {
    final mapped = _filenameBySha256[doc.fileSha256];
    if (mapped != null && mapped.isNotEmpty) return mapped;
    final pending = _pendingLabOcrOp;
    if (pending != null) {
      final hashIdx = pending.fileHashes.indexOf(doc.fileSha256);
      if (hashIdx >= 0 && hashIdx < pending.filenames.length) {
        return pending.filenames[hashIdx];
      }
      if (index < pending.filenames.length) {
        return pending.filenames[index];
      }
    }
    return 'Document #${index + 1} (${doc.mimeType})';
  }

  /// Retries ONLY the failed documents from a `partial_success` batch as a new logical operation
  /// with a newly minted `Idempotency-Key` (never reusing the partial batch's `Idempotency-Key`!).
  Future<void> _retryFailedDocumentsOnly() async {
    if (_isLoading) return;
    final failedHashes = _activeDocuments
        .where((d) => d.hasError)
        .map((d) => d.fileSha256.trim())
        .where((h) => h.isNotEmpty)
        .toSet();
    final sourceFiles = _pendingUploadFiles.isNotEmpty
        ? _pendingUploadFiles
        : _lastBatchUploadFiles;
    if (failedHashes.isEmpty || sourceFiles.isEmpty) return;

    final filteredFiles = <XFile>[];
    for (final file in sourceFiles) {
      try {
        final bytes = await file.readAsBytes();
        final hash = sha256BytesHex(bytes);
        if (failedHashes.contains(hash)) {
          filteredFiles.add(file);
        }
      } catch (_) {}
    }
    if (filteredFiles.isEmpty) return;

    if (!mounted) return;
    setState(() {
      _pendingUploadFiles = filteredFiles;
      _fileName = _formatSelectedFilesLabel(_pendingUploadFiles);
    });
    await _startParsing(forceNewOperationIdentity: true);
  }

  Future<void> _confirmUnconfirmedMarker(VisionOcrMarkerItem marker) async {
    if (_isLoading) return;
    final client = widget.apiClient ?? context.read<AegisApiClient>();
    final vault = context.read<VaultService>();
    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;

    setState(() {
      _isLoading = true;
      _statusMessage = 'Confirming "${marker.originalName}" in LabLedger...';
      _errorMessage = null;
    });

    try {
      final String rawTrimmed = marker.rawValue.trim();
      final bool isPurelyNumeric =
          RegExp(r'^-?\d+([.,]\d+)?$').hasMatch(rawTrimmed);
      final dynamic safeValue = isPurelyNumeric
          ? (double.tryParse(rawTrimmed.replaceAll(',', '.')) ?? rawTrimmed)
          : rawTrimmed;
      await client.submitManualLabEdit(
        mutations: [
          {
            'marker_key': marker.markerKey,
            'display_name': marker.originalName,
            'event_type': 'new_study',
            'value': safeValue,
            if (marker.unit != null) 'unit': marker.unit,
            if (marker.sampleDate != null) 'sample_date': marker.sampleDate,
            if (marker.referenceRange != null)
              'reference_range': marker.referenceRange!.toApiJson(),
            'category_id': marker.categoryId,
            'is_user_corrected': true,
            'correction_reason': 'Confirmed by patient after OCR verification',
          },
        ],
      );

      LabLedgerStateResponse? updatedLedger;
      try {
        updatedLedger = await client.getLabLedgerState();
      } catch (_) {}

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch) {
        return;
      }

      if (updatedLedger != null) {
        vault.updateLabLedgerSnapshot(
          updatedLedger,
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedEpoch,
        );
      }

      final remainingUnconfirmed = _activeUnconfirmedMarkers
          .where((m) => !(m.markerKey == marker.markerKey &&
              m.originalName == marker.originalName &&
              m.rawValue == marker.rawValue))
          .toList();
      final updatedConfirmed =
          _mergeConfirmedMarkers(_activeConfirmedMarkers, [marker]);

      final pending = _pendingLabOcrOp;
      if (pending != null && capturedPatientId != null) {
        if (remainingUnconfirmed.isEmpty && !_hasPartialErrors) {
          await vault.clearPendingLabOcrOperation(
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedEpoch,
          );
          _pendingLabOcrOp = null;
        } else {
          final updatedOp = pending.copyWith(
            confirmedMarkers: updatedConfirmed,
            unconfirmedMarkers: remainingUnconfirmed,
            updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
          );
          _pendingLabOcrOp = updatedOp;
          await vault.savePendingLabOcrOperation(
            updatedOp,
            expectedPatientId: capturedPatientId,
            expectedSessionEpoch: capturedEpoch,
          );
        }
      }

      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _activeConfirmedMarkers = updatedConfirmed;
        _activeUnconfirmedMarkers = remainingUnconfirmed;
        _statusMessage =
            'Confirmed "${marker.originalName}" (${marker.rawValue}).';
      });
      if (_canActivateConsilium(vault)) {
        _startVerifiedAgentsWaveAndActivateSequence(playHapticAndPulse: true);
      }
    } on AegisApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _errorMessage =
            'Failed to confirm "${marker.originalName}": ${e.message}';
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _errorMessage = 'Error confirming marker: $e';
      });
    }
  }

  AuthSessionManager? _tryReadAuthManager() {
    try {
      return context.read<AuthSessionManager>();
    } catch (_) {
      return null;
    }
  }

  VaultService? _tryReadVaultService({bool listen = false}) {
    try {
      return Provider.of<VaultService?>(context, listen: listen);
    } catch (_) {
      return null;
    }
  }

  VitalsSyncQueue? _tryReadSyncQueue({bool listen = false}) {
    try {
      return Provider.of<VitalsSyncQueue?>(context, listen: listen);
    } catch (_) {
      return null;
    }
  }

  bool _hasUnsyncedVitals() {
    final syncQueue = _tryReadSyncQueue();
    if (syncQueue == null) return false;
    return syncQueue.activePatientPendingItems.isNotEmpty;
  }

  void _handleBackNavigation() {
    if (_isLoading || _isLaunchingConsilium) return;
    if (widget.onBack != null) {
      widget.onBack!();
      return;
    }
    Navigator.of(context).maybePop();
  }

  void _navigateToConsilium() {
    if (!mounted || widget.managedByRootGate) {
      // RootGateScreen listens to VaultService labs marker and transitions cleanly.
      return;
    }
    Navigator.pushAndRemoveUntil(
      context,
      MaterialPageRoute(builder: (context) => const AegisConsiliumScreen()),
      (r) => false,
    );
  }

  bool _isM1Ready(VaultService? vault) {
    if (vault == null) return false;
    if (vault.isAnamnesisSynced) return true;
    if (_serverCascadeStatus?.hasPreparatoryAnamnesis == true) return true;
    final cycleId = vault.activeOnboardingCycleId ??
        vault.anamnesisCycleId ??
        vault.consiliumCycleId;
    return cycleId != null && cycleId.trim().isNotEmpty;
  }

  bool _hasVerifiedEcgForActiveCycle(VaultService? vault) {
    if (_serverCascadeStatus?.hasPreparatoryEcg == true) return true;
    if (vault == null) return false;
    final String? activeCycle =
        vault.activeOnboardingCycleId ??
        vault.anamnesisCycleId ??
        vault.consiliumCycleId;

    final global = vault.getSystemContext('global');
    if (activeCycle != null &&
        activeCycle.isNotEmpty &&
        global['server_has_preparatory_ecg_cycle_id'] == activeCycle) {
      return true;
    }

    final sw = vault.getSmartWatchData();
    final ecgStatus = sw['ecg_status'];
    if (ecgStatus is Map) {
      final String? statusCycle = ecgStatus['cycle_id']?.toString();
      final String? quality =
          ecgStatus['recording_quality']?.toString().toLowerCase();
      final bool cycleMatches = activeCycle == null ||
          activeCycle.isEmpty ||
          statusCycle == null ||
          statusCycle.isEmpty ||
          statusCycle == activeCycle;
      if (cycleMatches &&
          quality != 'unreadable' &&
          quality != 'poor' &&
          ecgStatus['value'] != null &&
          ecgStatus['value'].toString().trim().isNotEmpty) {
        return true;
      }
    }

    final latestRec = vault.latestEcgRecord;
    if (latestRec != null && latestRec['intake_version'] != null) {
      final String? recCycle = latestRec['cycle_id']?.toString();
      final String? quality =
          latestRec['recording_quality']?.toString().toLowerCase();
      final bool cycleMatches = activeCycle == null ||
          activeCycle.isEmpty ||
          recCycle == null ||
          recCycle.isEmpty ||
          recCycle == activeCycle;
      if (cycleMatches && quality != 'unreadable' && quality != 'poor') {
        return true;
      }
    }

    return false;
  }

  bool _isVitalsOrEcgPresent(VaultService? vault) {
    if (vault == null) return false;
    if (_hasUnsyncedVitals()) return false;

    final cycleId = vault.activeOnboardingCycleId ??
        vault.anamnesisCycleId ??
        vault.consiliumCycleId;
    final global = vault.getSystemContext('global');

    if (_serverCascadeStatus?.hasPreparatoryVitals == false ||
        _serverCascadeStatus?.consiliumMissingRequirements
                .contains('missing_vitals') ==
            true ||
        _serverCascadeStatus?.consiliumMissingRequirements
                .contains('invalid_vitals') ==
            true) {
      return false;
    }
    if (cycleId != null &&
        cycleId.isNotEmpty &&
        global['server_missing_preparatory_vitals_cycle_id'] == cycleId) {
      return false;
    }
    if (_serverCascadeStatus?.hasPreparatoryVitals == true) return true;
    if (cycleId != null &&
        cycleId.isNotEmpty &&
        global['server_has_preparatory_vitals_cycle_id'] == cycleId) {
      return true;
    }

    if (vault.isOnboardingTelemetryDoneForCycle(cycleId)) return true;
    if (vault.systolic != null &&
        vault.diastolic != null &&
        vault.pulse != null &&
        vault.spo2 != null) {
      return true;
    }
    return global['baseline_resting_hr_bpm'] != null &&
        global['baseline_systolic_bp'] != null;
  }

  int _confirmedBiomarkersCount(VaultService? vault) {
    final Set<String> keys = {};
    for (final m in _activeConfirmedMarkers) {
      final k = m.markerKey.trim().isNotEmpty
          ? m.markerKey.trim()
          : m.originalName.trim();
      if (k.isNotEmpty) keys.add(k);
    }
    if (vault != null) {
      for (final k in vault.activeLabMarkers.keys) {
        if (k.trim().isNotEmpty) keys.add(k.trim());
      }
    }
    return keys.length;
  }

  bool _hasServerConfirmedLabs(VaultService? vault) {
    if (_confirmedBiomarkersCount(vault) > 0) return true;
    if (_activeDocuments.any((d) => !d.hasError)) return true;
    if (_processedFileHashes.isNotEmpty) return true;
    if (_serverCascadeStatus?.hasPreparatoryLabs == true) return true;
    if (vault != null) {
      final String? activeCycle =
          vault.activeOnboardingCycleId ??
          vault.anamnesisCycleId ??
          vault.consiliumCycleId;
      final global = vault.getSystemContext('global');
      if (activeCycle != null &&
          activeCycle.isNotEmpty &&
          global['server_has_preparatory_labs_cycle_id'] == activeCycle) {
        return true;
      }
      final cached = vault.cachedLabLedgerState;
      if (cached != null &&
          (activeCycle == null ||
              activeCycle.isEmpty ||
              cached.cycleId.isEmpty ||
              cached.cycleId == activeCycle) &&
          (cached.activeMarkers.isNotEmpty ||
              cached.documents.any((d) => !d.hasError) ||
              cached.ledgerVersion > 0)) {
        return true;
      }
    }
    return false;
  }

  /// Authoritative count `N` of server-confirmed extracted pages/biomarkers
  /// used in `✓ Labs (N)` and `N pages extracted & merged`.
  /// Strictly derived from server-confirmed data, never from `_pendingUploadFiles.length`.
  int _confirmedServerCount(VaultService? vault) {
    final int okDocs = _activeDocuments.where((d) => !d.hasError).length;
    final int ledgerDocs = vault?.cachedLabLedgerState?.documents
            .where((d) => !d.hasError)
            .length ??
        0;
    final int hashCount = _processedFileHashes.length;
    final int docCount = math.max(okDocs, math.max(ledgerDocs, hashCount));
    if (docCount > 0) return docCount;
    final int markerCount = _confirmedBiomarkersCount(vault);
    if (markerCount > 0) return markerCount;
    if (_hasServerConfirmedLabs(vault)) return 1;
    return 0;
  }

  /// C4-E.2 & C4-E.4: ACTIVATE CONSILIUM is only enabled when M1 is ready,
  /// Baseline Vitals are completed & synchronized (`_isVitalsOrEcgPresent(vault)`),
  /// Labs have been confirmed by server OCR (`VERIFIED`), and there are no staged/in-flight/failed OCR batches.
  bool _canActivateConsilium(VaultService? vault) {
    if (!_isM1Ready(vault)) return false;
    if (!_isVitalsOrEcgPresent(vault)) return false;
    if (!_hasServerConfirmedLabs(vault)) return false;
    if (_pendingUploadFiles.isNotEmpty) return false;
    if (_isLoading || _serverOcrInProgress) return false;
    if (_isShowingConfirmedPulse) return false;
    if (_isOcrStatusUncertain || _isOcrMismatchBlocked) return false;
    if (_hasPartialErrors) return false;
    if (_isLaunchingConsilium || _isActivationModalOpen) return false;
    if (_serverCascadeStatus?.isPrimaryConsiliumInFlight == true) return false;
    final pendingOp = _pendingLabOcrOp;
    if (pendingOp != null &&
        (pendingOp.status == 'in_flight' ||
            pendingOp.status == 'server_processing' ||
            pendingOp.status == 'uncertain_timeout' ||
            pendingOp.status == 'mismatch_blocked' ||
            pendingOp.status == 'error')) {
      return false;
    }
    return true;
  }

  LabReportsVaultVisualState _resolveVaultVisualState(VaultService? vault) {
    if (_isLoading || _serverOcrInProgress) {
      return LabReportsVaultVisualState.activeScanning;
    }
    if (_isShowingConfirmedPulse) {
      return LabReportsVaultVisualState.confirmed;
    }
    if (_pendingUploadFiles.isNotEmpty) {
      return LabReportsVaultVisualState.staged;
    }
    if (_hasServerConfirmedLabs(vault) &&
        !_isOcrStatusUncertain &&
        !_isOcrMismatchBlocked &&
        !_hasPartialErrors) {
      return LabReportsVaultVisualState.verifiedReady;
    }
    return LabReportsVaultVisualState.empty;
  }

  Future<void> _handleActivateConsiliumButtonTap(
    VaultService? vault,
    LabReportsVaultVisualState visualState,
  ) async {
    if (_canActivateConsilium(vault)) {
      await _openActivateConsiliumConfirmationModal();
      return;
    }

    // Section 13: Interactive HUD reaction on blocked ACTIVATE CONSILIUM button
    if (visualState == LabReportsVaultVisualState.activeScanning ||
        visualState == LabReportsVaultVisualState.confirmed ||
        _isLoading ||
        _serverOcrInProgress) {
      // Scenario C — SCANNING
      _showInteractiveHud(
        message: 'Please wait for OCR processing to complete',
        accentColor: DataConsiliumDesignTokens.accentCyan,
      );
      _triggerTelemetryConsoleCyanHighlight();
      return;
    }

    if (visualState == LabReportsVaultVisualState.staged ||
        _pendingUploadFiles.isNotEmpty ||
        _isOcrStatusUncertain ||
        _isOcrMismatchBlocked ||
        _hasPartialErrors) {
      // Scenario B — STAGED
      _showInteractiveHud(
        message: 'Run OCR analysis to prepare Vault first',
        accentColor: DataConsiliumDesignTokens.amberAttention,
      );
      _triggerRunOcrHaloBoost();
      return;
    }

    if (_hasServerConfirmedLabs(vault) && !_isVitalsOrEcgPresent(vault)) {
      final syncQueue = _tryReadSyncQueue();
      if (syncQueue != null &&
          syncQueue.activePatientPendingItems.isNotEmpty) {
        unawaited(syncQueue.flush(ignoreBackoff: true));
        _showInteractiveHud(
          message: 'Baseline vitals are not synced to server yet',
          accentColor: DataConsiliumDesignTokens.amberAttention,
        );
        return;
      }
      _showInteractiveHud(
        message: 'Complete and sync 4 Baseline Vitals before activation',
        accentColor: DataConsiliumDesignTokens.amberAttention,
      );
      return;
    }

    // Scenario A — EMPTY
    _showInteractiveHud(
      message: 'Upload lab report photos to start OCR',
      accentColor: DataConsiliumDesignTokens.amberAttention,
    );
    _triggerEmptyDropzoneAmberHighlight();
  }

  Future<void> _openFullscreenPreview(XFile file, int index) async {
    Uint8List? bytes = _stagedFileBytesByIdentity[identityHashCode(file)];
    if (bytes == null || bytes.isEmpty) {
      try {
        bytes = await file.readAsBytes();
        if (bytes.isNotEmpty) {
          _stagedFileBytesByIdentity[identityHashCode(file)] = bytes;
        }
      } catch (_) {}
    }
    if (!mounted) return;
    final bool isPdf = _isPdfFile(file);
    final String title = _displayNameForXFile(file);

    await showGeneralDialog<void>(
      context: context,
      barrierDismissible: true,
      barrierLabel: 'Close document preview',
      barrierColor:
          DataConsiliumDesignTokens.bgPrimary.withValues(alpha: 0.95),
      transitionDuration: _reduceMotion
          ? Duration.zero
          : const Duration(milliseconds: 180),
      pageBuilder: (dialogContext, animation, secondaryAnimation) {
        return Material(
          color: DataConsiliumDesignTokens.bgPrimary.withValues(alpha: 0.95),
          child: SafeArea(
            child: Stack(
              key: const Key('lab_document_fullscreen_preview'),
              children: [
                Positioned.fill(
                  child: InteractiveViewer(
                    key: const Key('lab_document_interactive_viewer'),
                    minScale: 0.8,
                    maxScale: 5.0,
                    panEnabled: true,
                    scaleEnabled: true,
                    child: Center(
                      child: Padding(
                        padding: const EdgeInsets.all(24),
                        child: _buildFullscreenDocumentSurface(
                          file: file,
                          bytes: bytes,
                          isPdf: isPdf,
                          title: title,
                        ),
                      ),
                    ),
                  ),
                ),
                Positioned(
                  top: 12,
                  left: 16,
                  right: 64,
                  child: Text(
                    title,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontFamily: 'Courier',
                      color: DataConsiliumDesignTokens.textPrimarySoft,
                      fontSize: 13,
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                ),
                Positioned(
                  top: 8,
                  right: 14,
                  child: InkWell(
                    key: const Key('fullscreen_preview_close_button'),
                    borderRadius: BorderRadius.circular(18),
                    onTap: () => Navigator.of(dialogContext).pop(),
                    child: Container(
                      width: 36,
                      height: 36,
                      alignment: Alignment.center,
                      decoration: BoxDecoration(
                        color: DataConsiliumDesignTokens.surfaceDisabled,
                        shape: BoxShape.circle,
                        border: Border.all(
                          color: DataConsiliumDesignTokens.borderDefault,
                        ),
                      ),
                      child: const Icon(
                        Icons.close,
                        size: 18,
                        color: DataConsiliumDesignTokens.textPrimary,
                      ),
                    ),
                  ),
                ),
              ],
            ),
          ),
        );
      },
    );
  }

  Widget _buildFullscreenDocumentSurface({
    required XFile file,
    required Uint8List? bytes,
    required bool isPdf,
    required String title,
  }) {
    if (!isPdf && bytes != null && bytes.length > 32) {
      return ClipRRect(
        borderRadius: BorderRadius.circular(12),
        child: Image.memory(
          bytes,
          fit: BoxFit.contain,
          errorBuilder: (_, _, _) =>
              _buildDocumentGraphicFallback(title: title, isPdf: false, large: true),
        ),
      );
    }
    return _buildDocumentGraphicFallback(title: title, isPdf: isPdf, large: true);
  }

  Widget _buildDocumentGraphicFallback({
    required String title,
    required bool isPdf,
    bool large = false,
  }) {
    return Container(
      width: large ? 310 : double.infinity,
      height: large ? 420 : double.infinity,
      padding: EdgeInsets.all(large ? 20 : 6),
      decoration: BoxDecoration(
        color: DataConsiliumDesignTokens.surfaceConsole,
        borderRadius: BorderRadius.circular(large ? 14 : 9),
        border: Border.all(
          color: DataConsiliumDesignTokens.borderAccent,
          width: 1,
        ),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        mainAxisAlignment: MainAxisAlignment.spaceBetween,
        children: [
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              Icon(
                isPdf
                    ? Icons.picture_as_pdf_outlined
                    : Icons.find_in_page_outlined,
                size: large ? 24 : 13,
                color: DataConsiliumDesignTokens.accentCyan,
              ),
              Container(
                padding: EdgeInsets.symmetric(
                  horizontal: large ? 8 : 4,
                  vertical: large ? 3 : 1,
                ),
                decoration: BoxDecoration(
                  color: DataConsiliumDesignTokens.chipActiveBg,
                  borderRadius: BorderRadius.circular(4),
                ),
                child: Text(
                  isPdf ? 'PDF' : 'IMG',
                  style: TextStyle(
                    fontFamily: 'Courier',
                    color: DataConsiliumDesignTokens.accentCyan,
                    fontSize: large ? 11 : 7.5,
                    fontWeight: FontWeight.w700,
                  ),
                ),
              ),
            ],
          ),
          Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Container(
                height: large ? 6 : 2.5,
                width: large ? 180 : 42,
                decoration: BoxDecoration(
                  color: DataConsiliumDesignTokens.borderAccent,
                  borderRadius: BorderRadius.circular(2),
                ),
              ),
              SizedBox(height: large ? 8 : 3),
              Container(
                height: large ? 6 : 2.5,
                width: large ? 220 : 52,
                decoration: BoxDecoration(
                  color: DataConsiliumDesignTokens.borderDefault,
                  borderRadius: BorderRadius.circular(2),
                ),
              ),
              SizedBox(height: large ? 8 : 3),
              Container(
                height: large ? 6 : 2.5,
                width: large ? 150 : 34,
                decoration: BoxDecoration(
                  color: DataConsiliumDesignTokens.borderDefault,
                  borderRadius: BorderRadius.circular(2),
                ),
              ),
            ],
          ),
          if (large)
            Text(
              title,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(
                color: DataConsiliumDesignTokens.textSecondary,
                fontSize: 13,
                fontWeight: FontWeight.w500,
              ),
            )
          else
            const SizedBox(height: 10),
        ],
      ),
    );
  }

  Future<void> _openActivateConsiliumConfirmationModal() async {
    final vault = _tryReadVaultService();
    if (!_canActivateConsilium(vault)) return;

    final int confirmedLabsCount = _confirmedServerCount(vault);
    final bool hasVitalsOrEcg = _isVitalsOrEcgPresent(vault);
    final bool hasVerifiedEcg = _hasVerifiedEcgForActiveCycle(vault);
    final int unconfirmedCount = _activeUnconfirmedMarkers.length;

    setState(() {
      _isActivationModalOpen = true;
    });

    bool? shouldLaunch;
    try {
      shouldLaunch = await showGeneralDialog<bool>(
        context: context,
        barrierDismissible: true,
        barrierLabel: 'Confirm Consilium Activation',
        barrierColor: Colors.black.withValues(alpha: 0.78),
        transitionDuration: _reduceMotion
            ? Duration.zero
            : const Duration(milliseconds: 150),
        pageBuilder: (modalContext, animation, secondaryAnimation) {
          return Center(
            child: Material(
              color: Colors.transparent,
              child: Container(
                key: const Key('activate_consilium_confirmation_modal'),
                width: 356,
                margin: const EdgeInsets.symmetric(horizontal: 20),
                padding: const EdgeInsets.all(22),
                decoration: BoxDecoration(
                  color: _cardSurface,
                  borderRadius: BorderRadius.circular(18),
                  border: Border.all(
                    color: _cyanPrimary.withValues(alpha: 0.55),
                    width: 1.2,
                  ),
                  boxShadow: [
                    BoxShadow(
                      color: _cyanPrimary.withValues(alpha: 0.14),
                      blurRadius: 24,
                      spreadRadius: 1,
                    ),
                  ],
                ),
                child: SingleChildScrollView(
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      const Text(
                        'AEGIS // LAUNCH VERIFICATION',
                        style: TextStyle(
                          color: _cyanPrimary,
                          fontSize: 10,
                          fontWeight: FontWeight.w700,
                          letterSpacing: 1.8,
                        ),
                      ),
                      const SizedBox(height: 8),
                      const Text(
                        'Confirm Consilium Activation',
                        style: TextStyle(
                          color: Colors.white,
                          fontSize: 18,
                          fontWeight: FontWeight.w700,
                        ),
                      ),
                      const SizedBox(height: 8),
                      const Text(
                        '8 Organ Specialists, Deputy Chief Physician, and Chief Physician will synthesize your active medical cycle.',
                        style: TextStyle(
                          color: Colors.white70,
                          fontSize: 12.5,
                          height: 1.35,
                        ),
                      ),
                      const SizedBox(height: 16),
                      _buildModalInputRow(
                        label: 'Clinical Anamnesis (M1)',
                        statusText: 'VERIFIED',
                        isAvailable: true,
                      ),
                      const SizedBox(height: 8),
                      _buildModalInputRow(
                        label: hasVerifiedEcg
                            ? 'Baseline Vitals & ECG'
                            : 'Baseline Vitals',
                        statusText:
                            hasVitalsOrEcg ? 'READY' : 'OPTIONAL (OMITTED)',
                        isAvailable: hasVitalsOrEcg,
                      ),
                      const SizedBox(height: 8),
                      _buildModalInputRow(
                        label: 'Laboratory Biomarkers',
                        statusText: '$confirmedLabsCount CONFIRMED',
                        isAvailable: confirmedLabsCount > 0,
                      ),
                      if (unconfirmedCount > 0) ...[
                        const SizedBox(height: 10),
                        Container(
                          padding: const EdgeInsets.all(10),
                          decoration: BoxDecoration(
                            color: const Color(0xFF1F190E),
                            borderRadius: BorderRadius.circular(10),
                            border: Border.all(color: Colors.amber.shade700),
                          ),
                          child: Text(
                            '$unconfirmedCount unconfirmed OCR indicator(s) will be excluded unless manually confirmed before launch.',
                            style: TextStyle(
                              color: Colors.amber.shade200,
                              fontSize: 11.5,
                            ),
                          ),
                        ),
                      ],
                      const SizedBox(height: 20),
                      Row(
                        children: [
                          Expanded(
                            child: OutlinedButton(
                              key: const Key('cancel_consilium_modal_button'),
                              style: OutlinedButton.styleFrom(
                                foregroundColor: Colors.white70,
                                side: const BorderSide(color: _borderStandard),
                                padding:
                                    const EdgeInsets.symmetric(vertical: 13),
                                shape: RoundedRectangleBorder(
                                  borderRadius: BorderRadius.circular(11),
                                ),
                              ),
                              onPressed: () =>
                                  Navigator.of(modalContext).pop(false),
                              child: const Text(
                                'CANCEL',
                                style: TextStyle(
                                  fontSize: 12,
                                  fontWeight: FontWeight.w600,
                                  letterSpacing: 1.1,
                                ),
                              ),
                            ),
                          ),
                          const SizedBox(width: 12),
                          Expanded(
                            flex: 2,
                            child: ElevatedButton(
                              key: const Key('launch_consilium_modal_button'),
                              style: ElevatedButton.styleFrom(
                                backgroundColor: _cyanPrimary,
                                foregroundColor: _bgPrimary,
                                padding:
                                    const EdgeInsets.symmetric(vertical: 13),
                                shape: RoundedRectangleBorder(
                                  borderRadius: BorderRadius.circular(11),
                                ),
                              ),
                              onPressed: () =>
                                  Navigator.of(modalContext).pop(true),
                              child: const Text(
                                'LAUNCH CONSILIUM',
                                style: TextStyle(
                                  fontSize: 12.5,
                                  fontWeight: FontWeight.w800,
                                  letterSpacing: 1.1,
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
            ),
          );
        },
        transitionBuilder: (context, animation, secondaryAnimation, child) {
          return FadeTransition(
            opacity: CurvedAnimation(
              parent: animation,
              curve: Curves.easeOutCubic,
            ),
            child: child,
          );
        },
      );
    } finally {
      if (mounted) {
        setState(() {
          _isActivationModalOpen = false;
        });
      }
    }

    if (shouldLaunch == true) {
      await _confirmLaunchConsilium();
    }
  }

  Widget _buildModalInputRow({
    required String label,
    required String statusText,
    required bool isAvailable,
  }) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 9),
      decoration: BoxDecoration(
        color: _techBlockBg,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(
          color: isAvailable ? _borderAccent : _borderStandard,
        ),
      ),
      child: Row(
        children: [
          Icon(
            isAvailable ? Icons.check_circle_outline : Icons.info_outline,
            size: 15,
            color: isAvailable ? _cyanPrimary : Colors.white54,
          ),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              label,
              style: const TextStyle(
                color: Colors.white,
                fontSize: 12,
                fontWeight: FontWeight.w500,
              ),
            ),
          ),
          Text(
            statusText,
            style: TextStyle(
              color: isAvailable ? _cyanPrimary : Colors.white54,
              fontSize: 11,
              fontWeight: FontWeight.w700,
              letterSpacing: 0.7,
            ),
          ),
        ],
      ),
    );
  }

  Future<void> _confirmLaunchConsilium() async {
    if (_isLaunchingConsilium || !mounted) return;
    final vault = _tryReadVaultService();
    final authMgr = widget.authSessionManager ?? _tryReadAuthManager();
    if (vault == null) return;

    final String? expectedPatientId =
        authMgr?.confirmedAttributionPatientId?.trim() ?? vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    final String? resolvedCycleId =
        (_serverCascadeStatus?.activeCycleId?.trim().isNotEmpty == true
                ? _serverCascadeStatus!.activeCycleId!.trim()
                : null) ??
            vault.activeOnboardingCycleId ??
            vault.anamnesisCycleId?.trim() ??
            vault.consiliumCycleId?.trim() ??
            vault.cachedLabLedgerState?.cycleId.trim();

    if (resolvedCycleId == null || resolvedCycleId.isEmpty) {
      setState(() {
        _errorMessage =
            'Active medical cycle is not verified yet. Complete Anamnesis (M1) first.';
      });
      return;
    }

    setState(() {
      _isLaunchingConsilium = true;
      _errorMessage = null;
    });

    try {
      final syncQueue = _tryReadSyncQueue();
      if (syncQueue != null &&
          syncQueue.activePatientPendingItems.isNotEmpty) {
        try {
          await syncQueue.flush(ignoreBackoff: true);
        } catch (_) {}
        if (!mounted) return;
        if (syncQueue.activePatientPendingItems.isNotEmpty) {
          setState(() {
            _isLaunchingConsilium = false;
            _errorMessage =
                'Baseline Vitals could not be synchronized to the server. Please verify connection and retry.';
          });
          return;
        }
      }

      final bool launched = await vault.markConsiliumLaunchedForCycle(
        cycleId: resolvedCycleId,
        hasLabs: true,
        expectedPatientId: expectedPatientId,
        expectedSessionEpoch: capturedEpoch,
        idempotencyKey: 'run_primary_$resolvedCycleId',
      );
      if (!mounted) return;
      if (!launched) {
        setState(() {
          _isLaunchingConsilium = false;
          _errorMessage =
              'Could not confirm Consilium launch for the active patient session.';
        });
        return;
      }
      _navigateToConsilium();
    } finally {
      if (mounted) {
        setState(() {
          _isLaunchingConsilium = false;
        });
      }
    }
  }

  double _computeActivateCtaScale() {
    if (!_activateScaleController.isAnimating &&
        _activateScaleController.value == 0.0) {
      return 1.0;
    }
    final double t = _activateScaleController.value;
    return 1.0 + 0.02 * math.sin(t * math.pi);
  }

  @override
  Widget build(BuildContext context) {
    final vault = _tryReadVaultService(listen: true);
    _tryReadSyncQueue(listen: true);
    final visualState = _resolveVaultVisualState(vault);
    final bool m1Ready = _isM1Ready(vault);
    final bool vitalsReady = _isVitalsOrEcgPresent(vault);
    final bool hasVerifiedEcg = _hasVerifiedEcgForActiveCycle(vault);
    final int confirmedCount = _confirmedServerCount(vault);
    final bool canActivate = _canActivateConsilium(vault);

    // Ensure wave & active CTA state is initialized if vault was already verified
    if (canActivate &&
        !_isActivateButtonVisuallyLit &&
        !_agentsWaveController.isAnimating &&
        _postWaveActivateTimer == null) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted) return;
        _startVerifiedAgentsWaveAndActivateSequence(playHapticAndPulse: false);
      });
    }

    return Scaffold(
      backgroundColor: DataConsiliumDesignTokens.bgPrimary,
      body: SafeArea(
        child: LayoutBuilder(
          builder: (context, viewportConstraints) {
            final double estimatedVaultHeight =
                (visualState == LabReportsVaultVisualState.staged ||
                        visualState ==
                            LabReportsVaultVisualState.activeScanning ||
                        visualState == LabReportsVaultVisualState.confirmed)
                    ? 290.0
                    : (visualState == LabReportsVaultVisualState.verifiedReady
                        ? 185.0
                        : 200.0);
            final double hudExtra = _isHudVisible ? 56.0 : 0.0;
            final double baseContentHeight =
                375.0 + estimatedVaultHeight + hudExtra;
            final double freeVerticalSpace = math.max(
              28.0,
              viewportConstraints.maxHeight - baseContentHeight,
            );
            final double topAgentsGap = freeVerticalSpace * 0.48;
            final double bottomAgentsGap = freeVerticalSpace * 0.52;

            return SingleChildScrollView(
              padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  // 1. HEADER: Left back arrow (#8A94A6) + centered AEGIS // CONSILIUM PREP (11 sp monospace, letterSpacing 1.3, no dot)
                  Row(
                    children: [
                      InkWell(
                        key: const Key('data_consilium_back_button'),
                        borderRadius: BorderRadius.circular(10),
                        onTap: _isLoading ? null : _handleBackNavigation,
                        child: Container(
                          width: 34,
                          height: 34,
                          alignment: Alignment.center,
                          decoration: BoxDecoration(
                            color: DataConsiliumDesignTokens.surfaceCard,
                            borderRadius: BorderRadius.circular(10),
                            border: Border.all(
                              color: DataConsiliumDesignTokens.borderDefault,
                              width: 1,
                            ),
                          ),
                          child: const Icon(
                            Icons.arrow_back,
                            size: 17,
                            color: DataConsiliumDesignTokens.textSecondary,
                          ),
                        ),
                      ),
                      const Expanded(
                        child: Center(
                          child: Text(
                            'AEGIS // CONSILIUM PREP',
                            key: Key('data_consilium_header'),
                            overflow: TextOverflow.ellipsis,
                            style: TextStyle(
                              fontFamily: 'Courier',
                              color: DataConsiliumDesignTokens.textSecondary,
                              fontSize: 11,
                              fontWeight: FontWeight.w600,
                              letterSpacing: 1.3,
                            ),
                          ),
                        ),
                      ),
                      const SizedBox(width: 34),
                    ],
                  ),
                  const SizedBox(height: 12),

                  // 2. TITLE: Data & Consilium (32 sp, FontWeight.w400, white, left-aligned, no description)
                  const Text(
                    'Data & Consilium',
                    key: Key('data_consilium_title'),
                    textAlign: TextAlign.left,
                    style: TextStyle(
                      color: DataConsiliumDesignTokens.textPrimary,
                      fontSize: 32,
                      fontWeight: FontWeight.w400,
                      height: 1.08,
                    ),
                  ),
                  const SizedBox(height: 16),

                  // 3. THREE READINESS CHIPS (height 34 px, radius 17 px, gap 8 px)
                  _buildReadinessChipsRow(
                    m1Ready: m1Ready,
                    vitalsReady: vitalsReady,
                    hasVerifiedEcg: hasVerifiedEcg,
                    visualState: visualState,
                    confirmedCount: confirmedCount,
                  ),
                  const SizedBox(height: 18),

                  // 4. LAB REPORTS VAULT (AnimatedSize 350ms easeInOutCubic)
                  AnimatedSize(
                    duration: const Duration(milliseconds: 350),
                    curve: Curves.easeInOutCubic,
                    alignment: Alignment.bottomCenter,
                    child: _buildLabReportsVaultCard(
                      visualState: visualState,
                      confirmedCount: confirmedCount,
                    ),
                  ),

                  // Recovery / Retry / Partial / Manual Review controls when present
                  _buildRecoveryAndPartialControls(),

                  SizedBox(height: topAgentsGap),

                  // 5. 8 NEURAL AGENTS HORIZONTAL LINE & NODES (centered between Vault & bottom CTA)
                  _buildNeuralAgentsBlock(
                    visualState: visualState,
                    canActivate: canActivate,
                  ),

                  SizedBox(height: bottomAgentsGap),

                  // 6. INTERACTIVE HUD (directly above ACTIVATE CONSILIUM)
                  _buildInteractiveHudBanner(),

                  // 7. BOTTOM BUTTON: ACTIVATE CONSILIUM (width double.infinity, height 54, radius 27)
                  _buildActivateConsiliumButton(
                    vault: vault,
                    visualState: visualState,
                    canActivate: canActivate,
                  ),
                ],
              ),
            );
          },
        ),
      ),
    );
  }

  Widget _buildReadinessChipsRow({
    required bool m1Ready,
    required bool vitalsReady,
    required bool hasVerifiedEcg,
    required LabReportsVaultVisualState visualState,
    required int confirmedCount,
  }) {
    final String vitalsLabel = vitalsReady
        ? (hasVerifiedEcg ? '✓ Vitals & ECG' : '✓ Vitals')
        : 'Vitals (Pending)';
    final bool isLabsVerified =
        visualState == LabReportsVaultVisualState.verifiedReady ||
            visualState == LabReportsVaultVisualState.confirmed;
    final bool isLabsScanning =
        visualState == LabReportsVaultVisualState.activeScanning;
    final String labsLabel = isLabsVerified
        ? '✓ Labs ($confirmedCount)'
        : (isLabsScanning ? 'Labs (Scanning)' : 'Labs (Pending)');

    return Row(
      children: [
        Expanded(
          child: _buildReadinessChip(
            chipKey: const Key('readiness_pill_profile'),
            label: '✓ Profile',
            isActive: m1Ready,
            isScanning: false,
          ),
        ),
        const SizedBox(width: 8),
        Expanded(
          child: _buildReadinessChip(
            chipKey: const Key('readiness_pill_vitals_ecg'),
            label: vitalsLabel,
            isActive: vitalsReady,
            isScanning: false,
          ),
        ),
        const SizedBox(width: 8),
        Expanded(
          child: AnimatedBuilder(
            animation: _scanController,
            builder: (context, _) {
              return _buildReadinessChip(
                chipKey: const Key('readiness_pill_labs'),
                label: labsLabel,
                isActive: isLabsVerified,
                isScanning: isLabsScanning,
                scanPulse: _scanController.value,
              );
            },
          ),
        ),
      ],
    );
  }

  Widget _buildReadinessChip({
    required Key chipKey,
    required String label,
    required bool isActive,
    required bool isScanning,
    double scanPulse = 0.0,
  }) {
    final Color bgColor = isActive
        ? DataConsiliumDesignTokens.chipActiveBg
        : DataConsiliumDesignTokens.surfaceDisabled;
    final Color borderColor = isActive
        ? DataConsiliumDesignTokens.accentCyan
        : (isScanning
            ? Color.lerp(
                DataConsiliumDesignTokens.borderAccent,
                DataConsiliumDesignTokens.accentCyan,
                0.35 + 0.65 * scanPulse,
              )!
            : DataConsiliumDesignTokens.borderDefault);
    final Color textColor = isActive
        ? DataConsiliumDesignTokens.accentCore
        : (isScanning
            ? DataConsiliumDesignTokens.accentCyan
            : DataConsiliumDesignTokens.textSecondary);

    return Container(
      key: chipKey,
      height: 34,
      padding: const EdgeInsets.symmetric(horizontal: 10),
      alignment: Alignment.center,
      decoration: BoxDecoration(
        color: bgColor,
        borderRadius: BorderRadius.circular(17),
        border: Border.all(color: borderColor, width: 1),
        boxShadow: isActive
            ? [
                BoxShadow(
                  color: DataConsiliumDesignTokens.accentCyan
                      .withValues(alpha: 0.28),
                  blurRadius: 12,
                ),
              ]
            : const [],
      ),
      child: FittedBox(
        fit: BoxFit.scaleDown,
        child: Text(
          label,
          maxLines: 1,
          style: TextStyle(
            color: textColor,
            fontSize: 12,
            fontWeight: isActive ? FontWeight.w600 : FontWeight.w500,
            letterSpacing: 0.3,
          ),
        ),
      ),
    );
  }

  Widget _buildLabReportsVaultCard({
    required LabReportsVaultVisualState visualState,
    required int confirmedCount,
  }) {
    final String statusText;
    final Color statusColor;
    switch (visualState) {
      case LabReportsVaultVisualState.empty:
        statusText = 'EMPTY';
        statusColor = DataConsiliumDesignTokens.textSecondary;
        break;
      case LabReportsVaultVisualState.staged:
        statusText = '${_pendingUploadFiles.length} selected';
        statusColor = DataConsiliumDesignTokens.accentCyan;
        break;
      case LabReportsVaultVisualState.activeScanning:
      case LabReportsVaultVisualState.confirmed:
        statusText = 'SCANNING...';
        statusColor = DataConsiliumDesignTokens.accentCyan;
        break;
      case LabReportsVaultVisualState.verifiedReady:
        statusText = 'VERIFIED';
        statusColor = DataConsiliumDesignTokens.accentCyan;
        break;
    }

    return Container(
      key: const Key('lab_reports_vault_card'),
      width: double.infinity,
      padding: const EdgeInsets.all(16),
      decoration: BoxDecoration(
        color: DataConsiliumDesignTokens.surfaceCard,
        borderRadius: BorderRadius.circular(16),
        border: Border.all(
          color: DataConsiliumDesignTokens.borderAccent,
          width: 1,
        ),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          // Top header inside Vault: LAB REPORTS VAULT + dynamic status
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              const Flexible(
                child: Text(
                  'LAB REPORTS VAULT',
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontFamily: 'Courier',
                    color: DataConsiliumDesignTokens.textSecondary,
                    fontSize: 11,
                    fontWeight: FontWeight.w600,
                    letterSpacing: 1.2,
                  ),
                ),
              ),
              const SizedBox(width: 8),
              Text(
                statusText,
                key: const Key('lab_vault_status_label'),
                style: TextStyle(
                  fontFamily: 'Courier',
                  color: statusColor,
                  fontSize: 11,
                  fontWeight: FontWeight.w700,
                  letterSpacing: 0.8,
                ),
              ),
            ],
          ),
          const SizedBox(height: 12),
          Container(
            height: 1,
            color: DataConsiliumDesignTokens.borderAccent,
          ),
          const SizedBox(height: 14),
          _buildVaultBodyForState(
            visualState: visualState,
            confirmedCount: confirmedCount,
          ),
        ],
      ),
    );
  }

  Widget _buildVaultBodyForState({
    required LabReportsVaultVisualState visualState,
    required int confirmedCount,
  }) {
    switch (visualState) {
      case LabReportsVaultVisualState.empty:
        final Color emptyBorderColor = _isEmptyDropzoneAmberHighlighted
            ? DataConsiliumDesignTokens.amberAttention
            : DataConsiliumDesignTokens.borderAccent;
        return GestureDetector(
          key: const Key('labs_file_picker_dropzone'),
          onTap: _isLoading
              ? null
              : () => _pickFiles(appendToPending: false),
          child: CustomPaint(
            key: const Key('lab_vault_state_empty'),
            painter: _VaultDashedRRectPainter(
              color: emptyBorderColor,
              radius: 12,
              strokeWidth: _isEmptyDropzoneAmberHighlighted ? 1.5 : 1.1,
              dashPattern: const <double>[6, 5],
            ),
            child: AnimatedContainer(
              duration: const Duration(milliseconds: 180),
              height: 112,
              alignment: Alignment.center,
              decoration: BoxDecoration(
                color: DataConsiliumDesignTokens.surfaceConsole
                    .withValues(alpha: 0.55),
                borderRadius: BorderRadius.circular(12),
                boxShadow: _isEmptyDropzoneAmberHighlighted
                    ? [
                        BoxShadow(
                          color: DataConsiliumDesignTokens.amberAttention
                              .withValues(alpha: 0.25),
                          blurRadius: 14,
                        ),
                      ]
                    : const [],
              ),
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  Icon(
                    Icons.add,
                    size: 24,
                    color: _isEmptyDropzoneAmberHighlighted
                        ? DataConsiliumDesignTokens.amberAttention
                        : DataConsiliumDesignTokens.accentCyan,
                  ),
                  const SizedBox(height: 6),
                  const Text(
                    'Add Lab Report Pages',
                    style: TextStyle(
                      color: DataConsiliumDesignTokens.textPrimary,
                      fontSize: 14,
                      fontWeight: FontWeight.w500,
                    ),
                  ),
                  const SizedBox(height: 3),
                  const Text(
                    'Multi-page photos or PDF',
                    style: TextStyle(
                      color: DataConsiliumDesignTokens.textSecondary,
                      fontSize: 12,
                    ),
                  ),
                ],
              ),
            ),
          ),
        );

      case LabReportsVaultVisualState.staged:
      case LabReportsVaultVisualState.activeScanning:
      case LabReportsVaultVisualState.confirmed:
        final bool isScanning =
            visualState == LabReportsVaultVisualState.activeScanning;
        final bool isConfirmedFlash =
            visualState == LabReportsVaultVisualState.confirmed;
        final List<XFile> displayFiles = _pendingUploadFiles.isNotEmpty
            ? _pendingUploadFiles
            : _lastBatchUploadFiles;

        return Column(
          key: isConfirmedFlash
              ? const Key('lab_vault_state_confirmed')
              : (isScanning
                  ? const Key('lab_vault_state_scanning')
                  : const Key('lab_vault_state_staged')),
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            // Horizontal thumbnail strip + optional laser overlay
            SizedBox(
              height: 104,
              child: Stack(
                children: [
                  ListView.separated(
                    key: const Key('staged_thumbnails_list'),
                    scrollDirection: Axis.horizontal,
                    itemCount: displayFiles.length + 1,
                    separatorBuilder: (_, _) => const SizedBox(width: 12),
                    itemBuilder: (context, index) {
                      if (index == displayFiles.length) {
                        // Last element: dashed `+` tile to add pages (hidden during SCANNING/CONFIRMATION)
                        return IgnorePointer(
                          ignoring: isScanning || isConfirmedFlash,
                          child: AnimatedOpacity(
                            duration: const Duration(milliseconds: 200),
                            opacity:
                                (isScanning || isConfirmedFlash) ? 0.0 : 1.0,
                            child: GestureDetector(
                              key: const Key('labs_add_more_files_btn'),
                              onTap: (isScanning || isConfirmedFlash)
                                  ? null
                                  : () => _pickFiles(appendToPending: true),
                              child: CustomPaint(
                                painter: _VaultDashedRRectPainter(
                                  color: DataConsiliumDesignTokens.borderAccent,
                                  radius: 10,
                                  strokeWidth: 1.1,
                                  dashPattern: const <double>[5, 4],
                                ),
                                child: Container(
                                  width: 78,
                                  height: 104,
                                  alignment: Alignment.center,
                                  decoration: BoxDecoration(
                                    color: DataConsiliumDesignTokens
                                        .surfaceConsole
                                        .withValues(alpha: 0.45),
                                    borderRadius: BorderRadius.circular(10),
                                  ),
                                  child: const Icon(
                                    Icons.add,
                                    size: 24,
                                    color:
                                        DataConsiliumDesignTokens.textSecondary,
                                  ),
                                ),
                              ),
                            ),
                          ),
                        );
                      }

                      final file = displayFiles[index];
                      final isPdf = _isPdfFile(file);
                      final String name = _displayNameForXFile(file);
                      final Uint8List? bytes =
                          _stagedFileBytesByIdentity[identityHashCode(file)];

                      return SizedBox(
                        key: Key('staged_file_chip_$index'),
                        width: 78,
                        height: 104,
                        child: Stack(
                          clipBehavior: Clip.none,
                          children: [
                            // Thumbnail card
                            Positioned.fill(
                              child: GestureDetector(
                                key: Key('staged_thumbnail_tap_$index'),
                                onTap: (isScanning || isConfirmedFlash)
                                    ? null
                                    : () => _openFullscreenPreview(file, index),
                                child: AnimatedOpacity(
                                  duration: const Duration(milliseconds: 200),
                                  opacity: isScanning ? 0.65 : 1.0,
                                  child: Container(
                                    decoration: BoxDecoration(
                                      color: DataConsiliumDesignTokens
                                          .surfaceConsole,
                                      borderRadius: BorderRadius.circular(10),
                                      border: Border.all(
                                        color: isConfirmedFlash
                                            ? DataConsiliumDesignTokens
                                                .accentCyan
                                            : DataConsiliumDesignTokens
                                                .borderDefault,
                                        width: isConfirmedFlash ? 1.5 : 1.0,
                                      ),
                                      boxShadow: isConfirmedFlash
                                          ? [
                                              BoxShadow(
                                                color: DataConsiliumDesignTokens
                                                    .accentCyan
                                                    .withValues(alpha: 0.45),
                                                blurRadius: 10,
                                              ),
                                            ]
                                          : const [],
                                    ),
                                    child: ClipRRect(
                                      borderRadius: BorderRadius.circular(9),
                                      child: Stack(
                                        fit: StackFit.expand,
                                        children: [
                                          if (!isPdf &&
                                              bytes != null &&
                                              bytes.length > 32)
                                            Image.memory(
                                              bytes,
                                              fit: BoxFit.cover,
                                              errorBuilder: (_, _, _) =>
                                                  _buildDocumentGraphicFallback(
                                                title: name,
                                                isPdf: false,
                                              ),
                                            )
                                          else
                                            _buildDocumentGraphicFallback(
                                              title: name,
                                              isPdf: isPdf,
                                            ),
                                          // Bottom filename strip so name is always readable
                                          Positioned(
                                            left: 0,
                                            right: 0,
                                            bottom: 0,
                                            child: Container(
                                              padding:
                                                  const EdgeInsets.symmetric(
                                                horizontal: 4,
                                                vertical: 3,
                                              ),
                                              color: DataConsiliumDesignTokens
                                                  .bgPrimary
                                                  .withValues(alpha: 0.82),
                                              child: Text(
                                                name,
                                                maxLines: 1,
                                                overflow: TextOverflow.ellipsis,
                                                textAlign: TextAlign.center,
                                                style: const TextStyle(
                                                  color:
                                                      DataConsiliumDesignTokens
                                                          .textPrimarySoft,
                                                  fontSize: 8.5,
                                                ),
                                              ),
                                            ),
                                          ),
                                          // State 4 CONFIRMATION FLASH overlay: 0.2 cyan tint + glowing checkmark
                                          if (isConfirmedFlash)
                                            Container(
                                              color: DataConsiliumDesignTokens
                                                  .accentCyan
                                                  .withValues(alpha: 0.20),
                                              alignment: Alignment.center,
                                              child: Container(
                                                width: 26,
                                                height: 26,
                                                decoration: BoxDecoration(
                                                  color:
                                                      DataConsiliumDesignTokens
                                                          .accentCyan,
                                                  shape: BoxShape.circle,
                                                  boxShadow: [
                                                    BoxShadow(
                                                      color: DataConsiliumDesignTokens
                                                          .accentCyan
                                                          .withValues(
                                                              alpha: 0.75),
                                                      blurRadius: 10,
                                                      spreadRadius: 1,
                                                    ),
                                                  ],
                                                ),
                                                child: const Icon(
                                                  Icons.check,
                                                  size: 16,
                                                  color:
                                                      DataConsiliumDesignTokens
                                                          .bgPrimary,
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
                            // Top-right 22x22 circular remove button `×`
                            Positioned(
                              top: 4,
                              right: 4,
                              child: IgnorePointer(
                                ignoring: isScanning || isConfirmedFlash,
                                child: AnimatedOpacity(
                                  duration: const Duration(milliseconds: 200),
                                  opacity: (isScanning || isConfirmedFlash)
                                      ? 0.0
                                      : 1.0,
                                  child: GestureDetector(
                                    key: Key('remove_staged_file_$index'),
                                    onTap: (isScanning || isConfirmedFlash)
                                        ? null
                                        : () => _removeStagedFileAt(index),
                                    child: Container(
                                      width: 22,
                                      height: 22,
                                      alignment: Alignment.center,
                                      decoration: BoxDecoration(
                                        color: DataConsiliumDesignTokens
                                            .surfaceDisabled,
                                        shape: BoxShape.circle,
                                        border: Border.all(
                                          color: DataConsiliumDesignTokens
                                              .borderDefault,
                                          width: 1,
                                        ),
                                      ),
                                      child: const Icon(
                                        Icons.close,
                                        size: 12,
                                        color: DataConsiliumDesignTokens
                                            .textPrimarySoft,
                                      ),
                                    ),
                                  ),
                                ),
                              ),
                            ),
                          ],
                        ),
                      );
                    },
                  ),

                  // State 3 OCR Laser passing over the entire thumbnail strip
                  if (isScanning)
                    Positioned.fill(
                      child: IgnorePointer(
                        child: AnimatedBuilder(
                          animation: _scanController,
                          builder: (context, _) {
                            return LayoutBuilder(
                              builder: (ctx, constraints) {
                                final double maxLeft = math.max(
                                  0.0,
                                  constraints.maxWidth - 6.0,
                                );
                                final double x =
                                    maxLeft * _scanController.value;
                                return Stack(
                                  children: [
                                    Positioned(
                                      left: x,
                                      top: 0,
                                      bottom: 0,
                                      child: Container(
                                        key: const Key('ocr_laser_beam'),
                                        width: 3,
                                        decoration: BoxDecoration(
                                          color: DataConsiliumDesignTokens
                                              .accentCore,
                                          borderRadius:
                                              BorderRadius.circular(2),
                                          boxShadow: [
                                            BoxShadow(
                                              color: DataConsiliumDesignTokens
                                                  .accentCyan
                                                  .withValues(alpha: 0.90),
                                              blurRadius: 12,
                                              spreadRadius: 2,
                                            ),
                                            BoxShadow(
                                              color: DataConsiliumDesignTokens
                                                  .accentCyan
                                                  .withValues(alpha: 0.40),
                                              blurRadius: 22,
                                              spreadRadius: 5,
                                            ),
                                          ],
                                        ),
                                      ),
                                    ),
                                  ],
                                );
                              },
                            );
                          },
                        ),
                      ),
                    ),
                ],
              ),
            ),

            const SizedBox(height: 14),
            Container(
              height: 1,
              color: DataConsiliumDesignTokens.borderAccent,
            ),
            const SizedBox(height: 14),

            // AnimatedSwitcher between RUN OCR ANALYSIS (State 2) and Telemetry Console (State 3 & 4)
            AnimatedSwitcher(
              duration: const Duration(milliseconds: 220),
              child: (isScanning || isConfirmedFlash)
                  ? _buildTelemetryConsole(isConfirmedFlash: isConfirmedFlash)
                  : _buildRunOcrAnalysisButton(),
            ),
          ],
        );

      case LabReportsVaultVisualState.verifiedReady:
        return Column(
          key: const Key('lab_vault_state_verified'),
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                Expanded(
                  child: Text(
                    '$confirmedCount pages extracted & merged',
                    key: const Key('verified_pages_merged_label'),
                    style: const TextStyle(
                      color: DataConsiliumDesignTokens.textPrimary,
                      fontSize: 18,
                      fontWeight: FontWeight.w400,
                    ),
                  ),
                ),
                const SizedBox(width: 12),
                // Volumetric cyan status dot (18 px diameter with double glow)
                Container(
                  key: const Key('verified_vault_status_dot'),
                  width: 18,
                  height: 18,
                  decoration: BoxDecoration(
                    shape: BoxShape.circle,
                    gradient: const RadialGradient(
                      colors: [
                        DataConsiliumDesignTokens.textPrimary,
                        DataConsiliumDesignTokens.accentCore,
                        DataConsiliumDesignTokens.accentCyan,
                      ],
                      stops: [0.0, 0.45, 1.0],
                    ),
                    boxShadow: [
                      BoxShadow(
                        color: DataConsiliumDesignTokens.accentCyan
                            .withValues(alpha: 0.85),
                        blurRadius: 8,
                        spreadRadius: 1,
                      ),
                      BoxShadow(
                        color: DataConsiliumDesignTokens.accentCyan
                            .withValues(alpha: 0.35),
                        blurRadius: 18,
                        spreadRadius: 3,
                      ),
                    ],
                  ),
                ),
              ],
            ),
            const SizedBox(height: 14),
            // Dashed button: `+ Add more pages` (height 44 px, radius 10 px)
            GestureDetector(
              key: const Key('labs_add_more_files_btn'),
              onTap: _isLoading
                  ? null
                  : () => _pickFiles(appendToPending: true),
              child: CustomPaint(
                painter: _VaultDashedRRectPainter(
                  color: DataConsiliumDesignTokens.borderAccent,
                  radius: 10,
                  strokeWidth: 1.1,
                  dashPattern: const <double>[6, 5],
                ),
                child: Container(
                  height: 44,
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    color: DataConsiliumDesignTokens.surfaceConsole
                        .withValues(alpha: 0.45),
                    borderRadius: BorderRadius.circular(10),
                  ),
                  child: const Text(
                    '+ Add more pages',
                    style: TextStyle(
                      color: DataConsiliumDesignTokens.textSecondary,
                      fontSize: 13.5,
                      fontWeight: FontWeight.w500,
                    ),
                  ),
                ),
              ),
            ),
          ],
        );
    }
  }

  Widget _buildRunOcrAnalysisButton() {
    final double shadow1Alpha = _isRunOcrHaloBoosted ? 0.72 : 0.40;
    final double shadow2Alpha = _isRunOcrHaloBoosted ? 0.32 : 0.15;

    return GestureDetector(
      key: const Key('labs_analyze_button'),
      onTap: (_isLoading || _pendingUploadFiles.isEmpty) ? null : _startParsing,
      child: AnimatedContainer(
        key: const Key('run_ocr_analysis_button'),
        duration: const Duration(milliseconds: 180),
        height: 48,
        alignment: Alignment.center,
        decoration: BoxDecoration(
          borderRadius: BorderRadius.circular(24),
          gradient: const LinearGradient(
            begin: Alignment.topCenter,
            end: Alignment.bottomCenter,
            colors: [
              DataConsiliumDesignTokens.runOcrGradientTop,
              DataConsiliumDesignTokens.runOcrGradientBottom,
            ],
          ),
          border: Border.all(
            color: _isRunOcrHaloBoosted
                ? DataConsiliumDesignTokens.accentCore
                : DataConsiliumDesignTokens.accentCyan,
            width: 1.5,
          ),
          boxShadow: [
            BoxShadow(
              color: DataConsiliumDesignTokens.accentCyan
                  .withValues(alpha: shadow1Alpha),
              blurRadius: _isRunOcrHaloBoosted ? 22 : 16,
              spreadRadius: 1,
            ),
            BoxShadow(
              color: DataConsiliumDesignTokens.accentCyan
                  .withValues(alpha: shadow2Alpha),
              blurRadius: _isRunOcrHaloBoosted ? 34 : 28,
              spreadRadius: 2,
            ),
          ],
        ),
        child: const Text(
          'RUN OCR ANALYSIS',
          style: TextStyle(
            color: DataConsiliumDesignTokens.accentCore,
            fontSize: 13.5,
            fontWeight: FontWeight.w600,
            letterSpacing: 1.1,
          ),
        ),
      ),
    );
  }

  Widget _buildTelemetryConsole({required bool isConfirmedFlash}) {
    final List<String> lines =
        _telemetryStageLines[_telemetryStepIndex % _telemetryStageLines.length];

    return AnimatedContainer(
      key: const Key('ocr_telemetry_console'),
      duration: const Duration(milliseconds: 180),
      width: double.infinity,
      clipBehavior: Clip.antiAlias,
      decoration: BoxDecoration(
        color: DataConsiliumDesignTokens.surfaceConsole,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(
          color: (_isTelemetryConsoleCyanHighlighted || isConfirmedFlash)
              ? DataConsiliumDesignTokens.accentCyan
              : DataConsiliumDesignTokens.borderAccent,
          width: _isTelemetryConsoleCyanHighlighted ? 1.4 : 1.0,
        ),
        boxShadow: _isTelemetryConsoleCyanHighlighted
            ? [
                BoxShadow(
                  color: DataConsiliumDesignTokens.accentCyan
                      .withValues(alpha: 0.30),
                  blurRadius: 14,
                ),
              ]
            : const [],
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          // Top animated cyan bar 2 px
          AnimatedBuilder(
            animation: _scanController,
            builder: (context, _) {
              final double v = isConfirmedFlash ? 0.5 : _scanController.value;
              return Container(
                height: 2,
                decoration: BoxDecoration(
                  gradient: LinearGradient(
                    begin: Alignment(-1.0 + v * 1.5, 0),
                    end: Alignment(-0.2 + v * 1.5, 0),
                    colors: const [
                      DataConsiliumDesignTokens.borderAccent,
                      DataConsiliumDesignTokens.accentCyan,
                      DataConsiliumDesignTokens.borderAccent,
                    ],
                  ),
                ),
              );
            },
          ),
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
            child: isConfirmedFlash
                ? const Text(
                    '> Biomarkers merged into Vault... DONE',
                    key: Key('ocr_confirmation_console_text'),
                    style: TextStyle(
                      fontFamily: 'Courier',
                      color: DataConsiliumDesignTokens.telemetryText,
                      fontSize: 11,
                      fontWeight: FontWeight.w600,
                      height: 1.35,
                    ),
                  )
                : Column(
                    key: const Key('ocr_scanning_technical_caption'),
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        lines[0],
                        style: const TextStyle(
                          fontFamily: 'Courier',
                          color: DataConsiliumDesignTokens.telemetryText,
                          fontSize: 11,
                          height: 1.35,
                        ),
                      ),
                      const SizedBox(height: 3),
                      Text(
                        lines[1],
                        style: const TextStyle(
                          fontFamily: 'Courier',
                          color: DataConsiliumDesignTokens.telemetryText,
                          fontSize: 11,
                          height: 1.35,
                        ),
                      ),
                    ],
                  ),
          ),
        ],
      ),
    );
  }

  Widget _buildRecoveryAndPartialControls() {
    final bool showCheckStatus = _isOcrStatusUncertain && !_isLoading;
    final bool showRetryUpload = _errorMessage != null &&
        _isRetryable &&
        !_serverOcrInProgress &&
        !_isOcrMismatchBlocked &&
        !_isLoading &&
        _pendingUploadFiles.isNotEmpty;
    final bool showPartialCard = _activeDocuments.isNotEmpty &&
        (_hasPartialErrors || _activeDocuments.any((d) => d.hasError));
    final bool showUnconfirmedCard = _activeUnconfirmedMarkers.isNotEmpty;

    if (_errorMessage == null &&
        !showCheckStatus &&
        !showRetryUpload &&
        !showPartialCard &&
        !showUnconfirmedCard) {
      return const SizedBox.shrink();
    }

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (_errorMessage != null) ...[
          const SizedBox(height: 10),
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 9),
            decoration: BoxDecoration(
              color: DataConsiliumDesignTokens.surfaceCard,
              borderRadius: BorderRadius.circular(10),
              border: Border.all(
                color: DataConsiliumDesignTokens.errorRed.withValues(alpha: 0.6),
              ),
            ),
            child: Text(
              _errorMessage!,
              textAlign: TextAlign.center,
              style: const TextStyle(
                color: DataConsiliumDesignTokens.errorRed,
                fontSize: 12,
                height: 1.3,
              ),
            ),
          ),
        ],
        if (showCheckStatus) ...[
          const SizedBox(height: 10),
          SizedBox(
            width: double.infinity,
            height: 44,
            child: OutlinedButton.icon(
              key: const Key('labs_check_ocr_status_btn'),
              style: OutlinedButton.styleFrom(
                foregroundColor: _cyanPrimary,
                side: const BorderSide(color: _cyanPrimary),
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(11),
                ),
              ),
              onPressed: _checkLabOcrStatusFromServer,
              icon: const Icon(Icons.fact_check_outlined, size: 17),
              label: const Text(
                "Check Server OCR Status",
                style: TextStyle(fontSize: 13),
              ),
            ),
          ),
        ],
        if (showRetryUpload) ...[
          const SizedBox(height: 10),
          SizedBox(
            width: double.infinity,
            height: 44,
            child: OutlinedButton.icon(
              key: const Key('labs_retry_upload_btn'),
              style: OutlinedButton.styleFrom(
                foregroundColor: _cyanPrimary,
                side: const BorderSide(color: _borderAccent),
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(11),
                ),
              ),
              onPressed: _startParsing,
              icon: const Icon(Icons.refresh, size: 17),
              label: const Text(
                "Retry Upload",
                style: TextStyle(fontSize: 13),
              ),
            ),
          ),
        ],
        if (showPartialCard) ...[
          const SizedBox(height: 12),
          Container(
            key: const Key('labs_partial_batch_summary_card'),
            width: double.infinity,
            padding: const EdgeInsets.all(12),
            decoration: BoxDecoration(
              color: _cardSurface,
              borderRadius: BorderRadius.circular(10),
              border: Border.all(
                color: DataConsiliumDesignTokens.amberAttention
                    .withValues(alpha: 0.6),
              ),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Row(
                  children: [
                    Icon(
                      Icons.report_problem_outlined,
                      color: DataConsiliumDesignTokens.amberAttention,
                      size: 17,
                    ),
                    SizedBox(width: 6),
                    Expanded(
                      child: Text(
                        "Batch Document Status (Partial Success)",
                        style: TextStyle(
                          color: DataConsiliumDesignTokens.amberAttention,
                          fontWeight: FontWeight.w600,
                          fontSize: 12.5,
                        ),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 8),
                ...List.generate(_activeDocuments.length, (i) {
                  final doc = _activeDocuments[i];
                  final name = _resolveDocDisplayName(doc, i);
                  final isErr = doc.hasError;
                  return Padding(
                    padding: const EdgeInsets.symmetric(vertical: 2),
                    child: Text(
                      isErr
                          ? "$name — Failed: ${doc.errorMessage ?? 'OCR extraction error'}"
                          : "$name — Processed (${doc.confirmedMarkersCount} confirmed, ${doc.requiresVerificationCount} unconfirmed)",
                      style: TextStyle(
                        color: isErr
                            ? DataConsiliumDesignTokens.errorRed
                            : DataConsiliumDesignTokens.textSecondary,
                        fontSize: 11.5,
                      ),
                    ),
                  );
                }),
                if ((_pendingUploadFiles.isNotEmpty ||
                        _lastBatchUploadFiles.isNotEmpty) &&
                    _activeDocuments.any((d) => d.hasError) &&
                    !_isLoading) ...[
                  const SizedBox(height: 10),
                  SizedBox(
                    width: double.infinity,
                    child: OutlinedButton.icon(
                      key: const Key('labs_retry_failed_docs_btn'),
                      style: OutlinedButton.styleFrom(
                        foregroundColor:
                            DataConsiliumDesignTokens.amberAttention,
                        side: const BorderSide(
                          color: DataConsiliumDesignTokens.amberAttention,
                        ),
                      ),
                      onPressed: _retryFailedDocumentsOnly,
                      icon: const Icon(Icons.replay, size: 15),
                      label: const Text(
                        "Retry Failed Document(s) Only",
                        style: TextStyle(fontSize: 12),
                      ),
                    ),
                  ),
                ],
              ],
            ),
          ),
        ],
        if (showUnconfirmedCard) ...[
          const SizedBox(height: 12),
          Container(
            key: const Key('labs_unconfirmed_markers_card'),
            width: double.infinity,
            padding: const EdgeInsets.all(12),
            decoration: BoxDecoration(
              color: _cardSurface,
              borderRadius: BorderRadius.circular(10),
              border: Border.all(
                color: DataConsiliumDesignTokens.amberAttention
                    .withValues(alpha: 0.6),
              ),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  "Pending Verification (${_activeUnconfirmedMarkers.length})",
                  style: const TextStyle(
                    color: DataConsiliumDesignTokens.amberAttention,
                    fontWeight: FontWeight.w600,
                    fontSize: 12.5,
                  ),
                ),
                const SizedBox(height: 6),
                ..._activeUnconfirmedMarkers.map((m) {
                  final note = m.uncertaintyNote ?? 'Recognition uncertain';
                  final unitStr = m.unit != null ? ' ${m.unit}' : '';
                  return Padding(
                    padding: const EdgeInsets.symmetric(vertical: 2),
                    child: Row(
                      children: [
                        Expanded(
                          child: Text(
                            "• ${m.originalName}: ${m.rawValue}$unitStr ($note)",
                            style: const TextStyle(
                              color: DataConsiliumDesignTokens.textPrimarySoft,
                              fontSize: 11.5,
                            ),
                          ),
                        ),
                        TextButton(
                          key: Key('confirm_unconfirmed_marker_${m.markerKey}'),
                          onPressed: _isLoading
                              ? null
                              : () => _confirmUnconfirmedMarker(m),
                          child: const Text(
                            "Confirm",
                            style: TextStyle(
                              color: DataConsiliumDesignTokens.accentCyan,
                              fontSize: 12,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                        ),
                      ],
                    ),
                  );
                }),
              ],
            ),
          ),
        ],
      ],
    );
  }

  Widget _buildNeuralAgentsBlock({
    required LabReportsVaultVisualState visualState,
    required bool canActivate,
  }) {
    final bool isReady =
        visualState == LabReportsVaultVisualState.verifiedReady && canActivate;
    final bool isScanning =
        visualState == LabReportsVaultVisualState.activeScanning;

    return AnimatedBuilder(
      animation: Listenable.merge([
        _agentsWaveController,
        _scanController,
      ]),
      builder: (context, _) {
        final double waveProgress = _agentsWaveController.value;
        final double scanBreath = _scanController.value;
        final Color lineCenterColor = isReady
            ? DataConsiliumDesignTokens.accentCyan
            : DataConsiliumDesignTokens.borderAccent;

        return Column(
          key: const Key('neural_agents_standby_row'),
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(
              isReady ? '8 NEURAL AGENTS READY' : '8 NEURAL AGENTS STANDBY',
              key: const Key('neural_agents_header_text'),
              textAlign: TextAlign.center,
              style: TextStyle(
                fontFamily: 'Courier',
                color: isReady
                    ? DataConsiliumDesignTokens.agentReadyHeader
                    : DataConsiliumDesignTokens.textSecondary,
                fontSize: 12,
                fontWeight: FontWeight.w600,
                letterSpacing: 1.4,
              ),
            ),
            const SizedBox(height: 14),
            // Straight 1px horizontal line across full width + 8 equidistant 10px nodes centered on line
            SizedBox(
              height: 24,
              width: double.infinity,
              child: Stack(
                alignment: Alignment.center,
                children: [
                  Container(
                    width: double.infinity,
                    height: 1,
                    decoration: BoxDecoration(
                      gradient: LinearGradient(
                        colors: [
                          Colors.transparent,
                          lineCenterColor,
                          Colors.transparent,
                        ],
                      ),
                    ),
                  ),
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceEvenly,
                    children: List.generate(8, (i) {
                      // 400ms total wave with 45ms stagger between adjacent nodes:
                      // Node i starts at (i * 45) / 400 and completes at ((i * 45) + 85) / 400
                      final double startT = (i * 45.0) / 400.0;
                      final double endT = ((i * 45.0) + 85.0) / 400.0;
                      final double nodeReadyFactor = isReady
                          ? ((waveProgress - startT) / (endT - startT))
                              .clamp(0.0, 1.0)
                          : 0.0;

                      if (nodeReadyFactor > 0.0) {
                        return Container(
                          key: Key('neural_agent_standby_dot_$i'),
                          width: 10,
                          height: 10,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            gradient: const RadialGradient(
                              colors: [
                                DataConsiliumDesignTokens.textPrimary,
                                DataConsiliumDesignTokens.accentCore,
                                DataConsiliumDesignTokens.accentCyan,
                              ],
                              stops: [0.0, 0.45, 1.0],
                            ),
                            boxShadow: [
                              BoxShadow(
                                color: DataConsiliumDesignTokens.accentCyan
                                    .withValues(alpha: 0.85 * nodeReadyFactor),
                                blurRadius: 8,
                                spreadRadius: 1,
                              ),
                              BoxShadow(
                                color: DataConsiliumDesignTokens.accentCyan
                                    .withValues(alpha: 0.35 * nodeReadyFactor),
                                blurRadius: 18,
                                spreadRadius: 3,
                              ),
                            ],
                          ),
                        );
                      }

                      if (isScanning) {
                        final double breathOpacity = 0.30 + 0.30 * scanBreath;
                        return Opacity(
                          opacity: breathOpacity,
                          child: Container(
                            key: Key('neural_agent_standby_dot_$i'),
                            width: 10,
                            height: 10,
                            decoration: BoxDecoration(
                              color: DataConsiliumDesignTokens.accentCyan,
                              shape: BoxShape.circle,
                              border: Border.all(
                                color: DataConsiliumDesignTokens.borderAccent,
                                width: 1,
                              ),
                            ),
                          ),
                        );
                      }

                      // STANDBY node: #1A242E fill, #2A3644 border, no glow
                      return Container(
                        key: Key('neural_agent_standby_dot_$i'),
                        width: 10,
                        height: 10,
                        decoration: BoxDecoration(
                          color: DataConsiliumDesignTokens.agentStandbyFill,
                          shape: BoxShape.circle,
                          border: Border.all(
                            color: DataConsiliumDesignTokens.agentStandbyBorder,
                            width: 1,
                          ),
                        ),
                      );
                    }),
                  ),
                ],
              ),
            ),
            const SizedBox(height: 10),
            const Text(
              'Full pathophysiological synthesis',
              textAlign: TextAlign.center,
              style: TextStyle(
                color: DataConsiliumDesignTokens.textMuted,
                fontSize: 13,
              ),
            ),
          ],
        );
      },
    );
  }

  Widget _buildInteractiveHudBanner() {
    if (!_isHudVisible || _hudMessage == null) {
      return const SizedBox.shrink();
    }

    return Padding(
      padding: const EdgeInsets.only(bottom: 12),
      child: AnimatedBuilder(
        animation: _hudAnimController,
        builder: (context, child) {
          final double t = CurvedAnimation(
            parent: _hudAnimController,
            curve: Curves.easeOutCubic,
          ).value;
          return Opacity(
            opacity: t.clamp(0.0, 1.0),
            child: Transform.translate(
              offset: Offset(0, (1.0 - t) * 8.0),
              child: child,
            ),
          );
        },
        child: Container(
          key: const Key('interactive_hud_banner'),
          width: double.infinity,
          clipBehavior: Clip.antiAlias,
          decoration: BoxDecoration(
            color: DataConsiliumDesignTokens.surfaceCard,
            borderRadius: BorderRadius.circular(10),
            border: Border.all(
              color: _hudAccentColor.withValues(alpha: 0.40),
              width: 1,
            ),
          ),
          child: IntrinsicHeight(
            child: Row(
              children: [
                Container(
                  key: const Key('interactive_hud_accent_bar'),
                  width: 3,
                  color: _hudAccentColor,
                ),
                Expanded(
                  child: Padding(
                    padding: const EdgeInsets.symmetric(
                      horizontal: 14,
                      vertical: 10,
                    ),
                    child: Text(
                      _hudMessage!,
                      key: const Key('interactive_hud_text'),
                      style: const TextStyle(
                        fontFamily: 'Courier',
                        color: DataConsiliumDesignTokens.textPrimarySoft,
                        fontSize: 12,
                        fontWeight: FontWeight.w500,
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

  Widget _buildActivateConsiliumButton({
    required VaultService? vault,
    required LabReportsVaultVisualState visualState,
    required bool canActivate,
  }) {
    final bool isVisuallyActive = canActivate && _isActivateButtonVisuallyLit;

    return AnimatedBuilder(
      animation: _activateScaleController,
      builder: (context, _) {
        final double scale = _computeActivateCtaScale();
        return Transform.scale(
          scale: scale,
          child: AnimatedContainer(
            duration: const Duration(milliseconds: 350),
            curve: Curves.easeOutCubic,
            width: double.infinity,
            height: 54,
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(27),
              boxShadow: isVisuallyActive
                  ? [
                      BoxShadow(
                        color: DataConsiliumDesignTokens.accentCyan
                            .withValues(alpha: 0.45),
                        blurRadius: 20,
                        spreadRadius: 1,
                      ),
                    ]
                  : const [],
            ),
            child: ElevatedButton(
              key: const Key('activate_consilium_button'),
              style: ElevatedButton.styleFrom(
                backgroundColor: isVisuallyActive
                    ? DataConsiliumDesignTokens.accentCyan
                    : DataConsiliumDesignTokens.surfaceDisabled,
                foregroundColor: isVisuallyActive
                    ? DataConsiliumDesignTokens.bgPrimary
                    : DataConsiliumDesignTokens.textMuted,
                disabledBackgroundColor:
                    DataConsiliumDesignTokens.surfaceDisabled,
                disabledForegroundColor: DataConsiliumDesignTokens.textMuted,
                elevation: 0,
                minimumSize: const Size(double.infinity, 54),
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(27),
                  side: BorderSide(
                    color: isVisuallyActive
                        ? DataConsiliumDesignTokens.accentCyan
                        : DataConsiliumDesignTokens.borderDefault,
                    width: 1,
                  ),
                ),
              ),
              onPressed: () =>
                  _handleActivateConsiliumButtonTap(vault, visualState),
              child: Text(
                'ACTIVATE CONSILIUM',
                style: TextStyle(
                  color: isVisuallyActive
                      ? DataConsiliumDesignTokens.bgPrimary
                      : DataConsiliumDesignTokens.textMuted,
                  fontSize: 15,
                  fontWeight: FontWeight.w600,
                  letterSpacing: 1.1,
                ),
              ),
            ),
          ),
        );
      },
    );
  }
}

class _VaultDashedRRectPainter extends CustomPainter {
  final Color color;
  final double radius;
  final double strokeWidth;
  final List<double> dashPattern;

  const _VaultDashedRRectPainter({
    required this.color,
    required this.radius,
    required this.strokeWidth,
    required this.dashPattern,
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
    ).deflate(strokeWidth / 2);

    final Path path = Path()..addRRect(rrect);
    final Path dashedPath = Path();
    final double dashLength = dashPattern.isNotEmpty ? dashPattern[0] : 6.0;
    final double gapLength = dashPattern.length > 1 ? dashPattern[1] : 5.0;

    for (final ui.PathMetric metric in path.computeMetrics()) {
      double distance = 0.0;
      while (distance < metric.length) {
        final double next = math.min(distance + dashLength, metric.length);
        dashedPath.addPath(
          metric.extractPath(distance, next),
          Offset.zero,
        );
        distance = next + gapLength;
      }
    }
    canvas.drawPath(dashedPath, paint);
  }

  @override
  bool shouldRepaint(covariant _VaultDashedRRectPainter oldDelegate) {
    return oldDelegate.color != color ||
        oldDelegate.radius != radius ||
        oldDelegate.strokeWidth != strokeWidth;
  }
}
