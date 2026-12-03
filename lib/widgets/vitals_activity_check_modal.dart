import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../services/api/aegis_api_client.dart';
import '../services/sync/vitals_sync_queue.dart';
import '../services/vitals_monitor_service.dart';
import '../screens/curator_chat_screen.dart';
import 'emergency_medical_modal.dart';

class VitalsActivityCheckModal extends StatefulWidget {
  const VitalsActivityCheckModal({super.key});

  /// Static method for quickly opening the modal window
  static Future<void> show(BuildContext context) {
    return showModalBottomSheet(
      context: context,
      isScrollControlled: true,
      backgroundColor: Colors.transparent,
      barrierColor: Colors.black.withValues(alpha: 0.75),
      builder: (_) => const VitalsActivityCheckModal(),
    );
  }

  @override
  State<VitalsActivityCheckModal> createState() => _VitalsActivityCheckModalState();
}

class _VitalsActivityCheckModalState extends State<VitalsActivityCheckModal> {
  VitalsMonitorService? _vitalsService;
  int? _boundEpoch;
  String? _boundPatientId;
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
      _vitalsService!.addListener(_onVitalsChanged);
    }
  }

  void _onVitalsChanged() {
    final service = _vitalsService;
    if (!mounted || service == null || _isClosingOnSwitch) return;
    if ((_boundEpoch != null && service.sessionEpoch != _boundEpoch) ||
        (_boundPatientId != null && service.activePatientId != _boundPatientId)) {
      _isClosingOnSwitch = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted && Navigator.of(context).canPop()) {
          Navigator.of(context).pop();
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
    final currentEvent = vitalsService.currentEvent;
    final currentPulse = currentEvent?.currentPulse ?? 100;
    final isSimulated = currentEvent?.isProvenanceSimulated == true;
    final pendingOp = vitalsService.pendingMode2ResponseOperation;
    final bool buttonsDisabled = _isSubmitting || vitalsService.isSubmittingMode2Response;

    return PopScope(
      canPop: !buttonsDisabled,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 28),
        decoration: const BoxDecoration(
          color: Color(0xFF161B22),
          borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
          border: Border(
            top: BorderSide(color: Colors.cyanAccent, width: 1.5),
          ),
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            // Drag indicator (Handle)
            Container(
              width: 40,
              height: 4,
              decoration: BoxDecoration(
                color: Colors.white24,
                borderRadius: BorderRadius.circular(2),
              ),
            ),
            const SizedBox(height: 24),

            // Pulse icon
            Container(
              padding: const EdgeInsets.all(16),
              decoration: BoxDecoration(
                color: Colors.cyanAccent.withValues(alpha: 0.1),
                shape: BoxShape.circle,
              ),
              child: const Icon(
                Icons.favorite_rounded,
                color: Colors.cyanAccent,
                size: 32,
              ),
            ),
            const SizedBox(height: 16),

            if (isSimulated) ...[
              Container(
                key: const Key('mode2_simulated_badge'),
                padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                margin: const EdgeInsets.only(bottom: 10),
                decoration: BoxDecoration(
                  color: Colors.amber.withValues(alpha: 0.15),
                  borderRadius: BorderRadius.circular(12),
                  border: Border.all(color: Colors.amberAccent.withValues(alpha: 0.6)),
                ),
                child: const Text(
                  "SIMULATED MEASUREMENT (TEST ONLY)",
                  style: TextStyle(
                    color: Colors.amberAccent,
                    fontSize: 11,
                    fontWeight: FontWeight.bold,
                    letterSpacing: 0.8,
                  ),
                ),
              ),
            ],

            // Title and current value
            Text(
              "Heart rate spike detected: $currentPulse bpm",
              textAlign: TextAlign.center,
              style: const TextStyle(
                color: Colors.white,
                fontSize: 18,
                fontWeight: FontWeight.bold,
              ),
            ),
            const SizedBox(height: 12),

            // Main question
            const Text(
              "Are you exercising?",
              textAlign: TextAlign.center,
              style: TextStyle(
                color: Colors.white70,
                fontSize: 16,
              ),
            ),

            if (_errorMessage != null) ...[
              const SizedBox(height: 16),
              Container(
                key: const Key('mode2_modal_error_banner'),
                width: double.infinity,
                padding: const EdgeInsets.all(12),
                decoration: BoxDecoration(
                  color: Colors.orangeAccent.withValues(alpha: 0.12),
                  borderRadius: BorderRadius.circular(12),
                  border: Border.all(color: Colors.orangeAccent.withValues(alpha: 0.5)),
                ),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Text(
                      _errorMessage!,
                      style: const TextStyle(color: Colors.orangeAccent, fontSize: 13),
                    ),
                    if (_canRetry && (pendingOp == null || !pendingOp.isBlocked)) ...[
                      const SizedBox(height: 10),
                      ElevatedButton(
                        key: const Key('mode2_modal_retry_btn'),
                        style: ElevatedButton.styleFrom(
                          backgroundColor: Colors.orangeAccent,
                          foregroundColor: Colors.black,
                        ),
                        onPressed: buttonsDisabled
                            ? null
                            : () => _submitResponse(
                                  isActivity: pendingOp?.isWorkout ?? false,
                                  isRetry: true,
                                ),
                        child: const Text(
                          "Retry with same request",
                          style: TextStyle(fontWeight: FontWeight.bold),
                        ),
                      ),
                    ],
                  ],
                ),
              ),
            ],

            const SizedBox(height: 24),

            // "Yes" button (Physical activity)
            SizedBox(
              width: double.infinity,
              height: 50,
              child: ElevatedButton(
                key: const Key('mode2_yes_button'),
                style: ElevatedButton.styleFrom(
                  backgroundColor: Colors.cyanAccent,
                  foregroundColor: Colors.black,
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(14),
                  ),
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
                          color: Colors.black,
                        ),
                      )
                    : const Text(
                        "Yes",
                        style: TextStyle(
                          fontSize: 16,
                          fontWeight: FontWeight.bold,
                        ),
                      ),
              ),
            ),
            const SizedBox(height: 12),

            // "No" button (Server Mode 2 -> Athena)
            SizedBox(
              width: double.infinity,
              height: 50,
              child: OutlinedButton(
                key: const Key('mode2_no_button'),
                style: OutlinedButton.styleFrom(
                  foregroundColor: Colors.white,
                  side: const BorderSide(color: Colors.white24, width: 1.5),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(14),
                  ),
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
                          color: Colors.cyanAccent,
                        ),
                      )
                    : const Text(
                        "No, I'm at rest",
                        style: TextStyle(
                          fontSize: 16,
                          fontWeight: FontWeight.w600,
                        ),
                      ),
              ),
            ),
            const SizedBox(height: 12),
          ],
        ),
      ),
    );
  }
}