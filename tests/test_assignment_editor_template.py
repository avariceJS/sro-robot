from __future__ import annotations

import unittest
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

from jinja2 import DictLoader, Environment
from playwright.sync_api import expect, sync_playwright

from app.web.templates import templates


class _FormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.form = None
        self.controls = []
        self.nested_forms = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.nested_forms |= self.form is not None
            self.form = attrs.get("id")
        if tag in {"input", "select", "textarea", "button"} and attrs.get("name"):
            self.controls.append((attrs.get("form", self.form), attrs["name"]))

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None


class AssignmentEditorTemplateTests(unittest.TestCase):
    def render_editor(self, **overrides):
        path = Path(__file__).parents[1] / "app/web/templates/assignment.html"
        env = Environment(loader=DictLoader({"base.html": "{% block content %}{% endblock %}"}), autoescape=True)
        env.globals["review_asset_versions"] = templates.env.globals["review_asset_versions"]
        draft = SimpleNamespace(
            id=91, status="draft", version=2, source_role="applicant", source_task_id=77,
            debtor_card_id=None, debtor_card=None, case_number="А40-123/2026",
            values={"workflow_mode": "refusal", "comments": "Отказ"},
        )
        context = dict(
            user=SimpleNamespace(id=7),
            draft=draft, url_for=lambda name, **params: "/" + name, statuses={"draft": "Черновик"},
            entity_kinds={}, fields=[("judge_name", "Судья"), ("incoming_number", "Входящий номер")], form_values={}, form_initially_dirty=False,
            source_documents=[], membership_packages=[], revisions=[], revision_total=0,
            conflict_rows=[], conflict_values={}, error="", notice="", debtor_options_url="/debtors",
            bind_debtor_url="/bind", court_lookup_url="/court", practitioner_options_url="/practitioners",
            appointment_source_values={"doc_date": "20.11.2026", "hearing_date": "30.11.2026"},
            printing_plan=[{"id": "extract", "label": "Выписка из протокола"},
                           {"id": "refusal_cover", "label": "Письмо об отказе"}],
        )
        context.update(overrides)
        return env.from_string(path.read_text()).render(**context)

    def test_ordered_editor_keeps_debtor_binding_outside_assignment_save(self):
        parser = _FormParser()
        parser.feed(self.render_editor())
        self.assertFalse(parser.nested_forms)
        names = [name for form, name in parser.controls if form == "assignment-edit-form"]
        ordered = ["case_number", "case_date", "arbitration_court", "next_hearing", "workflow_mode", "applicant",
                   "practitioner_reference", "practitioner_appointment_date", "outgoing_number", "incoming_number", "protocol_number", "protocol_item_number",
                   "protocol_date", "publication", "archive", "refusal", "comments"]
        positions = [names.index(name) for name in ordered]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(len(names), len(set(names)))
        self.assertNotIn("debtor_card_id", names)
        self.assertIn(("applicant-debtor-bind", "debtor_card_id"), parser.controls)

    def test_refusal_keeps_readonly_act_dates_and_honest_saved_output_plan(self):
        rendered = self.render_editor()
        self.assertIn("20.11.2026", rendered)
        self.assertIn("30.11.2026", rendered)
        self.assertIn('data-print-form="extract"', rendered)
        self.assertIn('data-print-form="refusal_cover"', rendered)
        self.assertIn('href="/assignment_documents_page">Открыть комплект', rendered)
        self.assertNotIn("приложить действующее согласие", rendered)
        self.assertIn('data-normal-workflow', rendered)
        self.assertIn('data-unsaved-guard', rendered)
        flags = rendered.split('<summary>Публикация, архив и отказ</summary>', 1)[1].split('</details>', 1)[0]
        self.assertIn('id="assignment-publication"', flags)
        self.assertIn('id="assignment-archive"', flags)
        self.assertIn('id="assignment-refusal"', flags)
        self.assertEqual(flags.count('data-workflow-flag disabled'), 2)
        self.assertIn('name="publication">', flags)
        private = self.render_editor(form_values={"publication": "0"})
        self.assertIn('<option value="0" selected>Нет</option>', private)

    def test_conflicting_reference_and_name_are_applied_together(self):
        rendered = self.render_editor(
            error="conflict",
            conflict_rows=[("practitioner", "Арбитражный управляющий", "Первый АУ", "Второй АУ")],
            conflict_values={"practitioner_reference": "52", "practitioner": "Второй АУ"},
        )
        self.assertIn('id="assignment-practitioner-conflict" data-reference="52" data-name="Второй АУ"', rendered)
        self.assertIn('role="combobox"', rendered)
        self.assertNotIn("Связанная карточка управляющего", rendered)

    def ready_editor(self):
        scope = "a" * 64
        draft = SimpleNamespace(
            id=91, status="ready_for_review", version=2, source_role="debtor", source_task_id=None,
            debtor_card_id=17, debtor_card=SimpleNamespace(
                id=17, display_name="Должник Тестовый", entity_kind="person", source_task_id=None,
            ),
            case_number="А40-123/2099", values={"workflow_mode": "refusal", "case_date": "09.12.2099"},
        )
        rendered = self.render_editor(
            draft=draft, statuses={"ready_for_review": "Готово"},
            registry=SimpleNamespace(scope=scope, docket=draft.case_number, groups={}),
        )
        return draft, scope, rendered

    def test_docket_conflict_is_a_temporary_review_link_and_check_choices_need_a_click(self):
        draft, scope, rendered = self.ready_editor()
        url = "https://sroarbitr.sro-service.ru/register/assignment_card.aspx?id=11111111-1111-1111-1111-111111111111"
        detail = "Назначение уже есть в СРОАрбитре. Сверьте номер протокола."
        calls = []

        def respond(route):
            if route.request.url.endswith("/assignment"):
                route.fulfill(content_type="text/html; charset=utf-8", body=rendered)
            elif route.request.url.endswith("/assignment_bindings"):
                calls.append(route.request.post_data_json)
                if len(calls) == 3:
                    route.fulfill(status=409, json={"detail": "Проверьте номер дела.", "url": url})
                elif len(calls) == 4:
                    route.fulfill(json={"result": "choose", "token": "proof", "courts": ["/court1", "/court2"],
                                        "addresses": ["", ""], "outgoing": [],
                                        "incoming": [dict(url="/document", number="13", registration="31",
                                                          debtor="Тестов И.П.", incomplete=True)]})
                elif len(calls) == 6:
                    route.fulfill(json={"result": "existing", "url": url})
                else:
                    route.fulfill(status=409, headers={"X-Assignment-Outcome": "conflict"},
                                  json={"detail": detail, "url": url})
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.route("**/*", respond)
            page.goto("http://127.0.0.1/assignment")
            page.add_script_tag(path=Path(__file__).parents[1] / "app/web/static/staff-controls.js")
            save = page.locator("#assignment-bind")
            verify = page.locator("#assignment-verify-save")
            conflict = page.locator("#assignment-sro-conflict")
            record = page.locator("#assignment-sro-record")
            docket = page.locator("#assignment-case-number")
            save.click()
            expect(conflict).to_be_visible()
            expect(conflict).to_have_text("Сверить карточку в СРО ↗")
            expect(conflict).to_have_attribute("href", url)
            expect(page.locator("#assignment-progress")).to_have_text("Требует сверки")
            expect(page.locator("#assignment-bind-status")).to_have_text(detail)
            expect(record).to_be_hidden()
            expect(page.locator("#assignment-package")).to_have_attribute("href", "/assignment_documents_page")
            expect(save).to_be_hidden()
            expect(verify).to_be_enabled()
            docket.fill("А40-456/2099")
            docket.fill(draft.case_number)
            expect(conflict).to_be_hidden()
            self.assertIsNone(conflict.get_attribute("href"))
            verify.click()
            expect(conflict).to_be_visible()
            verify.click()
            expect(page.locator("#assignment-bind-status")).to_have_text("Проверьте номер дела.")
            expect(conflict).to_be_hidden()
            self.assertIsNone(conflict.get_attribute("href"))
            verify.click()
            expect(save).to_be_visible()
            page.get_by_label("Запись 2").check()
            save.click()
            expect(page.locator("#assignment-bind-status")).to_have_text("Выберите входящий документ.")
            page.get_by_label("Тестов И.П. · Сверьте должника и дело").check()
            self.assertEqual([call["action"] for call in calls], ["submit", "check", "check", "check"])
            save.click()
            expect(conflict).to_be_visible()
            self.assertEqual(calls[-1], {"scope": scope, "employee": 7, "action": "submit", "token": "proof",
                                         "court": 1, "incoming": 0, "confirm_outgoing": False})
            verify.click()
            expect(record).to_be_visible()
            expect(conflict).to_be_hidden()
            self.assertIsNone(conflict.get_attribute("href"))
            expect(save).to_be_hidden()
            browser.close()

    def test_staff_can_repeat_a_read_only_save_check_after_reopening(self):
        draft, scope, rendered = self.ready_editor()
        calls = []
        saved_url = "https://sroarbitr.sro-service.ru/register/assignment_card.aspx?id=11111111-1111-1111-1111-111111111111"
        first = dict(url="/document1", number="11", registration="17/1", date="14.12.2099", document_date="12.12.2099",
                     debtor="Должник Тестовый", incomplete=False)
        second = dict(first, url="/document2", registration="17/2", document_date="13.12.2099")

        def respond(route):
            if route.request.url.endswith("/assignment"):
                route.fulfill(content_type="text/html; charset=utf-8", body=rendered)
            elif route.request.url.endswith("/assignment_bindings"):
                calls.append(route.request.post_data_json)
                if len(calls) == 1:
                    route.fulfill(status=409, headers={"X-Assignment-Outcome": "uncertain"},
                                  json={"detail": "Результат не подтверждён."})
                elif len(calls) == 2:
                    route.fulfill(json={"result": "existing", "url": saved_url})
                elif len(calls) == 3:
                    route.fulfill(json={"result": "choose", "token": "test-proof",
                                        "courts": ["/court1", "/court2"], "addresses": ["Тестовая улица", ""],
                                        "incoming": [first, second], "outgoing": [
                                            dict(first, number="", incomplete=True, debtor="", link_basis="act"),
                                            dict(second, number="41", link_basis="debtor"),
                                            dict(second, number="41", debtor="", incomplete=True, link_basis="debtor"),
                                            dict(first, number="41", date="09.12.2099", incomplete=True, link_basis=""),
                                        ]})
                elif len(calls) == 5:
                    route.abort()
                else:
                    route.fulfill(json={"result": "saved", "url": saved_url})
            else:
                route.abort()

        script = Path(__file__).parents[1] / "app/web/static/staff-controls.js"
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.route("**/*", respond)
            verify = page.get_by_role("button", name="Сверить сохранение")
            feedback = page.locator("#assignment-bind-status")
            progress = page.locator("#assignment-progress")
            save = page.get_by_role("button", name="Сохранить назначение в СРО", exact=True)
            for expected in ("Результат не подтверждён", "Реквизиты и связи совпадают"):
                page.goto("http://127.0.0.1/assignment")
                page.add_script_tag(path=script)
                verify.click()
                expect(feedback).to_contain_text(expected)
                expect(save).to_be_hidden()
                expect(page.locator("#assignment-confirm, #assignment-sro-shot")).to_have_count(0)
            expect(progress).to_have_text("Уже есть в СРО")
            page.reload()
            page.add_script_tag(path=script)
            save.click()
            expect(page.locator("#assignment-choices")).to_contain_text("Тестовая улица")
            save.click()
            expect(feedback).to_contain_text("Выберите запись суда")
            page.get_by_label("Запись 2").check()
            save.click()
            expect(feedback).to_contain_text("Выберите входящий документ")
            page.get_by_label("№ 11 · документ от 13.12.2099 · регистрация № 17/2 от 14.12.2099 · Должник Тестовый").check()
            save.click()
            expect(feedback).to_contain_text("Выберите исходящий документ")
            outgoing = page.locator("#assignment-outgoing-choices")
            exact_act = "Совпало определение от 09.12.2099 по делу А40-123/2099"
            expect(outgoing.locator("strong")).to_have_text([
                exact_act, "Совпал должник · Должник Тестовый", "Совпал ИНН должника", "Связь не подтверждена",
            ])
            expect(outgoing.locator("label").first).to_contain_text(
                "Номер не указан · документ от 12.12.2099 · регистрация № 17/1 от 14.12.2099")
            first_outgoing = page.get_by_label(exact_act)
            first_outgoing.check()
            save.click()
            expect(feedback).to_contain_text("Подтвердите исходящий документ")
            confirm = page.get_by_label("Подтверждаю, что документ")
            confirm.check()
            page.get_by_label("Совпал должник · Должник Тестовый").check()
            expect(confirm).to_be_hidden()
            first_outgoing.check()
            expect(confirm).not_to_be_checked()
            confirm.check()
            save.click()
            expect(feedback).to_contain_text("Назначение сохранено и проверено")
            expect(progress).to_have_text("Сохранено в СРО")
            expect(page.locator("#assignment-sro-record")).to_have_attribute("href", saved_url)
            expect(page.locator("#assignment-package")).to_have_attribute(
                "href", "http://127.0.0.1/assignment_documents_page?collecting=1")
            expect(save).to_be_hidden()
            page.reload()
            page.add_script_tag(path=script)
            save.click()
            expect(progress).to_have_text("Требует сверки")
            expect(feedback).to_contain_text("Сверить сохранение")
            expect(save).to_be_hidden()
            expect(verify).to_be_enabled()
            expect(page.locator("#assignment-sro-record")).to_be_hidden()
            expect(page.locator("#assignment-case-number")).to_have_value(draft.case_number)
            browser.close()

        check = {"action": "check", "scope": scope, "token": "", "employee": 7}
        direct = dict(check, action="submit")
        self.assertEqual(calls, [check, check, direct, dict(direct, token="test-proof", court=1, incoming=1,
                                                            outgoing=0, confirm_outgoing=True), direct])
