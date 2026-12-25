from datetime import date, datetime, timezone
from io import BytesIO
import json
from pathlib import Path
from shutil import which
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.datastructures import URL

from app.api import routes_assignment_documents as routes
from app.services import assignment_documents as documents
from app.services.assignment_workday import Protocol, protocol_docx


class AssignmentDocumentTests(unittest.TestCase):
    def setUp(self):
        self.draft = SimpleNamespace(
            case_number="А99-123/2026",
            source_task_id=7,
            debtor_card_id=5,
            debtor_card=SimpleNamespace(
                version=1, preparation_state="reviewed", entity_kind="person", display_name="Иванов Иван Иванович",
            ),
            values={"workflow_mode": "normal", "workflow_region": "krasnodar",
                    "practitioner_reference": "staff-1", "practitioner": "Тестовый Управляющий"},
        )
        self.today = date(2026, 12, 9)

    @unittest.skipUnless(documents._soffice() and which("pdfinfo"), "LibreOffice and Poppler required")
    def test_writer_keeps_source_bytes_for_every_converted_sro_form(self):
        for mode in ("normal", "refusal"):
            self.draft.values["workflow_mode"] = mode
            for kind in documents.document_plan(self.draft).keys() - {"consent"}:
                with self.subTest(kind=kind):
                    source = protocol_docx(self.today, Protocol(kind, [], ""))
                    prepared = documents.prepare_document(f"{kind}.DOCX", source, kind, self.draft.case_number)
                    self.assertEqual(prepared.original_docx, source)
                    self.assertTrue(prepared.pdf.startswith(b"%PDF-"))

    def test_working_archive_contains_only_current_word_pdf_pairs_and_preserves_court_review(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        routes.AssignmentDocument.__table__.create(engine)
        db = self.enterContext(Session(engine))
        self.draft.version, self.draft.status = 1, "ready_for_review"
        self.enterContext(patch.object(routes, "_require_assignment", return_value=self.draft))
        self.enterContext(patch.object(documents, "package_missing", return_value=[]))
        self.enterContext(patch.object(routes.submission, "print_requested", return_value=False))
        user = SimpleNamespace(id=7)
        request = SimpleNamespace(query_params={}, url=URL("/documents"), scope={},
                                  url_for=lambda name, **params: URL("/" + name))

        def page():
            return routes.assignment_documents_page(request, self.draft.id, user, db).body.decode()

        def download(**options):
            return routes.download_assignment_package(self.draft.id, user=user, db=db, **options)

        for aid, mode, count in ((1, "normal", 3), (2, "refusal", 2)):
            self.draft.id = aid
            self.draft.values["workflow_mode"] = mode
            plan = documents.document_plan(self.draft)
            expected, court = {}, {}
            for index, (kind, label) in enumerate(plan.items(), 1):
                source = None if kind == "consent" else protocol_docx(self.today, Protocol(kind, [], ""))
                pdf = b"%PDF-" + kind.encode()
                prepared = documents.PreparedDocument("same.docx" if source else "consent.pdf", source, pdf, "matched")
                routes._save_upload(db, user.id, aid, kind, documents.document_scope(self.draft, kind), "0", prepared)
                name = f"{index:02d} {label}"
                court[f"{name}.pdf"] = pdf
                if source:
                    expected[f"PDF/{name}.pdf"] = pdf
                    expected[f"Word/{name}.docx"] = source

            html = page()
            self.assertIn(f"Скачать {count} PDF и {count} Word в ZIP", html)
            self.assertIn("/download_assignment_package?pairs=1", html)
            self.assertIn('option value="pairs"', html)
            revision = html.split("revision=", 1)[1].split('"', 1)[0]
            self.assertRegex(revision, "^[a-f0-9]{64}$")
            with self.assertRaisesRegex(routes.HTTPException, "Обновите комплект"):
                download(pairs=True)
            with patch.object(self.draft, "version", 2), self.assertRaisesRegex(routes.HTTPException, "Обновите комплект"):
                download(pairs=True, revision=revision)
            slot = db.get(routes.AssignmentDocument, (aid, next(iter(plan))))
            slot.version += 1
            db.commit()
            with self.assertRaisesRegex(routes.HTTPException, "Обновите комплект"):
                download(pairs=True, revision=revision)
            revision = page().split("revision=", 1)[1].split('"', 1)[0]
            response = download(pairs=True, revision=revision)
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            with ZipFile(BytesIO(response.body)) as archive:
                self.assertEqual(len(archive.namelist()), count * 2)
                self.assertEqual({name: archive.read(name) for name in archive.namelist()}, expected)
            for forms_only in (False, True):
                with self.assertRaises(routes.HTTPException) as caught:
                    download(forms_only=forms_only)
                self.assertEqual(caught.exception.status_code, 409)
            for slot in routes._package_files(db, aid, plan).values():
                slot.reviewed_at = datetime.now(timezone.utc)
            db.commit()
            with ZipFile(BytesIO(download().body)) as archive:
                self.assertEqual({name: archive.read(name) for name in archive.namelist()}, court)

            slot = db.get(routes.AssignmentDocument, (aid, next(iter(plan))))
            slot.scope_digest = "stale"
            db.commit()
            self.assertNotIn("?pairs=1", page())
            with self.assertRaises(routes.HTTPException):
                download(pairs=True, revision=revision)
            slot.scope_digest = documents.document_scope(self.draft, slot.kind)
            slot.original_docx = None
            db.commit()
            html = page()
            self.assertNotIn("?pairs=1", html)
            self.assertIn("загрузите исходные DOCX", html)
            with self.assertRaisesRegex(routes.HTTPException, "DOCX"):
                download(pairs=True, revision=revision)

    def test_folder_export_is_explicit_versioned_and_never_replaces_a_file(self):
        requests = []

        def respond(route):
            if route.request.url.endswith("/package"):
                route.fulfill(content_type="text/html; charset=utf-8", body="""
                    <div id="package-folder" hidden>
                      <select aria-label="Формат"><option value="pdf">PDF</option><option value="original">DOCX</option></select>
                      <select aria-label="Документы" data-folder-selection hidden><option value="">Все</option></select>
                      <button>Сохранить</button><small role="status"></small>
                    </div>
                    <a title="Выписка" data-folder-file="extract.pdf" data-original="/extract/file/3?original=1&amp;current=1"
                       href="/extract/file/3?current=1">PDF</a>
                    <a title="Письмо" data-folder-file="letter.pdf" href="/cover/file/1?current=1">PDF</a>
                """)
            elif "/file/" in route.request.url:
                requests.append(route.request.url)
                if len(requests) == 2:
                    route.fulfill(status=409)
                elif "original=1" in route.request.url:
                    route.fulfill(content_type=documents.DOCX_MIME, body=b"PK-test")
                else:
                    route.fulfill(content_type="application/pdf", body=b"%PDF-test")
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.route("**/*", respond)
            page.goto("http://127.0.0.1/package")
            page.evaluate("""() => {
                window.showDirectoryPicker = () => Promise.reject(new DOMException("", "AbortError"));
            }""")
            page.add_script_tag(path=Path(__file__).parents[1] / "app/web/static/assignment-documents.js")
            button = page.get_by_role("button")
            status = page.get_by_role("status")
            button.click()
            expect(status).to_contain_text("отменено")
            self.assertFalse(requests)
            page.evaluate("""async () => {
                const root = await navigator.storage.getDirectory();
                window.folder = await root.getDirectoryHandle("Test", {create:true});
                window.showDirectoryPicker = async () => window.folder;
            }""")
            button.click()
            expect(status).to_contain_text("Обновите комплект")
            self.assertTrue(page.evaluate("async () => (await folder.keys().next()).done"))
            button.click()
            expect(status).to_contain_text("2 из 2")
            self.assertTrue(all(url.endswith("?current=1") for url in requests))
            for name in ("extract.pdf", "letter.pdf"):
                self.assertEqual(page.evaluate(
                    "async name => (await (await folder.getFileHandle(name)).getFile()).text()", name
                ), "%PDF-test")
            button.click()
            expect(status).to_contain_text("уже есть файл")
            page.evaluate("async () => { window.folder = await folder.getDirectoryHandle('New', {create:true}); }")
            page.get_by_label("Формат").select_option("original")
            button.click()
            expect(status).to_contain_text("2 из 2")
            self.assertEqual(page.evaluate(
                "async () => (await (await folder.getFileHandle('extract.docx')).getFile()).text()"
            ), "PK-test")
            page.evaluate("async () => { window.folder = await folder.getDirectoryHandle('One', {create:true}); }")
            page.get_by_label("Документы").select_option(label="Выписка")
            before = len(requests)
            button.click()
            expect(status).to_contain_text("1 из 1")
            self.assertEqual(requests[before:], ["http://127.0.0.1/extract/file/3?original=1&current=1"])
            self.assertEqual(page.evaluate("async () => (await folder.keys().next()).value"), "extract.docx")
            page.goto("http://127.0.0.1/package")
            page.evaluate("""async () => {
                const root = await navigator.storage.getDirectory();
                window.folder = await root.getDirectoryHandle("Pairs", {create:true});
                window.showDirectoryPicker = async () => window.folder;
                document.querySelector("select").add(new Option("PDF и Word", "pairs"));
                const letter = document.querySelector('a[data-folder-file="letter.pdf"]');
                letter.dataset.original = "/letter/file/3?original=1&current=1";
                for (const kind of ["eligibility", "consent"]) {
                    const link = letter.cloneNode();
                    link.dataset.formKind = link.title = kind;
                    link.dataset.folderFile = kind + ".pdf";
                    link.href = "/" + kind + "/file/3?current=1";
                    if (kind === "consent") delete link.dataset.original;
                    else link.dataset.original = link.href + "&original=1";
                    document.body.append(link);
                }
            }""")
            page.add_script_tag(path=Path(__file__).parents[1] / "app/web/static/assignment-documents.js")
            page.get_by_label("Формат").select_option("pairs")
            before = len(requests)
            button.click()
            expect(status).to_contain_text("6 из 6")
            self.assertEqual(len(requests[before:]), 6)
            self.assertFalse(any("consent" in url for url in requests[before:]))
            for kind in ("extract", "letter", "eligibility"):
                for ext, expected in (("docx", "PK-test"), ("pdf", "%PDF-test")):
                    self.assertEqual(page.evaluate(
                        "async name => (await (await folder.getFileHandle(name)).getFile()).text()", f"{kind}.{ext}"
                    ), expected)
            page.get_by_label("Документы").select_option(label="consent")
            expect(page.get_by_label("Формат")).to_have_value("pdf")
            browser.close()

    def test_collection_only_fills_unoccupied_unnumbered_slots_for_verified_session_and_scope(self):
        db = Mock()
        db.get.return_value = SimpleNamespace(id=12, is_active=True)
        present = SimpleNamespace(version=2)
        with (
            patch.object(routes, "SessionLocal") as session,
            patch.object(routes, "_exclusive_sro") as lease,
            patch.object(routes, "_require_assignment", return_value=self.draft),
            patch.object(routes, "_file", side_effect=lambda db, aid, kind: present if kind == "extract" else None),
            patch.object(documents, "registry_preparation", return_value=SimpleNamespace(
                scope="verified", docket=self.draft.case_number)),
            patch.object(routes, "_receive_forms", return_value=({"loaded": ["cover_krasnodar"], "errors": {}}, 200)) as receive,
            patch.object(routes, "_receive_eligibility") as numbered,
        ):
            session.return_value.__enter__.return_value = db
            lease.return_value.__enter__.return_value = (12, 8, b"session", Mock())
            routes._collect_verified_forms(2, 12, 7, "verified", "address")
            routes._collect_verified_forms(2, 12, 8, "changed", "address")
            with patch.object(routes.training, "active", return_value=True):
                routes._collect_verified_forms(2, 12, 8, "verified", "address")
            receive.assert_not_called()
            routes._collect_verified_forms(2, 12, 8, "verified", "address")
            receive.assert_called_once()
            self.assertEqual(receive.call_args.kwargs["verified_address"], "address")
            self.assertEqual([(form.kind, form.version) for form in receive.call_args.args[4]],
                             [("cover_krasnodar", "0")])
            numbered.assert_not_called()
            bound = (SimpleNamespace(hidden="debtor", guid="reviewed"),)
            routes._collect_verified_forms(2, 12, 8, "verified", "address", confirmed_save=True, bindings=bound)
            self.assertEqual(receive.call_args.kwargs["bindings"], bound)
            numbered.assert_called_once()
            self.assertEqual(numbered.call_args.args[-2:], (documents.document_scope(self.draft, "eligibility"), "0"))
            self.assertEqual(numbered.call_args.kwargs["registry_scope"], "verified")
            self.assertEqual(numbered.call_args.kwargs["verified_address"], "address")
            self.assertEqual(numbered.call_args.kwargs["form_versions"], {"extract": "2", "cover_krasnodar": "1"})
            numbered.reset_mock()
            with patch.object(routes, "_file", return_value=present):
                routes._collect_verified_forms(2, 12, 8, "verified", "address", confirmed_save=True)
            self.draft.values["workflow_mode"] = "refusal"
            routes._collect_verified_forms(2, 12, 8, "verified", "address", confirmed_save=True)
            numbered.assert_not_called()
            self.assertEqual([form.kind for form in receive.call_args.args[4]], ["refusal_extract", "refusal_cover"])

    def test_failed_or_partial_collection_never_requests_numbered_export(self):
        with (
            patch.object(routes, "SessionLocal") as session,
            patch.object(routes, "_exclusive_sro") as lease,
            patch.object(routes, "_require_assignment", return_value=self.draft),
            patch.object(routes, "_file", return_value=None),
            patch.object(documents, "registry_preparation", return_value=SimpleNamespace(
                scope="verified", docket=self.draft.case_number)),
            patch.object(routes, "AssignmentPrintClient") as browser,
            patch.object(routes, "_start_upload", return_value=(self.draft.case_number, 12, {})),
            patch.object(documents, "prepare_document") as prepare,
            patch.object(routes, "_save_upload") as save,
            patch.object(routes, "_receive_eligibility") as numbered,
        ):
            session.return_value.__enter__.return_value.get.return_value = SimpleNamespace(id=12, is_active=True)
            lease.return_value.__enter__.return_value = (12, 8, b"session", Mock())
            download = browser.return_value.__enter__.return_value.download
            for failure in (routes.SroError("changed"), routes.BrowserError("timeout")):
                download.side_effect = failure
                routes._collect_verified_forms(2, 12, 8, "verified", "address", confirmed_save=True)
                download.assert_called_once()
                download.reset_mock()
                numbered.assert_not_called()
            download.side_effect = None
            download.return_value = ("test.pdf", b"synthetic")
            wrong_case = documents.DocumentError("wrong case")
            for first in (wrong_case, "accepted"):
                prepare.side_effect = [first, wrong_case]
                routes._collect_verified_forms(2, 12, 8, "verified", "address", confirmed_save=True)
                numbered.assert_not_called()
            save.assert_called_once()

    def test_numbered_print_rechecks_existing_files_before_claim(self):
        self.draft.status = "ready_for_review"
        slots = {"extract": "1", "cover_krasnodar": "2"}
        files = {kind: SimpleNamespace(version=int(version), scope_digest=documents.document_scope(self.draft, kind),
                                       reviewed_at=None, valid_through=None, case_check="matched")
                 for kind, version in slots.items()}
        db = Mock()
        with (
            patch.object(routes, "_require_assignment", return_value=self.draft),
            patch.object(routes, "_file", side_effect=lambda db, aid, kind: files.get(kind)),
            patch.object(routes, "_require_current"),
            patch.object(routes, "resolve_practitioner", return_value={
                "name": self.draft.values["practitioner"], "registry_number": "17",
            }),
            patch.object(documents, "registry_preparation", return_value=SimpleNamespace(scope="verified")),
            patch.object(routes.submission, "assignment_receipts", return_value={
                2: {"state": "saved", "url": "address"},
            }) as receipts,
            patch.object(routes, "EligibilityPrintClient") as browser,
            patch.object(routes.submission, "print_requested", return_value=False),
            patch.object(routes.submission, "claim") as claim,
        ):
            def run():
                routes._receive_eligibility(db, Mock(), 2, 12, b"session", Mock(), "scope", "0",
                                            registry_scope="verified", form_versions=slots, verified_address="address")

            extract = files.pop("extract")
            with self.assertRaises(routes.HTTPException):
                run()
            files["extract"] = extract
            extract.scope_digest = "stale"
            with self.assertRaises(routes.HTTPException):
                run()
            browser.assert_not_called()
            extract.scope_digest = documents.document_scope(self.draft, "extract")
            extract.case_check = "manual"
            with self.assertRaises(routes.HTTPException):
                run()
            browser.assert_not_called()
            extract.case_check = "matched"

            def replace_before_claim(*args):
                extract.version += 1
                args[4](123, 1)
                self.fail("changed version must stop the print")

            browser.return_value.__enter__.return_value.download_numbered.side_effect = replace_before_claim
            with self.assertRaises(routes.HTTPException):
                run()
            extract.version -= 1

            def recheck_before_claim(*args):
                receipts.return_value = {2: {"state": "reconcile", "url": ""}}
                args[4](123, 1)
                self.fail("concurrent reconciliation must stop the print")

            browser.return_value.__enter__.return_value.download_numbered.side_effect = recheck_before_claim
            with self.assertRaisesRegex(routes.HTTPException, "сверьте сохранение"):
                run()
            claim.assert_not_called()

    def test_progress_counts_current_forms_without_dispatch_or_consent(self):
        self.draft.version = 3
        db = Mock()
        user = SimpleNamespace(id=12)
        files = {}
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[routes.current_user] = lambda: user
        app.dependency_overrides[routes.get_session] = lambda: db

        def progress(employee=12, version=3):
            return client.get("/assignments/2/documents/progress", params={"employee": employee, "version": version})

        with (
            TestClient(app) as client,
            patch.object(routes, "_require_assignment", return_value=self.draft),
            patch.object(routes, "_package_files", return_value=files),
            patch.object(routes.submission, "assignment_receipts") as receipts,
            patch.object(routes, "AssignmentPrintClient") as browser,
        ):
            receipts.return_value = {2: {"state": "saved", "url": "checked"}}
            with (patch.object(routes.settings, "sro_recognition_only", False),
                  patch.object(routes.settings, "sro_existing_card_test_mode", False)):
                self.draft.debtor_card.version = 4
                path = "/assignments/2/documents/progress?employee=12&version=3&card_version="
                self.assertEqual(client.get(path + "4").json(), {"result": "saved", "url": "checked"})
                self.assertEqual(client.get(path + "5").status_code, 409)
            for kind in ("extract", "cover_krasnodar", "eligibility", "consent"):
                files[kind] = SimpleNamespace(scope_digest=documents.document_scope(self.draft, kind),
                                              reviewed_at=None, valid_through=None)
            self.assertEqual(progress().json(), {"received": ["extract", "cover_krasnodar", "eligibility"], "total": 3})
            files["extract"].scope_digest = "stale"
            receipts.return_value[2]["state"] = "existing"
            self.assertEqual(progress().json(), {"received": ["cover_krasnodar"], "total": 2})
            self.draft.values["workflow_mode"] = "refusal"
            self.assertEqual(progress().json(), {"received": [], "total": 2})
            for employee, version in ((12, 4), (13, 3)):
                self.assertEqual(progress(employee, version).status_code, 409)
            receipts.return_value = {}
            self.assertEqual(progress().status_code, 409)
            browser.assert_not_called()
            db.commit.assert_not_called()

    def test_collecting_package_withholds_manual_print_until_a_fresh_status_check(self):
        template = routes.templates.get_template("assignment_documents.html")
        self.draft.id, self.draft.version = 2, 3

        def render(collecting, requested=False):
            request = SimpleNamespace(query_params={"collecting": collecting}, url=URL("/assignments/2/documents"))
            return template.render(request=request, draft=self.draft, user=SimpleNamespace(id=1),
                                   url_for=lambda name, **params: URL("/" + name), rows=[], files={},
                                   upload_slots=[{"kind": "eligibility"}], eligibility_scope="a" * 64,
                                   numbered_enabled=True, print_requested=requested)

        self.assertIn('id="eligibility-print"', render("0"))
        for requested in (False, True):
            page = render("1", requested)
            self.assertIn("data-collection-progress", page)
            self.assertIn("Печать уже запрошена" if requested else "Перед ручной печатью обновите комплект", page)
            self.assertNotIn('id="eligibility-print"', page)
            self.assertNotIn("нажмите «Печать»", page)

    def test_open_package_updates_after_collection_without_resubmitting_or_discarding_edits(self):
        requests = []
        progress = []

        def respond(route):
            requests.append((route.request.method, route.request.url))
            if route.request.url.endswith("/progress"):
                if progress:
                    response = progress.pop(0)
                    if isinstance(response, int):
                        route.fulfill(status=response)
                    else:
                        route.fulfill(json=response)
                else:
                    route.fulfill(json={"received": ["refusal_extract", "refusal_cover"], "total": 2})
            elif route.request.url.endswith("/package?collecting=1"):
                files = '<a data-form-kind="extract"></a><a data-form-kind="cover"></a>' if len(progress) == 2 else ""
                route.fulfill(content_type="text/html", body='<p data-collection-progress="/progress"></p><input>' + files)
            else:
                route.fulfill(content_type="text/html", body="<p>Received</p>")

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.route("**/*", respond)
            script = Path(__file__).parents[1] / "app/web/static/assignment-documents.js"
            base = "http://127.0.0.1/package"
            page.goto(base + "?collecting=1")
            page.add_script_tag(path=script)
            expect(page.get_by_text("Received")).to_be_visible()
            self.assertEqual(requests, [("GET", base + "?collecting=1"), ("GET", "http://127.0.0.1/progress"),
                                        ("GET", base)])
            page.goto(base + "?collecting=1")
            page.evaluate("""() => {
                const get = window.fetch;
                window.fetch = (...args) => new Promise(resolve => window.release = () => resolve(get(...args)));
            }""")
            page.add_script_tag(path=script)
            page.locator("input").fill("42")
            with page.expect_response("**/progress"):
                page.evaluate("release()")
            expect(page.locator("input")).to_have_value("42")
            self.assertEqual(requests.count(("GET", base)), 1)
            partial = {"received": ["extract", "cover"], "total": 3}
            progress.extend([502, partial, partial, {"received": ["extract", "cover", "eligibility"], "total": 3}])
            page.goto(base + "?collecting=1")

            def install_poller():
                page.evaluate("""() => {
                    let now = Date.now() + (history.state?.collectionDeadline ? 185000 : 0);
                    Date.now = () => now;
                    window.setTimeout = cb => { now += 185000; window.nextPoll = cb; };
                }""")
                page.add_script_tag(path=script)

            install_poller()
            expect(page.locator("[data-collection-progress]")).to_contain_text("Проверяем")
            deadline = page.evaluate("history.state.collectionDeadline")
            page.evaluate("() => { nextPoll(); }")
            expect(page.locator("[data-form-kind]")).to_have_count(2)
            install_poller()
            expect(page.locator("[data-collection-progress]")).to_contain_text("2 из 3")
            expect(page.locator("[data-collection-progress]")).to_contain_text("Сверить сохранение")
            self.assertEqual(page.evaluate("history.state.collectionDeadline"), deadline)
            page.evaluate("() => { nextPoll(); }")
            expect(page.get_by_text("Received")).to_be_visible()
            self.assertEqual(requests.count(("GET", base)), 2)
            self.assertFalse(progress)
            progress.append(409)
            page.goto(base + "?collecting=1")
            install_poller()
            expect(page.locator("[data-collection-progress]")).to_contain_text("Обновите комплект")
            self.assertEqual(page.url, base)
            self.assertFalse(page.evaluate("Boolean(window.nextPoll)"))
            browser.close()

    def test_numbered_print_reopens_only_after_a_preflight_validation_error(self):
        requests = []

        def respond(route):
            if route.request.url.endswith("/package"):
                route.fulfill(content_type="text/html; charset=utf-8", body="""
                    <form id="eligibility-print" method="post" action="/eligibility"
                          data-scope="synthetic" data-version="0" data-employee="12">
                      <input name="first" type="number" value="999999999">
                      <input name="copies" type="number" value="2">
                      <button type="submit">Получить сведения</button>
                      <p role="status"></p>
                    </form>
                """)
            elif route.request.url.endswith("/eligibility"):
                payload = route.request.post_data_json
                requests.append(payload)
                if payload["first"] + payload["copies"] - 1 > 999999999:
                    route.fulfill(status=422, json={"detail": "Проверьте последний номер экземпляра."})
                else:
                    route.fulfill(status=409, json={"detail": "Сверьте результат печати."})
            else:
                route.abort()

        script = Path(__file__).parents[1] / "app/web/static/assignment-documents.js"
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(offline=True, service_workers="block")
            page.route("**/*", respond)
            page.goto("http://127.0.0.1/package")
            page.add_script_tag(path=script)
            button = page.get_by_role("button", name="Получить сведения")
            status = page.get_by_role("status")

            button.click()
            expect(status).to_have_text("Проверьте последний номер экземпляра.")
            expect(button).to_be_enabled(timeout=1000)
            page.locator('[name="first"]').fill("42")
            button.click()
            expect(status).to_have_text("Сверьте результат печати.")
            expect(button).to_be_disabled()
            browser.close()

        self.assertEqual([(request["first"], request["employee"]) for request in requests],
                         [(999999999, 12), (42, 12)])

    def test_bad_numbered_range_or_stale_employee_never_opens_external_session(self):
        user = SimpleNamespace(id=12)
        db = Mock()
        with patch.object(routes, "_exclusive_sro") as external:
            for employee, status in ((12, 422), (13, 409)):
                selection = routes.NumberedRequest(
                    scope="a" * 64, version="0", first=999999999, copies=2, employee=employee,
                )
                with self.assertRaises(routes.HTTPException) as stopped:
                    routes.receive_eligibility(2, selection, user, db)
                self.assertEqual(stopped.exception.status_code, status)
            external.assert_not_called()
        db.commit.assert_not_called()

    def test_existing_print_plan_selects_regional_and_refusal_files(self):
        self.assertEqual(list(documents.document_plan(self.draft)),
                         ["extract", "cover_krasnodar", "eligibility", "consent"])
        self.draft.values["workflow_mode"] = "refusal"
        self.assertEqual(list(documents.document_plan(self.draft)), ["refusal_extract", "refusal_cover"])

    def test_registry_check_uses_only_saved_docket_and_rechecks_after_webforms(self):
        draft = self.draft
        draft.id, draft.version, draft.source_role = 2, 1, "debtor"
        draft.debtor_card.inn = ""
        draft.status = "ready_for_review"
        draft.values.update(workflow_mode="refusal", outgoing_debtor_card_id="5",
                            outgoing_number="77", arbitration_court="Суд", case_date="01.01.2026",
                            protocol_number="1", protocol_date="02.01.2026", protocol_item_number="1")
        db, user = Mock(), SimpleNamespace(id=12)
        db.get.return_value = None
        with (
            patch.object(routes, "_require_assignment", return_value=draft) as load,
            patch.object(routes.auth, "active_external_state", return_value=(8, b"synthetic")) as session,
            patch.object(routes, "AssignmentRegistryClient") as browser,
            patch.object(routes.settings, "sro_recognition_only", False),
            patch.object(routes.settings, "sro_existing_card_test_mode", False),
        ):
            selection = routes.RegistryCheck(scope=documents.registry_preparation(db, draft).scope)
            def perform():
                return routes.check_assignment_registry(2, selection, user, db)

            with patch.object(routes.settings, "sro_existing_card_test_mode", True):
                with self.assertRaises(routes.HTTPException) as blocked:
                    perform()
                self.assertEqual(blocked.exception.status_code, 403)
            draft.version += 1
            with self.assertRaises(routes.HTTPException) as stale:
                perform()
            self.assertEqual(stale.exception.status_code, 409)
            session.assert_not_called()
            draft.version -= 1
            session.return_value = None
            with self.assertRaises(routes.HTTPException) as expired:
                perform()
            self.assertEqual(expired.exception.status_code, 401)
            browser.assert_not_called()
            session.return_value = (8, b"synthetic")
            client = browser.return_value.__enter__.return_value
            client.inspect_docket.return_value = "candidate"
            load.reset_mock()
            self.assertEqual(json.loads(perform().body), {"result": "candidate"})
            session.assert_called_with(db, user.id, routes.settings.secret_key)
            browser.assert_called_once_with(b"synthetic")
            self.assertEqual(load.call_count, 2)
            client.inspect_docket.assert_called_once_with(draft.case_number)
            client.download.assert_not_called()
            client.inspect_docket.side_effect = routes.SroError("sensitive source")
            with self.assertRaises(routes.HTTPException) as unknown:
                perform()
            self.assertEqual(unknown.exception.status_code, 502)
            self.assertNotIn("sensitive", unknown.exception.detail)
            client.inspect_docket.side_effect = routes.SroError("sensitive source", code="registry_timeout")
            with self.assertRaises(routes.HTTPException) as timeout:
                perform()
            self.assertEqual(timeout.exception.status_code, 504)
            self.assertIn("Повторите сверку", timeout.exception.detail)
            self.assertNotIn("sensitive", timeout.exception.detail)

            def changed(docket):
                draft.debtor_card.version += 1
                return "not_found"

            client.inspect_docket.side_effect = changed
            with self.assertRaises(routes.HTTPException) as conflict:
                perform()
            self.assertEqual(conflict.exception.status_code, 409)
            db.commit.assert_not_called()

    def test_sro_receive_requests_only_selected_forms_and_keeps_a_partial_success(self):
        selected = routes.SroFormRequest(forms=[
            routes.SroFormSelection(kind=kind, scope=documents.document_scope(self.draft, kind), version="0")
            for kind in ("extract", "cover_krasnodar")
        ])
        client = Mock()
        reader = Mock(candidate="verified assignment")
        reader.resolve.return_value = (SimpleNamespace(control="ctrl_selector2", guid="original", hidden="out"),)
        client.download.side_effect = [
            ("synthetic.docx", b"official file"),
            routes.SroError("СРОАрбитр не подтвердил подготовку документа."),
        ]
        user = SimpleNamespace(id=12)
        db = Mock()
        with (
            patch.object(routes, "_require_assignment", return_value=self.draft),
            patch.object(routes, "_file", return_value=None),
            patch.object(routes, "_require_current") as require_current,
            patch.object(routes.submission, "assignment_receipts", return_value={
                2: {"state": "saved", "url": "verified assignment"},
            }) as receipts,
            patch.object(routes.auth, "active_external_state", return_value=(1, b"private synthetic session")),
            patch.object(documents, "registry_preparation", return_value=SimpleNamespace(scope="verified")),
            patch.object(routes.submission, "snapshot", return_value={
                "values": dict(self.draft.values), "docket": self.draft.case_number,
            }),
            patch.object(routes.submission, "verify_readback") as verify,
            patch.object(routes, "AssignmentBindingClient") as lookup,
            patch.object(routes, "AssignmentPrintClient") as browser,
            patch.object(routes, "_start_upload", return_value=(self.draft.case_number, user.id, {})),
            patch.object(documents, "prepare_document", return_value="prepared original"),
            patch.object(routes, "_save_upload") as save,
        ):
            lookup.return_value.__enter__.return_value = reader
            browser.return_value.__enter__.return_value = client
            response = routes.receive_assignment_forms(2, selected, user, db)
            reader.verify_saved.assert_called_once_with(owned="verified assignment")
            self.assertEqual(client.download.call_args.kwargs["selectors"]["out"], "original")
            self.assertEqual(require_current.call_count, 2)
            verify.side_effect = routes.submission.ReconciliationRequired("record changed")
            reader.resolve.return_value = (SimpleNamespace(control="ctrl_selector2", guid="changed", hidden="out"),)
            with self.assertRaisesRegex(routes.HTTPException, "record changed"):
                routes.receive_assignment_forms(2, selected, user, db)
            reader.candidate = "different assignment"
            with self.assertRaises(routes.HTTPException):
                routes.receive_assignment_forms(2, selected, user, db)
            receipts.return_value = {}
            db.scalar.return_value = "conflicting claim"
            with self.assertRaisesRegex(routes.HTTPException, "Создание уже запрашивали"):
                routes.receive_assignment_forms(2, selected, user, db)
            reader.verify_saved.assert_called_with(owned="different assignment")
        self.assertEqual([call.args[0] for call in client.download.call_args_list], ["verified assignment"] * 2)
        self.assertEqual([call.args[2] for call in client.download.call_args_list],
                         [routes.PRINT_FORMS[kind] for kind in ("extract", "cover_krasnodar")])
        save.assert_called_once_with(db, 12, 2, "extract", selected.forms[0].scope, "0", "prepared original")
        payload = json.loads(response.body)
        self.assertEqual(payload["loaded"], ["extract"])
        self.assertEqual(list(payload["errors"]), ["cover_krasnodar"])
        db.commit.assert_not_called()

    def test_package_filename_uses_only_a_canonical_docket_and_act_date(self):
        self.draft.id = 7
        self.draft.case_number = "A99-123/2026"
        self.draft.values["case_date"] = "2026-12-01"
        self.assertEqual(documents.package_filename(self.draft), "Дело А99-123-2026 - акт 01.12.2026 - комплект 7.zip")
        self.draft.case_number = "../A99-123/2026"
        self.assertEqual(documents.package_filename(self.draft), "Комплект назначения 7.zip")

    def test_daily_sro_receive_rechecks_a_docket_before_opening_external_site(self):
        db = Mock()
        db.scalar.return_value = 17
        forms = routes.SroFormRequest(forms=[routes.SroFormSelection(
            kind="extract", scope=documents.document_scope(self.draft, "extract"), version="0",
        )])
        with patch.object(routes, "_require_assignment", return_value=self.draft), patch.object(routes, "AssignmentPrintClient") as browser:
            with self.assertRaises(routes.HTTPException) as duplicate:
                routes.receive_assignment_forms(2, forms, Mock(), db, workday=True)
            self.assertEqual(duplicate.exception.status_code, 409)
            browser.assert_not_called()

    def test_eligibility_source_redirect_requires_the_saved_practitioner_and_current_catalogue(self):
        scope = documents.document_scope(self.draft, "eligibility")
        manager = {"name": self.draft.values["practitioner"], "registry_number": "123"}
        with (
            patch.object(routes, "_require_assignment", return_value=self.draft),
            patch.object(routes, "_detail") as detail,
            patch.object(routes.auth, "active_external_state", return_value=(1, b"synthetic session")),
            patch.object(routes, "resolve_practitioner") as catalogue,
            patch.object(routes, "PractitionerCardClient") as browser,
        ):
            catalogue.return_value = {**manager, "name": "Другой Управляющий"}
            self.assertIs(routes.open_eligibility_source(Mock(), 2, scope, Mock(), Mock()), detail.return_value)
            browser.assert_not_called()

            client = browser.return_value.__enter__.return_value
            address = "https://sroarbitr.sro-service.ru/register/person_card.aspx?id=11111111-2222-3333-4444-555555555555"
            client.find_practitioner.return_value = address
            catalogue.side_effect = [manager, {**manager, "registry_number": "456"}, manager, manager]
            with self.assertRaises(routes.HTTPException) as changed:
                routes.open_eligibility_source(Mock(), 2, scope, Mock(), Mock())
            self.assertEqual(changed.exception.status_code, 409)
            response = routes.open_eligibility_source(Mock(), 2, scope, Mock(), Mock())
            client.find_practitioner.assert_called_with(manager["name"], manager["registry_number"])
            self.assertEqual(response.headers["location"], address)

    def test_pdf_review_tracks_saved_fields_and_consent_tracks_the_case_and_manager(self):
        extract = documents.document_scope(self.draft, "extract")
        consent = documents.document_scope(self.draft, "consent")
        self.draft.debtor_card.version += 1
        self.draft.values["outgoing_number"] = "new-1"
        self.assertNotEqual(documents.document_scope(self.draft, "extract"), extract)
        self.assertEqual(documents.document_scope(self.draft, "consent"), consent)
        self.draft.values["practitioner"] = "Другой Управляющий"
        self.assertNotEqual(documents.document_scope(self.draft, "consent"), consent)
        self.draft.values["practitioner"] = "Тестовый Управляющий"
        self.draft.case_number = "А99-124/2026"
        self.assertNotEqual(documents.document_scope(self.draft, "consent"), consent)

    def test_optional_incoming_and_appointment_fields_do_not_invalidate_unrelated_files(self):
        extract = documents.document_scope(self.draft, "extract")
        consent = documents.document_scope(self.draft, "consent")
        self.draft.values.update(incoming_number="", practitioner_appointment_date="")
        self.assertEqual(documents.document_scope(self.draft, "extract"), extract)
        self.draft.values["incoming_number"] = "01.12.2026"
        incoming = documents.document_scope(self.draft, "extract")
        self.assertNotEqual(incoming, extract)
        self.draft.values.update(incoming_number="", practitioner_appointment_date="01.12.2026")
        appointment = documents.document_scope(self.draft, "extract")
        self.assertNotIn(appointment, (extract, incoming))
        self.draft.values["incoming_number"] = "01.12.2026"
        self.assertNotIn(documents.document_scope(self.draft, "extract"), (extract, appointment, incoming))
        self.assertEqual(documents.document_scope(self.draft, "consent"), consent)

    def test_consent_does_not_count_after_expiry(self):
        signed, expires = documents.consent_dates("2026-12-01", "2026-12-09", self.today)
        attachment = SimpleNamespace(
            scope_digest=documents.document_scope(self.draft, "consent"),
            signed_on=signed, valid_through=expires, reviewed_at=self.today,
        )
        self.assertEqual(documents.document_state(self.draft, "consent", attachment, self.today), "reviewed")
        self.assertEqual(documents.document_state(
            self.draft, "consent", attachment, date(2026, 12, 10)), "expired")
        with self.assertRaises(documents.DocumentError):
            documents.consent_dates("2026-12-01", "2026-12-08", self.today)
        with self.assertRaises(documents.DocumentError):
            documents.consent_dates("2026-12-10", "", self.today)

    @patch.object(documents, "pdfinfo_from_path", return_value={"Pages": 1})
    @patch.object(documents, "pdf_text_layer")
    def test_only_exact_case_can_match_and_the_original_pdf_is_preserved(self, read_text, _pdfinfo):
        pdf = b"%PDF-1.6\nsynthetic formats are covered by the browser drill\n"
        read_text.return_value = "Согласие по делу A99-123/2026"
        result = documents.prepare_document("consent.pdf", pdf, "consent", self.draft.case_number)
        self.assertEqual(result.case_check, "matched")
        self.assertIs(result.pdf, pdf)
        self.assertIsNone(result.original_docx)
        read_text.return_value += " Сведения по А99-124/2026"
        self.assertEqual(documents.prepare_document(
            "consent.pdf", pdf, "consent", self.draft.case_number).case_check, "manual")
        read_text.return_value = "Согласие по делу А99-124/2026"
        with self.assertRaisesRegex(documents.DocumentError, "другой номер дела"):
            documents.prepare_document("consent.pdf", pdf, "consent", self.draft.case_number)
        self.assertFalse(Path(read_text.call_args.args[0]).exists())

        for text, expected in (("А99-123-1/2026", "matched"),
                               ("А99-123/2026 и А99-456-1/2026", "manual"),
                               ("А99-123/2026 и А99-456/26", "manual")):
            read_text.return_value = text
            self.assertEqual(documents.prepare_document(
                "cover.pdf", pdf, "cover", self.draft.case_number).case_check, expected)
        read_text.return_value = "Дело № А99-456-1/2026"
        with self.assertRaisesRegex(documents.DocumentError, "другой номер дела"):
            documents.prepare_document("cover.pdf", pdf, "cover", self.draft.case_number)

    def test_consent_keeps_the_pdf_original_and_documents_reject_other_file_types(self):
        with self.assertRaisesRegex(documents.DocumentError, "оригинал PDF"):
            documents.prepare_document("consent.docx", b"word", "consent", self.draft.case_number)
        with self.assertRaisesRegex(documents.DocumentError, "не является PDF"):
            documents.prepare_document("cover.pdf", b"word", "cover", self.draft.case_number)

    def test_preview_releases_the_read_transaction_before_rendering_the_versioned_pdf(self):
        db = Mock()
        content = b"checked synthetic PDF bytes"

        def render(data, *, page_number, max_pages):
            db.rollback.assert_called_once_with()
            self.assertEqual((data, page_number, max_pages), (content, 2, documents.MAX_PDF_PAGES))
            return b"synthetic raster", 3

        with (
            patch.object(routes, "_read_document_file", return_value=("extract.pdf", content, False)) as read,
            patch.object(routes, "render_pdf_preview", side_effect=render),
        ):
            preview = routes.preview_assignment_document(1, "extract", 7, page=2, user=Mock(), db=db)
        read.assert_called_once_with(db, 1, "extract", 7)
        self.assertEqual(preview.headers["X-Document-Page"], "2")
        self.assertEqual(preview.headers["X-Document-Page-Count"], "3")
        self.assertEqual(preview.body, b"synthetic raster")
        db.commit.assert_not_called()

    @patch.object(documents, "pdfinfo_from_path", return_value={"Pages": 1})
    @patch.object(documents, "pdf_text_layer")
    def test_exact_protocol_extract_heading_preserves_workflow_and_rejects_another_protocol(self, read_text, _pdfinfo):
        pdf = b"%PDF-1.6\nsynthetic formats are covered by the browser drill\n"
        docket = "\nВыдано по делу А99-123/2026.\n\f"
        data = {"protocol_number": "9", "protocol_date": "02.12.2026"}
        read_text.return_value = "  Выписка из протокола № 09 от 2.12.2026 г." + docket
        self.assertIs(documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number, **data).pdf, pdf)
        self.assertIs(documents.prepare_document("refusal.pdf", pdf, "refusal_extract",
                                                 self.draft.case_number, **data).pdf, pdf)
        for heading in ("Выписка из протокола № 19 от 02.12.2026", "Выписка из протокола № 9 от 12.12.2026"):
            with self.subTest(heading=heading):
                read_text.return_value = heading + docket
                with self.assertRaisesRegex(documents.DocumentError, "Другие реквизиты протокола"):
                    documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number, **data)
                with self.assertRaisesRegex(documents.DocumentError, "Другие реквизиты протокола"):
                    documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number,
                                               protocol_number="9", protocol_date="2026-12-02")
                with self.assertRaisesRegex(documents.DocumentError, "Другие реквизиты протокола"):
                    documents.prepare_document("refusal.pdf", pdf, "refusal_extract", self.draft.case_number, **data)
                read_text.return_value = "Сведения о другом документе:\n" + heading + docket
                self.assertIs(documents.prepare_document("refusal.pdf", pdf, "refusal_extract",
                                                         self.draft.case_number, **data).pdf, pdf)
                self.assertIs(documents.prepare_document("extract.pdf", pdf, "extract",
                                                         self.draft.case_number, **data).pdf, pdf)

    @patch.object(documents, "pdfinfo_from_path", return_value={"Pages": 1})
    @patch.object(documents, "pdf_text_layer")
    def test_official_extract_compares_the_order_date_in_its_case_table(self, read_text, _pdfinfo):
        pdf = b"%PDF-1.6\nsynthetic formats are covered by the browser drill\n"
        heading = "Выписка из протокола № 9 от 02.12.2026 г.\n"
        table = (
            "Номер дела о банкротстве                A99-123/2026\n"
            "Основание проведения процедуры выбора  Определение Арбитражного суда Учебной области от\n"
            "кандидатуры члена Ассоциации для утверждения в  1.12.2026 г.\n"
            "деле о банкротстве\n"
        )
        hearing = "Дата судебного заседания     15.12.2026 г.\n"
        options = {"case_date": "2026-12-01", "protocol_number": "9", "protocol_date": "02.12.2026"}
        read_text.return_value = heading + table + hearing + "\f"
        result = documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number, **options)
        self.assertIs(result.pdf, pdf)
        wrong_act = table.replace("1.12.2026", "8.12.2026")
        read_text.return_value = heading + wrong_act + hearing + "\f"
        with self.assertRaisesRegex(documents.DocumentError, "Другие реквизиты судебного акта"):
            documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number, **options)
        with self.assertRaisesRegex(documents.DocumentError, "Другие реквизиты судебного акта"):
            documents.prepare_document("refusal.pdf", pdf, "refusal_extract", self.draft.case_number, **options)
        for ambiguous in (
            "Сведения о другом документе:\n" + heading + wrong_act,
            heading + table + wrong_act,
            heading + wrong_act.replace("8.12.2026", "31.11.2026"),
            heading + wrong_act.replace("A99-123/2026", "A99-125/2026") + "Упоминается А99-123/2026\n",
            heading + hearing + "\f" + wrong_act,
        ):
            read_text.return_value = ambiguous + "\f"
            self.assertIs(documents.prepare_document(
                "extract.pdf", pdf, "extract", self.draft.case_number, **options).pdf, pdf)

    @patch.object(documents, "pdfinfo_from_path", return_value={"Pages": 1})
    @patch.object(documents, "pdf_text_layer")
    def test_official_extract_compares_the_debtor_in_the_current_act_table(self, read_text, _pdfinfo):
        pdf = b"%PDF-1.6\nsynthetic formats are covered by the browser drill\n"
        heading = "Выписка из протокола № 9 от 02.12.2026 г.\n"
        field = "Наименование (ФИО) должника"
        court = (
            "Арбитражный суд, в производстве которого находится  Арбитражный суд Учебной области\n"
            "дело о банкротстве\n"
        )
        docket = (
            "Номер дела о банкротстве                A99-123/2026\n"
            "Основание проведения процедуры выбора  Определение Арбитражного суда Учебной области от\n"
            "кандидатуры члена Ассоциации для утверждения в  1.12.2026 г.\n"
            "деле о банкротстве\n"
        )
        options = {
            "case_date": "2026-12-01", "protocol_number": "9", "protocol_date": "02.12.2026",
            "debtor_name": "Иванов Иван Иванович",
        }
        read_text.return_value = heading + f"{field}    ИВАНОВА ИВАНА ИВАНОВИЧА\n" + court + docket + "\f"
        prepared = documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number, **options)
        self.assertEqual(prepared.case_check, "matched")
        self.assertIs(prepared.pdf, pdf)
        other = f"{field}    Иванов Пётр Иванович\n"
        read_text.return_value = heading + other + court + docket + "\f"
        with self.assertRaisesRegex(documents.DocumentError, "В выписке указан другой должник"):
            documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number, **options)
        with self.assertRaisesRegex(documents.DocumentError, "В выписке указан другой должник"):
            documents.prepare_document("refusal.pdf", pdf, "refusal_extract", self.draft.case_number, **options)
        for ambiguous in (
            heading + other.replace("Иванов Пётр Иванович", "Данные не указаны") + court + docket,
            heading + f"{field}    Иванов И. И.\n" + other + court + docket,
            heading + other + "Сведения о другом деле приведены ниже.\n" + court + docket,
            heading + "Приложение. Ниже приведён образец формы.\n" + other + court + docket,
            heading + "Сведения о другом должнике приведены ниже.\n" + other + court + docket,
            heading + "«\n" + other + court + docket + "»\n",
            heading + other + court + docket.replace("1.12.2026", "31.11.2026"),
            heading + other + court + docket + "\f" + heading + other.replace("Пётр", "Иван") + court + docket,
        ):
            read_text.return_value = ambiguous + "\f"
            self.assertIs(documents.prepare_document("extract.pdf", pdf, "extract",
                                                     self.draft.case_number, **options).pdf, pdf)
        correct_table = other.replace("Пётр", "Иван") + court + docket
        wrong_extract = heading + other + court + docket
        for later_page in (
            "\nВ приложении цитируется образец:\n«\n\f" + heading + correct_table + "»",
            "\f" + heading.replace("№ 9", "№ 8") + correct_table,
            "\f" + heading.replace("02.12.2026", "03.12.2026") + correct_table,
        ):
            read_text.return_value = wrong_extract + later_page + "\f"
            with self.assertRaisesRegex(documents.DocumentError, "В выписке указан другой должник"):
                documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number, **options)

    @patch.object(documents, "pdfinfo_from_path", return_value={"Pages": 1})
    @patch.object(documents, "pdf_text_layer")
    def test_official_extract_compares_the_chosen_candidate_in_the_current_act_table(self, read_text, _pdfinfo):
        pdf = b"%PDF-1.6\nsynthetic formats are covered by the browser drill\n"
        heading = "Выписка из протокола № 9 от 02.12.2026 г.\n"
        debtor = (
            "Наименование (ФИО) должника    Тестов Иван Иванович\n"
            "Арбитражный суд, в производстве которого находится  Арбитражный суд Учебной области\n"
            "дело о банкротстве\n"
        )
        docket = (
            "Номер дела о банкротстве                A99-123/2026\n"
            "Основание проведения процедуры выбора  Определение Арбитражного суда Учебной области от\n"
            "кандидатуры члена Ассоциации для утверждения в  1.12.2026 г.\n"
            "деле о банкротстве\n"
        )
        field = (
            "ФИО члена Ассоциации, в отношении которого по\n"
            "результатам проведенной процедуры выбора\n"
            "комитетом принято решение о представлении его    Иванов Иван Иванович\n"
            "кандидатуры в целях утверждения в деле о\n"
            "банкротстве\n"
        )
        options = {
            "case_date": "2026-12-01", "protocol_number": "9", "protocol_date": "02.12.2026",
            "practitioner": "Иванов Иван Иванович",
        }
        source = heading + debtor + docket + field
        read_text.return_value = source + "\f"
        self.assertIs(documents.prepare_document(
            "extract.pdf", pdf, "extract", self.draft.case_number, **options,
        ).pdf, pdf)
        wrong_name = source.replace("Иванов Иван Иванович", "Иванов Пётр Иванович")
        for separate_table in (
            "",
            "\f" + heading.replace("№ 9", "№ 8") + docket + field,
            "\f" + heading + debtor.replace("Тестов Иван", "Тестов Пётр") + docket + field,
        ):
            read_text.return_value = wrong_name + separate_table + "\f"
            with self.assertRaisesRegex(documents.DocumentError, "В выписке указан другой арбитражный управляющий"):
                documents.prepare_document("extract.pdf", pdf, "extract", self.draft.case_number, **options)
            self.assertIs(documents.prepare_document(
                "refusal.pdf", pdf, "refusal_extract", self.draft.case_number, **options,
            ).pdf, pdf)
        for ambiguous in (
            wrong_name.replace("Иванов Пётр Иванович", "Имя не указано"),
            wrong_name + "ФИО члена Ассоциации    И. И. Иванов\n",
            wrong_name.replace(docket, docket + "Далее приведён образец формы.\n"),
            wrong_name.replace(docket, docket + "Сведения о другом деле приведены ниже.\n"),
            wrong_name.replace(docket, docket + "Дата судебного заседания    15.12.2026\n"
                               "В другой процедуре выбрали следующую кандидатуру.\n"),
            wrong_name.replace(docket, docket + "«\n") + "»\n",
            wrong_name + "\f" + source,
        ):
            read_text.return_value = ambiguous + "\f"
            self.assertIs(documents.prepare_document(
                "extract.pdf", pdf, "extract", self.draft.case_number, **options,
            ).pdf, pdf)

    @patch.object(documents, "pdfinfo_from_path", return_value={"Pages": 1})
    @patch.object(documents, "pdf_text_layer")
    def test_official_eligibility_form_compares_the_selected_practitioner(self, read_text, _pdfinfo):
        pdf = b"%PDF-1.6\nsynthetic formats are covered by the browser drill\n"
        heading = (
            "Информация об арбитражном управляющем и его соответствии установленным\n"
            "требованиям:\n\n"
        )
        field = "ФИО арбитражного управляющего"
        register = "\nРегистрационный номер по реестру членов Ассоциации    1234\n"
        selected = "Печёра Иван Иванович"
        text = f"{heading}{field}    ПЕЧЕРА ИВАН ИВАНОВИЧ{register}"
        read_text.return_value = text
        prepared = documents.prepare_document(
            "eligibility.pdf", pdf, "eligibility", self.draft.case_number, practitioner=selected,
        )
        self.assertIs(prepared.pdf, pdf)
        self.assertEqual(prepared.case_check, "manual")
        read_text.return_value = f"{heading}{field}    ИВАНОВА ИВАНА ИВАНОВИЧА{register}"
        self.assertEqual(documents.prepare_document(
            "eligibility.pdf", pdf, "eligibility", self.draft.case_number, practitioner="Иванов Иван Иванович",
        ).case_check, "manual")
        for case_line in ("", "Дело № А99-123/2026\n"):
            read_text.return_value = text.replace("ИВАНОВИЧ", "ПЕТРОВИЧ") + case_line
            with self.assertRaisesRegex(documents.DocumentError, "другой арбитражный управляющий"):
                documents.prepare_document(
                    "eligibility.pdf", pdf, "eligibility", self.draft.case_number, practitioner=selected,
                )
            for kind, practitioner in (("cover", selected), ("eligibility", "")):
                self.assertIs(documents.prepare_document(
                    "form.pdf", pdf, kind, self.draft.case_number, practitioner=practitioner,
                ).pdf, pdf)
        wrong_name = text.replace("ИВАНОВИЧ", "ПЕТРОВИЧ")
        for ambiguous in (
            text.replace("ПЕЧЕРА ИВАН ИВАНОВИЧ", "Печера И. П."),
            text.replace("ПЕЧЕРА ИВАН ИВАНОВИЧ", "ДАННЫЕ НЕ УКАЗАНЫ"),
            text.replace("ПЕЧЕРА ИВАН ИВАНОВИЧ", "Фамилия Имя Отчество"),
            wrong_name + f"{field}    Печера И. П.\n",
            wrong_name.replace(heading, "Сведения о документе\n"),
            wrong_name.replace(register, "\nРегистрационный номер отсутствует\n"),
            wrong_name.replace(heading, heading + "Сведения из приложения\n"),
            "Приложение. Ниже приведён образец формы.\n" + wrong_name,
            "«\n" + wrong_name + "»\n",
            "Сопроводительное письмо\n\f" + wrong_name,
        ):
            read_text.return_value = ambiguous
            self.assertEqual(documents.prepare_document(
                "eligibility.pdf", pdf, "eligibility", self.draft.case_number, practitioner=selected,
            ).case_check, "manual")

    def test_only_the_same_currently_reviewed_file_keeps_its_confirmation(self):
        scope = documents.document_scope(self.draft, "consent")
        reviewed_at = datetime(2026, 12, 9, tzinfo=timezone.utc)
        for existing_scope, expiry, contents, keep_review in (
            (scope, self.today, b"original", True),
            (scope, date(2026, 12, 8), b"original", False),
            ("old-scope", self.today, b"original", False),
            (scope, self.today, b"replacement", False),
        ):
            with self.subTest(expiry=expiry, scope=existing_scope, contents=contents):
                db = Mock()
                saved = SimpleNamespace(
                    version=2, scope_digest=existing_scope, filename="original.pdf",
                    original_docx=None, pdf=b"original",
                    reviewed_at=reviewed_at, reviewed_by_id=4,
                    signed_on=date(2026, 12, 1), valid_through=expiry,
                )
                incoming = documents.PreparedDocument("copied.pdf", None, contents, "matched")
                with (
                    patch.object(routes, "_require_assignment", return_value=self.draft),
                    patch.object(routes, "_require_current") as require_current,
                    patch.object(routes, "_file", return_value=saved),
                    patch.object(documents, "office_date", return_value=self.today),
                ):
                    routes._save_upload(db, 3, 1, "consent", scope, "2", incoming)
                require_current.assert_called_once_with(db, self.draft, "consent", scope, "2", saved)
                if keep_review:
                    db.commit.assert_not_called()
                    self.assertEqual((saved.version, saved.reviewed_at, saved.reviewed_by_id), (2, reviewed_at, 4))
                    self.assertEqual(saved.valid_through, self.today)
                else:
                    db.commit.assert_called_once()
                    self.assertEqual((saved.version, saved.pdf, saved.reviewed_at), (3, contents, None))

    def test_same_word_original_keeps_the_reviewed_pdf_after_a_different_conversion(self):
        scope = documents.document_scope(self.draft, "extract")
        db = Mock()
        saved = SimpleNamespace(
            version=2, scope_digest=scope, original_docx=b"word", pdf=b"reviewed-pdf",
            reviewed_at=datetime(2026, 12, 9, tzinfo=timezone.utc), valid_through=None,
        )
        with (
            patch.object(routes, "_require_assignment", return_value=self.draft),
            patch.object(routes, "_require_current"),
            patch.object(routes, "_file", return_value=saved),
        ):
            routes._save_upload(db, 3, 1, "extract", scope, "2",
                                documents.PreparedDocument("copied.docx", b"word", b"new-pdf", "matched"))
        db.commit.assert_not_called()
        self.assertEqual((saved.version, saved.pdf), (2, b"reviewed-pdf"))

    def test_repeat_word_upload_rechecks_the_current_file_under_lock_before_skipping_conversion(self):
        scope = documents.document_scope(self.draft, "extract")
        reviewed = SimpleNamespace(
            scope_digest=scope, original_docx=b"reviewed-word", version=2,
            reviewed_at=self.today, valid_through=None,
        )
        withdrawn = SimpleNamespace(**{**vars(reviewed), "reviewed_at": None})
        user = SimpleNamespace(id=3)
        particulars = {"protocol_number": "", "protocol_date": "", "case_date": "",
                       "debtor_name": self.draft.debtor_card.display_name, "practitioner": self.draft.values["practitioner"]}
        for current, result in ((reviewed, None), (withdrawn, (self.draft.case_number, 3, particulars))):
            with self.subTest(reviewed=current.reviewed_at):
                db = Mock()
                with (
                    patch.object(routes, "_require_assignment", return_value=self.draft) as require_assignment,
                    patch.object(routes, "_require_current") as require_current,
                    patch.object(routes, "_file", side_effect=[reviewed, current]),
                ):
                    started = routes._start_upload(db, user, 1, "extract", scope, "2",
                                                   "copy.docx", b"reviewed-word")
                self.assertEqual(started, result)
                require_assignment.assert_called_with(db, 1, lock=True)
                require_current.assert_called_with(db, self.draft, "extract", scope, "2", current)
                db.commit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
