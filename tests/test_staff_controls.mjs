import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import test from "node:test";

test("failed source image preview gives staff a safe original-download fallback", async () => {
  class Element {
    constructor() {
      this.attributes = {};
    }

    closest() {
      return null;
    }

    setAttribute(name, value) {
      this.attributes[name] = value;
    }
  }

  class HTMLImageElement extends Element {
    constructor() {
      super();
      this.id = "source-image";
      this.replacement = null;
    }

    closest(selector) {
      return selector === ".image-preview-viewport" ? viewport : null;
    }

    replaceWith(element) {
      this.replacement = element;
    }
  }

  const listeners = {};
  const viewport = new Element();
  const image = new HTMLImageElement();
  const document = {
    addEventListener(name, listener, capture) {
      listeners[name] = { listener, capture };
    },
    getElementById(id) {
      return id === "source-image" ? image : null;
    },
    querySelectorAll() {
      return [];
    },
    createElement(tag) {
      assert.equal(tag, "p");
      return new Element();
    },
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, {
    document, Element, HTMLImageElement, Event,
    window: { addEventListener() {} },
  });

  assert.equal(listeners.error.capture, true);
  listeners.error.listener({ target: image });
  assert.equal(image.replacement.className, "field-warning");
  assert.equal(image.replacement.attributes.role, "status");
  assert.match(image.replacement.textContent, /Скачайте оригинал выше/);
});

test("registration omission note follows the employee correction", async () => {
  const input = new EventTarget();
  input.value = "";
  const form = { elements: { namedItem: name => name === "address" ? input : null } };
  const note = { closest: selector => selector === "form" ? form : null };
  const document = {
    addEventListener() {},
    getElementById() { return null; },
    querySelectorAll: selector => selector === "[data-address-omission]" ? [note] : [],
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, { document, window: { addEventListener() {} } });
  assert.equal(note.hidden, false);
  input.value = "г. Примерск, д. 1";
  input.dispatchEvent(new Event("input"));
  assert.equal(note.hidden, true);
  input.value = "  ";
  input.dispatchEvent(new Event("input"));
  assert.equal(note.hidden, false);
});

test("assignment edit warns before leaving changed values, but allows restore and submit", async () => {
  const documentListeners = {};
  const windowListeners = {};
  const formListeners = {};
  const field = {
    tagName: "INPUT", type: "text", value: "Исходное значение",
    defaultValue: "Исходное значение", disabled: false,
  };
  const inactiveEntityField = {
    tagName: "INPUT", type: "text", value: "",
    defaultValue: "", disabled: true,
  };
  const form = {
    elements: [field, inactiveEntityField],
    addEventListener(name, listener) {
      formListeners[name] = listener;
    },
  };
  const document = {
    addEventListener(name, listener) {
      documentListeners[name] = listener;
    },
    querySelectorAll(selector) {
      if (selector === "time[data-local-time]") return [];
      if (selector === "table[data-sortable]") return [];
      if (selector === "[data-tiff-preview]") return [];
      if (selector === "[data-address-omission]") return [];
      if (selector === "form[data-unsaved-guard]") return [form];
      if (selector === "form[data-unsaved-submit-target]") return [];
      assert.fail(`Unexpected selector ${selector}`);
    },
    getElementById() {
      return null;
    },
  };
  const window = {
    addEventListener(name, listener) {
      windowListeners[name] = listener;
    },
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, { document, window, Element: class Element {}, Event });

  const changed = { returnValue: undefined, prevented: false, preventDefault() { this.prevented = true; } };
  field.value = "Изменённое значение";
  windowListeners.beforeunload(changed);
  assert.equal(changed.prevented, true);
  assert.equal(changed.returnValue, "");

  field.value = field.defaultValue;
  inactiveEntityField.value = "Введённое значение в другой тип карточки";
  const changedWhileInactive = {
    returnValue: undefined,
    prevented: false,
    preventDefault() { this.prevented = true; },
  };
  windowListeners.beforeunload(changedWhileInactive);
  assert.equal(changedWhileInactive.prevented, true);

  inactiveEntityField.value = inactiveEntityField.defaultValue;
  field.value = field.defaultValue;
  const restored = { returnValue: undefined, prevented: false, preventDefault() { this.prevented = true; } };
  windowListeners.beforeunload(restored);
  assert.equal(restored.prevented, false);

  field.value = "Изменённое значение";
  formListeners.submit();
  const submitting = { returnValue: undefined, prevented: false, preventDefault() { this.prevented = true; } };
  windowListeners.beforeunload(submitting);
  assert.equal(submitting.prevented, false);
  assert.deepEqual(Object.keys(documentListeners), ["error", "click"]);
});

test("explicit review recovery submit protects proposals without a false leave warning", async () => {
  const windowListeners = {};
  const guardedListeners = {};
  const recoveryListeners = {};
  const guardedForm = {
    id: "review-form",
    dataset: { unsavedInitiallyDirty: "true" },
    elements: [],
    addEventListener(name, listener) { guardedListeners[name] = listener; },
  };
  const recoveryForm = {
    dataset: { unsavedSubmitTarget: "review-form" },
    addEventListener(name, listener) { recoveryListeners[name] = listener; },
  };
  const document = {
    addEventListener() {},
    querySelectorAll(selector) {
      if (selector === "time[data-local-time]") return [];
      if (selector === "table[data-sortable]") return [];
      if (selector === "[data-tiff-preview]") return [];
      if (selector === "[data-address-omission]") return [];
      if (selector === "form[data-unsaved-guard]") return [guardedForm];
      if (selector === "form[data-unsaved-submit-target]") return [recoveryForm];
      assert.fail(`Unexpected selector ${selector}`);
    },
    getElementById() { return null; },
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, {
    document,
    window: { addEventListener(name, listener) { windowListeners[name] = listener; } },
    Element: class Element {},
    Event,
  });

  const leavingBeforeRecovery = { prevented: false, preventDefault() { this.prevented = true; } };
  windowListeners.beforeunload(leavingBeforeRecovery);
  assert.equal(leavingBeforeRecovery.prevented, true, "unsaved proposals warn before leaving recovery");

  recoveryListeners.submit();
  const intentionalRecoveryPost = { prevented: false, preventDefault() { this.prevented = true; } };
  windowListeners.beforeunload(intentionalRecoveryPost);
  assert.equal(intentionalRecoveryPost.prevented, false, "the explicit recovery POST is not interrupted");

  guardedListeners.submit();
  const ordinarySave = { prevented: false, preventDefault() { this.prevented = true; } };
  windowListeners.beforeunload(ordinarySave);
  assert.equal(ordinarySave.prevented, false, "the ordinary guarded form still allows its submitted save");
});

test("server-returned unsaved values still warn before leaving the form", async () => {
  const windowListeners = {};
  const formListeners = {};
  const form = {
    dataset: { unsavedInitiallyDirty: "true" },
    elements: [{ tagName: "INPUT", type: "text", value: "Invalid but retained", defaultValue: "Invalid but retained" }],
    addEventListener(name, listener) {
      formListeners[name] = listener;
    },
  };
  const document = {
    addEventListener() {},
    querySelectorAll(selector) {
      if (selector === "time[data-local-time]") return [];
      if (selector === "table[data-sortable]") return [];
      if (selector === "[data-tiff-preview]") return [];
      if (selector === "[data-address-omission]") return [];
      if (selector === "form[data-unsaved-guard]") return [form];
      if (selector === "form[data-unsaved-submit-target]") return [];
      assert.fail(`Unexpected selector ${selector}`);
    },
    getElementById() {
      return null;
    },
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, {
    document,
    window: {
      addEventListener(name, listener) {
        windowListeners[name] = listener;
      },
    },
    Element: class Element {},
    Event,
  });

  const leaving = { prevented: false, preventDefault() { this.prevented = true; } };
  windowListeners.beforeunload(leaving);
  assert.equal(leaving.prevented, true);

  form.dataset.unsavedInitiallyDirty = "false";
  form.elements[0].value = "";
  form.elements[0].defaultValue = "";
  const discarded = { prevented: false, preventDefault() { this.prevented = true; } };
  windowListeners.beforeunload(discarded);
  assert.equal(discarded.prevented, false);

  formListeners.submit();
  const submitting = { prevented: false, preventDefault() { this.prevented = true; } };
  windowListeners.beforeunload(submitting);
  assert.equal(submitting.prevented, false);
});

test("page navigation and document changes retain unsaved form input", async () => {
  const listeners = {};
  const pageRequests = [];
  const revoked = [];
  let releaseOldPage;
  const oldPage = new Promise((resolve) => { releaseOldPage = resolve; });
  const reviewValue = { value: "unsaved correction" };
  const image = {
    id: "source-image",
    alt: "",
    dataset: {},
    style: {},
    listeners: {},
    addEventListener(name, listener) { this.listeners[name] = listener; },
    removeAttribute(name) { if (name === "src") this._src = undefined; },
    set src(value) {
      this._src = value;
      this.listeners.load?.();
    },
    get src() { return this._src; },
  };
  const label = { textContent: "", hidden: false };
  const notice = { textContent: "", hidden: true };
  const imagePane = { hidden: false };
  const previous = {
    disabled: true,
    addEventListener(name, listener) { listeners[`previous:${name}`] = listener; },
  };
  const next = {
    disabled: true,
    addEventListener(name, listener) { listeners[`next:${name}`] = listener; },
  };
  const retry = {
    hidden: true,
    addEventListener(name, listener) { listeners[`retry:${name}`] = listener; },
  };
  const viewer = {
    dataset: { previewUrl: "/tasks/41/document/preview", sourcePageJump: "" },
    dispatchEvent(event) { listeners[event.type]?.(event); return !event.defaultPrevented; },
    addEventListener(name, listener) { listeners[name] = listener; },
    querySelector(selector) {
      return {
        "#source-image": image,
        "[data-tiff-page-image]": imagePane,
        "[data-tiff-page-label]": label,
        "[data-tiff-page-notice]": notice,
        "[data-tiff-page-retry]": retry,
        '[data-tiff-page-step="-1"]': previous,
        '[data-tiff-page-step="1"]': next,
      }[selector] || null;
    },
  };
  const document = {
    addEventListener() {},
    querySelectorAll(selector) {
      if (selector === "[data-tiff-preview]") return [viewer];
      if (selector === "form[data-unsaved-guard]") return [{ elements: [reviewValue], addEventListener() {} }];
      if (selector === "form[data-unsaved-submit-target]") return [];
      return [];
    },
    getElementById() { return null; },
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, {
    document,
    window: { addEventListener() {}, setTimeout(callback) { callback(); return 0; } },
    Element: class Element {},
    Event,
    AbortSignal,
    Image: class Image {
      async decode() {
        if (this.src === "blob:page-4" || this.src === "blob:page-6") await oldPage;
      }
    },
    fetch: async (url, options) => {
      pageRequests.push({ url, options });
      const isFirstPageTwoAttempt = url.endsWith("?page=2")
        && pageRequests.filter(({ url: requestedUrl }) => requestedUrl.endsWith("?page=2")).length === 1;
      if (isFirstPageTwoAttempt) {
        return {
          ok: false,
          status: 503,
          headers: { get: (name) => name === "Retry-After" ? "0" : null },
        };
      }
      return {
        ok: true,
        status: 200,
        headers: { get: (name) => name === "X-Document-Page-Count" ? "3" : null },
        blob: async () => new Blob([new Uint8Array([1, 2, 3])], { type: "image/png" }),
      };
    },
    URL: {
      createObjectURL: () => `blob:page-${pageRequests.length}`,
      revokeObjectURL: (value) => revoked.push(value),
    },
  });

  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(label.textContent, "Страница 1 из 3");
  assert.equal(previous.disabled, true);
  assert.equal(next.disabled, false);
  listeners["next:click"]();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(label.textContent, "Страница 2 из 3");
  assert.deepEqual(pageRequests.map(({ url }) => url), [
    "/tasks/41/document/preview?page=1",
    "/tasks/41/document/preview?page=2",
    "/tasks/41/document/preview?page=2",
  ]);
  assert(pageRequests.every(({ options }) => options.cache === "no-store" && options.credentials === "same-origin"));
  assert.deepEqual(revoked, ["blob:page-1"]);
  assert.equal(reviewValue.value, "unsaved correction");
  assert.equal(image.alt, "Страница документа 2 из 3");

  listeners["next:click"]();
  assert.equal(pageRequests.at(-1).url, "/tasks/41/document/preview?page=3");
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(image.dataset.loadedPage, "2");
  viewer.dataset.previewUrl = "/tasks/42/document/preview?raster=1";
  listeners["source-documentchange"]();
  assert.equal(image.src, undefined);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(pageRequests.at(-1).url, "/tasks/42/document/preview?raster=1&page=1");
  assert.equal(label.textContent, "Страница 1 из 3");
  assert.equal(previous.disabled, true);
  assert.equal(reviewValue.value, "unsaved correction");
  assert.deepEqual(revoked, ["blob:page-1", "blob:page-3"]);
  const request = page => new CustomEvent("source-page-request", { detail: page, cancelable: true });
  assert.equal(viewer.dispatchEvent(request(2)), false);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(viewer.dataset.sourcePageAvailable, "0");
  viewer.dispatchEvent(new Event("source-page-interrupt"));
  assert.equal(viewer.dataset.sourcePageAvailable, "1");
  assert.equal(viewer.dispatchEvent(request(3)), false);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(image.dataset.loadedPage, "3");
  const selectedImage = image.src;
  releaseOldPage();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(image.src, selectedImage);
  assert.equal(image.dataset.loadedPage, "3");
  assert.equal(viewer.dataset.sourcePageAvailable, "3");
  assert.deepEqual(revoked, ["blob:page-1", "blob:page-3", "blob:page-5", "blob:page-4", "blob:page-6"]);
});

test("preview zoom percentage follows plus, minus, reset and limits while preserving rotation", async () => {
  const listeners = {};
  const stage = { style: {} };
  const reset = { textContent: "100%" };
  class Element {
    constructor(dataset = {}) { this.dataset = dataset; }
    closest(selector) {
      if (selector === "[data-image-zoom]" && this.dataset.imageZoom) return this;
      if (selector === "[data-image-rotate]" && this.dataset.imageRotate) return this;
      return null;
    }
  }
  const image = { closest: () => stage };
  const document = {
    addEventListener(name, listener) { listeners[name] = listener; },
    querySelectorAll() { return []; },
    getElementById(id) { return id === "source-image" ? image : null; },
    querySelector(selector) { return selector === '[data-image-zoom="reset"]' ? reset : null; },
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, { document, Element, window: { addEventListener() {} } });
  const click = (dataset) => listeners.click({ target: new Element(dataset) });
  click({ imageZoom: "in" });
  assert.equal(stage.style.transform, "scale(1.25) rotate(0deg)");
  assert.equal(reset.textContent, "125%");
  click({ imageRotate: "90" });
  click({ imageZoom: "in" });
  assert.equal(stage.style.transform, "scale(1.5) rotate(90deg)");
  assert.equal(reset.textContent, "150%");
  click({ imageZoom: "out" });
  assert.equal(reset.textContent, "125%");
  for (let i = 0; i < 20; i++) click({ imageZoom: "out" });
  assert.equal(reset.textContent, "50%");
  assert.equal(stage.style.transform, "scale(0.5) rotate(90deg)");
  for (let i = 0; i < 20; i++) click({ imageZoom: "in" });
  assert.equal(reset.textContent, "300%");
  click({ imageZoom: "reset" });
  assert.equal(reset.textContent, "100%");
  assert.equal(stage.style.transform, "scale(1) rotate(90deg)");
});

test("the browser's initial field values and card actions do not count as edits", async () => {
  let beforeUnload;
  const field = { tagName: "INPUT", type: "text", value: "Synthetic act", defaultValue: "Synthetic\n act" };
  const addressKind = {
    tagName: "SELECT", type: "select-one", size: 0, value: "",
    options: [true, false].map(selected => ({ selected, defaultSelected: false, closest: () => null })),
  };
  const actions = ["close", "assignment", "preview"].map(value => ({ tagName: "BUTTON", type: "submit", value }));
  const form = { elements: [field, addressKind, ...actions], addEventListener() {} };
  const document = {
    addEventListener() {},
    getElementById() { return null; },
    querySelectorAll: selector => selector === "form[data-unsaved-guard]" ? [form] : [],
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, { document, window: { addEventListener(name, fn) { if (name === "beforeunload") beforeUnload = fn; } } });
  const unchanged = { prevented: false, preventDefault() { this.prevented = true; } };
  beforeUnload(unchanged);
  assert.equal(unchanged.prevented, false);

  addressKind.value = "postal";
  addressKind.options[0].selected = false;
  addressKind.options[1].selected = true;
  const selected = { prevented: false, preventDefault() { this.prevented = true; } };
  beforeUnload(selected);
  assert.equal(selected.prevented, true);

  addressKind.value = "";
  addressKind.options[0].selected = true;
  addressKind.options[1].selected = false;
  field.value = "Edited";
  const edited = { prevented: false, preventDefault() { this.prevented = true; } };
  beforeUnload(edited);
  assert.equal(edited.prevented, true);
});

test("SRO transfer copies only the chosen saved value and blocks stale fields", async () => {
  const handlers = {};
  const number = { tagName: "INPUT", type: "text", value: "17/99", defaultValue: "17/99" };
  const form = {
    dataset: {}, elements: [number],
    addEventListener(name, fn) { handlers[name] = fn; },
  };
  const warning = {}, status = {}, writes = [];
  const row = { querySelector: key => ({ textContent: key === "th" ? "Исходящий номер" : "17/99" }) };
  const button = { closest: () => row, addEventListener(name, fn) { handlers.copy = fn; } };
  const transfer = {
    querySelector: () => status, querySelectorAll: () => [button],
    addEventListener(name, fn) { handlers.guard = fn; },
  };
  const document = {
    getElementById: id => ({
      "assignment-transfer": transfer, "assignment-transfer-unsaved": warning, "assignment-edit-form": form,
    })[id],
    querySelectorAll: () => [], addEventListener() {},
  };
  const navigator = { clipboard: { writeText: async value => writes.push(value) } };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, { document, navigator, window: { addEventListener() {} } });
  assert.equal(transfer.hidden, false);
  assert.equal(button.hidden, false);
  await handlers.copy({});
  assert.deepEqual(writes, ["17/99"]);
  number.value = "18/99";
  const event = { preventDefault() { this.defaultPrevented = true; } };
  handlers.guard(event);
  await handlers.copy(event);
  assert.equal(transfer.hidden, true);
  assert.equal(warning.hidden, false);
  assert.deepEqual(writes, ["17/99"]);
  number.value = number.defaultValue;
  handlers.input();
  assert.equal(transfer.hidden, false);
  navigator.clipboard.writeText = async () => { throw new Error("blocked"); };
  await handlers.copy({});
  assert.match(status.textContent, /вручную/);
});

test("SRO registry checks are explicit, scoped and invalidated by edits or a new saved revision", async () => {
  const handlers = {}, warning = {}, result = {}, requests = [];
  const number = { tagName: "INPUT", type: "text", value: "17/99", defaultValue: "17/99" };
  const form = {
    dataset: {}, elements: [number],
    addEventListener(name, fn) { handlers[name] = fn; },
  };
  const transfer = { querySelector: () => ({}), addEventListener() {} };
  const check = {
    dataset: { url: "/check", scope: "a".repeat(64) },
    addEventListener(name, fn) { handlers.lookup = fn; },
  };
  const document = {
    getElementById: id => ({
      "assignment-transfer": transfer, "assignment-transfer-unsaved": warning, "assignment-edit-form": form,
      "assignment-registry-check": check, "assignment-registry-result": result,
    })[id],
    querySelectorAll: () => [], addEventListener() {},
  };
  const fetch = (url, options) => new Promise(resolve => requests.push({ url, options, resolve }));
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, {
    document, navigator: {}, fetch, AbortSignal,
    window: { addEventListener(name, fn) { handlers[name] = fn; } },
  });
  assert.equal(requests.length, 0);
  const pending = handlers.lookup({});
  await handlers.lookup({});
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/check");
  assert.deepEqual(JSON.parse(requests[0].options.body), { scope: check.dataset.scope });
  number.value = "18/99";
  handlers.input();
  number.value = number.defaultValue;
  handlers.input();
  const reply = result => ({ status: 200, ok: true, json: async () => ({ result }) });
  requests[0].resolve(reply("not_found"));
  await pending;
  assert.equal(result.textContent, "");
  const next = handlers.lookup({});
  requests[1].resolve(reply("candidate"));
  await next;
  assert.match(result.textContent, /Сверьте должника/);
  handlers.pageshow();
  assert.equal(result.textContent, "");
  const last = handlers.lookup({});
  requests[2].resolve({ status: 409, ok: false });
  await last;
  handlers.input();
  assert.equal(transfer.hidden, true);
  assert.match(warning.textContent, /Обновите/);
  await handlers.lookup({});
  assert.equal(requests.length, 3);
});

test("registry sorting keeps row actions attached and restores the original cursor order", async () => {
  const header = (cellIndex, sort) => ({
    cellIndex, dataset: { sort },
    replaceChildren(button) { this.button = button; },
    setAttribute(name, value) { this[name] = value; },
    getAttribute(name) { return this[name]; },
    removeAttribute(name) { delete this[name]; },
  });
  const name = header(0, "name");
  const date = header(1, "date");
  const row = (id, day) => ({
    id, cells: [
      { querySelector: () => ({ textContent: "ООО " + id }) },
      { querySelector: () => ({ dateTime: "2026-01-" + day }) },
    ],
  });
  const original = [row(3, 10), row(12, 12), row(2, 11)];
  const body = { rows: original, append(...rows) { this.rows = rows; } };
  const table = { tBodies: [body], parentElement: {}, querySelectorAll: () => [name, date] };
  const document = {
    querySelectorAll: selector => selector === "table[data-sortable]" ? [table] : [],
    createElement: () => ({
      setAttribute() {},
      addEventListener(event, callback) { this[event] = callback; },
    }),
    getElementById() { return null; },
    addEventListener() {},
  };
  const source = await readFile(new URL("../app/web/static/staff-controls.js", import.meta.url), "utf8");
  vm.runInNewContext(source, { document, window: { addEventListener() {} }, Event });
  const order = () => body.rows.map(item => item.id);
  name.button.click();
  assert.deepEqual(order(), [2, 3, 12]);
  date.button.click();
  assert.equal(name["aria-sort"], undefined);
  assert.equal(date["aria-sort"], "ascending");
  assert.deepEqual(order(), [3, 2, 12]);
  date.button.click();
  assert.deepEqual(order(), [12, 2, 3]);
  date.button.click();
  assert.equal(date["aria-sort"], undefined);
  original.forEach((item, index) => assert.equal(body.rows[index], item));
});
