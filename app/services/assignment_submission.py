"""One reviewed assignment snapshot and durable SRO operation receipts."""

from dataclasses import astuple
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import os
import re
import time

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from sro_robot.core.validators import valid_inn
from sro_robot.platform.assignment_binding import DocumentBinding
from sro_robot.platform.assignment_print import _PERSON_CARD, _card_url
from ..db.models import AssignmentSroEffect, Task
from ..settings import settings
from . import assignments, tasks
from .assignment_catalog import canonical_act_date, resolve_practitioner
from .assignment_documents import DocumentError


_SUPPORTED = {
    "arbitration_court", "incoming_number", "case_date", "judge_name", "judge_code", "applicant",
    "applicant_address", "practitioner", "creditors", "annotation", "comments", "outgoing_number",
    "next_hearing", "practitioner_appointment_date", "publication", "archive", "workflow_mode",
    "protocol_number", "protocol_item_number", "protocol_date", "refusal", "workflow_region",
    "practitioner_reference",
}


def _saved_person(db, card):
    """A name without INN is searchable only with this revision's verified GUID."""
    from .person_submission import decision_matches

    task = db.get(Task, card.source_task_id, populate_existing=True) if card.source_task_id else None
    url = tasks.saved_sro_record_url(task)
    if (not url or not assignments.submitted_person_source(task) or not _card_url(url, _PERSON_CARD)
            or url.endswith("00000000-0000-0000-0000-000000000000")
            or task.preview_destination.get("form") != url or task.preview_destination.get("mode") != "direct"
            or task.preview_destination.get("add_started") is not True
            or (assignments.card_of(task).inn.value or "").strip()
            or not decision_matches(db, task, task.approved_by_id)):
        raise DocumentError("Без ИНН нужна подтверждённая карточка должника из СРОАрбитра. Сверьте исходное задание.")
    try:
        assignments.check_assignment_debtor(db, task, card, staged_kad_review=False)
    except assignments.DraftNotReady as exc:
        raise DocumentError(str(exc)) from exc
    return url


def snapshot(draft, docket, *, db):
    values = dict(draft.values)
    card = draft.debtor_card
    inn = card.inn or ""
    expected = "[0-9]{10}" if card.entity_kind == "legal_entity" else "[0-9]{12}"
    person_url = _saved_person(db, card) if not inn and card.entity_kind == "person" else None
    if not person_url and (card.entity_kind not in assignments.ENTITY_KINDS
                           or not re.fullmatch(expected, inn) or not valid_inn(inn)):
        raise DocumentError("Для точной привязки нужен проверенный ИНН должника.")
    unsupported = [label for key, label in assignments.ASSIGNMENT_FIELDS if key not in _SUPPORTED and values.get(key)]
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
    data = dict(docket=docket, debtor=card.display_name, inn=inn, registration=registration, values=values)
    if person_url:
        data["person_url"] = person_url
    if card.entity_kind == "sole_proprietor":
        data["sole_proprietor"] = True
    if card.entity_kind == "legal_entity":
        try:
            data.update(ogrn=card.ogrn or "", firm_binding=assignments.firm_registry_binding(db, card))
        except (assignments.DraftNotReady, assignments.DraftConflict) as exc:
            raise DocumentError(str(exc)) from exc
    return data


def digest(*parts):
    return sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _readback_key(draft):
    return digest("assignment-readback", draft.id, draft.version, draft.debtor_card_id, draft.debtor_card.version)


def begin_recheck(db, draft):
    """Suspend only the display receipt during a fresh check. Keep all write claims."""
    proof = db.get(AssignmentSroEffect, _readback_key(draft), with_for_update=True)
    if proof and proof.operation == "assignment_readback" and proof.assignment_id == draft.id:
        proof.operation = "assignment_recheck"
        db.commit()


def _assignment_url(url):
    try:
        return bool(url and _card_url(url) and not url.endswith("00000000-0000-0000-0000-000000000000"))
    except ValueError:
        return False


class ReconciliationRequired(DocumentError):
    """An existing claim cannot be closed by this readback."""


def _confirmed_state(effect):
    if effect.confirmed_at is not None:
        if effect.operation == "assignment" and effect.save_started_at is not None:
            return "saved"
        if effect.operation == "assignment_match" and effect.save_started_at is None:
            return "existing"
    return None


def _locked_effects(db, keys):
    return db.scalars(select(AssignmentSroEffect).where(AssignmentSroEffect.key.in_(keys))
                      .order_by(AssignmentSroEffect.key).with_for_update()
                      .execution_options(populate_existing=True)).all()


def _readback_effect(db, draft, address, scope, keys):
    if (not _assignment_url(address) or len(keys) != 3 or len(set(keys)) != 3
            or keys[0] != digest("assignment", draft.id)):
        raise ReconciliationRequired("Проверьте ссылку и реквизиты назначения в СРОАрбитре.")
    effects = _locked_effects(db, keys)
    if not effects:
        return None
    effect = next((row for row in effects if row.key == keys[0]), None)
    if (effect is None or effect.prepared_url != address or len(effects) != len(keys)
            or any(row.assignment_id != draft.id or row.scope != scope or row.user_id != effect.user_id
                   or row.operation != effect.operation or row.confirmed_at is None for row in effects)
            or not _confirmed_state(effect)):
        raise ReconciliationRequired("Сверьте назначение, дело и исходящий документ в СРОАрбитре.")
    return effect


def _document_ids(bindings):
    ids = {b.control: b.guid.lower() for b in bindings}
    return dict(incoming_guid=ids.get("ctrl_selector1"), outgoing_guid=ids["ctrl_selector2"])


def _receipt_scope(effect):
    return digest(effect.scope, effect.prepared_url, effect.incoming_guid, effect.outgoing_guid)


def _check_document_ids(effect, bindings):
    if bindings and any(getattr(effect, key) != value for key, value in _document_ids(bindings).items()):
        raise ReconciliationRequired("Связанные документы изменились. Сверьте назначение в СРОАрбитре.")


def verify_readback(db, draft, address, scope, keys, *, bindings=()):
    """Require the confirmed reservations and current revision before collecting forms again."""
    effect = _readback_effect(db, draft, address, scope, keys)
    if not effect or not _valid_proof(db.get(AssignmentSroEffect, _readback_key(draft), populate_existing=True), effect):
        raise ReconciliationRequired("Сначала сверьте сохранение назначения в СРОАрбитре.")
    _check_document_ids(effect, bindings)


def record_readback(db, draft, actor, address, scope, keys, *, bindings=(), collection_session=None):
    """Attach a display receipt to the locked revision within the verification transaction."""
    effect = _readback_effect(db, draft, address, scope, keys)
    now = datetime.now(timezone.utc)
    proof_key = _readback_key(draft)
    proof = db.get(AssignmentSroEffect, proof_key)
    if effect is None:
        if proof is not None:
            raise ReconciliationRequired("Сверьте назначение в СРОАрбитре.")
        # Match and Add compete for the same keys. Only the primary row owns the URL.
        for key in sorted(keys):
            row = AssignmentSroEffect(key=key, operation="assignment_match", assignment_id=draft.id,
                                      user_id=actor, scope=scope, confirmed_at=now)
            if key == keys[0]:
                row.prepared_url = address
                effect = row
                if bindings:
                    for field, value in _document_ids(bindings).items():
                        setattr(row, field, value)
            db.add(row)
    _check_document_ids(effect, bindings)
    if proof is None:
        db.add(AssignmentSroEffect(key=proof_key, operation="assignment_readback", assignment_id=draft.id,
                                   user_id=actor, scope=_receipt_scope(effect), confirmed_at=now))
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise ReconciliationRequired("Назначение, дело или исходящий документ уже связаны с другой записью.") from None
    else:
        if proof.operation == "assignment_recheck":
            proof.operation = "assignment_readback"
        if not _valid_proof(proof, effect):
            raise ReconciliationRequired("Изменились связи назначения. Сверьте их в СРОАрбитре.")
    state = _confirmed_state(effect)
    if collection_session is not None and state == "saved" and effect.user_id == actor:
        # Only a newly saved card can open this window. A recheck never extends it.
        db.add(AssignmentSroEffect(key=digest("assignment-forms", proof_key), operation="assignment_forms",
                                   assignment_id=draft.id, user_id=actor, confirmed_at=now,
                                   scope=digest(collection_session, scope, address)))
    return state


def can_resume_collection(db, draft, actor, session, scope, address):
    """Continue only a recent Office Save by this employee in the same SRO session."""
    now = datetime.now(timezone.utc)
    return db.scalar(select(AssignmentSroEffect.key).where(
        AssignmentSroEffect.key == digest("assignment-forms", _readback_key(draft)),
        AssignmentSroEffect.operation == "assignment_forms",
        AssignmentSroEffect.assignment_id == draft.id, AssignmentSroEffect.user_id == actor,
        AssignmentSroEffect.scope == digest(session, scope, address),
        AssignmentSroEffect.confirmed_at.between(now - timedelta(minutes=10), now),
    )) is not None and not print_requested(db, draft.id)


def _valid_proof(proof, effect):
    return (proof and proof.operation == "assignment_readback" and proof.confirmed_at is not None
            and proof.assignment_id == effect.assignment_id and proof.scope == _receipt_scope(effect))


def assignment_receipts(db, drafts, *, user_id=None):
    """Only a verified readback of the current assignment and debtor may supply a link."""
    keys = [digest("assignment", draft.id) for draft in drafts]
    keys.extend(_readback_key(draft) for draft in drafts if draft.debtor_card and draft.status == "ready_for_review")
    rows = db.scalars(select(AssignmentSroEffect).where(AssignmentSroEffect.key.in_(keys))
                      .execution_options(populate_existing=True))
    effects = {row.key: row for row in rows}
    receipts = {}
    for draft in drafts:
        effect = effects.get(digest("assignment", draft.id))
        if not effect:
            continue
        receipts[draft.id] = {"state": "reconcile", "url": ""}
        address = effect.prepared_url
        if effect.assignment_id != draft.id or not _assignment_url(address):
            continue
        if effect.confirmed_at is None:
            if effect.operation == "assignment" and effect.save_started_at is None and effect.user_id == user_id:
                receipts[draft.id]["state"] = "prepared"
            continue
        if not draft.debtor_card or draft.status != "ready_for_review":
            continue
        proof = effects.get(_readback_key(draft))
        if _valid_proof(proof, effect) and (state := _confirmed_state(effect)):
            receipts[draft.id] = {"state": state, "url": address}
    return receipts


def choice_token(scope, user_id, session_id, bindings, annotation, token="", *, addresses=()):
    """Short-lived proof of the same role-specific IDs. Never accept browser-supplied IDs."""
    expiry = int(time.time()) + 600
    if token:
        if not re.fullmatch("[0-9]{10}\\.[a-f0-9]{64}", token) or int(token[:10]) <= time.time():
            raise DocumentError("Срок проверки истёк. Повторите выбор.")
        expiry = int(token[:10])
    identity = digest("assignment choices", scope, user_id, session_id, expiry, annotation, addresses,
                      [astuple(b) for b in bindings])
    signature = hmac.new(settings.secret_key.encode(), identity.encode(), sha256).hexdigest()
    result = f"{expiry}.{signature}"
    if token and not hmac.compare_digest(token, result):
        raise DocumentError("Связанные записи изменились. Повторите выбор.")
    return result


def effect_scope(scope, bindings):
    """A document can change under the same GUID while a Save is unresolved."""
    return digest(scope, [
        (b.control, b.guid.lower(), b.query, b.registration, b.date, b.annotation, b.registration_only, b.document_date)
        if isinstance(b, DocumentBinding) else (b.control, b.guid.lower())
        for b in bindings
    ])


def create_keys(assignment_id, data, bindings):
    outgoing = next(b.guid for b in bindings if b.control == "ctrl_selector2")
    return [digest("assignment", assignment_id), digest("docket", data["docket"]),
            digest("outgoing", outgoing.lower())]


def prepared_effect(db, keys, assignment_id, user_id, scope, *, refresh=False):
    effects = _locked_effects(db, keys)
    if not effects:
        return None
    primary = next((effect for effect in effects if effect.key == keys[0]), None)
    if (len(effects) != len(keys) or primary is None or len({effect.scope for effect in effects}) != 1 or any(
        effect.operation != "assignment" or effect.assignment_id != assignment_id
        or effect.user_id != user_id or (not refresh and effect.scope != scope) or effect.confirmed_at is not None
        for effect in effects
    ) or not primary.prepared_url or primary.save_started_at is not None):
        raise ReconciliationRequired("Создание уже запрашивали. Сверьте назначение в СРОАрбитре.")
    return primary.prepared_url


def refresh_prepared_scope(db, keys, assignment_id, user_id, scope, owned, *, bindings=()):
    if prepared_effect(db, keys, assignment_id, user_id, scope, refresh=True) != owned:
        raise DocumentError("Бланк назначения изменился. Сверьте назначение в СРОАрбитре.")
    effect = db.get(AssignmentSroEffect, keys[0])
    if effect.scope != scope:
        if bindings:
            for field, value in _document_ids(bindings).items():
                setattr(effect, field, value)
        db.execute(update(AssignmentSroEffect).where(AssignmentSroEffect.key.in_(keys)).values(scope=scope))
        db.commit()
    else:
        _check_document_ids(effect, bindings)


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
        raise DocumentError("Бланк назначения изменился. Сверьте назначение в СРОАрбитре.")
    effect = db.get(AssignmentSroEffect, keys[0])
    effect.save_started_at = datetime.now(timezone.utc)
    db.commit()


def print_requested(db, assignment_id):
    return db.scalar(select(AssignmentSroEffect.key).where(
        (AssignmentSroEffect.key == digest("eligibility", assignment_id))
        | ((AssignmentSroEffect.assignment_id == assignment_id) & (AssignmentSroEffect.operation == "eligibility"))
    ).limit(1)) is not None


def print_keys(assignment_id, first, copies):
    return [digest("eligibility", assignment_id)] + [
        digest("eligibility-number", n) for n in range(first, first + copies)
    ]


def claim(db, keys, operation, assignment_id, user_id, scope, *, bindings=()):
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
            documents = _document_ids(bindings) if bindings and operation == "assignment" and key == keys[0] else {}
            db.add(AssignmentSroEffect(key=key, operation=operation, assignment_id=assignment_id,
                                       user_id=user_id, scope=scope, **documents))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise DocumentError("Запрос или номер уже использован. Сверьте результат в СРОАрбитре.") from None
    except SQLAlchemyError:
        db.rollback()
        raise DocumentError("Не удалось подтвердить регистрацию запроса. Проверьте состояние.") from None


def check_available(db, keys):
    if db.scalar(select(AssignmentSroEffect.key).where(AssignmentSroEffect.key.in_(keys)).limit(1)):
        raise ReconciliationRequired("Создание уже запрашивали. Сверьте назначение в СРОАрбитре.")


def confirm_readback(db, keys, assignment_id, user_id, scope, owned):
    """Close the original Save claim after registry readback of its exact card."""
    effect = db.get(AssignmentSroEffect, keys[0])
    if effect is None:
        return False
    if (effect.operation == "assignment_match" and effect.assignment_id == assignment_id
            and effect.prepared_url == owned and effect.scope == scope and effect.confirmed_at is not None):
        return False
    if (effect.operation != "assignment" or effect.assignment_id != assignment_id
            or effect.scope != scope or effect.prepared_url != owned):
        raise ReconciliationRequired("Найденное назначение отличается от отправленного. Сверьте суд и реквизиты в реестре.")
    if effect.user_id != user_id or effect.save_started_at is None or effect.confirmed_at is not None:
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
