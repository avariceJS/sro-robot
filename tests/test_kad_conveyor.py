from contextlib import nullcontext
from datetime import date
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urljoin

from openpyxl import load_workbook

from app.db.models import TaskStatus, Task
from app.services import kad_excel, kad_queue, kad_review, tasks
from app.workers import queues
from sro_robot.core import deepseek, person_checks
from tests.test_deepseek_recognition import fields

CASE = "А41-12345/2026"
NAME = "Тестов Иван Иванович"
ADDR = "г. Тестовый, ул. Садовая, д. 4, кв. 8"
TEXT = f"ОПРЕДЕЛЕНИЕ\nДело № {CASE}\n10.02.2026\nДолжник: {NAME}, ИНН 990000000041, адрес регистрации: {ADDR}."
DATA = fields(
    last_name=("Тестов", NAME), first_name=("Иван", NAME), middle_name=("Иванович", NAME),
    case_number=(CASE, CASE), doc_date=("10.02.2026", "10.02.2026"), inn=("990000000041", "ИНН 990000000041"),
    address=(ADDR, ADDR), address_kind=("registration", "адрес регистрации"),
)
URL = urljoin(tasks.Config.base_url, "/register/person_card.aspx?id=synthetic")


class ConveyorTests(unittest.TestCase):
    def test_only_model_uncertainty_requests_an_independent_second_pass(self):
        remote = deepseek.DeepSeek("synthetic", deepseek.ocr.OcrBudget())
        card = deepseek._to_card(DATA, [TEXT])
        with patch.object(remote, "_extract", return_value=DATA) as call:
            remote._check_person(card, [], [TEXT], CASE)
            call.assert_not_called()
            self.assertFalse(card.review_check["issues"])
            card.address.value = ADDR.split(", кв.")[0]
            remote._check_person(card, [], [TEXT], CASE)
            call.assert_not_called()
            self.assertEqual(card.review_check["issues"], ["address"])
            remote._check_person(card, [], [TEXT], CASE, uncertain=True)
            call.assert_called_once()
            self.assertEqual(len(call.call_args.args[0]), 1)
            self.assertEqual(card.review_check["differences"], ["address"])
            self.assertEqual(card.review_check["issues"], ["address", "conflict"])
            self.assertNotEqual(card.address.value, ADDR)
        with patch.object(remote, "_extract", side_effect=deepseek.DeepSeekUnavailable("timeout")):
            card = deepseek._to_card(DATA, [TEXT])
            remote._check_person(card, [], [TEXT], CASE, ("2026-03-10",), uncertain=True)
            self.assertEqual(card.review_check["issues"], ["date"])
            self.assertEqual(card.review_check["second"], "unavailable")
            self.assertEqual(card.fio, NAME)
        card.raw_text = TEXT.replace(ADDR, "123456, " + ADDR)
        card.address_kind.value = "actual"
        self.assertTrue({"address", "kind"} <= set(person_checks.issues(card, CASE)))
        card.last_name.value = "Тестов (Пробный)"
        card.inn.value = "990000000042"
        self.assertTrue({"name", "inn", "role", "case"} <= set(person_checks.issues(card, "А41-2/2026")))

    def test_missing_debtor_proof_gives_one_tip_and_keeps_each_source_check(self):
        issues = ["role", "name", "inn", "address", "kind", "date"]
        report = kad_review.report(SimpleNamespace(values={}, recognized={"_review_check_v1": {"issues": issues}}))
        self.assertTrue(report["check_owner"])
        self.assertEqual(report["focus"], ["дату акта"])
        self.assertEqual(report["reasons"], [person_checks.LABELS[key] for key in issues])
        self.assertEqual(kad_review.report(SimpleNamespace(values={}, recognized={}))["focus"], [])

    def test_excel_dates_and_safe_links(self):
        book = load_workbook(BytesIO(kad_excel.workbook()))
        book.active.append([CASE, date(2026, 2, 10)])
        book.active.append(["А41-2/2026", None])
        def read():
            stream = BytesIO()
            book.save(stream)
            return kad_excel.read(stream.getvalue())
        self.assertEqual(kad_queue.parse_rows(read()), [
            {"caseNumber": CASE, "actDate": "2026-02-10"}, {"caseNumber": "А41-2/2026"}])
        book.active.append([CASE, "=TODAY()"])
        with self.assertRaisesRegex(ValueError, "формулу"):
            read()
        with self.assertRaises(ValueError):
            kad_excel.read(b"invalid")
        with self.assertRaises(ValueError):
            kad_excel.read(b"x" * (1024 * 1024 + 1))
        with self.assertRaises(ValueError):
            kad_queue.parse_rows("\n".join(f"А41-{i}/2026" for i in range(51)))
        result = kad_excel.workbook([dict(case_number=CASE, status="=1+1", existing_url=URL)])
        sheet = load_workbook(BytesIO(result)).active
        self.assertEqual(sheet["C2"].data_type, "s")
        self.assertEqual(sheet["F2"].hyperlink.target, URL)

    def test_read_only_lookup_bound_to_user_session_and_snapshot(self):
        card = deepseek._to_card(DATA, [TEXT])
        task = Task(id=8, scenario="person_card", status=TaskStatus.needs_review, assignee_id=7,
                    recognized={kad_review.kad_import.SOURCE_KEY: {"provider": "kad.arbitr.ru"}})
        actor = SimpleNamespace(is_active=True, sro_login="synthetic")
        db = Mock()
        db.get.side_effect = lambda cls, key: task if cls is Task else actor
        entries = {}
        cache = Mock()
        cache.exists.side_effect = lambda key: key in entries
        cache.set.side_effect = lambda key, value, ex: entries.update({key: value})
        cache.mget.side_effect = lambda keys: [entries.get(key) for key in keys]
        with (
            patch.object(queues, "redis", cache),
            patch.object(kad_review, "session_scope", return_value=nullcontext(db)),
            patch.object(kad_review, "sro_account_lease", return_value=nullcontext()),
            patch.object(kad_review.person_submission, "enabled", return_value=True),
            patch.object(kad_review.fields, "card_of", return_value=card),
            patch.object(kad_review.auth, "active_external_state", return_value=(17, b"state")) as state,
            patch.object(kad_review, "SroClient") as client,
            patch.object(kad_review.sro_person_preview, "existing_target", return_value=URL) as search,
        ):
            kad_review.lookup(8, 6)
            client.assert_not_called()
            kad_review.lookup(8, 7)
            kad_review.lookup(8, 7)
            client.assert_called_once_with(dry_run=True, prepare_only=True, owned_add_required=True, session_state=b"state")
            search.assert_called_once_with(client.return_value.__enter__.return_value, card, before_add=True)
            self.assertNotIn(URL.encode(), next(iter(entries.values())))
            self.assertEqual(kad_review.hints(db, 7, [task]), {8: URL})
            self.assertEqual(kad_review.describe(task, URL, False)["group"], "duplicate")
            self.assertFalse(kad_review.hints(db, 6, [task]))
            state.return_value = (18, b"new")
            self.assertFalse(kad_review.hints(db, 7, [task]))
            state.return_value = (17, b"state")
            task.values = {"last_name": "Иной"}
            self.assertFalse(kad_review.hints(db, 7, [task]))
