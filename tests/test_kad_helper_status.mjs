import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';
import vm from 'node:vm';

const source = await readFile(new URL('../app/web/static/kad-helper-status.js', import.meta.url), 'utf8');

class StoreLink {
  closest(selector) { return selector === '[data-kad-store-link]' ? this : null; }
}

function harness({store = true, recovery = false} = {}) {
  const events = new Map();
  const status = {dataset: {state: 'checking'}, textContent: ''};
  const note = {hidden: false};
  const link = new StoreLink();
  const install = {
    hidden: true,
    querySelector() { return store ? link : null; },
    addEventListener(name, handler) { events.set(name, handler); },
  };
  let observer;
  let reloads = 0;
  const document = {
    visibilityState: 'visible',
    addEventListener(name, handler) { events.set(name, handler); },
    querySelector(selector) {
      if (selector === '#kad-browser-status') return status;
      if (selector === '.kad-background-note') return note;
      if (selector === '#kad-helper-install') return install;
      if (selector === '#kad-receipt-recovery:not([hidden])' && recovery) return {};
      return null;
    },
  };
  class MutationObserver {
    constructor(callback) { observer = callback; }
    observe() {}
  }
  vm.runInNewContext(source, {
    document, Element: StoreLink, MutationObserver,
    location: {reload() { reloads += 1; }},
  }, {filename: 'kad-helper-status.js'});
  return {
    status, install, events, note,
    setState(state, text = '') {
      status.dataset.state = state;
      status.textContent = text;
      observer();
    },
    visitStore() {
      events.get('click')({target: link});
      document.visibilityState = 'hidden';
      events.get('visibilitychange')();
      document.visibilityState = 'visible';
      events.get('visibilitychange')();
    },
    get reloads() { return reloads; },
  };
}

test('legacy MIME failure offers the already downloaded file only before import', () => {
  const legacy = 'КАД вернул документ с неожиданным типом содержимого. Распознавание не запущено.';
  const h = harness();
  h.setState('ready', legacy);
  assert.match(h.status.textContent, /загрузки браузера.*откройте выбранный акт в КАД.*Загрузите PDF/);
  assert.equal(h.note.hidden, true);
  h.setState('ready', 'Получаю PDF');
  assert.equal(h.note.hidden, false);
  const pending = harness({recovery: true});
  pending.setState('ready', legacy);
  assert.equal(pending.status.textContent, legacy);
});

test('the direct install link is offered only when search cannot connect', () => {
  const h = harness();
  assert.equal(h.install.hidden, true);
  h.setState('unavailable');
  assert.equal(h.install.hidden, false);
  for (const state of ['permission', 'ready']) {
    h.setState(state, 'Bridge status');
    assert.equal(h.install.hidden, true);
    assert.equal(h.status.textContent, 'Bridge status');
  }
});

test('return from the store rechecks a clean search page once', () => {
  const h = harness();
  h.setState('unavailable');
  h.visitStore();
  assert.equal(h.reloads, 1);
  h.events.get('visibilitychange')();
  assert.equal(h.reloads, 1);
});

test('return from the store leaves entered search and upload inputs in place', () => {
  for (const event of ['input', 'change', 'paste', 'drop', 'submit']) {
    const h = harness();
    h.setState('unavailable');
    h.events.get(event)();
    h.visitStore();
    assert.equal(h.reloads, 0);
    assert.match(h.status.textContent, /После установки обновите страницу/);
  }
});

test('return from the store leaves receipt recovery in place', () => {
  const h = harness({recovery: true});
  h.setState('unavailable', 'Проверьте приём ранее отправленного PDF');
  h.visitStore();
  assert.equal(h.reloads, 0);
  assert.match(h.status.textContent, /Проверьте приём/);
});

test('local build download needs no store navigation tracking', () => {
  const h = harness({store: false});
  h.setState('unavailable');
  assert.equal(h.install.hidden, false);
  assert.equal(h.events.has('visibilitychange'), false);
});
