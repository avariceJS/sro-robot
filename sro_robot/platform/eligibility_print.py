"""One guarded numbered export on a verified practitioner registration."""

from html import unescape
import re
from urllib.parse import quote, urljoin, urlsplit

from .assignment_binding import _GUID, _EMPTY, _selected, check_practitioner
from .assignment_print import (
    PractitionerCardClient, _BUTTON, _PERSON_CARD, _ORIGIN, _card_url, _export_url, _form_fields,
)
from .errors import SroError

_TAB = "ctl00_pContent_TabContainer1_TabPanel9"
_ROOT = _TAB + "_ctrl_registry1_"
_FORM = "ctl00$pContent$TabContainer1$TabPanel9$ctrl_registry1$"
_ROW = _FORM + "lvRegister$ctrl0$BtnPrint"
_TARGET = _FORM + "BtnOkItemPrintReg"
_TEMPLATE = "информация о соответствии_1л"


class EligibilityPrintClient(PractitionerCardClient):
    _print = _failure = _file = None
    _read_timeout_ms = 45_000

    def _guard_prepare_only_request(self, route):
        request = route.request
        if request.method == "GET":
            path = urlsplit(request.url).path.lower()
            if (not _card_url(request.url, _PERSON_CARD) and request.url != _ORIGIN + self._list_path
                    and (request.is_navigation_request()
                         or not path.endswith((".js", ".css", "/webresource.axd", "/scriptresource.axd")))):
                route.abort("blockedbyclient")
                return
        if request.method == "POST" and _card_url(request.url, _PERSON_CARD):
            if self._print and request.frame == self.page.main_frame:
                url, expected, authorize, limit = self._print
                fields = _form_fields(request.headers.get("content-type", ""), request.post_data_buffer)
                if (request.url == url == self.page.url and fields.get("__EVENTTARGET") == [_TARGET]
                        and fields.get("__EVENTARGUMENT", [""]) == [""]
                        and _selected(fields, expected) and not any(_BUTTON.search(k) for k in fields)):
                    self._print = None
                    try:
                        if authorize() is not True:
                            raise SroError("Печать не подтверждена.")
                        response = route.fetch(max_redirects=0, max_retries=0, timeout=30_000)
                        self._file = self._receive(response, url, limit)
                    except Exception as exc:
                        # Transfer failure back to the synchronous caller, never replay the POST.
                        self._failure = exc
                    route.fulfill(status=200, content_type="text/html", body="<html></html>")
                    return
            if not self._post or self._post[1] != _ROW:
                route.abort("blockedbyclient")
                return
        return super()._guard_prepare_only_request(route)

    def _receive(self, response, url, limit):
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
            raise SroError("Не удалось получить сведения.")
        content = response.body()
        if not 0 < len(content) <= limit or not content.startswith((b"%PDF-", b"PK\x03\x04")):
            raise SroError("Проверьте размер и формат полученного файла.")
        suffix = ".pdf" if content.startswith(b"%PDF-") else ".docx"
        return "Сведения о соответствии" + suffix, content

    def _dialog(self, name, registration):
        self.page.set_default_navigation_timeout(self._read_timeout_ms + 10_000)
        address = self.find_practitioner(name, registration)
        if self.page.url != address:
            self.page.goto(address, wait_until="domcontentloaded")
        if self.page.url != address or not self.is_logged_in():
            raise SroError("Не удалось открыть карточку управляющего.")
        check_practitioner(self.page, name, registration)
        self.page.locator("#__tab_" + _TAB).click()
        self._registration_row(registration)
        hidden = "#" + _ROOT + "hidden_PrintReg_id"
        if self.page.locator(hidden).input_value() not in ("", _EMPTY):
            raise SroError("Предыдущий диалог печати остался открытым.")
        last = "ctl00$pContent$TabContainer1$TabPanel1$txt_pn_name_last"
        with self.page.expect_response(
            lambda r: r.request.method == "POST" and r.url == address and r.request.is_navigation_request()
        ) as result:
            self._postback(_ROW, last, self.page.locator('[name="' + last + '"]').input_value(),
                           selector="#" + _ROOT + "lvRegister_ctrl0_BtnPrint")
        self.page.locator("#" + _ROOT + "txt_start_num").wait_for(state="visible")
        if self.page.url != address or not self.is_logged_in():
            raise SroError("Изменилась карточка при открытии печати.")
        check_practitioner(self.page, name, registration)
        self._registration_row(registration)
        # WebForms does not expose a GUID in the row. Require the exact row postback
        # to introduce it, then bind the numbered POST to that same dialog ID.
        row = self.page.locator(hidden).input_value()
        response = result.value
        if (response.status != 200 or not _GUID.fullmatch(row) or row == _EMPTY
                or row.encode() in (response.request.post_data_buffer or b"")
                or row not in response.text()):
            raise SroError("Не подтверждена связь печати со строкой реестра.")
        return address, row

    def _registration_row(self, registration):
        rows = self.page.locator(f'a[id^="{_ROOT}lvRegister_ctrl"][id$="_BtnPrint"]')
        if (rows.count() != 1 or rows.get_attribute("id") != _ROOT + "lvRegister_ctrl0_BtnPrint"
                or rows.get_attribute("href") != f"javascript:__doPostBack('{_ROW}','')"):
            raise SroError("Проверьте строку регистрации управляющего в разделе «СРО».")
        number = rows.evaluate("""button => {
          const tr = button.closest("tr"), table = tr.closest("table");
          if (table.rows[1]?.cells[3]?.innerText.trim() !== "Номер в реестре" ||
              table.rows.length !== 3 || tr.cells.length !== 12 || tr.rowIndex !== 2) return "";
          return tr.cells[4].innerText.trim();
        }""")
        if not re.fullmatch(r"[0-9]+", number) or number.lstrip("0") != registration.lstrip("0"):
            raise SroError("Не подтверждён номер в строке регистрации управляющего.")

    def download_numbered(self, name, registration, first, copies, authorize, byte_limit):
        address, selected = self._dialog(name, registration)
        dialog = self.page.locator("#" + _ROOT + "pPrintReg")
        select = dialog.locator("#" + _ROOT + "dd_doc_type")
        options = select.locator("option").all_inner_texts()
        if options.count(_TEMPLATE) != 1:
            raise SroError("Шаблон сведений о соответствии не найден однозначно.")
        template, = select.select_option(label=_TEMPLATE)
        row = dialog.locator("#" + _ROOT + "hidden_PrintReg_id").input_value()
        if not template or row != selected:
            raise SroError("Не подтверждены шаблон и регистрация управляющего.")
        expected = {_FORM + "dd_doc_type": template, _FORM + "hidden_PrintReg_id": row}
        proposed = first is None and copies is None
        numbers = []
        for key, number in (("txt_start_num", first), ("txt_qty", copies)):
            field = dialog.locator("#" + _ROOT + key)
            if not field.is_visible() or not field.is_enabled():
                raise SroError("Параметры печати недоступны.")
            if not proposed:
                field.fill(str(number))
                field.blur()
            formatted = field.input_value()
            match = re.fullmatch(r"([1-9][0-9]{0,8})(?:[,.]0+)?", formatted)
            if not match or (not proposed and int(match[1]) != number):
                raise SroError("Проверьте номер и количество экземпляров.")
            numbers.append(int(match[1]))
            expected[_FORM + key] = formatted
        if proposed and numbers[1] != 1:
            raise SroError("Автоматически можно запросить только один экземпляр.")
        button = dialog.locator("#" + _ROOT + "BtnOkItemPrintReg")
        if button.get_attribute("href") != f"javascript:__doPostBack('{_TARGET}','')":
            raise SroError("Не подтверждена команда печати.")
        self._print = address, expected, lambda: authorize(*numbers), byte_limit
        self._failure = self._file = None
        try:
            # WebForms may schedule the postback after click() returns. Keep
            # the one-shot authorization alive until its guarded response.
            with self.page.expect_response(
                lambda r: r.url == address and r.request.method == "POST"
                and r.request.frame == self.page.main_frame and self._print is None,
                timeout=65_000,
            ):
                button.click(timeout=60_000)
            if self._failure:
                raise self._failure
            if self._print or not self._file:
                raise SroError("Не подтверждён источник файла.")
            return self._file
        finally:
            self._print = self._file = self._failure = None
