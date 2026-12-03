import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'api/medical_ai_api_models.dart';

/// UI presentation state for the New Clinical Cycle (NEO) offer.
///
/// Strictly driven by verified server publication & client accessibility of a
/// `CLIENT_FACING` doctor observation document in the active source cycle.
enum NeoCycleUiState {
  /// No eligible published doctor document for the active source cycle, or a new
  /// cycle has already been confirmed by the server.
  none,

  /// Published doctor document confirmed accessible for the active source cycle;
  /// default state showing the slim floating capsule above ATHENA and `NEXT STEP`
  /// inside Summary (no dot on the Summary icon).
  floating,

  /// User deliberately moved the floating Dashboard capsule into Summary via
  /// `Move to Summary`. Dashboard capsule is hidden; `NEXT STEP` stays in Summary
  /// and an 8x8px cyan indicator dot is shown on the Summary icon.
  dockedInSummary,
}

/// Immutable unique identity of a published doctor-document NEO UI offer event.
///
/// Partitioned by `patientId + sourceCycleId + documentReportId + documentVersion`
/// so local `dockedInSummary` preference NEVER leaks across patients, medical cycles,
/// or newly republished doctor document versions.
@immutable
class NeoOfferEventKey {
  const NeoOfferEventKey({
    required this.patientId,
    required this.sourceCycleId,
    required this.documentReportId,
    required this.documentVersion,
  });

  final String patientId;
  final String sourceCycleId;
  final String documentReportId;
  final int documentVersion;

  String get storageToken =>
      '${patientId.trim()}|${sourceCycleId.trim()}|${documentReportId.trim()}|v$documentVersion';

  @override
  bool operator ==(Object other) {
    return identical(this, other) ||
        (other is NeoOfferEventKey && other.storageToken == storageToken);
  }

  @override
  int get hashCode => storageToken.hashCode;

  @override
  String toString() => 'NeoOfferEventKey($storageToken)';
}

/// Result of evaluating server cascade status + verified client documents against
/// the local docked-state registry.
@immutable
class NeoOfferResolution {
  const NeoOfferResolution({
    required this.uiState,
    this.eventKey,
    this.document,
  });

  static const NeoOfferResolution empty = NeoOfferResolution(
    uiState: NeoCycleUiState.none,
  );

  final NeoCycleUiState uiState;
  final NeoOfferEventKey? eventKey;
  final ClientReferralDocumentItem? document;

  bool get isOfferActive => uiState != NeoCycleUiState.none && eventKey != null;
  bool get showDashboardCapsule => uiState == NeoCycleUiState.floating;
  bool get showSummaryNextStep => isOfferActive;
  bool get showSummaryDockedDot => uiState == NeoCycleUiState.dockedInSummary;
}

/// Local persistent store for `dockedInSummary` UI preference + authoritative
/// evaluator for the published-doctor-document NEO trigger.
///
/// Privacy & Security Invariants:
/// - Stores ONLY opaque event tokens (`patientId|cycleId|reportId|vN`).
/// - NEVER stores medical text, diagnosis summaries, or report payloads.
/// - NEVER acts as medical authorization: `START NEW CYCLE` always executes the
///   real server-validated `startNeoReassessment()` pipeline.
class NeoCycleUiStateStore extends ChangeNotifier {
  static const String storageKey = 'aegis_neo_docked_events_v1';

  final SharedPreferences? _injectedPrefs;
  final Set<String> _dockedTokens = <String>{};
  bool _isLoaded = false;
  Future<void>? _loadFuture;

  NeoCycleUiStateStore({SharedPreferences? prefs}) : _injectedPrefs = prefs;

  bool get isLoaded => _isLoaded;
  Set<String> get dockedTokens => Set<String>.unmodifiable(_dockedTokens);

  Future<void> load() {
    _loadFuture ??= _loadInternal();
    return _loadFuture!;
  }

  Future<void> _loadInternal() async {
    try {
      final prefs = _injectedPrefs ?? await SharedPreferences.getInstance();
      final raw = prefs.getString(storageKey);
      if (raw != null && raw.trim().isNotEmpty) {
        final decoded = json.decode(raw);
        if (decoded is List) {
          for (final item in decoded) {
            if (item is String && item.trim().isNotEmpty) {
              _dockedTokens.add(item.trim());
            }
          }
        }
      }
      _isLoaded = true;
      notifyListeners();
    } catch (_) {
      _isLoaded = true;
      notifyListeners();
    }
  }

  Future<void> _persist() async {
    try {
      final prefs = _injectedPrefs ?? await SharedPreferences.getInstance();
      await prefs.setString(
        storageKey,
        json.encode(_dockedTokens.toList(growable: false)),
      );
    } catch (_) {
      // Non-fatal: in-memory preference remains consistent for active session.
    }
  }

  bool isDocked(NeoOfferEventKey eventKey) =>
      _dockedTokens.contains(eventKey.storageToken);

  /// Records `dockedInSummary` strictly for a verified [eventKey] after the
  /// `Move to Summary` transition completes cleanly.
  Future<bool> markDocked(NeoOfferEventKey eventKey) async {
    if (!_isLoaded) {
      await load();
    }
    final token = eventKey.storageToken;
    if (token.trim().isEmpty) return false;
    final bool changed = _dockedTokens.add(token);
    if (changed) {
      await _persist();
      notifyListeners();
    }
    return changed;
  }

  /// Clears a specific event's docked state (e.g., if explicitly reset in tests).
  Future<bool> clearDocked(NeoOfferEventKey eventKey) async {
    if (!_isLoaded) {
      await load();
    }
    final bool changed = _dockedTokens.remove(eventKey.storageToken);
    if (changed) {
      await _persist();
      notifyListeners();
    }
    return changed;
  }

  /// Evaluates whether the NEO UI offer should be `none`, `floating`, or
  /// `dockedInSummary` for the authenticated patient's active source cycle.
  ///
  /// Authoritative trigger conditions (§2.2 & §2.3):
  /// 1. Active authenticated `patientId` matches `cascadeStatus.patientId`.
  /// 2. Active cycle exists and is NOT already an unactivated/pending NEO cycle.
  /// 3. Server `referralStatus` confirms published document:
  ///    - `documentGenerationState` is `'ready'` (or `'document_ready'`)
  ///    - `status` is `'document_ready'` or `'visit_confirmed'` (never `'generating_document'`, `'none'`, etc.)
  ///    - `documentReportId` is non-empty.
  /// 4. The published `CLIENT_FACING` document is verified accessible to this patient
  ///    in `scopedDocuments` (`GET /api/v1/client/referral/documents`) AND belongs to
  ///    the exact active `sourceCycleId` (never triggered by an archived prior cycle's doc).
  NeoOfferResolution resolveOffer({
    required String? activePatientId,
    required ClientCascadeStatusResponse? cascadeStatus,
    required List<ClientReferralDocumentItem> scopedDocuments,
    String? completedNeoSourceCycleId,
  }) {
    // Wait until persisted local docked keys have loaded so a previously docked
    // offer never flashes as `floating` on cold start.
    if (!_isLoaded) {
      return NeoOfferResolution.empty;
    }

    final String cleanPatientId = (activePatientId ?? '').trim();
    if (cleanPatientId.isEmpty || cascadeStatus == null) {
      return NeoOfferResolution.empty;
    }

    // Cross-patient fence
    final String statusPatientId = cascadeStatus.patientId.trim();
    if (statusPatientId.isNotEmpty && statusPatientId != cleanPatientId) {
      return NeoOfferResolution.empty;
    }

    // Must have an active cycle
    final String activeCycleId = (cascadeStatus.activeCycleId ?? '').trim();
    if (!cascadeStatus.hasActiveCycle || activeCycleId.isEmpty) {
      return NeoOfferResolution.empty;
    }

    // If a new NEO reassessment cycle is already pending / prepared (not yet completed),
    // the offer has already been acted on.
    final String cycleStatusLower =
        (cascadeStatus.activeCycleStatus ?? '').trim().toLowerCase();
    final String reassessmentLower =
        (cascadeStatus.reassessmentStatus ?? '').trim().toLowerCase();
    if (cycleStatusLower == 'pending_reassessment' ||
        reassessmentLower == 'pending_reassessment' ||
        reassessmentLower == 'prepared') {
      return NeoOfferResolution.empty;
    }

    // If NEO was just confirmed on the server for this exact source cycle in-session
    if (completedNeoSourceCycleId != null &&
        completedNeoSourceCycleId.trim().isNotEmpty &&
        completedNeoSourceCycleId.trim() == activeCycleId) {
      return NeoOfferResolution.empty;
    }

    // Verify server referral_status indicates a published doctor document.
    // Note: On the real Backend, `status == 'visit_confirmed'` sets `has_active_referral: false`
    // while keeping `document_generation_state == 'ready'` and `document_report_id` populated.
    // Per §2.3, `visit_confirmed` MUST NOT extinguish the NEO offer while that published
    // document remains accessible in the active source cycle.
    final ClientReferralStatus ref = cascadeStatus.referralStatus;
    final String lifecycleStatus = ref.status.trim().toLowerCase();
    final String docGenState = ref.documentGenerationState.trim().toLowerCase();
    final String docReportId = (ref.documentReportId ?? '').trim();

    final bool isDocumentStatePublished =
        docGenState == 'ready' || docGenState == 'document_ready';
    final bool isLifecycleEligible =
        (lifecycleStatus == 'document_ready' && ref.hasActiveReferral) ||
            lifecycleStatus == 'visit_confirmed';

    if (!isDocumentStatePublished ||
        !isLifecycleEligible ||
        docReportId.isEmpty) {
      return NeoOfferResolution.empty;
    }

    // Verify document actually exists & is accessible via authenticated client archive
    // AND belongs to the active source cycle (not a stale prior cycle document).
    ClientReferralDocumentItem? matchedDoc;
    for (final doc in scopedDocuments) {
      if (doc.reportId.trim() == docReportId &&
          doc.cycleId.trim() == activeCycleId) {
        matchedDoc = doc;
        break;
      }
    }

    if (matchedDoc == null) {
      return NeoOfferResolution.empty;
    }

    final eventKey = NeoOfferEventKey(
      patientId: cleanPatientId,
      sourceCycleId: activeCycleId,
      documentReportId: matchedDoc.reportId.trim(),
      documentVersion: matchedDoc.documentVersion,
    );

    final NeoCycleUiState uiState = isDocked(eventKey)
        ? NeoCycleUiState.dockedInSummary
        : NeoCycleUiState.floating;

    return NeoOfferResolution(
      uiState: uiState,
      eventKey: eventKey,
      document: matchedDoc,
    );
  }

  /// Helper indicating whether `cascadeStatus` signals a potentially published
  /// doctor document so Dashboard knows to immediately synchronize
  /// `GET /api/v1/client/referral/documents` without waiting for the user to open Summary.
  static bool shouldSyncDocumentsForCascadeStatus(
    ClientCascadeStatusResponse? status,
  ) {
    if (status == null || !status.hasActiveCycle) return false;
    final ref = status.referralStatus;
    final docState = ref.documentGenerationState.trim().toLowerCase();
    final lifecycle = ref.status.trim().toLowerCase();
    final hasReportId = (ref.documentReportId ?? '').trim().isNotEmpty;
    final bool isLifecycleEligible =
        (lifecycle == 'document_ready' && ref.hasActiveReferral) ||
            lifecycle == 'visit_confirmed';
    final bool isDocPublished =
        docState == 'ready' || docState == 'document_ready';
    return hasReportId && isLifecycleEligible && isDocPublished;
  }
}
