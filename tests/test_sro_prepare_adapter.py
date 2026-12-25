"""Synthetic test adapter for the one-shot SRO form preparation scenario."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from sro_robot.core.models import DebtorCard, Field
from sro_robot.scenarios import person_card as person_card_module
from sro_robot.scenarios.person_card import PersonCardScenario
from sro_robot.platform.client import PERSON_ADDRESS_ADD_TARGET, SroClient
from sro_robot.platform.errors import SroError


RESUME_PATH = "/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789abcdef"
RESUME_URL = "https://synthetic.invalid" + RESUME_PATH


class _Value:
    def __init__(self, adapter: "SyntheticSroFormAdapter", key: str):
        self.adapter = adapter
        self.key = key

    def wait_for(self, *, state: str, timeout: int) -> None:
        assert state == "visible"
        assert timeout == 1000

    def input_value(self) -> str:
        return self.adapter.values.get(self.key, "")

    def locator(self, selector: str) -> "_SelectedOption":
        assert selector == "option:checked"
        return _SelectedOption(self.adapter, self.key)

    def click(self) -> None:
        if self.key == "add_button":
            self.adapter.events.append("add_blank_person")
            self.adapter.page.url = self.adapter.add_return_url


class _SelectedOption:
    def __init__(self, adapter: "SyntheticSroFormAdapter", key: str):
        self.adapter = adapter
        self.key = key

    def inner_text(self) -> str:
        return self.adapter.values.get(self.key, "")

    def get_attribute(self, name: str) -> str:
        assert name == "value"
        return self.adapter.values.get(self.key + "_value", "")


class SyntheticSroFormAdapter:
    """Implements only the client surface used by PersonCardScenario.run."""

    dry_run = True
    prepare_only = True

    def __init__(self, *, add_return_url=None, prefilled=None) -> None:
        self.cfg = SimpleNamespace(timeout_ms=1000, base_url="https://synthetic.invalid/default.aspx")
        self.page = SimpleNamespace(url="https://synthetic.invalid/register/person_list.aspx")
        self.add_return_url = add_return_url or "https://synthetic.invalid/register/person_card.aspx"
        self.values: dict[str, str] = dict(prefilled or {})
        self.events: list[str] = []
        self.closed = False

    def ensure_logged_in(self) -> None:
        self.events.append("session_ready")

    def register_selectors(self, _selectors: dict[str, str]) -> None:
        return None

    def goto(self, path: str) -> None:
        self.page.url = f"https://synthetic.invalid{path}"
        self.events.append(f"fresh_get:{path}")

    def known(self, key: str) -> bool:
        return key == "add_button"

    def require_registry_mutations(self, action: str) -> None:
        assert action == "Add"

    def require_owned_person_add_armed(self) -> None:
        return None

    def bind_live_person_address_preview(self, url: str) -> None:
        assert self.page.url == url
        self.events.append("address_preview_bound")

    def complete_live_person_address_preview(self, url: str) -> None:
        assert self.page.url == url
        self.events.append("address_preview_verified")

    def el(self, key: str) -> _Value:
        return _Value(self, key)

    def settle(self, _pause: float = 0.4) -> None:
        self.events.append("settled")

    def fill(self, key: str, value: str) -> bool:
        self.values[key] = value
        self.events.append(f"fill:{key}")
        return True

    def select_by_text(self, key: str, value: str) -> None:
        self.values[key] = value
        self.events.append(f"select:{key}")

    def shot(self, name: str, *, element=None) -> str:
        if name == "person_general_review":
            assert element.key == "person_general_panel"
        return f"synthetic://preview/{name}"

    def click_close(self) -> None:
        self.closed = True
        self.page.url = "https://synthetic.invalid/register/person_list.aspx"
        self.events.append("close_without_save")

    def bind_owned_person_form(self, url: str) -> None:
        assert self.page.url == url
        self._owned_person_form_url = url
        self.events.append("owned_person_bound")

    def bind_owned_person_preview(self, url: str) -> None:
        assert self.page.url == url
        self._owned_person_form_url = url
        self.events.append("owned_person_preview_bound")

    def bind_resumed_person_preview(self, url: str) -> None:
        assert self.page.url == url
        self.events.append("owned_person_resumed")

    def is_logged_in(self) -> bool:
        return True

    def click_save(self, **_kwargs) -> None:
        raise AssertionError("The synthetic prepare-only adapter forbids Save")


class CloseReviewGate:
    def ask(self, _screenshots: list[str]) -> str:
        return "close"


class SaveReviewGate:
    def __init__(self, change=None):
        self.change = change

    def ask(self, screenshots: list[str]) -> str:
        assert screenshots == ["synthetic://preview/general_filled"]
        if self.change:
            self.change()
        return "save"


class OperatorSaveAdapter(SyntheticSroFormAdapter):
    registry_match_seen = False
    operator_save_enabled = True

    def __init__(self, saved_url="https://synthetic.invalid/register/person_card.aspx?id=123",
                 *, add_return_url=None, refreshed_values=None):
        super().__init__(add_return_url=add_return_url)
        self.saved_url = saved_url
        self.logged_in = True
        self.refreshed_values = dict(refreshed_values) if refreshed_values is not None else None
        self.saved_snapshot = {}

    def is_logged_in(self):
        return self.logged_in

    def arm_operator_person_save(self, url):
        assert self.page.url == url
        self.events.append("armed")

    def click_operator_person_save(self):
        assert self.events[-1] == "armed"
        self.events.append("operator_save")
        self.saved_snapshot = dict(self.values)
        self.values = {}
        self.page.url = self.saved_url

    def goto(self, path: str) -> None:
        super().goto(path)
        if "/register/person_card.aspx?id=" in path:
            self.values = dict(
                self.refreshed_values if self.refreshed_values is not None else self.saved_snapshot
            )


class SroPrepareAdapterTests(unittest.TestCase):
    @staticmethod
    def card() -> DebtorCard:
        return DebtorCard(
            case_number=Field("А40-12345/2026", 1.0, "synthetic"),
            doc_date=Field("14.10.2026", 1.0, "synthetic"),
            last_name=Field("Тестов", 1.0, "synthetic"),
            first_name=Field("Иван", 1.0, "synthetic"),
            middle_name=Field("Петрович", 1.0, "synthetic"),
            inn=Field("500100732259", 1.0, "synthetic"),
        )

    def test_manual_address_preparation_binds_before_filling_or_asking(self):
        card = self.card()
        card.address = Field("Примерск", 1.0, "synthetic")
        card.address_kind = Field("registration", 1.0, "synthetic")
        adapter = SyntheticSroFormAdapter(add_return_url=RESUME_URL)
        adapter.page.expect_response = MagicMock()
        adapter.page.expect_response.return_value.__enter__.return_value.value.status = 302
        adapter.page.wait_for_url = lambda predicate, **kw: self.assertTrue(predicate(adapter.page.url))
        adapter.owned_person_add_observed = lambda: True
        gate, bind = MagicMock(), MagicMock()
        result = PersonCardScenario().run(
            adapter, card, gate, submission=True, on_submission_form=bind, prepare_address=True,
        )
        bind.assert_called_once_with(RESUME_URL)
        gate.ask.assert_not_called()
        self.assertFalse(adapter.values or result.screenshots or result.saved)

    def test_empty_held_readback_never_shows_an_editor_as_contacts(self):
        card = self.card()
        card.address = Field("Примерск", 1.0, "synthetic")
        card.address_kind = Field("registration", 1.0, "synthetic")
        adapter = SyntheticSroFormAdapter()
        adapter.goto = MagicMock(side_effect=lambda path: (
            setattr(adapter.page, "url", "https://synthetic.invalid" + path), adapter.values.clear()))
        with (
            patch.object(person_card_module, "observed_person_address", return_value=None),
            patch.object(person_card_module, "verify_person_address_blank"),
            patch.object(person_card_module, "preview_person_address") as editor,
            patch.object(person_card_module, "person_address_review_shot") as offline,
            patch.object(person_card_module, "save_person_address") as save,
        ):
            result = PersonCardScenario().run(
                adapter, card, CloseReviewGate(), submission=True, resume_record_url=RESUME_URL,
                native_address_preview=True, address_review_only=True,
            )
        self.assertEqual(result.screenshots, ["synthetic://preview/person_general_review"])
        editor.assert_not_called()
        offline.assert_not_called()
        save.assert_not_called()

    def test_resume_previews_and_discards_on_the_same_guid_without_add(self):
        card = self.card()
        card.address = Field("Синтетический адрес", 1.0, "synthetic")
        card.address_kind = Field("actual", 1.0, "synthetic")
        adapter = SyntheticSroFormAdapter()
        get = adapter.goto

        def rehydrate(path: str) -> None:
            get(path)
            adapter.values = {}

        adapter.goto = rehydrate

        def view(shots):
            self.assertEqual(shots, [
                "synthetic://preview/person_general_review", "synthetic://preview/address"
            ])
            self.assertEqual(adapter.events.count("fresh_get:" + RESUME_PATH), 4)
            self.assertEqual(adapter.values["inn"], card.form_inn)
            return "close"

        def check_address(client):
            self.assertEqual(client.page.url, RESUME_URL)
            self.assertFalse(client.values.get("first_name"))
            client.events.append("address_checked")

        with (
            patch.object(person_card_module, "verify_person_address_blank", side_effect=check_address),
            patch.object(person_card_module, "preview_person_address",
                         return_value=({}, "synthetic://preview/address")) as shot_address,
        ):
            result = PersonCardScenario().run(
                adapter, card, SimpleNamespace(ask=view), submission=True, resume_record_url=RESUME_URL,
                native_address_preview=True,
            )
        self.assertTrue(result.ok)
        self.assertFalse(result.saved)
        shot_address.assert_called_once_with(adapter, card.address.value, "actual", native_crop=True)
        self.assertLess(adapter.events.index("address_preview_verified"), adapter.events.index("fill:last_name"))
        self.assertEqual(adapter.events.count("address_checked"), 3)
        self.assertEqual(adapter.events.count("fresh_get:" + RESUME_PATH), 5)
        self.assertNotIn("add_blank_person", adapter.events)
        self.assertNotIn("close_without_save", adapter.events)

    def test_resume_refuses_nonblank_record_and_address_before_filling(self):
        nonblank = SyntheticSroFormAdapter(prefilled={"first_name": "Сохранённое поле"})
        with self.assertRaisesRegex(SroError, "was not blank"):
            PersonCardScenario().run(
                nonblank, self.card(), CloseReviewGate(), submission=True, resume_record_url=RESUME_URL,
            )
        address = SyntheticSroFormAdapter()
        with (
            patch.object(person_card_module, "verify_person_address_blank",
                         side_effect=SroError("Owned SRO card already has an address")),
            self.assertRaisesRegex(SroError, "already has an address"),
        ):
            PersonCardScenario().run(
                address, self.card(), CloseReviewGate(), submission=True, resume_record_url=RESUME_URL,
            )
        self.assertFalse(any(event.startswith("fill:") for event in nonblank.events + address.events))

    def test_address_only_resume_reads_saved_address_before_photo_and_separate_main_save(self):
        card = self.card()
        card.address = Field("Синтетический адрес", 1.0, "synthetic")
        card.address_kind = Field("actual", 1.0, "synthetic")
        adapter = OperatorSaveAdapter(saved_url=RESUME_URL)
        adapter.operator_save_enabled = False
        receipt = {"row_count": "1", "row_sha256": "a" * 64}

        def claim(url):
            self.assertEqual(url, RESUME_URL)
            adapter.events.append("address_claimed")

        def authorize(url):
            adapter.bind_owned_person_form(url)
            adapter.operator_save_enabled = True

        def save_address(client, _raw, _kind, *, before_save):
            self.assertTrue(client.operator_save_enabled)
            self.assertFalse(client.values.get("first_name"))
            before_save()
            self.assertIn("address_claimed", client.events)
            self.assertEqual(client.events[-1], "address_armed")
            client.events.append("address_saved")
            return receipt

        def verify_address(client, saved_receipt):
            self.assertEqual(saved_receipt, receipt)
            self.assertEqual(client.page.url, RESUME_URL)
            client.events.append("address_verified")

        def record(url, saved_receipt):
            self.assertEqual((url, saved_receipt), (RESUME_URL, receipt))
            self.assertEqual(adapter.events[-1], "address_verified")
            adapter.events.append("address_receipt_committed")

        def photograph(client, saved_receipt):
            self.assertEqual(saved_receipt, receipt)
            self.assertEqual(client.events[-1], "address_receipt_committed")
            self.assertFalse(client.operator_save_enabled)
            return "synthetic://preview/person_address_saved"

        def approve(shots):
            self.assertEqual(shots, [
                "synthetic://preview/person_general_review", "synthetic://preview/person_address_saved",
            ])
            self.assertNotIn("operator_save", adapter.events)
            authorize(RESUME_URL)
            return "save"

        adapter.authorize_resumed_person_address_save = authorize
        adapter.arm_resumed_person_address_write = lambda _url: adapter.events.append("address_armed")
        adapter.finish_resumed_person_address_save = lambda _url: setattr(adapter, "operator_save_enabled", False)
        gate = SimpleNamespace(ask=approve, claim_address_save=claim, record_saved_address=record)
        with (
            patch.object(person_card_module, "verify_person_address_blank"),
            patch.object(person_card_module, "save_person_address", side_effect=save_address) as child,
            patch.object(person_card_module, "verify_saved_person_address", side_effect=verify_address),
            patch.object(person_card_module, "saved_person_address_shot", side_effect=photograph),
        ):
            result = PersonCardScenario().run(
                adapter, card, gate, submission=True, resume_record_url=RESUME_URL, save_address_only=True,
            )
        self.assertTrue(result.saved)
        child.assert_called_once()
        self.assertEqual(adapter.events.count("operator_save"), 1)

    def test_address_postback_without_persistence_keeps_only_the_native_photo(self):
        card = self.card()
        card.address = Field("Синтетический адрес", 1.0, "synthetic")
        card.address_kind = Field("registration", 1.0, "synthetic")
        adapter = SyntheticSroFormAdapter()
        adapter.authorize_resumed_person_address_save = MagicMock()
        adapter.finish_resumed_person_address_save = MagicMock()
        adapter.goto = MagicMock(side_effect=lambda path: (
            setattr(adapter.page, "url", "https://synthetic.invalid" + path), adapter.values.clear()))
        gate = MagicMock()
        gate.ask.return_value = "close"
        with (
            patch.object(person_card_module, "verify_person_address_blank"),
            patch.object(person_card_module, "save_person_address") as save,
            patch.object(person_card_module, "verify_saved_person_address",
                         side_effect=SroError("no row", code="person_address_save_unknown")),
            patch.object(person_card_module, "preview_person_address") as editor,
            patch.object(adapter, "shot", side_effect=lambda name, **kwargs: name) as shot,
        ):
            def child_postback(*args, on_contacts, **kwargs):
                on_contacts(b"native contacts")
                return {"row_count": "1", "row_sha256": "a" * 64}

            save.side_effect = child_postback
            result = PersonCardScenario().run(
                adapter, card, gate, submission=True, resume_record_url=RESUME_URL,
                native_address_preview=True, save_address_only=True,
            )
        self.assertEqual(result.screenshots, ["person_general_review", "person_address_postback"])
        shot.assert_any_call("person_address_postback", captured=b"native contacts")
        self.assertFalse(result.saved)
        save.assert_called_once()
        editor.assert_not_called()
        adapter.finish_resumed_person_address_save.assert_not_called()
        gate.record_saved_address.assert_not_called()

    def test_resumed_save_rechecks_stored_blank_after_approval(self):
        card = self.card()
        card.address = Field("Синтетический адрес", 1.0, "synthetic")
        card.address_kind = Field("actual", 1.0, "synthetic")
        for stored_change in ("general", "address", None):
            with self.subTest(stored_change=stored_change):
                adapter = OperatorSaveAdapter(saved_url=RESUME_URL)
                adapter.operator_save_enabled = False
                get = adapter.goto
                checked_addresses = []

                def rehydrate(path: str) -> None:
                    get(path)
                    if adapter.operator_save_enabled and not adapter.saved_snapshot and stored_change == "general":
                        adapter.values["first_name"] = "Updated elsewhere"

                def verify_address(client):
                    checked_addresses.append(client.page.url)
                    self.assertFalse(client.values.get("first_name"))
                    if client.operator_save_enabled and stored_change == "address":
                        raise SroError("Owned SRO card already has an address")

                def approve(shots):
                    self.assertEqual(len(shots), 2)
                    self.assertEqual(adapter.values["inn"], card.form_inn)
                    self.assertEqual(checked_addresses, [RESUME_URL, RESUME_URL])
                    adapter.operator_save_enabled = True
                    adapter.bind_owned_person_form(RESUME_URL)
                    return "save"

                adapter.goto = rehydrate
                with (
                    patch.object(person_card_module, "verify_person_address_blank", side_effect=verify_address),
                    patch.object(person_card_module, "preview_person_address",
                                 return_value=({}, "synthetic://preview/address")),
                    patch.object(person_card_module, "save_person_address", return_value={"receipt": "address"}) as child,
                    patch.object(person_card_module, "verify_saved_person_address"),
                ):
                    if stored_change:
                        with self.assertRaises(SroError):
                            PersonCardScenario().run(
                                adapter, card, SimpleNamespace(ask=approve),
                                submission=True, resume_record_url=RESUME_URL, native_address_preview=True,
                            )
                        child.assert_not_called()
                        self.assertNotIn("operator_save", adapter.events)
                    else:
                        result = PersonCardScenario().run(
                            adapter, card, SimpleNamespace(ask=approve),
                            submission=True, resume_record_url=RESUME_URL, native_address_preview=True,
                        )
                        child.assert_called_once()
                        self.assertEqual(adapter.events.count("operator_save"), 1)
                        self.assertEqual(checked_addresses, [RESUME_URL, RESUME_URL, RESUME_URL])
                        self.assertEqual(result.record_url, RESUME_URL)

    def test_resume_client_promotes_only_bound_guid_without_faking_add(self):
        client = SroClient(
            cfg=SimpleNamespace(base_url="https://synthetic.invalid/default.aspx"),
            prepare_only=True, owned_add_required=True,
        )
        client.page = SimpleNamespace(url=RESUME_URL, main_frame=object())

        def editor_request(url):
            route = MagicMock()
            route.request = SimpleNamespace(
                method="POST", url=url, frame=client.page.main_frame,
                post_data=urlencode({"__EVENTTARGET": PERSON_ADDRESS_ADD_TARGET}),
            )
            route.fetch.return_value.status = 200
            client._guard_prepare_only_request(route)
            return route

        with self.assertRaises(SroError):
            client.authorize_resumed_person_save(RESUME_URL)
        client.bind_resumed_person_preview(RESUME_URL)
        with self.assertRaises(SroError):
            client.arm_owned_person_add()
        with self.assertRaises(SroError):
            client.arm_operator_person_address_add()
        editor_request(RESUME_URL).abort.assert_called_once_with("blockedbyclient")
        with self.assertRaises(SroError):
            client.authorize_resumed_person_save(RESUME_URL + "0")
        client.authorize_resumed_person_save(RESUME_URL)
        self.assertFalse(client.owned_person_add_observed())
        self.assertTrue(client.operator_save_enabled)
        client.arm_operator_person_address_add()
        editor_request(RESUME_URL + "0").abort.assert_called_once_with("blockedbyclient")
        allowed = editor_request(RESUME_URL)
        allowed.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=15_000)
        allowed.fulfill.assert_called_once()
        editor_request(RESUME_URL).abort.assert_called_once_with("blockedbyclient")
        with self.assertRaises(SroError):
            client.authorize_resumed_person_save(RESUME_URL)

    def test_default_prepare_only_rejects_save_decision(self):
        adapter = SyntheticSroFormAdapter()
        with self.assertRaisesRegex(SroError, "closing without saving only"):
            PersonCardScenario().run(adapter, self.card(), SaveReviewGate())

    def test_durable_close_requires_navigation_away_from_unsaved_card(self):
        adapter = SyntheticSroFormAdapter()

        def uncertain_close():
            adapter.events.append("close_clicked_without_navigation")

        adapter.click_close = uncertain_close
        with self.assertRaises(SroError) as caught:
            PersonCardScenario().run(adapter, self.card())
        self.assertEqual(caught.exception.code, "person_close_unverified")

    def test_operator_save_requires_identified_record_and_field_readback(self):
        add_url = "https://synthetic.invalid/register/person_card.aspx?id=opaque-123"
        for saved_url in (add_url, "https://synthetic.invalid/register/person_list.aspx"):
            with self.subTest(saved_url=saved_url):
                adapter = OperatorSaveAdapter(saved_url=saved_url, add_return_url=add_url)
                result = PersonCardScenario().run(adapter, self.card(), SaveReviewGate())
                self.assertTrue(result.ok)
                self.assertTrue(result.saved)
                self.assertEqual(result.record_url, add_url)
                self.assertEqual(adapter.events.count("operator_save"), 1)
                self.assertIn("fresh_get:/register/person_card.aspx?id=opaque-123", adapter.events)
                self.assertFalse(adapter.closed)

    def test_operator_save_requires_fresh_record_readback_not_local_form_values(self):
        add_url = "https://synthetic.invalid/register/person_card.aspx?id=opaque-123"
        refreshed_values = {
            "last_name": "Тестов",
            "first_name": "Иван",
            "middle_name": "Петрович",
            "inn": "500100732259",
            "comment": "Другой номер дела",
            "sex_select": "M",
            "status_select": "Должник",
        }
        adapter = OperatorSaveAdapter(
            saved_url=add_url,
            add_return_url=add_url,
            refreshed_values=refreshed_values,
        )
        with self.assertRaisesRegex(SroError, "read-back mismatch for comment") as caught:
            PersonCardScenario().run(adapter, self.card(), SaveReviewGate())
        self.assertEqual(caught.exception.code, "person_readback_mismatch")
        self.assertEqual(adapter.events.count("operator_save"), 1)
        self.assertEqual(adapter.events.count("fresh_get:/register/person_card.aspx?id=opaque-123"), 1)
        self.assertEqual(adapter.values["comment"], "Другой номер дела")

    def test_lost_top_save_requires_matching_fresh_person_card(self):
        from sro_robot.platform.client import CardSaveResponseLost

        for changed in (False, True):
            adapter = OperatorSaveAdapter(saved_url=RESUME_URL, add_return_url=RESUME_URL)

            def lose_response():
                OperatorSaveAdapter.click_operator_person_save(adapter)
                if changed:
                    adapter.saved_snapshot["comment"] = "Другое дело"
                raise CardSaveResponseLost("synthetic")

            adapter.click_operator_person_save = lose_response
            if changed:
                with self.assertRaisesRegex(SroError, "read-back mismatch"):
                    PersonCardScenario().run(adapter, self.card(), SaveReviewGate())
            else:
                self.assertTrue(PersonCardScenario().run(adapter, self.card(), SaveReviewGate()).saved)
            self.assertEqual(adapter.events.count("operator_save"), 1)
            self.assertEqual(adapter.events.count("fresh_get:" + RESUME_PATH), 1)

    def test_live_person_save_with_local_address_uses_only_top_level_save(self):
        card = self.card()
        card.address = Field("Учебный адрес", 1.0, "synthetic")
        adapter = OperatorSaveAdapter()
        with patch.object(person_card_module, "save_person_address") as save_address:
            result = PersonCardScenario().run(adapter, card, SaveReviewGate())
        save_address.assert_not_called()
        self.assertTrue(result.saved)
        self.assertNotIn("Адрес", result.filled)
        self.assertEqual(card.address.value, "Учебный адрес")

    def test_live_invalid_inn_is_rejected_before_opening_sro(self):
        card = self.card()
        card.inn = Field("12345", 1.0, "synthetic")
        adapter = OperatorSaveAdapter()
        with self.assertRaisesRegex(SroError, "корректным 12-значным"):
            PersonCardScenario().run(adapter, card, SaveReviewGate())
        self.assertEqual(adapter.events, [])

    def test_click_without_identified_record_is_unknown_and_never_retried(self):
        for url in (
            "https://synthetic.invalid/register/person_card.aspx",
            "https://synthetic.invalid/register/person_list.aspx",
            "https://synthetic.invalid/register/person_card.aspx?id=",
            "https://synthetic.invalid/register/person_card.aspx?id=1&id=2",
            "https://other.invalid/register/person_card.aspx?id=123",
        ):
            with self.subTest(url=url):
                adapter = OperatorSaveAdapter(saved_url=url)
                with self.assertRaisesRegex(SroError, "неизвестен"):
                    PersonCardScenario().run(adapter, self.card(), SaveReviewGate())
                self.assertEqual(adapter.events.count("operator_save"), 1)
                self.assertFalse(adapter.closed)

        add_url = "https://synthetic.invalid/register/person_card.aspx?id=opaque-original"
        for saved_url in (
            "https://synthetic.invalid/register/person_card.aspx?id=opaque-other",
            "https://other.invalid/register/person_card.aspx?id=opaque-original",
            add_url + "#fragment",
            add_url + "&extra=unexpected",
        ):
            with self.subTest(saved_url=saved_url):
                adapter = OperatorSaveAdapter(saved_url=saved_url, add_return_url=add_url)
                with self.assertRaisesRegex(SroError, "неизвестен"):
                    PersonCardScenario().run(adapter, self.card(), SaveReviewGate())
                self.assertEqual(adapter.events.count("operator_save"), 1)
                self.assertFalse(any(
                    event.startswith("fresh_get:/register/person_card.aspx?id=")
                    for event in adapter.events
                ))

    def test_field_url_or_session_drift_after_preview_blocks_browser_save(self):
        for change in (
            lambda a: a.values.update(last_name="Другой"),
            lambda a: a.values.update(status_select="Другой"),
            lambda a: setattr(a.page, "url", a.page.url + "?id=456"),
            lambda a: setattr(a, "logged_in", False),
        ):
            with self.subTest(change=change):
                adapter = OperatorSaveAdapter()
                with self.assertRaises(SroError):
                    PersonCardScenario().run(
                        adapter, self.card(), SaveReviewGate(lambda: change(adapter))
                    )
                self.assertNotIn("operator_save", adapter.events)
                self.assertNotIn("armed", adapter.events)

    def test_no_gate_or_close_never_saves_even_when_operator_save_enabled(self):
        for gate in (None, CloseReviewGate()):
            adapter = OperatorSaveAdapter()
            result = PersonCardScenario().run(adapter, self.card(), gate)
            self.assertTrue(result.ok)
            self.assertFalse(result.saved)
            self.assertTrue(adapter.closed)
            self.assertNotIn("operator_save", adapter.events)

    def test_existing_or_ambiguous_form_url_is_rejected_before_field_changes(self):
        for suffix in ("?id=123", "?ID=123", "?Id=123", "?ID=", "?id=1&id=2", "#card"):
            adapter = OperatorSaveAdapter()
            adapter.page.url = "https://synthetic.invalid/register/person_card.aspx" + suffix
            with self.subTest(suffix=suffix), self.assertRaises(SroError) as caught:
                PersonCardScenario._require_blank_new_card(adapter)
            self.assertIn(caught.exception.code, {
                "new_person_identity_unbound", "new_person_url_invalid",
            })
            self.assertEqual(adapter.values, {})

    def test_add_bound_identified_blank_form_is_accepted_and_closed_without_save(self):
        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=opaque-7c41"
        adapter = SyntheticSroFormAdapter(add_return_url=identified_url)

        result = PersonCardScenario().run(adapter, self.card(), gate=CloseReviewGate())

        self.assertTrue(result.ok)
        self.assertFalse(result.saved)
        self.assertEqual(result.record_url, "")
        self.assertEqual(adapter.events.count("add_blank_person"), 1)
        self.assertIn("fill:last_name", adapter.events)
        self.assertTrue(adapter.closed)

    def test_owned_add_receipt_is_recorded_before_any_field_fill(self):
        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=owned-1"
        adapter = SyntheticSroFormAdapter(add_return_url=identified_url)
        captured = []

        def on_add(url, baseline):
            adapter.events.append("owned_receipt_committed")
            captured.append((url, dict(baseline)))

        result = PersonCardScenario().run(adapter, self.card(), on_add=on_add)
        self.assertTrue(result.ok)
        self.assertEqual(captured[0][0], identified_url)
        self.assertEqual(captured[0][1]["last_name"], "")
        self.assertEqual(captured[0][1]["status_value"], "")
        self.assertLess(adapter.events.index("owned_receipt_committed"),
                        adapter.events.index("fill:last_name"))

    def test_owned_partial_preview_never_copies_case_number_into_inn(self):
        card = self.card()
        card.inn = Field()
        adapter = SyntheticSroFormAdapter(
            add_return_url="https://synthetic.invalid/register/person_card.aspx?id=owned-partial"
        )
        result = PersonCardScenario().run(
            adapter, card, on_add=lambda _url, _baseline: None,
        )
        self.assertTrue(result.ok)
        self.assertNotIn("fill:inn", adapter.events)
        self.assertEqual(adapter.values.get("inn", ""), "")
        self.assertEqual(adapter.values["comment"], card.case_number.value)

    def test_close_only_live_preview_keeps_case_number_out_of_inn(self):
        for unavailable in (None, "А40-12345/2026", "1234567890"):
            with self.subTest(inn=unavailable):
                card = self.card()
                card.inn = Field(unavailable)
                adapter = SyntheticSroFormAdapter()

                result = PersonCardScenario().run(adapter, card, CloseReviewGate())

                self.assertTrue(result.ok)
                self.assertTrue(adapter.closed)
                self.assertNotIn("fill:inn", adapter.events)
                self.assertEqual(adapter.values.get("inn", ""), "")
                self.assertEqual(adapter.values["comment"], card.case_number.value)

    def test_owned_address_preview_screenshot_is_in_closed_review_snapshot(self):
        card = self.card()
        card.address = Field("г. Тестовый, ул. Примерная, 1", 1.0, "synthetic")
        card.address_kind = Field("registration", 1.0, "synthetic")
        adapter = SyntheticSroFormAdapter(
            add_return_url="https://synthetic.invalid/register/person_card.aspx?id=address-preview"
        )

        def preview(_client, raw, kind):
            self.assertEqual((raw, kind), (card.address.value, "registration"))
            adapter.events.append("nested_preview_cancelled")
            return {"address_kind_select": "Адрес регистрации"}, "synthetic://preview/address_filled"

        with (
            patch.object(person_card_module.client_module, "PERSON_ADDRESS_PREVIEW_QUALIFIED", True,
                         create=True),
            patch.object(person_card_module, "preview_person_address", side_effect=preview),
        ):
            result = PersonCardScenario().run(
                adapter, card, on_add=lambda _url, _baseline: None,
            )
        self.assertEqual(result.screenshots, [
            "synthetic://preview/general_filled", "synthetic://preview/address_filled",
        ])
        self.assertLess(adapter.events.index("nested_preview_cancelled"),
                        adapter.events.index("close_without_save"))

    def test_unqualified_person_address_stops_before_owned_add(self):
        card = self.card()
        card.address = Field("г. Тестовый, ул. Примерная, 1", 1.0, "synthetic")
        card.address_kind = Field("registration", 1.0, "synthetic")
        adapter = SyntheticSroFormAdapter(
            add_return_url="https://synthetic.invalid/register/person_card.aspx?id=unqualified"
        )
        with patch.object(
            person_card_module.client_module, "PERSON_ADDRESS_PREVIEW_QUALIFIED", False,
            create=True,
        ):
            with self.assertRaises(SroError):
                PersonCardScenario().run(
                    adapter, card, on_add=lambda _url, _baseline: None,
                )
        self.assertNotIn("add_blank_person", adapter.events)

    def test_owned_add_refuses_save_decision_before_external_add(self):
        adapter = SyntheticSroFormAdapter(
            add_return_url="https://synthetic.invalid/register/person_card.aspx?id=guarded"
        )
        with self.assertRaises(SroError):
            PersonCardScenario().run(
                adapter, self.card(), SaveReviewGate(),
                on_add=lambda _url, _baseline: None,
            )
        self.assertNotIn("add_blank_person", adapter.events)

    def test_owned_address_save_writes_child_once_before_main_and_reads_back(self):
        card = self.card()
        card.address = Field("г. Тестовый, ул. Примерная, 1", 1.0, "synthetic")
        card.address_kind = Field("registration", 1.0, "synthetic")
        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=address-save"
        baseline = {
            "last_name": "", "first_name": "", "middle_name": "", "inn": "",
            "comment": "", "sex_label": "", "sex_value": "",
            "status_label": "", "status_value": "",
        }
        adapter = OperatorSaveAdapter(saved_url=identified_url)
        receipt = {"row_count": "1", "row_sha256": "a" * 64}

        def save_child(_client, raw, kind):
            self.assertEqual((raw, kind), (card.address.value, "registration"))
            adapter.events.append("nested_save")
            return receipt

        def verify_child(_client, value):
            self.assertEqual(value, receipt)
            adapter.events.append("nested_readback")

        with (
            patch.object(person_card_module.client_module, "PERSON_ADDRESS_PREVIEW_QUALIFIED", True,
                         create=True),
            patch.object(person_card_module, "verify_person_address_blank"),
            patch.object(person_card_module, "save_person_address", side_effect=save_child),
            patch.object(person_card_module, "verify_saved_person_address", side_effect=verify_child),
        ):
            result = PersonCardScenario().run(
                adapter, card, SaveReviewGate(),
                owned_record_url=identified_url, expected_baseline=baseline,
            )
        self.assertTrue(result.saved)
        self.assertLess(adapter.events.index("nested_save"),
                        adapter.events.index("operator_save"))
        self.assertLess(adapter.events.index("operator_save"),
                        adapter.events.index("nested_readback"))
        self.assertNotIn("add_blank_person", adapter.events)

    def test_owned_address_save_uncertainty_never_clicks_main_save(self):
        card = self.card()
        card.address = Field("г. Тестовый, ул. Примерная, 1", 1.0, "synthetic")
        card.address_kind = Field("registration", 1.0, "synthetic")
        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=address-unknown"
        baseline = {
            "last_name": "", "first_name": "", "middle_name": "", "inn": "",
            "comment": "", "sex_label": "", "sex_value": "",
            "status_label": "", "status_value": "",
        }
        adapter = OperatorSaveAdapter(saved_url=identified_url)
        with (
            patch.object(person_card_module.client_module, "PERSON_ADDRESS_PREVIEW_QUALIFIED", True,
                         create=True),
            patch.object(person_card_module, "verify_person_address_blank"),
            patch.object(person_card_module, "save_person_address",
                         side_effect=SroError("uncertain nested write")),
        ):
            with self.assertRaises(SroError):
                PersonCardScenario().run(
                    adapter, card, SaveReviewGate(),
                    owned_record_url=identified_url, expected_baseline=baseline,
                )
        self.assertNotIn("operator_save", adapter.events)

    def test_owned_save_with_missing_case_stops_before_owned_guid_get(self):
        card = self.card()
        card.case_number = Field()
        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=partial"
        adapter = OperatorSaveAdapter(saved_url=identified_url)
        with self.assertRaises(SroError):
            PersonCardScenario().run(
                adapter, card, SaveReviewGate(),
                owned_record_url=identified_url, expected_baseline={},
            )
        self.assertFalse(any(event.startswith("fresh_get:") for event in adapter.events))
        self.assertNotIn("operator_save", adapter.events)

    def test_person_preview_needs_identity_but_save_needs_case_and_date(self):
        card = self.card()
        card.case_number = Field()
        card.doc_date = Field()
        scenario = PersonCardScenario()
        self.assertEqual(scenario.validate_prepare(card), [])
        self.assertTrue(scenario.validate(card))
        card.first_name = Field()
        self.assertIn("Имя", scenario.validate_prepare(card))
        card.first_name = Field("Иван", 1.0, "synthetic")
        card.address = Field("г. Тестовый, ул. Примерная, 1", 1.0, "synthetic")
        self.assertIn("Тип адреса", scenario.validate_prepare(card))

    def test_person_save_rejects_inn_that_would_be_omitted_from_owned_form(self):
        card = self.card()
        scenario = PersonCardScenario()
        self.assertEqual(scenario.save_blockers(card), [])
        card.inn = Field("500100732259; private", 1.0, "synthetic")
        self.assertTrue(scenario.save_blockers(card))
        card.inn = Field("123", 1.0, "synthetic")
        self.assertTrue(scenario.save_blockers(card))
        card.inn = Field()
        self.assertEqual(scenario.save_blockers(card), [])
        card.address = Field("г. Тестовый, ул. Примерная, 1", 1.0, "synthetic")
        self.assertTrue(scenario.save_blockers(card))

    def test_owned_save_reopens_same_guid_without_add_and_rechecks_baseline(self):
        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=owned-2"
        baseline = {
            "last_name": "", "first_name": "", "middle_name": "", "inn": "",
            "comment": "", "sex_label": "", "sex_value": "",
            "status_label": "", "status_value": "",
        }
        adapter = OperatorSaveAdapter(saved_url=identified_url)
        result = PersonCardScenario().run(
            adapter, self.card(), SaveReviewGate(),
            owned_record_url=identified_url, expected_baseline=baseline,
        )
        self.assertTrue(result.saved)
        self.assertNotIn("add_blank_person", adapter.events)
        self.assertIn("owned_person_bound", adapter.events)
        self.assertEqual(adapter.events.count("operator_save"), 1)

        drift = OperatorSaveAdapter(saved_url=identified_url)
        baseline["inn"] = "changed"
        with self.assertRaises(SroError) as caught:
            PersonCardScenario().run(
                drift, self.card(), SaveReviewGate(),
                owned_record_url=identified_url, expected_baseline=baseline,
            )
        self.assertEqual(caught.exception.code, "person_owned_drift")
        self.assertNotIn("add_blank_person", drift.events)
        self.assertNotIn("operator_save", drift.events)

    def test_post_close_readback_must_match_owned_blank_baseline(self):
        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=owned-3"
        adapter = SyntheticSroFormAdapter(add_return_url=identified_url)
        owned = []
        PersonCardScenario().run(
            adapter, self.card(), on_add=lambda url, baseline: owned.append((url, baseline)),
        )
        with self.assertRaises(SroError) as caught:
            PersonCardScenario.verify_owned_blank_after_close(
                adapter, owned[0][0], owned[0][1],
            )
        self.assertEqual(caught.exception.code, "person_owned_drift")

        adapter = SyntheticSroFormAdapter(add_return_url=identified_url)
        owned = []
        original_goto = adapter.goto

        def read_blank(path):
            original_goto(path)
            if "person_card.aspx?id=" in path:
                adapter.values = {}

        adapter.goto = read_blank
        PersonCardScenario().run(
            adapter, self.card(), on_add=lambda url, baseline: owned.append((url, baseline)),
        )
        PersonCardScenario.verify_owned_blank_after_close(
            adapter, owned[0][0], owned[0][1],
        )

    def test_post_close_owned_person_readback_requires_zero_address_rows(self):
        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=blank-address"
        baseline = {
            "last_name": "", "first_name": "", "middle_name": "", "inn": "",
            "comment": "", "sex_label": "", "sex_value": "",
            "status_label": "", "status_value": "",
        }
        adapter = SyntheticSroFormAdapter(add_return_url=identified_url)
        with (
            patch.object(person_card_module.client_module, "PERSON_ADDRESS_PREVIEW_QUALIFIED", True,
                         create=True),
            patch.object(person_card_module, "verify_person_no_address_change") as verify_rows,
        ):
            PersonCardScenario.verify_owned_blank_after_close(adapter, identified_url, baseline)
        verify_rows.assert_called_once_with(adapter, 0)

    def test_owned_refresh_fills_same_guid_and_closes_without_add_or_save(self):
        owned_url = "https://synthetic.invalid/register/person_card.aspx?id=refresh-1"
        baseline = {
            "last_name": "", "first_name": "", "middle_name": "", "inn": "",
            "comment": "", "sex_label": "", "sex_value": "",
            "status_label": "", "status_value": "",
        }
        adapter = SyntheticSroFormAdapter(add_return_url=owned_url)
        result = PersonCardScenario().run(
            adapter, self.card(), owned_record_url=owned_url,
            expected_baseline=baseline,
        )
        self.assertTrue(result.ok)
        self.assertFalse(result.saved)
        self.assertIn("owned_person_preview_bound", adapter.events)
        self.assertNotIn("add_blank_person", adapter.events)
        self.assertNotIn("operator_save", adapter.events)

    def test_mismatched_add_url_wrong_origin_duplicate_id_and_nonblank_form_are_refused(self):
        for current_url, add_url, expected_code in (
            (
                "https://synthetic.invalid/register/person_card.aspx?id=opaque-2",
                "https://synthetic.invalid/register/person_card.aspx?id=opaque-1",
                "new_person_identity_unbound",
            ),
            (
                "https://other.invalid/register/person_card.aspx?id=opaque-1",
                "https://other.invalid/register/person_card.aspx?id=opaque-1",
                "new_person_url_invalid",
            ),
            (
                "https://synthetic.invalid/register/person_card.aspx?id=1&id=2",
                "https://synthetic.invalid/register/person_card.aspx?id=1&id=2",
                "new_person_identity_unbound",
            ),
        ):
            with self.subTest(current_url=current_url):
                adapter = SyntheticSroFormAdapter(add_return_url=add_url)
                adapter.page.url = current_url
                with self.assertRaises(SroError) as caught:
                    PersonCardScenario._require_blank_new_card(adapter, add_url)
                self.assertEqual(caught.exception.code, expected_code)
                self.assertFalse(adapter.closed)

        identified_url = "https://synthetic.invalid/register/person_card.aspx?id=opaque-3"
        nonblank = SyntheticSroFormAdapter(
            add_return_url=identified_url,
            prefilled={"first_name": "Existing value"},
        )
        with self.assertRaises(SroError) as caught:
            PersonCardScenario().run(nonblank, self.card(), gate=CloseReviewGate())
        self.assertEqual(caught.exception.code, "new_person_not_blank")
        self.assertFalse(nonblank.closed)
        self.assertEqual(nonblank.values, {"first_name": "Existing value"})
        self.assertFalse(any(event.startswith("fill:") for event in nonblank.events))
        self.assertNotIn("close_without_save", nonblank.events)

    def test_synthetic_fields_are_prepared_and_form_is_closed_without_save(self) -> None:
        card = DebtorCard(
            case_number=Field("А40-12345/2026", 1.0, "synthetic"),
            doc_date=Field("14.10.2026", 1.0, "synthetic"),
            last_name=Field("Тестов", 1.0, "synthetic"),
            first_name=Field("Иван", 1.0, "synthetic"),
            middle_name=Field("Петрович", 1.0, "synthetic"),
            inn=Field("500100732259", 1.0, "synthetic"),
        )
        scenario = PersonCardScenario()
        adapter = SyntheticSroFormAdapter()

        result = scenario.run(adapter, card, gate=CloseReviewGate())

        self.assertTrue(result.ok)
        self.assertFalse(result.saved)
        self.assertEqual(result.record_url, "")
        self.assertEqual(
            adapter.values,
            {
                "last_name": "Тестов",
                "first_name": "Иван",
                "middle_name": "Петрович",
                "inn": "500100732259",
                "comment": "А40-12345/2026",
                "sex_select": "M",
                "status_select": "Должник",
            },
        )
        self.assertTrue(adapter.closed)
        self.assertLess(adapter.events.index("add_blank_person"), adapter.events.index("fill:last_name"))
        self.assertEqual(adapter.events[-1], "close_without_save")
        self.assertEqual(result.filled["ИНН"], "500100732259")
        self.assertEqual(result.filled["Комментарий"], "А40-12345/2026")


if __name__ == "__main__":
    unittest.main()
