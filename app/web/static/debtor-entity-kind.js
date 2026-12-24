(() => {
  const form = document.querySelector("[data-entity-kind-form]");
  if (!form) return;
  const select = form.querySelector("[data-entity-kind-select]");
  const groups = [...form.querySelectorAll("[data-entity-kind-fields]")];
  let activeKind = select.value;

  const hasChanges = (control) => {
    if (control.type === "checkbox" || control.type === "radio") {
      return control.checked !== control.defaultChecked;
    }
    if (control.tagName === "SELECT") {
      return [...control.options].some((option) => option.selected !== option.defaultSelected);
    }
    return String(control.value) !== String(control.defaultValue ?? "");
  };

  const update = () => {
    for (const group of groups) {
      const active = group.dataset.entityKindFields === select.value;
      group.hidden = !active;
      for (const field of group.querySelectorAll("input, textarea, select")) field.disabled = !active;
    }
  };

  select.addEventListener("change", () => {
    const previousGroup = groups.find((group) => group.dataset.entityKindFields === activeKind);
    const previousFields = [...(previousGroup?.querySelectorAll("input, textarea, select") || [])];
    const pendingValues = form.dataset.entityKindPending === "true"
      && previousFields.some((control) => "value" in control && String(control.value).trim() !== "");
    if (pendingValues || previousFields.some(hasChanges)) {
      const confirmed = window.confirm(
        "Введённые сведения для текущего типа карточки будут очищены. Продолжить?",
      );
      if (!confirmed) {
        select.value = activeKind;
        update();
        return;
      }
      previousFields.forEach((control) => {
        if ("value" in control) {
          control.value = "";
          if ("defaultValue" in control) control.defaultValue = "";
        }
        if ("checked" in control) {
          control.checked = false;
          if ("defaultChecked" in control) control.defaultChecked = false;
        }
        if (control.tagName === "SELECT") {
          for (const option of control.options) {
            option.selected = option.value === "";
            option.defaultSelected = option.selected;
          }
        }
      });
      form.dataset.entityKindPending = "false";
      form.dataset.unsavedInitiallyDirty = "false";
    }
    activeKind = select.value;
    update();
  });
  update();

  if (!form.dataset.sroLookup && form.dataset.entityKindPending !== "true") return;
  const employee = form.elements.namedItem("employee");
  for (const group of groups) {
    const button = group.querySelector("[data-sro-search]");
    const status = group.querySelector("[role=status]");
    const fields = [...group.querySelectorAll("input, textarea, select")];
    const inn = group.querySelector("[name=inn]");
    const kind = group.dataset.entityKindFields;
    const company = kind === "legal_entity";
    const filled = new Map();
    let sourceInn = "";
    if (!group.hidden && form.dataset.entityKindPending === "true" && inn.defaultValue.trim()) {
      // A validation response retains values but no longer knows which came from SRO.
      const identity = fields.filter(field => ["first_name", "last_name", "middle_name", "debtor_name",
        "legal_name", "short_name", "ogrn", "ogrnip", "kpp"].includes(field.name) && field.defaultValue.trim());
      form.addEventListener("submit", event => {
        const number = inn.value.trim();
        if (event.submitter?.value === "cancel" || group.hidden || form.dataset.entityKindPending !== "true"
            || number === inn.defaultValue.trim() || (sourceInn && number === sourceInn)
            || !identity.some(field => field.value.trim() === field.defaultValue.trim())) return;
        if (!window.confirm("ИНН изменён. Часть прежних реквизитов осталась в форме. Вы сверили их с должником?")) {
          event.preventDefault();
          event.stopImmediatePropagation();
          inn.focus();
        }
      }, true);
    }
    if (!form.dataset.sroLookup) continue;
    let revision = 0;
    const invalidate = () => {
      revision++;
      status.replaceChildren();
      button.disabled = false;
      // A different INN must not inherit the previous lookup's suggestions.
      if (inn.value.trim() !== sourceInn) {
        for (const [field, value] of filled) {
          if (field.value === value) field.value = "";
        }
        filled.clear();
        sourceInn = "";
      }
    };
    for (const event of ["input", "change", "submit"]) form.addEventListener(event, invalidate);
    window.addEventListener("pageshow", invalidate);
    const link = (url, text) => {
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      anchor.textContent = text + " ↗";
      status.append(" ", anchor);
    };
    inn.addEventListener("keydown", event => {
      // The first submit button cancels this form.
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      if (event.repeat || button.disabled) return;
      button.focus();
      button.click();
    });
    button.addEventListener("click", async () => {
      if (button.disabled || group.hidden || inn.disabled || kind !== select.value) return;
      invalidate();
      const number = inn.value.trim();
      if (!(company ? /^\d{10}$/ : /^\d{12}$/).test(number)) {
        status.textContent = company ? "Введите 10 цифр ИНН организации." : "Введите 12 цифр ИНН.";
        inn.focus();
        return;
      }
      const current = revision;
      const initial = fields.map(field => field.value);
      const actor = employee.value;
      button.disabled = true;
      status.textContent = "Ищем должника в СРО…";
      try {
        const response = await fetch(form.dataset.sroLookup, {
          method: "POST", mode: "same-origin", redirect: "error", cache: "no-store",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({employee: Number(actor), entity_kind: kind, inn: number}),
          signal: AbortSignal.timeout(90000),
        });
        const result = await response.json();
        if (current !== revision) return;
        if (employee.value !== actor || kind !== select.value || group.hidden
            || fields.some((field, index) => field.value !== initial[index])) {
          invalidate();
          return;
        }
        if (!response.ok) {
          status.textContent = typeof result.detail === "string" ? result.detail : "Проверьте ИНН и повторите поиск.";
          return;
        }
        if (typeof result.existing === "string" && /^\/debtors\/[1-9]\d*$/.test(result.existing)) {
          status.textContent = "Карточка уже есть в Office.";
          link(result.existing, "Открыть карточку");
          return;
        }
        const values = result.values;
        const card = new URL(result.url);
        const path = company ? "/register/firm_card.aspx" : "/register/person_card.aspx";
        if (values?.inn !== number || card.origin !== "https://sroarbitr.sro-service.ru"
            || card.pathname.toLowerCase() !== path || card.hash || card.username || card.password
            || !/^\?id=[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(card.search)
            || card.search.endsWith("00000000-0000-0000-0000-000000000000")) {
          status.textContent = "Карточка СРО не совпала с запросом. Сверьте ИНН и тип должника.";
          return;
        }
        // Compare all returned identity fields together. The employee's act is independent.
        const supplied = fields.filter(field => Object.hasOwn(values, field.name));
        if (supplied.some(field => field.value.trim() && field.value.trim() !== values[field.name])) {
          status.textContent = "Данные в форме отличаются. Поля оставлены без изменений.";
        } else {
          sourceInn = number;
          for (const field of supplied) {
            const value = values[field.name];
            if (field.value.trim() || typeof value !== "string" || !value.trim()) continue;
            field.value = value;
            filled.set(field, field.value);
          }
          status.textContent = "Проверьте данные перед подтверждением.";
        }
        link(card.href, "Сверить карточку в СРО");
      } catch {
        if (current === revision) status.textContent = "Не удалось получить ответ СРО. Повторите поиск.";
      } finally {
        if (current === revision) button.disabled = false;
      }
    });
  }
})();
