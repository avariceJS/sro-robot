"""Retrieve official forms using the read-only SROArbitr appointment controls."""

from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from ..config import Config
from ..core.extract import CASE_NUMBER_TOKEN, document_dockets
from ..core.validators import normalize_case_number
from .client import SroClient, check_search_transport
from .errors import SroError
from .pages import ASSIGNMENT_LIST_PATH, COMMON_SELECTORS, PERSON_LIST_PATH, PERSON_SELECTORS
from .webforms import form_fields as _form_fields


_ORIGIN = "https://sroarbitr.sro-service.ru"
_LIST = ASSIGNMENT_LIST_PATH
_CARD = "/register/assignment_card.aspx"
_PERSON_CARD = "/register/person_card.aspx"
_EXPORT = "/register/gf.ashx"
_PREFIX = "ctl00_pContent_TabContainer1_TabPanel1_"
_SEARCH = _PREFIX + "ctrl_search_type_"
_SEARCH_FIELD = _SEARCH + "txtSearch"
_SEARCH_NAME = "ctl00$pContent$TabContainer1$TabPanel1$ctrl_search_type$txtSearch"
_KIND_NAME = "ctl00$pContent$TabContainer1$TabPanel1$ctrl_search_type$dd_type"
_PRINT_FIELD = _PREFIX + "dd_print_form"
_SEARCH_TARGET = "ctl00$pContent$TabContainer1$TabPanel1$ctrl_search_type$BtnSearch"
_PRINT_TARGET = "ctl00$pContent$TabContainer1$TabPanel1$btnPrint"
_PERSON_SEARCH_TARGET = "ctl00$pContent$ctrl_search$BtnSearch"
_REGIONAL_COVER = "Сопроводительное письмо_КРАСНОДАР+ДАГЕСТАН+АРХАНГЕЛЬСК"
PRINT_FORMS = {
    "extract": "Выписка из протокола_Кандидатура",
    "cover": "Сопроводительное письмо_Кандидатура",
    "cover_dagestan": _REGIONAL_COVER,
    "cover_krasnodar": _REGIONAL_COVER,
    "cover_arkhangelsk": _REGIONAL_COVER,
    "refusal_extract": "Выписка из протокола_ОТКАЗ",
    "refusal_cover": "Сопроводительное письмо_ОТКАЗ",
}
_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_GUID_CARD = re.compile(r"\?id=" + _GUID.pattern, re.I)
_DOCKET = re.compile(rf"\b{CASE_NUMBER_TOKEN}\b", re.I)
_BUTTON = re.compile(r"(?:^|[$_])btn", re.I)


def _selected(fields, expected):
    """WebForms may render selector GUIDs in a different hex case after postback."""
    for name, value in expected.items():
        if value is None:
            if name in fields:
                return False
            continue
        posted = fields.get(name, [])
        if len(posted) != 1:
            return False
        if name.endswith("$h_in_doc") and _GUID.fullmatch(value):
            if not _GUID.fullmatch(posted[0]) or posted[0].lower() != value.lower():
                return False
        elif posted[0].replace("\r\n", "\n") != value.replace("\r\n", "\n"):
            return False
    return True


def assignment_print_fields(docket: str, values: dict) -> dict[str, str | bool]:
    """Common appointment identity for the assignment and print postbacks."""
    prefix, number = docket.split("-", 1)
    return {
        "txt_as_file_num_px": prefix, "txt_as_file_num": number, "dt_as_file_date": values["case_date"],
        "txt_as_protocol_num_1": values["protocol_number"], "txt_as_protocol_pt_1": values["protocol_item_number"],
        "dt_as_protocol_date_1": values["protocol_date"], "cb_as_reject": values["workflow_mode"] == "refusal",
    }


def _official_url(url: str, path: str) -> bool:
    target = urlsplit(url)
    return (target.scheme, target.netloc, target.path.lower(), target.fragment) == (
        "https", "sroarbitr.sro-service.ru", path, "",
    )


def _card_url(url: str, path: str = _CARD) -> bool:
    return _official_url(url, path) and bool(_GUID_CARD.fullmatch("?" + urlsplit(url).query))


def _export_url(url: str) -> bool:
    if not _official_url(url, _EXPORT):
        return False
    fields = parse_qs(urlsplit(url).query, keep_blank_values=True)
    names = fields.get("file", [])
    return (
        set(fields) == {"file", "delete"} and fields["delete"] == ["y"]
        and len(names) == 1 and not re.search(r"[/\\]", names[0])
        and Path(names[0]).suffix.lower() in {".docx", ".pdf"}
    )


def _matching_cards(links: list[list[str]], docket: str) -> set[str]:
    return {
        url for url, row_text in links if _card_url(url)
        and docket in {normalize_case_number(match[0]) for match in _DOCKET.finditer(row_text)}
    }


class AssignmentPrintClient(SroClient):
    _block_service_workers = True
    _reject_redirects = False
    _read_timeout_ms = 12_000
    _navigation_timed_out = False
    _closing = False
    _list_path = _LIST
    _card_path = _CARD

    def __init__(self, session_state: bytes):
        super().__init__(cfg=Config(timeout_ms=12_000), prepare_only=True, session_state=session_state)
        self._post: tuple[str, str, str, str] | None = None
        self._print_fields = self._print_response = None

    def __exit__(self, *exc):
        # A late stylesheet may finish after DOMContentLoaded while Playwright
        # is disposing the context's responses. Never forward it to a closing tab.
        self._closing = True
        return super().__exit__(*exc)

    def _receive(self, response, url, limit, *, title="Сведения о соответствии"):
        destination = ""
        if response.status in (302, 303):
            destination = urljoin(url, response.headers.get("location", ""))
        elif response.status == 200 and "text/html" in response.headers.get("content-type", ""):
            links = re.findall(r"""(?:window\.open\(|location(?:\.href)?\s*=)\s*['"]([^'"]*gf\.ashx\?[^'"]+)['"]""",
                               response.text(), re.I)
            if len(links) != 1:
                raise SroError("Не подтверждена ссылка на файл печати.")
            destination = urljoin(url, unescape(links[0]))
        if destination:
            if not _export_url(destination):
                raise SroError("Не подтверждена ссылка на файл печати.")
            # Fetch just the export returned by this response. Never run its HTML or follow redirects.
            response = self.page.context.request.get(destination, max_redirects=0, max_retries=0, timeout=20_000)
            # Playwright percent-encodes Cyrillic and spaces in the returned
            # URL. Compare the same export without decoding reserved escapes.
            encoded = quote(destination, safe=":/?&=+%$!()*,-._~;@[]|^")
            if not _export_url(response.url) or response.url not in (destination, encoded):
                raise SroError("СРОАрбитр сменил адрес файла.")
        if response.status != 200:
            raise SroError("СРОАрбитр не выдал документ.")
        content = response.body()
        if not 0 < len(content) <= limit or not content.startswith((b"%PDF-", b"PK\x03\x04")):
            raise SroError("Проверьте размер и формат полученного файла.")
        suffix = ".pdf" if content.startswith(b"%PDF-") else ".docx"
        return title + suffix, content

    def _fetch_timeout(self, request):
        return self._read_timeout_ms

    def _fetch_get(self, route):
        return route.fetch(max_redirects=0, timeout=self._fetch_timeout(route.request))

    def _guard_prepare_only_request(self, route) -> None:
        request = route.request
        target = urlsplit(request.url)
        if (target.scheme, target.netloc) != ("https", "sroarbitr.sro-service.ru"):
            route.abort("blockedbyclient")
            return
        path = target.path.lower()
        if request.method == "GET":
            if self._closing:
                return route.abort("blockedbyclient")
            allowed = True
            if path == _EXPORT:
                # Only _receive may retrieve the exact file named in our own print response.
                allowed = False
            elif path in {_CARD, _PERSON_CARD}:
                allowed = _card_url(request.url, self._card_path)
            elif request.is_navigation_request():
                allowed = path in {self._list_path, "/default.aspx", "/access/loginform.aspx"}
            if allowed:
                if self._reject_redirects:
                    # Interception applies only to the initial request in a redirect chain.
                    try:
                        response = self._fetch_get(route)
                    except BrowserError as exc:
                        if isinstance(exc, BrowserTimeout) and request.is_navigation_request():
                            self._navigation_timed_out = True
                        route.abort("blockedbyclient")
                        return
                    if self._closing or (300 <= response.status < 400 and response.status != 304):
                        route.abort("blockedbyclient")
                    else:
                        try:
                            route.fulfill(response=response)
                        except BrowserError as exc:
                            if (not self._closing or request.is_navigation_request()
                                    or "Response has been disposed" not in str(exc)):
                                raise
                else:
                    route.continue_()
                return
        if request.method == "POST" and self._post and request.frame == self.page.main_frame:
            url, event, key, value = self._post
            fields = _form_fields(request.headers.get("content-type", ""), request.post_data_buffer)
            if (
                request.url == url and fields.get("__EVENTTARGET") == [event]
                and fields.get("__EVENTARGUMENT", [""]) == [""]
                and fields.get(key) == [value] and not any(_BUTTON.search(name) for name in fields)
            ):
                printing = event == _PRINT_TARGET
                if printing and (not self._print_fields or not _card_url(url) or not request.is_navigation_request()):
                    route.abort("blockedbyclient")
                    return
                self._post = None
                if printing and not _selected(fields, self._print_fields):
                    route.fulfill(status=409, content_type="text/html", body="<html></html>")
                    return
                try:
                    response = route.fetch(max_redirects=0, max_retries=0,
                                           timeout=30_000 if printing else self._fetch_timeout(request))
                except BrowserError as exc:
                    if isinstance(exc, BrowserTimeout) and request.is_navigation_request():
                        self._navigation_timed_out = True
                    route.abort("blockedbyclient")
                    return
                if printing:
                    self._print_response = response
                    route.fulfill(status=200, content_type="text/html", body="<html></html>")
                    return
                destination = urljoin(request.url, response.headers.get("location", ""))
                safe_redirect = not self._reject_redirects and response.status in {302, 303} and (
                    event in {_SEARCH_TARGET, _PERSON_SEARCH_TARGET}
                    and destination == _ORIGIN + self._list_path
                )
                if 300 <= response.status < 400 and not safe_redirect:
                    route.abort("blockedbyclient")
                else:
                    route.fulfill(response=response)
                return
        route.abort("blockedbyclient")

    def _postback(self, target: str, field: str, value: str, *, selector: str = ""):
        address = self.page.url
        link = self.page.locator(selector or f'a[href="javascript:__doPostBack(\'{target}\',\'\')"]')
        self._post = (address, target, field, value)
        timeout = 45_000 if target == _PRINT_TARGET else self._read_timeout_ms
        try:
            # A delayed postback can outlive click(). Finish its navigation before
            # opening the same card for the next form.
            wait = (self.page.expect_navigation(wait_until="domcontentloaded", timeout=timeout)
                    if target == _PRINT_TARGET else self.page.expect_response(
                        lambda response: response.url == address and response.request.method == "POST",
                        timeout=timeout,
                    ))
            with wait as reply:
                link.click(timeout=timeout)
            response = reply.value
            if not response or response.url != address or response.request.method != "POST" or self._post:
                raise SroError("СРОАрбитр не подтвердил запрос документа.")
            if target == _PRINT_TARGET and response.status == 409:
                raise SroError("В СРОАрбитре изменились реквизиты назначения. Сверьте акт, протокол и участников.")
            if response.status >= 400:
                raise SroError("СРОАрбитр не подтвердил подготовку документа.")
            if target != _PRINT_TARGET:
                response.finished()
        finally:
            self._post = None

    def _open_registry(self, *, timeout=None) -> None:
        response = self.page.goto(_ORIGIN + _LIST, wait_until="domcontentloaded", timeout=timeout)
        check_search_transport(response, _ORIGIN + _LIST, method="GET")
        if not response or response.status != 200 or response.request.method != "GET":
            raise SroError("СРОАрбитр не открыл реестр назначений.")
        if not _official_url(self.page.url, _LIST) or not self.is_logged_in():
            raise SroError("Войдите в СРО-робот заново, чтобы подключить СРОАрбитр.")

    def download(self, address: str, docket: str, form: str, *, byte_limit: int,
                 values: dict, selectors: dict[str, str]) -> tuple[str, bytes]:
        if not _card_url(address) or form not in PRINT_FORMS.values():
            raise SroError("Форма из этого назначения недоступна для скачивания.")
        if (not _DOCKET.fullmatch(docket) or "-" not in docket or not all(values.get(key) for key in (
                "case_date", "protocol_number", "protocol_item_number", "protocol_date", "workflow_mode"))):
            raise SroError("Сверьте дело, дату акта и реквизиты протокола в назначении.")
        # The full saved WebForms card loads before every unnumbered form.
        # Give just this GET its own budget. Never retry the print postback.
        self.page.goto(address, wait_until="domcontentloaded", timeout=45_000)
        if self.page.url != address or not self.is_logged_in():
            raise SroError("СРОАрбитр не открыл сохранённое назначение.")
        prefix = self.page.locator("#" + _PREFIX + "txt_as_file_num_px").input_value().strip()
        number = self.page.locator("#" + _PREFIX + "txt_as_file_num").input_value().strip()
        if normalize_case_number(f"{prefix}-{number}" if prefix else number) != docket:
            raise SroError("Номер дела в открытой карточке СРОАрбитр не совпал.")
        # Historical records can keep the full docket in one field. Bind the
        # exact representation just checked, including a blank prefix.
        fields = assignment_print_fields(docket, values)
        if values.get("publication") == "0":
            fields["cb_as_visible"] = False
        fields.update(txt_as_file_num_px=prefix, txt_as_file_num=number)
        expected = dict(selectors)
        expected["ctl00$pContent$dt_as_date_ass"] = values.get("practitioner_appointment_date") or ""
        for key, value in fields.items():
            expected["ctl00$pContent$TabContainer1$TabPanel1$" + key] = (
                ("on" if value else None) if isinstance(value, bool) else value
            )
        select = self.page.locator("#" + _PRINT_FIELD)
        if select.locator("option").all_inner_texts().count(form) != 1:
            raise SroError("Форма печати не найдена однозначно.")
        selected = select.select_option(label=form)
        if len(selected) != 1 or not selected[0]:
            raise SroError("Шаблон документа отсутствует в карточке СРОАрбитр.")

        self._print_fields = expected
        self._print_response = None
        try:
            self._postback(_PRINT_TARGET, "ctl00$pContent$TabContainer1$TabPanel1$dd_print_form", selected[0])
            if self._print_response is None:
                raise SroError("Не подтверждён источник файла.")
            return self._receive(self._print_response, address, byte_limit, title=form)
        except (BrowserError, OSError):
            raise SroError("СРОАрбитр не выдал готовый файл. Проверьте печать в карточке назначения.") from None
        finally:
            self._print_fields = self._print_response = None


class AssignmentRegistryClient(AssignmentPrintClient):
    """One docket across both archive states. No card, print, export or redirect."""

    _reject_redirects = True
    _read_timeout_ms = 20_000
    _registry_fetch_ms = 60_000
    _registry_deadline = None
    _opened = False
    _kind = None
    _filters = None
    _candidate_url = None
    _registry_assets = None

    def _registry_timeout(self, limit_ms=None):
        if limit_ms is None:
            limit_ms = self.cfg.timeout_ms
        if self._registry_deadline is None:
            return limit_ms
        remaining = int((self._registry_deadline - time.monotonic()) * 1000)
        if remaining < 1:  # Playwright treats zero as no timeout.
            raise BrowserTimeout("Registry search deadline expired")
        return min(remaining, limit_ms)

    def _fetch_timeout(self, request):
        if self._registry_deadline is not None and request.is_navigation_request():
            return self._registry_timeout(self._registry_fetch_ms)
        return self._registry_timeout(self._read_timeout_ms)

    def _fetch_get(self, route):
        # Playwright routing disables Chromium's cache. Reuse only explicitly
        # public, fresh assets during a paired search or one form preparation.
        request = route.request
        assets = self._registry_assets
        if (assets is None or request.is_navigation_request()
                or request.resource_type not in ("script", "stylesheet")
                or any(k in request.headers for k in ("range", "if-none-match", "if-modified-since"))):
            return super()._fetch_get(route)
        key = request.resource_type, request.url
        if key in assets and time.time() < assets[key][0]:
            return assets[key][1]
        # The WebForms search stays hidden if its scripts time out. Allow
        # slower assets only inside the existing paired search deadline.
        if self._registry_deadline is not None:
            response = route.fetch(max_redirects=0, max_retries=0,
                                   timeout=self._registry_timeout(self._registry_fetch_ms))
        else:
            response = super()._fetch_get(route)
        headers = response.headers
        if (response.status == 200 and response.url == request.url and len(assets) < 48
                and headers.get("cache-control", "").lower().strip() == "public"
                and not headers.keys() & {"set-cookie", "vary", "pragma", "age"}
                and headers.get("content-type", "").split(";")[0].lower() in {
                    "text/css", "text/javascript", "application/javascript", "application/x-javascript",
                }):
            try:
                until = parsedate_to_datetime(headers.get("expires", ""))
                if until.tzinfo and until.timestamp() > time.time():
                    assets[key] = (until.timestamp(), response)
            except (TypeError, ValueError, OverflowError):
                pass
        return response

    def _guard_prepare_only_request(self, route) -> None:
        request = route.request
        url = _ORIGIN + _LIST
        if (request.url == url and request.is_navigation_request()
                and request.frame == self.page.main_frame):
            if request.method == "GET" and not self._opened:
                self._opened = True
                return super()._guard_prepare_only_request(route)
            if (request.method == "POST" and self._post and self._kind is not None
                    and self._post[:3] == (url, _SEARCH_TARGET, _SEARCH_NAME)):
                fields = _form_fields(request.headers.get("content-type", ""), request.post_data_buffer)
                if (fields.get(_KIND_NAME) == [self._kind] and self._filters
                        and all(fields.get(key) == [value] for key, value in self._filters.items())):
                    return super()._guard_prepare_only_request(route)
        if request.method == "GET" and not request.is_navigation_request():
            path = urlsplit(request.url).path.lower()
            if path.endswith((".js", ".css", "/webresource.axd", "/scriptresource.axd")):
                return super()._guard_prepare_only_request(route)
        route.abort("blockedbyclient")

    def _list_filters(self, archive, *, prepare=False):
        # Use the list's own option values. Submit them together with BtnSearch
        # rather than allowing any dropdown-specific WebForms postback.
        filters = self.page.locator("select").evaluate_all("""(nodes, [archive, prepare]) => {
            const wanted = ["Все годы", "Все месяцы", "Все процедуры", archive];
            const result = {};
            for (const field of nodes) {
                if (!field.name.startsWith("ctl00$pContent$TabContainer1$TabPanel1$") ||
                    field.name.endsWith("$ctrl_search_type$dd_type")) continue;
                const options = Array.from(field.options);
                if (!options.length) continue;
                const matches = options.filter(o => wanted.includes(o.text.trim()) || o.text.trim() === "Все типы");
                if (matches.length !== 1 || field.multiple || field.disabled || field.name in result) return null;
                const choice = matches[0];
                if (choice.disabled || options.filter(o => o.value === choice.value).length !== 1) return null;
                const label = choice.text.trim();
                if (label === archive && !["Архивные", "Не архивные"].every(
                    text => options.some(o => o.text.trim() === text))) return null;
                if (prepare) field.value = choice.value;
                if (field.selectedIndex !== choice.index) return null;
                result[field.name] = choice.value;
                if (label !== "Все типы") wanted.splice(wanted.indexOf(label), 1);
            }
            return wanted.length ? null : result;
        }""", [archive, prepare])
        if not filters:
            raise SroError("Проверьте период, тип, процедуру и архив в реестре назначений.")
        return filters

    def inspect_docket(self, docket: str) -> str:
        if self._opened or not _DOCKET.fullmatch(docket) or normalize_case_number(docket) != docket:
            raise SroError("Проверьте номер дела и начните проверку заново.")
        self.page.set_default_navigation_timeout(self._read_timeout_ms + 10_000)
        # The standalone check has 105 s. A submission (300 s) may search
        # twice. Share 90 s across the initial GET and both one-shot POSTs.
        self._registry_deadline = time.monotonic() + 90
        self._registry_assets = {}
        try:
            result = self._inspect_lists(docket)
            # Reading the final rows with evaluate_all has no Playwright timeout.
            self._registry_timeout()
            return result
        except BrowserError as exc:
            self._candidate_url = None
            # A route.fetch timeout becomes a generic navigation error after abort.
            if not self._navigation_timed_out and not isinstance(exc, BrowserTimeout):
                raise
            raise SroError("Реестр СРОАрбитра долго не отвечает. Повторите сверку позже.",
                           code="registry_timeout") from None
        finally:
            self._registry_assets = None
            self._registry_deadline = None

    def _inspect_lists(self, docket):
        self._open_registry(timeout=self._registry_timeout(self._registry_fetch_ms + 10_000))
        kind = "#" + _SEARCH + "dd_type"
        if self.page.locator(kind + " option:checked").inner_text(timeout=self._registry_timeout()).strip() != "№":
            raise SroError("В СРОАрбитр недоступен поиск назначения по номеру дела.")
        self.page.locator("#" + _SEARCH_FIELD).fill(docket, timeout=self._registry_timeout(self._read_timeout_ms))
        self._kind = self.page.locator(kind).input_value(timeout=self._registry_timeout())
        for archive in ("Не архивные", "Архивные"):
            result, address = self._search_list(docket, kind, archive)
            if result == "multiple" or (address and self._candidate_url):
                self._candidate_url = None
                return "multiple"
            if address:
                self.registry_match_seen = True
                self._candidate_url = address
        return "candidate" if self._candidate_url else "not_found"

    def _search_list(self, docket, kind, archive):
        self._filters = self._list_filters(archive, prepare=True)
        # A partial response cannot establish that the visible results were replaced.
        self._post = (_ORIGIN + _LIST, _SEARCH_TARGET, _SEARCH_NAME, docket)
        try:
            timeout = self._registry_timeout(self._registry_fetch_ms + 10_000)
            with self.page.expect_navigation(wait_until="domcontentloaded", timeout=timeout) as navigation:
                self.page.locator(f'a[href="javascript:__doPostBack(\'{_SEARCH_TARGET}\',\'\')"]').click(
                    timeout=timeout)
            response = navigation.value
        finally:
            self._post = None
        check_search_transport(response, _ORIGIN + _LIST)
        if not response or response.request.method != "POST" or response.status != 200:
            raise SroError("СРОАрбитр не подтвердил поиск по этому номеру дела.")
        search = self.page.locator("#" + _SEARCH_FIELD)
        search.wait_for(state="visible", timeout=self._registry_timeout(self._read_timeout_ms))
        if (self.page.url != _ORIGIN + _LIST or not self.is_logged_in()
                or self.page.locator(kind).input_value(timeout=self._registry_timeout()) != self._kind
                or self.page.locator(kind + " option:checked").inner_text(timeout=self._registry_timeout()).strip() != "№"
                or search.input_value(timeout=self._registry_timeout()) != docket
                or self._list_filters(archive) != self._filters):
            raise SroError("СРОАрбитр не подтвердил поиск по этому номеру дела.")
        text = self.page.locator("body").inner_text(timeout=self._registry_timeout())
        totals = re.findall(r"(?m)^\s*Найдено записей:[ \t\xa0]*([0-9]{1,8})\s*$", text)
        if any(int(total) > 0 for total in totals):
            self.registry_match_seen = True
        links = self.page.locator('a[href*="assignment_card.aspx?" i]').evaluate_all(
            "(links) => links.map(link => [link.href, link.closest('tr')?.innerText || ''])"
        )
        if totals == ["0"] and not links:
            cases, _, unresolved = document_dockets(text)
            if not cases and not unresolved and not _DOCKET.search(text):
                return "not_found", None
        if len(totals) == 1 and int(totals[0]) > 1:
            return "multiple", None
        if (totals == ["1"] and len({url for url, _ in links}) == 1
                and len(_matching_cards(links, docket)) == 1
                and {normalize_case_number(m[0]) for _, row in links for m in _DOCKET.finditer(row)} == {docket}):
            return "candidate", links[0][0]
        raise SroError("Невозможно однозначно сверить результаты поиска в реестре.")


class PractitionerCardClient(AssignmentPrintClient):
    """Find a saved person's card without submitting the numbered print form."""

    _reject_redirects = True
    _list_path = PERSON_LIST_PATH
    _card_path = _PERSON_CARD

    @staticmethod
    def _name_key(name: str) -> str:
        return " ".join(name.casefold().replace("ё", "е").split())

    def find_practitioner(self, name: str, registry_number: str) -> str:
        self.page.goto(_ORIGIN + PERSON_LIST_PATH, wait_until="domcontentloaded")
        if not _official_url(self.page.url, PERSON_LIST_PATH) or not self.is_logged_in():
            raise SroError("Войдите в СРО-робот заново, чтобы подключить СРОАрбитр.")
        self.page.locator(COMMON_SELECTORS["search_input"]).fill(name)
        self._postback(
            _PERSON_SEARCH_TARGET, "ctl00$pContent$ctrl_search$txtSearch", name,
            selector=COMMON_SELECTORS["search_button"],
        )
        self.page.wait_for_load_state("domcontentloaded")
        self.settle(pause=0)
        links = self.page.locator(PERSON_SELECTORS["result_links"]).evaluate_all(
            "(links) => links.map(link => [link.href, link.innerText])"
        )
        expected = self._name_key(name)
        candidates = {
            url for url, text in links
            if _card_url(url, _PERSON_CARD) and self._name_key(text) == expected
        }
        if not 1 <= len(candidates) <= 5:
            raise SroError("Назначенный управляющий не найден однозначно. Откройте его по номеру реестра.")
        matched = []
        for address in sorted(candidates):
            self.page.goto(address, wait_until="domcontentloaded")
            if self.page.url != address or not self.is_logged_in():
                continue
            heading = self.page.get_by_role("heading", name="Номер в реестре", exact=True)
            if heading.count() != 1:
                continue
            number = re.fullmatch(r"Номер в реестре\s+([0-9]+)", heading.locator("..").inner_text().strip())
            actual_name = " ".join(
                self.page.locator(PERSON_SELECTORS[key]).input_value().strip()
                for key in ("last_name", "first_name", "middle_name")
            )
            if number and number[1].lstrip("0") == registry_number.lstrip("0") and self._name_key(actual_name) == expected:
                matched.append(address)
        if len(matched) != 1:
            raise SroError("В карточке СРОАрбитр не подтверждены ФИО и реестровый номер управляющего.")
        return matched[0]
