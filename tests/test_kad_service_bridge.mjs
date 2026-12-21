import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import vm from 'node:vm';

const CASE = 'А99-12345/2099';
const RUN = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
const OTHER_RUN = 'bbbbbbbb-cccc-dddd-eeee-ffffffffffff';
const CARD_ID = '11111111-2222-3333-4444-555555555555';
const DOC_ID = '12345678-1234-1234-1234-123456789012';
const PDF_URL = `https://kad.arbitr.ru/Kad/PdfDocument/${CARD_ID}/${DOC_ID}/decision.pdf`;
const CARD = `https://kad.arbitr.ru/Card/${CARD_ID}`;
const ROOT = new URL('../browser-extension/kad-helper/', import.meta.url);

const PDF_BYTES = new TextEncoder().encode('%PDF-1.7 synthetic pdf bytes');

async function harness({
  captureImpl = async () => new Uint8Array(PDF_BYTES),
  permissionsGranted = true,
  browserAvailable = true,
  userAgent = '',
  navigationFails = false,
  schedule = setTimeout,
} = {}) {
  const stored = new Map();
  const tabs = new Map();
  const tabMessages = [];
  const removedListeners = [];
  const locks = new Map();
  const withLock = (id, action) => {
    const pending = (locks.get(id) || Promise.resolve()).catch(() => {}).then(action);
    locks.set(id, pending);
    pending.finally(() => { if (locks.get(id) === pending) locks.delete(id); }).catch(() => {});
    return pending;
  };
  let nextTab = 100;
  const extensionApi = {
    runtime: {
      id: 'synthetic-extension-id',
      getURL: name => 'chrome-extension://synthetic-extension-id/' + name,
      getManifest() { return {version: '0.3.0'}; },
      ...(browserAvailable ? {getBrowserInfo: async () => ({name: 'Synthetic Firefox'})} : {}),
    },
    permissions: {
      calls: [],
      async contains(value) { this.calls.push(value); return permissionsGranted; },
    },
    storage: { session: {
      async get(key) { return key === null ? Object.fromEntries(stored) : { [key]: stored.get(key) }; },
      async set(values) { for (const [key, value] of Object.entries(values)) stored.set(key, value); },
      async remove(keys) { for (const key of Array.isArray(keys) ? keys : [keys]) stored.delete(key); },
    } },
    tabs: {
      onRemoved: { addListener(fn) { removedListeners.push(fn); } },
      async create(options) {
        const tab = {id: nextTab++, status: 'complete', ...options};
        tabs.set(tab.id, tab);
        return {...tab};
      },
      async update(id, values) {
        if (navigationFails) throw new Error('navigation_failed');
        const tab = tabs.get(id);
        if (!tab) throw new Error('missing_tab');
        Object.assign(tab, values);
        return {...tab};
      },
      async get(id) {
        const tab = tabs.get(id);
        if (!tab) throw new Error('missing_tab');
        return {...tab};
      },
      async sendMessage(id, message) { tabMessages.push({id, message}); return {ok: true}; },
      async remove(id) {
        if (!tabs.has(id)) throw new Error('missing_tab');
        tabs.delete(id);
        for (const listener of removedListeners) await listener(id);
      },
    },
  };
  const sandbox = {
    URL, URLSearchParams, Date, Map, Promise, Error, Number, Array, String,
    RegExp, Object, Uint8Array, TextDecoder, AbortController,
    setTimeout: schedule, clearTimeout, btoa,
    navigator: {userAgent},
    SroKadWithLock: withLock,
    SroKadSearchPause: async claim => claim ? {claimedAt: Date.now()} : null,
    SroKadNativePdf: {capture: captureImpl, ownsDocument: (url, original) => url === original},
  };
  sandbox.chrome = extensionApi;
  const context = vm.createContext(sandbox);
  for (const file of ['protocol.js', 'bridge.js']) {
    const source = await readFile(new URL(file, ROOT), 'utf8');
    vm.runInContext(source, context, {filename: file});
  }
  return {bridge: context.SroKadBridge, extensionApi, stored, tabs, tabMessages, removedListeners, withLock};
}

const serviceSender = (tabId = 1, url = 'http://localhost:8000/') => ({
  tab: {id: tabId, windowId: 7}, url,
});

test('opening checks a redacted tab and leaves a redirected tab alone', async () => {
  const h = await harness();
  let probes = 0;
  h.extensionApi.tabs.get = async id => ({id, status: 'complete'});
  h.extensionApi.runtime.sendMessage = async ({type, tabId}) => {
    assert.equal(type, 'opening-check');
    return {tabId: ++probes === 1 ? tabId + 1 : tabId};
  };
  await started(h);
  assert.equal(probes, 2);
  h.extensionApi.tabs.get = async id => ({id, status: 'loading', pendingUrl: 'https://example.test/'});
  await assert.rejects(started(h, {serviceTab: 2}), /invalid_binding/);
  assert.equal(h.tabs.has(101), true);
  assert.equal(h.stored.has('kad:101'), false);
  assert.equal(h.stored.has('service:2'), false);
});

async function started(h, {serviceTab = 1, serviceUrl = 'http://localhost:8000/'} = {}) {
  h.tabs.set(serviceTab, {id: serviceTab, url: serviceUrl});
  const result = await h.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE}, serviceSender(serviceTab, serviceUrl));
  assert.equal(result.phase, 'searching');
  const binding = h.stored.get(`service:${serviceTab}`);
  assert.ok(binding);
  return binding;
}

function eligibleJob(binding) {
  return {
    requestId: RUN,
    caseNumber: CASE,
    phase: 'documents',
    startedAt: Date.now(),
    bridge: {serviceTab: binding.serviceTab, origin: binding.origin},
    candidateInventoryComplete: false,
    candidates: [{url: PDF_URL, label: 'Synthetic.pdf'}],
    selectedUrl: PDF_URL,
    selectionReason: 'employee_selected_visible_document',
    cardUrl: CARD,
  };
}

test('only the selected PDF retries and the office receives at most one ready result', async () => {
  for (const mode of ['recover', 'persistent', 'takeover', 'cancel', 'blocked', 'late-navigation', 'same-url']) {
    const calls = [], delays = [];
    const h = await harness({
      schedule(fn, ms) {
        delays.push(ms);
        if (mode === 'cancel') h.bridge.cancel(id, RUN, CARD);
        if (mode === 'takeover') h.tabs.get(id).url = 'https://example.test/';
        fn();
      },
      captureImpl: async ({url, canNavigate}) => {
        if (mode === 'same-url' && canNavigate) throw new Error('pdf_retry_cancelled');
        if (mode === 'late-navigation' && canNavigate) h.tabs.get(id).url = 'https://example.test/';
        if (canNavigate && !await canNavigate()) throw new Error('pdf_retry_cancelled');
        calls.push(url);
        if (mode === 'recover' && calls.length === 2) return PDF_BYTES;
        throw Object.assign(new Error('pdf_http'), {gatewayUrl: PDF_URL, httpStatus: 503});
      },
    });
    const binding = await started(h);
    const id = binding.tabId;
    const job = eligibleJob({...binding, serviceTab: 1});
    h.stored.set(`kad:${id}`, job);
    h.tabs.get(id).url = PDF_URL;
    h.extensionApi.tabs.sendMessage = async (target, message) => {
      assert.equal(target, id);
      assert.equal(message.url, PDF_URL);
      return {retry: mode !== 'blocked'};
    };
    const acquiring = h.bridge.acquire(job, id);
    if (mode === 'recover') {
      const ready = await acquiring;
      assert.equal(ready.phase, 'ready');
      assert.equal(ready.requestId, RUN);
      assert.equal(ready.selectedUrl, PDF_URL);
    } else await assert.rejects(acquiring, /pdf_http|acquisition_cancelled/);
    assert.deepEqual(delays, mode === 'persistent' ? [2000, 6000] : [2000]);
    assert.deepEqual(calls, Array(mode === 'recover' ? 2 : mode === 'persistent' ? 3 : 1).fill(PDF_URL));
    await h.bridge.receive({type: 'bridge-finish', requestId: RUN}, serviceSender());
    assert.ok(h.tabs.has(id), 'no acknowledged task, including on a successful capture');
  }
});

test('office inspection keeps separate provenance and never offers a racing document click', async () => {
  const h = await harness({captureImpl: async () => new Uint8Array(PDF_BYTES)});
  const owner = serviceSender();
  h.tabs.set(1, {id: 1, url: owner.url});
  const receive = (type, options = {}) => h.bridge.receive({type, requestId: RUN, employee: '7', ...options}, owner);
  await receive('bridge-start', {caseNumber: CASE, inspectSingle: true});
  const binding = h.stored.get('service:1');
  const key = 'kad:' + binding.tabId;
  assert.equal(h.stored.get(key).inspectSingle, true);
  const job = {...eligibleJob({...binding, serviceTab: 1}), inspectSingle: true, selectionReason: 'office_pdf_inspection'};
  h.stored.set(key, {...job, selectedUrl: undefined});
  assert.equal((await receive('bridge-status')).phase, 'acquiring');
  await assert.rejects(receive('bridge-select', {url: PDF_URL}), /invalid_selection/);
  await assert.rejects(h.bridge.acquire({...job, actDate: '2099-02-10'}, binding.tabId), /invalid_acquisition/);
  await assert.rejects(h.bridge.acquire({...job, candidates: [...job.candidates, job.candidates[0]]}, binding.tabId), /invalid_acquisition/);
  h.stored.set(key, await h.bridge.acquire(job, binding.tabId));
  const result = await receive('bridge-status');
  assert.equal(result.source.selectionReason, 'office_pdf_inspection');
  assert.equal(result.source.candidateInventoryComplete, false);
});

test('service URL accepts exact origins and only the intended task and capability routes', async () => {
  const h = await harness();
  for (const url of [
    'http://localhost:8000/',
    'http://127.0.0.1:8000/',
    'http://localhost:8000/debtors/intake',
    'http://localhost:8000/debtors/intake?registry=persons#kad-search',
  ]) {
    const result = await h.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE}, serviceSender(1, url));
    assert.equal(result.phase, 'searching');
    const binding = h.stored.get('service:1');
    assert.equal(binding.origin, new URL(url).origin);
    await h.bridge.receive({type: 'bridge-finish', requestId: RUN}, serviceSender(1, url));
  }
  for (const url of [
    'http://localhost/',
    'http://localhost:8001/',
    'http://127.0.0.1:8000/other',
    'http://localhost:8000/kad-helper',
    'http://localhost:8000/#kad-search',
    'http://localhost:8000/debtors/intake#arbitrary',
    'http://localhost:8000/debtors/intake#kad-search%20',
    'https://localhost:8000/',
    'http://localhost.evil.test:8000/',
    'http://user@localhost:8000/',
  ]) {
    await assert.rejects(
      h.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE}, serviceSender(9, url)),
      /invalid_service/,
      url,
    );
  }
  const before = h.stored.size;
  const capabilities = await h.bridge.receive(
    {type: 'bridge-capabilities'}, serviceSender(11, 'http://localhost:8000/kad-helper'),
  );
  assert.equal(capabilities.protocol, 1);
  assert.equal(capabilities.version, '0.3.0');
  assert.equal(capabilities.pdfPermissionReady, true);
  assert.equal(h.stored.size, before, 'capability checks do not create a run binding');
  await assert.rejects(
    h.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE}, serviceSender(12, 'http://localhost:8000/kad-helper')),
    /invalid_service/,
  );
});

test('bridge start requires native browser support and the complete capture permission set', async t => {
  await t.test('missing Firefox browser API', async () => {
    const h = await harness({browserAvailable: false});
    await assert.rejects(
      h.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE}, serviceSender()),
      /native_pdf_unavailable/,
    );
    assert.equal(h.extensionApi.permissions.calls.length, 0);
    assert.equal(h.tabs.size, 0);
    assert.equal(h.stored.size, 0);
  });
  await t.test('permission denied', async () => {
    const h = await harness({permissionsGranted: false});
    await assert.rejects(
      h.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE}, serviceSender()),
      /native_pdf_permission/,
    );
    assert.equal(JSON.stringify(h.extensionApi.permissions.calls), JSON.stringify([
      {permissions: ['webRequest', 'webRequestBlocking', 'webRequestFilterResponse']},
    ]));
    assert.equal(h.tabs.size, 0);
    assert.equal(h.stored.size, 0);
  });
  await t.test('chromium debugger permission', async () => {
    const denied = await harness({
      browserAvailable: false,
      permissionsGranted: false,
      userAgent: 'Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36',
    });
    await assert.rejects(
      denied.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE}, serviceSender()),
      /native_pdf_permission/,
    );
    assert.equal(JSON.stringify(denied.extensionApi.permissions.calls), JSON.stringify([{permissions: ['debugger']}]));
    assert.equal(denied.tabs.size, 0);
    const allowed = await harness({
      browserAvailable: false,
      userAgent: 'Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0',
    });
    assert.equal((await started(allowed)).requestId, RUN);
    assert.equal(JSON.stringify(allowed.extensionApi.permissions.calls), JSON.stringify([{permissions: ['debugger']}]));
  });
});

test('start creates an inactive KAD tab and binds isolated state to the originating service tab', async () => {
  const h = await harness();
  const first = await started(h, {serviceTab: 1});
  const second = await started(h, {serviceTab: 2, serviceUrl: 'http://127.0.0.1:8000/'});
  assert.notEqual(first.tabId, second.tabId);
  assert.equal(h.tabs.get(first.tabId).active, false);
  assert.equal(h.tabs.get(second.tabId).active, false);
  assert.equal(h.tabs.get(first.tabId).url, `https://kad.arbitr.ru/#sro_robot=1&case=${encodeURIComponent(CASE)}&run=${RUN}`);
  assert.equal(h.stored.get(`kad:${first.tabId}`).bridge.serviceTab, 1);
  assert.equal(h.stored.get(`kad:${second.tabId}`).bridge.serviceTab, 2);
  assert.equal((await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender(1))).phase, 'prepared');
  assert.equal((await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender(2, 'http://127.0.0.1:8000/'))).phase, 'prepared');
  await assert.rejects(
    h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender(1, 'http://127.0.0.1:8000/')),
    /invalid_binding/,
  );
  await assert.rejects(
    h.bridge.receive({type: 'bridge-start', requestId: OTHER_RUN, caseNumber: CASE}, serviceSender(1)),
    /service_busy/,
  );
});

test('status names a gateway reload while that reload is still in progress', async () => {
  const h = await harness();
  const binding = await started(h);
  const jobKey = `kad:${binding.tabId}`;
  const job = h.stored.get(jobKey);
  h.stored.set(jobKey, {...job, phase: 'searching', gatewayResume: true});
  const recovering = await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender());
  assert.equal(recovering.phase, 'searching');
  assert.equal(recovering.notice, 'КАД временно недоступен. Обновляю страницу…');
  h.stored.set(jobKey, {...job, phase: 'searching', gatewayResume: false});
  const resumed = await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender());
  assert.equal(resumed.phase, 'searching');
  assert.equal(resumed.notice, undefined);
});

test('status reports the current KAD phase and returns only the ready job source and buffered bytes', async () => {
  const h = await harness();
  const binding = await started(h);
  const jobKey = `kad:${binding.tabId}`;
  const job = {...eligibleJob({...binding, serviceTab: 1}), phase: 'card', reason: undefined};
  h.stored.set(jobKey, job);
  assert.equal((await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender())).phase, 'card');
  job.phase = 'stopped';
  job.reason = 'synthetic stop';
  h.stored.set(jobKey, job);
  const stopped = await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender());
  assert.equal(stopped.phase, 'stopped');
  assert.equal(stopped.reason, 'synthetic stop');

  h.stored.set(jobKey, {...job, phase: 'ready'});
  assert.equal((await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender())).phase, 'stopped', 'ready without in-memory bytes stops');
});

test('only a stopped untransferred act offers a manual recovery link', async () => {
  const h = await harness();
  const binding = await started(h);
  const jobKey = `kad:${binding.tabId}`;
  const job = {...eligibleJob({...binding, serviceTab: 1}), phase: 'stopped', pdfFailed: true, flowControl: 'row'};
  const status = () => h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender());
  h.stored.set(jobKey, job);
  const {recovery, body} = await status();
  assert.equal(recovery.cardUrl, CARD);
  assert.equal(recovery.selectedUrl, PDF_URL);
  assert.equal(recovery.label, 'Synthetic.pdf');
  assert.equal(body, undefined);

  h.stored.set(jobKey, {...job, flowControl: 'stop'});
  assert.equal((await status()).recovery, undefined);
  h.stored.set(jobKey, job);
  h.stored.set('service:1', {...binding, importStarted: true});
  assert.equal((await status()).recovery, undefined);
});

test('service can request an employee-selected visible candidate and status reports the candidate inventory', async () => {
  const h = await harness();
  const binding = await started(h);
  const inventory = [
    {url: PDF_URL, label: 'Synthetic decision', actDate: '2024-02-29'},
    {url: PDF_URL.replace('decision.pdf', 'other.pdf'), label: 'Synthetic definition', actDate: '2024-03-01'},
  ];
  const job = {...eligibleJob({...binding, serviceTab: 1}), phase: 'documents', selectedUrl: null,
    selectionReason: null, candidates: inventory, actDate: null};
  h.stored.set(`kad:${binding.tabId}`, job);
  const status = await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender());
  assert.equal(status.phase, 'documents');
  assert.equal(status.caseNumber, CASE);
  assert.equal(JSON.stringify(status.candidates), JSON.stringify(inventory));
  const selection = await h.bridge.receive({type: 'bridge-select', requestId: RUN, url: inventory[1].url}, serviceSender());
  assert.equal(selection.phase, 'acquiring');
  assert.equal(h.tabMessages.length, 1);
  assert.equal(h.tabMessages[0].id, binding.tabId);
  assert.equal(JSON.stringify(h.tabMessages[0].message), JSON.stringify({type: 'service-select', requestId: RUN, url: inventory[1].url}));
});

test('service selection rejects candidates outside a requested act date', async () => {
  const h = await harness();
  const binding = await started(h);
  const inventory = [
    {url: PDF_URL, label: 'Synthetic target act', actDate: '2024-02-29'},
    {url: PDF_URL.replace('decision.pdf', 'other.pdf'), label: 'Synthetic other act', actDate: '2024-03-01'},
  ];
  h.stored.set(`kad:${binding.tabId}`, {...eligibleJob({...binding, serviceTab: 1}),
    phase: 'documents', actDate: '2024-02-29', candidates: inventory});
  await assert.rejects(h.bridge.receive({type: 'bridge-select', requestId: RUN, url: inventory[1].url}, serviceSender()), /invalid_selection/);
  assert.equal(h.tabMessages.length, 0);
});

test('native capture receives the bound tab and selected URL; validated bytes and metadata reach ready', async () => {
  let captureArgs;
  const h = await harness({captureImpl: async args => { captureArgs = args; return new Uint8Array(PDF_BYTES); }});
  const binding = await started(h);
  const candidateInventory = [
    {url: PDF_URL, label: 'Synthetic selected act', actDate: '2024-02-29'},
    {url: PDF_URL.replace('decision.pdf', 'other.pdf'), label: 'Synthetic other event', actDate: '2024-03-01'},
  ];
  const job = {...eligibleJob({...binding, serviceTab: 1}), actDate: '2024-02-29',
    candidates: candidateInventory, selectionReason: 'employee_selected_visible_document'};
  h.stored.set(`kad:${binding.tabId}`, job);
  const ready = await h.bridge.acquire(job, binding.tabId);
  assert.equal(ready.phase, 'ready');
  assert.equal(captureArgs.tabId, binding.tabId);
  assert.equal(captureArgs.url, PDF_URL);
  assert.equal(captureArgs.signal instanceof AbortSignal, true);
  h.stored.set(`kad:${binding.tabId}`, ready);
  const status = await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender());
  assert.equal(status.phase, 'ready');
  assert.equal(status.source.requestId, RUN);
  assert.equal(status.source.caseNumber, CASE);
  assert.equal(status.source.cardUrl, CARD);
  assert.equal(status.source.selectedUrl, PDF_URL);
  assert.equal(status.source.actDate, '2024-02-29');
  assert.equal(status.source.selectionReason, 'employee_selected_visible_document');
  assert.deepEqual(status.source.candidates, candidateInventory);
  assert.equal(Buffer.from(status.body, 'base64').subarray(0, 5).toString(), '%PDF-');
});

test('bridge validates native capture bytes for size and PDF magic', async t => {
  const hugeBytes = new Uint8Array(25 * 1024 * 1024 + 1);
  hugeBytes.set(new TextEncoder().encode('%PDF-'));
  const cases = [
    ['oversized capture', () => hugeBytes, /pdf_too_large/],
    ['non-PDF magic', () => new TextEncoder().encode('synthetic non-pdf bytes'), /not_pdf/],
  ];
  for (const [name, makeBytes, error] of cases) {
    await t.test(name, async () => {
      const h = await harness({captureImpl: async () => makeBytes()});
      const binding = await started(h);
      const job = eligibleJob({...binding, serviceTab: 1});
      h.stored.set(`kad:${binding.tabId}`, job);
      await assert.rejects(h.bridge.acquire(job, binding.tabId), error);
      assert.equal(h.stored.get(`kad:${binding.tabId}`).phase, 'documents', 'failed acquisition does not persist ready state');
    });
  }
});

test('acquisition requires service tab to remain on its bound origin', async () => {
  let captureCalled = false;
  const h = await harness({captureImpl: async () => { captureCalled = true; return new Uint8Array(PDF_BYTES); }});
  const binding = await started(h);
  const job = eligibleJob({...binding, serviceTab: 1});
  await h.extensionApi.tabs.update(1, {url: 'http://127.0.0.1:8000/'});
  await assert.rejects(h.bridge.acquire(job, binding.tabId), /service_left/);
  assert.equal(captureCalled, false);
});

test('finish clears only its service binding, buffered body, and own KAD tab', async () => {
  const h = await harness({captureImpl: async () => new Uint8Array(PDF_BYTES)});
  const binding = await started(h);
  const second = await started(h, {serviceTab: 2, serviceUrl: 'http://127.0.0.1:8000/'});
  assert.equal(h.tabs.get(binding.tabId).windowId, serviceSender().tab.windowId);
  assert.equal(h.tabs.get(binding.tabId).active, false);
  h.stored.set(`kad:${binding.tabId}`, eligibleJob({...binding, serviceTab: 1}));
  const ready = await h.bridge.acquire(h.stored.get(`kad:${binding.tabId}`), binding.tabId);
  h.stored.set(`kad:${binding.tabId}`, ready);
  assert.equal((await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender())).phase, 'ready');

  h.tabs.get(binding.tabId).url = PDF_URL;
  await h.bridge.receive({type: 'bridge-importing', requestId: RUN}, serviceSender());
  assert.equal((await h.bridge.receive({type: 'bridge-finish', requestId: RUN, taskUrl: '/tasks/91'}, serviceSender())).ok, true);
  assert.equal(h.stored.has('service:1'), false);
  assert.equal(h.stored.has(`kad:${binding.tabId}`), false);
  assert.equal(h.tabs.has(binding.tabId), false);
  assert.equal(h.stored.has('service:2'), true);
  assert.equal(h.tabs.has(second.tabId), true);
  await assert.rejects(h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender()), /invalid_binding/);
});

test('a failed navigation removes the temporary tab and its run binding', async () => {
  const h = await harness({navigationFails: true});
  await assert.rejects(
    h.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE}, serviceSender()),
    /navigation_failed/,
  );
  assert.equal(h.tabs.size, 0);
  assert.equal(h.stored.size, 0);
});

test('service origin change invalidates status binding and an owner tab close removes its paired KAD tab', async () => {
  const h = await harness();
  const binding = await started(h);
  await assert.rejects(
    h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender(1, 'http://127.0.0.1:8000/')),
    /invalid_binding/,
  );
  for (const listener of h.removedListeners) await listener(1);
  assert.equal(h.stored.has('service:1'), false);
  assert.equal(h.stored.has(`kad:${binding.tabId}`), false);
  assert.equal(h.tabs.has(binding.tabId), false);
});

test('closing the owned KAD tab leaves a terminal service status and blocks import admission', async () => {
  const h = await harness();
  const binding = await started(h);
  const second = await started(h, {serviceTab: 2, serviceUrl: 'http://127.0.0.1:8000/'});
  h.stored.set(`kad:${binding.tabId}`, {...eligibleJob({...binding, serviceTab: 1}), phase: 'ready'});

  await h.extensionApi.tabs.remove(binding.tabId);

  assert.ok(h.tabs.has(1), 'the service tab remains available to report the failure');
  assert.equal(h.stored.has(`kad:${binding.tabId}`), false, 'the closed KAD job is discarded');
  assert.equal(h.stored.get('service:1').terminalReason,
    'Вкладка КАД закрыта. Передача документа не выполнена; запустите новый поиск.');
  assert.equal(h.stored.get('service:2').tabId, second.tabId, 'another service run remains isolated');
  assert.equal((await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender())).phase, 'stopped');
  await assert.rejects(
    h.bridge.receive({type: 'bridge-importing', requestId: RUN}, serviceSender()),
    /run_stopped/,
  );
  assert.equal(h.stored.get('service:1').importStarted, undefined, 'no local import was admitted');
});

test('bridge-resume returns only the binding belonging to the requesting service tab', async () => {
  const h = await harness({captureImpl: async () => new Uint8Array(PDF_BYTES)});
  const first = await started(h, {serviceTab: 1});
  const second = await started(h, {serviceTab: 2, serviceUrl: 'http://127.0.0.1:8000/'});
  await assert.rejects(
    h.bridge.receive({type: 'bridge-importing', requestId: RUN}, serviceSender(1)),
    /pdf_not_ready/,
  );
  const ready = await h.bridge.acquire(eligibleJob({...first, serviceTab: 1}), first.tabId);
  h.stored.set(`kad:${first.tabId}`, ready);
  assert.equal((await h.bridge.receive({type: 'bridge-importing', requestId: RUN}, serviceSender(1))).ok, true);
  const firstResume = await h.bridge.receive({type: 'bridge-resume'}, serviceSender(1));
  assert.equal(firstResume.requestId, RUN);
  assert.equal(firstResume.importStarted, true);
  const secondResume = await h.bridge.receive({type: 'bridge-resume'}, serviceSender(2, 'http://127.0.0.1:8000/'));
  assert.equal(secondResume.requestId, RUN);
  assert.equal(secondResume.importStarted, false);
  assert.equal((await h.bridge.receive({type: 'bridge-resume'}, serviceSender(3))).requestId, null);
  assert.notEqual(first.tabId, second.tabId);
});

test('a change of employee in the same service tab preserves the original binding', async () => {
  const h = await harness();
  const sender = serviceSender();
  await h.bridge.receive({type: 'bridge-start', requestId: RUN, caseNumber: CASE, employee: '17'}, sender);
  const binding = h.stored.get('service:1');
  for (const type of ['bridge-resume', 'bridge-status', 'bridge-finish']) {
    await assert.rejects(h.bridge.receive({type, requestId: RUN, employee: '18'}, sender), /service_employee_changed/);
  }
  assert.equal(h.stored.get('service:1'), binding);
  assert.equal((await h.bridge.receive({type: 'bridge-resume', employee: '17'}, sender)).requestId, RUN);
});

for (const finishMode of ['bridge-finish', 'service-tab removal']) {
  test(`in-flight native capture publishes no ready bytes after ${finishMode}`, async () => {
    let releaseCapture;
    let startedCapture;
    const captureStarted = new Promise(resolve => { startedCapture = resolve; });
    const pendingCapture = new Promise(resolve => { releaseCapture = resolve; });
    const h = await harness({captureImpl: ({signal}) => {
      startedCapture(signal);
      return pendingCapture;
    }});
    const binding = await started(h);
    const job = eligibleJob({...binding, serviceTab: 1});
    h.stored.set(`kad:${binding.tabId}`, job);
    const acquiring = h.withLock(binding.tabId, () => h.bridge.acquire(job, binding.tabId));
    const signal = await captureStarted;

    let cleanup;
    if (finishMode === 'bridge-finish') {
      cleanup = h.bridge.receive({type: 'bridge-finish', requestId: RUN}, serviceSender());
    } else {
      cleanup = h.extensionApi.tabs.remove(1);
    }
    if (!signal.aborted) await new Promise(resolve => signal.addEventListener('abort', resolve, {once: true}));
    assert.equal(signal.aborted, true, 'cleanup aborts the outstanding native capture before waiting for the KAD lock');
    releaseCapture(new Uint8Array(PDF_BYTES));
    await assert.rejects(acquiring, /acquisition_cancelled/);
    await cleanup;
    assert.equal(h.stored.has('service:1'), false);
    assert.equal(h.stored.has(`kad:${binding.tabId}`), false);
    assert.equal(h.tabs.has(binding.tabId), true);
    if (finishMode === 'bridge-finish') {
      await assert.rejects(h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender()), /invalid_binding/);
    } else {
      assert.equal((await h.bridge.receive({type: 'bridge-resume'}, serviceSender())).requestId, null);
    }
  });
}


test('failed run cleanup closes its KAD tab even if an older page asks to keep it', async () => {
  const h = await harness();
  const binding = await started(h);
  await h.bridge.receive({type: 'bridge-finish', requestId: RUN, keepTab: true}, serviceSender());
  assert.equal(h.tabs.has(binding.tabId), false);
  assert.equal(h.stored.has('service:1'), false);
  assert.equal(h.stored.has(`kad:${binding.tabId}`), false);
});

test('acquisition rejects when its service binding changes while native capture is in flight', async () => {
  let releaseCapture;
  let startedCapture;
  const captureStarted = new Promise(resolve => { startedCapture = resolve; });
  const pendingCapture = new Promise(resolve => { releaseCapture = resolve; });
  const h = await harness({captureImpl: ({signal}) => {
    startedCapture(signal);
    return pendingCapture;
  }});
  const binding = await started(h);
  const job = eligibleJob({...binding, serviceTab: 1});
  h.stored.set(`kad:${binding.tabId}`, job);
  const acquiring = h.bridge.acquire(job, binding.tabId);
  const signal = await captureStarted;
  h.stored.set('service:1', {...binding, requestId: OTHER_RUN});
  releaseCapture(new Uint8Array(PDF_BYTES));
  await assert.rejects(acquiring, /acquisition_cancelled/);
  assert.equal(signal.aborted, false);
  assert.equal(h.stored.get(`kad:${binding.tabId}`).phase, 'documents');
  await assert.rejects(h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender()), /invalid_binding/);
});

test('only an acknowledged Office task may close the selected PDF, never another page', async () => {
  for (const mode of ['capture-error', 'lost-confirmation', 'wrong-url', 'other-tab', 'owner-closed', 'pending-navigation', 'no-post']) {
    const h = await harness();
    const binding = await started(h);
    const id = binding.tabId;
    const job = eligibleJob({...binding, serviceTab: 1});
    h.tabs.get(id).url = PDF_URL;
    h.stored.set('kad:' + id, mode === 'capture-error' ? {...job, phase: 'stopped', pdfFailed: true}
      : await h.bridge.acquire(job, id));
    if (!['capture-error', 'no-post'].includes(mode))
      await h.bridge.receive({type: 'bridge-importing', requestId: RUN}, serviceSender());
    if (mode === 'other-tab') h.tabs.get(id).url = 'https://example.test/';
    if (mode === 'pending-navigation') h.tabs.get(id).pendingUrl = 'https://example.test/';
    if (mode === 'owner-closed') await h.extensionApi.tabs.remove(1);
    else await h.bridge.receive({type: 'bridge-finish', requestId: RUN,
      taskUrl: mode === 'wrong-url' ? '/login' : mode === 'lost-confirmation' ? undefined : '/tasks/91'}, serviceSender());
    assert.equal(h.tabs.has(id), true, mode);
    assert.equal(h.stored.size, 0);
  }
});

test('late selection grants a fresh bounded PDF window', async () => {
  const h = await harness();
  const binding = await started(h);
  const job = eligibleJob({...binding, serviceTab: 1});
  job.startedAt -= 310000;
  job.selectedAt = Date.now() - 15000;
  h.stored.set('kad:' + binding.tabId, job);
  const status = () => h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender());
  assert.equal((await status()).phase, 'acquiring');
  job.selectedAt -= 310000;
  assert.equal((await status()).phase, 'stopped');
});

test('three independent KAD tabs reject crossed selections and clean up only their own receipts', async () => {
  const h = await harness({captureImpl: async () => PDF_BYTES});
  const owner = serviceSender(8);
  const runs = [0, 1, 2].map(lane => ({lane, employee: '7', caseNumber: CASE,
    requestId: String(lane) + RUN.slice(1)}));
  const send = (lane, type, extra = {}) => h.bridge.receive({...runs[lane], type, ...extra}, owner);
  await send(0, 'bridge-start');
  await assert.rejects(send(1, 'bridge-start', {requestId: runs[0].requestId}), /invalid_binding/);
  await send(1, 'bridge-start');
  await send(2, 'bridge-start');
  await assert.rejects(send(0, 'bridge-start', {lane: 3}), /invalid_binding/);
  await assert.rejects(send(2, 'bridge-select', {requestId: runs[0].requestId, url: PDF_URL}), /invalid_binding/);
  for (const lane of [2, 0, 1]) {
    const id = 100 + lane;
    const job = {...eligibleJob({serviceTab: 8, origin: 'http://localhost:8000'}),
      ...h.stored.get('kad:' + id), phase: 'documents'};
    h.tabs.set(8, owner);
    h.tabs.get(id).url = PDF_URL;
    h.stored.set('kad:' + id, await h.bridge.acquire(job, id));
    assert.equal((await send(lane, 'bridge-status')).source.requestId, runs[lane].requestId);
  }
  await send(1, 'bridge-importing');
  await send(1, 'bridge-finish', {taskUrl: '/tasks/91'});
  assert.equal(h.tabs.has(101), false);
  assert.equal((await send(2, 'bridge-status')).phase, 'ready');
  assert.equal((await send(0, 'bridge-status')).phase, 'ready');
  await h.extensionApi.tabs.remove(8);
  assert.equal(h.tabs.has(102), true);
  assert.equal(h.tabs.has(100), true);
  assert.equal(h.stored.size, 0);
});

test('lost selection reply resumes only an already acquiring matching PDF', async () => {
  for (const acquired of [false, true]) {
    const h = await harness();
    const binding = await started(h);
    const job = eligibleJob({...binding, serviceTab: 1});
    const key = 'kad:' + binding.tabId;
    h.stored.set(key, {...job, selectedUrl: undefined});
    let commands = 0;
    h.extensionApi.tabs.sendMessage = async () => {
      commands++;
      if (acquired) h.stored.set(key, await h.bridge.acquire(job, binding.tabId));
      throw new Error('reply channel closed');
    };
    const select = h.bridge.receive({type: 'bridge-select', requestId: RUN, url: PDF_URL}, serviceSender());
    if (acquired) {
      assert.equal((await select).phase, 'acquiring');
      const status = await h.bridge.receive({type: 'bridge-status', requestId: RUN}, serviceSender());
      assert.equal(status.source.selectedUrl, PDF_URL);
    } else await assert.rejects(select, /invalid_selection/);
    assert.equal(commands, 1);
  }
});

test('a slow local opening tab is verified before a single navigation', async () => {
  const h = await harness({schedule: fn => fn()});
  const get = h.extensionApi.tabs.get;
  let reads = 0;
  h.extensionApi.tabs.get = async id => ({
    ...await get(id), status: ++reads > 45 ? 'complete' : 'loading',
  });
  await started(h);
  assert.equal(reads, 46);
});
