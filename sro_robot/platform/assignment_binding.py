"""Resolve native selector identities before an operator requests a new assignment."""

from dataclasses import dataclass
from datetime import datetime
import json
import re
from urllib.parse import urljoin

from playwright.sync_api import Error as BrowserError

from ..core.extract import document_dockets
from ..core.firm_identity import company_name, compare_firm
from .assignment_print import (
    AssignmentRegistryClient, _BUTTON, _CARD, _LIST, _ORIGIN, _PERSON_CARD, _PREFIX,
    _GUID, _card_url, _form_fields, _selected, assignment_print_fields,
)
from .client import interrupted_navigation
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
_DOCUMENT_LABEL = re.compile(
    r"№\s*:\s*(?P<registration>[^;/]+)/\s*(?P<date>[^;]*);"
    r"\s*В\s*:\s*(?P<incoming>[^;]*);\s*И\s*:\s*(?P<outgoing>[^;]*)(?:;.*)?", re.I
)
_INCOMING_ORDER = re.compile(
    r"(?:о назначении судебного заседания|об отложении судебного заседания|"
    r"о принятии заявления о признании должника банкротом) *, *"
    r"№ *дела +(?P<case>[аa][0-9]{1,3}-[0-9]+/(?:20)?[0-9]{2}) *, *"
    r"[а-я-]+ (?:обл\.|край|ао|респ\.) *, *"
    r"должник: *(?P<name>[а-я-]+ [а-я]\. *[а-я]\.) *, *ау: *__"
)


def _key(text):
    return " ".join(text.casefold().replace("ё", "е").split())


def _number(text):
    return _key(text).removeprefix("№").strip()


def _document_date(text):
    if not re.fullmatch(r"[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{4}", text):
        raise ValueError
    return datetime.strptime(text, "%d.%m.%Y").strftime("%d.%m.%Y")


def _incoming_initials(annotation, debtor, docket, sole_proprietor):
    """A single structured court order can be offered for explicit review only."""
    order = _INCOMING_ORDER.fullmatch(_key(annotation))
    if not order or not re.fullmatch(r"А[0-9]{1,3}-[0-9]+/20[0-9]{2}", docket):
        return ""
    if order["case"].upper().replace("A", "А") not in (docket, docket.replace("/20", "/")):
        return ""
    parts = _person_name(debtor, sole_proprietor).split()
    if len(parts) != 3 or not all(re.fullmatch(r"[а-я]+(?:-[а-я]+)*", part) for part in parts):
        return ""
    surname, first, middle = parts
    if order["name"].replace(". ", ".") != f"{surname} {first[0]}.{middle[0]}.":
        return ""
    return f"{surname.title()} {first[0].upper()}.{middle[0].upper()}."


def _registration(text):
    # Only the registration field uses decimal formatting. Never strip a
    # suffix or leading zeros from the actual incoming/outgoing reference.
    text = _number(text)
    match = re.fullmatch(r"([0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,]([0-9]{2}))?", text)
    if not match:
        return text
    return match[1].replace(" ", "") + "." + (match[2] or "00")


def _person_name(name, sole_proprietor):
    name = _key(name)
    if sole_proprietor:
        return re.sub(r"^(?:ип|индивидуальный предприниматель) ", "", name)
    return name


def _rows(data, *, suggestions=False):
    """A full page can prove presence of one selected ID, never uniqueness by number."""
    rows = []
    try:
        if not isinstance(data, list) or len(data) > (20 if suggestions else 19):
            raise ValueError
        for item in data:
            pair = json.loads(item) if isinstance(item, str) else item
            label, guid = pair["First"], pair["Second"]
            if not isinstance(label, str) or not _GUID.fullmatch(guid) or not guid.replace("-", "").strip("0"):
                raise ValueError
            rows.append((label, guid.lower()))
        if suggestions and len({guid for _, guid in rows}) != len(rows):
            raise ValueError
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


@dataclass(frozen=True)
class DocumentBinding(Binding):
    registration: str
    date: str
    debtor: str
    annotation: str
    incomplete: bool
    registration_only: bool = False
    document_date: str = ""
    act_match: bool = False
    pinned: bool = False


def preferred_outgoing(options):
    """Keep ties for explicit choice. Saved IDs must use the original full list."""
    return tuple(b for b in options if b.act_match) or options


def _document_evidence(annotation, debtor, inn, docket, *, firm_names=(), sole_proprietor=False,
                       act_date="", outgoing=False):
    """Require consistent ownership evidence before ranking an outgoing document."""
    # Pasted WebForms text can contain non-breaking spaces and mixed line
    # endings. Keep line boundaries so a second debtor can never disappear.
    annotation = re.sub(r"[^\S\n]+", " ", "\n".join(annotation.splitlines()))
    # Registration date belongs to the document. Compare the court date only
    # when the annotation explicitly labels it as such.
    act = r"дата\s+(?:судебного\s+)?акта"
    case_label = r"(?:номер\s+)?дел[ао]"
    if outgoing:
        act += r"|дата\s+определения|(?:определение|судебный\s+акт)\s+от"
        case_label += r"|по\s+делу"
    act = rf"(?i)\b(?:{act})\b"
    dated = act + r"[\s:—–-]*(\d{1,2}\.\d{1,2}\.\d{4})\b"
    dates = re.findall(dated, annotation)
    if len(dates) != len(re.findall(act, annotation)):
        return "conflict", ""
    try:
        if any(_document_date(date) != _document_date(act_date) for date in dates):
            return "conflict", ""
    except ValueError:
        return "conflict", ""
    annotation = re.sub(dated, "", annotation)
    cases, remaining, unresolved = document_dockets(annotation)
    if unresolved:
        return "conflict", ""
    inn_pattern = r"(?i)\bинн\b(?:\s+должника)?[\s:№—–-]*([0-9][0-9\xa0 \t-]*)"
    identifiers = re.findall(inn_pattern, annotation)
    numbers = {re.sub(r"\D", "", number) for number in identifiers}
    if (len(identifiers) != len(re.findall(r"(?i)\bинн\b", annotation))
            or cases - {docket} or numbers - {inn}):
        return "conflict", ""
    # Accept a name and identifiers on the same line, in either order.
    remaining = re.sub(inn_pattern, "", remaining)
    remaining = re.sub(rf"(?i)\b(?:{case_label})\b[ \t:№-]*(?=[,;\r\n]|$)", "", remaining)
    # Compare the entire remainder, including any continuation of the name.
    # Removing only an introductory label leaves conflicting parties visible.
    remaining = remaining.strip(" \n,;№")
    name = re.sub(r"(?i)^должник\b(?: *[:—–-]| +|$)", "", remaining).strip(" \n,;№")
    if name and _person_name(name, sole_proprietor) != _person_name(debtor, sole_proprietor):
        # Aliases come exclusively from the company card checked in this run.
        if not firm_names or company_name(name) not in {company_name(n) for n in (debtor, *firm_names)} - {""}:
            return "conflict", ""
    if outgoing:
        if cases and dates:
            return "act", name
        if not (name or numbers):
            return "unlinked", ""
    return ("verified" if name and (cases or numbers) else "incomplete"), name


class ExistingAssignmentConflict(SroError):
    """A verified identity with differences, never a receipt or permission to write."""

    def __init__(self, address, differences):
        if not _card_url(address) or address.endswith(_EMPTY):
            raise SroError("Не подтверждён адрес назначения.")
        self.address = address
        super().__init__("Назначение уже есть в СРОАрбитре. Сверьте " + ", ".join(differences)
                         + " с карточкой и исправьте черновик. Повторно создавать назначение не нужно.")


class AssignmentBindingClient(AssignmentRegistryClient):
    """A read-only lookup until the single Add transition on a clean registry result."""

    # Chromium reports an aborted route as blocked even for upstream timeouts.
    # Preserve the cause only for allowed card GETs and autocomplete requests.
    interrupted_read = refused_read = False
    _reading_related = False
    _add_pending = False
    _prepared_existing = False
    _get = _lookup_body = _action = _owned = _result = _resolved = _prepared = None
    _prepared_bindings = ()
    _suggestions = ()
    _choosing_pinned = False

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
        reading = not (add or save) and (route.request.method == "GET" or route.request.url == _LOOKUP)
        self.interrupted_read = self.refused_read = False
        try:
            response = route.fetch(max_redirects=0, max_retries=0, timeout=self._read_timeout_ms)
        except BrowserError as exc:
            self.interrupted_read = reading and interrupted_navigation(exc)
            self.refused_read = reading and not self.interrupted_read
            route.abort("blockedbyclient")
            return
        if reading and response.status != 200:
            self.interrupted_read = (response.status in {408, 500, 502, 503, 504}
                                     and not response.headers.get("retry-after"))
            self.refused_read = not self.interrupted_read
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
                self._suggestions = _rows(response.json()["d"], suggestions=self._choosing_pinned)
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

    def _lookup(self, control, query, *, suggestions=False):
        body = {"prefixText": query, "count": 20, "contextKey": _CONTEXTS[control]}
        self._lookup_body = body
        try:
            data = self.page.evaluate("""async ([url, body]) => (await (await fetch(url, {
              method: "POST", redirect: "error", headers: {"Content-Type":"application/json; charset=utf-8"},
              body: JSON.stringify(body)})).json()).d""", [_LOOKUP, body])
            if self._lookup_body:
                raise SroError("Поиск не подтверждён.")
            return _rows(data, suggestions=suggestions)
        finally:
            self._lookup_body = None

    def _practitioner(self, name, registration):
        query = name.split()[0]
        matches = []
        for text, guid in self._lookup("ctrl_as_owner", query):
            if _key(text) != _key(name):
                continue
            self._open(_ORIGIN + _PERSON_CARD + "?id=" + guid)
            if _practitioner_number(self.page, name) == registration.lstrip("0"):
                matches.append(Binding("ctrl_as_owner", query, text, guid))
        if len(matches) != 1:
            raise SroError("Не найден единственный управляющий с указанными ФИО и номером в реестре.")
        return matches[0]

    def _debtor_by_inn(self, inn):
        if not re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", inn):
            raise SroError("Проверьте ИНН должника.")
        return [Binding("ctrl_select_debtor", inn, text, guid)
                for text, guid in self._lookup("ctrl_select_debtor", inn)
                if re.search(rf"(?<!\d){inn}(?!\d)", text)]

    def _person_fields(self):
        return {key: self.page.locator(PERSON_SELECTORS[key]).input_value().strip()
                for key in ("last_name", "first_name", "middle_name", "inn")}

    def _firm_fields(self):
        return {key: self.page.locator(FIRM_SELECTORS["firm_" + key]).input_value().strip()
                for key in ("inn", "ogrn", "short_name", "full_name")}

    def lookup_debtor(self, inn, entity_kind):
        """Read a single exact registry card for review. Never open a blank."""
        firm = entity_kind == "legal_entity"
        if (self._opened or entity_kind not in ("person", "sole_proprietor", "legal_entity")
                or len(inn) != (10 if firm else 12)):
            raise SroError("Проверьте тип должника и ИНН.")
        self.page.set_default_navigation_timeout(self._read_timeout_ms + 10_000)
        self._open_registry()
        matches = self._debtor_by_inn(inn)
        if not matches:
            raise SroError("Карточка с таким ИНН не найдена в СРОАрбитре. Проверьте ИНН.")
        if len(matches) != 1:
            raise SroError("По этому ИНН найдено несколько карточек. Сверьте их в СРОАрбитре.")
        url = _ORIGIN + (_FIRM if firm else _PERSON_CARD) + "?id=" + matches[0].guid
        self._open(url)
        if firm:
            values = self._firm_fields()
            values["legal_name"] = values.pop("full_name") or values["short_name"]
            values["kpp"] = self.page.locator(FIRM_SELECTORS["firm_kpp"]).input_value().strip()
            complete = bool(values["legal_name"])
        else:
            values = self._person_fields()
            complete = bool(values["last_name"] and values["first_name"])
            if entity_kind == "sole_proprietor":
                name = " ".join(values[k] for k in ("last_name", "first_name", "middle_name") if values[k])
                values = {"inn": values["inn"], "debtor_name": name}
        if not complete or values["inn"] != inn:
            raise SroError("Проверьте имя или название и ИНН в карточке СРОАрбитра.")
        return {"values": values, "url": url}

    def _participant(self, name, inn, *, ogrn="", firm_binding=None, sole_proprietor=False, person_url=""):
        person = len(inn) == 12 or bool(person_url)
        if person_url:
            if not _card_url(person_url, _PERSON_CARD) or person_url.endswith(_EMPTY) or inn or sole_proprietor:
                raise SroError("Проверьте привязку карточки должника в СРОАрбитре.")
            # A surname is a search hint only. The verified receipt chooses the GUID.
            query = " ".join(name.split()).partition(" ")[0]
            if not query:
                raise SroError("Укажите фамилию должника.")
            matches = [Binding("ctrl_select_debtor", query, text, guid)
                       for text, guid in self._lookup("ctrl_select_debtor", query)
                       if person_url.lower() == _ORIGIN + _PERSON_CARD + "?id=" + guid.lower()]
        else:
            if sole_proprietor and not person:
                raise SroError("Проверьте ИНН должника.")
            matches = self._debtor_by_inn(inn)
        if len(matches) != 1:
            raise SroError("Не удалось однозначно найти карточку должника. Сверьте её в СРОАрбитре.")
        binding = matches[0]
        url = _ORIGIN + (_PERSON_CARD if person else _FIRM) + "?id=" + binding.guid
        if firm_binding is not None and (person or url.lower() != firm_binding["url"].lower()):
            raise SroError("Для этого ИНН выбрана другая карточка. Сверьте организацию в СРОАрбитре.")
        self._open(url)
        if person:
            fields = self._person_fields()
            actual = " ".join(fields[k] for k in ("last_name", "first_name", "middle_name"))
            if _person_name(name, sole_proprietor) != _key(actual) or fields["inn"] != inn:
                raise SroError("Не совпали имя или ИНН должника в СРОАрбитре.")
            return binding, ()

        live = self._firm_fields()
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

    def _documents(self, number, debtor, inn, docket, *, outgoing, firm_names=(), sole_proprietor=False,
                   act_date="", allow_legacy=False, selection=None):
        role = "Исходящий" if outgoing else "Входящий"
        control = "ctrl_selector2" if outgoing else "ctrl_selector1"
        number = _number(number)
        if not number:
            raise SroError("Укажите номер документа.")
        direction_key = "outgoing" if outgoing else "incoming"
        field = "txt_doc_num_out" if outgoing else "txt_doc_num_in"
        matches = []
        ownership_issue = ""

        def value(key):
            return self.page.locator("#" + _PREFIX + key).input_value().strip()

        if selection is not None:
            changed = f"{role} документ изменился или недоступен. Выберите документ заново."
            if (not isinstance(selection, dict)
                    or not all(isinstance(selection.get(k), str) and selection[k].strip()
                               for k in ("guid", "number", "registration", "date"))
                    or not _GUID.fullmatch(selection["guid"]) or selection["guid"] == _EMPTY
                    or _number(selection["number"]) != number):
                raise SroError(changed, code="document_missing")
            suggestions = [(label, guid) for label, guid in self._lookup(control, number, suggestions=True)
                           if guid.lower() == selection["guid"].lower()]
            if len(suggestions) != 1:
                raise SroError(changed, code="document_missing")
        else:
            suggestions = self._lookup(control, number)
        for label, guid in suggestions:
            row = _DOCUMENT_LABEL.fullmatch(label.strip())
            if not row:
                raise SroError(f"{role} документ. Не удалось проверить формат подсказок СРОАрбитра.")
            # Empty В:/И: in a suggestion does not prove the card has no number.
            # Inspect a lone unlabeled result only when neither direction nor
            # a partial registration explains it. Require the real reference below.
            reference = _number(row[direction_key])
            registered = _registration(row["registration"])
            registration_hit = registered == _registration(number)
            reg_token = registered.removesuffix(".00")
            if reference and reference != number:
                continue
            if selection is None and not reference and not registration_hit and (
                    len(suggestions) != 1 or row["incoming"].strip() or row["outgoing"].strip()
                    or number in registered or reg_token in number):
                continue
            self._open(_ORIGIN + _DOC + "?id=" + guid)
            direction = self.page.locator("#" + _PREFIX + "dd_doc_direct option:checked").text_content()
            date = value("ctrl_doc_date_txt_date")
            document_date = value("ctrl_doc_date_create_txt_date")
            registration = value("txt_doc_id2")
            actual = _number(value(field))
            try:
                date = _document_date(date)
                listed_date = _document_date(row["date"].strip())
                if selection is not None and (date != _document_date(selection["date"])
                                              or registered != _registration(selection["registration"])):
                    raise SroError(changed, code="document_missing")
                # Existing receipts include the original optional field spelling.
                if document_date == "__.__.____":
                    document_date = ""
                if document_date:
                    _document_date(document_date)
            except ValueError:
                raise SroError(f"{role} документ. Проверьте даты регистрации и документа в СРОАрбитре.") from None
            if (_key(direction) not in {_key(role), _key(role[:-2] + "ие")}
                    or (reference and actual != reference) or date != listed_date
                    or not registration or _registration(registration) != _registration(row["registration"])):
                raise SroError(f"{role} документ. Не совпали направление, номер или дата с карточкой.")
            if actual != number and (actual or not registration_hit):
                continue
            annotation = value("txt_doc_comment")
            evidence, owner = _document_evidence(annotation, debtor, inn, docket, firm_names=firm_names,
                                                  sole_proprietor=sole_proprietor, act_date=act_date, outgoing=outgoing)
            if evidence == "unlinked":
                if not allow_legacy or selection is not None:
                    ownership_issue = "В аннотации нужны номер дела и дата акта либо имя, название или ИНН должника."
                    continue
                evidence = "incomplete"
            if evidence == "conflict" or (not outgoing and evidence != "verified"):
                owner = "" if outgoing or firm_names else _incoming_initials(annotation, debtor, docket, sole_proprietor)
                if not owner:
                    ownership_issue = ("Сверьте должника, ИНН, дело и дату акта в аннотации."
                                       if evidence == "conflict" else
                                       "В аннотации нужны должник и номер дела или ИНН.")
                    continue
                evidence = "incomplete"
            matches.append(DocumentBinding(control, number, label, guid, registration, date, owner, annotation,
                                            incomplete=evidence == "incomplete" or not actual,
                                            registration_only=not actual, document_date=document_date,
                                            act_match=evidence == "act", pinned=selection is not None))
        if not matches:
            if ownership_issue:
                raise SroError(f"{role} документ найден. {ownership_issue}", code="document_missing")
            raise SroError(f"{role} документ не найден для этого назначения. "
                           "Сверьте номер документа, должника, ИНН и дело в СРОАрбитре.", code="document_missing")
        if len({b.guid.lower() for b in matches}) != len(matches):
            raise SroError(f"{role} документ. Проверьте повторяющиеся записи в СРОАрбитре.")
        return tuple(sorted(matches, key=lambda b: (not b.act_match, b.guid.lower())))

    def _existing_fields(self, courts, participant, fields, *, missing=""):
        self._open(self.candidate)
        registered = self._form_values()
        identity = {_PANEL + key: fields[_PANEL + key] for key in (
            "txt_as_file_num_px", "txt_as_file_num", "dt_as_file_date",
        )}
        identity[participant.hidden] = participant.guid
        if (not _selected(registered, identity)
                or not any(_selected(registered, {court.hidden: court.guid}) for court in courts)):
            raise SroError("В реестре есть назначение по этому делу. Сверьте должника, суд и дату акта.")
        differences = [missing] if missing else []
        for name, label in (("txt_as_protocol_num_1", "номер протокола"),
                            ("txt_as_protocol_pt_1", "пункт протокола"),
                            ("dt_as_protocol_date_1", "дату протокола")):
            if not _selected(registered, {_PANEL + name: fields[_PANEL + name]}):
                differences.append(label)
        if differences:
            raise ExistingAssignmentConflict(self.candidate, differences)
        return registered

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
                ogrn="", firm_binding=None, sole_proprietor=False, person_url=""):
        self._resolved = None
        court = values["arbitration_court"]
        manager = values.get("practitioner")
        outgoing, incoming = values["outgoing_number"], values.get("incoming_number")
        mode = values["workflow_mode"]
        if "_incoming_document" in values and not incoming:
            raise SroError("Проверьте номер выбранного входящего документа.")
        if (mode not in {"normal", "refusal"} or not debtor or not court or not (inn or person_url)
                or (mode == "normal" and not (manager and manager.strip() and registration and registration.strip("0")))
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
            self.candidate = self._candidate_url
            if not _card_url(self.candidate):
                raise SroError("СРОАрбитр не подтвердил адрес назначения.")
        if self._result == "not_found":
            self._check_add_link()
        matches = {guid.lower(): Binding("ctrl_select_court", court, label, guid)
                   for label, guid in self._lookup("ctrl_select_court", court) if _key(label) == _key(court)}
        if not matches:
            raise SroError("Суд не найден в справочнике СРОАрбитра. Проверьте название.")
        courts = tuple(matches[key] for key in sorted(matches))
        participant, firm_names = self._participant(debtor, inn, ogrn=ogrn, firm_binding=firm_binding,
                                                    sole_proprietor=sole_proprietor, person_url=person_url)
        bindings = [participant]
        if manager:
            bindings.append(self._practitioner(manager, registration))
        ownership = dict(debtor=debtor, inn=inn, docket=docket, firm_names=firm_names,
                         sole_proprietor=sole_proprietor, act_date=values["case_date"])

        reading_saved = bool(self.candidate and not recheck_choice)

        def find_document(number, outgoing):
            key = "_outgoing_document" if outgoing else "_incoming_document"
            if key in values and values[key] is None:
                raise SroError("Выберите документ заново.")
            try:
                return self._documents(number, outgoing=outgoing, allow_legacy=reading_saved and outgoing,
                                       selection=values.get(key), **ownership)
            except SroError as exc:
                if reading_saved and exc.code == "document_missing":
                    self._existing_fields(courts, participant, fields,
                                          missing="исходящий документ" if outgoing else "входящий документ")
                raise

        incoming_options = find_document(incoming, False) if incoming else ()
        outgoing_options = find_document(outgoing, True)
        if reading_saved:
            # A pending staff selection must match in verify_saved. Only a fresh
            # read can disambiguate court and document rows using their saved IDs.
            registered = self._existing_fields(courts, participant, fields)

            def saved(options):
                if not options:
                    return None
                ids = registered.get(options[0].hidden, [])
                selected = [b for b in options if len(ids) == 1 and b.guid.lower() == ids[0].lower()]
                if len(selected) != 1:
                    label = "входящий документ" if options[0].control == "ctrl_selector1" else "исходящий документ"
                    raise ExistingAssignmentConflict(self.candidate, [label])
                return selected[0]

            selected = saved(courts), saved(incoming_options), saved(outgoing_options)
        elif choose:
            selected = choose(courts, tuple(bindings), incoming_options, outgoing_options)
            if selected is None:
                return None
        else:
            preferred = preferred_outgoing(outgoing_options)
            if (len(courts) != 1 or len(preferred) != 1 or len(incoming_options) > 1
                    or preferred[0].incomplete or any(b.incomplete for b in incoming_options)):
                raise SroError("Уточните реквизиты назначения.")
            selected = courts[0], incoming_options[0] if incoming_options else None, preferred[0]
        court, received, sent = selected
        if court not in courts or received not in (incoming_options or (None,)) or sent not in outgoing_options:
            raise SroError("Проверьте выбранный суд и документы.")
        bindings.insert(0, court)
        if received:
            bindings.append(received)
        bindings.append(sent)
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
        self._choosing_pinned = isinstance(binding, DocumentBinding) and binding.pinned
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
            self._choosing_pinned = False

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
        # Each selector reloads this same form. Reuse only fresh public JS/CSS
        # from its initial load through selection, never across Save or resume.
        self._registry_assets = {}
        try:
            self._open(self._owned)
            expected = _expected(bindings, fields)
            if self.candidate == self._owned:
                self._verify_fields(expected)
                self._prepared_existing = True
            elif not (allow_filled and _selected(self._form_values(), expected)):
                self._fill_blank(bindings, fields)
        finally:
            self._registry_assets = None
        self._verify_fields(expected)
        self._prepared = expected
        self._prepared_bindings = bindings
        return self._owned

    def _fill_blank(self, bindings, fields):
        blank = {k: "" for k, v in fields.items() if isinstance(v, str)}
        blank.update({_PANEL + k + "$h_in_doc": _EMPTY for k in _CONTEXTS})
        selected = _expected([], {})
        publication = _PANEL + "cb_as_visible"
        if not fields[publication]:
            # Do not release even a selector postback with unexpected publication.
            blank[publication] = selected[publication] = None
        self._verify_fields(blank)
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


def assignment_selector_fields(bindings):
    """Native posted identities, including explicit empty selectors."""
    expected = {_PANEL + key + "$h_in_doc": _EMPTY for key in _CONTEXTS}
    expected.update({binding.hidden: binding.guid for binding in bindings})
    return expected


def _expected(bindings, fields):
    expected = assignment_selector_fields(bindings)
    expected.update({key: ("on" if value else None) if isinstance(value, bool) else value
                     for key, value in fields.items()})
    return expected


def assignment_fields(docket, values):
    fields = {
        **assignment_print_fields(docket, values),
        "cb_as_archive": values["workflow_mode"] == "refusal", "cb_as_visible": values.get("publication") != "0",
    }
    for key, name in (("txt_as_judge", "judge_name"), ("txt_as_jude_code", "judge_code"),
                      ("txt_as_declarant_name", "applicant"), ("txt_as_declarant_address", "applicant_address"),
                      ("txt_as_text", "comments"), ("txt_as_anno", "annotation"), ("txt_as_creditors", "creditors")):
        fields[key] = values.get(name) or ""
    result = {_PANEL + key: value for key, value in fields.items()}
    result["ctl00$pContent$dt_as_date_ass"] = values.get("practitioner_appointment_date") or ""
    result["ctl00$pContent$dt_as_date_next"] = values.get("next_hearing") or ""
    return result


def _practitioner_number(page, name):
    heading = page.get_by_role("heading", name="Номер в реестре", exact=True)
    number = re.fullmatch(r"Номер в реестре\s+([0-9]+)", heading.locator("..").inner_text().strip())
    actual = " ".join(page.locator(PERSON_SELECTORS[k]).input_value().strip()
                      for k in ("last_name", "first_name", "middle_name"))
    if not number or not number[1].strip("0") or _key(actual) != _key(name):
        raise SroError("Не совпали ФИО или номер управляющего в реестре СРОАрбитра.")
    return number[1].lstrip("0")


def check_practitioner(page, name, registration):
    if _practitioner_number(page, name) != registration.lstrip("0"):
        raise SroError("Не совпали ФИО или номер управляющего в реестре СРОАрбитра.")
