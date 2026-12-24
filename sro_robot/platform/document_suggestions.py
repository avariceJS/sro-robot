"""Read-only journal suggestions. No Add form, selector postback or write."""

import json
import re
import time

from playwright.sync_api import sync_playwright

from . import assignment_binding as native
from .errors import SroError


def document_url(guid):
    if not native._GUID.fullmatch(guid) or guid == native._EMPTY:
        raise ValueError("Invalid document ID")
    return native._ORIGIN + native._DOC + "?id=" + guid


def _reference(value):
    return value.strip().removeprefix("№").strip()


def _suggestions(data, direction):
    options = []
    for label, guid in native._rows(data, suggestions=True):
        row = native._DOCUMENT_LABEL.fullmatch(label.strip())
        if not row or not row["registration"].strip():
            raise SroError("Не удалось проверить формат документа в СРОАрбитре.")
        options.append(dict(guid=guid, registration=row["registration"].strip(),
                            date=native._document_date(row["date"].strip()),
                            number=_reference(row[direction])))
    return options


def suggest_documents(state, direction, query):
    """Use the same journal and cookie rules without opening a registry page per keystroke."""
    context = {"outgoing": "DocsOut", "incoming": "DocsIn"}[direction]
    with sync_playwright() as pw:
        request = pw.request.new_context(storage_state=json.loads(state))
        try:
            response = request.post(native._LOOKUP, data={"prefixText": native._number(query),
                                    "count": 20, "contextKey": context},
                                    max_redirects=0, max_retries=0, timeout=8000)
            if response.status in (301, 302, 303, 401, 403):
                raise SroError("Войдите в Office заново для подключения к СРОАрбитру.")
            if (response.status != 200 or response.url != native._LOOKUP
                    or "application/json" not in response.headers.get("content-type", "").lower()):
                raise SroError("Справочник документов СРОАрбитра не ответил.")
            return _suggestions(response.json()["d"], direction)
        finally:
            request.dispose()


def _detail(row, direction, fields, *, debtor, inn, docket, act_date, sole_proprietor, firm_names):
    outgoing = direction == "outgoing"
    actual = _reference(fields["number"])
    registration = fields["registration"].strip()
    if (fields["direction"].strip() != ("Исходящие" if outgoing else "Входящие")
            or not registration or native._registration(registration) != native._registration(row["registration"])
            or native._document_date(fields["date"].strip()) != row["date"]
            or (row["number"] and native._number(row["number"]) != native._number(actual))):
        raise ValueError("Document changed")
    annotation = fields["annotation"].strip()
    evidence, name = native._document_evidence(
        annotation, debtor, inn, docket, outgoing=outgoing, act_date=act_date,
        sole_proprietor=sole_proprietor, firm_names=firm_names,
    )
    if not outgoing and evidence not in ("verified", "unlinked"):
        initials = native._incoming_initials(annotation, debtor, docket, sole_proprietor) if not firm_names else ""
        evidence, name = ("incomplete", initials) if initials else ("conflict", "")
    if not name:
        # Never expose a whole annotation, unrelated addresses or taxpayer numbers.
        labelled = re.search(r"(?im)^[ \t]*должник[ \t]*:[ \t]*([^\r\n;,]+)", annotation)
        if labelled:
            candidate = labelled[1].strip()
            if len(candidate) <= 150 and re.fullmatch(
                    r"(?:ИП )?[А-ЯЁ][а-яёА-ЯЁ-]+(?: [А-ЯЁ][а-яёА-ЯЁ-]+){1,2}"
                    r'|(?:ООО|АО|ПАО|ЗАО|ОАО) [«"][а-яА-ЯёЁa-zA-Z .-]+[»"]', candidate):
                name = candidate
    if not actual and evidence in ("act", "verified"):
        evidence = "incomplete"
    number = actual or native._registration(registration).removesuffix(".00")
    return dict(row, number=number, debtor=name, match=evidence)


def document_details(state, direction, rows, **identity):
    """Read small batches of visible results through the existing guarded document client."""
    deadline = time.monotonic() + 12
    result = []
    with native.AssignmentBindingClient(state) as client:
        for row in rows:
            detail = dict(row, debtor="", match="unknown")
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining > 0:
                try:
                    client._read_timeout_ms = remaining
                    client.page.set_default_navigation_timeout(remaining)
                    client._open(document_url(row["guid"]))
                    fields = client.page.evaluate("""([prefix, number]) => {
                        const field = key => document.getElementById(prefix + key);
                        return {
                          direction: field("dd_doc_direct").selectedOptions[0].textContent,
                          registration: field("txt_doc_id2").value,
                          date: field("ctrl_doc_date_txt_date").value,
                          number: field(number).value,
                          annotation: field("txt_doc_comment").value
                        };
                    }""", [native._PREFIX, "txt_doc_num_out" if direction == "outgoing" else "txt_doc_num_in"])
                    detail = _detail(row, direction, fields, **identity)
                except (native.BrowserError, SroError, ValueError):
                    pass  # No selection token for an unreadable or inconsistent card.
            result.append(detail)
    return result
