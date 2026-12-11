from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from sro_robot.platform.assignment_print import (
    AssignmentPrintClient,
    COMMON_SELECTORS,
    PERSON_LIST_PATH,
    PERSON_SELECTORS,
    PractitionerCardClient,
    _EXPORT,
    _LIST,
    _ORIGIN,
    _PERSON_SEARCH_TARGET,
    _PRINT_TARGET,
    _SEARCH_TARGET,
    _matching_cards,
)
from sro_robot.platform.errors import SroError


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

    def test_practitioner_lookup_cannot_submit_numbered_print_or_open_add(self):
        self.client = PractitionerCardClient(b"{}")
        self.client.page = SimpleNamespace(main_frame=object())
        person = _CARD_URL.replace("assignment_card.aspx", "person_card.aspx")
        good = self.request(person)
        good.fetch.assert_called_once_with(max_redirects=0, timeout=12_000)
        good.fulfill.assert_called_once()
        unexpected = self.request(person, status=302, location=person.partition("?")[0])
        unexpected.abort.assert_called_once()
        unexpected.fulfill.assert_not_called()
        self.request(person.partition("?")[0]).abort.assert_called_once()
        self.request(person, "POST", {"__EVENTTARGET": "ctl00$pContent$TabPanel9$BtnOkItemPrintReg"}).abort.assert_called_once()

    def test_practitioner_search_rejects_even_a_same_list_redirect(self):
        self.client = PractitionerCardClient(b"{}")
        self.client.page = SimpleNamespace(main_frame=object())
        url = _ORIGIN + PERSON_LIST_PATH
        field = "ctl00$pContent$ctrl_search$txtSearch"
        name = "Синтетический Управляющий"
        fields = {"__EVENTTARGET": _PERSON_SEARCH_TARGET, field: name}
        self.client._post = (url, _PERSON_SEARCH_TARGET, field, name)
        redirect = self.request(url, "POST", fields, status=302, location=PERSON_LIST_PATH)
        redirect.abort.assert_called_once()
        redirect.fulfill.assert_not_called()
        self.client._post = (url, _PERSON_SEARCH_TARGET, field, name)
        self.request(url, "POST", fields).fulfill.assert_called_once()

    def test_practitioner_lookup_matches_saved_name_and_registry_number(self):
        client = PractitionerCardClient(b"{}")
        page = client.page = Mock()
        first_card = _CARD_URL.replace("assignment_card.aspx", "person_card.aspx")
        second_card = first_card.replace("11111111", "22222222")
        name = "Синтетический Иван Иванович"
        locators = {selector: Mock() for selector in (*PERSON_SELECTORS.values(), COMMON_SELECTORS["search_input"])}
        locators[PERSON_SELECTORS["result_links"]].evaluate_all.return_value = [[first_card, name], [second_card, name]]
        for value, key in zip(name.split(), ("last_name", "first_name", "middle_name")):
            locators[PERSON_SELECTORS[key]].input_value.return_value = value
        page.locator.side_effect = locators.__getitem__
        heading = page.get_by_role.return_value
        heading.count.return_value = 1
        heading.locator.return_value.inner_text.side_effect = lambda: (
            "Номер в реестре\n123" if page.url == first_card else "Номер в реестре\n456"
        )
        page.goto.side_effect = lambda url, **options: setattr(page, "url", url)
        with patch.object(client, "is_logged_in", return_value=True), patch.object(client, "_postback"), patch.object(client, "settle"):
            self.assertEqual(client.find_practitioner(name, "0456"), second_card)
            with self.assertRaises(SroError):
                client.find_practitioner(name, "789")
