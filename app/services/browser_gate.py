"""Publish a prepared form and track the employee's choice."""

from __future__ import annotations

import time

from ..db.base import session_scope
from ..db.models import Task, TaskStatus
from . import tasks as task_service

DEFAULT_TIMEOUT_S = 600
POLL_S = 1.0


class DbReviewGate:
    def __init__(self, task_id: int, timeout_s: int = DEFAULT_TIMEOUT_S, user_id: int | None = None):
        self.task_id = task_id
        self.timeout_s = timeout_s
        self.user_id = user_id

    def publish(self, screenshots: list[str]) -> bool:
        with session_scope() as db:
            task = db.get(Task, self.task_id)
            if task is None:
                return False
            try:
                task_service.begin_preview(db, task, screenshots, self.user_id)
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
