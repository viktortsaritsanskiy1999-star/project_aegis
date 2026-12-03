import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:provider/provider.dart';
import '../services/api/aegis_api_client.dart';
import '../services/api/medical_ai_api_models.dart';
import '../services/api/vitals_api_models.dart';
import '../services/auth/auth_session_manager.dart';
import '../services/sync/vitals_sync_queue.dart';
import '../services/vault_service.dart';
import '../main.dart';

enum ConsiliumScreenState {
  checkingReadiness,
  readyToRun,
  contextMissing,
  executing,
  alreadyCompleted,
  temporarilyBusy,
  error,
}

/// Authoritative status of each of the 3 C4-D.3 Pipeline Tracker stages.
enum ConsiliumPipelineStageStatus {
  queued,
  active,
  done,
  failed,
}

/// Canonical forward progression order for C4-E.3 monotonic visual stage guard:
/// SPECIALISTS -> DEPUTY -> CHIEF -> FINALIZING -> CONSENSUS REACHED.
enum ConsiliumVisualProgressStage {
  specialists,
  deputy,
  chief,
  finalizing,
  consensusReached,
}

class AegisConsiliumScreen extends StatefulWidget {
  final AegisApiClient? apiClient;
  final AuthSessionManager? authSessionManager;
  final VaultService? vaultService;
  final bool managedByRootGate;

  const AegisConsiliumScreen({
    super.key,
    this.apiClient,
    this.authSessionManager,
    this.vaultService,
    this.managedByRootGate = false,
  });

  @override
  State<AegisConsiliumScreen> createState() => _AegisConsiliumScreenState();
}

class _AegisConsiliumScreenState extends State<AegisConsiliumScreen>
    with TickerProviderStateMixin, WidgetsBindingObserver {
  // AEGIS C4-D.3 Design System Palette
  static const Color _bgPrimary = Color(0xFF080B10);
  static const Color _cardSurface = Color(0xFF0E131A);
  static const Color _techBlockBg = Color(0xFF0A0E14);
  static const Color _inactiveSurface = Color(0xFF11161F);
  static const Color _borderStandard = Color(0xFF222B38);
  static const Color _borderAccent = Color(0xFF1B4952);
  static const Color _cyanPrimary = Color(0xFF2CE8F5);
  static const Color _cyanCore = Color(0xFFE6FCFF);

  /// Canonical 8 Organ Specialist keys matching Backend C4-D.1 `SYSTEM_KEYS`.
  static const List<String> canonicalSystemKeys = <String>[
    'cvs',
    'gi_tract',
    'respiratory',
    'nervous',
    'musculoskeletal',
    'kidneys',
    'immune',
    'endocrine',
  ];

  static const Map<String, String> _specialistShortLabels = <String, String>{
    'cvs': 'CVS',
    'gi_tract': 'GI',
    'respiratory': 'RESP',
    'nervous': 'CNS',
    'musculoskeletal': 'MSK',
    'kidneys': 'RENAL',
    'immune': 'IMM',
    'endocrine': 'ENDO',
  };

  /// Educational facts for the C4-D.3 INSIGHT CARD (general medical synthesis facts only,
  /// never fabricated patient-specific findings or unverified claims of active checks).
  static const List<Map<String, String>> _educationalInsights =
      <Map<String, String>>[
    {
      'tag': 'MULTI-SYSTEM ARCHITECTURE',
      'text':
          'Eight domain-specific neural agents evaluate organ systems independently before cross-system reconciliation.',
    },
    {
      'tag': 'CLINICAL AUDIT GATE',
      'text':
          'The Deputy Chief Physician model audits inter-system correlations and flags conflicting physiological hypotheses.',
    },
    {
      'tag': 'BIOMARKER CONTEXTUALIZATION',
      'text':
          'Laboratory observations are interpreted alongside resting hemodynamics, anamnesis history, and demographic baselines.',
    },
    {
      'tag': 'CHIEF MEDICAL SYNTHESIS',
      'text':
          'The Chief Physician model synthesizes an integral baseline strategy and Personalized Vitals Monitoring thresholds.',
    },
  ];

  ConsiliumScreenState _state = ConsiliumScreenState.checkingReadiness;
  String? _statusExplanation;
  ClientCascadeStatusResponse? _cascadeStatus;
  int _requestEpoch = 0;
  int _attemptSequence = 0;
  int? _inFlightPollEpoch;
  String? _trackedPatientId;
  String? _activeConsiliumCycleId;
  String? _stableIdempotencyKey;

  // C4-E.3 monotonic stage high-water state scoped to (patientId, cycleId, attempt)
  String? _monotonicScopeKey;
  String? _trackedServerAttemptIdempotencyKey;
  ConsiliumVisualProgressStage _highWaterStage =
      ConsiliumVisualProgressStage.specialists;
  Set<String> _highWaterCompletedSpecialists = <String>{};
  bool _highWaterDeputyCompleted = false;
  bool _highWaterChiefCompleted = false;

  bool _isRunPrimaryPostInFlight = false;
  bool _isReconnecting = false;
  bool _isConfirmingDashboardOpen = false;
  bool _isPlayingShockwave = false;
  bool _shockwaveTriggeredHandoff = false;
  String? _pendingShockwaveCycleId;
  String? _hapticTriggeredForCycleId;

  Timer? _pollTimer;
  Timer? _insightTimer;
  int _currentInsightIndex = 0;
  late final PageController _insightPageController;

  late final AnimationController _entranceController;
  late final AnimationController _radarPulseController;
  late final AnimationController _deputyOrbitController;
  late final AnimationController _shockwaveController;

  AegisApiClient _resolveApiClient() =>
      widget.apiClient ?? context.read<AegisApiClient>();

  AuthSessionManager? _resolveAuthManager() {
    if (widget.authSessionManager != null) return widget.authSessionManager;
    try {
      return context.read<AuthSessionManager>();
    } catch (_) {
      return null;
    }
  }

  VaultService _resolveVaultService() =>
      widget.vaultService ?? context.read<VaultService>();

  bool get _reduceMotion =>
      MediaQuery.maybeOf(context)?.disableAnimations ?? false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _insightPageController = PageController();
    _entranceController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 550),
    );
    _radarPulseController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 2400),
    );
    _deputyOrbitController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 5200),
    );
    _shockwaveController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 380),
    )..addListener(_onShockwaveTick);

    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      if (_reduceMotion) {
        _entranceController.value = 1.0;
      } else {
        _entranceController.forward(from: 0.0);
      }
      final auth = _resolveAuthManager();
      _trackedPatientId = auth?.confirmedAttributionPatientId;
      auth?.addListener(_onAuthChanged);
      _checkReadiness();
    });
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _stopPolling();
    _stopInsightTimer();
    _stopRadarPulse();
    _insightPageController.dispose();
    _entranceController.dispose();
    _radarPulseController.dispose();
    _deputyOrbitController.dispose();
    _shockwaveController.removeListener(_onShockwaveTick);
    _shockwaveController.dispose();
    final auth = _resolveAuthManager();
    auth?.removeListener(_onAuthChanged);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (!mounted) return;
    if (state == AppLifecycleState.paused ||
        state == AppLifecycleState.detached) {
      _stopPolling();
      _stopInsightTimer();
    } else if (state == AppLifecycleState.resumed) {
      if (_state == ConsiliumScreenState.executing) {
        _startInsightTimer();
        _scheduleNextStatusPoll(immediate: true);
      }
    }
  }

  void _startRadarPulse() {
    if (_reduceMotion) return;
    if (!_radarPulseController.isAnimating) {
      _radarPulseController.repeat(reverse: true);
    }
    if (!_deputyOrbitController.isAnimating) {
      _deputyOrbitController.repeat();
    }
  }

  void _stopRadarPulse() {
    if (_radarPulseController.isAnimating) {
      _radarPulseController.stop();
      _radarPulseController.value = 0.0;
    }
    if (_deputyOrbitController.isAnimating) {
      _deputyOrbitController.stop();
      _deputyOrbitController.value = 0.0;
    }
  }

  void _startInsightTimer() {
    _insightTimer?.cancel();
    _insightTimer = Timer.periodic(const Duration(seconds: 13), (_) {
      if (!mounted || _state != ConsiliumScreenState.executing) {
        _stopInsightTimer();
        return;
      }
      final int nextIdx =
          (_currentInsightIndex + 1) % _educationalInsights.length;
      setState(() {
        _currentInsightIndex = nextIdx;
      });
      if (_insightPageController.hasClients) {
        if (_reduceMotion) {
          _insightPageController.jumpToPage(nextIdx);
        } else {
          _insightPageController.animateToPage(
            nextIdx,
            duration: const Duration(milliseconds: 320),
            curve: Curves.easeOutCubic,
          );
        }
      }
    });
  }

  void _stopInsightTimer() {
    _insightTimer?.cancel();
    _insightTimer = null;
  }

  void _stopPolling() {
    _pollTimer?.cancel();
    _pollTimer = null;
  }

  void _scheduleNextStatusPoll({bool immediate = false}) {
    if (!mounted || _state != ConsiliumScreenState.executing) {
      _stopPolling();
      return;
    }
    _pollTimer?.cancel();
    if (immediate) {
      _pollTimer = Timer(Duration.zero, _pollServerStatusOnce);
    } else {
      _pollTimer = Timer(const Duration(seconds: 2), _pollServerStatusOnce);
    }
  }

  void _triggerConsensusReachedHapticOnce(String? cycleId) {
    final String key = (cycleId != null && cycleId.trim().isNotEmpty)
        ? cycleId.trim()
        : 'default_cycle';
    if (_hapticTriggeredForCycleId == key) return;
    _hapticTriggeredForCycleId = key;
    try {
      HapticFeedback.lightImpact();
    } catch (_) {}
  }

  void _resetMonotonicProgressForNewAttempt({
    bool incrementAttemptSequence = true,
  }) {
    if (incrementAttemptSequence) {
      _attemptSequence++;
    }
    _monotonicScopeKey = null;
    _trackedServerAttemptIdempotencyKey = null;
    _highWaterStage = ConsiliumVisualProgressStage.specialists;
    _highWaterCompletedSpecialists = <String>{};
    _highWaterDeputyCompleted = false;
    _highWaterChiefCompleted = false;
  }

  ConsiliumVisualProgressStage _resolveVisualStageFromServerStatus(
    ClientCascadeStatusResponse status,
  ) {
    if (_state == ConsiliumScreenState.alreadyCompleted) {
      return ConsiliumVisualProgressStage.consensusReached;
    }
    final String stage = status.primaryConsiliumStage.trim().toLowerCase();
    final String runStatus = status.primaryConsiliumStatus.trim().toLowerCase();
    if (stage == 'finalizing' ||
        stage == 'prepared' ||
        stage == 'completed' ||
        runStatus == 'prepared' ||
        runStatus == 'completed' ||
        status.isPrimaryConsiliumCompleted ||
        status.isNeoPreparedAwaitingActivation ||
        status.primaryConsiliumChiefCompleted) {
      return ConsiliumVisualProgressStage.finalizing;
    }
    if (stage == 'chief_synthesis') {
      return ConsiliumVisualProgressStage.chief;
    }
    if (stage == 'deputy_review' || status.primaryConsiliumDeputyCompleted) {
      return ConsiliumVisualProgressStage.deputy;
    }
    return ConsiliumVisualProgressStage.specialists;
  }

  /// Applies an incoming `ClientCascadeStatusResponse` with C4-E.3 monotonic stage protection
  /// scoped to `(patientId, cycleId, _attemptSequence)`.
  ///
  /// Returns `true` if the update was accepted, or `false` if it was rejected as a
  /// stale backward visual update within the same attempt.
  bool _applyServerCascadeStatus(
    ClientCascadeStatusResponse incoming, {
    required String patientId,
    String? cycleId,
  }) {
    final String resolvedCycle = (cycleId ??
            incoming.activeCycleId ??
            _activeConsiliumCycleId ??
            '')
        .trim();
    final String scopeKey =
        '${patientId.trim()}|$resolvedCycle|$_attemptSequence';
    final String? serverIdemKey =
        incoming.primaryConsiliumInFlightIdempotencyKey?.trim();

    if (_monotonicScopeKey != scopeKey ||
        (serverIdemKey != null &&
            serverIdemKey.isNotEmpty &&
            _trackedServerAttemptIdempotencyKey != null &&
            _trackedServerAttemptIdempotencyKey != serverIdemKey)) {
      _monotonicScopeKey = scopeKey;
      _trackedServerAttemptIdempotencyKey =
          (serverIdemKey != null && serverIdemKey.isNotEmpty)
              ? serverIdemKey
              : null;
      _highWaterStage = ConsiliumVisualProgressStage.specialists;
      _highWaterCompletedSpecialists = <String>{};
      _highWaterDeputyCompleted = false;
      _highWaterChiefCompleted = false;
    } else if (serverIdemKey != null && serverIdemKey.isNotEmpty) {
      _trackedServerAttemptIdempotencyKey = serverIdemKey;
    }

    // Terminal failure or interruption is always accepted immediately so RETRY works cleanly.
    if (incoming.isPrimaryConsiliumFailedOrInterrupted) {
      _cascadeStatus = incoming;
      return true;
    }

    final ConsiliumVisualProgressStage incomingStage =
        _resolveVisualStageFromServerStatus(incoming);

    // Reject stale backward stage regression within the same attempt (e.g., CHIEF -> DEPUTY).
    if (incomingStage.index < _highWaterStage.index) {
      return false;
    }

    final Set<String> incomingSpecs = incoming
        .primaryConsiliumCompletedSpecialists
        .map((s) => s.trim())
        .where((s) => s.isNotEmpty)
        .toSet();

    // If still in SPECIALISTS stage, reject a stale poll that reports fewer completed specialists
    // than already confirmed in the current attempt.
    if (incomingStage == ConsiliumVisualProgressStage.specialists &&
        _highWaterStage == ConsiliumVisualProgressStage.specialists &&
        incomingSpecs.length < _highWaterCompletedSpecialists.length &&
        !incoming.isPrimaryConsiliumCompleted) {
      return false;
    }

    _highWaterStage = incomingStage;
    _highWaterCompletedSpecialists.addAll(incomingSpecs);
    if (incoming.primaryConsiliumDeputyCompleted ||
        incomingStage.index >= ConsiliumVisualProgressStage.chief.index) {
      _highWaterDeputyCompleted = true;
    }
    if (incoming.primaryConsiliumChiefCompleted ||
        incomingStage.index >= ConsiliumVisualProgressStage.finalizing.index) {
      _highWaterChiefCompleted = true;
    }
    _cascadeStatus = incoming;
    return true;
  }

  void _onAuthChanged() {
    if (!mounted) return;
    final auth = _resolveAuthManager();
    final currentId = auth?.confirmedAttributionPatientId;
    if (currentId != _trackedPatientId) {
      _trackedPatientId = currentId;
      _stableIdempotencyKey = null;
      _activeConsiliumCycleId = null;
      _resetMonotonicProgressForNewAttempt(incrementAttemptSequence: true);
      _stopPolling();
      _stopInsightTimer();
      _stopRadarPulse();
      _checkReadiness();
    }
  }

  bool _hasServerC4D1ProgressMetadata(ClientCascadeStatusResponse status) {
    if (widget.managedByRootGate) {
      return status.isPrimaryConsiliumInFlight ||
          status.isPrimaryConsiliumFailedOrInterrupted ||
          status.primaryConsiliumCompletedSpecialists.isNotEmpty ||
          status.primaryConsiliumDeputyCompleted ||
          status.primaryConsiliumChiefCompleted ||
          (status.primaryConsiliumStatus != 'idle' &&
              status.primaryConsiliumStatus != 'completed');
    }
    return status.isPrimaryConsiliumInFlight ||
        status.isPrimaryConsiliumFailedOrInterrupted ||
        (!status.isNeoPreparedAwaitingActivation &&
            !status.isPrimaryConsiliumCompleted &&
            status.primaryConsiliumCompletedSpecialists.isNotEmpty);
  }

  bool _validateClientReportsForCompletion(
    List<ClientModelReportResponse> reports,
  ) {
    final hasValidOverall = reports.any(
      (r) =>
          r.reportType == 'user_overall_report' &&
          r.privacyLevel == 'client_facing' &&
          r.content.summary.trim().isNotEmpty,
    );
    if (!hasValidOverall) return false;
    final invalidSystemReport = reports.any(
      (r) =>
          r.reportType.startsWith('system_user_report_') &&
          (r.privacyLevel != 'client_facing' ||
              r.content.summary.trim().isEmpty),
    );
    return !invalidSystemReport;
  }

  List<String> _lastMissingRequirements = const <String>[];

  VitalsSyncQueue? _tryReadSyncQueue() {
    try {
      return Provider.of<VitalsSyncQueue?>(context, listen: false);
    } catch (_) {
      return null;
    }
  }

  List<String> _extractMissingRequirementsFromMessage(String message) {
    final lower = message.toLowerCase();
    final List<String> reqs = <String>[];
    if (lower.contains('missing_anamnesis') || lower.contains('anamnesis')) {
      reqs.add('missing_anamnesis');
    }
    if (lower.contains('missing_vitals') ||
        (lower.contains('baseline vitals') && lower.contains('missing'))) {
      reqs.add('missing_vitals');
    }
    if (lower.contains('invalid_vitals') ||
        lower.contains('physiological bounds')) {
      reqs.add('invalid_vitals');
    }
    if (lower.contains('labs_processing') ||
        lower.contains('ocr processing is still in progress')) {
      reqs.add('labs_processing');
    }
    if (lower.contains('missing_verified_labs') ||
        lower.contains('shared_labs_table') ||
        lower.contains('laboratory_ledger') ||
        lower.contains('confirmed laboratory')) {
      reqs.add('missing_verified_labs');
    }
    return reqs;
  }

  bool _isReadinessConflictMessage(String message) {
    final lower = message.toLowerCase();
    if (_extractMissingRequirementsFromMessage(message).isNotEmpty) {
      return true;
    }
    return lower.contains('consilium_not_ready') ||
        lower.contains('missing') ||
        lower.contains('baseline vitals') ||
        lower.contains('laboratory');
  }

  String _buildMissingReadinessExplanation(
    List<String> missingReqs, {
    String? fallbackDetail,
  }) {
    final List<String> items = <String>[];
    if (missingReqs.contains('missing_anamnesis')) {
      items.add('completed Anamnesis (M1)');
    }
    if (missingReqs.contains('missing_vitals')) {
      items.add('4 Baseline Vitals (SYS, DIA, PULSE, SpO2)');
    }
    if (missingReqs.contains('invalid_vitals')) {
      items.add('valid physiological Baseline Vitals');
    }
    if (missingReqs.contains('labs_processing')) {
      items.add('completion of active Lab OCR processing');
    }
    if (missingReqs.contains('missing_verified_labs')) {
      items.add('server-confirmed Laboratory Biomarkers');
    }
    if (items.isEmpty) {
      return fallbackDetail ??
          'Clinical readiness requirements are not yet complete on the server.';
    }
    return 'Cannot launch Consilium: missing ${items.join(", ")} for the active cycle. '
        'Return to complete and synchronize your clinical data.';
  }

  Future<void> _onReturnToOnboardingPressed() async {
    if (!mounted) return;
    final vault = _resolveVaultService();
    final auth = _resolveAuthManager();
    final String? resolvedCycleId =
        (_activeConsiliumCycleId != null &&
                _activeConsiliumCycleId!.trim().isNotEmpty)
            ? _activeConsiliumCycleId!.trim()
            : (_cascadeStatus?.activeCycleId?.trim().isNotEmpty == true
                ? _cascadeStatus!.activeCycleId!.trim()
                : (vault.consiliumCycleId?.trim().isNotEmpty == true
                    ? vault.consiliumCycleId!.trim()
                    : vault.anamnesisCycleId?.trim()));
    final bool resetVitals =
        _lastMissingRequirements.contains('missing_vitals') ||
            _lastMissingRequirements.contains('invalid_vitals') ||
            _cascadeStatus?.hasPreparatoryVitals == false ||
            (_statusExplanation ?? '').toLowerCase().contains('vital');

    await vault.rollbackConsiliumLaunchForMissingReadiness(
      cycleId: resolvedCycleId,
      resetTelemetry: resetVitals,
      expectedPatientId:
          auth?.confirmedAttributionPatientId ?? vault.activePatientId,
    );
    if (!mounted) return;
    if (!widget.managedByRootGate && Navigator.of(context).canPop()) {
      Navigator.of(context).pop();
    }
  }

  /// Checks server readiness without initiating an unconfirmed execution cascade.
  Future<void> _checkReadiness() async {
    if (!mounted) return;
    _stopPolling();
    _stopInsightTimer();
    _stopRadarPulse();

    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();

    // If Primary Consilium is already confirmed in local Vault and awaiting manual
    // dashboard open (or session is offline/expired), render alreadyCompleted state
    // (CONSENSUS REACHED) so the user always has OPEN HEALTH DASHBOARD available.
    if (isPrimaryConsiliumConfirmed(vault: vault, auth: auth) &&
        (vault.isConsiliumAwaitingDashboardOpenForCycle(
                vault.consiliumCycleId) ||
            auth == null ||
            !auth.isAuthenticated)) {
      setState(() {
        _state = ConsiliumScreenState.alreadyCompleted;
        _isReconnecting = false;
        _statusExplanation =
            "Primary Consilium has already concluded for this cycle.";
      });
      _triggerConsensusReachedHapticOnce(vault.consiliumCycleId);
      return;
    }

    if (auth == null || !auth.isAuthenticated) {
      setState(() {
        _state = ConsiliumScreenState.error;
        _isReconnecting = false;
        _statusExplanation = "Device authentication required.";
      });
      return;
    }

    final patientId = auth.confirmedAttributionPatientId;
    if (patientId == null) {
      setState(() {
        _state = ConsiliumScreenState.error;
        _isReconnecting = false;
        _statusExplanation = "Active patient session not found.";
      });
      return;
    }

    final int epoch = ++_requestEpoch;
    setState(() {
      _state = ConsiliumScreenState.checkingReadiness;
      _isReconnecting = false;
      _statusExplanation = "Checking server medical cycle readiness...";
    });

    final apiClient = _resolveApiClient();
    final int initialVaultEpoch = vault.sessionEpoch;

    try {
      final syncQueue = _tryReadSyncQueue();
      if (syncQueue != null &&
          syncQueue.activePatientPendingItems.isNotEmpty) {
        try {
          await syncQueue.flush(ignoreBackoff: true);
        } catch (_) {}
        if (!mounted ||
            _requestEpoch != epoch ||
            auth.confirmedAttributionPatientId != patientId ||
            vault.sessionEpoch != initialVaultEpoch) {
          return;
        }
      }

      final status = await apiClient.getCascadeStatus();

      // Epoch & attribution fence check after network hop
      if (!mounted ||
          _requestEpoch != epoch ||
          auth.confirmedAttributionPatientId != patientId ||
          vault.sessionEpoch != initialVaultEpoch) {
        return;
      }

      final statusPatient = status.patientId.trim();
      if (statusPatient.isNotEmpty && statusPatient != patientId) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Patient session mismatch while checking medical cycle status.";
        });
        return;
      }

      final String? activeCycleId = status.activeCycleId?.trim();
      if (!status.hasActiveCycle ||
          activeCycleId == null ||
          activeCycleId.isEmpty) {
        setState(() {
          _state = ConsiliumScreenState.contextMissing;
          _statusExplanation = "No active clinical cycle found for patient.";
        });
        return;
      }

      _applyServerCascadeStatus(
        status,
        patientId: patientId,
        cycleId: activeCycleId,
      );

      if (vault.isNeoReassessment &&
          vault.neoPreviousCycleId != null &&
          vault.neoPreviousCycleId!.isNotEmpty &&
          activeCycleId == vault.neoPreviousCycleId) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Stale previous cycle status detected during Neo reassessment.";
        });
        return;
      }

      _activeConsiliumCycleId = activeCycleId;
      final PendingConsiliumOperation? preSyncPendingOp =
          vault.getPendingConsiliumOperationForCycle(activeCycleId);
      final bool hasPreExistingLaunchIntent = preSyncPendingOp != null &&
          (preSyncPendingOp.status == 'launching' ||
              preSyncPendingOp.status == 'in_flight');

      if (_hasServerC4D1ProgressMetadata(status)) {
        await vault.syncOnboardingStateFromServerStatus(
          status,
          expectedPatientId: patientId,
        );
        if (!mounted ||
            _requestEpoch != epoch ||
            auth.confirmedAttributionPatientId != patientId ||
            vault.sessionEpoch != initialVaultEpoch) {
          return;
        }
      }

      // 1. Server reports completed Primary Consilium
      if (status.isPrimaryConsiliumCompleted) {
        if (!vault.isConsiliumCompleted ||
            vault.consiliumCycleId != activeCycleId) {
          try {
            final reports =
                await apiClient.getClientReports(cycleId: activeCycleId);
            if (!mounted ||
                _requestEpoch != epoch ||
                auth.confirmedAttributionPatientId != patientId ||
                vault.sessionEpoch != initialVaultEpoch) {
              return;
            }
            if (!_validateClientReportsForCompletion(reports)) {
              setState(() {
                _state = ConsiliumScreenState.error;
                _statusExplanation =
                    "Server reported completion, but client-facing reports are incomplete.";
              });
              return;
            }
            final bool saved = await vault.recordClientReports(
              cycleId: activeCycleId,
              reports: reports,
              expectedPatientId: patientId,
              confirmDashboardOpen: false,
            );
            if (!mounted ||
                _requestEpoch != epoch ||
                auth.confirmedAttributionPatientId != patientId ||
                vault.sessionEpoch != initialVaultEpoch) {
              return;
            }
            if (!saved) {
              setState(() {
                _state = ConsiliumScreenState.error;
                _statusExplanation =
                    "Failed to securely persist recovered consilium reports locally.";
              });
              return;
            }
          } catch (_) {
            if (!vault.isConsiliumCompleted) {
              if (mounted &&
                  _requestEpoch == epoch &&
                  auth.confirmedAttributionPatientId == patientId) {
                setState(() {
                  _state = ConsiliumScreenState.error;
                  _statusExplanation =
                      "Could not retrieve completed consilium reports from server.";
                });
              }
              return;
            }
          }
        }

        if (mounted &&
            _requestEpoch == epoch &&
            auth.confirmedAttributionPatientId == patientId) {
          _stableIdempotencyKey = null;
          setState(() {
            _state = ConsiliumScreenState.alreadyCompleted;
            _isReconnecting = false;
            _statusExplanation =
                "Primary Consilium has already concluded for this cycle.";
          });
          _triggerConsensusReachedHapticOnce(activeCycleId);
        }
        return;
      }

      if (!status.hasPreparatoryAnamnesis) {
        setState(() {
          _state = ConsiliumScreenState.contextMissing;
          _statusExplanation =
              "Required preparatory anamnesis (M1) is missing on the server. "
              "Please complete and synchronize the anamnesis questionnaire before running Primary Consilium.";
        });
        return;
      }

      // 2. Server reports in-flight execution: attach to active execution without sending a second POST!
      if (status.isPrimaryConsiliumInFlight ||
          status.primaryConsiliumStatus == 'running') {
        _stableIdempotencyKey =
            status.primaryConsiliumInFlightIdempotencyKey ??
                'run_primary_$activeCycleId';
        setState(() {
          _state = ConsiliumScreenState.executing;
          _isReconnecting = false;
          _statusExplanation = _buildLiveExecutionExplanation(status);
        });
        _startRadarPulse();
        _startInsightTimer();
        _scheduleNextStatusPoll();
        return;
      }

      // 3. Server reports durable failure or interruption from C4-D.1
      if (status.isPrimaryConsiliumFailedOrInterrupted) {
        final String stageLabel =
            status.primaryConsiliumFailedStage ?? status.primaryConsiliumStage;
        final String codeLabel =
            status.primaryConsiliumErrorCode ?? status.primaryConsiliumStatus;
        setState(() {
          _state = ConsiliumScreenState.error;
          _isReconnecting = false;
          _statusExplanation =
              "Consilium execution halted at stage $stageLabel ($codeLabel). Tap RETRY CONSILIUM to safely resume.";
        });
        return;
      }

      // 4. Neo prepared (prepared != completed): if launched via C4-D.3 flow, activate idempotently
      if (status.isNeoReassessment &&
          (status.reassessmentStatus == 'prepared' ||
              status.primaryConsiliumStatus == 'prepared')) {
        if (hasPreExistingLaunchIntent ||
            preSyncPendingOp?.status == 'prepared' ||
            (widget.managedByRootGate &&
                vault.isConsiliumAwaitingDashboardOpenForCycle(activeCycleId))) {
          await _runConsilium();
          return;
        }
        setState(() {
          _state = ConsiliumScreenState.readyToRun;
          _statusExplanation =
              "Neo Consilium prepared. Ready to activate new clinical strategy.";
        });
        return;
      }

      // 4B. C4-E.4 Clinical Readiness check before launching a new Consilium attempt
      if (status.isConsiliumReady == false ||
          status.hasPreparatoryVitals == false ||
          status.consiliumMissingRequirements.isNotEmpty ||
          status.isLabOcrInFlight) {
        final List<String> missing = status.consiliumMissingRequirements.isNotEmpty
            ? status.consiliumMissingRequirements
            : <String>[
                if (!status.hasPreparatoryAnamnesis) 'missing_anamnesis',
                if (status.hasPreparatoryVitals == false) 'missing_vitals',
                if (status.isLabOcrInFlight) 'labs_processing',
                if (!status.hasPreparatoryLabs) 'missing_verified_labs',
              ];
        setState(() {
          _lastMissingRequirements = missing;
          _state = ConsiliumScreenState.contextMissing;
          _statusExplanation = _buildMissingReadinessExplanation(missing);
        });
        return;
      }

      // 5. Idle on server + confirmed LAUNCH CONSILIUM intent from Data & Consilium -> dispatch single POST /run-primary
      if (hasPreExistingLaunchIntent) {
        await _runConsilium();
        return;
      }

      // Ready to execute on explicit button tap
      setState(() {
        _state = ConsiliumScreenState.readyToRun;
        _statusExplanation =
            "Medical cycle context verified. Ready to activate neural synthesis.";
      });
    } on AegisNetworkException catch (e) {
      if (mounted &&
          _requestEpoch == epoch &&
          auth.confirmedAttributionPatientId == patientId) {
        if (isPrimaryConsiliumConfirmed(vault: vault, auth: auth)) {
          setState(() {
            _state = ConsiliumScreenState.alreadyCompleted;
            _statusExplanation =
                "Primary Consilium has already concluded for this cycle.";
          });
          _triggerConsensusReachedHapticOnce(vault.consiliumCycleId);
          return;
        }
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation = "Network connection failed: ${e.message}";
        });
      }
    } on AegisTimeoutException catch (_) {
      if (mounted &&
          _requestEpoch == epoch &&
          auth.confirmedAttributionPatientId == patientId) {
        if (isPrimaryConsiliumConfirmed(vault: vault, auth: auth)) {
          setState(() {
            _state = ConsiliumScreenState.alreadyCompleted;
            _statusExplanation =
                "Primary Consilium has already concluded for this cycle.";
          });
          _triggerConsensusReachedHapticOnce(vault.consiliumCycleId);
          return;
        }
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation = "Request timed out while checking cycle status.";
        });
      }
    } on AegisApiException catch (e) {
      if (mounted &&
          _requestEpoch == epoch &&
          auth.confirmedAttributionPatientId == patientId) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation = e.message;
        });
      }
    } catch (e) {
      if (mounted &&
          _requestEpoch == epoch &&
          auth.confirmedAttributionPatientId == patientId) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation = "Error: $e";
        });
      }
    }
  }

  String _buildLiveExecutionExplanation(ClientCascadeStatusResponse status) {
    final stage = status.primaryConsiliumStage;
    if (_highWaterStage == ConsiliumVisualProgressStage.finalizing ||
        stage == 'finalizing' ||
        stage == 'completed' ||
        status.isNeoPreparedAwaitingActivation) {
      return "Finalizing clinical consensus and verifying report integrity...";
    }
    if (_highWaterStage == ConsiliumVisualProgressStage.chief ||
        stage == 'chief_synthesis') {
      return "Chief Physician synthesizing integral clinical strategy...";
    }
    if (_highWaterStage == ConsiliumVisualProgressStage.deputy ||
        stage == 'deputy_review') {
      return "Deputy Chief Physician auditing cross-system correlations...";
    }
    final specsCount = _resolvedCompletedSpecialists().isNotEmpty
        ? _resolvedCompletedSpecialists().length
        : status.primaryConsiliumCompletedSpecialists.length;
    if (stage == 'specialists_parallel' || specsCount > 0) {
      return "Synthesizing organ system profiles ($specsCount/8 specialists completed)...";
    }
    return "Primary Consilium executing: synthesizing pathophysiological profile...";
  }

  /// Read-only 2-second poll of `GET /api/v1/client/cascade/status` during active execution.
  /// Never dispatches `POST /run-primary`.
  Future<void> _pollServerStatusOnce() async {
    if (!mounted ||
        _state != ConsiliumScreenState.executing ||
        _inFlightPollEpoch == _requestEpoch) {
      return;
    }

    final auth = _resolveAuthManager();
    final vault = _resolveVaultService();
    final patientId = auth?.confirmedAttributionPatientId;
    if (auth == null || !auth.isAuthenticated || patientId == null) {
      _stopPolling();
      return;
    }

    final int capturedEpoch = _requestEpoch;
    final int capturedAttemptSequence = _attemptSequence;
    final int initialVaultEpoch = vault.sessionEpoch;
    final apiClient = _resolveApiClient();

    bool isFenceIntact() =>
        mounted &&
        _state == ConsiliumScreenState.executing &&
        _requestEpoch == capturedEpoch &&
        _attemptSequence == capturedAttemptSequence &&
        auth.confirmedAttributionPatientId == patientId &&
        vault.sessionEpoch == initialVaultEpoch;

    _inFlightPollEpoch = capturedEpoch;
    try {
      final status = await apiClient.getCascadeStatus();
      if (!isFenceIntact()) return;

      final statusPatient = status.patientId.trim();
      if (statusPatient.isNotEmpty && statusPatient != patientId) {
        _stopPolling();
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.error;
          _isReconnecting = false;
          _statusExplanation =
              "Patient session mismatch while polling consilium status.";
        });
        return;
      }

      final String? activeCycleId = status.activeCycleId?.trim();
      if (_activeConsiliumCycleId != null &&
          activeCycleId != null &&
          activeCycleId.isNotEmpty &&
          activeCycleId != _activeConsiliumCycleId) {
        _stopPolling();
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.error;
          _isReconnecting = false;
          _statusExplanation =
              "Active medical cycle changed during consilium execution.";
        });
        return;
      }

      final bool accepted = _applyServerCascadeStatus(
        status,
        patientId: patientId,
        cycleId: activeCycleId ?? _activeConsiliumCycleId,
      );

      if (!accepted) {
        // Stale out-of-order polling update within the same attempt (e.g. DEPUTY after CHIEF):
        // ignore visual regression and schedule next poll.
        if (isFenceIntact()) {
          if (_isReconnecting) {
            setState(() {
              _isReconnecting = false;
            });
          }
          _scheduleNextStatusPoll();
        }
        return;
      }

      if (_hasServerC4D1ProgressMetadata(status) ||
          status.isPrimaryConsiliumCompleted) {
        await vault.syncOnboardingStateFromServerStatus(
          status,
          expectedPatientId: patientId,
        );
        if (!isFenceIntact()) return;
      }

      // Check for durable failure or interruption on server
      if (status.isPrimaryConsiliumFailedOrInterrupted) {
        _stopPolling();
        _stopInsightTimer();
        _stopRadarPulse();
        final String stageLabel =
            status.primaryConsiliumFailedStage ?? status.primaryConsiliumStage;
        final String codeLabel =
            status.primaryConsiliumErrorCode ?? status.primaryConsiliumStatus;
        setState(() {
          _state = ConsiliumScreenState.error;
          _isReconnecting = false;
          _statusExplanation =
              "Consilium execution halted at stage $stageLabel ($codeLabel). Tap RETRY CONSILIUM to safely resume.";
        });
        return;
      }

      // If attached to background server run (no local POST awaiting completion) and server completed:
      if (status.isPrimaryConsiliumCompleted && !_isRunPrimaryPostInFlight) {
        final String targetCycle =
            activeCycleId ?? _activeConsiliumCycleId ?? '';
        if (targetCycle.isNotEmpty) {
          final reports =
              await apiClient.getClientReports(cycleId: targetCycle);
          if (!isFenceIntact()) return;
          if (!_validateClientReportsForCompletion(reports)) {
            _stopPolling();
            _stopInsightTimer();
            _stopRadarPulse();
            setState(() {
              _state = ConsiliumScreenState.error;
              _isReconnecting = false;
              _statusExplanation =
                  "Server completed consilium, but client reports failed validation.";
            });
            return;
          }
          final bool saved = await vault.recordClientReports(
            cycleId: targetCycle,
            reports: reports,
            expectedPatientId: patientId,
            confirmDashboardOpen: false,
          );
          if (!isFenceIntact()) return;
          if (!saved) {
            _stopPolling();
            _stopInsightTimer();
            _stopRadarPulse();
            setState(() {
              _state = ConsiliumScreenState.error;
              _isReconnecting = false;
              _statusExplanation =
                  "Failed to securely persist completed consilium reports locally.";
            });
            return;
          }
          if (status.isNeoReassessment || vault.isNeoReassessment) {
            vault.setNeedsNeoWelcome(true);
          }
          _stableIdempotencyKey = null;
          _navigateToAtlas();
          return;
        }
      }

      // If attached to background Neo run and server reached `prepared` while no local POST is in flight:
      if (!_isRunPrimaryPostInFlight &&
          status.isNeoReassessment &&
          (status.reassessmentStatus == 'prepared' ||
              status.primaryConsiliumStatus == 'prepared')) {
        final String targetCycle =
            activeCycleId ?? _activeConsiliumCycleId ?? '';
        if (targetCycle.isNotEmpty) {
          final activation = await apiClient.activateNeoConsilium(
            cycleId: targetCycle,
            idempotencyKey: 'neo_act_$targetCycle',
          );
          if (!isFenceIntact()) return;
          final actCycle = activation.cycleId.trim();
          if (!activation.success ||
              (actCycle.isNotEmpty && actCycle != targetCycle)) {
            _stopPolling();
            _stopInsightTimer();
            _stopRadarPulse();
            setState(() {
              _state = ConsiliumScreenState.error;
              _isReconnecting = false;
              _statusExplanation =
                  "Neo consilium activation was not confirmed by the server.";
            });
            return;
          }
          final reports =
              await apiClient.getClientReports(cycleId: targetCycle);
          if (!isFenceIntact()) return;
          if (!_validateClientReportsForCompletion(reports)) {
            _stopPolling();
            _stopInsightTimer();
            _stopRadarPulse();
            setState(() {
              _state = ConsiliumScreenState.error;
              _isReconnecting = false;
              _statusExplanation =
                  "Activated Neo consilium returned incomplete client reports.";
            });
            return;
          }
          final bool saved = await vault.recordClientReports(
            cycleId: targetCycle,
            reports: reports,
            expectedPatientId: patientId,
            confirmDashboardOpen: false,
          );
          if (!isFenceIntact() || !saved) return;
          vault.setNeedsNeoWelcome(true);
          _stableIdempotencyKey = null;
          _navigateToAtlas();
          return;
        }
      }

      // Still running on server: update radar & tracker UI and schedule next poll
      if (isFenceIntact()) {
        setState(() {
          _isReconnecting = false;
          _statusExplanation = _buildLiveExecutionExplanation(status);
        });
        _scheduleNextStatusPoll();
      }
    } on AegisNetworkException catch (_) {
      if (isFenceIntact()) {
        setState(() {
          _isReconnecting = true;
          _statusExplanation =
              "Connection interrupted — reconnecting to server consilium status...";
        });
        _scheduleNextStatusPoll();
      }
    } on AegisTimeoutException catch (_) {
      if (isFenceIntact()) {
        setState(() {
          _isReconnecting = true;
          _statusExplanation =
              "Status check timed out — reconnecting to server consilium...";
        });
        _scheduleNextStatusPoll();
      }
    } catch (_) {
      if (isFenceIntact()) {
        _scheduleNextStatusPoll();
      }
    } finally {
      if (_inFlightPollEpoch == capturedEpoch) {
        _inFlightPollEpoch = null;
      }
    }
  }

  Future<bool> _tryRecoverConsiliumAfterTransientError({
    required AegisApiClient apiClient,
    required VaultService vault,
    required AuthSessionManager auth,
    required int epoch,
    required int initialVaultEpoch,
    required String patientId,
    required String requestCycleId,
    required bool isNeoAttempt,
  }) async {
    bool isFenceIntact() =>
        mounted &&
        _requestEpoch == epoch &&
        auth.confirmedAttributionPatientId == patientId &&
        vault.sessionEpoch == initialVaultEpoch;

    if (!isFenceIntact()) return false;

    final recoveryStatus = await apiClient.getCascadeStatus();
    if (!isFenceIntact()) return false;

    final statusPatient = recoveryStatus.patientId.trim();
    if (statusPatient.isNotEmpty && statusPatient != patientId) {
      return false;
    }
    if (!recoveryStatus.hasActiveCycle ||
        recoveryStatus.activeCycleId?.trim() != requestCycleId) {
      return false;
    }

    _applyServerCascadeStatus(
      recoveryStatus,
      patientId: patientId,
      cycleId: requestCycleId,
    );

    // C4-D.1 / C4-D.3 background execution continuity:
    // If the HTTP connection dropped while the backend background task is STILL in-flight,
    // stay in executing state and continue read-only polling instead of showing a false error!
    if (recoveryStatus.isPrimaryConsiliumInFlight ||
        recoveryStatus.primaryConsiliumStatus == 'running') {
      await vault.syncOnboardingStateFromServerStatus(
        recoveryStatus,
        expectedPatientId: patientId,
      );
      if (!isFenceIntact()) return false;
      setState(() {
        _state = ConsiliumScreenState.executing;
        _isReconnecting = false;
        _statusExplanation = _buildLiveExecutionExplanation(recoveryStatus);
      });
      _startRadarPulse();
      _startInsightTimer();
      _scheduleNextStatusPoll();
      return true;
    }

    if (recoveryStatus.isPrimaryConsiliumCompleted) {
      final reports = await apiClient.getClientReports(cycleId: requestCycleId);
      if (!isFenceIntact()) return false;
      if (!_validateClientReportsForCompletion(reports)) return false;
      final bool saved = await vault.recordClientReports(
        cycleId: requestCycleId,
        reports: reports,
        expectedPatientId: patientId,
        confirmDashboardOpen: false,
      );
      if (!isFenceIntact() || !saved) return false;
      if (isNeoAttempt || recoveryStatus.isNeoReassessment) {
        vault.setNeedsNeoWelcome(true);
      }
      _stableIdempotencyKey = null;
      _navigateToAtlas();
      return true;
    }

    if (recoveryStatus.isNeoReassessment &&
        (recoveryStatus.reassessmentStatus == 'prepared' ||
            recoveryStatus.primaryConsiliumStatus == 'prepared')) {
      final activation = await apiClient.activateNeoConsilium(
        cycleId: requestCycleId,
        idempotencyKey: 'neo_act_$requestCycleId',
      );
      if (!isFenceIntact()) return false;
      final actCycle = activation.cycleId.trim();
      if (!activation.success ||
          (actCycle.isNotEmpty && actCycle != requestCycleId)) {
        return false;
      }
      final reports = await apiClient.getClientReports(cycleId: requestCycleId);
      if (!isFenceIntact()) return false;
      if (!_validateClientReportsForCompletion(reports)) return false;
      final bool saved = await vault.recordClientReports(
        cycleId: requestCycleId,
        reports: reports,
        expectedPatientId: patientId,
        confirmDashboardOpen: false,
      );
      if (!isFenceIntact() || !saved) return false;
      vault.setNeedsNeoWelcome(true);
      _stableIdempotencyKey = null;
      _navigateToAtlas();
      return true;
    }

    return false;
  }

  /// Explicitly runs Primary Consilium (or attaches to in-flight execution).
  /// Strictly prevents double-tapping and uses stable cycle-bound idempotency keys.
  Future<void> _runConsilium() async {
    if (_state == ConsiliumScreenState.executing || _isRunPrimaryPostInFlight) {
      return;
    }

    final auth = _resolveAuthManager();
    if (auth == null || !auth.isAuthenticated) {
      setState(() {
        _state = ConsiliumScreenState.error;
        _statusExplanation =
            "Session expired or unauthenticated. Please re-pair device.";
      });
      return;
    }

    final patientId = auth.confirmedAttributionPatientId;
    if (patientId == null) {
      setState(() {
        _state = ConsiliumScreenState.error;
        _statusExplanation = "Patient attribution required.";
      });
      return;
    }

    final int epoch = ++_requestEpoch;
    _resetMonotonicProgressForNewAttempt(incrementAttemptSequence: true);
    final int capturedAttemptSequence = _attemptSequence;
    setState(() {
      _state = ConsiliumScreenState.executing;
      _isReconnecting = false;
      _statusExplanation = "Verifying server readiness...";
    });
    _startRadarPulse();
    _startInsightTimer();

    final apiClient = _resolveApiClient();
    final vault = _resolveVaultService();
    final int initialVaultEpoch = vault.sessionEpoch;
    String? requestCycleId;
    bool isNeoAttempt = vault.isNeoReassessment;

    bool isFenceIntact() =>
        mounted &&
        _requestEpoch == epoch &&
        _attemptSequence == capturedAttemptSequence &&
        auth.confirmedAttributionPatientId == patientId &&
        vault.sessionEpoch == initialVaultEpoch;

    try {
      final syncQueue = _tryReadSyncQueue();
      if (syncQueue != null &&
          syncQueue.activePatientPendingItems.isNotEmpty) {
        try {
          await syncQueue.flush(ignoreBackoff: true);
        } catch (_) {}
        if (!isFenceIntact()) {
          return;
        }
      }

      // 1. Verify server status before executing or retrying
      final status = await apiClient.getCascadeStatus();

      if (!isFenceIntact()) {
        return;
      }

      final statusPatient = status.patientId.trim();
      if (statusPatient.isNotEmpty && statusPatient != patientId) {
        _stopPolling();
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Patient session mismatch while verifying consilium status.";
        });
        return;
      }

      final String? activeCycleId = status.activeCycleId?.trim();
      if (!status.hasActiveCycle ||
          activeCycleId == null ||
          activeCycleId.isEmpty) {
        _stopPolling();
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.contextMissing;
          _statusExplanation = "No active clinical cycle found for patient.";
        });
        return;
      }

      _applyServerCascadeStatus(
        status,
        patientId: patientId,
        cycleId: activeCycleId,
      );

      if (vault.isNeoReassessment &&
          vault.neoPreviousCycleId != null &&
          vault.neoPreviousCycleId!.isNotEmpty &&
          activeCycleId == vault.neoPreviousCycleId) {
        _stopPolling();
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Stale previous cycle status detected during Neo reassessment.";
        });
        return;
      }

      if (!status.hasPreparatoryAnamnesis) {
        _stopPolling();
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.contextMissing;
          _statusExplanation =
              "Cannot run Primary Consilium: preparatory anamnesis (M1) is missing on the server. "
              "Please complete and synchronize anamnesis first.";
        });
        return;
      }

      final String cycleId = activeCycleId;
      requestCycleId = cycleId;
      _activeConsiliumCycleId = cycleId;
      isNeoAttempt = status.isNeoReassessment || vault.isNeoReassessment;

      if (_hasServerC4D1ProgressMetadata(status)) {
        await vault.syncOnboardingStateFromServerStatus(
          status,
          expectedPatientId: patientId,
        );
        if (!isFenceIntact()) return;
      }

      // If already completed on server, recover via GET without POST
      if (status.isPrimaryConsiliumCompleted) {
        final reports = await apiClient.getClientReports(cycleId: cycleId);

        if (!isFenceIntact()) {
          return;
        }

        if (!_validateClientReportsForCompletion(reports)) {
          _stopPolling();
          _stopInsightTimer();
          _stopRadarPulse();
          setState(() {
            _state = ConsiliumScreenState.error;
            _statusExplanation =
                "Recovered consilium reports failed validation.";
          });
          return;
        }

        final bool saved = await vault.recordClientReports(
          cycleId: cycleId,
          reports: reports,
          expectedPatientId: patientId,
          confirmDashboardOpen: false,
        );

        if (!isFenceIntact()) {
          return;
        }

        if (!saved) {
          _stopPolling();
          _stopInsightTimer();
          _stopRadarPulse();
          setState(() {
            _state = ConsiliumScreenState.error;
            _statusExplanation =
                "Failed to securely persist recovered consilium reports locally.";
          });
          return;
        }

        _stableIdempotencyKey = null;
        _navigateToAtlas();
        return;
      }

      // If already in-flight on server, attach to live polling without firing a duplicate POST!
      if (status.isPrimaryConsiliumInFlight ||
          status.primaryConsiliumStatus == 'running') {
        _stableIdempotencyKey =
            status.primaryConsiliumInFlightIdempotencyKey ??
                'run_primary_$cycleId';
        setState(() {
          _state = ConsiliumScreenState.executing;
          _statusExplanation = _buildLiveExecutionExplanation(status);
        });
        _scheduleNextStatusPoll();
        return;
      }

      // Branch A: If Neo is already prepared, activate directly without repeating 10 models
      if (status.isNeoReassessment &&
          (status.reassessmentStatus == 'prepared' ||
              status.primaryConsiliumStatus == 'prepared')) {
        setState(() {
          _statusExplanation =
              "Activating prepared Neo Consilium and publishing new clinical strategy...";
        });
        final activation = await apiClient.activateNeoConsilium(
          cycleId: cycleId,
          idempotencyKey: 'neo_act_$cycleId',
        );

        if (!isFenceIntact()) {
          return;
        }

        final actCycle = activation.cycleId.trim();
        if (!activation.success ||
            (actCycle.isNotEmpty && actCycle != cycleId)) {
          _stopPolling();
          _stopInsightTimer();
          _stopRadarPulse();
          setState(() {
            _state = ConsiliumScreenState.error;
            _statusExplanation =
                "Neo consilium activation was not confirmed by the server.";
          });
          return;
        }

        final reports = await apiClient.getClientReports(cycleId: cycleId);
        if (!isFenceIntact()) {
          return;
        }

        if (!_validateClientReportsForCompletion(reports)) {
          _stopPolling();
          _stopInsightTimer();
          _stopRadarPulse();
          setState(() {
            _state = ConsiliumScreenState.error;
            _statusExplanation =
                "Activated Neo consilium returned incomplete client reports.";
          });
          return;
        }

        final bool saved = await vault.recordClientReports(
          cycleId: cycleId,
          reports: reports,
          expectedPatientId: patientId,
          confirmDashboardOpen: false,
        );
        if (!isFenceIntact()) {
          return;
        }

        if (!saved) {
          _stopPolling();
          _stopInsightTimer();
          _stopRadarPulse();
          setState(() {
            _state = ConsiliumScreenState.error;
            _statusExplanation =
                "Failed to securely persist consilium results to local storage.";
          });
          return;
        }
        vault.setNeedsNeoWelcome(true);
        _stableIdempotencyKey = null;
        _activeConsiliumCycleId = null;
        _navigateToAtlas();
        return;
      }

      // Branch B: Stable idempotency key for this medical cycle across retries
      if (status.isConsiliumReady == false ||
          status.hasPreparatoryVitals == false ||
          status.consiliumMissingRequirements.isNotEmpty ||
          status.isLabOcrInFlight) {
        _stopPolling();
        _stopInsightTimer();
        _stopRadarPulse();
        final List<String> missing = status.consiliumMissingRequirements.isNotEmpty
            ? status.consiliumMissingRequirements
            : <String>[
                if (!status.hasPreparatoryAnamnesis) 'missing_anamnesis',
                if (status.hasPreparatoryVitals == false) 'missing_vitals',
                if (status.isLabOcrInFlight) 'labs_processing',
                if (!status.hasPreparatoryLabs) 'missing_verified_labs',
              ];
        setState(() {
          _lastMissingRequirements = missing;
          _state = ConsiliumScreenState.contextMissing;
          _statusExplanation = _buildMissingReadinessExplanation(missing);
        });
        return;
      }

      if (_activeConsiliumCycleId != cycleId || _stableIdempotencyKey == null) {
        _activeConsiliumCycleId = cycleId;
        _stableIdempotencyKey = 'run_primary_$cycleId';
      }

      // If retrying after a failed or interrupted attempt, clear the previous failed stage snapshot
      // so the new attempt starts with clean visual progress until new server status polls arrive.
      if (status.isPrimaryConsiliumFailedOrInterrupted) {
        _resetMonotonicProgressForNewAttempt(incrementAttemptSequence: false);
        _cascadeStatus = null;
      }

      setState(() {
        _statusExplanation =
            "Primary Consilium executing: synthesizing pathophysiological profile...";
      });

      _isRunPrimaryPostInFlight = true;
      _scheduleNextStatusPoll();

      final response = await apiClient.runPrimaryConsilium(
        idempotencyKey: _stableIdempotencyKey,
      );
      _isRunPrimaryPostInFlight = false;
      _stopPolling();

      // Epoch & attribution fence check after network hop
      if (!isFenceIntact()) {
        return;
      }

      if (response.cycleId.trim() != cycleId) {
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Cycle mismatch in Primary Consilium response; activation aborted.";
        });
        return;
      }

      // If Neo mode, confirm server reached `prepared` before atomically activating
      final bool isNeoCycle =
          response.isNeoReassessment || status.isNeoReassessment;
      if (isNeoCycle) {
        final postRunStatus = await apiClient.getCascadeStatus();
        if (!isFenceIntact()) {
          return;
        }
        _cascadeStatus = postRunStatus;
        final postPatient = postRunStatus.patientId.trim();
        if ((postPatient.isNotEmpty && postPatient != patientId) ||
            !postRunStatus.hasActiveCycle ||
            postRunStatus.activeCycleId?.trim() != cycleId) {
          _stopInsightTimer();
          _stopRadarPulse();
          setState(() {
            _state = ConsiliumScreenState.error;
            _statusExplanation =
                "Unable to verify Neo reassessment status for activation.";
          });
          return;
        }

        final bool alreadyActivated =
            postRunStatus.isPrimaryConsiliumCompleted ||
            postRunStatus.reassessmentStatus == 'activated';
        final bool isPrepared = postRunStatus.isNeoReassessment &&
            (postRunStatus.reassessmentStatus == 'prepared' ||
                postRunStatus.primaryConsiliumStatus == 'prepared');

        if (!alreadyActivated && !isPrepared) {
          _stopInsightTimer();
          _stopRadarPulse();
          setState(() {
            _state = ConsiliumScreenState.error;
            _statusExplanation =
                "Neo consilium is not prepared for activation (status: ${postRunStatus.reassessmentStatus ?? 'unknown'}).";
          });
          return;
        }

        if (!alreadyActivated) {
          setState(() {
            _statusExplanation =
                "Activating reassessment and publishing new clinical strategy...";
          });
          final activation = await apiClient.activateNeoConsilium(
            cycleId: response.cycleId,
            idempotencyKey: 'neo_act_${response.cycleId}',
          );

          if (!isFenceIntact()) {
            return;
          }

          final actCycle = activation.cycleId.trim();
          if (!activation.success ||
              (actCycle.isNotEmpty && actCycle != cycleId)) {
            _stopInsightTimer();
            _stopRadarPulse();
            setState(() {
              _state = ConsiliumScreenState.error;
              _statusExplanation =
                  "Neo consilium activation was not confirmed by the server.";
            });
            return;
          }
        }
      }

      final allReports = <ClientModelReportResponse>[
        response.overallReport,
        ...response.systemReports.values,
      ];

      if (!_validateClientReportsForCompletion(allReports)) {
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Primary Consilium response returned incomplete client reports.";
        });
        return;
      }

      final bool saved = await vault.recordClientReports(
        cycleId: response.cycleId,
        reports: allReports,
        expectedPatientId: patientId,
        confirmDashboardOpen: false,
      );

      // Epoch & attribution fence check after vault persistence
      if (!isFenceIntact()) {
        return;
      }

      if (!saved) {
        _stopInsightTimer();
        _stopRadarPulse();
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Failed to securely persist consilium results to local storage.";
        });
        return;
      }

      if (isNeoCycle) {
        vault.setNeedsNeoWelcome(true);
      }

      _stableIdempotencyKey = null;
      _navigateToAtlas();
    } on AegisConflictException catch (e) {
      _isRunPrimaryPostInFlight = false;
      _stopPolling();
      _stopInsightTimer();
      _stopRadarPulse();
      if (!isFenceIntact()) {
        return;
      }

      final lowerMsg = e.message.toLowerCase();
      if (_isReadinessConflictMessage(e.message) &&
          !lowerMsg.contains('lease') &&
          !lowerMsg.contains('concurrency')) {
        final extracted = _extractMissingRequirementsFromMessage(e.message);
        setState(() {
          if (extracted.isNotEmpty) {
            _lastMissingRequirements = extracted;
          }
          _state = ConsiliumScreenState.contextMissing;
          _statusExplanation = "Preparatory context missing: ${e.message}";
        });
      } else if (lowerMsg.contains('lease') ||
          lowerMsg.contains('concurrency') ||
          lowerMsg.contains('in-flight') ||
          lowerMsg.contains('in_flight') ||
          lowerMsg.contains('concurrent')) {
        setState(() {
          _state = ConsiliumScreenState.temporarilyBusy;
          _statusExplanation =
              "Consilium is temporarily busy: another analysis process holds the execution lock. "
              "Please wait or retry shortly.";
        });
      } else {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation = e.message;
        });
      }
    } on AegisInsufficientScopeException catch (e) {
      _isRunPrimaryPostInFlight = false;
      _stopPolling();
      _stopInsightTimer();
      _stopRadarPulse();
      if (isFenceIntact()) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Access denied: session lacks required scope (${e.requiredScope ?? 'cascade:run'}).";
        });
      }
    } on AegisNetworkException catch (e) {
      _isRunPrimaryPostInFlight = false;
      _stopPolling();
      bool statusCheckAlsoOffline = false;
      try {
        if (requestCycleId != null) {
          final recovered = await _tryRecoverConsiliumAfterTransientError(
            apiClient: apiClient,
            vault: vault,
            auth: auth,
            epoch: epoch,
            initialVaultEpoch: initialVaultEpoch,
            patientId: patientId,
            requestCycleId: requestCycleId,
            isNeoAttempt: isNeoAttempt,
          );
          if (recovered) return;
        }
      } on AegisNetworkException catch (_) {
        statusCheckAlsoOffline = true;
      } on AegisTimeoutException catch (_) {
        statusCheckAlsoOffline = true;
      } catch (_) {}

      if (widget.managedByRootGate &&
          requestCycleId != null &&
          statusCheckAlsoOffline &&
          isFenceIntact()) {
        setState(() {
          _state = ConsiliumScreenState.executing;
          _isReconnecting = true;
          _statusExplanation =
              "Connection interrupted — reconnecting to server consilium status...";
        });
        _scheduleNextStatusPoll();
        return;
      }

      _stopInsightTimer();
      _stopRadarPulse();
      if (isFenceIntact()) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Network connection failed: ${e.message}. Vault data preserved.";
        });
      }
    } on AegisTimeoutException catch (_) {
      _isRunPrimaryPostInFlight = false;
      _stopPolling();
      bool statusCheckAlsoOffline = false;
      try {
        if (requestCycleId != null) {
          final recovered = await _tryRecoverConsiliumAfterTransientError(
            apiClient: apiClient,
            vault: vault,
            auth: auth,
            epoch: epoch,
            initialVaultEpoch: initialVaultEpoch,
            patientId: patientId,
            requestCycleId: requestCycleId,
            isNeoAttempt: isNeoAttempt,
          );
          if (recovered) return;
        }
      } on AegisNetworkException catch (_) {
        statusCheckAlsoOffline = true;
      } on AegisTimeoutException catch (_) {
        statusCheckAlsoOffline = true;
      } catch (_) {}

      if (widget.managedByRootGate &&
          requestCycleId != null &&
          statusCheckAlsoOffline &&
          isFenceIntact()) {
        setState(() {
          _state = ConsiliumScreenState.executing;
          _isReconnecting = true;
          _statusExplanation =
              "Status check timed out — reconnecting to server consilium...";
        });
        _scheduleNextStatusPoll();
        return;
      }

      _stopInsightTimer();
      _stopRadarPulse();
      if (isFenceIntact()) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation =
              "Consilium execution timed out. Existing data preserved.";
        });
      }
    } on AegisApiException catch (e) {
      _isRunPrimaryPostInFlight = false;
      _stopPolling();
      _stopInsightTimer();
      _stopRadarPulse();
      if (isFenceIntact()) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation = e.message;
        });
      }
    } catch (e) {
      _isRunPrimaryPostInFlight = false;
      _stopPolling();
      _stopInsightTimer();
      _stopRadarPulse();
      if (isFenceIntact()) {
        setState(() {
          _state = ConsiliumScreenState.error;
          _statusExplanation = "Unexpected error: $e";
        });
      }
    } finally {
      _isRunPrimaryPostInFlight = false;
    }
  }

  void _onShockwaveTick() {
    if (!mounted || !_isPlayingShockwave || _shockwaveTriggeredHandoff) {
      return;
    }
    // Hand off at ~300 ms of the 380 ms Core Shockwave so Anatomy Materialization
    // (300–950 ms) overlaps smoothly for the exact 1600 ms total sequence.
    if (_shockwaveController.value >= (300.0 / 380.0)) {
      _shockwaveTriggeredHandoff = true;
      unawaited(_completeDashboardHandoff(playCinematicReveal: true));
    }
  }

  Future<void> _completeDashboardHandoff({
    required bool playCinematicReveal,
  }) async {
    if (!mounted) {
      return;
    }
    final vault = _resolveVaultService();
    final auth = _resolveAuthManager();
    final String? resolvedCycleId = _pendingShockwaveCycleId ??
        (_activeConsiliumCycleId != null &&
                _activeConsiliumCycleId!.trim().isNotEmpty
            ? _activeConsiliumCycleId!.trim()
            : (_cascadeStatus?.activeCycleId?.trim().isNotEmpty == true
                ? _cascadeStatus!.activeCycleId!.trim()
                : (vault.consiliumCycleId?.trim().isNotEmpty == true
                    ? vault.consiliumCycleId!.trim()
                    : vault.anamnesisCycleId?.trim())));

    try {
      if (playCinematicReveal) {
        vault.armPendingCinematicDashboardReveal();
      }
      if (resolvedCycleId != null && resolvedCycleId.isNotEmpty) {
        final bool confirmed = await vault.confirmDashboardOpenForCycle(
          cycleId: resolvedCycleId,
          expectedPatientId: auth?.confirmedAttributionPatientId,
        );
        if (!mounted || !confirmed) {
          if (mounted && _isPlayingShockwave) {
            setState(() {
              _isPlayingShockwave = false;
              _shockwaveTriggeredHandoff = false;
            });
          }
          return;
        }
      }
      if (!mounted) {
        return;
      }
      if (!widget.managedByRootGate) {
        // Standalone route navigation (outside RootGate): pure FadeTransition
        // onto #080B10 matching Spec Section 4 (350 ms first reveal / 200 ms repeat).
        final Duration fadeDuration = _reduceMotion
            ? Duration.zero
            : Duration(milliseconds: playCinematicReveal ? 350 : 200);
        Navigator.pushReplacement(
          context,
          PageRouteBuilder<void>(
            transitionDuration: fadeDuration,
            reverseTransitionDuration: Duration.zero,
            pageBuilder: (context, animation, secondaryAnimation) => AtlasScreen(
              isFirstReveal: playCinematicReveal,
              revealStartOffsetMs: playCinematicReveal ? 300 : 0,
            ),
            transitionsBuilder:
                (context, animation, secondaryAnimation, child) =>
                    FadeTransition(
              opacity: animation,
              child: child,
            ),
          ),
        );
      }
    } finally {
      _isConfirmingDashboardOpen = false;
      _pendingShockwaveCycleId = null;
    }
  }

  Future<void> _onOpenDashboardPressed() async {
    if (!mounted || _isConfirmingDashboardOpen || _isPlayingShockwave) {
      return;
    }
    final vault = _resolveVaultService();
    final auth = _resolveAuthManager();

    // Section 1 Backend Sync Guard: NEVER open a fake Dashboard if Primary
    // Consilium is not genuinely confirmed in Vault for the active patient.
    if (!isPrimaryConsiliumConfirmed(vault: vault, auth: auth)) {
      setState(() {
        _state = ConsiliumScreenState.error;
        _statusExplanation =
            "Completed consilium results are not yet confirmed on this device. "
            "Please wait for synchronization or retry.";
      });
      return;
    }

    final String? resolvedCycleId =
        (_activeConsiliumCycleId != null &&
                _activeConsiliumCycleId!.trim().isNotEmpty)
            ? _activeConsiliumCycleId!.trim()
            : (_cascadeStatus?.activeCycleId?.trim().isNotEmpty == true
                ? _cascadeStatus!.activeCycleId!.trim()
                : (vault.consiliumCycleId?.trim().isNotEmpty == true
                    ? vault.consiliumCycleId!.trim()
                    : vault.anamnesisCycleId?.trim()));

    _isConfirmingDashboardOpen = true;
    _pendingShockwaveCycleId = resolvedCycleId;

    final bool playCinematicReveal =
        !vault.hasCompletedFirstDashboardReveal && !_reduceMotion;

    if (playCinematicReveal) {
      _stopPolling();
      _stopInsightTimer();
      _stopRadarPulse();
      setState(() {
        _isPlayingShockwave = true;
        _shockwaveTriggeredHandoff = false;
      });
      try {
        HapticFeedback.lightImpact();
      } catch (_) {}
      _shockwaveController.forward(from: 0.0);
      return;
    }

    await _completeDashboardHandoff(playCinematicReveal: false);
  }

  /// C4-G.4 Section 1: NEVER auto-navigates to AtlasScreen upon completion.
  /// Always holds on `CONSENSUS REACHED` so the user manually triggers
  /// `OPEN HEALTH DASHBOARD`.
  void _navigateToAtlas() {
    if (!mounted) {
      return;
    }
    _stopPolling();
    _stopInsightTimer();
    _stopRadarPulse();

    final vault = _resolveVaultService();
    final String? cycleId =
        (_activeConsiliumCycleId != null &&
                _activeConsiliumCycleId!.trim().isNotEmpty)
            ? _activeConsiliumCycleId!.trim()
            : (_cascadeStatus?.activeCycleId?.trim().isNotEmpty == true
                ? _cascadeStatus!.activeCycleId!.trim()
                : vault.consiliumCycleId?.trim());

    _highWaterStage = ConsiliumVisualProgressStage.consensusReached;
    if (_state != ConsiliumScreenState.alreadyCompleted) {
      setState(() {
        _state = ConsiliumScreenState.alreadyCompleted;
        _isReconnecting = false;
        _statusExplanation =
            "Primary Consilium has already concluded for this cycle.";
      });
    }
    _triggerConsensusReachedHapticOnce(cycleId);
  }

  Set<String> _resolvedCompletedSpecialists() {
    if (_state == ConsiliumScreenState.alreadyCompleted) {
      return canonicalSystemKeys.toSet();
    }
    if (_highWaterCompletedSpecialists.isNotEmpty) {
      return Set<String>.unmodifiable(_highWaterCompletedSpecialists);
    }
    final statusSpecs = _cascadeStatus?.primaryConsiliumCompletedSpecialists;
    if (statusSpecs != null && statusSpecs.isNotEmpty) {
      return statusSpecs.map((s) => s.trim()).where((s) => s.isNotEmpty).toSet();
    }
    if (_cascadeStatus == null && _attemptSequence == 0) {
      final vault = _resolveVaultService();
      final pendingOp = vault.pendingConsiliumOperation;
      if (pendingOp != null && pendingOp.completedSpecialists.isNotEmpty) {
        return pendingOp.completedSpecialists.toSet();
      }
    }
    return const <String>{};
  }

  bool _isDeputyCompleted() {
    if (_state == ConsiliumScreenState.alreadyCompleted) return true;
    if (_highWaterDeputyCompleted) return true;
    if (_highWaterStage.index >= ConsiliumVisualProgressStage.chief.index) {
      return true;
    }
    if (_cascadeStatus?.primaryConsiliumDeputyCompleted == true) return true;
    final stage = _cascadeStatus?.primaryConsiliumStage;
    return stage == 'chief_synthesis' ||
        stage == 'finalizing' ||
        stage == 'prepared' ||
        stage == 'completed';
  }

  bool _isDeputyActive() {
    if (_state == ConsiliumScreenState.alreadyCompleted) return false;
    if (_isDeputyCompleted()) return false;
    return _highWaterStage == ConsiliumVisualProgressStage.deputy ||
        _cascadeStatus?.primaryConsiliumStage == 'deputy_review';
  }

  bool _isChiefCompleted() {
    // Chief stage is only shown as fully done in CONSENSUS REACHED (after report verification & save)
    return _state == ConsiliumScreenState.alreadyCompleted;
  }

  bool _isChiefActive() {
    if (_state == ConsiliumScreenState.alreadyCompleted) return false;
    if (_highWaterStage == ConsiliumVisualProgressStage.chief ||
        _highWaterStage == ConsiliumVisualProgressStage.finalizing ||
        _highWaterChiefCompleted) {
      return true;
    }
    final stage = _cascadeStatus?.primaryConsiliumStage;
    final status = _cascadeStatus?.primaryConsiliumStatus;
    return stage == 'chief_synthesis' ||
        stage == 'finalizing' ||
        stage == 'prepared' ||
        stage == 'completed' ||
        status == 'prepared' ||
        status == 'completed' ||
        _cascadeStatus?.primaryConsiliumChiefCompleted == true;
  }

  ConsiliumPipelineStageStatus _stage01SpecialistsStatus() {
    if (_state == ConsiliumScreenState.alreadyCompleted) {
      return ConsiliumPipelineStageStatus.done;
    }
    final failedStage = _cascadeStatus?.primaryConsiliumFailedStage;
    if (_state == ConsiliumScreenState.error &&
        failedStage == 'specialists_parallel') {
      return ConsiliumPipelineStageStatus.failed;
    }
    final completedSpecs = _resolvedCompletedSpecialists();
    if (_isDeputyCompleted() ||
        _isDeputyActive() ||
        _isChiefActive() ||
        completedSpecs.length >= 8) {
      return ConsiliumPipelineStageStatus.done;
    }
    if (_state == ConsiliumScreenState.executing ||
        _cascadeStatus?.isPrimaryConsiliumInFlight == true) {
      return ConsiliumPipelineStageStatus.active;
    }
    return ConsiliumPipelineStageStatus.queued;
  }

  ConsiliumPipelineStageStatus _stage02DeputyStatus() {
    if (_state == ConsiliumScreenState.alreadyCompleted) {
      return ConsiliumPipelineStageStatus.done;
    }
    final failedStage = _cascadeStatus?.primaryConsiliumFailedStage;
    if (_state == ConsiliumScreenState.error &&
        failedStage == 'deputy_review') {
      return ConsiliumPipelineStageStatus.failed;
    }
    if (_isDeputyCompleted() || _isChiefActive()) {
      return ConsiliumPipelineStageStatus.done;
    }
    if (_isDeputyActive()) {
      return ConsiliumPipelineStageStatus.active;
    }
    return ConsiliumPipelineStageStatus.queued;
  }

  ConsiliumPipelineStageStatus _stage03ChiefStatus() {
    if (_state == ConsiliumScreenState.alreadyCompleted) {
      return ConsiliumPipelineStageStatus.done;
    }
    final failedStage = _cascadeStatus?.primaryConsiliumFailedStage;
    if (_state == ConsiliumScreenState.error &&
        (failedStage == 'chief_synthesis' || failedStage == 'finalizing')) {
      return ConsiliumPipelineStageStatus.failed;
    }
    if (_isChiefActive()) {
      return ConsiliumPipelineStageStatus.active;
    }
    return ConsiliumPipelineStageStatus.queued;
  }

  String _stageStatusLabel(ConsiliumPipelineStageStatus status) {
    switch (status) {
      case ConsiliumPipelineStageStatus.queued:
        return 'queued';
      case ConsiliumPipelineStageStatus.active:
        return 'active';
      case ConsiliumPipelineStageStatus.done:
        return 'done';
      case ConsiliumPipelineStageStatus.failed:
        return 'failed';
    }
  }

  @override
  Widget build(BuildContext context) {
    final bool isConsensusReached =
        _state == ConsiliumScreenState.alreadyCompleted;
    final Set<String> completedSpecialists = _resolvedCompletedSpecialists();
    final bool deputyDone = _isDeputyCompleted();
    final bool deputyActive = _isDeputyActive();
    final bool chiefDone = _isChiefCompleted();
    final bool chiefActive = _isChiefActive();

    final Animation<double> radarScaleAnimation = Tween<double>(
      begin: 0.85,
      end: 1.0,
    ).animate(
      CurvedAnimation(
        parent: _entranceController,
        curve: const Interval(0.0, 0.75, curve: Curves.easeOutCubic),
      ),
    );
    final Animation<double> trackerOpacityAnimation = CurvedAnimation(
      parent: _entranceController,
      curve: const Interval(0.22, 0.85, curve: Curves.easeOut),
    );
    final Animation<double> insightOpacityAnimation = CurvedAnimation(
      parent: _entranceController,
      curve: const Interval(0.38, 1.0, curve: Curves.easeOut),
    );

    return AbsorbPointer(
      absorbing: _isPlayingShockwave,
      child: Scaffold(
        backgroundColor: _bgPrimary,
        body: SafeArea(
          child: AnimatedBuilder(
            animation: _shockwaveController,
            builder: (context, _) {
              final double swT =
                  _isPlayingShockwave ? _shockwaveController.value : 0.0;
              // Dissolve header, tracker, insight, bottom action bar smoothly (110..380 ms)
              final double chromeDissolveOpacity = _isPlayingShockwave
                  ? (1.0 -
                          Curves.easeInCubic.transform(
                            ((swT - 0.25) / 0.75).clamp(0.0, 1.0),
                          ))
                      .clamp(0.0, 1.0)
                  : 1.0;

              return Column(
                children: [
                  Expanded(
                    child: SingleChildScrollView(
                      padding: const EdgeInsets.symmetric(
                        horizontal: 20.0,
                        vertical: 10.0,
                      ),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.center,
                        children: [
                          Opacity(
                            opacity: chromeDissolveOpacity,
                            child: Column(
                              children: [
                                // Top Header: AEGIS // CONSILIUM ACTIVE or AEGIS // CONSENSUS REACHED
                                Row(
                                  mainAxisAlignment: MainAxisAlignment.center,
                                  children: [
                                    Container(
                                      width: 7,
                                      height: 7,
                                      decoration: BoxDecoration(
                                        color: isConsensusReached
                                            ? _cyanCore
                                            : _cyanPrimary,
                                        shape: BoxShape.circle,
                                        boxShadow: const [
                                          BoxShadow(
                                            color: _cyanPrimary,
                                            blurRadius: 6,
                                          ),
                                        ],
                                      ),
                                    ),
                                    const SizedBox(width: 8),
                                    Flexible(
                                      child: Text(
                                        isConsensusReached
                                            ? 'AEGIS // CONSENSUS REACHED'
                                            : 'AEGIS // CONSILIUM ACTIVE',
                                        key: const Key(
                                          'consilium_active_header',
                                        ),
                                        overflow: TextOverflow.ellipsis,
                                        style: const TextStyle(
                                          color: _cyanPrimary,
                                          fontSize: 11.5,
                                          fontWeight: FontWeight.w700,
                                          letterSpacing: 1.6,
                                        ),
                                      ),
                                    ),
                                  ],
                                ),
                                const SizedBox(height: 6),
                                Text(
                                  isConsensusReached
                                      ? 'Your health dashboard is ready'
                                      : (_statusExplanation ??
                                          'Preparing clinical synthesis pipeline...'),
                                  key: isConsensusReached
                                      ? const Key('consensus_ready_subtitle')
                                      : const Key(
                                          'consilium_status_explanation',
                                        ),
                                  textAlign: TextAlign.center,
                                  style: TextStyle(
                                    color: isConsensusReached
                                        ? Colors.white
                                        : Colors.white70,
                                    fontSize: isConsensusReached ? 17 : 13.5,
                                    fontWeight: isConsensusReached
                                        ? FontWeight.w700
                                        : FontWeight.w400,
                                  ),
                                ),
                                if (isConsensusReached) ...[
                                  const SizedBox(height: 4),
                                  Text(
                                    _statusExplanation ??
                                        'Primary Consilium has already concluded for this cycle.',
                                    key: const Key(
                                      'consilium_status_explanation',
                                    ),
                                    textAlign: TextAlign.center,
                                    style: const TextStyle(
                                      color: Colors.white54,
                                      fontSize: 12,
                                    ),
                                  ),
                                ],

                                if (_isReconnecting) ...[
                                  const SizedBox(height: 8),
                                  Container(
                                    key: const Key(
                                      'consilium_reconnecting_banner',
                                    ),
                                    padding: const EdgeInsets.symmetric(
                                      horizontal: 12,
                                      vertical: 7,
                                    ),
                                    decoration: BoxDecoration(
                                      color: _techBlockBg,
                                      borderRadius: BorderRadius.circular(8),
                                      border: Border.all(
                                        color: Colors.amber.shade700,
                                      ),
                                    ),
                                    child: Row(
                                      mainAxisSize: MainAxisSize.min,
                                      children: [
                                        Icon(
                                          Icons.wifi_find_outlined,
                                          color: Colors.amber.shade300,
                                          size: 15,
                                        ),
                                        const SizedBox(width: 6),
                                        Flexible(
                                          child: Text(
                                            'Reconnecting to server status...',
                                            overflow: TextOverflow.ellipsis,
                                            style: TextStyle(
                                              color: Colors.amber.shade200,
                                              fontSize: 11.5,
                                              fontWeight: FontWeight.w600,
                                            ),
                                          ),
                                        ),
                                      ],
                                    ),
                                  ),
                                ],
                              ],
                            ),
                          ),

                          const SizedBox(height: 12),

                          // Central 240x240 3-Ring Radar + Core Shockwave (0-380 ms)
                          ScaleTransition(
                            key: const Key('consilium_radar_scale_transition'),
                            scale: radarScaleAnimation,
                            child: _buildCentralRadar(
                              completedSpecialists: completedSpecialists,
                              deputyActive: deputyActive,
                              deputyDone: deputyDone,
                              chiefActive: chiefActive,
                              chiefDone: chiefDone,
                            ),
                          ),

                          const SizedBox(height: 12),

                          // PIPELINE TRACKER Card (staggered entrance, dissolves on shockwave)
                          Opacity(
                            opacity: chromeDissolveOpacity,
                            child: FadeTransition(
                              opacity: trackerOpacityAnimation,
                              child: _buildPipelineTrackerCard(
                                completedSpecialistsCount:
                                    completedSpecialists.length,
                              ),
                            ),
                          ),

                          const SizedBox(height: 10),

                          // INSIGHT CARD (staggered entrance, dissolves on shockwave)
                          Opacity(
                            opacity: chromeDissolveOpacity,
                            child: FadeTransition(
                              opacity: insightOpacityAnimation,
                              child: _buildInsightCard(),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                  Opacity(
                    opacity: chromeDissolveOpacity,
                    child: Container(
                      width: double.infinity,
                      padding: const EdgeInsets.fromLTRB(20.0, 8.0, 20.0, 10.0),
                      decoration: const BoxDecoration(
                        color: _bgPrimary,
                        border: Border(
                          top: BorderSide(color: _borderStandard, width: 0.8),
                        ),
                      ),
                      child: AnimatedSwitcher(
                        key: const Key('consilium_bottom_action_switcher'),
                        duration: _reduceMotion
                            ? Duration.zero
                            : const Duration(milliseconds: 300),
                        switchInCurve: Curves.easeOutCubic,
                        switchOutCurve: Curves.easeInCubic,
                        child: _buildActionControls(),
                      ),
                    ),
                  ),
                ],
              );
            },
          ),
        ),
      ),
    );
  }

  Widget _buildCentralRadar({
    required Set<String> completedSpecialists,
    required bool deputyActive,
    required bool deputyDone,
    required bool chiefActive,
    required bool chiefDone,
  }) {
    final bool specialistsActive = _state == ConsiliumScreenState.executing &&
        !deputyActive &&
        !deputyDone &&
        !chiefActive &&
        !chiefDone &&
        completedSpecialists.length < canonicalSystemKeys.length;

    return AnimatedBuilder(
      animation: Listenable.merge([
        _radarPulseController,
        _deputyOrbitController,
        _shockwaveController,
      ]),
      builder: (context, _) {
        final double pulse = _radarPulseController.value;
        final double orbitAngle = _deputyOrbitController.value * 2 * math.pi;
        final double swT =
            _isPlayingShockwave ? _shockwaveController.value : 0.0;

        // 0-120 ms (swT 0.0..0.316): central core compresses 1.0 -> 0.88
        final double coreCompressT = Curves.easeInCubic.transform(
          (swT / (120.0 / 380.0)).clamp(0.0, 1.0),
        );
        final double coreShockwaveScale =
            _isPlayingShockwave ? (1.0 - 0.12 * coreCompressT) : 1.0;

        // 100-380 ms: radar rings & nodes dissolve cleanly into #080B10
        final double radarFadeOpacity = _isPlayingShockwave
            ? (1.0 -
                    Curves.easeInCubic.transform(
                      ((swT - 0.26) / 0.74).clamp(0.0, 1.0),
                    ))
                .clamp(0.0, 1.0)
            : 1.0;

        // 90-380 ms: expanding thin cyan shockwave ring from exact radar center
        final double ringProgress = _isPlayingShockwave
            ? Curves.easeOutCubic.transform(
                ((swT - (90.0 / 380.0)) / (290.0 / 380.0)).clamp(0.0, 1.0),
              )
            : 0.0;

        final Size screenSize = MediaQuery.sizeOf(context);
        final double maxRingRadius = math.max(
          screenSize.width,
          screenSize.height,
        );

        return SizedBox(
          key: const Key('consilium_central_radar'),
          width: 240,
          height: 240,
          child: Stack(
            alignment: Alignment.center,
            clipBehavior: Clip.none,
            children: [
              // Radar rings, nodes & core (dissolve during shockwave)
              Opacity(
                opacity: radarFadeOpacity,
                child: SizedBox(
                  width: 240,
                  height: 240,
                  child: Stack(
                    alignment: Alignment.center,
                    children: [
                      // Outer Ring: 8 Organ Specialists orbit (220x220)
                      Container(
                        width: 220,
                        height: 220,
                        decoration: BoxDecoration(
                          shape: BoxShape.circle,
                          border: Border.all(
                            color: completedSpecialists.length >= 8
                                ? _cyanPrimary.withValues(alpha: 0.7)
                                : (specialistsActive
                                    ? Color.lerp(
                                        _borderStandard,
                                        _borderAccent,
                                        pulse,
                                      )!
                                    : _borderStandard),
                            width: 1.3,
                          ),
                          boxShadow: completedSpecialists.length >= 8
                              ? [
                                  BoxShadow(
                                    color: _cyanPrimary.withValues(alpha: 0.12),
                                    blurRadius: 16,
                                  ),
                                ]
                              : null,
                        ),
                      ),

                      // Middle Ring: Deputy Chief Physician (144x144) with orbital rotation & pulse
                      SizedBox(
                        key: const Key('radar_ring_deputy'),
                        width: 144,
                        height: 144,
                        child: CustomPaint(
                          painter: _DeputyOrbitRingPainter(
                            rotationAngle: orbitAngle,
                            pulse: pulse,
                            isActive: deputyActive,
                            isDone: deputyDone,
                            baseColor: _borderStandard,
                            accentBorderColor: _borderAccent,
                            cyanPrimary: _cyanPrimary,
                            cyanCore: _cyanCore,
                          ),
                        ),
                      ),

                      // Center Core: Chief Physician (76x76), compresses 1.0 -> 0.88 on Shockwave
                      Transform.scale(
                        key: const Key('radar_core_shockwave_scale'),
                        scale: coreShockwaveScale,
                        child: Container(
                          key: const Key('radar_core_chief'),
                          width: 76,
                          height: 76,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            color: chiefDone
                                ? _cyanPrimary.withValues(alpha: 0.18)
                                : (chiefActive
                                    ? _cyanPrimary.withValues(
                                        alpha: 0.08 + 0.08 * pulse,
                                      )
                                    : _techBlockBg),
                            border: Border.all(
                              color: chiefDone
                                  ? _cyanCore
                                  : (chiefActive
                                      ? _cyanPrimary
                                      : _borderStandard),
                              width: chiefDone ? 2.2 : 1.4,
                            ),
                            boxShadow: chiefDone
                                ? [
                                    BoxShadow(
                                      color:
                                          _cyanPrimary.withValues(alpha: 0.42),
                                      blurRadius: 22,
                                      spreadRadius: 2,
                                    ),
                                  ]
                                : (chiefActive
                                    ? [
                                        BoxShadow(
                                          color: _cyanPrimary.withValues(
                                            alpha: 0.18 + 0.12 * pulse,
                                          ),
                                          blurRadius: 14,
                                        ),
                                      ]
                                    : null),
                          ),
                          child: Center(
                            child: chiefDone
                                ? const Icon(
                                    Icons.verified_rounded,
                                    key: Key('consensus_reached_check_icon'),
                                    color: _cyanCore,
                                    size: 32,
                                  )
                                : Text(
                                    chiefActive
                                        ? 'CHIEF'
                                        : (deputyActive || deputyDone
                                            ? 'DEPUTY'
                                            : '${completedSpecialists.length}/8'),
                                    style: TextStyle(
                                      color: chiefActive || deputyDone
                                          ? _cyanPrimary
                                          : Colors.white70,
                                      fontSize: 11,
                                      fontWeight: FontWeight.w800,
                                      letterSpacing: 0.8,
                                    ),
                                  ),
                          ),
                        ),
                      ),

                      // 8 Organ Specialist Nodes around the outer ring (radius = 98)
                      ...List.generate(canonicalSystemKeys.length, (index) {
                        final String sysKey = canonicalSystemKeys[index];
                        final bool isCompleted =
                            completedSpecialists.contains(sysKey);
                        final bool isNodeActivelyEvaluating =
                            !isCompleted && specialistsActive;
                        final double angle = -math.pi / 2 +
                            (2 * math.pi * index / canonicalSystemKeys.length);
                        const double radius = 98.0;
                        final double dx =
                            120.0 + radius * math.cos(angle) - 21.0;
                        final double dy =
                            120.0 + radius * math.sin(angle) - 21.0;

                        final Color borderColor = isCompleted
                            ? _cyanPrimary
                            : (isNodeActivelyEvaluating
                                ? Color.lerp(
                                    _borderStandard,
                                    _cyanPrimary.withValues(alpha: 0.65),
                                    0.25 + 0.75 * pulse,
                                  )!
                                : _borderStandard);
                        final Color dotColor = isCompleted
                            ? _cyanCore
                            : (isNodeActivelyEvaluating
                                ? Color.lerp(
                                    Colors.white24,
                                    _cyanPrimary,
                                    0.2 + 0.6 * pulse,
                                  )!
                                : Colors.white24);
                        final Color labelColor = isCompleted
                            ? _cyanCore
                            : (isNodeActivelyEvaluating
                                ? Color.lerp(
                                    Colors.white38,
                                    Colors.white70,
                                    pulse,
                                  )!
                                : Colors.white38);

                        return Positioned(
                          left: dx,
                          top: dy,
                          child: Semantics(
                            label:
                                'Specialist $sysKey ${isCompleted ? "completed" : "pending"}',
                            selected: isCompleted,
                            child: Container(
                              key: Key('radar_node_$sysKey'),
                              width: 42,
                              height: 42,
                              decoration: BoxDecoration(
                                shape: BoxShape.circle,
                                color: isCompleted
                                    ? _cardSurface
                                    : _inactiveSurface,
                                border: Border.all(
                                  color: borderColor,
                                  width: isCompleted
                                      ? 1.8
                                      : (isNodeActivelyEvaluating ? 1.35 : 1.1),
                                ),
                                boxShadow: isCompleted
                                    ? [
                                        BoxShadow(
                                          color: _cyanPrimary.withValues(
                                            alpha: 0.32,
                                          ),
                                          blurRadius: 8,
                                        ),
                                      ]
                                    : (isNodeActivelyEvaluating
                                        ? [
                                            BoxShadow(
                                              color: _cyanPrimary.withValues(
                                                alpha: 0.14 * pulse,
                                              ),
                                              blurRadius: 6,
                                            ),
                                          ]
                                        : null),
                              ),
                              child: Column(
                                mainAxisAlignment: MainAxisAlignment.center,
                                children: [
                                  Container(
                                    width: 6,
                                    height: 6,
                                    decoration: BoxDecoration(
                                      shape: BoxShape.circle,
                                      color: dotColor,
                                    ),
                                  ),
                                  const SizedBox(height: 2),
                                  Text(
                                    _specialistShortLabels[sysKey] ?? sysKey,
                                    style: TextStyle(
                                      color: labelColor,
                                      fontSize: 8.5,
                                      fontWeight: FontWeight.w700,
                                      letterSpacing: 0.3,
                                    ),
                                  ),
                                ],
                              ),
                            ),
                          ),
                        );
                      }),
                    ],
                  ),
                ),
              ),

              // C4-G.4 Core Shockwave Ring (0-380 ms): thin cyan ring radiating outward
              if (_isPlayingShockwave && ringProgress > 0.001)
                IgnorePointer(
                  child: CustomPaint(
                    key: const Key('consilium_core_shockwave_ring'),
                    size: const Size(240, 240),
                    painter: _CoreShockwaveRingPainter(
                      progress: ringProgress,
                      maxRadius: maxRingRadius,
                      cyanPrimary: _cyanPrimary,
                      cyanCore: _cyanCore,
                    ),
                  ),
                ),
            ],
          ),
        );
      },
    );
  }

  Widget _buildPipelineTrackerCard({
    required int completedSpecialistsCount,
  }) {
    final stage1 = _stage01SpecialistsStatus();
    final stage2 = _stage02DeputyStatus();
    final stage3 = _stage03ChiefStatus();

    return Container(
      key: const Key('consilium_pipeline_tracker'),
      width: double.infinity,
      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
      decoration: BoxDecoration(
        color: _cardSurface,
        borderRadius: BorderRadius.circular(15),
        border: Border.all(color: _borderStandard),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Text(
            'PIPELINE TRACKER',
            style: TextStyle(
              color: Colors.white54,
              fontSize: 10.5,
              fontWeight: FontWeight.w700,
              letterSpacing: 1.5,
            ),
          ),
          const SizedBox(height: 9),
          _buildPipelineStageRow(
            rowKey: const Key('pipeline_stage_01_specialists'),
            statusKey: const Key('pipeline_stage_01_status'),
            title: '01 // 8 SPECIALIST AGENTS',
            subtitle: '$completedSpecialistsCount/8 organ systems evaluated',
            status: stage1,
          ),
          const SizedBox(height: 6),
          _buildPipelineStageRow(
            rowKey: const Key('pipeline_stage_02_deputy'),
            statusKey: const Key('pipeline_stage_02_status'),
            title: '02 // CLINICAL AUDIT & CROSS-CHECK',
            subtitle: 'Deputy Chief Physician inter-system review',
            status: stage2,
          ),
          const SizedBox(height: 6),
          _buildPipelineStageRow(
            rowKey: const Key('pipeline_stage_03_chief'),
            statusKey: const Key('pipeline_stage_03_status'),
            title: '03 // CHIEF MEDICAL SYNTHESIS',
            subtitle: (_highWaterStage ==
                            ConsiliumVisualProgressStage.finalizing ||
                        _cascadeStatus?.primaryConsiliumStage ==
                            'finalizing') &&
                    stage3 == ConsiliumPipelineStageStatus.active
                ? 'Awaiting final confirmation & report publication'
                : 'Chief Physician integral strategy & thresholds',
            status: stage3,
          ),
        ],
      ),
    );
  }

  Widget _buildPipelineStageRow({
    required Key rowKey,
    required Key statusKey,
    required String title,
    required String subtitle,
    required ConsiliumPipelineStageStatus status,
  }) {
    final String statusText = _stageStatusLabel(status);
    final Color accentColor;
    final IconData iconData;
    switch (status) {
      case ConsiliumPipelineStageStatus.done:
        accentColor = _cyanPrimary;
        iconData = Icons.check_circle_outline;
        break;
      case ConsiliumPipelineStageStatus.active:
        accentColor = _cyanCore;
        iconData = Icons.adjust;
        break;
      case ConsiliumPipelineStageStatus.failed:
        accentColor = Colors.redAccent;
        iconData = Icons.error_outline;
        break;
      case ConsiliumPipelineStageStatus.queued:
        accentColor = Colors.white38;
        iconData = Icons.radio_button_unchecked;
        break;
    }

    return AnimatedContainer(
      key: rowKey,
      duration: _reduceMotion
          ? Duration.zero
          : const Duration(milliseconds: 260),
      curve: Curves.easeOutCubic,
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      decoration: BoxDecoration(
        color: _techBlockBg,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(
          color: (status == ConsiliumPipelineStageStatus.done ||
                  status == ConsiliumPipelineStageStatus.active)
              ? _borderAccent
              : _borderStandard,
        ),
      ),
      child: Row(
        children: [
          Icon(
            iconData,
            size: 16,
            color: accentColor,
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  title,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    color: status == ConsiliumPipelineStageStatus.queued
                        ? Colors.white60
                        : Colors.white,
                    fontSize: 11.5,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 0.7,
                  ),
                ),
                const SizedBox(height: 2),
                Text(
                  subtitle,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                    color: Colors.white54,
                    fontSize: 10.5,
                  ),
                ),
              ],
            ),
          ),
          AnimatedContainer(
            duration: _reduceMotion
                ? Duration.zero
                : const Duration(milliseconds: 260),
            curve: Curves.easeOutCubic,
            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
            decoration: BoxDecoration(
              color: _inactiveSurface,
              borderRadius: BorderRadius.circular(6),
              border: Border.all(
                color: status == ConsiliumPipelineStageStatus.queued
                    ? _borderStandard
                    : _borderAccent,
              ),
            ),
            child: Text(
              statusText,
              key: statusKey,
              style: TextStyle(
                color: accentColor,
                fontSize: 10,
                fontWeight: FontWeight.w700,
                fontFamily: 'Courier',
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildInsightCard() {
    return Container(
      key: const Key('consilium_insight_card'),
      width: double.infinity,
      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 11),
      decoration: BoxDecoration(
        color: _cardSurface,
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: _borderStandard),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              const Expanded(
                child: Text(
                  'CLINICAL SYNTHESIS INSIGHT',
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    color: _cyanPrimary,
                    fontSize: 10,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 1.2,
                  ),
                ),
              ),
              const SizedBox(width: 8),
              Row(
                mainAxisSize: MainAxisSize.min,
                children: List.generate(_educationalInsights.length, (i) {
                  final bool isCurrent = i == _currentInsightIndex;
                  return Container(
                    width: isCurrent ? 14 : 5,
                    height: 5,
                    margin: const EdgeInsets.only(left: 4),
                    decoration: BoxDecoration(
                      color: isCurrent ? _cyanPrimary : Colors.white24,
                      borderRadius: BorderRadius.circular(3),
                    ),
                  );
                }),
              ),
            ],
          ),
          const SizedBox(height: 6),
          SizedBox(
            height: 52,
            child: PageView.builder(
              key: const Key('consilium_insight_pageview'),
              controller: _insightPageController,
              itemCount: _educationalInsights.length,
              onPageChanged: (idx) {
                setState(() {
                  _currentInsightIndex = idx;
                });
              },
              itemBuilder: (context, index) {
                final item = _educationalInsights[index];
                return Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    Text(
                      item['tag'] ?? '',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        color: Colors.white54,
                        fontSize: 9.5,
                        fontWeight: FontWeight.w700,
                        letterSpacing: 1.0,
                      ),
                    ),
                    const SizedBox(height: 3),
                    Text(
                      item['text'] ?? '',
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        color: Colors.white70,
                        fontSize: 12,
                        height: 1.3,
                      ),
                    ),
                  ],
                );
              },
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildBackgroundSafeNotice() {
    return Container(
      key: const Key('consilium_background_notice'),
      width: double.infinity,
      padding: const EdgeInsets.symmetric(
        horizontal: 14,
        vertical: 10,
      ),
      decoration: BoxDecoration(
        color: _techBlockBg,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: _borderStandard),
      ),
      child: const Row(
        children: [
          Icon(
            Icons.cloud_sync_outlined,
            color: _cyanPrimary,
            size: 16,
          ),
          SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: [
                Text(
                  'BACKGROUND SAFE',
                  style: TextStyle(
                    color: Colors.white70,
                    fontSize: 10,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 1.1,
                  ),
                ),
                SizedBox(height: 2),
                Text(
                  'Analysis continues on the server if you leave the app. Check progress when you return.',
                  style: TextStyle(
                    color: Colors.white60,
                    fontSize: 11.5,
                    height: 1.3,
                  ),
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildActionControls() {
    switch (_state) {
      case ConsiliumScreenState.checkingReadiness:
        return const Column(
          key: ValueKey<String>('bottom_action_checking_readiness'),
          children: [
            SizedBox(
              width: 24,
              height: 24,
              child: CircularProgressIndicator(
                key: Key('consilium_checking_indicator'),
                color: _cyanPrimary,
                strokeWidth: 2.2,
              ),
            ),
            SizedBox(height: 10),
            Text(
              "Verifying cycle readiness...",
              style: TextStyle(color: _cyanPrimary, fontSize: 12),
            ),
          ],
        );

      case ConsiliumScreenState.executing:
        return _buildBackgroundSafeNotice();

      case ConsiliumScreenState.readyToRun:
        return SizedBox(
          key: const ValueKey<String>('bottom_action_ready_to_run'),
          width: double.infinity,
          height: 52,
          child: ElevatedButton(
            key: const Key('run_consilium_btn'),
            style: ElevatedButton.styleFrom(
              backgroundColor: _cyanPrimary,
              foregroundColor: _bgPrimary,
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(13),
              ),
            ),
            onPressed: _runConsilium,
            child: const Text(
              "RUN ANALYSIS",
              style: TextStyle(
                fontSize: 14.5,
                fontWeight: FontWeight.w800,
                letterSpacing: 1.2,
                color: _bgPrimary,
              ),
            ),
          ),
        );

      case ConsiliumScreenState.alreadyCompleted:
        return SizedBox(
          key: const ValueKey<String>('bottom_action_already_completed'),
          width: double.infinity,
          height: 54,
          child: ElevatedButton.icon(
            key: const Key('goto_atlas_btn'),
            style: ElevatedButton.styleFrom(
              backgroundColor: _cyanPrimary,
              foregroundColor: _bgPrimary,
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(13),
              ),
            ),
            onPressed: _onOpenDashboardPressed,
            icon: const Icon(Icons.analytics_outlined, color: _bgPrimary),
            label: const Text(
              "OPEN HEALTH DASHBOARD",
              style: TextStyle(
                fontSize: 14.5,
                fontWeight: FontWeight.w800,
                letterSpacing: 1.2,
                color: _bgPrimary,
              ),
            ),
          ),
        );

      case ConsiliumScreenState.temporarilyBusy:
        return Column(
          children: [
            SizedBox(
              width: double.infinity,
              height: 50,
              child: ElevatedButton.icon(
                key: const Key('retry_busy_btn'),
                style: ElevatedButton.styleFrom(
                  backgroundColor: _cardSurface,
                  side: const BorderSide(color: Colors.amberAccent),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                ),
                onPressed: _runConsilium,
                icon: const Icon(
                  Icons.refresh_rounded,
                  color: Colors.amberAccent,
                ),
                label: const Text(
                  "RETRY EXECUTION",
                  style: TextStyle(
                    fontSize: 14,
                    fontWeight: FontWeight.bold,
                    color: Colors.amberAccent,
                  ),
                ),
              ),
            ),
            const SizedBox(height: 10),
            TextButton(
              onPressed: _checkReadiness,
              child: const Text(
                "Check Status",
                style: TextStyle(color: Colors.white60, fontSize: 12),
              ),
            ),
          ],
        );

      case ConsiliumScreenState.contextMissing:
        return Column(
          key: const ValueKey<String>('bottom_action_context_missing'),
          children: [
            SizedBox(
              width: double.infinity,
              height: 50,
              child: ElevatedButton.icon(
                key: const Key('return_to_onboarding_btn'),
                style: ElevatedButton.styleFrom(
                  backgroundColor: _cyanPrimary,
                  foregroundColor: _bgPrimary,
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                ),
                onPressed: _onReturnToOnboardingPressed,
                icon: const Icon(Icons.arrow_back_rounded, color: _bgPrimary),
                label: const Text(
                  "RETURN TO DATA & VITALS",
                  style: TextStyle(
                    fontSize: 13.5,
                    fontWeight: FontWeight.w800,
                    letterSpacing: 1.0,
                    color: _bgPrimary,
                  ),
                ),
              ),
            ),
            const SizedBox(height: 10),
            SizedBox(
              width: double.infinity,
              height: 44,
              child: OutlinedButton.icon(
                key: const Key('check_status_btn'),
                style: OutlinedButton.styleFrom(
                  backgroundColor: _cardSurface,
                  side: const BorderSide(color: _borderStandard),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                ),
                onPressed: _checkReadiness,
                icon: const Icon(Icons.refresh_rounded, color: Colors.white70),
                label: const Text(
                  "RECHECK READINESS",
                  style: TextStyle(fontSize: 13, color: Colors.white),
                ),
              ),
            ),
          ],
        );

      case ConsiliumScreenState.error:
        return Column(
          children: [
            SizedBox(
              width: double.infinity,
              height: 50,
              child: ElevatedButton.icon(
                key: const Key('retry_consilium_btn'),
                style: ElevatedButton.styleFrom(
                  backgroundColor: _cardSurface,
                  side: const BorderSide(color: Colors.redAccent),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                ),
                onPressed: _runConsilium,
                icon: const Icon(Icons.refresh_rounded, color: Colors.redAccent),
                label: const Text(
                  "RETRY CONSILIUM",
                  style: TextStyle(
                    fontSize: 14,
                    fontWeight: FontWeight.bold,
                    color: Colors.redAccent,
                  ),
                ),
              ),
            ),
            const SizedBox(height: 10),
            TextButton(
              onPressed: _onOpenDashboardPressed,
              child: const Text(
                "Open Atlas with Cached Data",
                style: TextStyle(color: Colors.white60, fontSize: 12),
              ),
            ),
          ],
        );
    }
  }
}

class _DeputyOrbitRingPainter extends CustomPainter {
  final double rotationAngle;
  final double pulse;
  final bool isActive;
  final bool isDone;
  final Color baseColor;
  final Color accentBorderColor;
  final Color cyanPrimary;
  final Color cyanCore;

  const _DeputyOrbitRingPainter({
    required this.rotationAngle,
    required this.pulse,
    required this.isActive,
    required this.isDone,
    required this.baseColor,
    required this.accentBorderColor,
    required this.cyanPrimary,
    required this.cyanCore,
  });

  @override
  void paint(Canvas canvas, Size size) {
    final Offset center = Offset(size.width / 2, size.height / 2);
    final double radius = size.width / 2;
    final Rect rect = Rect.fromCircle(center: center, radius: radius);

    if (isDone) {
      final Paint fillPaint = Paint()
        ..color = cyanPrimary.withValues(alpha: 0.06)
        ..style = PaintingStyle.fill;
      canvas.drawCircle(center, radius, fillPaint);

      final Paint glowPaint = Paint()
        ..color = cyanPrimary.withValues(alpha: 0.24)
        ..style = PaintingStyle.stroke
        ..strokeWidth = 3.6
        ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 5);
      canvas.drawCircle(center, radius, glowPaint);

      final Paint ringPaint = Paint()
        ..color = cyanPrimary
        ..style = PaintingStyle.stroke
        ..strokeWidth = 1.8;
      canvas.drawCircle(center, radius, ringPaint);

      // 4 cardinal verified ticks
      final Paint tickPaint = Paint()
        ..color = cyanCore
        ..style = PaintingStyle.fill;
      for (int i = 0; i < 4; i++) {
        final double a = i * (math.pi / 2);
        final Offset pt = Offset(
          center.dx + radius * math.cos(a),
          center.dy + radius * math.sin(a),
        );
        canvas.drawCircle(pt, 2.4, tickPaint);
      }
      return;
    }

    // Base orbit track
    final Paint trackPaint = Paint()
      ..color = isActive ? accentBorderColor : baseColor
      ..style = PaintingStyle.stroke
      ..strokeWidth = isActive ? 1.3 : 1.1;
    canvas.drawCircle(center, radius, trackPaint);

    if (isActive) {
      // Rotating dual cyan audit sweep arcs + orbital nodes
      final Paint glowArcPaint = Paint()
        ..color = cyanPrimary.withValues(alpha: 0.30 + 0.18 * pulse)
        ..style = PaintingStyle.stroke
        ..strokeWidth = 3.4
        ..strokeCap = StrokeCap.round
        ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 4);
      final Paint arcPaint = Paint()
        ..color = Color.lerp(cyanPrimary, cyanCore, 0.35 * pulse)!
        ..style = PaintingStyle.stroke
        ..strokeWidth = 2.0
        ..strokeCap = StrokeCap.round;

      const double sweep = math.pi * 0.42;
      canvas.drawArc(rect, rotationAngle, sweep, false, glowArcPaint);
      canvas.drawArc(rect, rotationAngle + math.pi, sweep, false, glowArcPaint);
      canvas.drawArc(rect, rotationAngle, sweep, false, arcPaint);
      canvas.drawArc(rect, rotationAngle + math.pi, sweep, false, arcPaint);

      // Leading orbital marker nodes at the head of each rotating arc
      final Paint nodePaint = Paint()
        ..color = cyanCore
        ..style = PaintingStyle.fill;
      for (final double headAngle in [
        rotationAngle + sweep,
        rotationAngle + math.pi + sweep,
      ]) {
        final Offset pt = Offset(
          center.dx + radius * math.cos(headAngle),
          center.dy + radius * math.sin(headAngle),
        );
        canvas.drawCircle(pt, 2.8, nodePaint);
      }
    } else {
      // Subtle standby orbital ticks rotating gently while awaiting Deputy review
      final Paint standbyTickPaint = Paint()
        ..color = accentBorderColor.withValues(alpha: 0.75)
        ..style = PaintingStyle.fill;
      for (int i = 0; i < 4; i++) {
        final double a = rotationAngle * 0.4 + i * (math.pi / 2);
        final Offset pt = Offset(
          center.dx + radius * math.cos(a),
          center.dy + radius * math.sin(a),
        );
        canvas.drawCircle(pt, 1.8, standbyTickPaint);
      }
    }
  }

  @override
  bool shouldRepaint(covariant _DeputyOrbitRingPainter oldDelegate) {
    return oldDelegate.rotationAngle != rotationAngle ||
        oldDelegate.pulse != pulse ||
        oldDelegate.isActive != isActive ||
        oldDelegate.isDone != isDone;
  }
}

/// C4-G.4 Core Shockwave Ring (0–380 ms): thin luminous cyan ring expanding
/// outward from the central Chief core (`strokeWidth: 2.0 -> 0.5`,
/// `opacity: 0.9 -> 0.0`).
class _CoreShockwaveRingPainter extends CustomPainter {
  const _CoreShockwaveRingPainter({
    required this.progress,
    required this.maxRadius,
    required this.cyanPrimary,
    required this.cyanCore,
  });

  final double progress;
  final double maxRadius;
  final Color cyanPrimary;
  final Color cyanCore;

  @override
  void paint(Canvas canvas, Size size) {
    final double p = progress.clamp(0.0, 1.0);
    if (p <= 0.001 || p >= 0.999) return;

    final Offset center = Offset(size.width / 2.0, size.height / 2.0);
    final double radius = 34.0 + (maxRadius - 34.0) * p;
    final double opacity = (0.90 * (1.0 - p)).clamp(0.0, 0.90);
    final double strokeWidth = 2.0 - 1.5 * p; // 2.0 -> 0.5

    // Soft outer cyan halo
    final Paint glowPaint = Paint()
      ..color = cyanPrimary.withValues(alpha: opacity * 0.55)
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeWidth * 3.2
      ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 9.0);
    canvas.drawCircle(center, radius, glowPaint);

    // Crisp leading cyan edge
    final Paint crispPaint = Paint()
      ..color = Color.lerp(cyanCore, cyanPrimary, p)!.withValues(alpha: opacity)
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeWidth;
    canvas.drawCircle(center, radius, crispPaint);
  }

  @override
  bool shouldRepaint(covariant _CoreShockwaveRingPainter oldDelegate) {
    return oldDelegate.progress != progress ||
        oldDelegate.maxRadius != maxRadius;
  }
}
