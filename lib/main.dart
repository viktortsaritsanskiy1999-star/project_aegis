import 'dart:async';
import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import 'services/vault_service.dart';
import 'services/brain_service.dart';
import 'widgets/atlas_painter.dart';
import 'screens/athena_welcome_sheet.dart';
import 'anamnesis_screen.dart';
import 'services/time_service.dart';
import 'widgets/debug_time_panel.dart';
import 'services/athena_trigger_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/vitals_activity_check_modal.dart';
import 'widgets/workout_session_modal.dart';
import 'widgets/emergency_medical_modal.dart';
import 'widgets/lab_manual_edit_modal.dart';
import 'services/health_data_provider.dart';
import 'services/api/aegis_api_client.dart';
import 'services/api/vitals_api_models.dart';
import 'services/api/medical_ai_api_models.dart';
import 'services/auth/auth_session_manager.dart';
import 'services/sync/vitals_sync_queue.dart';
import 'widgets/aegis_device_pairing_modal.dart';
import 'screens/doctor_document_view_screen.dart';
import 'widgets/doctor_documents_section.dart';
import 'widgets/referral_banner.dart';
import 'prototypes/aegis_splash_hologram_prototype.dart';

/// Safe testable TokenProvider abstraction for standard Aegis mobile runtime.
/// In standard mobile builds prior to Stage 5.3 user authentication, returns null.
/// Compile-time embedding of global AEGIS_API_SECRET is strictly forbidden.
Future<String?> standardRuntimeTokenProvider() async => null;

void main() => runApp(
  MultiProvider(
    providers: [
      ChangeNotifierProvider(create: (_) => VaultService()),
      ChangeNotifierProvider(create: (_) => BrainService()),
      ChangeNotifierProvider(create: (_) => TimeService()),

      // 🔗 VitalsMonitorService
      // VitalsMonitorService с доступом к TimeService и VaultService
      ChangeNotifierProxyProvider2<TimeService, VaultService, VitalsMonitorService>(
        create: (context) => VitalsMonitorService(
          context.read<TimeService>(),
          context.read<VaultService>(),
        ),
        update: (context, timeService, vaultService, previous) =>
        previous!..updateTimeService(timeService),
      ),

      // 🔗 AegisApiClient: Production API client
      Provider<AegisApiClient>(
        create: (context) {
          final client = AegisApiClient();
          context.read<VitalsMonitorService>().bindApiClient(client);
          return client;
        },
        dispose: (_, client) => client.close(),
      ),

      // 🔐 AuthSessionManager: Single process-wide session and token manager
      ChangeNotifierProvider<AuthSessionManager>(
        create: (context) {
          final manager = AuthSessionManager(
            apiClient: context.read<AegisApiClient>(),
          );
          context.read<VaultService>().bindAuthSessionManager(manager);
          context.read<VitalsMonitorService>().bindAuthSessionManager(manager);
          return manager;
        },
      ),

      // 🔗 Persistent outbound vitals telemetry queue
      ChangeNotifierProvider<VitalsSyncQueue>(
        create: (context) {
          final queue = VitalsSyncQueue(
            apiClient: context.read<AegisApiClient>(),
            authSessionManager: context.read<AuthSessionManager>(),
            enforcePatientIsolation: true,
          );
          context.read<VitalsMonitorService>().bindSyncQueue(queue);
          // Asynchronously restore queue from persistent storage on startup
          // Network errors or backend unavailability MUST NOT crash or block Flutter startup!
          queue.init().then((_) {
            if (!queue.isCycleConfirmedByServer) {
              queue.resolveActiveCycle().catchError((error) {
                debugPrint('[AegisApp] Warning: initial cycle resolution check: $error');
                return false;
              });
            }
          }).catchError((error) {
            debugPrint('[AegisApp] Warning: VitalsSyncQueue startup restoration failed: $error');
          });
          queue.startPeriodicSync();
          return queue;
        },
      ),

      // 🔗 HealthDataProvider: Universal health data ingestion with persistent sync queue
      ChangeNotifierProxyProvider3<VaultService, VitalsMonitorService, VitalsSyncQueue, HealthDataProvider>(
        create: (context) => HealthDataProvider(
          vaultService: context.read<VaultService>(),
          vitalsMonitorService: context.read<VitalsMonitorService>(),
          syncQueue: context.read<VitalsSyncQueue>(),
        ),
        update: (context, vaultService, vitalsService, syncQueue, previous) =>
            (previous ??
                HealthDataProvider(
                  vaultService: vaultService,
                  vitalsMonitorService: vitalsService,
                  syncQueue: syncQueue,
                ))
              ..updateDependencies(
                vaultService: vaultService,
                vitalsMonitorService: vitalsService,
                syncQueue: syncQueue,
              ),
      ),
    ],
    child: const AegisApp(),
  ),
);

class AegisApp extends StatefulWidget {
  const AegisApp({
    super.key,
    this.enableStartupSplash = true,
    this.enableSplashFrameTimingDiagnostics =
        AegisHologramTransition.defaultEnableFrameTimingDiagnostics,
    this.onSplashFrameTimingReport,
    this.debugSkipSplashVideoInitialization = false,
    this.debugSimulatedSplashVideoDuration,
    this.onSplashRPeakHaptic,
    this.onSplashAuraAudioStarted,
  });

  /// Controls whether the cold-start Splash V4 -> ECG hologram sequence wraps
  /// [RootGateScreen] on app boot. Defaults to `true` in production.
  final bool enableStartupSplash;

  /// Temporary Profile Mode flag enabling one-shot `FrameTiming` collection for
  /// Splash V4 Phase A -> Phase B. Disabled by default.
  final bool enableSplashFrameTimingDiagnostics;

  /// Optional observer invoked once with the Splash V4 `FrameTiming` summary.
  final ValueChanged<SplashTransitionTimingReport>? onSplashFrameTimingReport;

  /// Optional test hook bypassing native video plugin initialization.
  final bool debugSkipSplashVideoInitialization;

  /// Optional test hook controlling fallback hold timing when video plugin is bypassed.
  final Duration? debugSimulatedSplashVideoDuration;

  /// Optional test hook observing R-peak haptic triggers during splash transition.
  final Future<void> Function()? onSplashRPeakHaptic;

  /// Optional test hook observing Aura audio start during splash.
  final VoidCallback? onSplashAuraAudioStarted;

  @override
  State<AegisApp> createState() => _AegisAppState();
}

class _AegisAppState extends State<AegisApp> with WidgetsBindingObserver {
  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    super.didChangeAppLifecycleState(state);
    try {
      final queue = context.read<VitalsSyncQueue>();
      switch (state) {
        case AppLifecycleState.resumed:
          queue.startPeriodicSync();
          if (queue.isInitialized && !queue.isPaused && !queue.isSyncing && queue.hasPendingWork) {
            queue.flush().catchError((error) {
              debugPrint('[AegisApp] Lifecycle resume flush error: $error');
              return SyncResult(status: SyncStatus.retryableError, message: '$error');
            });
          }
          try {
            final vault = context.read<VaultService>();
            final apiClient = context.read<AegisApiClient>();
            final auth = context.read<AuthSessionManager>();
            if (vault.isPatientVaultReady &&
                !vault.isAnamnesisSynced &&
                vault.hasPendingAnamnesisDraftSync) {
              unawaited(
                vault.flushPendingAnamnesisDraftSync(
                  apiClient: apiClient,
                  authSessionManager: auth,
                ),
              );
            }
          } catch (_) {}
          break;
        case AppLifecycleState.inactive:
        case AppLifecycleState.paused:
        case AppLifecycleState.detached:
        case AppLifecycleState.hidden:
          queue.stopPeriodicSync();
          queue.cancelScheduledFlush();
          break;
      }
    } catch (e) {
      debugPrint('[AegisApp] Lifecycle state transition handling skipped: $e');
    }
  }

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      debugShowCheckedModeBanner: false,
      theme: ThemeData.dark(),
      home: widget.enableStartupSplash
          ? AegisSplashPrototypeScreen(
              key: const Key('aegis_production_startup_splash'),
              destinationChild: const RootGateScreen(
                key: Key('aegis_root_gate_screen'),
              ),
              enableFrameTimingDiagnostics:
                  widget.enableSplashFrameTimingDiagnostics,
              onFrameTimingReport: widget.onSplashFrameTimingReport,
              debugSkipVideoInitialization:
                  widget.debugSkipSplashVideoInitialization,
              debugSimulatedVideoDuration:
                  widget.debugSimulatedSplashVideoDuration,
              onRPeakHaptic: widget.onSplashRPeakHaptic,
              onAuraAudioStarted: widget.onSplashAuraAudioStarted,
            )
          : const RootGateScreen(
              key: Key('aegis_root_gate_screen'),
            ),
    );
  }
}

/// Authoritative gate check confirming Primary Consilium completion for the
/// currently attributed patient. Prevents M1 intake shelves or initial
/// placeholders from falsely unlocking [AtlasScreen] or normal Athena welcome.
bool isPrimaryConsiliumConfirmed({
  required VaultService vault,
  AuthSessionManager? auth,
}) {
  if (!vault.isConsiliumCompleted) {
    return false;
  }
  if (vault.cachedOverallReport == null) {
    return false;
  }
  final String? cycleId = vault.consiliumCycleId?.trim();
  if (cycleId == null || cycleId.isEmpty) {
    return false;
  }
  final String? proOutput = vault.lastProGeneralOutput?.trim();
  if (proOutput == null ||
      proOutput.isEmpty ||
      proOutput == 'Waiting for Gemini Pro output...' ||
      proOutput == 'Маршрут не сформирован') {
    return false;
  }
  if (auth != null) {
    final String? confirmedPatientId =
        auth.confirmedAttributionPatientId?.trim();
    if (confirmedPatientId == null || confirmedPatientId.isEmpty) {
      return false;
    }
    if (vault.activePatientId != confirmedPatientId) {
      return false;
    }
  }
  return true;
}

/// Authoritative stages of the unified Stage 2 AEGIS onboarding state machine.
enum AegisOnboardingStage {
  loading,
  authentication,
  ageGateAndAnamnesis,
  anamnesisCards,
  telemetry,
  labs,
  primaryConsilium,
  atlas,
}

/// Resolves the exact onboarding stage from confirmed [AuthSessionManager] and
/// [VaultService] state. Never infers clinical completion from Gemini text or
/// `flash_general_shelf`.
AegisOnboardingStage resolveOnboardingStage({
  required VaultService vault,
  AuthSessionManager? auth,
}) {
  if ((auth != null && !auth.isInitialized && auth.currentSession == null) ||
      !vault.isPatientVaultReady) {
    return AegisOnboardingStage.loading;
  }

  if (auth != null) {
    final String? confirmedId = auth.confirmedAttributionPatientId?.trim();
    if (confirmedId != null &&
        confirmedId.isNotEmpty &&
        vault.activePatientId != confirmedId) {
      return AegisOnboardingStage.loading;
    }
  }

  // Confirmed completed Primary Consilium (preserves cached offline view on expired token)
  if (isPrimaryConsiliumConfirmed(vault: vault, auth: auth)) {
    return AegisOnboardingStage.atlas;
  }

  // Stage 2 Authentication-first gate: require active authenticated session
  // before entering Age Gate 18+ or any intermediate onboarding step.
  if (auth != null && !auth.isAuthenticated) {
    return AegisOnboardingStage.authentication;
  }

  final String? m1CycleId = vault.anamnesisCycleId?.trim();
  final bool isM1Confirmed =
      vault.isAnamnesisSynced && m1CycleId != null && m1CycleId.isNotEmpty;

  if (!isM1Confirmed) {
    final global = vault.getSystemContext('global');
    final bool ageConfirmed = global['age_confirmation'] == 'Confirmed';
    if (!ageConfirmed) {
      return AegisOnboardingStage.ageGateAndAnamnesis;
    }
    return AegisOnboardingStage.anamnesisCards;
  }

  if (!vault.isOnboardingTelemetryDoneForCycle(m1CycleId)) {
    return AegisOnboardingStage.telemetry;
  }

  if (!vault.isOnboardingLabsDoneForCycle(m1CycleId)) {
    return AegisOnboardingStage.labs;
  }

  return AegisOnboardingStage.primaryConsilium;
}

/// 🚦 ROUTE GATEWAY: Unified patient-isolated Stage 2 onboarding state machine
class RootGateScreen extends StatefulWidget {
  const RootGateScreen({super.key});

  static final Map<NavigatorState, ModalRoute<dynamic>> _mountedRoutes = {};

  /// Returns the active [ModalRoute] hosting a mounted [RootGateScreen] inside
  /// [navigator], or `null` if no [RootGateScreen] is mounted in that navigator.
  static ModalRoute<dynamic>? findMountedRouteIn(NavigatorState navigator) {
    final route = _mountedRoutes[navigator];
    if (route != null && route.isActive) {
      return route;
    }
    _mountedRoutes.remove(navigator);
    return null;
  }

  @override
  State<RootGateScreen> createState() => _RootGateScreenState();
}

class _RootGateScreenState extends State<RootGateScreen> {
  bool _didTriggerAuthInit = false;
  bool _isCheckingServerStatus = false;
  String? _checkedPatientId;
  String? _pendingVaultSyncPatientId;
  bool _hasMountedInteractiveStage = false;
  NavigatorState? _registeredNavigator;
  ModalRoute<dynamic>? _registeredRoute;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final navigator = Navigator.maybeOf(context);
    final route = ModalRoute.of(context);
    if (navigator != null && route != null) {
      if (_registeredNavigator != null &&
          _registeredNavigator != navigator &&
          identical(
            RootGateScreen._mountedRoutes[_registeredNavigator],
            _registeredRoute,
          )) {
        RootGateScreen._mountedRoutes.remove(_registeredNavigator);
      }
      _registeredNavigator = navigator;
      _registeredRoute = route;
      RootGateScreen._mountedRoutes[navigator] = route;
    }
  }

  @override
  void dispose() {
    if (_registeredNavigator != null &&
        identical(
          RootGateScreen._mountedRoutes[_registeredNavigator],
          _registeredRoute,
        )) {
      RootGateScreen._mountedRoutes.remove(_registeredNavigator);
    }
    super.dispose();
  }

  AuthSessionManager? _maybeAuth(BuildContext context, {bool listen = true}) {
    try {
      return Provider.of<AuthSessionManager>(context, listen: listen);
    } catch (_) {
      return null;
    }
  }

  AegisApiClient? _maybeApiClient(BuildContext context) {
    try {
      return Provider.of<AegisApiClient>(context, listen: false);
    } catch (_) {
      return null;
    }
  }

  void _maybeTriggerAuthInitialization(AuthSessionManager? auth) {
    if (auth == null ||
        auth.isInitialized ||
        auth.currentSession != null ||
        _didTriggerAuthInit) {
      return;
    }
    _didTriggerAuthInit = true;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      auth.initialize().catchError((error) {
        debugPrint('[RootGateScreen] Auth initialization notice: $error');
        return null;
      });
    });
  }

  void _maybeAlignVaultPatient({
    required VaultService vault,
    required AuthSessionManager? auth,
  }) {
    if (auth == null || !vault.isInitialized || vault.isLoadingPatientVault) {
      return;
    }
    final String? confirmedId = auth.confirmedAttributionPatientId?.trim();
    final String? targetId =
        (confirmedId != null && confirmedId.isNotEmpty) ? confirmedId : null;
    if (vault.activePatientId == targetId) {
      _pendingVaultSyncPatientId = null;
      return;
    }
    if (_pendingVaultSyncPatientId == targetId) {
      return;
    }
    _pendingVaultSyncPatientId = targetId;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      vault.setActivePatientId(targetId).whenComplete(() {
        _pendingVaultSyncPatientId = null;
      });
    });
  }

  void _maybeScheduleServerVerification({
    required VaultService vault,
    required AuthSessionManager? auth,
    required AegisApiClient? apiClient,
  }) {
    if (auth == null ||
        !auth.isAuthenticated ||
        apiClient == null ||
        !vault.isPatientVaultReady ||
        _hasMountedInteractiveStage ||
        _isCheckingServerStatus) {
      return;
    }
    final String? patientId = auth.confirmedAttributionPatientId?.trim();
    if (patientId == null ||
        patientId.isEmpty ||
        vault.activePatientId != patientId ||
        _checkedPatientId == patientId) {
      return;
    }

    _isCheckingServerStatus = true;
    _checkedPatientId = patientId;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _verifyServerOnboardingStatus(
        vault: vault,
        auth: auth,
        apiClient: apiClient,
        expectedPatientId: patientId,
      );
    });
  }

  Future<void> _verifyServerOnboardingStatus({
    required VaultService vault,
    required AuthSessionManager auth,
    required AegisApiClient apiClient,
    required String expectedPatientId,
  }) async {
    try {
      final status = await apiClient.getCascadeStatus();
      if (!mounted ||
          auth.confirmedAttributionPatientId?.trim() != expectedPatientId ||
          vault.activePatientId != expectedPatientId) {
        return;
      }

      if (status.hasActiveCycle &&
          status.activeCycleId != null &&
          status.activeCycleId!.trim().isNotEmpty) {
        final String statusCycleId = status.activeCycleId!.trim();
        final bool isStalePreviousCycleInNeo = vault.isNeoReassessment &&
            ((vault.neoPreviousCycleId != null &&
                    vault.neoPreviousCycleId!.isNotEmpty &&
                    statusCycleId == vault.neoPreviousCycleId) ||
                !status.isNeoReassessment ||
                vault.consiliumHistory.containsKey(statusCycleId));

        if (!isStalePreviousCycleInNeo) {
          await vault.syncOnboardingStateFromServerStatus(
            status,
            expectedPatientId: expectedPatientId,
          );
          if (!mounted ||
              auth.confirmedAttributionPatientId?.trim() != expectedPatientId ||
              vault.activePatientId != expectedPatientId) {
            return;
          }

          if (status.isPrimaryConsiliumCompleted) {
            final reportsResponse =
                await apiClient.getClientReports(cycleId: statusCycleId);
            if (!mounted ||
                auth.confirmedAttributionPatientId?.trim() != expectedPatientId ||
                vault.activePatientId != expectedPatientId) {
              return;
            }
            await vault.recordClientReports(
              cycleId: statusCycleId,
              reports: reportsResponse,
              expectedPatientId: expectedPatientId,
            );
          }
        }
      }

      if (!status.hasPreparatoryAnamnesis && !vault.isAnamnesisSynced) {
        if (vault.hasPendingAnamnesisDraftSync) {
          try {
            await vault.flushPendingAnamnesisDraftSync(
              apiClient: apiClient,
              authSessionManager: auth,
            );
          } catch (_) {}
        }
        try {
          final serverDraft = await apiClient.getAnamnesisDraft();
          if (!mounted ||
              auth.confirmedAttributionPatientId?.trim() != expectedPatientId ||
              vault.activePatientId != expectedPatientId) {
            return;
          }
          await vault.reconcileServerAnamnesisDraft(
            serverDraft,
            expectedPatientId: expectedPatientId,
          );
        } catch (_) {
          // Safe fallback on offline or legacy mock servers returning 404 for /draft
        }
      }
    } catch (_) {
      // Fail closed on network/server failure: preserve local patient Vault state
    } finally {
      if (mounted) {
        setState(() {
          _isCheckingServerStatus = false;
        });
      }
    }
  }

  Widget _buildLoadingScaffold() {
    return const Scaffold(
      key: Key('root_gate_loading_screen'),
      backgroundColor: Color(0xFF0A0E17),
      body: Center(
        child: CircularProgressIndicator(color: Color(0xFF00F0FF)),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final vault = Provider.of<VaultService>(context);
    final auth = _maybeAuth(context);
    final apiClient = _maybeApiClient(context);

    _maybeTriggerAuthInitialization(auth);
    _maybeAlignVaultPatient(vault: vault, auth: auth);

    final String? activeConfirmedId =
        auth?.confirmedAttributionPatientId?.trim();
    if (auth == null || !auth.isAuthenticated || activeConfirmedId == null) {
      _checkedPatientId = null;
      _hasMountedInteractiveStage = false;
    } else if (_checkedPatientId != null &&
        _checkedPatientId != activeConfirmedId) {
      _checkedPatientId = null;
      _hasMountedInteractiveStage = false;
    }

    final AegisOnboardingStage stage = resolveOnboardingStage(
      vault: vault,
      auth: auth,
    );

    if (stage == AegisOnboardingStage.loading) {
      return _buildLoadingScaffold();
    }

    if (stage == AegisOnboardingStage.authentication) {
      _hasMountedInteractiveStage = false;
      return const AegisDevicePairingModal(
        key: ValueKey('onboarding_auth_screen'),
        isOnboardingMode: true,
      );
    }

    if (stage == AegisOnboardingStage.atlas) {
      _hasMountedInteractiveStage = false;
      return const AtlasScreen(key: ValueKey('onboarding_atlas'));
    }

    _maybeScheduleServerVerification(
      vault: vault,
      auth: auth,
      apiClient: apiClient,
    );

    if (_isCheckingServerStatus && !_hasMountedInteractiveStage) {
      return _buildLoadingScaffold();
    }

    _hasMountedInteractiveStage = true;
    final String patientKey = vault.activePatientId ?? 'guest';
    final String cycleKey = vault.anamnesisCycleId ?? 'none';
    final String anamnesisCycleScope = vault.isNeoReassessment
        ? 'neo_${vault.consiliumCycleId ?? 'pending'}'
        : 'initial';

    switch (stage) {
      case AegisOnboardingStage.loading:
        return _buildLoadingScaffold();
      case AegisOnboardingStage.authentication:
        return const AegisDevicePairingModal(
          key: ValueKey('onboarding_auth_screen'),
          isOnboardingMode: true,
        );
      case AegisOnboardingStage.ageGateAndAnamnesis:
        return AnamnesisScreen(
          key: ValueKey('onboarding_anamnesis_${patientKey}_$anamnesisCycleScope'),
          initialPage: 0,
          managedByRootGate: true,
        );
      case AegisOnboardingStage.anamnesisCards:
        final int savedPage =
            (vault.getSystemContext('global')['anamnesis_last_page'] as num?)
                    ?.toInt() ??
                (vault.draftConfirmedCard > 0
                    ? vault.draftConfirmedCard + 1
                    : 1);
        return AnamnesisScreen(
          key: ValueKey('onboarding_anamnesis_${patientKey}_$anamnesisCycleScope'),
          initialPage: savedPage.clamp(1, 16),
          managedByRootGate: true,
        );
      case AegisOnboardingStage.telemetry:
        return SmartWatchImportScreen(
          key: ValueKey('onboarding_telemetry_${patientKey}_$cycleKey'),
          managedByRootGate: true,
        );
      case AegisOnboardingStage.labs:
        return UploadAnalysisScreen(
          key: ValueKey('onboarding_labs_${patientKey}_$cycleKey'),
          managedByRootGate: true,
        );
      case AegisOnboardingStage.primaryConsilium:
        return AegisConsiliumScreen(
          key: ValueKey('onboarding_consilium_${patientKey}_$cycleKey'),
          managedByRootGate: true,
        );
      case AegisOnboardingStage.atlas:
        return const AtlasScreen(key: ValueKey('onboarding_atlas'));
    }
  }
}

class AtlasScreen extends StatefulWidget {
  @visibleForTesting
  final bool? debugToolsEnabledOverride;

  @visibleForTesting
  final bool? serverOwnedAthenaDailyQuestionsOverride;

  const AtlasScreen({
    super.key,
    this.debugToolsEnabledOverride,
    this.serverOwnedAthenaDailyQuestionsOverride,
  });

  @override
  AtlasScreenState createState() => AtlasScreenState();
}

class AtlasScreenState extends State<AtlasScreen> with WidgetsBindingObserver {
  late final AthenaTriggerService _athenaTriggerService;

  bool get _isDebugToolsEnabled =>
      kDebugMode && (widget.debugToolsEnabledOverride ?? true);

  // 1. Храним ссылку на сервис для отписки в dispose
  VitalsMonitorService? _vitalsService;
  AuthSessionManager? _authSessionManager;
  String? _trackedPatientId;
  bool _isLoadingConsilium = false;
  String? _consiliumErrorMessage;
  int _consiliumFetchEpoch = 0;
  bool _isExecutingConsilium = false;
  bool _consiliumIsBusy = false;
  ClientCascadeStatusResponse? _latestCascadeStatus;
  String? _activeConsiliumCycleId;
  String? _stableIdempotencyKey;

  // Authoritative LabLedger synchronization state (patient- and cycle-fenced)
  int _labLedgerFetchEpoch = 0;
  bool _isLoadingLabLedger = false;
  String? _labLedgerErrorMessage;

  // Weekly Consilium state
  int _weeklyConsiliumFetchEpoch = 0;
  bool _isExecutingWeeklyConsilium = false;
  bool _weeklyConsiliumIsBusy = false;
  String? _weeklyConsiliumErrorMessage;
  String? _weeklyFollowupsNotice;
  String? _activeWeeklySprintKey;
  String? _stableWeeklyIdempotencyKey;
  bool _isActivityModalOpen = false;
  bool _isWorkoutModalOpen = false;
  bool _isCriticalModalOpen = false;

  @override
  void initState() {
    super.initState();
    _athenaTriggerService = AthenaTriggerService(
      serverOwnedDailyQuestions: widget.serverOwnedAthenaDailyQuestionsOverride,
    );
    WidgetsBinding.instance.addObserver(this);

    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;

      final vaultService = context.read<VaultService>();
      final timeService = context.read<TimeService>();
      final apiClient = context.read<AegisApiClient>();
      final authManager = context.read<AuthSessionManager>();

      _athenaTriggerService.startMonitoring(
        vaultService: vaultService,
        timeService: timeService,
        apiClient: apiClient,
        authSessionManager: authManager,
        onWeeklyConsiliumAvailable: () {
          _fetchPrimaryConsiliumReports();
        },
      );

      _checkAndShowAthenaWelcome();

      // 2. Сохраняем экземпляр и подписываемся
      _vitalsService = context.read<VitalsMonitorService>();
      _vitalsService?.addListener(_onVitalsStateChanged);

      _authSessionManager = context.read<AuthSessionManager>();
      _trackedPatientId = _authSessionManager?.confirmedAttributionPatientId;
      _authSessionManager?.addListener(_onAuthSessionChanged);

      _fetchPrimaryConsiliumReports();
      _fetchLabLedgerState();
    });
  }

  void _onAuthSessionChanged() {
    if (!mounted) return;
    final currentId = _authSessionManager?.confirmedAttributionPatientId;
    if (currentId != _trackedPatientId) {
      _trackedPatientId = currentId;
      _stableIdempotencyKey = null;
      _activeConsiliumCycleId = null;
      _labLedgerFetchEpoch++;
      _labLedgerErrorMessage = null;
      _isLoadingLabLedger = false;
      _weeklyConsiliumFetchEpoch++;
      _stableWeeklyIdempotencyKey = null;
      _activeWeeklySprintKey = null;
      _weeklyConsiliumErrorMessage = null;
      _weeklyFollowupsNotice = null;
      if (_isExecutingConsilium || _consiliumIsBusy || _isExecutingWeeklyConsilium || _weeklyConsiliumIsBusy) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumIsBusy = false;
          _isExecutingWeeklyConsilium = false;
          _weeklyConsiliumIsBusy = false;
        });
      }
      _fetchPrimaryConsiliumReports();
      _fetchLabLedgerState(force: true);
    }
  }

  /// Synchronizes the server-authoritative LabLedger into the active patient's Vault.
  /// Strictly fenced by patientId, sessionEpoch, and fetchEpoch so late responses
  /// after a patient switch never contaminate another patient's data.
  Future<void> _fetchLabLedgerState({bool force = false}) async {
    if (!mounted) return;

    final authManager = context.read<AuthSessionManager>();
    if (!authManager.isAuthenticated) {
      _isLoadingLabLedger = false;
      _labLedgerErrorMessage = null;
      return;
    }

    final String? patientId = authManager.confirmedAttributionPatientId;
    if (patientId == null) {
      _isLoadingLabLedger = false;
      _labLedgerErrorMessage = null;
      return;
    }

    final apiClient = context.read<AegisApiClient>();
    final vaultService = context.read<VaultService>();
    final int fetchEpoch = ++_labLedgerFetchEpoch;
    final int initialVaultEpoch = vaultService.sessionEpoch;

    _isLoadingLabLedger = true;
    _labLedgerErrorMessage = null;

    try {
      final ledgerState = await apiClient.getLabLedgerState();

      if (!mounted ||
          _labLedgerFetchEpoch != fetchEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        return;
      }

      final String incomingCycleId = ledgerState.cycleId.trim();
      final bool isStalePreviousCycleInNeo = vaultService.isNeoReassessment &&
          incomingCycleId.isNotEmpty &&
          ((vaultService.neoPreviousCycleId != null &&
                  vaultService.neoPreviousCycleId!.isNotEmpty &&
                  incomingCycleId == vaultService.neoPreviousCycleId) ||
              vaultService.consiliumHistory.containsKey(incomingCycleId));
      if (isStalePreviousCycleInNeo) {
        _isLoadingLabLedger = false;
        return;
      }

      vaultService.updateLabLedgerSnapshot(
        ledgerState,
        expectedPatientId: patientId,
        expectedSessionEpoch: initialVaultEpoch,
      );

      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId &&
          vaultService.sessionEpoch == initialVaultEpoch) {
        _isLoadingLabLedger = false;
        _labLedgerErrorMessage = null;
      }
    } on AegisNetworkException catch (e) {
      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        _isLoadingLabLedger = false;
        _labLedgerErrorMessage = 'Network error syncing lab ledger: ${e.message}';
      }
    } on AegisTimeoutException catch (_) {
      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        _isLoadingLabLedger = false;
        _labLedgerErrorMessage = 'Lab ledger sync timed out';
      }
    } on AegisApiException catch (e) {
      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        _isLoadingLabLedger = false;
        _labLedgerErrorMessage = e.message;
      }
    } catch (e) {
      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        _isLoadingLabLedger = false;
        _labLedgerErrorMessage = 'Lab ledger sync error: $e';
      }
    }
  }

  /// Queries Primary Consilium status and client reports without initiating an execution cascade.
  /// Strictly avoids POST /api/v1/client/cascade/run-primary during passive screen viewing.
  Future<void> _fetchPrimaryConsiliumReports({bool force = false}) async {
    if (!mounted) return;

    final authManager = context.read<AuthSessionManager>();
    if (!authManager.isAuthenticated) {
      if (mounted) {
        setState(() {
          _isLoadingConsilium = false;
          _consiliumErrorMessage = null;
        });
      }
      return;
    }

    final String? patientId = authManager.confirmedAttributionPatientId;
    if (patientId == null) {
      if (mounted) {
        setState(() {
          _isLoadingConsilium = false;
          _consiliumErrorMessage = null;
        });
      }
      return;
    }

    final int fetchEpoch = ++_consiliumFetchEpoch;

    setState(() {
      _isLoadingConsilium = true;
      _consiliumErrorMessage = null;
    });

    final apiClient = context.read<AegisApiClient>();
    final vaultService = context.read<VaultService>();

    final int initialVaultEpoch = vaultService.sessionEpoch;

    try {
      final status = await apiClient.getCascadeStatus();

      // Epoch & attribution fence check after getCascadeStatus
      if (!mounted ||
          _consiliumFetchEpoch != fetchEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        return;
      }

      // Reject server status belonging to a different patient
      final statusPatient = status.patientId.trim();
      if (statusPatient.isNotEmpty && statusPatient != patientId) {
        setState(() {
          _isLoadingConsilium = false;
        });
        return;
      }

      // Never allow stale Cycle 1 status to overwrite an active Neo reassessment cycle
      final String? statusCycleId = status.activeCycleId?.trim();
      final bool isStalePreviousCycleInNeo = vaultService.isNeoReassessment &&
          statusCycleId != null &&
          statusCycleId.isNotEmpty &&
          ((vaultService.neoPreviousCycleId != null &&
                  vaultService.neoPreviousCycleId!.isNotEmpty &&
                  statusCycleId == vaultService.neoPreviousCycleId) ||
              !status.isNeoReassessment ||
              vaultService.consiliumHistory.containsKey(statusCycleId));
      if (isStalePreviousCycleInNeo) {
        setState(() {
          _isLoadingConsilium = false;
        });
        return;
      }

      _latestCascadeStatus = status;

      // C3-C2 / C3-C2.2: Reconcile server-reported routine question AND latest
      // server-originated curator message against encrypted per-patient, per-cycle
      // seen-markers before any early return so Atlas open, return-from-chat, and
      // app resume keep the red unread badge accurate without triggering AI calls.
      if (status.hasActiveCycle &&
          statusCycleId != null &&
          statusCycleId.isNotEmpty) {
        vaultService.reconcileServerRoutineQuestionUnread(
          cycleId: statusCycleId,
          hasUnansweredRoutineQuestion: status.hasUnansweredRoutineQuestion,
          activeRoutineQuestionId: status.activeRoutineQuestionId,
          expectedPatientId: patientId,
          expectedSessionEpoch: initialVaultEpoch,
        );
        vaultService.reconcileServerCuratorMessageUnread(
          cycleId: statusCycleId,
          latestCuratorMessageId: status.latestCuratorMessageId,
          expectedPatientId: patientId,
          expectedSessionEpoch: initialVaultEpoch,
        );
      }

      if (status.hasActiveCycle && status.isPrimaryConsiliumCompleted && statusCycleId != null && statusCycleId.isNotEmpty) {
        final bool needsWeeklyHydration = status.isWeeklyConsiliumCompleted &&
            (vaultService.activeWeeklyOverallReport == null ||
                (status.currentWeeklySprintId != null &&
                    status.currentWeeklySprintId!.trim().isNotEmpty &&
                    vaultService.activeWeeklySprintId != status.currentWeeklySprintId!.trim()));
        final bool hasPendingWeeklyOp =
            vaultService.getPendingWeeklyOperationForCycle(statusCycleId) != null;

        if (!force &&
            vaultService.isConsiliumCompleted &&
            vaultService.consiliumCycleId == statusCycleId &&
            !needsWeeklyHydration &&
            !hasPendingWeeklyOp) {
          setState(() {
            _isLoadingConsilium = false;
            _consiliumErrorMessage = null;
          });
          return;
        }

        final reports = await apiClient.getClientReports(cycleId: statusCycleId);

        // Epoch & attribution fence check after getClientReports
        if (!mounted ||
            _consiliumFetchEpoch != fetchEpoch ||
            authManager.confirmedAttributionPatientId != patientId ||
            vaultService.sessionEpoch != initialVaultEpoch) {
          return;
        }

        final bool saved = await vaultService.recordClientReports(
          cycleId: statusCycleId,
          reports: reports,
          expectedPatientId: patientId,
        );

        // Epoch & attribution fence check after vault persistence
        if (!mounted ||
            _consiliumFetchEpoch != fetchEpoch ||
            authManager.confirmedAttributionPatientId != patientId ||
            vaultService.sessionEpoch != initialVaultEpoch) {
          return;
        }

        if (!saved) {
          setState(() {
            _isLoadingConsilium = false;
            _consiliumErrorMessage = 'Failed to securely persist consilium reports locally.';
          });
          return;
        }

        setState(() {
          _isLoadingConsilium = false;
          _consiliumErrorMessage = null;
        });
      } else {
        // Active cycle is pending or not yet completed
        if (statusCycleId != null && statusCycleId.isNotEmpty) {
          final bool marked = await vaultService.markConsiliumPending(
            cycleId: statusCycleId,
            expectedPatientId: patientId,
          );

          if (!mounted ||
              _consiliumFetchEpoch != fetchEpoch ||
              authManager.confirmedAttributionPatientId != patientId ||
              vaultService.sessionEpoch != initialVaultEpoch) {
            return;
          }

          if (!marked) {
            setState(() {
              _isLoadingConsilium = false;
              _consiliumErrorMessage = 'Failed to update consilium status locally.';
            });
            return;
          }
        } else if (vaultService.isConsiliumCompleted) {
          await vaultService.markConsiliumPending(
            cycleId: '',
            expectedPatientId: patientId,
          );

          if (!mounted || _consiliumFetchEpoch != fetchEpoch || authManager.confirmedAttributionPatientId != patientId) {
            return;
          }
        }

        setState(() {
          _isLoadingConsilium = false;
          _consiliumErrorMessage = null;
        });
      }
    } on AegisNetworkException catch (e) {
      if (mounted && _consiliumFetchEpoch == fetchEpoch && authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingConsilium = false;
          _consiliumErrorMessage = 'Network error: ${e.message}';
        });
      }
    } on AegisTimeoutException catch (_) {
      if (mounted && _consiliumFetchEpoch == fetchEpoch && authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingConsilium = false;
          _consiliumErrorMessage = 'Request timed out';
        });
      }
    } on AegisApiException catch (e) {
      if (mounted && _consiliumFetchEpoch == fetchEpoch && authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingConsilium = false;
          _consiliumErrorMessage = e.message;
        });
      }
    } catch (e) {
      if (mounted && _consiliumFetchEpoch == fetchEpoch && authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingConsilium = false;
          _consiliumErrorMessage = 'Error: $e';
        });
      }
    }
  }

  Future<bool> _tryRecoverConsiliumAfterTransientError({
    required AegisApiClient apiClient,
    required VaultService vaultService,
    required AuthSessionManager authManager,
    required int runEpoch,
    required int initialVaultEpoch,
    required String patientId,
    required String requestCycleId,
    required bool isNeoAttempt,
  }) async {
    bool isFenceIntact() =>
        mounted &&
        _consiliumFetchEpoch == runEpoch &&
        authManager.confirmedAttributionPatientId == patientId &&
        vaultService.sessionEpoch == initialVaultEpoch;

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

    if (recoveryStatus.isPrimaryConsiliumCompleted) {
      final reports = await apiClient.getClientReports(cycleId: requestCycleId);
      if (!isFenceIntact()) return false;
      final bool saved = await vaultService.recordClientReports(
        cycleId: requestCycleId,
        reports: reports,
        expectedPatientId: patientId,
      );
      if (!isFenceIntact() || !saved) return false;
      if (isNeoAttempt || recoveryStatus.isNeoReassessment) {
        vaultService.setNeedsNeoWelcome(true);
      }
      _stableIdempotencyKey = null;
      _activeConsiliumCycleId = null;
      setState(() {
        _isExecutingConsilium = false;
        _consiliumErrorMessage = null;
      });
      return true;
    }

    if (recoveryStatus.isNeoReassessment &&
        recoveryStatus.reassessmentStatus == 'prepared') {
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
      final bool saved = await vaultService.recordClientReports(
        cycleId: requestCycleId,
        reports: reports,
        expectedPatientId: patientId,
      );
      if (!isFenceIntact() || !saved) return false;
      vaultService.setNeedsNeoWelcome(true);
      _stableIdempotencyKey = null;
      _activeConsiliumCycleId = null;
      setState(() {
        _isExecutingConsilium = false;
        _consiliumErrorMessage = null;
      });
      return true;
    }

    return false;
  }

  /// Explicitly runs Primary Consilium on user action.
  /// Validates cycle readiness and preparatory context before invoking AI.
  /// Supports two-phase Neo Reassessment activation with unified `run_primary_$cycleId`.
  Future<void> _runPrimaryConsiliumExplicitly() async {
    if (!mounted || _isExecutingConsilium) return;

    final authManager = context.read<AuthSessionManager>();
    if (!authManager.isAuthenticated) {
      if (mounted) {
        setState(() {
          _consiliumErrorMessage = 'Device authentication required.';
        });
      }
      return;
    }

    final String? patientId = authManager.confirmedAttributionPatientId;
    if (patientId == null) {
      if (mounted) {
        setState(() {
          _consiliumErrorMessage = 'Active patient attribution not found.';
        });
      }
      return;
    }

    final int runEpoch = ++_consiliumFetchEpoch;

    setState(() {
      _isExecutingConsilium = true;
      _consiliumIsBusy = false;
      _consiliumErrorMessage = null;
    });

    final apiClient = context.read<AegisApiClient>();
    final vaultService = context.read<VaultService>();
    final int initialVaultEpoch = vaultService.sessionEpoch;
    String? requestCycleId;
    bool isNeoAttempt = vaultService.isNeoReassessment;

    bool isFenceIntact() =>
        mounted &&
        _consiliumFetchEpoch == runEpoch &&
        authManager.confirmedAttributionPatientId == patientId &&
        vaultService.sessionEpoch == initialVaultEpoch;

    try {
      // 1. Verify server readiness
      final status = await apiClient.getCascadeStatus();

      if (!isFenceIntact()) {
        return;
      }

      _latestCascadeStatus = status;

      final statusPatient = status.patientId.trim();
      if (statusPatient.isNotEmpty && statusPatient != patientId) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage =
              'Patient session mismatch while verifying consilium status.';
        });
        return;
      }

      final String? activeCycleId = status.activeCycleId?.trim();
      if (!status.hasActiveCycle ||
          activeCycleId == null ||
          activeCycleId.isEmpty) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage = 'Active medical cycle not found.';
        });
        return;
      }

      if (vaultService.isNeoReassessment &&
          vaultService.neoPreviousCycleId != null &&
          vaultService.neoPreviousCycleId!.isNotEmpty &&
          activeCycleId == vaultService.neoPreviousCycleId) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage =
              'Stale previous cycle status detected during Neo reassessment.';
        });
        return;
      }

      if (!status.hasPreparatoryAnamnesis) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage =
              'Preparatory anamnesis is missing. Please complete and synchronize anamnesis first.';
        });
        return;
      }

      final String cycleId = activeCycleId;
      requestCycleId = cycleId;
      isNeoAttempt = status.isNeoReassessment || vaultService.isNeoReassessment;

      if (status.isPrimaryConsiliumCompleted) {
        // Already completed: recover existing reports without re-running Gemini
        final reports = await apiClient.getClientReports(cycleId: cycleId);

        if (!isFenceIntact()) {
          return;
        }

        final bool saved = await vaultService.recordClientReports(
          cycleId: cycleId,
          reports: reports,
          expectedPatientId: patientId,
        );

        if (!isFenceIntact()) {
          return;
        }

        if (!saved) {
          setState(() {
            _isExecutingConsilium = false;
            _consiliumErrorMessage = 'Failed to securely persist consilium reports locally.';
          });
          return;
        }

        _stableIdempotencyKey = null;
        _activeConsiliumCycleId = null;

        if (mounted) {
          setState(() {
            _isExecutingConsilium = false;
            _consiliumErrorMessage = null;
          });
        }
        return;
      }

      // Branch A: Neo already prepared -> activate directly without re-running Primary Consilium
      if (status.isNeoReassessment && status.reassessmentStatus == 'prepared') {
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
          setState(() {
            _isExecutingConsilium = false;
            _consiliumErrorMessage =
                'Neo consilium activation was not confirmed by the server.';
          });
          return;
        }

        final reports = await apiClient.getClientReports(cycleId: cycleId);

        if (!isFenceIntact()) {
          return;
        }

        final bool saved = await vaultService.recordClientReports(
          cycleId: cycleId,
          reports: reports,
          expectedPatientId: patientId,
        );

        if (!isFenceIntact()) {
          return;
        }

        if (!saved) {
          setState(() {
            _isExecutingConsilium = false;
            _consiliumErrorMessage = 'Failed to securely persist consilium reports locally.';
          });
          return;
        }

        vaultService.setNeedsNeoWelcome(true);
        _stableIdempotencyKey = null;
        _activeConsiliumCycleId = null;

        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage = null;
        });
        return;
      }

      // Branch B: Execute Primary Consilium with unified idempotency key `run_primary_$cycleId`
      if (_activeConsiliumCycleId != cycleId || _stableIdempotencyKey == null) {
        _activeConsiliumCycleId = cycleId;
        _stableIdempotencyKey = 'run_primary_$cycleId';
      }

      final response = await apiClient.runPrimaryConsilium(
        idempotencyKey: _stableIdempotencyKey,
      );

      if (!isFenceIntact()) {
        return;
      }

      if (response.cycleId.trim() != cycleId) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage =
              'Cycle mismatch in Primary Consilium response; activation aborted.';
        });
        return;
      }

      final bool isNeoCycle =
          response.isNeoReassessment || status.isNeoReassessment;
      if (isNeoCycle) {
        // Confirm server actually reached `prepared` (or already `activated`) before activation
        final postRunStatus = await apiClient.getCascadeStatus();
        if (!isFenceIntact()) {
          return;
        }
        final postPatient = postRunStatus.patientId.trim();
        if ((postPatient.isNotEmpty && postPatient != patientId) ||
            !postRunStatus.hasActiveCycle ||
            postRunStatus.activeCycleId?.trim() != cycleId) {
          setState(() {
            _isExecutingConsilium = false;
            _consiliumErrorMessage =
                'Unable to verify Neo reassessment status for activation.';
          });
          return;
        }

        final bool alreadyActivated =
            postRunStatus.isPrimaryConsiliumCompleted ||
            postRunStatus.reassessmentStatus == 'activated';
        final bool isPrepared =
            postRunStatus.isNeoReassessment &&
            postRunStatus.reassessmentStatus == 'prepared';

        if (!alreadyActivated && !isPrepared) {
          setState(() {
            _isExecutingConsilium = false;
            _consiliumErrorMessage =
                'Neo consilium is not prepared for activation (status: ${postRunStatus.reassessmentStatus ?? "unknown"}).';
          });
          return;
        }

        if (!alreadyActivated) {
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
            setState(() {
              _isExecutingConsilium = false;
              _consiliumErrorMessage =
                  'Neo consilium activation was not confirmed by the server.';
            });
            return;
          }
        }
      }

      final allReports = <ClientModelReportResponse>[
        response.overallReport,
        ...response.systemReports.values,
      ];

      final bool saved = await vaultService.recordClientReports(
        cycleId: response.cycleId,
        reports: allReports,
        expectedPatientId: patientId,
      );

      if (!isFenceIntact()) {
        return;
      }

      if (!saved) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage = 'Failed to securely persist consilium reports locally.';
        });
        return;
      }

      if (isNeoCycle) {
        vaultService.setNeedsNeoWelcome(true);
      }

      _stableIdempotencyKey = null;
      _activeConsiliumCycleId = null;

      setState(() {
        _isExecutingConsilium = false;
        _consiliumErrorMessage = null;
      });
    } on AegisConflictException catch (e) {
      if (isFenceIntact()) {
        final lower = e.message.toLowerCase();
        if (lower.contains('lease') ||
            lower.contains('concurrency') ||
            lower.contains('in-flight') ||
            lower.contains('concurrent')) {
          setState(() {
            _isExecutingConsilium = false;
            _consiliumIsBusy = true;
            _consiliumErrorMessage = 'Consilium is temporarily busy: another analysis process holds the execution lock.';
          });
        } else if (lower.contains('anamnesis') || lower.contains('missing')) {
          setState(() {
            _isExecutingConsilium = false;
            _consiliumErrorMessage = 'Preparatory context missing: ${e.message}';
          });
        } else {
          setState(() {
            _isExecutingConsilium = false;
            _consiliumErrorMessage = e.message;
          });
        }
      }
    } on AegisInsufficientScopeException catch (e) {
      if (isFenceIntact()) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage = 'Access denied: missing scope ${e.requiredScope ?? "cascade:run"}.';
        });
      }
    } on AegisNetworkException catch (e) {
      // In case of network drop / socket timeout after server accepted request, verify server status
      try {
        if (requestCycleId != null) {
          final recovered = await _tryRecoverConsiliumAfterTransientError(
            apiClient: apiClient,
            vaultService: vaultService,
            authManager: authManager,
            runEpoch: runEpoch,
            initialVaultEpoch: initialVaultEpoch,
            patientId: patientId,
            requestCycleId: requestCycleId,
            isNeoAttempt: isNeoAttempt,
          );
          if (recovered) return;
        }
      } catch (_) {}

      if (isFenceIntact()) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage = 'Network error: ${e.message}';
        });
      }
    } on AegisTimeoutException catch (_) {
      // In case of timeout after server accepted request, verify server status before erroring
      try {
        if (requestCycleId != null) {
          final recovered = await _tryRecoverConsiliumAfterTransientError(
            apiClient: apiClient,
            vaultService: vaultService,
            authManager: authManager,
            runEpoch: runEpoch,
            initialVaultEpoch: initialVaultEpoch,
            patientId: patientId,
            requestCycleId: requestCycleId,
            isNeoAttempt: isNeoAttempt,
          );
          if (recovered) return;
        }
      } catch (_) {}

      if (isFenceIntact()) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage = 'Consilium execution timed out';
        });
      }
    } on AegisApiException catch (e) {
      if (isFenceIntact()) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage = e.message;
        });
      }
    } catch (e) {
      if (isFenceIntact()) {
        setState(() {
          _isExecutingConsilium = false;
          _consiliumErrorMessage = 'Error: $e';
        });
      }
    }
  }

  /// Explicitly runs Weekly Consilium on user action.
  /// 1. Verifies completed Primary Consilium (blocks launch if not completed).
  /// 2. Resolves current weekly sprint from server state (reports).
  /// 3. Distinguishes replay/retry of current sprint from transition to a new period.
  ///    If transitioning to a new period without an explicit server contract, refuses to guess sprint_id.
  /// 4. Protects against double-tapping, uses stable idempotency key, epoch and patient attribution fencing.
  /// 5. On timeout, checks server reports first via GET before reporting failure or retrying POST.
  Future<void> _runWeeklyConsiliumExplicitly({
    String? targetSprintId,
    bool isNewPeriod = false,
  }) async {
    if (!mounted || _isExecutingWeeklyConsilium) return;

    final authManager = context.read<AuthSessionManager>();
    if (!authManager.isAuthenticated) {
      if (mounted) {
        setState(() {
          _weeklyConsiliumErrorMessage = 'Device authentication required.';
        });
      }
      return;
    }

    final String? patientId = authManager.confirmedAttributionPatientId;
    if (patientId == null) {
      if (mounted) {
        setState(() {
          _weeklyConsiliumErrorMessage = 'Active patient attribution not found.';
        });
      }
      return;
    }

    final int runEpoch = ++_weeklyConsiliumFetchEpoch;

    setState(() {
      _isExecutingWeeklyConsilium = true;
      _weeklyConsiliumIsBusy = false;
      _weeklyConsiliumErrorMessage = null;
    });

    final apiClient = context.read<AegisApiClient>();
    final vaultService = context.read<VaultService>();
    final int initialVaultEpoch = vaultService.sessionEpoch;
    String? requestCycleId;
    String? expectedSprintId;

    try {
      // 1. Verify server status and readiness
      final status = await apiClient.getCascadeStatus();

      if (!mounted) return;
      if (_weeklyConsiliumFetchEpoch != runEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
        });
        return;
      }

      _latestCascadeStatus = status;

      final statusPatient = status.patientId.trim();
      if (statusPatient.isNotEmpty && statusPatient != patientId) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          _weeklyConsiliumErrorMessage =
              'Patient attribution mismatch on server status. Operation aborted.';
        });
        return;
      }

      if (!status.hasActiveCycle || status.activeCycleId == null) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          _weeklyConsiliumErrorMessage = 'Active medical cycle not found.';
        });
        return;
      }

      if (!status.isPrimaryConsiliumCompleted) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          _weeklyConsiliumErrorMessage =
              'Weekly Consilium requires server-confirmed Primary Consilium completion for the active cycle. Please complete Primary Consilium first.';
        });
        return;
      }

      final String cycleId = status.activeCycleId!;
      requestCycleId = cycleId;

      // 2. Query published server reports to determine current weekly sprint
      final existingReports = await apiClient.getClientReports(cycleId: cycleId);

      if (!mounted) return;
      if (_weeklyConsiliumFetchEpoch != runEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
        });
        return;
      }

      final existingWeeklyOverall = existingReports
          .where((r) => r.reportType == 'weekly_user_overall_report')
          .toList();

      String? sprintIdToRun;
      if (isNewPeriod) {
        // Explicit request to transition to next weekly period (Week 2+)
        if (targetSprintId != null && targetSprintId.trim().isNotEmpty) {
          sprintIdToRun = targetSprintId.trim();
        } else {
          // Verify server lifecycle contract for next period
          if (!status.canStartNextSprint) {
            setState(() {
              _isExecutingWeeklyConsilium = false;
              _weeklyConsiliumErrorMessage =
                  'Early launch blocked: next weekly sprint period has not elapsed yet (168h boundary). Next weekly sprint contract unavailable: server status does not provide next period scheduling. Refusing to guess sprint_id.';
            });
            return;
          }
          if (status.nextSprintId == null || status.nextSprintId!.trim().isEmpty) {
            setState(() {
              _isExecutingWeeklyConsilium = false;
              _weeklyConsiliumErrorMessage =
                  'Next weekly sprint contract unavailable: server status does not provide next period scheduling. Refusing to guess sprint_id.';
            });
            return;
          }
          sprintIdToRun = status.nextSprintId!.trim();
        }
      } else {
        if (targetSprintId != null && targetSprintId.trim().isNotEmpty) {
          sprintIdToRun = targetSprintId.trim();
        } else if (existingWeeklyOverall.isNotEmpty) {
          // Safe replay of existing completed sprint (does not require can_start_next_sprint == true)
          sprintIdToRun = existingWeeklyOverall.last.sprintId ?? status.currentWeeklySprintId;
        } else {
          // Initial launch (Week 1): strictly use server lifecycle contract
          if (!status.canStartNextSprint) {
            setState(() {
              _isExecutingWeeklyConsilium = false;
              _weeklyConsiliumErrorMessage =
                  'Early launch blocked: weekly sprint schedule boundary has not elapsed yet (168h boundary). Next weekly sprint contract unavailable: server status does not provide next period scheduling. Refusing to guess sprint_id.';
            });
            return;
          }
          if (status.nextSprintId == null || status.nextSprintId!.trim().isEmpty) {
            setState(() {
              _isExecutingWeeklyConsilium = false;
              _weeklyConsiliumErrorMessage =
                  'Next weekly sprint contract unavailable: server status does not provide next period scheduling. Refusing to guess sprint_id.';
            });
            return;
          }
          sprintIdToRun = status.nextSprintId!.trim();
        }
      }

      expectedSprintId = sprintIdToRun ?? 'sprint_${cycleId}_w1';

      // 3. Stable idempotency key across retries of the same operation
      // Prefer persisted key if resuming an unfinished pending weekly op for the exact same (patientId, cycleId, sprintId).
      final existingPendingWeekly =
          vaultService.getPendingWeeklyOperationForCycle(cycleId);
      String keySprint = sprintIdToRun ?? 'w1';
      if (keySprint.startsWith('sprint_${cycleId}_')) {
        keySprint = keySprint.substring('sprint_${cycleId}_'.length);
      }
      if (existingPendingWeekly != null &&
          existingPendingWeekly.sprintId == expectedSprintId &&
          existingPendingWeekly.patientId == patientId) {
        _activeWeeklySprintKey = keySprint;
        _stableWeeklyIdempotencyKey = existingPendingWeekly.idempotencyKey;
      } else if (_activeWeeklySprintKey != keySprint ||
          _stableWeeklyIdempotencyKey == null) {
        _activeWeeklySprintKey = keySprint;
        _stableWeeklyIdempotencyKey = 'atlas_weekly_${cycleId}_$keySprint';
      }

      // 3b. Pre-POST server completion guard: if expectedSprintId is ALREADY complete
      // on the server and either missing locally or recovering an uncertain pending op,
      // recover directly from GET /reports/client with 0 new POST /run-weekly calls.
      final bool isRecoveringMissingOrPendingSprint =
          vaultService.activeWeeklySprintId != expectedSprintId ||
              (existingPendingWeekly != null &&
                  existingPendingWeekly.sprintId == expectedSprintId);
      if (isRecoveringMissingOrPendingSprint) {
        final bool recoveredPrePost = await _trySaveWeeklyFromReportsList(
          reports: existingReports,
          requestCycleId: cycleId,
          expectedSprintId: expectedSprintId,
          patientId: patientId,
          runEpoch: runEpoch,
          initialVaultEpoch: initialVaultEpoch,
          authManager: authManager,
          vaultService: vaultService,
        );
        if (recoveredPrePost) {
          return;
        }
      }

      // 3c. Persist lightweight encrypted PendingWeeklyOperation before network POST
      final String nowIso = DateTime.now().toUtc().toIso8601String();
      final pendingOp = PendingWeeklyOperation(
        patientId: patientId,
        cycleId: cycleId,
        sprintId: expectedSprintId,
        sprintNumber: status.weeklySprintNumber,
        idempotencyKey: _stableWeeklyIdempotencyKey!,
        status: 'in_flight',
        startedAtUtc: existingPendingWeekly?.startedAtUtc ?? nowIso,
        updatedAtUtc: nowIso,
      );
      await vaultService.savePendingWeeklyOperation(
        pendingOp,
        expectedPatientId: patientId,
        expectedSessionEpoch: initialVaultEpoch,
      );

      if (!mounted) return;
      if (_weeklyConsiliumFetchEpoch != runEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
        });
        return;
      }

      // 4. Execute Weekly Consilium on server
      final response = await apiClient.runWeeklyConsilium(
        cycleId: cycleId,
        sprintId: sprintIdToRun,
        idempotencyKey: _stableWeeklyIdempotencyKey,
      );

      if (!mounted) return;
      if (_weeklyConsiliumFetchEpoch != runEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
        });
        return;
      }

      // 5. Securely persist to patient-scoped vault
      final bool saved = await vaultService.recordWeeklyClientReports(
        cycleId: response.cycleId,
        sprintId: response.sprintId,
        sprintNumber: response.sprintNumber,
        reportDate: response.reportDate,
        overallReport: response.overallReport,
        systemReports: response.systemReports,
        expectedPatientId: patientId,
      );

      if (!mounted) return;
      if (_weeklyConsiliumFetchEpoch != runEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
        });
        return;
      }

      if (!saved) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          _weeklyConsiliumErrorMessage =
              'Failed to securely persist weekly consilium reports locally.';
        });
        return;
      }

      _stableWeeklyIdempotencyKey = null;
      _activeWeeklySprintKey = null;

      setState(() {
        _isExecutingWeeklyConsilium = false;
        _weeklyConsiliumErrorMessage = null;
        _weeklyFollowupsNotice =
            'Step A completed (${response.sprintId}). Background Athena follow-ups (Step B/C) continue asynchronously on the server.';
      });
    } on AegisConflictException catch (e) {
      if (mounted) {
        final bool fenceOk = _weeklyConsiliumFetchEpoch == runEpoch &&
            authManager.confirmedAttributionPatientId == patientId &&
            vaultService.sessionEpoch == initialVaultEpoch;
        final lower = e.message.toLowerCase();
        final bool isBusyLease = lower.contains('lease') ||
            lower.contains('concurrency') ||
            lower.contains('in-flight') ||
            lower.contains('in progress') ||
            lower.contains('concurrent') ||
            lower.contains('lock');
        if (fenceOk && !isBusyLease) {
          await vaultService.clearPendingWeeklyOperation(
            expectedPatientId: patientId,
            expectedSessionEpoch: initialVaultEpoch,
          );
        }
        if (mounted) {
          setState(() {
            _isExecutingWeeklyConsilium = false;
            if (fenceOk) {
              if (isBusyLease) {
                _weeklyConsiliumIsBusy = true;
                _weeklyConsiliumErrorMessage =
                    'Weekly Consilium is temporarily busy: another analysis process holds the execution lock.';
              } else {
                _weeklyConsiliumErrorMessage = e.message;
              }
            }
          });
        }
      }
    } on AegisInsufficientScopeException catch (e) {
      if (_weeklyConsiliumFetchEpoch == runEpoch &&
          authManager.confirmedAttributionPatientId == patientId &&
          vaultService.sessionEpoch == initialVaultEpoch) {
        await vaultService.clearPendingWeeklyOperation(
          expectedPatientId: patientId,
          expectedSessionEpoch: initialVaultEpoch,
        );
      }
      if (mounted) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          if (_weeklyConsiliumFetchEpoch == runEpoch &&
              authManager.confirmedAttributionPatientId == patientId &&
              vaultService.sessionEpoch == initialVaultEpoch) {
            _weeklyConsiliumErrorMessage =
                'Access denied: missing scope ${e.requiredScope ?? "cascade:run"}.';
          }
        });
      }
    } on AegisNetworkException catch (e) {
      if (expectedSprintId != null && requestCycleId != null) {
        final bool recovered = await _tryRecoverWeeklyFromServer(
          apiClient: apiClient,
          authManager: authManager,
          vaultService: vaultService,
          patientId: patientId,
          requestCycleId: requestCycleId,
          expectedSprintId: expectedSprintId,
          runEpoch: runEpoch,
          initialVaultEpoch: initialVaultEpoch,
        );
        if (recovered) return;

        // Preserve pending weekly state as uncertain_timeout for safe recovery/restart
        final existingOp = vaultService.getPendingWeeklyOperationForCycle(requestCycleId);
        if (existingOp != null &&
            _weeklyConsiliumFetchEpoch == runEpoch &&
            authManager.confirmedAttributionPatientId == patientId &&
            vaultService.sessionEpoch == initialVaultEpoch) {
          await vaultService.savePendingWeeklyOperation(
            existingOp.copyWith(
              status: 'uncertain_timeout',
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
              lastError: 'Network error: ${e.message}',
            ),
            expectedPatientId: patientId,
            expectedSessionEpoch: initialVaultEpoch,
          );
        }
      }

      if (mounted) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          if (_weeklyConsiliumFetchEpoch == runEpoch &&
              authManager.confirmedAttributionPatientId == patientId &&
              vaultService.sessionEpoch == initialVaultEpoch) {
            _weeklyConsiliumErrorMessage =
                'Network error: ${e.message}. Step A may still be running on server — tap Check Weekly Status before retrying.';
          }
        });
      }
    } on AegisTimeoutException catch (_) {
      if (expectedSprintId != null && requestCycleId != null) {
        final bool recovered = await _tryRecoverWeeklyFromServer(
          apiClient: apiClient,
          authManager: authManager,
          vaultService: vaultService,
          patientId: patientId,
          requestCycleId: requestCycleId,
          expectedSprintId: expectedSprintId,
          runEpoch: runEpoch,
          initialVaultEpoch: initialVaultEpoch,
        );
        if (recovered) return;

        // Preserve pending weekly state as uncertain_timeout for safe recovery/restart
        final existingOp = vaultService.getPendingWeeklyOperationForCycle(requestCycleId);
        if (existingOp != null &&
            _weeklyConsiliumFetchEpoch == runEpoch &&
            authManager.confirmedAttributionPatientId == patientId &&
            vaultService.sessionEpoch == initialVaultEpoch) {
          await vaultService.savePendingWeeklyOperation(
            existingOp.copyWith(
              status: 'uncertain_timeout',
              updatedAtUtc: DateTime.now().toUtc().toIso8601String(),
              lastError: 'Timeout waiting for Step A ($expectedSprintId)',
            ),
            expectedPatientId: patientId,
            expectedSessionEpoch: initialVaultEpoch,
          );
        }
      }

      if (mounted) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          if (_weeklyConsiliumFetchEpoch == runEpoch &&
              authManager.confirmedAttributionPatientId == patientId &&
              vaultService.sessionEpoch == initialVaultEpoch) {
            _weeklyConsiliumErrorMessage = expectedSprintId != null
                ? 'Weekly consilium execution timed out. Results for $expectedSprintId not confirmed on server yet (Step A may still be in progress).'
                : 'Weekly consilium execution timed out';
          }
        });
      }
    } on AegisApiException catch (e) {
      if (_weeklyConsiliumFetchEpoch == runEpoch &&
          authManager.confirmedAttributionPatientId == patientId &&
          vaultService.sessionEpoch == initialVaultEpoch) {
        await vaultService.clearPendingWeeklyOperation(
          expectedPatientId: patientId,
          expectedSessionEpoch: initialVaultEpoch,
        );
      }
      if (mounted) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          if (_weeklyConsiliumFetchEpoch == runEpoch &&
              authManager.confirmedAttributionPatientId == patientId &&
              vaultService.sessionEpoch == initialVaultEpoch) {
            _weeklyConsiliumErrorMessage = e.message;
          }
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _isExecutingWeeklyConsilium = false;
          if (_weeklyConsiliumFetchEpoch == runEpoch &&
              authManager.confirmedAttributionPatientId == patientId &&
              vaultService.sessionEpoch == initialVaultEpoch) {
            _weeklyConsiliumErrorMessage = 'Error: $e';
          }
        });
      }
    }
  }

  Future<bool> _trySaveWeeklyFromReportsList({
    required List<ClientModelReportResponse> reports,
    required String requestCycleId,
    required String expectedSprintId,
    required String patientId,
    required int runEpoch,
    required int initialVaultEpoch,
    required AuthSessionManager authManager,
    required VaultService vaultService,
  }) async {
    // STRICT: Recover only reports belonging to the exact expected sprint_id. Never fall back to another sprint.
    final matchingOverall = reports
        .where((r) =>
            r.reportType == 'weekly_user_overall_report' &&
            r.sprintId == expectedSprintId &&
            (r.cycleId.isEmpty || r.cycleId == requestCycleId))
        .firstOrNull;
    if (matchingOverall == null) return false;

    final sysReports = <String, ClientModelReportResponse>{};
    for (final r in reports) {
      if (r.sprintId == expectedSprintId &&
          (r.cycleId.isEmpty || r.cycleId == requestCycleId) &&
          r.reportType.startsWith('system_user_report_')) {
        final k = r.reportType.substring('system_user_report_'.length);
        sysReports[k] = r;
      }
    }
    if (sysReports.length != 8) return false;

    final dynamic rawNum = matchingOverall.content.metrics['sprint_number'];
    final int sprintNum = rawNum is int
        ? rawNum
        : (rawNum is num ? rawNum.toInt() : 1);
    final bool saved = await vaultService.recordWeeklyClientReports(
      cycleId: requestCycleId,
      sprintId: expectedSprintId,
      sprintNumber: sprintNum,
      reportDate: matchingOverall.content.reportDate ?? '',
      overallReport: matchingOverall,
      systemReports: sysReports,
      expectedPatientId: patientId,
    );
    if (saved &&
        mounted &&
        _weeklyConsiliumFetchEpoch == runEpoch &&
        authManager.confirmedAttributionPatientId == patientId &&
        vaultService.sessionEpoch == initialVaultEpoch) {
      _stableWeeklyIdempotencyKey = null;
      _activeWeeklySprintKey = null;
      setState(() {
        _isExecutingWeeklyConsilium = false;
        _weeklyConsiliumIsBusy = false;
        _weeklyConsiliumErrorMessage = null;
        _weeklyFollowupsNotice =
            'Step A recovered from server ($expectedSprintId). Background Athena follow-ups (Step B/C) continue asynchronously on the server.';
      });
      return true;
    }
    return false;
  }

  Future<bool> _tryRecoverWeeklyFromServer({
    required AegisApiClient apiClient,
    required AuthSessionManager authManager,
    required VaultService vaultService,
    required String patientId,
    required String requestCycleId,
    required String expectedSprintId,
    required int runEpoch,
    required int initialVaultEpoch,
  }) async {
    try {
      if (!mounted ||
          _weeklyConsiliumFetchEpoch != runEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        return false;
      }
      final status = await apiClient.getCascadeStatus();
      if (!mounted ||
          _weeklyConsiliumFetchEpoch != runEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        return false;
      }
      final statusPatient = status.patientId.trim();
      if (statusPatient.isNotEmpty && statusPatient != patientId) {
        return false;
      }
      if (!status.hasActiveCycle || status.activeCycleId != requestCycleId) {
        return false;
      }
      _latestCascadeStatus = status;
      final reports = await apiClient.getClientReports(cycleId: requestCycleId);
      if (!mounted ||
          _weeklyConsiliumFetchEpoch != runEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        return false;
      }
      return await _trySaveWeeklyFromReportsList(
        reports: reports,
        requestCycleId: requestCycleId,
        expectedSprintId: expectedSprintId,
        patientId: patientId,
        runEpoch: runEpoch,
        initialVaultEpoch: initialVaultEpoch,
        authManager: authManager,
        vaultService: vaultService,
      );
    } catch (_) {
      return false;
    }
  }

  /// Read-only status check for an unfinished Weekly Consilium operation (0 POST calls).
  /// Strictly fenced by patientId, sessionEpoch, cycleId, and sprintId.
  Future<bool> _checkPendingWeeklyStatus() async {
    if (!mounted || _isExecutingWeeklyConsilium) return false;
    final authManager = context.read<AuthSessionManager>();
    final vaultService = context.read<VaultService>();
    final apiClient = context.read<AegisApiClient>();
    final String? patientId = authManager.confirmedAttributionPatientId;
    if (!authManager.isAuthenticated || patientId == null) return false;

    final pendingOp = vaultService.pendingWeeklyOperation;
    if (pendingOp == null || pendingOp.patientId != patientId) {
      await _fetchPrimaryConsiliumReports(force: true);
      return vaultService.activeWeeklyOverallReport != null;
    }

    final int runEpoch = ++_weeklyConsiliumFetchEpoch;
    final int initialVaultEpoch = vaultService.sessionEpoch;
    setState(() {
      _isExecutingWeeklyConsilium = true;
      _weeklyConsiliumErrorMessage = null;
    });

    final bool recovered = await _tryRecoverWeeklyFromServer(
      apiClient: apiClient,
      authManager: authManager,
      vaultService: vaultService,
      patientId: patientId,
      requestCycleId: pendingOp.cycleId,
      expectedSprintId: pendingOp.sprintId,
      runEpoch: runEpoch,
      initialVaultEpoch: initialVaultEpoch,
    );

    if (recovered) return true;

    if (mounted &&
        _weeklyConsiliumFetchEpoch == runEpoch &&
        authManager.confirmedAttributionPatientId == patientId &&
        vaultService.sessionEpoch == initialVaultEpoch) {
      setState(() {
        _isExecutingWeeklyConsilium = false;
        _weeklyConsiliumErrorMessage =
            'Weekly Consilium (${pendingOp.sprintId}) is not confirmed on server yet. Step A may still be running or did not complete.';
      });
    }
    return false;
  }

  @visibleForTesting
  Future<bool> checkPendingWeeklyStatusForTesting() => _checkPendingWeeklyStatus();

  @visibleForTesting
  Future<void> runWeeklyConsiliumForTesting({
    String? targetSprintId,
    bool isNewPeriod = false,
  }) =>
      _runWeeklyConsiliumExplicitly(
        targetSprintId: targetSprintId,
        isNewPeriod: isNewPeriod,
      );

  void _onVitalsStateChanged() {
    if (!mounted) return;

    final state = _vitalsService?.currentState;

    if (state == AlertState.waitingUserResponse && !_isActivityModalOpen) {
      _isActivityModalOpen = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) {
          VitalsActivityCheckModal.show(context).then((_) {
            _isActivityModalOpen = false;
          });
        }
      });
    } else if (state == AlertState.workoutActive && !_isWorkoutModalOpen) {
      _isWorkoutModalOpen = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) {
          WorkoutSessionModal.show(
            context,
            debugToolsEnabledOverride: widget.debugToolsEnabledOverride,
          ).then((_) {
            _isWorkoutModalOpen = false;
          });
        }
      });
    } else if (state == AlertState.criticalAnomaly && !_isCriticalModalOpen) {
      _isCriticalModalOpen = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) {
          _showCriticalAnomalyDialog().then((_) {
            _isCriticalModalOpen = false;
          });
        }
      });
    }
  }

  Future<void> _showCriticalAnomalyDialog() async {
    final reason = _vitalsService?.criticalAnomalyReason ??
        "Возможная потеря сигнала: пульс 0 уд/мин зафиксирован более 2 минут.";

    await showDialog(
      context: context,
      barrierDismissible: false,
      builder: (dialogCtx) => AlertDialog(
        backgroundColor: const Color(0xFF161B22),
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(16),
          side: const BorderSide(color: Colors.amberAccent, width: 2),
        ),
        title: const Row(
          children: [
            Icon(Icons.sensors_off_rounded, color: Colors.amberAccent, size: 28),
            SizedBox(width: 10),
            Expanded(
              child: Text(
                "ПРОВЕРКА СВЯЗИ С ДАТЧИКОМ",
                style: TextStyle(
                  color: Colors.amberAccent,
                  fontWeight: FontWeight.bold,
                  fontSize: 16,
                ),
              ),
            ),
          ],
        ),
        content: Text(
          "$reason\n\nУбедитесь, что смарт-часы плотно прилегают к запястью и датчик чист. Автоматический вызов экстренных служб отключен. При ухудшении самочувствия вы можете вызвать помощь вручную.",
          style: const TextStyle(color: Colors.white, fontSize: 14),
        ),
        actions: [
          TextButton(
            onPressed: () {
              Navigator.of(dialogCtx).pop();
              _vitalsService?.resetToIdle();
            },
            child: const Text("Датчик поправлен / Сброс", style: TextStyle(color: Colors.cyanAccent)),
          ),
          ElevatedButton(
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFF21262D),
              foregroundColor: Colors.white70,
            ),
            onPressed: () {
              Navigator.of(dialogCtx).pop();
              _vitalsService?.resetToIdle();
              EmergencyMedicalModal.show(context);
            },
            child: const Text("Нужна помощь"),
          ),
        ],
      ),
    );
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    // 4. Обязательно отписываемся от слушателей
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    _vitalsService?.removeListener(_onVitalsStateChanged);
    _athenaTriggerService.dispose();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed && mounted) {
      _fetchPrimaryConsiliumReports(force: true);
      _fetchLabLedgerState(force: true);
    }
  }

  @visibleForTesting
  void openTimeControlsForTesting(BuildContext context) =>
      _openTimeControls(context);

  // 🕒 TIME CONTROL MODAL SHEET (Strictly restricted to debug mode)
  void _openTimeControls(BuildContext context) {
    if (!_isDebugToolsEnabled) return;
    showModalBottomSheet(
      context: context,
      backgroundColor: const Color(0xFF0D1117),
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
        side: BorderSide(color: Colors.cyanAccent, width: 1),
      ),
      builder: (context) {
        return Padding(
          padding: const EdgeInsets.all(20.0),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Container(
                width: 40,
                height: 4,
                decoration: BoxDecoration(
                  color: Colors.white24,
                  borderRadius: BorderRadius.circular(2),
                ),
              ),
              const SizedBox(height: 15),
              const Text(
                "VIRTUAL TIME CONTROL",
                style: TextStyle(
                  color: Colors.cyanAccent,
                  fontSize: 12,
                  fontWeight: FontWeight.bold,
                  letterSpacing: 1.2,
                ),
              ),
              const SizedBox(height: 20),

              // Debug time control panel (strictly debug-only)
              DebugTimePanel(
                debugToolsEnabledOverride: widget.debugToolsEnabledOverride,
              ),

              const SizedBox(height: 20),
            ],
          ),
        );
      },
    );
  }
  void _openVitalsSheet(BuildContext context) {
    showModalBottomSheet(
      context: context,
      backgroundColor: const Color(0xFF0D1117),
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
        side: BorderSide(color: Colors.greenAccent, width: 1),
      ),
      builder: (context) {
        return Padding(
          padding: const EdgeInsets.all(20.0),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Container(
                width: 40,
                height: 4,
                decoration: BoxDecoration(
                  color: Colors.white24,
                  borderRadius: BorderRadius.circular(2),
                ),
              ),
              const SizedBox(height: 15),
              const Text(
                "SMART WATCH VITALS",
                style: TextStyle(
                  color: Colors.greenAccent,
                  fontSize: 12,
                  fontWeight: FontWeight.bold,
                  letterSpacing: 1.2,
                ),
              ),
              const SizedBox(height: 20),

              // Insert vitals header card here
              const VitalsHeaderCard(),

              const SizedBox(height: 20),
            ],
          ),
        );
      },
    );
  }

  /// Automatic sheet show on first visit to the main screen after Consilium
  void _checkAndShowAthenaWelcome() {
    final vault = Provider.of<VaultService>(context, listen: false);

    // 🛡️ STAGE 8B: NEO REASSESSMENT WELCOME SHEET
    if (vault.needsNeoWelcome) {
      vault.markNeoWelcomeShown();
      AthenaWelcomeSheet.show(
        context,
        isNeoReassessment: true,
        onConnect: () {
          if (mounted) {
            Navigator.push(
              context,
              MaterialPageRoute(builder: (context) => const CuratorChatScreen()),
            );
          }
        },
      );
      return;
    }

    AuthSessionManager? auth;
    try {
      auth = Provider.of<AuthSessionManager>(context, listen: false);
    } catch (_) {
      auth = null;
    }

    final Map<String, dynamic> globalFolder = vault.getSystemContext('global');
    final bool alreadyShown = globalFolder['athena_welcomed'] == true;

    // Show normal Meet Athena ONLY after confirmed Primary Consilium completion
    final bool isCascadeFinished = isPrimaryConsiliumConfirmed(
      vault: vault,
      auth: auth,
    );

    // The sheet is shown ONLY if the cascade is completed AND the sheet hasn't been shown yet
    if (isCascadeFinished && !alreadyShown) {
      vault.updateSystemFolder('global', {
        'athena_welcomed': true,
      });

      AthenaWelcomeSheet.show(
        context,
        onConnect: () {
          if (mounted) {
            Navigator.push(
              context,
              MaterialPageRoute(builder: (context) => const CuratorChatScreen()),
            );
          }
        },
      );
    }
  }

  String _getSystemFileName(String key) {
    switch (key) {
      case 'cvs': return 'assets/images/circulationsystem.png';
      case 'gi_tract': return 'assets/images/stomack.png';
      case 'respiratory': return 'assets/images/lungs.png';
      case 'nervous': return 'assets/images/nervesystem.png';
      case 'musculoskeletal': return 'assets/images/bonesystem.png';
      case 'kidneys': return 'assets/images/kidneys.png';
      case 'immune_blood': return 'assets/images/lymphaticsystem.png';
      case 'endocrine': return 'assets/images/endocrynesystem.png';
      default: return 'assets/images/allsystems.png';
    }
  }

  Widget _buildConsiliumStatusBadge(VaultService vault) {
    if (_isExecutingConsilium) {
      return Container(
        key: const Key('consilium_status_executing'),
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
        decoration: BoxDecoration(
          color: const Color(0xFF0D1117).withOpacity(0.85),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(color: Colors.purpleAccent.withOpacity(0.6), width: 1),
        ),
        child: const Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            SizedBox(
              width: 10,
              height: 10,
              child: CircularProgressIndicator(strokeWidth: 1.5, color: Colors.purpleAccent),
            ),
            SizedBox(width: 6),
            Text(
              "Выполняется первичный консилиум...",
              style: TextStyle(color: Colors.purpleAccent, fontSize: 10),
            ),
          ],
        ),
      );
    }

    if (_consiliumIsBusy) {
      return GestureDetector(
        key: const Key('consilium_status_busy'),
        onTap: () => _runPrimaryConsiliumExplicitly(),
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
          decoration: BoxDecoration(
            color: const Color(0xFF0D1117).withOpacity(0.85),
            borderRadius: BorderRadius.circular(12),
            border: Border.all(color: Colors.amberAccent.withOpacity(0.6), width: 1),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Icon(Icons.hourglass_bottom_rounded, color: Colors.amberAccent, size: 12),
              const SizedBox(width: 6),
              Text(
                "Временно занят (409) • Нажмите для повтора",
                style: TextStyle(color: Colors.amberAccent.withOpacity(0.9), fontSize: 10),
              ),
            ],
          ),
        ),
      );
    }

    if (_isLoadingConsilium) {
      return Container(
        key: const Key('consilium_status_loading'),
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
        decoration: BoxDecoration(
          color: const Color(0xFF0D1117).withOpacity(0.85),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(color: Colors.cyanAccent.withOpacity(0.5), width: 1),
        ),
        child: const Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            SizedBox(
              width: 10,
              height: 10,
              child: CircularProgressIndicator(strokeWidth: 1.5, color: Colors.cyanAccent),
            ),
            SizedBox(width: 6),
            Text(
              "Синхронизация консилиума...",
              style: TextStyle(color: Colors.cyanAccent, fontSize: 10),
            ),
          ],
        ),
      );
    }

    if (_consiliumErrorMessage != null) {
      return GestureDetector(
        key: const Key('consilium_status_error'),
        onTap: () => _fetchPrimaryConsiliumReports(force: true),
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
          decoration: BoxDecoration(
            color: const Color(0xFF0D1117).withOpacity(0.85),
            borderRadius: BorderRadius.circular(12),
            border: Border.all(color: Colors.amberAccent.withOpacity(0.6), width: 1),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Icon(Icons.sync_problem_rounded, color: Colors.amberAccent, size: 12),
              const SizedBox(width: 6),
              Text(
                "Связь прервана (нажмите для повтора)",
                style: TextStyle(color: Colors.amberAccent.withOpacity(0.9), fontSize: 10),
              ),
            ],
          ),
        ),
      );
    }

    if (_isExecutingWeeklyConsilium) {
      return Container(
        key: const Key('weekly_consilium_status_executing'),
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
        decoration: BoxDecoration(
          color: const Color(0xFF0D1117).withOpacity(0.85),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(color: Colors.greenAccent.withOpacity(0.6), width: 1),
        ),
        child: const Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            SizedBox(
              width: 10,
              height: 10,
              child: CircularProgressIndicator(strokeWidth: 1.5, color: Colors.greenAccent),
            ),
            SizedBox(width: 6),
            Text(
              "Выполняется Weekly консилиум...",
              style: TextStyle(color: Colors.greenAccent, fontSize: 10),
            ),
          ],
        ),
      );
    }

    if (vault.isConsiliumCompleted) {
      final String label = vault.isWeeklyConsiliumCompleted
          ? "Weekly ${vault.activeWeeklySprintId ?? 'W1'} сформирован"
          : "Консилиум сформирован";
      return GestureDetector(
        key: const Key('consilium_status_ready'),
        onTap: () => _showCascadeCoreVault(context),
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
          decoration: BoxDecoration(
            color: const Color(0xFF0D1117).withOpacity(0.85),
            borderRadius: BorderRadius.circular(12),
            border: Border.all(color: Colors.greenAccent.withOpacity(0.6), width: 1),
          ),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Icon(Icons.verified_outlined, color: Colors.greenAccent, size: 12),
              const SizedBox(width: 6),
              Text(
                label,
                style: const TextStyle(color: Colors.greenAccent, fontSize: 10, fontWeight: FontWeight.bold),
              ),
            ],
          ),
        ),
      );
    }

    final bool isReadyToRun = _latestCascadeStatus?.hasPreparatoryAnamnesis == true;
    return GestureDetector(
      key: const Key('consilium_status_pending'),
      onTap: () {
        if (isReadyToRun) {
          _showCascadeCoreVault(context);
        } else {
          _fetchPrimaryConsiliumReports();
        }
      },
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
        decoration: BoxDecoration(
          color: const Color(0xFF0D1117).withOpacity(0.85),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(
            color: isReadyToRun ? Colors.cyanAccent.withOpacity(0.6) : Colors.white24,
            width: 1,
          ),
        ),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(
              isReadyToRun ? Icons.play_circle_outline_rounded : Icons.hourglass_empty_rounded,
              color: isReadyToRun ? Colors.cyanAccent : Colors.white54,
              size: 12,
            ),
            const SizedBox(width: 6),
            const Text(
              "Ожидание первичного консилиума",
              style: TextStyle(color: Colors.white70, fontSize: 10),
            ),
          ],
        ),
      ),
    );
  }
  void _openCuratorVault(BuildContext context) async {
    await showModalBottomSheet(
      context: context,
      isScrollControlled: true,
      backgroundColor: Colors.transparent,
      builder: (context) => CuratorVaultSheet(
        referralStatus: _latestCascadeStatus?.referralStatus,
        onDocumentOpened: () {
          _fetchPrimaryConsiliumReports(force: true);
        },
      ),
    );
    if (mounted) {
      _fetchPrimaryConsiliumReports(force: true);
      _fetchLabLedgerState(force: true);
    }
  }

  @override
  Widget build(BuildContext context) {
    final vault = Provider.of<VaultService>(context);
    final brain = Provider.of<BrainService>(context);
    final systemsData = vault.vaultData['health_systems'] as Map<String, dynamic>?;

    return Scaffold(
      backgroundColor: Colors.black,
      body: LayoutBuilder(
        builder: (context, constraints) {
          final allKeys = systemsData?.keys.toList() ?? [];
          final leftSystems = allKeys.take(4).toList();
          final rightSystems = allKeys.skip(4).take(4).toList();

          return Stack(
            children: [
              // 1️⃣ BACKGROUND HUMAN SILHOUETTE (INTERACTIVE CLICK ON SILHOUETTE)
              Center(
                child: GestureDetector(
                  onTap: () => _openCuratorVault(context),
                  behavior: HitTestBehavior.opaque,
                  child: SizedBox(
                    width: constraints.maxWidth * 0.8,
                    height: constraints.maxHeight * 0.8,
                    child: Stack(
                      alignment: Alignment.center,
                      children: [
                        CustomPaint(size: Size.infinite, painter: AtlasPainter(vault)),
                        AnimatedOpacity(
                          duration: const Duration(milliseconds: 800),
                          opacity: vault.selectedSystem != null ? 0.3 : 0.6,
                          child: Image.asset('assets/images/allsystems.png', fit: BoxFit.contain),
                        ),
                        if (vault.selectedSystem != null)
                          AnimatedOpacity(
                            duration: const Duration(milliseconds: 800),
                            opacity: 1.0,
                            child: Image.asset(_getSystemFileName(vault.selectedSystem!), fit: BoxFit.contain),
                          ),
                      ],
                    ),
                  ),
                ),
              ),

              // 2️⃣ TOP BAR: 2 COMPACT OVALS (SMART WATCH + TIME)
              Positioned(
                top: 50,
                left: 15,
                right: 15,
                child: SafeArea(
                  child: Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      // ⌚ Smart Watch Oval (Opens vitals sheet on tap)
                      GestureDetector(
                        onTap: () {
                          // 👈 Call static method directly via class name
                          VitalsHeaderCard.showQuickEditModal(context);
                        },
                        child: Container(
                          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
                          decoration: BoxDecoration(
                            color: const Color(0xFF0D1117).withOpacity(0.85),
                            borderRadius: BorderRadius.circular(16),
                            border: Border.all(
                              color: Colors.cyanAccent.withOpacity(0.6),
                              width: 1,
                            ),
                            boxShadow: [
                              BoxShadow(
                                color: Colors.cyanAccent.withOpacity(0.15),
                                blurRadius: 6,
                                spreadRadius: 1,
                              ),
                            ],
                          ),
                          child: Consumer<AuthSessionManager>(
                            builder: (context, authManager, child) {
                              Color dotColor;
                              switch (authManager.status) {
                                case AuthSessionStatus.authenticated:
                                  dotColor = Colors.greenAccent;
                                  break;
                                case AuthSessionStatus.expired:
                                  dotColor = Colors.amberAccent;
                                  break;
                                case AuthSessionStatus.rateLimited:
                                  dotColor = Colors.orangeAccent;
                                  break;
                                case AuthSessionStatus.unauthenticated:
                                  dotColor = Colors.white24;
                                  break;
                              }

                              return Row(
                                mainAxisSize: MainAxisSize.min,
                                children: [
                                  const Icon(
                                    Icons.watch_rounded,
                                    color: Colors.cyanAccent,
                                    size: 14,
                                  ),
                                  const SizedBox(width: 6),
                                  const Text(
                                    "Smart Watch",
                                    style: TextStyle(
                                      color: Colors.white,
                                      fontSize: 11,
                                      fontWeight: FontWeight.bold,
                                    ),
                                  ),
                                  const SizedBox(width: 6),
                                  Container(
                                    key: const Key('smart_watch_auth_dot'),
                                    width: 6,
                                    height: 6,
                                    decoration: BoxDecoration(
                                      color: dotColor,
                                      shape: BoxShape.circle,
                                    ),
                                  ),
                                ],
                              );
                            },
                          ),
                        ),
                      ),

                      // 🕒 Time Oval (Displays real time; opens DebugTimePanel strictly in debug mode)
                      Consumer<TimeService>(
                        builder: (context, timeService, child) {
                          final String formattedTime =
                              "${timeService.now.hour.toString().padLeft(2, '0')}:${timeService.now.minute.toString().padLeft(2, '0')}";

                          return GestureDetector(
                            key: const Key('atlas_time_oval'),
                            onTap: _isDebugToolsEnabled
                                ? () => _openTimeControls(context)
                                : null,
                            child: Container(
                              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
                              decoration: BoxDecoration(
                                color: const Color(0xFF0D1117).withOpacity(0.85),
                                borderRadius: BorderRadius.circular(16),
                                border: Border.all(
                                  color: Colors.cyanAccent.withOpacity(0.6),
                                  width: 1,
                                ),
                                boxShadow: [
                                  BoxShadow(
                                    color: Colors.cyanAccent.withOpacity(0.15),
                                    blurRadius: 6,
                                    spreadRadius: 1,
                                  ),
                                ],
                              ),
                              child: Row(
                                mainAxisSize: MainAxisSize.min,
                                children: [
                                  const Icon(
                                    Icons.access_time_rounded,
                                    color: Colors.cyanAccent,
                                    size: 14,
                                  ),
                                  const SizedBox(width: 6),
                                  Text(
                                    formattedTime,
                                    style: const TextStyle(
                                      color: Colors.white,
                                      fontSize: 11,
                                      fontWeight: FontWeight.bold,
                                      fontFamily: 'Courier',
                                    ),
                                  ),
                                ],
                              ),
                            ),
                          );
                        },
                      ),
                    ],
                  ),
                ),
              ),

              // 2.1 PRIMARY CONSILIUM STATUS BADGE
              Positioned(
                top: 92,
                left: 15,
                right: 15,
                child: SafeArea(
                  child: Center(
                    child: _buildConsiliumStatusBadge(vault),
                  ),
                ),
              ),

              // 2.2 REFERRAL BANNER (NON-EMERGENCY)
              if (_latestCascadeStatus?.hasActiveReferral == true &&
                  _latestCascadeStatus?.referralStatus.status != 'visit_confirmed')
                Positioned(
                  top: 125,
                  left: 15,
                  right: 15,
                  child: SafeArea(
                    child: Center(
                      child: ConstrainedBox(
                        constraints: const BoxConstraints(maxWidth: 420),
                        child: ReferralBanner(
                          referralStatus: _latestCascadeStatus?.referralStatus,
                          onOpenSafe: () => _openCuratorVault(context),
                          onOpenDocument: (reportId) {
                            Navigator.of(context).push(
                              MaterialPageRoute(
                                builder: (context) => DoctorDocumentViewScreen(reportId: reportId),
                              ),
                            ).then((_) {
                              if (mounted) _fetchPrimaryConsiliumReports(force: true);
                            });
                          },
                        ),
                      ),
                    ),
                  ),
                ),

              // 3️⃣ LEFT COLUMN OF ORGAN FOLDERS
              Positioned(
                  left: 20, top: 0, bottom: 0, width: 120,
                  child: _buildColumn(context, leftSystems, systemsData, vault, true)
              ),

              // 4️⃣ RIGHT COLUMN OF ORGAN FOLDERS
              Positioned(
                  right: 20, top: 0, bottom: 0, width: 120,
                  child: _buildColumn(context, rightSystems, systemsData, vault, false)
              ),

              // PROGRESS INDICATOR
              Positioned(
                top: 60, right: 20,
                child: vault.selectedSystem == null ? const SizedBox() : Column(
                  children: [
                    CircularProgressIndicator(value: brain.analysisProgress, color: Colors.orangeAccent),
                    Text("${(brain.analysisProgress * 100).toInt()}%", style: const TextStyle(fontSize: 10)),
                  ],
                ),
              ),

              // 🔥 LEFT: Native folder of the first two anamnesis models
              Positioned(
                bottom: 30, left: 20,
                child: FloatingActionButton.small(
                  key: const Key('anamnesis_vault_fab'),
                  heroTag: 'anamnesis_vault_fab',
                  backgroundColor: Colors.purpleAccent.withOpacity(0.1),
                  elevation: 0,
                  shape: CircleBorder(side: BorderSide(color: Colors.purpleAccent.withOpacity(0.5))),
                  onPressed: () => _showAnamnesisCoreVault(context),
                  child: const Icon(Icons.psychology_outlined, color: Colors.purpleAccent, size: 20),
                ),
              ),

              // 🤖 CENTER: TRANSITION TO CURATOR CHAT WITH NOTIFICATION INDICATOR
              Positioned(
                bottom: 25,
                left: 0,
                right: 0,
                child: Center(
                  child: Consumer<VaultService>(
                    builder: (context, vault, child) {
                      final bool hasUnread = vault.hasUnreadAthenaMessage;

                      return GestureDetector(
                        key: const Key('atlas_curator_chat_button'),
                        onTap: () {
                          // 1. Only clear purely local (non-server-tracked) unread state on tap.
                          // Server-tracked unread sources (routine questions and general curator
                          // messages) are marked seen ONLY after CuratorChatScreen actually loads
                          // and displays the messages with confirmed server identity.
                          if (vault.hasLocalUnreadAthenaMessage &&
                              !vault.hasUnreadRoutineQuestion &&
                              !vault.hasUnreadCuratorMessage) {
                            vault.setUnreadAthenaMessage(false);
                          }

                          // 2. Navigate to the chat screen
                          Navigator.push(
                            context,
                            MaterialPageRoute(
                              builder: (context) => const CuratorChatScreen(),
                            ),
                          ).then((_) {
                            if (mounted) {
                              _fetchPrimaryConsiliumReports(force: true);
                              _fetchLabLedgerState(force: true);
                            }
                          });
                        },
                        child: Stack(
                          clipBehavior: Clip.none,
                          children: [
                            Container(
                              padding: const EdgeInsets.symmetric(
                                horizontal: 16,
                                vertical: 8,
                              ),
                              decoration: BoxDecoration(
                                color: const Color(0xFF0D1117).withOpacity(0.9),
                                borderRadius: BorderRadius.circular(20),
                                border: Border.all(
                                  color: hasUnread
                                      ? Colors.redAccent
                                      : Colors.blueAccent,
                                  width: 1.2,
                                ),
                                boxShadow: [
                                  BoxShadow(
                                    color: (hasUnread
                                        ? Colors.redAccent
                                        : Colors.blueAccent)
                                        .withOpacity(0.3),
                                    blurRadius: 10,
                                    spreadRadius: 1,
                                  )
                                ],
                              ),
                              child: Row(
                                mainAxisSize: MainAxisSize.min,
                                children: [
                                  Icon(
                                    Icons.support_agent_rounded,
                                    color: hasUnread
                                        ? Colors.redAccent
                                        : Colors.blueAccent,
                                    size: 18,
                                  ),
                                  const SizedBox(width: 8),
                                  const Text(
                                    "CURATOR CHAT",
                                    style: TextStyle(
                                      color: Colors.white,
                                      fontSize: 11,
                                      fontWeight: FontWeight.bold,
                                      letterSpacing: 1.2,
                                    ),
                                  ),
                                ],
                              ),
                            ),

                            // 🔴 RED BADGE DOT ON THE TOP RIGHT OF THE BUTTON
                            if (hasUnread)
                              Positioned(
                                top: -3,
                                right: -3,
                                child: Container(
                                  key: const Key('atlas_athena_unread_badge'),
                                  width: 12,
                                  height: 12,
                                  decoration: BoxDecoration(
                                    color: Colors.redAccent,
                                    shape: BoxShape.circle,
                                    border: Border.all(
                                      color: const Color(0xFF0D1117),
                                      width: 2,
                                    ),
                                    boxShadow: const [
                                      BoxShadow(
                                        color: Colors.redAccent,
                                        blurRadius: 6,
                                        spreadRadius: 1,
                                      ),
                                    ],
                                  ),
                                ),
                              ),
                          ],
                        ),
                      );
                    },
                  ),
                ),
              ),

              // 🔥 RIGHT: Shared folder of main cascade models
              Positioned(
                bottom: 30, right: 20,
                child: FloatingActionButton.small(
                  key: const Key('cascade_vault_fab'),
                  heroTag: 'cascade_vault_fab',
                  backgroundColor: Colors.blueAccent.withOpacity(0.1),
                  elevation: 0,
                  shape: CircleBorder(side: BorderSide(color: Colors.blueAccent.withOpacity(0.5))),
                  onPressed: () => _showCascadeCoreVault(context),
                  child: const Icon(Icons.analytics_outlined, color: Colors.blueAccent, size: 20),
                ),
              ),
            ],
          );
        },
      ),
    );
  }

  Widget _buildColumn(BuildContext context, List<dynamic> keys, dynamic data, VaultService vault, bool isLeft) {
    return Column(
      mainAxisAlignment: MainAxisAlignment.spaceEvenly,
      crossAxisAlignment: isLeft ? CrossAxisAlignment.start : CrossAxisAlignment.end,
      children: keys.map((key) {
        var system = data[key];
        Color color = Color(int.parse(system['color']));
        bool isSelected = vault.selectedSystem == key;
        String folderKey = key == 'immune_blood' ? 'immune' : key;

        return GestureDetector(
          behavior: HitTestBehavior.opaque,
          onTap: () => vault.selectSystem(key),
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 8.0),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (!isLeft)
                  IconButton(
                    key: Key('folder_btn_$folderKey'),
                    padding: EdgeInsets.zero,
                    constraints: const BoxConstraints(),
                    icon: Icon(Icons.folder_open, color: color.withOpacity(isSelected ? 1.0 : 0.3), size: 16),
                    onPressed: () => _showSystemLog(context, folderKey),
                  ),
                if (!isLeft) const SizedBox(width: 6),
                Flexible(
                  child: Text(
                    system['name'],
                    textAlign: isLeft ? TextAlign.left : TextAlign.right,
                    style: TextStyle(
                      color: color,
                      fontSize: 11,
                      fontWeight: isSelected ? FontWeight.bold : FontWeight.normal,
                    ),
                    overflow: TextOverflow.visible,
                  ),
                ),
                if (isLeft) const SizedBox(width: 6),
                if (isLeft)
                  IconButton(
                    key: Key('folder_btn_$folderKey'),
                    padding: EdgeInsets.zero,
                    constraints: const BoxConstraints(),
                    icon: Icon(Icons.folder_open, color: color.withOpacity(isSelected ? 1.0 : 0.3), size: 16),
                    onPressed: () => _showSystemLog(context, folderKey),
                  ),
              ],
            ),
          ),
        );
      }).toList(),
    );
  }

  void _showAnamnesisCoreVault(BuildContext context) {
    showDialog(
      context: context,
      builder: (dialogContext) => Consumer<VaultService>(
        builder: (context, vault, _) {
          final Map<String, dynamic> globalData = vault.getSystemContext('global');
          final Map<String, LabObservationEntry> activeLedgerMarkers = vault.activeLabMarkers;
          final Map<String, dynamic> sharedLabs = vault.getSharedLabs();
          final int historicalCount = vault.allHistoricalLabObservations.length;

          final Map<String, dynamic> sandbox =
              (globalData['training_sandbox'] ?? vault.getSystemContext('training_sandbox')) is Map
                  ? Map<String, dynamic>.from(
                      globalData['training_sandbox'] ?? vault.getSystemContext('training_sandbox'),
                    )
                  : {};

          final Map<String, dynamic> cleanTextAnamnesis = Map.from(globalData)
            ..remove('labs')
            ..remove('shared_labs_shelf')
            ..remove('lab_ledger_snapshot')
            ..remove('lab_ledger_history_by_cycle')
            ..remove('training_sandbox');

          return AlertDialog(
            backgroundColor: const Color(0xFF0D1117),
            shape: RoundedRectangleBorder(
              side: const BorderSide(color: Colors.purpleAccent, width: 1),
              borderRadius: BorderRadius.circular(12),
            ),
            title: const Text(
              "CORE_SYSTEM :: DATA_LOG",
              style: TextStyle(
                color: Colors.purpleAccent,
                fontSize: 16,
                fontWeight: FontWeight.bold,
                letterSpacing: 1.5,
              ),
            ),
            content: SizedBox(
              width: double.maxFinite,
              child: SingleChildScrollView(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const Text(
                      "📂 [STRATUM_1]: USER_VIEW (STRUCTURED)",
                      style: TextStyle(color: Colors.orangeAccent, fontSize: 12, fontWeight: FontWeight.bold),
                    ),
                    const Divider(color: Colors.white24),
                    if (cleanTextAnamnesis.isEmpty)
                      const Text(
                        "> WAITING FOR PREPROCESSING...",
                        style: TextStyle(color: Colors.white38, fontSize: 11, fontFamily: 'Courier'),
                      )
                    else
                      ...cleanTextAnamnesis.entries.map(
                        (entry) => Padding(
                          padding: const EdgeInsets.symmetric(vertical: 2.0),
                          child: Text(
                            "> ${entry.key.toUpperCase()}: ${entry.value}",
                            style: const TextStyle(color: Colors.white, fontSize: 11, fontFamily: 'Courier'),
                          ),
                        ),
                      ),

                    const SizedBox(height: 20),

                    const Text(
                      "📂 [STRATUM_2]: LAB_MARKERS (SHARED LAB LEDGER)",
                      style: TextStyle(color: Colors.greenAccent, fontSize: 12, fontWeight: FontWeight.bold),
                    ),
                    const Divider(color: Colors.white24),
                    if (activeLedgerMarkers.isNotEmpty) ...[
                      ...activeLedgerMarkers.values.map(
                        (obs) => _buildLedgerMarkerRow(context, obs),
                      ),
                      if (historicalCount > activeLedgerMarkers.length)
                        Padding(
                          padding: const EdgeInsets.only(top: 6.0),
                          child: Text(
                            "> HISTORICAL OBSERVATIONS PRESERVED: $historicalCount",
                            style: const TextStyle(color: Colors.white54, fontSize: 10, fontFamily: 'Courier'),
                          ),
                        ),
                    ] else if (sharedLabs.isEmpty)
                      const Text(
                        "> SHELF IS EMPTY",
                        style: TextStyle(color: Colors.white38, fontSize: 11, fontFamily: 'Courier'),
                      )
                    else
                      ...sharedLabs.entries.map(
                        (entry) => Padding(
                          padding: const EdgeInsets.symmetric(vertical: 2.0),
                          child: Text(
                            "> ${entry.key.toUpperCase()}: ${entry.value}",
                            style: const TextStyle(color: Colors.white70, fontSize: 11, fontFamily: 'Courier'),
                          ),
                        ),
                      ),

                    const SizedBox(height: 20),

                    const Text(
                      "📂 [STRATUM_3]: TRAINING_SANDBOX (SECRET)",
                      style: TextStyle(color: Colors.redAccent, fontSize: 12, fontWeight: FontWeight.bold),
                    ),
                    const Divider(color: Colors.white24),
                    Text(
                      "> HYPOTHESIS: ${sandbox['raw_diagnostic_hypothesis'] ?? sandbox['risk_analysis'] ?? 'WAITING...'}",
                      style: const TextStyle(color: Colors.white70, fontSize: 11, fontFamily: 'Courier'),
                    ),
                    const SizedBox(height: 8),
                    Text(
                      "> DATA GAP: ${sandbox['data_gap_analysis'] ?? sandbox['missing_data'] ?? 'WAITING...'}",
                      style: const TextStyle(color: Colors.white70, fontSize: 11, fontFamily: 'Courier'),
                    ),
                    const SizedBox(height: 8),
                    Text(
                      "> ERROR PROBABILITY: ${sandbox['error_probability'] ?? '0%'}",
                      style: const TextStyle(color: Colors.white70, fontSize: 11, fontFamily: 'Courier'),
                    ),
                  ],
                ),
              ),
            ),
            actions: [
              TextButton(
                onPressed: () => Navigator.pop(dialogContext),
                child: const Text("TERMINATE", style: TextStyle(color: Colors.purpleAccent)),
              ),
            ],
          );
        },
      ),
    );
  }

  void _showCascadeCoreVault(BuildContext context) {
    final vault = Provider.of<VaultService>(context, listen: false);
    final overall = vault.cachedOverallReport;
    final isDone = vault.isConsiliumCompleted;
    final bool isServerPrimaryDone = _latestCascadeStatus?.isPrimaryConsiliumCompleted == true;

    showDialog(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: const Color(0xFF0D1117),
        shape: RoundedRectangleBorder(
            side: const BorderSide(color: Colors.blueAccent, width: 1),
            borderRadius: BorderRadius.circular(12)
        ),
        title: const Text("PRIMARY CONSILIUM :: CLINICAL SUMMARY",
            style: TextStyle(color: Colors.blueAccent, fontSize: 14, fontWeight: FontWeight.bold, letterSpacing: 1.2)),
        content: SizedBox(
          width: double.maxFinite,
          child: SingleChildScrollView(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                if (isDone && overall != null) ...[
                  Text(
                    overall.content.title.isNotEmpty ? overall.content.title.toUpperCase() : "OVERALL CLINICAL SYNTHESIS",
                    style: const TextStyle(color: Colors.purpleAccent, fontSize: 11, fontWeight: FontWeight.bold),
                  ),
                  const Divider(color: Colors.white24),
                  Text(
                    overall.content.summary,
                    style: const TextStyle(color: Colors.white, fontSize: 12),
                  ),
                  if (overall.content.highlights.isNotEmpty) ...[
                    const SizedBox(height: 15),
                    const Text("KEY CLINICAL HIGHLIGHTS:",
                        style: TextStyle(color: Colors.orangeAccent, fontSize: 11, fontWeight: FontWeight.bold)),
                    const Divider(color: Colors.white24),
                    ...overall.content.highlights.map(
                      (h) => Padding(
                        padding: const EdgeInsets.symmetric(vertical: 2.0),
                        child: Row(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            const Text("• ", style: TextStyle(color: Colors.orangeAccent, fontSize: 12)),
                            Expanded(
                              child: Text(h, style: const TextStyle(color: Colors.white70, fontSize: 11)),
                            ),
                          ],
                        ),
                      ),
                    ),
                  ],
                  if (overall.content.reportDate != null) ...[
                    const SizedBox(height: 10),
                    Text(
                      "Report Date: ${overall.content.reportDate}",
                      style: const TextStyle(fontSize: 10, fontFamily: 'Courier', color: Colors.white38),
                    ),
                  ],
                  const SizedBox(height: 20),
                  const Text("ORGAN SYSTEMS STATUS:",
                      style: TextStyle(color: Colors.cyanAccent, fontSize: 11, fontWeight: FontWeight.bold)),
                  const Divider(color: Colors.white24),
                  ...vault.cachedSystemReports.entries.map((e) => Padding(
                        padding: const EdgeInsets.symmetric(vertical: 4.0),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              "${e.key.toUpperCase()}: ${e.value.content.title}",
                              style: const TextStyle(fontSize: 11, fontWeight: FontWeight.bold, color: Colors.cyanAccent),
                            ),
                            Text(
                              e.value.content.summary,
                              maxLines: 2,
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(fontSize: 10, color: Colors.white70),
                            ),
                          ],
                        ),
                      )),
                  const SizedBox(height: 20),
                  const Text("WEEKLY MONITORING CONSILIUM:",
                      style: TextStyle(color: Colors.greenAccent, fontSize: 11, fontWeight: FontWeight.bold)),
                  const Divider(color: Colors.white24),
                  if (_isExecutingWeeklyConsilium) ...[
                    const Row(
                      children: [
                        SizedBox(
                          width: 14,
                          height: 14,
                          child: CircularProgressIndicator(strokeWidth: 2, color: Colors.greenAccent),
                        ),
                        SizedBox(width: 8),
                        Text(
                          "Выполняется Weekly консилиум...",
                          style: TextStyle(color: Colors.greenAccent, fontSize: 11, fontWeight: FontWeight.bold),
                        ),
                      ],
                    ),
                    const SizedBox(height: 8),
                    const Text(
                      "Weekly Consilium is executing: evaluating 7-day diary, adherence dynamics, and updating strategy with Deputy Flash & Chief Physician Pro...",
                      style: TextStyle(color: Colors.white70, fontSize: 12),
                    ),
                  ] else if (_weeklyConsiliumIsBusy) ...[
                    const Text(
                      "Weekly консилиум временно занят: удерживается блокировка (409). Пожалуйста, повторите попытку.",
                      style: TextStyle(color: Colors.amberAccent, fontSize: 12),
                    ),
                  ] else if (_weeklyConsiliumErrorMessage != null) ...[
                    Text(
                      _weeklyConsiliumErrorMessage!,
                      style: const TextStyle(color: Colors.amberAccent, fontSize: 12),
                    ),
                  ] else if (vault.activeWeeklyOverallReport != null) ...[
                    Text(
                      vault.activeWeeklyOverallReport!.content.title.isNotEmpty
                          ? vault.activeWeeklyOverallReport!.content.title
                          : "Weekly Monitoring Synthesis",
                      style: const TextStyle(color: Colors.greenAccent, fontSize: 12, fontWeight: FontWeight.bold),
                    ),
                    const SizedBox(height: 6),
                    Text(
                      vault.activeWeeklyOverallReport!.content.summary,
                      style: const TextStyle(color: Colors.white, fontSize: 12),
                    ),
                    if (vault.activeWeeklyOverallReport!.content.highlights.isNotEmpty) ...[
                      const SizedBox(height: 8),
                      ...vault.activeWeeklyOverallReport!.content.highlights.map(
                        (h) => Padding(
                          padding: const EdgeInsets.symmetric(vertical: 2.0),
                          child: Row(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              const Text("• ", style: TextStyle(color: Colors.greenAccent, fontSize: 12)),
                              Expanded(
                                child: Text(h, style: const TextStyle(color: Colors.white70, fontSize: 11)),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ],
                    if (vault.activeWeeklyReportDate != null) ...[
                      const SizedBox(height: 8),
                      Text(
                        "Sprint: ${vault.activeWeeklySprintId ?? 'W1'} • Date: ${vault.activeWeeklyReportDate}",
                        style: const TextStyle(fontSize: 10, fontFamily: 'Courier', color: Colors.white38),
                      ),
                    ],
                    if (_weeklyFollowupsNotice != null) ...[
                      const SizedBox(height: 6),
                      Text(
                        _weeklyFollowupsNotice!,
                        key: const Key('weekly_followups_notice'),
                        style: const TextStyle(fontSize: 10, color: Colors.cyanAccent),
                      ),
                    ] else ...[
                      const SizedBox(height: 6),
                      const Text(
                        "Step A completed • Background Athena follow-ups (Step B/C) sync asynchronously on server.",
                        key: Key('weekly_followups_notice'),
                        style: TextStyle(fontSize: 10, color: Colors.white54),
                      ),
                    ],
                  ] else if (vault.getPendingWeeklyOperationForCycle(vault.consiliumCycleId) != null) ...[
                    Text(
                      "Pending Weekly Consilium (${vault.getPendingWeeklyOperationForCycle(vault.consiliumCycleId)!.sprintId}): Step A status unconfirmed after interruption. Check server status before starting a new run.",
                      key: const Key('weekly_pending_recovery_notice'),
                      style: const TextStyle(color: Colors.amberAccent, fontSize: 12),
                    ),
                  ] else ...[
                    const Text(
                      "Primary Consilium completed. Weekly monitoring consilium is ready to launch.",
                      style: TextStyle(color: Colors.white70, fontSize: 12),
                    ),
                  ],
                ] else if (isDone) ...[
                  const Text("OVERALL CLINICAL SUMMARY:",
                      style: TextStyle(color: Colors.purpleAccent, fontSize: 11, fontWeight: FontWeight.bold)),
                  const Divider(color: Colors.white24),
                  Text(
                    vault.lastProGeneralOutput ?? "Consilium completed.",
                    style: const TextStyle(color: Colors.white, fontSize: 12),
                  ),
                ] else ...[
                  const Text("STATUS: PENDING CONSILIUM",
                      style: TextStyle(color: Colors.amberAccent, fontSize: 11, fontWeight: FontWeight.bold)),
                  const Divider(color: Colors.white24),
                  if (_isExecutingConsilium) ...[
                    const Row(
                      children: [
                        SizedBox(
                          width: 14,
                          height: 14,
                          child: CircularProgressIndicator(strokeWidth: 2, color: Colors.purpleAccent),
                        ),
                        SizedBox(width: 8),
                        Text("Выполняется первичный консилиум...",
                            style: TextStyle(color: Colors.purpleAccent, fontSize: 11, fontWeight: FontWeight.bold)),
                      ],
                    ),
                    const SizedBox(height: 8),
                    const Text(
                      "Primary Consilium is executing: synthesizing pathophysiological profile across 8 organ systems with Gemini Flash & Pro...",
                      style: TextStyle(color: Colors.white70, fontSize: 12),
                    ),
                  ] else if (_consiliumIsBusy) ...[
                    const Text(
                      "Временно занят: другой процесс удерживает блокировку выполнения (409). Пожалуйста, повторите попытку.",
                      style: TextStyle(color: Colors.amberAccent, fontSize: 12),
                    ),
                  ] else if (_weeklyConsiliumErrorMessage != null) ...[
                    Text(
                      _weeklyConsiliumErrorMessage!,
                      style: const TextStyle(color: Colors.amberAccent, fontSize: 12),
                    ),
                  ] else if (_latestCascadeStatus != null && !_latestCascadeStatus!.hasPreparatoryAnamnesis) ...[
                    const Text(
                      "Primary Consilium analysis has not been performed yet. Data is being prepared for clinical synthesis. Required preparatory anamnesis (M1) is missing on the server.",
                      style: TextStyle(color: Colors.white70, fontSize: 12),
                    ),
                  ] else if (_latestCascadeStatus != null && _latestCascadeStatus!.hasPreparatoryAnamnesis) ...[
                    const Text(
                      "Primary Consilium analysis has not been performed yet. Data is being prepared for clinical synthesis. Context verified: ready to launch.",
                      style: TextStyle(color: Colors.white70, fontSize: 12),
                    ),
                  ] else ...[
                    const Text(
                      "Primary Consilium analysis has not been performed yet. Data is being prepared for clinical synthesis.",
                      style: TextStyle(color: Colors.white70, fontSize: 12),
                    ),
                  ],
                ],
                if (isDone || _latestCascadeStatus?.hasActiveReferral == true) ...[
                  const SizedBox(height: 20),
                  DoctorDocumentsSection(
                    referralStatus: _latestCascadeStatus?.referralStatus,
                    onDocumentOpened: () {
                      Navigator.of(context).pop();
                      _fetchPrimaryConsiliumReports(force: true);
                    },
                  ),
                ],
              ],
            ),
          ),
        ),
        actions: [
          if (isServerPrimaryDone && !_isExecutingWeeklyConsilium) ...[
            if (vault.getPendingWeeklyOperationForCycle(vault.consiliumCycleId) != null)
              OutlinedButton(
                key: const Key('check_weekly_status_btn'),
                onPressed: () {
                  Navigator.pop(context);
                  _checkPendingWeeklyStatus();
                },
                child: const Text("ПРОВЕРИТЬ СТАТУС WEEKLY",
                    style: TextStyle(color: Colors.cyanAccent, fontWeight: FontWeight.bold)),
              ),
            if (vault.activeWeeklyOverallReport == null)
              ElevatedButton(
                key: const Key('run_weekly_consilium_btn'),
                style: ElevatedButton.styleFrom(backgroundColor: Colors.greenAccent),
                onPressed: () {
                  Navigator.pop(context);
                  _runWeeklyConsiliumExplicitly();
                },
                child: const Text("ЗАПУСТИТЬ WEEKLY",
                    style: TextStyle(color: Colors.black, fontWeight: FontWeight.bold)),
              )
            else ...[
              ElevatedButton(
                key: const Key('retry_weekly_consilium_btn'),
                style: ElevatedButton.styleFrom(backgroundColor: Colors.amberAccent),
                onPressed: () {
                  Navigator.pop(context);
                  _runWeeklyConsiliumExplicitly();
                },
                child: const Text("ПОВТОРИТЬ WEEKLY",
                    style: TextStyle(color: Colors.black, fontWeight: FontWeight.bold)),
              ),
              ElevatedButton(
                key: const Key('next_weekly_consilium_btn'),
                style: ElevatedButton.styleFrom(backgroundColor: Colors.blueAccent),
                onPressed: () {
                  Navigator.pop(context);
                  _runWeeklyConsiliumExplicitly(isNewPeriod: true);
                },
                child: const Text("СЛЕДУЮЩИЙ СПРИНТ",
                    style: TextStyle(color: Colors.white, fontWeight: FontWeight.bold)),
              ),
            ],
          ],
          if (!isServerPrimaryDone && !_isExecutingConsilium && _consiliumIsBusy)
            ElevatedButton(
              key: const Key('retry_primary_consilium_btn'),
              style: ElevatedButton.styleFrom(backgroundColor: Colors.amberAccent),
              onPressed: () {
                Navigator.pop(context);
                _runPrimaryConsiliumExplicitly();
              },
              child: const Text("ПОВТОРИТЬ", style: TextStyle(color: Colors.black, fontWeight: FontWeight.bold)),
            ),
          if (!isServerPrimaryDone && !_isExecutingConsilium && (_latestCascadeStatus?.hasPreparatoryAnamnesis == true))
            ElevatedButton(
              key: const Key('run_primary_consilium_btn'),
              style: ElevatedButton.styleFrom(backgroundColor: Colors.blueAccent),
              onPressed: () {
                Navigator.pop(context);
                _runPrimaryConsiliumExplicitly();
              },
              child: const Text("ЗАПУСТИТЬ КОНСИЛИУМ", style: TextStyle(color: Colors.white, fontWeight: FontWeight.bold)),
            ),
          TextButton(onPressed: () => Navigator.pop(context), child: const Text("CLOSE", style: TextStyle(color: Colors.blueAccent))),
        ],
      ),
    );
  }

  Widget _buildLedgerMarkerRow(
    BuildContext context,
    LabObservationEntry obs,
  ) {
    final String label = obs.displayName.trim().isNotEmpty
        ? obs.displayName.trim()
        : obs.markerKey.toUpperCase();
    final String unitStr =
        (obs.unit != null && obs.unit!.trim().isNotEmpty) ? ' ${obs.unit!.trim()}' : '';
    final String display = "${obs.value ?? 'N/A'}$unitStr";
    final String? dateStr =
        (obs.sampleDate != null && obs.sampleDate!.trim().isNotEmpty)
            ? obs.sampleDate!.trim()
            : null;
    final String? refRangeStr = obs.referenceRange == null
        ? null
        : (obs.referenceRange!.textRange != null &&
                obs.referenceRange!.textRange!.trim().isNotEmpty
            ? obs.referenceRange!.textRange!.trim()
            : (obs.referenceRange!.low != null || obs.referenceRange!.high != null
                ? '${obs.referenceRange!.low ?? ''}–${obs.referenceRange!.high ?? ''}'
                : null));

    return InkWell(
      key: Key('lab_ledger_marker_${obs.markerKey}'),
      onTap: () {
        LabManualEditModal.show(
          context,
          markerKey: obs.markerKey,
          displayName: label,
          initialValue: '${obs.value ?? ''}',
          initialUnit: obs.unit,
          initialDate: obs.sampleDate,
          observationId: obs.observationId,
          studyId: obs.studyId,
        );
      },
      child: Padding(
        padding: const EdgeInsets.symmetric(vertical: 4.0),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text(
                    "> $label:",
                    style: const TextStyle(
                      fontFamily: 'Courier',
                      color: Colors.white70,
                      fontSize: 11,
                    ),
                    overflow: TextOverflow.ellipsis,
                  ),
                ),
                const SizedBox(width: 8),
                Text(
                  display,
                  style: TextStyle(
                    fontFamily: 'Courier',
                    color: obs.isCriticalFlag ? Colors.redAccent : Colors.greenAccent,
                    fontSize: 11,
                    fontWeight: FontWeight.bold,
                  ),
                ),
                const SizedBox(width: 6),
                const Icon(Icons.edit_note, size: 14, color: Colors.blueAccent),
              ],
            ),
            if (dateStr != null || refRangeStr != null || obs.isUserCorrected)
              Padding(
                padding: const EdgeInsets.only(left: 12.0, top: 2.0),
                child: Text(
                  [
                    if (dateStr != null) 'Date: $dateStr',
                    if (refRangeStr != null) 'Ref: $refRangeStr',
                    if (obs.isUserCorrected) 'Edited',
                  ].join(' • '),
                  style: const TextStyle(
                    fontFamily: 'Courier',
                    color: Colors.white38,
                    fontSize: 9,
                  ),
                ),
              ),
          ],
        ),
      ),
    );
  }

  void _showSystemLog(BuildContext context, String systemKey) {
    showDialog(
      context: context,
      builder: (dialogContext) => Consumer<VaultService>(
        builder: (context, vault, _) {
          final folder = vault.getSystemContext(systemKey);
          final clientReport = vault.getClientReportForSystem(systemKey);
          final weeklyReport = vault.getWeeklyReportForSystem(systemKey);

          final dynamic m1Facts =
              folder['data'] ?? folder['facts'] ?? folder['system_facts'] ?? "No anamnesis facts recorded";

          // Strictly organ-classified markers (only when explicitly confirmed for this organ)
          final Map<String, dynamic> organLabsShelf =
              folder.containsKey('labs') && folder['labs'] is Map
                  ? Map<String, dynamic>.from(folder['labs'])
                  : <String, dynamic>{};

          // Authoritative server LabLedger synced into Vault (unclassified by organ on server)
          final LabLedgerStateResponse? ledgerState = vault.cachedLabLedgerState;
          final Map<String, LabObservationEntry> activeLedgerMarkers = vault.activeLabMarkers;
          final Map<String, dynamic> fallbackSharedLabs =
              activeLedgerMarkers.isEmpty ? vault.getSharedLabs() : const <String, dynamic>{};
          final int totalHistoryCount = vault.allHistoricalLabObservations.length;

          return AlertDialog(
            backgroundColor: const Color(0xFF0D1117),
            shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
            title: Text(
              "SYSTEM_LOG :: ${systemKey.toUpperCase()}",
              style: const TextStyle(
                color: Colors.blueAccent,
                fontSize: 14,
                fontWeight: FontWeight.bold,
              ),
            ),
            content: SizedBox(
              width: double.maxFinite,
              child: SingleChildScrollView(
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const Text(
                      "BIOCHEMICAL MARKERS (OCR LABS):",
                      style: TextStyle(
                        color: Colors.greenAccent,
                        fontSize: 10,
                        fontWeight: FontWeight.bold,
                      ),
                    ),
                    const Divider(color: Colors.white10),

                    if (organLabsShelf.isNotEmpty)
                      ...organLabsShelf.entries.expand((entry) {
                        final key = entry.key;
                        final val = entry.value;

                        if (val is Map && !val.containsKey('value')) {
                          return [
                            Padding(
                              padding: const EdgeInsets.only(top: 8.0, bottom: 4.0),
                              child: Text(
                                "[ ${key.toUpperCase()} ]",
                                style: const TextStyle(
                                  fontFamily: 'Courier',
                                  color: Colors.cyanAccent,
                                  fontSize: 11,
                                  fontWeight: FontWeight.bold,
                                ),
                              ),
                            ),
                            ...val.entries.map((subEntry) {
                              final subVal = subEntry.value;
                              String subDisplay = subVal is Map
                                  ? "${subVal['value'] ?? 'N/A'} ${subVal['unit'] ?? ''}"
                                  : subVal.toString();

                              return Padding(
                                padding: const EdgeInsets.symmetric(vertical: 2.0, horizontal: 8.0),
                                child: Row(
                                  children: [
                                    Expanded(
                                      child: Text(
                                        "> ${subEntry.key.toUpperCase()}:",
                                        style: const TextStyle(
                                          fontFamily: 'Courier',
                                          color: Colors.white70,
                                          fontSize: 11,
                                        ),
                                        overflow: TextOverflow.ellipsis,
                                      ),
                                    ),
                                    const SizedBox(width: 8),
                                    Text(
                                      subDisplay,
                                      style: const TextStyle(
                                        fontFamily: 'Courier',
                                        color: Colors.greenAccent,
                                        fontSize: 11,
                                        fontWeight: FontWeight.bold,
                                      ),
                                    ),
                                  ],
                                ),
                              );
                            })
                          ];
                        }

                        String display = val is Map
                            ? "${val['value'] ?? 'N/A'} ${val['unit'] ?? ''}"
                            : val.toString();
                        return [
                          InkWell(
                            onTap: () {
                              final rawVal = val is Map ? "${val['value'] ?? ''}" : val.toString();
                              final rawUnit = val is Map ? val['unit']?.toString() : null;
                              final rawDate = val is Map ? val['sample_date']?.toString() : null;
                              final rawObsId = val is Map ? val['observation_id']?.toString() : null;
                              LabManualEditModal.show(
                                context,
                                markerKey: key,
                                displayName: key.toUpperCase(),
                                initialValue: rawVal,
                                initialUnit: rawUnit,
                                initialDate: rawDate,
                                observationId: rawObsId,
                              );
                            },
                            child: Padding(
                              padding: const EdgeInsets.symmetric(vertical: 4.0),
                              child: Row(
                                children: [
                                  Expanded(
                                    child: Text(
                                      "> ${key.toUpperCase()}:",
                                      style: const TextStyle(
                                        fontFamily: 'Courier',
                                        color: Colors.white70,
                                        fontSize: 11,
                                      ),
                                      overflow: TextOverflow.ellipsis,
                                    ),
                                  ),
                                  const SizedBox(width: 8),
                                  Text(
                                    display,
                                    style: const TextStyle(
                                      fontFamily: 'Courier',
                                      color: Colors.greenAccent,
                                      fontSize: 11,
                                      fontWeight: FontWeight.bold,
                                    ),
                                  ),
                                  const SizedBox(width: 6),
                                  const Icon(Icons.edit_note, size: 14, color: Colors.blueAccent),
                                ],
                              ),
                            ),
                          )
                        ];
                      }),

                    if (activeLedgerMarkers.isNotEmpty) ...[
                      if (organLabsShelf.isNotEmpty) const SizedBox(height: 12),
                      Container(
                        key: const Key('shared_lab_ledger_section'),
                        width: double.infinity,
                        padding: const EdgeInsets.all(8.0),
                        decoration: BoxDecoration(
                          color: const Color(0xFF161B22),
                          borderRadius: BorderRadius.circular(8),
                          border: Border.all(color: Colors.greenAccent.withValues(alpha: 0.25)),
                        ),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              "SHARED LABORATORY LEDGER (UNCLASSIFIED BY ORGAN)"
                              "${ledgerState != null && ledgerState.ledgerVersion > 0 ? ' • v${ledgerState.ledgerVersion}' : ''}",
                              style: const TextStyle(
                                color: Colors.cyanAccent,
                                fontSize: 9,
                                fontWeight: FontWeight.bold,
                              ),
                            ),
                            const SizedBox(height: 3),
                            const Text(
                              "Server LabLedger does not assign organ-system mapping; showing shared laboratory shelf without guessing organ attribution.",
                              style: TextStyle(color: Colors.white54, fontSize: 9),
                            ),
                            const Divider(color: Colors.white12, height: 12),
                            ...activeLedgerMarkers.values.map(
                              (obs) => _buildLedgerMarkerRow(context, obs),
                            ),
                            if (totalHistoryCount > activeLedgerMarkers.length)
                              Padding(
                                padding: const EdgeInsets.only(top: 6.0),
                                child: Text(
                                  "Historical lab records preserved: $totalHistoryCount",
                                  key: const Key('shared_lab_ledger_history_count'),
                                  style: const TextStyle(
                                    fontFamily: 'Courier',
                                    color: Colors.white54,
                                    fontSize: 9,
                                  ),
                                ),
                              ),
                          ],
                        ),
                      ),
                    ] else if (fallbackSharedLabs.isNotEmpty) ...[
                      if (organLabsShelf.isNotEmpty) const SizedBox(height: 12),
                      Container(
                        key: const Key('shared_lab_ledger_section'),
                        width: double.infinity,
                        padding: const EdgeInsets.all(8.0),
                        decoration: BoxDecoration(
                          color: const Color(0xFF161B22),
                          borderRadius: BorderRadius.circular(8),
                          border: Border.all(color: Colors.greenAccent.withValues(alpha: 0.25)),
                        ),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            const Text(
                              "SHARED LABORATORY SHELF (UNCLASSIFIED BY ORGAN):",
                              style: TextStyle(
                                color: Colors.cyanAccent,
                                fontSize: 9,
                                fontWeight: FontWeight.bold,
                              ),
                            ),
                            const Divider(color: Colors.white12, height: 12),
                            ...fallbackSharedLabs.entries.map((entry) {
                              final key = entry.key;
                              final val = entry.value;
                              final String display = val is Map
                                  ? "${val['value'] ?? 'N/A'} ${val['unit'] ?? ''}".trim()
                                  : val.toString();
                              final String label = (val is Map &&
                                      val['display_name'] != null &&
                                      val['display_name'].toString().trim().isNotEmpty)
                                  ? val['display_name'].toString().trim()
                                  : key.toUpperCase();
                              return InkWell(
                                key: Key('lab_ledger_marker_$key'),
                                onTap: () {
                                  LabManualEditModal.show(
                                    context,
                                    markerKey: key,
                                    displayName: label,
                                    initialValue: val is Map ? "${val['value'] ?? ''}" : val.toString(),
                                    initialUnit: val is Map ? val['unit']?.toString() : null,
                                    initialDate: val is Map ? val['sample_date']?.toString() : null,
                                    observationId: val is Map ? val['observation_id']?.toString() : null,
                                  );
                                },
                                child: Padding(
                                  padding: const EdgeInsets.symmetric(vertical: 4.0),
                                  child: Row(
                                    children: [
                                      Expanded(
                                        child: Text(
                                          "> $label:",
                                          style: const TextStyle(
                                            fontFamily: 'Courier',
                                            color: Colors.white70,
                                            fontSize: 11,
                                          ),
                                          overflow: TextOverflow.ellipsis,
                                        ),
                                      ),
                                      const SizedBox(width: 8),
                                      Text(
                                        display,
                                        style: const TextStyle(
                                          fontFamily: 'Courier',
                                          color: Colors.greenAccent,
                                          fontSize: 11,
                                          fontWeight: FontWeight.bold,
                                        ),
                                      ),
                                      const SizedBox(width: 6),
                                      const Icon(Icons.edit_note, size: 14, color: Colors.blueAccent),
                                    ],
                                  ),
                                ),
                              );
                            }),
                          ],
                        ),
                      ),
                    ] else if (organLabsShelf.isEmpty) ...[
                      const Text(
                        "> Laboratory markers are missing",
                        style: TextStyle(
                          fontSize: 11,
                          fontFamily: 'Courier',
                          color: Colors.white38,
                        ),
                      ),
                      if (_isLoadingLabLedger)
                        const Padding(
                          padding: EdgeInsets.only(top: 4.0),
                          child: Text(
                            "> Synchronizing laboratory ledger...",
                            style: TextStyle(
                              fontSize: 10,
                              fontFamily: 'Courier',
                              color: Colors.cyanAccent,
                            ),
                          ),
                        )
                      else if (_labLedgerErrorMessage != null)
                        Padding(
                          padding: const EdgeInsets.only(top: 4.0),
                          child: Text(
                            "> Lab sync notice: $_labLedgerErrorMessage",
                            style: const TextStyle(
                              fontSize: 10,
                              fontFamily: 'Courier',
                              color: Colors.amberAccent,
                            ),
                          ),
                        ),
                    ],

                    const SizedBox(height: 20),

                    const Text("SYSTEM FACTS (RAW DATA):", style: TextStyle(color: Colors.orangeAccent, fontSize: 10, fontWeight: FontWeight.bold)),
                    const Divider(color: Colors.white10),
                    Text(m1Facts.toString(), style: const TextStyle(fontSize: 11, fontFamily: 'Courier', color: Colors.white70)),

                    const SizedBox(height: 20),

                    const Text("VERIFIED CONSILIUM CONCLUSION:", style: TextStyle(color: Colors.cyanAccent, fontSize: 10, fontWeight: FontWeight.bold)),
                    const Divider(color: Colors.white10),
                    if (clientReport != null) ...[
                      if (clientReport.content.title.isNotEmpty)
                        Padding(
                          padding: const EdgeInsets.only(bottom: 6.0),
                          child: Text(
                            clientReport.content.title,
                            style: const TextStyle(fontSize: 12, fontWeight: FontWeight.bold, color: Colors.cyanAccent),
                          ),
                        ),
                      Text(
                        clientReport.content.summary.isNotEmpty
                            ? clientReport.content.summary
                            : "Analysis completed. No specific findings.",
                        style: const TextStyle(fontSize: 12, color: Colors.white),
                      ),
                      if (clientReport.content.highlights.isNotEmpty) ...[
                        const SizedBox(height: 8),
                        ...clientReport.content.highlights.map(
                          (h) => Padding(
                            padding: const EdgeInsets.symmetric(vertical: 2.0),
                            child: Row(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                const Text("• ", style: TextStyle(color: Colors.cyanAccent, fontSize: 12)),
                                Expanded(
                                  child: Text(h, style: const TextStyle(color: Colors.white70, fontSize: 11)),
                                ),
                              ],
                            ),
                          ),
                        ),
                      ],
                      if (clientReport.content.reportDate != null)
                        Padding(
                          padding: const EdgeInsets.only(top: 8.0),
                          child: Text(
                            "Date: ${clientReport.content.reportDate}",
                            style: const TextStyle(fontSize: 10, fontFamily: 'Courier', color: Colors.white38),
                          ),
                        ),
                    ] else ...[
                      Text(
                        vault.isConsiliumCompleted
                            ? (folder['system_general_shelf'] ?? "Analysis completed")
                            : "Primary consilium analysis pending",
                        style: const TextStyle(fontSize: 12, color: Colors.white60),
                      ),
                    ],

                    if (weeklyReport != null) ...[
                      const SizedBox(height: 20),
                      Text(
                        "WEEKLY SPRINT CONCLUSION (${weeklyReport.sprintId ?? 'WEEKLY'}):",
                        style: const TextStyle(
                            color: Colors.greenAccent,
                            fontSize: 10,
                            fontWeight: FontWeight.bold),
                      ),
                      const Divider(color: Colors.white10),
                      if (weeklyReport.content.title.isNotEmpty)
                        Padding(
                          padding: const EdgeInsets.only(bottom: 6.0),
                          child: Text(
                            weeklyReport.content.title,
                            style: const TextStyle(
                                fontSize: 12,
                                fontWeight: FontWeight.bold,
                                color: Colors.greenAccent),
                          ),
                        ),
                      Text(
                        weeklyReport.content.summary.isNotEmpty
                            ? weeklyReport.content.summary
                            : "Weekly sprint analysis completed. No specific findings.",
                        style: const TextStyle(fontSize: 12, color: Colors.white),
                      ),
                      if (weeklyReport.content.highlights.isNotEmpty) ...[
                        const SizedBox(height: 8),
                        ...weeklyReport.content.highlights.map(
                          (h) => Padding(
                            padding: const EdgeInsets.symmetric(vertical: 2.0),
                            child: Row(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                const Text("• ",
                                    style: TextStyle(
                                        color: Colors.greenAccent, fontSize: 12)),
                                Expanded(
                                  child: Text(h,
                                      style: const TextStyle(
                                          color: Colors.white70, fontSize: 11)),
                                ),
                              ],
                            ),
                          ),
                        ),
                      ],
                      if (weeklyReport.content.reportDate != null)
                        Padding(
                          padding: const EdgeInsets.only(top: 8.0),
                          child: Text(
                            "Date: ${weeklyReport.content.reportDate}",
                            style: const TextStyle(
                                fontSize: 10,
                                fontFamily: 'Courier',
                                color: Colors.white38),
                          ),
                        ),
                    ],
                  ],
                ),
              ),
            ),
            actions: [
              TextButton(
                onPressed: () => Navigator.pop(dialogContext),
                child: const Text("CLOSE", style: TextStyle(color: Colors.blueAccent)),
              ),
            ],
          );
        },
      ),
    );
  }
}

// 💬 CURATOR VAULT AND CHAT MODAL SCREEN
class CuratorVaultSheet extends StatefulWidget {
  final ClientReferralStatus? referralStatus;
  final VoidCallback? onDocumentOpened;
  final bool? debugShowResetButton;

  const CuratorVaultSheet({
    super.key,
    this.referralStatus,
    this.onDocumentOpened,
    this.debugShowResetButton,
  });

  @override
  State<CuratorVaultSheet> createState() => _CuratorVaultSheetState();
}

class _CuratorVaultSheetState extends State<CuratorVaultSheet> {
  bool _isStartingNeo = false;

  /// 🗑️ DIALOGS AND VAULT RESET LOGIC
  Future<void> _showUpdateHealthInfoDialog(BuildContext context) async {
    if (_isStartingNeo || !mounted) return;
    setState(() {
      _isStartingNeo = true;
    });

    try {
      // 1. User confirmation dialog (guarded against rapid duplicate taps)
      bool dialogResolved = false;
      final bool? proceed = await showDialog<bool>(
        context: context,
        barrierDismissible: false,
        builder: (BuildContext dialogContext) {
          return AlertDialog(
            backgroundColor: const Color(0xFF0D1117),
            shape: RoundedRectangleBorder(
              side: const BorderSide(color: Color(0xFF00FFFF), width: 1),
              borderRadius: BorderRadius.circular(12),
            ),
            title: const Text(
              'Update Health Information',
              style: TextStyle(color: Color(0xFF00FFFF), fontWeight: FontWeight.bold),
            ),
            content: const Text(
              'You will complete a new health assessment. Your previous medical history and documents will be preserved.',
              style: TextStyle(color: Colors.white),
            ),
            actions: [
              TextButton(
                key: const Key('update_health_info_cancel_btn'),
                onPressed: () {
                  if (dialogResolved) return;
                  dialogResolved = true;
                  Navigator.of(dialogContext).pop(false);
                },
                child: const Text('Cancel', style: TextStyle(color: Colors.white70)),
              ),
              TextButton(
                key: const Key('update_health_info_continue_btn'),
                onPressed: () {
                  if (dialogResolved) return;
                  dialogResolved = true;
                  Navigator.of(dialogContext).pop(true);
                },
                style: TextButton.styleFrom(foregroundColor: const Color(0xFF00FFFF)),
                child: const Text('Continue', style: TextStyle(fontWeight: FontWeight.bold)),
              ),
            ],
          );
        },
      );

      if (proceed != true || !mounted || !context.mounted) return;

      // 2. Pre-Reset Synchronization Barrier
      final vault = Provider.of<VaultService>(context, listen: false);
      VitalsSyncQueue? syncQueue;
      try {
        syncQueue = Provider.of<VitalsSyncQueue>(context, listen: false);
      } catch (_) {}
      AuthSessionManager? authManager;
      try {
        authManager = Provider.of<AuthSessionManager>(context, listen: false);
      } catch (_) {}
      AegisApiClient apiClient;
      try {
        apiClient = Provider.of<AegisApiClient>(context, listen: false);
      } catch (_) {
        apiClient = AegisApiClient();
      }

      final String? patientId =
          authManager?.confirmedAttributionPatientId ?? vault.activePatientId;
      final int capturedVaultEpoch = vault.sessionEpoch;

      bool isFenceIntact() {
        if (!mounted || !context.mounted) return false;
        if (vault.sessionEpoch != capturedVaultEpoch) return false;
        if (patientId != null) {
          if (authManager != null &&
              authManager.confirmedAttributionPatientId != patientId) {
            return false;
          }
          if (vault.activePatientId != patientId) {
            return false;
          }
        }
        return true;
      }

      // A. Flush pending telemetry items to ensure no unsynced measurements are lost
      if (syncQueue != null &&
          (syncQueue.pendingItems.isNotEmpty ||
              syncQueue.quarantinedItems.isNotEmpty)) {
        try {
          final syncResult = await syncQueue.flush();
          if (!isFenceIntact() || !context.mounted) return;
          if (syncResult.status != SyncStatus.success &&
              syncResult.status != SyncStatus.idle) {
            await _showSyncErrorDialog(
              context,
              'Unable to synchronize pending health measurements: ${syncResult.message ?? "Server unreachable"}. Local data preserved. Please retry later.',
            );
            return;
          }
        } catch (e) {
          if (!isFenceIntact() || !context.mounted) return;
          await _showSyncErrorDialog(
            context,
            'Synchronization failed: $e. Your local measurements are preserved. Please retry later.',
          );
          return;
        }
      }

      // B. Flush pending local vault disk writes
      try {
        await vault.flushPendingWrites(patientId: patientId);
        if (!isFenceIntact() || !context.mounted) return;
      } catch (e) {
        if (!isFenceIntact() || !context.mounted) return;
        await _showSyncErrorDialog(
          context,
          'Local storage persistence failed: $e. Reassessment aborted.',
        );
        return;
      }

      // 3. Request server to create or recover Neo reassessment cycle
      StartNeoReassessmentResponse neoResponse;
      try {
        neoResponse = await apiClient.startNeoReassessment();
        if (!isFenceIntact() || !context.mounted) return;
      } on AegisTimeoutException catch (_) {
        if (!isFenceIntact() || !context.mounted) return;
        await _showSyncErrorDialog(
          context,
          'Request timed out while starting reassessment. Your data has been preserved. Please retry.',
        );
        return;
      } on AegisNetworkException catch (e) {
        if (!isFenceIntact() || !context.mounted) return;
        await _showSyncErrorDialog(
          context,
          'Network error while starting reassessment: ${e.message}. Your data has been preserved.',
        );
        return;
      } on AegisApiException catch (e) {
        if (!isFenceIntact() || !context.mounted) return;
        await _showSyncErrorDialog(
          context,
          'Server rejected reassessment: ${e.message}. Your data has been preserved.',
        );
        return;
      } catch (e) {
        if (!isFenceIntact() || !context.mounted) return;
        await _showSyncErrorDialog(
          context,
          'Error starting reassessment: $e. Your data has been preserved.',
        );
        return;
      }

      if (neoResponse.cycleId.trim().isEmpty) {
        if (!context.mounted) return;
        await _showSyncErrorDialog(
          context,
          'Invalid server response while starting reassessment (missing cycle ID). Your data has been preserved.',
        );
        return;
      }

      if (patientId != null &&
          neoResponse.patientId.trim().isNotEmpty &&
          neoResponse.patientId.trim() != patientId) {
        if (!context.mounted) return;
        await _showSyncErrorDialog(
          context,
          'Patient session mismatch while starting reassessment. Your data has been preserved.',
        );
        return;
      }

      // 4. Update local Vault and SyncQueue state
      final bool prepared = await vault.prepareForNeoReassessment(
        newCycleId: neoResponse.cycleId,
        previousCycleId: neoResponse.previousCycleId,
        serverDraftVersion: neoResponse.draftVersion,
        expectedPatientId: patientId,
      );
      if (!prepared || !isFenceIntact()) return;

      // Best-effort draft recovery when server returned an already-edited Neo draft
      if (neoResponse.draftVersion > 0 && vault.draftClientSequence == 0) {
        try {
          final serverDraft = await apiClient.getAnamnesisDraft();
          if (!isFenceIntact()) return;
          await vault.reconcileServerAnamnesisDraft(
            serverDraft,
            expectedPatientId: patientId,
          );
          if (!isFenceIntact()) return;
        } catch (_) {}
      }

      if (syncQueue != null) {
        try {
          await syncQueue.resolveActiveCycle(force: true);
        } catch (_) {}
      }

      if (!isFenceIntact() || !context.mounted) return;

      // 5. Return control cleanly to the existing RootGateScreen route (never destroying
      // RootGateScreen and never pushing a duplicate RootGateScreen).
      final navigator = Navigator.of(context);
      final ModalRoute<dynamic>? rootGateRoute =
          RootGateScreen.findMountedRouteIn(navigator);
      if (rootGateRoute != null) {
        navigator.popUntil((route) => identical(route, rootGateRoute));
      } else {
        // Fallback for standalone widget tests mounting CuratorVaultSheet without RootGateScreen
        final int savedPage =
            (vault.getSystemContext('global')['anamnesis_last_page'] as num?)
                    ?.toInt() ??
                1;
        navigator.pushReplacement(
          MaterialPageRoute(
            builder: (context) => AnamnesisScreen(
              initialPage: savedPage.clamp(1, 16),
              managedByRootGate: false,
            ),
          ),
        );
      }
    } finally {
      if (mounted) {
        setState(() {
          _isStartingNeo = false;
        });
      }
    }
  }

  Future<void> _showSyncErrorDialog(BuildContext context, String message) async {
    await showDialog<void>(
      context: context,
      builder: (BuildContext dialogContext) {
        return AlertDialog(
          backgroundColor: const Color(0xFF0D1117),
          shape: RoundedRectangleBorder(
            side: const BorderSide(color: Colors.redAccent, width: 1),
            borderRadius: BorderRadius.circular(12),
          ),
          title: const Text(
            'Synchronization Barrier',
            style: TextStyle(color: Colors.redAccent, fontWeight: FontWeight.bold),
          ),
          content: Text(
            message,
            style: const TextStyle(color: Colors.white),
          ),
          actions: [
            TextButton(
              key: const Key('sync_error_dialog_ok_btn'),
              onPressed: () => Navigator.of(dialogContext).pop(),
              child: const Text('OK', style: TextStyle(color: Colors.white70)),
            ),
          ],
        );
      },
    );
  }

  Future<void> _showResetVaultDialog(BuildContext context) async {
    // 1. Confirmation window (Yes / No)
    final bool? confirm = await showDialog<bool>(
      context: context,
      barrierDismissible: false,
      builder: (BuildContext dialogContext) {
        return AlertDialog(
          backgroundColor: const Color(0xFF0D1117),
          shape: RoundedRectangleBorder(
            side: const BorderSide(color: Colors.redAccent, width: 1),
            borderRadius: BorderRadius.circular(12),
          ),
          title: const Text(
            'Data Deletion',
            style: TextStyle(color: Colors.redAccent, fontWeight: FontWeight.bold),
          ),
          content: const Text(
            'Are you sure you want to completely reset all application data?',
            style: TextStyle(color: Colors.white),
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.of(dialogContext).pop(false),
              child: const Text('No', style: TextStyle(color: Colors.white70)),
            ),
            TextButton(
              onPressed: () => Navigator.of(dialogContext).pop(true),
              style: TextButton.styleFrom(foregroundColor: Colors.redAccent),
              child: const Text('Yes, delete', style: TextStyle(fontWeight: FontWeight.bold)),
            ),
          ],
        );
      },
    );

    if (confirm != true || !context.mounted) return;

    // 2. First show "Data deleted" window
    await showDialog<void>(
      context: context,
      barrierDismissible: false,
      builder: (BuildContext dialogContext) {
        return AlertDialog(
          backgroundColor: const Color(0xFF0D1117),
          shape: RoundedRectangleBorder(
            side: const BorderSide(color: Colors.blueAccent, width: 1),
            borderRadius: BorderRadius.circular(12),
          ),
          title: const Text(
            'Data Deleted',
            style: TextStyle(color: Colors.blueAccent, fontWeight: FontWeight.bold),
          ),
          content: const Text(
            'All data has been successfully reset. The application is returning to the beginning.',
            style: TextStyle(color: Colors.white),
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.of(dialogContext).pop(),
              child: const Text('Got it', style: TextStyle(color: Colors.blueAccent)),
            ),
          ],
        );
      },
    );

    if (!context.mounted) return;

    // 3. Take services BEFORE clearing
    final vault = Provider.of<VaultService>(context, listen: false);
    final vitals = Provider.of<VitalsMonitorService>(context, listen: false);

    // 4. PERFORM RESET AND IMMEDIATELY CHANGE SCREEN
    await vault.resetVault();
    vitals.reset();

    if (!context.mounted) return;

    // 5. Clear the entire stack and forcefully set RootGateScreen again
    Navigator.of(context).pushAndRemoveUntil(
      MaterialPageRoute(builder: (context) => const RootGateScreen()),
          (Route<dynamic> route) => false,
    );
  }

  @override
  Widget build(BuildContext context) {
    final vault = Provider.of<VaultService>(context);

    // 1. Extract aggregated exported data and cascade
    final notesExportData = vault.getSystemContext('notes_export');
    final cascadeData = vault.getSystemContext('core_cascade');

    // 2. Strict filter: throw away null, empty strings, empty Maps and Lists
    final Map<String, dynamic> duplicatedFacts = Map.fromEntries(
      notesExportData.entries.where((entry) {
        final val = entry.value;
        if (val == null) return false;
        if (val is String && val.trim().isEmpty) return false;
        if (val is Map && val.isEmpty) return false;
        if (val is List && val.isEmpty) return false;
        return true;
      }),
    );

    // Honest flag for real data presence
    final bool hasRealFacts = duplicatedFacts.isNotEmpty;

    final String ecgVision = vault.ecgSummary ?? "ECG data is missing";
    final String weeklyPlan = cascadeData['pro_general_shelf'] ?? "Question plan is being formed by Pro-model...";

    return Padding(
      padding: EdgeInsets.only(
        bottom: MediaQuery.of(context).viewInsets.bottom + 16,
        left: 20,
        right: 20,
        top: 20,
      ),
      child: SizedBox(
        height: MediaQuery.of(context).size.height * 0.80,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            // VAULT HEADER (WITH RESET BUTTON ON THE RIGHT)
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                const Row(
                  children: [
                    Icon(Icons.shield_outlined, color: Colors.blueAccent, size: 22),
                    SizedBox(width: 8),
                    Text("CURATOR VAULT :: AEGIS", style: TextStyle(color: Colors.blueAccent, fontSize: 15, fontWeight: FontWeight.bold, letterSpacing: 1.2)),
                  ],
                ),
                // 🗑️ DELETE / RESET BUTTON (Restricted to debug/testing mode only; never shown in release builds)
                if (widget.debugShowResetButton ?? kDebugMode)
                  IconButton(
                    key: const Key('debug_reset_vault_btn'),
                    icon: const Icon(Icons.delete_forever_rounded, color: Colors.redAccent, size: 22),
                    tooltip: "Reset all data (Debug/Test only)",
                    onPressed: () => _showResetVaultDialog(context),
                  ),
              ],
            ),
            const Divider(color: Colors.white24, height: 20),

            // DUPLICATED FACTS AND PLAN BLOCK
            Expanded(
              child: SingleChildScrollView(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    // 🩺 SECTION: DOCUMENTS FOR YOUR DOCTOR
                    DoctorDocumentsSection(
                      referralStatus: widget.referralStatus,
                      onDocumentOpened: widget.onDocumentOpened,
                    ),
                    const SizedBox(height: 16),
                    const Divider(color: Colors.white24, height: 20),

                    const Text("📋 M1 DUPLICATED FACTS AND VISION (WITHOUT HYPOTHESES):", style: TextStyle(color: Colors.orangeAccent, fontSize: 11, fontWeight: FontWeight.bold)),
                    const SizedBox(height: 6),
                    Container(
                      width: double.infinity,
                      padding: const EdgeInsets.all(10),
                      decoration: BoxDecoration(
                        color: const Color(0xFF161B22),
                        borderRadius: BorderRadius.circular(8),
                        border: Border.all(
                          color: hasRealFacts ? Colors.white10 : Colors.redAccent.withOpacity(0.3),
                        ),
                      ),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            hasRealFacts
                                ? "• M1 FACTS: ${duplicatedFacts.toString()}"
                                : "• M1 FACTS: Data is missing. Please complete the initial anamnesis.",
                            style: TextStyle(
                              color: hasRealFacts ? Colors.white70 : Colors.redAccent,
                              fontSize: 11,
                              fontFamily: 'Courier',
                            ),
                          ),
                          const SizedBox(height: 6),
                          Text(
                            "• VISION CONCLUSION (ECG): $ecgVision",
                            style: const TextStyle(color: Colors.greenAccent, fontSize: 11, fontFamily: 'Courier'),
                          ),
                        ],
                      ),
                    ),

                    const SizedBox(height: 16),
                    const Text("🎯 WEEKLY OBSERVATION PLAN (FROM PRO):", style: TextStyle(color: Colors.purpleAccent, fontSize: 11, fontWeight: FontWeight.bold)),
                    const SizedBox(height: 6),
                    Container(
                      width: double.infinity,
                      padding: const EdgeInsets.all(10),
                      decoration: BoxDecoration(
                        color: const Color(0xFF161B22),
                        borderRadius: BorderRadius.circular(8),
                        border: Border.all(color: Colors.purpleAccent.withOpacity(0.3)),
                      ),
                      child: Text(weeklyPlan, style: const TextStyle(color: Colors.white, fontSize: 12)),
                    ),

                    const SizedBox(height: 16),

                    // 🛡️ STAGE 8B: UPDATE HEALTH INFORMATION (NEO)
                    // Full Neo reassessment flow with Pre-Reset Synchronization Barrier.
                    // Strictly isolated from destructive resetVault().
                    InkWell(
                      key: const Key('update_health_info_placeholder'),
                      onTap: _isStartingNeo ? null : () => _showUpdateHealthInfoDialog(context),
                      borderRadius: BorderRadius.circular(8),
                      child: Container(
                        width: double.infinity,
                        padding: const EdgeInsets.all(10),
                        decoration: BoxDecoration(
                          color: const Color(0xFF161B22),
                          borderRadius: BorderRadius.circular(8),
                          border: Border.all(color: const Color(0xFF00FFFF).withOpacity(0.3)),
                        ),
                        child: const Row(
                          children: [
                            Icon(Icons.sync_outlined, color: Color(0xFF00FFFF), size: 16),
                            SizedBox(width: 8),
                            Expanded(
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Text(
                                    'Update Health Information',
                                    style: TextStyle(color: Colors.white, fontSize: 11, fontWeight: FontWeight.bold),
                                  ),
                                  SizedBox(height: 2),
                                  Text(
                                    'Future incremental update (Stage 8B). Available after in-person doctor visit.',
                                    style: TextStyle(color: Colors.white70, fontSize: 10),
                                  ),
                                ],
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
          ],
        ),
      ),
    );
  }
}

// ⌚ VITALS CONTROLLER WIDGET (ABOVE SILHOUETTE HEAD)
class VitalsHeaderCard extends StatelessWidget {
  const VitalsHeaderCard({super.key});

  /// Public method for direct modal call (for 1-tap interaction)
  static void showQuickEditModal(BuildContext context) {
    final vault = Provider.of<VaultService>(context, listen: false);
    final sysController = TextEditingController(text: vault.systolic?.toString() ?? '');
    final diaController = TextEditingController(text: vault.diastolic?.toString() ?? '');
    final pulseController = TextEditingController(text: vault.pulse?.toString() ?? '');
    final spo2Controller = TextEditingController(text: vault.spo2?.toString() ?? '');

    showModalBottomSheet(
      context: context,
      backgroundColor: const Color(0xFF0D1117),
      isScrollControlled: true, // 👈 Allow modal to take up screen height
      shape: const RoundedRectangleBorder(
        side: BorderSide(color: Colors.cyanAccent, width: 1),
        borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
      ),
      builder: (context) {
        return Container(
          // Limit maximum height to 85% of screen
          constraints: BoxConstraints(
            maxHeight: MediaQuery.of(context).size.height * 0.85,
          ),
          padding: EdgeInsets.only(
            bottom: MediaQuery.of(context).viewInsets.bottom + 20,
            left: 20,
            right: 20,
            top: 20,
          ),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              // Top indicator bar
              Center(
                child: Container(
                  width: 40,
                  height: 4,
                  decoration: BoxDecoration(
                    color: Colors.white24,
                    borderRadius: BorderRadius.circular(2),
                  ),
                ),
              ),
              const SizedBox(height: 15),
              const Center(
                child: Text(
                  "VITALS FORM (SMART WATCH) ⌚",
                  style: TextStyle(
                    color: Colors.cyanAccent,
                    fontWeight: FontWeight.bold,
                    fontSize: 13,
                    letterSpacing: 1.1,
                  ),
                ),
              ),
              const SizedBox(height: 15),

              // 📜 ALL CONTENT WRAPPED IN EXPANDED + SINGLECHILDSCROLLVIEW
              Expanded(
                child: SingleChildScrollView(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      // 🛡️ Aegis Cloud Profile & Device Pairing Tile
                      Consumer<AuthSessionManager>(
                        builder: (context, authManager, child) {
                          final isPaired = authManager.status == AuthSessionStatus.authenticated;
                          final isExpired = authManager.status == AuthSessionStatus.expired;
                          final Color badgeColor = isPaired
                              ? Colors.greenAccent
                              : (isExpired ? Colors.amberAccent : Colors.white38);
                          final String statusLabel = isPaired
                              ? "Connected"
                              : (isExpired ? "Session Expired" : "Not Paired");

                          return Container(
                            width: double.infinity,
                            margin: const EdgeInsets.only(bottom: 16),
                            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
                            decoration: BoxDecoration(
                              color: const Color(0xFF161B22),
                              borderRadius: BorderRadius.circular(10),
                              border: Border.all(
                                color: badgeColor.withValues(alpha: 0.5),
                                width: 1,
                              ),
                            ),
                            child: Row(
                              mainAxisAlignment: MainAxisAlignment.spaceBetween,
                              children: [
                                Row(
                                  children: [
                                    Icon(
                                      isPaired ? Icons.cloud_done_rounded : Icons.cloud_outlined,
                                      color: badgeColor,
                                      size: 18,
                                    ),
                                    const SizedBox(width: 8),
                                    Column(
                                      crossAxisAlignment: CrossAxisAlignment.start,
                                      children: [
                                        const Text(
                                          "Aegis Cloud Profile",
                                          style: TextStyle(
                                            color: Colors.white,
                                            fontSize: 12,
                                            fontWeight: FontWeight.bold,
                                          ),
                                        ),
                                        const SizedBox(height: 2),
                                        Row(
                                          children: [
                                            Container(
                                              width: 6,
                                              height: 6,
                                              decoration: BoxDecoration(
                                                color: badgeColor,
                                                shape: BoxShape.circle,
                                              ),
                                            ),
                                            const SizedBox(width: 4),
                                            Text(
                                              statusLabel,
                                              style: TextStyle(
                                                color: badgeColor,
                                                fontSize: 10,
                                                fontWeight: FontWeight.w500,
                                              ),
                                            ),
                                            if (isPaired && authManager.confirmedAttributionPatientId != null) ...[
                                              const SizedBox(width: 4),
                                              Text(
                                                "(${authManager.confirmedAttributionPatientId})",
                                                style: const TextStyle(
                                                  color: Colors.white54,
                                                  fontSize: 10,
                                                ),
                                              ),
                                            ],
                                          ],
                                        ),
                                      ],
                                    ),
                                  ],
                                ),
                                OutlinedButton(
                                  key: const Key('open_pairing_modal_button'),
                                  style: OutlinedButton.styleFrom(
                                    side: BorderSide(color: badgeColor, width: 1),
                                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                                    minimumSize: Size.zero,
                                    tapTargetSize: MaterialTapTargetSize.shrinkWrap,
                                  ),
                                  onPressed: () {
                                    AegisDevicePairingModal.show(context);
                                  },
                                  child: Text(
                                    isPaired ? "Manage" : "Pair",
                                    style: TextStyle(
                                      color: badgeColor,
                                      fontSize: 11,
                                      fontWeight: FontWeight.bold,
                                    ),
                                  ),
                                ),
                              ],
                            ),
                          );
                        },
                      ),

                      // Vitals input fields
                      Row(
                        children: [
                          Expanded(
                            child: TextField(
                              controller: sysController,
                              keyboardType: TextInputType.number,
                              style: const TextStyle(color: Colors.white),
                              decoration: const InputDecoration(
                                labelText: "Sys",
                                labelStyle: TextStyle(color: Colors.white54),
                              ),
                            ),
                          ),
                          const SizedBox(width: 8),
                          Expanded(
                            child: TextField(
                              controller: diaController,
                              keyboardType: TextInputType.number,
                              style: const TextStyle(color: Colors.white),
                              decoration: const InputDecoration(
                                labelText: "Dia",
                                labelStyle: TextStyle(color: Colors.white54),
                              ),
                            ),
                          ),
                          const SizedBox(width: 8),
                          Expanded(
                            child: TextField(
                              controller: pulseController,
                              keyboardType: TextInputType.number,
                              style: const TextStyle(color: Colors.white),
                              decoration: const InputDecoration(
                                labelText: "Pulse",
                                labelStyle: TextStyle(color: Colors.white54),
                              ),
                            ),
                          ),
                          const SizedBox(width: 8),
                          Expanded(
                            child: TextField(
                              controller: spo2Controller,
                              keyboardType: TextInputType.number,
                              style: const TextStyle(color: Colors.white),
                              decoration: const InputDecoration(
                                labelText: "SpO2",
                                labelStyle: TextStyle(color: Colors.white54),
                              ),
                            ),
                          ),
                        ],
                      ),

                      // Vision ECG digitization block
                      if (vault.ecgSummary != null && vault.ecgSummary!.isNotEmpty) ...[
                        const SizedBox(height: 15),
                        Container(
                          width: double.infinity,
                          padding: const EdgeInsets.all(10),
                          decoration: BoxDecoration(
                            color: const Color(0x66000000),
                            borderRadius: BorderRadius.circular(8),
                            border: Border.all(color: Colors.greenAccent.withOpacity(0.3)),
                          ),
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Row(
                                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                                children: [
                                  const Text(
                                    "VISION DIGITIZATION (ECG):",
                                    style: TextStyle(
                                      color: Colors.greenAccent,
                                      fontSize: 10,
                                      fontWeight: FontWeight.bold,
                                    ),
                                  ),
                                  InkWell(
                                    onTap: () {
                                      vault.updateSmartWatchMetrics(ecgSummary: "");
                                      Navigator.pop(context);
                                    },
                                    child: const Icon(Icons.delete_outline, color: Colors.redAccent, size: 14),
                                  )
                                ],
                              ),
                              const SizedBox(height: 6),
                              Text(
                                vault.ecgSummary!,
                                style: const TextStyle(
                                  color: Colors.white70,
                                  fontSize: 11,
                                  fontFamily: 'Courier',
                                ),
                              ),
                            ],
                          ),
                        ),
                      ],
                    ],
                  ),
                ),
              ),

              const SizedBox(height: 15),

              // Save button at the bottom
              SizedBox(
                width: double.maxFinite,
                child: ElevatedButton(
                  style: ElevatedButton.styleFrom(
                    backgroundColor: Colors.cyanAccent,
                    padding: const EdgeInsets.symmetric(vertical: 12),
                  ),
                  onPressed: () {
                    final int? pulse = int.tryParse(pulseController.text);
                    final int? sys = int.tryParse(sysController.text);
                    final int? dia = int.tryParse(diaController.text);
                    final int? spo2 = int.tryParse(spo2Controller.text);

                    // 🚀 Dispatch manual vitals entry via HealthDataProvider
                    context.read<HealthDataProvider>().dispatchManualInput(
                      pulse: pulse,
                      systolic: sys,
                      diastolic: dia,
                      spo2: spo2,
                    );

                    Navigator.pop(context);
                  },
                  child: const Text(
                    "SAVE",
                    style: TextStyle(color: Colors.black, fontWeight: FontWeight.bold),
                  ),
                ),
              )
            ],
          ),
        );
      },
    );
  }

  @override
  Widget build(BuildContext context) {
    return Consumer2<VaultService, AuthSessionManager>(
      builder: (context, vault, authManager, child) {
        final hasEcg = vault.ecgSummary != null && vault.ecgSummary!.isNotEmpty;
        Color authDotColor;
        switch (authManager.status) {
          case AuthSessionStatus.authenticated:
            authDotColor = Colors.greenAccent;
            break;
          case AuthSessionStatus.expired:
            authDotColor = Colors.amberAccent;
            break;
          case AuthSessionStatus.rateLimited:
            authDotColor = Colors.orangeAccent;
            break;
          case AuthSessionStatus.unauthenticated:
            authDotColor = Colors.white24;
            break;
        }

        return GestureDetector(
          onTap: () => showQuickEditModal(context),
          child: Container(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
            decoration: BoxDecoration(
              color: const Color(0xFF161B22).withOpacity(0.9),
              borderRadius: BorderRadius.circular(20),
              border: Border.all(color: Colors.cyanAccent.withOpacity(0.4), width: 1),
              boxShadow: [
                BoxShadow(
                  color: Colors.cyanAccent.withOpacity(0.12),
                  blurRadius: 10,
                  spreadRadius: 1,
                )
              ],
            ),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                const Icon(Icons.watch_rounded, color: Colors.cyanAccent, size: 16),
                const SizedBox(width: 6),
                const Text(
                  "Smart Watch",
                  style: TextStyle(
                    color: Colors.white,
                    fontSize: 12,
                    fontWeight: FontWeight.w600,
                  ),
                ),
                const SizedBox(width: 6),
                Container(
                  key: const Key('vitals_card_auth_dot'),
                  width: 6,
                  height: 6,
                  decoration: BoxDecoration(
                    color: authDotColor,
                    shape: BoxShape.circle,
                  ),
                ),
                if (hasEcg) ...[
                  const SizedBox(width: 6),
                  Container(
                    width: 6,
                    height: 6,
                    decoration: const BoxDecoration(
                      color: Colors.greenAccent,
                      shape: BoxShape.circle,
                    ),
                  ),
                ],
              ],
            ),
          ),
        );
      },
    );
  }
}

// ⏰ VITALS TIME / DEBUG WIDGET (RIGHT OVAL IN TOP BAR)
class TimeHeaderCard extends StatelessWidget {
  final VoidCallback? onTap;

  const TimeHeaderCard({super.key, this.onTap});

  @override
  Widget build(BuildContext context) {
    final now = DateTime.now();
    final timeString = "${now.hour.toString().padLeft(2, '0')}:${now.minute.toString().padLeft(2, '0')}";

    return GestureDetector(
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
        decoration: BoxDecoration(
          color: const Color(0xFF161B22).withOpacity(0.9),
          borderRadius: BorderRadius.circular(20),
          border: Border.all(color: Colors.purpleAccent.withOpacity(0.4), width: 1),
          boxShadow: [
            BoxShadow(
              color: Colors.purpleAccent.withOpacity(0.12),
              blurRadius: 10,
              spreadRadius: 1,
            )
          ],
        ),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Icon(Icons.access_time_rounded, color: Colors.purpleAccent, size: 16),
            const SizedBox(width: 6),
            Text(
              timeString,
              style: const TextStyle(
                color: Colors.white,
                fontSize: 12,
                fontWeight: FontWeight.w600,
                fontFamily: 'Courier',
              ),
            ),
          ],
        ),
      ),
    );
  }
}