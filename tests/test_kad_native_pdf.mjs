import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import vm from 'node:vm';

const ROOT = new URL('../browser-extension/kad-helper/', import.meta.url);
const CARD_ID = '11111111-2222-3333-4444-555555555555';
const DOC_ID = '12345678-1234-1234-1234-123456789012';
const PDF_URL = `https://kad.arbitr.ru/Kad/PdfDocument/${CARD_ID}/${DOC_ID}/act.pdf`;
const PDF_REDIRECT = `https://kad.arbitr.ru/Document/Pdf/${CARD_ID}/${DOC_ID}/act.pdf?isAddStamp=True`;
const OTHER_URL = `https://other.example/Kad/PdfDocument/${CARD_ID}/${DOC_ID}/act.pdf`;
const bytes = new TextEncoder().encode('%PDF-1.7 synthetic body');
function syntheticPdf({stream = false, catalogOffset = false} = {}) {
  let pdf = '%PDF-1.7\n';
  const offsets = [];
  for (const object of ['/Type /Catalog /Pages 2 0 R', '/Type /Pages /Count 1 /Kids [3 0 R]',
    '/Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Resources << >>']) {
    offsets.push(pdf.length);
    pdf += offsets.length + ' 0 obj\n<< ' + object + ' >>\nendobj\n';
  }
  const xref = pdf.length;
  if (stream) {
    pdf += '4 0 obj\n<< /Type/XRef /Size 5 /Root 1 0 R /W [1 2 2] /Length 25 >>\nstream\n';
    pdf += String.fromCharCode(0, 0, 0, 255, 255);
    for (const n of [...offsets, xref]) pdf += String.fromCharCode(1, n >> 8, n & 255, 0, 0);
    return Uint8Array.from(pdf + '\nendstream\nendobj\nstartxref\n' + (catalogOffset ? offsets[0] : xref) +
      '\n%%EOF\n', char => char.charCodeAt(0));
  }
  pdf += 'xref\n0 4\n0000000000 65535 f \n';
  for (const offset of offsets) pdf += String(offset).padStart(10, '0') + ' 00000 n \n';
  return new TextEncoder().encode(pdf + 'trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n' +
    (catalogOffset ? offsets[0] : xref) + '\n%%EOF\n');
}

function event() {
  const listeners = new Set();
  return {
    addListener(fn, ...args) { listeners.add(fn); this.lastOptions = args; },
    removeListener(fn) { listeners.delete(fn); },
    fire(details) { for (const fn of [...listeners]) fn(details); },
    get size() { return listeners.size; },
    lastOptions: null,
  };
}

async function harness({available = true, updateFails = false, filterFails = false} = {}) {
  const before = event();
  const headers = event();
  const redirects = event();
  const errors = event();
  const filters = new Map();
  const updates = [];
  const timers = new Map();
  let nextTimer = 1;
  const webRequest = {
    onBeforeRequest: before, onHeadersReceived: headers,
    onBeforeRedirect: redirects, onErrorOccurred: errors,
    ...(available ? {filterResponseData(id) {
      if (filterFails) throw new Error('filter_failed');
      const writes = [];
      const f = {writes, started: false, disconnected: false, closed: false,
        write(chunk) { writes.push(new Uint8Array(chunk)); },
        disconnect() { if (!this.started) throw new Error('not_started'); this.disconnected = true; },
        close() { this.closed = true; }};
      const list = filters.get(id) || [];
      list.push(f);
      filters.set(id, list);
      return f;
    }} : {}),
  };
  const api = {webRequest, tabs: {async update(id, options) {
    updates.push({id, ...options});
    if (updateFails) throw new Error('navigation_failed');
  }}};
  const sandbox = {
    TextDecoder, URL, Uint8Array, Number, String, Error, Promise, Math, Object, Array,
    setTimeout(fn, delay) { const id = nextTimer++; timers.set(id, {fn, delay}); return id; },
    clearTimeout(id) { timers.delete(id); },
  };
  sandbox.browser = api;
  const context = vm.createContext(sandbox);
  vm.runInContext(await readFile(new URL('protocol.js', ROOT), 'utf8'), context, {filename: 'protocol.js'});
  vm.runInContext(await readFile(new URL('native-pdf.js', ROOT), 'utf8'), context, {filename: 'native-pdf.js'});
  return {capture: context.SroKadNativePdf.capture, before, headers, redirects, errors, filters, updates, timers};
}

function details(overrides = {}) {
  return {tabId: 7, type: 'main_frame', frameId: 0, method: 'GET', requestId: 'r1', url: PDF_URL,
    statusCode: 200, responseHeaders: [{name: 'Content-Type', value: 'application/pdf'}], ...overrides};
}

function begin(h, overrides = {}) { h.before.fire(details(overrides)); }

function stream(h, requestId = 'r1', parts = [bytes], {stop = true} = {}) {
  const list = h.filters.get(requestId);
  const filter = list?.[list.length - 1];
  assert.ok(filter, `filter exists for ${requestId}`);
  filter.started = true;
  filter.onstart();
  for (const part of parts) filter.ondata({data: part.buffer.slice(part.byteOffset, part.byteOffset + part.byteLength)});
  if (stop) filter.onstop();
  return filter;
}

function beginFinalResponse(h) {
  begin(h);
  h.headers.fire(details({statusCode: 302}));
  const redirectFilter = h.filters.get('r1')[0];
  redirectFilter.started = true;
  redirectFilter.onstart();
  redirectFilter.onstop();
  h.redirects.fire(details({statusCode: 302, redirectUrl: PDF_REDIRECT}));
  begin(h, {url: PDF_REDIRECT});
}

function beginHtmlHandoff(h) {
  beginFinalResponse(h);
  h.headers.fire(details({url: PDF_REDIRECT,
    responseHeaders: [{name: 'Content-Type', value: 'text/html; charset=utf-8'}]}));
  return h.filters.get('r1').at(-1);
}

function beginPost(h, requestId = 'post-1', overrides = {}) {
  begin(h, {url: PDF_REDIRECT, method: 'POST', requestId});
  h.headers.fire(details({url: PDF_REDIRECT, method: 'POST', requestId,
    responseHeaders: [{name: 'Content-Type', value: 'application/pdf'}], ...overrides}));
}

test('captures a direct PDF GET and forwards original chunks unchanged', async () => {
  const h = await harness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  assert.equal(JSON.stringify(h.before.lastOptions[0]), JSON.stringify({urls: ['https://kad.arbitr.ru/*'], types: ['main_frame'], tabId: 7}));
  begin(h);
  h.headers.fire(details());
  const filter = stream(h, 'r1', [bytes.subarray(0, 3), bytes.subarray(3)]);
  assert.deepEqual([...await pending], [...bytes]);
  assert.deepEqual(filter.writes.flatMap(chunk => [...chunk]), [...bytes]);
  assert.equal(filter.closed, true);
  assert.equal(h.before.size + h.headers.size + h.redirects.size + h.errors.size, 0);
});

test('follows only the selected document redirect and passes the final PDF through', async () => {
  const h = await harness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  beginFinalResponse(h);
  h.headers.fire(details({url: PDF_REDIRECT}));
  const filter = stream(h);
  assert.deepEqual([...await pending], [...bytes]);
  assert.deepEqual(filter.writes.flatMap(chunk => [...chunk]), [...bytes]);

  for (const redirectUrl of [
    'https://evil.example/Document/Pdf/file.pdf?isAddStamp=True',
    PDF_REDIRECT.replace('?isAddStamp=True', '?other=true'),
    PDF_REDIRECT.replace('/Document/Pdf/', '/other/'),
  ]) {
    const bad = await harness();
    const result = bad.capture({tabId: 7, url: PDF_URL});
    begin(bad);
    bad.headers.fire(details({statusCode: 302}));
    const redirectFilter = bad.filters.get('r1')[0];
    redirectFilter.started = true; redirectFilter.onstart(); redirectFilter.onstop();
    bad.redirects.fire(details({statusCode: 302, redirectUrl}));
    await assert.rejects(result, /pdf_redirect/);
    assert.equal(redirectFilter.disconnected, true);
  }
});

test('passively accepts exact browser POST before GET stream stop, and waits for both streams', async () => {
  const h = await harness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  let didResolve = false;
  pending.then(() => { didResolve = true; }, () => {});
  const getFilter = beginHtmlHandoff(h);
  assert.ok(getFilter);
  const html = new TextEncoder().encode('<html><body>ordinary handoff shell</body></html>');
  const getStarted = stream(h, 'r1', [html.subarray(0, 12), html.subarray(12)], {stop: false});
  beginPost(h, 'browser-post');
  const postFilter = stream(h, 'browser-post', [bytes.subarray(0, 4), bytes.subarray(4)]);
  assert.equal(postFilter.closed, true, 'terminal PDF POST filter closes while awaiting GET terminal');
  await Promise.resolve();
  assert.equal(didResolve, false, 'POST completion alone cannot resolve while GET is not terminal');
  getStarted.onstop();
  assert.deepEqual([...await pending], [...bytes]);
  assert.deepEqual(getStarted.writes.flatMap(chunk => [...chunk]), [...html]);
  assert.deepEqual(postFilter.writes.flatMap(chunk => [...chunk]), [...bytes]);
  assert.equal(getStarted.closed, true);
  assert.equal(postFilter.closed, true);
});

test('accepts POST after a normally completed HTML GET without parsing or inspecting form contents', async () => {
  const h = await harness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  const getFilter = beginHtmlHandoff(h);
  const html = new TextEncoder().encode('<form><input value="SYNTHETIC-SECRET"></form>');
  stream(h, 'r1', [html]);
  assert.equal(getFilter.closed, true, 'terminal handoff GET filter is closed before awaiting POST');
  beginPost(h, 'post-after-stop');
  stream(h, 'post-after-stop');
  assert.deepEqual([...await pending], [...bytes]);
  assert.deepEqual(getFilter.writes.flatMap(chunk => [...chunk]), [...html]);
});

test('allows only NS_BINDING_ABORTED for the owned GET after the exact POST is accepted', async () => {
  const h = await harness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  const getFilter = beginHtmlHandoff(h);
  const html = new TextEncoder().encode('<html>synthetic handoff</html>');
  stream(h, 'r1', [html], {stop: false});
  beginPost(h, 'accepted-post');
  h.errors.fire(details({url: PDF_REDIRECT, requestId: 'r1', error: 'NS_BINDING_ABORTED'}));
  const postFilter = stream(h, 'accepted-post');
  assert.deepEqual([...await pending], [...bytes]);
  assert.deepEqual(getFilter.writes.flatMap(chunk => [...chunk]), [...html]);
  assert.equal(getFilter.disconnected, true);
  assert.equal(postFilter.closed, true);

  const unrelatedAbort = await harness();
  const failed = unrelatedAbort.capture({tabId: 7, url: PDF_URL});
  beginHtmlHandoff(unrelatedAbort);
  unrelatedAbort.errors.fire(details({url: PDF_REDIRECT, requestId: 'r1', error: 'NS_BINDING_ABORTED'}));
  await assert.rejects(failed, /pdf_network/);
});

test('scans every HTML chunk including markers split across boundaries and keeps denial statuses explicit', async () => {
  for (const marker of ['CAPTCHA', 'ddos-guard', 'challenge-platform', '__js_p_', 'access denied', 'request blocked']) {
    const h = await harness();
    const pending = h.capture({tabId: 7, url: PDF_URL});
    beginHtmlHandoff(h);
    const value = new TextEncoder().encode(`<html>synthetic ${marker} response</html>`);
    const split = new TextEncoder().encode('<html>synthetic ').length + Math.floor(marker.length / 2);
    const filter = stream(h, 'r1', [value.subarray(0, split), value.subarray(split)]);
    await assert.rejects(pending, /pdf_html_challenge/);
    assert.equal(filter.disconnected, true);
    assert.deepEqual(filter.writes.flatMap(chunk => [...chunk]), [...value]);
  }
  for (const status of [401, 403, 429]) {
    const h = await harness();
    const pending = h.capture({tabId: 7, url: PDF_URL});
    beginFinalResponse(h);
    h.headers.fire(details({url: PDF_REDIRECT, statusCode: status, responseHeaders: [{name: 'Retry-After', value: '170'}]}));
    await assert.rejects(pending, status === 429 ? {message: 'rate-limited', retryAfter: '170'} : /challenge/);
  }
});

test('unknown or false HTML handoff remains pending and times out without replay', async () => {
  for (const body of ['<html>ordinary incomplete document</html>', '<form method="get">synthetic</form>']) {
    const h = await harness();
    const pending = h.capture({tabId: 7, url: PDF_URL});
    beginHtmlHandoff(h);
    const html = new TextEncoder().encode(body);
    stream(h, 'r1', [html]);
    assert.equal(h.updates.length, 1, 'only initial ordinary navigation is issued');
    assert.equal(h.filters.size, 1, 'extension does not synthesize a second request');
    [...h.timers.values()][0].fn();
    await assert.rejects(pending, /pdf_timeout/);
  }
});

test('rejects HTML over 128 KiB and keeps the full GET stream unchanged below that bound', async () => {
  const okay = await harness();
  const pendingOkay = okay.capture({tabId: 7, url: PDF_URL});
  beginHtmlHandoff(okay);
  const body = new Uint8Array(128 * 1024);
  body.fill(65);
  const filter = stream(okay, 'r1', [body]);
  assert.deepEqual(filter.writes.flatMap(chunk => [...chunk]), [...body]);
  [...okay.timers.values()][0].fn();
  await assert.rejects(pendingOkay, /pdf_timeout/);

  const large = await harness();
  const pendingLarge = large.capture({tabId: 7, url: PDF_URL});
  beginHtmlHandoff(large);
  const oversized = new Uint8Array(128 * 1024 + 1);
  const largeFilter = large.filters.get('r1').at(-1);
  largeFilter.started = true; largeFilter.onstart();
  largeFilter.ondata({data: oversized.buffer});
  await assert.rejects(pendingLarge, /pdf_handoff_too_large/);
  assert.equal(largeFilter.disconnected, true);
});

test('rejects duplicate, wrong-method, wrong-URL, and extra tab navigation during handoff', async () => {
  const h = await harness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  beginHtmlHandoff(h);
  stream(h, 'r1', [new TextEncoder().encode('ordinary html')]);
  begin(h, {url: PDF_REDIRECT, method: 'GET', requestId: 'extra-get'});
  await assert.rejects(pending, /pdf_handoff_mismatch/);

  const sameId = await harness();
  const sameIdResult = sameId.capture({tabId: 7, url: PDF_URL});
  beginHtmlHandoff(sameId);
  stream(sameId, 'r1', [new TextEncoder().encode('ordinary html')]);
  begin(sameId, {url: PDF_REDIRECT, method: 'POST', requestId: 'r1'});
  await assert.rejects(sameIdResult, /pdf_handoff_mismatch/);

  for (const override of [
    {url: PDF_REDIRECT, method: 'POST', requestId: 'post-1'},
  ]) {
    const duplicate = await harness();
    const result = duplicate.capture({tabId: 7, url: PDF_URL});
    beginHtmlHandoff(duplicate);
    stream(duplicate, 'r1', [new TextEncoder().encode('ordinary html')]);
    begin(duplicate, override);
    begin(duplicate, {...override, requestId: 'post-2'});
    await assert.rejects(result, /pdf_handoff_mismatch/);
  }

  const firstNavigation = await harness();
  const firstResult = firstNavigation.capture({tabId: 7, url: PDF_URL});
  begin(firstNavigation, {url: PDF_REDIRECT.replace('act.pdf', 'other.pdf')});
  await assert.rejects(firstResult, /pdf_navigation_mismatch/);
});

test('requires status 200, PDF MIME and PDF magic on POST; rejects POST redirects', async () => {
  for (const [statusCode, mime, body, expected] of [
    [206, 'application/pdf', bytes, 'pdf_http'],
    [200, 'text/html', bytes, 'pdf_mime'],
    [200, 'application/pdf', new TextEncoder().encode('not a PDF'), 'not_pdf'],
    [302, 'text/html', bytes, 'pdf_post_redirect'],
  ]) {
    const h = await harness();
    const pending = h.capture({tabId: 7, url: PDF_URL});
    beginHtmlHandoff(h);
    stream(h, 'r1', [new TextEncoder().encode('ordinary html')]);
    beginPost(h, 'post-1', {statusCode, responseHeaders: [{name: 'Content-Type', value: mime}]});
    if (statusCode === 302) await assert.rejects(pending, new RegExp(expected));
    else {
      stream(h, 'post-1', [body]);
      await assert.rejects(pending, new RegExp(expected));
    }
  }
});

test('Firefox requires a complete PDF for a binary download after the HTML handoff', async () => {
  const pdf = syntheticPdf();
  for (const [mime, body, error] of [
    ['Application/Octet-stream; charset=binary', pdf],
    ['application/x-pdf', pdf],
    ['application/octet-stream', pdf.slice(0, -3), /not_pdf/],
    ['application/octet-stream', new TextEncoder().encode('<html>access denied</html>'), /not_pdf/],
    ['text/plain', pdf, /pdf_mime/],
  ]) {
    const h = await harness();
    const pending = h.capture({tabId: 7, url: PDF_URL});
    beginHtmlHandoff(h);
    stream(h, 'r1', [new TextEncoder().encode('<form></form>')]);
    beginPost(h, 'post-1', {responseHeaders: [{name: 'Content-Type', value: mime}]});
    const filter = stream(h, 'post-1', [body.subarray(0, 3), body.subarray(3)]);
    if (error) await assert.rejects(pending, error);
    else {
      assert.deepEqual(await pending, pdf);
      assert.deepEqual(filter.writes.flatMap(chunk => [...chunk]), [...pdf]);
    }
  }
});

test('rejects invalid selected URLs, unavailable capture, network errors and oversize PDFs', async () => {
  for (const url of [OTHER_URL, `${PDF_URL}?x=1`, PDF_URL.replace('/Kad/PdfDocument/', '/other/')]) {
    const h = await harness();
    await assert.rejects(h.capture({tabId: 7, url}), /invalid_pdf_url/);
    assert.equal(h.updates.length, 0);
    assert.equal(h.headers.size, 0);
  }
  const unavailable = await harness({available: false});
  await assert.rejects(unavailable.capture({tabId: 7, url: PDF_URL}), /native_pdf_unavailable/);

  const network = await harness();
  const networkPending = network.capture({tabId: 7, url: PDF_URL});
  begin(network);
  network.errors.fire(details({error: 'NS_ERROR_NET_RESET'}));
  await assert.rejects(networkPending, /pdf_network/);

  const large = await harness();
  const tooLarge = large.capture({tabId: 7, url: PDF_URL});
  begin(large);
  large.headers.fire(details());
  const filter = large.filters.get('r1')[0];
  filter.started = true; filter.onstart();
  filter.ondata({data: new Uint8Array(25 * 1024 * 1024 + 1).buffer});
  await assert.rejects(tooLarge, /pdf_too_large/);
  assert.equal(filter.disconnected, true);
});

test('abort and shared timeout clean up both accepted filters', async () => {
  const h = await harness();
  const controller = new AbortController();
  const pending = h.capture({tabId: 7, url: PDF_URL, signal: controller.signal});
  beginHtmlHandoff(h);
  const getFilter = stream(h, 'r1', [new TextEncoder().encode('ordinary html')], {stop: false});
  beginPost(h, 'post-1');
  const postFilter = h.filters.get('post-1')[0];
  controller.abort();
  await assert.rejects(pending, /aborted/);
  assert.equal(getFilter.disconnected, true);
  postFilter.started = true; postFilter.onstart();
  assert.equal(postFilter.disconnected, true);
  assert.equal(h.before.size + h.headers.size + h.redirects.size + h.errors.size, 0);
  assert.equal(h.timers.size, 0);

  const timed = await harness();
  const timeout = timed.capture({tabId: 7, url: PDF_URL});
  beginHtmlHandoff(timed);
  const get = stream(timed, 'r1', [new TextEncoder().encode('ordinary html')], {stop: false});
  beginPost(timed, 'post-1');
  const post = timed.filters.get('post-1')[0];
  const timer = [...timed.timers.values()][0];
  assert.equal(timer.delay, 60000);
  timer.fn();
  await assert.rejects(timeout, /pdf_timeout/);
  assert.equal(get.disconnected, true);
  post.started = true; post.onstart();
  assert.equal(post.disconnected, true);
  assert.equal(timed.timers.size, 0);
});

async function chromiumHarness({updateFails = false, attachFails = false, rootFrame = {id: 'main'}} = {}) {
  const listeners = {event: new Set(), detach: new Set()};
  const commands = [];
  const updates = [];
  const bodies = new Map();
  const timers = new Map();
  let nextTimer = 1;
  let detached = 0;
  const api = {
    debugger: {
      onEvent: {
        addListener(fn) { listeners.event.add(fn); },
        removeListener(fn) { listeners.event.delete(fn); },
        get size() { return listeners.event.size; },
      },
      onDetach: {
        addListener(fn) { listeners.detach.add(fn); },
        removeListener(fn) { listeners.detach.delete(fn); },
      },
      async attach(target, protocol) {
        commands.push({method: 'attach', target, protocol});
        if (attachFails) throw new Error('attach_failed');
      },
      async detach() { detached += 1; },
      async sendCommand(target, method, params) {
        commands.push({method, params, target});
        if (method === 'Page.getFrameTree') return {frameTree: {frame: rootFrame}};
        if (method === 'Network.getResponseBody' || method === 'Fetch.getResponseBody') {
          if (!bodies.has(params.requestId)) throw new Error('missing_body');
          return bodies.get(params.requestId);
        }
        return {};
      },
    },
    tabs: {async update(id, options) {
      updates.push({id, ...options});
      if (updateFails) throw new Error('navigation_failed');
    }},
  };
  const sandbox = {
    atob, URL, Uint8Array, Number, String, Error, Promise, Math, Object, Array,
    setTimeout(fn, delay) { const id = nextTimer++; timers.set(id, {fn, delay}); return id; },
    clearTimeout(id) { timers.delete(id); },
  };
  sandbox.browser = api;
  const context = vm.createContext(sandbox);
  vm.runInContext(await readFile(new URL('protocol.js', ROOT), 'utf8'), context, {filename: 'protocol.js'});
  vm.runInContext(await readFile(new URL('native-pdf.js', ROOT), 'utf8'), context, {filename: 'native-pdf.js'});
  return {
    capture: context.SroKadNativePdf.capture, commands, updates, bodies, timers, listeners,
    detached: () => detached,
    fire(method, params, tabId = 7) {
      for (const fn of [...listeners.event]) fn({tabId}, method, params);
    },
    userDetach(tabId = 7) {
      for (const fn of [...listeners.detach]) fn({tabId}, 'canceled_by_user');
    },
  };
}

async function chromiumReady(h) {
  for (let attempt = 0; attempt < 20 && h.updates.length === 0; attempt += 1) await Promise.resolve();
  assert.equal(h.updates.length, 1);
  assert.equal(h.updates[0].url, PDF_URL);
}

function chromiumRequest(overrides = {}) {
  const request = {url: PDF_URL, method: 'GET', postData: 'SYNTHETIC-SECRET', headers: {Cookie: 'SYNTHETIC-SECRET'}, ...(overrides.request || {})};
  return {requestId: 'r1', frameId: 'main', type: 'Document', ...overrides, request};
}

function chromiumResponse(overrides = {}) {
  const response = {url: PDF_URL, status: 200, mimeType: 'application/pdf', headers: {Cookie: 'SYNTHETIC-SECRET'}, ...(overrides.response || {})};
  return {requestId: 'r1', frameId: 'main', type: 'Document', ...overrides, response};
}

function pdfBody() {
  return {body: Buffer.from(bytes).toString('base64'), base64Encoded: true};
}

test('Chromium binary responses must be complete PDFs, with no HTML, text or JSON fallback', async () => {
  const pdf = syntheticPdf();
  for (const [mimeType, body, error] of [
    ['application/octet-stream', pdf],
    ['application/octet-stream', syntheticPdf({stream: true})],
    ['application/octet-stream', syntheticPdf({catalogOffset: true}), /not_pdf/],
    ['application/octet-stream', syntheticPdf({stream: true, catalogOffset: true}), /not_pdf/],
    ['application/octet-stream', Buffer.from(Buffer.from(pdf).toString().replace('trailer', 'invalid')), /not_pdf/],
    ['application/octet-stream', Buffer.from(Buffer.from(syntheticPdf({stream: true})).toString('latin1')
      .replace('/Type/XRef', '/Type/Page'), 'latin1'), /not_pdf/],
    ['APPLICATION/X-PDF; binary', pdf],
    ['application/octet-stream', pdf.slice(0, -4), /not_pdf/],
    ['application/octet-stream', new TextEncoder().encode('%PDF-1.7\n<html>bad</html>\n%%EOF'), /not_pdf/],
    ['application/octet-stream', new TextEncoder().encode('<html>error</html>'), /pdf_viewer_shell|not_pdf/],
    ['application/json', pdf, /pdf_mime/],
    ['text/plain', pdf, /pdf_mime/],
    ['text/html', pdf, /pdf_html/],
    ['', pdf, /pdf_mime/],
  ]) {
    const h = await chromiumHarness();
    const pending = h.capture({tabId: 7, url: PDF_URL});
    await chromiumReady(h);
    h.fire('Network.requestWillBeSent', chromiumRequest());
    h.fire('Network.responseReceived', chromiumResponse({response: {mimeType}}));
    h.bodies.set('r1', {body: Buffer.from(body).toString('base64'), base64Encoded: true});
    h.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: body.length});
    if (error) await assert.rejects(pending, error);
    else assert.deepEqual(await pending, body);
    assert.equal(h.updates.length, 1);
  }
});

test('only the selected Chromium download can explain an aborted PDF navigation', async () => {
  const pdf = syntheticPdf();
  for (const mode of ['complete', 'reversed', 'no-abort', 'other-url', 'other-frame', 'no-download', 'no-body',
    'wrong-request', 'wrong-method', 'wrong-capture-frame', 'wrong-capture-url', 'wrong-status',
    'changed-tab', 'network-error', 'partial', 'detach', 'cancel']) {
    const h = await chromiumHarness();
    const controller = new AbortController();
    const pending = h.capture({tabId: 7, url: PDF_URL, signal: controller.signal});
    await chromiumReady(h);
    h.fire('Network.requestWillBeSent', chromiumRequest());
    h.fire('Network.requestWillBeSent', chromiumRequest({
      request: {url: PDF_REDIRECT}, redirectResponse: {url: PDF_URL, status: 302},
    }));
    h.fire('Network.responseReceived', chromiumResponse({response: {url: PDF_REDIRECT, mimeType: 'text/html'}}));
    h.bodies.set('r1', {body: '<form></form>'});
    h.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: 13});
    h.fire('Network.requestWillBeSent', chromiumRequest({requestId: 'post', request: {url: PDF_REDIRECT, method: 'POST'}}));
    if (mode !== 'no-body') h.bodies.set('paused', {
      body: Buffer.from(mode === 'partial' ? pdf.slice(0, -4) : pdf).toString('base64'), base64Encoded: true,
    });
    h.fire('Fetch.requestPaused', {
      requestId: 'paused', networkId: mode === 'wrong-request' ? 'other' : 'post', resourceType: 'Document',
      responseStatusCode: mode === 'wrong-status' ? 206 : 200, frameId: mode === 'wrong-capture-frame' ? 'other' : 'main',
      request: {url: mode === 'wrong-capture-url' ? PDF_URL : PDF_REDIRECT, method: mode === 'wrong-method' ? 'GET' : 'POST'},
    });
    h.fire('Network.responseReceived', chromiumResponse({requestId: 'post',
      response: {url: PDF_REDIRECT, mimeType: 'application/octet-stream'}}));
    if (mode === 'reversed' || mode === 'no-abort')
      h.fire('Page.downloadWillBegin', {frameId: 'main', url: PDF_REDIRECT});
    if (mode !== 'no-abort') h.fire('Network.loadingFailed', {requestId: 'post', type: 'Document', canceled: true,
      errorText: mode === 'network-error' ? 'net::ERR_FAILED' : 'net::ERR_ABORTED'});
    if (mode === 'changed-tab') h.fire('Network.requestWillBeSent', chromiumRequest({request: {url: OTHER_URL}}));
    if (mode === 'detach' || mode === 'cancel' || mode === 'no-download' || mode === 'no-abort') {
      await new Promise(resolve => setImmediate(resolve));
      if (mode === 'detach') h.userDetach();
      else if (mode === 'cancel') controller.abort();
      else for (const timer of h.timers.values()) if (timer.delay < 60000) timer.fn();
    } else if (mode !== 'reversed') h.fire('Page.downloadWillBegin', {
      frameId: mode === 'other-frame' ? 'other' : 'main', url: mode === 'other-url' ? OTHER_URL : PDF_REDIRECT,
    });
    if (mode === 'complete' || mode === 'reversed') assert.deepEqual(await pending, pdf);
    else await assert.rejects(pending, /pdf_network|pdf_navigation_mismatch|not_pdf|aborted|pdf_debug_detached/);
    assert.equal(h.updates.length, 1);
    assert.equal(h.timers.size, 0);
    assert.equal(h.commands.some(c => c.method === 'Fetch.getResponseBody'), !mode.startsWith('wrong-'), mode);
    assert.equal(h.commands.some(c => c.method === 'Network.getResponseBody' && c.params.requestId === 'post'), false);
  }
});

test('pre-aborted signals and navigation failures reject without leaks', async () => {
  const h = await harness();
  const controller = new AbortController(); controller.abort();
  await assert.rejects(h.capture({tabId: 7, url: PDF_URL, signal: controller.signal}), /aborted/);
  assert.equal(h.headers.size, 0);

  const failing = await harness({updateFails: true});
  await assert.rejects(failing.capture({tabId: 7, url: PDF_URL}), /pdf_navigation/);
  assert.equal(failing.headers.size + failing.redirects.size + failing.errors.size, 0);
});

test('only temporary document errors without access or delay headers admit a retry', async () => {
  for (const [status, header, retry] of [
    [500, null, true], [502, null, true], [503, null, true], [504, null, true],
    [503, 'Retry-After', false], [503, 'cf-mitigated', false], [502, 'WWW-Authenticate', false],
    [404, null, false], [206, null, false], [403, null, false], [429, null, false],
  ]) {
    const check = error => {
      assert.equal(error.gatewayUrl, retry ? PDF_URL : undefined);
      if (![403, 429].includes(status)) assert.equal(error.httpStatus, status);
      assert.equal(JSON.stringify(error).includes('SYNTHETIC-SECRET'), false);
      return true;
    };
    const ff = await harness();
    const pending = ff.capture({tabId: 7, url: PDF_URL});
    begin(ff);
    ff.headers.fire(details({statusCode: status,
      responseHeaders: header ? [{name: header, value: 'SYNTHETIC-SECRET'}] : []}));
    await assert.rejects(pending, check);
    const chrome = await chromiumHarness();
    const capture = chrome.capture({tabId: 7, url: PDF_URL});
    await chromiumReady(chrome);
    chrome.fire('Network.requestWillBeSent', chromiumRequest());
    chrome.fire('Network.responseReceived', chromiumResponse({response: {
      status, headers: header ? {[header]: 'SYNTHETIC-SECRET'} : {},
    }}));
    await assert.rejects(capture, check);
  }
});

test('PDF navigation respects cancellation while attaching and a late ownership change', async () => {
  const chrome = await chromiumHarness();
  const controller = new AbortController();
  const pending = chrome.capture({tabId: 7, url: PDF_URL, signal: controller.signal});
  controller.abort();
  await assert.rejects(pending, /aborted/);
  assert.equal(chrome.updates.length, 0);
  for (const h of [await chromiumHarness(), await harness()]) {
    await assert.rejects(h.capture({tabId: 7, url: PDF_URL, canNavigate: async () => false}), /pdf_retry_cancelled/);
    assert.equal(h.updates.length, 0);
  }
});

test('a concurrent document cannot satisfy a PDF capture awaiting final ownership', async () => {
  for (const h of [await chromiumHarness(), await harness()]) {
    let release, checking;
    const entered = new Promise(resolve => { checking = resolve; });
    const canNavigate = () => new Promise(resolve => { release = resolve; checking(); });
    const pending = h.capture({tabId: 7, url: PDF_URL, canNavigate});
    await entered;
    if (h.fire) h.fire('Network.requestWillBeSent', chromiumRequest());
    else begin(h);
    release(true);
    await assert.rejects(pending, /pdf_retry_cancelled/);
    assert.equal(h.updates.length, 0);
  }
});

test('Chromium cannot navigate without a verified root frame', async () => {
  for (const rootFrame of [null, {}, {id: ''}, {id: 'child', parentId: 'main'}]) {
    const h = await chromiumHarness({rootFrame});
    await assert.rejects(h.capture({tabId: 7, url: PDF_URL}), /pdf_capture/);
    assert.equal(h.updates.length, 0);
    assert.equal(h.detached(), 1);
  }
});

test('a same-URL iframe arriving first cannot claim the selected Chromium PDF', async () => {
  const h = await chromiumHarness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(h);
  for (const frameId of ['child', 'main']) {
    const requestId = frameId + '-network';
    h.fire('Network.requestWillBeSent', chromiumRequest({requestId, frameId}));
    h.bodies.set(frameId, frameId === 'main' ? pdfBody() : {body: '%PDF-1.7 iframe'});
    h.fire('Fetch.requestPaused', {frameId, networkId: requestId, requestId: frameId, resourceType: 'Document',
      responseStatusCode: 200, request: {url: PDF_URL, method: 'GET'}});
    h.fire('Network.responseReceived', chromiumResponse({requestId, frameId}));
    h.fire('Network.loadingFinished', {requestId, encodedDataLength: bytes.length});
  }
  assert.deepEqual(await pending, bytes);
  assert.deepEqual(h.commands.filter(c => c.method.endsWith('.getResponseBody')).map(c => c.params.requestId), ['main']);
  assert.deepEqual(h.commands.filter(c => c.method === 'Fetch.continueResponse').map(c => c.params.requestId), ['child', 'main']);
});

test('chromium capture reads only the owned document body and ignores posted secrets', async () => {
  const source = await readFile(new URL('native-pdf.js', ROOT), 'utf8');
  assert.doesNotMatch(source, /getRequestPostData|Fetch\.fulfillRequest|Runtime\.evaluate|setRequestInterception|continueInterceptedRequest|\bfetch\s*\(/);

  const h = await chromiumHarness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(h);
  h.fire('Network.requestWillBeSent', chromiumRequest());
  h.fire('Network.requestWillBeSent', chromiumRequest({type: 'XHR', request: {url: OTHER_URL, method: 'POST', postData: 'SYNTHETIC-SECRET'}}));
  h.fire('Network.responseReceived', chromiumResponse());
  h.bodies.set('r1', pdfBody());
  h.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: bytes.length});
  assert.deepEqual([...await pending], [...bytes]);
  assert.deepEqual(h.commands.map(command => command.method), ['attach', 'Network.enable', 'Fetch.enable',
    'Page.enable', 'Page.getFrameTree', 'Network.getResponseBody', 'Fetch.disable']);
  assert.equal(h.commands[0].protocol, '1.3');
  assert.equal(h.commands[0].target.tabId, 7);
  assert.equal(JSON.stringify(h.commands[1].params), JSON.stringify({
    maxPostDataSize: 0,
    maxResourceBufferSize: 25 * 1024 * 1024,
    maxTotalBufferSize: 25 * 1024 * 1024,
  }));
  assert.equal(JSON.stringify(h.commands[2].params), JSON.stringify({
    patterns: [{urlPattern: 'https://kad.arbitr.ru/*', resourceType: 'Document', requestStage: 'Response'}],
  }));
  assert.equal(JSON.stringify(h.commands[3].params), '{}');
  assert.equal(JSON.stringify(h.commands[4].params), '{}');
  assert.equal(JSON.stringify(h.commands[5].params), JSON.stringify({requestId: 'r1'}));
  assert.equal(JSON.stringify(h.commands).includes('SYNTHETIC-SECRET'), false);
  assert.equal(h.detached(), 1);
  assert.equal(h.listeners.event.size, 0);
});

test('chromium reads the original PDF before the viewer shell and continues it unchanged', async () => {
  const h = await chromiumHarness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(h);
  function hiddenRequest(url) {
    return {
      url,
      method: 'GET',
      get postData() { throw new Error('post_data_read'); },
      get headers() { throw new Error('request_headers_read'); },
    };
  }
  h.fire('Fetch.requestPaused', {
    requestId: 'unrelated',
    networkId: 'other',
    resourceType: 'Document',
    responseStatusCode: 200,
    request: hiddenRequest('https://kad.arbitr.ru/Kad/Search'),
    get responseHeaders() { throw new Error('response_headers_read'); },
  });
  h.fire('Network.requestWillBeSent', chromiumRequest());
  h.fire('Network.responseReceived', chromiumResponse());
  h.bodies.set('fetch-1', pdfBody());
  h.bodies.set('r1', {body: '<!DOCTYPE html><html>synthetic viewer shell</html>', base64Encoded: false});
  h.fire('Fetch.requestPaused', {
    requestId: 'fetch-1',
    networkId: 'r1',
    frameId: 'main',
    resourceType: 'Document',
    responseStatusCode: 200,
    request: hiddenRequest(PDF_URL),
    get responseHeaders() { throw new Error('response_headers_read'); },
  });
  h.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: bytes.length});
  assert.deepEqual([...await pending], [...bytes]);
  assert.equal(JSON.stringify(h.commands.filter(command => command.method === 'Fetch.continueResponse').map(command => command.params)), JSON.stringify([
    {requestId: 'unrelated'},
    {requestId: 'fetch-1'},
  ]));
  assert.equal(h.commands.some(command => ['Fetch.continueRequest', 'Fetch.fulfillRequest', 'Network.getResponseBody'].includes(command.method)), false);
  assert.equal(JSON.stringify(h.commands).includes('SYNTHETIC-SECRET'), false);
});

test('chromium reports the viewer shell when neither observed body is a PDF', async () => {
  const h = await chromiumHarness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(h);
  h.fire('Network.requestWillBeSent', chromiumRequest());
  h.fire('Network.responseReceived', chromiumResponse());
  const shell = {body: '<!DOCTYPE html><html>synthetic viewer shell</html>', base64Encoded: false};
  h.bodies.set('fetch-1', shell);
  h.bodies.set('r1', shell);
  h.fire('Fetch.requestPaused', {
    requestId: 'fetch-1', networkId: 'r1', frameId: 'main', resourceType: 'Document', responseStatusCode: 200,
    request: {url: PDF_URL, method: 'GET'},
  });
  h.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: shell.body.length});
  await assert.rejects(pending, /pdf_viewer_shell/);
  assert.equal(JSON.stringify(h.commands.filter(command => command.method === 'Fetch.continueResponse').map(command => command.params)), JSON.stringify([{requestId: 'fetch-1'}]));
});

test('chromium accepts PDF bytes when the base64 flag is omitted', async () => {
  const h = await chromiumHarness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(h);
  h.fire('Network.requestWillBeSent', chromiumRequest());
  h.fire('Network.responseReceived', chromiumResponse());
  h.bodies.set('r1', {body: Buffer.from(bytes).toString('base64'), base64Encoded: false});
  h.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: bytes.length});
  assert.deepEqual([...await pending], [...bytes]);
});

test('chromium follows the selected redirect, waits for the browser POST, and drops HTML', async () => {
  const h = await chromiumHarness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  let resolved = false;
  pending.then(() => { resolved = true; }, () => {});
  await chromiumReady(h);
  h.fire('Network.requestWillBeSent', chromiumRequest());
  h.fire('Network.requestWillBeSent', chromiumRequest({
    request: {url: PDF_REDIRECT, method: 'GET'},
    redirectResponse: {url: PDF_URL, status: 302},
  }));
  h.fire('Network.responseReceived', chromiumResponse({
    response: {url: PDF_REDIRECT, status: 200, mimeType: 'text/html'},
  }));
  h.bodies.set('r1', {body: '<form><input value="SYNTHETIC-SECRET"></form>', base64Encoded: false});
  h.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: 64});
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(resolved, false);
  h.fire('Network.requestWillBeSent', chromiumRequest({
    requestId: 'post-1',
    request: {url: PDF_REDIRECT, method: 'POST', postData: 'SYNTHETIC-SECRET'},
  }));
  h.fire('Network.responseReceived', chromiumResponse({
    requestId: 'post-1',
    response: {url: PDF_REDIRECT, status: 200, mimeType: 'application/pdf'},
  }));
  h.bodies.set('post-1', pdfBody());
  h.fire('Network.loadingFinished', {requestId: 'post-1', encodedDataLength: bytes.length});
  assert.deepEqual([...await pending], [...bytes]);
  assert.equal(JSON.stringify(h.commands).includes('SYNTHETIC-SECRET'), false);
  assert.deepEqual(h.commands.filter(command => command.method === 'Network.getResponseBody').map(command => command.params.requestId), ['r1', 'post-1']);
});

test('chromium treats a canceled HTML GET after the accepted POST as terminal', async () => {
  const h = await chromiumHarness();
  const pending = h.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(h);
  h.fire('Network.requestWillBeSent', chromiumRequest());
  h.fire('Network.requestWillBeSent', chromiumRequest({
    request: {url: PDF_REDIRECT, method: 'GET'},
    redirectResponse: {url: PDF_URL, status: 302},
  }));
  h.fire('Network.responseReceived', chromiumResponse({
    response: {url: PDF_REDIRECT, status: 200, mimeType: 'text/html'},
  }));
  h.fire('Network.requestWillBeSent', chromiumRequest({
    requestId: 'post-1',
    request: {url: PDF_REDIRECT, method: 'POST'},
  }));
  h.fire('Network.loadingFailed', {requestId: 'r1', type: 'Document', frameId: 'main', canceled: true, errorText: 'net::ERR_ABORTED'});
  h.fire('Network.responseReceived', chromiumResponse({
    requestId: 'post-1',
    response: {url: PDF_REDIRECT, status: 200, mimeType: 'application/pdf'},
  }));
  h.bodies.set('post-1', pdfBody());
  h.fire('Network.loadingFinished', {requestId: 'post-1', encodedDataLength: bytes.length});
  assert.deepEqual([...await pending], [...bytes]);
  assert.equal(h.bodies.has('r1'), false);
});

test('chromium stops on challenges, bad PDF responses, detach, abort and size limits', async () => {
  const challenged = await chromiumHarness();
  const challenge = challenged.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(challenged);
  challenged.fire('Network.requestWillBeSent', chromiumRequest());
  challenged.fire('Network.requestWillBeSent', chromiumRequest({
    request: {url: PDF_REDIRECT, method: 'GET'},
    redirectResponse: {url: PDF_URL, status: 302},
  }));
  challenged.fire('Network.responseReceived', chromiumResponse({
    response: {url: PDF_REDIRECT, status: 200, mimeType: 'text/html'},
  }));
  challenged.bodies.set('r1', {body: '<html>synthetic access denied page</html>', base64Encoded: false});
  challenged.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: 40});
  await assert.rejects(challenge, /pdf_html_challenge/);

  const denied = await chromiumHarness();
  const deniedResult = denied.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(denied);
  denied.fire('Network.requestWillBeSent', chromiumRequest());
  denied.fire('Network.responseReceived', chromiumResponse({response: {url: PDF_URL, status: 403, mimeType: 'text/html'}}));
  await assert.rejects(deniedResult, /challenge/);
  assert.equal(denied.commands.some(command => command.method === 'Network.getResponseBody'), false);

  const limited = await chromiumHarness();
  const limitedResult = limited.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(limited);
  limited.fire('Network.requestWillBeSent', chromiumRequest());
  limited.fire('Network.responseReceived', chromiumResponse());
  limited.fire('Network.loadingFinished', {requestId: 'r1', encodedDataLength: 25 * 1024 * 1024 + 1});
  await assert.rejects(limitedResult, /pdf_too_large/);
  assert.equal(limited.commands.some(command => command.method === 'Network.getResponseBody'), false);

  const detached = await chromiumHarness();
  const detachedResult = detached.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(detached);
  detached.userDetach();
  await assert.rejects(detachedResult, /pdf_debug_detached/);

  const controller = new AbortController();
  const aborted = await chromiumHarness();
  const abortedResult = aborted.capture({tabId: 7, url: PDF_URL, signal: controller.signal});
  await chromiumReady(aborted);
  controller.abort();
  await assert.rejects(abortedResult, /aborted/);
  assert.equal(aborted.detached() > 0, true);

  const navigation = await chromiumHarness({updateFails: true});
  await assert.rejects(navigation.capture({tabId: 7, url: PDF_URL}), /pdf_navigation/);
  const evil = await chromiumHarness();
  const evilResult = evil.capture({tabId: 7, url: PDF_URL});
  await chromiumReady(evil);
  evil.fire('Network.requestWillBeSent', chromiumRequest());
  evil.fire('Network.requestWillBeSent', chromiumRequest({
    request: {url: 'https://evil.example/Document/Pdf/file.pdf?isAddStamp=True', method: 'GET'},
    redirectResponse: {url: PDF_URL, status: 302},
  }));
  await assert.rejects(evilResult, /pdf_redirect/);
});
