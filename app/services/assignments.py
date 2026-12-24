"""Internal debtor-card and assignment-draft workflows.

These records are SRO Robot work products. Nothing in this module opens an
SRO browser or creates an external SROArbitr record.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import hmac
import json
import re

from sqlalchemy import or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from sro_robot.core.appointment_extract import APPOINTMENT_EVIDENCE_KEY, APPOINTMENT_SELF_FILING_SOURCES, same_appointment_name
from sro_robot.core.firm_identity import compare_firm
from sro_robot.core.models import card_to_fields, confidence_at_least
from sro_robot.core.validators import (
    digits,
    is_digit_presentation,
    valid_inn,
    valid_ogrn,
    valid_ogrnip,
    normalize_case_number,
)

from ..db.models import (
    AssignmentCreateRequest,
    AssignmentDraft,
    DebtorCardCreateRequest,
    DebtorCardDraft,
    Event,
    IntakeItem,
    IntakeSource,
    KadSourceRun,
    Task,
    TaskStatus,
)
from . import assignment_choices, kad_import
from .fields import card_of, person_address_note, scenario_of, source_snils
from . import tasks as task_service

ASSIGNMENT_FIELDS: tuple[tuple[str, str], ...] = (
    ("arbitration_court", "Арбитражный суд"),
    ("incoming_number", "Входящий номер"),
    ("case_date", "Дата судебного акта"),
    ("judge_name", "Судья (ФИО)"),
    ("judge_code", "Шифр судьи"),
    ("procedure_type", "Процедура — значение справочника СРО"),
    ("debtor_category", "Категория должника — значение справочника СРО"),
    ("debtor_kind", "Вид должника — значение справочника СРО"),
    ("appointment_type", "Тип назначения — значение справочника СРО"),
    ("applicant", "Заявитель"),
    ("applicant_address", "Адрес заявителя"),
    ("practitioner", "Арбитражный управляющий"),
    ("creditors", "Кредиторы"),
    ("annotation", "Аннотация"),
    ("comments", "Комментарии"),
    ("asset_type", "Тип активов — значение справочника СРО"),
    ("assets_description", "Описание активов"),
    ("additional_insurance", "Требуется ли дополнительное страхование"),
    ("outgoing_number", "Исходящий номер"),
    ("protocols", "Протоколы"),
    ("refusal_archive_publication", "Отказ / архив / публикация"),
    ("next_hearing", "Дата следующего заседания"),
    ("procedure_date", "Ранее введённая дата процедуры (требует уточнения)"),
    ("practitioner_appointment_date", "Дата назначения АУ"),
    ("procedure_termination_date", "Дата прекращения процедуры"),
    ("procedure_completion_date", "Дата завершения процедуры"),
    ("creditors_meeting_date", "Дата собрания кредиторов"),
    ("practitioner_release_date", "Дата освобождения или отстранения АУ"),
    ("suspension_dates", "Период приостановки назначения"),
    ("suspension_reason", "Причина приостановки"),
    ("practitioner_remuneration", "Вознаграждение АУ (руб./месяц, срок, процент, максимум)"),
    ("attracted_persons", "Привлечённые лица"),
    ("archive", "В архиве"),
    ("publication", "Публикация в СРОАрбитре"),
    ("workflow_mode", "Решение сотрудника: normal / refusal"),
    ("protocol_number", "Номер протокола"),
    ("protocol_item_number", "Порядковый номер в протоколе"),
    ("protocol_date", "Дата протокола"),
    ("refusal", "Отказ"),
    ("workflow_region", "Сопроводительное письмо для суда"),
    ("practitioner_reference", "Запись управляющего в справочнике"),
)
WORKFLOW_REGIONS = {
    "standard": "Стандартный комплект",
    "dagestan": "Республика Дагестан",
    "krasnodar": "Краснодарский край",
    "arkhangelsk": "Архангельская область",
}
_PRINT_LABELS = {
    "extract": "Выписка из протокола",
    "cover": "Сопроводительное письмо",
    "cover_dagestan": "Сопроводительное письмо — Дагестан",
    "cover_krasnodar": "Сопроводительное письмо — Краснодарский край",
    "cover_arkhangelsk": "Сопроводительное письмо — Архангельская область",
    "eligibility": "Сведения о соответствии кандидатуры",
    "refusal_cover": "Сопроводительное письмо об отказе",
}
ASSIGNMENT_STATUSES = {
    "draft": "Черновик",
    "awaiting_information": "Ожидает информацию",
    "ready_for_review": "Готово к проверке",
}
_OFFICE_HANDOFF = "_office_handoff"
_KAD_PREPARED = "_kad_prepared"
_KAD_SOURCE_REVIEW = "_kad_source_review"
_OFFICE_REQUIRED_FIELDS = (
    ("case_number", "Номер дела"),
    ("case_date", "Дата акта"),
    ("arbitration_court", "Арбитражный суд"),
    ("outgoing_number", "Исходящий номер"),
    ("protocol_number", "Номер протокола"),
    ("protocol_item_number", "Порядковый номер в протоколе"),
    ("protocol_date", "Дата протокола"),
    ("practitioner_reference", "Арбитражный управляющий"),
)
MAX_FIELD_CHARACTERS = 2000
MAX_DISPLAY_NAME_CHARACTERS = 512
MAX_CASE_NUMBER_CHARACTERS = 64
DEBTOR_CARD_FIELDS = (
    "last_name",
    "first_name",
    "middle_name",
    "inn",
    "address",
    "case_number",
    "court",
    "doc_date",
    "doc_type",
)
ENTITY_KINDS = {
    "person": "Физическое лицо",
    "legal_entity": "Юридическое лицо",
    "sole_proprietor": "Индивидуальный предприниматель",
}
ENTITY_CARD_FIELDS = {
    "person": DEBTOR_CARD_FIELDS,
    # These fields are limited to values visible in the read-only register and
    # the existing casework contract. Card-only requisites remain unverified.
    "legal_entity": (
        "legal_name", "short_name", "legal_form", "inn", "ogrn", "kpp", "address", "address_kind", "case_number", "court", "doc_date", "doc_type",
    ),
    "sole_proprietor": (
        "debtor_name", "inn", "ogrnip", "address", "address_kind", "case_number", "court", "doc_date", "doc_type",
    ),
}


def _validated_registry_id(entity_kind: str, field_name: str, value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not is_digit_presentation(raw):
        labels = {"ogrn": "ОГРН", "ogrnip": "ОГРНИП", "kpp": "КПП"}
        raise DraftNotReady(f"Проверьте формат {labels[field_name]}")
    normalized = digits(raw)
    if entity_kind == "legal_entity" and field_name == "ogrn":
        valid = valid_ogrn(normalized)
        expected_length = 13
    elif entity_kind == "legal_entity" and field_name == "kpp":
        valid = len(normalized) == 9
        expected_length = 9
    elif entity_kind == "sole_proprietor" and field_name == "ogrnip":
        valid = valid_ogrnip(normalized)
        expected_length = 15
    else:
        return raw
    if len(normalized) != expected_length or not valid:
        labels = {"ogrn": "ОГРН", "ogrnip": "ОГРНИП", "kpp": "КПП"}
        if field_name in ("ogrn", "ogrnip"):
            raise DraftNotReady(f"Проверьте длину и контрольную цифру {labels[field_name]}")
        raise DraftNotReady(f"Проверьте формат {labels[field_name]}")
    return normalized


def _debtor_fields(card) -> dict:
    """Keep identifier evidence on the source document, outside the office card."""
    fields = card_to_fields(card)
    fields.pop("snils", None)
    return fields


class DraftConflict(ValueError):
    """A duplicate or stale draft needs an explicit employee decision."""


class DuplicateDraft(DraftConflict):
    """An identifier matches a separate internal debtor card."""


class AssignmentRequestConflict(DraftConflict):
    """An idempotency key was replayed for a different employee action."""


class DebtorCardRequestConflict(DraftConflict):
    """A manual-card idempotency key was replayed with different input."""


class DraftNotReady(ValueError):
    """The source task is not an approved physical-person review."""


def _checked_display_name(value: str) -> str:
    name = str(value or "").strip()
    if len(name) > MAX_DISPLAY_NAME_CHARACTERS:
        raise DraftNotReady(
            f"Наименование карточки не должно превышать {MAX_DISPLAY_NAME_CHARACTERS} символов"
        )
    return name


def _checked_case_number(value: str) -> str:
    case_number = str(value or "").strip()
    if len(case_number) > MAX_CASE_NUMBER_CHARACTERS:
        raise DraftNotReady(
            f"Номер дела не должен превышать {MAX_CASE_NUMBER_CHARACTERS} символа"
        )
    return case_number


PREPARATION_KEY = "_internal_preparation_v1"


def _other_kad_work(
    db: Session, task: Task, *, lock: bool = True,
) -> list[tuple[Task, DebtorCardDraft | None, AssignmentDraft | None]]:
    """Find work on either side of this run, scoped to the selected KAD occurrence."""
    if not getattr(task, "intake_item_id", None):
        return []
    identity = db.scalar(select(KadSourceRun.source_identity_sha256).where(KadSourceRun.task_id == task.id))
    if not identity:
        return []
    if lock:
        # Import takes its source lock before the task. Use a separate lock here
        # after task/card locks, and read sibling tasks without locking their rows.
        key = hashlib.sha256(("kad-office:" + identity).encode()).digest()
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": int.from_bytes(key[:8], "big", signed=True)})
    rows = db.execute(
        select(Task, DebtorCardDraft, AssignmentDraft)
        .join(KadSourceRun, KadSourceRun.task_id == Task.id)
        .outerjoin(DebtorCardDraft, DebtorCardDraft.source_task_id == Task.id)
        .outerjoin(AssignmentDraft, AssignmentDraft.source_task_id == Task.id)
        .where(KadSourceRun.source_identity_sha256 == identity, Task.id != task.id,
               or_(DebtorCardDraft.id.is_not(None), AssignmentDraft.id.is_not(None)))
        .execution_options(populate_existing=True)
    ).all()
    result = []
    for prior, card, draft in rows:
        if prior.status == TaskStatus.rejected:
            if card and card.preparation_state == "prepared" and not card.inn:
                card = None
            if draft and draft.values.get("_kad_source_rejected") and draft.values.get(_KAD_PREPARED):
                draft = None
            if (draft and draft.source_role == "applicant" and draft.debtor_card_id is None
                    and draft.version == 1 and draft.status == "awaiting_information"):
                draft = None
        if card or draft:
            result.append((prior, card, draft))
    return result


def kad_work_for_review(db: Session, task: Task) -> int | None:
    """Navigation only. A shared selection does not prove a debtor match."""
    matches = _other_kad_work(db, task, lock=False)
    if len(matches) == 1:
        prior, _, _ = matches[0]
        if prior.case_number and prior.case_number == task.case_number:
            return prior.id
    return None


def _lock_inn(db: Session, inn: str | None) -> None:
    if inn:
        lock_id = int.from_bytes(hashlib.sha256(("internal-card:" + inn).encode()).digest()[:8],
                                 "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})


def _ensure_unique_registry_id(
    db: Session,
    entity_kind: str,
    field_name: str,
    value: str | None,
    *,
    exclude_card_id: int | None = None,
) -> None:
    """Serialize and reject duplicate validated OGRN/OGRNIP identities."""
    if not value:
        return
    lock_material = f"internal-card-registry:{entity_kind}:{field_name}:{value}"
    lock_id = int.from_bytes(
        hashlib.sha256(lock_material.encode()).digest()[:8], "big", signed=True,
    )
    db.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
    identity_column = DebtorCardDraft.ogrn if field_name == "ogrn" else DebtorCardDraft.ogrnip
    statement = select(DebtorCardDraft).where(
        DebtorCardDraft.entity_kind == entity_kind,
        identity_column == value,
    )
    if exclude_card_id is not None:
        statement = statement.where(DebtorCardDraft.id != exclude_card_id)
    if db.scalar(statement) is not None:
        raise DuplicateDraft("possible_registry_duplicate")


def _field_has_reliable_value(field: dict) -> bool:
    if not isinstance(field, dict):
        return False
    if not field.get("value") or field.get("warning"):
        return False
    if field.get("source") == "employee":
        return True
    return confidence_at_least(field.get("confidence"))


def assignment_prefill_preview(field: dict) -> dict[str, str]:
    """Describe exactly what assignment creation will copy from a card field."""
    if _field_has_reliable_value(field):
        return {"value": str(field["value"]).strip(), "state": "confirmed"}
    if isinstance(field, dict) and str(field.get("value") or "").strip():
        return {"value": "", "state": "review"}
    return {"value": "", "state": "missing"}


def appointment_source_fields(task: Task) -> dict[str, str]:
    """Read bounded suggestions from this task without resolving party links."""
    evidence = (getattr(task, "recognized", None) or {}).get(APPOINTMENT_EVIDENCE_KEY)
    if not isinstance(evidence, dict) or evidence.get("source") not in ("appointment-ocr:v1", "appointment-photo:v1"):
        return {}
    fields = evidence.get("fields")
    if not isinstance(fields, dict):
        return {}
    result = {}
    for name in ("case_number", "court", "doc_date", "debtor_name", "applicant", "practitioner", "hearing_date"):
        field = fields.get(name)
        if not isinstance(field, dict) or field.get("warning"):
            continue
        variant, start, end = (field.get(key) for key in ("source_variant", "source_start", "source_end"))
        source = field.get("source")
        photo_source = evidence["source"] == "appointment-photo:v1" and isinstance(source, str) and (
            source in {"appointment:spread", "appointment:spread-rescan", "appointment:wide-filing", "appointment:photo-page"}
            or source == "appointment:photo-date" and name == "doc_date"
            or source == "appointment:spread-continuation" and name == "hearing_date"
            or source in {"appointment:case-year", "appointment:spread-docket"} and name == "case_number"
            or source == "appointment:issuing-judge" and name == "court"
        )
        if ((not photo_source and source != "appointment:text"
             and not (name == "debtor_name" and isinstance(source, str) and source in APPOINTMENT_SELF_FILING_SOURCES))
                or type(variant) is not int or variant < 0
                or type(start) is not int or type(end) is not int or not 0 <= start < end):
            continue
        value = field.get("value")
        if isinstance(value, str) and 0 < len(value.strip()) <= MAX_FIELD_CHARACTERS:
            result[name] = value.strip()
    case = result.get("case_number", "")
    if not case or normalize_case_number(case) != normalize_case_number(str(getattr(task, "case_number", "") or "")):
        return {}
    reviewed = getattr(task, "values", None) or {}
    if "case_number" in reviewed and normalize_case_number(str(reviewed["case_number"] or "")) != normalize_case_number(case):
        return {}
    try:
        datetime.strptime(result.get("doc_date", ""), "%d.%m.%Y")
    except ValueError:
        return {}
    # Old OCR represented self-filing twice from the same name occurrence.
    # Separate spans can name two people with identical names.
    if (same_appointment_name(result.get("applicant", ""), result.get("debtor_name", ""))
            and all(fields["applicant"][key] == fields["debtor_name"][key]
                    for key in ("source_variant", "source_start", "source_end"))):
        result.pop("applicant")
    return result


def appointment_source_pages(task: Task, captured_values: dict[str, str]) -> dict[str, int]:
    current_values = appointment_source_fields(task)
    if not current_values:
        return {}
    fields = task.recognized[APPOINTMENT_EVIDENCE_KEY]["fields"]
    return {
        name: page for name, value in current_values.items()
        if captured_values.get(name) == value
        and type(page := fields[name].get("source_page")) is int and page > 0
    }


def _new_assignment_values() -> dict[str, str]:
    values = {name: "" for name, _label in ASSIGNMENT_FIELDS}
    values.update(workflow_mode="normal", publication="1", workflow_region="standard")
    return values


def _separate_applicant(proposal: dict[str, str], debtor: DebtorCardDraft) -> str:
    """Keep ambiguous same-name parties in source evidence for staff review."""
    applicant = proposal.get("applicant", "")
    return "" if same_appointment_name(applicant, getattr(debtor, "display_name", "")) else applicant


def assignment_printing_plan(values: dict) -> list[dict[str, str]]:
    """Select document categories only; actual office templates stay external."""
    if values.get("workflow_mode") == "refusal":
        names = ("extract", "refusal_cover")
    else:
        region = values.get("workflow_region", "standard")
        cover = f"cover_{region}" if region in WORKFLOW_REGIONS and region != "standard" else "cover"
        names = ("extract", cover, "eligibility")
    return [{"id": name, "label": _PRINT_LABELS[name]} for name in names]


def appointment_court_region(court: str) -> str:
    name = court.casefold()
    for token, region in (("дагестан", "dagestan"), ("краснодар", "krasnodar"),
                          ("архангель", "arkhangelsk")):
        if token in name:
            return region
    return "standard"


def automatic_preparation_reason(card) -> str | None:
    """A checksum or OCR confidence alone never establishes a participant role."""
    if len(str(getattr(card, "fio", "") or "").strip()) > MAX_DISPLAY_NAME_CHARACTERS:
        return "display_name_too_long"
    if card.fio_raw.source != "debtor_role:v1":
        return "debtor_role_uncertain"
    for name in ("last_name", "first_name", "middle_name", "inn", "snils", "address", "address_kind"):
        field = getattr(card, name)
        if field.value and field.source != "debtor_role:v1":
            return "field_role_uncertain"
    for name in ("last_name", "first_name", "middle_name", "inn", "case_number", "doc_date"):
        field = getattr(card, name)
        if not field.value or field.warning or not confidence_at_least(field.confidence):
            return "required_fields_uncertain"
    inn = card.inn.value or ""
    if (len(inn) != 12 or not inn.isascii() or not inn.isdigit()
            or len(set(inn)) < 2 or not valid_inn(inn)):
        return "person_inn_uncertain"
    if not re.fullmatch(r"А\d{1,2}-\d{1,7}/\d{4}", card.case_number.value or ""):
        return "case_uncertain"
    try:
        datetime.strptime(card.doc_date.value, "%d.%m.%Y")
    except ValueError:
        return "date_uncertain"
    for name in (*DEBTOR_CARD_FIELDS, "snils", "address_kind"):
        field = getattr(card, name)
        if field.warning and (field.value or field.source in ("role_ambiguous", "role_partial")):
            return "field_uncertain"
    return None


def prepare_debtor_card_from_ocr(db: Session, task: Task, card) -> DebtorCardDraft | None:
    """Prepare only a role-bound internal candidate; never approve or merge people.

    Caller holds the OCR task lock/fence. The employee is the intake initiator,
    while preparation_state explicitly identifies automatic system preparation.
    """
    if getattr(task, "scenario", None) != "person_card":
        return None
    reason = automatic_preparation_reason(card)
    metadata = {"state": "needs_review", "reason": reason or ""}
    if card.fio_raw.source != "debtor_role:v1":
        task.recognized = {**(task.recognized or {}), PREPARATION_KEY: metadata}
        return None
    if reason is None and task.assignee_id is not None:
        existing = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == task.id))
        if existing is not None:
            return existing
        inn = card.inn.value
        _lock_inn(db, inn)
        duplicate = db.scalar(select(DebtorCardDraft).where(
            DebtorCardDraft.entity_kind == "person",
            DebtorCardDraft.inn == inn,
        ))
        if duplicate is not None:
            metadata.update(reason="possible_duplicate", possible_card_id=duplicate.id)
        elif _other_kad_work(db, task):
            metadata.update(reason="possible_duplicate")
        else:
            prepared = DebtorCardDraft(
                entity_kind="person", display_name=card.fio, inn=inn,
                preparation_state="prepared", values=_debtor_fields(card),
                source_task_id=task.id, created_by_id=task.assignee_id,
                updated_by_id=task.assignee_id,
            )
            db.add(prepared)
            db.flush()
            metadata.update(state="prepared", card_id=prepared.id)
            task.recognized = {**task.recognized, PREPARATION_KEY: metadata}
            return prepared
    task.recognized = {**task.recognized, PREPARATION_KEY: metadata}
    return None


def compatible_appointment_fields(task: Task, debtor: DebtorCardDraft, act_date: str) -> dict[str, str]:
    proposal = appointment_source_fields(task)
    named_debtor = proposal.get("debtor_name")
    if proposal.get("doc_date") != act_date or (
        named_debtor and not same_appointment_name(named_debtor, debtor.display_name)
    ):
        return {}
    return proposal


def prepare_kad_assignment(db: Session, task: Task, debtor: DebtorCardDraft) -> AssignmentDraft | None:
    """Stage office work from the same exact act and newly prepared debtor."""
    existing = db.scalar(select(AssignmentDraft).where(AssignmentDraft.source_task_id == task.id))
    if existing is not None:
        if existing.debtor_card_id != debtor.id or existing.source_role != "debtor":
            raise DraftConflict("Исходный документ уже связан с другим назначением")
        return existing
    if _other_kad_work(db, task):
        return None
    act_date = debtor.values["doc_date"]["value"]
    proposal = compatible_appointment_fields(task, debtor, act_date)
    values = _new_assignment_values()
    values[_OFFICE_HANDOFF] = True
    values[_KAD_PREPARED] = True
    values["case_date"] = act_date
    values["arbitration_court"] = proposal.get("court") or assignment_prefill_preview(
        debtor.values.get("court") or {}
    )["value"]
    if proposal:
        values["next_hearing"] = proposal.get("hearing_date", "")
        values["applicant"] = _separate_applicant(proposal, debtor)
        values["_appointment_source_values"] = proposal
    values["workflow_region"] = appointment_court_region(values["arbitration_court"])
    assignment = AssignmentDraft(
        debtor_card_id=debtor.id, source_role="debtor", source_task_id=task.id,
        case_number=task.case_number, status="awaiting_information", values=values,
        version=1, created_by_id=task.assignee_id, updated_by_id=task.assignee_id,
    )
    db.add(assignment)
    db.flush()
    return assignment


def retire_unreviewed_debtor_preparation(db: Session, task: Task, user_id: int) -> None:
    """Release the source's tentative INN without deleting the OCR evidence."""
    debtor = db.scalar(select(DebtorCardDraft).where(
        DebtorCardDraft.source_task_id == task.id,
        DebtorCardDraft.preparation_state == "prepared",
    ).with_for_update().execution_options(populate_existing=True))
    if debtor is None:
        return
    draft = db.scalar(select(AssignmentDraft).where(
        AssignmentDraft.source_task_id == task.id,
    ).with_for_update().execution_options(populate_existing=True))
    if draft is not None and (draft.debtor_card_id != debtor.id or not (draft.values or {}).get(_KAD_PREPARED)):
        return
    debtor.inn = None
    debtor.updated_by_id = user_id
    debtor.version += 1
    if draft is not None:
        draft.status = "draft"
        draft.values = {**draft.values, "_kad_source_rejected": True}
        draft.updated_by_id = user_id
        draft.version += 1
    db.flush()


def _other_card_with_inn(db: Session, task_id: int, entity_kind: str, inn: str) -> bool:
    return db.scalar(
        select(DebtorCardDraft.id).where(
            DebtorCardDraft.entity_kind == entity_kind,
            DebtorCardDraft.inn == inn,
            DebtorCardDraft.source_task_id.is_distinct_from(task_id),
        )
    ) is not None


def debtor_duplicate_on_replay(db: Session, task: Task) -> bool:
    """Recheck the duplicate outcome under the same locks after an exact approval replay."""
    if task.scenario == "entity_review":
        return bool(_other_kad_work(db, task))
    if task.scenario != "person_card":
        return False
    raw = str(card_of(task).inn.value or "").strip()
    if not raw:
        return bool(_other_kad_work(db, task))
    inn = digits(raw)
    if not is_digit_presentation(raw) or len(inn) != 12 or len(set(inn)) < 2 or not valid_inn(inn):
        return False
    _lock_inn(db, inn)
    return _other_card_with_inn(db, task.id, "person", inn) or bool(_other_kad_work(db, task))


def create_debtor_card_from_task(
    db: Session,
    task_id: int,
    user_id: int,
) -> DebtorCardDraft:
    """Persist one reviewed typed debtor card, idempotently by source task."""
    task = db.scalar(
        select(Task)
        .where(Task.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise DraftNotReady("Задание не найдено")
    existing_source = db.scalar(
        select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == task_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    saved_durable = bool(
        task.status == TaskStatus.awaiting_preview
        and task.preview_purpose == "new_record_review"
        and task.approved_by_id is not None
        and task_service.saved_sro_record_url(task)
    )
    if (
        task.scenario not in ("person_card", "entity_review")
        or (task.status != TaskStatus.approved and not saved_durable)
        or not task_service.approval_matches(db, task)
    ):
        raise DraftNotReady("Сначала проверьте и подтвердите данные должника")

    card = card_of(task)
    entity_kind = "person"
    if task.scenario == "entity_review":
        entity_kind = str(card.entity_kind.value or "")
        if entity_kind not in ("legal_entity", "sole_proprietor"):
            raise DraftNotReady("Выберите тип должника после сверки с исходным документом")
        display_name = str(
            (card.legal_name.value if entity_kind == "legal_entity" else card.debtor_name.value) or ""
        ).strip()
        if not display_name:
            raise DraftNotReady("Укажите наименование организации или ФИО предпринимателя")
        display_name = _checked_display_name(display_name)
    else:
        if not card.last_name.value or not card.first_name.value:
            raise DraftNotReady("Не хватает имени для внутренней карточки")
        display_name = _checked_display_name(card.fio)
    card.case_number.value = _checked_case_number(card.case_number.value)
    if entity_kind in ("legal_entity", "sole_proprietor"):
        if card.address_kind.value not in (None, "", "registration", "postal", "actual"):
            raise DraftNotReady("Проверьте тип адреса по исходному документу")
        registry_fields = ("ogrn", "kpp") if entity_kind == "legal_entity" else ("ogrnip",)
        for field_name in registry_fields:
            field = getattr(card, field_name)
            field.value = _validated_registry_id(entity_kind, field_name, field.value or "") or None
    if existing_source is not None and existing_source.preparation_state == "reviewed":
        current = card_to_fields(card)
        changed = {
            name for name in ENTITY_CARD_FIELDS[entity_kind]
            if str((existing_source.values.get(name) or {}).get("value") or "").strip()
            != str((current.get(name) or {}).get("value") or "").strip()
        }
        if getattr(existing_source, "entity_kind", "person") != entity_kind:
            raise DraftConflict("Тип должника изменился. Откройте карточку")
        if (changed == {"address"} and entity_kind == "person" and not saved_durable
                and existing_source.version == 1 and not card.address.value and (task.values or {}).get("address") == ""):
            # Only reconcile the unchanged, source-bound address of a first
            # revision after explicit review. Never erase later staff edits.
            old = (existing_source.values.get("address") or {}).get("value")
            if (old and old == ((task.recognized or {}).get("address") or {}).get("value")
                    and person_address_note(task, old, "registration")):
                values = {key: (current.get(key) or {}).get("value") or "" for key in DEBTOR_CARD_FIELDS}
                return update_debtor_card(db, existing_source.id, user_id, 1, {**values, "address_kind": ""})
        if changed:
            raise DraftConflict("Карточка уже проверена с другими данными. Откройте её и проверьте исправления")
        return existing_source
    raw_inn_value = str(card.inn.value or "").strip()
    if raw_inn_value and not is_digit_presentation(raw_inn_value):
        raise DraftNotReady("Укажите ИНН только цифрами или оставьте поле пустым")
    raw_inn = digits(raw_inn_value)
    expected_inn_length = 10 if entity_kind == "legal_entity" else 12
    if raw_inn and (len(raw_inn) != expected_inn_length or len(set(raw_inn)) < 2 or not valid_inn(raw_inn)):
        raise DraftNotReady(f"Укажите корректный {expected_inn_length}-значный ИНН или оставьте поле пустым")
    inn = raw_inn if valid_inn(raw_inn) else None
    _lock_inn(db, inn)
    registry_field = {"legal_entity": "ogrn", "sole_proprietor": "ogrnip"}.get(entity_kind)
    if registry_field is not None:
        registry_value = str((card_to_fields(card).get(registry_field) or {}).get("value") or "")
        _ensure_unique_registry_id(
            db, entity_kind, registry_field, registry_value,
            exclude_card_id=existing_source.id if existing_source is not None else None,
        )
    if inn and _other_card_with_inn(db, task_id, entity_kind, inn):
        raise DuplicateDraft("possible_inn_duplicate")
    if existing_source is None and _other_kad_work(db, task):
        raise DuplicateDraft("possible_kad_duplicate")

    if existing_source is not None:
        if existing_source.version != 1:
            raise DraftConflict("Карточка уже исправлена; откройте её для дальнейшей проверки")
        draft = db.scalar(
            select(AssignmentDraft).where(AssignmentDraft.source_task_id == task_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        updated_fields = _debtor_fields(card)
        if "snils" in (existing_source.values or {}):
            updated_fields["snils"] = existing_source.values["snils"]
        existing_source.values = updated_fields
        existing_source.display_name = display_name
        existing_source.inn = inn
        existing_source.ogrn = str((updated_fields.get("ogrn") or {}).get("value") or "") or None
        existing_source.ogrnip = str((updated_fields.get("ogrnip") or {}).get("value") or "") or None
        if draft is not None and (draft.values or {}).get(_KAD_PREPARED) is True:
            if draft.debtor_card_id != existing_source.id:
                raise DraftConflict("Исходный документ уже связан с другой карточкой должника")
            values = dict(draft.values)
            values.pop(_KAD_PREPARED)
            values[_KAD_SOURCE_REVIEW] = True
            values["case_date"] = str(card.doc_date.value or "")
            values["arbitration_court"] = str(card.court.value or "")
            values["workflow_region"] = appointment_court_region(values["arbitration_court"])
            captured = values.get("_appointment_source_values") or {}
            named = captured.get("debtor_name") if isinstance(captured, dict) else None
            if (draft.case_number != card.case_number.value or draft.values["case_date"] != values["case_date"]
                    or (named and not same_appointment_name(named, display_name))):
                for key in ("next_hearing", "applicant", "_appointment_source_values"):
                    values.pop(key, None)
            elif isinstance(proposal := values.get("_appointment_source_values"), dict):
                values["applicant"] = _separate_applicant(proposal, existing_source)
            draft.case_number = card.case_number.value
            draft.values = values
            draft.updated_by_id = user_id
            draft.version += 1
        existing_source.preparation_state = "reviewed"
        existing_source.updated_by_id = user_id
        existing_source.version += 1
        db.flush()
        return existing_source

    card_fields = _debtor_fields(card)
    debtor = DebtorCardDraft(
        entity_kind=entity_kind,
        display_name=display_name,
        inn=inn,
        ogrn=str((card_fields.get("ogrn") or {}).get("value") or "") or None,
        ogrnip=str((card_fields.get("ogrnip") or {}).get("value") or "") or None,
        preparation_state="reviewed",
        values=card_fields,
        source_task_id=task.id,
        created_by_id=user_id,
        updated_by_id=user_id,
    )
    db.add(debtor)
    db.flush()
    return debtor


def reviewed_debtor_match(db: Session, task: Task) -> DebtorCardDraft | None:
    """Find one reviewed card using only compatible identifiers from current approval."""
    if task.status != TaskStatus.approved or task.scenario not in {"person_card", "entity_review"}:
        return None
    values = task.values or {}
    kind = "person" if task.scenario == "person_card" else str(values.get("entity_kind") or "")
    if kind not in ENTITY_KINDS or (task.scenario == "entity_review" and kind == "person"):
        return None
    identifiers = {}
    raw_inn = str(values.get("inn") or "").strip()
    if raw_inn:
        inn = digits(raw_inn)
        if (not is_digit_presentation(raw_inn) or len(inn) != (10 if kind == "legal_entity" else 12)
                or len(set(inn)) < 2 or not valid_inn(inn)):
            return None
        identifiers["inn"] = inn
    registry_field = {"legal_entity": "ogrn", "sole_proprietor": "ogrnip"}.get(kind)
    if registry_field and values.get(registry_field):
        try:
            identifiers[registry_field] = _validated_registry_id(kind, registry_field, values[registry_field])
        except DraftNotReady:
            return None
    if not identifiers or not task_service.approval_matches(db, task):
        return None
    matches = db.scalars(select(DebtorCardDraft).where(
        DebtorCardDraft.entity_kind == kind,
        or_(*(getattr(DebtorCardDraft, key) == value for key, value in identifiers.items())),
    ).limit(2)).all()
    if len(matches) != 1 or matches[0].preparation_state != "reviewed":
        return None
    match = matches[0]
    if any(getattr(match, key) not in (None, "", value) for key, value in identifiers.items()):
        return None
    if kind == "person" and _conflicting_identity_evidence(task, match):
        return None
    return match


def _conflicting_identity_evidence(task: Task, debtor: DebtorCardDraft) -> bool:
    # Old cards may have an explicit correction. New ones keep evidence on the act.
    current = source_snils(task)
    if not current:
        return False
    stored = (debtor.values or {}).get("snils")
    prior = (digits(str(stored.get("value") or "")) if isinstance(stored, dict)
             else source_snils(getattr(debtor, "source_task", None)))
    return bool(prior and prior != current)


def _person_matches_window(task: Task, debtor: DebtorCardDraft) -> bool:
    if debtor.entity_kind != "person" or debtor.preparation_state != "reviewed":
        return False
    person = card_of(task)
    if debtor.display_name != person.fio or (debtor.inn or "") != digits(person.inn.value or ""):
        return False
    if debtor.source_task_id == task.id:
        return True
    return bool(person.form_inn and not _conflicting_identity_evidence(task, debtor))


def person_window_card(db: Session, task: Task, card_id: int, *, lock: bool = False) -> DebtorCardDraft | None:
    statement = select(DebtorCardDraft).where(DebtorCardDraft.id == card_id)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    debtor = db.scalar(statement)
    return debtor if debtor is not None and _person_matches_window(task, debtor) else None


def admit_person_window(db: Session, task: Task, debtor_id: int, user_id: int) -> None:
    """Serialize desktop handoffs for the same internal person across acts."""
    task_service.lock_task_for_update(db, task)
    debtor = person_window_card(db, task, debtor_id, lock=True)
    if debtor is None:
        raise DraftConflict("Реквизиты внутренней карточки и проверенного акта расходятся")
    confirmed_close = select(Event.id).where(
        Event.task_id == Task.id, Event.kind == "preview_closed",
    ).exists()
    other_attempt = db.scalar(select(Task.id).where(
        Task.id != task.id,
        Task.scenario == "person_card",
        or_(Task.id == debtor.source_task_id, Task.preview_destination["debtor_card_id"].as_integer() == debtor.id),
        or_(
            Task.browser_decision.in_(("save_started", "save_unknown", "saved")),
            (Task.preview_mode == "live_session") & (
                (Task.status == TaskStatus.writing)
                | ((Task.status == TaskStatus.awaiting_preview) & (
                    Task.browser_decision.not_in(("closed", "expired")) | ~confirmed_close
                ))
            ),
        ),
    ).limit(1))
    if other_attempt is not None:
        raise DraftNotReady("По этому должнику уже открывали форму СРО. Проверьте результат предыдущей попытки.")
    task_service.mark_writing(
        db, task, dry_run=True, open_sro_form_by=user_id, debtor_card_id=debtor.id,
    )


def person_window_bound_card(db: Session, task: Task, *, lock: bool = False) -> DebtorCardDraft | None:
    card_id = task_service.person_window_debtor_id(task)
    if card_id is None:
        # Older handoffs used the internal card created from the same act.
        card_id = db.scalar(select(DebtorCardDraft.id).where(DebtorCardDraft.source_task_id == task.id))
    return person_window_card(db, task, card_id, lock=lock) if type(card_id) is int else None


def assignment_from_other_intake(
    db: Session, task: Task, debtor_id: int, *, lock: bool = False,
) -> AssignmentDraft | None:
    """Reuse only a verified act across KAD runs or a KAD and upload receipt."""
    item = getattr(task, "intake_item", None)
    uploads = (IntakeSource.upload, IntakeSource.batch)
    if item is None or item.source not in (*uploads, IntakeSource.kad):
        return None
    other_sources = uploads if item.source == IntakeSource.kad else (IntakeSource.kad,)
    matches = db.execute(
        select(AssignmentDraft, Task)
        .join(Task, Task.id == AssignmentDraft.source_task_id)
        .join(IntakeItem, IntakeItem.id == Task.intake_item_id)
        .where(
            AssignmentDraft.debtor_card_id == debtor_id,
            AssignmentDraft.source_role == "debtor",
            Task.document_id == task.document_id,
            IntakeItem.source.in_(other_sources),
        ).limit(2)
    ).all()
    if item.source == IntakeSource.kad:
        matches = list(matches)
        for prior, card, draft in _other_kad_work(db, task, lock=lock):
            if card and card.id != debtor_id:
                raise DraftConflict("По этому акту КАД уже есть другая карточка. Сверьте должника.")
            if draft:
                if (draft.debtor_card_id != debtor_id or draft.source_role != "debtor"
                        or prior.document_id != task.document_id):
                    raise DraftConflict("По этому акту КАД уже есть назначение. Сверьте документ и должника.")
                matches.append((draft, prior))
    if not matches:
        return None
    if len(matches) != 1:
        raise DraftConflict("Для этого PDF уже есть несколько назначений. Сверьте их в реестре.")
    preview = ((_kad_person_preview(task) or submitted_person_source(task))
               and task_service.person_window_debtor_id(task) == debtor_id
               and task_service.approval_matches(db, task))
    if verified_firm_submission(task):
        linked = firm_submission_card(db, task)
        preview = linked is not None and linked.id == debtor_id and task_service.approval_matches(db, task)
    if task.status != TaskStatus.approved and not preview and not (
            getattr(task, "scenario", None) == "person_card" and task_service.saved_sro_record_url(task)):
        raise DraftConflict("Подтвердите реквизиты акта, чтобы открыть существующее назначение.")
    draft, prior = matches[0]
    if lock:
        # A concurrent editor can own the prior task and be waiting for our
        # debtor. Do not wait, or trust the earlier unlocked approval snapshot.
        current = db.execute(
            select(AssignmentDraft, Task).join(Task, Task.id == AssignmentDraft.source_task_id)
            .where(AssignmentDraft.id == draft.id, Task.id == prior.id,
                   AssignmentDraft.debtor_card_id == debtor_id, AssignmentDraft.source_role == "debtor",
                   Task.document_id == task.document_id)
            .with_for_update(read=True, skip_locked=True, of=(Task, AssignmentDraft))
            .execution_options(populate_existing=True)
        ).one_or_none()
        if current is None:
            raise DraftConflict("Назначение или исходный акт изменяются. Обновите страницу для сверки.")
        draft, prior = current
    current_values, prior_values = task.values or {}, prior.values or {}
    docket = normalize_case_number(str(current_values.get("case_number") or ""))
    act_date = str(current_values.get("doc_date") or "").strip()
    if (
        not docket or not act_date
        or docket != normalize_case_number(str(prior_values.get("case_number") or ""))
        or docket != normalize_case_number(draft.case_number)
        or act_date != prior_values.get("doc_date") or act_date != draft.values.get("case_date")
        or (prior.status != TaskStatus.approved and not (
            (getattr(prior, "scenario", None) == "person_card" and task_service.saved_sro_record_url(prior))
            or (verified_firm_submission(prior) and firm_submission_card(db, prior) is not None
                and prior.preview_destination["debtor_card_id"] == debtor_id)))
        or not task_service.approval_matches(db, prior)
    ):
        raise DraftConflict("Для этого PDF уже есть назначение. Сверьте прежнее назначение и реквизиты акта.")
    return draft


def is_kad_person_source(task: Task | None) -> bool:
    source = (getattr(task, "recognized", None) or {}).get(kad_import.SOURCE_KEY)
    return bool(isinstance(source, dict) and source.get("provider") == "kad.arbitr.ru"
                and task.scenario == "person_card")


def submitted_person_source(task: Task | None) -> bool:
    """An external attempt does not revoke the internal review or prove a Save."""
    return bool(task and task.scenario == "person_card" and task.status in (
        TaskStatus.writing, TaskStatus.awaiting_preview,
    ) and (getattr(task, "preview_destination", None) or {}).get("submission")
        and task.preview_mode == "live_session" and task.approved_by_id
        and task_service.person_window_debtor_id(task))


def submitted_firm_source(task: Task | None) -> bool:
    dest = getattr(task, "preview_destination", None) or {}
    return bool(task and getattr(task, "scenario", None) == "entity_review"
                and dest.get("submission") and dest.get("mode") == "direct"
                and task.preview_mode == "live_session" and task.approved_by_id
                and task.status in (TaskStatus.writing, TaskStatus.awaiting_preview)
                and type(dest.get("debtor_card_id")) is int and type(dest.get("version")) is int)


def verified_firm_submission(task: Task | None) -> bool:
    return bool(submitted_firm_source(task) and (
        task_service.saved_sro_record_url(task)
        or task_service.verified_existing_url(task, task.preview_destination.get("existing"))
    ))


def _firm_matches_source(task: Task, debtor: DebtorCardDraft) -> bool:
    if (not submitted_firm_source(task) or debtor.source_task_id != task.id
            or debtor.entity_kind != "legal_entity" or debtor.preparation_state != "reviewed"
            or task.preview_destination["debtor_card_id"] != debtor.id
            or task.preview_destination["version"] != debtor.version):
        return False
    card = card_of(task)
    return bool(card.entity_kind.value == "legal_entity"
                and debtor.display_name == (card.legal_name.value or "").strip()
                and debtor.inn and debtor.inn == digits(card.inn.value or "")
                and (debtor.ogrn or "") == digits(card.ogrn.value or ""))


def firm_submission_card(db: Session, task: Task, *, lock: bool = False) -> DebtorCardDraft | None:
    if not submitted_firm_source(task):
        return None
    debtor = db.get(DebtorCardDraft, task.preview_destination["debtor_card_id"],
                    with_for_update=lock, populate_existing=True)
    return debtor if debtor and _firm_matches_source(task, debtor) else None


def firm_comparison(debtor: DebtorCardDraft, identity: dict) -> str:
    if not isinstance(identity, dict) or not task_service._verified_direct_firm_url(identity.get("url")):
        return "conflict"
    return compare_firm(identity, inn=debtor.inn or "", ogrn=debtor.ogrn or "",
                        full_name=debtor.display_name,
                        short_name=((debtor.values or {}).get("short_name") or {}).get("value") or "")


def firm_registry_binding(db: Session, debtor: DebtorCardDraft) -> dict | None:
    """Resolve aliases from this exact debtor's verified lookup, never from posted fields."""
    if debtor.entity_kind != "legal_entity" or not debtor.source_task_id:
        return None
    source = db.get(Task, debtor.source_task_id, populate_existing=True)
    if not submitted_firm_source(source):
        if not source or any(k in (source.preview_destination or {}) for k in (
                "firm_identity", "firm_confirmed", "confirm_digest", "pending_firm", "lookup_only")):
            raise DraftNotReady("Повторите сверку реквизитов организации.")
        return None
    if (not verified_firm_submission(source) or not _firm_matches_source(source, debtor)
            or not task_service.approval_matches(db, source)):
        raise DraftNotReady("Завершите сверку организации по ИНН в исходной карточке.")
    dest = source.preview_destination
    if "firm_identity" not in dest:
        # Earlier receipts and new Saves carry no employee-approved alias.
        if any(k in dest for k in ("firm_confirmed", "confirm_digest", "lookup_only")):
            raise DraftNotReady("Повторите сверку реквизитов организации.")
        return None
    from .person_submission import decision_matches
    identity = dest["firm_identity"]
    result = firm_comparison(debtor, identity)
    manual = dest.get("firm_confirmed") is True
    if (result == "conflict" or not task_service.verified_existing_url(source, identity["url"])
            or not decision_matches(db, source, source.approved_by_id)
            or (result == "confirm") != manual
            or (manual and (dest.get("lookup_only") is not True
                            or dest.get("confirm_digest") != task_service.values_digest(identity)))):
        raise DraftNotReady("Привязка организации изменилась. Сверьте её с реестром СРОАрбитра.")
    return dict(identity)


def _kad_person_preview(task: Task | None) -> bool:
    # A detached blank preserves the local approval. It supplies no Save receipt.
    return bool(
        is_kad_person_source(task) and task.status == TaskStatus.awaiting_preview
        and task.browser_decision == "chrome_ready" and task.approved_by_id is not None
        and task_service.can_request_person_blank(task, task.approved_by_id)
        and task_service.person_blank_request(task) and task_service.person_window_debtor_id(task)
        and task.preview_destination.get("blank") is True
    )


def kad_blank_assignment_token(task: Task, debtor: DebtorCardDraft | None) -> str:
    """Bind the page shown before Chrome starts to the same reviewed act and card.

    The preview changes status and updated_at, so the editable review token
    cannot survive this transition. This token is only for local assignments.
    """
    if (not is_kad_person_source(task) or debtor is None or debtor.source_task_id != task.id
            or debtor.preparation_state != "reviewed" or debtor.entity_kind != "person"
            or not task.approved_by_id):
        return ""
    snapshot = [task.id, task.document_id, task.approved_by_id, task.recognized, task.values,
                debtor.id, debtor.version]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()


def assignment_after_blank(db: Session, task: Task, debtor_id: int, actor: int, token: str) -> AssignmentDraft:
    task_service.lock_task_for_update(db, task)
    if (not _kad_person_preview(task) or task_service.person_window_debtor_id(task) != debtor_id
            or not task_service.approval_matches(db, task)):
        raise DraftNotReady("Сверьте бланк и проверенную карточку")
    debtor = person_window_card(db, task, debtor_id, lock=True)
    if not token or token != kad_blank_assignment_token(task, debtor):
        raise DraftConflict("Карточка или исходный акт изменились")
    return create_assignment_draft(
        db, debtor_id, actor, source_task_id=task.id,
        initial_status="awaiting_information", office_handoff=True,
    )


def _check_pending_blank(task: Task | None) -> None:
    if not is_kad_person_source(task) or not task_service.person_blank_request(task):
        return
    if task_service.person_window_in_progress(task):
        raise DraftNotReady("Дождитесь открытия бланка СРО и обновите страницу назначения")
    if task.browser_decision == "preview_failed":
        raise DraftNotReady("Бланк СРО не открылся. Сверьте результат в СРОАрбитре перед продолжением")


def create_assignment_draft(
    db: Session,
    debtor_card_id: int,
    user_id: int,
    source_task_id: int | None = None,
    source_case_number: str | None = None,
    source_court: str | None = None,
    initial_status: str = "draft",
    source_review_token: str = "",
    require_appointment_source: bool = False,
    office_handoff: bool = False,
) -> AssignmentDraft:
    if initial_status not in ASSIGNMENT_STATUSES:
        raise DraftNotReady("Недопустимый статус черновика")
    source_task = None
    if source_task_id is not None:
        # Always acquire source identity before debtor-card rows. OCR approval
        # and manual linking share this order, preventing a task/card lock cycle.
        source_task = db.scalar(
            select(Task)
            .where(Task.id == source_task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if source_task is None:
            raise DraftNotReady("Исходное судебное задание не найдено")
    debtor = db.scalar(
        select(DebtorCardDraft)
        .where(DebtorCardDraft.id == debtor_card_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if debtor is None:
        raise DraftNotReady("Внутренняя карточка должника не найдена")
    if debtor.preparation_state != "reviewed":
        raise DraftNotReady("Сначала проверьте и сохраните внутреннюю карточку должника")
    saved_person_source = bool(
        task_service.saved_sro_record_url(source_task) and source_task.scenario == "person_card"
        and (task_service.person_window_debtor_id(source_task) or
             (debtor.id if debtor.source_task_id == source_task.id else None)) == debtor.id
    )
    preview_source = office_handoff and (_kad_person_preview(source_task) or submitted_person_source(source_task)
                                         or verified_firm_submission(source_task))
    if office_handoff:
        if source_task is None or (source_task.status != TaskStatus.approved and not (saved_person_source or preview_source)):
            raise DraftNotReady("Нужна проверенная карточка должника по этому акту")
        if saved_person_source or preview_source:
            check_assignment_debtor(db, source_task, debtor, staged_kad_review=False)
        if debtor.source_task_id != source_task.id and not saved_person_source:
            if source_review_token != task_service.review_token(source_task):
                raise DraftConflict("Исходное задание изменилось; проверьте акт и повторите выбор должника")
            match = reviewed_debtor_match(db, source_task)
            if match is None or match.id != debtor.id:
                raise DraftConflict("Реквизиты карточки изменились или не совпадают с проверенным актом")
    if source_task_id is not None:
        # Serialize retries for the exact task. Distinct acts may share a debtor and case.
        existing = db.scalar(
            select(AssignmentDraft).where(AssignmentDraft.source_task_id == source_task_id)
        )
        if existing is not None:
            if existing.debtor_card_id != debtor.id or (office_handoff and existing.source_role != "debtor"):
                raise DraftConflict("Источник документа уже связан с другой карточкой должника")
            return existing
        if require_appointment_source and not appointment_source_fields(source_task):
            raise DraftNotReady("Нужен текущий акт с подтверждённым источником номера дела и даты")
        # The route performs an early approval check for its response, but a
        # concurrent rejection or field edit may commit while this call waits
        # for the source-task lock. Recheck the current approval before creating
        # a new assignment from that source.
        saved_durable = bool(
            source_task.status == TaskStatus.awaiting_preview
            and source_task.preview_purpose == "new_record_review"
            and source_task.approved_by_id is not None
            and task_service.saved_sro_record_url(source_task)
        )
        appointment_review = (
            source_task.status == TaskStatus.needs_review
            and bool(appointment_source_fields(source_task))
        )
        if appointment_review and source_review_token != task_service.review_token(source_task):
            raise DraftConflict("Исходное задание изменилось; проверьте акт и повторите выбор должника")
        eligible = source_task.status == TaskStatus.approved or saved_durable or saved_person_source or preview_source
        if not appointment_review and (not eligible or not task_service.approval_matches(db, source_task)):
            raise DraftNotReady("Сначала проверьте и подтвердите исходное задание")
        # The debtor lock also serializes separate receipts of these exact bytes.
        existing = assignment_from_other_intake(db, source_task, debtor.id, lock=True)
        if existing is not None:
            return existing
    source_fields = debtor.values or {}
    case_field = source_fields.get("case_number") or {}
    court_field = source_fields.get("court") or {}
    case_number = assignment_prefill_preview(case_field)["value"]
    court = assignment_prefill_preview(court_field)["value"]
    if source_case_number is not None:
        case_number = source_case_number.strip()
    if source_court is not None:
        court = source_court.strip()
    case_number = _checked_case_number(case_number)
    initial_values = _new_assignment_values()
    initial_values["arbitration_court"] = court
    if source_task is not None:
        if office_handoff:
            # The employee just reviewed this exact act and debtor. Their
            # corrections and explicit blanks take precedence over OCR.
            reviewed = source_task.values or {}
            case_number = _checked_case_number(reviewed.get("case_number"))
            if saved_person_source and debtor.source_task_id != source_task.id:
                initial_values["arbitration_court"] = ""
            if "court" in reviewed:
                initial_values["arbitration_court"] = str(reviewed["court"] or "").strip()
            initial_values["case_date"] = str(reviewed.get("doc_date") or "").strip()
            initial_values[_OFFICE_HANDOFF] = True
            proposal = compatible_appointment_fields(source_task, debtor, initial_values["case_date"])
            if proposal and normalize_case_number(case_number) == normalize_case_number(proposal["case_number"]):
                if "court" not in reviewed and proposal.get("court"):
                    initial_values["arbitration_court"] = proposal["court"]
                initial_values["next_hearing"] = proposal.get("hearing_date", "")
                initial_values["applicant"] = _separate_applicant(proposal, debtor)
                initial_values["_appointment_source_values"] = proposal
        elif proposal := appointment_source_fields(source_task):
            reviewed = source_task.values or {}
            # This action chooses the debtor explicitly. OCR never supplies a
            # debtor/practitioner identity link or any office decision.
            case_number = _checked_case_number(proposal["case_number"])
            for source, target in (("court", "arbitration_court"), ("doc_date", "case_date"),
                                   ("hearing_date", "next_hearing")):
                initial_values[target] = (str(reviewed[source] or "").strip() if source in {"court", "doc_date"}
                                          and source in reviewed else proposal.get(source, ""))
            initial_values["applicant"] = _separate_applicant(proposal, debtor)
            initial_values["_appointment_source_values"] = proposal
    initial_values["workflow_region"] = appointment_court_region(initial_values["arbitration_court"])
    assignment = AssignmentDraft(
        debtor_card_id=debtor.id,
        source_role="debtor",
        source_task_id=source_task_id,
        case_number=case_number,
        status=initial_status,
        values=initial_values,
        version=1,
        created_by_id=user_id,
        updated_by_id=user_id,
    )
    db.add(assignment)
    db.flush()
    return assignment


def finalize_saved_sro_card_and_assignment(
    db: Session, task: Task, user_id: int,
) -> tuple[DebtorCardDraft, AssignmentDraft]:
    """Project a verified external card into one reviewed local card and draft.

    The caller owns a transaction and handles local errors separately from the
    already verified external Save receipt. This function performs no SRO I/O.
    """
    if (task.preview_purpose != "new_record_review"
            or not task_service.saved_sro_record_url(task)
            or not task_service._role_attestation_matches(db, task, task_service.preview_token(task))):
        raise DraftNotReady("Нет подтверждённой сохранённой карточки СРО")
    card = create_debtor_card_from_task(db, task.id, user_id)
    assignment = create_assignment_draft(
        db, card.id, user_id, source_task_id=task.id,
        initial_status="awaiting_information",
    )
    return card, assignment


def create_applicant_assignment_draft(
    db: Session, source_task_id: int, user_id: int,
) -> AssignmentDraft:
    """Create one reviewable internal assignment from role-bound applicant OCR.

    Applicant identity is kept as source-bound draft data. No debtor card is
    fabricated and no SRO operation is dispatched by this function.
    """
    task = db.scalar(select(Task).where(Task.id == source_task_id)
                     .with_for_update().execution_options(populate_existing=True))
    if task is None:
        raise DraftNotReady("Исходное задание не найдено")
    recognized = task.recognized or {}
    route = recognized.get(task_service.MIXED_ROUTE_KEY)
    evidence = recognized.get(task_service.APPLICANT_EVIDENCE_KEY)
    if (task.status not in (TaskStatus.needs_review, TaskStatus.approved)
            or (task.status == TaskStatus.approved and not task_service.approval_matches(db, task))
            or not isinstance(route, dict) or route.get("registry") != "assignments"
            or route.get("reason") != "explicit_applicant"
            or not isinstance(evidence, dict)
            or evidence.get("role_source") != "applicant_role:v1"):
        raise DraftNotReady("Нужен однозначный заявитель из исходного документа")
    name = evidence.get("name")
    case = evidence.get("case_number")
    if not isinstance(name, str) or not name.strip() or not isinstance(case, str):
        raise DraftNotReady("У источника нет связанного заявителя и номера дела")
    case = _checked_case_number(case.strip())
    if not case or task.case_number != case:
        raise DraftConflict("Номер дела заявителя не совпадает с исходным заданием")
    from sro_robot.core.entity_extract import EntityDebtorCard
    from sro_robot.core.mixed_classification import classify_card
    from sro_robot.core.models import DebtorCard, card_from_fields
    card_class = {"person_card": DebtorCard, "entity_review": EntityDebtorCard}.get(task.scenario)
    if card_class is None:
        raise DraftNotReady("Тип исходного задания не поддерживает назначение заявителя")
    actual_route = classify_card(card_from_fields(card_class, recognized), applicant_evidence=evidence)
    if (actual_route.registry, actual_route.reason) != ("assignments", "explicit_applicant"):
        raise DraftNotReady("Роль заявителя не подтверждается текущими полями источника")
    existing = db.scalar(select(AssignmentDraft).where(AssignmentDraft.source_task_id == task.id))
    if existing is not None:
        if existing.source_role != "applicant":
            raise DraftConflict("Исходный документ уже связан с другим видом назначения")
        return existing
    if _other_kad_work(db, task):
        raise DuplicateDraft("possible_kad_duplicate")
    initial_values = _new_assignment_values()
    initial_values["applicant"] = name.strip()
    proposal = appointment_source_fields(task)
    if proposal:
        for source, target in (("court", "arbitration_court"), ("doc_date", "case_date"),
                               ("hearing_date", "next_hearing")):
            initial_values[target] = proposal.get(source, "")
        initial_values["_appointment_source_values"] = proposal
        initial_values["workflow_region"] = appointment_court_region(initial_values["arbitration_court"])
    draft = AssignmentDraft(
        debtor_card_id=None,
        source_role="applicant",
        source_task_id=task.id,
        case_number=case,
        status="awaiting_information",
        values=initial_values,
        version=1,
        created_by_id=user_id,
        updated_by_id=user_id,
    )
    db.add(draft)
    db.flush()
    return draft


def _check_unbound_kad_applicant(db: Session, assignment_id: int) -> None:
    # Serialize the first edit with rejection, before taking the draft lock.
    # A rejected untouched applicant may have been superseded by a rerun.
    status = db.execute(
        select(Task.status).join(KadSourceRun, KadSourceRun.task_id == Task.id)
        .join(AssignmentDraft, AssignmentDraft.source_task_id == Task.id)
        .where(AssignmentDraft.id == assignment_id, AssignmentDraft.source_role == "applicant",
               AssignmentDraft.debtor_card_id.is_(None), AssignmentDraft.version == 1,
               AssignmentDraft.status == "awaiting_information")
        .with_for_update(of=Task, read=True)
    ).scalar_one_or_none()
    if status == TaskStatus.rejected:
        raise DraftNotReady("Исходное задание КАД отклонено. Откройте актуальную версию документа.")


def bind_applicant_assignment_debtor(
    db: Session, assignment_id: int, debtor_card_id: int, user_id: int,
    expected_version: int,
) -> AssignmentDraft:
    """Bind an explicitly chosen reviewed debtor without rewriting source role."""
    _check_unbound_kad_applicant(db, assignment_id)
    draft = db.scalar(select(AssignmentDraft).where(AssignmentDraft.id == assignment_id)
                      .with_for_update().execution_options(populate_existing=True))
    if draft is None or draft.source_role != "applicant":
        raise DraftNotReady("Черновик заявителя не найден")
    if draft.version != expected_version:
        if draft.version > expected_version and draft.debtor_card_id == debtor_card_id:
            return draft
        raise DraftConflict("Черновик изменён другим сотрудником; обновите страницу")
    if draft.debtor_card_id == debtor_card_id:
        return draft
    card = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.id == debtor_card_id)
                     .with_for_update().execution_options(populate_existing=True))
    if card is None or card.preparation_state != "reviewed":
        raise DraftNotReady("Выберите проверенную внутреннюю карточку должника")
    draft.debtor_card_id = card.id
    # A document chosen for a different party must not turn into a free-text lookup.
    if any(f"_{direction}_document" in (draft.values or {}) for direction in assignment_choices.DIRECTIONS):
        values = dict(draft.values)
        for direction in assignment_choices.DIRECTIONS:
            if values.pop(f"_{direction}_document", None):
                values[direction + "_number"] = ""
        values.pop("outgoing_debtor_card_id", None)
        draft.values = values
        draft.status = "draft"
    if (draft.values or {}).get("outgoing_number"):
        draft.values = {**draft.values, "outgoing_debtor_card_id": str(card.id)}
    draft.updated_by_id = user_id
    draft.version += 1
    db.flush()
    return draft


def create_assignment_draft_once(
    db: Session,
    debtor_id: int,
    user_id: int,
    request_key: str,
    *,
    expected_version: int | None = None,
    values: dict[str, str] | None = None,
    source_task: Task | None = None,
    request_id: str | None = None,
    source_review_token: str = "",
) -> AssignmentDraft:
    """Save edits and create one assignment per opaque browser action key.

    The receipt and draft are committed by the caller in one transaction. A
    retry of the same request returns its original draft, while a fresh form
    receives a fresh key and can create another assignment for the same debtor
    and case. An eligible source can seed its first linked assignment; later
    actions can create independent assignments through the same receipt path.
    """
    if source_task is not None:
        task_service.lock_task_for_update(db, source_task)
    if not re.fullmatch(r"[0-9a-f]{64}", request_key or ""):
        raise AssignmentRequestConflict("Ключ действия недействителен. Откройте форму создания заново")
    request_hash = hashlib.sha256(bytes.fromhex(request_key)).hexdigest()
    claim = db.execute(
        pg_insert(AssignmentCreateRequest)
        .values(request_hash=request_hash, user_id=user_id, debtor_card_id=debtor_id)
        .on_conflict_do_nothing(index_elements=[AssignmentCreateRequest.request_hash])
        .returning(AssignmentCreateRequest.request_hash)
    ).scalar_one_or_none()
    if claim is None:
        receipt = db.get(AssignmentCreateRequest, request_hash)
        if (
            receipt is None
            or receipt.user_id != user_id
            or receipt.debtor_card_id != debtor_id
            or receipt.assignment_id is None
        ):
            raise AssignmentRequestConflict("Этот ключ уже использован для другого действия")
        existing = db.get(AssignmentDraft, receipt.assignment_id)
        if existing is None:
            raise AssignmentRequestConflict("Результат предыдущего действия недоступен; проверьте список назначений")
        if values is not None:
            current = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.id == debtor_id).with_for_update())
            if current is None or not submitted_card_values_match(current, values):
                raise AssignmentRequestConflict("Данные этого действия изменились. Проверьте карточку и повторите действие из новой формы")
        return existing

    if values is not None:
        if expected_version is None:
            raise AssignmentRequestConflict("Обновите форму карточки")
        if source_task is not None:
            try:
                task_service.assert_review_token(db, source_task, source_review_token)
            except ValueError as exc:
                raise DraftConflict("Исходное задание изменилось. Проверьте актуальные данные") from exc
            if submitted_person_source(source_task) or submitted_firm_source(source_task):
                if source_task.browser_decision not in ("existing_found", "closed", "expired", "preview_failed", "saved"):
                    raise DraftNotReady("Сначала проверьте результат операции в СРОАрбитре.")
                current = (firm_submission_card(db, source_task, lock=True) if submitted_firm_source(source_task)
                           else person_window_bound_card(db, source_task, lock=True))
                if (current is None or current.id != debtor_id or current.version != expected_version
                        or not submitted_card_values_match(current, values)):
                    raise DraftConflict("Карточка изменилась после подготовки формы. Сверьте данные с заданием.")
                check_assignment_debtor(db, source_task, current, staged_kad_review=False)
            elif is_kad_person_source(source_task):
                _check_pending_blank(source_task)
                if ((source_task.status != TaskStatus.approved and not _kad_person_preview(source_task))
                        or not task_service.approval_matches(db, source_task)):
                    raise DraftNotReady("Сначала подтвердите актуальные данные в исходном задании КАД")
        if not (submitted_person_source(source_task) or submitted_firm_source(source_task)):
            saved_card = update_debtor_card(db, debtor_id, user_id, expected_version, values, confirm=True)
            if source_task is not None and not _kad_person_preview(source_task):
                sync_card_to_approved_task(db, saved_card, source_task, user_id, request_id)
    source_options = {}
    if source_task is not None:
        source_card = db.get(DebtorCardDraft, debtor_id)
        source_options = {
            "source_task_id": source_task.id,
            "source_case_number": (
                str(source_task.values["case_number"] or "").strip() if "case_number" in (source_task.values or {})
                else assignment_prefill_preview(source_card.values.get("case_number") or {})["value"]
            ),
            "source_court": assignment_prefill_preview(source_card.values.get("court") or {})["value"],
        }
        if is_kad_person_source(source_task) or submitted_person_source(source_task) or submitted_firm_source(source_task):
            source_options.update(office_handoff=True, initial_status="awaiting_information")
    assignment = create_assignment_draft(db, debtor_id, user_id, **source_options)
    receipt = db.get(AssignmentCreateRequest, request_hash)
    receipt.assignment_id = assignment.id
    db.flush()
    return assignment


def submitted_card_values_match(card: DebtorCardDraft, values: dict[str, str]) -> bool:
    """Check a replay without saving a changed payload under an old receipt."""
    for name in ENTITY_CARD_FIELDS.get(card.entity_kind, ()):
        value = str(values.get(name) or "").strip()
        if name == "inn" and value and is_digit_presentation(value):
            value = digits(value)
        if value != str((card.values.get(name) or {}).get("value") or "").strip():
            return False
    return True


def sync_card_to_approved_task(db: Session, card: DebtorCardDraft, task: Task,
                              user_id: int, request_id: str | None = None) -> None:
    """Carry an explicit card action's validated edits into its existing approval."""
    if card.source_task_id != task.id or task.status != TaskStatus.approved:
        raise DraftConflict("Исходное задание изменилось. Откройте актуальную версию")
    values = dict(task.values or {})
    for spec in scenario_of(task).fields:
        if spec.attr in card.values:
            values[spec.attr] = str((card.values[spec.attr] or {}).get("value") or "")
    if values != (task.values or {}):
        from .fields import BoundAddressConflict
        try:
            task_service.save_values(db, task, values, user_id, request_id)
        except BoundAddressConflict as exc:
            raise DraftNotReady(str(exc)) from exc
        task_service.approve(db, task, user_id, request_id)


def debtor_card_progress(card: DebtorCardDraft, source_task: Task | None) -> dict[str, str]:
    """Separate unfinished office work from the one-time data validation state."""
    record_url = task_service.saved_sro_record_url(source_task)
    if record_url and (not submitted_firm_source(source_task) or _firm_matches_source(source_task, card)):
        return {"state": "created", "label": "Карточка создана", "badge": "reviewed", "record_url": record_url}
    decision = getattr(source_task, "browser_decision", "") if source_task else ""
    if decision == "existing_found" and submitted_firm_source(source_task) and _firm_matches_source(source_task, card):
        url = task_service.verified_existing_url(source_task, source_task.preview_destination.get("existing"))
        if url:
            return {"state": "existing", "label": "Найдена в СРОАрбитре", "badge": "reviewed", "record_url": url}
    if decision == "existing_found" and submitted_person_source(source_task):
        url = source_task.preview_destination.get("existing")
        if (task_service._verified_person_record_url(url) and source_task.preview_destination["version"] == card.version
                and task_service.person_window_debtor_id(source_task) == card.id):
            return {"state": "existing", "label": "Найдена в СРОАрбитре", "badge": "reviewed", "record_url": url}
    if decision in {"save_unknown", "save_started", "preview_failed", "saved"}:
        return {"state": "reconcile", "label": "Требуется сверка", "badge": "prepared", "record_url": ""}
    if card.preparation_state == "prepared":
        return {"state": "prepared", "label": "Требует проверки", "badge": "prepared", "record_url": ""}
    return {"state": "draft", "label": "Черновик", "badge": "draft", "record_url": ""}


def update_debtor_card(
    db: Session,
    debtor_id: int,
    user_id: int,
    expected_version: int,
    values: dict[str, str],
    confirm: bool = True,
) -> DebtorCardDraft:
    """Save employee corrections with stale-edit and duplicate guards."""
    debtor = db.scalar(
        select(DebtorCardDraft)
        .where(DebtorCardDraft.id == debtor_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if debtor is None:
        raise DraftNotReady("Внутренняя карточка должника не найдена")

    if getattr(debtor, "preparation_state", None) == "prepared" and getattr(debtor, "source_task_id", None) is not None:
        source_status = db.scalar(select(Task.status).where(Task.id == debtor.source_task_id))
        if source_status == TaskStatus.rejected:
            raise DraftNotReady("Исходный документ отклонён. Карточка доступна для просмотра")
        source_assignment = db.scalar(select(AssignmentDraft).where(
            AssignmentDraft.source_task_id == debtor.source_task_id,
            AssignmentDraft.debtor_card_id == debtor.id,
        ))
        if source_assignment is not None and (source_assignment.values or {}).get(_KAD_PREPARED) is True:
            raise DraftNotReady("Проверьте карточку в исходном задании КАД")

    entity_kind = getattr(debtor, "entity_kind", "person")
    field_names = ENTITY_CARD_FIELDS.get(entity_kind)
    if field_names is None:
        raise DraftNotReady("Неизвестный тип внутренней карточки")

    if entity_kind == "person" and "address_kind" in values:
        field_names = (*field_names, "address_kind")
    updated = dict(debtor.values or {})
    for name in field_names:
        value = (values.get(name) or "").strip()
        if len(value) > MAX_FIELD_CHARACTERS:
            raise DraftNotReady("Одно из полей превышает 2000 символов")
        if name == "case_number":
            value = _checked_case_number(value)
        field = dict(updated.get(name) or {})
        if str(field.get("value") or "").strip() == value and field:
            continue
        if not field and not value:
            continue
        if name == "address_kind" and value not in {"", "registration", "postal", "actual"}:
            raise DraftNotReady("Выберите подтверждённый тип адреса")
        if field.get("value") != value:
            for source_key in ("source_variant", "source_start", "source_end", "source_excerpt", "source_page", "source_boxes"):
                field.pop(source_key, None)
        field.update(value=value, source="employee", warning=None, confidence=1.0)
        updated[name] = field

    if entity_kind == "person":
        last_name = str(updated.get("last_name", {}).get("value") or "").strip()
        first_name = str(updated.get("first_name", {}).get("value") or "").strip()
        middle_name = str(updated.get("middle_name", {}).get("value") or "").strip()
        if confirm and (not last_name or not first_name):
            raise DraftNotReady("Фамилия и имя обязательны для карточки физического лица")
        display_name = " ".join(part for part in (last_name, first_name, middle_name) if part)
    elif entity_kind == "legal_entity":
        display_name = str(updated.get("legal_name", {}).get("value") or "").strip()
        if confirm and not display_name:
            raise DraftNotReady("Укажите наименование юридического лица")
    else:
        display_name = str(updated.get("debtor_name", {}).get("value") or "").strip()
        if confirm and not display_name:
            raise DraftNotReady("Укажите ФИО индивидуального предпринимателя")

    inn_value = str(updated.get("inn", {}).get("value") or "").strip()
    if inn_value and not is_digit_presentation(inn_value):
        raise DraftNotReady("Укажите ИНН только цифрами или оставьте поле пустым")
    inn_digits = digits(inn_value)
    expected_inn_length = 10 if entity_kind == "legal_entity" else 12
    if inn_digits and (len(inn_digits) != expected_inn_length or not valid_inn(inn_digits)):
        if entity_kind == "legal_entity":
            raise DraftNotReady("ИНН юридического лица должен содержать 10 цифр и пройти проверку контрольной суммы")
        raise DraftNotReady("ИНН должен содержать 12 цифр и пройти проверку контрольной суммы")
    normalized_inn = inn_digits or None
    inn_field = dict(updated.get("inn") or {})
    if inn_field and inn_field.get("value") != (inn_digits or ""):
        inn_field["value"] = inn_digits or ""
        updated["inn"] = inn_field
    if entity_kind in ("legal_entity", "sole_proprietor"):
        registry_fields = ("ogrn", "kpp") if entity_kind == "legal_entity" else ("ogrnip",)
        for field_name in registry_fields:
            field = dict(updated.get(field_name) or {})
            field_value = _validated_registry_id(
                entity_kind, field_name, str(field.get("value") or ""),
            )
            if field_value:
                field["value"] = field_value
                updated[field_name] = field
    display_name = _checked_display_name(display_name or "Новая карточка")
    next_state = "reviewed" if confirm else "draft"
    unchanged = (
        updated == debtor.values
        and normalized_inn == debtor.inn
        and display_name == debtor.display_name
        and getattr(debtor, "preparation_state", "reviewed") == next_state
    )
    if debtor.version != expected_version:
        # A response may be lost after commit. Accept only an exact replay of
        # the normalized card state; never let stale input overwrite newer data.
        if expected_version < debtor.version and unchanged:
            return debtor
        raise DraftConflict("Карточку уже изменил другой сотрудник; обновите страницу")
    if unchanged:
        return debtor
    # The task locks this card before binding it. Read without inverting that
    # lock order, keeping the unique identifiers reserved throughout delivery.
    if entity_kind == "legal_entity" and getattr(debtor, "source_task_id", None) is not None:
        source = db.get(Task, debtor.source_task_id, populate_existing=True)
        if submitted_firm_source(source):
            raise DraftConflict("Карточка связана с отправкой в СРОАрбитр. Проверьте результат в сверке.")
    _lock_inn(db, normalized_inn)
    if normalized_inn and normalized_inn != debtor.inn:
        duplicate = db.scalar(
            select(DebtorCardDraft).where(
                DebtorCardDraft.entity_kind == entity_kind,
                DebtorCardDraft.inn == normalized_inn,
                DebtorCardDraft.id != debtor.id,
            )
        )
        if duplicate is not None:
            raise DuplicateDraft("possible_inn_duplicate")
    registry_field = {"legal_entity": "ogrn", "sole_proprietor": "ogrnip"}.get(entity_kind)
    if registry_field is not None:
        registry_value = str((updated.get(registry_field) or {}).get("value") or "")
        _ensure_unique_registry_id(
            db, entity_kind, registry_field, registry_value, exclude_card_id=debtor.id,
        )
    debtor.values = updated
    debtor.inn = normalized_inn
    debtor.ogrn = str((updated.get("ogrn") or {}).get("value") or "") or None
    debtor.ogrnip = str((updated.get("ogrnip") or {}).get("value") or "") or None
    debtor.display_name = display_name
    debtor.updated_by_id = user_id
    debtor.preparation_state = next_state
    debtor.version += 1
    db.flush()
    return debtor


def set_sole_proprietor_person_link(
    db: Session,
    debtor_id: int,
    user_id: int,
    expected_version: int,
    person_card_id: int | None,
) -> DebtorCardDraft:
    """Link an IP card to an explicitly selected, reviewed person card.

    No identifier/name matching is performed. The selection is kept inside
    the existing revisioned values document so every change has an actor and
    immutable card snapshot.
    """
    debtor = db.scalar(
        select(DebtorCardDraft)
        .where(DebtorCardDraft.id == debtor_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if debtor is None:
        raise DraftNotReady("Внутренняя карточка должника не найдена")
    if debtor.entity_kind != "sole_proprietor" or debtor.preparation_state != "reviewed":
        raise DraftNotReady("Связь доступна только для подтверждённой карточки ИП")
    person = None
    if person_card_id is not None:
        # Serialize link selection with concurrent edits to the selected person
        # card. Refresh after any lock wait before relying on its reviewed state.
        person = db.scalar(
            select(DebtorCardDraft)
            .where(DebtorCardDraft.id == person_card_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if person is None or person.entity_kind != "person" or person.preparation_state != "reviewed":
            raise DraftNotReady("Выберите подтверждённую карточку физического лица")
    values = dict(debtor.values or {})
    current = str((values.get("related_person_card_id") or {}).get("value") or "")
    selected = str(person.id) if person is not None else ""
    if current == selected:
        if expected_version <= debtor.version:
            return debtor
        raise DraftConflict("Карточка уже изменилась; обновите страницу")
    if debtor.version != expected_version:
        raise DraftConflict("Карточка уже изменилась; обновите страницу")
    if selected:
        values["related_person_card_id"] = {
            "value": selected, "source": "employee", "confidence": 1.0,
        }
    else:
        values.pop("related_person_card_id", None)
    debtor.values = values
    debtor.updated_by_id = user_id
    debtor.version += 1
    db.flush()
    return debtor


def create_manual_debtor_card(db: Session, user_id: int, entity_kind: str = "person") -> DebtorCardDraft:
    """Create a resumable internal shell; no SRO record is opened or written."""
    if entity_kind not in ENTITY_CARD_FIELDS:
        raise DraftNotReady("Неизвестный тип внутренней карточки")
    debtor = DebtorCardDraft(
        entity_kind=entity_kind,
        display_name="Новая карточка",
        inn=None,
        preparation_state="draft",
        values={name: {"value": "", "source": "employee", "confidence": 1.0}
                for name in ENTITY_CARD_FIELDS[entity_kind]},
        source_task_id=None,
        created_by_id=user_id,
        updated_by_id=user_id,
    )
    db.add(debtor)
    db.flush()
    return debtor


def create_manual_debtor_card_once(
    db: Session,
    user_id: int,
    entity_kind: str,
    values: dict[str, str],
    confirm: bool,
    request_key: str,
) -> DebtorCardDraft:
    """Create or replay one manual card submission using a durable browser key."""
    if not re.fullmatch(r"[0-9a-f]{64}", request_key or ""):
        raise DebtorCardRequestConflict("Ключ действия недействителен. Откройте форму создания заново")
    if entity_kind not in ENTITY_CARD_FIELDS:
        raise DraftNotReady("Неизвестный тип внутренней карточки")
    canonical_payload = json.dumps(
        {
            "entity_kind": entity_kind,
            "confirm": bool(confirm),
            "values": {name: str(values.get(name) or "") for name in ENTITY_CARD_FIELDS[entity_kind]},
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    request_hash = hashlib.sha256(bytes.fromhex(request_key)).hexdigest()
    payload_hash = hmac.new(
        bytes.fromhex(request_key), canonical_payload, hashlib.sha256,
    ).hexdigest()
    claim = db.execute(
        pg_insert(DebtorCardCreateRequest)
        .values(request_hash=request_hash, payload_hash=payload_hash, user_id=user_id)
        .on_conflict_do_nothing(index_elements=[DebtorCardCreateRequest.request_hash])
        .returning(DebtorCardCreateRequest.request_hash)
    ).scalar_one_or_none()
    if claim is None:
        receipt = db.get(DebtorCardCreateRequest, request_hash)
        if receipt is None or receipt.user_id != user_id or receipt.payload_hash != payload_hash:
            raise DebtorCardRequestConflict("Этот ключ уже использован для другого действия")
        existing = db.get(DebtorCardDraft, receipt.debtor_card_id) if receipt.debtor_card_id else None
        if existing is None:
            raise DebtorCardRequestConflict("Результат предыдущего действия недоступен; проверьте список карточек")
        return existing

    card = create_manual_debtor_card(db, user_id, entity_kind)
    update_debtor_card(db, card.id, user_id, card.version, values, confirm=confirm)
    receipt = db.get(DebtorCardCreateRequest, request_hash)
    receipt.debtor_card_id = card.id
    db.flush()
    return card


def office_completion_fields(mode: str | None = None) -> tuple[tuple[str, str], ...]:
    return tuple(field for field in _OFFICE_REQUIRED_FIELDS if mode != "refusal" or field[0] != "practitioner_reference")


def missing_office_completion_fields(case_number: str, values: dict, mode: str | None) -> list[tuple[str, str]]:
    fields = {**values, "case_number": case_number}
    return [(key, label) for key, label in office_completion_fields(mode) if not str(fields.get(key) or "").strip()]


def lock_assignment_completion_source(
    db: Session, assignment_id: int, *, include_legacy: bool = False,
) -> Task | None:
    # Lock the source before the draft, as in the confirmation transaction.
    statement = (select(Task).join(AssignmentDraft, AssignmentDraft.source_task_id == Task.id)
                 .where(AssignmentDraft.id == assignment_id))
    if not include_legacy:
        statement = statement.where(or_(
            AssignmentDraft.values[_KAD_SOURCE_REVIEW].as_boolean().is_(True),
            AssignmentDraft.values[_OFFICE_HANDOFF].as_boolean().is_(True),
        ))
    return db.scalar(statement.with_for_update(of=Task).execution_options(populate_existing=True))


def check_assignment_source(db: Session, source: Task | None, case_number: str, values: dict) -> None:
    kad_source = (source.recognized or {}).get(kad_import.SOURCE_KEY) if source is not None else None
    from_kad = isinstance(kad_source, dict) and kad_source.get("provider") == "kad.arbitr.ru"
    if not from_kad and values.get(_KAD_SOURCE_REVIEW) is not True:
        return
    _check_pending_blank(source)
    saved_person = bool(values.get(_OFFICE_HANDOFF) is True and task_service.saved_sro_record_url(source)
                        and source.scenario == "person_card")
    preview = ((values.get(_OFFICE_HANDOFF) is True and _kad_person_preview(source))
               or submitted_person_source(source) or verified_firm_submission(source))
    if (source is None or (source.status != TaskStatus.approved and not (saved_person or preview))
            or not task_service.approval_matches(db, source)):
        raise DraftNotReady("Сначала подтвердите актуальные данные в исходном задании КАД")
    reviewed = source.values or {}
    if case_number != reviewed.get("case_number") or values.get("case_date") != reviewed.get("doc_date"):
        raise DraftNotReady("Номер дела и дата акта должны совпадать с проверенным заданием КАД")


def check_assignment_debtor(
    db: Session, source: Task | None, debtor: DebtorCardDraft | None, staged_kad_review: bool,
) -> None:
    if debtor is None or debtor.preparation_state != "reviewed":
        raise DraftNotReady("Подтвердите связанную карточку должника перед завершением назначения")
    if submitted_firm_source(source):
        if not verified_firm_submission(source):
            raise DraftNotReady("Сначала проверьте результат сохранения организации в СРОАрбитре.")
        if not _firm_matches_source(source, debtor) or not task_service.approval_matches(db, source):
            raise DraftNotReady("Карточка организации изменилась. Сверьте её с исходным заданием.")
        return
    if submitted_person_source(source):
        if (source.id != debtor.source_task_id or task_service.person_window_debtor_id(source) != debtor.id
                or source.preview_destination.get("version") != debtor.version
                or not _person_matches_window(source, debtor) or not task_service.approval_matches(db, source)):
            raise DraftNotReady("Карточка изменилась после подготовки формы. Проверьте данные должника.")
        return
    if _kad_person_preview(source):
        reviewed = card_of(source)
        fields = {name: getattr(reviewed, name).value for name in DEBTOR_CARD_FIELDS}
        if (source.id != debtor.source_task_id or task_service.person_window_debtor_id(source) != debtor.id
                or not _person_matches_window(source, debtor)
                or not submitted_card_values_match(debtor, fields)):
            raise DraftNotReady("Данные карточки расходятся с проверенным актом КАД. Сверьте исходное задание.")
        return
    if source is not None and (staged_kad_review or (
            getattr(source, "scenario", None) == "person_card" and task_service.saved_sro_record_url(source))):
        reviewed_card = card_of(source)
        if (debtor.display_name != reviewed_card.fio
                or (debtor.inn or "") != digits(reviewed_card.inn.value or "")):
            raise DraftNotReady("Данные должника в карточке и исходном задании КАД расходятся")
        if (getattr(source, "scenario", None) == "person_card" and debtor.source_task_id != source.id
                and task_service.saved_sro_record_url(source)
                and (task_service.person_window_debtor_id(source) != debtor.id
                     or not _person_matches_window(source, debtor))):
            raise DraftNotReady("Проверьте карточку должника, использованную для формы СРО")
    elif source is not None and debtor.source_task_id != source.id:
        # A reviewed match can change if the employee edits the card or act.
        match = reviewed_debtor_match(db, source)
        if match is None or match.id != debtor.id:
            raise DraftNotReady("Сверьте реквизиты должника в связанной карточке и исходном акте")


def outgoing_reuse_confirmation(assignment: AssignmentDraft, case_number: str, values: dict[str, str]) -> str | None:
    from .assignment_catalog import canonical_act_date

    current = assignment.values or {}
    number = " ".join((values.get("outgoing_number") or "").casefold().split())
    saved_number = current.get("outgoing_number")
    if (not number or saved_number is None or number != " ".join(str(saved_number).casefold().split())
            or not current.get("outgoing_debtor_card_id")):
        return None
    previous = (normalize_case_number(assignment.case_number), canonical_act_date(current.get("case_date", "")))
    submitted = (normalize_case_number(case_number), canonical_act_date((values.get("case_date") or "").strip()))
    if not all(previous) or previous == submitted:
        return None
    return json.dumps(submitted, ensure_ascii=False) if all(submitted) else ""


def update_assignment_draft(
    db: Session,
    assignment_id: int,
    user_id: int,
    expected_version: int,
    case_number: str,
    values: dict[str, str],
    status: str,
    *,
    outgoing_confirmation: str = "",
) -> AssignmentDraft:
    source = None
    _check_unbound_kad_applicant(db, assignment_id)
    if status == "ready_for_review":
        source = lock_assignment_completion_source(db, assignment_id)
    assignment = db.scalar(
        select(AssignmentDraft)
        .where(AssignmentDraft.id == assignment_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if assignment is None:
        raise DraftNotReady("Черновик назначения не найден")
    if status not in ASSIGNMENT_STATUSES:
        raise DraftNotReady("Недопустимый статус черновика")
    normalized_case = _checked_case_number(case_number)
    normalized_values = {}
    for name, _label in ASSIGNMENT_FIELDS:
        value = (values.get(name) or "").strip()
        if len(value) > MAX_FIELD_CHARACTERS:
            raise DraftNotReady("Одно из полей превышает 2000 символов")
        normalized_values[name] = value

    current_values = assignment.values or {}
    mode = normalized_values["workflow_mode"] or current_values.get("workflow_mode", "")
    if mode == "refusal":
        normalized_values["practitioner_appointment_date"] = ""
    appointment_date = normalized_values["practitioner_appointment_date"]
    if appointment_date and appointment_date != current_values.get("practitioner_appointment_date"):
        from .assignment_catalog import canonical_act_date

        canonical_date = canonical_act_date(appointment_date)
        if canonical_date is None:
            raise DraftNotReady("Укажите дату назначения АУ в формате ДД.ММ.ГГГГ")
        normalized_values["practitioner_appointment_date"] = canonical_date
    if current_values.get(_KAD_PREPARED) is True:
        raise DraftNotReady("Сначала подтвердите должника в исходном задании КАД")
    # Protected source hints and association receipts are never accepted from
    # browser text fields. Keep their original capture across ordinary edits.
    if "_appointment_source_values" in current_values:
        normalized_values["_appointment_source_values"] = current_values["_appointment_source_values"]
    staged_kad_review = current_values.get(_KAD_SOURCE_REVIEW) is True
    if staged_kad_review:
        normalized_values[_KAD_SOURCE_REVIEW] = True
    office_handoff = current_values.get(_OFFICE_HANDOFF) is True
    if office_handoff:
        normalized_values[_OFFICE_HANDOFF] = True
    if status == "ready_for_review":
        check_assignment_source(db, source, normalized_case, normalized_values)
    if normalized_values["practitioner_reference"] and not mode:
        mode = "normal"
    if mode and mode not in ("normal", "refusal"):
        raise DraftNotReady("Выберите обычное назначение или отказ")
    if mode:
        normalized_values["workflow_mode"] = mode
        region = normalized_values["workflow_region"] or current_values.get("workflow_region", "standard")
        if region not in WORKFLOW_REGIONS:
            raise DraftNotReady("Выберите регион комплекта документов")
        normalized_values["workflow_region"] = region
        protocol_date = normalized_values["protocol_date"]
        if protocol_date:
            try:
                datetime.strptime(protocol_date, "%d.%m.%Y")
            except ValueError as exc:
                raise DraftNotReady("Укажите дату протокола в формате ДД.ММ.ГГГГ") from exc
        ordinal = normalized_values["protocol_item_number"]
        if ordinal and (not re.fullmatch(r"[1-9][0-9]*", ordinal)):
            raise DraftNotReady("Порядковый номер в протоколе должен быть положительным целым числом")
        # Older editor versions omitted this disabled field. Never reset an opt-out.
        publication = normalized_values["publication"] or current_values.get("publication") or "1"
        if publication not in {"0", "1"}:
            raise DraftNotReady("Проверьте выбор публикации в СРОАрбитре.")
        normalized_values["publication"] = publication
        normalized_values["refusal"] = "1" if mode == "refusal" else ""
        normalized_values["archive"] = ""
        if mode == "refusal":
            normalized_values.update(comments="Отказ", practitioner="", practitioner_reference="",
                                     next_hearing="", archive="1")
        elif normalized_values["comments"] == "Отказ" and current_values.get("workflow_mode") == "refusal":
            normalized_values["comments"] = ""
        # Legacy practitioner text remains editable internal data. Only an
        # explicit reference validated against the catalogue establishes a link.
        reference = normalized_values["practitioner_reference"]
        if mode == "normal" and reference:
            from .assignment_catalog import resolve_practitioner
            completing = status == "ready_for_review" and assignment.status != status
            if reference == current_values.get("practitioner_reference") and not completing:
                # Catalogue refreshes must not block unrelated edits or silently rename a saved choice.
                normalized_values["practitioner"] = current_values.get("practitioner") or ""
            else:
                practitioner = resolve_practitioner(reference)
                if practitioner is None:
                    raise DraftNotReady("Выберите управляющего из действующего справочника СРО")
                normalized_values["practitioner_reference"] = practitioner["id"]
                normalized_values["practitioner"] = practitioner["name"]
    for direction in assignment_choices.DIRECTIONS:
        choice = direction + "_choice"
        key = f"_{direction}_document"
        number = normalized_values[direction + "_number"]
        if values.get(choice):
            if not assignment.debtor_card or len(values[choice]) > 2048:
                raise DraftNotReady("Выберите документ заново.")
            signature = assignment_choices.signer(user_id, assignment, expected_version, direction,
                                                   normalized_case, normalized_values["case_date"])
            try:
                normalized_values[key] = assignment_choices.read_choice(values[choice], number, signature)
            except ValueError as exc:
                raise DraftNotReady(str(exc)) from None
        elif (choice not in values and current_values.get(key) and number == current_values[key]["number"]
              and assignment.case_number == normalized_case
              and normalized_values["case_date"] == current_values.get("case_date")):
            normalized_values[key] = current_values[key]
    if normalized_values["outgoing_number"]:
        debtor_card_id = getattr(assignment, "debtor_card_id", None)
        if debtor_card_id is None:
            raise DraftNotReady("Сначала свяжите назначение с карточкой должника для исходящего номера")
        normalized_values["outgoing_debtor_card_id"] = str(debtor_card_id)

    if office_handoff and status == "ready_for_review":
        debtor = db.scalar(
            select(DebtorCardDraft)
            .where(DebtorCardDraft.id == assignment.debtor_card_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        check_assignment_debtor(db, source, debtor, staged_kad_review)
        missing = missing_office_completion_fields(normalized_case, normalized_values, mode)
        if missing:
            raise DraftNotReady("Чтобы завершить назначение, заполните поля: " + ", ".join(label for _, label in missing))
        for name, label in (("case_date", "Дата акта"), ("next_hearing", "Дата следующего заседания")):
            if normalized_values[name]:
                try:
                    datetime.strptime(normalized_values[name], "%d.%m.%Y")
                except ValueError as exc:
                    raise DraftNotReady(f"{label}: укажите дату в формате ДД.ММ.ГГГГ") from exc

    unchanged = (
        assignment.case_number == normalized_case
        and assignment.values == normalized_values
        and assignment.status == status
    )
    if assignment.version != expected_version:
        # A response may be lost after the commit. Treat a stale replay as
        # successful only when the requested full state is already present.
        if expected_version < assignment.version and unchanged:
            return assignment
        raise DraftConflict("Черновик уже изменён другим сотрудником; обновите страницу")
    if unchanged:
        return assignment
    confirmation = outgoing_reuse_confirmation(assignment, normalized_case, normalized_values)
    if confirmation == "":
        raise DraftNotReady("Укажите дело и дату акта либо очистите исходящий номер.")
    if confirmation is not None and outgoing_confirmation != confirmation:
        raise DraftNotReady(
            "Этот исходящий номер связан с прежним актом. Сверьте его для новых данных и подтвердите в форме."
        )
    assignment.case_number = normalized_case
    assignment.values = normalized_values
    assignment.status = status
    assignment.updated_by_id = user_id
    assignment.version += 1
    db.flush()
    return assignment
