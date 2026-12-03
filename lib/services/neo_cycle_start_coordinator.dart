import 'package:flutter/material.dart';
import 'package:provider/provider.dart';

import 'api/aegis_api_client.dart';
import 'api/medical_ai_api_models.dart';
import 'api/vitals_api_models.dart';
import 'auth/auth_session_manager.dart';
import 'sync/vitals_sync_queue.dart';
import 'vault_service.dart';

/// Outcome of invoking the protected server-backed NEO reassessment start flow.
@immutable
class NeoCycleStartResult {
  const NeoCycleStartResult._({
    required this.success,
    this.newCycleId,
    this.previousCycleId,
    this.errorMessage,
    this.abortedByFence = false,
  });

  const NeoCycleStartResult.success({
    required String newCycleId,
    String? previousCycleId,
  }) : this._(
          success: true,
          newCycleId: newCycleId,
          previousCycleId: previousCycleId,
        );

  const NeoCycleStartResult.failure(String message)
      : this._(
          success: false,
          errorMessage: message,
        );

  const NeoCycleStartResult.abortedByFence()
      : this._(
          success: false,
          abortedByFence: true,
        );

  final bool success;
  final String? newCycleId;
  final String? previousCycleId;
  final String? errorMessage;
  final bool abortedByFence;
}

/// Callback that navigates cleanly back to the existing `RootGateScreen` (or test fallback)
/// once the server has confirmed the new NEO reassessment cycle and local Vault/SyncQueue
/// have transitioned safely.
typedef NeoNavigateToRootGateCallback = void Function(
  BuildContext context,
  VaultService vault,
);

/// Optional visual transition wrapper (e.g. `AegisShutters.transition`) used to
/// execute the local Vault transition and route swap behind closed shutters
/// AFTER server confirmation succeeds.
typedef NeoCommitTransitionRunner = Future<NeoCycleStartResult> Function(
  Future<NeoCycleStartResult> Function() commit,
);

/// Single reusable coordinator for launching a New Clinical Cycle (NEO reassessment).
///
/// Extracted verbatim from the battle-tested `CuratorVaultSheet._showUpdateHealthInfoDialog`
/// flow so BOTH entry points (Dashboard floating capsule and Summary `NEXT STEP` card)
/// execute the EXACT same protected server sequence:
/// 1. Re-entrancy guard & capture of `(patientId, vault.sessionEpoch)`.
/// 2. Pre-Reset Telemetry Sync Barrier (`VitalsSyncQueue.flush()`).
/// 3. Pre-Reset Local Vault Disk Flush (`VaultService.flushPendingWrites()`).
/// 4. Server-authoritative `AegisApiClient.startNeoReassessment()`.
/// 5. Strict response validation (`cycleId`, `patientId`, `sessionEpoch`).
/// 6. `VaultService.prepareForNeoReassessment(...)` + best-effort server draft recovery.
/// 7. `VitalsSyncQueue.resolveActiveCycle(force: true)` scope refresh.
/// 8. Clean return to existing `RootGateScreen` (never pushing a duplicate RootGate,
///    never deleting medical history, PDFs, or prior cycle archives).
class NeoCycleStartCoordinator {
  bool _isStarting = false;

  bool get isStarting => _isStarting;

  Future<NeoCycleStartResult> startNewCycle({
    required BuildContext context,
    required NeoNavigateToRootGateCallback onNavigateToRootGate,
    NeoCommitTransitionRunner? runCommitTransition,
  }) async {
    if (_isStarting) {
      return const NeoCycleStartResult.abortedByFence();
    }
    _isStarting = true;

    try {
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

      /// Session-scoped ownership fence (independent of `AtlasScreen` mount state).
      /// Once `vault.prepareForNeoReassessment(...)` triggers `RootGateScreen` to swap
      /// `AtlasScreen` out for `AnamnesisScreen`, `context.mounted` becomes `false` by
      /// design while patient/epoch ownership remains intact for Steps 5–6.
      bool isSessionFenceIntact() {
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

      /// Pre-commit UI + session fence for Steps 1–3 before local cycle transition.
      bool isUiFenceIntact() => context.mounted && isSessionFenceIntact();

      // 1. Pre-Reset Telemetry Sync Barrier
      if (syncQueue != null &&
          (syncQueue.pendingItems.isNotEmpty ||
              syncQueue.quarantinedItems.isNotEmpty)) {
        try {
          final syncResult = await syncQueue.flush(ignoreBackoff: true);
          if (!isUiFenceIntact()) {
            return const NeoCycleStartResult.abortedByFence();
          }
          if (syncResult.status != SyncStatus.success &&
              syncResult.status != SyncStatus.idle) {
            return NeoCycleStartResult.failure(
              'Unable to synchronize pending health measurements: '
              '${syncResult.message ?? "Server unreachable"}. '
              'Local data preserved. Please retry later.',
            );
          }
        } catch (e) {
          if (!isUiFenceIntact()) {
            return const NeoCycleStartResult.abortedByFence();
          }
          return NeoCycleStartResult.failure(
            'Synchronization failed: $e. Your local measurements are preserved. Please retry later.',
          );
        }
      }

      // 2. Pre-Reset Local Vault Disk Flush Barrier
      try {
        await vault.flushPendingWrites(patientId: patientId);
        if (!isUiFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }
      } catch (e) {
        if (!isUiFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }
        return NeoCycleStartResult.failure(
          'Local storage persistence failed: $e. Reassessment aborted.',
        );
      }

      // 3. Request server to create or idempotently recover pending NEO reassessment cycle
      StartNeoReassessmentResponse neoResponse;
      try {
        neoResponse = await apiClient.startNeoReassessment();
        if (!isUiFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }
      } on AegisTimeoutException {
        if (!isUiFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }
        return const NeoCycleStartResult.failure(
          'Request timed out while starting reassessment. Your data has been preserved. Please retry.',
        );
      } on AegisNetworkException catch (e) {
        if (!isUiFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }
        return NeoCycleStartResult.failure(
          'Network error while starting reassessment: ${e.message}. Your data has been preserved.',
        );
      } on AegisApiException catch (e) {
        if (!isUiFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }
        return NeoCycleStartResult.failure(
          'Server rejected reassessment: ${e.message}. Your data has been preserved.',
        );
      } catch (e) {
        if (!isUiFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }
        return NeoCycleStartResult.failure(
          'Error starting reassessment: $e. Your data has been preserved.',
        );
      }

      final String cleanNewCycleId = neoResponse.cycleId.trim();
      if (cleanNewCycleId.isEmpty) {
        return const NeoCycleStartResult.failure(
          'Invalid server response while starting reassessment (missing cycle ID). Your data has been preserved.',
        );
      }

      if (patientId != null &&
          neoResponse.patientId.trim().isNotEmpty &&
          neoResponse.patientId.trim() != patientId) {
        return const NeoCycleStartResult.failure(
          'Patient session mismatch while starting reassessment. Your data has been preserved.',
        );
      }

      // 3b. Ensure server-authoritative prefilled answers are fetched BEFORE
      // transitioning Vault (so STEP 01 never renders an empty intermediate frame).
      Map<String, dynamic> prefilledAnswers =
          Map<String, dynamic>.from(neoResponse.prefilledAnswers);
      String? prefillSourceCycleId = neoResponse.prefillSourceCycleId;
      bool returningBannerDismissed = neoResponse.returningBannerDismissed;
      AnamnesisDraftResponse? preFetchedServerDraft;

      if ((prefilledAnswers.isEmpty && neoResponse.prefillStatus != 'empty_source') ||
          neoResponse.draftVersion > 0) {
        try {
          final fetched = await apiClient.getAnamnesisDraft();
          if (!isSessionFenceIntact()) {
            return const NeoCycleStartResult.abortedByFence();
          }
          preFetchedServerDraft = fetched;
          if (fetched.exists && !fetched.isFinalized && fetched.answers.isNotEmpty) {
            prefilledAnswers = Map<String, dynamic>.from(fetched.answers);
            prefillSourceCycleId ??= fetched.prefilledFromCycleId;
            returningBannerDismissed =
                returningBannerDismissed || fetched.returningBannerDismissed;
          }
        } catch (_) {
          // Non-fatal: AnamnesisScreen / RootGate also reconciles server draft.
        }
      }

      // 4–7. Commit local Vault transition, reconcile edited draft metadata,
      // refresh VitalsSyncQueue scope, and navigate to RootGate/Anamnesis.
      // Executed inside [runCommitTransition] (Aegis Shutters) when provided so
      // HUD modals close and hydrated STEP 01 / 16 mounts behind closed shutters.
      Future<NeoCycleStartResult> performCommit() async {
        if (!isSessionFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }
        final bool prepared = await vault.prepareForNeoReassessment(
          newCycleId: cleanNewCycleId,
          previousCycleId: neoResponse.previousCycleId,
          serverDraftVersion: neoResponse.draftVersion,
          prefilledAnswers: prefilledAnswers,
          prefillSourceCycleId: prefillSourceCycleId,
          returningBannerDismissed: returningBannerDismissed,
          expectedPatientId: patientId,
        );
        if (!prepared || !isSessionFenceIntact()) {
          if (!isSessionFenceIntact()) {
            return const NeoCycleStartResult.abortedByFence();
          }
          return const NeoCycleStartResult.failure(
            'Unable to prepare local assessment state. Your data has been preserved. Please retry.',
          );
        }

        // 5. Reconcile already-edited NEO draft metadata if draftVersion > 0.
        if (neoResponse.draftVersion > 0 && vault.draftClientSequence == 0) {
          try {
            final serverDraft =
                preFetchedServerDraft ?? await apiClient.getAnamnesisDraft();
            if (!isSessionFenceIntact()) {
              return const NeoCycleStartResult.abortedByFence();
            }
            await vault.reconcileServerAnamnesisDraft(
              serverDraft,
              expectedPatientId: patientId,
            );
            if (!isSessionFenceIntact()) {
              return const NeoCycleStartResult.abortedByFence();
            }
          } catch (_) {
            // Non-fatal: anamnesis screen also reconciles server draft on mount.
          }
        }

        // 6. Refresh VitalsSyncQueue active cycle scope (must run even if RootGate already swapped AtlasScreen)
        if (syncQueue != null && isSessionFenceIntact()) {
          try {
            await syncQueue.resolveActiveCycle(force: true);
          } catch (_) {}
        }

        if (!isSessionFenceIntact()) {
          return const NeoCycleStartResult.abortedByFence();
        }

        // 7. Return cleanly to existing RootGateScreen (or standalone test fallback) when still mounted
        if (context.mounted) {
          onNavigateToRootGate(context, vault);
        }

        return NeoCycleStartResult.success(
          newCycleId: cleanNewCycleId,
          previousCycleId: neoResponse.previousCycleId,
        );
      }

      if (runCommitTransition != null && context.mounted) {
        return await runCommitTransition(performCommit);
      }
      return await performCommit();
    } finally {
      _isStarting = false;
    }
  }
}
