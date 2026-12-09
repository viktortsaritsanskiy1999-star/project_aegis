import 'dart:async';
import 'dart:ui' as ui;

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../screens/curator_chat_screen.dart';
import '../services/api/aegis_api_client.dart';
import '../services/api/vitals_api_models.dart';
import '../services/health_data_provider.dart';
import '../services/sync/vitals_sync_queue.dart';
import '../services/time_service.dart';
import '../services/vault_service.dart';
import '../services/vitals_monitor_service.dart';
import '../services/watch/watch_connection_state.dart';
import '../services/watch/wear_sensor_sync_service.dart';
import 'debug_time_panel.dart';
import 'emergency_medical_modal.dart';
import 'vitals_activity_check_modal.dart';
import 'workout_telemetry_chart.dart';

/// Approved visual tokens for AEGIS Workout Monitoring Screen (Part 1, `training.jpg`).
abstract final class _WorkoutHudTokens {
  static const Color background = Color(0xFF080B10);
  static const Color cardSurface = Color(0xFF0E131A);
  static const Color border = Color(0xFF222B38);
  static const Color primaryAccent = Color(0xFF2CE8F5);
  static const Color secondaryCyan = Color(0xFF7CEFF8);
  static const Color primaryText = Color(0xFFFFFFFF);
  static const Color secondaryText = Color(0xFF8A94A6);
  static const Color connected = Color(0xFF00E599);
  static const Color warning = Color(0xFFF5A623);
}

/// Non-dismissible full-screen Workout Monitoring modal aligned with `training.jpg`.
/// Reuses existing [VitalsMonitorService], [TimeService], [VaultService], and
/// [WearSensorSyncService] without introducing a parallel medical state machine.
/// Debug simulation controls and [DebugTimePanel] are strictly restricted to debug builds.
class WorkoutSessionModal extends StatefulWidget {
  @visibleForTesting
  final bool? debugToolsEnabledOverride;

  const WorkoutSessionModal({
    super.key,
    this.debugToolsEnabledOverride,
  });

  static Future<void> show(
    BuildContext context, {
    bool? debugToolsEnabledOverride,
  }) {
    return showModalBottomSheet(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      isDismissible: false,
      enableDrag: false,
      backgroundColor: _WorkoutHudTokens.background,
      barrierColor: _WorkoutHudTokens.background,
      builder: (_) => WorkoutSessionModal(
        debugToolsEnabledOverride: debugToolsEnabledOverride,
      ),
    );
  }

  @override
  State<WorkoutSessionModal> createState() => _WorkoutSessionModalState();
}

class _WorkoutSessionModalState extends State<WorkoutSessionModal>
    with WidgetsBindingObserver {
  final TextEditingController _customPulseController = TextEditingController();
  VitalsMonitorService? _vitalsService;
  WearSensorSyncService? _wearSyncService;
  AegisApiClient? _apiClient;
  VitalsSyncQueue? _syncQueue;
  HealthDataProvider? _healthProvider;
  Timer? _elapsedDisplayTicker;
  int? _boundEpoch;
  String? _boundPatientId;
  bool _isClosing = false;
  bool _isEmergencyShown = false;
  bool _isReconfirmModalOpen = false;
  bool _isFinishConfirmDialogOpen = false;
  bool _isAppForeground = true;

  // HR-03: Authoritative full-session Backend telemetry snapshot (never rolling window).
  WorkoutSessionTelemetryResponseDto? _serverSessionTelemetry;
  String? _serverTelemetrySessionId;
  String? _attemptedServerTelemetrySessionId;
  int _lastFetchedTelemetryRevision = -1;
  bool _isFetchingServerTelemetry = false;
  bool _pendingForcedServerTelemetryRefresh = false;

  bool get _isDebugToolsEnabled =>
      kDebugMode && (widget.debugToolsEnabledOverride ?? true);

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    // Lightweight UI refresh ticker for HH:MM:SS display backed by existing TimeService
    // (does NOT create a separate medical timer).
    _elapsedDisplayTicker = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) {
        setState(() {});
      }
    });
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    final bool nowForeground = state == AppLifecycleState.resumed;
    if (nowForeground == _isAppForeground) return;
    _isAppForeground = nowForeground;
    if (nowForeground && !_isClosing) {
      _startLiveBpmStreamIfActive();
      unawaited(_fetchAuthoritativeSessionTelemetry(force: true));
    } else {
      // HR-03: Immediately stop additional UI live-BPM stream when user leaves/backgrounds screen.
      // Main HR-02 / HR-02B background monitoring continues unaffected.
      _wearSyncService?.stopWorkoutLiveBpmStream();
    }
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final service = Provider.of<VitalsMonitorService>(context, listen: false);
    final wearSync = Provider.of<WearSensorSyncService?>(context, listen: false);
    final apiClient = Provider.of<AegisApiClient?>(context, listen: false);
    final healthProvider = Provider.of<HealthDataProvider?>(context, listen: false);
    final syncQueue =
        Provider.of<VitalsSyncQueue?>(context, listen: false) ?? healthProvider?.syncQueue;
    _apiClient = apiClient;
    _healthProvider = healthProvider;
    _syncQueue = syncQueue;

    if (!identical(_wearSyncService, wearSync)) {
      _wearSyncService?.removeListener(_onWearSyncChanged);
      _wearSyncService?.stopWorkoutLiveBpmStream(notify: false);
      _wearSyncService = wearSync;
      _wearSyncService?.addListener(_onWearSyncChanged);
    }

    if (!identical(_vitalsService, service)) {
      _vitalsService?.removeListener(_onVitalsChanged);
      _vitalsService = service;
      _boundEpoch ??= service.sessionEpoch;
      _boundPatientId ??= service.activePatientId;
      _vitalsService!.addListener(_onVitalsChanged);
      // Immediately reconcile if workout transitioned before listener attached
      // (e.g. cold resume after timeout, critical escalation, or pending re-confirmation).
      if (service.currentState != AlertState.workoutActive ||
          service.pendingWorkoutEmergencyEscalation != null ||
          service.hasPendingWorkoutReconfirmation) {
        _onVitalsChanged();
      }
    }

    if (!_isClosing && _isAppForeground && service.currentState == AlertState.workoutActive) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted || _isClosing) return;
        _startLiveBpmStreamIfActive();
        unawaited(_fetchAuthoritativeSessionTelemetry(force: false));
      });
    }
  }

  void _startLiveBpmStreamIfActive() {
    final service = _vitalsService;
    final wearSync = _wearSyncService;
    if (_isClosing || !_isAppForeground || service == null || wearSync == null) return;
    if (service.currentState != AlertState.workoutActive || service.isCurrentWorkoutSimulated) {
      return;
    }
    wearSync.startWorkoutLiveBpmStream(sessionId: service.currentSessionId);
  }

  void _onWearSyncChanged() {
    if (!mounted || _isClosing) return;
    final wearSync = _wearSyncService;
    if (wearSync == null) return;
    final rev = wearSync.telemetryAvailableRevision;
    if (rev != _lastFetchedTelemetryRevision) {
      _lastFetchedTelemetryRevision = rev;
      // Refresh authoritative Backend full-session chart immediately after a new 60s server packet arrives.
      unawaited(_fetchAuthoritativeSessionTelemetry(force: true));
    }
  }

  Future<void> _fetchAuthoritativeSessionTelemetry({required bool force}) async {
    if (!mounted || _isClosing) return;
    if (_isFetchingServerTelemetry) {
      if (force) {
        _pendingForcedServerTelemetryRefresh = true;
      }
      return;
    }
    final service = _vitalsService;
    final apiClient = _apiClient;
    if (service == null || apiClient == null) return;
    if (service.isCurrentWorkoutSimulated) return;
    final sessionId = service.currentSessionId?.trim();
    final String? rawCycleId = service.activeCycleId?.trim();
    final String? cycleId = (rawCycleId != null && rawCycleId.isNotEmpty)
        ? rawCycleId
        : (_syncQueue?.activeCycleId?.trim() ??
            _healthProvider?.syncQueue?.activeCycleId?.trim());
    if (sessionId == null || sessionId.isEmpty || cycleId == null || cycleId.isEmpty) {
      return;
    }
    if (!force && _attemptedServerTelemetrySessionId == sessionId) {
      return;
    }

    _attemptedServerTelemetrySessionId = sessionId;
    _isFetchingServerTelemetry = true;
    final int capturedEpoch = _boundEpoch ?? service.sessionEpoch;
    try {
      final dto = await apiClient.getWorkoutSessionTelemetry(
        cycleId: cycleId,
        sessionId: sessionId,
      );
      if (!mounted || _isClosing) return;
      if (service.sessionEpoch != capturedEpoch || service.currentSessionId != sessionId) {
        return;
      }
      if (dto != null && dto.sessionId == sessionId) {
        setState(() {
          _serverSessionTelemetry = dto;
          _serverTelemetrySessionId = sessionId;
        });
      }
    } catch (_) {
      // Keep last authoritative snapshot on transient network hiccup.
    } finally {
      _isFetchingServerTelemetry = false;
      if (_pendingForcedServerTelemetryRefresh && mounted && !_isClosing) {
        _pendingForcedServerTelemetryRefresh = false;
        unawaited(_fetchAuthoritativeSessionTelemetry(force: true));
      }
    }
  }

  void _safelyCloseSheet(NavigatorState parentNavigator, ModalRoute<dynamic>? modalRoute) {
    if (_isFinishConfirmDialogOpen && parentNavigator.mounted && parentNavigator.canPop()) {
      final rootNav = Navigator.of(context, rootNavigator: true);
      if (rootNav.canPop()) {
        rootNav.pop(false);
      }
      _isFinishConfirmDialogOpen = false;
    }
    if (modalRoute == null || !modalRoute.isActive || modalRoute.isFirst) return;
    if (modalRoute.isCurrent && parentNavigator.canPop()) {
      parentNavigator.pop();
    } else if (parentNavigator.mounted && modalRoute.isActive) {
      parentNavigator.removeRoute(modalRoute);
    }
  }

  void _onVitalsChanged() {
    final service = _vitalsService;
    if (!mounted || service == null || _isClosing) return;

    final NavigatorState parentNavigator = Navigator.of(context, rootNavigator: false);
    final NavigatorState rootNavigator = Navigator.of(context, rootNavigator: true);
    final ModalRoute<dynamic>? modalRoute = ModalRoute.of(context);

    final bool sessionSwitched =
        (_boundEpoch != null && service.sessionEpoch != _boundEpoch) ||
        (_boundPatientId != null && service.activePatientId != _boundPatientId);
    if (sessionSwitched) {
      _isClosing = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        _safelyCloseSheet(parentNavigator, modalRoute);
      });
      return;
    }

    // Critical server Mode 2 escalation (or external repeated NO) during active workout:
    // displays standard EmergencyMedicalModal on top, closes WorkoutSessionModal cleanly by
    // route (no blind Navigator.pop() race), and opens the corresponding ATHENA emergency chat.
    if (service.pendingWorkoutEmergencyEscalation != null) {
      final WorkoutEmergencyEscalation? escalation =
          service.consumePendingWorkoutEmergencyEscalation();
      if (escalation != null) {
        _isClosing = true;
        _wearSyncService?.stopWorkoutLiveBpmStream(clearSample: true);
        _isEmergencyShown = true;
        final int capturedEpoch = _boundEpoch ?? service.sessionEpoch;
        final String? capturedPatientId = _boundPatientId ?? service.activePatientId;
        WidgetsBinding.instance.addPostFrameCallback((_) {
          final bool fenceIntact = service.sessionEpoch == capturedEpoch &&
              service.activePatientId == capturedPatientId;
          if (!fenceIntact) {
            _safelyCloseSheet(parentNavigator, modalRoute);
            return;
          }
          if (parentNavigator.mounted) {
            parentNavigator.push(
              MaterialPageRoute<void>(
                builder: (_) => CuratorChatScreen(
                  initialChatId: escalation.emergencyChatId,
                  initialEmergencyTrigger: false,
                ),
              ),
            );
          }
          _safelyCloseSheet(parentNavigator, modalRoute);
          if (escalation.emergencyTrigger && rootNavigator.mounted) {
            EmergencyMedicalModal.show(rootNavigator.context).whenComplete(() {
              _isEmergencyShown = false;
            });
          } else {
            _isEmergencyShown = false;
          }
        });
        return;
      }
    }

    // Server-confirmed completion (e.g., 3-hour server timeout -> recovery/normal,
    // repeated NO from Flutter HUD, or resume from long background): close own route cleanly
    // WITHOUT sending a duplicate POST /workout-finish!
    if (service.currentState != AlertState.workoutActive) {
      _isClosing = true;
      _wearSyncService?.stopWorkoutLiveBpmStream(clearSample: true);
      WidgetsBinding.instance.addPostFrameCallback((_) {
        _safelyCloseSheet(parentNavigator, modalRoute);
      });
      return;
    }

    // Part 2: Repeated non-critical HR deviation after normalization inside active WorkoutSession
    // -> present Live Telemetry Alert HUD cleanly on top of Workout Monitoring without resetting session.
    if (service.hasPendingWorkoutReconfirmation && !_isReconfirmModalOpen) {
      _isReconfirmModalOpen = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted || _isClosing || !service.hasPendingWorkoutReconfirmation) {
          _isReconfirmModalOpen = false;
          return;
        }
        VitalsActivityCheckModal.show(context).whenComplete(() {
          _isReconfirmModalOpen = false;
        });
      });
      return;
    }

    if (service.pendingEmergencyTrigger && !_isEmergencyShown) {
      _isEmergencyShown = true;
      service.acknowledgePendingEmergencyTrigger();
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (rootNavigator.mounted &&
            (_boundEpoch == null || service.sessionEpoch == _boundEpoch)) {
          EmergencyMedicalModal.show(rootNavigator.context).whenComplete(() {
            _isEmergencyShown = false;
          });
        }
      });
    }

    // If canonical server session_id arrived/updated while modal is open (e.g. pending confirmation -> confirmed),
    // fetch the authoritative full-session telemetry once and refresh live stream session binding.
    final currentSessionId = service.currentSessionId?.trim();
    if (currentSessionId != null &&
        currentSessionId.isNotEmpty &&
        currentSessionId != _attemptedServerTelemetrySessionId) {
      _startLiveBpmStreamIfActive();
      unawaited(_fetchAuthoritativeSessionTelemetry(force: false));
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _elapsedDisplayTicker?.cancel();
    _elapsedDisplayTicker = null;
    _wearSyncService?.removeListener(_onWearSyncChanged);
    _wearSyncService?.stopWorkoutLiveBpmStream(notify: false);
    _vitalsService?.removeListener(_onVitalsChanged);
    _customPulseController.dispose();
    super.dispose();
  }

  String _formatDuration(Duration duration) {
    final safe = duration.isNegative ? Duration.zero : duration;
    final hours = safe.inHours.toString().padLeft(2, '0');
    final minutes = (safe.inMinutes % 60).toString().padLeft(2, '0');
    final seconds = (safe.inSeconds % 60).toString().padLeft(2, '0');
    return '$hours:$minutes:$seconds';
  }

  String _formatHm(DateTime time) {
    final local = time.toLocal();
    final h = local.hour.toString().padLeft(2, '0');
    final m = local.minute.toString().padLeft(2, '0');
    return '$h:$m';
  }

  /// Merges in-memory [VitalsMonitorService.workoutPulseLog] with persistent
  /// [VaultService] workout samples for the active session so history survives
  /// backgrounding/restarts while strictly preserving deduplication and isolation.
  List<PulseRecord> _collectAuthoritativeSessionRecords(
    VitalsMonitorService vitalsService,
    VaultService? vaultService,
  ) {
    final sessionId = vitalsService.currentSessionId;
    if (sessionId == null || sessionId.trim().isEmpty) {
      return const <PulseRecord>[];
    }
    final combined = <PulseRecord>[...vitalsService.workoutPulseLog];
    final sessionMap = vaultService?.getWorkoutSession(sessionId);
    final rawSamples = sessionMap?['workout_samples'];
    if (rawSamples is List) {
      for (final item in rawSamples) {
        if (item is Map) {
          final parsed = PulseRecord.fromJson(
            Map<String, dynamic>.from(item),
          );
          combined.add(
            PulseRecord(
              timestamp: parsed.timestamp,
              pulse: parsed.pulse,
              phase: parsed.phase,
              note: parsed.note,
              isSimulated: parsed.isSimulated,
              source: parsed.source,
              sessionId: parsed.sessionId ?? sessionId,
              externalRecordId: parsed.externalRecordId,
              cycleId: parsed.cycleId ?? vitalsService.activeCycleId,
            ),
          );
        }
      }
    }
    return combined;
  }

  Future<void> _confirmAndFinishWorkout(VitalsMonitorService vitalsService) async {
    if (_isClosing || _isFinishConfirmDialogOpen || !mounted) return;
    _isFinishConfirmDialogOpen = true;
    final bool? confirmed = await showDialog<bool>(
      context: context,
      barrierDismissible: true,
      barrierColor: Colors.black.withValues(alpha: 0.72),
      builder: (dialogCtx) => Dialog(
        key: const Key('workout_finish_confirm_dialog'),
        backgroundColor: _WorkoutHudTokens.cardSurface,
        elevation: 0,
        insetPadding: const EdgeInsets.symmetric(horizontal: 28, vertical: 24),
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(18),
          side: const BorderSide(color: _WorkoutHudTokens.border),
        ),
        child: Padding(
          padding: const EdgeInsets.fromLTRB(22, 22, 22, 18),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              const Text(
                'Finish workout?',
                textAlign: TextAlign.center,
                style: TextStyle(
                  color: _WorkoutHudTokens.primaryText,
                  fontSize: 20,
                  fontWeight: FontWeight.w600,
                  letterSpacing: -0.2,
                ),
              ),
              const SizedBox(height: 18),
              Container(
                height: 46,
                decoration: BoxDecoration(
                  borderRadius: BorderRadius.circular(23),
                  boxShadow: [
                    BoxShadow(
                      color: _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.28),
                      blurRadius: 14,
                      offset: const Offset(0, 3),
                    ),
                  ],
                ),
                child: ElevatedButton(
                  key: const Key('workout_finish_confirm_yes_button'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: _WorkoutHudTokens.primaryAccent,
                    foregroundColor: _WorkoutHudTokens.background,
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(23),
                    ),
                    elevation: 0,
                  ),
                  onPressed: () => Navigator.of(dialogCtx).pop(true),
                  child: const Text(
                    'Yes, finish',
                    style: TextStyle(
                      fontSize: 15,
                      fontWeight: FontWeight.bold,
                      letterSpacing: 0.3,
                    ),
                  ),
                ),
              ),
              const SizedBox(height: 10),
              SizedBox(
                height: 44,
                child: OutlinedButton(
                  key: const Key('workout_finish_confirm_cancel_button'),
                  style: OutlinedButton.styleFrom(
                    backgroundColor: _WorkoutHudTokens.background,
                    foregroundColor: _WorkoutHudTokens.primaryText,
                    side: const BorderSide(color: _WorkoutHudTokens.border),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(22),
                    ),
                  ),
                  onPressed: () => Navigator.of(dialogCtx).pop(false),
                  child: const Text(
                    'Cancel',
                    style: TextStyle(
                      fontSize: 14.5,
                      fontWeight: FontWeight.w500,
                    ),
                  ),
                ),
              ),
            ],
          ),
        ),
      ),
    );
    _isFinishConfirmDialogOpen = false;
    if (confirmed == true && mounted && !_isClosing) {
      _handleFinishWorkoutPressed(vitalsService);
    }
  }

  void _handleFinishWorkoutPressed(VitalsMonitorService vitalsService) {
    final NavigatorState parentNavigator = Navigator.of(context, rootNavigator: false);
    final ModalRoute<dynamic>? modalRoute = ModalRoute.of(context);
    if (_boundEpoch != null && vitalsService.sessionEpoch != _boundEpoch) {
      _isClosing = true;
      _safelyCloseSheet(parentNavigator, modalRoute);
      return;
    }
    final sessionId = vitalsService.currentSessionId;
    final ownerPatientId = vitalsService.activePatientId;
    final ownerCycleId = vitalsService.activeCycleId;
    final vaultService = Provider.of<VaultService?>(context, listen: false);
    final healthProvider = Provider.of<HealthDataProvider?>(context, listen: false);
    final syncQueue =
        Provider.of<VitalsSyncQueue?>(context, listen: false) ?? healthProvider?.syncQueue;
    final apiClient = Provider.of<AegisApiClient?>(context, listen: false);
    final bool wasSimulatedWorkout = vitalsService.isCurrentWorkoutSimulated ||
        (sessionId != null && (vaultService?.isWorkoutSessionSimulated(sessionId) ?? false));

    final wearSync = _wearSyncService;
    _isClosing = true;
    wearSync?.stopWorkoutLiveBpmStream(clearSample: true);
    // HR-03: Avoid racing GET /monitoring/directive before POST /mode2/workout-finish completes;
    // sync the authoritative recovery directive right after the finish POST completes.
    if (!wasSimulatedWorkout && (syncQueue != null || apiClient != null)) {
      wearSync?.suppressNextWorkoutCompletedDirectiveSync();
    }
    vitalsService.finishWorkout();

    // C3-C1.2: Simulated / test local workouts MUST NOT dispatch clinical server workout-finish
    if (!wasSimulatedWorkout) {
      if (syncQueue != null) {
        unawaited(
          syncQueue
              .notifyWorkoutFinished(
                cycleId: syncQueue.activeCycleId ?? ownerCycleId,
                sessionId: sessionId,
                patientId: syncQueue.activePatientId ?? ownerPatientId,
                apiClient: apiClient,
              )
              .whenComplete(() {
                unawaited(wearSync?.syncMonitoringDirectiveFromBackend());
              }),
        );
      } else if (apiClient != null) {
        final cycleId = healthProvider?.syncQueue?.activeCycleId ?? ownerCycleId;
        if (cycleId != null) {
          unawaited(
            apiClient
                .postWorkoutFinish(
                  cycleId: cycleId,
                  sessionId: sessionId,
                )
                .catchError((_) => <String, dynamic>{})
                .whenComplete(() {
                  unawaited(wearSync?.syncMonitoringDirectiveFromBackend());
                }),
          );
        } else {
          unawaited(wearSync?.syncMonitoringDirectiveFromBackend());
        }
      }
    }

    _safelyCloseSheet(parentNavigator, modalRoute);
  }

  @override
  Widget build(BuildContext context) {
    final vitalsService = context.watch<VitalsMonitorService>();
    final timeService = context.watch<TimeService>();
    final vaultService = Provider.of<VaultService?>(context, listen: true);
    final healthProvider = Provider.of<HealthDataProvider?>(context, listen: true);
    final wearSync = Provider.of<WearSensorSyncService?>(context, listen: true);

    final DateTime nowLocal = timeService.now;
    final DateTime nowUtc = nowLocal.toUtc();
    final bool isServerConfirmed = vitalsService.isWorkoutServerConfirmed;
    final bool isSimulatedWorkout = vitalsService.isCurrentWorkoutSimulated;
    final pendingMode2 = vitalsService.pendingMode2ResponseOperation;

    final WorkoutSessionTelemetryResponseDto? activeServerSnapshot =
        (!isSimulatedWorkout &&
                _serverSessionTelemetry != null &&
                _serverTelemetrySessionId == vitalsService.currentSessionId)
            ? _serverSessionTelemetry
            : null;

    final DateTime workoutStart =
        activeServerSnapshot?.startedAtUtc.toLocal() ?? vitalsService.workoutStartTime ?? nowLocal;
    final Duration elapsed = nowLocal.difference(workoutStart);

    // HR-03: Backend is the single source of truth for full-session chart & MIN/AVG/MAX.
    // Falls back to local session-isolated records only for simulated debug workouts or offline tests.
    final WorkoutTelemetrySeries series = activeServerSnapshot != null
        ? WorkoutTelemetrySeries.fromServerSnapshot(activeServerSnapshot)
        : WorkoutTelemetrySeries.fromRecords(
            records: _collectAuthoritativeSessionRecords(vitalsService, vaultService),
            activeSessionId: vitalsService.currentSessionId,
            activeCycleId: vitalsService.activeCycleId,
            allowSimulated: isSimulatedWorkout,
          );

    final bool watchLiveConnected = (wearSync?.isWatchLiveConnected == true) ||
        (healthProvider?.watchConnectionState.status == WatchConnectionStatus.watchLiveConnected);
    final bool isSignalLostZeroPulse =
        vitalsService.currentPulse == 0 || vitalsService.currentState == AlertState.criticalAnomaly;

    final bool useDirectLiveStream = wearSync != null && !isSimulatedWorkout;
    final WatchLiveBpmSample? freshDirectLive =
        useDirectLiveStream ? wearSync.getFreshLiveBpm(nowUtc: nowUtc) : null;

    final watchStatus = resolveWorkoutWatchStatus(
      isWatchLiveConnected: watchLiveConnected,
      isSignalLostZeroPulse: isSignalLostZeroPulse,
      latestValidPoint: series.latestPoint,
      nowUtc: nowUtc,
      workoutStartUtc: workoutStart.toUtc(),
      directLiveBpm: freshDirectLive?.bpm,
      directLiveBpmMeasuredAtUtc: freshDirectLive?.measuredAtUtc ?? wearSync?.latestLiveBpm?.measuredAtUtc,
      directLiveStreamEnabled: useDirectLiveStream,
    );

    // HR-03: Honest LIVE display — NEVER substitute baseline, stale values, or artificial BPM
    // into CURRENT HEART RATE when live signal is absent or stale.
    final int? liveBpmToDisplay = useDirectLiveStream
        ? (watchStatus.isCurrentHrFresh ? freshDirectLive?.bpm : null)
        : (watchStatus.isCurrentHrFresh ? series.latestPoint?.pulse : null);
    final bool showAsLiveCurrent = watchStatus.isCurrentHrFresh && liveBpmToDisplay != null;
    final String hrHeaderLabel = showAsLiveCurrent
        ? 'CURRENT HEART RATE'
        : (watchStatus.status == WorkoutWatchLinkStatus.offline
            ? 'WATCH OFFLINE'
            : 'NO LIVE SIGNAL');
    final String displayedHrText =
        showAsLiveCurrent ? '$liveBpmToDisplay' : '--';

    final double textScale = MediaQuery.textScalerOf(context).scale(1.0);

    return PopScope(
      canPop: false,
      child: Material(
        color: _WorkoutHudTokens.background,
        child: SafeArea(
          child: LayoutBuilder(
            builder: (context, constraints) {
              // Standard layout fits cleanly without scroll (matching training.jpg).
              // Under elevated system font scaling, compact viewports, or debug tools,
              // safely allow scrolling so data and FINISH WORKOUT are never clipped.
              final bool hasStatusBanners =
                  isSimulatedWorkout || (!isServerConfirmed && !isSimulatedWorkout);
              final bool needsScroll = _isDebugToolsEnabled ||
                  textScale > 1.15 ||
                  constraints.maxHeight < (hasStatusBanners ? 680 : 600);

              final Widget footer = Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                mainAxisSize: MainAxisSize.min,
                children: [
                  _buildFinishButton(vitalsService),
                  const SizedBox(height: 10),
                  const Text(
                    'Recovery monitoring will begin automatically.',
                    textAlign: TextAlign.center,
                    style: TextStyle(
                      color: _WorkoutHudTokens.secondaryText,
                      fontSize: 12.5,
                      fontWeight: FontWeight.w400,
                    ),
                  ),
                ],
              );

              if (needsScroll) {
                return Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Expanded(
                      child: SingleChildScrollView(
                        padding: const EdgeInsets.fromLTRB(20, 12, 20, 12),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            _buildTopBar(watchStatus),
                            const SizedBox(height: 18),
                            const Text(
                              'Workout Monitoring',
                              textAlign: TextAlign.center,
                              style: TextStyle(
                                color: _WorkoutHudTokens.primaryText,
                                fontSize: 24,
                                fontWeight: FontWeight.w600,
                                letterSpacing: -0.2,
                              ),
                            ),
                            const SizedBox(height: 4),
                            const Text(
                              'Workout in progress',
                              key: Key('workout_in_progress_label'),
                              textAlign: TextAlign.center,
                              style: TextStyle(
                                color: _WorkoutHudTokens.secondaryText,
                                fontSize: 12.5,
                                fontWeight: FontWeight.w500,
                                letterSpacing: 0.3,
                              ),
                            ),
                            const SizedBox(height: 12),
                            _buildTimerSection(elapsed, workoutStart),
                            const SizedBox(height: 16),
                            if (isSimulatedWorkout) _buildSimulatedBanners(),
                            if (!isServerConfirmed && !isSimulatedWorkout)
                              _buildPendingSyncBanner(vitalsService, pendingMode2),
                            SizedBox(
                              height: 240,
                              child: _buildHeartRateCard(
                                headerLabel: hrHeaderLabel,
                                displayedHr: displayedHrText,
                                series: series,
                                watchStatus: watchStatus,
                                workoutStart: workoutStart,
                              ),
                            ),
                            const SizedBox(height: 12),
                            _buildStatsRow(series),
                            if (_isDebugToolsEnabled) ...[
                              const SizedBox(height: 16),
                              _buildDebugToolsSection(context, vitalsService),
                            ],
                          ],
                        ),
                      ),
                    ),
                    Padding(
                      padding: const EdgeInsets.fromLTRB(20, 8, 20, 14),
                      child: footer,
                    ),
                  ],
                );
              }

              return Padding(
                padding: const EdgeInsets.fromLTRB(20, 12, 20, 16),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    // 1. Top Header Bar (AEGIS // TELEMETRY + compact status pill, NO back arrow)
                    _buildTopBar(watchStatus),
                    const SizedBox(height: 18),

                    // 2. Title + Workout in progress indicator
                    const Text(
                      'Workout Monitoring',
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        color: _WorkoutHudTokens.primaryText,
                        fontSize: 24,
                        fontWeight: FontWeight.w600,
                        letterSpacing: -0.2,
                      ),
                    ),
                    const SizedBox(height: 4),
                    const Text(
                      'Workout in progress',
                      key: Key('workout_in_progress_label'),
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        color: _WorkoutHudTokens.secondaryText,
                        fontSize: 12.5,
                        fontWeight: FontWeight.w500,
                        letterSpacing: 0.3,
                      ),
                    ),
                    const SizedBox(height: 12),

                    // 3. Elapsed Timer with soft radial cyan glow
                    _buildTimerSection(elapsed, workoutStart),
                    const SizedBox(height: 16),

                    // Optional operational banners (strictly hidden during clean confirmed workouts)
                    if (isSimulatedWorkout) _buildSimulatedBanners(),
                    if (!isServerConfirmed && !isSimulatedWorkout)
                      _buildPendingSyncBanner(vitalsService, pendingMode2),

                    // 4. Adaptive Heart Rate & Real Telemetry Graph Card
                    Expanded(
                      child: _buildHeartRateCard(
                        headerLabel: hrHeaderLabel,
                        displayedHr: displayedHrText,
                        series: series,
                        watchStatus: watchStatus,
                        workoutStart: workoutStart,
                      ),
                    ),
                    const SizedBox(height: 12),

                    // 5. Three Equal Stat Cards: MIN | AVG | MAX
                    _buildStatsRow(series),
                    const SizedBox(height: 18),

                    // 6. Primary Bottom CTA: FINISH WORKOUT
                    footer,
                  ],
                ),
              );
            },
          ),
        ),
      ),
    );
  }

  Widget _buildTopBar(WorkoutWatchStatusSnapshot status) {
    final bool isLive = status.status == WorkoutWatchLinkStatus.live;
    final Color dotColor =
        isLive ? _WorkoutHudTokens.connected : _WorkoutHudTokens.warning;

    return Row(
      mainAxisAlignment: MainAxisAlignment.spaceBetween,
      crossAxisAlignment: CrossAxisAlignment.center,
      children: [
        const Flexible(
          child: Text(
            'AEGIS // TELEMETRY',
            overflow: TextOverflow.ellipsis,
            style: TextStyle(
              fontFamily: 'monospace',
              color: _WorkoutHudTokens.secondaryCyan,
              fontSize: 11,
              fontWeight: FontWeight.w600,
              letterSpacing: 1.4,
            ),
          ),
        ),
        const SizedBox(width: 10),
        Container(
          key: const Key('workout_watch_status_pill'),
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
          decoration: BoxDecoration(
            color: _WorkoutHudTokens.cardSurface,
            borderRadius: BorderRadius.circular(999),
            border: Border.all(color: _WorkoutHudTokens.border, width: 1),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Container(
                width: 6.5,
                height: 6.5,
                decoration: BoxDecoration(
                  color: dotColor,
                  shape: BoxShape.circle,
                  boxShadow: [
                    BoxShadow(
                      color: dotColor.withValues(alpha: 0.65),
                      blurRadius: 6,
                    ),
                  ],
                ),
              ),
              const SizedBox(width: 6),
              Text(
                status.label,
                style: const TextStyle(
                  color: _WorkoutHudTokens.primaryText,
                  fontSize: 10.5,
                  fontWeight: FontWeight.w600,
                  letterSpacing: 0.7,
                ),
              ),
            ],
          ),
        ),
      ],
    );
  }

  Widget _buildTimerSection(Duration elapsed, DateTime workoutStart) {
    return Stack(
      alignment: Alignment.center,
      children: [
        // Subtle radial cyan ambient glow behind elapsed timer
        Positioned.fill(
          child: IgnorePointer(
            child: DecoratedBox(
              decoration: BoxDecoration(
                gradient: RadialGradient(
                  radius: 0.95,
                  colors: [
                    _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.14),
                    _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.04),
                    Colors.transparent,
                  ],
                  stops: const [0.0, 0.45, 1.0],
                ),
              ),
            ),
          ),
        ),
        Padding(
          padding: const EdgeInsets.symmetric(vertical: 6),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Text(
                'ELAPSED TIME',
                style: TextStyle(
                  color: _WorkoutHudTokens.secondaryText,
                  fontSize: 11,
                  fontWeight: FontWeight.w600,
                  letterSpacing: 1.3,
                ),
              ),
              const SizedBox(height: 4),
              FittedBox(
                fit: BoxFit.scaleDown,
                child: Text(
                  _formatDuration(elapsed),
                  key: const Key('workout_elapsed_timer'),
                  style: const TextStyle(
                    color: _WorkoutHudTokens.primaryText,
                    fontSize: 46,
                    fontWeight: FontWeight.bold,
                    height: 1.06,
                    letterSpacing: 1.2,
                    fontFeatures: [ui.FontFeature.tabularFigures()],
                  ),
                ),
              ),
              const SizedBox(height: 4),
              Text(
                'Detected at ${_formatHm(workoutStart)}',
                key: const Key('workout_detected_at_label'),
                style: const TextStyle(
                  color: _WorkoutHudTokens.secondaryText,
                  fontSize: 13,
                  fontWeight: FontWeight.w400,
                ),
              ),
            ],
          ),
        ),
      ],
    );
  }

  Widget _buildHeartRateCard({
    required String headerLabel,
    required String displayedHr,
    required WorkoutTelemetrySeries series,
    required WorkoutWatchStatusSnapshot watchStatus,
    required DateTime workoutStart,
  }) {
    final bool isLive = watchStatus.isCurrentHrFresh && displayedHr != '--';
    final bool hasDisplayedHr = displayedHr != '--';
    final Color hrAccent =
        isLive ? _WorkoutHudTokens.primaryAccent : _WorkoutHudTokens.secondaryText;

    return Container(
      key: const Key('workout_heart_rate_card'),
      decoration: BoxDecoration(
        color: _WorkoutHudTokens.cardSurface,
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: _WorkoutHudTokens.border, width: 1),
        boxShadow: [
          BoxShadow(
            color: _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.06),
            blurRadius: 18,
            offset: const Offset(0, -2),
          ),
        ],
      ),
      child: ClipRRect(
        borderRadius: BorderRadius.circular(15),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            // Soft cyan top border highlight
            Container(
              height: 1.5,
              decoration: BoxDecoration(
                gradient: LinearGradient(
                  colors: [
                    _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.08),
                    _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.55),
                    _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.08),
                  ],
                ),
              ),
            ),
            Expanded(
              child: Padding(
                padding: const EdgeInsets.all(16),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Row(
                      mainAxisAlignment: MainAxisAlignment.spaceBetween,
                      crossAxisAlignment: CrossAxisAlignment.center,
                      children: [
                        Flexible(
                          child: Text(
                            headerLabel,
                            key: const Key('workout_hr_header_label'),
                            overflow: TextOverflow.ellipsis,
                            style: TextStyle(
                              color: (isLive || series.isEmpty)
                                  ? _WorkoutHudTokens.secondaryText
                                  : _WorkoutHudTokens.warning,
                              fontSize: 11,
                              fontWeight: FontWeight.w600,
                              letterSpacing: 1.1,
                            ),
                          ),
                        ),
                        SizedBox(
                          width: 24,
                          height: 22,
                          child: CustomPaint(
                            painter: _HeartEcgIconPainter(
                              color: (isLive || series.isEmpty)
                                  ? _WorkoutHudTokens.primaryAccent
                                  : _WorkoutHudTokens.warning,
                              cutoutColor: _WorkoutHudTokens.cardSurface,
                            ),
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 6),
                    Row(
                      crossAxisAlignment: CrossAxisAlignment.baseline,
                      textBaseline: TextBaseline.alphabetic,
                      children: [
                        Text(
                          displayedHr,
                          key: const Key('workout_current_hr_value'),
                          style: TextStyle(
                            color: hasDisplayedHr
                                ? hrAccent
                                : _WorkoutHudTokens.secondaryText,
                            fontSize: 38,
                            fontWeight: FontWeight.bold,
                            height: 1.0,
                            fontFeatures: const [ui.FontFeature.tabularFigures()],
                          ),
                        ),
                        const SizedBox(width: 6),
                        Text(
                          'BPM',
                          style: TextStyle(
                            color: hasDisplayedHr
                                ? _WorkoutHudTokens.secondaryCyan
                                : _WorkoutHudTokens.secondaryText,
                            fontSize: 15,
                            fontWeight: FontWeight.w600,
                            letterSpacing: 0.6,
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 12),
                    Expanded(
                      child: WorkoutTelemetryChart(
                        key: const Key('workout_telemetry_chart'),
                        series: series,
                        highlightLatestAsLive: isLive,
                        fallbackStartLocal: workoutStart,
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildStatsRow(WorkoutTelemetrySeries series) {
    return Row(
      children: [
        Expanded(
          child: _buildStatCard(
            key: const Key('workout_stat_min'),
            label: 'MIN',
            value: series.minBpm?.toString() ?? '--',
          ),
        ),
        const SizedBox(width: 10),
        Expanded(
          child: _buildStatCard(
            key: const Key('workout_stat_avg'),
            label: 'AVG',
            value: series.avgBpm?.toString() ?? '--',
          ),
        ),
        const SizedBox(width: 10),
        Expanded(
          child: _buildStatCard(
            key: const Key('workout_stat_max'),
            label: 'MAX',
            value: series.maxBpm?.toString() ?? '--',
          ),
        ),
      ],
    );
  }

  Widget _buildStatCard({
    required Key key,
    required String label,
    required String value,
  }) {
    return Container(
      key: key,
      padding: const EdgeInsets.symmetric(vertical: 12, horizontal: 10),
      decoration: BoxDecoration(
        color: _WorkoutHudTokens.cardSurface,
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: _WorkoutHudTokens.border, width: 1),
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          Text(
            label,
            style: const TextStyle(
              color: _WorkoutHudTokens.secondaryText,
              fontSize: 11,
              fontWeight: FontWeight.w600,
              letterSpacing: 1.0,
            ),
          ),
          const SizedBox(height: 4),
          FittedBox(
            fit: BoxFit.scaleDown,
            child: Text(
              value,
              style: const TextStyle(
                color: _WorkoutHudTokens.primaryText,
                fontSize: 23,
                fontWeight: FontWeight.bold,
                height: 1.1,
                fontFeatures: [ui.FontFeature.tabularFigures()],
              ),
            ),
          ),
          const SizedBox(height: 2),
          const Text(
            'BPM',
            style: TextStyle(
              color: _WorkoutHudTokens.secondaryText,
              fontSize: 11,
              fontWeight: FontWeight.w500,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildFinishButton(VitalsMonitorService vitalsService) {
    return Container(
      height: 52,
      decoration: BoxDecoration(
        borderRadius: BorderRadius.circular(26),
        boxShadow: [
          BoxShadow(
            color: _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.32),
            blurRadius: 18,
            offset: const Offset(0, 4),
          ),
        ],
      ),
      child: ElevatedButton(
        key: const Key('workout_finish_button'),
        style: ElevatedButton.styleFrom(
          backgroundColor: _WorkoutHudTokens.primaryAccent,
          foregroundColor: _WorkoutHudTokens.background,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(26),
          ),
          elevation: 0,
        ),
        onPressed: () => _confirmAndFinishWorkout(vitalsService),
        child: const Text(
          'FINISH WORKOUT',
          style: TextStyle(
            fontSize: 15,
            fontWeight: FontWeight.bold,
            letterSpacing: 1.1,
          ),
        ),
      ),
    );
  }

  Widget _buildSimulatedBanners() {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Center(
          child: Container(
            key: const Key('workout_simulated_badge'),
            padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 3),
            margin: const EdgeInsets.only(bottom: 6),
            decoration: BoxDecoration(
              color: _WorkoutHudTokens.warning.withValues(alpha: 0.14),
              borderRadius: BorderRadius.circular(10),
              border: Border.all(
                color: _WorkoutHudTokens.warning.withValues(alpha: 0.5),
              ),
            ),
            child: const Text(
              'SIMULATED MEASUREMENT',
              style: TextStyle(
                fontFamily: 'monospace',
                color: _WorkoutHudTokens.warning,
                fontSize: 10,
                fontWeight: FontWeight.bold,
                letterSpacing: 0.8,
              ),
            ),
          ),
        ),
        Container(
          key: const Key('workout_simulated_local_only_banner'),
          margin: const EdgeInsets.only(bottom: 10),
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
          decoration: BoxDecoration(
            color: _WorkoutHudTokens.warning.withValues(alpha: 0.10),
            borderRadius: BorderRadius.circular(12),
            border: Border.all(
              color: _WorkoutHudTokens.warning.withValues(alpha: 0.4),
            ),
          ),
          child: const Text(
            'Simulated local workout: clinical Mode 2 AI and server workout-finish are disabled.',
            textAlign: TextAlign.center,
            style: TextStyle(color: _WorkoutHudTokens.warning, fontSize: 12),
          ),
        ),
      ],
    );
  }

  Widget _buildPendingSyncBanner(
    VitalsMonitorService vitalsService,
    PendingMode2ResponseOperation? pendingMode2,
  ) {
    return Container(
      key: const Key('workout_server_sync_pending_banner'),
      margin: const EdgeInsets.only(bottom: 10),
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      decoration: BoxDecoration(
        color: _WorkoutHudTokens.warning.withValues(alpha: 0.12),
        borderRadius: BorderRadius.circular(12),
        border: Border.all(
          color: _WorkoutHudTokens.warning.withValues(alpha: 0.45),
        ),
      ),
      child: Row(
        children: [
          const Icon(
            Icons.sync_problem_rounded,
            color: _WorkoutHudTokens.warning,
            size: 18,
          ),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              vitalsService.isSubmittingMode2Response
                  ? 'Confirming workout with AEGIS server...'
                  : (pendingMode2?.lastError ??
                      'Awaiting server confirmation. Local heart rate recording continues.'),
              style: const TextStyle(color: _WorkoutHudTokens.warning, fontSize: 12),
            ),
          ),
          if (pendingMode2 != null &&
              pendingMode2.isRetryable &&
              !vitalsService.isSubmittingMode2Response)
            TextButton(
              key: const Key('workout_retry_mode2_btn'),
              onPressed: () {
                final apiClient = Provider.of<AegisApiClient?>(context, listen: false);
                final syncQueue = Provider.of<VitalsSyncQueue?>(context, listen: false);
                unawaited(vitalsService.retryPendingMode2Response(
                  apiClient: apiClient,
                  syncQueue: syncQueue,
                ));
              },
              child: const Text(
                'RETRY',
                style: TextStyle(
                  color: _WorkoutHudTokens.warning,
                  fontWeight: FontWeight.bold,
                  fontSize: 12,
                ),
              ),
            ),
        ],
      ),
    );
  }

  Widget _buildDebugToolsSection(
    BuildContext context,
    VitalsMonitorService vitalsService,
  ) {
    return Container(
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: _WorkoutHudTokens.cardSurface,
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: _WorkoutHudTokens.border),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Text(
            'DEBUG TELEMETRY SIMULATION',
            key: Key('workout_debug_pulse_sim_section'),
            style: TextStyle(
              fontFamily: 'monospace',
              color: _WorkoutHudTokens.secondaryCyan,
              fontSize: 11,
              fontWeight: FontWeight.bold,
              letterSpacing: 1.0,
            ),
          ),
          const SizedBox(height: 8),
          Wrap(
            spacing: 8,
            runSpacing: 6,
            children: [
              _buildPulseChip(context, vitalsService, 135),
              _buildPulseChip(context, vitalsService, 142),
              _buildPulseChip(context, vitalsService, 150),
              _buildPulseChip(context, vitalsService, 85),
              _buildPulseChip(context, vitalsService, 0, isDanger: true),
            ],
          ),
          const SizedBox(height: 10),
          Row(
            children: [
              Expanded(
                child: SizedBox(
                  height: 38,
                  child: TextField(
                    key: const Key('workout_debug_custom_pulse_input'),
                    controller: _customPulseController,
                    keyboardType: TextInputType.number,
                    style: const TextStyle(color: Colors.white, fontSize: 13),
                    decoration: InputDecoration(
                      hintText: 'Custom BPM...',
                      hintStyle: const TextStyle(color: Colors.white38, fontSize: 12),
                      filled: true,
                      fillColor: _WorkoutHudTokens.background,
                      contentPadding:
                          const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
                      border: OutlineInputBorder(
                        borderRadius: BorderRadius.circular(8),
                        borderSide: const BorderSide(color: _WorkoutHudTokens.border),
                      ),
                    ),
                  ),
                ),
              ),
              const SizedBox(width: 8),
              SizedBox(
                height: 38,
                child: ElevatedButton(
                  key: const Key('workout_debug_custom_pulse_ok_btn'),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: _WorkoutHudTokens.primaryAccent.withValues(alpha: 0.18),
                    foregroundColor: _WorkoutHudTokens.primaryAccent,
                    side: const BorderSide(color: _WorkoutHudTokens.primaryAccent),
                    padding: const EdgeInsets.symmetric(horizontal: 12),
                    elevation: 0,
                  ),
                  onPressed: () {
                    if (!_isDebugToolsEnabled) return;
                    final val = int.tryParse(_customPulseController.text.trim());
                    if (val != null) {
                      final healthProvider =
                          Provider.of<HealthDataProvider?>(context, listen: false);
                      if (healthProvider != null) {
                        healthProvider.dispatchManualInput(pulse: val, isSimulated: true);
                      } else {
                        vitalsService.onNewPulseRead(
                          val,
                          source: 'manual_input',
                          isSimulated: true,
                        );
                      }
                      _customPulseController.clear();
                    }
                  },
                  child: const Text('OK', style: TextStyle(fontWeight: FontWeight.bold)),
                ),
              ),
            ],
          ),
          const SizedBox(height: 12),
          Container(
            key: const Key('workout_debug_time_panel_container'),
            padding: const EdgeInsets.all(10),
            decoration: BoxDecoration(
              color: _WorkoutHudTokens.background,
              borderRadius: BorderRadius.circular(12),
              border: Border.all(color: _WorkoutHudTokens.border),
            ),
            child: DebugTimePanel(
              debugToolsEnabledOverride: widget.debugToolsEnabledOverride,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildPulseChip(
    BuildContext context,
    VitalsMonitorService service,
    int bpm, {
    bool isDanger = false,
  }) {
    final Color chipColor =
        isDanger ? _WorkoutHudTokens.warning : _WorkoutHudTokens.primaryAccent;
    return InkWell(
      key: Key('workout_debug_pulse_chip_$bpm'),
      onTap: () {
        if (!_isDebugToolsEnabled) return;
        final healthProvider = Provider.of<HealthDataProvider?>(context, listen: false);
        if (healthProvider != null) {
          healthProvider.dispatchTestChip(pulse: bpm);
        } else {
          service.onNewPulseRead(bpm, source: 'test_chip', isSimulated: true);
        }
      },
      borderRadius: BorderRadius.circular(8),
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
        decoration: BoxDecoration(
          color: chipColor.withValues(alpha: 0.14),
          borderRadius: BorderRadius.circular(8),
          border: Border.all(color: chipColor.withValues(alpha: 0.5)),
        ),
        child: Text(
          '$bpm bpm',
          style: TextStyle(
            color: chipColor,
            fontSize: 12,
            fontWeight: FontWeight.bold,
          ),
        ),
      ),
    );
  }
}

/// Crisp heart silhouette with internal ECG pulse waveform matching `training.jpg`.
class _HeartEcgIconPainter extends CustomPainter {
  final Color color;
  final Color cutoutColor;

  const _HeartEcgIconPainter({
    required this.color,
    required this.cutoutColor,
  });

  @override
  void paint(Canvas canvas, Size size) {
    final double w = size.width;
    final double h = size.height;

    final Path heart = Path()
      ..moveTo(w * 0.50, h * 0.92)
      ..cubicTo(w * 0.14, h * 0.66, w * 0.02, h * 0.44, w * 0.05, h * 0.27)
      ..cubicTo(w * 0.08, h * 0.08, w * 0.32, h * 0.02, w * 0.50, h * 0.22)
      ..cubicTo(w * 0.68, h * 0.02, w * 0.92, h * 0.08, w * 0.95, h * 0.27)
      ..cubicTo(w * 0.98, h * 0.44, w * 0.86, h * 0.66, w * 0.50, h * 0.92)
      ..close();

    // Subtle outer glow
    canvas.drawPath(
      heart,
      Paint()
        ..color = color.withValues(alpha: 0.42)
        ..maskFilter = const MaskFilter.blur(BlurStyle.normal, 5.0),
    );
    // Solid heart fill
    canvas.drawPath(heart, Paint()..color = color);

    // Internal ECG pulse zigzag cutout
    final Path ecg = Path()
      ..moveTo(w * 0.08, h * 0.48)
      ..lineTo(w * 0.28, h * 0.48)
      ..lineTo(w * 0.37, h * 0.27)
      ..lineTo(w * 0.49, h * 0.66)
      ..lineTo(w * 0.60, h * 0.38)
      ..lineTo(w * 0.69, h * 0.48)
      ..lineTo(w * 0.92, h * 0.48);

    canvas.drawPath(
      ecg,
      Paint()
        ..color = cutoutColor
        ..style = PaintingStyle.stroke
        ..strokeWidth = 1.85
        ..strokeCap = StrokeCap.round
        ..strokeJoin = StrokeJoin.round,
    );
  }

  @override
  bool shouldRepaint(covariant _HeartEcgIconPainter oldDelegate) =>
      oldDelegate.color != color || oldDelegate.cutoutColor != cutoutColor;
}
