from datetime import datetime, timedelta, timezone
import json
from typing import List, Optional, Dict, Any, Tuple, Union
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, select
from app.models.health_measurement import HealthMeasurement
from app.schemas.health import HealthMeasurementCreate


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

    def __init__(self, db: Session):
        self.db = db

    def _is_sqlite(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "sqlite"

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

        records: List[HealthMeasurement] = []
        is_new_flags: List[bool] = []
        batch_seen_keys: set = set()
        batch_seen_idempotency: Dict[str, Tuple[Any, ...]] = {}
        now_ingested = datetime.now(timezone.utc).replace(tzinfo=None)
        soft_deleted_count = 0
        replaced_count = 0

        incoming_idem_keys: set[str] = set()
        for m in measurements:
            if isinstance(m.raw_metadata, dict):
                ik = str(m.raw_metadata.get("idempotency_key") or "").strip()
                if ik:
                    incoming_idem_keys.add(ik)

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
                idempotency_key = (
                    merged_metadata.get("idempotency_key")
                    if merged_metadata and isinstance(merged_metadata, dict)
                    else None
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

                # Check existing in DB (if identical row already exists, treat as idempotent replay)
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
                intra_cross_match = None
                if incoming_origin is not None and (m.pulse is not None or m.spo2 is not None):
                    for prev_r in records:
                        if (
                            prev_r.cycle_id == target_cycle
                            and prev_r.source == src_str
                            and prev_r.pulse == m.pulse
                            and prev_r.systolic == m.systolic
                            and prev_r.diastolic == m.diastolic
                            and prev_r.spo2 == m.spo2
                            and bool(prev_r.is_historical) == hist_flag
                            and bool(prev_r.is_simulated) == sim_flag
                        ):
                            prev_origin = self._classify_watch_transport_origin(prev_r.raw_metadata)
                            if prev_origin is not None and prev_origin != incoming_origin:
                                prev_dt = self._normalize_dt(prev_r.measured_at)
                                if abs((prev_dt - norm_dt).total_seconds()) <= 2.0:
                                    intra_cross_match = prev_r
                                    break
                if intra_cross_match is not None:
                    records.append(intra_cross_match)
                    is_new_flags.append(False)
                elif dedup_key in batch_seen_keys or (idempotency_key and any(
                    r.raw_metadata and r.raw_metadata.get("idempotency_key") == idempotency_key for r in records
                )):
                    match_record = next(
                        r for r in records
                        if (
                            (
                                r.cycle_id == target_cycle
                                and r.measured_at == norm_dt
                                and r.source == src_str
                                and r.pulse == m.pulse
                                and r.systolic == m.systolic
                                and r.diastolic == m.diastolic
                                and r.spo2 == m.spo2
                                and r.is_historical == hist_flag
                                and r.is_simulated == sim_flag
                                and self._standalone_wellness_signature(
                                    r.pulse, r.systolic, r.diastolic, r.spo2, r.raw_metadata
                                ) == wellness_sig
                            )
                            or (
                                idempotency_key
                                and r.raw_metadata
                                and r.raw_metadata.get("idempotency_key") == idempotency_key
                            )
                        )
                    )
                    records.append(match_record)
                    is_new_flags.append(False)
                else:
                    batch_seen_keys.add(dedup_key)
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

            self.db.commit()
            for r in records:
                self.db.refresh(r)
            return records, is_new_flags, soft_deleted_count, replaced_count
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
        if self._is_sqlite():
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
        Filters out historical or simulated data when requested.

        On SQLite, timestamps may exist in mixed text formats (legacy ISO-8601 with 'T'
        and explicit UTC offsets alongside SQLAlchemy space-separated naive UTC strings).
        Raw SQLite string comparison ('T' > ' ') breaks same-day filtering and ordering,
        so SQLite queries use a bounded julianday() SQL pre-filter followed by exact
        microsecond-accurate UTC datetime filtering and O(limit) chunked ordering in Python.
        PostgreSQL and other native-TIMESTAMP dialects retain native SQL predicates.
        """
        norm_gte = self._normalize_dt(measured_at_gte) if measured_at_gte is not None else None
        norm_lt = self._normalize_dt(measured_at_lt) if measured_at_lt is not None else None
        if norm_gte is not None and norm_lt is not None and norm_gte >= norm_lt:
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
                return records

            stmt = stmt.order_by(
                HealthMeasurement.measured_at.asc(),
                HealthMeasurement.id.asc(),
            )
            return list(self.db.execute(stmt).scalars().all())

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
            return [item[2] for item in matched_all]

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
        return [item[2] for item in top_slice]
