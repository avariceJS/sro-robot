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
    base = (ROOT / 'app/web/templates/base.html').read_text()
    tab_macro = base[base.index('{% macro tab('):base.index('<a class="skip-link"')]
    markup = Template(tab_macro + source[source.index('<section id="kad-search"'):source.index('  <script src=', source.index('id="kad-queue"'))]).render(
        user={'id': 7}, request={'query_params': {}}, icon=lambda name: '', url_for=lambda name: URL('/'),
    )
    receipts = {}
    errors = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == '/debtors/intake':
            route.fulfill(content_type='text/html; charset=utf-8', body=markup)
        elif path == '/debtors/intake/case-work':
            if parse_qs(route.request.post_data)['case_number'] != ['А1-1/2099']:
                route.fulfill(json={'matches': []})
                return
            route.fulfill(json={'matches': [{'task': 77, 'status': 'Сверка'}]})
        elif path == '/kad-review/import.xlsx':
            route.fulfill(json={'dockets': kad_excel.read(route.request.post_data_buffer)})
        elif path == '/kad-helper/saved':
            assert parse_qs(route.request.post_data)['employee'] == ['7']
            route.fulfill(json={'acts': []})
        elif path == '/kad-helper/queue':
            args = parse_qs(route.request.post_data)
            assert args['employee'] == ['7'] and args['dated_queue'] == ['1']
            db = Mock()
            db.execute.return_value = []
            try:
                data = queue_state(db, 7, 's' * 32, raw=args.get('dockets', [''])[0], token=args.get('token', [''])[0],
                                   append_token=args.get('append_token', [''])[0])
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

        def provision_tabs():
            for script in ('ui-basecoat.js', 'ui-tabs.js'):
                page.add_script_tag(path=ROOT / 'app/web/static' / script)
            page.evaluate('basecoat.initAll(); basecoat.start()')
            expect(page.locator('.kad-search-tabs')).to_have_attribute('data-tabs-initialized', 'true')

        def open_search():
            page.goto('http://127.0.0.1/debtors/intake')
            page.add_style_tag(path=ROOT / 'app/web/static/app.css')
            provision_tabs()
            page.add_script_tag(path=ROOT / 'app/web/static/kad-helper-launch.js')
            page.add_script_tag(path=ROOT / 'app/web/static/kad-pipeline.js')
            page.add_script_tag(path=ROOT / 'browser-extension/kad-helper/queue.js')
            docket = page.locator('#kad-case-number')
            docket.fill('А1-10/2099')
            docket.focus()
            page.evaluate("""() => {
              Object.assign(document.querySelector('#kad-browser-search').dataset, {kadBridge: 'ready', kadProtocol: '1'});
              window.seen = [];
              SroKadQueue(document.querySelector('#kad-queue'), '7', {
                async enter() {}, leave() {}, async reconcile() {},
                async run(row, beforeTransfer) {
                  seen.push(row.caseNumber);
                  if (row.caseNumber === 'А8-2/2099') return {deferred: true};
                  if (row.caseNumber === 'А8-3/2099' && seen.length === 3)
                    throw Error('Потеряна связь с состоянием запуска помощника.');
                  if (seen.length === 1) await new Promise(resolve => { window.release = resolve; });
                  beforeTransfer('synthetic');
                  return accept(row);
                }
              });
            }""")
            expect(page.locator('#kad-pipeline')).not_to_have_attribute('hidden', '')
            expect(docket).to_be_focused()
            expect(docket).to_have_value('А1-10/2099')
            expect(page.locator('#kad-single-tab')).to_have_attribute('aria-selected', 'true')
            page.locator('#kad-single-tab').press('ArrowRight')
            expect(page.locator('#kad-list-input-tab')).to_be_focused()

        open_search()
        numbers = page.locator('#kad-numbers')
        page.locator('#kad-single-tab').click()
        page.locator('#kad-case-number').evaluate('''field => {
          const clipboardData = new DataTransfer();
          clipboardData.setData('text/plain', 'А1-1/2099\\nА1-2/2099');
          field.dispatchEvent(new ClipboardEvent('paste', {clipboardData, cancelable: true}));
        }''')
        expect(numbers).to_be_focused()
        expect(numbers).to_have_value('А1-1/2099\nА1-2/2099')
        numbers.press('Enter')
        expect(numbers).to_have_value('А1-1/2099\nА1-2/2099\n')
        numbers.fill('')
        page.locator('#kad-xlsx').set_input_files({
            'name': 'synthetic.xlsx', 'mimeType': kad_excel.MIME,
            'buffer': kad_excel.workbook([dict(case_number='А1-1/2099', act_date='10.02.2099', status='')])
        })
        expect(numbers).to_have_value('А1-1/2099 | 10.02.2099')
        expect(page.locator('#kad-case-work a')).to_have_attribute('href', '/tasks/77')
        assert page.evaluate('seen') == []
        page.click('#kad-add')
        expect(page.locator('#kad-case-work')).to_be_hidden()
        page.wait_for_function('window.seen.length === 1')
        expect(page.locator('#kad-queue-results')).to_contain_text('10.02.2099')
        expect(numbers).to_be_editable()
        numbers.fill('А1-2/2099')
        page.click('#kad-add')
        expect(page.locator('#kad-waiting')).to_contain_text('Ожидают поиска · 1')
        numbers.fill('А1-3/2099\nА1-4/2099')
        page.click('#kad-add')
        expect(page.locator('#kad-waiting')).to_contain_text('Ожидают поиска · 3')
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
        expect(page.locator('#kad-waiting')).to_contain_text('Ожидают поиска · 1')
        open_search()
        expect(page.locator('#kad-waiting')).to_contain_text('Ожидают поиска · 1')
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
        expect(page.locator('#kad-waiting')).to_contain_text('Ожидают поиска · 1')
        expect(page.locator('#kad-resume')).to_be_visible()
        assert page.evaluate('seen') == []
        # Installed helpers can still emit the old generic error. Keep their
        # original button, receipt reconciliation and explicit defer action.
        page.evaluate("localStorage.clear()")
        open_search()
        numbers.fill('А8-1/2099\nА8-2/2099\nА8-3/2099')
        page.click('#kad-add')
        page.wait_for_function('!!window.release')
        page.evaluate('release()')
        retry = page.locator('#kad-queue-start')
        expect(retry).to_have_text('Повторить поиск · А8-3/2099', timeout=9000)
        expect(page.locator('#kad-queue-results li').nth(1)).to_contain_text('Отложено')
        expect(page.locator('#kad-queue')).not_to_contain_text('состоянием запуска')
        failed_row = page.locator('#kad-queue-results li').last
        expect(failed_row.get_by_role('button', name='Отложить дело А8-3/2099')).to_be_visible()
        retry.click()
        expect(retry).to_have_text('Вернуться к отложенным')
        assert page.evaluate('seen') == ['А8-1/2099', 'А8-2/2099', 'А8-3/2099', 'А8-3/2099']
        # Exercise the actual service and page scripts. Hold the first PDF
        # while choosing other cases, including a late addition to a live list.
        page.evaluate("localStorage.clear()")
        page.goto('http://127.0.0.1:8000/debtors/intake')
        page.add_style_tag(path=ROOT / 'app/web/static/app.css')
        provision_tabs()
        page.locator('#kad-list-input-tab').click()
        page.evaluate('''() => {
          const tabs = new Map(), original = window.fetch;
          window.started = []; window.finished = []; window.hold = true;
          window.browser = {runtime: {async sendMessage(m) {
            const key = m.lane || 0, job = tabs.get(key);
            if (m.type === 'bridge-capabilities') return {protocol: 1, version: '0.3.11', parallelQueue: 3,
              capabilities: ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'], pdfPermissionReady: true};
            if (m.type === 'bridge-resume') return {requestId: job?.requestId || null};
            if (m.type === 'bridge-start') {
              if (job || tabs.size >= 3) throw Error('capacity');
              started.push(m.caseNumber);
              tabs.set(key, m);
              return {phase:'searching'};
            }
            if (!job || job.requestId !== m.requestId) throw Error('crossed request');
            if (m.type === 'bridge-status') {
              if (!job.url) return {phase:'documents', caseNumber:job.caseNumber, candidates:[1,2].map(n =>
                ({label:job.caseNumber + ' акт ' + n, actDate:'2099-01-0' + n, url:job.caseNumber + '/' + n}))};
              if (hold && job.caseNumber === started[0]) return {phase:'acquiring'};
              return {phase:'ready',body:btoa('%PDF-1.7 synthetic'),source:{
                requestId:m.requestId,caseNumber:job.caseNumber,selectedUrl:job.url}};
            }
            if (m.type === 'bridge-select') { job.url = m.url; return {phase:'acquiring'}; }
            if (m.type === 'bridge-importing') return {ok:true};
            if (m.type === 'bridge-finish') {
              if (!m.taskUrl) throw Error('unconfirmed');
              finished.push(job.caseNumber);
              tabs.delete(key);
              return {ok:true};
            }
            throw Error('unexpected message');
          }}};
          window.fetch = async (url, opts) => {
            if (url !== '/kad-helper/import') return original(url, opts);
            const source = JSON.parse(opts.body.get('source'));
            if (source.selectedUrl !== source.caseNumber + '/2') throw Error('wrong PDF');
            return Response.json({task_url:await accept(source)});
          };
        }''')
        for script in ('app/web/static/kad-pipeline.js', 'browser-extension/kad-helper/protocol.js',
                       'browser-extension/kad-helper/queue.js', 'browser-extension/kad-helper/service.js'):
            page.add_script_tag(path=ROOT / script)
        expect(page.locator('#kad-add')).to_be_enabled()
        numbers.fill('А5-1/2099')
        page.click('#kad-add')
        intro = page.locator('#kad-candidate-choices .kad-choices-intro')
        expect(intro).to_contain_text('А5-1/2099')
        numbers.fill('\n'.join(f'А5-{n}/2099' for n in range(2, 6)))
        page.click('#kad-add')
        expect(page.locator('#kad-queue-results li')).to_have_count(5)
        expect(page.locator('#kad-waiting')).to_be_empty()
        page.wait_for_function('started.length === 3', timeout=7000)
        expect(intro).to_have_count(1)
        for n in range(1, 6):
            expect(intro).to_contain_text(f'А5-{n}/2099')
            page.locator('#kad-candidate-choices .kad-candidate-action').nth(1).click()
        expect(page.locator('#kad-queue-results a')).to_have_count(4)
        assert page.evaluate('finished.length === 4 && !finished.includes(started[0])')
        page.evaluate('hold = false')
        expect(page.locator('#kad-queue-results a')).to_have_count(5)
        expect(page.locator('#kad-progress')).to_have_js_property('value', 5)
        expect(page.locator('#kad-queue-results a:visible')).to_have_count(0)
        expect(page.locator('#kad-review-link')).to_be_visible()
        expect(page.locator('#kad-review-link')).to_have_attribute('href', '/intake-history?source=kad')
        expect(page.locator('.kad-background-note')).to_be_hidden()
        assert page.evaluate('finished[4] === started[0] && started.length === 5')
        assert '2099' not in page.evaluate('JSON.stringify(localStorage)')
        assert not errors, errors
        browser.close()
    print('KAD pipeline: overlapping lookups, ordered choices, incremental submissions, encrypted waiting list, receipts, 50-row batch and pause passed')


if __name__ == '__main__':
    main()
