import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'api/wellness_api_models.dart';

/// Local persistent read-status store for CLIENT_FACING daily User Wellness Reports (v1).
///
/// Security & Privacy Invariants:
/// - Stores ONLY opaque read keys (`patientId|cycleId|wX|dY|reportId[|updatedAtUtc]`).
/// - NEVER stores medical report text, summaries, highlights, or biometric values.
/// - Strictly partitioned by `patientId` and active `cycleId`: switching patients or
///   activating a new NEO cycle automatically starts in a clean namespace without
///   erasing prior cycles' read history.
/// - Counts ONLY unique `(calendarWeek, calendarDay)` days whose server status is `ready`
///   with a valid `CLIENT_FACING` report (`pending`, `processing`, `no_data`, and
///   `failed_retryable` NEVER increment `unreadCount`).
class WellnessReadStateStore extends ChangeNotifier {
  static const String storageKey = 'aegis_wellness_read_registry_v1';

  final SharedPreferences? _injectedPrefs;
  final Set<String> _readKeys = <String>{};
  bool _isLoaded = false;
  Future<void>? _loadFuture;

  WellnessReadStateStore({SharedPreferences? prefs}) : _injectedPrefs = prefs;

  bool get isLoaded => _isLoaded;
  Set<String> get readKeys => Set<String>.unmodifiable(_readKeys);

  static String buildReadKey({
    required String patientId,
    required String cycleId,
    required int calendarWeek,
    required int calendarDay,
    required String reportId,
    String? updatedAtUtc,
  }) {
    final p = patientId.trim();
    final c = cycleId.trim();
    final r = reportId.trim();
    final ver = (updatedAtUtc ?? '').trim();
    if (ver.isNotEmpty) {
      return '$p|$c|w$calendarWeek|d$calendarDay|$r|$ver';
    }
    return '$p|$c|w$calendarWeek|d$calendarDay|$r';
  }

  /// Hydrates persisted read keys from local storage without storing any medical text.
  /// Merges safely so concurrent in-session `markReportRead()` calls are never lost.
  Future<void> load() {
    _loadFuture ??= _loadInternal();
    return _loadFuture!;
  }

  Future<void> _loadInternal() async {
    try {
      final prefs = _injectedPrefs ?? await SharedPreferences.getInstance();
      final raw = prefs.getString(storageKey);
      if (raw != null && raw.trim().isNotEmpty) {
        final decoded = json.decode(raw);
        if (decoded is List) {
          for (final item in decoded) {
            if (item is String && item.trim().isNotEmpty) {
              _readKeys.add(item.trim());
            }
          }
        }
      }
      _isLoaded = true;
      notifyListeners();
    } catch (_) {
      _isLoaded = true;
    }
  }

  Future<void> _persist() async {
    try {
      final prefs = _injectedPrefs ?? await SharedPreferences.getInstance();
      await prefs.setString(
        storageKey,
        json.encode(_readKeys.toList(growable: false)),
      );
    } catch (_) {
      // Non-fatal: in-memory read state remains consistent for the active session.
    }
  }

  bool isDayRead({
    required String patientId,
    required String cycleId,
    required WellnessJournalDayEntry day,
  }) {
    final cleanPatient = patientId.trim();
    final cleanCycle = cycleId.trim();
    final cleanReportId = (day.reportId ?? '').trim();
    if (cleanPatient.isEmpty || cleanCycle.isEmpty || cleanReportId.isEmpty) {
      return false;
    }
    final exactKey = buildReadKey(
      patientId: cleanPatient,
      cycleId: cleanCycle,
      calendarWeek: day.calendarWeek,
      calendarDay: day.calendarDay,
      reportId: cleanReportId,
      updatedAtUtc: day.updatedAtUtc,
    );
    if (_readKeys.contains(exactKey)) return true;

    // Fallback match when updatedAtUtc was omitted on either side for the exact same reportId
    final baseKey = buildReadKey(
      patientId: cleanPatient,
      cycleId: cleanCycle,
      calendarWeek: day.calendarWeek,
      calendarDay: day.calendarDay,
      reportId: cleanReportId,
    );
    if ((day.updatedAtUtc ?? '').trim().isEmpty) {
      return _readKeys.contains(baseKey) ||
          _readKeys.any((k) => k.startsWith('$baseKey|'));
    }
    return false;
  }

  bool isDayUnread({
    required String patientId,
    required String cycleId,
    required WellnessJournalDayEntry day,
  }) {
    if (!day.isReadyReport) return false;
    return !isDayRead(patientId: patientId, cycleId: cycleId, day: day);
  }

  /// Marks a specific ready report as read ONLY after successful Level 3 display.
  Future<bool> markReportRead({
    required String patientId,
    required String cycleId,
    required int calendarWeek,
    required int calendarDay,
    required String reportId,
    String? updatedAtUtc,
  }) async {
    final cleanPatient = patientId.trim();
    final cleanCycle = cycleId.trim();
    final cleanReportId = reportId.trim();
    if (cleanPatient.isEmpty || cleanCycle.isEmpty || cleanReportId.isEmpty) {
      return false;
    }

    if (!_isLoaded) {
      await load();
    }

    final exactKey = buildReadKey(
      patientId: cleanPatient,
      cycleId: cleanCycle,
      calendarWeek: calendarWeek,
      calendarDay: calendarDay,
      reportId: cleanReportId,
      updatedAtUtc: updatedAtUtc,
    );

    final bool changed = _readKeys.add(exactKey);
    if (changed) {
      await _persist();
      notifyListeners();
    }
    return changed;
  }

  /// Counts unique days `(calendarWeek, calendarDay)` with unread `ready` user reports
  /// inside the active cycle's server journal.
  int countUnreadDays({
    required String? patientId,
    required WellnessJournalResponse? journal,
  }) {
    final cleanPatient = (patientId ?? '').trim();
    if (cleanPatient.isEmpty || journal == null || journal.cycleId.trim().isEmpty) {
      return 0;
    }
    final Set<String> uniqueUnreadDays = <String>{};
    for (final week in journal.weeks) {
      for (final day in week.days) {
        if (isDayUnread(
          patientId: cleanPatient,
          cycleId: journal.cycleId,
          day: day,
        )) {
          uniqueUnreadDays.add('w${day.calendarWeek}_d${day.calendarDay}');
        }
      }
    }
    return uniqueUnreadDays.length;
  }

  /// True if at least one day in [week] has an unread `ready` report.
  bool weekHasUnread({
    required String? patientId,
    required String cycleId,
    required WellnessJournalWeekGroup week,
  }) {
    final cleanPatient = (patientId ?? '').trim();
    if (cleanPatient.isEmpty || cycleId.trim().isEmpty) return false;
    for (final day in week.days) {
      if (isDayUnread(patientId: cleanPatient, cycleId: cycleId, day: day)) {
        return true;
      }
    }
    return false;
  }
}
