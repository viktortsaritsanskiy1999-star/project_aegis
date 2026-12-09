import json
import logging
import re
import statistics
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models.health_measurement import HealthMeasurement
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.privacy import PrivacyLevel
from app.schemas.reports import (
    ClientMetricScalar,
    ClientUserWellnessReport,
    ClientWellnessDataQuality,
)
from app.schemas.wellness import (
    FIRST_DAY_PENDING_PLACEHOLDER,
    ActivitySummary,
    BloodPressureSummary,
    DeterministicHrEpisode,
    DeterministicSpO2Episode,
    DualWellnessRawEnvelope,
    HeartRateContextStats,
    HeartRateSummary,
    MeasurementGap,
    OtherWatchMetricsSummary,
    PatientTimezoneSetting,
    PostWorkoutRecoveryStats,
    ScalarMetricDistribution,
    SleepPhasesSummary,
    SleepSessionDetail,
    SleepSummary,
    SpO2ContextStats,
    SpO2Summary,
    UserWellnessNarrativeOutput,
    WellnessBiometricsSummary,
    WellnessCoverageSummary,
    WellnessDailyReport,
    WellnessDailyReportDetailResponse,
    WellnessDayStatus,
    WellnessJournalDayEntry,
    WellnessJournalResponse,
    WellnessJournalWeekGroup,
    WellnessModelOutput,
    WellnessPriorDayComparison,
    WellnessStatus,
    WellnessSyncStatusResponse,
    WellnessThresholdContext,
    WellnessTimeWindow,
    WellnessTriggerType,
    WorkoutSessionDetail,
)
from app.services.audit_trail_service import audit_scope
from app.services.consilium_prompts import (
    build_wellness_daily_analysis_prompt,
    build_wellness_dual_daily_analysis_prompt,
    build_wellness_user_daily_report_prompt,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiGatewayError,
    GeminiModelRole,
    resolve_gateway_report_model,
)
from app.services.weekly_consilium_service import (
    ConsiliumCycleInactiveError,
    WeeklyConsiliumService,
)

logger = logging.getLogger("aegis.wellness_daily")

WELLNESS_DAILY_REPORT_TYPE: str = "wellness_daily_report"
USER_WELLNESS_DAILY_REPORT_TYPE: str = "user_wellness_daily_report"
USER_WELLNESS_STATUS_REPORT_TYPE: str = "user_wellness_daily_status"
PATIENT_TIMEZONE_REPORT_TYPE: str = "patient_timezone"
DEFAULT_USER_TIMEZONE: str = "UTC"

# Deterministic physiological validation & episode detection constants (non-diagnostic monitoring bounds)
HR_VALID_MIN_BPM: int = 35
HR_VALID_MAX_BPM: int = 210
HR_ISOLATED_JUMP_ARTIFACT_BPM: int = 45
HR_ISOLATED_ARTIFACT_NEIGHBOR_MINUTES: float = 5.0
HR_EPISODE_MERGE_GAP_MINUTES: float = 15.0
HR_EPISODE_MIN_SAMPLES: int = 2

SPO2_VALID_MIN_PCT: int = 65
SPO2_VALID_MAX_PCT: int = 100
SPO2_LOW_OBSERVATION_THRESHOLD: int = 94
SPO2_EPISODE_MERGE_GAP_MINUTES: float = 15.0
SPO2_EPISODE_MIN_SAMPLES: int = 2

SIGNIFICANT_GAP_HOURS: float = 3.0


class WellnessDailyService:
    """
    Unified server-side WellnessDailyService (Stage 3 + Wellness Journal Backend Foundation).
    Computes deterministic physiological evidence from verified objective telemetry and manual
    measurements, then generates TWO logically independent, strictly segregated outputs:
      1. ATHENA Internal Report (`wellness_daily_report`, SERVER_ONLY, PROMPT A)
      2. User Wellness Report (`user_wellness_daily_report`, CLIENT_FACING, PROMPT B)

    Key Invariants:
    1. All numerical statistics, medians, deduplication, sleep/step reconciliation, coverage gaps,
       and HR/SpO2 episode detection are strictly deterministic Backend calculations.
    2. Never fabricates missing metrics and never treats absence of data as normal/healthy.
    3. NO_DATA reports are generated deterministically with STRICTLY 0 calls to Gemini.
    4. ATHENA's existing trigger schedule (confirmed wake-up or 12:00 local fallback) is preserved.
    5. A partial-day internal run (before 24h window completion) is NEVER published as a complete-day
       User Wellness Report.
    6. Completed-day dual runs generate BOTH reports in ONE Gemini Flash call, validating and
       persisting SERVER_ONLY and CLIENT_FACING independently so a User Report failure NEVER
       blocks ATHENA internal delivery.
    7. Mode 2 emergency rules, clinical thresholds, and Athena/Weekly Consilium flows remain intact.
    8. Active `cycle_id` strictly partitions Wellness Journal history (NEO starts fresh at
       Week 1 -> Day 1 -> pending while retaining previous cycles untouched on the server).
    """

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        journal_service: Optional[Any] = None,
        mode2_service: Optional[Any] = None,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.journal_service = journal_service
        self._mode2_service = mode2_service

        self.report_repo = ModelReportRepository(db)
        self.measurement_repo = HealthMeasurementRepository(db)
        self.cycle_repo = MedicalCycleRepository(db)
        self.weekly_service = WeeklyConsiliumService(
            db=db, gateway=self.gateway, now_provider=self.now_provider
        )

    @property
    def mode2_service(self) -> Any:
        if self._mode2_service is None:
            from app.services.mode2_vitals_service import Mode2VitalsMonitoringService

            self._mode2_service = Mode2VitalsMonitoringService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
        return self._mode2_service

    @mode2_service.setter
    def mode2_service(self, service: Any) -> None:
        self._mode2_service = service

    def _now_utc(self) -> datetime:
        dt = self.now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _parse_iso_utc(raw_value: Optional[str | datetime]) -> Optional[datetime]:
        if raw_value is None:
            return None
        if isinstance(raw_value, datetime):
            if raw_value.tzinfo is None:
                return raw_value.replace(tzinfo=timezone.utc)
            return raw_value.astimezone(timezone.utc)
        if not isinstance(raw_value, str) or not raw_value.strip():
            return None
        text = raw_value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _safe_zoneinfo(tz_name: Optional[str]) -> ZoneInfo:
        try:
            if tz_name and tz_name.strip():
                return ZoneInfo(tz_name.strip())
        except Exception:
            pass
        return ZoneInfo(DEFAULT_USER_TIMEZONE)

    @staticmethod
    def _format_local_date(dt_utc: datetime, tz_name: str) -> str:
        tz = WellnessDailyService._safe_zoneinfo(tz_name)
        return WellnessDailyService._ensure_utc(dt_utc).astimezone(tz).date().isoformat()

    # ==========================================================================
    # 1. TIMEZONE MANAGEMENT
    # ==========================================================================

    def save_patient_timezone(
        self,
        cycle_id: str,
        timezone_name: str,
        patient_id: Optional[str] = None,
        commit: bool = True,
    ) -> PatientTimezoneSetting:
        """
        Explicitly saves and validates the patient's local timezone.
        Stored under report_type='patient_timezone' (SERVER_ONLY).
        """
        clean_cycle = (cycle_id or "").strip()
        clean_tz = (timezone_name or "").strip()
        if not clean_cycle:
            raise ValueError("cycle_id must be non-empty.")
        if not clean_tz:
            raise ValueError("timezone_name must be non-empty.")

        try:
            ZoneInfo(clean_tz)
        except Exception as exc:
            raise ValueError(f"Invalid IANA timezone name: '{clean_tz}'.") from exc

        eff_patient_id = patient_id
        if not eff_patient_id:
            cycle = self.cycle_repo.get(clean_cycle)
            eff_patient_id = cycle.patient_id if cycle else "unknown"

        setting = PatientTimezoneSetting(
            cycle_id=clean_cycle,
            patient_id=eff_patient_id or "unknown",
            timezone=clean_tz,
            updated_at_utc=self._now_utc().isoformat(),
        )

        cycle = self.cycle_repo.get_fresh(clean_cycle)
        if cycle is not None and cycle.status != "active":
            if commit:
                self.db.rollback()
            raise ConsiliumCycleInactiveError(
                f"Cannot save wellness daily report for inactive cycle '{clean_cycle}' (status='{cycle.status}')."
            )

        self.report_repo.create_next_version(
            cycle_id=clean_cycle,
            model="aegis-patient-timezone",
            report_type=PATIENT_TIMEZONE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=setting.model_dump(),
            commit=commit,
        )
        return setting

    def get_patient_timezone(self, cycle_id: str) -> str:
        """
        Returns the explicitly stored patient timezone for cycle_id.
        Defaults to 'UTC' if no explicit setting exists.
        """
        clean_cycle = (cycle_id or "").strip()
        reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=PATIENT_TIMEZONE_REPORT_TYPE,
        )
        if reports:
            c = reports[0].content or {}
            tz_str = str(c.get("timezone") or "").strip()
            if tz_str:
                try:
                    ZoneInfo(tz_str)
                    return tz_str
                except Exception:
                    pass
        return DEFAULT_USER_TIMEZONE

    # ==========================================================================
    # 2. OBSERVATION WINDOW & TIME TRIGGERS
    # ==========================================================================

    def resolve_observation_window(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> Tuple[datetime, datetime]:
        """
        Resolves the 24-hour observation window [start_dt, end_dt) for (week, day)
        relative to schedule anchor T0: [T0 + k*24h, T0 + (k+1)*24h).
        Includes a 10-minute backward buffer for Week 1 Day 1.
        """
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            raise ValueError(
                f"Cannot resolve observation window for cycle '{cycle_id}': "
                "schedule anchor T0 has not been established."
            )

        offset_days = (calendar_week - 1) * 7 + (calendar_day - 1)
        start_dt = anchor_dt + timedelta(days=offset_days)
        end_dt = anchor_dt + timedelta(days=offset_days + 1)

        if calendar_week == 1 and calendar_day == 1:
            start_dt = anchor_dt - timedelta(minutes=10)

        return start_dt, end_dt

    def resolve_midday_fallback_utc(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> datetime:
        """
        Computes the exact UTC timestamp of 12:00:00 in the user's local timezone
        corresponding to the observation window of (calendar_week, calendar_day).
        """
        _, window_end = self.resolve_observation_window(
            cycle_id, calendar_week, calendar_day
        )
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            raise ValueError(
                f"Cannot resolve midday fallback for cycle '{cycle_id}': "
                "schedule anchor T0 has not been established."
            )
        offset_days = (calendar_week - 1) * 7 + (calendar_day - 1)
        nominal_start = anchor_dt + timedelta(days=offset_days)

        tz_name = self.get_patient_timezone(cycle_id)
        user_tz = ZoneInfo(tz_name)

        user_local_start = nominal_start.astimezone(user_tz)
        local_date = user_local_start.date()

        for day_offset in (0, 1, 2):
            cand_date = local_date + timedelta(days=day_offset)
            local_midday = datetime(
                cand_date.year,
                cand_date.month,
                cand_date.day,
                12,
                0,
                0,
                tzinfo=user_tz,
            )
            cand_utc = local_midday.astimezone(timezone.utc)
            if cand_utc > nominal_start:
                return cand_utc if cand_utc <= window_end else window_end

        return window_end

    # ==========================================================================
    # 3. TRIGGER EVALUATION: WAKE-UP VS MIDDAY FALLBACK
    # ==========================================================================

    @staticmethod
    def inspect_measurements_for_confirmed_wake_up(
        measurements: List[HealthMeasurement],
        window_start: datetime,
        window_end: datetime,
    ) -> Tuple[bool, Optional[datetime], Optional[Dict[str, Any]]]:
        """
        Inspects measurements to detect a confirmed awakening / sleep end event.
        STRICT RULE: An arbitrary first measurement (e.g. single pulse or BP point)
        is NEVER treated as wake-up if data is insufficient.
        """
        for m in measurements:
            meta = m.raw_metadata or {}
            if not isinstance(meta, dict):
                continue

            event_type = str(meta.get("event") or "").lower()
            if event_type in ("sleep_end", "wake_up", "awakening"):
                wake_dt = WellnessDailyService._parse_iso_utc(
                    meta.get("wake_up_time") or meta.get("sleep_end") or m.measured_at
                )
                return True, wake_dt or WellnessDailyService._ensure_utc(m.measured_at), meta

            phase = str(m.phase or "").lower()
            if phase in ("wake_up", "awakening"):
                return True, WellnessDailyService._ensure_utc(m.measured_at), meta

            if meta.get("sleep_end") or meta.get("wake_up_time"):
                wake_dt = WellnessDailyService._parse_iso_utc(
                    meta.get("wake_up_time") or meta.get("sleep_end")
                )
                if wake_dt:
                    return True, wake_dt, meta

            if "sleep_hours" in meta and (
                meta.get("status") == "completed" or meta.get("is_complete") is True
            ):
                return True, WellnessDailyService._ensure_utc(m.measured_at), meta

        return False, None, None

    def evaluate_trigger(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        as_of: Optional[datetime] = None,
    ) -> Optional[WellnessTriggerType]:
        """
        Evaluates whether daily internal Wellness analysis should run for (week, day).
        Returns WellnessTriggerType.WAKE_UP, WellnessTriggerType.SCHEDULED_MIDDAY, or None.
        """
        effective_now = self._ensure_utc(as_of) if as_of is not None else self._now_utc()
        nominal_start, nominal_end = self.resolve_observation_window(
            cycle_id, calendar_week, calendar_day
        )
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        offset_days = (calendar_week - 1) * 7 + (calendar_day - 1)
        day_anchor_start = (
            anchor_dt + timedelta(days=offset_days)
            if anchor_dt is not None
            else nominal_start
        )
        prev_rep = self.get_previous_daily_wellness_report(
            cycle_id, calendar_week, calendar_day
        )
        if prev_rep is not None and prev_rep.window and prev_rep.window.end_utc:
            prev_end = self._parse_iso_utc(prev_rep.window.end_utc)
            window_start = prev_end if prev_end is not None else nominal_start
        else:
            window_start = nominal_start

        if effective_now < max(window_start, day_anchor_start):
            return None

        measurements = self.gather_genuine_measurements(
            cycle_id=cycle_id,
            start_dt=window_start,
            end_dt=min(effective_now, nominal_end),
        )
        is_wake_up, _, _ = self.inspect_measurements_for_confirmed_wake_up(
            measurements, window_start, nominal_end
        )
        if is_wake_up:
            return WellnessTriggerType.WAKE_UP

        midday_utc = self.resolve_midday_fallback_utc(
            cycle_id, calendar_week, calendar_day
        )
        if effective_now >= midday_utc:
            return WellnessTriggerType.SCHEDULED_MIDDAY

        return None

    # ==========================================================================
    # 4. MEASUREMENT GATHERING, DEDUPLICATION & DEEP DETERMINISTIC EVIDENCE
    # ==========================================================================

    def gather_genuine_measurements(
        self,
        cycle_id: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> List[HealthMeasurement]:
        """
        Retrieves live, admissible biometric telemetry from HealthMeasurementRepository.
        Filters STRICTLY by normalized measurement timestamp [start_dt, end_dt) (never ingested_at),
        and strictly excludes simulated/test and historical records.
        """
        norm_start = self.measurement_repo._normalize_dt(start_dt)
        norm_end = self.measurement_repo._normalize_dt(end_dt)

        all_measurements = self.measurement_repo.list_by_cycle(
            cycle_id=cycle_id,
            is_historical=False,
            is_simulated=False,
            limit=0,
            measured_at_gte=start_dt,
            measured_at_lt=end_dt,
        )

        records_in_window: List[HealthMeasurement] = []
        for m in all_measurements:
            if not m.is_medically_admissible:
                continue
            m_dt = self.measurement_repo._normalize_dt(m.measured_at)
            if norm_start <= m_dt < norm_end:
                records_in_window.append(m)

        records_in_window.sort(
            key=lambda item: (
                self.measurement_repo._normalize_dt(item.measured_at),
                item.id or 0,
            )
        )
        return records_in_window

    def gather_window_measurement_audit(
        self,
        cycle_id: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> Tuple[List[HealthMeasurement], int, int]:
        """
        Returns (genuine_measurements, excluded_simulated_count, excluded_historical_count)
        within [start_dt, end_dt) measured_at window for deterministic provenance auditing.
        """
        norm_start = self.measurement_repo._normalize_dt(start_dt)
        norm_end = self.measurement_repo._normalize_dt(end_dt)

        all_cycle_records = self.measurement_repo.list_by_cycle(
            cycle_id=cycle_id,
            is_historical=None,
            is_simulated=None,
            limit=0,
            measured_at_gte=start_dt,
            measured_at_lt=end_dt,
        )

        genuine: List[HealthMeasurement] = []
        excluded_sim = 0
        excluded_hist = 0

        for m in all_cycle_records:
            m_dt = self.measurement_repo._normalize_dt(m.measured_at)
            if not (norm_start <= m_dt < norm_end):
                continue
            if m.is_simulated or (m.source or "").lower() in ("test_chip", "simulated"):
                excluded_sim += 1
                continue
            if m.is_historical:
                excluded_hist += 1
                continue
            genuine.append(m)

        genuine.sort(
            key=lambda item: (
                self.measurement_repo._normalize_dt(item.measured_at),
                item.id or 0,
            )
        )
        return genuine, excluded_sim, excluded_hist

    @staticmethod
    def _deduplicate_measurements(
        measurements: List[HealthMeasurement],
    ) -> Tuple[List[HealthMeasurement], int]:
        """
        Deterministically deduplicates measurement records by normalized measurement time,
        source, biometric values, phase, and metadata fingerprint (or idempotency_key),
        guaranteeing duplicate DB rows never inflate counts, steps, sleep, or skew medians.
        """
        seen_idem: Set[str] = set()
        seen_fingerprints: Set[Tuple[Any, ...]] = set()
        deduped: List[HealthMeasurement] = []
        ignored = 0

        for m in measurements:
            if m.is_simulated or (m.source or "").lower() in ("test_chip", "simulated") or m.is_historical:
                ignored += 1
                continue

            meta = m.raw_metadata if isinstance(m.raw_metadata, dict) else {}
            idem = meta.get("idempotency_key")
            if isinstance(idem, str) and idem.strip():
                idem_clean = idem.strip()
                if idem_clean in seen_idem:
                    ignored += 1
                    continue
                seen_idem.add(idem_clean)

            meta_norm = json.dumps(
                {k: v for k, v in meta.items() if k != "ingested_at"},
                sort_keys=True,
                default=str,
            )
            m_dt = WellnessDailyService._ensure_utc(m.measured_at).replace(microsecond=0)
            fp = (
                m_dt.isoformat(),
                (m.source or "unknown").lower(),
                m.pulse,
                m.systolic,
                m.diastolic,
                m.spo2,
                (m.phase or "standby").lower(),
                meta_norm,
            )
            if fp in seen_fingerprints:
                ignored += 1
                continue
            seen_fingerprints.add(fp)
            deduped.append(m)

        return deduped, ignored

    def _resolve_threshold_context(
        self,
        cycle_id: Optional[str],
        before_dt: Optional[datetime] = None,
    ) -> WellnessThresholdContext:
        """
        Read-only lookup of observation thresholds and resting pulse baseline from Mode 2.
        NEVER alters Mode 2 thresholds or emergency behavior.
        Cleanly declares unavailable/fallback provenance when Pro thresholds or prior baseline are missing.
        """
        if not cycle_id:
            return WellnessThresholdContext(
                source="unavailable",
                source_report_type="none",
                min_observation_bpm=45,
                max_observation_bpm=115,
                spike_delta_bpm=25,
                baseline_pulse_bpm=None,
                baseline_source="unavailable",
                spo2_low_observation_threshold=SPO2_LOW_OBSERVATION_THRESHOLD,
                diagnostic_interpretation_approved=False,
            )

        try:
            th = self.mode2_service.resolve_thresholds(cycle_id)
        except Exception:
            th = None

        baseline_bpm: Optional[int] = None
        baseline_source = "unavailable"
        try:
            # Only treat baseline as established from verified PRIOR telemetry before this window
            # (never bootstrap a day's own measurements as its own pre-existing baseline).
            has_prior_hr = True
            if before_dt is not None:
                from app.services.telemetry_aggregation_service import aggregate_hr_exact_stats

                norm_before = self.measurement_repo._normalize_dt(before_dt)
                prior_hr_stats = aggregate_hr_exact_stats(
                    self.db,
                    cycle_id,
                    is_historical=False,
                    is_simulated=False,
                    measured_at_lt=norm_before,
                    repo=self.measurement_repo,
                )
                has_prior_hr = bool(
                    prior_hr_stats is not None
                    and int(prior_hr_stats.get("sample_count") or 0) >= 3
                )
                if has_prior_hr and prior_hr_stats is not None and prior_hr_stats.get("median_bpm_exact") is not None:
                    baseline_bpm = int(round(float(prior_hr_stats["median_bpm_exact"])))
                    baseline_source = "verified_prior_cycle_history"
            else:
                sentinel = -1
                resolved_b = self.mode2_service.determine_baseline_pulse(
                    cycle_id, default_pulse=sentinel
                )
                if resolved_b != sentinel and 35 <= int(resolved_b) <= 180:
                    baseline_bpm = int(resolved_b)
                    baseline_source = "verified_cycle_history"
        except Exception:
            baseline_bpm = None
            baseline_source = "unavailable"

        if not isinstance(th, dict):
            return WellnessThresholdContext(
                source="unavailable",
                source_report_type="none",
                min_observation_bpm=45,
                max_observation_bpm=115,
                spike_delta_bpm=25,
                baseline_pulse_bpm=baseline_bpm,
                baseline_source=baseline_source,
                spo2_low_observation_threshold=SPO2_LOW_OBSERVATION_THRESHOLD,
                diagnostic_interpretation_approved=False,
            )

        src = th.get("source")
        normalized_src: Literal["pro", "fallback", "unavailable"] = (
            "pro" if src == "pro" else "fallback"
        )
        return WellnessThresholdContext(
            source=normalized_src,
            source_report_type=str(th.get("source_report_type") or "default_bounds"),
            min_observation_bpm=int(th.get("min_pessimum_bpm", 45)),
            max_observation_bpm=int(th.get("max_pessimum_bpm", 115)),
            spike_delta_bpm=int(th.get("max_spike_delta_bpm", 25)),
            baseline_pulse_bpm=baseline_bpm,
            baseline_source=baseline_source,
            spo2_low_observation_threshold=SPO2_LOW_OBSERVATION_THRESHOLD,
            diagnostic_interpretation_approved=False,
        )

    @staticmethod
    def _compute_hr_context_stats(values: List[int]) -> Optional[HeartRateContextStats]:
        if not values:
            return None
        return HeartRateContextStats(
            min_bpm=min(values),
            median_bpm=round(float(statistics.median(values)), 1),
            avg_bpm=round(sum(values) / len(values), 1),
            max_bpm=max(values),
            sample_count=len(values),
        )

    @staticmethod
    def _compute_spo2_context_stats(values: List[int]) -> Optional[SpO2ContextStats]:
        if not values:
            return None
        return SpO2ContextStats(
            min_spo2=min(values),
            median_spo2=round(float(statistics.median(values)), 1),
            avg_spo2=round(sum(values) / len(values), 1),
            max_spo2=max(values),
            sample_count=len(values),
        )

    @staticmethod
    def _compute_scalar_distribution(
        values: List[float],
        unit: str,
        is_device_estimate: bool = False,
    ) -> Optional[ScalarMetricDistribution]:
        if not values:
            return None
        return ScalarMetricDistribution(
            min_value=round(min(values), 2),
            median_value=round(float(statistics.median(values)), 2),
            avg_value=round(sum(values) / len(values), 2),
            max_value=round(max(values), 2),
            sample_count=len(values),
            unit=unit,
            is_device_estimate=is_device_estimate,
        )

    @staticmethod
    def _is_within_intervals(
        dt: datetime,
        intervals: List[Tuple[datetime, datetime]],
    ) -> bool:
        for start_dt, end_dt in intervals:
            if start_dt <= dt < end_dt:
                return True
        return False

    @staticmethod
    def _classify_hr_point_context(
        m: HealthMeasurement,
        m_dt_utc: datetime,
        user_tz: ZoneInfo,
        sleep_intervals: List[Tuple[datetime, datetime]],
    ) -> Literal[
        "workout",
        "post_workout_recovery",
        "sleep",
        "resting",
        "active",
        "daytime_unknown_activity",
        "nighttime_unknown_activity",
        "unknown",
    ]:
        meta = m.raw_metadata if isinstance(m.raw_metadata, dict) else {}
        phase = str(m.phase or "").lower().strip()
        meta_phase = str(meta.get("phase") or "").lower().strip()
        ctx = str(meta.get("context") or meta.get("activity_context") or "").lower().strip()
        event_str = str(meta.get("event") or "").lower().strip()

        if (
            phase == "workout"
            or meta_phase == "workout"
            or ctx in ("workout", "exercise", "training")
            or bool(meta.get("workout_type") or meta.get("sport"))
        ):
            return "workout"

        if (
            phase in ("recovery", "recovery_0_10", "recovery_10_50", "post_workout_recovery")
            or "recovery" in meta_phase
            or "recovery" in ctx
        ):
            return "post_workout_recovery"

        if (
            phase in ("sleep", "sleeping", "asleep")
            or meta_phase in ("sleep", "sleeping")
            or ctx in ("sleep", "sleeping", "asleep")
            or event_str in ("sleep", "sleep_sample")
            or WellnessDailyService._is_within_intervals(m_dt_utc, sleep_intervals)
        ):
            return "sleep"

        if ctx in ("resting", "rest", "sedentary", "seated", "lying") or phase == "resting":
            return "resting"

        if (
            ctx in ("active", "walking", "commuting", "light_activity")
            or phase in ("active", "walking")
            or (meta.get("activity_minutes") and int(meta.get("activity_minutes") or 0) > 0)
        ):
            return "active"

        local_hour = m_dt_utc.astimezone(user_tz).hour
        if local_hour >= 23 or local_hour < 7:
            return "nighttime_unknown_activity"
        return "daytime_unknown_activity"

    @staticmethod
    def _detect_hr_episodes_and_artifacts(
        hr_points: List[Tuple[datetime, int, str]],
        threshold_ctx: WellnessThresholdContext,
    ) -> Tuple[List[DeterministicHrEpisode], List[DeterministicHrEpisode], int, List[str]]:
        """
        Deterministic HR artifact filtering + sustained elevated/low episode detection.
        Rules:
        - Technical out-of-range (<35 or >210 bpm) -> isolated artifact, NEVER an episode.
        - Isolated single-point jump (>= 45 bpm from BOTH immediate neighbors within <= 5 min) ->
          isolated sensor artifact, NEVER an episode.
        - Sustained episode requires >= 2 valid threshold-crossing samples; adjacent crossings
          separated by <= 15 minutes in compatible context merge into one episode; crossings
          separated by > 15 minutes or normal readings form DISTINCT episodes.
        - Never uses diagnostic labels ('tachycardia'/'bradycardia'); emits
          'elevated_rate_observation' and 'low_rate_observation'.
        """
        isolated_artifacts = 0
        artifact_notes: List[str] = []
        valid_points: List[Tuple[datetime, int, str]] = []

        # Pass 1: filter technical outliers
        in_range_points: List[Tuple[datetime, int, str]] = []
        for dt, bpm, ctx in hr_points:
            if bpm < HR_VALID_MIN_BPM or bpm > HR_VALID_MAX_BPM:
                isolated_artifacts += 1
                artifact_notes.append(
                    f"Out-of-range heart rate reading {bpm} bpm at {dt.isoformat()} excluded from episode detection."
                )
            else:
                in_range_points.append((dt, bpm, ctx))

        # Pass 2: filter isolated single-point spike/drop sensor artifacts
        n = len(in_range_points)
        for idx, (dt, bpm, ctx) in enumerate(in_range_points):
            if 0 < idx < n - 1:
                prev_dt, prev_bpm, _ = in_range_points[idx - 1]
                next_dt, next_bpm, _ = in_range_points[idx + 1]
                gap_prev = (dt - prev_dt).total_seconds() / 60.0
                gap_next = (next_dt - dt).total_seconds() / 60.0
                if (
                    gap_prev <= HR_ISOLATED_ARTIFACT_NEIGHBOR_MINUTES
                    and gap_next <= HR_ISOLATED_ARTIFACT_NEIGHBOR_MINUTES
                    and abs(bpm - prev_bpm) >= HR_ISOLATED_JUMP_ARTIFACT_BPM
                    and abs(bpm - next_bpm) >= HR_ISOLATED_JUMP_ARTIFACT_BPM
                    and (
                        (bpm > prev_bpm and bpm > next_bpm)
                        or (bpm < prev_bpm and bpm < next_bpm)
                    )
                ):
                    isolated_artifacts += 1
                    artifact_notes.append(
                        f"Isolated single-point HR jump artifact ({bpm} bpm at {dt.isoformat()}, "
                        f"surrounded by {prev_bpm} and {next_bpm} bpm within {max(gap_prev, gap_next):.1f} min) "
                        "excluded from sustained episode detection."
                    )
                    continue
            valid_points.append((dt, bpm, ctx))

        high_thresh = threshold_ctx.max_observation_bpm or 115
        low_thresh = threshold_ctx.min_observation_bpm or 45
        if (
            threshold_ctx.baseline_pulse_bpm is not None
            and threshold_ctx.spike_delta_bpm is not None
        ):
            # Elevated resting threshold respects personal baseline + spike delta capped by max_observation_bpm
            effective_high_non_workout = min(
                high_thresh,
                max(100, threshold_ctx.baseline_pulse_bpm + threshold_ctx.spike_delta_bpm),
            )
        else:
            effective_high_non_workout = high_thresh

        def _extract_runs(
            direction: Literal["elevated_rate_observation", "low_rate_observation"]
        ) -> List[DeterministicHrEpisode]:
            runs: List[List[Tuple[datetime, int, str, int]]] = []
            current_run: List[Tuple[datetime, int, str, int]] = []

            for dt, bpm, ctx in valid_points:
                if direction == "elevated_rate_observation":
                    thresh = high_thresh if ctx == "workout" else effective_high_non_workout
                    is_match = bpm >= thresh
                else:
                    thresh = low_thresh
                    is_match = bpm <= thresh

                if is_match:
                    if not current_run:
                        current_run = [(dt, bpm, ctx, thresh)]
                    else:
                        last_dt, _, last_ctx, _ = current_run[-1]
                        gap_min = (dt - last_dt).total_seconds() / 60.0
                        same_regime = (last_ctx == "workout") == (ctx == "workout")
                        if gap_min <= HR_EPISODE_MERGE_GAP_MINUTES and same_regime:
                            current_run.append((dt, bpm, ctx, thresh))
                        else:
                            runs.append(current_run)
                            current_run = [(dt, bpm, ctx, thresh)]
                else:
                    if current_run:
                        runs.append(current_run)
                        current_run = []
            if current_run:
                runs.append(current_run)

            episodes: List[DeterministicHrEpisode] = []
            for run in runs:
                if len(run) < HR_EPISODE_MIN_SAMPLES:
                    # Single isolated crossing -> NOT a sustained episode
                    dt_single, bpm_single, ctx_single, th_single = run[0]
                    artifact_notes.append(
                        f"Single isolated {direction} reading ({bpm_single} bpm at {dt_single.isoformat()}, "
                        f"context={ctx_single}, threshold={th_single} bpm) did not meet sustained multi-sample criteria."
                    )
                    continue

                start_dt = run[0][0]
                end_dt = run[-1][0]
                duration_min = round(max(0.0, (end_dt - start_dt).total_seconds() / 60.0), 1)
                bpms = [p[1] for p in run]
                ctxs = [p[2] for p in run]
                dominant_ctx = min(set(ctxs), key=lambda c: (-ctxs.count(c), c))
                thresh_used = run[0][3]

                if len(run) >= 3 and duration_min >= 5.0:
                    conf: Literal["high", "moderate", "low"] = "high"
                elif len(run) >= 2 and duration_min >= 1.0:
                    conf = "moderate"
                else:
                    conf = "low"

                note_parts = []
                if dominant_ctx == "workout":
                    note_parts.append("Occurred during recorded workout context (physiological exertion response).")
                elif dominant_ctx == "sleep" and direction == "low_rate_observation":
                    note_parts.append("Repeated low heart rate readings during verified sleep interval.")
                elif dominant_ctx in ("daytime_unknown_activity", "nighttime_unknown_activity", "unknown"):
                    note_parts.append("Activity context was not explicitly confirmed by workout or sleep metadata.")

                episodes.append(
                    DeterministicHrEpisode(
                        episode_index=len(episodes) + 1,
                        direction=direction,
                        start_utc=start_dt.isoformat(),
                        end_utc=end_dt.isoformat(),
                        duration_minutes=duration_min,
                        sample_count=len(run),
                        peak_or_nadir_bpm=(
                            max(bpms) if direction == "elevated_rate_observation" else min(bpms)
                        ),
                        median_bpm=round(float(statistics.median(bpms)), 1),
                        context=dominant_ctx,  # type: ignore[arg-type]
                        confidence=conf,
                        threshold_used_bpm=thresh_used,
                        threshold_source=threshold_ctx.source,
                        notes=" ".join(note_parts) if note_parts else None,
                    )
                )
            return episodes

        elevated = _extract_runs("elevated_rate_observation")
        low = _extract_runs("low_rate_observation")
        return elevated, low, isolated_artifacts, artifact_notes

    @staticmethod
    def _analyze_spo2_series(
        spo2_points: List[Tuple[datetime, int, str]],
        user_tz: ZoneInfo,
    ) -> Optional[SpO2Summary]:
        if not spo2_points:
            return None

        all_vals = [p[1] for p in spo2_points]
        daytime_vals: List[int] = []
        nighttime_vals: List[int] = []
        nighttime_dts: List[datetime] = []
        valid_points: List[Tuple[datetime, int, str]] = []
        isolated_low_artifacts = 0
        uncertainty_notes: List[str] = []

        for dt, val, ctx in spo2_points:
            if val < SPO2_VALID_MIN_PCT or val > SPO2_VALID_MAX_PCT:
                isolated_low_artifacts += 1
                uncertainty_notes.append(
                    f"Out-of-range SpO2 reading {val}% at {dt.isoformat()} flagged as probable sensor artifact."
                )
                continue
            valid_points.append((dt, val, ctx))
            local_hour = dt.astimezone(user_tz).hour
            if ctx == "sleep" or local_hour >= 23 or local_hour < 7:
                nighttime_vals.append(val)
                nighttime_dts.append(dt)
            else:
                daytime_vals.append(val)

        # Determine monitoring mode deterministically (never call sparse spot SpO2 continuous!)
        monitoring_mode: Literal["none", "sparse_spot", "periodic", "continuous_nighttime"]
        if len(valid_points) == 0:
            monitoring_mode = "none"
        else:
            is_continuous_night = False
            if len(nighttime_dts) >= 8:
                night_span_hours = (nighttime_dts[-1] - nighttime_dts[0]).total_seconds() / 3600.0
                night_gaps = [
                    (nighttime_dts[i] - nighttime_dts[i - 1]).total_seconds() / 60.0
                    for i in range(1, len(nighttime_dts))
                ]
                median_gap_min = float(statistics.median(night_gaps)) if night_gaps else 999.0
                if night_span_hours >= 2.0 and median_gap_min <= 20.0:
                    is_continuous_night = True

            if is_continuous_night:
                monitoring_mode = "continuous_nighttime"
            elif len(valid_points) < 4:
                monitoring_mode = "sparse_spot"
                uncertainty_notes.append(
                    f"Only {len(valid_points)} spot SpO2 reading(s) recorded; does NOT represent continuous oxygen monitoring."
                )
            else:
                span_hours = (valid_points[-1][0] - valid_points[0][0]).total_seconds() / 3600.0
                if span_hours < 1.0:
                    monitoring_mode = "sparse_spot"
                    uncertainty_notes.append(
                        "SpO2 readings cover less than 1 hour; does NOT represent continuous daily saturation."
                    )
                else:
                    monitoring_mode = "periodic"

        # Detect sustained low-reading SpO2 episodes (<= 94% with >= 2 consecutive valid points within 15 min)
        runs: List[List[Tuple[datetime, int, str]]] = []
        cur: List[Tuple[datetime, int, str]] = []
        for dt, val, ctx in valid_points:
            if val <= SPO2_LOW_OBSERVATION_THRESHOLD:
                if not cur:
                    cur = [(dt, val, ctx)]
                else:
                    gap_min = (dt - cur[-1][0]).total_seconds() / 60.0
                    if gap_min <= SPO2_EPISODE_MERGE_GAP_MINUTES:
                        cur.append((dt, val, ctx))
                    else:
                        runs.append(cur)
                        cur = [(dt, val, ctx)]
            else:
                if cur:
                    runs.append(cur)
                    cur = []
        if cur:
            runs.append(cur)

        low_episodes: List[DeterministicSpO2Episode] = []
        for run in runs:
            if len(run) < SPO2_EPISODE_MIN_SAMPLES:
                isolated_low_artifacts += 1
                uncertainty_notes.append(
                    f"Single isolated low SpO2 reading ({run[0][1]}% at {run[0][0].isoformat()}) "
                    "cannot be confirmed as sustained desaturation (possible motion/sensor artifact)."
                )
                continue
            start_dt = run[0][0]
            end_dt = run[-1][0]
            dur_min = round(max(0.0, (end_dt - start_dt).total_seconds() / 60.0), 1)
            vals = [r[1] for r in run]
            ctxs = [r[2] for r in run]
            dom_ctx = min(set(ctxs), key=lambda c: (-ctxs.count(c), c))
            mapped_ctx: Literal["sleep", "nighttime", "daytime", "workout", "unknown"] = (
                "sleep"
                if dom_ctx == "sleep"
                else "workout"
                if dom_ctx == "workout"
                else "nighttime"
                if dom_ctx == "nighttime_unknown_activity"
                else "daytime"
                if dom_ctx in ("resting", "active", "daytime_unknown_activity")
                else "unknown"
            )
            conf: Literal["high", "moderate", "low"] = (
                "high"
                if (len(run) >= 3 and dur_min >= 3.0)
                else "moderate"
                if len(run) >= 2
                else "low"
            )
            low_episodes.append(
                DeterministicSpO2Episode(
                    episode_index=len(low_episodes) + 1,
                    start_utc=start_dt.isoformat(),
                    end_utc=end_dt.isoformat(),
                    duration_minutes=dur_min,
                    sample_count=len(run),
                    min_spo2=min(vals),
                    median_spo2=round(float(statistics.median(vals)), 1),
                    context=mapped_ctx,
                    confidence=conf,
                    threshold_used_spo2=SPO2_LOW_OBSERVATION_THRESHOLD,
                    notes="Sustained wearable low-SpO2 observation requiring contextual verification; not a clinical diagnosis of hypoxemia or sleep apnea.",
                )
            )

        valid_spo2_vals = [p[1] for p in valid_points]
        return SpO2Summary(
            min_spo2=min(all_vals),
            avg_spo2=round(sum(all_vals) / len(all_vals), 1),
            max_spo2=max(all_vals),
            sample_count=len(all_vals),
            median_spo2=round(float(statistics.median(all_vals)), 1),
            daytime=WellnessDailyService._compute_spo2_context_stats(daytime_vals),
            nighttime=WellnessDailyService._compute_spo2_context_stats(nighttime_vals),
            monitoring_mode=monitoring_mode,
            low_reading_episodes=low_episodes,
            isolated_low_artifacts=isolated_low_artifacts,
            sensor_uncertainty_notes=uncertainty_notes,
            valid_min_spo2=min(valid_spo2_vals) if valid_spo2_vals else None,
            valid_max_spo2=max(valid_spo2_vals) if valid_spo2_vals else None,
            valid_median_spo2=(
                round(float(statistics.median(valid_spo2_vals)), 1)
                if valid_spo2_vals
                else None
            ),
            valid_avg_spo2=(
                round(sum(valid_spo2_vals) / len(valid_spo2_vals), 1)
                if valid_spo2_vals
                else None
            ),
            valid_sample_count=len(valid_spo2_vals),
        )

    def _compute_prior_days_comparison(
        self,
        cycle_id: Optional[str],
        calendar_week: Optional[int],
        calendar_day: Optional[int],
        hr_summary: Optional[HeartRateSummary],
        sleep_summary: Optional[SleepSummary],
        activity_summary: Optional[ActivitySummary],
        spo2_summary: Optional[SpO2Summary],
    ) -> Optional[WellnessPriorDayComparison]:
        """
        Deterministically compares current day metrics against up to 3 most recent prior
        READY WellnessDailyReports in the SAME active cycle_id (never crossing NEO cycles).
        """
        if not cycle_id or not calendar_week or not calendar_day:
            return None

        current_idx = (calendar_week - 1) * 7 + calendar_day
        all_reports = self.list_wellness_reports(cycle_id)
        prior_ready: List[WellnessDailyReport] = [
            r
            for r in all_reports
            if r.status == WellnessStatus.READY
            and ((r.calendar_week - 1) * 7 + r.calendar_day) < current_idx
        ]
        if not prior_ready:
            return WellnessPriorDayComparison(
                comparable_days_count=0,
                longitudinal_notes=[
                    "No comparable prior valid observation days in the active cycle yet."
                ],
            )

        recent_prior = prior_ready[-3:]
        labels = [f"W{r.calendar_week}D{r.calendar_day}" for r in recent_prior]

        prior_medians: List[float] = []
        prior_resting_medians: List[float] = []
        prior_sleep: List[float] = []
        prior_steps: List[int] = []
        prior_min_spo2: List[int] = []

        for pr in recent_prior:
            fs = pr.factual_summary
            if fs.heart_rate is not None:
                val = fs.heart_rate.median_bpm if fs.heart_rate.median_bpm is not None else fs.heart_rate.avg_bpm
                prior_medians.append(float(val))
                if fs.heart_rate.resting is not None:
                    prior_resting_medians.append(float(fs.heart_rate.resting.median_bpm))
            if fs.sleep is not None and fs.sleep.sleep_hours > 0:
                prior_sleep.append(float(fs.sleep.sleep_hours))
            if fs.activity is not None and fs.activity.step_count is not None:
                prior_steps.append(int(fs.activity.step_count))
            if fs.spo2 is not None:
                prior_min_spo2.append(int(fs.spo2.min_spo2))

        notes: List[str] = []
        prior_med_avg = round(sum(prior_medians) / len(prior_medians), 1) if prior_medians else None
        cur_med = (
            hr_summary.median_bpm
            if (hr_summary and hr_summary.median_bpm is not None)
            else (hr_summary.avg_bpm if hr_summary else None)
        )
        med_delta = (
            round(cur_med - prior_med_avg, 1)
            if (cur_med is not None and prior_med_avg is not None)
            else None
        )
        if med_delta is not None and abs(med_delta) >= 5.0:
            notes.append(
                f"Daily median pulse shifted by {med_delta:+.1f} bpm relative to recent prior average ({prior_med_avg} bpm)."
            )

        prior_rest_avg = (
            round(sum(prior_resting_medians) / len(prior_resting_medians), 1)
            if prior_resting_medians
            else None
        )
        cur_rest = (
            hr_summary.resting.median_bpm
            if (hr_summary and hr_summary.resting is not None)
            else None
        )
        rest_delta = (
            round(cur_rest - prior_rest_avg, 1)
            if (cur_rest is not None and prior_rest_avg is not None)
            else None
        )

        prior_sleep_avg = round(sum(prior_sleep) / len(prior_sleep), 2) if prior_sleep else None
        sleep_delta = (
            round(sleep_summary.sleep_hours - prior_sleep_avg, 2)
            if (sleep_summary and sleep_summary.sleep_hours > 0 and prior_sleep_avg is not None)
            else None
        )
        if sleep_delta is not None and abs(sleep_delta) >= 1.0:
            notes.append(
                f"Sleep duration changed by {sleep_delta:+.2f} h relative to recent prior average ({prior_sleep_avg} h)."
            )

        prior_steps_avg = round(sum(prior_steps) / len(prior_steps), 1) if prior_steps else None
        steps_delta = (
            int(round(activity_summary.step_count - prior_steps_avg))
            if (
                activity_summary
                and activity_summary.step_count is not None
                and prior_steps_avg is not None
            )
            else None
        )

        prior_spo2_avg = round(sum(prior_min_spo2) / len(prior_min_spo2), 1) if prior_min_spo2 else None
        spo2_delta = (
            round(spo2_summary.min_spo2 - prior_spo2_avg, 1)
            if (spo2_summary is not None and prior_spo2_avg is not None)
            else None
        )

        return WellnessPriorDayComparison(
            comparable_days_count=len(recent_prior),
            prior_days_window_labels=labels,
            prior_median_bpm_avg=prior_med_avg,
            median_bpm_delta=med_delta,
            prior_resting_median_bpm_avg=prior_rest_avg,
            resting_median_bpm_delta=rest_delta,
            prior_sleep_hours_avg=prior_sleep_avg,
            sleep_hours_delta=sleep_delta,
            prior_step_count_avg=prior_steps_avg,
            step_count_delta=steps_delta,
            prior_min_spo2_avg=prior_spo2_avg,
            min_spo2_delta=spo2_delta,
            longitudinal_notes=notes,
        )

    def build_factual_biometrics_summary(
        self,
        measurements: List[HealthMeasurement],
        mode2_episodes: Optional[List[Any]] = None,
        *,
        window_start: Optional[datetime] = None,
        window_end: Optional[datetime] = None,
        user_timezone: str = DEFAULT_USER_TIMEZONE,
        cycle_id: Optional[str] = None,
        calendar_week: Optional[int] = None,
        calendar_day: Optional[int] = None,
        excluded_simulated_count: int = 0,
        excluded_historical_count: int = 0,
    ) -> WellnessBiometricsSummary:
        """
        Builds a deep, strictly deterministic factual evidence package from verified measurements.
        All medians, context breakdowns, deduplication, sleep/step reconciliation, coverage gaps,
        and HR/SpO2 episode detection happen deterministically in Backend Python before any AI call.
        """
        deduped, dup_ignored = self._deduplicate_measurements(measurements)
        user_tz = self._safe_zoneinfo(user_timezone)
        threshold_ctx = self._resolve_threshold_context(cycle_id, before_dt=window_start)

        sources_seen: Set[str] = set()
        questionable_count = 0

        # Pass A: Extract deduplicated Sleep sessions first so HR/SpO2 inside sleep intervals can be tagged accurately
        sleep_sessions_by_key: Dict[str, SleepSessionDetail] = {}
        sleep_intervals: List[Tuple[datetime, datetime]] = []
        duplicate_sleep_ignored = 0
        sleep_quality: Optional[str] = None
        sleep_score_val: Optional[float] = None
        phases_deep: Optional[float] = None
        phases_rem: Optional[float] = None
        phases_light: Optional[float] = None
        phases_awake: Optional[float] = None
        awakenings_count: Optional[int] = None
        is_wake_up = False
        earliest_sleep_start: Optional[datetime] = None
        latest_sleep_end: Optional[datetime] = None
        raw_sleep_start_iso: Optional[str] = None
        raw_sleep_end_iso: Optional[str] = None

        for m in deduped:
            meta = m.raw_metadata if isinstance(m.raw_metadata, dict) else {}
            m_dt_utc = self._ensure_utc(m.measured_at)
            event_str = str(meta.get("event") or "").lower()
            phase_str = str(m.phase or "").lower()

            if event_str in ("sleep_end", "wake_up", "awakening") or phase_str in ("wake_up", "awakening"):
                is_wake_up = True

            if "quality" in meta and meta.get("quality") and not sleep_quality:
                sleep_quality = str(meta["quality"])
            if "sleep_score" in meta and meta.get("sleep_score") is not None:
                try:
                    raw_ss = meta["sleep_score"]
                    if not isinstance(raw_ss, bool):
                        sleep_score_val = round(float(raw_ss), 1)
                except (ValueError, TypeError):
                    pass
            if "deep_hours" in meta and meta.get("deep_hours") is not None:
                try:
                    phases_deep = float(meta["deep_hours"])
                except (ValueError, TypeError):
                    pass
            if "rem_hours" in meta and meta.get("rem_hours") is not None:
                try:
                    phases_rem = float(meta["rem_hours"])
                except (ValueError, TypeError):
                    pass
            if "light_hours" in meta and meta.get("light_hours") is not None:
                try:
                    phases_light = float(meta["light_hours"])
                except (ValueError, TypeError):
                    pass
            if "awake_hours" in meta and meta.get("awake_hours") is not None:
                try:
                    phases_awake = float(meta["awake_hours"])
                except (ValueError, TypeError):
                    pass
            if "awakenings" in meta or "awakenings_count" in meta or "interruptions" in meta:
                raw_awk = (
                    meta.get("awakenings")
                    if "awakenings" in meta
                    else meta.get("awakenings_count")
                    if "awakenings_count" in meta
                    else meta.get("interruptions")
                )
                try:
                    if raw_awk is not None:
                        awakenings_count = max(awakenings_count or 0, int(raw_awk))
                except (ValueError, TypeError):
                    pass

            has_sleep_payload = (
                "sleep_hours" in meta
                or "sleep_start" in meta
                or "sleep_end" in meta
                or event_str in ("sleep_end", "wake_up", "awakening")
            )
            if has_sleep_payload:
                s_start_str = str(meta["sleep_start"]) if meta.get("sleep_start") else None
                s_end_str = str(meta["sleep_end"]) if meta.get("sleep_end") else None
                if not s_end_str and (
                    event_str in ("sleep_end", "wake_up", "awakening")
                    or phase_str in ("wake_up", "awakening")
                ):
                    s_end_str = m_dt_utc.isoformat()

                s_start_dt = self._parse_iso_utc(s_start_str)
                s_end_dt = self._parse_iso_utc(s_end_str)

                dur_hours: Optional[float] = None
                if "sleep_hours" in meta and meta.get("sleep_hours") is not None:
                    try:
                        dur_hours = max(0.0, float(meta["sleep_hours"]))
                    except (ValueError, TypeError):
                        dur_hours = None
                elif s_start_dt and s_end_dt and s_end_dt > s_start_dt:
                    dur_hours = round((s_end_dt - s_start_dt).total_seconds() / 3600.0, 2)

                if s_start_dt and not s_end_dt and dur_hours is not None and dur_hours > 0:
                    s_end_dt = s_start_dt + timedelta(hours=dur_hours)
                elif s_end_dt and not s_start_dt and dur_hours is not None and dur_hours > 0:
                    s_start_dt = s_end_dt - timedelta(hours=dur_hours)

                if s_start_str and not raw_sleep_start_iso:
                    raw_sleep_start_iso = s_start_str
                if s_end_str and not raw_sleep_end_iso:
                    raw_sleep_end_iso = s_end_str

                if dur_hours is not None:
                    # Deduplication key: explicit sleep_session_id OR normalized (start, end, duration)
                    explicit_sid = meta.get("sleep_session_id") or meta.get("session_key")
                    if explicit_sid:
                        sess_key = f"sid:{str(explicit_sid).strip()}"
                    elif s_start_dt and s_end_dt:
                        # Round to 5-minute buckets so repeated syncs of the same sleep session collapse
                        st_bucket = int(s_start_dt.timestamp() // 300)
                        en_bucket = int(s_end_dt.timestamp() // 300)
                        sess_key = f"iv:{st_bucket}:{en_bucket}"
                    else:
                        # Same-day identical sleep_hours report without explicit start/end -> deduplicate by local date + rounded hours
                        local_d = m_dt_utc.astimezone(user_tz).date().isoformat()
                        sess_key = f"dur:{local_d}:{round(dur_hours, 2)}"

                    if sess_key in sleep_sessions_by_key:
                        duplicate_sleep_ignored += 1
                    else:
                        # Also check significant overlap (>75%) with an existing interval to prevent double-counting
                        is_overlap_dup = False
                        if s_start_dt and s_end_dt and s_end_dt > s_start_dt:
                            for ex_start, ex_end in sleep_intervals:
                                ov_start = max(s_start_dt, ex_start)
                                ov_end = min(s_end_dt, ex_end)
                                if ov_end > ov_start:
                                    ov_sec = (ov_end - ov_start).total_seconds()
                                    cur_sec = (s_end_dt - s_start_dt).total_seconds()
                                    if cur_sec > 0 and (ov_sec / cur_sec) >= 0.75:
                                        is_overlap_dup = True
                                        break
                        if is_overlap_dup:
                            duplicate_sleep_ignored += 1
                        else:
                            sleep_sessions_by_key[sess_key] = SleepSessionDetail(
                                session_key=sess_key,
                                sleep_start_utc=s_start_dt.isoformat() if s_start_dt else s_start_str,
                                sleep_end_utc=s_end_dt.isoformat() if s_end_dt else s_end_str,
                                duration_hours=round(dur_hours, 2),
                                is_confirmed_wake_up=bool(
                                    event_str in ("sleep_end", "wake_up", "awakening")
                                    or phase_str in ("wake_up", "awakening")
                                    or meta.get("status") == "completed"
                                    or meta.get("is_complete") is True
                                ),
                            )
                            if s_start_dt and s_end_dt and s_end_dt > s_start_dt:
                                sleep_intervals.append((s_start_dt, s_end_dt))
                            if s_start_dt and (earliest_sleep_start is None or s_start_dt < earliest_sleep_start):
                                earliest_sleep_start = s_start_dt
                            if s_end_dt and (latest_sleep_end is None or s_end_dt > latest_sleep_end):
                                latest_sleep_end = s_end_dt

        # Pass B: Extract HR, BP, SpO2, Activity (steps incremental vs cumulative, workouts), Other Watch Metrics
        pulse_vals: List[int] = []
        hr_points: List[Tuple[datetime, int, str]] = []
        resting_hr: List[int] = []
        daytime_hr: List[int] = []
        nighttime_hr: List[int] = []
        sleep_hr: List[int] = []
        active_hr: List[int] = []
        workout_hr: List[int] = []
        recovery_hr: List[int] = []
        recovery_points: List[Tuple[datetime, int]] = []

        sys_vals: List[int] = []
        dia_vals: List[int] = []

        spo2_points: List[Tuple[datetime, int, str]] = []
        sleep_spo2_vals: List[int] = []

        # Step reconciliation (cumulative vs incremental)
        cumulative_steps_records: List[Tuple[datetime, int, Optional[str]]] = []
        incremental_steps_seen: Set[Tuple[Any, ...]] = set()
        incremental_steps_sum = 0
        has_incremental_steps = False
        duplicate_step_records_ignored = 0

        # Active minutes & sedentary
        active_minutes_seen: Set[Tuple[Any, ...]] = set()
        total_active_mins = 0
        has_activity_mins = False
        sedentary_minutes_vals: List[int] = []

        # Workouts
        workout_groups: Dict[str, Dict[str, Any]] = {}
        detected_workout_types: List[str] = []

        # Conditional secondary watch metrics & HR-04 Phase 3 Virtual Metric Shelves
        hrv_vals: List[float] = []
        resp_vals: List[float] = []
        skin_temp_vals: List[float] = []
        stress_vals: List[float] = []
        extra_metric_buckets: Dict[str, Tuple[str, List[float]]] = {}
        # Additive interval/event metrics (deduplicated strictly by external_record_id / bucket key;
        # Backend computes total_value deterministically so AI never sums raw/cumulative values)
        additive_metric_keys = frozenset({
            "active_calories_kcal",
            "total_calories_kcal",
            "distance_meters",
            "active_time_seconds",
            "floors_climbed",
            "water_intake_ml",
            "nutrition_calories_kcal",
            "nutrition_total_fat_g",
            "nutrition_saturated_fat_g",
            "nutrition_polysaturated_fat_g",
            "nutrition_monosaturated_fat_g",
            "nutrition_trans_fat_g",
            "nutrition_carbohydrate_g",
            "nutrition_dietary_fiber_g",
            "nutrition_sugar_g",
            "nutrition_protein_g",
            "nutrition_cholesterol_mg",
            "nutrition_sodium_mg",
            "nutrition_potassium_mg",
            "nutrition_vitamin_a_pct",
            "nutrition_vitamin_a_ug",
            "nutrition_vitamin_c_pct",
            "nutrition_vitamin_c_mg",
            "nutrition_calcium_mg",
            "nutrition_iron_mg",
            "nutrition_caffeine_mg",
        })
        additive_metric_seen: Dict[str, set[str]] = {}
        non_additive_latest_by_day: Dict[Tuple[str, str], Tuple[datetime, str, float]] = {}

        # HR-04 Phase 3 Source-Switch Anti-Double-Counting:
        # When both Samsung Health Data SDK (`shds:`) and Health Connect (`hc:`) supply additive
        # activity/steps/floors/calories/water/nutrition buckets on the same local day, deterministically
        # prefer `samsung_health_data_sdk` for that (local_day, family) so source switching never doubles totals.
        def _record_origin_tag(md: Dict[str, Any]) -> str:
            t_orig = str(md.get("transport_origin") or "").strip().lower()
            if t_orig in ("samsung_health_data_sdk", "health_connect", "samsung_health_sensor_sdk"):
                return t_orig
            ext = str(md.get("external_record_id") or md.get("hc_record_id") or "").strip().lower()
            if ext.startswith("shds:"):
                return "samsung_health_data_sdk"
            if ext.startswith("hc:") or md.get("hc_record_id"):
                return "health_connect"
            if ext.startswith("wsdk:"):
                return "samsung_health_sensor_sdk"
            return "other"

        shds_day_families: Set[Tuple[str, str]] = set()
        for m in deduped:
            meta_pre = m.raw_metadata if isinstance(m.raw_metadata, dict) else {}
            if _record_origin_tag(meta_pre) != "samsung_health_data_sdk":
                continue
            lday = self._ensure_utc(m.measured_at).astimezone(user_tz).date().isoformat()
            em_pre = meta_pre.get("extra_metrics") if isinstance(meta_pre.get("extra_metrics"), dict) else {}
            if any(k in meta_pre for k in ("steps", "daily_steps", "cumulative_steps", "step_count")):
                shds_day_families.add((lday, "steps"))
            if "active_calories_kcal" in em_pre:
                shds_day_families.add((lday, "active_calories_kcal"))
            if "total_calories_kcal" in em_pre:
                shds_day_families.add((lday, "total_calories_kcal"))
            is_exercise_row = (
                str(meta_pre.get("canonical_metric") or "").strip().lower() == "exercise_session"
                or bool(meta_pre.get("workout_session_id"))
            )
            if is_exercise_row:
                shds_day_families.add((lday, "exercise_session"))
            if not is_exercise_row and ("distance_meters" in meta_pre or "distance_meters" in em_pre):
                shds_day_families.add((lday, "distance_meters"))
            if not is_exercise_row and ("active_time_seconds" in meta_pre or "active_time_seconds" in em_pre):
                shds_day_families.add((lday, "active_time_seconds"))
            if "floors_climbed" in meta_pre or "floors_climbed" in em_pre:
                shds_day_families.add((lday, "floors_climbed"))
            if "water_intake_ml" in meta_pre or "water_intake_ml" in em_pre:
                shds_day_families.add((lday, "water_intake_ml"))
            if isinstance(meta_pre.get("nutrition"), dict):
                shds_day_families.add((lday, "nutrition"))

        def _record_extra_metric(
            ek_str: str,
            val_num: float,
            unit_lbl: str,
            ext_rec_id: str,
            m_dt: datetime,
            origin_tag: str,
            local_day_str: str,
        ) -> None:
            if ek_str in additive_metric_keys:
                fam = "nutrition" if ek_str.startswith("nutrition_") else ek_str
                if origin_tag == "health_connect" and (local_day_str, fam) in shds_day_families:
                    return
                dedup_token = (
                    f"rid:{ext_rec_id}"
                    if ext_rec_id
                    else f"ts:{int(m_dt.timestamp())}:{round(val_num, 2)}"
                )
                seen_set = additive_metric_seen.setdefault(ek_str, set())
                if dedup_token in seen_set:
                    return
                seen_set.add(dedup_token)
            _, bucket = extra_metric_buckets.setdefault(ek_str, (unit_lbl, []))
            bucket.append(val_num)

        for m in deduped:
            src = m.source or "unknown"
            sources_seen.add(src)
            m_dt_utc = self._ensure_utc(m.measured_at)
            meta = m.raw_metadata if isinstance(m.raw_metadata, dict) else {}
            origin_tag = _record_origin_tag(meta)
            local_day_str = m_dt_utc.astimezone(user_tz).date().isoformat()
            ext_rec_id = str(
                meta.get("hc_record_id") or meta.get("external_record_id") or ""
            ).strip()
            point_ctx = self._classify_hr_point_context(m, m_dt_utc, user_tz, sleep_intervals)
            local_hour = m_dt_utc.astimezone(user_tz).hour

            # Heart rate
            if m.pulse is not None:
                pulse_vals.append(m.pulse)
                hr_points.append((m_dt_utc, m.pulse, point_ctx))
                if m.pulse < HR_VALID_MIN_BPM or m.pulse > HR_VALID_MAX_BPM:
                    questionable_count += 1
                else:
                    if point_ctx == "workout":
                        workout_hr.append(m.pulse)
                    elif point_ctx == "post_workout_recovery":
                        recovery_hr.append(m.pulse)
                        recovery_points.append((m_dt_utc, m.pulse))
                    elif point_ctx == "sleep":
                        sleep_hr.append(m.pulse)
                    elif point_ctx == "resting":
                        resting_hr.append(m.pulse)
                    elif point_ctx == "active":
                        active_hr.append(m.pulse)

                    if local_hour >= 23 or local_hour < 7:
                        nighttime_hr.append(m.pulse)
                    elif point_ctx != "sleep":
                        daytime_hr.append(m.pulse)

            # Blood pressure
            if m.systolic is not None and m.diastolic is not None:
                sys_vals.append(m.systolic)
                dia_vals.append(m.diastolic)
                if m.systolic < 65 or m.systolic > 250 or m.diastolic < 35 or m.diastolic > 150:
                    questionable_count += 1
            elif m.systolic is not None:
                sys_vals.append(m.systolic)
            elif m.diastolic is not None:
                dia_vals.append(m.diastolic)

            # SpO2
            if m.spo2 is not None:
                spo2_points.append((m_dt_utc, m.spo2, point_ctx))
                if m.spo2 < SPO2_VALID_MIN_PCT or m.spo2 > SPO2_VALID_MAX_PCT:
                    questionable_count += 1
                elif point_ctx == "sleep":
                    sleep_spo2_vals.append(m.spo2)

            # Steps (strictly distinguish cumulative daily counters vs incremental intervals)
            raw_steps = None
            is_cumulative = False
            if "daily_steps" in meta or "cumulative_steps" in meta:
                raw_steps = meta.get("daily_steps") if "daily_steps" in meta else meta.get("cumulative_steps")
                is_cumulative = True
            elif "steps" in meta or "step_count" in meta:
                raw_steps = meta.get("steps") if "steps" in meta else meta.get("step_count")
                mode_str = str(
                    meta.get("steps_mode")
                    or meta.get("step_counter_type")
                    or meta.get("counter_type")
                    or ""
                ).lower().strip()
                if mode_str in ("cumulative", "daily_total", "total", "running_total") or meta.get("is_cumulative") is True:
                    is_cumulative = True

            if raw_steps is not None:
                if origin_tag == "health_connect" and (local_day_str, "steps") in shds_day_families:
                    raw_steps = None
            if raw_steps is not None:
                try:
                    if isinstance(raw_steps, bool):
                        raise TypeError("bool steps rejected")
                    step_int = int(raw_steps)
                    if step_int >= 0:
                        if is_cumulative:
                            counter_day = str(
                                meta.get("steps_date")
                                or local_day_str
                            )
                            cumulative_steps_records.append((m_dt_utc, step_int, counter_day))
                        else:
                            rec_id = (
                                meta.get("step_record_id")
                                or meta.get("external_record_id")
                                or meta.get("record_id")
                                or meta.get("sample_id")
                            )
                            w_s = meta.get("steps_window_start") or meta.get("window_start")
                            w_e = meta.get("steps_window_end") or meta.get("window_end")
                            if rec_id:
                                step_key: Tuple[Any, ...] = ("rid", str(rec_id))
                            elif w_s or w_e:
                                step_key = ("win", str(w_s), str(w_e), step_int)
                            else:
                                # Deduplicate identical incremental step counts at the same timestamp minute
                                step_key = (
                                    "ts",
                                    m_dt_utc.replace(second=0, microsecond=0).isoformat(),
                                    step_int,
                                )
                            if step_key in incremental_steps_seen:
                                duplicate_step_records_ignored += 1
                            else:
                                incremental_steps_seen.add(step_key)
                                incremental_steps_sum += step_int
                                has_incremental_steps = True
                except (ValueError, TypeError):
                    pass

            skip_hc_overlapping_exercise = (
                origin_tag == "health_connect"
                and m.pulse is None
                and (local_day_str, "exercise_session") in shds_day_families
                and (
                    str(meta.get("canonical_metric") or "").strip().lower() == "exercise_session"
                    or bool(meta.get("workout_session_id"))
                    or bool(meta.get("workout_type") or meta.get("sport"))
                )
            )

            # Active minutes (deduplicated per workout session or timestamp minute)
            if not skip_hc_overlapping_exercise and ("activity_minutes" in meta or "active_minutes" in meta):
                raw_act = (
                    meta.get("activity_minutes")
                    if "activity_minutes" in meta
                    else meta.get("active_minutes")
                )
                try:
                    val_act = int(raw_act or 0)
                    w_sid = m.session_id or meta.get("workout_session_id")
                    if meta.get("activity_record_id"):
                        act_key: Tuple[Any, ...] = ("rid", str(meta["activity_record_id"]))
                    elif w_sid and (point_ctx == "workout" or meta.get("workout_type") or meta.get("sport")):
                        act_key = ("ws", str(w_sid), val_act)
                    else:
                        act_key = (
                            "ts",
                            m_dt_utc.replace(second=0, microsecond=0).isoformat(),
                            val_act,
                        )
                    if act_key not in active_minutes_seen:
                        active_minutes_seen.add(act_key)
                        total_active_mins += val_act
                        has_activity_mins = True
                except (ValueError, TypeError):
                    pass

            # Sedentary minutes (ONLY if genuinely reported by source)
            if "sedentary_minutes" in meta or "inactivity_minutes" in meta:
                raw_sed = (
                    meta.get("sedentary_minutes")
                    if "sedentary_minutes" in meta
                    else meta.get("inactivity_minutes")
                )
                try:
                    if raw_sed is not None:
                        sedentary_minutes_vals.append(int(raw_sed))
                except (ValueError, TypeError):
                    pass

            # Workout session tracking
            w_type = meta.get("workout_type") or meta.get("sport")
            if not skip_hc_overlapping_exercise and w_type and str(w_type) not in detected_workout_types:
                detected_workout_types.append(str(w_type))
            if not skip_hc_overlapping_exercise and (point_ctx == "workout" or w_type):
                w_key = str(
                    m.session_id
                    or meta.get("workout_session_id")
                    or (f"{w_type}_{m_dt_utc.astimezone(user_tz).date().isoformat()}" if w_type else "workout_default")
                )
                grp = workout_groups.setdefault(
                    w_key,
                    {
                        "workout_type": str(w_type or "workout"),
                        "start_dt": m_dt_utc,
                        "end_dt": m_dt_utc,
                        "pulses": [],
                        "duration_minutes": None,
                        "source_confirmed": True,
                    },
                )
                if w_type and grp["workout_type"] == "workout":
                    grp["workout_type"] = str(w_type)
                if m_dt_utc < grp["start_dt"]:
                    grp["start_dt"] = m_dt_utc
                if m_dt_utc > grp["end_dt"]:
                    grp["end_dt"] = m_dt_utc
                if m.pulse is not None and HR_VALID_MIN_BPM <= m.pulse <= HR_VALID_MAX_BPM:
                    grp["pulses"].append(m.pulse)
                if "workout_duration_minutes" in meta and meta.get("workout_duration_minutes") is not None:
                    try:
                        grp["duration_minutes"] = float(meta["workout_duration_minutes"])
                    except (ValueError, TypeError):
                        pass

            # Conditional secondary watch metrics (HRV, respiratory rate, skin temp, stress)
            for hrv_k in ("hrv_rmssd_ms", "hrv_ms", "rmssd_ms", "hrv"):
                if hrv_k in meta and meta.get(hrv_k) is not None:
                    try:
                        hrv_vals.append(float(meta[hrv_k]))
                        break
                    except (ValueError, TypeError):
                        pass

            for resp_k in ("respiratory_rate", "resp_rate", "breathing_rate"):
                if resp_k in meta and meta.get(resp_k) is not None:
                    try:
                        resp_vals.append(float(meta[resp_k]))
                        break
                    except (ValueError, TypeError):
                        pass

            for temp_k in ("skin_temperature_c", "skin_temp_c", "temperature_c"):
                if temp_k in meta and meta.get(temp_k) is not None:
                    try:
                        skin_temp_vals.append(float(meta[temp_k]))
                        break
                    except (ValueError, TypeError):
                        pass

            for stress_k in ("stress_score", "stress_level"):
                if stress_k in meta and meta.get(stress_k) is not None:
                    try:
                        stress_vals.append(float(meta[stress_k]))
                        break
                    except (ValueError, TypeError):
                        pass

            # HR-04 Phase 3 Virtual Metric Shelves top-level & structured shelf fields
            if "energy_score" in meta and meta.get("energy_score") is not None and not isinstance(meta.get("energy_score"), bool):
                try:
                    es_v = float(meta["energy_score"])
                    prev_es = non_additive_latest_by_day.get((local_day_str, "energy_score"))
                    if prev_es is None or m_dt_utc >= prev_es[0]:
                        non_additive_latest_by_day[(local_day_str, "energy_score")] = (m_dt_utc, "score_0_100", es_v)
                except (ValueError, TypeError):
                    pass

            if "sleep_score" in meta and meta.get("sleep_score") is not None and not isinstance(meta.get("sleep_score"), bool):
                try:
                    ss_v = float(meta["sleep_score"])
                    prev_ss = non_additive_latest_by_day.get((local_day_str, "sleep_score"))
                    if prev_ss is None or m_dt_utc >= prev_ss[0]:
                        non_additive_latest_by_day[(local_day_str, "sleep_score")] = (m_dt_utc, "score_0_100", ss_v)
                except (ValueError, TypeError):
                    pass

            is_exercise_shelf_row = (
                str(meta.get("canonical_metric") or "").strip().lower() == "exercise_session"
                or bool(meta.get("workout_session_id"))
            )
            for shelf_key, shelf_unit in (
                ("distance_meters", "m"),
                ("active_time_seconds", "seconds"),
                ("floors_climbed", "floors"),
                ("water_intake_ml", "ml"),
                ("vo2_max", "ml_kg_min"),
                ("body_temperature_c", "C"),
                ("blood_glucose_mmol_l", "mmol/L"),
            ):
                if is_exercise_shelf_row and shelf_key in ("distance_meters", "active_time_seconds"):
                    # Daily ACTIVITY_SUMMARY already includes exercise distance & active time;
                    # never double-sum workout-level distance/time on top of daily totals.
                    continue
                if shelf_key in meta and meta.get(shelf_key) is not None and not isinstance(meta.get(shelf_key), bool):
                    try:
                        _record_extra_metric(
                            shelf_key,
                            float(meta[shelf_key]),
                            shelf_unit,
                            ext_rec_id,
                            m_dt_utc,
                            origin_tag,
                            local_day_str,
                        )
                    except (ValueError, TypeError):
                        pass

            if "blood_glucose_mg_dl" in meta and "blood_glucose_mmol_l" not in meta:
                raw_mg = meta.get("blood_glucose_mg_dl")
                if raw_mg is not None and not isinstance(raw_mg, bool):
                    try:
                        _record_extra_metric(
                            "blood_glucose_mmol_l",
                            round(float(raw_mg) / 18.0182, 2),
                            "mmol/L",
                            ext_rec_id,
                            m_dt_utc,
                            origin_tag,
                            local_day_str,
                        )
                    except (ValueError, TypeError):
                        pass

            bc_dict = meta.get("body_composition")
            if isinstance(bc_dict, dict):
                bc_units = {
                    "weight_kg": "kg",
                    "height_cm": "cm",
                    "body_fat_pct": "%",
                    "skeletal_muscle_pct": "%",
                    "muscle_mass_pct": "%",
                    "basal_metabolic_rate_kcal": "kcal/day",
                    "body_fat_mass_kg": "kg",
                    "fat_free_mass_kg": "kg",
                    "fat_free_pct": "%",
                    "skeletal_muscle_mass_kg": "kg",
                    "total_body_water_l": "L",
                    "bmi": "kg/m2",
                }
                for bk, bu in bc_units.items():
                    bv = bc_dict.get(bk)
                    if bv is not None and not isinstance(bv, bool):
                        try:
                            _record_extra_metric(
                                bk,
                                float(bv),
                                bu,
                                ext_rec_id,
                                m_dt_utc,
                                origin_tag,
                                local_day_str,
                            )
                        except (ValueError, TypeError):
                            pass

            nut_dict = meta.get("nutrition")
            if isinstance(nut_dict, dict):
                nut_map = {
                    "calories_kcal": ("nutrition_calories_kcal", "kcal"),
                    "total_fat_g": ("nutrition_total_fat_g", "g"),
                    "saturated_fat_g": ("nutrition_saturated_fat_g", "g"),
                    "polysaturated_fat_g": ("nutrition_polysaturated_fat_g", "g"),
                    "monosaturated_fat_g": ("nutrition_monosaturated_fat_g", "g"),
                    "trans_fat_g": ("nutrition_trans_fat_g", "g"),
                    "carbohydrate_g": ("nutrition_carbohydrate_g", "g"),
                    "dietary_fiber_g": ("nutrition_dietary_fiber_g", "g"),
                    "sugar_g": ("nutrition_sugar_g", "g"),
                    "protein_g": ("nutrition_protein_g", "g"),
                    "cholesterol_mg": ("nutrition_cholesterol_mg", "mg"),
                    "sodium_mg": ("nutrition_sodium_mg", "mg"),
                    "potassium_mg": ("nutrition_potassium_mg", "mg"),
                    "vitamin_a_pct": ("nutrition_vitamin_a_pct", "%"),
                    "vitamin_a_ug": ("nutrition_vitamin_a_ug", "ug"),
                    "vitamin_c_pct": ("nutrition_vitamin_c_pct", "%"),
                    "vitamin_c_mg": ("nutrition_vitamin_c_mg", "mg"),
                    "calcium_mg": ("nutrition_calcium_mg", "mg"),
                    "iron_mg": ("nutrition_iron_mg", "mg"),
                    "caffeine_mg": ("nutrition_caffeine_mg", "mg"),
                }
                for nk, (target_key, nu) in nut_map.items():
                    nv = nut_dict.get(nk)
                    if nv is not None and not isinstance(nv, bool):
                        try:
                            _record_extra_metric(
                                target_key,
                                float(nv),
                                nu,
                                ext_rec_id,
                                m_dt_utc,
                                origin_tag,
                                local_day_str,
                            )
                        except (ValueError, TypeError):
                            pass

            extra_m = meta.get("extra_metrics")
            if isinstance(extra_m, dict):
                for ek, ev in extra_m.items():
                    ek_str = str(ek)
                    val_num: Optional[float] = None
                    unit_lbl = "units"
                    if isinstance(ev, (int, float)) and not isinstance(ev, bool):
                        val_num = float(ev)
                    elif (
                        isinstance(ev, dict)
                        and isinstance(ev.get("value"), (int, float))
                        and not isinstance(ev.get("value"), bool)
                    ):
                        val_num = float(ev["value"])
                        unit_lbl = str(ev.get("unit") or "units")
                    if val_num is None:
                        continue
                    _record_extra_metric(
                        ek_str,
                        val_num,
                        unit_lbl,
                        ext_rec_id,
                        m_dt_utc,
                        origin_tag,
                        local_day_str,
                    )

        for (_, metric_k), (_, unit_lbl, score_val) in non_additive_latest_by_day.items():
            _, bucket = extra_metric_buckets.setdefault(metric_k, (unit_lbl, []))
            bucket.append(score_val)

        # Reconcile total steps (cumulative max per counter day vs deduplicated incremental sum)
        final_step_count: Optional[int] = None
        steps_agg_mode: Optional[str] = None
        if cumulative_steps_records:
            max_by_day: Dict[str, int] = {}
            for _, sval, cday in cumulative_steps_records:
                day_key = cday or "default"
                if day_key in max_by_day:
                    duplicate_step_records_ignored += 1
                    max_by_day[day_key] = max(max_by_day[day_key], sval)
                else:
                    max_by_day[day_key] = sval
            cum_total = sum(max_by_day.values())
            if has_incremental_steps:
                # Avoid double counting when cumulative daily totals coexist with incremental records:
                # take the larger verified authoritative total and note mixed mode.
                final_step_count = max(cum_total, incremental_steps_sum)
                steps_agg_mode = "mixed_deduplicated"
            else:
                final_step_count = cum_total
                steps_agg_mode = "cumulative_max"
        elif has_incremental_steps:
            final_step_count = incremental_steps_sum
            steps_agg_mode = "incremental_dedup_sum"

        # Assemble HeartRateSummary
        hr_summary: Optional[HeartRateSummary] = None
        if pulse_vals:
            med_bpm = round(float(statistics.median(pulse_vals)), 1)
            iqr_bpm: Optional[float] = None
            if len(pulse_vals) >= 4:
                qs = statistics.quantiles(pulse_vals, n=4, method="inclusive")
                iqr_bpm = round(float(qs[2] - qs[0]), 1)

            elevated_eps, low_eps, isolated_art_cnt, isolated_art_notes = (
                self._detect_hr_episodes_and_artifacts(hr_points, threshold_ctx)
            )

            post_workout_recovery: Optional[PostWorkoutRecoveryStats] = None
            if recovery_hr:
                w_peak = max(workout_hr) if workout_hr else None
                rec_min = min(recovery_hr)
                rec_avg = round(sum(recovery_hr) / len(recovery_hr), 1)
                rec_dur = (
                    round((recovery_points[-1][0] - recovery_points[0][0]).total_seconds() / 60.0, 1)
                    if len(recovery_points) >= 2
                    else 0.0
                )
                rebound = False
                if len(recovery_hr) >= 3:
                    for i in range(1, len(recovery_hr)):
                        if recovery_hr[i] - min(recovery_hr[:i]) >= 20:
                            rebound = True
                            break
                post_workout_recovery = PostWorkoutRecoveryStats(
                    workout_peak_bpm=w_peak,
                    recovery_min_bpm=rec_min,
                    recovery_avg_bpm=rec_avg,
                    bpm_drop_from_peak=(w_peak - rec_min) if w_peak is not None else None,
                    recovery_duration_minutes=rec_dur,
                    recovery_sample_count=len(recovery_hr),
                    rebound_spike_detected=rebound,
                )

            valid_pulse_vals = [
                p for p in pulse_vals if HR_VALID_MIN_BPM <= p <= HR_VALID_MAX_BPM
            ]
            hr_summary = HeartRateSummary(
                min_bpm=min(pulse_vals),
                avg_bpm=round(sum(pulse_vals) / len(pulse_vals), 1),
                max_bpm=max(pulse_vals),
                sample_count=len(pulse_vals),
                median_bpm=med_bpm,
                iqr_bpm=iqr_bpm,
                resting=self._compute_hr_context_stats(resting_hr),
                daytime=self._compute_hr_context_stats(daytime_hr),
                nighttime=self._compute_hr_context_stats(nighttime_hr),
                sleep=self._compute_hr_context_stats(sleep_hr),
                active=self._compute_hr_context_stats(active_hr),
                workout=self._compute_hr_context_stats(workout_hr),
                post_workout_recovery=post_workout_recovery,
                elevated_rate_episodes=elevated_eps,
                low_rate_episodes=low_eps,
                isolated_artifact_count=isolated_art_cnt,
                isolated_artifact_notes=isolated_art_notes,
                valid_min_bpm=min(valid_pulse_vals) if valid_pulse_vals else None,
                valid_max_bpm=max(valid_pulse_vals) if valid_pulse_vals else None,
                valid_median_bpm=(
                    round(float(statistics.median(valid_pulse_vals)), 1)
                    if valid_pulse_vals
                    else None
                ),
                valid_avg_bpm=(
                    round(sum(valid_pulse_vals) / len(valid_pulse_vals), 1)
                    if valid_pulse_vals
                    else None
                ),
                valid_sample_count=len(valid_pulse_vals),
            )

        # Assemble BloodPressureSummary
        bp_summary: Optional[BloodPressureSummary] = None
        if sys_vals and dia_vals:
            bp_summary = BloodPressureSummary(
                min_systolic=min(sys_vals),
                avg_systolic=round(sum(sys_vals) / len(sys_vals), 1),
                max_systolic=max(sys_vals),
                min_diastolic=min(dia_vals),
                avg_diastolic=round(sum(dia_vals) / len(dia_vals), 1),
                max_diastolic=max(dia_vals),
                sample_count=min(len(sys_vals), len(dia_vals)),
                median_systolic=round(float(statistics.median(sys_vals)), 1),
                median_diastolic=round(float(statistics.median(dia_vals)), 1),
            )

        # Assemble SpO2Summary
        spo2_summary = self._analyze_spo2_series(spo2_points, user_tz)

        # Assemble SleepSummary (deduplicated!)
        sleep_summary: Optional[SleepSummary] = None
        dedup_sleep_sessions = list(sleep_sessions_by_key.values())
        if dedup_sleep_sessions or raw_sleep_start_iso or raw_sleep_end_iso:
            tot_sleep = round(sum(s.duration_hours for s in dedup_sleep_sessions), 2)
            has_phases = any(p is not None for p in (phases_deep, phases_rem, phases_light, phases_awake))
            phases_summary = (
                SleepPhasesSummary(
                    deep_hours=phases_deep,
                    rem_hours=phases_rem,
                    light_hours=phases_light,
                    awake_hours=phases_awake,
                )
                if has_phases
                else None
            )
            sleep_summary = SleepSummary(
                sleep_hours=tot_sleep,
                sleep_start_utc=(
                    earliest_sleep_start.isoformat()
                    if earliest_sleep_start is not None
                    else raw_sleep_start_iso
                ),
                sleep_end_utc=(
                    latest_sleep_end.isoformat()
                    if latest_sleep_end is not None
                    else raw_sleep_end_iso
                ),
                phases=phases_summary,
                quality=sleep_quality,
                sleep_score=sleep_score_val,
                is_confirmed_wake_up=is_wake_up or any(s.is_confirmed_wake_up for s in dedup_sleep_sessions),
                sessions=dedup_sleep_sessions,
                awakenings_count=awakenings_count,
                sleep_hr_median_bpm=(
                    round(float(statistics.median(sleep_hr)), 1) if sleep_hr else None
                ),
                sleep_hr_min_bpm=min(sleep_hr) if sleep_hr else None,
                sleep_spo2_median=(
                    round(float(statistics.median(sleep_spo2_vals)), 1)
                    if sleep_spo2_vals
                    else None
                ),
                sleep_spo2_min=min(sleep_spo2_vals) if sleep_spo2_vals else None,
                quality_is_device_estimate=bool(sleep_quality is not None),
                phases_source_provided=has_phases,
                duplicate_sessions_ignored=duplicate_sleep_ignored,
            )

        # Assemble ActivitySummary
        activity_summary: Optional[ActivitySummary] = None
        workout_details: List[WorkoutSessionDetail] = []
        for grp in workout_groups.values():
            w_pulses = grp["pulses"]
            computed_dur = grp["duration_minutes"]
            if computed_dur is None and grp["end_dt"] > grp["start_dt"]:
                computed_dur = round((grp["end_dt"] - grp["start_dt"]).total_seconds() / 60.0, 1)
            workout_details.append(
                WorkoutSessionDetail(
                    workout_type=grp["workout_type"],
                    start_utc=grp["start_dt"].isoformat(),
                    end_utc=grp["end_dt"].isoformat(),
                    duration_minutes=computed_dur,
                    avg_bpm=round(sum(w_pulses) / len(w_pulses), 1) if w_pulses else None,
                    max_bpm=max(w_pulses) if w_pulses else None,
                    recovery_min_bpm=min(recovery_hr) if recovery_hr else None,
                    sample_count=len(w_pulses),
                    source_confirmed=bool(grp["source_confirmed"]),
                )
            )

        # Compute deterministic totals for activity-related shelves so ActivitySummary and AI context
        # always receive unambiguous pre-aggregated numbers (missing stays None, real 0 stays 0.0).
        det_distance_m = (
            round(float(sum(extra_metric_buckets["distance_meters"][1])), 1)
            if "distance_meters" in extra_metric_buckets
            else None
        )
        det_floors = (
            round(float(sum(extra_metric_buckets["floors_climbed"][1])), 1)
            if "floors_climbed" in extra_metric_buckets
            else None
        )
        det_active_cal = (
            round(float(sum(extra_metric_buckets["active_calories_kcal"][1])), 1)
            if "active_calories_kcal" in extra_metric_buckets
            else None
        )
        det_total_cal = (
            round(float(sum(extra_metric_buckets["total_calories_kcal"][1])), 1)
            if "total_calories_kcal" in extra_metric_buckets
            else None
        )
        det_active_time_mins = (
            int(round(sum(extra_metric_buckets["active_time_seconds"][1]) / 60.0))
            if "active_time_seconds" in extra_metric_buckets
            else None
        )
        eff_active_mins = (
            max(total_active_mins, det_active_time_mins)
            if (has_activity_mins and det_active_time_mins is not None)
            else (total_active_mins if has_activity_mins else det_active_time_mins)
        )

        has_workout_data = bool(workout_hr or recovery_hr or workout_details)
        has_sedentary = bool(sedentary_minutes_vals)
        has_activity_shelves = any(
            v is not None
            for v in (det_distance_m, det_floors, det_active_cal, det_total_cal, det_active_time_mins)
        )
        if final_step_count is not None or eff_active_mins is not None or has_workout_data or has_sedentary or has_activity_shelves:
            w_avg = round(sum(workout_hr) / len(workout_hr), 1) if workout_hr else None
            w_max = max(workout_hr) if workout_hr else None
            r_min = min(recovery_hr) if recovery_hr else None
            w_type_str = (
                detected_workout_types[0]
                if detected_workout_types
                else ("workout" if has_workout_data else None)
            )
            activity_summary = ActivitySummary(
                step_count=final_step_count,
                activity_minutes=eff_active_mins,
                workout_type=w_type_str,
                workout_avg_bpm=w_avg,
                workout_max_bpm=w_max,
                recovery_min_bpm=r_min,
                steps_aggregation_mode=steps_agg_mode,
                duplicate_step_records_ignored=duplicate_step_records_ignored,
                workouts=workout_details,
                sedentary_minutes=max(sedentary_minutes_vals) if has_sedentary else None,
                distance_meters=det_distance_m,
                floors_climbed=det_floors,
                active_calories_kcal=det_active_cal,
                total_calories_kcal=det_total_cal,
            )

        # Conditional other watch metrics
        other_metrics: Optional[OtherWatchMetricsSummary] = None
        if hrv_vals or resp_vals or skin_temp_vals or stress_vals or extra_metric_buckets:
            add_metrics: Dict[str, ScalarMetricDistribution] = {}
            for ek, (unit_lbl, vals) in extra_metric_buckets.items():
                dist = self._compute_scalar_distribution(vals, unit=unit_lbl)
                if dist is not None:
                    if ek in additive_metric_keys:
                        dist = dist.model_copy(
                            update={"total_value": round(float(sum(vals)), 1)}
                        )
                    add_metrics[ek] = dist
            other_metrics = OtherWatchMetricsSummary(
                hrv_rmssd_ms=self._compute_scalar_distribution(hrv_vals, unit="ms"),
                respiratory_rate_rpm=self._compute_scalar_distribution(resp_vals, unit="breaths/min"),
                skin_temperature_c=self._compute_scalar_distribution(skin_temp_vals, unit="C"),
                stress_score=self._compute_scalar_distribution(
                    stress_vals, unit="score", is_device_estimate=True
                ),
                additional_metrics=add_metrics,
            )

        # Deterministic coverage & gaps summary
        missing_categories: List[str] = []
        if hr_summary is None:
            missing_categories.append("heart_rate")
        if spo2_summary is None:
            missing_categories.append("spo2")
        if sleep_summary is None:
            missing_categories.append("sleep")
        if activity_summary is None or (
            activity_summary.step_count is None
            and activity_summary.activity_minutes is None
            and not activity_summary.workouts
        ):
            missing_categories.append("activity")
        if bp_summary is None:
            missing_categories.append("blood_pressure")

        eff_w_start = self._ensure_utc(window_start) if window_start is not None else (
            self._ensure_utc(deduped[0].measured_at) if deduped else None
        )
        eff_w_end = self._ensure_utc(window_end) if window_end is not None else (
            self._ensure_utc(deduped[-1].measured_at) if deduped else None
        )
        win_hours = (
            round(max(0.0, (eff_w_end - eff_w_start).total_seconds() / 3600.0), 2)
            if (eff_w_start and eff_w_end and eff_w_end > eff_w_start)
            else 0.0
        )
        is_complete_24h = win_hours >= 23.5
        active_hour_buckets: Set[str] = {
            self._ensure_utc(m.measured_at).strftime("%Y-%m-%dT%H") for m in deduped
        }
        active_hours = len(active_hour_buckets)
        denom_hours = max(1.0, min(24.0, win_hours)) if win_hours > 0 else 24.0
        coverage_ratio = round(min(1.0, active_hours / denom_hours), 2)

        gaps: List[MeasurementGap] = []
        longest_gap = 0.0
        if eff_w_start and eff_w_end and deduped:
            ts_list = [self._ensure_utc(m.measured_at) for m in deduped]
            boundaries = [eff_w_start] + ts_list + [eff_w_end]
            for i in range(1, len(boundaries)):
                delta_h = (boundaries[i] - boundaries[i - 1]).total_seconds() / 3600.0
                if delta_h > longest_gap:
                    longest_gap = delta_h
                if delta_h >= SIGNIFICANT_GAP_HOURS:
                    gaps.append(
                        MeasurementGap(
                            start_utc=boundaries[i - 1].isoformat(),
                            end_utc=boundaries[i].isoformat(),
                            duration_hours=round(delta_h, 2),
                        )
                    )
        elif win_hours > 0:
            longest_gap = win_hours

        coverage_summary = WellnessCoverageSummary(
            window_duration_hours=win_hours,
            is_complete_24h_window=is_complete_24h,
            active_measurement_hours=active_hours,
            coverage_ratio=coverage_ratio,
            longest_gap_hours=round(longest_gap, 2),
            measurement_gaps=gaps,
            duplicate_measurements_ignored=dup_ignored,
            excluded_simulated_count=excluded_simulated_count,
            excluded_historical_count=excluded_historical_count,
            missing_categories=missing_categories,
        )

        # Prior-days comparison (within same active cycle only)
        prior_comp = self._compute_prior_days_comparison(
            cycle_id=cycle_id,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            hr_summary=hr_summary,
            sleep_summary=sleep_summary,
            activity_summary=activity_summary,
            spo2_summary=spo2_summary,
        )

        return WellnessBiometricsSummary(
            heart_rate=hr_summary,
            blood_pressure=bp_summary,
            spo2=spo2_summary,
            sleep=sleep_summary,
            activity=activity_summary,
            other_metrics=other_metrics,
            threshold_context=threshold_ctx,
            coverage=coverage_summary,
            prior_days_comparison=prior_comp,
            mode2_episodes=mode2_episodes or [],
            sources_present=sorted(list(sources_seen)),
            has_manual_input="manual_input" in sources_seen,
            has_sensor_data=bool(sources_seen - {"manual_input", "unknown"}),
            total_measurements=len(deduped),
            questionable_datapoints_count=questionable_count,
        )

    # ==========================================================================
    # 5. DETERMINISTIC CLIENT-SAFE METRICS & SANITIZED CONTEXT BUILDERS
    # ==========================================================================

    @staticmethod
    def build_user_wellness_metrics(
        summary: WellnessBiometricsSummary,
    ) -> Dict[str, ClientMetricScalar]:
        """
        Builds strictly scalar, Backend-verified client-facing metrics for the User Wellness Report.
        Omits any metric that was not genuinely measured (never fabricates defaults).
        """
        metrics: Dict[str, ClientMetricScalar] = {}
        if summary.heart_rate is not None:
            hr = summary.heart_rate
            # Prefer in-range valid HR stats for CLIENT_FACING display so technical sensor
            # glitches (<35 or >210 bpm) never alarm the user while remaining audited for ATHENA.
            eff_count = hr.valid_sample_count if (hr.valid_sample_count is not None and hr.valid_sample_count > 0) else hr.sample_count
            eff_median = hr.valid_median_bpm if hr.valid_median_bpm is not None else hr.median_bpm
            eff_avg = hr.valid_avg_bpm if hr.valid_avg_bpm is not None else hr.avg_bpm
            eff_min = hr.valid_min_bpm if hr.valid_min_bpm is not None else hr.min_bpm
            eff_max = hr.valid_max_bpm if hr.valid_max_bpm is not None else hr.max_bpm
            if hr.valid_sample_count is None or hr.valid_sample_count > 0:
                if eff_median is not None:
                    metrics["median_heart_rate_bpm"] = eff_median
                metrics["avg_heart_rate_bpm"] = eff_avg
                if eff_count >= 2:
                    metrics["min_heart_rate_bpm"] = eff_min
                    metrics["max_heart_rate_bpm"] = eff_max
            if hr.resting is not None:
                metrics["resting_heart_rate_median_bpm"] = hr.resting.median_bpm
            if hr.sleep is not None:
                metrics["sleep_heart_rate_median_bpm"] = hr.sleep.median_bpm
            if hr.workout is not None:
                metrics["workout_max_heart_rate_bpm"] = hr.workout.max_bpm
            metrics["heart_rate_samples"] = eff_count

        if summary.spo2 is not None:
            sp = summary.spo2
            # Prefer in-range valid SpO2 stats (<65% or >100% excluded from client-facing metrics)
            eff_sp_cnt = sp.valid_sample_count if sp.valid_sample_count is not None else sp.sample_count
            if eff_sp_cnt > 0:
                eff_sp_med = sp.valid_median_spo2 if sp.valid_median_spo2 is not None else sp.median_spo2
                eff_sp_min = sp.valid_min_spo2 if sp.valid_min_spo2 is not None else sp.min_spo2
                eff_sp_avg = sp.valid_avg_spo2 if sp.valid_avg_spo2 is not None else sp.avg_spo2
                if eff_sp_med is not None:
                    metrics["median_spo2_pct"] = eff_sp_med
                metrics["min_spo2_pct"] = eff_sp_min
                metrics["avg_spo2_pct"] = eff_sp_avg
            if sp.nighttime is not None:
                metrics["nighttime_min_spo2_pct"] = sp.nighttime.min_spo2
                metrics["nighttime_median_spo2_pct"] = sp.nighttime.median_spo2
            metrics["spo2_monitoring_mode"] = sp.monitoring_mode
            metrics["spo2_samples"] = eff_sp_cnt

        if summary.sleep is not None and summary.sleep.sleep_hours > 0:
            sl = summary.sleep
            metrics["sleep_hours"] = sl.sleep_hours
            if sl.phases_source_provided and sl.phases is not None:
                if sl.phases.deep_hours is not None:
                    metrics["sleep_deep_hours"] = sl.phases.deep_hours
                if sl.phases.rem_hours is not None:
                    metrics["sleep_rem_hours"] = sl.phases.rem_hours
                if sl.phases.light_hours is not None:
                    metrics["sleep_light_hours"] = sl.phases.light_hours
                if sl.phases.awake_hours is not None:
                    metrics["sleep_awake_hours"] = sl.phases.awake_hours
            if sl.awakenings_count is not None:
                metrics["sleep_awakenings"] = sl.awakenings_count
            if sl.quality:
                metrics["sleep_quality_estimate"] = sl.quality
            if sl.sleep_score is not None:
                metrics["sleep_score"] = sl.sleep_score

        if summary.activity is not None:
            act = summary.activity
            if act.step_count is not None:
                metrics["steps"] = act.step_count
            if act.activity_minutes is not None:
                metrics["active_minutes"] = act.activity_minutes
            if act.distance_meters is not None:
                metrics["distance_meters"] = act.distance_meters
            if act.floors_climbed is not None:
                metrics["floors_climbed"] = act.floors_climbed
            if act.active_calories_kcal is not None:
                metrics["active_calories_kcal"] = act.active_calories_kcal
            if act.total_calories_kcal is not None:
                metrics["total_calories_kcal"] = act.total_calories_kcal
            if act.workouts:
                metrics["workouts_count"] = len(act.workouts)
                if act.workout_type:
                    metrics["primary_workout_type"] = act.workout_type
            if act.recovery_min_bpm is not None:
                metrics["post_workout_recovery_min_bpm"] = act.recovery_min_bpm

        if summary.blood_pressure is not None:
            bp = summary.blood_pressure
            metrics["avg_systolic_mmhg"] = bp.avg_systolic
            metrics["avg_diastolic_mmhg"] = bp.avg_diastolic

        if summary.other_metrics is not None:
            om = summary.other_metrics
            if om.hrv_rmssd_ms is not None:
                metrics["hrv_median_ms"] = om.hrv_rmssd_ms.median_value
            if om.respiratory_rate_rpm is not None:
                metrics["respiratory_rate_median_rpm"] = om.respiratory_rate_rpm.median_value
            if om.skin_temperature_c is not None:
                metrics["skin_temperature_median_c"] = om.skin_temperature_c.median_value
            if om.stress_score is not None:
                metrics["stress_estimate_median"] = om.stress_score.median_value
            add = om.additional_metrics or {}
            # HR-04 Phase 3 deterministic virtual metric shelves -> verified scalar facts
            if "energy_score" in add:
                metrics["energy_score"] = add["energy_score"].median_value
            if "sleep_score" in add and "sleep_score" not in metrics:
                metrics["sleep_score"] = add["sleep_score"].median_value
            if "vo2_max" in add:
                metrics["vo2_max"] = add["vo2_max"].max_value
            if "water_intake_ml" in add and add["water_intake_ml"].total_value is not None:
                metrics["water_intake_ml"] = add["water_intake_ml"].total_value
            if "body_temperature_c" in add:
                metrics["body_temperature_median_c"] = add["body_temperature_c"].median_value
            if "blood_glucose_mmol_l" in add:
                metrics["blood_glucose_median_mmol_l"] = add["blood_glucose_mmol_l"].median_value
            for bc_key in (
                "weight_kg",
                "body_fat_pct",
                "skeletal_muscle_mass_kg",
                "total_body_water_l",
                "bmi",
                "basal_metabolic_rate_kcal",
            ):
                if bc_key in add:
                    metrics[bc_key] = add[bc_key].median_value
            for nut_key in (
                "nutrition_calories_kcal",
                "nutrition_protein_g",
                "nutrition_carbohydrate_g",
                "nutrition_total_fat_g",
                "nutrition_dietary_fiber_g",
                "nutrition_sugar_g",
                "nutrition_sodium_mg",
            ):
                if nut_key in add and add[nut_key].total_value is not None:
                    metrics[nut_key] = add[nut_key].total_value

        return metrics

    @staticmethod
    def build_user_wellness_data_quality(
        summary: WellnessBiometricsSummary,
        window: WellnessTimeWindow,
    ) -> ClientWellnessDataQuality:
        """Builds safe, client-facing data quality & availability metadata."""
        cov = summary.coverage
        total_m = summary.total_measurements
        hr_cnt = summary.heart_rate.sample_count if summary.heart_rate else 0
        sp_cnt = summary.spo2.sample_count if summary.spo2 else 0
        sp_mode = summary.spo2.monitoring_mode if summary.spo2 else "none"
        has_sleep = bool(summary.sleep is not None and summary.sleep.sleep_hours > 0)
        has_stages = bool(summary.sleep is not None and summary.sleep.phases_source_provided)
        has_act = bool(
            summary.activity is not None
            and (
                summary.activity.step_count is not None
                or summary.activity.activity_minutes is not None
                or bool(summary.activity.workouts)
            )
        )
        has_workouts = bool(summary.activity is not None and bool(summary.activity.workouts))

        if total_m == 0:
            completeness: Literal["full", "partial", "limited", "no_data"] = "no_data"
        elif cov and cov.is_complete_24h_window and cov.coverage_ratio >= 0.5 and hr_cnt >= 6:
            completeness = "full"
        elif hr_cnt >= 3 or has_sleep or has_act:
            completeness = "partial"
        else:
            completeness = "limited"

        return ClientWellnessDataQuality(
            completeness_level=completeness,
            measured_hours_coverage=(
                float(cov.active_measurement_hours) if cov is not None else None
            ),
            window_duration_hours=cov.window_duration_hours if cov is not None else 24.0,
            is_complete_day_period=bool(window.is_complete_day),
            total_measurements=total_m,
            heart_rate_samples=hr_cnt,
            spo2_samples=sp_cnt,
            spo2_monitoring_mode=sp_mode,
            has_sleep_data=has_sleep,
            has_sleep_stages=has_stages,
            has_activity_data=has_act,
            has_workout_data=has_workouts,
            has_manual_input=summary.has_manual_input,
            has_sensor_data=summary.has_sensor_data,
            missing_categories=list(cov.missing_categories) if cov is not None else [],
        )

    def _resolve_canonical_report_date(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        user_timezone: str,
        fallback_dt: Optional[datetime] = None,
    ) -> str:
        """
        Derives the canonical local calendar date strictly from the unbuffered day anchor
        `anchor_dt + timedelta(days=offset_days)`, immune to W1D1's 10-minute backward buffer
        and immune to prior partial-day ATHENA window handoff timestamps.
        """
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is not None:
            offset_days = (calendar_week - 1) * 7 + (calendar_day - 1)
            day_anchor = self._ensure_utc(anchor_dt) + timedelta(days=offset_days)
            return self._format_local_date(day_anchor, user_timezone)
        return self._format_local_date(fallback_dt or self._now_utc(), user_timezone)

    @staticmethod
    def _build_sanitized_user_facts_for_prompt(
        summary: WellnessBiometricsSummary,
        window: WellnessTimeWindow,
        report_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Builds a strictly sanitized factual payload for PROMPT B.
        NEVER includes Mode 2 episode IDs, ATHENA notes, internal shelves, or Pro clinical thresholds.
        """
        metrics = WellnessDailyService.build_user_wellness_metrics(summary)
        dq = WellnessDailyService.build_user_wellness_data_quality(summary, window)
        eff_date = report_date or WellnessDailyService._format_local_date(
            WellnessDailyService._parse_iso_utc(window.start_utc) or datetime.now(timezone.utc),
            window.user_timezone,
        )
        payload: Dict[str, Any] = {
            "report_date": eff_date,
            "period_start_utc": window.start_utc,
            "period_end_utc": window.end_utc,
            "user_timezone": window.user_timezone,
            "verified_metrics": metrics,
            "data_quality": dq.model_dump(),
        }
        if summary.heart_rate is not None:
            reliable_elevated = [
                {
                    "start_utc": e.start_utc,
                    "duration_minutes": e.duration_minutes,
                    "peak_bpm": e.peak_or_nadir_bpm,
                    "context": e.context,
                    "confidence": e.confidence,
                }
                for e in summary.heart_rate.elevated_rate_episodes
                if e.confidence in ("high", "moderate")
            ]
            reliable_low = [
                {
                    "start_utc": e.start_utc,
                    "duration_minutes": e.duration_minutes,
                    "nadir_bpm": e.peak_or_nadir_bpm,
                    "context": e.context,
                    "confidence": e.confidence,
                }
                for e in summary.heart_rate.low_rate_episodes
                if e.confidence in ("high", "moderate")
            ]
            payload["heart_rate_patterns"] = {
                "reliable_elevated_episodes": reliable_elevated,
                "reliable_low_episodes": reliable_low,
                "has_post_workout_recovery": summary.heart_rate.post_workout_recovery is not None,
            }
        if summary.sleep is not None:
            payload["sleep_details"] = {
                "sleep_hours": summary.sleep.sleep_hours,
                "sleep_start_utc": summary.sleep.sleep_start_utc,
                "sleep_end_utc": summary.sleep.sleep_end_utc,
                "phases_source_provided": summary.sleep.phases_source_provided,
                "awakenings_count": summary.sleep.awakenings_count,
                "quality_estimate": summary.sleep.quality,
                "sleep_score": summary.sleep.sleep_score,
                "quality_is_device_estimate": summary.sleep.quality_is_device_estimate,
            }
        if summary.activity is not None and summary.activity.workouts:
            payload["recorded_workouts"] = [
                {
                    "workout_type": w.workout_type,
                    "duration_minutes": w.duration_minutes,
                    "avg_bpm": w.avg_bpm,
                    "max_bpm": w.max_bpm,
                    "recovery_min_bpm": w.recovery_min_bpm,
                }
                for w in summary.activity.workouts
            ]
        return payload

    @staticmethod
    def build_no_data_user_wellness_report(
        *,
        calendar_week: int,
        calendar_day: int,
        window: WellnessTimeWindow,
        report_date: Optional[str] = None,
    ) -> ClientUserWellnessReport:
        """
        Deterministically builds an honest CLIENT_FACING NO_DATA User Wellness Report
        with STRICTLY 0 Gemini calls when a completed day had no measurements.
        """
        start_dt = WellnessDailyService._parse_iso_utc(window.start_utc) or datetime.now(timezone.utc)
        eff_report_date = report_date or WellnessDailyService._format_local_date(start_dt, window.user_timezone)
        dq = ClientWellnessDataQuality(
            completeness_level="no_data",
            measured_hours_coverage=0.0,
            window_duration_hours=24.0,
            is_complete_day_period=True,
            total_measurements=0,
            heart_rate_samples=0,
            spo2_samples=0,
            spo2_monitoring_mode="none",
            has_sleep_data=False,
            has_sleep_stages=False,
            has_activity_data=False,
            has_workout_data=False,
            has_manual_input=False,
            has_sensor_data=False,
            missing_categories=["heart_rate", "spo2", "sleep", "activity", "blood_pressure"],
        )
        return ClientUserWellnessReport(
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            report_date=eff_report_date,
            period_start_utc=window.start_utc,
            period_end_utc=window.end_utc,
            user_timezone=window.user_timezone,
            status="no_data",
            title="No Measurements Recorded",
            summary="No smartwatch or manual measurements were recorded during this completed monitoring day.",
            highlights=[
                "No biometric or activity measurements were available for this period.",
            ],
            metrics={},
            activity_overview="No steps, active minutes, or workouts were recorded for this day.",
            sleep_overview="Sleep was not recorded during this day.",
            heart_rate_overview="No heart rate measurements were recorded during this day.",
            oxygenation_overview="No blood oxygen (SpO2) readings were recorded during this day.",
            daily_takeaway="Wear your watch or log readings when convenient so your next daily wellness summary can capture your day.",
            coverage_notice=(
                "No wearable or manual data was received during this 24-hour window. "
                "Absence of measurements does not indicate normal or abnormal health. "
                "This summary is informational only and is not medical advice."
            ),
            data_quality=dq,
        )

    @staticmethod
    def assemble_client_user_wellness_report(
        *,
        narrative: UserWellnessNarrativeOutput,
        summary: WellnessBiometricsSummary,
        window: WellnessTimeWindow,
        calendar_week: int,
        calendar_day: int,
        report_date: Optional[str] = None,
    ) -> ClientUserWellnessReport:
        """
        Combines Gemini narrative (PROMPT B) with strictly Backend-computed deterministic
        metrics and data_quality metadata, validating against ClientUserWellnessReport
        (extra='forbid' + internal-leak guard).
        """
        start_dt = WellnessDailyService._parse_iso_utc(window.start_utc) or datetime.now(timezone.utc)
        eff_report_date = report_date or WellnessDailyService._format_local_date(start_dt, window.user_timezone)
        det_metrics = WellnessDailyService.build_user_wellness_metrics(summary)
        det_quality = WellnessDailyService.build_user_wellness_data_quality(summary, window)

        return ClientUserWellnessReport(
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            report_date=eff_report_date,
            period_start_utc=window.start_utc,
            period_end_utc=window.end_utc,
            user_timezone=window.user_timezone,
            status="ready",
            title=narrative.title,
            summary=narrative.summary,
            highlights=list(narrative.highlights),
            metrics=det_metrics,  # Strictly Backend deterministic numbers!
            activity_overview=narrative.activity_overview,
            sleep_overview=narrative.sleep_overview,
            heart_rate_overview=narrative.heart_rate_overview,
            oxygenation_overview=narrative.oxygenation_overview,
            daily_takeaway=narrative.daily_takeaway,
            coverage_notice=narrative.coverage_notice,
            data_quality=det_quality,
        )

    # ==========================================================================
    # 6. PERSISTENCE RETRIEVAL & STATUS TRACKING (SERVER_ONLY + CLIENT_FACING)
    # ==========================================================================

    def get_daily_wellness_report(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> Optional[WellnessDailyReport]:
        """Retrieves the latest persisted SERVER_ONLY WellnessDailyReport for (cycle, week, day)."""
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=WELLNESS_DAILY_REPORT_TYPE,
        )
        for r in reports:
            c = r.content or {}
            if c.get("calendar_week") == calendar_week and c.get("calendar_day") == calendar_day:
                try:
                    rep = WellnessDailyReport.model_validate(c)
                    rep.report_id = r.report_id
                    return rep
                except Exception:
                    continue
        return None

    def get_user_wellness_report_record(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> Optional[Tuple[ModelReport, ClientUserWellnessReport]]:
        """Retrieves the persisted CLIENT_FACING user_wellness_daily_report for (cycle, week, day)."""
        reports = self.report_repo.list_client_facing(
            cycle_id=cycle_id,
            report_type=USER_WELLNESS_DAILY_REPORT_TYPE,
        )
        for r in reports:
            c = r.content or {}
            uwr = c.get("user_wellness_report")
            if isinstance(uwr, dict) and (
                uwr.get("calendar_week") == calendar_week
                and uwr.get("calendar_day") == calendar_day
            ):
                try:
                    parsed = ClientUserWellnessReport.model_validate(uwr)
                    return r, parsed
                except Exception:
                    continue
        return None

    def list_user_wellness_reports(
        self,
        cycle_id: str,
    ) -> Dict[Tuple[int, int], Tuple[ModelReport, ClientUserWellnessReport]]:
        """Returns latest CLIENT_FACING user wellness report per (week, day) for cycle_id."""
        reports = self.report_repo.list_client_facing(
            cycle_id=cycle_id,
            report_type=USER_WELLNESS_DAILY_REPORT_TYPE,
        )
        by_day: Dict[Tuple[int, int], Tuple[ModelReport, ClientUserWellnessReport]] = {}
        for r in reports:
            c = r.content or {}
            uwr = c.get("user_wellness_report")
            if not isinstance(uwr, dict):
                continue
            try:
                parsed = ClientUserWellnessReport.model_validate(uwr)
                key = (parsed.calendar_week, parsed.calendar_day)
                if key not in by_day:
                    by_day[key] = (r, parsed)
            except Exception:
                continue
        return by_day

    def _record_user_wellness_day_status(
        self,
        *,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        day_status: WellnessDayStatus,
        period_end_utc: Optional[str] = None,
        error_code: Optional[str] = None,
        commit: bool = True,
    ) -> None:
        """Persists lightweight SERVER_ONLY lifecycle status for a day's user wellness report."""
        payload = {
            "cycle_id": cycle_id,
            "calendar_week": calendar_week,
            "calendar_day": calendar_day,
            "status": day_status.value,
            "period_end_utc": period_end_utc,
            "error_code": error_code,
            "updated_at_utc": self._now_utc().isoformat(),
        }
        try:
            self.report_repo.create_next_version(
                cycle_id=cycle_id,
                model="aegis-wellness-status",
                report_type=USER_WELLNESS_STATUS_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=payload,
                commit=commit,
            )
        except Exception as exc:
            logger.warning(
                "Could not record user wellness status (%s) for %s w%d d%d: %s",
                day_status.value,
                cycle_id,
                calendar_week,
                calendar_day,
                exc,
            )

    def _get_latest_user_wellness_statuses(
        self,
        cycle_id: str,
    ) -> Dict[Tuple[int, int], Dict[str, Any]]:
        rows = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=USER_WELLNESS_STATUS_REPORT_TYPE,
        )
        out: Dict[Tuple[int, int], Dict[str, Any]] = {}
        for r in rows:
            c = r.content or {}
            w = c.get("calendar_week")
            d = c.get("calendar_day")
            if isinstance(w, int) and isinstance(d, int) and (w, d) not in out:
                out[(w, d)] = c
        return out

    def _persist_client_user_wellness_report(
        self,
        *,
        cycle_id: str,
        sprint_id: str,
        user_report: ClientUserWellnessReport,
        model_name: str,
        commit: bool = True,
    ) -> ModelReport:
        """
        Persists a strictly allowlisted CLIENT_FACING user_wellness_daily_report.
        Enforces active cycle check and ClientReportContent allowlist validation.
        """
        cycle = self.cycle_repo.get_fresh(cycle_id)
        if cycle is not None and cycle.status != "active":
            if commit:
                self.db.rollback()
            raise ConsiliumCycleInactiveError(
                f"Cannot save user wellness report for inactive cycle '{cycle_id}' (status='{cycle.status}')."
            )

        report_id = (
            f"rep_uwell_{cycle_id}_w{user_report.calendar_week}_d{user_report.calendar_day}_"
            f"{uuid.uuid4().hex[:8]}"
        )[:64]

        content_payload: Dict[str, Any] = {
            "title": user_report.title,
            "summary": user_report.summary,
            "report_date": user_report.report_date,
            "highlights": list(user_report.highlights),
            "metrics": dict(user_report.metrics),
            "user_wellness_report": user_report.model_dump(),
        }

        row = self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            model=model_name,
            report_type=USER_WELLNESS_DAILY_REPORT_TYPE,
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content=content_payload,
            report_id=report_id,
            commit=commit,
        )
        self._record_user_wellness_day_status(
            cycle_id=cycle_id,
            calendar_week=user_report.calendar_week,
            calendar_day=user_report.calendar_day,
            day_status=(
                WellnessDayStatus.NO_DATA
                if user_report.status == "no_data"
                else WellnessDayStatus.READY
            ),
            period_end_utc=user_report.period_end_utc,
            commit=commit,
        )
        # NOTIF-01: Emit Wellness Daily notification strictly after committing a READY
        # CLIENT_FACING user_wellness_daily_report (NEVER on internal SERVER_ONLY or NO_DATA).
        if commit and user_report.status != "no_data":
            target_cycle = cycle or self.cycle_repo.get_fresh(cycle_id)
            if target_cycle is not None and target_cycle.patient_id:
                from app.services.user_notification_service import UserNotificationService

                UserNotificationService(
                    db=self.db,
                    now_provider=self.now_provider,
                ).emit_wellness_daily_ready(
                    patient_id=target_cycle.patient_id,
                    cycle_id=cycle_id,
                    report_id=row.report_id,
                    calendar_week=user_report.calendar_week,
                    calendar_day=user_report.calendar_day,
                )
        return row

    def get_previous_daily_wellness_report(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> Optional[WellnessDailyReport]:
        """Finds the most recent daily wellness report that preceded (calendar_week, calendar_day)."""
        if calendar_day > 1:
            prev_w = calendar_week
            prev_d = calendar_day - 1
        else:
            if calendar_week > 1:
                prev_w = calendar_week - 1
                prev_d = 7
            else:
                return None

        immediate_prev = self.get_daily_wellness_report(cycle_id, prev_w, prev_d)
        if immediate_prev is not None:
            return immediate_prev

        for d in range(prev_d - 1, 0, -1):
            cand = self.get_daily_wellness_report(cycle_id, prev_w, d)
            if cand is not None:
                return cand

        if prev_w > 1:
            for d in range(7, 0, -1):
                cand = self.get_daily_wellness_report(cycle_id, prev_w - 1, d)
                if cand is not None:
                    return cand

        return None

    def list_wellness_reports(self, cycle_id: str) -> List[WellnessDailyReport]:
        """Returns all persisted SERVER_ONLY WellnessDailyReport records in chronological order."""
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=WELLNESS_DAILY_REPORT_TYPE,
        )
        result: List[WellnessDailyReport] = []
        for r in reversed(reports):
            c = r.content or {}
            try:
                rep = WellnessDailyReport.model_validate(c)
                rep.report_id = r.report_id
                result.append(rep)
            except Exception:
                continue
        return result

    # ==========================================================================
    # 7. GEMINI FLASH INVOCATION (PROMPT A / PROMPT B / SINGLE-CALL DUAL)
    # ==========================================================================

    @staticmethod
    def _coerce_raw_json_dict(raw_response: Any) -> Dict[str, Any]:
        if hasattr(raw_response, "model_dump"):
            return raw_response.model_dump()
        if isinstance(raw_response, dict):
            return raw_response
        if isinstance(raw_response, str):
            clean = raw_response.strip()
            if clean.startswith("```"):
                clean = re.sub(r"^```(?:json)?\s*", "", clean)
                clean = re.sub(r"\s*```$", "", clean)
            parsed = json.loads(clean)
            if isinstance(parsed, dict):
                return parsed
        raise GeminiGatewayError("Unexpected output format from Gemini Flash for Wellness analysis.")

    async def _execute_gemini_wellness_analysis(
        self,
        summary: WellnessBiometricsSummary,
        calendar_week: int,
        calendar_day: int,
        window: Optional[WellnessTimeWindow] = None,
    ) -> WellnessModelOutput:
        """
        Executes PROMPT A (SERVER_ONLY internal analysis for ATHENA).
        Used for partial-day wake-up / midday runs so no premature user report is generated.
        """
        system_inst, user_prompt = build_wellness_daily_analysis_prompt(
            biometrics_summary=summary.model_dump(exclude_none=True),
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            window_metadata=window.model_dump() if window is not None else None,
        )

        from app.services.audit_trail_service import get_current_audit_context

        active_ctx = get_current_audit_context()
        if active_ctx is not None:
            active_ctx.prompt_builder = "consilium_prompts.build_wellness_daily_analysis_prompt"
            active_ctx.stage = "wellness_daily_internal"
        raw_response = await self.gateway.generate_structured(
            system_instruction=system_inst,
            prompt=user_prompt,
            response_schema=WellnessModelOutput,
            model=GeminiModelRole.FLASH,
            clinical_task=GeminiClinicalTask.WELLNESS_DAILY,
        )

        if isinstance(raw_response, WellnessModelOutput):
            return raw_response
        return WellnessModelOutput.model_validate(self._coerce_raw_json_dict(raw_response))

    async def _execute_gemini_dual_wellness_analysis(
        self,
        summary: WellnessBiometricsSummary,
        window: WellnessTimeWindow,
        calendar_week: int,
        calendar_day: int,
        user_summary: Optional[WellnessBiometricsSummary] = None,
        user_window: Optional[WellnessTimeWindow] = None,
        canonical_report_date: Optional[str] = None,
    ) -> Tuple[WellnessModelOutput, Optional[Dict[str, Any]]]:
        """
        Single-call completed-day dual generation (PROMPT A + PROMPT B).
        Parses and validates `internal_analysis` strictly FIRST, returning raw `user_report`
        dict separately for independent validation & failure isolation.
        Also supports legacy flat WellnessModelOutput mocks gracefully.
        """
        eff_user_summary = user_summary if user_summary is not None else summary
        eff_user_window = user_window if user_window is not None else window
        sanitized_user_facts = self._build_sanitized_user_facts_for_prompt(
            eff_user_summary,
            eff_user_window,
            report_date=canonical_report_date,
        )
        system_inst, user_prompt = build_wellness_dual_daily_analysis_prompt(
            biometrics_summary=summary.model_dump(exclude_none=True),
            sanitized_user_facts=sanitized_user_facts,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            window_metadata=window.model_dump(),
        )

        from app.services.audit_trail_service import get_current_audit_context

        active_ctx = get_current_audit_context()
        if active_ctx is not None:
            active_ctx.prompt_builder = "consilium_prompts.build_wellness_dual_daily_analysis_prompt"
            active_ctx.stage = "wellness_daily_dual"
        raw_envelope = await self.gateway.generate_structured(
            system_instruction=system_inst,
            prompt=user_prompt,
            response_schema=DualWellnessRawEnvelope,
            model=GeminiModelRole.FLASH,
            clinical_task=GeminiClinicalTask.WELLNESS_DAILY,
        )
        raw_dict = self._coerce_raw_json_dict(raw_envelope)

        if isinstance(raw_dict.get("internal_analysis"), dict):
            internal_out = WellnessModelOutput.model_validate(raw_dict["internal_analysis"])
            raw_user = raw_dict.get("user_report")
            return internal_out, (raw_user if isinstance(raw_user, dict) else None)

        # Backward-compatible flat WellnessModelOutput response (e.g. legacy mock tests)
        flat_internal_dict = {
            k: v for k, v in raw_dict.items()
            if k not in ("internal_analysis", "user_report") and v is not None
        }
        internal_out = WellnessModelOutput.model_validate(flat_internal_dict)
        raw_user = raw_dict.get("user_report")
        return internal_out, (raw_user if isinstance(raw_user, dict) else None)

    async def _execute_gemini_user_wellness_only(
        self,
        summary: WellnessBiometricsSummary,
        window: WellnessTimeWindow,
        calendar_week: int,
        calendar_day: int,
        sanitized_context_notes: Optional[List[str]] = None,
        canonical_report_date: Optional[str] = None,
    ) -> UserWellnessNarrativeOutput:
        """
        Executes PROMPT B (CLIENT_FACING User Wellness Report only) for completed-day
        finalization when an earlier partial-day ATHENA internal report already ran.
        """
        sanitized_facts = self._build_sanitized_user_facts_for_prompt(
            summary,
            window,
            report_date=canonical_report_date,
        )
        system_inst, user_prompt = build_wellness_user_daily_report_prompt(
            sanitized_facts=sanitized_facts,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            sanitized_context_notes=sanitized_context_notes,
        )

        from app.services.audit_trail_service import get_current_audit_context

        active_ctx = get_current_audit_context()
        if active_ctx is not None:
            active_ctx.prompt_builder = "consilium_prompts.build_wellness_user_daily_report_prompt"
            active_ctx.stage = "wellness_daily_user_finalization"
        raw_response = await self.gateway.generate_structured(
            system_instruction=system_inst,
            prompt=user_prompt,
            response_schema=UserWellnessNarrativeOutput,
            model=GeminiModelRole.FLASH,
            clinical_task=GeminiClinicalTask.WELLNESS_DAILY,
        )
        if isinstance(raw_response, UserWellnessNarrativeOutput):
            return raw_response
        return UserWellnessNarrativeOutput.model_validate(self._coerce_raw_json_dict(raw_response))

    # ==========================================================================
    # 8. UNIFIED DAILY PROCESSING & COMPLETED-DAY USER FINALIZATION
    # ==========================================================================

    async def process_wellness_for_day(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        trigger: Optional[WellnessTriggerType] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
        auto_trigger_journal: bool = False,
        generate_user_report_when_complete: bool = True,
    ) -> Tuple[WellnessDailyReport, bool]:
        """
        Executes daily Wellness analysis for (week, day).
        Returns (internal_report, is_new: bool).

        Scheduling & Dual-Report Behavior:
        - Idempotent: if internal report already exists for (week, day), returns it untouched.
        - Partial-day run (`effective_now < nominal_end`, e.g. wake-up or 12:00 fallback):
          Generates ONLY the SERVER_ONLY ATHENA report (`is_partial_day=True, window_complete=False`).
          NEVER publishes a premature complete-day User Wellness Report.
        - Completed-day run (`effective_now >= nominal_end`):
          * If NO data: persists SERVER_ONLY NO_DATA report AND CLIENT_FACING NO_DATA user report
            with STRICTLY 0 Gemini calls.
          * If data present: executes ONE single Gemini Flash call (PROMPT A + PROMPT B), persists
            ATHENA's SERVER_ONLY report FIRST, then independently validates & persists the
            CLIENT_FACING User Wellness Report. Any User Report validation/storage error is isolated
            and recorded as `failed_retryable` without breaking ATHENA delivery.
        """
        clean_cycle = (cycle_id or "").strip()
        effective_now = self._ensure_utc(as_of) if as_of is not None else self._now_utc()

        # 1. Idempotency check
        existing = self.get_daily_wellness_report(clean_cycle, calendar_week, calendar_day)
        if existing is not None:
            return existing, False

        cycle = self.cycle_repo.get(clean_cycle)
        patient_id = cycle.patient_id if cycle else "unknown"
        tz_name = self.get_patient_timezone(clean_cycle)

        nominal_start, nominal_end = self.resolve_observation_window(
            clean_cycle, calendar_week, calendar_day
        )
        prev_rep = self.get_previous_daily_wellness_report(
            clean_cycle, calendar_week, calendar_day
        )
        if prev_rep is not None and prev_rep.window and prev_rep.window.end_utc:
            prev_end = self._parse_iso_utc(prev_rep.window.end_utc)
            if (
                prev_end is not None
                and (nominal_start - timedelta(hours=24)) <= prev_end <= nominal_start
            ):
                window_start = prev_end
            else:
                window_start = nominal_start
        else:
            window_start = nominal_start

        is_window_complete = effective_now >= nominal_end
        resolved_trigger = (
            trigger
            or self.evaluate_trigger(clean_cycle, calendar_week, calendar_day, as_of=effective_now)
            or (WellnessTriggerType.COMPLETED_DAY if is_window_complete else WellnessTriggerType.MANUAL)
        )

        if effective_now < nominal_end:
            actual_end = max(effective_now, window_start + timedelta(seconds=1))
        else:
            actual_end = max(nominal_end, window_start + timedelta(seconds=1))

        time_window = WellnessTimeWindow(
            start_utc=window_start.isoformat(),
            end_utc=actual_end.isoformat(),
            user_timezone=tz_name,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            is_complete_day=is_window_complete,
        )
        canonical_report_date = self._resolve_canonical_report_date(
            clean_cycle,
            calendar_week,
            calendar_day,
            tz_name,
            fallback_dt=nominal_start,
        )
        canonical_user_window = WellnessTimeWindow(
            start_utc=nominal_start.isoformat(),
            end_utc=nominal_end.isoformat(),
            user_timezone=tz_name,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            is_complete_day=is_window_complete,
        )

        # 2. Gather genuine measurements + audit excluded simulated/historical counts
        measurements, excl_sim, excl_hist = self.gather_window_measurement_audit(
            cycle_id=clean_cycle,
            start_dt=window_start,
            end_dt=actual_end,
        )

        mode2_episodes = self.mode2_service.get_wellness_episodes_for_window(
            cycle_id=clean_cycle,
            start_dt=window_start,
            end_dt=actual_end,
        )

        now_iso = effective_now.isoformat()
        report_id = (
            f"rep_wellness_{clean_cycle}_w{calendar_week}_d{calendar_day}_{uuid.uuid4().hex[:8]}"
        )[:64]
        sprint_id = f"sprint_{clean_cycle}_w{calendar_week}"[:64]
        if self.weekly_service.sprint_repo.get(sprint_id) is None:
            self.weekly_service.sprint_repo.create(
                sprint_id=sprint_id,
                cycle_id=clean_cycle,
                sprint_number=calendar_week,
                status="active",
                commit=commit,
            )

        # 3. Absence of data -> Deterministic NO_DATA report (STRICTLY 0 Gemini calls!)
        if not measurements and not mode2_episodes:
            empty_summary = WellnessBiometricsSummary(
                threshold_context=self._resolve_threshold_context(clean_cycle),
                coverage=WellnessCoverageSummary(
                    window_duration_hours=round(
                        max(0.0, (actual_end - window_start).total_seconds() / 3600.0), 2
                    ),
                    is_complete_24h_window=is_window_complete,
                    active_measurement_hours=0,
                    coverage_ratio=0.0,
                    longest_gap_hours=round(
                        max(0.0, (actual_end - window_start).total_seconds() / 3600.0), 2
                    ),
                    excluded_simulated_count=excl_sim,
                    excluded_historical_count=excl_hist,
                    missing_categories=["heart_rate", "spo2", "sleep", "activity", "blood_pressure"],
                ),
            )
            no_data_report = WellnessDailyReport(
                report_id=report_id,
                cycle_id=clean_cycle,
                patient_id=patient_id,
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                status=WellnessStatus.NO_DATA,
                trigger=resolved_trigger,
                window=time_window,
                is_partial_day=not is_window_complete,
                window_complete=is_window_complete,
                factual_summary=empty_summary,
                interpretation=None,
                summary="NO_DATA: No objective biometric measurements recorded for this day.",
                assessment=None,
                created_at_utc=now_iso,
            )

            cycle = self.cycle_repo.get_fresh(clean_cycle)
            if cycle is not None and cycle.status != "active":
                if commit:
                    self.db.rollback()
                raise ConsiliumCycleInactiveError(
                    f"Cannot save wellness daily report for inactive cycle '{clean_cycle}' (status='{cycle.status}')."
                )

            no_data_payload = no_data_report.model_dump()
            no_data_payload["sprint_id"] = sprint_id
            self.report_repo.create_next_version(
                cycle_id=clean_cycle,
                sprint_id=sprint_id,
                model="aegis-wellness-analyzer",
                report_type=WELLNESS_DAILY_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=no_data_payload,
                report_id=report_id,
                commit=commit,
            )

            # If the full 24h day is complete, also persist honest NO_DATA user report (0 Gemini calls)
            if (
                is_window_complete
                and generate_user_report_when_complete
                and self.get_user_wellness_report_record(clean_cycle, calendar_week, calendar_day) is None
            ):
                try:
                    no_data_user = self.build_no_data_user_wellness_report(
                        calendar_week=calendar_week,
                        calendar_day=calendar_day,
                        window=canonical_user_window,
                        report_date=canonical_report_date,
                    )
                    self._persist_client_user_wellness_report(
                        cycle_id=clean_cycle,
                        sprint_id=sprint_id,
                        user_report=no_data_user,
                        model_name="aegis-wellness-analyzer",
                        commit=commit,
                    )
                except Exception as u_err:
                    logger.warning(
                        "Failed to persist NO_DATA user wellness report for %s w%d d%d: %s",
                        clean_cycle,
                        calendar_week,
                        calendar_day,
                        u_err,
                    )

            if auto_trigger_journal:
                await self._auto_trigger_journal(clean_cycle, calendar_week, calendar_day, effective_now)

            return no_data_report, True

        # 4. Data present -> Deep deterministic factual evidence package
        factual_summary = self.build_factual_biometrics_summary(
            measurements=measurements,
            mode2_episodes=mode2_episodes,
            window_start=window_start,
            window_end=actual_end,
            user_timezone=tz_name,
            cycle_id=clean_cycle,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            excluded_simulated_count=excl_sim,
            excluded_historical_count=excl_hist,
        )

        # Keep User Wellness Report strictly bounded to canonical 24h [nominal_start, nominal_end)
        # so an earlier partial-day ATHENA window (prev_end) NEVER double-counts Day N-1 afternoon into Day N!
        user_factual_summary = factual_summary
        if is_window_complete and generate_user_report_when_complete and window_start != nominal_start:
            u_meas, u_excl_sim, u_excl_hist = self.gather_window_measurement_audit(
                cycle_id=clean_cycle,
                start_dt=nominal_start,
                end_dt=nominal_end,
            )
            user_factual_summary = self.build_factual_biometrics_summary(
                measurements=u_meas,
                mode2_episodes=None,
                window_start=nominal_start,
                window_end=nominal_end,
                user_timezone=tz_name,
                cycle_id=clean_cycle,
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                excluded_simulated_count=u_excl_sim,
                excluded_historical_count=u_excl_hist,
            )

        raw_user_dict: Optional[Dict[str, Any]] = None
        user_day_has_measurements = user_factual_summary.total_measurements > 0
        should_run_dual = bool(
            is_window_complete and generate_user_report_when_complete and user_day_has_measurements
        )

        with audit_scope(
            patient_id=patient_id,
            cycle_id=clean_cycle,
            sprint_id=sprint_id,
            stage="wellness_daily",
            input_context_summary={
                "calendar_week": calendar_week,
                "calendar_day": calendar_day,
                "window_complete": is_window_complete,
                "dual_generation": should_run_dual,
            },
            audit_service=getattr(self.gateway, "audit_service", None),
        ) as wellness_audit_ctx:
            if should_run_dual:
                interpretation, raw_user_dict = await self._execute_gemini_dual_wellness_analysis(
                    summary=factual_summary,
                    window=time_window,
                    calendar_week=calendar_week,
                    calendar_day=calendar_day,
                    user_summary=user_factual_summary,
                    user_window=canonical_user_window,
                    canonical_report_date=canonical_report_date,
                )
            else:
                interpretation = await self._execute_gemini_wellness_analysis(
                    summary=factual_summary,
                    calendar_week=calendar_week,
                    calendar_day=calendar_day,
                    window=time_window,
                )
            wellness_call_id = (
                wellness_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
            )
            wellness_audit_svc = wellness_audit_ctx.audit_service or getattr(self.gateway, "audit_service", None)

        ready_report = WellnessDailyReport(
            report_id=report_id,
            cycle_id=clean_cycle,
            patient_id=patient_id,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            status=WellnessStatus.READY,
            trigger=resolved_trigger,
            window=time_window,
            is_partial_day=not is_window_complete,
            window_complete=is_window_complete,
            factual_summary=factual_summary,
            interpretation=interpretation,
            summary=interpretation.summary_for_athena,
            assessment=interpretation.summary_for_athena,
            created_at_utc=now_iso,
        )

        cycle = self.cycle_repo.get_fresh(clean_cycle)
        if cycle is not None and cycle.status != "active":
            if commit:
                self.db.rollback()
            raise ConsiliumCycleInactiveError(
                f"Cannot save wellness daily report for inactive cycle '{clean_cycle}' (status='{cycle.status}')."
            )

        resolved_model = resolve_gateway_report_model(
            self.gateway,
            GeminiModelRole.FLASH,
            GeminiClinicalTask.WELLNESS_DAILY,
        )
        ready_payload = ready_report.model_dump()
        ready_payload["sprint_id"] = sprint_id
        if wellness_call_id:
            ready_payload["audit_call_id"] = wellness_call_id

        # Persist ATHENA SERVER_ONLY report FIRST — independent of User Report outcome!
        with audit_scope(
            patient_id=patient_id,
            cycle_id=clean_cycle,
            sprint_id=sprint_id,
            stage="wellness_daily",
            audit_service=wellness_audit_svc,
        ) as persist_w_ctx:
            persist_w_ctx.last_call_id = wellness_call_id
            self.report_repo.create_next_version(
                cycle_id=clean_cycle,
                sprint_id=sprint_id,
                model=resolved_model,
                report_type=WELLNESS_DAILY_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=ready_payload,
                report_id=report_id,
                commit=commit,
            )

            # Independently validate & persist CLIENT_FACING User Wellness Report (ONLY if 24h day is complete)
            if (
                is_window_complete
                and generate_user_report_when_complete
                and self.get_user_wellness_report_record(clean_cycle, calendar_week, calendar_day) is None
            ):
                try:
                    if not user_day_has_measurements:
                        client_report = self.build_no_data_user_wellness_report(
                            calendar_week=calendar_week,
                            calendar_day=calendar_day,
                            window=canonical_user_window,
                            report_date=canonical_report_date,
                        )
                    else:
                        if raw_user_dict is None:
                            raise ValueError("Model response omitted 'user_report' payload.")
                        narrative = UserWellnessNarrativeOutput.model_validate(raw_user_dict)
                        client_report = self.assemble_client_user_wellness_report(
                            narrative=narrative,
                            summary=user_factual_summary,
                            window=canonical_user_window,
                            calendar_week=calendar_week,
                            calendar_day=calendar_day,
                            report_date=canonical_report_date,
                        )
                    self._persist_client_user_wellness_report(
                        cycle_id=clean_cycle,
                        sprint_id=sprint_id,
                        user_report=client_report,
                        model_name=resolved_model,
                        commit=commit,
                    )
                except Exception as user_err:
                    # Strict Failure Isolation: ATHENA report is already persisted & unaffected!
                    logger.warning(
                        "Isolated failure validating/persisting User Wellness Report for %s w%d d%d "
                        "(ATHENA internal report succeeded): %s",
                        clean_cycle,
                        calendar_week,
                        calendar_day,
                        user_err,
                    )
                    self._record_user_wellness_day_status(
                        cycle_id=clean_cycle,
                        calendar_week=calendar_week,
                        calendar_day=calendar_day,
                        day_status=WellnessDayStatus.FAILED_RETRYABLE,
                        period_end_utc=canonical_user_window.end_utc,
                        error_code="user_report_validation_or_storage_failed",
                        commit=commit,
                    )

        if auto_trigger_journal:
            await self._auto_trigger_journal(clean_cycle, calendar_week, calendar_day, effective_now)

        return ready_report, True

    async def finalize_user_wellness_for_day(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Tuple[Optional[ClientUserWellnessReport], bool, WellnessDayStatus]:
        """
        Safe completed-day finalization for the User Wellness Report.
        - STRICTLY refuses to publish a report before `nominal_end` (returns `(None, False, PENDING)`).
        - Idempotent: returns existing user report with 0 AI calls if already persisted.
        - If NO internal report exists yet for this completed day: delegates to single-call dual
          `process_wellness_for_day` so BOTH reports are generated in 1 Gemini call.
        - If an earlier partial-day internal report already ran (e.g. wake-up / midday):
          recomputes the full 24h deterministic evidence package `[nominal_start, nominal_end)`
          and runs PROMPT B (or deterministic NO_DATA with 0 AI calls if empty).
        """
        clean_cycle = (cycle_id or "").strip()
        effective_now = self._ensure_utc(as_of) if as_of is not None else self._now_utc()

        # 1. Idempotency: return existing CLIENT_FACING report untouched
        existing_user = self.get_user_wellness_report_record(clean_cycle, calendar_week, calendar_day)
        if existing_user is not None:
            _, parsed_u = existing_user
            st = (
                WellnessDayStatus.NO_DATA
                if parsed_u.status == "no_data"
                else WellnessDayStatus.READY
            )
            return parsed_u, False, st

        # 2. Enforce completed 24h observation period (NEVER publish a partial day as complete!)
        nominal_start, nominal_end = self.resolve_observation_window(
            clean_cycle, calendar_week, calendar_day
        )
        if effective_now < nominal_end:
            return None, False, WellnessDayStatus.PENDING

        # 3. If no internal ATHENA report exists yet for this completed day -> 1-call dual path!
        existing_internal = self.get_daily_wellness_report(clean_cycle, calendar_week, calendar_day)
        if existing_internal is None:
            await self.process_wellness_for_day(
                cycle_id=clean_cycle,
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                trigger=WellnessTriggerType.COMPLETED_DAY,
                as_of=effective_now,
                commit=commit,
                auto_trigger_journal=False,
                generate_user_report_when_complete=True,
            )
            created_user = self.get_user_wellness_report_record(
                clean_cycle, calendar_week, calendar_day
            )
            if created_user is not None:
                _, parsed_u = created_user
                st = (
                    WellnessDayStatus.NO_DATA
                    if parsed_u.status == "no_data"
                    else WellnessDayStatus.READY
                )
                return parsed_u, True, st
            return None, False, WellnessDayStatus.FAILED_RETRYABLE

        # 4. Earlier partial-day internal report existed -> finalize full 24h User Report cleanly
        tz_name = self.get_patient_timezone(clean_cycle)
        sprint_id = f"sprint_{clean_cycle}_w{calendar_week}"[:64]
        if self.weekly_service.sprint_repo.get(sprint_id) is None:
            self.weekly_service.sprint_repo.create(
                sprint_id=sprint_id,
                cycle_id=clean_cycle,
                sprint_number=calendar_week,
                status="active",
                commit=commit,
            )

        full_window = WellnessTimeWindow(
            start_utc=nominal_start.isoformat(),
            end_utc=nominal_end.isoformat(),
            user_timezone=tz_name,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            is_complete_day=True,
        )
        canonical_report_date = self._resolve_canonical_report_date(
            clean_cycle,
            calendar_week,
            calendar_day,
            tz_name,
            fallback_dt=nominal_start,
        )

        self._record_user_wellness_day_status(
            cycle_id=clean_cycle,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            day_status=WellnessDayStatus.PROCESSING,
            period_end_utc=full_window.end_utc,
            commit=commit,
        )

        measurements, excl_sim, excl_hist = self.gather_window_measurement_audit(
            cycle_id=clean_cycle,
            start_dt=nominal_start,
            end_dt=nominal_end,
        )

        # Deterministic NO_DATA user report with 0 Gemini calls
        if not measurements:
            no_data_user = self.build_no_data_user_wellness_report(
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                window=full_window,
                report_date=canonical_report_date,
            )
            self._persist_client_user_wellness_report(
                cycle_id=clean_cycle,
                sprint_id=sprint_id,
                user_report=no_data_user,
                model_name="aegis-wellness-analyzer",
                commit=commit,
            )
            return no_data_user, True, WellnessDayStatus.NO_DATA

        full_summary = self.build_factual_biometrics_summary(
            measurements=measurements,
            mode2_episodes=None,
            window_start=nominal_start,
            window_end=nominal_end,
            user_timezone=tz_name,
            cycle_id=clean_cycle,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            excluded_simulated_count=excl_sim,
            excluded_historical_count=excl_hist,
        )

        cycle = self.cycle_repo.get(clean_cycle)
        patient_id = cycle.patient_id if cycle else "unknown"
        resolved_model = resolve_gateway_report_model(
            self.gateway,
            GeminiModelRole.FLASH,
            GeminiClinicalTask.WELLNESS_DAILY,
        )

        try:
            with audit_scope(
                patient_id=patient_id,
                cycle_id=clean_cycle,
                sprint_id=sprint_id,
                stage="wellness_user_daily",
                input_context_summary={
                    "calendar_week": calendar_week,
                    "calendar_day": calendar_day,
                    "finalization_after_partial_internal": True,
                },
                audit_service=getattr(self.gateway, "audit_service", None),
            ):
                narrative = await self._execute_gemini_user_wellness_only(
                    summary=full_summary,
                    window=full_window,
                    calendar_week=calendar_week,
                    calendar_day=calendar_day,
                    canonical_report_date=canonical_report_date,
                )
                client_report = self.assemble_client_user_wellness_report(
                    narrative=narrative,
                    summary=full_summary,
                    window=full_window,
                    calendar_week=calendar_week,
                    calendar_day=calendar_day,
                    report_date=canonical_report_date,
                )
                self._persist_client_user_wellness_report(
                    cycle_id=clean_cycle,
                    sprint_id=sprint_id,
                    user_report=client_report,
                    model_name=resolved_model,
                    commit=commit,
                )
            return client_report, True, WellnessDayStatus.READY
        except Exception as err:
            logger.warning(
                "User wellness completed-day finalization failed for %s w%d d%d: %s",
                clean_cycle,
                calendar_week,
                calendar_day,
                err,
            )
            self._record_user_wellness_day_status(
                cycle_id=clean_cycle,
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                day_status=WellnessDayStatus.FAILED_RETRYABLE,
                period_end_utc=full_window.end_utc,
                error_code="user_report_finalization_failed",
                commit=commit,
            )
            return None, False, WellnessDayStatus.FAILED_RETRYABLE

    async def _auto_trigger_journal(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        as_of: datetime,
    ) -> None:
        """
        Triggers Athena Daily Journal closure ONLY if the full 24-hour observation window
        [nominal_start, nominal_end) relative to T0 has already completed (as_of >= nominal_end).
        """
        _, nominal_end = self.resolve_observation_window(
            cycle_id, calendar_week, calendar_day
        )
        eff_as_of = self._ensure_utc(as_of)
        if eff_as_of < nominal_end:
            return

        if self.journal_service is None:
            from app.services.athena_daily_journal_service import AthenaDailyJournalService

            self.journal_service = AthenaDailyJournalService(
                db=self.db,
                gateway=self.gateway,
                now_provider=self.now_provider,
            )
        try:
            await self.journal_service.close_daily_journal(
                cycle_id=cycle_id,
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                as_of=eff_as_of,
            )
        except Exception as j_err:
            logger.warning(
                "Auto-trigger Athena Daily Journal for cycle %s w%d d%d failed: %s",
                cycle_id,
                calendar_week,
                calendar_day,
                j_err,
            )

    # ==========================================================================
    # 9. DISCOVERY & SCHEDULING HELPERS
    # ==========================================================================

    def get_pending_wellness_windows(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> List[Tuple[int, int, WellnessTriggerType]]:
        """
        Discovers all (week, day) observation periods for cycle_id that have
        met a valid trigger (wake-up or midday fallback) and do NOT yet have
        a persisted SERVER_ONLY WellnessDailyReport.
        """
        clean_cycle = (cycle_id or "").strip()
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(clean_cycle)
        if anchor_dt is None:
            return []

        effective_now = self._ensure_utc(as_of) if as_of is not None else self._now_utc()
        if effective_now <= anchor_dt:
            return []

        hours_elapsed = (effective_now - anchor_dt).total_seconds() / 3600.0
        existing_reports = self.list_wellness_reports(clean_cycle)
        total_days_elapsed = max(int(hours_elapsed // 24) + 1, len(existing_reports) + 1)
        existing_days = {(r.calendar_week, r.calendar_day) for r in existing_reports}

        pending: List[Tuple[int, int, WellnessTriggerType]] = []
        for day_idx in range(1, total_days_elapsed + 1):
            w = (day_idx - 1) // 7 + 1
            d = (day_idx - 1) % 7 + 1
            if (w, d) in existing_days:
                continue

            trig = self.evaluate_trigger(clean_cycle, w, d, as_of=effective_now)
            if trig is not None:
                pending.append((w, d, trig))

        return pending

    def get_completed_pending_user_wellness_windows(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> List[Tuple[int, int]]:
        """
        Discovers all COMPLETED 24-hour (week, day) windows (`nominal_end <= as_of`)
        for cycle_id that do NOT yet have a persisted CLIENT_FACING user_wellness_daily_report.
        NEVER returns incomplete/partial days.
        """
        clean_cycle = (cycle_id or "").strip()
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(clean_cycle)
        if anchor_dt is None:
            return []

        effective_now = self._ensure_utc(as_of) if as_of is not None else self._now_utc()
        if effective_now <= anchor_dt:
            return []

        hours_elapsed = (effective_now - anchor_dt).total_seconds() / 3600.0
        completed_days_count = int(hours_elapsed // 24)
        if completed_days_count <= 0:
            return []

        existing_user_map = self.list_user_wellness_reports(clean_cycle)
        pending: List[Tuple[int, int]] = []
        for day_idx in range(1, completed_days_count + 1):
            w = (day_idx - 1) // 7 + 1
            d = (day_idx - 1) % 7 + 1
            if (w, d) in existing_user_map:
                continue
            _, nominal_end = self.resolve_observation_window(clean_cycle, w, d)
            if effective_now >= nominal_end:
                pending.append((w, d))
        return pending

    # ==========================================================================
    # 10. CLIENT-FACING WELLNESS JOURNAL HIERARCHY (WEEK -> DAY) & SYNC STATUS
    # ==========================================================================

    def _resolve_cycle_base_anchor(self, cycle_id: str) -> Optional[datetime]:
        anchor = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor is not None:
            return self._ensure_utc(anchor)
        cycle = self.cycle_repo.get(cycle_id)
        if cycle is not None:
            base = cycle.started_at or cycle.created_at
            if base is not None:
                return self._ensure_utc(base)
        return None

    def _resolve_nominal_day_bounds(
        self,
        base_anchor: datetime,
        calendar_week: int,
        calendar_day: int,
    ) -> Tuple[datetime, datetime]:
        offset_days = (calendar_week - 1) * 7 + (calendar_day - 1)
        start_dt = base_anchor + timedelta(days=offset_days)
        end_dt = base_anchor + timedelta(days=offset_days + 1)
        if calendar_week == 1 and calendar_day == 1:
            start_dt = base_anchor - timedelta(minutes=10)
        return start_dt, end_dt

    def build_wellness_journal(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> WellnessJournalResponse:
        """
        Builds the authoritative read-only Wellness Journal hierarchy for an active cycle:
          Patient (session) -> Active Cycle -> Week (newest first) -> Day (newest first) -> User Report.

        Rules:
        - Never exposes SERVER_ONLY internal reports or other cycles' reports.
        - First open of a new active cycle (including a newly activated NEO cycle) returns
          virtual `Week 1 -> Day 1 -> pending` with the exact placeholder copy.
        - Never fabricates future completed days or future empty weeks.
        - Completed days with zero measurements honestly show `no_data` (never infinite pending).
        """
        clean_cycle = (cycle_id or "").strip()
        effective_now = self._ensure_utc(as_of) if as_of is not None else self._now_utc()
        tz_name = self.get_patient_timezone(clean_cycle)

        user_reports_map = self.list_user_wellness_reports(clean_cycle)
        status_map = self._get_latest_user_wellness_statuses(clean_cycle)
        schedule_anchor = self.weekly_service.find_schedule_anchor_timestamp(clean_cycle)

        # Case 1: Fresh active cycle (including newly activated NEO cycle) before T0 schedule anchor
        # is established & with no user reports -> strictly virtual Week 1 -> Day 1 -> pending.
        # NEVER fall back to cycle.started_at/created_at to fabricate elapsed no_data days before T0!
        if schedule_anchor is None and not user_reports_map:
            virtual_day = WellnessJournalDayEntry(
                calendar_week=1,
                calendar_day=1,
                report_date=self._format_local_date(effective_now, tz_name),
                period_start_utc=None,
                period_end_utc=None,
                status=WellnessDayStatus.PENDING,
                is_placeholder=True,
                placeholder_text=FIRST_DAY_PENDING_PLACEHOLDER,
                has_full_report=False,
            )
            return WellnessJournalResponse(
                cycle_id=clean_cycle,
                user_timezone=tz_name,
                current_week=1,
                current_day=1,
                is_initial_empty_cycle=True,
                total_ready_reports=0,
                weeks=[
                    WellnessJournalWeekGroup(
                        week_number=1,
                        start_date=virtual_day.report_date,
                        end_date=virtual_day.report_date,
                        ready_days_count=0,
                        total_days_count=1,
                        days=[virtual_day],
                    )
                ],
            )

        base_anchor = self._ensure_utc(schedule_anchor) if schedule_anchor is not None else self._resolve_cycle_base_anchor(clean_cycle)
        eff_anchor = base_anchor or effective_now
        elapsed_hours = max(0.0, (effective_now - eff_anchor).total_seconds() / 3600.0)
        current_day_index = int(elapsed_hours // 24) + 1
        current_week = ((current_day_index - 1) // 7) + 1
        current_day = ((current_day_index - 1) % 7) + 1

        max_persisted_idx = 0
        for w, d in user_reports_map.keys():
            max_persisted_idx = max(max_persisted_idx, (w - 1) * 7 + d)
        for w, d in status_map.keys():
            max_persisted_idx = max(max_persisted_idx, (w - 1) * 7 + d)

        max_day_index = max(1, current_day_index, max_persisted_idx)
        total_ready_reports = sum(
            1 for (_, rep) in user_reports_map.values() if rep.status == "ready"
        )
        is_initial_empty = (len(user_reports_map) == 0 and current_day_index == 1)

        days_by_week: Dict[int, List[WellnessJournalDayEntry]] = {}
        for day_idx in range(1, max_day_index + 1):
            w = ((day_idx - 1) // 7) + 1
            d = ((day_idx - 1) % 7) + 1
            nom_start, nom_end = self._resolve_nominal_day_bounds(eff_anchor, w, d)
            rep_date = self._format_local_date(eff_anchor + timedelta(days=day_idx - 1), tz_name)

            if (w, d) in user_reports_map:
                row, parsed_rep = user_reports_map[(w, d)]
                day_st = (
                    WellnessDayStatus.NO_DATA
                    if parsed_rep.status == "no_data"
                    else WellnessDayStatus.READY
                )
                entry = WellnessJournalDayEntry(
                    calendar_week=w,
                    calendar_day=d,
                    report_date=parsed_rep.report_date,
                    period_start_utc=parsed_rep.period_start_utc,
                    period_end_utc=parsed_rep.period_end_utc,
                    status=day_st,
                    is_placeholder=False,
                    placeholder_text=None,
                    report_id=row.report_id,
                    title=parsed_rep.title,
                    summary=parsed_rep.summary,
                    highlights=list(parsed_rep.highlights),
                    metrics=dict(parsed_rep.metrics),
                    data_quality=parsed_rep.data_quality,
                    has_full_report=True,
                    updated_at_utc=(
                        self._ensure_utc(row.created_at).isoformat() if row.created_at else None
                    ),
                )
            else:
                tracked = status_map.get((w, d))
                tracked_status = str(tracked.get("status") or "").lower() if tracked else ""
                if tracked_status == WellnessDayStatus.PROCESSING.value:
                    entry = WellnessJournalDayEntry(
                        calendar_week=w,
                        calendar_day=d,
                        report_date=rep_date,
                        period_start_utc=nom_start.isoformat(),
                        period_end_utc=nom_end.isoformat(),
                        status=WellnessDayStatus.PROCESSING,
                        is_placeholder=False,
                        placeholder_text="Preparing your daily wellness summary.",
                        has_full_report=False,
                        updated_at_utc=tracked.get("updated_at_utc") if tracked else None,
                    )
                elif tracked_status == WellnessDayStatus.FAILED_RETRYABLE.value:
                    entry = WellnessJournalDayEntry(
                        calendar_week=w,
                        calendar_day=d,
                        report_date=rep_date,
                        period_start_utc=nom_start.isoformat(),
                        period_end_utc=nom_end.isoformat(),
                        status=WellnessDayStatus.FAILED_RETRYABLE,
                        is_placeholder=False,
                        placeholder_text="Daily wellness summary could not be prepared yet and will retry automatically.",
                        has_full_report=False,
                        updated_at_utc=tracked.get("updated_at_utc") if tracked else None,
                    )
                elif effective_now < nom_end:
                    # Ongoing (incomplete) day -> pending; Week 1 Day 1 initial uses exact required placeholder
                    use_first_placeholder = (w == 1 and d == 1 and len(user_reports_map) == 0)
                    entry = WellnessJournalDayEntry(
                        calendar_week=w,
                        calendar_day=d,
                        report_date=rep_date,
                        period_start_utc=nom_start.isoformat(),
                        period_end_utc=nom_end.isoformat(),
                        status=WellnessDayStatus.PENDING,
                        is_placeholder=use_first_placeholder,
                        placeholder_text=(
                            FIRST_DAY_PENDING_PLACEHOLDER
                            if use_first_placeholder
                            else "Monitoring in progress. Your daily wellness summary will appear after this day concludes."
                        ),
                        has_full_report=False,
                    )
                else:
                    # Completed 24h day with no persisted user report yet -> check if genuine data exists
                    day_meas = self.gather_genuine_measurements(
                        cycle_id=clean_cycle,
                        start_dt=nom_start,
                        end_dt=nom_end,
                    )
                    if not day_meas:
                        entry = WellnessJournalDayEntry(
                            calendar_week=w,
                            calendar_day=d,
                            report_date=rep_date,
                            period_start_utc=nom_start.isoformat(),
                            period_end_utc=nom_end.isoformat(),
                            status=WellnessDayStatus.NO_DATA,
                            is_placeholder=False,
                            placeholder_text=None,
                            title="No Measurements Recorded",
                            summary="No smartwatch or manual measurements were recorded during this day.",
                            has_full_report=False,
                        )
                    else:
                        entry = WellnessJournalDayEntry(
                            calendar_week=w,
                            calendar_day=d,
                            report_date=rep_date,
                            period_start_utc=nom_start.isoformat(),
                            period_end_utc=nom_end.isoformat(),
                            status=WellnessDayStatus.PENDING,
                            is_placeholder=False,
                            placeholder_text="Daily measurements are recorded and awaiting wellness summary preparation.",
                            has_full_report=False,
                        )

            days_by_week.setdefault(w, []).append(entry)

        # Sort weeks descending (latest week on top), and inside each week sort days descending
        week_groups: List[WellnessJournalWeekGroup] = []
        for w_num in sorted(days_by_week.keys(), reverse=True):
            w_days = sorted(days_by_week[w_num], key=lambda item: item.calendar_day, reverse=True)
            dates = [d.report_date for d in w_days if d.report_date]
            week_groups.append(
                WellnessJournalWeekGroup(
                    week_number=w_num,
                    start_date=min(dates) if dates else None,
                    end_date=max(dates) if dates else None,
                    ready_days_count=sum(
                        1 for item in w_days if item.status == WellnessDayStatus.READY
                    ),
                    total_days_count=len(w_days),
                    days=w_days,
                )
            )

        return WellnessJournalResponse(
            cycle_id=clean_cycle,
            user_timezone=tz_name,
            current_week=current_week,
            current_day=current_day,
            is_initial_empty_cycle=is_initial_empty,
            total_ready_reports=total_ready_reports,
            weeks=week_groups,
        )

    def get_user_wellness_day_detail(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        as_of: Optional[datetime] = None,
    ) -> Optional[WellnessDailyReportDetailResponse]:
        """Returns the full CLIENT_FACING daily user wellness report or day status for (week, day)."""
        clean_cycle = (cycle_id or "").strip()
        tz_name = self.get_patient_timezone(clean_cycle)

        rec = self.get_user_wellness_report_record(clean_cycle, calendar_week, calendar_day)
        if rec is not None:
            row, parsed_rep = rec
            return WellnessDailyReportDetailResponse(
                cycle_id=clean_cycle,
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                report_date=parsed_rep.report_date,
                period_start_utc=parsed_rep.period_start_utc,
                period_end_utc=parsed_rep.period_end_utc,
                user_timezone=parsed_rep.user_timezone,
                status=(
                    WellnessDayStatus.NO_DATA
                    if parsed_rep.status == "no_data"
                    else WellnessDayStatus.READY
                ),
                is_placeholder=False,
                placeholder_text=None,
                report_id=row.report_id,
                report=parsed_rep,
                created_at_utc=(
                    self._ensure_utc(row.created_at).isoformat() if row.created_at else None
                ),
            )

        journal = self.build_wellness_journal(clean_cycle, as_of=as_of)
        for wg in journal.weeks:
            if wg.week_number == calendar_week:
                for de in wg.days:
                    if de.calendar_day == calendar_day:
                        return WellnessDailyReportDetailResponse(
                            cycle_id=clean_cycle,
                            calendar_week=calendar_week,
                            calendar_day=calendar_day,
                            report_date=de.report_date,
                            period_start_utc=de.period_start_utc,
                            period_end_utc=de.period_end_utc,
                            user_timezone=tz_name,
                            status=de.status,
                            is_placeholder=de.is_placeholder,
                            placeholder_text=de.placeholder_text,
                            report_id=de.report_id,
                            report=None,
                            created_at_utc=de.updated_at_utc,
                        )
        return None

    def build_wellness_sync_status(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> WellnessSyncStatusResponse:
        """Builds minimal read-only sync & report readiness status for the active cycle."""
        clean_cycle = (cycle_id or "").strip()
        tz_name = self.get_patient_timezone(clean_cycle)

        live_measurements = self.measurement_repo.list_by_cycle(
            cycle_id=clean_cycle,
            is_historical=False,
            is_simulated=False,
            limit=10,
        )
        latest_m = live_measurements[-1] if live_measurements else None

        journal = self.build_wellness_journal(clean_cycle, as_of=as_of)
        pending_cnt = 0
        processing_cnt = 0
        ready_cnt = 0
        no_data_cnt = 0
        failed_cnt = 0

        latest_ready_entry: Optional[WellnessJournalDayEntry] = None
        for wg in journal.weeks:
            for de in wg.days:
                if de.status == WellnessDayStatus.PENDING:
                    pending_cnt += 1
                elif de.status == WellnessDayStatus.PROCESSING:
                    processing_cnt += 1
                elif de.status == WellnessDayStatus.READY:
                    ready_cnt += 1
                    if latest_ready_entry is None:
                        latest_ready_entry = de
                elif de.status == WellnessDayStatus.NO_DATA:
                    no_data_cnt += 1
                elif de.status == WellnessDayStatus.FAILED_RETRYABLE:
                    failed_cnt += 1

        if processing_cnt > 0:
            j_state: Literal["pending", "processing", "ready", "no_data", "failed_retryable"] = "processing"
        elif failed_cnt > 0:
            j_state = "failed_retryable"
        elif ready_cnt > 0:
            j_state = "ready"
        elif no_data_cnt > 0 and pending_cnt == 0:
            j_state = "no_data"
        else:
            j_state = "pending"

        return WellnessSyncStatusResponse(
            cycle_id=clean_cycle,
            user_timezone=tz_name,
            latest_measurement_at_utc=(
                self._ensure_utc(latest_m.measured_at).isoformat() if latest_m else None
            ),
            latest_measurement_ingested_at_utc=(
                self._ensure_utc(latest_m.ingested_at).isoformat()
                if (latest_m and latest_m.ingested_at)
                else None
            ),
            latest_measurement_source=latest_m.source if latest_m else None,
            latest_ready_report_id=latest_ready_entry.report_id if latest_ready_entry else None,
            latest_ready_week=latest_ready_entry.calendar_week if latest_ready_entry else None,
            latest_ready_day=latest_ready_entry.calendar_day if latest_ready_entry else None,
            latest_ready_period_end_utc=(
                latest_ready_entry.period_end_utc if latest_ready_entry else None
            ),
            latest_ready_created_at_utc=(
                latest_ready_entry.updated_at_utc if latest_ready_entry else None
            ),
            journal_state=j_state,
            pending_days_count=pending_cnt,
            processing_days_count=processing_cnt,
            ready_days_count=ready_cnt,
            no_data_days_count=no_data_cnt,
            failed_retryable_days_count=failed_cnt,
            has_retryable_error=failed_cnt > 0,
        )
