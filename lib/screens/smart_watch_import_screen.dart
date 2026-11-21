import 'package:flutter/material.dart';
import 'package:image_picker/image_picker.dart';
import 'package:provider/provider.dart';
import '../services/api/aegis_api_client.dart';
import '../services/api/medical_ai_api_models.dart';
import '../services/api/vitals_api_models.dart';
import '../services/auth/auth_models.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/health_data_provider.dart';
import '../services/sync/vitals_sync_queue.dart';
import '../services/vault_service.dart';
import '../services/vault_storage_service.dart';
import 'upload_analysis_screen.dart';

class SmartWatchImportScreen extends StatefulWidget {
  final AegisApiClient? apiClient;
  final AuthSessionManager? authSessionManager;
  final XFile? initialEcgFile;
  final HealthDataProvider? healthDataProvider;
  final VitalsSyncQueue? syncQueue;
  final VoidCallback? onNavigateToAtlas;
  final bool managedByRootGate;

  const SmartWatchImportScreen({
    super.key,
    this.apiClient,
    this.authSessionManager,
    this.initialEcgFile,
    this.healthDataProvider,
    this.syncQueue,
    this.onNavigateToAtlas,
    this.managedByRootGate = false,
  });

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

class SmartWatchImportScreenState extends State<SmartWatchImportScreen> {
  final TextEditingController _systolicController = TextEditingController();
  final TextEditingController _diastolicController = TextEditingController();
  final TextEditingController _pulseController = TextEditingController();
  final TextEditingController _spo2Controller = TextEditingController();

  String _ecgStatusText = "Upload ECG image";
  bool _isEcgUploaded = false;
  bool _isEcgAnalyzing = false;
  bool _isLocalPersistenceFailed = false;
  bool _isEcgStatusUncertain = false;
  bool _serverEcgInProgress = false;
  bool _isEcgMismatchBlocked = false;
  PendingEcgOperation? _pendingEcgOp;
  String? _errorMessage;
  bool _isRetryable = false;
  XFile? _selectedImageFile;
  EcgVisionIntakeClientResponse? _latestEcgResponse;

  @override
  void initState() {
    super.initState();
    if (widget.initialEcgFile != null) {
      _selectedImageFile = widget.initialEcgFile;
      _processSelectedEcgFile(widget.initialEcgFile!);
    } else {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted) return;
        _restorePendingEcgStateIfAny();
      });
    }
  }

  void _restorePendingEcgStateIfAny() {
    try {
      final vault = Provider.of<VaultService>(context, listen: false);
      final pending = vault.getPendingEcgOperationForCycle(vault.consiliumCycleId);
      if (pending != null && !_isEcgUploaded && !_isEcgAnalyzing) {
        final bool isMismatch = pending.status == 'mismatch_blocked';
        final bool isInFlight = pending.status == 'in_flight';
        setState(() {
          _pendingEcgOp = pending;
          _isEcgStatusUncertain = !isMismatch;
          _serverEcgInProgress = isInFlight;
          _isEcgMismatchBlocked = isMismatch;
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
    _systolicController.dispose();
    _diastolicController.dispose();
    _pulseController.dispose();
    _spo2Controller.dispose();
    super.dispose();
  }

  bool _isSaving = false;
  String? _lastSavedSignature;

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

  Future<void> saveMarkersAndProceed() async {
    if (_isEcgAnalyzing || _isSaving) return;

    final vault = Provider.of<VaultService>(context, listen: false);
    final authMgr = widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);

    // 1. Capture patient and session epoch before any async boundary
    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    final String? capturedAuthPatientId = authMgr?.confirmedAttributionPatientId;

    // 2. Parse and validate inputs against technical bounds
    final int? rawSys = int.tryParse(_systolicController.text.trim());
    final int? rawDia = int.tryParse(_diastolicController.text.trim());
    final int? rawPulse = int.tryParse(_pulseController.text.trim());
    final int? rawSpo2 = int.tryParse(_spo2Controller.text.trim());

    final bool bpValid = SmartWatchImportScreen.isValidBloodPressure(rawSys, rawDia);
    final int? validSys = bpValid ? rawSys : null;
    final int? validDia = bpValid ? rawDia : null;
    final int? validPulse = SmartWatchImportScreen.isValidPulse(rawPulse) ? rawPulse : null;
    final int? validSpo2 = SmartWatchImportScreen.isValidSpo2(rawSpo2) ? rawSpo2 : null;

    final bool hasValidVitals = bpValid || validPulse != null || validSpo2 != null;

    final String? ecgSummary = _latestEcgResponse != null
        ? "ECG recorded on server (v${_latestEcgResponse!.intakeVersion}, ${_latestEcgResponse!.qualityDisplay})"
        : null;

    // 3. Preserve existing local Vault behavior
    vault.updateSmartWatchMetrics(
      systolic: validSys,
      diastolic: validDia,
      pulse: validPulse,
      spo2: validSpo2,
      ecgSummary: ecgSummary,
    );

    // 4. Dispatch to server sync queue if valid vitals are present
    if (hasValidVitals) {
      final signature = '$validSys/$validDia-$validPulse-$validSpo2';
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

        if (healthProvider != null) {
          if (healthProvider.syncQueue == null && syncQueue != null) {
            healthProvider.syncQueue = syncQueue;
          }
          final bool success = await healthProvider.dispatchManualInput(
            systolic: validSys,
            diastolic: validDia,
            pulse: validPulse,
            spo2: validSpo2,
            ecgStatus: ecgSummary,
          );
          if (!success && healthProvider.hasEnqueueError) {
            if (!mounted) return;
            setState(() {
              _isSaving = false;
              _errorMessage = "Sync queue error: ${healthProvider.lastEnqueueErrorMessage}";
            });
            return;
          }
        } else if (syncQueue != null) {
          final measurement = HealthMeasurement(
            timestamp: DateTime.now(),
            pulse: validPulse,
            systolic: validSys,
            diastolic: validDia,
            spo2: validSpo2,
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

    // 5. Patient session epoch fencing check
    if (vault.activePatientId != capturedPatientId ||
        vault.sessionEpoch != capturedEpoch ||
        (authMgr != null && authMgr.confirmedAttributionPatientId != capturedAuthPatientId)) {
      setState(() {
        _isSaving = false;
        _errorMessage = "Patient session changed during save. Operation aborted.";
      });
      return;
    }

    await vault.markOnboardingTelemetryDone(skipped: false);
    if (!mounted) return;
    _navigateToAtlas();
  }

  Future<void> _pickAndAnalyzeEcg() async {
    if (_isEcgAnalyzing) return;

    final ImagePicker picker = ImagePicker();
    final XFile? image = await picker.pickImage(source: ImageSource.gallery);

    if (image == null) return;
    _selectedImageFile = image;
    await _processSelectedEcgFile(image);
  }

  Future<void> _processSelectedEcgFile(XFile image) async {
    if (_isEcgAnalyzing) return;

    setState(() {
      _isEcgAnalyzing = true;
      _isEcgStatusUncertain = false;
      _serverEcgInProgress = false;
      _ecgStatusText = "Analyzing ECG with server Vision...";
      _errorMessage = null;
      _isRetryable = false;
    });

    VaultService? capturedVault;
    String? capturedPatientId;
    int capturedEpoch = 0;
    PendingEcgOperation? activePendingOp;

    try {
      final client = widget.apiClient ?? context.read<AegisApiClient>();
      final authMgr = widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);
      final vault = context.read<VaultService>();
      capturedVault = vault;

      // 1. Client-side pre-validation
      final imageBytes = await image.readAsBytes();
      if (imageBytes.isEmpty) {
        throw const AegisValidationException('Selected ECG image file is empty.');
      }
      if (imageBytes.length > 10 * 1024 * 1024) {
        throw AegisValidationException(
          'Selected image exceeds the maximum allowed size of 10 MB (${(imageBytes.length / (1024 * 1024)).toStringAsFixed(1)} MB).',
        );
      }
      final filename = image.name.isNotEmpty
          ? image.name
          : (image.path.isNotEmpty ? image.path.split(RegExp(r'[\\/]')).last : 'ecg_strip.jpg');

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
              _errorMessage = "Access denied: device session lacks required permission (cascade:intake).";
              _isRetryable = false;
              _ecgStatusText = "Access denied (403)";
            });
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

      // Build EcgUploadFileItem first and compute SHA-256 of the EXACT bytes sent in the multipart request
      final ecgItem = EcgUploadFileItem(
        filename: filename,
        bytes: imageBytes,
      );
      final String fileSha256 = sha256BytesHex(ecgItem.bytes);
      String? resolvedIdempotencyKey;

      if (capturedPatientId != null && capturedPatientId.isNotEmpty) {
        final existingPending = vault.getPendingEcgOperationForCycle(baselineCycleId);
        // Block automatic reuse of a key that was rejected with idempotency_key_payload_mismatch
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
        resolvedIdempotencyKey = 'ecg_idem_${AthenaChatRequest.generateUuidV4()}';
      }

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId || vault.sessionEpoch != capturedEpoch) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage = "Patient session changed before upload. Upload aborted.";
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
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage = "Patient session changed during upload. Upload discarded.";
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
      if (vault.activePatientId != capturedPatientId || vault.sessionEpoch != capturedEpoch) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage = "Patient session changed during persistence. Upload discarded.";
          _isRetryable = false;
          _isLocalPersistenceFailed = false;
        });
        return;
      }

      if (savedLocally) {
        setState(() {
          _isEcgUploaded = true;
          _isEcgAnalyzing = false;
          _isLocalPersistenceFailed = false;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _isEcgMismatchBlocked = false;
          _pendingEcgOp = null;
          _latestEcgResponse = response;
          _errorMessage = null;
          _isRetryable = false;
          if (response.isUnreadable || response.isPoorQuality) {
            _ecgStatusText = "ECG recorded (${response.qualityDisplay}) ⚠️";
          } else {
            _ecgStatusText = "ECG recorded on server (v${response.intakeVersion}) ✓";
          }
        });
      } else {
        setState(() {
          _isEcgUploaded = false;
          _isEcgAnalyzing = false;
          _isLocalPersistenceFailed = true;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _latestEcgResponse = response;
          _errorMessage = "ECG processed on server (v${response.intakeVersion}), but local secure vault save failed.";
          _isRetryable = false;
          _ecgStatusText = "Server OK, local save failed ⚠️";
        });
      }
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
      }
    } on AegisValidationException catch (e) {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = false;
        _errorMessage = e.message;
        _isRetryable = false;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Invalid file. Select another image.";
      });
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
        _errorMessage = "Authentication failed (401). Please pair your device.";
        _isRetryable = false;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Unauthorized (401)";
      });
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
    } on AegisServerException catch (e) {
      if (!mounted) return;
      final retryable = e.statusCode == 502 || e.statusCode == 503 || e.statusCode == 504;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = retryable;
        _errorMessage = "Server error (${e.statusCode}): ${e.message}";
        _isRetryable = retryable;
        _isLocalPersistenceFailed = false;
        _ecgStatusText = "Server error (${e.statusCode})";
      });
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
    }
  }

  /// Read-only status check via GET /cascade/ecg/latest (0 POST calls).
  /// Strictly validates patientId, sessionEpoch, cycleId, imageHash / idempotencyKey, and baselineVersion
  /// so a previous ECG or another patient's/cycle's ECG is NEVER mistaken for the new upload.
  Future<void> _checkEcgStatusFromServer() async {
    if (_isEcgAnalyzing) return;

    final client = widget.apiClient ?? context.read<AegisApiClient>();
    final vault = context.read<VaultService>();
    final authMgr = widget.authSessionManager ?? (mounted ? _tryReadAuthManager() : null);

    final String? capturedPatientId = vault.activePatientId;
    final int capturedEpoch = vault.sessionEpoch;
    final PendingEcgOperation? pendingOp =
        _pendingEcgOp ?? vault.getPendingEcgOperationForCycle(vault.consiliumCycleId);
    final String? expectedCycleId = pendingOp?.cycleId ?? vault.consiliumCycleId;
    final int baselineVersion = pendingOp?.baselineIntakeVersion ?? 0;
    final String? expectedFileSha256 = pendingOp?.fileSha256;
    final String? expectedIdemKey = pendingOp?.idempotencyKey;

    setState(() {
      _isEcgAnalyzing = true;
      _ecgStatusText = "Checking ECG status on server...";
      _errorMessage = null;
    });

    try {
      // Soft pre-check on /cascade/status if supported by server to verify patient & active cycle
      try {
        final cascadeStatus = await client.getCascadeStatus();
        if (!mounted) return;
        if (vault.activePatientId != capturedPatientId ||
            vault.sessionEpoch != capturedEpoch ||
            (authMgr != null &&
                capturedPatientId != null &&
                authMgr.confirmedAttributionPatientId != capturedPatientId)) {
          setState(() {
            _isEcgAnalyzing = false;
            _errorMessage = "Patient session changed during ECG status check. Aborted.";
          });
          return;
        }
        final statusPid = cascadeStatus.patientId.trim();
        if (capturedPatientId != null &&
            statusPid.isNotEmpty &&
            statusPid != capturedPatientId) {
          setState(() {
            _isEcgAnalyzing = false;
            _isEcgStatusUncertain = true;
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
          final String? inFlightHash = cascadeStatus.inFlightEcgImageHash?.trim();
          final String? inFlightIdem = cascadeStatus.inFlightEcgIdempotencyKey?.trim();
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
        // Optional soft check: proceed directly to GET /cascade/ecg/latest
      }

      final latestResponse = await client.getLatestEcg(
        imageHash: expectedFileSha256,
        idempotencyKey: expectedIdemKey,
      );

      if (!mounted) return;
      if (vault.activePatientId != capturedPatientId ||
          vault.sessionEpoch != capturedEpoch ||
          (authMgr != null &&
              capturedPatientId != null &&
              authMgr.confirmedAttributionPatientId != capturedPatientId)) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage = "Patient session changed during ECG status check. Discarded.";
        });
        return;
      }

      // Strict patient attribution check when server returns patient_id
      if (capturedPatientId != null &&
          latestResponse.patientId != null &&
          latestResponse.patientId!.trim().isNotEmpty &&
          latestResponse.patientId!.trim() != capturedPatientId) {
        setState(() {
          _isEcgAnalyzing = false;
          _isEcgStatusUncertain = true;
          _isRetryable = false;
          _ecgStatusText = "Patient mismatch — discarded";
          _errorMessage = "Server ECG belongs to a different patient session. Discarded.";
        });
        return;
      }

      // Strict cycle isolation: never accept an ECG from another cycle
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

      // Strict operation-level identity check (C2-D3.1 / C2-D3.3):
      // Never accept an ECG with a higher intakeVersion if its image_hash or idempotency_key
      // explicitly conflicts with the pending operation!
      final String? respImageHash = latestResponse.imageHash?.trim();
      final String? respIdemKey = latestResponse.idempotencyKey?.trim();
      final bool hasServerImageHash = respImageHash != null && respImageHash.isNotEmpty;
      final bool hasServerIdemKey = respIdemKey != null && respIdemKey.isNotEmpty;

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

      // Strict non-falsification guard when server response lacks explicit image_hash/idempotency_key:
      // An existing ECG with intakeVersion <= pre-upload baselineVersion does NOT prove the new upload succeeded.
      if (!verifiedByHashOrKey && latestResponse.intakeVersion <= baselineVersion) {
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
      if (vault.activePatientId != capturedPatientId || vault.sessionEpoch != capturedEpoch) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage = "Patient session changed during ECG persistence. Discarded.";
        });
        return;
      }

      if (saved) {
        setState(() {
          _isEcgUploaded = true;
          _isEcgAnalyzing = false;
          _isLocalPersistenceFailed = false;
          _isEcgStatusUncertain = false;
          _serverEcgInProgress = false;
          _isEcgMismatchBlocked = false;
          _pendingEcgOp = null;
          _latestEcgResponse = latestResponse;
          _errorMessage = null;
          _isRetryable = false;
          if (latestResponse.isUnreadable || latestResponse.isPoorQuality) {
            _ecgStatusText = "ECG recorded (${latestResponse.qualityDisplay}) ⚠️";
          } else {
            _ecgStatusText = "ECG recorded on server (v${latestResponse.intakeVersion}) ✓";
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
    } on AegisConflictException catch (conflict) {
      if (conflict.isEcgInFlight && pendingOp != null && capturedPatientId != null) {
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
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = false;
        _errorMessage = "Access denied (403): ${e.message}";
      });
    } on AegisAuthException {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = false;
        _errorMessage = "Authentication failed (401). Please pair your device.";
      });
    } on AegisNetworkException catch (e) {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _ecgStatusText = "Offline — ECG status unknown";
        _errorMessage =
            "Network error while checking ECG status: ${e.message}. No automatic retry performed.";
      });
    } on AegisTimeoutException catch (e) {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _ecgStatusText = "Timeout — ECG status unknown";
        _errorMessage =
            "Timed out checking ECG status: ${e.message}. No automatic retry performed.";
      });
    } on AegisApiException catch (e) {
      if (!mounted) return;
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
          _errorMessage = "Could not verify ECG status on server: ${e.message}.";
        });
      }
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _isEcgStatusUncertain = true;
        _serverEcgInProgress = false;
        _errorMessage = "ECG status check error: $e";
      });
    }
  }

  @visibleForTesting
  Future<void> checkEcgStatusFromServerForTesting() => _checkEcgStatusFromServer();

  @visibleForTesting
  Future<void> processSelectedEcgFileForTesting(XFile image) => _processSelectedEcgFile(image);

  Future<void> _recoverLatestEcg() async {
    if (_isEcgAnalyzing) return;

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
      if (vault.activePatientId != capturedPatientId || vault.sessionEpoch != capturedEpoch) {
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
      if (vault.activePatientId != capturedPatientId || vault.sessionEpoch != capturedEpoch) {
        setState(() {
          _isEcgAnalyzing = false;
          _errorMessage = "Patient session changed during storage save.";
          _isLocalPersistenceFailed = false;
        });
        return;
      }

      if (saved) {
        setState(() {
          _isEcgUploaded = true;
          _isEcgAnalyzing = false;
          _isLocalPersistenceFailed = false;
          _latestEcgResponse = latestResponse;
          _errorMessage = null;
          _isRetryable = false;
          if (latestResponse.isUnreadable || latestResponse.isPoorQuality) {
            _ecgStatusText = "ECG recorded (${latestResponse.qualityDisplay}) ⚠️";
          } else {
            _ecgStatusText = "ECG recorded on server (v${latestResponse.intakeVersion}) ✓";
          }
        });
      } else {
        setState(() {
          _isEcgUploaded = false;
          _isEcgAnalyzing = false;
          _isLocalPersistenceFailed = true;
          _latestEcgResponse = latestResponse;
          _errorMessage = "Local secure vault save failed again. Please check device storage.";
          _ecgStatusText = "Server OK, local save failed ⚠️";
        });
      }
    } on AegisForbiddenException catch (e) {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _errorMessage = "Access denied (403): ${e.message}";
        _isLocalPersistenceFailed = false;
      });
    } on AegisAuthException {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _errorMessage = "Authentication failed (401). Please pair your device.";
        _isLocalPersistenceFailed = false;
      });
    } on AegisNetworkException catch (e) {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _errorMessage = "Network connection failed: ${e.message}";
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _isEcgAnalyzing = false;
        _errorMessage = "Recovery error: $e";
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFF1A1A1A),
      body: SafeArea(
        child: SingleChildScrollView(
          padding: const EdgeInsets.symmetric(horizontal: 30, vertical: 40),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.center,
            children: [
              const Text(
                "Great! Base profile configured 🚀",
                textAlign: TextAlign.center,
                style: TextStyle(color: Colors.white, fontSize: 22, fontWeight: FontWeight.bold),
              ),
              const SizedBox(height: 15),
              const Text(
                "To unlock the full power of Aegis, we need vital markers. In the future, these data will be automatically calibrated from Samsung Health via your smartwatch. For now, we can enter them manually or upload them.",
                textAlign: TextAlign.center,
                style: TextStyle(color: Colors.white60, fontSize: 14, height: 1.5),
              ),
              const SizedBox(height: 40),

              // BLOCK 1: ECG
              _buildSectionTitle("1️⃣ Your ECG (Lead I / Image)"),
              const SizedBox(height: 10),
              Row(
                children: [
                  Expanded(
                    child: OutlinedButton.icon(
                      style: OutlinedButton.styleFrom(
                        side: BorderSide(
                          color: _isEcgUploaded
                              ? (_latestEcgResponse != null && _latestEcgResponse!.requiresVerification
                                  ? Colors.amberAccent
                                  : Colors.greenAccent)
                              : Colors.white24,
                        ),
                        minimumSize: const Size(0, 50),
                      ),
                      icon: _isEcgAnalyzing
                          ? const SizedBox(
                              width: 18,
                              height: 18,
                              child: CircularProgressIndicator(strokeWidth: 2, color: Colors.greenAccent),
                            )
                          : Icon(
                              _isEcgUploaded
                                  ? (_latestEcgResponse != null && _latestEcgResponse!.requiresVerification
                                      ? Icons.warning_amber_rounded
                                      : Icons.check_circle_outline)
                                  : Icons.add_photo_alternate_outlined,
                              color: _isEcgUploaded
                                  ? (_latestEcgResponse != null && _latestEcgResponse!.requiresVerification
                                      ? Colors.amberAccent
                                      : Colors.greenAccent)
                                  : Colors.white,
                            ),
                      label: Text(
                        _ecgStatusText,
                        style: TextStyle(
                          color: _isEcgUploaded
                              ? (_latestEcgResponse != null && _latestEcgResponse!.requiresVerification
                                  ? Colors.amberAccent
                                  : Colors.greenAccent)
                              : Colors.white,
                          fontSize: 13,
                        ),
                      ),
                      onPressed: _isEcgAnalyzing ? null : _pickAndAnalyzeEcg,
                    ),
                  ),
                  if (_isEcgUploaded || _isEcgAnalyzing || _selectedImageFile != null || _isLocalPersistenceFailed) ...[
                    const SizedBox(width: 10),
                    IconButton(
                      icon: const Icon(Icons.close, color: Colors.redAccent),
                      onPressed: _isEcgAnalyzing
                          ? null
                          : () {
                              setState(() {
                                _ecgStatusText = "Upload ECG image";
                                _isEcgUploaded = false;
                                _selectedImageFile = null;
                                _latestEcgResponse = null;
                                _errorMessage = null;
                                _isRetryable = false;
                                _isLocalPersistenceFailed = false;
                              });
                            },
                    ),
                  ],
                ],
              ),

              // ECG DETAILS CARD (ONLY CLIENT-PERMITTED METADATA)
              if (_latestEcgResponse != null) ...[
                const SizedBox(height: 12),
                Container(
                  width: double.infinity,
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: const Color(0xFF222222),
                    borderRadius: BorderRadius.circular(8),
                    border: Border.all(
                      color: _latestEcgResponse!.requiresVerification
                          ? Colors.amber.shade700
                          : Colors.green.shade800,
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
                            size: 16,
                            color: _latestEcgResponse!.requiresVerification
                                ? Colors.amberAccent
                                : Colors.greenAccent,
                          ),
                          const SizedBox(width: 6),
                          Text(
                            "ECG Intake Record (v${_latestEcgResponse!.intakeVersion})",
                            style: const TextStyle(color: Colors.white, fontWeight: FontWeight.bold, fontSize: 13),
                          ),
                        ],
                      ),
                      const SizedBox(height: 8),
                      Text(
                        "• Type: ${_latestEcgResponse!.recordingTypeDisplay}",
                        style: const TextStyle(color: Colors.white70, fontSize: 12),
                      ),
                      const SizedBox(height: 4),
                      Text(
                        "• Technical Quality: ${_latestEcgResponse!.qualityDisplay}",
                        style: TextStyle(
                          color: _latestEcgResponse!.requiresVerification
                              ? Colors.amberAccent
                              : Colors.white70,
                          fontSize: 12,
                        ),
                      ),
                      const SizedBox(height: 4),
                      Text(
                        "• Server Upload Time: ${_latestEcgResponse!.createdAtUtc}",
                        style: const TextStyle(color: Colors.white54, fontSize: 11),
                      ),
                      const SizedBox(height: 4),
                      Text(
                        "• Consilium Status: ${_latestEcgResponse!.primaryConsiliumConcluded ? 'Concluded' : 'Pending Consilium synthesis'}",
                        style: const TextStyle(color: Colors.white54, fontSize: 11),
                      ),
                      if (_latestEcgResponse!.requiresVerification) ...[
                        const SizedBox(height: 8),
                        Container(
                          padding: const EdgeInsets.all(8),
                          decoration: BoxDecoration(
                            color: const Color(0xFF332511),
                            borderRadius: BorderRadius.circular(6),
                          ),
                          child: Text(
                            "⚠️ Low technical quality or noise detected. Analysis during consilium may be limited. Please verify or take a clearer recording.",
                            style: TextStyle(color: Colors.amber.shade200, fontSize: 11),
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
              ],

              // ERROR MESSAGE DISPLAY
              if (_errorMessage != null) ...[
                const SizedBox(height: 10),
                Align(
                  alignment: Alignment.centerLeft,
                  child: Text(
                    _errorMessage!,
                    style: const TextStyle(color: Colors.redAccent, fontSize: 12),
                  ),
                ),
              ],

              // STATUS CHECK BUTTON (SAFE READ-ONLY VERIFICATION AFTER TIMEOUT/INTERRUPTION - 0 POST CALLS)
              if (_isEcgStatusUncertain && !_isEcgAnalyzing && !_isLocalPersistenceFailed) ...[
                const SizedBox(height: 8),
                Align(
                  alignment: Alignment.centerLeft,
                  child: TextButton.icon(
                    key: const Key('ecg_check_status_btn'),
                    style: TextButton.styleFrom(foregroundColor: Colors.cyanAccent),
                    onPressed: _checkEcgStatusFromServer,
                    icon: const Icon(Icons.fact_check_outlined, size: 16),
                    label: const Text("Check Server Status", style: TextStyle(fontSize: 13)),
                  ),
                ),
              ],

              // RETRY BUTTON (ONLY FOR NETWORK/TIMEOUT/SERVER ERRORS - NEVER FOR LOCAL PERSISTENCE, IN-FLIGHT OR MISMATCH)
              if (_errorMessage != null &&
                  _isRetryable &&
                  !_serverEcgInProgress &&
                  !_isEcgMismatchBlocked &&
                  !_isEcgAnalyzing &&
                  _selectedImageFile != null) ...[
                const SizedBox(height: 8),
                Align(
                  alignment: Alignment.centerLeft,
                  child: TextButton.icon(
                    key: const Key('ecg_retry_upload_btn'),
                    style: TextButton.styleFrom(foregroundColor: Colors.blueAccent),
                    onPressed: () => _processSelectedEcgFile(_selectedImageFile!),
                    icon: const Icon(Icons.refresh, size: 16),
                    label: const Text("Retry Upload", style: TextStyle(fontSize: 13)),
                  ),
                ),
              ],

              // RECOVERY BUTTON (FOR LOCAL STORAGE FAILURE WITHOUT RE-RUNNING OCR)
              if (_isLocalPersistenceFailed && !_isEcgAnalyzing) ...[
                const SizedBox(height: 8),
                Align(
                  alignment: Alignment.centerLeft,
                  child: TextButton.icon(
                    style: TextButton.styleFrom(foregroundColor: Colors.amberAccent),
                    onPressed: _recoverLatestEcg,
                    icon: const Icon(Icons.sync, size: 16),
                    label: const Text("Recover from Server (GET Latest)", style: TextStyle(fontSize: 13)),
                  ),
                ),
              ],

              const SizedBox(height: 30),

              // BLOCK 2: Blood Pressure (BP)
              _buildSectionTitle("2️⃣ Blood Pressure (mmHg)"),
              const SizedBox(height: 10),
              Row(
                children: [
                  Expanded(
                    child: TextField(
                      controller: _systolicController,
                      keyboardType: TextInputType.number,
                      enabled: !_isEcgAnalyzing && !_isSaving,
                      style: const TextStyle(color: Colors.white),
                      decoration: const InputDecoration(
                        hintText: "Sys (e.g. 120)",
                        hintStyle: TextStyle(color: Colors.white24),
                        enabledBorder: UnderlineInputBorder(borderSide: BorderSide(color: Colors.white24)),
                      ),
                    ),
                  ),
                  const SizedBox(width: 20),
                  const Text("/", style: TextStyle(color: Colors.white38, fontSize: 24)),
                  const SizedBox(width: 20),
                  Expanded(
                    child: TextField(
                      controller: _diastolicController,
                      keyboardType: TextInputType.number,
                      enabled: !_isEcgAnalyzing && !_isSaving,
                      style: const TextStyle(color: Colors.white),
                      decoration: const InputDecoration(
                        hintText: "Dia (e.g. 80)",
                        hintStyle: TextStyle(color: Colors.white24),
                        enabledBorder: UnderlineInputBorder(borderSide: BorderSide(color: Colors.white24)),
                      ),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 30),

              // BLOCK 3: Pulse and Saturation
              Row(
                children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        _buildSectionTitle("3️⃣ Pulse (bpm)"),
                        TextField(
                          controller: _pulseController,
                          keyboardType: TextInputType.number,
                          enabled: !_isEcgAnalyzing && !_isSaving,
                          style: const TextStyle(color: Colors.white),
                          decoration: const InputDecoration(
                            hintText: "E.g. 72",
                            hintStyle: TextStyle(color: Colors.white24),
                            enabledBorder: UnderlineInputBorder(borderSide: BorderSide(color: Colors.white24)),
                          ),
                        ),
                      ],
                    ),
                  ),
                  const SizedBox(width: 40),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        _buildSectionTitle("4️⃣ SpO₂ Saturation (%)"),
                        TextField(
                          controller: _spo2Controller,
                          keyboardType: TextInputType.number,
                          enabled: !_isEcgAnalyzing && !_isSaving,
                          style: const TextStyle(color: Colors.white),
                          decoration: const InputDecoration(
                            hintText: "E.g. 98",
                            hintStyle: TextStyle(color: Colors.white24),
                            enabledBorder: UnderlineInputBorder(borderSide: BorderSide(color: Colors.white24)),
                          ),
                        ),
                      ],
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 50),

              // SAVE DATA BUTTON (DISABLED DURING ANALYSIS OR SAVING)
              SizedBox(
                width: double.infinity,
                height: 55,
                child: ElevatedButton(
                  key: const Key('telemetry_save_button'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: (_isEcgAnalyzing || _isSaving)
                        ? Colors.white10
                        : const Color(0x1A00FF7F),
                    disabledBackgroundColor: Colors.white10,
                    side: BorderSide(
                      color: (_isEcgAnalyzing || _isSaving) ? Colors.white12 : Colors.greenAccent,
                      width: 1,
                    ),
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                  ),
                  onPressed: (_isEcgAnalyzing || _isSaving)
                      ? null
                      : saveMarkersAndProceed,
                  child: (_isEcgAnalyzing || _isSaving)
                      ? Row(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            const SizedBox(
                              width: 18,
                              height: 18,
                              child: CircularProgressIndicator(strokeWidth: 2, color: Colors.white38),
                            ),
                            const SizedBox(width: 12),
                            Text(
                              _isEcgAnalyzing ? "Analyzing image..." : "Saving markers...",
                              style: const TextStyle(color: Colors.white38, fontSize: 15),
                            ),
                          ],
                        )
                      : const Text(
                          "Save markers ⌚",
                          style: TextStyle(color: Colors.greenAccent, fontSize: 16, fontWeight: FontWeight.bold),
                        ),
                ),
              ),
              const SizedBox(height: 15),

              // SKIP ALL BUTTON
              TextButton(
                key: const Key('telemetry_skip_button'),
                onPressed: (_isEcgAnalyzing || _isSaving)
                    ? null
                    : () async {
                        final vault =
                            Provider.of<VaultService>(context, listen: false);
                        await vault.markOnboardingTelemetryDone(skipped: true);
                        if (!mounted) return;
                        _navigateToAtlas();
                      },
                child: Text(
                  "Skip this step",
                  style: TextStyle(color: (_isEcgAnalyzing || _isSaving) ? Colors.white12 : Colors.white38, fontSize: 14),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildSectionTitle(String title) {
    return Align(
      alignment: Alignment.centerLeft,
      child: Text(title, style: const TextStyle(color: Colors.white70, fontSize: 13, fontWeight: FontWeight.w500)),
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
