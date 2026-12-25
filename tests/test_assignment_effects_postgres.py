"""Office assignment delivery with committed PostgreSQL effects and an offline registry."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
import json
import os
from threading import Barrier
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.api import routes_assignment_documents as routes
from app.db.base import session_scope
from app.db.models import AssignmentDraft, AssignmentSroEffect
from app.services import assignment_catalog, assignments, auth
from app.services import assignment_submission as submission
from app.services.assignment_documents import DocumentError
from app.settings import settings
from sro_robot.config import ROOT
from sro_robot.core.validators import valid_inn
from sro_robot.platform.assignment_binding import Binding, DocumentBinding
from tests.postgres_safety import assert_disposable_postgres


@unittest.skipUnless(os.environ.get("SRO_TEST_POSTGRES") == "1"
                     and os.environ.get("SRO_CASE_PACKAGE_TEST_DATABASE") == "1",
                     "requires the forward-only disposable PostgreSQL database")
class AssignmentEffectsPostgresTests(unittest.TestCase):
    def setUp(self):
        assert_disposable_postgres()
        self.assertEqual(settings.database_url, os.environ["DATABASE_URL"])
        self.assertEqual(settings.migration_database_url, os.environ["DATABASE_URL"])

    def test_two_employees_cannot_claim_the_same_outgoing_document(self):
        sent = Binding("ctrl_selector2", "15", "15", str(uuid4()))
        attempts = {}
        with session_scope() as db:
            for _ in range(2):
                actor = auth.resolve_sro_user(db, f"synthetic-{uuid4().hex}")
                card = assignments.create_manual_debtor_card(db, actor.id)
                assignments.update_debtor_card(db, card.id, actor.id, card.version,
                                               dict(last_name="Тестов", first_name="Иван"))
                aid = assignments.create_assignment_draft(db, card.id, actor.id).id
                keys = submission.create_keys(aid, {"docket": f"А99-{aid}/2099"}, (sent,))
                attempts[aid] = (actor.id, keys)

        start = Barrier(2, timeout=10)

        def claim(aid):
            actor, keys = attempts[aid]
            with session_scope() as db:
                db.connection()  # Hold two independent PostgreSQL connections before release.
                start.wait()
                try:
                    submission.claim(db, keys, "assignment", aid, actor, submission.digest(aid), bindings=(sent,))
                except DocumentError as error:
                    self.assertIn("уже использован", str(error))
                    return None
                return aid

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, attempts))
        self.assertEqual(results.count(None), 1)
        winner = next(aid for aid in results if aid is not None)
        actor, keys = attempts[winner]
        with session_scope() as db:
            rows = db.scalars(select(AssignmentSroEffect).where(AssignmentSroEffect.assignment_id.in_(attempts))).all()
            self.assertCountEqual([(r.key, r.assignment_id, r.user_id) for r in rows],
                                  [(key, winner, actor) for key in keys])
            self.assertEqual(db.get(AssignmentSroEffect, keys[0]).outgoing_guid, sent.guid)

    def test_verified_delivery_and_recheck(self):
        with session_scope() as db:
            actor = auth.resolve_sro_user(db, f"synthetic-{uuid4().hex}")
            login = auth.new_login_session(db, actor.id, uuid4().hex)
            session = b'{"cookies":[{"domain":"sroarbitr.sro-service.ru"}]}'
            auth.attach_external_session(db, login, session, settings.secret_key, 600)
            card = assignments.create_manual_debtor_card(db, actor.id)
            inn = next(n for i in range(100) if valid_inn(n := f"900{card.id:07}{i:02}"))
            assignments.update_debtor_card(db, card.id, actor.id, card.version,
                                           dict(last_name="Тестов", first_name="Иван", inn=inn))

        manager = dict(id="synthetic", name="Примеров Пётр", registry_number="42")
        with patch.object(assignment_catalog, "_catalogue", return_value={"practitioners": [manager]}):
            for mode in ("normal", "refusal"):
                with self.subTest(mode=mode):
                    self._deliver(actor, card, manager, mode)

        def linked_receipts():
            with session_scope() as db:
                revision = db.scalar(text("SELECT version_num FROM alembic_version"))
                effects = db.execute(select(AssignmentSroEffect.key, AssignmentSroEffect.incoming_guid,
                                            AssignmentSroEffect.outgoing_guid).where(
                    AssignmentSroEffect.user_id == actor.id,
                    AssignmentSroEffect.incoming_guid.is_not(None),
                ).order_by(AssignmentSroEffect.key)).all()
                return revision, effects

        before = linked_receipts()
        self.assertEqual(len(before[1]), 2)
        with self.assertRaises(DBAPIError) as failure:
            command.downgrade(Config(str(ROOT / "alembic.ini")), "20261216_kad_failure_closure")
        self.assertEqual(failure.exception.orig.sqlstate, "P0001")
        self.assertEqual(failure.exception.orig.diag.message_primary,
                         "Assignment document links require a forward migration")
        self.assertEqual(linked_receipts(), before)

    def _deliver(self, actor, card, manager, mode):
        with session_scope() as db:
            draft = assignments.create_assignment_draft(db, card.id, actor.id)
            aid = draft.id
            docket = f"А99-{aid}/2099"
            values = dict(workflow_mode=mode, arbitration_court="Суд", protocol_number="17",
                          protocol_item_number="2", protocol_date="08.01.2099", case_date="06.01.2099",
                          practitioner_reference=manager["id"], incoming_number="12", outgoing_number="15")
            assignments.update_assignment_draft(db, aid, actor.id, draft.version, docket, values, "ready_for_review")
            scope = routes.documents.registry_preparation(db, draft).scope

        url = f"https://sroarbitr.sro-service.ru/register/assignment_card.aspx?id={uuid4()}"
        court = Binding("ctrl_select_court", "Суд", "Суд", str(uuid4()))
        linked = (Binding("ctrl_select_debtor", card.inn, card.display_name, str(uuid4())),)
        if mode == "normal":
            linked += (Binding("ctrl_as_owner", "Примеров", manager["name"], str(uuid4())),)
        incoming, outgoing = (
            DocumentBinding(f"ctrl_selector{i}", n, n, str(uuid4()), n, "08.01.2099",
                            card.display_name, f"{card.display_name}, {docket}", False)
            for i, n in enumerate(("12", "15"), 1)
        )
        bindings = (court, *linked, incoming, outgoing)
        writer, reader = Mock(candidate=None), Mock(candidate=url)

        def resolve(*, choose, values, registration, **kwargs):
            self.assertEqual(values["workflow_mode"], mode)
            self.assertEqual(registration, "42" if mode == "normal" else None)
            self.assertEqual(values["practitioner"], manager["name"] if mode == "normal" else "")
            self.assertEqual(values["archive"], "" if mode == "normal" else "1")
            selected = choose((court,), linked, (incoming,), (outgoing,))
            if selected:
                self.assertEqual(selected, (court, incoming, outgoing))
                return bindings

        def prepare(authorize, on_owned):
            self.assertTrue(authorize("add"))
            on_owned(url)

        writer.resolve.side_effect = resolve
        writer.prepare_new.side_effect = prepare
        def save(authorize):
            self.assertTrue(authorize("save"))
            if mode == "normal":
                raise ConnectionResetError("lost response after save")
            return url

        writer.save_prepared.side_effect = save
        reader.resolve.return_value = bindings

        def request(action, *clients):
            queue = BackgroundTasks()
            selection = routes.BindingRequest(scope=scope, action=action, employee=actor.id)
            with session_scope() as db, patch.object(routes, "AssignmentBindingClient",
                                                     side_effect=[nullcontext(c) for c in clients]):
                response = routes.assignment_bindings(aid, selection, queue, actor, db)
            return response, queue.tasks

        def receipt():
            with session_scope() as db:
                draft = db.get(AssignmentDraft, aid)
                return submission.assignment_receipts(db, [draft], user_id=actor.id).get(aid)

        ready, tasks = request("check", writer)
        self.assertEqual(json.loads(ready.body), {"result": "ready"})
        self.assertFalse(tasks)
        self.assertIsNone(receipt())
        for action, clients in (("submit", (writer, reader)), ("check", (reader,))):
            result, tasks = request(action, *clients)
            self.assertEqual(result, {"result": "saved", "url": url})
            reader.verify_saved.assert_called_once_with(owned=url)
            reader.verify_saved.reset_mock()
            self.assertEqual(receipt(), {"state": "saved", "url": url})
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0].kwargs["confirmed_save"], action == "submit")
            self.assertEqual(tasks[0].kwargs["resume"], mode == "normal" and action == "check")
            with session_scope() as db:
                rows = db.scalars(select(AssignmentSroEffect).filter_by(assignment_id=aid)).all()
                expected = ["assignment"] * 3 + ["assignment_readback"]
                if mode == "normal":
                    expected.append("assignment_forms")
                self.assertCountEqual([r.operation for r in rows], expected)
                self.assertTrue(all(r.user_id == actor.id and r.confirmed_at for r in rows))
                primary = db.get(AssignmentSroEffect, submission.digest("assignment", aid))
                self.assertIsNotNone(primary.save_started_at)
                self.assertEqual((primary.prepared_url, primary.incoming_guid, primary.outgoing_guid),
                                 (url, incoming.guid, outgoing.guid))
                submission.verify_readback(db, db.get(AssignmentDraft, aid), url,
                                           submission.effect_scope(scope, bindings),
                                           submission.create_keys(aid, {"docket": docket}, bindings), bindings=bindings)

        reader.resolve.return_value = (*bindings[:-1], replace(outgoing, guid=str(uuid4())))
        with self.assertRaises(HTTPException) as error:
            request("check", reader)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(receipt(), {"state": "reconcile", "url": ""})
        reader.resolve.return_value = bindings
        self.assertEqual(request("check", reader)[0], {"result": "saved", "url": url})
        self.assertEqual(receipt(), {"state": "saved", "url": url})
        writer.prepare_new.assert_called_once()
        writer.save_prepared.assert_called_once()
        reader.prepare_new.assert_not_called()
        reader.save_prepared.assert_not_called()
