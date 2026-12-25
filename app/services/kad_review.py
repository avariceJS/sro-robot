"""Personal KAD review navigation and ephemeral, read-only SRO lookup hints."""
from __future__ import annotations

import json
import logging

from cryptography.fernet import InvalidToken
from redis.exceptions import RedisError

from sro_robot.core.person_checks import LABELS
from sro_robot.platform import SroClient, SroError

from .. import training
from ..db.base import session_scope
from ..db.models import Task, TaskStatus, User
from ..settings import settings
from . import auth, fields, kad_import, kad_queue, person_submission, sro_person_preview, tasks
from .sro_account_lock import sro_account_lease

logger = logging.getLogger(__name__)
GROUPS = {
    "ready": "Поля сверены с текстом", "attention": "Требуют внимания", "pending": "Распознаются",
    "duplicate": "Совпадения в СРО", "failed": "Обработка остановлена", "held": "Отложены",
    "writing": "Сохранение в СРО", "done": "Сохранены",
}


def remember_result(request, user_id, task_id, result, *, record_id=None):
    request.scope.get("session", {})["kad_feedback"] = [user_id, task_id, result, record_id]


def take_result(request, user_id):
    session = request.scope.get("session", {})
    result = request.query_params.get("result")
    if request.query_params.get("local") == "saved":
        result = "local"
    feedback = session.get("kad_feedback")
    if feedback and feedback[0] == user_id and feedback[2] == result:
        session.pop("kad_feedback")
        return {"task": feedback[1], "result": result, "record_id": feedback[3] if len(feedback) > 3 else None}


def held(request, user_id):
    previous = request.scope.get("session", {}).get("kad_hold") or {}
    return previous.get("tasks", []) if previous.get("employee") == user_id else []


_REVIEW_FOCUS = {
    "name": "ФИО", "inn": "ИНН", "address": "адрес",
    "kind": "тип адреса", "case": "номер дела", "date": "дату акта",
    "changed": "внесённые правки",
}


def report(task):
    evidence = (task.recognized or {}).get("_review_check_v1") or {}
    reasons = list(evidence.get("issues", [])) if evidence else ["source"]
    if task.values and any(str(value or "").strip() != str(
            (task.recognized.get(name) or {}).get("value") or "").strip()
            for name, value in task.values.items() if name != "snils"):
        reasons.append("changed")
    # Without a debtor section the ownership check also flags every identifier
    # in that section. Keep the individual checks in the export and at the fields.
    focus = [key for key in reasons if key in _REVIEW_FOCUS]
    if "role" in reasons:
        focus = [key for key in focus if key not in ("name", "inn", "address", "kind")]
    return {
        "reasons": [LABELS[key] for key in reasons if key in LABELS],
        "check_owner": "role" in reasons,
        "focus": [_REVIEW_FOCUS[key] for key in focus],
        "second_matches": evidence.get("second") == "same",
        "second": {"same": "Повторный разбор совпал", "different": "Есть расхождения",
                   "unavailable": "Повторный разбор недоступен"}.get(evidence.get("second"), ""),
        "differences": evidence.get("differences", []),
    }


def _cache_key(task, user_id):
    return f"kad-lookup:v1:{user_id}:{task.id}:{tasks.review_token(task)}"


def _identity(task):
    if (task is None or task.scenario != "person_card" or task.status != TaskStatus.needs_review
            or not (task.recognized or {}).get(kad_import.SOURCE_KEY) or not person_submission.enabled()):
        return None
    card = fields.card_of(task)
    if (card.first_name.value and card.last_name.value
            and (card.form_inn or not (card.inn.value or "").strip())):
        return card
    return None


def lookup(task_id: int, user_id: int):
    """No Add or write. The actual submission always repeats the duplicate check."""
    from ..workers.queues import redis
    try:
        with sro_account_lease(user_id, shared=True, wait_s=3):
            with session_scope() as db:
                task = db.get(Task, task_id)
                card = _identity(task)
                actor = db.get(User, user_id)
                if (not card or task.assignee_id != user_id or not actor or not actor.is_active
                        or not actor.sro_login or not actor.sro_login.strip()):
                    return
                state = auth.active_external_state(db, user_id, settings.secret_key)
                if not state:
                    return
                key = _cache_key(task, user_id)
                principal = tasks._sro_principal_digest(actor.sro_login)
            if redis.exists(key):
                return
            try:
                with SroClient(dry_run=True, prepare_only=True, owned_add_required=True, session_state=state[1]) as client:
                    url = sro_person_preview.existing_target(client, card, before_add=True)
                result = url or "none"
            except SroError as exc:
                result = "ambiguous" if exc.code == "person_card_possible_duplicate" else "unavailable"
            value = json.dumps([key, state[0], principal, result]).encode()
            redis.set(key, kad_queue._cipher(settings.secret_key, user_id).encrypt(value), ex=3600)
    except Exception as exc:
        # Hints must never change successful OCR or retry an external action.
        logger.warning("KAD identity lookup unavailable type=%s", type(exc).__name__)


def hints(db, user_id: int, batch):
    if training.active():
        return {}
    from ..workers.queues import redis
    candidates = [t for t in batch if t.scenario == "person_card" and t.status == TaskStatus.needs_review
                  and (t.recognized or {}).get(kad_import.SOURCE_KEY)]
    if not candidates or not person_submission.enabled():
        return {}
    keys = [_cache_key(t, user_id) for t in candidates]
    results = {}
    try:
        entries = redis.mget(keys)
        if not any(entries):
            return {}
        state = auth.active_external_state(db, user_id, settings.secret_key)
        actor = db.get(User, user_id)
        if not state or not actor or not actor.is_active or not actor.sro_login:
            return {}
        principal = tasks._sro_principal_digest(actor.sro_login)
        cipher = kad_queue._cipher(settings.secret_key, user_id)
        for task, key, entry in zip(candidates, keys, entries):
            if not entry:
                continue
            bound, session, owner, result = json.loads(cipher.decrypt(entry, ttl=3600))
            if (bound, session, owner) != (key, state[0], principal):
                continue
            if result in ("none", "ambiguous", "unavailable") or tasks._verified_person_record_url(result):
                results[task.id] = result
    except (InvalidToken, ValueError, RedisError, OSError):
        return {}
    return results


def describe(task, hint, deferred, *, local=False):
    decision = task.browser_decision
    details = report(task)
    existing = (task.preview_destination or {}).get("existing") if decision == "existing_found" else hint
    url = tasks.verified_existing_url(task, existing)
    if task.status in (TaskStatus.new, TaskStatus.recognizing):
        group = "pending"
    elif decision == "preview_failed" and tasks.needs_firm_lookup(task):
        group = "attention"
    elif task.status in (TaskStatus.failed, TaskStatus.rejected) or decision in ("preview_failed", "save_unknown"):
        group = "failed"
    elif task.status == TaskStatus.needs_review and deferred:
        group = "held"
    elif url or task.status == TaskStatus.duplicate:
        group = "duplicate"
    elif task.status == TaskStatus.needs_review:
        if hint == "ambiguous":
            details["reasons"].append("Возможен дубль, проверьте реестр")
        group = "attention" if details["reasons"] else "ready"
    elif task.status == TaskStatus.writing or decision in ("save_started", "save_requested", "preparing"):
        group = "writing"
    elif tasks.saved_sro_record_url(task) or (local and task.status == TaskStatus.approved):
        group = "done"
    else:
        group = "attention"
    return dict(details, group=group, existing_url=url, lookup=hint)
