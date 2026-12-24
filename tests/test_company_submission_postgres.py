"""Direct company receipts are immutable. Use the forward-only disposable database."""

import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.api import routes_tasks
from app.api.deps import current_user
from app.db.base import session_scope
from app.db.models import Document, IntakeSource, Task, TaskStatus, User
from app.main import app
from app.services import assignments, auth, tasks
from app.settings import settings
from tests.postgres_safety import assert_disposable_postgres


@unittest.skipUnless(os.environ.get("SRO_TEST_POSTGRES") == "1"
                     and os.environ.get("SRO_CASE_PACKAGE_TEST_DATABASE") == "1",
                     "requires the forward-only disposable PostgreSQL database")
class CompanySubmissionPostgreSQLTests(unittest.TestCase):
    def test_direct_company_submission(self):
        from app.services import person_submission
        from app.workers import jobs
        from sro_robot.platform.firm_form import FIRM_BASELINE_FIELDS
        from sro_robot.platform.registry import SearchHit
        from sro_robot.scenarios.base import Preflight, ScenarioResult
        from sro_robot.scenarios.legal_card import FirmCardScenario

        assert_disposable_postgres()
        with session_scope() as db:
            actor = User(login=f"firm-{os.urandom(8).hex()}", full_name="Synthetic staff",
                         password_hash="synthetic-only", sro_login="synthetic-firm", is_active=True)
            db.add(actor)
            db.flush()
        app.dependency_overrides[current_user] = lambda: actor
        self.addCleanup(app.dependency_overrides.pop, current_user)
        with (
            patch.object(settings, "sro_local_person_window", False),
            patch.object(settings, "sro_recognition_only", False),
            patch.object(settings, "sro_existing_card_test_mode", False),
            patch.object(auth, "active_external_state", return_value=(17, b"synthetic")) as external,
            patch.object(routes_tasks, "enqueue_person_submission") as enqueue,
            patch.object(jobs, "SroClient") as browser,
            patch.object(FirmCardScenario, "preflight") as lookup,
            patch.object(FirmCardScenario, "run") as run,
            TestClient(app, headers={"Origin": "http://testserver"}, follow_redirects=False) as http,
        ):
            for outcome in ("local", "new", "existing", "lost", "changed", "abbreviation", "legacy", "drift", "absent"):
                prefix = f"{int.from_bytes(os.urandom(4), 'big') % 900000000 + 100000000}"
                inn = prefix + str(sum(int(d) * w for d, w in zip(prefix, (2,4,10,3,5,9,4,6,8))) % 11 % 10)
                reg = "100" + prefix
                values = dict(entity_kind="legal_entity", legal_name="ООО «Тестовая организация»",
                              legal_form="ООО", inn=inn, ogrn=reg + str(int(reg) % 11 % 10),
                              case_number="А99-111/2099", doc_date="12.01.2099")
                with session_scope() as db:
                    digest = os.urandom(32).hex()
                    document = Document(filename="synthetic.pdf", stored_path=f"/synthetic/{digest}.pdf",
                                        content_hash=digest, source=IntakeSource.upload, uploaded_by_id=actor.id)
                    db.add(document)
                    db.flush()
                    task = Task(document_id=document.id, assignee_id=actor.id, scenario="entity_review",
                                profile="default", status=TaskStatus.needs_review, recognized={}, values={})
                    db.add(task)
                    db.flush()
                    task_id = task.id
                    tasks.save_values(db, task, values, actor.id)
                    if outcome == "local":
                        tasks.approve(db, task, actor.id)
                        debtor = assignments.create_debtor_card_from_task(db, task.id, actor.id)
                        local_id = debtor.id
                    token = tasks.review_token(task)
                target = f"/tasks/{task_id}"
                enqueue.reset_mock()
                run.reset_mock()
                page = http.get(target)
                self.assertEqual(page.status_code, 200)
                self.assertIn("Сохранить в СРО", page.text)
                post = {**values, "review_token": token, "employee": actor.id, "save_to_sro": "1"}
                path = target + "/approve-internal-card"
                if outcome == "local":
                    path = f"/debtors/{local_id}"
                    self.assertIn('value="sro_save"', http.get(path).text)
                    post = {**values, "source_review_token": token, "employee": actor.id,
                            "version": "1", "action": "sro_save"}
                response = http.post(path, data=post)
                self.assertEqual(response.status_code, 303, response.text[:300])
                enqueue.assert_called_once()
                nonce = enqueue.call_args.args[2]
                self.assertNotEqual(http.post(path, data=post).status_code, 303)
                enqueue.assert_called_once()
                with session_scope() as db:
                    task = db.get(Task, task_id)
                    self.assertTrue(person_submission.matches(db, task, db.get(User, actor.id), nonce, 17))
                    self.assertFalse(person_submission.matches(db, task, db.get(User, actor.id), nonce, 18))
                    debtor = assignments.firm_submission_card(db, task)
                    if outcome == "local":
                        self.assertEqual(debtor.id, local_id)
                    self.assertIsNotNone(debtor)
                url = f"https://sroarbitr.sro-service.ru/register/firm_card.aspx?id=11111111-2222-3333-4444-{task_id:012}"
                client = browser.return_value
                client.cfg.base_url = "https://sroarbitr.sro-service.ru/default.aspx"
                client.owned_firm_add_observed.return_value = True
                client.page.url = client._new_firm_form_url = url
                identity = dict(url=url, inn=inn, ogrn=values["ogrn"] if outcome == "existing" else "",
                                full_name="ООО Расширенное наименование", short_name="ООО РН")
                lookup.return_value = (Preflight(duplicates=[SearchHit("Тест", url)], firm_identity=identity,
                                                 duplicate_identity_confirmed=outcome == "existing")
                                       if outcome in ("existing", "abbreviation", "legacy", "drift", "absent")
                                       else Preflight())

                if outcome in ("abbreviation", "legacy", "drift", "absent"):
                    retry = target + "/submit-person/retry"

                    def retry_data():
                        with session_scope() as db:
                            t = db.get(Task, task_id)
                            self.assertEqual(person_submission.direct_retry(db, t, actor), "lookup")
                            return dict(nonce=t.preview_destination["submission"], review_token=tasks.review_token(t),
                                        employee=actor.id)

                    if outcome == "legacy":
                        from sro_robot.platform.errors import SroError
                        lookup.side_effect = SroError("legacy", code="firm_inn_conflict")
                        with self.assertRaises(jobs.SroJobExecutionError):
                            jobs._prepare_sro_form_locked(task_id, actor.id, submission=nonce)
                        lookup.side_effect = None
                        external.return_value = (19, b"new-login")
                        self.assertIn("Сверить по ИНН", http.get(target).text)
                        card_page = http.get(f"/debtors/{debtor.id}")
                        self.assertIn(f'{target}#sro-preview">Сверить организацию по ИНН', card_page.text)
                        self.assertNotIn("Проверить отправку в СРОАрбитр", card_page.text)
                        self.assertEqual(http.post(retry, data=retry_data()).status_code, 303)
                        nonce = enqueue.call_args.args[2]
                    jobs._prepare_sro_form_locked(task_id, actor.id, submission=nonce)
                    run.assert_not_called()
                    self.assertIn("Это та же организация", http.get(target).text)
                    self.assertEqual(http.post(target + "/saved-person-assignment",
                                               data={"employee": actor.id}).status_code, 409)
                    data = retry_data()
                    with session_scope() as db:
                        t = db.get(Task, task_id)
                        choice = person_submission.firm_choice(db, t, actor)
                        self.assertEqual(choice["full_name"], identity["full_name"])
                        self.assertEqual(choice["local_name"], values["legal_name"])
                        with self.assertRaises(assignments.DraftNotReady):
                            assignments.firm_registry_binding(db, assignments.firm_submission_card(db, t))
                    self.assertEqual(http.post(retry, data=dict(data, firm_token="0"*64)).status_code, 409)
                    data["firm_token"] = choice["token"]
                    session = external.return_value
                    external.return_value = (99, b"changed")
                    self.assertNotIn("Это та же организация", http.get(target).text)
                    self.assertEqual(http.post(retry, data=data).status_code, 409)
                    external.return_value = session
                    self.assertEqual(http.post(retry, data=data).status_code, 303)
                    self.assertEqual(http.post(retry, data=data).status_code, 409)
                    nonce = enqueue.call_args.args[2]
                    if outcome in ("drift", "absent"):
                        lookup.return_value = (Preflight() if outcome == "absent" else
                            Preflight(duplicates=[SearchHit("Тест", url)], firm_identity=dict(identity, short_name="Новое")))
                        with self.assertRaises(jobs.SroJobExecutionError):
                            jobs._prepare_sro_form_locked(task_id, actor.id, submission=nonce)
                        run.assert_not_called()
                        self.assertIn("Сверить по ИНН", http.get(target).text)
                        self.assertNotIn("Это та же организация", http.get(target).text)
                        continue


                def save(client, card, *, gate, before_add, on_add, direct):
                    self.assertTrue(direct)
                    before_add()
                    baseline = dict.fromkeys(FIRM_BASELINE_FIELDS, "")
                    baseline.update(opf_label="ООО", opf_value="1", status_label="Оформление", status_value="2")
                    on_add(url, baseline)
                    with session_scope() as db:
                        bound = db.get(Task, task_id)
                        self.assertTrue(tasks._owned_binding_matches(bound))
                        self.assertEqual(bound.owned_draft_url, url)
                    if outcome == "changed":
                        external.return_value = (18, b"other-session")
                    self.assertEqual(gate.claim_direct_save(url), "save")
                    with self.assertRaises(tasks.InvalidTaskTransition):
                        gate.claim_direct_save(url)
                    if outcome == "lost":
                        raise OSError("no reply")
                    return ScenarioResult(ok=True, saved=True, record_url=url)

                run.side_effect = save
                if outcome in ("lost", "changed"):
                    with self.assertRaises(jobs.SroJobExecutionError):
                        jobs._prepare_sro_form_locked(task_id, actor.id, submission=nonce)
                    external.return_value = (17, b"synthetic")
                else:
                    jobs._prepare_sro_form_locked(task_id, actor.id, submission=nonce)
                jobs._prepare_sro_form_locked(task_id, actor.id, submission=nonce)
                linked = outcome in ("existing", "abbreviation", "legacy")
                self.assertEqual(run.call_count, int(not linked))
                external.return_value = (17, b"synthetic")
                with session_scope() as db:
                    task = db.get(Task, task_id)
                    expected = "existing_found" if linked else {"lost": "save_unknown",
                                "changed": "preview_failed"}.get(outcome, "saved")
                    self.assertEqual(task.browser_decision, expected)
                    self.assertEqual(task.screenshots, [])
                    self.assertIsNone(person_submission.direct_retry(db, task, actor))
                    debtor = assignments.firm_submission_card(db, task)
                    if outcome not in ("lost", "changed"):
                        self.assertEqual(assignments.debtor_card_progress(debtor, task)["record_url"], url)
                        assignments.check_assignment_debtor(db, task, debtor, False)
                        if linked:
                            self.assertEqual(assignments.firm_registry_binding(db, debtor), identity)
                            self.assertEqual(task.preview_destination["firm_confirmed"], outcome != "existing")
                            self.assertEqual(task.owned_add_state, "not_started")
                    else:
                        with self.assertRaises(assignments.DraftNotReady):
                            assignments.check_assignment_debtor(db, task, debtor, False)
                    with self.assertRaises(assignments.DraftConflict):
                        assignments.update_debtor_card(db, debtor.id, actor.id, debtor.version,
                                                       dict(values, legal_name="ООО Другая"), confirm=False)
                current_card = http.get(f"/debtors/{debtor.id}")
                self.assertEqual(current_card.status_code, 200)
                self.assertNotIn('id="debtor-edit-form"', current_card.text)
                success = outcome not in ("lost", "changed")
                self.assertEqual("Создать назначение по акту" in current_card.text, success)
                self.assertEqual(url in http.get(target).text, success)
                response = http.post(target + "/saved-person-assignment", data={"employee": actor.id})
                self.assertEqual(response.status_code, 303 if success else 409, response.text[:300])
                if success:
                    self.assertTrue(response.headers["location"].startswith("/assignments/"))
                    self.assertEqual(http.get(response.headers["location"]).status_code, 200)
