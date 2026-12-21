#!/usr/bin/env python3
"""Headed Chromium E2E for the HTTPS KAD service bridge and local receipt.

The app is reached through the canonical production origin, but every request
is routed to the supplied loopback app. KAD pages and PDF bytes are in-memory
synthetic fixtures. The check requires a fresh APP_DEBUG loopback benchmark DB
and an empty private SRO_ROBOT_ENV_FILE. It never contacts KAD or SROArbitr.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import tempfile
import time
from io import BytesIO
from urllib.parse import quote, unquote, urljoin, urlsplit
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from itsdangerous import TimestampSigner

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.kad_helper_package import store_archive
from app.db.base import SessionLocal
from app.db.models import (
    AssignmentDraft,
    DebtorCardDraft,
    Document,
    Event,
    IntakeItem,
    IntakeOperation,
    IntakeSource,
    JobOutbox,
    KadImportRequestReceipt,
    KadSourceRun,
    LoginSession,
    Task,
    TaskStatus,
    User,
)
from app.services import auth
from app.services.kad_import import SOURCE_KEY, check_case
from app.settings import settings
from scripts.dev.kad_browser_fixtures import (
    ACT_DATE, CARD_ID, CASE, KAD_ORIGIN,
    SELECTED_LABEL, SELECTED_PDF_PATH, card_fixture,
)
from scripts.dev.manual_card_assignment_browser_e2e import allow_loopback
from sro_robot.core.extract import parse_file


OFFICE_ORIGIN = "https://sro-office.ru"
# A Playwright route may not see the second hop of a browser redirect.
# Deny non-loopback networking independently of the synthetic request handlers.
OFFLINE_ARGS = [
    "--proxy-server=http://127.0.0.1:1",
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost",
]


def require_safe_runtime(base_url: str) -> None:
    env_path = Path(os.environ.get("SRO_ROBOT_ENV_FILE", ""))
    database = make_url(settings.database_url)
    target = urlsplit(base_url)
    if (
        not env_path.is_file()
        or env_path.is_symlink()
        or env_path.stat().st_size
        or env_path.stat().st_mode & 0o077
    ):
        raise SystemExit("SRO_ROBOT_ENV_FILE must point to an empty private regular file")
    if (
        not settings.debug
        or os.environ.get("APP_DEBUG") != "1"
        or database.get_backend_name() != "postgresql"
        or database.host not in {"127.0.0.1", "localhost", "::1"}
        or "benchmark" not in (database.database or "").casefold()
    ):
        raise SystemExit("Refusing browser check outside APP_DEBUG loopback benchmark PostgreSQL")
    if (target.scheme, target.hostname) != ("http", "127.0.0.1") or target.port is None:
        raise SystemExit("Refusing non-loopback or non-HTTP app URL")


def require_empty_database() -> None:
    models = (
        User, LoginSession, Document, Task, Event, IntakeOperation, IntakeItem,
        JobOutbox, KadSourceRun, KadImportRequestReceipt, DebtorCardDraft,
        AssignmentDraft,
    )
    with SessionLocal() as db:
        counts = {
            model.__name__: int(db.scalar(select(func.count()).select_from(model)) or 0)
            for model in models
        }
    if any(counts.values()):
        raise SystemExit(f"Browser check requires an empty benchmark database: {counts}")


def create_staff_cookie() -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    with SessionLocal() as db:
        user = User(
            login=f"synthetic-kad-seamless-{secrets.token_hex(8)}",
            full_name="Synthetic KAD Browser Staff",
            password_hash="synthetic-only",
            sro_login="synthetic-only",
            is_active=True,
        )
        db.add(user)
        db.flush()
        session = LoginSession(
            user_id=user.id,
            token_sha256=auth._session_token_sha256(token),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            external_state_ciphertext=b"synthetic-browser-state",
            external_state_expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
        )
        db.add(session)
        db.commit()
        user_id = user.id
    payload = base64.b64encode(json.dumps(
        {"user_id": user_id, "session_token": token}, separators=(",", ":")
    ).encode())
    signed = TimestampSigner(settings.secret_key).sign(payload).decode("ascii")
    return signed, user_id


def synthetic_pdf(case_number: str = CASE, inn: str = "990000000041", printed_date: str = "10 февраля 2026 года") -> bytes:
    # A searchable, one-page synthetic Russian act. This uses the repo's
    # pinned benchmark-only ReportLab dependency and an installed Cyrillic
    # TrueType font so the normal local OCR/parser can confirm the case/date.
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    font_candidates = (
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
    )
    font_path = next((path for path in font_candidates if path.is_file()), None)
    if font_path is None:
        raise RuntimeError("A local Cyrillic TrueType font is required for the synthetic OCR fixture")
    font_name = "KadSyntheticCyrillic"
    try:
        pdfmetrics.registerFont(TTFont(font_name, str(font_path)))
    except KeyError:
        pass
    output = BytesIO()
    page = canvas.Canvas(output, pagesize=(595, 842), invariant=1)
    page.setTitle("Synthetic KAD act for local OCR only")
    page.setFont(font_name, 16)
    for y, line in zip(
        (780, 748, 716, 684, 652, 622, 592),
        (
            "Арбитражный суд Учебной области",
            "ОПРЕДЕЛЕНИЕ",
            f"Дело № {case_number}",
            printed_date,
            "Должник: Иванов Иван Иванович" + (f" (ИНН {inn})" if inn else ""),
            "УСТАНОВИЛ:",
            "СИНТЕТИЧЕСКИЙ ДОКУМЕНТ. ДАННЫЕ ВЫМЫШЛЕНЫ.",
        ),
    ):
        page.drawString(56, y, line)
    page.showPage()
    page.save()
    return output.getvalue()


def assert_positive_ocr_fixture(pdf: bytes) -> dict[str, str]:
    source = {
        "candidateInventoryComplete": False,
        "caseNumber": CASE,
        "requestId": "12345678-1234-4234-8234-123456789abc",
        "cardUrl": f"{KAD_ORIGIN}/Card/{CARD_ID}",
        "selectedUrl": f"{KAD_ORIGIN}{SELECTED_PDF_PATH}",
        "actDate": ACT_DATE,
        "selectionReason": "employee_selected_visible_document",
        "candidates": [{
            "url": f"{KAD_ORIGIN}{SELECTED_PDF_PATH}",
            "label": SELECTED_LABEL,
            "actDate": ACT_DATE,
        }],
    }
    with tempfile.NamedTemporaryFile(suffix=".pdf") as fixture:
        fixture.write(pdf)
        fixture.flush()
        card = parse_file(fixture.name)
    check_case(source, card)
    return {"case_number": card.case_number.value, "act_date": card.doc_date.value}


def inspect_package(directory: Path, *, legacy: bool = False) -> dict[str, object]:
    directory.mkdir(parents=True, exist_ok=True)
    archive_bytes = store_archive("chrome")
    with ZipFile(__import__("io").BytesIO(archive_bytes)) as archive:
        archive.extractall(directory)
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if legacy:
        # A production artifact with only its version pin lowered exercises the
        # real page's update-required branch without substituting a fake bridge.
        manifest["version"] = "0.2.12"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if manifest.get("version") != ("0.2.12" if legacy else "0.3.14"):
        raise AssertionError("Packaged helper version did not match the expected production pin")
    if manifest.get("host_permissions") != ["https://kad.arbitr.ru/*", OFFICE_ORIGIN + "/*"]:
        raise AssertionError("Store package includes a host other than canonical office and KAD origins")
    scripts = [item for item in manifest.get("content_scripts", []) if "service.js" in item.get("js", [])]
    if len(scripts) != 1 or scripts[0].get("matches") != [OFFICE_ORIGIN + "/*"]:
        raise AssertionError("Store package does not pin the service script to the production HTTPS origin")
    return {"version": manifest["version"], "sha256": sha256(archive_bytes).hexdigest()}


def wait_for_status(page, expected: str, timeout_ms: int = 12000) -> str:
    status = page.locator("#kad-browser-status")
    status.wait_for(state="visible", timeout=timeout_ms)
    expect(status).to_contain_text(expected, timeout=timeout_ms)
    return status.inner_text()


def expand_single_search(page) -> None:
    if not page.locator("#kad-single").is_visible():
        page.locator("#kad-single-tab").click()


def open_general_upload(page) -> None:
    toggle = page.locator("#app-nav-toggle")
    if toggle.is_visible() and toggle.get_attribute("aria-expanded") != "true":
        toggle.click()
    page.get_by_role("link", name="Общая загрузка", exact=True).click()
    page.get_by_role("heading", name="Общая загрузка", exact=True).wait_for()


def expect_receipt_time(row, received_at: datetime, staff_timezone: ZoneInfo) -> None:
    stamp = row.locator("time[data-local-time]")
    expect(stamp).to_have_attribute("datetime", received_at.isoformat(timespec="seconds"))
    expect(stamp).to_have_text(received_at.astimezone(staff_timezone).strftime("%d.%m.%Y %H:%M"))


def assert_no_overflow(page, viewport_width: int) -> None:
    metrics = page.evaluate("""() => ({
      viewport: document.documentElement.clientWidth,
      scroll: document.documentElement.scrollWidth,
      body: document.body.scrollWidth,
      clipped: [...document.querySelectorAll(
        '.app-table-wrap, .history-list, .app-table-wrap .badge'
      )].filter(el => el.clientWidth && (el.scrollWidth > el.clientWidth + 1
        || (el.matches('.badge') && el.scrollHeight > el.clientHeight + 1))).map(el => el.className),
    })""")
    if (metrics["viewport"] != viewport_width or metrics["scroll"] > viewport_width
            or metrics["body"] > viewport_width or metrics["clipped"]):
        raise AssertionError(f"Page overflow at {viewport_width}px: {metrics}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:64622")
    parser.add_argument("--evidence-dir", default="/tmp/sro-kad-seamless-demo/browser-e2e")
    parser.add_argument("--wait-for-ocr", action="store_true", help="Verify local drafts, wrong-date stop, and source replay")
    parser.add_argument("--keep-browser", action="store_true", help="Leave the headed production-extension window open")
    args = parser.parse_args()
    require_safe_runtime(args.base_url)
    require_empty_database()
    base_url = args.base_url.rstrip("/")
    local_port = urlsplit(base_url).port
    evidence = Path(args.evidence_dir)
    evidence.mkdir(parents=True, exist_ok=True)
    extension_root = evidence / "production-chrome-extension"
    legacy_root = evidence / "simulated-legacy-extension"
    profile_root = Path(tempfile.mkdtemp(prefix="sro-kad-seamless-e2e-"))
    package = inspect_package(extension_root)
    inspect_package(legacy_root, legacy=True)
    staff_cookie, staff_user_id = create_staff_cookie()
    pdf = synthetic_pdf()
    ocr_fixture = assert_positive_ocr_fixture(pdf)
    unexpected_requests: list[str] = []
    app_statuses: list[int] = []
    fixture_counts = {"search": 0, "card": 0, "pdf": 0}
    pdf_gateway_failures = 0
    redirect_failure = False
    rejected_redirects = 0
    kad_import_attempts = 0
    gateway_loads = 0
    gateway_unavailable = False
    console_errors: list[str] = []
    expected_missing_receipts: set[str] = set()

    def record_console(message) -> None:
        if message.type != "error":
            return
        if message.location["url"] in expected_missing_receipts and "404" in message.text:
            return
        console_errors.append(message.text)

    results: dict[str, object] = {
        "synthetic_only": True,
        "external_sro_accessed": False,
        "external_kad_accessed": False,
        "production_package": package,
        "production_package_installed_as_unpacked_extension": True,
        "legacy_ui_check": "simulated older manifest version 0.2.12 using current packaged source; update gate only",
        "office_origin": OFFICE_ORIGIN,
        "local_app_origin": base_url,
        "screenshots": [],
        "ocr_fixture_preflight": ocr_fixture,
    }

    app_routes = (
        "/", "/debtors/intake", "/debtors/intake/case-work", "/kad-helper", "/tasks/", "/assignments/",
        "/upload-batches", "/upload-batches/",
        "/kad-helper/", "/intake-history",
        "/static/", "/assets/", "/health", "/ready",
    )

    def allowed_app_path(path: str) -> bool:
        return path in app_routes or any(
            prefix.endswith("/") and prefix != "/" and path.startswith(prefix) for prefix in app_routes
        )

    def make_interceptor(pdf_bytes: bytes):
        def intercept(route) -> None:
            nonlocal gateway_loads, pdf_gateway_failures, rejected_redirects, kad_import_attempts
            request = route.request
            parsed = urlsplit(request.url)
            if parsed.scheme in {"http", "https"} and parsed.hostname == "sro-office.ru":
                if not allowed_app_path(parsed.path) or parsed.path.endswith(("/mixed/prepare", "/mixed/save")):
                    unexpected_requests.append("office:" + parsed.path)
                    route.abort()
                    return
                headers = dict(request.headers)
                headers["host"] = "sro-office.ru"
                headers["x-forwarded-proto"] = "https"
                headers["x-forwarded-host"] = "sro-office.ru"
                body = request.post_data_buffer
                if parsed.path == "/kad-helper/import" and request.method == "POST":
                    kad_import_attempts += 1
                if (parsed.path == "/kad-helper/import" and request.method == "POST"
                        and f'name="employee"\r\n\r\n{staff_user_id}\r\n'.encode() not in (body or b"")):
                    unexpected_requests.append("office:missing import employee")
                    route.abort()
                    return
                connection = HTTPConnection("127.0.0.1", local_port, timeout=30)
                try:
                    connection.request(
                        request.method,
                        parsed.path + (("?" + parsed.query) if parsed.query else ""),
                        headers=headers,
                        body=body,
                    )
                    response = connection.getresponse()
                    app_statuses.append(response.status)
                    if response.status in {301, 302, 303, 307, 308}:
                        unexpected_requests.append("office:unexpected-redirect")
                        route.abort()
                        return
                    forwarded = {name: value for name, value in response.getheaders()
                                 if name.lower() != "transfer-encoding"}
                    route.fulfill(status=response.status, headers=forwarded, body=response.read())
                except (HTTPException, OSError, PlaywrightError):
                    unexpected_requests.append("office:local-forward-failed")
                    route.abort()
                finally:
                    connection.close()
                return
            if parsed.scheme == "https" and parsed.hostname == "kad.arbitr.ru":
                if (request.is_navigation_request() and request.method == "GET"
                        and parsed.path == "/Card" and parsed.query == "number=" + quote(fallback_case if gateway_unavailable else CASE)):
                    if gateway_unavailable:
                        gateway_loads += 1
                        route.fulfill(status=503, content_type="text/html", body="<h1>503 Service Unavailable</h1>")
                    else:
                        fixture_counts["card"] += 1
                        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=card_fixture())
                elif parsed.path == SELECTED_PDF_PATH:
                    if redirect_failure and not parsed.query:
                        rejected_redirects += 1
                        route.fulfill(status=302, headers={"Location": f"{KAD_ORIGIN}{SELECTED_PDF_PATH}?unexpected=1"})
                        return
                    if redirect_failure and parsed.query == "unexpected=1":
                        route.fulfill(status=200, content_type="application/pdf", body=pdf_bytes)
                        return
                    if not pdf_gateway_failures:
                        pdf_gateway_failures += 1
                        route.fulfill(status=503, content_type="text/html", body="<h1>503 Service Unavailable</h1>")
                        return
                    fixture_counts["pdf"] += 1
                    route.fulfill(status=200, content_type="application/pdf", body=pdf_bytes,
                                  headers={"content-disposition": 'inline; filename="selected-act.pdf"'})
                elif parsed.path.endswith(".pdf"):
                    # The employee selects the second row. Opening any other PDF
                    # would be a selection or stale-link failure.
                    unexpected_requests.append("kad:unselected-pdf")
                    route.abort()
                else:
                    unexpected_requests.append("kad:" + parsed.path)
                    route.abort()
                return
            unexpected_requests.append(f"external:{parsed.scheme}:{parsed.hostname or ''}")
            route.abort()
        return intercept

    def block_http(route) -> None:
        parsed = urlsplit(route.request.url)
        unexpected_requests.append(f"unexpected-http:{parsed.hostname or ''}{parsed.path}")
        route.abort()

    def install_network_guard(context, pdf_bytes: bytes) -> None:
        # Only web traffic belongs to these fixtures. Let Chrome's own PDF
        # viewer and extension pages run outside Playwright's Fetch routing.
        context.route("https://**/*", make_interceptor(pdf_bytes))
        context.route("http://**/*", block_http)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False, args=OFFLINE_ARGS)
        prod_context = None
        legacy_context = None
        try:
            # No-extension state on the actual intake page.
            context = browser.new_context(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
            install_network_guard(context, pdf)
            context.add_cookies([{"name": "session", "value": staff_cookie, "url": OFFICE_ORIGIN}])
            page = context.new_page()
            page.on("console", lambda message: console_errors.append(message.text) if message.type == "error" else None)
            page.goto(OFFICE_ORIGIN + "/debtors/intake", wait_until="domcontentloaded")
            page.locator("#kad-case-number").fill(CASE)
            page.locator("#kad-browser-search").evaluate("form => form.requestSubmit()")
            wait_for_status(page, "не подключён")
            expect(page.locator("#kad-helper-install")).to_be_hidden()
            expect(page.get_by_text("Настроить помощник", exact=True)).to_have_count(0)
            if page.get_by_role("button", name="Проверить приём PDF", exact=True).is_visible():
                raise AssertionError("Receipt recovery should stay hidden until a PDF was sent")
            page.set_viewport_size({"width": 1440, "height": 1000})
            assert_no_overflow(page, 1440)
            screenshot = evidence / "intake-unavailable-desktop.png"
            page.screenshot(path=str(screenshot), full_page=True)
            results["screenshots"].append(str(screenshot))
            results["unavailable_state"] = page.locator("#kad-browser-status").inner_text()
            context.close()

            # Production store package loaded into a fresh headed Chromium profile.
            user_data = profile_root / "production"
            prod_context = playwright.chromium.launch_persistent_context(
                str(user_data), headless=False, viewport={"width": 1440, "height": 1000},
                args=[
                    *OFFLINE_ARGS,
                    f"--disable-extensions-except={extension_root}",
                    f"--load-extension={extension_root}",
                    "--disable-features=OptimizationHints",
                ],
            )
            install_network_guard(prod_context, pdf)
            prod_context.add_cookies([{"name": "session", "value": staff_cookie, "url": OFFICE_ORIGIN}])
            prod_page = prod_context.new_page()
            prod_page.on("console", record_console)
            prod_page.goto(OFFICE_ORIGIN + "/debtors/intake", wait_until="domcontentloaded")
            status = wait_for_status(prod_page, "Помощник подключён и совместим", timeout_ms=20000)
            expect(prod_page.locator("#kad-helper-install")).to_be_hidden()
            prod_page.set_viewport_size({"width": 1440, "height": 1000})
            assert_no_overflow(prod_page, 1440)
            desktop_screenshot = evidence / "intake-connected-desktop.png"
            prod_page.screenshot(path=str(desktop_screenshot), full_page=True)
            results["screenshots"].append(str(desktop_screenshot))
            results["connected_state"] = status

            # The search action remains blocked until a compatible extension handshake.
            form = prod_page.locator("#kad-browser-search")
            case_input = prod_page.locator("#kad-case-number")
            date_input = prod_page.locator("#kad-act-date")
            submit = form.locator('button[type="submit"]')
            if submit.is_disabled() or form.get_attribute("data-kad-bridge") != "ready":
                raise AssertionError("Installed production helper did not complete the content bridge handshake")
            expand_single_search(prod_page)
            case_box, date_box = case_input.bounding_box(), date_input.bounding_box()
            if not case_box or not date_box or date_box["x"] <= case_box["x"]:
                raise AssertionError("Desktop search should show case number and date side by side")
            case_input.fill(CASE)
            paste_date = """(input, value) => {
              const clipboardData = new DataTransfer();
              clipboardData.setData('text/plain', value);
              input.dispatchEvent(new ClipboardEvent('paste', {clipboardData, cancelable: true}));
            }"""
            date_input.evaluate(paste_date, "31.02.2026")
            if date_input.evaluate("(input) => input.validity.valid") or date_input.input_value():
                raise AssertionError("An impossible pasted date should block the search")
            date_input.evaluate(paste_date, "10.02.2026")
            if date_input.input_value() != ACT_DATE or not date_input.evaluate("(input) => input.validity.valid"):
                raise AssertionError("A pasted court date should become the exact helper request date")
            manual_search = prod_page.get_by_role("link", name="Открыть КАД вручную", exact=True)
            expect(manual_search).to_be_hidden()
            # Start the focus check from the employee tab, not Chromium's startup tab.
            prod_page.bring_to_front()
            with prod_context.expect_page() as opened_kad:
                submit.click()
            candidates = prod_page.locator("#kad-candidate-choices")
            selected_row = candidates.locator("article.kad-candidate-choice").filter(has_text=SELECTED_LABEL)
            earlier_row = candidates.locator("article.kad-candidate-choice").filter(has_text="Ранее опубликованный акт.pdf")
            try:
                selected_row.get_by_role("button", name="Выбрать этот PDF для распознавания").wait_for(state="visible", timeout=45000)
            except Exception:
                failure_screenshot = evidence / "intake-candidate-failure.png"
                prod_page.screenshot(path=str(failure_screenshot), full_page=True)
                diagnostic = {
                    "status": prod_page.locator("#kad-browser-status").inner_text(),
                    "candidate_text": candidates.inner_text(),
                    "fixture_counts": fixture_counts,
                    "console_errors": console_errors,
                    "unexpected_requests": unexpected_requests[:12],
                    "tabs": prod_context.pages and [item.url for item in prod_context.pages],
                    "screenshot": str(failure_screenshot),
                }
                (evidence / "candidate-failure.json").write_text(
                    json.dumps(diagnostic, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                print(json.dumps(diagnostic, ensure_ascii=False, indent=2))
                raise
            service_worker = prod_context.service_workers[0]
            if not service_worker.evaluate(
                """async ({officeOrigin, kadOrigin}) => {
                  const tabs = await chrome.tabs.query({});
                  const office = tabs.find(tab => tab.url?.startsWith(officeOrigin + '/'));
                  const kad = tabs.find(tab => tab.url?.startsWith(kadOrigin + '/'));
                  return office?.active === true && kad?.active === false && office.windowId === kad.windowId;
                }""",
                {"officeOrigin": OFFICE_ORIGIN, "kadOrigin": KAD_ORIGIN},
            ):
                raise AssertionError("KAD took focus or opened outside the office window")
            candidate_buttons = candidates.locator("article button")
            if candidate_buttons.count() != 2:
                raise AssertionError("Expected both visible synthetic chronology documents")
            candidate_copy = candidates.inner_text()
            if (CASE not in candidate_copy or "10.02.2026" not in candidate_copy
                    or SELECTED_LABEL not in candidate_copy or "Видимых PDF: 2" not in candidate_copy):
                raise AssertionError("Candidate list did not show explicit title/date and partial-inventory note")
            other_dates = candidates.get_by_text("PDF без совпадения по дате (1)", exact=True)
            if earlier_row.is_visible():
                raise AssertionError("A document with a different date should be visually secondary")
            other_dates.focus()
            other_dates.press("Enter")
            date_disabled = earlier_row.get_by_role("button", name="Выбрать этот PDF для распознавания")
            if "09.02.2026" not in earlier_row.inner_text() or not date_disabled.is_disabled():
                raise AssertionError("Non-matching date candidate must be disabled")
            other_dates.press("Enter")
            selected = selected_row.get_by_role("button", name="Выбрать этот PDF для распознавания")
            mobile_screenshot = evidence / "intake-candidates-mobile.png"
            prod_page.set_viewport_size({"width": 390, "height": 844})
            assert_no_overflow(prod_page, 390)
            expand_single_search(prod_page)
            case_box, date_box = case_input.bounding_box(), date_input.bounding_box()
            if not case_box or not date_box or date_box["y"] <= case_box["y"]:
                raise AssertionError("Mobile search should stack case number above date")
            prod_page.screenshot(path=str(mobile_screenshot), full_page=True)
            results["screenshots"].append(str(mobile_screenshot))
            results["mobile_overflow"] = "none at 390px"
            prod_page.set_viewport_size({"width": 1280, "height": 800})
            assert_no_overflow(prod_page, 1280)
            candidate_1280 = evidence / "intake-candidates-desktop-1280x800.png"
            candidates.scroll_into_view_if_needed()
            prod_page.screenshot(path=str(candidate_1280))
            results["screenshots"].append(str(candidate_1280))
            selected.click()
            try:
                prod_page.wait_for_url(
                    re.compile(r"^https://sro-office\.ru/tasks/\d+(?:\?.*)?$"),
                    wait_until="domcontentloaded",
                    timeout=35000,
                )
            except Exception:
                diagnostic = {
                    "service_url": prod_page.url,
                    "service_status": prod_page.locator("#kad-browser-status").all_text_contents(),
                    "fixture_counts": fixture_counts,
                    "console_errors": console_errors,
                    "unexpected_requests": unexpected_requests[:12],
                    "tabs": [],
                }
                for index, tab in enumerate(prod_context.pages):
                    info = {"url": tab.url}
                    if tab.url.startswith(KAD_ORIGIN):
                        try:
                            info["body_text"] = tab.locator("body").inner_text(timeout=3000)[:1200]
                            path = evidence / f"kad-tab-after-selection-{index}.png"
                            tab.screenshot(path=str(path), full_page=True)
                            info["screenshot"] = str(path)
                        except Exception as exc:
                            info["capture_error"] = type(exc).__name__
                    diagnostic["tabs"].append(info)
                (evidence / "pdf-capture-failure.json").write_text(
                    json.dumps(diagnostic, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                failure_screenshot = evidence / "intake-pdf-capture-failure.png"
                prod_page.screenshot(path=str(failure_screenshot), full_page=True)
                diagnostic["screenshot"] = str(failure_screenshot)
                print(json.dumps(diagnostic, ensure_ascii=False, indent=2))
                raise
            if not opened_kad.value.is_closed():
                raise AssertionError("Successful import left its temporary KAD tab open")
            results["kad_tab_after_import"] = "background tab in the office window, closed after receipt"
            task_id = int(urlsplit(prod_page.url).path.rsplit("/", 1)[1])
            with SessionLocal() as db:
                task = db.get(Task, task_id)
                source_run = db.scalar(select(KadSourceRun).where(KadSourceRun.task_id == task_id))
                receipt = db.scalar(select(KadImportRequestReceipt).where(KadImportRequestReceipt.user_id == staff_user_id))
                document = db.get(Document, task.document_id) if task else None
                if not task or not source_run or not receipt or not document:
                    raise AssertionError("The real intake route did not persist task, selected source, receipt, and document")
                if task.case_number != CASE or source_run.generation != 1:
                    raise AssertionError("Persisted task/source identity did not match the synthetic selected case")
                if document.content_hash != sha256(pdf).hexdigest():
                    raise AssertionError("Backend document bytes did not match the browser-captured synthetic PDF")
                persisted_metadata = receipt.source_metadata
                if persisted_metadata.get("selectedUrl", "").endswith(SELECTED_PDF_PATH) is False:
                    raise AssertionError("The backend receipt lost the explicitly selected PDF provenance")
                if persisted_metadata.get("actDate") != ACT_DATE:
                    raise AssertionError("The backend receipt lost the requested act date")
                if persisted_metadata.get("selectionReason") != "employee_selected_visible_document":
                    raise AssertionError("The backend receipt lost the employee selection reason")
                task_status = task.status.value if hasattr(task.status, "value") else str(task.status)
            results["import_receipt"] = {
                "task_id": task_id,
                "staff_id": staff_user_id,
                "task_status_after_import": task_status,
                "document_sha256": sha256(pdf).hexdigest(),
                "source_selection": SELECTED_LABEL,
                "source_date": ACT_DATE,
                "selection_reason": "employee_selected_visible_document",
                "backend_receipt": "persisted",
                "ocr_dispatch": "local task admitted; worker completion not asserted",
            }
            if args.wait_for_ocr:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    with SessionLocal() as db:
                        task = db.get(Task, task_id)
                        if task.status is TaskStatus.failed:
                            raise AssertionError("The exact browser-selected act failed local recognition")
                        if task.status is TaskStatus.needs_review:
                            card = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == task_id))
                            draft = db.scalar(select(AssignmentDraft).where(AssignmentDraft.source_task_id == task_id))
                            assert card and draft and draft.debtor_card_id == card.id
                            assert card.preparation_state == "prepared"
                            assert draft.case_number == CASE and draft.values["case_date"] == "10.02.2026"
                            assert draft.status == "awaiting_information" and not draft.values.get("practitioner")
                            results["import_receipt"]["ocr_dispatch"] = "case and date verified; linked local drafts prepared"
                            break
                    prod_page.wait_for_timeout(300)
                else:
                    raise TimeoutError("The browser-selected PDF did not reach the local OCR worker")
                prod_page.reload(wait_until="domcontentloaded")
                action = prod_page.locator('#review-form button[name="prepare_assignment"]')
                # This synthetic act lacks an operative clause. The existing
                # staff check must precede the assignment action.
                act_check = prod_page.locator("#review-form .assignment-check")
                expect(act_check).to_be_visible()
                expect(act_check).to_contain_text("резолютивную часть PDF")
                expect(action).to_be_visible()
                expect(action).to_have_text(re.compile(r"^(Сохранить|Подтвердить) и открыть назначение$"))
                document_menu = prod_page.locator(".review-header-menu")
                chronology = prod_page.locator("#kad-source-chronology")
                earlier_pdf = chronology.get_by_role("link", name="Ранее опубликованный акт.pdf")
                selected_pdf = document_menu.get_by_role("link", name="PDF в КАД", exact=True)
                expect(selected_pdf).to_be_hidden()
                document_menu.locator(":scope > summary").click()
                expect(earlier_pdf).to_be_visible()
                expect(selected_pdf).to_have_attribute("href", KAD_ORIGIN + SELECTED_PDF_PATH)
                expect(selected_pdf).to_be_visible()
                expect(document_menu.get_by_role("link", name="Отклонить…")).to_have_count(0)
                prod_page.keyboard.press("Escape")
                expect(selected_pdf).to_be_hidden()
                if prod_page.get_by_text("СНИЛС доступен для проверки", exact=False).is_visible():
                    raise AssertionError("Local OCR review should not show instructions for a foreign form")
                prod_page.locator("#source-image").scroll_into_view_if_needed()
                expect(prod_page.locator("#review-attention, .review-locate")).to_have_count(0)
                arrows = prod_page.locator(".source-pointer-lines line[aria-hidden=true]")
                expect(arrows.nth(1)).to_be_visible()
                if not arrows.evaluate_all("""lines => lines.every(line =>
                    Number(getComputedStyle(line).opacity) > 0 && getComputedStyle(line).markerEnd !== 'none')"""):
                    raise AssertionError("Mapped sources must all point to their fields before interaction")
                assert prod_page.locator("#source-image").evaluate("image => image.naturalWidth > 0")
                prod_page.set_viewport_size({"width": 390, "height": 844})
                assert_no_overflow(prod_page, 390)
                expect(arrows.first).to_be_hidden()
                prod_page.get_by_role("link", name="К распознанным полям").click()
                prod_page.wait_for_url("**#review-fields")
                address = prod_page.locator('[data-review-key="address"]')
                expect(address.locator("label")).to_have_text("Адрес регистрации")
                expect(address.locator('[role="note"]')).to_contain_text("можно сохранить без адреса")
                expect(address).not_to_have_class(re.compile(r"needs-attention"))
                expect(prod_page.locator('select[name="address_kind"]')).to_have_count(0)
                expect(prod_page.locator("#address_kind")).to_have_value("registration")
                prod_page.locator("#address").fill("Учебный адрес регистрации")
                expect(address.locator("[data-address-omission]")).to_be_hidden()
                expect(address).not_to_have_class(re.compile(r"needs-attention"))
                prod_page.locator("#address").fill("")
                expect(address).not_to_have_class(re.compile(r"needs-attention"))
                prod_page.locator('label[for="inn"]').click()
                expect(prod_page.locator(".source-image-overlay .is-active").first).to_be_in_viewport()
                prod_page.locator('label[for="inn"]').click()
                prod_page.locator("#address").focus()
                expect(prod_page.locator(".source-image-overlay .is-active")).to_have_count(0)
                prod_page.set_viewport_size({"width": 1280, "height": 800})
                prod_page.evaluate("window.scrollTo(0, 0)")
            prod_page.screenshot(path=str(evidence / "task-receipt-desktop.png"))
            results["screenshots"].append(str(evidence / "task-receipt-desktop.png"))

            if args.wait_for_ocr:
                # Restore the tab state that a reload may leave after a commit
                # whose HTTP response never reached the service form.
                prod_page.evaluate("""requestId => sessionStorage.setItem('sro-kad-pending-v1',
                    JSON.stringify({requestId, importStarted: true}))""", persisted_metadata["requestId"])
                prod_page.goto(OFFICE_ORIGIN + "/debtors/intake", wait_until="domcontentloaded")
                resume = prod_page.get_by_role("button", name="Продолжить приём PDF", exact=True)
                resume.wait_for()
                if case_input.input_value() or date_input.input_value():
                    raise AssertionError("Receipt recovery requires a fresh, blank search form")
                with prod_page.expect_request(lambda request: "/kad-helper/receipt/" in request.url):
                    resume.click()
                prod_page.wait_for_url(f"**/tasks/{task_id}")
                with SessionLocal() as db:
                    if db.scalar(select(func.count()).select_from(KadImportRequestReceipt)) != 1:
                        raise AssertionError("Receipt recovery created a second local import")
                results["receipt_after_reload"] = "blank form reopened the committed task"

                # The same office tab may be reloaded after the helper becomes unavailable.
                # Check the server receipt with no installed extension and forbid writes.
                recovery_context = browser.new_context(viewport={"width": 390, "height": 844})

                def guard_receipt_only(route) -> None:
                    address = urlsplit(route.request.url)
                    if route.request.method != "GET" or (address.scheme, address.netloc) != ("http", f"127.0.0.1:{local_port}"):
                        unexpected_requests.append("receipt-only:unexpected-request")
                        route.abort()
                        return
                    route.continue_()

                recovery_context.route("**/*", guard_receipt_only)
                recovery_context.add_cookies([{"name": "session", "value": staff_cookie, "url": base_url}])
                recovery_page = recovery_context.new_page()
                recovery_page.goto(base_url + "/debtors/intake?registry=assignments", wait_until="domcontentloaded")
                unknown_run = "00000000-0000-4000-8000-000000000001"
                store_pending = """requestId => sessionStorage.setItem('sro-kad-pending-v1',
                    JSON.stringify({requestId, importStarted: true}))"""
                recovery_page.evaluate(store_pending, unknown_run)
                recovery_page.reload(wait_until="domcontentloaded")
                offline_receipt = recovery_page.get_by_role("button", name="Проверить приём PDF", exact=True)
                offline_receipt.wait_for(timeout=5000)
                if recovery_page.locator('#kad-browser-search button[type="submit"]').is_enabled():
                    raise AssertionError("Receipt-only recovery enabled KAD search without an extension")
                with recovery_page.expect_response(lambda response: "/kad-helper/receipt/" in response.url) as reply:
                    offline_receipt.click()
                if reply.value.status != 404:
                    raise AssertionError("Unknown local receipt should remain unconfirmed")
                wait_for_status(recovery_page, "Приём PDF пока не подтверждён")
                if recovery_page.evaluate("""() => JSON.parse(sessionStorage.getItem('sro-kad-pending-v1')).requestId""") != unknown_run:
                    raise AssertionError("Unconfirmed receipt lookup discarded the original request")
                recovery_page.evaluate(store_pending, persisted_metadata["requestId"])
                other_cookie, _other_user_id = create_staff_cookie()
                recovery_context.add_cookies([{"name": "session", "value": other_cookie, "url": base_url}])
                recovery_page.reload(wait_until="domcontentloaded")
                with recovery_page.expect_response(lambda response: "/kad-helper/receipt/" in response.url) as reply:
                    offline_receipt.click(timeout=5000)
                if reply.value.status != 404:
                    raise AssertionError("Receipt recovery disclosed another employee's intake")
                wait_for_status(recovery_page, "Приём PDF пока не подтверждён")
                recovery_context.add_cookies([{"name": "session", "value": staff_cookie, "url": base_url}])
                recovery_page.reload(wait_until="domcontentloaded")
                offline_receipt.wait_for(timeout=5000)
                assert_no_overflow(recovery_page, 390)
                screenshot = evidence / "kad-receipt-without-helper-mobile.png"
                recovery_page.locator("#kad-search").screenshot(path=str(screenshot))
                results["screenshots"].append(str(screenshot))
                offline_receipt.click()
                recovery_page.wait_for_url(f"**/tasks/{task_id}?registry=assignments")
                recovery_context.close()
                with SessionLocal() as db:
                    for model in (Task, KadImportRequestReceipt):
                        if db.scalar(select(func.count()).select_from(model)) != 1:
                            raise AssertionError("Receipt-only recovery wrote another intake")
                    kad_received_at = db.scalar(select(KadImportRequestReceipt.created_at))
                results["receipt_without_helper"] = "unknown or unrelated receipt stayed pending; the owner reopened the exact task"

                # After the original tab closes, the signed-in employee starts with empty browser storage.
                staff_timezone = ZoneInfo("Asia/Yekaterinburg")
                history_context = browser.new_context(
                    viewport={"width": 390, "height": 844}, timezone_id=staff_timezone.key,
                )
                history_context.route("**/*", guard_receipt_only)
                history_context.add_cookies([{"name": "session", "value": staff_cookie, "url": base_url}])
                history_page = history_context.new_page()
                history_page.goto(base_url + "/debtors/intake", wait_until="domcontentloaded")
                if history_page.evaluate("sessionStorage.getItem('sro-kad-pending-v1')") is not None:
                    raise AssertionError("Closed-tab recovery requires a browser context without a pending key")
                history_page.locator("#app-nav-toggle").click()
                history_page.get_by_role("link", name="Сверка", exact=True).click(timeout=5000)
                history_page.get_by_role("heading", name="Сверка КАД", exact=True).wait_for()
                if len(history_context.pages) != 1:
                    raise AssertionError("Review must open in the current tab")
                expect(history_page.locator('.app-nav-link[aria-current="page"]')).to_have_text("Сверка")
                history_link = history_page.get_by_role("link", name=CASE, exact=True)
                history_link.wait_for(timeout=5000)
                history_row = history_page.get_by_role("row").filter(has=history_link)
                expect_receipt_time(history_row, kad_received_at, staff_timezone)
                assert_no_overflow(history_page, 390)
                screenshot = evidence / "kad-intake-history-mobile.png"
                history_page.screenshot(path=str(screenshot))
                results["screenshots"].append(str(screenshot))
                history_page.set_viewport_size({"width": 1280, "height": 800})
                assert_no_overflow(history_page, 1280)
                screenshot = evidence / "kad-intake-history-desktop.png"
                history_page.screenshot(path=str(screenshot))
                results["screenshots"].append(str(screenshot))
                history_link.click()
                history_page.wait_for_url(f"**/tasks/{task_id}?pipeline=1*")
                history_page.go_back(wait_until="domcontentloaded")
                history_page.get_by_role("link", name="История загрузок", exact=True).click()
                history_page.get_by_label("Найти загрузку по имени файла", exact=True).wait_for()
                history_context.add_cookies([{"name": "session", "value": other_cookie, "url": base_url}])
                history_page.goto(base_url + "/intake-history?source=kad", wait_until="domcontentloaded")
                history_page.get_by_text("Поступлений из КАД пока нет.", exact=True).wait_for(timeout=5000)
                if history_link.count():
                    raise AssertionError("Personal KAD history disclosed another employee's intake")
                history_context.close()
                results["receipt_after_tab_closed"] = "fresh tab reopened only the signed-in employee's accepted act"

                # Reuse the saved version first, then exercise a fresh search below.
                before_reuse = fixture_counts.copy()
                prod_page.goto(OFFICE_ORIGIN + "/debtors/intake", wait_until="domcontentloaded")
                wait_for_status(prod_page, "Помощник подключён и совместим")
                expand_single_search(prod_page)
                case_input.fill(CASE)
                date_input.fill(ACT_DATE)
                submit.click()
                candidates.get_by_role("button", name=re.compile(r"Использовать .*№" + str(task_id) + "$")).click()
                prod_page.wait_for_url(f"**/tasks/{task_id}")
                assert fixture_counts == before_reuse
                results["saved_act"] = "opened the selected task without a KAD request"

                # Exercise a wrong date and a separate explicit replay through the same form.
                for requested_date in ("2026-02-11", ACT_DATE):
                    prod_page.goto(OFFICE_ORIGIN + "/debtors/intake", wait_until="domcontentloaded")
                    wait_for_status(prod_page, "Помощник подключён и совместим")
                    expand_single_search(prod_page)
                    case_input.fill(CASE)
                    date_input.fill(requested_date)
                    submit.click()
                    if requested_date != ACT_DATE:
                        wait_for_status(prod_page, "нет PDF с указанной датой")
                        if fixture_counts["pdf"] != 1:
                            raise AssertionError("A different requested date opened a PDF")
                    else:
                        candidates.get_by_role("button", name="Найти свежий документ в КАД").click()
                        selected_row.get_by_role("button", name="Выбрать этот PDF для распознавания").click(timeout=45000)
                        prod_page.wait_for_url(f"**/tasks/{task_id}", timeout=35000)
                        with SessionLocal() as db:
                            for model in (Document, Task, KadSourceRun, DebtorCardDraft, AssignmentDraft):
                                if db.scalar(select(func.count()).select_from(model)) != 1:
                                    raise AssertionError(f"Exact-source replay duplicated {model.__name__}")
                results["wrong_date"] = "stopped before opening a PDF"
                results["exact_replay"] = "same task and linked drafts"

                # The extension requires the store origin. Use the actual
                # loopback origin for the subsequent HTML form and redirect.
                staff_context = browser.new_context(viewport={"width": 1280, "height": 800})
                staff_context.route("**/*", allow_loopback)
                staff_context.add_cookies([{"name": "session", "value": staff_cookie, "url": base_url}])
                staff_page = staff_context.new_page()
                staff_page.goto(f"{base_url}/tasks/{task_id}", wait_until="domcontentloaded")
                expect(staff_page.locator("#review-form .assignment-check")).to_be_visible()
                staff_page.locator('#review-form button[name="prepare_assignment"]').click()
                staff_page.wait_for_url("**/assignments/*")
                assignment_url = staff_page.url
                with SessionLocal() as db:
                    draft = db.scalar(select(AssignmentDraft))
                    draft_id = draft.id
                    debtor = db.get(DebtorCardDraft, draft.debtor_card_id)
                    if debtor.preparation_state != "reviewed" or draft.status != "awaiting_information":
                        raise AssertionError("Staff confirmation failed to unlock the linked pending assignment")
                    if draft.values.get("practitioner_reference"):
                        raise AssertionError("The source must not select a practitioner on behalf of staff")
                    debtor_url = f"/debtors/{debtor.id}"

                for name, url in (
                    ("assignment", assignment_url), ("debtor-card", base_url + debtor_url),
                    ("appointments", base_url + "/assignments"),
                    ("people", base_url + "/debtors"),
                    ("businesses", base_url + "/debtors?registry=organizations"),
                    ("mixed-upload", base_url + "/debtors/intake?registry=mixed"),
                ):
                    staff_page.goto(url, wait_until="domcontentloaded")
                    staff_page.locator("main h1").wait_for()
                    screenshot = evidence / f"{name}-desktop.png"
                    assert_no_overflow(staff_page, 1280)
                    staff_page.screenshot(path=str(screenshot))
                    results["screenshots"].append(str(screenshot))
                    staff_page.set_viewport_size({"width": 1024, "height": 768})
                    assert_no_overflow(staff_page, 1024)
                    staff_page.set_viewport_size({"width": 390, "height": 844})
                    assert_no_overflow(staff_page, 390)
                    staff_page.set_viewport_size({"width": 1280, "height": 800})
                    if name == "debtor-card":
                        if staff_page.get_by_role("button", name="Создать отдельное назначение").is_visible():
                            raise AssertionError("Separate assignment action should require opening its disclosure")
                        staff_page.get_by_role("link", name="Открыть назначение по акту").click()
                        staff_page.wait_for_url(f"**/assignments/{draft_id}")
                        with SessionLocal() as db:
                            if db.scalar(select(func.count()).select_from(AssignmentDraft)) != 1:
                                raise AssertionError("Opening the linked assignment created a second draft")
                staff_page.set_viewport_size({"width": 390, "height": 844})
                staff_page.goto(base_url + "/intake-history?source=kad", wait_until="domcontentloaded")
                worklist = staff_page.locator("#kad-receipts")
                task_link = worklist.get_by_role("link", name=CASE, exact=True)
                if not task_link.evaluate("""link => {
                  const scroller = link.closest('.app-table-wrap');
                  const bounds = scroller.getBoundingClientRect();
                  const action = link.getBoundingClientRect();
                  return scroller.scrollWidth === scroller.clientWidth
                      && action.left >= bounds.left && action.right <= bounds.right;
                }"""):
                    raise AssertionError("Narrow worklist requires scrolling sideways to review the document")
                screenshot = evidence / "document-worklist-mobile.png"
                worklist.screenshot(path=str(screenshot))
                results["screenshots"].append(str(screenshot))
                task_link.click()
                staff_page.wait_for_url(f"**/tasks/{task_id}?pipeline=1*")
                results["mobile_worklist_review"] = "review action reached without sideways scrolling"
                staff_context.close()
                results["staff_confirmation"] = "reviewed debtor and same linked pending assignment"

                gateway_unavailable = True
                fallback_case = "А41-59/2026"
                prod_page.goto(OFFICE_ORIGIN + "/debtors/intake?registry=assignments", wait_until="domcontentloaded")
                wait_for_status(prod_page, "Помощник подключён и совместим")
                expand_single_search(prod_page)
                case_input.fill(fallback_case)
                date_input.fill(ACT_DATE)
                with prod_context.expect_page() as gateway_tab:
                    submit.click()
                prod_context.add_cookies([{"name": "session", "value": other_cookie, "url": OFFICE_ORIGIN}])
                prod_page.goto(OFFICE_ORIGIN + "/debtors/intake?registry=assignments", wait_until="domcontentloaded")
                wait_for_status(prod_page, "Поиск начат под другой учётной записью")
                expect(case_input).to_have_value("")
                expect(date_input).to_have_value("")
                expect(submit).to_be_disabled()
                separate_search = prod_page.get_by_role("link", name="Открыть поиск в новой вкладке", exact=True)
                expect(separate_search).to_have_attribute("target", "_blank")
                expect(separate_search).to_have_attribute("rel", "noopener")
                prod_page.set_viewport_size({"width": 390, "height": 844})
                assert_no_overflow(prod_page, 390)
                screenshot = evidence / "kad-account-change-mobile.png"
                prod_page.locator("#kad-search").screenshot(path=str(screenshot))
                results["screenshots"].append(str(screenshot))
                prod_context.add_cookies([{"name": "session", "value": staff_cookie, "url": OFFICE_ORIGIN}])
                prod_page.goto(OFFICE_ORIGIN + "/debtors/intake?registry=assignments", wait_until="domcontentloaded")
                resume_search = prod_page.get_by_role("button", name="Продолжить прежний поиск", exact=True)
                resume_search.wait_for()
                expect(case_input).to_have_value(fallback_case)
                expect(date_input).to_have_value(ACT_DATE)
                pending_run_id = prod_page.evaluate("""() =>
                    JSON.parse(sessionStorage.getItem('sro-kad-pending-v1')).requestId
                """)
                receipt_url = f"{OFFICE_ORIGIN}/kad-helper/receipt/{pending_run_id.replace('-', '').lower()}{'0' * 16}"
                expected_missing_receipts.add(receipt_url)
                with prod_page.expect_response(lambda response: response.url == receipt_url) as pending_receipt:
                    resume_search.click()
                if pending_receipt.value.status != 404:
                    raise AssertionError("Search recovery before PDF transfer found an unexpected intake")
                wait_for_status(prod_page, "КАД временно недоступен. Повторная загрузка страницы не помогла", timeout_ms=30000)
                prod_page.locator('#kad-browser-search button[type="submit"]:enabled').wait_for()
                expect(manual_search).to_be_visible()
                expect(manual_search).to_have_attribute("href", KAD_ORIGIN + "/")
                if not gateway_tab.value.is_closed():
                    raise AssertionError("Stopped search left its temporary KAD tab open")
                if gateway_loads != 3 or fixture_counts["pdf"] != 2:
                    raise AssertionError("Gateway failure did not stop after the bounded reloads")
                if case_input.input_value() != fallback_case or date_input.input_value() != ACT_DATE:
                    raise AssertionError("Gateway failure did not restore the populated search form")
                results["unavailable_kad"] = "same pending search after office reload, two KAD reloads, query retained, no PDF"
                results["search_owner"] = "switching staff in the same office tab keeps the original query and run with its owner"
                prod_page.set_viewport_size({"width": 390, "height": 844})
                open_general_upload(prod_page)
                expect(prod_page.locator("#document-files")).to_be_visible()
                assert_no_overflow(prod_page, 390)
                screenshot = evidence / "manual-fallback-mobile.png"
                prod_page.screenshot(path=str(screenshot))
                results["screenshots"].append(str(screenshot))
                expect(prod_page.locator("#kad-upload-request")).to_contain_text(fallback_case)
                expect(prod_page.locator("#kad-upload-request")).to_contain_text(".".join(ACT_DATE.split("-")[::-1]))
                fallback_pdf = {
                    "name": "synthetic-fallback-act.pdf", "mimeType": "application/pdf",
                    "buffer": synthetic_pdf(fallback_case, "990000000115"),
                }
                prod_page.locator("#document-files").set_input_files(fallback_pdf)
                prod_page.locator("#document-upload-form button[type=submit]").click()
                prod_open = prod_page.locator("#document-upload-status").get_by_role("link", name="Открыть документ", exact=True)
                prod_link = urlsplit(prod_open.get_attribute("href") or "")
                if ((prod_link.scheme, prod_link.netloc) != ("https", "sro-office.ru")
                        or not re.fullmatch(r"/upload-batches/[0-9a-f]{32}/work", prod_link.path)
                        or prod_link.query != "open_document=1&registry=assignments"):
                    raise AssertionError("The store-origin fallback did not link to the exact office receipt")

                # The exact receipt redirect and its tab-local context use the
                # same loopback origin. The store harness cannot pass the live
                # navigation redirect back to Chrome.
                fallback_context = browser.new_context(timezone_id=staff_timezone.key, viewport={"width": 390, "height": 844})
                fallback_context.route("**/*", allow_loopback)
                fallback_context.add_cookies([{"name": "session", "value": staff_cookie, "url": base_url}])
                fallback_page = fallback_context.new_page()
                fallback_page.goto(base_url + "/debtors/intake?registry=assignments", wait_until="domcontentloaded")
                expand_single_search(fallback_page)
                fallback_page.locator("#kad-case-number").fill(fallback_case.replace("А", "A"))
                fallback_page.locator("#kad-act-date").fill("2026-02-11")
                open_general_upload(fallback_page)
                fallback_page.locator("#document-files").set_input_files(fallback_pdf)
                fallback_page.locator("#document-upload-form").get_by_role("button", name="Загрузить документы", exact=True).click()
                manual_open = fallback_page.locator("#document-upload-status").get_by_role("link", name="Открыть документ", exact=True)
                fallback_link = urlsplit(manual_open.get_attribute("href") or "")
                local_origin = urlsplit(base_url)
                if ((fallback_link.scheme, fallback_link.netloc) != (local_origin.scheme, local_origin.netloc)
                        or (fallback_link.path, fallback_link.query) != (prod_link.path, prod_link.query)):
                    raise AssertionError("The upload confirmation did not name the exact office work link")
                manual_open.click()
                fallback_page.wait_for_url(re.compile(r"/tasks/\d+\?intake=\d+&registry=assignments$"))
                fallback_task_id = int(urlsplit(fallback_page.url).path.rsplit("/", 1)[1])
                comparison = fallback_page.locator("#kad-upload-comparison")
                expect(comparison).to_contain_text(f"Запрос КАД · {fallback_case} · 11.02.2026")
                expect(comparison).to_contain_text("Сверьте дату акта по оригиналу", timeout=30000)
                expect(fallback_page.locator('#review-form [name="doc_date"]')).to_have_value("10.02.2026")
                assert_no_overflow(fallback_page, 390)
                screenshot = evidence / "manual-fallback-comparison-mobile.png"
                comparison.screenshot(path=str(screenshot))
                results["screenshots"].append(str(screenshot))
                original_review_url = fallback_page.url
                replace_pdf = comparison.get_by_role("link", name="Загрузить другой PDF", exact=True)
                replacement_url = urljoin(original_review_url, replace_pdf.get_attribute("href", timeout=5000) or "")
                if fallback_case in unquote(replacement_url) or "2026-02-11" in replacement_url:
                    raise AssertionError("Replacement link exposed the comparison values in its URL")
                fallback_context.add_cookies([{"name": "session", "value": other_cookie, "url": base_url}])
                fallback_page.reload(wait_until="domcontentloaded")
                expect(comparison).to_be_hidden()
                fallback_page.goto(replacement_url, wait_until="domcontentloaded")
                expect(fallback_page.locator("#kad-upload-request")).to_be_hidden()
                fallback_context.add_cookies([{"name": "session", "value": staff_cookie, "url": base_url}])
                fallback_page.goto(original_review_url.replace("registry=assignments", "registry=mixed"), wait_until="domcontentloaded")
                if "registry=mixed" not in (replace_pdf.get_attribute("href", timeout=5000) or ""):
                    raise AssertionError("Replacement did not route to general upload")
                fallback_page.goto(original_review_url, wait_until="domcontentloaded")
                expect(comparison).to_contain_text("Сверьте дату акта по оригиналу")
                with SessionLocal() as db:
                    fallback_task = db.get(Task, fallback_task_id)
                    if fallback_task.intake_item.source != IntakeSource.upload or SOURCE_KEY in fallback_task.recognized:
                        raise AssertionError("The manual PDF must retain its own upload provenance")
                    original_updated_at = fallback_task.updated_at
                    task_count = db.scalar(select(func.count()).select_from(Task))

                replace_pdf.click()
                fallback_page.wait_for_url("**/debtors/intake?registry=mixed&return_registry=assignments")
                expect(fallback_page.locator("#kad-upload-request")).to_contain_text(fallback_case)
                expect(fallback_page.locator("#kad-upload-request")).to_contain_text("11.02.2026")
                expect(fallback_page.locator("#document-files")).to_be_enabled()
                with SessionLocal() as db:
                    if db.scalar(select(func.count()).select_from(Task)) != task_count:
                        raise AssertionError("Opening the replacement picker created an intake")
                    previous = db.get(Task, fallback_task_id)
                    if previous.updated_at != original_updated_at or previous.status.value != "needs_review":
                        raise AssertionError("Opening replacement changed the previous review")
                    candidate = db.scalar(select(DebtorCardDraft).where(DebtorCardDraft.source_task_id == fallback_task_id))
                    if not candidate or candidate.inn != "990000000115":
                        raise AssertionError("The mismatching PDF did not establish the tentative identity")
                    candidate_id = candidate.id

                fallback_page.goto(original_review_url, wait_until="domcontentloaded")
                fallback_page.get_by_role("link", name="← К проверке выбранной загрузки", exact=True).click()
                fallback_page.wait_for_url("**/debtors/intake?**status=needs_review**")
                worklist_url = fallback_page.url
                if "intake=" not in worklist_url or "registry=assignments" not in worklist_url:
                    raise AssertionError("The uploaded file lost its scoped operation")
                task_row = fallback_page.locator("tr").filter(has=fallback_page.locator(f"#task-dashboard-open-{fallback_task_id}"))
                reject = task_row.get_by_role("link", name="Отклонить…", exact=True)
                reject.click()
                fallback_page.get_by_role("link", name="Отмена", exact=True).click()
                fallback_page.wait_for_url(worklist_url)
                reject.click()
                fallback_page.get_by_role("button", name="Подтвердить отклонение").click()
                expect(fallback_page.get_by_text(f"Задание №{fallback_task_id} отклонено.")).to_be_visible()
                fallback_page.get_by_role("link", name="Открыть задание", exact=True).click()
                fallback_page.wait_for_url(f"**/tasks/{fallback_task_id}?**")
                rejected_review_url = fallback_page.url
                expect(replace_pdf).to_be_visible()
                fallback_page.get_by_role("link", name="Данные отклонённого документа").click()
                expect(fallback_page.get_by_text("Источник отклонён", exact=True)).to_be_visible()
                expect(fallback_page.get_by_text("990000000115", exact=True)).to_be_visible()
                expect(fallback_page.locator("#debtor-edit-form")).to_have_count(0)
                assert_no_overflow(fallback_page, 390)
                screenshot = evidence / "rejected-pdf-card-mobile.png"
                fallback_page.locator(".office-record").screenshot(path=str(screenshot))
                results["screenshots"].append(str(screenshot))
                fallback_page.goto(base_url + "/debtors?registry=persons&status=prepared", wait_until="domcontentloaded")
                expect(fallback_page.locator(f'a[href$="/debtors/{candidate_id}"]')).to_have_count(0)
                fallback_page.goto(rejected_review_url, wait_until="domcontentloaded")
                expect(fallback_page.get_by_role("link", name="Скачать оригинал")).to_be_visible()
                replace_pdf.click()
                fallback_page.wait_for_url("**/debtors/intake?registry=mixed&return_registry=assignments")
                expect(fallback_page.locator("#kad-upload-request")).to_contain_text(fallback_case)
                expect(fallback_page.locator("#kad-upload-request")).to_contain_text("11.02.2026")
                expect(fallback_page.locator("#document-files")).to_be_enabled()
                corrected_pdf = {
                    "name": "synthetic-corrected-fallback-act.pdf", "mimeType": "application/pdf",
                    "buffer": synthetic_pdf(fallback_case, "990000000115", "11 февраля 2026 года"),
                }
                fallback_page.locator("#document-files").set_input_files(corrected_pdf)
                fallback_page.locator("#document-upload-form button[type=submit]").click()
                manual_open.click(timeout=30000)
                fallback_page.wait_for_url(re.compile(r"/tasks/\d+\?intake=\d+&registry=assignments$"))
                corrected_task_id = int(urlsplit(fallback_page.url).path.rsplit("/", 1)[1])
                if corrected_task_id == fallback_task_id:
                    raise AssertionError("Different PDF bytes replaced an existing review task")
                expect(comparison).to_contain_text("Реквизиты в полях совпадают с запросом.", timeout=30000)
                expect(replace_pdf).to_be_hidden()
                expect(fallback_page.locator('#review-form [name="doc_date"]')).to_have_value("11.02.2026")
                fallback_page.locator('#review-form button[name="prepare_assignment"]').click(timeout=30000)
                fallback_page.wait_for_url("**/assignments/*")
                with SessionLocal() as db:
                    previous = db.get(Task, fallback_task_id)
                    candidate = db.get(DebtorCardDraft, candidate_id)
                    if previous.status.value != "rejected" or candidate.inn is not None:
                        raise AssertionError("The rejected review retained an active identity reservation")
                    received = db.get(Task, corrected_task_id)
                    manual_received_at = received.intake_operation.created_at
                    manual_operation_id = received.intake_operation_id
                    fallback_draft = db.scalar(select(AssignmentDraft).where(AssignmentDraft.source_task_id == corrected_task_id))
                    if not fallback_draft or fallback_draft.case_number != fallback_case or fallback_draft.debtor_card_id == candidate_id:
                        raise AssertionError("The manual source did not open a linked assignment for its own docket")
                    if fallback_draft.values.get("case_date") != "11.02.2026":
                        raise AssertionError("The assignment did not use the printed act date")
                fallback_page.goto(base_url + "/intake-history", wait_until="domcontentloaded")
                manual_row = fallback_page.get_by_role("row").filter(has_text="synthetic-corrected-fallback-act.pdf")
                expect_receipt_time(manual_row, manual_received_at, staff_timezone)
                expect(manual_row.get_by_role("link", name="Открыть документ", exact=True)).to_have_attribute(
                    "href", f"{base_url}/tasks/{corrected_task_id}?intake={manual_operation_id}&from_history=1",
                )
                assert_no_overflow(fallback_page, 390)
                results["receipt_time"] = "both receipt histories used the browser timezone"
                fallback_page.goto(base_url + "/debtors/intake?registry=assignments", wait_until="domcontentloaded")
                expand_single_search(fallback_page)
                fallback_page.locator("#kad-case-number").fill(fallback_case)
                fallback_page.locator("#kad-act-date").fill("2026-02-11")
                open_general_upload(fallback_page)
                fallback_page.locator("#document-files").set_input_files(corrected_pdf)
                fallback_page.locator("#document-upload-form button[type=submit]").click()
                manual_open.click(timeout=30000)
                fallback_page.wait_for_url(re.compile(rf"/tasks/{corrected_task_id}\?intake=\d+&registry=assignments$"))
                expect(comparison).to_contain_text("Реквизиты в полях совпадают с запросом.")
                fallback_page.goto(base_url + "/debtors/intake", wait_until="domcontentloaded")
                open_general_upload(fallback_page)
                fallback_page.locator("#document-files").set_input_files({
                    "name": "synthetic-act-received-again.pdf", "mimeType": "application/pdf", "buffer": pdf,
                })
                fallback_page.locator("#document-upload-form button[type=submit]").click()
                fallback_page.get_by_role("link", name="Открыть документ", exact=True).click(timeout=30000)
                fallback_page.wait_for_url(re.compile(r"/tasks/\d+\?intake=\d+$"))
                expect(comparison).to_be_hidden()
                repeated_task_id = int(urlsplit(fallback_page.url).path.rsplit("/", 1)[1])
                fallback_page.locator('#review-form button[formaction*="approve-internal-card"]:not([name])').click(timeout=30000)
                repeated_assignment = fallback_page.get_by_role("link", name="Открыть назначение по этому PDF", exact=True)
                repeated_assignment.wait_for()
                token = fallback_page.locator('#review-form input[name="review_token"]').input_value()
                replay = fallback_page.request.post(
                    f"{base_url}/tasks/{repeated_task_id}{debtor_url}/assignments",
                    headers={"Origin": base_url},
                    multipart={"reuse_reviewed_debtor": "1", "source_review_token": token},
                    max_redirects=0,
                )
                if replay.status != 303 or replay.headers.get("location") != f"/assignments/{draft_id}":
                    raise AssertionError(f"The older selection action did not reopen the same assignment (HTTP {replay.status})")
                repeated_assignment.click()
                fallback_page.wait_for_url(f"**/assignments/{draft_id}")
                with SessionLocal() as db:
                    manual = db.get(Task, repeated_task_id)
                    original = db.get(Task, task_id)
                    if (manual.intake_item.source != IntakeSource.upload or manual.document_id != original.document_id
                            or manual.intake_operation_id == original.intake_operation_id):
                        raise AssertionError("Identical bytes must keep separate intake receipts")
                    for model, count in ((DebtorCardDraft, 3), (AssignmentDraft, 2)):
                        if db.scalar(select(func.count()).select_from(model)) != count:
                            raise AssertionError(f"Unexpected number of {model.__name__} rows after replay")
                results["cross_intake_replay"] = "separate receipts for one PDF reopened the existing assignment"
                fallback_context.close()
                if gateway_loads != 3 or fixture_counts["pdf"] != 2:
                    raise AssertionError("Manual upload unexpectedly repeated a KAD request")
                results["manual_fallback"] = "general upload, exact upload receipt, staff-confirmed local draft"
                results["manual_fallback_comparison"] = "mismatching date scoped to employee and receipt; exact replay showed a match"
                results["manual_fallback_replacement"] = "retained rejected evidence and released tentative INN; matching replacement reached assignment"
                gateway_unavailable = False

            redirect_failure = True
            before_kad_import = kad_import_attempts
            prod_page.goto(OFFICE_ORIGIN + "/debtors/intake", wait_until="domcontentloaded")
            expand_single_search(prod_page)
            wait_for_status(prod_page, "Помощник подключён и совместим")
            case_input.fill(CASE)
            date_input.fill(ACT_DATE)
            submit.click()
            fresh = candidates.get_by_role("button", name="Найти свежий документ в КАД")
            fresh.or_(selected_row).first.wait_for(timeout=30000)
            if fresh.is_visible():
                fresh.click()
            selected_row.get_by_role("button", name="Выбрать этот PDF для распознавания").click(timeout=30000)
            wait_for_status(prod_page, "Распознавание не запущено", timeout_ms=15000)
            recovery = prod_page.locator(".kad-pdf-recovery")
            expect(recovery.get_by_role("link", name="Открыть выбранный акт в КАД")).to_have_attribute(
                "href", KAD_ORIGIN + SELECTED_PDF_PATH)
            expect(recovery.get_by_role("link", name="Открыть карточку дела")).to_have_attribute(
                "href", KAD_ORIGIN + f"/Card/{CARD_ID}")
            prod_page.set_viewport_size({"width": 390, "height": 844})
            assert_no_overflow(prod_page, 390)
            case_input.fill("А41-59/2026")  # The fallback stays bound to the selected act.
            recovery.get_by_role("button", name="Загрузить скачанный PDF").click()
            expect(prod_page.locator("#kad-upload-request")).to_contain_text(CASE)
            prod_page.locator("#document-files").set_input_files({
                "name": "synthetic-redirect-act.pdf", "mimeType": "application/pdf", "buffer": pdf,
            })
            prod_page.locator('#document-upload-form button[type="submit"]').click()
            prod_page.locator("#document-upload-status").get_by_role("link", name="Открыть документ", exact=True).wait_for()
            context = prod_page.evaluate("JSON.parse(sessionStorage.getItem('sro-kad-upload-comparison-v1'))")
            if not context or context["docket"] != CASE or context["date"] != ACT_DATE:
                raise AssertionError("Manual fallback did not retain the selected act context")
            if rejected_redirects != 1 or kad_import_attempts != before_kad_import:
                raise AssertionError("An unverified redirect retried automatically or started an import")
            results["unverified_redirect_recovery"] = "no import or retry; exact act link and attributed manual upload"

            # Test the real update-required UI with the production artifact's
            # source unchanged apart from a deliberately stale manifest version.
            legacy_user_data = profile_root / "legacy"
            legacy_context = playwright.chromium.launch_persistent_context(
                str(legacy_user_data), headless=False, viewport={"width": 1440, "height": 1000},
                args=[
                    *OFFLINE_ARGS,
                    f"--disable-extensions-except={legacy_root}",
                    f"--load-extension={legacy_root}",
                ],
            )
            install_network_guard(legacy_context, pdf)
            legacy_context.add_cookies([{"name": "session", "value": staff_cookie, "url": OFFICE_ORIGIN}])
            legacy_page = legacy_context.new_page()
            legacy_page.on("console", lambda message: console_errors.append(message.text) if message.type == "error" else None)
            legacy_page.goto(OFFICE_ORIGIN + "/debtors/intake", wait_until="domcontentloaded")
            legacy_text = wait_for_status(legacy_page, "несовместима", timeout_ms=20000)
            if not legacy_page.locator("#kad-browser-search button[type=submit]").is_disabled():
                raise AssertionError("Update-required state must keep search blocked")
            legacy_screenshot = evidence / "intake-update-required-desktop.png"
            legacy_page.screenshot(path=str(legacy_screenshot), full_page=True)
            results["screenshots"].append(str(legacy_screenshot))
            results["update_required_state"] = legacy_text

            if unexpected_requests:
                raise AssertionError(f"Unexpected external or fixture requests: {unexpected_requests[:12]}")
            expected_counts = (
                {"search": 0, "card": 4, "pdf": 2} if args.wait_for_ocr else {"search": 0, "card": 2, "pdf": 1}
            )
            if pdf_gateway_failures != 1 or fixture_counts != expected_counts:
                raise AssertionError(f"Synthetic KAD fixture sequence was not exact: {fixture_counts}")
            if any(status >= 500 for status in app_statuses):
                raise AssertionError(f"Local app returned a server error: {app_statuses}")
            # Browsers can emit benign extension initialization messages; only
            # application-page console errors are recorded by these handlers.
            if console_errors:
                raise AssertionError(f"Browser console errors: {console_errors[:8]}")
            results["synthetic_kad_fixture_requests"] = fixture_counts
            results["unexpected_requests"] = 0
            results["console_errors"] = 0
            results["app_http_5xx"] = 0
            results_path = evidence / "result.json"
            results_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(results, ensure_ascii=False, indent=2))

            if args.keep_browser:
                # Keep the production-enabled representative window visible for
                # the owner. The test data and local app remain synthetic.
                prod_page.bring_to_front()
                print("Headed Chromium remains open; press Ctrl-C to close this check.")
                while True:
                    prod_page.wait_for_timeout(1000)
        finally:
            if legacy_context is not None:
                legacy_context.close()
            if prod_context is not None:
                prod_context.close()
            browser.close()
            shutil.rmtree(profile_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
