"""Synthetic Office lookup UX. Browser routes are isolated from real registries."""

from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

from jinja2 import DictLoader, Environment
from playwright.sync_api import expect, sync_playwright

from app.services.assignments import ENTITY_CARD_FIELDS, ENTITY_KINDS


WEB = Path(__file__).parents[1] / "app/web"
PERSON = "https://sroarbitr.sro-service.ru/register/person_card.aspx?id=11111111-1111-1111-1111-111111111111"


class DebtorLookupTests(TestCase):
    def render(self, template="debtor_card_new", **updates):
        env = Environment(loader=DictLoader({"base.html": "{% block content %}{% endblock %}"}), autoescape=True)
        urls = {"new_debtor_card_page": "/debtors/new", "lookup_sro_debtor": "/lookup"}
        context = dict(
            sro_lookup_enabled=True, entity_kind="person", entity_kinds=ENTITY_KINDS,
            fields_by_kind=ENTITY_CARD_FIELDS, values={}, request_key="a" * 64,
            user=SimpleNamespace(id=7), request=SimpleNamespace(query_params={"from_sro": "1"}),
            url_for=lambda name, **kw: urls.get(name, "/" + name), pages=1, appointment_source_values={},
        )
        context.update(updates)
        return env.from_string((WEB / "templates" / (template + ".html")).read_text()).render(**context)

    def test_only_standalone_assignments_offer_lookup_and_pending_data_stays_in_one_kind(self):
        link = 'href="/debtors/new?from_sro=1"'
        self.assertIn(link, self.render("assignment_new"))
        self.assertNotIn(link, self.render("assignment_new", source_task_id=42))
        self.assertNotIn(link, self.render("assignment_new", sro_lookup_enabled=False))
        self.assertNotIn("data-sro-search", self.render(sro_lookup_enabled=False))
        self.assertNotIn("autofocus", self.render(request=SimpleNamespace(query_params={})))
        rendered = self.render(values={"inn": "772881234508"}, has_pending_values=True)
        self.assertEqual(rendered.count("772881234508"), 1)

    def test_changed_inn_after_validation_failure_requires_review_of_retained_identity(self):
        values = dict(inn="772881234508", first_name="Иван", last_name="Учебный", court="Суд из акта")
        html = self.render(values=values, has_pending_values=True, error="Проверьте дату.")
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.route("**/*", lambda route: route.fulfill(status=422, content_type="text/html; charset=utf-8", body=html))
            page.goto("http://127.0.0.1/debtors/new")
            page.add_script_tag(path=WEB / "static/staff-controls.js")
            page.add_script_tag(path=WEB / "static/debtor-entity-kind.js")
            page.evaluate("""() => {
                window.actions = [];
                document.addEventListener("submit", event => {
                    event.preventDefault();
                    window.actions.push(event.submitter.value);
                });
            }""")
            form = page.locator("form")
            number = form.locator("[name=inn]:visible")
            prompts = []

            def review(dialog):
                prompts.append(dialog.message)
                dialog.dismiss() if len(prompts) <= 2 else dialog.accept()

            page.on("dialog", review)
            number.fill("123456789047")
            for action in ("draft", "confirm"):
                form.locator(f"button[value={action}]").click()
                expect(number).to_be_focused()
                expect(number).to_have_value("123456789047")
                self.assertFalse(page.evaluate("window.dispatchEvent(new Event('beforeunload', {cancelable:true}))"))
            expect(form.locator("[name=last_name]")).to_have_value(values["last_name"])
            expect(form.locator("[name=court]:visible")).to_have_value(values["court"])
            self.assertEqual(page.evaluate("window.actions"), [])
            form.locator("button[value=confirm]").click()
            form.locator("button[value=cancel]").click()
            number.fill(values["inn"])
            form.locator("button[value=draft]").click()
            self.assertEqual(page.evaluate("window.actions"), ["confirm", "cancel", "draft"])
            self.assertEqual(len(prompts), 3)
            self.assertIn("ИНН изменён", prompts[0])
            browser.close()

    def test_only_the_current_uncontested_lookup_can_fill_the_active_unsaved_form(self):
        pending, calls = [], []
        html = self.render()
        inn = "772881234508"
        person = dict(url=PERSON, values=dict(inn=inn, last_name="Учебный", first_name="Иван"))

        def respond(route):
            if route.request.url.endswith("/debtors/new"):
                route.fulfill(content_type="text/html; charset=utf-8", body=html)
            elif route.request.url.endswith("/lookup"):
                calls.append(route.request.post_data_json)
                pending.append(route)
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block", viewport={"width": 390, "height": 840})
            page.route("**/*", respond)
            page.goto("http://127.0.0.1/debtors/new")
            page.add_style_tag(path=WEB / "static/app.css")
            page.add_script_tag(path=WEB / "static/staff-controls.js")
            page.add_script_tag(path=WEB / "static/debtor-entity-kind.js")
            group = page.locator("[data-entity-kind-fields]:visible")
            number = group.locator("[name=inn]")
            button = group.get_by_role("button", name="Найти в СРО по ИНН")
            status = group.get_by_role("status")
            first, last = group.locator("[name=first_name]"), group.locator("[name=last_name]")

            def search():
                with page.expect_request("**/lookup"):
                    button.click()
                expect(button).to_be_disabled()

            expect(number).to_be_focused()
            number.fill(inn)
            self.assertFalse(calls)
            with page.expect_request("**/lookup"):
                number.press("Enter")
            expect(button).to_be_disabled()
            self.assertEqual(calls, [{"employee": 7, "entity_kind": "person", "inn": inn}])
            first.fill("Другой")
            pending.pop().fulfill(json=person)
            expect(button).to_be_enabled()
            expect(last).to_have_value("")
            search()
            pending.pop().fulfill(json=person)
            expect(status).to_contain_text("Поля оставлены без изменений")
            expect(first).to_have_value("Другой")
            expect(last).to_have_value("")
            first.fill("")
            docket = group.locator("[name=case_number]")
            docket.fill("А99-123/2099")
            search()
            pending.pop().fulfill(json=person)
            expect(last).to_have_value("Учебный")
            expect(docket).to_have_value("А99-123/2099")
            expect(status.locator("a")).to_have_attribute("href", PERSON)
            self.assertFalse(page.evaluate("window.dispatchEvent(new Event('beforeunload', {cancelable:true}))"))
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            first.fill("Правка")
            number.fill("111111111111")
            expect(last).to_have_value("")
            expect(first).to_have_value("Правка")
            expect(status.locator("a")).to_have_count(0)
            search()
            pending.pop().fulfill(json={"existing": "/debtors/123"})
            expect(status.locator("a")).to_have_attribute("href", "/debtors/123")
            search()
            page.once("dialog", lambda dialog: dialog.accept())
            page.locator("[name=entity_kind]").select_option("legal_entity")
            pending.pop().fulfill(json=person)
            expect(number).to_have_value("")
            number.fill("7707083893")
            search()
            self.assertEqual(calls[-1], {"employee": 7, "entity_kind": "legal_entity", "inn": "7707083893"})
            pending.pop().fulfill(status=409, json={"detail": "Проверьте ИНН."})
            expect(status).to_have_text("Проверьте ИНН.")
            search()
            pending.pop().fulfill(json=dict(url=PERSON.replace("person_card", "firm_card"),
                                             values=dict(inn="7707083893", legal_name="ООО Учебное")))
            expect(group.locator("[name=legal_name]")).to_have_value("ООО Учебное")
            self.assertEqual(page.evaluate("new FormData(document.querySelector('form')).getAll('inn')"), ["7707083893"])
            page.once("dialog", lambda dialog: dialog.accept())
            page.locator("[name=entity_kind]").select_option("sole_proprietor")
            number.fill(inn)
            entrepreneur = group.locator("[name=debtor_name]")
            for url, returned in ((PERSON, "123456789047"), (PERSON.replace("person_card", "firm_card"), inn)):
                search()
                pending.pop().fulfill(json=dict(url=url, values=dict(inn=returned, debtor_name="Другой")))
                expect(status).to_contain_text("не совпала с запросом")
                expect(entrepreneur).to_have_value("")
                expect(status.locator("a")).to_have_count(0)
            search()
            self.assertEqual(calls[-1]["entity_kind"], "sole_proprietor")
            pending.pop().fulfill(json=dict(url=PERSON, values=dict(inn=inn, debtor_name="Учебный Иван")))
            expect(entrepreneur).to_have_value("Учебный Иван")
            self.assertEqual(page.url, "http://127.0.0.1/debtors/new")
            browser.close()
