import 'dart:async';
import 'dart:convert';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/wellness_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/services/wellness_read_state_store.dart';
import 'package:aegis_health/widgets/smart_watch_wellness_hud.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

String _buildTestJwt({required String patientId, required String deviceId}) {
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

Map<String, dynamic> _buildClientReportJson({
  required int week,
  required int day,
  required String reportDate,
  required String title,
  required String summary,
  String status = 'ready',
  String activityOverview =
      'Daily movement stayed balanced with steady light-to-moderate walking intervals.',
  String sleepOverview =
      'Overnight sleep continuity was restorative with stable morning recovery.',
  String heartRateOverview =
      'Resting heart rate remained within your calm baseline rhythm throughout the day.',
  String oxygenationOverview =
      'Measured blood oxygen readings stayed comfortably within expected everyday range.',
  String dailyTakeaway =
      'Maintain consistent hydration and an unhurried evening wind-down routine.',
  String coverageNotice =
      'Based on 21.5 hours of continuous sensor coverage across the 24-hour window.',
  List<String> highlights = const <String>[
    'Balanced daytime activity rhythm',
    'Consistent overnight sleep recovery',
  ],
}) {
  return <String, dynamic>{
    'calendar_week': week,
    'calendar_day': day,
    'report_date': reportDate,
    'period_start_utc': '${reportDate}T00:00:00+00:00',
    'period_end_utc': '${reportDate}T23:59:59+00:00',
    'user_timezone': 'Europe/Moscow',
    'status': status,
    'title': title,
    'summary': summary,
    'highlights': highlights,
    'metrics': <String, dynamic>{
      'steps_total': 8420,
      'sleep_hours': 7.6,
      'resting_hr_bpm': 58,
    },
    'activity_overview': activityOverview,
    'sleep_overview': sleepOverview,
    'heart_rate_overview': heartRateOverview,
    'oxygenation_overview': oxygenationOverview,
    'daily_takeaway': dailyTakeaway,
    'coverage_notice': coverageNotice,
    'data_quality': <String, dynamic>{
      'completeness_level': 'high',
      'measured_hours_coverage': 21.5,
      'window_duration_hours': 24.0,
      'is_complete_day_period': true,
      'total_measurements': 142,
      'heart_rate_samples': 96,
      'spo2_samples': 28,
      'spo2_monitoring_mode': 'periodic',
      'has_sleep_data': true,
      'has_sleep_stages': true,
      'has_activity_data': true,
      'has_workout_data': false,
      'has_manual_input': false,
      'has_sensor_data': true,
      'missing_categories': const <String>[],
      'informational_disclaimer':
          'Informational wellness synthesis — not a medical diagnosis.',
    },
  };
}

Map<String, dynamic> _initialPendingJournalJson({
  required String cycleId,
}) {
  return <String, dynamic>{
    'cycle_id': cycleId,
    'user_timezone': 'Europe/Moscow',
    'current_week': 1,
    'current_day': 1,
    'is_initial_empty_cycle': true,
    'total_ready_reports': 0,
    'weeks': <Map<String, dynamic>>[
      <String, dynamic>{
        'week_number': 1,
        'start_date': '2026-12-02',
        'end_date': '2026-12-02',
        'ready_days_count': 0,
        'total_days_count': 1,
        'days': <Map<String, dynamic>>[
          <String, dynamic>{
            'calendar_week': 1,
            'calendar_day': 1,
            'report_date': '2026-12-02',
            'status': 'pending',
            'is_placeholder': true,
            'placeholder_text':
                '24-hour telemetry cycle in progress. Your first Wellness synthesis will appear here once baseline analysis is complete.',
            'report_id': null,
            'has_full_report': false,
            'updated_at_utc': null,
          },
        ],
      },
    ],
  };
}

Map<String, dynamic> _multiWeekJournalJson({
  required String cycleId,
  required String reportIdPrefix,
}) {
  // Intentionally provided out of order (Week 1 before Week 2, Day 1 before Day 2)
  // to verify strict server calendar_week/calendar_day descending UI sorting.
  return <String, dynamic>{
    'cycle_id': cycleId,
    'user_timezone': 'Europe/Moscow',
    'current_week': 2,
    'current_day': 3,
    'is_initial_empty_cycle': false,
    'total_ready_reports': 2,
    'weeks': <Map<String, dynamic>>[
      <String, dynamic>{
        'week_number': 1,
        'start_date': '2026-11-23',
        'end_date': '2026-11-29',
        'ready_days_count': 1,
        'total_days_count': 3,
        'days': <Map<String, dynamic>>[
          <String, dynamic>{
            'calendar_week': 1,
            'calendar_day': 1,
            'report_date': '2026-11-23',
            'status': 'no_data',
            'is_placeholder': false,
            'report_id': null,
            'summary': 'No wearable telemetry recorded on Day 1.',
            'has_full_report': false,
          },
          <String, dynamic>{
            'calendar_week': 1,
            'calendar_day': 2,
            'report_date': '2026-11-24',
            'status': 'failed_retryable',
            'is_placeholder': false,
            'report_id': null,
            'has_full_report': false,
          },
          <String, dynamic>{
            'calendar_week': 1,
            'calendar_day': 7,
            'report_date': '2026-11-29',
            'status': 'ready',
            'is_placeholder': false,
            'report_id': '${reportIdPrefix}_w1_d7',
            'title': 'Steady Baseline Recovery',
            'summary': 'Week 1 Day 7 calm recovery overview.',
            'has_full_report': true,
            'updated_at_utc': '2026-11-30T00:05:00+00:00',
          },
        ],
      },
      <String, dynamic>{
        'week_number': 2,
        'start_date': '2026-11-30',
        'end_date': '2026-12-02',
        'ready_days_count': 1,
        'total_days_count': 3,
        'days': <Map<String, dynamic>>[
          <String, dynamic>{
            'calendar_week': 2,
            'calendar_day': 1,
            'report_date': '2026-11-30',
            'status': 'ready',
            'is_placeholder': false,
            'report_id': '${reportIdPrefix}_w2_d1',
            'title': 'Strong Aerobic Rhythm',
            'summary': 'Week 2 Day 1 active balance summary.',
            'has_full_report': true,
            'updated_at_utc': '2026-12-01T00:05:00+00:00',
          },
          <String, dynamic>{
            'calendar_week': 2,
            'calendar_day': 2,
            'report_date': '2026-12-01',
            'status': 'processing',
            'is_placeholder': false,
            'report_id': null,
            'has_full_report': false,
          },
          <String, dynamic>{
            'calendar_week': 2,
            'calendar_day': 3,
            'report_date': '2026-12-02',
            'status': 'pending',
            'is_placeholder': true,
            'report_id': null,
            'has_full_report': false,
          },
        ],
      },
    ],
  };
}

class _AtlasWellnessHarness {
  final VaultService vaultService;
  final TimeService timeService;
  final VitalsMonitorService vitalsService;
  final AegisApiClient apiClient;
  final AuthSessionManager authManager;
  final VitalsSyncQueue syncQueue;
  final HealthDataProvider healthProvider;
  final WellnessReadStateStore readStore;

  _AtlasWellnessHarness({
    required this.vaultService,
    required this.timeService,
    required this.vitalsService,
    required this.apiClient,
    required this.authManager,
    required this.syncQueue,
    required this.healthProvider,
    required this.readStore,
  });

  static Future<_AtlasWellnessHarness> create({
    required Future<http.Response> Function(http.Request request) handler,
    required String initialPatientId,
    required String initialCycleId,
    Map<String, Object> initialPrefs = const <String, Object>{},
  }) async {
    SharedPreferences.setMockInitialValues(initialPrefs);
    final prefs = await SharedPreferences.getInstance();
    final readStore = WellnessReadStateStore(prefs: prefs);
    await readStore.load();

    final vaultStorage = InMemoryVaultStorage();
    final tokenStorage = InMemoryAuthTokenStorage();
    final nowUtc = DateTime.now().toUtc();
    final String deviceId = 'dev_$initialPatientId';
    await tokenStorage.saveSession(
      AuthSession(
        accessToken: _buildTestJwt(
          patientId: initialPatientId,
          deviceId: deviceId,
        ),
        refreshToken: 'rt_$initialPatientId',
        expiresIn: 3600,
        expiresAt: nowUtc.add(const Duration(hours: 2)),
        refreshExpiresAt: nowUtc.add(const Duration(days: 30)),
        patientId: initialPatientId,
        deviceId: deviceId,
        scope: 'reports:read cycle:read vitals:read vitals:write',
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

    return _AtlasWellnessHarness(
      vaultService: vault,
      timeService: time,
      vitalsService: vitals,
      apiClient: apiClient,
      authManager: authManager,
      syncQueue: syncQueue,
      healthProvider: healthProvider,
      readStore: readStore,
    );
  }

  Widget wrapAtlas() {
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
        home: AtlasScreen(
          debugToolsEnabledOverride: false,
          customWellnessReadStore: readStore,
        ),
      ),
    );
  }

  void dispose() {
    syncQueue.dispose();
    vitalsService.dispose();
    authManager.dispose();
    apiClient.close();
    readStore.dispose();
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  group('Smart Watch Wellness HUD — Specification & Isolation Tests', () {
    testWidgets(
      'Scenario 1: Initial Day 1 pending cycle shows zero badge, single Week 01 -> Day 01, exact verbatim copy, zero local read keys',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final List<String> httpLog = <String>[];
        final harness = await _AtlasWellnessHarness.create(
          initialPatientId: 'pat_day1',
          initialCycleId: 'cyc_day1',
          handler: (http.Request req) async {
            httpLog.add('${req.method} ${req.url.path}');
            if (req.url.path == '/api/v1/client/wellness/journal') {
              return http.Response(
                json.encode(_initialPendingJournalJson(cycleId: 'cyc_day1')),
                200,
              );
            }
            if (req.url.path == '/api/v1/client/wellness/sync-status') {
              return http.Response(
                json.encode({
                  'cycle_id': 'cyc_day1',
                  'journal_state': 'pending',
                  'pending_days_count': 1,
                  'ready_days_count': 0,
                }),
                200,
              );
            }
            if (req.url.path == '/api/v1/client/wellness/reports/1/1') {
              return http.Response(
                json.encode({
                  'cycle_id': 'cyc_day1',
                  'calendar_week': 1,
                  'calendar_day': 1,
                  'report_date': '2026-12-02',
                  'status': 'pending',
                  'is_placeholder': true,
                  'placeholder_text': kWellnessFirstDayPendingCopy,
                  'report_id': null,
                  'report': null,
                }),
                200,
              );
            }
            if (req.url.path == '/api/v1/client/cascade/status') {
              return http.Response(
                json.encode({
                  'patient_id': 'pat_day1',
                  'has_active_cycle': true,
                  'active_cycle_id': 'cyc_day1',
                  'is_primary_consilium_completed': true,
                }),
                200,
              );
            }
            if (req.url.path == '/api/v1/client/labs/state') {
              return http.Response(
                json.encode({'cycle_id': 'cyc_day1', 'categories': []}),
                200,
              );
            }
            return http.Response('{"reports": []}', 200);
          },
        );
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapAtlas());
        await tester.pumpAndSettle();

        // Zero badge on SMART WATCH • ACTIVE when only pending Day 01 exists
        expect(
          find.byKey(const Key('dashboard_smart_watch_unread_badge')),
          findsNothing,
        );

        // Tap SMART WATCH • ACTIVE capsule -> opens new Obsidian Glass Wellness HUD
        await tester.tap(find.byKey(const Key('dashboard_smart_watch_pill')));
        await tester.pumpAndSettle();

        expect(
          find.byKey(const Key('atlas_smart_watch_wellness_hud')),
          findsOneWidget,
        );
        expect(find.text('WEEKLY LOGS'), findsOneWidget);
        expect(find.text('Week 01'), findsOneWidget);
        expect(find.byKey(const Key('wellness_week_dot_1')), findsNothing);

        // Old VITALS FORM is completely deleted and never rendered
        expect(find.textContaining('VITALS FORM'), findsNothing);
        expect(find.text('Aegis Cloud Profile'), findsNothing);
        expect(find.text('SAVE'), findsNothing);

        // Level 1 -> Level 2 (Week 01 -> Day 01)
        await tester.tap(find.byKey(const Key('wellness_week_card_1')));
        await tester.pumpAndSettle();

        expect(find.text('WELLNESS // WEEK 01'), findsOneWidget);
        expect(find.text('Daily Reports'), findsOneWidget);
        expect(find.text('Day 01'), findsOneWidget);
        expect(find.text('Pending • 24h cycle'), findsOneWidget);
        expect(find.byKey(const Key('wellness_day_dot_w1_d1')), findsNothing);

        // Level 2 -> Level 3 (Day 01 pending verbatim placeholder)
        await tester.tap(find.byKey(const Key('wellness_day_card_w1_d1')));
        await tester.pumpAndSettle();

        expect(find.text(kWellnessFirstDayPendingCopy), findsOneWidget);
        expect(harness.readStore.readKeys, isEmpty);

        // Strictly GET-only HTTP calls (zero POST/PUT/PATCH/DELETE)
        for (final call in httpLog) {
          expect(call.startsWith('GET '), isTrue, reason: 'Unexpected write: $call');
        }
      },
    );

    testWidgets(
      'Scenarios 2-5: Multi-week descending sort, all 5 states, unread cyan badge, error does NOT mark read, persistence across restart, zero medical text in SharedPreferences',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        bool failFirstW2D1Fetch = true;

        Future<http.Response> mockBackend(http.Request req) async {
          if (req.url.path == '/api/v1/client/wellness/journal') {
            return http.Response(
              json.encode(
                _multiWeekJournalJson(
                  cycleId: 'cyc_alpha_1',
                  reportIdPrefix: 'uwr_alpha',
                ),
              ),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/wellness/sync-status') {
            return http.Response(
              json.encode({
                'cycle_id': 'cyc_alpha_1',
                'journal_state': 'ready',
                'ready_days_count': 2,
                'pending_days_count': 1,
                'processing_days_count': 1,
                'no_data_days_count': 1,
                'failed_retryable_days_count': 1,
              }),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/wellness/reports/2/1') {
            if (failFirstW2D1Fetch) {
              failFirstW2D1Fetch = false;
              return http.Response(
                '{"detail":"Temporary network issue"}',
                503,
                headers: const {'content-type': 'application/json; charset=utf-8'},
              );
            }
            return http.Response.bytes(
              utf8.encode(
                json.encode({
                  'cycle_id': 'cyc_alpha_1',
                  'calendar_week': 2,
                  'calendar_day': 1,
                  'report_date': '2026-11-30',
                  'status': 'ready',
                  'is_placeholder': false,
                  'report_id': 'uwr_alpha_w2_d1',
                  'created_at_utc': '2026-12-01T00:05:00+00:00',
                  'report': _buildClientReportJson(
                    week: 2,
                    day: 1,
                    reportDate: '2026-11-30',
                    title: 'Strong Aerobic Rhythm',
                    summary:
                        'CONFIDENTIAL_MEDICAL_PROSE_W2D1 steady recovery and movement balance.',
                  ),
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/reports/1/7') {
            return http.Response.bytes(
              utf8.encode(
                json.encode({
                  'cycle_id': 'cyc_alpha_1',
                  'calendar_week': 1,
                  'calendar_day': 7,
                  'report_date': '2026-11-29',
                  'status': 'ready',
                  'is_placeholder': false,
                  'report_id': 'uwr_alpha_w1_d7',
                  'created_at_utc': '2026-11-30T00:05:00+00:00',
                  'report': _buildClientReportJson(
                    week: 1,
                    day: 7,
                    reportDate: '2026-11-29',
                    title: 'Steady Baseline Recovery',
                    summary:
                        'CONFIDENTIAL_MEDICAL_PROSE_W1D7 restful overnight recovery.',
                  ),
                }),
              ),
              200,
              headers: const {'content-type': 'application/json; charset=utf-8'},
            );
          }
          if (req.url.path == '/api/v1/client/wellness/reports/2/2') {
            return http.Response(
              json.encode({
                'cycle_id': 'cyc_alpha_1',
                'calendar_week': 2,
                'calendar_day': 2,
                'status': 'processing',
                'is_placeholder': false,
                'report_id': null,
                'report': null,
              }),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/wellness/reports/1/1') {
            return http.Response(
              json.encode({
                'cycle_id': 'cyc_alpha_1',
                'calendar_week': 1,
                'calendar_day': 1,
                'status': 'no_data',
                'is_placeholder': false,
                'report_id': null,
                'report': null,
              }),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/wellness/reports/1/2') {
            return http.Response(
              json.encode({
                'cycle_id': 'cyc_alpha_1',
                'calendar_week': 1,
                'calendar_day': 2,
                'status': 'failed_retryable',
                'is_placeholder': false,
                'report_id': null,
                'report': null,
              }),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_alpha',
                'has_active_cycle': true,
                'active_cycle_id': 'cyc_alpha_1',
                'is_primary_consilium_completed': true,
              }),
              200,
            );
          }
          if (req.url.path == '/api/v1/client/labs/state') {
            return http.Response(
              json.encode({'cycle_id': 'cyc_alpha_1', 'categories': []}),
              200,
            );
          }
          return http.Response('{"reports": []}', 200);
        }

        final harness = await _AtlasWellnessHarness.create(
          initialPatientId: 'pat_alpha',
          initialCycleId: 'cyc_alpha_1',
          handler: mockBackend,
        );
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapAtlas());
        await tester.pumpAndSettle();

        // Dashboard badge displays ONLY unique ready unread count = 2 (cyan #2CE8F5, never red)
        final badgeFinder =
            find.byKey(const Key('dashboard_smart_watch_unread_badge'));
        expect(badgeFinder, findsOneWidget);
        expect(find.descendant(of: badgeFinder, matching: find.text('2')), findsOneWidget);
        final Container badgeContainer = tester.widget<Container>(badgeFinder);
        final BoxDecoration badgeDecoration =
            badgeContainer.decoration! as BoxDecoration;
        expect(badgeDecoration.color, const Color(0xFF2CE8F5));

        // Open Wellness HUD
        await tester.tap(find.byKey(const Key('dashboard_smart_watch_pill')));
        await tester.pumpAndSettle();

        // Descending week order: Week 02 above Week 01
        final double week2Y =
            tester.getTopLeft(find.byKey(const Key('wellness_week_card_2'))).dy;
        final double week1Y =
            tester.getTopLeft(find.byKey(const Key('wellness_week_card_1'))).dy;
        expect(week2Y, lessThan(week1Y));

        // Both Week 02 and Week 01 have cyan unread dot (7px)
        expect(find.byKey(const Key('wellness_week_dot_2')), findsOneWidget);
        expect(find.byKey(const Key('wellness_week_dot_1')), findsOneWidget);

        // Enter Week 02 -> verify descending day order: Day 03 > Day 02 > Day 01
        await tester.tap(find.byKey(const Key('wellness_week_card_2')));
        await tester.pumpAndSettle();

        final double d3Y = tester
            .getTopLeft(find.byKey(const Key('wellness_day_card_w2_d3')))
            .dy;
        final double d2Y = tester
            .getTopLeft(find.byKey(const Key('wellness_day_card_w2_d2')))
            .dy;
        final double d1Y = tester
            .getTopLeft(find.byKey(const Key('wellness_day_card_w2_d1')))
            .dy;
        expect(d3Y, lessThan(d2Y));
        expect(d2Y, lessThan(d1Y));

        // Only Day 01 (ready) has unread dot; Day 03 (pending) and Day 02 (processing) do NOT
        expect(find.byKey(const Key('wellness_day_dot_w2_d1')), findsOneWidget);
        expect(find.byKey(const Key('wellness_day_dot_w2_d2')), findsNothing);
        expect(find.byKey(const Key('wellness_day_dot_w2_d3')), findsNothing);

        // Open processing Day 02 -> neutral state, no crash, no read mark
        await tester.tap(find.byKey(const Key('wellness_day_card_w2_d2')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('wellness_report_state_processing')),
          findsOneWidget,
        );
        expect(harness.readStore.readKeys, isEmpty);

        // Back to Week 02 days
        await tester.tap(find.byKey(const Key('wellness_hud_back_button')));
        await tester.pumpAndSettle();

        // Tap ready Day 01 -> FIRST attempt returns 503 error -> MUST NOT mark read!
        await tester.tap(find.byKey(const Key('wellness_day_card_w2_d1')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('wellness_hud_retry_button')), findsOneWidget);
        expect(harness.readStore.readKeys, isEmpty);
        expect(
          find.descendant(of: badgeFinder, matching: find.text('2')),
          findsOneWidget,
        );

        // Tap Retry -> succeeds, renders CLIENT_FACING prose, marks read immediately (2 -> 1)!
        await tester.tap(find.byKey(const Key('wellness_hud_retry_button')));
        await tester.pumpAndSettle();

        expect(find.text('Strong Aerobic Rhythm'), findsOneWidget);
        expect(
          find.textContaining('CONFIDENTIAL_MEDICAL_PROSE_W2D1'),
          findsOneWidget,
        );
        // No raw JSON or internal keys
        expect(find.textContaining('steps_total'), findsNothing);
        expect(find.textContaining('SERVER_ONLY'), findsNothing);

        // Badge count decreased from 2 to 1 immediately
        expect(
          find.descendant(of: badgeFinder, matching: find.text('1')),
          findsOneWidget,
        );

        // Privacy invariant: SharedPreferences stores ONLY opaque keys, ZERO medical text
        final prefs = await SharedPreferences.getInstance();
        final rawPersisted =
            prefs.getString(WellnessReadStateStore.storageKey) ?? '';
        expect(rawPersisted, contains('pat_alpha|cyc_alpha_1|w2|d1|uwr_alpha_w2_d1'));
        expect(rawPersisted, isNot(contains('CONFIDENTIAL_MEDICAL_PROSE')));
        expect(rawPersisted, isNot(contains('Aerobic')));

        // Simulated cold restart: a fresh store loaded from SharedPreferences remembers Day 01 as read
        final restartedStore = WellnessReadStateStore(prefs: prefs);
        await restartedStore.load();
        final parsedJournal = WellnessJournalResponse.fromJson(
          _multiWeekJournalJson(
            cycleId: 'cyc_alpha_1',
            reportIdPrefix: 'uwr_alpha',
          ),
        );
        expect(
          restartedStore.countUnreadDays(
            patientId: 'pat_alpha',
            journal: parsedJournal,
          ),
          1,
        );
        restartedStore.dispose();

        // Back to Level 2 -> Day 01 unread dot is gone; Back to Level 1 -> Week 02 dot is gone, Week 01 dot remains
        await tester.tap(find.byKey(const Key('wellness_hud_back_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('wellness_day_dot_w2_d1')), findsNothing);

        await tester.tap(find.byKey(const Key('wellness_hud_back_button')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('wellness_week_dot_2')), findsNothing);
        expect(find.byKey(const Key('wellness_week_dot_1')), findsOneWidget);

        // Open Week 01 -> check no_data (Day 01), failed_retryable (Day 02), and read ready Day 07
        await tester.tap(find.byKey(const Key('wellness_week_card_1')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('wellness_day_dot_w1_d7')), findsOneWidget);
        expect(find.byKey(const Key('wellness_day_dot_w1_d2')), findsNothing);
        expect(find.byKey(const Key('wellness_day_dot_w1_d1')), findsNothing);

        // Verify no_data neutral Level 3
        await tester.tap(find.byKey(const Key('wellness_day_card_w1_d1')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('wellness_report_state_no_data')),
          findsOneWidget,
        );
        await tester.tap(find.byKey(const Key('wellness_hud_back_button')));
        await tester.pumpAndSettle();

        // Verify failed_retryable neutral Level 3
        await tester.tap(find.byKey(const Key('wellness_day_card_w1_d2')));
        await tester.pumpAndSettle();
        expect(
          find.byKey(const Key('wellness_report_state_failed_retryable')),
          findsOneWidget,
        );
        await tester.tap(find.byKey(const Key('wellness_hud_back_button')));
        await tester.pumpAndSettle();

        // Read final ready report Week 01 Day 07 -> badge disappears completely (0)
        await tester.tap(find.byKey(const Key('wellness_day_card_w1_d7')));
        await tester.pumpAndSettle();
        expect(find.text('Steady Baseline Recovery'), findsOneWidget);
        expect(badgeFinder, findsNothing);
      },
    );

    testWidgets(
      'Scenario 6: Obsidian Glass geometry, ClipRect+Align reveal (zero scaleY), stationary close X, scroll reset to 0.0, PopScope Back & scrim close',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        SharedPreferences.setMockInitialValues(<String, Object>{});
        final prefs = await SharedPreferences.getInstance();
        final store = WellnessReadStateStore(prefs: prefs);
        await store.load();
        addTearDown(store.dispose);

        bool closed = false;
        final journal = WellnessJournalResponse.fromJson(<String, dynamic>{
          'cycle_id': 'cyc_geom',
          'current_week': 1,
          'current_day': 2,
          'total_ready_reports': 2,
          'weeks': [
            {
              'week_number': 1,
              'ready_days_count': 2,
              'total_days_count': 2,
              'days': [
                {
                  'calendar_week': 1,
                  'calendar_day': 2,
                  'report_date': '2026-12-02',
                  'status': 'ready',
                  'report_id': 'rep_d2',
                  'has_full_report': true,
                },
                {
                  'calendar_week': 1,
                  'calendar_day': 1,
                  'report_date': '2026-12-01',
                  'status': 'ready',
                  'report_id': 'rep_d1',
                  'has_full_report': true,
                },
              ],
            },
          ],
        });

        final String longParagraph =
            List<String>.filled(18, 'Long readable daily wellness observation sentence. ')
                .join();

        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: SmartWatchWellnessHud(
                patientId: 'pat_geom',
                journal: journal,
                readStateStore: store,
                onCloseComplete: () => closed = true,
                onRefreshJournal: () async {},
                onFetchDailyReport: (int w, int d) async {
                  return WellnessDailyReportDetailResponse(
                    cycleId: 'cyc_geom',
                    calendarWeek: w,
                    calendarDay: d,
                    reportDate: d == 2 ? '2026-12-02' : '2026-12-01',
                    status: WellnessDayStatus.ready,
                    reportId: 'rep_d$d',
                    report: ClientUserWellnessReport.fromJson(
                      _buildClientReportJson(
                        week: w,
                        day: d,
                        reportDate: d == 2 ? '2026-12-02' : '2026-12-01',
                        title: 'Wellness Day $d Title',
                        summary: longParagraph,
                        activityOverview: longParagraph,
                        sleepOverview: longParagraph,
                      ),
                    ),
                  );
                },
                onMarkReportRead: ({
                  required String cycleId,
                  required int calendarWeek,
                  required int calendarDay,
                  required String reportId,
                  String? updatedAtUtc,
                }) async {
                  await store.markReportRead(
                    patientId: 'pat_geom',
                    cycleId: cycleId,
                    calendarWeek: calendarWeek,
                    calendarDay: calendarDay,
                    reportId: reportId,
                    updatedAtUtc: updatedAtUtc,
                  );
                },
              ),
            ),
          ),
        );

        // Mid-reveal frame: verify ClipRect + Align heightFactor (NO Transform.scaleY)
        await tester.pump(const Duration(milliseconds: 120));
        expect(find.byKey(const Key('wellness_hud_clip_reveal')), findsOneWidget);
        final Align revealAlign = tester.widget<Align>(
          find.descendant(
            of: find.byKey(const Key('wellness_hud_clip_reveal')),
            matching: find.byType(Align),
          ).first,
        );
        expect(revealAlign.heightFactor, isNotNull);
        expect(revealAlign.heightFactor!, lessThan(1.0));
        // Confirm zero Transform widgets applying scaleY inside the reveal container
        final transforms = tester.widgetList<Transform>(
          find.descendant(
            of: find.byKey(const Key('wellness_hud_clip_reveal')),
            matching: find.byType(Transform),
          ),
        );
        for (final t in transforms) {
          expect(t.transform.storage[5], 1.0);
        }

        await tester.pumpAndSettle();

        // Verify container width = min(412 * 0.90, 412 - 36) = 370.8 (no overflow)
        final Size glassSize =
            tester.getSize(find.byKey(const Key('wellness_hud_glass_shell')));
        expect(glassSize.width, closeTo(370.8, 1.0));

        // Capture stationary close button rect on Level 1
        final Rect closeRectL1 =
            tester.getRect(find.byKey(const Key('wellness_hud_close_button')));

        // Navigate Level 1 -> Level 2 -> Level 3 (Day 02)
        await tester.tap(find.byKey(const Key('wellness_week_card_1')));
        await tester.pumpAndSettle();
        final Rect closeRectL2 =
            tester.getRect(find.byKey(const Key('wellness_hud_close_button')));
        expect(closeRectL2, equals(closeRectL1));

        await tester.tap(find.byKey(const Key('wellness_day_card_w1_d2')));
        await tester.pumpAndSettle();
        final Rect closeRectL3 =
            tester.getRect(find.byKey(const Key('wellness_hud_close_button')));
        expect(closeRectL3, equals(closeRectL1));

        // Scroll down on Day 02 Level 3
        final scrollableFinder = find.descendant(
          of: find.byKey(const Key('wellness_hud_glass_shell')),
          matching: find.byType(SingleChildScrollView),
        );
        await tester.drag(scrollableFinder, const Offset(0, -350));
        await tester.pumpAndSettle();
        final SingleChildScrollView scrollAfterDrag =
            tester.widget<SingleChildScrollView>(scrollableFinder);
        expect(scrollAfterDrag.controller!.offset, greaterThan(50.0));

        // System Back (PopScope) steps Level 3 -> Level 2
        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('wellness_day_card_w1_d1')), findsOneWidget);

        // Open Day 01 -> scroll position MUST reset strictly to 0.0
        await tester.tap(find.byKey(const Key('wellness_day_card_w1_d1')));
        await tester.pumpAndSettle();
        final SingleChildScrollView scrollNewDay =
            tester.widget<SingleChildScrollView>(scrollableFinder);
        expect(scrollNewDay.controller!.offset, 0.0);

        // System Back steps Level 3 -> Level 2 -> Level 1 -> Close
        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('wellness_days_list_w1')), findsOneWidget);

        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('wellness_weeks_list')), findsOneWidget);

        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(closed, isTrue);
      },
    );

    testWidgets(
      'Scenarios 7-8: NEO cycle switch resets to Week 01 Day 01 pending, two-patient strict isolation, and badge decoupled from AuthSessionManager status',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        String serverCycleForAlpha = 'cyc_alpha_1';

        final harness = await _AtlasWellnessHarness.create(
          initialPatientId: 'pat_alpha',
          initialCycleId: 'cyc_alpha_1',
          handler: (http.Request req) async {
            final authHeader = req.headers['Authorization'] ?? '';
            final bool isBeta = authHeader.contains(
              base64Url
                  .encode(utf8.encode('"patient_id":"pat_beta"'))
                  .substring(4, 16),
            );
            // Parse JWT payload cleanly
            String callerPatient = 'pat_alpha';
            if (authHeader.startsWith('Bearer ')) {
              final parts = authHeader.substring(7).split('.');
              if (parts.length >= 2) {
                final normalized = base64Url.normalize(parts[1]);
                final payload =
                    json.decode(utf8.decode(base64Url.decode(normalized)))
                        as Map<String, dynamic>;
                callerPatient = payload['patient_id']?.toString() ?? 'pat_alpha';
              }
            }
            if (isBeta) callerPatient = 'pat_beta';

            if (req.url.path == '/api/v1/client/wellness/journal') {
              if (callerPatient == 'pat_beta') {
                return http.Response(
                  json.encode({
                    'cycle_id': 'cyc_beta_1',
                    'current_week': 1,
                    'current_day': 2,
                    'total_ready_reports': 1,
                    'weeks': [
                      {
                        'week_number': 1,
                        'ready_days_count': 1,
                        'total_days_count': 1,
                        'days': [
                          {
                            'calendar_week': 1,
                            'calendar_day': 1,
                            'report_date': '2026-12-01',
                            'status': 'ready',
                            'report_id': 'uwr_beta_w1_d1',
                            'title': 'Patient Beta Exclusive Report',
                            'has_full_report': true,
                          },
                        ],
                      },
                    ],
                  }),
                  200,
                );
              }
              if (serverCycleForAlpha == 'cyc_alpha_neo_2') {
                return http.Response(
                  json.encode(
                    _initialPendingJournalJson(cycleId: 'cyc_alpha_neo_2'),
                  ),
                  200,
                );
              }
              return http.Response(
                json.encode(
                  _multiWeekJournalJson(
                    cycleId: 'cyc_alpha_1',
                    reportIdPrefix: 'uwr_alpha',
                  ),
                ),
                200,
              );
            }
            if (req.url.path == '/api/v1/client/wellness/sync-status') {
              return http.Response(
                json.encode({
                  'cycle_id': callerPatient == 'pat_beta'
                      ? 'cyc_beta_1'
                      : serverCycleForAlpha,
                  'journal_state': 'ready',
                }),
                200,
              );
            }
            if (req.url.path == '/api/v1/client/cascade/status') {
              final cyc = callerPatient == 'pat_beta'
                  ? 'cyc_beta_1'
                  : serverCycleForAlpha;
              return http.Response(
                json.encode({
                  'patient_id': callerPatient,
                  'has_active_cycle': true,
                  'active_cycle_id': cyc,
                  'is_primary_consilium_completed': true,
                  'is_neo_reassessment': cyc == 'cyc_alpha_neo_2',
                }),
                200,
              );
            }
            if (req.url.path == '/api/v1/client/labs/state') {
              return http.Response(
                json.encode({'cycle_id': serverCycleForAlpha, 'categories': []}),
                200,
              );
            }
            return http.Response('{"reports": []}', 200);
          },
        );
        addTearDown(harness.dispose);

        await tester.pumpWidget(harness.wrapAtlas());
        await tester.pumpAndSettle();

        // Patient Alpha cycle 1 starts with 2 unread ready reports
        final badgeFinder =
            find.byKey(const Key('dashboard_smart_watch_unread_badge'));
        expect(find.descendant(of: badgeFinder, matching: find.text('2')), findsOneWidget);

        // Mark one report read in cycle 1 to verify cycle 1 read history survives NEO switch
        await harness.readStore.markReportRead(
          patientId: 'pat_alpha',
          cycleId: 'cyc_alpha_1',
          calendarWeek: 2,
          calendarDay: 1,
          reportId: 'uwr_alpha_w2_d1',
          updatedAtUtc: '2026-12-01T00:05:00+00:00',
        );
        await tester.pumpAndSettle();
        expect(find.descendant(of: badgeFinder, matching: find.text('1')), findsOneWidget);

        // Activate NEO cycle 2 on server and simulate app resume -> HUD resets to NEO Week 01 Day 01 pending, badge = 0
        serverCycleForAlpha = 'cyc_alpha_neo_2';
        tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
        await tester.pumpAndSettle();

        expect(badgeFinder, findsNothing);
        // Old cycle 1 read key is preserved without deletion
        expect(
          harness.readStore.readKeys.any((k) => k.contains('cyc_alpha_1')),
          isTrue,
        );

        await tester.tap(find.byKey(const Key('dashboard_smart_watch_pill')));
        await tester.pumpAndSettle();
        expect(find.text('Week 01'), findsOneWidget);
        expect(find.text('Week 02'), findsNothing);

        // Switch authenticated patient to Patient Beta -> HUD closes immediately, isolated journal loads (unread = 1)
        harness.authManager.setSessionForTesting(
          AuthSession(
            accessToken: _buildTestJwt(
              patientId: 'pat_beta',
              deviceId: 'dev_beta',
            ),
            refreshToken: 'rt_beta',
            expiresIn: 3600,
            expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
            refreshExpiresAt:
                DateTime.now().toUtc().add(const Duration(days: 30)),
            patientId: 'pat_beta',
            deviceId: 'dev_beta',
            scope: 'reports:read cycle:read vitals:read vitals:write',
          ),
          status: AuthSessionStatus.authenticated,
        );
        await tester.pumpAndSettle();

        // Patient Alpha's open HUD was immediately closed on patient switch
        expect(
          find.byKey(const Key('atlas_smart_watch_wellness_hud')),
          findsNothing,
        );
        // Patient Beta badge shows 1 (strictly isolated from Alpha)
        expect(find.descendant(of: badgeFinder, matching: find.text('1')), findsOneWidget);

        // Decoupled from AuthSessionManager status: badge remains cyan (#2CE8F5), never red
        final Container betaBadge = tester.widget<Container>(badgeFinder);
        expect(
          (betaBadge.decoration! as BoxDecoration).color,
          const Color(0xFF2CE8F5),
        );
      },
    );

    testWidgets(
      'Scenario 9: Backing out of Level 3 during in-flight fetch NEVER marks report read (§9.2)',
      (WidgetTester tester) async {
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        SharedPreferences.setMockInitialValues(<String, Object>{});
        final prefs = await SharedPreferences.getInstance();
        final store = WellnessReadStateStore(prefs: prefs);
        await store.load();
        addTearDown(store.dispose);

        final completer = Completer<WellnessDailyReportDetailResponse>();
        int markReadCalls = 0;

        final journal = WellnessJournalResponse.fromJson(<String, dynamic>{
          'cycle_id': 'cyc_race',
          'current_week': 1,
          'current_day': 1,
          'total_ready_reports': 1,
          'weeks': [
            {
              'week_number': 1,
              'ready_days_count': 1,
              'total_days_count': 1,
              'days': [
                {
                  'calendar_week': 1,
                  'calendar_day': 1,
                  'report_date': '2026-12-02',
                  'status': 'ready',
                  'report_id': 'rep_race_w1_d1',
                  'has_full_report': true,
                  'updated_at_utc': '2026-12-02T06:00:00+00:00',
                },
              ],
            },
          ],
        });

        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: SmartWatchWellnessHud(
                patientId: 'pat_race',
                journal: journal,
                readStateStore: store,
                onCloseComplete: () {},
                onRefreshJournal: () async {},
                onFetchDailyReport: (int w, int d) => completer.future,
                onMarkReportRead: ({
                  required String cycleId,
                  required int calendarWeek,
                  required int calendarDay,
                  required String reportId,
                  String? updatedAtUtc,
                }) async {
                  markReadCalls++;
                  await store.markReportRead(
                    patientId: 'pat_race',
                    cycleId: cycleId,
                    calendarWeek: calendarWeek,
                    calendarDay: calendarDay,
                    reportId: reportId,
                    updatedAtUtc: updatedAtUtc,
                  );
                },
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // Enter Week 01 -> tap Day 01 (starts delayed fetch + 280ms slide)
        await tester.tap(find.byKey(const Key('wellness_week_card_1')));
        await tester.pumpAndSettle();
        expect(find.byKey(const Key('wellness_day_dot_w1_d1')), findsOneWidget);

        await tester.tap(find.byKey(const Key('wellness_day_card_w1_d1')));
        // Pump animation start + 280ms slide completion while fetch is still pending
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 350));

        // User immediately taps Back (<) BEFORE report finishes loading
        await tester.tap(find.byKey(const Key('wellness_hud_back_button')));
        await tester.pumpAndSettle();

        // Now late server response arrives while user is back on Level 2
        completer.complete(
          WellnessDailyReportDetailResponse(
            cycleId: 'cyc_race',
            calendarWeek: 1,
            calendarDay: 1,
            reportDate: '2026-12-02',
            status: WellnessDayStatus.ready,
            reportId: 'rep_race_w1_d1',
            createdAtUtc: '2026-12-02T06:00:00+00:00',
            report: ClientUserWellnessReport.fromJson(
              _buildClientReportJson(
                week: 1,
                day: 1,
                reportDate: '2026-12-02',
                title: 'Delayed Wellness Report',
                summary: 'Should not be marked read when user backed out.',
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        // Report MUST remain unread
        expect(markReadCalls, 0);
        expect(store.readKeys, isEmpty);
        expect(find.byKey(const Key('wellness_day_dot_w1_d1')), findsOneWidget);
        expect(
          store.countUnreadDays(patientId: 'pat_race', journal: journal),
          1,
        );
      },
    );

    testWidgets(
      'Scenario 10: Compact landscape & narrow split-screen viewports render safely without ArgumentError',
      (WidgetTester tester) async {
        SharedPreferences.setMockInitialValues(<String, Object>{});
        final prefs = await SharedPreferences.getInstance();
        final store = WellnessReadStateStore(prefs: prefs);
        await store.load();
        addTearDown(store.dispose);

        final journal = WellnessJournalResponse.fromJson(
          _initialPendingJournalJson(cycleId: 'cyc_compact'),
        );

        for (final Size viewport in const <Size>[
          Size(800, 340), // Landscape phone where safeHeight - 24 < 360
          Size(240, 320), // Ultra-narrow split-screen pane where width < 260
        ]) {
          tester.view.physicalSize = viewport;
          tester.view.devicePixelRatio = 1.0;

          await tester.pumpWidget(
            MaterialApp(
              home: Scaffold(
                body: SmartWatchWellnessHud(
                  patientId: 'pat_compact',
                  journal: journal,
                  readStateStore: store,
                  onCloseComplete: () {},
                  onRefreshJournal: () async {},
                  onFetchDailyReport: (int w, int d) async =>
                      const WellnessDailyReportDetailResponse(
                    cycleId: 'cyc_compact',
                    calendarWeek: 1,
                    calendarDay: 1,
                    status: WellnessDayStatus.pending,
                    isPlaceholder: true,
                  ),
                  onMarkReportRead: ({
                    required String cycleId,
                    required int calendarWeek,
                    required int calendarDay,
                    required String reportId,
                    String? updatedAtUtc,
                  }) async {},
                ),
              ),
            ),
          );
          await tester.pumpAndSettle();

          expect(tester.takeException(), isNull);
          expect(find.byKey(const Key('wellness_hud_glass_shell')), findsOneWidget);
          final Size rendered =
              tester.getSize(find.byKey(const Key('wellness_hud_glass_shell')));
          expect(rendered.width, lessThanOrEqualTo(viewport.width));
          expect(rendered.height, lessThanOrEqualTo(viewport.height));
        }

        tester.view.resetPhysicalSize();
      },
    );
  });
}
