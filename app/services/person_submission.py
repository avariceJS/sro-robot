"""Bind one employee decision to one isolated debtor form and verified result."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import time
from urllib.parse import urlsplit

from sqlalchemy import or_, select, text

from sro_robot.platform.client import PERSON_GUID_QUERY, SroClient

from .. import training
from ..db.base import session_scope
from ..db.models import DebtorCardDraft, Event, Task, TaskStatus, User
from ..settings import settings
from . import assignments, auth, sro_person_preview, tasks
from .artifacts import read_screenshot
from .browser_gate import DbReviewGate, POLL_S
from .fields import card_of, person_address_note, scenario_of
from .sro_account_lock import sro_account_lease

logger = logging.getLogger(__name__)


def enabled() -> bool:
    return not (settings.sro_recognition_only or settings.sro_existing_card_test_mode
                or settings.sro_local_person_window)


def supports_direct(task) -> bool:
    return bool(task and (task.scenario == "person_card" or (
        task.scenario == "entity_review" and card_of(task).entity_kind.value == "legal_entity"
    )))


def available(task, user) -> bool:
    return bool(enabled() and task.status == TaskStatus.approved and supports_direct(task)
                and (task.scenario == "person_card" or task.owned_add_state == "not_started")
                and task.preview_mode == "live_session" and task.approved_by_id == user.id
                and not (task.browser_decision or task.screenshots or task.preview_destination or task.record_url)
                and getattr(user, "is_active", False) and getattr(user, "sro_login", "").strip())


def can_redeliver(task, user_id: int) -> bool:
    dest = getattr(task, "preview_destination", None) or {}
    return bool(dest.get("submission") and enabled() and task.approved_by_id == user_id
                and ((task.status == TaskStatus.writing and not task.browser_decision and not task.screenshots)
                     or resume_pending(task))
                and task.dry_run and time.time() < dest.get("expires", 0))


def _record_url(task) -> str:
    url = (getattr(task, "preview_destination", None) or {}).get("form")
    if tasks._verified_person_record_url(url) and PERSON_GUID_QUERY.fullmatch(urlsplit(url).query):
        return url
    return ""


def can_resume(task, user) -> bool:
    dest = getattr(task, "preview_destination", None) or {}
    login = getattr(user, "sro_login", "") or ""
    nonblank = {"new_person_not_blank", "person_address_drift", "person_owned_drift"}
    return bool(
        enabled() and task.status == TaskStatus.awaiting_preview and task.scenario == "person_card"
        and getattr(task, "preview_mode", None) == "live_session"
        and getattr(task, "dry_run", False) and not getattr(task, "record_url", None)
        and dest.get("mode") == "manual" and dest.get("address_write") != "unknown"
        and (dest.get("address_write") != "started" or native_address_preview_allowed(task))
        and getattr(task, "error", "") not in (tasks.SRO_PREVIEW_FAILURE_MESSAGES[key] for key in nonblank)
        and (task.browser_decision in ("closed", "preview_failed")
             or (task.browser_decision == "expired"
                 and task.error == "Время ожидания истекло; форма закрыта без записи")
             or (resume_pending(task) and time.time() >= dest.get("expires", 0)))
        and dest.get("submission") and _record_url(task) and task.approved_by_id == user.id
        and getattr(user, "is_active", False) and login.strip()
        and dest.get("principal") == tasks._sro_principal_digest(login)
    )


def resume_pending(task) -> bool:
    dest = getattr(task, "preview_destination", None) or {}
    return bool(task.status == TaskStatus.awaiting_preview and task.browser_decision == "resume_requested"
                and dest.get("resume") is True and dest.get("mode") == "manual" and _record_url(task))


def native_address_preview_allowed(task) -> bool:
    return os.environ.get("SRO_NATIVE_ADDRESS_PREVIEW_TASK_ID") == str(task.id)


def address_only_save_allowed(task) -> bool:
    return os.environ.get("SRO_ADDRESS_ONLY_SAVE_TASK_ID") == str(task.id)


def _correction_has_evidence(task, card) -> bool:
    source = ((getattr(task, "recognized", None) or {}).get("address") or {})
    return bool(source.get("value") == card.address.value and card.address.value
                and not person_address_note(task, card.address.value, "registration"))


def _allowed_address(task, card) -> bool:
    dest = getattr(task, "preview_destination", None) or {}
    if dest.get("resume") and dest.get("prior_address_attempt"):
        return dest.get("address_kind") == "registration" and _correction_has_evidence(task, card)
    address = card.address.value
    kind = card.address_kind.value
    if not address:
        return True
    if kind != "registration":
        return False
    # Admission and the worker verify the approval digest and actor separately.
    # An unchanged employee-confirmed field still carries the original OCR warning.
    values = getattr(task, "values", None) or {}
    if getattr(task, "approved_by_id", None) and "address" in values:
        return values["address"] == address and values.get("address_kind") == kind
    return not person_address_note(task, address, kind)


def prepare_address_on_create(task, card) -> bool:
    return bool(address_only_save_allowed(task) and native_address_preview_allowed(task)
                and (card.address.value or "").strip() and _allowed_address(task, card))


def can_save_address_only(task, user) -> bool:
    if (not address_only_save_allowed(task) or not can_resume(task, user)
            or task.preview_destination.get("prior_address_attempt")
            or "prior_registration_attempt" in task.preview_destination
            or task.preview_destination.get("address_write") in ("started", "verified")):
        return False
    card = card_of(task)
    scenario = scenario_of(task)
    return bool((card.address.value or "").strip() and _allowed_address(task, card) and not scenario.submission_blockers(card))


def _registration_empty_review(task, user) -> bool:
    dest = getattr(task, "preview_destination", None) or {}
    if not (dest.get("address_write") == "started" and dest.get("address_review_only") is True
            and dest.get("empty_address_review") == dest.get("submission")
            and dest.get("address_write_started_at") and not dest.get("address_receipt")
            and "prior_registration_attempt" not in dest and dest.get("mode") == "manual"
            and dest.get("resume") is True and dest.get("native_address_preview") is True
            and task.browser_decision in ("closed", "expired") and can_resume(task, user)
            and address_only_save_allowed(task) and native_address_preview_allowed(task)
            and len(task.screenshots or []) == 1
            and str(task.screenshots[0]).endswith("_person_general_review.png")):
        return False
    card = card_of(task)
    return bool(card.address_kind.value == "actual" and _correction_has_evidence(task, card)
                and not scenario_of(task).submission_blockers(card))


def can_correct_registration(task, user) -> bool:
    """Offer one changed type only after a completed, same-form empty readback."""
    dest = getattr(task, "preview_destination", None) or {}
    return not dest.get("prior_address_attempt") and _registration_empty_review(task, user)


def _can_retry_registration(db, task, user, token: str) -> bool:
    """Bind the operator-only recovery to the latest reviewed, empty registration list."""
    dest = task.preview_destination
    prior = dest.get("prior_address_attempt")
    if not (_registration_empty_review(task, user) and dest.get("address_kind") == "registration"
            and isinstance(prior, dict) and prior.get("kind") == "actual"
            and prior.get("result") == "unconfirmed" and prior.get("started_at")
            and prior.get("empty_review") and prior["empty_review"] != dest["submission"]
            and tasks.person_window_debtor_id(task)):
        return False
    event = db.scalar(select(Event).where(
        Event.task_id == task.id, Event.kind == "preview_started",
    ).order_by(Event.created_at.desc(), Event.id.desc()).limit(1))
    if (not event or event.user_id != user.id or not event.payload
            or event.payload.get("preview_token") != token or event.payload.get("screenshot_count") != 1):
        return False
    try:
        return task.preview_screenshot_sha256 == [hashlib.sha256(read_screenshot(task.screenshots[0])).hexdigest()]
    except (OSError, ValueError, TypeError):
        return False


def resume(db, task, user, preview_token: str, *, save_address_only: bool = False,
           correct_registration: bool = False, retry_registration: bool = False) -> str:
    tasks.lock_task_for_update(db, task)
    if (not can_resume(task, user) or not preview_token
            or preview_token != tasks.preview_token(task) or not tasks.approval_matches(db, task)):
        raise ValueError("Этот бланк нельзя возобновить. Обновите задание и проверьте его состояние.")
    if save_address_only and not can_save_address_only(task, user):
        raise ValueError("Отдельное сохранение адреса для этого бланка недоступно.")
    if correct_registration and (save_address_only or not can_correct_registration(task, user)):
        raise ValueError("Сначала проверьте адрес в том же бланке без записи.")
    if retry_registration and (retry_registration is not True or save_address_only or correct_registration
                               or not _can_retry_registration(db, task, user, preview_token)):
        raise ValueError("Повторная подготовка адреса регистрации для этого бланка недоступна.")
    external = auth.active_external_state(db, user.id, settings.secret_key)
    if not external:
        raise ValueError("Войдите заново для подключения к СРОАрбитру.")
    dest = task.preview_destination
    if not matches(db, task, user, dest["submission"], dest.get("session_id")):
        raise ValueError("Внутренняя карточка изменилась. Сверьте её с заданием.")
    nonce = secrets.token_hex(24)
    next_destination = {
        **dest, "submission": nonce, "mode": "manual", "resume": True,
        "session_id": external[0], "expires": int(time.time()) + 600,
        "native_address_preview": native_address_preview_allowed(task),
    }
    next_destination.pop("empty_address_review", None)
    if correct_registration or retry_registration:
        marker = "prior_registration_attempt" if retry_registration else "prior_address_attempt"
        next_destination[marker] = {
            "started_at": next_destination.pop("address_write_started_at"),
            "result": "unconfirmed", "empty_review": dest["submission"],
            "kind": "registration" if retry_registration else "actual",
        }
        next_destination.pop("address_review_only")
        next_destination["address_write"] = "requested"
        next_destination["address_kind"] = "registration"
    elif save_address_only:
        next_destination["address_write"] = "requested"
    elif dest.get("prior_address_attempt") and dest.get("address_write") == "requested":
        # Restore the last hold without releasing a consumed operator recovery.
        prior = next_destination.get("prior_registration_attempt")
        if not prior:
            prior = next_destination.pop("prior_address_attempt")
            next_destination.pop("address_kind")
        next_destination["address_write_started_at"] = prior["started_at"]
        next_destination["address_write"] = "started"
        next_destination["address_review_only"] = True
    elif dest.get("address_write") == "started":
        next_destination["address_review_only"] = True
    elif dest.get("address_write") != "verified":
        next_destination.pop("address_write", None)
    task.preview_destination = next_destination
    task.browser_decision = "resume_requested"
    task.error = ""
    tasks.log(db, task, "writing_started", "Запрошено продолжение в том же бланке СРО",
              user_id=user.id, payload={"dry_run": True})
    db.flush()
    return nonce


def _valid_address_receipt(receipt) -> bool:
    return bool(isinstance(receipt, dict) and set(receipt) == {"row_count", "row_sha256"}
                and receipt["row_count"] == "1" and isinstance(receipt["row_sha256"], str)
                and re.fullmatch(r"[0-9a-f]{64}", receipt["row_sha256"]))


def _unknown_preview_snapshot(db, task_id: int, user_id: int, token: str):
    task = db.get(Task, task_id, with_for_update=True)
    dest = task.preview_destination if task else None
    if not (dest and task.status == TaskStatus.awaiting_preview and task.browser_decision == "save_unknown"
            and task.dry_run is False and not task.record_url and _record_url(task)
            and address_only_save_allowed(task) and native_address_preview_allowed(task)
            and dest.get("mode") == "manual" and dest.get("resume") is True
            and dest.get("native_address_preview") is True and dest.get("address_write") == "verified"
            and dest.get("address_kind") == "registration" and _valid_address_receipt(dest.get("address_receipt"))
            and dest.get("address_write_verified_at") and isinstance(dest.get("prior_address_attempt"), dict)
            and dest["prior_address_attempt"].get("kind") == "actual"
            and dest["prior_address_attempt"].get("result") == "unconfirmed"
            and not dest.get("prepare_address") and not dest.get("address_review_only")
            and "prior_unknown_save" not in dest and tasks.person_window_debtor_id(task)
            and len(task.screenshots or []) == 2 and task.screenshots[0].endswith("_person_general_review.png")
            and task.screenshots[1].endswith("_person_address_saved.png") and token == tasks.preview_token(task)):
        raise ValueError("Восстановление этого предпросмотра недоступно.")
    events = db.scalars(select(Event).where(Event.task_id == task_id)
                        .order_by(Event.created_at.desc(), Event.id.desc()).limit(4)).all()
    if ([e.kind for e in events] != ["preview_save_unknown", "preview_save_started", "decision_save", "preview_started"]
            or any(e.user_id != user_id for e in events)
            or any((e.payload or {}).get("preview_token") != token for e in events[1:])
            or events[3].payload.get("screenshot_count") != 2
            or task.preview_screenshot_sha256 != [hashlib.sha256(read_screenshot(p)).hexdigest()
                                                  for p in task.screenshots]):
        raise ValueError("История подтверждения или снимки изменились.")
    external = auth.active_external_state(db, user_id, settings.secret_key)
    if not external or not matches(db, task, db.get(User, user_id), dest["submission"], dest.get("session_id")):
        raise ValueError("Проверьте учётную запись и внутреннюю карточку.")
    card, scenario = card_of(task), scenario_of(task)
    if (card.address_kind.value != "actual" or not (card.address.value or "").strip()
            or scenario.validate(card) or scenario.submission_blockers(card)):
        raise ValueError("Данные бланка изменились.")
    return task, external, card, scenario, events[0].id


def recover_unknown_preview(task_id: int, user_id: int, preview_token: str) -> str:
    """Operator-only, single readback of an uncertain manual Save. Never invoke Save here."""
    with sro_account_lease(user_id, shared=False):
        with session_scope() as db:
            task, external, card, scenario, event_id = _unknown_preview_snapshot(db, task_id, user_id, preview_token)
            url = _record_url(task)
            receipt = dict(task.preview_destination["address_receipt"])
        with SroClient(dry_run=True, prepare_only=True, session_state=external[1],
                       operator_save_enabled=False, owned_add_required=True) as client:
            if sro_person_preview.existing_target(client, card, before_add=True) is not None:
                raise ValueError("В реестре уже есть карточка. Требуется сверка.")
            baseline = scenario._reopen_empty_submission(client, url)
            scenario._verify_resume_address_and_general(client, url, baseline, address_receipt=receipt)
        with session_scope() as db:
            task, current, _, _, latest = _unknown_preview_snapshot(db, task_id, user_id, preview_token)
            if latest != event_id or external[0] != current[0]:
                raise ValueError("Сессия или история подтверждения изменилась.")
            dest = task.preview_destination
            nonce = secrets.token_hex(24)
            task.preview_destination = {
                **dest, "submission": nonce, "session_id": current[0], "expires": int(time.time()) + 600,
                "prior_unknown_save": {"submission": dest["submission"], "preview_token": preview_token,
                                       "event_id": event_id},
            }
            task.browser_decision = "resume_requested"
            task.dry_run = True
            task.error = ""
            tasks.log(db, task, "writing_started", user_id=user_id, payload={"dry_run": True})
            db.flush()
            return nonce


def claim_resume(db, task, user_id: int, nonce: str) -> bool:
    tasks.lock_task_for_update(db, task)
    if (not resume_pending(task) or not can_redeliver(task, user_id)
            or task.preview_destination["submission"] != nonce):
        return False
    task.browser_decision = "preparing"
    task.error = ""
    tasks.log(db, task, "preview_claimed", user_id=user_id)
    db.flush()
    return True


def admit(db, task, user, mode: str, review_token: str, *, prepare_address: bool = False,
          address_kind: str = "") -> str:
    if training.active():
        raise ValueError("В TEST отправка в СРОАрбитр отключена.")
    tasks.assert_review_token(db, task, review_token)
    if (mode not in ("manual", "direct") or (mode == "direct" and prepare_address)
            or not available(task, user) or not tasks.approval_matches(db, task)):
        raise ValueError("Откройте актуальное задание под учётной записью, подтвердившей поля.")
    scenario = scenario_of(task)
    card = card_of(task)
    if task.scenario == "entity_review":
        if mode != "direct" or address_kind or prepare_address:
            raise ValueError("Для организации доступно только прямое сохранение.")
        missing = scenario.validate(card) + scenario.save_blockers(card)
        if missing:
            raise ValueError("Проверьте поля для СРОАрбитра. " + ", ".join(missing))
        external = auth.active_external_state(db, user.id, settings.secret_key)
        if not external:
            raise ValueError("Войдите заново для подключения к СРОАрбитру.")
        debtor = assignments.create_debtor_card_from_task(db, task.id, user.id)
        # Reuse the reviewed source card. Unique INN/OGRN constraints and its
        # row lock serialize a second employee's admission across acts.
        tasks.mark_writing(db, task, dry_run=True)
        return _issue(db, task, user, mode, debtor, external[0])
    if address_kind:
        if (not (card.address.value or "").strip() or card.address_kind.value
                or address_kind != "registration"):
            raise ValueError("Проверьте тип адреса в карточке")
        tasks.save_values(db, task, {**(task.values or {}), "address_kind": address_kind}, user.id)
        tasks.approve(db, task, user.id)
        card = card_of(task)
    if not _allowed_address(task, card):
        raise ValueError("Проверьте поле «Адрес регистрации». Если в акте его нет, оставьте поле пустым.")
    missing = scenario.validate(card) + scenario.submission_blockers(card)
    if missing:
        raise ValueError("Проверьте поля для СРОАрбитра. " + ", ".join(missing))
    if prepare_address and not prepare_address_on_create(task, card):
        raise ValueError("Сохранение адреса при подготовке этого бланка недоступно.")
    external = auth.active_external_state(db, user.id, settings.secret_key)
    if not external:
        raise ValueError("Войдите заново для подключения к СРОАрбитру.")
    debtor = assignments.create_debtor_card_from_task(db, task.id, user.id)
    # A previous internal save may predate the address type shown at review.
    if card.address.value and card.address_kind.value:
        address_kind = card.address_kind.value
        stored_kind = (debtor.values.get("address_kind") or {}).get("value")
        if stored_kind and stored_kind != address_kind:
            raise assignments.DraftConflict("Тип адреса изменился. Откройте карточку должника")
        if not stored_kind:
            values = {key: (debtor.values.get(key) or {}).get("value") or ""
                      for key in assignments.ENTITY_CARD_FIELDS["person"]}
            assignments.update_debtor_card(
                db, debtor.id, user.id, debtor.version, {**values, "address_kind": address_kind},
            )
    assignments.admit_person_window(db, task, debtor.id, user.id)
    return _issue(db, task, user, mode, debtor, external[0], prepare_address)


def _issue(db, task, user, mode, debtor, session_id, prepare_address=False, *,
           lookup_only=False, confirm_digest=""):
    if task.scenario == "person_card":
        # Different SRO logins can both see an empty registry before either Save.
        # Serialize admission by name and check committed, unresolved submissions.
        name = " ".join(debtor.display_name.casefold().split())
        key = hashlib.sha256(("person-submit:" + name).encode()).digest()
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": int.from_bytes(key[:8], "big", signed=True)})
        pending = db.execute(
            select(DebtorCardDraft.display_name, DebtorCardDraft.inn)
            .join(Task, Task.id == DebtorCardDraft.source_task_id)
            .where(Task.id != task.id, Task.scenario == "person_card",
                   Task.preview_destination["submission"].as_string().is_not(None),
                   or_(Task.browser_decision.in_(("save_started", "save_unknown")),
                       (Task.status.in_((TaskStatus.writing, TaskStatus.awaiting_preview)))
                       & Task.browser_decision.not_in(("closed", "expired", "preview_failed", "existing_found", "saved"))))
        )
        if any((not debtor.inn or not inn) and " ".join(title.casefold().split()) == name
               for title, inn in pending):
            raise assignments.DraftNotReady("По этому ФИО уже есть незавершённая отправка. Проверьте её в сверке.")
    nonce = secrets.token_hex(24)
    task.preview_destination = {
        "debtor_card_id": debtor.id, "version": debtor.version,
        "submission": nonce, "mode": mode, "session_id": session_id,
        **({"guarded_add": True} if mode == "direct" else {}),
        **({"lookup_only": True} if lookup_only else {}),
        **({"confirm_digest": confirm_digest} if confirm_digest else {}),
        "expires": int(time.time()) + 600, "principal": tasks._sro_principal_digest(user.sro_login),
        **({"prepare_address": True} if prepare_address else {}),
    }
    task.browser_decision = ""
    if mode == "direct":
        tasks.log(db, task, "decision_save", user_id=user.id,
                  payload={"preview_token": _direct_token(task)})
    db.flush()
    return nonce


def _direct_token(task) -> str:
    # The decision covers the action and accepted identity digest.
    # Only the worker appends the lookup result or Add receipt.
    receipt = {"form", "add_started"}
    if task.scenario == "entity_review":
        receipt.update(("pending_firm", "existing", "firm_identity", "firm_confirmed"))
    return tasks.values_digest({
        "task": task.id, "actor": task.approved_by_id,
        "recognized": task.recognized or {}, "values": task.values or {},
        "destination": {k: v for k, v in task.preview_destination.items() if k not in receipt},
    })


def _direct_approved(db, task, actor) -> bool:
    dest = task.preview_destination
    if (task.status != TaskStatus.writing or not task.dry_run or task.screenshots or task.record_url
            or dest.get("resume") or dest.get("prepare_address")):
        return False
    return decision_matches(db, task, actor.id)


def decision_matches(db, task, actor_id) -> bool:
    decision = db.scalar(select(Event).where(
        Event.task_id == task.id, Event.kind == "decision_save",
    ).order_by(Event.created_at.desc(), Event.id.desc()).limit(1))
    return bool(decision and decision.user_id == actor_id
                and (decision.payload or {}).get("preview_token") == _direct_token(task))


def _bound_card(db, task, *, lock=False):
    if task.scenario == "entity_review":
        return assignments.firm_submission_card(db, task, lock=lock)
    return assignments.person_window_bound_card(db, task, lock=lock)


def matches(db, task, actor, nonce, session_id) -> bool:
    dest = task.preview_destination or {}
    if not (enabled() and nonce and dest.get("submission") == nonce and dest.get("mode") in ("manual", "direct")
            and task.preview_mode == "live_session" and supports_direct(task)
            and actor and actor.is_active and actor.sro_login and task.approved_by_id == actor.id
            and dest.get("principal") == tasks._sro_principal_digest(actor.sro_login)
            and dest.get("session_id") == session_id and tasks.approval_matches(db, task)):
        return False
    if task.scenario == "entity_review":
        if (dest["mode"] != "direct" or dest.get("guarded_add") is not True
                or dest.get("resume") or dest.get("prepare_address")):
            return False
    elif not dest.get("resume") and not _allowed_address(task, card_of(task)):
        return False
    if dest["mode"] == "direct" and (time.time() >= dest.get("expires", 0) or not _direct_approved(db, task, actor)):
        return False
    debtor = _bound_card(db, task, lock=True)
    return bool(debtor and debtor.source_task_id == task.id and debtor.version == dest.get("version"))


def delivery_expired(task):
    dest = getattr(task, "preview_destination", None) or {}
    return bool(dest.get("mode") == "direct" and task.status == TaskStatus.writing
                and not task.browser_decision and time.time() >= dest.get("expires", 0))


def direct_retry(db, task, user, *, lock=False):
    """Return a retry path only for the same approved, unchanged internal card."""
    dest = getattr(task, "preview_destination", None) or {}
    fields = {"debtor_card_id", "version", "submission", "mode", "session_id", "expires", "principal"}
    expired = delivery_expired(task)
    firm = task.scenario == "entity_review"
    if firm:
        if dest.get("lookup_only") is True:
            fields.add("lookup_only")
            if "confirm_digest" in dest:
                fields.add("confirm_digest")
        if "pending_firm" in dest:
            fields.add("pending_firm")
    if (dest.get("mode") != "direct" or not (expired or (task.browser_decision == "preview_failed" and task.error))
            or training.active() or not enabled()
            or not supports_direct(task) or task.preview_mode != "live_session"
            or not user.is_active or not user.sro_login or task.approved_by_id != user.id
            or dest.get("principal") != tasks._sro_principal_digest(user.sro_login)
            or not dest.get("submission") or not dest.get("debtor_card_id")
            or (task.scenario == "entity_review" and (
                task.owned_add_state != "not_started" or dest.get("guarded_add") is not True))
            or not (set(dest) == fields or (set(dest) == fields | {"guarded_add"} and dest["guarded_add"] is True))
            or not _direct_approved(db, task, user) or not tasks.approval_matches(db, task)
            or db.scalar(select(Event.id).where(Event.task_id == task.id,
                         Event.kind.in_(("preview_save_started", "preview_save_unknown"))).limit(1))):
        return None
    debtor = _bound_card(db, task, lock=lock)
    if not debtor or debtor.source_task_id != task.id or debtor.version != dest["version"]:
        return None
    if tasks.needs_firm_lookup(task):
        return "lookup"
    # Older workers could open a blank without persisting the GUID on timeout.
    if expired:
        return "expired"
    return "retry" if dest.get("guarded_add") else "reconcile"


def firm_choice(db, task, user):
    """Expose only a current server-observed name disagreement to its reviewer."""
    dest = task.preview_destination or {}
    identity = dest.get("pending_firm")
    if (not identity or task.browser_decision != "preview_failed" or task.approved_by_id != user.id
            or task.error != tasks.SRO_PREVIEW_FAILURE_MESSAGES["firm_name_choice"]
            or not tasks.approval_matches(db, task)):
        return None
    session = auth.active_external_state(db, user.id, settings.secret_key)
    if not session or session[0] != dest["session_id"]:
        return None
    debtor = assignments.firm_submission_card(db, task)
    if not debtor or assignments.firm_comparison(debtor, identity) != "confirm":
        return None
    token = tasks.values_digest({"task": task.id, "nonce": dest["submission"], "identity": identity,
                                 "review": tasks.review_token(task), "version": debtor.version})
    return dict(identity, local_name=debtor.display_name, local_ogrn=debtor.ogrn or "", token=token)


def retry_direct(db, task, user, nonce, review_token, reconciled, *, firm_token=""):
    tasks.assert_review_token(db, task, review_token)
    path = direct_retry(db, task, user, lock=True)
    if not path or task.preview_destination["submission"] != nonce:
        raise ValueError("Повтор недоступен. Обновите страницу и проверьте состояние карточки.")
    if path == "reconcile" and not reconciled:
        raise ValueError("Сначала проверьте отсутствие карточки и пустого бланка в СРОАрбитре.")
    external = auth.active_external_state(db, user.id, settings.secret_key)
    if not external:
        raise ValueError("Войдите заново для подключения к СРОАрбитру.")
    card = card_of(task)
    scenario = scenario_of(task)
    blockers = (scenario.save_blockers(card) if task.scenario == "entity_review"
                else not _allowed_address(task, card) or scenario.submission_blockers(card))
    if scenario.validate(card) or blockers:
        raise ValueError("Проверьте поля для СРОАрбитра.")
    confirm_digest = ""
    if firm_token:
        choice = firm_choice(db, task, user) if path == "lookup" else None
        if (not choice or not re.fullmatch("[a-f0-9]{64}", firm_token)
                or not secrets.compare_digest(choice["token"], firm_token)
                or task.preview_destination["session_id"] != external[0]):
            raise ValueError("Данные или сеанс изменились. Сверьте организацию по ИНН ещё раз.")
        confirm_digest = tasks.values_digest(task.preview_destination["pending_firm"])
    debtor = _bound_card(db, task)
    task.error = ""
    return _issue(db, task, user, "direct", debtor, external[0],
                  lookup_only=path == "lookup", confirm_digest=confirm_digest)


class _SubmissionGate(DbReviewGate):
    def __init__(self, task_id, user_id, nonce, client):
        super().__init__(task_id, user_id=user_id)
        self.nonce = nonce
        self.client = client
        self.bound_address_form = None

    def _current(self, db, task):
        external = auth.active_external_state(db, self.user_id, settings.secret_key)
        return bool(external and matches(db, task, db.get(User, self.user_id), self.nonce, external[0]))

class FirmSubmissionGate(_SubmissionGate):
    """Persist the exact Add identity before filling. Never retry a claimed effect."""

    def claim_direct_add(self) -> None:
        with session_scope() as db:
            task = db.get(Task, self.task_id, with_for_update=True)
            dest = task.preview_destination or {}
            if (task.browser_decision != "preparing" or task.scenario != "entity_review"
                    or "lookup_only" in dest or "confirm_digest" in dest or "pending_firm" in dest
                    or "add_started" in dest or "form" in dest or not self._current(db, task)):
                raise tasks.InvalidTaskTransition("Direct organization Add was not authorized")
            self._principal = db.get(User, self.user_id).sro_login
            tasks._start_owned_add(db, task, self.user_id, dest["principal"])
            task.preview_destination = {**dest, "add_started": True}

    def _observed(self, url):
        return (tasks._verified_direct_firm_url(url) and self.client.owned_firm_add_observed()
                and self.client._new_firm_form_url == url == self.client.page.url)

    def record_new_form(self, url: str, baseline: dict[str, str]) -> None:
        from sro_robot.platform.firm_form import assert_blank_firm_baseline
        if not self._observed(url):
            raise tasks.InvalidTaskTransition("Unidentified organization form")
        assert_blank_firm_baseline(baseline)
        with session_scope() as db:
            task = db.get(Task, self.task_id, with_for_update=True)
            dest = task.preview_destination or {}
            # Even if the session changed after Add, preserve its one returned
            # identity. A fresh check below must still authorize any Save.
            if (task.scenario != "entity_review" or dest.get("submission") != self.nonce
                    or dest.get("add_started") is not True or dest.get("form")
                    or not tasks.complete_owned_sro_add(db, task, self.user_id, self._principal, url, baseline)):
                raise tasks.InvalidTaskTransition("Organization Add receipt was not recorded")
            task.preview_destination = {**dest, "form": url}

    def claim_direct_save(self, url: str) -> str:
        with session_scope() as db:
            task = db.get(Task, self.task_id, with_for_update=True)
            dest = task.preview_destination or {}
            if (task.scenario != "entity_review" or task.browser_decision != "preparing"
                    or dest.get("add_started") is not True or dest.get("form") != url
                    or task.owned_draft_url != url or task.owned_add_actor_id != self.user_id
                    or task.owned_principal_sha256 != dest.get("principal")
                    or not tasks._owned_binding_matches(task) or not self._observed(url)
                    or not self._current(db, task)):
                raise tasks.InvalidTaskTransition("Direct organization Save was not authorized")
            tasks.transition_task_status(task, TaskStatus.awaiting_preview)
            task.browser_decision = "save_started"
            tasks.log(db, task, "preview_save_started", user_id=self.user_id,
                      payload={"preview_token": _direct_token(task)})
        return "save"


class SubmissionGate(_SubmissionGate):
    def claim_direct_add(self) -> None:
        """Commit before arming Add, including the window before a GUID is known."""
        with session_scope() as db:
            task = db.get(Task, self.task_id, with_for_update=True)
            dest = task.preview_destination or {}
            if (task.browser_decision != "preparing" or task.scenario != "person_card" or dest.get("mode") != "direct"
                    or "add_started" in dest or "form" in dest or not self._current(db, task)):
                raise tasks.InvalidTaskTransition("Direct person Add was not authorized")
            task.preview_destination = {**dest, "add_started": True}

    def record_new_form(self, url: str) -> None:
        if not (self.client.owned_person_add_observed() and url == self.client._new_person_form_url
                and url == self.client.page.url and tasks._verified_person_record_url(url)
                and PERSON_GUID_QUERY.fullmatch(urlsplit(url).query)):
            raise tasks.InvalidTaskTransition("New person form is not identified")
        with session_scope() as db:
            task = db.get(Task, self.task_id, with_for_update=True)
            if (task.browser_decision != "preparing" or not self._current(db, task)
                    or task.preview_destination.get("form") or task.preview_destination.get("resume")):
                raise tasks.InvalidTaskTransition("Person request changed before recording the form")
            dest = {**task.preview_destination, "form": url}
            prepare_address = dest.pop("prepare_address", False)
            if prepare_address:
                if (prepare_address is not True or task.status != TaskStatus.writing or not task.dry_run
                        or dest.get("mode") != "manual" or dest.get("address_write")
                        or dest.get("address_receipt") or dest.get("prior_address_attempt")
                        or not prepare_address_on_create(task, card_of(task))):
                    raise tasks.InvalidTaskTransition("Address preparation is not authorized")
                dest.update(resume=True, native_address_preview=True, address_write="requested")
                tasks.transition_task_status(task, TaskStatus.awaiting_preview)
            task.preview_destination = dest
        if prepare_address:
            self.bound_address_form = url

    def _address_write_task(self, db, url: str, state: str):
        task = db.get(Task, self.task_id, with_for_update=True)
        if (task is None or task.status != TaskStatus.awaiting_preview
                or task.browser_decision != "preparing" or url != _record_url(task)
                or not self.client.resumed_person_form_bound(url) or not self._current(db, task)
                or not address_only_save_allowed(task) or not task.preview_destination.get("resume")
                or (task.preview_destination.get("native_address_preview") is True
                    and not native_address_preview_allowed(task))
                or task.preview_destination.get("mode") != "manual"
                or task.preview_destination.get("address_write") != state
                or task.preview_destination.get("address_receipt")):
            raise tasks.InvalidTaskTransition("SRO address-only Save is not authorized")
        return task

    def claim_address_save(self, url: str) -> None:
        with session_scope() as db:
            task = self._address_write_task(db, url, "requested")
            if not _allowed_address(task, card_of(task)):
                raise tasks.InvalidTaskTransition("Registration evidence is required for address Save")
            if time.time() >= task.preview_destination["expires"]:
                raise tasks.InvalidTaskTransition("SRO address-only Save authorization expired")
            task.preview_destination = {
                **task.preview_destination, "address_write": "started",
                "address_write_started_at": int(time.time()),
            }
        logger.info("SRO address-only Save claimed task_id=%s", self.task_id)

    def record_saved_address(self, url: str, receipt: dict[str, str]) -> None:
        if not _valid_address_receipt(receipt):
            raise tasks.InvalidTaskTransition("SRO address Save receipt is invalid")
        with session_scope() as db:
            task = self._address_write_task(db, url, "started")
            task.preview_destination = {
                **task.preview_destination, "address_write": "verified", "address_receipt": receipt,
                "address_write_verified_at": int(time.time()),
            }
        logger.info("SRO address-only Save verified task_id=%s", self.task_id)

    def claim_direct_save(self, url: str) -> str:
        """Consume the reviewed decision before any child or main Save."""
        with session_scope() as db:
            task = db.get(Task, self.task_id, with_for_update=True)
            if (task.browser_decision != "preparing" or task.preview_destination.get("mode") != "direct"
                    or task.preview_destination.get("add_started") is not True
                    or not self._current(db, task) or not url or url != _record_url(task)
                    or url != self.client.page.url or url != self.client._new_person_form_url
                    or not self.client.owned_person_add_observed()):
                raise tasks.InvalidTaskTransition("Direct person save was not authorized")
            tasks.transition_task_status(task, TaskStatus.awaiting_preview)
            task.browser_decision = "save_started"
            tasks.log(db, task, "preview_save_started", user_id=self.user_id,
                      payload={"preview_token": _direct_token(task)})
        self.client.authorize_new_person_save(url)
        return "save"

    def ask(self, screenshots):
        url = self.client.page.url
        with session_scope() as db:
            task = db.get(Task, self.task_id, with_for_update=True)
            destination = task.preview_destination or {}
            postback_only = (
                len(screenshots) == 2 and str(screenshots[1]).endswith("_person_address_postback.png")
                and destination.get("resume") is True and destination.get("native_address_preview") is True
                and address_only_save_allowed(task) and destination.get("address_write_started_at")
                and not destination.get("address_review_only")
            )
            empty_readback = (
                len(screenshots) == 1 and str(screenshots[0]).endswith("_person_general_review.png")
                and destination.get("native_address_preview") is True
                and destination.get("address_review_only") is True
            )
            held_address_review = (
                destination.get("address_write") == "started"
                and native_address_preview_allowed(task) and destination.get("mode") == "manual"
                and (postback_only or empty_readback or (
                    destination.get("address_review_only") is True
                    and len(screenshots) == 2 and str(screenshots[1]).endswith("_person_address_observed.png")
                ))
            )
            if (task.browser_decision != "preparing" or not self._current(db, task)
                    or time.time() >= task.preview_destination["expires"]
                    or (destination.get("address_write") in ("requested", "started")
                        and not held_address_review)):
                raise tasks.InvalidTaskTransition("Person request changed or expired")
            resumed = task.preview_destination.get("resume") is True
            bound = url == _record_url(task) and (
                self.client.resumed_person_form_bound(url) if resumed
                else self.client.owned_person_add_observed() and url == self.client._new_person_form_url
            )
            if not (bound and tasks._verified_person_record_url(url) and screenshots):
                raise tasks.InvalidTaskTransition("Person form is not identified")
            if held_address_review and resumed and empty_readback:
                # A verified empty list has no Contacts image. Never open the editor here.
                task.preview_destination = {**destination, "empty_address_review": self.nonce}
            task.preview_screenshot_sha256 = [hashlib.sha256(read_screenshot(path)).hexdigest() for path in screenshots]
            db.flush()
            tasks.begin_preview(db, task, screenshots, self.user_id, resumed=resumed)
            token = tasks.preview_token(task)

        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            if not self.pending():
                with session_scope() as db:
                    task = db.get(Task, self.task_id, with_for_update=True)
                    if task.browser_decision == "close":
                        return "close"
                    if (task.preview_destination.get("form") != url or not self._current(db, task)
                            or not _allowed_address(task, card_of(task))
                            or not tasks.consume_preview_save(db, task, self.user_id, token)):
                        raise tasks.InvalidTaskTransition("Person save was not authorized")
                # The durable save_started marker must precede even a child postback.
                if resumed:
                    self.client.authorize_resumed_person_save(url)
                else:
                    self.client.authorize_new_person_save(url)
                return "save"
            time.sleep(POLL_S)
        self.expire()
        return "close"
