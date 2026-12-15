"""Synthetic Office UI with the distributed queue runner. No KAD/SRO traffic."""
from pathlib import Path
import os
import sys
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from jinja2 import Template
from playwright.sync_api import expect, sync_playwright
from starlette.datastructures import URL

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.update(APP_DEBUG='1', DATABASE_URL='postgresql+psycopg://test:test@127.0.0.1:1/db',
                  REDIS_URL='redis://127.0.0.1:1/0')
from app.services import kad_excel  # noqa: E402
from app.services.kad_queue import queue_state  # noqa: E402


def main():
    source = (ROOT / 'app/web/templates/tasks.html').read_text()
    markup = Template(source[source.index('<section id="kad-search"'):source.index('  <script src=', source.index('id="kad-queue"'))]).render(
        user={'id': 7}, request={'query_params': {}}, icon=lambda name: '', url_for=lambda name: URL('/'),
    )
    receipts = {}
    errors = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == '/debtors/intake':
            route.fulfill(content_type='text/html; charset=utf-8', body=markup)
        elif path == '/debtors/intake/case-work':
            assert parse_qs(route.request.post_data)['case_number'] == ['А1-1/2099']
            route.fulfill(json={'matches': [{'task': 77, 'status': 'Сверка'}]})
        elif path == '/kad-review/import.xlsx':
            route.fulfill(json={'dockets': kad_excel.read(route.request.post_data_buffer)})
        elif path == '/kad-helper/queue':
            args = parse_qs(route.request.post_data)
            assert args['employee'] == ['7'] and args['dated_queue'] == ['1']
            db = Mock()
            db.execute.return_value = []
            try:
                data = queue_state(db, 7, 's' * 32, raw=args.get('dockets', [''])[0], token=args.get('token', [''])[0])
            except ValueError as exc:
                route.fulfill(status=422, json={'detail': str(exc)})
                return
            for row in data['items']:
                if row['requestId'] in receipts:
                    row['task_url'] = receipts[row['requestId']]
            route.fulfill(json=data)
        else:
            route.abort()

    def accept(row):
        receipt = '/tasks/' + str(len(receipts) + 1)
        receipts[row['requestId']] = receipt
        return receipt

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', respond)
        page.expose_function('accept', accept)

        def open_search():
            page.goto('http://127.0.0.1/debtors/intake')
            page.add_style_tag(path=ROOT / 'app/web/static/app.css')
            page.add_script_tag(path=ROOT / 'app/web/static/kad-helper-launch.js')
            page.add_script_tag(path=ROOT / 'app/web/static/kad-pipeline.js')
            page.add_script_tag(path=ROOT / 'browser-extension/kad-helper/queue.js')
            page.evaluate("""() => {
              Object.assign(document.querySelector('#kad-browser-search').dataset, {kadBridge: 'ready', kadProtocol: '1'});
              window.seen = [];
              SroKadQueue(document.querySelector('#kad-queue'), '7', {
                async enter() {}, leave() {}, async reconcile() {},
                async run(row, beforeTransfer) {
                  seen.push(row.caseNumber);
                  if (seen.length === 1) await new Promise(resolve => { window.release = resolve; });
                  beforeTransfer('synthetic');
                  return accept(row);
                }
              });
            }""")

        open_search()
        numbers = page.locator('#kad-numbers')
        page.locator('#kad-xlsx').set_input_files({
            'name': 'synthetic.xlsx', 'mimeType': kad_excel.MIME,
            'buffer': kad_excel.workbook([dict(case_number='А1-1/2099', act_date='10.02.2099', status='')])
        })
        expect(numbers).to_have_value('А1-1/2099 | 10.02.2099')
        expect(page.locator('#kad-case-work a')).to_have_attribute('href', '/tasks/77')
        assert page.evaluate('seen') == []
        numbers.press('Enter')
        expect(page.locator('#kad-case-work')).to_be_hidden()
        page.wait_for_function('window.seen.length === 1')
        expect(page.locator('#kad-queue-results')).to_contain_text('10.02.2099')
        expect(numbers).to_be_editable()
        numbers.fill('А1-2/2099')
        page.click('#kad-add')
        expect(page.locator('#kad-waiting')).to_contain_text('А1-2/2099')
        numbers.fill('А1-3/2099\nА1-4/2099')
        numbers.press('Enter')
        expect(page.locator('#kad-waiting')).to_contain_text('А1-4/2099')
        assert '2099' not in page.evaluate('JSON.stringify(localStorage)')
        page.evaluate('release()')
        expect(page.locator('#kad-queue-results a')).to_have_count(3, timeout=10000)
        assert page.evaluate('seen') == [f'А1-{i}/2099' for i in range(1, 5)]
        assert len(receipts) == 4 and page.url.endswith('/debtors/intake')
        numbers.fill('\n'.join(f'А2-{i}/2099' for i in range(50)))
        page.click('#kad-add')
        expect(page.locator('#kad-queue-results li')).to_have_count(50)
        expect(page.locator('#kad-queue-pause')).to_be_visible()
        page.click('#kad-queue-pause')
        expect(page.locator('#kad-queue-start')).to_be_enabled()
        assert 4 < len(receipts) < 54
        numbers.fill('А3-1/2099')
        page.click('#kad-add')
        expect(page.locator('#kad-waiting')).to_contain_text('А3-1/2099')
        open_search()
        expect(page.locator('#kad-waiting')).to_contain_text('А3-1/2099')
        expect(page.locator('#kad-queue-results li')).to_have_count(50)
        expect(page.locator('#kad-queue-start')).to_be_enabled()
        expect(page.locator('#kad-restored')).to_be_visible()
        with page.expect_event('dialog') as cancelled:
            page.click('#kad-queue-clear')
        cancelled.value.dismiss()
        expect(page.locator('#kad-restored')).to_be_visible()
        with page.expect_event('dialog') as confirmed:
            page.click('#kad-queue-clear')
        confirmed.value.accept()
        expect(page.locator('#kad-restored')).to_be_hidden()
        expect(page.locator('#kad-queue-results li')).to_have_count(0)
        expect(page.locator('#kad-waiting')).to_contain_text('А3-1/2099')
        expect(page.locator('#kad-resume')).to_be_visible()
        assert page.evaluate('seen') == []
        assert not errors, errors
        browser.close()
    print('KAD pipeline: sequential submissions, encrypted waiting list, receipts, 50-row batch and pause passed')


if __name__ == '__main__':
    main()
