import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const require = createRequire(import.meta.url);
require('../browser-extension/kad-helper/protocol.js');
const kad = require('../browser-extension/kad-helper/automation.js');
const CASE = 'А99-12345/2099';
const CARD = 'https://kad.arbitr.ru/Card/11111111-2222-3333-4444-555555555555';
const CARD_ID = '11111111-2222-3333-4444-555555555555';
const DOC_ID = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
const pdfUrl = (cardId = CARD_ID, docId = DOC_ID, file = 'act.pdf') =>
  `https://kad.arbitr.ru/Kad/PdfDocument/${cardId}/${docId}/${file}`;

class Element {
  constructor(text = '', attrs = {}) {
    this.innerText = text;
    this.textContent = text;
    this.attrs = attrs;
    this.children = [];
    this.value = '';
    this.hidden = false;
    this.ownerDocument = null;
    this.clicks = 0;
    this.handlers = {};
  }
  getAttribute(name) { return this.attrs[name] ?? null; }
  get id() { return this.attrs.id || ''; }
  setAttribute(name, value) { this.attrs[name] = value; }
  addEventListener(name, fn) { (this.handlers[name] ||= []).push(fn); }
  removeEventListener(name, fn) { this.handlers[name] = (this.handlers[name] || []).filter(x => x !== fn); }
  dispatchEvent(event) { for (const fn of this.handlers[event.type] || []) fn(event); return true; }
  click() { this.clicks++; this.attrs.onClick?.(); }
  getBoundingClientRect() { return { width: 20, height: 10 }; }
  querySelectorAll(selector) { return this.attrs.query?.[selector] || []; }
  cloneNode() {
    const clone = new Element(this.innerText);
    clone.removedHelper = this.attrs.helperText || '';
    clone.querySelector = selector => selector === '#sro-kad-helper' ? { remove: () => { clone.innerText = clone.innerText.replace(clone.removedHelper, ''); } } : null;
    return clone;
  }
}

function makeView() {
  const listeners = {};
  return {
    HTMLInputElement: class HTMLInputElement extends Element {},
    Event: class { constructor(type, options) { this.type = type; Object.assign(this, options); } },
    NodeFilter: { SHOW_TEXT: 4 },
    getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
    addEventListener(name, fn) { (listeners[name] ||= []).push(fn); },
    removeEventListener(name, fn) { listeners[name] = (listeners[name] || []).filter(x => x !== fn); },
    dispatch(name, event) { for (const fn of listeners[name] || []) fn(event); },
  };
}
function makeDoc({ href = 'https://kad.arbitr.ru/', title = '', bodyText = '', selectors = {} } = {}) {
  const view = makeView();
  view.performance = { getEntriesByType: () => [] };
  const body = new Element(bodyText);
  body.ownerDocument = null;
  const doc = {
    defaultView: view,
    location: { href },
    URL: href,
    readyState: 'complete',
    scripts: [],
    title,
    body,
    querySelector: selector => selectors[selector] || null,
    querySelectorAll: selector => selectors[`all:${selector}`] || [],
    createTreeWalker(root, _whatToShow) {
      const entries = root.attrs.textEntries || [{ nodeValue: root.innerText || '', parentElement: root }];
      let index = 0;
      return { nextNode: () => entries[index++] || null };
    },
  };
  body.ownerDocument = doc;
  return doc;
}
function row(doc, text, anchors = []) {
  const r = new Element(text, { query: { a: anchors } });
  r.ownerDocument = doc;
  for (const a of anchors) a.ownerDocument = doc;
  return r;
}
function link(doc, text, href, attrs = {}) {
  const a = new Element(text, attrs);
  a.href = href;
  a.ownerDocument = doc;
  return a;
}
function chronology(doc, caseNumber, pdfs = [], initiallyExpanded = false) {
  const label = new Element(caseNumber); label.ownerDocument = doc;
  const items = new Element('', { query: { a: pdfs } }); items.ownerDocument = doc;
  items.matches = selector => selector === '.js-chrono-items-container';
  const toggle = new Element(''); toggle.ownerDocument = doc;
  const header = new Element(caseNumber, { query: { '.b-case-instance-number': [label] } });
  header.ownerDocument = doc;
  header.className = initiallyExpanded ? 'b-chrono-item-header b-chrono-item-header-expanded' : 'b-chrono-item-header';
  header.classList = { contains: name => name === 'b-chrono-item-header-expanded' && header.className.includes(name) };
  header.querySelector = selector => selector === '.b-collapse.js-collapse' ? toggle : null;
  header.querySelectorAll = selector => selector === '.b-case-instance-number' ? [label] : [];
  header.nextElementSibling = items;
  toggle.click = () => { toggle.clicks++; header.className += ' b-chrono-item-header-expanded'; };
  return { header, label, toggle, items };
}
function quickOptions() { let time = 0; return { timeoutMs: 12, pollIntervalMs: 1, settleMs: 0, candidateSettleMs: 0, now: () => time, sleep: async ms => { time += ms; } }; }

test('case normalization and exact public card URL validation are strict', () => {
  assert.equal(kad.normalizeCase(' A99-12345/2099 '), CASE);
  assert.equal(kad.normalizeCase('а99-12345/2099'), CASE);
  assert.deepEqual(kad.validateCardUrl(CARD), { href: CARD, cardId: '11111111-2222-3333-4444-555555555555' });
  for (const bad of [
    'http://kad.arbitr.ru/Card/11111111-2222-3333-4444-555555555555',
    'https://kad.arbitr.ru.evil/Card/11111111-2222-3333-4444-555555555555',
    'https://user@kad.arbitr.ru/Card/11111111-2222-3333-4444-555555555555',
    'https://@kad.arbitr.ru/Card/11111111-2222-3333-4444-555555555555',
    `${CARD}?x=1`, `${CARD}#section`, `${CARD};x`, `${CARD} `,
  ]) assert.equal(kad.validateCardUrl(bad), null, bad);
});

test('exact link collection rejects embedded and truncated case tokens', () => {
  const doc = makeDoc();
  const exact = row(doc, `${CASE} · Арбитражный суд`, [link(doc, CASE, CARD)]);
  const embedded = row(doc, `X${CASE}`, [link(doc, CASE, CARD)]);
  const suffixed = row(doc, `${CASE}/7`, [link(doc, CASE, CARD)]);
  doc.querySelectorAll = selector => selector === 'tr, [role=row]' ? [exact, embedded, suffixed] : [];
  const found = kad.collectExactCaseLinks(doc, CASE);
  assert.equal(found.exactRowIds.length, 1);
  assert.equal(found.links.length, 1);
  assert.equal(found.links[0].href, CARD);
});

test('freshness accepts only a new exact matching row, not unrelated row churn', () => {
  const doc = makeDoc();
  const old = row(doc, CASE, [link(doc, CASE, CARD)]);
  doc.querySelectorAll = selector => selector === 'tr, [role=row]' ? [old] : [];
  const before = kad.snapshot(doc);
  const unrelated = row(doc, 'А99-12345/2098', []);
  doc.querySelectorAll = selector => selector === 'tr, [role=row]' ? [old, unrelated] : [];
  const after = kad.snapshot(doc);
  assert.deepEqual(kad.exactFreshIds(before, after, CASE), []);
  const replacement = row(doc, CASE, [link(doc, CASE, CARD)]);
  doc.querySelectorAll = selector => selector === 'tr, [role=row]' ? [replacement] : [];
  assert.equal(kad.exactFreshIds(before, kad.snapshot(doc), CASE).length, 1);
});

function searchDoc({ clickBehavior, initialCount = null, initialRow = null, prompt = true, commitFilter = true } = {}) {
  let currentRows = initialRow ? [initialRow] : [];
  let bodyText = prompt ? 'Укажите атрибуты дела для поиска' : '';
  if (initialCount !== null) bodyText += ` Найдено ${initialCount} дел`;
  const doc = makeDoc({ bodyText });
  doc._rows = currentRows;
  const input = new doc.defaultView.HTMLInputElement();
  delete input.value;
  input.ownerDocument = doc;
  const nativeValue = Object.getOwnPropertyDescriptor(doc.defaultView.HTMLInputElement.prototype, 'value') || {
    set(v) { this._value = v; }, get() { return this._value; },
  };
  Object.defineProperty(doc.defaultView.HTMLInputElement.prototype, 'value', nativeValue);
  const filterInput = new Element(); filterInput.value = '';
  let added = null;
  const filter = new Element();
  filter.querySelectorAll = selector => selector === '.tag.added' ? (added ? [added] : []) : selector === 'input' ? [filterInput] : [];
  const add = new Element();
  add.click = () => {
    add.clicks++;
    if (commitFilter) {
      filterInput.value = input.value;
      added = new Element('tag', { query: { input: [filterInput] } });
      added.ownerDocument = doc;
      filterInput.ownerDocument = doc;
      input.value = '';
    }
  };
  const button = new Element("Найти");
  button.tagName = "BUTTON";
  button.click = () => {
    button.clicks++;
    clickBehavior?.({ doc, setRows: rows => { currentRows = rows; doc._rows = rows; }, setBody: text => { doc.body.innerText = text; }, input, committedCase: filterInput.value });
  };
  doc.querySelector = selector => ({
    'input[placeholder="например, А50-5568/08"]': input,
    '#sug-cases .tag > i.b-icon.add': add,
    '#sug-cases': filter,
    '#b-form-submit': button,
  })[selector] || null;
  doc.querySelectorAll = selector => selector === 'tr, [role=row]' ? currentRows
    : selector === '#b-form-submit button[type="submit"]' ? [button] : [];
  return { doc, input, filterInput, get added() { return added; }, add, button };
}

test('runSearch commits the input as an active filter before returning a fresh unique exact link', async () => {
  const fixture = searchDoc({ clickBehavior: ({ doc, setRows, committedCase }) => {
    const found = row(doc, `${committedCase} · суд`, [link(doc, committedCase, CARD)]);
    setRows([found]);
    doc.body.innerText = 'Найдено 1 дело';
  } });
  const events = [];
  fixture.input.addEventListener('input', () => events.push('input'));
  fixture.input.addEventListener('change', () => events.push('change'));
  const result = await kad.runSearch(fixture.doc, CASE, quickOptions());
  assert.equal(result.state, 'matched');
  assert.equal(result.links.length, 1);
  assert.deepEqual(events, ['input', 'change']);
  assert.equal(fixture.button.clicks, 1);
  assert.equal(fixture.add.clicks, 1);
  assert.equal(fixture.filterInput.value, CASE);
  assert.equal(fixture.input.value, '');
  assert.notEqual(fixture.input.value, fixture.filterInput.value);
  assert.ok(fixture.added);
});

test('slow KAD controls leave a full response window after the only Find click', async () => {
  let time = 0, deliver, clickedAt;
  const fixture = searchDoc({clickBehavior: ({doc, setRows, committedCase}) => {
    clickedAt = time;
    deliver = () => {
      setRows([row(doc, committedCase, [link(doc, committedCase, CARD)])]);
      doc.body.innerText = 'Найдено 1 дело';
    };
  }});
  const query = fixture.doc.querySelector;
  fixture.doc.querySelector = selector => time < 20000 ? null : query(selector);
  const result = await kad.runSearch(fixture.doc, CASE, {
    timeoutMs: 45000, resultTimeoutMs: 75000, now: () => time,
    sleep: async ms => {
      time += ms;
      if (time - clickedAt === 50000) deliver();
    },
  });
  assert.equal(result.state, 'matched');
  assert.equal(fixture.button.clicks, 1);
});

test('a change during the Find claim prevents dispatch', async () => {
  for (const code of ['search-button', 'challenge', 'aborted']) {
    const fixture = searchDoc();
    const controller = new AbortController();
    await assert.rejects(kad.runSearch(fixture.doc, CASE, {
      ...quickOptions(), signal: controller.signal, beforeSubmit: async () => {
        if (code === 'aborted') controller.abort();
        if (code === 'search-button') fixture.button.disabled = true;
        if (code === 'challenge') fixture.doc.body.innerText = 'Проверка, что вы не робот';
      },
    }), error => error.code === code);
    assert.equal(fixture.button.clicks, 0);
  }
});

test('runSearch waits for initial controls and uses only the exact visible Найти fallback', async () => {
  const fixture = searchDoc({ clickBehavior: ({ doc, setRows, committedCase }) => {
    setRows([row(doc, committedCase, [link(doc, committedCase, CARD)])]);
    doc.body.innerText = 'Найдено 1 дело';
  } });
  const originalQuery = fixture.doc.querySelector;
  let delayedLookups = 0;
  fixture.doc.querySelector = selector => {
    if (selector === 'input[placeholder="например, А50-5568/08"]' || selector === '#sug-cases .tag > i.b-icon.add') {
      delayedLookups++;
      if (delayedLookups <= 2) return null;
    }
    if (selector === '#b-form-submit') return null;
    return originalQuery(selector);
  };
  const unrelatedSubmit = new Element('Export');
  fixture.button.innerText = 'Найти';
  fixture.doc.querySelectorAll = selector => selector === 'tr, [role=row]' ? fixture.doc._rows || []
    : selector === 'button[type="submit"]' ? [unrelatedSubmit, fixture.button] : [];
  assert.equal((await kad.runSearch(fixture.doc, CASE, quickOptions())).state, 'matched');
  assert.equal(delayedLookups, 4);
  assert.equal(unrelatedSubmit.clicks, 0);
  assert.equal(fixture.button.clicks, 1);
});

test('runSearch clicks the real submit button instead of its clickable ID wrapper', async () => {
  const fixture = searchDoc({ clickBehavior: ({ doc, setRows, committedCase }) => {
    setRows([row(doc, committedCase, [link(doc, committedCase, CARD)])]);
    doc.body.innerText = 'Найдено 1 дело';
  } });
  const wrapper = new Element('Найти');
  wrapper.tagName = 'DIV';
  const originalQuery = fixture.doc.querySelector;
  fixture.doc.querySelector = selector => selector === '#b-form-submit' ? wrapper : originalQuery(selector);
  fixture.doc.querySelectorAll = selector => selector === 'tr, [role=row]' ? fixture.doc._rows
    : selector === 'button[type="submit"]' ? [fixture.button] : [];
  assert.equal((await kad.runSearch(fixture.doc, CASE, quickOptions())).state, 'matched');
  assert.equal(wrapper.clicks, 0);
  assert.equal(fixture.button.clicks, 1);
});

test('runSearch reports readiness, input, committed filter, button, and submit in order', async () => {
  const fixture = searchDoc({ clickBehavior: ({ doc, setRows, committedCase }) => {
    setRows([row(doc, committedCase, [link(doc, committedCase, CARD)])]);
    doc.body.innerText = 'Найдено 1 дело';
  } });
  const stages = [];
  const result = await kad.runSearch(fixture.doc, CASE, {...quickOptions(), onProgress: stage => stages.push(stage)});
  assert.equal(result.state, 'matched');
  assert.deepEqual(stages, ['ready', 'input', 'filter', 'button', 'submitted']);
  assert.equal(fixture.button.clicks, 1);
  assert.equal(fixture.add.clicks, 1);
});

test('an uncommitted criterion never submits a broad search', async () => {
  const fixture = searchDoc({commitFilter: false});
  await assert.rejects(kad.runSearch(fixture.doc, CASE, quickOptions()), e => e.code === 'search-filter');
  assert.equal(fixture.add.clicks, 1);
  assert.equal(fixture.filterInput.value, '');
  assert.equal(fixture.button.clicks, 0);
});

test('changed committed criterion before submit stops without clicking the search button', async () => {
  const fixture = searchDoc();
  await assert.rejects(kad.runSearch(fixture.doc, CASE, {...quickOptions(),
    onProgress: stage => { if (stage === 'button') fixture.filterInput.value = ''; },
  }), e => e.code === 'search-filter');
  assert.equal(fixture.button.clicks, 0);
});

test('runSearch waits for parsed DOM and ready callbacks without waiting for widgets or resource timings', async () => {
  const fixture = searchDoc({clickBehavior: ({doc, setRows, committedCase}) => {
    setRows([row(doc, committedCase, [link(doc, committedCase, CARD)])]);
    doc.body.innerText = 'Найдено 1 дело';
  }});
  const scriptUrl = 'https://kad.arbitr.ru/js/search.js';
  fixture.doc.scripts = [{src: scriptUrl}];
  let time = 0;
  const inputEvents = [];
  fixture.input.addEventListener('input', () => { inputEvents.push(time); });
  fixture.doc.readyState = "loading";
  const stages = [];
  const promise = kad.runSearch(fixture.doc, CASE, {
    timeoutMs: 12, pollIntervalMs: 1, settleMs: 2,
    now: () => time,
    sleep: async ms => { time += ms; if (time >= 3) fixture.doc.readyState = "interactive"; },
    onProgress: stage => stages.push({stage, time}),
  });
  assert.equal((await promise).state, 'matched');
  assert.ok(inputEvents[0] >= 4, `input fired before script readiness: ${inputEvents[0]}`);
  assert.equal(fixture.add.clicks, 1);
  assert.equal(fixture.button.clicks, 1);
  assert.equal(stages[0].stage, 'ready');
  assert.ok(stages[0].time < inputEvents[0]);
});

test('an unsettled page never receives input or search clicks', async () => {
  const fixture = searchDoc();
  fixture.doc.readyState = "loading";
  const events = [];
  fixture.input.addEventListener('input', () => events.push('input'));
  await assert.rejects(kad.runSearch(fixture.doc, CASE, {
    ...quickOptions(), settleMs: 2,
  }), e => e.code === 'page-ready');
  assert.deepEqual(events, []);
  assert.notEqual(fixture.input.value, CASE);
  assert.equal(fixture.add.clicks, 0);
  assert.equal(fixture.button.clicks, 0);
});

test('runSearch aborts before any DOM click and times out if controls never become ready', async () => {
  const aborted = searchDoc();
  const controller = new AbortController(); controller.abort();
  await assert.rejects(kad.runSearch(aborted.doc, CASE, { ...quickOptions(), signal: controller.signal }), e => e.code === 'aborted');
  assert.equal(aborted.add.clicks, 0);
  assert.equal(aborted.button.clicks, 0);

  const missing = searchDoc();
  missing.doc.querySelector = selector => selector === 'input[placeholder="например, А50-5568/08"]' ? null
    : selector === '#sug-cases .tag > i.b-icon.add' ? null : selector === '#sug-cases' ? null : null;
  await assert.rejects(kad.runSearch(missing.doc, CASE, quickOptions()), e => e.code === 'search-controls' && /controls did not become ready/.test(e.message));
  assert.equal(missing.button.clicks, 0);
});

test('runSearch refuses cached exact row despite unrelated row and old count', async () => {
  const doc = makeDoc({ bodyText: 'Найдено 1 дело' });
  const cached = row(doc, CASE, [link(doc, CASE, CARD)]);
  doc.querySelectorAll = selector => selector === 'tr, [role=row]' ? [cached] : [];
  const fixture = searchDoc({ initialCount: 1, prompt: false, initialRow: cached,
    clickBehavior: ({ doc, setRows }) => { setRows([cached, row(doc, 'А99-12345/2098')]); doc.body.innerText = 'Найдено 1 дело'; } });
  await assert.rejects(kad.runSearch(fixture.doc, CASE, quickOptions()), e => e.code === 'timeout');
});

test('runSearch reports changed completed zero and fails unchanged timeout distinctly', async () => {
  const zero = searchDoc({ clickBehavior: ({ doc, setRows }) => { setRows([]); doc.body.innerText = 'Найдено 0 дел'; } });
  assert.deepEqual(await kad.runSearch(zero.doc, CASE, quickOptions()), { state: 'no-results', resultCount: 0, links: [] });
  const unchanged = searchDoc({ clickBehavior: () => {} });
  await assert.rejects(kad.runSearch(unchanged.doc, CASE, quickOptions()), e => e.code === 'timeout' && /state did not change/.test(e.message));
});

test('runSearch stops on visible rate limit, explicit WebAssembly failure, and non-unique result count', async () => {
  const limited = searchDoc({ clickBehavior: ({ doc }) => { doc.body.innerText = 'Ошибка 429'; } });
  await assert.rejects(kad.runSearch(limited.doc, CASE, quickOptions()), e => e.code === 'rate-limited');

  const wasm = searchDoc({ clickBehavior: ({ doc }) => {
    doc.defaultView.dispatch('error', { filename: 'wasm_bg.wasm', message: 'runtime error' });
  } });
  await assert.rejects(kad.runSearch(wasm.doc, CASE, quickOptions()), e => e.code === 'wasm-error');

  const ambiguous = searchDoc({ clickBehavior: ({ doc, setRows, committedCase }) => {
    setRows([row(doc, committedCase, [link(doc, committedCase, CARD)])]);
    doc.body.innerText = 'Найдено 2 дела';
  } });
  const result = await kad.runSearch(ambiguous.doc, CASE, quickOptions());
  assert.equal(result.state, 'ambiguous');
  assert.equal(result.resultCount, 2);
  assert.deepEqual(result.links, []);
});

test('a page-owned WebAssembly failure stops the isolated helper before search', async () => {
  const { doc } = searchDoc();
  const attributes = new Set();
  doc.documentElement = {
    hasAttribute: name => attributes.has(name),
    setAttribute: name => attributes.add(name),
  };
  const handlers = {};
  runInNewContext(readFileSync(new URL('../browser-extension/kad-helper/kad-runtime.js', import.meta.url), 'utf8'), {
    location: { pathname: '/' }, document: doc, WebAssembly,
    window: { addEventListener: (type, handler) => { handlers[type] = handler; } },
  });
  handlers.unhandledrejection({ reason: new Error('an unrelated page error') });
  assert.equal(kad.inspectPage(doc).state, 'ok');
  handlers.unhandledrejection({ reason: new WebAssembly.RuntimeError('unreachable') });
  await assert.rejects(kad.runSearch(doc, CASE, quickOptions()), error => error.code === 'wasm-error');
});

test('a bare gateway error stops before search or chronology clicks', async () => {
  const gateway = makeDoc({
    title: '503 Service Unavailable',
    bodyText: 'No server is available to handle this request.',
  });
  let time = 0;
  const clock = { timeoutMs: 1000, pollIntervalMs: 1, settleMs: 50, now: () => time, sleep: async ms => { time += ms; } };
  await assert.rejects(kad.runSearch(gateway, CASE, clock), error => error.code === 'gateway-unavailable');
  assert.equal(time, 0);
  const card = makeDoc({ href: CARD, title: '502 Bad Gateway', bodyText: '502 Bad Gateway' });
  time = 0;
  await assert.rejects(kad.runCard(card, CASE, { ...clock, cardUrl: CARD }), error => error.code === 'gateway-unavailable');
  assert.equal(time, 0);
});

test('a gateway error after Find is not treated as a reloadable page', async () => {
  const fixture = searchDoc({ clickBehavior: ({ doc }) => {
    doc.title = '503 Service Unavailable';
    doc.body.innerText = 'No server is available to handle this request.';
    doc.querySelector = () => null;
  } });
  await assert.rejects(kad.runSearch(fixture.doc, CASE, quickOptions()), error => error.code === 'gateway-after-submit');
  assert.equal(fixture.button.clicks, 1);
  assert.equal(fixture.add.clicks, 1);
});

test('gateway text on the KAD shell is ignored, and access checks still win', async () => {
  for (const phrase of [
    { title: '503 Service Unavailable', body: '' },
    { title: '', body: 'No server is available to handle this request.' },
    { title: '504 Gateway Time-out', body: '' },
    { title: '', body: 'Сайт временно недоступен' },
    { title: '', body: 'Service Temporarily Unavailable' },
  ]) {
    assert.equal(
      kad.inspectPage(makeDoc({ title: phrase.title, bodyText: phrase.body })).state,
      'gateway-unavailable',
      phrase.title || phrase.body,
    );
  }
  const shell = makeDoc({
    title: '503 Service Unavailable',
    bodyText: 'No server is available to handle this request.',
    selectors: { 'input[placeholder="например, А50-5568/08"]': new Element('номер') },
  });
  assert.equal(kad.inspectPage(shell).state, 'ok');
  await assert.rejects(kad.runSearch(shell, CASE, quickOptions()), error => error.code === 'search-controls');
  assert.equal(kad.inspectPage(makeDoc({ title: '503 Service Unavailable', bodyText: 'Проверка, что вы не робот' })).state, 'challenge');
  assert.equal(kad.inspectPage(makeDoc({ title: '503 Service Unavailable', bodyText: 'Ошибка 429' })).state, 'rate-limited');
  const helper = new Element('', { id: 'sro-kad-helper' });
  const hidden = makeDoc({ bodyText: 'Обычная страница' });
  helper.ownerDocument = hidden;
  hidden.body.attrs.textEntries = [
    { nodeValue: 'Обычная страница', parentElement: hidden.body },
    { nodeValue: '503 Service Unavailable', parentElement: helper },
  ];
  assert.equal(kad.inspectPage(hidden).state, 'ok');
});

test('challenge and rate-limit are classified from site content, helper overlay ignored', () => {
  const challenge = makeDoc({ bodyText: 'Сайт сообщает: доступ ограничен' });
  assert.equal(kad.inspectPage(challenge).state, 'challenge');
  const limited = makeDoc({ bodyText: 'Ошибка 429' });
  assert.equal(kad.inspectPage(limited).state, 'rate-limited');
  const clean = makeDoc({ bodyText: 'Судебная карточка', selectors: {} });
  clean.body.attrs.helperText = 'CAPTCHA';
  const helper = new Element('', { id: 'sro-kad-helper' }); helper.ownerDocument = clean;
  clean.body.attrs.textEntries = [
    { nodeValue: 'Судебная карточка', parentElement: clean.body },
    { nodeValue: 'CAPTCHA', parentElement: helper },
  ];
  assert.equal(kad.inspectPage(clean).state, 'ok');
});

test('inspectPage rejects userinfo and classifies only rendered visible site text', () => {
  const credentialed = makeDoc({ href: 'https://user@kad.arbitr.ru/' });
  assert.equal(kad.inspectPage(credentialed).state, 'unsafe-navigation');
  const hidden = makeDoc({ bodyText: 'Обычная страница' });
  const hiddenNode = new Element();
  hiddenNode.ownerDocument = hidden;
  hidden.defaultView.getComputedStyle = node => node === hiddenNode
    ? { display: 'none', visibility: 'hidden', opacity: '0' }
    : { display: 'block', visibility: 'visible', opacity: '1' };
  hidden.body.attrs.textEntries = [
    { nodeValue: 'Обычная страница', parentElement: hidden.body },
    { nodeValue: 'CAPTCHA', parentElement: hiddenNode },
  ];
  assert.equal(kad.inspectPage(hidden).state, 'ok');
});

test('script failures are generic unless evidence explicitly identifies WebAssembly', () => {
  const doc = makeDoc();
  assert.equal(kad.inspectPage(doc, ['javascript']).state, 'script-error');
  assert.equal(kad.inspectPage(doc, ['wasm']).state, 'wasm-error');
});

test('runCard expands the matching chronology plus and returns only its PDF candidates', async () => {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: `${CASE}\nЭлектронное дело` });
  const heading = new Element(`${CASE} · Арбитражный суд`); heading.ownerDocument = doc;
  const pdf1 = link(doc, 'О принятии заявления.pdf', pdfUrl());
  const pdf2 = link(doc, 'Другой акт.pdf', pdfUrl(CARD_ID, '99999999-8888-7777-6666-555555555555', 'act-2.pdf'));
  const section = chronology(doc, CASE, [pdf1, pdf2]);
  const irrelevant = chronology(doc, 'А99-12345/2098', [link(doc, 'Чужой акт.pdf', pdfUrl())], true);
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [section.header, irrelevant.header]
      : selector === 'a' ? [pdf1, pdf2] : [];
  const result = await kad.runCard(doc, CASE, { ...quickOptions(), cardUrl: CARD });
  assert.equal(result.state, 'candidates');
  assert.equal(result.candidates.length, 2);
  assert.equal(result.selectionRequired, true);
  assert.equal(section.toggle.clicks, 1);
  assert.equal(irrelevant.toggle.clicks, 0);
});

test('direct card verifies the docket and derives the UUID independently of the PDF', async () => {
  const href = 'https://kad.arbitr.ru/Card?number=' + encodeURI(CASE);
  const doc = makeDoc({href, title: CASE, bodyText: CASE});
  const heading = new Element(CASE); heading.ownerDocument = doc;
  const candidate = link(doc, 'Определение.pdf', pdfUrl());
  const section = chronology(doc, CASE, [candidate], true);
  const print = link(doc, 'Печать', CARD.replace('/Card/', '/PrintCard/'));
  const calendar = link(doc, 'Дата', 'https://kad.arbitr.ru/Calendar/CalendarExport?caseId=' + CARD_ID);
  const controls = [print, calendar];
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [section.header]
    : selector.includes('/PrintCard/') ? controls : selector === 'a' ? [candidate] : [];
  const result = await kad.runCard(doc, CASE, quickOptions());
  assert.equal(result.cardUrl, CARD);
  assert.equal(result.candidates[0].href, pdfUrl());
  assert.equal(section.toggle.clicks, 0);
  doc.title = 'А99-1/2099';
  assert.deepEqual(kad.collectOpenChronologyCandidates(doc, CASE, CARD), []);
  doc.title = CASE;
  doc.location.href = href + '&number=' + encodeURI(CASE);
  assert.deepEqual(kad.collectOpenChronologyCandidates(doc, CASE, CARD), []);
  doc.location.href = href;
  calendar.href = calendar.href.replace(CARD_ID, DOC_ID);
  await assert.rejects(kad.runCard(doc, CASE, quickOptions()), e => e.code === 'card-identity');
  controls.length = 0;
  await assert.rejects(kad.runCard(doc, CASE, quickOptions()), e => e.code === 'card-identity');
  doc.title = 'Доступ к сервису ограничен';
  await assert.rejects(kad.runCard(doc, CASE, quickOptions()), e => e.code === 'challenge');
});

test('runCard leaves an already expanded matching chronology alone', async () => {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: `${CASE}\nЭлектронное дело` });
  const heading = new Element(CASE); heading.ownerDocument = doc;
  const candidate = link(doc, 'Определение.pdf', pdfUrl());
  const section = chronology(doc, CASE, [candidate], true);
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [section.header] : selector === 'a' ? [candidate] : [];
  const result = await kad.runCard(doc, CASE, { ...quickOptions(), cardUrl: CARD });
  assert.equal(result.candidates.length, 1);
  assert.equal(section.toggle.clicks, 0);
});

function pagedChronology(dates, {loadRows = true, clearRows = false, initialDelay = 0, pagesWithoutPdf = []} = {}) {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: CASE });
  const heading = new Element(CASE);
  let time = 0, page = 1, loaded = initialDelay ? 0 : 1, readyAt = initialDelay;
  const clicks = [];
  const rows = [];
  const links = dates.map((date, index) => {
    const candidate = link(doc, `Act ${index + 1}`, pdfUrl(CARD_ID, DOC_ID, `page-${index + 1}.pdf`));
    const event = new Element(candidate.innerText, {'data-date': date});
    event.querySelector = () => null;
    candidate.closest = selector => selector === '.js-chrono-item' ? event : null;
    rows.push(event);
    return candidate;
  });
  const section = chronology(doc, CASE, [], true);
  const pager = new Element();
  pager.querySelectorAll = selector => selector === '.js-chrono-pagination-pager-item[data-page_num]' ? controls : [];
  const controls = dates.map((_, index) => {
    const number = index + 1;
    const node = new Element(String(number), {'data-page_num': String(number)});
    node.classList = {contains: name => name === 'js-chrono-pagination-pager-item--active' && page === number};
    node.click = () => {
      clicks.push(number);
      page = number;
      if (clearRows) loaded = 0;
      readyAt = time + 3;
    };
    return node;
  });
  section.items.querySelectorAll = selector => {
    if (selector === '.js-chrono-pagination') return [pager];
    if (!loaded) return [];
    if (selector === 'a') return pagesWithoutPdf.includes(loaded) ? [] : [links[loaded - 1]];
    if (selector === '.js-chrono-items-wrapper .js-chrono-item') return [rows[loaded - 1]];
    return [];
  };
  if (clearRows || initialDelay) {
    const headerResult = link(doc, 'Persistent result', pdfUrl(CARD_ID, DOC_ID, 'A99-12345-2099_20240301_Result.pdf'));
    const headerDate = new Element('01.03.2024');
    const original = section.header.querySelectorAll;
    section.header.querySelectorAll = selector => selector === '.b-case-result > a' ? [headerResult]
      : selector === '.b-reg-date' ? [headerDate] : original(selector);
  }
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [section.header] : [];
  const options = { ...quickOptions(), cardUrl: CARD, timeoutMs: 35, now: () => time, sleep: async ms => {
    time += ms;
    if (loadRows && time >= readyAt) loaded = page;
  } };
  return {doc, options, links, clicks};
}

test('runCard follows older chronology pages only until the exact date is visible', async () => {
  const {doc, options, links, clicks} = pagedChronology(['29.02.2024', '28.02.2024', '27.02.2024', '26.02.2024']);
  const result = await kad.runCard(doc, CASE, {...options, requestedDate: '2024-02-27'});
  assert.deepEqual(clicks, [2, 3]);
  assert.deepEqual(result.candidates.map(item => item.href), [links[2].href]);
  assert.equal(result.selectionRequired, true);
  assert.equal(result.inventoryComplete, false);
  assert.equal(result.chronologyPage, 3);
});

test('chronology pagination never exports rows left stale by an unconfirmed transition', async () => {
  const {doc, options, clicks} = pagedChronology(['29.02.2024', '28.02.2024'], {loadRows: false});
  await assert.rejects(kad.runCard(doc, CASE, {...options, requestedDate: '2024-02-28'}),
    error => error.code === 'documents-timeout');
  assert.deepEqual(clicks, [2]);
});

test('a dated chronology page without PDFs does not hide an older act', async () => {
  const {doc, options, links, clicks} = pagedChronology(['29.02.2024', '28.02.2024', '27.02.2024'], {
    pagesWithoutPdf: [1, 2],
  });
  const result = await kad.runCard(doc, CASE, {...options, requestedDate: '2024-02-27'});
  assert.deepEqual(clicks, [2, 3]);
  assert.deepEqual(result.candidates.map(item => item.href), [links[2].href]);
  assert.equal(result.chronologyPage, 3);
});

test('a persistent header PDF cannot stand in for rows loading on a new page', async () => {
  const {doc, options, links, clicks} = pagedChronology(['29.02.2024', '28.02.2024', '27.02.2024'], {clearRows: true});
  const result = await kad.runCard(doc, CASE, {...options, requestedDate: '2024-02-28'});
  assert.deepEqual(clicks, [2]);
  assert.equal(result.chronologyPage, 2);
  assert.equal(result.candidates.find(item => item.actDate === '2024-02-28')?.href, links[1].href);
});

test('a result header does not replace the first page while its event rows load', async () => {
  const {doc, options, links, clicks} = pagedChronology(['29.02.2024', '28.02.2024'], {initialDelay: 5});
  const result = await kad.runCard(doc, CASE, {...options, requestedDate: '2024-02-29'});
  assert.deepEqual(clicks, []);
  assert.equal(result.chronologyPage, 1);
  assert.equal(result.candidates.find(item => item.actDate === '2024-02-29')?.href, links[0].href);
});

test('a later matching section with the only pager must load before offering all matching acts', async () => {
  const {doc, options, links, clicks} = pagedChronology(['29.02.2024', '28.02.2024'], {initialDelay: 5});
  const other = link(doc, 'Other matching act', pdfUrl(CARD_ID, DOC_ID, 'other.pdf'));
  const event = new Element('', {'data-date': '29.02.2024'});
  event.querySelector = () => null;
  other.closest = () => event;
  const earlier = chronology(doc, CASE, [other], true);
  const original = doc.querySelectorAll;
  doc.querySelectorAll = selector => selector === '.b-chrono-item-header'
    ? [earlier.header, ...original(selector)] : original(selector);
  const result = await kad.runCard(doc, CASE, {...options, requestedDate: '2024-02-29'});
  assert.deepEqual(result.candidates.filter(c => c.actDate === '2024-02-29').map(c => c.href),
    [other.href, links[0].href]);
  assert.equal(result.selectionRequired, true);
  assert.equal(result.chronologyPage, 1);
  assert.equal(kad.currentChronologyPage(doc, CASE), 1);
  assert.deepEqual(clicks, []);
  event.attrs['data-date'] = '27.02.2024';
  const older = await kad.runCard(doc, CASE, {...options, requestedDate: '2024-02-28'});
  assert.deepEqual(clicks, [2]);
  assert.equal(older.chronologyPage, 2);
  assert.equal(kad.currentChronologyPage(doc, CASE), 2);
  assert.deepEqual(older.candidates.filter(c => c.actDate === '2024-02-28').map(c => c.href), [links[1].href]);
});

test('chronology pagination is capped and requires a day earlier than the current page', async () => {
  const dates = ['29.02.2024', '28.02.2024', '27.02.2024', '26.02.2024', '25.02.2024'];
  const missingOld = pagedChronology(dates);
  const result = await kad.runCard(missingOld.doc, CASE, {...missingOld.options, requestedDate: '2024-02-25'});
  assert.deepEqual(missingOld.clicks, [2, 3, 4]);
  assert.equal(result.candidates[0].actDate, '2024-02-26');

  const missingRecent = pagedChronology(dates);
  await kad.runCard(missingRecent.doc, CASE, {...missingRecent.options, requestedDate: '2024-03-01'});
  assert.deepEqual(missingRecent.clicks, []);
});

test('runCard offers the visible result PDF at the matching instance header date', async () => {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: CASE });
  const heading = new Element(CASE);
  const later = link(doc, 'Later event', pdfUrl());
  const section = chronology(doc, CASE, [later], true);
  const result = link(doc, 'Decision', pdfUrl(CARD_ID, '99999999-8888-7777-6666-555555555555',
    'A99-12345-2099_20240229_Decision.pdf'));
  const date = new Element('29.02.2024');
  const unrelated = chronology(doc, 'А99-12345/2098', [], true);
  const unrelatedResult = link(doc, 'Unrelated result', pdfUrl(CARD_ID, 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
    'A99-12345-2099_20240229_Other.pdf'));
  for (const [scope, candidate] of [[section, result], [unrelated, unrelatedResult]]) {
    const original = scope.header.querySelectorAll;
    scope.header.querySelectorAll = selector => selector === '.b-case-result > a' ? [candidate]
      : selector === '.b-reg-date' ? [date] : original(selector);
  }
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [section.header, unrelated.header] : [];

  const inventory = await kad.runCard(doc, CASE, { ...quickOptions(), cardUrl: CARD });
  assert.equal(inventory.selectionRequired, true);
  assert.deepEqual(inventory.candidates.map(item => [item.href, item.actDate]), [
    [later.href, undefined], [result.href, '2024-02-29'],
  ]);
  assert.deepEqual(kad.collectOpenChronologyCandidates(doc, CASE, CARD), inventory.candidates);
  section.items.hidden = true;
  assert.equal(kad.collectOpenChronologyCandidates(doc, CASE, CARD), null);
  section.items.hidden = false;

  date.innerText = '';
  assert.deepEqual(kad.collectOpenChronologyCandidates(doc, CASE, CARD).map(item => item.href), [later.href]);
  date.innerText = '29.02.2024';

  for (const filename of ['A99-12345-2099_20240228_Decision.pdf', 'A99-12345-2098_20240229_Decision.pdf']) {
    result.href = pdfUrl(CARD_ID, '99999999-8888-7777-6666-555555555555', filename);
    const mismatched = await kad.runCard(doc, CASE, { ...quickOptions(), cardUrl: CARD });
    assert.deepEqual(mismatched.candidates.map(item => item.href), [later.href]);
  }
  section.label.hidden = true;
  const visibleForeignDocket = new Element('А99-12345/2098');
  const original = section.header.querySelectorAll;
  section.header.querySelectorAll = selector => selector === '.b-case-instance-number'
    ? [section.label, visibleForeignDocket] : original(selector);
  assert.equal(kad.collectOpenChronologyCandidates(doc, CASE, CARD), null);
});

test('runCard waits for the PDF inventory to settle before deciding whether selection is needed', async () => {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: CASE });
  const heading = new Element(CASE); heading.ownerDocument = doc;
  const pdfs = [link(doc, 'Synthetic first act', pdfUrl())];
  const section = chronology(doc, CASE, pdfs, true);
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [section.header] : [];
  let time = 0;
  const result = await kad.runCard(doc, CASE, {
    ...quickOptions(), candidateSettleMs: 3, now: () => time,
    sleep: async ms => {
      time += ms;
      if (time === 2) pdfs.push(link(doc, 'Synthetic second act', pdfUrl(CARD_ID, '99999999-8888-7777-6666-555555555555', 'second.pdf')));
    },
  });
  assert.equal(result.candidates.length, 2);
  assert.equal(result.selectionRequired, true);
  assert.ok(time >= 5);
});

test('runCard waits for card readiness before clicking chronology plus', async () => {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: `${CASE}\nЭлектронное дело` });
  doc.readyState = 'loading';
  const heading = new Element(CASE); heading.ownerDocument = doc;
  const section = chronology(doc, CASE, [link(doc, 'Определение.pdf', pdfUrl())]);
  let clickAt = null;
  section.toggle.click = () => { section.toggle.clicks++; clickAt = time; section.header.className += ' b-chrono-item-header-expanded'; };
  let time = 0;
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [section.header]
      : selector === 'a' ? section.items.querySelectorAll('a') : [];
  const result = await kad.runCard(doc, CASE, {
    cardUrl: CARD, timeoutMs: 20, pollIntervalMs: 1, settleMs: 2, candidateSettleMs: 0,
    now: () => time,
    sleep: async ms => { time += ms; if (time >= 3) doc.readyState = 'interactive'; },
  });
  assert.equal(result.state, 'candidates');
  assert.ok(clickAt >= 4, `chronology clicked before readiness: ${clickAt}`);
  assert.equal(section.toggle.clicks, 1);
});

test('runCard does not click electronic-case controls or mismatched chronology', async () => {
  const mismatch = makeDoc({ href: CARD, title: 'А99-12345/2098', bodyText: 'Электронное дело' });
  mismatch.querySelectorAll = () => [];
  await assert.rejects(kad.runCard(mismatch, CASE, { ...quickOptions(), cardUrl: CARD }), e => e.code === 'card-identity');

  const doc = makeDoc({ href: CARD, title: CASE, bodyText: `${CASE} Электронное дело` });
  const heading = new Element(CASE); heading.ownerDocument = doc;
  const otherSection = chronology(doc, 'А99-12345/2098');
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [otherSection.header] : [];
  await assert.rejects(kad.runCard(doc, CASE, { ...quickOptions(), cardUrl: CARD }), e => e.code === 'card-chronology');
  assert.equal(otherSection.toggle.clicks, 0);
});

test('PDF candidates must carry the current card UUID in the observed public path and are deduplicated', () => {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: `${CASE} Электронное дело` });
  const heading = new Element(CASE);
  const longLabel = 'Наименование документа '.repeat(30).trim();
  const matching = link(doc, longLabel, pdfUrl());
  const duplicate = link(doc, 'Дублирующийся элемент', pdfUrl());
  const wrongCard = link(doc, 'wrong card', pdfUrl('99999999-8888-7777-6666-555555555555'));
  const generic = link(doc, 'document.pdf', 'https://kad.arbitr.ru/Document/document.pdf');
  const queried = link(doc, 'query pdf', `${pdfUrl()}?download=1`);
  const credentialed = link(doc, 'userinfo pdf', `https://user@kad.arbitr.ru/Kad/PdfDocument/${CARD_ID}/${DOC_ID}/act.pdf`);
  const fragmented = link(doc, 'fragment pdf', `${pdfUrl()}#preview`);
  const alternatePort = link(doc, 'alternate port', `https://kad.arbitr.ru:444/Kad/PdfDocument/${CARD_ID}/${DOC_ID}/act.pdf`);
  const helper = new Element('helper', { id: 'sro-kad-helper' });
  const panelLink = link(doc, 'panel pdf', pdfUrl(CARD_ID, 'bbbbbbbb-cccc-dddd-eeee-ffffffffffff', 'panel.pdf'));
  panelLink.parentElement = helper;
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === 'a' ? [matching, duplicate, wrongCard, generic, queried, credentialed, fragmented, alternatePort, panelLink] : [];
  const candidates = kad.collectPdfCandidates(doc, CASE, CARD);
  assert.equal(candidates.length, 1);
  assert.equal(candidates[0].href, pdfUrl());
  assert.equal(candidates[0].label, longLabel);
  assert.equal(candidates[0].cardId, CARD_ID);
});

test('PDF candidate dates come from their nearest chronology event and conflicts remain unknown', () => {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: `${CASE} Электронное дело` });
  const heading = new Element(CASE); heading.ownerDocument = doc;
  const validRow = new Element('', {'data-date': '29.02.2024'});
  validRow.ownerDocument = doc;
  validRow.querySelector = selector => selector === '.case-date' ? new Element('29.02.2024') : null;
  const dated = link(doc, 'Synthetic leap-day act.pdf', pdfUrl());
  dated.closest = selector => selector === '.js-chrono-item' ? validRow : null;

  const conflictingRow = new Element('', {'data-date': '29.02.2024'});
  conflictingRow.ownerDocument = doc;
  conflictingRow.querySelector = selector => selector === '.case-date' ? new Element('01.03.2024') : null;
  const conflict = link(doc, 'Synthetic conflicting date.pdf', pdfUrl(CARD_ID,
    'bbbbbbbb-cccc-dddd-eeee-ffffffffffff', 'conflict.pdf'));
  conflict.closest = selector => selector === '.js-chrono-item' ? conflictingRow : null;

  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === 'a' ? [dated, conflict] : [];
  const candidates = kad.collectPdfCandidates(doc, CASE, CARD);
  assert.equal(candidates.length, 2);
  assert.equal(candidates[0].actDate, '2024-02-29');
  assert.equal(Object.hasOwn(candidates[1], 'actDate'), false);
});

test('PDF candidate limits fail safely instead of truncating or silently overflowing', () => {
  const doc = makeDoc({ href: CARD, title: CASE, bodyText: `${CASE} Электронное дело` });
  const heading = new Element(CASE);
  const tooLong = link(doc, 'x'.repeat(2001), pdfUrl());
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === 'a' ? [tooLong] : [];
  assert.throws(() => kad.collectPdfCandidates(doc, CASE, CARD), e => e.code === 'candidate-label-too-long');
  const many = Array.from({ length: 101 }, (_, index) => link(doc, `Act ${index}`, pdfUrl(CARD_ID,
    `${String(index + 1).padStart(8, '0')}-bbbb-cccc-dddd-eeeeeeeeeeee`, `act-${index}.pdf`)));
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === 'a' ? many : [];
  assert.throws(() => kad.collectPdfCandidates(doc, CASE, CARD), e => e.code === 'candidate-limit');

  const unlabeled = link(doc, '', pdfUrl(CARD_ID, DOC_ID, 'unlabeled.pdf'));
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === 'a' ? [unlabeled] : [];
  assert.throws(() => kad.collectPdfCandidates(doc, CASE, CARD), e => e.code === 'candidate-label-missing');
});

test('runCard rejects mismatched identity and reports bounded candidate timeout', async () => {
  const mismatch = makeDoc({ href: CARD, title: 'А99-12345/2098', bodyText: 'Электронное дело' });
  mismatch.querySelectorAll = () => [];
  await assert.rejects(kad.runCard(mismatch, CASE, { ...quickOptions(), cardUrl: CARD }), e => e.code === 'card-identity');

  const doc = makeDoc({ href: CARD, title: CASE, bodyText: `${CASE} Электронное дело` });
  const heading = new Element(CASE); heading.ownerDocument = doc;
  const section = chronology(doc, CASE, []);
  doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
    : selector === '.b-chrono-item-header' ? [section.header] : [];
  await assert.rejects(kad.runCard(doc, CASE, { ...quickOptions(), cardUrl: CARD }), e => e.code === 'documents-timeout' && /no visible public PDF/i.test(e.message));
});

test('runSearch honors AbortSignal with a safe classified error', async () => {
  const fixture = searchDoc({ clickBehavior: () => {} });
  const controller = new AbortController(); controller.abort();
  await assert.rejects(kad.runSearch(fixture.doc, CASE, { ...quickOptions(), signal: controller.signal }), e => e.code === 'aborted');
});


test('inactive-tab placeholder state is finalized before the single filter click', async () => {
  const fixture = searchDoc({clickBehavior: ({doc, setRows, setBody}) => {
    setRows([row(doc, CASE, [link(doc, CASE, CARD)])]);
    setBody('Найдено 1 дело');
  }});
  let placeholder = true;
  fixture.input.focus = () => {}; // Inactive browser tab: no focus event.
  fixture.input.addEventListener('blur', () => { placeholder = !fixture.input.value; });
  const click = fixture.add.click;
  fixture.add.click = () => { assert.equal(placeholder, false); click(); };
  const result = await kad.runSearch(fixture.doc, CASE, quickOptions());
  assert.equal(result.state, 'matched');
  assert.equal(fixture.add.clicks, 1);
  assert.equal(fixture.button.clicks, 1);
});

test('undated searches advance past empty pages and stop at the first page with a PDF', async () => {
  const {doc, options, links, clicks} = pagedChronology(['29.02.2024', '28.02.2024', '27.02.2024'], {
    pagesWithoutPdf: [1],
  });
  const result = await kad.runCard(doc, CASE, {...options, requestedDate: null});
  assert.deepEqual(clicks, [2]);
  assert.equal(result.chronologyPage, 2);
  assert.deepEqual(result.candidates.map(item => item.href), [links[1].href]);
  assert.equal(result.inventoryComplete, false);
});

test('selective chronology leaves other instances closed only for an explicit choice', async () => {
  for (const inspectSingle of [false, true]) {
    const doc = makeDoc({href: CARD, title: CASE, bodyText: CASE});
    const first = chronology(doc, CASE, [link(doc, 'First act', pdfUrl())]);
    const second = chronology(doc, CASE, [link(doc, 'Other act', pdfUrl(CARD_ID, DOC_ID, 'other.pdf'))]);
    const heading = new Element(CASE);
    heading.ownerDocument = doc;
    doc.querySelectorAll = selector => selector === 'h1, h2, h3, h4, [role=heading]' ? [heading]
      : selector === '.b-chrono-item-header' ? [first.header, second.header] : [];
    const result = await kad.runCard(doc, CASE, {...quickOptions(), selective: true, inspectSingle});
    assert.equal(first.toggle.clicks, 1);
    assert.equal(second.toggle.clicks, Number(inspectSingle));
    assert.equal(!!result.moreInstances, !inspectSingle);
    assert.equal(result.candidates.length, inspectSingle ? 2 : 1);
    const all = await kad.runCard(doc, CASE, quickOptions());
    assert.equal(all.candidates.length, 2);
    assert.equal(first.toggle.clicks, 1);
    assert.equal(second.toggle.clicks, 1);
  }
});

test('selective chronology keeps looking when the visible date does not match', async () => {
  for (const date of ['2024-02-29', '2024-02-28']) {
    const {doc, options} = pagedChronology(['29.02.2024']);
    const other = link(doc, 'Other matching act', pdfUrl(CARD_ID, DOC_ID, 'other.pdf'));
    const event = new Element('', {'data-date': '28.02.2024'});
    event.querySelector = () => null;
    other.closest = () => event;
    const extra = chronology(doc, CASE, [other]);
    const original = doc.querySelectorAll;
    doc.querySelectorAll = selector => selector === '.b-chrono-item-header'
      ? [...original(selector), extra.header] : original(selector);
    const result = await kad.runCard(doc, CASE, {...options, requestedDate: date, selective: true});
    assert.equal(extra.toggle.clicks, Number(date === '2024-02-28'));
    assert.ok(result.candidates.some(item => item.actDate === date));
    assert.equal(!!result.moreInstances, date === '2024-02-29');
  }
});
