"""Браузерная сессия платформы: вход, ожидание постбэков, доступ к элементам.

Клиент ничего не знает о конкретных карточках: он умеет открыть страницу,
найти элемент по ключу селектора, заполнить его и нажать «Сохранить».
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from urllib.parse import parse_qs, urlsplit
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

from playwright.sync_api import Error as BrowserError, Locator, Page, TimeoutError as PWTimeout, sync_playwright

from ..config import Config
from .errors import SroError
from .pages import COMMON_SELECTORS
from .webforms import form_fields

logger = logging.getLogger(__name__)

# Поднимается от поля вверх по родителям и берёт ближайшую кнопку «Сохранить».
# Так кнопка модалки не путается с кнопкой карточки, которая видна позади неё.
_MARK_NEAREST_SAVE = """(selector) => {
    const anchor = document.querySelector(selector);
    if (!anchor) return false;
    const isSave = (el) => {
        const text = (el.innerText || el.value || '').trim();
        return /^Сохранить/.test(text) && el.getBoundingClientRect().width > 0;
    };
    for (let node = anchor; node && node !== document.body; node = node.parentElement) {
        const found = Array.from(
            node.querySelectorAll('a, button, input[type=submit], input[type=button]')
        ).find(isSave);
        if (found) {
            document.querySelectorAll('[data-robot-save]')
                .forEach(e => e.removeAttribute('data-robot-save'));
            found.setAttribute('data-robot-save', '1');
            return true;
        }
    }
    return false;
}"""


MANUAL_LOGIN_TIMEOUT_S = 180
PERSON_GUID_QUERY = re.compile(r"id=[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
PERSON_SAVE_TARGET = "ctl00$pContent$BtnItemPersonOk"
PERSON_SAVE_SELECTOR = "#ctl00_pContent_BtnItemPersonOk"
FIRM_ADD_TARGET = "ctl00$pContent$BtnAddPerson"
FIRM_SAVE_TARGET = "ctl00$pContent$BtnItemFirmOk"
FIRM_SAVE_SELECTOR = "#ctl00_pContent_BtnItemFirmOk"
FIRM_ADDRESS_ADD_TARGET = "ctl00$pContent$TabContainer1$TabPanel6$ctrl_contact1$btnAddAddress"
FIRM_ADDRESS_CANCEL_TARGET = "ctl00$pContent$TabContainer1$TabPanel6$ctrl_contact1$BtnItemAddressCancel"
FIRM_ADDRESS_SAVE_TARGET = "ctl00$pContent$TabContainer1$TabPanel6$ctrl_contact1$BtnItemAddressOk"
FIRM_ADDRESS_SAVE_SELECTOR = "#ctl00_pContent_TabContainer1_TabPanel6_ctrl_contact1_BtnItemAddressOk"
PERSON_ADDRESS_ADD_TARGET = "ctl00$pContent$TabContainer1$TabPanel5$ctrl_contact1$btnAddAddress"
PERSON_ADDRESS_CANCEL_TARGET = "ctl00$pContent$TabContainer1$TabPanel5$ctrl_contact1$BtnItemAddressCancel"
PERSON_ADDRESS_SAVE_TARGET = "ctl00$pContent$TabContainer1$TabPanel5$ctrl_contact1$BtnItemAddressOk"
PERSON_ADDRESS_SAVE_SELECTOR = "#ctl00_pContent_TabContainer1_TabPanel5_ctrl_contact1_BtnItemAddressOk"
# Read-only reconciliation on 2026-11-05 confirmed firm Add persists a blank
# GUID even after Close. The owner authorized technical drafts; exact owned-GUID
# Add/Cancel/Close preview was qualified. Operator Save remains a separate
# one-shot, read-back checked action and has not been exercised on real SRO.
FIRM_PREVIEW_QUALIFIED = True
# Person nested address controls are source-mapped but their live Add/Cancel
# effect has not yet been reconciled by exact-GUID readback.
PERSON_ADDRESS_PREVIEW_QUALIFIED = False


def _is_login_post(path: str, values: dict) -> bool:
    """True only for the ordinary SRO login postback, not later registry actions."""
    normalized = path.casefold()
    if not (normalized.endswith("/default.aspx") or normalized.endswith("/access/loginform.aspx")):
        return False
    event_targets = values.get("__EVENTTARGET", [])
    if len(event_targets) > 1:
        return False
    event_target = event_targets[0].strip().casefold() if event_targets else ""
    if event_target and event_target.rsplit("$", 1)[-1] != "loginbutton":
        return False
    button_fields = [
        name for name in values if name.casefold().rsplit("$", 1)[-1] == "loginbutton"
    ]
    return bool(event_target or len(button_fields) == 1)


class CardSaveResponseLost(SroError):
    """A consumed top-level Save may proceed only to exact card verification."""


_TRANSIENT_STATUS = {408, 500, 502, 503, 504}


def check_search_transport(response, list_url, *, method="POST"):
    """Only the exact registry Search can report a retryable gateway failure."""
    if (response and response.status in _TRANSIENT_STATUS and response.request.method == method
            and response.url == list_url and not response.headers.get("retry-after")):
        raise SroError("Реестр временно не ответил на поиск.", code="search_interrupted")


def interrupted_navigation(exc):
    return isinstance(exc, PWTimeout) or (isinstance(exc, BrowserError) and any(code in str(exc) for code in (
        "net::ERR_CONNECTION_RESET", "net::ERR_TIMED_OUT", "net::ERR_CONNECTION_CLOSED",
    )))


class SroClient:
    _block_service_workers = False
    # Sticky within this client. A later empty search cannot erase a hit.
    registry_match_seen = False

    def __init__(
        self,
        cfg: Optional[Config] = None,
        dry_run: bool = True,
        allow_registry_mutations: bool = False,
        prepare_only: bool = False,
        session_state: bytes | None = None,
        operator_save_enabled: bool = False,
        owned_add_required: bool = False,
    ):
        self.cfg = cfg or Config.load()
        self.dry_run = dry_run
        self.allow_registry_mutations = allow_registry_mutations
        # Guarded mode permits scoped Add/Close. Firm Add persists a technical
        # blank draft; a separate operator decision is required for Save.
        self.prepare_only = prepare_only
        if operator_save_enabled and not prepare_only:
            raise SroError("Operator Save requires guarded preview mode")
        self.operator_save_enabled = operator_save_enabled
        self.owned_add_required = owned_add_required
        if owned_add_required and not prepare_only:
            raise SroError("Owned Add requires guarded preview mode")
        self._operator_save_url: str | None = None
        self._operator_save_used = False
        self._save_transport_lost = False
        self._readback_interrupted = False
        self._operator_save_request_pending = False
        self._operator_save_request = None
        self._operator_person_redirect_url: str | None = None
        self._operator_save_target: str | None = None
        self._new_person_form_url: str | None = None
        self._new_firm_form_url: str | None = None
        self._owned_person_form_url: str | None = None
        self._owned_person_preview_url: str | None = None
        self._resumed_person_form_url: str | None = None
        self._resumed_person_address_save_state = ""
        self._owned_firm_form_url: str | None = None
        self._owned_firm_preview_url: str | None = None
        self._firm_add_pending = False
        self._firm_add_used = False
        self._person_add_pending = False
        self._person_add_used = False
        self._firm_address_add_pending = False
        self._firm_address_add_used = False
        self._firm_address_cancel_pending = False
        self._firm_address_cancel_used = False
        self._firm_address_save_pending = False
        self._firm_address_save_used = False
        self._firm_address_save_click_used = False
        self._firm_address_save_request = None
        self._person_address_add_pending = False
        self._person_address_add_used = False
        self._person_address_cancel_pending = False
        self._person_address_cancel_used = False
        self._person_address_save_pending = False
        self._person_address_save_used = False
        self._person_address_save_click_used = False
        self._person_address_save_request = None
        self._live_person_address_preview_url: str | None = None
        self._live_person_address_preview_state = ""
        self.session_state = session_state
        self._pw = None
        self._browser = None
        self._ctx = None
        self.page: Optional[Page] = None
        self._shot_counter = 0
        self._shot_session = uuid.uuid4().hex
        self._selectors: dict[str, str] = dict(COMMON_SELECTORS)
        self.manual_login_timeout_s = MANUAL_LOGIN_TIMEOUT_S

    # --- жизненный цикл -----------------------------------------------------

    def __enter__(self) -> "SroClient":
        self._pw = sync_playwright().start()
        if self.session_state is not None:
            try:
                state = json.loads(self.session_state)
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
                self._pw.stop()
                self._pw = None
                raise SroError("Внешняя сессия СРО повреждена; войдите снова.") from exc
            self._browser = self._pw.chromium.launch(
                headless=True, slow_mo=0
            )
            self._ctx = self._browser.new_context(
                storage_state=state,
                viewport={"width": 1600, "height": 950},
                locale="ru-RU",
                service_workers="block" if self._block_service_workers or self.prepare_only else "allow",
            )
        else:
            if self.prepare_only:
                self._pw.stop()
                self._pw = None
                raise SroError("Для подготовки формы нужна связанная сессия сотрудника СРО.")
            # Legacy operator CLI only. Web jobs use per-login server-side state.
            self._ctx = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self.cfg.profile_dir),
                headless=self.cfg.headless,
                slow_mo=self.cfg.slow_mo,
                viewport={"width": 1600, "height": 950},
                locale="ru-RU",
            )
        self._ctx.set_default_timeout(self.cfg.timeout_ms)
        if self.prepare_only:
            self._ctx.route("**/*", self._guard_prepare_only_request)
        self.page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        return self

    def _guard_prepare_only_request(self, route) -> None:
        """Allow preview requests and at most one exact operator-approved Save."""
        request = route.request
        base = urlsplit(self.cfg.base_url)
        target = urlsplit(request.url)
        method = request.method.upper()
        if method in {"GET", "HEAD", "OPTIONS"}:
            if (method == "GET" and self._operator_save_target == PERSON_SAVE_TARGET
                    and self._operator_save_used and request.is_navigation_request()):
                self._deliver_person_readback(route)
                return
            # The assignment-list Add link points at assignment_card.aspx
            # without a record identifier. Its GET semantics are unverified,
            # so fail closed even though ordinary read-only GETs are allowed.
            assignment_query = parse_qs(target.query, keep_blank_values=True)
            if target.path.casefold().endswith("/register/assignment_card.aspx") and not (
                len(assignment_query.get("id", [])) == 1 and assignment_query["id"][0].strip()
            ):
                route.abort("blockedbyclient")
                return
            route.continue_()
            return
        if method != "POST" or (target.scheme, target.netloc) != (base.scheme, base.netloc):
            route.abort("blockedbyclient")
            return
        path = target.path.casefold()
        content_type = getattr(request, "headers", {}).get("content-type", "")
        multipart = isinstance(content_type, str) and content_type.partition(";")[0].strip().lower() == "multipart/form-data"
        multipart_person = multipart and path == "/register/person_card.aspx"
        multipart_firm = multipart and path in {"/register/firm_card.aspx", "/register/firm_list.aspx"}
        if multipart_person or multipart_firm:
            if multipart_firm and path == "/register/firm_card.aspx" and request.url not in {
                self._new_firm_form_url, self._owned_firm_form_url, self._owned_firm_preview_url,
            }:
                route.abort("blockedbyclient")
                return
            if multipart_person and request.url not in {
                self._new_person_form_url, self._owned_person_form_url, self._owned_person_preview_url,
                self._live_person_address_preview_url, self._operator_save_url,
            }:
                route.abort("blockedbyclient")
                return
            values = form_fields(content_type, request.post_data_buffer)
        else:
            values = parse_qs(request.post_data or "", keep_blank_values=True)
        event_targets = values.get("__EVENTTARGET", [])
        event_target = event_targets[0] if len(event_targets) == 1 else ""
        if len(event_targets) > 1:
            route.abort("blockedbyclient")
            return
        control_fields = [key for key in values if re.search(r"(?:^|[$_])btn", key, re.I)]
        if (multipart_person or multipart_firm) and (
            len(values.get("__EVENTARGUMENT", [])) > 1
            or any(key.upper() in {"__EVENTTARGET", "__EVENTARGUMENT"}
                   and key not in {"__EVENTTARGET", "__EVENTARGUMENT"} for key in values)
            or any(len(values[key]) != 1 for key in control_fields)
            or (event_target and control_fields)
        ):
            route.abort("blockedbyclient")
            return
        address_save_state = self._resumed_person_address_save_state
        named_address_save = (
            multipart_person and not event_target and control_fields == [PERSON_ADDRESS_SAVE_TARGET]
            and self._person_address_save_pending and self._person_address_save_click_used
            and self._live_person_save_bound()
        )
        if named_address_save:
            event_target = PERSON_ADDRESS_SAVE_TARGET
        if (multipart_firm and not event_target and control_fields == [FIRM_ADDRESS_SAVE_TARGET]
                and self._firm_address_save_pending and self._firm_address_save_click_used):
            event_target = FIRM_ADDRESS_SAVE_TARGET
        if address_save_state in {"preview", "authorized"}:
            address_controls = {PERSON_ADDRESS_ADD_TARGET, PERSON_ADDRESS_CANCEL_TARGET}
            if address_save_state == "authorized":
                address_controls.add(PERSON_ADDRESS_SAVE_TARGET)
            if (request.url != self._owned_person_form_url or event_target not in address_controls
                    or (control_fields and not named_address_save)):
                route.abort("blockedbyclient")
                return
        if self._operator_save_request_pending and request.url == self._operator_save_url:
            save_target = self._operator_save_target
            save_fields = values.get(save_target, []) if save_target else []
            exact_save = (
                (event_target == save_target and not save_fields)
                or (not event_target and len(save_fields) == 1)
            ) and bool(save_target) and all(key == save_target for key in control_fields)
            exact_save = exact_save and not any(values.get("__EVENTARGUMENT", []))
            if (exact_save and request.frame == self.page.main_frame
                    and (save_target != FIRM_SAVE_TARGET or FIRM_PREVIEW_QUALIFIED)):
                # Consume before network: a timeout or uncertain response never
                # grants another request, including an automatic browser retry.
                self._operator_save_request_pending = False
                self._operator_save_request = request
                if save_target == PERSON_SAVE_TARGET:
                    self._deliver_person_save(route)
                else:
                    route.continue_()
                return
        person_address_controls = {PERSON_ADDRESS_ADD_TARGET, PERSON_ADDRESS_CANCEL_TARGET, PERSON_ADDRESS_SAVE_TARGET}
        if (self._live_person_address_preview_url is not None and not self.operator_save_enabled
                and (event_target in person_address_controls or person_address_controls.intersection(control_fields))):
            self._deliver_live_person_address_preview(route, event_target, values, control_fields)
            return
        if (self._live_person_address_preview_state in ("add_requested", "cancel_requested")
                and path == "/register/person_card.aspx"):
            logger.warning("Live person address preview received an unexpected control")
        allowed = (
            _is_login_post(path, values)
        ) or (
            path.endswith("/register/person_list.aspx")
            and event_target == "ctl00$pContent$ctrl_search$BtnSearch"
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path.endswith("/register/person_list.aspx")
            and event_target == "ctl00$pContent$BtnAddPerson"
            and (not self.owned_add_required or (
                path == "/register/person_list.aspx"
                and not target.query
                and request.frame == self.page.main_frame
                and not any(values.get("__EVENTARGUMENT", []))
                and self._person_add_pending and not self._person_add_used
            ))
        ) or (
            path.endswith("/register/person_card.aspx")
            and event_target == "ctl00$pContent$BtnItemPersonCancel"
            and (not self.owned_add_required or (
                path == "/register/person_card.aspx"
                and request.url in {self._new_person_form_url, self._owned_person_preview_url}
                and request.frame == self.page.main_frame
                and not any(values.get("__EVENTARGUMENT", []))
            ))
        ) or (
            path == "/register/person_card.aspx"
            and (request.url in {self._new_person_form_url, self._owned_person_preview_url}
                 or request.url == self._owned_person_form_url)
            and request.frame == self.page.main_frame
            and self._person_address_authorized() and self.owned_add_required
            and self._person_address_add_pending and not self._person_address_add_used
            and event_target == PERSON_ADDRESS_ADD_TARGET
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path == "/register/person_card.aspx"
            and (request.url in {self._new_person_form_url, self._owned_person_preview_url}
                 or (request.url == self._owned_person_form_url and self.operator_save_enabled
                     and not self._person_address_save_click_used))
            and request.frame == self.page.main_frame
            and self._person_address_authorized() and self.owned_add_required
            and self._person_address_cancel_pending and not self._person_address_cancel_used
            and event_target == PERSON_ADDRESS_CANCEL_TARGET
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path == "/register/person_card.aspx"
            and request.url == self._owned_person_form_url
            and request.frame == self.page.main_frame
            and self._person_address_authorized() and self.owned_add_required
            and self.operator_save_enabled
            and self._person_address_save_pending and not self._person_address_save_used
            and event_target == PERSON_ADDRESS_SAVE_TARGET
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path == "/register/firm_list.aspx"
            and not target.query
            and request.frame == self.page.main_frame
            and event_target == "ctl00$pContent$ctrl_search$BtnSearch"
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path == "/register/firm_list.aspx"
            and not target.query
            and request.frame == self.page.main_frame
            and FIRM_PREVIEW_QUALIFIED
            and self.owned_add_required
            and self._firm_add_pending
            and not self._firm_add_used
            and self._new_firm_form_url is None
            and event_target == FIRM_ADD_TARGET
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path == "/register/firm_card.aspx"
            and request.url in {self._new_firm_form_url, self._owned_firm_preview_url}
            and request.frame == self.page.main_frame
            and event_target == "ctl00$pContent$BtnItemFirmCancel"
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path == "/register/firm_card.aspx"
            and (request.url in {self._new_firm_form_url, self._owned_firm_preview_url}
                 or request.url == self._owned_firm_form_url)
            and request.frame == self.page.main_frame
            and FIRM_PREVIEW_QUALIFIED and self.owned_add_required
            and self._firm_address_add_pending and not self._firm_address_add_used
            and event_target == FIRM_ADDRESS_ADD_TARGET
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path == "/register/firm_card.aspx"
            and (request.url in {self._new_firm_form_url, self._owned_firm_preview_url}
                 or (request.url == self._owned_firm_form_url and self.operator_save_enabled
                     and not self._firm_address_save_click_used))
            and request.frame == self.page.main_frame
            and FIRM_PREVIEW_QUALIFIED and self.owned_add_required
            and self._firm_address_cancel_pending and not self._firm_address_cancel_used
            and event_target == FIRM_ADDRESS_CANCEL_TARGET
            and not any(values.get("__EVENTARGUMENT", []))
        ) or (
            path == "/register/firm_card.aspx"
            and request.url == self._owned_firm_form_url
            and request.frame == self.page.main_frame
            and FIRM_PREVIEW_QUALIFIED and self.owned_add_required
            and self.operator_save_enabled
            and self._firm_address_save_pending and not self._firm_address_save_used
            and event_target == FIRM_ADDRESS_SAVE_TARGET
            and not any(values.get("__EVENTARGUMENT", []))
        )
        if allowed and all(key == event_target for key in control_fields):
            if path.endswith("/register/person_list.aspx") and event_target == "ctl00$pContent$BtnAddPerson" and self._person_add_pending:
                self._person_add_pending = False
                self._person_add_used = True
            if path == "/register/person_card.aspx" and event_target == PERSON_ADDRESS_ADD_TARGET:
                self._person_address_add_pending = False
                self._person_address_add_used = True
            if path == "/register/person_card.aspx" and event_target == PERSON_ADDRESS_CANCEL_TARGET:
                self._person_address_cancel_pending = False
                self._person_address_cancel_used = True
            if path == "/register/person_card.aspx" and event_target == PERSON_ADDRESS_SAVE_TARGET:
                self._person_address_save_pending = False
                self._person_address_save_used = True
                if not self._live_person_save_bound():
                    self._person_address_save_request = request
            if (self._live_person_save_bound() and path == "/register/person_card.aspx"
                    and event_target in {PERSON_ADDRESS_ADD_TARGET, PERSON_ADDRESS_SAVE_TARGET, PERSON_ADDRESS_CANCEL_TARGET}):
                try:
                    response = route.fetch(max_redirects=0, max_retries=0, timeout=15_000)
                except BrowserError:
                    route.abort("blockedbyclient")
                    return
                if event_target == PERSON_ADDRESS_SAVE_TARGET:
                    logger.info("Nested person address response status=%d", response.status)
                if 200 <= response.status < 300:
                    if event_target == PERSON_ADDRESS_SAVE_TARGET:
                        self._person_address_save_request = request
                    route.fulfill(response=response)
                else:
                    route.abort("blockedbyclient")
                return
            if path == "/register/firm_list.aspx" and event_target == FIRM_ADD_TARGET:
                # Burn the committed Add claim before network. An uncertain
                # response cannot cause another technical record on retry.
                self._firm_add_pending = False
                self._firm_add_used = True
            if path == "/register/firm_card.aspx" and event_target == FIRM_ADDRESS_ADD_TARGET:
                self._firm_address_add_pending = False
                self._firm_address_add_used = True
            if path == "/register/firm_card.aspx" and event_target == FIRM_ADDRESS_CANCEL_TARGET:
                self._firm_address_cancel_pending = False
                self._firm_address_cancel_used = True
            if path == "/register/firm_card.aspx" and event_target == FIRM_ADDRESS_SAVE_TARGET:
                self._firm_address_save_pending = False
                self._firm_address_save_used = True
                self._firm_address_save_request = request
            route.continue_()
            return
        route.abort("blockedbyclient")

    def _deliver_live_person_address_preview(self, route, event_target, values, control_fields) -> None:
        """Consume the exact Add or Cancel before sending one unredirected preview post."""
        state = self._live_person_address_preview_state
        if state == "add_requested":
            control, after = PERSON_ADDRESS_ADD_TARGET, "opened"
        elif state == "cancel_requested":
            control, after = PERSON_ADDRESS_CANCEL_TARGET, "cancelled"
        else:
            logger.warning("Live person address preview blocked: action is not pending")
            route.abort("blockedbyclient")
            return
        submit_fields = values.get(control, [])
        if route.request.url != self._live_person_address_preview_url:
            sent = urlsplit(route.request.url)
            bound = urlsplit(self._live_person_address_preview_url)
            logger.warning(
                "Live person address preview blocked: stage=%s URL mismatch, same_origin=%s "
                "same_path=%s query_present=%s query_matches=%s",
                state, (sent.scheme, sent.netloc) == (bound.scheme, bound.netloc),
                sent.path.casefold() == bound.path.casefold(), bool(sent.query), sent.query == bound.query,
            )
            route.abort("blockedbyclient")
            return
        try:
            main_frame = route.request.frame == self.page.main_frame
        except BrowserError:
            logger.warning("Live person address preview blocked: stage=%s frame unavailable", state)
            route.abort("blockedbyclient")
            return
        bound_preview = self._live_person_address_preview_bound()
        empty_argument = not any(values.get("__EVENTARGUMENT", []))
        exact_controls = all(key == control for key in control_fields)
        exact_target = ((event_target == control and not submit_fields)
                        or (not event_target and len(submit_fields) == 1))
        if not (main_frame and bound_preview and empty_argument and exact_controls and exact_target):
            logger.warning(
                "Live person address preview blocked: stage=%s main_frame=%s bound=%s "
                "empty_argument=%s exact_controls=%s exact_target=%s",
                state, main_frame, bound_preview, empty_argument, exact_controls, exact_target,
            )
            route.abort("blockedbyclient")
            return
        self._live_person_address_preview_state = "sent"
        try:
            response = route.fetch(max_redirects=0, max_retries=0, timeout=15_000)
        except BrowserError:
            logger.warning("Live person address preview upstream request failed: stage=%s", state)
            route.abort("blockedbyclient")
            return
        if not 200 <= response.status < 300:
            location = response.headers.get("location")
            same_form = isinstance(location, str) and bool(location) and (
                urljoin(route.request.url, location) == self._live_person_address_preview_url
            )
            logger.warning("Live person address preview upstream response rejected: stage=%s status=%s "
                           "redirect_matches_form=%s", state, response.status, same_form)
            route.abort("blockedbyclient")
            return
        route.fulfill(response=response)
        self._live_person_address_preview_state = after

    def _deliver_person_save(self, route) -> None:
        try:
            response = route.fetch(max_redirects=0, max_retries=0, timeout=15_000)
        except BrowserError:
            self._save_transport_lost = True
            logger.warning("Person Save transport failed after one guarded request")
            route.abort("blockedbyclient")
            return
        logger.info("Person Save upstream status=%d", response.status)
        self._save_transport_lost = response.status in _TRANSIENT_STATUS
        if response.status in {302, 303}:
            original = urlsplit(route.request.url)
            location = response.headers.get("location", "")
            target = urlsplit(urljoin(route.request.url, location))
            same_site = (target.scheme, target.netloc) == (original.scheme, original.netloc)
            same_card = target == original and bool(original.query)
            new_card = not original.query and target.path == original.path and bool(
                PERSON_GUID_QUERY.fullmatch(target.query)
            )
            registry = bool(original.query) and target.path.casefold() == "/register/person_list.aspx" and not target.query
            if not (location and same_site and not target.fragment and (same_card or new_card or registry)):
                logger.warning("Person Save redirect rejected")
                route.abort("blockedbyclient")
                return
            # The browser must not follow the redirect chain outside the guard.
            self._operator_person_redirect_url = target.geturl()
            route.fulfill(status=204)
            return
        elif not 200 <= response.status < 300:
            route.abort("blockedbyclient")
            return
        route.fulfill(response=response)

    def _deliver_person_readback(self, route) -> None:
        request = route.request
        original = self._operator_save_url or ""
        bound_card = request.url == original and bool(urlsplit(original).query)
        if request.frame != self.page.main_frame or not (bound_card or request.url == self._operator_person_redirect_url):
            route.abort("blockedbyclient")
            return
        try:
            response = route.fetch(max_redirects=0, max_retries=0, timeout=15_000)
        except BrowserError:
            self._readback_interrupted = True
            route.abort("blockedbyclient")
            return
        if response.status != 200:
            self._readback_interrupted = response.status in _TRANSIENT_STATUS and not response.headers.get("retry-after")
            route.abort("blockedbyclient")
            return
        route.fulfill(response=response)

    def __exit__(self, *exc) -> None:
        try:
            if self._ctx:
                self._ctx.close()
        finally:
            try:
                if self._browser:
                    self._browser.close()
            finally:
                try:
                    if self._pw:
                        self._pw.stop()
                finally:
                    self._operator_save_url = None
                    self._operator_save_request_pending = False
                    self._operator_save_request = None
                    self._operator_person_redirect_url = None
                    self._operator_save_target = None
                    self._new_person_form_url = None
                    self._new_firm_form_url = None
                    self._owned_person_form_url = None
                    self._owned_person_preview_url = None
                    self._resumed_person_form_url = None
                    self._resumed_person_address_save_state = ""
                    self._owned_firm_form_url = None
                    self._owned_firm_preview_url = None
                    self._firm_add_pending = False
                    self._firm_add_used = False
                    self._person_add_pending = False
                    self._person_add_used = False
                    self._firm_address_add_pending = False
                    self._firm_address_add_used = False
                    self._firm_address_cancel_pending = False
                    self._firm_address_cancel_used = False
                    self._firm_address_save_pending = False
                    self._firm_address_save_used = False
                    self._firm_address_save_click_used = False
                    self._firm_address_save_request = None
                    self._person_address_add_pending = False
                    self._person_address_add_used = False
                    self._person_address_cancel_pending = False
                    self._person_address_cancel_used = False
                    self._person_address_save_pending = False
                    self._person_address_save_used = False
                    self._person_address_save_click_used = False
                    self._person_address_save_request = None
                    self._live_person_address_preview_url = None
                    self._live_person_address_preview_state = ""
                    self.session_state = None
                    self.page = None
                    self._ctx = None
                    self._browser = None
                    self._pw = None

    def shot(self, name: str, *, element: Locator | None = None, captured: bytes | None = None) -> Path:
        if not re.fullmatch(r"[a-z0-9_]{1,32}", name):
            raise SroError("Invalid screenshot label")
        screenshot = captured if captured is not None else (
            self.page.screenshot(full_page=True) if element is None
            else element.screenshot(timeout=self.cfg.timeout_ms)
        )
        self._shot_counter += 1
        path = self.cfg.out_dir / f"{self._shot_session}_{self._shot_counter:02d}_{name}.png"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as artifact:
                descriptor = -1
                artifact.write(screenshot)
                artifact.flush()
                os.fsync(artifact.fileno())
            if hasattr(os, "O_DIRECTORY"):
                directory_fd = os.open(
                    self.cfg.out_dir,
                    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                )
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        return path

    def settle(self, pause: float = 0.4) -> None:
        """Пауза после постбэка: WebForms перерисовывает часть страницы."""
        try:
            self.page.wait_for_load_state("networkidle", timeout=15000)
        except PWTimeout:
            pass
        time.sleep(pause)

    # --- доступ к элементам -------------------------------------------------

    def register_selectors(self, extra: dict[str, str]) -> None:
        """Сценарий добавляет селекторы своих страниц. config.yaml всё равно главнее."""
        self._selectors.update(extra)

    def known(self, key: str) -> bool:
        return bool(self.cfg.selectors.get(key) or self._selectors.get(key))

    def sel(self, key: str) -> str:
        selector = self.cfg.selectors.get(key) or self._selectors.get(key)
        if not selector:
            raise SroError(f"Не задан селектор «{key}»")
        return selector

    def el(self, key: str) -> Locator:
        return self.page.locator(self.sel(key)).first

    def fill(self, key: str, value: str) -> bool:
        if not value:
            return False
        field = self.el(key)
        field.wait_for(state="visible", timeout=self.cfg.timeout_ms)
        field.scroll_into_view_if_needed()
        field.fill(value)
        return True

    def select_by_text(self, key: str, text: str) -> None:
        """Выбор пункта списка: сначала точным совпадением, потом по вхождению."""
        select = self.el(key)
        select.wait_for(state="visible", timeout=self.cfg.timeout_ms)
        try:
            select.select_option(label=text)
            return
        except Exception:
            pass

        options = select.locator("option")
        for i in range(options.count()):
            option_text = (options.nth(i).inner_text() or "").strip()
            if text.lower() in option_text.lower():
                select.select_option(index=i)
                return
        raise SroError(f"В списке «{key}» нет значения «{text}»")

    def click_text(self, text: str, key: str = "", exact: bool = False) -> None:
        if re.match(r"^(?:добавить|сохранить|закрыть)\b", text.strip(), re.I):
            self.require_registry_mutations(text.strip())
        if key and self.known(key):
            self.el(key).click()
        else:
            self.page.get_by_text(text, exact=exact).first.click()
        self.settle()

    # --- вход и навигация ---------------------------------------------------

    def goto(self, path: str) -> None:
        """Переход прямой ссылкой: пункты меню дублируются, клик по ним ненадёжен."""
        url = urljoin(self.cfg.base_url, path)
        if (self._operator_save_used and self._operator_save_request is not None
                and url == self._operator_save_url and urlsplit(url).query):
            self._read_saved_card(url)
        else:
            self.page.goto(url, wait_until="domcontentloaded")
        self.settle()

    def _read_saved_card(self, url: str) -> None:
        # The postback is spent. Only repeat a GET of its exact bound URL.
        for attempt in range(2):
            self._readback_interrupted = False
            try:
                response = self.page.goto(url, wait_until="domcontentloaded")
            except BrowserError as exc:
                if attempt or not (self._readback_interrupted or interrupted_navigation(exc)):
                    raise
            else:
                if not response or response.url != url or response.request.redirected_from is not None:
                    break
                if response.status == 200 and response.request.method == "GET":
                    return
                if attempt or response.status not in _TRANSIENT_STATUS or response.headers.get("retry-after"):
                    break
            time.sleep(0.5)
        raise SroError("Не удалось сверить сохранённую карточку в СРО.")

    def _raise_uncertain_save(self) -> None:
        message = "Результат запроса сохранения СРО неизвестен. Повторная отправка остановлена."
        target = self._operator_save_url
        owned = (self._owned_person_form_url if self._operator_save_target == PERSON_SAVE_TARGET
                 else self._owned_firm_form_url)
        if (self._save_transport_lost and self._operator_save_used and self.owned_add_required
                and target and target == owned and self._operator_save_request is not None
                and self._operator_save_request.url == target
                and PERSON_GUID_QUERY.fullmatch(urlsplit(target).query)
                and not urlsplit(target).query.endswith("00000000-0000-0000-0000-000000000000")):
            raise CardSaveResponseLost(message)
        raise SroError(message)

    def ensure_logged_in(self) -> None:
        # Вызывается каждым шагом сценария, поэтому на уже открытой сессии
        # не перезагружает страницу.
        if self.is_logged_in():
            return

        if self.session_state is not None:
            response = self.page.goto(self.cfg.base_url, wait_until="domcontentloaded")
            self.settle()
            if response and response.status == 200:
                if self.is_logged_in():
                    return
                if self.login_required():
                    raise SroError("Внешняя сессия СРО истекла. Войдите снова.", code="external_session_expired")
            raise SroError("Не удалось проверить сессию СРО.", code="external_session_unavailable")

        self.page.goto(self.cfg.base_url, wait_until="domcontentloaded")
        self.settle()

        if self.is_logged_in():
            return

        if self.cfg.login and self.cfg.password:
            try:
                self.fill("login_input", self.cfg.login)
                self.fill("password_input", self.cfg.password)
                self.el("login_button").click()
                self.settle(1.0)
            except Exception:
                # A changed login form must not close the window. The operator
                # can sign in on the page that is already open.
                pass
            if self.is_logged_in():
                return

        self._wait_for_manual_login()

    def _wait_for_manual_login(self) -> None:
        """Keep the visible SRO window open so the operator can sign in once."""
        deadline = time.monotonic() + self.manual_login_timeout_s
        while time.monotonic() < deadline:
            if self.page.is_closed():
                raise SroError("Окно СРО закрыто до входа.")
            try:
                if self.is_logged_in():
                    return
            except Exception:
                pass
            time.sleep(1)
        raise SroError(
            "Вход в СРО не выполнен. Добавьте логин и пароль в локальный файл настроек "
            "или войдите в открытом окне СРО в течение трёх минут."
        )

    def login_required(self) -> bool:
        """Only a visible sign-in form on the configured origin proves rejection."""
        origin = urlsplit(self.cfg.base_url)
        page = urlsplit(self.page.url)
        return bool(origin.netloc and (page.scheme, page.netloc) == (origin.scheme, origin.netloc)
                    and not self.is_logged_in() and all(self.el(key).is_visible() for key in
                                                       ("login_input", "password_input", "login_button")))

    def is_logged_in(self) -> bool:
        body = self.page.content()
        return "Вы вошли как" in body

    # --- кнопки формы -------------------------------------------------------

    def arm_owned_firm_add(self) -> None:
        """Called only after the task's durable one-shot Add claim commits."""
        if (
            not FIRM_PREVIEW_QUALIFIED or not self.prepare_only
            or not self.owned_add_required
            or self.operator_save_enabled
            or self._firm_add_pending or self._firm_add_used
            or self._new_firm_form_url is not None
        ):
            raise SroError("Owned firm Add claim is invalid")
        self._firm_add_pending = True

    def arm_owned_person_add(self) -> None:
        """Called only after the task's durable one-shot person Add claim."""
        if (
            not self.prepare_only or not self.owned_add_required
            or self.operator_save_enabled
            or self._person_add_pending or self._person_add_used
            or self._new_person_form_url is not None or self._resumed_person_form_url is not None
        ):
            raise SroError("Owned person Add claim is invalid")
        self._person_add_pending = True

    def require_owned_person_add_armed(self) -> None:
        if not self._person_add_pending or self._person_add_used:
            raise SroError("Owned person Add was not armed after task claim")

    def owned_person_add_observed(self) -> bool:
        return self.owned_add_required and self._person_add_used

    def require_owned_firm_add_armed(self) -> None:
        if not self._firm_add_pending or self._firm_add_used:
            raise SroError("Owned firm Add was not armed after task claim")

    def owned_firm_add_observed(self) -> bool:
        return self.owned_add_required and self._firm_add_used and not self._firm_add_pending

    def authorize_new_firm_save(self, form_url: str) -> None:
        """Promote this exact Add only after the durable direct Save decision."""
        from .firm_form import firm_guid_url

        if (not self.owned_firm_add_observed() or self.operator_save_enabled
                or form_url != self._new_firm_form_url or self.page.url != form_url
                or not firm_guid_url(form_url, self.cfg.base_url)
                or self._operator_save_url is not None or self._operator_save_used
                or self._firm_address_add_pending or self._firm_address_add_used):
            raise SroError("The live firm form does not match the authorized Add")
        self.operator_save_enabled = True
        try:
            self.bind_owned_firm_form(form_url)
        except Exception:
            self.operator_save_enabled = False
            raise

    def arm_owned_firm_address_add(self) -> None:
        """Allow one nested address editor open on this owned preview GUID."""
        from .firm_form import firm_record_url

        if (
            not FIRM_PREVIEW_QUALIFIED or not self.prepare_only
            or not self.owned_add_required or self.operator_save_enabled
            or self._firm_address_add_pending or self._firm_address_add_used
            or self.page.url not in {self._new_firm_form_url, self._owned_firm_preview_url}
            or not firm_record_url(self.page.url, self.cfg.base_url)
        ):
            raise SroError("Owned firm address Add is not authorized")
        self._firm_address_add_pending = True

    def arm_owned_person_address_add(self) -> None:
        """Open one nested editor on the owned person preview GUID."""
        if self._live_person_address_preview_url is not None:
            if not self._live_person_address_preview_bound() or self._live_person_address_preview_state != "bound":
                raise SroError("Live person address preview Add is not authorized")
            self._live_person_address_preview_state = "add_requested"
            return
        if (
            not PERSON_ADDRESS_PREVIEW_QUALIFIED or not self.prepare_only
            or not self.owned_add_required or self.operator_save_enabled
            or self._person_address_add_pending or self._person_address_add_used
            or self.page.url not in {self._new_person_form_url, self._owned_person_preview_url}
            or not urlsplit(self.page.url).query
        ):
            raise SroError("Owned person address Add is not authorized")
        self._person_address_add_pending = True

    def arm_owned_firm_address_cancel(self) -> None:
        """Allow one exact nested Cancel after its editor Add was consumed."""
        if (
            not FIRM_PREVIEW_QUALIFIED or not self.prepare_only
            or not self.owned_add_required or self.operator_save_enabled
            or not self._firm_address_add_used
            or self._firm_address_cancel_pending or self._firm_address_cancel_used
            or self.page.url not in {self._new_firm_form_url, self._owned_firm_preview_url}
        ):
            raise SroError("Owned firm address Cancel is not authorized")
        self._firm_address_cancel_pending = True

    def arm_owned_person_address_cancel(self) -> None:
        """Cancel one opened person editor before any nested Save."""
        if self._live_person_address_preview_url is not None:
            if not self._live_person_address_preview_bound() or self._live_person_address_preview_state != "opened":
                raise SroError("Live person address preview Cancel is not authorized")
            self._live_person_address_preview_state = "cancel_requested"
            return
        if (
            not PERSON_ADDRESS_PREVIEW_QUALIFIED or not self.prepare_only
            or not self.owned_add_required or self.operator_save_enabled
            or not self._person_address_add_used
            or self._person_address_cancel_pending or self._person_address_cancel_used
            or self.page.url not in {self._new_person_form_url, self._owned_person_preview_url}
        ):
            raise SroError("Owned person address Cancel is not authorized")
        self._person_address_cancel_pending = True

    def arm_operator_firm_address_add(self) -> None:
        """Allow one editor Add on the operator-authorized owned firm GUID."""
        from .firm_form import firm_record_url

        if (
            not FIRM_PREVIEW_QUALIFIED or not self.prepare_only
            or not self.owned_add_required or not self.operator_save_enabled
            or self._operator_save_url is not None
            or self._firm_address_add_pending or self._firm_address_add_used
            or self.page.url != self._owned_firm_form_url
            or not firm_record_url(self.page.url, self.cfg.base_url)
        ):
            raise SroError("Operator firm address Add is not authorized")
        self._firm_address_add_pending = True

    def authorize_new_person_save(self, form_url: str) -> None:
        """Promote only this live one-shot Add after the committed Save claim."""
        if not self.owned_person_add_observed() or form_url != self._new_person_form_url:
            raise SroError("The live person form does not match the authorized Add")
        self._authorize_live_person_save(form_url)

    def authorize_resumed_person_save(self, form_url: str) -> None:
        """Promote the exact resumed technical blank after the committed Save claim."""
        if not self.resumed_person_form_bound(form_url):
            raise SroError("The live person form does not match the authorized continuation")
        self._authorize_live_person_save(form_url)

    def authorize_resumed_person_address_save(self, form_url: str) -> None:
        """Allow opening and cancelling the child editor on the resumed form."""
        if self._resumed_person_address_save_state or not self.resumed_person_form_bound(form_url):
            raise SroError("The live person form does not match the authorized address Save")
        self._authorize_live_person_save(form_url)
        self._resumed_person_address_save_state = "preview"

    def arm_resumed_person_address_write(self, form_url: str) -> None:
        """Enable only the nested Save after the durable write claim."""
        if (self._resumed_person_address_save_state != "preview"
                or not self.resumed_person_form_bound(form_url)
                or form_url != self._owned_person_form_url or not self._live_person_save_bound()
                or not self._person_address_add_used or self._person_address_add_pending
                or self._person_address_cancel_pending or self._person_address_cancel_used
                or self._person_address_save_pending or self._person_address_save_used
                or self._person_address_save_click_used):
            raise SroError("The resumed person address is not ready for Save")
        self._resumed_person_address_save_state = "authorized"

    def finish_resumed_person_address_save(self, form_url: str) -> None:
        """Release the child-only mode after the nested Save was delivered."""
        if (self._resumed_person_address_save_state != "authorized"
                or not self.resumed_person_form_bound(form_url)
                or form_url != self._owned_person_form_url or self.page.url != form_url
                or not self._person_address_save_click_used or not self._person_address_save_used
                or self._person_address_save_pending or self._person_address_save_request is None):
            raise SroError("The live person address Save delivery is unknown")
        self._resumed_person_address_save_state = "delivered"
        self._person_address_save_request = None
        self._owned_person_form_url = None
        self.operator_save_enabled = False

    def _authorize_live_person_save(self, form_url: str) -> None:
        if (not self.prepare_only or self.operator_save_enabled
                or not PERSON_GUID_QUERY.fullmatch(urlsplit(form_url).query) or self.page.url != form_url
                or (self._live_person_address_preview_url is not None
                    and (self._live_person_address_preview_url != form_url
                         or self._live_person_address_preview_state != "verified"))
                or self._operator_save_url is not None or self._operator_save_used
                or (self._person_address_add_used and self._resumed_person_address_save_state != "delivered")):
            raise SroError("The live person form cannot be authorized for Save")
        self.operator_save_enabled = True
        try:
            self.bind_owned_person_form(form_url)
        except Exception:
            self.operator_save_enabled = False
            raise

    def _live_person_save_bound(self) -> bool:
        form_url = self._owned_person_form_url
        return bool(
            self.operator_save_enabled and form_url and self.page.url == form_url
            and ((self.owned_person_add_observed() and form_url == self._new_person_form_url)
                 or self.resumed_person_form_bound(form_url))
        )

    def _person_address_authorized(self) -> bool:
        return PERSON_ADDRESS_PREVIEW_QUALIFIED or (
            self._live_person_save_bound() and not self._operator_save_used
        )

    def arm_operator_person_address_add(self) -> None:
        """Open one editor after the operator's committed person Save claim."""
        if (
            not self._person_address_authorized() or not self.prepare_only
            or not self.owned_add_required or not self.operator_save_enabled
            or self._operator_save_url is not None
            or self._person_address_add_pending or self._person_address_add_used
            or self.page.url != self._owned_person_form_url
        ):
            raise SroError("Operator person address Add is not authorized")
        self._person_address_add_pending = True

    def arm_operator_firm_address_cancel(self) -> None:
        """Close an editor that failed before its nested Save was attempted."""
        if (
            not FIRM_PREVIEW_QUALIFIED or not self.prepare_only
            or not self.owned_add_required or not self.operator_save_enabled
            or self._operator_save_url is not None
            or not self._firm_address_add_used
            or self._firm_address_save_click_used
            or self._firm_address_cancel_pending or self._firm_address_cancel_used
            or self.page.url != self._owned_firm_form_url
        ):
            raise SroError("Operator firm address Cancel is not authorized")
        self._firm_address_cancel_pending = True

    def arm_operator_person_address_cancel(self) -> None:
        """Cancel the person editor only before its nested Save attempt."""
        if (
            not self._person_address_authorized() or not self.prepare_only
            or not self.owned_add_required or not self.operator_save_enabled
            or self._operator_save_url is not None
            or not self._person_address_add_used
            or self._person_address_save_click_used
            or self._person_address_cancel_pending or self._person_address_cancel_used
            or self.page.url != self._owned_person_form_url
        ):
            raise SroError("Operator person address Cancel is not authorized")
        self._person_address_cancel_pending = True

    def click_operator_firm_address_save(self) -> None:
        """Consume the nested address Save before network; never auto retry."""
        if (
            not FIRM_PREVIEW_QUALIFIED or not self.prepare_only
            or not self.owned_add_required or not self.operator_save_enabled
            or self._operator_save_url is not None
            or not self._firm_address_add_used
            or self._firm_address_cancel_used
            or self._firm_address_save_click_used
            or self.page.url != self._owned_firm_form_url
        ):
            raise SroError("Operator firm address Save is not authorized")
        self._firm_address_save_click_used = True
        self._firm_address_save_pending = True
        try:
            with self.page.expect_response(
                lambda response: response.request == self._firm_address_save_request, timeout=20_000,
            ):
                self.page.locator(FIRM_ADDRESS_SAVE_SELECTOR).click()
            self.settle(1.0)
            response = (self._firm_address_save_request.response()
                        if self._firm_address_save_request else None)
            if response is None or not 200 <= response.status < 400:
                raise SroError("Результат сохранения адреса СРО неизвестен; повтор запрещён")
        finally:
            self._firm_address_save_pending = False

    def click_operator_person_address_save(self) -> None:
        """Consume the nested person-address Save before network; no retry."""
        if (
            not self._person_address_authorized() or not self.prepare_only
            or not self.owned_add_required or not self.operator_save_enabled
            or self._resumed_person_address_save_state == "preview"
            or self._operator_save_url is not None
            or not self._person_address_add_used
            or self._person_address_cancel_used
            or self._person_address_save_click_used
            or self.page.url != self._owned_person_form_url
        ):
            raise SroError("Operator person address Save is not authorized")
        self._person_address_save_click_used = True
        self._person_address_save_pending = True
        try:
            if self._live_person_save_bound():
                # A WebForms asynchronous postback may outlive networkidle.
                # Wait for the precise request admitted by the one-shot guard.
                try:
                    with self.page.expect_response(
                        lambda response: response.request == self._person_address_save_request,
                        timeout=16_000,
                    ):
                        self.page.locator(PERSON_ADDRESS_SAVE_SELECTOR).click()
                except PWTimeout:
                    logger.warning("Address response missing: request_consumed=%s", self._person_address_save_used)
                    raise SroError("Address response missing", code="person_address_save_unknown") from None
            else:
                self.page.locator(PERSON_ADDRESS_SAVE_SELECTOR).click()
            self.settle(1.0)
            response = (self._person_address_save_request.response()
                        if self._person_address_save_request else None)
            if response is None or not 200 <= response.status < 400:
                raise SroError("Результат сохранения адреса СРО неизвестен; повтор запрещён",
                               code="person_address_save_unknown")
        finally:
            self._person_address_save_pending = False

    def bind_owned_person_form(self, form_url: str) -> None:
        """Bind a fresh-GET person GUID already committed to the task ledger."""
        current = urlsplit(form_url)
        base = urlsplit(self.cfg.base_url)
        identity = parse_qs(current.query, keep_blank_values=True)
        if (
            not self.prepare_only or not self.operator_save_enabled
            or not self.owned_add_required
            or self._owned_person_form_url is not None
            or self.page.url != form_url
            or (current.scheme, current.netloc) != (base.scheme, base.netloc)
            or current.path.casefold() != "/register/person_card.aspx"
            or set(identity) != {"id"} or len(identity["id"]) != 1
            or not identity["id"][0].strip()
            or not current.query.startswith("id=") or "&" in current.query
            or ";" in current.query or current.fragment
        ):
            raise SroError("Owned person form identity is invalid")
        self._owned_person_form_url = form_url

    def bind_owned_person_preview(self, form_url: str) -> None:
        """Allow Close only on an exact, read-back checked owned person GUID."""
        current = urlsplit(form_url)
        base = urlsplit(self.cfg.base_url)
        identity = parse_qs(current.query, keep_blank_values=True)
        if (
            not self.prepare_only or not self.owned_add_required
            or self.operator_save_enabled
            or self._owned_person_preview_url is not None
            or self.page.url != form_url
            or (current.scheme, current.netloc) != (base.scheme, base.netloc)
            or current.path.casefold() != "/register/person_card.aspx"
            or set(identity) != {"id"} or len(identity["id"]) != 1
            or not identity["id"][0].strip()
            or not current.query.startswith("id=") or "&" in current.query
            or ";" in current.query or current.fragment
        ):
            raise SroError("Owned person preview identity is invalid")
        self._owned_person_preview_url = form_url

    def bind_resumed_person_preview(self, form_url: str) -> None:
        """Bind an identified technical blank previously allocated by this task."""
        if (self._person_add_pending or self._person_add_used or self._new_person_form_url is not None
                or not PERSON_GUID_QUERY.fullmatch(urlsplit(form_url).query)):
            raise SroError("Person preview continuation identity is invalid")
        self.bind_owned_person_preview(form_url)
        self._resumed_person_form_url = form_url

    def resumed_person_form_bound(self, form_url: str) -> bool:
        return bool(form_url and form_url == self._resumed_person_form_url == self._owned_person_preview_url
                    and self.page.url == form_url)

    def _live_person_address_preview_bound(self) -> bool:
        url = self._live_person_address_preview_url
        return bool(
            self.prepare_only and self.owned_add_required and not self.operator_save_enabled
            and url and self.page.url == url
            and ((self.owned_person_add_observed() and url == self._new_person_form_url)
                 or self.resumed_person_form_bound(url))
        )

    def bind_live_person_address_preview(self, form_url: str) -> None:
        """Enable one editor inspection for a live submission's exact blank."""
        if (self._live_person_address_preview_url is not None
                or not PERSON_GUID_QUERY.fullmatch(urlsplit(form_url).query)):
            raise SroError("Live person address preview identity is invalid")
        self._live_person_address_preview_url = form_url
        if not self._live_person_address_preview_bound():
            self._live_person_address_preview_url = None
            raise SroError("Live person address preview identity is invalid")
        self._live_person_address_preview_state = "bound"

    def complete_live_person_address_preview(self, form_url: str) -> None:
        """Mark completion after the caller reads back the empty address list."""
        if (form_url != self._live_person_address_preview_url or not self._live_person_address_preview_bound()
                or self._live_person_address_preview_state != "cancelled"):
            raise SroError("Live person address preview Cancel has not been verified")
        self._live_person_address_preview_state = "verified"

    def bind_owned_firm_form(self, form_url: str) -> None:
        """Bind only the exact firm GUID committed before this browser opened."""
        from .firm_form import firm_record_url

        if (
            not FIRM_PREVIEW_QUALIFIED
            or not self.prepare_only or not self.operator_save_enabled
            or not self.owned_add_required
            or self._owned_firm_form_url is not None
            or self.page.url != form_url
            or not firm_record_url(form_url, self.cfg.base_url)
        ):
            raise SroError("Owned firm form identity is invalid")
        self._owned_firm_form_url = form_url

    def bind_owned_firm_preview(self, form_url: str) -> None:
        """Allow Close only on an exact, read-back checked owned firm GUID."""
        from .firm_form import firm_record_url

        if (
            not FIRM_PREVIEW_QUALIFIED
            or not self.prepare_only or not self.owned_add_required
            or self.operator_save_enabled
            or self._owned_firm_preview_url is not None
            or self.page.url != form_url
            or not firm_record_url(form_url, self.cfg.base_url)
        ):
            raise SroError("Owned firm preview identity is invalid")
        self._owned_firm_preview_url = form_url

    def arm_operator_person_save(self, form_url: str) -> None:
        """Called only after the durable employee decision and form read-back."""
        current = urlsplit(form_url)
        base = urlsplit(self.cfg.base_url)
        identity = parse_qs(current.query, keep_blank_values=True)
        add_bound_identity = (
            form_url in {self._new_person_form_url, self._owned_person_form_url}
            and set(identity) == {"id"}
            and len(identity["id"]) == 1
            and bool(identity["id"][0].strip())
        )
        if (
            not self.prepare_only
            or not self.operator_save_enabled
            or self._resumed_person_address_save_state in {"preview", "authorized"}
            or self._operator_save_used
            or self._operator_save_url is not None
            or self.page.url != form_url
            or (current.scheme, current.netloc) != (base.scheme, base.netloc)
            or current.path.casefold() != "/register/person_card.aspx"
            or (self.owned_add_required and form_url != self._owned_person_form_url)
            or (current.query and not add_bound_identity)
            or current.fragment
        ):
            raise SroError("Operator Save authorization does not match the new person form")
        self._operator_save_url = form_url
        self._operator_save_target = PERSON_SAVE_TARGET

    def click_operator_person_save(self) -> None:
        """Use only the inspected person-card Save; never a nested address Save."""
        if (
            not self.operator_save_enabled
            or not self.prepare_only
            or self._resumed_person_address_save_state in {"preview", "authorized"}
            or (self.owned_add_required and self._operator_save_url != self._owned_person_form_url)
            or self._operator_save_used
            or self._operator_save_url is None
            or self.page.url != self._operator_save_url
        ):
            raise SroError("Operator Save is not authorized for this form")
        self._operator_save_used = True
        self._operator_save_request_pending = True
        try:
            # A javascript:__doPostBack link can return while the old document
            # is still idle. Keep Playwright dispatching the guarded POST.
            with self.page.expect_response(
                lambda response: response.request == self._operator_save_request,
                timeout=20_000,
            ):
                self.page.locator(PERSON_SAVE_SELECTOR).click()
            self.settle(1.0)
            self._read_person_save_response()
        except BrowserError:
            logger.warning("Person Save response missing: request_consumed=%s",
                           self._operator_save_request is not None)
            self._raise_uncertain_save()
        finally:
            self._operator_save_request_pending = False

    def _read_person_save_response(self) -> None:
        response = self._operator_save_request.response() if self._operator_save_request else None
        if response is None or not 200 <= response.status < 400:
            self._raise_uncertain_save()
        if self._operator_person_redirect_url is not None:
            self._read_saved_card(self._operator_person_redirect_url)

    def arm_operator_firm_save(self, form_url: str) -> None:
        """Bind exactly one operator decision to the fresh, Add-created firm ID."""
        from .firm_form import firm_record_url

        if (
            not self.prepare_only
            or not self.operator_save_enabled
            or not self.owned_add_required
            or not FIRM_PREVIEW_QUALIFIED
            or self._operator_save_used
            or self._operator_save_url is not None
            or form_url != self._owned_firm_form_url
            or self.page.url != form_url
            or not firm_record_url(form_url, self.cfg.base_url)
        ):
            raise SroError("Operator Save authorization does not match the new firm form")
        self._operator_save_url = form_url
        self._operator_save_target = FIRM_SAVE_TARGET

    def click_operator_firm_save(self) -> None:
        """Click only the top-level firm Save after the exact guard is armed."""
        if (
            not self.operator_save_enabled
            or not self.prepare_only
            or not self.owned_add_required
            or not FIRM_PREVIEW_QUALIFIED
            or self._operator_save_used
            or self._operator_save_url is None
            or self._operator_save_target != FIRM_SAVE_TARGET
            or self.page.url != self._operator_save_url
        ):
            raise SroError("Operator firm Save is not authorized for this form")
        self._operator_save_used = True
        self._operator_save_request_pending = True
        try:
            with self.page.expect_response(
                lambda response: response.request == self._operator_save_request, timeout=20_000,
            ):
                self.page.locator(FIRM_SAVE_SELECTOR).click()
            self.settle(1.0)
            response = self._operator_save_request.response() if self._operator_save_request else None
            if response is None or not 200 <= response.status < 400:
                self._save_transport_lost = response is None or response.status in _TRANSIENT_STATUS
                self._raise_uncertain_save()
        except BrowserError as exc:
            self._save_transport_lost = interrupted_navigation(exc)
            self._raise_uncertain_save()
        finally:
            self._operator_save_request_pending = False

    def click_save(self, anchor_key: str = "") -> None:
        """`anchor_key` — поле внутри модалки: кнопок «Сохранить» на экране две."""
        self.require_registry_mutations("Save")
        if anchor_key:
            marked = self.page.evaluate(_MARK_NEAREST_SAVE, self.sel(anchor_key))
            if marked:
                self.page.locator("[data-robot-save]").first.click()
                self.settle()
                return

        buttons = self.page.locator(
            "xpath=//input[(@type='submit' or @type='button') and contains(@value,'Сохранить')]"
            " | //*[self::a or self::button][contains(normalize-space(.),'Сохранить')]"
        )
        visible = [buttons.nth(i) for i in range(buttons.count()) if buttons.nth(i).is_visible()]
        if not visible:
            self.shot("save_not_found")
            raise SroError("Кнопка «Сохранить» не найдена — смотрите скриншот в out/")

        (visible[-1] if anchor_key else visible[0]).click()
        self.settle()

    def click_close(self) -> None:
        self.require_registry_mutations("Close")
        if self.known("close_button"):
            self.page.once("dialog", lambda dialog: dialog.accept())
            self.el("close_button").click()
            self.settle()
            return
        buttons = self.page.locator(
            "xpath=//input[(@type='submit' or @type='button') and contains(@value,'Закрыть')]"
            " | //*[self::a or self::button][normalize-space(.)='Закрыть']"
        )
        for i in range(buttons.count()):
            if buttons.nth(i).is_visible():
                buttons.nth(i).click()
                self.settle()
                return

    def require_registry_mutations(self, action: str) -> None:
        """Fail closed before any state-changing SRO control is clicked."""
        if self.prepare_only:
            if action.strip().casefold() in {"add", "close"}:
                return
            raise SroError(
                f"SRO {action} is disabled in prepare-only mode; Save is permanently blocked"
            )
        if not self.allow_registry_mutations:
            raise SroError(
                f"SRO {action} is disabled; use local validation or an isolated fixture"
            )
