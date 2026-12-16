"""Offline Chromium check for a hidden search 429 followed by a successful Find."""
from io import BytesIO
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import urlsplit
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from app.kad_helper_package import STORE_ORIGIN, store_archive  # noqa: E402
from scripts.dev.kad_browser_fixtures import (  # noqa: E402
    CARD_ID, CASE, KAD_ORIGIN, SELECTED_LABEL, card_fixture, search_fixture,
)


def main():
    request_id = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
    searches = []
    errors = []
    source = (ROOT / 'app/web/templates/tasks.html').read_text()
    panel = source[source.index('<details id="kad-queue"'):source.index('</details>', source.index('<details id="kad-queue"'))]
    office = """<!doctype html><meta charset="utf-8">
    <form id="kad-browser-search" data-kad-employee="7">
    <input name="case_number"><button type="submit">Search</button></form>
    <p id="kad-browser-status"></p><div id="kad-candidate-choices"></div>""" + panel + '</details>'
    search = search_fixture().replace("event=>{", "async event=>{").replace(
        "const committed=document.querySelector",
        "if (!(await fetch('/Kad/SearchInstances',{method:'POST'})).ok) return; const committed=document.querySelector",
    )

    def route_request(route):
        url = urlsplit(route.request.url)
        origin = f'{url.scheme}://{url.netloc}'
        if url.scheme == 'chrome-extension':
            route.continue_()
        elif origin == STORE_ORIGIN and url.path == '/debtors/intake':
            route.fulfill(content_type='text/html', body=office)
        elif origin == STORE_ORIGIN and url.path == '/kad-helper/queue':
            route.fulfill(json={'token': 'sealed', 'items': [{'requestId': request_id, 'caseNumber': CASE}]})
        elif origin == KAD_ORIGIN and url.path == '/':
            route.fulfill(content_type='text/html', body=search)
        elif origin == KAD_ORIGIN and url.path == '/Kad/SearchInstances':
            searches.append(time.monotonic())
            route.fulfill(status=429 if len(searches) == 1 else 200, headers={'Retry-After': '61'}, body='{}')
        elif origin == KAD_ORIGIN and url.path == f'/Card/{CARD_ID}':
            route.fulfill(content_type='text/html', body=card_fixture())
        else:
            errors.append(url.path)
            route.abort()

    with tempfile.TemporaryDirectory() as root, sync_playwright() as pw:
        ext = Path(root) / 'helper'
        with ZipFile(BytesIO(store_archive('chrome'))) as archive:
            archive.extractall(ext)
        context = pw.chromium.launch_persistent_context(
            Path(root) / 'profile', channel='chromium', headless=True,
            args=[f'--disable-extensions-except={ext}', f'--load-extension={ext}'],
        )
        try:
            context.route('**/*', route_request)
            page = context.new_page()
            page.goto(STORE_ORIGIN + '/debtors/intake')
            expect(page.locator('#kad-browser-search')).to_have_attribute('data-kad-bridge', 'ready')
            page.locator('#kad-queue summary').click()
            page.locator('#kad-queue-list').fill(CASE)
            start = page.locator('#kad-queue-start')
            start.click()
            expect(start).to_have_text('Начать поиск')
            start.click()
            expect(page.locator('#kad-queue-state')).to_contain_text('429', timeout=12000)
            assert len(searches) == 1
            print('Observed HTTP 429 on unchanged search page. Waiting for Retry-After.', flush=True)
            expect(page.locator('#kad-candidate-choices')).to_contain_text(SELECTED_LABEL, timeout=90000)
            assert len(searches) == 2 and searches[1] - searches[0] >= 61
            assert not errors, errors
            print(f'PASS: exact case choice after {searches[1] - searches[0]:.1f}s, no PDF or import.')
        finally:
            context.close()


if __name__ == '__main__':
    main()
