import assert from "node:assert/strict";
import { before, test } from "node:test";

let click;
before(async () => {
  globalThis.document = { addEventListener(_type, callback) { click = callback; } };
  await import("../app/web/static/review-suggestions.js");
});

test("candidate transfer only copies into the matching editable input and dispatches normal form events", () => {
  const events = [];
  const field = {
    value: "",
    disabled: false,
    readOnly: false,
    dispatchEvent(event) { events.push(event.type); },
    focus() { events.push("focus"); },
  };
  const button = {
    dataset: {
      reviewSuggestionCopy: "inn",
      suggestionValue: "772881234508",
    },
    textContent: "Перенести в поле",
  };
  globalThis.document = {
    getElementById(id) { return id === "inn" ? field : null; },
  };

  click({ target: { closest(selector) {
    assert.equal(selector, "[data-review-suggestion-copy]");
    return button;
  } } });

  assert.equal(field.value, "772881234508");
  assert.deepEqual(events, ["input", "change", "focus"]);
  assert.match(button.textContent, /сохраните изменение/);

  field.disabled = true;
  field.value = "unchanged";
  events.length = 0;
  click({ target: { closest: () => button } });
  assert.equal(field.value, "unchanged");
  assert.deepEqual(events, []);
});

test("disposition copy applies the whole suggestion only while the matching review fields are unchanged", () => {
  const status = {};
  const events = [];
  const inputs = new Map(Object.entries({ first_name: "Анна", inn: "", address: "" }).map(([name, value]) => [name, {
    value,
    dispatchEvent(event) { events.push([name, event.type]); },
    focus() { events.push([name, "focus"]); },
  }]));
  const button = {
    form: { elements: { namedItem: (name) => inputs.get(name) } },
    parentElement: { querySelector: () => status },
    dataset: { reviewDisposition: JSON.stringify({
      expected: { first_name: "Анна", inn: "", address: "" },
      updates: { inn: "990000000041", address: "г. Макетный, ул. Тестовая, д. 5" },
    }) },
  };
  const event = { target: { closest: (selector) => selector === "[data-review-disposition]" ? button : null } };

  inputs.get("inn").value = "990000000115";
  click(event);
  assert.match(status.textContent, /Поля изменились/);
  assert.equal(inputs.get("inn").value, "990000000115");
  assert.equal(inputs.get("address").value, "");
  assert.deepEqual(events, []);

  inputs.get("inn").value = "";
  click(event);
  assert.equal(inputs.get("inn").value, "990000000041");
  assert.equal(inputs.get("address").value, "г. Макетный, ул. Тестовая, д. 5");
  assert.equal(button.disabled, true);
  assert.deepEqual(events, [["inn", "input"], ["inn", "change"], ["address", "input"], ["address", "change"], ["inn", "focus"]]);
});
