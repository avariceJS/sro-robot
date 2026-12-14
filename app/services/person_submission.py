"""One employee request for one fresh person form in an isolated browser."""

from __future__ import annotations

import hashlib
import secrets
import time

from ..db.base import session_scope
from ..db.models import Task, TaskStatus, User
from ..settings import settings
from . import assignments, auth, tasks
from .artifacts import read_screenshot
from .browser_gate import DbReviewGate, POLL_S
from .fields import card_of, scenario_of


def enabled() -> bool:
    return not (settings.sro_recognition_only or settings.sro_existing_card_test_mode
                or settings.sro_local_person_window)


def available(task, user) -> bool:
    return bool(enabled() and task.status == TaskStatus.approved and task.scenario == "person_card"
                and task.preview_mode == "live_session" and task.approved_by_id == user.id
                and not (task.browser_decision or task.screenshots or task.preview_destination or task.record_url)
                and getattr(user, "is_active", False) and getattr(user, "sro_login", "").strip())


def can_redeliver(task, user_id: int) -> bool:
    dest = getattr(task, "preview_destination", None) or {}
    return bool(dest.get("submission") and enabled() and task.approved_by_id == user_id
                and task.status == TaskStatus.writing and not task.browser_decision
                and not task.screenshots and task.dry_run and time.time() < dest.get("expires", 0))


def admit(db, task, user, mode: str, review_token: str) -> str:
    tasks.assert_review_token(db, task, review_token)
    if mode not in ("manual", "auto") or not available(task, user) or not tasks.approval_matches(db, task):
        raise ValueError("Откройте актуальное задание под учётной записью, подтвердившей поля.")
    scenario = scenario_of(task)
    card = card_of(task)
    missing = scenario.validate(card) + scenario.submission_blockers(card)
    if missing:
        raise ValueError("Проверьте поля для СРОАрбитра. " + ", ".join(missing))
    external = auth.active_external_state(db, user.id, settings.secret_key)
    if not external:
        raise ValueError("Войдите заново для подключения к СРОАрбитру.")
    debtor = assignments.create_debtor_card_from_task(db, task.id, user.id)
    assignments.admit_person_window(db, task, debtor.id, user.id)
    nonce = secrets.token_hex(24)
    task.preview_destination = {
        "debtor_card_id": debtor.id, "version": debtor.version,
        "submission": nonce, "mode": mode, "session_id": external[0],
        "expires": int(time.time()) + 600, "principal": tasks._sro_principal_digest(user.sro_login),
    }
    task.browser_decision = ""
    db.flush()
    return nonce


def matches(db, task, actor, nonce, session_id) -> bool:
    dest = task.preview_destination or {}
    if not (enabled() and nonce and dest.get("submission") == nonce and dest.get("mode") in ("manual", "auto")
            and task.preview_mode == "live_session" and task.scenario == "person_card"
            and actor and actor.is_active and actor.sro_login and task.approved_by_id == actor.id
            and dest.get("principal") == tasks._sro_principal_digest(actor.sro_login)
            and dest.get("session_id") == session_id and tasks.approval_matches(db, task)):
        return False
    debtor = assignments.person_window_bound_card(db, task, lock=True)
    return bool(debtor and debtor.source_task_id == task.id and debtor.version == dest.get("version"))


class SubmissionGate(DbReviewGate):
    def __init__(self, task_id, user_id, nonce, client):
        super().__init__(task_id, user_id=user_id)
        self.nonce = nonce
        self.client = client

    def _current(self, db, task):
        external = auth.active_external_state(db, self.user_id, settings.secret_key)
        return bool(external and matches(db, task, db.get(User, self.user_id), self.nonce, external[0]))

    def ask(self, screenshots):
        url = self.client.page.url
        if not (self.client.owned_person_add_observed() and tasks._verified_person_record_url(url)
                and url == self.client._new_person_form_url and screenshots):
            raise tasks.InvalidTaskTransition("New person form is not identified")
        with session_scope() as db:
            task = db.get(Task, self.task_id, with_for_update=True)
            if (task.browser_decision != "preparing" or not self._current(db, task)
                    or time.time() >= task.preview_destination["expires"]):
                raise tasks.InvalidTaskTransition("Person request changed or expired")
            task.preview_destination = {**task.preview_destination, "form": url}
            task.preview_screenshot_sha256 = [hashlib.sha256(read_screenshot(path)).hexdigest() for path in screenshots]
            db.flush()
            tasks.begin_preview(db, task, screenshots, self.user_id)
            token = tasks.preview_token(task)
            if task.preview_destination["mode"] == "auto":
                if not tasks.decide_preview(db, task, "save", self.user_id, expected_token=token):
                    raise tasks.InvalidTaskTransition("Person request is no longer current")

        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            if not self.pending():
                with session_scope() as db:
                    task = db.get(Task, self.task_id, with_for_update=True)
                    if task.browser_decision == "close":
                        return "close"
                    if (task.preview_destination.get("form") != url or not self._current(db, task)
                            or not tasks.consume_preview_save(db, task, self.user_id, token)):
                        raise tasks.InvalidTaskTransition("Person save was not authorized")
                # The durable save_started marker must precede even a child postback.
                self.client.authorize_new_person_save(url)
                return "save"
            time.sleep(POLL_S)
        self.expire()
        return "close"
