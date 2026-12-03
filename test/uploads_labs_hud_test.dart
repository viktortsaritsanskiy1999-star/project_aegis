import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/widgets/uploads_labs_hud.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

LabLedgerStateResponse _sampleLedger({
  bool isLabOcrInFlight = false,
  Map<String, LabObservationEntry>? activeMarkers,
}) {
  final markers = activeMarkers ??
      <String, LabObservationEntry>{
        'hemoglobin': const LabObservationEntry(
          observationId: 'obs_hb_1',
          markerKey: 'hemoglobin',
          displayName: 'Hemoglobin',
          value: 148,
          numericValue: 148.0,
          unit: 'g/L',
          sampleDate: '2026-12-01',
          referenceRange: LabReferenceRange(
            low: 132.0,
            high: 173.0,
            textRange: '132 - 173',
          ),
          recordedAt: '2026-12-01T10:00:00Z',
          categoryId: 'cbc',
        ),
        'ldl_cholesterol': const LabObservationEntry(
          observationId: 'obs_ldl_1',
          markerKey: 'ldl_cholesterol',
          displayName: 'LDL Cholesterol',
          value: 3.4,
          numericValue: 3.4,
          unit: 'mmol/L',
          sampleDate: '2026-12-01',
          referenceRange: LabReferenceRange(
            low: 0.0,
            high: 3.0,
            textRange: '< 3.0',
          ),
          recordedAt: '2026-12-01T10:00:00Z',
          categoryId: 'lipids',
        ),
        'hs_crp': const LabObservationEntry(
          observationId: 'obs_crp_1',
          markerKey: 'hs_crp',
          displayName: 'hs-CRP',
          value: 2.4,
          numericValue: 2.4,
          unit: 'mg/L',
          sampleDate: '2026-12-01',
          referenceRange: LabReferenceRange(
            low: 0.0,
            high: 1.0,
            textRange: '< 1.0 mg/L',
          ),
          recordedAt: '2026-12-01T10:00:00Z',
          studyId: 'ORD-42',
          categoryId: 'inflammation_immune',
        ),
        'urine_glucose': const LabObservationEntry(
          observationId: 'obs_ug_1',
          markerKey: 'urine_glucose',
          displayName: 'Urine Glucose',
          value: 'negative',
          sampleDate: '2026-12-01',
          recordedAt: '2026-12-01T10:00:00Z',
          categoryId: 'urinalysis_stool',
        ),
      };

  return LabLedgerStateResponse(
    cycleId: 'cyc_hud_test_1',
    patientId: 'pat_hud_test_1',
    ledgerVersion: 2,
    lastEvaluatedLedgerVersion: 1,
    hasUnreviewedLabChanges: true,
    evaluationStatus: 'pending_full_consilium_revision',
    evaluationNotice: 'Pending review',
    safetyNotice: 'Clinical safety notice',
    activeMarkers: markers,
    observationsHistory: markers.values.toList(),
    isLabOcrInFlight: isLabOcrInFlight,
    latestOcrStatus: 'processed',
    documents: const <LabDocumentStatusSummary>[
      LabDocumentStatusSummary(
        documentId: 'doc_1',
        fileSha256: 'abc123',
        status: 'processed',
        extractedMarkersCount: 4,
        confirmedMarkersCount: 4,
      ),
    ],
  );
}

void main() {
  testWidgets(
    'Root HUD shows only non-empty canonical folders in server order and zero legacy DATA_LOG copy',
    (WidgetTester tester) async {
      await tester.binding.setSurfaceSize(const Size(412, 915));
      addTearDown(() => tester.binding.setSurfaceSize(null));

      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: UploadsLabsHud(
              ledgerState: _sampleLedger(),
              onCloseComplete: () {},
              onUploadRequested: () async {},
              onSubmitMutation: (_) async {},
              onRefreshRequested: () async {},
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // Header & upload strip
      expect(find.text('AEGIS // LAB LEDGER'), findsOneWidget);
      expect(find.text('Uploads & Labs'), findsOneWidget);
      expect(find.text('Upload Lab Results'), findsOneWidget);
      expect(find.text('Photo or PDF • Syncs on server'), findsOneWidget);

      // Only the 4 populated folders are shown; empty folders (e.g. Hormones, Coagulation) are hidden
      expect(find.text('Complete Blood Count'), findsOneWidget);
      expect(find.text('Lipid Profile'), findsOneWidget);
      expect(find.text('Inflammation & Immunology'), findsOneWidget);
      expect(find.text('Urinalysis & Stool'), findsOneWidget);
      expect(find.text('Hormones & Endocrine'), findsNothing);
      expect(find.text('Coagulation'), findsNothing);
      expect(find.text('Biochemistry & Metabolic'), findsNothing);

      // Verify canonical vertical order: CBC < Lipids < Inflammation < Urinalysis
      final double yCbc =
          tester.getTopLeft(find.byKey(const Key('uploads_labs_folder_cbc'))).dy;
      final double yLipids = tester
          .getTopLeft(find.byKey(const Key('uploads_labs_folder_lipids')))
          .dy;
      final double yInflam = tester
          .getTopLeft(
            find.byKey(const Key('uploads_labs_folder_inflammation_immune')),
          )
          .dy;
      final double yUrine = tester
          .getTopLeft(
            find.byKey(const Key('uploads_labs_folder_urinalysis_stool')),
          )
          .dy;
      expect(yCbc, lessThan(yLipids));
      expect(yLipids, lessThan(yInflam));
      expect(yInflam, lessThan(yUrine));

      // Zero legacy DATA_LOG / STRATUM / TERMINATE artifacts
      expect(find.textContaining('CORE_SYSTEM'), findsNothing);
      expect(find.textContaining('STRATUM_1'), findsNothing);
      expect(find.textContaining('TRAINING_SANDBOX'), findsNothing);
      expect(find.text('TERMINATE'), findsNothing);
    },
  );

  testWidgets(
    'Category folder shows single-line neutral white marker row, pencil-only inline edit, and validated server save',
    (WidgetTester tester) async {
      await tester.binding.setSurfaceSize(const Size(412, 915));
      addTearDown(() => tester.binding.setSurfaceSize(null));

      List<Map<String, dynamic>>? submittedMutations;

      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: UploadsLabsHud(
              ledgerState: _sampleLedger(),
              onCloseComplete: () {},
              onUploadRequested: () async {},
              onSubmitMutation: (mutations) async {
                submittedMutations = mutations;
              },
              onRefreshRequested: () async {},
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // Open Inflammation & Immunology folder
      await tester.tap(
        find.byKey(const Key('uploads_labs_folder_inflammation_immune')),
      );
      await tester.pumpAndSettle();

      expect(find.text('LAB LEDGER • 1 MARKER'), findsOneWidget);
      expect(find.text('hs-CRP'), findsOneWidget);
      expect(find.text('2.4 mg/L'), findsOneWidget);

      // Collapsed row must NOT show date or reference range
      expect(find.textContaining('2026-12-01'), findsNothing);
      expect(find.textContaining('Ref:'), findsNothing);

      // Neutral white value color (#EAECEF) — no red/green/orange traffic light
      final Text valueWidget = tester.widget<Text>(find.text('2.4 mg/L'));
      expect(valueWidget.style?.color, UploadsLabsHudPalette.textValue);

      // Tapping row text must NOT open inline edit
      await tester.tap(find.text('hs-CRP'));
      await tester.pumpAndSettle();
      expect(
        find.byKey(const Key('uploads_labs_inline_edit_hs_crp')),
        findsNothing,
      );

      // Tapping pencil icon opens inline edit (autofocus: false)
      await tester.tap(find.byKey(const Key('uploads_labs_pencil_hs_crp')));
      await tester.pumpAndSettle();

      expect(
        find.byKey(const Key('uploads_labs_inline_edit_hs_crp')),
        findsOneWidget,
      );
      expect(find.text('Ref: < 1.0 mg/L'), findsOneWidget);
      expect(find.text('2026-12-01'), findsOneWidget);

      final TextField valField = tester.widget<TextField>(
        find.byKey(const Key('uploads_labs_edit_value_hs_crp')),
      );
      expect(valField.autofocus, isFalse);

      // Cancel leaves backend untouched
      await tester.tap(find.byKey(const Key('uploads_labs_edit_cancel_hs_crp')));
      await tester.pumpAndSettle();
      expect(submittedMutations, isNull);
      expect(
        find.byKey(const Key('uploads_labs_inline_edit_hs_crp')),
        findsNothing,
      );

      // Re-open pencil, edit value to 1.8, and Save
      await tester.tap(find.byKey(const Key('uploads_labs_pencil_hs_crp')));
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const Key('uploads_labs_edit_value_hs_crp')),
        '1.8',
      );
      await tester.tap(find.byKey(const Key('uploads_labs_edit_save_hs_crp')));
      await tester.pumpAndSettle();

      expect(submittedMutations, isNotNull);
      expect(submittedMutations!.length, 1);
      final mut = submittedMutations!.first;
      expect(mut['marker_key'], 'hs_crp');
      expect(mut['value'], 1.8);
      expect(mut['unit'], 'mg/L');
      expect(mut['sample_date'], '2026-12-01');
      expect(mut['category_id'], 'inflammation_immune');
      expect(mut['study_id'], 'ORD-42');
      expect(mut['is_user_corrected'], isTrue);
      // Reference range uses strict toApiJson() without forbidden text_range key
      final refJson = mut['reference_range'] as Map<String, dynamic>;
      expect(refJson['text'], '< 1.0 mg/L');
      expect(refJson.containsKey('text_range'), isFalse);
    },
  );

  testWidgets(
    'Global search filters across folders and Add Missing Biomarker saves with user provenance',
    (WidgetTester tester) async {
      await tester.binding.setSurfaceSize(const Size(412, 915));
      addTearDown(() => tester.binding.setSurfaceSize(null));

      List<Map<String, dynamic>>? submittedMutations;

      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: UploadsLabsHud(
              ledgerState: _sampleLedger(),
              onCloseComplete: () {},
              onUploadRequested: () async {},
              onSubmitMutation: (m) async {
                submittedMutations = m;
              },
              onRefreshRequested: () async {},
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // Global search matches across folders immediately
      await tester.enterText(
        find.byKey(const Key('uploads_labs_search_field')),
        'urine',
      );
      await tester.pumpAndSettle();

      expect(find.text('Urine Glucose'), findsOneWidget);
      expect(find.text('negative'), findsOneWidget);
      expect(find.text('LDL Cholesterol'), findsNothing);

      // Clear search restores category folder view
      await tester.tap(find.byKey(const Key('uploads_labs_search_clear')));
      await tester.pumpAndSettle();
      expect(find.text('Lipid Profile'), findsOneWidget);

      // Add Missing Biomarker flow
      await tester.tap(
        find.byKey(const Key('uploads_labs_add_marker_root_btn')),
      );
      await tester.pumpAndSettle();
      expect(
        find.byKey(const Key('uploads_labs_add_marker_card')),
        findsOneWidget,
      );

      await tester.enterText(
        find.byKey(const Key('uploads_labs_add_name_field')),
        'Ferritin',
      );
      await tester.enterText(
        find.byKey(const Key('uploads_labs_add_value_field')),
        '<0.05',
      );
      await tester.enterText(
        find.byKey(const Key('uploads_labs_add_unit_field')),
        'ng/mL',
      );
      await tester.tap(find.byKey(const Key('uploads_labs_add_save_btn')));
      await tester.pumpAndSettle();

      expect(submittedMutations, isNotNull);
      final added = submittedMutations!.first;
      expect(added['marker_key'], 'ferritin');
      expect(added['display_name'], 'Ferritin');
      // Qualitative comparator '<0.05' is preserved uncorrupted
      expect(added['value'], '<0.05');
      expect(added['unit'], 'ng/mL');
      expect(added['is_user_corrected'], isTrue);
      expect(added['correction_reason'], 'Manually added by patient');
    },
  );

  testWidgets(
    'Carbon Finding #1 & #2: Adding Glucose in Urinalysis disambiguates key and blocks duplicate same-folder overwrite',
    (WidgetTester tester) async {
      await tester.binding.setSurfaceSize(const Size(412, 915));
      addTearDown(() => tester.binding.setSurfaceSize(null));

      final ledger = _sampleLedger(
        activeMarkers: <String, LabObservationEntry>{
          'glucose': const LabObservationEntry(
            observationId: 'obs_glu_serum',
            markerKey: 'glucose',
            displayName: 'Glucose',
            value: 5.1,
            numericValue: 5.1,
            unit: 'mmol/L',
            sampleDate: '2026-12-01',
            recordedAt: '2026-12-01T10:00:00Z',
            categoryId: 'biochemistry',
          ),
          'urine_protein': const LabObservationEntry(
            observationId: 'obs_uprot_1',
            markerKey: 'urine_protein',
            displayName: 'Urine Protein',
            value: 'negative',
            sampleDate: '2026-12-01',
            recordedAt: '2026-12-01T10:00:00Z',
            categoryId: 'urinalysis_stool',
          ),
        },
      );

      List<Map<String, dynamic>>? submitted;
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: UploadsLabsHud(
              ledgerState: ledger,
              onCloseComplete: () {},
              onUploadRequested: () async {},
              onSubmitMutation: (m) async {
                submitted = m;
              },
              onRefreshRequested: () async {},
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // Open Urinalysis & Stool folder and tap its in-folder + Add button
      await tester.tap(
        find.byKey(const Key('uploads_labs_folder_urinalysis_stool')),
      );
      await tester.pumpAndSettle();
      await tester.tap(
        find.byKey(const Key('uploads_labs_add_marker_folder_btn')),
      );
      await tester.pumpAndSettle();

      // Add "Glucose" inside Urinalysis & Stool -> MUST disambiguate to 'urine_glucose' (never collide with serum 'glucose')
      await tester.enterText(
        find.byKey(const Key('uploads_labs_add_name_field')),
        'Glucose',
      );
      await tester.enterText(
        find.byKey(const Key('uploads_labs_add_value_field')),
        'negative',
      );
      await tester.tap(find.byKey(const Key('uploads_labs_add_save_btn')));
      await tester.pumpAndSettle();

      expect(submitted, isNotNull);
      expect(submitted!.first['marker_key'], 'urine_glucose');
      expect(submitted!.first['category_id'], 'urinalysis_stool');
      expect(submitted!.first['value'], 'negative');

      // Now try adding duplicate "Urine Protein" in the same folder -> must be blocked cleanly!
      submitted = null;
      await tester.tap(
        find.byKey(const Key('uploads_labs_add_marker_folder_btn')),
      );
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const Key('uploads_labs_add_name_field')),
        'Urine Protein',
      );
      await tester.enterText(
        find.byKey(const Key('uploads_labs_add_value_field')),
        'trace',
      );
      await tester.tap(find.byKey(const Key('uploads_labs_add_save_btn')));
      await tester.pumpAndSettle();

      expect(submitted, isNull);
      expect(find.textContaining('already exists'), findsOneWidget);
    },
  );

  testWidgets(
    'Non-blocking server sync strip renders pulsating indicator while folders stay browsable',
    (WidgetTester tester) async {
      await tester.binding.setSurfaceSize(const Size(412, 915));
      addTearDown(() => tester.binding.setSurfaceSize(null));

      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: UploadsLabsHud(
              ledgerState: _sampleLedger(isLabOcrInFlight: true),
              isUploadingFiles: true,
              uploadingFilesCount: 2,
              onCloseComplete: () {},
              onUploadRequested: () async {},
              onSubmitMutation: (_) async {},
              onRefreshRequested: () async {},
            ),
          ),
        ),
      );
      // Use bounded pump (pulsating animation repeats indefinitely)
      await tester.pump(const Duration(milliseconds: 500));

      expect(find.text('Syncing 2 files on server...'), findsOneWidget);
      expect(find.text('Ledger will update automatically.'), findsOneWidget);
      expect(find.byKey(const Key('uploads_labs_sync_dot')), findsOneWidget);
      expect(
        find.byKey(const Key('uploads_labs_sync_progress')),
        findsOneWidget,
      );

      // Folder browsing remains interactive while syncing
      await tester.tap(find.byKey(const Key('uploads_labs_folder_lipids')));
      await tester.pump(const Duration(milliseconds: 350));
      expect(find.text('LDL Cholesterol'), findsOneWidget);
    },
  );

  test(
    'VaultService.updateLabLedgerSnapshot preserves all 21+ fields and intake generates unique IDs',
    () {
      final vault = VaultService();
      final s1 = _sampleLedger(isLabOcrInFlight: false);
      expect(vault.updateLabLedgerSnapshot(s1), isTrue);

      final s2 = LabLedgerStateResponse(
        cycleId: 'cyc_hud_test_1',
        patientId: 'pat_hud_test_1',
        ledgerVersion: 3,
        lastEvaluatedLedgerVersion: 1,
        hasUnreviewedLabChanges: true,
        evaluationStatus: 'pending',
        evaluationNotice: 'Updated',
        safetyNotice: 'Safe',
        activeMarkers: s1.activeMarkers,
        observationsHistory: s1.observationsHistory,
        isLabOcrInFlight: true,
        inFlightLabOcrOperationId: 'op_in_flight_99',
        latestOcrStatus: 'processing',
        documents: s1.documents,
      );
      expect(vault.updateLabLedgerSnapshot(s2), isTrue);

      final cached = vault.cachedLabLedgerState!;
      expect(cached.patientId, 'pat_hud_test_1');
      expect(cached.isLabOcrInFlight, isTrue);
      expect(cached.inFlightLabOcrOperationId, 'op_in_flight_99');
      expect(cached.documents.length, 1);
      expect(cached.categoryCatalog.length, 10);

      // Intake fallback generates distinct observation IDs (no 'obs_ocr__' collision)
      vault.updateLabLedgerFromIntakeResponse(
        LabVisionIntakeClientResponse(
          cycleId: 'cyc_hud_test_1',
          patientId: 'pat_hud_test_1',
          operationId: 'op_intake_7',
          reportId: 'rep_7',
          ledgerVersion: 4,
          extractedCount: 2,
          confirmedMarkers: <VisionOcrMarkerItem>[
            VisionOcrMarkerItem(
              originalName: 'ALT',
              markerKey: 'alt',
              rawValue: '24',
              numericValue: 24.0,
              unit: 'U/L',
              categoryId: 'biochemistry',
            ),
            VisionOcrMarkerItem(
              originalName: 'AST',
              markerKey: 'ast',
              rawValue: '22',
              numericValue: 22.0,
              unit: 'U/L',
              categoryId: 'biochemistry',
            ),
          ],
        ),
      );

      final obsAlt = vault.cachedLabLedgerState!.activeMarkers['alt']!;
      final obsAst = vault.cachedLabLedgerState!.activeMarkers['ast']!;
      expect(obsAlt.observationId, isNot('obs_ocr__'));
      expect(obsAst.observationId, isNot('obs_ocr__'));
      expect(obsAlt.observationId, isNot(obsAst.observationId));
      expect(obsAlt.categoryId, 'biochemistry');
      expect(obsAst.categoryId, 'biochemistry');
    },
  );

  test('AegisApiClient.submitManualLabEdit never leaks raw PHI into debugPrint', () async {
    final List<String> capturedLogs = <String>[];
    final prevDebugPrint = debugPrint;
    debugPrint = (String? message, {int? wrapWidth}) {
      if (message != null) capturedLogs.add(message);
    };
    addTearDown(() {
      debugPrint = prevDebugPrint;
    });

    final mockHttp = MockClient((http.Request req) async {
      return http.Response(
        '{"cycle_id":"cyc_1","status":"processed","change_type":"meaningful_change","ledger_version":2,"mutations_applied":1,"has_unreviewed_lab_changes":true,"summary":"ok"}',
        200,
      );
    });

    final client = AegisApiClient(
      baseUrl: 'http://127.0.0.1:8080',
      client: mockHttp,
      tokenProvider: () async => 'mock-jwt-token',
    );

    await client.submitManualLabEdit(
      mutations: <Map<String, dynamic>>[
        <String, dynamic>{
          'marker_key': 'secret_hiv_test',
          'display_name': 'HIV 1/2 Antibody',
          'value': 'non-reactive-secret-phi-999',
          'category_id': 'infections',
        },
      ],
    );

    final combined = capturedLogs.join('\n');
    expect(combined.contains('secret_hiv_test'), isFalse);
    expect(combined.contains('non-reactive-secret-phi-999'), isFalse);
    expect(combined.contains('mutations_count=1'), isTrue);
  });
}
