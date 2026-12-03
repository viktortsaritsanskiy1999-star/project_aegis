// ignore_for_file: depend_on_referenced_packages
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
import 'package:aegis_health/screens/aegis_consilium_screen.dart';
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
import 'package:aegis_health/services/vitals_monitor_service.dart';
import 'package:aegis_health/widgets/neo_cycle_confirmation_hud.dart';

class _InMemoryVaultStorage implements IVaultStorage {
  final Map<String, Map<String, dynamic>> _patientVaults = {};
  Map<String, dynamic> _guestDraft = {};
  Map<String, dynamic> _unauthedVault = {};

  @override
  Future<void> savePatientVault(String patientKey, Map<String, dynamic> data) async {
    _patientVaults[patientKey] =
        json.decode(json.encode(data)) as Map<String, dynamic>;
  }

  @override
  Future<Map<String, dynamic>> loadPatientVault(String patientKey) async {
    final stored = _patientVaults[patientKey];
    if (stored == null) return {};
    return json.decode(json.encode(stored)) as Map<String, dynamic>;
  }

  @override
  Future<void> clearPatientVault(String patientKey) async {
    _patientVaults.remove(patientKey);
  }

  @override
  Future<void> saveGuestDraft(Map<String, dynamic> data) async {
    _guestDraft = json.decode(json.encode(data)) as Map<String, dynamic>;
  }

  @override
  Future<Map<String, dynamic>> loadGuestDraft() async =>
      json.decode(json.encode(_guestDraft)) as Map<String, dynamic>;

  @override
  Future<void> clearGuestDraft() async {
    _guestDraft = {};
  }

  @override
  Future<void> saveUnauthenticatedVault(Map<String, dynamic> data) async {
    _unauthedVault = json.decode(json.encode(data)) as Map<String, dynamic>;
  }

  @override
  Future<Map<String, dynamic>> loadUnauthenticatedVault() async =>
      json.decode(json.encode(_unauthedVault)) as Map<String, dynamic>;

  @override
  Future<void> clearUnauthenticatedVault() async {
    _unauthedVault = {};
  }

  @override
  Future<bool> hasLegacyVault() async => false;

  @override
  Future<Map<String, dynamic>> loadLegacyVault() async => {};

  Future<void> clearLegacyVault() async {}
}

String _buildTestJwt({
  required String patientId,
  String deviceId = 'dev_c2c',
}) {
  final headerJson = json.encode({'alg': 'HS256', 'typ': 'JWT'});
  final payloadJson = json.encode({
    'sub': patientId,
    'patient_id': patientId,
    'did': deviceId,
    'type': 'access',
  });
  final h = base64Url.encode(utf8.encode(headerJson)).replaceAll('=', '');
  final p = base64Url.encode(utf8.encode(payloadJson)).replaceAll('=', '');
  const s = 'c2lnbmF0dXJlX2Zha2Vfc2VjcmV0X2FkZHM';
  return '$h.$p.$s';
}

AuthSession _buildSession(String patientId, {String deviceId = 'dev_c2c'}) {
  return AuthSession(
    accessToken: _buildTestJwt(patientId: patientId, deviceId: deviceId),
    refreshToken: 'ref_$patientId',
    expiresIn: 3600,
    expiresAt: DateTime.now().toUtc().add(const Duration(hours: 1)),
    refreshExpiresAt: DateTime.now().toUtc().add(const Duration(days: 30)),
    patientId: patientId,
    deviceId: deviceId,
    scope:
        'cascade:intake cascade:run cycle:read reports:read chat:read chat:write',
  );
}

AuthSessionManager _buildAuthManager({
  required AegisApiClient apiClient,
  String patientId = 'pat_c2c',
}) {
  final session = _buildSession(patientId);
  final storage = InMemoryAuthTokenStorage(initialSession: session);
  final auth = AuthSessionManager(apiClient: apiClient, storage: storage);
  auth.setSessionForTesting(session, status: AuthSessionStatus.authenticated);
  return auth;
}

Map<String, dynamic> _samplePrimaryConsiliumResponseJson({
  required String cycleId,
  bool isNeoReassessment = false,
  String summary = 'Primary consilium synthesis complete.',
}) {
  final now = DateTime.now().toUtc().toIso8601String();
  return {
    'cycle_id': cycleId,
    'status': isNeoReassessment ? 'prepared' : 'completed',
    'is_idempotent_replay': false,
    'is_neo_reassessment': isNeoReassessment,
    'reassessment_status': isNeoReassessment ? 'prepared' : null,
    'overall_report': {
      'report_id': 'rep_${cycleId}_overall',
      'cycle_id': cycleId,
      'model': 'gemini-3.1-pro-preview',
      'report_type': 'user_overall_report',
      'privacy_level': 'client_facing',
      'version': 1,
      'content': {
        'title': 'Overall Synthesis ($cycleId)',
        'summary': summary,
        'report_date': '2026-11-19',
        'highlights': ['Stable sinus rhythm'],
        'metrics': {'hr_upper': 140, 'hr_lower': 45},
      },
      'created_at': now,
    },
    'system_reports': {
      'cvs': {
        'report_id': 'rep_${cycleId}_cvs',
        'cycle_id': cycleId,
        'model': 'gemini-3-flash-preview',
        'report_type': 'system_user_report_cvs',
        'privacy_level': 'client_facing',
        'version': 1,
        'content': {
          'system_key': 'cvs',
          'title': 'Cardiovascular ($cycleId)',
          'summary': 'CVS summary for $cycleId',
        },
        'created_at': now,
      },
    },
  };
}

List<Map<String, dynamic>> _sampleClientReportsJson({
  required String cycleId,
  String summary = 'Recovered consilium synthesis.',
}) {
  final resp = _samplePrimaryConsiliumResponseJson(
    cycleId: cycleId,
    summary: summary,
  );
  return [
    resp['overall_report'] as Map<String, dynamic>,
    (resp['system_reports'] as Map<String, dynamic>)['cvs']
        as Map<String, dynamic>,
  ];
}

Map<String, dynamic> _completeAnamnesisMap({
  String gender = 'Male',
  dynamic age = 35,
  dynamic height = 180,
  dynamic weight = 78,
}) {
  return {
    'age_confirmation': 'Confirmed',
    'gender': gender,
    'age': age,
    'height': height,
    'weight': weight,
    'nicotine_status': 'Never',
    'alcohol_status': 'Never',
    'spec_factors': 'None',
    'sleep_quality': 'Normal',
    'diet_types': 'Balanced',
    'diet_habits': 'Regular',
    'gi_signals': 'None',
    'work_type': 'Office',
    'work_schedule': '5/2',
    'sport_level': 'Moderate',
    'chronic_diseases': 'None',
    'recent_illness': 'None',
    'critical_infections': 'No chronic infections (Negative)',
    'heredity_risks': 'Nothing serious',
    'medications': 'No',
  };
}

void _seedCompleteAnamnesis(VaultService vault, Map<String, dynamic> map) {
  map.forEach((key, value) {
    vault.saveAnamnesis(key, value);
  });
}

Future<void> _seedCompletedCycle1({
  required VaultService vault,
  required String patientId,
  String cycleId = 'cycle_c1',
}) async {
  _seedCompleteAnamnesis(vault, _completeAnamnesisMap());
  vault.saveAnamnesis('anamnesis_last_page', 16);
  vault.saveCuratorChatMessage({
    'sender': 'curator',
    'text': 'Cycle 1 Athena greeting',
  });
  vault.updateSmartWatchMetrics(
    systolic: 122,
    diastolic: 78,
    pulse: 68,
    spo2: 98,
    ecgSummary: 'Normal sinus rhythm 68 bpm',
  );
  vault.createWorkoutSession(
    sessionId: 'ws_c1_001',
    anomalyDetectedAt: DateTime.utc(2026, 11, 10, 8, 0),
    activityConfirmedAt: DateTime.utc(2026, 11, 10, 8, 1),
    baselinePulse: 68,
    peakPulse: 148,
    triggerReason: 'cardio_run',
  );
  vault.updateLabLedgerSnapshot(
    LabLedgerStateResponse(
      cycleId: cycleId,
      ledgerVersion: 3,
      lastEvaluatedLedgerVersion: 3,
      hasUnreviewedLabChanges: false,
      evaluationStatus: 'evaluated',
      evaluationNotice: 'OK',
      hasCriticalFlags: false,
      safetyNotice: 'None',
      activeMarkers: {
        'hemoglobin': const LabObservationEntry(
          observationId: 'obs_hb_1',
          markerKey: 'hemoglobin',
          displayName: 'Hemoglobin',
          value: '145',
          numericValue: 145,
          unit: 'g/L',
          sampleDate: '2026-11-01',
          referenceRange: LabReferenceRange(textRange: '130-160'),
          eventType: 'initial',
          isActive: true,
          isCriticalFlag: false,
          isUncertain: false,
          isRecognitionAmbiguous: false,
          recordedAt: '2026-11-01T10:00:00Z',
        ),
      },
      observationsHistory: const [],
    ),
  );
  vault.saveAthenaClinicalReport({
    'status': 'stable',
    'symptoms_mentioned': ['none'],
    'red_flags': 'none',
    'summary_for_master': 'Cycle 1 stable',
  });
  vault.getSystemContext('global')['athena_welcomed'] = true;
  await vault.markOnboardingTelemetryDone(cycleId: cycleId);
  await vault.markOnboardingLabsDone(cycleId: cycleId);
  await vault.recordClientReports(
    cycleId: cycleId,
    reports: _sampleClientReportsJson(
      cycleId: cycleId,
      summary: 'Cycle 1 Overall Report',
    ).map((m) => ClientModelReportResponse.fromJson(m)).toList(),
    expectedPatientId: patientId,
  );
}

Widget _buildFullApp({
  required Widget home,
  required AegisApiClient apiClient,
  required AuthSessionManager authManager,
  required VaultService vault,
  VitalsSyncQueue? syncQueue,
}) {
  final timeService = TimeService();
  final vitalsService = VitalsMonitorService(timeService, vault);
  return MultiProvider(
    providers: [
      ChangeNotifierProvider<VaultService>.value(value: vault),
      ChangeNotifierProvider<AuthSessionManager>.value(value: authManager),
      ChangeNotifierProvider<TimeService>.value(value: timeService),
      ChangeNotifierProvider<VitalsMonitorService>.value(value: vitalsService),
      ChangeNotifierProvider<HealthDataProvider>.value(
        value: HealthDataProvider(
          vaultService: vault,
          vitalsMonitorService: vitalsService,
        ),
      ),
      if (syncQueue != null)
        ChangeNotifierProvider<VitalsSyncQueue>.value(value: syncQueue),
      Provider<AegisApiClient>.value(value: apiClient),
    ],
    child: MaterialApp(home: home),
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() async {
    SharedPreferences.setMockInitialValues({});
    await VaultStorageService.clearVault();
  });

  // =========================================================================
  // SCENARIO P: Flutter vs Backend Canonical M1 SHA-256 Parity
  // =========================================================================
  group('C2-C Scenario P: Flutter vs Backend Canonical M1 SHA-256 Parity', () {
    test(
      'Exact SHA-256 parity with backend compute_canonical_m1_payload_hash across all 5 test vectors + VaultService.buildAnamnesisAnswers()',
      () async {
        // Vector 1: simple mandatory 17-card answers
        final v1Answers =
            AnamnesisQuestionnaireAnswers.fromMap(_completeAnamnesisMap());
        expect(
          VaultService.computeCanonicalM1AnswersHash(v1Answers.toJson()),
          equals(
            '2ab74e8903af38496ad07e4a8702d3b61619cf5696b630c76da17b7f3ca307ef',
          ),
        );

        // Vector 2: age/height/weight numeric normalization (180.0 -> 180, 78.5 preserved)
        // including realistic Flutter string input saved in VaultService -> buildAnamnesisAnswers()
        final v2Map = {
          ..._completeAnamnesisMap(),
          'age': 35,
          'height': 180.0,
          'weight': 78.5,
        };
        final v2Answers = AnamnesisQuestionnaireAnswers.fromMap(v2Map);
        expect(
          VaultService.computeCanonicalM1AnswersHash(v2Answers.toJson()),
          equals(
            '4a12cf10fd51b7062b570299483a3ea2b5b92763749534ad2c696ed6b36a5192',
          ),
        );

        final storage = _InMemoryVaultStorage();
        final vault = VaultService(storage: storage);
        await vault.initFuture;
        _seedCompleteAnamnesis(
          vault,
          {
            ..._completeAnamnesisMap(),
            'age': '35',
            'height': '180.0',
            'weight': '78.5',
          },
        );
        final builtFromVault = vault.buildAnamnesisAnswers();
        expect(builtFromVault, isNotNull);
        expect(
          VaultService.computeCanonicalM1AnswersHash(builtFromVault!.toJson()),
          equals(
            'a48cf44cc090bb06f210adbfeedbb12ee99a7f002657462e77a24c7ff3270473',
          ),
        );

        // Vector 3: explicit nulls, omitted fields, and whitespace padding
        final v3Map = {
          ..._completeAnamnesisMap(),
          'gender': '  Male  ',
          'nicotine_years': null,
          'alcohol_type': null,
          'onco_status': null,
          'user_text_sleep': null,
        };
        final v3Answers = AnamnesisQuestionnaireAnswers.fromMap(v3Map);
        expect(
          VaultService.computeCanonicalM1AnswersHash(v3Answers.toJson()),
          equals(
            '2ab74e8903af38496ad07e4a8702d3b61619cf5696b630c76da17b7f3ca307ef',
          ),
        );

        // Vector 4: rich nested Stage 2-5 structures (including en-dash UTF-8 & nested maps/lists)
        final v4Map = {
          ..._completeAnamnesisMap(),
          'gender': 'Female',
          'age': 31,
          'height': 168.0,
          'weight': 62.5,
          'age_confirmed_unusual': false,
          'pregnancy_status': 'Yes',
          'pregnancy_trimester': '1st trimester',
          'pregnancy_weeks': 12.0,
          'breastfeeding_status': 'No',
          'weight_change_status': 'Lost weight',
          'weight_change_amount': 4.5,
          'weight_change_intentional': 'Intentional',
          'nicotine_status': 'Former',
          'nicotine_products': [
            'Conventional cigarettes',
            'E-cigarettes / vape',
          ],
          'nicotine_product_tenure': {
            'Conventional cigarettes': '1–3 years',
            'E-cigarettes / vape': 'Less than 1 year',
          },
          'nicotine_quantities': {
            'cigarettes_per_day': 5,
            'vape_nicotine_type': 'Salt nicotine',
          },
          'nicotine_quit_when': '1–6 months ago',
          'alcohol_status': 'Occasionally',
          'alcohol_types': ['Wine', 'Beer'],
          'alcohol_volumes': {
            'Wine': '150 ml (glass)',
            'Beer': '0.5 L',
          },
          'sleep_duration': '7-8 hours',
          'sleep_symptoms': ['Difficulty falling asleep', 'Waking up at night'],
          'diet_staples': ['Vegetables', 'Fish'],
          'diet_food_frequencies': {'Sweets': '1-2 times/week'},
          'gi_symptoms': ['Bloating'],
          'gi_symptom_details': {
            'Bloating': {'frequency': 'Occasionally', 'duration': '1-3 months'},
          },
          'chronic_categories': ['Endocrine'],
          'chronic_condition_details': {
            'Endocrine': {
              'diagnosis': 'Subclinical hypothyroidism',
              'when': '2024',
              'current_status': 'In remission (if applicable)',
              'currently_bothers': "No, it doesn't currently bother me",
            },
          },
          'recent_events': ['Viral infection'],
          'recent_event_details': {
            'Viral infection': {
              'timeframe_code': '8_30_days',
              'recovery_status': 'Fully recovered',
              'details': 'Mild flu in autumn',
            },
          },
          'family_history_status': 'Yes',
          'family_history_relatives': ['Father', 'Mother'],
          'family_history_details': {
            'Father': {
              'conditions': ['Heart and vascular conditions'],
              'details': 'Hypertension after 55',
            },
            'Mother': {
              'conditions': ['Diabetes mellitus'],
              'relationship_detail': null,
              'details': 'Type 2',
            },
          },
          'medications_status': 'Yes',
          'medication_categories': ['Vitamins', 'Prescription medications'],
          'medication_details': {
            'Vitamins': {'names': 'Vitamin D3 2000 IU', 'course': 'Daily'},
            'Prescription medications': {'names': 'Levothyroxine 50mcg'},
          },
        };
        final v4Answers = AnamnesisQuestionnaireAnswers.fromMap(v4Map);
        expect(
          VaultService.computeCanonicalM1AnswersHash(v4Answers.toJson()),
          equals(
            'e4c99b7c6deba4d14fedb89f9e52ae0eeeb4f9c6611544775f2076844d062d5e',
          ),
        );

        // Vector 5: lists, booleans, and integral double normalization in nested maps
        final v5Map = {
          ..._completeAnamnesisMap(),
          'height': 175.0,
          'weight': 70.0,
          'height_confirmed_unusual': true,
          'weight_confirmed_unusual': false,
          'weight_change_status': 'Lost weight',
          'weight_change_amount': 3.0,
          'weight_change_intentional': 'Intentional',
          'activity_types': ['Running', 'Swimming', 'Strength training'],
          'nicotine_status': 'Occasional',
          'nicotine_products': ['E-cigarettes / vape'],
          'nicotine_product_tenure': {
            'E-cigarettes / vape': 'Less than 1 year',
          },
          'nicotine_current_frequency': '1–3 days a week',
          'nicotine_quantities': {'pods_per_week': 2, 'mg_strength': 20.0},
        };
        final v5Answers = AnamnesisQuestionnaireAnswers.fromMap(v5Map);
        expect(
          VaultService.computeCanonicalM1AnswersHash(v5Answers.toJson()),
          equals(
            '0fb23ee9119116a6b106e94335cf264eeada300af5d7f2a5d75e9d2ec6a2ede8',
          ),
        );

        // Verify M1 payload hash is strictly distinct from progressive draft hash
        final draftHash =
            VaultService.computeCanonicalDraftHash(v1Answers.toJson(), 16);
        expect(
          draftHash,
          isNot(
            equals(
              '2ab74e8903af38496ad07e4a8702d3b61619cf5696b630c76da17b7f3ca307ef',
            ),
          ),
        );
      },
    );
  });

  // =========================================================================
  // SCENARIOS B, C, E, O: VaultService Neo Draft Reset, History Preservation,
  // Idempotent Re-entry & Old Cycle 1 Rejection
  // =========================================================================
  group('C2-C Scenarios B, C, E, O: VaultService Neo Draft & Cycle Safety', () {
    test(
      'B & C. prepareForNeoReassessment resets draft sync metadata/working keys and preserves all Cycle 1 medical history',
      () async {
        final storage = _InMemoryVaultStorage();
        final putBodies = <Map<String, dynamic>>[];

        final mockClient = MockClient((request) async {
          if (request.method == 'PUT' &&
              request.url.path == '/api/v1/client/anamnesis/draft') {
            final body = json.decode(request.body) as Map<String, dynamic>;
            putBodies.add(body);
            return http.Response(
              json.encode({
                'exists': true,
                'draft_version': 1,
                'client_sequence': body['client_sequence'],
                'last_completed_card': body['last_completed_card'],
                'is_finalized': false,
                'answers': body['answers'],
                'payload_hash': body['payload_hash'],
                'updated_at_utc': DateTime.now().toUtc().toIso8601String(),
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockClient,
        );
        final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_b');
        final vault = VaultService(storage: storage, authSessionManager: auth);
        await vault.initFuture;
        await _seedCompletedCycle1(
          vault: vault,
          patientId: 'pat_b',
          cycleId: 'cycle_c1',
        );

        // Simulate Cycle 1 draft sync state (version 16, seq 16, card 16)
        await vault.reconcileServerAnamnesisDraft(
          AnamnesisDraftResponse(
            exists: true,
            draftVersion: 16,
            clientSequence: 16,
            lastCompletedCard: 16,
            isFinalized: false,
            answers: _completeAnamnesisMap(),
          ),
          expectedPatientId: 'pat_b',
        );

        // Parse StartNeoReassessmentResponse with draft_version: 0
        final startResp = StartNeoReassessmentResponse.fromJson({
          'patient_id': 'pat_b',
          'cycle_id': 'cycle_c2_neo',
          'previous_cycle_id': 'cycle_c1',
          'status': 'pending_reassessment',
          'reassessment_status': 'pending_reassessment',
          'is_pending_reassessment': true,
          'draft_version': 0,
          'created_at_utc': '2026-11-19T10:00:00Z',
          'message': 'Provisioned',
        });
        expect(startResp.draftVersion, equals(0));

        final ok = await vault.prepareForNeoReassessment(
          newCycleId: startResp.cycleId,
          previousCycleId: startResp.previousCycleId,
          serverDraftVersion: startResp.draftVersion,
          expectedPatientId: 'pat_b',
        );
        expect(ok, isTrue);

        // Scenario B assertions: complete working/draft reset
        expect(vault.isNeoReassessment, isTrue);
        expect(vault.consiliumCycleId, equals('cycle_c2_neo'));
        expect(vault.neoPreviousCycleId, equals('cycle_c1'));
        expect(vault.isConsiliumCompleted, isFalse);
        expect(vault.anamnesisSyncStatus, equals(AnamnesisSyncStatus.idle));
        expect(vault.anamnesisCycleId, isNull);
        expect(vault.draftServerVersion, equals(0));
        expect(vault.draftClientSequence, equals(0));
        expect(vault.draftConfirmedCard, equals(0));
        expect(vault.hasDraftSyncConflict, isFalse);
        expect(vault.hasPendingAnamnesisDraftSync, isFalse);

        final global = vault.getSystemContext('global');
        expect(global['age_confirmation'], equals('Confirmed'));
        expect(global['anamnesis_last_page'], equals(1));
        expect(global['gender'], isNull);
        expect(global['age'], isNull);
        expect(global['chronic_diseases'], isNull);
        expect(global['onboarding_telemetry_cycle_id'], isNull);
        expect(global['onboarding_telemetry_status'], isNull);
        expect(global['onboarding_labs_cycle_id'], isNull);
        expect(global['onboarding_labs_status'], isNull);
        expect(global['athena_welcomed'], isNull);
        expect(vault.isOnboardingTelemetryDoneForCycle('cycle_c2_neo'), isFalse);
        expect(vault.isOnboardingLabsDoneForCycle('cycle_c2_neo'), isFalse);

        // Verify saving card 1 in Neo sends expected_version=0, client_sequence=1 cleanly
        vault.saveAnamnesis('gender', 'Female');
        vault.saveAnamnesis('age', '36');
        await vault.enqueueConfirmedAnamnesisDraftSync(
          completedCard: 1,
          apiClient: apiClient,
          authSessionManager: auth,
        );
        await vault.flushPendingAnamnesisDraftSync(
          apiClient: apiClient,
          authSessionManager: auth,
        );
        expect(putBodies.length, equals(1));
        expect(putBodies.first['expected_version'], equals(0));
        expect(putBodies.first['client_sequence'], equals(1));
        expect(putBodies.first['last_completed_card'], equals(1));
        expect(vault.draftServerVersion, equals(1));
        expect(vault.hasDraftSyncConflict, isFalse);

        // Scenario C assertions: Cycle 1 history, labs, ECG, vitals, workouts, thresholds preserved
        expect(vault.activePatientId, equals('pat_b'));
        expect(vault.consiliumHistory.containsKey('cycle_c1'), isTrue);
        expect(
          vault.archivedChatHistoryByCycle['cycle_c1']?.first['text'],
          equals('Cycle 1 Athena greeting'),
        );
        expect(vault.getCuratorChatHistory(), isEmpty);
        expect(vault.cachedLabLedgerState?.ledgerVersion, equals(3));
        expect(vault.activeLabMarkers.containsKey('hemoglobin'), isTrue);
        expect(global['shared_labs_shelf'], isNotNull);
        expect(global['lab_ledger_snapshot'], isNotNull);
        expect(global['vitals_thresholds'], isNotNull);
        expect(global['latest_clinical_report'], isNotNull);
        expect(vault.ecgSummary, equals('Normal sinus rhythm 68 bpm'));
        expect(vault.systolic, equals(122));
        expect(vault.diastolic, equals(78));
        expect(vault.pulse, equals(68));
        expect(vault.spo2, equals(98));
        expect(vault.getWorkoutSessions().length, equals(1));
      },
    );

    test(
      'E. Repeated prepareForNeoReassessment for same active Neo cycle preserves partial draft and active pending M1',
      () async {
        final storage = _InMemoryVaultStorage();
        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
            throw TimeoutException('Simulated M1 timeout in Cycle 2');
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_e',
                'device_id': 'dev_c2c',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_c2_neo',
                'has_preparatory_anamnesis': false,
                'is_primary_consilium_completed': false,
                'is_neo_reassessment': true,
                'reassessment_status': 'pending_reassessment',
                'is_m1_in_flight': true,
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('Not Found', 404);
        });
        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockClient,
        );
        final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_e');
        final vault = VaultService(storage: storage, authSessionManager: auth);
        await vault.initFuture;
        await _seedCompletedCycle1(
          vault: vault,
          patientId: 'pat_e',
          cycleId: 'cycle_c1',
        );

        // First transition to Neo Cycle 2
        await vault.prepareForNeoReassessment(
          newCycleId: 'cycle_c2_neo',
          previousCycleId: 'cycle_c1',
          serverDraftVersion: 0,
          expectedPatientId: 'pat_e',
        );

        // Fill cards 1..3 in Cycle 2
        vault.saveAnamnesis('gender', 'Female');
        vault.saveAnamnesis('age', '41');
        vault.saveAnamnesis('height', '170');
        vault.saveAnamnesis('weight', '65');
        vault.saveAnamnesis('anamnesis_last_page', 4);

        // Re-call prepareForNeoReassessment for the SAME cycle_c2_neo
        final ok1 = await vault.prepareForNeoReassessment(
          newCycleId: 'cycle_c2_neo',
          previousCycleId: 'cycle_c1',
          serverDraftVersion: 0,
          expectedPatientId: 'pat_e',
        );
        expect(ok1, isTrue);

        // Partial Neo draft MUST be completely intact
        final global = vault.getSystemContext('global');
        expect(global['gender'], equals('Female'));
        expect(global['age'], equals('41'));
        expect(global['height'], equals('170'));
        expect(global['weight'], equals('65'));
        expect(global['anamnesis_last_page'], equals(4));

        // Now complete all cards and create an active pending M1 for cycle_c2_neo
        _seedCompleteAnamnesis(
          vault,
          _completeAnamnesisMap(gender: 'Female', age: 41, height: 170, weight: 65),
        );
        await vault.syncAnamnesisToServer(
          apiClient: apiClient,
          authSessionManager: auth,
          pollDelayOverride: Duration.zero,
          maxStatusPollsOverride: 1,
        );
        expect(vault.hasPendingM1Submission, isTrue);
        final savedKey = vault.pendingM1IdempotencyKey;
        expect(savedKey, isNotNull);

        // Re-call prepareForNeoReassessment for same cycle_c2_neo -> pending M1 MUST survive!
        await vault.prepareForNeoReassessment(
          newCycleId: 'cycle_c2_neo',
          previousCycleId: 'cycle_c1',
          serverDraftVersion: 2,
          expectedPatientId: 'pat_e',
        );
        expect(vault.hasPendingM1Submission, isTrue);
        expect(vault.pendingM1IdempotencyKey, equals(savedKey));
      },
    );

    test(
      'O. Old Cycle 1 completed M1 is strictly rejected as Cycle 2 M1',
      () async {
        final storage = _InMemoryVaultStorage();
        final vault = VaultService(storage: storage);
        await vault.initFuture;
        await vault.setActivePatientId('pat_o');
        await _seedCompletedCycle1(
          vault: vault,
          patientId: 'pat_o',
          cycleId: 'cycle_c1',
        );

        await vault.prepareForNeoReassessment(
          newCycleId: 'cycle_c2_neo',
          previousCycleId: 'cycle_c1',
          serverDraftVersion: 0,
          expectedPatientId: 'pat_o',
        );

        // Stale server status still reporting Cycle 1 M1 completed
        final staleCycle1Status = ClientCascadeStatusResponse.fromJson({
          'patient_id': 'pat_o',
          'device_id': 'dev_c2c',
          'has_active_cycle': true,
          'active_cycle_id': 'cycle_c1',
          'has_preparatory_anamnesis': true,
          'is_primary_consilium_completed': true,
          'is_neo_reassessment': false,
        });

        final accepted = await vault.syncOnboardingStateFromServerStatus(
          staleCycle1Status,
          expectedPatientId: 'pat_o',
        );
        expect(accepted, isFalse);
        expect(vault.isAnamnesisSynced, isFalse);
        expect(vault.anamnesisCycleId, isNull);
        expect(vault.consiliumCycleId, equals('cycle_c2_neo'));
      },
    );
  });

  // =========================================================================
  // SCENARIOS A, D, F, N: RootGate Navigation, Rapid Tap Guard & Cold Restart
  // =========================================================================
  group('C2-C Scenarios A, D, F, N: RootGate Lifecycle & Navigation Safety', () {
    testWidgets(
      'A & F. Initial completed cycle -> Start Neo -> Card 1 while preserving existing RootGateScreen (even above a lower route, no duplicate RootGateScreen)',
      (tester) async {
        int startNeoCalls = 0;
        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/cycles/start-neo-reassessment') {
            startNeoCalls++;
            return http.Response(
              json.encode({
                'patient_id': 'pat_af',
                'cycle_id': 'cycle_c2_neo',
                'previous_cycle_id': 'cycle_c1',
                'status': 'pending_reassessment',
                'reassessment_status': 'pending_reassessment',
                'is_pending_reassessment': true,
                'draft_version': 0,
                'created_at_utc': '2026-11-19T10:00:00Z',
                'message': 'Neo started',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_af',
                'device_id': 'dev_c2c',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_c1',
                'active_cycle_status': 'active',
                'has_preparatory_anamnesis': true,
                'is_primary_consilium_completed': true,
                'is_neo_reassessment': false,
                'has_active_referral': true,
                'referral_status': {
                  'has_active_referral': true,
                  'status': 'document_ready',
                  'document_generation_state': 'ready',
                  'document_report_id': 'doc_af_1',
                  'urgency': 'priority',
                  'target_specialties': ['Cardiology'],
                },
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/referral/documents') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_af',
                'total_count': 1,
                'documents': [
                  {
                    'report_id': 'doc_af_1',
                    'cycle_id': 'cycle_c1',
                    'referral_id': 'ref_af_1',
                    'created_at_utc': '2026-11-19T09:00:00Z',
                    'report_date': '2026-11-19',
                    'title': 'AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR',
                    'available_formats': ['pdf', 'docx', 'md'],
                    'summary': 'Specialist summary.',
                    'urgency': 'priority',
                    'target_specialties': ['Cardiology'],
                    'cycle_status': 'active',
                    'document_version': 1,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/reports/client') {
            return http.Response(
              json.encode(_sampleClientReportsJson(cycleId: 'cycle_c1')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockClient,
        );
        final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_af');
        final storage = _InMemoryVaultStorage();
        final vault = VaultService(storage: storage, authSessionManager: auth);
        await vault.initFuture;
        await _seedCompletedCycle1(
          vault: vault,
          patientId: 'pat_af',
          cycleId: 'cycle_c1',
        );

        // Push RootGateScreen ABOVE a base placeholder route to prove we NEVER
        // blindly pop to route.isFirst and NEVER destroy/duplicate RootGateScreen.
        final navKey = GlobalKey<NavigatorState>();
        final timeService = TimeService();
        final vitalsService = VitalsMonitorService(timeService, vault);

        await tester.pumpWidget(
          MultiProvider(
            providers: [
              ChangeNotifierProvider<VaultService>.value(value: vault),
              ChangeNotifierProvider<AuthSessionManager>.value(value: auth),
              ChangeNotifierProvider<TimeService>.value(value: timeService),
              ChangeNotifierProvider<VitalsMonitorService>.value(
                value: vitalsService,
              ),
              ChangeNotifierProvider<HealthDataProvider>.value(
                value: HealthDataProvider(
                  vaultService: vault,
                  vitalsMonitorService: vitalsService,
                ),
              ),
              Provider<AegisApiClient>.value(value: apiClient),
            ],
            child: MaterialApp(
              navigatorKey: navKey,
              home: const Scaffold(
                key: Key('lower_base_route'),
                body: Text('Lower Route'),
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();

        navKey.currentState!.push(
          MaterialPageRoute(
            builder: (_) => const RootGateScreen(key: Key('single_root_gate')),
          ),
        );
        await tester.pumpAndSettle();

        // Capture exact RootGateScreen Element instance before Start Neo
        expect(find.byType(RootGateScreen), findsOneWidget);
        expect(find.byType(AtlasScreen), findsOneWidget);
        final Element rootGateElementBefore =
            tester.element(find.byType(RootGateScreen));

        // Open Start New Cycle? modal from Dashboard floating NEO capsule
        final capsule = find.byKey(const Key('dashboard_neo_floating_capsule'));
        expect(capsule, findsOneWidget);
        await tester.tap(capsule);
        await tester.pumpAndSettle();
        expect(find.byType(NeoCycleConfirmationHud), findsOneWidget);

        // Tap START NEW CYCLE
        await tester.tap(find.byKey(const Key('neo_confirmation_start_btn')));
        await tester.pumpAndSettle();

        expect(startNeoCalls, equals(1));
        expect(vault.isNeoReassessment, isTrue);
        expect(vault.consiliumCycleId, equals('cycle_c2_neo'));

        // Scenario F: EXACT SAME RootGateScreen element remains mounted (no destroy, no duplicate, no pop to lower route!)
        expect(find.byKey(const Key('lower_base_route')), findsNothing);
        expect(find.byType(RootGateScreen), findsOneWidget);
        final Element rootGateElementAfter =
            tester.element(find.byType(RootGateScreen));
        expect(identical(rootGateElementBefore, rootGateElementAfter), isTrue);

        // Scenario A: RootGateScreen now renders AnamnesisScreen at Card 1 with managedByRootGate: true
        expect(find.byType(AnamnesisScreen), findsOneWidget);
        final anamnesisWidget =
            tester.widget<AnamnesisScreen>(find.byType(AnamnesisScreen));
        expect(anamnesisWidget.managedByRootGate, isTrue);
        expect(anamnesisWidget.initialPage, equals(1));
      },
    );

    testWidgets(
      'D. 10 rapid taps on Start Neo create exactly 1 dialog and 1 startNeoReassessment request',
      (tester) async {
        int startNeoCalls = 0;
        final completer = Completer<http.Response>();

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/cycles/start-neo-reassessment') {
            startNeoCalls++;
            return completer.future;
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_d',
                'device_id': 'dev_c2c',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_c1',
                'active_cycle_status': 'active',
                'has_preparatory_anamnesis': true,
                'is_primary_consilium_completed': true,
                'is_neo_reassessment': false,
                'has_active_referral': true,
                'referral_status': {
                  'has_active_referral': true,
                  'status': 'document_ready',
                  'document_generation_state': 'ready',
                  'document_report_id': 'doc_d_1',
                  'urgency': 'priority',
                  'target_specialties': ['Cardiology'],
                },
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/referral/documents') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_d',
                'total_count': 1,
                'documents': [
                  {
                    'report_id': 'doc_d_1',
                    'cycle_id': 'cycle_c1',
                    'referral_id': 'ref_d_1',
                    'created_at_utc': '2026-11-19T09:00:00Z',
                    'report_date': '2026-11-19',
                    'title': 'AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR',
                    'available_formats': ['pdf', 'docx', 'md'],
                    'summary': 'Specialist summary.',
                    'urgency': 'priority',
                    'target_specialties': ['Cardiology'],
                    'cycle_status': 'active',
                    'document_version': 1,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response(
            json.encode({'reports': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockClient,
        );
        final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_d');
        final storage = _InMemoryVaultStorage();
        final vault = VaultService(storage: storage, authSessionManager: auth);
        await vault.initFuture;
        await _seedCompletedCycle1(
          vault: vault,
          patientId: 'pat_d',
          cycleId: 'cycle_c1',
        );
        final prefs = await SharedPreferences.getInstance();
        final neoStore = NeoCycleUiStateStore(prefs: prefs);
        await neoStore.load();

        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(tester.view.resetPhysicalSize);

        await tester.pumpWidget(
          _buildFullApp(
            home: AtlasScreen(
              debugToolsEnabledOverride: false,
              customNeoUiStateStore: neoStore,
            ),
            apiClient: apiClient,
            authManager: auth,
            vault: vault,
          ),
        );
        await tester.pumpAndSettle();

        // 10 rapid taps on floating NEO capsule before pumping settle
        final btn = find.byKey(const Key('dashboard_neo_floating_capsule'));
        expect(btn, findsOneWidget);
        for (int i = 0; i < 10; i++) {
          await tester.tap(btn, warnIfMissed: false);
        }
        await tester.pumpAndSettle();

        // Exactly 1 confirmation HUD is open
        expect(find.byType(NeoCycleConfirmationHud), findsOneWidget);

        // Rapid duplicate taps on START NEW CYCLE button
        final continueBtn = find.byKey(const Key('neo_confirmation_start_btn'));
        for (int i = 0; i < 5; i++) {
          await tester.tap(continueBtn, warnIfMissed: false);
        }
        await tester.pump();

        expect(startNeoCalls, equals(1));

        // Complete server response cleanly
        completer.complete(
          http.Response(
            json.encode({
              'patient_id': 'pat_d',
              'cycle_id': 'cycle_c2_rapid',
              'previous_cycle_id': 'cycle_c1',
              'status': 'pending_reassessment',
              'reassessment_status': 'pending_reassessment',
              'is_pending_reassessment': true,
              'draft_version': 0,
              'created_at_utc': '2026-11-19T10:00:00Z',
              'message': 'OK',
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await tester.pumpAndSettle();
        expect(startNeoCalls, equals(1));
        expect(vault.consiliumCycleId, equals('cycle_c2_rapid'));
      },
    );

    testWidgets(
      'N. App cold restart during Neo restores right cycleId, draft_version, card and raises zero false draft conflicts',
      (tester) async {
        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_n',
                'device_id': 'dev_c2c',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_c2_restart',
                'has_preparatory_anamnesis': false,
                'is_primary_consilium_completed': false,
                'is_neo_reassessment': true,
                'reassessment_status': 'pending_reassessment',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/anamnesis/draft') {
            return http.Response(
              json.encode({
                'exists': true,
                'draft_version': 3,
                'client_sequence': 3,
                'last_completed_card': 3,
                'is_finalized': false,
                'answers': {
                  'gender': 'Male',
                  'age': '39',
                  'height': '182',
                  'weight': '80',
                },
                'updated_at_utc': '2026-11-19T10:15:00Z',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response('{}', 200);
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockClient,
        );
        final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_n');
        final storage = _InMemoryVaultStorage();

        // Simulate fresh cold start where local Vault was just transitioned to Neo
        // (age_confirmation='Confirmed', draftClientSequence=0) before app restart
        final vault = VaultService(storage: storage, authSessionManager: auth);
        await vault.initFuture;
        await vault.prepareForNeoReassessment(
          newCycleId: 'cycle_c2_restart',
          previousCycleId: 'cycle_c1',
          serverDraftVersion: 0,
          expectedPatientId: 'pat_n',
        );

        // Cold-restart VaultService instance from persisted storage
        final restartedVault =
            VaultService(storage: storage, authSessionManager: auth);
        await restartedVault.initFuture;

        await tester.pumpWidget(
          _buildFullApp(
            home: const RootGateScreen(),
            apiClient: apiClient,
            authManager: auth,
            vault: restartedVault,
          ),
        );
        await tester.pumpAndSettle();

        expect(restartedVault.isNeoReassessment, isTrue);
        expect(restartedVault.consiliumCycleId, equals('cycle_c2_restart'));
        expect(restartedVault.draftServerVersion, equals(3));
        expect(restartedVault.draftConfirmedCard, equals(3));
        expect(restartedVault.hasDraftSyncConflict, isFalse);
        expect(restartedVault.getSystemContext('global')['gender'], equals('Male'));
        expect(
          restartedVault.getSystemContext('global')['age_confirmation'],
          equals('Confirmed'),
        );

        // RootGateScreen opens AnamnesisScreen on Card 4 (lastCompletedCard + 1)
        expect(find.byType(AnamnesisScreen), findsOneWidget);
        final screen =
            tester.widget<AnamnesisScreen>(find.byType(AnamnesisScreen));
        expect(screen.initialPage, equals(4));
        expect(screen.managedByRootGate, isTrue);
      },
    );
  });

  // =========================================================================
  // SCENARIOS G, H, I, J, K, L: AtlasScreen & AegisConsiliumScreen Two-Phase
  // Neo Activation, Quality Gate Rejection, Timeout Recovery & Unified Key
  // =========================================================================
  group(
    'C2-C Scenarios G, H, I, J, K, L: Two-Phase Neo Activation & Unified Key',
    () {
      testWidgets(
        'G. AtlasScreen: Neo prepared -> activates directly without calling run-primary, sets needsNeoWelcome after persistence',
        (tester) async {
          int runPrimaryCalls = 0;
          int activateNeoCalls = 0;
          String? activateKey;

          final mockClient = MockClient((request) async {
            if (request.url.path == '/api/v1/client/cascade/status') {
              return http.Response(
                json.encode({
                  'patient_id': 'pat_g',
                  'device_id': 'dev_c2c',
                  'has_active_cycle': true,
                  'active_cycle_id': 'cycle_neo_g',
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': true,
                  'reassessment_status': 'prepared',
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path == '/api/v1/client/cascade/run-primary') {
              runPrimaryCalls++;
              return http.Response('Should not be called', 500);
            }
            if (request.url.path == '/api/v1/client/cascade/activate-neo') {
              activateNeoCalls++;
              activateKey = request.headers['Idempotency-Key'];
              return http.Response(
                json.encode({
                  'success': true,
                  'cycle_id': 'cycle_neo_g',
                  'status': 'active',
                  'activated_at_utc': '2026-11-19T10:30:00Z',
                  'strategy_version': 2,
                  'schedule_anchor_t0_utc': '2026-11-19T10:30:00Z',
                  'next_weekly_consilium_due_utc': '2026-11-26T10:30:00Z',
                  'post_primary_init_enqueued': true,
                  'is_idempotent_replay': false,
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path == '/api/v1/reports/client') {
              return http.Response(
                json.encode(_sampleClientReportsJson(cycleId: 'cycle_neo_g')),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response('{}', 200);
          });

          final apiClient = AegisApiClient(
            baseUrl: 'http://127.0.0.1:8080',
            client: mockClient,
          );
          final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_g');
          final storage = _InMemoryVaultStorage();
          final vault = VaultService(storage: storage, authSessionManager: auth);
          await vault.initFuture;
          await vault.prepareForNeoReassessment(
            newCycleId: 'cycle_neo_g',
            previousCycleId: 'cycle_c1',
            expectedPatientId: 'pat_g',
          );

          await tester.pumpWidget(
            _buildFullApp(
              home: AegisConsiliumScreen(
                apiClient: apiClient,
                authSessionManager: auth,
                vaultService: vault,
                managedByRootGate: true,
              ),
              apiClient: apiClient,
              authManager: auth,
              vault: vault,
            ),
          );
          await tester.pumpAndSettle();

          if (find.byKey(const Key('run_consilium_btn')).evaluate().isNotEmpty) {
            await tester.tap(find.byKey(const Key('run_consilium_btn')));
            await tester.pumpAndSettle();
          }

          expect(runPrimaryCalls, equals(0));
          expect(activateNeoCalls, equals(1));
          expect(activateKey, equals('neo_act_cycle_neo_g'));
          expect(vault.isConsiliumCompleted, isTrue);
          expect(vault.consiliumCycleId, equals('cycle_neo_g'));
          expect(vault.needsNeoWelcome, isTrue);
        },
      );

      testWidgets(
        'H & K. AtlasScreen & AegisConsiliumScreen: Neo not prepared -> run-primary (unified key run_primary_<cycleId>) -> prepared -> activate-neo',
        (tester) async {
          bool isPreparedOnServer = false;
          final runPrimaryKeys = <String?>[];
          int activateNeoCalls = 0;

          final mockClient = MockClient((request) async {
            if (request.url.path == '/api/v1/client/cascade/status') {
              return http.Response(
                json.encode({
                  'patient_id': 'pat_hk',
                  'device_id': 'dev_c2c',
                  'has_active_cycle': true,
                  'active_cycle_id': 'cycle_neo_hk',
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': true,
                  'reassessment_status':
                      isPreparedOnServer ? 'prepared' : 'pending_reassessment',
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path == '/api/v1/client/cascade/run-primary') {
              runPrimaryKeys.add(request.headers['Idempotency-Key']);
              isPreparedOnServer = true;
              return http.Response(
                json.encode(
                  _samplePrimaryConsiliumResponseJson(
                    cycleId: 'cycle_neo_hk',
                    isNeoReassessment: true,
                  ),
                ),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path == '/api/v1/client/cascade/activate-neo') {
              activateNeoCalls++;
              return http.Response(
                json.encode({
                  'success': true,
                  'cycle_id': 'cycle_neo_hk',
                  'status': 'active',
                  'activated_at_utc': '2026-11-19T10:35:00Z',
                  'strategy_version': 2,
                  'schedule_anchor_t0_utc': '2026-11-19T10:35:00Z',
                  'next_weekly_consilium_due_utc': '2026-11-26T10:35:00Z',
                  'post_primary_init_enqueued': true,
                  'is_idempotent_replay': false,
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response('{}', 200);
          });

          // 1. Test AtlasScreen path
          final apiClient1 = AegisApiClient(
            baseUrl: 'http://127.0.0.1:8080',
            client: mockClient,
          );
          final auth1 =
              _buildAuthManager(apiClient: apiClient1, patientId: 'pat_hk');
          final vault1 = VaultService(
            storage: _InMemoryVaultStorage(),
            authSessionManager: auth1,
          );
          await vault1.initFuture;
          await vault1.prepareForNeoReassessment(
            newCycleId: 'cycle_neo_hk',
            previousCycleId: 'cycle_c1',
            expectedPatientId: 'pat_hk',
          );

          await tester.pumpWidget(
            _buildFullApp(
              home: AegisConsiliumScreen(
                key: const ValueKey('hk_1'),
                apiClient: apiClient1,
                authSessionManager: auth1,
                vaultService: vault1,
                managedByRootGate: true,
              ),
              apiClient: apiClient1,
              authManager: auth1,
              vault: vault1,
            ),
          );
          await tester.pumpAndSettle();

          if (find.byKey(const Key('run_consilium_btn')).evaluate().isNotEmpty) {
            await tester.tap(find.byKey(const Key('run_consilium_btn')));
            await tester.pumpAndSettle();
          }

          expect(runPrimaryKeys.length, equals(1));
          expect(runPrimaryKeys.first, equals('run_primary_cycle_neo_hk'));
          expect(activateNeoCalls, equals(1));
          expect(vault1.isConsiliumCompleted, isTrue);
          expect(vault1.needsNeoWelcome, isTrue);

          // 2. Test AegisConsiliumScreen path uses IDENTICAL unified key `run_primary_<cycleId>`
          isPreparedOnServer = false;
          final apiClient2 = AegisApiClient(
            baseUrl: 'http://127.0.0.1:8080',
            client: mockClient,
          );
          final auth2 =
              _buildAuthManager(apiClient: apiClient2, patientId: 'pat_hk');
          final vault2 = VaultService(
            storage: _InMemoryVaultStorage(),
            authSessionManager: auth2,
          );
          await vault2.initFuture;
          await vault2.prepareForNeoReassessment(
            newCycleId: 'cycle_neo_hk',
            previousCycleId: 'cycle_c1',
            expectedPatientId: 'pat_hk',
          );

          await tester.pumpWidget(
            _buildFullApp(
              home: AegisConsiliumScreen(
                key: const ValueKey('hk_2'),
                apiClient: apiClient2,
                authSessionManager: auth2,
                vaultService: vault2,
                managedByRootGate: true,
              ),
              apiClient: apiClient2,
              authManager: auth2,
              vault: vault2,
            ),
          );
          await tester.pumpAndSettle();

          if (find.byKey(const Key('run_consilium_btn')).evaluate().isNotEmpty) {
            await tester.tap(find.byKey(const Key('run_consilium_btn')));
            await tester.pumpAndSettle();
          }

          expect(runPrimaryKeys.length, equals(2));
          expect(runPrimaryKeys[0], equals('run_primary_cycle_neo_hk'));
          expect(runPrimaryKeys[1], equals('run_primary_cycle_neo_hk'));
          expect(
            runPrimaryKeys.any((k) => k != null && k.contains('atlas_primary_')),
            isFalse,
          );
          expect(activateNeoCalls, equals(2));
          expect(vault2.isConsiliumCompleted, isTrue);
          expect(vault2.needsNeoWelcome, isTrue);
        },
      );

      testWidgets(
        'I. Quality Gate rejected (HTTP 422) AND non-prepared status -> Neo is NEVER activated',
        (tester) async {
          int activateNeoCalls = 0;
          bool rejectWith422 = true;

          final mockClient = MockClient((request) async {
            if (request.url.path == '/api/v1/client/cascade/status') {
              return http.Response(
                json.encode({
                  'patient_id': 'pat_i',
                  'device_id': 'dev_c2c',
                  'has_active_cycle': true,
                  'active_cycle_id': 'cycle_neo_i',
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': true,
                  'reassessment_status':
                      rejectWith422 ? 'pending_reassessment' : 'incomplete',
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path == '/api/v1/client/cascade/run-primary') {
              if (rejectWith422) {
                return http.Response(
                  json.encode({
                    'detail': 'Quality Gate rejected Neo consilium synthesis',
                  }),
                  422,
                  headers: {'content-type': 'application/json'},
                );
              }
              return http.Response(
                json.encode(
                  _samplePrimaryConsiliumResponseJson(
                    cycleId: 'cycle_neo_i',
                    isNeoReassessment: true,
                  ),
                ),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path == '/api/v1/client/cascade/activate-neo') {
              activateNeoCalls++;
              return http.Response('{}', 200);
            }
            return http.Response('{}', 200);
          });

          final apiClient = AegisApiClient(
            baseUrl: 'http://127.0.0.1:8080',
            client: mockClient,
          );
          final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_i');
          final vault = VaultService(
            storage: _InMemoryVaultStorage(),
            authSessionManager: auth,
          );
          await vault.initFuture;
          await vault.prepareForNeoReassessment(
            newCycleId: 'cycle_neo_i',
            previousCycleId: 'cycle_c1',
            expectedPatientId: 'pat_i',
          );

          await tester.pumpWidget(
            _buildFullApp(
              home: AegisConsiliumScreen(
                apiClient: apiClient,
                authSessionManager: auth,
                vaultService: vault,
                managedByRootGate: true,
              ),
              apiClient: apiClient,
              authManager: auth,
              vault: vault,
            ),
          );
          await tester.pumpAndSettle();

          // Part 1: HTTP 422 Quality Gate rejection
          await tester.tap(find.byKey(const Key('run_consilium_btn')));
          await tester.pumpAndSettle();

          expect(activateNeoCalls, equals(0));
          expect(vault.isConsiliumCompleted, isFalse);
          expect(vault.needsNeoWelcome, isFalse);

          // Part 2: run-primary returned 200, but post-run status is 'incomplete' (not 'prepared')
          rejectWith422 = false;
          final retryBtn = find.byKey(const Key('retry_consilium_btn'));
          if (retryBtn.evaluate().isNotEmpty) {
            await tester.tap(retryBtn);
          } else {
            await tester.tap(find.byKey(const Key('run_consilium_btn')));
          }
          await tester.pumpAndSettle();

          expect(activateNeoCalls, equals(0));
          expect(vault.isConsiliumCompleted, isFalse);
          expect(vault.needsNeoWelcome, isFalse);
        },
      );

      testWidgets(
        'J. Timeout during Neo activation safely recovers via GET /status + idempotent activate-neo without re-running run-primary',
        (tester) async {
          int runPrimaryCalls = 0;
          int activateNeoCalls = 0;
          final activateKeys = <String?>[];

          final mockClient = MockClient((request) async {
            if (request.url.path == '/api/v1/client/cascade/status') {
              return http.Response(
                json.encode({
                  'patient_id': 'pat_j',
                  'device_id': 'dev_c2c',
                  'has_active_cycle': true,
                  'active_cycle_id': 'cycle_neo_j',
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': true,
                  'reassessment_status': 'prepared',
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path == '/api/v1/client/cascade/run-primary') {
              runPrimaryCalls++;
              return http.Response('Should not run models again', 500);
            }
            if (request.url.path == '/api/v1/client/cascade/activate-neo') {
              activateNeoCalls++;
              activateKeys.add(request.headers['Idempotency-Key']);
              if (activateNeoCalls == 1) {
                throw TimeoutException('Simulated timeout during activate-neo');
              }
              return http.Response(
                json.encode({
                  'success': true,
                  'cycle_id': 'cycle_neo_j',
                  'status': 'active',
                  'activated_at_utc': '2026-11-19T10:40:00Z',
                  'strategy_version': 2,
                  'schedule_anchor_t0_utc': '2026-11-19T10:40:00Z',
                  'next_weekly_consilium_due_utc': '2026-11-26T10:40:00Z',
                  'post_primary_init_enqueued': true,
                  'is_idempotent_replay': true,
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            if (request.url.path == '/api/v1/reports/client') {
              return http.Response(
                json.encode(_sampleClientReportsJson(cycleId: 'cycle_neo_j')),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response('{}', 200);
          });

          final apiClient = AegisApiClient(
            baseUrl: 'http://127.0.0.1:8080',
            client: mockClient,
          );
          final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_j');
          final vault = VaultService(
            storage: _InMemoryVaultStorage(),
            authSessionManager: auth,
          );
          await vault.initFuture;
          await vault.prepareForNeoReassessment(
            newCycleId: 'cycle_neo_j',
            previousCycleId: 'cycle_c1',
            expectedPatientId: 'pat_j',
          );

          await tester.pumpWidget(
            _buildFullApp(
              home: AegisConsiliumScreen(
                apiClient: apiClient,
                authSessionManager: auth,
                vaultService: vault,
                managedByRootGate: true,
              ),
              apiClient: apiClient,
              authManager: auth,
              vault: vault,
            ),
          );
          await tester.pumpAndSettle();

          if (find.byKey(const Key('run_consilium_btn')).evaluate().isNotEmpty) {
            await tester.tap(find.byKey(const Key('run_consilium_btn')));
            await tester.pumpAndSettle();
          }
          if (find.byKey(const Key('retry_consilium_btn')).evaluate().isNotEmpty) {
            await tester.tap(find.byKey(const Key('retry_consilium_btn')));
            await tester.pumpAndSettle();
          }

          expect(runPrimaryCalls, equals(0));
          expect(activateNeoCalls, equals(2));
          expect(
            activateKeys,
            equals(['neo_act_cycle_neo_j', 'neo_act_cycle_neo_j']),
          );
          expect(vault.isConsiliumCompleted, isTrue);
          expect(vault.consiliumCycleId, equals('cycle_neo_j'));
          expect(vault.needsNeoWelcome, isTrue);
        },
      );

      testWidgets(
        'L. Repeated activation replay does not duplicate reports or corrupt consiliumHistory',
        (tester) async {
          final mockClient = MockClient((request) async {
            if (request.url.path == '/api/v1/client/cascade/activate-neo') {
              return http.Response(
                json.encode({
                  'success': true,
                  'cycle_id': 'cycle_neo_l',
                  'status': 'active',
                  'activated_at_utc': '2026-11-19T10:45:00Z',
                  'strategy_version': 2,
                  'schedule_anchor_t0_utc': '2026-11-19T10:45:00Z',
                  'next_weekly_consilium_due_utc': '2026-11-26T10:45:00Z',
                  'post_primary_init_enqueued': true,
                  'is_idempotent_replay': true,
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response('{}', 200);
          });

          final apiClient = AegisApiClient(
            baseUrl: 'http://127.0.0.1:8080',
            client: mockClient,
          );
          final vault = VaultService(storage: _InMemoryVaultStorage());
          await vault.initFuture;
          await vault.setActivePatientId('pat_l');
          await _seedCompletedCycle1(
            vault: vault,
            patientId: 'pat_l',
            cycleId: 'cycle_c1',
          );
          await vault.prepareForNeoReassessment(
            newCycleId: 'cycle_neo_l',
            previousCycleId: 'cycle_c1',
            expectedPatientId: 'pat_l',
          );

          final act1 = await apiClient.activateNeoConsilium(
            cycleId: 'cycle_neo_l',
            idempotencyKey: 'neo_act_cycle_neo_l',
          );
          final act2 = await apiClient.activateNeoConsilium(
            cycleId: 'cycle_neo_l',
            idempotencyKey: 'neo_act_cycle_neo_l',
          );
          expect(act1.success, isTrue);
          expect(act2.success, isTrue);
          expect(act2.isIdempotentReplay, isTrue);

          final reports = _sampleClientReportsJson(cycleId: 'cycle_neo_l')
              .map((m) => ClientModelReportResponse.fromJson(m))
              .toList();

          expect(
            await vault.recordClientReports(
              cycleId: 'cycle_neo_l',
              reports: reports,
              expectedPatientId: 'pat_l',
            ),
            isTrue,
          );
          expect(
            await vault.recordClientReports(
              cycleId: 'cycle_neo_l',
              reports: reports,
              expectedPatientId: 'pat_l',
            ),
            isTrue,
          );

          expect(vault.consiliumHistory.keys.toSet(), equals({'cycle_c1', 'cycle_neo_l'}));
          expect(vault.consiliumCycleId, equals('cycle_neo_l'));
          expect(vault.cachedSystemReports.length, equals(1));
        },
      );
    },
  );

  // =========================================================================
  // SCENARIO M: Patient A -> Patient B Switch Isolation During Neo
  // =========================================================================
  group('C2-C Scenario M: Patient Switch Isolation During Neo', () {
    testWidgets(
      'M. Switching Patient A -> Patient B during Start Neo and during Neo Activation discards stale results and never mutates Patient B vault',
      (tester) async {
        final startNeoCompleter = Completer<http.Response>();
        final activateCompleter = Completer<http.Response>();

        final mockClient = MockClient((request) async {
          if (request.url.path == '/api/v1/cycles/start-neo-reassessment') {
            return startNeoCompleter.future;
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_A',
                'device_id': 'dev_c2c',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_A_neo',
                'has_preparatory_anamnesis': true,
                'is_primary_consilium_completed': false,
                'is_neo_reassessment': true,
                'reassessment_status': 'prepared',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/activate-neo') {
            return activateCompleter.future;
          }
          if (request.url.path == '/api/v1/reports/client') {
            return http.Response(
              json.encode(_sampleClientReportsJson(cycleId: 'cycle_A_neo')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response(
            json.encode({'patient_id': 'pat_A', 'total_count': 0, 'documents': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        });

        final apiClient = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockClient,
        );
        final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_A');
        final storage = _InMemoryVaultStorage();
        final vault = VaultService(storage: storage, authSessionManager: auth);
        await vault.initFuture;
        await _seedCompletedCycle1(
          vault: vault,
          patientId: 'pat_A',
          cycleId: 'cycle_A1',
        );

        // Part 1: Patient switch while Start Neo HTTP call is in-flight
        bool startNeoStage = true;
        final mockClientM = MockClient((request) async {
          if (request.url.path == '/api/v1/cycles/start-neo-reassessment') {
            return startNeoCompleter.future;
          }
          if (request.url.path == '/api/v1/client/cascade/status') {
            if (startNeoStage) {
              return http.Response(
                json.encode({
                  'patient_id': 'pat_A',
                  'device_id': 'dev_c2c',
                  'has_active_cycle': true,
                  'active_cycle_id': 'cycle_A1',
                  'active_cycle_status': 'active',
                  'has_preparatory_anamnesis': true,
                  'is_primary_consilium_completed': true,
                  'is_neo_reassessment': false,
                  'has_active_referral': true,
                  'referral_status': {
                    'has_active_referral': true,
                    'status': 'document_ready',
                    'document_generation_state': 'ready',
                    'document_report_id': 'doc_m_1',
                    'urgency': 'priority',
                    'target_specialties': ['Cardiology'],
                  },
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response(
              json.encode({
                'patient_id': 'pat_A',
                'device_id': 'dev_c2c',
                'has_active_cycle': true,
                'active_cycle_id': 'cycle_A_neo',
                'has_preparatory_anamnesis': true,
                'is_primary_consilium_completed': false,
                'is_neo_reassessment': true,
                'reassessment_status': 'prepared',
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/referral/documents') {
            return http.Response(
              json.encode({
                'patient_id': 'pat_A',
                'total_count': 1,
                'documents': [
                  {
                    'report_id': 'doc_m_1',
                    'cycle_id': 'cycle_A1',
                    'referral_id': 'ref_m_1',
                    'created_at_utc': '2026-11-19T09:00:00Z',
                    'report_date': '2026-11-19',
                    'title': 'AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR',
                    'available_formats': ['pdf', 'docx', 'md'],
                    'summary': 'Specialist summary.',
                    'urgency': 'priority',
                    'target_specialties': ['Cardiology'],
                    'cycle_status': 'active',
                    'document_version': 1,
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          if (request.url.path == '/api/v1/client/cascade/activate-neo') {
            return activateCompleter.future;
          }
          if (request.url.path == '/api/v1/reports/client') {
            return http.Response(
              json.encode(_sampleClientReportsJson(cycleId: 'cycle_A_neo')),
              200,
              headers: {'content-type': 'application/json'},
            );
          }
          return http.Response(
            json.encode({'reports': []}),
            200,
            headers: {'content-type': 'application/json'},
          );
        });
        final apiClientM = AegisApiClient(
          baseUrl: 'http://127.0.0.1:8080',
          client: mockClientM,
        );
        final prefsM = await SharedPreferences.getInstance();
        final neoStoreM = NeoCycleUiStateStore(prefs: prefsM);
        await neoStoreM.load();
        tester.view.physicalSize = const Size(412, 915);
        tester.view.devicePixelRatio = 1.0;
        addTearDown(tester.view.resetPhysicalSize);

        await tester.pumpWidget(
          _buildFullApp(
            home: AtlasScreen(
              debugToolsEnabledOverride: false,
              customNeoUiStateStore: neoStoreM,
            ),
            apiClient: apiClientM,
            authManager: auth,
            vault: vault,
          ),
        );
        await tester.pumpAndSettle();

        final neoBtn = find.byKey(const Key('dashboard_neo_floating_capsule'));
        expect(neoBtn, findsOneWidget);
        await tester.tap(neoBtn);
        await tester.pumpAndSettle();
        await tester.tap(find.byKey(const Key('neo_confirmation_start_btn')));
        await tester.pump();

        // Switch to Patient B while Pat A's start-neo-reassessment is in flight!
        auth.setSessionForTesting(
          _buildSession('pat_B'),
          status: AuthSessionStatus.authenticated,
        );
        await vault.setActivePatientId('pat_B');
        expect(vault.activePatientId, equals('pat_B'));
        expect(vault.isNeoReassessment, isFalse);

        // Now complete Pat A's stale start-neo response
        startNeoCompleter.complete(
          http.Response(
            json.encode({
              'patient_id': 'pat_A',
              'cycle_id': 'cycle_A_neo',
              'previous_cycle_id': 'cycle_A1',
              'status': 'pending_reassessment',
              'reassessment_status': 'pending_reassessment',
              'is_pending_reassessment': true,
              'draft_version': 0,
              'created_at_utc': '2026-11-19T10:50:00Z',
              'message': 'OK',
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await tester.pumpAndSettle();

        // Patient B's Vault MUST remain completely untouched!
        expect(vault.activePatientId, equals('pat_B'));
        expect(vault.isNeoReassessment, isFalse);
        expect(vault.consiliumCycleId, isNull);

        // Part 2: Patient switch while Neo Activation is in-flight on AegisConsiliumScreen
        startNeoStage = false;
        auth.setSessionForTesting(
          _buildSession('pat_A'),
          status: AuthSessionStatus.authenticated,
        );
        await vault.setActivePatientId('pat_A');
        await vault.prepareForNeoReassessment(
          newCycleId: 'cycle_A_neo',
          previousCycleId: 'cycle_A1',
          expectedPatientId: 'pat_A',
        );

        await tester.pumpWidget(
          _buildFullApp(
            home: AegisConsiliumScreen(
              apiClient: apiClientM,
              authSessionManager: auth,
              vaultService: vault,
              managedByRootGate: true,
            ),
            apiClient: apiClientM,
            authManager: auth,
            vault: vault,
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 100));

        if (find.byKey(const Key('run_consilium_btn')).evaluate().isNotEmpty) {
          await tester.tap(find.byKey(const Key('run_consilium_btn')));
          await tester.pump();
        }

        // Switch to Patient B while activate-neo is in-flight!
        auth.setSessionForTesting(
          _buildSession('pat_B'),
          status: AuthSessionStatus.authenticated,
        );
        await vault.setActivePatientId('pat_B');

        activateCompleter.complete(
          http.Response(
            json.encode({
              'success': true,
              'cycle_id': 'cycle_A_neo',
              'status': 'active',
              'activated_at_utc': '2026-11-19T10:52:00Z',
              'strategy_version': 2,
              'schedule_anchor_t0_utc': '2026-11-19T10:52:00Z',
              'next_weekly_consilium_due_utc': '2026-11-26T10:52:00Z',
              'post_primary_init_enqueued': true,
              'is_idempotent_replay': false,
            }),
            200,
            headers: {'content-type': 'application/json'},
          ),
        );
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 200));

        // Patient B's Vault MUST NOT receive Pat A's reports or needsNeoWelcome!
        expect(vault.activePatientId, equals('pat_B'));
        expect(vault.isConsiliumCompleted, isFalse);
        expect(vault.consiliumCycleId, isNull);
        expect(vault.needsNeoWelcome, isFalse);
      },
    );
  });

  // =========================================================================
  // SCENARIO Q: C2-B / C2-B.2 FINISH Protection & M1 Recovery in Neo Cycle
  // =========================================================================
  group(
    'C2-C Scenario Q: FINISH PopScope & C2-B.2 M1 Recovery inside Neo Cycle',
    () {
      testWidgets(
        'Q. Inside RootGate-managed Neo AnamnesisScreen, FINISH locks back navigation, blocks duplicate POSTs, and recovers M1 on Neo Cycle 2',
        (tester) async {
          int intakePostCount = 0;
          int statusCalls = 0;
          final postCompleter = Completer<http.Response>();
          late String expectedM1Hash;

          final mockClient = MockClient((request) async {
            if (request.url.path == '/api/v1/client/anamnesis/draft') {
              return http.Response('Not Found', 404);
            }
            if (request.url.path == '/api/v1/client/cascade/intake/anamnesis') {
              intakePostCount++;
              return postCompleter.future;
            }
            if (request.url.path == '/api/v1/client/cascade/status') {
              statusCalls++;
              return http.Response(
                json.encode({
                  'patient_id': 'pat_q',
                  'device_id': 'dev_c2c',
                  'has_active_cycle': true,
                  'active_cycle_id': 'cycle_c2_q',
                  'has_preparatory_anamnesis': statusCalls >= 2,
                  'preparatory_anamnesis_version': statusCalls >= 2 ? 1 : null,
                  'preparatory_anamnesis_payload_hash':
                      statusCalls >= 2 ? expectedM1Hash : null,
                  'is_primary_consilium_completed': false,
                  'is_neo_reassessment': true,
                  'reassessment_status': 'pending_reassessment',
                  'is_m1_in_flight': statusCalls < 2,
                }),
                200,
                headers: {'content-type': 'application/json'},
              );
            }
            return http.Response('{}', 200);
          });

          final apiClient = AegisApiClient(
            baseUrl: 'http://127.0.0.1:8080',
            client: mockClient,
          );
          final auth = _buildAuthManager(apiClient: apiClient, patientId: 'pat_q');
          final vault = VaultService(
            storage: _InMemoryVaultStorage(),
            authSessionManager: auth,
          );
          await vault.initFuture;
          await _seedCompletedCycle1(
            vault: vault,
            patientId: 'pat_q',
            cycleId: 'cycle_c1_q',
          );
          await vault.prepareForNeoReassessment(
            newCycleId: 'cycle_c2_q',
            previousCycleId: 'cycle_c1_q',
            serverDraftVersion: 0,
            expectedPatientId: 'pat_q',
          );
          _seedCompleteAnamnesis(vault, {
            ..._completeAnamnesisMap(),
            'medications_status': 'No',
          });
          expectedM1Hash = VaultService.computeCanonicalM1AnswersHash(
            vault.buildAnamnesisAnswers()!.toJson(),
          );

          await tester.pumpWidget(
            _buildFullApp(
              home: const AnamnesisScreen(
                initialPage: 16,
                managedByRootGate: true,
              ),
              apiClient: apiClient,
              authManager: auth,
              vault: vault,
            ),
          );
          await tester.pumpAndSettle();

          final finishBtn = find.text('FINISH');
          expect(finishBtn, findsOneWidget);

          // Tap FINISH rapidly multiple times while in-flight
          await tester.tap(finishBtn);
          await tester.pump();
          for (int i = 0; i < 4; i++) {
            await tester.tap(finishBtn, warnIfMissed: false);
          }
          await tester.pump();

          // PopScope MUST block back navigation while M1 is submitting
          final popScope = tester.widget<PopScope<dynamic>>(
            find.byWidgetPredicate((w) => w is PopScope),
          );
          expect(popScope.canPop, isFalse);
          expect(intakePostCount, equals(1));

          // Simulate HTTP 409 m1_in_flight -> bounded status poll -> Cycle 2 M1 confirmed with 0 extra POSTs
          postCompleter.complete(
            http.Response(
              json.encode({
                'detail': {
                  'code': 'm1_in_flight',
                  'cycle_id': 'cycle_c2_q',
                  'in_flight': true,
                  'same_payload': true,
                  'in_flight_payload_hash': expectedM1Hash,
                },
              }),
              409,
              headers: {
                'content-type': 'application/json',
                'Retry-After': '1',
              },
            ),
          );
          await tester.pump(const Duration(seconds: 2));
          await tester.pump(const Duration(seconds: 2));
          await tester.pumpAndSettle();

          expect(intakePostCount, equals(1));
          expect(vault.isAnamnesisSynced, isTrue);
          expect(vault.anamnesisCycleId, equals('cycle_c2_q'));
          expect(vault.hasPendingM1Submission, isFalse);
        },
      );
    },
  );
}
