import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';
import 'dart:ui' as ui;

import 'package:aegis_health/main.dart';
import 'package:aegis_health/models/health_dashboard_models.dart';
import 'package:aegis_health/screens/doctor_document_view_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/clinical_document_downloader.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/clinical_reports_hud.dart';
import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

final String _kFramesDir =
    Platform.environment['AEGIS_CLINICAL_REPORTS_FRAMES_DIR'] ??
        '${Directory.systemTemp.path}${Platform.pathSeparator}aegis_clinical_reports_frames';

final Uint8List _kSamplePdfBytes = Uint8List.fromList(
  utf8.encode(
    '%PDF-1.4\n'
    '1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n'
    '2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n'
    '3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >> endobj\n'
    '%%EOF\n',
  ),
);

String _jwt({required String patientId, required String deviceId}) {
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

Map<String, dynamic> _overallReportJson({
  required String cycleId,
  required String title,
  required String summary,
  required String reportDate,
  required String stage,
  List<String> highlights = const <String>[],
  int version = 1,
}) {
  return <String, dynamic>{
    'report_id': 'rep_${cycleId}_overall_v$version',
    'cycle_id': cycleId,
    'model': 'gemini-3.1-pro-preview',
    'report_type': 'user_overall_report',
    'privacy_level': 'client_facing',
    'version': version,
    'content': <String, dynamic>{
      'title': title,
      'summary': summary,
      'report_date': reportDate,
      'highlights': highlights,
      'metrics': <String, dynamic>{'consilium_stage': stage},
      'entries': const <dynamic>[],
    },
    'created_at': '${reportDate}T10:00:00Z',
  };
}

List<Map<String, dynamic>> _eightSystemReportsJson({
  required String cycleId,
  required String stage,
  required String reportDate,
  String? sprintId,
}) {
  const Map<OrganSystemId, SystemStatus> statuses = <OrganSystemId, SystemStatus>{
    OrganSystemId.nervous: SystemStatus.optimal,
    OrganSystemId.respiratory: SystemStatus.optimal,
    OrganSystemId.giTract: SystemStatus.attention,
    OrganSystemId.immuneBlood: SystemStatus.optimal,
    OrganSystemId.endocrine: SystemStatus.noData,
    OrganSystemId.cardiovascular: SystemStatus.attention,
    OrganSystemId.renal: SystemStatus.optimal,
    OrganSystemId.musculoskeletal: SystemStatus.priority,
  };
  return OrganSystemId.values.map((OrganSystemId id) {
    final status = statuses[id] ?? SystemStatus.optimal;
    return <String, dynamic>{
      'report_id':
          'rep_${cycleId}_${sprintId ?? 'base'}_${id.vaultLegacyKey}',
      'cycle_id': cycleId,
      if (sprintId != null) 'sprint_id': sprintId,
      'model': 'gemini-3.6-flash',
      'report_type': 'system_user_report_${id.vaultLegacyKey}',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': <String, dynamic>{
        'title': '${id.displayName} Synthesis',
        'summary': 'SYSTEM_ONLY_MARKER_${id.canonicalId} for $cycleId.',
        'report_date': reportDate,
        'system_key': id.vaultLegacyKey,
        'dashboard_system_id': id.canonicalId,
        'system_status': status.name,
        'highlights': const <String>[],
        'metrics': <String, dynamic>{
          'consilium_stage': stage,
          'system_status': status.name,
          'dashboard_system_id': id.canonicalId,
        },
        'entries': const <dynamic>[],
      },
      'created_at': '${reportDate}T10:00:00Z',
    };
  }).toList();
}

Map<String, dynamic> _weeklyOverallJson({
  required String cycleId,
  required int weekNumber,
  required String reportDate,
  required String summary,
  List<String> highlights = const <String>[],
  int version = 1,
}) {
  final sprintId = 'sprint_${cycleId}_w$weekNumber';
  return <String, dynamic>{
    'report_id': 'rep_${sprintId}_overall_v$version',
    'cycle_id': cycleId,
    'sprint_id': sprintId,
    'model': 'gemini-3.1-pro-preview',
    'report_type': 'weekly_user_overall_report',
    'privacy_level': 'client_facing',
    'version': version,
    'content': <String, dynamic>{
      'title': 'Week ${weekNumber.toString().padLeft(2, '0')} Report',
      'summary': summary,
      'report_date': reportDate,
      'highlights': highlights,
      'metrics': <String, dynamic>{
        'sprint_number': weekNumber,
        'consilium_stage': 'weekly_consilium',
      },
      'entries': const <dynamic>[],
    },
    'created_at': '${reportDate}T12:00:00Z',
  };
}

Map<String, dynamic> _referralDocJson({
  required String reportId,
  required String cycleId,
  required String sprintId,
  required String title,
  required String reportDate,
  String urgency = 'priority',
}) {
  return <String, dynamic>{
    'report_id': reportId,
    'cycle_id': cycleId,
    'sprint_id': sprintId,
    'referral_id': 'ref_$reportId',
    'created_at_utc': '${reportDate}T14:00:00Z',
    'report_date': reportDate,
    'title': title,
    'available_formats': <String>['pdf', 'docx', 'md'],
    'summary': 'Structured specialist summary prepared by Chief Argon.',
    'urgency': urgency,
    'target_specialties': <String>['Cardiology'],
    'cycle_status': 'active',
    'document_version': 1,
  };
}

class _SummaryMockBackend {
  String activePatientId = 'pat_alpha';
  String activeCycleId = 'cycle_initial_1';
  String activeCycleStatus = 'active';
  bool isNeoReassessment = false;
  String? reassessmentStatus;
  String? previousCycleId;
  bool isPrimaryCompleted = true;

  /// CycleId -> list of client_facing reports returned by `GET /api/v1/reports/client`
  final Map<String, List<Map<String, dynamic>>> reportsByCycle = {};

  /// PatientId -> list of referral documents returned by `GET /api/v1/client/referral/documents`
  final Map<String, List<Map<String, dynamic>>> documentsByPatient = {};

  /// ReportId -> PatientId owner for Anti-IDOR enforcement on detail & PDF export
  final Map<String, String> documentOwnerByReportId = {};

  int postCallCount = 0;
  int exportPdfCallCount = 0;
  String? lastExportAuthHeader;
  String? lastExportUrl;

  http.Client createClient() {
    return MockClient((http.Request request) async {
      final path = request.url.path;
      final method = request.method.toUpperCase();
      if (method == 'POST') {
        postCallCount++;
      }

      // Extract patient_id from JWT payload (matches server auth behavior)
      final authHeader = request.headers['authorization'] ??
          request.headers['Authorization'] ??
          '';
      String reqPatientId = activePatientId;
      if (authHeader.startsWith('Bearer ')) {
        final parts = authHeader.substring(7).split('.');
        if (parts.length == 3) {
          final norm = base64Url.normalize(parts[1]);
          final decoded =
              json.decode(utf8.decode(base64Url.decode(norm))) as Map;
          reqPatientId = decoded['patient_id']?.toString() ?? activePatientId;
        }
      }

      if (method == 'GET' && path == '/api/v1/client/cascade/status') {
        final cycleReports = reportsByCycle[activeCycleId] ?? const [];
        final weeklies = cycleReports
            .where((r) => r['report_type'] == 'weekly_user_overall_report')
            .toList();
        int? latestWeek;
        String? latestSprintId;
        for (final w in weeklies) {
          final m = (w['content'] as Map)['metrics'] as Map? ?? const {};
          final n = (m['sprint_number'] as num?)?.toInt() ?? 1;
          if (latestWeek == null || n >= latestWeek) {
            latestWeek = n;
            latestSprintId = w['sprint_id'] as String?;
          }
        }
        return http.Response(
          json.encode(<String, dynamic>{
            'patient_id': reqPatientId,
            'device_id': 'dev_$reqPatientId',
            'has_active_cycle': true,
            'active_cycle_id': activeCycleId,
            'has_preparatory_anamnesis': true,
            'has_preparatory_vitals': true,
            'has_preparatory_labs': true,
            'has_preparatory_ecg': true,
            'is_consilium_ready': true,
            'is_primary_consilium_completed': isPrimaryCompleted,
            'is_weekly_consilium_completed': latestWeek != null,
            'current_weekly_sprint_id': latestSprintId,
            'weekly_sprint_number': latestWeek,
            'can_start_next_sprint': false,
            'is_neo_reassessment': isNeoReassessment,
            'reassessment_status': reassessmentStatus,
            'active_cycle_status': activeCycleStatus,
            if (previousCycleId != null) 'previous_cycle_id': previousCycleId,
            'has_active_referral': false,
            'referral_status': const {'has_active_referral': false, 'status': 'none'},
          }),
          200,
          headers: const {'content-type': 'application/json'},
        );
      }

      if (method == 'GET' && path == '/api/v1/reports/client') {
        final cid = request.url.queryParameters['cycle_id'] ?? '';
        // Unactivated NEO returns [] just like real backend routers/reports.py:36
        if (cid == activeCycleId && activeCycleStatus == 'pending_reassessment') {
          return http.Response(
            json.encode(const <dynamic>[]),
            200,
            headers: const {'content-type': 'application/json'},
          );
        }
        return http.Response(
          json.encode(reportsByCycle[cid] ?? const <dynamic>[]),
          200,
          headers: const {'content-type': 'application/json'},
        );
      }

      if (method == 'GET' && path == '/api/v1/client/labs/state') {
        return http.Response(
          json.encode(<String, dynamic>{
            'cycle_id': activeCycleId,
            'ledger_version': 1,
            'total_markers': 0,
            'active_markers': const <dynamic>[],
            'has_unreviewed_lab_changes': false,
          }),
          200,
          headers: const {'content-type': 'application/json'},
        );
      }

      if (method == 'GET' && path == '/api/v1/client/referral/documents') {
        final docs = documentsByPatient[reqPatientId] ?? const <Map<String, dynamic>>[];
        return http.Response(
          json.encode(<String, dynamic>{
            'patient_id': reqPatientId,
            'total_count': docs.length,
            'documents': docs,
          }),
          200,
          headers: const {'content-type': 'application/json'},
        );
      }

      final exportMatch = RegExp(
        r'^/api/v1/client/referral/documents/([^/]+)/export$',
      ).firstMatch(path);
      if (method == 'GET' && exportMatch != null) {
        final reportId = exportMatch.group(1)!;
        final owner = documentOwnerByReportId[reportId];
        if (owner != reqPatientId) {
          return http.Response(
            json.encode({'detail': 'Referral document not found.'}),
            404,
            headers: const {'content-type': 'application/json'},
          );
        }
        exportPdfCallCount++;
        lastExportAuthHeader = authHeader;
        lastExportUrl = request.url.toString();
        return http.Response.bytes(
          _kSamplePdfBytes,
          200,
          headers: const {'content-type': 'application/pdf'},
        );
      }

      final detailMatch = RegExp(
        r'^/api/v1/client/referral/documents/([^/]+)$',
      ).firstMatch(path);
      if (method == 'GET' && detailMatch != null) {
        final reportId = detailMatch.group(1)!;
        final owner = documentOwnerByReportId[reportId];
        if (owner != reqPatientId) {
          return http.Response(
            json.encode({'detail': 'Referral document not found.'}),
            404,
            headers: const {'content-type': 'application/json'},
          );
        }
        return http.Response(
          json.encode(<String, dynamic>{
            'report_id': reportId,
            'cycle_id': activeCycleId,
            'referral_id': 'ref_$reportId',
            'created_at_utc': '2026-12-01T14:00:00Z',
            'report_date': '2026-12-01',
            'title': 'Cardiology Observation Summary',
            'urgency': 'priority',
            'target_specialties': <String>['Cardiology'],
            'executive_summary': 'Elevated recovery pulse trend reviewed.',
            'sections': <Map<String, dynamic>>[
              {
                'section_key': 'clinical_reason',
                'title': 'Reason for Medical Consultation',
                'body': 'Sustained post-exertion heart rate elevation.',
              },
            ],
            'rendered_english_markdown': '# Cardiology Observation Summary\n',
            'disclaimer': 'Informational summary only.',
          }),
          200,
          headers: const {'content-type': 'application/json'},
        );
      }

      if (method == 'GET' && path == '/api/v1/client/chat/athena/history') {
        return http.Response(
          json.encode(<String, dynamic>{
            'cycle_id': activeCycleId,
            'chat_id': 'chat_${activeCycleId}_w1',
            'thread_status': 'active',
            'messages': const <dynamic>[],
          }),
          200,
          headers: const {'content-type': 'application/json'},
        );
      }

      return http.Response(
        json.encode({'status': 'ok'}),
        200,
        headers: const {'content-type': 'application/json'},
      );
    });
  }
}

class _AtlasTestRig {
  _AtlasTestRig({
    required this.backend,
    required this.vaultStorage,
    required this.tokenStorage,
    required this.patientId,
    this.customPdfSaver,
  });

  final _SummaryMockBackend backend;
  final InMemoryVaultStorage vaultStorage;
  final InMemoryAuthTokenStorage tokenStorage;
  final String patientId;
  final ClinicalDocumentSaveOverride? customPdfSaver;

  late final VaultService vault;
  late final TimeService timeService;
  late final VitalsMonitorService vitalsMonitor;
  late final AegisApiClient apiClient;
  late final AuthSessionManager authManager;
  late final VitalsSyncQueue syncQueue;
  late final HealthDataProvider healthProvider;

  Future<void> init({bool seedBriefingSeen = true}) async {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    final nowUtc = DateTime.now().toUtc();
    final String deviceId = 'dev_$patientId';
    await tokenStorage.saveSession(
      AuthSession(
        accessToken: _jwt(patientId: patientId, deviceId: deviceId),
        refreshToken: 'rt_$patientId',
        expiresIn: 7200,
        expiresAt: nowUtc.add(const Duration(hours: 2)),
        refreshExpiresAt: nowUtc.add(const Duration(days: 7)),
        patientId: patientId,
        deviceId: deviceId,
        scope: AegisScopes.standardDeviceScopes.join(' '),
      ),
    );

    apiClient = AegisApiClient(
      baseUrl: 'http://127.0.0.1:8080',
      client: backend.createClient(),
    );
    authManager = AuthSessionManager(
      apiClient: apiClient,
      storage: tokenStorage,
    );
    await authManager.initialize();

    timeService = TimeService();
    vault = VaultService(storage: vaultStorage);
    vault.bindAuthSessionManager(authManager);
    await vault.setActivePatientId(patientId);
    if (seedBriefingSeen) {
      await vault.markAthenaBriefingSeen();
    }

    vitalsMonitor = VitalsMonitorService(timeService, vault);
    vitalsMonitor.bindApiClient(apiClient);
    vitalsMonitor.bindAuthSessionManager(authManager);
    syncQueue = VitalsSyncQueue(
      apiClient: apiClient,
      authSessionManager: authManager,
      enforcePatientIsolation: true,
    );
    vitalsMonitor.bindSyncQueue(syncQueue);
    healthProvider = HealthDataProvider(
      vitalsMonitorService: vitalsMonitor,
      syncQueue: syncQueue,
      vaultService: vault,
    );
  }

  Widget buildApp({GlobalKey? captureKey}) {
    final screen = AtlasScreen(
      debugToolsEnabledOverride: false,
      customPdfSaver: customPdfSaver,
    );
    return MultiProvider(
      providers: [
        ChangeNotifierProvider<VaultService>.value(value: vault),
        ChangeNotifierProvider<TimeService>.value(value: timeService),
        ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsMonitor),
        Provider<AegisApiClient>.value(value: apiClient),
        ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
        ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
        ChangeNotifierProvider<HealthDataProvider>.value(value: healthProvider),
      ],
      child: MaterialApp(
        key: ValueKey<String>('app_$patientId'),
        debugShowCheckedModeBanner: false,
        theme: ThemeData.dark(useMaterial3: true),
        home: captureKey != null
            ? RepaintBoundary(key: captureKey, child: screen)
            : screen,
      ),
    );
  }

  void dispose() {
    healthProvider.dispose();
    syncQueue.dispose();
    vitalsMonitor.dispose();
    authManager.dispose();
    vault.dispose();
    apiClient.close();
  }
}

Future<void> _captureFrame(
  WidgetTester tester,
  GlobalKey key,
  String fileName,
) async {
  final dir = Directory(_kFramesDir);
  if (!dir.existsSync()) {
    dir.createSync(recursive: true);
  }
  await tester.runAsync(() async {
    final boundary =
        key.currentContext!.findRenderObject()! as RenderRepaintBoundary;
    final ui.Image image = await boundary.toImage(pixelRatio: 2.0);
    final ByteData? byteData = await image.toByteData(
      format: ui.ImageByteFormat.png,
    );
    if (byteData != null) {
      final file = File('${dir.path}${Platform.pathSeparator}$fileName');
      await file.writeAsBytes(byteData.buffer.asUint8List(), flush: true);
    }
    image.dispose();
  });
}

Future<void> _loadRealTestFonts() async {
  Future<void> loadFamily(String family, List<String> paths) async {
    final loader = FontLoader(family);
    bool addedAny = false;
    for (final path in paths) {
      final file = File(path);
      if (file.existsSync()) {
        final bytes = await file.readAsBytes();
        loader.addFont(Future<ByteData>.value(ByteData.sublistView(bytes)));
        addedAny = true;
      }
    }
    if (addedAny) {
      await loader.load();
    }
  }

  final String? flutterRoot = Platform.environment['FLUTTER_ROOT'];
  final String matDir = flutterRoot != null && flutterRoot.isNotEmpty
      ? '$flutterRoot${Platform.pathSeparator}bin${Platform.pathSeparator}cache${Platform.pathSeparator}artifacts${Platform.pathSeparator}material_fonts'
      : '';
  if (matDir.isNotEmpty) {
    await loadFamily('Roboto', <String>[
      '$matDir${Platform.pathSeparator}Roboto-Regular.ttf',
      '$matDir${Platform.pathSeparator}Roboto-Medium.ttf',
      '$matDir${Platform.pathSeparator}Roboto-Bold.ttf',
    ]);
    await loadFamily('MaterialIcons', <String>[
      '$matDir${Platform.pathSeparator}MaterialIcons-Regular.otf',
    ]);
  }
  await loadFamily('monospace', <String>[
    r'C:\Windows\Fonts\consola.ttf',
    r'C:\Windows\Fonts\consolab.ttf',
  ]);
}

Future<void> _precacheAnatomyAsset(WidgetTester tester, GlobalKey key) async {
  await tester.runAsync(() async {
    final ctx = key.currentContext;
    if (ctx != null) {
      await precacheImage(
        const AssetImage('assets/images/anatomy_base.png'),
        ctx,
      );
    }
  });
  await tester.pump();
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUpAll(() async {
    await _loadRealTestFonts();
  });

  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
  });

  testWidgets(
    'Scenarios 1-3, 10, 17-20: INITIAL baseline, no organ duplication/Deputy reasoning, empty Weekly & Documents, zero manual buttons, zero AI POSTs, ATHENA intact, animations & Back/Close',
    (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1080, 2340);
      tester.view.devicePixelRatio = 2.625;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      final backend = _SummaryMockBackend();
      backend.reportsByCycle['cycle_initial_1'] = <Map<String, dynamic>>[
        _overallReportJson(
          cycleId: 'cycle_initial_1',
          title: 'Primary Consilium',
          summary:
              'Baseline physiology reviewed across 8 organ systems with personalized vitals thresholds established by Chief Argon.\n\n'
              'Cardiovascular recovery dynamics and musculoskeletal load tolerance will be monitored passively over the coming 7-day cycle.',
          reportDate: '2026-12-01',
          stage: 'primary_consilium',
          highlights: <String>[
            'Resting heart-rate bounds calibrated (46–112 bpm)',
            'Cardiovascular and musculoskeletal tracking prioritized',
          ],
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'primary_consilium',
          reportDate: '2026-12-01',
        ),
      ];
      backend.documentsByPatient['pat_alpha'] = const [];

      final rig = _AtlasTestRig(
        backend: backend,
        vaultStorage: InMemoryVaultStorage(),
        tokenStorage: InMemoryAuthTokenStorage(),
        patientId: 'pat_alpha',
      );
      await rig.init();
      addTearDown(rig.dispose);

      final captureKey = GlobalKey();
      await tester.pumpWidget(rig.buildApp(captureKey: captureKey));
      await _precacheAnatomyAsset(tester, captureKey);
      await tester.pumpAndSettle(const Duration(milliseconds: 500));

      // Verify central Dashboard button stays ATHENA (never CURATOR CHAT)
      expect(find.text('ATHENA'), findsOneWidget);
      expect(find.text('CURATOR CHAT'), findsNothing);

      // Tap Summary button -> opens Clinical Reports HUD
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 360));
      // Mid-open: verify ClipRect + Align(heightFactor) is used, NO Transform.scale(scaleY)
      expect(find.byKey(const Key('clinical_reports_clip_rect')), findsOneWidget);
      expect(find.byKey(const Key('clinical_reports_height_align')), findsOneWidget);

      await tester.pumpAndSettle(const Duration(milliseconds: 800));

      // Root Menu assertions
      expect(find.text('AEGIS // ARCHIVE'), findsOneWidget);
      expect(find.text('Clinical Reports'), findsOneWidget);
      expect(find.text('BASELINE'), findsOneWidget);
      expect(find.text('Primary Consilium'), findsOneWidget);
      expect(find.text('DOCUMENTS'), findsOneWidget);
      expect(find.text('Clinical Documents'), findsOneWidget);
      expect(find.text('No PDF files yet'), findsOneWidget);
      expect(find.text('WEEKLY REPORTS'), findsOneWidget);
      expect(
        find.text(
          'Weekly synthesis reports will appear here after your first 7-day cycle.',
        ),
        findsOneWidget,
      );

      // Strictly ZERO legacy manual launch buttons or legacy headings
      expect(find.text('ЗАПУСТИТЬ WEEKLY'), findsNothing);
      expect(find.text('ПОВТОРИТЬ WEEKLY'), findsNothing);
      expect(find.text('СЛЕДУЮЩИЙ СПРИНТ'), findsNothing);
      expect(find.text('ПРОВЕРИТЬ СТАТУС WEEKLY'), findsNothing);
      expect(find.text('ЗАПУСТИТЬ КОНСИЛИУМ'), findsNothing);
      expect(find.text('ORGAN SYSTEMS STATUS:'), findsNothing);
      expect(find.byKey(const Key('run_weekly_consilium_btn')), findsNothing);

      await _captureFrame(tester, captureKey, '01_root_initial_empty.png');

      // Open Clinical Documents when 0 PDFs -> verify empty state
      await tester.tap(find.byKey(const Key('clinical_reports_documents_card')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.text('SUMMARY // DOCUMENTS'), findsOneWidget);
      expect(
        find.text(
          'No clinical PDFs generated yet. Formal reports and dossiers issued by the Chief model will appear here.',
        ),
        findsOneWidget,
      );

      // Hardware Back returns from Clinical Documents -> Root
      final NavigatorState nav = tester.state(find.byType(Navigator));
      await nav.maybePop();
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.text('AEGIS // ARCHIVE'), findsOneWidget);

      // Open BASELINE Primary Consilium -> verify full Chief text & NO 8 organ systems / Deputy reasoning
      await tester.tap(find.byKey(const Key('clinical_reports_baseline_card')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.text('CLINICAL OVERVIEW'), findsOneWidget);
      expect(find.text('KEY HIGHLIGHTS'), findsOneWidget);
      expect(
        find.textContaining('Baseline physiology reviewed across 8 organ systems'),
        findsOneWidget,
      );
      expect(
        find.textContaining('Resting heart-rate bounds calibrated'),
        findsOneWidget,
      );
      expect(find.text('ORGAN SYSTEMS STATUS'), findsNothing);
      expect(find.textContaining('SYSTEM_ONLY_MARKER_'), findsNothing);
      expect(find.textContaining('Deputy'), findsNothing);

      await _captureFrame(tester, captureKey, '02_baseline_primary_reader.png');

      // Tap `<` back button -> returns to Root
      await tester.tap(find.byKey(const Key('clinical_reports_back_btn')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.text('AEGIS // ARCHIVE'), findsOneWidget);

      // Tap `×` -> collapses HUD smoothly
      await tester.tap(find.byKey(const Key('clinical_reports_close_btn')));
      await tester.pumpAndSettle(const Duration(milliseconds: 650));
      expect(find.byKey(const Key('atlas_clinical_reports_hud')), findsNothing);

      // Strictly ZERO POST/AI requests triggered by reading Summary
      expect(backend.postCallCount, 0);
    },
  );

  testWidgets(
    'Scenarios 4-9: Dynamic Weekly ordering (W1 -> W2 above W1 -> W3 above W2), deduplication, Weekly reader, Clinical Documents PDF viewer + real Download arrow',
    (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1080, 2340);
      tester.view.devicePixelRatio = 2.625;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      final backend = _SummaryMockBackend();
      final baseReports = <Map<String, dynamic>>[
        _overallReportJson(
          cycleId: 'cycle_initial_1',
          title: 'Primary Consilium',
          summary: 'Chief Argon initial synthesis.',
          reportDate: '2026-11-01',
          stage: 'primary_consilium',
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'primary_consilium',
          reportDate: '2026-11-01',
        ),
      ];

      // Start with Week 01 only
      backend.reportsByCycle['cycle_initial_1'] = <Map<String, dynamic>>[
        ...baseReports,
        _weeklyOverallJson(
          cycleId: 'cycle_initial_1',
          weekNumber: 1,
          reportDate: '2026-11-08',
          summary: 'Week 01 Chief Argon synthesis: steady adaptation.',
          highlights: <String>['Sleep regularity improved'],
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'weekly_consilium',
          reportDate: '2026-11-08',
          sprintId: 'sprint_cycle_initial_1_w1',
        ),
      ];

      // Seed 2 Referral PDFs
      final doc1 = _referralDocJson(
        reportId: 'rep_pdf_doc_001',
        cycleId: 'cycle_initial_1',
        sprintId: 'sprint_cycle_initial_1_w2',
        title: 'Cardiology Observation Summary',
        reportDate: '2026-11-15',
      );
      final doc2 = _referralDocJson(
        reportId: 'rep_pdf_doc_002',
        cycleId: 'cycle_initial_1',
        sprintId: 'sprint_cycle_initial_1_w3',
        title: 'Musculoskeletal Recovery Brief',
        reportDate: '2026-11-22',
        urgency: 'routine',
      );
      backend.documentsByPatient['pat_alpha'] = [doc2, doc1];
      backend.documentOwnerByReportId['rep_pdf_doc_001'] = 'pat_alpha';
      backend.documentOwnerByReportId['rep_pdf_doc_002'] = 'pat_alpha';

      final List<Map<String, dynamic>> savedPdfs = [];
      final rig = _AtlasTestRig(
        backend: backend,
        vaultStorage: InMemoryVaultStorage(),
        tokenStorage: InMemoryAuthTokenStorage(),
        patientId: 'pat_alpha',
        customPdfSaver: ({
          required String fileName,
          required String mimeType,
          required Uint8List bytes,
        }) async {
          savedPdfs.add({
            'fileName': fileName,
            'mimeType': mimeType,
            'bytes': bytes,
          });
          return ClinicalDocumentSaveResult(
            fileName: fileName,
            location: 'Downloads/AEGIS/$fileName',
            uri: 'content://media/external/downloads/99',
            byteLength: bytes.length,
          );
        },
      );
      await rig.init();
      addTearDown(rig.dispose);

      final captureKey = GlobalKey();
      await tester.pumpWidget(rig.buildApp(captureKey: captureKey));
      await _precacheAnatomyAsset(tester, captureKey);
      await tester.pumpAndSettle(const Duration(milliseconds: 500));

      // Open Summary -> Scenario 4: only Week 01 appears
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pumpAndSettle(const Duration(milliseconds: 800));
      expect(find.text('Week 01 Report'), findsOneWidget);
      expect(find.text('Week 02 Report'), findsNothing);
      expect(find.text('2 PDF files'), findsOneWidget);
      expect(find.byKey(const Key('clinical_documents_unread_dot')), findsOneWidget);

      // Close, add Week 02 + Week 03 (plus duplicate v1/v2 for Week 02 to verify deduplication!)
      await tester.tap(find.byKey(const Key('clinical_reports_close_btn')));
      await tester.pumpAndSettle(const Duration(milliseconds: 650));

      backend.reportsByCycle['cycle_initial_1'] = <Map<String, dynamic>>[
        ...baseReports,
        _weeklyOverallJson(
          cycleId: 'cycle_initial_1',
          weekNumber: 3,
          reportDate: '2026-11-22',
          summary:
              'Week 03 Chief Argon synthesis: cardiovascular variability stabilized with improved recovery slope after aerobic sessions.',
          highlights: <String>[
            'Recovery pulse returned to baseline 18% faster',
            'Joint sensitivity resolved under moderated volume',
          ],
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'weekly_consilium',
          reportDate: '2026-11-22',
          sprintId: 'sprint_cycle_initial_1_w3',
        ),
        // Two versions of Week 02 (v2 newest + v1 older) -> must deduplicate to 1 card with v2 text!
        _weeklyOverallJson(
          cycleId: 'cycle_initial_1',
          weekNumber: 2,
          reportDate: '2026-11-15',
          summary: 'Week 02 v2 updated synthesis.',
          version: 2,
        ),
        _weeklyOverallJson(
          cycleId: 'cycle_initial_1',
          weekNumber: 2,
          reportDate: '2026-11-15',
          summary: 'Week 02 v1 obsolete text.',
          version: 1,
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'weekly_consilium',
          reportDate: '2026-11-15',
          sprintId: 'sprint_cycle_initial_1_w2',
        ),
        _weeklyOverallJson(
          cycleId: 'cycle_initial_1',
          weekNumber: 1,
          reportDate: '2026-11-08',
          summary: 'Week 01 Chief Argon synthesis: steady adaptation.',
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'weekly_consilium',
          reportDate: '2026-11-08',
          sprintId: 'sprint_cycle_initial_1_w1',
        ),
      ];

      // Re-open Summary -> Scenarios 5 & 6: Week 03 above Week 02 above Week 01, zero duplicates!
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pumpAndSettle(const Duration(milliseconds: 800));

      expect(find.text('Week 03 Report'), findsOneWidget);
      expect(find.text('Week 02 Report'), findsOneWidget);
      expect(find.text('Week 01 Report'), findsOneWidget);

      final yW3 = tester.getTopLeft(find.byKey(const Key('clinical_reports_weekly_card_3'))).dy;
      final yW2 = tester.getTopLeft(find.byKey(const Key('clinical_reports_weekly_card_2'))).dy;
      final yW1 = tester.getTopLeft(find.byKey(const Key('clinical_reports_weekly_card_1'))).dy;
      expect(yW3, lessThan(yW2));
      expect(yW2, lessThan(yW1));

      await _captureFrame(tester, captureKey, '03_root_weekly_w3_w2_w1.png');

      // Scenario 7: Tap Week 03 -> opens exact Week 03 Chief report
      await tester.tap(find.byKey(const Key('clinical_reports_weekly_card_3')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.text('Week 03 Report'), findsOneWidget);
      expect(find.text('WEEKLY • NOV 22, 2026'), findsOneWidget);
      expect(
        find.textContaining('cardiovascular variability stabilized'),
        findsOneWidget,
      );
      await _captureFrame(tester, captureKey, '04_weekly_03_reader.png');

      // Verify Week 02 kept newest v2 (not overwritten by v1!)
      await tester.tap(find.byKey(const Key('clinical_reports_back_btn')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      await tester.tap(find.byKey(const Key('clinical_reports_weekly_card_2')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.textContaining('Week 02 v2 updated synthesis'), findsOneWidget);
      expect(find.textContaining('Week 02 v1 obsolete text'), findsNothing);

      // Return to Root & open Clinical Documents
      await tester.tap(find.byKey(const Key('clinical_reports_back_btn')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      await tester.tap(find.byKey(const Key('clinical_reports_documents_card')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));

      expect(find.text('Cardiology Observation Summary'), findsOneWidget);
      expect(find.text('Musculoskeletal Recovery Brief'), findsOneWidget);

      // Scenario 9: Tap Download arrow -> authenticated real %PDF- download & confirmation
      await tester.tap(find.byKey(const Key('clinical_doc_download_rep_pdf_doc_001')));
      await tester.pumpAndSettle(const Duration(milliseconds: 400));

      expect(backend.exportPdfCallCount, 1);
      expect(backend.lastExportUrl, contains('/api/v1/client/referral/documents/rep_pdf_doc_001/export?format=pdf'));
      expect(backend.lastExportAuthHeader, startsWith('Bearer '));
      expect(savedPdfs.length, 1);
      expect(savedPdfs.first['mimeType'], 'application/pdf');
      final downloadedBytes = savedPdfs.first['bytes'] as Uint8List;
      expect(utf8.decode(downloadedBytes.sublist(0, 5)), '%PDF-');
      expect(find.byKey(const Key('clinical_documents_feedback_banner')), findsOneWidget);

      await _captureFrame(tester, captureKey, '05_clinical_documents_downloaded.png');

      // Scenario 8: Tap document row -> opens DoctorDocumentViewScreen & marks viewed
      await tester.tap(find.byKey(const Key('clinical_doc_open_rep_pdf_doc_001')));
      await tester.pumpAndSettle(const Duration(milliseconds: 500));
      expect(find.byType(DoctorDocumentViewScreen), findsOneWidget);
      expect(rig.vault.viewedReferralDocumentIds.contains('rep_pdf_doc_001'), isTrue);

      expect(backend.postCallCount, 0);
    },
  );

  testWidgets(
    'Scenarios 11-15: Unactivated NEO preserves Cycle 1, Activated NEO switches to NEO Consilium + clears old Weekly + preserves PDFs + new Week 01 + cold restart recovery',
    (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1080, 2340);
      tester.view.devicePixelRatio = 2.625;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      final backend = _SummaryMockBackend();
      final sharedVaultStorage = InMemoryVaultStorage();
      final sharedTokenStorage = InMemoryAuthTokenStorage();

      // Cycle 1: INITIAL + Week 01 + Referral PDF
      backend.reportsByCycle['cycle_initial_1'] = <Map<String, dynamic>>[
        _overallReportJson(
          cycleId: 'cycle_initial_1',
          title: 'Primary Consilium',
          summary: 'Cycle 1 Initial Chief Argon synthesis.',
          reportDate: '2026-11-01',
          stage: 'primary_consilium',
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'primary_consilium',
          reportDate: '2026-11-01',
        ),
        _weeklyOverallJson(
          cycleId: 'cycle_initial_1',
          weekNumber: 1,
          reportDate: '2026-11-08',
          summary: 'Cycle 1 Week 01 Chief summary (old cycle).',
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'weekly_consilium',
          reportDate: '2026-11-08',
          sprintId: 'sprint_cycle_initial_1_w1',
        ),
      ];
      final oldCyclePdf = _referralDocJson(
        reportId: 'rep_pdf_cycle1',
        cycleId: 'cycle_initial_1',
        sprintId: 'sprint_cycle_initial_1_w1',
        title: 'Cycle 1 Cardiology Referral Brief',
        reportDate: '2026-11-08',
      );
      backend.documentsByPatient['pat_alpha'] = [oldCyclePdf];
      backend.documentOwnerByReportId['rep_pdf_cycle1'] = 'pat_alpha';

      // Cycle 2: NEO prepared (NOT activated yet!)
      backend.reportsByCycle['cycle_neo_2'] = <Map<String, dynamic>>[
        _overallReportJson(
          cycleId: 'cycle_neo_2',
          title: 'NEO Consilium',
          summary: 'Cycle 2 NEO Chief Argon reassessment after specialist visit.',
          reportDate: '2026-12-01',
          stage: 'neo_consilium',
          highlights: <String>['Post-cardiology medication baseline updated'],
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_neo_2',
          stage: 'neo_consilium',
          reportDate: '2026-12-01',
        ),
      ];

      // Scenario 11: NEO prepared, NOT activated yet -> MUST show Cycle 1!
      backend.activeCycleId = 'cycle_neo_2';
      backend.activeCycleStatus = 'pending_reassessment';
      backend.isNeoReassessment = true;
      backend.reassessmentStatus = 'prepared';
      backend.previousCycleId = 'cycle_initial_1';
      backend.isPrimaryCompleted = false;

      final rig1 = _AtlasTestRig(
        backend: backend,
        vaultStorage: sharedVaultStorage,
        tokenStorage: sharedTokenStorage,
        patientId: 'pat_alpha',
      );
      await rig1.init();
      bool rig1Disposed = false;
      addTearDown(() {
        if (!rig1Disposed) rig1.dispose();
      });

      final captureKey = GlobalKey();
      await tester.pumpWidget(rig1.buildApp(captureKey: captureKey));
      await _precacheAnatomyAsset(tester, captureKey);
      await tester.pumpAndSettle(const Duration(milliseconds: 500));

      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pumpAndSettle(const Duration(milliseconds: 800));

      // Before activation: Cycle 1 Primary Consilium + Cycle 1 Week 01 shown; NEO NOT shown!
      expect(find.text('Primary Consilium'), findsOneWidget);
      expect(find.text('NEO Consilium'), findsNothing);
      expect(find.text('Week 01 Report'), findsOneWidget);
      expect(find.text('1 PDF file'), findsOneWidget);

      await tester.tap(find.byKey(const Key('clinical_reports_baseline_card')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.textContaining('Cycle 1 Initial Chief Argon synthesis'), findsOneWidget);
      expect(find.textContaining('Cycle 2 NEO Chief Argon'), findsNothing);

      // Close HUD
      await tester.tap(find.byKey(const Key('clinical_reports_close_btn')));
      await tester.pumpAndSettle(const Duration(milliseconds: 650));

      // Scenario 12 & 14: Activate NEO -> BASELINE becomes NEO Consilium, old Weekly cleared locally, old PDF preserved!
      backend.activeCycleStatus = 'active';
      backend.reassessmentStatus = 'activated';
      backend.isPrimaryCompleted = true;

      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pumpAndSettle(const Duration(milliseconds: 800));

      expect(find.text('NEO Consilium'), findsOneWidget);
      expect(find.text('Primary Consilium'), findsNothing);
      // Old Cycle 1 Week 01 MUST NOT appear under activated NEO!
      expect(find.text('Week 01 Report'), findsNothing);
      expect(
        find.text(
          'Weekly synthesis reports will appear here after your first 7-day cycle.',
        ),
        findsOneWidget,
      );
      // Historical Cycle 1 PDF MUST remain visible!
      expect(find.text('1 PDF file'), findsOneWidget);

      await _captureFrame(tester, captureKey, '06_root_neo_activated.png');

      // Open BASELINE -> verifies NEO Chief text
      await tester.tap(find.byKey(const Key('clinical_reports_baseline_card')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.text('NEO Consilium'), findsOneWidget);
      expect(find.textContaining('Cycle 2 NEO Chief Argon reassessment'), findsOneWidget);

      // Scenario 13: New Week 01 finishes under NEO Cycle 2 -> appears cleanly!
      await tester.tap(find.byKey(const Key('clinical_reports_close_btn')));
      await tester.pumpAndSettle(const Duration(milliseconds: 650));

      backend.reportsByCycle['cycle_neo_2'] = <Map<String, dynamic>>[
        ...backend.reportsByCycle['cycle_neo_2']!,
        _weeklyOverallJson(
          cycleId: 'cycle_neo_2',
          weekNumber: 1,
          reportDate: '2026-12-08',
          summary: 'NEO Cycle 2 Week 01 fresh monitoring synthesis.',
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_neo_2',
          stage: 'weekly_consilium',
          reportDate: '2026-12-08',
          sprintId: 'sprint_cycle_neo_2_w1',
        ),
      ];

      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pumpAndSettle(const Duration(milliseconds: 800));
      expect(find.text('Week 01 Report'), findsOneWidget);
      await tester.tap(find.byKey(const Key('clinical_reports_weekly_card_1')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.textContaining('NEO Cycle 2 Week 01 fresh monitoring synthesis'), findsOneWidget);
      expect(find.textContaining('Cycle 1 Week 01'), findsNothing);

      // Verify Cycle 1 historical data was NOT deleted from Backend
      expect(backend.reportsByCycle['cycle_initial_1']!.length, greaterThan(1));

      rig1.dispose();
      rig1Disposed = true;

      // Scenario 15: Cold app restart -> re-instantiates Vault & AtlasScreen from persisted storage
      final rigRestart = _AtlasTestRig(
        backend: backend,
        vaultStorage: sharedVaultStorage,
        tokenStorage: sharedTokenStorage,
        patientId: 'pat_alpha',
      );
      await rigRestart.init();
      addTearDown(rigRestart.dispose);

      await tester.pumpWidget(rigRestart.buildApp());
      await tester.pumpAndSettle(const Duration(milliseconds: 500));
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pumpAndSettle(const Duration(milliseconds: 800));

      expect(find.text('NEO Consilium'), findsOneWidget);
      expect(find.text('Week 01 Report'), findsOneWidget);
      expect(find.text('1 PDF file'), findsOneWidget);
      expect(backend.postCallCount, 0);
    },
  );

  testWidgets(
    'Scenario 16: Strict two-patient isolation (Patient B never sees Patient A reports, Weekly, or Clinical Documents)',
    (WidgetTester tester) async {
      tester.view.physicalSize = const Size(1080, 2340);
      tester.view.devicePixelRatio = 2.625;
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(tester.view.resetDevicePixelRatio);

      final backend = _SummaryMockBackend();
      backend.reportsByCycle['cycle_initial_1'] = <Map<String, dynamic>>[
        _overallReportJson(
          cycleId: 'cycle_initial_1',
          title: 'Primary Consilium',
          summary: 'CONFIDENTIAL ALPHA SYNTHESIS.',
          reportDate: '2026-12-01',
          stage: 'primary_consilium',
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_initial_1',
          stage: 'primary_consilium',
          reportDate: '2026-12-01',
        ),
      ];
      backend.documentsByPatient['pat_alpha'] = [
        _referralDocJson(
          reportId: 'rep_pdf_alpha_secret',
          cycleId: 'cycle_initial_1',
          sprintId: 'sprint_cycle_initial_1_w1',
          title: 'Alpha Private Cardiology Brief',
          reportDate: '2026-12-01',
        ),
      ];
      backend.documentOwnerByReportId['rep_pdf_alpha_secret'] = 'pat_alpha';

      backend.reportsByCycle['cycle_beta_1'] = <Map<String, dynamic>>[
        _overallReportJson(
          cycleId: 'cycle_beta_1',
          title: 'Primary Consilium',
          summary: 'BETA OWN SYNTHESIS.',
          reportDate: '2026-12-01',
          stage: 'primary_consilium',
        ),
        ..._eightSystemReportsJson(
          cycleId: 'cycle_beta_1',
          stage: 'primary_consilium',
          reportDate: '2026-12-01',
        ),
      ];
      backend.documentsByPatient['pat_beta'] = const [];

      final sharedVaultStorage = InMemoryVaultStorage();
      final sharedTokenStorage = InMemoryAuthTokenStorage();

      // Login as Alpha and open Summary
      final rigAlpha = _AtlasTestRig(
        backend: backend,
        vaultStorage: sharedVaultStorage,
        tokenStorage: sharedTokenStorage,
        patientId: 'pat_alpha',
      );
      await rigAlpha.init();

      await tester.pumpWidget(rigAlpha.buildApp());
      await tester.pumpAndSettle(const Duration(milliseconds: 500));
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pumpAndSettle(const Duration(milliseconds: 800));
      expect(find.text('1 PDF file'), findsOneWidget);
      rigAlpha.dispose();

      // Switch to Beta on the same device
      backend.activePatientId = 'pat_beta';
      backend.activeCycleId = 'cycle_beta_1';
      final rigBeta = _AtlasTestRig(
        backend: backend,
        vaultStorage: sharedVaultStorage,
        tokenStorage: sharedTokenStorage,
        patientId: 'pat_beta',
      );
      await rigBeta.init();
      addTearDown(rigBeta.dispose);

      await tester.pumpWidget(rigBeta.buildApp());
      await tester.pumpAndSettle(const Duration(milliseconds: 500));
      await tester.tap(find.byKey(const Key('cascade_vault_fab')));
      await tester.pumpAndSettle(const Duration(milliseconds: 800));

      // Beta sees 0 PDFs and ONLY Beta's baseline (ZERO Alpha leakage!)
      expect(find.text('No PDF files yet'), findsOneWidget);
      await tester.tap(find.byKey(const Key('clinical_reports_baseline_card')));
      await tester.pumpAndSettle(const Duration(milliseconds: 450));
      expect(find.textContaining('BETA OWN SYNTHESIS'), findsOneWidget);
      expect(find.textContaining('CONFIDENTIAL ALPHA SYNTHESIS'), findsNothing);
      expect(find.textContaining('Alpha Private Cardiology Brief'), findsNothing);
    },
  );
}
