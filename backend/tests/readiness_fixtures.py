"""
Shared test helpers for seeding mandatory C4-E.4 Clinical Readiness prerequisites
(Baseline Vitals and Verified Laboratory Biomarkers) through real production
repositories and services without bypassing validation or weakening clinical gates.
"""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.repositories.measurement_repository import HealthMeasurementRepository
from app.services.primary_consilium_service import PrimaryConsiliumService


DEFAULT_BASELINE_VITALS: Dict[str, int] = {
    "systolic": 120,
    "diastolic": 78,
    "pulse": 66,
    "spo2": 98,
}

DEFAULT_VERIFIED_LABS: Dict[str, Any] = {
    "hemoglobin": "146 g/L",
    "ferritin": "54 ng/mL",
    "glucose": "4.9 mmol/L",
}


def seed_baseline_vitals(
    db: Session,
    cycle_id: str,
    *,
    measured_at: Optional[datetime] = None,
    systolic: int = DEFAULT_BASELINE_VITALS["systolic"],
    diastolic: int = DEFAULT_BASELINE_VITALS["diastolic"],
    pulse: int = DEFAULT_BASELINE_VITALS["pulse"],
    spo2: int = DEFAULT_BASELINE_VITALS["spo2"],
    source: str = "manual_input",
    note: str = "baseline_vitals",
    phase: str = "standby",
) -> None:
    """
    Seeds a genuine, physiologically valid Baseline Vitals record (SYS, DIA, PULSE, SpO2)
    via HealthMeasurementRepository.create_batch so full schema validation and encryption run.
    """
    ts = measured_at or datetime(2026, 10, 1, 8, 0, 0, tzinfo=timezone.utc)
    repo = HealthMeasurementRepository(db)
    repo.create_batch(
        default_cycle_id=cycle_id,
        measurements=[
            {
                "systolic": systolic,
                "diastolic": diastolic,
                "pulse": pulse,
                "spo2": spo2,
                "measured_at": ts,
                "source": source,
                "is_simulated": False,
                "is_historical": False,
                "phase": phase,
                "note": note,
            }
        ],
    )


def seed_verified_labs(
    db: Session,
    cycle_id: str,
    *,
    shared_labs_table: Optional[Dict[str, Any]] = None,
    created_at: Optional[datetime] = None,
    seed_baseline_ledger: bool = True,
) -> None:
    """
    Seeds confirmed laboratory biomarkers via PrimaryConsiliumService.save_preparatory_ocr_labs
    so the real laboratory ledger and C4-E.4 readiness evaluation are satisfied.
    """
    svc = PrimaryConsiliumService(db=db)
    svc.save_preparatory_ocr_labs(
        cycle_id=cycle_id,
        shared_labs_table=dict(shared_labs_table or DEFAULT_VERIFIED_LABS),
        created_at=created_at,
    )
    if seed_baseline_ledger:
        from app.services.lab_revision_consilium_service import (
            LabRevisionConsiliumService,
        )

        LabRevisionConsiliumService(db=db)._ensure_baseline_ledger_seeded(cycle_id)


def seed_clinical_readiness(
    db: Session,
    cycle_id: str,
    *,
    seed_vitals: bool = True,
    seed_labs: bool = True,
    measured_at: Optional[datetime] = None,
    labs_created_at: Optional[datetime] = None,
    shared_labs_table: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Seeds Baseline Vitals and/or Confirmed Verified Labs for `cycle_id` using real repositories.
    Pass `seed_labs=False` when the test already provides its own laboratory records.
    """
    if seed_vitals:
        seed_baseline_vitals(db, cycle_id, measured_at=measured_at)
    if seed_labs:
        seed_verified_labs(
            db,
            cycle_id,
            shared_labs_table=shared_labs_table,
            created_at=labs_created_at,
        )
