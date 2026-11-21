import 'dart:async';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../services/api/aegis_api_client.dart';
import '../services/sync/vitals_sync_queue.dart';
import '../services/vitals_monitor_service.dart';
import '../services/vault_service.dart';
import '../services/health_data_provider.dart';
import '../services/time_service.dart';
import 'debug_time_panel.dart';
import 'emergency_medical_modal.dart';

/// Non-dismissible full-screen workout tracking modal.
/// Debug simulation controls and DebugTimePanel are strictly restricted to debug mode.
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
      isDismissible: false,
      enableDrag: false,
      backgroundColor: Colors.transparent,
      builder: (_) => WorkoutSessionModal(
        debugToolsEnabledOverride: debugToolsEnabledOverride,
      ),
    );
  }

  @override
  State<WorkoutSessionModal> createState() => _WorkoutSessionModalState();
}

class _WorkoutSessionModalState extends State<WorkoutSessionModal> {
  final TextEditingController _customPulseController = TextEditingController();
  VitalsMonitorService? _vitalsService;
  int? _boundEpoch;
  bool _isClosingOnSwitch = false;
  bool _isEmergencyShown = false;

  bool get _isDebugToolsEnabled =>
      kDebugMode && (widget.debugToolsEnabledOverride ?? true);

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final service = Provider.of<VitalsMonitorService>(context, listen: false);
    if (!identical(_vitalsService, service)) {
      _vitalsService?.removeListener(_onVitalsChanged);
      _vitalsService = service;
      _boundEpoch ??= service.sessionEpoch;
      _vitalsService!.addListener(_onVitalsChanged);
    }
  }

  void _onVitalsChanged() {
    final service = _vitalsService;
    if (!mounted || service == null || _isClosingOnSwitch) return;
    if (_boundEpoch != null && service.sessionEpoch != _boundEpoch) {
      _isClosingOnSwitch = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted && Navigator.of(context).canPop()) {
          Navigator.of(context).pop();
        }
      });
      return;
    }
    if (service.pendingEmergencyTrigger && !_isEmergencyShown) {
      _isEmergencyShown = true;
      service.acknowledgePendingEmergencyTrigger();
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted && (_boundEpoch == null || service.sessionEpoch == _boundEpoch)) {
          EmergencyMedicalModal.show(context).whenComplete(() {
            _isEmergencyShown = false;
          });
        }
      });
    }
  }

  @override
  void dispose() {
    _vitalsService?.removeListener(_onVitalsChanged);
    _customPulseController.dispose();
    super.dispose();
  }

  String _formatDuration(Duration duration) {
    final hours = duration.inHours.toString().padLeft(2, '0');
    final minutes = (duration.inMinutes % 60).toString().padLeft(2, '0');
    final seconds = (duration.inSeconds % 60).toString().padLeft(2, '0');
    return "$hours:$minutes:$seconds";
  }

  String _formatTime(DateTime time) {
    final h = time.hour.toString().padLeft(2, '0');
    final m = time.minute.toString().padLeft(2, '0');
    final s = time.second.toString().padLeft(2, '0');
    return "$h:$m:$s";
  }

  @override
  Widget build(BuildContext context) {
    final vitalsService = context.watch<VitalsMonitorService>();
    final timeService = context.watch<TimeService>();

    final workoutStart = vitalsService.workoutStartTime ?? timeService.now;
    final elapsed = timeService.now.difference(workoutStart);
    final currentPulse = vitalsService.currentPulse;
    final pulseLog = vitalsService.workoutPulseLog;
    final pendingMode2 = vitalsService.pendingMode2ResponseOperation;
    final isServerConfirmed = vitalsService.isWorkoutServerConfirmed;
    final isSimulatedWorkout = vitalsService.isCurrentWorkoutSimulated;

    return PopScope(
      canPop: false, // Prevents Android hardware / gesture back navigation
      child: Container(
        height: MediaQuery.of(context).size.height * 0.95,
        decoration: const BoxDecoration(
          color: Color(0xFF0D1117),
          borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
          border: Border(
            top: BorderSide(color: Colors.greenAccent, width: 2),
            left: BorderSide(color: Colors.greenAccent, width: 0.5),
            right: BorderSide(color: Colors.greenAccent, width: 0.5),
          ),
        ),
        child: SafeArea(
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 16),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                // Top header handle + badge
                Center(
                  child: Container(
                    padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 6),
                    decoration: BoxDecoration(
                      color: Colors.greenAccent.withValues(alpha: 0.15),
                      borderRadius: BorderRadius.circular(20),
                      border: Border.all(color: Colors.greenAccent.withValues(alpha: 0.5)),
                    ),
                    child: const Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Icon(Icons.directions_run_rounded, color: Colors.greenAccent, size: 18),
                        SizedBox(width: 6),
                        Text(
                          "WORKOUT IN PROGRESS",
                          style: TextStyle(
                            color: Colors.greenAccent,
                            fontSize: 12,
                            fontWeight: FontWeight.bold,
                            letterSpacing: 1.2,
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
                const SizedBox(height: 12),

                // Main instruction text
                Text(
                  isSimulatedWorkout
                      ? "Тестовая тренировка (локальный режим)"
                      : (isServerConfirmed
                          ? "Хорошо, тренировка подтверждена сервером!"
                          : "Тренировка записывается локально"),
                  textAlign: TextAlign.center,
                  style: const TextStyle(
                    color: Colors.white,
                    fontSize: 18,
                    fontWeight: FontWeight.bold,
                  ),
                ),
                const SizedBox(height: 6),
                if (isSimulatedWorkout) ...[
                  Center(
                    child: Container(
                      key: const Key('workout_simulated_badge'),
                      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 3),
                      margin: const EdgeInsets.only(bottom: 6),
                      decoration: BoxDecoration(
                        color: Colors.amber.withValues(alpha: 0.15),
                        borderRadius: BorderRadius.circular(10),
                        border: Border.all(color: Colors.amberAccent.withValues(alpha: 0.5)),
                      ),
                      child: const Text(
                        "SIMULATED MEASUREMENT",
                        style: TextStyle(
                          color: Colors.amberAccent,
                          fontSize: 10,
                          fontWeight: FontWeight.bold,
                          letterSpacing: 0.8,
                        ),
                      ),
                    ),
                  ),
                  Container(
                    key: const Key('workout_simulated_local_only_banner'),
                    margin: const EdgeInsets.only(bottom: 8),
                    padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
                    decoration: BoxDecoration(
                      color: Colors.amber.withValues(alpha: 0.10),
                      borderRadius: BorderRadius.circular(12),
                      border: Border.all(color: Colors.amberAccent.withValues(alpha: 0.4)),
                    ),
                    child: const Text(
                      "Локальный тест (симуляция): клинический Mode 2 AI и отправка workout-finish на сервер отключены.",
                      textAlign: TextAlign.center,
                      style: TextStyle(color: Colors.amberAccent, fontSize: 12),
                    ),
                  ),
                ],
                if (!isServerConfirmed && !isSimulatedWorkout) ...[
                  Container(
                    key: const Key('workout_server_sync_pending_banner'),
                    margin: const EdgeInsets.only(bottom: 8),
                    padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
                    decoration: BoxDecoration(
                      color: Colors.amber.withValues(alpha: 0.12),
                      borderRadius: BorderRadius.circular(12),
                      border: Border.all(color: Colors.amberAccent.withValues(alpha: 0.45)),
                    ),
                    child: Row(
                      children: [
                        const Icon(Icons.sync_problem_rounded, color: Colors.amberAccent, size: 18),
                        const SizedBox(width: 8),
                        Expanded(
                          child: Text(
                            vitalsService.isSubmittingMode2Response
                                ? "Подтверждение тренировки на сервере..."
                                : (pendingMode2?.lastError ??
                                    "Ожидает подтверждения сервером. Локальная запись пульса сохраняется."),
                            style: const TextStyle(color: Colors.amberAccent, fontSize: 12),
                          ),
                        ),
                        if (pendingMode2 != null &&
                            pendingMode2.isRetryable &&
                            !vitalsService.isSubmittingMode2Response)
                          TextButton(
                            key: const Key('workout_retry_mode2_btn'),
                            onPressed: () {
                              final apiClient =
                                  Provider.of<AegisApiClient?>(context, listen: false);
                              final syncQueue =
                                  Provider.of<VitalsSyncQueue?>(context, listen: false);
                              unawaited(vitalsService.retryPendingMode2Response(
                                apiClient: apiClient,
                                syncQueue: syncQueue,
                              ));
                            },
                            child: const Text(
                              "RETRY",
                              style: TextStyle(
                                color: Colors.amberAccent,
                                fontWeight: FontWeight.bold,
                                fontSize: 12,
                              ),
                            ),
                          ),
                      ],
                    ),
                  ),
                ],
                const Text(
                  "Скрипт фиксирует пульс поминутно. Как закончишь — нажми кнопку «Тренировка завершена». Весь остальной интерфейс заблокирован для чистоты записи.",
                  textAlign: TextAlign.center,
                  style: TextStyle(
                    color: Colors.white70,
                    fontSize: 13,
                    height: 1.3,
                  ),
                ),
                const SizedBox(height: 12),

                // Scrollable content area
                Expanded(
                  child: SingleChildScrollView(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        // Timer card
                        Container(
                          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                          decoration: BoxDecoration(
                            color: const Color(0xFF161B22),
                            borderRadius: BorderRadius.circular(14),
                            border: Border.all(color: Colors.white12),
                          ),
                          child: Column(
                            children: [
                              const Text(
                                "ДЛИТЕЛЬНОСТЬ ТРЕНИРОВКИ",
                                style: TextStyle(
                                  color: Colors.white54,
                                  fontSize: 11,
                                  letterSpacing: 1.2,
                                  fontWeight: FontWeight.w600,
                                ),
                              ),
                              const SizedBox(height: 4),
                              Text(
                                _formatDuration(elapsed),
                                style: const TextStyle(
                                  color: Colors.greenAccent,
                                  fontSize: 30,
                                  fontWeight: FontWeight.bold,
                                  fontFamily: 'Courier',
                                  letterSpacing: 2,
                                ),
                              ),
                              const SizedBox(height: 4),
                              Text(
                                "Начало: ${_formatTime(workoutStart)} (момент алерта)",
                                style: const TextStyle(
                                  color: Colors.white54,
                                  fontSize: 12,
                                ),
                              ),
                            ],
                          ),
                        ),
                        const SizedBox(height: 12),

                        // Current Pulse + Testing Injection Controls
                        Container(
                          padding: const EdgeInsets.all(14),
                          decoration: BoxDecoration(
                            color: const Color(0xFF161B22),
                            borderRadius: BorderRadius.circular(14),
                            border: Border.all(color: Colors.cyanAccent.withValues(alpha: 0.3)),
                          ),
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Row(
                                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                                children: [
                                  Row(
                                    children: [
                                      const Icon(Icons.favorite_rounded, color: Colors.redAccent, size: 22),
                                      const SizedBox(width: 8),
                                      const Text(
                                        "Текущий пульс:",
                                        style: TextStyle(color: Colors.white, fontSize: 14, fontWeight: FontWeight.bold),
                                      ),
                                    ],
                                  ),
                                  Text(
                                    "$currentPulse bpm",
                                    style: TextStyle(
                                      color: currentPulse == 0
                                          ? Colors.redAccent
                                          : (currentPulse >= 140 ? Colors.orangeAccent : Colors.cyanAccent),
                                      fontSize: 20,
                                      fontWeight: FontWeight.bold,
                                    ),
                                  ),
                                ],
                              ),
                              if (_isDebugToolsEnabled) ...[
                                const SizedBox(height: 10),
                                const Text(
                                  "🧪 Быстрый тест пульса для симуляции:",
                                  key: Key('workout_debug_pulse_sim_section'),
                                  style: TextStyle(color: Colors.white60, fontSize: 11),
                                ),
                                const SizedBox(height: 6),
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
                                const SizedBox(height: 8),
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
                                            hintText: "Задать свой пульс...",
                                            hintStyle: const TextStyle(color: Colors.white38, fontSize: 12),
                                            filled: true,
                                            fillColor: Colors.black26,
                                            contentPadding: const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
                                            border: OutlineInputBorder(
                                              borderRadius: BorderRadius.circular(8),
                                              borderSide: const BorderSide(color: Colors.white24),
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
                                          backgroundColor: Colors.cyanAccent.withValues(alpha: 0.2),
                                          foregroundColor: Colors.cyanAccent,
                                          side: const BorderSide(color: Colors.cyanAccent),
                                          padding: const EdgeInsets.symmetric(horizontal: 12),
                                        ),
                                        onPressed: () {
                                          if (!_isDebugToolsEnabled) return;
                                          final val = int.tryParse(_customPulseController.text.trim());
                                          if (val != null) {
                                            final healthProvider = Provider.of<HealthDataProvider?>(context, listen: false);
                                            if (healthProvider != null) {
                                              healthProvider.dispatchManualInput(pulse: val, isSimulated: true);
                                            } else {
                                              vitalsService.onNewPulseRead(val, source: 'manual_input', isSimulated: true);
                                            }
                                            _customPulseController.clear();
                                          }
                                        },
                                        child: const Text("OK", style: TextStyle(fontWeight: FontWeight.bold)),
                                      ),
                                    ),
                                  ],
                                ),
                              ],
                            ],
                          ),
                        ),
                        const SizedBox(height: 12),

                        // Embedded Virtual Time Panel (DebugTimePanel) strictly in debug mode
                        if (_isDebugToolsEnabled) ...[
                          Container(
                            key: const Key('workout_debug_time_panel_container'),
                            padding: const EdgeInsets.all(12),
                            decoration: BoxDecoration(
                              color: const Color(0xFF161B22),
                              borderRadius: BorderRadius.circular(14),
                              border: Border.all(color: Colors.cyanAccent.withValues(alpha: 0.4)),
                            ),
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                const Row(
                                  children: [
                                    Icon(Icons.access_time_rounded, color: Colors.cyanAccent, size: 16),
                                    SizedBox(width: 6),
                                    Text(
                                      "СИМУЛЯЦИЯ ВИРТУАЛЬНОГО ВРЕМЕНИ (ДЛЯ ТЕСТОВ)",
                                      style: TextStyle(
                                        color: Colors.cyanAccent,
                                        fontSize: 11,
                                        fontWeight: FontWeight.bold,
                                        letterSpacing: 1,
                                      ),
                                    ),
                                  ],
                                ),
                                const SizedBox(height: 10),
                                DebugTimePanel(
                                  debugToolsEnabledOverride: widget.debugToolsEnabledOverride,
                                ),
                              ],
                            ),
                          ),
                          const SizedBox(height: 12),
                        ],

                        // Minute-by-minute pulse log
                        Container(
                          padding: const EdgeInsets.all(14),
                          decoration: BoxDecoration(
                            color: const Color(0xFF161B22),
                            borderRadius: BorderRadius.circular(14),
                            border: Border.all(color: Colors.white12),
                          ),
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Row(
                                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                                children: [
                                  const Text(
                                    "ПОМИНУТНЫЙ ЖУРНАЛ ЗАМЕРОВ",
                                    style: TextStyle(
                                      color: Colors.white70,
                                      fontSize: 11,
                                      fontWeight: FontWeight.bold,
                                      letterSpacing: 1,
                                    ),
                                  ),
                                  Text(
                                    "Записей: ${pulseLog.length}",
                                    style: const TextStyle(color: Colors.greenAccent, fontSize: 11),
                                  ),
                                ],
                              ),
                              const SizedBox(height: 8),
                              if (pulseLog.isEmpty)
                                const Padding(
                                  padding: EdgeInsets.symmetric(vertical: 8),
                                  child: Text(
                                    "Журнал пуст. Замеры фиксируются каждую 1 минуту времени.",
                                    style: TextStyle(color: Colors.white38, fontSize: 12),
                                  ),
                                )
                              else
                                ListView.separated(
                                  shrinkWrap: true,
                                  physics: const NeverScrollableScrollPhysics(),
                                  reverse: true,
                                  itemCount: pulseLog.length,
                                  separatorBuilder: (context, index) => const Divider(color: Colors.white10, height: 8),
                                  itemBuilder: (context, index) {
                                    final item = pulseLog[pulseLog.length - 1 - index];
                                    final timeStr = _formatTime(item.timestamp);
                                    return Row(
                                      mainAxisAlignment: MainAxisAlignment.spaceBetween,
                                      children: [
                                        Text(
                                          timeStr,
                                          style: const TextStyle(color: Colors.white54, fontSize: 12, fontFamily: 'Courier'),
                                        ),
                                        Text(
                                          "${item.pulse} bpm",
                                          style: TextStyle(
                                            color: item.pulse == 0 ? Colors.redAccent : Colors.white,
                                            fontSize: 12,
                                            fontWeight: FontWeight.bold,
                                          ),
                                        ),
                                        Text(
                                          item.note.isNotEmpty ? item.note : item.phase,
                                          style: const TextStyle(color: Colors.white38, fontSize: 11),
                                        ),
                                      ],
                                    );
                                  },
                                ),
                            ],
                          ),
                        ),
                        const SizedBox(height: 16),
                      ],
                    ),
                  ),
                ),

                // Finish Workout Button
                SizedBox(
                  height: 52,
                  child: ElevatedButton(
                    style: ElevatedButton.styleFrom(
                      backgroundColor: Colors.greenAccent,
                      foregroundColor: Colors.black,
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(14),
                      ),
                      elevation: 0,
                    ),
                    onPressed: () {
                      if (_boundEpoch != null && vitalsService.sessionEpoch != _boundEpoch) {
                        if (Navigator.of(context).canPop()) {
                          Navigator.of(context).pop();
                        }
                        return;
                      }
                      final sessionId = vitalsService.currentSessionId;
                      final ownerPatientId = vitalsService.activePatientId;
                      final ownerCycleId = vitalsService.activeCycleId;
                      final vaultService = Provider.of<VaultService?>(context, listen: false);
                      final healthProvider = Provider.of<HealthDataProvider?>(context, listen: false);
                      final syncQueue = Provider.of<VitalsSyncQueue?>(context, listen: false) ?? healthProvider?.syncQueue;
                      final apiClient = Provider.of<AegisApiClient?>(context, listen: false);
                      final bool wasSimulatedWorkout = vitalsService.isCurrentWorkoutSimulated ||
                          (sessionId != null && (vaultService?.isWorkoutSessionSimulated(sessionId) ?? false));

                      vitalsService.finishWorkout();

                      // C3-C1.2: Simulated / test local workouts MUST NOT dispatch clinical server workout-finish
                      if (!wasSimulatedWorkout) {
                        // Non-blocking, resilient offline-first notification to server
                        if (syncQueue != null) {
                          unawaited(syncQueue.notifyWorkoutFinished(
                            cycleId: syncQueue.activeCycleId ?? ownerCycleId,
                            sessionId: sessionId,
                            patientId: syncQueue.activePatientId ?? ownerPatientId,
                            apiClient: apiClient,
                          ));
                        } else if (apiClient != null) {
                          final cycleId = healthProvider?.syncQueue?.activeCycleId ?? ownerCycleId;
                          if (cycleId != null) {
                            unawaited(apiClient.postWorkoutFinish(
                              cycleId: cycleId,
                              sessionId: sessionId,
                            ).catchError((_) => <String, dynamic>{}));
                          }
                        }
                      }

                      Navigator.of(context).pop();
                    },
                    child: const Row(
                      mainAxisAlignment: MainAxisAlignment.center,
                      children: [
                        Icon(Icons.check_circle_outline_rounded, size: 22),
                        SizedBox(width: 8),
                        Text(
                          "ТРЕНИРОВКА ЗАВЕРШЕНА",
                          style: TextStyle(
                            fontSize: 16,
                            fontWeight: FontWeight.bold,
                            letterSpacing: 1,
                          ),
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
    );
  }

  Widget _buildPulseChip(BuildContext context, VitalsMonitorService service, int bpm, {bool isDanger = false}) {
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
          color: isDanger
              ? Colors.redAccent.withValues(alpha: 0.2)
              : Colors.cyanAccent.withValues(alpha: 0.15),
          borderRadius: BorderRadius.circular(8),
          border: Border.all(
            color: isDanger ? Colors.redAccent : Colors.cyanAccent.withValues(alpha: 0.5),
          ),
        ),
        child: Text(
          "$bpm bpm",
          style: TextStyle(
            color: isDanger ? Colors.redAccent : Colors.cyanAccent,
            fontSize: 12,
            fontWeight: FontWeight.bold,
          ),
        ),
      ),
    );
  }
}
