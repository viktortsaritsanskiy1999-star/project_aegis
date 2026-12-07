from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
import logging
from typing import Any, Callable, Dict, List, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.repositories.measurement_repository import (
    HealthMeasurementRepository,
    IdempotencyKeyConflictError,
)
from app.repositories.workout_repository import WorkoutSessionRepository
from app.schemas.health import (
    ClinicalBaselineCreateRequest,
    ClinicalBaselineResponse,
    HealthMeasurementBatchResponse,
    HealthMeasurementCreate,
    HealthMeasurementCreateBatch,
    HealthMeasurementReconcileRequest,
    HealthMeasurementReconcileResponse,
    HealthMeasurementResponse,
    VitalsStreamResponse,
    WatchMonitoringDirective,
    WorkoutSessionTelemetryPoint,
    WorkoutSessionTelemetryResponse,
)
from app.schemas.mode2 import (
    Mode2EpisodeSummaryResponse,
    Mode2WorkoutFinishRequest,
    Mode2WorkoutResponseRequest,
)
from app.security.auth import (
    AuthSession,
    require_scopes,
    verify_cycle_access_for_session,
)
from app.services.clinical_baseline_service import ClinicalBaselineService
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    Mode2IdempotencyConflictError,
    Mode2InFlightError,
    Mode2LeaseLostError,
    Mode2TriggerValidationError,
    Mode2VitalsMonitoringService,
)

router = APIRouter(prefix="/api/v1/vitals", tags=["Vitals Telemetry"])
logger = logging.getLogger(__name__)


def get_gemini_gateway() -> GeminiGateway:
    return GeminiGateway()


def get_server_now_provider() -> Callable[[], datetime]:
    return lambda: datetime.now(timezone.utc)


def _to_utc_datetime(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_record_ingestion_mode(rec: Any) -> Optional[str]:
    meta = getattr(rec, "raw_metadata", None)
    if isinstance(meta, dict):
        raw = meta.get("ingestion_mode")
        if raw is not None:
            norm = str(raw).strip().lower()
            if norm:
                return norm
    return None


# HR-02: Maximum freshness window for the NEWEST measurement in a routine scheduled active
# monitoring batch (e.g., 300s normal packet + up to 300s BT/relay delivery latency = 600s).
# Individual earlier timestamps inside a fresh routine scheduled_batch are NEVER demoted to
# sync_backfill by the 180s single-point live staleness guardrail.
SCHEDULED_BATCH_MAX_TAIL_AGE_SECONDS = 600
SCHEDULED_BATCH_MAX_SPAN_SECONDS = 900


def _resolve_previous_cycle_closed_at(db: Session, cycle_id: str) -> Optional[datetime]:
    """
    HR-03A NEO Strict Temporal Boundary Helper (G-04 / G-04B):
    If `cycle_id` is a NEO reassessment cycle with a `neo_cycle_lineage` record, returns the
    UTC closure timestamp of the immediately preceding cycle (`previous_cycle.closed_at`,
    falling back to `transitioned_at_utc`). Returns `None` for Cycle 1 (no previous cycle),
    preserving Cycle 1's initial 48h Health Connect `sync_backfill` and HR-01 baseline imports.
    """
    report_repo = ModelReportRepository(db)
    lineage_rows = report_repo.list_server_only(
        cycle_id=cycle_id,
        report_type="neo_cycle_lineage",
    )
    if not lineage_rows:
        return None
    latest_lineage = lineage_rows[-1].content or {}
    prev_cycle_id = str(latest_lineage.get("previous_cycle_id") or "").strip()
    if prev_cycle_id:
        prev_cycle = MedicalCycleRepository(db).get(prev_cycle_id)
        if prev_cycle is not None:
            closed_dt = _to_utc_datetime(prev_cycle.closed_at or prev_cycle.updated_at)
            if closed_dt is not None:
                return closed_dt
    raw_transitioned = latest_lineage.get("transitioned_at_utc")
    if isinstance(raw_transitioned, str) and raw_transitioned.strip():
        try:
            dt = datetime.fromisoformat(raw_transitioned.strip().replace("Z", "+00:00"))
            return _to_utc_datetime(dt)
        except Exception:
            return None
    return None


def _is_eligible_for_live_mode2(
    *,
    cycle_status: str,
    rec: Any,
    server_now: datetime,
    is_archival_delayed: bool,
    allow_scheduled_batch_age: bool = False,
) -> bool:
    """
    S2 / HR-02 Mode 2 Live & Routine Scheduled Batch Guard:
    Ensures ONLY fresh active-monitoring measurements on an ACTIVE cycle can trigger
    operational Mode 2 / Emergency ATHENA.
    Blocks:
    - Non-active cycles (including pending_reassessment, completed, archived)
    - Historical or simulated measurements
    - sync_backfill / historical ingestion_mode (still admissible for Wellness Daily!)
    - Stale single live measurements older than settings.mode2_live_max_staleness_seconds (180s)
    - Technically invalid readings outside 20..300 BPM / 50..100 SpO2
    Allows:
    - Fresh single `live` readings (`age <= 180s`)
    - ALL valid points inside a fresh routine `scheduled_batch` packet (`allow_scheduled_batch_age=True`,
      where packet-level tail freshness & span were verified against the newest sample in the batch)
    """
    if cycle_status != "active" or is_archival_delayed:
        return False
    if not getattr(rec, "is_medically_admissible", False):
        return False
    pulse = getattr(rec, "pulse", None)
    spo2 = getattr(rec, "spo2", None)
    has_valid_pulse = pulse is not None and 20 <= pulse <= 300
    has_valid_spo2 = spo2 is not None and 50 <= spo2 <= 100
    if not has_valid_pulse and not has_valid_spo2:
        return False
    ingestion_mode = _resolve_record_ingestion_mode(rec)
    if ingestion_mode in ("sync_backfill", "historical"):
        return False
    meas_dt = _to_utc_datetime(getattr(rec, "measured_at", None))
    if meas_dt is None:
        return False
    if ingestion_mode == "scheduled_batch" and allow_scheduled_batch_age:
        # Packet-level freshness was already verified on the newest point of the routine batch;
        # still bound maximum age to prevent ancient historical data from ever slipping through.
        age_seconds = (server_now - meas_dt).total_seconds()
        if age_seconds > (SCHEDULED_BATCH_MAX_TAIL_AGE_SECONDS + SCHEDULED_BATCH_MAX_SPAN_SECONDS):
            return False
        return True
    age_seconds = (server_now - meas_dt).total_seconds()
    if age_seconds > settings.mode2_live_max_staleness_seconds:
        return False
    return True


def _reconcile_authoritative_workout_session_binding(
    db: Session,
    *,
    cycle_id: str,
    measurements: List[HealthMeasurementCreate],
    as_historical: Optional[bool],
    server_now: datetime,
    now_provider: Callable[[], datetime],
    batch_default_session_id: Optional[str] = None,
) -> None:
    """
    HR-03 Authoritative Workout Session Attribution:
    - Tags fresh non-historical, non-simulated watch_sensor measurements captured during an active
      WorkoutSession (`measured_at >= ws.anomaly_detected_at`) with canonical `session_id` and
      `phase='workout'` even if the Watch had not yet received `active_session_id`.
    - Strictly prevents pre-workout Normal samples (`measured_at < ws.anomaly_detected_at`),
      post-workout Recovery samples (`measured_at > ws.workout_completed_at`), Health Connect
      `sync_backfill`, historical, or simulated data from polluting any WorkoutSession.
    - When a delayed/transition sample carries an older completed workout's `session_id` but was
      captured after a NEW active WorkoutSession started, rebinds it to the active session instead
      of marking it `phase='recovery'` (which could otherwise falsely complete the new session).
    """
    if not measurements:
        return
    if as_historical is True:
        for m in measurements:
            m.session_id = None
            if (m.phase or "").strip().lower() == "workout":
                m.phase = "standby"
        return

    clean_batch_sid = (
        batch_default_session_id.strip()
        if isinstance(batch_default_session_id, str)
        and batch_default_session_id.strip()
        and batch_default_session_id.strip().lower() != "null"
        else None
    )

    mode2_svc = Mode2VitalsMonitoringService(db=db, now_provider=now_provider)
    active_ws = mode2_svc.get_active_workout_session(cycle_id, as_of=server_now)
    workout_repo = WorkoutSessionRepository(db)
    ws_cache: Dict[str, Any] = {}
    if active_ws is not None:
        ws_cache[active_ws.session_id] = active_ws

    active_start_utc = (
        _to_utc_datetime(active_ws.anomaly_detected_at) if active_ws is not None else None
    )

    for m in measurements:
        if m.is_historical is True:
            m.session_id = None
            if (m.phase or "").strip().lower() == "workout":
                m.phase = "standby"
            continue
        src_str = m.source.value if hasattr(m.source, "value") else str(m.source)
        if m.is_simulated or src_str in ("test_chip", "simulated"):
            continue

        ing_mode = _resolve_record_ingestion_mode(m)
        if ing_mode in ("historical", "sync_backfill"):
            m.session_id = None
            if (m.phase or "").strip().lower() == "workout":
                m.phase = "standby"
            continue

        meas_utc = _to_utc_datetime(m.measured_at)
        if meas_utc is None:
            continue

        meta = m.raw_metadata if isinstance(m.raw_metadata, dict) else {}
        if not m.session_id:
            if clean_batch_sid:
                m.session_id = clean_batch_sid
            else:
                meta_sid = meta.get("active_session_id")
                if isinstance(meta_sid, str) and meta_sid.strip() and meta_sid.strip().lower() != "null":
                    m.session_id = meta_sid.strip()

        if m.session_id:
            ws = ws_cache.get(m.session_id)
            if ws is None and m.session_id not in ws_cache:
                ws = workout_repo.get(m.session_id)
                ws_cache[m.session_id] = ws
            if ws is None or ws.cycle_id != cycle_id:
                m.session_id = None
                if (m.phase or "").strip().lower() == "workout":
                    m.phase = "standby"
            else:
                ws_start = _to_utc_datetime(ws.anomaly_detected_at)
                ws_end = _to_utc_datetime(ws.workout_completed_at)
                if ws_start is not None and meas_utc < ws_start:
                    # Captured before this WorkoutSession began -> Normal/standby, never workout.
                    m.session_id = None
                    if (m.phase or "").strip().lower() == "workout":
                        m.phase = "standby"
                elif ws_end is not None and meas_utc > ws_end:
                    # Captured after a completed WorkoutSession ended:
                    # clear stale session_id and allow rebind to a newer active_ws below if applicable.
                    # Never stamp `phase="recovery"` while a newer active_ws is running (would falsely
                    # complete active_ws inside Mode2VitalsMonitoringService!).
                    m.session_id = None
                    if (m.phase or "").strip().lower() == "workout":
                        m.phase = "standby" if active_ws is not None else "recovery"
                else:
                    if src_str == "watch_sensor":
                        m.phase = "workout"
                    continue

        if (
            active_ws is not None
            and active_start_utc is not None
            and src_str == "watch_sensor"
            and meas_utc >= active_start_utc
        ):
            m.session_id = active_ws.session_id
            m.phase = "workout"


def _extract_normalized_data_gap(
    telemetry_diagnostics: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    Extracts explicit queue overflow / data-gap OR scheduler timely-monitoring degradation
    metadata from batch-level `telemetry_diagnostics` so incomplete or delayed monitoring
    periods are visibly flagged without requiring global HR-05 schema reorganization.
    """
    if not isinstance(telemetry_diagnostics, dict):
        return None
    raw_deg = telemetry_diagnostics.get("queue_degradation")
    deg_dict = raw_deg if isinstance(raw_deg, dict) else {}
    raw_sched = telemetry_diagnostics.get("scheduler_diagnostics")
    sched_dict = raw_sched if isinstance(raw_sched, dict) else {}
    overflow = int(
        deg_dict.get("total_overflow_count")
        or deg_dict.get("overflow_count")
        or telemetry_diagnostics.get("overflow")
        or 0
    )
    queue_degraded = bool(
        deg_dict.get("monitoring_degraded")
        or overflow > 0
    )
    sched_degraded = bool(
        telemetry_diagnostics.get("scheduler_degraded")
        or sched_dict.get("scheduler_degraded")
    )
    degraded = bool(
        telemetry_diagnostics.get("monitoring_degraded")
        or queue_degraded
        or sched_degraded
    )
    if not degraded:
        return None
    reason = str(
        deg_dict.get("reason")
        or telemetry_diagnostics.get("scheduler_degradation_reason")
        or sched_dict.get("scheduler_degradation_reason")
        or ("queue_capacity_exhausted" if queue_degraded else "scheduler_degraded")
    )
    source = str(
        deg_dict.get("source")
        or ("watch_scheduler" if sched_degraded and not queue_degraded else "telemetry_queue")
    )
    summary: Dict[str, Any] = {
        "monitoring_degraded": True,
        "overflow_count": max(0, overflow),
        "source": source,
        "reason": reason,
    }
    if sched_degraded:
        summary["scheduler_degraded"] = True
        if sched_dict:
            summary["can_schedule_exact_alarms"] = bool(sched_dict.get("can_schedule_exact_alarms", False))
            summary["ignoring_battery_optimizations"] = bool(sched_dict.get("ignoring_battery_optimizations", False))
            if "last_scheduler_delay_ms" in sched_dict:
                summary["last_scheduler_delay_ms"] = sched_dict.get("last_scheduler_delay_ms")
            if "watch_battery_pct" in sched_dict:
                summary["watch_battery_pct"] = sched_dict.get("watch_battery_pct")
    gap_from = deg_dict.get("gap_from_utc_ms")
    gap_to = deg_dict.get("gap_to_utc_ms")
    if isinstance(gap_from, (int, float)) and gap_from > 0:
        summary["gap_from_utc_ms"] = int(gap_from)
        summary["gap_from_utc"] = datetime.fromtimestamp(
            float(gap_from) / 1000.0, tz=timezone.utc
        ).isoformat()
    if isinstance(gap_to, (int, float)) and gap_to > 0:
        summary["gap_to_utc_ms"] = int(gap_to)
        summary["gap_to_utc"] = datetime.fromtimestamp(
            float(gap_to) / 1000.0, tz=timezone.utc
        ).isoformat()
    return summary


def _annotate_backend_delivery_diagnostics(
    measurements: List[HealthMeasurementCreate],
    server_now: datetime,
    data_gap_summary: Optional[Dict[str, Any]] = None,
) -> None:
    """
    HR-02 §5 / HR-02A diagnostic timing & metadata hook:
    - Sanitizes accidental `"null"` string values on nullable metadata keys (`active_session_id`,
      `command_id`, `flush_cycle_id`).
    - Records backend receipt timestamp and phone-to-backend delivery latency into `raw_metadata`
      without mutating original `measured_at` or `pulse`.
    - Preserves explicit `queue_degradation` gap metadata on the batch boundary record so
      incomplete periods are durably visible in encrypted `raw_metadata`.
    """
    now_iso = server_now.isoformat()
    gap_attached = False
    for m in measurements:
        meta = m.raw_metadata
        if not isinstance(meta, dict):
            continue
        # HR-02A Task 4: Never persist literal "null" strings for absent nullable identifiers
        for nullable_key in ("active_session_id", "command_id", "flush_cycle_id"):
            if nullable_key in meta:
                val = meta.get(nullable_key)
                if val is None or (isinstance(val, str) and val.strip().lower() in ("", "null")):
                    meta.pop(nullable_key, None)
        if meta.get("transport_origin") != "samsung_health_sensor_sdk":
            continue
        meta["backend_ingested_at_utc"] = now_iso
        if data_gap_summary and not gap_attached:
            meta["queue_degradation"] = dict(data_gap_summary)
            gap_attached = True
        rx_dt: Optional[datetime] = None
        phone_rx_raw = meta.get("phone_received_at_utc")
        if isinstance(phone_rx_raw, str) and phone_rx_raw.strip():
            try:
                raw_s = phone_rx_raw.strip()
                if raw_s.endswith(("Z", "z")):
                    raw_s = raw_s[:-1] + "+00:00"
                rx_dt = _to_utc_datetime(datetime.fromisoformat(raw_s))
            except Exception:
                rx_dt = None
        if rx_dt is None:
            rx_ms = meta.get("phone_received_at_utc_ms") or meta.get("received_at_utc_ms")
            if isinstance(rx_ms, (int, float)) and rx_ms > 0:
                try:
                    rx_dt = datetime.fromtimestamp(float(rx_ms) / 1000.0, tz=timezone.utc)
                except Exception:
                    rx_dt = None
        if rx_dt is not None:
            meta["phone_to_backend_delay_ms"] = max(
                0, int(round((server_now - rx_dt).total_seconds() * 1000))
            )


def _build_mode2_summary_response(ep: Any) -> Mode2EpisodeSummaryResponse:
    last_reply = ep.athena_events[-1].athena_reply if ep.athena_events else None
    last_emergency = bool(ep.athena_events[-1].emergency_trigger) if ep.athena_events else False
    replay_flag = bool(getattr(ep, "_idempotent_replay", False))
    return Mode2EpisodeSummaryResponse(
        episode_id=ep.episode_id,
        cycle_id=ep.cycle_id,
        session_id=getattr(ep, "session_id", None),
        emergency_chat_id=getattr(ep, "emergency_chat_id", None),
        status=ep.status.value if hasattr(ep.status, "value") else str(ep.status),
        started_at_utc=ep.started_at_utc,
        closed_at_utc=ep.closed_at_utc,
        baseline_pulse=ep.baseline_pulse,
        trigger_pulse=ep.trigger_pulse,
        trigger_source=getattr(ep, "trigger_source", None),
        min_pulse=ep.min_pulse,
        max_pulse=ep.max_pulse,
        latest_pulse=ep.latest_pulse,
        latest_spo2=ep.latest_spo2,
        workout_context=ep.workout_context.value if hasattr(ep.workout_context, "value") else str(ep.workout_context),
        samples_count=len(ep.telemetry_samples),
        events_count=len(ep.athena_events),
        user_statements_count=len(ep.user_statements),
        last_athena_reply=last_reply,
        emergency_trigger=last_emergency,
        idempotent_replay=replay_flag,
    )


@router.post(
    "/measurement",
    response_model=HealthMeasurementResponse,
    summary="Ingest a single biometric health measurement (Protected, Patient-Isolated)",
    description=(
        "Authorized endpoint receiving an individual biometric health measurement "
        "(pulse, blood pressure, SpO2) from smartwatch sensors, user manual entry, test chips, or simulation. "
        "Strictly enforces patient cycle ownership BEFORE inspecting cycle status or deduplicating, "
        "and enforces technical admissibility ranges without inventing artificial medical alarm thresholds."
    ),
)
async def ingest_measurement_endpoint(
    payload: HealthMeasurementCreate,
    response: Response,
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:write")),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> HealthMeasurementResponse:
    if not payload.cycle_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Field 'cycle_id' is required for single measurement ingestion.",
        )

    # Verify cycle existence & patient ownership BEFORE inspecting cycle.status or deduplicating
    cycle = verify_cycle_access_for_session(db, session, payload.cycle_id)
    is_archival_delayed = False

    server_now = _to_utc_datetime(now_provider()) or datetime.now(timezone.utc)
    meas_dt = _to_utc_datetime(payload.measured_at)
    if meas_dt > server_now + timedelta(minutes=1):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Measurement timestamp '{meas_dt.isoformat()}' is in the future.",
        )

    if cycle.status == "completed":
        closed_dt = _to_utc_datetime(cycle.closed_at or cycle.updated_at)
        if closed_dt is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Completed cycle '{payload.cycle_id}' lacks closure timestamp.",
            )
        if meas_dt > closed_dt:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Delayed measurement timestamp '{meas_dt.isoformat()}' postdates cycle closure "
                    f"'{closed_dt.isoformat()}' for completed cycle '{payload.cycle_id}'. "
                    "New measurements must be submitted to the active reassessment cycle."
                ),
            )
        if not payload.is_historical and cycle.started_at:
            started_dt = _to_utc_datetime(cycle.started_at)
            if started_dt and meas_dt < (started_dt - timedelta(minutes=5)):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Non-historical measurement timestamp '{meas_dt.isoformat()}' predates cycle start "
                        f"'{started_dt.isoformat()}' for completed cycle '{payload.cycle_id}'."
                    ),
                )
        is_archival_delayed = True
    elif cycle.status == "archived":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Medical cycle '{payload.cycle_id}' is archived (status='archived').",
        )
    elif cycle.status not in ("active", "pending_reassessment"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Medical cycle '{payload.cycle_id}' is not active (status='{cycle.status}').",
        )
    else:
        # HR-03A NEO Strict Temporal Boundary (G-04 / G-04B):
        # Strictly reject non-historical measurements at/before previous_cycle.closed_at
        # on NEO cycles with HTTP 422 (never queue-freezing HTTP 400).
        if not payload.is_historical:
            prev_closed_dt = _resolve_previous_cycle_closed_at(db, payload.cycle_id)
            if prev_closed_dt is not None and meas_dt <= prev_closed_dt:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Non-historical measurement timestamp '{meas_dt.isoformat()}' predates or equals "
                        f"previous cycle closure '{prev_closed_dt.isoformat()}' for NEO cycle '{payload.cycle_id}'. "
                        "Submit valid late-arriving previous-cycle records to their original archived cycle."
                    ),
                )

    _reconcile_authoritative_workout_session_binding(
        db=db,
        cycle_id=payload.cycle_id,
        measurements=[payload],
        as_historical=bool(payload.is_historical),
        server_now=server_now,
        now_provider=now_provider,
    )
    _annotate_backend_delivery_diagnostics([payload], server_now)

    meas_repo = HealthMeasurementRepository(db)
    try:
        rec, is_new = meas_repo.ingest_single(payload, cycle_id=payload.cycle_id)
    except IdempotencyKeyConflictError as ice:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(ice),
        )
    except ValueError as ve:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(ve),
        )

    # Mode 2: Trigger operational vitals monitoring ONLY for new, fresh, live medically admissible
    # measurements on an active cycle that passed HR-03A Consilium + ATHENA Stage 1+2 gate
    # (never simulated, historical, sync_backfill, stale, pending_reassessment, or pre-ATHENA).
    if (
        is_new
        and settings.enable_mode2_monitoring
        and _is_eligible_for_live_mode2(
            cycle_status=cycle.status,
            rec=rec,
            server_now=server_now,
            is_archival_delayed=is_archival_delayed,
        )
    ):
        mode2_svc = Mode2VitalsMonitoringService(db=db, gateway=gateway, now_provider=now_provider)
        if mode2_svc.is_monitoring_activation_permitted(rec.cycle_id or payload.cycle_id):
            await mode2_svc.process_measurement(
                cycle_id=rec.cycle_id or payload.cycle_id,
                pulse=rec.pulse,
                spo2=rec.spo2,
                systolic=rec.systolic,
                diastolic=rec.diastolic,
                source=rec.source,
                is_simulated=rec.is_simulated,
                measured_at=rec.measured_at,
                note=rec.note,
                phase=rec.phase,
                session_id=rec.session_id,
                ingestion_mode=_resolve_record_ingestion_mode(rec),
                enforce_live_freshness=True,
            )

    response.status_code = status.HTTP_201_CREATED if is_new else status.HTTP_200_OK

    return HealthMeasurementResponse(
        id=rec.id,
        cycle_id=rec.cycle_id or payload.cycle_id,
        session_id=rec.session_id,
        pulse=rec.pulse,
        systolic=rec.systolic,
        diastolic=rec.diastolic,
        spo2=rec.spo2,
        source=rec.source,
        is_simulated=rec.is_simulated,
        is_historical=rec.is_historical,
        measured_at=rec.measured_at,
        ingested_at=rec.ingested_at,
        phase=rec.phase,
        note=rec.note,
        status="recorded" if is_new else "deduplicated",
    )


@router.post(
    "/batch",
    response_model=HealthMeasurementBatchResponse,
    summary="Atomically ingest a batch of biometric measurements (Protected, Patient-Isolated)",
    description=(
        "Authorized endpoint receiving a batch of biometric measurements (smartwatch batch sync or historical data). "
        "Verifies patient cycle ownership BEFORE inspecting cycle status or batch items, validates technical ranges, "
        "deduplicates identical records, and atomically persists all fresh measurements."
    ),
)
async def ingest_batch_endpoint(
    payload: HealthMeasurementCreateBatch,
    response: Response,
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:write")),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> HealthMeasurementBatchResponse:
    # Verify cycle existence & patient ownership BEFORE inspecting cycle.status or batch items
    cycle = verify_cycle_access_for_session(db, session, payload.cycle_id)
    is_archival_delayed = False

    server_now = _to_utc_datetime(now_provider()) or datetime.now(timezone.utc)
    for idx, m in enumerate(payload.measurements):
        m_dt = _to_utc_datetime(m.measured_at)
        if m_dt > server_now + timedelta(minutes=1):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Batch item at index {idx} with timestamp '{m_dt.isoformat()}' is in the future.",
            )

    if cycle.status == "completed":
        closed_dt = _to_utc_datetime(cycle.closed_at or cycle.updated_at)
        if closed_dt is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Completed cycle '{payload.cycle_id}' lacks closure timestamp.",
            )
        for idx, m in enumerate(payload.measurements):
            meas_dt = _to_utc_datetime(m.measured_at)
            if meas_dt > closed_dt:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Delayed batch item at index {idx} with timestamp '{meas_dt.isoformat()}' "
                        f"postdates cycle closure '{closed_dt.isoformat()}' for completed cycle '{payload.cycle_id}'. "
                        "New measurements must be submitted to the active reassessment cycle."
                    ),
                )
            is_hist = bool(m.is_historical or payload.as_historical)
            if not is_hist and cycle.started_at:
                started_dt = _to_utc_datetime(cycle.started_at)
                if started_dt and meas_dt < (started_dt - timedelta(minutes=5)):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Non-historical batch item at index {idx} with timestamp '{meas_dt.isoformat()}' "
                            f"predates cycle start '{started_dt.isoformat()}' for completed cycle '{payload.cycle_id}'."
                        ),
                    )
        is_archival_delayed = True
    elif cycle.status == "archived":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Medical cycle '{payload.cycle_id}' is archived (status='archived').",
        )
    elif cycle.status not in ("active", "pending_reassessment"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Medical cycle '{payload.cycle_id}' is not active (status='{cycle.status}').",
        )
    else:
        # HR-03A NEO Strict Temporal Boundary (G-04 / G-04B):
        # Strictly reject non-historical samples with measured_at <= previous_cycle.closed_at
        # on NEO cycles using HTTP 422 (so VitalsSyncQueue isolates per-item without pausing,
        # and Cycle 1 initial 48h Health Connect sync_backfill + HR-01 historical imports remain valid).
        prev_closed_dt = _resolve_previous_cycle_closed_at(db, payload.cycle_id)
        if prev_closed_dt is not None:
            for idx, m in enumerate(payload.measurements):
                is_hist = bool(m.is_historical or payload.as_historical)
                if not is_hist:
                    meas_dt = _to_utc_datetime(m.measured_at)
                    if meas_dt is not None and meas_dt <= prev_closed_dt:
                        raise HTTPException(
                            status_code=422,
                            detail=(
                                f"Non-historical batch item at index {idx} with timestamp '{meas_dt.isoformat()}' "
                                f"predates or equals previous cycle closure '{prev_closed_dt.isoformat()}' "
                                f"for NEO cycle '{payload.cycle_id}'. Submit valid late-arriving previous-cycle "
                                "records to their original archived cycle."
                            ),
                        )

    # Enforce cycle isolation and historical envelope consistency
    for idx, m in enumerate(payload.measurements):
        if m.cycle_id is not None and m.cycle_id != payload.cycle_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Batch item at index {idx} specifies cycle_id '{m.cycle_id}' "
                    f"which conflicts with batch cycle_id '{payload.cycle_id}'."
                ),
            )
        if (
            payload.as_historical is not None
            and m.is_historical is not None
            and m.is_historical != payload.as_historical
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Batch item at index {idx} specifies is_historical={m.is_historical} "
                    f"which conflicts with batch envelope as_historical={payload.as_historical}."
                ),
            )

    data_gap_summary = _extract_normalized_data_gap(payload.telemetry_diagnostics)
    monitoring_degraded = data_gap_summary is not None
    _annotate_backend_delivery_diagnostics(
        payload.measurements,
        server_now,
        data_gap_summary=data_gap_summary,
    )
    reconciled_active_batch = False
    if cycle.status == "active" and not is_archival_delayed:
        _reconcile_authoritative_workout_session_binding(
            db,
            cycle_id=payload.cycle_id,
            measurements=payload.measurements,
            as_historical=payload.as_historical,
            server_now=server_now,
            now_provider=now_provider,
            batch_default_session_id=payload.session_id,
        )
        reconciled_active_batch = True

    meas_repo = HealthMeasurementRepository(db)
    try:
        records, is_new_flags, soft_deleted_count, replaced_count = meas_repo.ingest_batch_with_reconcile(
            measurements=payload.measurements,
            cycle_id=payload.cycle_id,
            default_session_id=None if reconciled_active_batch else payload.session_id,
            as_historical=payload.as_historical,
            deleted_record_ids=payload.deleted_record_ids,
            replace_existing_external_ids=payload.replace_existing_external_ids,
        )
    except IdempotencyKeyConflictError as ice:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(ice),
        )
    except ValueError as ve:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(ve),
        )

    recorded_count = sum(1 for f in is_new_flags if f)
    deduplicated_count = len(is_new_flags) - recorded_count
    persisted_count = recorded_count + deduplicated_count

    if isinstance(payload.telemetry_diagnostics, dict):
        td = payload.telemetry_diagnostics
        logger.info(
            "HR-02A batch diagnostics: cycle=%s received=%d recorded=%d dedup=%d persisted=%d "
            "sdk_raw=%s sdk_invalid=%s sdk_valid=%s queued=%s sent=%s acked=%s overflow=%s degraded=%s",
            payload.cycle_id,
            len(payload.measurements),
            recorded_count,
            deduplicated_count,
            persisted_count,
            td.get("sdk_raw_count"),
            td.get("sdk_invalid_count"),
            td.get("sdk_valid_count"),
            td.get("watch_queued", td.get("phone_queued")),
            td.get("phone_sent", td.get("watch_sent")),
            td.get("phone_acknowledged", td.get("watch_acknowledged")),
            td.get("overflow", 0),
            monitoring_degraded,
        )
    if monitoring_degraded and data_gap_summary:
        logger.warning(
            "HR-02A explicit telemetry gap reported: cycle=%s overflow=%s gap=[%s..%s] reason=%s source=%s",
            payload.cycle_id,
            data_gap_summary.get("overflow_count"),
            data_gap_summary.get("gap_from_utc"),
            data_gap_summary.get("gap_to_utc"),
            data_gap_summary.get("reason"),
            data_gap_summary.get("source"),
        )

    # Mode 2: Trigger operational vitals monitoring ONLY for new, fresh, live or routine
    # scheduled_batch medically admissible measurements on an active cycle, evaluated strictly
    # in chronological measured_at ASC order.
    monitoring_directive: Optional[WatchMonitoringDirective] = None
    if cycle.status == "active" and not is_archival_delayed and settings.enable_mode2_monitoring:
        mode2_svc = Mode2VitalsMonitoringService(db=db, gateway=gateway, now_provider=now_provider)
        gate_allowed, _ = mode2_svc.evaluate_monitoring_activation_gate(payload.cycle_id)

        # HR-02 §6: Determine whether incoming `scheduled_batch` items form a fresh routine
        # active-monitoring packet (tail sample within SCHEDULED_BATCH_MAX_TAIL_AGE_SECONDS
        # and total packet span within SCHEDULED_BATCH_MAX_SPAN_SECONDS).
        # Old offline reconnect queues still remain excluded as stale/sync_backfill!
        sched_dts = [
            _to_utc_datetime(rec.measured_at)
            for rec, is_new in zip(records, is_new_flags)
            if is_new
            and getattr(rec, "is_medically_admissible", False)
            and _resolve_record_ingestion_mode(rec) == "scheduled_batch"
            and getattr(rec, "measured_at", None) is not None
        ]
        sched_dts = [dt for dt in sched_dts if dt is not None]
        allow_scheduled_batch_packet = False
        if sched_dts:
            newest_sched = max(sched_dts)
            oldest_sched = min(sched_dts)
            tail_age_sec = (server_now - newest_sched).total_seconds()
            span_sec = (newest_sched - oldest_sched).total_seconds()
            allow_scheduled_batch_packet = (
                tail_age_sec <= SCHEDULED_BATCH_MAX_TAIL_AGE_SECONDS
                and span_sec <= SCHEDULED_BATCH_MAX_SPAN_SECONDS
            )

        eligible_live = (
            [
                rec
                for rec, is_new in zip(records, is_new_flags)
                if is_new
                and _is_eligible_for_live_mode2(
                    cycle_status=cycle.status,
                    rec=rec,
                    server_now=server_now,
                    is_archival_delayed=is_archival_delayed,
                    allow_scheduled_batch_age=allow_scheduled_batch_packet,
                )
            ]
            if gate_allowed
            else []
        )
        if eligible_live:
            has_scheduled_batch = any(
                _resolve_record_ingestion_mode(r) == "scheduled_batch" for r in eligible_live
            )
            if has_scheduled_batch:
                await mode2_svc.process_scheduled_batch(
                    cycle_id=payload.cycle_id,
                    measurements=eligible_live,
                    server_now=server_now,
                )
            else:
                # P2-5: Break equal-timestamp ties by evaluating pulse readings before SpO2-only readings
                eligible_live.sort(
                    key=lambda r: (
                        _to_utc_datetime(r.measured_at) or datetime.min.replace(tzinfo=timezone.utc),
                        0 if (r.pulse is not None and r.pulse > 0) else 1,
                    )
                )
                for rec in eligible_live:
                    await mode2_svc.process_measurement(
                        cycle_id=rec.cycle_id or payload.cycle_id,
                        pulse=rec.pulse,
                        spo2=rec.spo2,
                        systolic=rec.systolic,
                        diastolic=rec.diastolic,
                        source=rec.source,
                        is_simulated=rec.is_simulated,
                        measured_at=rec.measured_at,
                        note=rec.note,
                        phase=rec.phase,
                        session_id=rec.session_id,
                        ingestion_mode=_resolve_record_ingestion_mode(rec),
                        enforce_live_freshness=True,
                    )
        directive_dict = mode2_svc.build_watch_monitoring_directive(
            cycle_id=payload.cycle_id,
            as_of=server_now,
        )
        if monitoring_degraded and data_gap_summary:
            directive_dict["monitoring_degraded"] = True
            directive_dict["data_gap_summary"] = data_gap_summary
        monitoring_directive = WatchMonitoringDirective.model_validate(directive_dict)

    response.status_code = status.HTTP_201_CREATED if recorded_count > 0 else status.HTTP_200_OK

    items = [
        HealthMeasurementResponse(
            id=rec.id,
            cycle_id=rec.cycle_id or payload.cycle_id,
            session_id=rec.session_id,
            pulse=rec.pulse,
            systolic=rec.systolic,
            diastolic=rec.diastolic,
            spo2=rec.spo2,
            source=rec.source,
            is_simulated=rec.is_simulated,
            is_historical=rec.is_historical,
            measured_at=rec.measured_at,
            ingested_at=rec.ingested_at,
            phase=rec.phase,
            note=rec.note,
            status="recorded" if is_new else "deduplicated",
        )
        for rec, is_new in zip(records, is_new_flags)
    ]

    return HealthMeasurementBatchResponse(
        cycle_id=payload.cycle_id,
        total_received=len(payload.measurements),
        recorded_count=recorded_count,
        deduplicated_count=deduplicated_count,
        persisted_count=persisted_count,
        soft_deleted_count=soft_deleted_count,
        replaced_count=replaced_count,
        monitoring_degraded=monitoring_degraded,
        data_gap_summary=data_gap_summary,
        items=items,
        monitoring_directive=monitoring_directive,
    )


@router.post(
    "/sync-reconcile",
    response_model=HealthMeasurementReconcileResponse,
    summary="Reconcile Health Connect deletions and updated records for a medical cycle (S3)",
    description=(
        "Soft-deletes non-historical measurements matching Health Connect DeletionChange or "
        "UpsertionChange record IDs inside the authenticated patient's target cycle so edited "
        "or deleted watch records are excluded from Wellness Daily without affecting S2 historical baselines."
    ),
)
def reconcile_vitals_sync_endpoint(
    payload: HealthMeasurementReconcileRequest,
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:write")),
) -> HealthMeasurementReconcileResponse:
    cycle = verify_cycle_access_for_session(db, session, payload.cycle_id)
    if cycle.status == "archived":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Medical cycle '{payload.cycle_id}' is archived (status='archived').",
        )

    meas_repo = HealthMeasurementRepository(db)
    soft_deleted = meas_repo.soft_delete_by_external_record_ids(
        cycle_id=payload.cycle_id,
        record_ids=payload.deleted_record_ids,
        non_historical_only=True,
    )
    replaced = meas_repo.soft_delete_by_external_record_ids(
        cycle_id=payload.cycle_id,
        record_ids=payload.replaced_record_ids,
        non_historical_only=True,
        exclude_idempotency_keys=payload.exclude_idempotency_keys,
    )
    return HealthMeasurementReconcileResponse(
        cycle_id=payload.cycle_id,
        soft_deleted_count=soft_deleted,
        replaced_count=replaced,
    )


@router.get(
    "/latest",
    response_model=VitalsStreamResponse,
    summary="Get latest live vitals stream for a medical cycle (Protected, Patient-Isolated)",
    description=(
        "Returns the authoritative latest live biometric vitals stream (pulse, blood pressure, SpO2) "
        "for the specified cycle. Historical measurements are strictly excluded from the live stream."
    ),
)
def get_latest_vitals_stream_endpoint(
    cycle_id: str = Query(..., min_length=3, max_length=64, description="Target medical cycle"),
    include_simulated: bool = Query(
        default=False,
        description="Whether to include simulated/test data in the stream (strictly false by default)",
    ),
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:read")),
) -> VitalsStreamResponse:
    verify_cycle_access_for_session(db, session, cycle_id)

    meas_repo = HealthMeasurementRepository(db)
    is_sim_filter = None if include_simulated else False
    live_measurements = meas_repo.list_by_cycle(
        cycle_id=cycle_id,
        is_historical=False,
        is_simulated=is_sim_filter,
        limit=200,
    )

    systolic: Optional[int] = None
    diastolic: Optional[int] = None
    pulse: Optional[int] = None
    spo2: Optional[int] = None
    latest_dt: Optional[datetime] = None
    latest_source: Optional[str] = None

    for m in reversed(live_measurements):
        has_core_vital = (
            m.systolic is not None
            or m.diastolic is not None
            or m.pulse is not None
            or m.spo2 is not None
        )
        if not has_core_vital:
            continue
        if systolic is None and m.systolic is not None:
            systolic = m.systolic
        if diastolic is None and m.diastolic is not None:
            diastolic = m.diastolic
        if pulse is None and m.pulse is not None:
            pulse = m.pulse
        if spo2 is None and m.spo2 is not None:
            spo2 = m.spo2
        if latest_dt is None:
            latest_dt = m.measured_at
            latest_source = m.source
        if all(v is not None for v in (systolic, diastolic, pulse, spo2)):
            break

    if latest_dt is None:
        # Zero core vital measurements found: is_live is strictly False, recency_status is 'no_data'
        return VitalsStreamResponse(
            cycle_id=cycle_id,
            blood_pressure="--/-- mmHg",
            heart_rate="-- bpm",
            spo2="--%",
            latest_measured_at=None,
            source=None,
            is_live=False,
            recency_status="no_data",
        )

    return VitalsStreamResponse(
        cycle_id=cycle_id,
        blood_pressure=f"{systolic if systolic is not None else '--'}/{diastolic if diastolic is not None else '--'} mmHg",
        heart_rate=f"{pulse if pulse is not None else '--'} bpm",
        spo2=f"{spo2 if spo2 is not None else '--'}%",
        latest_measured_at=latest_dt,
        source=latest_source,
        is_live=None,
        recency_status="unknown",
    )


# ==============================================================================
# HR-01: AUTHORITATIVE CLINICAL BASELINE ENDPOINTS
# ==============================================================================

@router.post(
    "/clinical-baseline",
    response_model=ClinicalBaselineResponse,
    summary="Compute and store authoritative Clinical HR Baseline for a medical cycle (HR-01)",
    description=(
        "Single server-side source of truth for primary resting HR baseline. "
        "In 'watch_24h_history' mode, ingests raw 24-hour watch HR samples as historical "
        "(strictly without triggering Mode 2), calculates the exact mathematical median and "
        "factual 24-hour temporal coverage/completeness, and stores the structured baseline "
        "separately from operational telemetry. In 'manual_input' mode, records explicit "
        "manual resting pulse provenance without misrepresenting it as a 24-hour watch median."
    ),
)
def upsert_clinical_baseline_endpoint(
    payload: ClinicalBaselineCreateRequest,
    response: Response,
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:write")),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> ClinicalBaselineResponse:
    cycle = verify_cycle_access_for_session(db, session, payload.cycle_id)

    if cycle.status not in ("active", "pending_reassessment"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Cannot record clinical baseline for cycle '{payload.cycle_id}' "
                f"with status '{cycle.status}'."
            ),
        )

    baseline_svc = ClinicalBaselineService(db, now_provider=now_provider)
    try:
        result = baseline_svc.compute_and_store_baseline(
            request=payload,
            expected_patient_id=getattr(session, "patient_id", None),
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    response.status_code = (
        status.HTTP_201_CREATED if result.status == "ready" else status.HTTP_200_OK
    )
    return result


@router.get(
    "/clinical-baseline",
    response_model=ClinicalBaselineResponse,
    summary="Get authoritative Clinical HR Baseline for a medical cycle (HR-01)",
    description=(
        "Returns the stored authoritative Clinical HR Baseline for the authenticated "
        "patient's target medical cycle, or status='not_found' when none has been recorded."
    ),
)
def get_clinical_baseline_endpoint(
    cycle_id: str = Query(..., min_length=3, max_length=64, description="Target medical cycle"),
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:read")),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> ClinicalBaselineResponse:
    cycle = verify_cycle_access_for_session(db, session, cycle_id)
    baseline_svc = ClinicalBaselineService(db, now_provider=now_provider)
    return baseline_svc.get_latest_baseline_or_not_found(
        cycle_id=cycle_id,
        expected_patient_id=getattr(session, "patient_id", None),
        fallback_patient_id=cycle.patient_id,
    )


# ==============================================================================
# MODE 2: OPERATIONAL VITALS MONITORING ENDPOINTS
# ==============================================================================

@router.post(
    "/mode2/workout-response",
    response_model=Mode2EpisodeSummaryResponse,
    summary="Submit user workout clarification and subjective symptoms for active Mode 2 episode",
    description=(
        "Registers patient response regarding physical exertion (training vs rest) "
        "and subjective symptoms. Stores original answers verbatim with timestamps. "
        "If no active Mode 2 episode exists yet (e.g. VitalsSyncQueue batch delayed), "
        "atomically initializes the episode when validated trigger vitals satisfy clinical thresholds. "
        "Triggers immediate Athena operational guidance without consuming daily planned question quota."
    ),
)
async def submit_mode2_workout_response_endpoint(
    payload: Mode2WorkoutResponseRequest,
    response: Response,
    idempotency_key_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key_header: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:write")),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> Mode2EpisodeSummaryResponse:
    if payload.cycle_id:
        cycle = verify_cycle_access_for_session(db, session, payload.cycle_id)
        resolved_cycle_id = cycle.cycle_id
    else:
        session_patient_id = getattr(session, "patient_id", None)
        if not session_patient_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Field 'cycle_id' is required when not authenticated with a patient DeviceSession.",
            )
        active_cycle = MedicalCycleRepository(db).get_active_for_patient(session_patient_id)
        if active_cycle is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No active medical cycle found for authenticated patient '{session_patient_id}'.",
            )
        cycle = verify_cycle_access_for_session(db, session, active_cycle.cycle_id)
        resolved_cycle_id = cycle.cycle_id

    if cycle.status != "active":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Medical cycle '{resolved_cycle_id}' is not active (status='{cycle.status}').",
        )

    if not settings.enable_mode2_monitoring:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "mode2_monitoring_disabled",
                "message": "Mode 2 operational vitals monitoring is disabled by server configuration.",
                "cycle_id": resolved_cycle_id,
            },
            headers={"X-Aegis-Error-Code": "mode2_monitoring_disabled"},
        )

    mode2_svc = Mode2VitalsMonitoringService(db=db, gateway=gateway, now_provider=now_provider)
    msg = payload.user_message or ("Да, тренируюсь" if payload.is_workout else "Нет, не тренируюсь")
    resolved_idempotency_key = (
        payload.idempotency_key
        or idempotency_key_header
        or x_idempotency_key_header
    )
    try:
        updated_ep = await mode2_svc.handle_user_statement(
            cycle_id=resolved_cycle_id,
            user_text=msg,
            is_workout=payload.is_workout,
            symptoms=payload.symptoms,
            idempotency_key=resolved_idempotency_key,
            session_id=payload.session_id,
            trigger_pulse=payload.trigger_pulse,
            baseline_pulse=payload.baseline_pulse,
            spo2=payload.spo2,
            measured_at=payload.measured_at,
            source=payload.source,
            is_simulated=payload.is_simulated,
        )
    except Mode2InFlightError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={
                "Retry-After": str(exc.retry_after_seconds),
                "X-Aegis-Error-Code": exc.code,
            },
        ) from exc
    except (Mode2IdempotencyConflictError, Mode2LeaseLostError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={
                "X-Aegis-Error-Code": exc.code,
            },
        ) from exc
    except Mode2TriggerValidationError as exc:
        err_status = (
            status.HTTP_400_BAD_REQUEST
            if exc.code == "mode2_invalid_timestamp"
            else status.HTTP_422_UNPROCESSABLE_ENTITY
        )
        raise HTTPException(
            status_code=err_status,
            detail=exc.to_error_detail(),
            headers={
                "X-Aegis-Error-Code": exc.code,
            },
        ) from exc

    if not updated_ep:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No active Mode 2 episode found for cycle '{resolved_cycle_id}'.",
        )
    if getattr(updated_ep, "_idempotent_replay", False):
        response.headers["X-Aegis-Idempotent-Replay"] = "true"
    summary_resp = _build_mode2_summary_response(updated_ep)
    # P1-4: Attach authoritative Backend monitoring_directive so Phone/Watch NEVER invent cadence locally
    server_now = _to_utc_datetime(now_provider()) or datetime.now(timezone.utc)
    summary_resp.monitoring_directive = WatchMonitoringDirective.model_validate(
        mode2_svc.build_watch_monitoring_directive(
            cycle_id=resolved_cycle_id,
            as_of=server_now,
        )
    )
    return summary_resp


@router.get(
    "/monitoring/directive",
    response_model=WatchMonitoringDirective,
    summary="Get authoritative smartwatch monitoring directive for an active medical cycle (S4-C)",
    description=(
        "Computes the authoritative Watch monitoring cadence, read-only observation threshold bounds, "
        "spot SpO2 request state, and pending workout confirmation directive strictly from existing "
        "Mode 2 episode, WorkoutSession, and personalized threshold state."
    ),
)
def get_watch_monitoring_directive_endpoint(
    cycle_id: Optional[str] = Query(default=None, min_length=3, max_length=64),
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:read")),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> WatchMonitoringDirective:
    if cycle_id:
        cycle = verify_cycle_access_for_session(db, session, cycle_id)
        resolved_cycle_id = cycle.cycle_id
    else:
        session_patient_id = getattr(session, "patient_id", None)
        if not session_patient_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Query parameter 'cycle_id' is required when not authenticated with a patient DeviceSession.",
            )
        active_cycle = MedicalCycleRepository(db).get_active_for_patient(session_patient_id)
        if active_cycle is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No active medical cycle found for authenticated patient '{session_patient_id}'.",
            )
        cycle = verify_cycle_access_for_session(db, session, active_cycle.cycle_id)
        resolved_cycle_id = cycle.cycle_id

    mode2_svc = Mode2VitalsMonitoringService(db=db, now_provider=now_provider)
    server_now = _to_utc_datetime(now_provider()) or datetime.now(timezone.utc)
    # P2-4: Non-active cycles (completed, archived, pending_reassessment) must NEVER emit active operational directives
    if cycle.status != "active":
        thresholds = mode2_svc.resolve_thresholds(resolved_cycle_id)
        return WatchMonitoringDirective.model_validate(
            {
                "cycle_id": resolved_cycle_id,
                "mode": "normal",
                "hr_upload_cadence_seconds": 300,
                "hr_observation_enabled": False,
                "activation_gate_status": "cycle_not_active",
                "observation_thresholds": {
                    "min_bpm": int(thresholds["min_pessimum_bpm"]),
                    "max_bpm": int(thresholds["max_pessimum_bpm"]),
                    "spike_delta_bpm": int(thresholds["max_spike_delta_bpm"]),
                    "critical_low_bpm": int(thresholds["critical_bradycardia_bpm"]),
                    "critical_high_bpm": int(thresholds["critical_tachycardia_bpm"]),
                    "source": str(thresholds.get("source") or "fallback"),
                    "reference_baseline_bpm": None,
                    "reference_baseline_source": "unavailable",
                    "reference_baseline_origin": None,
                    "authoritative_parameters_available": False,
                },
                "authoritative_baseline_bpm": None,
                "authoritative_baseline_source": "unavailable",
                "authoritative_parameters_available": False,
                "request_spo2": False,
                "spo2_request_id": None,
                "active_episode_id": None,
                "active_session_id": None,
                "workout_confirmation": None,
                "generated_at_utc": server_now.isoformat(),
            }
        )
    return WatchMonitoringDirective.model_validate(
        mode2_svc.build_watch_monitoring_directive(
            cycle_id=resolved_cycle_id,
            as_of=server_now,
        )
    )


@router.get(
    "/mode2/active",
    response_model=Optional[Mode2EpisodeSummaryResponse],
    summary="Retrieve active Mode 2 episode for medical cycle",
)
def get_mode2_active_episode_endpoint(
    cycle_id: Optional[str] = Query(default=None, min_length=3, max_length=64),
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:read")),
) -> Optional[Mode2EpisodeSummaryResponse]:
    if cycle_id:
        cycle = verify_cycle_access_for_session(db, session, cycle_id)
        resolved_cycle_id = cycle.cycle_id
    else:
        session_patient_id = getattr(session, "patient_id", None)
        if not session_patient_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Query parameter 'cycle_id' is required when not authenticated with a patient DeviceSession.",
            )
        active_cycle = MedicalCycleRepository(db).get_active_for_patient(session_patient_id)
        if active_cycle is None:
            return None
        cycle = verify_cycle_access_for_session(db, session, active_cycle.cycle_id)
        resolved_cycle_id = cycle.cycle_id

    mode2_svc = Mode2VitalsMonitoringService(db=db)
    active_ep = mode2_svc.get_active_episode(resolved_cycle_id)
    if not active_ep:
        return None
    return _build_mode2_summary_response(active_ep)


@router.get(
    "/mode2/history",
    response_model=List[Mode2EpisodeSummaryResponse],
    summary="Retrieve full Mode 2 episode history for medical cycle",
)
def get_mode2_episode_history_endpoint(
    cycle_id: str = Query(..., min_length=3, max_length=64),
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:read")),
) -> List[Mode2EpisodeSummaryResponse]:
    verify_cycle_access_for_session(db, session, cycle_id)
    mode2_svc = Mode2VitalsMonitoringService(db=db)
    episodes = mode2_svc.get_episode_history(cycle_id)
    return [_build_mode2_summary_response(ep) for ep in episodes]


@router.post(
    "/mode2/workout-finish",
    summary="Complete active workout session and transition to recovery",
    description="Transitions an active workout session to recovering status, matching client finishWorkout.",
)
def finish_mode2_workout_endpoint(
    payload: Optional[Mode2WorkoutFinishRequest] = None,
    cycle_id: Optional[str] = Query(default=None, min_length=3, max_length=64),
    session_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:write")),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> Dict[str, Any]:
    resolved_cycle_id = (payload.cycle_id if payload and payload.cycle_id else None) or cycle_id
    if not resolved_cycle_id:
        session_patient_id = getattr(session, "patient_id", None)
        if session_patient_id:
            active_cycle = MedicalCycleRepository(db).get_active_for_patient(session_patient_id)
            if active_cycle is not None:
                resolved_cycle_id = active_cycle.cycle_id
    if not resolved_cycle_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cycle_id is required either in payload body or query parameter.",
        )
    resolved_session_id = (payload.session_id if payload and payload.session_id else None) or session_id
    verify_cycle_access_for_session(db, session, resolved_cycle_id)
    mode2_svc = Mode2VitalsMonitoringService(db=db, now_provider=now_provider)
    try:
        ws = mode2_svc.complete_workout_session(resolved_cycle_id, session_id=resolved_session_id)
    except Mode2IdempotencyConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={"X-Aegis-Error-Code": exc.code},
        ) from exc
    return {
        "status": "success",
        "message": "Workout session completed, transitioned to recovery.",
        "session_id": ws.session_id if ws else resolved_session_id,
        "workout_status": ws.status if ws else "recovering",
    }


@router.get(
    "/workout/session/{session_id}/telemetry",
    response_model=WorkoutSessionTelemetryResponse,
    summary="Get authoritative full-session telemetry and statistics for a WorkoutSession (HR-03)",
    description=(
        "Returns the complete, session-isolated, deduplicated valid HR telemetry series and "
        "full-session MIN / AVG / MAX statistics for the requested WorkoutSession. "
        "Strictly excludes previous workouts, Normal, Recovery, historical Health Connect, "
        "simulated, and invalid/0 BPM measurements, with no rolling window truncation."
    ),
)
def get_workout_session_telemetry_endpoint(
    session_id: str,
    cycle_id: str = Query(..., min_length=3, max_length=64),
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("vitals:read")),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> WorkoutSessionTelemetryResponse:
    verify_cycle_access_for_session(db, session, cycle_id)
    server_now = _to_utc_datetime(now_provider()) or datetime.now(timezone.utc)

    # Refresh workout timeout state cleanly via existing authoritative service.
    mode2_svc = Mode2VitalsMonitoringService(db=db, now_provider=now_provider)
    mode2_svc.get_active_workout_session(cycle_id, as_of=server_now)

    ws = WorkoutSessionRepository(db).get(session_id)
    if ws is None or ws.cycle_id != cycle_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"WorkoutSession '{session_id}' not found in medical cycle '{cycle_id}'.",
        )

    ws_start_utc = _to_utc_datetime(ws.anomaly_detected_at) or _to_utc_datetime(ws.created_at) or server_now
    ws_confirmed_utc = _to_utc_datetime(ws.activity_confirmed_at)
    ws_end_utc = _to_utc_datetime(ws.workout_completed_at)

    meas_repo = HealthMeasurementRepository(db)
    raw_rows = meas_repo.list_by_session(session_id, include_deleted=False)

    seen_external_ids: set[str] = set()
    seen_time_pulse_keys: set[tuple[int, int]] = set()
    points: List[WorkoutSessionTelemetryPoint] = []

    for rec in raw_rows:
        if rec.cycle_id != cycle_id or rec.session_id != session_id:
            continue
        if rec.is_historical or rec.is_simulated:
            continue
        src_str = (rec.source or "").strip().lower()
        if src_str in ("test_chip", "simulated"):
            continue
        if (rec.phase or "").strip().lower() != "workout":
            continue
        if rec.pulse is None or rec.pulse < 20 or rec.pulse > 300:
            continue

        ing_mode = _resolve_record_ingestion_mode(rec)
        if ing_mode in ("historical", "sync_backfill"):
            continue

        meas_utc = _to_utc_datetime(rec.measured_at)
        if meas_utc is None:
            continue
        if meas_utc < ws_start_utc:
            continue
        if ws_end_utc is not None and meas_utc > ws_end_utc:
            continue

        meta = rec.raw_metadata if isinstance(rec.raw_metadata, dict) else {}
        ext_id_raw = meta.get("external_record_id") or meta.get("idempotency_key") or meta.get("hc_record_id")
        ext_id = str(ext_id_raw).strip() if ext_id_raw is not None and str(ext_id_raw).strip() else None
        if ext_id is not None:
            if ext_id in seen_external_ids:
                continue
            seen_external_ids.add(ext_id)

        ts_ms = int(round(meas_utc.timestamp() * 1000))
        tp_key = (ts_ms, int(rec.pulse))
        if tp_key in seen_time_pulse_keys:
            continue
        seen_time_pulse_keys.add(tp_key)

        points.append(
            WorkoutSessionTelemetryPoint(
                measured_at_utc=meas_utc,
                pulse=int(rec.pulse),
                external_record_id=ext_id,
                source=rec.source or "watch_sensor",
            )
        )

    points.sort(key=lambda p: p.measured_at_utc)

    total_valid = len(points)
    min_bpm: Optional[int] = None
    avg_bpm: Optional[int] = None
    avg_bpm_exact: Optional[float] = None
    max_bpm: Optional[int] = None
    last_measured_at_utc: Optional[datetime] = None

    if total_valid > 0:
        pulses = [p.pulse for p in points]
        min_bpm = min(pulses)
        max_bpm = max(pulses)
        exact_mean = Decimal(sum(pulses)) / Decimal(total_valid)
        avg_bpm = int(exact_mean.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        avg_bpm_exact = float(exact_mean.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        last_measured_at_utc = points[-1].measured_at_utc

    return WorkoutSessionTelemetryResponse(
        session_id=ws.session_id,
        cycle_id=ws.cycle_id,
        status=ws.status,
        started_at_utc=ws_start_utc,
        activity_confirmed_at_utc=ws_confirmed_utc,
        workout_completed_at_utc=ws_end_utc,
        total_valid_count=total_valid,
        min_bpm=min_bpm,
        avg_bpm=avg_bpm,
        avg_bpm_exact=avg_bpm_exact,
        max_bpm=max_bpm,
        last_measured_at_utc=last_measured_at_utc,
        generated_at_utc=server_now,
        points=points,
    )

