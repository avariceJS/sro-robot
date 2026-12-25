"""Synthetic worker boundaries: claim once, persist result, never retry Save."""

from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from app.db.models import Task, TaskStatus
from app.services import person_submission
from app.workers import jobs
from app.services.sro_account_lock import SroAccountBusy
from sro_robot.platform import SearchHit
from sro_robot.platform.errors import SroError
from sro_robot.scenarios.base import Preflight, ScenarioResult
from sro_robot.scenarios.legal_card import FirmScenarioResult


class SroPreviewWorkerTests(unittest.TestCase):
    def test_unknown_save_recovery_requires_same_blank_and_one_verified_manual_attempt(self):
        user = SimpleNamespace(id=12, is_active=True, sro_login="synthetic")
        dest = dict(mode="manual", resume=True, submission="old", session_id=7, debtor_card_id=17, version=1,
                    native_address_preview=True, address_write="verified", address_write_verified_at=101,
                    address_receipt={"row_count": "1", "row_sha256": "a" * 64}, address_kind="registration",
                    prior_address_attempt={"kind": "actual", "result": "unconfirmed"},
                    principal=person_submission.tasks._sro_principal_digest(user.sro_login),
                    form="https://sroarbitr.sro-service.ru/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789012345")
        task = SimpleNamespace(id=42, scenario="person_card", preview_mode="live_session", record_url="",
                               status=TaskStatus.awaiting_preview, dry_run=False, approved_by_id=user.id,
                               browser_decision="save_unknown", preview_destination=dest, recognized={}, values={},
                               screenshots=["one_person_general_review.png", "two_person_address_saved.png"])
        task.preview_screenshot_sha256 = [hashlib.sha256(p.encode()).hexdigest() for p in task.screenshots]
        token = person_submission.tasks.preview_token(task)
        db = MagicMock()
        db.get.side_effect = lambda model, _id, **kw: task if model is Task else user
        kinds = ["preview_save_unknown", "preview_save_started", "decision_save", "preview_started"]
        events = [SimpleNamespace(kind=kind, id=10-i, user_id=user.id,
                                  payload={"preview_token": token} if i else {}) for i, kind in enumerate(kinds)]
        events[-1].payload["screenshot_count"] = 2
        db.scalars.return_value.all.return_value = events
        card = SimpleNamespace(address_kind=SimpleNamespace(value="actual"), address=SimpleNamespace(value="Примерск"))
        with (
            patch.dict("os.environ", SRO_NATIVE_ADDRESS_PREVIEW_TASK_ID="42", SRO_ADDRESS_ONLY_SAVE_TASK_ID="42"),
            patch.object(person_submission, "enabled", return_value=True),
            patch.object(person_submission, "sro_account_lease") as lease,
            patch.object(person_submission, "session_scope", side_effect=lambda: nullcontext(db)),
            patch.object(person_submission, "read_screenshot", side_effect=lambda p: p.encode()),
            patch.object(person_submission.tasks, "approval_matches", return_value=True),
            patch.object(person_submission.assignments, "person_window_bound_card",
                         return_value=SimpleNamespace(source_task_id=42, version=1)),
            patch.object(person_submission.auth, "active_external_state", return_value=(7, b"session")),
            patch.object(person_submission, "card_of", return_value=card),
            patch.object(person_submission, "scenario_of") as scenario,
            patch.object(person_submission, "SroClient") as factory,
            patch.object(person_submission.sro_person_preview, "existing_target") as lookup,
        ):
            scenario.return_value.validate.return_value = scenario.return_value.submission_blockers.return_value = []
            recover = person_submission.recover_unknown_preview
            events[2].user_id = 99
            with self.assertRaises(ValueError):
                recover(42, 12, token)
            events[2].user_id = 12
            factory.assert_not_called()
            lookup.return_value = dest["form"]
            with self.assertRaises(ValueError):
                recover(42, 12, token)
            scenario.return_value._reopen_empty_submission.assert_not_called()
            lookup.return_value = None
            verify = scenario.return_value._verify_resume_address_and_general
            verify.side_effect = lambda *_a, **_kw: setattr(task, "browser_decision", "save_started")
            with self.assertRaises(ValueError):
                recover(42, 12, token)
            self.assertEqual(task.browser_decision, "save_started")
            self.assertFalse(task.dry_run)
            task.browser_decision = "save_unknown"
            verify.side_effect = None
            nonce = recover(42, 12, token)
            lease.assert_called_with(12, shared=False)
            factory.assert_called_with(dry_run=True, prepare_only=True, session_state=b"session",
                                       operator_save_enabled=False, owned_add_required=True)
            client = factory.return_value.__enter__.return_value
            lookup.assert_called_with(client, card, before_add=True)
            reopen = scenario.return_value._reopen_empty_submission
            reopen.assert_called_with(client, dest["form"])
            verify.assert_called_with(client, dest["form"], reopen.return_value, address_receipt=dest["address_receipt"])
            client.authorize_resumed_person_save.assert_not_called()
            self.assertTrue(person_submission.resume_pending(task))
            self.assertTrue(task.dry_run)
            self.assertEqual(task.preview_destination["address_write"], "verified")
            self.assertEqual(task.preview_destination["submission"], nonce)
            self.assertNotEqual(token, person_submission.tasks.preview_token(task))
            task.browser_decision, task.dry_run = "save_unknown", False
            with self.assertRaises(ValueError):
                recover(42, 12, person_submission.tasks.preview_token(task))

    def test_scoped_manual_creation_reopens_bound_guid_once_before_address_save(self):
        url = "https://sroarbitr.sro-service.ru/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789012345"
        card = SimpleNamespace(address=SimpleNamespace(value="Примерск"),
                               address_kind=SimpleNamespace(value="registration"))
        with (
            self.worker() as w,
            patch.dict("os.environ", SRO_NATIVE_ADDRESS_PREVIEW_TASK_ID="304", SRO_ADDRESS_ONLY_SAVE_TASK_ID="304"),
            patch.object(person_submission, "enabled", return_value=True),
            patch.object(person_submission, "matches", return_value=True),
            patch.object(person_submission, "session_scope", side_effect=lambda: nullcontext(w.db)),
            patch.object(person_submission, "card_of", return_value=card),
        ):
            w.task.approved_by_id = 17
            w.task.preview_destination = dict(submission="test", mode="manual", prepare_address=True, expires=10**10)
            w.db.get.side_effect = lambda model, _id, **kw: w.task if model is Task else SimpleNamespace(sro_login="test")
            w.card_of.side_effect = None
            w.card_of.return_value = card
            w.scenario.submission_blockers.return_value = []
            w.claim.side_effect = lambda *_a, **_kw: setattr(w.task, "browser_decision", "preparing") or True
            resumed = MagicMock()
            resumed.__enter__.return_value = resumed
            w.factory.side_effect = [w.client, resumed]
            w.client.page.url = w.client._new_person_form_url = resumed.page.url = url

            def run(client, _card, *, gate, **options):
                if client is w.client:
                    self.assertTrue(options["prepare_address"])
                    options["on_submission_form"](url)
                    return ScenarioResult()
                w.client.__exit__.assert_called_once()
                self.assertIs(client, resumed)
                self.assertEqual(options, dict(submission=True, resume_record_url=url,
                                               native_address_preview=True, save_address_only=True))
                gate.claim_address_save(url)
                with self.assertRaises(jobs.task_service.InvalidTaskTransition):
                    gate.claim_address_save(url)
                return ScenarioResult(ok=True)

            w.scenario.run.side_effect = run
            jobs._prepare_sro_form_locked(304, 17, submission="test")
            jobs._prepare_sro_form_locked(304, 17, submission="test")
            w.client.arm_owned_person_add.assert_called_once()
            resumed.arm_owned_person_add.assert_not_called()
            resumed.authorize_resumed_person_save.assert_not_called()
            self.assertEqual(w.task.preview_destination["address_write"], "started")
            self.assertEqual(w.factory.call_count, 2)

    def test_registration_correction_requires_fresh_empty_review_and_cannot_repeat(self):
        user = SimpleNamespace(id=12, is_active=True, sro_login="synthetic")
        dest = dict(mode="manual", resume=True, native_address_preview=True, address_write="started",
                    address_write_started_at=100, address_review_only=True, submission="fresh",
                    principal=person_submission.tasks._sro_principal_digest(user.sro_login),
                    form="https://sroarbitr.sro-service.ru/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789012345")
        task = SimpleNamespace(id=42, scenario="person_card", preview_mode="live_session",
                               status=TaskStatus.awaiting_preview, dry_run=True, approved_by_id=user.id,
                               browser_decision="closed", preview_destination=dest,
                               screenshots=["one_person_general_review.png"])
        card = SimpleNamespace(address=SimpleNamespace(value="Примерск"), address_kind=SimpleNamespace(value="actual"))
        with (
            patch.dict("os.environ", SRO_NATIVE_ADDRESS_PREVIEW_TASK_ID="42", SRO_ADDRESS_ONLY_SAVE_TASK_ID="42"),
            patch.object(person_submission, "enabled", return_value=True),
            patch.object(person_submission, "matches", return_value=True),
            patch.object(person_submission, "card_of", return_value=card),
            patch.object(person_submission, "scenario_of") as scenario,
            patch.object(person_submission.auth, "active_external_state", return_value=(8, {})),
            patch.object(person_submission, "tasks", wraps=person_submission.tasks) as tasks,
        ):
            tasks.lock_task_for_update = MagicMock()
            tasks.preview_token.return_value = "current"
            tasks.approval_matches.return_value = True
            tasks._sro_principal_digest.return_value = dest["principal"]
            scenario.return_value.submission_blockers.return_value = []
            db = MagicMock()
            for proof in (None, "old"):
                dest["empty_address_review"] = proof
                with self.assertRaises(ValueError):
                    person_submission.resume(db, task, user, "current", correct_registration=True)
            dest["empty_address_review"] = "fresh"
            self.assertFalse(person_submission.can_save_address_only(task, user))
            self.assertFalse(person_submission.can_correct_registration(task, user))
            task.recognized = {"address": {"value": "Примерск", "source_excerpt": "Место жительства: Примерск"}}
            self.assertFalse(person_submission.can_correct_registration(task, user))
            task.recognized["address"]["source_excerpt"] = "Адрес регистрации: Примерск"
            self.assertTrue(person_submission.can_correct_registration(task, user))
            for key, wrong in (("address_receipt", {"row_count": "1"}), ("mode", "auto"),
                               ("prior_address_attempt", {"result": "unconfirmed"})):
                with patch.dict(dest, {key: wrong}):
                    self.assertFalse(person_submission.can_correct_registration(task, user))
            with self.assertRaises(ValueError):
                person_submission.resume(db, task, user, "stale", correct_registration=True)
            person_submission.resume(db, task, user, "current", correct_registration=True)
            current = task.preview_destination
            self.assertEqual(current["address_kind"], "registration")
            self.assertEqual(current["address_write"], "requested")
            self.assertEqual(current["form"], dest["form"])
            self.assertEqual(current["prior_address_attempt"]["started_at"], 100)
            self.assertFalse(person_submission.can_correct_registration(task, user))
            self.assertFalse(person_submission.can_save_address_only(task, user))

            # A second empty readback permits exactly one operator recovery.
            current.update(address_write="started", address_write_started_at=200, address_review_only=True,
                           debtor_card_id=17, empty_address_review=current["submission"])
            task.browser_decision = "closed"
            task.preview_screenshot_sha256 = [hashlib.sha256(b"general").hexdigest()]
            db.scalar.return_value = SimpleNamespace(user_id=user.id, payload={
                "preview_token": "current", "screenshot_count": 1,
            })
            with patch.object(person_submission, "read_screenshot", return_value=b"general") as shot:
                for key, wrong in (("empty_address_review", "fresh"), ("address_kind", "actual"),
                                   ("prior_address_attempt", None), ("address_write", "unknown")):
                    with patch.dict(current, {key: wrong}), self.assertRaises(ValueError):
                        person_submission.resume(db, task, user, "current", retry_registration=True)
                shot.return_value = b"changed"
                with self.assertRaises(ValueError):
                    person_submission.resume(db, task, user, "current", retry_registration=True)
                shot.return_value = b"general"
                person_submission.resume(db, task, user, "current", retry_registration=True)
                retry = task.preview_destination
                self.assertEqual(retry["address_write"], "requested")
                self.assertEqual(retry["prior_address_attempt"], current["prior_address_attempt"])
                self.assertEqual(retry["prior_registration_attempt"], dict(
                    started_at=200, result="unconfirmed", kind="registration", empty_review=current["submission"],
                ))
                self.assertNotIn("empty_address_review", retry)
                self.assertEqual(card.address_kind.value, "actual")
                for claimed in (False, True):
                    task.preview_destination = dict(retry)
                    if claimed:
                        task.preview_destination.update(address_write="started", address_write_started_at=300)
                    task.browser_decision = "preview_failed"
                    nonce = person_submission.resume(db, task, user, "current")
                    held = task.preview_destination
                    self.assertEqual(held["address_write"], "started")
                    self.assertTrue(held["address_review_only"])
                    self.assertEqual(held["address_kind"], "registration")
                    self.assertEqual(held["address_write_started_at"], 300 if claimed else 200)
                    task.browser_decision = "closed"
                    held["empty_address_review"] = nonce
                    for option in ("correct_registration", "retry_registration", "save_address_only"):
                        with self.assertRaises(ValueError):
                            person_submission.resume(db, task, user, "current", **{option: True})

    def test_chrome_handoff_waits_for_the_final_guid_from_add(self):
        client = MagicMock()
        scenario = MagicMock()
        card = SimpleNamespace(fio="Synthetic person")
        registry = scenario.registry.return_value
        registry.search.side_effect = AssertionError("A fresh form must not search for duplicates")
        registry.click_add.return_value = "https://sroarbitr.sro-service.ru/register/person_list.aspx"
        target = "https://sroarbitr.sro-service.ru/register/person_card.aspx?id=1e2f1e7a-4a46-4532-b2b9-46d559e7d2ca"
        client.page.expect_response.return_value.__enter__.return_value.value.status = 302
        client.owned_person_add_observed.return_value = True

        def finish_navigation(matches, **_options):
            self.assertTrue(matches(target))
            client.page.url = target

        client.page.wait_for_url.side_effect = finish_navigation
        self.assertEqual(jobs.sro_person_preview.new_target(client, card, scenario, fresh=True), target)
        registry.click_add.assert_called_once_with()
        scenario._require_blank_new_card.assert_called_once_with(client, target)
        client.click_save.assert_not_called()

    def test_name_only_submission_requires_confirmed_empty_search(self):
        from sro_robot.core.models import DebtorCard, Field

        card = DebtorCard(last_name=Field("Синтетический"), first_name=Field("Иван"))
        client = MagicMock()
        client.cfg.base_url = "https://synthetic.invalid"
        listing = client.cfg.base_url + "/register/person_list.aspx"
        client.page.url = listing
        controls = {key: MagicMock() for key in ("search_input", "add_button", "search_button")}
        client.el.side_effect = controls.__getitem__
        controls["search_input"].input_value.return_value = card.fio
        response = client.page.expect_navigation.return_value.__enter__.return_value.value
        response.request.method, response.status, response.url = "POST", 200, listing
        rows = client.page.locator.return_value
        rows.count.return_value = 1
        rows.inner_text.return_value = "Нет записей"
        rows.evaluate_all.return_value = []
        lookup = jobs.sro_person_preview.existing_target
        with patch.object(jobs.sro_person_preview.PersonCardScenario, "registry"):
            self.assertIsNone(lookup(client, card, before_add=True))
            controls["search_input"].fill.assert_called_once_with(card.fio)
            for hits in (["one"], ["one", "two"]):
                rows.evaluate_all.return_value = hits
                with self.assertRaises(SroError) as caught:
                    lookup(client, card, before_add=True)
                self.assertEqual(caught.exception.code, "person_card_possible_duplicate")
            rows.evaluate_all.return_value = []
            rows.inner_text.return_value = ""
            with self.assertRaises(SroError) as caught:
                lookup(client, card, before_add=True)
            self.assertEqual(caught.exception.code, "person_lookup_invalid")
            controls["search_input"].fill.reset_mock()
            card.inn.value = "123"
            with self.assertRaises(SroError):
                lookup(client, card, before_add=True)
            controls["search_input"].fill.assert_not_called()
        client.goto.assert_not_called()
        controls["add_button"].click.assert_not_called()

    def test_temporary_search_failure_restarts_only_the_read_before_add(self):
        listing = "https://sroarbitr.sro-service.ru/register/person_list.aspx"
        for status, headers, attempts in ((502, {}, 2), (403, {}, 1), (503, {"retry-after": "20"}, 1)):
            client = MagicMock()
            client.cfg.base_url = listing
            response = client.page.expect_navigation.return_value.__enter__.return_value.value
            response.request.method, response.status = "POST", status
            response.url, response.headers = listing, headers
            card = SimpleNamespace(form_inn="990000061012", fio="Синтетический Иван")
            with (patch.object(jobs.sro_person_preview.PersonCardScenario, "registry"),
                  self.assertRaises(SroError)):
                jobs._existing_submission_target(client, None, card, firm=False, direct=True)
            self.assertEqual(client.page.expect_navigation.call_count, attempts)
            client.arm_owned_person_add.assert_not_called()

    def test_lost_read_of_a_person_hit_cannot_turn_into_an_empty_search(self):
        client = MagicMock()
        listing = "https://sroarbitr.sro-service.ru/register/person_list.aspx"
        client.cfg.base_url = client.page.url = listing
        response = client.page.expect_navigation.return_value.__enter__.return_value.value
        response.request.method, response.status, response.url = "POST", 200, listing
        card = SimpleNamespace(form_inn="990000061012", fio="Синтетический Иван")
        client.el.return_value.input_value.return_value = card.form_inn
        client.page.locator.return_value.evaluate_all.side_effect = [
            ["https://sroarbitr.sro-service.ru/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789abcdef"], []]
        client.goto.side_effect = jobs.BrowserTimeout("synthetic")
        with (patch.object(jobs.sro_person_preview.PersonCardScenario, "registry"),
              self.assertRaises(SroError) as conflict):
            jobs._existing_submission_target(client, None, card, firm=False, direct=True)
        self.assertEqual(conflict.exception.code, "person_card_possible_duplicate")
        client.page.expect_navigation.assert_called_once()

    def test_submit_checks_completed_search_and_unique_person_identity(self):
        client = MagicMock()
        base = "https://sroarbitr.sro-service.ru"
        listing = base + "/register/person_list.aspx"
        person = base + "/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789abcdef"
        client.cfg.base_url = base
        client.page.url = listing
        card = SimpleNamespace(form_inn="990000061012", fio="Синтетический Иван")
        controls = {key: MagicMock() for key in ("search_input", "add_button", "search_button", "inn",
                                               "last_name", "first_name", "middle_name")}
        client.el.side_effect = controls.__getitem__
        controls["search_input"].input_value.side_effect = [card.form_inn, card.fio]
        for key, value in zip(("last_name", "first_name", "middle_name", "inn"),
                              ("Синтетический", "Иван", "", card.form_inn)):
            controls[key].input_value.return_value = value
        response = client.page.expect_navigation.return_value.__enter__.return_value.value
        response.request.method, response.status, response.url = "POST", 200, listing
        client.page.locator.return_value.evaluate_all.side_effect = [[], [person, person], []]
        client.page.locator.return_value.count.return_value = 1
        client.page.locator.return_value.inner_text.return_value = "Нет записей"
        client.goto.side_effect = lambda url: setattr(client.page, "url", url)
        with patch.object(jobs.sro_person_preview.PersonCardScenario, "registry"):
            self.assertEqual(jobs.sro_person_preview.existing_target(client, card, before_add=True), person)
            self.assertEqual(controls["search_button"].click.call_count, 2)
            client.page.url = listing
            controls["search_input"].input_value.side_effect = [card.form_inn]
            client.page.locator.return_value.inner_text.return_value = "Найдено 1 записей"
            with self.assertRaises(SroError):
                jobs.sro_person_preview.existing_target(client, card, before_add=True)
            response.status = 500
            with self.assertRaises(SroError):
                jobs.sro_person_preview.existing_target(client, card, before_add=True)
        controls["add_button"].click.assert_not_called()

    @contextmanager
    def worker(self, *, claim=True, result=None, error=None, test_mode=False,
               durable=False, recognition_only=False, manual_preview=False, local_window=False):
        task = SimpleNamespace(
            id=304, status=TaskStatus.writing, dry_run=True,
            browser_decision="", scenario="person_card", error="",
            preview_mode="durable_closed" if durable else "live_session",
            preview_purpose="new_record_review" if durable else "",
            owned_add_state="not_started", owned_draft_url=None, owned_baseline={},
        )
        db = MagicMock()
        db.get.side_effect = lambda model, _id: (
            task if model is Task else SimpleNamespace(sro_login="synthetic-principal")
        )
        scenario = MagicMock()
        scenario.supports_prepare = True
        scenario.validate.return_value = []
        scenario.live_save_blockers.return_value = []
        scenario.validate_prepare.return_value = []
        scenario.preflight.return_value = SimpleNamespace(duplicates=[], duplicate_identity_confirmed=False)
        scenario.run.return_value = result or ScenarioResult(ok=True)
        def run_scenario(*_args, **kwargs):
            if callback := kwargs.get("on_add"):
                callback(
                    "https://synthetic.invalid/register/person_card.aspx?id=owned-304",
                    {"last_name": ""},
                )
            return scenario.run.return_value
        scenario.run.side_effect = error if error is not None else run_scenario
        client = MagicMock()
        client.__enter__.return_value = client
        client.is_logged_in.return_value = True

        @contextmanager
        def session():
            yield db

        with ExitStack() as stack:
            def mocked(target, name, **kwargs):
                return stack.enter_context(patch.object(target, name, **kwargs))
            mocked(jobs, "_require_current_worker_schema")
            mocked(jobs, "sro_account_lease", return_value=nullcontext())
            mocked(jobs, "settings", secret_key="synthetic-only",
                   sro_existing_card_test_mode=test_mode,
                   sro_recognition_only=recognition_only,
                   sro_manual_preview_enabled=manual_preview, sro_local_person_window=local_window)
            mocked(jobs, "session_scope", side_effect=session)
            mocked(jobs, "get_scenario", return_value=scenario)
            mocked(jobs.assignments, "person_window_bound_card", return_value=object())
            existing_target = mocked(jobs.sro_person_preview, "existing_target", return_value=None)
            new_target = mocked(jobs.sro_person_preview, "new_target", return_value="https://synthetic.invalid/person")
            target_ready = mocked(jobs.task_service, "complete_person_window_target")
            card_of = mocked(jobs, "card_of", side_effect=["old-input", "locked-input"])
            mocked(jobs.task_service, "approval_matches", return_value=True)
            claim_mock = mocked(jobs.task_service, "claim_sro_preview", return_value=claim)
            owned_claim = mocked(jobs.task_service, "claim_owned_sro_add", return_value=True)
            def complete_owned(_db, current, _actor, _principal, url, baseline):
                current.owned_add_state = "bound"
                current.owned_draft_url = url
                current.owned_baseline = baseline
                return True
            owned_complete = mocked(jobs.task_service, "complete_owned_sro_add",
                                    side_effect=complete_owned)
            owned_fail = mocked(jobs.task_service, "fail_owned_sro_add", return_value=True)
            complete = mocked(jobs.task_service, "complete_sro_preview", return_value=True)
            begin_durable = mocked(jobs.task_service, "begin_durable_sro_preview")
            fail = mocked(jobs.task_service, "fail_sro_preview", return_value=True)
            mocked(jobs.auth_service, "active_external_state", return_value=(708, b"synthetic-session"))
            revoke = mocked(jobs.auth_service, "expire_external_login_session")
            factory = mocked(jobs, "SroClient", return_value=client)
            gate_factory = mocked(jobs, "DbReviewGate")
            yield SimpleNamespace(
                task=task, db=db, scenario=scenario, client=client,
                claim=claim_mock, complete=complete, fail=fail, factory=factory,
                gate_factory=gate_factory, revoke=revoke, card_of=card_of,
                begin_durable=begin_durable,
                owned_claim=owned_claim, owned_complete=owned_complete,
                owned_fail=owned_fail, existing_target=existing_target, new_target=new_target,
                target_ready=target_ready,
            )

    @contextmanager
    def firm_submission(self):
        claim = jobs.task_service.claim_sro_preview
        with (
            self.worker() as w,
            patch.object(person_submission, "enabled", return_value=True),
            patch.object(person_submission, "matches", return_value=True) as matches,
            patch.object(person_submission, "FirmSubmissionGate") as gate_factory,
        ):
            w.task.scenario = "entity_review"
            w.task.approved_by_id = 17
            w.task.screenshots = []
            w.task.preview_destination = dict(submission="nonce", mode="direct", guarded_add=True, expires=10**10)
            w.db.get.side_effect = lambda model, _id, **kw: (
                w.task if model is Task else SimpleNamespace(sro_login="synthetic")
            )
            w.card_of.side_effect = None
            w.card = w.card_of.return_value = SimpleNamespace(entity_kind=SimpleNamespace(value="legal_entity"))
            w.client.cfg.base_url = "https://sroarbitr.sro-service.ru/default.aspx"
            w.scenario.list_path = "/register/firm_list.aspx"
            w.scenario.save_blockers.return_value = []
            w.scenario.preflight.return_value = Preflight()
            w.scenario.run.side_effect = None
            w.claim.side_effect = claim
            w.matches, w.firm_gate = matches, gate_factory
            debtor = SimpleNamespace(inn="1000000002", ogrn="", display_name="Synthetic", values={})
            with patch.object(jobs.assignments, "firm_submission_card", return_value=debtor):
                yield w

    def test_direct_firm_uses_one_claimed_add_and_passes_the_live_gate_without_photos(self):
        with self.firm_submission() as w:
            gate = w.firm_gate.return_value
            order = []
            gate.claim_direct_add.side_effect = lambda: order.append("claim")
            w.client.arm_owned_firm_add.side_effect = lambda: order.append("arm")
            url = "https://sroarbitr.sro-service.ru/register/firm_card.aspx?id=01234567-89ab-cdef-0123-456789012345"
            w.scenario.run.return_value = FirmScenarioResult(ok=True, saved=True, record_url=url)
            def run(*args, before_add, **kwargs):
                before_add()
                return w.scenario.run.return_value
            w.scenario.run.side_effect = run
            jobs.submit_person(304, 17, "nonce")
            jobs.submit_person(304, 17, "nonce")
            self.assertEqual(order, ["claim", "arm"])
            w.factory.assert_called_once_with(dry_run=True, prepare_only=True, session_state=b"synthetic-session",
                                              operator_save_enabled=False, owned_add_required=True)
            w.scenario.preflight.assert_called_once_with(w.client, w.card, direct=True)
            w.firm_gate.assert_called_once_with(304, 17, "nonce", w.client)
            w.scenario.run.assert_called_once_with(w.client, w.card, gate=gate, on_add=gate.record_new_form,
                                                   before_add=w.scenario.run.call_args.kwargs["before_add"], direct=True)
            w.complete.assert_called_once_with(w.db, w.task, w.scenario.run.return_value, 17)
            w.begin_durable.assert_not_called()
            w.existing_target.assert_not_called()
            w.client.arm_owned_person_add.assert_not_called()

    def test_firm_submission_is_direct_only_and_never_opens_a_browser_for_wrong_binding(self):
        for reason in ("manual", "ip", "durable", "employee", "nonce", "session", "prior_add", "unguarded", "address_only"):
            with self.subTest(reason=reason), self.firm_submission() as w:
                if reason == "manual":
                    w.task.preview_destination["mode"] = "manual"
                elif reason == "ip":
                    w.card.entity_kind.value = "sole_proprietor"
                elif reason == "durable":
                    w.task.preview_mode = "durable_closed"
                elif reason == "employee":
                    w.task.approved_by_id = 18
                elif reason == "nonce":
                    w.task.preview_destination["submission"] = "other"
                elif reason == "session":
                    w.matches.return_value = False
                elif reason == "prior_add":
                    w.task.owned_add_state = "bound"
                elif reason == "unguarded":
                    del w.task.preview_destination["guarded_add"]
                else:
                    w.task.preview_destination["address_write"] = "requested"
                jobs.submit_person(304, 17, "nonce")
                w.factory.assert_not_called()
                w.firm_gate.assert_not_called()
                w.complete.assert_not_called()

    def test_firm_existing_requires_unique_confirmed_identity_and_trusted_guid(self):
        path = "firm_card.aspx?id=01234567-89ab-cdef-0123-456789012345"
        hit = SearchHit("Synthetic", path)
        identity = dict(url="https://sroarbitr.sro-service.ru/register/" + path, inn="1000000002",
                        ogrn="", full_name="Synthetic", short_name="")
        with self.firm_submission() as w:
            w.scenario.preflight.return_value = Preflight(duplicates=[hit], duplicate_identity_confirmed=True, firm_identity=identity)
            w.task.error = "СРОАрбитр занят."
            jobs.submit_person(304, 17, "nonce")
            self.assertEqual(w.task.status, TaskStatus.awaiting_preview)
            self.assertEqual(w.task.browser_decision, "existing_found")
            self.assertEqual(w.task.error, "")
            self.assertEqual(w.task.preview_destination["existing"], "https://sroarbitr.sro-service.ru/register/" + path)
            self.assertTrue(w.task.dry_run)
            w.firm_gate.assert_not_called()
            w.scenario.run.assert_not_called()
            w.complete.assert_not_called()
        with self.firm_submission() as w:
            w.scenario.preflight.return_value = Preflight(duplicates=[hit], duplicate_identity_confirmed=True, firm_identity=identity)
            w.matches.side_effect = [True, False]
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.submit_person(304, 17, "nonce")
            self.assertNotIn("existing", w.task.preview_destination)
            w.firm_gate.assert_not_called()
            w.fail.assert_called_once()
        for report in (
            Preflight(missing=["ИНН"]),
            Preflight(duplicates=[hit]),
            Preflight(duplicates=[hit, hit], duplicate_identity_confirmed=True),
            Preflight(duplicates=[SearchHit("Synthetic", "https://invalid.example/register/" + path)],
                      duplicate_identity_confirmed=True),
            Preflight(duplicates=[SearchHit("Synthetic", "firm_card.aspx?id=x")], duplicate_identity_confirmed=True),
        ):
            with self.subTest(report=report), self.firm_submission() as w:
                w.scenario.preflight.return_value = report
                with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                    jobs.submit_person(304, 17, "nonce")
                w.firm_gate.assert_not_called()
                w.scenario.run.assert_not_called()
                w.fail.assert_called_once()

    def test_firm_identifier_conflict_keeps_specific_message_without_add_or_retry(self):
        with self.firm_submission() as w:
            w.scenario.preflight.side_effect = SroError("conflict", code="firm_inn_conflict")
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.submit_person(304, 17, "nonce")
            w.scenario.preflight.assert_called_once()
            w.fail.assert_called_once_with(w.db, w.task, 17, failure_code="firm_inn_conflict")
            w.firm_gate.assert_not_called()
            w.client.arm_owned_firm_add.assert_not_called()

    def test_firm_timeout_can_only_retry_the_read_only_search(self):
        with self.firm_submission() as w:
            w.scenario.preflight.side_effect = jobs.BrowserTimeout("synthetic")
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.submit_person(304, 17, "nonce")
            self.assertEqual(w.scenario.preflight.call_count, 2)
            w.firm_gate.assert_not_called()
            w.fail.assert_called_once_with(w.db, w.task, 17, failure_code="firm_lookup_invalid")
            w.client.arm_owned_firm_add.assert_not_called()
        with self.firm_submission() as w:
            w.scenario.run.side_effect = jobs.BrowserTimeout("synthetic")
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.submit_person(304, 17, "nonce")
            w.owned_fail.assert_not_called()
            w.client.arm_owned_firm_add.assert_not_called()
            w.fail.assert_called_once()
        with self.firm_submission() as w:
            def lost(*args, before_add, **kwargs):
                before_add()
                raise jobs.BrowserTimeout("synthetic")
            w.scenario.run.side_effect = lost
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.submit_person(304, 17, "nonce")
            jobs.submit_person(304, 17, "nonce")
            w.owned_fail.assert_called_once_with(w.db, w.task, 17)
            w.fail.assert_called_once()
            w.client.arm_owned_firm_add.assert_called_once()
            w.complete.assert_not_called()

    def test_claim_loser_never_opens_browser_or_marks_owner_failure(self):
        with self.worker(claim=False) as w:
            jobs.prepare_sro_form(w.task.id, 17)
            w.factory.assert_not_called()
            w.complete.assert_not_called()
            w.fail.assert_not_called()

    def test_person_window_requires_the_persisted_intent_and_approving_actor(self):
        cases = (("open_sro_form", 17, False, True), ("open_sro_form", 18, False, False),
                 ("", 17, False, False), ("open_sro_form", 17, True, False))
        for marker, approver, test_mode, admitted in cases:
            with self.subTest(marker=marker, approver=approver, test_mode=test_mode):
                with self.worker(test_mode=test_mode, local_window=True) as w:
                    w.task.browser_decision = marker
                    w.task.approved_by_id = approver
                    jobs.open_person_window(w.task.id, 17)
                    if admitted:
                        w.claim.assert_called_once_with(w.db, w.task, 17, open_sro_form=True)
                        w.target_ready.assert_called_once_with(
                            w.db, w.task, 17, "https://synthetic.invalid/person", blank=True, blank_request=None,
                        )
                        w.gate_factory.assert_not_called()
                        self.assertFalse(w.factory.call_args.kwargs["operator_save_enabled"])
                    else:
                        w.factory.assert_not_called()

    def test_legacy_direct_save_and_mixed_person_save_cannot_open_browser(self):
        with self.worker(durable=True, local_window=True) as w:
            w.task.browser_decision = "save_reviewed"
            jobs.prepare_sro_form(w.task.id, 17, True)
            w.task.status = TaskStatus.awaiting_preview
            w.task.browser_decision = "save_requested"
            w.task.preview_save_enabled = True
            jobs.save_prepared_sro_form(w.task.id, 17, "legacy")
            w.factory.assert_not_called()

    def test_invalid_identity_is_rejected_before_claim_or_browser(self):
        with self.worker() as w:
            w.scenario.live_save_blockers.return_value = ["Проверьте ИНН"]
            jobs.prepare_sro_form(w.task.id, 17)
            self.assertEqual(w.task.error, "Проверьте ИНН")
            w.claim.assert_not_called()
            w.factory.assert_not_called()

    def test_recognition_only_manual_person_preview_is_close_only(self):
        with self.worker(recognition_only=True, manual_preview=True) as w:
            jobs.prepare_sro_form(w.task.id, 17)
            w.claim.assert_called_once()
            self.assertFalse(w.factory.call_args.kwargs["operator_save_enabled"])
            w.gate_factory.assert_called_once_with(w.task.id, user_id=17)
            w.scenario.run.assert_called_once()

    def test_recognition_only_cannot_auto_prepare_or_save(self):
        for options in (
            {"recognition_only": True},
            {"recognition_only": True, "manual_preview": True, "durable": True},
        ):
            with self.subTest(options=options), self.worker(**options) as w:
                jobs.prepare_sro_form(w.task.id, 17)
                w.claim.assert_not_called()
                w.factory.assert_not_called()

    def test_busy_account_exposes_failure_before_preview_claim(self):
        with self.worker(durable=True) as w:
            with (
                patch.object(jobs, "sro_account_lease", side_effect=SroAccountBusy),
                self.assertLogs(jobs.logger, level="WARNING"),
                self.assertRaises(jobs.SroJobExecutionError),
            ):
                jobs.prepare_sro_form(w.task.id, 17)
            w.claim.assert_not_called()
            w.factory.assert_not_called()

    def test_close_completes_using_only_locked_input_and_guarded_client(self):
        result = ScenarioResult(ok=True, saved=False)
        with self.worker(result=result) as w:
            jobs.prepare_sro_form(w.task.id, 17)
            w.claim.assert_called_once_with(w.db, w.task, 17)
            w.factory.assert_called_once_with(
                dry_run=True, prepare_only=True, session_state=b"synthetic-session",
                operator_save_enabled=False, owned_add_required=False,
            )
            w.gate_factory.assert_called_once_with(w.task.id, user_id=17)
            self.assertEqual(w.scenario.run.call_args.args, (w.client, "locked-input"))
            w.complete.assert_called_once_with(w.db, w.task, result, 17)
            w.fail.assert_not_called()

    def test_existing_card_test_mode_skips_lookup_and_never_enables_save(self):
        with self.worker(test_mode=True) as w:
            jobs.prepare_sro_form(w.task.id, 17)
            w.scenario.preflight.assert_not_called()
            w.factory.assert_called_once_with(
                dry_run=True, prepare_only=True, session_state=b"synthetic-session",
                operator_save_enabled=False, owned_add_required=False,
            )
            w.gate_factory.assert_called_once_with(w.task.id, user_id=17)
            w.scenario.run.assert_called_once()

    def test_durable_preview_closes_before_publishing_and_never_enables_save(self):
        result = ScenarioResult(ok=True, saved=False, screenshots=["synthetic-shot"])
        with self.worker(result=result, durable=True) as w:
            with patch.object(jobs.task_service, "approval_matches", return_value=False) as approval:
                jobs.prepare_sro_form(w.task.id, 17)
            approval.assert_not_called()
            w.factory.assert_called_once_with(
                dry_run=True, prepare_only=True, session_state=b"synthetic-session",
                operator_save_enabled=False, owned_add_required=True,
            )
            self.assertIn("on_add", w.scenario.run.call_args.kwargs)
            w.gate_factory.assert_not_called()
            w.owned_claim.assert_called_once_with(
                w.db, w.task, 17, "synthetic-principal",
            )
            w.client.arm_owned_person_add.assert_called_once_with()
            w.owned_complete.assert_called_once()
            w.scenario.verify_owned_blank_after_close.assert_called_once_with(
                w.client,
                "https://synthetic.invalid/register/person_card.aspx?id=owned-304",
                {"last_name": ""},
            )
            w.begin_durable.assert_called_once_with(
                w.db, w.task, ["synthetic-shot"], 17, destination_snapshot=None,
            )
            w.complete.assert_not_called()

    def test_owned_add_receipt_failure_is_unknown_and_never_publishes_preview(self):
        with self.worker(durable=True) as w:
            w.owned_complete.side_effect = lambda *_args: False
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.prepare_sro_form(w.task.id, 17)
            w.owned_claim.assert_called_once()
            w.owned_fail.assert_called_once_with(w.db, w.task, 17)
            w.begin_durable.assert_not_called()

    def test_refused_owned_add_claim_never_arms_or_opens_form(self):
        with self.worker(durable=True) as w:
            w.owned_claim.return_value = False
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.prepare_sro_form(w.task.id, 17)
            w.client.arm_owned_person_add.assert_not_called()
            w.scenario.run.assert_not_called()
            w.owned_complete.assert_not_called()
            w.owned_fail.assert_not_called()

    def test_post_close_owned_blank_drift_blocks_preview_without_readd(self):
        with self.worker(durable=True) as w:
            w.scenario.verify_owned_blank_after_close.side_effect = SroError(
                "synthetic changed draft", code="person_owned_drift"
            )
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.prepare_sro_form(w.task.id, 17)
            w.owned_complete.assert_called_once()
            w.owned_fail.assert_called_once()
            w.begin_durable.assert_not_called()
            w.scenario.run.assert_called_once()

    def test_durable_preview_checks_duplicates_even_under_legacy_test_mode(self):
        with self.worker(durable=True, test_mode=True) as w:
            jobs.prepare_sro_form(w.task.id, 17)
            w.scenario.preflight.assert_called_once_with(
                w.client, "locked-input", allow_partial=True,
            )
            w.factory.assert_called_once_with(
                dry_run=True, prepare_only=True, session_state=b"synthetic-session",
                operator_save_enabled=False, owned_add_required=True,
            )

    def test_durable_preview_without_explicit_new_record_purpose_is_withheld(self):
        with self.worker(durable=True) as w:
            w.task.preview_purpose = ""
            jobs.prepare_sro_form(w.task.id, 17)
            w.claim.assert_not_called()
            w.factory.assert_not_called()

    def test_qualified_entity_scenario_can_prepare_durable_preview(self):
        destination = {"opf_label": "ООО", "opf_value": "synthetic-catalogue-id"}
        result = FirmScenarioResult(ok=True, saved=False, screenshots=["synthetic-shot"],
                                    destination_snapshot=destination)
        with self.worker(durable=True, result=result) as w:
            w.task.scenario = "entity_review"
            jobs.prepare_sro_form(w.task.id, 17)
            w.scenario.run.assert_called_once()
            w.begin_durable.assert_called_once_with(
                w.db, w.task, ["synthetic-shot"], 17, destination_snapshot=destination,
            )

    def test_unqualified_entity_scenario_cannot_open_browser(self):
        with self.worker(durable=True) as w:
            w.task.scenario = "entity_review"
            w.scenario.supports_prepare = False
            jobs.prepare_sro_form(w.task.id, 17)
            w.claim.assert_not_called()
            w.factory.assert_not_called()

    def test_durable_preview_with_unexpected_save_is_not_published(self):
        result = ScenarioResult(ok=True, saved=True, screenshots=["synthetic-shot"])
        with self.worker(result=result, durable=True) as w:
            with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                jobs.prepare_sro_form(w.task.id, 17)
            w.begin_durable.assert_not_called()
            w.fail.assert_called_once()

    def test_normal_mode_existing_card_is_reported_before_form_run(self):
        for confirmed, code in ((True, "person_card_exists"), (False, "person_card_possible_duplicate")):
            with self.subTest(confirmed=confirmed), self.worker() as w:
                w.scenario.preflight.return_value = SimpleNamespace(
                    duplicates=[SimpleNamespace(name="Synthetic")], duplicate_identity_confirmed=confirmed,
                )
                with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                    jobs.prepare_sro_form(w.task.id, 17)
                w.scenario.run.assert_not_called()
                w.fail.assert_called_once_with(w.db, w.task, 17, failure_code=code)
                w.revoke.assert_not_called()

    def test_explicit_blank_skips_existing_person_and_never_arms_save(self):
        for status in (TaskStatus.writing, TaskStatus.awaiting_preview):
            with self.subTest(status=status), self.worker(local_window=True) as w:
                w.task.status = status
                w.task.browser_decision = "open_sro_form"
                w.task.approved_by_id = 17
                w.task.preview_destination = {"blank_request": "current", "debtor_card_id": 88}
                jobs.open_person_window(w.task.id, 17, "stale")
                w.claim.assert_not_called()
                jobs.open_person_window(w.task.id, 17, "current")
                w.existing_target.assert_not_called()
                w.new_target.assert_called_once_with(w.client, "locked-input", w.scenario, fresh=True)
                w.target_ready.assert_called_once_with(
                    w.db, w.task, 17, "https://synthetic.invalid/person", blank=True, blank_request="current",
                )
                self.assertTrue(w.factory.call_args.kwargs["owned_add_required"])
                self.assertFalse(w.factory.call_args.kwargs["operator_save_enabled"])
                w.client.click_save.assert_not_called()
                w.scenario.run.assert_not_called()

    def test_existing_official_card_is_used_for_chrome_preview_without_add(self):
        with self.worker(local_window=True) as w:
            w.task.browser_decision = "open_sro_form"
            w.task.approved_by_id = 17
            w.existing_target.return_value = "https://synthetic.invalid/existing"
            jobs.open_person_window(w.task.id, 17)
            w.target_ready.assert_called_once_with(
                w.db, w.task, 17, "https://synthetic.invalid/existing", blank=False, blank_request=None,
            )
            w.new_target.assert_not_called()
            w.scenario.run.assert_not_called()

    def test_uncertain_add_is_held_without_new_target_retry(self):
        with self.worker(local_window=True) as w:
            w.task.browser_decision = "open_sro_form"
            w.task.approved_by_id = 17
            w.claim.side_effect = lambda *a, **k: setattr(w.task, "browser_decision", "opening_sro_form") or True
            w.new_target.side_effect = SroError("private synthetic sentinel", code="new_person_identity_unbound")
            with self.assertLogs(jobs.logger, level="ERROR") as logs:
                with self.assertRaises(jobs.SroJobExecutionError) as error:
                    jobs.open_person_window(w.task.id, 17)
            self.assertNotIn("private synthetic sentinel", str(error.exception))
            self.assertNotIn("private synthetic sentinel", " ".join(logs.output))
            w.new_target.assert_called_once()
            w.fail.assert_called_once_with(w.db, w.task, 17, failure_code="new_person_identity_unbound")
            w.target_ready.assert_not_called()

    def test_form_failure_reports_known_reason_without_revoking_valid_login(self):
        error = SroError("sensitive synthetic sentinel", code="new_person_identity_unbound")
        with self.worker(error=error) as w:
            with self.assertLogs(jobs.logger, level="ERROR") as logs:
                with self.assertRaises(jobs.SroJobExecutionError) as raised:
                    jobs.prepare_sro_form(w.task.id, 17)
            w.fail.assert_called_once_with(
                w.db, w.task, 17, failure_code="new_person_identity_unbound",
            )
            w.revoke.assert_not_called()
            self.assertIn("new_person_identity_unbound", " ".join(logs.output))
            self.assertNotIn("sensitive synthetic sentinel", " ".join(logs.output))
            self.assertNotIn("sensitive synthetic sentinel", str(raised.exception))

    def test_timeout_does_not_revoke_office_without_confirmed_login_form(self):
        for error, rejected in ((jobs.BrowserTimeout("timeout"), False),
                                (SroError("503", code="external_session_unavailable"), False),
                                (SroError("login", code="external_session_expired"), True)):
            with self.worker(error=error) as w:
                w.client.is_logged_in.return_value = False
                w.client.login_required.return_value = True
                with self.assertLogs(jobs.logger, level="ERROR"), self.assertRaises(jobs.SroJobExecutionError):
                    jobs.prepare_sro_form(w.task.id, 17)
                if rejected:
                    w.revoke.assert_called_once_with(w.db, 17, 708)
                else:
                    w.revoke.assert_not_called()

    def test_unrecognized_failure_code_is_not_exposed(self):
        with self.worker(error=SroError("private-message", code="private-code")) as w:
            with self.assertLogs(jobs.logger, level="ERROR") as logs:
                with self.assertRaises(jobs.SroJobExecutionError):
                    jobs.prepare_sro_form(w.task.id, 17)
            w.fail.assert_called_once_with(w.db, w.task, 17)
            self.assertNotIn("private-code", " ".join(logs.output))

    def test_unrecordable_result_becomes_failure_without_browser_retry(self):
        with self.worker() as w:
            w.complete.return_value = False
            with self.assertLogs(jobs.logger, level="ERROR"):
                with self.assertRaises(jobs.SroJobExecutionError):
                    jobs.prepare_sro_form(w.task.id, 17)
            w.fail.assert_called_once_with(w.db, w.task, 17)
            w.scenario.run.assert_called_once()

    def test_duplicate_job_for_consumed_claim_is_withheld(self):
        for decision in ("preparing", "save_started", "saved", "save_unknown", "closed"):
            with self.subTest(decision=decision), self.worker() as w:
                w.task.browser_decision = decision
                jobs.prepare_sro_form(w.task.id, 17)
                w.claim.assert_not_called()
                w.factory.assert_not_called()
                w.fail.assert_not_called()

    def test_other_scenarios_cannot_enter_person_save_mode(self):
        with self.worker() as w:
            w.task.scenario = "assignment"
            jobs.prepare_sro_form(w.task.id, 17)
            w.factory.assert_not_called()
            w.claim.assert_not_called()

