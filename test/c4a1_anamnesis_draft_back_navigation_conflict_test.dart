import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/anamnesis_screen.dart';
import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/smart_watch_import_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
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
        'scope': AegisScopes.standardDeviceScopes.join(' '),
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

Future<AuthSessionManager> _createAuthenticatedManager({
  required InMemoryAuthTokenStorage authStorage,
  required String patientId,
  required String deviceId,
  required AegisApiClient apiClient,
}) async {
  final now = DateTime.now().toUtc();
  await authStorage.saveSession(
    AuthSession(
      accessToken: _jwt(patientId: patientId, deviceId: deviceId),
      refreshToken: 'ref_$patientId',
      tokenType: 'Bearer',
      expiresIn: 7200,
      expiresAt: now.add(const Duration(hours: 2)),
      refreshExpiresAt: now.add(const Duration(days: 7)),
      patientId: patientId,
      deviceId: deviceId,
      scope: AegisScopes.standardDeviceScopes.join(' '),
    ),
  );
  final manager = AuthSessionManager(
    storage: authStorage,
    apiClient: apiClient,
  );
  await manager.initialize();
  return manager;
}

Widget _buildAppGraph({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  required VitalsSyncQueue syncQueue,
  required Widget child,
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
    child: MaterialApp(home: child),
  );
}

/// Faithful backend AnamnesisDraftRepository simulator matching server
/// `compute_canonical_draft_hash`, `expected_version` optimistic locking,
/// and `POST /intake/anamnesis` M1 finalization.
class _SimulatedDraftBackend {
  final String patientId;
  bool exists = false;
  int draftVersion = 0;
  int clientSequence = 0;
  int lastCompletedCard = 0;
  String? payloadHash;
  Map<String, dynamic> answers = <String, dynamic>{};
  bool isFinalized = false;
  bool hasPreparatoryAnamnesis = false;
  String? activeCycleId;
  bool failPutWith503 = false;
  bool failGetWith503 = false;
  int putCallCount = 0;
  int m1CallCount = 0;

  _SimulatedDraftBackend({required this.patientId});

  void mutateFromOtherDevice({
    required Map<String, dynamic> updatedAnswers,
    required int completedCard,
  }) {
    exists = true;
    draftVersion += 1;
    clientSequence += 1;
    lastCompletedCard = completedCard;
    answers = Map<String, dynamic>.from(updatedAnswers);
    payloadHash =
        VaultService.computeCanonicalDraftHash(answers, lastCompletedCard);
  }

  MockClient buildMockClient() {
    return MockClient((request) async {
      if (request.url.path == '/api/v1/client/cascade/status' &&
          request.method == 'GET') {
        return http.Response(
          json.encode({
            'patient_id': patientId,
            'has_active_cycle': activeCycleId != null,
            'active_cycle_id': activeCycleId,
            'has_preparatory_anamnesis': hasPreparatoryAnamnesis,
            'has_telemetry': false,
            'has_labs': false,
            'is_primary_consilium_completed': false,
            'latest_reports': [],
          }),
          200,
          headers: {'content-type': 'application/json'},
        );
      }

      if (request.url.path == '/api/v1/client/anamnesis/draft' &&
          request.method == 'GET') {
        if (failGetWith503) {
          return http.Response('{"detail":"offline"}', 503);
        }
        return http.Response(
          json.encode({
            'exists': exists,
            'draft_version': draftVersion,
            'client_sequence': clientSequence,
            'last_completed_card': lastCompletedCard,
            'payload_hash': payloadHash,
            'applied': true,
            'stale_ignored': false,
            'is_finalized': isFinalized,
            'answers': answers,
            'updated_at_utc': '2026-11-21T09:00:00Z',
          }),
          200,
          headers: {'content-type': 'application/json'},
        );
      }

      if (request.url.path == '/api/v1/client/anamnesis/draft' &&
          request.method == 'PUT') {
        putCallCount += 1;
        if (failPutWith503) {
          return http.Response('{"detail":"network_unavailable"}', 503);
        }
        final body = json.decode(request.body) as Map<String, dynamic>;
        final incomingAnswers =
            Map<String, dynamic>.from(body['answers'] as Map);
        final int incomingCard = (body['last_completed_card'] as num).toInt();
        final int incomingSeq = (body['client_sequence'] as num).toInt();
        final int? expectedVersion = (body['expected_version'] as num?)?.toInt();
        final String incomingHash = (body['payload_hash'] as String?) ??
            VaultService.computeCanonicalDraftHash(
                incomingAnswers, incomingCard);

        if (!exists) {
          exists = true;
          draftVersion = 1;
          clientSequence = incomingSeq;
          lastCompletedCard = incomingCard;
          answers = incomingAnswers;
          payloadHash = incomingHash;
        } else if (incomingHash == payloadHash &&
            incomingCard == lastCompletedCard) {
          if (incomingSeq > clientSequence) {
            clientSequence = incomingSeq;
          }
        } else if (expectedVersion != null && expectedVersion != draftVersion) {
          return http.Response(
            json.encode({
              'detail': {
                'error': 'anamnesis_draft_conflict',
                'reason': 'version_conflict',
                'server_draft_version': draftVersion,
                'server_client_sequence': clientSequence,
                'server_last_completed_card': lastCompletedCard,
                'server_payload_hash': payloadHash ?? '',
                'is_finalized': isFinalized,
                'server_answers': answers,
                'updated_at_utc': '2026-11-21T09:05:00Z',
              },
            }),
            409,
            headers: {'content-type': 'application/json'},
          );
        } else {
          draftVersion += 1;
          clientSequence =
              incomingSeq > clientSequence ? incomingSeq : clientSequence + 1;
          lastCompletedCard = incomingCard;
          answers = incomingAnswers;
          payloadHash = incomingHash;
        }

        return http.Response(
          json.encode({
            'exists': true,
            'draft_version': draftVersion,
            'client_sequence': clientSequence,
            'last_completed_card': lastCompletedCard,
            'payload_hash': payloadHash,
            'applied': true,
            'stale_ignored': false,
            'is_finalized': isFinalized,
            'answers': answers,
            'updated_at_utc': '2026-11-21T09:00:00Z',
          }),
          200,
          headers: {'content-type': 'application/json'},
        );
      }

      if (request.url.path == '/api/v1/client/cascade/intake/anamnesis' &&
          request.method == 'POST') {
        m1CallCount += 1;
        isFinalized = true;
        hasPreparatoryAnamnesis = true;
        activeCycleId = 'cyc_c4a1_finalized';
        return http.Response(
          json.encode({
            'cycle_id': activeCycleId,
            'patient_id': patientId,
            'status': 'preparatory_anamnesis_completed',
            'preparatory_report_id': 'rep_m1_c4a1',
            'message': 'OK',
            'next_step': 'telemetry',
            'idempotent_reuse': false,
            'created_at': '2026-11-21T09:10:00Z',
          }),
          200,
          headers: {'content-type': 'application/json'},
        );
      }

      return http.Response('{}', 404);
    });
  }
}

void _populateCards0To15(VaultService vault) {
  vault.saveAnamnesis('age_confirmation', 'Confirmed');
  vault.saveAnamnesis('gender', 'Male');
  vault.saveAnamnesis('age', '34');
  vault.saveAnamnesis('height', '180');
  vault.saveAnamnesis('weight', '78');
  vault.saveAnamnesis('weight_change_status', 'Stable');
  vault.saveAnamnesis('nicotine_status', 'Never');
  vault.saveAnamnesis('alcohol_status', 'No');
  vault.saveAnamnesis('spec_factors', 'None');
  vault.saveAnamnesis('sleep_duration', '7–8 hours');
  vault.saveAnamnesis('sleep_quality', 'Good');
  vault.saveAnamnesis('sleep_symptoms', ['No issues']);
  vault.saveAnamnesis('sleep_schedule', 'Consistent');
  vault.saveAnamnesis('diet_types', 'Balanced');
  vault.saveAnamnesis('diet_habits', 'Regular');
  vault.saveAnamnesis('drinks_types', ['Water']);
  vault.saveAnamnesis('gi_signals', 'None');
  vault.saveAnamnesis('work_type', 'Sedentary');
  vault.saveAnamnesis('work_schedule', '5/2');
  vault.saveAnamnesis('sport_level', 'Light');
  vault.saveAnamnesis('chronic_diseases_status', 'No');
  vault.saveAnamnesis('chronic_diseases', 'No');
  vault.saveAnamnesis('recent_events_status', 'No');
  vault.saveAnamnesis('recent_illness', 'No');
  vault.saveAnamnesis('infectious_history_status', 'No');
  vault.saveAnamnesis('critical_infections', 'No chronic infections (Negative)');
  vault.saveAnamnesis('family_history_status', 'No');
  vault.saveAnamnesis('heredity_risks', 'No');
}

Future<void> _tapAndAdvancePage(WidgetTester tester, Finder finder) async {
  await tester.ensureVisible(finder);
  await tester.pump();
  await tester.tap(finder);
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 500));
  await tester.pumpAndSettle();
}

Future<void> _completeCards0To2InUi(WidgetTester tester) async {
  // Card 0: 18+ Age Gate
  await _tapAndAdvancePage(
      tester, find.byKey(const Key('age_gate_select_all_button')));
  await _tapAndAdvancePage(
      tester, find.byKey(const Key('age_gate_initialize_button')));
  expect(find.text('Biological Profile'), findsOneWidget);

  // Card 1: Biological Profile
  await _tapAndAdvancePage(
      tester, find.byKey(const Key('bio_profile_gender_male')));
  await tester.enterText(
    find.descendant(
      of: find.byKey(const Key('bio_profile_age_input')),
      matching: find.byType(TextField),
    ),
    '34',
  );
  await tester.pump();
  await _tapAndAdvancePage(
      tester, find.byKey(const Key('bio_profile_next_button')));
  expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);

  // Card 2: Dimensions
  await tester.enterText(
    find.descendant(
      of: find.byKey(const Key('dim_height_input')),
      matching: find.byType(TextField),
    ),
    '180',
  );
  await tester.enterText(
    find.descendant(
      of: find.byKey(const Key('dim_weight_input')),
      matching: find.byType(TextField),
    ),
    '78',
  );
  await tester.ensureVisible(find.text('Weight stayed roughly the same'));
  await tester.tap(find.text('Weight stayed roughly the same'));
  await tester.pump();
  await _tapAndAdvancePage(
      tester, find.byKey(const Key('dimensions_next_button')));
  expect(find.text('STEP 03 / 16 :: NICOTINE'), findsOneWidget);
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late InMemoryVaultStorage memoryVaultStorage;
  late InMemoryAuthTokenStorage memoryAuthStorage;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    memoryVaultStorage = InMemoryVaultStorage();
    memoryAuthStorage = InMemoryAuthTokenStorage();
    VaultStorageService.setStorageForTesting(memoryVaultStorage);
  });

  tearDown(() {
    VaultService.resetWriteQueueForTesting();
    AuthSessionManager.resetActiveInstancesForTesting();
    VaultStorageService.setStorageForTesting(null);
  });

  group('AEGIS — C4-A.1: Anamnesis Draft BACK Navigation & Conflict Safety', () {
    testWidgets(
      'A. Fill Cards 0..2 -> BACK to Card 2 -> restart app -> identical medical answers raise NO false conflict banner and reopen Card 2',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        const patientId = 'pat_c4a1_A';
        final backend = _SimulatedDraftBackend(patientId: patientId);
        final apiClient1 = AegisApiClient(client: backend.buildMockClient());
        final auth1 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_A',
          apiClient: apiClient1,
        );
        final vault1 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth1,
        );
        await vault1.initFuture;
        final queue1 = VitalsSyncQueue(
          apiClient: apiClient1,
          authSessionManager: auth1,
          enforcePatientIsolation: true,
        );
        await queue1.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault1,
            authManager: auth1,
            apiClient: apiClient1,
            syncQueue: queue1,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        // Fill Cards 0, 1, 2 -> now on Card 3 (server has anamnesis_last_page: 3)
        await _completeCards0To2InUi(tester);
        expect(backend.answers['anamnesis_last_page'], equals(3));
        expect(backend.lastCompletedCard, equals(2));

        // Tap BACK -> navigates to Card 2 locally (anamnesis_last_page becomes 2 locally)
        await _tapAndAdvancePage(tester, find.byTooltip('Back'));
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        expect(
          vault1.getSystemContext('global')['anamnesis_last_page'],
          equals(2),
        );
        expect(backend.answers['anamnesis_last_page'], equals(3));
        await vault1.flushPendingWrites(patientId: patientId);

        // Dispose first app session and simulate full Flutter restart reading encrypted storage
        await tester.pumpWidget(const SizedBox.shrink());
        queue1.dispose();
        vault1.dispose();
        auth1.dispose();
        apiClient1.close();

        AuthSessionManager.resetActiveInstancesForTesting();
        final apiClient2 = AegisApiClient(client: backend.buildMockClient());
        final auth2 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_A',
          apiClient: apiClient2,
        );
        final vault2 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth2,
        );
        await vault2.initFuture;
        final queue2 = VitalsSyncQueue(
          apiClient: apiClient2,
          authSessionManager: auth2,
          enforcePatientIsolation: true,
        );
        await queue2.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault2,
            authManager: auth2,
            apiClient: apiClient2,
            syncQueue: queue2,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        // Must NOT show false conflict banner, must preserve answers, and open Card 2
        expect(vault2.hasDraftSyncConflict, isFalse);
        expect(
          find.byKey(const Key('anamnesis_draft_conflict_banner')),
          findsNothing,
        );
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        expect(vault2.getSystemContext('global')['gender'], equals('Male'));
        expect(vault2.getSystemContext('global')['age'], equals('34'));
        expect(vault2.getSystemContext('global')['height'], equals('180'));
        expect(vault2.getSystemContext('global')['weight'], equals('78'));
        expect(vault2.draftConfirmedCard, equals(2));

        await tester.pumpWidget(const SizedBox.shrink());
        queue2.dispose();
        vault2.dispose();
        auth2.dispose();
        apiClient2.close();
      },
    );

    testWidgets(
      'B. BACK -> NEXT -> restart -> progress and answers preserved with no conflict',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        const patientId = 'pat_c4a1_B';
        final backend = _SimulatedDraftBackend(patientId: patientId);
        final apiClient1 = AegisApiClient(client: backend.buildMockClient());
        final auth1 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_B',
          apiClient: apiClient1,
        );
        final vault1 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth1,
        );
        await vault1.initFuture;
        final queue1 = VitalsSyncQueue(
          apiClient: apiClient1,
          authSessionManager: auth1,
          enforcePatientIsolation: true,
        );
        await queue1.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault1,
            authManager: auth1,
            apiClient: apiClient1,
            syncQueue: queue1,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        await _completeCards0To2InUi(tester);

        // BACK to Card 2, then NEXT back to Card 3
        await _tapAndAdvancePage(tester, find.byTooltip('Back'));
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        await _tapAndAdvancePage(
            tester, find.byKey(const Key('dimensions_next_button')));
        expect(find.text('STEP 03 / 16 :: NICOTINE'), findsOneWidget);
        await vault1.flushPendingWrites(patientId: patientId);

        // Restart Flutter
        await tester.pumpWidget(const SizedBox.shrink());
        queue1.dispose();
        vault1.dispose();
        auth1.dispose();
        apiClient1.close();

        AuthSessionManager.resetActiveInstancesForTesting();
        final apiClient2 = AegisApiClient(client: backend.buildMockClient());
        final auth2 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_B',
          apiClient: apiClient2,
        );
        final vault2 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth2,
        );
        await vault2.initFuture;
        final queue2 = VitalsSyncQueue(
          apiClient: apiClient2,
          authSessionManager: auth2,
          enforcePatientIsolation: true,
        );
        await queue2.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault2,
            authManager: auth2,
            apiClient: apiClient2,
            syncQueue: queue2,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(vault2.hasDraftSyncConflict, isFalse);
        expect(
          find.byKey(const Key('anamnesis_draft_conflict_banner')),
          findsNothing,
        );
        expect(find.text('STEP 03 / 16 :: NICOTINE'), findsOneWidget);
        expect(vault2.getSystemContext('global')['height'], equals('180'));
        expect(vault2.getSystemContext('global')['weight'], equals('78'));
        expect(vault2.draftConfirmedCard, equals(2));

        await tester.pumpWidget(const SizedBox.shrink());
        queue2.dispose();
        vault2.dispose();
        auth2.dispose();
        apiClient2.close();
      },
    );

    testWidgets(
      'C. Real medical answer edited on another device -> genuine conflict detected, banner shown, Keep/Use Server work safely',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        const patientId = 'pat_c4a1_C';
        final backend = _SimulatedDraftBackend(patientId: patientId);
        final apiClient1 = AegisApiClient(client: backend.buildMockClient());
        final auth1 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_C1',
          apiClient: apiClient1,
        );
        final vault1 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth1,
        );
        await vault1.initFuture;
        final queue1 = VitalsSyncQueue(
          apiClient: apiClient1,
          authSessionManager: auth1,
          enforcePatientIsolation: true,
        );
        await queue1.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault1,
            authManager: auth1,
            apiClient: apiClient1,
            syncQueue: queue1,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        await _completeCards0To2InUi(tester);
        await vault1.flushPendingWrites(patientId: patientId);

        // Simulate Device 2 changing a genuine medical answer (weight 78 -> 84) on the server
        final otherDeviceAnswers = Map<String, dynamic>.from(backend.answers);
        otherDeviceAnswers['weight'] = '84';
        backend.mutateFromOtherDevice(
          updatedAnswers: otherDeviceAnswers,
          completedCard: 2,
        );

        // Restart Device 1 -> GET /draft returns weight=84 while local has weight=78 -> REAL CONFLICT!
        await tester.pumpWidget(const SizedBox.shrink());
        queue1.dispose();
        vault1.dispose();
        auth1.dispose();
        apiClient1.close();

        AuthSessionManager.resetActiveInstancesForTesting();
        final apiClient2 = AegisApiClient(client: backend.buildMockClient());
        final auth2 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_C1',
          apiClient: apiClient2,
        );
        final vault2 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth2,
        );
        await vault2.initFuture;
        final queue2 = VitalsSyncQueue(
          apiClient: apiClient2,
          authSessionManager: auth2,
          enforcePatientIsolation: true,
        );
        await queue2.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault2,
            authManager: auth2,
            apiClient: apiClient2,
            syncQueue: queue2,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(vault2.hasDraftSyncConflict, isTrue);
        expect(
          find.byKey(const Key('anamnesis_draft_conflict_banner')),
          findsOneWidget,
        );
        // Must NOT silently overwrite local weight=78
        expect(vault2.getSystemContext('global')['weight'], equals('78'));

        // Tap "Keep on Device" -> resolves conflict by pushing local weight=78 to server
        await tester.tap(find.byKey(const Key('draft_conflict_keep_local_btn')));
        await tester.pumpAndSettle();

        expect(vault2.hasDraftSyncConflict, isFalse);
        expect(
          find.byKey(const Key('anamnesis_draft_conflict_banner')),
          findsNothing,
        );
        expect(vault2.getSystemContext('global')['weight'], equals('78'));
        expect(backend.answers['weight'], equals('78'));

        await tester.pumpWidget(const SizedBox.shrink());
        queue2.dispose();
        vault2.dispose();
        auth2.dispose();
        apiClient2.close();
      },
    );

    testWidgets(
      'D. Last card (Card 16) FINISH transitions directly to SmartWatchImportScreen without resetting to start',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        const patientId = 'pat_c4a1_D';
        final backend = _SimulatedDraftBackend(patientId: patientId);
        final apiClient = AegisApiClient(client: backend.buildMockClient());
        final auth = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_D',
          apiClient: apiClient,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;
        _populateCards0To15(vault);
        vault.saveAnamnesis('anamnesis_last_page', 16);
        await vault.enqueueConfirmedAnamnesisDraftSync(
          completedCard: 15,
          apiClient: apiClient,
          authSessionManager: auth,
        );
        await vault.flushPendingAnamnesisDraftSync(
          apiClient: apiClient,
          authSessionManager: auth,
        );

        final queue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: auth,
          enforcePatientIsolation: true,
        );
        await queue.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault,
            authManager: auth,
            apiClient: apiClient,
            syncQueue: queue,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(find.text('STEP 16 / 16 :: MEDICATIONS'), findsOneWidget);
        expect(vault.hasDraftSyncConflict, isFalse);

        await _tapAndAdvancePage(tester, find.text('No'));
        await _tapAndAdvancePage(
            tester, find.byKey(const Key('meds_finish_button')));

        expect(vault.isAnamnesisSynced, isTrue);
        expect(backend.m1CallCount, equals(1));
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);
        expect(find.byType(AnamnesisScreen), findsNothing);

        await tester.pumpWidget(const SizedBox.shrink());
        queue.dispose();
        vault.dispose();
        auth.dispose();
        apiClient.close();
      },
    );

    testWidgets(
      'E. Unfinished anamnesis -> cold restart with fresh local vault restores exact card and answers from server',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        const patientId = 'pat_c4a1_E';
        final backend = _SimulatedDraftBackend(patientId: patientId);
        final apiClient1 = AegisApiClient(client: backend.buildMockClient());
        final auth1 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_E1',
          apiClient: apiClient1,
        );
        final vault1 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth1,
        );
        await vault1.initFuture;
        final queue1 = VitalsSyncQueue(
          apiClient: apiClient1,
          authSessionManager: auth1,
          enforcePatientIsolation: true,
        );
        await queue1.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault1,
            authManager: auth1,
            apiClient: apiClient1,
            syncQueue: queue1,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        await _completeCards0To2InUi(tester);
        await vault1.flushPendingWrites(patientId: patientId);

        await tester.pumpWidget(const SizedBox.shrink());
        queue1.dispose();
        vault1.dispose();
        auth1.dispose();
        apiClient1.close();

        // Cold restart with completely empty local VaultStorage
        final freshStorage = InMemoryVaultStorage();
        VaultStorageService.setStorageForTesting(freshStorage);
        AuthSessionManager.resetActiveInstancesForTesting();

        final apiClient2 = AegisApiClient(client: backend.buildMockClient());
        final auth2 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_E2',
          apiClient: apiClient2,
        );
        final vault2 = VaultService(
          storage: freshStorage,
          authSessionManager: auth2,
        );
        await vault2.initFuture;
        final queue2 = VitalsSyncQueue(
          apiClient: apiClient2,
          authSessionManager: auth2,
          enforcePatientIsolation: true,
        );
        await queue2.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault2,
            authManager: auth2,
            apiClient: apiClient2,
            syncQueue: queue2,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(vault2.hasDraftSyncConflict, isFalse);
        expect(find.text('STEP 03 / 16 :: NICOTINE'), findsOneWidget);
        expect(vault2.getSystemContext('global')['gender'], equals('Male'));
        expect(vault2.getSystemContext('global')['age'], equals('34'));
        expect(vault2.getSystemContext('global')['height'], equals('180'));
        expect(vault2.getSystemContext('global')['weight'], equals('78'));

        await tester.pumpWidget(const SizedBox.shrink());
        queue2.dispose();
        vault2.dispose();
        auth2.dispose();
        apiClient2.close();
      },
    );

    testWidgets(
      'F. Network error during draft sync + BACK + restart -> zero silent data loss, queued answers flush on reconnect',
      (tester) async {
        tester.view.physicalSize = const Size(1080, 2400);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        const patientId = 'pat_c4a1_F';
        final backend = _SimulatedDraftBackend(patientId: patientId)
          ..failPutWith503 = true
          ..failGetWith503 = true;

        final apiClient1 = AegisApiClient(client: backend.buildMockClient());
        final auth1 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_F',
          apiClient: apiClient1,
        );
        final vault1 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth1,
        );
        await vault1.initFuture;
        final queue1 = VitalsSyncQueue(
          apiClient: apiClient1,
          authSessionManager: auth1,
          enforcePatientIsolation: true,
        );
        await queue1.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault1,
            authManager: auth1,
            apiClient: apiClient1,
            syncQueue: queue1,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        // Fill Cards 0..2 while network PUT fails with 503
        await _completeCards0To2InUi(tester);
        expect(backend.exists, isFalse);
        expect(vault1.hasPendingAnamnesisDraftSync, isTrue);

        // Press BACK while still offline
        await _tapAndAdvancePage(tester, find.byTooltip('Back'));
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);
        await vault1.flushPendingWrites(patientId: patientId);

        // Restart app while network is restored -> pending local answers must flush cleanly with ZERO loss
        await tester.pumpWidget(const SizedBox.shrink());
        queue1.dispose();
        vault1.dispose();
        auth1.dispose();
        apiClient1.close();

        backend.failPutWith503 = false;
        backend.failGetWith503 = false;
        AuthSessionManager.resetActiveInstancesForTesting();

        final apiClient2 = AegisApiClient(client: backend.buildMockClient());
        final auth2 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: patientId,
          deviceId: 'dev_F',
          apiClient: apiClient2,
        );
        final vault2 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth2,
        );
        await vault2.initFuture;
        final queue2 = VitalsSyncQueue(
          apiClient: apiClient2,
          authSessionManager: auth2,
          enforcePatientIsolation: true,
        );
        await queue2.init();

        await tester.pumpWidget(
          _buildAppGraph(
            vault: vault2,
            authManager: auth2,
            apiClient: apiClient2,
            syncQueue: queue2,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(backend.exists, isTrue);
        expect(backend.answers['gender'], equals('Male'));
        expect(backend.answers['age'], equals('34'));
        expect(backend.answers['height'], equals('180'));
        expect(backend.answers['weight'], equals('78'));
        expect(vault2.hasPendingAnamnesisDraftSync, isFalse);
        expect(vault2.hasDraftSyncConflict, isFalse);
        expect(find.text('STEP 02 / 16 :: DIMENSIONS'), findsOneWidget);

        await tester.pumpWidget(const SizedBox.shrink());
        queue2.dispose();
        vault2.dispose();
        auth2.dispose();
        apiClient2.close();
      },
    );
  });
}
