"""Guarded nested address editor for owned SRO person and firm cards.

The editor has separate Add and Save postbacks. This module prepares values for
an already qualified editor; opening or saving the editor belongs to the
guarded scenario and client lifecycle.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from html import escape
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as PWTimeout

from ..core.address import split_address
from .errors import SroError
from .firm_form import firm_record_url, select_exact_option

logger = logging.getLogger(__name__)

ADDRESS_FIELD_KEYS = {
    "index": "firm_addr_index",
    "area": "firm_addr_area",
    "district": "firm_addr_district",
    "city": "firm_addr_city",
    "street": "firm_addr_street",
    "build": "firm_addr_build",
    "room": "firm_addr_room",
}

PERSON_ADDRESS_FIELD_KEYS = {
    "index": "addr_index",
    "area": "addr_area",
    "district": "addr_district",
    "city": "addr_city",
    "street": "addr_street",
    "build": "addr_build",
    "room": "addr_room",
}

_PERSON_ADDRESS_REVIEW_LABELS = {
    "addr_index": "Индекс",
    "addr_country": "Страна",
    "addr_area": "Регион",
    "addr_district": "Район",
    "addr_city": "Город / населённый пункт",
    "addr_street": "Улица",
    "addr_build": "Дом",
    "addr_box": "Корпус",
    "addr_room": "Квартира / помещение",
}


@dataclass(frozen=True)
class _AddressProfile:
    kind: str
    contacts_tab: str
    add: str
    cancel: str
    type_select: str
    fields: dict[str, str]
    country: str
    box: str


_FIRM = _AddressProfile(
    "firm", "firm_contacts_tab", "firm_address_add", "firm_address_cancel",
    "firm_address_type", ADDRESS_FIELD_KEYS, "firm_addr_country", "firm_addr_box",
)
_PERSON = _AddressProfile(
    "person", "person_contacts_tab", "person_address_add", "person_address_cancel",
    "address_kind_select", PERSON_ADDRESS_FIELD_KEYS, "addr_country", "addr_box",
)

ADDRESS_KIND_LABELS = {
    "postal": "Почтовый адрес",
    "registration": "Адрес регистрации",
    "actual": "Фактический адрес",
}

_TYPE_STEMS = {
    "Почтовый адрес": "почтов",
    "Адрес регистрации": "регистрац",
    "Фактический адрес": "фактическ",
}
_GENERIC_ADDRESS_WORDS = {
    "г", "гор", "город", "ул", "улица", "д", "дом", "кв", "квартира",
    "корп", "корпус", "оф", "офис", "обл", "область", "рн", "район",
}


def _code(profile: _AddressProfile, suffix: str) -> str:
    return f"{profile.kind}_address_{suffix}"


def _owned_record_url(url: str, base_url: str, profile: _AddressProfile) -> bool:
    if profile.kind == "firm":
        return firm_record_url(url, base_url)
    try:
        target = urlsplit(url)
        base = urlsplit(base_url)
        identity = parse_qs(target.query, keep_blank_values=True)
    except (TypeError, ValueError):
        return False
    return bool(
        (target.scheme, target.netloc) == (base.scheme, base.netloc)
        and target.path.casefold() == "/register/person_card.aspx"
        and set(identity) == {"id"} and len(identity["id"]) == 1
        and identity["id"][0].strip() and target.query.startswith("id=")
        and "&" not in target.query and ";" not in target.query
        and not target.fragment
    )


def address_field_values(raw: str, *, profile: _AddressProfile = _FIRM) -> dict[str, str]:
    """Keep the reviewed person line intact. Split only firm addresses."""
    text = " ".join(raw.split())
    if not text:
        return {}
    if profile is _PERSON:
        return {profile.country: text}
    parts = split_address(text)
    normalized_values = [re.sub(r"\W+", "", value).casefold() for value in parts.values()]
    segments = [re.sub(r"\W+", "", value).casefold()
                for value in text.split(",") if value.strip()]
    if not parts or any(segment and not any(segment in value for value in normalized_values)
                        for segment in segments):
        parts = {"street": text}
    box = ""
    if "build" in parts:
        build_parts = [part.strip() for part in parts["build"].split(",") if part.strip()]
        boxes = [part for part in build_parts if re.match(r"^корп(?:ус|\.)?\s*\S", part, re.I)]
        if len(boxes) == 1:
            box = boxes[0]
            parts["build"] = ", ".join(part for part in build_parts if part != box)
    result = {profile.fields[key]: value for key, value in parts.items()
              if key in profile.fields and value}
    if box:
        result[profile.box] = box
    return result


def _require_owned_preview(client, profile: _AddressProfile = _FIRM) -> None:
    url = client.page.url
    if (
        not client.prepare_only or not client.owned_add_required
        or client.operator_save_enabled
        or not _owned_record_url(url, client.cfg.base_url, profile)
        or url not in {
            getattr(client, f"_new_{profile.kind}_form_url", None),
            getattr(client, f"_owned_{profile.kind}_preview_url", None),
        }
    ):
        raise SroError("SRO address editor has no owned preview identity", code=_code(profile, "unbound"))


def _require_owned_save(client, profile: _AddressProfile = _FIRM) -> None:
    url = client.page.url
    if (
        not client.prepare_only or not client.owned_add_required
        or not client.operator_save_enabled
        or not _owned_record_url(url, client.cfg.base_url, profile)
        or url != getattr(client, f"_owned_{profile.kind}_form_url", None)
    ):
        raise SroError("SRO address Save has no owned card identity", code=_code(profile, "unbound"))


def _address_rows(client, profile: _AddressProfile = _FIRM) -> tuple[int, str]:
    """Read the rendered address section without re-clicking the active tab."""
    resumed = profile is _PERSON and getattr(client, "_resumed_person_form_url", None)
    live_person = resumed or (profile is _PERSON and client.operator_save_enabled
                              and getattr(client, "_person_add_used", False))

    def bound():
        return client.resumed_person_form_bound(client.page.url) if resumed else client._live_person_save_bound()

    if live_person and not bound():
        raise SroError("Person address form changed", code="person_address_unbound")
    if not live_person or not client.el(profile.add).is_visible():
        client.el(profile.contacts_tab).click()
        client.settle()
    add = client.el(profile.add)
    add.wait_for(state="visible", timeout=client.cfg.timeout_ms)
    if not live_person:
        rows = add.locator("xpath=../following-sibling::table[1]//tr")
        count = rows.count()
        return count, rows.first.inner_text() if count == 1 else ""

    # WebForms can wrap the address table or nest another table for Copy.
    # Require the known anchors and inspect only the visible section between them.
    section = client.el("person_contacts_panel").evaluate(
        r"""(panel, selectors) => {
            const [add, phone, comment] = selectors.map(s => panel.querySelector(s));
            const visible = e => e?.getClientRects().length && getComputedStyle(e).visibility === 'visible';
            if (![add, phone, comment].every(visible)
                || !(add.compareDocumentPosition(phone) & Node.DOCUMENT_POSITION_FOLLOWING)
                || !(phone.compareDocumentPosition(comment) & Node.DOCUMENT_POSITION_FOLLOWING))
                return null;
            const parts = panel.innerText.split(add.innerText.trim());
            if (!add.innerText.trim() || parts.length !== 2 || !parts[1].includes('Телефоны')) return null;
            const text = parts[1].split('Телефоны')[0].trim();
            const area = document.createRange();
            area.setStartAfter(add);
            // The first phone number sits in a nested table after a separate header row.
            const phones = [...panel.querySelectorAll('th')].find(e =>
                visible(e) && e.innerText.trim() === 'Телефоны'
                && (add.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_FOLLOWING)
                && (e.compareDocumentPosition(phone) & Node.DOCUMENT_POSITION_FOLLOWING));
            area.setEndBefore(phones?.closest('tr') || phone);
            const inside = e => e !== add && area.intersectsNode(e) && visible(e);
            const controls = [...panel.querySelectorAll('a,button,[role=link]')].filter(inside);
            const rows = [...panel.querySelectorAll('tr')].filter(e => inside(e)
                && !e.contains(add) && !e.contains(phone));
            if (!text) return controls.length || rows.length ? null : '';
            const links = controls.filter(e => e.innerText.trim() && e.innerText.trim() !== 'Копировать');
            if (links.length !== 1 || !rows.some(row => row.contains(links[0]))) return null;
            return text;
        }""",
        [client.sel(profile.add), client.sel("person_contact_phone"), client.sel("person_contact_comment")],
    )
    if section is None or not bound():
        raise SroError("Person address list could not be verified", code="person_address_save_unknown")
    return int(bool(section)), section


def read_address_baseline(client, *, profile: _AddressProfile = _FIRM) -> int:
    """Count rows in the exact owned firm card's address list."""
    _require_owned_preview(client, profile)
    return _address_rows(client, profile)[0]


def verify_owned_address_blank(client, *, profile: _AddressProfile = _FIRM) -> None:
    """Require zero address rows on an exact owned preview or Save card."""
    if client.operator_save_enabled:
        _require_owned_save(client, profile)
    else:
        _require_owned_preview(client, profile)
    if _address_rows(client, profile)[0] != 0:
        raise SroError("Owned SRO card already has an address", code=f"{profile.kind}_address_drift")


def verify_no_address_change(client, baseline: int, *, profile: _AddressProfile = _FIRM) -> None:
    if not isinstance(baseline, int) or baseline != 0:
        raise SroError("SRO address baseline is not empty", code=_code(profile, "drift"))
    if read_address_baseline(client, profile=profile) != baseline:
        raise SroError("SRO address changed after Cancel", code=_code(profile, "drift"))


def _fill_editor(client, raw: str, label: str,
                 profile: _AddressProfile = _FIRM) -> dict[str, str]:
    selected = select_exact_option(client, profile.type_select, label)
    client.settle()
    if selected != label:
        raise SroError("SRO address type changed", code=_code(profile, "readback_mismatch"))
    values = address_field_values(raw, profile=profile)
    # The vendor's new editor contains literal placeholders in these three
    # input values; clear them, including when the source omits that part.
    for key in (*profile.fields.values(), profile.country, profile.box):
        field = client.el(key)
        field.wait_for(state="visible", timeout=client.cfg.timeout_ms)
        field.scroll_into_view_if_needed()
        field.fill(values.get(key, ""))
    for key in (*profile.fields.values(), profile.country, profile.box):
        if (client.el(key).input_value() or "").strip() != values.get(key, ""):
            raise SroError("SRO address field read-back mismatch", code=_code(profile, "readback_mismatch"))
    selected_after = (client.el(profile.type_select).locator("option:checked").inner_text() or "").strip()
    if selected_after != label:
        raise SroError("SRO address type read-back mismatch", code=_code(profile, "readback_mismatch"))
    return values


def _address_label(raw: str, address_kind: str, profile: _AddressProfile = _FIRM) -> str:
    if not raw.strip():
        raise SroError("SRO address is empty", code=_code(profile, "missing"))
    label = ADDRESS_KIND_LABELS.get(address_kind)
    if not label:
        raise SroError("SRO address type must be selected", code=_code(profile, "kind_missing"))
    return label


@contextmanager
def _address_preview_stage(native_crop: bool, stage: str):
    try:
        yield
    except PWTimeout:
        if not native_crop:
            raise
        logger.warning("Live person address preview timed out: stage=%s", stage)
        raise SroError(
            "Live person address preview timed out", code=f"person_address_preview_{stage}_timeout",
        ) from None
    except BrowserError:
        if native_crop:
            logger.warning("Live person address preview browser error: stage=%s", stage)
        raise


def preview_address(client, raw: str, address_kind: str, *,
                    profile: _AddressProfile = _FIRM, native_crop: bool = False) -> tuple[dict[str, str], str]:
    """Fill and photograph the nested editor, then Cancel without saving it."""
    if native_crop and profile is not _PERSON:
        raise SroError("Cropped address preview requires the person editor")
    label = _address_label(raw, address_kind, profile)
    with _address_preview_stage(native_crop, "baseline"):
        baseline = read_address_baseline(client, profile=profile)
    if baseline != 0:
        raise SroError("Owned SRO card already has an address", code=_code(profile, "drift"))
    with _address_preview_stage(native_crop, "add"):
        getattr(client, f"arm_owned_{profile.kind}_address_add")()
        client.el(profile.add).click()
    with _address_preview_stage(native_crop, "kind"):
        client.el(profile.type_select).wait_for(state="visible", timeout=client.cfg.timeout_ms)
    client.settle()
    failed = False
    try:
        with _address_preview_stage(native_crop, "fill"):
            _require_owned_preview(client, profile)
            values = _fill_editor(client, raw, label, profile)
        name = f"{profile.kind}_address_filled"
        with _address_preview_stage(native_crop, "capture"):
            if native_crop:
                panel = client.el("person_address_panel")
                panel.wait_for(state="visible", timeout=client.cfg.timeout_ms)
                screenshot = str(client.shot(name, element=panel))
            else:
                screenshot = str(client.shot(name))
    except Exception:
        failed = True
        raise
    finally:
        try:
            with _address_preview_stage(native_crop, "cancel"):
                _require_owned_preview(client, profile)
                getattr(client, f"arm_owned_{profile.kind}_address_cancel")()
                client.el(profile.cancel).click()
                client.settle()
                if native_crop:
                    client.el(profile.type_select).wait_for(state="hidden", timeout=client.cfg.timeout_ms)
                verify_no_address_change(client, baseline, profile=profile)
        except Exception:
            if not (native_crop and failed):
                raise
            logger.warning("Live person address preview Cancel remains unverified after an earlier failure")
    return {profile.type_select: label, **values}, screenshot


def read_saved_address_receipt(client, *, expected_label: str | None = None,
                               expected_values: dict[str, str] | None = None,
                               expected_line: str | None = None,
                               profile: _AddressProfile = _FIRM) -> dict[str, str]:
    """Read one displayed child row on the exact owned firm card."""
    if (profile is _PERSON and not client.operator_save_enabled
            and client.resumed_person_form_bound(client.page.url)):
        _require_owned_preview(client, profile)
    else:
        _require_owned_save(client, profile)
    count, text = _address_rows(client, profile)
    if count != 1:
        raise SroError("SRO address Save row count is uncertain", code=_code(profile, "save_unknown"))
    rendered = " ".join(text.split())
    if not rendered:
        raise SroError("SRO address Save row is empty", code=_code(profile, "save_unknown"))
    if expected_line is not None:
        # A token set cannot distinguish a different house/apartment order.
        line = rendered.removesuffix("Копировать").rstrip().removesuffix("|").rstrip()
        line = line.replace(f"{expected_label}, ", f"{expected_label} ", 1)
        if line != f"{expected_label} {expected_line}":
            raise SroError("SRO address line differs from review", code=_code(profile, "save_unknown"))
    if expected_label is not None:
        stem = _TYPE_STEMS.get(expected_label)
        if stem is None or stem not in rendered.casefold():
            raise SroError("SRO address type missing from saved row", code=_code(profile, "save_unknown"))
    if expected_values is not None:
        rendered_tokens = set(re.findall(r"[\w]+", rendered.casefold()))
        for value in expected_values.values():
            tokens = [token for token in re.findall(r"[\w]+", value.casefold())
                      if token not in _GENERIC_ADDRESS_WORDS]
            if tokens and not all(token in rendered_tokens for token in tokens):
                raise SroError("SRO address value missing from saved row", code=_code(profile, "save_unknown"))
    return {"row_count": "1", "row_sha256": hashlib.sha256(rendered.encode()).hexdigest()}


def verify_saved_address(client, receipt: dict[str, str], *,
                         profile: _AddressProfile = _FIRM) -> None:
    """After top-level Save and fresh GET, require the same displayed child row."""
    if (not isinstance(receipt, dict) or set(receipt) != {"row_count", "row_sha256"}
            or receipt["row_count"] != "1"
            or not isinstance(receipt["row_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["row_sha256"])):
        raise SroError("SRO address receipt is invalid", code=_code(profile, "save_unknown"))
    if read_saved_address_receipt(client, profile=profile) != receipt:
        raise SroError("SRO address changed after Save", code=_code(profile, "save_unknown"))


def save_address(client, raw: str, address_kind: str, *,
                 profile: _AddressProfile = _FIRM,
                 before_save: Callable[[], None] | None = None,
                 on_contacts: Callable[[bytes], None] | None = None) -> dict[str, str]:
    """Use the employee's one-shot decision to persist one nested address."""
    label = _address_label(raw, address_kind, profile)
    _require_owned_save(client, profile)
    if _address_rows(client, profile)[0] != 0:
        raise SroError("Owned SRO card already has an address", code=_code(profile, "drift"))
    getattr(client, f"arm_operator_{profile.kind}_address_add")()
    client.el(profile.add).click()
    client.el(profile.type_select).wait_for(state="visible", timeout=client.cfg.timeout_ms)
    client.settle()
    nested_save_started = False
    try:
        _require_owned_save(client, profile)
        values = _fill_editor(client, raw, label, profile)
        _require_owned_save(client, profile)
        if before_save is not None:
            before_save()
        nested_save_started = True
        getattr(client, f"click_operator_{profile.kind}_address_save")()
        if profile is _PERSON:
            try:
                client.el(profile.type_select).wait_for(state="hidden", timeout=client.cfg.timeout_ms)
            except PWTimeout:
                raise SroError("Person address editor stayed open", code="person_address_save_unknown") from None
    finally:
        if not nested_save_started:
            _require_owned_save(client, profile)
            getattr(client, f"arm_operator_{profile.kind}_address_cancel")()
            client.el(profile.cancel).click()
            client.settle()
    if profile is _PERSON and on_contacts is not None:
        _require_owned_save(client, profile)
        if not client.resumed_person_form_bound(client.page.url):
            raise SroError("Person address form changed", code="person_address_unbound")
        if not client.el(profile.add).is_visible():
            client.el(profile.contacts_tab).click()
        client.el(profile.add).wait_for(state="visible", timeout=client.cfg.timeout_ms)
        on_contacts(_visible_contacts_card(client).screenshot(timeout=client.cfg.timeout_ms))
    return read_saved_address_receipt(
        client, expected_label=label,
        expected_line=values[profile.country] if profile is _PERSON else None,
        expected_values=None if profile is _PERSON else values, profile=profile,
    )


def preview_person_address(client, raw: str, address_kind: str, *,
                           native_crop: bool = False) -> tuple[dict[str, str], str]:
    return preview_address(client, raw, address_kind, profile=_PERSON, native_crop=native_crop)


def observed_person_address(client, raw: str, address_kind: str) -> dict[str, str] | None:
    """Read an uncertain write without authorizing a retry or attributing it to Office."""
    if not client.resumed_person_form_bound(client.page.url):
        raise SroError("Person address is not bound to this continuation", code="person_address_unbound")
    if read_address_baseline(client, profile=_PERSON) == 0:
        return None
    return read_saved_address_receipt(
        client, profile=_PERSON, expected_label=_address_label(raw, address_kind, _PERSON),
        expected_line=" ".join(raw.split()),
    )


def person_contacts_crop(client, receipt: dict[str, str]):
    """Keep the active Contacts tab and the full contact block in the native crop."""
    verify_saved_address(client, receipt, profile=_PERSON)
    return _visible_contacts_card(client)


def _visible_contacts_card(client):
    client.el(_PERSON.type_select).wait_for(state="hidden", timeout=client.cfg.timeout_ms)
    client.el(_PERSON.contacts_tab).wait_for(state="visible", timeout=client.cfg.timeout_ms)
    client.el("person_contact_comment").wait_for(state="visible", timeout=client.cfg.timeout_ms)
    tabs = client.el("person_tabs")
    tabs.wait_for(state="visible", timeout=client.cfg.timeout_ms)
    # Prefer the card with its heading and footer. Never widen to the whole page.
    card = tabs.locator(
        "xpath=ancestor::div[.//h1 or .//h2][not(.//nav or .//header or .//form)][1]"
    ).filter(has=client.el("close_button"))
    return card if card.count() else tabs


def saved_person_address_shot(client, receipt: dict[str, str], *, observed: bool = False) -> str:
    name = "person_address_observed" if observed else "person_address_saved"
    return str(client.shot(name, element=person_contacts_crop(client, receipt)))


def person_address_review_shot(client, raw: str, address_kind: str) -> str:
    """Render the prepared address fields offline before opening the vendor editor."""
    _require_owned_preview(client, _PERSON)
    label = _address_label(raw, address_kind, _PERSON)
    values = address_field_values(raw, profile=_PERSON)
    fields = (*_PERSON.fields.values(), _PERSON.country, _PERSON.box)
    panel = client.el("person_address_panel")
    html = panel.evaluate(
        """(panel, {type, label, fields}) => {
            const copy = panel.cloneNode(true);
            const select = copy.querySelector(type);
            if (!select) return null;
            if (!(select instanceof HTMLSelectElement)) return '';
            if (!select.options.length) return null;
            const choices = [...select.options].filter(option =>
                option.textContent.trim().toLowerCase() === label.toLowerCase());
            const selected = choices.length === 1 ? choices[0]
                : choices.find(option => option.selected);
            if (!selected) return '';
            for (const option of select.options) option.toggleAttribute('selected', option === selected);
            const controls = new Set([select]);
            let missing = false;
            for (const [selector, value] of fields) {
                const field = copy.querySelector(selector);
                if (!field) {
                    missing = true;
                    continue;
                }
                if (!(field instanceof HTMLInputElement) || field.type !== 'text'
                    || (field.maxLength >= 0 && value.length > field.maxLength)) return '';
                field.setAttribute('value', value);
                controls.add(field);
                if (field.size < value.length) {
                    // Long unsplit addresses must be readable in the still image.
                    const multiline = document.createElement('textarea');
                    multiline.textContent = value;
                    multiline.setAttribute('aria-label', field.getAttribute('aria-label') || '');
                    multiline.id = field.id;
                    field.replaceWith(multiline);
                    controls.add(multiline);
                }
            }
            if (missing) return null;
            const layout = new Set(['DIV', 'TABLE', 'TBODY', 'THEAD', 'TFOOT', 'TR', 'TD', 'TH',
                'COL', 'COLGROUP', 'SPAN', 'LABEL', 'FIELDSET', 'LEGEND', 'P', 'BR', 'B', 'STRONG',
                'INPUT', 'SELECT', 'OPTION', 'OPTGROUP', 'TEXTAREA']);
            const attributes = new Set(['id', 'for', 'type', 'value', 'selected', 'label',
                'colspan', 'rowspan', 'span', 'aria-label']);
            for (const node of copy.querySelectorAll('*')) {
                if (!layout.has(node.tagName)
                    || (node.matches('input,select,textarea') && !controls.has(node))) {
                    node.remove();
                    continue;
                }
                for (const attr of node.getAttributeNames()) {
                    if (!attributes.has(attr)) node.removeAttribute(attr);
                }
                if (controls.has(node)) {
                    if (node === select) node.disabled = true;
                    else node.readOnly = true;
                }
            }
            if ([...copy.querySelectorAll('input,select,textarea')].length !== fields.length + 1) return null;
            return copy.innerHTML;
        }""",
        {
            "type": client.sel(_PERSON.type_select), "label": label,
            "fields": [[client.sel(key), values.get(key, "")] for key in fields],
        },
        timeout=client.cfg.timeout_ms,
    ) if panel.count() else None
    if html == "":
        raise SroError("SRO address review editor is unavailable", code="person_address_review_unavailable")
    if html is None:
        rows = [("Тип адреса", label)]
        rows.extend((title, values.get(key, "")) for key, title in _PERSON_ADDRESS_REVIEW_LABELS.items())
        html = '<h1>Адрес для переноса в СРОАрбитр</h1><table class="transfer">' + "".join(
            f'<tr><th scope="row">{escape(title)}</th><td>{escape(value or "—")}</td></tr>'
            for title, value in rows
        ) + "</table>"
    page = client.page.context.browser.new_page(
        offline=True, java_script_enabled=False, service_workers="block",
        viewport={"width": 840, "height": 700},
    )
    try:
        page.set_content("""<!doctype html><meta charset="utf-8">
            <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; form-action 'none'">
            <style>
                body { margin: 0; font: 16px system-ui, sans-serif; color: #141414; }
                main { box-sizing: border-box; width: min(100%, 760px); padding: 14px; background: white; }
                table { width: 100%; }
                td { padding: 3px; }
                h1 { margin: 0 0 10px; font-size: 19px; }
                .transfer { border-collapse: collapse; table-layout: fixed; }
                .transfer th, .transfer td { border-bottom: 1px solid #e0e0e0; padding: 5px 8px; text-align: left; }
                .transfer th { width: 34%; font-weight: 500; vertical-align: top; }
                .transfer td { overflow-wrap: anywhere; }
                input, select, textarea { box-sizing: border-box; width: 100%; min-width: 0;
                    color: inherit; background: white; font: inherit; opacity: 1; }
                textarea { field-sizing: content; overflow-wrap: anywhere; min-height: 2em; }
            </style><main>""" + html + "</main>")
        return str(client.shot("person_address_review", element=page.locator("main")))
    finally:
        page.close()


def verify_person_no_address_change(client, baseline: int) -> None:
    verify_no_address_change(client, baseline, profile=_PERSON)


def verify_person_address_blank(client) -> None:
    verify_owned_address_blank(client, profile=_PERSON)


def save_person_address(client, raw: str, address_kind: str, *,
                        before_save: Callable[[], None] | None = None,
                        on_contacts: Callable[[bytes], None] | None = None) -> dict[str, str]:
    return save_address(client, raw, address_kind, profile=_PERSON, before_save=before_save,
                        on_contacts=on_contacts)


def verify_saved_person_address(client, receipt: dict[str, str]) -> None:
    verify_saved_address(client, receipt, profile=_PERSON)
