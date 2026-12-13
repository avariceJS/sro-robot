"""Exercise the Chrome helper's detached SROArbitr sections in offline Chromium."""

from pathlib import Path
import unittest

from playwright.sync_api import sync_playwright

from app.services.sro_person_preview import payload
from sro_robot.core.models import DebtorCard, Field
from sro_robot.platform.pages import PERSON_SELECTORS


class PersonPreviewTabsTests(unittest.TestCase):
    def test_only_a_blank_gets_the_reviewed_address(self):
        url = "https://sroarbitr.sro-service.ru/register/person_card.aspx?id=1e2f1e7a-4a46-4532-b2b9-46d559e7d2ca"
        card = DebtorCard(address=Field(" Тестовая область,\n  ул. Макетная, д. 5 "), address_kind=Field("registration"))
        self.assertNotIn("address", payload(card, url, blank=False))
        self.assertEqual(payload(card, url, blank=True)["address"], {
            "line": "Тестовая область, ул. Макетная, д. 5", "label": "Адрес регистрации",
        })
        card.address_kind = Field()
        self.assertEqual(payload(card, url, blank=True)["address"]["label"], "Адрес должника")
        card.address = Field(source_excerpt="Фрагмент без подтверждения")
        self.assertNotIn("address", payload(card, url, blank=True))

    def test_tab_click_and_keyboard_keep_fields_without_postback(self):
        source = (Path(__file__).resolve().parents[1] / "browser-extension/kad-helper/person-preview.js").read_text()
        # Expose the same self-contained renderer passed to Chrome's Runtime.evaluate.
        source = source.replace("  const failures = {", """
          globalThis.showPreview = () => renderPreview(location.href,
            {last_name: 'Макетова', first_name: 'Анна', middle_name:'', inn:'', comment:'',
             sex_select:'', status_select:''}, fields, true,
             {line:'г. Тест, ул. Макетная, д. 5', label:'Фактический адрес'});
          const failures = {""")
        root = "ctl00_pContent_TabContainer1"
        main, contacts = root + "_TabPanel1", root + "_TabPanel5"
        inputs = "".join(f'<input id="{PERSON_SELECTORS[key][1:]}">'
                         for key in ("last_name", "first_name", "middle_name", "inn", "comment"))
        selects = "".join(f'<select id="{PERSON_SELECTORS[key][1:]}"></select>'
                          for key in ("sex_select", "status_select"))
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True)
            page.set_default_timeout(2500)
            requests = []
            page.on("request", lambda r: requests.append(r.method))
            page.set_content(f"""
              Вы вошли как Тест
              <form method="post"><div id="{root}" class="ajax__tab_container">
                <div id="{root}_header" class="ajax__tab_header">
                  <span id="{main}_tab" class="ajax__tab ajax__tab_active">
                    <a id="__tab_{main}" class="ajax__tab_tab">Общие</a></span>
                  <span id="{contacts}_tab" class="ajax__tab">
                    <a id="__tab_{contacts}" class="ajax__tab_tab" href="/postback"
                       onclick="window.submitted=true">Контакты</a></span>
                </div>
                <div id="{main}" class="ajax__tab_panel">{inputs}{selects}</div>
                <div id="{contacts}" class="ajax__tab_panel" style="visibility:hidden;display:none">
                  <button>Добавить</button><div hidden>Редактор адреса
                    <input id="{PERSON_SELECTORS['addr_street'][1:]}">
                    <input id="{PERSON_SELECTORS['addr_city'][1:]}">
                  </div>
                  <input id="{contacts}_ctrl_contact1_txt_ct_site_post_address">
                </div>
              </div><button id="ctl00_pContent_BtnItemPersonOk">Сохранить</button></form>
            """)
            page.evaluate(source)
            self.assertEqual(page.evaluate("showPreview()"), "ready")
            tab = page.get_by_text("Контакты", exact=True)
            tab.click()
            self.assertTrue(page.locator("#" + contacts).is_visible())
            self.assertFalse(page.locator("#" + main).is_visible())
            self.assertEqual(tab.evaluate("n => getComputedStyle(n).cursor"), "pointer")
            self.assertTrue(page.get_by_text("Добавить").is_disabled())
            self.assertFalse(page.get_by_text("Редактор адреса").is_visible())
            street = page.locator(PERSON_SELECTORS["addr_street"])
            self.assertTrue(street.is_visible())
            self.assertFalse(street.is_editable())
            self.assertEqual(page.get_by_label("Фактический адрес").input_value(), "г. Тест, ул. Макетная, д. 5")
            self.assertEqual(page.locator(PERSON_SELECTORS["addr_city"]).input_value(), "")
            self.assertEqual(page.locator("#" + contacts + "_ctrl_contact1_txt_ct_site_post_address").input_value(), "")
            tab.press("ArrowLeft")
            self.assertTrue(page.locator("#" + main).is_visible())
            self.assertFalse(page.locator("#" + contacts).is_visible())
            self.assertEqual(page.locator(PERSON_SELECTORS["last_name"]).input_value(), "Макетова")
            self.assertFalse(page.locator(PERSON_SELECTORS["last_name"]).is_editable())
            self.assertEqual(page.locator("form, a[href], #ctl00_pContent_BtnItemPersonOk").count(), 0)
            self.assertFalse(page.evaluate("Boolean(window.submitted)"))
            self.assertEqual(requests, [])
            browser.close()
