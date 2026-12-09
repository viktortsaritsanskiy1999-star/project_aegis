import 'dart:async';
import 'dart:convert';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:aegis_health/screens/curator_chat_screen.dart';
import 'package:aegis_health/services/api/aegis_api_client.dart';
import 'package:aegis_health/services/api/medical_ai_api_models.dart';
import 'package:aegis_health/services/sync/vitals_sync_queue.dart';
import 'package:aegis_health/services/vault_service.dart';
import 'package:aegis_health/services/vault_storage_service.dart';

class _InMemoryQueueSnapshotStorage implements VitalsQueueSnapshotStorage {
  String? _raw;

  @override
  Future<({String? raw, bool migratedFromLegacyPlaintext})> readSnapshot() async =>
      (raw: _raw, migratedFromLegacyPlaintext: false);

  @override
  Future<void> writeSnapshot(String encoded) async {
    _raw = encoded;
  }

  @override
  Future<void> scrubLegacyPlaintextSnapshot() async {}
}

LabLedgerStateResponse _makeLedger(String cycleId, String patientId) {
  const obs = LabObservationEntry(
    observationId: 'obs_hb_1',
    markerKey: 'hemoglobin',
    displayName: 'Hemoglobin',
    value: '125',
    numericValue: 125.0,
    unit: 'g/L',
    sampleDate: '2026-12-09',
    eventType: 'correction',
    isActive: true,
    recordedAt: '2026-12-09T10:00:00Z',
  );
  return LabLedgerStateResponse(
    cycleId: cycleId,
    patientId: patientId,
    ledgerVersion: 2,
    lastEvaluatedLedgerVersion: 2,
    hasUnreviewedLabChanges: false,
    evaluationStatus: 'evaluated',
    evaluationNotice: 'Evaluated',
    safetyNotice: '',
    activeMarkers: const {'hemoglobin': obs},
    observationsHistory: const [obs],
  );
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues({});
  });

  group('E2E-01 Defect #6 — NEO Cycle 2 Lab Ledger Archive & Isolation', () {
    test('prepareForNeoReassessment archives Cycle 1 cachedLabLedgerState and clears stale Cycle 1 cache & pending OCR op', () async {
      final storage = InMemoryVaultStorage();
      final vault = VaultService(storage: storage);
      await vault.setActivePatientId('pat_e2e_01');

      vault.updateLabLedgerSnapshot(
        _makeLedger('cycle_1', 'pat_e2e_01'),
        expectedPatientId: 'pat_e2e_01',
      );
      await vault.savePendingLabOcrOperation(
        const PendingLabOcrOperation(
          patientId: 'pat_e2e_01',
          cycleId: 'cycle_1',
          operationId: 'op_c1',
          batchFingerprint: 'fp_c1',
          fileCount: 1,
          filenames: ['lab_c1.jpg'],
          fileHashes: ['hash_c1'],
          fileMimeTypes: ['image/jpeg'],
          baselineKnown: true,
          baselineLedgerVersion: 2,
          baselineObservationIds: ['obs_hb_1'],
          status: 'submitted_uncertain',
          startedAtUtc: '2026-12-09T10:00:00Z',
          updatedAtUtc: '2026-12-09T10:00:00Z',
        ),
        expectedPatientId: 'pat_e2e_01',
      );

      expect(vault.cachedLabLedgerState?.cycleId, equals('cycle_1'));
      expect(vault.pendingLabOcrOperation?.cycleId, equals('cycle_1'));

      final ok = await vault.prepareForNeoReassessment(
        newCycleId: 'cycle_2',
        previousCycleId: 'cycle_1',
        prefilledAnswers: {'age': 38, 'gender': 'Male'},
        expectedPatientId: 'pat_e2e_01',
      );

      expect(ok, isTrue);
      expect(vault.cachedLabLedgerState, isNull);
      expect(vault.pendingLabOcrOperation, isNull);
      expect(vault.labLedgerHistoryByCycle['cycle_1'], isNotNull);
      expect(
        vault.labLedgerHistoryByCycle['cycle_1']!.activeMarkers['hemoglobin']?.numericValue,
        equals(125.0),
      );
      expect(vault.consiliumCycleId, equals('cycle_2'));
      expect(vault.isNeoReassessment, isTrue);
    });

    test('storage hydration self-heals stale Cycle 1 cachedLabLedgerState when resuming uncompleted NEO Cycle 2', () async {
      final storage = InMemoryVaultStorage();
      final vault1 = VaultService(storage: storage);
      await vault1.setActivePatientId('pat_e2e_01');
      await vault1.prepareForNeoReassessment(
        newCycleId: 'cycle_2',
        previousCycleId: 'cycle_1',
        prefilledAnswers: {'age': 38},
        expectedPatientId: 'pat_e2e_01',
      );
      // Simulate pre-fix state on disk where Cycle 1 ledger leaked into Cycle 2
      vault1.updateLabLedgerSnapshot(
        _makeLedger('cycle_1', 'pat_e2e_01'),
        expectedPatientId: 'pat_e2e_01',
      );
      await vault1.flushPendingWrites(patientId: 'pat_e2e_01');

      final vault2 = VaultService(storage: storage);
      await vault2.setActivePatientId('pat_e2e_01');

      expect(vault2.isNeoReassessment, isTrue);
      expect(vault2.consiliumCycleId, equals('cycle_2'));
      expect(vault2.cachedLabLedgerState, isNull);
      expect(vault2.labLedgerHistoryByCycle['cycle_1'], isNotNull);
    });
  });

  group('E2E-01 Defect #1 — VitalsSyncQueue Single-Flight & Cycle Resolution Backoff', () {
    test('coalesces concurrent resolveActiveCycle calls, backs off on 404, and resumes immediately on force=true', () async {
      int cycleGetCount = 0;
      bool cycleExists = false;
      DateTime fakeNow = DateTime.utc(2026, 12, 9, 10, 0, 0);

      final mockHttp = MockClient((request) async {
        if (request.url.path == '/api/v1/cycle/current') {
          cycleGetCount++;
          await Future<void>.delayed(const Duration(milliseconds: 20));
          if (!cycleExists) {
            return http.Response(
              json.encode({'detail': 'No active medical cycle'}),
              404,
            );
          }
          return http.Response(
            json.encode({
              'cycle_id': 'cycle_new_01',
              'patient_id': 'pat_test',
              'status': 'active',
              'started_at': '2026-12-09T10:01:00Z',
            }),
            200,
          );
        }
        return http.Response('{}', 200);
      });

      final apiClient = AegisApiClient(
        baseUrl: 'http://127.0.0.1:8080',
        client: mockHttp,
        tokenProvider: () async => 'test_token_123',
      );
      final queue = VitalsSyncQueue(
        apiClient: apiClient,
        snapshotStorage: _InMemoryQueueSnapshotStorage(),
        enforcePatientIsolation: false,
      );
      queue.clockOverrideForTesting = () => fakeNow;
      queue.cycleResolutionBackoffOverrideForTesting = const [
        Duration(seconds: 2),
        Duration(seconds: 5),
      ];
      await queue.init();

      // 1. Single-flight: 5 concurrent calls -> strictly 1 HTTP GET /cycle/current
      final results = await Future.wait<bool>([
        queue.resolveActiveCycle(),
        queue.resolveActiveCycle(),
        queue.resolveActiveCycle(),
        queue.resolveActiveCycle(),
        queue.resolveActiveCycle(),
      ]);
      expect(results.every((r) => r == false), isTrue);
      expect(cycleGetCount, equals(1));
      expect(queue.isCycleResolutionBackedOff, isTrue);

      // 2. Subsequent non-forced calls during backoff window -> 0 additional HTTP calls
      expect(await queue.resolveActiveCycle(), isFalse);
      expect(await queue.resolveActiveCycle(), isFalse);
      expect(cycleGetCount, equals(1));

      // 3. Advance clock past 2s backoff -> allows 1 retry
      fakeNow = fakeNow.add(const Duration(seconds: 3));
      expect(await queue.resolveActiveCycle(), isFalse);
      expect(cycleGetCount, equals(2));
      expect(queue.isCycleResolutionBackedOff, isTrue);

      // 4. Cycle is created -> force: true bypasses backoff and resolves immediately!
      cycleExists = true;
      expect(await queue.resolveActiveCycle(force: true), isTrue);
      expect(cycleGetCount, equals(3));
      expect(queue.activeCycleId, equals('cycle_new_01'));
      expect(queue.isCycleConfirmedByServer, isTrue);
      expect(queue.isCycleResolutionBackedOff, isFalse);

      queue.dispose();
    });
  });

  group('E2E-01 Defect #2 — Technical Server Markers Hidden in Athena Chat UI', () {
    test('hides all 5 backend synthetic user triggers while preserving real user messages', () {
      const hiddenSamples = [
        '[Initialization]: First introduction',
        '[Initialization]: Neo reassessment introduction',
        '[First Question]: Goal goal_w1_1',
        '[Daily Pulse]: Day 2 check-in',
        '[Manual SOS Activated]: Patient confirmed and opened Emergency Athena Chat.',
        '[Wearable Event]: Heart rate peak 155 bpm (baseline 78 bpm)',
      ];
      for (final text in hiddenSamples) {
        expect(
          CuratorChatScreen.isTechnicalInitializationMarker({
            'sender': 'user',
            'text': text,
          }),
          isTrue,
          reason: 'Expected technical marker to be hidden: $text',
        );
      }

      const visibleSamples = [
        'I feel fine today',
        '[Out-of-turn]: My knee hurts slightly',
        '[note] checking brackets in normal user message',
        'First Question: how is my HR?',
      ];
      for (final text in visibleSamples) {
        expect(
          CuratorChatScreen.isTechnicalInitializationMarker({
            'sender': 'user',
            'text': text,
          }),
          isFalse,
          reason: 'Real user message MUST remain visible: $text',
        );
      }

      expect(
        CuratorChatScreen.isTechnicalInitializationMarker({
          'sender': 'curator',
          'text': '[First Question]: Goal goal_w1_1',
        }),
        isFalse,
      );
    });
  });
}
