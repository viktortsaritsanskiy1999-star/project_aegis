// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/api/vitals_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/auth/native_auth_coordinator_client.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';

String _jwt({
  required String patientId,
  String deviceId = 'dev_tech01a_1',
  int seq = 1,
}) {
  final h = base64Url.encode(utf8.encode(json.encode({'alg': 'HS256', 'typ': 'JWT'}))).replaceAll('=', '');
  final p = base64Url
      .encode(utf8.encode(json.encode({
        'sub': patientId,
        'patient_id': patientId,
        'did': deviceId,
        'type': 'access',
        'jti': 'jti_${patientId}_$seq',
      })))
      .replaceAll('=', '');
  return '$h.$p.c2lnX3RlY2gwMWFfdGVzdA';
}

class _FakeNativeAuthCoordinatorClient implements NativeAuthCoordinatorClient {
  NativeAuthSessionSnapshot? authoritative;
  void Function(NativeAuthSessionSnapshot snapshot)? _handler;
  int refreshCalls = 0;
  int clearCalls = 0;
  int syncCalls = 0;

  @override
  bool get isAuthoritativeOwner => true;
  NativeRefreshResult Function({
    required String expectedPatientId,
    required String expectedDeviceId,
    String? failedAccessToken,
    required bool forceRefresh,
  })? onRefresh;

  void emitNativeUpdate(NativeAuthSessionSnapshot snapshot) {
    authoritative = snapshot;
    _handler?.call(snapshot);
  }

  @override
  void setSessionUpdateHandler(void Function(NativeAuthSessionSnapshot snapshot)? handler) {
    _handler = handler;
  }

  @override
  Future<NativeAuthSessionSnapshot?> readAuthoritativeSession() async => authoritative;

  @override
  Future<NativeAuthSessionSnapshot?> syncSession({
    required AuthSession session,
    required String apiBaseUrl,
    int stateVersion = 0,
    bool isExplicitFreshLogin = false,
  }) async {
    syncCalls++;
    final current = authoritative;
    if (current != null &&
        current.patientId == session.patientId &&
        current.deviceId == session.deviceId) {
      if (current.reauthRequired && current.refreshToken == session.refreshToken) {
        return current;
      }
      if (!current.reauthRequired &&
          current.refreshToken != session.refreshToken &&
          current.expiresAt.isAfter(session.expiresAt)) {
        return current;
      }
    }
    authoritative = NativeAuthSessionSnapshot(
      patientId: session.patientId,
      deviceId: session.deviceId,
      apiBaseUrl: apiBaseUrl,
      accessToken: session.accessToken,
      refreshToken: session.refreshToken,
      expiresAt: session.expiresAt,
      refreshExpiresAt: session.refreshExpiresAt,
      scope: session.scope,
      stateVersion: (current?.stateVersion ?? 0) + 1,
      sessionGeneration: current?.sessionGeneration ?? 1,
      reauthRequired: false,
    );
    return authoritative;
  }

  @override
  Future<NativeRefreshResult> refreshTokensSingleFlight({
    required String expectedPatientId,
    required String expectedDeviceId,
    String? failedAccessToken,
    bool forceRefresh = true,
  }) async {
    refreshCalls++;
    if (onRefresh != null) {
      return onRefresh!(
        expectedPatientId: expectedPatientId,
        expectedDeviceId: expectedDeviceId,
        failedAccessToken: failedAccessToken,
        forceRefresh: forceRefresh,
      );
    }
    return const NativeRefreshResult(outcome: NativeRefreshOutcome.unsupported);
  }

  @override
  Future<void> clearSession() async {
    clearCalls++;
    authoritative = null;
  }

  @override
  void dispose() {
    _handler = null;
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues({});
  });

  group('TECH-01A TASK A — Flutter <-> Native Single-Owner Refresh Coordination', () {
    test('loadSession adopts fresher background-rotated native token pair with zero old-token reuse', () async {
      final now = DateTime.now().toUtc();
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          deviceId: 'dev_1',
          patientId: 'pat_1',
          accessToken: _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 1),
          refreshToken: 'rt_v1_stale',
          expiresIn: 60,
          expiresAt: now.subtract(const Duration(minutes: 5)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write vitals:read',
        ),
      );

      final native = _FakeNativeAuthCoordinatorClient()
        ..authoritative = NativeAuthSessionSnapshot(
          patientId: 'pat_1',
          deviceId: 'dev_1',
          apiBaseUrl: 'https://api.aegis.local',
          accessToken: _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 2),
          refreshToken: 'rt_v2_rotated_by_worker',
          expiresAt: now.add(const Duration(minutes: 45)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write vitals:read',
          stateVersion: 2,
          sessionGeneration: 1,
          reauthRequired: false,
        );

      int dartHttpRefreshCalls = 0;
      final api = AegisApiClient(
        baseUrl: 'https://api.aegis.local',
        client: MockClient((req) async {
          if (req.url.path.contains('/auth/refresh')) {
            dartHttpRefreshCalls++;
          }
          return http.Response('{"detail":"unexpected"}', 500);
        }),
      );

      final manager = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
      );
      addTearDown(manager.dispose);

      final loaded = await manager.loadSession();
      expect(loaded, isNotNull);
      expect(loaded!.accessToken, _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 2));
      expect(loaded.refreshToken, 'rt_v2_rotated_by_worker');
      expect(manager.status, AuthSessionStatus.authenticated);
      expect(dartHttpRefreshCalls, 0);

      final persisted = await storage.loadSession();
      expect(persisted?.refreshToken, 'rt_v2_rotated_by_worker');
    });

    test('single-flight refresh delegates to Android native owner with zero direct Dart /auth/refresh calls', () async {
      final now = DateTime.now().toUtc();
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          deviceId: 'dev_1',
          patientId: 'pat_1',
          accessToken: _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 1),
          refreshToken: 'rt_v1',
          expiresIn: 60,
          expiresAt: now.subtract(const Duration(seconds: 30)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write vitals:read',
        ),
      );

      final native = _FakeNativeAuthCoordinatorClient();
      native.onRefresh = ({
        required String expectedPatientId,
        required String expectedDeviceId,
        String? failedAccessToken,
        required bool forceRefresh,
      }) {
        final rotated = NativeAuthSessionSnapshot(
          patientId: expectedPatientId,
          deviceId: expectedDeviceId,
          apiBaseUrl: 'https://api.aegis.local',
          accessToken: _jwt(patientId: expectedPatientId, deviceId: expectedDeviceId, seq: 3),
          refreshToken: 'rt_v3_from_native_single_flight',
          expiresAt: now.add(const Duration(minutes: 60)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write vitals:read',
          stateVersion: 3,
          sessionGeneration: 1,
          reauthRequired: false,
        );
        native.authoritative = rotated;
        return NativeRefreshResult(
          outcome: NativeRefreshOutcome.ready,
          session: rotated,
          wasRefreshed: true,
        );
      };

      int dartRefreshCalls = 0;
      final api = AegisApiClient(
        baseUrl: 'https://api.aegis.local',
        client: MockClient((req) async {
          if (req.url.path.contains('/auth/refresh')) dartRefreshCalls++;
          return http.Response('{}', 500);
        }),
      );

      final manager = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
      );
      addTearDown(manager.dispose);

      await manager.loadSession();
      final token = await manager.getValidAccessToken();
      expect(token, _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 3));
      expect(native.refreshCalls, 1);
      expect(dartRefreshCalls, 0);
      expect((await storage.loadSession())?.refreshToken, 'rt_v3_from_native_single_flight');
    });

    test('indeterminate native crash/timeout forces honest reauthRequired without token replay', () async {
      final now = DateTime.now().toUtc();
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          deviceId: 'dev_1',
          patientId: 'pat_1',
          accessToken: _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 1),
          refreshToken: 'rt_uncertain',
          expiresIn: 60,
          expiresAt: now.add(const Duration(minutes: 10)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write',
        ),
      );

      final native = _FakeNativeAuthCoordinatorClient()
        ..authoritative = NativeAuthSessionSnapshot(
          patientId: 'pat_1',
          deviceId: 'dev_1',
          apiBaseUrl: 'https://api.aegis.local',
          accessToken: _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 1),
          refreshToken: 'rt_uncertain',
          expiresAt: now.subtract(const Duration(minutes: 1)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write',
          stateVersion: 2,
          sessionGeneration: 1,
          reauthRequired: true,
          reauthReason: 'refresh_indeterminate_after_restart',
        );

      final api = AegisApiClient(
        baseUrl: 'https://api.aegis.local',
        client: MockClient((_) async => http.Response('{}', 500)),
      );

      final manager = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
      );
      addTearDown(manager.dispose);

      final loaded = await manager.loadSession();
      expect(loaded, isNotNull);
      expect(manager.status, AuthSessionStatus.expired);
      expect(manager.isRefreshIndeterminate, isTrue);
      expect(await manager.getValidAccessToken(), isNull);
      expect(native.refreshCalls, 0);
    });

    test('syncFromNativeIfNewer adopts background native update on resume without patient reset', () async {
      final now = DateTime.now().toUtc();
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          deviceId: 'dev_1',
          patientId: 'pat_1',
          accessToken: _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 1),
          refreshToken: 'rt_v1',
          expiresIn: 1800,
          expiresAt: now.add(const Duration(minutes: 10)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write',
        ),
      );

      final native = _FakeNativeAuthCoordinatorClient();
      final api = AegisApiClient(
        baseUrl: 'https://api.aegis.local',
        client: MockClient((_) async => http.Response('{}', 500)),
      );
      final manager = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
      );
      addTearDown(manager.dispose);

      await manager.loadSession();
      expect(manager.currentSession?.refreshToken, 'rt_v1');

      // Native worker rotates while Flutter is backgrounded
      native.authoritative = NativeAuthSessionSnapshot(
        patientId: 'pat_1',
        deviceId: 'dev_1',
        apiBaseUrl: 'https://api.aegis.local',
        accessToken: _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 4),
        refreshToken: 'rt_v4_bg_worker',
        expiresAt: now.add(const Duration(minutes: 55)),
        refreshExpiresAt: now.add(const Duration(days: 30)),
        scope: 'vitals:write',
        stateVersion: 4,
        sessionGeneration: 1,
        reauthRequired: false,
      );

      await manager.syncFromNativeIfNewer();
      expect(manager.currentSession?.accessToken, _jwt(patientId: 'pat_1', deviceId: 'dev_1', seq: 4));
      expect(manager.currentSession?.refreshToken, 'rt_v4_bg_worker');
      expect(manager.confirmedAttributionPatientId, 'pat_1');
    });
  });

  group('TECH-01A TASK B Gap #7 — PendingMode2ResponseOperation Automatic Retry', () {
    Future<({
      TimeService timeService,
      VaultService vaultService,
      AuthSessionManager authManager,
      AegisApiClient apiClient,
      VitalsMonitorService vitalsService,
    })> buildMode2Harness({
      required Future<http.Response> Function(http.Request) handler,
      String patientId = 'pat_mode2',
      String cycleId = 'cyc_1',
      List<Duration>? retryDelays,
    }) async {
      final now = DateTime.now().toUtc();
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          deviceId: 'dev_m2',
          patientId: patientId,
          accessToken: _jwt(patientId: patientId, deviceId: 'dev_m2', seq: 1),
          refreshToken: 'rt_m2_1',
          expiresIn: 1800,
          expiresAt: now.add(const Duration(minutes: 30)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:read vitals:write chat:read chat:write',
        ),
      );
      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient(handler),
      );
      final authManager = AuthSessionManager(apiClient: apiClient, storage: storage);
      await authManager.initialize();

      final timeService = TimeService();
      final vaultService = VaultService();
      vaultService.bindAuthSessionManager(authManager);
      await vaultService.initFuture;
      await vaultService.setActivePatientId(patientId);
      await vaultService.recordClientReports(
        cycleId: cycleId,
        reports: [
          ClientModelReportResponse.fromJson({
            'report_id': 'rep_$cycleId',
            'cycle_id': cycleId,
            'model': 'gemini-3.1-pro',
            'report_type': 'user_overall_report',
            'privacy_level': 'client_facing',
            'version': 1,
            'content': {
              'title': 'Primary Consilium',
              'summary': 'Baseline established.',
              'report_date': '2026-12-08',
            },
            'created_at': '2026-12-08T10:00:00Z',
          }),
        ],
        expectedPatientId: patientId,
      );

      final vitalsService = VitalsMonitorService(
        timeService,
        vaultService,
        authSessionManager: authManager,
        apiClient: apiClient,
        mode2AutoRetryDelays: retryDelays ?? const [Duration(milliseconds: 40), Duration(milliseconds: 80)],
      );

      return (
        timeService: timeService,
        vaultService: vaultService,
        authManager: authManager,
        apiClient: apiClient,
        vitalsService: vitalsService,
      );
    }

    test('offline Mode 2 NO reply auto-retries with exact same Idempotency-Key and measured_at', () async {
      int mode2Calls = 0;
      final observedKeys = <String>[];
      final observedMeasuredAt = <String>[];

      final h = await buildMode2Harness(
        handler: (req) async {
          if (req.url.path.endsWith('/api/v1/vitals/mode2/workout-response')) {
            mode2Calls++;
            observedKeys.add(req.headers['Idempotency-Key'] ?? '');
            final body = json.decode(req.body) as Map<String, dynamic>;
            observedMeasuredAt.add(body['measured_at']?.toString() ?? '');
            if (mode2Calls == 1) {
              throw http.ClientException('Offline during initial Mode 2 NO response');
            }
            return http.Response(
              json.encode({
                'episode_id': 'ep_auto_retry_1',
                'cycle_id': 'cyc_1',
                'status': 'monitoring',
                'started_at_utc': '2026-12-08T12:00:00Z',
                'baseline_pulse': 68,
                'trigger_pulse': 152,
                'min_pulse': 68,
                'max_pulse': 152,
                'latest_pulse': 152,
                'samples_count': 1,
                'events_count': 1,
                'user_statements_count': 1,
                'last_athena_reply': 'Please sit down and rest.',
                'emergency_trigger': true,
                'idempotent_replay': false,
              }),
              200,
            );
          }
          return http.Response('{}', 404);
        },
        retryDelays: const [Duration(milliseconds: 30)],
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
      });

      h.vitalsService.syncAuthoritativeMonitoringParameters(
        referenceBaselineBpm: 68,
        referenceBaselineSource: 'hr01',
        authoritativeParametersAvailable: true,
      );
      final spikeTime = h.timeService.now.toUtc();
      h.vitalsService.syncFromServerWorkoutConfirmationDirective(
        requestId: 'wc_ep_auto_retry_1',
        episodeId: 'ep_auto_retry_1',
        triggerPulse: 152,
        baselinePulse: 68,
        measuredAtUtc: spikeTime,
      );

      final first = await h.vitalsService.handleUserActivityResponse(isActivity: false);
      expect(first.succeeded, isFalse);
      expect(first.isPending, isTrue);
      expect(h.vitalsService.hasPendingMode2Response, isTrue);
      expect(mode2Calls, 1);

      // Bounded automatic retry timer fires after 30ms without manual tap!
      await Future<void>.delayed(const Duration(milliseconds: 120));

      expect(mode2Calls, 2);
      expect(observedKeys.length, 2);
      expect(observedKeys[1], observedKeys[0], reason: 'Must reuse exact original Idempotency-Key');
      expect(observedMeasuredAt[1], observedMeasuredAt[0], reason: 'Must preserve exact measured_at');
      expect(h.vitalsService.hasPendingMode2Response, isFalse);
      expect(h.vitalsService.currentState, AlertState.inChatWithAthena);
      expect(h.vitalsService.confirmedServerEpisodeId, 'ep_auto_retry_1');
    });

    test('expired non-workout pending op is discarded without firing stale clinical POST', () async {
      int mode2Calls = 0;
      final h = await buildMode2Harness(
        handler: (req) async {
          if (req.url.path.endsWith('/api/v1/vitals/mode2/workout-response')) {
            mode2Calls++;
          }
          return http.Response('{}', 200);
        },
        retryDelays: const [Duration(minutes: 10)],
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
      });

      final staleTime = h.timeService.now.toUtc().subtract(const Duration(minutes: 25));
      await h.vaultService.savePendingMode2ResponseOperation(
        PendingMode2ResponseOperation(
          patientId: 'pat_mode2',
          cycleId: 'cyc_1',
          idempotencyKey: 'wc_stale_ep_1',
          isWorkout: false,
          triggerPulse: 155,
          baselinePulse: 70,
          measuredAtUtc: staleTime.toIso8601String(),
          source: 'watch_sensor',
          isSimulated: false,
          status: 'retry_ready',
          createdAtUtc: staleTime.toIso8601String(),
          updatedAtUtc: staleTime.toIso8601String(),
        ),
        expectedPatientId: 'pat_mode2',
        expectedSessionEpoch: h.vaultService.sessionEpoch,
      );

      final res = await h.vitalsService.retryPendingMode2ResponseIfEligible();
      expect(res, isNull);
      expect(mode2Calls, 0);
      expect(h.vitalsService.hasPendingMode2Response, isFalse);
      expect(h.vitalsService.lastMode2ErrorCode, 'mode2_pending_expired');
    });

    test('pending op from closed prior NEO cycle is fenced and cleared without network replay', () async {
      int mode2Calls = 0;
      final h = await buildMode2Harness(
        handler: (req) async {
          if (req.url.path.endsWith('/api/v1/vitals/mode2/workout-response')) {
            mode2Calls++;
          }
          return http.Response('{}', 200);
        },
        cycleId: 'cyc_2',
        retryDelays: const [Duration(minutes: 10)],
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
      });

      final recentTime = h.timeService.now.toUtc().subtract(const Duration(minutes: 2));
      await h.vaultService.savePendingMode2ResponseOperation(
        PendingMode2ResponseOperation(
          patientId: 'pat_mode2',
          cycleId: 'cyc_1',
          idempotencyKey: 'wc_old_cycle_ep',
          isWorkout: false,
          triggerPulse: 150,
          baselinePulse: 68,
          measuredAtUtc: recentTime.toIso8601String(),
          source: 'watch_sensor',
          isSimulated: false,
          status: 'retry_ready',
          createdAtUtc: recentTime.toIso8601String(),
          updatedAtUtc: recentTime.toIso8601String(),
        ),
        expectedPatientId: 'pat_mode2',
        expectedSessionEpoch: h.vaultService.sessionEpoch,
      );

      final res = await h.vitalsService.retryPendingMode2ResponseIfEligible();
      expect(res, isNull);
      expect(mode2Calls, 0);
      expect(h.vaultService.pendingMode2ResponseOperation, isNull);
      expect(h.vitalsService.lastMode2ErrorCode, 'mode2_pending_cycle_changed');
    });

    test('conflict_blocked pending op is NEVER auto-retried', () async {
      int mode2Calls = 0;
      final h = await buildMode2Harness(
        handler: (req) async {
          if (req.url.path.endsWith('/api/v1/vitals/mode2/workout-response')) {
            mode2Calls++;
          }
          return http.Response('{}', 200);
        },
        retryDelays: const [Duration(minutes: 10)],
      );
      addTearDown(() {
        h.vitalsService.dispose();
        h.vaultService.dispose();
        h.authManager.dispose();
      });

      final recentTime = h.timeService.now.toUtc().subtract(const Duration(minutes: 1));
      await h.vaultService.savePendingMode2ResponseOperation(
        PendingMode2ResponseOperation(
          patientId: 'pat_mode2',
          cycleId: 'cyc_1',
          idempotencyKey: 'wc_conflict_ep',
          isWorkout: false,
          triggerPulse: 150,
          baselinePulse: 68,
          measuredAtUtc: recentTime.toIso8601String(),
          source: 'watch_sensor',
          isSimulated: false,
          status: 'conflict_blocked',
          errorCode: 'mode2_idempotency_conflict',
          createdAtUtc: recentTime.toIso8601String(),
          updatedAtUtc: recentTime.toIso8601String(),
        ),
        expectedPatientId: 'pat_mode2',
        expectedSessionEpoch: h.vaultService.sessionEpoch,
      );

      final res = await h.vitalsService.retryPendingMode2ResponseIfEligible();
      expect(res, isNull);
      expect(mode2Calls, 0);
      expect(h.vitalsService.hasPendingMode2Response, isTrue);
    });
  });
}
