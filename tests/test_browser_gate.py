from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from app.db.models import TaskStatus
from app.services import browser_gate


class BrowserGateTests(unittest.TestCase):
    def test_manual_choice_is_committed_only_after_form_is_published(self):
        order = []
        task = SimpleNamespace(approved_by_id=7, scenario="person_card")
        actor = SimpleNamespace(is_active=True)
        db = MagicMock()
        db.get.side_effect = lambda model, _key: task if model is browser_gate.Task else actor

        from contextlib import contextmanager
        @contextmanager
        def transaction():
            yield db
            order.append("committed")

        with (
            patch.object(browser_gate, "session_scope", side_effect=transaction),
            patch.object(browser_gate.task_service, "begin_preview"),
            patch.object(browser_gate.task_service, "preview_token", return_value="snapshot"),
            patch.object(browser_gate.auth, "active_external_state", return_value=(17, b"synthetic")) as session,
            patch.object(browser_gate.task_service, "lock_task_for_update"),
            patch.object(browser_gate.assignments, "person_window_bound_card", return_value=object()) as bound_card,
            patch.object(browser_gate.task_service, "decide_preview", return_value=True) as decide,
            patch.object(browser_gate.task_service, "consume_preview_save", return_value=True) as consume,
        ):
            gate = browser_gate.DbReviewGate(42, user_id=7, external_session_id=17)
            self.assertTrue(gate.publish(["synthetic-shot"]))
            consume.assert_not_called()
            self.assertTrue(gate.commit_manual_save())
            self.assertEqual(order, ["committed", "committed"])
            bound_card.return_value = None
            self.assertFalse(gate.commit_manual_save())
            session.return_value = (18, b"synthetic")
            self.assertFalse(gate.commit_manual_save())
        decide.assert_called_once_with(db, task, "save", 7, expected_token="snapshot")
        consume.assert_called_once_with(db, task, 7, "snapshot")

    def test_preview_wait_exits_when_another_process_finishes_the_task(self) -> None:
        task = SimpleNamespace(
            id=42,
            status=TaskStatus.writing,
            browser_decision="",
        )
        db = MagicMock()
        db.get.return_value = task

        def begin_preview(_db, current_task, _screenshots, _user_id):
            current_task.status = TaskStatus.awaiting_preview

        def complete_elsewhere(_seconds):
            task.status = TaskStatus.done

        with (
            patch.object(browser_gate, "session_scope", return_value=nullcontext(db)),
            patch.object(browser_gate.task_service, "begin_preview", side_effect=begin_preview),
            patch.object(browser_gate.task_service, "expire_preview") as expire_preview,
            patch.object(browser_gate.task_service, "preview_token", return_value="synthetic-token"),
            patch.object(browser_gate.time, "monotonic", return_value=0.1),
            patch.object(browser_gate.time, "sleep", side_effect=complete_elsewhere) as sleep,
        ):
            decision = browser_gate.DbReviewGate(task.id, timeout_s=10).ask(["synthetic-shot"])

        self.assertEqual(decision, "close")
        sleep.assert_called_once_with(browser_gate.POLL_S)
        expire_preview.assert_not_called()


    def test_screenshot_gate_never_consumes_a_legacy_save_request(self):
        task = SimpleNamespace(id=42, status=TaskStatus.awaiting_preview, browser_decision="save_requested")
        db = MagicMock()
        db.get.return_value = task
        with (
            patch.object(browser_gate, "session_scope", return_value=nullcontext(db)),
            patch.object(browser_gate.task_service, "begin_preview"),
            patch.object(browser_gate.task_service, "preview_token", return_value="snapshot"),
            patch.object(browser_gate.task_service, "consume_preview_save") as consume,
        ):
            self.assertEqual(browser_gate.DbReviewGate(42, user_id=7).ask(["synthetic-shot"]), "close")
        consume.assert_not_called()

if __name__ == "__main__":
    unittest.main()
