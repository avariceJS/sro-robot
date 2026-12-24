import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const script = fs.readFileSync(new URL("../app/web/static/assignment-evidence.js", import.meta.url), "utf8");

class Control {
  constructor(value = "") { this.value = value; this.handlers = {}; this.dataset = {}; this.disabled = false; }
  addEventListener(type, handler) { (this.handlers[type] ??= []).push(handler); }
  async fire(type, details = {}) {
    for (const handler of this.handlers[type] || []) await handler({ type, preventDefault() {}, ...details });
  }
  dispatchEvent(event) { for (const handler of this.handlers[event.type] || []) handler(event); }
  setAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
  focus() { this.focused = true; }
  scrollIntoView() {}
}
class Option {
  constructor(text, value, defaultSelected = false, selected = false) {
    this.textContent = text; this.value = value; this.defaultSelected = defaultSelected; this.selected = selected;
    this.dataset = {};
  }
}
class Select extends Control {
  constructor(options) { super(); this.options = options; this.value = options.find((item) => item.selected)?.value || ""; }
  get selectedOptions() { return this.options.filter((item) => item.value === this.value); }
  replaceChildren(...options) { this.options = options; this.value = options.find((item) => item.selected)?.value || ""; }
  add(option) { this.options.push(option); if (option.selected) this.value = option.value; }
}
function start(elements, fetch, selectors = {}, timer = setTimeout) {
  const document = {
    getElementById: (id) => elements[id] || null,
    querySelector: (selector) => selectors[selector] || null,
    createElement: () => new Control(),
  };
  vm.runInNewContext(script, {
    document, window: { location: { origin: "http://office.test" } }, fetch, URL, Option, Event,
    setTimeout: timer, clearTimeout,
  });
}

test("editing a debtor lookup permits a fresh search and keeps its results", async () => {
  const picker = new Control();
  picker.dataset.optionsUrl = "/assignments/1/debtor-options";
  const query = new Control("Заявитель");
  const search = new Control();
  const options = new Select([]);
  const pendingRequests = new Map();
  start({
    "applicant-debtor-picker": picker, "applicant-debtor-query": query,
    "applicant-debtor-search": search, "applicant-debtor-options": options,
    "applicant-debtor-bind": new Control(), "applicant-debtor-bind-button": new Control(),
    "applicant-debtor-search-status": new Control(),
  }, (url) => new Promise(resolve => pendingRequests.set(url.searchParams.get("q"), resolve)));

  const oldSearch = search.fire("click");
  assert.equal(search.disabled, true);
  query.value = "Должник";
  await query.fire("input");
  assert.equal(search.disabled, false);
  const newSearch = search.fire("click");
  pendingRequests.get("Должник")({ok: true, json: async () => ({options: [{id: 20, display_name: "Должник"}]})});
  await newSearch;
  pendingRequests.get("Заявитель")({ok: true, json: async () => ({options: [{id: 30, display_name: "Заявитель"}]})});
  await oldSearch;
  assert.deepEqual(options.options.map(option => option.value), ["", "20"]);
  assert.equal(options.value, "");
});

test("court lookup does not apply a response after case/date changed", async () => {
  let resolveResponse;
  const picker = new Control(); picker.dataset.optionsUrl = "/assignments/1/court-lookup";
  const elements = {
    "assignment-court-picker": picker,
    "assignment-court-search": new Control(), "assignment-court": new Control("Старый суд"),
    "assignment-case-number": new Control("А40-123/2026"), "assignment-case-date": new Control("20.11.2026"),
    "assignment-court-status": new Control(),
    "assignment-court-option": new Control(), "assignment-court-apply": new Control(),
  };
  let requested;
  start(elements, (url) => { requested = url; return new Promise((resolve) => { resolveResponse = resolve; }); });
  const pending = elements["assignment-court-search"].fire("click");
  assert.equal(requested.searchParams.get("case_date"), "20.11.2026");
  elements["assignment-case-date"].value = "21.11.2026";
  await elements["assignment-case-date"].fire("input");
  resolveResponse({ ok: true, json: async () => ({ name: "Найденный суд" }) });
  await pending;
  assert.equal(elements["assignment-court"].value, "Старый суд");
  assert.equal(elements["assignment-court-search"].disabled, false);
});

test("court lookup offers a conflicting court and keeps the selected document region", async () => {
  let resolveResponse;
  const picker = new Control(); picker.dataset.optionsUrl = "/assignments/1/court-lookup";
  const region = new Select([
    new Option("Стандартный комплект", "standard", true, true),
    new Option("Краснодарский край", "krasnodar"),
  ]);
  const elements = {
    "assignment-court-picker": picker,
    "assignment-court-search": new Control(), "assignment-court": new Control("Проверенный суд"),
    "assignment-case-number": new Control("А40-123/2026"), "assignment-case-date": new Control("20.11.2026"),
    "assignment-court-status": new Control(),
    "assignment-court-option": new Control(), "assignment-court-apply": new Control(),
    "assignment-region": region,
  };
  start(elements, () => new Promise((resolve) => { resolveResponse = resolve; }));
  const pending = elements["assignment-court-search"].fire("click");
  region.value = "krasnodar";
  resolveResponse({ ok: true, json: async () => ({ name: "Найденный суд", region: "standard" }) });
  await pending;
  assert.equal(elements["assignment-court"].value, "Проверенный суд");
  assert.equal(region.value, "krasnodar");
  assert.equal(elements["assignment-court-option"].hidden, false);
  assert.match(elements["assignment-court-status"].textContent, /Найденный суд.*Стандартный комплект/);
  await elements["assignment-court-apply"].fire("click");
  assert.equal(elements["assignment-court"].value, "Найденный суд");
  assert.equal(region.value, "krasnodar");
  assert.equal(elements["assignment-court-option"].hidden, true);
  assert.equal(elements["assignment-court"].focused, true);

  const secondLookup = elements["assignment-court-search"].fire("click");
  resolveResponse({ ok: true, json: async () => ({ name: "Другой суд", region: "standard" }) });
  await secondLookup;
  assert.equal(elements["assignment-court-option"].hidden, false);
  elements["assignment-case-date"].value = "21.11.2026";
  await elements["assignment-case-date"].fire("input");
  assert.equal(elements["assignment-court-option"].hidden, true);
  await elements["assignment-court-apply"].fire("click");
  assert.equal(elements["assignment-court"].value, "Найденный суд");
});

test("practitioner search retains current reference until employee chooses a result", async () => {
  const picker = new Control(); picker.dataset.optionsUrl = "/assignments/1/practitioner-options";
  const reference = new Control("42");
  const practitioner = new Control("Текущий управляющий");
  const query = new Control("Текущий управляющий");
  const list = new Control();
  list.replaceChildren = (...children) => { list.children = children; };
  let search;
  const elements = {
    "assignment-practitioner-picker": picker, "assignment-practitioner-query": query,
    "assignment-practitioner-reference": reference, "assignment-practitioner-name": practitioner,
    "assignment-practitioner-options": list, "assignment-practitioner-clear": new Control(),
    "assignment-practitioner-legacy": new Control(), "assignment-practitioner-status": new Control(),
  };
  let reply;
  start(elements, () => new Promise(resolve => { reply = resolve; }), {}, handler => { search = handler; });
  query.value = "Старый запрос";
  await query.fire("input");
  const old = search();
  const oldReply = reply;
  query.value = "Петров";
  await query.fire("input");
  const request = search();
  reply({ ok: true, json: async () => ({ options: [{ id: "51", name: "Петров Пётр", registry_number: "7" }] }) });
  await request;
  oldReply({ ok: true, json: async () => ({ options: [] }) });
  await old;
  assert.equal(list.children[0].textContent, "Петров Пётр · № 7");
  assert.equal(reference.value, "42");
  assert.equal(practitioner.value, "Текущий управляющий");
  await query.fire("keydown", { key: "ArrowDown" });
  await query.fire("keydown", { key: "Enter" });
  assert.equal(reference.value, "51");
  assert.equal(practitioner.value, "Петров Пётр");
  await elements["assignment-practitioner-clear"].fire("click");
  assert.equal(reference.value, "");
});

test("refusal hides normal-only controls and retains entries before saving", async () => {
  const mode = new Control("normal");
  const hearing = new Control("30.11.2026");
  hearing.name = "next_hearing";
  const practitioner = new Control("");
  const normalSections = [new Control(), new Control(), new Control()];
  const flags = [new Control(""), new Control("")];
  const comments = new Control("Комментарий сотрудника");
  const notice = new Control();
  const missingPractitioner = new Control(); missingPractitioner.dataset.completionField = "practitioner_reference";
  const missingNotice = new Control();
  missingNotice.querySelectorAll = () => [missingPractitioner];
  const form = new Control();
  form.elements = { namedItem: () => practitioner };
  form.querySelectorAll = (selector) => {
    if (selector === "[data-normal-workflow]") return [hearing, practitioner];
    if (selector === "[data-normal-workflow-section]") return normalSections;
    assert.equal(selector, "[data-workflow-flag]");
    return flags;
  };
  start({ "assignment-workflow-mode": mode, "assignment-edit-form": form,
    "assignment-refusal-notice": notice, "assignment-comments": comments,
    "assignment-missing-notice": missingNotice,
  }, () => assert.fail("No network is needed"));
  mode.value = "refusal";
  await mode.fire("change");
  await form.fire("change");
  assert.equal(comments.value, "Отказ");
  assert.deepEqual(flags.map((item) => item.value), ["1", "1"]);
  assert.equal(practitioner.disabled, true);
  assert.equal(hearing.disabled, true);
  assert.equal(hearing.value, "30.11.2026");
  assert.equal(notice.hidden, false);
  assert.ok(normalSections.every((item) => item.hidden));
  assert.equal(missingPractitioner.hidden, true);
  assert.equal(missingNotice.hidden, true);
  const sent = new Map();
  await form.fire("formdata", { formData: sent });
  assert.equal(sent.get("next_hearing"), "30.11.2026");
  assert.equal(sent.get("comments"), "Комментарий сотрудника");
  mode.value = "normal";
  await mode.fire("change");
  await form.fire("change");
  assert.equal(comments.value, "Комментарий сотрудника");
  assert.deepEqual(flags.map((item) => item.value), ["", ""]);
  assert.equal(hearing.disabled, false);
  assert.ok(normalSections.every((item) => !item.hidden));
  assert.equal(missingPractitioner.hidden, false);
  assert.equal(missingNotice.hidden, false);
});
