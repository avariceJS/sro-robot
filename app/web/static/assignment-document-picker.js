"use strict";

for (const field of document.querySelectorAll(".assignment-doc-field[data-lookup]")) {
  const { lookup, direction, cardVersion } = field.dataset;
  const input = field.querySelector('[role="combobox"]');
  const list = field.querySelector('[role="grid"]');
  const status = field.querySelector('[role="status"]');
  const selected = field.querySelector("[data-document-selection]");
  const link = selected.querySelector("a");
  const controls = input.form.elements;
  const token = controls.namedItem(direction + "_choice");
  const docket = controls.namedItem("case_number");
  const date = controls.namedItem("case_date");
  const labels = {
    act: "✓ Совпадает определение",
    verified: "✓ Совпадает должник",
    incomplete: "Потребуется сверка",
    unlinked: "Нет привязки к делу или должнику",
    conflict: "Не совпадают реквизиты",
    unknown: "Не удалось сверить",
  };
  let timer;
  let current;
  let active = -1;
  let column = 0;

  function close() {
    clearTimeout(timer);
    current?.controller.abort();
    current = null;
    active = -1;
    column = 0;
    list.hidden = true;
    list.replaceChildren();
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    status.textContent = "";
  }

  function resetChoice() {
    close();
    token.value = "";
    link.removeAttribute("href");
    selected.hidden = true;
  }

  async function request(search, tickets) {
    const response = await fetch(lookup, {
      method: "POST", credentials: "same-origin", mode: "same-origin", cache: "no-store", redirect: "error",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...search.params, tickets }), signal: search.controller.signal,
    });
    const data = await response.json();
    if (!response.ok || !Array.isArray(data.options)) {
      throw new Error(typeof data.detail === "string" ? data.detail : "");
    }
    return data;
  }

  function paint(row, item) {
    const line = document.createElement("strong");
    line.textContent = item.number ? "№ " + item.number : "Рег. № " + item.registration;
    const extra = document.createElement("span");
    const registration = item.number && item.registration !== item.number ? "Рег. № " + item.registration : "";
    extra.textContent = [registration, item.date].filter(Boolean).join(" · ");
    const detail = document.createElement("small");
    const match = item.match ? labels[item.match] || labels.unknown : "Сверяем документ…";
    detail.textContent = [item.debtor, match].filter(Boolean).join(" · ");
    row.firstElementChild.replaceChildren(line, extra, detail);
    row.firstElementChild.setAttribute("aria-disabled", String(!item.token));
    row.classList.toggle("is-matched", Boolean(item.token) && ["act", "verified"].includes(item.match));
  }

  // Get only the cards visible in the list. Recalculate after each batch in
  // case the employee scrolled or changed the active row while it was loading.
  async function loadVisible() {
    const search = current;
    if (!search || list.hidden || search.loading) return;
    const rows = [...list.children];
    const batch = rows.map((row, i) => i).filter(i => !search.items[i].match && (
      i === active || (rows[i].offsetTop < list.scrollTop + list.clientHeight &&
        rows[i].offsetTop + rows[i].offsetHeight > list.scrollTop)
    )).sort((a, b) => Number(b === active) - Number(a === active)).slice(0, 5);
    if (!batch.length) return;
    search.loading = true;
    try {
      const data = await request(search, batch.map(i => search.items[i].ticket));
      if (current !== search) return;
      for (const i of batch) {
        const item = search.items[i];
        const result = data.options.find(detail => detail.ticket === item.ticket);
        if (result?.match && result.url === item.url) search.items[i] = result;
        else item.match = "unknown";
        paint(rows[i], search.items[i]);
      }
    } catch {
      if (current !== search) return;
      for (const i of batch) {
        search.items[i].match = "unknown";
        paint(rows[i], search.items[i]);
      }
      status.textContent = "Не удалось сверить документы. Повторите поиск.";
      return;
    } finally {
      search.loading = false;
    }
    loadVisible();
  }

  function highlight(index, cell = 0) {
    if (active >= 0) list.children[active].children[column].removeAttribute("aria-selected");
    active = index;
    column = cell;
    const row = list.children[index];
    row.children[column].setAttribute("aria-selected", "true");
    input.setAttribute("aria-activedescendant", row.children[column].id);
    row.scrollIntoView({ block: "nearest" });
    loadVisible();
  }

  function choose(index) {
    const item = current?.items[index];
    if (!item) return;
    if (!item.match) return highlight(index);
    if (!item.token || !item.number) return;
    close();
    input.value = item.number;
    token.value = item.token;
    selected.querySelector("span").textContent = "Рег. № " + item.registration + " от " + item.date;
    link.href = item.url;
    selected.hidden = false;
    token.dispatchEvent(new Event("input", { bubbles: true }));
  }

  async function search(query) {
    const state = current = {
      controller: new AbortController(),
      params: { direction, query, docket: docket.value, act_date: date.value, card_version: Number(cardVersion),
        employee: Number(controls.namedItem("employee").value), version: Number(controls.namedItem("version").value) },
    };
    status.textContent = "Поиск в СРОАрбитре…";
    try {
      const { options, limited } = await request(state);
      if (current !== state) return;
      if (!options.length) {
        status.textContent = "В СРОАрбитре ничего не найдено. Проверьте номер.";
        return;
      }
      state.items = options;
      list.replaceChildren(...options.map((item, i) => {
        if (!/^https:\/\/sroarbitr\.sro-service\.ru\/register\/doc_card\.aspx\?id=[0-9a-f-]{36}$/i.test(item.url)) {
          throw new Error("Не удалось проверить ссылку на документ.");
        }
        const row = document.createElement("div");
        row.setAttribute("role", "row");
        const cell = document.createElement("div");
        const action = document.createElement("div");
        for (const [n, child] of [cell, action].entries()) {
          child.id = list.id + "-" + i + "-" + n;
          child.setAttribute("role", "gridcell");
          row.append(child);
        }
        const open = document.createElement("a");
        open.href = item.url;
        open.target = "_blank";
        open.rel = "noopener noreferrer";
        open.tabIndex = -1;
        open.textContent = "↗";
        open.title = "Открыть в СРО · рег. № " + item.registration + " от " + item.date;
        open.setAttribute("aria-label", open.title);
        action.append(open);
        paint(row, item);
        cell.addEventListener("click", () => choose(i));
        return row;
      }));
      status.textContent = limited ? "Показаны первые " + options.length + " документов. Уточните номер." : "";
      list.hidden = false;
      list.scrollTop = 0;
      input.setAttribute("aria-expanded", "true");
      loadVisible();
    } catch (error) {
      if (current === state) status.textContent = error.name === "Error" && error.message
        ? error.message : "Поиск в СРОАрбитре недоступен. Можно ввести номер вручную.";
    }
  }

  function schedule(event) {
    if (event?.type === "input") resetChoice();
    else close();
    const query = input.value.trim().replace(/^№\s*/, "");
    if ((!token.value || token.value === "expired") && query.length >= 2 && query.length <= 120) {
      timer = setTimeout(search, 350, query);
    }
  }
  for (const control of [docket, date]) control.addEventListener("input", resetChoice);
  input.addEventListener("input", schedule);
  input.addEventListener("focus", schedule);
  input.addEventListener("blur", close);
  list.addEventListener("mousedown", event => event.preventDefault());
  list.addEventListener("scroll", loadVisible);
  input.addEventListener("keydown", event => {
    if (event.isComposing) return;
    const count = list.children.length;
    if (event.key === "Escape") {
      event.preventDefault();
      close();
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (active >= 0 && column === 1) list.children[active].querySelector("a").click();
      else if (active >= 0) choose(active);
    } else if (active >= 0 && ["ArrowLeft", "ArrowRight"].includes(event.key)) {
      event.preventDefault();
      highlight(active, event.key === "ArrowRight" ? 1 : 0);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!count) return schedule();
      const step = event.key === "ArrowDown" ? 1 : -1;
      highlight(active < 0 && step < 0 ? count - 1 : (active + step + count) % count, column);
    }
  });
}
