"""
HR-05 Phase 4A — Bounded-Memory Deterministic Telemetry Aggregation Service.

"Backend computes. AI interprets."

Provides chunk-by-chunk deterministic aggregation over the unified
`HealthMeasurementRepository` (`health_measurements` legacy rows +
`telemetry_hr_chunks` CODEC_VERSION_V1 lossless chunks) without materializing
multi-day ORM arrays in RAM and without silently truncating high-frequency
wearable streams.

Memory Complexity Justification (Exact Median):
- Physiological integer biometric values (HR BPM in [0..511], SpO2 % in [0..100],
  BP mmHg in [0..511]) live in a tiny bounded integer domain.
- `ExactIntMetricHistogram` uses a fixed 512-slot uint64 frequency table (4 KiB)
  plus a sparse overflow dict for any out-of-range integer.
- Computing the median from this exact frequency table is 100% mathematically
  identical to `statistics.median(all_samples)` for both odd and even N — ZERO
  approximation (no t-digest, no reservoir sampling, no sketching) — while using
  O(1) constant RAM (~4 KiB per metric/phase bucket) across 24h (57,600+ samples),
  7 days (403,200+ samples), or 30 days (1,728,000+ samples).
- `MinuteCoverageTracker` uses a compact minute-resolution bitset (`bytearray`):
  180 bytes for 24h, 1.26 KiB for 7 days, 5.4 KiB for 30 days — handling arbitrary
  out-of-order and late-arriving records in O(1) time per sample.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.models.health_measurement import HealthMeasurement
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.services.telemetry_hr_codec import (
    _ABSENT_SENTINEL,
    _dt_to_us,
    _us_to_dt,
    make_chunk_synthetic_id,
)

_HIST_BUCKETS = 512
_EPOCH_NAIVE_UTC = datetime(1970, 1, 1)
_US_PER_MINUTE = 60_000_000
_PHASE_META_KEYS = ("phase", "context", "activity_context", "event", "workout_type", "sport")


def _normalize_naive_utc(dt: datetime | str) -> datetime:
    if isinstance(dt, str):
        raw = dt.strip()
        if raw.endswith("Z") or raw.endswith("z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _to_iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso_naive_utc(val: Any) -> Optional[datetime]:
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        return _normalize_naive_utc(val)
    except Exception:
        return None


class ExactIntMetricHistogram:
    """
    O(1)-RAM exact integer frequency histogram providing bit-exact count, min,
    max, arithmetic mean, and median (mathematically identical to `statistics.median`)
    over arbitrarily large telemetry streams.
    """

    __slots__ = (
        "_counts",
        "_overflow",
        "_total",
        "_sum",
        "_min_val",
        "_max_val",
        "_first_ts_us",
        "_last_ts_us",
    )

    def __init__(self) -> None:
        self._counts = array("Q", [0]) * _HIST_BUCKETS
        self._overflow: Dict[int, int] = {}
        self._total: int = 0
        self._sum: int = 0
        self._min_val: Optional[int] = None
        self._max_val: Optional[int] = None
        self._first_ts_us: Optional[int] = None
        self._last_ts_us: Optional[int] = None

    def add_us(self, value: int, measured_at_us: Optional[int] = None) -> None:
        iv = int(value)
        if 0 <= iv < _HIST_BUCKETS:
            self._counts[iv] += 1
        else:
            self._overflow[iv] = self._overflow.get(iv, 0) + 1
        self._total += 1
        self._sum += iv
        if self._min_val is None or iv < self._min_val:
            self._min_val = iv
        if self._max_val is None or iv > self._max_val:
            self._max_val = iv
        if measured_at_us is not None:
            if self._first_ts_us is None or measured_at_us < self._first_ts_us:
                self._first_ts_us = measured_at_us
            if self._last_ts_us is None or measured_at_us > self._last_ts_us:
                self._last_ts_us = measured_at_us

    def add(self, value: int, measured_at: Optional[datetime] = None) -> None:
        ts_us = _dt_to_us(measured_at) if measured_at is not None else None
        self.add_us(value, ts_us)

    @property
    def count(self) -> int:
        return self._total

    @property
    def min_val(self) -> Optional[int]:
        return self._min_val

    @property
    def max_val(self) -> Optional[int]:
        return self._max_val

    @property
    def exact_mean(self) -> Optional[float]:
        if self._total == 0:
            return None
        return self._sum / self._total

    @property
    def first_ts(self) -> Optional[datetime]:
        return _us_to_dt(self._first_ts_us) if self._first_ts_us is not None else None

    @property
    def last_ts(self) -> Optional[datetime]:
        return _us_to_dt(self._last_ts_us) if self._last_ts_us is not None else None

    def _kth_value(self, target_rank_0based: int) -> int:
        """Returns the 0-based order statistic from the exact frequency distribution."""
        seen = 0
        if self._overflow:
            for k in sorted(k for k in self._overflow if k < 0):
                seen += self._overflow[k]
                if seen > target_rank_0based:
                    return k
        lo = max(0, self._min_val or 0)
        hi = min(_HIST_BUCKETS - 1, self._max_val if self._max_val is not None else _HIST_BUCKETS - 1)
        counts = self._counts
        for val in range(lo, hi + 1):
            c = counts[val]
            if c:
                seen += c
                if seen > target_rank_0based:
                    return val
        if self._overflow:
            for k in sorted(k for k in self._overflow if k >= _HIST_BUCKETS):
                seen += self._overflow[k]
                if seen > target_rank_0based:
                    return k
        return int(self._max_val or 0)

    @property
    def exact_median(self) -> Optional[float]:
        """Exact median matching Python `statistics.median` for both odd and even N."""
        n = self._total
        if n == 0:
            return None
        mid = n // 2
        if n % 2 == 1:
            return float(self._kth_value(mid))
        v_lo = self._kth_value(mid - 1)
        v_hi = self._kth_value(mid)
        return (v_lo + v_hi) / 2.0

    def to_hr_summary_dict(self) -> Optional[Dict[str, Any]]:
        if self._total == 0:
            return None
        med = self.exact_median
        avg = self.exact_mean
        return {
            "min_bpm": self._min_val,
            "avg_bpm": round(avg, 1) if avg is not None else None,
            "median_bpm": round(med, 1) if med is not None else None,
            "median_bpm_exact": med,
            "max_bpm": self._max_val,
            "sample_count": self._total,
            "first_timestamp_utc": _to_iso_utc(self.first_ts),
            "last_timestamp_utc": _to_iso_utc(self.last_ts),
        }

    def to_spo2_summary_dict(self) -> Optional[Dict[str, Any]]:
        if self._total == 0:
            return None
        med = self.exact_median
        avg = self.exact_mean
        return {
            "min_spo2": self._min_val,
            "avg_spo2": round(avg, 1) if avg is not None else None,
            "median_spo2": round(med, 1) if med is not None else None,
            "max_spo2": self._max_val,
            "sample_count": self._total,
            "first_timestamp_utc": _to_iso_utc(self.first_ts),
            "last_timestamp_utc": _to_iso_utc(self.last_ts),
        }


class MinuteCoverageTracker:
    """
    Compact bitset tracker of minute-level observation coverage across an optional
    `[window_start, window_end)` range, completely invariant to out-of-order or
    late-arriving records.
    """

    __slots__ = (
        "_start_dt",
        "_end_dt",
        "_start_us",
        "_total_minutes",
        "_bitset",
        "_fallback_minutes",
        "_first_ts_us",
        "_last_ts_us",
    )

    def __init__(
        self,
        window_start: Optional[datetime],
        window_end: Optional[datetime],
    ) -> None:
        self._start_dt = _normalize_naive_utc(window_start) if window_start is not None else None
        self._end_dt = _normalize_naive_utc(window_end) if window_end is not None else None
        self._start_us: Optional[int] = _dt_to_us(self._start_dt) if self._start_dt is not None else None
        self._first_ts_us: Optional[int] = None
        self._last_ts_us: Optional[int] = None
        self._fallback_minutes: Optional[Set[int]] = None

        if self._start_dt is not None and self._end_dt is not None and self._end_dt > self._start_dt:
            span_min = max(1, int(math.ceil((self._end_dt - self._start_dt).total_seconds() / 60.0)))
            # Bound bitset to <= 1 year (525,600 min = ~65 KiB)
            if span_min <= 527040:
                self._total_minutes = span_min
                self._bitset: Optional[bytearray] = bytearray((span_min + 7) // 8)
            else:
                self._total_minutes = span_min
                self._bitset = None
                self._fallback_minutes = set()
        else:
            self._total_minutes = 0
            self._bitset = None
            self._fallback_minutes = set()

    def mark_us(self, measured_at_us: int) -> None:
        if self._first_ts_us is None or measured_at_us < self._first_ts_us:
            self._first_ts_us = measured_at_us
        if self._last_ts_us is None or measured_at_us > self._last_ts_us:
            self._last_ts_us = measured_at_us

        bs = self._bitset
        if bs is not None and self._start_us is not None:
            offset_min = (measured_at_us - self._start_us) // _US_PER_MINUTE
            if 0 <= offset_min < self._total_minutes:
                bs[offset_min >> 3] |= 1 << (offset_min & 7)
        elif self._fallback_minutes is not None:
            self._fallback_minutes.add(measured_at_us // _US_PER_MINUTE)

    def mark(self, measured_at: datetime) -> None:
        self.mark_us(_dt_to_us(measured_at))

    def build_summary(self) -> Dict[str, Any]:
        first_dt = _us_to_dt(self._first_ts_us) if self._first_ts_us is not None else None
        last_dt = _us_to_dt(self._last_ts_us) if self._last_ts_us is not None else None
        if self._bitset is not None and self._total_minutes > 0:
            covered_minutes = 0
            covered_hours_set: Set[int] = set()
            largest_gap = 0
            cur_gap = 0
            bs = self._bitset
            for m in range(self._total_minutes):
                if bs[m >> 3] & (1 << (m & 7)):
                    covered_minutes += 1
                    covered_hours_set.add(m // 60)
                    if cur_gap > largest_gap:
                        largest_gap = cur_gap
                    cur_gap = 0
                else:
                    cur_gap += 1
            if cur_gap > largest_gap:
                largest_gap = cur_gap
            total_hours = max(1, int(math.ceil(self._total_minutes / 60.0)))
            covered_hours = len(covered_hours_set)
            ratio = round(covered_minutes / float(self._total_minutes), 4)
            is_partial = covered_minutes == 0 or covered_hours < total_hours
            missing_flags: List[str] = []
            if covered_minutes == 0:
                missing_flags.append("no_telemetry_in_window")
            elif covered_hours < total_hours:
                missing_flags.append(
                    f"partial_observation_coverage_{covered_hours}_of_{total_hours}_hours"
                )
            if largest_gap >= 120 and covered_minutes > 0:
                missing_flags.append(f"telemetry_gap_minutes_{largest_gap}")
            return {
                "window_start_utc": _to_iso_utc(self._start_dt),
                "window_end_utc": _to_iso_utc(self._end_dt),
                "first_timestamp_utc": _to_iso_utc(first_dt),
                "last_timestamp_utc": _to_iso_utc(last_dt),
                "total_window_minutes": self._total_minutes,
                "covered_minutes": covered_minutes,
                "total_window_hours": total_hours,
                "covered_hours": covered_hours,
                "coverage_ratio": ratio,
                "largest_gap_minutes": largest_gap,
                "is_partial_coverage": is_partial,
                "missing_data_flags": missing_flags,
            }

        # Open-ended window fallback
        mins = sorted(self._fallback_minutes or set())
        covered_minutes = len(mins)
        covered_hours = len({m // 60 for m in mins})
        largest_gap = 0
        for i in range(1, len(mins)):
            gap = mins[i] - mins[i - 1] - 1
            if gap > largest_gap:
                largest_gap = gap
        return {
            "window_start_utc": _to_iso_utc(self._start_dt),
            "window_end_utc": _to_iso_utc(self._end_dt),
            "first_timestamp_utc": _to_iso_utc(first_dt),
            "last_timestamp_utc": _to_iso_utc(last_dt),
            "total_window_minutes": None,
            "covered_minutes": covered_minutes,
            "total_window_hours": None,
            "covered_hours": covered_hours,
            "coverage_ratio": None,
            "largest_gap_minutes": largest_gap,
            "is_partial_coverage": covered_minutes == 0,
            "missing_data_flags": ["no_telemetry_in_window"] if covered_minutes == 0 else [],
        }


def classify_telemetry_phase(
    phase: Optional[str],
    raw_metadata: Optional[Dict[str, Any]],
    measured_at: datetime,
    sleep_intervals: List[Tuple[datetime, datetime]],
) -> str:
    """
    Classifies a measurement into existing clinical phase contexts without
    creating new thresholds or altering clinical rules:
    `workout`, `recovery`, `sleep`, or `ordinary`.
    """
    p = str(phase or "").lower().strip()
    meta = raw_metadata if isinstance(raw_metadata, dict) else {}
    mp = str(meta.get("phase") or "").lower().strip()
    ctx = str(meta.get("context") or meta.get("activity_context") or "").lower().strip()
    ev = str(meta.get("event") or "").lower().strip()

    if (
        p == "workout"
        or mp == "workout"
        or ctx in ("workout", "exercise", "training")
        or bool(meta.get("workout_type") or meta.get("sport"))
    ):
        return "workout"

    if (
        p in ("recovery", "recovery_0_10", "recovery_10_50", "post_workout_recovery")
        or "recovery" in mp
        or "recovery" in ctx
    ):
        return "recovery"

    if (
        p in ("sleep", "sleeping", "asleep")
        or mp in ("sleep", "sleeping")
        or ctx in ("sleep", "sleeping", "asleep")
        or ev in ("sleep", "sleep_sample")
    ):
        return "sleep"

    for s_start, s_end in sleep_intervals:
        if s_start <= measured_at < s_end:
            return "sleep"

    return "ordinary"


@dataclass
class DeterministicTelemetryAggregate:
    """
    Compact, bounded-memory deterministic aggregate of unified telemetry
    (`health_measurements` + `telemetry_hr_chunks`) for a patient cycle/window.
    """

    cycle_id: str
    patient_id: Optional[str]
    window_start_utc: Optional[str]
    window_end_utc: Optional[str]
    total_sample_count: int = 0
    legacy_sample_count: int = 0
    chunk_sample_count: int = 0
    chunks_scanned: int = 0
    deduplicated_duplicates_count: int = 0
    sources: List[str] = field(default_factory=list)
    chunk_uuids_sample: List[str] = field(default_factory=list)
    legacy_id_min: Optional[int] = None
    legacy_id_max: Optional[int] = None
    heart_rate_summary: Optional[Dict[str, Any]] = None
    heart_rate_by_phase: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    blood_pressure_summary: Optional[Dict[str, Any]] = None
    spo2_summary: Optional[Dict[str, Any]] = None
    recent_bp_formatted: List[str] = field(default_factory=list)
    latest_spo2: Optional[int] = None
    sleep_records: List[Dict[str, Any]] = field(default_factory=list)
    step_records: List[Dict[str, Any]] = field(default_factory=list)
    detected_workout_types: List[str] = field(default_factory=list)
    coverage: Dict[str, Any] = field(default_factory=dict)
    inline_records: List[Dict[str, Any]] = field(default_factory=list)
    inline_records_truncated: bool = False
    critical_event_references: List[str] = field(default_factory=list)

    def to_source_references_dict(self) -> Dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "patient_id": self.patient_id,
            "total_sample_count": self.total_sample_count,
            "legacy_sample_count": self.legacy_sample_count,
            "chunk_sample_count": self.chunk_sample_count,
            "chunks_scanned": self.chunks_scanned,
            "chunk_uuids_sample": list(self.chunk_uuids_sample),
            "legacy_id_range": (
                [self.legacy_id_min, self.legacy_id_max]
                if self.legacy_id_min is not None and self.legacy_id_max is not None
                else None
            ),
            "sources": list(self.sources),
            "critical_event_references": list(self.critical_event_references),
        }


def aggregate_telemetry_window(
    db: Session,
    cycle_id: str,
    *,
    expected_patient_id: Optional[str] = None,
    window_start: Optional[datetime] = None,
    window_end: Optional[datetime] = None,
    is_historical: Optional[bool] = False,
    is_simulated: Optional[bool] = False,
    include_deleted: bool = False,
    deduplicate: bool = True,
    collect_inline_records: bool = True,
    max_inline_records: int = 60,
    critical_event_references: Optional[List[str]] = None,
    repo: Optional[HealthMeasurementRepository] = None,
) -> DeterministicTelemetryAggregate:
    """
    Streams legacy `health_measurements` rows and compact `telemetry_hr_chunks`
    chunk-by-chunk over `[window_start, window_end)` and computes exact deterministic
    aggregates in bounded RAM (O(1) histogram RAM for exact median/mean/min/max).
    """
    m_repo = repo or HealthMeasurementRepository(db)
    resolved_patient_id = expected_patient_id or m_repo._resolve_cycle_patient_id(cycle_id)

    norm_start = _normalize_naive_utc(window_start) if window_start is not None else None
    norm_end = _normalize_naive_utc(window_end) if window_end is not None else None

    hr_all = ExactIntMetricHistogram()
    hr_by_phase: Dict[str, ExactIntMetricHistogram] = {
        "ordinary": ExactIntMetricHistogram(),
        "sleep": ExactIntMetricHistogram(),
        "workout": ExactIntMetricHistogram(),
        "recovery": ExactIntMetricHistogram(),
    }
    sys_hist = ExactIntMetricHistogram()
    dia_hist = ExactIntMetricHistogram()
    spo2_hist = ExactIntMetricHistogram()
    coverage = MinuteCoverageTracker(norm_start, norm_end)

    sources_set: Set[str] = set()
    sleep_records_timed: List[Tuple[datetime, int, Dict[str, Any]]] = []
    sleep_intervals: List[Tuple[datetime, datetime]] = []
    step_records_timed: List[Tuple[datetime, int, Dict[str, Any]]] = []
    detected_workout_types: List[str] = []
    needs_legacy_sleep_reclass = False

    # Recent BP and latest SpO2 tracked with exact UTC timestamp ordering
    bp_chronological: List[Tuple[datetime, int, str]] = []
    latest_spo2_key: Optional[Tuple[datetime, int]] = None
    latest_spo2_val: Optional[int] = None

    # Bounded inline records: ALWAYS preserve all non-bulk clinical measurements (BP, SpO2,
    # sleep, steps, manual, notes) and keep raw HR-only watch points inline ONLY while
    # total records stay <= max_inline_records.
    clinical_inline_points: List[Tuple[datetime, int, Dict[str, Any]]] = []
    hr_only_inline_points: List[Tuple[datetime, int, Dict[str, Any]]] = []
    hr_only_overflowed = False

    total_count = 0
    legacy_count = 0
    chunk_count = 0
    chunks_scanned = 0
    duplicates_skipped = 0
    chunk_uuids_sample: List[str] = []
    legacy_id_min: Optional[int] = None
    legacy_id_max: Optional[int] = None

    # Exact dedup structures (compact: legacy HR keys only populated when legacy HR rows exist)
    seen_legacy_idem: Set[str] = set()
    seen_legacy_fp: Set[Tuple[Any, ...]] = set()
    seen_legacy_hr_exact: Set[Tuple[int, str, int]] = set()

    def _record_point_dict(m: HealthMeasurement) -> Dict[str, Any]:
        return {
            "timestamp_utc": m.measured_at.isoformat() if isinstance(m.measured_at, datetime) else str(m.measured_at),
            "source": m.source or "unknown",
            "pulse": m.pulse,
            "systolic": m.systolic,
            "diastolic": m.diastolic,
            "spo2": m.spo2,
            "raw_metadata": m.raw_metadata if isinstance(m.raw_metadata, dict) else None,
        }

    # 1. Stream legacy `health_measurements` in bounded keyset batches (O(batch_size) RAM)
    #    Pass 1a processes legacy rows first so sleep_intervals are known before streaming HR chunks!
    for batch in m_repo.iter_legacy_batches(
        cycle_id=cycle_id,
        is_historical=is_historical,
        is_simulated=is_simulated,
        measured_at_gte=norm_start,
        measured_at_lt=norm_end,
        include_deleted=include_deleted,
        batch_size=500,
    ):
        for m in batch:
            if m.cycle_id != cycle_id:
                continue
            m_dt = _normalize_naive_utc(m.measured_at)
            meta = m.raw_metadata if isinstance(m.raw_metadata, dict) else {}

            if deduplicate:
                idem = meta.get("idempotency_key")
                if isinstance(idem, str) and idem.strip():
                    ik = idem.strip()
                    if ik in seen_legacy_idem:
                        duplicates_skipped += 1
                        continue
                    seen_legacy_idem.add(ik)
                sec_epoch = int((m_dt - _EPOCH_NAIVE_UTC).total_seconds())
                fp = (
                    sec_epoch,
                    (m.source or "unknown").lower(),
                    m.pulse,
                    m.systolic,
                    m.diastolic,
                    m.spo2,
                    (m.phase or "standby").lower(),
                    meta.get("step_record_id"),
                    meta.get("sleep_session_id"),
                    meta.get("canonical_metric"),
                )
                if fp in seen_legacy_fp:
                    duplicates_skipped += 1
                    continue
                seen_legacy_fp.add(fp)
                if m.pulse is not None and m.systolic is None and m.diastolic is None and m.spo2 is None:
                    seen_legacy_hr_exact.add((sec_epoch, (m.source or "unknown").lower(), int(m.pulse)))

            total_count += 1
            legacy_count += 1
            if m.id is not None:
                mid = int(m.id)
                if legacy_id_min is None or mid < legacy_id_min:
                    legacy_id_min = mid
                if legacy_id_max is None or mid > legacy_id_max:
                    legacy_id_max = mid

            sources_set.add(m.source or "unknown")
            coverage.mark(m_dt)

            # Extract sleep/steps metadata & sleep intervals
            has_sleep_meta = "sleep_hours" in meta or "sleep" in meta
            has_step_meta = "steps" in meta or "step_count" in meta
            if has_sleep_meta:
                sleep_records_timed.append((m_dt, int(m.id or 0), dict(meta)))
                s_st = _parse_iso_naive_utc(meta.get("sleep_start"))
                s_en = _parse_iso_naive_utc(meta.get("sleep_end"))
                if s_st is not None and s_en is not None and s_en > s_st:
                    sleep_intervals.append((s_st, s_en))
                    if hr_by_phase["ordinary"].count > 0:
                        needs_legacy_sleep_reclass = True
            if has_step_meta:
                step_records_timed.append((m_dt, int(m.id or 0), dict(meta)))

            w_t = meta.get("workout_type") or meta.get("sport")
            if w_t and str(w_t) not in detected_workout_types:
                detected_workout_types.append(str(w_t))

            if m.pulse is not None:
                pv = int(m.pulse)
                hr_all.add(pv, m_dt)
                p_ctx = classify_telemetry_phase(m.phase, meta, m_dt, sleep_intervals)
                hr_by_phase[p_ctx].add(pv, m_dt)
            if m.systolic is not None:
                sys_hist.add(int(m.systolic), m_dt)
            if m.diastolic is not None:
                dia_hist.add(int(m.diastolic), m_dt)
            if m.systolic is not None and m.diastolic is not None:
                bp_chronological.append((m_dt, int(m.id or 0), f"{int(m.systolic)}/{int(m.diastolic)}"))
                if len(bp_chronological) > 20:
                    bp_chronological.sort(key=lambda x: (x[0], x[1]))
                    bp_chronological = bp_chronological[-10:]
            if m.spo2 is not None:
                sv = int(m.spo2)
                spo2_hist.add(sv, m_dt)
                s_key = (m_dt, int(m.id or 0))
                if latest_spo2_key is None or s_key > latest_spo2_key:
                    latest_spo2_key = s_key
                    latest_spo2_val = sv

            if collect_inline_records:
                is_pure_watch_hr = (
                    (m.source or "") == "watch_sensor"
                    and m.pulse is not None
                    and m.systolic is None
                    and m.diastolic is None
                    and m.spo2 is None
                    and not has_sleep_meta
                    and not has_step_meta
                    and not m.note
                )
                if is_pure_watch_hr:
                    if not hr_only_overflowed and len(hr_only_inline_points) < max_inline_records:
                        hr_only_inline_points.append((m_dt, int(m.id or 0), _record_point_dict(m)))
                    else:
                        hr_only_overflowed = True
                else:
                    clinical_inline_points.append((m_dt, int(m.id or 0), _record_point_dict(m)))

    # If a sleep session was synced AFTER overnight legacy/SHDS/HC HR rows (higher id),
    # re-classify legacy HR phase histograms in bounded O(1) RAM using the complete
    # `sleep_intervals` so legacy/SHDS/HC and chunked HR yield 100% identical phase buckets.
    if needs_legacy_sleep_reclass and sleep_intervals:
        hr_by_phase = {
            "ordinary": ExactIntMetricHistogram(),
            "sleep": ExactIntMetricHistogram(),
            "workout": ExactIntMetricHistogram(),
            "recovery": ExactIntMetricHistogram(),
        }
        repass_idem: Set[str] = set()
        repass_fp: Set[Tuple[Any, ...]] = set()
        for batch in m_repo.iter_legacy_batches(
            cycle_id=cycle_id,
            is_historical=is_historical,
            is_simulated=is_simulated,
            measured_at_gte=norm_start,
            measured_at_lt=norm_end,
            include_deleted=include_deleted,
            batch_size=500,
        ):
            for m in batch:
                if m.cycle_id != cycle_id:
                    continue
                m_dt = _normalize_naive_utc(m.measured_at)
                meta = m.raw_metadata if isinstance(m.raw_metadata, dict) else {}
                if deduplicate:
                    idem = meta.get("idempotency_key")
                    if isinstance(idem, str) and idem.strip():
                        ik = idem.strip()
                        if ik in repass_idem:
                            continue
                        repass_idem.add(ik)
                    sec_epoch = int((m_dt - _EPOCH_NAIVE_UTC).total_seconds())
                    fp = (
                        sec_epoch,
                        (m.source or "unknown").lower(),
                        m.pulse,
                        m.systolic,
                        m.diastolic,
                        m.spo2,
                        (m.phase or "standby").lower(),
                        meta.get("step_record_id"),
                        meta.get("sleep_session_id"),
                        meta.get("canonical_metric"),
                    )
                    if fp in repass_fp:
                        continue
                    repass_fp.add(fp)
                if m.pulse is not None:
                    p_ctx = classify_telemetry_phase(m.phase, meta, m_dt, sleep_intervals)
                    hr_by_phase[p_ctx].add(int(m.pulse), m_dt)

    # 2. Stream compact `telemetry_hr_chunks` ONE chunk at a time via zero-ORM columnar
    #    decoder (O(1) histogram RAM & minimal CPU overhead across 24h/7d/30d horizons!)
    should_read_chunks = (
        is_historical is not True
        and is_simulated is not True
        and m_repo._has_chunk_tables()
    )
    if should_read_chunks:
        norm_start_us = _dt_to_us(norm_start) if norm_start is not None else None
        norm_end_us = _dt_to_us(norm_end) if norm_end is not None else None
        sleep_intervals_us = [(_dt_to_us(s), _dt_to_us(e)) for s, e in sleep_intervals]

        max_seen_chunk_end: Optional[datetime] = None
        # Bounded overlap dedup cache: stores (ms_epoch, pulse) ONLY for chunks whose
        # end_measured_at may overlap a subsequent chunk in start_measured_at ASC order.
        overlap_seen_keys: Set[Tuple[int, int]] = set()
        recent_chunk_tail_keys: List[Tuple[int, int]] = []

        for chunk_meta, col in m_repo.iter_hr_chunks_columnar(
            cycle_id=cycle_id,
            expected_patient_id=resolved_patient_id,
            measured_at_gte=norm_start,
            measured_at_lt=norm_end,
            chunk_batch_size=16,
        ):
            ch_start = chunk_meta["start_measured_at"]
            ch_end = chunk_meta["end_measured_at"]
            ch_start_ms = _dt_to_us(ch_start) // 1000
            is_overlapping_chunk = (
                max_seen_chunk_end is not None and ch_start <= max_seen_chunk_end
            )
            if not is_overlapping_chunk:
                overlap_seen_keys.clear()
                recent_chunk_tail_keys.clear()
            else:
                if recent_chunk_tail_keys:
                    overlap_seen_keys.update(recent_chunk_tail_keys)
                    recent_chunk_tail_keys.clear()
                if overlap_seen_keys:
                    overlap_seen_keys = {k for k in overlap_seen_keys if k[0] >= ch_start_ms}
            if max_seen_chunk_end is None or ch_end > max_seen_chunk_end:
                max_seen_chunk_end = ch_end

            # Pre-inspect chunk-level shared metadata/phase to avoid per-sample dict work
            s_meta = col.shared_meta
            v_meta = col.var_meta
            has_var_phase_meta = any(k in v_meta for k in _PHASE_META_KEYS)
            has_shared_wt = bool(s_meta.get("workout_type") or s_meta.get("sport"))
            if has_shared_wt:
                wt_val = str(s_meta.get("workout_type") or s_meta.get("sport"))
                if wt_val not in detected_workout_types:
                    detected_workout_types.append(wt_val)
            wt_var_col = v_meta.get("workout_type") or v_meta.get("sport")

            can_use_constant_phase = (
                col.shared_phase is not None
                and not has_var_phase_meta
                and not sleep_intervals_us
                and not col.meta_none_indices
            )
            constant_phase_hist: Optional[ExactIntMetricHistogram] = None
            if can_use_constant_phase:
                const_phase_name = classify_telemetry_phase(
                    col.shared_phase, s_meta, _EPOCH_NAIVE_UTC, []
                )
                constant_phase_hist = hr_by_phase[const_phase_name]

            meas_us_arr = col.meas_us
            bpm_arr = col.bpms
            del_set = col.deleted_indices
            shared_src = col.shared_source
            shared_src_l = (shared_src or "watch_sensor").lower() if shared_src is not None else None
            var_srcs = col.var_sources
            shared_ph = col.shared_phase
            var_phs = col.var_phases
            check_legacy_dedup = bool(deduplicate and seen_legacy_hr_exact)

            chunk_had_in_window = False
            cur_chunk_keys: List[Tuple[int, int]] = []
            for i in range(col.n):
                if not include_deleted and del_set and i in del_set:
                    continue
                ts_us = meas_us_arr[i]
                if norm_start_us is not None and ts_us < norm_start_us:
                    continue
                if norm_end_us is not None and ts_us >= norm_end_us:
                    continue

                chunk_had_in_window = True
                pv = bpm_arr[i]
                src_raw = shared_src if shared_src is not None else (var_srcs[i] if var_srcs else "watch_sensor")

                if deduplicate:
                    if check_legacy_dedup:
                        sec_epoch = ts_us // 1_000_000
                        src_l = shared_src_l if shared_src_l is not None else (src_raw or "watch_sensor").lower()
                        if (sec_epoch, src_l, pv) in seen_legacy_hr_exact:
                            duplicates_skipped += 1
                            continue
                    ov_k = (ts_us // 1000, pv)
                    if is_overlapping_chunk and ov_k in overlap_seen_keys:
                        duplicates_skipped += 1
                        continue
                    cur_chunk_keys.append(ov_k)

                total_count += 1
                chunk_count += 1
                if shared_src is None:
                    sources_set.add(src_raw or "watch_sensor")
                coverage.mark_us(ts_us)
                hr_all.add_us(pv, ts_us)

                if wt_var_col is not None:
                    wt_item = wt_var_col[i]
                    if wt_item is not None and wt_item != _ABSENT_SENTINEL:
                        wt_str = str(wt_item)
                        if wt_str and wt_str not in detected_workout_types:
                            detected_workout_types.append(wt_str)

                if constant_phase_hist is not None:
                    constant_phase_hist.add_us(pv, ts_us)
                else:
                    ph_str = shared_ph if shared_ph is not None else (var_phs[i] if var_phs else None)
                    if has_var_phase_meta and i not in col.meta_none_indices:
                        eff_meta = dict(s_meta)
                        for mk in _PHASE_META_KEYS:
                            if mk in v_meta:
                                mv = v_meta[mk][i]
                                if mv != _ABSENT_SENTINEL:
                                    eff_meta[mk] = mv
                    else:
                        eff_meta = None if i in col.meta_none_indices else s_meta
                    p_ctx = classify_telemetry_phase(ph_str, eff_meta, _EPOCH_NAIVE_UTC, [])
                    if p_ctx == "ordinary" and sleep_intervals_us:
                        for s_u, e_u in sleep_intervals_us:
                            if s_u <= ts_us < e_u:
                                p_ctx = "sleep"
                                break
                    hr_by_phase[p_ctx].add_us(pv, ts_us)

                if collect_inline_records and not hr_only_overflowed:
                    if len(hr_only_inline_points) < max_inline_records:
                        m_dt = _us_to_dt(ts_us)
                        if i in col.meta_none_indices:
                            rec_meta: Optional[Dict[str, Any]] = None
                        else:
                            rec_meta = dict(s_meta)
                            for k_m, c_vals in v_meta.items():
                                val_m = c_vals[i]
                                if val_m != _ABSENT_SENTINEL:
                                    rec_meta[k_m] = val_m
                            if col.ext_eq_idem and "idempotency_key" in rec_meta:
                                rec_meta["external_record_id"] = rec_meta["idempotency_key"]
                            if col.meas_orig_fmt == "iso_ms_z":
                                ms_part = m_dt.microsecond // 1000
                                rec_meta["measured_at_original_utc"] = (
                                    m_dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms_part:03d}Z"
                                )
                            elif col.meas_orig_fmt == "iso_z":
                                rec_meta["measured_at_original_utc"] = m_dt.isoformat() + "Z"
                        syn_id = make_chunk_synthetic_id(col.chunk_pk, i)
                        hr_only_inline_points.append(
                            (
                                m_dt,
                                syn_id,
                                {
                                    "timestamp_utc": m_dt.isoformat(),
                                    "source": src_raw or "watch_sensor",
                                    "pulse": pv,
                                    "systolic": None,
                                    "diastolic": None,
                                    "spo2": None,
                                    "raw_metadata": rec_meta,
                                },
                            )
                        )
                    else:
                        hr_only_overflowed = True

            if chunk_had_in_window:
                chunks_scanned += 1
                if shared_src is not None:
                    sources_set.add(shared_src or "watch_sensor")
                if len(chunk_uuids_sample) < 32 and chunk_meta.get("chunk_uuid"):
                    chunk_uuids_sample.append(str(chunk_meta["chunk_uuid"]))

            if deduplicate and cur_chunk_keys:
                if is_overlapping_chunk:
                    overlap_seen_keys.update(cur_chunk_keys)
                else:
                    recent_chunk_tail_keys = cur_chunk_keys

    # 3. Assemble final summaries
    bp_chronological.sort(key=lambda x: (x[0], x[1]))
    recent_bp_formatted = [item[2] for item in bp_chronological[-5:]]

    bp_summary: Optional[Dict[str, Any]] = None
    if sys_hist.count > 0:
        bp_summary = {
            "min_systolic": sys_hist.min_val,
            "avg_systolic": round(sys_hist.exact_mean, 1) if sys_hist.exact_mean is not None else None,
            "median_systolic": round(sys_hist.exact_median, 1) if sys_hist.exact_median is not None else None,
            "max_systolic": sys_hist.max_val,
            "min_diastolic": dia_hist.min_val,
            "avg_diastolic": round(dia_hist.exact_mean, 1) if dia_hist.exact_mean is not None else None,
            "median_diastolic": round(dia_hist.exact_median, 1) if dia_hist.exact_median is not None else None,
            "max_diastolic": dia_hist.max_val,
            "sample_count": sys_hist.count,
        }

    phase_breakdown: Dict[str, Dict[str, Any]] = {}
    for phase_name, hist in hr_by_phase.items():
        s = hist.to_hr_summary_dict()
        if s is not None:
            phase_breakdown[phase_name] = s

    # Assemble bounded inline records:
    # - If pure watch HR did NOT overflow `max_inline_records`, include ALL points verbatim
    #   (100% identical to prior behavior on low-volume/test days).
    # - If pure watch HR overflowed (e.g. 57,600 samples/day), keep ALL clinical/manual/sleep/
    #   steps/BP/SpO2 points verbatim and omit bulk HR raw rows (since exact deterministic HR
    #   aggregates + phase breakdown + source references capture 100% of the telemetry).
    inline_combined: List[Tuple[datetime, int, Dict[str, Any]]] = list(clinical_inline_points)
    if not hr_only_overflowed:
        inline_combined.extend(hr_only_inline_points)
    inline_combined.sort(key=lambda item: (item[0], item[1]))
    inline_records = [item[2] for item in inline_combined]

    # Sort sleep & step records chronologically by (measured_at, id) so late backfill
    # insertions never cause `sleep_records[-1]` / `step_records[-1]` to pick stale records.
    sleep_records_timed.sort(key=lambda item: (item[0], item[1]))
    step_records_timed.sort(key=lambda item: (item[0], item[1]))
    sleep_records = [item[2] for item in sleep_records_timed]
    step_records = [item[2] for item in step_records_timed]

    return DeterministicTelemetryAggregate(
        cycle_id=cycle_id,
        patient_id=resolved_patient_id,
        window_start_utc=_to_iso_utc(norm_start),
        window_end_utc=_to_iso_utc(norm_end),
        total_sample_count=total_count,
        legacy_sample_count=legacy_count,
        chunk_sample_count=chunk_count,
        chunks_scanned=chunks_scanned,
        deduplicated_duplicates_count=duplicates_skipped,
        sources=sorted(sources_set),
        chunk_uuids_sample=chunk_uuids_sample,
        legacy_id_min=legacy_id_min,
        legacy_id_max=legacy_id_max,
        heart_rate_summary=hr_all.to_hr_summary_dict(),
        heart_rate_by_phase=phase_breakdown,
        blood_pressure_summary=bp_summary,
        spo2_summary=spo2_hist.to_spo2_summary_dict(),
        recent_bp_formatted=recent_bp_formatted,
        latest_spo2=latest_spo2_val,
        sleep_records=sleep_records,
        step_records=step_records,
        detected_workout_types=detected_workout_types,
        coverage=coverage.build_summary(),
        inline_records=inline_records,
        inline_records_truncated=hr_only_overflowed,
        critical_event_references=list(critical_event_references or []),
    )


def aggregate_hr_exact_stats(
    db: Session,
    cycle_id: str,
    *,
    expected_patient_id: Optional[str] = None,
    is_historical: Optional[bool] = False,
    is_simulated: Optional[bool] = False,
    measured_at_gte: Optional[datetime] = None,
    measured_at_lt: Optional[datetime] = None,
    include_deleted: bool = False,
    deduplicate: bool = False,
    repo: Optional[HealthMeasurementRepository] = None,
) -> Optional[Dict[str, Any]]:
    """
    Lightweight O(1)-RAM exact HR distribution (`count`, `min_bpm`, `max_bpm`, `avg_bpm`,
    `median_bpm`, `median_bpm_exact`, `first_timestamp_utc`, `last_timestamp_utc`) across
    arbitrary multi-day windows without allocating any per-sample lists.
    """
    agg = aggregate_telemetry_window(
        db=db,
        cycle_id=cycle_id,
        expected_patient_id=expected_patient_id,
        window_start=measured_at_gte,
        window_end=measured_at_lt,
        is_historical=is_historical,
        is_simulated=is_simulated,
        include_deleted=include_deleted,
        deduplicate=deduplicate,
        collect_inline_records=False,
        repo=repo,
    )
    return agg.heart_rate_summary
