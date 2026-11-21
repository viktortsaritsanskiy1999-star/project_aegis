import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:provider/provider.dart';
import 'package:file_picker/file_picker.dart';
import 'package:path/path.dart' as p;
import 'package:image_picker/image_picker.dart';
import '../services/api/aegis_api_client.dart';
import '../services/api/medical_ai_api_models.dart';
import '../services/api/vitals_api_models.dart';
import '../services/auth/auth_models.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/vault_service.dart';
import '../services/vault_storage_service.dart';
import 'aegis_consilium_screen.dart';

class UploadAnalysisScreen extends StatefulWidget {
  final AegisApiClient? apiClient;
  final AuthSessionManager? authSessionManager;
  final List<XFile>? initialFiles;
  final bool managedByRootGate;
  @visibleForTesting
  final Future<FilePickerResult?> Function()? filePickerOverride;

  const UploadAnalysisScreen({
    super.key,
    this.apiClient,
    this.authSessionManager,
    this.initialFiles,
    this.managedByRootGate = false,
    this.filePickerOverride,
  });

  @override
  State<UploadAnalysisScreen> createState() => UploadAnalysisScreenState();
}

class UploadAnalysisScreenState extends State<UploadAnalysisScreen> {
  bool _isLoading = false;
  bool _isConfirmationDialogOpen = false;
  bool _isOcrStatusUncertain = false;
  bool _serverOcrInProgress = false;
  bool _isOcrMismatchBlocked = false;
  PendingLabOcrOperation? _pendingLabOcrOp;
  String? _statusMessage;
  String? _errorMessage;
  bool _isRetryable = false;
  List<XFile> _selectedFiles = [];
  String _fileName = "Click to select PDF or report photos";
  List<VisionOcrMarkerItem> _activeConfirmedMarkers = [];
  List<VisionOcrMarkerItem> _activeUnconfirmedMarkers = [];
  List<LabDocumentStatusSummary> _activeDocuments = [];
  bool _hasPartialErrors = false;
  Map<String, String> _filenameBySha256 = {};

  @override
  void initState() {
    super.initState();
    if (widget.initialFiles != null && widget.initialFiles!.isNotEmpty) {
      _selectedFiles = List.from(widget.initialFiles!);
      _fileName = _formatSelectedFilesLabel(_selectedFiles);
    }
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      _restorePendingLabOcrStateIfAny();
    });
  }

  void _restorePendingLabOcrStateIfAny() {
    try {
      final vault = Provider.of<VaultService>(context, listen: false);
      final pending = vault.getPendingLabOcrOperationForCycle(
        vault.cachedLabLedgerState?.cycleId ?? vault.consiliumCycleId,
      );
      if (pending != null && !_isLoading) {
        final namesSummary = pending.filenames.isNotEmpty
            ? pending.filenames.join(', ')
            : '${pending.fileCount} document(s)';
        final map = <String, String>{};
        for (int i = 0; i < pending.fileHashes.length && i < pending.filenames.length; i++) {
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
            _activeConfirmedMarkers = List.from(pending.confirmedMarkers);
            _activeUnconfirmedMarkers = List.from(pending.unconfirmedMarkers);
            _activeDocuments = List.from(pending.documents);
            _hasPartialErrors = pending.hasPartialErrors ||
                pending.documents.any((d) => d.hasError);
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
    } catch (_) {}
  }

  String _displayNameForXFile(XFile file) {
    if (file.name.isNotEmpty) return p.basename(file.name);
    if (file.path.isNotEmpty) return p.basename(file.path);
    return 'document';
  }

  String _formatSelectedFilesLabel(List<XFile> files) {
    if (files.isEmpty) return "Click to select PDF or report photos";
    if (files.length == 1) return _displayNameForXFile(files.first);
    return "Selected files/pages: ${files.length}";
  }

  bool _isPdfFile(XFile file) {
    final mime = (file.mimeType ?? '').toLowerCase();
    if (mime == 'application/pdf') return true;
    final name = _displayNameForXFile(file).toLowerCase();
    return name.endsWith('.pdf');
  }

  Future<FilePickerResult?> _invokeFilePicker() async {
    if (widget.filePickerOverride != null) {
      return widget.filePickerOverride!();
    }
    try {
      return await FilePicker.platform.pickFiles(
        type: FileType.custom,
        allowedExtensions: LabUploadFileItem.supportedExtensions,
        allowMultiple: true,
        withData: true,
      );
    } on PlatformException {
      // Fallback for Android ROMs whose MimeTypeMap rejects custom extensions like heic/heif.
      // Strict client-side extension and magic-byte filtering is still applied below.
      return FilePicker.platform.pickFiles(
        type: FileType.any,
        allowMultiple: true,
        withData: true,
      );
    }
  }

  Future<void> _pickFiles() async {
    try {
      final FilePickerResult? result = await _invokeFilePicker();

      // User cancelled picker: preserve existing selected document queue untouched.
      if (result == null || result.files.isEmpty) {
        return;
      }

      final validFiles = <XFile>[];
      final rejectedNames = <String>[];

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
          final mime = LabUploadFileItem.resolveMimeType(resolvedName, bytes);
          validFiles.add(
            XFile.fromData(
              bytes,
              name: resolvedName,
              mimeType: mime,
              // On dart:io, XFile.fromData derives `.name` from `path` and ignores `name`
              // when `path` is null. Because `bytes` are already held in memory, setting
              // `path` to `resolvedName` preserves the exact filename & extension safely.
              path: resolvedName,
            ),
          );
          continue;
        }

        if (f.path != null && f.path!.trim().isNotEmpty) {
          final mime = LabUploadFileItem.resolveMimeType(resolvedName, const []);
          validFiles.add(
            XFile(
              f.path!,
              name: resolvedName,
              mimeType: mime,
            ),
          );
          continue;
        }

        rejectedNames.add(resolvedName);
      }

      if (!mounted) return;

      if (validFiles.isEmpty) {
        // Do not corrupt existing selected queue when only unsupported files were picked.
        setState(() {
          _errorMessage = rejectedNames.isNotEmpty
              ? "Unsupported format: ${rejectedNames.join(', ')}. Supported formats: PDF, JPG, PNG, WEBP, HEIC."
              : "No readable supported files were selected. Supported formats: PDF, JPG, PNG, WEBP, HEIC.";
          _isRetryable = false;
        });
        return;
      }

      setState(() {
        _selectedFiles = validFiles;
        _fileName = _formatSelectedFilesLabel(_selectedFiles);
        _statusMessage = null;
        _errorMessage = rejectedNames.isNotEmpty
            ? "Skipped unsupported file(s): ${rejectedNames.join(', ')}. Supported formats: PDF, JPG, PNG, WEBP, HEIC."
            : null;
        _isRetryable = false;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _errorMessage = "Error selecting files: $e";
        _isRetryable = false;
      });
    }
  }

  Future<void> _confirmAndStartParsing() async {
    if (_isLoading || _isConfirmationDialogOpen || _selectedFiles.isEmpty) return;

    _isConfirmationDialogOpen = true;
    bool? confirmed;
    try {
      confirmed = await showDialog<bool>(
        context: context,
        builder: (ctx) => AlertDialog(
          backgroundColor: const Color(0xFF1E1E1E),
          title: const Text("Confirm Upload", style: TextStyle(color: Colors.white)),
          content: const Text(
            "Upload these photos or documents?",
            style: TextStyle(color: Colors.white70),
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.of(ctx).pop(false),
              child: const Text("Cancel", style: TextStyle(color: Colors.grey)),
            ),
            ElevatedButton(
              style: ElevatedButton.styleFrom(backgroundColor: Colors.blueAccent),
              onPressed: () => Navigator.of(ctx).pop(true),
              child: const Text("Upload", style: TextStyle(color: Colors.white)),
            ),
          ],
        ),
      );
    } finally {
      _isConfirmationDialogOpen = false;
    }

    if (confirmed == true) {
      await _startParsing();
    }
  }

  Future<void> _startParsing({bool forceNewOperationIdentity = false}) async {
    // 1. Double-click and empty guard
    if (_isLoading || _selectedFiles.isEmpty) return;

    setState(() {
      _isLoading = true;
      _isOcrStatusUncertain = false;
      _serverOcrInProgress = false;
      _statusMessage = "🤖 Server Vision OCR is analyzing report pages (${_selectedFiles.length})...";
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
      final authMgr = widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);
      final vault = context.read<VaultService>();
      capturedVault = vault;

      // 3. Convert XFiles to typed LabUploadFileItem objects (preserves exact PDF & image MIME types)
      final uploadItems = <LabUploadFileItem>[];
      for (final file in _selectedFiles) {
        uploadItems.add(await LabUploadFileItem.fromXFile(file));
      }

      // 4. Ensure required scope if session manager is available
      if (authMgr != null && authMgr.isAuthenticated) {
        final session = authMgr.currentSession;
        if (session != null && !session.hasScope(AegisScopes.cascadeIntake)) {
          final upgraded = await authMgr.ensureRequiredScopes(
            requiredScopes: const [AegisScopes.cascadeIntake],
          );
          if (!upgraded && mounted) {
            setState(() {
              _isLoading = false;
              _errorMessage = "Access denied: device session lacks required permission (cascade:intake).";
              _isRetryable = false;
            });
            return;
          }
        }
      }

      // 5. Patient attribution epoch fencing & pre-upload baseline capture
      capturedPatientId = vault.activePatientId;
      capturedVaultEpoch = vault.sessionEpoch;
      final LabLedgerStateResponse? cachedLedger = vault.cachedLabLedgerState;
      final String? baselineCycleId = cachedLedger?.cycleId ?? vault.consiliumCycleId;
      final bool baselineKnown = cachedLedger != null;
      final int baselineLedgerVersion = cachedLedger?.ledgerVersion ?? 0;
      final List<String> baselineObservationIds = cachedLedger != null
          ? cachedLedger.observationsHistory.map((o) => o.observationId).toList()
          : const <String>[];

      // Compute per-file SHA-256 hashes of the exact uploaded bytes & order-invariant batch fingerprint
      // (NEVER store raw PDF/image bytes in persistent Vault!)
      final List<String> rawFileHashes =
          uploadItems.map((item) => sha256BytesHex(item.bytes)).toList();
      final List<String> sortedHashes = List<String>.from(rawFileHashes)..sort();
      final String batchFingerprint = sha256Hex(sortedHashes.join('|'));
      final List<String> filenames = uploadItems.map((item) => item.filename).toList();
      final List<String> fileMimeTypes =
          uploadItems.map((item) => item.mimeType).toList();
      final map = <String, String>{};
      for (int i = 0; i < rawFileHashes.length && i < filenames.length; i++) {
        map[rawFileHashes[i]] = filenames[i];
      }
      _filenameBySha256 = map;

      String? resolvedIdempotencyKey;

      if (capturedPatientId != null && capturedPatientId.isNotEmpty) {
        final existingPending = vault.getPendingLabOcrOperationForCycle(baselineCycleId);
        if (!forceNewOperationIdentity &&
            existingPending != null &&
            existingPending.batchFingerprint == batchFingerprint &&
            existingPending.status == 'mismatch_blocked') {
          if (!mounted) return;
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
          serverOperationId: sameBatch ? existingPending.serverOperationId : null,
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
          baselineKnown: sameBatch ? existingPending.baselineKnown : baselineKnown,
          baselineLedgerVersion:
              sameBatch ? existingPending.baselineLedgerVersion : baselineLedgerVersion,
          baselineObservationIds:
              sameBatch ? existingPending.baselineObservationIds : baselineObservationIds,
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
        resolvedIdempotencyKey = 'lab_ocr_idem_${AthenaChatRequest.generateUuidV4()}';
      }

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedVaultEpoch) {
        setState(() {
          _isLoading = false;
          _statusMessage = null;
          _errorMessage = "Patient profile changed before upload; operation aborted.";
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
        setState(() {
          _isLoading = false;
          _statusMessage = null;
          _errorMessage = "Patient profile changed during upload; operation aborted.";
          _isRetryable = false;
        });
        return;
      }

      // Reject cross-cycle response if expected cycle was explicitly known
      if (baselineCycleId != null &&
          baselineCycleId.isNotEmpty &&
          response.cycleId.isNotEmpty &&
          response.cycleId != baselineCycleId) {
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
        debugPrint('[UploadAnalysisScreen] Warning: getLabLedgerState failed after upload: $e');
      }

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedVaultEpoch) {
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
      // Only keep pendingLabOcrOperation when the server returned C2-D3.2 operation identity
      // (operationId / idempotencyKey / reportId / documents) and needs user review or retry of failed docs.
      final bool hasServerC2D32Identity =
          (response.operationId != null && response.operationId!.trim().isNotEmpty) ||
              (response.idempotencyKey != null && response.idempotencyKey!.trim().isNotEmpty) ||
              (response.reportId != null && response.reportId!.trim().isNotEmpty) ||
              response.documents.isNotEmpty;

      if (hasServerC2D32Identity &&
          (hasUnconfirmed || isPartial) &&
          activePendingOp != null &&
          capturedPatientId != null) {
        final reviewPending = activePendingOp.copyWith(
          cycleId: response.cycleId.isNotEmpty ? response.cycleId : activePendingOp.cycleId,
          serverOperationId: response.operationId ?? activePendingOp.serverOperationId,
          idempotencyKey: response.idempotencyKey ?? resolvedIdempotencyKey,
          reportId: response.reportId ?? activePendingOp.reportId,
          serverDocumentFingerprint:
              response.documentFingerprint ?? activePendingOp.serverDocumentFingerprint,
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
        summaryMsg = "Successfully processed ${response.extractedCount} indicators.";
      }

      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = false;
        _serverOcrInProgress = false;
        _isOcrMismatchBlocked = false;
        _activeConfirmedMarkers = List.from(response.confirmedMarkers);
        _activeUnconfirmedMarkers = List.from(response.unconfirmedMarkers);
        _activeDocuments = List.from(response.documents);
        _hasPartialErrors = isPartial;
        _statusMessage = summaryMsg;
      });

      _showSuccessDialog(response, ledgerState ?? vault.cachedLabLedgerState);
    } on AegisTimeoutException catch (_) {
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
          _errorMessage = "Access denied: session lacks required scope (cascade:intake).";
          _isRetryable = false;
        });
      }
    } on AegisAuthException catch (_) {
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
          _errorMessage = "Authorization expired. Please re-pair your mobile device.";
          _isRetryable = false;
        });
      }
    } on AegisValidationException catch (e) {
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
      if (capturedVault != null &&
          activePendingOp != null &&
          capturedVault.activePatientId == capturedPatientId &&
          capturedVault.sessionEpoch == capturedVaultEpoch) {
        if (conflict.isLabOcrInFlight) {
          final updated = activePendingOp.copyWith(
            serverOperationId:
                conflict.inFlightOperationId ?? activePendingOp.serverOperationId,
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
            errorCode: conflict.errorCode ?? 'idempotency_key_payload_mismatch',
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
      if (mounted) {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = e.statusCode == 502 || e.statusCode == 503 || e.statusCode == 504;
          _errorMessage = "Server error (${e.statusCode}): ${e.message}";
          _isRetryable = true;
        });
      }
    } catch (e) {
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
  /// Strictly enforces patientId, sessionEpoch, cycleId isolation, operation-level identity (C2-D3.2 / C2-D3.3),
  /// and pre-upload baseline verification so an already-existing LabLedger or another batch is NEVER falsely
  /// reported as proof of this upload.
  Future<void> _checkLabOcrStatusFromServer() async {
    if (_isLoading) return;

    final client = widget.apiClient ?? context.read<AegisApiClient>();
    final authMgr = widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);
    final vault = context.read<VaultService>();

    final String? capturedPatientId = vault.activePatientId;
    final int capturedVaultEpoch = vault.sessionEpoch;
    final PendingLabOcrOperation? pendingOp = _pendingLabOcrOp ??
        vault.getPendingLabOcrOperationForCycle(
          vault.cachedLabLedgerState?.cycleId ?? vault.consiliumCycleId,
        );
    final String? expectedCycleId =
        pendingOp?.cycleId ?? vault.cachedLabLedgerState?.cycleId ?? vault.consiliumCycleId;

    // Resolve operation-level query parameters for C2-D3.2 / C2-D3.3 endpoints.
    // Note: Flutter's client-side batchFingerprint does NOT equal server's PDF page-extracted document_fingerprint,
    // so never pass batchFingerprint as document_fingerprint! Pass idempotencyKey and serverOperationId,
    // or for legacy records without idempotencyKey pass serverDocumentFingerprint or single raw file_sha256.
    final String? queryOperationId = pendingOp?.serverOperationId;
    final String? queryIdempotencyKey = pendingOp?.idempotencyKey;
    final String? queryDocumentFingerprint = (queryIdempotencyKey == null || queryIdempotencyKey.isEmpty)
        ? (pendingOp?.serverDocumentFingerprint ??
            (pendingOp != null && pendingOp.fileHashes.length == 1
                ? pendingOp.fileHashes.first
                : null))
        : null;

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
          setState(() {
            _isLoading = false;
            _statusMessage = null;
            _errorMessage = "Patient profile changed during status check; aborted.";
          });
          return;
        }
        final statusPid = cascadeStatus.patientId.trim();
        if (capturedPatientId != null &&
            statusPid.isNotEmpty &&
            statusPid != capturedPatientId) {
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = true;
            _statusMessage = null;
            _errorMessage = "Server status belongs to a different patient. Discarded.";
          });
          return;
        }
        if (expectedCycleId != null &&
            expectedCycleId.isNotEmpty &&
            cascadeStatus.hasActiveCycle &&
            cascadeStatus.activeCycleId != null &&
            cascadeStatus.activeCycleId != expectedCycleId) {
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
          setState(() {
            _isLoading = false;
            _isOcrStatusUncertain = true;
            _isRetryable = false;
            _statusMessage = null;
            _errorMessage = "Scheduling status belongs to a different patient. Discarded.";
          });
          return;
        }
        if (expectedCycleId != null &&
            expectedCycleId.isNotEmpty &&
            fetchedSched.cycleId.isNotEmpty &&
            fetchedSched.cycleId != expectedCycleId) {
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
              serverDocumentFingerprint: fetchedSched.inFlightLabOcrDocumentFingerprint ??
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
          _errorMessage = "LabLedger belongs to a different patient session. Discarded.";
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

      // Check if /labs/state itself reports active in-flight OCR
      if (ledgerState.isLabOcrInFlight || ledgerState.latestOcrStatus == 'in_flight') {
        if (pendingOp != null && capturedPatientId != null) {
          final updated = pendingOp.copyWith(
            serverOperationId: ledgerState.inFlightLabOcrOperationId ??
                ledgerState.latestOcrOperationId ??
                pendingOp.serverOperationId,
            serverDocumentFingerprint: ledgerState.inFlightLabOcrDocumentFingerprint ??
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

      // 4. Operation-level verification (C2-D3.2 / C2-D3.3):
      // Verify whether the server matched THIS exact pending operation via idempotency_key,
      // operation_id, or per-file SHA-256 hashes (never assuming client batchFingerprint == server document_fingerprint!).
      final String? srvIdemKey = (ledgerState.latestOcrIdempotencyKey ??
              sched?.latestOcrIdempotencyKey)
          ?.trim();
      final String? srvOpId = (ledgerState.latestOcrOperationId ??
              sched?.latestOcrOperationId)
          ?.trim();
      final String? srvStatus = (ledgerState.latestOcrStatus ??
              sched?.latestOcrStatus)
          ?.trim();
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
      final List<VisionOcrMarkerItem> recoveredAllMarkers =
          ledgerState.latestOcrMarkers.isNotEmpty
              ? ledgerState.latestOcrMarkers
              : (sched?.latestOcrMarkers ?? const []);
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
          _isRetryable = _selectedFiles.isNotEmpty && !_isOcrMismatchBlocked;
          _statusMessage = null;
          _errorMessage =
              "Latest OCR operation on server belongs to a different upload batch. Completion of this pending upload is not confirmed.";
        });
        return;
      }

      if (operationIdentityMatched) {
        if (srvStatus == 'error') {
          final errDoc = recoveredDocs.where((d) => d.hasError).toList();
          final errDetail = errDoc.isNotEmpty && errDoc.first.errorMessage != null
              ? errDoc.first.errorMessage!
              : 'All documents in the batch failed OCR processing on the server.';
          if (pendingOp != null && capturedPatientId != null) {
            final updated = pendingOp.copyWith(
              serverOperationId: srvOpId ?? pendingOp.serverOperationId,
              serverDocumentFingerprint: ledgerState.latestOcrDocumentFingerprint ??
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
            _isRetryable = _selectedFiles.isNotEmpty;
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
            serverDocumentFingerprint: ledgerState.latestOcrDocumentFingerprint ??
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
          _activeConfirmedMarkers = List.from(recoveredConfirmed);
          _activeUnconfirmedMarkers = List.from(recoveredUnconfirmed);
          _activeDocuments = List.from(recoveredDocs);
          _hasPartialErrors = recoveredHasPartialErrors;
          _statusMessage = recoveredSummary;
        });

        if (needsUserReview) {
          final syntheticIntake = LabVisionIntakeClientResponse(
            cycleId: ledgerState.cycleId,
            patientId: ledgerState.patientId ?? capturedPatientId,
            operationId: srvOpId,
            reportId: ledgerState.latestOcrReportId ?? sched?.latestOcrReportId,
            documentFingerprint: ledgerState.latestOcrDocumentFingerprint ??
                sched?.latestOcrDocumentFingerprint,
            idempotencyKey: srvIdemKey ?? queryIdempotencyKey,
            idempotentReplay: true,
            status: recoveredHasPartialErrors ? 'partial_success' : (srvStatus ?? 'processed'),
            hasPartialErrors: recoveredHasPartialErrors,
            processedDocumentsCount: okDocsCount,
            failedDocumentsCount: errDocsCount,
            ledgerVersion: ledgerState.ledgerVersion,
            extractedCount: recoveredAllMarkers.isNotEmpty
                ? recoveredAllMarkers.length
                : (recoveredConfirmed.length + recoveredUnconfirmed.length),
            confirmedCount: recoveredConfirmed.length,
            requiresVerificationCount: recoveredUnconfirmed.length,
            documentMetadata: ledgerState.latestOcrDocumentMetadata ??
                sched?.latestOcrDocumentMetadata,
            markers: recoveredAllMarkers,
            confirmedMarkers: recoveredConfirmed,
            unconfirmedMarkers: recoveredUnconfirmed,
            documents: recoveredDocs,
            hasUnreviewedLabChanges: ledgerState.hasUnreviewedLabChanges,
          );
          _showSuccessDialog(syntheticIntake, ledgerState);
        }
        return;
      }

      // 5. Fallback for legacy mocks / legacy pending records where server did not return C2-D3.2 operation fields:
      final Set<String> baselineObsIds =
          pendingOp?.baselineObservationIds.toSet() ?? const <String>{};
      final int newObsCount = ledgerState.observationsHistory
          .where((obs) => !baselineObsIds.contains(obs.observationId))
          .length;

      // STRICT NON-FALSIFICATION RULE:
      // Existing LabLedger BEFORE upload must NEVER be accepted as proof of the new OCR upload,
      // and if the client sent an explicit idempotency_key/operation_id that the server reported
      // as matched_ocr_operation_found == false (when server supports operation fields), never guess from ledgerVersion!
      final bool legacyFallbackAllowed = !hasServerOperationFields &&
          (queryIdempotencyKey == null ||
              (ledgerState.latestOcrIdempotencyKey == null &&
                  ledgerState.latestOcrOperationId == null &&
                  ledgerState.latestOcrStatus == null));

      final bool confirmedNewLedgerChange = legacyFallbackAllowed &&
          pendingOp != null &&
          pendingOp.baselineKnown &&
          (ledgerState.ledgerVersion > pendingOp.baselineLedgerVersion || newObsCount > 0);

      if (confirmedNewLedgerChange) {
        await vault.clearPendingLabOcrOperation(
          expectedPatientId: capturedPatientId,
          expectedSessionEpoch: capturedVaultEpoch,
        );
        if (!mounted) return;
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
      } else {
        setState(() {
          _isLoading = false;
          _isOcrStatusUncertain = true;
          _serverOcrInProgress = false;
          _isRetryable = _selectedFiles.isNotEmpty && !_isOcrMismatchBlocked;
          _statusMessage = null;
          _errorMessage =
              "Existing LabLedger synced (v${ledgerState.ledgerVersion}), but completion of this specific upload could not be confirmed by server (no matching operation/fingerprint ID in /labs/state).";
        });
      }
    } on AegisNetworkException catch (e) {
      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = true;
        _statusMessage = null;
        _errorMessage = "Network error while checking OCR status: ${e.message}.";
      });
    } on AegisTimeoutException catch (e) {
      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = true;
        _statusMessage = null;
        _errorMessage = "Timed out checking OCR status: ${e.message}.";
      });
    } on AegisApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = true;
        _statusMessage = null;
        _errorMessage = "Could not verify OCR status on server: ${e.message}.";
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _isOcrStatusUncertain = true;
        _statusMessage = null;
        _errorMessage = "OCR status check error: $e";
      });
    }
  }

  @visibleForTesting
  Future<void> checkLabOcrStatusFromServerForTesting() => _checkLabOcrStatusFromServer();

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
    if (failedHashes.isEmpty || _selectedFiles.isEmpty) return;

    final filteredFiles = <XFile>[];
    for (final file in _selectedFiles) {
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
      _selectedFiles = filteredFiles;
      _fileName = _formatSelectedFilesLabel(_selectedFiles);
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
      final num? numVal = marker.numericValue ?? double.tryParse(marker.rawValue.trim());
      await client.submitManualLabEdit(
        mutations: [
          {
            'action': 'create',
            'marker_key': marker.markerKey,
            'display_name': marker.originalName,
            'value': numVal ?? marker.rawValue,
            'numeric_value': ?numVal,
            if (marker.unit != null) 'unit': marker.unit,
            if (marker.sampleDate != null) 'sample_date': marker.sampleDate,
            'correction_reason': 'Confirmed by patient after OCR verification',
          },
        ],
      );

      LabLedgerStateResponse? updatedLedger;
      try {
        updatedLedger = await client.getLabLedgerState();
      } catch (_) {}

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId || vault.sessionEpoch != capturedEpoch) {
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
          .where((m) =>
              !(m.markerKey == marker.markerKey &&
                  m.originalName == marker.originalName &&
                  m.rawValue == marker.rawValue))
          .toList();
      final updatedConfirmed = [..._activeConfirmedMarkers, marker];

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
        _statusMessage = 'Confirmed "${marker.originalName}" (${marker.rawValue}).';
      });
    } on AegisApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _isLoading = false;
        _errorMessage = 'Failed to confirm "${marker.originalName}": ${e.message}';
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

  Future<void> _skipLabsAndContinue() async {
    if (_isLoading) return;
    try {
      final vault = Provider.of<VaultService?>(context, listen: false);
      await vault?.markOnboardingLabsDone(skipped: true);
    } catch (_) {}
    if (!mounted) return;
    _navigateToConsilium();
  }

  void _showSuccessDialog(LabVisionIntakeClientResponse response, LabLedgerStateResponse? ledgerState) {
    showDialog(
      context: context,
      barrierDismissible: false,
      builder: (dialogContext) => AlertDialog(
        backgroundColor: const Color(0xFF242424),
        title: Row(
          children: [
            const Icon(Icons.check_circle, color: Colors.greenAccent, size: 24),
            const SizedBox(width: 8),
            Text(
              response.unconfirmedMarkers.isNotEmpty ? "Processed with Notices" : "Success!",
              style: const TextStyle(color: Colors.white, fontSize: 18),
            ),
          ],
        ),
        content: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                "Document data extracted and synchronized with Ledger (v${response.ledgerVersion}).",
                style: const TextStyle(color: Colors.white70, fontSize: 13),
              ),
              const SizedBox(height: 12),
              // Confirmed indicators summary
              Text(
                "✅ Confirmed indicators: ${response.confirmedMarkers.length}",
                style: const TextStyle(color: Colors.greenAccent, fontWeight: FontWeight.bold, fontSize: 14),
              ),
              if (response.confirmedMarkers.isNotEmpty) ...[
                const SizedBox(height: 4),
                Wrap(
                  spacing: 6,
                  runSpacing: 4,
                  children: response.confirmedMarkers.map((m) {
                    final unitStr = m.unit != null ? ' ${m.unit}' : '';
                    return Chip(
                      backgroundColor: const Color(0xFF1E2D1E),
                      side: BorderSide(color: Colors.green.shade800),
                      labelPadding: const EdgeInsets.symmetric(horizontal: 4),
                      label: Text(
                        "${m.originalName}: ${m.rawValue}$unitStr",
                        style: const TextStyle(color: Colors.white70, fontSize: 11),
                      ),
                    );
                  }).toList(),
                ),
              ],
              // Unconfirmed / ambiguous indicators warning
              if (response.unconfirmedMarkers.isNotEmpty) ...[
                const SizedBox(height: 16),
                Container(
                  padding: const EdgeInsets.all(10),
                  decoration: BoxDecoration(
                    color: const Color(0xFF332511),
                    borderRadius: BorderRadius.circular(8),
                    border: Border.all(color: Colors.amber.shade700, width: 1),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        children: [
                          Icon(Icons.warning_amber_rounded, color: Colors.amber.shade400, size: 18),
                          const SizedBox(width: 6),
                          Text(
                            "Requires Verification (${response.unconfirmedMarkers.length})",
                            style: TextStyle(color: Colors.amber.shade300, fontWeight: FontWeight.bold, fontSize: 13),
                          ),
                        ],
                      ),
                      const SizedBox(height: 6),
                      const Text(
                        "The following indicators were flagged as ambiguous or low-confidence. They are NOT confirmed in the active ledger history:",
                        style: TextStyle(color: Colors.white70, fontSize: 11),
                      ),
                      const SizedBox(height: 6),
                      ...response.unconfirmedMarkers.map((m) {
                        final note = m.uncertaintyNote ?? 'Recognition uncertain';
                        return Padding(
                          padding: const EdgeInsets.symmetric(vertical: 2),
                          child: Text(
                            "• ${m.originalName}: ${m.rawValue} ($note)",
                            style: TextStyle(color: Colors.amber.shade200, fontSize: 11),
                          ),
                        );
                      }),
                    ],
                  ),
                ),
              ],
            ],
          ),
        ),
        actions: [
          TextButton(
            key: const Key('labs_to_consilium_button'),
            onPressed: () async {
              try {
                final vault = Provider.of<VaultService?>(context, listen: false);
                await vault?.markOnboardingLabsDone(skipped: false);
              } catch (_) {}
              if (dialogContext.mounted && widget.managedByRootGate) {
                Navigator.of(dialogContext).pop();
              }
              if (!mounted) return;
              _navigateToConsilium();
            },
            child: const Text("To Consilium", style: TextStyle(color: Colors.blueAccent)),
          ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFF1A1A1A),
      appBar: AppBar(
        title: const Text("Upload Lab Tests", style: TextStyle(color: Colors.white)),
        backgroundColor: const Color(0xFF242424),
      ),
      body: SafeArea(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(24.0),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Text(
                "Step 3: Lab Reports 📄",
                style: TextStyle(color: Colors.white, fontSize: 20, fontWeight: FontWeight.bold),
              ),
              const SizedBox(height: 10),
              const Text(
                "You can select multiple pages of the same examination at once",
                style: TextStyle(color: Colors.white54, fontSize: 13),
              ),
              const SizedBox(height: 20),
              GestureDetector(
                key: const Key('labs_file_picker_dropzone'),
                onTap: _isLoading ? null : _pickFiles,
                child: Container(
                  width: double.infinity,
                  constraints: const BoxConstraints(minHeight: 150),
                  padding: const EdgeInsets.symmetric(vertical: 16, horizontal: 12),
                  decoration: BoxDecoration(
                    color: const Color(0xFF242424),
                    borderRadius: BorderRadius.circular(12),
                    border: Border.all(
                      color: _selectedFiles.isNotEmpty ? Colors.blueAccent : Colors.white10,
                      width: 1.5,
                    ),
                  ),
                  child: Column(
                    mainAxisAlignment: MainAxisAlignment.center,
                    children: [
                      Icon(
                        _selectedFiles.length == 1 && _isPdfFile(_selectedFiles.first)
                            ? Icons.picture_as_pdf_outlined
                            : Icons.collections_outlined,
                        size: 42,
                        color: _selectedFiles.isNotEmpty ? Colors.blueAccent : Colors.white38,
                      ),
                      const SizedBox(height: 10),
                      Padding(
                        padding: const EdgeInsets.symmetric(horizontal: 16),
                        child: Text(
                          _fileName,
                          textAlign: TextAlign.center,
                          style: const TextStyle(color: Colors.white, fontSize: 14),
                        ),
                      ),
                      const SizedBox(height: 6),
                      const Text(
                        "Supported: PDF, JPG, PNG, WEBP, HEIC",
                        textAlign: TextAlign.center,
                        style: TextStyle(color: Colors.white38, fontSize: 11),
                      ),
                      if (_selectedFiles.isNotEmpty) ...[
                        const SizedBox(height: 10),
                        Wrap(
                          spacing: 6,
                          runSpacing: 6,
                          alignment: WrapAlignment.center,
                          children: _selectedFiles.map((file) {
                            final isPdf = _isPdfFile(file);
                            return Chip(
                              backgroundColor: const Color(0xFF1A2230),
                              side: BorderSide(
                                color: isPdf ? Colors.orangeAccent.withValues(alpha: 0.6) : Colors.blueAccent.withValues(alpha: 0.5),
                              ),
                              avatar: Icon(
                                isPdf ? Icons.picture_as_pdf_outlined : Icons.image_outlined,
                                size: 15,
                                color: isPdf ? Colors.orangeAccent : Colors.blueAccent,
                              ),
                              label: Text(
                                _displayNameForXFile(file),
                                style: const TextStyle(color: Colors.white70, fontSize: 11),
                              ),
                            );
                          }).toList(),
                        ),
                      ],
                    ],
                  ),
                ),
              ),
              const SizedBox(height: 20),
              if (_statusMessage != null && _errorMessage == null)
                Center(
                  child: Text(
                    _statusMessage!,
                    textAlign: TextAlign.center,
                    style: const TextStyle(color: Colors.white70),
                  ),
                ),
              if (_errorMessage != null)
                Center(
                  child: Padding(
                    padding: const EdgeInsets.symmetric(horizontal: 8.0),
                    child: Text(
                      _errorMessage!,
                      textAlign: TextAlign.center,
                      style: const TextStyle(color: Colors.redAccent, fontSize: 13),
                    ),
                  ),
                ),
              if (_activeDocuments.isNotEmpty &&
                  (_hasPartialErrors || _activeDocuments.any((d) => d.hasError))) ...[
                const SizedBox(height: 16),
                Container(
                  key: const Key('labs_partial_batch_summary_card'),
                  width: double.infinity,
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: const Color(0xFF222222),
                    borderRadius: BorderRadius.circular(10),
                    border: Border.all(color: Colors.orangeAccent.withValues(alpha: 0.6)),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      const Row(
                        children: [
                          Icon(Icons.report_problem_outlined, color: Colors.orangeAccent, size: 18),
                          SizedBox(width: 6),
                          Text(
                            "Batch Document Status (Partial Success)",
                            style: TextStyle(
                              color: Colors.orangeAccent,
                              fontWeight: FontWeight.bold,
                              fontSize: 13,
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
                          padding: const EdgeInsets.symmetric(vertical: 3),
                          child: Row(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Icon(
                                isErr ? Icons.error_outline : Icons.check_circle_outline,
                                size: 15,
                                color: isErr ? Colors.redAccent : Colors.greenAccent,
                              ),
                              const SizedBox(width: 6),
                              Expanded(
                                child: Text(
                                  isErr
                                      ? "$name — Failed: ${doc.errorMessage ?? 'OCR extraction error'}"
                                      : "$name — Processed (${doc.confirmedMarkersCount} confirmed, ${doc.requiresVerificationCount} unconfirmed)",
                                  style: TextStyle(
                                    color: isErr ? Colors.redAccent.shade100 : Colors.white70,
                                    fontSize: 12,
                                  ),
                                ),
                              ),
                            ],
                          ),
                        );
                      }),
                      if (_selectedFiles.isNotEmpty &&
                          _activeDocuments.any((d) => d.hasError) &&
                          !_isLoading) ...[
                        const SizedBox(height: 10),
                        SizedBox(
                          width: double.infinity,
                          child: OutlinedButton.icon(
                            key: const Key('labs_retry_failed_docs_btn'),
                            style: OutlinedButton.styleFrom(
                              foregroundColor: Colors.orangeAccent,
                              side: const BorderSide(color: Colors.orangeAccent),
                            ),
                            onPressed: _retryFailedDocumentsOnly,
                            icon: const Icon(Icons.replay, size: 16),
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
              if (_activeUnconfirmedMarkers.isNotEmpty) ...[
                const SizedBox(height: 16),
                Container(
                  key: const Key('labs_unconfirmed_markers_card'),
                  width: double.infinity,
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: const Color(0xFF332511),
                    borderRadius: BorderRadius.circular(10),
                    border: Border.all(color: Colors.amber.shade700),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Row(
                        children: [
                          Icon(Icons.warning_amber_rounded, color: Colors.amber.shade400, size: 18),
                          const SizedBox(width: 6),
                          Text(
                            "Pending Verification (${_activeUnconfirmedMarkers.length})",
                            style: TextStyle(
                              color: Colors.amber.shade300,
                              fontWeight: FontWeight.bold,
                              fontSize: 13,
                            ),
                          ),
                        ],
                      ),
                      const SizedBox(height: 6),
                      const Text(
                        "These indicators were NOT automatically written to your active LabLedger. Review and confirm manually if accurate:",
                        style: TextStyle(color: Colors.white70, fontSize: 11),
                      ),
                      const SizedBox(height: 8),
                      ..._activeUnconfirmedMarkers.map((m) {
                        final note = m.uncertaintyNote ?? 'Recognition uncertain';
                        final unitStr = m.unit != null ? ' ${m.unit}' : '';
                        return Padding(
                          padding: const EdgeInsets.symmetric(vertical: 4),
                          child: Row(
                            children: [
                              Expanded(
                                child: Text(
                                  "• ${m.originalName}: ${m.rawValue}$unitStr ($note)",
                                  style: TextStyle(color: Colors.amber.shade200, fontSize: 12),
                                ),
                              ),
                              TextButton(
                                key: Key('confirm_unconfirmed_marker_${m.markerKey}'),
                                onPressed: _isLoading ? null : () => _confirmUnconfirmedMarker(m),
                                child: const Text(
                                  "Confirm",
                                  style: TextStyle(
                                    color: Colors.greenAccent,
                                    fontSize: 12,
                                    fontWeight: FontWeight.bold,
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
              const SizedBox(height: 20),
              SizedBox(
                width: double.infinity,
                height: 55,
                child: ElevatedButton(
                  key: const Key('labs_analyze_button'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: Colors.blueAccent,
                    disabledBackgroundColor: Colors.grey.shade800,
                  ),
                  onPressed: _isLoading || _selectedFiles.isEmpty ? null : _confirmAndStartParsing,
                  child: _isLoading
                      ? const CircularProgressIndicator(color: Colors.white)
                      : const Text("Analyze 🤖", style: TextStyle(fontSize: 16, color: Colors.white)),
                ),
              ),
              const SizedBox(height: 12),
              SizedBox(
                width: double.infinity,
                height: 48,
                child: TextButton(
                  key: const Key('labs_skip_button'),
                  onPressed: _isLoading ? null : _skipLabsAndContinue,
                  child: Text(
                    "Skip for now (continue without labs)",
                    style: TextStyle(
                      color: _isLoading ? Colors.white24 : Colors.white60,
                      fontSize: 14,
                      fontWeight: FontWeight.w500,
                    ),
                  ),
                ),
              ),
              if (_isOcrStatusUncertain && !_isLoading) ...[
                const SizedBox(height: 12),
                SizedBox(
                  width: double.infinity,
                  height: 48,
                  child: OutlinedButton.icon(
                    key: const Key('labs_check_ocr_status_btn'),
                    style: OutlinedButton.styleFrom(
                      foregroundColor: Colors.cyanAccent,
                      side: const BorderSide(color: Colors.cyanAccent),
                    ),
                    onPressed: _checkLabOcrStatusFromServer,
                    icon: const Icon(Icons.fact_check_outlined, size: 18),
                    label: const Text("Check Server OCR Status", style: TextStyle(fontSize: 15)),
                  ),
                ),
              ],
              if (_errorMessage != null &&
                  _isRetryable &&
                  !_serverOcrInProgress &&
                  !_isOcrMismatchBlocked &&
                  !_isLoading &&
                  _selectedFiles.isNotEmpty) ...[
                const SizedBox(height: 12),
                SizedBox(
                  width: double.infinity,
                  height: 48,
                  child: OutlinedButton.icon(
                    key: const Key('labs_retry_upload_btn'),
                    style: OutlinedButton.styleFrom(
                      foregroundColor: Colors.blueAccent,
                      side: const BorderSide(color: Colors.blueAccent),
                    ),
                    onPressed: _confirmAndStartParsing,
                    icon: const Icon(Icons.refresh, size: 18),
                    label: const Text("Retry Upload", style: TextStyle(fontSize: 15)),
                  ),
                ),
              ],
            ],
          ),
        ),
      ),
    );
  }
}
