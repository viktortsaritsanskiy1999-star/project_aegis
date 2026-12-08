// ignore_for_file: depend_on_referenced_packages
import 'dart:convert';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/curator_chat_screen.dart';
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
import 'package:aegis_health/services/vitals_alert_context.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/neo_floating_capsule.dart';
import 'package:aegis_health/widgets/vitals_activity_check_modal.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

String _testJwt({required String patientId, required String deviceId}) {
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
        'jti': 'jti_${patientId}_1',
        'exp': DateTime.now()
                .add(const Duration(hours: 2))
                .millisecondsSinceEpoch ~/
            1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig';
}

AuthSession _buildSession({
  required String patientId,
  required String deviceId,
}) {
  final now = DateTime.now().toUtc();
  return AuthSession(
    accessToken: _testJwt(patientId: patientId, deviceId: deviceId),
    expiresIn: 3600,
    expiresAt: now.add(const Duration(hours: 2)),
    refreshToken: 'ref_$patientId',
    refreshExpiresAt: now.add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope:
        'cascade:intake cascade:run cycle:read reports:read vitals:read vitals:write chat:read chat:write',
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage vaultStorage;

  setUp(() {
    SharedPreferences.resetStatic();
    SharedPreferences.setMockInitialValues({});
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
    vaultStorage = InMemoryVaultStorage();
    VaultStorageService.setStorageForTesting(vaultStorage);
  });

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultService.resetWriteQueueForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  testWidgets(
    'Phase 1: Mode 2 "No, I am at rest" passes emergencyChatId and opens RED ATHENA // EMERGENCY CHAT with clean patient text',
    (WidgetTester tester) async {
      const patientId = 'pat_p1_m2_ui';
      const deviceId = 'dev_p1_m2';
      const cycleId = 'cyc_p1_m2_ui';
      const episodeId = 'ep_mode2_cyc_p1_m2_ui_abc123';
      const emgChatId = 'chat_${cycleId}_emg_$episodeId';
      String? requestedHistoryChatId;

      final tokenStorage = InMemoryAuthTokenStorage();
      await tokenStorage.saveSession(
        _buildSession(patientId: patientId, deviceId: deviceId),
      );

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8080',
        client: MockClient((http.Request req) async {
          final path = req.url.path;
          if (path == '/api/v1/vitals/mode2/workout-response') {
            return http.Response(
              jsonEncode({
                'episode_id': episodeId,
                'cycle_id': cycleId,
                'emergency_chat_id': emgChatId,
                'status': 'active',
                'started_at_utc': '2026-11-20T10:00:00Z',
                'baseline_pulse': 68,
                'trigger_pulse': 152,
                'min_pulse': 152,
                'max_pulse': 152,
                'latest_pulse': 152,
                'latest_spo2': 94,
                'workout_context': 'not_working_out',
                'samples_count': 1,
                'events_count': 2,
                'user_statements_count': 1,
                'last_athena_reply': 'Please sit down and breathe slowly.',
                'emergency_trigger': false,
                'idempotent_replay': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (path == '/api/v1/client/chat/athena/history') {
            requestedHistoryChatId = req.url.queryParameters['chat_id'];
            return http.Response(
              jsonEncode({
                'cycle_id': cycleId,
                'chat_id': emgChatId,
                'chat_type': 'emergency',
                'thread_status': 'active',
                'active_weekly_chat_id': 'chat_${cycleId}_w1',
                'active_emergency_chat_id': emgChatId,
                'threads': [
                  {
                    'chat_id': 'chat_${cycleId}_w1',
                    'chat_type': 'weekly',
                    'title': 'Week 1',
                    'cycle_id': cycleId,
                    'patient_id': patientId,
                    'week_number': 1,
                    'status': 'active',
                    'created_at_utc': '2026-11-20T08:00:00Z',
                  },
                  {
                    'chat_id': emgChatId,
                    'chat_type': 'emergency',
                    'title': 'Emergency ($episodeId)',
                    'cycle_id': cycleId,
                    'patient_id': patientId,
                    'week_number': 1,
                    'episode_id': episodeId,
                    'status': 'active',
                    'created_at_utc': '2026-11-20T10:00:00Z',
                  },
                ],
                'messages': [
                  {
                    'message_id': 'msg_m2_init',
                    'sender': 'curator',
                    'text': 'I noticed an elevated heart rate. Are you exercising?',
                    'timestamp': '2026-11-20T10:00:00Z',
                    'chat_id': emgChatId,
                    'chat_type': 'emergency',
                    'episode_id': episodeId,
                  },
                  {
                    'message_id': 'msg_m2_user',
                    'sender': 'user',
                    'text': 'Нет, я не тренируюсь',
                    'timestamp': '2026-11-20T10:00:30Z',
                    'chat_id': emgChatId,
                    'chat_type': 'emergency',
                    'episode_id': episodeId,
                  },
                  {
                    'message_id': 'msg_m2_reply',
                    'sender': 'curator',
                    'text': 'Please sit down and breathe slowly.',
                    'timestamp': '2026-11-20T10:00:31Z',
                    'chat_id': emgChatId,
                    'chat_type': 'emergency',
                    'episode_id': episodeId,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response(
            '{}',
            200,
            headers: {'content-type': 'application/json'},
          );
        }),
      );

      final auth = AuthSessionManager(
        apiClient: apiClient,
        storage: tokenStorage,
      );
      await auth.initialize();

      final timeService = TimeService();
      final vault = VaultService();
      vault.bindAuthSessionManager(auth);
      await vault.initFuture;
      await vault.setActivePatientId(patientId);
      vault.saveVitalsThresholds(
        const VitalsThresholds(
          minPessimumBpm: 46,
          maxPessimumBpm: 112,
          maxSpikeDeltaBpm: 28,
          clinicalRationale: 'Phase 1 test thresholds',
        ).toJson(),
      );
      await vault.recordClientReports(
        cycleId: cycleId,
        reports: [
          ClientModelReportResponse.fromJson({
            'report_id': 'rep_p1_$cycleId',
            'cycle_id': cycleId,
            'model': 'gemini-3.1-pro',
            'report_type': 'user_overall_report',
            'privacy_level': 'client_facing',
            'version': 1,
            'content': {
              'title': 'Primary Consilium',
              'summary': 'Baseline established.',
              'report_date': '2026-11-20',
            },
            'created_at': '2026-11-20T08:00:00Z',
          }),
        ],
        expectedPatientId: patientId,
      );

      final vitalsMonitor = VitalsMonitorService(
        timeService,
        vault,
        authSessionManager: auth,
        apiClient: apiClient,
      );
      addTearDown(() {
        vitalsMonitor.dispose();
        vault.dispose();
        auth.dispose();
      });

      final now = DateTime.utc(2026, 11, 20, 10, 0, 0);
      vitalsMonitor.onNewPulseRead(
        68,
        timestamp: now.subtract(const Duration(minutes: 2)),
        source: 'watch_sensor',
      );
      vitalsMonitor.onNewPulseRead(
        70,
        timestamp: now.subtract(const Duration(minutes: 1)),
        source: 'watch_sensor',
      );
      vitalsMonitor.onNewPulseRead(
        152,
        timestamp: now,
        source: 'watch_sensor',
        spo2: 94,
      );

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VitalsMonitorService>.value(
              value: vitalsMonitor,
            ),
          ],
          child: MaterialApp(
            home: Scaffold(
              body: Builder(
                builder: (ctx) => Center(
                  child: ElevatedButton(
                    key: const Key('open_m2_modal'),
                    onPressed: () => VitalsActivityCheckModal.show(ctx),
                    child: const Text('Open'),
                  ),
                ),
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.byKey(const Key('open_m2_modal')));
      await tester.pumpAndSettle();

      final noBtn = find.byKey(const Key('mode2_no_button'));
      expect(noBtn, findsOneWidget);
      await tester.tap(noBtn);
      await tester.pumpAndSettle();

      // CuratorChatScreen must open directly into the emergency thread
      expect(find.byType(CuratorChatScreen), findsOneWidget);
      expect(requestedHistoryChatId, equals(emgChatId));
      expect(find.text('ATHENA // EMERGENCY CHAT'), findsOneWidget);
      expect(find.text('Нет, я не тренируюсь'), findsOneWidget);
      expect(find.textContaining('[Mode 2 Update]'), findsNothing);
      expect(find.textContaining('[Vitals Alert]'), findsNothing);
      expect(find.textContaining('ТРЕВОЖНЫЙ СИГНАЛ'), findsNothing);
    },
  );

  testWidgets(
    'Phase 1: AtlasScreen with document_ready shows NeoFloatingCapsule and ZERO legacy ReferralBanner',
    (WidgetTester tester) async {
      const patientId = 'pat_p1_no_ref_banner';
      const deviceId = 'dev_p1_no_ref';
      const cycleId = 'cyc_p1_no_ref';
      const reportId = 'doc_ref_p1_001';

      final prefs = await SharedPreferences.getInstance();
      final neoUiStore = NeoCycleUiStateStore(prefs: prefs);
      await neoUiStore.load();

      final tokenStorage = InMemoryAuthTokenStorage();
      await tokenStorage.saveSession(
        _buildSession(patientId: patientId, deviceId: deviceId),
      );

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8080',
        client: MockClient((http.Request req) async {
          final path = req.url.path;
          if (path == '/api/v1/client/cascade/status') {
            return http.Response(
              jsonEncode({
                'patient_id': patientId,
                'has_active_cycle': true,
                'active_cycle_id': cycleId,
                'active_cycle_status': 'active',
                'is_primary_consilium_completed': true,
                'is_neo_reassessment': false,
                'reassessment_status': null,
                'has_active_referral': true,
                'referral_status': {
                  'has_active_referral': true,
                  'status': 'document_ready',
                  'document_generation_state': 'ready',
                  'document_report_id': reportId,
                  'urgency': 'priority',
                  'target_specialties': ['Cardiology'],
                },
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (path == '/api/v1/client/referral/documents' ||
              path == '/api/v1/client/reports/doctor-documents') {
            return http.Response(
              jsonEncode({
                'documents': [
                  {
                    'report_id': reportId,
                    'cycle_id': cycleId,
                    'sprint_id': 'sprint_${cycleId}_w1',
                    'referral_id': 'ref_$reportId',
                    'created_at_utc': '2026-12-02T09:00:00Z',
                    'report_date': '2026-12-02',
                    'title': 'AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR',
                    'available_formats': ['pdf', 'docx', 'md'],
                    'summary': 'Specialist review summary.',
                    'urgency': 'priority',
                    'target_specialties': ['Cardiology'],
                    'cycle_status': 'active',
                    'document_version': 1,
                  },
                ],
                'total': 1,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (path == '/api/v1/reports/client' ||
              path == '/api/v1/client/reports') {
            return http.Response(
              jsonEncode({'reports': []}),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (path == '/api/v1/client/vitals/summary') {
            return http.Response(
              jsonEncode({'status': 'ok', 'has_data': false}),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (path == '/api/v1/client/wellness/hud') {
            return http.Response(
              jsonEncode({'weeks': [], 'unread_count': 0}),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (path == '/api/v1/client/chat/athena/history') {
            return http.Response(
              jsonEncode({
                'cycle_id': cycleId,
                'chat_id': 'chat_${cycleId}_w1',
                'chat_type': 'weekly',
                'thread_status': 'active',
                'threads': [],
                'messages': [],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response(
            '{}',
            200,
            headers: {'content-type': 'application/json'},
          );
        }),
      );

      final auth = AuthSessionManager(
        apiClient: apiClient,
        storage: tokenStorage,
      );
      await auth.initialize();

      final timeService = TimeService();
      final vault = VaultService();
      vault.bindAuthSessionManager(auth);
      await vault.initFuture;
      await vault.setActivePatientId(patientId);
      await vault.recordClientReports(
        cycleId: cycleId,
        reports: [
          ClientModelReportResponse.fromJson({
            'report_id': 'rep_p1_$cycleId',
            'cycle_id': cycleId,
            'model': 'gemini-3.1-pro',
            'report_type': 'user_overall_report',
            'privacy_level': 'client_facing',
            'version': 1,
            'content': {
              'title': 'Primary Consilium',
              'summary': 'Baseline established.',
              'report_date': '2026-12-02',
            },
            'created_at': '2026-12-02T08:00:00Z',
          }),
        ],
        expectedPatientId: patientId,
      );

      final vitalsMonitor = VitalsMonitorService(
        timeService,
        vault,
        authSessionManager: auth,
        apiClient: apiClient,
      );
      final syncQueue = VitalsSyncQueue(
        apiClient: apiClient,
        authSessionManager: auth,
        enforcePatientIsolation: true,
      );
      final healthProvider = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
        syncQueue: syncQueue,
      );

      addTearDown(() {
        vitalsMonitor.dispose();
        vault.dispose();
        auth.dispose();
        syncQueue.dispose();
        healthProvider.dispose();
      });

      await tester.binding.setSurfaceSize(const Size(412, 915));
      addTearDown(() => tester.binding.setSurfaceSize(null));

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
            ChangeNotifierProvider<VaultService>.value(value: vault),
            ChangeNotifierProvider<TimeService>.value(value: timeService),
            ChangeNotifierProvider<VitalsMonitorService>.value(
              value: vitalsMonitor,
            ),
            ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
            ChangeNotifierProvider<HealthDataProvider>.value(
              value: healthProvider,
            ),
            ChangeNotifierProvider<NeoCycleUiStateStore>.value(
              value: neoUiStore,
            ),
          ],
          child: MaterialApp(
            home: AtlasScreen(
              debugToolsEnabledOverride: false,
              customNeoUiStateStore: neoUiStore,
            ),
          ),
        ),
      );

      await tester.pump();
      await tester.pump(const Duration(milliseconds: 300));
      await tester.pump(const Duration(milliseconds: 300));

      // NeoFloatingCapsule MUST appear
      expect(find.byType(NeoFloatingCapsule), findsOneWidget);
      expect(find.text('New clinical cycle ready'), findsOneWidget);

      // Legacy ReferralBanner MUST NOT appear anywhere on Dashboard
      expect(find.byKey(const Key('referral_banner')), findsNothing);
      expect(find.textContaining('available in Safe'), findsNothing);
      expect(find.textContaining('Doctor Summary Ready'), findsNothing);
    },
  );
}
