import 'dart:async';
import 'dart:io';
import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:file_picker/file_picker.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:image_picker/image_picker.dart';
import 'package:provider/provider.dart';
import 'services/vault_service.dart';
import 'models/health_dashboard_models.dart';
import 'widgets/athena_welcome_hud.dart';
import 'widgets/clinical_reports_hud.dart';
import 'widgets/uploads_labs_hud.dart';
import 'widgets/smart_watch_wellness_hud.dart';
import 'widgets/neo_cycle_confirmation_hud.dart';
import 'widgets/neo_floating_capsule.dart';
import 'widgets/health_dashboard_scene.dart';
import 'services/clinical_document_downloader.dart';
import 'services/wellness_read_state_store.dart';
import 'services/neo_cycle_ui_controller.dart';
import 'services/neo_cycle_start_coordinator.dart';
import 'anamnesis_screen.dart';
import 'services/time_service.dart';
import 'widgets/debug_time_panel.dart';
import 'services/athena_trigger_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/vitals_activity_check_modal.dart';
import 'widgets/workout_session_modal.dart';
import 'widgets/emergency_medical_modal.dart';
import 'services/health_data_provider.dart';
import 'services/watch_vitals_provider.dart';
import 'services/watch/health_connect_watch_provider.dart';
import 'services/watch/health_connect_sync_service.dart';
import 'services/watch/wear_sensor_sync_service.dart';
import 'services/watch/watch_connection_state.dart';
import 'services/notifications/user_notification_coordinator.dart';
import 'services/api/aegis_api_client.dart';
import 'services/api/vitals_api_models.dart';
import 'services/api/medical_ai_api_models.dart';
import 'services/api/wellness_api_models.dart';
import 'services/auth/auth_session_manager.dart';
import 'services/auth/native_auth_coordinator_client.dart';
import 'services/sync/vitals_sync_queue.dart';
import 'widgets/aegis_device_pairing_modal.dart';
import 'widgets/aegis_shutters.dart';
import 'screens/doctor_document_view_screen.dart';
import 'prototypes/aegis_splash_hologram_prototype.dart';

/// Safe testable TokenProvider abstraction for standard Aegis mobile runtime.
/// In standard mobile builds prior to Stage 5.3 user authentication, returns null.
/// Compile-time embedding of global AEGIS_API_SECRET is strictly forbidden.
Future<String?> standardRuntimeTokenProvider() async => null;

void main() => runApp(
  MultiProvider(
    providers: [
      ChangeNotifierProvider(create: (_) => VaultService()),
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
            nativeAuthCoordinator: MethodChannelNativeAuthCoordinatorClient(),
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

      // ⌚ HealthConnectWatchProvider: Real Android Health Connect adapter (S2 Contour A)
      Provider<HealthConnectWatchProvider>(
        create: (context) {
          final healthProvider = context.read<HealthDataProvider>();
          final hcProvider = HealthConnectWatchProvider(
            onConnectionStateChanged: (state) {
              try {
                healthProvider.updateWatchConnectionState(state);
              } catch (_) {}
            },
          );
          healthProvider.onPatientSessionReset =
              hcProvider.resetPatientScopedState;
          return hcProvider;
        },
      ),
      ProxyProvider<HealthConnectWatchProvider, WatchVitalsProvider>(
        update: (_, hcProvider, _) => hcProvider,
      ),

      // 🔄 HealthConnectSyncService: S3 automatic incremental & WorkManager background sync
      ChangeNotifierProvider<HealthConnectSyncService>(
        lazy: false,
        create: (context) {
          final healthProvider = context.read<HealthDataProvider>();
          final hcWatchProvider = context.read<HealthConnectWatchProvider>();
          final syncService = HealthConnectSyncService(
            apiClient: context.read<AegisApiClient>(),
            vaultService: context.read<VaultService>(),
            healthDataProvider: healthProvider,
            syncQueue: context.read<VitalsSyncQueue>(),
            authSessionManager: context.read<AuthSessionManager>(),
          );
          healthProvider.onPatientSessionReset = () {
            hcWatchProvider.resetPatientScopedState();
            unawaited(syncService.resetForPatientSwitch());
          };
          return syncService;
        },
      ),

      // 📡 WearSensorSyncService: S4-B / S4-C live Wear OS Data Layer transport & scenario sync
      ChangeNotifierProvider<WearSensorSyncService>(
        lazy: false,
        create: (context) {
          final healthProvider = context.read<HealthDataProvider>();
          final hcWatchProvider = context.read<HealthConnectWatchProvider>();
          final hcSyncService = context.read<HealthConnectSyncService>();
          final wearSync = WearSensorSyncService(
            apiClient: context.read<AegisApiClient>(),
            vaultService: context.read<VaultService>(),
            healthDataProvider: healthProvider,
            syncQueue: context.read<VitalsSyncQueue>(),
            authSessionManager: context.read<AuthSessionManager>(),
            vitalsMonitorService: context.read<VitalsMonitorService>(),
            enableLiveMedicalTriggers: true,
          );
          healthProvider.onPatientSessionReset = () {
            hcWatchProvider.resetPatientScopedState();
            unawaited(hcSyncService.resetForPatientSwitch());
            unawaited(wearSync.resetForPatientSwitch());
          };
          return wearSync;
        },
      ),

      // 🔔 UserNotificationCoordinator: NOTIF-01 FCM token lifecycle, read-state dismissal & deep-link routing
      ChangeNotifierProvider<UserNotificationCoordinator>(
        lazy: false,
        create: (context) {
          final healthProvider = context.read<HealthDataProvider>();
          final hcWatchProvider = context.read<HealthConnectWatchProvider>();
          final hcSyncService = context.read<HealthConnectSyncService>();
          final wearSync = context.read<WearSensorSyncService>();
          final notifCoord = UserNotificationCoordinator(
            apiClient: context.read<AegisApiClient>(),
            authSessionManager: context.read<AuthSessionManager>(),
            vaultService: context.read<VaultService>(),
          );
          healthProvider.onPatientSessionReset = () {
            hcWatchProvider.resetPatientScopedState();
            unawaited(hcSyncService.resetForPatientSwitch());
            unawaited(wearSync.resetForPatientSwitch());
            unawaited(notifCoord.resetForPatientSwitchOrLogout());
          };
          return notifCoord;
        },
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
          try {
            final auth = context.read<AuthSessionManager>();
            final vitals = context.read<VitalsMonitorService>();
            unawaited(
              auth
                  .syncFromNativeIfNewer()
                  .catchError((_) {})
                  .then((_) => vitals.retryPendingMode2ResponseIfEligible().catchError((_) => null)),
            );
            final notifCoord = context.read<UserNotificationCoordinator>();
            unawaited(notifCoord.onAppResumed().catchError((_) {}));
          } catch (_) {}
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
          try {
            final hcProvider = context.read<HealthConnectWatchProvider>();
            unawaited(
              hcProvider.refreshConnectionState().catchError((_) {
                return const WatchConnectionState.unavailable();
              }),
            );
          } catch (_) {}
          try {
            final hcSync = context.read<HealthConnectSyncService>();
            unawaited(
              hcSync.onActiveSessionReady().catchError((_) {}),
            );
          } catch (_) {}
          try {
            final wearSync = context.read<WearSensorSyncService>();
            unawaited(
              wearSync.onAppResumed().catchError((_) {}),
            );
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
    if (vault.isDashboardOpenConfirmedForCycle(vault.consiliumCycleId)) {
      return AegisOnboardingStage.atlas;
    }
    return AegisOnboardingStage.primaryConsilium;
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
              confirmDashboardOpen:
                  !vault.isConsiliumAwaitingDashboardOpenForCycle(statusCycleId),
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

    if (stage != AegisOnboardingStage.atlas) {
      _maybeScheduleServerVerification(
        vault: vault,
        auth: auth,
        apiClient: apiClient,
      );

      if (_isCheckingServerStatus && !_hasMountedInteractiveStage) {
        return _buildLoadingScaffold();
      }
      _hasMountedInteractiveStage = true;
    } else {
      _hasMountedInteractiveStage = false;
    }

    final String patientKey = vault.activePatientId ?? 'guest';
    final String cycleKey = vault.anamnesisCycleId ?? 'none';
    final String anamnesisCycleScope = vault.isNeoReassessment
        ? 'neo_${vault.consiliumCycleId ?? 'pending'}'
        : 'initial';

    if (stage == AegisOnboardingStage.labs ||
        stage == AegisOnboardingStage.primaryConsilium ||
        stage == AegisOnboardingStage.atlas) {
      final bool isPureFadeToAtlas = stage == AegisOnboardingStage.atlas;
      final bool isCinematicFirstReveal =
          isPureFadeToAtlas && vault.hasPendingCinematicDashboardReveal;
      final Widget stageChild;
      if (stage == AegisOnboardingStage.labs) {
        stageChild = UploadAnalysisScreen(
          key: ValueKey('onboarding_labs_${patientKey}_$cycleKey'),
          managedByRootGate: true,
        );
      } else if (stage == AegisOnboardingStage.primaryConsilium) {
        stageChild = AegisConsiliumScreen(
          key: ValueKey('onboarding_consilium_${patientKey}_$cycleKey'),
          managedByRootGate: true,
        );
      } else {
        stageChild = AtlasScreen(
          key: const ValueKey('onboarding_atlas'),
          isFirstReveal: isCinematicFirstReveal,
          revealStartOffsetMs: isCinematicFirstReveal ? 300 : 0,
        );
      }
      return _buildConsiliumFadeThroughSwitcher(
        context: context,
        activeChild: stageChild,
        usePureFade: isPureFadeToAtlas,
        pureFadeDurationMs: isCinematicFirstReveal ? 350 : 200,
      );
    }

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
      case AegisOnboardingStage.primaryConsilium:
      case AegisOnboardingStage.atlas:
        return const AtlasScreen(key: ValueKey('onboarding_atlas'));
    }
  }

  /// Declarative transition for:
  /// `Data & Consilium (labs) -> Consilium Active (primaryConsilium)` (550 ms fade-through)
  /// and `Consilium Active -> Atlas (atlas)` (C4-G.4 pure `FadeTransition`: 350 ms on first
  /// reveal overlapping Core Shockwave / Anatomy Materialization, 200 ms on repeat entry).
  Widget _buildConsiliumFadeThroughSwitcher({
    required BuildContext context,
    required Widget activeChild,
    bool usePureFade = false,
    int pureFadeDurationMs = 350,
  }) {
    final bool reduceMotion =
        MediaQuery.maybeOf(context)?.disableAnimations ?? false;
    final Duration duration = reduceMotion
        ? Duration.zero
        : Duration(milliseconds: usePureFade ? pureFadeDurationMs : 550);
    final Key? activeKey = activeChild.key;

    return AnimatedSwitcher(
      key: const Key('root_gate_fade_through_switcher'),
      duration: duration,
      reverseDuration: duration,
      switchInCurve: Curves.easeOutCubic,
      switchOutCurve: Curves.easeInCubic,
      transitionBuilder: (Widget child, Animation<double> animation) {
        final bool isIncoming = child.key == activeKey;
        if (usePureFade) {
          return IgnorePointer(
            ignoring: !isIncoming,
            child: FadeTransition(
              opacity: animation,
              child: child,
            ),
          );
        }
        if (isIncoming) {
          final fadeIn = CurvedAnimation(
            parent: animation,
            curve: const Interval(0.25, 1.0, curve: Curves.easeOutCubic),
          );
          final scaleIn = Tween<double>(begin: 0.96, end: 1.0).animate(
            CurvedAnimation(
              parent: animation,
              curve: const Interval(0.15, 1.0, curve: Curves.easeOutCubic),
            ),
          );
          return FadeTransition(
            opacity: fadeIn,
            child: ScaleTransition(
              scale: scaleIn,
              child: child,
            ),
          );
        } else {
          final fadeOut = CurvedAnimation(
            parent: animation,
            curve: const Interval(0.45, 1.0, curve: Curves.easeInCubic),
          );
          final scaleOut = Tween<double>(begin: 0.94, end: 1.0).animate(
            CurvedAnimation(
              parent: animation,
              curve: const Interval(0.40, 1.0, curve: Curves.easeInCubic),
            ),
          );
          return IgnorePointer(
            ignoring: true,
            child: FadeTransition(
              opacity: fadeOut,
              child: ScaleTransition(
                scale: scaleOut,
                child: child,
              ),
            ),
          );
        }
      },
      child: activeChild,
    );
  }
}

enum _AtlasIntroStage {
  settled,
  revealing,
  preAthenaPause,
  athenaHud,
}

class AtlasScreen extends StatefulWidget {
  @visibleForTesting
  final bool? debugToolsEnabledOverride;

  /// Optional fixed status override strictly for debug visual verification / widget tests.
  /// Ignored in release builds; production always resolves from Vault reports (defaulting to `noData`).
  @visibleForTesting
  final Map<OrganSystemId, SystemStatus>? debugSystemStatusesOverride;

  /// Plays the C4-G.4 1600 ms cinematic Dashboard reveal (`300–950 ms` Anatomy
  /// Materialization + `850–1550 ms` Eight Systems Cascade) when entering from
  /// `OPEN HEALTH DASHBOARD` for the first time.
  final bool isFirstReveal;

  /// Timeline start offset in ms (typically `300` when overlapping the `0–380 ms`
  /// Consilium Active Core Shockwave so total choreography finishes at `1600 ms`).
  final int revealStartOffsetMs;

  /// Test-only navigation hook for verifying resilient error recovery if
  /// `MEET ATHENA -> CuratorChatScreen` push throws. Null in production.
  @visibleForTesting
  final Future<void> Function(BuildContext context)?
      debugMeetAthenaNavigatorOverride;

  /// Optional test-only override for saving downloaded Clinical Documents PDFs.
  /// Null in production (uses native Android MediaStore Downloads / desktop FilePicker).
  @visibleForTesting
  final ClinicalDocumentSaveOverride? customPdfSaver;

  /// Optional test-only override for the local Wellness read-status registry.
  @visibleForTesting
  final WellnessReadStateStore? customWellnessReadStore;

  /// Optional test-only override for the local NEO docked-state UI registry.
  @visibleForTesting
  final NeoCycleUiStateStore? customNeoUiStateStore;

  const AtlasScreen({
    super.key,
    this.debugToolsEnabledOverride,
    this.debugSystemStatusesOverride,
    this.isFirstReveal = false,
    this.revealStartOffsetMs = 0,
    this.debugMeetAthenaNavigatorOverride,
    this.customPdfSaver,
    this.customWellnessReadStore,
    this.customNeoUiStateStore,
  });

  @override
  AtlasScreenState createState() => AtlasScreenState();
}

const bool _kUseDebugMockDashboardStatuses = bool.fromEnvironment(
  'AEGIS_DASHBOARD_DEBUG_MOCK_STATUSES',
  defaultValue: false,
);

class AtlasScreenState extends State<AtlasScreen>
    with WidgetsBindingObserver, TickerProviderStateMixin {
  late final AthenaTriggerService _athenaTriggerService;
  late final AnimationController _revealController;
  Timer? _preAthenaPauseTimer;

  _AtlasIntroStage _introStage = _AtlasIntroStage.settled;
  bool _didInitializeIntroSequence = false;
  bool _isMeetAthenaInFlight = false;
  String? _athenaHudErrorMessage;

  static const int _kDashboardRevealTotalMs = 1600;
  static const Duration _kPreAthenaPauseDuration = Duration(milliseconds: 1500);

  bool get _isDebugToolsEnabled =>
      kDebugMode && (widget.debugToolsEnabledOverride ?? true);

  // 1. Храним ссылку на сервис для отписки в dispose
  VitalsMonitorService? _vitalsService;
  AuthSessionManager? _authSessionManager;
  String? _trackedPatientId;
  bool _isLoadingConsilium = false;
  String? _consiliumErrorMessage;
  int _consiliumFetchEpoch = 0;
  ClientCascadeStatusResponse? _latestCascadeStatus;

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
  // Clinical Reports HUD (Summary) read-only state (strictly patient- and cycle-fenced)
  bool _isClinicalReportsHudOpen = false;
  bool _isSwitchingSummaryCycle = false;
  String? _publishedSummaryCycleId;
  List<ClientReferralDocumentItem> _clinicalDocuments = const [];
  String? _clinicalDocumentsPatientId;
  bool _isLoadingClinicalDocuments = false;
  String? _clinicalDocumentsError;
  int _clinicalDocumentsFetchEpoch = 0;

  // Uploads & Labs HUD state (strictly patient- and session-epoch-fenced)
  bool _isUploadsLabsHudOpen = false;
  LabSchedulingStatusResponse? _labSchedulingStatus;
  String? _labSchedulingStatusPatientId;
  bool _isUploadingLabFiles = false;
  int _uploadingLabFilesCount = 0;
  String? _labUploadSyncError;
  int _labSchedulingFetchEpoch = 0;

  // Smart Watch / Wellness Journal HUD state (read-only consumer of Wellness Backend APIs,
  // strictly patient-, cycle-, and session-epoch-fenced)
  late final WellnessReadStateStore _wellnessReadStore;
  bool _ownsWellnessReadStore = false;
  bool _isWellnessHudOpen = false;
  int? _wellnessHudInitialWeek;
  int? _wellnessHudInitialDay;
  WellnessJournalResponse? _wellnessJournal;
  String? _wellnessJournalPatientId;
  WellnessSyncStatusResponse? _wellnessSyncStatus;
  bool _isLoadingWellnessJournal = false;
  String? _wellnessJournalError;
  int _wellnessFetchEpoch = 0;

  // New Clinical Cycle (NEO) UI state, reusable confirmation HUD & Move to Summary flight
  late final NeoCycleUiStateStore _neoUiStateStore;
  bool _ownsNeoUiStateStore = false;
  final NeoCycleStartCoordinator _neoStartCoordinator = NeoCycleStartCoordinator();
  final GlobalKey _neoFloatingCapsuleKey = GlobalKey();
  final GlobalKey _summaryIconAnchorKey = GlobalKey();
  late final AnimationController _summaryLandingPulseController;
  bool _isNeoConfirmationHudOpen = false;
  bool _neoConfirmationShowMoveToSummary = false;
  NeoOfferEventKey? _pendingNeoOfferEventKey;
  String? _completedNeoSourceCycleId;
  bool _isNeoFlightAirborne = false;
  OverlayEntry? _neoFlightOverlayEntry;
  int _neoFlightEpoch = 0;

  bool _isActivityModalOpen = false;
  bool _isWorkoutModalOpen = false;
  bool _isCriticalModalOpen = false;
  AppLifecycleState _appLifecycleState =
      WidgetsBinding.instance.lifecycleState ?? AppLifecycleState.resumed;

  @override
  void initState() {
    super.initState();
    _athenaTriggerService = AthenaTriggerService();
    if (widget.customWellnessReadStore != null) {
      _wellnessReadStore = widget.customWellnessReadStore!;
      _ownsWellnessReadStore = false;
    } else {
      _wellnessReadStore = WellnessReadStateStore();
      _ownsWellnessReadStore = true;
    }
    _wellnessReadStore.addListener(_onWellnessReadStateChanged);
    unawaited(_wellnessReadStore.load());

    if (widget.customNeoUiStateStore != null) {
      _neoUiStateStore = widget.customNeoUiStateStore!;
      _ownsNeoUiStateStore = false;
    } else {
      _neoUiStateStore = NeoCycleUiStateStore();
      _ownsNeoUiStateStore = true;
    }
    _neoUiStateStore.addListener(_onNeoUiStateChanged);
    unawaited(_neoUiStateStore.load());

    _summaryLandingPulseController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 160),
    );

    _revealController = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: _kDashboardRevealTotalMs),
    )..addStatusListener(_onRevealAnimationStatusChanged);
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

      _initializeDashboardRevealAndAthenaBriefing();

      // 2. Сохраняем экземпляр и подписываемся
      _vitalsService = context.read<VitalsMonitorService>();
      _vitalsService?.addListener(_onVitalsStateChanged);

      _authSessionManager = context.read<AuthSessionManager>();
      _trackedPatientId = _authSessionManager?.confirmedAttributionPatientId;
      _authSessionManager?.addListener(_onAuthSessionChanged);

      _fetchPrimaryConsiliumReports();
      _fetchLabLedgerState();
      _refreshWellnessJournalFromServer();
      _refreshWatchConnectionState();
      _attachWearScenarioDeepLinkHandler();
      _attachUserNotificationDeepLinkHandler();
    });
  }

  void _attachUserNotificationDeepLinkHandler() {
    if (!mounted) return;
    try {
      final notifCoord = Provider.of<UserNotificationCoordinator>(context, listen: false);
      notifCoord.onOpenUserNotificationLink = _handleUserNotificationNavigationLink;
      final pending = notifCoord.takePendingLink();
      if (pending != null) {
        _handleUserNotificationNavigationLink(pending);
      } else {
        unawaited(notifCoord.checkPendingUserNotificationLink());
      }
      final activePatientId = _authSessionManager?.confirmedAttributionPatientId?.trim() ?? '';
      final activeCycleId = (_vitalsService?.activeCycleId ??
              Provider.of<VaultService>(context, listen: false).consiliumCycleId ??
              '')
          .trim();
      if (activePatientId.isNotEmpty && activeCycleId.isNotEmpty) {
        unawaited(
          _wellnessReadStore.load().then((_) async {
            if (!mounted) return;
            await notifCoord.hydrateReadWellnessStateFromStore(
              patientId: activePatientId,
              cycleId: activeCycleId,
              readStateStore: _wellnessReadStore,
            );
          }),
        );
      }
    } catch (_) {}
  }

  String? _lastHandledUserNotifLinkKey;
  DateTime? _lastHandledUserNotifLinkAt;

  void _handleUserNotificationNavigationLink(UserNotificationNavigationRequest req) {
    if (!mounted) return;
    final auth = _authSessionManager;
    if (auth == null || !auth.isAuthenticated) return;
    final activePatientId = auth.confirmedAttributionPatientId?.trim();
    if (activePatientId == null || activePatientId.isEmpty) return;

    final dedupKey = '${req.notificationType}|${req.notificationId}|${req.chatId ?? ''}|${req.reportId ?? ''}';
    final now = DateTime.now();
    if (dedupKey.isNotEmpty &&
        _lastHandledUserNotifLinkKey == dedupKey &&
        _lastHandledUserNotifLinkAt != null &&
        now.difference(_lastHandledUserNotifLinkAt!).inSeconds < 3) {
      return;
    }
    _lastHandledUserNotifLinkKey = dedupKey;
    _lastHandledUserNotifLinkAt = now;

    final vault = Provider.of<VaultService>(context, listen: false);
    final activeCycleId = (_vitalsService?.activeCycleId ??
            vault.consiliumCycleId ??
            vault.activeOnboardingCycleId ??
            '')
        .trim();
    if (req.cycleId.isNotEmpty &&
        activeCycleId.isNotEmpty &&
        req.cycleId != activeCycleId) {
      return;
    }

    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      if (_authSessionManager?.confirmedAttributionPatientId?.trim() != activePatientId) {
        return;
      }

      if (req.notificationType == 'athena_message') {
        String? validatedChatId = req.chatId?.trim();
        if (validatedChatId != null && validatedChatId.isNotEmpty && activeCycleId.isNotEmpty) {
          if (!validatedChatId.contains(activeCycleId)) {
            validatedChatId = null;
          }
        }
        // Pop back to Dashboard root first so tapping an Athena notification from another chat/HUD
        // cleanly opens the exact target chat thread without stacking duplicate CuratorChatScreens.
        Navigator.of(context).popUntil((route) => route.isFirst);
        if (_isWellnessHudOpen || _isClinicalReportsHudOpen || _isUploadsLabsHudOpen) {
          setState(() {
            _isWellnessHudOpen = false;
            _wellnessHudInitialWeek = null;
            _wellnessHudInitialDay = null;
            _isClinicalReportsHudOpen = false;
            _isUploadsLabsHudOpen = false;
          });
        }
        Navigator.of(context).push(
          MaterialPageRoute(
            builder: (_) => CuratorChatScreen(
              initialChatId: validatedChatId,
              initialEmergencyTrigger: false,
            ),
          ),
        );
      } else if (req.notificationType == 'wellness_daily') {
        Navigator.of(context).popUntil((route) => route.isFirst);
        setState(() {
          _isClinicalReportsHudOpen = false;
          _isUploadsLabsHudOpen = false;
          _isNeoConfirmationHudOpen = false;
          _isWellnessHudOpen = false;
          _wellnessHudInitialWeek = req.calendarWeek;
          _wellnessHudInitialDay = req.calendarDay;
          _wellnessJournalError = null;
        });
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (!mounted) return;
          setState(() {
            _isWellnessHudOpen = true;
          });
          _refreshWellnessJournalFromServer();
        });
      } else if (req.notificationType == 'weekly_medical_update') {
        Navigator.of(context).popUntil((route) => route.isFirst);
        setState(() {
          _isClinicalReportsHudOpen = false;
          _isUploadsLabsHudOpen = false;
          _isWellnessHudOpen = false;
          _wellnessHudInitialWeek = null;
          _wellnessHudInitialDay = null;
          _isNeoConfirmationHudOpen = false;
        });
        _fetchPrimaryConsiliumReports(force: true);
      }
    });
  }

  void _attachWearScenarioDeepLinkHandler() {
    if (!mounted) return;
    try {
      final wearSync = Provider.of<WearSensorSyncService>(context, listen: false);
      wearSync.onOpenAthenaChatDeepLink = _openAthenaChatFromDeepLink;
      final pending = wearSync.takePendingDeepLink();
      if (pending != null) {
        _openAthenaChatFromDeepLink(pending);
      } else {
        unawaited(wearSync.checkPendingAthenaDeepLink());
      }
      unawaited(wearSync.syncMonitoringDirectiveFromBackend());
    } catch (_) {}
  }

  String? _lastHandledDeepLinkKey;
  DateTime? _lastHandledDeepLinkAt;

  void _openAthenaChatFromDeepLink(AthenaChatDeepLinkRequest req) {
    if (!mounted) return;
    // P1-7: Gate deep link navigation strictly on active authenticated patient session,
    // ignore untrusted external emergency_trigger, and deduplicate warm-start double triggers.
    final auth = _authSessionManager;
    if (auth == null || !auth.isAuthenticated) return;
    final activePatientId = auth.confirmedAttributionPatientId?.trim();
    if (activePatientId == null || activePatientId.isEmpty) return;

    // P1-1: If this critical Mode 2 escalation episode was already handled in-app via
    // syncMonitoringDirectiveFromBackend (which already closed WorkoutSessionModal, pushed
    // CuratorChatScreen, and opened EmergencyMedicalModal on top), skip duplicate deep-link push.
    if (req.episodeId != null &&
        _vitalsService?.hasHandledServerEscalationEpisode(req.episodeId) == true) {
      return;
    }

    final dedupKey = '${req.requestId ?? ''}|${req.chatId ?? ''}';
    final now = DateTime.now();
    if (dedupKey.isNotEmpty &&
        _lastHandledDeepLinkKey == dedupKey &&
        _lastHandledDeepLinkAt != null &&
        now.difference(_lastHandledDeepLinkAt!).inSeconds < 5) {
      return;
    }
    _lastHandledDeepLinkKey = dedupKey;
    _lastHandledDeepLinkAt = now;

    // Validate chat_id belongs to active cycle if supplied
    final activeCycleId = _vitalsService?.activeCycleId?.trim() ??
        Provider.of<VaultService>(context, listen: false).activeOnboardingCycleId?.trim();
    String? validatedChatId = req.chatId?.trim();
    if (validatedChatId != null && validatedChatId.isNotEmpty) {
      final matchesCycle = activeCycleId == null ||
          activeCycleId.isEmpty ||
          validatedChatId.contains(activeCycleId);
      if (!matchesCycle) {
        validatedChatId = null;
      }
    }

    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      if (_authSessionManager?.confirmedAttributionPatientId?.trim() != activePatientId) {
        return;
      }
      Navigator.of(context).push(
        MaterialPageRoute(
          builder: (_) => CuratorChatScreen(
            initialChatId: validatedChatId,
            // Never trust unauthenticated external intent emergency_trigger; use server-verified monitor state
            initialEmergencyTrigger: _vitalsService?.pendingEmergencyTrigger == true,
          ),
        ),
      );
    });
  }

  void _refreshWatchConnectionState() {
    if (!mounted) return;
    try {
      final hcProvider = Provider.of<HealthConnectWatchProvider>(
        context,
        listen: false,
      );
      unawaited(
        hcProvider.refreshConnectionState().catchError((_) {
          return const WatchConnectionState.unavailable();
        }),
      );
    } catch (_) {}
  }

  void _onWellnessReadStateChanged() {
    if (!mounted) return;
    setState(() {});
  }

  void _onNeoUiStateChanged() {
    if (!mounted) return;
    setState(() {});
  }

  void _cancelNeoFlightOverlay() {
    _neoFlightEpoch++;
    try {
      _neoFlightOverlayEntry?.remove();
    } catch (_) {}
    _neoFlightOverlayEntry = null;
    _isNeoFlightAirborne = false;
  }

  void _onAuthSessionChanged() {
    if (!mounted) return;
    final currentId = _authSessionManager?.confirmedAttributionPatientId;
    if (currentId != _trackedPatientId) {
      _trackedPatientId = currentId;
      _cancelNeoFlightOverlay();
      _pendingNeoOfferEventKey = null;
      _completedNeoSourceCycleId = null;
      _labLedgerFetchEpoch++;
      _labLedgerErrorMessage = null;
      _isLoadingLabLedger = false;
      _weeklyConsiliumFetchEpoch++;
      _stableWeeklyIdempotencyKey = null;
      _activeWeeklySprintKey = null;
      _weeklyConsiliumErrorMessage = null;
      _weeklyFollowupsNotice = null;
      _clinicalDocumentsFetchEpoch++;
      _clinicalDocuments = const [];
      _clinicalDocumentsPatientId = null;
      _clinicalDocumentsError = null;
      _isLoadingClinicalDocuments = false;
      _publishedSummaryCycleId = null;
      _isSwitchingSummaryCycle = false;
      _latestCascadeStatus = null;
      _labSchedulingFetchEpoch++;
      _labSchedulingStatus = null;
      _labSchedulingStatusPatientId = null;
      _isUploadingLabFiles = false;
      _uploadingLabFilesCount = 0;
      _labUploadSyncError = null;
      _wellnessFetchEpoch++;
      _wellnessJournal = null;
      _wellnessJournalPatientId = null;
      _wellnessSyncStatus = null;
      _isLoadingWellnessJournal = false;
      _wellnessJournalError = null;
      try {
        Provider.of<HealthConnectWatchProvider>(context, listen: false)
            .resetPatientScopedState();
      } catch (_) {}
      _refreshWatchConnectionState();
      if (_isClinicalReportsHudOpen ||
          _isUploadsLabsHudOpen ||
          _isWellnessHudOpen ||
          _isNeoConfirmationHudOpen ||
          _isExecutingWeeklyConsilium ||
          _weeklyConsiliumIsBusy) {
        setState(() {
          _isClinicalReportsHudOpen = false;
          _isUploadsLabsHudOpen = false;
          _isWellnessHudOpen = false;
          _isNeoConfirmationHudOpen = false;
          _neoConfirmationShowMoveToSummary = false;
          _isExecutingWeeklyConsilium = false;
          _weeklyConsiliumIsBusy = false;
        });
      } else {
        setState(() {});
      }
      _fetchPrimaryConsiliumReports();
      _fetchLabLedgerState(force: true);
      _refreshWellnessJournalFromServer();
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
        setState(() {
          _isLoadingLabLedger = false;
          _labLedgerErrorMessage = null;
        });
      }
    } on AegisNetworkException catch (e) {
      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingLabLedger = false;
          _labLedgerErrorMessage = 'Network error syncing lab ledger: ${e.message}';
        });
      }
    } on AegisTimeoutException catch (_) {
      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingLabLedger = false;
          _labLedgerErrorMessage = 'Lab ledger sync timed out';
        });
      }
    } on AegisApiException catch (e) {
      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingLabLedger = false;
          _labLedgerErrorMessage = e.message;
        });
      }
    } catch (e) {
      if (mounted &&
          _labLedgerFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingLabLedger = false;
          _labLedgerErrorMessage = 'Lab ledger sync error: $e';
        });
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
          statusCycleId != vaultService.consiliumCycleId &&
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

      // NEO Document-Published Trigger (§2.2): whenever server cascade/status reports a
      // published doctor document (or we have cached documents to verify against revocation),
      // synchronize GET /api/v1/client/referral/documents immediately without waiting for the
      // user to open Summary or read the PDF.
      if (NeoCycleUiStateStore.shouldSyncDocumentsForCascadeStatus(status) ||
          _clinicalDocuments.isNotEmpty) {
        unawaited(_fetchClinicalDocuments());
      }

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

      final bool isUnactivatedNeo = status.isNeoReassessment &&
          !status.isPrimaryConsiliumCompleted &&
          (status.activeCycleStatus == 'pending_reassessment' ||
              status.reassessmentStatus == 'pending_reassessment' ||
              status.reassessmentStatus == 'prepared');

      if (isUnactivatedNeo) {
        // NEO is pending_reassessment or prepared (NOT activated yet):
        // Keep displaying the previous active cycle's BASELINE & Weekly reports and
        // NEVER replace them with unactivated NEO results.
        final String? prevCycleId = (() {
          final fromStatus = status.previousCycleId?.trim();
          if (fromStatus != null && fromStatus.isNotEmpty) return fromStatus;
          final fromVaultPrev = vaultService.neoPreviousCycleId?.trim();
          if (fromVaultPrev != null && fromVaultPrev.isNotEmpty) return fromVaultPrev;
          final currentVaultCycle = vaultService.consiliumCycleId?.trim();
          if (currentVaultCycle != null &&
              currentVaultCycle.isNotEmpty &&
              currentVaultCycle != statusCycleId) {
            return currentVaultCycle;
          }
          return null;
        })();

        if (prevCycleId != null && prevCycleId.isNotEmpty) {
          _publishedSummaryCycleId = prevCycleId;
          final bool needsPrevHydration = force ||
              vaultService.getOverallReportForCycle(prevCycleId) == null;
          if (needsPrevHydration) {
            final prevReports =
                await apiClient.getClientReports(cycleId: prevCycleId);
            if (!mounted ||
                _consiliumFetchEpoch != fetchEpoch ||
                authManager.confirmedAttributionPatientId != patientId ||
                vaultService.sessionEpoch != initialVaultEpoch) {
              return;
            }
            await vaultService.recordArchivedCycleSummaryReports(
              cycleId: prevCycleId,
              reports: prevReports,
              expectedPatientId: patientId,
            );
            if (!mounted ||
                _consiliumFetchEpoch != fetchEpoch ||
                authManager.confirmedAttributionPatientId != patientId ||
                vaultService.sessionEpoch != initialVaultEpoch) {
              return;
            }
          }
        }

        setState(() {
          _isLoadingConsilium = false;
          _isSwitchingSummaryCycle = false;
          _consiliumErrorMessage = null;
        });
      } else if (status.hasActiveCycle && status.isPrimaryConsiliumCompleted && statusCycleId != null && statusCycleId.isNotEmpty) {
        final bool isSwitchingCycle =
            vaultService.consiliumCycleId != null &&
                vaultService.consiliumCycleId != statusCycleId;
        final int cachedWeeklyCount =
            vaultService.getWeeklyOverallReportsForCycle(statusCycleId).length;
        final int expectedWeeklyCount = status.weeklySprintNumber ?? 0;
        final bool needsWeeklyHydration = status.isWeeklyConsiliumCompleted &&
            (vaultService.activeWeeklyOverallReport == null ||
                (status.currentWeeklySprintId != null &&
                    status.currentWeeklySprintId!.trim().isNotEmpty &&
                    vaultService.activeWeeklySprintId != status.currentWeeklySprintId!.trim()) ||
                (expectedWeeklyCount > 0 && cachedWeeklyCount < expectedWeeklyCount));
        final bool hasPendingWeeklyOp =
            vaultService.getPendingWeeklyOperationForCycle(statusCycleId) != null;

        if (!force &&
            !isSwitchingCycle &&
            vaultService.isConsiliumCompleted &&
            vaultService.consiliumCycleId == statusCycleId &&
            !needsWeeklyHydration &&
            !hasPendingWeeklyOp) {
          setState(() {
            _publishedSummaryCycleId = statusCycleId;
            _isLoadingConsilium = false;
            _isSwitchingSummaryCycle = false;
            _consiliumErrorMessage = null;
          });
          return;
        }

        if (isSwitchingCycle) {
          setState(() {
            _isSwitchingSummaryCycle = true;
          });
        }

        final reports = await apiClient.getClientReports(cycleId: statusCycleId);

        // Epoch, attribution, and NEO-transition fence check after getClientReports:
        // Never allow an in-flight previous-cycle reports response to overwrite a newly
        // started NEO reassessment transition (e.g. when user opens Summary and quickly
        // taps Start New Clinical Cycle -> START NEW CYCLE).
        final bool becameStaleInNeo = vaultService.isNeoReassessment &&
            statusCycleId != vaultService.consiliumCycleId &&
            ((vaultService.neoPreviousCycleId != null &&
                    vaultService.neoPreviousCycleId!.isNotEmpty &&
                    statusCycleId == vaultService.neoPreviousCycleId) ||
                !status.isNeoReassessment ||
                vaultService.consiliumHistory.containsKey(statusCycleId));
        if (!mounted ||
            _consiliumFetchEpoch != fetchEpoch ||
            authManager.confirmedAttributionPatientId != patientId ||
            vaultService.sessionEpoch != initialVaultEpoch ||
            becameStaleInNeo) {
          return;
        }

        final bool saved = await vaultService.recordClientReports(
          cycleId: statusCycleId,
          reports: reports,
          expectedPatientId: patientId,
          confirmDashboardOpen:
              !vaultService.isConsiliumAwaitingDashboardOpenForCycle(statusCycleId),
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
            _isSwitchingSummaryCycle = false;
            _consiliumErrorMessage = 'Failed to securely persist consilium reports locally.';
          });
          return;
        }

        setState(() {
          _publishedSummaryCycleId = statusCycleId;
          _isLoadingConsilium = false;
          _isSwitchingSummaryCycle = false;
          _consiliumErrorMessage = null;
        });
        if (isSwitchingCycle ||
            (_wellnessJournal != null &&
                _wellnessJournal!.cycleId.trim().isNotEmpty &&
                _wellnessJournal!.cycleId.trim() != statusCycleId)) {
          _refreshWellnessJournalFromServer();
        }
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
              _isSwitchingSummaryCycle = false;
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
          _isSwitchingSummaryCycle = false;
          _consiliumErrorMessage = null;
        });
      }
    } on AegisNetworkException catch (e) {
      if (mounted && _consiliumFetchEpoch == fetchEpoch && authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingConsilium = false;
          _isSwitchingSummaryCycle = false;
          _consiliumErrorMessage = 'Network error: ${e.message}';
        });
      }
    } on AegisTimeoutException catch (_) {
      if (mounted && _consiliumFetchEpoch == fetchEpoch && authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingConsilium = false;
          _isSwitchingSummaryCycle = false;
          _consiliumErrorMessage = 'Request timed out';
        });
      }
    } on AegisApiException catch (e) {
      if (mounted && _consiliumFetchEpoch == fetchEpoch && authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingConsilium = false;
          _isSwitchingSummaryCycle = false;
          _consiliumErrorMessage = e.message;
        });
      }
    } catch (e) {
      if (mounted && _consiliumFetchEpoch == fetchEpoch && authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingConsilium = false;
          _isSwitchingSummaryCycle = false;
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

      // NEO Document-Published Trigger (§2.2): whenever server cascade/status reports a
      // published doctor document (or we have cached documents to verify against revocation),
      // synchronize GET /api/v1/client/referral/documents immediately without waiting for the
      // user to open Summary or read the PDF.
      if (NeoCycleUiStateStore.shouldSyncDocumentsForCascadeStatus(status) ||
          _clinicalDocuments.isNotEmpty) {
        unawaited(_fetchClinicalDocuments());
      }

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

      // NEO Document-Published Trigger (§2.2): whenever server cascade/status reports a
      // published doctor document (or we have cached documents to verify against revocation),
      // synchronize GET /api/v1/client/referral/documents immediately without waiting for the
      // user to open Summary or read the PDF.
      if (NeoCycleUiStateStore.shouldSyncDocumentsForCascadeStatus(status) ||
          _clinicalDocuments.isNotEmpty) {
        unawaited(_fetchClinicalDocuments());
      }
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
  String? get weeklyConsiliumErrorMessageForTesting =>
      _weeklyConsiliumErrorMessage;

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

    if (state == AlertState.waitingUserResponse &&
        !_isActivityModalOpen &&
        _appLifecycleState == AppLifecycleState.resumed) {
      _isActivityModalOpen = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) {
          VitalsActivityCheckModal.show(context).then((_) {
            _isActivityModalOpen = false;
            if (mounted &&
                _vitalsService?.currentState == AlertState.workoutActive &&
                !_isWorkoutModalOpen) {
              _onVitalsStateChanged();
            }
          });
        }
      });
    } else if (state == AlertState.workoutActive &&
        !_isWorkoutModalOpen &&
        !_isActivityModalOpen) {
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
    } else if (_vitalsService?.pendingWorkoutEmergencyEscalation != null &&
        !_isWorkoutModalOpen) {
      final escalation = _vitalsService!.consumePendingWorkoutEmergencyEscalation();
      if (escalation != null) {
        final int capturedEpoch = _vitalsService!.sessionEpoch;
        final String? capturedPatientId = _vitalsService!.activePatientId;
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (!mounted) return;
          if (_vitalsService?.sessionEpoch != capturedEpoch ||
              _vitalsService?.activePatientId != capturedPatientId) {
            return;
          }
          Navigator.of(context).push(
            MaterialPageRoute<void>(
              builder: (_) => CuratorChatScreen(
                initialChatId: escalation.emergencyChatId,
                initialEmergencyTrigger: escalation.emergencyTrigger,
              ),
            ),
          );
        });
      }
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
    _preAthenaPauseTimer?.cancel();
    _preAthenaPauseTimer = null;
    _revealController.removeStatusListener(_onRevealAnimationStatusChanged);
    _revealController.dispose();
    // 4. Обязательно отписываемся от слушателей
    _cancelNeoFlightOverlay();
    _summaryLandingPulseController.dispose();
    _neoUiStateStore.removeListener(_onNeoUiStateChanged);
    if (_ownsNeoUiStateStore) {
      _neoUiStateStore.dispose();
    }
    _wellnessReadStore.removeListener(_onWellnessReadStateChanged);
    if (_ownsWellnessReadStore) {
      _wellnessReadStore.dispose();
    }
    _authSessionManager?.removeListener(_onAuthSessionChanged);
    _vitalsService?.removeListener(_onVitalsStateChanged);
    try {
      Provider.of<WearSensorSyncService>(context, listen: false)
          .onOpenAthenaChatDeepLink = null;
    } catch (_) {}
    try {
      Provider.of<UserNotificationCoordinator>(context, listen: false)
          .onOpenUserNotificationLink = null;
    } catch (_) {}
    _athenaTriggerService.dispose();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    _appLifecycleState = state;
    if (state == AppLifecycleState.resumed && mounted) {
      _fetchPrimaryConsiliumReports(force: true);
      _fetchLabLedgerState(force: true);
      _refreshWellnessJournalFromServer();
      _refreshWatchConnectionState();
      unawaited(_syncWearScenarioOnResume());
    }
  }

  Future<void> _syncWearScenarioOnResume() async {
    try {
      final wearSync = Provider.of<WearSensorSyncService>(context, listen: false);
      await wearSync.syncMonitoringDirectiveFromBackend();
      if (!mounted) return;
      await wearSync.checkPendingAthenaDeepLink();
      if (mounted &&
          _appLifecycleState == AppLifecycleState.resumed &&
          _vitalsService?.currentState == AlertState.waitingUserResponse &&
          !_isActivityModalOpen) {
        _onVitalsStateChanged();
      }
    } catch (_) {}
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

  void _onRevealAnimationStatusChanged(AnimationStatus status) {
    if (!mounted || status != AnimationStatus.completed) {
      return;
    }
    if (_introStage != _AtlasIntroStage.revealing) {
      return;
    }

    try {
      HapticFeedback.lightImpact();
    } catch (_) {}

    final vault = Provider.of<VaultService>(context, listen: false);
    AuthSessionManager? auth;
    try {
      auth = Provider.of<AuthSessionManager>(context, listen: false);
    } catch (_) {
      auth = null;
    }

    unawaited(
      vault.markFirstDashboardRevealCompleted(
        expectedPatientId: auth?.confirmedAttributionPatientId,
        expectedSessionEpoch: vault.sessionEpoch,
      ),
    );

    final bool needsMandatoryBriefing =
        isPrimaryConsiliumConfirmed(vault: vault, auth: auth) &&
            !vault.hasSeenAthenaBriefing;

    if (needsMandatoryBriefing) {
      // C4-G.4 Section 3: 1500 ms clean Dashboard pause (1600 -> 3100 ms)
      // while interactions stay locked so Athena briefing cannot be skipped.
      setState(() {
        _introStage = _AtlasIntroStage.preAthenaPause;
      });
      _preAthenaPauseTimer?.cancel();
      _preAthenaPauseTimer = Timer(_kPreAthenaPauseDuration, () {
        if (!mounted || _introStage != _AtlasIntroStage.preAthenaPause) {
          return;
        }
        setState(() {
          _introStage = _AtlasIntroStage.athenaHud;
        });
      });
    } else {
      setState(() {
        _introStage = _AtlasIntroStage.settled;
      });
    }
  }

  /// Coordinates C4-G.4 first Dashboard reveal (1600 ms), 1500 ms clean pause,
  /// mandatory one-time `AthenaWelcomeHud`, and interruption recovery without
  /// ever re-triggering on rebuilds, repeat opens, or NEO cycles for an
  /// already-briefed patient.
  void _initializeDashboardRevealAndAthenaBriefing() {
    if (!mounted || _didInitializeIntroSequence) {
      return;
    }
    _didInitializeIntroSequence = true;

    final vault = Provider.of<VaultService>(context, listen: false);
    AuthSessionManager? auth;
    try {
      auth = Provider.of<AuthSessionManager>(context, listen: false);
    } catch (_) {
      auth = null;
    }

    // Legacy NEO welcome sheet is retired in C4-G.4: once a patient has seen
    // the Athena briefing, NEO opens Dashboard cleanly without duplicate popups.
    if (vault.needsNeoWelcome && vault.hasSeenAthenaBriefing) {
      vault.markNeoWelcomeShown();
    }

    final bool isCascadeFinished = isPrimaryConsiliumConfirmed(
      vault: vault,
      auth: auth,
    );
    final bool needsMandatoryBriefing =
        isCascadeFinished && !vault.hasSeenAthenaBriefing;
    final bool fromShockwave = vault.consumePendingCinematicDashboardReveal();
    final bool reduceMotion =
        MediaQuery.maybeOf(context)?.disableAnimations ?? false;

    final bool shouldRunFirstReveal = (widget.isFirstReveal ||
            fromShockwave ||
            (needsMandatoryBriefing && !vault.hasCompletedFirstDashboardReveal)) &&
        !reduceMotion;

    if (shouldRunFirstReveal) {
      final int startMs = (fromShockwave || widget.revealStartOffsetMs > 0)
          ? (widget.revealStartOffsetMs > 0 ? widget.revealStartOffsetMs : 300)
          : 0;
      final double startFraction =
          (startMs / _kDashboardRevealTotalMs).clamp(0.0, 0.95);
      setState(() {
        _introStage = _AtlasIntroStage.revealing;
      });
      _revealController.forward(from: startFraction);
      return;
    }

    // Interruption recovery or reduceMotion: if first reveal already finished
    // (or animations disabled) BEFORE the user tapped MEET ATHENA, bring the
    // user directly to the mandatory AthenaWelcomeHud without re-running consilium.
    if (needsMandatoryBriefing) {
      setState(() {
        _introStage = _AtlasIntroStage.athenaHud;
      });
      return;
    }

    if (_introStage != _AtlasIntroStage.settled) {
      setState(() {
        _introStage = _AtlasIntroStage.settled;
      });
    }
  }

  /// C4-G.4 Section 8: Real `MEET ATHENA -> CuratorChatScreen` transition.
  /// - Blocks duplicate taps.
  /// - Fires `HapticFeedback.mediumImpact()`.
  /// - Pushes the existing production [CuratorChatScreen] FIRST; only persists
  ///   `hasSeenAthenaBriefing = true` after route launch succeeds so a navigation
  ///   failure never leaves the user locked out of Athena or on a blank screen.
  Future<void> _handleMeetAthenaPressed() async {
    if (!mounted || _isMeetAthenaInFlight) {
      return;
    }
    setState(() {
      _isMeetAthenaInFlight = true;
      _athenaHudErrorMessage = null;
    });

    try {
      HapticFeedback.mediumImpact();
    } catch (_) {}

    final vault = Provider.of<VaultService>(context, listen: false);
    AuthSessionManager? auth;
    try {
      auth = Provider.of<AuthSessionManager>(context, listen: false);
    } catch (_) {
      auth = null;
    }
    final String? expectedPatientId = auth?.confirmedAttributionPatientId;
    final int capturedEpoch = vault.sessionEpoch;

    try {
      if (vault.hasLocalUnreadAthenaMessage &&
          !vault.hasUnreadRoutineQuestion &&
          !vault.hasUnreadCuratorMessage) {
        vault.setUnreadAthenaMessage(false);
      }

      final Future<void> navigationFuture;
      if (widget.debugMeetAthenaNavigatorOverride != null) {
        navigationFuture = widget.debugMeetAthenaNavigatorOverride!(context);
      } else {
        navigationFuture = Navigator.of(context).push<void>(
          MaterialPageRoute<void>(
            builder: (context) => const CuratorChatScreen(),
          ),
        );
      }

      // Navigation launch succeeded: durably persist per-patient briefing flag
      // and settle the HUD beneath the pushed CuratorChatScreen.
      await vault.markAthenaBriefingSeen(
        expectedPatientId: expectedPatientId,
        expectedSessionEpoch: capturedEpoch,
      );
      if (mounted) {
        setState(() {
          _introStage = _AtlasIntroStage.settled;
          _isMeetAthenaInFlight = false;
          _athenaHudErrorMessage = null;
        });
      }

      // When user returns from CuratorChatScreen, refresh reports & lab ledger
      // cleanly without re-showing AthenaWelcomeHud.
      await navigationFuture;
      if (mounted) {
        _fetchPrimaryConsiliumReports(force: true);
        _fetchLabLedgerState(force: true);
        _refreshWellnessJournalFromServer();
        try {
          unawaited(
            Provider.of<WearSensorSyncService>(context, listen: false)
                .syncMonitoringDirectiveFromBackend(),
          );
        } catch (_) {}
      }
    } catch (_) {
      // Safe failure recovery: do NOT mark hasSeenAthenaBriefing on launch error;
      // keep HUD visible so user can retry without duplicate routes.
      if (mounted) {
        setState(() {
          _isMeetAthenaInFlight = false;
          _athenaHudErrorMessage =
              'Unable to open Athena right now. Please tap MEET ATHENA to try again.';
        });
      }
    }
  }

  Map<OrganSystemId, OrganSystemDashboardData> _resolveDashboardSystemData(
    VaultService vault,
  ) {
    final baseData = resolveDashboardSystemDataFromReports(
      cachedSystemReports: vault.cachedSystemReports,
      activeCycleId: vault.consiliumCycleId,
    );

    if (kDebugMode) {
      final Map<OrganSystemId, SystemStatus>? debugOverride =
          widget.debugSystemStatusesOverride ??
              (_kUseDebugMockDashboardStatuses
                  ? kDebugMockDashboardStatuses
                  : null);
      if (debugOverride != null) {
        return <OrganSystemId, OrganSystemDashboardData>{
          for (final entry in baseData.entries)
            entry.key: OrganSystemDashboardData(
              systemId: entry.key,
              status: debugOverride[entry.key] ?? entry.value.status,
              conclusion: entry.value.conclusion,
              cycleId: entry.value.cycleId,
              reportVersion: entry.value.reportVersion,
              reportDate: entry.value.reportDate,
            ),
        };
      }
    }

    return baseData;
  }

  void _handleCuratorChatTap(VaultService vault) {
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
        _refreshWellnessJournalFromServer();
        try {
          unawaited(
            Provider.of<WearSensorSyncService>(context, listen: false)
                .syncMonitoringDirectiveFromBackend(),
          );
        } catch (_) {}
      }
    });
  }

  @override
  Widget build(BuildContext context) {
    final vault = Provider.of<VaultService>(context);
    final systemData = _resolveDashboardSystemData(vault);
    final systemStatuses = <OrganSystemId, SystemStatus>{
      for (final entry in systemData.entries) entry.key: entry.value.status,
    };

    final bool lockDashboardInput =
        _introStage == _AtlasIntroStage.revealing ||
            _introStage == _AtlasIntroStage.preAthenaPause ||
            _introStage == _AtlasIntroStage.athenaHud ||
            _isClinicalReportsHudOpen ||
            _isUploadsLabsHudOpen ||
            _isWellnessHudOpen ||
            _isNeoConfirmationHudOpen ||
            _isNeoFlightAirborne;

    final String? effectiveSummaryCycleId =
        _resolveEffectiveSummaryCycleId(vault);
    final ClientModelReportResponse? summaryBaselineReport =
        _isSwitchingSummaryCycle
            ? null
            : vault.getOverallReportForCycle(effectiveSummaryCycleId);
    final bool summaryBaselineIsNeo =
        !_isSwitchingSummaryCycle &&
            vault.isCycleBaselineNeo(effectiveSummaryCycleId);
    final List<ClinicalWeeklyReportEntry> summaryWeeklyEntries =
        _isSwitchingSummaryCycle
            ? const <ClinicalWeeklyReportEntry>[]
            : vault
                .getWeeklyOverallReportsForCycle(effectiveSummaryCycleId)
                .map(
                  (ClientModelReportResponse rep) => ClinicalWeeklyReportEntry(
                    report: rep,
                    sprintNumber: VaultService.resolveWeeklySprintNumber(rep),
                    sprintId: (rep.sprintId ?? '').trim().isNotEmpty
                        ? rep.sprintId!.trim()
                        : 'w${VaultService.resolveWeeklySprintNumber(rep)}',
                    displayDate: rep.content.reportDate,
                  ),
                )
                .toList(growable: false);
    final String? activePatientId =
        _authSessionManager?.confirmedAttributionPatientId;
    final List<ClientReferralDocumentItem> scopedDocuments =
        (activePatientId != null &&
                _clinicalDocumentsPatientId == activePatientId)
            ? _clinicalDocuments
            : const <ClientReferralDocumentItem>[];
    final NeoOfferResolution neoOffer = _neoUiStateStore.resolveOffer(
      activePatientId: activePatientId,
      cascadeStatus: _latestCascadeStatus,
      scopedDocuments: scopedDocuments,
      completedNeoSourceCycleId: _completedNeoSourceCycleId,
    );
    final WellnessJournalResponse? scopedWellnessJournal =
        (activePatientId != null &&
                _wellnessJournalPatientId == activePatientId)
            ? _wellnessJournal
            : null;
    final WellnessSyncStatusResponse? scopedWellnessSyncStatus =
        (activePatientId != null &&
                _wellnessJournalPatientId == activePatientId)
            ? _wellnessSyncStatus
            : null;
    final int wellnessUnreadCount = _wellnessReadStore.countUnreadDays(
      patientId: activePatientId,
      journal: scopedWellnessJournal,
    );
    WatchConnectionState watchConnectionState =
        const WatchConnectionState.disconnected();
    try {
      watchConnectionState =
          Provider.of<HealthDataProvider>(context).watchConnectionState;
    } catch (_) {}

    return Scaffold(
      backgroundColor: HealthDashboardPalette.bgPrimary,
      body: Stack(
        fit: StackFit.expand,
        children: <Widget>[
          AnimatedBuilder(
            animation: _revealController,
            builder: (BuildContext context, _) {
              final double? revealMs =
                  _introStage == _AtlasIntroStage.revealing
                      ? _revealController.value * _kDashboardRevealTotalMs
                      : null;
              return HealthDashboardView(
                systemStatuses: systemStatuses,
                systemData: systemData,
                hasUnreadAthenaMessage: vault.hasUnreadAthenaMessage,
                wellnessUnreadCount: wellnessUnreadCount,
                watchConnectionState: watchConnectionState,
                onSmartWatchTap: _openWellnessJournalHud,
                onTimeTap:
                    _isDebugToolsEnabled ? () => _openTimeControls(context) : null,
                onUploadsTap: _openUploadsLabsHud,
                onCuratorChatTap: () => _handleCuratorChatTap(vault),
                onSummaryTap: _openClinicalReportsHud,
                showNeoFloatingCapsule: neoOffer.showDashboardCapsule,
                hideNeoFloatingCapsuleForFlight: _isNeoFlightAirborne,
                neoFloatingCapsuleKey: _neoFloatingCapsuleKey,
                onNeoFloatingCapsuleTap: neoOffer.eventKey != null
                    ? () => _openNeoConfirmationHud(
                          showMoveToSummary: true,
                          eventKey: neoOffer.eventKey!,
                        )
                    : null,
                showSummaryNeoDockedDot: neoOffer.showSummaryDockedDot,
                summaryIconAnchorKey: _summaryIconAnchorKey,
                summaryLandingPulse: _summaryLandingPulseController,
                revealElapsedMs: revealMs,
                lockInteractions: lockDashboardInput,
              );
            },
          ),
          if (_introStage == _AtlasIntroStage.athenaHud)
            Positioned.fill(
              child: AthenaWelcomeHud(
                key: const Key('atlas_athena_welcome_hud'),
                onMeetAthena: _handleMeetAthenaPressed,
                isSubmitting: _isMeetAthenaInFlight,
                errorMessage: _athenaHudErrorMessage,
              ),
            ),
          if (_isClinicalReportsHudOpen)
            Positioned.fill(
              child: ClinicalReportsHud(
                key: const Key('atlas_clinical_reports_hud'),
                baselineReport: summaryBaselineReport,
                isBaselineNeo: summaryBaselineIsNeo,
                isLoadingReports:
                    _isSwitchingSummaryCycle ||
                        (_isLoadingConsilium && summaryBaselineReport == null),
                weeklyReports: summaryWeeklyEntries,
                documents: scopedDocuments,
                isLoadingDocuments: _isLoadingClinicalDocuments,
                documentsErrorMessage: _clinicalDocumentsError,
                reportsErrorMessage: _consiliumErrorMessage,
                viewedDocumentIds: vault.viewedReferralDocumentIds,
                showNeoNextStep: neoOffer.showSummaryNextStep,
                suppressHardwareBack: _isNeoConfirmationHudOpen,
                onStartNewCycleTap: neoOffer.eventKey != null
                    ? () => _openNeoConfirmationHud(
                          showMoveToSummary: false,
                          eventKey: neoOffer.eventKey!,
                        )
                    : null,
                onCloseComplete: () {
                  if (!mounted) return;
                  setState(() {
                    _isClinicalReportsHudOpen = false;
                  });
                },
                onOpenDocument: _openClinicalDocumentViewer,
                onDownloadDocumentPdf: _downloadClinicalDocumentPdf,
                onRetryDocuments: _fetchClinicalDocuments,
              ),
            ),
          if (_isUploadsLabsHudOpen)
            Positioned.fill(
              child: UploadsLabsHud(
                key: const Key('atlas_uploads_labs_hud'),
                ledgerState: vault.cachedLabLedgerState,
                schedulingStatus: (activePatientId != null &&
                        _labSchedulingStatusPatientId == activePatientId)
                    ? _labSchedulingStatus
                    : null,
                isLoadingLedger: _isLoadingLabLedger,
                isUploadingFiles: _isUploadingLabFiles,
                uploadingFilesCount: _uploadingLabFilesCount,
                syncErrorMessage: _labUploadSyncError ?? _labLedgerErrorMessage,
                onCloseComplete: () {
                  if (!mounted) return;
                  setState(() {
                    _isUploadsLabsHudOpen = false;
                  });
                },
                onUploadRequested: _handleLabUploadRequested,
                onSubmitMutation: _handleLabManualMutation,
                onRefreshRequested: _refreshUploadsLabsFromServer,
              ),
            ),
          if (_isWellnessHudOpen)
            Positioned.fill(
              child: SmartWatchWellnessHud(
                key: (_wellnessHudInitialWeek == null && _wellnessHudInitialDay == null)
                    ? const Key('atlas_smart_watch_wellness_hud')
                    : ValueKey<String>(
                        'atlas_smart_watch_wellness_hud_${_wellnessHudInitialWeek}_${_wellnessHudInitialDay}',
                      ),
                patientId: activePatientId,
                journal: scopedWellnessJournal,
                syncStatus: scopedWellnessSyncStatus,
                isLoadingJournal: _isLoadingWellnessJournal,
                journalErrorMessage: _wellnessJournalError,
                readStateStore: _wellnessReadStore,
                initialCalendarWeek: _wellnessHudInitialWeek,
                initialCalendarDay: _wellnessHudInitialDay,
                onCloseComplete: () {
                  if (!mounted) return;
                  setState(() {
                    _isWellnessHudOpen = false;
                    _wellnessHudInitialWeek = null;
                    _wellnessHudInitialDay = null;
                  });
                },
                onRefreshJournal: _refreshWellnessJournalFromServer,
                onFetchDailyReport: _handleFetchWellnessDailyReport,
                onMarkReportRead: _handleMarkWellnessReportRead,
              ),
            ),
          if (_isNeoConfirmationHudOpen)
            Positioned.fill(
              child: NeoCycleConfirmationHud(
                key: const Key('atlas_neo_confirmation_hud'),
                showMoveToSummary: _neoConfirmationShowMoveToSummary,
                onStartNewCycle: _handleStartNewClinicalCycle,
                onCloseComplete: () {
                  if (!mounted) return;
                  setState(() {
                    _isNeoConfirmationHudOpen = false;
                    _neoConfirmationShowMoveToSummary = false;
                  });
                },
                onMoveToSummaryCollapsed: _handleNeoMoveToSummaryCollapsed,
              ),
            ),
        ],
      ),
    );
  }

  /// Opens the single reusable `Start New Cycle?` confirmation HUD from either
  /// the Dashboard floating capsule (`showMoveToSummary: true`) or the Summary
  /// `NEXT STEP` card (`showMoveToSummary: false`).
  void _openNeoConfirmationHud({
    required bool showMoveToSummary,
    required NeoOfferEventKey eventKey,
  }) {
    if (!mounted || _isNeoConfirmationHudOpen || _isNeoFlightAirborne) return;
    setState(() {
      _isNeoConfirmationHudOpen = true;
      _neoConfirmationShowMoveToSummary = showMoveToSummary;
      _pendingNeoOfferEventKey = eventKey;
    });
  }

  /// Phase 2 & 3 of `Move to Summary` (§6): called strictly after the 180ms modal
  /// collapse completes. Captures live screen coordinates via GlobalKeys, launches
  /// the quadratic Bézier overlay flight into the Summary icon, or degrades quietly
  /// if animations are disabled / render boxes are unavailable.
  void _handleNeoMoveToSummaryCollapsed() {
    if (!mounted) return;
    final NeoOfferEventKey? eventKey = _pendingNeoOfferEventKey;
    setState(() {
      _isNeoConfirmationHudOpen = false;
      _neoConfirmationShowMoveToSummary = false;
    });
    if (eventKey == null) return;
    _launchMoveToSummaryFlight(eventKey);
  }

  Rect? _resolveScreenRect(GlobalKey key) {
    final BuildContext? ctx = key.currentContext;
    if (ctx == null) return null;
    final RenderObject? ro = ctx.findRenderObject();
    if (ro is! RenderBox || !ro.hasSize || !ro.attached) return null;
    final Offset topLeft = ro.localToGlobal(Offset.zero);
    if (!topLeft.dx.isFinite || !topLeft.dy.isFinite || ro.size.isEmpty) {
      return null;
    }
    return topLeft & ro.size;
  }

  void _launchMoveToSummaryFlight(NeoOfferEventKey eventKey) {
    if (!mounted || _isNeoFlightAirborne) return;
    final int flightEpoch = ++_neoFlightEpoch;
    final String? capturedPatientId = _trackedPatientId;
    final bool reduceMotion =
        MediaQuery.maybeOf(context)?.disableAnimations ?? false;

    final OverlayState? overlay = Overlay.maybeOf(context, rootOverlay: true);
    final Rect? sourceRect = _resolveScreenRect(_neoFloatingCapsuleKey);
    final Rect? targetRect = _resolveScreenRect(_summaryIconAnchorKey);

    if (reduceMotion ||
        overlay == null ||
        sourceRect == null ||
        targetRect == null) {
      unawaited(
        _completeNeoDocking(
          eventKey: eventKey,
          flightEpoch: flightEpoch,
          capturedPatientId: capturedPatientId,
          withPulse: !reduceMotion,
        ),
      );
      return;
    }

    final OverlayEntry entry = OverlayEntry(
      builder: (BuildContext overlayContext) {
        return NeoMoveToSummaryFlightWidget(
          sourceRect: sourceRect,
          targetCenter: targetRect.center,
          onFlightComplete: () {
            unawaited(
              _completeNeoDocking(
                eventKey: eventKey,
                flightEpoch: flightEpoch,
                capturedPatientId: capturedPatientId,
                withPulse: true,
              ),
            );
          },
        );
      },
    );

    // Insert overlay clone FIRST, then hide original Dashboard capsule (zero flicker)
    _neoFlightOverlayEntry = entry;
    overlay.insert(entry);
    if (mounted) {
      setState(() {
        _isNeoFlightAirborne = true;
      });
    }
  }

  Future<void> _completeNeoDocking({
    required NeoOfferEventKey eventKey,
    required int flightEpoch,
    required String? capturedPatientId,
    required bool withPulse,
  }) async {
    try {
      _neoFlightOverlayEntry?.remove();
    } catch (_) {}
    _neoFlightOverlayEntry = null;

    if (!mounted ||
        _neoFlightEpoch != flightEpoch ||
        _trackedPatientId != capturedPatientId) {
      if (mounted) {
        setState(() {
          _isNeoFlightAirborne = false;
        });
      }
      return;
    }

    if (withPulse) {
      try {
        HapticFeedback.lightImpact();
      } catch (_) {}
      _summaryLandingPulseController.forward(from: 0.0);
    }

    await _neoUiStateStore.markDocked(eventKey);
    if (!mounted || _neoFlightEpoch != flightEpoch) return;
    setState(() {
      _isNeoFlightAirborne = false;
    });
  }

  /// Executes the protected server-backed NEO reassessment flow via the shared
  /// [NeoCycleStartCoordinator] wrapped in [AegisShutters.transition] so HUD
  /// modals close and hydrated STEP 01 / 16 mounts cleanly behind closed shutters.
  Future<String?> _handleStartNewClinicalCycle() async {
    // Invalidate any in-flight previous-cycle status/reports/documents fetches so they
    // cannot complete mid-transition and overwrite the new NEO cycle in VaultService.
    ++_consiliumFetchEpoch;
    ++_clinicalDocumentsFetchEpoch;
    final NeoCycleStartResult result = await _neoStartCoordinator.startNewCycle(
      context: context,
      onNavigateToRootGate: _navigateAfterNeoStart,
      runCommitTransition: (Future<NeoCycleStartResult> Function() commit) async {
        NeoCycleStartResult? commitResult;
        await AegisShutters.transition<void>(
          context,
          onClosed: () async {
            commitResult = await commit();
            if (!mounted) return;
            if (commitResult != null && commitResult!.success) {
              final String? sourceCycle = commitResult!.previousCycleId ??
                  _latestCascadeStatus?.activeCycleId;
              setState(() {
                _isNeoConfirmationHudOpen = false;
                _neoConfirmationShowMoveToSummary = false;
                _isClinicalReportsHudOpen = false;
                _completedNeoSourceCycleId = sourceCycle;
              });
            } else if (commitResult != null && commitResult!.abortedByFence) {
              setState(() {
                _isNeoConfirmationHudOpen = false;
                _neoConfirmationShowMoveToSummary = false;
              });
            }
          },
        );
        return commitResult ?? const NeoCycleStartResult.abortedByFence();
      },
    );
    if (!mounted) return null;
    if (result.success) {
      return null;
    }
    if (result.abortedByFence) {
      setState(() {
        _isNeoConfirmationHudOpen = false;
        _neoConfirmationShowMoveToSummary = false;
      });
      return null;
    }
    return result.errorMessage ??
        'Unable to start a new clinical cycle right now. Your data has been preserved.';
  }

  void _navigateAfterNeoStart(BuildContext ctx, VaultService vault) {
    final navigator = Navigator.of(ctx);
    final ModalRoute<dynamic>? rootGateRoute =
        RootGateScreen.findMountedRouteIn(navigator);
    if (rootGateRoute != null) {
      navigator.popUntil((route) => identical(route, rootGateRoute));
    } else {
      final int savedPage =
          (vault.getSystemContext('global')['anamnesis_last_page'] as num?)
                  ?.toInt() ??
              1;
      navigator.pushReplacement(
        PageRouteBuilder<void>(
          transitionDuration: Duration.zero,
          reverseTransitionDuration: Duration.zero,
          pageBuilder: (context, _, _) => AnamnesisScreen(
            initialPage: savedPage.clamp(1, 16),
            managedByRootGate: false,
          ),
        ),
      );
    }
  }

  /// Opens the Smart Watch / Wellness Journal HUD (read-only 3-level Obsidian Glass
  /// overlay) without zooming the anatomical camera and synchronizes the active cycle's
  /// server-authoritative Wellness Journal + sync status.
  void _openWellnessJournalHud() {
    if (!mounted || _isWellnessHudOpen) return;
    setState(() {
      _isWellnessHudOpen = true;
      _wellnessHudInitialWeek = null;
      _wellnessHudInitialDay = null;
      _wellnessJournalError = null;
    });
    _refreshWellnessJournalFromServer();
  }

  /// Synchronizes the server-authoritative Wellness Journal & sync status for the
  /// authenticated patient's active cycle. Strictly read-only and fenced by patientId,
  /// sessionEpoch, and fetchEpoch.
  Future<void> _refreshWellnessJournalFromServer() async {
    if (!mounted) return;
    final authManager = context.read<AuthSessionManager>();
    if (!authManager.isAuthenticated) {
      if (mounted) {
        setState(() {
          _isLoadingWellnessJournal = false;
          _wellnessJournalError = null;
        });
      }
      return;
    }

    final String? patientId = authManager.confirmedAttributionPatientId;
    if (patientId == null) {
      if (mounted) {
        setState(() {
          _isLoadingWellnessJournal = false;
          _wellnessJournalError = null;
        });
      }
      return;
    }

    final apiClient = context.read<AegisApiClient>();
    final vaultService = context.read<VaultService>();
    final int fetchEpoch = ++_wellnessFetchEpoch;
    final int initialVaultEpoch = vaultService.sessionEpoch;

    setState(() {
      _isLoadingWellnessJournal = true;
      _wellnessJournalError = null;
    });

    try {
      final Future<WellnessJournalResponse> journalFuture =
          apiClient.getWellnessJournal();
      final Future<WellnessSyncStatusResponse?> syncFuture = apiClient
          .getWellnessSyncStatus()
          .then<WellnessSyncStatusResponse?>((v) => v)
          .catchError((_) => null);

      final WellnessJournalResponse journal = await journalFuture;
      final WellnessSyncStatusResponse? syncStatus = await syncFuture;

      if (!mounted ||
          _wellnessFetchEpoch != fetchEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        return;
      }

      final bool samePatient = _wellnessJournalPatientId == patientId;
      setState(() {
        _wellnessJournal = journal;
        _wellnessJournalPatientId = patientId;
        _wellnessSyncStatus =
            syncStatus ?? (samePatient ? _wellnessSyncStatus : null);
        _isLoadingWellnessJournal = false;
        _wellnessJournalError = null;
      });
    } on AegisNetworkException catch (e) {
      if (mounted &&
          _wellnessFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingWellnessJournal = false;
          _wellnessJournalError = 'Network error loading Wellness Journal: ${e.message}';
        });
      }
    } on AegisTimeoutException {
      if (mounted &&
          _wellnessFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingWellnessJournal = false;
          _wellnessJournalError = 'Wellness Journal sync timed out. Please try again.';
        });
      }
    } on AegisApiException catch (e) {
      if (mounted &&
          _wellnessFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        if (e.statusCode == 404) {
          setState(() {
            _wellnessJournal = null;
            _wellnessJournalPatientId = patientId;
            _wellnessSyncStatus = null;
            _isLoadingWellnessJournal = false;
            _wellnessJournalError = null;
          });
        } else {
          setState(() {
            _isLoadingWellnessJournal = false;
            _wellnessJournalError = e.message;
          });
        }
      }
    } catch (e) {
      if (mounted &&
          _wellnessFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingWellnessJournal = false;
          _wellnessJournalError = 'Unable to sync Wellness Journal right now.';
        });
      }
    }
  }

  /// Fetches a specific day's CLIENT_FACING User Wellness Report from Backend.
  Future<WellnessDailyReportDetailResponse> _handleFetchWellnessDailyReport(
    int calendarWeek,
    int calendarDay,
  ) async {
    final authManager = context.read<AuthSessionManager>();
    final String? patientId = authManager.confirmedAttributionPatientId;
    if (!authManager.isAuthenticated || patientId == null) {
      throw Exception('Authentication required to read Wellness reports.');
    }
    final apiClient = context.read<AegisApiClient>();
    return apiClient.getWellnessDailyReport(
      calendarWeek: calendarWeek,
      calendarDay: calendarDay,
    );
  }

  /// Persists local v1 read status for a CLIENT_FACING report strictly after
  /// successful fetch & Level 3 render.
  Future<void> _handleMarkWellnessReportRead({
    required String cycleId,
    required int calendarWeek,
    required int calendarDay,
    required String reportId,
    String? updatedAtUtc,
  }) async {
    final String? patientId =
        _authSessionManager?.confirmedAttributionPatientId;
    if (patientId == null || patientId.trim().isEmpty) return;
    await _wellnessReadStore.markReportRead(
      patientId: patientId,
      cycleId: cycleId,
      calendarWeek: calendarWeek,
      calendarDay: calendarDay,
      reportId: reportId,
      updatedAtUtc: updatedAtUtc,
    );
    try {
      final notifCoord = Provider.of<UserNotificationCoordinator>(context, listen: false);
      await notifCoord.onWellnessReportMarkedRead(
        patientId: patientId,
        cycleId: cycleId,
        reportId: reportId,
        calendarWeek: calendarWeek,
        calendarDay: calendarDay,
      );
    } catch (_) {}
  }

  /// Opens the Uploads & Labs HUD without zooming the anatomical camera and
  /// synchronizes the server-authoritative LabLedger + scheduling status.
  void _openUploadsLabsHud() {
    if (!mounted || _isUploadsLabsHudOpen) return;
    setState(() {
      _isUploadsLabsHudOpen = true;
      _labUploadSyncError = null;
    });
    _refreshUploadsLabsFromServer();
  }

  Future<void> _refreshUploadsLabsFromServer() async {
    await Future.wait<void>(<Future<void>>[
      _fetchLabLedgerState(force: true),
      _fetchLabSchedulingStatus(),
    ]);
  }

  Future<void> _fetchLabSchedulingStatus() async {
    if (!mounted) return;
    final authManager = context.read<AuthSessionManager>();
    if (!authManager.isAuthenticated) return;
    final String? patientId = authManager.confirmedAttributionPatientId;
    if (patientId == null) return;

    final apiClient = context.read<AegisApiClient>();
    final vaultService = context.read<VaultService>();
    final int fetchEpoch = ++_labSchedulingFetchEpoch;
    final int initialVaultEpoch = vaultService.sessionEpoch;

    try {
      final status = await apiClient.getLabSchedulingStatus();
      if (!mounted ||
          _labSchedulingFetchEpoch != fetchEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        return;
      }
      setState(() {
        _labSchedulingStatus = status;
        _labSchedulingStatusPatientId = patientId;
      });
    } catch (_) {
      // Non-fatal: scheduling status enhances sync indicator without blocking ledger browsing.
    }
  }

  Future<void> _handleLabManualMutation(
    List<Map<String, dynamic>> mutations,
  ) async {
    final authManager = context.read<AuthSessionManager>();
    final String? patientId = authManager.confirmedAttributionPatientId;
    if (!authManager.isAuthenticated || patientId == null) {
      throw Exception('Authentication required to update laboratory markers.');
    }

    final apiClient = context.read<AegisApiClient>();
    await apiClient.submitManualLabEdit(mutations: mutations);
    if (!mounted) return;
    await _refreshUploadsLabsFromServer();
  }

  static String _inferLabUploadMimeType(String filename) {
    final lower = filename.toLowerCase();
    if (lower.endsWith('.pdf')) return 'application/pdf';
    if (lower.endsWith('.png')) return 'image/png';
    if (lower.endsWith('.webp')) return 'image/webp';
    if (lower.endsWith('.heic') || lower.endsWith('.heif')) {
      return 'image/heic';
    }
    return 'image/jpeg';
  }

  Future<void> _handleLabUploadRequested() async {
    if (!mounted || _isUploadingLabFiles) return;

    final String? sourceChoice = await showModalBottomSheet<String>(
      context: context,
      backgroundColor: UploadsLabsHudPalette.cardSurface,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(18.0)),
        side: BorderSide(color: UploadsLabsHudPalette.borderSubtle),
      ),
      builder: (BuildContext sheetContext) {
        return SafeArea(
          child: Padding(
            padding: const EdgeInsets.fromLTRB(18.0, 14.0, 18.0, 18.0),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: <Widget>[
                const Text(
                  'UPLOAD LAB RESULTS',
                  style: TextStyle(
                    fontFamily: 'monospace',
                    fontSize: 11.0,
                    letterSpacing: 1.4,
                    color: UploadsLabsHudPalette.cyanTag,
                  ),
                ),
                const SizedBox(height: 12.0),
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  leading: const Icon(
                    Icons.photo_library_outlined,
                    color: UploadsLabsHudPalette.cyanAccent,
                  ),
                  title: const Text(
                    'Photo Library',
                    style: TextStyle(
                      color: UploadsLabsHudPalette.textPrimary,
                      fontSize: 15.0,
                    ),
                  ),
                  subtitle: const Text(
                    'Select one or more lab report photos',
                    style: TextStyle(
                      color: UploadsLabsHudPalette.textMuted,
                      fontSize: 12.0,
                    ),
                  ),
                  onTap: () => Navigator.of(sheetContext).pop('gallery'),
                ),
                const Divider(
                  height: 1.0,
                  color: UploadsLabsHudPalette.borderSubtle,
                ),
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  leading: const Icon(
                    Icons.camera_alt_outlined,
                    color: UploadsLabsHudPalette.cyanAccent,
                  ),
                  title: const Text(
                    'Take Photo',
                    style: TextStyle(
                      color: UploadsLabsHudPalette.textPrimary,
                      fontSize: 15.0,
                    ),
                  ),
                  subtitle: const Text(
                    'Capture a printed lab sheet',
                    style: TextStyle(
                      color: UploadsLabsHudPalette.textMuted,
                      fontSize: 12.0,
                    ),
                  ),
                  onTap: () => Navigator.of(sheetContext).pop('camera'),
                ),
                const Divider(
                  height: 1.0,
                  color: UploadsLabsHudPalette.borderSubtle,
                ),
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  leading: const Icon(
                    Icons.description_outlined,
                    color: UploadsLabsHudPalette.cyanAccent,
                  ),
                  title: const Text(
                    'Files (PDF or Images)',
                    style: TextStyle(
                      color: UploadsLabsHudPalette.textPrimary,
                      fontSize: 15.0,
                    ),
                  ),
                  subtitle: const Text(
                    'Choose PDF reports or image files',
                    style: TextStyle(
                      color: UploadsLabsHudPalette.textMuted,
                      fontSize: 12.0,
                    ),
                  ),
                  onTap: () => Navigator.of(sheetContext).pop('files'),
                ),
              ],
            ),
          ),
        );
      },
    );

    if (!mounted || sourceChoice == null) return;

    final List<LabUploadFileItem> selectedFiles = <LabUploadFileItem>[];
    try {
      if (sourceChoice == 'gallery') {
        final picker = ImagePicker();
        final images = await picker.pickMultiImage();
        for (final img in images) {
          final bytes = await img.readAsBytes();
          if (bytes.isNotEmpty) {
            selectedFiles.add(
              LabUploadFileItem(
                filename: img.name,
                bytes: bytes,
                mimeType: _inferLabUploadMimeType(img.name),
              ),
            );
          }
        }
      } else if (sourceChoice == 'camera') {
        final picker = ImagePicker();
        final img = await picker.pickImage(source: ImageSource.camera);
        if (img != null) {
          final bytes = await img.readAsBytes();
          if (bytes.isNotEmpty) {
            selectedFiles.add(
              LabUploadFileItem(
                filename: img.name,
                bytes: bytes,
                mimeType: _inferLabUploadMimeType(img.name),
              ),
            );
          }
        }
      } else if (sourceChoice == 'files') {
        final result = await FilePicker.platform.pickFiles(
          allowMultiple: true,
          withData: true,
          type: FileType.custom,
          allowedExtensions: const <String>[
            'pdf',
            'jpg',
            'jpeg',
            'png',
            'webp',
            'heic',
          ],
        );
        if (result != null) {
          for (final f in result.files) {
            Uint8List? bytes = f.bytes;
            if ((bytes == null || bytes.isEmpty) &&
                f.path != null &&
                f.path!.isNotEmpty) {
              bytes = await File(f.path!).readAsBytes();
            }
            if (bytes != null && bytes.isNotEmpty) {
              selectedFiles.add(
                LabUploadFileItem(
                  filename: f.name,
                  bytes: bytes,
                  mimeType: _inferLabUploadMimeType(f.name),
                ),
              );
            }
          }
        }
      }
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _labUploadSyncError = 'Could not read selected file.';
      });
      return;
    }

    if (!mounted || selectedFiles.isEmpty) return;

    // Non-blocking upload: starts server OCR intake while allowing user to browse/edit/close HUD.
    unawaited(_uploadLabFilesNonBlocking(selectedFiles));
  }

  Future<void> _uploadLabFilesNonBlocking(
    List<LabUploadFileItem> files,
  ) async {
    if (!mounted) return;
    final authManager = context.read<AuthSessionManager>();
    final String? patientId = authManager.confirmedAttributionPatientId;
    if (!authManager.isAuthenticated || patientId == null) return;

    final apiClient = context.read<AegisApiClient>();
    final vaultService = context.read<VaultService>();
    final int capturedEpoch = vaultService.sessionEpoch;

    setState(() {
      _isUploadingLabFiles = true;
      _uploadingLabFilesCount = files.length;
      _labUploadSyncError = null;
    });

    try {
      final intakeResp = await apiClient.uploadLabDocuments(files: files);
      if (!mounted ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != capturedEpoch) {
        return;
      }
      // Refresh authoritative server ledger immediately after OCR intake finishes
      try {
        await _refreshUploadsLabsFromServer();
      } catch (_) {
        // Safe fallback if GET fails transiently right after POST
        vaultService.updateLabLedgerFromIntakeResponse(intakeResp);
      }
      if (!mounted) return;
      setState(() {
        _isUploadingLabFiles = false;
        _uploadingLabFilesCount = 0;
        _labUploadSyncError = null;
      });
    } on AegisApiException catch (e) {
      if (!mounted ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != capturedEpoch) {
        return;
      }
      setState(() {
        _isUploadingLabFiles = false;
        _uploadingLabFilesCount = 0;
        _labUploadSyncError = e.message;
      });
      await _refreshUploadsLabsFromServer();
    } catch (_) {
      if (!mounted ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != capturedEpoch) {
        return;
      }
      setState(() {
        _isUploadingLabFiles = false;
        _uploadingLabFilesCount = 0;
        _labUploadSyncError = 'Upload interrupted. Checking server status...';
      });
      await _refreshUploadsLabsFromServer();
    }
  }

  /// Resolves the authoritative published medical cycle for the read-only Summary HUD.
  /// - While a NEO cycle is still `pending_reassessment` or `prepared` (NOT yet activated),
  ///   resolves strictly to the previous active cycle so unactivated NEO results never leak.
  /// - After `/activate-neo` completes, resolves strictly to the newly activated NEO cycle.
  String? _resolveEffectiveSummaryCycleId(VaultService vault) {
    final status = _latestCascadeStatus;
    if (status != null) {
      final bool isUnactivatedNeo = status.isNeoReassessment &&
          !status.isPrimaryConsiliumCompleted &&
          (status.activeCycleStatus == 'pending_reassessment' ||
              status.reassessmentStatus == 'pending_reassessment' ||
              status.reassessmentStatus == 'prepared');
      if (isUnactivatedNeo) {
        final prevFromStatus = status.previousCycleId?.trim();
        if (prevFromStatus != null && prevFromStatus.isNotEmpty) {
          return prevFromStatus;
        }
        final prevFromVault = vault.neoPreviousCycleId?.trim();
        if (prevFromVault != null && prevFromVault.isNotEmpty) {
          return prevFromVault;
        }
        final published = _publishedSummaryCycleId?.trim();
        if (published != null &&
            published.isNotEmpty &&
            published != status.activeCycleId?.trim()) {
          return published;
        }
        return null;
      }
      final activeId = status.activeCycleId?.trim();
      if (status.hasActiveCycle && activeId != null && activeId.isNotEmpty) {
        return activeId;
      }
    }

    if (vault.isNeoReassessment && !vault.isConsiliumCompleted) {
      final prev = vault.neoPreviousCycleId?.trim();
      if (prev != null && prev.isNotEmpty) return prev;
    }

    final published = _publishedSummaryCycleId?.trim();
    if (published != null && published.isNotEmpty) return published;
    return vault.consiliumCycleId;
  }

  /// Opens the read-only Clinical Reports HUD (`Summary`) without zooming the anatomical
  /// camera and triggers passive read-only GET synchronization (zero AI calls).
  void _openClinicalReportsHud() {
    if (!mounted || _isClinicalReportsHudOpen) return;
    setState(() {
      _isClinicalReportsHudOpen = true;
    });
    _fetchPrimaryConsiliumReports(force: true);
    _fetchClinicalDocuments();
  }

  /// Fetches all Chief referral PDF documents across all cycles for the authenticated
  /// patient (`GET /api/v1/client/referral/documents`). Strictly patient- and epoch-fenced.
  Future<void> _fetchClinicalDocuments() async {
    if (!mounted) return;
    final authManager = context.read<AuthSessionManager>();
    if (!authManager.isAuthenticated) {
      setState(() {
        _isLoadingClinicalDocuments = false;
        _clinicalDocuments = const [];
        _clinicalDocumentsPatientId = null;
        _clinicalDocumentsError = null;
      });
      return;
    }

    final String? patientId = authManager.confirmedAttributionPatientId;
    if (patientId == null || patientId.isEmpty) {
      return;
    }

    final vaultService = context.read<VaultService>();
    final apiClient = context.read<AegisApiClient>();
    final int initialVaultEpoch = vaultService.sessionEpoch;
    final int fetchEpoch = ++_clinicalDocumentsFetchEpoch;

    setState(() {
      _isLoadingClinicalDocuments = true;
      _clinicalDocumentsError = null;
    });

    try {
      final res = await apiClient.getReferralDocuments();
      if (!mounted ||
          _clinicalDocumentsFetchEpoch != fetchEpoch ||
          authManager.confirmedAttributionPatientId != patientId ||
          vaultService.sessionEpoch != initialVaultEpoch) {
        return;
      }

      // Patient-isolation guard: never display another patient's document archive.
      final resPatientId = res.patientId.trim();
      if (resPatientId.isNotEmpty && resPatientId != patientId) {
        setState(() {
          _isLoadingClinicalDocuments = false;
          _clinicalDocuments = const [];
          _clinicalDocumentsPatientId = null;
          _clinicalDocumentsError = 'Session attribution mismatch while loading documents.';
        });
        return;
      }

      setState(() {
        _clinicalDocuments = List<ClientReferralDocumentItem>.unmodifiable(res.documents);
        _clinicalDocumentsPatientId = patientId;
        _isLoadingClinicalDocuments = false;
        _clinicalDocumentsError = null;
      });
    } on AegisNetworkException catch (e) {
      if (mounted &&
          _clinicalDocumentsFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingClinicalDocuments = false;
          _clinicalDocumentsError = 'Network error loading clinical documents: ${e.message}';
        });
      }
    } on AegisTimeoutException catch (_) {
      if (mounted &&
          _clinicalDocumentsFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingClinicalDocuments = false;
          _clinicalDocumentsError = 'Request timed out loading clinical documents.';
        });
      }
    } on AegisApiException catch (e) {
      if (mounted &&
          _clinicalDocumentsFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingClinicalDocuments = false;
          _clinicalDocumentsError = e.message;
        });
      }
    } catch (e) {
      if (mounted &&
          _clinicalDocumentsFetchEpoch == fetchEpoch &&
          authManager.confirmedAttributionPatientId == patientId) {
        setState(() {
          _isLoadingClinicalDocuments = false;
          _clinicalDocumentsError = 'Failed to load clinical documents: $e';
        });
      }
    }
  }

  /// Marks [doc] as viewed in the active patient's encrypted Vault and pushes
  /// the existing [DoctorDocumentViewScreen] preview.
  Future<void> _openClinicalDocumentViewer(ClientReferralDocumentItem doc) async {
    if (!mounted) return;
    final authManager = context.read<AuthSessionManager>();
    final vault = context.read<VaultService>();
    final patientId = authManager.confirmedAttributionPatientId;
    await vault.markReferralDocumentViewed(
      doc.reportId,
      expectedPatientId: patientId,
    );
    if (!mounted || authManager.confirmedAttributionPatientId != patientId) {
      return;
    }
    await Navigator.of(context).push(
      MaterialPageRoute(
        builder: (context) => DoctorDocumentViewScreen(
          reportId: doc.reportId,
          customPdfSaver: widget.customPdfSaver,
        ),
      ),
    );
  }

  /// Downloads the real Chief referral PDF via authenticated Backend export
  /// (`GET /api/v1/client/referral/documents/{report_id}/export?format=pdf`)
  /// and saves it to native storage via [ClinicalDocumentDownloader].
  Future<ClinicalDocumentSaveResult?> _downloadClinicalDocumentPdf(
    ClientReferralDocumentItem doc,
  ) async {
    final authManager = context.read<AuthSessionManager>();
    final patientId = authManager.confirmedAttributionPatientId;
    if (!authManager.isAuthenticated || patientId == null || patientId.isEmpty) {
      throw StateError('Authentication required to download clinical PDF.');
    }

    final apiClient = context.read<AegisApiClient>();
    final bytes = await apiClient.exportReferralDocumentBytes(
      doc.reportId,
      format: 'pdf',
    );
    if (!mounted || authManager.confirmedAttributionPatientId != patientId) {
      return null;
    }

    final cleanDate = doc.reportDate.replaceAll(RegExp(r'[^0-9]'), '');
    final shortId = doc.reportId.length > 8 ? doc.reportId.substring(0, 8) : doc.reportId;
    final fileName = cleanDate.isNotEmpty
        ? 'aegis_clinical_report_${cleanDate}_$shortId.pdf'
        : 'aegis_clinical_report_$shortId.pdf';

    return ClinicalDocumentDownloader.saveDocument(
      bytes: Uint8List.fromList(bytes),
      fileName: fileName,
      format: 'pdf',
      customSaver: widget.customPdfSaver,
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