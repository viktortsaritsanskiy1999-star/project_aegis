// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/vitals_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/auth/native_auth_coordinator_client.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/services/watch/wear_sensor_sync_service.dart';

String _jwt({
  required String patientId,
  String deviceId = 'dev_micro_1',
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
  return '$h.$p.c2lnX21pY3JvX3JlbQ';
}

class _FailingClearAuthStorage extends InMemoryAuthTokenStorage {
  bool failClearSession = false;

  @override
  Future<void> clearSession() async {
    if (failClearSession) {
      throw const SecureStorageUnavailableException('Simulated storage clear failure');
    }
    await super.clearSession();
  }
}

class _FakeNativeAuthCoordinator implements NativeAuthCoordinatorClient {
  NativeAuthSessionSnapshot? state;
  String? lastRevokedRefreshToken;
  int clearCalls = 0;
  int syncCalls = 0;
  int refreshCalls = 0;
  void Function(NativeAuthSessionSnapshot snapshot)? _handler;

  Future<NativeRefreshResult> Function({
    required String expectedPatientId,
    required String expectedDeviceId,
    String? failedAccessToken,
    required bool forceRefresh,
  })? onRefresh;

  @override
  bool get isAuthoritativeOwner => true;

  @override
  void setSessionUpdateHandler(void Function(NativeAuthSessionSnapshot snapshot)? handler) {
    _handler = handler;
  }

  void pushUpdate(NativeAuthSessionSnapshot snap) {
    state = snap;
    _handler?.call(snap);
  }

  @override
  Future<NativeAuthSessionSnapshot?> readAuthoritativeSession() async => state;

  @override
  Future<NativeAuthSessionSnapshot?> syncSession({
    required AuthSession session,
    required String apiBaseUrl,
    int stateVersion = 0,
    bool isExplicitFreshLogin = false,
  }) async {
    syncCalls++;
    if (state != null && !isExplicitFreshLogin && state!.patientId == '__keystore_unreadable__') {
      return state;
    }
    if (state != null &&
        !isExplicitFreshLogin &&
        lastRevokedRefreshToken != null &&
        lastRevokedRefreshToken == session.refreshToken) {
      return state;
    }
    final nextVersion = (state?.stateVersion ?? 0) + 1;
    state = NativeAuthSessionSnapshot(
      patientId: session.patientId,
      deviceId: session.deviceId,
      apiBaseUrl: apiBaseUrl,
      accessToken: session.accessToken,
      refreshToken: session.refreshToken,
      expiresAt: session.expiresAt,
      refreshExpiresAt: session.refreshExpiresAt,
      scope: session.scope,
      stateVersion: nextVersion,
      sessionGeneration: (state?.sessionGeneration ?? 0) + 1,
      reauthRequired: false,
      reauthReason: null,
    );
    if (isExplicitFreshLogin) {
      lastRevokedRefreshToken = null;
    }
    return state;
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
    return const NativeRefreshResult(
      outcome: NativeRefreshOutcome.transientUnavailable,
      reason: 'network_offline_before_dispatch',
    );
  }

  @override
  Future<void> clearSession() async {
    clearCalls++;
    state = null;
    lastRevokedRefreshToken = null;
  }
}

class _CoupledWearChannelClient implements WearTransportChannelClient {
  int clearPatientRelayCalls = 0;
  int bindPatientRelayCalls = 0;
  final List<String> sentCommands = [];
  _FakeNativeAuthCoordinator? coupledNative;

  @override
  void setIncomingEventHandler(Future<void> Function(String method, Map<String, dynamic> args)? handler) {}

  @override
  Future<Map<String, dynamic>> getTransportStatus() async => const {'phoneReachable': true};

  @override
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  }) async {
    bindPatientRelayCalls++;
    return {'bound': true, 'patientHash': 'hash_$patientId'};
  }

  @override
  Future<bool> clearPatientRelay() async {
    clearPatientRelayCalls++;
    if (coupledNative != null) {
      await coupledNative!.clearSession();
    }
    return true;
  }

  @override
  Future<Map<String, dynamic>> sendCommand({
    required String commandType,
    int cadenceSeconds = 300,
    int ttlSeconds = 300,
  }) async {
    sentCommands.add(commandType);
    return {'dispatched': true, 'commandType': commandType};
  }

  @override
  Future<Map<String, dynamic>> drainReceivedBuffer({required String patientId}) async =>
      const {'records': <dynamic>[]};

  @override
  Future<bool> acknowledgeReceivedBuffer({required String patientId, required int snapshotSeq}) async => true;
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    AuthSessionManager.resetActiveInstancesForTesting();
  });

  tearDown(() {
    AuthSessionManager.resetActiveInstancesForTesting();
  });

  group('TECH-01A Final Micro-Remediation — R-A5 Automatic Queue Recovery', () {
    test('R-A5.1: Offline cold-start -> resolveActiveCycle -> periodic sync -> network restored -> automatic flush', () async {
      DateTime fakeNow = DateTime.utc(2026, 12, 8, 12, 0, 0);
      bool networkOnline = false;
      int batchPosts = 0;

      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_ra5_1',
          deviceId: 'dev_ra5_1',
          accessToken: _jwt(patientId: 'pat_ra5_1', deviceId: 'dev_ra5_1', seq: 1),
          refreshToken: 'rt_ra5_1_v1',
          expiresIn: 60,
          expiresAt: fakeNow.subtract(const Duration(minutes: 5)),
          refreshExpiresAt: fakeNow.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
        ),
      );

      final native = _FakeNativeAuthCoordinator();
      native.onRefresh = ({required expectedPatientId, required expectedDeviceId, failedAccessToken, required forceRefresh}) async {
        if (!networkOnline) {
          return const NativeRefreshResult(
            outcome: NativeRefreshOutcome.transientUnavailable,
            reason: 'network_offline_before_dispatch',
          );
        }
        final rotated = NativeAuthSessionSnapshot(
          patientId: expectedPatientId,
          deviceId: expectedDeviceId,
          apiBaseUrl: 'http://127.0.0.1:8000',
          accessToken: _jwt(patientId: expectedPatientId, deviceId: expectedDeviceId, seq: 2),
          refreshToken: 'rt_ra5_1_v2',
          expiresAt: fakeNow.add(const Duration(minutes: 30)),
          refreshExpiresAt: fakeNow.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
          stateVersion: 2,
          sessionGeneration: 1,
          reauthRequired: false,
        );
        native.state = rotated;
        return NativeRefreshResult(outcome: NativeRefreshOutcome.ready, session: rotated, wasRefreshed: true);
      };

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.endsWith('/api/v1/cycle/current')) {
            return http.Response(
              jsonEncode({
                'cycle_id': 'cyc_ra5_1',
                'patient_id': 'pat_ra5_1',
                'status': 'active',
                'started_at': fakeNow.toIso8601String(),
              }),
              200,
            );
          }
          if (req.url.path.endsWith('/api/v1/vitals/batch')) {
            batchPosts++;
            return http.Response(
              jsonEncode({'accepted': 1, 'failed': 0, 'quarantined': 0, 'recorded': 1, 'deduplicated': 0}),
              200,
            );
          }
          return http.Response('{}', 404);
        }),
      );

      final auth = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => fakeNow,
      );
      addTearDown(auth.dispose);
      await auth.loadSession();
      expect(auth.status, AuthSessionStatus.authenticated);

      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: auth);
      addTearDown(queue.dispose);
      await queue.init();
      await queue.enqueue(
        HealthMeasurement(
          timestamp: fakeNow,
          pulse: 72,
          source: HealthDataSource.watchSensor,
        ),
      );
      expect(queue.pendingCount, 1);

      // Cold-start calls resolveActiveCycle() while offline with expired access token
      final resolvedOffline = await queue.resolveActiveCycle();
      expect(resolvedOffline, isFalse);
      expect(queue.isPaused, isFalse, reason: 'Offline resolveActiveCycle MUST NOT permanently pause queue');
      expect(queue.cycleStatus, CycleResolutionStatus.networkError);

      // Start real periodic sync while offline, then restore network WITHOUT manual intervention
      queue.startPeriodicSync(interval: const Duration(milliseconds: 30));
      await Future<void>.delayed(const Duration(milliseconds: 70));
      expect(batchPosts, 0);
      expect(queue.isPaused, isFalse);

      networkOnline = true;
      for (int i = 0; i < 40 && queue.pendingCount > 0; i++) {
        await Future<void>.delayed(const Duration(milliseconds: 30));
      }

      expect(queue.pendingCount, 0, reason: 'Periodic sync MUST automatically flush once network returns');
      expect(batchPosts, 1);
      expect(queue.activeCycleId, 'cyc_ra5_1');
    });

    test('R-A5.2: HTTP 429 -> respects Retry-After -> cooldown expires -> periodic sync auto-refreshes & flushes', () async {
      DateTime fakeNow = DateTime.utc(2026, 12, 8, 12, 0, 0);
      bool allowRefresh = false;
      int batchPosts = 0;

      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_ra5_2',
          deviceId: 'dev_ra5_2',
          accessToken: _jwt(patientId: 'pat_ra5_2', deviceId: 'dev_ra5_2', seq: 1),
          refreshToken: 'rt_429_v1',
          expiresIn: 60,
          expiresAt: fakeNow.subtract(const Duration(minutes: 5)),
          refreshExpiresAt: fakeNow.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
        ),
      );

      final native = _FakeNativeAuthCoordinator();
      native.onRefresh = ({required expectedPatientId, required expectedDeviceId, failedAccessToken, required forceRefresh}) async {
        if (!allowRefresh) {
          return const NativeRefreshResult(
            outcome: NativeRefreshOutcome.transientUnavailable,
            reason: 'rate_limited_429',
            httpCode: 429,
            retryAfterSeconds: 1,
          );
        }
        final rotated = NativeAuthSessionSnapshot(
          patientId: expectedPatientId,
          deviceId: expectedDeviceId,
          apiBaseUrl: 'http://127.0.0.1:8000',
          accessToken: _jwt(patientId: expectedPatientId, deviceId: expectedDeviceId, seq: 2),
          refreshToken: 'rt_429_v2',
          expiresAt: fakeNow.add(const Duration(minutes: 30)),
          refreshExpiresAt: fakeNow.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
          stateVersion: 2,
          sessionGeneration: 1,
          reauthRequired: false,
        );
        native.state = rotated;
        return NativeRefreshResult(outcome: NativeRefreshOutcome.ready, session: rotated, wasRefreshed: true);
      };

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.endsWith('/api/v1/cycle/current')) {
            return http.Response(
              jsonEncode({
                'cycle_id': 'cyc_429',
                'patient_id': 'pat_ra5_2',
                'status': 'active',
                'started_at': fakeNow.toIso8601String(),
              }),
              200,
            );
          }
          if (req.url.path.endsWith('/api/v1/vitals/batch')) {
            batchPosts++;
            return http.Response(
              jsonEncode({'accepted': 1, 'failed': 0, 'quarantined': 0, 'recorded': 1, 'deduplicated': 0}),
              200,
            );
          }
          return http.Response('{}', 404);
        }),
      );

      final auth = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => fakeNow,
      );
      addTearDown(auth.dispose);
      await auth.loadSession();

      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: auth);
      addTearDown(queue.dispose);
      await queue.init();
      await queue.enqueue(
        HealthMeasurement(
          timestamp: fakeNow,
          pulse: 80,
          source: HealthDataSource.watchSensor,
        ),
      );

      final first = await queue.flush();
      expect(auth.status, AuthSessionStatus.rateLimited);
      expect(first.status, SyncStatus.retryableError);
      expect(queue.isPaused, isFalse, reason: 'HTTP 429 MUST NOT permanently pause VitalsSyncQueue');

      // Start periodic sync — during 1s Retry-After cooldown, MUST NOT hammer refresh!
      final refreshesAfter429 = native.refreshCalls;
      queue.startPeriodicSync(interval: const Duration(milliseconds: 50));
      await Future<void>.delayed(const Duration(milliseconds: 180));
      expect(native.refreshCalls, refreshesAfter429, reason: 'Must respect Retry-After cooldown');
      expect(batchPosts, 0);

      // Advance fake clock past Retry-After AND allow wall-clock 1s cooldown to expire
      allowRefresh = true;
      fakeNow = fakeNow.add(const Duration(seconds: 2));
      for (int i = 0; i < 40 && queue.pendingCount > 0; i++) {
        await Future<void>.delayed(const Duration(milliseconds: 50));
      }

      expect(auth.status, AuthSessionStatus.authenticated);
      expect(queue.pendingCount, 0, reason: 'Queue MUST auto-resume & flush after 429 cooldown');
      expect(batchPosts, 1);
    });

    test('R-A5.3: Token unavailable on post-cycle re-check inside flush -> retryableError without permanent pause -> recovers', () async {
      DateTime fakeNow = DateTime.utc(2026, 12, 8, 12, 0, 0);
      int batchPosts = 0;
      bool online = true;

      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_ra5_3',
          deviceId: 'dev_ra5_3',
          accessToken: _jwt(patientId: 'pat_ra5_3', deviceId: 'dev_ra5_3', seq: 1),
          refreshToken: 'rt_ra5_3_v1',
          expiresIn: 90,
          // Valid right now (+90s > 60s skew), crosses skew window once cycle/current advances fakeNow by 45s
          expiresAt: fakeNow.add(const Duration(seconds: 90)),
          refreshExpiresAt: fakeNow.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
        ),
      );

      final native = _FakeNativeAuthCoordinator();
      native.onRefresh = ({required expectedPatientId, required expectedDeviceId, failedAccessToken, required forceRefresh}) async {
        if (!online) {
          return const NativeRefreshResult(
            outcome: NativeRefreshOutcome.transientUnavailable,
            reason: 'network_offline_before_dispatch',
          );
        }
        final rotated = NativeAuthSessionSnapshot(
          patientId: expectedPatientId,
          deviceId: expectedDeviceId,
          apiBaseUrl: 'http://127.0.0.1:8000',
          accessToken: _jwt(patientId: expectedPatientId, deviceId: expectedDeviceId, seq: 2),
          refreshToken: 'rt_ra5_3_v2',
          expiresAt: fakeNow.add(const Duration(minutes: 30)),
          refreshExpiresAt: fakeNow.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
          stateVersion: 2,
          sessionGeneration: 1,
          reauthRequired: false,
        );
        native.state = rotated;
        return NativeRefreshResult(outcome: NativeRefreshOutcome.ready, session: rotated, wasRefreshed: true);
      };

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.endsWith('/api/v1/cycle/current')) {
            fakeNow = fakeNow.add(const Duration(seconds: 45));
            online = false;
            return http.Response(
              jsonEncode({
                'cycle_id': 'cyc_ra5_3',
                'patient_id': 'pat_ra5_3',
                'status': 'active',
                'started_at': fakeNow.toIso8601String(),
              }),
              200,
            );
          }
          if (req.url.path.endsWith('/api/v1/vitals/batch')) {
            batchPosts++;
            return http.Response(
              jsonEncode({'accepted': 1, 'failed': 0, 'quarantined': 0, 'recorded': 1, 'deduplicated': 0}),
              200,
            );
          }
          return http.Response('{}', 404);
        }),
      );

      final auth = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => fakeNow,
      );
      addTearDown(auth.dispose);
      await auth.loadSession();

      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: auth);
      addTearDown(queue.dispose);
      await queue.init();
      await queue.enqueue(
        HealthMeasurement(
          timestamp: fakeNow,
          pulse: 76,
          source: HealthDataSource.watchSensor,
        ),
      );

      final res = await queue.flush();
      expect(res.status, SyncStatus.retryableError,
          reason: 'Post-cycle transient token loss MUST return retryableError without permanent pause');
      expect(queue.isPaused, isFalse);
      expect(batchPosts, 0);

      online = true;
      queue.startPeriodicSync(interval: const Duration(milliseconds: 30));
      for (int i = 0; i < 40 && queue.pendingCount > 0; i++) {
        await Future<void>.delayed(const Duration(milliseconds: 30));
      }
      expect(queue.pendingCount, 0);
      expect(batchPosts, 1);
    });

    test('R-A5.4: Confirmed revoked session MUST NOT auto-resume delivery', () async {
      DateTime fakeNow = DateTime.utc(2026, 12, 8, 12, 0, 0);
      int batchPosts = 0;

      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_rev_stop',
          deviceId: 'dev_rev_stop',
          accessToken: _jwt(patientId: 'pat_rev_stop', deviceId: 'dev_rev_stop', seq: 1),
          refreshToken: 'rt_rev_stop',
          expiresIn: 60,
          expiresAt: fakeNow.subtract(const Duration(minutes: 5)),
          refreshExpiresAt: fakeNow.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
        ),
      );

      final native = _FakeNativeAuthCoordinator();
      native.onRefresh = ({required expectedPatientId, required expectedDeviceId, failedAccessToken, required forceRefresh}) async {
        native.lastRevokedRefreshToken = 'rt_rev_stop';
        native.state = NativeAuthSessionSnapshot(
          patientId: expectedPatientId,
          deviceId: expectedDeviceId,
          apiBaseUrl: 'http://127.0.0.1:8000',
          accessToken: '',
          refreshToken: '',
          expiresAt: DateTime.fromMillisecondsSinceEpoch(0, isUtc: true),
          refreshExpiresAt: DateTime.fromMillisecondsSinceEpoch(0, isUtc: true),
          scope: '',
          stateVersion: 2,
          sessionGeneration: 1,
          reauthRequired: true,
          reauthReason: 'session_revoked',
        );
        return const NativeRefreshResult(
          outcome: NativeRefreshOutcome.sessionRevoked,
          reason: 'session_revoked',
          httpCode: 401,
        );
      };

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async {
          batchPosts++;
          return http.Response('{}', 200);
        }),
      );
      final auth = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => fakeNow,
      );
      addTearDown(auth.dispose);
      await auth.loadSession();

      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: auth);
      addTearDown(queue.dispose);
      await queue.init();
      await queue.enqueue(
        HealthMeasurement(
          timestamp: fakeNow,
          pulse: 84,
          source: HealthDataSource.watchSensor,
        ),
      );

      final res = await queue.flush();
      expect(res.status, SyncStatus.paused);
      expect(queue.isPaused, isTrue);

      queue.startPeriodicSync(interval: const Duration(milliseconds: 30));
      await Future<void>.delayed(const Duration(milliseconds: 100));
      expect(batchPosts, 0);
      expect(queue.pendingCount, 1);
    });
  });

  group('TECH-01A Final Micro-Remediation — R-A6a & R-A6b Session Integrity', () {
    test('R-A6a: Native revocation -> Flutter adoption -> WearSensorSync stops monitoring WITHOUT clearPatientRelay wipe -> restart stays revoked -> explicit fresh login succeeds', () async {
      final now = DateTime.utc(2026, 12, 8, 12, 0, 0);
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_a6a',
          deviceId: 'dev_a6a',
          accessToken: _jwt(patientId: 'pat_a6a', deviceId: 'dev_a6a', seq: 1),
          refreshToken: 'rt_old_revoked',
          expiresIn: 600,
          expiresAt: now.add(const Duration(minutes: 10)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
        ),
      );

      final native = _FakeNativeAuthCoordinator()
        ..lastRevokedRefreshToken = 'rt_old_revoked'
        ..state = NativeAuthSessionSnapshot(
          patientId: 'pat_a6a',
          deviceId: 'dev_a6a',
          apiBaseUrl: 'http://127.0.0.1:8000',
          accessToken: '',
          refreshToken: '',
          expiresAt: DateTime.fromMillisecondsSinceEpoch(0, isUtc: true),
          refreshExpiresAt: DateTime.fromMillisecondsSinceEpoch(0, isUtc: true),
          scope: '',
          stateVersion: 5,
          sessionGeneration: 1,
          reauthRequired: true,
          reauthReason: 'session_revoked',
        );

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.endsWith('/api/v1/auth/pair')) {
            return http.Response(
              jsonEncode({
                'token_type': 'bearer',
                'patient_id': 'pat_a6a',
                'device_id': 'dev_a6a',
                'access_token': _jwt(patientId: 'pat_a6a', deviceId: 'dev_a6a', seq: 9),
                'refresh_token': 'rt_fresh_login',
                'expires_in': 1800,
                'expires_at': now.add(const Duration(minutes: 30)).toIso8601String(),
                'refresh_expires_at': now.add(const Duration(days: 30)).toIso8601String(),
                'scope': 'vitals:write cycle:read',
              }),
              200,
            );
          }
          return http.Response('{}', 404);
        }),
      );

      final auth1 = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => now,
      );
      final queue1 = VitalsSyncQueue(apiClient: api, authSessionManager: auth1);
      await queue1.init();
      final vault1 = VaultService();
      vault1.bindAuthSessionManager(auth1);
      await vault1.initFuture;
      final monitor1 = VitalsMonitorService(TimeService(), vault1, authSessionManager: auth1);
      final health1 = HealthDataProvider(
        vaultService: vault1,
        vitalsMonitorService: monitor1,
        syncQueue: queue1,
      );
      final wearChannel = _CoupledWearChannelClient()..coupledNative = native;
      final wear1 = WearSensorSyncService(
        apiClient: api,
        authSessionManager: auth1,
        syncQueue: queue1,
        vaultService: vault1,
        healthDataProvider: health1,
        channelClient: wearChannel,
      );

      // Step 1: App launches after background worker confirmed revocation
      await auth1.loadSession();
      await wear1.syncPatientRelayBinding(force: true);

      expect(auth1.status, AuthSessionStatus.expired);
      expect(auth1.isAuthenticated, isFalse);
      expect(await storage.loadSession(), isNull, reason: 'Revoked Flutter credentials MUST be invalidated/cleared');
      expect(wearChannel.clearPatientRelayCalls, 0,
          reason: 'Confirmed revocation MUST NOT wipe Watch queue / native revocation guard via clearPatientRelay');
      expect(wearChannel.sentCommands, contains('STOP_HR_MONITORING'));
      expect(native.lastRevokedRefreshToken, 'rt_old_revoked');

      wear1.dispose();
      health1.dispose();
      monitor1.dispose();
      vault1.dispose();
      queue1.dispose();
      auth1.dispose();
      AuthSessionManager.resetActiveInstancesForTesting();

      // Step 2: Process restart -> MUST NOT re-arm as authenticated!
      final auth2 = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => now,
      );
      addTearDown(auth2.dispose);
      await auth2.loadSession();
      expect(auth2.isAuthenticated, isFalse, reason: 'Revoked session MUST NEVER re-arm after restart');
      expect(auth2.status, isNot(AuthSessionStatus.authenticated));

      // Step 3: Explicit fresh login on same device succeeds cleanly
      final fresh = await auth2.pairDevice(
        DevicePairRequest(
          pairingCode: '123456',
          deviceName: 'Galaxy S24+',
          platform: 'android',
        ),
      );
      expect(auth2.status, AuthSessionStatus.authenticated);
      expect(fresh.refreshToken, 'rt_fresh_login');
      expect(native.state?.reauthRequired, isFalse);
    });

    test('R-A6a (crash resilience): Failed Flutter storage clear during revocation preserves native revocation guard', () async {
      final now = DateTime.utc(2026, 12, 8, 12, 0, 0);
      final storage = _FailingClearAuthStorage()..failClearSession = true;
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_crash_rev',
          deviceId: 'dev_crash_rev',
          accessToken: _jwt(patientId: 'pat_crash_rev', deviceId: 'dev_crash_rev', seq: 1),
          refreshToken: 'rt_old_crash',
          expiresIn: 60,
          expiresAt: now.subtract(const Duration(minutes: 5)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write',
        ),
      );

      final native = _FakeNativeAuthCoordinator()
        ..lastRevokedRefreshToken = 'rt_old_crash'
        ..state = NativeAuthSessionSnapshot(
          patientId: 'pat_crash_rev',
          deviceId: 'dev_crash_rev',
          apiBaseUrl: 'http://127.0.0.1:8000',
          accessToken: '',
          refreshToken: '',
          expiresAt: DateTime.fromMillisecondsSinceEpoch(0, isUtc: true),
          refreshExpiresAt: DateTime.fromMillisecondsSinceEpoch(0, isUtc: true),
          scope: '',
          stateVersion: 3,
          sessionGeneration: 1,
          reauthRequired: true,
          reauthReason: 'session_revoked',
        );

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 401)),
      );
      final auth = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => now,
      );
      addTearDown(auth.dispose);

      await auth.loadSession();

      // Even though Flutter storage clear threw, native revocation guard MUST NOT be wiped!
      expect(native.clearCalls, 0, reason: 'Native revocation guard must NOT be wiped when Flutter clear fails');
      expect(native.lastRevokedRefreshToken, 'rt_old_crash');
      expect(auth.isAuthenticated, isFalse);
    });

    test('R-A6b: Keystore unreadable sentinel stays fail-closed on cold-start, sends 0 refresh tokens, preserves relay, and allows explicit fresh login', () async {
      final now = DateTime.utc(2026, 12, 8, 12, 0, 0);
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_ks',
          deviceId: 'dev_ks',
          accessToken: _jwt(patientId: 'pat_ks', deviceId: 'dev_ks', seq: 1),
          refreshToken: 'rt_ks_old',
          expiresIn: 60,
          expiresAt: now.subtract(const Duration(minutes: 5)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write',
        ),
      );

      final native = _FakeNativeAuthCoordinator()
        ..state = NativeAuthSessionSnapshot(
          patientId: '__keystore_unreadable__',
          deviceId: '__keystore_unreadable__',
          apiBaseUrl: '',
          accessToken: '',
          refreshToken: '',
          expiresAt: DateTime.fromMillisecondsSinceEpoch(0, isUtc: true),
          refreshExpiresAt: DateTime.fromMillisecondsSinceEpoch(0, isUtc: true),
          scope: '',
          stateVersion: 0,
          sessionGeneration: 0,
          reauthRequired: true,
          reauthReason: 'refresh_indeterminate_keystore_unreadable',
        );

      int dartRefreshHttpCalls = 0;
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.endsWith('/api/v1/auth/refresh')) {
            dartRefreshHttpCalls++;
          }
          if (req.url.path.endsWith('/api/v1/auth/pair')) {
            return http.Response(
              jsonEncode({
                'token_type': 'bearer',
                'patient_id': 'pat_ks',
                'device_id': 'dev_ks',
                'access_token': _jwt(patientId: 'pat_ks', deviceId: 'dev_ks', seq: 5),
                'refresh_token': 'rt_ks_fresh',
                'expires_in': 1800,
                'expires_at': now.add(const Duration(minutes: 30)).toIso8601String(),
                'refresh_expires_at': now.add(const Duration(days: 30)).toIso8601String(),
                'scope': 'vitals:write cycle:read',
              }),
              200,
            );
          }
          return http.Response('{}', 404);
        }),
      );

      final auth = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => now,
      );
      addTearDown(auth.dispose);
      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: auth);
      addTearDown(queue.dispose);
      await queue.init();
      final vault = VaultService();
      vault.bindAuthSessionManager(auth);
      await vault.initFuture;
      addTearDown(vault.dispose);
      final monitor = VitalsMonitorService(TimeService(), vault, authSessionManager: auth);
      addTearDown(monitor.dispose);
      final health = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: monitor,
        syncQueue: queue,
      );
      addTearDown(health.dispose);
      final wearChannel = _CoupledWearChannelClient()..coupledNative = native;
      final wear = WearSensorSyncService(
        apiClient: api,
        authSessionManager: auth,
        syncQueue: queue,
        vaultService: vault,
        healthDataProvider: health,
        channelClient: wearChannel,
      );
      addTearDown(wear.dispose);

      await auth.loadSession();
      await wear.syncPatientRelayBinding(force: true);

      expect(auth.status, AuthSessionStatus.expired);
      expect(auth.isRefreshIndeterminate, isTrue);
      expect(auth.confirmedAttributionPatientId, 'pat_ks',
          reason: 'Must preserve patient attribution for local Vault/data');
      expect(native.state?.patientId, '__keystore_unreadable__');
      expect(native.syncCalls, 0);
      expect(wearChannel.clearPatientRelayCalls, 0, reason: 'Must not destroy Watch telemetry on Keystore error');

      final token = await auth.getValidAccessToken();
      expect(token, isNull);
      expect(dartRefreshHttpCalls, 0);
      expect(native.refreshCalls, 0);

      // Explicit fresh login cleanly replaces sentinel
      await auth.pairDevice(
        DevicePairRequest(
          pairingCode: '654321',
          deviceName: 'Galaxy S24+',
          platform: 'android',
        ),
      );
      expect(auth.status, AuthSessionStatus.authenticated);
      expect(native.state?.patientId, 'pat_ks');
    });

    test('R-A6a #2: live-revocation wired through onPatientSessionReset -> resetForPatientSwitch preserves Watch telemetry & stops HR without clearPatientRelay', () async {
      final now = DateTime.utc(2026, 12, 8, 12, 0, 0);
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_live_rev',
          deviceId: 'dev_live_rev',
          accessToken: _jwt(patientId: 'pat_live_rev', deviceId: 'dev_live_rev', seq: 1),
          refreshToken: 'rt_live_rev_1',
          expiresIn: 1800,
          expiresAt: now.add(const Duration(minutes: 20)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
        ),
      );

      final native = _FakeNativeAuthCoordinator();
      native.state = NativeAuthSessionSnapshot(
        patientId: 'pat_live_rev',
        deviceId: 'dev_live_rev',
        apiBaseUrl: 'http://127.0.0.1:8000',
        accessToken: _jwt(patientId: 'pat_live_rev', deviceId: 'dev_live_rev', seq: 1),
        refreshToken: 'rt_live_rev_1',
        expiresAt: now.add(const Duration(minutes: 20)),
        refreshExpiresAt: now.add(const Duration(days: 30)),
        scope: 'vitals:write cycle:read',
        stateVersion: 1,
        sessionGeneration: 1,
        reauthRequired: false,
      );
      native.onRefresh = ({required expectedPatientId, required expectedDeviceId, failedAccessToken, required forceRefresh}) async {
        native.state = NativeAuthSessionSnapshot(
          patientId: expectedPatientId,
          deviceId: expectedDeviceId,
          apiBaseUrl: 'http://127.0.0.1:8000',
          accessToken: '',
          refreshToken: '',
          expiresAt: now,
          refreshExpiresAt: now,
          scope: 'vitals:write cycle:read',
          stateVersion: 2,
          sessionGeneration: 1,
          reauthRequired: true,
          reauthReason: 'session_revoked',
        );
        return const NativeRefreshResult(
          outcome: NativeRefreshOutcome.sessionRevoked,
          reason: 'session_revoked',
          httpCode: 401,
        );
      };

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.endsWith('/api/v1/auth/pair')) {
            return http.Response(
              jsonEncode({
                'token_type': 'bearer',
                'patient_id': 'pat_live_rev',
                'device_id': 'dev_live_rev_2',
                'access_token': _jwt(patientId: 'pat_live_rev', deviceId: 'dev_live_rev_2', seq: 2),
                'refresh_token': 'rt_live_rev_2',
                'expires_in': 1800,
                'expires_at': now.add(const Duration(minutes: 30)).toIso8601String(),
                'refresh_expires_at': now.add(const Duration(days: 30)).toIso8601String(),
                'scope': 'vitals:write cycle:read',
              }),
              200,
            );
          }
          if (req.url.path.endsWith('/api/v1/auth/revoke')) {
            return http.Response(
              jsonEncode({
                'status': 'revoked',
                'device_id': 'dev_live_rev_2',
                'revoked': true,
              }),
              200,
            );
          }
          return http.Response('{}', 401);
        }),
      );
      final auth = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => now,
      );
      addTearDown(auth.dispose);

      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: auth);
      addTearDown(queue.dispose);
      await queue.init();
      final vault = VaultService();
      vault.bindAuthSessionManager(auth);
      await vault.initFuture;
      addTearDown(vault.dispose);
      final monitor = VitalsMonitorService(TimeService(), vault, authSessionManager: auth);
      addTearDown(monitor.dispose);
      final health = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: monitor,
        syncQueue: queue,
      );
      addTearDown(health.dispose);
      final wearChannel = _CoupledWearChannelClient()..coupledNative = native;
      final wear = WearSensorSyncService(
        apiClient: api,
        authSessionManager: auth,
        syncQueue: queue,
        vaultService: vault,
        healthDataProvider: health,
        channelClient: wearChannel,
      );
      addTearDown(wear.dispose);

      // Exact main.dart:201-205 wiring!
      int sessionResetCallbackCount = 0;
      health.onPatientSessionReset = () {
        sessionResetCallbackCount++;
        unawaited(wear.resetForPatientSwitch());
      };

      await auth.loadSession();
      expect(auth.isAuthenticated, isTrue);
      await wear.syncPatientRelayBinding(force: true);
      expect(wearChannel.clearPatientRelayCalls, 0);

      // Trigger live server-side revocation during active Flutter session
      await expectLater(auth.refreshSession(), throwsA(isA<AegisAuthException>()));
      await Future<void>.delayed(const Duration(milliseconds: 20));

      expect(auth.status, AuthSessionStatus.expired);
      expect(auth.isSessionRevoked, isTrue);
      expect(sessionResetCallbackCount, greaterThanOrEqualTo(1),
          reason: 'main.dart onPatientSessionReset callback MUST fire on live revocation');
      expect(wearChannel.clearPatientRelayCalls, 0,
          reason: 'R-A6a #2: resetForPatientSwitch MUST NOT call clearPatientRelay() on confirmed revocation');
      expect(wearChannel.sentCommands, contains('STOP_HR_MONITORING'),
          reason: 'R-A6a #2: Watch HR monitoring MUST be stopped on live revocation');
      expect(native.state?.reauthReason, 'session_revoked',
          reason: 'Native revocation proof MUST stay intact');

      // Outbound flush under revoked session must remain blocked
      expect(await auth.getValidAccessToken(), isNull);

      // Re-pair and then perform explicit user logout -> MUST still wipe Watch/Phone relay cleanly
      await auth.pairDevice(
        DevicePairRequest(
          pairingCode: '123456',
          deviceName: 'Galaxy S24+',
          platform: 'android',
        ),
      );
      await auth.revokeSession();
      await Future<void>.delayed(const Duration(milliseconds: 20));
      expect(wearChannel.clearPatientRelayCalls, greaterThanOrEqualTo(1),
          reason: 'Explicit user logout MUST still wipe Watch/Phone relay');
    });

    test('Repeated HTTP 401 after successful JWT refresh (alreadyRetried=true) preserves telemetry & native auth guard without misclassifying as confirmed revocation', () async {
      final now = DateTime.utc(2026, 12, 8, 19, 30, 0);
      final storage = InMemoryAuthTokenStorage();
      await storage.saveSession(
        AuthSession(
          patientId: 'pat_rep_401',
          deviceId: 'dev_rep_401',
          accessToken: _jwt(patientId: 'pat_rep_401', deviceId: 'dev_rep_401', seq: 1),
          refreshToken: 'rt_rep_401_v1',
          expiresIn: 1800,
          expiresAt: now.add(const Duration(minutes: 25)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
        ),
      );

      final native = _FakeNativeAuthCoordinator();
      native.state = NativeAuthSessionSnapshot(
        patientId: 'pat_rep_401',
        deviceId: 'dev_rep_401',
        apiBaseUrl: 'http://127.0.0.1:8000',
        accessToken: _jwt(patientId: 'pat_rep_401', deviceId: 'dev_rep_401', seq: 1),
        refreshToken: 'rt_rep_401_v1',
        expiresAt: now.add(const Duration(minutes: 25)),
        refreshExpiresAt: now.add(const Duration(days: 30)),
        scope: 'vitals:write cycle:read',
        stateVersion: 1,
        sessionGeneration: 1,
        reauthRequired: false,
      );
      native.onRefresh = ({required expectedPatientId, required expectedDeviceId, failedAccessToken, required forceRefresh}) async {
        final rotated = NativeAuthSessionSnapshot(
          patientId: expectedPatientId,
          deviceId: expectedDeviceId,
          apiBaseUrl: 'http://127.0.0.1:8000',
          accessToken: _jwt(patientId: expectedPatientId, deviceId: expectedDeviceId, seq: 2),
          refreshToken: 'rt_rep_401_v2',
          expiresAt: now.add(const Duration(minutes: 30)),
          refreshExpiresAt: now.add(const Duration(days: 30)),
          scope: 'vitals:write cycle:read',
          stateVersion: 2,
          sessionGeneration: 1,
          reauthRequired: false,
        );
        native.state = rotated;
        return NativeRefreshResult(outcome: NativeRefreshOutcome.ready, session: rotated, wasRefreshed: true);
      };

      int cycleGetCalls = 0;
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.endsWith('/api/v1/cycle/current')) {
            cycleGetCalls++;
            return http.Response('{"detail":"Simulated persistent 401 after refresh"}', 401);
          }
          if (req.url.path.endsWith('/api/v1/auth/pair')) {
            return http.Response(
              jsonEncode({
                'token_type': 'bearer',
                'patient_id': 'pat_rep_401',
                'device_id': 'dev_rep_401_repaired',
                'access_token': _jwt(patientId: 'pat_rep_401', deviceId: 'dev_rep_401_repaired', seq: 3),
                'refresh_token': 'rt_rep_401_v3',
                'expires_in': 1800,
                'expires_at': now.add(const Duration(minutes: 30)).toIso8601String(),
                'refresh_expires_at': now.add(const Duration(days: 30)).toIso8601String(),
                'scope': 'vitals:write cycle:read',
              }),
              200,
            );
          }
          if (req.url.path.endsWith('/api/v1/auth/revoke')) {
            return http.Response(
              jsonEncode({'status': 'revoked', 'device_id': 'dev_rep_401_repaired', 'revoked': true}),
              200,
            );
          }
          return http.Response('{}', 200);
        }),
      );

      final auth = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => now,
      );

      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: auth);
      final vault = VaultService();
      vault.bindAuthSessionManager(auth);
      await vault.initFuture;
      final monitor = VitalsMonitorService(TimeService(), vault, authSessionManager: auth);
      final health = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: monitor,
        syncQueue: queue,
      );
      final wearChannel = _CoupledWearChannelClient()..coupledNative = native;
      final wear = WearSensorSyncService(
        apiClient: api,
        authSessionManager: auth,
        syncQueue: queue,
        vaultService: vault,
        healthDataProvider: health,
        channelClient: wearChannel,
      );

      int sessionResetCallbackCount = 0;
      health.onPatientSessionReset = () {
        sessionResetCallbackCount++;
        unawaited(wear.resetForPatientSwitch());
      };

      await queue.init();
      await auth.loadSession();
      await wear.syncPatientRelayBinding(force: true);
      expect(auth.isAuthenticated, isTrue);

      // Reproduce exact physical sequence: GET /cycle/current (401) -> refresh (200) -> GET /cycle/current (401, alreadyRetried=true)
      final resolved = await queue.resolveActiveCycle();
      await Future<void>.delayed(const Duration(milliseconds: 20));

      expect(resolved, isFalse);
      expect(cycleGetCalls, 2, reason: 'Must attempt once, refresh once, retry once, and stop');
      expect(auth.status, AuthSessionStatus.expired);
      expect(auth.isAuthenticated, isFalse);
      expect(auth.currentSession, isNull, reason: 'Must preserve D10 fail-closed contract');
      expect(await storage.loadSession(), isNull, reason: 'Flutter token storage cleared fail-closed');
      expect(auth.isSessionRevoked, isFalse,
          reason: 'Must NOT automatically classify repeated protected-endpoint 401 as confirmed server revocation');
      expect(auth.lastKnownPatientId, 'pat_rep_401');
      expect(sessionResetCallbackCount, greaterThanOrEqualTo(1));
      expect(wearChannel.clearPatientRelayCalls, 0,
          reason: 'Must NOT wipe Watch/Phone queued telemetry or send RESET_PATIENT_BINDING');
      expect(wearChannel.sentCommands, contains('STOP_HR_MONITORING'),
          reason: 'Watch HR monitoring MUST stop cleanly without wiping telemetry');
      expect(native.clearCalls, 0,
          reason: 'Must NOT wipe NativeAuthCoordinator protection');
      expect(native.state?.refreshToken, 'rt_rep_401_v2');

      // Outbound authorized requests MUST remain blocked (zero further network calls)
      expect(await auth.getValidAccessToken(), isNull);
      await queue.resolveActiveCycle();
      expect(cycleGetCalls, 2, reason: 'No further unauthorized HTTP requests allowed after repeated 401');

      // Dispose pre-restart services cleanly before simulating app restart
      wear.dispose();
      health.dispose();
      monitor.dispose();
      vault.dispose();
      queue.dispose();
      auth.dispose();

      // Verify fail-closed persistence across BOTH app restart AND AppLifecycleState.resumed (`syncFromNativeIfNewer`)
      final authAfterRestart = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
        nowProvider: () => now.add(const Duration(seconds: 10)),
      );
      addTearDown(authAfterRestart.dispose);
      await authAfterRestart.loadSession();
      expect(authAfterRestart.status, AuthSessionStatus.expired);
      expect(authAfterRestart.isAuthenticated, isFalse);
      expect(authAfterRestart.isSessionRevoked, isFalse);
      expect(authAfterRestart.lastKnownPatientId, 'pat_rep_401');
      expect(await authAfterRestart.getValidAccessToken(), isNull);
      expect(native.clearCalls, 0);

      // Lifecycle resume MUST NOT resurrect the rejected native snapshot or clear RefreshInFlightRecord!
      await authAfterRestart.syncFromNativeIfNewer();
      expect(authAfterRestart.status, AuthSessionStatus.expired);
      expect(authAfterRestart.isAuthenticated, isFalse);
      expect(authAfterRestart.isSessionRevoked, isFalse);
      expect(await authAfterRestart.getValidAccessToken(), isNull);
      expect((await storage.loadRefreshInFlightRecord())?.dispatchedRefreshToken, 'rt_rep_401_v2');
      expect(native.clearCalls, 0);

      // Explicit re-pair + explicit user logout MUST still work and clear native auth cleanly
      await authAfterRestart.pairDevice(
        DevicePairRequest(
          pairingCode: '654321',
          deviceName: 'Galaxy S24+',
          platform: 'android',
        ),
      );
      expect(authAfterRestart.status, AuthSessionStatus.authenticated);
      expect(await storage.loadRefreshInFlightRecord(), isNull);
      await authAfterRestart.revokeSession();
      expect(authAfterRestart.status, AuthSessionStatus.unauthenticated);
      expect(native.clearCalls, 1);
    });
  });
}
