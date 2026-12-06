// ignore_for_file: depend_on_referenced_packages
import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:provider/provider.dart';

import 'package:aegis_health/main.dart';
import 'package:aegis_health/screens/upload_analysis_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/auth/auth_models.dart';
import 'package:aegis_health/services/auth/auth_session_manager.dart';
import 'package:aegis_health/services/auth/auth_token_storage.dart';
import 'package:aegis_health/services/health_data_provider.dart';
import 'package:aegis_health/services/time_service.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/debug_time_panel.dart';
import 'package:aegis_health/widgets/uploads_labs_hud.dart';
import 'package:aegis_health/widgets/workout_session_modal.dart';

final Uint8List _validPdfBytes = Uint8List.fromList(
  utf8.encode('%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n'),
);

final Uint8List _validJpegBytes = Uint8List.fromList([
  0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46,
  0x49, 0x46, 0x00, 0x01, 0x01, 0x01, 0x00, 0x60,
  0x00, 0x60, 0x00, 0x00, 0xFF, 0xD9,
]);

final Uint8List _validPngBytes = Uint8List.fromList([
  0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A,
  0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
]);

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c2d2',
  List<String> scopes = const [
    'cascade:intake',
    'cascade:run',
    'cycle:read',
    'reports:read',
    'chat:read',
    'chat:write',
    'vitals:read',
    'vitals:write',
  ],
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
        'scope': scopes.join(' '),
        'scopes': scopes,
        'type': 'access',
        'jti': 'jti_${patientId}_${DateTime.now().microsecondsSinceEpoch}',
        'exp': DateTime.now().add(const Duration(hours: 2)).millisecondsSinceEpoch ~/ 1000,
      })))
      .replaceAll('=', '');
  return '$header.$payload.sig_c2d2';
}

AuthSession _buildSession(String patientId, {String deviceId = 'dev_c2d2'}) {
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId, deviceId: deviceId),
    refreshToken: 'refresh_$patientId',
    expiresIn: 7200,
    expiresAt: DateTime.now().toUtc().add(const Duration(hours: 2)),
    refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope: 'cascade:intake cascade:run cycle:read reports:read chat:read chat:write vitals:read vitals:write',
  );
}

Map<String, dynamic> _cascadeStatusJson({
  required String patientId,
  String cycleId = 'cycle_c2d2_1',
}) {
  return {
    'patient_id': patientId,
    'device_id': 'dev_c2d2',
    'has_active_cycle': true,
    'active_cycle_id': cycleId,
    'has_preparatory_anamnesis': true,
    'has_preparatory_labs': true,
    'has_preparatory_ecg': false,
    'is_primary_consilium_completed': false,
    'has_unreviewed_lab_changes': false,
  };
}

Map<String, dynamic> _labLedgerJson({
  required String cycleId,
  int ledgerVersion = 1,
  required Map<String, Map<String, dynamic>> activeMarkers,
  List<Map<String, dynamic>>? observationsHistory,
}) {
  return {
    'cycle_id': cycleId,
    'ledger_version': ledgerVersion,
    'last_evaluated_ledger_version': 0,
    'has_unreviewed_lab_changes': true,
    'evaluation_status': 'pending',
    'evaluation_notice': 'Authoritative server lab ledger',
    'has_critical_flags': false,
    'safety_notice': 'Safety notice',
    'active_markers': activeMarkers,
    'observations_history': observationsHistory ?? activeMarkers.values.toList(),
  };
}

Map<String, dynamic> _markerJson({
  required String observationId,
  required String markerKey,
  required String displayName,
  required dynamic value,
  String? unit,
  String? sampleDate,
  bool isUserCorrected = false,
  String eventType = 'initial',
  String? supersedesObservationId,
  bool isActive = true,
}) {
  return {
    'observation_id': observationId,
    'marker_key': markerKey,
    'display_name': displayName,
    'value': value,
    'numeric_value': value is num ? value.toDouble() : double.tryParse(value.toString()),
    'unit': unit,
    'sample_date': sampleDate,
    'event_type': eventType,
    'supersedes_observation_id': ?supersedesObservationId,
    'is_active': isActive,
    'is_critical_flag': false,
    'is_uncertain': false,
    'is_recognition_ambiguous': false,
    'is_user_corrected': isUserCorrected,
    'recorded_at': '2026-11-18T10:00:00Z',
  };
}

Widget _buildAtlasHarness({
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vaultService,
  VitalsMonitorService? vitalsService,
  HealthDataProvider? healthDataProvider,
  bool? debugToolsEnabledOverride,
}) {
  final vitals = vitalsService ?? VitalsMonitorService(TimeService(), vaultService);
  final health = healthDataProvider ??
      HealthDataProvider(
        vitalsMonitorService: vitals,
        vaultService: vaultService,
      );
  return MultiProvider(
    providers: [
      Provider<AegisApiClient>.value(value: apiClient),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      ChangeNotifierProvider<VaultService>.value(value: vaultService),
      ChangeNotifierProvider<TimeService>.value(value: TimeService()),
      ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
      ChangeNotifierProvider<HealthDataProvider>.value(value: health),
    ],
    child: MaterialApp(
      home: AtlasScreen(
        debugToolsEnabledOverride: debugToolsEnabledOverride,
      ),
    ),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    TimeService().resetToRealTime();
  });

  group('C2-D2: Atlas Laboratory Shelves, LabManualEditModal, Debug Safety & PDF Picker', () {
    testWidgets('A, B, C: Atlas loads server LabLedger when legacy organ shelf is empty and shows unclassified markers honestly without guessing organ assignment', (tester) async {
      final authStorage = InMemoryAuthTokenStorage();
      final vaultStorage = InMemoryVaultStorage();

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(_cascadeStatusJson(patientId: 'pat_a', cycleId: 'cycle_a1')),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode(_labLedgerJson(
              cycleId: 'cycle_a1',
              ledgerVersion: 2,
              activeMarkers: {
                'glucose': _markerJson(
                  observationId: 'obs_glu_1',
                  markerKey: 'glucose',
                  displayName: 'Glucose (Fasting)',
                  value: 5.4,
                  unit: 'mmol/L',
                  sampleDate: '2026-11-15',
                ),
                'ferritin': _markerJson(
                  observationId: 'obs_fer_1',
                  markerKey: 'ferritin',
                  displayName: 'Ferritin',
                  value: 68,
                  unit: 'ng/mL',
                  sampleDate: '2026-11-15',
                ),
              },
            )),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      authManager.setSessionForTesting(_buildSession('pat_a'), status: AuthSessionStatus.authenticated);

      final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
      await vault.initFuture;

      // Verify legacy organ shelf is strictly empty before Atlas mounts
      expect(vault.getSystemContext('cvs')['labs'], isEmpty);

      await tester.pumpWidget(_buildAtlasHarness(
        apiClient: apiClient,
        authManager: authManager,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      // Vault received server LabLedger automatically
      expect(vault.cachedLabLedgerState, isNotNull);
      expect(vault.activeLabMarkers.keys, containsAll(['glucose', 'ferritin']));
      // C: Legacy organ shelf must NOT be fabricated/guessed by Flutter
      expect(vault.getSystemContext('cvs')['labs'], isEmpty);

      // Open Uploads & Labs HUD from Dashboard
      await tester.tap(find.byKey(const Key('anamnesis_vault_fab')));
      await tester.pumpAndSettle();
      expect(find.byType(UploadsLabsHud), findsOneWidget);

      // B & C: Unclassified markers appear honestly in Other & Specialized without fabricating organ shelves
      await tester.tap(find.byKey(const Key('uploads_labs_folder_other')));
      await tester.pumpAndSettle();
      expect(find.textContaining('Laboratory markers are missing'), findsNothing);
      expect(find.textContaining('Glucose (Fasting)'), findsOneWidget);
      expect(find.textContaining('5.4 mmol/L'), findsOneWidget);
      expect(find.textContaining('Ferritin'), findsOneWidget);
      expect(find.textContaining('68 ng/mL'), findsOneWidget);

      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });

    testWidgets('D, E: Patients A and B have isolated lab data; late LabLedger response after patient switch is discarded', (tester) async {
      final authStorage = InMemoryAuthTokenStorage();
      final vaultStorage = InMemoryVaultStorage();

      final patientALedgerCompleter = Completer<http.Response>();
      String activeServerPatient = 'pat_A';

      final mockClient = MockClient((request) async {
        final authHeader = request.headers['Authorization'] ?? '';
        final bool isPatA = activeServerPatient == 'pat_A' && authHeader.isNotEmpty;
        if (request.url.path == '/api/v1/client/cascade/status') {
          final pid = activeServerPatient;
          return http.Response(
            json.encode(_cascadeStatusJson(patientId: pid, cycleId: 'cycle_$pid')),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          if (isPatA && !patientALedgerCompleter.isCompleted) {
            return patientALedgerCompleter.future;
          }
          return http.Response(
            json.encode(_labLedgerJson(
              cycleId: 'cycle_pat_B',
              ledgerVersion: 1,
              activeMarkers: {
                'tsh': _markerJson(
                  observationId: 'obs_tsh_b',
                  markerKey: 'tsh',
                  displayName: 'TSH Patient B',
                  value: 2.3,
                  unit: 'mIU/L',
                  sampleDate: '2026-11-16',
                ),
              },
            )),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      authManager.setSessionForTesting(_buildSession('pat_A'), status: AuthSessionStatus.authenticated);

      final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasHarness(
        apiClient: apiClient,
        authManager: authManager,
        vaultService: vault,
      ));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 20));

      // Switch to Patient B while Patient A's /labs/state is still in-flight
      activeServerPatient = 'pat_B';
      authManager.setSessionForTesting(_buildSession('pat_B'), status: AuthSessionStatus.authenticated);
      await tester.pumpAndSettle();

      // Now Patient A's late response arrives
      patientALedgerCompleter.complete(
        http.Response(
          json.encode(_labLedgerJson(
            cycleId: 'cycle_pat_A',
            ledgerVersion: 1,
            activeMarkers: {
              'secret_a_marker': _markerJson(
                observationId: 'obs_secret_a',
                markerKey: 'secret_a_marker',
                displayName: 'Patient A Secret Marker',
                value: 999,
                unit: 'U/L',
              ),
            },
          )),
          200,
          headers: {'content-type': 'application/json'},
        ),
      );
      await tester.pumpAndSettle();

      // E: Patient B MUST strictly see only Patient B's TSH and NEVER Patient A's marker
      expect(vault.activePatientId, equals('pat_B'));
      expect(vault.activeLabMarkers.containsKey('tsh'), isTrue);
      expect(vault.activeLabMarkers.containsKey('secret_a_marker'), isFalse);

      await tester.tap(find.byKey(const Key('anamnesis_vault_fab')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('uploads_labs_folder_other')));
      await tester.pumpAndSettle();
      expect(find.textContaining('TSH Patient B'), findsOneWidget);
      expect(find.textContaining('Patient A Secret Marker'), findsNothing);

      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });

    testWidgets('F: LabManualEditModal saves correction, refreshes LabLedger without OCR, updates Vault & live Atlas UI', (tester) async {
      final authStorage = InMemoryAuthTokenStorage();
      final vaultStorage = InMemoryVaultStorage();

      double currentGlucose = 5.2;
      int currentLedgerVersion = 1;
      int ocrCalls = 0;
      Map<String, dynamic>? lastSubmittedMutation;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(_cascadeStatusJson(patientId: 'pat_edit', cycleId: 'cycle_edit_1')),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/cascade/intake/labs') {
          ocrCalls++;
          return http.Response('Should not run OCR', 500);
        }
        if (request.url.path == '/api/v1/client/cascade/labs/manual-edit') {
          final body = json.decode(request.body) as Map<String, dynamic>;
          final mutations = body['mutations'] as List;
          lastSubmittedMutation = Map<String, dynamic>.from(mutations.first as Map);
          currentGlucose = (lastSubmittedMutation!['value'] as num).toDouble();
          currentLedgerVersion = 2;
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_edit_1',
              'status': 'processed',
              'change_type': 'meaningful_change',
              'ledger_version': currentLedgerVersion,
              'mutations_applied': 1,
              'has_unreviewed_lab_changes': true,
              'summary': 'Updated glucose',
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          final obsList = <Map<String, dynamic>>[
            _markerJson(
              observationId: 'obs_glu_v1',
              markerKey: 'glucose',
              displayName: 'Glucose',
              value: 5.2,
              unit: 'mmol/L',
              sampleDate: '2026-11-10',
              isActive: currentLedgerVersion == 1,
            ),
            if (currentLedgerVersion >= 2)
              _markerJson(
                observationId: 'obs_glu_v2',
                markerKey: 'glucose',
                displayName: 'Glucose',
                value: currentGlucose,
                unit: 'mmol/L',
                sampleDate: '2026-11-10',
                isUserCorrected: true,
                eventType: 'correction',
                supersedesObservationId: 'obs_glu_v1',
                isActive: true,
              ),
          ];
          return http.Response(
            json.encode(_labLedgerJson(
              cycleId: 'cycle_edit_1',
              ledgerVersion: currentLedgerVersion,
              activeMarkers: {'glucose': obsList.last},
              observationsHistory: obsList,
            )),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      authManager.setSessionForTesting(_buildSession('pat_edit'), status: AuthSessionStatus.authenticated);

      final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
      await vault.initFuture;

      await tester.pumpWidget(_buildAtlasHarness(
        apiClient: apiClient,
        authManager: authManager,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      // Open Uploads & Labs HUD -> Other & Specialized -> inline edit Glucose marker
      await tester.tap(find.byKey(const Key('anamnesis_vault_fab')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('uploads_labs_folder_other')));
      await tester.pumpAndSettle();
      expect(find.textContaining('5.2 mmol/L'), findsOneWidget);

      await tester.tap(find.byKey(const Key('uploads_labs_pencil_glucose')));
      await tester.pumpAndSettle();

      // Edit value from 5.2 to 5.9 and save inline
      await tester.enterText(find.byKey(const Key('uploads_labs_edit_value_glucose')), '5.9');
      await tester.tap(find.byKey(const Key('uploads_labs_edit_save_glucose')));
      await tester.pumpAndSettle();

      // Verify correction semantics (supersedes existing observation, no new unrelated marker)
      expect(lastSubmittedMutation, isNotNull);
      expect(lastSubmittedMutation!['marker_key'], equals('glucose'));
      expect(lastSubmittedMutation!['value'], equals(5.9));
      expect(lastSubmittedMutation!['event_type'], equals('correction'));
      expect(lastSubmittedMutation!['supersedes_observation_id'], equals('obs_glu_v1'));
      expect(lastSubmittedMutation!['is_user_corrected'], isTrue);

      // Zero OCR calls triggered
      expect(ocrCalls, equals(0));

      // Vault snapshot & history updated
      expect(vault.cachedLabLedgerState!.ledgerVersion, equals(2));
      expect(vault.activeLabMarkers['glucose']!.value, equals(5.9));
      expect(vault.labObservationsHistory.length, equals(2));

      // Live UploadsLabsHud reflects 5.9 immediately
      expect(find.textContaining('5.9 mmol/L'), findsOneWidget);

      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });

    testWidgets('G: LabManualEditModal server failure preserves previous local Vault ledger uncorrupted', (tester) async {
      final authStorage = InMemoryAuthTokenStorage();
      final vaultStorage = InMemoryVaultStorage();

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/labs/manual-edit') {
          return http.Response(
            json.encode({'detail': 'Internal database lock error'}),
            500,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      authManager.setSessionForTesting(_buildSession('pat_err'), status: AuthSessionStatus.authenticated);

      final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
      await vault.initFuture;

      // Seed confirmed local Vault ledger
      vault.updateLabLedgerSnapshot(LabLedgerStateResponse.fromJson(_labLedgerJson(
        cycleId: 'cycle_err_1',
        ledgerVersion: 3,
        activeMarkers: {
          'glucose': _markerJson(
            observationId: 'obs_glu_orig',
            markerKey: 'glucose',
            displayName: 'Glucose',
            value: 5.1,
            unit: 'mmol/L',
            sampleDate: '2026-11-12',
          ),
        },
      )));

      await tester.pumpWidget(_buildAtlasHarness(
        apiClient: apiClient,
        authManager: authManager,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('anamnesis_vault_fab')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('uploads_labs_folder_other')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('uploads_labs_pencil_glucose')));
      await tester.pumpAndSettle();

      await tester.enterText(find.byKey(const Key('uploads_labs_edit_value_glucose')), '9.9');
      await tester.tap(find.byKey(const Key('uploads_labs_edit_save_glucose')));
      await tester.pumpAndSettle();

      // Local Vault snapshot is 100% preserved and uncorrupted on server 500
      expect(vault.cachedLabLedgerState!.ledgerVersion, equals(3));
      expect(vault.activeLabMarkers['glucose']!.value, equals(5.1));
      expect(vault.activeLabMarkers['glucose']!.observationId, equals('obs_glu_orig'));

      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });

    test('H: App restart restores confirmed LabLedger data and preserves historical cycle observations', () async {
      final authStorage = InMemoryAuthTokenStorage();
      final vaultStorage = InMemoryVaultStorage();
      final mockClient = MockClient((_) async => http.Response('Not Found', 404));
      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);

      // Session 1: persist Cycle 1 labs, then transition to Cycle 2 labs
      final auth1 = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      auth1.setSessionForTesting(_buildSession('pat_restart'), status: AuthSessionStatus.authenticated);
      final vault1 = VaultService(storage: vaultStorage, authSessionManager: auth1);
      await vault1.initFuture;

      vault1.updateLabLedgerSnapshot(
        LabLedgerStateResponse.fromJson(_labLedgerJson(
          cycleId: 'cycle_1',
          ledgerVersion: 2,
          activeMarkers: {
            'hba1c': _markerJson(
              observationId: 'obs_hba1c_c1',
              markerKey: 'hba1c',
              displayName: 'HbA1c',
              value: 5.6,
              unit: '%',
              sampleDate: '2026-10-01',
            ),
          },
        )),
        expectedPatientId: 'pat_restart',
      );

      vault1.updateLabLedgerSnapshot(
        LabLedgerStateResponse.fromJson(_labLedgerJson(
          cycleId: 'cycle_2',
          ledgerVersion: 1,
          activeMarkers: {
            'glucose': _markerJson(
              observationId: 'obs_glu_c2',
              markerKey: 'glucose',
              displayName: 'Glucose',
              value: 5.0,
              unit: 'mmol/L',
              sampleDate: '2026-11-18',
            ),
          },
        )),
        expectedPatientId: 'pat_restart',
      );

      await Future<void>.delayed(const Duration(milliseconds: 20));
      vault1.dispose();
      auth1.dispose();

      // Session 2 (cold restart): new AuthSessionManager & VaultService on same encrypted storage
      final auth2 = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      auth2.setSessionForTesting(_buildSession('pat_restart'), status: AuthSessionStatus.authenticated);
      final vault2 = VaultService(storage: vaultStorage, authSessionManager: auth2);
      await vault2.initFuture;

      // Active Cycle 2 ledger restored
      expect(vault2.cachedLabLedgerState, isNotNull);
      expect(vault2.cachedLabLedgerState!.cycleId, equals('cycle_2'));
      expect(vault2.activeLabMarkers['glucose']?.value, equals(5.0));

      // Historical Cycle 1 lab analysis NOT destroyed on update or restart
      expect(vault2.labLedgerHistoryByCycle.containsKey('cycle_1'), isTrue);
      expect(
        vault2.allHistoricalLabObservations.map((o) => o.observationId),
        containsAll(['obs_hba1c_c1', 'obs_glu_c2']),
      );

      vault2.dispose();
      auth2.dispose();
      apiClient.close();
    });

    testWidgets('I: DebugTimePanel accessible in debug mode, strictly blocked in release configuration across UI tap, direct callback, and widget', (tester) async {
      final authStorage = InMemoryAuthTokenStorage();
      final vaultStorage = InMemoryVaultStorage();
      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/status') {
          return http.Response(
            json.encode(_cascadeStatusJson(patientId: 'pat_dbg')),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });
      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      authManager.setSessionForTesting(_buildSession('pat_dbg'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
      await vault.initFuture;

      // 1. Debug mode (default): tapping clock opens VIRTUAL TIME CONTROL + DebugTimePanel
      await tester.pumpWidget(_buildAtlasHarness(
        apiClient: apiClient,
        authManager: authManager,
        vaultService: vault,
        debugToolsEnabledOverride: true,
      ));
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('atlas_time_oval')), findsOneWidget);
      await tester.tap(find.byKey(const Key('atlas_time_oval')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 300));
      expect(find.text('VIRTUAL TIME CONTROL'), findsOneWidget);
      expect(find.byKey(const Key('debug_time_panel_root')), findsOneWidget);

      // Dismiss bottom sheet
      Navigator.of(tester.element(find.text('VIRTUAL TIME CONTROL'))).pop();
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 300));

      // 2. Release configuration (debugToolsEnabledOverride: false, exercising !kDebugMode gate):
      await tester.pumpWidget(_buildAtlasHarness(
        apiClient: apiClient,
        authManager: authManager,
        vaultService: vault,
        debugToolsEnabledOverride: false,
      ));
      await tester.pumpAndSettle();

      // Clock oval STILL displays real time, but tapping it does NOT open DebugTimePanel
      expect(find.byKey(const Key('atlas_time_oval')), findsOneWidget);
      await tester.tap(find.byKey(const Key('atlas_time_oval')));
      await tester.pumpAndSettle();
      expect(find.text('VIRTUAL TIME CONTROL'), findsNothing);
      expect(find.byKey(const Key('debug_time_panel_root')), findsNothing);

      // Direct callback invocation is ALSO blocked
      final atlasState = tester.state<AtlasScreenState>(find.byType(AtlasScreen));
      atlasState.openTimeControlsForTesting(tester.element(find.byType(AtlasScreen)));
      await tester.pumpAndSettle();
      expect(find.text('VIRTUAL TIME CONTROL'), findsNothing);
      expect(find.byKey(const Key('debug_time_panel_root')), findsNothing);

      // Direct DebugTimePanel construction in release mode renders SizedBox.shrink()
      await tester.pumpWidget(
        ChangeNotifierProvider<TimeService>.value(
          value: TimeService(),
          child: const MaterialApp(
            home: Scaffold(
              body: DebugTimePanel(debugToolsEnabledOverride: false),
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('debug_time_panel_root')), findsNothing);
      expect(find.text('+10m'), findsNothing);
      expect(find.text('RESET TO REAL TIME'), findsNothing);

      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });

    testWidgets('J: WorkoutSessionModal shows HR simulation & DebugTimePanel in debug, hides all simulation controls in release while preserving real workout UI', (tester) async {
      final vault = VaultService(storage: InMemoryVaultStorage());
      await vault.initFuture;
      final vitals = VitalsMonitorService(TimeService(), vault);
      vitals.onNewPulseRead(128, source: 'watch_sensor', isSimulated: false);

      // 1. Debug mode: simulation chips, custom simulated input, and DebugTimePanel visible
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
            ChangeNotifierProvider<TimeService>.value(value: TimeService()),
          ],
          child: const MaterialApp(
            home: Scaffold(
              body: WorkoutSessionModal(debugToolsEnabledOverride: true),
            ),
          ),
        ),
      );
      await tester.pump();

      expect(find.byKey(const Key('workout_debug_pulse_sim_section')), findsOneWidget);
      expect(find.byKey(const Key('workout_debug_pulse_chip_135')), findsOneWidget);
      expect(find.byKey(const Key('workout_debug_custom_pulse_input')), findsOneWidget);
      expect(find.byKey(const Key('workout_debug_time_panel_container')), findsOneWidget);
      expect(find.byKey(const Key('debug_time_panel_root')), findsOneWidget);

      // 2. Release configuration: zero simulation chips, zero simulated input, zero DebugTimePanel
      await tester.pumpWidget(
        MultiProvider(
          providers: [
            ChangeNotifierProvider<VitalsMonitorService>.value(value: vitals),
            ChangeNotifierProvider<TimeService>.value(value: TimeService()),
          ],
          child: const MaterialApp(
            home: Scaffold(
              body: WorkoutSessionModal(debugToolsEnabledOverride: false),
            ),
          ),
        ),
      );
      await tester.pump();

      expect(find.byKey(const Key('workout_debug_pulse_sim_section')), findsNothing);
      expect(find.byKey(const Key('workout_debug_pulse_chip_135')), findsNothing);
      expect(find.byKey(const Key('workout_debug_custom_pulse_input')), findsNothing);
      expect(find.byKey(const Key('workout_debug_time_panel_container')), findsNothing);
      expect(find.byKey(const Key('debug_time_panel_root')), findsNothing);

      // Real workout UI remains 100% functional and visible
      expect(find.text('AEGIS // TELEMETRY'), findsOneWidget);
      expect(find.text('Workout Monitoring'), findsOneWidget);
      expect(find.byKey(const Key('workout_current_hr_value')), findsOneWidget);
      expect(find.text('FINISH WORKOUT'), findsOneWidget);
      vault.dispose();
    });

    testWidgets('F2: Late LabManualEditModal response after patient switch does NOT overwrite Patient B Vault', (tester) async {
      final authStorage = InMemoryAuthTokenStorage();
      final vaultStorage = InMemoryVaultStorage();
      final editCompleter = Completer<http.Response>();
      bool switchedToPatB = false;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/labs/manual-edit') {
          return editCompleter.future;
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          if (switchedToPatB) {
            return http.Response(
              json.encode(_labLedgerJson(
                cycleId: 'cycle_pat_b',
                ledgerVersion: 1,
                activeMarkers: {
                  'tsh': _markerJson(
                    observationId: 'obs_b_tsh',
                    markerKey: 'tsh',
                    displayName: 'TSH Patient B',
                    value: 1.9,
                    unit: 'mIU/L',
                  ),
                },
              )),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response(
            json.encode(_labLedgerJson(
              cycleId: 'cycle_pat_a',
              ledgerVersion: 2,
              activeMarkers: {
                'glucose': _markerJson(
                  observationId: 'obs_a_edited',
                  markerKey: 'glucose',
                  displayName: 'Glucose Patient A Edited',
                  value: 7.7,
                  unit: 'mmol/L',
                ),
              },
            )),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      authManager.setSessionForTesting(_buildSession('pat_edit_A'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
      await vault.initFuture;

      vault.updateLabLedgerSnapshot(LabLedgerStateResponse.fromJson(_labLedgerJson(
        cycleId: 'cycle_pat_a',
        ledgerVersion: 1,
        activeMarkers: {
          'glucose': _markerJson(
            observationId: 'obs_a_1',
            markerKey: 'glucose',
            displayName: 'Glucose',
            value: 5.0,
            unit: 'mmol/L',
          ),
        },
      )));

      await tester.pumpWidget(_buildAtlasHarness(
        apiClient: apiClient,
        authManager: authManager,
        vaultService: vault,
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('anamnesis_vault_fab')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('uploads_labs_folder_other')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('uploads_labs_pencil_glucose')));
      await tester.pumpAndSettle();

      await tester.enterText(find.byKey(const Key('uploads_labs_edit_value_glucose')), '7.7');
      await tester.tap(find.byKey(const Key('uploads_labs_edit_save_glucose')));
      await tester.pump();

      // Switch to Patient B while Patient A's manual edit request is still in-flight
      switchedToPatB = true;
      authManager.setSessionForTesting(_buildSession('pat_edit_B'), status: AuthSessionStatus.authenticated);
      await tester.pump(const Duration(milliseconds: 20));
      vault.updateLabLedgerSnapshot(
        LabLedgerStateResponse.fromJson(_labLedgerJson(
          cycleId: 'cycle_pat_b',
          ledgerVersion: 1,
          activeMarkers: {
            'tsh': _markerJson(
              observationId: 'obs_b_tsh',
              markerKey: 'tsh',
              displayName: 'TSH Patient B',
              value: 1.9,
              unit: 'mIU/L',
            ),
          },
        )),
        expectedPatientId: 'pat_edit_B',
      );

      // Now Patient A's late response completes
      editCompleter.complete(
        http.Response(
          json.encode({
            'cycle_id': 'cycle_pat_a',
            'status': 'processed',
            'change_type': 'meaningful_change',
            'ledger_version': 2,
            'mutations_applied': 1,
            'has_unreviewed_lab_changes': true,
            'summary': 'Applied',
          }),
          200,
          headers: {'content-type': 'application/json'},
        ),
      );
      await tester.pumpAndSettle();

      // Patient B's Vault MUST remain strictly isolated and untouched
      expect(vault.activePatientId, equals('pat_edit_B'));
      expect(vault.activeLabMarkers.containsKey('tsh'), isTrue);
      expect(vault.activeLabMarkers.containsKey('glucose'), isFalse);

      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });

    testWidgets('K, L, M: PDF & image picker validates formats, preserves queue on cancel/unsupported, sends PDF with application/pdf and images with image/*', (tester) async {
      final authStorage = InMemoryAuthTokenStorage();
      final vaultStorage = InMemoryVaultStorage();

      int uploadCalls = 0;
      String? capturedMultipartBody;

      final mockClient = MockClient((request) async {
        if (request.url.path == '/api/v1/client/cascade/intake/labs') {
          uploadCalls++;
          capturedMultipartBody = utf8.decode(request.bodyBytes, allowMalformed: true);
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_pdf_1',
              'status': 'processed',
              'ledger_version': 1,
              'extracted_count': 1,
              'requires_verification_count': 0,
              'document_metadata': {'page_count': 2},
              'markers': [],
              'confirmed_markers': [
                {
                  'original_name': 'Hemoglobin',
                  'marker_key': 'hemoglobin',
                  'raw_value': '142',
                  'numeric_value': 142.0,
                  'unit': 'g/L',
                  'sample_date': '2026-11-18',
                  'is_uncertain': false,
                  'is_critical_flag': false,
                  'requires_user_verification': false,
                  'is_recognition_ambiguous': false,
                }
              ],
              'unconfirmed_markers': [],
              'has_unreviewed_lab_changes': true,
              'privacy_notice': 'Processed safely',
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path == '/api/v1/client/labs/state') {
          return http.Response(
            json.encode(_labLedgerJson(
              cycleId: 'cycle_pdf_1',
              ledgerVersion: 1,
              activeMarkers: {
                'hemoglobin': _markerJson(
                  observationId: 'obs_hgb_1',
                  markerKey: 'hemoglobin',
                  displayName: 'Hemoglobin',
                  value: 142,
                  unit: 'g/L',
                  sampleDate: '2026-11-18',
                ),
              },
            )),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('Not Found', 404);
      });

      final apiClient = AegisApiClient(baseUrl: 'http://127.0.0.1:8080', client: mockClient);
      final authManager = AuthSessionManager(apiClient: apiClient, storage: authStorage);
      authManager.setSessionForTesting(_buildSession('pat_pdf'), status: AuthSessionStatus.authenticated);
      final vault = VaultService(storage: vaultStorage, authSessionManager: authManager);
      await vault.initFuture;

      // Unit check on LabUploadFileItem MIME & validation
      final pdfItem = LabUploadFileItem(filename: 'blood_panel.pdf', bytes: _validPdfBytes);
      expect(pdfItem.mimeType, equals('application/pdf'));
      expect(pdfItem.isPdf, isTrue);
      expect(LabUploadFileItem.isSupportedFormat('blood_panel.pdf', _validPdfBytes), isTrue);
      // Forged PDF without %PDF header is rejected
      expect(LabUploadFileItem.isSupportedFormat('fake.pdf', Uint8List.fromList([1, 2, 3, 4])), isFalse);
      // Images still supported with exact MIME types
      expect(LabUploadFileItem(filename: 'scan.jpg', bytes: _validJpegBytes).mimeType, equals('image/jpeg'));
      expect(LabUploadFileItem(filename: 'scan.png', bytes: _validPngBytes).mimeType, equals('image/png'));
      expect(LabUploadFileItem.isSupportedFormat('notes.txt', utf8.encode('hello')), isFalse);

      FilePickerResult? nextPickResult;

      await tester.pumpWidget(
        MultiProvider(
          providers: [
            Provider<AegisApiClient>.value(value: apiClient),
            ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
            ChangeNotifierProvider<VaultService>.value(value: vault),
          ],
          child: MaterialApp(
            home: UploadAnalysisScreen(
              apiClient: apiClient,
              authSessionManager: authManager,
              filePickerOverride: () async => nextPickResult,
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      // K & L: Pick a multi-file set containing both PDF and JPEG image
      nextPickResult = FilePickerResult([
        PlatformFile(name: 'lab_report.pdf', size: _validPdfBytes.length, bytes: _validPdfBytes),
        PlatformFile(name: 'page2.jpg', size: _validJpegBytes.length, bytes: _validJpegBytes),
      ]);
      await tester.tap(find.byKey(const Key('labs_file_picker_dropzone')));
      await tester.pumpAndSettle();

      // Simple file selection MUST NOT launch OCR automatically
      expect(uploadCalls, equals(0));
      expect(find.byKey(const Key('staged_file_chip_0')), findsOneWidget);
      expect(find.byKey(const Key('staged_file_chip_1')), findsOneWidget);
      expect(find.text('lab_report.pdf'), findsOneWidget);
      expect(find.text('page2.jpg'), findsOneWidget);

      // M1: User cancels picker (null) -> previously selected queue preserved untouched
      nextPickResult = null;
      await tester.tap(find.byKey(const Key('labs_add_more_files_btn')));
      await tester.pumpAndSettle();
      expect(find.text('lab_report.pdf'), findsOneWidget);
      expect(find.text('page2.jpg'), findsOneWidget);

      // M2: User picks unsupported format (.txt) -> error shown, existing queue preserved untouched
      nextPickResult = FilePickerResult([
        PlatformFile(name: 'notes.txt', size: 5, bytes: Uint8List.fromList(utf8.encode('hello'))),
      ]);
      await tester.tap(find.byKey(const Key('labs_add_more_files_btn')));
      await tester.pumpAndSettle();
      expect(find.textContaining('Unsupported format'), findsOneWidget);
      expect(find.text('lab_report.pdf'), findsOneWidget);
      expect(find.text('page2.jpg'), findsOneWidget);
      expect(uploadCalls, equals(0));

      // Now upload directly (C4-E.2 has no Confirm Upload dialog) -> verify PDF sent with application/pdf and JPEG with image/jpeg
      await tester.ensureVisible(find.byKey(const Key('labs_analyze_button')));
      await tester.tap(find.byKey(const Key('labs_analyze_button')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 1200));

      expect(uploadCalls, equals(1));
      expect(capturedMultipartBody, isNotNull);
      expect(capturedMultipartBody!, contains('filename="lab_report.pdf"'));
      expect(capturedMultipartBody!.toLowerCase(), contains('content-type: application/pdf'));
      expect(capturedMultipartBody!, contains('filename="page2.jpg"'));
      expect(capturedMultipartBody!.toLowerCase(), contains('content-type: image/jpeg'));
      expect(vault.activeLabMarkers['hemoglobin']?.value, equals(142));

      vault.dispose();
      authManager.dispose();
      apiClient.close();
    });
  });
}
