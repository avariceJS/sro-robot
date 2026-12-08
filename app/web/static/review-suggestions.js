(() => {
  function updateField(field, value) {
    field.value = value;
    field.dispatchEvent(new Event("input", { bubbles: true }));
    field.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function copyDisposition(button) {
    const form = button.form;
    const { expected, updates } = JSON.parse(button.dataset.reviewDisposition);
    const status = button.parentElement.querySelector("[data-review-disposition-status]");
    const targets = Object.entries(updates).map(([name, value]) => [form.elements.namedItem(name), value]);
    if (!Object.entries(expected).every(([name, value]) => form.elements.namedItem(name)?.value === value)
        || targets.some(([field]) => !field || field.disabled || field.readOnly || field.value)) {
      status.textContent = "Поля изменились. Сверьте нужные значения с PDF.";
      return;
    }
    for (const [field, value] of targets) updateField(field, value);
    status.textContent = "Реквизиты подставлены. Проверьте поля и подтвердите данные.";
    button.disabled = true;
    targets[0][0].focus();
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-review-suggestion-copy]");
    if (!button) {
      const disposition = event.target.closest("[data-review-disposition]");
      if (disposition) copyDisposition(disposition);
      return;
    }

    const field = document.getElementById(button.dataset.reviewSuggestionCopy);
    if (!field || field.disabled || field.readOnly) return;

    updateField(field, button.dataset.suggestionValue || "");
    field.focus();
    button.textContent = "Перенесено — проверьте поле и сохраните изменение";
  });
})();
