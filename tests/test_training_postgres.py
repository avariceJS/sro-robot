"""Real Office and isolated practice databases, synthetic documents only."""
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url

from app import training
from app.db.base import SessionLocal
from app.db.models import AssignmentDraft, DebtorCardDraft, LoginSession, Task, TaskStatus
from app.main import app
from app.services import tasks, assignments, kad_import
from app.settings import settings
from app.workers import jobs, queues
from scripts.dev.kad_seamless_browser_e2e import create_staff_cookie
from scripts.dev.setup_training import main as provision
from tests.postgres_safety import assert_disposable_postgres
from tests.test_bulk_processing_postgres import synthetic_card
from tests.test_kad_source_identity import PDF_BYTES, source_payload


@unittest.skipUnless(os.environ.get("SRO_TEST_POSTGRES") == "1", "requires disposable PostgreSQL")
class TrainingTests(unittest.TestCase):
    def test_isolated_round_trip(self):
        assert_disposable_postgres()
        with TemporaryDirectory() as folder, patch.object(settings, "upload_dir", Path(folder) / "office"):
            provision()
            self.addCleanup(training._engine.cache_clear)
            self.addCleanup(training._engine().dispose)
            self.exercise()

    def test_production_access_is_bound_to_one_employee_and_session(self):
        assert_disposable_postgres()
        cookie, staff = create_staff_cookie()
        other_cookie, other = create_staff_cookie()  # Same display name.
        folder = Path(self.enterContext(TemporaryDirectory()))
        password = folder / "test-password"
        password.write_text("synthetic")
        password.chmod(0o600)
        self.enterContext(patch.object(settings, "upload_dir", folder / "office"))
        self.enterContext(patch.dict(os.environ, SRO_TRAINING_EMPLOYEE_ID=str(staff),
                                    SRO_TRAINING_PASSWORD_FILE=str(password)))
        with patch.object(settings, "debug", False):
            url = training.database_url()
            self.assertEqual(url.username, "sro_practice")
            self.assertFalse(training.enabled())
            with patch.dict(os.environ, SRO_TRAINING_EMPLOYEE_ID=str(other)):
                self.assertNotEqual(training.database_url().database, url.database)
            with patch.dict(os.environ, SRO_TRAINING_EMPLOYEE_ID=""):
                self.assertFalse(training.permits(staff))
        admin = make_url(settings.database_url).set(database=url.database)
        with patch.object(training, "database_url", return_value=admin):
            provision()
            with training._engine().begin() as conn:
                conn.exec_driver_sql("CREATE ROLE sro_practice LOGIN")
                conn.exec_driver_sql("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO sro_practice")
                conn.exec_driver_sql("REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM sro_practice")
                conn.exec_driver_sql("REVOKE UPDATE, DELETE ON training_record FROM sro_practice")
                conn.exec_driver_sql("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO sro_practice")
            training._engine().dispose()
            training._engine.cache_clear()
        self.enterContext(patch.object(settings, "debug", False))
        self.addCleanup(training._engine.cache_clear)
        self.addCleanup(training._engine().dispose)

        def browser(session):
            client = TestClient(app, base_url="https://testserver", follow_redirects=False,
                                headers={"Origin": "https://testserver"})
            client.cookies.set("session", session, domain="testserver.local")
            return client

        owner = browser(cookie)
        denied = browser(other_cookie)
        self.assertIn('id="workspace-mode"', owner.get("/debtors/intake").text)
        self.assertNotIn('id="workspace-mode"', denied.get("/debtors/intake").text)
        self.assertEqual(denied.post("/workspace-mode", data={"mode": "test", "employee": other}).status_code, 403)
        switch = owner.post("/workspace-mode", data={"mode": "test", "employee": staff})
        self.assertEqual(switch.status_code, 303)
        mode = owner.cookies.get(training.COOKIE)
        self.assertTrue(mode and mode != "1")
        self.assertNotEqual(mode, training.mode_cookie({"user_id": staff, "session_token": secrets.token_urlsafe(32)}))
        self.assertIn("Secure", switch.headers["set-cookie"])
        self.assertIn('aria-checked="true"', owner.get("/debtors/intake").text)
        self.assertEqual(owner.get("/test-registry").status_code, 200)
        for value in ("1", mode):
            denied.cookies.set(training.COOKIE, value)
            with patch.object(training, "session", side_effect=AssertionError("foreign test access")):
                self.assertEqual(denied.get("/test-registry").status_code, 403)
                self.assertEqual(denied.post("/kad-helper/queue").status_code, 403)
        with training.session() as db:
            self.assertEqual(db.scalar(text("select current_user")), "sro_practice")
            self.assertEqual(db.scalars(text('select id from "user"')).all(), [staff + training.OFFSET])
            self.assertIsNone(db.scalar(select(LoginSession)))
        self.assertEqual(owner.post("/logout").status_code, 303)
        self.assertNotIn(training.COOKIE, owner.cookies)
        stale = browser(cookie)
        stale.cookies.set(training.COOKIE, mode)
        self.assertEqual(stale.get("/test-registry").status_code, 303)

    def exercise(self):
        cookie, staff = create_staff_cookie()
        client = TestClient(app, follow_redirects=False, headers={"Origin": "http://testserver"})
        client.cookies.set("session", cookie)
        def counts():
            with SessionLocal() as db:
                return [db.scalar(select(func.count()).select_from(model))
                        for model in (Task, DebtorCardDraft, AssignmentDraft)]
        before = counts()
        def mode(value):
            r = client.post("/workspace-mode", data={"mode": value, "employee": staff})
            self.assertEqual(r.status_code, 303, r.text[:200])
        self.assertEqual(client.get("/test-registry").status_code, 404)
        mode("test")
        wrong_employee = client.post("/workspace-mode", data={"mode": "office", "employee": staff + 1})
        self.assertEqual(wrong_employee.status_code, 409)
        self.assertEqual(client.cookies.get(training.COOKIE), "1")
        self.assertIn('aria-checked="true"', client.get("/debtors/intake").text)
        self.assertEqual(client.get("/tasks/1").status_code, 409)
        self.assertEqual(client.post("/kad-helper/queue", data={"employee": staff, "dockets": "А41-12345/2026"}).status_code, 409)
        number = "А41-12345/2026"
        with (patch("app.services.outbox.active_ocr_task_ids", return_value=set()),
              patch.object(queues.ocr_queue, "enqueue") as enqueue,
              patch.object(queues.sro_preview_queue, "enqueue") as external,
              patch.object(queues.sro_queue, "enqueue") as write):
            result = client.post("/kad-helper/import", files={"file": ("sample.pdf", PDF_BYTES)},
                                 data={"idempotency_key": secrets.token_hex(24), "source": json.dumps(source_payload()),
                                       "employee": staff + training.OFFSET})
            self.assertEqual(result.status_code, 200, result.text[:220])
            task_url = result.json()["task_url"]
            task_id = int(task_url.split("/")[-1])
            self.assertGreater(task_id, training.OFFSET)
            enqueue.assert_called_once_with(jobs.recognize_training, task_id)
            mode("office")
            self.assertEqual(client.get(task_url).status_code, 409)
            self.assertEqual(client.post(task_url+"/approve-internal-card", data={"save_to_test": "1"}).status_code, 409)
            with patch.object(jobs, "_recognize_document", side_effect=kad_import.KadDocumentMismatch("case")):
                jobs.recognize_training(task_id)
            mode("test")
            failure = client.get(task_url)
            self.assertIn("Распознать этот PDF заново", failure.text)
            self.assertIn(kad_import.MISMATCH_MESSAGES["case"], failure.text)
            retry = client.post(task_url + "/retry-kad-pdf", data={"employee": staff + training.OFFSET})
            self.assertEqual(retry.status_code, 303)
            task_url = retry.headers["location"]
            retry_id = int(task_url.split("/")[-1])
            self.assertNotEqual(task_id, retry_id)
            self.assertGreater(retry_id, training.OFFSET)
            task_id = retry_id
            enqueue.assert_called_with(jobs.recognize_training, task_id)
            mode("office")
            parsed = synthetic_card("990000000041")
            parsed.case_number.value = number
            parsed.doc_date.value = "10.02.2026"
            with patch.object(jobs, "_recognize_document", return_value=parsed):
                jobs.recognize_training(task_id)
            self.assertFalse(training.active())
            mode("test")
            with training.session() as db:
                task = db.get(Task, task_id)
                self.assertEqual(task.status, TaskStatus.needs_review, task.error)
                self.assertEqual(Path(task.document.stored_path).parent, training.directory())
                token = tasks.review_token(task)
                self.assertIsNone(db.scalar(select(LoginSession)))
            page = client.get(task_url + "?pipeline=1")
            self.assertIn('name="save_to_test"', page.text)
            self.assertNotIn('name="save_to_sro"', page.text)
            self.assertEqual(client.post(task_url + "/submit-person", data={"mode":"manual","review_token":token}).status_code, 403)
            review = dict(review_token=token, last_name="Синтетический", first_name="Иван", middle_name="Иванович",
                          case_number=number, inn="990000000041", doc_date="10.02.2026",
                          address_kind="registration", address="г. Примерск, ул. Садовая, д. 4")
            url = task_url + "/approve-internal-card?return_to=next"
            self.assertEqual(client.post(url, data={**review, "save_to_sro": "1"}).status_code, 409)
            response = client.post(url, data={**review, "save_to_test": "1"})
            self.assertEqual(response.status_code, 303, response.text[:200])
            self.assertEqual(response.headers["location"], "/kad-review/next?result=test")
            next_page = client.get(response.headers["location"], follow_redirects=True)
            self.assertIn("/test-registry/1", next_page.text)
            self.assertIn('data-stage="review">К сверке <span>0</span>', next_page.text)
            self.assertIn('data-stage="saved">Сохранено в СРО · TEST <span>1</span>', next_page.text)
            self.assertIn('/test-registry/1', client.get("/intake-history?source=kad&view=saved").text)
            self.assertNotIn("Открыто следующее", next_page.text)
            record = client.get("/test-registry/1").text
            self.assertIn("Синтетический", record)
            self.assertIn("По месту регистрации", record)
            self.assertIn("/test-registry/1", client.get("/debtors?status=created").text)
            with training.session() as db:
                task = db.get(Task, task_id)
                self.assertFalse(task.browser_decision or task.record_url)
                card = db.scalar(select(DebtorCardDraft))
                draft = assignments.create_assignment_draft(db, card.id, staff + training.OFFSET,
                    source_task_id=task_id, initial_status="awaiting_information", office_handoff=True)
                draft_url, version = f"/assignments/{draft.id}", draft.version
            data = dict(case_number=number, case_date="10.02.2026", arbitration_court="Арбитражный суд",
                        workflow_mode="refusal", outgoing_number="2099-001", protocol_number="45",
                        protocol_item_number="1", protocol_date="16.10.2099", version=version, finish="1")
            self.assertEqual(client.post(draft_url, data=data).status_code, 303)
            self.assertIn('name="save_to_test"', client.get(draft_url).text)
            with training.session() as db:
                data["version"] = db.scalar(select(AssignmentDraft.version))
            data.pop("finish")
            for _ in range(2):
                assigned = client.post(draft_url, data={**data, "save_to_test": "1"})
                self.assertEqual(assigned.headers.get("location"), "/test-registry/2")
            receipt = client.get("/test-registry/2").text
            self.assertIn("2099-001", receipt)
            self.assertIn("Синтетический", receipt)
            self.assertEqual(client.post(draft_url + "/documents/bindings", json={}).status_code, 403)
            mode("office")
            self.assertNotIn('aria-checked="true"', client.get("/debtors/intake").text)
            self.assertEqual(client.post(draft_url, data=data).status_code, 409)
            self.assertEqual(client.get("/test-registry/1").status_code, 404)
            self.assertEqual(before, counts())
            mode("test")
            self.assertIn("/test-registry/2", client.get("/test-registry").text)
            # A different act with only a name must neither reuse a namesake
            # nor require fictitious identifiers or an address.
            with training.session() as db:
                plain = Task(document_id=db.get(Task, task_id).document_id, scenario="person_card",
                             profile="default", status=TaskStatus.needs_review, recognized={}, values={},
                             case_number="А41-12346/2026", assignee_id=staff + training.OFFSET)
                db.add(plain)
                db.flush()
                path = f"/tasks/{plain.id}/approve-internal-card"
                bare = dict(review, case_number=plain.case_number, review_token=tasks.review_token(plain),
                            save_to_test="1", inn="", address="", address_kind="")
            duplicate = client.post(path, data=bare)
            self.assertEqual(duplicate.status_code, 409)
            self.assertIn("В тестовом реестре уже есть такое ФИО", duplicate.text)
            self.assertNotIn("откройте свежую форму", duplicate.text)
            self.assertIn('name="save_to_test"', duplicate.text)
            created = client.post(path, data={**bare, "last_name": "Другой"})
            self.assertEqual(created.status_code, 303, created.text[:200])
            self.assertIn("Другой Иван Иванович", client.get(created.headers["location"]).text)
            with training.session() as db:
                stored = db.scalar(text("SELECT data FROM training_record WHERE id=:id"),
                                   {"id": int(created.headers["location"].split("/")[-1])})
                self.assertFalse(stored["inn"] or stored["address"] or stored["address_kind"])
            external.assert_not_called()
            write.assert_not_called()
            with training.workspace():
                with self.assertRaises(queues.QueueUnavailable):
                    queues.enqueue_person_submission(task_id, staff + training.OFFSET, "synthetic")
                external.assert_not_called()
            self.assertEqual(client.post("/logout").status_code, 303)
            self.assertEqual(client.get("/test-registry").headers["location"], "http://testserver/login")
