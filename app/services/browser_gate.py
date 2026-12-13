"""Publish a prepared form and track the employee's choice."""

from __future__ import annotations

import time

from ..db.base import session_scope
from ..db.models import Task, TaskStatus, User
from ..settings import settings
from . import assignments, auth, tasks as task_service

DEFAULT_TIMEOUT_S = 600
POLL_S = 1.0


class DbReviewGate:
    def __init__(self, task_id: int, timeout_s: int = DEFAULT_TIMEOUT_S, user_id: int | None = None,
                 *, external_session_id: int | None = None):
        self.task_id = task_id
        self.timeout_s = timeout_s
        self.user_id = user_id
        self.external_session_id = external_session_id
        self.snapshot_token = ""

    def publish(self, screenshots: list[str]) -> bool:
        with session_scope() as db:
            task = db.get(Task, self.task_id)
            if task is None:
                return False
            try:
                task_service.begin_preview(db, task, screenshots, self.user_id)
                self.snapshot_token = task_service.preview_token(task)
            except task_service.InvalidTaskTransition:
                return False
        return True

    def pending(self) -> bool:
        with session_scope() as db:
            task = db.get(Task, self.task_id)
            return task is not None and task.status == TaskStatus.awaiting_preview and not task.browser_decision

    def expire(self) -> None:
        with session_scope() as db:
            task = db.get(Task, self.task_id)
            if task is not None:
                task_service.expire_preview(db, task)

    def commit_manual_save(self) -> bool:
        """Consume the exact form's one-shot choice before its native POST leaves."""
        with session_scope() as db:
            task = db.get(Task, self.task_id)
            actor = db.get(User, self.user_id)
            if (task is None or actor is None or not actor.is_active
                    or task.scenario != "person_card" or task.approved_by_id != self.user_id
                    or self.external_session_id is None):
                return False
            active = auth.active_external_state(db, self.user_id, settings.secret_key)
            if active is None or active[0] != self.external_session_id:
                return False
            task_service.lock_task_for_update(db, task)
            if assignments.person_window_bound_card(db, task, lock=True) is None:
                return False
            if not task_service.decide_preview(
                db, task, "save", self.user_id, expected_token=self.snapshot_token,
            ):
                return False
            if not task_service.consume_preview_save(db, task, self.user_id, self.snapshot_token):
                raise task_service.InvalidTaskTransition("Manual SRO Save could not be committed")
        return True

    def ask(self, screenshots: list[str]) -> str:
        """The screenshot-only flow can close the form."""
        if self.publish(screenshots):
            deadline = time.monotonic() + self.timeout_s
            while time.monotonic() < deadline:
                if not self.pending():
                    return "close"
                time.sleep(POLL_S)
            self.expire()
        return "close"
