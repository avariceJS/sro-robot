"""Synthetic reviewed assignments and durable SRO receipts."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import AssignmentSroEffect, TaskStatus
from app.services import assignment_submission as submission
from app.services.assignment_documents import DocumentError
from sro_robot.platform.assignment_binding import DocumentBinding
from sro_robot.platform.errors import SroError


class AssignmentSnapshotTests(unittest.TestCase):
    def test_sole_proprietor_uses_reviewed_personal_inn_without_linking_a_company(self):
        card = SimpleNamespace(entity_kind="sole_proprietor", inn="772881234508",
                               display_name="Иванов Иван Иванович")
        draft = SimpleNamespace(debtor_card=card, values={"workflow_mode": "refusal"})
        snapshot = submission.snapshot(draft, "А99-123/2099", db=None)
        self.assertEqual(snapshot["debtor"], card.display_name)
        self.assertEqual(snapshot["inn"], card.inn)
        self.assertTrue(snapshot["sole_proprietor"])
        self.assertNotIn("firm_binding", snapshot)
        for invalid in ("1000000002", "1000000002xx", "772881234509", "", "772881234508x"):
            card.inn = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(DocumentError, "ИНН"):
                submission.snapshot(draft, "А99-123/2099", db=None)

    def test_person_without_inn_requires_own_current_save_receipt_not_a_name_match(self):
        db = Mock()
        url = "https://sroarbitr.sro-service.ru/register/person_card.aspx?id=11111111-2222-3333-4444-555555555555"
        card = SimpleNamespace(id=3, source_task_id=4, entity_kind="person", inn="", version=5,
                               preparation_state="reviewed", display_name="Иванов Иван Иванович")
        draft = SimpleNamespace(debtor_card=card, values={"workflow_mode": "refusal"})
        destination = dict(form=url, mode="direct", add_started=True, submission="synthetic",
                           debtor_card_id=card.id, version=card.version)
        task = db.get.return_value = SimpleNamespace(
            id=4, status=TaskStatus.awaiting_preview, scenario="person_card", preview_mode="live_session",
            approved_by_id=2, preview_destination=destination, browser_decision="saved", dry_run=False,
            record_url=url, recognized={}, values=dict(last_name="Иванов", first_name="Иван", middle_name="Иванович"),
        )

        def read():
            return submission.snapshot(draft, "А99-123/2099", db=db)

        with patch.object(submission.tasks, "approval_matches", return_value=True) as approval, \
                patch("app.services.person_submission.decision_matches", return_value=True) as decision:
            self.assertEqual(read()["person_url"], url)
            for change in ({"browser_decision": "save_unknown"}, {"dry_run": True},
                           {"record_url": url.replace("11111111", "77777777")},
                           {"preview_destination": dict(destination, debtor_card_id=99)},
                           {"preview_destination": dict(destination, version=99)},
                           {"values": dict(task.values, inn="invalid")}):
                with self.subTest(change=change), patch.multiple(task, **change), self.assertRaises(DocumentError):
                    read()
            for guard in (approval, decision):
                guard.return_value = False
                with self.assertRaises(DocumentError):
                    read()
                guard.return_value = True
            card.inn = "invalid"
            with self.assertRaises(DocumentError):
                read()


class AssignmentReceiptTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        AssignmentSroEffect.__table__.create(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.draft = SimpleNamespace(id=5, version=1, debtor_card_id=4,
                                     debtor_card=SimpleNamespace(version=2), status="ready_for_review")
        self.keys = [submission.digest("assignment", 5), "a" * 64, "b" * 64]
        self.scope = "c" * 64
        self.url = "https://sroarbitr.sro-service.ru/register/assignment_card.aspx?id=11111111-2222-3333-4444-555555555555"

    def receipt(self, actor=2):
        return submission.assignment_receipts(self.db, [self.draft], user_id=actor).get(5)

    def test_save_requires_verified_same_revision_and_reconciles_only_once(self):
        self.assertIsNone(self.receipt())
        submission.claim(self.db, self.keys, "assignment", 5, 2, self.scope)
        self.assertEqual(self.receipt(), {"state": "reconcile", "url": ""})
        submission.record_prepared(self.db, self.keys[0], 5, 2, self.scope, self.url)
        self.assertEqual(self.receipt(), {"state": "prepared", "url": ""})
        self.assertEqual(self.receipt(9), {"state": "reconcile", "url": ""})
        submission.start_prepared_save(self.db, self.keys, 5, 2, self.scope, self.url)
        self.assertFalse(submission.confirm_readback(self.db, self.keys, 5, 9, self.scope, self.url))
        with self.assertRaises(submission.ReconciliationRequired):
            submission.record_readback(self.db, self.draft, 9, self.url, self.scope, self.keys)
        self.assertEqual(self.receipt(), {"state": "reconcile", "url": ""})
        self.assertTrue(submission.confirm_readback(self.db, self.keys, 5, 2, self.scope, self.url))
        self.assertEqual(self.receipt(), {"state": "reconcile", "url": ""})
        self.assertEqual(submission.record_readback(self.db, self.draft, 2, self.url, self.scope, self.keys), "saved")
        self.db.commit()
        self.assertEqual(self.receipt(), {"state": "saved", "url": self.url})
        self.assertFalse(submission.confirm_readback(self.db, self.keys, 5, 2, self.scope, self.url))
        for obj, key in ((self.draft, "version"), (self.draft, "debtor_card_id"), (self.draft.debtor_card, "version")):
            with patch.object(obj, key, 10):
                self.assertEqual(self.receipt(), {"state": "reconcile", "url": ""})
        self.db.get(AssignmentSroEffect, self.keys[0]).prepared_url = self.url.replace("11111111", "22222222")
        self.assertEqual(self.receipt(), {"state": "reconcile", "url": ""})

    def test_existing_match_never_becomes_our_save_or_allows_add(self):
        with self.assertRaises(DocumentError):
            submission.record_readback(self.db, self.draft, 2, self.url.replace("assignment_card", "person_card"),
                                       self.scope, self.keys)
        submission.record_readback(self.db, self.draft, 2, self.url, self.scope, self.keys)
        self.db.commit()
        self.assertFalse(submission.confirm_readback(self.db, self.keys, 5, 2, self.scope, self.url))
        submission.record_readback(self.db, self.draft, 2, self.url, self.scope, self.keys)
        self.db.commit()
        self.assertEqual(self.receipt(), {"state": "existing", "url": self.url})
        with self.assertRaises(DocumentError):
            submission.prepared_effect(self.db, self.keys, 5, 2, self.scope, refresh=True)
        with self.assertRaises(DocumentError):
            submission.confirm_readback(self.db, self.keys, 5, 2, self.scope, self.url.replace("11111111", "22222222"))

    def test_existing_match_reserves_docket_and_outgoing_against_add_and_other_matches(self):
        submission.record_readback(self.db, self.draft, 2, self.url, self.scope, self.keys)
        self.db.commit()
        self.assertEqual([self.db.get(AssignmentSroEffect, key).operation for key in self.keys],
                         ["assignment_match"] * 3)
        other = SimpleNamespace(**{**vars(self.draft), "id": 6})
        for shared in (0, 1, 2):
            with self.subTest(shared=shared):
                keys = [submission.digest("assignment", 6), "d" * 64, "e" * 64]
                address = self.url if shared == 0 else self.url.replace("11111111", "22222222")
                if shared:
                    keys[shared] = self.keys[shared]
                    with self.assertRaises(DocumentError):
                        submission.claim(self.db, keys, "assignment", 6, 3, self.scope)
                with self.assertRaises(submission.ReconciliationRequired):
                    submission.record_readback(self.db, other, 3, address, self.scope, keys)
                self.db.commit()
                for key in set(keys) - set(self.keys):
                    self.assertIsNone(self.db.get(AssignmentSroEffect, key))
                self.assertEqual(self.receipt(), {"state": "existing", "url": self.url})

    def test_existing_match_and_manual_print_reject_changed_scope_or_partial_reservations(self):
        def record(scope=self.scope):
            return submission.record_readback(self.db, self.draft, 2, self.url, scope, self.keys)

        def verify(scope=self.scope):
            submission.verify_readback(self.db, self.draft, self.url, scope, self.keys)

        with self.assertRaises(submission.ReconciliationRequired):
            verify()
        record()
        self.db.commit()
        verify()
        with patch.object(self.draft.debtor_card, "version", 3), self.assertRaises(submission.ReconciliationRequired):
            verify()
        for call in (record, verify):
            with self.assertRaises(submission.ReconciliationRequired):
                call("d" * 64)
        held = self.db.get(AssignmentSroEffect, self.keys[2])
        for change in (dict(scope="e" * 64), dict(assignment_id=7), dict(user_id=4),
                       dict(operation="assignment"), dict(confirmed_at=None)):
            with self.subTest(change=change):
                for key, value in change.items():
                    setattr(held, key, value)
                for call in (record, verify):
                    with self.assertRaises(submission.ReconciliationRequired):
                        call()
                self.db.rollback()
        self.db.delete(held)
        self.db.commit()
        for call in (record, verify):
            with self.assertRaises(submission.ReconciliationRequired):
                call()

    def test_existing_match_cannot_override_prior_unresolved_outgoing_claim(self):
        keys = [submission.digest("assignment", 6), "d" * 64, self.keys[2]]
        submission.claim(self.db, keys, "assignment", 6, 3, self.scope)
        with self.assertRaises(submission.ReconciliationRequired):
            submission.record_readback(self.db, self.draft, 2, self.url, self.scope, self.keys)
        self.db.commit()
        self.assertIsNone(self.receipt())
        self.assertIsNone(self.db.get(AssignmentSroEffect, self.keys[1]))
        self.assertIsNone(self.db.get(AssignmentSroEffect, self.keys[2]).confirmed_at)

    def test_verified_document_ids_survive_restart_and_drift_blocks_print_and_status(self):
        sent = DocumentBinding("ctrl_selector2", "16", "16", "21111111-2222-3333-4444-555555555555",
                               "101", "06.01.2099", "Тест", "Тест, А99-123/2099", False)
        received = replace(sent, control="ctrl_selector1", guid="31111111-2222-3333-4444-555555555555")
        links = (received, sent)
        submission.record_readback(self.db, self.draft, 2, self.url, self.scope, self.keys, bindings=links)
        self.db.commit()
        self.db.expunge_all()
        primary = self.db.get(AssignmentSroEffect, self.keys[0])
        self.assertEqual((primary.incoming_guid, primary.outgoing_guid), (received.guid, sent.guid))
        submission.verify_readback(self.db, self.draft, self.url, self.scope, self.keys, bindings=links)
        primary.incoming_guid = None
        self.db.commit()
        self.assertEqual(self.receipt(), {"state": "reconcile", "url": ""})
        with self.assertRaises(submission.ReconciliationRequired):
            submission.verify_readback(self.db, self.draft, self.url, self.scope, self.keys, bindings=links)

    def test_lost_save_across_requests_confirms_collection_handoff_only_once(self):
        from app.api import routes_assignment_documents as routes

        self.draft.values = {"workflow_mode": "refusal"}
        self.draft.debtor_card = SimpleNamespace(version=2, display_name="Тест", entity_kind="person", inn="772881234508")
        prepared = SimpleNamespace(scope=self.scope, docket="А99-123/2099")
        sent = DocumentBinding("ctrl_selector2", "16", "16", "21111111-2222-3333-4444-555555555555",
                               "101", "06.01.2099", "Тест", "Тест, А99-123/2099", False)
        client = Mock()

        def add(authorize, on_owned):
            self.assertTrue(authorize("add"))
            on_owned(self.url)

        def lose_response(authorize):
            self.assertTrue(authorize("save"))
            raise SroError("lost")

        client.prepare_new.side_effect = add
        client.save_prepared.side_effect = lose_response

        def request(*, actor=2, document=sent, submit=False):
            client.candidate = None if submit else self.url
            client.resolve.return_value = (document,)
            selection = routes.BindingRequest(scope=self.scope, action="submit" if submit else "check", employee=actor)
            queue = routes.BackgroundTasks()
            lease = nullcontext((actor, 12, b"", lambda: None))
            with (Session(self.db.bind, expire_on_commit=False) as db,
                  patch.object(routes, "_exclusive_sro", return_value=lease),
                  patch.object(routes, "_require_assignment", return_value=self.draft),
                  patch.object(routes.documents, "registry_preparation", return_value=prepared),
                  patch.object(routes, "AssignmentBindingClient", return_value=nullcontext(client))):
                try:
                    result = routes.assignment_bindings(5, selection, queue, SimpleNamespace(id=actor), db)
                except routes.HTTPException as exc:
                    self.assertEqual(exc.status_code, 409)
                    self.assertEqual(exc.headers, {"X-Assignment-Outcome": "uncertain"})
                    self.assertFalse(queue.tasks)
                    return None
                self.assertEqual(result, {"result": "saved", "url": self.url})
                self.assertEqual(len(queue.tasks), 1)
                return queue.tasks[0].kwargs["confirmed_save"]

        self.assertIsNone(request(submit=True))
        primary = self.db.get(AssignmentSroEffect, self.keys[0])
        self.assertEqual(primary.outgoing_guid, sent.guid)
        self.assertIsNone(primary.confirmed_at)
        self.db.rollback()
        self.assertIsNone(request(submit=True))
        self.assertIsNone(request(actor=9))
        self.assertIsNone(request(document=replace(sent, date="07.01.2099")))
        self.assertIs(request(), True)
        self.assertIs(request(), False)
        self.assertEqual(self.receipt()["state"], "saved")
        self.db.rollback()
        self.assertIsNone(request(document=replace(sent, date="07.01.2099")))
        self.assertEqual(self.receipt()["state"], "reconcile")
        self.db.rollback()
        self.assertIs(request(), False)
        self.assertEqual(self.receipt()["state"], "saved")
        client.prepare_new.assert_called_once()
        client.save_prepared.assert_called_once()
