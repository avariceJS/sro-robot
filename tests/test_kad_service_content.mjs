import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import vm from 'node:vm';

const CASE = 'А99-12345/2099';
const RUN = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
const IDEMPOTENCY_KEY = 'aaaaaaaabbbbccccddddeeeeeeeeeeee0000000000000000';
const STORAGE_KEY = 'sro-kad-pending-v1';
const ROOT = new URL('../browser-extension/kad-helper/', import.meta.url);
const SOURCE = {requestId: RUN, caseNumber: CASE, cardUrl: `https://kad.arbitr.ru/Card/11111111-2222-3333-4444-555555555555`};
const SELECTED_PDF = 'https://kad.arbitr.ru/Kad/PdfDocument/11111111-2222-3333-4444-555555555555/77777777-8888-9999-aaaa-bbbbbbbbbbbb/order.pdf';
const BODY = Buffer.from('%PDF-1.7 synthetic fixture').toString('base64');

class SyntheticFormData {
  constructor() { this.entries = []; }
  append(...entry) { this.entries.push(entry); }
  get(name) { return this.entries.find(([key]) => key === name)?.[1]; }
}

class SyntheticBlob {
  constructor(parts, options = {}) { this.parts = parts; this.type = options.type || ''; }
}

class SyntheticElement {
  constructor(tagName = 'div') { this.tagName = tagName; this.children = []; this.listeners = {}; this.disabled = false; this.textContent = ''; this.dataset = {}; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute() {}
  addEventListener(type, listener) { this.listeners[type] = listener; }
  querySelectorAll(selector) { return selector === 'button' ? this.children.flatMap(node => node.tagName === 'button' ? [node] : node.children.filter(child => child.tagName === 'button')) : []; }
}

test('a PDF redirect error gives staff direct access to the selected act and upload, without importing', async () => {
  const recovery = {cardUrl: SOURCE.cardUrl, selectedUrl: SELECTED_PDF, label: 'Synthetic court order', actDate: '2024-02-29'};
  const h = await harness({bridgeStatus: {
    phase: 'stopped', reason: 'Synthetic unverified redirect', pdfFailed: true, flowControl: 'row', recovery,
  }});
  await h.submit();
  const actions = h.choices.children[0]?.children[1];
  assert.ok(actions, 'the selected act remains actionable');
  assert.match(h.choices.children[0].children[0].textContent, /загрузки браузера.*откройте выбранный акт в КАД.*Загрузите PDF/);
  assert.equal(actions.children.find(node => node.tagName === 'a').href, SELECTED_PDF);
  assert.ok(actions.children.some(node => node.tagName === 'button' && node.textContent === 'Загрузить скачанный PDF'));
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 1);
  assert.equal(h.requests.some(request => request.url === '/kad-helper/import'), false);
});

async function harness({initialPending = null, resumed = null, receiptQueue = [], importQueue = [],
  bridgeStatus = null, capabilities = null, disconnect = false, probeReplies = {},
  queue = null, employee = '', initialCaseNumber = CASE, initialActDate = ''} = {}) {
  const messages = [];
  const requests = [];
  const session = new Map();
  if (initialPending) session.set(STORAGE_KEY, JSON.stringify(initialPending));
  const listeners = new Map();
  const windowListeners = new Map();
  const status = {textContent: '', dataset: {state: 'checking'}};
  const choices = new SyntheticElement();
  const newSearchTab = {hidden: true};
  const button = {disabled: false, textContent: 'Найти дело в КАД'};
  let liveCapabilities = capabilities || {protocol: 1, version: '0.3.0', capabilities: ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'], pdfPermissionReady: true};
  const form = {
    dataset: {kadEmployee: employee},
    elements: {
      case_number: {value: initialCaseNumber, focus() { this.focused = true; }},
      act_date: {value: initialActDate},
      kad_reprocess: {checked: false, disabled: false},
    },
    querySelector(selector) { return selector === 'button[type=submit]' || selector === 'button[type="submit"]' ? button : null; },
    addEventListener(type, fn) { listeners.set(type, fn); },
    requestSubmit() { form.requestedSubmit = submit(); },
  };
  const location = {
    origin: 'http://localhost:8000',
    pathname: '/',
    assigned: [],
    assign(url) { this.assigned.push(url); },
  };
  const extensionApi = {runtime: {async sendMessage(message) {
    messages.push({...message});
    if (disconnect && message.type === 'bridge-capabilities') throw new Error('Extension context invalidated');
    const probe = probeReplies[message.type];
    if (probe?.length) return probe.shift();
    switch (message.type) {
      case 'bridge-resume': return resumed || {requestId: null};
      case 'bridge-capabilities': return liveCapabilities;
      case 'bridge-start': return {phase: 'searching'};
      case 'bridge-select': return {phase: 'acquiring'};
      case 'bridge-status':
        if (Array.isArray(bridgeStatus)) return bridgeStatus.shift();
        return bridgeStatus || {phase: 'ready', body: BODY, source: SOURCE};
      case 'bridge-importing': return {ok: true};
      case 'bridge-finish': return {ok: true};
      default: return {error: 'unknown synthetic message'};
    }
  }}};
  const fetchImpl = async (url, options) => {
    requests.push({url, options});
    if (queue && url === '/kad-helper/queue') return queue.response(options.body);
    if (url.startsWith('/kad-helper/receipt/')) {
      const response = receiptQueue.length ? receiptQueue.shift() : {status: 404, ok: false};
      if (response instanceof Error) throw response;
      return response;
    }
    if (url === '/kad-helper/saved') return {ok: true, json: async () => ({
      acts: [{task: 91, label: 'Synthetic document', date: '2026-04-03'}],
    })};
    if (url === '/kad-helper/import' || url === '/kad-helper/reuse') {
      const response = importQueue.length ? importQueue.shift() : new Error('synthetic unknown POST result');
      if (response instanceof Error) throw response;
      return response;
    }
    throw new Error(`unexpected synthetic URL: ${url}`);
  };
  const context = vm.createContext({
    URL,
    Promise,
    Error,
    Date,
    Uint8Array,
    AbortSignal: {timeout() { return {syntheticTimeout: true}; }},
    FormData: SyntheticFormData,
    Blob: SyntheticBlob,
    atob,
    crypto: {randomUUID: () => RUN, subtle: globalThis.crypto.subtle},
    TextEncoder, URLSearchParams, localStorage: queue?.storage, navigator: queue?.navigator,
    browser: extensionApi,
    document: {createElement(tag) { return new SyntheticElement(tag); }, querySelector(selector) {
      if (selector === '#kad-queue') return queue?.panel;
      return selector === '#kad-browser-search' ? form : selector === '#kad-browser-status' ? status
        : selector === '#kad-candidate-choices' ? choices : selector === '#kad-new-search-tab' ? newSearchTab : null;
    }},
    sessionStorage: {
      getItem(key) { return session.get(key) ?? null; },
      setItem(key, value) { session.set(key, String(value)); },
      removeItem(key) { session.delete(key); },
    },
    location,
    window: {confirm: () => !!queue?.consent, addEventListener(type, fn) { windowListeners.set(type, fn); }},
    fetch: fetchImpl,
    setTimeout,
    clearTimeout,
  });
  const source = await readFile(new URL('service.js', ROOT), 'utf8');
  const protocol = await readFile(new URL('protocol.js', ROOT), 'utf8');
  vm.runInContext(protocol, context, {filename: 'protocol.js'});
  if (queue) vm.runInContext(await readFile(new URL('queue.js', ROOT), 'utf8'), context, {filename: 'queue.js'});
  vm.runInContext(source, context, {filename: 'service.js'});
  async function submit() {
    const listener = listeners.get('submit');
    assert.equal(typeof listener, 'function', 'service bridge installs a submit handler');
    let prevented = false;
    let stopped = false;
    await listener({
      preventDefault() { prevented = true; },
      stopImmediatePropagation() { stopped = true; },
    });
    assert.equal(prevented, true);
    assert.equal(stopped, true);
  }
  return {messages, requests, session, status, choices, newSearchTab, button, form, location, submit, context, windowListeners, setCapabilities(value) { liveCapabilities = value; }};
}

test('incompatible or unpermitted helpers fail closed before a KAD search', async t => {
  const required = ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'];
  for (const [name, capabilities] of [
    ['legacy helper', {protocol: 1, version: '0.2.12', capabilities: required, pdfPermissionReady: true}],
    ['invalid version', {protocol: 1, version: 'next', capabilities: required, pdfPermissionReady: true}],
    ['missing permission', {protocol: 1, version: '0.3.0', capabilities: required, pdfPermissionReady: false, pdfPermissionMode: 'browser-required'}],
    ['missing protocol feature', {protocol: 1, version: '0.3.1', capabilities: [], pdfPermissionReady: true}],
  ]) {
    await t.test(name, async () => {
      const h = await harness({capabilities});
      await h.submit();
      assert.equal(h.messages.some(message => message.type === 'bridge-start'), false);
      assert.match(h.status.textContent, /несовместима|не подтвердил доступ|отключена/);
      assert.equal(h.form.dataset.kadBridge, 'unavailable');
      assert.equal(h.button.disabled, true);
    });
  }
});

test('extension context loss shows a plain recovery message and does not start a search', async () => {
  const h = await harness({disconnect: true});
  await h.submit();
  assert.match(h.status.textContent, /Связь с помощником потеряна/);
  assert.equal(h.messages.some(message => message.type === 'bridge-start'), false);
});

test('one temporary startup error retries only the read-only connection check', async t => {
  const temporary = {code: 'helper_state', error: 'Потеряна связь с состоянием запуска помощника.'};
  for (const phase of ['bridge-capabilities', 'bridge-resume']) {
    await t.test(phase, async () => {
      const resumed = phase === 'bridge-resume' ? {requestId: RUN, importStarted: true} : null;
      const h = await harness({resumed, probeReplies: {[phase]: [temporary]}});
      await new Promise(resolve => setTimeout(resolve, 350));
      assert.equal(h.messages.filter(message => message.type === phase).length, 2);
      assert.equal(h.button.disabled, false);
      assert.equal(h.form.dataset.kadBridge, 'ready');
      assert.equal(h.messages.some(message => message.type === 'bridge-start'), false);
      assert.deepEqual(h.requests, []);
      if (resumed) {
        assert.deepEqual(JSON.parse(h.session.get(STORAGE_KEY)),
          {requestId: RUN, importStarted: true, reprocess: false});
      }
    });
  }
});

test('the startup check stops after two unavailable replies', async () => {
  const temporary = {code: 'helper_state', error: 'Потеряна связь с состоянием запуска помощника.'};
  const h = await harness({probeReplies: {'bridge-resume': [temporary, temporary]}});
  await new Promise(resolve => setTimeout(resolve, 350));
  assert.equal(h.messages.filter(message => message.type === 'bridge-resume').length, 2);
  assert.equal(h.button.disabled, true);
  assert.equal(h.form.dataset.kadBridge, 'unavailable');
  assert.match(h.status.textContent, /Потеряна связь/);
  assert.deepEqual(h.requests, []);
});

test('compatible store patch version remains accepted by the capability protocol', async () => {
  const h = await harness({capabilities: {
    protocol: 1, version: '0.3.1',
    capabilities: ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'],
    pdfPermissionReady: true,
  }});
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(h.form.dataset.kadProtocol, '1');
  assert.equal(h.button.disabled, false);
});

test('Firefox PDF permission is rechecked when returning from the extension popup', async () => {
  const h = await harness({capabilities: {
    protocol: 1, version: '0.3.0',
    capabilities: ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'],
    pdfPermissionReady: false, pdfPermissionMode: 'user-enable',
  }});
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(h.button.disabled, true);
  assert.equal(h.status.dataset.state, 'permission');
  h.setCapabilities({
    protocol: 1, version: '0.3.0',
    capabilities: ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'],
    pdfPermissionReady: true, pdfPermissionMode: 'user-enable',
  });
  h.windowListeners.get('focus')();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(h.form.dataset.kadBridge, 'ready');
  assert.equal(h.status.dataset.state, 'ready');
  assert.equal(h.button.disabled, false);
});

test('returning from a Firefox permission popup without changing window focus preserves the entered query', async () => {
  const capabilities = {
    protocol: 1, version: '0.3.0',
    capabilities: ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'],
    pdfPermissionReady: false, pdfPermissionMode: 'user-enable',
  };
  const h = await harness({capabilities});
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(h.button.disabled, true);
  h.form.elements.act_date.value = '2099-05-06';

  h.setCapabilities({...capabilities, pdfPermissionReady: true});
  h.windowListeners.get('pointerdown')();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(h.button.disabled, false);
  assert.equal(h.form.elements.case_number.value, CASE);
  assert.equal(h.form.elements.act_date.value, '2099-05-06');
  assert.equal(h.messages.some(message => message.type === 'bridge-start'), false);
});

test('unknown POST retains the run; explicit retry checks receipt and reuses its idempotency key', async () => {
  const h = await harness({
    receiptQueue: [{status: 404, ok: false}, {status: 404, ok: false}],
    importQueue: [new Error('connection lost after POST'), {ok: true, status: 201, async json() { return {task_url: '/tasks/123'}; }}],
  });
  await h.submit();
  const pending = JSON.parse(h.session.get(STORAGE_KEY));
  assert.deepEqual(pending, {requestId: RUN, importStarted: true, reprocess: false});
  assert.equal(h.location.assigned.length, 0, 'unknown POST outcome does not navigate or discard its run');
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 1);
  assert.equal(h.messages.filter(message => message.type === 'bridge-importing').length, 1);

  await h.submit();
  const starts = h.messages.filter(message => message.type === 'bridge-start');
  assert.equal(starts.length, 1, 'explicit retry resumes the existing run instead of starting another KAD search');
  const receiptRequests = h.requests.filter(request => request.url.startsWith('/kad-helper/receipt/'));
  assert.equal(receiptRequests.length, 3, 'two bounded receipt reads after lost POST and one before explicit retry');
  const imports = h.requests.filter(request => request.url === '/kad-helper/import');
  assert.equal(imports.length, 2);
  assert.deepEqual(imports.map(({options}) => options.body.get('idempotency_key')), [IDEMPOTENCY_KEY, IDEMPOTENCY_KEY]);
  assert.deepEqual(imports.map(({options}) => options.body.get('reprocess')), ['false', 'false']);
  assert.ok(imports.every(({options}) => options.redirect === 'error' && options.credentials === 'same-origin'));
  assert.equal(h.messages.filter(message => message.type === 'bridge-importing').length, 2);
  assert.equal(h.messages.filter(message => message.type === 'bridge-finish').length, 1);
  assert.equal(h.session.has(STORAGE_KEY), false);
  assert.deepEqual(h.location.assigned, ['/tasks/123']);
});

test('explicit reprocessing intent survives an unknown import response and retry', async () => {
  const h = await harness({
    receiptQueue: [{status: 404, ok: false}, {status: 404, ok: false}],
    importQueue: [new Error('connection lost after POST'), {ok: true, status: 201, async json() { return {task_url: '/tasks/789'}; }}],
  });
  h.form.elements.kad_reprocess.checked = true;
  await h.submit();
  assert.equal(JSON.parse(h.session.get(STORAGE_KEY)).reprocess, true);
  h.form.elements.kad_reprocess.checked = false;
  await h.submit();
  const imports = h.requests.filter(request => request.url === '/kad-helper/import');
  assert.deepEqual(imports.map(({options}) => options.body.get('reprocess')), ['true', 'true']);
  assert.deepEqual(h.location.assigned, ['/tasks/789']);
});

test('definitive source conflict finishes the helper run and unlocks the explicit retry control', async () => {
  const h = await harness({
    importQueue: [{
      ok: false,
      status: 409,
      async json() {
        return {detail: {code: 'kad_source_conflict', message: 'Synthetic source conflict'}};
      },
    }],
  });
  await h.submit();
  assert.equal(h.status.textContent, 'Synthetic source conflict');
  assert.equal(h.session.has(STORAGE_KEY), false);
  assert.equal(h.form.elements.kad_reprocess.disabled, false);
  assert.equal(h.messages.filter(message => message.type === 'bridge-finish').length, 1);
});

test('a recovered pending run checks its local receipt first and finishes by navigating to that task', async () => {
  const h = await harness({
    initialPending: {requestId: RUN, importStarted: true},
    resumed: {requestId: RUN, importStarted: true},
    receiptQueue: [{status: 200, ok: true, async json() { return {task_url: '/tasks/456'}; }}],
  });
  await new Promise(resolve => setImmediate(resolve));
  h.form.elements.case_number.value = '';
  assert.equal(h.button.formNoValidate, true, 'the previous run can be resumed on a blank reloaded form');
  assert.equal(h.button.textContent, 'Продолжить приём PDF');
  await h.submit();
  assert.equal(h.messages.filter(message => message.type === 'bridge-resume').length, 1);
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 0);
  assert.equal(h.messages.filter(message => message.type === 'bridge-status').length, 0);
  assert.equal(h.messages.filter(message => message.type === 'bridge-finish').length, 1);
  assert.equal(h.requests.filter(request => request.url === '/kad-helper/import').length, 0);
  assert.equal(h.requests.filter(request => request.url === `/kad-helper/receipt/${IDEMPOTENCY_KEY}`).length, 1);
  assert.equal(h.session.has(STORAGE_KEY), false);
  assert.deepEqual(h.location.assigned, ['/tasks/456']);
  assert.equal(h.button.formNoValidate, false);
});

test('a session change during transfer retains the original intake key and blocks that office page', async () => {
  const h = await harness({
    employee: '17',
    importQueue: [{status: 409, ok: false, async json() { return {detail: {code: 'kad_employee_changed'}}; }}],
  });
  h.form.dataset.kadImportEmployee = '1';
  await h.submit();
  const imported = h.requests.find(request => request.url === '/kad-helper/import');
  assert.equal(imported.options.body.get('employee'), '17');
  const pending = JSON.parse(h.session.get(STORAGE_KEY));
  assert.equal(pending.requestId, RUN);
  assert.equal(pending.importStarted, true);
  assert.equal(h.form.dataset.kadBridge, 'employee-changed');
  assert.equal(h.newSearchTab.hidden, false);
  assert.equal(h.button.disabled, true);
  assert.equal(h.messages.some(message => message.type === 'bridge-finish'), false);
});

test('bridge resume can reconstruct a pending run when page session storage is empty', async () => {
  const h = await harness({resumed: {requestId: RUN, importStarted: true}});
  await h.submit();
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 0);
  assert.equal(h.requests[0].url, `/kad-helper/receipt/${IDEMPOTENCY_KEY}`);
  assert.equal(JSON.parse(h.session.get(STORAGE_KEY)).requestId, RUN);
});

test('a same-employee pending search restores its query and remains manual', async () => {
  const query = {employee: '17', caseNumber: CASE, actDate: '2024-02-29'};
  const h = await harness({
    employee: query.employee, initialCaseNumber: '',
    initialPending: {requestId: RUN, query}, resumed: {requestId: RUN},
    bridgeStatus: {phase: 'stopped', reason: 'Synthetic search timeout'},
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.button.textContent, 'Продолжить прежний поиск');
  assert.equal(h.form.elements.case_number.value, CASE);
  assert.equal(h.form.elements.act_date.value, query.actDate);
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 0);
  await h.submit();
  assert.equal(h.form.elements.case_number.value, CASE);
  assert.equal(h.form.elements.act_date.value, query.actDate);
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 0);
  assert.equal(h.session.has(STORAGE_KEY), false);
});

test('search context leaves other employees, existing form values and receipt-only recovery alone', async t => {
  const query = {employee: '17', caseNumber: CASE, actDate: '2024-02-29'};
  for (const [name, options, retained] of [
    ['other employee', {employee: '18', initialCaseNumber: ''}, false],
    ['filled form', {employee: '17', initialCaseNumber: 'А40-1/2099', initialActDate: '2024-03-01'}, true],
    ['receipt only', {employee: '17', initialCaseNumber: '', resumed: {requestId: RUN, importStarted: true}}, false],
  ]) {
    await t.test(name, async () => {
      const h = await harness({initialPending: {requestId: RUN, query}, resumed: {requestId: RUN}, ...options});
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(h.form.elements.case_number.value, options.initialCaseNumber);
      assert.equal(h.form.elements.act_date.value, options.initialActDate || '');
      assert.equal(!!JSON.parse(h.session.get(STORAGE_KEY)).query, retained);
      assert.equal(h.messages.some(message => /bridge-(start|importing)/.test(message.type)), false);
    });
  }
});

test('a gateway reload notice replaces the generic searching status until the next poll', async () => {
  const h = await harness({
    bridgeStatus: [
      {phase: 'searching', notice: 'КАД временно недоступен. Обновляю страницу…'},
      {phase: 'ready', body: BODY, source: SOURCE},
    ],
    importQueue: [{ok: true, status: 201, async json() { return {task_url: '/tasks/7'}; }}],
  });
  const pending = h.submit();
  await new Promise(resolve => setTimeout(resolve, 100));
  assert.equal(h.status.textContent, 'КАД временно недоступен. Обновляю страницу…');
  await pending;
  assert.deepEqual(h.location.assigned, ['/tasks/7']);
});

test('only an opted-in, employee-bound, undated ordinary search enables single PDF inspection', async () => {
  for (const mode of ['ordinary', 'dated', 'reprocess', 'manual', 'legacy', 'unbound']) {
    const h = await harness({employee: mode === 'unbound' ? '' : '7', initialActDate: mode === 'dated' ? '2099-01-01' : ''});
    h.form.dataset.kadInspectSingle = mode === 'legacy' ? '' : '1';
    h.form.elements.kad_manual_pick = {checked: mode === 'manual'};
    h.form.elements.kad_reprocess.checked = mode === 'reprocess';
    await h.submit();
    const start = h.messages.find(message => message.type === 'bridge-start');
    assert.equal(start.inspectSingle === true, mode === 'ordinary', mode);
  }
});

test('title ordering and filtering never select an act or change its URL', async () => {
  const candidates = ['Решение', 'Акт', 'ОПРЕДЕЛЕНИЕ о принятии', 'Отзыв', 'Уведомление'].map((label, index) =>
    ({url: 'https://kad.arbitr.ru/' + index + '.pdf', label, actDate: '2099-02-0' + (index + 1)}));
  const h = await harness({bridgeStatus: [
    {phase: 'documents', caseNumber: CASE, candidates}, {phase: 'stopped', reason: 'Done'},
  ]});
  const pending = h.submit();
  await new Promise(resolve => setTimeout(resolve, 50));
  const [, filter, count, ...rows] = h.choices.children;
  assert.equal(rows[0].children[0].children[0].textContent, candidates[2].label);
  assert.equal(candidates[0].label, 'Решение');
  for (const value of ['03.02', 'принятии']) {
    filter.value = value;
    filter.listeners.input();
    assert.equal(count.textContent, 'Найдено: 1');
    assert.equal(rows[0].hidden, false);
    assert.equal(rows[1].hidden, true);
  }
  assert.equal(h.messages.some(message => message.type === 'bridge-select'), false);
  await rows[0].children[1].listeners.click();
  assert.equal(h.messages.find(message => message.type === 'bridge-select').url, candidates[2].url);
  await pending;
});

test('ambiguous KAD inventory is shown in the local service and explicit selection continues import', async () => {
  const candidates = [
    {url: `${SOURCE.cardUrl.replace('/Card/', '/Kad/PdfDocument/')}/11111111-2222-3333-4444-555555555555/decision.pdf`, label: 'Synthetic decision', actDate: '2024-02-29'},
    {url: `${SOURCE.cardUrl.replace('/Card/', '/Kad/PdfDocument/')}/22222222-2222-3333-4444-555555555555/definition.pdf`, label: 'Synthetic definition', actDate: '2024-03-01'},
  ];
  const h = await harness({
    bridgeStatus: [
      {phase: 'documents', caseNumber: CASE, requestedDate: null, candidates},
      {phase: 'ready', body: BODY, source: {...SOURCE, candidates, selectedUrl: candidates[1].url, selectionReason: 'employee_selected_visible_document'}},
    ],
    importQueue: [{ok: true, status: 201, async json() { return {task_url: '/tasks/81'}; }}],
  });
  // The click occurs in the final polling interval of the original search.
  let now = Date.now();
  h.context.Date = class extends Date { static now() { return now; } };
  const submitted = h.submit();
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.match(h.status.textContent, /Выберите судебный акт/);
  const buttons = h.choices.querySelectorAll('button');
  assert.equal(buttons.length, 3);
  assert.match(h.choices.children[1].children[0].children[0].textContent, /Synthetic decision/);
  assert.match(h.choices.children[2].children[0].children[1].textContent, /01\.03\.2024/);
  now += 299900;
  await buttons[1].listeners.click();
  now += 750;
  assert.equal(buttons[2].disabled, true, 'another search cannot replace a selected PDF');
  await submitted;
  const choiceMessage = h.messages.find(message => message.type === 'bridge-select');
  assert.equal(choiceMessage.url, candidates[1].url);
  assert.deepEqual(h.location.assigned, ['/tasks/81']);
});

test('the service requires explicit confirmation even when only one visible PDF is returned', async () => {
  const candidate = {url: 'https://kad.arbitr.ru/Kad/PdfDocument/11111111-2222-3333-4444-555555555555/11111111-2222-3333-4444-555555555555/decision.pdf', label: 'Synthetic sole visible act', actDate: '2024-02-29'};
  const h = await harness({
    bridgeStatus: [
      {phase: 'documents', caseNumber: CASE, requestedDate: null, candidateInventoryComplete: false, candidates: [candidate]},
      {phase: 'ready', body: BODY, source: {...SOURCE, candidates: [candidate], selectedUrl: candidate.url, selectionReason: 'employee_selected_visible_document', candidateInventoryComplete: false}},
    ],
    importQueue: [{ok: true, status: 201, async json() { return {task_url: '/tasks/82'}; }}],
  });
  const submitted = h.submit();
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal(h.choices.querySelectorAll('button').length, 2);
  assert.match(h.choices.children[1].children[0].children[0].textContent, /Synthetic sole visible act/);
  assert.equal(h.messages.some(message => message.type === 'bridge-select'), false);
  await h.choices.querySelectorAll('button')[0].listeners.click();
  await submitted;
  assert.equal(h.messages.find(message => message.type === 'bridge-select').url, candidate.url);
  assert.deepEqual(h.location.assigned, ['/tasks/82']);
});

test('changing the search after results stops before any selection or local import', async () => {
  const candidate = {url: 'https://kad.arbitr.ru/Kad/PdfDocument/11111111-2222-3333-4444-555555555555/11111111-2222-3333-4444-555555555555/decision.pdf', label: 'Synthetic act', actDate: '2024-02-29'};
  const h = await harness({
    bridgeStatus: {phase: 'documents', caseNumber: CASE, requestedDate: candidate.actDate, candidates: [candidate]},
  });
  h.form.elements.act_date.value = candidate.actDate;
  const firstSearch = h.submit();
  await new Promise(resolve => setTimeout(resolve, 50));
  const [select, cancel] = h.choices.querySelectorAll('button');
  assert.match(cancel.textContent, /Изменить номер дела или дату/);
  cancel.listeners.click();
  await select.listeners.click();
  await firstSearch;
  assert.deepEqual(h.messages.filter(message => message.type === 'bridge-finish'), [
    {type: 'bridge-finish', requestId: RUN},
  ]);
  assert.equal(h.messages.some(message => /bridge-(select|importing)/.test(message.type)), false);
  assert.equal(h.choices.children.length, 0);
  assert.equal(h.requests.length, 0);
  assert.equal(h.session.has(STORAGE_KEY), false);
  assert.equal(h.form.elements.case_number.focused, true);
  assert.equal(h.form.elements.act_date.value, candidate.actDate);
  assert.equal(h.form.elements.kad_reprocess.disabled, false);
  assert.equal(h.button.disabled, false);
});

test('a cancel recovery that finds an import preserves its receipt after the helper run disappears', async () => {
  const h = await harness({
    initialPending: {requestId: RUN, cancelRequested: true, importStarted: false},
    probeReplies: {'bridge-resume': [{requestId: RUN}, {requestId: RUN, importStarted: true}, {requestId: null}]},
    bridgeStatus: {phase: 'stopped', reason: 'Synthetic helper run lost after import'},
  });
  await h.submit();
  const stored = JSON.parse(h.session.get(STORAGE_KEY));
  assert.equal(stored.importStarted, true);
  assert.equal(stored.cancelRequested, undefined);
  await h.submit();
  assert.equal(h.messages.some(message => /bridge-(start|finish)/.test(message.type)), false);
  assert.ok(h.requests.length > 2);
  assert.ok(h.requests.every(request => request.url === '/kad-helper/receipt/' + IDEMPOTENCY_KEY));
  assert.equal(JSON.parse(h.session.get(STORAGE_KEY)).requestId, RUN);
});

test('a lost cancel acknowledgement is reconciled before starting a new KAD search', async () => {
  const candidate = {url: SOURCE.selectedUrl, label: 'Synthetic act', actDate: '2024-02-29'};
  for (const binding of [{requestId: RUN, importStarted: false}, {requestId: null}]) {
    const h = await harness({
      bridgeStatus: [
        {phase: 'documents', caseNumber: CASE, requestedDate: candidate.actDate, candidates: [candidate]},
        {phase: 'stopped', reason: 'Synthetic next search'},
      ],
      probeReplies: {
        'bridge-resume': [{requestId: null}, binding],
        'bridge-finish': [{error: 'synthetic lost acknowledgement'}],
      },
    });
    h.form.elements.act_date.value = candidate.actDate;
    const firstSearch = h.submit();
    await new Promise(resolve => setTimeout(resolve, 50));
    h.choices.querySelectorAll('button')[1].listeners.click();
    await firstSearch;
    assert.match(h.status.textContent, /Остановка прежнего поиска не подтверждена/);
    assert.equal(JSON.parse(h.session.get(STORAGE_KEY)).cancelRequested, true);
    assert.equal(h.button.textContent, 'Проверить остановку');
    const cut = h.messages.length;
    h.form.elements.act_date.value = '2024-03-01';
    await h.submit();
    const firstSteps = binding.requestId ? ['bridge-resume', 'bridge-finish'] : ['bridge-resume'];
    assert.deepEqual(h.messages.slice(cut).map(message => message.type), firstSteps);
    assert.equal(h.button.formNoValidate, false);
    assert.equal(h.button.textContent, 'Найти дело в КАД');
    await h.submit();
    assert.equal(h.messages.filter(message => message.type === 'bridge-start')[1].actDate, '2024-03-01');
    assert.equal(h.requests.length, 0);
    assert.equal(h.session.has(STORAGE_KEY), false);
  }
});

test('a requested act date with no visible match stops without importing or starting another search', async () => {
  const candidate = {url: 'https://kad.arbitr.ru/Kad/PdfDocument/11111111-2222-3333-4444-555555555555/11111111-2222-3333-4444-555555555555/decision.pdf', label: 'Synthetic act'};
  const h = await harness({bridgeStatus: {phase: 'documents', caseNumber: CASE, requestedDate: '2024-02-29', candidates: [candidate]}});
  await h.submit();
  assert.match(h.status.textContent, /Ничего не импортировано/);
  assert.equal(h.requests.filter(request => request.url === '/kad-helper/import').length, 0);
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 1);
  assert.equal(h.messages.filter(message => message.type === 'bridge-select').length, 0);
  assert.equal(h.messages.find(message => message.type === 'bridge-finish').keepTab, undefined);
  assert.equal(h.session.has(STORAGE_KEY), false);
});

test('a date mismatch shows the closest distinct visible act dates without selecting or importing', async () => {
  const candidates = ['2024-12-01', '2024-02-28', '2024-02-28', '2024-03-01', '2024-03-02', '2024-02-30', null]
    .map((actDate, index) => ({url: `https://kad.arbitr.ru/PdfDocument/${index}`, label: 'Synthetic act', actDate}));
  const h = await harness({bridgeStatus: {
    phase: 'documents', caseNumber: CASE, requestedDate: '2024-02-29', candidates,
  }});
  h.form.elements.act_date.value = '2024-02-29';
  await h.submit();
  assert.match(h.status.textContent, /28\.02\.2024, 01\.03\.2024, 02\.03\.2024/);
  assert.doesNotMatch(h.status.textContent, /01\.12\.2024/);
  assert.equal(h.form.elements.act_date.value, '2024-02-29');
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 1);
  assert.equal(h.messages.some(message => /bridge-(select|importing)/.test(message.type)), false);
  assert.equal(h.requests.length, 0);
});

test('checking the printed date requires a new same-input search and an explicit PDF choice', async () => {
  const candidate = {url: SOURCE.selectedUrl, label: 'Synthetic act', actDate: '2024-03-01'};
  const documents = {phase: 'documents', caseNumber: CASE, requestedDate: '2024-02-29', candidates: [candidate]};
  const source = {...SOURCE, candidates: [candidate], actDate: documents.requestedDate,
    selectionReason: 'employee_selected_for_pdf_date_check'};
  const h = await harness({
    bridgeStatus: [documents, documents, {...documents, verifyPrintedDate: true}, {phase: 'ready', body: BODY, source}],
    importQueue: [{ok: true, status: 201, async json() { return {task_url: '/tasks/91'}; }}],
  });
  h.form.dataset.kadVerifyPdfDate = '1';
  h.form.elements.act_date.value = documents.requestedDate;
  await h.submit();
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 1);
  assert.equal(h.requests.length, 0);
  const [retry] = h.choices.querySelectorAll('button');
  assert.match(retry.textContent, /Повторить поиск/);
  h.form.elements.act_date.value = '2024-02-28';
  retry.listeners.click();
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 1);
  assert.equal(h.choices.querySelectorAll('button').length, 0);
  h.form.elements.act_date.value = documents.requestedDate;
  await h.submit();
  h.choices.querySelectorAll('button')[0].listeners.click();
  await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal(h.messages.filter(message => message.type === 'bridge-start')[2].verifyPrintedDate, true);
  assert.equal(h.messages.some(message => message.type === 'bridge-select'), false);
  const [select] = h.choices.querySelectorAll('button');
  assert.match(select.textContent, /Сверить дату/);
  await select.listeners.click();
  await h.form.requestedSubmit;
  assert.equal(h.messages.find(message => message.type === 'bridge-select').url, candidate.url);
  assert.deepEqual(h.location.assigned, ['/tasks/91']);
});

test('an empty visible PDF inventory stops promptly without claiming the case has no documents', async () => {
  const h = await harness({bridgeStatus: {phase: 'documents', caseNumber: CASE, requestedDate: null, candidates: []}});

  await h.submit();

  assert.match(h.status.textContent, /не видно PDF/);
  assert.match(h.status.textContent, /Полнота списка не подтверждена/);
  assert.equal(h.requests.filter(request => request.url === '/kad-helper/import').length, 0);
  assert.equal(h.messages.filter(message => message.type === 'bridge-start').length, 1);
  assert.equal(h.messages.filter(message => message.type === 'bridge-select').length, 0);
  assert.equal(h.messages.find(message => message.type === 'bridge-finish').keepTab, undefined);
  assert.equal(h.session.has(STORAGE_KEY), false);
});


test('a closed KAD tab reports a terminal failure without posting a local import', async () => {
  const reason = 'Вкладка КАД закрыта. Передача документа не выполнена; запустите новый поиск.';
  const h = await harness({bridgeStatus: {phase: 'stopped', reason}});

  await h.submit();

  assert.equal(h.status.textContent, reason);
  assert.equal(h.requests.filter(request => request.url === '/kad-helper/import').length, 0);
  assert.equal(h.messages.filter(message => message.type === 'bridge-importing').length, 0);
  assert.equal(h.messages.filter(message => message.type === 'bridge-finish').length, 1);
  assert.equal(h.messages.find(message => message.type === 'bridge-finish').keepTab, undefined);
  assert.equal(h.session.has(STORAGE_KEY), false);
});

test('capture failure before import clears the pending run and requests tab cleanup', async () => {
  const h = await harness({bridgeStatus: {phase: 'stopped', reason: 'Synthetic capture failure'}});

  await h.submit();

  assert.equal(h.status.textContent, 'Synthetic capture failure');
  assert.equal(h.session.has(STORAGE_KEY), false);
  assert.equal(h.requests.filter(request => request.url === '/kad-helper/import').length, 0);
  const finish = h.messages.find(message => message.type === 'bridge-finish');
  assert.ok(finish);
  assert.equal(finish.keepTab, undefined);
});

function queueFixture(saved) {
  const elements = {};
  const data = new Map(saved ? [['sro-kad-queue-v1:7', JSON.stringify(saved)]] : []);
  const panel = new SyntheticElement();
  panel.querySelector = selector => elements[selector] ||= new SyntheticElement();
  return {
    data, panel, items: [{requestId: RUN, caseNumber: CASE}],
    storage: {
      getItem: key => data.get(key) ?? null,
      setItem: (key, value) => data.set(key, value),
      removeItem: key => data.delete(key),
    },
    navigator: {locks: {request: async (_key, _options, fn) => fn({})}},
    control: name => panel.querySelector('#kad-queue-' + name),
    click(name) { return this.control(name).listeners.click(); },
    response(body) {
      assert.equal(body.get('employee'), '7');
      assert.ok(body.get('token') === 'sealed' || body.get('dockets') === CASE);
      return {ok: true, json: async () => ({token: 'sealed', items: structuredClone(this.items)})};
    },
  };
}

test('queue checks the list without searching and blocks concurrent tabs and a challenged result', async () => {
  const queue = queueFixture();
  const h = await harness({queue, employee: '7', bridgeStatus: {phase: 'stopped', reason: 'challenge'}});
  queue.control('list').value = CASE;
  await queue.click('start');
  assert.equal(queue.data.get('sro-kad-queue-v1:7'), '{"token":"sealed"}');
  const locks = queue.navigator.locks;
  queue.navigator.locks = {request: async (_key, _options, fn) => fn(null)};
  await queue.click('start');
  assert.match(queue.control('state').textContent, /другой вкладке/);
  assert.equal(h.messages.filter(m => m.type === 'bridge-start').length, 0);
  queue.navigator.locks = locks;
  queue.items.push({caseNumber: 'А99-2/2099', requestId: '00000000-0000-0000-0000-000000000001'});
  await queue.click('start');
  assert.equal(h.messages.filter(m => m.type === 'bridge-start').length, 1);
  assert.equal(h.status.textContent, 'challenge');
  assert.equal(h.requests.some(r => r.url === '/kad-helper/import'), false);
  assert.equal(h.location.assigned.length, 0);
});

test('reload after the final commit releases the tab binding even before clearing the queue', async () => {
  const queue = queueFixture({token: 'sealed', transferring: RUN});
  queue.items[0].task_url = '/tasks/91';
  const h = await harness({queue, employee: '7', resumed: {requestId: RUN, importStarted: true},
    initialPending: {queue: true, employee: '7', requestId: RUN, importStarted: true}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.session.has(STORAGE_KEY), false);
  assert.equal(h.messages.filter(m => m.type === 'bridge-finish' && m.requestId === RUN).length, 1);
  assert.equal(queue.control('start').hidden, true);
  assert.equal(h.button.textContent, 'Найти дело в КАД');
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests[0].url, '/kad-helper/queue');
});

test('lost PDF buffer requires explicit recovery with the same key and refuses different bytes', async () => {
  const queue = queueFixture();
  const h = await harness({queue, employee: '7'});
  queue.control('list').value = CASE;
  await queue.click('start');
  await queue.click('start');
  const saved = JSON.parse(queue.data.get('sro-kad-queue-v1:7'));
  assert.equal(saved.transferring, RUN);
  assert.equal(saved.fingerprint.length, 64);
  assert.equal(h.requests.filter(r => r.url === '/kad-helper/import').length, 1);
  for (const [changed, consent] of [[false, false], [true, true], [false, true]]) {
    const next = queueFixture({...saved, retryAt: Date.now() - 1});
    next.consent = consent;
    const retried = await harness({queue: next, employee: '7', resumed: {requestId: RUN, importStarted: true},
      initialPending: {queue: true, employee: '7', requestId: RUN, importStarted: true},
      bridgeStatus: [{phase: 'stopped'}, {phase: 'ready', body: changed ? btoa('different') : BODY, source: SOURCE}]});
    await new Promise(resolve => setImmediate(resolve));
    await next.click('start');
    assert.equal(retried.messages.filter(m => m.type === 'bridge-start').length, Number(consent));
    assert.equal(retried.messages.filter(m => m.type === 'bridge-finish')[0].requestId, RUN);
    const imports = retried.requests.filter(r => r.url === '/kad-helper/import');
    assert.equal(imports.length, Number(consent && !changed));
    if (imports.length) assert.equal(imports[0].options.body.get('idempotency_key'), IDEMPOTENCY_KEY);
    assert.equal(next.control('clear').hidden, false);
  }
});

test('deferral survives reopening without reordering or marking a docket accepted', async () => {
  const queue = queueFixture();
  const second = {requestId: '00000000-0000-0000-0000-000000000001', caseNumber: 'А99-2/2099'};
  queue.items.push(second);
  const h = await harness({queue, employee: '7'});
  queue.control('list').value = CASE;
  await queue.click('start');
  await queue.control('results').children[0].children[1].children[0].listeners.click();
  const saved = JSON.parse(queue.data.get('sro-kad-queue-v1:7'));
  assert.deepEqual(saved.deferred, [RUN]);
  assert.equal(h.messages.filter(m => m.type === 'bridge-start').length, 0);
  const restored = queueFixture(saved);
  restored.items.push(second);
  const retry = await harness({queue: restored, employee: '7', bridgeStatus: {phase: 'stopped'}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(restored.control('results').children[0].children[1].textContent, 'Отложено');
  await restored.click('start');
  assert.equal(retry.messages.find(m => m.type === 'bridge-start').requestId, second.requestId);
  assert.equal(retry.requests.some(r => r.url === '/kad-helper/import'), false);
});

test('unreadable list after key rotation can be discarded only explicitly, without PDF permission', async () => {
  const queue = queueFixture({token: 'old', transferring: RUN});
  queue.response = () => ({status: 422, ok: false, json: async () => ({detail: 'old key'})});
  const h = await harness({queue, employee: '7', disconnect: true,
    initialPending: {queue: true, employee: '7', requestId: RUN, importStarted: true}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(queue.control('state').textContent, 'old key');
  await queue.click('clear');
  assert.equal(queue.data.size, 1);
  queue.consent = true;
  await queue.click('clear');
  assert.equal(queue.data.size, 0);
  assert.equal(queue.control('entry').hidden, false);
  assert.equal(h.messages.filter(m => m.type === 'bridge-start').length, 0);
  assert.ok(h.requests.every(r => r.url === '/kad-helper/queue'));
});

test('late answer opens a confirmed task without repeating the import', async () => {
  const h = await harness({
    importQueue: [new Error('lost response')],
    receiptQueue: [{status: 404, ok: false}, {status: 200, ok: true, async json() { return {task_url: '/tasks/42'}; }}],
  });
  await h.submit();
  assert.equal(h.requests.filter(entry => entry.url === '/kad-helper/import').length, 1);
  assert.deepEqual(h.location.assigned, ['/tasks/42']);
  assert.equal(h.messages.find(m => m.type === 'bridge-finish').taskUrl, '/tasks/42');
});

test('definite Office rejection releases the run without claiming a receipt', async () => {
  const h = await harness({importQueue: [{status: 413, ok: false, async json() { return {}; }}]});
  await h.submit();
  assert.equal(h.session.has(STORAGE_KEY), false);
  assert.match(h.status.textContent, /размер/);
  assert.equal(h.messages.find(m => m.type === 'bridge-finish').taskUrl, undefined);
  assert.equal(h.location.assigned.length, 0);
});

test('a definite first rejection releases the queue fingerprint and allows deferral', async () => {
  const queue = queueFixture();
  queue.items.push({caseNumber: 'А99-2/2099', requestId: 'bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee'});
  const h = await harness({queue, employee: '7', importQueue: [{status: 422, ok: false, async json() { return {}; }}]});
  queue.control('list').value = CASE;
  await queue.click('start');
  await queue.click('start');
  const saved = JSON.parse(queue.data.get('sro-kad-queue-v1:7'));
  assert.equal(saved.transferring, undefined);
  assert.equal(saved.fingerprint, undefined);
  assert.equal(queue.control('results').children[0].children[1].children[0].textContent, 'Отложить');
  assert.equal(h.requests.filter(entry => entry.url === '/kad-helper/import').length, 1);
});

test('multi-act choice is deferred before import and the following challenge still stops the batch', async () => {
  const queue = queueFixture();
  queue.items.push({caseNumber: 'А99-2/2099', requestId: '00000000-0000-0000-0000-000000000001'});
  const h = await harness({queue, employee: '7', bridgeStatus: [
    {phase: 'documents', caseNumber: CASE, requestedDate: null, candidates: [{}, {}]},
    {phase: 'stopped', reason: 'challenge'},
  ]});
  queue.control('list').value = CASE;
  await queue.click('start');
  await queue.click('start');
  assert.deepEqual(JSON.parse(queue.data.get('sro-kad-queue-v1:7')).deferred, [RUN]);
  assert.equal(h.messages.filter(m => m.type === 'bridge-start').length, 2);
  assert.deepEqual(h.messages.filter(m => m.type === 'bridge-finish').map(m => m.requestId), [RUN, queue.items[1].requestId]);
  assert.equal(h.messages.some(m => m.type === 'bridge-select'), false);
  assert.equal(h.requests.some(r => r.url === '/kad-helper/import'), false);
  assert.equal(h.status.textContent, 'challenge');
});

test('dated list requires the exact requested date before PDF transfer', async () => {
  const queue = queueFixture();
  queue.items[0].actDate = '2099-01-19';
  const h = await harness({queue, employee: '7'});
  queue.control('list').value = CASE;
  await queue.click('start');
  await queue.click('start');
  assert.equal(h.messages.find(m => m.type === 'bridge-start').actDate, '2099-01-19');
  assert.equal(h.requests.some(r => r.url === '/kad-helper/import'), false);
  assert.equal(JSON.parse(queue.data.get('sro-kad-queue-v1:7')).transferring, undefined);
});

async function parallelList(size, handler, recoveryActions) {
  const queue = queueFixture();
  for (let i = 1; i < size; i++) queue.items.push({
    caseNumber: 'А9-' + i + '/2099', requestId: String(i) + RUN.slice(1),
  });
  const context = vm.createContext({
    localStorage: queue.storage, navigator: queue.navigator, URLSearchParams, AbortSignal,
    document: {createElement: tag => new SyntheticElement(tag)}, setTimeout, clearTimeout,
    window: {addEventListener() {}}, fetch: (_, options) => queue.response(options.body),
  });
  vm.runInContext(await readFile(new URL('queue.js', ROOT), 'utf8'), context);
  context.SroKadQueue(queue.panel, '7', {
    width: 3, async enter() {}, leave() {}, async reconcile() { return []; },
    recoveryActions,
    run(row, mark, _defer, observer) {
      return handler(queue.items.find(item => item.requestId === row.requestId), mark, observer);
    },
  });
  queue.control('list').value = CASE;
  await queue.click('start');
  return queue;
}

test('overlapping transfers retain the correct unknown fingerprint on sibling rejection and success', async () => {
  const releases = [];
  const recovery = {selectedUrl: SELECTED_PDF};
  const queue = await parallelList(3, async (row, mark, {lane}) => {
    const release = mark('hash-' + lane);
    await new Promise(resolve => { releases[lane] = resolve; });
    if (lane === 0) { release(); return {rowError: 'rejected', recovery}; }
    if (lane === 1) return row.task_url = '/tasks/91';
    throw Error('lost receipt');
  }, (source, caseNumber) => {
    const link = new SyntheticElement('a');
    link.href = source.selectedUrl;
    link.textContent = caseNumber;
    return link;
  });
  const completed = queue.click('start');
  const state = () => JSON.parse(queue.data.get('sro-kad-queue-v1:7'));
  for (let i = 0; i < 100 && !releases[2]; i++) await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal(Object.keys(state().additional).length, 2);
  releases[1]();
  releases[0]();
  releases[2]();
  await completed;
  assert.equal(state().transferring, queue.items[2].requestId);
  assert.equal(state().fingerprint, 'hash-2');
  assert.equal(state().additional, undefined);
  assert.equal(state().deferred, undefined);
  const failedRow = queue.control('results').children[0].children[1];
  assert.equal(failedRow.children[0].href, SELECTED_PDF);
  assert.equal(failedRow.children[0].textContent, CASE);
  assert.equal(queue.control('results').children[1].children[1].href, '/tasks/91?pipeline=1');
});

test('a slow gateway reduces concurrency and a challenge stops new admissions', async () => {
  let starts = 0, release;
  const queue = await parallelList(4, async (row, _mark, observer) => {
    starts++;
    if (starts === 1) {
      observer.slow();
      await new Promise(resolve => { release = resolve; });
      return {rowError: 'gateway'};
    }
    throw Error('challenge');
  });
  const completed = queue.click('start');
  await new Promise(resolve => setTimeout(resolve, 1800));
  assert.equal(starts, 1);
  release();
  await completed;
  assert.equal(starts, 2);
  assert.equal(queue.control('state').textContent, 'challenge');
});

test('direct card admission waits locally and does not send a stale docket', async () => {
  for (const changed of [false, true]) {
    const h = await harness({employee: '7', probeReplies: {'bridge-start': [{phase: 'pacing', waitMs: 25}]},
      bridgeStatus: {phase: 'stopped', reason: 'Done'}});
    const done = h.submit();
    await new Promise(resolve => setImmediate(resolve));
    if (changed) h.form.elements.case_number.value = 'А55-1/2099';
    await done;
    const starts = h.messages.filter(m => m.type === 'bridge-start');
    assert.equal(starts.length, changed ? 1 : 2);
    assert.ok(starts.every(m => m.directCard === true && m.requestId === RUN));
    assert.equal(h.requests.length, 0);
    assert.equal(h.session.has(STORAGE_KEY), false);
  }
});

test('single search retries only a confirmed 429 with the same key and a fresh employee check', async () => {
  for (const mode of ['retry', 'changed', 'cancel', 'persistent', 'receipt', 'session']) {
    const queue = queueFixture();
    if (mode === 'session') queue.response = () => ({ok: false, status: 409});
    const denial = {phase: 'stopped', flowControl: 'cooldown', retryAt: Date.now() + (mode === 'cancel' ? 60000 : 25),
      persistent: mode === 'persistent'};
    const h = await harness({employee: '7', queue, bridgeStatus: [denial, denial],
      receiptQueue: mode === 'receipt' ? [{ok: true, json: async () => ({task_url: '/tasks/14'})}] : []});
    const done = h.submit();
    await new Promise(resolve => setImmediate(resolve));
    if (mode === 'changed') h.form.elements.case_number.value = 'А55-1/2099';
    if (mode === 'cancel') h.choices.children[0].listeners.click();
    await done;
    assert.deepEqual(h.messages.filter(m => m.type === 'bridge-start').map(m => m.requestId),
      mode === 'retry' ? [RUN, RUN] : [RUN], mode);
    assert.equal(h.requests.some(r => r.url === '/kad-helper/import'), false);
    assert.equal(h.session.has(STORAGE_KEY), false);
    if (mode === 'receipt') assert.deepEqual(h.location.assigned, ['/tasks/14']);
    if (mode === 'retry' || mode === 'persistent') assert.match(h.status.textContent, /429/);
    if (mode === 'cancel') assert.match(h.status.textContent, /отменён/);
  }
});

test('batch 429 holds new work, checks receipts before retry, and respects pause and a second denial', async () => {
  for (const mode of ['resume', 'pause', 'receipt', 'persistent', 'repeat']) {
    const seen = [];
    const queue = await parallelList(2, async row => {
      seen.push(row.requestId);
      if (seen.length === 1 || mode === 'repeat')
        return {retryAt: Date.now() + (mode === 'pause' ? 60000 : 40), persistent: mode === 'persistent'};
      return row.task_url = '/tasks/' + seen.length;
    });
    const done = queue.click('start');
    await new Promise(resolve => setImmediate(resolve));
    assert.match(queue.control('state').textContent, /429/);
    assert.ok(JSON.parse(queue.data.get('sro-kad-queue-v1:7')).retryAt);
    if (mode === 'pause') {
      queue.click('pause');
      await done;
      const resumed = queue.click('start');
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(queue.control('pause').hidden, false);
      queue.click('pause');
      await resumed;
    }
    if (mode === 'receipt') queue.items[0].task_url = '/tasks/12';
    await done;
    const second = queue.items[1].requestId;
    assert.deepEqual(seen, mode === 'resume' ? [RUN, RUN, second] : mode === 'receipt' ? [RUN, second]
      : mode === 'repeat' ? [RUN, RUN] : [RUN], mode);
    assert.equal(queue.control('start').disabled, false);
    if (['resume', 'receipt'].includes(mode)) assert.match(queue.control('state').textContent, /2 из 2/);
    else assert.match(queue.control('state').textContent, /Можно продолжить/);
  }
});

test('explicit saved act opens the existing task with no KAD search or PDF transfer', async () => {
  const h = await harness({employee: '7', importQueue: [{ok: true, json: async () => ({task_url: '/tasks/91'})}]});
  h.form.dataset.kadReuse = '1';
  const submitted = h.submit();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(h.choices.children[1].textContent, /03.04.2026.*Synthetic document.*91/);
  h.choices.children[1].listeners.click();
  await submitted;
  assert.deepEqual(h.location.assigned, ['/tasks/91']);
  assert.deepEqual(h.requests.map(r => r.url), ['/kad-helper/saved', '/kad-helper/reuse']);
  assert.equal(h.requests[1].options.body.get('task_id'), '91');
  assert.equal(h.messages.some(m => m.type === 'bridge-start'), false);
});

test('queue binds a saved act choice to the row receipt without a browser search', async () => {
  const queue = queueFixture();
  const h = await harness({queue, employee: '7', importQueue: [{ok: true, json: async () => {
    queue.items[0].task_url = '/tasks/91';
    return {task_url: '/tasks/91'};
  }}]});
  h.form.dataset.kadReuse = '1';
  queue.control('list').value = CASE;
  await queue.click('start');
  const started = queue.click('start');
  await new Promise(resolve => setImmediate(resolve));
  h.choices.children[1].listeners.click();
  await started;
  assert.equal(h.requests.find(r => r.url === '/kad-helper/reuse').options.body.get('run'), RUN);
  assert.equal(h.messages.some(m => m.type === 'bridge-start'), false);
  assert.equal(queue.control('start').hidden, true);
});

test('one missed status reply does not abandon the run or repeat a command', async () => {
  const h = await harness({
    probeReplies: {'bridge-status': [{code: 'helper_state', error: 'temporary'}]},
    importQueue: [{ok: true, json: async () => ({task_url: '/tasks/91'})}],
  });
  await h.submit();
  assert.equal(h.messages.filter(m => m.type === 'bridge-status').length, 2);
  assert.equal(h.messages.filter(m => m.type === 'bridge-start').length, 1);
  assert.equal(h.requests.filter(r => r.url === '/kad-helper/import').length, 1);
});

test('retry a failed third lookup without admitting the deferred second row, even on a late receipt', async () => {
  for (const late of [false, true]) {
    const seen = [];
    const queue = await parallelList(3, async row => {
      seen.push(row.caseNumber);
      if (seen.length === 1) return row.task_url = '/tasks/91';
      if (seen.length === 2) return {deferred: true};
      if (seen.length === 3) return {rowError: 'Не удалось получить PDF.'};
      return row.task_url = '/tasks/93';
    });
    await queue.click('start');
    const third = queue.items[2];
    assert.deepEqual(JSON.parse(queue.data.get('sro-kad-queue-v1:7')).deferred, [queue.items[1].requestId]);
    assert.match(queue.control('start').textContent, /Повторить поиск/);
    if (late) third.task_url = '/tasks/93';
    await queue.click('start');
    assert.deepEqual(seen.slice(3), late ? [] : [third.caseNumber]);
    assert.equal(queue.control('start').textContent, 'Вернуться к отложенным');
  }
});

test('lost launch reply reconciles only the original run before transfer', async () => {
  for (const active of [{requestId: RUN}, {requestId: null}, {requestId: RUN, importStarted: true},
    {requestId: '00000000-0000-0000-0000-000000000001'}]) {
    const h = await harness({
      probeReplies: {'bridge-start': [{code: 'helper_state', error: 'temporary'}],
        'bridge-resume': [{requestId: null}, active]},
      importQueue: [{ok: true, json: async () => ({task_url: '/tasks/91'})}],
    });
    await h.submit();
    assert.equal(h.messages.filter(m => m.type === 'bridge-start').length, 1);
    assert.equal(h.requests.filter(r => r.url === '/kad-helper/import').length,
      active.requestId === RUN && !active.importStarted ? 1 : 0);
  }
});
