from __future__ import annotations

import unittest
import traceback
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.workers import jobs
from sro_robot.platform.errors import SroError


class WorkerErrorPrivacyTests(unittest.TestCase):
    def test_job_handlers_refuse_unavailable_schema_before_task_session(self) -> None:
        for handler in (jobs.recognize, jobs.write_to_sro):
            with self.subTest(handler=handler.__name__):
                database_detail = "synthetic database credential sentinel"
                session_scope = MagicMock()
                with (
                    patch.object(
                        jobs.engine,
                        "connect",
                        side_effect=RuntimeError(database_detail),
                    ),
                    patch.object(jobs, "session_scope", session_scope),
                    self.assertLogs(jobs.logger, level="ERROR") as captured,
                ):
                    with self.assertRaises(jobs.WorkerSchemaUnavailable) as raised:
                        handler(303)

                session_scope.assert_not_called()
                self.assertEqual(str(raised.exception), "Worker database schema is not current")
                self.assertIsNone(raised.exception.__cause__)
                self.assertTrue(raised.exception.__suppress_context__)
                self.assertNotIn(database_detail, "\n".join(captured.output))
                self.assertIn("task_id=303 error_type=RuntimeError", captured.output[0])

    def test_recognition_logs_and_persists_only_safe_failure_metadata(self) -> None:
        task = SimpleNamespace(
            id=101,
            profile="synthetic-profile",
            recognized={},
            document=SimpleNamespace(
                stored_path="/private/documents/opaque.pdf",
                content_hash="b" * 64,
            ),
        )
        db = MagicMock()
        db.get.return_value = task
        profile = MagicMock()
        profile.parse.side_effect = ValueError("sensitive-document-content-sentinel")

        @contextmanager
        def session_scope():
            yield db

        with self.assertLogs(jobs.logger, level="ERROR") as captured:
            with (
                patch.object(jobs, "session_scope", side_effect=lambda: session_scope()),
                patch.object(jobs, "_require_current_worker_schema"),
                patch.object(jobs, "_office_deepseek", side_effect=jobs.DeepSeekUnavailable("transport")),
                patch.object(jobs, "get_profile", return_value=profile),
                patch.object(jobs.task_service, "validate_stored_document_file"),
                patch.object(jobs.task_service, "claim_unleased_task", return_value=True),
                patch.object(jobs.task_service, "fail") as fail,
            ):
                jobs.recognize(task.id)

        fail.assert_called_once_with(
            db,
            task,
            "Document recognition failed (ValueError)",
        )
        self.assertIn("task_id=101", captured.output[0])
        self.assertIn("error_type=ValueError", captured.output[0])
        self.assertNotIn("sensitive-document-content-sentinel", captured.output[0])
        self.assertNotIn("sensitive-document-content-sentinel", fail.call_args.args[2])
        self.assertNotIn("opaque.pdf", captured.output[0])

    def test_sro_worker_logs_safe_failure_and_raises_generic_reconciliation_error(self) -> None:
        task = SimpleNamespace(id=202, status="approved")
        db = MagicMock()
        db.get.return_value = task
        sensitive_error = "postgresql://operator:synthetic-secret@db/private document text"

        @contextmanager
        def session_scope():
            yield db

        with (
            patch.object(jobs, "_require_current_worker_schema"),
            patch.object(jobs, "session_scope", side_effect=lambda: session_scope()),
            patch.object(jobs.runner, "run_task", side_effect=RuntimeError(sensitive_error)),
            patch.object(jobs.task_service, "log") as audit_log,
            self.assertLogs(jobs.logger, level="ERROR") as captured,
        ):
            with self.assertRaises(jobs.SroJobExecutionError) as raised:
                jobs.write_to_sro(task.id)

        self.assertEqual(
            str(raised.exception),
            "SRO job failed; outcome requires read-only reconciliation before retry",
        )
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)
        self.assertNotIn(sensitive_error, "".join(traceback.format_exception(raised.exception)))
        self.assertIn("task_id=202 error_type=RuntimeError", captured.output[0])
        self.assertNotIn(sensitive_error, captured.output[0])
        self.assertEqual(task.status, "approved")
        audit_log.assert_not_called()

    def test_preparation_error_keeps_a_safe_login_message_and_drops_secrets(self) -> None:
        safe = jobs.preparation_error_text(SroError("Вход в СРО не выполнен."))
        secret = jobs.preparation_error_text(RuntimeError("postgresql://operator:synthetic-secret@db/sro"))
        self.assertEqual(safe, "Вход в СРО не выполнен.")
        self.assertEqual(secret, "Подготовка формы не завершилась; проверьте состояние перед повтором")
        self.assertNotIn("synthetic-secret", secret)
        missing_browser = jobs.preparation_error_text(
            type("Error", (Exception,), {})("Executable doesn't exist at /private/cache/chrome")
        )
        self.assertEqual(missing_browser, "Не удалось открыть окно СРО: браузер робота не найден.")
        self.assertNotIn("/private/cache", missing_browser)


if __name__ == "__main__":
    unittest.main()
