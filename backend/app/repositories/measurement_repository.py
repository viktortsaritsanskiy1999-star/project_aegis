from datetime import datetime, timedelta, timezone
import json
from typing import List, Optional, Dict, Any, Tuple, Union
from sqlalchemy.orm import Session
from sqlalchemy import func, inspect as sa_inspect, or_, select
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.telemetry_hr_chunk import TelemetryHrChunk, TelemetryHrChunkKey
from app.schemas.health import HealthMeasurementCreate
from app.services.telemetry_hr_codec import (
    DecodedHrChunkColumnar,
    HrChunkSampleInput,
    compute_chunk_idem_digest,
    compute_chunk_idem_digest_candidates,
    decode_telemetry_hr_chunk,
    decode_telemetry_hr_chunk_columnar,
    encode_telemetry_hr_chunk,
)


_STANDALONE_WELLNESS_SIGNATURE_KEYS = (
    "canonical_metric",
    "unit",
    "aggregation_semantics",
    "window_start",
    "window_end",
    "zone_offset",
    "source_update_time",
    "transport_origin",
    "steps",
    "daily_steps",
    "step_record_id",
    "steps_window_start",
    "steps_window_end",
    "sleep_session_id",
    "sleep_hours",
    "sleep_score",
    "sleep_start",
    "sleep_end",
    "deep_hours",
    "rem_hours",
    "light_hours",
    "awake_hours",
    "awakenings_count",
    "energy_score",
    "activity_minutes",
    "active_time_seconds",
    "distance_meters",
    "floors_climbed",
    "activity_record_id",
    "sedentary_minutes",
    "workout_duration_minutes",
    "workout_type",
    "workout_session_id",
    "vo2_max",
    "body_composition",
    "nutrition",
    "water_intake_ml",
    "hrv_rmssd_ms",
    "respiratory_rate",
    "skin_temperature_c",
    "skin_temperature_min_c",
    "skin_temperature_max_c",
    "body_temperature_c",
    "blood_glucose_mmol_l",
    "blood_glucose_mg_dl",
    "meal_status",
    "measurement_type",
    "sample_source_type",
    "spo2_min",
    "spo2_max",
    "stress_score",
    "extra_metrics",
    "event",
    "external_record_id",
    "hc_record_id",
)


class IdempotencyKeyConflictError(ValueError):
    """
    Raised when an idempotency key is reused with conflicting measurement attributes
    (differing measured_at, source, pulse, blood pressure, SpO2, historical, or simulated flags).
    """
    pass


class HealthMeasurementRepository:
    # SQLite julianday() has ~1 ms floating-point precision; a 1-second coarse SQL
    # margin prevents any false-negative drops at exact microsecond boundaries, while
    # exact Python UTC datetime filtering enforces [measured_at_gte, measured_at_lt).
    _SQLITE_COARSE_MARGIN = timedelta(seconds=1)
    _SQLITE_TIE_MARGIN = timedelta(milliseconds=5)
    _SQLITE_IN_CLAUSE_BATCH = 400
    _CHUNK_EXCLUDED_META_KEYS = frozenset(
        {
            "canonical_metric",
            "hc_record_id",
            "steps",
            "daily_steps",
            "step_record_id",
            "sleep_hours",
            "sleep_session_id",
            "sleep_score",
            "energy_score",
            "floors_climbed",
            "activity_minutes",
            "active_time_seconds",
            "distance_meters",
            "body_composition",
            "nutrition",
            "water_intake_ml",
            "skin_temperature_c",
            "body_temperature_c",
            "blood_glucose_mmol_l",
            "blood_glucose_mg_dl",
            "workout_duration_minutes",
            "vo2_max",
        }
    )

    def __init__(self, db: Session):
        self.db = db

    def _is_sqlite(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "sqlite"

    def _has_chunk_tables(self) -> bool:
        bind = self.db.get_bind()
        if bind is None:
            return False
        insp = sa_inspect(bind)
        return insp.has_table("telemetry_hr_chunks") and insp.has_table("telemetry_hr_chunk_keys")

    def _resolve_cycle_patient_id(self, cycle_id: str) -> Optional[str]:
        row = self.db.execute(
            select(MedicalCycle.patient_id).where(MedicalCycle.cycle_id == cycle_id)
        ).first()
        if row is None or not row[0]:
            return None
        return str(row[0]).strip() or None

    @classmethod
    def _is_chunk_eligible_hr(
        cls,
        *,
        source: str,
        pulse: Optional[int],
        systolic: Optional[int],
        diastolic: Optional[int],
        spo2: Optional[int],
        is_historical: bool,
        is_simulated: bool,
        raw_metadata: Optional[Dict[str, Any]],
    ) -> bool:
        """
        HR-05 Phase 2 storage routing predicate:
        Routes live, genuine, operational watch HR measurements (`source="watch_sensor"`,
        pulse-only) into compact `telemetry_hr_chunks` while keeping HR-04 13 virtual
        shelves (Samsung Health Data SDK / Health Connect), manual inputs, SpO2, BP,
        historical 24h baselines, and simulated records in `health_measurements`.
        """
        if source != "watch_sensor":
            return False
        if is_historical or is_simulated:
            return False
        if pulse is None or systolic is not None or diastolic is not None or spo2 is not None:
            return False
        origin = cls._classify_watch_transport_origin(raw_metadata)
        if origin in ("samsung_health_data_sdk", "health_connect"):
            return False
        if isinstance(raw_metadata, dict):
            for k in cls._CHUNK_EXCLUDED_META_KEYS:
                if raw_metadata.get(k) is not None:
                    return False
        return True

    def _find_duplicate_in_chunks(
        self,
        *,
        cycle_id: str,
        norm_dt: datetime,
        source: str,
        pulse: Optional[int],
        systolic: Optional[int],
        diastolic: Optional[int],
        spo2: Optional[int],
        is_historical: bool,
        is_simulated: bool,
        idempotency_key: Optional[str],
        raw_metadata: Optional[Dict[str, Any]],
    ) -> Optional[HealthMeasurement]:
        """
        Checks `telemetry_hr_chunks` + `telemetry_hr_chunk_keys` for:
        1. O(log N) exact `idempotency_key` replay or `IdempotencyKeyConflictError`
           (across arbitrary timestamps and shifted batch boundaries).
        2. Exact `(measured_at, source, pulse)` duplicate when no key matched.
        3. +-2s cross-pipeline watch dedup (e.g. Health Connect / SHDS HR arriving
           for a sample already stored in an operational watch HR chunk).
        """
        if not self._has_chunk_tables():
            return None

        # 1. O(log N) blind-index lookup on telemetry_hr_chunk_keys
        # ALWAYS run regardless of incoming source/is_historical/is_simulated/vitals so
        # conflicting reuse of an idempotency_key (e.g. simulated vs real) raises 409 Conflict!
        norm_idem_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
        if norm_idem_key:
            digests = compute_chunk_idem_digest_candidates(
                cycle_id=cycle_id,
                idempotency_key=norm_idem_key,
            )
            if digests:
                stmt_k = (
                    select(TelemetryHrChunk)
                    .join(
                        TelemetryHrChunkKey,
                        TelemetryHrChunkKey.chunk_id == TelemetryHrChunk.id,
                    )
                    .where(
                        TelemetryHrChunk.cycle_id == cycle_id,
                        TelemetryHrChunkKey.idem_digest.in_(digests),
                    )
                    .distinct()
                )
                matched_chunks = list(self.db.execute(stmt_k).scalars().all())
                for ch in matched_chunks:
                    for cand in decode_telemetry_hr_chunk(ch):
                        if bool(cand.is_deleted):
                            continue
                        cand_meta = cand.raw_metadata if isinstance(cand.raw_metadata, dict) else None
                        raw_cik = cand_meta.get("idempotency_key") if cand_meta else None
                        cand_cik = raw_cik.strip() if isinstance(raw_cik, str) else ""
                        if cand_cik and cand_cik == norm_idem_key:
                            cand_dt = self._normalize_dt(cand.measured_at)
                            is_identical = (
                                cand.cycle_id == cycle_id
                                and cand_dt == norm_dt
                                and cand.source == source
                                and cand.pulse == pulse
                                and cand.systolic == systolic
                                and cand.diastolic == diastolic
                                and cand.spo2 == spo2
                                and bool(cand.is_historical) == is_historical
                                and bool(cand.is_simulated) == is_simulated
                            )
                            if is_identical:
                                return cand
                            raise IdempotencyKeyConflictError(
                                f"Idempotency key '{norm_idem_key}' conflicts with existing chunked record "
                                f"(id={cand.id}, chunk_uuid={ch.chunk_uuid}). "
                                f"Existing: measured_at={cand_dt}, source={cand.source}, pulse={cand.pulse}. "
                                f"Incoming: measured_at={norm_dt}, source={source}, pulse={pulse}."
                            )

        if is_historical or is_simulated:
            return None
        if pulse is None or systolic is not None or diastolic is not None or spo2 is not None:
            return None

        # 2. Time-overlap chunk lookup (catches exact timestamp match without key AND +-2s cross-pipeline dedup)
        window_start = norm_dt - timedelta(seconds=3)
        window_end = norm_dt + timedelta(seconds=3)
        stmt_t = select(TelemetryHrChunk).where(
            TelemetryHrChunk.cycle_id == cycle_id,
            TelemetryHrChunk.source == source,
            TelemetryHrChunk.start_measured_at <= window_end,
            TelemetryHrChunk.end_measured_at >= window_start,
        )
        incoming_origin = self._classify_watch_transport_origin(raw_metadata)
        for ch in self.db.execute(stmt_t).scalars().all():
            for cand in decode_telemetry_hr_chunk(ch):
                if bool(cand.is_deleted):
                    continue
                if cand.pulse != pulse:
                    continue
                cand_dt = self._normalize_dt(cand.measured_at)
                if cand_dt == norm_dt:
                    return cand
                if incoming_origin is not None:
                    cand_origin = self._classify_watch_transport_origin(cand.raw_metadata)
                    if (
                        cand_origin is not None
                        and cand_origin != incoming_origin
                        and abs((cand_dt - norm_dt).total_seconds()) <= 2.0
                    ):
                        return cand
        return None

    def _prefetch_chunk_dedup_cache(
        self,
        *,
        cycle_id: str,
        idem_keys: List[str],
        min_dt: Optional[datetime],
        max_dt: Optional[datetime],
    ) -> Tuple[
        Dict[str, Tuple[HealthMeasurement, str]],
        Dict[Tuple[datetime, str, int], HealthMeasurement],
        Dict[int, List[Tuple[datetime, HealthMeasurement, Optional[str]]]],
    ]:
        """
        Prefetches all potentially colliding chunks for an incoming batch in 1-2 indexed
        SQL queries so 300-sample batch ingestion performs O(1) in-memory per-sample
        idempotency & overlap checks instead of 300+ DB roundtrips.
        """
        by_idem: Dict[str, Tuple[HealthMeasurement, str]] = {}
        by_exact: Dict[Tuple[datetime, str, int], HealthMeasurement] = {}
        by_sec: Dict[int, List[Tuple[datetime, HealthMeasurement, Optional[str]]]] = {}

        if not self._has_chunk_tables():
            return by_idem, by_exact, by_sec

        chunks_by_id: Dict[int, TelemetryHrChunk] = {}

        # 1. Prefetch chunks matching any incoming idempotency_key digest
        if idem_keys:
            all_digests: List[bytes] = []
            seen_d: set[bytes] = set()
            for ik in idem_keys:
                for d in compute_chunk_idem_digest_candidates(
                    cycle_id=cycle_id,
                    idempotency_key=ik,
                ):
                    if d not in seen_d:
                        seen_d.add(d)
                        all_digests.append(d)
            for off in range(0, len(all_digests), self._SQLITE_IN_CLAUSE_BATCH):
                slice_d = all_digests[off : off + self._SQLITE_IN_CLAUSE_BATCH]
                stmt_k = (
                    select(TelemetryHrChunk)
                    .join(
                        TelemetryHrChunkKey,
                        TelemetryHrChunkKey.chunk_id == TelemetryHrChunk.id,
                    )
                    .where(
                        TelemetryHrChunk.cycle_id == cycle_id,
                        TelemetryHrChunkKey.idem_digest.in_(slice_d),
                    )
                    .distinct()
                )
                for ch in self.db.execute(stmt_k).scalars().all():
                    chunks_by_id[ch.id] = ch

        # 2. Prefetch chunks overlapping [min_dt - 3s, max_dt + 3s]
        if min_dt is not None and max_dt is not None:
            stmt_t = select(TelemetryHrChunk).where(
                TelemetryHrChunk.cycle_id == cycle_id,
                TelemetryHrChunk.start_measured_at <= max_dt + timedelta(seconds=3),
                TelemetryHrChunk.end_measured_at >= min_dt - timedelta(seconds=3),
            )
            for ch in self.db.execute(stmt_t).scalars().all():
                chunks_by_id[ch.id] = ch

        # 3. Decode each candidate chunk ONCE and index its samples in memory
        for ch in chunks_by_id.values():
            for cand in decode_telemetry_hr_chunk(ch):
                if bool(cand.is_deleted):
                    continue
                cand_dt = self._normalize_dt(cand.measured_at)
                cand_meta = cand.raw_metadata if isinstance(cand.raw_metadata, dict) else None
                if cand_meta:
                    cik = cand_meta.get("idempotency_key")
                    if isinstance(cik, str):
                        cik_norm = cik.strip()
                        if cik_norm and cik_norm not in by_idem:
                            by_idem[cik_norm] = (cand, ch.chunk_uuid)
                if cand.pulse is not None:
                    ek = (cand_dt, cand.source, int(cand.pulse))
                    if ek not in by_exact:
                        by_exact[ek] = cand
                    sec_bucket = int((cand_dt - datetime(1970, 1, 1)).total_seconds())
                    cand_origin = self._classify_watch_transport_origin(cand_meta)
                    by_sec.setdefault(sec_bucket, []).append((cand_dt, cand, cand_origin))

        return by_idem, by_exact, by_sec

    def _prefetch_legacy_hr_window_cache(
        self,
        *,
        cycle_id: str,
        idem_keys: List[str],
        min_dt: Optional[datetime],
        max_dt: Optional[datetime],
    ) -> Tuple[
        Dict[str, HealthMeasurement],
        Dict[Tuple[datetime, str, int], HealthMeasurement],
        Dict[int, List[Tuple[datetime, HealthMeasurement, Optional[str]]]],
    ]:
        """
        Prefetches potentially colliding legacy `health_measurements` rows for a batch
        of operational HR samples in 1-2 indexed queries (zero double-counting between
        legacy rows and new chunks).
        """
        by_idem: Dict[str, HealthMeasurement] = {}
        by_exact: Dict[Tuple[datetime, str, int], HealthMeasurement] = {}
        by_sec: Dict[int, List[Tuple[datetime, HealthMeasurement, Optional[str]]]] = {}

        not_deleted = or_(
            HealthMeasurement.is_deleted.is_(None),
            HealthMeasurement.is_deleted.is_(False),
        )
        rows_by_id: Dict[int, HealthMeasurement] = {}

        if idem_keys:
            all_cands: List[str] = []
            seen_c: set[str] = set()
            for ik in idem_keys:
                for c in self._compute_index_candidates(
                    cycle_id=cycle_id,
                    field_type="idempotency_key",
                    raw_value=ik,
                ):
                    if c not in seen_c:
                        seen_c.add(c)
                        all_cands.append(c)
            for off in range(0, len(all_cands), self._SQLITE_IN_CLAUSE_BATCH):
                slice_c = all_cands[off : off + self._SQLITE_IN_CLAUSE_BATCH]
                stmt_idx = select(HealthMeasurement).where(
                    HealthMeasurement.cycle_id == cycle_id,
                    not_deleted,
                    HealthMeasurement.idempotency_key_hash.in_(slice_c),
                )
                for row in self.db.execute(stmt_idx).scalars().all():
                    rows_by_id[row.id] = row

        if min_dt is not None and max_dt is not None:
            w_start = min_dt - timedelta(seconds=3)
            w_end = max_dt + timedelta(seconds=3)
            if self._is_sqlite():
                jd_col = func.julianday(HealthMeasurement.measured_at)
                t_filters = [
                    or_(
                        jd_col.is_(None),
                        jd_col >= func.julianday(w_start.strftime("%Y-%m-%d %H:%M:%S.%f")),
                    ),
                    or_(
                        jd_col.is_(None),
                        jd_col <= func.julianday(w_end.strftime("%Y-%m-%d %H:%M:%S.%f")),
                    ),
                ]
            else:
                t_filters = [
                    HealthMeasurement.measured_at >= w_start,
                    HealthMeasurement.measured_at <= w_end,
                ]
            stmt_w = select(HealthMeasurement).where(
                HealthMeasurement.cycle_id == cycle_id,
                not_deleted,
                HealthMeasurement.source == "watch_sensor",
                HealthMeasurement.is_historical.is_(False),
                HealthMeasurement.is_simulated.is_(False),
                *t_filters,
            )
            for row in self.db.execute(stmt_w).scalars().all():
                rows_by_id[row.id] = row

        for row in rows_by_id.values():
            row_dt = self._normalize_dt(row.measured_at)
            meta = row.raw_metadata if isinstance(row.raw_metadata, dict) else None
            if meta:
                rik = meta.get("idempotency_key")
                if isinstance(rik, str):
                    rik_norm = rik.strip()
                    if rik_norm and rik_norm not in by_idem:
                        by_idem[rik_norm] = row
            if (
                row.pulse is not None
                and row.systolic is None
                and row.diastolic is None
                and row.spo2 is None
                and not bool(row.is_historical)
                and not bool(row.is_simulated)
            ):
                ek = (row_dt, row.source, int(row.pulse))
                if ek not in by_exact:
                    by_exact[ek] = row
                sec_bucket = int((row_dt - datetime(1970, 1, 1)).total_seconds())
                r_origin = self._classify_watch_transport_origin(meta)
                by_sec.setdefault(sec_bucket, []).append((row_dt, row, r_origin))

        return by_idem, by_exact, by_sec

    def _persist_hr_chunk_in_tx(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        session_id: Optional[str],
        samples: List[HrChunkSampleInput],
    ) -> Tuple[TelemetryHrChunk, List[HealthMeasurement]]:
        """
        Persists a `TelemetryHrChunk` and its `telemetry_hr_chunk_keys` rows inside
        the caller's active SQLAlchemy transaction (flushes without committing).
        Returns `(chunk, reconstructed_measurements)`.
        """
        chunk = encode_telemetry_hr_chunk(
            cycle_id=cycle_id,
            patient_id=patient_id,
            session_id=session_id,
            samples=samples,
        )
        self.db.add(chunk)
        self.db.flush()  # Assigns chunk.id inside active transaction

        seen_digests: set[bytes] = set()
        key_rows: List[TelemetryHrChunkKey] = []
        for s in samples:
            if isinstance(s.raw_metadata, dict):
                ik = s.raw_metadata.get("idempotency_key")
                if isinstance(ik, str) and ik.strip():
                    digest = compute_chunk_idem_digest(
                        cycle_id=cycle_id,
                        idempotency_key=ik.strip(),
                    )
                    if digest is not None and digest not in seen_digests:
                        seen_digests.add(digest)
                        key_rows.append(
                            TelemetryHrChunkKey(
                                idem_digest=digest,
                                chunk_id=chunk.id,
                            )
                        )
        if key_rows:
            self.db.add_all(key_rows)
            self.db.flush()

        # Reconstruct exact transient HealthMeasurement objects with deterministic chunk IDs
        reconstructed = decode_telemetry_hr_chunk(chunk)
        return chunk, reconstructed

    @staticmethod
    def _compute_index_hash(
        *,
        cycle_id: Optional[str],
        field_type: str,
        raw_value: Optional[str],
    ) -> Optional[str]:
        from app.security.orm_encryption import compute_health_measurement_index_hash

        return compute_health_measurement_index_hash(
            cycle_id=cycle_id,
            field_type=field_type,
            raw_value=raw_value,
        )

    @staticmethod
    def _compute_index_candidates(
        *,
        cycle_id: Optional[str],
        field_type: str,
        raw_value: Optional[str],
    ) -> List[str]:
        from app.security.orm_encryption import compute_health_measurement_index_candidates

        return compute_health_measurement_index_candidates(
            cycle_id=cycle_id,
            field_type=field_type,
            raw_value=raw_value,
        )

    @staticmethod
    def _normalize_dt(dt: Union[datetime, str]) -> datetime:
        if isinstance(dt, str):
            raw = dt.strip()
            if raw.endswith("Z") or raw.endswith("z"):
                raw = raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(raw)
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt

    @staticmethod
    def _prepare_raw_metadata(m: HealthMeasurementCreate) -> Optional[Dict[str, Any]]:
        base = dict(m.raw_metadata) if isinstance(m.raw_metadata, dict) else None
        if m.ingestion_mode is not None:
            if base is None:
                base = {}
            base["ingestion_mode"] = (
                m.ingestion_mode.value
                if hasattr(m.ingestion_mode, "value")
                else str(m.ingestion_mode)
            )
        return base

    @staticmethod
    def _standalone_wellness_signature(
        pulse: Optional[int],
        systolic: Optional[int],
        diastolic: Optional[int],
        spo2: Optional[int],
        raw_metadata: Optional[Dict[str, Any]],
    ) -> Optional[str]:
        if pulse is not None or systolic is not None or diastolic is not None or spo2 is not None:
            return None
        if not isinstance(raw_metadata, dict):
            return None
        extracted = {
            k: raw_metadata[k]
            for k in _STANDALONE_WELLNESS_SIGNATURE_KEYS
            if k in raw_metadata and raw_metadata[k] is not None
        }
        if not extracted:
            return None
        return json.dumps(extracted, sort_keys=True, separators=(",", ":"), default=str)

    def find_duplicate(
        self,
        cycle_id: str,
        measured_at: datetime,
        source: str,
        pulse: Optional[int] = None,
        systolic: Optional[int] = None,
        diastolic: Optional[int] = None,
        spo2: Optional[int] = None,
        is_historical: bool = False,
        is_simulated: bool = False,
        idempotency_key: Optional[str] = None,
        raw_metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[HealthMeasurement]:
        """
        Locates an existing identical measurement to protect against duplicate delivery.
        Matches either by client-provided idempotency_key in raw_metadata or by exact
        physical attributes (cycle_id, normalized measured_at, source, pulse, systolic,
        diastolic, spo2, is_historical, is_simulated, and standalone wellness signature
        when all 4 core vitals are None).
        """
        norm_dt = self._normalize_dt(measured_at)
        incoming_wellness_sig = self._standalone_wellness_signature(
            pulse, systolic, diastolic, spo2, raw_metadata
        )

        not_deleted_clause = or_(
            HealthMeasurement.is_deleted.is_(None),
            HealthMeasurement.is_deleted.is_(False),
        )

        if idempotency_key:
            # S3 O(1) indexed blind-index lookup first (avoids O(N) full-cycle AEAD decryption scan)
            idem_candidates = self._compute_index_candidates(
                cycle_id=cycle_id,
                field_type="idempotency_key",
                raw_value=idempotency_key,
            )
            indexed_rows: List[HealthMeasurement] = []
            if idem_candidates:
                stmt_idx = select(HealthMeasurement).where(
                    HealthMeasurement.cycle_id == cycle_id,
                    not_deleted_clause,
                    HealthMeasurement.idempotency_key_hash.in_(idem_candidates),
                )
                indexed_rows = list(self.db.execute(stmt_idx).scalars().all())

            # Legacy fallback ONLY for pre-0009 rows whose idempotency_key_hash is NULL
            legacy_rows: List[HealthMeasurement] = []
            if not indexed_rows:
                stmt_legacy = select(HealthMeasurement).where(
                    HealthMeasurement.cycle_id == cycle_id,
                    not_deleted_clause,
                    HealthMeasurement.idempotency_key_hash.is_(None),
                )
                legacy_rows = list(self.db.execute(stmt_legacy).scalars().all())

            for candidate in (indexed_rows or legacy_rows):
                if (
                    candidate.raw_metadata
                    and isinstance(candidate.raw_metadata, dict)
                    and candidate.raw_metadata.get("idempotency_key") == idempotency_key
                ):
                    cand_dt = self._normalize_dt(candidate.measured_at)
                    cand_hist = bool(candidate.is_historical)
                    cand_sim = bool(candidate.is_simulated)
                    cand_wellness_sig = self._standalone_wellness_signature(
                        candidate.pulse,
                        candidate.systolic,
                        candidate.diastolic,
                        candidate.spo2,
                        candidate.raw_metadata,
                    )
                    is_identical = (
                        candidate.cycle_id == cycle_id
                        and cand_dt == norm_dt
                        and candidate.source == source
                        and candidate.pulse == pulse
                        and candidate.systolic == systolic
                        and candidate.diastolic == diastolic
                        and candidate.spo2 == spo2
                        and cand_hist == is_historical
                        and cand_sim == is_simulated
                        and cand_wellness_sig == incoming_wellness_sig
                    )
                    if is_identical:
                        return candidate
                    else:
                        raise IdempotencyKeyConflictError(
                            f"Idempotency key '{idempotency_key}' conflicts with existing record (id={candidate.id}). "
                            f"Existing: measured_at={cand_dt}, source={candidate.source}, "
                            f"pulse={candidate.pulse}, systolic={candidate.systolic}, diastolic={candidate.diastolic}, "
                            f"spo2={candidate.spo2}, historical={cand_hist}, simulated={cand_sim}. "
                            f"Incoming: measured_at={norm_dt}, source={source}, pulse={pulse}, "
                            f"systolic={systolic}, diastolic={diastolic}, spo2={spo2}, "
                            f"historical={is_historical}, simulated={is_simulated}."
                        )

        stmt = select(HealthMeasurement).where(
            HealthMeasurement.cycle_id == cycle_id,
            not_deleted_clause,
            HealthMeasurement.measured_at == norm_dt,
            HealthMeasurement.source == source,
            HealthMeasurement.is_historical == is_historical,
            HealthMeasurement.is_simulated == is_simulated,
        )
        for candidate in self.db.execute(stmt).scalars().all():
            if (
                candidate.pulse == pulse
                and candidate.systolic == systolic
                and candidate.diastolic == diastolic
                and candidate.spo2 == spo2
            ):
                cand_wellness_sig = self._standalone_wellness_signature(
                    candidate.pulse,
                    candidate.systolic,
                    candidate.diastolic,
                    candidate.spo2,
                    candidate.raw_metadata,
                )
                if cand_wellness_sig == incoming_wellness_sig:
                    return candidate

        # S4-B Cross-Pipeline Dedup:
        # Prevent double-counting the exact same physical watch HR/SpO2 measurement when it arrives
        # via BOTH Samsung Health Sensor SDK (millisecond precision) and Health Connect (second-rounded
        # with up to +-2s quantization drift). Strictly scoped to differing watch transport pipelines
        # with identical vital values and zero impact on same-pipeline or standalone Wellness rows.
        incoming_origin = self._classify_watch_transport_origin(raw_metadata)
        if incoming_origin is not None and (pulse is not None or spo2 is not None):
            window_start = norm_dt - timedelta(seconds=3)
            window_end = norm_dt + timedelta(seconds=3)
            time_filters = (
                [
                    func.julianday(HealthMeasurement.measured_at)
                    >= func.julianday(window_start.strftime("%Y-%m-%d %H:%M:%S.%f")),
                    func.julianday(HealthMeasurement.measured_at)
                    <= func.julianday(window_end.strftime("%Y-%m-%d %H:%M:%S.%f")),
                ]
                if self._is_sqlite()
                else [
                    HealthMeasurement.measured_at >= window_start,
                    HealthMeasurement.measured_at <= window_end,
                ]
            )
            stmt_cross = select(HealthMeasurement).where(
                HealthMeasurement.cycle_id == cycle_id,
                not_deleted_clause,
                HealthMeasurement.source == source,
                HealthMeasurement.is_historical == is_historical,
                HealthMeasurement.is_simulated == is_simulated,
                *time_filters,
            )
            for candidate in self.db.execute(stmt_cross).scalars().all():
                if (
                    candidate.pulse == pulse
                    and candidate.systolic == systolic
                    and candidate.diastolic == diastolic
                    and candidate.spo2 == spo2
                ):
                    cand_origin = self._classify_watch_transport_origin(
                        candidate.raw_metadata
                    )
                    if cand_origin is not None and cand_origin != incoming_origin:
                        cand_dt = self._normalize_dt(candidate.measured_at)
                        if abs((cand_dt - norm_dt).total_seconds()) <= 2.0:
                            return candidate

        # HR-05 Phase 2: Also check `telemetry_hr_chunks` (prevents duplicate replay,
        # idempotency key conflict, and legacy/HC vs chunk double-counting).
        chunk_dup = self._find_duplicate_in_chunks(
            cycle_id=cycle_id,
            norm_dt=norm_dt,
            source=source,
            pulse=pulse,
            systolic=systolic,
            diastolic=diastolic,
            spo2=spo2,
            is_historical=is_historical,
            is_simulated=is_simulated,
            idempotency_key=idempotency_key,
            raw_metadata=raw_metadata,
        )
        if chunk_dup is not None:
            return chunk_dup
        return None

    @staticmethod
    def _classify_watch_transport_origin(
        raw_metadata: Optional[Dict[str, Any]],
    ) -> Optional[str]:
        if not isinstance(raw_metadata, dict):
            return None
        origin = str(raw_metadata.get("transport_origin") or "").strip().lower()
        if origin == "samsung_health_sensor_sdk":
            return "samsung_health_sensor_sdk"
        if origin == "samsung_health_data_sdk":
            return "samsung_health_data_sdk"
        if origin == "health_connect":
            return "health_connect"
        ext_id = str(
            raw_metadata.get("external_record_id")
            or raw_metadata.get("idempotency_key")
            or ""
        ).strip().lower()
        if ext_id.startswith("wsdk:"):
            return "samsung_health_sensor_sdk"
        if ext_id.startswith("shds:"):
            return "samsung_health_data_sdk"
        if ext_id.startswith("hc:") or raw_metadata.get("hc_record_id"):
            return "health_connect"
        return None

    def ingest_single(
        self,
        m: HealthMeasurementCreate,
        cycle_id: str,
    ) -> Tuple[HealthMeasurement, bool]:
        """
        Idempotently ingests a single measurement.
        Enforces cycle isolation, historical flag semantics, and simulated data isolation.
        Returns (record, is_new: bool).
        """
        if m.cycle_id is not None and m.cycle_id != cycle_id:
            raise ValueError(
                f"Measurement cycle_id '{m.cycle_id}' conflicts with target cycle_id '{cycle_id}'."
            )

        target_cycle = cycle_id
        src_str = m.source.value if hasattr(m.source, "value") else str(m.source)
        hist_flag = m.is_historical if m.is_historical is not None else False
        sim_flag = True if (m.is_simulated or src_str in ("test_chip", "simulated")) else False

        merged_metadata = self._prepare_raw_metadata(m)
        idempotency_key = (
            merged_metadata.get("idempotency_key")
            if merged_metadata and isinstance(merged_metadata, dict)
            else None
        )

        existing = self.find_duplicate(
            cycle_id=target_cycle,
            measured_at=m.measured_at,
            source=src_str,
            pulse=m.pulse,
            systolic=m.systolic,
            diastolic=m.diastolic,
            spo2=m.spo2,
            is_historical=hist_flag,
            is_simulated=sim_flag,
            idempotency_key=idempotency_key,
            raw_metadata=merged_metadata,
        )
        if existing:
            return existing, False

        norm_measured_at = self._normalize_dt(m.measured_at)
        now_ingested = datetime.now(timezone.utc).replace(tzinfo=None)

        # HR-05 Phase 2: Route operational watch HR to compact `telemetry_hr_chunks`
        if self._has_chunk_tables() and self._is_chunk_eligible_hr(
            source=src_str,
            pulse=m.pulse,
            systolic=m.systolic,
            diastolic=m.diastolic,
            spo2=m.spo2,
            is_historical=hist_flag,
            is_simulated=sim_flag,
            raw_metadata=merged_metadata,
        ):
            patient_id = self._resolve_cycle_patient_id(target_cycle)
            sample = HrChunkSampleInput(
                measured_at=norm_measured_at,
                ingested_at=now_ingested,
                pulse=int(m.pulse),  # type: ignore[arg-type]
                source=src_str,
                phase=m.phase,
                note=m.note,
                raw_metadata=merged_metadata,
                session_id=m.session_id,
                is_deleted=False,
            )
            try:
                _chunk, reconstructed = self._persist_hr_chunk_in_tx(
                    cycle_id=target_cycle,
                    patient_id=patient_id,
                    session_id=m.session_id,
                    samples=[sample],
                )
                self.db.commit()
                return reconstructed[0], True
            except Exception:
                self.db.rollback()
                raise

        ext_record_key = (
            (merged_metadata.get("hc_record_id") or merged_metadata.get("external_record_id"))
            if isinstance(merged_metadata, dict)
            else None
        )
        idem_hash = self._compute_index_hash(
            cycle_id=target_cycle,
            field_type="idempotency_key",
            raw_value=str(idempotency_key) if idempotency_key else None,
        )
        ext_hash = self._compute_index_hash(
            cycle_id=target_cycle,
            field_type="external_record_id",
            raw_value=str(ext_record_key) if ext_record_key else None,
        )

        rec = HealthMeasurement(
            session_id=m.session_id,
            cycle_id=target_cycle,
            pulse=m.pulse,
            systolic=m.systolic,
            diastolic=m.diastolic,
            spo2=m.spo2,
            source=src_str,
            is_simulated=sim_flag,
            is_historical=hist_flag,
            measured_at=norm_measured_at,
            ingested_at=now_ingested,
            phase=m.phase,
            note=m.note,
            raw_metadata=merged_metadata,
            idempotency_key_hash=idem_hash,
            external_record_hash=ext_hash,
        )
        try:
            self.db.add(rec)
            self.db.commit()
            self.db.refresh(rec)
            return rec, True
        except Exception:
            self.db.rollback()
            raise

    def _soft_delete_external_ids_in_tx(
        self,
        *,
        cycle_id: str,
        record_ids: List[str],
        non_historical_only: bool = True,
        exclude_idempotency_keys: Optional[set[str]] = None,
    ) -> int:
        """
        Internal transactional helper: marks matching active rows `is_deleted = True`
        WITHOUT committing, so callers can combine deletions/replacements + new inserts
        atomically in one DB commit/rollback.
        """
        clean_ids = [str(rid).strip() for rid in record_ids if rid is not None and str(rid).strip()]
        if not clean_ids:
            return 0

        all_candidates: List[str] = []
        seen_candidates: set[str] = set()
        for rid in clean_ids:
            for cand in self._compute_index_candidates(
                cycle_id=cycle_id,
                field_type="external_record_id",
                raw_value=rid,
            ):
                if cand not in seen_candidates:
                    seen_candidates.add(cand)
                    all_candidates.append(cand)
        if not all_candidates:
            return 0

        filters: List[Any] = [
            HealthMeasurement.cycle_id == cycle_id,
            or_(
                HealthMeasurement.is_deleted.is_(None),
                HealthMeasurement.is_deleted.is_(False),
            ),
            HealthMeasurement.external_record_hash.in_(all_candidates),
        ]
        if non_historical_only:
            filters.append(HealthMeasurement.is_historical.is_(False))

        rows = list(self.db.execute(select(HealthMeasurement).where(*filters)).scalars().all())
        if not rows:
            return 0

        clean_set = set(clean_ids)
        excluded_idem = exclude_idempotency_keys or set()
        deleted_count = 0
        for row in rows:
            meta = row.raw_metadata if isinstance(row.raw_metadata, dict) else {}
            row_idem = str(meta.get("idempotency_key") or "").strip()
            if row_idem and row_idem in excluded_idem:
                continue
            row_ext = str(meta.get("hc_record_id") or meta.get("external_record_id") or "").strip()
            if not row_ext or row_ext in clean_set:
                row.is_deleted = True
                deleted_count += 1
        return deleted_count

    def ingest_batch(
        self,
        measurements: List[HealthMeasurementCreate],
        cycle_id: str,
        default_session_id: Optional[str] = None,
        as_historical: Optional[bool] = None,
    ) -> Tuple[List[HealthMeasurement], List[bool]]:
        """
        Atomically ingests a batch of measurements with cycle isolation, deduplication,
        historical consistency checks, and rollback on failure.
        Returns (records, is_new_flags).
        """
        records, is_new_flags, _, _ = self.ingest_batch_with_reconcile(
            measurements=measurements,
            cycle_id=cycle_id,
            default_session_id=default_session_id,
            as_historical=as_historical,
        )
        return records, is_new_flags

    def ingest_batch_with_reconcile(
        self,
        measurements: List[HealthMeasurementCreate],
        cycle_id: str,
        default_session_id: Optional[str] = None,
        as_historical: Optional[bool] = None,
        deleted_record_ids: Optional[List[str]] = None,
        replace_existing_external_ids: bool = False,
    ) -> Tuple[List[HealthMeasurement], List[bool], int, int]:
        """
        HR-04 Phase 3 atomic batch ingestion + optional tombstone deletions & atomic
        external_record_id replacement in ONE SQLAlchemy transaction.
        Returns (records, is_new_flags, soft_deleted_count, replaced_count).
        """
        # Validate cycle isolation and envelope historical consistency before beginning transaction
        for idx, m in enumerate(measurements):
            if m.cycle_id is not None and m.cycle_id != cycle_id:
                raise ValueError(
                    f"Batch item at index {idx} has cycle_id '{m.cycle_id}' "
                    f"which conflicts with batch cycle_id '{cycle_id}'."
                )
            if (
                as_historical is not None
                and m.is_historical is not None
                and m.is_historical != as_historical
            ):
                raise ValueError(
                    f"Batch item at index {idx} specifies is_historical={m.is_historical} "
                    f"which conflicts with batch envelope as_historical={as_historical}."
                )

        records: List[Optional[HealthMeasurement]] = []
        is_new_flags: List[bool] = []
        batch_seen_keys: set = set()
        batch_seen_idempotency: Dict[str, Tuple[Any, ...]] = {}
        batch_key_to_slot: Dict[Tuple[Any, ...], int] = {}
        batch_idem_to_slot: Dict[str, int] = {}
        batch_dup_slot_links: List[Tuple[int, int]] = []  # (dup_slot, canonical_slot)
        # Keep lightweight list of accepted batch items for intra-batch +-2s cross-pipeline dedup
        batch_cross_items: List[Tuple[int, str, str, Optional[int], Optional[int], Optional[int], Optional[int], bool, bool, datetime, Optional[str]]] = []
        now_ingested = datetime.now(timezone.utc).replace(tzinfo=None)
        soft_deleted_count = 0
        replaced_count = 0

        incoming_idem_keys: set[str] = set()
        hr_chunk_idem_keys: List[str] = []
        hr_chunk_dts: List[datetime] = []
        chunk_tables_ready = self._has_chunk_tables()
        has_chunk_eligible_items = False

        for m in measurements:
            if isinstance(m.raw_metadata, dict):
                ik = str(m.raw_metadata.get("idempotency_key") or "").strip()
                if ik:
                    incoming_idem_keys.add(ik)
            if chunk_tables_ready:
                hist_f = (
                    as_historical
                    if as_historical is not None
                    else (m.is_historical if m.is_historical is not None else False)
                )
                src_s = m.source.value if hasattr(m.source, "value") else str(m.source)
                sim_f = True if (m.is_simulated or src_s in ("test_chip", "simulated")) else False
                prep_meta = self._prepare_raw_metadata(m)
                if self._is_chunk_eligible_hr(
                    source=src_s,
                    pulse=m.pulse,
                    systolic=m.systolic,
                    diastolic=m.diastolic,
                    spo2=m.spo2,
                    is_historical=hist_f,
                    is_simulated=sim_f,
                    raw_metadata=prep_meta,
                ):
                    has_chunk_eligible_items = True
                    hr_chunk_dts.append(self._normalize_dt(m.measured_at))
                    if isinstance(prep_meta, dict):
                        cik = prep_meta.get("idempotency_key")
                        if isinstance(cik, str) and cik.strip():
                            hr_chunk_idem_keys.append(cik.strip())

        chunk_by_idem: Dict[str, Tuple[HealthMeasurement, str]] = {}
        chunk_by_exact: Dict[Tuple[datetime, str, int], HealthMeasurement] = {}
        chunk_by_sec: Dict[int, List[Tuple[datetime, HealthMeasurement, Optional[str]]]] = {}
        legacy_by_idem: Dict[str, HealthMeasurement] = {}
        legacy_by_exact: Dict[Tuple[datetime, str, int], HealthMeasurement] = {}
        legacy_by_sec: Dict[int, List[Tuple[datetime, HealthMeasurement, Optional[str]]]] = {}
        pending_chunks_by_session: Dict[Optional[str], List[Tuple[int, HrChunkSampleInput]]] = {}
        # Track whether legacy table has any pre-0009 unhashed rows for this cycle (rare)
        has_unhashed_legacy_rows = False

        try:
            if deleted_record_ids:
                soft_deleted_count += self._soft_delete_external_ids_in_tx(
                    cycle_id=cycle_id,
                    record_ids=deleted_record_ids,
                    non_historical_only=True,
                    exclude_idempotency_keys=incoming_idem_keys,
                )
                if soft_deleted_count > 0:
                    self.db.flush()

            if has_chunk_eligible_items:
                min_hr_dt = min(hr_chunk_dts) if hr_chunk_dts else None
                max_hr_dt = max(hr_chunk_dts) if hr_chunk_dts else None
                chunk_by_idem, chunk_by_exact, chunk_by_sec = self._prefetch_chunk_dedup_cache(
                    cycle_id=cycle_id,
                    idem_keys=hr_chunk_idem_keys,
                    min_dt=min_hr_dt,
                    max_dt=max_hr_dt,
                )
                legacy_by_idem, legacy_by_exact, legacy_by_sec = self._prefetch_legacy_hr_window_cache(
                    cycle_id=cycle_id,
                    idem_keys=hr_chunk_idem_keys,
                    min_dt=min_hr_dt,
                    max_dt=max_hr_dt,
                )
                if hr_chunk_idem_keys:
                    unhashed_probe = self.db.execute(
                        select(HealthMeasurement.id)
                        .where(
                            HealthMeasurement.cycle_id == cycle_id,
                            or_(
                                HealthMeasurement.is_deleted.is_(None),
                                HealthMeasurement.is_deleted.is_(False),
                            ),
                            HealthMeasurement.idempotency_key_hash.is_(None),
                        )
                        .limit(1)
                    ).first()
                    has_unhashed_legacy_rows = unhashed_probe is not None

            for m in measurements:
                target_cycle = cycle_id
                target_session = m.session_id or default_session_id
                hist_flag = (
                    as_historical
                    if as_historical is not None
                    else (m.is_historical if m.is_historical is not None else False)
                )
                src_str = m.source.value if hasattr(m.source, "value") else str(m.source)
                sim_flag = True if (m.is_simulated or src_str in ("test_chip", "simulated")) else False
                norm_dt = self._normalize_dt(m.measured_at)

                merged_metadata = self._prepare_raw_metadata(m)
                raw_ik = (
                    merged_metadata.get("idempotency_key")
                    if merged_metadata and isinstance(merged_metadata, dict)
                    else None
                )
                idempotency_key = (
                    raw_ik.strip() if isinstance(raw_ik, str) and raw_ik.strip() else None
                )
                wellness_sig = self._standalone_wellness_signature(
                    m.pulse, m.systolic, m.diastolic, m.spo2, merged_metadata
                )

                dedup_key = (
                    target_cycle,
                    norm_dt,
                    src_str,
                    m.pulse,
                    m.systolic,
                    m.diastolic,
                    m.spo2,
                    hist_flag,
                    sim_flag,
                    wellness_sig,
                )

                # Check intra-batch idempotency key conflict
                if idempotency_key:
                    if idempotency_key in batch_seen_idempotency:
                        prev_norm_tuple = batch_seen_idempotency[idempotency_key]
                        if prev_norm_tuple != dedup_key:
                            raise IdempotencyKeyConflictError(
                                f"Batch contains conflicting items for idempotency key '{idempotency_key}'."
                            )
                    else:
                        batch_seen_idempotency[idempotency_key] = dedup_key

                is_chunk_item = chunk_tables_ready and self._is_chunk_eligible_hr(
                    source=src_str,
                    pulse=m.pulse,
                    systolic=m.systolic,
                    diastolic=m.diastolic,
                    spo2=m.spo2,
                    is_historical=hist_flag,
                    is_simulated=sim_flag,
                    raw_metadata=merged_metadata,
                )

                # Fast O(1) prefetched DB dedup for operational watch HR items
                if is_chunk_item:
                    existing: Optional[HealthMeasurement] = None
                    if idempotency_key:
                        if idempotency_key in chunk_by_idem:
                            cand, ch_uuid = chunk_by_idem[idempotency_key]
                            cand_dt = self._normalize_dt(cand.measured_at)
                            if (
                                cand.cycle_id == target_cycle
                                and cand_dt == norm_dt
                                and cand.source == src_str
                                and cand.pulse == m.pulse
                                and cand.systolic is None
                                and cand.diastolic is None
                                and cand.spo2 is None
                                and not bool(cand.is_historical)
                                and not bool(cand.is_simulated)
                            ):
                                existing = cand
                            else:
                                raise IdempotencyKeyConflictError(
                                    f"Idempotency key '{idempotency_key}' conflicts with existing chunked record "
                                    f"(id={cand.id}, chunk_uuid={ch_uuid})."
                                )
                        elif idempotency_key in legacy_by_idem:
                            cand = legacy_by_idem[idempotency_key]
                            cand_dt = self._normalize_dt(cand.measured_at)
                            cand_ws = self._standalone_wellness_signature(
                                cand.pulse, cand.systolic, cand.diastolic, cand.spo2, cand.raw_metadata
                            )
                            if (
                                cand.cycle_id == target_cycle
                                and cand_dt == norm_dt
                                and cand.source == src_str
                                and cand.pulse == m.pulse
                                and cand.systolic == m.systolic
                                and cand.diastolic == m.diastolic
                                and cand.spo2 == m.spo2
                                and bool(cand.is_historical) == hist_flag
                                and bool(cand.is_simulated) == sim_flag
                                and cand_ws == wellness_sig
                            ):
                                existing = cand
                            else:
                                raise IdempotencyKeyConflictError(
                                    f"Idempotency key '{idempotency_key}' conflicts with existing legacy record (id={cand.id})."
                                )
                        elif has_unhashed_legacy_rows:
                            existing = self.find_duplicate(
                                cycle_id=target_cycle,
                                measured_at=m.measured_at,
                                source=src_str,
                                pulse=m.pulse,
                                systolic=m.systolic,
                                diastolic=m.diastolic,
                                spo2=m.spo2,
                                is_historical=hist_flag,
                                is_simulated=sim_flag,
                                idempotency_key=idempotency_key,
                                raw_metadata=merged_metadata,
                            )

                    if existing is None:
                        ek = (norm_dt, src_str, int(m.pulse))  # type: ignore[arg-type]
                        existing = chunk_by_exact.get(ek) or legacy_by_exact.get(ek)

                    if existing is None:
                        incoming_origin = self._classify_watch_transport_origin(merged_metadata)
                        if incoming_origin is not None:
                            sec_b = int((norm_dt - datetime(1970, 1, 1)).total_seconds())
                            for sb in range(sec_b - 2, sec_b + 3):
                                for bucket in (chunk_by_sec.get(sb, ()), legacy_by_sec.get(sb, ())):
                                    for c_dt, c_rec, c_orig in bucket:
                                        if (
                                            c_rec.pulse == m.pulse
                                            and c_orig is not None
                                            and c_orig != incoming_origin
                                            and abs((c_dt - norm_dt).total_seconds()) <= 2.0
                                        ):
                                            existing = c_rec
                                            break
                                    if existing is not None:
                                        break
                                if existing is not None:
                                    break
                else:
                    # Standard DB dedup (checks both legacy health_measurements & telemetry_hr_chunks)
                    existing = self.find_duplicate(
                        cycle_id=target_cycle,
                        measured_at=m.measured_at,
                        source=src_str,
                        pulse=m.pulse,
                        systolic=m.systolic,
                        diastolic=m.diastolic,
                        spo2=m.spo2,
                        is_historical=hist_flag,
                        is_simulated=sim_flag,
                        idempotency_key=idempotency_key,
                        raw_metadata=merged_metadata,
                    )

                if existing is not None:
                    records.append(existing)
                    is_new_flags.append(False)
                    continue

                # Intra-batch 3-way cross-pipeline +-2s watch dedup (Sensor SDK / Data SDK / Health Connect)
                incoming_origin = self._classify_watch_transport_origin(merged_metadata)
                intra_cross_slot: Optional[int] = None
                if incoming_origin is not None and (m.pulse is not None or m.spo2 is not None):
                    for (
                        prev_slot,
                        p_cyc,
                        p_src,
                        p_pulse,
                        p_sys,
                        p_dia,
                        p_spo2,
                        p_hist,
                        p_sim,
                        p_dt,
                        p_orig,
                    ) in batch_cross_items:
                        if (
                            p_cyc == target_cycle
                            and p_src == src_str
                            and p_pulse == m.pulse
                            and p_sys == m.systolic
                            and p_dia == m.diastolic
                            and p_spo2 == m.spo2
                            and p_hist == hist_flag
                            and p_sim == sim_flag
                            and p_orig is not None
                            and p_orig != incoming_origin
                            and abs((p_dt - norm_dt).total_seconds()) <= 2.0
                        ):
                            intra_cross_slot = prev_slot
                            break

                cur_slot = len(records)
                if intra_cross_slot is not None:
                    records.append(records[intra_cross_slot])
                    is_new_flags.append(False)
                    if records[intra_cross_slot] is None:
                        batch_dup_slot_links.append((cur_slot, intra_cross_slot))
                elif dedup_key in batch_seen_keys or (idempotency_key and idempotency_key in batch_idem_to_slot):
                    canon_slot = (
                        batch_idem_to_slot[idempotency_key]
                        if (idempotency_key and idempotency_key in batch_idem_to_slot)
                        else batch_key_to_slot[dedup_key]
                    )
                    records.append(records[canon_slot])
                    is_new_flags.append(False)
                    if records[canon_slot] is None:
                        batch_dup_slot_links.append((cur_slot, canon_slot))
                elif is_chunk_item:
                    batch_seen_keys.add(dedup_key)
                    batch_key_to_slot[dedup_key] = cur_slot
                    if idempotency_key:
                        batch_idem_to_slot[idempotency_key] = cur_slot
                    if incoming_origin is not None:
                        batch_cross_items.append(
                            (
                                cur_slot,
                                target_cycle,
                                src_str,
                                m.pulse,
                                m.systolic,
                                m.diastolic,
                                m.spo2,
                                hist_flag,
                                sim_flag,
                                norm_dt,
                                incoming_origin,
                            )
                        )
                    sample = HrChunkSampleInput(
                        measured_at=norm_dt,
                        ingested_at=now_ingested,
                        pulse=int(m.pulse),  # type: ignore[arg-type]
                        source=src_str,
                        phase=m.phase,
                        note=m.note,
                        raw_metadata=merged_metadata,
                        session_id=target_session,
                        is_deleted=False,
                    )
                    pending_chunks_by_session.setdefault(target_session, []).append((cur_slot, sample))
                    records.append(None)  # Filled once chunk.id is assigned on flush
                    is_new_flags.append(True)
                else:
                    batch_seen_keys.add(dedup_key)
                    batch_key_to_slot[dedup_key] = cur_slot
                    if idempotency_key:
                        batch_idem_to_slot[idempotency_key] = cur_slot
                    if incoming_origin is not None and (m.pulse is not None or m.spo2 is not None):
                        batch_cross_items.append(
                            (
                                cur_slot,
                                target_cycle,
                                src_str,
                                m.pulse,
                                m.systolic,
                                m.diastolic,
                                m.spo2,
                                hist_flag,
                                sim_flag,
                                norm_dt,
                                incoming_origin,
                            )
                        )
                    ext_record_key = (
                        (merged_metadata.get("hc_record_id") or merged_metadata.get("external_record_id"))
                        if isinstance(merged_metadata, dict)
                        else None
                    )
                    item_wants_replace = bool(
                        replace_existing_external_ids
                        or (
                            isinstance(merged_metadata, dict)
                            and merged_metadata.get("replace_by_external_record_id") is True
                        )
                    )
                    if item_wants_replace and not hist_flag and ext_record_key:
                        exclude_set = {str(idempotency_key).strip()} if idempotency_key else set()
                        superseded = self._soft_delete_external_ids_in_tx(
                            cycle_id=target_cycle,
                            record_ids=[str(ext_record_key)],
                            non_historical_only=True,
                            exclude_idempotency_keys=exclude_set,
                        )
                        if superseded > 0:
                            replaced_count += superseded
                            self.db.flush()

                    idem_hash = self._compute_index_hash(
                        cycle_id=target_cycle,
                        field_type="idempotency_key",
                        raw_value=str(idempotency_key) if idempotency_key else None,
                    )
                    ext_hash = self._compute_index_hash(
                        cycle_id=target_cycle,
                        field_type="external_record_id",
                        raw_value=str(ext_record_key) if ext_record_key else None,
                    )
                    rec = HealthMeasurement(
                        session_id=target_session,
                        cycle_id=target_cycle,
                        pulse=m.pulse,
                        systolic=m.systolic,
                        diastolic=m.diastolic,
                        spo2=m.spo2,
                        source=src_str,
                        is_simulated=sim_flag,
                        is_historical=hist_flag,
                        measured_at=norm_dt,
                        ingested_at=now_ingested,
                        phase=m.phase,
                        note=m.note,
                        raw_metadata=merged_metadata,
                        idempotency_key_hash=idem_hash,
                        external_record_hash=ext_hash,
                    )
                    self.db.add(rec)
                    records.append(rec)
                    is_new_flags.append(True)

            # Persist all pending compact HR chunks atomically in the SAME transaction
            if pending_chunks_by_session:
                patient_id = self._resolve_cycle_patient_id(cycle_id)
                for sess_id, slot_samples in pending_chunks_by_session.items():
                    samples_list = [s for _, s in slot_samples]
                    _chunk, reconstructed = self._persist_hr_chunk_in_tx(
                        cycle_id=cycle_id,
                        patient_id=patient_id,
                        session_id=sess_id,
                        samples=samples_list,
                    )
                    for (slot_idx, _), rec_obj in zip(slot_samples, reconstructed):
                        records[slot_idx] = rec_obj
                for dup_slot, canon_slot in batch_dup_slot_links:
                    records[dup_slot] = records[canon_slot]

            self.db.commit()
            final_records: List[HealthMeasurement] = []
            for r in records:
                assert r is not None
                if sa_inspect(r).persistent:
                    self.db.refresh(r)
                final_records.append(r)
            return final_records, is_new_flags, soft_deleted_count, replaced_count
        except Exception:
            self.db.rollback()
            raise

    def create(
        self,
        measured_at: datetime,
        source: str,
        pulse: Optional[int] = None,
        systolic: Optional[int] = None,
        diastolic: Optional[int] = None,
        spo2: Optional[int] = None,
        session_id: Optional[str] = None,
        cycle_id: Optional[str] = None,
        is_simulated: bool = False,
        is_historical: bool = False,
        ingested_at: Optional[datetime] = None,
        phase: str = "standby",
        note: str = "",
        raw_metadata: Optional[Dict[str, Any]] = None,
    ) -> HealthMeasurement:
        now_ingested = ingested_at or datetime.now(timezone.utc)
        measurement = HealthMeasurement(
            session_id=session_id,
            cycle_id=cycle_id,
            pulse=pulse,
            systolic=systolic,
            diastolic=diastolic,
            spo2=spo2,
            source=source,
            is_simulated=is_simulated,
            is_historical=is_historical,
            measured_at=self._normalize_dt(measured_at),
            ingested_at=self._normalize_dt(now_ingested),
            phase=phase,
            note=note,
            raw_metadata=raw_metadata,
        )
        self.db.add(measurement)
        self.db.commit()
        self.db.refresh(measurement)
        return measurement

    def create_batch(
        self,
        measurements: List[Dict[str, Any]],
        default_cycle_id: Optional[str] = None,
        default_session_id: Optional[str] = None,
    ) -> List[HealthMeasurement]:
        created_records: List[HealthMeasurement] = []
        now_utc = datetime.now(timezone.utc)

        try:
            for m_data in measurements:
                raw_measured = m_data.get("measured_at", now_utc)
                raw_ingested = m_data.get("ingested_at", now_utc)
                rec = HealthMeasurement(
                    session_id=m_data.get("session_id", default_session_id),
                    cycle_id=m_data.get("cycle_id", default_cycle_id),
                    pulse=m_data.get("pulse"),
                    systolic=m_data.get("systolic"),
                    diastolic=m_data.get("diastolic"),
                    spo2=m_data.get("spo2"),
                    source=m_data.get("source", "unknown"),
                    is_simulated=m_data.get("is_simulated", False),
                    is_historical=m_data.get("is_historical", False),
                    measured_at=self._normalize_dt(raw_measured),
                    ingested_at=self._normalize_dt(raw_ingested),
                    phase=m_data.get("phase", "historical"),
                    note=m_data.get("note", ""),
                    raw_metadata=m_data.get("raw_metadata"),
                )
                self.db.add(rec)
                created_records.append(rec)

            self.db.commit()
            return created_records
        except Exception:
            self.db.rollback()
            raise

    def list_by_session(self, session_id: str, *, include_deleted: bool = False) -> List[HealthMeasurement]:
        filters: List[Any] = [HealthMeasurement.session_id == session_id]
        if not include_deleted:
            filters.append(
                or_(
                    HealthMeasurement.is_deleted.is_(None),
                    HealthMeasurement.is_deleted.is_(False),
                )
            )
        records = list(self.db.execute(
            select(HealthMeasurement)
            .where(*filters)
            .order_by(HealthMeasurement.measured_at.asc(), HealthMeasurement.id.asc())
        ).scalars().all())

        # HR-05 Phase 2: Transparently merge operational HR chunks belonging to this session
        if self._has_chunk_tables():
            chunk_stmt = (
                select(TelemetryHrChunk)
                .where(TelemetryHrChunk.session_id == session_id)
                .order_by(TelemetryHrChunk.start_measured_at.asc(), TelemetryHrChunk.id.asc())
            )
            for ch in self.db.execute(chunk_stmt).scalars().all():
                for rec in decode_telemetry_hr_chunk(ch):
                    if not include_deleted and bool(rec.is_deleted):
                        continue
                    records.append(rec)

        records.sort(key=lambda r: (self._normalize_dt(r.measured_at), r.id or 0))
        return records

    def soft_delete_by_external_record_ids(
        self,
        cycle_id: str,
        record_ids: List[str],
        *,
        non_historical_only: bool = True,
        exclude_idempotency_keys: Optional[List[str]] = None,
    ) -> int:
        """
        S3 O(1) indexed soft-deletion of HealthMeasurement rows matching Health Connect
        DeletionChange or UpsertionChange record IDs strictly inside `cycle_id`.
        Optionally preserves newly uploaded replacement rows listed in `exclude_idempotency_keys`.
        """
        clean_ids = [str(rid).strip() for rid in record_ids if rid is not None and str(rid).strip()]
        if not clean_ids:
            return 0

        excluded_idem_set = {
            str(k).strip()
            for k in (exclude_idempotency_keys or [])
            if k is not None and str(k).strip()
        }

        all_candidates: List[str] = []
        seen_candidates: set[str] = set()
        for rid in clean_ids:
            for cand in self._compute_index_candidates(
                cycle_id=cycle_id,
                field_type="external_record_id",
                raw_value=rid,
            ):
                if cand not in seen_candidates:
                    seen_candidates.add(cand)
                    all_candidates.append(cand)

        if not all_candidates:
            return 0

        filters: List[Any] = [
            HealthMeasurement.cycle_id == cycle_id,
            or_(
                HealthMeasurement.is_deleted.is_(None),
                HealthMeasurement.is_deleted.is_(False),
            ),
            HealthMeasurement.external_record_hash.in_(all_candidates),
        ]
        if non_historical_only:
            filters.append(HealthMeasurement.is_historical.is_(False))

        stmt = select(HealthMeasurement).where(*filters)
        rows = list(self.db.execute(stmt).scalars().all())
        if not rows:
            return 0

        clean_set = set(clean_ids)
        deleted_count = 0
        try:
            for row in rows:
                meta = row.raw_metadata if isinstance(row.raw_metadata, dict) else {}
                row_idem = str(meta.get("idempotency_key") or "").strip()
                if row_idem and row_idem in excluded_idem_set:
                    continue
                row_ext = str(meta.get("hc_record_id") or meta.get("external_record_id") or "").strip()
                if not row_ext or row_ext in clean_set:
                    row.is_deleted = True
                    deleted_count += 1
            if deleted_count > 0:
                self.db.commit()
            return deleted_count
        except Exception:
            self.db.rollback()
            raise

    def _list_chunks_by_cycle(
        self,
        *,
        cycle_id: str,
        norm_gte: Optional[datetime],
        norm_lt: Optional[datetime],
        limit: int,
        include_deleted: bool,
    ) -> List[HealthMeasurement]:
        """
        Reads matching `TelemetryHrChunk` records for `cycle_id` within `[norm_gte, norm_lt)`.
        When `limit > 0`, scans chunks in descending `end_measured_at` order and stops as
        soon as `limit` newer samples are guaranteed (avoiding full-cycle decryption).
        """
        if not self._has_chunk_tables():
            return []

        chunk_filters: List[Any] = [TelemetryHrChunk.cycle_id == cycle_id]
        if norm_gte is not None:
            chunk_filters.append(TelemetryHrChunk.end_measured_at >= norm_gte)
        if norm_lt is not None:
            chunk_filters.append(TelemetryHrChunk.start_measured_at < norm_lt)

        def _in_win(dt: datetime) -> bool:
            if norm_gte is not None and dt < norm_gte:
                return False
            if norm_lt is not None and dt >= norm_lt:
                return False
            return True

        if not (limit and limit > 0):
            stmt = (
                select(TelemetryHrChunk)
                .where(*chunk_filters)
                .order_by(TelemetryHrChunk.start_measured_at.asc(), TelemetryHrChunk.id.asc())
            )
            out: List[HealthMeasurement] = []
            for ch in self.db.execute(stmt).scalars().all():
                for rec in decode_telemetry_hr_chunk(ch):
                    if not include_deleted and bool(rec.is_deleted):
                        continue
                    rec_dt = self._normalize_dt(rec.measured_at)
                    if _in_win(rec_dt):
                        out.append(rec)
            return out

        # Bounded descending scan for `limit > 0`
        batch_chunks = 16
        offset = 0
        top_matched: List[Tuple[datetime, int, HealthMeasurement]] = []
        cutoff_dt: Optional[datetime] = None
        done = False
        while not done:
            stmt = (
                select(TelemetryHrChunk)
                .where(*chunk_filters)
                .order_by(TelemetryHrChunk.end_measured_at.desc(), TelemetryHrChunk.id.desc())
                .offset(offset)
                .limit(batch_chunks)
            )
            chunks = list(self.db.execute(stmt).scalars().all())
            if not chunks:
                break

            for ch in chunks:
                ch_end = self._normalize_dt(ch.end_measured_at)
                # Because chunks are ordered by end_measured_at DESC, once a chunk's
                # end_measured_at is strictly earlier than the limit-th newest sample
                # already collected, no subsequent chunk can enter the top-`limit` set.
                if cutoff_dt is not None and ch_end < cutoff_dt:
                    done = True
                    break

                for rec in decode_telemetry_hr_chunk(ch):
                    if not include_deleted and bool(rec.is_deleted):
                        continue
                    rec_dt = self._normalize_dt(rec.measured_at)
                    if _in_win(rec_dt):
                        top_matched.append((rec_dt, rec.id or 0, rec))

                if len(top_matched) >= limit:
                    top_matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
                    top_matched = top_matched[:limit]
                    cutoff_dt = top_matched[limit - 1][0]

            if len(chunks) < batch_chunks:
                break

            offset += batch_chunks

        top_matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
        top_slice = top_matched[:limit]
        top_slice.reverse()
        return [item[2] for item in top_slice]

    def _merge_legacy_and_chunk_records(
        self,
        legacy_records: List[HealthMeasurement],
        chunk_records: List[HealthMeasurement],
        *,
        limit: int,
    ) -> List[HealthMeasurement]:
        if not chunk_records:
            return legacy_records
        if not legacy_records:
            return chunk_records
        merged = list(legacy_records) + list(chunk_records)
        merged.sort(key=lambda r: (self._normalize_dt(r.measured_at), r.id or 0))
        if limit and limit > 0 and len(merged) > limit:
            return merged[-limit:]
        return merged

    def list_by_cycle(
        self,
        cycle_id: str,
        is_historical: Optional[bool] = None,
        is_simulated: Optional[bool] = None,
        limit: int = 1000,
        measured_at_gte: Optional[datetime] = None,
        measured_at_lt: Optional[datetime] = None,
        include_deleted: bool = False,
    ) -> List[HealthMeasurement]:
        """
        Retrieves measurements for a cycle within optional [measured_at_gte, measured_at_lt)
        window bounds and limit, strictly returning them in chronological UTC (measured_at asc, id asc) order.
        Transparently merges legacy `health_measurements` rows and compact `telemetry_hr_chunks`
        without duplicating records.
        """
        norm_gte = self._normalize_dt(measured_at_gte) if measured_at_gte is not None else None
        norm_lt = self._normalize_dt(measured_at_lt) if measured_at_lt is not None else None
        if norm_gte is not None and norm_lt is not None and norm_gte >= norm_lt:
            return []

        should_read_chunks = (
            self._has_chunk_tables()
            and is_historical is not True
            and is_simulated is not True
        )
        chunk_records = (
            self._list_chunks_by_cycle(
                cycle_id=cycle_id,
                norm_gte=norm_gte,
                norm_lt=norm_lt,
                limit=limit,
                include_deleted=include_deleted,
            )
            if should_read_chunks
            else []
        )

        base_filters: List[Any] = [HealthMeasurement.cycle_id == cycle_id]
        if not include_deleted:
            base_filters.append(
                or_(
                    HealthMeasurement.is_deleted.is_(None),
                    HealthMeasurement.is_deleted.is_(False),
                )
            )
        if is_historical is not None:
            base_filters.append(HealthMeasurement.is_historical == is_historical)
        if is_simulated is not None:
            if is_simulated is False:
                base_filters.append(HealthMeasurement.is_simulated.is_(False))
                base_filters.append(~HealthMeasurement.source.in_(["test_chip", "simulated"]))
            else:
                base_filters.append(
                    (HealthMeasurement.is_simulated.is_(True))
                    | (HealthMeasurement.source.in_(["test_chip", "simulated"]))
                )

        if not self._is_sqlite():
            stmt = select(HealthMeasurement).where(*base_filters)
            if norm_gte is not None:
                stmt = stmt.where(HealthMeasurement.measured_at >= norm_gte)
            if norm_lt is not None:
                stmt = stmt.where(HealthMeasurement.measured_at < norm_lt)

            if limit and limit > 0:
                stmt = stmt.order_by(
                    HealthMeasurement.measured_at.desc(),
                    HealthMeasurement.id.desc(),
                ).limit(limit)
                records = list(self.db.execute(stmt).scalars().all())
                records.reverse()
                return self._merge_legacy_and_chunk_records(records, chunk_records, limit=limit)

            stmt = stmt.order_by(
                HealthMeasurement.measured_at.asc(),
                HealthMeasurement.id.asc(),
            )
            legacy_all = list(self.db.execute(stmt).scalars().all())
            return self._merge_legacy_and_chunk_records(legacy_all, chunk_records, limit=limit)

        # SQLite format-agnostic UTC filtering & ordering
        jd_col = func.julianday(HealthMeasurement.measured_at)
        sqlite_filters = list(base_filters)
        if norm_gte is not None:
            coarse_gte_str = (norm_gte - self._SQLITE_COARSE_MARGIN).strftime("%Y-%m-%d %H:%M:%S.%f")
            sqlite_filters.append(
                or_(jd_col.is_(None), jd_col >= func.julianday(coarse_gte_str))
            )
        if norm_lt is not None:
            coarse_lt_str = (norm_lt + self._SQLITE_COARSE_MARGIN).strftime("%Y-%m-%d %H:%M:%S.%f")
            sqlite_filters.append(
                or_(jd_col.is_(None), jd_col <= func.julianday(coarse_lt_str))
            )

        def _in_exact_window(rec_dt: datetime) -> bool:
            if norm_gte is not None and rec_dt < norm_gte:
                return False
            if norm_lt is not None and rec_dt >= norm_lt:
                return False
            return True

        if not (limit and limit > 0):
            stmt = select(HealthMeasurement).where(*sqlite_filters)
            candidates = list(self.db.execute(stmt).scalars().all())
            matched_all: List[Tuple[datetime, int, HealthMeasurement]] = []
            for rec in candidates:
                rec_dt = self._normalize_dt(rec.measured_at)
                if _in_exact_window(rec_dt):
                    matched_all.append((rec_dt, rec.id or 0, rec))
            matched_all.sort(key=lambda item: (item[0], item[1]))
            legacy_list = [item[2] for item in matched_all]
            return self._merge_legacy_and_chunk_records(legacy_list, chunk_records, limit=limit)

        # Bounded chunked descending scan for limit > 0 (O(limit) retained memory).
        # NULL-julianday rows (if any) are placed first so no parseable row is ever missed.
        chunk_size = max(int(limit), 64)
        offset = 0
        top_matched: List[Tuple[datetime, int, HealthMeasurement]] = []

        while True:
            chunk_stmt = (
                select(HealthMeasurement, jd_col)
                .where(*sqlite_filters)
                .order_by(
                    jd_col.is_(None).desc(),
                    jd_col.desc(),
                    HealthMeasurement.id.desc(),
                )
                .offset(offset)
                .limit(chunk_size)
            )
            rows = list(self.db.execute(chunk_stmt).all())
            if not rows:
                break

            chunk_min_valid_jd_dt: Optional[datetime] = None
            for rec, jd_val in rows:
                rec_dt = self._normalize_dt(rec.measured_at)
                if _in_exact_window(rec_dt):
                    top_matched.append((rec_dt, rec.id or 0, rec))
                if jd_val is not None:
                    if chunk_min_valid_jd_dt is None or rec_dt < chunk_min_valid_jd_dt:
                        chunk_min_valid_jd_dt = rec_dt

            if len(top_matched) > limit:
                top_matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
                top_matched = top_matched[:limit]

            if len(rows) < chunk_size:
                break

            if len(top_matched) >= limit and chunk_min_valid_jd_dt is not None:
                top_matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
                cutoff_dt = top_matched[limit - 1][0]
                if chunk_min_valid_jd_dt < cutoff_dt - self._SQLITE_TIE_MARGIN:
                    break

            offset += chunk_size

        top_matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
        top_slice = top_matched[:limit]
        top_slice.reverse()
        legacy_top = [item[2] for item in top_slice]
        return self._merge_legacy_and_chunk_records(legacy_top, chunk_records, limit=limit)

    # ==========================================================================
    # HR-05 PHASE 4A: BOUNDED-MEMORY UNIFIED STREAMING & TARGETED VITAL QUERIES
    # ==========================================================================

    def iter_legacy_batches(
        self,
        cycle_id: str,
        *,
        is_historical: Optional[bool] = None,
        is_simulated: Optional[bool] = None,
        measured_at_gte: Optional[datetime] = None,
        measured_at_lt: Optional[datetime] = None,
        include_deleted: bool = False,
        batch_size: int = 500,
    ):
        """
        Streams legacy `health_measurements` rows for `cycle_id` within optional
        exact UTC `[measured_at_gte, measured_at_lt)` bounds in bounded keyset batches
        ordered by `id ASC`, keeping SQLAlchemy identity-map RAM O(batch_size).
        """
        norm_gte = self._normalize_dt(measured_at_gte) if measured_at_gte is not None else None
        norm_lt = self._normalize_dt(measured_at_lt) if measured_at_lt is not None else None
        if norm_gte is not None and norm_lt is not None and norm_gte >= norm_lt:
            return

        eff_batch = max(16, int(batch_size))
        base_filters: List[Any] = [HealthMeasurement.cycle_id == cycle_id]
        if not include_deleted:
            base_filters.append(
                or_(
                    HealthMeasurement.is_deleted.is_(None),
                    HealthMeasurement.is_deleted.is_(False),
                )
            )
        if is_historical is not None:
            base_filters.append(HealthMeasurement.is_historical == is_historical)
        if is_simulated is not None:
            if is_simulated is False:
                base_filters.append(HealthMeasurement.is_simulated.is_(False))
                base_filters.append(~HealthMeasurement.source.in_(["test_chip", "simulated"]))
            else:
                base_filters.append(
                    (HealthMeasurement.is_simulated.is_(True))
                    | (HealthMeasurement.source.in_(["test_chip", "simulated"]))
                )

        if self._is_sqlite():
            jd_col = func.julianday(HealthMeasurement.measured_at)
            if norm_gte is not None:
                coarse_gte_str = (norm_gte - self._SQLITE_COARSE_MARGIN).strftime("%Y-%m-%d %H:%M:%S.%f")
                base_filters.append(
                    or_(jd_col.is_(None), jd_col >= func.julianday(coarse_gte_str))
                )
            if norm_lt is not None:
                coarse_lt_str = (norm_lt + self._SQLITE_COARSE_MARGIN).strftime("%Y-%m-%d %H:%M:%S.%f")
                base_filters.append(
                    or_(jd_col.is_(None), jd_col <= func.julianday(coarse_lt_str))
                )
        else:
            if norm_gte is not None:
                base_filters.append(HealthMeasurement.measured_at >= norm_gte)
            if norm_lt is not None:
                base_filters.append(HealthMeasurement.measured_at < norm_lt)

        last_id = 0
        while True:
            stmt = (
                select(HealthMeasurement)
                .where(*base_filters, HealthMeasurement.id > last_id)
                .order_by(HealthMeasurement.id.asc())
                .limit(eff_batch)
            )
            rows = list(self.db.execute(stmt).scalars().all())
            if not rows:
                break
            last_id = int(rows[-1].id or 0)

            matched: List[HealthMeasurement] = []
            for rec in rows:
                rec_dt = self._normalize_dt(rec.measured_at)
                if norm_gte is not None and rec_dt < norm_gte:
                    continue
                if norm_lt is not None and rec_dt >= norm_lt:
                    continue
                matched.append(rec)

            if matched:
                yield matched

            # Release unmodified ORM objects from session identity map to bound RAM
            for rec in rows:
                if rec not in self.db.dirty and rec not in self.db.new and rec not in self.db.deleted:
                    try:
                        self.db.expunge(rec)
                    except Exception:
                        pass

            if len(rows) < eff_batch:
                break

    def iter_hr_chunks(
        self,
        cycle_id: str,
        *,
        expected_patient_id: Optional[str] = None,
        measured_at_gte: Optional[datetime] = None,
        measured_at_lt: Optional[datetime] = None,
        include_deleted: bool = False,
        chunk_batch_size: int = 16,
    ):
        """
        Streams compact `telemetry_hr_chunks` overlapping `[measured_at_gte, measured_at_lt)`
        in bounded SQL batches, decoding ONE chunk at a time (preserving CODEC_VERSION_V1
        lossless fidelity) and enforcing strict cycle/patient isolation.
        Yields `(chunk_meta_dict, decoded_samples_in_window)`.
        """
        if not self._has_chunk_tables():
            return

        norm_gte = self._normalize_dt(measured_at_gte) if measured_at_gte is not None else None
        norm_lt = self._normalize_dt(measured_at_lt) if measured_at_lt is not None else None
        if norm_gte is not None and norm_lt is not None and norm_gte >= norm_lt:
            return

        eff_batch = max(1, int(chunk_batch_size))
        filters: List[Any] = [TelemetryHrChunk.cycle_id == cycle_id]
        if expected_patient_id is not None and expected_patient_id.strip():
            filters.append(
                or_(
                    TelemetryHrChunk.patient_id.is_(None),
                    TelemetryHrChunk.patient_id == expected_patient_id.strip(),
                )
            )
        if norm_gte is not None:
            filters.append(TelemetryHrChunk.end_measured_at >= norm_gte - self._SQLITE_COARSE_MARGIN)
        if norm_lt is not None:
            filters.append(TelemetryHrChunk.start_measured_at <= norm_lt + self._SQLITE_COARSE_MARGIN)

        last_start: Optional[datetime] = None
        last_id: int = 0
        while True:
            page_filters = list(filters)
            if last_start is not None:
                page_filters.append(
                    or_(
                        TelemetryHrChunk.start_measured_at > last_start,
                        (TelemetryHrChunk.start_measured_at == last_start) & (TelemetryHrChunk.id > last_id),
                    )
                )
            stmt = (
                select(TelemetryHrChunk)
                .where(*page_filters)
                .order_by(TelemetryHrChunk.start_measured_at.asc(), TelemetryHrChunk.id.asc())
                .limit(eff_batch)
            )
            chunks = list(self.db.execute(stmt).scalars().all())
            if not chunks:
                break
            last_start = chunks[-1].start_measured_at
            last_id = int(chunks[-1].id or 0)

            for ch in chunks:
                if ch.cycle_id != cycle_id:
                    continue
                if (
                    expected_patient_id is not None
                    and expected_patient_id.strip()
                    and ch.patient_id
                    and ch.patient_id != expected_patient_id.strip()
                ):
                    continue
                decoded = decode_telemetry_hr_chunk(ch)
                in_win: List[HealthMeasurement] = []
                for rec in decoded:
                    if not include_deleted and bool(rec.is_deleted):
                        continue
                    rec_dt = self._normalize_dt(rec.measured_at)
                    if norm_gte is not None and rec_dt < norm_gte:
                        continue
                    if norm_lt is not None and rec_dt >= norm_lt:
                        continue
                    in_win.append(rec)
                chunk_meta = {
                    "chunk_id": ch.id,
                    "chunk_uuid": ch.chunk_uuid,
                    "cycle_id": ch.cycle_id,
                    "patient_id": ch.patient_id,
                    "source": ch.source,
                    "start_measured_at": self._normalize_dt(ch.start_measured_at),
                    "end_measured_at": self._normalize_dt(ch.end_measured_at),
                    "sample_count": int(ch.sample_count or 0),
                }
                if in_win:
                    yield chunk_meta, in_win

                if ch not in self.db.dirty and ch not in self.db.new and ch not in self.db.deleted:
                    try:
                        self.db.expunge(ch)
                    except Exception:
                        pass

            if len(chunks) < eff_batch:
                break

    def iter_hr_chunks_columnar(
        self,
        cycle_id: str,
        *,
        expected_patient_id: Optional[str] = None,
        measured_at_gte: Optional[datetime] = None,
        measured_at_lt: Optional[datetime] = None,
        chunk_batch_size: int = 16,
    ):
        """
        Zero-ORM columnar streaming over `telemetry_hr_chunks` overlapping
        `[measured_at_gte, measured_at_lt)`. Enforces identical cycle/patient
        isolation, fail-closed AEAD + AAD verification, and bounded keyset paging
        as `iter_hr_chunks`, yielding `(chunk_meta_dict, DecodedHrChunkColumnar)`.
        """
        if not self._has_chunk_tables():
            return

        norm_gte = self._normalize_dt(measured_at_gte) if measured_at_gte is not None else None
        norm_lt = self._normalize_dt(measured_at_lt) if measured_at_lt is not None else None
        if norm_gte is not None and norm_lt is not None and norm_gte >= norm_lt:
            return

        eff_batch = max(1, int(chunk_batch_size))
        filters: List[Any] = [TelemetryHrChunk.cycle_id == cycle_id]
        if expected_patient_id is not None and expected_patient_id.strip():
            filters.append(
                or_(
                    TelemetryHrChunk.patient_id.is_(None),
                    TelemetryHrChunk.patient_id == expected_patient_id.strip(),
                )
            )
        if norm_gte is not None:
            filters.append(TelemetryHrChunk.end_measured_at >= norm_gte - self._SQLITE_COARSE_MARGIN)
        if norm_lt is not None:
            filters.append(TelemetryHrChunk.start_measured_at <= norm_lt + self._SQLITE_COARSE_MARGIN)

        last_start: Optional[datetime] = None
        last_id: int = 0
        while True:
            page_filters = list(filters)
            if last_start is not None:
                page_filters.append(
                    or_(
                        TelemetryHrChunk.start_measured_at > last_start,
                        (TelemetryHrChunk.start_measured_at == last_start) & (TelemetryHrChunk.id > last_id),
                    )
                )
            stmt = (
                select(TelemetryHrChunk)
                .where(*page_filters)
                .order_by(TelemetryHrChunk.start_measured_at.asc(), TelemetryHrChunk.id.asc())
                .limit(eff_batch)
            )
            chunks = list(self.db.execute(stmt).scalars().all())
            if not chunks:
                break
            last_start = chunks[-1].start_measured_at
            last_id = int(chunks[-1].id or 0)

            for ch in chunks:
                if ch.cycle_id != cycle_id:
                    continue
                if (
                    expected_patient_id is not None
                    and expected_patient_id.strip()
                    and ch.patient_id
                    and ch.patient_id != expected_patient_id.strip()
                ):
                    continue
                col_data = decode_telemetry_hr_chunk_columnar(ch)
                chunk_meta = {
                    "chunk_id": ch.id,
                    "chunk_uuid": ch.chunk_uuid,
                    "cycle_id": ch.cycle_id,
                    "patient_id": ch.patient_id,
                    "source": ch.source,
                    "start_measured_at": self._normalize_dt(ch.start_measured_at),
                    "end_measured_at": self._normalize_dt(ch.end_measured_at),
                    "sample_count": int(ch.sample_count or 0),
                }
                yield chunk_meta, col_data

                if ch not in self.db.dirty and ch not in self.db.new and ch not in self.db.deleted:
                    try:
                        self.db.expunge(ch)
                    except Exception:
                        pass

            if len(chunks) < eff_batch:
                break

    def get_latest_vital_metrics(
        self,
        cycle_id: str,
        *,
        is_historical: Optional[bool] = False,
        is_simulated: Optional[bool] = False,
        measured_at_lt: Optional[datetime] = None,
        include_deleted: bool = False,
    ) -> Dict[str, Optional[int]]:
        """
        O(1)-RAM targeted lookup of the latest non-null `(systolic, diastolic, pulse, spo2)`
        strictly belonging to `cycle_id`.
        Unlike `list_by_cycle(..., limit=N)`, operational pulse-only watch HR bursts in
        `telemetry_hr_chunks` or `health_measurements` can NEVER shadow or push out manual
        blood pressure (SYS/DIA) or SpO2 measurements.
        """
        norm_lt = self._normalize_dt(measured_at_lt) if measured_at_lt is not None else None
        base_filters: List[Any] = [HealthMeasurement.cycle_id == cycle_id]
        if not include_deleted:
            base_filters.append(
                or_(
                    HealthMeasurement.is_deleted.is_(None),
                    HealthMeasurement.is_deleted.is_(False),
                )
            )
        if is_historical is not None:
            base_filters.append(HealthMeasurement.is_historical == is_historical)
        if is_simulated is not None:
            if is_simulated is False:
                base_filters.append(HealthMeasurement.is_simulated.is_(False))
                base_filters.append(~HealthMeasurement.source.in_(["test_chip", "simulated"]))
            else:
                base_filters.append(
                    (HealthMeasurement.is_simulated.is_(True))
                    | (HealthMeasurement.source.in_(["test_chip", "simulated"]))
                )

        is_sqlite = self._is_sqlite()
        jd_col = func.julianday(HealthMeasurement.measured_at) if is_sqlite else None
        if is_sqlite:
            if norm_lt is not None:
                coarse_lt_str = (norm_lt + self._SQLITE_COARSE_MARGIN).strftime("%Y-%m-%d %H:%M:%S.%f")
                base_filters.append(
                    or_(jd_col.is_(None), jd_col <= func.julianday(coarse_lt_str))
                )
            order_cols = (
                jd_col.is_(None).desc(),
                jd_col.desc(),
                HealthMeasurement.id.desc(),
            )
        else:
            if norm_lt is not None:
                base_filters.append(HealthMeasurement.measured_at < norm_lt)
            order_cols = (
                HealthMeasurement.measured_at.desc(),
                HealthMeasurement.id.desc(),
            )

        # Bounded descending page scan over `health_measurements` (O(page) RAM).
        # Inspects decrypted ORM attributes in Python because Stage 3.2B.2 encrypted rows
        # store pulse/systolic/diastolic/spo2 inside `encrypted_payload` with NULL SQL columns.
        best_sys: Optional[Tuple[datetime, int, int]] = None
        best_dia: Optional[Tuple[datetime, int, int]] = None
        best_spo2: Optional[Tuple[datetime, int, int]] = None
        best_pulse: Optional[Tuple[datetime, int, int]] = None

        offset = 0
        page = 128
        while True:
            if is_sqlite:
                stmt = (
                    select(HealthMeasurement, jd_col)
                    .where(*base_filters)
                    .order_by(*order_cols)
                    .offset(offset)
                    .limit(page)
                )
                raw_rows = list(self.db.execute(stmt).all())
                if not raw_rows:
                    break
                row_pairs = [(r, jd_val) for r, jd_val in raw_rows]
            else:
                stmt = (
                    select(HealthMeasurement)
                    .where(*base_filters)
                    .order_by(*order_cols)
                    .offset(offset)
                    .limit(page)
                )
                raw_orm = list(self.db.execute(stmt).scalars().all())
                if not raw_orm:
                    break
                row_pairs = [(r, 1.0) for r in raw_orm]

            page_min_valid_jd_dt: Optional[datetime] = None
            for row, jd_val in row_pairs:
                r_dt = self._normalize_dt(row.measured_at)
                if jd_val is not None:
                    if page_min_valid_jd_dt is None or r_dt < page_min_valid_jd_dt:
                        page_min_valid_jd_dt = r_dt
                if norm_lt is not None and r_dt >= norm_lt:
                    continue
                r_id = int(row.id or 0)
                if row.systolic is not None:
                    if best_sys is None or (r_dt, r_id) > (best_sys[0], best_sys[1]):
                        best_sys = (r_dt, r_id, int(row.systolic))
                if row.diastolic is not None:
                    if best_dia is None or (r_dt, r_id) > (best_dia[0], best_dia[1]):
                        best_dia = (r_dt, r_id, int(row.diastolic))
                if row.spo2 is not None:
                    if best_spo2 is None or (r_dt, r_id) > (best_spo2[0], best_spo2[1]):
                        best_spo2 = (r_dt, r_id, int(row.spo2))
                if row.pulse is not None:
                    if best_pulse is None or (r_dt, r_id) > (best_pulse[0], best_pulse[1]):
                        best_pulse = (r_dt, r_id, int(row.pulse))

            # Release unmodified ORM objects after scalar extraction to keep RAM O(page)
            for row, _ in row_pairs:
                if row not in self.db.dirty and row not in self.db.new and row not in self.db.deleted:
                    try:
                        self.db.expunge(row)
                    except Exception:
                        pass

            if len(row_pairs) < page:
                break

            # Early exit once all 4 vital types are found and valid-julianday cursor
            # has safely passed any SQLite tie margin (ignoring NULL-julianday rows).
            if (
                best_sys is not None
                and best_dia is not None
                and best_spo2 is not None
                and best_pulse is not None
                and page_min_valid_jd_dt is not None
            ):
                oldest_best_dt = min(best_sys[0], best_dia[0], best_spo2[0], best_pulse[0])
                if page_min_valid_jd_dt < oldest_best_dt - self._SQLITE_TIE_MARGIN:
                    break

            offset += page

        latest_pulse: Optional[int] = best_pulse[2] if best_pulse is not None else None
        latest_pulse_key = (best_pulse[0], best_pulse[1]) if best_pulse is not None else None

        # Also compare against latest operational watch HR chunk when eligible
        if self._has_chunk_tables() and is_historical is not True and is_simulated is not True:
            chunk_tail = self._list_chunks_by_cycle(
                cycle_id=cycle_id,
                norm_gte=None,
                norm_lt=norm_lt,
                limit=1,
                include_deleted=include_deleted,
            )
            if chunk_tail:
                c_rec = chunk_tail[-1]
                if c_rec.pulse is not None:
                    c_dt = self._normalize_dt(c_rec.measured_at)
                    c_key = (c_dt, int(c_rec.id or 0))
                    if latest_pulse_key is None or c_key > latest_pulse_key:
                        latest_pulse = int(c_rec.pulse)

        return {
            "systolic": best_sys[2] if best_sys is not None else None,
            "diastolic": best_dia[2] if best_dia is not None else None,
            "pulse": latest_pulse,
            "spo2": best_spo2[2] if best_spo2 is not None else None,
        }

    def list_recent_non_hr_only_by_cycle(
        self,
        cycle_id: str,
        *,
        is_historical: Optional[bool] = False,
        is_simulated: Optional[bool] = False,
        limit: int = 60,
        include_deleted: bool = False,
    ) -> List[HealthMeasurement]:
        """
        Returns the latest `limit` clinical measurements in `health_measurements` that carry
        blood pressure, SpO2, clinical notes, or manual/non-watch-HR context, ensuring
        high-frequency operational watch HR streams cannot crowd out BP/SpO2 clinical entries
        in bounded snapshots (e.g., Referral Document).
        Streams in bounded descending pages and evaluates decrypted attributes in Python so
        Stage 3.2B.2 encrypted rows (whose plaintext SQL columns are NULL) are matched identically.
        """
        if limit <= 0:
            return []
        base_filters: List[Any] = [HealthMeasurement.cycle_id == cycle_id]
        if not include_deleted:
            base_filters.append(
                or_(
                    HealthMeasurement.is_deleted.is_(None),
                    HealthMeasurement.is_deleted.is_(False),
                )
            )
        if is_historical is not None:
            base_filters.append(HealthMeasurement.is_historical == is_historical)
        if is_simulated is not None:
            if is_simulated is False:
                base_filters.append(HealthMeasurement.is_simulated.is_(False))
                base_filters.append(~HealthMeasurement.source.in_(["test_chip", "simulated"]))
            else:
                base_filters.append(
                    (HealthMeasurement.is_simulated.is_(True))
                    | (HealthMeasurement.source.in_(["test_chip", "simulated"]))
                )

        is_sqlite = self._is_sqlite()
        jd_col = func.julianday(HealthMeasurement.measured_at) if is_sqlite else None
        if is_sqlite:
            order_cols = (
                jd_col.is_(None).desc(),
                jd_col.desc(),
                HealthMeasurement.id.desc(),
            )
        else:
            order_cols = (
                HealthMeasurement.measured_at.desc(),
                HealthMeasurement.id.desc(),
            )

        collected: List[Tuple[datetime, int, HealthMeasurement]] = []
        offset = 0
        page = max(64, int(limit) * 2)
        while True:
            if is_sqlite:
                stmt = (
                    select(HealthMeasurement, jd_col)
                    .where(*base_filters)
                    .order_by(*order_cols)
                    .offset(offset)
                    .limit(page)
                )
                raw_rows = list(self.db.execute(stmt).all())
                if not raw_rows:
                    break
                row_pairs = [(r, jd_val) for r, jd_val in raw_rows]
            else:
                stmt = (
                    select(HealthMeasurement)
                    .where(*base_filters)
                    .order_by(*order_cols)
                    .offset(offset)
                    .limit(page)
                )
                raw_orm = list(self.db.execute(stmt).scalars().all())
                if not raw_orm:
                    break
                row_pairs = [(r, 1.0) for r in raw_orm]

            page_min_valid_jd_dt: Optional[datetime] = None
            kept_ids: set[int] = set()
            for row, jd_val in row_pairs:
                r_dt = self._normalize_dt(row.measured_at)
                if jd_val is not None:
                    if page_min_valid_jd_dt is None or r_dt < page_min_valid_jd_dt:
                        page_min_valid_jd_dt = r_dt
                is_non_hr_clinical = (
                    row.systolic is not None
                    or row.diastolic is not None
                    or row.spo2 is not None
                    or bool(row.note)
                    or str(row.source or "") != "watch_sensor"
                )
                if is_non_hr_clinical:
                    collected.append((r_dt, int(row.id or 0), row))
                    kept_ids.add(id(row))

            # Trim to top `limit` and expunge non-retained rows to keep RAM bounded
            if len(collected) > limit:
                collected.sort(key=lambda item: (item[0], item[1]), reverse=True)
                dropped = collected[limit:]
                collected = collected[:limit]
                for _, _, d_row in dropped:
                    kept_ids.discard(id(d_row))
                    if d_row not in self.db.dirty and d_row not in self.db.new and d_row not in self.db.deleted:
                        try:
                            self.db.expunge(d_row)
                        except Exception:
                            pass

            for row, _ in row_pairs:
                if id(row) not in kept_ids:
                    if row not in self.db.dirty and row not in self.db.new and row not in self.db.deleted:
                        try:
                            self.db.expunge(row)
                        except Exception:
                            pass

            if len(row_pairs) < page:
                break

            if len(collected) >= limit and page_min_valid_jd_dt is not None:
                collected.sort(key=lambda item: (item[0], item[1]), reverse=True)
                cutoff_dt = collected[limit - 1][0]
                if page_min_valid_jd_dt < cutoff_dt - self._SQLITE_TIE_MARGIN:
                    break

            offset += page

        collected.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in collected]
