import 'dart:math' as math;
import 'dart:ui';

import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../services/api/aegis_api_client.dart';
import '../services/sync/vitals_sync_queue.dart';
import '../services/vitals_monitor_service.dart';
import '../screens/curator_chat_screen.dart';
import 'emergency_medical_modal.dart';

/// Approved AEGIS Live Telemetry Alert visual tokens (Workout Confirmation — no red).
abstract final class _TelemetryHudTokens {
  static const Color background = Color(0xFF080B10);
  static const Color cardSurface = Color(0xFF0E131A);
  static const Color inputSurface = Color(0xFF11161F);
  static const Color border = Color(0xFF222B38);
  static const Color alertAccent = Color(0xFFF5A623);
  static const Color positiveAction = Color(0xFF2CE8F5);
  static const Color primaryText = Colors.white;
  static const Color secondaryText = Color(0xFF94A3B8);
}

class VitalsActivityCheckModal extends StatefulWidget {
  const VitalsActivityCheckModal({super.key});

  /// Static method for opening the centered Live Telemetry Alert HUD.
  static Future<void> show(BuildContext context) {
    return showGeneralDialog<void>(
      context: context,
      useRootNavigator: false,
      barrierDismissible: false,
      barrierLabel: 'AEGIS Live Telemetry Alert',
      barrierColor: Colors.transparent,
      transitionDuration: const Duration(milliseconds: 260),
      pageBuilder: (dialogContext, animation, secondaryAnimation) {
        return const VitalsActivityCheckModal();
      },
      transitionBuilder: (dialogContext, animation, secondaryAnimation, child) {
        final CurvedAnimation curved = CurvedAnimation(
          parent: animation,
          curve: Curves.easeOutCubic,
          reverseCurve: Curves.easeInCubic,
        );
        final double progress = curved.value.clamp(0.0, 1.0);
        final double blurSigma = 18.0 * progress;
        return Stack(
          fit: StackFit.expand,
          children: [
            BackdropFilter(
              filter: ImageFilter.blur(sigmaX: blurSigma, sigmaY: blurSigma),
              child: ColoredBox(
                color: _TelemetryHudTokens.background.withValues(alpha: 0.62 * progress),
              ),
            ),
            Center(
              child: ClipRect(
                child: Align(
                  alignment: Alignment.center,
                  heightFactor: progress,
                  child: child,
                ),
              ),
            ),
          ],
        );
      },
    );
  }

  @override
  State<VitalsActivityCheckModal> createState() => _VitalsActivityCheckModalState();
}

class _VitalsActivityCheckModalState extends State<VitalsActivityCheckModal> {
  VitalsMonitorService? _vitalsService;
  int? _boundEpoch;
  String? _boundPatientId;
  String? _boundRequestId;
  bool _isClosingOnSwitch = false;
  bool _isSubmitting = false;
  String? _errorMessage;
  bool _canRetry = false;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final service = Provider.of<VitalsMonitorService>(context, listen: false);
    if (!identical(_vitalsService, service)) {
      _vitalsService?.removeListener(_onVitalsChanged);
      _vitalsService = service;
      _boundEpoch ??= service.sessionEpoch;
      _boundPatientId ??= service.activePatientId;
      _boundRequestId ??= service.activeWorkoutConfirmationRequestId;
      _vitalsService!.addListener(_onVitalsChanged);
    }
  }

  void _onVitalsChanged() {
    final service = _vitalsService;
    if (!mounted || service == null || _isClosingOnSwitch) return;
    _boundRequestId ??= service.activeWorkoutConfirmationRequestId;
    final bool patientSwitched =
        (_boundEpoch != null && service.sessionEpoch != _boundEpoch) ||
        (_boundPatientId != null && service.activePatientId != _boundPatientId);
    // S4-C & Part 2: Also close the HUD automatically when YES/NO was already
    // resolved externally on Android notification or Wear OS notification.
    final bool resolvedExternally = !_isSubmitting &&
        !service.isAwaitingWorkoutConfirmation;
    if (patientSwitched || resolvedExternally) {
      _isClosingOnSwitch = true;
      final NavigatorState parentNavigator = Navigator.of(context, rootNavigator: false);
      final ModalRoute<dynamic>? modalRoute = ModalRoute.of(context);
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) {
          _safelyCloseSheet(parentNavigator, modalRoute);
        } else if (parentNavigator.mounted && modalRoute != null && modalRoute.isActive) {
          parentNavigator.removeRoute(modalRoute);
        }
      });
    }
  }

  @override
  void dispose() {
    _vitalsService?.removeListener(_onVitalsChanged);
    super.dispose();
  }

  bool _isSessionFenceIntact(VitalsMonitorService service, int epoch, String? patientId) {
    return service.sessionEpoch == epoch && service.activePatientId == patientId;
  }

  void _safelyCloseSheet(NavigatorState parentNavigator, ModalRoute<dynamic>? modalRoute) {
    if (!mounted || modalRoute == null || !modalRoute.isActive) return;
    if (modalRoute.isCurrent && parentNavigator.canPop()) {
      parentNavigator.pop();
    } else if (parentNavigator.mounted && modalRoute.isActive) {
      parentNavigator.removeRoute(modalRoute);
    }
  }

  Future<void> _submitResponse({required bool isActivity, bool isRetry = false}) async {
    if (_isSubmitting) return;

    final vitalsService = Provider.of<VitalsMonitorService>(context, listen: false);
    final apiClient = Provider.of<AegisApiClient?>(context, listen: false);
    final syncQueue = Provider.of<VitalsSyncQueue?>(context, listen: false);

    final int capturedEpoch = _boundEpoch ?? vitalsService.sessionEpoch;
    final String? capturedPatientId = _boundPatientId ?? vitalsService.activePatientId;
    final NavigatorState parentNavigator = Navigator.of(context, rootNavigator: false);
    final NavigatorState rootNavigator = Navigator.of(context, rootNavigator: true);
    final ModalRoute<dynamic>? modalRoute = ModalRoute.of(context);

    if (!_isSessionFenceIntact(vitalsService, capturedEpoch, capturedPatientId)) {
      _safelyCloseSheet(parentNavigator, modalRoute);
      return;
    }

    // Step 2/3 & Part 2 guard: if the workout confirmation was already resolved externally
    // (on Watch or Android notification), close this HUD without sending a duplicate/conflicting POST.
    if (!isRetry && !vitalsService.isAwaitingWorkoutConfirmation) {
      _safelyCloseSheet(parentNavigator, modalRoute);
      return;
    }

    setState(() {
      _isSubmitting = true;
      _errorMessage = null;
      _canRetry = false;
    });

    final Mode2ActivityResponseResult result = isRetry
        ? await vitalsService.retryPendingMode2Response(
            apiClient: apiClient,
            syncQueue: syncQueue,
          )
        : await vitalsService.handleUserActivityResponse(
            isActivity: isActivity,
            apiClient: apiClient,
            syncQueue: syncQueue,
            explicitRequestId: _boundRequestId,
          );

    // Fence check AFTER async server call: strictly discard any navigation/UI if patient switched
    if (result.discardedDueToSessionSwitch ||
        !_isSessionFenceIntact(vitalsService, capturedEpoch, capturedPatientId)) {
      _safelyCloseSheet(parentNavigator, modalRoute);
      return;
    }

    if (result.isWorkout) {
      // If server rejected with conflict or validation error before workout started, show inline error
      if ((result.isConflictBlocked || result.isValidationRejected) &&
          vitalsService.currentState != AlertState.workoutActive) {
        if (mounted) {
          setState(() {
            _isSubmitting = false;
            _errorMessage = result.errorMessage ?? 'Unable to confirm workout response.';
            _canRetry = false;
          });
        }
        return;
      }

      // Local workout is active (either server-confirmed or pending sync); safely close bottom sheet.
      _safelyCloseSheet(parentNavigator, modalRoute);

      // Explicitly present emergency modal on the mounted root navigator so it is NOT lost when sheet closes
      // Strictly never show EmergencyMedicalModal for simulated/test measurements (C3-C1.2)
      if (result.emergencyTrigger &&
          !result.isSimulatedBlocked &&
          rootNavigator.mounted &&
          _isSessionFenceIntact(vitalsService, capturedEpoch, capturedPatientId)) {
        vitalsService.acknowledgePendingEmergencyTrigger();
        EmergencyMedicalModal.show(rootNavigator.context);
      }
      return;
    }

    // "No, I'm at rest" flow
    if (result.succeeded) {
      _safelyCloseSheet(parentNavigator, modalRoute);

      // Safe navigation via captured parent NavigatorState (NEVER unmounted bottom sheet context!)
      if (parentNavigator.mounted &&
          _isSessionFenceIntact(vitalsService, capturedEpoch, capturedPatientId)) {
        final String? emergencyChatId = result.episode?.resolvedEmergencyChatId;
        parentNavigator.push(
          MaterialPageRoute(
            builder: (_) => CuratorChatScreen(
              initialEmergencyTrigger: result.emergencyTrigger,
              initialChatId: emergencyChatId,
            ),
          ),
        );
      } else if (result.emergencyTrigger &&
          rootNavigator.mounted &&
          _isSessionFenceIntact(vitalsService, capturedEpoch, capturedPatientId)) {
        vitalsService.acknowledgePendingEmergencyTrigger();
        EmergencyMedicalModal.show(rootNavigator.context);
      }
      return;
    }

    // Server error / pending state for "No, I'm at rest"
    if (mounted) {
      setState(() {
        _isSubmitting = false;
        _errorMessage =
            result.errorMessage ?? 'Unable to reach server. Your response is saved for safe retry.';
        _canRetry = result.isPending &&
            !result.isConflictBlocked &&
            !result.isValidationRejected;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final vitalsService = context.watch<VitalsMonitorService>();
    final currentEvent = vitalsService.activeConfirmationEvent;
    final currentPulse = currentEvent?.currentPulse ?? 100;
    final isSimulated = currentEvent?.isProvenanceSimulated == true;
    final pendingOp = vitalsService.pendingMode2ResponseOperation;
    final bool buttonsDisabled = _isSubmitting || vitalsService.isSubmittingMode2Response;

    final Size screenSize = MediaQuery.sizeOf(context);
    final double hudWidth = math.min(
      screenSize.width * 0.90,
      math.max(0.0, screenSize.width - 36.0),
    );

    return PopScope(
      canPop: false,
      child: Material(
        type: MaterialType.transparency,
        child: ConstrainedBox(
          constraints: BoxConstraints(
            maxWidth: hudWidth,
            minWidth: hudWidth,
            maxHeight: screenSize.height * 0.88,
          ),
          child: Container(
            decoration: BoxDecoration(
              color: _TelemetryHudTokens.background.withValues(alpha: 0.86),
              borderRadius: BorderRadius.circular(18),
              border: Border.all(
                color: _TelemetryHudTokens.border,
                width: 1.0,
              ),
              boxShadow: [
                BoxShadow(
                  color: Colors.black.withValues(alpha: 0.55),
                  blurRadius: 28,
                  offset: const Offset(0, 12),
                ),
                BoxShadow(
                  color: _TelemetryHudTokens.alertAccent.withValues(alpha: 0.14),
                  blurRadius: 20,
                  spreadRadius: 0,
                ),
              ],
            ),
            child: ClipRRect(
              borderRadius: BorderRadius.circular(17),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  // Top 2 dp amber glow line
                  Container(
                    height: 2,
                    decoration: BoxDecoration(
                      color: _TelemetryHudTokens.alertAccent,
                      boxShadow: [
                        BoxShadow(
                          color: _TelemetryHudTokens.alertAccent.withValues(alpha: 0.78),
                          blurRadius: 12,
                          spreadRadius: 1,
                        ),
                      ],
                    ),
                  ),

                  Flexible(
                    child: SingleChildScrollView(
                      padding: const EdgeInsets.fromLTRB(22, 20, 22, 22),
                      child: Column(
                        mainAxisSize: MainAxisSize.min,
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          // Monospace telemetry alert tag
                          const Text(
                            'AEGIS // TELEMETRY ALERT',
                            textAlign: TextAlign.center,
                            style: TextStyle(
                              fontFamily: 'monospace',
                              fontSize: 11,
                              fontWeight: FontWeight.w600,
                              letterSpacing: 1.4,
                              color: _TelemetryHudTokens.alertAccent,
                            ),
                          ),
                          const SizedBox(height: 8),

                          // Primary title
                          const Text(
                            'Heart Rate Spike',
                            textAlign: TextAlign.center,
                            style: TextStyle(
                              fontSize: 22,
                              fontWeight: FontWeight.w600,
                              color: _TelemetryHudTokens.primaryText,
                              letterSpacing: -0.2,
                            ),
                          ),
                          const SizedBox(height: 16),

                          // Structural divider
                          Container(
                            height: 1,
                            color: _TelemetryHudTokens.border,
                          ),
                          const SizedBox(height: 18),

                          if (isSimulated) ...[
                            Center(
                              child: Container(
                                key: const Key('mode2_simulated_badge'),
                                padding: const EdgeInsets.symmetric(
                                  horizontal: 10,
                                  vertical: 4,
                                ),
                                margin: const EdgeInsets.only(bottom: 12),
                                decoration: BoxDecoration(
                                  color: _TelemetryHudTokens.alertAccent.withValues(alpha: 0.14),
                                  borderRadius: BorderRadius.circular(12),
                                  border: Border.all(
                                    color: _TelemetryHudTokens.alertAccent.withValues(alpha: 0.55),
                                  ),
                                ),
                                child: const Text(
                                  'SIMULATED MEASUREMENT (TEST ONLY)',
                                  style: TextStyle(
                                    fontFamily: 'monospace',
                                    color: _TelemetryHudTokens.alertAccent,
                                    fontSize: 10,
                                    fontWeight: FontWeight.w600,
                                    letterSpacing: 0.8,
                                  ),
                                ),
                              ),
                            ),
                          ],

                          // Measurement card (#0E131A, radius 12 dp, padding 16 x 20 dp)
                          Container(
                            padding: const EdgeInsets.symmetric(
                              vertical: 16,
                              horizontal: 20,
                            ),
                            decoration: BoxDecoration(
                              color: _TelemetryHudTokens.cardSurface,
                              borderRadius: BorderRadius.circular(12),
                              border: Border.all(
                                color: _TelemetryHudTokens.border,
                                width: 1,
                              ),
                            ),
                            child: Row(
                              mainAxisAlignment: MainAxisAlignment.center,
                              crossAxisAlignment: CrossAxisAlignment.center,
                              children: [
                                const Icon(
                                  Icons.favorite_rounded,
                                  color: _TelemetryHudTokens.alertAccent,
                                  size: 28,
                                ),
                                const SizedBox(width: 14),
                                Row(
                                  mainAxisSize: MainAxisSize.min,
                                  crossAxisAlignment: CrossAxisAlignment.baseline,
                                  textBaseline: TextBaseline.alphabetic,
                                  children: [
                                    Text(
                                      '$currentPulse',
                                      style: const TextStyle(
                                        color: _TelemetryHudTokens.primaryText,
                                        fontSize: 32,
                                        fontWeight: FontWeight.bold,
                                        height: 1.0,
                                        fontFeatures: [FontFeature.tabularFigures()],
                                      ),
                                    ),
                                    const SizedBox(width: 8),
                                    const Text(
                                      'BPM',
                                      style: TextStyle(
                                        color: _TelemetryHudTokens.alertAccent,
                                        fontSize: 15,
                                        fontWeight: FontWeight.w600,
                                        letterSpacing: 0.8,
                                      ),
                                    ),
                                  ],
                                ),
                              ],
                            ),
                          ),
                          const SizedBox(height: 18),

                          // Prompt question
                          const Text(
                            'Are you exercising right now?',
                            textAlign: TextAlign.center,
                            style: TextStyle(
                              color: _TelemetryHudTokens.secondaryText,
                              fontSize: 15,
                              fontWeight: FontWeight.w500,
                            ),
                          ),

                          if (_errorMessage != null) ...[
                            const SizedBox(height: 14),
                            Container(
                              key: const Key('mode2_modal_error_banner'),
                              width: double.infinity,
                              padding: const EdgeInsets.all(12),
                              decoration: BoxDecoration(
                                color: _TelemetryHudTokens.inputSurface,
                                borderRadius: BorderRadius.circular(12),
                                border: Border.all(
                                  color: _TelemetryHudTokens.alertAccent.withValues(alpha: 0.55),
                                ),
                              ),
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.stretch,
                                children: [
                                  Text(
                                    _errorMessage!,
                                    style: const TextStyle(
                                      color: _TelemetryHudTokens.alertAccent,
                                      fontSize: 13,
                                    ),
                                  ),
                                  if (_canRetry &&
                                      (pendingOp == null || !pendingOp.isBlocked)) ...[
                                    const SizedBox(height: 10),
                                    ElevatedButton(
                                      key: const Key('mode2_modal_retry_btn'),
                                      style: ElevatedButton.styleFrom(
                                        backgroundColor: _TelemetryHudTokens.alertAccent,
                                        foregroundColor: _TelemetryHudTokens.background,
                                        shape: const StadiumBorder(),
                                        elevation: 0,
                                      ),
                                      onPressed: buttonsDisabled
                                          ? null
                                          : () => _submitResponse(
                                                isActivity: pendingOp?.isWorkout ?? false,
                                                isRetry: true,
                                              ),
                                      child: const Text(
                                        'Retry with same request',
                                        style: TextStyle(fontWeight: FontWeight.bold),
                                      ),
                                    ),
                                  ],
                                ],
                              ),
                            ),
                          ],

                          const SizedBox(height: 20),

                          // YES — cyan capsule, dark text, height 50 dp
                          SizedBox(
                            width: double.infinity,
                            height: 50,
                            child: ElevatedButton(
                              key: const Key('mode2_yes_button'),
                              style: ElevatedButton.styleFrom(
                                backgroundColor: _TelemetryHudTokens.positiveAction,
                                foregroundColor: _TelemetryHudTokens.background,
                                disabledBackgroundColor:
                                    _TelemetryHudTokens.positiveAction.withValues(alpha: 0.45),
                                disabledForegroundColor: _TelemetryHudTokens.background,
                                shape: const StadiumBorder(),
                                elevation: 0,
                              ),
                              onPressed: buttonsDisabled
                                  ? null
                                  : () => _submitResponse(isActivity: true),
                              child: buttonsDisabled
                                  ? const SizedBox(
                                      width: 20,
                                      height: 20,
                                      child: CircularProgressIndicator(
                                        strokeWidth: 2,
                                        color: _TelemetryHudTokens.background,
                                      ),
                                    )
                                  : const Text(
                                      'YES',
                                      style: TextStyle(
                                        fontSize: 15,
                                        fontWeight: FontWeight.w700,
                                        letterSpacing: 1.2,
                                      ),
                                    ),
                            ),
                          ),
                          const SizedBox(height: 12),

                          // NO — dark capsule, amber border, height 50 dp
                          SizedBox(
                            width: double.infinity,
                            height: 50,
                            child: OutlinedButton(
                              key: const Key('mode2_no_button'),
                              style: OutlinedButton.styleFrom(
                                backgroundColor: _TelemetryHudTokens.inputSurface,
                                foregroundColor: _TelemetryHudTokens.primaryText,
                                side: const BorderSide(
                                  color: _TelemetryHudTokens.alertAccent,
                                  width: 1.5,
                                ),
                                shape: const StadiumBorder(),
                              ),
                              onPressed: buttonsDisabled
                                  ? null
                                  : () => _submitResponse(isActivity: false),
                              child: buttonsDisabled
                                  ? const SizedBox(
                                      width: 20,
                                      height: 20,
                                      child: CircularProgressIndicator(
                                        strokeWidth: 2,
                                        color: _TelemetryHudTokens.alertAccent,
                                      ),
                                    )
                                  : const Text(
                                      'NO',
                                      style: TextStyle(
                                        fontSize: 15,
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

                  // Bottom 2 dp amber glow line
                  Container(
                    height: 2,
                    decoration: BoxDecoration(
                      color: _TelemetryHudTokens.alertAccent,
                      boxShadow: [
                        BoxShadow(
                          color: _TelemetryHudTokens.alertAccent.withValues(alpha: 0.78),
                          blurRadius: 12,
                          spreadRadius: 1,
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
    );
  }
}