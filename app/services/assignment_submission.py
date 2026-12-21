"""One reviewed assignment snapshot and durable SRO operation receipts."""

from dataclasses import astuple
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import os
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


def photo_token(scope, user_id, session_id, bindings, owned, *, screenshot=None, token=""):
    """Authorize only the exact assignment shown in the operator's native photo."""
    if token:
        if not re.fullmatch(r"[0-9]{10}\.[a-f0-9]{64}\.[a-f0-9]{64}", token):
            raise DocumentError("Сначала заполните назначение в СРОАрбитре и проверьте снимок.")
        expires, photo_digest, _ = token.split(".")
        if int(expires) <= time.time():
            raise DocumentError("Срок снимка истёк. Обновите снимок назначения.")
    else:
        if (not isinstance(screenshot, bytes) or not screenshot.startswith(b"\x89PNG\r\n\x1a\n")
                or len(screenshot) > 4 * 1024 * 1024):
            raise DocumentError("Не удалось получить снимок формы назначения.")
        expires = str(int(time.time()) + 600)
        photo_digest = sha256(screenshot).hexdigest()
    identity = digest("assignment photo", scope, user_id, session_id, owned, expires, photo_digest,
                      [astuple(binding) for binding in bindings])
    signature = hmac.new(settings.secret_key.encode(), identity.encode(), sha256).hexdigest()
    result = f"{expires}.{photo_digest}.{signature}"
    if token and not hmac.compare_digest(token, result):
        raise DocumentError("Назначение или связанные записи изменились. Обновите снимок.")
    return result


def prepared_effect(db, keys, assignment_id, user_id, scope, *, refresh=False):
    effects = db.scalars(select(AssignmentSroEffect).where(AssignmentSroEffect.key.in_(keys))
                         .order_by(AssignmentSroEffect.key).with_for_update()).all()
    if not effects:
        return None
    primary = next((effect for effect in effects if effect.key == keys[0]), None)
    if (len(effects) != len(keys) or primary is None or len({effect.scope for effect in effects}) != 1 or any(
        effect.operation != "assignment" or effect.assignment_id != assignment_id
        or effect.user_id != user_id or (not refresh and effect.scope != scope) or effect.confirmed_at is not None
        for effect in effects
    ) or not primary.prepared_url or primary.save_started_at is not None):
        raise DocumentError("Создание уже запрашивали. Сверьте назначение в СРОАрбитре.")
    return primary.prepared_url


def refresh_prepared_scope(db, keys, assignment_id, user_id, scope, owned):
    if prepared_effect(db, keys, assignment_id, user_id, scope, refresh=True) != owned:
        raise DocumentError("Бланк назначения изменился. Обновите снимок.")
    effect = db.get(AssignmentSroEffect, keys[0])
    if effect.scope != scope:
        db.execute(update(AssignmentSroEffect).where(AssignmentSroEffect.key.in_(keys)).values(scope=scope))
        db.commit()


def record_prepared(db, key, assignment_id, user_id, scope, owned):
    effect = db.get(AssignmentSroEffect, key, with_for_update=True)
    if (effect is None or effect.operation != "assignment" or effect.assignment_id != assignment_id
            or effect.user_id != user_id or effect.scope != scope or effect.prepared_url is not None
            or effect.save_started_at is not None or effect.confirmed_at is not None):
        raise DocumentError("Не удалось связать новый бланк с назначением.")
    effect.prepared_url = owned
    db.commit()


def start_prepared_save(db, keys, assignment_id, user_id, scope, owned):
    if prepared_effect(db, keys, assignment_id, user_id, scope) != owned:
        raise DocumentError("Бланк назначения изменился. Обновите снимок.")
    effect = db.get(AssignmentSroEffect, keys[0])
    effect.save_started_at = datetime.now(timezone.utc)
    db.commit()


def print_requested(db, assignment_id):
    return db.scalar(select(AssignmentSroEffect.key).where(
        AssignmentSroEffect.key == digest("eligibility", assignment_id)
    )) is not None


def print_keys(assignment_id, first, copies):
    return [digest("eligibility", assignment_id)] + [
        digest("eligibility-number", n) for n in range(first, first + copies)
    ]


def claim(db, keys, operation, assignment_id, user_id, scope):
    # A clean Office database cannot carry the old assignment foreign keys.
    # Preserve the global number reservations without importing any case data.
    if operation == "eligibility":
        archived = os.environ.get("SRO_ARCHIVED_PRINT_KEYS", "").split()
        if any(not re.fullmatch(r"[a-f0-9]{64}", key) for key in archived):
            raise DocumentError("Не удалось проверить ранее занятые номера печати.")
        if set(archived).intersection(keys):
            raise DocumentError("Номер экземпляра уже использован. Сверьте результат в СРОАрбитре.")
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


def confirm_readback(db, keys, assignment_id, user_id, scope, owned):
    """Close the original Save claim after registry readback of its exact card."""
    effect = db.get(AssignmentSroEffect, keys[0])
    if (effect is None or effect.operation != "assignment" or effect.assignment_id != assignment_id
            or effect.user_id != user_id or effect.scope != scope or effect.prepared_url != owned
            or effect.save_started_at is None or effect.confirmed_at is not None):
        return False
    confirm(db, keys, "assignment", assignment_id, user_id, scope)
    return True


def confirm(db, keys, operation, assignment_id, user_id, scope):
    result = db.execute(update(AssignmentSroEffect).where(
        AssignmentSroEffect.key.in_(keys), AssignmentSroEffect.confirmed_at.is_(None),
        AssignmentSroEffect.operation == operation, AssignmentSroEffect.assignment_id == assignment_id,
        AssignmentSroEffect.user_id == user_id, AssignmentSroEffect.scope == scope,
    ).values(confirmed_at=datetime.now(timezone.utc)))
    if result.rowcount != len(keys):
        raise DocumentError("Проверьте состояние запроса.")
