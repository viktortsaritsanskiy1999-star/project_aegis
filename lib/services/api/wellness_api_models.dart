import 'package:flutter/foundation.dart';

/// Client-facing lifecycle state of a day inside the server-authoritative Wellness Journal.
enum WellnessDayStatus {
  pending('pending'),
  processing('processing'),
  ready('ready'),
  noData('no_data'),
  failedRetryable('failed_retryable');

  final String rawValue;
  const WellnessDayStatus(this.rawValue);

  static WellnessDayStatus fromRaw(String? raw) {
    switch ((raw ?? '').trim().toLowerCase()) {
      case 'ready':
        return WellnessDayStatus.ready;
      case 'processing':
        return WellnessDayStatus.processing;
      case 'no_data':
      case 'nodata':
        return WellnessDayStatus.noData;
      case 'failed_retryable':
      case 'failed':
        return WellnessDayStatus.failedRetryable;
      case 'pending':
      default:
        return WellnessDayStatus.pending;
    }
  }
}

/// Safe client-facing data quality & availability metadata returned by Backend.
@immutable
class ClientWellnessDataQuality {
  final String completenessLevel;
  final double? measuredHoursCoverage;
  final double? windowDurationHours;
  final bool isCompleteDayPeriod;
  final int totalMeasurements;
  final int heartRateSamples;
  final int spo2Samples;
  final String spo2MonitoringMode;
  final bool hasSleepData;
  final bool hasSleepStages;
  final bool hasActivityData;
  final bool hasWorkoutData;
  final bool hasManualInput;
  final bool hasSensorData;
  final List<String> missingCategories;
  final String informationalDisclaimer;

  const ClientWellnessDataQuality({
    this.completenessLevel = 'no_data',
    this.measuredHoursCoverage,
    this.windowDurationHours,
    this.isCompleteDayPeriod = true,
    this.totalMeasurements = 0,
    this.heartRateSamples = 0,
    this.spo2Samples = 0,
    this.spo2MonitoringMode = 'none',
    this.hasSleepData = false,
    this.hasSleepStages = false,
    this.hasActivityData = false,
    this.hasWorkoutData = false,
    this.hasManualInput = false,
    this.hasSensorData = false,
    this.missingCategories = const <String>[],
    this.informationalDisclaimer = '',
  });

  factory ClientWellnessDataQuality.fromJson(Map<String, dynamic> json) {
    return ClientWellnessDataQuality(
      completenessLevel: json['completeness_level']?.toString() ?? 'no_data',
      measuredHoursCoverage: (json['measured_hours_coverage'] as num?)?.toDouble(),
      windowDurationHours: (json['window_duration_hours'] as num?)?.toDouble(),
      isCompleteDayPeriod: json['is_complete_day_period'] != false,
      totalMeasurements: (json['total_measurements'] as num?)?.toInt() ?? 0,
      heartRateSamples: (json['heart_rate_samples'] as num?)?.toInt() ?? 0,
      spo2Samples: (json['spo2_samples'] as num?)?.toInt() ?? 0,
      spo2MonitoringMode: json['spo2_monitoring_mode']?.toString() ?? 'none',
      hasSleepData: json['has_sleep_data'] == true,
      hasSleepStages: json['has_sleep_stages'] == true,
      hasActivityData: json['has_activity_data'] == true,
      hasWorkoutData: json['has_workout_data'] == true,
      hasManualInput: json['has_manual_input'] == true,
      hasSensorData: json['has_sensor_data'] == true,
      missingCategories: (json['missing_categories'] as List<dynamic>? ?? const [])
          .map((e) => e.toString())
          .where((s) => s.trim().isNotEmpty)
          .toList(growable: false),
      informationalDisclaimer:
          json['informational_disclaimer']?.toString() ?? '',
    );
  }
}

/// Strictly CLIENT_FACING daily User Wellness Report (PROMPT B contract).
@immutable
class ClientUserWellnessReport {
  final int calendarWeek;
  final int calendarDay;
  final String reportDate;
  final String periodStartUtc;
  final String periodEndUtc;
  final String userTimezone;
  final String status;
  final String title;
  final String summary;
  final List<String> highlights;
  final Map<String, dynamic> metrics;
  final String activityOverview;
  final String sleepOverview;
  final String heartRateOverview;
  final String oxygenationOverview;
  final String dailyTakeaway;
  final String coverageNotice;
  final ClientWellnessDataQuality dataQuality;

  const ClientUserWellnessReport({
    required this.calendarWeek,
    required this.calendarDay,
    required this.reportDate,
    required this.periodStartUtc,
    required this.periodEndUtc,
    this.userTimezone = 'UTC',
    this.status = 'ready',
    required this.title,
    required this.summary,
    this.highlights = const <String>[],
    this.metrics = const <String, dynamic>{},
    required this.activityOverview,
    required this.sleepOverview,
    required this.heartRateOverview,
    required this.oxygenationOverview,
    required this.dailyTakeaway,
    required this.coverageNotice,
    this.dataQuality = const ClientWellnessDataQuality(),
  });

  factory ClientUserWellnessReport.fromJson(Map<String, dynamic> json) {
    final rawMetrics = json['metrics'];
    final Map<String, dynamic> parsedMetrics = rawMetrics is Map
        ? Map<String, dynamic>.from(rawMetrics)
        : const <String, dynamic>{};
    final rawDq = json['data_quality'];
    return ClientUserWellnessReport(
      calendarWeek: (json['calendar_week'] as num?)?.toInt() ?? 1,
      calendarDay: (json['calendar_day'] as num?)?.toInt() ?? 1,
      reportDate: json['report_date']?.toString() ?? '',
      periodStartUtc: json['period_start_utc']?.toString() ?? '',
      periodEndUtc: json['period_end_utc']?.toString() ?? '',
      userTimezone: json['user_timezone']?.toString() ?? 'UTC',
      status: json['status']?.toString() ?? 'ready',
      title: json['title']?.toString() ?? 'Wellness Report',
      summary: json['summary']?.toString() ?? '',
      highlights: (json['highlights'] as List<dynamic>? ?? const [])
          .map((e) => e.toString().trim())
          .where((s) => s.isNotEmpty)
          .toList(growable: false),
      metrics: parsedMetrics,
      activityOverview: json['activity_overview']?.toString() ?? '',
      sleepOverview: json['sleep_overview']?.toString() ?? '',
      heartRateOverview: json['heart_rate_overview']?.toString() ?? '',
      oxygenationOverview: json['oxygenation_overview']?.toString() ?? '',
      dailyTakeaway: json['daily_takeaway']?.toString() ?? '',
      coverageNotice: json['coverage_notice']?.toString() ?? '',
      dataQuality: rawDq is Map<String, dynamic>
          ? ClientWellnessDataQuality.fromJson(rawDq)
          : (rawDq is Map
              ? ClientWellnessDataQuality.fromJson(
                  Map<String, dynamic>.from(rawDq),
                )
              : const ClientWellnessDataQuality()),
    );
  }
}

/// Single day entry inside a Week folder returned by `GET /api/v1/client/wellness/journal`.
@immutable
class WellnessJournalDayEntry {
  final int calendarWeek;
  final int calendarDay;
  final String? reportDate;
  final String? periodStartUtc;
  final String? periodEndUtc;
  final WellnessDayStatus status;
  final bool isPlaceholder;
  final String? placeholderText;
  final String? reportId;
  final String? title;
  final String? summary;
  final List<String> highlights;
  final Map<String, dynamic> metrics;
  final ClientWellnessDataQuality? dataQuality;
  final bool hasFullReport;
  final String? updatedAtUtc;

  const WellnessJournalDayEntry({
    required this.calendarWeek,
    required this.calendarDay,
    this.reportDate,
    this.periodStartUtc,
    this.periodEndUtc,
    required this.status,
    this.isPlaceholder = false,
    this.placeholderText,
    this.reportId,
    this.title,
    this.summary,
    this.highlights = const <String>[],
    this.metrics = const <String, dynamic>{},
    this.dataQuality,
    this.hasFullReport = false,
    this.updatedAtUtc,
  });

  /// True strictly when a real CLIENT_FACING ready report exists on the server.
  bool get isReadyReport =>
      status == WellnessDayStatus.ready &&
      hasFullReport &&
      (reportId ?? '').trim().isNotEmpty;

  String get formattedDayTitle =>
      'Day ${calendarDay.toString().padLeft(2, '0')}';

  factory WellnessJournalDayEntry.fromJson(Map<String, dynamic> json) {
    final rawMetrics = json['metrics'];
    final rawDq = json['data_quality'];
    return WellnessJournalDayEntry(
      calendarWeek: (json['calendar_week'] as num?)?.toInt() ?? 1,
      calendarDay: (json['calendar_day'] as num?)?.toInt() ?? 1,
      reportDate: json['report_date']?.toString(),
      periodStartUtc: json['period_start_utc']?.toString(),
      periodEndUtc: json['period_end_utc']?.toString(),
      status: WellnessDayStatus.fromRaw(json['status']?.toString()),
      isPlaceholder: json['is_placeholder'] == true,
      placeholderText: json['placeholder_text']?.toString(),
      reportId: json['report_id']?.toString(),
      title: json['title']?.toString(),
      summary: json['summary']?.toString(),
      highlights: (json['highlights'] as List<dynamic>? ?? const [])
          .map((e) => e.toString().trim())
          .where((s) => s.isNotEmpty)
          .toList(growable: false),
      metrics: rawMetrics is Map
          ? Map<String, dynamic>.from(rawMetrics)
          : const <String, dynamic>{},
      dataQuality: rawDq is Map
          ? ClientWellnessDataQuality.fromJson(Map<String, dynamic>.from(rawDq))
          : null,
      hasFullReport: json['has_full_report'] == true,
      updatedAtUtc: json['updated_at_utc']?.toString(),
    );
  }
}

/// Week folder grouping server-ordered days inside `WellnessJournalResponse`.
@immutable
class WellnessJournalWeekGroup {
  final int weekNumber;
  final String? startDate;
  final String? endDate;
  final int readyDaysCount;
  final int totalDaysCount;
  final List<WellnessJournalDayEntry> days;

  const WellnessJournalWeekGroup({
    required this.weekNumber,
    this.startDate,
    this.endDate,
    this.readyDaysCount = 0,
    this.totalDaysCount = 0,
    this.days = const <WellnessJournalDayEntry>[],
  });

  String get formattedWeekTitle =>
      'Week ${weekNumber.toString().padLeft(2, '0')}';

  factory WellnessJournalWeekGroup.fromJson(Map<String, dynamic> json) {
    final parsedDays = (json['days'] as List<dynamic>? ?? const [])
        .whereType<Map>()
        .map((d) => WellnessJournalDayEntry.fromJson(Map<String, dynamic>.from(d)))
        .toList();
    // Enforce server calendar_day descending order (newest day on top)
    parsedDays.sort((a, b) => b.calendarDay.compareTo(a.calendarDay));
    return WellnessJournalWeekGroup(
      weekNumber: (json['week_number'] as num?)?.toInt() ?? 1,
      startDate: json['start_date']?.toString(),
      endDate: json['end_date']?.toString(),
      readyDaysCount: (json['ready_days_count'] as num?)?.toInt() ?? 0,
      totalDaysCount: (json['total_days_count'] as num?)?.toInt() ?? parsedDays.length,
      days: List<WellnessJournalDayEntry>.unmodifiable(parsedDays),
    );
  }
}

/// Response DTO for `GET /api/v1/client/wellness/journal`.
@immutable
class WellnessJournalResponse {
  final String cycleId;
  final String userTimezone;
  final int currentWeek;
  final int currentDay;
  final bool isInitialEmptyCycle;
  final int totalReadyReports;
  final List<WellnessJournalWeekGroup> weeks;

  const WellnessJournalResponse({
    required this.cycleId,
    this.userTimezone = 'UTC',
    this.currentWeek = 1,
    this.currentDay = 1,
    this.isInitialEmptyCycle = false,
    this.totalReadyReports = 0,
    this.weeks = const <WellnessJournalWeekGroup>[],
  });

  factory WellnessJournalResponse.fromJson(Map<String, dynamic> json) {
    final parsedWeeks = (json['weeks'] as List<dynamic>? ?? const [])
        .whereType<Map>()
        .map((w) => WellnessJournalWeekGroup.fromJson(Map<String, dynamic>.from(w)))
        .toList();
    // Enforce server calendar_week descending order (newest week on top)
    parsedWeeks.sort((a, b) => b.weekNumber.compareTo(a.weekNumber));
    return WellnessJournalResponse(
      cycleId: json['cycle_id']?.toString() ?? '',
      userTimezone: json['user_timezone']?.toString() ?? 'UTC',
      currentWeek: (json['current_week'] as num?)?.toInt() ?? 1,
      currentDay: (json['current_day'] as num?)?.toInt() ?? 1,
      isInitialEmptyCycle: json['is_initial_empty_cycle'] == true,
      totalReadyReports: (json['total_ready_reports'] as num?)?.toInt() ?? 0,
      weeks: List<WellnessJournalWeekGroup>.unmodifiable(parsedWeeks),
    );
  }
}

/// Response DTO for `GET /api/v1/client/wellness/reports/{calendar_week}/{calendar_day}`.
@immutable
class WellnessDailyReportDetailResponse {
  final String cycleId;
  final int calendarWeek;
  final int calendarDay;
  final String? reportDate;
  final String? periodStartUtc;
  final String? periodEndUtc;
  final String userTimezone;
  final WellnessDayStatus status;
  final bool isPlaceholder;
  final String? placeholderText;
  final String? reportId;
  final ClientUserWellnessReport? report;
  final String? createdAtUtc;

  const WellnessDailyReportDetailResponse({
    required this.cycleId,
    required this.calendarWeek,
    required this.calendarDay,
    this.reportDate,
    this.periodStartUtc,
    this.periodEndUtc,
    this.userTimezone = 'UTC',
    required this.status,
    this.isPlaceholder = false,
    this.placeholderText,
    this.reportId,
    this.report,
    this.createdAtUtc,
  });

  factory WellnessDailyReportDetailResponse.fromJson(Map<String, dynamic> json) {
    final rawReport = json['report'];
    return WellnessDailyReportDetailResponse(
      cycleId: json['cycle_id']?.toString() ?? '',
      calendarWeek: (json['calendar_week'] as num?)?.toInt() ?? 1,
      calendarDay: (json['calendar_day'] as num?)?.toInt() ?? 1,
      reportDate: json['report_date']?.toString(),
      periodStartUtc: json['period_start_utc']?.toString(),
      periodEndUtc: json['period_end_utc']?.toString(),
      userTimezone: json['user_timezone']?.toString() ?? 'UTC',
      status: WellnessDayStatus.fromRaw(json['status']?.toString()),
      isPlaceholder: json['is_placeholder'] == true,
      placeholderText: json['placeholder_text']?.toString(),
      reportId: json['report_id']?.toString(),
      report: rawReport is Map
          ? ClientUserWellnessReport.fromJson(Map<String, dynamic>.from(rawReport))
          : null,
      createdAtUtc: json['created_at_utc']?.toString(),
    );
  }
}

/// Response DTO for `GET /api/v1/client/wellness/sync-status`.
@immutable
class WellnessSyncStatusResponse {
  final String cycleId;
  final String userTimezone;
  final String? latestMeasurementAtUtc;
  final String? latestMeasurementIngestedAtUtc;
  final String? latestMeasurementSource;
  final String? latestReadyReportId;
  final int? latestReadyWeek;
  final int? latestReadyDay;
  final String? latestReadyPeriodEndUtc;
  final String? latestReadyCreatedAtUtc;
  final WellnessDayStatus journalState;
  final int pendingDaysCount;
  final int processingDaysCount;
  final int readyDaysCount;
  final int noDataDaysCount;
  final int failedRetryableDaysCount;
  final bool hasRetryableError;

  const WellnessSyncStatusResponse({
    required this.cycleId,
    this.userTimezone = 'UTC',
    this.latestMeasurementAtUtc,
    this.latestMeasurementIngestedAtUtc,
    this.latestMeasurementSource,
    this.latestReadyReportId,
    this.latestReadyWeek,
    this.latestReadyDay,
    this.latestReadyPeriodEndUtc,
    this.latestReadyCreatedAtUtc,
    this.journalState = WellnessDayStatus.pending,
    this.pendingDaysCount = 0,
    this.processingDaysCount = 0,
    this.readyDaysCount = 0,
    this.noDataDaysCount = 0,
    this.failedRetryableDaysCount = 0,
    this.hasRetryableError = false,
  });

  factory WellnessSyncStatusResponse.fromJson(Map<String, dynamic> json) {
    return WellnessSyncStatusResponse(
      cycleId: json['cycle_id']?.toString() ?? '',
      userTimezone: json['user_timezone']?.toString() ?? 'UTC',
      latestMeasurementAtUtc: json['latest_measurement_at_utc']?.toString(),
      latestMeasurementIngestedAtUtc:
          json['latest_measurement_ingested_at_utc']?.toString(),
      latestMeasurementSource: json['latest_measurement_source']?.toString(),
      latestReadyReportId: json['latest_ready_report_id']?.toString(),
      latestReadyWeek: (json['latest_ready_week'] as num?)?.toInt(),
      latestReadyDay: (json['latest_ready_day'] as num?)?.toInt(),
      latestReadyPeriodEndUtc: json['latest_ready_period_end_utc']?.toString(),
      latestReadyCreatedAtUtc: json['latest_ready_created_at_utc']?.toString(),
      journalState: WellnessDayStatus.fromRaw(json['journal_state']?.toString()),
      pendingDaysCount: (json['pending_days_count'] as num?)?.toInt() ?? 0,
      processingDaysCount: (json['processing_days_count'] as num?)?.toInt() ?? 0,
      readyDaysCount: (json['ready_days_count'] as num?)?.toInt() ?? 0,
      noDataDaysCount: (json['no_data_days_count'] as num?)?.toInt() ?? 0,
      failedRetryableDaysCount:
          (json['failed_retryable_days_count'] as num?)?.toInt() ?? 0,
      hasRetryableError: json['has_retryable_error'] == true,
    );
  }
}
