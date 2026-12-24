"use strict";

const applicantPicker = document.getElementById("applicant-debtor-picker");
if (applicantPicker) {
  const query = document.getElementById("applicant-debtor-query");
  const searchButton = document.getElementById("applicant-debtor-search");
  const options = document.getElementById("applicant-debtor-options");
  const bindForm = document.getElementById("applicant-debtor-bind");
  const bindButton = document.getElementById("applicant-debtor-bind-button");
  const status = document.getElementById("applicant-debtor-search-status");
  let searchSequence = 0;

  function clearOptions(message) {
    options.replaceChildren(new Option(message, ""));
    options.disabled = true;
    bindButton.disabled = true;
  }

  async function searchCards() {
    const value = query.value.trim();
    const sequence = ++searchSequence;
    if (value.length < 2) {
      clearOptions("Введите не менее двух символов");
      status.textContent = "Укажите имя или ИНН для поиска среди проверенных карточек.";
      return;
    }
    searchButton.disabled = true;
    clearOptions("Ищем проверенные карточки…");
    status.textContent = "";
    try {
      const endpoint = new URL(applicantPicker.dataset.optionsUrl, window.location.origin);
      endpoint.searchParams.set("q", value);
      const response = await fetch(endpoint, {
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      let payload;
      try { payload = await response.json(); } catch { payload = null; }
      if (sequence !== searchSequence) return;
      if (!response.ok || !payload || !Array.isArray(payload.options)) {
        throw new Error(payload?.detail || `HTTP ${response.status}`);
      }
      options.replaceChildren(new Option(payload.options.length
        ? "Выберите проверенную карточку" : "Совпадений нет", ""));
      for (const card of payload.options) {
        const option = new Option(
          `${card.display_name}${card.inn ? ` · ИНН ${card.inn}` : ""}`,
          String(card.id),
        );
        option.dataset.entityKind = card.entity_kind || "";
        options.add(option);
      }
      options.disabled = payload.options.length === 0;
      status.textContent = payload.options.length
        ? `Найдено проверенных карточек: ${payload.options.length}. Выберите нужную карточку.`
        : "Подтверждённых совпадений нет. Черновик назначения не изменён.";
    } catch (error) {
      if (sequence !== searchSequence) return;
      clearOptions("Список недоступен");
      status.textContent = `Не удалось загрузить список проверенных карточек: ${error.message}`;
    } finally {
      if (sequence === searchSequence) searchButton.disabled = false;
    }
  }

  searchButton.addEventListener("click", searchCards);
  query.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      searchButton.click();
    }
  });
  query.addEventListener("input", () => {
    searchSequence += 1;
    searchButton.disabled = false;
    clearOptions("Повторите поиск после изменения запроса");
    status.textContent = "";
  });
  options.addEventListener("change", () => {
    bindButton.disabled = !options.value;
  });
  bindForm.addEventListener("submit", async (event) => {
    if (!options.value) {
      event.preventDefault();
      status.textContent = "Выберите проверенную карточку из списка.";
      return;
    }
    const editForm = document.getElementById("assignment-edit-form");
    const hasUnsavedChanges = editForm && Array.from(editForm.elements).some((control) => {
      if (!("value" in control) || control.type === "submit" || control.type === "button") return false;
      if (control.type === "checkbox" || control.type === "radio") return control.checked !== control.defaultChecked;
      if (control.tagName === "SELECT") return Array.from(control.options).some((option) => option.selected !== option.defaultSelected);
      return String(control.value) !== String(control.defaultValue ?? "");
    });
    if (hasUnsavedChanges) {
      event.preventDefault();
      status.textContent = "Сначала сохраните изменения полей назначения. Затем выберите карточку ещё раз.";
      return;
    }
    event.preventDefault();
    bindButton.disabled = true;
    status.textContent = "Сохраняем выбранную связь с проверенной карточкой…";
    try {
      const response = await fetch(bindForm.action, {
        method: "POST",
        credentials: "same-origin",
        redirect: "follow",
        headers: { Accept: "text/html", "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams(new FormData(bindForm)),
      });
      if (response.redirected && new URL(response.url).searchParams.get("saved") === "1") {
        window.location.assign(response.url);
        return;
      }
      let payload = null;
      try { payload = await response.json(); } catch { payload = null; }
      status.textContent = payload?.detail || `Не удалось связать карточку (HTTP ${response.status}). Черновик не изменён.`;
      bindButton.disabled = false;
    } catch (_error) {
      status.textContent = "Ответ о связывании не получен. Обновите страницу и проверьте состояние назначения перед повтором.";
      bindButton.disabled = false;
    }
  });
}

const sourceSelect = document.getElementById("assignment-source-select");
const sourcePreview = document.getElementById("assignment-source-preview");
if (sourcePreview) {
  const download = document.getElementById("assignment-source-download");
  const current = document.getElementById("assignment-source-current");
  const pageButtons = document.querySelectorAll("[data-assignment-source-page]");

  function syncSourcePageButtons() {
    const availablePage = Number(sourcePreview.dataset.sourcePageAvailable);
    const primarySelected = !sourceSelect || sourceSelect.value === sourceSelect.dataset.primarySource;
    for (const button of pageButtons) button.disabled = !availablePage || !primarySelected;
  }
  sourcePreview.addEventListener("source-page-availability", syncSourcePageButtons);
  syncSourcePageButtons();

  sourceSelect?.addEventListener("change", () => {
    const option = sourceSelect.selectedOptions[0];
    if (!option || !download || !current) return;
    sourcePreview.dataset.previewUrl = option.dataset.previewUrl;
    sourcePreview.dispatchEvent(new Event("source-documentchange"));
    download.href = option.dataset.downloadUrl;
    current.textContent = option.textContent;
  });

  for (const button of pageButtons) {
    button.addEventListener("click", () => {
      if (button.disabled || (sourceSelect && sourceSelect.value !== sourceSelect.dataset.primarySource)) return;
      const page = Number(button.dataset.assignmentSourcePage);
      const request = new CustomEvent("source-page-request", { detail: page, cancelable: true });
      if (page === Number(sourcePreview.dataset.sourcePageAvailable) || !sourcePreview.dispatchEvent(request)) {
        sourcePreview.scrollIntoView({ block: "nearest" });
      }
    });
  }
}

const packageEvidence = document.querySelector(".assignment-package-evidence");
if (packageEvidence) {
  const packageSelect = document.getElementById("assignment-package-select");
  const taskSelect = document.getElementById("assignment-package-task-select");
  const previous = document.getElementById("assignment-package-previous");
  const next = document.getElementById("assignment-package-next");
  const pageLabel = document.getElementById("assignment-package-page");
  const status = document.getElementById("assignment-package-evidence-status");
  const showButton = document.getElementById("assignment-package-show-document");
  const download = document.getElementById("assignment-package-download");
  const preview = document.getElementById("assignment-package-preview");
  const urlTemplate = packageEvidence.dataset.documentsUrlTemplate;
  let currentPage = 1;
  let pageCount = 1;
  let requestSequence = 0;

  function clearDocument() {
    preview.removeAttribute("src");
    preview.hidden = true;
    download.removeAttribute("href");
    download.hidden = true;
  }

  function resetTaskOptions(label) {
    taskSelect.replaceChildren(new Option(label, ""));
    taskSelect.disabled = true;
    showButton.disabled = true;
    previous.disabled = true;
    next.disabled = true;
    pageLabel.textContent = "Страница —";
    clearDocument();
  }

  async function loadPage(page) {
    const packageId = packageSelect.value;
    const sequence = ++requestSequence;
    resetTaskOptions(packageId ? "Загрузка заданий…" : "Сначала выберите папку");
    status.textContent = "";
    if (!packageId) return;
    const endpoint = urlTemplate.replace(/\/0\/documents$/, `/${encodeURIComponent(packageId)}/documents`);
    const url = new URL(endpoint, window.location.origin);
    url.searchParams.set("page", String(page));
    try {
      const response = await fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" });
      const payload = await response.json();
      if (sequence !== requestSequence) return;
      if (!response.ok) {
        resetTaskOptions("Список недоступен");
        status.textContent = payload.detail || "Не удалось сверить состав папки. Обновите страницу.";
        return;
      }
      currentPage = payload.page;
      pageCount = payload.page_count;
      resetTaskOptions(payload.documents.length ? "Выберите точное задание" : "В папке нет активных заданий");
      for (const item of payload.documents) {
        const option = new Option(item.label, String(item.task_id));
        option.dataset.previewSupported = String(item.preview_supported);
        taskSelect.add(option);
      }
      taskSelect.disabled = payload.documents.length === 0;
      previous.disabled = currentPage <= 1;
      next.disabled = currentPage >= pageCount;
      pageLabel.textContent = `Страница ${currentPage} из ${pageCount}`;
      status.textContent = `${payload.package_title}: ${payload.total} заданий. Поля назначения остаются в форме без изменений.`;
    } catch (_error) {
      if (sequence !== requestSequence) return;
      resetTaskOptions("Список недоступен");
      status.textContent = "Не удалось загрузить список документов. Проверьте соединение и повторите.";
    }
  }

  packageSelect.addEventListener("change", () => loadPage(1));
  taskSelect.addEventListener("change", () => {
    requestSequence += 1;
    const option = taskSelect.selectedOptions[0];
    const previewSupported = option?.dataset.previewSupported === "true";
    showButton.disabled = !taskSelect.value;
    showButton.textContent = taskSelect.value && !previewSupported
      ? "Проверить и скачать оригинал"
      : "Показать выбранный документ";
    clearDocument();
    status.textContent = "";
  });
  previous.addEventListener("click", () => loadPage(Math.max(1, currentPage - 1)));
  next.addEventListener("click", () => loadPage(Math.min(pageCount, currentPage + 1)));
  showButton.addEventListener("click", async () => {
    const packageId = packageSelect.value;
    const taskId = taskSelect.value;
    if (!packageId || !taskId) return;
    const sequence = ++requestSequence;
    clearDocument();
    showButton.disabled = true;
    status.textContent = "Повторно сверяем членство перед открытием документа…";
    const endpoint = urlTemplate.replace(/\/0\/documents$/, `/${encodeURIComponent(packageId)}/documents`);
    const url = new URL(endpoint, window.location.origin);
    url.searchParams.set("page", String(currentPage));
    url.searchParams.set("task_id", taskId);
    try {
      const response = await fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" });
      const payload = await response.json();
      if (sequence !== requestSequence) return;
      if (!response.ok) {
        const staleMessage = payload.detail || "Состав папки изменился. Обновите список.";
        clearDocument();
        await loadPage(currentPage);
        if (packageSelect.value === packageId) status.textContent = staleMessage;
        return;
      }
      const selected = payload.documents.find((item) => String(item.task_id) === taskId);
      if (!selected) {
        clearDocument();
        status.textContent = "Задание больше не состоит в этой папке. Обновите список.";
        await loadPage(currentPage);
        return;
      }
      if (!selected.preview_supported) {
        clearDocument();
        status.textContent = "Для этого формата доступно только скачивание оригинала.";
        download.href = selected.download_url;
        download.hidden = false;
        return;
      }
      preview.src = selected.preview_url;
      preview.hidden = false;
      download.href = selected.download_url;
      download.hidden = false;
      status.textContent = `Открыто: ${selected.label}. Документ не изменяет назначение.`;
    } catch (_error) {
      if (sequence === requestSequence) {
        clearDocument();
        status.textContent = "Не удалось проверить членство. Документ не открыт.";
      }
    } finally {
      if (sequence === requestSequence) {
        showButton.disabled = !taskSelect.value;
      }
    }
  });
}

const courtPicker = document.getElementById("assignment-court-picker");
if (courtPicker?.dataset.optionsUrl) {
  const search = document.getElementById("assignment-court-search");
  const court = document.getElementById("assignment-court");
  const caseNumber = document.getElementById("assignment-case-number");
  const caseDate = document.getElementById("assignment-case-date");
  const status = document.getElementById("assignment-court-status");
  const option = document.getElementById("assignment-court-option");
  const apply = document.getElementById("assignment-court-apply");
  const region = document.getElementById("assignment-region");
  let candidate = null;
  let requestSequence = 0;
  const clearCandidate = () => {
    candidate = null;
    option.hidden = true;
  };
  const invalidate = () => {
    requestSequence += 1;
    search.disabled = false;
    clearCandidate();
    status.textContent = "Номер дела или дата изменены. Повторите поиск суда.";
  };
  caseNumber.addEventListener("input", invalidate);
  caseDate.addEventListener("input", invalidate);
  court.addEventListener("input", () => {
    requestSequence += 1;
    search.disabled = false;
    clearCandidate();
    status.textContent = "";
  });
  const showResult = (message, regionId) => {
    const suggestedRegion = Array.from(region?.options || []).find((item) => item.value === regionId);
    status.textContent = suggestedRegion && region.value !== regionId
      ? `${message} Рекомендуемый комплект документов — «${suggestedRegion.textContent}».`
      : message;
  };
  const setCourt = (result) => {
    court.value = result.name;
    court.dispatchEvent(new Event("change", { bubbles: true }));
    showResult("Сверьте название суда с актом.", result.region);
  };
  apply.addEventListener("click", () => {
    if (!candidate) return;
    setCourt(candidate);
    clearCandidate();
    court.focus();
  });
  search.addEventListener("click", async () => {
    clearCandidate();
    if (!caseNumber.value.trim() || !caseDate.value.trim()) {
      status.textContent = "Для поиска суда укажите номер дела и дату судебного акта.";
      return;
    }
    const sequence = ++requestSequence;
    search.disabled = true;
    status.textContent = "Ищем суд по делу и дате акта…";
    try {
      const endpoint = new URL(courtPicker.dataset.optionsUrl, window.location.origin);
      endpoint.searchParams.set("case_number", caseNumber.value.trim());
      endpoint.searchParams.set("case_date", caseDate.value.trim());
      const response = await fetch(endpoint, {
        credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" },
      });
      const payload = await response.json();
      if (sequence !== requestSequence) return;
      if (!response.ok) throw new Error(payload?.detail || `HTTP ${response.status}`);
      if (typeof payload.name !== "string" || !payload.name.trim()) {
        status.textContent = "Суд не найден. Сверьте номер дела, дату и название по акту. Введённое название сохранено в форме.";
        return;
      }
      if (court.value.trim() && court.value.trim() !== payload.name.trim()) {
        candidate = payload;
        option.hidden = false;
        showResult(`Найден суд «${payload.name}». Сверьте его с актом.`, payload.region);
      } else {
        setCourt(payload);
      }
    } catch (_error) {
      if (sequence === requestSequence) status.textContent = "Поиск суда недоступен. Введённое название остаётся без изменений.";
    } finally {
      if (sequence === requestSequence) search.disabled = false;
    }
  });
}

const practitionerPicker = document.getElementById("assignment-practitioner-picker");
if (practitionerPicker?.dataset.optionsUrl) {
  const query = document.getElementById("assignment-practitioner-query");
  const reference = document.getElementById("assignment-practitioner-reference");
  const practitioner = document.getElementById("assignment-practitioner-name");
  const list = document.getElementById("assignment-practitioner-options");
  const clear = document.getElementById("assignment-practitioner-clear");
  const legacy = document.getElementById("assignment-practitioner-legacy");
  const conflict = document.getElementById("assignment-practitioner-conflict");
  const status = document.getElementById("assignment-practitioner-status");
  let searchTimer;
  let requestSequence = 0;
  let results = [];
  let activeIndex = -1;

  function closeResults() {
    clearTimeout(searchTimer);
    requestSequence += 1;
    results = [];
    activeIndex = -1;
    list.replaceChildren();
    list.hidden = true;
    query.setAttribute("aria-expanded", "false");
    query.removeAttribute("aria-activedescendant");
    status.textContent = "";
  }

  function applyChoice(id, name) {
    closeResults();
    reference.value = id;
    practitioner.value = name;
    query.value = name;
    clear.hidden = !id && !name;
    legacy.hidden = !name || Boolean(id);
    reference.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function highlight(index) {
    if (activeIndex >= 0) list.children[activeIndex].setAttribute("aria-selected", "false");
    activeIndex = index;
    const option = list.children[index];
    option.setAttribute("aria-selected", "true");
    query.setAttribute("aria-activedescendant", option.id);
    option.scrollIntoView({ block: "nearest" });
  }

  async function search(value, sequence) {
    status.textContent = "Ищем в реестре СРО…";
    try {
      const endpoint = new URL(practitionerPicker.dataset.optionsUrl, window.location.origin);
      endpoint.searchParams.set("q", value);
      const response = await fetch(endpoint, {
        credentials: "same-origin", cache: "no-store", headers: { Accept: "application/json" },
      });
      const payload = await response.json();
      if (sequence !== requestSequence || query.disabled) return;
      if (!response.ok || !Array.isArray(payload?.options)) throw new Error(`HTTP ${response.status}`);
      results = payload.options.filter(item => typeof item?.id === "string" && item.id &&
        typeof item.name === "string" && item.name);
      if (!results.length) {
        status.textContent = "В реестре СРО совпадений нет.";
        return;
      }
      list.replaceChildren(...results.map((item, index) => {
        const option = document.createElement("li");
        option.id = `assignment-practitioner-option-${index}`;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        option.textContent = item.registry_number ? `${item.name} · № ${item.registry_number}` : item.name;
        option.addEventListener("click", () => applyChoice(item.id, item.name));
        return option;
      }));
      status.textContent = "";
      list.hidden = false;
      query.setAttribute("aria-expanded", "true");
    } catch (_error) {
      if (sequence === requestSequence && !query.disabled) status.textContent = "Справочник управляющих недоступен.";
    }
  }

  query.addEventListener("input", () => {
    closeResults();
    const value = query.value.trim();
    if (value.length < 2 && !/^\d$/.test(value)) return;
    const sequence = requestSequence;
    searchTimer = setTimeout(() => search(value, sequence), 200);
  });
  query.addEventListener("blur", () => {
    closeResults();
    query.value = practitioner.value;
  });
  query.addEventListener("keydown", event => {
    if (event.key === "Escape" && (query.value !== practitioner.value || !list.hidden)) {
      event.preventDefault();
      closeResults();
      query.value = practitioner.value;
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (activeIndex >= 0) applyChoice(results[activeIndex].id, results[activeIndex].name);
    } else if (results.length && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      event.preventDefault();
      const direction = event.key === "ArrowDown" ? 1 : -1;
      const next = activeIndex < 0 && direction < 0 ? results.length - 1
        : (activeIndex + direction + results.length) % results.length;
      highlight(next);
    }
  });
  list.addEventListener("pointerdown", event => event.preventDefault());
  clear.addEventListener("click", () => {
    applyChoice("", "");
    query.focus();
  });
  conflict?.addEventListener("click", () => {
    applyChoice(conflict.dataset.reference, conflict.dataset.name);
    query.focus();
  });
}

const workflowMode = document.getElementById("assignment-workflow-mode");
if (workflowMode) {
  const form = document.getElementById("assignment-edit-form");
  const notice = document.getElementById("assignment-refusal-notice");
  const comments = document.getElementById("assignment-comments");
  const normalSections = form.querySelectorAll("[data-normal-workflow-section]");
  const flags = Array.from(form.querySelectorAll("[data-workflow-flag]"));
  let wasRefusal = workflowMode.value === "refusal";
  let normalComment = wasRefusal && comments.value === "Отказ" ? "" : comments.value;
  const applyMode = () => {
    const refusal = workflowMode.value === "refusal";
    if (refusal && !wasRefusal) normalComment = comments.value;
    if (refusal) {
      comments.value = "Отказ";
    } else if (wasRefusal) {
      comments.value = normalComment;
    }
    notice.hidden = !refusal;
    for (const section of normalSections) section.hidden = refusal;
    for (const control of form.querySelectorAll("[data-normal-workflow]")) control.disabled = refusal;
    for (const control of flags) control.value = refusal ? "1" : "";
    // Keep normal-mode values in the form while comparing alternatives;
    // the server clears practitioner and hearing fields only when refusal is saved.
    comments.readOnly = refusal;
    comments.setAttribute("aria-describedby", refusal ? "assignment-refusal-notice" : "");
    wasRefusal = refusal;
  };
  workflowMode.addEventListener("change", applyMode);
  workflowMode.addEventListener("input", applyMode);
  form.addEventListener("formdata", ({formData}) => {
    // Keep the alternate entries recoverable after a validation failure.
    // A successful refusal always clears them in update_assignment_draft.
    if (workflowMode.value !== "refusal") return;
    for (const field of form.querySelectorAll("[data-normal-workflow]")) {
      if (field.name) formData.set(field.name, field.value);
    }
    formData.set("comments", normalComment);
  });
  applyMode();
}

const assignmentSave = document.getElementById("assignment-save");
const assignmentStatus = document.getElementById("assignment-status");
if (assignmentSave && assignmentStatus && !assignmentSave.hasAttribute("data-return-to-search")) {
  assignmentStatus.addEventListener("change", () => {
    assignmentSave.textContent = assignmentStatus.value === "ready_for_review"
      ? "Сохранить и выйти" : "Сохранить черновик";
  });
}

const missingNotice = document.getElementById("assignment-missing-notice");
if (missingNotice) {
  const form = document.getElementById("assignment-edit-form");
  const rows = Array.from(missingNotice.querySelectorAll("[data-completion-field]"), (item) => ({
    item, control: form.elements.namedItem(item.dataset.completionField),
  }));
  const updateMissing = () => {
    for (const { item, control } of rows) {
      item.hidden = !control || control.disabled || Boolean(control.value.trim());
    }
    missingNotice.hidden = rows.every(({ item }) => item.hidden);
  };
  form.addEventListener("input", updateMissing);
  form.addEventListener("change", updateMissing);
  updateMissing();
}
