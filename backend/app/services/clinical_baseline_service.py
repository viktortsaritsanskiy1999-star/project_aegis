"""
HR-01: Authoritative Clinical Baseline Service.

Single server-side source of truth for primary resting HR baseline per MedicalCycle:
- Computes the exact mathematical median (including even sample counts, rounded half-up
  for canonical integer BPM alongside exact float value).
- Preserves original raw 24-hour smartwatch HR samples in `health_measurements` with
  `is_historical=True`, `phase="historical"`, `ingestion_mode="historical"` (strictly
  excluding them from live Mode 2 operational alerts).
- Persists the structured clinical baseline separately in `model_reports` under
  `report_type="authoritative_clinical_baseline"` scoped strictly to `(patient_id, cycle_id)`.
- Never mixes clinical baseline with operational current pulse telemetry and is NEVER
  automatically overwritten by subsequent live or backfill measurements.
- Never fabricates baseline values when 24-hour coverage is empty or insufficient.
- Distinguishes explicit manual pulse input (`origin="manual_input"`) from 24-hour watch
  history (`origin="watch_24h_history"`).
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.health import (
    ClinicalBaselineCreateRequest,
    ClinicalBaselineHrSample,
    ClinicalBaselineProvenance,
    ClinicalBaselineResponse,
    HealthMeasurementCreate,
    IngestionMode,
    PULSE_MAX,
    PULSE_MIN,
)
from app.schemas.privacy import PrivacyLevel


AUTHORITATIVE_CLINICAL_BASELINE_REPORT_TYPE = "authoritative_clinical_baseline"
CLINICAL_BASELINE_MODEL_NAME = "aegis_clinical_baseline_v1"
CLINICAL_BASELINE_HISTORY_NOTE = "clinical_baseline_24h"
CLINICAL_BASELINE_DEFAULT_WINDOW_HOURS = 24.0
CLINICAL_BASELINE_MAX_FUTURE_SKEW = timedelta(minutes=5)
CLINICAL_BASELINE_BATCH_CHUNK_SIZE = 1000


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_mathematical_median(values: List[int]) -> Tuple[Optional[int], Optional[float]]:
    """
    Computes the exact mathematical median of a non-empty list of integers:
    - Odd n: sorted[n // 2]
    - Even n: (sorted[n // 2 - 1] + sorted[n // 2]) / 2.0
    Canonical integer BPM uses deterministic ROUND_HALF_UP (e.g. 72.5 -> 73).
    Returns (None, None) for an empty list without fabricating any fallback.
    """
    if not values:
        return None, None
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    mid = n // 2
    if n % 2 == 1:
        exact = float(sorted_vals[mid])
        rounded = int(sorted_vals[mid])
        return rounded, exact
    exact = (sorted_vals[mid - 1] + sorted_vals[mid]) / 2.0
    rounded = int(Decimal(str(exact)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return rounded, exact


class ClinicalBaselineService:
    """
    Authoritative backend calculator & repository wrapper for HR-01 Clinical Baseline.
    """

    def __init__(
        self,
        db: Session,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db = db
        self.report_repo = ModelReportRepository(db)
        self.measurement_repo = HealthMeasurementRepository(db)
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    def _now_utc(self) -> datetime:
        return _ensure_utc(self.now_provider())

    def _resolve_cycle_and_patient(
        self,
        cycle_id: str,
        expected_patient_id: Optional[str] = None,
    ) -> Tuple[MedicalCycle, str]:
        cycle = (
            self.db.query(MedicalCycle)
            .filter(MedicalCycle.cycle_id == cycle_id)
            .first()
        )
        if cycle is None:
            raise ValueError(f"MedicalCycle '{cycle_id}' not found.")
        patient_id = (cycle.patient_id or "").strip()
        if not patient_id:
            raise ValueError(f"MedicalCycle '{cycle_id}' has no bound patient_id.")
        if expected_patient_id is not None and expected_patient_id.strip() != patient_id:
            raise PermissionError(
                f"MedicalCycle '{cycle_id}' does not belong to patient '{expected_patient_id}'."
            )
        return cycle, patient_id

    def get_latest_baseline(
        self,
        cycle_id: str,
        expected_patient_id: Optional[str] = None,
    ) -> Optional[ClinicalBaselineResponse]:
        """
        Loads the latest authoritative clinical baseline strictly for `(patient_id, cycle_id)`.
        Returns None if none exists yet or if ownership/cycle invariants fail.
        """
        cycle = (
            self.db.query(MedicalCycle)
            .filter(MedicalCycle.cycle_id == cycle_id)
            .first()
        )
        if cycle is None:
            return None
        bound_patient_id = (cycle.patient_id or "").strip()
        if expected_patient_id is not None and bound_patient_id != expected_patient_id.strip():
            return None

        versions = self.report_repo.list_versions(
            cycle_id=cycle_id,
            report_type=AUTHORITATIVE_CLINICAL_BASELINE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
        )
        report = versions[-1] if versions else None
        if report is None or not isinstance(report.content, dict):
            return None

        try:
            parsed = ClinicalBaselineResponse.model_validate(report.content)
        except Exception:
            return None

        # Strict cycle & patient isolation check
        if parsed.cycle_id != cycle_id:
            return None
        if bound_patient_id and parsed.patient_id != bound_patient_id:
            return None
        if report.version is not None and parsed.version != report.version:
            parsed = parsed.model_copy(update={"version": int(report.version)})
        return parsed

    def get_latest_baseline_or_not_found(
        self,
        cycle_id: str,
        expected_patient_id: Optional[str] = None,
        fallback_patient_id: Optional[str] = None,
    ) -> ClinicalBaselineResponse:
        existing = self.get_latest_baseline(
            cycle_id=cycle_id,
            expected_patient_id=expected_patient_id,
        )
        if existing is not None:
            return existing
        resolved_patient_id = expected_patient_id or fallback_patient_id
        if not resolved_patient_id:
            cycle = (
                self.db.query(MedicalCycle)
                .filter(MedicalCycle.cycle_id == cycle_id)
                .first()
            )
            resolved_patient_id = cycle.patient_id if cycle is not None else ""
        return ClinicalBaselineResponse(
            patient_id=resolved_patient_id,
            cycle_id=cycle_id,
            version=0,
            status="not_found",
            origin=None,
            median_hr_bpm=None,
            median_hr_bpm_exact=None,
            completeness_status="not_found",
            completeness_note="No authoritative clinical HR baseline has been recorded for this cycle yet.",
        )

    def _next_version(self, cycle_id: str) -> int:
        latest_ver = self.report_repo.get_latest_version_number(
            cycle_id=cycle_id,
            report_type=AUTHORITATIVE_CLINICAL_BASELINE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
        )
        return latest_ver + 1

    def _persist_baseline_report(
        self,
        cycle_id: str,
        baseline: ClinicalBaselineResponse,
    ) -> ClinicalBaselineResponse:
        report = self.report_repo.create_next_version(
            cycle_id=cycle_id,
            model=CLINICAL_BASELINE_MODEL_NAME,
            report_type=AUTHORITATIVE_CLINICAL_BASELINE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content=baseline.model_dump(mode="json"),
            created_at=baseline.computed_at_utc or self._now_utc(),
            commit=True,
        )
        if report.version is not None and report.version != baseline.version:
            baseline = baseline.model_copy(update={"version": int(report.version)})
        return baseline

    def compute_and_store_baseline(
        self,
        request: ClinicalBaselineCreateRequest,
        expected_patient_id: Optional[str] = None,
    ) -> ClinicalBaselineResponse:
        """
        Entry point for `POST /api/v1/vitals/clinical-baseline`.
        Dispatches to watch 24h history calculation or explicit manual baseline storage.
        """
        _, patient_id = self._resolve_cycle_and_patient(
            cycle_id=request.cycle_id,
            expected_patient_id=expected_patient_id,
        )
        if request.mode == "manual_input":
            return self.store_manual_baseline(
                cycle_id=request.cycle_id,
                patient_id=patient_id,
                manual_pulse_bpm=int(request.manual_pulse_bpm),  # validated by schema
                measured_at=request.measured_at,
            )
        return self.compute_and_store_watch_baseline(
            cycle_id=request.cycle_id,
            patient_id=patient_id,
            samples=request.samples,
            window_start_utc=request.window_start_utc,
            window_end_utc=request.window_end_utc,
            samsung_average_hr_bpm=request.samsung_average_hr_bpm,
            samsung_average_source=request.samsung_average_source,
        )

    def compute_and_store_watch_baseline(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        samples: List[ClinicalBaselineHrSample],
        window_start_utc: Optional[datetime] = None,
        window_end_utc: Optional[datetime] = None,
        samsung_average_hr_bpm: Optional[float] = None,
        samsung_average_source: Optional[str] = None,
    ) -> ClinicalBaselineResponse:
        now_utc = self._now_utc()
        req_end = _ensure_utc(window_end_utc) if window_end_utc is not None else now_utc
        req_start = (
            _ensure_utc(window_start_utc)
            if window_start_utc is not None
            else (req_end - timedelta(hours=CLINICAL_BASELINE_DEFAULT_WINDOW_HOURS))
        )
        req_window_hours = round(max(0.0, (req_end - req_start).total_seconds() / 3600.0), 2)
        upper_time_bound = min(
            req_end + CLINICAL_BASELINE_MAX_FUTURE_SKEW,
            now_utc + CLINICAL_BASELINE_MAX_FUTURE_SKEW,
        )

        admissible: List[Tuple[ClinicalBaselineHrSample, datetime]] = []
        excluded_invalid = 0
        excluded_duplicate = 0
        seen_ids: Set[str] = set()
        seen_ts_bpm: Set[Tuple[int, int]] = set()

        data_origins: Set[str] = set()
        recording_methods: Set[str] = set()
        source_devices: Set[str] = set()

        for s in samples:
            # Strict exclusion of simulated, unreliable, manual_entry, out-of-bounds, and out-of-window samples
            if s.is_simulated or not s.is_reliable_quality:
                excluded_invalid += 1
                continue
            rec_method = (s.recording_method or "").strip().lower()
            if rec_method == "manual_entry":
                excluded_invalid += 1
                continue
            if not (PULSE_MIN <= s.bpm <= PULSE_MAX):
                excluded_invalid += 1
                continue

            ts_utc = _ensure_utc(s.measured_at)
            if ts_utc.year < 1970 or ts_utc.year > 2100:
                excluded_invalid += 1
                continue
            if ts_utc < req_start or ts_utc > upper_time_bound:
                excluded_invalid += 1
                continue

            ts_ms = int(round(ts_utc.timestamp() * 1000))
            clean_id = (s.sample_id or "").strip()
            if clean_id and clean_id in seen_ids:
                excluded_duplicate += 1
                continue
            ts_bpm_key = (ts_ms, s.bpm)
            if ts_bpm_key in seen_ts_bpm:
                excluded_duplicate += 1
                continue

            if clean_id:
                seen_ids.add(clean_id)
            seen_ts_bpm.add(ts_bpm_key)
            admissible.append((s, ts_utc))

            if s.data_origin and s.data_origin.strip():
                data_origins.add(s.data_origin.strip())
            if rec_method:
                recording_methods.add(rec_method)
            if s.source_device and s.source_device.strip():
                source_devices.add(s.source_device.strip())

        # Sort admissible chronologically
        admissible.sort(key=lambda pair: pair[1])
        valid_count = len(admissible)

        # Normalize optional Samsung Health average
        clean_samsung_avg: Optional[float] = None
        clean_samsung_src: Optional[str] = None
        if samsung_average_hr_bpm is not None and (PULSE_MIN <= samsung_average_hr_bpm <= PULSE_MAX):
            clean_samsung_avg = round(float(samsung_average_hr_bpm), 1)
            raw_src = (samsung_average_source or "").strip()
            clean_samsung_src = raw_src if raw_src else "health_connect_aggregate_bpm_avg"

        if valid_count == 0:
            # Never fabricate baseline data and never overwrite a previously stored valid baseline
            return ClinicalBaselineResponse(
                patient_id=patient_id,
                cycle_id=cycle_id,
                version=0,
                status="insufficient_data",
                origin="watch_24h_history",
                median_hr_bpm=None,
                median_hr_bpm_exact=None,
                samsung_average_hr_bpm=clean_samsung_avg,
                samsung_average_source=clean_samsung_src,
                measurement_period_start_utc=None,
                measurement_period_end_utc=None,
                requested_window_start_utc=req_start,
                requested_window_end_utc=req_end,
                requested_window_hours=req_window_hours,
                valid_measurement_count=0,
                raw_submitted_count=len(samples),
                excluded_invalid_count=excluded_invalid,
                excluded_duplicate_count=excluded_duplicate,
                temporal_coverage_hours=0.0,
                covered_hour_buckets=0,
                total_hour_buckets=24,
                coverage_ratio=0.0,
                completeness_status="empty",
                completeness_note=(
                    f"No valid watch HR measurements available in the requested {req_window_hours:.1f}h window "
                    f"(submitted={len(samples)}, excluded_invalid={excluded_invalid}, excluded_duplicate={excluded_duplicate})."
                ),
                computed_at_utc=now_utc,
                provenance=ClinicalBaselineProvenance(
                    source="watch_sensor",
                    data_origins=sorted(data_origins),
                    recording_methods=sorted(recording_methods),
                    source_devices=sorted(source_devices),
                    is_simulated=False,
                    raw_samples_persisted_count=0,
                    raw_samples_deduplicated_count=0,
                ),
            )

        # Compute exact mathematical median (including even sample counts)
        valid_bpms = [pair[0].bpm for pair in admissible]
        median_int, median_exact = compute_mathematical_median(valid_bpms)

        period_start = admissible[0][1]
        period_end = admissible[-1][1]
        temporal_coverage_hours = round(
            max(0.0, (period_end - period_start).total_seconds() / 3600.0),
            2,
        )
        hour_buckets: Set[int] = {
            int(ts_utc.timestamp() // 3600) for _, ts_utc in admissible
        }
        covered_hours = min(24, len(hour_buckets))
        coverage_ratio = round(covered_hours / 24.0, 3)

        if covered_hours >= 18 and temporal_coverage_hours >= 18.0 and valid_count >= 24:
            completeness_status = "full"
        elif covered_hours >= 6 and temporal_coverage_hours >= 4.0 and valid_count >= 6:
            completeness_status = "partial"
        else:
            completeness_status = "minimal"

        completeness_note = (
            f"{valid_count} valid readings across {covered_hours}/24 hour buckets "
            f"({temporal_coverage_hours:.2f}h span within {req_window_hours:.1f}h window; "
            f"completeness={completeness_status})."
        )

        next_version = self._next_version(cycle_id)

        # Persist ALL raw valid 24h samples verbatim into health_measurements as historical
        # (never averaged, never triggers Mode 2 because is_historical=True & ingestion_mode='historical')
        persisted_new = 0
        persisted_dedup = 0
        batch_creates: List[HealthMeasurementCreate] = []
        for s, ts_utc in admissible:
            ts_ms = int(round(ts_utc.timestamp() * 1000))
            ext_id = (s.sample_id or "").strip() or f"cbase24h:hr:{ts_ms}:{s.bpm}"
            idem_hash = hashlib.sha256(
                f"{patient_id}|{cycle_id}|clinical_baseline_24h|{ext_id}|{ts_ms}|{s.bpm}".encode("utf-8")
            ).hexdigest()[:24]
            meta: Dict[str, Any] = {
                "ingestion_mode": IngestionMode.HISTORICAL.value,
                "external_record_id": ext_id,
                "idempotency_key": f"idem_cbase_{idem_hash}",
                "clinical_baseline_version": next_version,
                "metric": "pulse",
            }
            if s.data_origin and s.data_origin.strip():
                meta["data_origin"] = s.data_origin.strip()
            if s.recording_method and s.recording_method.strip():
                meta["recording_method"] = s.recording_method.strip()
            if s.source_device and s.source_device.strip():
                meta["source_device"] = s.source_device.strip()

            batch_creates.append(
                HealthMeasurementCreate(
                    cycle_id=cycle_id,
                    pulse=s.bpm,
                    source="watch_sensor",
                    is_simulated=False,
                    is_historical=True,
                    ingestion_mode=IngestionMode.HISTORICAL,
                    measured_at=ts_utc,
                    phase="historical",
                    note=CLINICAL_BASELINE_HISTORY_NOTE,
                    raw_metadata=meta,
                )
            )

        for start_idx in range(0, len(batch_creates), CLINICAL_BASELINE_BATCH_CHUNK_SIZE):
            chunk = batch_creates[start_idx : start_idx + CLINICAL_BASELINE_BATCH_CHUNK_SIZE]
            _, is_new_flags = self.measurement_repo.ingest_batch(
                cycle_id=cycle_id,
                measurements=chunk,
                as_historical=True,
            )
            for is_new in is_new_flags:
                if is_new:
                    persisted_new += 1
                else:
                    persisted_dedup += 1

        baseline = ClinicalBaselineResponse(
            patient_id=patient_id,
            cycle_id=cycle_id,
            version=next_version,
            status="ready",
            origin="watch_24h_history",
            median_hr_bpm=median_int,
            median_hr_bpm_exact=median_exact,
            samsung_average_hr_bpm=clean_samsung_avg,
            samsung_average_source=clean_samsung_src,
            measurement_period_start_utc=period_start,
            measurement_period_end_utc=period_end,
            requested_window_start_utc=req_start,
            requested_window_end_utc=req_end,
            requested_window_hours=req_window_hours,
            valid_measurement_count=valid_count,
            raw_submitted_count=len(samples),
            excluded_invalid_count=excluded_invalid,
            excluded_duplicate_count=excluded_duplicate,
            temporal_coverage_hours=temporal_coverage_hours,
            covered_hour_buckets=covered_hours,
            total_hour_buckets=24,
            coverage_ratio=coverage_ratio,
            completeness_status=completeness_status,
            completeness_note=completeness_note,
            computed_at_utc=now_utc,
            provenance=ClinicalBaselineProvenance(
                source="watch_sensor",
                data_origins=sorted(data_origins),
                recording_methods=sorted(recording_methods),
                source_devices=sorted(source_devices),
                is_simulated=False,
                raw_samples_persisted_count=persisted_new,
                raw_samples_deduplicated_count=persisted_dedup,
            ),
        )
        return self._persist_baseline_report(cycle_id=cycle_id, baseline=baseline)

    def store_manual_baseline(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        manual_pulse_bpm: int,
        measured_at: Optional[datetime] = None,
    ) -> ClinicalBaselineResponse:
        """
        Stores an explicit manually entered resting pulse as the cycle's authoritative
        clinical baseline with distinct `origin="manual_input"` provenance.
        Never misrepresents manual entry as a 24-hour smartwatch median or Samsung average.
        """
        if not (PULSE_MIN <= manual_pulse_bpm <= PULSE_MAX):
            raise ValueError(
                f"manual_pulse_bpm={manual_pulse_bpm} is outside technical bounds [{PULSE_MIN}, {PULSE_MAX}]."
            )

        now_utc = self._now_utc()
        ts_utc = _ensure_utc(measured_at) if measured_at is not None else now_utc
        if ts_utc > now_utc + CLINICAL_BASELINE_MAX_FUTURE_SKEW:
            ts_utc = now_utc

        next_version = self._next_version(cycle_id)
        baseline = ClinicalBaselineResponse(
            patient_id=patient_id,
            cycle_id=cycle_id,
            version=next_version,
            status="ready",
            origin="manual_input",
            median_hr_bpm=int(manual_pulse_bpm),
            median_hr_bpm_exact=float(manual_pulse_bpm),
            samsung_average_hr_bpm=None,
            samsung_average_source=None,
            measurement_period_start_utc=ts_utc,
            measurement_period_end_utc=ts_utc,
            requested_window_start_utc=None,
            requested_window_end_utc=None,
            requested_window_hours=0.0,
            valid_measurement_count=1,
            raw_submitted_count=1,
            excluded_invalid_count=0,
            excluded_duplicate_count=0,
            temporal_coverage_hours=0.0,
            covered_hour_buckets=1,
            total_hour_buckets=24,
            coverage_ratio=round(1.0 / 24.0, 3),
            completeness_status="manual_single_reading",
            completeness_note="Single manually entered resting pulse (not a 24-hour smartwatch median).",
            computed_at_utc=now_utc,
            provenance=ClinicalBaselineProvenance(
                source="manual_input",
                data_origins=["manual_user_entry"],
                recording_methods=["manual_entry"],
                source_devices=[],
                is_simulated=False,
                raw_samples_persisted_count=0,
                raw_samples_deduplicated_count=0,
            ),
        )
        return self._persist_baseline_report(cycle_id=cycle_id, baseline=baseline)
