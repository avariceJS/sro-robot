"""Synthetic one-shot HTTP boundary for the owned person's nested address."""

from __future__ import annotations

import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from sro_robot.platform.client import (
    PERSON_ADDRESS_ADD_TARGET, PERSON_ADDRESS_CANCEL_TARGET,
    PERSON_ADDRESS_SAVE_SELECTOR, PERSON_ADDRESS_SAVE_TARGET, PERSON_SAVE_TARGET, SroClient,
)
from sro_robot.platform.errors import SroError
from sro_robot.platform.firm_address import verify_person_address_blank, verify_saved_person_address


BASE = "https://synthetic.invalid"
FORM = BASE + "/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789abcdef"
PATH = "/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789abcdef"


def _post(client, path, target, *, frame=None, argument="", status=200, named=False,
          extra=None, multipart=False):
    route = MagicMock()
    route.fetch.return_value.status = status
    fields = {"__EVENTTARGET": "" if named else target, "__EVENTARGUMENT": argument}
    if named:
        fields[target] = "Control"
    fields.update(extra or {})
    body = urlencode(fields, doseq=True)
    content_type = "application/x-www-form-urlencoded"
    if multipart:
        content_type = "multipart/form-data; boundary=SyntheticBoundary"
        parts = []
        for key, value in fields.items():
            for entry in value if isinstance(value, list) else [value]:
                parts.append(f'--SyntheticBoundary\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{entry}\r\n')
        parts.append('--SyntheticBoundary\r\nContent-Disposition: form-data; name="empty_upload"; filename=""\r\n'
                     'Content-Type: application/octet-stream\r\n\r\n\r\n')
        body = "".join(parts) + "--SyntheticBoundary--\r\n"
    route.request = SimpleNamespace(
        method="POST", url=BASE + path,
        post_data=body, post_data_buffer=body.encode(), headers={"content-type": content_type},
        frame=client.page.main_frame if frame is None else frame,
        response=lambda: SimpleNamespace(status=status),
    )
    client._guard_prepare_only_request(route)
    return route


class PersonAddressMutationGuardTests(unittest.TestCase):
    def client(self, *, operator_save=False):
        client = SroClient(
            cfg=SimpleNamespace(base_url=BASE + "/default.aspx"),
            prepare_only=True, owned_add_required=True,
            operator_save_enabled=operator_save,
        )
        client.page = MagicMock()
        client.page.url = FORM
        client.settle = MagicMock()
        return client

    def test_unqualified_address_actions_are_blocked(self):
        client = self.client()
        client._new_person_form_url = FORM
        with patch("sro_robot.platform.client.PERSON_ADDRESS_PREVIEW_QUALIFIED", False):
            with self.assertRaises(SroError):
                client.arm_owned_person_address_add()
            _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once_with("blockedbyclient")
            _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET).abort.assert_called_once_with("blockedbyclient")
            _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET).abort.assert_called_once_with("blockedbyclient")

    def test_live_address_preview_requires_exact_add_cancel_and_readback_before_save(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                client = self.client()
                if resumed:
                    client.bind_resumed_person_preview(FORM)
                    authorize = client.authorize_resumed_person_save
                else:
                    client.arm_owned_person_add()
                    _post(client, "/register/person_list.aspx", "ctl00$pContent$BtnAddPerson")
                    client._new_person_form_url = FORM
                    authorize = client.authorize_new_person_save
                with self.assertRaises(SroError):
                    client.bind_live_person_address_preview(FORM + "-other")
                client.bind_live_person_address_preview(FORM)
                _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once()
                with self.assertRaises(SroError):
                    client.arm_owned_person_address_cancel()
                client.arm_owned_person_address_add()
                with self.assertRaises(SroError):
                    client.arm_owned_person_address_add()
                _post(client, PATH, PERSON_ADDRESS_ADD_TARGET, frame=object()).abort.assert_called_once()
                _post(client, PATH + "-other", PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once()
                _post(client, PATH, PERSON_ADDRESS_ADD_TARGET,
                      extra={PERSON_ADDRESS_SAVE_TARGET: "Unexpected"}).abort.assert_called_once()
                add = _post(client, PATH, PERSON_ADDRESS_ADD_TARGET)
                add.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=15_000)
                add.fulfill.assert_called_once()
                _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once()
                _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, named=True).abort.assert_called_once()
                with self.assertRaises(SroError):
                    authorize(FORM)
                client.arm_owned_person_address_cancel()
                _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET, named=True).fulfill.assert_called_once()
                _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET).abort.assert_called_once()
                with self.assertRaises(SroError):
                    authorize(FORM)
                client.complete_live_person_address_preview(FORM)
                with self.assertRaises(SroError):
                    client.bind_live_person_address_preview(FORM)
                authorize(FORM)
                client.arm_operator_person_address_add()
                _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).fulfill.assert_called_once()
                _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once()

    def test_live_preview_cancel_redirect_is_uncertain_and_cannot_enable_save(self):
        client = self.client()
        client.bind_resumed_person_preview(FORM)
        client.bind_live_person_address_preview(FORM)
        client.arm_owned_person_address_add()
        _post(client, PATH, PERSON_ADDRESS_ADD_TARGET)
        client.arm_owned_person_address_cancel()
        attempt = _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET, status=307)
        attempt.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=15_000)
        attempt.abort.assert_called_once()
        _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET).abort.assert_called_once()
        with self.assertRaises(SroError):
            client.complete_live_person_address_preview(FORM)
        with self.assertRaises(SroError):
            client.authorize_resumed_person_save(FORM)

    def test_live_multipart_add_and_cancel_require_unambiguous_scoped_controls(self):
        client = self.client()
        client.bind_resumed_person_preview(FORM)
        client.bind_live_person_address_preview(FORM)
        client.arm_owned_person_address_add()
        for extra in (
            {"__EVENTTARGET": [PERSON_ADDRESS_ADD_TARGET, PERSON_SAVE_TARGET]},
            {"__eventtarget": PERSON_SAVE_TARGET},
            {"__EVENTARGUMENT": ["", ""]},
            {PERSON_SAVE_TARGET: "Unexpected"},
        ):
            with self.subTest(extra=extra):
                _post(client, PATH, PERSON_ADDRESS_ADD_TARGET, multipart=True, extra=extra).abort.assert_called_once()
        _post(client, PATH + "-other", PERSON_ADDRESS_ADD_TARGET, multipart=True).abort.assert_called_once()
        _post(client, PATH, PERSON_ADDRESS_ADD_TARGET, multipart=True, frame=object()).abort.assert_called_once()
        _post(client, PATH, PERSON_ADDRESS_ADD_TARGET, multipart=True).fulfill.assert_called_once()
        client.arm_owned_person_address_cancel()
        _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET, multipart=True, named=True,
              extra={PERSON_ADDRESS_CANCEL_TARGET: ["Cancel", "Cancel"]}).abort.assert_called_once()
        _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET, multipart=True, named=True).fulfill.assert_called_once()
        client.complete_live_person_address_preview(FORM)

    def test_multipart_child_save_releases_only_after_delivery_and_cannot_repeat(self):
        client = self.client()
        client.bind_resumed_person_preview(FORM)
        client.authorize_resumed_person_address_save(FORM)
        with self.assertRaises(SroError):
            client.finish_resumed_person_address_save(FORM)
        with self.assertRaises(SroError):
            client.arm_resumed_person_address_write(FORM)
        with self.assertRaises(SroError):
            client.arm_operator_person_save(FORM)
        _post(client, PATH, PERSON_SAVE_TARGET, named=True, multipart=True).abort.assert_called_once()
        client.arm_operator_person_address_add()
        _post(client, PATH, PERSON_ADDRESS_ADD_TARGET, multipart=True).fulfill.assert_called_once()
        with self.assertRaises(SroError):
            client.click_operator_person_address_save()
        client._person_address_save_pending = True
        _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, named=True, multipart=True).abort.assert_called_once()
        client._person_address_save_pending = False
        with self.assertRaises(SroError):
            client.arm_resumed_person_address_write(FORM + "-other")
        client.arm_resumed_person_address_write(FORM)
        with self.assertRaises(SroError):
            client.arm_resumed_person_address_write(FORM)
        with self.assertRaises(SroError):
            client.arm_operator_person_save(FORM)

        def click_child_save():
            _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, multipart=True,
                  extra={PERSON_ADDRESS_SAVE_TARGET: "Unexpected"}).abort.assert_called_once()
            _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, named=True, multipart=True,
                  extra={PERSON_ADDRESS_SAVE_TARGET: ["Save", "Save"]}).abort.assert_called_once()
            _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, named=True, multipart=True,
                  extra={PERSON_SAVE_TARGET: "Unexpected"}).abort.assert_called_once()
            _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, named=True, multipart=True).fulfill.assert_called_once()

        client.page.locator.return_value.click.side_effect = click_child_save
        client.click_operator_person_address_save()
        client.finish_resumed_person_address_save(FORM)
        self.assertFalse(client.operator_save_enabled)
        self.assertTrue(client.resumed_person_form_bound(FORM))
        with self.assertRaises(SroError):
            client.authorize_resumed_person_address_save(FORM)
        _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, multipart=True).abort.assert_called_once()
        client.authorize_resumed_person_save(FORM)
        with self.assertRaises(SroError):
            client.arm_operator_person_address_add()
        client.arm_operator_person_save(FORM)
        client.page.locator.return_value.click.side_effect = lambda: _post(
            client, PATH, PERSON_SAVE_TARGET, named=True, multipart=True,
        ).fulfill.assert_called_once()
        client.click_operator_person_save()
        _post(client, PATH, PERSON_SAVE_TARGET, named=True, multipart=True).abort.assert_called_once()

    def test_new_submission_needs_actual_add_and_same_guid_before_address_write(self):
        client = self.client()
        with self.assertRaises(SroError):
            client.authorize_new_person_save(FORM)
        client.arm_owned_person_add()
        _post(client, "/register/person_list.aspx", "ctl00$pContent$BtnAddPerson").continue_.assert_called_once()
        client._new_person_form_url = FORM
        with self.assertRaises(SroError):
            client.authorize_new_person_save(FORM + "-other")
        with self.assertRaises(SroError):
            client.arm_operator_person_address_add()
        client.authorize_new_person_save(FORM)
        with self.assertRaises(SroError):
            client.authorize_new_person_save(FORM)
        client.arm_operator_person_address_add()
        _post(client, PATH + "-other", PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once()
        _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).fulfill.assert_called_once()
        _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once()
        client.page.locator.return_value.click.side_effect = lambda: _post(
            client, PATH, PERSON_ADDRESS_SAVE_TARGET,
        ).fulfill.assert_called_once()
        client.click_operator_person_address_save()
        _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET).abort.assert_called_once()

    def test_new_person_waits_for_named_multipart_address_before_main_save(self):
        client = self.client()
        client.arm_owned_person_add()
        _post(client, "/register/person_list.aspx", "ctl00$pContent$BtnAddPerson")
        client._new_person_form_url = FORM

        def child(**options):
            return _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, named=True, multipart=True, **options)

        child().abort.assert_called_once()
        client.authorize_new_person_save(FORM)
        client.arm_operator_person_address_add()
        _post(client, PATH, PERSON_ADDRESS_ADD_TARGET, multipart=True).fulfill.assert_called_once()
        child().abort.assert_called_once()
        wait = client.page.expect_response.return_value

        def dispatch_after_click(*_):
            client.page.locator.return_value.click.assert_called_once()
            child(frame=object()).abort.assert_called_once()
            child(extra={PERSON_SAVE_TARGET: "Сохранить"}).abort.assert_called_once()
            route = child()
            route.fulfill.assert_called_once()
            self.assertTrue(client.page.expect_response.call_args.args[0](SimpleNamespace(request=route.request)))
            child().abort.assert_called_once()

        wait.__exit__.side_effect = dispatch_after_click
        client.click_operator_person_address_save()
        wait.__exit__.side_effect = None
        client.cfg.timeout_ms = 1000
        client.el, client.sel = MagicMock(), MagicMock()
        client.el.return_value.is_visible.return_value = True
        client.el.return_value.evaluate.return_value = "Адрес регистрации Примерск"
        with self.assertRaises(SroError):
            verify_person_address_blank(client)
        client.arm_operator_person_save(FORM)
        client.page.locator.return_value.click.side_effect = lambda: _post(
            client, PATH, PERSON_SAVE_TARGET, multipart=True,
        ).fulfill.assert_called_once()
        client.click_operator_person_save()
        verify_saved_person_address(client, {
            "row_count": "1", "row_sha256": hashlib.sha256("Адрес регистрации Примерск".encode()).hexdigest(),
        })
        client.el.return_value.click.assert_not_called()
        with self.assertRaises(SroError):
            client.click_operator_person_save()
        child().abort.assert_called_once()

    def test_live_address_post_never_follows_a_redirect_or_replays(self):
        client = self.client()
        client.arm_owned_person_add()
        _post(client, "/register/person_list.aspx", "ctl00$pContent$BtnAddPerson")
        client._new_person_form_url = FORM
        client.authorize_new_person_save(FORM)
        client.arm_operator_person_address_add()
        _post(client, PATH, PERSON_ADDRESS_ADD_TARGET)
        requests = []
        client.page.locator.return_value.click.side_effect = lambda: requests.append(
            _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET, status=307)
        )
        with self.assertRaises(SroError):
            client.click_operator_person_address_save()
        requests[0].fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=15_000)
        requests[0].abort.assert_called_once()
        _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET).abort.assert_called_once()

    def test_preview_add_cancel_exact_guid_main_frame_one_shot(self):
        client = self.client()
        client._new_person_form_url = FORM
        with patch("sro_robot.platform.client.PERSON_ADDRESS_PREVIEW_QUALIFIED", True):
            _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once_with("blockedbyclient")
            client.arm_owned_person_address_add()
            _post(client, PATH, PERSON_ADDRESS_ADD_TARGET, frame=object()).abort.assert_called_once_with("blockedbyclient")
            _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).continue_.assert_called_once()
            _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).abort.assert_called_once_with("blockedbyclient")
            client.arm_owned_person_address_cancel()
            _post(client, "/register/person_card.aspx?id=other", PERSON_ADDRESS_CANCEL_TARGET).abort.assert_called_once_with("blockedbyclient")
            _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET).continue_.assert_called_once()
            _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET).abort.assert_called_once_with("blockedbyclient")
            _post(client, PATH, PERSON_ADDRESS_SAVE_TARGET).abort.assert_called_once_with("blockedbyclient")

    def test_operator_nested_save_consumes_exact_post_before_network(self):
        client = self.client(operator_save=True)
        client.bind_owned_person_form(FORM)
        with patch("sro_robot.platform.client.PERSON_ADDRESS_PREVIEW_QUALIFIED", True):
            client.arm_operator_person_address_add()
            _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).continue_.assert_called_once()
            calls = []

            def click():
                calls.append(_post(client, PATH, PERSON_ADDRESS_SAVE_TARGET))
                calls.append(_post(client, PATH, PERSON_ADDRESS_SAVE_TARGET))

            client.page.locator.return_value.click.side_effect = click
            client.click_operator_person_address_save()
            calls[0].continue_.assert_called_once()
            calls[1].abort.assert_called_once_with("blockedbyclient")
            client.page.locator.assert_called_once_with(PERSON_ADDRESS_SAVE_SELECTOR)
            with self.assertRaises(SroError):
                client.click_operator_person_address_save()

    def test_operator_editor_cancel_is_only_before_nested_save(self):
        client = self.client(operator_save=True)
        client.bind_owned_person_form(FORM)
        with patch("sro_robot.platform.client.PERSON_ADDRESS_PREVIEW_QUALIFIED", True):
            client.arm_operator_person_address_add()
            _post(client, PATH, PERSON_ADDRESS_ADD_TARGET).continue_.assert_called_once()
            client.arm_operator_person_address_cancel()
            _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET, argument="unexpected").abort.assert_called_once_with("blockedbyclient")
            _post(client, PATH, PERSON_ADDRESS_CANCEL_TARGET).continue_.assert_called_once()
            with self.assertRaises(SroError):
                client.click_operator_person_address_save()


if __name__ == "__main__":
    unittest.main()
