import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import test from "node:test";

function harness({ field = "inn", boxes = [{ page: 1, x: .1, y: .2, width: .3, height: .04 }], pageJump = false, selectable = false } = {}) {
  const screenOffset = { x: 0, y: 0 };
  class SvgElement {
    constructor(tag) { this.tagName = tag; this.attributes = {}; this.children = []; this.style = {}; this.dataset = {}; this.classes = new Set(); this.classList = { toggle: (name, enabled) => enabled ? this.classes.add(name) : this.classes.delete(name) }; }
    setAttribute(k, v) { this.attributes[k] = v; }
    getScreenCTM() { return this.tagName === "polyline" ? { a: .54, b: 0, c: 0, d: .9, e: 20 + screenOffset.x, f: 30 + screenOffset.y } : null; }
    addEventListener(n, fn) { this.listeners ||= {}; this.listeners[n] = fn; }
    append(child) { this.children.push(child); }
    remove() { this.removed = true; }
    getBoundingClientRect() { return { left: 20, top: 30, right: 40, bottom: 50, width: 20, height: 20 }; }
    querySelectorAll(selector) {
      if (selector === ".source-pointer-hit") return this.children.filter((node) => node.attributes.class === selector.slice(1));
      const match = selector.match(/^(rect|circle)?\[data-source-index(?:="(\d+)")?\]$/);
      return this.children.filter((node) => match && node.dataset.sourceIndex !== undefined
        && (!match[1] || node.tagName === match[1]) && (!match[2] || node.dataset.sourceIndex === match[2]));
    }
  }
  const listeners = {};
  const workspace = { children: [], append(node) { this.children.push(node); }, getBoundingClientRect() { return { left: 0, top: 0, width: 1000, height: 1000 }; }, addEventListener() {} };
  const stage = { style: {}, children: [], closest() { return workspace; }, addEventListener() {}, append(node) { this.children.push(node); }, };
  const viewport = { clientWidth: 600, clientHeight: 900, addEventListener() {}, getBoundingClientRect() { return { left: 0, top: 0, right: 600, bottom: 900 }; } };
  const pageViewer = {
    requestedPage: null,
    addEventListener(name, callback) { listeners[name] = callback; },
    dispatchEvent(event) {
      assert.equal(event.type, "source-page-request");
      this.requestedPage = event.detail;
      event.preventDefault();
      return false;
    },
    scrollIntoView() {},
  };
  const imgListeners = {};
  const image = { naturalWidth: 1200, naturalHeight: 2000, clientWidth: 540, clientHeight: 900, style: {}, dataset: {}, isConnected: true,
    addEventListener(n, fn) { imgListeners[n] = fn; },
    closest(sel) {
      if (sel === "[data-source-image-stage]") return stage;
      if (sel === ".image-preview-viewport") return viewport;
      return sel === "[data-source-page-jump]" && pageJump ? pageViewer : null;
    },
    getBoundingClientRect() { return { left: 20, top: 30, width: 540, height: 900 }; } };
  const jump = new SvgElement("button");
  const notice = { textContent: "", hidden: true };
  const label = { style: {}, addEventListener(n, fn) { this.listeners ||= {}; this.listeners[n] = fn; }, getBoundingClientRect() { return { left: 700, top: 90, width: 70, height: 22 }; } };
  const marker = { textContent: "1", hidden: false, dataset: { fieldSourceMarker: field, sourceValue: "123", sourceBoxes: JSON.stringify(boxes) }, style: {},
    addEventListener(n, fn) { this.listeners ||= {}; this.listeners[n] = fn; },
    parentElement: { querySelector(sel) { return sel === "label" ? label : sel === "[data-field-source-jump]" ? jump : sel === "[data-field-source-notice]" ? notice : null; } },
    closest() { return null; }, getBoundingClientRect() { return { left: 700, top: 90, width: 22, height: 22 }; } };
  const input = { id: field, value: "123", addEventListener(n, fn) { this.listeners ||= {}; this.listeners[n] = fn; }, getBoundingClientRect() { return { left: 650, top: 90, width: 300, height: 30 }; } };
  const toggle = { attributes: { "aria-checked": "true" }, listeners: {}, setAttribute(k, v) { this.attributes[k] = v; }, addEventListener(n, fn) { this.listeners[n] = fn; } };
  const document = { querySelector(sel) {
    if (sel === "[data-source-toggle]") return toggle;
    return sel === "[data-source-text-layer]" && selectable ? {} : null;
  }, getElementById(id) { return id === "source-image" ? image : id === field ? input : null; },
    querySelectorAll(sel) { return sel === "[data-field-source-marker], [data-field-source-pending]" ? [marker] : []; },
    createElementNS(_ns, tag) { return new SvgElement(tag); }, };
  return { jump, toggle, image, imgListeners, stage, workspace, marker, label, input, notice, pageViewer, screenOffset, windowEvents: {}, source: readFile(new URL("../app/web/static/field-source.js", import.meta.url), "utf8"), document, listeners };
}

test("the visible connector crosses the preview while its click target leaves room for text selection", async () => {
  const h = harness({ selectable: true });
  vm.runInNewContext(await h.source, { document: h.document });
  const pointers = h.workspace.children.at(-1);
  const line = pointers.children.find((child) => child.tagName === "line");
  const hit = pointers.querySelectorAll(".source-pointer-hit")[0];
  assert.equal(line.attributes.x1, "237");
  assert.equal(hit.attributes.x1, "605");
  assert.equal(hit.attributes.x2, line.attributes.x2);
  hit.listeners.click();
  assert.equal(hit.attributes["aria-pressed"], "true");
});

test("mapped source boxes and arrows appear automatically without source image labels", async () => {
  const h = harness();
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener(n, fn) { h.windowEvents[n] = fn; } } });
  const overlay = h.stage.children.find((node) => node.tagName === "svg");
  assert.ok(overlay, "image overlay is rendered on page load");
  assert.ok(overlay.children.every((node) => node.tagName === "polyline"), "all sources are underlined");
  const points = overlay.children[0].attributes.points.split(" ").map((point) => point.split(",").map(Number));
  assert.ok(Math.abs((100 - points[0][0]) * 540 / 1000 - 1) < 1e-9, "one CSS pixel before first glyph");
  assert.ok(Math.abs((points[0][1] - 240) * 900 / 1000 - 1) < 1e-9, "one CSS pixel below glyphs");
  assert.ok(Math.abs((points.at(-1)[0] - 400) * 540 / 1000 - 1) < 1e-9, "one CSS pixel after last glyph");
  assert.equal(overlay.children.some((node) => node.tagName === "circle" || node.tagName === "text"), false, "number marker is not drawn on the source image");
  h.input.listeners.focus();
  const rect = overlay.children.find((node) => node.tagName === "polyline");
  assert.equal(rect.classes.has("is-active"), true);
  h.label.listeners.mouseenter();
  assert.equal(rect.classes.has("is-active"), true, "field label hover emphasizes its source rectangle");

  const pointers = h.workspace.children.find((node) => node.tagName === "svg" && node.children.some((child) => child.tagName === "line"));
  const line = pointers.children.find((child) => child.tagName === "line");
  assert.ok(Math.abs(Number(line.attributes.x1) - 237) < 1e-9, "connector starts at the final underline endpoint");
  assert.equal(line.attributes.x2, "696", "connector targets just before the source field label");
  assert.equal(pointers.attributes["aria-hidden"], undefined, "accessible pointer controls are exposed");
  const hit = pointers.children.find((child) => child.attributes.class === "source-pointer-hit");
  assert.equal(hit.attributes.role, "button"); assert.equal(hit.attributes["aria-label"], "Закрепить источник: inn");
  hit.listeners.click();
  assert.equal(hit.attributes["aria-pressed"], "true");
  hit.listeners.mouseleave(); h.windowEvents.scroll();
  let current = h.workspace.children.filter((node) => node.tagName === "svg" && !node.removed).at(-1);
  let overlayAfterRerender = h.stage.children.filter((node) => node.tagName === "svg" && !node.removed).at(-1);
  assert.equal(overlayAfterRerender.children.find((child) => child.tagName === "polyline").classes.has("is-active"), true, "pin survives pointer leave and rerender");
  current.children.find((child) => child.attributes.class === "source-pointer-hit").listeners.click();
  current = h.workspace.children.filter((node) => node.tagName === "svg" && !node.removed).at(-1);
  overlayAfterRerender = h.stage.children.filter((node) => node.tagName === "svg" && !node.removed).at(-1);
  assert.equal(overlayAfterRerender.children.find((child) => child.tagName === "polyline").classes.has("is-active"), false, "second click unpins without retaining hover");
  const keyboardHit = current.children.find((child) => child.attributes.class === "source-pointer-hit");
  let prevented = false;
  keyboardHit.listeners.keydown({ key: "Enter", preventDefault() { prevented = true; } });
  assert.equal(prevented, true); assert.equal(keyboardHit.attributes["aria-pressed"], "true", "Enter pins an accessible source arrow");
  keyboardHit.listeners.keydown({ key: " ", preventDefault() {} });
  assert.equal(keyboardHit.attributes["aria-pressed"], "false", "Space unpins it");
  h.input.value = "124"; h.input.listeners.input();
  assert.equal(h.workspace.children.at(-1).children.some((node) => node.attributes.class === "source-pointer-hit"), false);
  assert.equal(h.notice.textContent, "Значение изменено вручную. Источник для него не размечен.");
  h.input.value = "123"; h.input.listeners.input();
  assert.equal(h.workspace.children.at(-1).children.some((node) => node.attributes.class === "source-pointer-hit"), true, "restoring the recognized value restores its pointer");
  assert.equal(h.notice.hidden, true, "the stale-source notice is cleared after restoration");
});

test("invalid and non-first-page geometry is withheld", async () => {
  const h = harness({ boxes: [{ page: 2, x: 0, y: 0, width: .5, height: .2 }, { page: 1, x: .8, y: 0, width: .4, height: .2 }] });
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener() {} } });
  assert.equal(h.workspace.children.at(-1).children.some((node) => node.attributes.class === "source-pointer-hit"), false);
  let intercepted = false;
  h.label.listeners.click({ preventDefault() { intercepted = true; } });
  assert.equal(intercepted, false, "a label without a source on the visible page retains input focus behavior");
});

test("clicking a PDF field opens its source page and pins the mark after decoding", async () => {
  const h = harness({ pageJump: true, boxes: [{ page: 2, x: .1, y: .1, width: .2, height: .03 }] });
  vm.runInNewContext(await h.source, { document: h.document, CustomEvent, window: { addEventListener() {} } });
  assert.equal(h.jump.hidden, false);
  assert.equal(h.jump.textContent, "Стр. 2");
  h.toggle.listeners.click();
  assert.equal(h.jump.hidden, true);
  h.toggle.listeners.click();
  h.input.value = "edited"; h.input.listeners.input();
  assert.equal(h.jump.hidden, true);
  h.input.value = "123"; h.input.listeners.input();
  assert.equal(h.jump.hidden, false);
  let intercepted = false;
  h.label.listeners.mouseenter();
  assert.equal(h.pageViewer.requestedPage, null);
  h.jump.listeners.click({ preventDefault() { intercepted = true; } });
  assert.equal(intercepted, true);
  assert.equal(h.pageViewer.requestedPage, 2);
  assert.equal(h.stage.children.at(-1).children.length, 0);
  h.image.dataset.loadedPage = "2";
  h.imgListeners["source-pagechange"]();
  assert.equal(h.jump.hidden, true);
  assert.equal(h.stage.children.at(-1).children[0].classes.has("is-active"), true);
  assert.equal(h.workspace.children.at(-1).querySelectorAll(".source-pointer-hit")[0].attributes["aria-pressed"], "true");
  h.image.dataset.loadedPage = "1";
  h.imgListeners["source-pagechange"]();
  h.label.listeners.click({ preventDefault() {} });
  h.listeners["source-page-cancel"]();
  h.image.dataset.loadedPage = "2";
  h.imgListeners["source-pagechange"]();
  assert.equal(h.stage.children.at(-1).children[0].classes.has("is-active"), false);
});

test("tall images retain fit sizing and failed previews remove pointers", async () => {
  const h = harness();
  const resize = [];
  class RO { constructor(fn) { resize.push(fn); } observe() {} }
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener() {} }, ResizeObserver: RO });
  assert.equal(h.stage.style.width, "540px"); assert.equal(h.stage.style.height, "900px");
  const existing = h.stage.children.find((node) => node.tagName === "svg");
  h.imgListeners.error(); assert.equal(existing.removed, true);
  assert.equal(h.stage.children.length, 1, "failed preview removes mapped overlay");
  assert.equal(h.notice.textContent, "Предпросмотр документа недоступен.");
  h.imgListeners.load();
  assert.equal(h.notice.hidden, true, "successful image recovery clears its preview error");
});

test("scrolling updates underline endpoints and hides offscreen connectors", async () => {
  const h = harness();
  const events = {};
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener(name, callback) { events[name] = callback; } } });
  h.screenOffset.x = -1000;
  events.scroll();
  let pointers = h.workspace.children.filter((node) => node.tagName === "svg" && !node.removed).at(-1);
  assert.equal(pointers.children.some((node) => node.tagName === "line"), false);
  h.screenOffset.x = 100;
  events.scroll();
  pointers = h.workspace.children.filter((node) => node.tagName === "svg" && !node.removed).at(-1);
  assert.ok(Math.abs(Number(pointers.children.find((node) => node.tagName === "line").attributes.x1) - 337) < 1e-9);
});

test("same-line date words share one continuous underline", async () => {
  const h = harness({ field: "doc_date", boxes: [
    { page: 1, x: .1, y: .2, width: .02, height: .04 },
    { page: 1, x: .14, y: .198, width: .1, height: .045 },
    { page: 1, x: .26, y: .201, width: .06, height: .04 },
  ] });
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener() {} } });
  const shapes = h.stage.children.find((node) => node.tagName === "svg").children;
  assert.equal(shapes.length, 1);
  assert.equal(shapes[0].tagName, "polyline");
  const points = shapes[0].attributes.points.split(" ").map((point) => point.split(",").map(Number));
  assert.ok(points[0][0] < 100 && points.at(-1)[0] > 320);
});

test("multiword address and SNILS arrows start after the last source rectangle", async () => {
  for (const field of ["address", "snils"]) {
    const h = harness({ field, boxes: [
      { page: 1, x: .1, y: .2, width: .1, height: .03 },
      { page: 1, x: .4, y: .3, width: .1, height: .03 },
    ] });
    vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener() {} } });
    const pointers = h.workspace.children.find((node) => node.tagName === "svg");
    const line = pointers.children.find((node) => node.tagName === "line");
    assert.ok(Math.abs(Number(line.attributes.x1) - 291) < 1e-9, `${field} starts at the final source endpoint`);
    assert.ok(Math.abs(Number(line.attributes.y1) - 328) < 1e-9);
  }
});

test("field label clicks toggle the same pinned state as arrow clicks", async () => {
  const h = harness();
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener() {} } });
  const overlay = h.stage.children.find((node) => node.tagName === "svg");
  const pointers = h.workspace.children.find((node) => node.tagName === "svg");
  const hit = pointers.children.find((node) => node.attributes.class === "source-pointer-hit");
  let prevented = false;
  h.label.listeners.click({ preventDefault() { prevented = true; } });
  assert.equal(prevented, true, "label activation does not refocus the input after unpinning");
  assert.equal(hit.attributes["aria-pressed"], "true");
  h.label.listeners.mouseleave();
  assert.equal(overlay.children[0].classes.has("is-active"), true);
  hit.listeners.click();
  assert.equal(hit.attributes["aria-pressed"], "false");
  h.label.listeners.click({ preventDefault() {} });
  h.label.listeners.click({ preventDefault() {} });
  assert.equal(hit.attributes["aria-pressed"], "false", "second label click unpins");
});

test("address lines are underlined without enclosing rectangles", async () => {
  const h = harness({ field: "address", boxes: [
    { page: 1, x: .1, y: .2, width: .05, height: .03 },
    { page: 1, x: .18, y: .202, width: .12, height: .028 },
    { page: 1, x: .05, y: .25, width: .02, height: .03 },
  ] });
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener() {} } });
  const shapes = h.stage.children.find((node) => node.tagName === "svg").children;
  assert.equal(shapes.length, 2);
  assert.ok(shapes.every((shape) => shape.tagName === "polyline"), "address has no boxes");
  const points = shapes.map((shape) => shape.attributes.points.split(" ").map((point) => point.split(",").map(Number)));
  assert.ok(points[0][0][0] < 100 && points[0].at(-1)[0] > 300);
  assert.ok(Math.max(...points[0].map((point) => point[1])) < points[1][0][1], "line wrap has its own underline");
  h.label.listeners.click({ preventDefault() {} });
  assert.ok(shapes.every((shape) => shape.classes.has("is-active")), "pin emphasizes all address underline segments");
});

test("address underline follows a flat baseline that then rises", async () => {
  const h = harness({ field: "address", boxes: [
    { page: 1, x: .1, y: .23, width: .05, height: .03 },
    { page: 1, x: .18, y: .23, width: .1, height: .03 },
    { page: 1, x: .3, y: .215, width: .08, height: .03 },
    { page: 1, x: .05, y: .27, width: .02, height: .03 },
  ] });
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener() {} } });
  const shapes = h.stage.children.find((node) => node.tagName === "svg").children;
  assert.equal(shapes.length, 2);
  const points = shapes[0].attributes.points.split(" ").map((point) => point.split(",").map(Number));
  assert.equal(points[0][1], points[3][1], "flat words keep a flat underline");
  assert.ok(points.at(-1)[1] < points[3][1], "later words rise without a tall frame");
});


test("source switch hides all marks and hit controls through rerenders, then restores the pin", async () => {
  const h = harness();
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener(n, fn) { h.windowEvents[n] = fn; } } });
  const live = (parent) => parent.children.filter((node) => !node.removed);
  h.label.listeners.click({ preventDefault() {} });
  h.toggle.listeners.click();
  assert.equal(h.toggle.attributes["aria-checked"], "false");
  assert.equal(live(h.stage).length, 0);
  assert.equal(live(h.workspace).length, 0, "hidden controls cannot intercept clicks or keyboard focus");
  let prevented = false;
  h.label.listeners.click({ preventDefault() { prevented = true; } });
  assert.equal(prevented, false, "hidden source labels keep their ordinary input focus behavior");
  h.input.listeners.focus();
  h.windowEvents.scroll();
  h.windowEvents.resize();
  h.imgListeners.load();
  assert.equal(live(h.stage).length, 0, "zoom/scroll/resize/image load cannot restore hidden marks");
  h.toggle.listeners.click();
  assert.equal(h.toggle.attributes["aria-checked"], "true");
  assert.equal(live(h.stage).length, 1);
  assert.equal(live(h.stage)[0].children[0].classes.has("is-active"), true);
  assert.equal(live(h.workspace)[0].children.find((node) => node.attributes.class === "source-pointer-hit").attributes["aria-pressed"], "true");
  h.toggle.listeners.click();
  h.input.value = "corrected"; h.input.listeners.input();
  h.toggle.listeners.click();
  assert.equal(live(h.stage)[0].children.length, 0, "edits made while hidden do not regain stale marks");
  assert.equal(live(h.workspace)[0].children.some((node) => node.attributes.class === "source-pointer-hit"), false);
});

test("a second field shows its own source while the first is pinned", async () => {
  const h = harness();
  const second = harness({ field: "last_name" });
  const primaryLookup = h.document.getElementById;
  h.document.getElementById = (id) => primaryLookup(id) || second.document.getElementById(id);
  h.document.querySelectorAll = () => [h.marker, second.marker];
  vm.runInNewContext(await h.source, { document: h.document, window: { addEventListener() {} } });
  const arrows = h.workspace.children.at(-1).children.filter(node => node.attributes["aria-hidden"] === "true");
  assert.equal(arrows.length, 2, "both fields have connectors before any selection");
  assert.deepEqual(arrows.map(line => line.attributes.stroke),
    h.stage.children.at(-1).children.map(mark => mark.style.stroke));
  const active = () => h.stage.children.at(-1).children
    .filter((child) => child.classes.has("is-active")).map((child) => child.dataset.sourceIndex);
  h.label.listeners.click({ preventDefault() {} });
  assert.deepEqual(active(), ["0"]);
  second.label.listeners.mouseenter();
  assert.deepEqual(active(), ["1"]);
  second.label.listeners.mouseleave();
  assert.deepEqual(active(), ["0"]);
  second.input.listeners.focus();
  assert.deepEqual(active(), ["1"]);
});

test("photo spreads use the decoded split for labels, both pages and gutter exclusion", async () => {
  for (const [x, width, page, expectedX] of [[.08, .1, 1, .2], [.46, .06, 2, .1], [.38, .08, 0, 0]]) {
    const h = harness({ field: "address", pageJump: true, boxes: [{ page: 1, x, y: .2, width, height: .04 }] });
    vm.runInNewContext(await h.source, { document: h.document, CustomEvent, window: { addEventListener() {} } });
    Object.assign(h.image.dataset, { photoSpread: "1", loadedPage: "1" });
    h.imgListeners["source-pagechange"]();
    assert.equal(h.stage.children.at(-1).children.length, 0, "missing cut cannot use full-frame coordinates");
    h.image.dataset.photoSplit = "0.4";
    h.imgListeners["source-pagechange"]();
    if (page === 2) {
      assert.equal(h.stage.children.at(-1).children.length, 0);
      h.label.listeners.click({ preventDefault() {} });
      assert.equal(h.pageViewer.requestedPage, 2);
      h.image.dataset.loadedPage = "2";
      h.imgListeners["source-pagechange"]();
    }
    const marks = h.stage.children.at(-1).children;
    assert.equal(marks.length, page ? 1 : 0);
    if (page) {
      const firstX = Number(marks[0].attributes.points.split(",")[0]);
      assert.ok(Math.abs((expectedX * 1000 - firstX) * .54 - 1) < 1e-8);
    }
  }
});

test("late, repeated and stale recovery responses cannot duplicate or move the first confirmed mark", async () => {
  const h = harness({ boxes: [], pageJump: true, selectable: true });
  h.image.dataset.documentFrame = "one";
  vm.runInNewContext(await h.source, { document: h.document });
  function receive(page, frame, value = "123") {
    const boxes = [{ page, x: .1, y: .2, width: .3, height: .04 }];
    h.imgListeners["source-marks"]({ detail: { page, frame, marks: { inn: { boxes, value } } } });
  }
  const visible = () => h.workspace.children.at(-1).querySelectorAll(".source-pointer-hit").length;
  receive(1, "other");
  receive(2, "one");
  receive(1, "one", "321");
  assert.equal(visible(), 0);
  receive(1, "one");
  receive(1, "one");
  assert.equal(visible(), 1);
  h.input.value = "edited"; h.input.listeners.input();
  receive(1, "one");
  assert.equal(visible(), 0);
  h.input.value = "123"; h.input.listeners.input();
  assert.equal(visible(), 1);
  Object.assign(h.image.dataset, { documentFrame: "two", loadedPage: "2" });
  h.imgListeners["source-pagechange"]();
  receive(2, "two");
  assert.equal(visible(), 0);
  assert.equal(h.jump.textContent, "Стр. 1");
  Object.assign(h.image.dataset, { documentFrame: "changed", loadedPage: "1" });
  h.imgListeners["source-pagechange"]();
  assert.equal(visible(), 0);
});
