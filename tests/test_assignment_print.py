from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from sro_robot.platform.assignment_binding import AssignmentBindingClient
from sro_robot.platform.assignment_print import (
    AssignmentPrintClient,
    AssignmentRegistryClient,
    COMMON_SELECTORS,
    PERSON_LIST_PATH,
    PERSON_SELECTORS,
    PractitionerCardClient,
    PRINT_FORMS,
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
        self.client._print_fields = {"debtor": "selected"}
        fields = {"__EVENTTARGET": _PRINT_TARGET, _PRINT_FIELD: "approved-template", "debtor": "selected"}
        self.request(_CARD_URL, "POST", {**fields, _PRINT_FIELD: "other-template"}).abort.assert_called_once()
        posted = self.request(_CARD_URL, "POST", fields, status=302, location=_EXPORT_PATH, multipart=True)
        posted.fulfill.assert_called_once_with(status=200, content_type="text/html", body="<html></html>")
        self.request(_CARD_URL, "POST", fields).abort.assert_called_once()
        self.request(_ORIGIN + _EXPORT + "?file=../other.docx&delete=y").abort.assert_called_once()
        self.request(_ORIGIN + _EXPORT_PATH).abort.assert_called_once()
        self.client.page.context = Mock()
        get = self.client.page.context.request.get
        get.return_value = SimpleNamespace(url=_ORIGIN + _EXPORT_PATH, status=200, body=lambda: b"PK\x03\x04file")
        self.assertEqual(self.client._receive(self.client._print_response, _CARD_URL, 100, title="Выписка"),
                         ("Выписка.docx", b"PK\x03\x04file"))
        get.assert_called_once_with(_ORIGIN + _EXPORT_PATH, max_redirects=0, max_retries=0, timeout=20_000)

    def test_print_follows_one_html_link_or_a_direct_pdf_without_a_browser_download(self):
        self.client.page.context = Mock()
        get = self.client.page.context.request.get
        get.return_value = SimpleNamespace(url=_ORIGIN + _EXPORT_PATH, status=200, body=lambda: b"PK\x03\x04file")
        script = f"<script>window.open('{_EXPORT_PATH}')</script>"
        response = SimpleNamespace(status=200, headers={"content-type": "text/html"}, text=lambda: script)
        self.assertEqual(self.client._receive(response, _CARD_URL, 100, title="Письмо")[1], b"PK\x03\x04file")
        for unsafe in (script + script, script.replace("synthetic", "../other"), "<p>Войдите</p>"):
            response.text = lambda: unsafe
            with self.assertRaises(SroError):
                self.client._receive(response, _CARD_URL, 100, title="Письмо")
        for status in (307, 308):
            with self.assertRaises(SroError):
                self.client._receive(SimpleNamespace(status=status), _CARD_URL, 100, title="Письмо")
        response = SimpleNamespace(status=200, headers={}, body=lambda: b"%PDF-test")
        self.assertEqual(self.client._receive(response, _CARD_URL, 100, title="Письмо"), ("Письмо.pdf", b"%PDF-test"))
        get.assert_called_once()

    def test_slow_verified_card_get_has_its_own_budget_before_any_print_post(self):
        page = self.client.page = Mock(url=_CARD_URL)
        def slow_get(url, *, wait_until, timeout=12_000):
            if timeout < 28_000:
                raise BrowserTimeout("delayed card")
        page.goto.side_effect = slow_get
        values = dict(case_date="01.01.2099", workflow_mode="refusal", protocol_date="03.01.2099",
                      protocol_number="1", protocol_item_number="7")
        with patch.object(self.client, "is_logged_in", return_value=False), self.assertRaisesRegex(
                SroError, "не открыл сохранённое назначение"):
            self.client.download(_CARD_URL, _CASE, PRINT_FORMS["refusal_extract"], byte_limit=1024,
                                 values=values, selectors={})
        page.goto.assert_called_once_with(_CARD_URL, wait_until="domcontentloaded", timeout=45_000)
        page.locator.assert_not_called()
        self.assertIsNone(self.client._post)

    def test_offline_print_rechecks_the_actual_post_including_bound_ids_and_act(self):
        panel = _PRINT_FIELD.removesuffix("dd_print_form")
        debtor = panel + "ctrl_select_debtor$h_in_doc"
        values = dict(case_date="01.01.2099", workflow_mode="refusal", publication="0", protocol_date="03.01.2099",
                      protocol_number="1", protocol_item_number="7")
        fields = {panel + name: value for name, value in dict(
            txt_as_file_num_px="А40", txt_as_file_num="1789/2099", dt_as_file_date=values["case_date"],
            txt_as_protocol_num_1="1", txt_as_protocol_pt_1="7", dt_as_protocol_date_1=values["protocol_date"],
            cb_as_reject="on",
        ).items()}
        manager = panel + "ctrl_as_owner$h_in_doc"
        selectors = {debtor: "a1234567-1234-5678-1234-567890abcdef", manager: "00000000-0000-0000-0000-000000000000"}
        appointment = "ctl00$pContent$dt_as_date_ass"
        fields.update(selectors)
        fields[appointment] = ""
        form = PRINT_FORMS["refusal_extract"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = self.client.page = browser.new_page(offline=True, service_workers="block")
            page.set_default_timeout(2500)
            posted = []

            def respond(route):
                if route.request.method == "GET":
                    inputs = "".join(f'<input id="{key.replace("$", "_")}" name="{key}" value="{value}">'
                                     for key, value in actual.items())
                    route.fulfill(content_type="text/html", body=f"""<!doctype html><meta charset="utf-8">
                        Вы вошли как Тест<form method="post"><input type="hidden" name="__EVENTTARGET">
                        {inputs}<select id="{_PRINT_FIELD.replace('$', '_')}" name="{_PRINT_FIELD}">
                        <option value="print-id">{form}</option></select>
                        <a href="javascript:__doPostBack('{_PRINT_TARGET}','')">Печать</a></form>
                        <script>function __doPostBack(target) {{
                          document.forms[0].elements.__EVENTTARGET.value=target;
                          setTimeout(() => document.forms[0].submit(), 10);
                        }}</script>""")
                    return

                def fetch(**kwargs):
                    posted.append(route.request.url)
                    return SimpleNamespace(status=200, headers={}, body=lambda: b"%PDF-test")

                self.client._guard_prepare_only_request(SimpleNamespace(
                    request=route.request, abort=route.abort, fetch=fetch, fulfill=route.fulfill,
                ))

            def download():
                return self.client.download(_CARD_URL, _CASE, form, values=values, byte_limit=1024,
                                            selectors=selectors)

            page.route("**/*", respond)
            for key in (debtor, manager, appointment, panel + "dt_as_file_date", panel + "cb_as_reject",
                        panel + "cb_as_visible", panel + "txt_as_protocol_pt_1"):
                actual = {**fields, key: "changed"}
                with self.assertRaisesRegex(SroError, "изменились реквизиты"):
                    download()
            self.assertEqual(posted, [])
            actual = {**fields, debtor: selectors[debtor].upper()}
            self.assertEqual(download(), (form + ".pdf", b"%PDF-test"))
            self.assertEqual(posted, [_CARD_URL])
            browser.close()

    def test_registry_check_forbids_cards_exports_redirects_replay_and_changed_search_type(self):
        self.client = AssignmentRegistryClient(b"{}")
        self.client.page = SimpleNamespace(main_frame=object())
        url = _ORIGIN + _LIST
        self.request(url).fulfill.assert_called_once()
        for forbidden in (url, url + "?cmd=add", _CARD_URL, _CARD_URL.split("?")[0], _ORIGIN + _EXPORT_PATH):
            self.request(forbidden).abort.assert_called_once()
        self.client._kind = "case"
        self.client._filters = {"archive": "0"}
        self.client._post = (url, _SEARCH_TARGET, _SEARCH_FIELD, _CASE)
        fields = {"__EVENTTARGET": _SEARCH_TARGET, _SEARCH_FIELD: _CASE, _KIND_NAME: "case", "archive": "0"}
        for other in ({"archive": "1"}, {"__EVENTTARGET": _PRINT_TARGET}, {_KIND_NAME: ["case", "other"]},
                      {_SEARCH_FIELD: "other"}, {"ctl00$BtnAdd": "1"}):
            self.request(url, "POST", {**fields, **other}).abort.assert_called_once()
        self.request(url, "POST", fields, status=302, location=_LIST).abort.assert_called_once()
        self.request(url, "POST", fields).abort.assert_called_once()

    def test_slow_registry_scripts_and_styles_share_the_search_deadline(self):
        client = AssignmentRegistryClient(b"{}")
        client._registry_assets = {}
        route = Mock()
        route.request.method = "GET"
        route.request.headers = {}
        route.request.is_navigation_request.return_value = False
        route.fetch.return_value = SimpleNamespace(status=200, headers={}, url=_ORIGIN + "/app.js")
        with patch("sro_robot.platform.assignment_print.time") as clock:
            client._registry_deadline = 190
            clock.monotonic.return_value = 100
            route.request.resource_type, route.request.url = "script", _ORIGIN + "/app.js"
            client._fetch_get(route)
            route.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=60_000)
            route.fetch.reset_mock()
            clock.monotonic.return_value = 145
            client._fetch_get(route)
            route.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=45_000)
            route.fetch.reset_mock()
            clock.monotonic.return_value = 186
            route.request.resource_type, route.request.url = "stylesheet", _ORIGIN + "/app.css"
            client._fetch_get(route)
            route.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=4_000)
            clock.monotonic.return_value = 190
            with self.assertRaises(BrowserTimeout):
                client._fetch_get(route)
            route.fetch.assert_called_once()
            route.fetch.reset_mock()
            client._registry_deadline = None
            client._fetch_get(route)
            route.fetch.assert_called_once_with(max_redirects=0, timeout=20_000)

    def test_only_fresh_public_assets_are_reused_within_one_registry_lookup(self):
        client = AssignmentRegistryClient(b"{}")
        client.page = Mock()
        route = Mock()
        url = _ORIGIN + "/ScriptResource.axd?d=one"
        headers = {"cache-control": "public", "expires": "Thu, 01 Jan 2099 00:00:00 GMT",
                   "content-type": "application/javascript; charset=utf-8"}
        request = route.request
        request.method, request.url, request.resource_type = "GET", url, "script"
        request.is_navigation_request.return_value = False
        request.headers = {}
        route.fetch.return_value = SimpleNamespace(status=200, headers=headers, url=url)
        def exercise(docket):
            client._guard_prepare_only_request(route)
            client._guard_prepare_only_request(route)
            route.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=60_000)
            self.assertEqual(route.fulfill.call_count, 2)
            request.url = url + "2"
            client._guard_prepare_only_request(route)
            self.assertEqual(route.fetch.call_count, 2)
            request.url = url
            raise BrowserTimeout("private")

        with patch.object(client, "_inspect_lists", side_effect=exercise), self.assertRaises(SroError) as timeout:
            client.inspect_docket(_CASE)
        self.assertEqual(timeout.exception.code, "registry_timeout")
        self.assertIsNone(client._registry_assets)
        client._guard_prepare_only_request(route)
        self.assertEqual(route.fetch.call_count, 3)
        for change in ({"cache-control": "private"}, {"set-cookie": "synthetic"}, {"vary": "Cookie"},
                       {"expires": "invalid"}, {"expires": "Fri, 01 Jan 1999 00:00:00 GMT"},
                       {"content-type": "text/html"}, {"cache-control": "public, no-store"}):
            client._registry_assets = {}
            route.fetch.reset_mock()
            route.fetch.return_value = SimpleNamespace(status=200, headers={**headers, **change}, url=url)
            client._guard_prepare_only_request(route)
            client._guard_prepare_only_request(route)
            self.assertEqual(route.fetch.call_count, 2, change)
            self.assertFalse(client._registry_assets)

    def test_late_style_response_cannot_undo_a_completed_search_during_close(self):
        client = AssignmentRegistryClient(b"{}")
        client.page = Mock()
        route = Mock()
        route.request.url = _ORIGIN + "/form.css"
        route.request.method, route.request.resource_type = "GET", "stylesheet"
        route.request.is_navigation_request.return_value = False
        route.fetch.return_value.status = 200
        route.fulfill.side_effect = BrowserError("Route.fulfill: Response has been disposed")
        with self.assertRaises(BrowserError):
            client._guard_prepare_only_request(route)
        client._ctx = Mock()
        client._ctx.close.side_effect = lambda: client._guard_prepare_only_request(route)
        client.__exit__(None, None, None)
        self.assertEqual(route.fulfill.call_count, 1)
        route.continue_.assert_not_called()
        route.abort.assert_called_once_with("blockedbyclient")

        # A route that was already fulfilling when close began may also lose
        # its background response. A live tab must still surface that failure.
        client = AssignmentRegistryClient(b"{}")
        client.page = Mock()
        def finish_during_close(**kwargs):
            client.__exit__(None, None, None)
            raise BrowserError("Route.fulfill: Response has been disposed")
        route.fulfill.side_effect = finish_during_close
        client._guard_prepare_only_request(route)
        self.assertEqual(route.fulfill.call_count, 2)

    def test_registry_rejects_failed_initial_response_even_with_a_search_form(self):
        client = AssignmentRegistryClient(b"{}")
        client.page = Mock()
        client.page.goto.return_value.status = 503
        with self.assertRaisesRegex(SroError, "не открыл"):
            client.inspect_docket(_CASE)
        client.page.locator.assert_not_called()
        client.page.expect_navigation.assert_not_called()

    def test_registry_uses_one_budget_for_open_active_and_archived_searches(self):
        client = self.client = AssignmentRegistryClient(b"{}")
        page = client.page = Mock()
        page.url = url = _ORIGIN + _LIST
        filters = {"archive": "0"}
        page.locator.return_value.input_value.return_value = _CASE
        page.locator.return_value.inner_text.side_effect = ["№"] + ["№", "Найдено записей: 0"] * 2
        page.locator.return_value.evaluate_all.return_value = []
        response = SimpleNamespace(status=200, request=SimpleNamespace(method="POST"))
        page.expect_navigation.return_value = nullcontext(SimpleNamespace(value=response))
        calls = []

        def fetch(method, seconds):
            fields = {"__EVENTTARGET": _SEARCH_TARGET, _SEARCH_FIELD: _CASE, _KIND_NAME: _CASE, **filters}
            route = self.request(url, method, fields)
            timeout = route.fetch.call_args.kwargs["timeout"]
            if method == "POST":
                route.fetch.assert_called_once_with(max_redirects=0, max_retries=0, timeout=timeout)
            calls.append((method, timeout))
            if seconds * 1000 > timeout:
                raise BrowserTimeout("synthetic delayed registry response")
            clock.monotonic.return_value += seconds
            return SimpleNamespace(status=200, request=SimpleNamespace(method=method))

        page.goto.side_effect = lambda *args, **kw: fetch("GET", 28)
        page.locator.return_value.click.side_effect = lambda **kw: fetch("POST", 29)
        with (
            patch("sro_robot.platform.assignment_print.time") as clock,
            patch.object(client, "_list_filters", return_value=filters),
            patch.object(client, "is_logged_in", return_value=True),
        ):
            clock.monotonic.return_value = 100
            self.assertEqual(client.inspect_docket(_CASE), "not_found")
        self.assertEqual(calls, [("GET", 60_000), ("POST", 60_000), ("POST", 33_000)])
        self.assertEqual(page.goto.call_args.kwargs["timeout"], 70_000)
        for action in (page.expect_navigation, page.locator.return_value.click):
            self.assertEqual([call.kwargs["timeout"] for call in action.call_args_list], [62_000, 33_000])
        self.assertIsNone(client._registry_deadline)
        self.assertEqual(client._read_timeout_ms, 20_000)

    def test_registry_expiry_does_not_start_or_repeat_a_postback(self):
        client = AssignmentRegistryClient(b"{}")
        client.page = Mock()

        def delayed_filters(*args, **kwargs):
            clock.monotonic.return_value += 90
            return {"archive": "1"}

        with (
            patch("sro_robot.platform.assignment_print.time") as clock,
            patch.object(client, "_list_filters", side_effect=delayed_filters),
            patch.object(client, "_inspect_lists", side_effect=lambda docket:
                         client._search_list(docket, "kind", "Архивные")),
        ):
            clock.monotonic.return_value = 100
            with self.assertRaises(SroError) as stopped:
                client.inspect_docket(_CASE)
        self.assertEqual(stopped.exception.code, "registry_timeout")
        self.assertIsNone(client._registry_deadline)
        self.assertIsNone(client._post)
        client.page.expect_navigation.assert_not_called()
        client.page.locator.assert_not_called()

    def test_late_empty_archive_page_cannot_authorize_add(self):
        client = AssignmentBindingClient(b"{}")
        page = client.page = Mock(url=_ORIGIN + _LIST)
        page.locator.return_value.input_value.return_value = _CASE
        page.locator.return_value.inner_text.side_effect = ["№"] + ["№", "Найдено записей: 0"] * 2
        response = SimpleNamespace(status=200, request=SimpleNamespace(method="POST"))
        page.expect_navigation.return_value = nullcontext(SimpleNamespace(value=response))

        def read_rows(script):
            if page.expect_navigation.call_count == 2:
                clock.monotonic.return_value += 91
            return []

        page.locator.return_value.evaluate_all.side_effect = read_rows
        values = dict(workflow_mode="refusal", arbitration_court="Суд", case_date="01.01.2099",
                      protocol_date="04.01.2099", protocol_number="9", protocol_item_number="2", outgoing_number="10")
        with (
            patch("sro_robot.platform.assignment_print.time") as clock,
            patch.object(client, "_open_registry"),
            patch.object(client, "_list_filters", return_value={"archive": "0"}),
            patch.object(client, "is_logged_in", return_value=True),
            patch.object(client, "_check_add_link", side_effect=AssertionError("Late result reached Add")),
        ):
            clock.monotonic.return_value = 100
            with self.assertRaises(SroError) as stopped:
                client.resolve(docket=_CASE, debtor="Тестов Иван", inn="111111111111", registration="", values=values)
        self.assertEqual(stopped.exception.code, "registry_timeout")
        self.assertEqual(page.expect_navigation.call_count, 2)
        with self.assertRaises(SroError):
            client.prepare_new(lambda step: self.fail("Unexpected Add"))
        page.goto.assert_not_called()

    def test_registry_transport_timeout_survives_abort_only_for_the_main_navigation(self):
        for method, navigation in (("GET", True), ("POST", True), ("GET", False)):
            client = AssignmentRegistryClient(b"{}")
            client.page = Mock()
            route = Mock()
            route.request.url = _ORIGIN + (_LIST if navigation else "/assets/help.js")
            route.request.frame = client.page.main_frame
            route.request.is_navigation_request.return_value = navigation
            route.request.resource_type = "document" if navigation else "script"
            route.request.method = method
            route.request.headers = {"content-type": "application/x-www-form-urlencoded"}
            route.fetch.side_effect = BrowserTimeout("private")

            def attempt(docket):
                if method == "POST":
                    client._kind, client._filters = "case", {"archive": "0"}
                    client._post = (_ORIGIN + _LIST, _SEARCH_TARGET, _SEARCH_FIELD, docket)
                    route.request.post_data_buffer = urlencode({
                        "__EVENTTARGET": _SEARCH_TARGET, _SEARCH_FIELD: docket, _KIND_NAME: "case", "archive": "0",
                    }).encode()
                client._guard_prepare_only_request(route)
                raise BrowserError("net::ERR_BLOCKED_BY_CLIENT")

            with patch.object(client, "_inspect_lists", side_effect=attempt):
                with self.assertRaises(SroError if navigation else BrowserError) as failure:
                    client.inspect_docket(_CASE)
                if navigation:
                    self.assertEqual(failure.exception.code, "registry_timeout")
                route.fetch.assert_called_once()
                route.abort.assert_called_once()

    def test_offline_webforms_rechecks_the_replaced_search_and_avoids_false_negatives(self):
        def form(value, total, row="", *, archived=False, initial=False):
            prefix = "ctl00$pContent$TabContainer1$TabPanel1$"
            archive = "selected" if archived else ""
            current = "selected" if initial else ""
            return f"""<!doctype html><meta charset="utf-8">Вы вошли как Тест
                <form method="post"><input type="hidden" name="__EVENTTARGET">
                <select id="{_KIND_NAME.replace('$', '_')}" name="{_KIND_NAME}"><option value="case">№</option></select>
                <select name="{prefix}year"><option value="0">Все годы</option><option {current}>2099</option></select>
                <select name="{prefix}month"><option value="0">Все месяцы</option><option {current}>Май</option></select>
                <select name="{prefix}type"><option value="">Все типы</option></select>
                <select name="{prefix}proc"><option value="0">Все процедуры</option></select>
                <select name="{prefix}archive" onchange="__doPostBack('forbidden')">
                    <option value="0">Не архивные</option><option value="1" {archive}>Архивные</option></select>
                <input id="{_SEARCH_FIELD.replace('$', '_')}" name="{_SEARCH_FIELD}" value="{value}">
                <a href="javascript:__doPostBack('{_SEARCH_TARGET}','')">Поиск</a></form>
                <script>function __doPostBack(target) {{
                  document.forms[0].elements.__EVENTTARGET.value=target;document.forms[0].submit()
                }}</script><div>Найдено записей: {total}</div>{row}"""

        row = f'<table><tr><td><a href="{_CARD_URL}">{_CASE}</a></td></tr></table>'
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            empty = form(_CASE, 0)
            archived_empty = form(_CASE, 0, archived=True)
            active = form(_CASE, 1, row)
            archived = form(_CASE, 1, row, archived=True)
            hidden_type = empty.replace('<select name="ctl00$pContent$TabContainer1$TabPanel1$type">',
                                        '<select hidden name="ctl00$pContent$TabContainer1$TabPanel1$type">'
                                        '<option selected value="1">Кандидатура</option>')
            for after, second, expected in (
                (hidden_type, None, None), (form(_CASE, 0, "А40-1789/99"), None, None),
                (empty, archived_empty, "not_found"), (active, archived_empty, "candidate"),
                (empty, archived, "candidate"), (active, archived, "multiple"),
                (empty, empty, None), (empty, form(_CASE, 0, archived=True, initial=True), None),
                (form(_CASE, 2, row), None, "multiple"), (form("", 0), None, None),
                (form(_CASE, 0, row), None, None), (form(_CASE, 1, row.replace(_CASE, "А40-33/2099")), None, None),
                (form(_CASE, "?"), None, None), (empty.replace(">№<", ">ФИО<"), None, None),
            ):
                with self.subTest(expected=expected):
                    page = browser.new_page(offline=True, service_workers="block")
                    page.set_default_timeout(2500)
                    client = AssignmentRegistryClient(b"{}")
                    client.page = page
                    requests = []

                    def respond(route):
                        requests.append((route.request.method, route.request.url))
                        body = [form("", 9, initial=True), after, second][len(requests) - 1]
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
                            if expected == "candidate":
                                self.assertEqual(client._candidate_url, _CARD_URL)
                        else:
                            with self.assertRaises(SroError):
                                client.inspect_docket(_CASE)
                    methods = ["GET", "POST"] + (["POST"] if second else [])
                    self.assertEqual(requests, [(method, _ORIGIN + _LIST) for method in methods])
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
