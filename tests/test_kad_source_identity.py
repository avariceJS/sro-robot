from __future__ import annotations

import hashlib
import os
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sro_robot.core.validators import valid_inn

from app.api.deps import current_user
from app.db.base import SessionLocal, engine, session_scope
from app.db.schema import EXPECTED_SCHEMA_REVISION
from app.db.models import (
    AssignmentDraft,
    DebtorCardDraft,
    Document,
    Event,
    KadFailureClosure,
    IntakeItem,
    IntakeOperation,
    IntakeSource,
    KadImportRequestReceipt,
    KadSourceRun,
    Task,
    TaskStatus,
    User,
)
from app.main import app
from app.services import assignments, bulk, kad_import, kad_operations, leases, tasks
from tests.postgres_safety import assert_disposable_postgres


CARD_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
PDF_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
PDF_BYTES = b"%PDF-1.4\nsynthetic source identity fixture\n%%EOF\n"


def source_payload(pdf_id: str = PDF_ID, request_id: str = "12345678-1234-1234-1234-123456789abc") -> dict:
    selected = f"https://kad.arbitr.ru/Kad/PdfDocument/{CARD_ID}/{pdf_id}/act.pdf"
    card = f"https://kad.arbitr.ru/Card/{CARD_ID}"
    return kad_import.validate_source({
        "requestId": request_id,
        "caseNumber": "А41-12345/2026",
        "cardUrl": card,
        "candidateInventoryComplete": False,
        "selectedUrl": selected,
        "candidates": [{"url": selected, "label": "Synthetic act"}],
        "selectionReason": "employee_selected_visible_document",
    })


@unittest.skipUnless(
    os.environ.get("SRO_TEST_POSTGRES") == "1",
    "requires the disposable PostgreSQL migration drill",
)
class KadSourceIdentityPostgreSQLTests(unittest.TestCase):
    def setUp(self) -> None:
        assert_disposable_postgres()
        with engine.connect() as connection:
            self.assertEqual(MigrationContext.configure(connection).get_current_revision(), EXPECTED_SCHEMA_REVISION)
        self.card_id = str(uuid.uuid4())
        self.pdf_id = str(uuid.uuid4())
        self.key_prefix = os.urandom(16).hex()
        with session_scope() as db:
            self.pdf_bytes = PDF_BYTES + os.urandom(8)
            self.users = []
            for index in range(2):
                user = User(
                    login=f"synthetic-kad-identity-{os.urandom(8).hex()}-{index}",
                    full_name=f"Synthetic KAD User {index}",
                    password_hash="synthetic-only",
                    sro_login="synthetic-kad-identity",
                    is_active=True,
                )
                db.add(user)
                db.flush()
                self.users.append(user.id)
            self.document = Document(
                filename="synthetic-kad.pdf",
                stored_path="/tmp/synthetic-kad.pdf",
                content_hash=hashlib.sha256(self.pdf_bytes).hexdigest(),
                source=IntakeSource.kad,
                uploaded_by_id=self.users[0],
            )
            db.add(self.document)
            db.flush()
            self.document_id = self.document.id

    def source(self, pdf_id: str | None = None, *, request_id: str = "12345678-1234-1234-1234-123456789abc") -> dict:
        selected_pdf = pdf_id or self.pdf_id
        url = f"https://kad.arbitr.ru/Kad/PdfDocument/{self.card_id}/{selected_pdf}/act.pdf"
        return kad_import.validate_source({
            "requestId": request_id,
            "caseNumber": "А41-12345/2026",
            "cardUrl": f"https://kad.arbitr.ru/Card/{self.card_id}",
            "candidateInventoryComplete": False,
            "selectedUrl": url,
            "candidates": [{"url": url, "label": "Synthetic act"}],
            "selectionReason": "employee_selected_visible_document",
        })

    def create_run(self, user_id: int, key: str, source: dict, *, reprocess: bool = False,
                   correction_of: int | None = None) -> int:
        digest = hashlib.sha256(self.pdf_bytes).hexdigest()
        with session_scope() as db:
            decision = kad_operations.begin_import(
                db,
                user_id=user_id,
                request_key=self.key_prefix + key[-16:],
                manifest_sha256=tasks.intake_manifest("kad_browser", [digest]),
                source=source,
                reprocess=reprocess,
                correction_of=correction_of,
            )
            if not decision.is_new:
                assert decision.task is not None
                return decision.task.id
            operation = decision.operation
            document = db.get(Document, self.document_id)
            item = tasks.create_intake_item(
                db,
                operation_id=operation.id,
                item_index=0,
                document=document,
                filename="kad-document.pdf",
                source=IntakeSource.kad,
                received_by_id=user_id,
            )
            task = tasks.create_task(
                db,
                document,
                user_id=user_id,
                intake_operation_id=operation.id,
                intake_item_id=item.id,
            )
            task.recognized = {kad_import.SOURCE_KEY: {
                **source,
                "sha256": digest,
                "run_generation": decision.generation,
                **({"run_reason": decision.run_reason} if decision.run_reason else {}),
                **({"reprocessed_from_task_id": decision.parent_task_id} if decision.parent_task_id else {}),
            }}
            kad_operations.complete_import(db, decision, task, user_id)
            return task.id

    def test_saved_act_is_employee_scoped_and_reuses_the_exact_queue_receipt(self):
        owner, colleague = self.users
        actor = SimpleNamespace(id=owner)
        self.addCleanup(setattr, app, "dependency_overrides", app.dependency_overrides.copy())
        app.dependency_overrides[current_user] = lambda: actor
        client = TestClient(app)

        def post(path, **fields):
            return client.post("/kad-helper/" + path, data={"employee": actor.id, **fields},
                               headers={"Origin": "http://testserver"})

        source = self.source()
        number = source["caseNumber"]
        task_id = self.create_run(owner, "1" * 48, source)
        with session_scope() as db:
            task = db.get(Task, task_id)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            task.case_number = number
            tasks.transition_task_status(task, TaskStatus.needs_review)
        self.assertEqual(post("saved", case_number=number).json()["acts"],
                         [{"task": task_id, "label": "Synthetic act", "date": None}])
        self.assertFalse(post("saved", case_number=number, act_date="2026-03-01").json()["acts"])
        plan = post("queue", dockets=number).json()
        fields = dict(case_number=number, task_id=task_id, run=plan["items"][0]["requestId"])
        actor.id = colleague
        self.assertFalse(post("saved", case_number=number).json()["acts"])
        self.assertEqual(post("reuse", **fields).status_code, 409)
        actor.id = owner
        with patch("app.api.routes_kad_import.read_document", side_effect=FileNotFoundError):
            self.assertEqual(post("reuse", **fields).status_code, 409)
        with patch("app.api.routes_kad_import.read_document", return_value=(self.pdf_bytes, "application/pdf", ".pdf")), \
                patch("app.api.routes_kad_import.outbox.dispatch_required") as dispatch:
            for _ in range(2):
                response = post("reuse", **fields)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {"task_url": f"/tasks/{task_id}", "reused": True})
            dispatch.assert_not_called()
            self.assertEqual(post("queue", token=plan["token"]).json()["items"][0]["task_url"], f"/tasks/{task_id}")
            response = post("reuse", **{**fields, "run": str(uuid.uuid4())}, reprocess=True)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotEqual(response.json()["task_url"], f"/tasks/{task_id}")
            dispatch.assert_called_once()
            self.assertFalse(post("saved", case_number=number).json()["acts"])
            self.assertEqual(post("reuse", **{**fields, "run": str(uuid.uuid4())}).status_code, 409)

    def test_queue_reconciles_exact_employee_run_after_another_employee_prepared_the_act(self):
        owner, colleague = self.users
        actor = SimpleNamespace(id=colleague)
        original = app.dependency_overrides.copy()
        self.addCleanup(setattr, app, "dependency_overrides", original)
        app.dependency_overrides[current_user] = lambda: actor
        client = TestClient(app)

        def post(**fields):
            return client.post("/kad-helper/queue", data={"employee": colleague, **fields},
                               headers={"Origin": "http://testserver"})

        raw = "№ A41 — 12345 / 2026\nА41-2/2026"
        response = post(dockets=raw)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        plan = response.json()
        self.assertEqual([item["caseNumber"] for item in plan["items"]], ["А41-12345/2026", "А41-2/2026"])
        token = plan["token"]
        self.assertNotIn("12345/2026", token)
        self.assertEqual(post(employee=owner, token=token).status_code, 409)
        self.assertEqual(post(token="A" + token[1:]).status_code, 422)
        self.assertEqual(post(token=token, dockets=raw).status_code, 422)
        actor.id = owner
        self.assertEqual(post(employee=owner, token=token).status_code, 422)
        actor.id = colleague
        first = self.create_run(owner, "1" * 48, self.source())
        self.assertEqual(post(token=token).json(), plan)
        run_id = plan["items"][0]["requestId"]
        self.key_prefix = run_id.replace("-", "")
        same = self.create_run(colleague, "0" * 48, self.source(request_id=run_id))
        self.assertEqual(first, same)
        plan["items"][0]["task_url"] = f"/tasks/{first}"
        self.assertEqual(post(token=token).json(), plan)
        self.assertEqual(post(token=token).json(), plan)
        self.key_prefix = plan["items"][1]["requestId"].replace("-", "")
        self.create_run(colleague, "0" * 48, self.source(request_id=plan["items"][1]["requestId"]))
        self.assertEqual(post(token=token).status_code, 422, "another docket cannot complete this row")

    def test_conveyor_defers_changes_and_advances_only_within_personal_receipts(self):
        from app.services import kad_excel
        owner, colleague = self.users
        actor = SimpleNamespace(id=owner, full_name="Synthetic", is_active=True, sro_login="synthetic")
        original = app.dependency_overrides.copy()
        self.addCleanup(setattr, app, "dependency_overrides", original)
        app.dependency_overrides[current_user] = lambda: actor
        client = TestClient(app, follow_redirects=False)
        headers = {"Origin": "http://testserver"}
        number = "А41-12345/2026"
        data = kad_excel.workbook([dict(case_number=number, act_date="10.02.2026", status="Synthetic")])
        upload = client.post(f"/kad-review/import.xlsx?employee={owner}", content=data,
                             headers={**headers, "Content-Type": kad_excel.MIME})
        self.assertEqual(upload.status_code, 200, upload.text)
        form = {**upload.json(), "employee": owner}
        self.assertEqual(client.post("/kad-helper/queue", data=form, headers=headers).status_code, 422)
        plan = client.post("/kad-helper/queue", data={**form, "dated_queue": "1"}, headers=headers).json()
        self.assertEqual(plan["items"][0]["actDate"], "2026-02-10")
        self.assertEqual(client.post("/kad-helper/queue", data={"employee": owner, "token": plan["token"]},
                                     headers=headers).status_code, 422)
        ids = [self.create_run(user, str(i) * 48, self.source(str(uuid.uuid4())))
               for i, user in enumerate((colleague, owner, owner, owner), 1)]
        with session_scope() as db:
            for task_id in ids:
                task = db.get(Task, task_id)
                self.assertTrue(tasks.claim_unleased_task(db, task))
                tasks.transition_task_status(task, TaskStatus.needs_review)
                task.scenario = "person_card"
        def submit(task_id, action, query="?return_to=next", inn="990000000041"):
            with session_scope() as db:
                token = tasks.review_token(db.get(Task, task_id))
            return client.post(f"/tasks/{task_id}/approve-internal-card{query}",
                               data={"review_token": token, "last_name": "Синтетический", action: "1",
                                     "first_name": "Иван", "middle_name": "Иванович",
                                     "case_number": number, "inn": inn, "doc_date": "10.02.2026",
                                     "address_kind": "registration", "address": "г. Примерск, ул. Садовая, д. 4"},
                               headers=headers)
        self.assertEqual(submit(ids[0], "defer_kad").status_code, 409)
        self.assertEqual(client.get("/kad-review/next").headers["location"], f"/tasks/{ids[1]}?pipeline=1")
        held_url = "/intake-history?source=kad&view=held&result=held"
        self.assertNotIn("Правки сохранены", client.get(held_url).text)
        personal = client.get(f"/tasks/{ids[1]}").text
        self.assertIn('name="defer_kad"', personal)
        self.assertNotIn('name="defer_kad"', client.get(f"/tasks/{ids[0]}").text)
        self.assertIn(f"choose_act_for={ids[1]}", personal)
        choose = client.get(f"/debtors/intake?choose_act_for={ids[1]}").text
        self.assertIn('name="kad_manual_pick" checked', choose)
        self.assertNotIn('name="kad_reprocess" checked', choose)
        self.assertIn(f'value="{number}"', choose)
        self.assertNotIn('name="kad_manual_pick" checked', client.get(f"/debtors/intake?choose_act_for={ids[0]}").text)
        with (patch("app.services.person_submission.enabled", return_value=True),
              patch("app.api.routes_tasks.enqueue_person_submission") as enqueue):
            blocked = submit(ids[1], "save_to_sro", inn="990000000042")
            self.assertEqual(blocked.status_code, 409)
            self.assertIn("12-значным", blocked.text)
            self.assertIn('id="inn" value="990000000042"', blocked.text)
            self.assertIn('name="save_to_sro"', blocked.text)
            self.assertIn('name="defer_kad"', blocked.text)
            self.assertNotIn("откройте свежую форму", blocked.text)
            self.assertRegex(blocked.text, r'name="review_token" value="[a-f0-9]{64}"')
            enqueue.assert_not_called()
        self.assertEqual(submit(ids[1], "defer_kad", inn="").headers["location"], "/kad-review/next?result=held")
        summary = client.get("/intake-history?source=kad").text
        self.assertIn('href="/kad-review/next"', summary)
        self.assertIn('data-stage="review">К сверке <span>2</span>', summary)
        self.assertIn('data-stage="held">Отложены <span>1</span>', summary)
        self.assertIn('data-stage="saved">Сохранено в СРО <span>0</span>', summary)
        self.assertNotIn('hx-trigger=', summary)
        self.assertNotIn("Что сверить", summary)
        self.assertNotIn("Судебный акт", summary)
        for task_id in ids[1:]:
            self.assertIn(f"/tasks/{task_id}?pipeline=1", summary)
        self.assertNotIn(f"/tasks/{ids[0]}?pipeline=1", summary)
        held_page = client.get(held_url).text
        self.assertIn("Правки сохранены", held_page)
        self.assertIn("Продолжить", held_page)
        self.assertIn(f"/tasks/{ids[1]}?pipeline=1", held_page)
        self.assertNotIn(f"/tasks/{ids[2]}?", held_page)
        self.assertNotIn("Правки сохранены", client.get(held_url).text)
        with session_scope() as db:
            task = db.get(Task, ids[1])
            self.assertEqual(task.values["last_name"], "Синтетический")
            self.assertEqual(task.values["inn"], "")
            self.assertEqual(task.status, TaskStatus.needs_review)
            self.assertIsNone(task.approved_by_id)
        self.assertEqual(client.get("/kad-review/next").headers["location"], f"/tasks/{ids[2]}?pipeline=1")
        self.assertEqual(submit(ids[2], "save_and_exit", inn="").headers["location"], "/kad-review/next?result=local")
        with session_scope() as db:
            card = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == ids[2]))
            self.assertEqual(card.preparation_state, "reviewed")
            self.assertIsNone(card.inn)
        local = client.get("/intake-history?source=kad&view=local").text
        self.assertIn('data-stage="local" aria-current="page">Сохранено у нас <span>1</span>', local)
        self.assertIn(f"/tasks/{ids[2]}?pipeline=1", local)
        self.assertNotIn(f"/tasks/{ids[2]}?pipeline=1", client.get("/intake-history?source=kad&view=saved").text)
        advanced = client.get("/kad-review/next?result=local", follow_redirects=True)
        self.assertEqual(advanced.url.path, f"/tasks/{ids[3]}")
        self.assertIn("Открыт следующий документ", advanced.text)
        self.assertIn("Предыдущая карточка сохранена в нашей системе", advanced.text)
        self.assertNotIn("Открыт следующий документ", client.get(advanced.url).text)
        with (patch("app.services.person_submission.admit", return_value="nonce"),
              patch("app.api.routes_tasks.enqueue_person_submission") as send):
            self.assertEqual(submit(ids[3], "save_to_sro", query="").headers["location"], "/kad-review/next?result=queued")
            send.assert_called_once_with(ids[3], owner, "nonce")
        self.assertEqual(client.get("/kad-review/next").headers["location"], "/intake-history?source=kad")
        self.assertEqual(client.get("/kad-review/results.xlsx").status_code, 200)

    def test_personal_review_queue_filters_before_pagination(self):
        owner, colleague = self.users
        first = self.create_run(owner, "1" * 48, self.source())
        self.create_run(owner, "2" * 48, self.source(str(uuid.uuid4())))
        with session_scope() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            tasks.transition_task_status(task, TaskStatus.needs_review)
        with session_scope() as db, patch.object(bulk, "INTAKE_HISTORY_PAGE_SIZE", 1):
            queue = bulk.personal_kad_history_page(db, owner, 1, ready=True)
            self.assertEqual((queue["total"], queue["pages"]), (1, 1))
            self.assertEqual(queue["acts"][0]["task_id"], first)
            self.assertIsNone(queue["acts"][0]["saved_url"])
            self.assertFalse(bulk.personal_kad_history_page(db, colleague, 1, ready=True)["acts"])
        actor = SimpleNamespace(id=owner, full_name="Synthetic")
        original = app.dependency_overrides.copy()
        self.addCleanup(setattr, app, "dependency_overrides", original)
        app.dependency_overrides[current_user] = lambda: actor
        response = TestClient(app).get("/intake-history?source=kad&ready=1")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"/tasks/{first}", response.text)
        self.assertIn("Сверить", response.text)
        revision = response.text.split('"X-Queue-Version":"')[1].split('"')[0]
        headers = {"HX-Request": "true", "HX-Target": "kad-receipts", "X-Queue-Version": revision}
        with TestClient(app) as client:
            url = "/intake-history?source=kad&view=review"
            self.assertEqual(client.get(url, headers=headers).status_code, 204)
            headers["X-Queue-Version"] = "stale"
            fragment = client.get(url, headers=headers)
            self.assertIn('id="kad-receipts"', fragment.text)
            self.assertNotIn('id="app-navigation"', fragment.text)

    def test_personal_search_uses_visible_names_and_stage_before_paging(self):
        owner, colleague = self.users
        first = self.create_run(owner, "1" * 48, self.source())
        second = self.create_run(owner, "2" * 48, self.source(str(uuid.uuid4())))
        with session_scope() as db:
            person = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, person))
            tasks.transition_task_status(person, TaskStatus.needs_review)
            person.recognized = {**person.recognized, "last_name": {"value": "Старый"},
                                 "first_name": {"value": "Антон"}}
            person.values = {"last_name": "Семёнов"}
            pending = db.get(Task, second)
            pending.recognized = {**pending.recognized, "last_name": {"value": "Скрытый"}}

        actor = SimpleNamespace(id=owner, full_name="Synthetic")
        with patch.dict(app.dependency_overrides, {current_user: lambda: actor}), \
                patch.object(bulk, "INTAKE_HISTORY_PAGE_SIZE", 1), \
                TestClient(app, headers={"Origin": "http://testserver"}) as client:
            url = "/intake-history?source=kad&view="

            def search(term, view="all", page=1, **headers):
                result = client.post(url + view, data={"kad_search": term, "page": page}, headers=headers)
                self.assertEqual(result.status_code, 200)
                return result.text

            self.assertNotIn(f"/tasks/{first}?", client.get(url + "all").text)
            found = search(" СЕМЕНОВ антон ")
            self.assertIn(f"/tasks/{first}?", found)
            self.assertNotIn(f"/tasks/{second}?", found)
            self.assertNotIn("kad_search=", found)
            self.assertNotIn("results.xlsx", found)
            docket = "№ A41–12345/2026"
            self.assertIn("Страница 2 из 2", search(docket, page=2))
            self.assertIn(f"/tasks/{first}?", search(docket, "review"))
            self.assertIn("совпадений нет", search("семенов", "processing"))
            for term in ("Старый", "Скрытый", "_%", "<script>"):
                result = search(term)
                self.assertIn("совпадений нет", result)
                self.assertNotIn('value="<script>"', result)
            revision = found.split('"X-Queue-Version":"')[1].split('"')[0]
            headers = {"HX-Request": "true", "HX-Target": "kad-receipts", "X-Queue-Version": revision}
            self.assertEqual(client.post(url + "all", data={"kad_search": "СЕМЕНОВ антон"}, headers=headers).status_code, 204)
            self.assertIn(f"/tasks/{second}?", search(docket, **headers))
            actor.id = colleague
            self.assertNotIn(f"/tasks/{first}?", search("семенов"))

    def test_kad_rejection_confirms_current_personal_review_and_preserves_receipt(self):
        owner, colleague = self.users
        task_id = self.create_run(owner, "1" * 48, self.source())
        with session_scope() as db:
            task = db.get(Task, task_id)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            tasks.transition_task_status(task, TaskStatus.needs_review)
        actor = SimpleNamespace(id=owner, full_name="Synthetic", is_active=True, sro_login="synthetic")
        original = app.dependency_overrides.copy()
        self.addCleanup(setattr, app, "dependency_overrides", original)
        app.dependency_overrides[current_user] = lambda: actor
        client = TestClient(app, follow_redirects=False, headers={"Origin": "http://testserver"})
        path = f"/tasks/{task_id}"
        confirmation = path + "/confirm-reject?pipeline=1"
        self.assertIn(confirmation, client.get(path + "?pipeline=1").text)
        page = client.get(confirmation)
        self.assertIn("у всех сотрудников", page.text)
        self.assertIn(f'{path}?pipeline=1">Отмена', page.text)

        def token(response):
            return response.text.split('name="review_token" value="')[1].split('"')[0]

        def reject(version):
            return client.post(path + "/reject", data={"employee": actor.id, "review_token": version})

        with session_scope() as db:
            task = db.get(Task, task_id)
            self.assertEqual(task.status, TaskStatus.needs_review)
            task.values = {"last_name": "Синтетический"}
        self.assertEqual(reject(token(page)).status_code, 409)
        current = token(client.get(confirmation))
        actor.id = colleague
        self.assertNotIn("Отклонить…", client.get(path).text)
        self.assertEqual(client.get(confirmation).status_code, 303)
        self.assertEqual(reject(current).status_code, 409)
        actor.id = owner
        self.assertEqual(reject("").status_code, 409)
        result = reject(current)
        self.assertEqual(result.status_code, 303)
        self.assertIn("Задание отклонено", client.get(result.headers["location"]).text)
        self.assertEqual(reject(current).status_code, 303)
        self.assertNotIn("Отклонить…", client.get(path).text)
        with session_scope() as db:
            self.assertEqual(bulk.personal_kad_stage(db, owner, task_id), "closed")
            self.assertEqual(db.get(Task, task_id).document_id, self.document_id)
            self.assertEqual(db.scalar(select(func.count()).where(Event.task_id == task_id, Event.kind == "rejected")), 1)

    def test_organization_name_choice_is_visible_in_personal_history(self):
        owner = self.users[0]
        task_id = self.create_run(owner, "1" * 48, self.source(str(uuid.uuid4())))
        with session_scope() as db:
            task = db.get(Task, task_id)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            for status in (TaskStatus.needs_review, TaskStatus.approved, TaskStatus.writing):
                if status == TaskStatus.approved:
                    task.approved_by_id = owner
                tasks.transition_task_status(task, status)
                db.flush()
            task.scenario, task.dry_run, task.browser_decision = "entity_review", True, "preview_failed"
            for code in ("firm_inn_conflict", "firm_name_choice"):
                task.error = tasks.SRO_PREVIEW_FAILURE_MESSAGES[code]
                if code == "firm_name_choice":
                    task.preview_destination = {"pending_firm": {"full_name": "ООО Тест"}}
                db.flush()
                act, = bulk.personal_kad_history_page(db, owner, 1, view="problem")["acts"]
                self.assertTrue(act["firm_lookup"])
                self.assertEqual(act["status"], "Сверьте организацию")
                self.assertFalse(act["existing_url"] or act["saved_url"])

    def test_sro_filter_uses_verified_receipts_before_pagination(self):
        owner, other = self.users
        base = "https://synthetic.invalid/register/"
        cases = [
            ("saved", False, base + "person_card.aspx?id=1", "person_card", "saved"),
            ("saved", False, base + "firm_card.aspx?id=2", "entity_review", "saved"),
            ("existing_found", True, "", "person_card", "existing"),
            ("save_unknown", False, base + "person_card.aspx?id=3", "person_card", "problem"),
            ("saved", True, base + "person_card.aspx?id=4", "person_card", "problem"),
            ("saved", False, base + "firm_card.aspx?id=5", "person_card", "problem"),
            ("saved", False, "https://other.invalid/register/person_card.aspx?id=6", "person_card", "problem"),
            ("save_started", True, "", "person_card", "processing"),
            ("saved", False, base + "person_card.aspx?ID=9", "person_card", "problem"),
        ]
        expected = {}
        for i, (decision, dry, url, scenario, stage) in enumerate(cases, 1):
            task_id = self.create_run(owner, str(i) * 48, self.source(str(uuid.uuid4())))
            with session_scope() as db:
                task = db.get(Task, task_id)
                self.assertTrue(tasks.claim_unleased_task(db, task))
                for status in (TaskStatus.needs_review, TaskStatus.approved, TaskStatus.writing, TaskStatus.awaiting_preview):
                    if status == TaskStatus.approved:
                        task.approved_by_id = owner
                    tasks.transition_task_status(task, status)
                    db.flush()
                task.scenario = scenario
                task.browser_decision = decision
                task.dry_run = dry
                task.record_url = url
                if decision == "existing_found":
                    task.preview_destination = {"existing": base + "person_card.aspx?id=7"}
            expected[task_id] = stage
        with session_scope() as db, patch.object(tasks.Config, "base_url", "https://synthetic.invalid/default.aspx"):
            history = bulk.personal_kad_history_page(db, owner, 1)
            self.assertEqual({act["task_id"]: act["stage"] for act in history["acts"]}, expected)
            self.assertEqual(history["totals"]["saved"], 2)
            self.assertEqual(history["totals"]["existing"], 1)
            self.assertEqual(history["totals"]["problem"], 5)
            self.assertTrue(all(bool(a["saved_url"]) == (a["stage"] == "saved") for a in history["acts"]))
            self.assertFalse(bulk.personal_kad_history_page(db, other, 1, view="saved")["acts"])
            with patch.object(bulk, "INTAKE_HISTORY_PAGE_SIZE", 1):
                saved = [bulk.personal_kad_history_page(db, owner, page, view="saved") for page in (1, 2)]
                self.assertTrue(all(r["pages"] == 2 and len(r["acts"]) == 1 for r in saved))
                self.assertEqual({r["acts"][0]["saved_url"] for r in saved}, {cases[0][2], cases[1][2]})

    def test_office_docket_lookup_shows_each_act_without_merging_or_changing_receipts(self) -> None:
        owner, colleague = self.users
        number = "А98-" + str(uuid.uuid4().int % 10**12) + "/2099"

        def act(index):
            source = {**self.source(str(uuid.uuid4())), "caseNumber": number}
            return self.create_run(owner, str(index) * 48, source)

        first, second, corrected = [act(i) for i in range(1, 4)]
        old = self.create_run(owner, "4" * 48, {**self.source(), "caseNumber": number})
        latest = self.create_run(owner, "5" * 48, {**self.source(), "caseNumber": number}, reprocess=True)
        with session_scope() as db:
            for task_id in (first, second, corrected, old, latest):
                task = db.get(Task, task_id)
                self.assertTrue(tasks.claim_unleased_task(db, task))
                tasks.transition_task_status(task, TaskStatus.needs_review)
                task.case_number = number
                task.values = {"doc_date": "11.02.2099"}
            db.get(Task, corrected).values = {"case_number": "А98-99/2098"}
            db.get(Task, first).values = {"case_number": number.replace("А", "a").replace("-", " – ")}
            card = DebtorCardDraft(display_name="Synthetic", source_task_id=first,
                                   preparation_state="reviewed", created_by_id=owner, updated_by_id=owner)
            db.add(card)
            db.flush()
            draft = AssignmentDraft(debtor_card_id=card.id, source_task_id=first,
                                    case_number=number, created_by_id=owner, updated_by_id=owner)
            db.add(draft)
            db.flush()
            card_id, draft_id = card.id, draft.id
        with session_scope() as db:
            queue = bulk.personal_kad_history_page(db, owner, 1)
            acts = {act["task_id"]: act for act in queue["acts"]}
            self.assertEqual((acts[first]["card_id"], acts[first]["assignment_id"]), (card_id, draft_id))
            self.assertFalse(bulk.can_review_kad(db, owner, old))
            self.assertTrue(bulk.can_review_kad(db, owner, latest))
            self.assertEqual(acts[old]["stage"], "previous")
            self.assertEqual(acts[old]["group_title"], "Предыдущая версия")
            self.assertIsNone(acts[latest]["card_id"])
        app.dependency_overrides[current_user] = lambda: SimpleNamespace(id=colleague)
        try:
            client = TestClient(app)
            def lookup(docket, actor=colleague):
                return client.post("/debtors/intake/case-work", headers={"Origin": "http://testserver"},
                                   data={"case_number": docket, "employee": actor})

            response = lookup("№ " + number.replace("А", "a").replace("-", " – "))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            matches = response.json()["matches"]
            self.assertEqual([row["task"] for row in matches], [latest, second, first])
            self.assertEqual(matches[0]["date"], "11.02.2099")
            self.assertIsNone(matches[0]["assignment"])
            self.assertEqual((matches[2]["card"], matches[2]["assignment"]), (card_id, draft_id))
            self.assertNotIn("selectedUrl", response.text)
            self.assertEqual(lookup(number, owner).status_code, 409)
            self.assertEqual(lookup(number[:-1]).status_code, 422)
            self.assertEqual(lookup(number.replace("2099", "2098")).json()["matches"], [])
            with session_scope() as db:
                previous = DebtorCardDraft(display_name="Previous", source_task_id=old,
                                           preparation_state="reviewed", created_by_id=owner, updated_by_id=owner)
                db.add(previous)
                db.flush()
                archived = AssignmentDraft(debtor_card_id=previous.id, source_task_id=old,
                                           case_number=number, created_by_id=owner, updated_by_id=owner)
                db.add(archived)
                db.flush()
                earlier = (previous.id, archived.id)
            for rejected in (False, True):
                if rejected:
                    with session_scope() as db:
                        tasks.transition_task_status(db.get(Task, latest), TaskStatus.rejected)
                results = lookup(number).json()["matches"]
                self.assertEqual(latest in [row["task"] for row in results], not rejected)
                historical, = [row for row in results if row["previous"]]
                self.assertEqual(historical["task"], old)
                self.assertEqual((historical["card"], historical["assignment"]), earlier)
        finally:
            app.dependency_overrides.pop(current_user, None)
        with SessionLocal() as db:
            self.assertEqual(bulk.personal_kad_history_page(db, colleague, 1)["acts"], [])

    def test_metrics_use_first_act_receipt_and_distinct_review_deltas(self):
        from app.services import fields, kad_metrics
        from sro_robot.core.models import DebtorCard, Field, card_to_fields

        def counts(days):
            with SessionLocal() as db:
                return kad_metrics.office_metrics(db, days)["counts"]

        owner, other = self.users
        initial, last_day = counts(7), counts(1)
        one = self.create_run(owner, "1" * 48, self.source())
        self.assertEqual(one, self.create_run(other, "2" * 48, self.source(request_id=str(uuid.uuid4()))))
        second = self.create_run(other, "3" * 48, self.source(str(uuid.uuid4())))
        with session_scope() as db:
            # Keep first receipts inside the week but outside the last 24 hours, even if the VM clock steps.
            received_at = db.scalar(select(func.now())) - timedelta(days=2)
            for task_id in (one, second):
                task = db.get(Task, task_id)
                task.created_at = received_at
                self.assertTrue(tasks.claim_unleased_task(db, task))
                card = DebtorCard()
                card.last_name = Field("СинтетическийДолжник")
                # One employee correction to an explicitly labelled address.
                card.address = Field("г. Учебный, д. 1", source_excerpt="Адрес регистрации: г. Учебный, д. 1")
                card.address_kind = Field("registration")
                task.recognized = {**task.recognized, **card_to_fields(card)}
                tasks.transition_task_status(task, TaskStatus.needs_review)
                db.flush()
                values = {row.attr: row.value for row in fields.review_fields(task)}
                if task_id == second:
                    values["address"] = "Закрытый тестовый реквизит"
                tasks.save_values(db, task, values, owner)
                self.assertEqual(task.values["address"], values["address"])
                self.assertEqual(task.values["address_kind"], "registration")
                tasks.approve(db, task, owner)
                tasks.approve(db, task, owner)
            debtor = DebtorCardDraft(display_name="Private synthetic", source_task_id=one,
                                     preparation_state="reviewed", created_by_id=owner, updated_by_id=owner)
            db.add(debtor)
            db.flush()
            draft = AssignmentDraft(debtor_card_id=debtor.id, source_task_id=one, status="draft",
                                    created_by_id=owner, updated_by_id=owner)
            db.add(draft)
            db.flush()
            draft.version += 1
            draft.status = "ready_for_review"
            db.flush()
            draft.version += 1
            draft.status = "awaiting_information"
        self.create_run(other, "4" * 48, self.source(), reprocess=True)
        self.assertEqual(counts(1), last_day, "A new run must not move the first receipt into the last 24 hours")
        # The restore drill later exercises a downgrade that refuses applicant rows.
        with SessionLocal() as db:
            db.add(AssignmentDraft(source_role="applicant", source_task_id=second, status="ready_for_review",
                                   created_by_id=other, updated_by_id=other))
            db.flush()
            delta = kad_metrics.office_metrics(db, 7)["counts"] - initial
            db.rollback()
        for key, expected in dict(total=2, reruns=1, recognized=2, reviewed=2, edited=1, unchanged=1,
                                  fields_changed=1, drafts=2, ready=2, ready_now=1, pending=0).items():
            self.assertEqual(delta[key], expected, key)
        app.dependency_overrides[current_user] = lambda: SimpleNamespace(id=other, full_name="Макет")
        self.addCleanup(app.dependency_overrides.pop, current_user, None)
        client = TestClient(app)
        url = "/debtors/intake/metrics"
        self.assertEqual(client.get(url + "?days=900").status_code, 422)
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("Статистика КАД", response.text)
        for marker in ("Закрытый тестовый реквизит", "СинтетическийДолжник", self.card_id, "bound method"):
            self.assertNotIn(marker, response.text)

    def test_same_kad_act_replays_across_staff_but_other_act_in_same_case_does_not(self) -> None:
        first = self.create_run(self.users[0], "1" * 48, self.source())
        replay = self.create_run(
            self.users[1], "2" * 48,
            self.source(request_id="87654321-4321-4321-4321-cba987654321"),
        )
        different_act = self.create_run(
            self.users[1], "3" * 48, self.source(str(uuid.uuid4())),
        )
        later_replay = self.create_run(
            self.users[1], "4" * 48, self.source(request_id="12345678-4321-4321-4321-cba987654321"),
        )
        self.assertEqual(first, replay)
        self.assertNotEqual(first, different_act)
        self.assertEqual(first, later_replay)
        with session_scope() as db:
            identity = kad_operations.source_identity(self.source())
            self.assertEqual(db.scalar(select(func.count()).select_from(Task).join(KadSourceRun).where(
                KadSourceRun.source_identity_sha256 == identity
            )), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(KadImportRequestReceipt).where(
                KadImportRequestReceipt.user_id.in_(self.users)
            )), 4)
            self.assertEqual(db.scalar(select(func.count()).select_from(KadSourceRun).where(
                KadSourceRun.source_identity_sha256 == identity
            )), 1)
            owner_history = bulk.personal_kad_history_page(db, self.users[0], page=1)
            replay_history = bulk.personal_kad_history_page(db, self.users[1], page=1)
            self.assertEqual([act["task_id"] for act in owner_history["acts"]], [first])
            self.assertEqual([act["task_id"] for act in replay_history["acts"]], [first, different_act])
            self.assertGreater(replay_history["acts"][0]["received_at"], owner_history["acts"][0]["received_at"])
            with patch.object(bulk, "INTAKE_HISTORY_PAGE_SIZE", 1):
                older = bulk.personal_kad_history_page(db, self.users[1], page=2)
            self.assertEqual((older["page"], older["pages"]), (2, 2))
            self.assertEqual([act["task_id"] for act in older["acts"]], [different_act])

    def test_existing_assignment_is_found_only_through_one_earlier_version_of_the_same_pdf(self) -> None:
        source = self.source()
        case = source["caseNumber"]
        first = self.create_run(self.users[0], "1" * 48, source)
        second = self.create_run(self.users[0], "2" * 48, source, reprocess=True)
        third = self.create_run(self.users[0], "3" * 48, source, reprocess=True)
        other_act = self.create_run(self.users[0], "4" * 48, self.source(str(uuid.uuid4())))
        user = self.users[0]
        with session_scope() as db:
            def assignment_for(task_id):
                card = DebtorCardDraft(display_name="Synthetic Reviewed Debtor", source_task_id=task_id,
                                       preparation_state="reviewed", created_by_id=user, updated_by_id=user)
                db.add(card)
                db.flush()
                draft = AssignmentDraft(debtor_card_id=card.id, source_task_id=task_id,
                                        case_number=case, created_by_id=user, updated_by_id=user)
                db.add(draft)
                db.flush()
                return draft.id

            expected = assignment_for(first)
            assignment_for(other_act)
            self.assertEqual(kad_operations.previous_assignment_for_run(db, third, case), expected)
            self.assertIsNone(kad_operations.previous_assignment_for_run(db, other_act, case))
            self.assertIsNone(kad_operations.previous_assignment_for_run(db, third, "А99-999/2026"))
            assignment_for(second)
            self.assertIsNone(kad_operations.previous_assignment_for_run(db, third, case))

    def test_existing_assignment_with_a_reused_reviewed_card_is_found_on_pdf_reprocess(self) -> None:
        source = self.source()
        case = source["caseNumber"]
        first = self.create_run(self.users[0], "1" * 48, source)
        second = self.create_run(self.users[0], "2" * 48, source, reprocess=True)
        user = self.users[0]
        with session_scope() as db:
            card = DebtorCardDraft(display_name="Synthetic Reviewed Debtor", preparation_state="reviewed",
                                   created_by_id=user, updated_by_id=user)
            db.add(card)
            db.flush()
            draft = AssignmentDraft(debtor_card_id=card.id, source_task_id=first, case_number=case,
                                    created_by_id=user, updated_by_id=user, values={})
            db.add(draft)
            db.flush()
            self.assertIsNone(kad_operations.previous_assignment_for_run(db, second, case))

            draft.values = {"_office_handoff": True}
            draft.version += 1
            db.flush()
            self.assertEqual(kad_operations.previous_assignment_for_run(db, second, case), draft.id)

    def _approve_entity_run(self, db, actor, task_id, fields):
        task = db.get(Task, task_id)
        self.assertTrue(tasks.claim_unleased_task(db, task))
        task.scenario = "entity_review"
        tasks.transition_task_status(task, TaskStatus.needs_review)
        task.case_number = self.source()["caseNumber"]
        task.values = {**fields, "entity_kind": "legal_entity", "case_number": self.source()["caseNumber"],
                       "doc_date": "10.02.2026", "court": "Арбитражный суд Учебной области"}
        db.flush()
        tasks.approve(db, task, actor)

    def test_staff_racing_two_kad_generations_share_one_assignment_but_distinct_acts_do_not(self):
        owner, colleague = self.users
        source = self.source()
        first = self.create_run(owner, "1" * 48, source)
        second = self.create_run(colleague, "2" * 48, source, reprocess=True)
        other = self.create_run(colleague, "3" * 48, self.source(str(uuid.uuid4())))
        prefix = f"99{first % 10000000:07d}"
        inn = next(prefix + digit for digit in "0123456789" if valid_inn(prefix + digit))
        fields = {"legal_name": "ООО «Учебная организация»", "inn": inn}
        with session_scope() as db:
            card = assignments.create_manual_debtor_card(db, owner, "legal_entity")
            assignments.update_debtor_card(db, card.id, owner, card.version, fields, confirm=True)
            card_id = card.id
            for actor, task_id in ((owner, first), (colleague, second), (colleague, other)):
                self._approve_entity_run(db, actor, task_id, fields)

        barrier = threading.Barrier(2)
        def create(actor, task_id):
            with session_scope() as db:
                token = tasks.review_token(db.get(Task, task_id))
                if task_id != other:
                    barrier.wait(timeout=5)
                draft = assignments.create_assignment_draft(
                    db, card_id, actor, source_task_id=task_id, office_handoff=True,
                    source_review_token=token, initial_status="awaiting_information",
                )
                return draft.id, draft.source_task_id, draft.created_by_id

        with ThreadPoolExecutor(2) as pool:
            one, two = pool.map(create, self.users, (first, second))
        self.assertEqual(one, two)
        self.assertIn(one[1:], {(first, owner), (second, colleague)})
        self.assertNotEqual(create(colleague, other)[0], one[0])
        losing_task = second if one[1] == first else first
        for model, record_id in ((Task, one[1]), (AssignmentDraft, one[0])):
            with session_scope() as editor, session_scope() as db:
                editor.scalar(select(model).where(model.id == record_id).with_for_update())
                with self.assertRaisesRegex(assignments.DraftConflict, "изменяются"):
                    assignments.assignment_from_other_intake(db, db.get(Task, losing_task), card_id, lock=True)
        with session_scope() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(AssignmentDraft).where(
                AssignmentDraft.source_task_id.in_([first, second, other]),
            )), 2)

    def test_concurrent_generations_without_inn_cannot_create_competing_debtors(self):
        first = self.create_run(self.users[0], "1" * 48, self.source())
        second = self.create_run(self.users[1], "2" * 48, self.source(), reprocess=True)
        with session_scope() as db:
            for actor, task_id in zip(self.users, (first, second)):
                self._approve_entity_run(db, actor, task_id, {"legal_name": "ООО «Учебная организация»"})
        barrier = threading.Barrier(2)
        def create(actor, task_id):
            with session_scope() as db:
                barrier.wait(timeout=5)
                try:
                    return assignments.create_debtor_card_from_task(db, task_id, actor).id
                except assignments.DuplicateDraft:
                    return None

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(create, self.users, (first, second)))
        self.assertEqual(results.count(None), 1)
        with session_scope() as db:
            loser, winner = (first, second) if results[0] is None else (second, first)
            self.assertEqual(assignments.kad_work_for_review(db, db.get(Task, loser)), winner)
            self.assertTrue(assignments.debtor_duplicate_on_replay(db, db.get(Task, loser)))
            self.assertFalse(assignments.debtor_duplicate_on_replay(db, db.get(Task, winner)))
            self.assertIsNone(assignments.reviewed_debtor_match(db, db.get(Task, loser)))
            self.assertEqual(db.scalar(select(func.count()).select_from(DebtorCardDraft).where(
                DebtorCardDraft.source_task_id.in_([first, second]),
            )), 1)

    def test_rejected_unedited_applicant_allows_rerun_without_reactivating_old_work(self):
        actor = self.users[0]
        first = self.create_run(actor, "1" * 48, self.source())
        second = self.create_run(actor, "2" * 48, self.source(), reprocess=True)
        # A committed applicant forbids downgrade in the shared restore drill.
        with SessionLocal() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            tasks.transition_task_status(task, TaskStatus.needs_review)
            task.case_number = self.source()["caseNumber"]
            draft = AssignmentDraft(
                source_task_id=first, source_role="applicant", case_number=task.case_number,
                status="awaiting_information", values={"applicant": "Synthetic Applicant"},
                created_by_id=actor, updated_by_id=actor,
            )
            db.add(draft)
            db.flush()
            draft_id = draft.id
            self._approve_entity_run(db, actor, second, {"legal_name": "ООО «Учебная организация»"})
            with self.assertRaises(assignments.DuplicateDraft):
                assignments.create_debtor_card_from_task(db, second, actor)
            tasks.reject(db, task, actor)
            db.flush()
            card = assignments.create_debtor_card_from_task(db, second, actor)
            with self.assertRaisesRegex(assignments.DraftNotReady, "отклонено"):
                assignments.bind_applicant_assignment_debtor(db, draft_id, card.id, actor, 1)
            with self.assertRaisesRegex(assignments.DraftNotReady, "отклонено"):
                assignments.update_assignment_draft(db, draft_id, actor, 1, "", {}, "draft")
            self.assertEqual(db.get(AssignmentDraft, draft_id).version, 1)
            db.rollback()

    def test_finishing_a_kad_assignment_rechecks_the_reused_debtor_after_an_edit(self) -> None:
        source = self.source()
        task_id = self.create_run(self.users[0], "1" * 48, source)
        card_values = {"legal_name": "ООО «Учебная организация»", "inn": "9900012340", "ogrn": "1999900000000"}
        with session_scope() as db:
            task = db.get(Task, task_id)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            task.scenario = "entity_review"
            tasks.transition_task_status(task, TaskStatus.needs_review)
            task.values = {**card_values, "entity_kind": "legal_entity", "case_number": source["caseNumber"],
                           "doc_date": "10.02.2026", "court": "Арбитражный суд Учебной области"}
            db.flush()
            tasks.approve(db, task, self.users[0])
            card = assignments.create_manual_debtor_card(db, self.users[0], "legal_entity")
            assignments.update_debtor_card(db, card.id, self.users[0], card.version, card_values, confirm=True)
            draft = assignments.create_assignment_draft(
                db, card.id, self.users[0], source_task_id=task.id,
                source_review_token=tasks.review_token(task), office_handoff=True, initial_status="awaiting_information",
            )
            card_id, draft_id, draft_version = card.id, draft.id, draft.version
            completion = {**draft.values, "workflow_mode": "refusal", "outgoing_number": "17",
                          "protocol_number": "4", "protocol_item_number": "2", "protocol_date": "20.02.2026"}

        with session_scope() as db:
            card = db.get(DebtorCardDraft, card_id)
            assignments.update_debtor_card(db, card.id, self.users[1], card.version,
                                           {**card_values, "inn": "9900098764"}, confirm=True)

        with session_scope() as db:
            with self.assertRaisesRegex(assignments.DraftNotReady, "реквизиты должника"):
                assignments.update_assignment_draft(
                    db, draft_id, self.users[0], draft_version, source["caseNumber"], completion, "ready_for_review",
                )
            draft = db.get(AssignmentDraft, draft_id)
            self.assertEqual((draft.status, draft.version), ("awaiting_information", draft_version))
            self.assertFalse(draft.values["outgoing_number"])

        with session_scope() as db:
            card = db.get(DebtorCardDraft, card_id)
            assignments.update_debtor_card(db, card.id, self.users[1], card.version,
                                           {**card_values, "legal_name": "ООО «Учебная организация 2»"}, confirm=True)
            result = assignments.update_assignment_draft(
                db, draft_id, self.users[0], draft_version, source["caseNumber"], completion, "ready_for_review",
            )
            self.assertEqual((result.status, result.version), ("ready_for_review", draft_version + 1))
            self.assertEqual(result.values["outgoing_debtor_card_id"], str(card_id))

    def test_closed_notice_offers_full_act_and_blocks_useless_stored_retry(self):
        owner = self.users[0]
        task_id = self.create_run(owner, "a" * 48, self.source())
        with session_scope() as db:
            self.assertTrue(leases.fail_ocr(db, leases.claim_ocr(db, task_id), "ClosedHearingNotice",
                                            employee_message=kad_import.CLOSED_NOTICE))
        actor = SimpleNamespace(id=owner, full_name="Synthetic", is_active=True, sro_login="")
        url = f"/tasks/{task_id}"
        with (patch.dict(app.dependency_overrides, {current_user: lambda: actor}),
              TestClient(app, follow_redirects=False, headers={"Origin": "http://testserver"}) as client,
              patch("app.api.routes_kad_import.read_document") as read):
            self.assertIn("Закрытое заседание", client.get("/intake-history?source=kad&view=problem").text)
            page = client.get(url).text
            self.assertIn("Загрузить полный акт", page)
            self.assertNotIn("Распознать этот PDF заново", page)
            self.assertNotIn("ошибк", page.lower())
            self.assertIn("unavailable", client.post(url + "/retry-kad-pdf", data={"employee": owner}).headers["location"])
            read.assert_not_called()

    def test_recovery_rechecks_receipts_queue_leases_and_backoff(self):
        from app.db.models import JobOutbox, TaskLease
        from app.services import outbox
        from app.workers import queues

        ids = [self.create_run(self.users[0], str(i) * 48, self.source(str(uuid.uuid4()))) for i in range(8)]
        lost, active, running, crashed, delayed, ready, terminal, tampered = ids
        with session_scope() as db:
            now = db.scalar(select(func.clock_timestamp()))
            for task_id in ids:
                db.get(Task, task_id).created_at = now - timedelta(minutes=5)
            for task_id in (running, crashed, terminal):
                claim = leases.claim_ocr(db, task_id)
                self.assertIsNotNone(claim)
            self.assertTrue(leases.fail_ocr(db, claim, "synthetic"))
            db.get(TaskLease, crashed).lease_until = now - timedelta(seconds=1)
            for task_id in (terminal, delayed, ready):
                intent = outbox.create_intake_intent(
                    db, task_id=task_id, operation_id=db.get(Task, task_id).intake_operation_id, job_kind="ocr")
                if task_id == delayed:
                    db.get(JobOutbox, intent).available_at = now + timedelta(minutes=5)
            task = db.get(Task, tampered)
            task.recognized = {kad_import.SOURCE_KEY: {**task.recognized[kad_import.SOURCE_KEY], "sha256": "a" * 64}}
        with (patch.object(queues, "active_ocr_task_ids", return_value={active}) as check,
              patch.object(queues, "enqueue_recognize") as enqueue, session_scope() as db):
            check.side_effect = queues.QueueUnavailable("offline")
            with self.assertRaises(queues.QueueUnavailable):
                leases.recover_deliveries(db, lost - 1)
            enqueue.assert_not_called()
            check.side_effect = None
            leases.recover_deliveries(db, lost - 1)
            self.assertCountEqual([call.args[0] for call in enqueue.call_args_list], [lost, crashed, ready])
            self.assertIsNone(db.get(JobOutbox, intent))
            self.assertEqual(list(db.scalars(select(JobOutbox.task_id).where(
                JobOutbox.task_id.in_(ids)))), [delayed])
            self.assertEqual(db.get(Task, terminal).status, TaskStatus.failed)
            self.assertEqual(leases.claim_ocr(db, crashed).attempt, 2)
            self.assertIsNone(leases.claim_ocr(db, crashed))

    def test_current_kad_helper_ocr_claims_shared_upload_origin_in_both_worker_modes(self) -> None:
        with session_scope() as db:
            db.get(Document, self.document_id).source = IntakeSource.upload
        task_id = self.create_run(self.users[0], "d" * 48, self.source())

        with session_scope() as db:
            self.assertIn(task_id, leases.reconcilable_ocr_task_ids(db))
            self.assertIsNotNone(leases.claim_ocr(db, task_id))
            db.rollback()
        with session_scope() as db:
            task = db.get(Task, task_id)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertEqual(db.get(Document, self.document_id).source, IntakeSource.upload)

    def test_same_hash_different_selected_act_stays_separate_and_reprocess_keeps_lineage(self) -> None:
        original = self.create_run(self.users[0], "4" * 48, self.source())
        different_act_same_pdf_bytes = self.create_run(
            self.users[1], "5" * 48, self.source(str(uuid.uuid4())),
        )
        replayed = self.create_run(self.users[1], "6" * 48, self.source(), reprocess=True)
        self.assertNotEqual(original, different_act_same_pdf_bytes)
        self.assertNotEqual(original, replayed)
        with session_scope() as db:
            child = db.scalar(select(KadSourceRun).where(KadSourceRun.task_id == replayed))
            parent = db.get(KadSourceRun, child.parent_run_id)
            self.assertEqual(child.generation, 2)
            self.assertEqual(parent.task_id, original)
            child_task = db.get(Task, replayed)
            source = child_task.recognized[kad_import.SOURCE_KEY]
            self.assertEqual(source["run_generation"], 2)
            self.assertEqual(source["reprocessed_from_task_id"], original)
            self.assertEqual(source["run_reason"], "requested_reprocess")

    def test_inspection_replays_verified_dates_and_requires_a_choice_for_changed_bytes(self):
        inspection = {**self.source(), "selectionReason": kad_import.OFFICE_INSPECTION}
        first = self.create_run(self.users[0], "1" * 48, inspection)
        with session_scope() as db:
            task = db.get(Task, first)
            task.recognized = {**task.recognized,
                               "case_number": {"value": inspection["caseNumber"]},
                               "doc_date": {"value": "10.02.2026"}}
            task.values = {"doc_date": "11.02.2026"}

        def dated(date):
            return {**self.source(), "actDate": date,
                    "candidates": [{**self.source()["candidates"][0], "actDate": date}]}

        self.assertEqual(self.create_run(self.users[1], "2" * 48, dated("2026-02-10")), first)
        with self.assertRaises(kad_operations.KadSourceConflict):
            self.create_run(self.users[1], "3" * 48, dated("2026-02-11"))
        with self.assertRaises(kad_operations.KadSourceConflict):
            self.create_run(self.users[1], "4" * 48, inspection, reprocess=True)
        self.assertEqual(self.create_run(self.users[1], "5" * 48, inspection), first)
        with self.assertRaisesRegex(kad_operations.KadSourceConflict, "изменился"):
            with session_scope() as db:
                kad_operations.begin_import(
                    db, user_id=self.users[1], request_key=self.key_prefix + "6" * 16,
                    manifest_sha256=tasks.intake_manifest("kad_browser", ["f" * 64]),
                    source=inspection, reprocess=False,
                )
        with SessionLocal() as db:
            original = db.get(Task, first).recognized[kad_import.SOURCE_KEY]
            self.assertNotIn("actDate", original)
            self.assertEqual(original["selectionReason"], kad_import.OFFICE_INSPECTION)
            self.assertIsNone(kad_operations.newer_review_for_run(db, first))

    def test_changed_bytes_for_same_selected_source_create_linked_version(self) -> None:
        original = self.create_run(self.users[0], "7" * 48, self.source())
        with session_scope() as db:
            decision = kad_operations.begin_import(
                db,
                user_id=self.users[1],
                request_key=self.key_prefix + "8" * 16,
                manifest_sha256=tasks.intake_manifest("kad_browser", ["f" * 64]),
                source=self.source(),
                reprocess=False,
            )
            self.assertTrue(decision.is_new)
            self.assertEqual(decision.generation, 2)
            self.assertEqual(decision.parent_task_id, original)
            self.assertFalse(decision.request_receipt.reprocess)
            self.assertEqual(decision.run_reason, "changed_pdf")
            parent = db.get(Task, original)
            self.assertEqual(parent.document.content_hash, hashlib.sha256(self.pdf_bytes).hexdigest())
            db.rollback()

    def test_same_selected_url_with_conflicting_case_claim_is_rejected_even_for_reprocess(self) -> None:
        self.create_run(self.users[0], "b" * 48, self.source())
        conflicting = self.source() | {"caseNumber": "А40-98765/2026"}
        conflicting = kad_import.validate_source(conflicting)
        digest = hashlib.sha256(self.pdf_bytes).hexdigest()
        with session_scope() as db:
            with self.assertRaises(kad_operations.KadSourceConflict):
                kad_operations.begin_import(
                    db,
                    user_id=self.users[1],
                    request_key=self.key_prefix + "c" * 16,
                    manifest_sha256=tasks.intake_manifest("kad_browser", [digest]),
                    source=conflicting,
                    reprocess=True,
                )
            db.rollback()

    def test_two_staff_racing_same_source_create_one_task(self) -> None:
        start = threading.Barrier(2)

        def submit(user_id: int, key: str) -> int:
            start.wait(timeout=10)
            return self.create_run(user_id, key, self.source())

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda args: submit(*args),
                [(self.users[0], "9" * 48), (self.users[1], "a" * 48)],
            ))
        self.assertEqual(results[0], results[1])
        with session_scope() as db:
            identity = kad_operations.source_identity(self.source())
            self.assertEqual(db.scalar(select(func.count()).select_from(Task).join(KadSourceRun).where(
                KadSourceRun.source_identity_sha256 == identity
            )), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(KadSourceRun).where(
                KadSourceRun.source_identity_sha256 == identity
            )), 1)

    def test_correcting_a_failed_pdf_date_check_creates_a_linked_run_without_rewriting_receipts(self) -> None:
        dated = self.source()
        dated["candidates"][0]["actDate"] = "2026-02-12"
        dated["actDate"] = "2026-02-12"
        check = kad_import.validate_source({
            **dated, "actDate": "2026-02-10", "selectionReason": kad_import.PDF_DATE_CHECK,
        })
        first = self.create_run(self.users[0], "1" * 48, check)
        with self.assertRaises(kad_operations.KadSourceConflict):
            self.create_run(self.users[1], "2" * 48, dated)
        with session_scope() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, "Synthetic date mismatch"))
        with self.assertRaises(kad_operations.KadSourceConflict):
            self.create_run(self.users[1], "2" * 48, {**dated, "caseNumber": "А40-98765/2026"})
        second = self.create_run(self.users[1], "2" * 48, dated)
        self.assertNotEqual(second, first)
        self.assertEqual(self.create_run(self.users[0], "1" * 48, check), first)
        self.assertEqual(self.create_run(self.users[1], "3" * 48, dated), second)
        with session_scope() as db:
            original = db.get(Task, first)
            corrected = db.get(Task, second)
            self.assertEqual(original.status, TaskStatus.failed)
            self.assertEqual(original.recognized[kad_import.SOURCE_KEY]["actDate"], "2026-02-10")
            source = corrected.recognized[kad_import.SOURCE_KEY]
            self.assertEqual(source["actDate"], "2026-02-12")
            self.assertEqual(source["run_generation"], 2)
            self.assertEqual(source["reprocessed_from_task_id"], first)

    def test_explicit_pdf_date_check_can_correct_an_ordinary_ocr_date_mismatch(self) -> None:
        dated = self.source()
        dated["candidates"][0]["actDate"] = "2026-02-12"
        dated["actDate"] = "2026-02-12"
        check = kad_import.validate_source({
            **dated, "actDate": "2026-02-10", "selectionReason": kad_import.PDF_DATE_CHECK,
        })
        first = self.create_run(self.users[0], "1" * 48, dated)
        with session_scope() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, kad_import.ACT_DATE_MISMATCH))
        checked = self.create_run(self.users[0], "2" * 48, check)
        with session_scope() as db:
            source = db.get(Task, checked).recognized[kad_import.SOURCE_KEY]
            self.assertEqual(source["run_generation"], 2)
            self.assertEqual(source["reprocessed_from_task_id"], first)
            self.assertEqual(source["selectionReason"], kad_import.PDF_DATE_CHECK)
            self.assertEqual(source["run_reason"], "corrected_pdf_date")

    def test_stored_date_check_reuses_the_canonical_correction_and_fences_a_stale_parent(self) -> None:
        source = self.source()
        source["actDate"] = "2026-02-09"
        source["selectionReason"] = kad_import.PDF_DATE_CHECK
        source["candidates"][0]["actDate"] = "2026-02-10"
        first = self.create_run(self.users[0], "1" * 48, source)
        with session_scope() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, kad_import.ACT_DATE_MISMATCH))

        corrected = kad_import.validate_source({
            **source, "actDate": "2026-02-10", "selectionReason": kad_import.STORED_PDF_DATE_CHECK,
        }, allow_stored_pdf=True)
        # A local correction must use the exact bytes recorded for its parent.
        with patch.object(self, "pdf_bytes", PDF_BYTES + b"different bytes"):
            with self.assertRaises(kad_operations.KadSourceConflict):
                self.create_run(self.users[0], "5" * 48, corrected, correction_of=first)
        second = self.create_run(self.users[0], "2" * 48, corrected, correction_of=first)
        self.assertNotEqual(second, first)
        self.assertEqual(self.create_run(self.users[0], "2" * 48, corrected, correction_of=first), second)
        self.assertEqual(self.create_run(self.users[1], "3" * 48, corrected, correction_of=first), second)

        with session_scope() as db:
            task = db.get(Task, second)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, kad_import.ACT_DATE_MISMATCH))
        another_date = {**corrected, "actDate": "2026-02-11"}
        with self.assertRaises(kad_operations.KadSourceConflict):
            self.create_run(self.users[1], "4" * 48, another_date, correction_of=first)

        with SessionLocal() as db:
            self.assertEqual(db.get(Task, first).recognized[kad_import.SOURCE_KEY]["actDate"], "2026-02-09")
            stored = db.get(Task, second).recognized[kad_import.SOURCE_KEY]
            self.assertEqual(stored["actDate"], "2026-02-10")
            self.assertEqual(stored["reprocessed_from_task_id"], first)
            self.assertEqual(db.scalar(select(func.count()).select_from(KadSourceRun).where(
                KadSourceRun.source_identity_sha256 == kad_operations.source_identity(source),
            )), 2)

    def test_an_earlier_date_mismatch_links_to_the_latest_check_for_the_same_act(self) -> None:
        source = self.source()
        source["actDate"] = "2026-02-09"
        source["selectionReason"] = kad_import.PDF_DATE_CHECK
        earlier = self.create_run(self.users[0], "1" * 48, source)
        middle = earlier
        for key, date in (("2", "2026-02-10"), ("3", "2026-02-11")):
            with session_scope() as db:
                task = db.get(Task, middle)
                self.assertTrue(tasks.claim_unleased_task(db, task))
                self.assertTrue(tasks.fail(db, task, kad_import.ACT_DATE_MISMATCH))
            correction = {**source, "actDate": date, "selectionReason": kad_import.STORED_PDF_DATE_CHECK}
            middle = self.create_run(self.users[0], key * 48, correction, correction_of=middle)
        latest = middle
        with session_scope() as db:
            task = db.get(Task, latest)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, kad_import.ACT_DATE_MISMATCH))
        self.create_run(self.users[0], "4" * 48, self.source(str(uuid.uuid4())))

        actor = SimpleNamespace(id=self.users[1], login="synthetic", full_name="Synthetic staff")
        with patch.dict(app.dependency_overrides, {current_user: lambda: actor}), TestClient(app) as client:
            old_page = client.get(f"/tasks/{earlier}?registry=assignments")
            self.assertEqual(old_page.status_code, 200)
            self.assertIn(f'href="http://testserver/tasks/{latest}?registry=assignments"', old_page.text)
            self.assertIn("Открыть последнее задание по акту", old_page.text)
            self.assertNotIn('id="stored-kad-act-date"', old_page.text)
            self.assertIn('id="source-heading"', old_page.text)
            latest_page = client.get(f"/tasks/{latest}")
            self.assertEqual(latest_page.status_code, 200)
            self.assertNotIn('id="stored-kad-act-date"', latest_page.text)
            self.assertEqual(client.post(f"/tasks/{latest}/check-stored-kad-date",
                data={"employee": actor.id, "act_date": "2026-02-12"},
                headers={"Origin": "http://testserver"}).status_code, 404)
            actor.id = self.users[0]
            self.assertIn('id="stored-kad-act-date"', client.get(f"/tasks/{latest}").text)

    def test_failed_pdf_retry_reuses_verified_bytes_and_retires_the_old_error(self):
        owner, colleague = self.users
        source = {**self.source(), "selectionReason": kad_import.OFFICE_INSPECTION}
        first = self.create_run(owner, "1" * 48, source)
        with session_scope() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, kad_import.MISMATCH_MESSAGES["case"]))
        actor = SimpleNamespace(id=owner, full_name="Synthetic staff", is_active=True, sro_login="")
        url = f"/tasks/{first}"
        with (patch.dict(app.dependency_overrides, {current_user: lambda: actor}),
              TestClient(app, follow_redirects=False, headers={"Origin": "http://testserver"}) as client,
              patch("app.api.routes_kad_import.read_document") as read,
              patch("app.services.outbox.dispatch_required")):
            queue = client.get("/intake-history?source=kad&view=problem").text
            self.assertIn("Открыть задание", queue)
            self.assertNotIn(kad_import.MISMATCH_MESSAGES["case"], queue)
            page = client.get(url).text
            self.assertIn(kad_import.MISMATCH_MESSAGES["case"], page)
            self.assertIn('name="kad_manual_pick" checked hidden', client.get(f"/debtors/intake?choose_act_for={first}").text)
            self.assertIn("Распознать этот PDF заново", page)
            self.assertIn("Создать карточку вручную", page)
            self.assertNotIn('id="review-form"', page)
            actor.id = colleague
            self.assertEqual(client.post(url + "/retry-kad-pdf", data={"employee": owner}).status_code, 409)
            self.assertEqual(client.post(url + "/retry-kad-pdf", data={"employee": actor.id}).status_code, 404)
            self.assertEqual(client.post(url + "/close-kad-error", data={"employee": actor.id}).status_code, 409)
            read.assert_not_called()
            actor.id = owner
            read.side_effect = ValueError()
            self.assertIn("missing_pdf", client.post(url + "/retry-kad-pdf", data={"employee": actor.id}).headers["location"])
            read.side_effect = None
            read.return_value = (self.pdf_bytes, "application/pdf", ".pdf")
            retry = client.post(url + "/retry-kad-pdf", data={"employee": actor.id})
            self.assertEqual(retry.status_code, 303)
            self.assertEqual(client.post(url + "/retry-kad-pdf", data={"employee": actor.id}).headers["location"], retry.headers["location"])
            child = int(retry.headers["location"].split("/")[-1])
            self.assertNotEqual(first, child)
            self.assertIn("Открыть последнее задание", client.get(url).text)
            with session_scope() as db:
                self.assertEqual(bulk.personal_kad_stage(db, owner, first), "previous")
                self.assertEqual(bulk.personal_kad_stage(db, owner, child), "processing")
                self.assertEqual(db.get(Task, first).status, TaskStatus.failed)
                self.assertEqual(db.get(Task, child).document_id, self.document_id)
                self.assertEqual(db.get(Task, child).recognized[kad_import.SOURCE_KEY]["reprocessed_from_task_id"], first)
                self.assertEqual(db.scalar(select(func.count()).select_from(KadSourceRun)
                                           .where(KadSourceRun.task_id.in_([first, child]))), 2)

    def test_another_employees_retry_only_retires_my_error_after_personal_receipt(self):
        owner, colleague = self.users
        source = self.source()
        first = self.create_run(owner, "1" * 48, source)
        with session_scope() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, kad_import.MISMATCH_MESSAGES["case"]))
        second = self.create_run(colleague, "2" * 48, source, reprocess=True)
        with session_scope() as db:
            self.assertEqual(bulk.personal_kad_stage(db, owner, first), "problem")
        self.assertEqual(self.create_run(owner, "3" * 48, source), second)
        with session_scope() as db:
            self.assertEqual(bulk.personal_kad_stage(db, owner, first), "previous")

    def test_closing_an_ocr_failure_is_personal_idempotent_and_preserves_history(self):
        owner, colleague = self.users
        source = self.source()
        first = self.create_run(owner, "1" * 48, source)
        self.assertEqual(first, self.create_run(colleague, "2" * 48, source))
        with session_scope() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, "Document recognition failed (TimeoutError)"))
        actor = SimpleNamespace(id=owner, full_name="Synthetic staff", is_active=True, sro_login="")
        url = f"/tasks/{first}"
        with (patch.dict(app.dependency_overrides, {current_user: lambda: actor}),
              TestClient(app, follow_redirects=False, headers={"Origin": "http://testserver"}) as client):
            page = client.get(url).text
            self.assertIn("Не хватило времени", page)
            self.assertNotIn("TimeoutError", page)
            for _ in range(2):
                result = client.post(url + "/close-kad-error", data={"employee": actor.id})
                self.assertEqual(result.status_code, 303)
            self.assertIn("Задание закрыто", client.get(result.headers["location"]).text)
            self.assertIn("Закрыто сотрудником", client.get("/intake-history?source=kad&view=closed").text)
            self.assertIn("Распознать этот PDF заново", client.get(url).text)
        with session_scope() as db:
            self.assertEqual(bulk.personal_kad_stage(db, owner, first), "closed")
            self.assertEqual(bulk.personal_kad_stage(db, colleague, first), "problem")
            self.assertEqual(db.get(Task, first).status, TaskStatus.failed)
            self.assertIsNotNone(db.get(KadFailureClosure, (owner, first)).closed_at)
            self.assertIsNone(db.get(KadFailureClosure, (colleague, first)))

    def test_same_date_caption_retry_reuses_stored_bytes_and_one_generation(self) -> None:
        prior = {**self.source(), "actDate": "2026-02-09", "selectionReason": kad_import.PDF_DATE_CHECK}
        first = self.create_run(self.users[0], "1" * 48, prior)
        with session_scope() as db:
            task = db.get(Task, first)
            self.assertTrue(tasks.claim_unleased_task(db, task))
            self.assertTrue(tasks.fail(db, task, kad_import.ACT_DATE_CAPTION_UNVERIFIED))
        source = kad_import.validate_source({**prior, "selectionReason": kad_import.STORED_PDF_DATE_CHECK},
                                            allow_stored_pdf=True)
        with patch.object(self, "pdf_bytes", PDF_BYTES + b"different bytes"):
            with self.assertRaises(kad_operations.KadSourceConflict):
                self.create_run(self.users[0], "5" * 48, source, reprocess=True, correction_of=first)
        second = self.create_run(self.users[0], "2" * 48, source, reprocess=True, correction_of=first)
        self.assertNotEqual(second, first)
        self.assertEqual(self.create_run(self.users[0], "2" * 48, source, reprocess=True, correction_of=first), second)
        with self.assertRaises(kad_operations.KadSourceConflict):
            self.create_run(self.users[1], "3" * 48, source, reprocess=True, correction_of=first)
        with SessionLocal() as db:
            original = db.get(Task, first)
            rechecked = db.get(Task, second)
            self.assertEqual(original.error, kad_import.ACT_DATE_CAPTION_UNVERIFIED)
            self.assertEqual(original.document_id, rechecked.document_id)
            receipt = rechecked.recognized[kad_import.SOURCE_KEY]
            self.assertEqual(receipt["actDate"], prior["actDate"])
            self.assertEqual(receipt["reprocessed_from_task_id"], first)
            self.assertEqual(receipt["run_generation"], 2)
            self.assertEqual(receipt["run_reason"], "requested_reprocess")
