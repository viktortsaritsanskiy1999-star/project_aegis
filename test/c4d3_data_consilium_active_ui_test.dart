import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/athena_trigger_service.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';

String _jwt({
  required String patientId,
  required String deviceId,
  int expSecondsFromNow = 7200,
  String scope =
      'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write',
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
        'scope': scope,
        'type': 'access',
        'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
        'exp': DateTime.now()
                .add(Duration(seconds: expSecondsFromNow))
                .millisecondsSinceEpoch ~/
            1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

Uint8List _samplePdfBytes(int tag) => Uint8List.fromList([
      0x25,
      0x50,
      0x44,
      0x46,
      0x2D,
      0x31,
      0x2E,
      0x37,
      0x0A,
      tag & 0xFF,
    ]);

Uint8List _samplePngBytes(int tag) => Uint8List.fromList([
      0x89,
      0x50,
      0x4E,
      0x47,
      0x0D,
      0x0A,
      0x1A,
      0x0A,
      0x00,
      tag & 0xFF,
    ]);

List<Map<String, dynamic>> _sampleReportsJson(String cycleId) {
  return [
    {
      'report_id': 'rep_${cycleId}_overall',
      'cycle_id': cycleId,
      'model': 'gemini-3.1-pro-preview',
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Integral Consilium Summary',
        'summary': 'Baseline physiological profile confirmed and verified.',
        'report_date': '2026-11-30',
        'highlights': ['Baseline verified.'],
      },
      'created_at': '2026-11-30T08:00:00Z',
    },
    {
      'report_id': 'rep_${cycleId}_cvs',
      'cycle_id': cycleId,
      'model': 'gemini-3.6-flash',
      'report_type': 'system_user_report_cvs',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Cardiovascular System',
        'summary': 'Sinus rhythm stable.',
        'report_date': '2026-11-30',
        'system_key': 'cvs',
        'has_changes': false,
        'highlights': ['Resting HR optimal'],
        'entries': [],
      },
      'created_at': '2026-11-30T08:00:00Z',
    },
  ];
}

List<ClientModelReportResponse> _sampleReportModels(String cycleId) {
  return _sampleReportsJson(cycleId)
      .map((item) => ClientModelReportResponse.fromJson(item))
      .toList();
}

Future<AuthSessionManager> _createAuthenticatedSession({
  required InMemoryAuthTokenStorage authStorage,
  required AegisApiClient apiClient,
  required String patientId,
  String deviceId = 'dev_c4d3_01',
}) async {
  final nowUtc = DateTime.now().toUtc();
  final session = AuthSession(
    accessToken: _jwt(patientId: patientId, deviceId: deviceId),
    refreshToken: 'ref_$patientId',
    expiresIn: 7200,
    expiresAt: nowUtc.add(const Duration(hours: 2)),
    refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
    patientId: patientId,
    deviceId: deviceId,
    scope: AegisScopes.standardDeviceScopes.join(' '),
  );
  await authStorage.saveSession(session);
  final authManager = AuthSessionManager(
    apiClient: apiClient,
    storage: authStorage,
  );
  await authManager.initialize();
  return authManager;
}

Future<void> _seedCompletedM1AndTelemetry(
  VaultService vault, {
  required String cycleId,
  required String patientId,
}) async {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  await vault.syncOnboardingStateFromServerStatus(
    ClientCascadeStatusResponse(
      patientId: patientId,
      deviceId: 'dev_$patientId',
      hasActiveCycle: true,
      activeCycleId: cycleId,
      hasPreparatoryAnamnesis: true,
      hasPreparatoryEcg: true,
    ),
    expectedPatientId: patientId,
  );
  await vault.markOnboardingTelemetryDone(
    cycleId: cycleId,
  );
}

Widget _buildC4D3TestGraph({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  required VitalsSyncQueue syncQueue,
  Widget child = const RootGateScreen(),
  GlobalKey<NavigatorState>? navigatorKey,
  bool disableAnimations = false,
}) {
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vault),
      ChangeNotifierProvider<TimeService>.value(value: TimeService()),
      Provider<AthenaTriggerService>(create: (_) => AthenaTriggerService()),
      ChangeNotifierProxyProvider2<TimeService, VaultService,
          VitalsMonitorService>(
        create: (ctx) => VitalsMonitorService(
          ctx.read<TimeService>(),
          ctx.read<VaultService>(),
        ),
        update: (ctx, time, v, prev) => prev!..updateTimeService(time),
      ),
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
      ChangeNotifierProxyProvider3<VaultService, VitalsMonitorService,
          VitalsSyncQueue, HealthDataProvider>(
        create: (ctx) => HealthDataProvider(
          vaultService: ctx.read<VaultService>(),
          vitalsMonitorService: ctx.read<VitalsMonitorService>(),
          syncQueue: ctx.read<VitalsSyncQueue>(),
        ),
        update: (ctx, v, vitals, q, prev) =>
            (prev ??
                HealthDataProvider(
                  vaultService: v,
                  vitalsMonitorService: vitals,
                  syncQueue: q,
                ))
              ..updateDependencies(
                vaultService: v,
                vitalsMonitorService: vitals,
                syncQueue: q,
              ),
      ),
    ],
    child: MaterialApp(
      navigatorKey: navigatorKey,
      debugShowCheckedModeBanner: false,
      theme: ThemeData.dark().copyWith(
        scaffoldBackgroundColor: const Color(0xFF080B10),
      ),
      builder: (context, innerChild) {
        final mq = MediaQuery.of(context);
        return MediaQuery(
          data: mq.copyWith(disableAnimations: disableAnimations),
          child: innerChild ?? const SizedBox.shrink(),
        );
      },
      home: child,
    ),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage memoryVaultStorage;
  late InMemoryAuthTokenStorage memoryAuthStorage;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    UploadAnalysisScreenState.debugFilePickerOverride = null;
    memoryVaultStorage = InMemoryVaultStorage();
    memoryAuthStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(memoryVaultStorage);
  });

  tearDown(() {
    UploadAnalysisScreenState.debugFilePickerOverride = null;
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('AEGIS C4-D.3: Data & Consilium / Consilium Active UI Integration', () {
    testWidgets(
      '1-3. Data & Consilium: Empty -> Staged -> Active Scanning (OCR) -> Confirmed -> Verified/Ready; PDF/image staging, remove file, + ADD MORE FILES sends only new files, and OCR completion never leaves Data & Consilium',
      (WidgetTester tester) async {
        const patientId = 'pat_c4d3_1';
        const cycleId = 'cycle_c4d3_1';

        final uploadedBatches = <List<String>>[];
        final ocrCompleters = <Completer<void>>[];
        final confirmedMarkersOnServer = <Map<String, dynamic>>[];
        final serverDocs = <Map<String, dynamic>>[];

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'is_primary_consilium_in_flight': false,
                  'primary_consilium_status': 'idle',
                  'primary_consilium_stage': 'idle',
                  'primary_consilium_completed_specialists': [],
                  'primary_consilium_total_specialists': 8,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/intake/labs')) {
              final rawBody = latin1.decode(request.bodyBytes);
              final names = RegExp(r'filename="([^"]+)"')
                  .allMatches(rawBody)
                  .map((m) => m.group(1)!)
                  .toList();
              uploadedBatches.add(names);

              if (ocrCompleters.isNotEmpty) {
                final completer = ocrCompleters.removeAt(0);
                await completer.future;
              }

              if (uploadedBatches.length == 1) {
                confirmedMarkersOnServer.add({
                  'marker_key': 'hemoglobin',
                  'original_name': 'Hemoglobin',
                  'raw_value': '146',
                  'numeric_value': 146.0,
                  'unit': 'g/L',
                  'sample_date': '2026-11-30',
                });
                serverDocs.add({
                  'document_id': 'doc_1',
                  'file_sha256': sha256BytesHex(_samplePdfBytes(1)),
                  'document_status': 'processed',
                  'extracted_count': 1,
                  'has_error': false,
                });
              } else {
                confirmedMarkersOnServer.add({
                  'marker_key': 'ferritin',
                  'original_name': 'Ferritin',
                  'raw_value': '82',
                  'numeric_value': 82.0,
                  'unit': 'ng/mL',
                  'sample_date': '2026-11-30',
                });
                serverDocs.add({
                  'document_id': 'doc_2',
                  'file_sha256': sha256BytesHex(_samplePngBytes(99)),
                  'document_status': 'processed',
                  'extracted_count': 1,
                  'has_error': false,
                });
              }

              return http.Response(
                json.encode({
                  'status': 'success',
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'operation_id': 'op_${uploadedBatches.length}',
                  'idempotency_key': request.headers['Idempotency-Key'],
                  'extracted_count': confirmedMarkersOnServer.length,
                  'confirmed_markers': confirmedMarkersOnServer,
                  'unconfirmed_markers': [],
                  'documents': serverDocs,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/labs/state')) {
              final activeMap = <String, dynamic>{};
              for (final m in confirmedMarkersOnServer) {
                final k = m['marker_key'] as String;
                activeMap[k] = {
                  'marker_key': k,
                  'display_name': m['original_name'],
                  'value': m['raw_value'],
                  'numeric_value': m['numeric_value'],
                  'unit': m['unit'],
                  'sample_date': m['sample_date'],
                  'confirmation_status': 'confirmed',
                };
              }
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'ledger_version': uploadedBatches.length,
                  'active_markers': activeMap,
                  'observations_history': [],
                  'documents': serverDocs,
                }),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4D3TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // 1. State 1: Empty
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.byKey(const Key('data_consilium_header')), findsOneWidget);
        expect(find.text('AEGIS // CONSILIUM PREP'), findsOneWidget);
        expect(find.text('Data & Consilium'), findsOneWidget);
        expect(find.byKey(const Key('readiness_pill_profile')), findsOneWidget);
        expect(
          find.byKey(const Key('readiness_pill_vitals_ecg')),
          findsOneWidget,
        );
        expect(find.byKey(const Key('readiness_pill_labs')), findsOneWidget);
        expect(
          find.byKey(const Key('lab_vault_state_empty')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('neural_agents_standby_row')),
          findsOneWidget,
        );
        for (int i = 0; i < 8; i++) {
          expect(
            find.byKey(Key('neural_agent_standby_dot_$i')),
            findsOneWidget,
          );
        }

        // 2. Stage 2 files (1 PDF + 1 PNG), then remove the PNG
        final pdf1 = _samplePdfBytes(1);
        final pngRemove = _samplePngBytes(2);
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'blood_panel.pdf',
              size: pdf1.length,
              bytes: pdf1,
            ),
            PlatformFile(
              name: 'extra_scan.png',
              size: pngRemove.length,
              bytes: pngRemove,
            ),
          ]);
        };

        await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
        await tester.pump();

        // State 2: Staged
        expect(find.byKey(const Key('lab_vault_state_staged')), findsOneWidget);
        expect(find.text('blood_panel.pdf'), findsOneWidget);
        expect(find.text('extra_scan.png'), findsOneWidget);

        // Remove second staged file (`extra_scan.png`)
        await tester.tap(find.byKey(const Key('remove_staged_file_1')));
        await tester.pump();
        expect(find.byKey(const Key('staged_file_chip_0')), findsOneWidget);
        expect(find.text('extra_scan.png'), findsNothing);

        // Start OCR and pause in State 3: Active Scanning
        final firstOcrCompleter = Completer<void>();
        ocrCompleters.add(firstOcrCompleter);

        await tester.ensureVisible(
          find.byKey(const Key('labs_analyze_button')),
        );
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        // State 3: Active Scanning
        expect(
          find.byKey(const Key('lab_vault_state_scanning')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('ocr_scanning_technical_caption')),
          findsOneWidget,
        );

        // Complete OCR -> State 4: Confirmed (400 ms pulse) -> State 5: Verified / Ready
        firstOcrCompleter.complete();
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        await tester.pump(const Duration(milliseconds: 450));

        // State 5: Verified / Ready
        expect(
          find.byKey(const Key('lab_vault_state_verified')),
          findsOneWidget,
        );
        expect(find.text('1 pages extracted & merged'), findsOneWidget);
        expect(vault.activeLabMarkers.containsKey('hemoglobin'), isTrue);
        expect(uploadedBatches.single, equals(['blood_panel.pdf']));

        // Scenario 3: Server OCR confirmed does NOT leave Data & Consilium!
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(find.byType(AegisConsiliumScreen), findsNothing);

        // Scenario 2 continued: Tap `+ Add more pages` in Verified/Ready state and stage a new PNG + duplicate PDF
        final pngNew = _samplePngBytes(99);
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'blood_panel.pdf',
              size: pdf1.length,
              bytes: pdf1,
            ),
            PlatformFile(
              name: 'iron_panel.png',
              size: pngNew.length,
              bytes: pngNew,
            ),
          ]);
        };

        await tester.ensureVisible(
          find.byKey(const Key('labs_add_more_files_btn')),
        );
        await tester.tap(find.byKey(const Key('labs_add_more_files_btn')));
        await tester.pump();

        expect(find.text('iron_panel.png'), findsWidgets);
        expect(find.byKey(const Key('staged_file_chip_0')), findsOneWidget);
        expect(find.text('1 selected'), findsOneWidget);

        await tester.ensureVisible(
          find.byKey(const Key('labs_analyze_button')),
        );
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        await tester.pump(const Duration(milliseconds: 450));

        // Second OCR call ONLY sent the new file (`iron_panel.png`), never re-uploaded `blood_panel.pdf`!
        expect(uploadedBatches.length, 2);
        expect(uploadedBatches[0], equals(['blood_panel.pdf']));
        expect(uploadedBatches[1], equals(['iron_panel.png']));
        expect(find.text('2 pages extracted & merged'), findsOneWidget);
        expect(vault.activeLabMarkers.containsKey('hemoglobin'), isTrue);
        expect(vault.activeLabMarkers.containsKey('ferritin'), isTrue);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '4-6. Pending staged files or unconfirmed OCR blocks ACTIVATE CONSILIUM; manual marker confirmation & failed-doc retry work; cyan modal LAUNCH CONSILIUM sets launch intent with zero /run-primary calls from UploadAnalysisScreen',
      (WidgetTester tester) async {
        const patientId = 'pat_c4d3_4';
        const cycleId = 'cycle_c4d3_4';

        int uploadCallCount = 0;
        int confirmCallCount = 0;
        int runPrimaryCalls = 0;
        final uploadedBatches = <List<String>>[];

        final pdfGood = _samplePdfBytes(10);
        final pngBad = _samplePngBytes(20);
        final goodSha = sha256BytesHex(pdfGood);
        final badSha = sha256BytesHex(pngBad);

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'is_primary_consilium_in_flight': false,
                  'primary_consilium_status': 'idle',
                  'primary_consilium_stage': 'idle',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/run-primary')) {
              runPrimaryCalls++;
              return http.Response(
                json.encode({
                  'status': 'completed',
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'is_neo_reassessment': false,
                  'reassessment_status': 'activated',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/intake/labs')) {
              uploadCallCount++;
              final rawBody = latin1.decode(request.bodyBytes);
              uploadedBatches.add(
                RegExp(r'filename="([^"]+)"')
                    .allMatches(rawBody)
                    .map((m) => m.group(1)!)
                    .toList(),
              );

              if (uploadCallCount == 1) {
                return http.Response(
                  json.encode({
                    'status': 'partial_success',
                    'is_partial_success': true,
                    'patient_id': patientId,
                    'cycle_id': cycleId,
                    'operation_id': 'op_partial_1',
                    'idempotency_key': request.headers['Idempotency-Key'],
                    'extracted_count': 1,
                    'processed_documents_count': 1,
                    'failed_documents_count': 1,
                    'confirmed_markers': [
                      {
                        'marker_key': 'glucose',
                        'original_name': 'Glucose',
                        'raw_value': '5.1',
                        'numeric_value': 5.1,
                        'unit': 'mmol/L',
                        'sample_date': '2026-11-30',
                      }
                    ],
                    'unconfirmed_markers': [
                      {
                        'marker_key': 'tsh',
                        'original_name': 'TSH',
                        'raw_value': '2.1',
                        'numeric_value': 2.1,
                        'unit': 'mIU/L',
                        'sample_date': '2026-11-30',
                        'unconfirmed_reason': 'Blurred decimal point',
                      }
                    ],
                    'documents': [
                      {
                        'document_id': 'doc_good',
                        'file_sha256': goodSha,
                        'document_status': 'processed',
                        'extracted_count': 1,
                        'has_error': false,
                      },
                      {
                        'document_id': 'doc_bad',
                        'file_sha256': badSha,
                        'document_status': 'failed',
                        'extracted_count': 0,
                        'has_error': true,
                        'error_code': 'OCR_TIMEOUT',
                        'error_message': 'Page unreadable',
                      },
                    ],
                  }),
                  200,
                );
              } else {
                return http.Response(
                  json.encode({
                    'status': 'success',
                    'is_partial_success': false,
                    'patient_id': patientId,
                    'cycle_id': cycleId,
                    'operation_id': 'op_retry_2',
                    'idempotency_key': request.headers['Idempotency-Key'],
                    'extracted_count': 2,
                    'confirmed_markers': [
                      {
                        'marker_key': 'glucose',
                        'original_name': 'Glucose',
                        'raw_value': '5.1',
                        'numeric_value': 5.1,
                        'unit': 'mmol/L',
                        'sample_date': '2026-11-30',
                      },
                      {
                        'marker_key': 'crp',
                        'original_name': 'CRP',
                        'raw_value': '0.8',
                        'numeric_value': 0.8,
                        'unit': 'mg/L',
                        'sample_date': '2026-11-30',
                      },
                    ],
                    'unconfirmed_markers': [],
                    'documents': [
                      {
                        'document_id': 'doc_bad',
                        'file_sha256': badSha,
                        'document_status': 'processed',
                        'extracted_count': 1,
                        'has_error': false,
                      },
                    ],
                  }),
                  200,
                );
              }
            }
            if (path.endsWith('/api/v1/client/cascade/labs/manual-edit')) {
              confirmCallCount++;
              return http.Response(
                json.encode({
                  'status': 'success',
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/labs/state')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'ledger_version': uploadCallCount + confirmCallCount,
                  'active_markers': {
                    'glucose': {
                      'marker_key': 'glucose',
                      'display_name': 'Glucose',
                      'value': '5.1',
                      'numeric_value': 5.1,
                      'unit': 'mmol/L',
                      'sample_date': '2026-11-30',
                      'confirmation_status': 'confirmed',
                    },
                  },
                  'observations_history': [],
                  'documents': [],
                }),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );

        await tester.pumpWidget(
          ChangeNotifierProvider<VaultService>.value(
            value: vault,
            child: MaterialApp(
              home: UploadAnalysisScreen(
                apiClient: apiClient,
                authSessionManager: authManager,
                managedByRootGate: true,
              ),
            ),
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Initially EMPTY -> ACTIVATE CONSILIUM is blocked (shows Scenario A HUD on tap)
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsNothing,
        );
        expect(
          find.text('Upload lab report photos to start OCR'),
          findsOneWidget,
        );

        // Stage 2 files -> ACTIVATE CONSILIUM remains blocked while staged files await OCR (shows Scenario B HUD)
        UploadAnalysisScreenState.debugFilePickerOverride = () async {
          return FilePickerResult([
            PlatformFile(
              name: 'panel_good.pdf',
              size: pdfGood.length,
              bytes: pdfGood,
            ),
            PlatformFile(
              name: 'panel_bad.png',
              size: pngBad.length,
              bytes: pngBad,
            ),
          ]);
        };
        await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
        await tester.pump();

        await tester.ensureVisible(
          find.byKey(const Key('activate_consilium_button')),
        );
        await tester.pump();
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsNothing,
        );
        expect(
          find.text('Run OCR analysis to prepare Vault first'),
          findsOneWidget,
        );

        // Run first OCR -> returns partial failure + 1 unconfirmed marker
        await tester.ensureVisible(
          find.byKey(const Key('labs_analyze_button')),
        );
        await tester.tap(find.byKey(const Key('labs_analyze_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        await tester.pump(const Duration(milliseconds: 450));

        // Scenario 5: Manual confirmation of unconfirmed marker (`confirm_unconfirmed_marker_tsh`)
        expect(
          find.byKey(const Key('confirm_unconfirmed_marker_tsh')),
          findsOneWidget,
        );
        await tester.ensureVisible(
          find.byKey(const Key('confirm_unconfirmed_marker_tsh')),
        );
        await tester.tap(
          find.byKey(const Key('confirm_unconfirmed_marker_tsh')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        expect(confirmCallCount, 1);

        // Scenario 5 continued: Subset retry of failed document (`labs_retry_failed_docs_btn`)
        expect(
          find.byKey(const Key('labs_retry_failed_docs_btn')),
          findsOneWidget,
        );
        await tester.ensureVisible(
          find.byKey(const Key('labs_retry_failed_docs_btn')),
        );
        await tester.tap(find.byKey(const Key('labs_retry_failed_docs_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        if (find
            .byKey(const Key('labs_continue_editing_button'))
            .evaluate()
            .isNotEmpty) {
          await tester.tap(
            find.byKey(const Key('labs_continue_editing_button')),
          );
          await tester.pump();
          await tester.pump(const Duration(milliseconds: 250));
        }
        await tester.pump(const Duration(milliseconds: 450));

        // Verify subset retry sent ONLY the failed file (`panel_bad.png`)
        expect(uploadedBatches.length, 2);
        expect(uploadedBatches[1], equals(['panel_bad.png']));

        // Now all staged files are processed -> ACTIVATE CONSILIUM is enabled!
        final ElevatedButton activateBtn = tester.widget<ElevatedButton>(
          find.byKey(const Key('activate_consilium_button')),
        );
        expect(activateBtn.onPressed, isNotNull);

        // Scenario 6: Tap ACTIVATE CONSILIUM -> opens cyan confirmation modal -> tap LAUNCH CONSILIUM
        await tester.ensureVisible(
          find.byKey(const Key('activate_consilium_button')),
        );
        await tester.pump();
        await tester.tap(find.byKey(const Key('activate_consilium_button')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 160));

        expect(
          find.byKey(const Key('activate_consilium_confirmation_modal')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('launch_consilium_modal_button')),
          findsOneWidget,
        );

        await tester.tap(
          find.byKey(const Key('launch_consilium_modal_button')),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 160));

        // Verify launch intent was recorded in Vault and ZERO `/run-primary` calls were sent from UploadAnalysisScreen!
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleId), isTrue);
        expect(vault.pendingConsiliumOperation?.cycleId, equals(cycleId));
        expect(
          vault.pendingConsiliumOperation?.idempotencyKey,
          equals('run_primary_$cycleId'),
        );
        expect(runPrimaryCalls, 0);

        await tester.pumpWidget(const SizedBox.shrink());
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '7-8 & 11 & 13-15. Consilium Active: attaches in-flight without duplicate POST, 8 radar nodes reflect exact server completion order, Deputy/Chief stages progress accurately, completion shows CONSENSUS REACHED without auto-Atlas, survives cold restart, and OPEN HEALTH DASHBOARD opens Atlas + AthenaWelcomeSheet',
      (WidgetTester tester) async {
        const patientId = 'pat_c4d3_7';
        const cycleId = 'cycle_c4d3_7';

        int runPrimaryCalls = 0;
        String serverPrimaryStatus = 'in_flight';
        String serverPrimaryStage = 'specialists_running';
        List<String> serverCompletedSpecs = ['cvs', 'nervous', 'kidneys'];
        bool serverDeputyDone = false;
        bool serverChiefDone = false;
        bool serverCompleted = false;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': serverCompleted,
                  'is_primary_consilium_in_flight': !serverCompleted,
                  'primary_consilium_status': serverPrimaryStatus,
                  'primary_consilium_stage': serverPrimaryStage,
                  'primary_consilium_completed_specialists':
                      serverCompletedSpecs,
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': serverDeputyDone,
                  'primary_consilium_chief_completed': serverChiefDone,
                  'primary_consilium_in_flight_idempotency_key':
                      'run_primary_$cycleId',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/run-primary')) {
              runPrimaryCalls++;
              return http.Response(
                json.encode({
                  'status': 'completed',
                  'patient_id': patientId,
                  'cycle_id': cycleId,
                  'is_neo_reassessment': false,
                  'reassessment_status': 'activated',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(cycleId)),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycleId',
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4D3TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Screen 2: Consilium Active
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.text('AEGIS // CONSILIUM ACTIVE'), findsOneWidget);
        expect(find.byKey(const Key('consilium_central_radar')), findsOneWidget);
        expect(
          find.byKey(const Key('consilium_pipeline_tracker')),
          findsOneWidget,
        );
        expect(find.byKey(const Key('consilium_insight_card')), findsOneWidget);
        expect(
          find.byKey(const Key('consilium_background_notice')),
          findsOneWidget,
        );
        expect(
          find.text(
            'Analysis continues on the server if you leave the app. Check progress when you return.',
          ),
          findsOneWidget,
        );

        // Scenario 11 check: Because server is already in-flight, client attaches without sending a duplicate POST!
        expect(runPrimaryCalls, 0);

        // Scenario 7: Verify all 8 canonical radar nodes are rendered and ONLY the 3 server-confirmed specialists (`cvs`, `nervous`, `kidneys`) are marked completed
        for (final sysKey in const [
          'cvs',
          'gi_tract',
          'respiratory',
          'nervous',
          'musculoskeletal',
          'kidneys',
          'immune',
          'endocrine',
        ]) {
          expect(find.byKey(Key('radar_node_$sysKey')), findsOneWidget);
        }
        expect(find.byKey(const Key('radar_ring_deputy')), findsOneWidget);
        expect(find.byKey(const Key('radar_core_chief')), findsOneWidget);
        expect(find.text('3/8'), findsOneWidget);
        expect(find.text('3/8 organ systems evaluated'), findsOneWidget);
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_01_status'))))
              .data,
          equals('active'),
        );
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_02_status'))))
              .data,
          equals('queued'),
        );
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_03_status'))))
              .data,
          equals('queued'),
        );

        // Advance time by 2s with identical server response -> still 3/8!
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 50));
        expect(find.text('3/8'), findsOneWidget);
        expect(find.text('3/8 organ systems evaluated'), findsOneWidget);

        // Scenario 8: Server advances to `deputy_review` with all 8 specialists completed
        serverCompletedSpecs = [
          'cvs',
          'gi_tract',
          'respiratory',
          'nervous',
          'musculoskeletal',
          'kidneys',
          'immune',
          'endocrine',
        ];
        serverPrimaryStage = 'deputy_review';
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 50));

        expect(find.text('8/8 organ systems evaluated'), findsOneWidget);
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_01_status'))))
              .data,
          equals('done'),
        );
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_02_status'))))
              .data,
          equals('active'),
        );
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_03_status'))))
              .data,
          equals('queued'),
        );

        // Server advances to `chief_synthesis` (Deputy done, Chief active)
        serverDeputyDone = true;
        serverPrimaryStage = 'chief_synthesis';
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 50));

        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_02_status'))))
              .data,
          equals('done'),
        );
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_03_status'))))
              .data,
          equals('active'),
        );

        // Server advances to `finalizing` -> Stage 03 remains active (awaiting final confirmation, not done!)
        serverPrimaryStage = 'finalizing';
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 50));
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_03_status'))))
              .data,
          equals('active'),
        );
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsNothing);

        // Scenario 13: Server confirms full completion -> transitions to `AEGIS // CONSENSUS REACHED` without auto-Atlas
        serverChiefDone = true;
        serverCompleted = true;
        serverPrimaryStatus = 'completed';
        serverPrimaryStage = 'completed';

        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(
          find.byKey(const Key('consensus_reached_check_icon')),
          findsOneWidget,
        );
        expect(
          find.byKey(const Key('consensus_ready_subtitle')),
          findsOneWidget,
        );
        expect(find.text('Your health dashboard is ready'), findsOneWidget);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_03_status'))))
              .data,
          equals('done'),
        );

        // Wait 5 seconds -> ZERO automatic transition to AtlasScreen!
        await tester.pump(const Duration(seconds: 5));
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        await vault.flushPendingWrites();
        vault.dispose();

        // Scenario 14: Cold restart before tapping OPEN HEALTH DASHBOARD re-opens CONSENSUS REACHED
        final restartedVault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await restartedVault.initFuture;
        await restartedVault.setActivePatientId(patientId);

        await tester.pumpWidget(
          _buildC4D3TestGraph(
            vault: restartedVault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);
        expect(find.byType(AtlasScreen), findsNothing);

        // Scenario 15: Manual tap on OPEN HEALTH DASHBOARD opens AtlasScreen and triggers C4-G.4 reveal + AthenaWelcomeHud
        await tester.tap(find.byKey(const Key('goto_atlas_btn')));
        for (int i = 0; i < 25; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(
          restartedVault.isDashboardOpenConfirmedForCycle(cycleId),
          isTrue,
        );
        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
        expect(find.text('Clinical Map Active'), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        restartedVault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '9-10. Quality Gate failure shows failed stage & RETRY CONSILIUM (never false success); HTTP disconnect/timeout shows reconnecting banner and recovers via read-only polling without duplicate POST',
      (WidgetTester tester) async {
        const patientId = 'pat_c4d3_9';
        const cycleId = 'cycle_c4d3_9';

        int runPrimaryCalls = 0;
        final runPrimaryIdempotencyKeys = <String>[];
        bool simulateFailedStage = true;
        bool simulateDisconnectOnRunPrimary = false;
        bool simulatePollTimeout = false;
        bool serverCompleted = false;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
          if (path.endsWith('/api/v1/client/cascade/status')) {
            if (simulatePollTimeout) {
              throw TimeoutException('Status poll timed out');
            }
            if (simulateFailedStage) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'is_primary_consilium_in_flight': false,
                  'primary_consilium_status': 'failed',
                  'primary_consilium_stage': 'failed',
                  'primary_consilium_failed_stage': 'deputy_review',
                  'primary_consilium_error_code': 'QUALITY_GATE_REJECTED',
                  'primary_consilium_completed_specialists': [
                    'cvs',
                    'gi_tract',
                    'respiratory',
                    'nervous',
                    'musculoskeletal',
                    'kidneys',
                    'immune',
                    'endocrine',
                  ],
                  'primary_consilium_deputy_completed': false,
                  'primary_consilium_chief_completed': false,
                }),
                200,
              );
            }
            return http.Response(
              json.encode({
                'patient_id': patientId,
                'has_active_cycle': true,
                'active_cycle_id': cycleId,
                'has_preparatory_anamnesis': true,
                'is_primary_consilium_completed': serverCompleted,
                'is_primary_consilium_in_flight': !serverCompleted,
                'primary_consilium_status':
                    serverCompleted ? 'completed' : 'in_flight',
                'primary_consilium_stage':
                    serverCompleted ? 'completed' : 'chief_synthesis',
                'primary_consilium_completed_specialists': [
                  'cvs',
                  'gi_tract',
                  'respiratory',
                  'nervous',
                  'musculoskeletal',
                  'kidneys',
                  'immune',
                  'endocrine',
                ],
                'primary_consilium_deputy_completed': true,
                'primary_consilium_chief_completed': serverCompleted,
              }),
              200,
            );
          }
          if (path.endsWith('/api/v1/client/cascade/run-primary')) {
            runPrimaryCalls++;
            runPrimaryIdempotencyKeys.add(
              request.headers['Idempotency-Key'] ?? '',
            );
            if (simulateDisconnectOnRunPrimary) {
              simulateFailedStage = false;
              simulatePollTimeout = true;
              throw TimeoutException('HTTP connection dropped during run-primary');
            }
            return http.Response(
              json.encode({
                'status': 'completed',
                'patient_id': patientId,
                'cycle_id': cycleId,
                'is_neo_reassessment': false,
                'reassessment_status': 'activated',
              }),
              200,
            );
          }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(cycleId)),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycleId',
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4D3TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Scenario 9: Deputy Quality Gate failure -> Stage 02 shows failed, RETRY CONSILIUM button visible
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_01_status'))))
              .data,
          equals('done'),
        );
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_02_status'))))
              .data,
          equals('failed'),
        );
        expect(find.byKey(const Key('retry_consilium_btn')), findsOneWidget);
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsNothing);

        // Scenario 10: User taps RETRY CONSILIUM -> POST /run-primary drops/times out,
        // screen displays reconnecting banner and continues read-only status polling!
        simulateDisconnectOnRunPrimary = true;

        await tester.tap(find.byKey(const Key('retry_consilium_btn')));
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(runPrimaryCalls, 1);
        expect(
          runPrimaryIdempotencyKeys.single,
          equals('run_primary_$cycleId'),
        );
        expect(
          find.byKey(const Key('consilium_reconnecting_banner')),
          findsOneWidget,
        );

        // Now network recovers and backend completes in the background
        simulatePollTimeout = false;
        serverCompleted = true;

        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 100));

        // Completed via read-only polling without sending a second POST /run-primary!
        expect(runPrimaryCalls, 1);
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '12. Neo two-phase flow: prepared -> activate-neo -> activated (prepared is never treated as CONSENSUS REACHED until activate-neo succeeds)',
      (WidgetTester tester) async {
        const patientId = 'pat_c4d3_12';
        const prevCycleId = 'cycle_prev_12';
        const neoCycleId = 'cycle_neo_12';

        final activateNeoCompleter = Completer<void>();
        int activateNeoCalls = 0;
        int runPrimaryCalls = 0;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': neoCycleId,
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': true,
                  'reassessment_status': 'prepared',
                  'primary_consilium_status': 'prepared',
                  'primary_consilium_stage': 'prepared',
                  'primary_consilium_completed_specialists': [
                    'cvs',
                    'gi_tract',
                    'respiratory',
                    'nervous',
                    'musculoskeletal',
                    'kidneys',
                    'immune',
                    'endocrine',
                  ],
                  'primary_consilium_deputy_completed': true,
                  'primary_consilium_chief_completed': true,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/activate-neo')) {
              activateNeoCalls++;
              await activateNeoCompleter.future;
              return http.Response(
                json.encode({
                  'success': true,
                  'status': 'activated',
                  'cycle_id': neoCycleId,
                  'reassessment_status': 'activated',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/client/cascade/run-primary')) {
              runPrimaryCalls++;
              return http.Response('{}', 500);
            }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(neoCycleId)),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await vault.prepareForNeoReassessment(
          newCycleId: neoCycleId,
          previousCycleId: prevCycleId,
          expectedPatientId: patientId,
        );
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: neoCycleId,
          patientId: patientId,
        );
        await vault.markConsiliumLaunchedForCycle(
          cycleId: neoCycleId,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$neoCycleId',
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        await tester.pumpWidget(
          _buildC4D3TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // While Neo is `prepared` and `activate-neo` is in-flight, screen MUST NOT show CONSENSUS REACHED!
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(activateNeoCalls, 1);
        expect(runPrimaryCalls, 0);
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsNothing);
        expect(find.byKey(const Key('goto_atlas_btn')), findsNothing);
        expect(
          (tester.widget<Text>(
                  find.byKey(const Key('pipeline_stage_03_status'))))
              .data,
          equals('active'),
        );

        // Complete `activate-neo` -> now transitions to CONSENSUS REACHED
        activateNeoCompleter.complete();
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(find.byKey(const Key('goto_atlas_btn')), findsOneWidget);
        expect(vault.needsNeoWelcome, isTrue);

        // Tap OPEN HEALTH DASHBOARD -> opens Atlas cleanly (C4-G.4 unified reveal + AthenaWelcomeHud if first briefing)
        await tester.tap(find.byKey(const Key('goto_atlas_btn')));
        for (int i = 0; i < 25; i++) {
          await tester.pump(const Duration(milliseconds: 200));
        }

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(find.text('AEGIS // ATHENA BRIEFING'), findsOneWidget);
        expect(find.text('MEET ATHENA'), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '16-18. Patient/cycle switch fencing, single RootGateScreen ModalRoute invariant, and 550ms Fade-Through AnimatedSwitcher stability across rapid transitions & reduceMotion',
      (WidgetTester tester) async {
        const patientA = 'pat_c4d3_16A';
        const patientB = 'pat_c4d3_16B';
        const deviceId = 'dev_c4d3_16';
        const cycleA = 'cycle_c4d3_16A';
        const cycleB = 'cycle_c4d3_16B';

        final delayedStatusCompleter = Completer<void>();
        bool delayStatusForPatientA = false;
        AuthSessionManager? authRef;

        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/client/cascade/status')) {
              final currentPat =
                  authRef?.confirmedAttributionPatientId ?? patientA;
              if (currentPat == patientA && delayStatusForPatientA) {
                await delayedStatusCompleter.future;
                return http.Response(
                  json.encode({
                    'patient_id': patientA,
                    'has_active_cycle': true,
                    'active_cycle_id': cycleA,
                    'has_preparatory_anamnesis': true,
                    'is_primary_consilium_completed': true,
                    'primary_consilium_status': 'completed',
                    'primary_consilium_stage': 'completed',
                  }),
                  200,
                );
              }
              return http.Response(
                json.encode({
                  'patient_id': currentPat,
                  'has_active_cycle': true,
                  'active_cycle_id': currentPat == patientA ? cycleA : cycleB,
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'primary_consilium_status': 'idle',
                  'primary_consilium_stage': 'idle',
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(cycleA)),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientA,
          deviceId: deviceId,
        );
        authRef = authManager;

        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientA);
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleA,
          patientId: patientA,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        final navKey = GlobalKey<NavigatorState>();
        await tester.pumpWidget(
          _buildC4D3TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            navigatorKey: navKey,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));

        // Scenario 17 & 18: Verify single RootGateScreen ModalRoute and 550ms Fade-Through AnimatedSwitcher
        final initialRoute = RootGateScreen.findMountedRouteIn(
          navKey.currentState!,
        );
        expect(initialRoute, isNotNull);

        final switcher = tester.widget<AnimatedSwitcher>(
          find.byKey(const Key('root_gate_fade_through_switcher')),
        );
        expect(switcher.duration, equals(const Duration(milliseconds: 550)));
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);

        // Transition Data & Consilium (labs) -> Consilium Active (primaryConsilium)
        delayStatusForPatientA = true;
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleA,
          expectedPatientId: patientA,
          idempotencyKey: 'run_primary_$cycleA',
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 300));
        await tester.pump(const Duration(milliseconds: 300));

        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(
          identical(
            RootGateScreen.findMountedRouteIn(navKey.currentState!),
            initialRoute,
          ),
          isTrue,
        );

        // Scenario 16: Switch active patient while patientA's status request is in-flight
        final nowUtc = DateTime.now().toUtc();
        final sessionB = AuthSession(
          accessToken: _jwt(patientId: patientB, deviceId: deviceId),
          refreshToken: 'ref_$patientB',
          expiresIn: 7200,
          expiresAt: nowUtc.add(const Duration(hours: 2)),
          refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
          patientId: patientB,
          deviceId: deviceId,
          scope: AegisScopes.standardDeviceScopes.join(' '),
        );
        authManager.setSessionForTesting(
          sessionB,
          status: AuthSessionStatus.authenticated,
        );
        await vault.setActivePatientId(patientB);
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleB,
          patientId: patientB,
        );

        // Complete patientA's delayed status -> must be fenced and discarded without polluting patientB!
        delayedStatusCompleter.complete();
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 600));

        expect(vault.activePatientId, equals(patientB));
        expect(vault.consiliumCycleId, isNot(equals(cycleA)));
        expect(vault.isConsiliumAwaitingDashboardOpenForCycle(cycleA), isFalse);
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);

        // Scenario 18 continued: Rapid transitions labs -> primaryConsilium -> atlas
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleB,
          expectedPatientId: patientB,
          idempotencyKey: 'run_primary_$cycleB',
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        await vault.recordClientReports(
          cycleId: cycleB,
          reports: _sampleReportModels(cycleB),
          expectedPatientId: patientB,
          confirmDashboardOpen: false,
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        await vault.confirmDashboardOpenForCycle(
          cycleId: cycleB,
          expectedPatientId: patientB,
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 600));

        expect(find.byType(AtlasScreen), findsOneWidget);
        expect(
          identical(
            RootGateScreen.findMountedRouteIn(navKey.currentState!),
            initialRoute,
          ),
          isTrue,
        );

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      '19. Viewport responsiveness (360x640 and 390x844) & reduceMotion verification across Data & Consilium, Consilium Active, and Consensus Reached',
      (WidgetTester tester) async {
        const patientId = 'pat_c4d3_golden';
        const cycleId = 'cycle_c4d3_golden';

        bool serverInFlight = false;
        bool serverCompleted = false;
        final apiClient = AegisApiClient(
          client: MockClient((request) async {
            final path = request.url.path;
            if (path.endsWith('/api/v1/client/cascade/status')) {
              return http.Response(
                json.encode({
                  'patient_id': patientId,
                  'has_active_cycle': true,
                  'active_cycle_id': cycleId,
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': serverCompleted,
                  'is_primary_consilium_in_flight':
                      serverInFlight && !serverCompleted,
                  'primary_consilium_status': serverCompleted
                      ? 'completed'
                      : (serverInFlight ? 'in_flight' : 'idle'),
                  'primary_consilium_stage': serverCompleted
                      ? 'completed'
                      : (serverInFlight ? 'specialists_running' : 'idle'),
                  'primary_consilium_completed_specialists': serverCompleted
                      ? [
                          'cvs',
                          'gi_tract',
                          'respiratory',
                          'nervous',
                          'musculoskeletal',
                          'kidneys',
                          'immune',
                          'endocrine',
                        ]
                      : (serverInFlight
                          ? ['cvs', 'nervous', 'kidneys', 'endocrine', 'immune']
                          : []),
                  'primary_consilium_total_specialists': 8,
                  'primary_consilium_deputy_completed': serverCompleted,
                  'primary_consilium_chief_completed': serverCompleted,
                  'primary_consilium_in_flight_idempotency_key':
                      serverInFlight ? 'run_primary_$cycleId' : null,
                }),
                200,
              );
            }
            if (path.endsWith('/api/v1/reports/client')) {
              return http.Response(
                json.encode(_sampleReportsJson(cycleId)),
                200,
              );
            }
            return http.Response('{}', 200);
          }),
        );

        final authManager = await _createAuthenticatedSession(
          authStorage: memoryAuthStorage,
          apiClient: apiClient,
          patientId: patientId,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authManager,
        );
        await vault.initFuture;
        await vault.setActivePatientId(patientId);
        await _seedCompletedM1AndTelemetry(
          vault,
          cycleId: cycleId,
          patientId: patientId,
        );

        final syncQueue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: authManager,
          enforcePatientIsolation: true,
        );
        await syncQueue.init();

        // Verify 360x640 compact viewport renders without overflow
        tester.view.physicalSize = const Size(360, 640);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        await tester.pumpWidget(
          _buildC4D3TestGraph(
            vault: vault,
            authManager: authManager,
            apiClient: apiClient,
            syncQueue: syncQueue,
            disableAnimations: true,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        expect(tester.takeException(), isNull);

        // Verify AnimatedSwitcher respects reduceMotion (Duration.zero)
        final switcher = tester.widget<AnimatedSwitcher>(
          find.byKey(const Key('root_gate_fade_through_switcher')),
        );
        expect(switcher.duration, equals(Duration.zero));

        await tester.runAsync(() async {
          Future<void> loadFamily(String family, List<String> paths) async {
            final loader = FontLoader(family);
            bool loadedAny = false;
            for (final p in paths) {
              final file = File(p);
              if (file.existsSync()) {
                final bytes = await file.readAsBytes();
                loader.addFont(
                  Future<ByteData>.value(
                    ByteData.view(Uint8List.fromList(bytes).buffer),
                  ),
                );
                loadedAny = true;
              }
            }
            if (loadedAny) {
              await loader.load();
            }
          }

          await loadFamily('Courier', const [
            r'C:\Windows\Fonts\consola.ttf',
            r'C:\Windows\Fonts\consolab.ttf',
          ]);
          await loadFamily('Roboto', const [
            r'C:\Windows\Fonts\segoeui.ttf',
            r'C:\Windows\Fonts\segoeuib.ttf',
            r'C:\Windows\Fonts\segoeuii.ttf',
          ]);
          final flutterRoot = Platform.environment['FLUTTER_ROOT'];
          if (flutterRoot != null && flutterRoot.isNotEmpty) {
            await loadFamily('MaterialIcons', [
              '$flutterRoot${Platform.pathSeparator}bin${Platform.pathSeparator}cache${Platform.pathSeparator}artifacts${Platform.pathSeparator}material_fonts${Platform.pathSeparator}MaterialIcons-Regular.otf',
            ]);
          }
        });

        // Switch to standard 390x844 mobile viewport
        tester.view.physicalSize = const Size(390, 844);
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        expect(find.byType(UploadAnalysisScreen), findsOneWidget);
        expect(tester.takeException(), isNull);

        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/c4d3_1_data_consilium.png'),
        );

        // Transition to Consilium Active
        serverInFlight = true;
        await vault.markConsiliumLaunchedForCycle(
          cycleId: cycleId,
          expectedPatientId: patientId,
          idempotencyKey: 'run_primary_$cycleId',
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 50));
        expect(find.byType(AegisConsiliumScreen), findsOneWidget);
        expect(tester.takeException(), isNull);

        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/c4d3_2_consilium_active.png'),
        );

        // Transition to Consensus Reached
        serverCompleted = true;
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 100));
        expect(find.text('AEGIS // CONSENSUS REACHED'), findsOneWidget);
        expect(tester.takeException(), isNull);

        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/c4d3_3_consensus_reached.png'),
        );

        await tester.pumpWidget(const SizedBox.shrink());
        syncQueue.dispose();
        vault.dispose();
        authManager.dispose();
        apiClient.close();
      },
    );
  });
}
