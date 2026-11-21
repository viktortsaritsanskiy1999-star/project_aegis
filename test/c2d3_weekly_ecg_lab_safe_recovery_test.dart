// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:image_picker/image_picker.dart';
import 'package:provider/provider.dart';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/brain_service.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';

const List<String> _kSystemKeys = [
  'cvs',
  'gi_tract',
  'respiratory',
  'nervous',
  'musculoskeletal',
  'kidneys',
  'immune',
  'endocrine',
];

final Uint8List _validPdfBytes = Uint8List.fromList(
  utf8.encode('%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n'),
);

final Uint8List _validJpegBytes = Uint8List.fromList([
  0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46,
  0x49, 0x46, 0x00, 0x01, 0x01, 0x01, 0x00, 0x60,
  0x00, 0x60, 0x00, 0x00, 0xFF, 0xD9,
]);

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c2d3',
  List<String> scopes = const [
    'cascade:intake',
    'cascade:run',
    'cycle:read',
    'reports:read',
    'vitals:write',
  ],
}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(utf8.encode(json.encode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': deviceId,
        'did': deviceId,
        'scope': scopes.join(' '),
        'scopes': scopes,
        'type': 'access',
        'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
        'exp': DateTime.now().add(const Duration(hours: 1)).millisecondsSinceEpoch ~/ 1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig_c2d3';
}

AuthSession _buildSession(String patientId) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId),
    refreshToken: 'rf_$patientId',
    expiresIn: 3600,
    expiresAt: now.add(const Duration(hours: 1)),
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: 'dev_c2d3',
    scope: 'cascade:intake cascade:run cycle:read reports:read vitals:write',
  );
}

List<Map<String, dynamic>> _primaryReportsJson(String cycleId) {
  final out = <Map<String, dynamic>>[
    {
      'report_id': 'rep_primary_overall_$cycleId',
      'cycle_id': cycleId,
      'sprint_id': null,
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'created_at': '2026-11-10T08:00:00Z',
      'content': {
        'title': 'Primary Consilium ($cycleId)',
        'summary': 'Primary synthesis for $cycleId',
        'highlights': ['Baseline established'],
        'report_date': '2026-11-10',
        'metrics': {
          'min_pessimum_bpm': 45,
          'max_pessimum_bpm': 115,
          'max_spike_delta_bpm': 25,
        },
      },
    },
  ];
  for (final sys in _kSystemKeys) {
    out.add({
      'report_id': 'rep_primary_${sys}_$cycleId',
      'cycle_id': cycleId,
      'sprint_id': null,
      'report_type': 'system_user_report_$sys',
      'privacy_level': 'client_facing',
      'version': 1,
      'created_at': '2026-11-10T08:00:00Z',
      'content': {
        'system_key': sys,
        'title': 'Primary $sys',
        'summary': 'Primary $sys summary for $cycleId',
        'highlights': [],
        'report_date': '2026-11-10',
      },
    });
  }
  return out;
}

Map<String, dynamic> _weeklyResponseJson({
  required String cycleId,
  required String sprintId,
  required int sprintNumber,
  String reportDate = '2026-11-17',
  String? summary,
}) {
  final overall = {
    'report_id': 'rep_weekly_overall_$sprintId',
    'cycle_id': cycleId,
    'sprint_id': sprintId,
    'report_type': 'weekly_user_overall_report',
    'privacy_level': 'client_facing',
    'version': sprintNumber,
    'created_at': '2026-11-17T10:00:00Z',
    'content': {
      'title': 'Weekly Consilium W$sprintNumber ($cycleId)',
      'summary': summary ?? 'Weekly Step A synthesis for $sprintId',
      'highlights': ['Adherence improved in W$sprintNumber'],
      'report_date': reportDate,
      'metrics': {'sprint_number': sprintNumber},
    },
  };
  final sysReports = <String, dynamic>{};
  for (final sys in _kSystemKeys) {
    sysReports[sys] = {
      'report_id': 'rep_weekly_${sys}_$sprintId',
      'cycle_id': cycleId,
      'sprint_id': sprintId,
      'report_type': 'system_user_report_$sys',
      'privacy_level': 'client_facing',
      'version': sprintNumber,
      'created_at': '2026-11-17T10:00:00Z',
      'content': {
        'system_key': sys,
        'title': 'Weekly $sys W$sprintNumber',
        'summary': 'Weekly $sys update for $sprintId',
        'highlights': [],
        'report_date': reportDate,
      },
    };
  }
  return {
    'cycle_id': cycleId,
    'sprint_id': sprintId,
    'sprint_number': sprintNumber,
    'report_date': reportDate,
    'overall_report': overall,
    'system_reports': sysReports,
  };
}

List<Map<String, dynamic>> _weeklyReportsAsClientList({
  required String cycleId,
  required String sprintId,
  required int sprintNumber,
  String reportDate = '2026-11-17',
  String? summary,
}) {
  final w = _weeklyResponseJson(
    cycleId: cycleId,
    sprintId: sprintId,
    sprintNumber: sprintNumber,
    reportDate: reportDate,
    summary: summary,
  );
  return [
    w['overall_report'] as Map<String, dynamic>,
    ...((w['system_reports'] as Map).values.cast<Map<String, dynamic>>()),
  ];
}

Map<String, dynamic> _cascadeStatusJson({
  required String patientId,
  required String cycleId,
  bool isPrimaryCompleted = true,
  bool isWeeklyCompleted = false,
  String? currentWeeklySprintId,
  int? weeklySprintNumber,
  bool canStartNextSprint = true,
  String? nextSprintId,
  bool isNeo = false,
}) {
  return {
    'patient_id': patientId,
    'device_id': 'dev_c2d3',
    'has_active_cycle': true,
    'active_cycle_id': cycleId,
    'has_preparatory_anamnesis': true,
    'has_preparatory_labs': true,
    'has_preparatory_ecg': true,
    'is_primary_consilium_completed': isPrimaryCompleted,
    'has_unreviewed_lab_changes': false,
    'is_weekly_consilium_completed': isWeeklyCompleted,
    'current_weekly_sprint_id': currentWeeklySprintId,
    'weekly_sprint_number': weeklySprintNumber,
    'can_start_next_sprint': canStartNextSprint,
    'next_sprint_id': nextSprintId,
    'is_neo_reassessment': isNeo,
  };
}

Map<String, dynamic> _ecgJson({
  required String cycleId,
  required int intakeVersion,
  String createdAtUtc = '2026-11-18T10:00:00Z',
}) {
  return {
    'cycle_id': cycleId,
    'status': 'processed',
    'intake_version': intakeVersion,
    'recording_type': 'single_lead_smartwatch',
    'recording_quality': 'good',
    'created_at_utc': createdAtUtc,
    'primary_consilium_concluded': false,
    'privacy_notice': 'Server-only ECG processed.',
  };
}

Map<String, dynamic> _labLedgerJson({
  required String cycleId,
  required int ledgerVersion,
  required List<Map<String, dynamic>> observations,
}) {
  final active = <String, dynamic>{};
  for (final obs in observations) {
    if (obs['is_active'] == true) {
      active[obs['marker_key'] as String] = obs;
    }
  }
  return {
    'cycle_id': cycleId,
    'ledger_version': ledgerVersion,
    'has_unreviewed_lab_changes': ledgerVersion > 0,
    'active_markers': active,
    'observations_history': observations,
    'shared_labs_shelf': active,
  };
}

Map<String, dynamic> _labObs({
  required String observationId,
  required String markerKey,
  required String displayName,
  required dynamic value,
  String unit = 'mmol/L',
  String sampleDate = '2026-11-18',
}) {
  return {
    'observation_id': observationId,
    'marker_key': markerKey,
    'display_name': displayName,
    'value': value,
    'numeric_value': value is num ? value.toDouble() : double.tryParse(value.toString()),
    'unit': unit,
    'sample_date': sampleDate,
    'event_type': 'initial',
    'is_active': true,
    'is_critical_flag': false,
    'is_uncertain': false,
    'is_recognition_ambiguous': false,
    'is_user_corrected': false,
    'recorded_at': '2026-11-18T10:00:00Z',
  };
}

Widget _buildAtlasHarness({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
}) {
  final timeService = TimeService();
  final vitals = VitalsMonitorService(timeService, vaultService);
  final health = HealthDataProvider(
    vitalsMonitorService: vitals,
    vaultService: vaultService,
  );
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<TimeService>.value(value: timeService),
      ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
      ChangeNotifierProvider<BrainService>(create: (_) => BrainService()),
      ChangeNotifierProvider<HealthDataProvider>.value(value: health),
    ],
    child: const MaterialApp(
      home: AtlasScreen(),
    ),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;
  late InMemoryAuthTokenStorage authStorage;

  setUp(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    vaultStorage = InMemoryVaultStorage();
    authStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(vaultStorage);
  });

  tearDown(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
  });

  group('C2-D3: Weekly, ECG & Lab OCR Safe Recovery (Scenarios A–O)', () {
    // -------------------------------------------------------------------------
    // A & B & C: Weekly timeout during Step A -> Check status recovers with 0 new POSTs
    //            + Retry after completed Step A makes 0 new Step A POSTs
    //            + Step A complete while Step B/C async follow-ups continue
    // -------------------------------------------------------------------------
    testWidgets(
      'A, B, C: Weekly timeout persists pending op, recovers completed Step A with 0 extra POSTs, and shows Step B/C async follow-up notice',
      (tester) async {
        int runWeeklyPostCalls = 0;
        bool stepACompletedOnServer = false;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(
                patientId: 'pat_w_abc',
                cycleId: 'cycle_w_abc',
                isPrimaryCompleted: true,
                isWeeklyCompleted: stepACompletedOnServer,
                currentWeeklySprintId: stepACompletedOnServer ? 'sprint_cycle_w_abc_w1' : null,
                weeklySprintNumber: stepACompletedOnServer ? 1 : null,
                canStartNextSprint: !stepACompletedOnServer,
                nextSprintId: stepACompletedOnServer ? null : 'sprint_cycle_w_abc_w1',
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/reports/client') {
            final list = <Map<String, dynamic>>[
              ..._primaryReportsJson('cycle_w_abc'),
              if (stepACompletedOnServer)
                ..._weeklyReportsAsClientList(
                  cycleId: 'cycle_w_abc',
                  sprintId: 'sprint_cycle_w_abc_w1',
                  sprintNumber: 1,
                ),
            ];
            return http.Response(
              json.encode(list),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/run-weekly') {
            runWeeklyPostCalls++;
            throw TimeoutException('Client timed out while server Step A is still running');
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_w_abc'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;
        vault.updateSystemFolder('global', {'athena_welcomed': true});
        await vault.recordClientReports(
          cycleId: 'cycle_w_abc',
          reports: _primaryReportsJson('cycle_w_abc').map(ClientModelReportResponse.fromJson).toList(),
          expectedPatientId: 'pat_w_abc',
        );

        await tester.pumpWidget(_buildAtlasHarness(
          apiClient: apiClient,
          authManager: authManager,
          vaultService: vault,
        ));
        await tester.pumpAndSettle();

        // A: Launch Weekly -> times out while Step A is still in-flight on server
        final atlasState = tester.state<AtlasScreenState>(find.byType(AtlasScreen));
        await atlasState.runWeeklyConsiliumForTesting();
        await tester.pumpAndSettle();

        expect(runWeeklyPostCalls, equals(1));
        expect(vault.activeWeeklyOverallReport, isNull);
        expect(vault.pendingWeeklyOperation, isNotNull);
        expect(vault.pendingWeeklyOperation!.status, equals('uncertain_timeout'));
        expect(vault.pendingWeeklyOperation!.sprintId, equals('sprint_cycle_w_abc_w1'));
        expect(vault.pendingWeeklyOperation!.idempotencyKey, equals('atlas_weekly_cycle_w_abc_w1'));

        // Server now finishes Step A (while Step B/C remain queued asynchronously on server)
        stepACompletedOnServer = true;

        // B: User triggers retry / recovery -> pre-POST check finds Step A on server -> 0 new POSTs!
        await atlasState.runWeeklyConsiliumForTesting(targetSprintId: 'sprint_cycle_w_abc_w1');
        await tester.pumpAndSettle();

        expect(runWeeklyPostCalls, equals(1), reason: 'Must make 0 new Step A POST calls once Step A exists on server');
        expect(vault.activeWeeklyOverallReport, isNotNull);
        expect(vault.activeWeeklySprintId, equals('sprint_cycle_w_abc_w1'));
        expect(vault.pendingWeeklyOperation, isNull);

        // C: Open Vault dialog -> verify Step A report + honest Step B/C async follow-up notice
        await tester.tap(find.byKey(const Key('consilium_status_ready')));
        await tester.pumpAndSettle();
        expect(find.textContaining('Weekly Step A synthesis for sprint_cycle_w_abc_w1'), findsOneWidget);
        expect(find.byKey(const Key('weekly_followups_notice')), findsOneWidget);
        expect(find.textContaining('Step B/C'), findsOneWidget);
      },
    );

    // -------------------------------------------------------------------------
    // D: Switching between weekly periods (W1 -> W2) and medical cycles (Cycle 1 -> Neo Cycle 2)
    // -------------------------------------------------------------------------
    test(
      'D: Switching weekly periods preserves W1 history without mixing W2; switching Cycle 1 -> Neo Cycle 2 clears stale active weekly',
      () async {
        final vault = VaultService(storage: vaultStorage);
        await vault.initFuture;
        await vault.setActivePatientId('pat_d');

        // Record Cycle 1 Primary + Weekly W1 + Weekly W2
        await vault.recordClientReports(
          cycleId: 'cycle_1',
          reports: _primaryReportsJson('cycle_1').map(ClientModelReportResponse.fromJson).toList(),
          expectedPatientId: 'pat_d',
        );
        final w1 = WeeklyConsiliumClientResponse.fromJson(_weeklyResponseJson(
          cycleId: 'cycle_1',
          sprintId: 'sprint_cycle_1_w1',
          sprintNumber: 1,
          summary: 'Week 1 summary',
        ));
        final w2 = WeeklyConsiliumClientResponse.fromJson(_weeklyResponseJson(
          cycleId: 'cycle_1',
          sprintId: 'sprint_cycle_1_w2',
          sprintNumber: 2,
          summary: 'Week 2 summary',
        ));

        expect(
          await vault.recordWeeklyClientReports(
            cycleId: w1.cycleId,
            sprintId: w1.sprintId,
            sprintNumber: w1.sprintNumber,
            reportDate: w1.reportDate,
            overallReport: w1.overallReport,
            systemReports: w1.systemReports,
            expectedPatientId: 'pat_d',
          ),
          isTrue,
        );
        expect(
          await vault.recordWeeklyClientReports(
            cycleId: w2.cycleId,
            sprintId: w2.sprintId,
            sprintNumber: w2.sprintNumber,
            reportDate: w2.reportDate,
            overallReport: w2.overallReport,
            systemReports: w2.systemReports,
            expectedPatientId: 'pat_d',
          ),
          isTrue,
        );

        expect(vault.activeWeeklySprintId, equals('sprint_cycle_1_w2'));
        expect(vault.activeWeeklyOverallReport!.content.summary, equals('Week 2 summary'));
        expect(vault.getHistoricalWeeklyConsilium('sprint_cycle_1_w1'), isNotNull);
        expect(vault.getWeeklyReportForSystem('cvs', sprintId: 'sprint_cycle_1_w1')!.sprintId, equals('sprint_cycle_1_w1'));
        expect(vault.getWeeklyReportForSystem('cvs', sprintId: 'sprint_cycle_1_w2')!.sprintId, equals('sprint_cycle_1_w2'));

        // Switch to Neo Cycle 2 -> Cycle 1 weekly must be archived and active weekly cleared!
        await vault.recordClientReports(
          cycleId: 'cycle_2_neo',
          reports: _primaryReportsJson('cycle_2_neo').map(ClientModelReportResponse.fromJson).toList(),
          expectedPatientId: 'pat_d',
        );

        expect(vault.consiliumCycleId, equals('cycle_2_neo'));
        expect(vault.activeWeeklyOverallReport, isNull);
        expect(vault.activeWeeklySprintId, isNull);
        // Historical W1 & W2 remain safely archived
        expect(vault.getHistoricalWeeklyConsilium('sprint_cycle_1_w1'), isNotNull);
        expect(vault.getHistoricalWeeklyConsilium('sprint_cycle_1_w2'), isNotNull);
      },
    );

    // -------------------------------------------------------------------------
    // E: Clean reinstall / empty local cache recovers weekly_user_overall_report with 0 POSTs
    // -------------------------------------------------------------------------
    testWidgets(
      'E: Clean reinstall with empty local cache recovers weekly_user_overall_report from GET /reports/client with 0 POST calls',
      (tester) async {
        int runWeeklyPosts = 0;
        int getReportsCalls = 0;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(
                patientId: 'pat_reinstall',
                cycleId: 'cycle_reinstall',
                isPrimaryCompleted: true,
                isWeeklyCompleted: true,
                currentWeeklySprintId: 'sprint_cycle_reinstall_w2',
                weeklySprintNumber: 2,
                canStartNextSprint: false,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/reports/client') {
            getReportsCalls++;
            return http.Response(
              json.encode([
                ..._primaryReportsJson('cycle_reinstall'),
                ..._weeklyReportsAsClientList(
                  cycleId: 'cycle_reinstall',
                  sprintId: 'sprint_cycle_reinstall_w1',
                  sprintNumber: 1,
                  summary: 'Recovered W1 report',
                ),
                ..._weeklyReportsAsClientList(
                  cycleId: 'cycle_reinstall',
                  sprintId: 'sprint_cycle_reinstall_w2',
                  sprintNumber: 2,
                  summary: 'Recovered W2 report after reinstall',
                ),
              ]),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/run-weekly') {
            runWeeklyPosts++;
            return http.Response('Should not be called', 500);
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_reinstall'), status: AuthSessionStatus.authenticated);

        // Fresh completely empty Vault simulating clean app reinstall
        final freshVault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await freshVault.initFuture;
        expect(freshVault.activeWeeklyOverallReport, isNull);
        expect(freshVault.isConsiliumCompleted, isFalse);

        await tester.pumpWidget(_buildAtlasHarness(
          apiClient: apiClient,
          authManager: authManager,
          vaultService: freshVault,
        ));
        await tester.pumpAndSettle();

        expect(runWeeklyPosts, equals(0));
        expect(getReportsCalls, greaterThanOrEqualTo(1));
        expect(freshVault.isConsiliumCompleted, isTrue);
        expect(freshVault.cachedOverallReport!.reportType, equals('user_overall_report'));
        // Primary system reports MUST NOT be overwritten by weekly system reports
        expect(freshVault.getClientReportForSystem('cvs')!.sprintId, isNull);
        // Weekly overall & all 8 weekly system reports MUST be restored automatically
        expect(freshVault.isWeeklyConsiliumCompleted, isTrue);
        expect(freshVault.activeWeeklySprintId, equals('sprint_cycle_reinstall_w2'));
        expect(freshVault.activeWeeklySprintNumber, equals(2));
        expect(
          freshVault.activeWeeklyOverallReport!.content.summary,
          equals('Recovered W2 report after reinstall'),
        );
        expect(freshVault.getHistoricalWeeklyConsilium('sprint_cycle_reinstall_w1'), isNotNull);
      },
    );

    // -------------------------------------------------------------------------
    // F, G, H: ECG timeout -> uncertain state, 0 auto-POST ->
    //          H: status unknown (404 or stale version) -> 0 blind retry POSTs ->
    //          G: once newer ECG version appears -> recovers via GET latest with 0 new POSTs
    // -------------------------------------------------------------------------
    testWidgets(
      'F, G, H: ECG timeout enters uncertain state with 0 auto-POST; stale/404 stays unknown; newer version recovers via GET latest with 0 extra POSTs',
      (tester) async {
        int ecgPostCalls = 0;
        int ecgLatestGetCalls = 0;
        int serverLatestVersion = 1; // Pre-existing v1 BEFORE new upload!

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(
                patientId: 'pat_ecg',
                cycleId: 'cycle_ecg_1',
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/ecg') {
            ecgPostCalls++;
            throw TimeoutException('ECG upload timed out while server Vision is processing');
          }
          if (request.url.path == '/api/v1/client/cascade/ecg/latest') {
            ecgLatestGetCalls++;
            if (serverLatestVersion == 0) {
              return http.Response('{"detail":"No ECG"}', 404, headers: {'content-type': 'application/json'});
            }
            return http.Response(
              json.encode(_ecgJson(cycleId: 'cycle_ecg_1', intakeVersion: serverLatestVersion)),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_ecg'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;
        // Pre-existing v1 ECG in cycle_ecg_1 BEFORE user uploads new ECG
        await vault.recordClientReports(
          cycleId: 'cycle_ecg_1',
          reports: _primaryReportsJson('cycle_ecg_1').map(ClientModelReportResponse.fromJson).toList(),
          expectedPatientId: 'pat_ecg',
        );
        await vault.recordEcgIntake(
          response: EcgVisionIntakeClientResponse.fromJson(_ecgJson(cycleId: 'cycle_ecg_1', intakeVersion: 1)),
          localFilename: 'old_ecg_v1.jpg',
          expectedPatientId: 'pat_ecg',
        );

        final newEcgFile = XFile.fromData(_validJpegBytes, name: 'new_ecg_v2.jpg', path: 'new_ecg_v2.jpg');

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialEcgFile: newEcgFile,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // F: Timeout -> 0 automatic retry POSTs, pending op persisted with baseline v1 (and NO raw image bytes)
        expect(ecgPostCalls, equals(1));
        expect(find.byKey(const Key('ecg_check_status_btn')), findsOneWidget);
        expect(vault.pendingEcgOperation, isNotNull);
        expect(vault.pendingEcgOperation!.baselineIntakeVersion, equals(1));
        expect(vault.pendingEcgOperation!.status, equals('uncertain_timeout'));

        // H1: Server still only has old v1 -> Check Server Status MUST NOT treat old v1 as new upload!
        await tester.tap(find.byKey(const Key('ecg_check_status_btn')));
        await tester.pumpAndSettle();
        expect(ecgLatestGetCalls, equals(1));
        expect(ecgPostCalls, equals(1), reason: 'No blind retry POST on unknown status');
        expect(find.textContaining('No newer ECG version found'), findsOneWidget);
        expect(vault.pendingEcgOperation, isNotNull);

        // H2: Server returns 404 -> still stays unknown, 0 blind POSTs
        serverLatestVersion = 0;
        await tester.tap(find.byKey(const Key('ecg_check_status_btn')));
        await tester.pumpAndSettle();
        expect(ecgPostCalls, equals(1));
        expect(find.textContaining('No completed ECG found on server yet'), findsOneWidget);

        // G: Server finishes Vision ECG -> v2 now available -> Check Server Status recovers with 0 new POSTs!
        serverLatestVersion = 2;
        await tester.tap(find.byKey(const Key('ecg_check_status_btn')));
        await tester.pumpAndSettle();
        expect(ecgPostCalls, equals(1), reason: 'Recovery must NOT send a duplicate ECG POST');
        expect(find.textContaining('ECG recorded on server (v2) ✓'), findsOneWidget);
        expect(vault.pendingEcgOperation, isNull);
        expect(vault.latestEcgRecord!['intake_version'], equals(2));
      },
    );

    // -------------------------------------------------------------------------
    // I & K: Lab OCR timeout during PDF upload -> scheduling-status has_pending_ocr blocks blind retry ->
    //        K: existing LabLedger is NEVER accepted as proof of new upload ->
    //        I: when ledger_version advances above baseline, recovers with 0 duplicate OCR POSTs
    // -------------------------------------------------------------------------
    testWidgets(
      'I, K: Lab OCR PDF timeout detects server in-flight OCR, refuses to accept pre-existing LabLedger as proof, and recovers when ledger advances with 0 extra POSTs',
      (tester) async {
        int ocrPostCalls = 0;
        bool serverHasPendingOcr = true;
        int serverLedgerVersion = 1;
        List<Map<String, dynamic>> serverObservations = [
          _labObs(observationId: 'obs_existing_1', markerKey: 'glucose', displayName: 'Glucose', value: 5.1),
        ];

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(patientId: 'pat_lab_ik', cycleId: 'cycle_lab_1')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            ocrPostCalls++;
            throw TimeoutException('PDF OCR timed out on client');
          }
          if (request.url.path == '/api/v1/client/cascade/labs/scheduling-status') {
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_lab_1',
                'has_pending_task': false,
                'is_ready_for_revision': false,
                'has_pending_ocr': serverHasPendingOcr,
                'accumulated_changes_count': 0,
                'unread_documents_count': serverHasPendingOcr ? 1 : 0,
                'evaluation_status': 'pending',
                'readiness_reason': serverHasPendingOcr ? 'OCR in progress' : 'Done',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/labs/state') {
            return http.Response(
              json.encode(_labLedgerJson(
                cycleId: 'cycle_lab_1',
                ledgerVersion: serverLedgerVersion,
                observations: serverObservations,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_lab_ik'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;
        // Pre-existing LabLedger v1 BEFORE the new PDF upload
        vault.updateLabLedgerSnapshot(
          LabLedgerStateResponse.fromJson(_labLedgerJson(
            cycleId: 'cycle_lab_1',
            ledgerVersion: 1,
            observations: serverObservations,
          )),
          expectedPatientId: 'pat_lab_ik',
        );

        final pdfFile = XFile.fromData(
          _validPdfBytes,
          name: 'new_panel.pdf',
          path: 'new_panel.pdf',
          mimeType: 'application/pdf',
        );

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialFiles: [pdfFile],
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // Launch PDF upload -> times out
        await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Upload'));
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(1));
        expect(find.textContaining('Upload timed out'), findsOneWidget);
        expect(find.byKey(const Key('labs_check_ocr_status_btn')), findsOneWidget);
        expect(vault.pendingLabOcrOperation, isNotNull);
        expect(vault.pendingLabOcrOperation!.baselineKnown, isTrue);
        expect(vault.pendingLabOcrOperation!.baselineLedgerVersion, equals(1));

        // I1: Check status while server still has has_pending_ocr=true -> Retry Upload MUST be hidden!
        await tester.ensureVisible(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.tap(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(1));
        expect(find.textContaining('Server Vision OCR is still processing'), findsOneWidget);
        expect(find.text('Retry Upload'), findsNothing, reason: 'Must block blind re-upload while server OCR is running');

        // K: Server has_pending_ocr=false, BUT LabLedger is STILL v1 (pre-existing) -> MUST NOT claim success!
        serverHasPendingOcr = false;
        await tester.ensureVisible(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.tap(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(1));
        expect(find.textContaining('could not be confirmed by server'), findsOneWidget);
        expect(vault.pendingLabOcrOperation, isNotNull);
        expect(find.text('new_panel.pdf'), findsAtLeastNWidgets(1), reason: 'Selected PDF queue must be preserved');

        // I2: Now server finishes and advances ledger to v2 with a new observation -> recovers with 0 extra POSTs!
        serverLedgerVersion = 2;
        serverObservations = [
          ...serverObservations,
          _labObs(observationId: 'obs_new_pdf_2', markerKey: 'ferritin', displayName: 'Ferritin', value: 88.0, unit: 'ng/mL'),
        ];
        await tester.ensureVisible(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.tap(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.pumpAndSettle();

        expect(ocrPostCalls, equals(1), reason: 'Recovery must NOT trigger a duplicate OCR POST');
        expect(find.textContaining('Server LabLedger synchronized (v2, +1 new observation(s))'), findsOneWidget);
        expect(vault.pendingLabOcrOperation, isNull);
        expect(vault.activeLabMarkers.containsKey('ferritin'), isTrue);
      },
    );

    // -------------------------------------------------------------------------
    // J: Multi-upload (PDF + JPEG) partial success: confirmed written, unconfirmed flagged, MIME preserved
    // -------------------------------------------------------------------------
    testWidgets(
      'J: Multi-upload PDF + JPEG preserves MIME types and handles partial success (confirmed + unconfirmed markers)',
      (tester) async {
        String? capturedBody;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            capturedBody = utf8.decode(request.bodyBytes, allowMalformed: true);
            return http.Response(
              json.encode({
                'cycle_id': 'cycle_partial',
                'status': 'processed',
                'ledger_version': 2,
                'extracted_count': 2,
                'requires_verification_count': 1,
                'has_unreviewed_lab_changes': true,
                'document_metadata': {'lab_name': 'CityLab', 'sample_date': '2026-11-18'},
                'markers': [
                  {
                    'marker_key': 'glucose',
                    'original_name': 'Glucose',
                    'raw_value': '5.4',
                    'numeric_value': 5.4,
                    'unit': 'mmol/L',
                    'requires_user_verification': false,
                  },
                  {
                    'marker_key': 'tsh',
                    'original_name': 'TSH (blurred)',
                    'raw_value': '2.?',
                    'unit': 'mIU/L',
                    'is_uncertain': true,
                    'requires_user_verification': true,
                  },
                ],
                'confirmed_markers': [
                  {
                    'marker_key': 'glucose',
                    'original_name': 'Glucose',
                    'raw_value': '5.4',
                    'numeric_value': 5.4,
                    'unit': 'mmol/L',
                    'requires_user_verification': false,
                  },
                ],
                'unconfirmed_markers': [
                  {
                    'marker_key': 'tsh',
                    'original_name': 'TSH (blurred)',
                    'raw_value': '2.?',
                    'unit': 'mIU/L',
                    'is_uncertain': true,
                    'requires_user_verification': true,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/labs/state') {
            return http.Response(
              json.encode(_labLedgerJson(
                cycleId: 'cycle_partial',
                ledgerVersion: 2,
                observations: [
                  _labObs(observationId: 'obs_conf_1', markerKey: 'glucose', displayName: 'Glucose', value: 5.4),
                ],
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_partial'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;

        final files = [
          XFile.fromData(_validPdfBytes, name: 'panel.pdf', path: 'panel.pdf', mimeType: 'application/pdf'),
          XFile.fromData(_validJpegBytes, name: 'scan.jpg', path: 'scan.jpg', mimeType: 'image/jpeg'),
        ];

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialFiles: files,
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Upload'));
        await tester.pumpAndSettle();

        // Exact MIME preservation
        expect(capturedBody, contains('content-type: application/pdf'));
        expect(capturedBody, contains('content-type: image/jpeg'));
        // Partial success dialog & Vault confirmation
        expect(find.text('Processed with Notices'), findsOneWidget);
        expect(find.textContaining('Confirmed indicators: 1'), findsOneWidget);
        expect(find.textContaining('Requires Verification (1)'), findsOneWidget);
        expect(vault.activeLabMarkers.containsKey('glucose'), isTrue);
        expect(vault.activeLabMarkers.containsKey('tsh'), isFalse);
        expect(vault.pendingLabOcrOperation, isNull);
      },
    );

    // -------------------------------------------------------------------------
    // L: Patient A -> Patient B switch during in-flight Weekly, ECG, and Lab OCR
    // -------------------------------------------------------------------------
    testWidgets(
      'L: Patient A -> Patient B switch during in-flight ECG and Lab OCR discards late Patient A responses',
      (tester) async {
        final ecgCompleter = Completer<http.Response>();
        final labCompleter = Completer<http.Response>();

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/ecg') {
            return ecgCompleter.future;
          }
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            return labCompleter.future;
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_A'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;

        // 1. ECG in-flight for Patient A
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialEcgFile: XFile.fromData(_validJpegBytes, name: 'patA_ecg.jpg', path: 'patA_ecg.jpg'),
              ),
            ),
          ),
        );
        await tester.pump();

        // Switch to Patient B while ECG POST is in-flight!
        authManager.setSessionForTesting(_buildSession('pat_B'), status: AuthSessionStatus.authenticated);
        await vault.setActivePatientId('pat_B');

        ecgCompleter.complete(http.Response(
          json.encode(_ecgJson(cycleId: 'cycle_A', intakeVersion: 3)),
          200,
          headers: {'content-type': 'application/json'},
        ));
        await tester.pumpAndSettle();

        expect(vault.activePatientId, equals('pat_B'));
        expect(vault.latestEcgRecord, isNull, reason: 'Patient B Vault must NOT receive Patient A late ECG');
        expect(vault.pendingEcgOperation, isNull);

        // 2. Lab OCR in-flight for Patient B -> switch back to Patient A
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialFiles: [
                  XFile.fromData(_validPdfBytes, name: 'patB_labs.pdf', path: 'patB_labs.pdf', mimeType: 'application/pdf'),
                ],
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Upload'));
        await tester.pump();

        // Switch back to Patient A while Lab OCR is in-flight
        authManager.setSessionForTesting(_buildSession('pat_A'), status: AuthSessionStatus.authenticated);
        await vault.setActivePatientId('pat_A');

        labCompleter.complete(http.Response(
          json.encode({
            'cycle_id': 'cycle_B',
            'status': 'processed',
            'ledger_version': 5,
            'extracted_count': 1,
            'requires_verification_count': 0,
            'has_unreviewed_lab_changes': true,
            'document_metadata': {'lab_name': 'PatB Lab'},
            'markers': [],
            'confirmed_markers': [],
            'unconfirmed_markers': [],
          }),
          200,
          headers: {'content-type': 'application/json'},
        ));
        await tester.pumpAndSettle();

        expect(vault.activePatientId, equals('pat_A'));
        expect(vault.cachedLabLedgerState, isNull, reason: 'Patient A Vault must NOT receive Patient B late Lab OCR');
      },
    );

    // -------------------------------------------------------------------------
    // M: Cycle 1 -> Neo Cycle 2 during recovery (Weekly, ECG, Lab OCR)
    // -------------------------------------------------------------------------
    testWidgets(
      'M: Cycle 1 -> Neo Cycle 2 transition rejects Cycle 1 results during ECG and Lab OCR recovery',
      (tester) async {
        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(
                patientId: 'pat_neo_m',
                cycleId: 'cycle_2_neo',
                isNeo: true,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/ecg/latest') {
            return http.Response(
              json.encode(_ecgJson(cycleId: 'cycle_1', intakeVersion: 5)),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/labs/state') {
            return http.Response(
              json.encode(_labLedgerJson(
                cycleId: 'cycle_1',
                ledgerVersion: 9,
                observations: [
                  _labObs(observationId: 'obs_c1', markerKey: 'glucose', displayName: 'Glucose', value: 6.1),
                ],
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_neo_m'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;
        // Pending ops were created for cycle_1, now server transitioned to cycle_2_neo
        await vault.savePendingEcgOperation(
          const PendingEcgOperation(
            patientId: 'pat_neo_m',
            cycleId: 'cycle_1',
            operationId: 'op_ecg_c1',
            fileSha256: 'abc123',
            filename: 'c1_ecg.jpg',
            baselineIntakeVersion: 0,
            status: 'uncertain_timeout',
            startedAtUtc: '2026-11-18T08:00:00Z',
            updatedAtUtc: '2026-11-18T08:01:00Z',
          ),
          expectedPatientId: 'pat_neo_m',
        );
        await vault.savePendingLabOcrOperation(
          const PendingLabOcrOperation(
            patientId: 'pat_neo_m',
            cycleId: 'cycle_1',
            operationId: 'op_lab_c1',
            batchFingerprint: 'fp_c1',
            filenames: ['c1.pdf'],
            fileCount: 1,
            baselineKnown: true,
            baselineLedgerVersion: 0,
            baselineObservationIds: [],
            status: 'uncertain_timeout',
            startedAtUtc: '2026-11-18T08:00:00Z',
            updatedAtUtc: '2026-11-18T08:01:00Z',
          ),
          expectedPatientId: 'pat_neo_m',
        );

        // Check ECG status -> rejects cycle transition cycle_1 -> cycle_2_neo
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(apiClient: apiClient, authSessionManager: authManager),
            ),
          ),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('ecg_check_status_btn')));
        await tester.pumpAndSettle();

        expect(find.textContaining('Active medical cycle changed'), findsOneWidget);
        expect(vault.latestEcgRecord, isNull);

        // Check Lab OCR status -> rejects cycle transition cycle_1 -> cycle_2_neo
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(apiClient: apiClient, authSessionManager: authManager),
            ),
          ),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('labs_check_ocr_status_btn')));
        await tester.pumpAndSettle();

        expect(find.textContaining('Active medical cycle changed'), findsOneWidget);
        expect(vault.cachedLabLedgerState, isNull);
      },
    );

    // -------------------------------------------------------------------------
    // N: Ten (10) rapid repeated taps on Weekly, ECG, and Lab OCR -> strictly 1 POST each
    // -------------------------------------------------------------------------
    testWidgets(
      'N: Ten rapid taps on Weekly, ECG, and Lab OCR trigger strictly 1 POST each',
      (tester) async {
        int weeklyPosts = 0;
        int ecgPosts = 0;
        int labPosts = 0;
        final weeklyCompleter = Completer<http.Response>();
        final ecgCompleter = Completer<http.Response>();
        final labCompleter = Completer<http.Response>();

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(
                patientId: 'pat_tap10',
                cycleId: 'cycle_tap10',
                canStartNextSprint: true,
                nextSprintId: 'sprint_cycle_tap10_w1',
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/reports/client') {
            return http.Response(
              json.encode(_primaryReportsJson('cycle_tap10')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/run-weekly') {
            weeklyPosts++;
            return weeklyCompleter.future;
          }
          if (request.url.path == '/api/v1/client/cascade/intake/ecg') {
            ecgPosts++;
            return ecgCompleter.future;
          }
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            labPosts++;
            return labCompleter.future;
          }
          if (request.url.path == '/api/v1/client/labs/state') {
            return http.Response(
              json.encode(_labLedgerJson(cycleId: 'cycle_tap10', ledgerVersion: 1, observations: [])),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_tap10'), status: AuthSessionStatus.authenticated);

        final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault.initFuture;
        vault.updateSystemFolder('global', {'athena_welcomed': true});
        await vault.recordClientReports(
          cycleId: 'cycle_tap10',
          reports: _primaryReportsJson('cycle_tap10').map(ClientModelReportResponse.fromJson).toList(),
          expectedPatientId: 'pat_tap10',
        );

        // 1. 10 rapid Weekly invocations
        await tester.pumpWidget(_buildAtlasHarness(
          apiClient: apiClient,
          authManager: authManager,
          vaultService: vault,
        ));
        await tester.pumpAndSettle();
        final atlasState = tester.state<AtlasScreenState>(find.byType(AtlasScreen));
        final weeklyFutures = List.generate(10, (_) => atlasState.runWeeklyConsiliumForTesting());
        await tester.pump();
        weeklyCompleter.complete(http.Response(
          json.encode(_weeklyResponseJson(
            cycleId: 'cycle_tap10',
            sprintId: 'sprint_cycle_tap10_w1',
            sprintNumber: 1,
          )),
          200,
          headers: {'content-type': 'application/json'},
        ));
        await Future.wait(weeklyFutures);
        await tester.pumpAndSettle();
        expect(weeklyPosts, equals(1));

        // 2. 10 rapid ECG invocations (via Retry button after initial timeout -> or in-flight check)
        // Here initialEcgFile launches immediately; verify tapping Check/Retry/Upload 10 times does not duplicate
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialEcgFile: XFile.fromData(_validJpegBytes, name: 'tap10.jpg', path: 'tap10.jpg'),
              ),
            ),
          ),
        );
        await tester.pump();
        final ecgState = tester.state<SmartWatchImportScreenState>(find.byType(SmartWatchImportScreen));
        for (int i = 0; i < 10; i++) {
          unawaited(ecgState.checkEcgStatusFromServerForTesting());
        }
        ecgCompleter.complete(http.Response(
          json.encode(_ecgJson(cycleId: 'cycle_tap10', intakeVersion: 1)),
          200,
          headers: {'content-type': 'application/json'},
        ));
        await tester.pumpAndSettle();
        expect(ecgPosts, equals(1));

        // 3. 10 rapid taps on Lab OCR Analyze button -> only 1 dialog & 1 POST!
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                initialFiles: [
                  XFile.fromData(_validPdfBytes, name: 'tap10.pdf', path: 'tap10.pdf', mimeType: 'application/pdf'),
                ],
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        final analyzeBtn = find.byKey(const Key('labs_analyze_button'));
        await tester.ensureVisible(analyzeBtn);
        for (int i = 0; i < 10; i++) {
          await tester.tap(analyzeBtn, warnIfMissed: false);
        }
        await tester.pumpAndSettle();
        // Exactly 1 confirmation dialog is open
        expect(find.text('Confirm Upload'), findsOneWidget);
        await tester.tap(find.text('Upload'));
        await tester.pump();

        labCompleter.complete(http.Response(
          json.encode({
            'cycle_id': 'cycle_tap10',
            'status': 'processed',
            'ledger_version': 1,
            'extracted_count': 0,
            'requires_verification_count': 0,
            'has_unreviewed_lab_changes': false,
            'document_metadata': {},
            'markers': [],
            'confirmed_markers': [],
            'unconfirmed_markers': [],
          }),
          200,
          headers: {'content-type': 'application/json'},
        ));
        await tester.pumpAndSettle();
        expect(labPosts, equals(1));
      },
    );

    // -------------------------------------------------------------------------
    // O: Flutter restart with unfinished Weekly, ECG, Lab OCR operations in encrypted Vault
    // -------------------------------------------------------------------------
    testWidgets(
      'O: App restart restores unfinished Weekly, ECG, and Lab OCR pending metadata from encrypted Vault with 0 raw bytes and 0 auto-POSTs',
      (tester) async {
        int weeklyPosts = 0;
        int ecgPosts = 0;
        int labPosts = 0;

        // Session 1: Save unfinished pending operations into encrypted Vault
        final vault1 = VaultService(storage: vaultStorage);
        await vault1.initFuture;
        await vault1.setActivePatientId('pat_restart');
        await vault1.recordClientReports(
          cycleId: 'cycle_restart',
          reports: _primaryReportsJson('cycle_restart').map(ClientModelReportResponse.fromJson).toList(),
          expectedPatientId: 'pat_restart',
        );
        await vault1.savePendingWeeklyOperation(
          const PendingWeeklyOperation(
            patientId: 'pat_restart',
            cycleId: 'cycle_restart',
            sprintId: 'sprint_cycle_restart_w1',
            sprintNumber: 1,
            idempotencyKey: 'atlas_weekly_cycle_restart_w1',
            status: 'uncertain_timeout',
            startedAtUtc: '2026-11-18T09:00:00Z',
            updatedAtUtc: '2026-11-18T09:01:00Z',
          ),
          expectedPatientId: 'pat_restart',
        );
        await vault1.savePendingEcgOperation(
          const PendingEcgOperation(
            patientId: 'pat_restart',
            cycleId: 'cycle_restart',
            operationId: 'op_ecg_restart',
            fileSha256: 'deadbeef1234',
            filename: 'ecg_restart.jpg',
            baselineIntakeVersion: 0,
            status: 'uncertain_timeout',
            startedAtUtc: '2026-11-18T09:00:00Z',
            updatedAtUtc: '2026-11-18T09:01:00Z',
          ),
          expectedPatientId: 'pat_restart',
        );
        await vault1.savePendingLabOcrOperation(
          const PendingLabOcrOperation(
            patientId: 'pat_restart',
            cycleId: 'cycle_restart',
            operationId: 'op_lab_restart',
            batchFingerprint: 'cafebabe5678',
            filenames: ['lab_restart.pdf'],
            fileCount: 1,
            baselineKnown: true,
            baselineLedgerVersion: 0,
            baselineObservationIds: [],
            status: 'uncertain_timeout',
            startedAtUtc: '2026-11-18T09:00:00Z',
            updatedAtUtc: '2026-11-18T09:01:00Z',
          ),
          expectedPatientId: 'pat_restart',
        );
        vault1.dispose();

        // Verify raw PDF/JPEG bytes are NOT stored in persisted storage
        final storedPatientMap = await vaultStorage.loadPatientVault('pat_restart');
        final allStoredRaw = json.encode(storedPatientMap);
        expect(allStoredRaw.contains('%PDF-1.4'), isFalse);

        // Session 2 (cold restart): new VaultService instance reading from same encrypted storage
        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode(_cascadeStatusJson(
                patientId: 'pat_restart',
                cycleId: 'cycle_restart',
                isPrimaryCompleted: true,
                isWeeklyCompleted: true,
                currentWeeklySprintId: 'sprint_cycle_restart_w1',
                weeklySprintNumber: 1,
                canStartNextSprint: false,
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/reports/client') {
            return http.Response(
              json.encode([
                ..._primaryReportsJson('cycle_restart'),
                ..._weeklyReportsAsClientList(
                  cycleId: 'cycle_restart',
                  sprintId: 'sprint_cycle_restart_w1',
                  sprintNumber: 1,
                  summary: 'Recovered after restart',
                ),
              ]),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/run-weekly') {
            weeklyPosts++;
            return http.Response('No auto POST', 500);
          }
          if (request.url.path == '/api/v1/client/cascade/intake/ecg') {
            ecgPosts++;
            return http.Response('No auto POST', 500);
          }
          if (request.url.path == '/api/v1/client/cascade/intake/labs') {
            labPosts++;
            return http.Response('No auto POST', 500);
          }
          return http.Response('Not found', 404);
        });

        final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
        final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
        authManager.setSessionForTesting(_buildSession('pat_restart'), status: AuthSessionStatus.authenticated);

        final vault2 = VaultService(storage: vaultStorage, authSessionManager: authManager);
        await vault2.initFuture;

        // Pending metadata restored cleanly from encrypted Vault!
        expect(vault2.pendingWeeklyOperation, isNotNull);
        expect(vault2.pendingWeeklyOperation!.idempotencyKey, equals('atlas_weekly_cycle_restart_w1'));
        expect(vault2.pendingEcgOperation, isNotNull);
        expect(vault2.pendingEcgOperation!.filename, equals('ecg_restart.jpg'));
        expect(vault2.pendingLabOcrOperation, isNotNull);
        expect(vault2.pendingLabOcrOperation!.filenames, equals(['lab_restart.pdf']));

        // 1. Mount AtlasScreen -> automatically recovers completed Weekly via GET /reports/client with 0 POSTs!
        await tester.pumpWidget(_buildAtlasHarness(
          apiClient: apiClient,
          authManager: authManager,
          vaultService: vault2,
        ));
        await tester.pumpAndSettle();

        expect(weeklyPosts, equals(0));
        expect(vault2.activeWeeklySprintId, equals('sprint_cycle_restart_w1'));
        expect(vault2.pendingWeeklyOperation, isNull);

        // 2. Mount SmartWatchImportScreen -> restores pending ECG banner, 0 auto-POSTs, no blind Retry Upload
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault2),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: SmartWatchImportScreen(apiClient: apiClient, authSessionManager: authManager),
            ),
          ),
        );
        await tester.pumpAndSettle();

        expect(ecgPosts, equals(0));
        expect(find.byKey(const Key('ecg_check_status_btn')), findsOneWidget);
        expect(find.text('Retry Upload'), findsNothing);

        // 3. Mount UploadAnalysisScreen -> restores pending Lab OCR banner, 0 auto-POSTs, no blind Retry Upload
        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault2),
              ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              home: UploadAnalysisScreen(apiClient: apiClient, authSessionManager: authManager),
            ),
          ),
        );
        await tester.pumpAndSettle();

        expect(labPosts, equals(0));
        expect(find.byKey(const Key('labs_check_ocr_status_btn')), findsOneWidget);
        expect(find.text('Retry Upload'), findsNothing);
      },
    );
  });
}
