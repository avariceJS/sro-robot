"""Resolve native selector identities before an operator requests a new assignment."""

from dataclasses import dataclass
import json
import re
from urllib.parse import urljoin

from playwright.sync_api import Error as BrowserError

from ..core.firm_identity import company_name, compare_firm
from ..core.validators import normalize_case_number
from .assignment_print import (
    AssignmentRegistryClient, _DOCKET, _BUTTON, _CARD, _LIST, _ORIGIN, _PERSON_CARD, _PREFIX,
    _card_url, _form_fields,
)
from .errors import SroError
from .pages import FIRM_SELECTORS, PERSON_SELECTORS

_LOOKUP = _ORIGIN + "/register/webservice.asmx/GetCompletionList"
_FIRM = "/register/firm_card.aspx"
_DOC = "/register/doc_card.aspx"
_SAVE = "ctl00$pContent$BtnItemAssignmentOk"
_PANEL = "ctl00$pContent$TabContainer1$TabPanel1$"
_CONTEXTS = {
    "ctrl_select_court": "Firm", "ctrl_select_debtor": "FirmPersonFull2",
    "ctrl_as_owner": "MemberPersonFull2", "ctrl_selector2": "DocsOut", "ctrl_selector1": "DocsIn",
}
_CARD_PATHS = {_PERSON_CARD, _FIRM, _DOC, _CARD}
_EMPTY = "00000000-0000-0000-0000-000000000000"
_GUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)


def _key(text):
    return " ".join(text.casefold().replace("ё", "е").split())


def _number(text):
    return _key(text).removeprefix("№").strip()


def _rows(data):
    rows = []
    try:
        if not isinstance(data, list) or len(data) >= 20:
            raise ValueError
        for item in data:
            pair = json.loads(item) if isinstance(item, str) else item
            label, guid = pair["First"], pair["Second"]
            if not isinstance(label, str) or not _GUID.fullmatch(guid) or not guid.replace("-", "").strip("0"):
                raise ValueError
            rows.append((label, guid))
    except (ValueError, KeyError, TypeError):
        raise SroError("Справочник СРОАрбитра вернул неполный или неоднозначный список.") from None
    return rows


@dataclass(frozen=True)
class Binding:
    control: str
    query: str
    label: str
    guid: str

    @property
    def hidden(self):
        return _PANEL + self.control + "$h_in_doc"

    @property
    def review_url(self):
        path = _FIRM if self.control == "ctrl_select_court" else _DOC
        return _ORIGIN + path + "?id=" + self.guid


def _document_evidence(annotation, debtor, inn, docket, *, firm_names=()):
    """Distinguish a missing annotation from contradictory ownership evidence."""
    cases = {normalize_case_number(m[0]) for m in _DOCKET.finditer(annotation)}
    inn_pattern = r"(?i)\bинн\b(?:\s+должника)?[\s:№—–-]*([0-9][0-9\xa0 \t-]*)"
    identifiers = re.findall(inn_pattern, annotation)
    numbers = {re.sub(r"\D", "", number) for number in identifiers}
    if (len(identifiers) != len(re.findall(r"(?i)\bинн\b", annotation))
            or cases - {docket} or numbers - {inn}):
        return "conflict"
    # Accept a name and identifiers on the same line, in either order.
    remaining = re.sub(inn_pattern, "", _DOCKET.sub("", annotation))
    remaining = re.sub(r"(?i)\b(?:номер\s+)?дел[ао]\b[ \t:№-]*(?=[,;\r\n]|$)", "", remaining)
    label = r"(?i)\bдолжник[ \t]*[:—–-]"
    names = re.findall(label + r"[ \t]*([^\r\n]*)", remaining)
    if len(re.findall(label, remaining)) > 1:
        return "conflict"
    if names and not names[0].strip() and re.sub(label, "", remaining).strip(" \t\r\n,;№"):
        return "conflict"
    name = _key((names[0] if names else remaining).strip(" \t\r\n,;№"))
    if name and name != _key(debtor):
        # Aliases come exclusively from the company card checked in this run.
        if not firm_names or company_name(name) not in {company_name(n) for n in (debtor, *firm_names)} - {""}:
            return "conflict"
    if name and (cases or numbers):
        return "verified"
    return "incomplete"


def _selected(fields, expected):
    for name, value in expected.items():
        if value is None:
            if name in fields:
                return False
            continue
        posted = fields.get(name, [])
        if len(posted) != 1 or posted[0].replace("\r\n", "\n") != value.replace("\r\n", "\n"):
            return False
    return True


class AssignmentBindingClient(AssignmentRegistryClient):
    """A read-only lookup until the single Add transition on a clean registry result."""

    _read_timeout_ms = 20_000
    _reading_related = False
    _add_pending = False
    _prepared_existing = False
    _get = _lookup_body = _action = _owned = _result = _resolved = _prepared = None
    _prepared_bindings = ()
    _suggestions = ()

    def _guard_prepare_only_request(self, route):
        req = route.request
        # Related card evidence is server-rendered. Avoid loading the entire
        # WebForms bundle for each read. Keep native assignment forms intact.
        if req.frame != self.page.main_frame or (self._reading_related and not req.is_navigation_request()):
            route.abort("blockedbyclient")
            return
        if req.method == "POST" and req.url == _LOOKUP and self._lookup_body:
            try:
                allowed = (not req.is_navigation_request()
                           and req.headers.get("content-type", "").split(";")[0] == "application/json"
                           and json.loads(req.post_data_buffer or b"") == self._lookup_body)
            except (TypeError, ValueError):
                allowed = False
            if allowed:
                self._lookup_body = None
                return self._deliver(route)
        if req.method == "GET" and req.is_navigation_request() and req.url == self._get:
            self._get = None
            if self._add_pending and req.url == _ORIGIN + _CARD and self._result == "not_found" and not self._owned:
                self._add_pending = False
                self._result = None
                return self._deliver(route, add=True)
            if any(_card_url(req.url, path) for path in _CARD_PATHS):
                return self._deliver(route)
        if (self._action and self._owned and req.method == "POST" and req.url == self._owned
                and req.is_navigation_request() and self.page.url == self._owned):
            event, expected = self._action
            fields = _form_fields(req.headers.get("content-type", ""), req.post_data_buffer)
            if (event in {_SAVE, *(_PREFIX + name + "_h_in_doc" for name in _CONTEXTS)}
                    and fields.get("__EVENTTARGET") == [event] and fields.get("__EVENTARGUMENT", [""]) == [""]
                    and not any(_BUTTON.search(k) for k in fields) and _selected(fields, expected)):
                self._action = None
                return self._deliver(route, save=event == _SAVE)
        return super()._guard_prepare_only_request(route)

    def _deliver(self, route, *, add=False, save=False):
        try:
            response = route.fetch(max_redirects=0, max_retries=0, timeout=self._read_timeout_ms)
        except BrowserError:
            route.abort("blockedbyclient")
            return
        location = response.headers.get("location")
        destination = urljoin(route.request.url, location) if location else ""
        if add and response.status in (302, 303) and _card_url(destination) and not destination.endswith(_EMPTY):
            self._owned = destination
            route.fulfill(status=200, content_type="text/html", body="<html></html>")
            return
        elif save and response.status in (302, 303) and destination in (self._owned, _ORIGIN + _LIST):
            # A redirect is never proof of a save. Reconcile in a fresh client.
            route.fulfill(status=200, body="<html></html>", content_type="text/html")
            return
        elif add or response.status != 200:
            route.abort("blockedbyclient")
            return
        if self._owned and route.request.url == _LOOKUP:
            try:
                self._suggestions = _rows(response.json()["d"])
            except (BrowserError, SroError, ValueError, KeyError, TypeError):
                route.abort("blockedbyclient")
                return
        route.fulfill(response=response)

    def _open(self, url):
        if not any(_card_url(url, path) for path in _CARD_PATHS):
            raise SroError("Нет адреса сохранённой карточки.")
        self._get = url
        self._reading_related = not _card_url(url)
        try:
            response = self.page.goto(url, wait_until="domcontentloaded")
            if (not response or response.status != 200 or self._get or self.page.url != url
                    or not self.is_logged_in()):
                raise SroError("Не удалось проверить связанную карточку.")
        finally:
            self._get = None
            self._reading_related = False

    def _lookup(self, control, query):
        body = {"prefixText": query, "count": 20, "contextKey": _CONTEXTS[control]}
        self._lookup_body = body
        try:
            data = self.page.evaluate("""async ([url, body]) => (await (await fetch(url, {
              method: "POST", redirect: "error", headers: {"Content-Type":"application/json; charset=utf-8"},
              body: JSON.stringify(body)})).json()).d""", [_LOOKUP, body])
            if self._lookup_body:
                raise SroError("Поиск не подтверждён.")
            return _rows(data)
        finally:
            self._lookup_body = None

    def _match(self, control, query, predicate, role):
        options = [Binding(control, query, text, guid) for text, guid in self._lookup(control, query)
                   if predicate(text)]
        if len(options) != 1:
            raise SroError(f"{role}. В справочнике СРОАрбитра нет единственного точного совпадения.")
        return options[0]

    def _participant(self, name, inn, *, ogrn="", firm_binding=None):
        binding = self._match("ctrl_select_debtor", inn, lambda t: inn in t, "Должник")
        person = len(inn) == 12
        url = _ORIGIN + (_PERSON_CARD if person else _FIRM) + "?id=" + binding.guid
        if firm_binding is not None and (person or url.lower() != firm_binding["url"].lower()):
            raise SroError("Для этого ИНН выбрана другая карточка. Сверьте организацию в СРОАрбитре.")
        self._open(url)
        if person:
            actual = " ".join(self.page.locator(PERSON_SELECTORS[k]).input_value().strip()
                              for k in ("last_name", "first_name", "middle_name"))
            if (_key(name) != _key(actual)
                    or self.page.locator(PERSON_SELECTORS["inn"]).input_value().strip() != inn):
                raise SroError("Не совпали имя или ИНН должника в СРОАрбитре.")
            return binding, ()

        live = {k: self.page.locator(FIRM_SELECTORS["firm_" + k]).input_value().strip()
                for k in ("inn", "ogrn", "short_name", "full_name")}
        match = compare_firm({"url": url, **live}, inn=inn, ogrn=ogrn, full_name=name)
        if match == "conflict":
            raise SroError("Сверьте ИНН и ОГРН организации с карточкой в СРОАрбитре.")
        if firm_binding is not None:
            # The registry may later fill its missing OGRN from the act.
            supplied = not firm_binding["ogrn"] and ogrn and live["ogrn"] == ogrn
            if any(firm_binding[k] != value for k, value in live.items() if k != "ogrn" or not supplied):
                raise SroError("Карточка организации в СРОАрбитре изменилась. Сверьте её повторно.")
        elif match != "match":
            raise SroError("Сначала подтвердите совпадение организации в сверке карточки должника.")
        return binding, (live["short_name"], live["full_name"])

    def _document(self, number, debtor, inn, docket, *, outgoing, firm_names=()):
        role = "Исходящий" if outgoing else "Входящий"
        control = "ctrl_selector2" if outgoing else "ctrl_selector1"
        number = _number(number)
        if not number:
            raise SroError("Укажите номер документа.")
        binding = self._match(control, number, lambda t: _number(t.rsplit(":", 1)[-1]) == number, role)
        self._open(_ORIGIN + _DOC + "?id=" + binding.guid)
        direction = self.page.locator("#" + _PREFIX + "dd_doc_direct option:checked").text_content()
        field = "txt_doc_num_out" if outgoing else "txt_doc_num_in"
        if (_key(direction) not in {_key(role), _key(role[:-2] + "ие")}
                or _number(self.page.locator("#" + _PREFIX + field).input_value()) != number):
            raise SroError(f"{role} документ. Не совпали направление или номер.")
        annotation = self.page.locator("#" + _PREFIX + "txt_doc_comment").input_value()
        evidence = _document_evidence(annotation, debtor, inn, docket, firm_names=firm_names)
        if evidence == "conflict":
            raise SroError(f"{role} документ. Сверьте должника, ИНН и номер дела в аннотации.")
        if not outgoing and evidence != "verified":
            raise SroError("Во входящем документе не подтверждены должник и ИНН или дело.")
        return binding, annotation if evidence == "incomplete" else None

    def court_addresses(self, courts):
        """Show distinguishing contact rows for a small set of exact matches."""
        if not 2 <= len(courts) <= 3:
            return ()
        addresses = []
        for court in courts:
            self._open(court.review_url)
            rows = self.page.locator("#ctl00_pContent_TabContainer1_TabPanel6 tr").filter(
                has=self.page.locator('[id^="ctl00_pContent_TabContainer1_TabPanel6_ctrl_contact1_r1_"][id$="_BtnEditAddr"]')
            )
            addresses.append(rows.evaluate_all("""rows => {
                for (const row of rows) {
                    if (row.querySelector("tr") || !/адрес/i.test(row.cells[0]?.textContent)) continue;
                    const address = row.cells[1]?.textContent.trim();
                    if (address) return address.slice(0, 250);
                }
                return "";
            }"""))
        return tuple(addresses)

    def resolve(self, *, docket, debtor, inn, registration, values, choose=None, recheck_choice=False,
                ogrn="", firm_binding=None):
        self._resolved = None
        # Loading the WebForms scripts can exceed the old 12s page deadline.
        # Wait for the guarded response and rendering without replaying a POST.
        self.page.set_default_navigation_timeout(self._read_timeout_ms + 10_000)
        court = values["arbitration_court"]
        manager = values.get("practitioner")
        outgoing, incoming = values["outgoing_number"], values.get("incoming_number")
        mode = values["workflow_mode"]
        if (mode not in {"normal", "refusal"} or not debtor or not court or not inn
                or (mode == "normal" and not (manager and registration and registration.strip("0")))
                or (mode == "refusal" and (manager or values.get("practitioner_appointment_date")
                                            or values.get("next_hearing")))
                or not all(values.get(key) for key in ("case_date", "protocol_number", "protocol_item_number",
                                                       "protocol_date", "outgoing_number"))):
            raise SroError("Проверьте реквизиты назначения и выбор управляющего.")
        fields = assignment_fields(docket, values)
        self._result = self.inspect_docket(docket)
        if self._result == "multiple":
            raise SroError("В реестре несколько назначений. Проверьте дело вручную.")
        self.candidate = None
        if self._result == "candidate":
            self.candidate = self.page.locator('a[href*="assignment_card.aspx?" i]').first.evaluate("a=>a.href")
            if not _card_url(self.candidate):
                raise SroError("СРОАрбитр не подтвердил адрес назначения.")
        if self._result == "not_found":
            self._check_add_link()
        matches = {guid.lower(): Binding("ctrl_select_court", court, label, guid)
                   for label, guid in self._lookup("ctrl_select_court", court) if _key(label) == _key(court)}
        if not matches:
            raise SroError("Суд не найден в справочнике СРОАрбитра. Проверьте название.")
        courts = tuple(matches[key] for key in sorted(matches))
        participant, firm_names = self._participant(debtor, inn, ogrn=ogrn, firm_binding=firm_binding)
        bindings = [participant]
        if manager:
            au = self._match("ctrl_as_owner", manager.split()[0], lambda t: _key(t) == _key(manager), "Управляющий")
            self._open(_ORIGIN + _PERSON_CARD + "?id=" + au.guid)
            check_practitioner(self.page, manager, registration)
            bindings.append(au)
        if incoming:
            document, _ = self._document(incoming, debtor, inn, docket, outgoing=False, firm_names=firm_names)
            bindings.append(document)
        document, incomplete = self._document(outgoing, debtor, inn, docket, outgoing=True, firm_names=firm_names)
        bindings.append(document)
        if self.candidate and not recheck_choice:
            # Only an unprompted read can derive the court from the registry.
            # A pending staff choice must instead match in verify_saved.
            self._open(self.candidate)
            registered = self._form_values().get(courts[0].hidden, [])
            if len(registered) != 1 or registered[0].lower() not in matches:
                raise SroError("У найденного назначения другой суд. Сверьте его в реестре.")
            selected = matches[registered[0].lower()]
        elif choose:
            selected = choose(courts, tuple(bindings), incomplete)
            if selected is None:
                return None
        elif len(courts) == 1 and incomplete is None:
            selected = courts[0]
        else:
            raise SroError("Уточните реквизиты назначения.")
        if selected not in courts:
            raise SroError("Проверьте выбранный суд.")
        bindings.insert(0, selected)
        if len({b.guid.lower() for b in bindings}) != len(bindings):
            raise SroError("Проверьте роли участников и документов.")
        self._resolved = tuple(bindings), fields
        return tuple(bindings)

    def _check_add_link(self):
        links = self.page.get_by_role("link", name="Добавить", exact=True).evaluate_all("aa=>aa.map(a=>a.href)")
        if links.count(_ORIGIN + _CARD) != 1:
            raise SroError("СРОАрбитр не подтвердил форму нового назначения.")

    def _post_once(self, target, link, expected):
        self._action = (target, expected)
        try:
            with self.page.expect_navigation(wait_until="domcontentloaded") as nav:
                link.click()
            if (self._action or not nav.value or nav.value.request.method != "POST"
                    or nav.value.status != 200 or nav.value.url != self._owned):
                raise SroError("СРОАрбитр не подтвердил действие.")
            if target != _SAVE and (self.page.url != self._owned or not self.is_logged_in()):
                raise SroError("СРОАрбитр сменил карточку при выборе записи.")
        finally:
            self._action = None

    def _choose(self, binding, selected):
        base = _PREFIX + binding.control
        field = self.page.locator("#" + base + "_txt_in_doc")
        if field.input_value().strip():
            raise SroError("Поле участника уже заполнено.")
        self._suggestions = ()
        self._lookup_body = dict(prefixText=binding.query, count=20, contextKey=_CONTEXTS[binding.control])
        try:
            field.fill(binding.query)
            field.press("End")
            option = self.page.locator("#" + base + "_xDiv").get_by_text(binding.label.strip(), exact=True)
            option.first.wait_for(state="visible")
            # Resolve identical labels against this fresh autocomplete response.
            # The transport also checks the actual posted GUID before delivery.
            ids = [guid for label, guid in self._suggestions if " ".join(label.split()) == " ".join(binding.label.split())]
            if self._lookup_body or ids.count(binding.guid) != 1 or option.count() != len(ids):
                raise SroError("Список подсказок изменился. Сверьте выбранную запись.")
            option = option.nth(ids.index(binding.guid))
            selected[binding.hidden] = binding.guid
            self._post_once(base + "_h_in_doc", option, selected.copy())
            self._verify_fields(selected)
        finally:
            self._lookup_body = None

    def _form_values(self):
        return self.page.locator("form").first.evaluate("""form => {
          const values = {};
          for (const [k,v] of new FormData(form)) if (typeof v === "string") (values[k] ||= []).push(v);
          return values;
        }""")

    def _verify_fields(self, expected):
        if not _selected(self._form_values(), expected):
            raise SroError("СРОАрбитр не подтвердил все поля и связи назначения.")

    def prepare_new(self, authorize, on_owned=None):
        """Open and fill the one allocated blank for the current submission."""
        if not self._resolved or self._result != "not_found" or self._owned or self.candidate or self._get:
            raise SroError("Нельзя повторно создать назначение.")
        bindings, fields = self._resolved
        self._resolved = None
        if authorize("add") is not True:
            raise SroError("Создание назначения не подтверждено.")
        self._add_pending = True
        self._get = _ORIGIN + _CARD
        try:
            response = self.page.goto(self._get, wait_until="domcontentloaded")
        finally:
            self._add_pending = False
            self._get = None
        if not self._owned or not response or response.status != 200:
            raise SroError("СРОАрбитр не подтвердил новую карточку.")
        if on_owned is not None:
            on_owned(self._owned)
        return self._prepare(bindings, fields)

    def prepare_owned(self, owned):
        """Resume the exact blank claimed by Office without sending another Add."""
        if (not self._resolved or self._result not in {"not_found", "candidate"}
                or not _card_url(owned) or owned.endswith(_EMPTY) or self._owned or self._get
                or (self.candidate and self.candidate != owned)):
            raise SroError("Бланк назначения не совпадает с проверенным.")
        bindings, fields = self._resolved
        self._resolved = None
        self._owned = owned
        return self._prepare(bindings, fields, allow_filled=True)

    def _prepare(self, bindings, fields, *, allow_filled=False):
        self._open(self._owned)
        expected = _expected(bindings, fields)
        if self.candidate == self._owned:
            self._verify_fields(expected)
            self._prepared_existing = True
        elif not (allow_filled and _selected(self._form_values(), expected)):
            self._fill_blank(bindings, fields)
        self._verify_fields(expected)
        self._prepared = expected
        self._prepared_bindings = bindings
        return self._owned

    def _fill_blank(self, bindings, fields):
        blank = {k: "" for k, v in fields.items() if isinstance(v, str)}
        blank.update({_PANEL + k + "$h_in_doc": _EMPTY for k in _CONTEXTS})
        self._verify_fields(blank)
        selected = _expected([], {})
        for binding in bindings:
            self._choose(binding, selected)
        for key, value in fields.items():
            field = self.page.locator('[name="' + key + '"]')
            if isinstance(value, bool):
                if field.input_value() != "on":
                    raise SroError("Изменился формат отметок в назначении.")
                field.set_checked(value)
            elif value:
                field.fill(value)
                field.blur()

    def _verify_prepared(self):
        if not self._prepared or self.page.url != self._owned or not self.is_logged_in():
            raise SroError("Бланк назначения изменился. Сверьте данные в СРОАрбитре.")
        self._verify_fields(self._prepared)
        for binding in self._prepared_bindings:
            control = _PREFIX + binding.control + "_txt_in_doc"
            display = self.page.locator("#" + control)
            actual = display.input_value().strip() if display.is_visible() else ""
            if not actual:
                raise SroError("СРОАрбитр не показывает выбранную запись в форме назначения.")
            if binding.control in {"ctrl_select_court", "ctrl_as_owner"}:
                # The verified court and manager options are full names. Accept
                # the same words with native punctuation or additional labels.
                name = " ".join(re.findall(r"\w+", _key(binding.label)))
                displayed = " ".join(re.findall(r"\w+", _key(actual)))
                if f" {name} " not in f" {displayed} ":
                    raise SroError("В форме СРОАрбитра показаны другие суд или управляющий.")
        hidden = {_PANEL + control + "$h_in_doc" for control in _CONTEXTS}
        for key, value in self._prepared.items():
            if key in hidden:
                continue
            field = self.page.locator(f'[name="{key}"]')
            if value and not field.is_visible():
                raise SroError("СРОАрбитр скрывает заполненное поле назначения.")

    def save_prepared(self, authorize):
        """Send the one Save after the caller validates the explicit decision."""
        if self._prepared_existing:
            raise SroError("Назначение уже есть в реестре СРОАрбитра.")
        self._verify_prepared()
        expected, self._prepared = self._prepared, None
        save = self.page.locator("#ctl00_pContent_BtnItemAssignmentOk")
        if save.get_attribute("href") != f"javascript:__doPostBack('{_SAVE}','')":
            raise SroError("Не подтверждена кнопка сохранения назначения.")
        if self.page.url != self._owned or authorize("save") is not True:
            raise SroError("Сохранение назначения не подтверждено.")
        self._post_once(_SAVE, save, expected)
        return self._owned

    def verify_saved(self, *, owned):
        if not self._resolved or self._result != "candidate" or not owned or self.candidate != owned:
            raise SroError("Не подтверждено единственное сохранённое назначение.")
        if self.page.url != self.candidate:
            self._open(self.candidate)
        self._verify_fields(_expected(*self._resolved))


def _expected(bindings, fields):
    expected = {_PANEL + key + "$h_in_doc": _EMPTY for key in _CONTEXTS}
    expected.update({binding.hidden: binding.guid for binding in bindings})
    expected.update({key: ("on" if value else None) if isinstance(value, bool) else value
                     for key, value in fields.items()})
    return expected


def assignment_fields(docket, values):
    prefix, number = docket.split("-", 1)
    fields = {
        "txt_as_file_num_px": prefix, "txt_as_file_num": number, "dt_as_file_date": values["case_date"],
        "txt_as_protocol_num_1": values["protocol_number"], "txt_as_protocol_pt_1": values["protocol_item_number"],
        "dt_as_protocol_date_1": values["protocol_date"], "cb_as_reject": values["workflow_mode"] == "refusal",
        "cb_as_archive": values["workflow_mode"] == "refusal", "cb_as_visible": True,
    }
    for key, name in (("txt_as_judge", "judge_name"), ("txt_as_jude_code", "judge_code"),
                      ("txt_as_declarant_name", "applicant"), ("txt_as_declarant_address", "applicant_address"),
                      ("txt_as_text", "comments"), ("txt_as_anno", "annotation"), ("txt_as_creditors", "creditors")):
        fields[key] = values.get(name) or ""
    result = {_PANEL + key: value for key, value in fields.items()}
    result["ctl00$pContent$dt_as_date_ass"] = values.get("practitioner_appointment_date") or ""
    result["ctl00$pContent$dt_as_date_next"] = values.get("next_hearing") or ""
    return result


def check_practitioner(page, name, registration):
    heading = page.get_by_role("heading", name="Номер в реестре", exact=True)
    number = re.fullmatch(r"Номер в реестре\s+([0-9]+)", heading.locator("..").inner_text().strip())
    actual = " ".join(page.locator(PERSON_SELECTORS[k]).input_value().strip()
                      for k in ("last_name", "first_name", "middle_name"))
    if not number or number[1].lstrip("0") != registration.lstrip("0") or _key(actual) != _key(name):
        raise SroError("Не совпали ФИО или номер управляющего в реестре СРОАрбитра.")
