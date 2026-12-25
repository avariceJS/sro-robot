from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from jinja2 import DictLoader, Environment
from playwright.sync_api import sync_playwright
from starlette.datastructures import URL

from app.db.models import TaskStatus
from app.api.review_conflicts import _review_context
from app.services.kad_import import ACT_DATE_MISMATCH
from app.web.templates import templates


class ReviewCandidateTemplateTests(unittest.TestCase):
    def test_recovery_without_manual_annotation_in_the_review_viewer(self):
        from io import BytesIO
        from PIL import Image
        from app.services.review_highlights import page_highlights

        root = Path(__file__).parents[1] / "app/web/static"
        data = {"last_name": "Иванов", "first_name": "Иван", "middle_name": "Иванович", "address": "Макет"}
        card = {k: {"value": v} for k, v in data.items()}
        text = "Должник Иванов Иван Иванович. Должник Иванов Иван Иванович."
        lines = [[dict(text=w, x=i / 10, y=.25, width=.09, height=.03) for i, w in enumerate(text.split())]]
        markup = templates.env.get_template("review.html").render(
            task=SimpleNamespace(id=1, status=TaskStatus.needs_review, scenario="person_card",
                                 document=True, recognized=card, browser_decision=""),
            fields=[dict(attr=k, title=k, value=v, required=False, source_boxes=[]) for k, v in data.items()],
            TaskStatus=TaskStatus, document_preview_kind=".pdf", review_token="current",
            request=SimpleNamespace(query_params={}, url=URL("/tasks/1")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
        )
        png = BytesIO()
        Image.new("RGB", (500, 500), "white").save(png, "PNG")

        def respond(route):
            if route.request.url.endswith("/review"):
                route.fulfill(content_type="text/html", body=markup)
            elif "raster=1" not in route.request.url:
                route.abort()
            elif route.request.headers.get("x-document-frame"):
                self.assertEqual(route.request.headers["x-review-token"], "current")
                route.fulfill(json={"lines": lines, "rotation": 0, "marks": page_highlights(lines, card, 1)})
            else:
                route.fulfill(content_type="image/png", body=png.getvalue(),
                              headers={"X-Document-Frame": "a" * 64, "X-Document-Page-Count": "1"})

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, viewport={"width": 1500, "height": 950})
            page.set_default_timeout(4000)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/*", respond)
            page.goto("http://127.0.0.1/review")
            page.add_style_tag(path=root / "app.css")
            for script in ("field-source.js", "document-text.js", "staff-controls.js"):
                page.add_script_tag(path=root / script)
            arrows = page.locator(".source-pointer-hit")
            arrows.nth(2).wait_for(state="attached")
            self.assertEqual(arrows.count(), 3)
            self.assertEqual(page.locator("[data-source-place]").count(), 0)
            self.assertNotIn("Обведите", page.locator("body").inner_text())
            self.assertEqual(page.locator("#address").input_value(), data["address"])
            page.locator("#address").fill("Изменено")
            self.assertEqual(arrows.count(), 3)
            page.locator("#last_name").fill("Изменено")
            self.assertEqual(arrows.count(), 2)
            self.assertFalse(errors)
            browser.close()

    @staticmethod
    def queue_fixture():
        from datetime import datetime, timezone
        from app.services.bulk import KAD_STAGES

        root = Path(__file__).parents[1] / "app/web/static"
        acts = [dict(task_id=i, stage="review", status="К сверке", review=True,
                     case_number=f"А40-{i:05d}/2099", participant=f"Тестов Иван Иванович {i}",
                     received_at=datetime(2099, 1, 15, 9, 20, tzinfo=timezone.utc),
                     card_url="https://kad.arbitr.ru/Card/" + "a" * 36) for i in range(1, 31)]
        acts[-1].update(participant="Семёнов Антон Петрович", stage="processing", status="В работе", review=False)
        acts[1].update(stage="local", status="Сохранено у нас", review=False, card_id=12, assignment_id=34)
        acts[2].update(stage="saved", status="Сохранено в СРО", review=False, card_id=23, assignment_id=45,
                       saved_url="https://synthetic.invalid/register/person_card.aspx?id=1")
        url = "http://office.test/intake-history?source=kad"
        context = dict(
            request=SimpleNamespace(query_params={"source": "kad"}, url=URL(url)),
            url_for=lambda name, **kw: URL("/static/" + kw["path"].lstrip("/") if name == "static"
                                         else "/tasks/" + str(kw.get("task_id", 1))),
            user=SimpleNamespace(id=1, full_name="Сотрудник"), page=1, pages=1, view="all",
            stages=KAD_STAGES, totals={**dict.fromkeys(KAD_STAGES, 0), "all": 30, "review": 27, "processing": 1,
                                       "local": 1, "saved": 1},
            acts=acts, revision="abc",
        )
        return root, url, context

    def test_compact_queue_filters_and_refreshes_without_interrupting_staff(self):
        from urllib.parse import urlsplit

        root, url, context = self.queue_fixture()
        acts = context["acts"]
        markup = templates.env.get_template("kad_intake_history.html").render(context)
        acts[-1].update(stage="review", status="К сверке", review=True)
        context["totals"].update(review=28, processing=0)
        updated = templates.env.get_template("_kad_receipts.html").render(context)
        polls = []

        def respond(route):
            path = urlsplit(route.request.url).path
            if path.startswith("/static/") and (root / path[8:]).is_file():
                route.fulfill(path=root / path[8:])
            elif path == "/intake-history":
                if route.request.headers.get("hx-request"):
                    polls.append(route.request.headers.get("x-queue-version"))
                    route.fulfill(content_type="text/html", body=updated)
                else:
                    route.fulfill(content_type="text/html", body=markup.replace("every 8s", "every 200ms"))
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block", viewport={"width": 1366, "height": 768})
            page.set_default_timeout(4000)
            page.route("**/*", respond)
            page.goto(url)
            field = page.locator("#kad-filter")
            field.focus()
            rows = page.locator("#kad-receipts tbody tr:visible")
            self.assertEqual(rows.count(), 30)
            self.assertLessEqual(max(rows.evaluate_all("rows => rows.map(row => row.offsetHeight)")), 50)
            self.assertTrue(page.locator("[data-review-sequence]").is_visible())
            self.assertEqual(rows.nth(2).locator("[data-group=saved]").get_attribute("href"), acts[2]["saved_url"])
            self.assertIsNone(page.locator(".app-nav a[aria-current]").get_attribute("target"))
            field.fill("A40–00030")
            self.assertEqual(rows.count(), 1)
            self.assertFalse(page.locator("[data-review-sequence]").is_visible())
            field.fill("семенов")
            page.wait_for_timeout(350)
            self.assertEqual(polls, [])
            self.assertIn("В работе", rows.inner_text())
            page.locator("h1").click()
            rows.filter(has_text="К сверке").wait_for()
            self.assertEqual(polls, ["abc"])
            self.assertEqual(field.input_value(), "семенов")
            field.fill("несуществующий")
            self.assertTrue(page.locator("#kad-filter-empty").is_visible())
            field.fill("")
            self.assertEqual(rows.count(), 30)
            self.assertTrue(page.locator("[data-review-sequence]").is_visible())
            page.set_viewport_size({"width": 390, "height": 844})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            self.assertLessEqual(rows.first.bounding_box()["width"], 390)
            page.locator("#app-nav-toggle").click()
            page.get_by_role("link", name="Сверка", exact=True).click()
            self.assertEqual(len(page.context.pages), 1)
            self.assertEqual(page.url, url)
            browser.close()

    def test_queue_search_never_inherits_a_previous_polls_query_or_page(self):
        from urllib.parse import parse_qs, urlsplit

        root, url, context = self.queue_fixture()
        context.update(page=2, pages=2, total=60, query="А40")
        context["totals"]["all"] = 60
        markup = templates.env.get_template("kad_intake_history.html").render(context)
        requests = []

        def respond(route):
            path = urlsplit(route.request.url).path
            if path.startswith("/static/") and (root / path[8:]).is_file():
                route.fulfill(path=root / path[8:])
            elif path == "/intake-history" and route.request.method == "POST":
                body = parse_qs(route.request.post_data)
                requests.append((body, route.request.headers.get("x-queue-version")))
                context.update(page=1, query=body["kad_search"][0])
                if len(requests) == 2:
                    context.update(pages=1, total=1, acts=context["acts"][-1:])
                response = templates.env.get_template("_kad_receipts.html").render(context)
                route.fulfill(content_type="text/html", body=response)
            elif path == "/intake-history":
                route.fulfill(content_type="text/html", body=markup)
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.set_default_timeout(4000)
            page.route("**/*", respond)
            page.goto(url)
            page.get_by_role("button", name="Назад", exact=True).click()
            page.get_by_text("Страница 1 из 2").wait_for()
            page.locator("#kad-lookup").fill("Семёнов")
            page.locator("#kad-lookup").press("Enter")
            page.get_by_text("Найдено дел: 1", exact=True).wait_for()
            self.assertEqual(requests, [({"kad_search": ["А40"], "page": ["1"]}, None),
                                        ({"kad_search": ["Семёнов"]}, None)])
            self.assertEqual(page.url, url)
            self.assertEqual(page.locator("#kad-receipts tbody tr").count(), 1)
            self.assertFalse(page.locator("[data-review-sequence],.kad-export-page").count())
            browser.close()

    def test_staff_polling_waits_for_a_visible_tab(self):
        root = Path(__file__).parents[1] / "app/web/static"
        requests = []

        def respond(route):
            path = route.request.url.rsplit("/", 1)[-1]
            if path == "office":
                route.fulfill(content_type="text/html", body="""
                    <p id="poll-warning" hidden>Stale status</p>
                    <button hx-get="/manual" hx-swap="none">Check now</button>
                    <section id="status" hx-get="/status" hx-trigger="load, every 100ms">Working</section>
                """)
            elif path in ("manual", "status"):
                requests.append(path)
                route.fulfill(status=286 if path == "status" else 200, body="Done")
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.route("**/*", respond)
            page.goto("http://127.0.0.1/office")
            page.evaluate("Object.defineProperty(document, 'hidden', { value: true, configurable: true })")
            page.add_script_tag(path=root / "staff-controls.js")
            page.add_script_tag(path=root / "htmx.min.js")
            page.get_by_role("button", name="Check now").click()
            page.wait_for_timeout(350)
            self.assertEqual(requests, ["manual"])
            page.evaluate("delete document.hidden")
            page.wait_for_function("document.querySelector('#status').textContent === 'Done'")
            self.assertEqual(requests, ["manual", "status"])
            browser.close()

    def test_person_review_has_explicit_direct_save_instead_of_photo_confirmation(self):
        task = SimpleNamespace(
            id=16, status=TaskStatus.approved, scenario="person_card", document=None,
            approved_by_id=1, browser_decision="", preview_mode="live_session", recognized={},
            screenshots=[], preview_destination={},
        )
        for enabled in (False, True):
            html = templates.env.get_template("review.html").render(
                task=task, TaskStatus=TaskStatus, fields=[], user=SimpleNamespace(id=1),
                request=SimpleNamespace(query_params={}, url=URL("/tasks/16")),
                url_for=lambda *_args, **_kwargs: URL("/synthetic"),
                ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
                direct_save_available=enabled, approval_current=True,
            )
            self.assertEqual('name="save_to_sro"' in html, enabled)
            self.assertEqual('name="save_and_exit"' in html, enabled)
            self.assertNotIn('под снимками', html)
            self.assertNotIn('name="save_address_only"', html)

    def test_possible_duplicate_offers_registry_before_explicit_save(self):
        task = SimpleNamespace(
            id=16, status=TaskStatus.writing, scenario="person_card", document=None,
            approved_by_id=1, browser_decision="preview_failed", preview_mode="live_session",
            recognized={}, screenshots=[], preview_destination={}, error="duplicate",
        )
        html = templates.env.get_template("review.html").render(
            task=task, TaskStatus=TaskStatus, fields=[], user=SimpleNamespace(id=1),
            request=SimpleNamespace(query_params={}, url=URL("/tasks/16")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
            direct_retry="retry", person_duplicate=True, submission="proof",
        )
        self.assertIn("/register/person_list.aspx", html)
        self.assertIn("Сверьте ФИО, дату рождения и ИНН", html)
        self.assertIn("Проверить и сохранить в СРО", html)
        self.assertNotIn("Попробовать снова", html)

    def test_reviewed_source_links_to_the_current_card_without_repeating_approval(self):
        context = dict(
            task=SimpleNamespace(id=16, status=TaskStatus.approved, scenario="person_card", document=None,
                                 approved_by_id=1, browser_decision="", preview_mode="live_session", recognized={},
                                 screenshots=[], preview_destination={}),
            request=SimpleNamespace(query_params={}, url=URL("/tasks/16?intake=5")),
            url_for=lambda name, **kw: URL("/" + name), user=SimpleNamespace(id=1), review_intake_query="5",
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None), TaskStatus=TaskStatus,
            fields=[dict(attr="last_name", value="Макетов", title="Фамилия", warning="")], approval_current=True,
            internal_card=SimpleNamespace(id=3, preparation_state="reviewed"),
            internal_assignment=SimpleNamespace(id=2, values={}),
        )
        template = templates.env.get_template("review.html")
        page = template.render(**context)
        self.assertIn("К заданиям загрузки", page)
        self.assertNotIn("status=needs_review", page)
        self.assertIn("Карточка должника", page)
        self.assertIn("Открыть назначение", page)
        self.assertIn("Данные при сверке", page)
        self.assertNotIn("Подтвердить только карточку", page)
        self.assertRegex(page, r'id="last_name"[^>]+disabled')
        self.assertIn('name="save_to_sro"', template.render(**context, direct_save_available=True))
        self.assertIn('name="prepare_assignment"', template.render(
            **{**context, "internal_assignment": SimpleNamespace(id=2, values={"_kad_prepared": True})}))
        self.assertIn("Подтвердить только карточку", template.render(**context, review_conflict_dirty=True))

    def test_company_review_offers_direct_save_before_and_after_internal_approval(self):
        from app.services.assignments import ENTITY_CARD_FIELDS

        root = Path(__file__).parents[1] / "app/web/static"
        task = SimpleNamespace(
            id=16, status=TaskStatus.needs_review, scenario="entity_review", document=None,
            approved_by_id=1, browser_decision="", preview_mode="live_session", recognized={},
            screenshots=[], preview_destination={},
        )
        context = dict(
            task=task, TaskStatus=TaskStatus, user=SimpleNamespace(id=1), direct_save_available=True,
            fields=[dict(attr="entity_kind", title="Тип", value="legal_entity", required=True,
                         choices=[("legal_entity", "Организация"), ("sole_proprietor", "ИП")]),
                    dict(attr="inn", title="ИНН", value="9900000000")],
            entity_card_fields=ENTITY_CARD_FIELDS, request=SimpleNamespace(query_params={}, url=URL("/tasks/16")),
            url_for=lambda name, **kwargs: URL("/" + name),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
        )
        template = templates.env.get_template("review.html")
        markup = template.render(**context, can_defer=True, pipeline=True)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True)
            page.set_content(markup)
            page.add_script_tag(path=root / "staff-controls.js")
            send = page.locator("[name=save_to_sro]")
            self.assertTrue(send.is_visible() and send.is_enabled())
            self.assertIn("return_to=next", send.get_attribute("formaction"))
            self.assertEqual(page.locator("#inn-note").count(), 0)
            page.select_option("#entity_kind", "sole_proprietor")
            self.assertTrue(send.is_hidden() and send.is_disabled())
            page.select_option("#entity_kind", "legal_entity")
            self.assertTrue(send.is_visible() and send.is_enabled())
            browser.close()
        task.status = TaskStatus.approved
        reviewed = template.render(**context, approval_current=True, submission_card=True,
                                   internal_card=SimpleNamespace(id=3, preparation_state="reviewed"))
        self.assertIn('name="save_to_sro"', reviewed)
        self.assertIn("Новая карточка организации", reviewed)
        self.assertNotIn("Новая карточка физлица", reviewed)

    def test_firm_choice_shows_both_names_and_posts_only_the_selected_action(self):
        task = SimpleNamespace(
            id=16, status=TaskStatus.writing, scenario="entity_review", document=None,
            approved_by_id=1, browser_decision="preview_failed", preview_mode="live_session", recognized={},
            screenshots=[], dry_run=True, error="Проверьте организацию",
            preview_destination={"submission": "nonce", "mode": "direct"},
        )
        context = dict(
            task=task, TaskStatus=TaskStatus, user=SimpleNamespace(id=1), fields=[], review_token="review",
            request=SimpleNamespace(query_params={}, url=URL("/tasks/16")),
            url_for=lambda name, **kwargs: URL("/" + name),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
        )
        choice = dict(local_name="ООО ТПО", local_ogrn="1000000000001", inn="9900000000", ogrn="",
                      full_name="Тестовое предприятие <Образец>", short_name="ООО Тест",
                      token="proof", url="https://synthetic.invalid/firm")
        template = templates.env.get_template("review.html")
        markup = template.render(**context, direct_retry="lookup", firm_choice=choice)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True)
            page.set_content(markup)
            panel = page.locator("#sro-preview")
            text = panel.inner_text()
            for item in (choice["local_name"], choice["inn"], choice["local_ogrn"], choice["full_name"],
                         choice["short_name"], "ОГРН не указан"):
                self.assertIn(item, text)
            self.assertEqual(panel.locator("a").get_attribute("href"), choice["url"])
            self.assertNotIn(task.error, text)
            self.assertNotIn("Сохранить", text)
            for label, token in (("Это та же организация", {"firm_token": "proof"}), ("Сверить по ИНН ещё раз", {})):
                button = panel.get_by_role("button", name=label)
                self.assertTrue(button.is_visible())
                self.assertEqual(button.evaluate("b => Object.fromEntries(new FormData(b.form, b))"),
                                 {"nonce": "nonce", "review_token": "review", "employee": "1", **token})
            browser.close()
        task.error = "ОГРН организаций различаются"
        conflict = template.render(**context, direct_retry="lookup")
        self.assertIn(task.error, conflict)
        self.assertNotIn("Это та же организация", conflict)
        self.assertNotIn("сохранит карточку", conflict)
        task.error = task.browser_decision = ""
        task.preview_destination["lookup_only"] = True
        pending = template.render(**context)
        self.assertIn("Сверяем организацию по ИНН", pending)
        self.assertNotIn("сохраняем карточку", pending)

    def test_missing_inn_allows_name_search_without_masking_source_warning(self):
        root = Path(__file__).parents[1] / "app/web/static"
        task = SimpleNamespace(
            id=16, status=TaskStatus.needs_review, scenario="person_card", document=None,
            browser_decision="", preview_mode="live_session", recognized={"_kad_source_v1": {
                "caseNumber": "А41-12345/2099", "candidates": [],
            }}, screenshots=[], preview_destination={},
        )
        markup = templates.env.get_template("review.html").render(
            task=task, TaskStatus=TaskStatus, user=SimpleNamespace(id=1), direct_save_available=True,
            fields=[dict(attr="inn", title="ИНН", value="", required=False,
                         warning="Принадлежность реквизита противоречива: он указан у назначенного управляющего")],
            request=SimpleNamespace(query_params={}, url=URL("/tasks/16")), can_defer=True,
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
        )
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True)
            page.set_content(markup)
            page.add_style_tag(path=root / "app.css")
            page.add_script_tag(path=root / "staff-controls.js")
            send = page.locator("[name=save_to_sro]")
            draft = page.locator("[name=defer_kad]")
            self.assertTrue(draft.is_visible() and draft.is_enabled())
            self.assertIn("return_to=next", draft.get_attribute("formaction"))
            self.assertTrue(page.locator("[name=save_and_exit]").is_enabled())
            self.assertTrue(page.locator("[name=prepare_assignment]").is_visible())
            self.assertTrue(send.is_enabled())
            self.assertIn("по ФИО", page.locator("[data-inn-note]").inner_text())
            for value, valid in (("990000000042", False), ("990-000 000041", True), ("", True)):
                page.fill("#inn", value)
                self.assertEqual(send.is_enabled(), valid)
                self.assertEqual(page.locator("[data-inn-note]").is_hidden(), valid and bool(value))
                self.assertEqual(page.locator("#inn").get_attribute("aria-invalid"), str(not valid).lower())
                self.assertTrue(page.get_by_text("Реквизит также указан у управляющего", exact=False).is_visible())
            browser.close()

    def test_person_preview_album_moves_between_two_cropped_images(self):
        root = Path(__file__).parents[1] / "app/web/static"
        task = SimpleNamespace(
            id=16, status=TaskStatus.awaiting_preview, scenario="person_card", document=None,
            approved_by_id=1, browser_decision="", preview_mode="live_session", recognized={},
            screenshots=["general.png", "two_person_address_saved.png"],
            preview_destination={"submission": "test", "mode": "manual", "address_write": "verified",
                                 "address_receipt": {"row_count": "1", "row_sha256": "a" * 64}},
        )
        html = templates.env.get_template("review.html").render(
            task=task, TaskStatus=TaskStatus, fields=[], user=SimpleNamespace(id=1),
            request=SimpleNamespace(query_params={}, url=URL("/tasks/16")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
            submission_has_address=True, preview_can_save=True,
        )
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True)
            page.set_content(html)
            page.add_style_tag(path=root / "app.css")
            page.add_script_tag(path=root / "staff-controls.js")
            album = page.locator("#sro-shot-album")
            main, address = (album.locator("[data-shot-slide]").nth(i) for i in range(2))
            previous = album.get_by_role("button", name="Предыдущий снимок")
            next_shot = album.get_by_role("button", name="Следующий снимок")
            self.assertTrue(main.is_visible())
            self.assertEqual(album.locator("[data-shot-title]").inner_text(), "Общая информация")
            self.assertFalse(address.is_visible())
            self.assertEqual(previous.get_attribute("aria-disabled"), "true")
            next_shot.click()
            self.assertEqual(album.locator("[data-shot-title]").inner_text(), "Контакты")
            self.assertTrue(address.is_visible())
            self.assertFalse(main.is_visible())
            next_shot.press("ArrowLeft")
            self.assertTrue(main.is_visible())
            next_shot.click()
            previous.click()
            self.assertTrue(main.is_visible())
            self.assertFalse(address.is_visible())
            self.assertTrue(page.get_by_role("button", name="Сохранить", exact=True).is_visible())
            self.assertTrue(page.get_by_role("button", name="Закрыть без сохранения основной формы").is_visible())
            browser.close()

    def test_failed_registration_never_reuses_previous_editor_photo(self):
        task = SimpleNamespace(
            id=16, status=TaskStatus.awaiting_preview, scenario="person_card", document=None,
            approved_by_id=1, browser_decision="preview_failed", preview_mode="live_session", recognized={},
            screenshots=["one_person_general_review.png", "two_person_address_filled.png"],
            preview_destination={"submission": "test", "mode": "manual", "address_write": "started",
                                 "native_address_preview": True, "prior_address_attempt": {"kind": "actual"}},
        )
        html = templates.env.get_template("review.html").render(
            task=task, TaskStatus=TaskStatus, fields=[], user=SimpleNamespace(id=1),
            request=SimpleNamespace(query_params={}, url=URL("/tasks/16")),
            url_for=lambda name, **kw: URL("/synthetic/" + str(kw.get("index", ""))),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
            submission_has_address=True, submission_resume=True,
        )
        self.assertIn('alt="Общая информация"', html)
        self.assertNotIn('src="/synthetic/1"', html)
        self.assertNotIn("sro-shot-album", html)
        self.assertNotIn("Сохранить только адрес", html)

    def test_unconfirmed_registration_has_one_warning_and_no_main_save(self):
        task = SimpleNamespace(
            id=16, status=TaskStatus.awaiting_preview, scenario="person_card", document=None,
            approved_by_id=1, browser_decision="", preview_mode="live_session", recognized={},
            screenshots=["general.png", "two_person_address_postback.png"],
            preview_destination={"submission": "test", "mode": "manual", "address_write": "started",
                                 "prior_address_attempt": {"kind": "actual"}},
        )
        html = templates.env.get_template("review.html").render(
            task=task, TaskStatus=TaskStatus, fields=[], user=SimpleNamespace(id=1),
            request=SimpleNamespace(query_params={}, url=URL("/tasks/16")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
            submission_has_address=True, preview_can_save=True,
        )
        self.assertEqual(html.count("Запись адреса не подтверждена."), 1)
        self.assertNotIn("фактический адрес", html)
        self.assertNotIn('name="decision" value="save"', html)
        self.assertIn('name="decision" value="close"', html)

    def test_kad_save_and_open_uses_the_review_form_even_when_chrome_is_available(self):
        task = SimpleNamespace(
            id=16, status=TaskStatus.needs_review, scenario="person_card", document=None,
            approved_by_id=None, browser_decision="", recognized={"_kad_source_v1": {
                "provider": "kad.arbitr.ru", "caseNumber": "А99-123/2099", "candidates": [],
            }},
        )
        context = dict(
            task=task, TaskStatus=TaskStatus, fields=[], user=SimpleNamespace(id=1),
            request=SimpleNamespace(query_params={}, url=URL("/tasks/16")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
            open_sro_form_available=True, review_token="current",
        )
        template = templates.env.get_template("review.html")
        page = template.render(**{**context, "open_sro_form_available": False},
                               direct_save_available=True, pipeline=True,
                               kad_check={"focus": ["адрес"], "second": "Есть расхождения",
                                          "differences": ["address"]})
        form = page.split('id="review-form"')[1].split('</form>')[0]
        self.assertEqual(form.count("return_to=next"), 3)
        for action in ("Сохранить у нас", "Сохранить в СРО", "Отложить", "перейти к следующему", "Сверьте адрес"):
            self.assertIn(action, form)
        self.assertNotIn("Открыт следующий", page)
        task.recognized["doc_type"] = {"value": "определение"}
        notice = {"task": 15, "result": "test", "record_id": 7}
        advanced = template.render(**context, pipeline=True, kad_notice=notice, training_active=lambda: True,
                                   kad_check={"focus": ["адрес"]})
        self.assertIn('href="/test-registry/7"', advanced)
        self.assertIn('href="/tasks/15"', advanced)
        self.assertIn("Предыдущая карточка сохранена в тестовом СРОАрбитре", advanced)
        self.assertIn("Открыто следующее определение", advanced)
        self.assertIn("Дело А99-123/2099", advanced)
        self.assertIn("В новом документе сверьте адрес.", advanced)
        self.assertNotIn("Открыто следующее", template.render(**context, pipeline=True,
                                                             kad_notice={**notice, "task": task.id}))
        queued = template.render(**context, pipeline=True, kad_notice={"task": 15, "result": "queued"})
        self.assertIn("передано на сохранение", queued)
        self.assertNotIn("kad-saved", queued)
        self.assertIn("Открыть последнее задание по акту №17", template.render(**context, newer_kad_review=17))
        self.assertNotIn("предыдущий результат", template.render(**context))
        for staged in (None, SimpleNamespace(id=9, values={"_kad_prepared": True})):
            html = template.render(**context, internal_assignment=staged)
            form = html.split('id="review-form"')[1].split('</form>')[0]
            self.assertEqual(form.count('name="prepare_assignment"'), 1)
            self.assertIn("Сохранить и открыть назначение", form)
            self.assertEqual(form.count('name="save_and_exit"'), 1)
            self.assertEqual(form.count('name="open_sro_form"'), 1)
            self.assertNotIn(">Открыть назначение</a>", html)
            self.assertIn("резолютивную часть", form)
        task.recognized["_kad_source_v1"]["selectionReason"] = "office_pdf_inspection"
        generic = template.render(**context, internal_assignment=staged)
        self.assertIn("Проверьте резолютивную часть PDF", generic)
        evidenced = SimpleNamespace(id=9, values={"_kad_prepared": True,
                                                "_appointment_source_values": {"doc_date": "10.02.2099"}})
        proposal = template.render(**context, internal_assignment=evidenced, appointment_source_available=True)
        self.assertNotIn("Проверьте резолютивную часть PDF", proposal)
        self.assertEqual(proposal.count('name="prepare_assignment"'), 1)
        for linked in (dict(previous_kad_assignment=8), dict(internal_assignment=SimpleNamespace(id=9, values={})),
                       dict(review_conflict=True), dict(matching_debtor=SimpleNamespace(id=5))):
            self.assertNotIn('name="prepare_assignment"', template.render(**context, **linked))
        task.status = TaskStatus.approved
        task.approved_by_id = 1
        matching = template.render(**context, approval_current=True, matching_act_check=True,
                                   matching_debtor=SimpleNamespace(id=5, display_name="Макетова"))
        self.assertIn("Сверьте должника и основание", matching)
        self.assertIn('name="reuse_reviewed_debtor"', matching)
        duplicate = template.render(**context, approval_current=True, internal_card_error="duplicate")
        self.assertIn("Выбрать карточку для назначения", duplicate)
        self.assertNotIn('name="prepare_assignment"', duplicate)
        sibling = template.render(**context, approval_current=True, internal_card_error="duplicate",
                                  related_kad_task=42, preparation_reason="possible_duplicate")
        self.assertIn("Сверить с другой версией", sibling)
        self.assertNotIn("Выбрать карточку для назначения", sibling)
        self.assertNotIn("Карточка с таким ИНН уже есть", sibling)
        self.assertNotIn('name="prepare_assignment"', sibling)
        starting = template.render(**context, approval_current=True, internal_card=SimpleNamespace(id=2),
                                   person_chrome_autostart="start", kad_blank_token="reviewed")
        self.assertIn('name="kad_blank_token" value="reviewed"', starting)
        self.assertIn("data-after-preview", starting)
        self.assertNotIn("Создать черновик назначения", starting)

    def test_one_person_action_uses_edits_or_resumes_the_prepared_form(self):
        task = SimpleNamespace(
            id=16, status=TaskStatus.approved, scenario="person_card", document=None,
            approved_by_id=1, browser_decision="", recognized={},
        )
        context = dict(
            task=task, TaskStatus=TaskStatus, fields=[], user=SimpleNamespace(id=1),
            request=SimpleNamespace(query_params={"internal_card": "duplicate"}, url=URL("/tasks/16")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
            internal_card_error="duplicate", open_sro_form_available=True,
            can_request_blank=True, approval_current=True, review_token="current",
        )
        template = templates.env.get_template("review.html")
        for matched in (None, SimpleNamespace(id=3, display_name="Макетова")):
            html = template.render(**context, matching_debtor=matched)
            self.assertEqual(html.count("Открыть бланк СРОАрбитра"), 1)
            self.assertIn('name="open_sro_form"', html.split('id="review-form"')[1].split('</form>')[0])
            self.assertNotIn("data-sro-person-preview", html)
            self.assertNotIn("Адрес появится", html)
            self.assertNotIn("Откроется новый бланк", html)
        other = template.render(**(context | {"can_request_blank": False, "user": SimpleNamespace(id=2)}))
        self.assertIn('data-sro-person-preview="/tasks/16/sro-person-preview"', other)
        self.assertIn("Просмотр записи в СРОАрбитре", other)
        self.assertEqual(other.count("Открыть бланк СРОАрбитра"), 1)
        self.assertNotIn("data-sro-person-autostart", other)
        for mode in ("start", "poll"):
            html = template.render(**context, person_chrome_autostart=mode)
            self.assertEqual(html.count("Открыть бланк СРОАрбитра"), 1)
            self.assertIn(f'data-sro-person-autostart="{mode}"', html)
            self.assertNotIn('name="open_sro_form"', html)
            self.assertNotIn("Каждое нажатие", html)
        task.status = TaskStatus.awaiting_preview
        task.browser_decision = "chrome_ready"
        ready = template.render(**context)
        self.assertEqual(ready.count("Открыть бланк СРОАрбитра"), 1)
        self.assertIn('data-sro-person-preview="/tasks/16/sro-person-preview"', ready)

    def test_failed_kad_review_returns_to_search_with_the_recognition_reason(self) -> None:
        template_text = (Path(__file__).parents[1] / "app/web/templates/review.html").read_text()
        template = Environment(loader=DictLoader({
            "base.html": "{% block content %}{% endblock %}",
            "review.html": template_text,
        }), autoescape=True).get_template("review.html")
        context = dict(
            task=SimpleNamespace(
                id=1, status=TaskStatus.failed, scenario="person_card", document=None,
                recognized={"_kad_source_v1": {"caseNumber": "А99-1234/2099", "candidates": [],
                                               "selectionReason": "employee_selected_visible_document"}},
                error="private diagnostic that must not be rendered",
            ),
            fields=[], TaskStatus=TaskStatus,
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(eligible=False),
            kad_failure_message=ACT_DATE_MISMATCH,
        )
        for registry, query in (("persons", "&amp;registry=persons"), ("mixed", "")):
            with self.subTest(registry=registry):
                rendered = template.render(**context, request=SimpleNamespace(query_params={"registry": registry}))
                self.assertIn(ACT_DATE_MISMATCH, rendered)
                self.assertIn(f'/synthetic?retry_kad_task=1{query}#kad-search">Вернуться к поиску в КАД', rendered)
                self.assertNotIn("Открыть новую загрузку", rendered)
                self.assertNotIn("private diagnostic", rendered)

    def test_partial_address_from_selected_candidate_is_displayed_without_prefill(self) -> None:
        template = templates.env.get_template("review.html")
        context = dict(
            task=SimpleNamespace(id=1, status=TaskStatus.approved, scenario="person_card", document=None),
            fields=[{"attr": "address", "title": "Адрес", "value": ""}],
            partial_address="г. Учебный, Учебная область <пример>",
            TaskStatus=TaskStatus, request=SimpleNamespace(query_params={}, url=URL("/tasks/1")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
        )
        rendered = template.render(**context)
        self.assertIn("Фрагмент адреса в акте. г. Учебный, Учебная область &lt;пример&gt;", rendered)
        self.assertRegex(rendered, r'<textarea [^>]*name="address" id="address"[^>]*></textarea>')
        self.assertNotIn('data-review-suggestion-copy="address"', rendered)
        pdf = template.render(**context, document_preview_kind=".pdf", partial_address_page=2)
        self.assertIn('data-review-source-page="2" href="/synthetic#page=2"', pdf)
        photo = template.render(**context, document_preview_kind=".heic", partial_address_page=2)
        self.assertNotIn("data-review-source-page", photo)

    def test_kad_receipt_describes_employee_choice_when_two_pdfs_share_a_date(self) -> None:
        template_text = (Path(__file__).parents[1] / "app/web/templates/review.html").read_text()
        template = Environment(loader=DictLoader({
            "base.html": "{% block content %}{% endblock %}",
            "review.html": template_text,
        }), autoescape=True).get_template("review.html")
        source = {
            "caseNumber": "А99-1234/2099",
            "actDate": "2099-07-07",
            "cardUrl": "https://example.test/card",
            "selectedUrl": "https://example.test/second.pdf",
            "selectionReason": "employee_selected_visible_document",
            "run_generation": 2,
            "reprocessed_from_task_id": 990,
            "run_reason": "changed_pdf",
            "candidates": [
                {"url": "https://example.test/first.pdf", "label": "Первый акт", "actDate": "2099-07-07"},
                {"url": "https://example.test/second.pdf", "label": "Второй акт", "actDate": "2099-07-07"},
            ],
        }
        context = dict(
            task=SimpleNamespace(
                id=1, status=TaskStatus.needs_review, scenario="person_card", document=None,
                recognized={"_kad_source_v1": source},
            ),
            fields=[], TaskStatus=TaskStatus,
            request=SimpleNamespace(query_params={}, url=URL("/tasks/1")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
            previous_kad_assignment=988,
            appointment_source_available=True,
            approval_current=True,
        )
        rendered = template.render(**context)
        self.assertIn('Дело А99-1234/2099</span>', rendered)
        self.assertRegex(rendered, r'(?s)<details id="review-document-menu"[^>]*>.*<summary class="btn" data-variant="outline">О документе</summary>.*<section id="kad-source-chronology"')
        self.assertIn("Документ выбрал сотрудник в списке найденных PDF.", rendered)
        self.assertIn("КАД вернул другую версию файла. Создан повторный OCR-запуск №2.", rendered)
        self.assertIn("Основан на задании", rendered)
        self.assertIn("Открыть назначение по предыдущей версии PDF", rendered)
        self.assertNotIn("Выбрать проверенную карточку для назначения", rendered)
        self.assertNotIn("Подтвердить и подготовить назначение", rendered)
        self.assertRegex(rendered, r'<a href="https://example.test/second\.pdf"[^>]*>PDF в КАД</a>')
        self.assertNotIn("единственный PDF", rendered)
        context["task"].status = TaskStatus.approved
        approved = template.render(**context)
        self.assertIn("Открыть назначение по предыдущей версии PDF", approved)
        self.assertNotIn("Создать черновик назначения", approved)
        context["task"].status = TaskStatus.needs_review
        context["previous_kad_assignment"] = None
        without_previous = template.render(**context)
        self.assertIn("Выбрать проверенную карточку для назначения", without_previous)
        self.assertIn("Подтвердить и подготовить назначение", without_previous)
        self.assertNotIn("Назначение по этому акту</summary>", without_previous)
        context["appointment_source_available"] = False
        without_appointment_evidence = template.render(**context)
        self.assertNotIn("Выбрать проверенную карточку для назначения", without_appointment_evidence)
        self.assertRegex(
            without_appointment_evidence,
            r'class="btn" data-variant="primary">Подтвердить только карточку</button>\s+'
            r'<p class="assignment-check">Проверьте резолютивную часть PDF',
        )
        self.assertIn("Подтвердить и подготовить назначение", without_appointment_evidence)

        source["selectionReason"] = "employee_selected_for_pdf_date_check"
        source["actDate"] = "2099-07-08"
        context["task"].status = TaskStatus.recognizing
        pending_date_check = template.render(**context)
        self.assertIn("Дата для сверки с первой страницей PDF — 08.07.2099.", pending_date_check)
        self.assertNotIn("Дата на первой странице совпала с запросом", pending_date_check)
        context["task"].status = TaskStatus.needs_review
        verified_date_check = template.render(**context)
        self.assertIn("Дата на первой странице совпала с запросом — 08.07.2099.", verified_date_check)
        self.assertIn("Дело А99-1234/2099</span>", verified_date_check)
        self.assertIn("Акт от 08.07.2099", verified_date_check)

    def test_restored_review_keeps_the_existing_kad_assignment_action(self) -> None:
        docket = "А99-1234/2099"
        task = SimpleNamespace(
            id=990, case_number=docket, status=TaskStatus.needs_review, document=None,
            recognized={"_kad_source_v1": {"reprocessed_from_task_id": 988}},
        )
        db = MagicMock()
        db.query.return_value.filter_by.return_value.one_or_none.return_value = None
        prefix = "app.api.review_conflicts."
        with (
            patch(prefix + "case_packages.active_case_packages_for_task", return_value=[]),
            patch(prefix + "tasks.status_label", return_value="Проверить"),
            patch(prefix + "ocr_retries.context_for_task"),
            patch(prefix + "appointment_source_fields", return_value={"case_number": docket}),
            patch(prefix + "fields.matches_source_case", return_value=True) as matches_source,
            patch(prefix + "kad_operations.previous_assignment_for_run", return_value=987) as previous,
        ):
            context = _review_context(
                None, task, None, db, [SimpleNamespace(attr="case_number", value=docket)], [], None,
            )
        self.assertTrue(context["appointment_source_available"])
        self.assertEqual(context["previous_kad_assignment"], 987)
        matches_source.assert_called_once_with(task, docket, docket)
        previous.assert_called_once_with(db, task.id, docket)

    def test_deepseek_proposals_stay_in_the_form_with_fixed_warnings(self):
        card = {
            "court": {"source": "deepseek-flash", "value": "Суд & округ"},
            "address": {"source": "deepseek_address", "value": "г. Учебный, д. 4"},
            "last_name": {"source": "deepseek-flash", "value": "Де Тест"},
        }
        markup = templates.env.get_template("review.html").render(
            task=SimpleNamespace(id=1, status=TaskStatus.needs_review, scenario="person_card",
                                 document=True, recognized=card, browser_decision=""),
            fields=[dict(attr=k, title=k, value=v["value"], required=False, source_boxes=[],
                         warning="PRIVATE_WARNING") for k, v in card.items() if k != "court"],
            TaskStatus=TaskStatus, document_preview_kind=".pdf", review_token="current",
            request=SimpleNamespace(query_params={}, url=URL("/tasks/1")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
        )
        self.assertIn("г. Учебный, д. 4</textarea>", markup)
        self.assertIn("Сверьте адрес регистрации и его принадлежность должнику.", markup)
        self.assertIn("Сверьте значение DeepSeek с оригиналом.", markup)
        self.assertIn("Суд &amp; округ", markup)
        self.assertIn("Сверьте название суда", markup)
        self.assertNotIn("PRIVATE_WARNING", markup)

    def test_inline_field_warning_uses_fixed_copy_and_links_to_input(self) -> None:
        template_text = (Path(__file__).parents[1] / "app/web/templates/review.html").read_text()
        template = Environment(loader=DictLoader({
            "base.html": "{% block content %}{% endblock %}",
            "review.html": template_text,
        }), autoescape=True).get_template("review.html")

        class Url(str):
            def include_query_params(self, **_params):
                return self

        fields = [
            dict(attr="doc_date", title="Дата", value="07.07.2099", required=True,
                 warning="Распознавание даты расходится при другом масштабе; проверьте заголовок"),
            dict(attr="inn", title="ИНН", value="", required=False,
                 warning="PRIVATE_OCR_WARNING 500100001146 <script>"),
            dict(attr="court", title="Суд", value="", required=False, warning="поле не найдено"),
            dict(attr="case_number", title="Дело", value="А99-1234/2099", required=True,
                 warning="Номер дела расходится между страницами или вариантами OCR"),
            dict(attr="address", title="Адрес", value="", required=False,
                 warning="Не установлена явная роль должника-физлица"),
            dict(attr="address_kind", title="Тип адреса", value="", required=False,
                 warning="Не установлена явная роль должника-физлица"),
            dict(attr="last_name", title="Фамилия", value="Макетов", required=True, evidence_status="uncertain",
                 warning="Сверьте значение с оригиналом"),
            dict(attr="first_name", title="Имя", value="Анна", required=True,
                 warning="Кандидат OCR; проверьте по оригиналу перед подтверждением."),
        ]
        rendered = template.render(
            task=SimpleNamespace(id=1, status=TaskStatus.approved, scenario="person_card", document=None),
            fields=fields, TaskStatus=TaskStatus, request=SimpleNamespace(query_params={}),
            url_for=lambda *_args, **_kwargs: Url("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
        )

        def flags(key):
            return rendered.split(f'data-review-key="{key}"', 1)[1].split('>', 1)[0]

        self.assertIn('data-review-uncertain', flags('doc_date'))
        self.assertIn('data-review-uncertain', flags('last_name'))
        self.assertIn('data-review-important', flags('address'))
        self.assertIn('data-review-important', flags('inn'))
        self.assertNotIn('data-review-important', flags('court'))
        self.assertNotIn('data-review-uncertain', flags('court'))
        self.assertIn('aria-describedby="review-warning-doc_date"', rendered)
        self.assertIn('id="review-warning-doc_date" class="muted" role="note"', rendered)
        self.assertIn("Распознавание даты расходится при другом масштабе. Проверьте заголовок.", rendered)
        self.assertIn("Сверьте номер дела в заголовке первой страницы.", rendered)
        self.assertIn("Сверьте полный адрес в строках с данными должника.", rendered)
        self.assertIn('type="hidden" name="address_kind" id="address_kind" value="registration"', rendered)
        self.assertNotIn('data-review-key="address_kind"', rendered)
        self.assertIn('aria-describedby="review-warning-inn"', rendered)
        self.assertIn("Проверьте реквизит в оригинале.", rendered)
        self.assertNotIn("PRIVATE_OCR_WARNING", rendered)
        self.assertNotIn("500100001146", rendered)
        self.assertNotIn("review-warning-court", rendered)
        self.assertNotIn("review-warning-last_name", rendered)
        self.assertNotIn("review-warning-first_name", rendered)
        self.assertNotIn("Сверьте значение с оригиналом", rendered)

    def test_ambiguous_date_keeps_the_source_and_inline_flag_without_duplicate_prompts(self):
        html = templates.env.get_template("review.html").render(
            task=SimpleNamespace(id=1, status=TaskStatus.needs_review, scenario="person_card",
                                 document=None, recognized={}, browser_decision=""),
            fields=[dict(attr="doc_date", title="Дата документа", value="07.07.2099", required=True,
                         source_boxes=[dict(page=1, x=.1, y=.1, width=.2, height=.1)],
                         warning="Дата судебного акта неоднозначна; проверьте заголовок")],
            TaskStatus=TaskStatus, document_preview_kind=".png",
            request=SimpleNamespace(query_params={}, url=URL("/tasks/1")),
            url_for=lambda *_args, **_kwargs: URL("/synthetic"),
            ocr_retry_context=SimpleNamespace(incoming_run=None, outgoing_run=None),
        )
        self.assertIn('data-field-source-marker="doc_date"', html)
        self.assertIn('data-review-uncertain', html)
        self.assertNotIn("Сверьте дату судебного акта в заголовке первой страницы.", html)
        self.assertNotIn("review-warning-doc_date", html)
        self.assertNotIn("Сверить по акту", html)
        self.assertNotIn("review-locate", html)

    def test_review_only_suggestions_are_escaped_and_birth_details_cannot_transfer(self) -> None:
        template = templates.env.get_template("review_suggestions.html")
        rendered = template.render(
            review_editable=True,
            url_for=lambda endpoint, **kwargs: "/static/review-suggestions.js",
            review_suggestions=[{
                "warning": "Проверьте <script>alert(1)</script>",
                "copyable_fields": ["inn"],
                "fields": {
                    "inn": {
                        "value": '"><img src=x onerror=alert(1)>',
                        "source_variant": 0,
                        "source_start": 5,
                        "source_end": 17,
                        "source_excerpt": "Фрагмент <img src=x onerror=alert(1)>",
                    },
                    "birth_place": {
                        "value": "Макетный город",
                        "source_variant": 0,
                        "source_start": 20,
                        "source_end": 35,
                        "source_excerpt": "место рождения: Макетный город",
                    },
                    "address": {
                        "value": "Фрагмент без номера дома",
                        "source_variant": 0,
                        "source_start": 36,
                        "source_end": 61,
                        "source_excerpt": "адрес регистрации: Фрагмент без номера дома",
                    },
                },
            }],
        )

        self.assertNotIn("<script>alert(1)</script>", rendered)
        self.assertNotIn("<img src=x onerror=alert(1)>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertIn("&lt;img", rendered)
        self.assertIn("data-review-suggestion-copy=\"inn\"", rendered)
        self.assertNotIn("data-review-suggestion-copy=\"address\"", rendered)
        self.assertNotIn("data-review-suggestion-copy=\"birth_place\"", rendered)


if __name__ == "__main__":
    unittest.main()
