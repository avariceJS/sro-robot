(function () {
  "use strict";
  // Preserve the server's cursor order on reset. Only reorder the current page.
  for (const table of document.querySelectorAll("table[data-sortable]")) {
    const body = table.tBodies[0];
    const original = Array.from(body.rows);
    const headers = table.querySelectorAll("th[data-sort]");
    const collator = new Intl.Collator("ru", { numeric: true, sensitivity: "base" });
    for (const header of headers) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = header.textContent;
      button.title = "Сортировать на этой странице";
      button.setAttribute("aria-label", button.textContent + ". Сортировать на этой странице");
      header.replaceChildren(button);
      button.addEventListener("click", () => {
        const previous = header.getAttribute("aria-sort");
        for (const item of headers) item.removeAttribute("aria-sort");
        const rows = [...original];
        if (previous !== "descending") {
          const direction = previous === "ascending" ? -1 : 1;
          header.setAttribute("aria-sort", direction === 1 ? "ascending" : "descending");
          const value = row => {
            const cell = row.cells[header.cellIndex];
            return header.dataset.sort === "date" ? cell.querySelector("time").dateTime
              : cell.querySelector(".primary-link")?.textContent || cell.innerText.trim();
          };
          rows.sort((a, b) => direction * collator.compare(value(a), value(b)));
        }
        body.append(...rows);
        table.parentElement.scrollTop = 0;
      });
    }
  }

  // Keep the real assignment link for keyboard and modified clicks.
  document.getElementById("assignment-rows")?.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey || event.target.closest("a, button, input, select, textarea") ||
        window.getSelection()?.isCollapsed === false) return;
    event.target.closest("tr")?.querySelector("a.primary-link")?.click();
  });

  const pollWarning = document.getElementById("poll-warning");
  if (document.getElementById("kad-receipts")) {
    let query = "";
    const normalize = value => value.toLowerCase().replace(/ё/g, "е").replace(/a/g, "а")
      .replace(/[‐‑‒–—−]/g, "-").replace(/[\s№]/g, "");
    function filterRows() {
      const field = document.getElementById("kad-filter");
      if (!field) { query = ""; return; }
      if (field.value !== query) field.value = query;
      const term = normalize(query);
      let found = false;
      for (const row of document.querySelectorAll("#kad-receipts tbody tr")) {
        row.hidden = term !== "" && ![row.cells[0], row.cells[1]].some(cell => normalize(cell.textContent).includes(term));
        if (!row.hidden) found = true;
      }
      document.getElementById("kad-filter-empty").hidden = found;
    }
    document.addEventListener("input", event => {
      if (event.target.id !== "kad-filter") return;
      query = event.target.value;
      filterRows();
    });
    document.addEventListener("htmx:afterSwap", filterRows);
    window.addEventListener("pageshow", () => {
      query = document.getElementById("kad-filter")?.value || "";
      filterRows();
    });
  }
  if (pollWarning) {
    let lastFragment;
    function readingQueue(target) {
      if (!target?.matches("[data-poll-preserve-focus]")) return false;
      const field = target.querySelector("#kad-lookup");
      return target.contains(document.activeElement) || (field && field.value !== field.defaultValue);
    }
    document.addEventListener("htmx:beforeRequest", (event) => {
      const triggers = event.detail.elt.getAttribute("hx-trigger") || "";
      const target = event.detail.target;
      if (/(?:^|,)\s*every\s/.test(triggers) && !event.detail.requestConfig?.triggeringEvent &&
          (document.hidden || readingQueue(target))) {
        event.preventDefault();
      }
    });
    document.addEventListener("htmx:beforeSwap", event => {
      const target = event.detail.target;
      if (!event.detail.requestConfig?.triggeringEvent && readingQueue(target)) event.preventDefault();
      const { xhr, shouldSwap } = event.detail;
      if (xhr.status === 204) pollWarning.hidden = true;
      if (shouldSwap && xhr.status === 200 && target?.matches("#task-status, #task-dashboard")) {
        // Keep the focused link, selection and scroll position when a poll repeats.
        if (lastFragment === xhr.responseText) {
          event.detail.shouldSwap = false;
          pollWarning.hidden = true;
        }
        lastFragment = xhr.responseText;
      }
    });
    for (const event of ["htmx:sendError", "htmx:responseError", "htmx:timeout", "htmx:afterSwap"]) {
      document.addEventListener(event, () => { pollWarning.hidden = event === "htmx:afterSwap"; });
    }
  }

  const album = document.getElementById("sro-shot-album");
  if (album) {
    const slides = [...album.querySelectorAll("[data-shot-slide]")];
    const [previous, next] = album.querySelectorAll("[data-shot-step]");
    const title = album.querySelector("[data-shot-title]");
    let active = 0;
    function show(index) {
      active = Math.max(0, Math.min(slides.length - 1, index));
      slides.forEach((slide, i) => { slide.hidden = i !== active; });
      title.textContent = slides[active].dataset.shotSlide;
      previous.setAttribute("aria-disabled", String(active === 0));
      next.setAttribute("aria-disabled", String(active === slides.length - 1));
    }
    previous.addEventListener("click", () => show(active - 1));
    next.addEventListener("click", () => show(active + 1));
    album.addEventListener("keydown", event => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      show(active + (event.key === "ArrowRight" ? 1 : -1));
    });
    show(0);
    album.querySelector("[data-shot-controls]").hidden = false;
  }

  const navToggle = document.getElementById("app-nav-toggle");
  if (navToggle) {
    navToggle.hidden = false;
    navToggle.parentElement.addEventListener("keydown", event => {
      if (event.key === "Escape" && navToggle.getAttribute("aria-expanded") === "true") {
        navToggle.setAttribute("aria-expanded", "false");
        navToggle.focus();
      }
    });
    navToggle.addEventListener("click", () => {
      navToggle.setAttribute("aria-expanded", String(navToggle.getAttribute("aria-expanded") !== "true"));
    });
  }

  function showLocalTimes() {
    const receiptTimes = document.querySelectorAll("time[data-local-time]");
    if (!receiptTimes.length) return;
    const format = new Intl.DateTimeFormat("ru-RU", {
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });
    for (const time of receiptTimes) {
      if (!/(Z|[+-]\d{2}:\d{2})$/.test(time.dateTime)) continue;
      const timestamp = Date.parse(time.dateTime);
      if (Number.isFinite(timestamp)) time.textContent = format.format(timestamp).replace(", ", " ");
    }
  }

  showLocalTimes();
  if (pollWarning) document.addEventListener("htmx:afterSwap", showLocalTimes);

  let zoom = 1;
  let rotation = 0;

  for (const viewer of document.querySelectorAll("[data-tiff-preview]")) {
    const image = viewer.querySelector("#source-image");
    const imagePane = viewer.querySelector("[data-tiff-page-image]");
    const label = viewer.querySelector("[data-tiff-page-label]");
    const notice = viewer.querySelector("[data-tiff-page-notice]");
    const retryButton = viewer.querySelector("[data-tiff-page-retry]");
    const previousButton = viewer.querySelector('[data-tiff-page-step="-1"]');
    const nextButton = viewer.querySelector('[data-tiff-page-step="1"]');
    if (!image || !imagePane || !label || !notice || !retryButton || !previousButton || !nextButton || !viewer.dataset.previewUrl) continue;

    let currentPage = 1;
    let pageCount = 0;
    let loading = false;
    let requestId = 0;
    let objectUrl = null;
    let failedPage = null;
    const sourcePageJump = viewer.dataset.sourcePageJump !== undefined;

    function announcePageChange(page) {
      image.dataset.loadedPage = String(page);
      image.dispatchEvent?.(new Event("source-pagechange"));
    }

    function announcePageAvailability() {
      if (sourcePageJump) {
        viewer.dataset.sourcePageAvailable = String(!loading && pageCount > 0 ? currentPage : 0);
        viewer.dispatchEvent(new Event("source-page-availability"));
      }
    }

    async function loadPage(page) {
      if (loading || page < 1 || (pageCount > 0 && page > pageCount)) return;
      loading = true;
      announcePageAvailability();
      const thisRequest = ++requestId;
      const previewUrl = viewer.dataset.previewUrl;
      let candidateUrl = null;
      let canRetry = true;
      failedPage = null;
      previousButton.disabled = true;
      nextButton.disabled = true;
      retryButton.disabled = true;
      notice.hidden = true;
      label.textContent = `Загрузка страницы ${page}…`;
      try {
        let response;
        for (let attempt = 0; attempt < 2; attempt += 1) {
          if (thisRequest !== requestId) return;
          const separator = previewUrl.includes("?") ? "&" : "?";
          response = await fetch(`${previewUrl}${separator}page=${page}`, {
            credentials: "same-origin",
            cache: "no-store",
            headers: { Accept: "image/png" },
            signal: AbortSignal.timeout(30000),
          });
          if (response.status !== 503 || attempt === 1) break;
          const retryAfter = Number(response.headers.get("Retry-After") ?? 1);
          const delayMs = Number.isFinite(retryAfter)
            ? Math.max(0, Math.min(2000, retryAfter * 1000))
            : 1000;
          await new Promise((resolve) => window.setTimeout(resolve, delayMs));
        }
        if (!response.ok) {
          canRetry = response.status >= 500 || response.status === 408 || response.status === 429;
          throw new Error(`HTTP ${response.status}`);
        }
        const count = Number(response.headers.get("X-Document-Page-Count"));
        const blob = await response.blob();
        if (thisRequest !== requestId) return;
        if (!Number.isInteger(count) || count < page || !["image/png", "image/jpeg"].includes(blob.type)) {
          throw new Error("Invalid preview response");
        }
        // Decode before replacing the image that the employee is reviewing.
        const candidate = new Image();
        candidateUrl = URL.createObjectURL(blob);
        candidate.src = candidateUrl;
        await candidate.decode();
        if (thisRequest !== requestId) return;
        image.src = candidateUrl;
        if (objectUrl) URL.revokeObjectURL(objectUrl);
        objectUrl = candidateUrl;
        candidateUrl = null;
        imagePane.hidden = false;
        currentPage = page;
        pageCount = count;
        viewer.dataset.pageCount = String(count);
        label.textContent = `Страница ${currentPage} из ${pageCount}`;
        image.alt = `Страница документа ${currentPage} из ${pageCount}`;
        image.dataset.photoSpread = response.headers.get("X-Photo-Spread") || "0";
        image.dataset.photoSplit = response.headers.get("X-Photo-Split") || "";
        image.dataset.documentFrame = response.headers.get("X-Document-Frame") || "";
        announcePageChange(page);
        if (document.activeElement === retryButton) label.focus({ preventScroll: true });
        retryButton.hidden = true;
      } catch {
        if (thisRequest !== requestId) return;
        label.textContent = pageCount > 0
          ? `Страница ${currentPage} из ${pageCount}`
          : "Страница недоступна";
        imagePane.hidden = pageCount === 0 && !(image.complete && image.naturalWidth && image.hasAttribute("src"));
        notice.textContent = `Страница ${page} не загрузилась. Оригинал можно скачать выше.`;
        notice.hidden = false;
        failedPage = canRetry ? page : null;
        retryButton.hidden = !canRetry;
        if (sourcePageJump && !canRetry) viewer.dispatchEvent(new Event("source-page-cancel"));
      } finally {
        if (candidateUrl) URL.revokeObjectURL(candidateUrl);
        if (thisRequest === requestId) {
          loading = false;
          retryButton.disabled = false;
          previousButton.disabled = currentPage <= 1;
          nextButton.disabled = pageCount === 0 || currentPage >= pageCount;
          announcePageAvailability();
        }
      }
    }

    function navigatePage(page) {
      if (sourcePageJump) viewer.dispatchEvent(new Event("source-page-cancel"));
      loadPage(page);
    }
    previousButton.addEventListener("click", () => navigatePage(currentPage - 1));
    nextButton.addEventListener("click", () => navigatePage(currentPage + 1));
    if (sourcePageJump) {
      viewer.addEventListener("source-page-interrupt", () => {
        if (!loading || !pageCount) return;
        // A newer field selection supersedes even a page already decoding.
        requestId += 1;
        loading = false;
        label.textContent = `Страница ${currentPage} из ${pageCount}`;
        previousButton.disabled = currentPage <= 1;
        nextButton.disabled = currentPage >= pageCount;
        retryButton.hidden = true;
        announcePageAvailability();
        viewer.dispatchEvent(new Event("source-page-cancel"));
      });
      viewer.addEventListener("source-page-request", (event) => {
        const page = event.detail;
        if (loading || !Number.isInteger(page) || page < 1 || page > pageCount || page === currentPage) return;
        event.preventDefault();
        loadPage(page);
      });
    }
    retryButton.addEventListener("click", () => {
      if (failedPage !== null) loadPage(failedPage);
    });
    viewer.addEventListener("source-documentchange", () => {
      currentPage = 1;
      pageCount = 0;
      delete viewer.dataset.pageCount;
      loading = false;
      image.removeAttribute("src");
      delete image.dataset.documentFrame;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      objectUrl = null;
      retryButton.hidden = true;
      announcePageChange(0);
      loadPage(1);
    });
    if (viewer.dataset.previewOnVisible !== undefined && typeof IntersectionObserver === "function") {
      const observer = new IntersectionObserver(([entry]) => {
        if (!entry.isIntersecting) return;
        observer.disconnect();
        loadPage(1);
      }, { rootMargin: "64px" });
      observer.observe(viewer);
    } else {
      loadPage(1);
    }
  }

  function hasUnsavedChanges(form) {
    return Array.from(form.elements || []).some((control) => {
      if (!("value" in control) || control.readOnly || control.dataset?.unsavedIgnore !== undefined) return false;
      if (control.tagName === "BUTTON" || ["submit", "button", "reset"].includes(control.type)) return false;
      if (control.type === "checkbox" || control.type === "radio") {
        return control.checked !== control.defaultChecked;
      }
      if (control.tagName === "SELECT") {
        const options = Array.from(control.options);
        if (control.multiple) return options.some(option => option.selected !== option.defaultSelected);
        // A dropdown can select its first enabled option without a selected attribute.
        const defaultOption = options.findLast(option => option.defaultSelected)
          ?? (control.size <= 1 ? options.find(option => !option.disabled && !option.closest("optgroup[disabled]")) : undefined);
        return options.some(option => option.selected !== (option === defaultOption));
      }
      const defaultValue = String(control.defaultValue ?? "");
      const initialValue = ["text", "search", "tel", "password"].includes(control.type)
        ? defaultValue.replace(/[\r\n]/g, "") : defaultValue;
      return String(control.value) !== initialValue;
    });
  }

  const review = document.getElementById("review-form");
  const innNote = document.getElementById("inn-note");
  if (innNote) {
    const inn = review.elements.namedItem("inn");
    const send = review.elements.namedItem("save_to_sro") || review.elements.namedItem("save_to_test");
    const emptyMessage = innNote.textContent;
    const updateInn = () => {
      const number = inn.value.replace(/[\s-]/g, "");
      const check = weights => weights.reduce((sum, w, i) => sum + w * Number(number[i]), 0) % 11 % 10;
      const valid = /^\d{12}$/.test(number) && new Set(number).size > 1
        && check([7,2,4,10,3,5,9,4,6,8]) === Number(number[10])
        && check([3,7,2,4,10,3,5,9,4,6,8]) === Number(number[11]);
      const invalid = Boolean(inn.value.trim()) && !valid;
      send.disabled = invalid;
      innNote.hidden = valid;
      innNote.textContent = invalid ? "Проверьте 12 цифр ИНН. Если в акте его нет, оставьте поле пустым." : emptyMessage;
      inn.setAttribute("aria-invalid", String(invalid));
    };
    inn.addEventListener("input", updateInn);
    inn.addEventListener("change", updateInn);
    window.addEventListener("pageshow", updateInn);
    updateInn();
  }
  const debtorKind = review?.querySelector('select[name="entity_kind"]');
  if (debtorKind) {
    const optionalRows = review.querySelectorAll("[data-review-field-kind]");
    const send = review.elements.namedItem("save_to_sro");
    const note = review.querySelector("[data-direct-save-note]");
    const showApplicableFields = () => {
      if (send) {
        send.hidden = send.disabled = debtorKind.value !== "legal_entity";
        if (note) note.hidden = send.hidden;
      }
      for (const row of optionalRows) {
        const input = row.querySelector("input,textarea");
        row.hidden = Boolean(debtorKind.value && debtorKind.value !== row.dataset.reviewFieldKind
          && !input.value.trim() && document.activeElement !== input);
      }
    };
    review.addEventListener("input", showApplicableFields);
    debtorKind.addEventListener("change", showApplicableFields);
    showApplicableFields();
  }

  for (const note of document.querySelectorAll("[data-address-omission]")) {
    const input = note.closest("form").elements.namedItem("address");
    const showOmission = () => { note.hidden = Boolean(input.value.trim()); };
    input.addEventListener("input", showOmission);
    showOmission();
  }

  if (review) {
    const rows = Array.from(review.querySelectorAll("[data-review-key]"), row => {
      const field = document.getElementById(row.dataset.reviewKey);
      return {row, field, initial: field.value};
    });
    const updateAttention = () => {
      const address = review.elements.namedItem("address")?.value.trim();
      for (const {row, field, initial} of rows) {
        const missing = !field.value.trim() && (row.hasAttribute("data-review-important")
          || (field.name === "address_kind" && address));
        const uncertain = row.hasAttribute("data-review-uncertain") && field.value === initial;
        row.classList.toggle("needs-attention", !row.hidden && !field.disabled && (missing || uncertain));
      }
    };
    review.addEventListener("input", updateAttention);
    review.addEventListener("change", updateAttention);
    updateAttention();
  }

  const guardedForms = new Map();
  for (const form of document.querySelectorAll("form[data-unsaved-guard]")) {
    const state = { submitting: false };
    form.addEventListener("submit", () => {
      state.submitting = true;
    });
    if (form.id) guardedForms.set(form.id, state);
    window.addEventListener("beforeunload", (event) => {
      const initiallyDirty = form.dataset?.unsavedInitiallyDirty === "true";
      if (state.submitting || (!initiallyDirty && !hasUnsavedChanges(form))) return;
      event.preventDefault();
      event.returnValue = "";
    });
  }

  for (const form of document.querySelectorAll("form[data-unsaved-submit-target]")) {
    const state = guardedForms.get(form.dataset.unsavedSubmitTarget);
    if (state) {
      form.addEventListener("submit", () => {
        state.submitting = true;
      });
    }
  }

  const transfer = document.getElementById("assignment-transfer");
  if (transfer) {
    const form = document.getElementById("assignment-edit-form");
    const warning = document.getElementById("assignment-transfer-unsaved");
    const status = transfer.querySelector("[data-transfer-status]");
    const check = document.getElementById("assignment-registry-check");
    const result = document.getElementById("assignment-registry-result");
    const controls = document.getElementById("assignment-sro-bindings");
    const save = document.getElementById("assignment-bind");
    const verify = document.getElementById("assignment-verify-save");
    const feedback = document.getElementById("assignment-bind-status");
    const choices = document.getElementById("assignment-choices");
    const courts = document.getElementById("assignment-courts");
    const outgoing = document.getElementById("assignment-outgoing");
    const documents = {
      incoming: document.getElementById("assignment-incoming-choices"),
      outgoing: document.getElementById("assignment-outgoing-choices"),
    };
    const progress = document.getElementById("assignment-progress");
    const record = document.getElementById("assignment-sro-record");
    const conflict = document.getElementById("assignment-sro-conflict");
    const packageLink = document.getElementById("assignment-package");
    let proof = "";
    let revision = 0;
    let stale = false;
    const clearCheck = () => {
      revision++;
      if (result) result.textContent = "";
      if (conflict && !conflict.hidden) {
        conflict.hidden = true;
        conflict.removeAttribute("href");
        feedback.textContent = "";
      }
      proof = "";
      if (choices) {
        if (!choices.hidden) feedback.textContent = "";
        choices.hidden = courts.hidden = outgoing.hidden = true;
        courts.querySelector("[data-court-options]").replaceChildren();
        outgoing.querySelector("input").checked = false;
        for (const group of Object.values(documents)) {
          group.hidden = true;
          group.onchange = null;
          group.querySelector("[data-options]").replaceChildren();
        }
      }
    };
    const refresh = () => {
      const dirty = form.dataset.unsavedInitiallyDirty === "true" || hasUnsavedChanges(form);
      transfer.hidden = dirty || stale;
      warning.hidden = !transfer.hidden;
      if (transfer.hidden) {
        status.textContent = "";
        clearCheck();
      }
      return !transfer.hidden;
    };
    form.addEventListener("input", refresh);
    form.addEventListener("change", refresh);
    window.addEventListener("pageshow", () => { clearCheck(); refresh(); });
    transfer.addEventListener("click", (event) => {
      if (!refresh()) event.preventDefault();
    }, true);
    refresh();
    if (check && result) {
      check.hidden = false;
      check.addEventListener("click", async (event) => {
        if (event.defaultPrevented || check.disabled || !refresh()) return;
        clearCheck();
        const current = revision;
        check.disabled = true;
        result.textContent = "Проверяем номер дела…";
        const messages = new Map([
          ["candidate", "Есть назначение с этим номером дела. Сверьте должника и дату акта в реестре."],
          ["multiple", "Поиск вернул несколько записей. Сверьте их в реестре."],
          ["not_found", "По этому номеру дела реестр не показал записей."],
        ]);
        try {
          const response = await fetch(check.dataset.url, {
            method: "POST", credentials: "same-origin", redirect: "error",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ scope: check.dataset.scope }),
            signal: AbortSignal.timeout(105000),
          });
          if (response.status === 409 || response.status === 403) {
            stale = true;
            warning.textContent = "Данные или доступ изменились. Обновите страницу для сверки.";
            refresh();
            return;
          }
          const payload = await response.json();
          if (current !== revision || !refresh()) return;
          if (!response.ok || !messages.has(payload.result)) {
            result.textContent = typeof payload.detail === "string" ? payload.detail : "Проверьте дело в реестре вручную.";
            return;
          }
          result.textContent = messages.get(payload.result);
        } catch {
          if (current === revision) result.textContent = "Ответ не получен. Проверьте дело в реестре вручную.";
        } finally {
          check.disabled = false;
        }
      });
    }
    if (controls && save && verify && choices && feedback && check) {
      controls.hidden = false;
      let verified = ["saved", "existing"].includes(save.dataset.state);
      const setProgress = (text, tone) => {
        progress.textContent = text;
        progress.dataset.state = tone;
      };
      const reconcile = message => {
        setProgress("Требует сверки", "needs_review");
        save.hidden = true;
        record.hidden = true;
        record.removeAttribute("href");
        feedback.textContent = message;
      };
      const option = (container, name, index, text, url, linkText, basis) => {
        const row = document.createElement("p");
        const caption = document.createDocumentFragment();
        if (basis) {
          const evidence = document.createElement("strong");
          evidence.textContent = basis;
          caption.append(evidence, document.createElement("br"));
        }
        caption.append(text);
        if (name) {
          const radio = document.createElement("input");
          radio.type = "radio";
          radio.name = "assignment-" + name + "-choice";
          radio.value = String(index);
          const label = document.createElement("label");
          label.append(radio, " ", caption);
          row.append(label);
        } else {
          row.append(caption);
        }
        const link = document.createElement("a");
        link.href = url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = linkText + " ↗";
        row.append(" · ", link);
        container.append(row);
      };
      const showChoices = payload => {
        const options = courts.querySelector("[data-court-options]");
        payload.courts.forEach((url, index) => {
          const address = payload.addresses[index];
          option(options, "court", index, "Запись " + (index + 1) + (address ? " · " + address : ""),
            url, "Открыть карточку суда");
        });
        courts.hidden = !payload.courts.length;
        for (const [name, group] of Object.entries(documents)) {
          const items = payload[name];
          const needsChoice = items.length > 1 || (name === "incoming" && items[0]?.incomplete);
          group.hidden = !items.length;
          items.forEach((item, index) => {
            const label = [item.number ? "№ " + item.number : "Номер не указан",
              item.document_date && "документ от " + item.document_date,
              item.registration && "регистрация № " + item.registration + (item.date ? " от " + item.date : "")];
            let basis;
            if (name === "outgoing") {
              const {actDate, docket} = group.dataset;
              if (item.link_basis === "act" && actDate && docket) {
                basis = "Совпало определение от " + actDate + " по делу " + docket;
              } else if (item.link_basis === "debtor") {
                basis = item.debtor ? "Совпал должник · " + item.debtor : "Совпал ИНН должника";
              } else {
                basis = "Связь не подтверждена";
              }
            }
            if (name !== "outgoing" || item.link_basis !== "debtor") label.push(item.debtor || "Должник не указан");
            if (name === "incoming" && item.incomplete) label.push("Сверьте должника и дело");
            option(group.querySelector("[data-options]"), needsChoice ? name : null, index,
              label.filter(Boolean).join(" · "), item.url, "Открыть документ", basis);
          });
          if (name === "outgoing") {
            const update = () => {
              const index = needsChoice ? group.querySelector("input:checked")?.value : 0;
              outgoing.hidden = !items[index]?.incomplete;
              outgoing.querySelector("input").checked = false;
            };
            group.onchange = update;
            update();
          }
        }
        proof = payload.token;
        choices.hidden = false;
        setProgress("Требует сверки", "needs_review");
        feedback.textContent = "Уточните реквизиты выше и нажмите «Сохранить назначение в СРО».";
        choices.querySelector("fieldset:not([hidden]) input, p:not([hidden]) > label > input")?.focus();
      };
      const showReceipt = payload => {
        verified = save.hidden = true;
        setProgress(payload.result === "saved" ? "Сохранено в СРО" : "Уже есть в СРО", "done");
        feedback.textContent = payload.result === "saved"
          ? "Назначение сохранено и проверено в СРОАрбитре." : "Назначение уже есть в СРОАрбитре. Реквизиты и связи совпадают.";
        feedback.textContent += " Проверьте файлы в комплекте.";
        record.href = payload.url;
        record.hidden = false;
        const target = new URL(packageLink.href);
        target.searchParams.set("collecting", "1");
        packageLink.href = target.href;
      };
      const recoverReceipt = async current => {
        // The save response may have been lost after commit. Only read the
        // local proof. The interactive registry check can also initiate prints.
        reconcile("Проверяем, сохранилось ли назначение. Повторно его не отправляем.");
        for (const delay of [0, 1200, 2400]) {
          if (delay) await new Promise(resolve => setTimeout(resolve, delay));
          if (current !== revision || !refresh()) break;
          try {
            const response = await fetch(save.dataset.receipt, {
              credentials: "same-origin", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(5000),
            });
            if (response.status === 409 || response.status >= 500) continue;
            if (!response.ok) break;
            const proof = await response.json();
            if (current !== revision || !refresh()) break;
            if (["saved", "existing"].includes(proof.result)
                && /^https:\/\/sroarbitr\.sro-service\.ru\/register\/assignment_card\.aspx\?id=[a-f0-9-]{36}$/i.test(proof.url)) {
              showReceipt(proof);
              return;
            }
            break;
          } catch { /* Bounded reads only. */ }
        }
        reconcile("Подтверждения пока нет. Нажмите «Сверить сохранение». Повторно не отправляйте.");
      };
      const submit = async (event, action) => {
        if (event.defaultPrevented || save.disabled || check.disabled || !refresh()
            || (action === "submit" && save.hidden)) return;
        const request = {scope: check.dataset.scope, action, token: "", employee: Number(save.dataset.employee)};
        if (action === "submit" && proof) {
          for (const [name, group, label] of [
            ["court", courts, "запись суда"], ["incoming", documents.incoming, "входящий документ"],
            ["outgoing", documents.outgoing, "исходящий документ"],
          ]) {
            if (!group.querySelector("input")) continue;
            const selected = group.querySelector("input:checked");
            if (!selected) {
              feedback.textContent = "Выберите " + label + ".";
              return;
            }
            request[name] = Number(selected.value);
          }
          if (!outgoing.hidden && !outgoing.querySelector("input").checked) {
            feedback.textContent = "Подтвердите исходящий документ.";
            return;
          }
          request.token = proof;
          request.confirm_outgoing = !outgoing.hidden;
        }
        clearCheck();
        const current = revision;
        save.disabled = verify.disabled = check.disabled = form.inert = true;
        setProgress(action === "submit" ? "Сохраняется в СРО" : "Сверяем с СРО", "recognizing");
        feedback.textContent = action === "submit"
          ? "Проверяем реквизиты и сохраняем назначение в СРОАрбитре…"
          : "Сверяем сохранённое назначение с реестром СРОАрбитра…";
        try {
          const response = await fetch(save.dataset.url, {
            method: "POST", credentials: "same-origin", redirect: "error",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(request),
            signal: AbortSignal.timeout(300000),
          });
          const payload = await response.json();
          if (current !== revision || !refresh()) {
            reconcile("Страница изменилась. Сверьте сохранение в СРО.");
            return;
          }
          if (!response.ok) {
            const detail = typeof payload.detail === "string" ? payload.detail : "Проверьте результат в реестре.";
            const outcome = response.headers.get("X-Assignment-Outcome");
            if (response.status === 409 && outcome === "conflict") {
              reconcile(detail);
              if (typeof payload.url === "string" &&
                  /^https:\/\/sroarbitr\.sro-service\.ru\/register\/assignment_card\.aspx\?id=[a-f0-9-]{36}$/i.test(payload.url)) {
                conflict.href = payload.url;
                conflict.hidden = false;
              }
            } else if (outcome === "uncertain" || save.hidden) {
              reconcile(detail);
            } else if (response.status >= 500 && action === "submit") {
              await recoverReceipt(current);
            } else {
              setProgress("Проверьте данные", "failed");
              feedback.textContent = detail;
            }
          } else if (payload.result === "choose" && !verified) {
            save.hidden = false;
            showChoices(payload);
          } else if ((payload.result === "existing" || payload.result === "saved") && payload.url) {
            showReceipt(payload);
          } else if (action === "check" && payload.result === "ready" && !verified) {
            setProgress("Готово к сохранению", "");
            save.hidden = false;
            feedback.textContent = "Соответствующее назначение в СРОАрбитре не найдено.";
          } else {
            reconcile("Результат не подтверждён. Нажмите «Сверить сохранение».");
          }
        } catch {
          if (action === "submit") await recoverReceipt(current);
          else reconcile("Ответ не получен. Нажмите «Сверить сохранение».");
        } finally {
          save.disabled = verify.disabled = check.disabled = form.inert = false;
        }
      };
      save.addEventListener("click", event => submit(event, "submit"));
      verify.addEventListener("click", event => submit(event, "check"));
    }
    if (navigator.clipboard?.writeText) {
      for (const button of transfer.querySelectorAll("[data-transfer-copy]")) {
        button.hidden = false;
        button.addEventListener("click", async (event) => {
          if (event.defaultPrevented) return;
          const row = button.closest("tr");
          try {
            await navigator.clipboard.writeText(row.querySelector("[data-transfer-value]").textContent.trim());
            status.textContent = "Скопировано поле «" + row.querySelector("th").textContent + "».";
          } catch {
            status.textContent = "Выделите значение в таблице и скопируйте вручную.";
          }
        });
      }
    }
  }

  const outgoingCopy = document.getElementById("assignment-outgoing-copy");
  if (outgoingCopy && navigator.clipboard?.writeText) {
    const form = outgoingCopy.form;
    const associationFields = ["case_number", "case_date", "outgoing_number"]
      .map((name) => form.elements.namedItem(name));
    const debtor = document.getElementById("assignment-outgoing-debtor");
    const status = document.getElementById("assignment-outgoing-copy-status");
    outgoingCopy.hidden = false;
    outgoingCopy.addEventListener("click", async () => {
      if (form.dataset.unsavedInitiallyDirty === "true" ||
          associationFields.some((field) => field.value !== field.defaultValue)) {
        status.textContent = "Сохраните изменения перед копированием.";
        return;
      }
      try {
        await navigator.clipboard.writeText(debtor.textContent.trim());
        status.textContent = "Имя должника скопировано.";
      } catch {
        status.textContent = "Выделите и скопируйте имя должника вручную.";
      }
    });
  }

  document.addEventListener("error", (event) => {
    const image = event.target;
    if (!(image instanceof HTMLImageElement) || image.id !== "source-image") return;
    if (image.closest("[data-tiff-preview]")) return;
    const viewport = image.closest(".image-preview-viewport");
    if (!viewport) return;
    const notice = document.createElement("p");
    notice.className = "field-warning";
    notice.setAttribute("role", "status");
    notice.textContent = "Предпросмотр недоступен или превышает безопасный размер. Скачайте оригинал выше.";
    image.replaceWith(notice);
  }, true);

  const documentMenu = document.getElementById("review-document-menu");
  documentMenu?.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !documentMenu.open) return;
    documentMenu.open = false;
    documentMenu.querySelector("summary").focus();
  });

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    if (documentMenu?.open && !documentMenu.contains(target)) documentMenu.open = false;

    const sourcePageLink = target.closest("[data-review-source-page]");
    if (sourcePageLink && !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      const viewer = document.querySelector("[data-source-page-jump]");
      const page = Number(sourcePageLink.dataset.reviewSourcePage);
      if (viewer && (Number(viewer.dataset.sourcePageAvailable) === page ||
          !viewer.dispatchEvent(new CustomEvent("source-page-request", { detail: page, cancelable: true })))) {
        event.preventDefault();
        viewer.dispatchEvent(new Event("source-page-cancel"));
        viewer.scrollIntoView({ block: "nearest" });
      }
      return;
    }

    const conflictButton = target.closest("[data-conflict-copy]");
    if (conflictButton) {
      const form = document.getElementById(conflictButton.dataset.form);
      const input = form?.elements.namedItem(conflictButton.dataset.target);
      if (input && "value" in input) {
        input.value = conflictButton.dataset.value;
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.focus();
      }
      return;
    }

    const image = document.getElementById("source-image");
    if (!image) return;
    const transformTarget = image.closest("[data-source-image-stage]") || image;

    const zoomButton = target.closest("[data-image-zoom]");
    if (zoomButton) {
      const action = zoomButton.dataset.imageZoom;
      zoom = action === "reset"
        ? 1
        : Math.min(3, Math.max(0.5, zoom + (action === "in" ? 0.25 : -0.25)));
      transformTarget.style.transform = `scale(${zoom}) rotate(${rotation}deg)`;
      const zoomLabel = document.querySelector('[data-image-zoom="reset"]');
      if (zoomLabel) zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
      return;
    }

    const rotateButton = target.closest("[data-image-rotate]");
    if (rotateButton) {
      rotation = (rotation + Number(rotateButton.dataset.imageRotate) + 360) % 360;
      transformTarget.style.transform = `scale(${zoom}) rotate(${rotation}deg)`;
    }
  });
})();
