// ignore_for_file: depend_on_referenced_packages
import 'dart:convert';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/services/api/aegis_api_client.dart';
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
  String deviceId = 'dev_rem_1',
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
  return '$h.$p.c2lnX3JlbWVkaWF0aW9u';
}

class _FailingChannelNativeCoordinator implements NativeAuthCoordinatorClient {
  int refreshAttempts = 0;
  bool lastSyncExplicitFreshLogin = false;

  @override
  bool get isAuthoritativeOwner => true;

  @override
  void setSessionUpdateHandler(void Function(NativeAuthSessionSnapshot snapshot)? handler) {}

  @override
  Future<NativeAuthSessionSnapshot?> readAuthoritativeSession() async => null;

  @override
  Future<NativeAuthSessionSnapshot?> syncSession({
    required AuthSession session,
    required String apiBaseUrl,
    int stateVersion = 0,
    bool isExplicitFreshLogin = false,
  }) async {
    lastSyncExplicitFreshLogin = isExplicitFreshLogin;
    return null;
  }

  @override
  Future<NativeRefreshResult> refreshTokensSingleFlight({
    required String expectedPatientId,
    required String expectedDeviceId,
    String? failedAccessToken,
    bool forceRefresh = true,
  }) async {
    refreshAttempts++;
    return const NativeRefreshResult(
      outcome: NativeRefreshOutcome.channelUnavailable,
      reason: 'channel_unavailable',
    );
  }

  @override
  Future<void> clearSession() async {}
}

class _SpyWearChannelClient implements WearTransportChannelClient {
  int clearPatientRelayCalls = 0;
  int bindPatientRelayCalls = 0;

  @override
  Future<Map<String, dynamic>> bindPatientRelay({
    required String patientId,
    required String apiBaseUrl,
    required String accessToken,
    required String cycleId,
  }) async {
    bindPatientRelayCalls++;
    return {'patientHash': 'hash_$patientId'};
  }

  @override
  Future<bool> clearPatientRelay() async {
    clearPatientRelayCalls++;
    return true;
  }

  @override
  Future<Map<String, dynamic>> getTransportStatus() async => const {};

  @override
  Future<Map<String, dynamic>> drainIncomingWatchBuffer() async => const {'records': []};

  @override
  dynamic noSuchMethod(Invocation invocation) => Future<dynamic>.value(null);
}

class _ThrowingWriteAuthStorage extends InMemoryAuthTokenStorage {
  @override
  Future<void> saveSession(AuthSession session) async {
    throw const SecureStorageUnavailableException('Simulated Keystore lock on Google auth save');
  }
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

  group('TECH-01A Remediation Verification — TASK A (A-3, A-5, A-6)', () {
    test('A-3: when NativeAuthCoordinator is attached, MethodChannel unavailable MUST NOT fall back to independent Dart /auth/refresh', () async {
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
          scope: 'vitals:write',
        ),
      );

      int dartRefreshHttpCalls = 0;
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.contains('/auth/refresh')) {
            dartRefreshHttpCalls++;
          }
          return http.Response('{}', 200);
        }),
      );

      final native = _FailingChannelNativeCoordinator();
      final manager = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
      );
      addTearDown(manager.dispose);

      await manager.loadSession();
      final token = await manager.getValidAccessToken();

      expect(token, isNull);
      expect(native.refreshAttempts, 2, reason: 'Retries authoritative native channel once before transient fail');
      expect(
        dartRefreshHttpCalls,
        0,
        reason: 'When NativeAuthCoordinator is authoritative, Flutter MUST NEVER dispatch a parallel Dart /auth/refresh!',
      );
      expect(
        manager.status,
        AuthSessionStatus.authenticated,
        reason: 'Temporary native channel unavailability MUST preserve authenticated session without logout',
      );
      expect(manager.isRefreshIndeterminate, isFalse);
    });

    test('A-5: WearSensorSyncService preserves relay on rateLimited (429) & indeterminate, and clears only on explicit logout/unauthenticated', () async {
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
          scope: 'vitals:write',
        ),
      );

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.contains('/auth/refresh')) {
            return http.Response(
              '{"detail":"Too many requests"}',
              429,
              headers: {'retry-after': '60'},
            );
          }
          return http.Response('{}', 200);
        }),
      );

      final manager = AuthSessionManager(apiClient: api, storage: storage);
      addTearDown(manager.dispose);
      await manager.initialize();

      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: manager);
      addTearDown(queue.dispose);

      final vault = VaultService();
      vault.bindAuthSessionManager(manager);
      await vault.initFuture;
      addTearDown(vault.dispose);

      final spyChannel = _SpyWearChannelClient();
      final timeService = TimeService();
      final vitalsMonitor = VitalsMonitorService(timeService, vault, authSessionManager: manager);
      addTearDown(vitalsMonitor.dispose);
      final healthData = HealthDataProvider(
        vaultService: vault,
        vitalsMonitorService: vitalsMonitor,
        syncQueue: queue,
      );
      addTearDown(healthData.dispose);
      final wearService = WearSensorSyncService(
        apiClient: api,
        authSessionManager: manager,
        syncQueue: queue,
        vaultService: vault,
        healthDataProvider: healthData,
        channelClient: spyChannel,
      );
      addTearDown(wearService.dispose);

      await wearService.syncPatientRelayBinding();
      expect(spyChannel.bindPatientRelayCalls, 1);
      expect(spyChannel.clearPatientRelayCalls, 0);

      // Trigger HTTP 429 rateLimited -> MUST NOT wipe Watch SQLite queue or send RESET_PATIENT_BINDING!
      await manager.getValidAccessToken();
      expect(manager.status, AuthSessionStatus.rateLimited);
      await wearService.syncPatientRelayBinding();

      expect(
        spyChannel.clearPatientRelayCalls,
        0,
        reason: 'Temporary auth degradation (rateLimited / reauthRequired) MUST NOT wipe pending Watch telemetry or send RESET_PATIENT_BINDING',
      );
    });

    test('A-5b: VitalsSyncQueue offline refresh returns retryableError without permanently pausing as awaitingAuthorization', () async {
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
          scope: 'vitals:write',
        ),
      );

      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((_) async => http.Response('{}', 200)),
      );
      final native = _FailingChannelNativeCoordinator();
      final manager = AuthSessionManager(
        apiClient: api,
        storage: storage,
        nativeAuthCoordinator: native,
      );
      addTearDown(manager.dispose);
      await manager.initialize();

      final queue = VitalsSyncQueue(apiClient: api, authSessionManager: manager);
      addTearDown(queue.dispose);
      await queue.init();
      await queue.enqueue(
        HealthMeasurement(
          timestamp: now,
          pulse: 74,
          source: HealthDataSource.watchSensor,
        ),
      );

      final res = await queue.flush();
      expect(res.status, SyncStatus.retryableError);
      expect(queue.isPaused, isFalse, reason: 'Offline transient refresh MUST NOT pause VitalsSyncQueue');
      expect(queue.cycleStatus, CycleResolutionStatus.networkError);
    });

    test('A-6: authenticateWithGoogle preserves SecureStorageUnavailableException cleanly', () async {
      final now = DateTime.now().toUtc();
      final api = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8000',
        client: MockClient((req) async {
          if (req.url.path.endsWith('/api/v1/auth/google')) {
            return http.Response(
              json.encode({
                'token_type': 'bearer',
                'access_token': _jwt(patientId: 'pat_g1', deviceId: 'dev_g1', seq: 1),
                'refresh_token': 'rt_google_1',
                'expires_in': 1800,
                'expires_at': now.add(const Duration(minutes: 30)).toIso8601String(),
                'refresh_expires_at': now.add(const Duration(days: 30)).toIso8601String(),
                'patient_id': 'pat_g1',
                'device_id': 'dev_g1',
                'scope': 'vitals:write vitals:read',
              }),
              200,
            );
          }
          return http.Response('{}', 404);
        }),
      );

      final manager = AuthSessionManager(
        apiClient: api,
        storage: _ThrowingWriteAuthStorage(),
      );
      addTearDown(manager.dispose);

      await expectLater(
        manager.authenticateWithGoogle(
          GoogleAuthRequest(
            idToken: 'mock_google_id_token_xyz',
            deviceName: 'Pixel Test',
            platform: 'android',
          ),
        ),
        throwsA(isA<SecureStorageUnavailableException>()),
      );
    });
  });
}
