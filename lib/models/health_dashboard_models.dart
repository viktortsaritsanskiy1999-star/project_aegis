import 'package:flutter/material.dart';
import '../services/api/medical_ai_api_models.dart';

/// Single anatomical raster asset for the Health Dashboard.
/// Additional `organ_overlay_<id>.png` assets are strictly forbidden by spec.
const String kAnatomyBaseAssetPath = 'assets/images/anatomy_base.png';

/// Exact natural aspect ratio of `assets/images/anatomy_base.png` (1536 x 2561).
const double kAnatomyBaseAspectRatio = 1536.0 / 2561.0;

/// Core Dark Obsidian & Glowing Cyan visual palette from the AEGIS Health Dashboard spec.
abstract final class HealthDashboardPalette {
  static const Color bgPrimary = Color(0xFF080B10);
  static const Color surfacePill = Color(0xFF0E131A);
  static const Color borderSubtle = Color(0xFF222B38);
  static const Color accentCyan = Color(0xFF2CE8F5);
  static const Color textPrimary = Color(0xFFEAECEF);
  static const Color textSecondary = Color(0xFF8A94A6);
  static const Color textMuted = Color(0xFF566070);

  static const Color statusOptimal = Color(0xFF00E599);
  static const Color statusAttention = Color(0xFFF5A623);
  static const Color statusPriority = Color(0xFFFF3B4E);
  static const Color statusNoData = Color(0xFF566070);
}

/// Clinical status enum for each of the 8 organ systems.
/// Always derived from real consilium outputs or explicit debug mock overrides;
/// never assigned randomly.
enum SystemStatus {
  optimal,
  attention,
  priority,
  noData;

  Color get color {
    switch (this) {
      case SystemStatus.optimal:
        return HealthDashboardPalette.statusOptimal;
      case SystemStatus.attention:
        return HealthDashboardPalette.statusAttention;
      case SystemStatus.priority:
        return HealthDashboardPalette.statusPriority;
      case SystemStatus.noData:
        return HealthDashboardPalette.statusNoData;
    }
  }

  /// Luminous HUD border color reserved for future HUD sheet integration (C4-G.2).
  Color get hudEdgeColor {
    if (this == SystemStatus.noData) {
      return HealthDashboardPalette.accentCyan;
    }
    return color;
  }

  double get hudEdgeOpacity => this == SystemStatus.noData ? 0.35 : 0.45;

  String get badgeLabel {
    switch (this) {
      case SystemStatus.optimal:
        return 'OPTIMAL';
      case SystemStatus.attention:
        return 'ATTENTION';
      case SystemStatus.priority:
        return 'PRIORITY';
      case SystemStatus.noData:
        return 'NO DATA';
    }
  }

  /// Safely parses a backend status string, failing closed to [SystemStatus.noData].
  static SystemStatus tryParse(String? raw) {
    if (raw == null) return SystemStatus.noData;
    final normalized = raw.trim().toLowerCase().replaceAll('-', '_');
    switch (normalized) {
      case 'optimal':
      case 'normal':
      case 'green':
        return SystemStatus.optimal;
      case 'attention':
      case 'warning':
      case 'borderline':
      case 'amber':
      case 'yellow':
        return SystemStatus.attention;
      case 'priority':
      case 'high_priority':
      case 'critical':
      case 'alert':
      case 'red':
        return SystemStatus.priority;
      case 'no_data':
      case 'nodata':
      case 'unknown':
      case 'none':
      case '':
        return SystemStatus.noData;
      default:
        return SystemStatus.noData;
    }
  }
}

enum OrganCapsuleSide { left, right }

/// Spec-mandated placeholder text displayed in the Clinical HUD when no
/// reliable clinical synthesis is available for the selected system.
const String kNoDataConclusionPlaceholder =
    'Insufficient data to evaluate this system. Upload relevant laboratory reports to unlock clinical synthesis.';

/// Stable identifiers for the 8 Health Dashboard organ systems.
enum OrganSystemId {
  nervous(
    canonicalId: 'nervous',
    vaultLegacyKey: 'nervous',
    displayName: 'Nervous System',
  ),
  respiratory(
    canonicalId: 'respiratory',
    vaultLegacyKey: 'respiratory',
    displayName: 'Respiratory',
  ),
  giTract(
    canonicalId: 'gi_tract',
    vaultLegacyKey: 'gi_tract',
    displayName: 'GI Tract',
  ),
  immuneBlood(
    canonicalId: 'immune_blood',
    vaultLegacyKey: 'immune',
    displayName: 'Immune & Blood',
  ),
  endocrine(
    canonicalId: 'endocrine',
    vaultLegacyKey: 'endocrine',
    displayName: 'Endocrine',
  ),
  cardiovascular(
    canonicalId: 'cardiovascular',
    vaultLegacyKey: 'cvs',
    displayName: 'Cardiovascular',
  ),
  renal(
    canonicalId: 'renal',
    vaultLegacyKey: 'kidneys',
    displayName: 'Renal',
  ),
  musculoskeletal(
    canonicalId: 'musculoskeletal',
    vaultLegacyKey: 'musculoskeletal',
    displayName: 'Musculoskeletal',
  );

  const OrganSystemId({
    required this.canonicalId,
    required this.vaultLegacyKey,
    required this.displayName,
  });

  final String canonicalId;
  final String vaultLegacyKey;
  final String displayName;

  static OrganSystemId? tryParse(String? raw) {
    if (raw == null) return null;
    final normalized = raw.trim().toLowerCase().replaceAll('-', '_');
    switch (normalized) {
      case 'nervous':
      case 'neuro':
      case 'neurological':
        return OrganSystemId.nervous;
      case 'respiratory':
      case 'pulmonary':
      case 'lungs':
        return OrganSystemId.respiratory;
      case 'gi_tract':
      case 'gi':
      case 'digestive':
      case 'gastrointestinal':
        return OrganSystemId.giTract;
      case 'immune_blood':
      case 'immune':
      case 'hematology':
      case 'lymphatic':
        return OrganSystemId.immuneBlood;
      case 'endocrine':
      case 'hormonal':
      case 'thyroid':
        return OrganSystemId.endocrine;
      case 'cardiovascular':
      case 'cvs':
      case 'cardio':
      case 'heart':
        return OrganSystemId.cardiovascular;
      case 'renal':
      case 'kidneys':
      case 'kidney':
      case 'urinary':
        return OrganSystemId.renal;
      case 'musculoskeletal':
      case 'msk':
      case 'bones':
        return OrganSystemId.musculoskeletal;
      default:
        return null;
    }
  }
}

/// Unified normalized-coordinate configuration for an organ system on `anatomy_base.png`.
/// Shared by static leader lines (C4-G.1), procedural `OrganGlowPainter` (C4-G.2),
/// and `Matrix4Tween` camera zoom (C4-G.2).
@immutable
class OrganSystemConfig {
  const OrganSystemConfig({
    required this.id,
    required this.label,
    required this.side,
    required this.anchorNormalized,
    required this.capsuleYNormalized,
    required this.cameraFocusNormalized,
    required this.cameraZoomScale,
    required this.anatomicalGlowBaseColor,
    required this.anatomicalGlowCoreColor,
    this.usesAngledLeader = false,
  });

  final OrganSystemId id;
  final String label;
  final OrganCapsuleSide side;

  /// Exact anatomical dot coordinate in normalized `0.0..1.0` space of `anatomy_base.png`.
  final Offset anchorNormalized;

  /// Vertical anchor of the screen-space capsule in normalized `0.0..1.0` image Y space.
  /// Matches [anchorNormalized.dy] for straight horizontal leaders, and sits below
  /// the outstretched left hand for `immune_blood` so lines never cross anatomy or labels.
  final double capsuleYNormalized;

  /// Whether the leader line bends cleanly via an angled elbow (reference layout for IMMUNE & BLOOD).
  final bool usesAngledLeader;

  /// Prepared camera focal point in normalized `0.0..1.0` coordinates (C4-G.2).
  final Offset cameraFocusNormalized;

  /// Prepared camera zoom scale for `Matrix4Tween` (C4-G.2).
  final double cameraZoomScale;

  /// Prepared procedural organ glow base color (C4-G.2).
  final Color anatomicalGlowBaseColor;

  /// Prepared procedural organ glow core color (C4-G.2).
  final Color anatomicalGlowCoreColor;
}

/// Authoritative specification of all 8 organ systems in left-top-to-bottom,
/// then right-top-to-bottom order. Coordinates are calibrated directly to
/// `assets/images/anatomy_base.png` (1536 x 2561).
const List<OrganSystemConfig> kOrganSystemConfigs = <OrganSystemConfig>[
  // LEFT COLUMN (top to bottom)
  OrganSystemConfig(
    id: OrganSystemId.nervous,
    label: 'NERVOUS',
    side: OrganCapsuleSide.left,
    anchorNormalized: Offset(0.483, 0.160),
    capsuleYNormalized: 0.160,
    cameraFocusNormalized: Offset(0.50, 0.14),
    cameraZoomScale: 1.75,
    anatomicalGlowBaseColor: Color(0xFF3B82F6),
    anatomicalGlowCoreColor: Color(0xFF60C5FF),
  ),
  OrganSystemConfig(
    id: OrganSystemId.respiratory,
    label: 'RESPIRATORY',
    side: OrganCapsuleSide.left,
    anchorNormalized: Offset(0.436, 0.326),
    capsuleYNormalized: 0.326,
    cameraFocusNormalized: Offset(0.50, 0.30),
    cameraZoomScale: 1.55,
    anatomicalGlowBaseColor: Color(0xFF38F2FF),
    anatomicalGlowCoreColor: Color(0xFFB8FBFF),
  ),
  OrganSystemConfig(
    id: OrganSystemId.giTract,
    label: 'GI TRACT',
    side: OrganCapsuleSide.left,
    anchorNormalized: Offset(0.455, 0.418),
    capsuleYNormalized: 0.418,
    cameraFocusNormalized: Offset(0.48, 0.41),
    cameraZoomScale: 1.55,
    anatomicalGlowBaseColor: Color(0xFFC46D3B),
    anatomicalGlowCoreColor: Color(0xFFE89B6B),
  ),
  OrganSystemConfig(
    id: OrganSystemId.immuneBlood,
    label: 'IMMUNE & BLOOD',
    side: OrganCapsuleSide.left,
    anchorNormalized: Offset(0.452, 0.535),
    capsuleYNormalized: 0.612,
    usesAngledLeader: true,
    cameraFocusNormalized: Offset(0.50, 0.44),
    cameraZoomScale: 1.20,
    anatomicalGlowBaseColor: Color(0xFF9E2B4B),
    anatomicalGlowCoreColor: Color(0xFFD95B7A),
  ),

  // RIGHT COLUMN (top to bottom)
  OrganSystemConfig(
    id: OrganSystemId.endocrine,
    label: 'ENDOCRINE',
    side: OrganCapsuleSide.right,
    anchorNormalized: Offset(0.505, 0.246),
    capsuleYNormalized: 0.246,
    cameraFocusNormalized: Offset(0.50, 0.21),
    cameraZoomScale: 1.80,
    anatomicalGlowBaseColor: Color(0xFFD99B43),
    anatomicalGlowCoreColor: Color(0xFFFFE0A3),
  ),
  OrganSystemConfig(
    id: OrganSystemId.cardiovascular,
    label: 'CARDIOVASCULAR',
    side: OrganCapsuleSide.right,
    anchorNormalized: Offset(0.525, 0.328),
    capsuleYNormalized: 0.328,
    cameraFocusNormalized: Offset(0.53, 0.30),
    cameraZoomScale: 1.70,
    anatomicalGlowBaseColor: Color(0xFFB8293D),
    anatomicalGlowCoreColor: Color(0xFFE85D70),
  ),
  OrganSystemConfig(
    id: OrganSystemId.renal,
    label: 'RENAL',
    side: OrganCapsuleSide.right,
    anchorNormalized: Offset(0.556, 0.418),
    capsuleYNormalized: 0.418,
    cameraFocusNormalized: Offset(0.50, 0.41),
    cameraZoomScale: 1.60,
    anatomicalGlowBaseColor: Color(0xFF1FD1B5),
    anatomicalGlowCoreColor: Color(0xFF80F5E0),
  ),
  OrganSystemConfig(
    id: OrganSystemId.musculoskeletal,
    label: 'MUSCULOSKELETAL',
    side: OrganCapsuleSide.right,
    anchorNormalized: Offset(0.578, 0.710),
    capsuleYNormalized: 0.710,
    cameraFocusNormalized: Offset(0.50, 0.69),
    cameraZoomScale: 1.55,
    anatomicalGlowBaseColor: Color(0xFFD6EAF5),
    anatomicalGlowCoreColor: Color(0xFFFFFFFF),
  ),
];

/// Fixed, deterministic Debug Mock statuses matching the visual reference
/// for QA/screenshot verification only. Never used by default in production.
const Map<OrganSystemId, SystemStatus> kDebugMockDashboardStatuses =
    <OrganSystemId, SystemStatus>{
  OrganSystemId.nervous: SystemStatus.optimal,
  OrganSystemId.respiratory: SystemStatus.optimal,
  OrganSystemId.giTract: SystemStatus.priority,
  OrganSystemId.immuneBlood: SystemStatus.attention,
  OrganSystemId.endocrine: SystemStatus.noData,
  OrganSystemId.cardiovascular: SystemStatus.attention,
  OrganSystemId.renal: SystemStatus.optimal,
  OrganSystemId.musculoskeletal: SystemStatus.optimal,
};

/// Unified cycle-scoped UI data model for a single organ system on the
/// Health Dashboard and inside [ClinicalSystemHud].
@immutable
class OrganSystemDashboardData {
  const OrganSystemDashboardData({
    required this.systemId,
    required this.status,
    this.conclusion,
    this.cycleId,
    this.reportVersion,
    this.reportDate,
  });

  final OrganSystemId systemId;
  final SystemStatus status;
  final String? conclusion;
  final String? cycleId;
  final int? reportVersion;
  final String? reportDate;

  bool get hasConclusion =>
      conclusion != null && conclusion!.trim().isNotEmpty;

  String get effectiveConclusion =>
      hasConclusion ? conclusion!.trim() : kNoDataConclusionPlaceholder;
}

/// Resolves complete cycle-fenced Dashboard & HUD data (Chief Argon status +
/// clinical Neon conclusion) for all 8 systems from persisted client reports.
///
/// Guarantees:
/// - Strictly isolates [activeCycleId] so INITIAL and NEO cycles never mix.
/// - Missing statuses fail closed to [SystemStatus.noData] (never `optimal`).
/// - Missing conclusions stay `null` so the HUD shows [kNoDataConclusionPlaceholder].
/// - Zero AI/network calls during Dashboard or HUD viewing.
Map<OrganSystemId, OrganSystemDashboardData>
    resolveDashboardSystemDataFromReports({
  required Map<String, ClientModelReportResponse> cachedSystemReports,
  String? activeCycleId,
}) {
  final String? normalizedActiveCycle =
      (activeCycleId != null && activeCycleId.trim().isNotEmpty)
          ? activeCycleId.trim()
          : null;

  final result = <OrganSystemId, OrganSystemDashboardData>{
    for (final config in kOrganSystemConfigs)
      config.id: OrganSystemDashboardData(
        systemId: config.id,
        status: SystemStatus.noData,
        cycleId: normalizedActiveCycle,
      ),
  };

  if (cachedSystemReports.isEmpty) {
    return result;
  }

  for (final entry in cachedSystemReports.entries) {
    final ClientModelReportResponse report = entry.value;

    // Cycle isolation fence: never mix reports from another cycle (e.g., INITIAL vs NEO)
    final String reportCycle = report.cycleId.trim();
    if (normalizedActiveCycle != null &&
        reportCycle.isNotEmpty &&
        reportCycle != normalizedActiveCycle) {
      continue;
    }

    final OrganSystemId? organId =
        OrganSystemId.tryParse(report.content.dashboardSystemId) ??
            OrganSystemId.tryParse(
              report.content.metrics['dashboard_system_id']?.toString(),
            ) ??
            OrganSystemId.tryParse(entry.key) ??
            OrganSystemId.tryParse(report.content.systemKey);
    if (organId == null) continue;

    final dynamic rawStatus = report.content.systemStatus ??
        report.content.metrics['system_status'] ??
        report.content.metrics['clinical_status'] ??
        report.content.metrics['status'];
    final SystemStatus resolvedStatus =
        rawStatus is String && rawStatus.trim().isNotEmpty
            ? SystemStatus.tryParse(rawStatus)
            : SystemStatus.noData;

    final String trimmedSummary = report.content.summary.trim();
    final String? conclusion =
        trimmedSummary.isNotEmpty ? trimmedSummary : null;

    result[organId] = OrganSystemDashboardData(
      systemId: organId,
      status: resolvedStatus,
      conclusion: conclusion,
      cycleId: reportCycle.isNotEmpty ? reportCycle : normalizedActiveCycle,
      reportVersion: report.version,
      reportDate: report.content.reportDate,
    );
  }

  return result;
}

/// Resolves production organ system statuses from cached server reports.
/// Missing statuses strictly resolve to [SystemStatus.noData].
Map<OrganSystemId, SystemStatus> resolveDashboardSystemStatusesFromReports(
  Map<String, ClientModelReportResponse> cachedSystemReports, {
  String? activeCycleId,
}) {
  final fullData = resolveDashboardSystemDataFromReports(
    cachedSystemReports: cachedSystemReports,
    activeCycleId: activeCycleId,
  );
  return <OrganSystemId, SystemStatus>{
    for (final entry in fullData.entries) entry.key: entry.value.status,
  };
}
