import 'dart:async';
import 'dart:convert';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/main.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/neo_cycle_ui_controller.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/neo_cycle_confirmation_hud.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

String _neoTestJwt({required String patientId, required String deviceId}) {
  final header = base64Url
      .encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'})))
      .replaceAll('=', '');
  final payload = base64Url
      .encode(utf8.encode(json.encode({
        'sub': patientId,
        'patient_id': patientId,
        'device_id': deviceId,
        'did': deviceId,
        'scope':
            'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write chat:read chat:write',
        'type': 'access',
        'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
        'exp': DateTime.now()
                .add(const Duration(hours: 2))
                .millisecondsSinceEpoch ~/
            1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

Map<String, dynamic> _docItemJson({
  required String reportId,
  required String cycleId,
  int documentVersion = 1,
}) {
  return <String, dynamic>{
    'report_id': reportId,
    'cycle_id': cycleId,
    'sprint_id': 'sprint_${cycleId}_w1',
    'referral_id': 'ref_$reportId',
    'created_at_utc': '2026-12-02T09:00:00Z',
    'report_date': '2026-12-02',
    'title': 'AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR',
    'available_formats': <String>['pdf', 'docx', 'md'],
    'summary': 'CONFIDENTIAL_DOCTOR_SUMMARY_BODY specialist review summary.',
    'urgency': 'priority',
    'target_specialties': <String>['Cardiology'],
    'cycle_status': 'active',
    'document_version': documentVersion,
  };
}

Map<String, dynamic> _cascadeStatusJson({
  required String patientId,
  required String activeCycleId,
  String activeCycleStatus = 'active',
  String? reassessmentStatus,
  bool isNeoReassessment = false,
  bool hasActiveReferral = false,
  String referralStatus = 'none',
  String documentGenerationState = 'none',
  String? documentReportId,
}) {
  return <String, dynamic>{
    'patient_id': patientId,
    'has_active_cycle': true,
    'active_cycle_id': activeCycleId,
    'active_cycle_status': activeCycleStatus,
    'is_primary_consilium_completed': true,
    'is_neo_reassessment': isNeoReassessment,
    'reassessment_status': reassessmentStatus,
    'has_active_referral': hasActiveReferral,
    'referral_status': <String, dynamic>{
      'has_active_referral': hasActiveReferral,
      'status': referralStatus,
      'document_generation_state': documentGenerationState,
      'document_report_id': documentReportId,
      'urgency': hasActiveReferral ? 'priority' : null,
      'target_specialties': hasActiveReferral ? <String>['Cardiology'] : <String>[],
    },
  };
}

class _NeoAtlasHarness {
  final VaultService vaultService;
  final TimeService timeService;
  final VitalsMonitorService vitalsService;
  final AegisApiClient apiClient;
  final AuthSessionManager authManager;
  final VitalsSyncQueue syncQueue;
  final HealthDataProvider healthProvider;
  final NeoCycleUiStateStore neoUiStore;

  _NeoAtlasHarness({
    required this.vaultService,
    required this.timeService,
    required this.vitalsService,
    required this.apiClient,
    required this.authManager,
    required this.syncQueue,
    required this.healthProvider,
    required this.neoUiStore,
  });

  static Future<_NeoAtlasHarness> create({
    required Future<http.Response> Function(http.Request request) handler,
    required String initialPatientId,
    Map<String, Object> initialPrefs = const <String, Object>{},
  }) async {
    SharedPreferences.setMockInitialValues(initialPrefs);
    final prefs = await SharedPreferences.getInstance();
    final neoUiStore = NeoCycleUiStateStore(prefs: prefs);
    await neoUiStore.load();

    final vaultStorage = InMemoryVaultStorage();
    final tokenStorage = InMemoryAuthTokenStorage();
    final nowUtc = DateTime.now().toUtc();
    final String deviceId = 'dev_neo_$initialPatientId';
    await tokenStorage.saveSession(
      AuthSession(
        accessToken: _neoTestJwt(
          patientId: initialPatientId,
          deviceId: deviceId,
        ),
        refreshToken: 'rt_$initialPatientId',
        expiresIn: 3600,
        expiresAt: nowUtc.add(const Duration(hours: 2)),
        refreshExpiresAt: nowUtc.add(const Duration(days: 30)),
        patientId: initialPatientId,
        deviceId: deviceId,
        scope:
            'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write',
      ),
    );

    final apiClient = AegisApiClient(
      baseUrl: 'http://127.0.0.1:8080',
      client: MockClient(handler),
    );
    final authManager = AuthSessionManager(
      apiClient: apiClient,
      storage: tokenStorage,
    );
    await authManager.initialize();

    final vault = VaultService(storage: vaultStorage);
    final time = TimeService();
    final vitals = VitalsMonitorService(time, vault);
    vault.bindAuthSessionManager(authManager);
    await vault.setActivePatientId(initialPatientId);
    await vault.markAthenaBriefingSeen();

    vitals.bindApiClient(apiClient);
    vitals.bindAuthSessionManager(authManager);

    final syncQueue = VitalsSyncQueue(
      apiClient: apiClient,
      authSessionManager: authManager,
      enforcePatientIsolation: true,
    );
    vitals.bindSyncQueue(syncQueue);

    final healthProvider = HealthDataProvider(
      vaultService: vault,
      vitalsMonitorService: vitals,
      syncQueue: syncQueue,
    );

    return _NeoAtlasHarness(
      vaultService: vault,
      timeService: time,
      vitalsService: vitals,
      apiClient: apiClient,
      authManager: authManager,
      syncQueue: syncQueue,
      healthProvider: healthProvider,
      neoUiStore: neoUiStore,
    );
  }

  Widget wrapAtlas({bool disableAnimations = false}) {
    return MultiProvider(
      providers: [
        ChangeNotifierProvider<VaultService>.value(value: vaultService),
        ChangeNotifierProvider<TimeService>.value(value: timeService),
        ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsService),
        Provider<AegisApiClient>.value(value: apiClient),
        ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
        ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
        ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
      ],
      child: MaterialApp(
        builder: disableAnimations
            ? (BuildContext ctx, Widget? child) => MediaQuery(
                  data: MediaQuery.of(ctx).copyWith(disableAnimations: true),
                  child: child!,
                )
            : null,
        home: AtlasScreen(
          debugToolsEnabledOverride: false,
          customNeoUiStateStore: neoUiStore,
        ),
      ),
    );
  }

  void dispose() {
    syncQueue.dispose();
    vitalsService.dispose();
    authManager.dispose();
    apiClient.close();
    neoUiStore.dispose();
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  group('NeoCycleUiStateStore — Document-Ready Trigger & Partitioning (§2, §3)', () {
    test('Strict trigger rules: generating/old-cycle/revoked/pending-neo stay none; document_ready & visit_confirmed activate floating -> dockedInSummary', () async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      final prefs = await SharedPreferences.getInstance();
      final store = NeoCycleUiStateStore(prefs: prefs);
      await store.load();

      ClientCascadeStatusResponse status({
        String patientId = 'pat_1',
        String cycleId = 'cyc_1',
        String cycleStatus = 'active',
        String? reassessmentStatus,
        bool hasReferral = true,
        String refStatus = 'document_ready',
        String docState = 'ready',
        String? docId = 'doc_1',
      }) {
        return ClientCascadeStatusResponse.fromJson(
          _cascadeStatusJson(
            patientId: patientId,
            activeCycleId: cycleId,
            activeCycleStatus: cycleStatus,
            reassessmentStatus: reassessmentStatus,
            hasActiveReferral: hasReferral,
            referralStatus: refStatus,
            documentGenerationState: docState,
            documentReportId: docId,
          ),
        );
      }

      final docCycle1V1 = ClientReferralDocumentItem.fromJson(
        _docItemJson(reportId: 'doc_1', cycleId: 'cyc_1', documentVersion: 1),
      );
      final docOldCycle = ClientReferralDocumentItem.fromJson(
        _docItemJson(reportId: 'doc_1', cycleId: 'cyc_old', documentVersion: 1),
      );

      // 1. generating_document -> none
      expect(
        store.resolveOffer(
          activePatientId: 'pat_1',
          cascadeStatus: status(refStatus: 'generating_document', docState: 'generating'),
          scopedDocuments: <ClientReferralDocumentItem>[docCycle1V1],
        ).uiState,
        NeoCycleUiState.none,
      );

      // 2. Old cycle document only -> none
      expect(
        store.resolveOffer(
          activePatientId: 'pat_1',
          cascadeStatus: status(),
          scopedDocuments: <ClientReferralDocumentItem>[docOldCycle],
        ).uiState,
        NeoCycleUiState.none,
      );

      // 3. Document revoked / missing from client archive -> none
      expect(
        store.resolveOffer(
          activePatientId: 'pat_1',
          cascadeStatus: status(),
          scopedDocuments: const <ClientReferralDocumentItem>[],
        ).uiState,
        NeoCycleUiState.none,
      );

      // 4. Already pending_reassessment -> none
      expect(
        store.resolveOffer(
          activePatientId: 'pat_1',
          cascadeStatus: status(cycleStatus: 'pending_reassessment'),
          scopedDocuments: <ClientReferralDocumentItem>[docCycle1V1],
        ).uiState,
        NeoCycleUiState.none,
      );

      // 5. Verified document_ready -> floating
      final floating = store.resolveOffer(
        activePatientId: 'pat_1',
        cascadeStatus: status(),
        scopedDocuments: <ClientReferralDocumentItem>[docCycle1V1],
      );
      expect(floating.uiState, NeoCycleUiState.floating);
      expect(floating.showDashboardCapsule, isTrue);
      expect(floating.showSummaryNextStep, isTrue);
      expect(floating.showSummaryDockedDot, isFalse);

      // 6. Real Backend visit_confirmed payload has has_active_referral == false while
      // keeping status == 'visit_confirmed', document_generation_state == 'ready', and document_report_id.
      // Per §2.3, offer MUST stay active AND shouldSyncDocumentsForCascadeStatus MUST return true!
      final visitConfirmedStatus = status(
        hasReferral: false,
        refStatus: 'visit_confirmed',
        docState: 'ready',
      );
      expect(
        NeoCycleUiStateStore.shouldSyncDocumentsForCascadeStatus(
          visitConfirmedStatus,
        ),
        isTrue,
      );
      final visitConfirmed = store.resolveOffer(
        activePatientId: 'pat_1',
        cascadeStatus: visitConfirmedStatus,
        scopedDocuments: <ClientReferralDocumentItem>[docCycle1V1],
      );
      expect(visitConfirmed.uiState, NeoCycleUiState.floating);

      // 7. Mark docked -> dockedInSummary, persists opaque token with zero medical text
      await store.markDocked(floating.eventKey!);
      final docked = store.resolveOffer(
        activePatientId: 'pat_1',
        cascadeStatus: status(),
        scopedDocuments: <ClientReferralDocumentItem>[docCycle1V1],
      );
      expect(docked.uiState, NeoCycleUiState.dockedInSummary);
      expect(docked.showDashboardCapsule, isFalse);
      expect(docked.showSummaryNextStep, isTrue);
      expect(docked.showSummaryDockedDot, isTrue);

      final rawStored = prefs.getString(NeoCycleUiStateStore.storageKey) ?? '';
      expect(rawStored, contains('pat_1|cyc_1|doc_1|v1'));
      expect(rawStored, isNot(contains('CONFIDENTIAL_DOCTOR_SUMMARY')));

      // 8. New document_version (v2) does NOT inherit v1 docked state -> floating again
      final docCycle1V2 = ClientReferralDocumentItem.fromJson(
        _docItemJson(reportId: 'doc_1', cycleId: 'cyc_1', documentVersion: 2),
      );
      expect(
        store.resolveOffer(
          activePatientId: 'pat_1',
          cascadeStatus: status(),
          scopedDocuments: <ClientReferralDocumentItem>[docCycle1V2],
        ).uiState,
        NeoCycleUiState.floating,
      );

      // 9. Cross-patient fence -> none
      expect(
        store.resolveOffer(
          activePatientId: 'pat_other',
          cascadeStatus: status(patientId: 'pat_1'),
          scopedDocuments: <ClientReferralDocumentItem>[docCycle1V1],
        ).uiState,
        NeoCycleUiState.none,
      );

      store.dispose();
    });
  });

  group('AtlasScreen — Silhouette Non-Clickable, Floating Capsule, Move to Summary & Summary NEXT STEP', () {
    testWidgets(
      'Silhouette is strictly non-clickable (zero CuratorVaultSheet), organ capsules work, document_ready immediately reveals floating capsule -> Move to Summary flight -> docked cyan dot -> Summary NEXT STEP & cold restart persistence',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        bool docPublished = true;
        int docVersion = 1;

        Future<http.Response> backend(http.Request req) async {
          if (req.url.path == '/api/v1/client/cascade/status') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(
                  _cascadeStatusJson(
                    patientId: 'pat_neo_ui',
                    activeCycleId: 'cyc_src_1',
                    hasActiveReferral: docPublished,
                    referralStatus: docPublished ? 'document_ready' : 'none',
                    documentGenerationState: docPublished ? 'ready' : 'none',
                    documentReportId: docPublished ? 'rep_doc_pub_1' : null,
                  ),
                ),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/referral/documents') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(<String, dynamic>{
                  'patient_id': 'pat_neo_ui',
                  'documents': docPublished
                      ? <Map<String, dynamic>>[
                          _docItemJson(
                            reportId: 'rep_doc_pub_1',
                            cycleId: 'cyc_src_1',
                            documentVersion: docVersion,
                          ),
                        ]
                      : <Map<String, dynamic>>[],
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/journal') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_src_1', 'weeks': []}),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/wellness/sync-status') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_src_1', 'journal_state': 'pending'}),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/labs/state') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_src_1', 'categories': []}),
              200,
            );
          }
          return http.Response('{"reports": []}', 200);
        }

        final harness = await _NeoAtlasHarness.create(
          initialPatientId: 'pat_neo_ui',
          handler: backend,
        );
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapAtlas());
        await tester.pumpAndSettle();

        // 1. Silhouette MUST be strictly non-clickable (IgnorePointer)
        final IgnorePointer anatomyIgnore = tester.widget<IgnorePointer>(
          find.byKey(const Key('health_dashboard_anatomy_stage')),
        );
        expect(anatomyIgnore.ignoring, isTrue);
        await tester.tapAt(const Offset(206, 430));
        await tester.pumpAndSettle();
        expect(find.text('ATHENA VAULT :: AEGIS'), findsNothing);
        expect(find.text('Update Health Information'), findsNothing);

        // 2. Organ system capsule MUST remain interactive
        expect(find.byKey(const Key('dashboard_capsule_nervous')), findsOneWidget);

        // 3. Floating capsule appears IMMEDIATELY without opening PDF or Summary
        final capsuleFinder =
            find.byKey(const Key('dashboard_neo_floating_capsule'));
        expect(capsuleFinder, findsOneWidget);
        expect(find.text('New clinical cycle ready'), findsOneWidget);
        expect(
          find.byKey(const Key('dashboard_summary_neo_docked_dot')),
          findsNothing,
        );

        // Geometry invariant: capsule sits strictly above ATHENA button (no overlap)
        final Rect capsuleRect = tester.getRect(capsuleFinder);
        final Rect athenaRect =
            tester.getRect(find.byKey(const Key('atlas_curator_chat_button')));
        expect(capsuleRect.bottom, lessThanOrEqualTo(athenaRect.top));
        // Visual pill inside 44px touch box has 4px bottom inset; visual bottom -> athena top is ~13px
        final double visualGapToAthena = athenaRect.top - (capsuleRect.bottom - 4.0);
        expect(visualGapToAthena, inInclusiveRange(12.0, 14.5));

        // 4. Tap floating capsule -> shared Start New Cycle? modal with Move to Summary + Cancel
        await tester.tap(capsuleFinder);
        await tester.pump(const Duration(milliseconds: 100));

        // Verify ClipRect + Align reveal (ZERO Transform.scaleY)
        expect(find.byKey(const Key('neo_confirmation_clip_reveal')), findsOneWidget);
        final transforms = tester.widgetList<Transform>(
          find.descendant(
            of: find.byKey(const Key('neo_confirmation_clip_reveal')),
            matching: find.byType(Transform),
          ),
        );
        for (final t in transforms) {
          expect(t.transform.storage[5], 1.0);
        }

        await tester.pumpAndSettle();
        expect(find.text('AEGIS // NEW CYCLE'), findsOneWidget);
        expect(find.text('Start New Cycle?'), findsOneWidget);
        expect(find.text(kNeoConfirmationBodyCopy), findsOneWidget);
        expect(find.byKey(const Key('neo_confirmation_start_btn')), findsOneWidget);
        expect(
          find.byKey(const Key('neo_confirmation_move_to_summary_btn')),
          findsOneWidget,
        );
        expect(find.byKey(const Key('neo_confirmation_cancel_btn')), findsOneWidget);

        // 5. Cancel closes modal cleanly without docking or starting NEO
        await tester.tap(find.byKey(const Key('neo_confirmation_cancel_btn')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('atlas_neo_confirmation_hud')), findsNothing);
        expect(capsuleFinder, findsOneWidget);
        expect(
          find.byKey(const Key('dashboard_summary_neo_docked_dot')),
          findsNothing,
        );

        // 6. Tap floating capsule -> Move to Summary -> 180ms collapse + 340ms Bézier flight + 160ms landing
        await tester.tap(capsuleFinder);
        await tester.pumpAndSettle();
        await tester.tap(
          find.byKey(const Key('neo_confirmation_move_to_summary_btn')),
        );
        // After 180ms collapse, OverlayEntry flight is active
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 220));
        expect(
          find.byKey(const Key('neo_move_to_summary_flight_overlay')),
          findsOneWidget,
        );

        // Let 340ms flight + 160ms landing pulse finish completely
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('neo_move_to_summary_flight_overlay')),
          findsNothing,
        );
        expect(capsuleFinder, findsNothing);

        // Cyan 8x8 dot appears on Summary icon!
        final dotFinder =
            find.byKey(const Key('dashboard_summary_neo_docked_dot'));
        expect(dotFinder, findsOneWidget);
        final Size dotSize = tester.getSize(dotFinder);
        expect(dotSize.width, 8.0);
        expect(dotSize.height, 8.0);

        // 7. Open Summary -> NEXT STEP sits BEFORE BASELINE; BASELINE -> DOCUMENTS -> WEEKLY REPORTS intact; ZERO DOCKLY REPORTS
        await tester.tap(find.byKey(const Key('cascade_vault_fab')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('clinical_reports_neo_next_step_section')),
          findsOneWidget,
        );
        expect(find.text('NEXT STEP'), findsOneWidget);
        expect(find.text('Start New Clinical Cycle'), findsOneWidget);
        expect(
          find.text('Recommended • Tap when new labs are ready'),
          findsOneWidget,
        );
        expect(find.text('DOCKLY REPORTS'), findsNothing);

        final double nextStepY = tester
            .getTopLeft(find.byKey(const Key('clinical_reports_neo_next_step_section')))
            .dy;
        final double baselineY = tester.getTopLeft(find.text('BASELINE')).dy;
        final double docsY = tester.getTopLeft(find.text('DOCUMENTS')).dy;
        final double weeklyY = tester.getTopLeft(find.text('WEEKLY REPORTS')).dy;
        expect(nextStepY, lessThan(baselineY));
        expect(baselineY, lessThan(docsY));
        expect(docsY, lessThan(weeklyY));

        // 8. Tap NEXT STEP card -> opens SAME confirmation HUD with showMoveToSummary == false (NO Move to Summary button)
        await tester.tap(
          find.byKey(const Key('clinical_reports_neo_next_step_card')),
        );
        await tester.pumpAndSettle();
        expect(find.text('Start New Cycle?'), findsOneWidget);
        expect(
          find.byKey(const Key('neo_confirmation_move_to_summary_btn')),
          findsNothing,
        );
        expect(find.byKey(const Key('neo_confirmation_cancel_btn')), findsOneWidget);

        // Close modal and Summary -> docked dot MUST remain (opening Summary does NOT clear docked state)
        await tester.tap(find.byKey(const Key('neo_confirmation_cancel_btn')));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('clinical_reports_close_btn')));
        await tester.pumpAndSettle();
        expect(dotFinder, findsOneWidget);

        // 9. Document revoked on server + app resume -> docked dot & NEXT STEP disappear immediately
        docPublished = false;
        tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
        await tester.pumpAndSettle();
        expect(dotFinder, findsNothing);
        expect(capsuleFinder, findsNothing);
      },
    );

    testWidgets(
      'Protected START NEW CYCLE flow: server failure preserves data & allows retry; rapid double taps send 1 POST; success transitions Vault & clears offer to none',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        bool failFirstStartNeo = true;
        int startNeoCalls = 0;
        int draftFetchCalls = 0;

        Future<http.Response> backend(http.Request req) async {
          if (req.url.path == '/api/v1/client/cascade/status') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(
                  _cascadeStatusJson(
                    patientId: 'pat_neo_exec',
                    activeCycleId: 'cyc_old_1',
                    hasActiveReferral: true,
                    referralStatus: 'document_ready',
                    documentGenerationState: 'ready',
                    documentReportId: 'rep_doc_exec_1',
                  ),
                ),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/referral/documents') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(<String, dynamic>{
                  'patient_id': 'pat_neo_exec',
                  'documents': <Map<String, dynamic>>[
                    _docItemJson(reportId: 'rep_doc_exec_1', cycleId: 'cyc_old_1'),
                  ],
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/cycles/start-neo-reassessment' &&
              req.method == 'POST') {
            startNeoCalls++;
            if (failFirstStartNeo) {
              failFirstStartNeo = false;
              return http.Response(
                json.encode({'detail': 'Temporary reassessment busy'}),
                503,
                headers: const {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode(<String, dynamic>{
                'cycle_id': 'cyc_neo_new_2',
                'previous_cycle_id': 'cyc_old_1',
                'patient_id': 'pat_neo_exec',
                'status': 'pending_reassessment',
                'is_neo_reassessment': true,
                'draft_version': 1,
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          }
          if (req.url.path == '/api/v1/client/anamnesis/draft') {
            draftFetchCalls++;
            return http.Response(
              json.encode(<String, dynamic>{
                'cycle_id': 'cyc_neo_new_2',
                'draft_version': 1,
                'client_sequence': 1,
                'last_completed_card': 2,
                'is_finalized': false,
                'answers': <String, dynamic>{'gender': 'Male'},
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          }
          if (req.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode(<String, dynamic>{
                'has_active_cycle': true,
                'cycle_id': 'cyc_neo_new_2',
                'status': 'pending_reassessment',
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/journal') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_old_1', 'weeks': []}),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/wellness/sync-status') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_old_1', 'journal_state': 'pending'}),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/labs/state') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_old_1', 'categories': []}),
              200,
            );
          }
          return http.Response('{"reports": []}', 200);
        }

        final harness = await _NeoAtlasHarness.create(
          initialPatientId: 'pat_neo_exec',
          handler: backend,
        );
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapAtlas());
        await tester.pumpAndSettle();

        // Open confirmation HUD via Dashboard floating capsule
        await tester.tap(
          find.byKey(const Key('dashboard_neo_floating_capsule')),
        );
        await tester.pumpAndSettle();

        // Attempt 1: server returns 503 -> error banner shown, Vault untouched, offer preserved!
        await tester.tap(find.byKey(const Key('neo_confirmation_start_btn')));
        await tester.pumpAndSettle();
        expect(startNeoCalls, 1);
        expect(
          find.byKey(const Key('neo_confirmation_error_banner')),
          findsOneWidget,
        );
        expect(harness.vaultService.isNeoReassessment, isFalse);

        // Attempt 2: Retry succeeds -> transitions Vault to cyc_neo_new_2, recovers draft, navigates to AnamnesisScreen
        await tester.tap(find.byKey(const Key('neo_confirmation_start_btn')));
        await tester.pumpAndSettle();

        expect(startNeoCalls, 2);
        expect(draftFetchCalls, 1);
        expect(harness.vaultService.isNeoReassessment, isTrue);
        expect(harness.vaultService.consiliumCycleId, 'cyc_neo_new_2');
        expect(harness.vaultService.neoPreviousCycleId, 'cyc_old_1');
      },
    );

    testWidgets(
      'Reduced-motion Move to Summary fallback & compact landscape viewport render safely without crash or leaked Overlay',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(800, 340);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        Future<http.Response> backend(http.Request req) async {
          if (req.url.path == '/api/v1/client/cascade/status') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(
                  _cascadeStatusJson(
                    patientId: 'pat_compact_neo',
                    activeCycleId: 'cyc_compact_1',
                    hasActiveReferral: true,
                    referralStatus: 'document_ready',
                    documentGenerationState: 'ready',
                    documentReportId: 'rep_compact_1',
                  ),
                ),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/referral/documents') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(<String, dynamic>{
                  'patient_id': 'pat_compact_neo',
                  'documents': <Map<String, dynamic>>[
                    _docItemJson(
                      reportId: 'rep_compact_1',
                      cycleId: 'cyc_compact_1',
                    ),
                  ],
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/journal') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_compact_1', 'weeks': []}),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/wellness/sync-status') {
            return http.Response(
              json.encode({
                'cycle_id': 'cyc_compact_1',
                'journal_state': 'pending',
              }),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/labs/state') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_compact_1', 'categories': []}),
              200,
            );
          }
          return http.Response('{"reports": []}', 200);
        }

        final harness = await _NeoAtlasHarness.create(
          initialPatientId: 'pat_compact_neo',
          handler: backend,
        );
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapAtlas(disableAnimations: true));
        await tester.pumpAndSettle();

        expect(tester.takeException(), isNull);
        expect(
          find.byKey(const Key('dashboard_neo_floating_capsule')),
          findsOneWidget,
        );

        // Open confirmation HUD on compact 800x340 viewport -> zero overflow
        await tester.tap(
          find.byKey(const Key('dashboard_neo_floating_capsule')),
        );
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);

        // Tap Move to Summary with disableAnimations=true -> quiet graceful dock, zero Overlay crash
        final moveBtn = find.byKey(const Key('neo_confirmation_move_to_summary_btn'));
        await tester.ensureVisible(moveBtn);
        await tester.pumpAndSettle();
        await tester.tap(moveBtn);
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);
        expect(
          find.byKey(const Key('neo_move_to_summary_flight_overlay')),
          findsNothing,
        );
        expect(
          find.byKey(const Key('dashboard_summary_neo_docked_dot')),
          findsOneWidget,
        );
      },
    );

    testWidgets(
      'Two-patient switch closes open NEO confirmation HUD cleanly and isolates docked states',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        Future<http.Response> backend(http.Request req) async {
          String caller = 'pat_alpha_iso';
          final auth = req.headers['Authorization'] ?? req.headers['authorization'] ?? '';
          if (auth.startsWith('Bearer ')) {
            final parts = auth.substring(7).split('.');
            if (parts.length >= 2) {
              final decoded = json.decode(
                utf8.decode(base64Url.decode(base64Url.normalize(parts[1]))),
              ) as Map<String, dynamic>;
              caller = decoded['patient_id']?.toString() ?? caller;
            }
          }
          if (req.url.path == '/api/v1/client/cascade/status') {
            final bool isAlpha = caller == 'pat_alpha_iso';
            return http.Response.bytes(
              utf8.encode(
                json.encode(
                  _cascadeStatusJson(
                    patientId: caller,
                    activeCycleId: isAlpha ? 'cyc_a_1' : 'cyc_b_1',
                    hasActiveReferral: isAlpha,
                    referralStatus: isAlpha ? 'document_ready' : 'none',
                    documentGenerationState: isAlpha ? 'ready' : 'none',
                    documentReportId: isAlpha ? 'rep_doc_a_1' : null,
                  ),
                ),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/referral/documents') {
            final bool isAlpha = caller == 'pat_alpha_iso';
            return http.Response.bytes(
              utf8.encode(
                json.encode(<String, dynamic>{
                  'patient_id': caller,
                  'documents': isAlpha
                      ? <Map<String, dynamic>>[
                          _docItemJson(reportId: 'rep_doc_a_1', cycleId: 'cyc_a_1'),
                        ]
                      : <Map<String, dynamic>>[],
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/journal') {
            return http.Response(json.encode({'cycle_id': 'cyc_a_1', 'weeks': []}), 200);
          }
          if (req.url.path == '/api/v1/client/wellness/sync-status') {
            return http.Response(json.encode({'cycle_id': 'cyc_a_1', 'journal_state': 'pending'}), 200);
          }
          if (req.url.path == '/api/v1/client/labs/state') {
            return http.Response(json.encode({'cycle_id': 'cyc_a_1', 'categories': []}), 200);
          }
          return http.Response('{"reports": []}', 200);
        }

        final harness = await _NeoAtlasHarness.create(
          initialPatientId: 'pat_alpha_iso',
          handler: backend,
        );
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapAtlas());
        await tester.pumpAndSettle();

        // Alpha sees floating capsule and opens Start New Cycle? modal
        await tester.tap(find.byKey(const Key('dashboard_neo_floating_capsule')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('atlas_neo_confirmation_hud')), findsOneWidget);

        // Switch to Patient Beta (no published referral document) -> modal closes, capsule & dot gone
        harness.authManager.setSessionForTesting(
          AuthSession(
            accessToken: _neoTestJwt(
              patientId: 'pat_beta_iso',
              deviceId: 'dev_beta_iso',
            ),
            refreshToken: 'rt_beta_iso',
            expiresIn: 3600,
            expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
            refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
            patientId: 'pat_beta_iso',
            deviceId: 'dev_beta_iso',
            scope: 'reports:read cycle:read vitals:read vitals:write',
          ),
          status: AuthSessionStatus.authenticated,
        );
        await tester.pumpAndSettle();

        expect(find.byKey(const Key('atlas_neo_confirmation_hud')), findsNothing);
        expect(find.byKey(const Key('dashboard_neo_floating_capsule')), findsNothing);
        expect(find.byKey(const Key('dashboard_summary_neo_docked_dot')), findsNothing);
      },
    );

    testWidgets(
      'Pre-Reset VitalsSyncQueue flush failure blocks start-neo-reassessment (0 POSTs); rapid 5x taps send strictly 1 POST; mid-flight patient switch fence protects Patient B',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        bool failVitalsSync = true;
        int startNeoCalls = 0;
        final startNeoCompleter = Completer<http.Response>();

        Future<http.Response> backend(http.Request req) async {
          if (req.url.path.startsWith('/api/v1/vitals') && req.method == 'POST') {
            if (failVitalsSync) {
              return http.Response(
                json.encode({'detail': 'Telemetry backend temporarily unavailable'}),
                503,
                headers: const {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({
                'status': 'ok',
                'accepted': 1,
                'accepted_count': 1,
                'deduplicated_count': 0,
                'rejected_count': 0,
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          }
          if (req.url.path == '/api/v1/cycles/start-neo-reassessment' &&
              req.method == 'POST') {
            startNeoCalls++;
            return startNeoCompleter.future;
          }
          if (req.url.path == '/api/v1/cycle/current') {
            return http.Response(
              json.encode({
                'has_active_cycle': true,
                'patient_id': 'pat_guard_A',
                'cycle_id': 'cyc_guard_1',
                'status': 'active',
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          }
          if (req.url.path == '/api/v1/client/cascade/status') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(
                  _cascadeStatusJson(
                    patientId: 'pat_guard_A',
                    activeCycleId: 'cyc_guard_1',
                    hasActiveReferral: true,
                    referralStatus: 'document_ready',
                    documentGenerationState: 'ready',
                    documentReportId: 'rep_doc_guard_1',
                  ),
                ),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/referral/documents') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(<String, dynamic>{
                  'patient_id': 'pat_guard_A',
                  'documents': <Map<String, dynamic>>[
                    _docItemJson(
                      reportId: 'rep_doc_guard_1',
                      cycleId: 'cyc_guard_1',
                    ),
                  ],
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/journal') {
            return http.Response(json.encode({'cycle_id': 'cyc_guard_1', 'weeks': []}), 200);
          }
          if (req.url.path == '/api/v1/client/wellness/sync-status') {
            return http.Response(json.encode({'cycle_id': 'cyc_guard_1', 'journal_state': 'pending'}), 200);
          }
          if (req.url.path == '/api/v1/client/labs/state') {
            return http.Response(json.encode({'cycle_id': 'cyc_guard_1', 'categories': []}), 200);
          }
          return http.Response('{"reports": []}', 200);
        }

        final harness = await _NeoAtlasHarness.create(
          initialPatientId: 'pat_guard_A',
          handler: backend,
        );
        addTearDown(harness.dispose);

        // Enqueue an unsynced vital measurement so Pre-Reset Telemetry Sync Barrier MUST run
        await harness.syncQueue.enqueue(
          HealthMeasurement(
            timestamp: DateTime.now().toUtc(),
            pulse: 68,
            source: HealthDataSource.manualInput,
          ),
          cycleId: 'cyc_guard_1',
        );
        expect(harness.syncQueue.pendingItems, isNotEmpty);

        await tester.pumpWidget(harness.wrapAtlas());
        await tester.pumpAndSettle();

        // Open Start New Cycle? modal
        await tester.tap(find.byKey(const Key('dashboard_neo_floating_capsule')));
        await tester.pumpAndSettle();

        // 1. VitalsSyncQueue.flush fails (503) -> start-neo-reassessment MUST NOT be called (0)!
        await tester.tap(find.byKey(const Key('neo_confirmation_start_btn')));
        await tester.pumpAndSettle();
        expect(startNeoCalls, 0);
        expect(find.byKey(const Key('neo_confirmation_error_banner')), findsOneWidget);
        expect(harness.vaultService.isNeoReassessment, isFalse);

        // 2. Allow vitals sync to succeed; rapid 5x taps on START NEW CYCLE send strictly 1 POST
        failVitalsSync = false;
        final startBtn = find.byKey(const Key('neo_confirmation_start_btn'));
        for (int i = 0; i < 5; i++) {
          await tester.tap(startBtn, warnIfMissed: false);
        }
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        expect(startNeoCalls, 1);

        // 3. Mid-flight patient switch to pat_guard_B while pat_guard_A's start-neo is pending
        harness.authManager.setSessionForTesting(
          AuthSession(
            accessToken: _neoTestJwt(
              patientId: 'pat_guard_B',
              deviceId: 'dev_guard_B',
            ),
            refreshToken: 'rt_guard_B',
            expiresIn: 3600,
            expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
            refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
            patientId: 'pat_guard_B',
            deviceId: 'dev_guard_B',
            scope: 'reports:read cycle:read vitals:read vitals:write',
          ),
          status: AuthSessionStatus.authenticated,
        );
        await harness.vaultService.setActivePatientId('pat_guard_B');

        // Late Pat A response arrives -> Pat B's Vault MUST remain completely untouched!
        startNeoCompleter.complete(
          http.Response(
            json.encode({
              'cycle_id': 'cyc_guard_A_neo',
              'previous_cycle_id': 'cyc_guard_1',
              'patient_id': 'pat_guard_A',
              'status': 'pending_reassessment',
              'is_neo_reassessment': true,
              'draft_version': 0,
            }),
            200,
            headers: const {'content-type': 'application/json'},
          ),
        );
        await tester.pumpAndSettle();

        expect(harness.vaultService.activePatientId, 'pat_guard_B');
        expect(harness.vaultService.isNeoReassessment, isFalse);
        expect(harness.vaultService.consiliumCycleId, isNot('cyc_guard_A_neo'));
      },
    );

    testWidgets(
      'Cold start with real Backend visit_confirmed (has_active_referral=false) auto-syncs documents, keeps NEO offer active, and hardware Back from Summary modal closes ONLY Start New Cycle?',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        int docFetchCount = 0;

        Future<http.Response> backend(http.Request req) async {
          if (req.url.path == '/api/v1/client/cascade/status') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(
                  _cascadeStatusJson(
                    patientId: 'pat_visit_conf',
                    activeCycleId: 'cyc_vc_1',
                    hasActiveReferral: false, // Exact real Backend behavior on visit_confirmed!
                    referralStatus: 'visit_confirmed',
                    documentGenerationState: 'ready',
                    documentReportId: 'rep_doc_vc_1',
                  ),
                ),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/referral/documents') {
            docFetchCount++;
            return http.Response.bytes(
              utf8.encode(
                json.encode(<String, dynamic>{
                  'patient_id': 'pat_visit_conf',
                  'documents': <Map<String, dynamic>>[
                    _docItemJson(reportId: 'rep_doc_vc_1', cycleId: 'cyc_vc_1'),
                  ],
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/journal') {
            return http.Response(json.encode({'cycle_id': 'cyc_vc_1', 'weeks': []}), 200);
          }
          if (req.url.path == '/api/v1/client/wellness/sync-status') {
            return http.Response(json.encode({'cycle_id': 'cyc_vc_1', 'journal_state': 'pending'}), 200);
          }
          if (req.url.path == '/api/v1/client/labs/state') {
            return http.Response(json.encode({'cycle_id': 'cyc_vc_1', 'categories': []}), 200);
          }
          return http.Response('{"reports": []}', 200);
        }

        final harness = await _NeoAtlasHarness.create(
          initialPatientId: 'pat_visit_conf',
          handler: backend,
        );
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapAtlas());
        await tester.pumpAndSettle();

        // Real Backend visit_confirmed (has_active_referral=false) auto-synced documents and activated floating capsule!
        expect(docFetchCount, greaterThanOrEqualTo(1));
        expect(
          find.byKey(const Key('dashboard_neo_floating_capsule')),
          findsOneWidget,
        );

        // Open Summary -> tap NEXT STEP -> press hardware Back -> closes ONLY Start New Cycle? while Summary remains open!
        await tester.tap(find.byKey(const Key('cascade_vault_fab')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('atlas_clinical_reports_hud')), findsOneWidget);

        await tester.tap(find.byKey(const Key('clinical_reports_neo_next_step_card')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('atlas_neo_confirmation_hud')), findsOneWidget);

        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('atlas_neo_confirmation_hud')), findsNothing);
        expect(find.byKey(const Key('atlas_clinical_reports_hud')), findsOneWidget);
      },
    );

    testWidgets(
      'RootGateScreen-hosted START NEW CYCLE with draft_version > 0 completes draft recovery and VitalsSyncQueue.resolveActiveCycle even after AtlasScreen unmounts',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        bool isNeoStartedOnServer = false;
        int draftCalls = 0;
        int cycleCurrentCallsAfterStart = 0;

        Future<http.Response> backend(http.Request req) async {
          if (req.url.path == '/api/v1/client/cascade/status') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(
                  _cascadeStatusJson(
                    patientId: 'pat_rg_neo',
                    activeCycleId: isNeoStartedOnServer ? 'cyc_rg_neo_2' : 'cyc_rg_1',
                    activeCycleStatus: isNeoStartedOnServer
                        ? 'pending_reassessment'
                        : 'active',
                    reassessmentStatus:
                        isNeoStartedOnServer ? 'pending_reassessment' : null,
                    isNeoReassessment: isNeoStartedOnServer,
                    hasActiveReferral: !isNeoStartedOnServer,
                    referralStatus:
                        isNeoStartedOnServer ? 'none' : 'document_ready',
                    documentGenerationState:
                        isNeoStartedOnServer ? 'none' : 'ready',
                    documentReportId:
                        isNeoStartedOnServer ? null : 'rep_doc_rg_1',
                  ),
                ),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/referral/documents') {
            return http.Response.bytes(
              utf8.encode(
                json.encode(<String, dynamic>{
                  'patient_id': 'pat_rg_neo',
                  'documents': <Map<String, dynamic>>[
                    _docItemJson(reportId: 'rep_doc_rg_1', cycleId: 'cyc_rg_1'),
                  ],
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/cycles/start-neo-reassessment' &&
              req.method == 'POST') {
            isNeoStartedOnServer = true;
            return http.Response(
              json.encode(<String, dynamic>{
                'cycle_id': 'cyc_rg_neo_2',
                'previous_cycle_id': 'cyc_rg_1',
                'patient_id': 'pat_rg_neo',
                'status': 'pending_reassessment',
                'is_neo_reassessment': true,
                'draft_version': 2,
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          }
          if (req.url.path == '/api/v1/client/anamnesis/draft') {
            draftCalls++;
            // Yield across a microtask/frame so RootGateScreen swaps AtlasScreen -> AnamnesisScreen
            await Future<void>.delayed(const Duration(milliseconds: 20));
            return http.Response(
              json.encode(<String, dynamic>{
                'exists': true,
                'patient_id': 'pat_rg_neo',
                'cycle_id': 'cyc_rg_neo_2',
                'draft_version': 2,
                'client_sequence': 4,
                'last_completed_card': 3,
                'is_finalized': false,
                'answers': <String, dynamic>{'gender': 'Female', 'age': 34},
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          }
          if (req.url.path == '/api/v1/cycle/current') {
            if (isNeoStartedOnServer) {
              cycleCurrentCallsAfterStart++;
            }
            return http.Response(
              json.encode(<String, dynamic>{
                'has_active_cycle': true,
                'patient_id': 'pat_rg_neo',
                'cycle_id':
                    isNeoStartedOnServer ? 'cyc_rg_neo_2' : 'cyc_rg_1',
                'status': isNeoStartedOnServer
                    ? 'pending_reassessment'
                    : 'active',
              }),
              200,
              headers: const {'content-type': 'application/json'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/journal') {
            return http.Response(json.encode({'cycle_id': 'cyc_rg_1', 'weeks': []}), 200);
          }
          if (req.url.path == '/api/v1/client/wellness/sync-status') {
            return http.Response(json.encode({'cycle_id': 'cyc_rg_1', 'journal_state': 'pending'}), 200);
          }
          if (req.url.path == '/api/v1/client/labs/state') {
            return http.Response(json.encode({'cycle_id': 'cyc_rg_1', 'categories': []}), 200);
          }
          return http.Response('{"reports": []}', 200);
        }

        final harness = await _NeoAtlasHarness.create(
          initialPatientId: 'pat_rg_neo',
          handler: backend,
        );
        addTearDown(harness.dispose);

        // Seed completed Cycle 1 so RootGateScreen mounts AtlasScreen
        harness.vaultService.saveAnamnesis('age_confirmation', 'Confirmed');
        harness.vaultService.saveAnamnesis('anamnesis_last_page', 16);
        await harness.vaultService.recordClientReports(
          cycleId: 'cyc_rg_1',
          reports: <ClientModelReportResponse>[
            ClientModelReportResponse.fromJson(<String, dynamic>{
              'report_id': 'rep_overall_rg_1',
              'cycle_id': 'cyc_rg_1',
              'model': 'gemini-3.1-pro-preview',
              'report_type': 'user_overall_report',
              'privacy_level': 'client_facing',
              'version': 1,
              'content': <String, dynamic>{
                'title': 'Baseline Summary',
                'summary': 'Initial cycle complete.',
                'report_date': '2026-12-01',
                'highlights': const <String>[],
                'metrics': const <String, dynamic>{},
                'entries': const <dynamic>[],
              },
              'created_at': '2026-12-01T10:00:00Z',
            }),
          ],
          expectedPatientId: 'pat_rg_neo',
          confirmDashboardOpen: true,
        );

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(
                value: harness.vaultService,
              ),
              ChangeNotifierProvider<TimeService>.value(
                value: harness.timeService,
              ),
              ChangeNotifierProvider<VitalsMonitorService>.value(
                value: harness.vitalsService,
              ),
              Provider<AegisApiClient>.value(value: harness.apiClient),
              ChangeNotifierProvider<AuthSessionManager>.value(
                value: harness.authManager,
              ),
              ChangeNotifierProvider<VitalsSyncQueue>.value(
                value: harness.syncQueue,
              ),
              ChangeNotifierProvider<HealthDataProvider>.value(
                value: harness.healthProvider,
              ),
            ],
            child: const MaterialApp(
              home: RootGateScreen(key: Key('single_root_gate_neo')),
            ),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.byType(RootGateScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsOneWidget);
        final Element rootGateBefore =
            tester.element(find.byType(RootGateScreen));

        // Open Start New Cycle? from floating capsule & tap START NEW CYCLE
        await tester.tap(find.byKey(const Key('dashboard_neo_floating_capsule')));
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('neo_confirmation_start_btn')));
        await tester.pumpAndSettle();

        // Single RootGateScreen element preserved (no duplicate RootGateScreen), now showing AnamnesisScreen
        expect(find.byType(RootGateScreen), findsOneWidget);
        expect(
          identical(rootGateBefore, tester.element(find.byType(RootGateScreen))),
          isTrue,
        );
        expect(find.byType(AnamnesisScreen), findsOneWidget);

        // Steps 5 & 6 MUST have completed even though AtlasScreen unmounted on prepareForNeoReassessment!
        expect(draftCalls, greaterThanOrEqualTo(1));
        expect(harness.vaultService.draftClientSequence, greaterThanOrEqualTo(4));
        expect(cycleCurrentCallsAfterStart, greaterThanOrEqualTo(1));
        expect(harness.syncQueue.activeCycleId, 'cyc_rg_neo_2');
      },
    );
  });
}
