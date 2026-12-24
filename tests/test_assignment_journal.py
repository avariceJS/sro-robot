"""Synthetic SRO journal search, explicit selection and draft round trips."""

from contextlib import nullcontext
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app.api import routes_assignment_documents as api
from app.services import assignment_choices, assignment_documents, assignments
from sro_robot.platform import document_suggestions as journal

lookup_documents = journal.suggest_documents
ROW = dict(number="045", registration="22.00", date="02.01.2099", guid="12345678-1111-2222-3333-111111111111")
CASE = "А99-123/2099"
ACT = "01.01.2099"
NAME = "Тестов Тест Тестович"


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.user = SimpleNamespace(id=3, sro_login="staff")
        self.card = SimpleNamespace(id=7, version=4, display_name=NAME, inn="", entity_kind="person")
        self.draft = SimpleNamespace(id=11, debtor_card_id=7, debtor_card=self.card, source_task_id=None,
                                     version=2, status="draft", case_number=CASE, values={"case_date": ACT})
        self.db = MagicMock()
        self.db.scalar.return_value = self.draft
        self.params = dict(employee=3, version=2, card_version=4, docket=CASE, act_date=ACT,
                           query="04", direction="outgoing")
        self.staff = self.enterContext(patch.object(api, "_active_staff", return_value=(21, b"synthetic")))
        self.enterContext(patch.object(api, "sro_account_lease", return_value=nullcontext()))
        self.enterContext(patch.object(api.person_submission, "enabled", return_value=True))
        self.options = self.enterContext(patch.object(journal, "suggest_documents", return_value=[ROW]))
        self.details = self.enterContext(patch.object(journal, "document_details",
                                                       return_value=[dict(ROW, debtor=NAME, match="verified")]))

    def call(self, **kwargs):
        body = api.JournalSearch(**{**self.params, **kwargs})
        response = api.assignment_document_suggestions(11, body, self.user, self.db)
        self.assertIn("no-store", response.headers["cache-control"])
        return json.loads(response.body)["options"][0]

    def test_suggestion_scope_and_document_selection_survive_save_only_for_same_context(self):
        first = self.call()
        self.assertNotIn("token", first)
        self.assertTrue(first["url"].endswith(ROW["guid"]))
        pending = self.call(tickets=[first["ticket"]])
        self.assertEqual(first["ticket"], pending["ticket"])
        submitted = {"case_date": ACT, "outgoing_number": "045", "outgoing_choice": pending["token"]}
        preserved = assignment_choices.editor_choices(self.draft, 3, {**submitted, "case_number": CASE})
        self.assertEqual(preserved["outgoing"]["url"], first["url"])
        for actor, case, changes in [(9, CASE, {}), (3, CASE+"A", {}), (3, CASE, dict(case_date="02.01.2099")),
                                     (3, CASE, dict(outgoing_number="45")),
                                     (3, CASE, dict(outgoing_choice=first["ticket"]))]:
            with self.assertRaises(assignments.DraftNotReady):
                assignments.update_assignment_draft(self.db, 11, actor, 2, case, {**submitted, **changes}, "draft")
        self.db.flush.assert_not_called()
        saved = assignments.update_assignment_draft(self.db, 11, 3, 2, CASE, submitted, "draft")
        self.assertEqual(saved.values["_outgoing_document"], ROW)
        self.assertNotIn("outgoing_choice", saved.values)
        self.assertEqual(assignment_choices.editor_choices(saved, 3)["outgoing"]["url"], first["url"])
        scope = assignment_documents.document_scope(saved, "refusal_extract")
        with patch.dict(saved.values, _outgoing_document=dict(ROW, guid="2"+ROW["guid"][1:])):
            self.assertNotEqual(assignment_documents.document_scope(saved, "refusal_extract"), scope)
        assignments.update_assignment_draft(self.db, 11, 3, 3, CASE,
                                             dict(outgoing_choice="", outgoing_number="47", case_date=ACT), "draft")
        self.assertNotIn("_outgoing_document", saved.values)

    def test_ticket_cannot_request_another_card_or_change_journal_or_session(self):
        ticket = self.call()["ticket"]
        for changes in [dict(query="05"), dict(direction="incoming"), dict(employee=8), dict(card_version=5),
                        dict(version=3), dict(act_date=""), dict(docket=""), dict(query="№ 1")]:
            with self.assertRaises(HTTPException):
                self.call(tickets=[ticket], **changes)
        self.staff.return_value = (22, b"another")
        with self.assertRaises(HTTPException):
            self.call(tickets=[ticket])
        self.details.assert_not_called()
        with patch.object(api.training, "active", return_value=True), self.assertRaises(HTTPException):
            self.call()
        self.options.assert_called_once()
        self.staff.side_effect = [(21, b"original"), (22, b"another")]
        with self.assertRaises(HTTPException):
            self.call()

    def test_invalid_choice_stays_blocked_after_validation_and_rebinding_clears_old_documents(self):
        data = dict(outgoing_choice="invalid", outgoing_number="045")
        recovered = assignment_choices.editor_choices(self.draft, 3, data)
        self.assertEqual(recovered["outgoing"]["token"], "expired")
        data["outgoing_choice"] = recovered["outgoing"]["token"]
        with self.assertRaises(assignments.DraftNotReady):
            assignments.update_assignment_draft(self.db, 11, 3, 2, CASE, data, "draft")
        self.draft.source_role = "applicant"
        self.draft.values.update(outgoing_number="045", incoming_number="555", outgoing_debtor_card_id="7",
                                 _outgoing_document=ROW, _incoming_document=dict(ROW, number="555"))
        self.db.scalar.side_effect = [self.draft, SimpleNamespace(id=9, preparation_state="reviewed")]
        saved = assignments.bind_applicant_assignment_debtor(self.db, 11, 9, 3, 2)
        self.assertEqual(saved.values, dict(outgoing_number="", incoming_number="", case_date=ACT))
        self.assertEqual(saved.status, "draft")

    def test_registration_without_directional_number_still_requires_review(self):
        fields = dict(number="", registration="22", annotation=f"Определение от {ACT} по делу № {CASE}",
                      date=ROW["date"], direction="Исходящие")
        result = journal._detail(dict(ROW, number=""), "outgoing", fields, debtor=NAME, inn="", docket=CASE,
                                 act_date=ACT, sole_proprietor=False, firm_names=())
        self.assertEqual((result["number"], result["match"]), ("22", "incomplete"))

    def test_conflict_visible_but_not_selectable(self):
        ticket = self.call()["ticket"]
        for failure in ("unlinked", "unknown", "conflict"):
            self.details.return_value = [dict(ROW, debtor="", match=failure)]
            self.assertFalse(self.call(tickets=[ticket])["token"])

    def test_promote_only_consistent_ownership_and_never_copy_unstructured_annotations(self):
        def read(text, direction="outgoing", **overrides):
            fields = dict(number="№ 045", direction="Исходящие" if direction == "outgoing" else "Входящие",
                          registration="22", date=ROW["date"], annotation=text)
            return journal._detail(ROW, direction, {**fields, **overrides}, debtor=NAME, inn="", docket=CASE,
                                   act_date=ACT, sole_proprietor=False, firm_names=())
        self.assertEqual(read(f"Определение от {ACT} по делу № {CASE}")["match"], "act")
        self.assertEqual(read(f"Должник: {NAME}\nДело № {CASE}", "incoming")["match"], "verified")
        self.assertEqual(read("Должник: " + NAME)["match"], "incomplete")
        self.assertEqual(read("Должник: " + NAME, "incoming")["match"], "conflict")
        self.assertEqual(read("")["match"], "unlinked")
        self.assertEqual(read("Должник: Другой Тест, ИНН 0000000000")["debtor"], "Другой Тест")
        for suffix in ("\nДругой Тест", "ИНН 00 00 00 00", "ул. Тестовая, дом 1", "вручить лично"):
            self.assertEqual(read("Должник: " + suffix)["debtor"], "")
        self.assertEqual(read("произвольная строка")["debtor"], "")
        for changed in (dict(registration="99"), dict(number="45"), dict(date=ACT)):
            with self.assertRaises(ValueError):
                read(NAME, **changed)

    def test_lookup_uses_fixed_service_and_returns_full_suggestion_page_without_redirects(self):
        with patch.object(journal, "sync_playwright") as pw:
            request = pw.return_value.__enter__.return_value.request.new_context.return_value
            response = request.post.return_value
            response.status = 200
            response.headers = {"content-type": "application/json"}
            response.url = journal.native._LOOKUP
            response.json.return_value = {"d": [json.dumps(dict(First=f"№:{i}/02.01.2099; В:№ 045; И:",
                                                Second=f"{i:08x}"+ROW["guid"][8:])) for i in range(1, 21)]}
            rows = lookup_documents(b"{}", "incoming", "04")
            self.assertEqual(len(rows), 20)
            self.assertEqual(rows[0]["number"], "045")
            request.post.assert_called_once_with(journal.native._LOOKUP, data={"prefixText": "04", "contextKey": "DocsIn", "count": 20},
                                                 max_retries=0, max_redirects=0, timeout=8000)
            response.status = 302
            with self.assertRaises(journal.SroError):
                lookup_documents(b"{}", "outgoing", "04")
