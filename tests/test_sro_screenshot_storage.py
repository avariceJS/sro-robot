"""Private screenshot storage and cropped browser previews on synthetic forms."""

import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
from playwright.sync_api import sync_playwright

from sro_robot.platform.client import SroClient
from sro_robot.platform.errors import SroError
from sro_robot.platform.firm_address import (
    PERSON_ADDRESS_FIELD_KEYS, observed_person_address, person_address_review_shot,
    saved_person_address_shot,
)
from sro_robot.platform.pages import PERSON_SELECTORS


class SroScreenshotStorageTests(unittest.TestCase):
    def test_native_contacts_crop_preserves_tabs_and_closed_row_only_on_exact_match(self):
        url = "https://synthetic.invalid/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789012345"
        line = "123456, г. Примерск, ул. Учебная, д. 7, корп. 2"
        ids = {key: value[1:] for key, value in PERSON_SELECTORS.items()}
        source = f"""
            <header style="height:100px">Unrelated navigation</header>
            <form><div style="width:810px;height:420px">
              <h1 style="margin:0">Фамилия не указана</h1>
              <div id="{ids['person_tabs']}">
                <a id="{ids['person_contacts_tab']}">Контакты</a>
                <div id="{ids['person_contacts_panel']}">
                <div><a id="{ids['person_address_add']}">Добавить адрес</a></div>
                <table><tr><td>Адрес регистрации</td><td><a>{line}</a> | Копировать</td></tr></table>
                <table><tr><th>Телефоны</th><td><table><tr><th>Стационарные</th></tr>
                  <tr><td><input id="{ids['person_contact_phone']}"></td></tr></table></td></tr></table>
                <textarea id="{ids['person_contact_comment']}"></textarea>
                </div>
              </div>
              <button id="{ids['close_button']}">Закрыть</button>
            </div></form>"""
        with TemporaryDirectory() as output, sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.route(url, lambda route: route.fulfill(body=source, content_type="text/html; charset=utf-8"))
            page.goto(url)
            client = SroClient(cfg=SimpleNamespace(base_url=url, out_dir=Path(output),
                               timeout_ms=1000, selectors={}), prepare_only=True, owned_add_required=True)
            client.register_selectors(PERSON_SELECTORS)
            client.page = page
            client.bind_resumed_person_preview(url)
            client.settle = lambda: None
            receipt = observed_person_address(client, line, "registration")
            with Image.open(saved_person_address_shot(client, receipt)) as image:
                self.assertEqual(image.size, (810, 420))
            page.locator("table").first.evaluate("t => t.outerHTML='<div>' + t.outerHTML + '</div>'")
            page.locator("a").first.evaluate("a => a.onclick=()=>document.querySelector('tr').remove()")
            self.assertEqual(observed_person_address(client, line, "registration"), receipt)
            with Image.open(saved_person_address_shot(client, receipt)) as image:
                self.assertEqual(image.size, (810, 420))
            page.locator("table").first.locator("tr").evaluate("r => r.after(r.cloneNode(true))")
            with self.assertRaises(SroError):
                observed_person_address(client, line, "registration")
            page.locator("table").first.locator("tr").last.evaluate("r => r.remove()")
            for other, kind in ((line, "postal"), (line[:-1] + "3", "registration")):
                with self.assertRaises(SroError):
                    observed_person_address(client, other, kind)
            page.locator("tr").first.evaluate("row => row.remove()")
            self.assertIsNone(observed_person_address(client, line, "registration"))
            with self.assertRaises(SroError):
                saved_person_address_shot(client, receipt)
            page.locator("table").first.evaluate("t => t.outerHTML='<div><a>Копировать</a></div>'")
            with self.assertRaises(SroError):
                observed_person_address(client, line, "registration")
            client.el("person_contact_phone").evaluate("phone => phone.remove()")
            with self.assertRaises(SroError):
                observed_person_address(client, line, "registration")
            browser.close()

    def test_shot_writes_exclusive_private_file_and_syncs(self):
        with TemporaryDirectory() as directory:
            client = SroClient(cfg=SimpleNamespace(out_dir=Path(directory)))
            client.page = MagicMock()
            client.page.screenshot.return_value = b"synthetic png bytes"
            path = client.shot("general_filled")
            self.assertEqual(path.read_bytes(), b"synthetic png bytes")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            client.page.screenshot.assert_called_once_with(full_page=True)

    def test_bad_label_never_asks_browser_for_data(self):
        with TemporaryDirectory() as directory:
            client = SroClient(cfg=SimpleNamespace(out_dir=Path(directory)))
            client.page = MagicMock()
            with self.assertRaises(Exception):
                client.shot("../outside")
            client.page.screenshot.assert_not_called()
            self.assertEqual(os.listdir(directory), [])

    def test_sro_shot_crops_only_the_selected_panel(self):
        with TemporaryDirectory() as output, sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, viewport={"width": 1600, "height": 950})
            general = PERSON_SELECTORS["person_general_panel"].removeprefix("#")
            address = PERSON_SELECTORS["person_address_panel"].removeprefix("#")
            page.set_content(f"""
                <header style="height:140px">Unrelated navigation</header>
                <div id="{general}" style="width:440px;height:120px">General</div>
                <div id="{address}" style="width:560px;height:240px">Address editor</div>
            """)
            client = SroClient(cfg=SimpleNamespace(out_dir=Path(output), timeout_ms=1500, selectors={}))
            client.page = page
            client.register_selectors(PERSON_SELECTORS)
            for key, width, height in (("general", 440, 120), ("address", 560, 240)):
                shot = client.shot(f"person_{key}_filled", element=client.el(f"person_{key}_panel"))
                with Image.open(shot) as image:
                    self.assertEqual(image.size, (width, height))
                self.assertEqual(stat.S_IMODE(shot.stat().st_mode), 0o600)
            browser.close()


    def test_preview_crops_both_forms_without_touching_live_address_controls(self):
        url = "https://synthetic.invalid/register/person_card.aspx?id=01234567-89ab-cdef-0123-456789012345"
        keys = (*PERSON_ADDRESS_FIELD_KEYS.values(), "addr_country", "addr_box")
        controls = "".join(
            f'<tr><td>{key}</td><td><input type="text" id="{PERSON_SELECTORS[key][1:]}"></td></tr>'
            for key in keys
        )
        source = f"""
            <header style="height:140px">Unrelated navigation</header>
            <div id="{PERSON_SELECTORS['person_general_panel'][1:]}" style="width:440px;height:120px">
                <input value="Synthetic person">
            </div>
            <form method="post"><div hidden id="{PERSON_SELECTORS['person_address_panel'][1:]}">
                <table><tr><td>Тип адреса</td><td><select id="{PERSON_SELECTORS['address_kind_select'][1:]}">
                    <option>Фактический адрес</option><option>Адрес регистрации</option>
                </select></td></tr>{controls}</table>
                <button>Сохранить</button><input type="hidden" name="__VIEWSTATE" value="synthetic-state">
            </div></form>
        """
        with TemporaryDirectory() as output, sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 1600, "height": 950})
            page.route(url, lambda route: route.fulfill(body=source, content_type="text/html; charset=utf-8"))
            page.goto(url)
            requests = []
            page.on("request", lambda request: requests.append(request.method))
            client = SroClient(
                cfg=SimpleNamespace(base_url=url, out_dir=Path(output), timeout_ms=1500, selectors={}),
                prepare_only=True, owned_add_required=True,
            )
            client.page = page
            client._new_person_form_url = url
            client.register_selectors(PERSON_SELECTORS)
            general = client.shot("person_general_review", element=client.el("person_general_panel"))
            with Image.open(general) as image:
                self.assertEqual(image.size, (440, 120))

            address = "Синтетический адрес с длинной строкой для проверки переноса без обрезки"
            original_shot = client.shot

            def inspect_shot(name, *, element):
                copy = element.page
                self.assertEqual(copy.url, "about:blank")
                self.assertEqual(copy.locator("form, button, input[type=hidden]").count(), 0)
                self.assertEqual(copy.locator(PERSON_SELECTORS["addr_country"]).input_value(), address)
                self.assertEqual(copy.locator("option:checked").inner_text(), "Адрес регистрации")
                self.assertTrue(copy.locator("textarea").is_visible())
                return original_shot(name, element=element)

            with patch.object(client, "shot", side_effect=inspect_shot):
                shot = person_address_review_shot(client, address, "registration")
            with Image.open(shot) as image:
                self.assertEqual(image.width, 760)
                self.assertLess(image.height, 700)
            self.assertEqual(client.el("addr_country").input_value(), "")
            self.assertEqual(client.el("address_kind_select").locator("option:checked").text_content(),
                             "Фактический адрес")
            self.assertFalse(client.el("person_address_panel").is_visible())
            self.assertFalse(client._person_address_add_used)
            self.assertEqual(len(browser.contexts), 1)
            country = page.locator(PERSON_SELECTORS["addr_country"])
            country.evaluate("input => input.maxLength = 2")
            with self.assertRaises(SroError) as caught:
                person_address_review_shot(client, address, "registration")
            self.assertEqual(caught.exception.code, "person_address_review_unavailable")
            country.evaluate("input => input.remove()")

            def inspect_fallback(name, *, element):
                copy = element.page
                self.assertEqual(copy.url, "about:blank")
                self.assertEqual(copy.locator("form, button, input, script, img").count(), 0)
                self.assertTrue(element.get_by_role("heading", name="Адрес для переноса в СРОАрбитр").is_visible())
                self.assertEqual(element.get_by_role("row").count(), len(keys) + 1)
                self.assertEqual(element.get_by_text("Адрес регистрации", exact=True).count(), 1)
                self.assertEqual(element.get_by_text(address + " <img>", exact=True).count(), 1)
                return original_shot(name, element=element)

            with patch.object(client, "shot", side_effect=inspect_fallback):
                partial_shot = person_address_review_shot(client, address + " <img>", "registration")
                page.locator(PERSON_SELECTORS["person_address_panel"]).evaluate("panel => panel.remove()")
                absent_shot = person_address_review_shot(client, address + " <img>", "registration")
            for path in (partial_shot, absent_shot):
                with Image.open(path) as image:
                    self.assertEqual(image.width, 760)
                    self.assertLess(image.height, 700)
            self.assertFalse(client._person_address_add_used)
            self.assertEqual(len(browser.contexts), 1)
            self.assertEqual(requests, [])
            browser.close()


if __name__ == "__main__":
    unittest.main()
