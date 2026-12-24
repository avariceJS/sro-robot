#!/usr/bin/env python3
"""Run a local synthetic Playwright upload, review, card, and replay journey.

Requires the same explicit empty SRO_ROBOT_ENV_FILE and loopback-only
benchmark settings as bulk_benchmark.py. It uploads generated PDFs and one
bounded synthetic PNG; it never visits SRO.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urljoin, urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect, sync_playwright
from sqlalchemy import func, select
from sqlalchemy.orm import joinedload
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.db.base import SessionLocal
from app.db.models import (
    AssignmentDraft,
    AssignmentDraftRevision,
    DebtorCardDraft,
    DebtorCardDraftRevision,
    IntakeOperation,
    Task,
)
from scripts.dev.bulk_benchmark import make_signed_cookie, require_safe_runtime, select_mixed
from scripts.dev.manual_card_assignment_browser_e2e import allow_loopback
from scripts.dev.quality.entity_scan_smoke import CASES as ENTITY_SCAN_CASES, font_path, write_scanned_pdf


def counts() -> tuple[int, int, int]:
    with SessionLocal() as db:
        return tuple(
            int(db.scalar(select(func.count()).select_from(model)) or 0)
            for model in (Task, IntakeOperation, DebtorCardDraft)
        )


def assert_active_section(page, expected: str) -> None:
    current_links = page.locator("nav.app-nav a[aria-current=page]")
    labels = [link.get_attribute("aria-label") or link.inner_text().strip() for link in current_links.all()]
    if labels != [expected]:
        raise AssertionError(
            f"Expected one active navigation item {expected!r}, found {labels!r}"
        )


def open_upload_results(page, file_count: int) -> list[int]:
    label = "Открыть документ" if file_count == 1 else "Открыть результаты"
    page.locator("#document-upload-status").get_by_role("link", name=label, exact=True).click(timeout=30000)
    if file_count == 1:
        page.wait_for_url("**/tasks/*?intake=*")
        ids = parse_qs(urlsplit(page.url).query)["intake"]
    else:
        page.wait_for_url("**/upload-batches/*/work")
        ids = page.locator("a[data-operation-id]").evaluate_all("links => links.map(link => link.dataset.operationId)")
    if not ids or not all(item.isdigit() for item in ids):
        raise AssertionError("Missing intake receipt")
    page.goto(urljoin(page.url, "/debtors/intake?intake=" + ",".join(ids)))
    return [int(item) for item in ids]


def wait_batch(operation_ids: list[int], expected_count: int, timeout: float = 1200) -> list[Task]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with SessionLocal() as db:
            rows = db.scalars(
                select(Task)
                .options(joinedload(Task.document))
                .where(Task.intake_operation_id.in_(operation_ids))
                .order_by(Task.id)
            ).all()
            if len(rows) == expected_count and all(row.status.value in {"needs_review", "failed"} for row in rows):
                return rows
        time.sleep(0.25)
    raise TimeoutError("Synthetic browser batch did not reach terminal OCR states")


def complete_office_handoff(page, assignment_id: int, screenshot_dir: Path | None = None) -> None:
    form = page.locator("#assignment-edit-form")
    finish = form.get_by_role("button", name="Завершить назначение")
    original_version = int(form.locator('[name="version"]').input_value())
    finish.click()
    page.get_by_role("alert").filter(has_text="Арбитражный управляющий").wait_for()
    form.locator('[name="arbitration_court"]').fill("Арбитражный суд Учебной области")
    form.locator('[name="case_date"]').fill("14.10.2099")
    form.locator('[name="next_hearing"]').fill("")
    form.locator('[name="outgoing_number"]').fill("Учебный-17")
    form.locator('[name="protocol_number"]').fill("4")
    form.locator('[name="protocol_item_number"]').fill("2")
    form.locator('[name="protocol_date"]').fill("")
    missing = page.locator("#assignment-missing-notice")
    mode = form.locator('[name="workflow_mode"]')
    mode.select_option("refusal")
    expect(missing.get_by_role("link")).to_have_text(["Дата протокола"], timeout=3000)
    mode.select_option("normal")
    expect(missing.get_by_role("link")).to_have_text(["Дата протокола", "Арбитражный управляющий"], timeout=3000)
    practitioner = page.get_by_role("combobox", name="Арбитражный управляющий")
    practitioner.fill("Учебный")
    page.get_by_role("listbox", name="Управляющие из реестра СРО").get_by_role("option").wait_for()
    expect(form.locator('[name="practitioner_reference"]')).to_have_value("")
    practitioner.press("ArrowDown")
    practitioner.press("Enter")
    expect(form.locator('[name="practitioner_reference"]')).to_have_value("synthetic-manager")
    form.get_by_label("Дата назначения АУ").fill("15.10.2099")
    date_link = missing.get_by_role("link", name="Дата протокола", exact=True)
    expect(missing.get_by_role("link")).to_have_text(["Дата протокола"], timeout=3000)
    finish.click()
    expect(page.get_by_role("alert").filter(has_text="Дата протокола")).to_be_visible()
    expect(form.locator('[name="outgoing_number"]')).to_have_value("Учебный-17")
    expect(missing.get_by_role("link")).to_have_text(["Дата протокола"], timeout=3000)
    with SessionLocal() as db:
        if db.get(AssignmentDraft, assignment_id).version != original_version:
            raise AssertionError("An incomplete finish attempt changed the stored draft")
    if screenshot_dir is not None:
        missing.screenshot(path=str(screenshot_dir / "assignment-missing-field-desktop.png"))
        viewport = page.viewport_size
        page.set_viewport_size({"width": 390, "height": 844})
        missing.screenshot(path=str(screenshot_dir / "assignment-missing-field-mobile.png"))
        if viewport is not None:
            page.set_viewport_size(viewport)
    date_link.focus()
    date_link.press("Enter")
    protocol_date = form.locator('[name="protocol_date"]')
    expect(protocol_date).to_be_focused()
    protocol_date.fill("20.10.2099")
    expect(missing).to_be_hidden()
    protocol_date.fill("")
    expect(date_link).to_be_visible()
    protocol_date.fill("20.10.2099")
    finish.click()
    page.wait_for_url(f"**/assignments/{assignment_id}?saved=1")
    with SessionLocal() as db:
        draft = db.get(AssignmentDraft, assignment_id)
        if (
            draft.status != "ready_for_review"
            or draft.values["practitioner_reference"] != "synthetic-manager"
            or draft.values["practitioner_appointment_date"] != "15.10.2099"
            or draft.values["outgoing_debtor_card_id"] != str(draft.debtor_card_id)
        ):
            raise AssertionError("The completed office assignment did not persist its ready state and links")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:18082")
    parser.add_argument("--count", type=int, default=3, help="valid corpus PDFs; two isolated failure inputs are added")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--screenshot-dir", type=Path, required=True)
    parser.add_argument("--entity-flow", action="store_true",
                        help="also upload synthetic company/IP scans through review and internal assignment")
    parser.add_argument("--repeat-same-bytes", action="store_true",
                        help="verify explicit reprocessing creates a separate task but refuses a duplicate person card")
    parser.add_argument("--complete-office-handoff", action="store_true",
                        help="test completion with the local synthetic-manager catalogue entry named Учебный")
    parser.add_argument("--headed", action="store_true",
                        help="run Chromium with its PDF viewer enabled for visual preview checks")
    args = parser.parse_args()
    require_safe_runtime(args.base_url)
    manifest = json.loads((args.corpus / "manifest.json").read_text(encoding="utf-8"))
    docs = manifest["documents"]
    if args.count not in {3, 21, 50}:
        raise SystemExit("Browser E2E supports 3, 21, or 50 valid PDF inputs")
    selected = (
        docs[4:6] + [next(item for item in docs if item["kind"] == "scan_low")]
        if args.count == 3
        else select_mixed(docs, args.count)
    )
    if len(selected) != args.count or len({item["sha256"] for item in selected}) != args.count:
        raise SystemExit("Expected unique synthetic browser inputs")
    before = counts()
    if before != (0, 0, 0):
        raise SystemExit("Browser E2E requires a fresh synthetic benchmark database")
    args.screenshot_dir.mkdir(parents=True, exist_ok=True)
    corrupt_path = args.screenshot_dir / "synthetic-corrupt.pdf"
    corrupt_path.write_bytes(b"%PDF-1.4\nsynthetic truncated cross-reference\n%%EOF\n")
    oversized_image_path = args.screenshot_dir / "synthetic-overlimit.png"
    Image.new("1", (4000, 4000), color=1).save(oversized_image_path, format="PNG")
    intake_paths = [str(args.corpus / item["filename"]) for item in selected]
    intake_paths.extend([str(corrupt_path), str(oversized_image_path)])
    expected_task_count = args.count + 2
    cookie, _user_id = make_signed_cookie()
    base = args.base_url.rstrip("/")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=not args.headed)
        context = browser.new_context(accept_downloads=True)
        context.route("**/*", allow_loopback)
        context.add_cookies([{"name": "session", "value": cookie, "url": base}])
        page = context.new_page()
        page.goto(base + "/debtors/intake", wait_until="networkidle")
        assert_active_section(page, "Поиск в КАД")
        page.get_by_role("link", name="Общая загрузка", exact=True).click()
        page.locator('input[name="files"]').set_input_files(intake_paths)
        page.get_by_role("button", name="Загрузить").click()
        operation_ids = open_upload_results(page, expected_task_count)
        rows = wait_batch(operation_ids, expected_task_count)
        if sum(row.status.value == "needs_review" for row in rows) != args.count or sum(
            row.status.value == "failed" for row in rows
        ) != 2:
            raise AssertionError(f"Expected {args.count} valid reviews and two isolated invalid-input failures")
        failed_task_id = next(row.id for row in rows if row.status.value == "failed")
        page.goto(f"{base}/tasks/{failed_task_id}", wait_until="domcontentloaded")
        recovery_form = page.locator(f'form[action$="/tasks/{failed_task_id}/retry-ocr"]')
        recovery_form.get_by_role("button", name="Повторить распознавание исходного документа").wait_for()
        if not recovery_form.locator('input[name="failure_history_id"]').input_value().isdigit():
            raise AssertionError("Failed OCR page did not bind the retry to its recorded failure")
        large_image_task_id = next(
            row.id for row in rows if row.document.filename == oversized_image_path.name
        )
        with page.expect_response(
            lambda response: response.url.endswith(f"/tasks/{large_image_task_id}/document/preview?raster=1&page=1")
        ) as image_preview_info:
            page.goto(f"{base}/tasks/{large_image_task_id}", wait_until="domcontentloaded")
        image_preview_response = image_preview_info.value
        if image_preview_response.status != 415:
            raise AssertionError(
                f"Oversized source image preview returned HTTP {image_preview_response.status}, expected 415"
            )
        failed_viewer = page.locator("[data-tiff-preview]")
        expect(failed_viewer.locator("[data-tiff-page-notice]")).to_contain_text("Оригинал можно скачать выше")
        expect(failed_viewer.locator("[data-tiff-page-image]")).to_be_hidden()
        expect(failed_viewer.get_by_role("button", name="Повторить просмотр")).to_be_hidden()
        source_download = page.get_by_role("link", name="Скачать оригинал")
        download_url = urljoin(base + "/", source_download.get_attribute("href") or "")
        download_response = page.request.get(download_url)
        original_downloaded = download_response.body()
        if (
            download_response.status != 200
            or hashlib.sha256(original_downloaded).hexdigest()
            != hashlib.sha256(oversized_image_path.read_bytes()).hexdigest()
        ):
            raise AssertionError("Bounded preview failure changed or blocked the original image download")
        page.screenshot(path=str(args.screenshot_dir / "oversized-image-preview-fallback.png"), full_page=True)
        manual_source = selected[-1]
        low_scan_task_id = next(row.id for row in rows if row.document.filename == manual_source["filename"])
        intake_value = ",".join(str(item) for item in operation_ids)
        page.goto(f"{base}/debtors/intake?intake={intake_value}", wait_until="networkidle")
        dashboard_first_page_rows = page.locator("tbody tr").count()
        next_page_link = page.locator("a").filter(has_text="Дальше").first
        dashboard_second_page_rows = 0
        dashboard_page_size = 50  # app.services.bulk.PAGE_SIZE at the measured source revision
        if expected_task_count > dashboard_page_size:
            if dashboard_first_page_rows != dashboard_page_size or next_page_link.count() != 1:
                raise AssertionError("Bulk dashboard did not expose its first paginated page")
            next_page_link.click()
            page.wait_for_load_state("networkidle")
            dashboard_second_page_rows = page.locator("tbody tr").count()
            if dashboard_second_page_rows != expected_task_count - dashboard_page_size:
                raise AssertionError("Dashboard page 2 row count differs from remaining scoped synthetic tasks")
        elif dashboard_first_page_rows != expected_task_count or next_page_link.count():
            raise AssertionError("Small synthetic dashboard row count or pagination differs")
        page.goto(f"{base}/debtors/intake?intake={intake_value}", wait_until="networkidle")
        review_count = sum(row.status.value == "needs_review" for row in rows)
        status_filter = page.get_by_role("navigation", name="Фильтр статуса заданий")
        status_filter.get_by_role("link", name=f"Нужна проверка ({review_count})", exact=True).click()
        page.wait_for_load_state("networkidle")
        with SessionLocal() as db:
            automatic_card_count = int(db.scalar(select(func.count()).select_from(DebtorCardDraft)) or 0)
        uploaded_counts = counts()
        if uploaded_counts != (expected_task_count, len(operation_ids), automatic_card_count):
            raise AssertionError(
                f"Expected bulk upload counts ({expected_task_count}, {len(operation_ids)}, "
                f"{automatic_card_count}), got {uploaded_counts}"
            )
        if page.locator("tbody tr").count() != min(review_count, dashboard_page_size) or automatic_card_count < 2:
            raise AssertionError("Review worklist did not include the pending synthetic documents")
        if status_filter.locator('[aria-current="page"]').inner_text() != f"Нужна проверка ({review_count})":
            raise AssertionError("Review count and selected filter must be shown together")
        expect(status_filter.get_by_role("link", name="Карточка проверена (0)", exact=True)).to_have_count(0)
        status_filter.get_by_role("link", name=f"Все ({expected_task_count})", exact=True).wait_for()
        filter_rows = status_filter.get_by_role("link").evaluate_all(
            "links => new Set(links.map(link => Math.round(link.getBoundingClientRect().top))).size"
        )
        if filter_rows > 2:
            raise AssertionError(f"Status filters occupy {filter_rows} desktop rows")
        args.screenshot_dir.joinpath("dashboard.png").parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(args.screenshot_dir / "dashboard.png"), full_page=True)

        prepared_rows = page.locator('tbody tr[data-card-state="prepared"]')
        expect(prepared_rows.first.locator('[data-state="needs_review"]')).to_be_visible()
        target_row = prepared_rows.first
        source_filename = target_row.locator("td").first.inner_text().splitlines()[0].strip()
        source_item = next(item for item in selected if item["filename"] == source_filename)
        target_row.locator("a").filter(has_text="Проверить").first.click()
        page.wait_for_url("**/tasks/*")
        prepared_card_source_task_id = int(urlsplit(page.url).path.rsplit("/", 1)[1])
        with page.expect_download() as download_info:
            page.get_by_role("link", name="Скачать оригинал").click()
        download_path = args.screenshot_dir / "source-download.pdf"
        download_info.value.save_as(str(download_path))
        downloaded_hash = hashlib.sha256(download_path.read_bytes()).hexdigest()
        if downloaded_hash != source_item["sha256"]:
            raise AssertionError("Downloaded synthetic source hash differs from uploaded bytes")

        page.goto(f"{base}/debtors/intake?intake={intake_value}&status=needs_review", wait_until="networkidle")
        card_link = prepared_rows.first.get_by_role("link", name="Внутренняя карточка", exact=True)
        original_size = page.viewport_size
        page.set_viewport_size({"width": 390, "height": 844})
        card_preview_requests = []

        def watch_card_preview(request):
            preview = urlsplit(request.url)
            if (preview.path == f"/tasks/{prepared_card_source_task_id}/document/preview"
                    and parse_qs(preview.query).get("raster") == ["1"]):
                card_preview_requests.append(preview.path)

        page.on("request", watch_card_preview)
        card_link.click()
        page.wait_for_url("**/debtors/*")
        page.wait_for_load_state("networkidle")
        assert_active_section(page, "Физические лица")
        assert not card_preview_requests
        source_viewer = page.locator("#debtor-source-preview")
        source_viewer.scroll_into_view_if_needed()
        card_preview = source_viewer.locator('#source-image[data-loaded-page="1"]')
        expect(card_preview).to_be_visible()
        assert card_preview_requests
        page.remove_listener("request", watch_card_preview)
        assert card_preview.evaluate("image => image.complete && image.naturalWidth > 0")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        with page.expect_download() as source_download:
            page.get_by_role("link", name="Скачать оригинал", exact=True).click()
        assert hashlib.sha256(source_download.value.path().read_bytes()).hexdigest() == downloaded_hash
        card_preview.screenshot(path=str(args.screenshot_dir / "debtor-source-mobile.png"))
        page.set_viewport_size(original_size)
        card_preview.scroll_into_view_if_needed()
        page.screenshot(path=str(args.screenshot_dir / "prepared-card.png"), full_page=True)
        prepared_card_id = int(urlsplit(page.url).path.rsplit("/", 1)[1])
        card_form = page.locator("#debtor-edit-form")
        expect(card_form.locator('[name="snils"]')).to_have_count(0)
        empty_optional_before = {
            name: card_form.locator(f'[name="{name}"]').input_value()
            for name in ("court",)
        }
        if any(value != "" for value in empty_optional_before.values()):
            raise AssertionError(f"Empty optional fields render non-empty before edit: {empty_optional_before}")
        page.goto(f"{base}/tasks/{prepared_card_source_task_id}", wait_until="domcontentloaded")
        page.locator('#review-form [name="address"]').fill(
            "101000, вымышленный город Макетный, улица Учебная, дом 1, квартира 99"
        )
        local_save = page.get_by_role("button", name="Сохранить на нашем сайте", exact=True)
        if local_save.count():
            local_save.click()
            page.wait_for_url(f"{base}/debtors/{prepared_card_id}?created=1")
            expect(page.locator("#debtor-edit-form")).to_be_visible()
            page.get_by_role("button", name="Создать назначение", exact=True).click()
            page.wait_for_url("**/assignments/*")
        else:
            page.get_by_role("button", name="Подтвердить и подготовить назначение", exact=True).click()
            page.wait_for_url("**/assignments/*?created=1")
        person_assignment_id = int(urlsplit(page.url).path.rsplit("/", 1)[1])
        with SessionLocal() as db:
            person_assignment = db.get(AssignmentDraft, person_assignment_id)
            if (
                person_assignment.debtor_card_id != prepared_card_id
                or person_assignment.source_task_id != prepared_card_source_task_id
                or person_assignment.status != "awaiting_information"
                or person_assignment.values.get("practitioner_reference")
            ):
                raise AssertionError("Confirmed person card did not open a source-bound pending assignment")
        assignment_url = page.url
        page.goto(f"{base}/debtors/intake?intake={intake_value}&status=prepared", wait_until="domcontentloaded")
        status_filter.get_by_role("link", name="Карточка проверена (1)", exact=True).wait_for()
        reviewed_row = page.locator("tbody tr").filter(has_text=source_filename)
        reviewed_row.get_by_role("link", name="Внутренняя карточка", exact=True).wait_for()
        if page.locator("tbody tr").count() != 1 or reviewed_row.get_by_text("Проверена сотрудником", exact=False).count() != 1:
            raise AssertionError("The reviewed-card filter did not contain just the confirmed document")
        page.goto(assignment_url, wait_until="domcontentloaded")
        if args.complete_office_handoff:
            complete_office_handoff(page, person_assignment_id, args.screenshot_dir)
        page.locator(f'a[href$="/debtors/{prepared_card_id}"]').first.click()
        page.wait_for_url(f"**/debtors/{prepared_card_id}")
        empty_optional_after = {
            name: page.locator("#debtor-edit-form").locator(f'[name="{name}"]').input_value()
            for name in ("court",)
        }
        if any(value != "" for value in empty_optional_after.values()):
            raise AssertionError(f"Empty optional fields changed after card edit: {empty_optional_after}")
        with SessionLocal() as db:
            card = db.get(DebtorCardDraft, prepared_card_id)
            revisions = db.scalars(
                select(DebtorCardDraftRevision).where(
                    DebtorCardDraftRevision.debtor_card_id == prepared_card_id
                )
            ).all()
            if card is None or card.preparation_state != "reviewed" or card.version != 2 or len(revisions) != 2:
                raise AssertionError("Prepared card edit did not create the expected reviewed revision")

        replay_page = context.new_page()
        replay_page.goto(base + "/debtors/intake", wait_until="networkidle")
        replay_page.get_by_role("link", name="Общая загрузка", exact=True).click()
        replay_page.locator('input[name="files"]').set_input_files(intake_paths)
        replay_page.get_by_role("button", name="Загрузить").click()
        replay_operation_ids = open_upload_results(replay_page, expected_task_count)
        if replay_operation_ids != operation_ids:
            raise AssertionError(f"Replay changed operation identities: {operation_ids} -> {replay_operation_ids}")
        replay_counts = counts()
        if replay_counts != (expected_task_count, len(operation_ids), automatic_card_count):
            raise AssertionError(
                f"Exact replay created new rows: expected ({expected_task_count}, {len(operation_ids)}, "
                f"{automatic_card_count}), got {replay_counts}"
            )

        repeated_source_task_id = None
        repeated_source_card_id = None
        repeat_result = {"ran": False}
        if args.repeat_same_bytes:
            cards_before_repeat = counts()[2]
            with SessionLocal() as db:
                candidate = db.scalar(
                    select(Task)
                    .join(DebtorCardDraft, DebtorCardDraft.source_task_id == Task.id)
                    .where(Task.intake_operation_id.in_(operation_ids), Task.scenario == "person_card")
                    .order_by(Task.id)
                )
                if candidate is None:
                    raise AssertionError("Synthetic corpus has no automatically prepared person card to repeat")
                repeated_source_task_id = candidate.id
                repeated_source_card_id = db.scalar(
                    select(DebtorCardDraft.id).where(DebtorCardDraft.source_task_id == candidate.id)
                )
                repeated_source_filename = candidate.document.filename
                repeated_source_item = next(
                    item for item in selected if item["filename"] == repeated_source_filename
                )
            repeat_page = context.new_page()
            repeat_page.goto(base + "/debtors/intake", wait_until="networkidle")
            repeat_page.get_by_role("link", name="Общая загрузка", exact=True).click()
            repeat_page.locator('input[name="files"]').set_input_files(
                str(args.corpus / repeated_source_item["filename"])
            )
            repeat_page.locator("#upload-options summary").click()
            repeat_page.locator('input[name="new_processing_run"]').check()
            repeat_page.get_by_role("button", name="Загрузить").click()
            repeated_operation_ids = open_upload_results(repeat_page, 1)
            if len(repeated_operation_ids) != 1 or repeated_operation_ids[0] in operation_ids:
                raise AssertionError("Intentional same-byte reprocessing reused the prior intake operation")
            repeated_rows = wait_batch(repeated_operation_ids, 1)
            if repeated_rows[0].status.value != "needs_review":
                raise AssertionError("Repeated synthetic document did not return to its review state")
            with SessionLocal() as db:
                original = db.get(Task, repeated_source_task_id)
                repeated = db.get(Task, repeated_rows[0].id)
                card = db.get(DebtorCardDraft, repeated_source_card_id)
                new_card = db.scalar(
                    select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == repeated.id)
                )
                all_cards = int(db.scalar(select(func.count()).select_from(DebtorCardDraft)) or 0)
                if (
                    original is None or repeated is None or card is None
                    or original.id == repeated.id
                    or original.intake_operation_id == repeated.intake_operation_id
                    or original.intake_item_id == repeated.intake_item_id
                    or original.document_id != repeated.document_id
                    or new_card is not None
                    or all_cards != cards_before_repeat
                    or repeated.recognized.get("_internal_preparation_v1", {}).get("reason") != "possible_duplicate"
                    or repeated.recognized.get("_internal_preparation_v1", {}).get("possible_card_id") != card.id
                ):
                    raise AssertionError("Repeated occurrence did not preserve provenance and block a duplicate person card")
            repeat_result = {
                "ran": True,
                "new_operation_id": repeated_operation_ids[0],
                "new_task_id": repeated_rows[0].id,
                "same_document_id": repeated_rows[0].document_id,
                "distinct_intake_item": True,
                "duplicate_person_card_refused_with_existing_card_reference": True,
                "card_count_unchanged": True,
            }
        manual_row = replay_page.locator("tbody tr").filter(has_text=manual_source["filename"])
        if not manual_row.count():
            replay_page.locator("a").filter(has_text="Дальше").first.click()
            replay_page.wait_for_load_state("networkidle")
            manual_row = replay_page.locator("tbody tr").filter(has_text=manual_source["filename"])
        if manual_row.count() != 1:
            raise AssertionError("Pagination did not expose the selected ambiguous synthetic task")
        preview_path = f"/tasks/{low_scan_task_id}/document/preview"
        with replay_page.expect_response(
            lambda response: urlsplit(response.url).path == preview_path
            and parse_qs(urlsplit(response.url).query).get("raster") == ["1"]
            and response.ok
        ) as preview_response_info:
            manual_row.locator("a").filter(has_text="Проверить").first.click()
            replay_page.locator("[data-tiff-preview]").scroll_into_view_if_needed()
        replay_page.wait_for_url("**/tasks/*")
        if parse_qs(urlsplit(replay_page.url).query).get("intake") != [intake_value]:
            raise AssertionError("Review did not preserve the exact replayed upload context")
        assert_active_section(replay_page, "Сверка")
        preview_response = preview_response_info.value
        replay_page.locator('#source-image[data-loaded-page="1"]').wait_for()
        raster_readback = replay_page.request.get(preview_response.url)
        raster_headers = raster_readback.headers
        if (preview_response.status != 200
                or raster_readback.status != 200
                or raster_headers.get("content-type") != "image/png"
                or raster_headers.get("x-document-page") != "1"
                or raster_headers.get("x-content-type-options") != "nosniff"
                or raster_headers.get("cache-control") != "no-store"
                or not raster_readback.body().startswith(b"\x89PNG\r\n\x1a\n")):
            raise AssertionError(
                f"Inline source preview did not return a verified private page image: "
                f"status={preview_response.status}, api={raster_readback.status}, type={raster_headers.get('content-type')!r}, "
                f"page={raster_headers.get('x-document-page')!r}, cache={raster_headers.get('cache-control')!r}"
            )
        # The raw response supports the sandboxed work-package PDF viewer.
        preview_body_response = replay_page.request.get(base + preview_path)
        preview_headers = preview_body_response.headers
        preview_body = preview_body_response.body()
        if (
            preview_body_response.status != 200
            or preview_headers.get("content-type", "").split(";", 1)[0] != "application/pdf"
            or not preview_body.startswith(b"%PDF-")
            or preview_headers.get("x-content-type-options") != "nosniff"
            or preview_headers.get("x-frame-options") != "SAMEORIGIN"
            or preview_headers.get("content-security-policy")
            != "default-src 'none'; sandbox; frame-ancestors 'self'"
            or preview_headers.get("cache-control") != "no-store"
        ):
            raise AssertionError(
                "Source preview did not return the verified, private, sandboxed PDF response: "
                f"api_status={preview_body_response.status}, "
                f"content_type={preview_headers.get('content-type')!r}, "
                f"signature={preview_body[:5]!r}, "
                f"nosniff={preview_headers.get('x-content-type-options')!r}, "
                f"csp={preview_headers.get('content-security-policy')!r}, "
                f"cache={preview_headers.get('cache-control')!r}"
            )
        manual_button = replay_page.locator('#review-form button[formaction*="approve-internal-card"]:is(:not([name]), [name="save_and_exit"])')
        if manual_button.count() != 1:
            raise AssertionError("Ambiguous scan review did not expose one-action card approval")
        expected = manual_source
        date_input = replay_page.locator('#review-form [name="doc_date"]')
        initial_date = date_input.input_value()
        if initial_date != expected["doc_date"]:
            raise AssertionError("Low-resolution date cross-check did not reach the employee review form")
        date_warning = replay_page.locator("#review-warning-doc_date")
        if (date_input.get_attribute("aria-describedby") != "review-warning-doc_date"
                or "Распознавание даты расходится при другом масштабе" not in date_warning.inner_text()
                or not date_warning.is_visible()):
            raise AssertionError("Low-resolution alternate date lacked a visible warning on its own field")
        if replay_page.locator('[data-field-source-marker="doc_date"]').count():
            raise AssertionError("Alternate date borrowed the original OCR reading's source boxes")
        replay_page.screenshot(path=str(args.screenshot_dir / "low-resolution-date-review.png"), full_page=True)
        for name, value in (
            ("fio_raw", expected["fio"]),
            ("inn", expected["inn"]),
            ("case_number", expected["case_number"]),
            ("doc_date", expected["doc_date"]),
            ("address", "101000, вымышленный город Макетный, улица Учебная, дом 1"),
        ):
            field = replay_page.locator(f'#review-form [name="{name}"]')
            if field.count():
                field.fill(value)
        exits_to_kad = manual_button.get_attribute("name") == "save_and_exit"
        manual_button.click()
        try:
            replay_page.wait_for_url(f"{base}/debtors/intake" if exits_to_kad else "**/debtors/*?created=1", timeout=10000)
        except PlaywrightTimeoutError as exc:
            raise AssertionError("Manual one-action review did not prepare an internal card") from exc
        with SessionLocal() as db:
            manual_card = db.scalar(
                select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == low_scan_task_id)
            )
            if manual_card is None:
                raise AssertionError("Manual review did not create the synthetic internal card")
            manual_state = manual_card.preparation_state
            persisted_date = manual_card.values["doc_date"]["value"]
            if persisted_date != expected["doc_date"]:
                raise AssertionError("Employee-confirmed alternate date did not reach the reviewed card")
        entity_flow_result = {"ran": False}
        if args.entity_flow:
            with TemporaryDirectory(prefix="sro-entity-browser-") as entity_dir_name:
                entity_dir = Path(entity_dir_name)
                entity_font = font_path()
                entity_paths = []
                duplicate_company_case = dict(
                    ENTITY_SCAN_CASES[0], name="legal_entity_duplicate",
                    expected_case="А99-54321/2099",
                    lines=tuple(
                        "Дело А99-54321/2099" if line == "Дело А99-12345/2099" else line
                        for line in ENTITY_SCAN_CASES[0]["lines"]
                    ),
                )
                entity_browser_cases = [*ENTITY_SCAN_CASES, duplicate_company_case]
                for case in entity_browser_cases:
                    pdf_path = entity_dir / f"{case['name']}.pdf"
                    write_scanned_pdf(pdf_path, case["lines"], entity_font)
                    entity_paths.append(pdf_path)
                entity_page = context.new_page()
                entity_page.goto(base + "/debtors/intake", wait_until="networkidle")
                entity_page.get_by_role("link", name="Общая загрузка", exact=True).click()
                entity_page.locator('input[name="files"]').set_input_files([str(path) for path in entity_paths])
                entity_page.get_by_role("button", name="Загрузить").click()
                entity_operation_ids = open_upload_results(entity_page, len(entity_browser_cases))
                entity_tasks = wait_batch(entity_operation_ids, len(entity_browser_cases))
                by_name = {row.document.filename: row for row in entity_tasks}
                if len(by_name) != len(entity_browser_cases) or any(
                    row.status.value != "needs_review" or row.scenario != "entity_review"
                    for row in entity_tasks
                ):
                    raise AssertionError("Mixed company/IP upload did not route both scans to entity review")

                entity_card_ids = []
                assignment_ids = []
                duplicate_refused = False
                corrected_company_saved = False
                assignment_replay_after_navigation = False
                assignment_waiting_state_saved = False
                for case in entity_browser_cases:
                    row = by_name[f"{case['name']}.pdf"]
                    entity_page.goto(f"{base}/tasks/{row.id}", wait_until="domcontentloaded")
                    entity_page.locator('#source-image[data-loaded-page="1"]').wait_for()
                    entity_download = entity_page.get_by_role("link", name="Скачать оригинал")
                    source_response = entity_page.request.get(urljoin(entity_page.url, entity_download.get_attribute("href")))
                    if source_response.status != 200 or source_response.body() != (entity_dir / row.document.filename).read_bytes():
                        raise AssertionError("Entity review did not retain its authenticated original")
                    review_form = entity_page.locator("#review-form")
                    kind = review_form.locator('[name="entity_kind"]')
                    if kind.input_value() != case["expected_kind"]:
                        raise AssertionError("OCR debtor kind differs from synthetic scan label")
                    assert_active_section(entity_page, "Общая загрузка")
                    if case["expected_kind"] == "legal_entity":
                        expect(review_form.locator('[name="legal_name"]')).to_be_visible()
                        expect(review_form.locator('[name="debtor_name"]')).to_be_hidden()
                        expect(review_form.locator('[name="ogrnip"]')).to_be_hidden()
                    else:
                        expect(review_form.locator('[name="debtor_name"]')).to_be_visible()
                        expect(review_form.locator('[name="legal_name"]')).to_be_hidden()
                        expect(review_form.locator('[name="ogrn"]')).to_be_hidden()
                    if case["name"] == "legal_entity":
                        alternate_name = review_form.locator('[name="debtor_name"]')
                        kind.select_option("")
                        expect(alternate_name).to_be_visible()
                        kind.select_option("sole_proprietor")
                        expect(alternate_name).to_be_visible()
                        expect(review_form.locator('[name="legal_name"]')).to_be_visible()
                        alternate_name.fill("Синтетическое исправление")
                        kind.select_option("legal_entity")
                        expect(alternate_name).to_be_visible()
                        expect(alternate_name).to_have_value("Синтетическое исправление")
                        alternate_name.fill("")
                        kind.focus()
                        kind.select_option("sole_proprietor")
                        kind.select_option("legal_entity")
                        expect(alternate_name).to_be_hidden()
                    entity_page.locator('#review-form [name="case_number"]').fill(case["expected_case"])
                    entity_page.locator('#review-form [name="doc_date"]').fill(case["expected_date"])
                    if case["name"] == "legal_entity":
                        entity_page.locator('#review-form [name="legal_name"]').fill(
                            "ООО «Исправлено сотрудником»"
                        )
                        entity_page.screenshot(path=str(args.screenshot_dir / "entity-review.png"), full_page=True)
                        desktop_size = entity_page.viewport_size
                        entity_page.set_viewport_size({"width": 390, "height": 844})
                        assert entity_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                        review_form.screenshot(path=str(args.screenshot_dir / "entity-review-mobile.png"))
                        entity_page.set_viewport_size(desktop_size)
                    entity_page.get_by_role("button", name="Подтвердить и подготовить назначение", exact=True).click()
                    if case["name"] == "legal_entity_duplicate":
                        entity_page.wait_for_url(f"**/tasks/{row.id}?internal_card=duplicate")
                        matching_card_id = entity_card_ids[0]
                        match = entity_page.get_by_role("region", name="Проверенная карточка должника")
                        if not (match.get_by_role("link").get_attribute("href") or "").endswith(f"/debtors/{matching_card_id}"):
                            raise AssertionError("Duplicate review did not identify the existing reviewed company")
                        with SessionLocal() as db:
                            if db.scalar(select(AssignmentDraft).where(AssignmentDraft.source_task_id == row.id)) is not None:
                                raise AssertionError("Duplicate review created an assignment before the employee selected the card")
                        entity_page.goto(f"{base}/tasks/{row.id}", wait_until="domcontentloaded")
                        entity_page.locator('#source-image[data-loaded-page="1"]').wait_for()
                        entity_page.screenshot(path=str(args.screenshot_dir / "entity-existing-card.png"), full_page=True)
                        entity_page.get_by_role("button", name="Подготовить назначение по найденной карточке").click()
                        entity_page.wait_for_url("**/assignments/*?created=1")
                        with SessionLocal() as db:
                            reused = db.execute(select(AssignmentDraft).where(AssignmentDraft.source_task_id == row.id)).scalar_one()
                            if (reused.debtor_card_id != matching_card_id or reused.case_number != case["expected_case"]
                                    or reused.values["case_date"] != case["expected_date"]
                                    or reused.status != "awaiting_information"):
                                raise AssertionError("Company reuse lost the new act's details or linked another debtor")
                            assignment_ids.append(reused.id)
                        duplicate_refused = True
                        continue
                    entity_page.wait_for_url("**/assignments/*?created=1")
                    assignment_id = int(urlsplit(entity_page.url).path.rsplit("/", 1)[1])
                    assignment_ids.append(assignment_id)
                    with SessionLocal() as db:
                        assignment = db.get(AssignmentDraft, assignment_id)
                        if (
                            assignment is None or assignment.source_task_id != row.id
                            or assignment.status != "awaiting_information"
                            or assignment.case_number != case["expected_case"]
                            or assignment.values["case_date"] != case["expected_date"]
                            or assignment.values.get("practitioner_reference")
                        ):
                            raise AssertionError("Entity confirmation did not open a source-bound pending assignment")
                        card_id = assignment.debtor_card_id
                        assignment_count = int(db.scalar(select(func.count()).select_from(AssignmentDraft)) or 0)
                    entity_card_ids.append(card_id)
                    if case["name"] == "legal_entity":
                        entity_page.locator(f'a[href$="/debtors/{card_id}"]').first.click()
                        entity_page.wait_for_url(f"**/debtors/{card_id}")
                        entity_page.screenshot(path=str(args.screenshot_dir / "entity-card.png"), full_page=True)
                        entity_page.go_back(wait_until="domcontentloaded")
                    with SessionLocal() as db:
                        card = db.get(DebtorCardDraft, card_id)
                        if card is None or card.preparation_state != "reviewed" or card.entity_kind != case["expected_kind"]:
                            raise AssertionError("Employee confirmation did not create the expected reviewed internal card")
                        if card.inn != case["expected_inn"]:
                            raise AssertionError("Reviewed internal card lost its synthetic identifier")
                        if case["name"] == "legal_entity" and card.display_name != "ООО «Исправлено сотрудником»":
                            raise AssertionError("Employee correction was not applied to the internal card")
                        if case["name"] == "legal_entity":
                            corrected_company_saved = True
                    if case["name"] == "legal_entity":
                        applicant_address = "101000, учебный адрес заявителя, дом 7"
                        assignment_form = entity_page.locator("#assignment-edit-form")
                        assignment_form.get_by_text("Дополнительные сведения назначения", exact=True).click()
                        assignment_form.locator('[name="applicant_address"]').fill(applicant_address)
                        assignment_form.locator('[name="comments"]').fill(
                            "Ожидаем сведения об управляющем"
                        )
                        assignment_form.locator('[name="status"]').select_option(
                            "awaiting_information"
                        )
                        assignment_form.get_by_role(
                            "button", name="Сохранить черновик"
                        ).click()
                        entity_page.wait_for_url(
                            f"**/assignments?saved={assignment_id}"
                        )
                        expect(entity_page.get_by_role("status").filter(has_text="Черновик сохранён")).to_be_visible()
                        assignment_link_selector = f'a[href$="/assignments/{assignment_id}"]'
                        assignment_row = entity_page.locator("tbody tr").filter(
                            has=entity_page.locator(assignment_link_selector),
                        )
                        if assignment_row.count() != 1 or "Требует заполнения" not in assignment_row.inner_text():
                            raise AssertionError(
                                "Assignment worklist did not show the saved awaiting-information state: "
                                f"matching_rows={assignment_row.count()}, "
                                f"rows={entity_page.locator('tbody tr').all_inner_texts()!r}, "
                                f"page={entity_page.locator('body').inner_text()[-800:]!r}"
                            )
                        assignment_row.locator(assignment_link_selector).click()
                        entity_page.wait_for_url(f"**/assignments/{assignment_id}")
                        assert_active_section(entity_page, "Назначения")
                        resumed_form = entity_page.locator("#assignment-edit-form")
                        if (
                            resumed_form.locator('[name="applicant_address"]').input_value()
                            != applicant_address
                            or resumed_form.locator('[name="comments"]').input_value()
                            != "Ожидаем сведения об управляющем"
                            or resumed_form.locator('[name="practitioner"]').input_value()
                            != ""
                            or resumed_form.locator('[name="status"]').input_value()
                            != "awaiting_information"
                        ):
                            raise AssertionError(
                                "Assignment did not resume with its manually confirmed values and missing practitioner"
                            )
                        entity_page.screenshot(
                            path=str(args.screenshot_dir / "assignment-awaiting-information.png"),
                            full_page=True,
                        )
                        with SessionLocal() as db:
                            saved_assignment = db.get(AssignmentDraft, assignment_id)
                            latest_revision = db.scalar(
                                select(AssignmentDraftRevision)
                                .where(
                                    AssignmentDraftRevision.assignment_draft_id
                                    == assignment_id
                                )
                                .order_by(AssignmentDraftRevision.revision.desc())
                                .limit(1)
                            )
                            if (
                                saved_assignment is None
                                or saved_assignment.status != "awaiting_information"
                                or saved_assignment.values.get("applicant_address")
                                != applicant_address
                                or saved_assignment.values.get("practitioner")
                                or saved_assignment.updated_by_id != _user_id
                                or latest_revision is None
                                or latest_revision.changed_by_id != _user_id
                                or latest_revision.status != "awaiting_information"
                                or latest_revision.snapshot.get("values", {}).get(
                                    "applicant_address"
                                ) != applicant_address
                            ):
                                raise AssertionError(
                                    "Assignment read-back lost manual attribution, address, or pending practitioner state"
                                )
                        assignment_waiting_state_saved = True
                        entity_page.goto(f"{base}/tasks/{row.id}", wait_until="domcontentloaded")
                        recovery_link = entity_page.get_by_role(
                            "link", name="Открыть назначение", exact=True
                        )
                        if recovery_link.count() != 1:
                            raise AssertionError("Task page hid the existing assignment recovery link")
                        if not (recovery_link.get_attribute("href") or "").endswith(
                            f"/assignments/{assignment_id}"
                        ):
                            raise AssertionError("Task page assignment recovery link points to another draft")
                        recovery_link.click()
                        entity_page.wait_for_url(f"**/assignments/{assignment_id}")
                        with SessionLocal() as db:
                            replayed_assignment = db.scalar(
                                select(AssignmentDraft).where(AssignmentDraft.source_task_id == row.id)
                            )
                            current_assignment_count = int(db.scalar(
                                select(func.count()).select_from(AssignmentDraft)
                            ) or 0)
                            if (
                                replayed_assignment is None
                                or replayed_assignment.id != assignment_id
                                or replayed_assignment.debtor_card_id != card_id
                                or current_assignment_count != assignment_count
                            ):
                                raise AssertionError("Assignment recovery navigation changed or duplicated the draft")
                        assignment_replay_after_navigation = True
                        if args.complete_office_handoff:
                            complete_office_handoff(entity_page, assignment_id)
                if len(entity_card_ids) != 2 or len(assignment_ids) != 3 or not duplicate_refused:
                    raise AssertionError("Entity review did not use two cards for three distinct acts")
                ip_card_id = entity_card_ids[1]
                person_name = "Синтетический Связанный"
                entity_page.goto(f"{base}/debtors/new?entity_kind=person", wait_until="networkidle")
                entity_page.locator('[name="last_name"]').fill("Синтетический")
                entity_page.locator('[name="first_name"]').fill("Связанный")
                entity_page.get_by_role("button", name="Подтвердить данные").click()
                entity_page.wait_for_url("**/debtors/*?saved=1")
                person_id = int(urlsplit(entity_page.url).path.rsplit("/", 1)[1])
                with SessionLocal() as db:
                    person = db.get(DebtorCardDraft, person_id)
                    if (
                        person is None
                        or person.entity_kind != "person"
                        or person.preparation_state != "reviewed"
                        or person.display_name != person_name
                    ):
                        raise AssertionError("Manual synthetic person form did not create the reviewed link target")
                entity_page.goto(f"{base}/debtors/{ip_card_id}", wait_until="networkidle")
                entity_page.locator('input[name="person_q"]').fill(person_name)
                entity_page.get_by_role("button", name="Найти").click()
                entity_page.wait_for_load_state("networkidle")
                link_form = entity_page.locator(f'form[action$="/debtors/{ip_card_id}/related-person"]').last
                person_select = link_form.locator('select[name="person_card_id"]')
                if person_select.count() != 1:
                    raise AssertionError(
                        "Person-card search returned no selectable reviewed card: "
                        + entity_page.locator("body").inner_text()[-1200:]
                    )
                person_select.select_option(str(person_id))
                first_link_version = link_form.locator('input[name="version"]').input_value()
                link_form.get_by_role("button", name="Сохранить выбранную связь").click()
                entity_page.wait_for_url(f"**/debtors/{ip_card_id}?saved=1")
                with SessionLocal() as db:
                    ip_card = db.get(DebtorCardDraft, ip_card_id)
                    linked_version = ip_card.version
                    linked_revision_count = int(db.scalar(
                        select(func.count()).select_from(DebtorCardDraftRevision).where(
                            DebtorCardDraftRevision.debtor_card_id == ip_card_id
                        )
                    ) or 0)
                    if ip_card.values.get("related_person_card_id", {}).get("value") != str(person_id):
                        raise AssertionError("The selected synthetic person was not linked to the IP card")
                entity_page.locator('input[name="person_q"]').fill(person_name)
                entity_page.get_by_role("button", name="Найти").click()
                entity_page.wait_for_load_state("networkidle")
                replay_link_form = entity_page.locator(
                    f'form[action$="/debtors/{ip_card_id}/related-person"]'
                ).last
                replay_link_form.locator('select[name="person_card_id"]').select_option(str(person_id))
                replay_link_form.locator('input[name="version"]').evaluate(
                    "(element, value) => { element.value = value; }",
                    first_link_version,
                )
                replay_link_form.get_by_role("button", name="Сохранить выбранную связь").click()
                entity_page.wait_for_url(f"**/debtors/{ip_card_id}?saved=1")
                with SessionLocal() as db:
                    ip_card = db.get(DebtorCardDraft, ip_card_id)
                    if ip_card.version != linked_version:
                        raise AssertionError("Exact person-link replay created a new card version")
                    if int(db.scalar(
                        select(func.count()).select_from(DebtorCardDraftRevision).where(
                            DebtorCardDraftRevision.debtor_card_id == ip_card_id
                        )
                    ) or 0) != linked_revision_count:
                        raise AssertionError("Exact person-link replay created an extra revision")
                entity_flow_result = {
                    "ran": True,
                    "empty_other_kind_fields_hidden_with_values_preserved": True,
                    "synthetic_company_and_ip_scans_uploaded_together": True,
                    "entity_review_tasks": len(entity_tasks),
                    "reviewed_internal_cards": len(entity_card_ids),
                    "linked_internal_assignment_drafts": len(assignment_ids),
                    "employee_correction_saved": corrected_company_saved,
                    "confirmed_review_correction_persisted": corrected_company_saved,
                    "same_kind_duplicate_inn_refused": duplicate_refused,
                    "assignment_replay_after_navigation_returns_same_draft": assignment_replay_after_navigation,
                    "assignment_waiting_for_practitioner_saved_and_resumed": assignment_waiting_state_saved,
                    "ip_person_link_saved_and_exact_retry_replayed": True,
                    "external_sro_accessed": False,
                }
        browser.close()

    screenshots = [
        "dashboard.png",
        "prepared-card.png",
        "debtor-source-mobile.png",
        "low-resolution-date-review.png",
        "oversized-image-preview-fallback.png",
    ]
    if args.complete_office_handoff:
        screenshots.extend(["assignment-missing-field-desktop.png", "assignment-missing-field-mobile.png"])
    if args.entity_flow:
        screenshots.extend(
            [
                "entity-review.png",
                "entity-card.png",
                "assignment-awaiting-information.png",
            ]
        )
    result = {
        "synthetic_only": True,
        "office_handoff_completion_checked": args.complete_office_handoff,
        "browser_mode": "headed" if args.headed else "headless",
        "base_url": base,
        "valid_document_count": args.count,
        "initial_tasks": before[0] + expected_task_count,
        "initial_intake_operations": before[1] + len(operation_ids),
        "operation_ids": operation_ids,
        "task_count_after_upload": uploaded_counts[0],
        "task_statuses": {
            status: sum(row.status.value == status for row in rows)
            for status in ("needs_review", "failed")
        },
        "valid_tasks_continue_after_invalid_inputs": sum(row.status.value == "needs_review" for row in rows) == args.count,
        "invalid_inputs_fail_independently": sum(row.status.value == "failed" for row in rows) == 2,
        "oversized_image_preview": {
            "http_status": image_preview_response.status,
            "staff_fallback_shown": True,
            "original_download_hash_verified": True,
        },
        "failed_task_offers_explicit_failure_bound_ocr_attempt": True,
        "intentional_same_bytes_reprocessing": repeat_result,
        "dashboard_review_filter_rows": review_count,
        "dashboard_automatically_prepared_cards": automatic_card_count,
        "debtor_source_pdf_rendered_at_390_px": True,
        "dashboard_reviewed_filter_after_confirmation": True,
        "dashboard_status_filter_rows": filter_rows,
        "dashboard_page_size": dashboard_page_size,
        "dashboard_first_page_rows": dashboard_first_page_rows,
        "dashboard_second_page_rows": dashboard_second_page_rows,
        "source_download_filename": source_filename,
        "download_sha256_matches_corpus": downloaded_hash == source_item["sha256"],
        "edited_card_state": "reviewed",
        "edited_card_revision_count": 2,
        "empty_optional_fields_before_edit": empty_optional_before,
        "empty_optional_fields_after_edit": empty_optional_after,
        "exact_replay_counts": list(replay_counts),
        "ambiguous_manual_card_state": manual_state,
        "low_resolution_date_review": {
            "initial_candidate_matches_expected": initial_date == manual_source["doc_date"],
            "warning_shown_before_save": True,
            "original_date_source_boxes_not_reused": True,
            "employee_saved_date_persisted": persisted_date == manual_source["doc_date"],
            "source_preview_pdf_response_verified": True,
            "source_preview_raster_response_verified": True,
        },
        "screenshots": screenshots,
        "entity_flow": entity_flow_result,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
