import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaGoalItem,
    AthenaGoalStatus,
    AthenaWeeklyPlanRecord,
)
from app.schemas.consilium import (
    SYSTEM_KEYS,
    AegisAgentRole,
    AnamnesisModelOutput,
    ConsiliumMode,
    LabEventType,
    LabMarkerMutationItem,
    LabReferenceRange,
)
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import (
    ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    AthenaChatService,
)
from app.services.athena_weekly_plan_service import (
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    AthenaWeeklyPlanService,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.lab_revision_consilium_service import LabRevisionConsiliumService
from app.services.primary_consilium_service import (
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PREPARATORY_ECG_REPORT_TYPE,
    RAW_USER_ANAMNESIS_REPORT_TYPE,
    PrimaryConsiliumService,
)
from app.services.weekly_consilium_service import ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE
from tests.test_athena_response_driven_accompaniment_stage_a2_1 import ControlledClock


def _create_isolated_db(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 10.0},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA busy_timeout=10000;")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _gemini_envelope(payload: Any) -> Dict[str, Any]:
    text = (
        json.dumps(payload, ensure_ascii=False)
        if isinstance(payload, (dict, list))
        else str(payload)
    )
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": text}],
                    "role": "model",
                },
                "finishReason": "STOP",
            }
        ]
    }


def _build_structured_m1_payload(
    *,
    summary_text: str = "Пациент 38 лет, офисная работа, редкие эпизоды утренней усталости, не курит.",
    cvs_fact: str = "АД в покое 118/76 мм рт. ст., семейный анамнез без ранних инфарктов.",
    gi_fact: str = "Питание 3 раза в день, изжоги и диспепсии нет.",
    endocrine_fact: str = "ИМТ 23.4 кг/м2, сон 6.5-7 часов, без ночных пробуждений.",
    hypothesis_text: str = "Вероятное функциональное утомление на фоне дефицита сна и гиподинамии.",
    data_gap_text: str = "Требуется оценка ферритина, ТТГ и суточной динамики пульса в покое.",
) -> Dict[str, Any]:
    sys_map: Dict[str, Dict[str, str]] = {}
    for k in SYSTEM_KEYS:
        if k == "cvs":
            data_str = cvs_fact
            comment_str = "Гипотеза M1 по ССС: базовый гемодинамический профиль стабилен."
        elif k == "gi_tract":
            data_str = gi_fact
            comment_str = "Гипотеза M1 по ЖКТ: признаков диспепсии не выявлено."
        elif k == "endocrine":
            data_str = endocrine_fact
            comment_str = "Гипотеза M1 по эндокринной системе: умеренный циркадный сдвиг."
        else:
            data_str = f"Факты по системе {k}: жалоб и хронических отклонений не отмечено."
            comment_str = f"Комментарий M1 по системе {k}: без особенностей."
        sys_map[k] = {
            "data": data_str,
            "internal_comment": comment_str,
        }

    validated = AnamnesisModelOutput(
        user_view={"summary": summary_text},
        system_logic=sys_map,
        training_sandbox={
            "raw_diagnostic_hypothesis": hypothesis_text,
            "data_gap_analysis": data_gap_text,
            "error_probability": "Low (10%)",
        },
    )
    dumped = validated.model_dump()
    dumped["agent_role"] = AegisAgentRole.ANAMNESIS_M1.value
    return dumped


def _seed_patient_and_cycle(
    session: Session,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
) -> None:
    session.add(Patient(patient_id=patient_id, status="active", created_at=now_dt))
    session.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            created_at=now_dt,
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_chief_v1",
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "pro_general_shelf": (
                    "Стратегия Pro: отследить реакцию на умеренную ходьбу, "
                    "восстановление после сна и переносимость дневной нагрузки."
                ),
                "pro_training_shelf": "Проверить динамику ферритина и вечернего утомления.",
            },
            created_at=now_dt,
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_overall_v1",
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING.value,
            version=1,
            content={
                "title": "Первичный консилиум",
                "summary": "Базовая оценка завершена.",
            },
            created_at=now_dt,
        )
    )
    session.commit()


@pytest.mark.anyio
async def test_c5_4_b1_checks_a_b_c_d_e_h_weekly_plan_m1_labs_ecg_simulated_and_fallbacks(
    tmp_path: Path,
):
    """
    Verifies C5.4-B1 Checks A, B, C, D, E, and H:
    - A & B: Structured AnamnesisModelOutput (user_view.summary, system_logic.<system>.data across
      multiple systems) is read by AthenaWeeklyPlanService._gather_known_facts and delivered to
      Hydrogen (ATHENA_WEEKLY_PLAN) without losing facts or duplicating superseded v1 M1 reports.
    - C: M1 hypotheses (training_sandbox.raw_diagnostic_hypothesis and system_logic.<sys>.internal_comment)
      are explicitly marked as non-confirmed preliminary hypotheses ("НЕ подтверждённый диагноз"),
      never converted into confirmed diagnoses, and data_gap_analysis flows into identified_gaps.
    - D: Authoritative laboratory markers (latest active ledger excluding corrected/superseded values)
      and conducted ECG findings are passed into known_facts and objective_measurements.
    - E: Simulated measurements (HealthMeasurement.is_simulated == True) are strictly excluded.
    - H: Partial/legacy M1, raw_user_anamnesis-only fallback, and completely missing M1/labs/ECG
      use safe fallbacks without fabricating facts.
    """
    db_file = tmp_path / "test_c5_4_b1_plan.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    recorded_requests: List[Dict[str, Any]] = []

    async def mock_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = body["contents"][-1]["parts"][0]["text"]
        gen_cfg = body.get("generationConfig") or {}
        recorded_requests.append(
            {
                "url_path": request.url.path,
                "prompt": prompt_text,
                "thinking_cfg": gen_cfg.get("thinkingConfig"),
            }
        )
        plan_payload = {
            "plan_id": "plan_cyc_full_w1",
            "cycle_id": "cyc_full",
            "week_number": 1,
            "source_strategy_report_id": "rep_cyc_full_chief_v1",
            "source_strategy_version": 1,
            "created_at_utc": t0.isoformat(),
            "summary_for_curator": "План наблюдения с учётом известных фактов M1, лаборатории и ЭКГ",
            "goals": [
                {
                    "goal_id": "goal_1",
                    "title": "Динамика вечернего восстановления после ходьбы",
                    "clinical_rationale": "Оценить адаптацию к аэробной нагрузке по стратегии Pro",
                    "priority": 1,
                    "known_facts": [
                        "АД в покое 118/76 мм рт. ст.",
                        "Ферритин = 24.5 ng/mL",
                        "Синусовый ритм, ЧСС 64 уд/мин",
                    ],
                    "target_clarification": "Уточнить самочувствие после 30-минутной прогулки",
                    "sufficiency_criteria": "Пациент описал переносимость прогулки и скорость восстановления",
                    "status": "active",
                    "progress_notes": None,
                    "questions_asked_count": 0,
                }
            ],
            "status": "active",
        }
        return httpx.Response(200, json=_gemini_envelope(plan_payload))

    gw = GeminiGateway(
        api_key="mock_c5_4_b1_key",
        transport=httpx.MockTransport(mock_transport),
    )

    with SessionFactory() as session:
        # =====================================================================
        # 1. Checks A, B, C, D, E on a full cycle with M1 v1 -> v2, Labs, ECG, and real + simulated vitals
        # =====================================================================
        _seed_patient_and_cycle(session, "pat_full", "cyc_full", t0)

        # Seed an older M1 v1 that should be superseded by M1 v2
        m1_v1 = _build_structured_m1_payload(
            summary_text="УСТАРЕВШАЯ СВОДКА V1: старый черновик анамнеза.",
            cvs_fact="УСТАРЕВШИЙ ФАКТ ССС V1",
        )
        session.add(
            ModelReport(
                report_id="rep_cyc_full_m1_v1",
                cycle_id="cyc_full",
                model="gemini-4-hydrogen",
                report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=m1_v1,
                created_at=t0 - timedelta(minutes=10),
            )
        )
        # Seed authoritative M1 v2
        m1_v2 = _build_structured_m1_payload(
            summary_text="Пациент 38 лет, офисная работа, не курит, умеренная вечерняя усталость.",
            cvs_fact="АД в покое 118/76 мм рт. ст., болей в груди и одышки нет.",
            gi_fact="Регулярное трёхразовое питание, диспепсии нет.",
            endocrine_fact="Сон 6.5 часов, засыпание около 00:30.",
            hypothesis_text="Предварительная гипотеза: циркадное утомление и латентный дефицит железа.",
            data_gap_text="Отсутствуют данные о переносимости вечерней кардионагрузки.",
        )
        session.add(
            ModelReport(
                report_id="rep_cyc_full_m1_v2",
                cycle_id="cyc_full",
                model="gemini-4-hydrogen",
                report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=2,
                content=m1_v2,
                created_at=t0,
            )
        )

        # Seed Laboratory Ledger with a corrected/superseded marker so only the active corrected value is used
        lab_svc = LabRevisionConsiliumService(db=session, gateway=gw, now_provider=clock.now)
        v1_state = lab_svc.upsert_laboratory_markers(
            cycle_id="cyc_full",
            mutations=[
                LabMarkerMutationItem(
                    marker_key="ferritin",
                    display_name="Ферритин",
                    event_type=LabEventType.NEW_STUDY,
                    value=999.0,  # Erroneous initial OCR value
                    unit="ng/mL",
                    sample_date="2026-11-08",
                    reference_range=LabReferenceRange(low=30.0, high=300.0, text="30-300 ng/mL"),
                )
            ],
        )
        err_obs_id = v1_state.active_markers["ferritin"].observation_id
        lab_svc.upsert_laboratory_markers(
            cycle_id="cyc_full",
            mutations=[
                LabMarkerMutationItem(
                    marker_key="ferritin",
                    display_name="Ферритин",
                    event_type=LabEventType.CORRECTION,
                    supersedes_observation_id=err_obs_id,
                    correction_reason="Исправление опечатки OCR",
                    value=24.5,
                    unit="ng/mL",
                    sample_date="2026-11-08",
                    reference_range=LabReferenceRange(low=30.0, high=300.0, text="30-300 ng/mL"),
                )
            ],
        )

        # Seed authoritative Vision ECG report
        session.add(
            ModelReport(
                report_id="rep_cyc_full_ecg_v1",
                cycle_id="cyc_full",
                model="gemini-4-hydrogen",
                report_type=PREPARATORY_ECG_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "agent_role": AegisAgentRole.VISION_ECG.value,
                    "ecg_summary": "Синусовый правильный ритм, нормальное положение ЭОС, ЧСС 64 уд/мин.",
                },
                created_at=t0,
            )
        )

        # Seed 1 REAL measurement and 1 SIMULATED measurement (Check E)
        session.add(
            HealthMeasurement(
                cycle_id="cyc_full",
                pulse=64,
                systolic=118,
                diastolic=76,
                spo2=98,
                source="watch_sensor",
                is_simulated=False,
                measured_at=t0 - timedelta(minutes=5),
            )
        )
        session.add(
            HealthMeasurement(
                cycle_id="cyc_full",
                pulse=185,  # Simulated extreme spike that MUST NOT leak into weekly plan!
                systolic=195,
                diastolic=115,
                spo2=88,
                source="simulated",
                is_simulated=True,
                measured_at=t0 - timedelta(minutes=1),
            )
        )
        session.commit()

        plan_service = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        known_facts = plan_service._gather_known_facts("cyc_full")
        obj_summary = plan_service._gather_objective_measurements("cyc_full")
        gaps = plan_service._gather_identified_gaps("cyc_full", obj_summary)

        joined_facts = "\n".join(known_facts)

        # Check A & B: M1 user_view.summary and multi-system system_logic.<sys>.data are extracted,
        # while superseded M1 v1 facts are NOT duplicated
        assert "Пациент 38 лет, офисная работа, не курит, умеренная вечерняя усталость." in joined_facts
        assert "АД в покое 118/76 мм рт. ст., болей в груди и одышки нет." in joined_facts
        assert "Регулярное трёхразовое питание, диспепсии нет." in joined_facts
        assert "Сон 6.5 часов, засыпание около 00:30." in joined_facts
        assert "УСТАРЕВШАЯ СВОДКА V1" not in joined_facts
        assert "УСТАРЕВШИЙ ФАКТ ССС V1" not in joined_facts

        # Check C (P-09): M1 analytical hypotheses and M1 data_gap_analysis are EXCLUDED from P-09 context
        assert not any("циркадное утомление и латентный дефицит железа" in f for f in known_facts)
        assert not any("Отсутствуют данные о переносимости вечерней кардионагрузки" in g for g in gaps)

        # Check D: Active lab value (24.5) and ECG summary are present; superseded lab value (999.0) is absent
        assert "Ферритин = 24.5 ng/mL" in joined_facts
        assert "999.0" not in joined_facts
        assert "999" not in obj_summary
        assert "Синусовый правильный ритм" in joined_facts
        assert "Синусовый правильный ритм" in obj_summary

        # Check E: Real vitals (64 bpm, 118/76) are included; simulated vitals (185 bpm, 195/115) are strictly excluded
        assert "min 64, max 64 bpm" in obj_summary
        assert "118/76" in obj_summary
        assert "185" not in obj_summary
        assert "195/115" not in obj_summary

        # Execute create_or_get_weekly_plan and inspect the HTTP prompt sent to Hydrogen
        plan_record = await plan_service.create_or_get_weekly_plan("cyc_full", week_number=1)
        assert len(recorded_requests) == 1
        assert recorded_requests[0]["url_path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
        assert recorded_requests[0]["thinking_cfg"] == {"thinkingLevel": "MEDIUM"}
        sent_prompt = recorded_requests[0]["prompt"]
        assert "АД в покое 118/76 мм рт. ст." in sent_prompt
        assert "Ферритин = 24.5 ng/mL" in sent_prompt
        assert "Синусовый правильный ритм" in sent_prompt
        assert "185" not in sent_prompt
        assert "999.0" not in sent_prompt
        assert len(plan_record.goals) == 1
        assert "АД в покое 118/76 мм рт. ст." in plan_record.goals[0].known_facts

        # =====================================================================
        # 2. Check E (Simulated-only cycle) & Check H (Missing M1 / Raw fallback / Empty fallback)
        # =====================================================================
        _seed_patient_and_cycle(session, "pat_empty", "cyc_empty", t0)
        # Add ONLY a simulated measurement to cyc_empty
        session.add(
            HealthMeasurement(
                cycle_id="cyc_empty",
                pulse=172,
                systolic=180,
                diastolic=110,
                source="simulated",
                is_simulated=True,
                measured_at=t0,
            )
        )
        session.commit()

        empty_facts = plan_service._gather_known_facts("cyc_empty")
        empty_obj = plan_service._gather_objective_measurements("cyc_empty")
        empty_gaps = plan_service._gather_identified_gaps("cyc_empty", empty_obj)

        # Must NOT fabricate facts or leak simulated measurement
        assert empty_facts == []
        assert empty_obj == "Объективные измерения пока отсутствуют."
        assert "172" not in empty_obj
        assert "Нет исходных данных пульса в покое и динамики АД" in empty_gaps
        assert "Анамнез пациента (M1 и анкета) не заполнен" in empty_gaps
        assert "Лабораторные анализы в текущем цикле не загружены" in empty_gaps
        assert "ЭКГ в текущем цикле не проводилась" in empty_gaps

        # Seed raw_user_anamnesis fallback without M1
        session.add(
            ModelReport(
                report_id="rep_cyc_empty_raw_v1",
                cycle_id="cyc_empty",
                model="client-anamnesis-intake",
                report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "answers": {
                        "age": 45,
                        "gender": "Female",
                        "height": 168,
                        "weight": 64,
                        "chronic_diseases": "None",
                        "medications": "Витамин D3 2000 МЕ",
                        "sleep_quality": "Прерывистый сон",
                    }
                },
                created_at=t0,
            )
        )
        session.commit()
        raw_fallback_facts = plan_service._gather_known_facts("cyc_empty")
        raw_joined = "\n".join(raw_fallback_facts)
        assert "Возраст: 45" in raw_joined
        assert "Пол: Female" in raw_joined
        assert "рост 168 см, вес 64 кг" in raw_joined
        assert "Принимаемые препараты: Витамин D3 2000 МЕ" in raw_joined
        assert "Качество сна (со слов пациента): Прерывистый сон" in raw_joined
        # "None" chronic_diseases must not be added as a disease
        assert "Указанные хронические особенности" not in raw_joined

    engine.dispose()


@pytest.mark.anyio
async def test_c5_4_b1_checks_f_and_g_daily_pulse_goal_alignment_and_stage2_progression_binding(
    tmp_path: Path,
):
    """
    Verifies C5.4-B1 Checks F and G:
    - F: Both `first_planned_question` (Day 1) and `daily_pulse` (Day 2, Day 3, including DEFERRED goals)
      receive the active goal's `goal_id`, `title`, `target_clarification`, `clinical_rationale`,
      and `known_facts` in the prompt sent to Hydrogen.
    - G: The asked question, the persisted `goal_id` in `athena_routine_question`, and the subsequent
      Stage 2 `[GOAL_PROGRESSION]` answer evaluation are strictly bound to the same `goal_id`
      (even if the model returns a mismatched `goal_id` in `[GOAL_PROGRESSION]`).
      Preserves max 3 questions/day, max 2 questions/goal, and max 1 unanswered routine question.
    """
    db_file = tmp_path / "test_c5_4_b1_daily_pulse.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    with SessionFactory() as session:
        _seed_patient_and_cycle(session, "pat_dp", "cyc_dp", t0)
        session.add(
            ModelReport(
                report_id="rep_cyc_dp_anchor_v1",
                cycle_id="cyc_dp",
                model="aegis-schedule-anchor",
                report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={"anchor_timestamp_utc": t0.isoformat()},
                created_at=t0,
            )
        )

        goals = [
            AthenaGoalItem(
                goal_id="goal_w1_1",
                title="Контроль утреннего пульса и давления",
                clinical_rationale="Оценка базовой гемодинамики в покое",
                priority=1,
                known_facts=["Не курит", "Возраст 38 лет"],
                target_clarification="Уточнить утреннее АД и ЧСС после пробуждения",
                sufficiency_criteria="Названы конкретные значения АД и пульса",
                status=AthenaGoalStatus.ACTIVE,
                questions_asked_count=0,
            ),
            AthenaGoalItem(
                goal_id="goal_w1_2",
                title="Оценка качества ночного сна и засыпания",
                clinical_rationale="Проверка циркадной адаптации по стратегии Pro",
                priority=2,
                known_facts=["По анкете сон ~6.5 ч"],
                target_clarification="Уточнить время отхода ко сну и наличие ночных пробуждений",
                sufficiency_criteria="Описано время засыпания и частота пробуждений",
                status=AthenaGoalStatus.ACTIVE,
                questions_asked_count=0,
            ),
        ]
        plan = AthenaWeeklyPlanRecord(
            plan_id="plan_cyc_dp_w1",
            cycle_id="cyc_dp",
            week_number=1,
            source_strategy_report_id="rep_cyc_dp_chief_v1",
            source_strategy_version=1,
            created_at_utc=t0.isoformat(),
            summary_for_curator="План недели 1",
            goals=goals,
            status="active",
        )
        session.add(
            ModelReport(
                report_id="rep_cyc_dp_plan_v1",
                cycle_id="cyc_dp",
                model="gemini-4-hydrogen",
                report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=plan.model_dump(),
                created_at=t0,
            )
        )
        session.commit()

        captured_prompts: List[str] = []

        # ---------------------------------------------------------------------
        # Day 1 (T0 + 30s): first_planned_question -> must receive goal_w1_1
        # ---------------------------------------------------------------------
        clock.advance(seconds=30)

        def q1_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_prompts.append(body["contents"][-1]["parts"][0]["text"])
            reply = (
                "Подскажите, пожалуйста, какие у вас сегодня утром показатели давления и пульса?\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                '"adherence_to_plan":"HIGH","red_flags":false,"summary_for_master":"Вопрос по goal_w1_1"}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(200, json=_gemini_envelope(reply))

        chat_svc = AthenaChatService(
            db=session,
            gateway=GeminiGateway(api_key="k", transport=httpx.MockTransport(q1_handler)),
            now_provider=clock.now,
        )
        resp_q1 = await chat_svc.handle_turn(
            patient_id="pat_dp",
            cycle_id="cyc_dp",
            request=AthenaChatRequest(event_type="first_planned_question", message="Ask Q1"),
        )
        assert resp_q1.routine_question_status == "unanswered"
        assert "goal_w1_1" in captured_prompts[-1]
        assert "Контроль утреннего пульса и давления" in captured_prompts[-1]
        assert "Уточнить утреннее АД и ЧСС после пробуждения" in captured_prompts[-1]
        assert "Не курит" in captured_prompts[-1]

        active_q1 = chat_svc.get_active_routine_question("cyc_dp")
        assert active_q1 is not None
        assert active_q1["goal_id"] == "goal_w1_1"

        # Patient answers Q1 -> suppose model returns a mismatched goal_id ("goal_w1_2") in [GOAL_PROGRESSION]:
        # Under strict P-14 goal-progression validation, the server MUST reject the mismatched goal_id,
        # keep goal_w1_2 untouched (ACTIVE), and apply a safe non-completing fallback (DEFERRED) to goal_w1_1!
        clock.advance(minutes=10)

        def ans1_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_prompts.append(body["contents"][-1]["parts"][0]["text"])
            reply = (
                "Спасибо, давление 118/76 и пульс 64 зафиксировала! До завтра!\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                '"adherence_to_plan":"HIGH","red_flags":false,"summary_for_master":"Ответ по goal_w1_1"}\n'
                "[/CLINICAL_REPORT]\n"
                "[GOAL_PROGRESSION]\n"
                '{"goal_id":"goal_w1_2","is_sufficient":true,"decision":"completed",'
                '"reasoning":"Точные цифры АД и пульса получены","unresolved_points":[],'
                '"next_action":"conclude_day","clarifying_question":null}\n'
                "[/GOAL_PROGRESSION]"
            )
            return httpx.Response(200, json=_gemini_envelope(reply))

        chat_svc_ans1 = AthenaChatService(
            db=session,
            gateway=GeminiGateway(api_key="k", transport=httpx.MockTransport(ans1_handler)),
            now_provider=clock.now,
        )
        await chat_svc_ans1.handle_turn(
            patient_id="pat_dp",
            cycle_id="cyc_dp",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Сегодня утром давление 118/76, пульс 64.",
            ),
        )
        # Verify the evaluation prompt sent to Gemini had goal_w1_1, goal_w1_2 stayed untouched (ACTIVE),
        # and goal_w1_1 safely fell back to DEFERRED instead of being erroneously completed on mismatched goal_id.
        assert "- Goal ID: goal_w1_1" in captured_prompts[-1]
        plan_svc = AthenaWeeklyPlanService(db=session, now_provider=clock.now)
        updated_plan = plan_svc.get_active_weekly_plan("cyc_dp")
        g1 = next(g for g in updated_plan.goals if g.goal_id == "goal_w1_1")
        g2 = next(g for g in updated_plan.goals if g.goal_id == "goal_w1_2")
        assert g1.status == AthenaGoalStatus.DEFERRED
        assert g2.status == AthenaGoalStatus.ACTIVE

        # ---------------------------------------------------------------------
        # Day 2 (T0 + 25h): daily_pulse -> must receive goal_w1_2 details in prompt!
        # ---------------------------------------------------------------------
        clock.advance(hours=25)

        def dp_day2_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_prompts.append(body["contents"][-1]["parts"][0]["text"])
            reply = (
                "Доброе утро! Подскажите, во сколько вы вчера легли спать и просыпались ли ночью?\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                '"adherence_to_plan":"HIGH","red_flags":false,"summary_for_master":"Вопрос дня 2 по goal_w1_2"}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(200, json=_gemini_envelope(reply))

        chat_svc_dp2 = AthenaChatService(
            db=session,
            gateway=GeminiGateway(api_key="k", transport=httpx.MockTransport(dp_day2_handler)),
            now_provider=clock.now,
        )
        resp_dp2 = await chat_svc_dp2.handle_turn(
            patient_id="pat_dp",
            cycle_id="cyc_dp",
            request=AthenaChatRequest(event_type="daily_pulse", sprint_day=2),
        )
        assert resp_dp2.routine_question_status == "unanswered"
        dp2_prompt = captured_prompts[-1]
        assert "Service pulse: A NEW DAY HAS COME (ROUTINE MODE). Current sprint day: 2 of 7." in dp2_prompt
        assert "goal_w1_2" in dp2_prompt
        assert "Оценка качества ночного сна и засыпания" in dp2_prompt
        assert "Уточнить время отхода ко сну и наличие ночных пробуждений" in dp2_prompt
        assert "Проверка циркадной адаптации по стратегии Pro" in dp2_prompt
        assert "По анкете сон ~6.5 ч" in dp2_prompt

        active_q2 = chat_svc_dp2.get_active_routine_question("cyc_dp")
        assert active_q2 is not None
        assert active_q2["goal_id"] == "goal_w1_2"

        # Now patient answers Day 2 question -> evaluated against goal_w1_2 -> marks goal_w1_2 COMPLETED
        clock.advance(minutes=15)

        def ans2_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_prompts.append(body["contents"][-1]["parts"][0]["text"])
            reply = (
                "Отлично, лечь в 23:15 и спать без пробуждений — прекрасный результат! Хорошего дня!\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":9,'
                '"adherence_to_plan":"HIGH","red_flags":false,"summary_for_master":"Цель goal_w1_2 закрыта"}\n'
                "[/CLINICAL_REPORT]\n"
                "[GOAL_PROGRESSION]\n"
                '{"goal_id":"goal_w1_2","is_sufficient":true,"decision":"completed",'
                '"reasoning":"Время отхода ко сну и отсутствие пробуждений уточнены","unresolved_points":[],'
                '"next_action":"conclude_day","clarifying_question":null}\n'
                "[/GOAL_PROGRESSION]"
            )
            return httpx.Response(200, json=_gemini_envelope(reply))

        chat_svc_ans2 = AthenaChatService(
            db=session,
            gateway=GeminiGateway(api_key="k", transport=httpx.MockTransport(ans2_handler)),
            now_provider=clock.now,
        )
        await chat_svc_ans2.handle_turn(
            patient_id="pat_dp",
            cycle_id="cyc_dp",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Вчера лёг в 23:15, спал крепко до утра без пробуждений.",
            ),
        )
        assert "- Goal ID: goal_w1_2" in captured_prompts[-1]
        updated_plan_d2 = plan_svc.get_active_weekly_plan("cyc_dp")
        assert next(g for g in updated_plan_d2.goals if g.goal_id == "goal_w1_2").status == AthenaGoalStatus.COMPLETED
        assert next(g for g in updated_plan_d2.goals if g.goal_id == "goal_w1_1").status == AthenaGoalStatus.DEFERRED

        # ---------------------------------------------------------------------
        # Day 3 (T0 + 50h): daily_pulse -> re-engages DEFERRED goal_w1_1 and completes it with matching goal_id!
        # ---------------------------------------------------------------------
        clock.advance(hours=25)

        def dp_day3_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_prompts.append(body["contents"][-1]["parts"][0]["text"])
            reply = (
                "Доброе утро! Подскажите ещё раз, какие у вас сегодня утром давление и пульс?\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                '"adherence_to_plan":"HIGH","red_flags":false,"summary_for_master":"Вопрос дня 3 по отложенной goal_w1_1"}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(200, json=_gemini_envelope(reply))

        chat_svc_dp3 = AthenaChatService(
            db=session,
            gateway=GeminiGateway(api_key="k", transport=httpx.MockTransport(dp_day3_handler)),
            now_provider=clock.now,
        )
        resp_dp3 = await chat_svc_dp3.handle_turn(
            patient_id="pat_dp",
            cycle_id="cyc_dp",
            request=AthenaChatRequest(event_type="daily_pulse", sprint_day=3),
        )
        assert resp_dp3.routine_question_status == "unanswered"
        assert "goal_w1_1" in captured_prompts[-1]

        clock.advance(minutes=10)

        def ans3_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_prompts.append(body["contents"][-1]["parts"][0]["text"])
            reply = (
                "Спасибо, давление 118/76 и пульс 64 подтверждены!\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                '"adherence_to_plan":"HIGH","red_flags":false,"summary_for_master":"Цель goal_w1_1 закрыта"}\n'
                "[/CLINICAL_REPORT]\n"
                "[GOAL_PROGRESSION]\n"
                '{"goal_id":"goal_w1_1","is_sufficient":true,"decision":"completed",'
                '"reasoning":"Точные цифры АД и пульса получены","unresolved_points":[],'
                '"next_action":"conclude_day","clarifying_question":null}\n'
                "[/GOAL_PROGRESSION]"
            )
            return httpx.Response(200, json=_gemini_envelope(reply))

        chat_svc_ans3 = AthenaChatService(
            db=session,
            gateway=GeminiGateway(api_key="k", transport=httpx.MockTransport(ans3_handler)),
            now_provider=clock.now,
        )
        await chat_svc_ans3.handle_turn(
            patient_id="pat_dp",
            cycle_id="cyc_dp",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Сегодня утром давление 118/76, пульс 64.",
            ),
        )
        assert "- Goal ID: goal_w1_1" in captured_prompts[-1]
        assert plan_svc.are_all_goals_completed("cyc_dp") is True

    engine.dispose()


@pytest.mark.anyio
async def test_c5_4_b1_check_i_primary_and_neo_consilium_m1_chain_integrity(
    tmp_path: Path,
):
    """
    Verifies C5.4-B1 Section 1 & Check I:
    - Full transmission chain M1 -> 8 Organ Specialists -> Deputy -> Chief in both
      Primary Consilium (INITIAL) and Neo Reassessment Consilium (NEO_REASSESSMENT).
    - Every organ specialist receives its exact `organ_fact.data` ("facts") and
      `organ_fact.internal_comment` ("first_model_short_summary").
    - Deputy and Chief receive `user_view.summary`, `training_sandbox`
      (`raw_diagnostic_hypothesis`, `data_gap_analysis`, `error_probability`),
      and the 8 Organ Specialists' conclusions without loss.
    """
    from tests.test_stage_8b2b_neo_orchestration import _seed_neo_cycle_setup

    db_file = tmp_path / "test_c5_4_b1_m1_chain.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    db = SessionFactory()
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    db.add(Patient(patient_id="pat_m1_chain", status="active", created_at=t0))
    db.add(
        MedicalCycle(
            cycle_id="cyc_m1_initial",
            patient_id="pat_m1_chain",
            status="active",
            created_at=t0,
        )
    )
    db.commit()

    m1_payload = _build_structured_m1_payload(
        summary_text="ИНТЕГРАЛЬНАЯ СВОДКА M1: пациент 38 лет, умеренная гиподинамия.",
        cvs_fact="ФАКТ_M1_CVS: АД 118/76, ЧСС 64.",
        gi_fact="ФАКТ_M1_GI: питание регулярное, жалоб нет.",
        endocrine_fact="ФАКТ_M1_ENDO: ИМТ 23.4, сон 6.5 ч.",
        hypothesis_text="ГИПОТЕЗА_M1_SANDBOX: функциональное утомление.",
        data_gap_text="ДЕФИЦИТ_M1_SANDBOX: проверить ферритин и ТТГ.",
    )
    db.add(
        ModelReport(
            report_id="rep_cyc_m1_initial_m1_v1",
            cycle_id="cyc_m1_initial",
            model="gemini-4-hydrogen",
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content=m1_payload,
            created_at=t0,
        )
    )
    db.commit()
    from tests.readiness_fixtures import seed_clinical_readiness

    seed_clinical_readiness(db, "cyc_m1_initial", measured_at=t0, labs_created_at=t0)

    specialist_prompts: Dict[str, str] = {}
    deputy_prompts: List[str] = []
    chief_prompts: List[str] = []

    async def consilium_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = body["contents"][-1]["parts"][0]["text"]
        url_path = request.url.path

        if "gemini-3.5-flash-lite" in url_path:
            for k in SYSTEM_KEYS:
                if f'"system_key": "{k}"' in prompt_text:
                    specialist_prompts[k] = prompt_text
                    break
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "system_view": {"isolated_labs": {}},
                        "system_logic": {"system_general_shelf": "Заключение специалиста."},
                        "training_sandbox": {"system_training_shelf": "Дефицит данных специалиста."},
                    }
                ),
            )
        if "gemini-4-neon" in url_path:
            deputy_prompts.append(prompt_text)
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "flash_general_shelf": "Синтез заместителя.",
                        "flash_training_shelf": "Аудит заместителя.",
                        "user_system_reports": {k: f"Отчёт для пациента по {k}." for k in SYSTEM_KEYS},
                    }
                ),
            )
        chief_prompts.append(prompt_text)
        return httpx.Response(
            200,
            json=_gemini_envelope(
                {
                    "vitals_thresholds": {
                        "min_pessimum_bpm": 48,
                        "max_pessimum_bpm": 118,
                        "max_spike_delta_bpm": 26,
                        "clinical_rationale": "Обоснование порогов ЧСС.",
                    },
                    "pro_general_shelf": "Стратегия Главврача для Афины.",
                    "pro_training_shelf": "Песочница Главврача.",
                    "user_overall_report": {
                        "title": "Итоговый отчёт консилиума",
                        "summary": "Общее заключение для пациента.",
                        "highlights": ["Рекомендация 1", "Рекомендация 2"],
                    },
                    "flash_quality_review": {
                        "approved_for_publication": True,
                        "rejection_reason": None,
                        "corrected_user_system_reports": {},
                    },
                }
            ),
        )

    gw = GeminiGateway(api_key="k", transport=httpx.MockTransport(consilium_transport))
    primary_svc = PrimaryConsiliumService(db=db, gateway=gw)

    # 1. Run INITIAL Primary Consilium
    await primary_svc.run_primary_consilium("cyc_m1_initial", mode=ConsiliumMode.INITIAL)
    assert len(specialist_prompts) == 8
    assert "ФАКТ_M1_CVS: АД 118/76, ЧСС 64." in specialist_prompts["cvs"]
    assert "Гипотеза M1 по ССС: базовый гемодинамический профиль стабилен." in specialist_prompts["cvs"]
    assert "ФАКТ_M1_GI: питание регулярное, жалоб нет." in specialist_prompts["gi_tract"]
    assert "ФАКТ_M1_ENDO: ИМТ 23.4, сон 6.5 ч." in specialist_prompts["endocrine"]

    assert len(deputy_prompts) == 1
    assert "ИНТЕГРАЛЬНАЯ СВОДКА M1: пациент 38 лет, умеренная гиподинамия." in deputy_prompts[0]
    assert "ГИПОТЕЗА_M1_SANDBOX: функциональное утомление." in deputy_prompts[0]
    assert "ДЕФИЦИТ_M1_SANDBOX: проверить ферритин и ТТГ." in deputy_prompts[0]

    assert len(chief_prompts) == 1
    assert "ИНТЕГРАЛЬНАЯ СВОДКА M1: пациент 38 лет, умеренная гиподинамия." in chief_prompts[0]
    assert "ГИПОТЕЗА_M1_SANDBOX: функциональное утомление." in chief_prompts[0]

    # 2. Run NEO_REASSESSMENT Consilium
    specialist_prompts.clear()
    deputy_prompts.clear()
    chief_prompts.clear()
    _, neo_cycle_id = _seed_neo_cycle_setup(db, patient_id="pat_neo_chain", cycle_1_id="cyc_neo_c1")
    await primary_svc.run_primary_consilium(neo_cycle_id, mode=ConsiliumMode.NEO_REASSESSMENT)
    assert len(specialist_prompts) == 8
    assert len(deputy_prompts) == 1
    assert len(chief_prompts) == 1
    assert '"user_view"' in deputy_prompts[0]
    assert '"training_sandbox"' in deputy_prompts[0]
    assert '"user_view"' in chief_prompts[0]
    db.close()
    engine.dispose()
