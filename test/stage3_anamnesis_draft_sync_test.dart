import 'dart:async';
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
import 'package:aegis_health/services/aegis_cascade_controller.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/athena_trigger_service.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/brain_service.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';

String _jwt({
  required String patientId,
  required String deviceId,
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
        'exp':
            DateTime.now().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/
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

Widget _buildTestGraph({
  required VaultService vault,
  required AuthSessionManager authManager,
  required AegisApiClient apiClient,
  required VitalsSyncQueue syncQueue,
  required Widget child,
}) {
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vault),
      ChangeNotifierProvider<BrainService>(create: (_) => BrainService()),
      ChangeNotifierProvider<TimeService>.value(value: TimeService()),
      Provider<AthenaTriggerService>(create: (_) => AthenaTriggerService()),
      ChangeNotifierProxyProvider<VaultService, AegisCascadeController>(
        create: (ctx) =>
            AegisCascadeController(vaultService: ctx.read<VaultService>()),
        update: (ctx, v, prev) =>
            prev ?? AegisCascadeController(vaultService: v),
      ),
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

void _populateCards1To15(VaultService vault) {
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

  group('Stage 3: Server-Side Anamnesis Draft Synchronization', () {
    testWidgets(
      '1. NEXT advances UI immediately without waiting on delayed PUT /draft, and sends background payload',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final draftPutCompleter = Completer<void>();
        final putBodies = <Map<String, dynamic>>[];

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/anamnesis/draft' &&
              request.method == 'PUT') {
            putBodies.add(json.decode(request.body) as Map<String, dynamic>);
            await draftPutCompleter.future;
            return http.Response(
              json.encode({
                'exists': true,
                'patient_id': 'pat_sync_1',
                'draft_version': 1,
                'client_sequence': putBodies.last['client_sequence'],
                'last_completed_card': putBodies.last['last_completed_card'],
                'payload_hash': putBodies.last['payload_hash'],
                'answers': putBodies.last['answers'],
                'is_finalized': false,
                'applied': true,
                'stale_ignored': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 404);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final auth = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: 'pat_sync_1',
          deviceId: 'dev_sync_1',
          apiClient: apiClient,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;
        final queue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: auth,
          enforcePatientIsolation: true,
        );
        await queue.init();

        await tester.pumpWidget(
          _buildTestGraph(
            vault: vault,
            authManager: auth,
            apiClient: apiClient,
            syncQueue: queue,
            child: const AnamnesisScreen(initialPage: 0),
          ),
        );
        await tester.pumpAndSettle();

        // Confirm Age Gate (Card 0) via SELECT ALL and tap INITIALIZE PROTOCOL
        await tester.tap(find.text('SELECT ALL'));
        await tester.pump();
        final initBtn = find.byKey(const Key('age_gate_initialize_button'));
        await tester.ensureVisible(initBtn);
        await tester.tap(initBtn);
        // Advance past the 400ms PageView transition WITHOUT completing PUT /draft
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 450));
        await tester.pump();

        // Card 1 must already be visible EVEN THOUGH PUT /draft has NOT completed!
        expect(find.text('Clinical & Age Clearance'), findsNothing);
        expect(find.text('Female'), findsOneWidget);
        expect(find.text('Male'), findsOneWidget);
        expect(putBodies.length, 1);
        expect(putBodies.single['last_completed_card'], 0);
        expect(
          (putBodies.single['answers'] as Map<String, dynamic>)['age_confirmation'],
          'Confirmed',
        );
        expect(vault.isDraftSyncInFlight, isTrue);

        // Complete server response cleanly
        draftPutCompleter.complete();
        await tester.pumpAndSettle();

        expect(vault.isDraftSyncInFlight, isFalse);
        expect(vault.draftServerVersion, 1);
        expect(vault.hasPendingAnamnesisDraftSync, isFalse);

        await tester.pumpWidget(const SizedBox.shrink());
        queue.dispose();
        vault.dispose();
        auth.dispose();
        apiClient.close();
      },
    );

    test(
      '2. Offline NEXT persists pending draft queue per-patient across Vault restart & flushes on reconnect with coalescing',
      () async {
        bool online = false;
        final syncedPayloads = <Map<String, dynamic>>[];

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/anamnesis/draft' &&
              request.method == 'PUT') {
            if (!online) {
              return http.Response('{"detail":"offline"}', 503);
            }
            final body = json.decode(request.body) as Map<String, dynamic>;
            syncedPayloads.add(body);
            return http.Response(
              json.encode({
                'exists': true,
                'patient_id': 'pat_offline',
                'draft_version': syncedPayloads.length,
                'client_sequence': body['client_sequence'],
                'last_completed_card': body['last_completed_card'],
                'payload_hash': body['payload_hash'],
                'answers': body['answers'],
                'is_finalized': false,
                'applied': true,
                'stale_ignored': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 404);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final auth1 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: 'pat_offline',
          deviceId: 'dev_offline',
          apiClient: apiClient,
        );

        final vault1 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth1,
        );
        await vault1.initFuture;

        vault1.saveAnamnesis('age_confirmation', 'Confirmed');
        await vault1.enqueueConfirmedAnamnesisDraftSync(
          completedCard: 0,
          apiClient: apiClient,
          authSessionManager: auth1,
        );
        vault1.saveAnamnesis('gender', 'Female');
        vault1.saveAnamnesis('age', '29');
        await vault1.enqueueConfirmedAnamnesisDraftSync(
          completedCard: 1,
          apiClient: apiClient,
          authSessionManager: auth1,
        );
        await vault1.flushPendingWrites(patientId: 'pat_offline');

        expect(syncedPayloads, isEmpty);
        expect(vault1.hasPendingAnamnesisDraftSync, isTrue);
        expect(vault1.draftConfirmedCard, 1);
        vault1.dispose();

        // Simulate app restart (new VaultService reading encrypted persistent storage)
        AuthSessionManager.resetActiveInstancesForTesting();
        final auth2 = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: 'pat_offline',
          deviceId: 'dev_offline',
          apiClient: apiClient,
        );
        final vault2 = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth2,
        );
        await vault2.initFuture;

        expect(vault2.hasPendingAnamnesisDraftSync, isTrue);
        expect(vault2.draftConfirmedCard, 1);
        expect(vault2.getSystemContext('global')['gender'], 'Female');

        // Reconnect and flush coalesced state
        online = true;
        await vault2.flushPendingAnamnesisDraftSync(
          apiClient: apiClient,
          authSessionManager: auth2,
        );

        expect(syncedPayloads.length, 1);
        expect(syncedPayloads.single['last_completed_card'], 1);
        expect(
          (syncedPayloads.single['answers'] as Map<String, dynamic>)['gender'],
          'Female',
        );
        expect(vault2.hasPendingAnamnesisDraftSync, isFalse);
        expect(vault2.draftServerVersion, 1);
        vault2.dispose();
      },
    );

    test(
      '3. Changing conditional card clears removed subfields in draft payload & handles stale/out-of-order ACKs safely',
      () async {
        final putBodies = <Map<String, dynamic>>[];

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/anamnesis/draft' &&
              request.method == 'PUT') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            putBodies.add(body);
            // Simulate stale/out-of-order response on second call only
            final isSecondCall = putBodies.length == 2;
            return http.Response(
              json.encode({
                'exists': true,
                'patient_id': 'pat_edit',
                'draft_version': isSecondCall ? 1 : putBodies.length,
                'client_sequence': body['client_sequence'],
                'last_completed_card': body['last_completed_card'],
                'payload_hash': body['payload_hash'],
                'answers': body['answers'],
                'is_finalized': false,
                'applied': !isSecondCall,
                'stale_ignored': isSecondCall,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 404);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final auth = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: 'pat_edit',
          deviceId: 'dev_edit',
          apiClient: apiClient,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;

        // Card 3 Active smoker with subfields
        vault.saveAnamnesis('nicotine_status', 'Active');
        vault.saveAnamnesis('nicotine_products', ['Vape']);
        vault.saveAnamnesis('nicotine_tenure', '1–3 years');
        await vault.enqueueConfirmedAnamnesisDraftSync(
          completedCard: 3,
          apiClient: apiClient,
          authSessionManager: auth,
        );
        await vault.flushPendingAnamnesisDraftSync(
          apiClient: apiClient,
          authSessionManager: auth,
        );
        expect(
          (putBodies.first['answers'] as Map<String, dynamic>)['nicotine_products'],
          ['Vape'],
        );

        // User goes back and switches Card 3 -> Never, deleting conditional subfields
        vault.saveAnamnesis('nicotine_status', 'Never');
        vault.removeAnamnesisKeys(['nicotine_products', 'nicotine_tenure']);
        await vault.enqueueConfirmedAnamnesisDraftSync(
          completedCard: 3,
          apiClient: apiClient,
          authSessionManager: auth,
        );
        await vault.flushPendingAnamnesisDraftSync(
          apiClient: apiClient,
          authSessionManager: auth,
        );

        final secondAnswers = putBodies.last['answers'] as Map<String, dynamic>;
        expect(secondAnswers['nicotine_status'], 'Never');
        expect(secondAnswers.containsKey('nicotine_products'), isFalse);
        expect(secondAnswers.containsKey('nicotine_tenure'), isFalse);
        // Stale ignored ack keeps local state intact cleanly without throwing
        expect(vault.getSystemContext('global')['nicotine_status'], 'Never');
        vault.dispose();
      },
    );

    testWidgets(
      '4. Cross-device restore hydrates fresh device, and diverged draft raises explicit conflict banner without silent overwrite',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final Map<String, dynamic> serverDraftState = {
          'exists': true,
          'patient_id': 'pat_cross',
          'draft_version': 3,
          'client_sequence': 5,
          'last_completed_card': 2,
          'payload_hash': 'hash_server_v3',
          'answers': {
            'age_confirmation': 'Confirmed',
            'anamnesis_last_page': 2,
            'gender': 'Female',
            'age': '31',
          },
          'is_finalized': false,
          'applied': true,
          'stale_ignored': false,
        };

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'has_active_cycle': false,
                'has_preparatory_anamnesis': false,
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
            return http.Response(
              json.encode(serverDraftState),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/anamnesis/draft' &&
              request.method == 'PUT') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            return http.Response(
              json.encode({
                'exists': true,
                'patient_id': 'pat_cross',
                'draft_version': 4,
                'client_sequence': body['client_sequence'],
                'last_completed_card': body['last_completed_card'],
                'payload_hash': body['payload_hash'],
                'answers': body['answers'],
                'is_finalized': false,
                'applied': true,
                'stale_ignored': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 404);
        });

        // Part A: Fresh device auto-restores server draft seamlessly via RootGateScreen
        final apiClientA = AegisApiClient(client: mockClient);
        final authA = await _createAuthenticatedManager(
          authStorage: InMemoryAuthTokenStorage(),
          patientId: 'pat_cross',
          deviceId: 'dev_fresh',
          apiClient: apiClientA,
        );
        final vaultFresh = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authA,
        );
        await vaultFresh.initFuture;
        final queueA = VitalsSyncQueue(
          apiClient: apiClientA,
          authSessionManager: authA,
          enforcePatientIsolation: true,
        );
        await queueA.init();

        await tester.pumpWidget(
          _buildTestGraph(
            vault: vaultFresh,
            authManager: authA,
            apiClient: apiClientA,
            syncQueue: queueA,
            child: const RootGateScreen(),
          ),
        );
        await tester.pumpAndSettle();

        expect(vaultFresh.getSystemContext('global')['gender'], 'Female');
        expect(vaultFresh.getSystemContext('global')['age'], '31');
        expect(vaultFresh.hasDraftSyncConflict, isFalse);

        // Part B: Diverged local draft raises explicit conflict banner without silent overwrite
        vaultFresh.saveAnamnesis('gender', 'Male');
        await vaultFresh.reconcileServerAnamnesisDraft(
          AnamnesisDraftResponse.fromJson(serverDraftState),
          expectedPatientId: 'pat_cross',
        );
        await tester.pumpAndSettle();

        expect(vaultFresh.hasDraftSyncConflict, isTrue);
        expect(
          find.byKey(const Key('anamnesis_draft_conflict_banner')),
          findsOneWidget,
        );
        // Local value was NOT silently overwritten!
        expect(vaultFresh.getSystemContext('global')['gender'], 'Male');

        // User chooses "Use Server Draft"
        await tester.tap(find.byKey(const Key('draft_conflict_use_server_btn')));
        await tester.pumpAndSettle();

        expect(vaultFresh.hasDraftSyncConflict, isFalse);
        expect(vaultFresh.getSystemContext('global')['gender'], 'Female');
        expect(
          find.byKey(const Key('anamnesis_draft_conflict_banner')),
          findsNothing,
        );
      },
    );

    test(
      '5. Patient A and Patient B draft queues and answers remain strictly isolated',
      () async {
        final mockClient = MockClient((request) async {
          return http.Response('{"detail":"offline"}', 503);
        });
        final apiClient = AegisApiClient(client: mockClient);

        final authA = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: 'pat_iso_A',
          deviceId: 'dev_iso_A',
          apiClient: apiClient,
        );
        final vaultA = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: authA,
        );
        await vaultA.initFuture;

        vaultA.saveAnamnesis('gender', 'Female');
        vaultA.saveAnamnesis('age', '27');
        await vaultA.enqueueConfirmedAnamnesisDraftSync(
          completedCard: 1,
          apiClient: apiClient,
          authSessionManager: authA,
        );
        await vaultA.flushPendingWrites(patientId: 'pat_iso_A');
        expect(vaultA.hasPendingAnamnesisDraftSync, isTrue);
        expect(vaultA.draftConfirmedCard, 1);

        // Switch patient to Patient B in the same VaultService instance
        await vaultA.setActivePatientId('pat_iso_B');
        expect(vaultA.activePatientId, 'pat_iso_B');
        expect(vaultA.hasPendingAnamnesisDraftSync, isFalse);
        expect(vaultA.draftConfirmedCard, 0);
        expect(vaultA.getSystemContext('global')['gender'], isNull);

        vaultA.saveAnamnesis('gender', 'Male');
        await vaultA.flushPendingWrites(patientId: 'pat_iso_B');

        // Switch back to Patient A -> verifies encrypted snapshot preserved separately
        await vaultA.setActivePatientId('pat_iso_A');
        expect(vaultA.getSystemContext('global')['gender'], 'Female');
        expect(vaultA.hasPendingAnamnesisDraftSync, isTrue);
        expect(vaultA.draftConfirmedCard, 1);
        vaultA.dispose();
      },
    );

    testWidgets(
      '6. FINISH waits for in-flight draft sync, calls M1 intake, opens SmartWatchImportScreen, and preserves draft on M1 failure',
      (tester) async {
        tester.view.physicalSize = const Size(390, 844);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(() => tester.view.resetPhysicalSize());

        final callOrder = <String>[];
        final slowDraftCompleter = Completer<void>();
        bool failM1 = true;

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/anamnesis/draft' &&
              request.method == 'PUT') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            final card = body['last_completed_card'];
            callOrder.add('draft_put_card_$card');
            if (card == 15) {
              await slowDraftCompleter.future;
            }
            return http.Response(
              json.encode({
                'exists': true,
                'patient_id': 'pat_finish',
                'draft_version': callOrder.length,
                'client_sequence': body['client_sequence'],
                'last_completed_card': card,
                'payload_hash': body['payload_hash'],
                'answers': body['answers'],
                'is_finalized': false,
                'applied': true,
                'stale_ignored': false,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/intake/anamnesis' &&
              request.method == 'POST') {
            callOrder.add('m1_intake');
            if (failM1) {
              return http.Response('{"detail":"temporarily unavailable"}', 503);
            }
            return http.Response(
              json.encode({
                'cycle_id': 'cyc_finish_1',
                'patient_id': 'pat_finish',
                'status': 'preparatory_anamnesis_completed',
                'preparatory_report_id': 'rep_m1_1',
                'message': 'OK',
                'next_step': 'telemetry',
                'idempotent_reuse': false,
                'created_at': '2026-11-17T08:00:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 404);
        });

        final apiClient = AegisApiClient(client: mockClient);
        final auth = await _createAuthenticatedManager(
          authStorage: memoryAuthStorage,
          patientId: 'pat_finish',
          deviceId: 'dev_finish',
          apiClient: apiClient,
        );
        final vault = VaultService(
          storage: memoryVaultStorage,
          authSessionManager: auth,
        );
        await vault.initFuture;
        _populateCards1To15(vault);
        vault.saveAnamnesis('medications_status', 'No');
        vault.saveAnamnesis('medications', 'No');
        vault.saveAnamnesis('anamnesis_last_page', 16);

        // Trigger background card 15 draft sync that stalls until M1 waits for it
        unawaited(
          vault.enqueueConfirmedAnamnesisDraftSync(
            completedCard: 15,
            apiClient: apiClient,
            authSessionManager: auth,
          ),
        );
        await tester.pump();
        await tester.pump();
        expect(callOrder, ['draft_put_card_15']);

        // Call FINISH while card 15 draft PUT is still in flight, and fail M1 first
        final syncFuture1 = vault.syncAnamnesisToServer(
          apiClient: apiClient,
          authSessionManager: auth,
        );
        await tester.pump(const Duration(milliseconds: 20));
        expect(callOrder.contains('m1_intake'), isFalse);

        slowDraftCompleter.complete();
        final firstResult = await syncFuture1;

        expect(firstResult.isSuccess, isFalse);
        expect(vault.isAnamnesisSynced, isFalse);
        expect(vault.getSystemContext('global')['gender'], 'Male');
        expect(
          callOrder,
          ['draft_put_card_15', 'draft_put_card_16', 'm1_intake'],
        );

        // Now retry FINISH with UI on Card 16 when M1 succeeds -> opens SmartWatchImportScreen
        failM1 = false;
        final queue = VitalsSyncQueue(
          apiClient: apiClient,
          authSessionManager: auth,
          enforcePatientIsolation: true,
        );
        await queue.init();
        await tester.pumpWidget(
          _buildTestGraph(
            vault: vault,
            authManager: auth,
            apiClient: apiClient,
            syncQueue: queue,
            child: const AnamnesisScreen(initialPage: 16),
          ),
        );
        await tester.pumpAndSettle();

        final finishBtn = find.byKey(const Key('meds_finish_button'));
        await tester.ensureVisible(finishBtn);
        await tester.tap(finishBtn);
        await tester.pumpAndSettle();

        expect(vault.isAnamnesisSynced, isTrue);
        expect(find.byType(SmartWatchImportScreen), findsOneWidget);

        // Late draft enqueue after M1 completed must NOT call PUT /draft
        final callsBefore = callOrder.length;
        await vault.enqueueConfirmedAnamnesisDraftSync(
          completedCard: 15,
          apiClient: apiClient,
          authSessionManager: auth,
        );
        expect(callOrder.length, callsBefore);

        await tester.pumpWidget(const SizedBox.shrink());
        queue.dispose();
        vault.dispose();
        auth.dispose();
        apiClient.close();
      },
    );
  });
}
