"""One reviewed assignment snapshot and durable SRO operation receipts."""

from dataclasses import astuple
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import re
import time

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from sro_robot.core.validators import valid_inn
from ..db.models import AssignmentSroEffect
from ..settings import settings
from .assignment_catalog import canonical_act_date, resolve_practitioner
from .assignment_documents import DocumentError
from .assignments import ASSIGNMENT_FIELDS


_SUPPORTED = {
    "arbitration_court", "incoming_number", "case_date", "judge_name", "judge_code", "applicant",
    "applicant_address", "practitioner", "creditors", "annotation", "comments", "outgoing_number",
    "next_hearing", "practitioner_appointment_date", "publication", "archive", "workflow_mode",
    "protocol_number", "protocol_item_number", "protocol_date", "refusal", "workflow_region",
    "practitioner_reference",
}


def snapshot(draft, docket):
    values = dict(draft.values)
    card = draft.debtor_card
    inn = card.inn or ""
    if not valid_inn(inn) or not re.fullmatch("[0-9]{12}" if card.entity_kind == "person" else "[0-9]{10}", inn):
        raise DocumentError("Для точной привязки нужен проверенный ИНН должника.")
    unsupported = [label for key, label in ASSIGNMENT_FIELDS if key not in _SUPPORTED and values.get(key)]
    if unsupported:
        raise DocumentError("Эти поля требуют ручного переноса в СРОАрбитр. " + ", ".join(unsupported))
    for key in ("case_date", "protocol_date", "practitioner_appointment_date", "next_hearing"):
        if values.get(key):
            values[key] = canonical_act_date(values[key])
            if not values[key]:
                raise DocumentError("Проверьте даты назначения. Для переноса нужна дата без времени.")
    manager = resolve_practitioner(values.get("practitioner_reference", "")) if values["workflow_mode"] == "normal" else None
    registration = (manager or {}).get("registry_number")
    if values["workflow_mode"] == "normal" and (not registration or manager["name"] != values.get("practitioner")):
        raise DocumentError("Уточните номер управляющего в реестре.")
    return dict(docket=docket, debtor=card.display_name, inn=inn, registration=registration, values=values)


def digest(*parts):
    return sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def preview(scope, user_id, session_id, bindings, token=""):
    """Short-lived proof of the same role-specific IDs. Never accept browser-supplied IDs."""
    expiry = int(time.time()) + 600
    if token:
        if not re.fullmatch("[0-9]{10}\\.[a-f0-9]{64}", token) or int(token[:10]) <= time.time():
            raise DocumentError("Срок проверки истёк. Проверьте связи заново.")
        expiry = int(token[:10])
    identity = digest(scope, user_id, session_id, expiry, [astuple(b) for b in bindings])
    signature = hmac.new(settings.secret_key.encode(), identity.encode(), sha256).hexdigest()
    result = f"{expiry}.{signature}"
    if token and not hmac.compare_digest(token, result):
        raise DocumentError("Связанные записи изменились. Проверьте их заново.")
    return result


def create_keys(assignment_id, data, bindings):
    outgoing = next(b.guid for b in bindings if b.control == "ctrl_selector2")
    return [digest("assignment", assignment_id), digest("docket", data["docket"]),
            digest("outgoing", outgoing.lower())]


def print_keys(assignment_id, first, copies):
    return [digest("eligibility", assignment_id)] + [
        digest("eligibility-number", n) for n in range(first, first + copies)
    ]


def claim(db, keys, operation, assignment_id, user_id, scope):
    # Unique keys serialize different employees and overlapping number ranges.
    try:
        for key in sorted(keys):
            db.add(AssignmentSroEffect(key=key, operation=operation, assignment_id=assignment_id,
                                       user_id=user_id, scope=scope))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise DocumentError("Запрос или номер уже использован. Сверьте результат в СРОАрбитре.") from None
    except SQLAlchemyError:
        db.rollback()
        raise DocumentError("Не удалось подтвердить регистрацию запроса. Проверьте состояние.") from None


def check_available(db, keys):
    if db.scalar(select(AssignmentSroEffect.key).where(AssignmentSroEffect.key.in_(keys)).limit(1)):
        raise DocumentError("Создание уже запрашивали. Сверьте назначение в СРОАрбитре.")


def confirm(db, keys, operation, assignment_id, user_id, scope):
    result = db.execute(update(AssignmentSroEffect).where(
        AssignmentSroEffect.key.in_(keys), AssignmentSroEffect.confirmed_at.is_(None),
        AssignmentSroEffect.operation == operation, AssignmentSroEffect.assignment_id == assignment_id,
        AssignmentSroEffect.user_id == user_id, AssignmentSroEffect.scope == scope,
    ).values(confirmed_at=datetime.now(timezone.utc)))
    if result.rowcount != len(keys):
        raise DocumentError("Проверьте состояние запроса.")
