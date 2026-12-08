"""
Shared HR-03A test fixture helpers for TD-01 and Backend regression tests.

Strictly satisfies the authoritative HR-03A Monitoring Activation Gate contract
(persisted Primary/NEO Consilium report + ATHENA Stage 1 `initial_greeting` +
Stage 2 `first_planned_question` ordered >= Stage 1) via `ModelReportRepository`
without weakening or bypassing the production gate.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.repositories.report_repository import ModelReportRepository
from app.schemas.privacy import PrivacyLevel


def seed_athena_two_stage_activation(
    db: Session,
    cycle_id: str,
    *,
    at_time: Optional[datetime] = None,
    model: str = "gemini-4-hydrogen",
    include_chief_if_missing: bool = False,
    include_anchor_if_missing: bool = False,
    commit: bool = True,
) -> None:
    """
    Persists authentic HR-03A Stage 1 (`initial_greeting`) and Stage 2
    (`first_planned_question`) `athena_chat_turn` records for `cycle_id` so
    post-initialization Mode 2 / automation / journal / wellness tests operate
    under the active production contract.

    Idempotent: skips any record already present on `cycle_id`.
    Uses `ModelReportRepository.create_next_version` so ORM AEAD encryption
    and version monotonicity work identically on encrypted and plaintext DBs.
    """
    clean_cycle = cycle_id.strip()
    base_dt = at_time or datetime.now(timezone.utc)
    if base_dt.tzinfo is None:
        base_dt = base_dt.replace(tzinfo=timezone.utc)
    else:
        base_dt = base_dt.astimezone(timezone.utc)

    repo = ModelReportRepository(db)

    if include_chief_if_missing:
        existing_chief = repo.list_server_only(
            cycle_id=clean_cycle,
            report_type="chief_physician_internal",
        )
        if not existing_chief:
            repo.create_next_version(
                cycle_id=clean_cycle,
                model="gemini-4-argon",
                report_type="chief_physician_internal",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "agent_role": "chief_physician",
                    "vitals_thresholds": {
                        "min_pessimum_bpm": 45,
                        "max_pessimum_bpm": 115,
                        "max_spike_delta_bpm": 25,
                    },
                },
                commit=False,
            )

    existing_turns = repo.list_server_only(
        cycle_id=clean_cycle,
        report_type="athena_chat_turn",
    )
    expected_s1_idem = f"athena_init_greeting_{clean_cycle}"
    expected_s2_idem = f"first_planned_q_{clean_cycle}"

    has_s1 = any(
        isinstance(r.content, dict)
        and (
            r.content.get("event_type") == "initial_greeting"
            or r.content.get("idempotency_key") == expected_s1_idem
        )
        and bool(str(r.content.get("message_id") or "").strip())
        and bool(str(r.content.get("reply") or "").strip())
        for r in existing_turns
    )
    has_s2 = any(
        isinstance(r.content, dict)
        and (
            r.content.get("event_type") == "first_planned_question"
            or r.content.get("idempotency_key") == expected_s2_idem
        )
        and bool(str(r.content.get("message_id") or "").strip())
        and bool(str(r.content.get("reply") or "").strip())
        for r in existing_turns
    )

    t1 = base_dt
    t2 = base_dt + timedelta(seconds=30)

    if not has_s1:
        repo.create_next_version(
            cycle_id=clean_cycle,
            model=model,
            report_type="athena_chat_turn",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "event_type": "initial_greeting",
                "idempotency_key": expected_s1_idem,
                "message_id": f"msg_s1_{clean_cycle}",
                "reply": "Здравствуйте! Я Афина, ваш медицинский куратор.",
                "created_at": t1.isoformat(),
            },
            commit=False,
        )

    if not has_s2:
        repo.create_next_version(
            cycle_id=clean_cycle,
            model=model,
            report_type="athena_chat_turn",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "event_type": "first_planned_question",
                "idempotency_key": expected_s2_idem,
                "message_id": f"msg_s2_{clean_cycle}",
                "reply": "Расскажите, как вы себя чувствуете сегодня?",
                "created_at": t2.isoformat(),
            },
            commit=False,
        )

    if include_anchor_if_missing:
        existing_anchor = repo.list_server_only(
            cycle_id=clean_cycle,
            report_type="athena_schedule_anchor",
        )
        if not existing_anchor:
            repo.create_next_version(
                cycle_id=clean_cycle,
                model="system_scheduler",
                report_type="athena_schedule_anchor",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "anchor_timestamp_utc": t1.isoformat(),
                    "source": "first_planned_question",
                },
                commit=False,
            )

    if commit:
        db.commit()


def seed_authoritative_hr_baseline(
    db: Session,
    patient_id: str,
    cycle_id: str,
    *,
    baseline_bpm: int = 61,
    at_time: Optional[datetime] = None,
) -> None:
    """
    Persists an authoritative HR-01 resting heart-rate baseline via
    `ClinicalBaselineService.compute_and_store_watch_baseline` so Mode 2 delta
    triggering uses the authentic HR-01 contract.
    """
    from app.schemas.health import ClinicalBaselineHrSample
    from app.services.clinical_baseline_service import ClinicalBaselineService

    ref_dt = at_time or datetime.now(timezone.utc)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
    else:
        ref_dt = ref_dt.astimezone(timezone.utc)

    w_end = ref_dt - timedelta(minutes=10)
    w_start = w_end - timedelta(hours=22)
    samples = [
        ClinicalBaselineHrSample(
            bpm=int(baseline_bpm),
            measured_at=w_start + timedelta(hours=i * 2),
            sample_id=f"hc_base_{cycle_id}_{i}",
            data_origin="com.sec.android.app.shealth",
        )
        for i in range(12)
    ]
    baseline_svc = ClinicalBaselineService(db, now_provider=lambda: w_end)
    baseline_svc.compute_and_store_watch_baseline(
        patient_id=patient_id,
        cycle_id=cycle_id,
        samples=samples,
        window_start_utc=w_start,
        window_end_utc=w_end,
        samsung_average_hr_bpm=float(baseline_bpm),
        samsung_average_source="health_connect_aggregate",
    )

