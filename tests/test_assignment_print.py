from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from playwright.sync_api import sync_playwright

from sro_robot.platform.assignment_print import (
    AssignmentPrintClient,
    AssignmentRegistryClient,
    COMMON_SELECTORS,
    PERSON_LIST_PATH,
    PERSON_SELECTORS,
    PractitionerCardClient,
    _EXPORT,
    _LIST,
    _KIND_NAME,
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

    def test_registry_check_forbids_cards_exports_redirects_replay_and_changed_search_type(self):
        self.client = AssignmentRegistryClient(b"{}")
        self.client.page = SimpleNamespace(main_frame=object())
        url = _ORIGIN + _LIST
        self.request(url).fulfill.assert_called_once()
        for forbidden in (url, url + "?cmd=add", _CARD_URL, _CARD_URL.split("?")[0], _ORIGIN + _EXPORT_PATH):
            self.request(forbidden).abort.assert_called_once()
        self.client._kind = "case"
        self.client._post = (url, _SEARCH_TARGET, _SEARCH_FIELD, _CASE)
        fields = {"__EVENTTARGET": _SEARCH_TARGET, _SEARCH_FIELD: _CASE, _KIND_NAME: "case"}
        for other in ({"__EVENTTARGET": _PRINT_TARGET}, {_KIND_NAME: ["case", "other"]},
                      {_SEARCH_FIELD: "other"}, {"ctl00$BtnAdd": "1"}):
            self.request(url, "POST", {**fields, **other}).abort.assert_called_once()
        self.request(url, "POST", fields, status=302, location=_LIST).abort.assert_called_once()
        self.request(url, "POST", fields).abort.assert_called_once()

    def test_offline_webforms_rechecks_the_replaced_search_and_avoids_false_negatives(self):
        def form(value, total, row=""):
            return f"""<!doctype html><meta charset="utf-8">Вы вошли как Тест
                <form method="post"><input type="hidden" name="__EVENTTARGET">
                <select id="{_KIND_NAME.replace('$', '_')}" name="{_KIND_NAME}"><option value="case">№</option></select>
                <input id="{_SEARCH_FIELD.replace('$', '_')}" name="{_SEARCH_FIELD}" value="{value}">
                <a href="javascript:__doPostBack('{_SEARCH_TARGET}','')">Поиск</a></form>
                <script>function __doPostBack(target) {{
                  document.forms[0].elements.__EVENTTARGET.value=target;document.forms[0].submit()
                }}</script><div>Найдено записей: {total}</div>{row}"""

        row = f'<table><tr><td><a href="{_CARD_URL}">{_CASE}</a></td></tr></table>'
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            for after, expected in (
                (form(_CASE, 0), "not_found"), (form(_CASE, 1, row), "candidate"),
                (form(_CASE, 2, row), "multiple"), (form("", 0), None),
                (form(_CASE, 0, row), None), (form(_CASE, 1, row.replace(_CASE, "А40-33/2099")), None),
                (form(_CASE, "?"), None), (form(_CASE, 0).replace(">№<", ">ФИО<"), None),
            ):
                with self.subTest(expected=expected):
                    page = browser.new_page(offline=True, service_workers="block")
                    page.set_default_timeout(2500)
                    client = AssignmentRegistryClient(b"{}")
                    client.page = page
                    requests = []

                    def respond(route):
                        requests.append((route.request.method, route.request.url))
                        body = after if route.request.method == "POST" else form("", 9)
                        # Exercise the guard with a local transport that cannot issue a request.
                        client._guard_prepare_only_request(SimpleNamespace(
                            request=route.request, abort=route.abort,
                            fetch=lambda **kw: SimpleNamespace(status=200, headers={}),
                            fulfill=lambda **kw: route.fulfill(content_type="text/html", body=body),
                        ))

                    page.route("**/*", respond)
                    with patch.object(client, "settle"):
                        if expected:
                            self.assertEqual(client.inspect_docket(_CASE), expected)
                        else:
                            with self.assertRaises(SroError):
                                client.inspect_docket(_CASE)
                    self.assertEqual(requests, [(method, _ORIGIN + _LIST) for method in ("GET", "POST")])
                    page.close()
            browser.close()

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
