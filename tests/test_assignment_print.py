from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from urllib.parse import urlencode

from sro_robot.platform.assignment_print import (
    AssignmentPrintClient,
    _EXPORT,
    _LIST,
    _ORIGIN,
    _PRINT_TARGET,
    _SEARCH_TARGET,
    _matching_cards,
)


_CASE = "А40-1789/2099"
_CARD_URL = _ORIGIN + "/register/assignment_card.aspx?id=11111111-2222-3333-4444-555555555555"
_EXPORT_PATH = _EXPORT + "?" + urlencode({"file": "synthetic.docx", "delete": "y"})
_SEARCH_FIELD = "ctl00$pContent$TabContainer1$TabPanel1$ctrl_search_type$txtSearch"
_PRINT_FIELD = "ctl00$pContent$TabContainer1$TabPanel1$dd_print_form"


class AssignmentPrintBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.client = AssignmentPrintClient(b"{}")
        self.client.page = SimpleNamespace(main_frame=object())

    def request(self, url, method="GET", fields=None, *, status=200, location="", frame=None, multipart=False):
        if multipart:
            body = "".join(
                f'--test-boundary\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
                for key, value in (fields or {}).items()
            ) + "--test-boundary--\r\n"
            encoding = "multipart/form-data; boundary=test-boundary"
        else:
            body = urlencode(fields or {}, doseq=True)
            encoding = "application/x-www-form-urlencoded"
        route = Mock()
        route.request = SimpleNamespace(
            url=url, method=method, post_data_buffer=body.encode("utf-8"),
            headers={"content-type": encoding},
            frame=frame if frame is not None else self.client.page.main_frame,
            is_navigation_request=lambda: True,
        )
        route.fetch.return_value = SimpleNamespace(status=status, headers={"location": location})
        self.client._guard_prepare_only_request(route)
        return route

    def test_search_only_accepts_the_exact_webforms_field_and_target_once(self):
        url = _ORIGIN + _LIST
        self.client._post = (url, _SEARCH_TARGET, _SEARCH_FIELD, _CASE)
        fields = {"__EVENTTARGET": _SEARCH_TARGET, "__EVENTARGUMENT": "", _SEARCH_FIELD: _CASE}
        self.request(url, "POST", {**fields, "__EVENTTARGET": [_SEARCH_TARGET, "BtnSave"]}).abort.assert_called_once()
        self.request(url, "POST", {**fields, "ctl00$BtnSave": "1"}).abort.assert_called_once()
        self.request(url, "POST", fields, frame=object()).abort.assert_called_once()
        self.request(url, "POST", fields, multipart=True).fulfill.assert_called_once()
        self.request(url, "POST", fields).abort.assert_called_once()

    def test_print_redirect_is_limited_to_a_single_expected_export(self):
        self.client._post = (_CARD_URL, _PRINT_TARGET, _PRINT_FIELD, "approved-template")
        self.client._receiving_export = True
        fields = {"__EVENTTARGET": _PRINT_TARGET, _PRINT_FIELD: "approved-template"}
        self.request(_CARD_URL, "POST", {**fields, _PRINT_FIELD: "other-template"}).abort.assert_called_once()
        self.request(_CARD_URL, "POST", fields, status=302, location=_EXPORT_PATH, multipart=True).fulfill.assert_called_once()
        self.request(_ORIGIN + _EXPORT + "?file=../other.docx&delete=y").abort.assert_called_once()
        self.request(_ORIGIN + _EXPORT_PATH).continue_.assert_called_once()
        self.request(_ORIGIN + _EXPORT_PATH).abort.assert_called_once()

    def test_print_cannot_redirect_a_post_or_open_a_new_appointment(self):
        self.client._post = (_CARD_URL, _PRINT_TARGET, _PRINT_FIELD, "approved-template")
        fields = {"__EVENTTARGET": _PRINT_TARGET, _PRINT_FIELD: "approved-template"}
        self.request(_CARD_URL, "POST", fields, status=307, location=_EXPORT_PATH).abort.assert_called_once()
        self.request(_CARD_URL.split("?")[0]).abort.assert_called_once()
        self.request(_CARD_URL.replace("sroarbitr.sro-service.ru", "other.test")).abort.assert_called_once()

    def test_cards_must_have_a_matching_row_and_a_saved_uuid(self):
        other = _CARD_URL.replace("11111111", "22222222")
        self.assertEqual(_matching_cards([
            [_CARD_URL, "А40 — 1789 / 2099"],
            [_CARD_URL, _CASE],
            [other, "А40-1789/2098"],
            [_CARD_URL.split("?")[0], _CASE],
        ], _CASE), {_CARD_URL})
