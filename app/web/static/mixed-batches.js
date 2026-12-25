(function (root) {
  "use strict";

  const GROUP_LABELS = {
    persons: "Физические лица",
    organizations: "Юридические лица и ИП",
    assignments: "Назначения этой партии",
    review: "Без категории",
    pending: "Загрузка и очередь распознавания",
  };
  const STATUS_LABELS = {
    new: "В очереди на распознавание",
    recognizing: "Распознаётся",
    needs_review: "Нужна проверка данных",
    approved: "Данные проверены",
    done: "Обработка завершена",
    duplicate: "Найден дубль",
    rejected: "Отклонено",
    writing: "Создаётся техническая карточка СРО и заполняется фотографиями",
    awaiting_preview: "Фотографии заполнены; карточка готова к проверке",
    add_started: "Попытка создания технической карточки началась; результат ещё не установлен",
    add_bound: "Техническая карточка создана; фотографии ожидают проверки",
    add_unknown: "Результат создания карточки неизвестен; повтор заблокирован до сверки",
    technical_card_preparing: "Подготовка технической карточки выполняется",
    technical_card_preview_ready: "Фотографии заполнены; карточка готова к проверке",
    technical_card_add_unknown: "Результат создания карточки неизвестен; нужна сверка в СРО перед повтором",
    technical_card_failed: "Не удалось подготовить карточку. Сверьте данные в СРО",
    failed: "Обработка остановлена",
    pending_ocr: "Ожидает распознавания",
    admitted: "Подготовка формы поставлена в очередь",
    withheld: "Подготовка формы не разрешена текущими данными",
    existing: "Запрос подготовки уже зарегистрирован",
    missing_task: "Задание не найдено",
    queue_uncertain: "Передача команды в очередь не подтверждена. Проверьте задание и СРО перед любым повтором",
    stale: "Данные изменились; обновите состояние перед повтором",
    manual_save_required: "Пакетное сохранение карточек физлиц отключено",
    save_requested: "Команда сохранения принята; ожидается подтверждение СРОАрбитра",
    save_started: "СРОАрбитр принял команду; ожидается сверка результата",
    saved: "Сохранение в СРОАрбитре подтверждено",
    save_unknown: "Исход сохранения неизвестен. Сверьте СРОАрбитр перед любым повтором",
    local_finalization_pending: "внутреннее оформление ожидает завершения",
    local_finalization_failed: "проверьте внутреннюю карточку и назначение",
    local_finalization_succeeded: "внутреннее оформление завершено",
    not_ready: "Сохранение не отправлено: форма больше не готова",
    stale_or_unavailable: "Сохранение не подтверждено; сверьте состояние задания перед повтором",
    state_uncertain: "Ответ не получен. Сверьте задание и СРО перед любым повтором",
    prepare_status_pending_ocr: "Подготовка формы ждёт OCR",
    prepare_status_admitted: "Создание технической карточки поставлено в очередь",
    prepare_status_withheld: "Создание карточки удержано для проверки",
    prepare_status_queue_uncertain: "Передача подготовки не подтверждена; проверьте состояние задания",
    assignment_status_draft: "Черновик назначения создан",
    assignment_status_awaiting_information: "Назначение ждёт сведений",
    assignment_status_ready_for_review: "Назначение готово к проверке",
  };
  const REASON_LABELS = {
    ocr_pending: "Ждём завершения распознавания.",
    ocr_failed: "Откройте документ для сверки. Остальные файлы обрабатываются отдельно.",
    explicit_applicant: "Черновик по заявителю. Выберите подтверждённую карточку должника и проверьте сведения об управляющем.",
    participant_role_uncertain: "Роль участника не подтверждена. Проверьте исходный документ и распознанные данные.",
    explicit_person_debtor: "Тип карточки определён для маршрутизации. Проверьте предложенные поля по оригиналу и снимок формы.",
    explicit_entity_debtor: "Тип карточки определён для маршрутизации. Проверьте предложенные поля по оригиналу и снимок формы.",
    review_person_candidate: "ФИО найдено, но роль должника требует проверки.",
    review_entity_candidate: "Найдены данные организации, но роль должника требует проверки.",
  };

  function randomRequestKey(cryptoApi) {
    if (!cryptoApi || typeof cryptoApi.getRandomValues !== "function") {
      throw new Error("Не удалось создать ключ запроса.");
    }
    return Array.from(cryptoApi.getRandomValues(new Uint8Array(24)), (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  async function readJSON(response) {
    let body;
    try { body = await response.json(); } catch (_error) { body = null; }
    if (!response.ok || !body || typeof body !== "object") {
      const detail = body && typeof body.detail === "string" ? body.detail : `HTTP ${response.status}`;
      throw new Error(detail);
    }
    return body;
  }

  async function getState(url, fetchImpl) {
    return readJSON(await fetchImpl(url, {
      method: "GET", credentials: "same-origin", headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(20000), redirect: "error", cache: "no-store",
    }));
  }

  async function postAction(url, payload, fetchImpl) {
    return readJSON(await fetchImpl(url, {
      method: "POST", credentials: "same-origin", redirect: "error", signal: AbortSignal.timeout(120000),
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }));
  }

  function text(node, value) {
    const label = value == null ? "" : String(value);
    if (node.textContent !== label) node.textContent = label;
    return node;
  }

  function link(documentApi, href, label) {
    if (!href) return null;
    const anchor = documentApi.createElement("a");
    anchor.href = href;
    anchor.textContent = label;
    return anchor;
  }

  function appendAction(parent, node) {
    if (node) parent.append(node);
  }

  function statusText(row) {
    if (row && row.status && STATUS_LABELS[row.status]) return STATUS_LABELS[row.status];
    return row && row.status ? "Состояние обработки уточняется" : "Файл пока не принят сервером";
  }

  function recognitionStatusText(row) {
    if (!row || row.task_id === null || !row.status) return "Файл ещё не загружен";
    const labels = {
      new: "Ожидает распознавания",
      needs_review: "К сверке",
      writing: "К сверке",
      awaiting_preview: "К сверке",
      failed: "Документ не распознан",
    };
    return labels[row.status] || statusText(row);
  }

  function shouldShowPrepare(row) {
    return Boolean(row && row.can_prepare && row.technical_card_state !== "add_unknown"
      && row.prepare_status !== "admitted");
  }

  function prepareButtonLabel(row) {
    return row && row.prepare_status === "queue_uncertain"
      ? "Повторить передачу подготовки" : "Создать карточку в СРО";
  }

  function assignmentStatusText(row) {
    if (!row || row.reason !== "explicit_applicant" || !row.assignment_url) return "";
    if (row.assignment_needs_debtor || row.assignment_needs_practitioner) {
      const missing = [
        row.assignment_needs_debtor ? "нужно выбрать карточку должника" : "",
        row.assignment_needs_practitioner ? "нужны сведения об управляющем" : "",
      ].filter(Boolean).join("; ");
      return `Черновик назначения: ${missing}`;
    }
    return STATUS_LABELS[`assignment_status_${row.assignment_status}`] || "Черновик назначения создан";
  }

  const rowVersions = new WeakMap();
  function updateChildren(parent, next) {
    const keep = new Set(next);
    for (const child of [...parent.children]) if (!keep.has(child)) child.remove();
    next.forEach((child, index) => {
      const current = parent.children[index];
      if (child !== current) parent.insertBefore(child, current || null);
    });
  }

  function render(rootNode, state, handlers) {
    const documentApi = rootNode.ownerDocument;
    const content = rootNode.querySelector("[data-mixed-content]");
    const progress = rootNode.querySelector("[data-mixed-progress]");
    if (!content || !state || !state.groups) return;
    const selected = handlers.selected;
    const total = Number.isSafeInteger(state.total) ? state.total : 0;
    const recognitionOnly = state.recognition_only === true || rootNode.dataset.recognitionOnly === "true";
    // Keep focus and text selections on unaffected files. Always rebuild
    // external-action controls from their fresh eligibility and tokens.
    const expanded = new Set([...content.querySelectorAll(".mixed-batch-row details[open]")]
      .map((node) => Number(node.closest(".mixed-batch-row").dataset.fileIndex)));
    const groups = recognitionOnly && content.querySelector(".mixed-batch-groups") || documentApi.createElement("div");
    if (!groups.parentElement) content.replaceChildren();
    const folders = documentApi.querySelector(".mixed-batch-folders");
    if (folders) {
      const counts = state.all_counts || state.counts;
      let useful = Boolean(state.registry);
      for (const item of folders.querySelectorAll("[data-folder]")) {
        const count = counts[item.dataset.folder] || 0;
        item.hidden = !count && !item.hasAttribute("aria-current");
        text(item, `${item.dataset.title} · ${count}`);
        if (count && count < total) useful = true;
      }
      folders.hidden = !useful;
    }
    const statuses = {};
    for (const row of Object.values(state.groups).flat()) {
      const key = row.status || "pending";
      statuses[key] = (statuses[key] || 0) + 1;
    }
    const summary = [`Файлов: ${total}`];
    for (const [label, count] of [
      ["Ожидают загрузки", statuses.pending],
      ["В обработке", (statuses.new || 0) + (statuses.recognizing || 0) + (recognitionOnly ? 0 : statuses.writing || 0)],
      ["К сверке", (statuses.needs_review || 0) + (recognitionOnly ? (statuses.writing || 0) + (statuses.awaiting_preview || 0) : 0)],
      ["Форма подготовлена", !recognitionOnly && statuses.awaiting_preview],
      ["Проверены", statuses.approved],
      ["Отклонены", statuses.rejected],
      ["Требуют внимания", statuses.failed],
    ]) if (count) summary.push(`${label}: ${count}`);
    text(progress, total > 1 ? summary.join(" · ") : "");
    if (!recognitionOnly) {
      const toolbar = documentApi.createElement("div");
      toolbar.className = "mixed-batch-toolbar";
      const selectionLabel = documentApi.createElement("span");
      selectionLabel.dataset.mixedSelectionCount = "";
      const saveSelected = documentApi.createElement("button");
      saveSelected.type = "button";
      saveSelected.className = "btn-primary";
      saveSelected.dataset.mixedSaveSelected = "";
      saveSelected.addEventListener("click", () => handlers.save([...selected]));
      toolbar.append(selectionLabel, saveSelected);
      content.append(toolbar);
    }

    groups.className = "mixed-batch-groups";
    const sections = [];
    const previous = new Map([...groups.children].map(section => [section.dataset.registry, section]));
    for (const [groupName, rows] of Object.entries(state.groups)) {
      if (!rows.length) continue;
      const section = previous.get(groupName) || documentApi.createElement("section");
      if (!section.children.length) {
        section.className = "mixed-batch-group";
        section.dataset.registry = groupName;
        const list = documentApi.createElement("div");
        list.className = "mixed-batch-rows";
        section.append(documentApi.createElement("h3"), list);
      }
      const [heading, list] = section.children;
      const title = groupName === "review" && rows.every(row => row.status === "failed")
        ? "Требуют внимания" : GROUP_LABELS[groupName] || groupName;
      text(heading, `${title} (${rows.length})`);
      const existing = new Map([...list.children].map(node => [Number(node.dataset.fileIndex), node]));
      updateChildren(list, rows.map(row => {
        const current = existing.get(row.file_index);
        const version = recognitionOnly && JSON.stringify(row);
        if (version && current && rowVersions.get(current) === version) return current;
        const article = renderRow(documentApi, row, selected, { ...handlers, recognitionOnly });
        const details = article.querySelector("details");
        if (details && expanded.has(row.file_index)) details.open = true;
        if (version) rowVersions.set(article, version);
        return article;
      }));
      sections.push(section);
    }
    updateChildren(groups, sections);
    if (sections.length) {
      if (!groups.parentElement) content.append(groups);
    } else {
      const empty = documentApi.createElement("p");
      text(empty, "В этом разделе пока нет документов.");
      content.replaceChildren(empty);
    }
    if (!recognitionOnly) updateSelection(rootNode, selected);
    if (handlers.results) {
      for (const [index, message] of handlers.results) {
        const line = rootNode.querySelector(`[data-mixed-result="${index}"]`);
        if (line) text(line, message);
      }
    }
  }

  function renderRow(documentApi, row, selected, handlers) {
    const article = documentApi.createElement("article");
    article.className = "mixed-batch-row";
    article.dataset.fileIndex = String(row.file_index);
    article.dataset.state = row.status || "pending";
    const head = documentApi.createElement("div");
    head.className = "mixed-batch-row-head";
    const title = documentApi.createElement("div");
    title.className = "mixed-batch-row-title";
    if (!handlers.recognitionOnly && row.can_save && row.preview_token && !handlers.blocked.has(row.file_index)) {
      const label = documentApi.createElement("label");
      label.className = "mixed-batch-selection";
      const checkbox = documentApi.createElement("input");
      checkbox.type = "checkbox";
      checkbox.className = "input";
      checkbox.checked = selected.has(row.file_index);
      checkbox.setAttribute("aria-label", `Выбрать ${row.filename} для сохранения в СРО`);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) selected.add(row.file_index);
        else selected.delete(row.file_index);
        updateSelection(handlers.root, selected);
      });
      label.append(checkbox);
      title.append(label);
    }
    const strong = documentApi.createElement("strong");
    text(strong, row.filename || "Без имени");
    title.append(strong);
    const state = documentApi.createElement("span");
    state.className = "mixed-batch-state";
    const isApplicant = row.reason === "explicit_applicant";
    const recognitionOnly = handlers.recognitionOnly;
    const technicalState = !recognitionOnly && !isApplicant && row.technical_card_state && row.technical_card_state !== "pending"
      ? STATUS_LABELS[`technical_card_${row.technical_card_state}`] || "Состояние технической карточки требует проверки"
      : !recognitionOnly && !isApplicant && row.owned_add_state && row.owned_add_state !== "not_started"
        ? STATUS_LABELS[`add_${row.owned_add_state}`] || "Состояние технической карточки требует проверки" : "";
    const assignmentState = assignmentStatusText(row);
    const queuedBeforeAdd = row.prepare_status === "admitted" && row.owned_add_state === "not_started";
    const workflowState = recognitionOnly
      ? assignmentState || recognitionStatusText(row)
      : assignmentState || (queuedBeforeAdd
      ? "Подготовка технической карточки ожидает начала"
      : technicalState || statusText(row));
    const prepareStatus = !recognitionOnly && !isApplicant && row.prepare_status && row.prepare_status !== "not_requested"
      && row.prepare_status !== "admitted"
      ? ` · ${STATUS_LABELS[`prepare_status_${row.prepare_status}`] || "Состояние подготовки уточняется"}` : "";
    const localStatus = !recognitionOnly && !isApplicant && row.local_finalization_state && row.local_finalization_state !== "not_applicable"
      ? ` · ${STATUS_LABELS[`local_finalization_${row.local_finalization_state}`] || "Внутреннее оформление требует проверки"}` : "";
    const refreshStatus = !recognitionOnly && !isApplicant && row.preview_refresh_state && row.preview_refresh_state !== "idle"
      ? ` · ${({ requested: "Запрошено обновление снимков", started: "Снимки обновляются", unknown: "Исход обновления снимков неизвестен; проверьте задание" })[row.preview_refresh_state] || "Обновление снимков требует проверки"}` : "";
    text(state, `${workflowState}${prepareStatus}${localStatus}${refreshStatus}`);
    head.append(title, state);
    article.append(head);

    const actions = documentApi.createElement("div");
    actions.className = "mixed-batch-actions";
    const reviewLink = link(documentApi, row.task_url,
      ["needs_review", "awaiting_preview"].includes(row.status) ? "Сверить поля"
        : row.status === "failed" ? "Открыть документ" : "Открыть");
    if (reviewLink) reviewLink.className = "review-link";
    appendAction(actions, reviewLink);
    appendAction(actions, link(documentApi, row.source_url, "Оригинал"));
    appendAction(actions, link(documentApi, row.assignment_url, "Назначение"));
    if (!recognitionOnly && shouldShowPrepare(row)) {
      const prepare = documentApi.createElement("button");
      prepare.type = "button";
      prepare.className = "btn-secondary";
      prepare.textContent = prepareButtonLabel(row);
      prepare.addEventListener("click", () => handlers.prepare([row.file_index]));
      appendAction(actions, prepare);
    } else if (!recognitionOnly && row.can_save && row.preview_token && !handlers.blocked.has(row.file_index)) {
      const save = documentApi.createElement("button");
      save.type = "button";
      save.className = "btn-primary";
      save.dataset.mixedSave = "";
      save.textContent = row.save_retry ? "Повторить отправку команды" : "Сохранить в СРО";
      save.addEventListener("click", () => handlers.save([row.file_index]));
      appendAction(actions, save);
    } else if (row.save_block_reason && row.status === "awaiting_preview") {
      const reason = documentApi.createElement("span");
      reason.className = "field-warning";
      text(reason, row.save_block_reason);
      appendAction(actions, reason);
    }
    if (!recognitionOnly && row.technical_card_state === "add_unknown") {
      const held = documentApi.createElement("span");
      held.className = "field-warning";
      text(held, "Нужна ручная сверка результата Add в СРО; повтор подготовки недоступен.");
      appendAction(actions, held);
    }
    if (!recognitionOnly && row.can_reconcile_local) {
      const reconcile = documentApi.createElement("button");
      reconcile.type = "button";
      reconcile.className = "btn-secondary";
      reconcile.textContent = "Повторить только внутреннее оформление";
      reconcile.addEventListener("click", () => handlers.reconcile(row.file_index));
      appendAction(actions, reconcile);
      const externalSaved = documentApi.createElement("p");
      externalSaved.className = "muted";
      externalSaved.textContent = "Сохранение в СРОАрбитре уже подтверждено; повторяется только внутреннее оформление.";
      article.append(externalSaved);
    }
    article.append(actions);

    if (!recognitionOnly && row.status === "needs_review" && row.reason && !(isApplicant && row.assignment_url) && !row.role_review_required) {
      const reason = documentApi.createElement("p");
      reason.className = "muted";
      text(reason, REASON_LABELS[row.reason] || "Требуется проверить документ и предложенные данные.");
      article.append(reason);
    }
    if (row.role_review_required) {
      const roleWarning = documentApi.createElement("span");
      roleWarning.className = "role-check";
      text(roleWarning, "Сверьте роль");
      title.append(roleWarning);
    }
    if (!recognitionOnly && !isApplicant && row.prepare_block_reason && !row.can_prepare && row.status === "needs_review") {
      const blocked = documentApi.createElement("p");
      blocked.className = "muted";
      text(blocked, row.prepare_block_reason);
      article.append(blocked);
    }

    const details = documentApi.createElement("details");
    const summary = documentApi.createElement("summary");
    summary.textContent = "Снимки формы СРО";
    details.append(summary);
    if (!recognitionOnly && Array.isArray(row.screenshots) && row.screenshots.length) {
      const shots = documentApi.createElement("div");
      shots.className = "mixed-batch-shots";
      for (const shot of row.screenshots) {
        if (!shot || !shot.url) continue;
        const anchor = link(documentApi, shot.url, "");
        const image = documentApi.createElement("img");
        image.src = shot.url;
        image.alt = shot.alt || "Снимок заполненной формы СРО";
        image.loading = "lazy";
        anchor.append(image);
        shots.append(anchor);
      }
      if (shots.childNodes.length) details.append(shots);
    } else if (!recognitionOnly && (row.status === "awaiting_preview" || row.status === "writing")) {
      const waiting = documentApi.createElement("p");
      waiting.className = "muted";
      waiting.textContent = "Снимки формы ещё не сохранены.";
      details.append(waiting);
    }
    if (details.childNodes.length > 1) article.append(details);
    const resultLine = documentApi.createElement("p");
    resultLine.className = "mixed-batch-result";
    resultLine.dataset.mixedResult = String(row.file_index);
    article.append(resultLine);
    return article;
  }

  function updateSelection(rootNode, selected) {
    const count = selected.size;
    const countNode = rootNode.querySelector("[data-mixed-selection-count]");
    const button = rootNode.querySelector("[data-mixed-save-selected]");
    if (countNode) text(countNode, `Выбрано к сохранению в СРО: ${count}`);
    if (button) {
      button.disabled = count === 0;
      button.textContent = `Сохранить выбранные в СРО (${count})`;
    }
  }

  function resultMessage(status) {
    return STATUS_LABELS[status] || (status ? "Состояние действия уточняется; проверьте задание" : "Ответ не содержит итогового состояния");
  }

  function preparationSummary(results) {
    const counts = new Map();
    for (const result of results || []) counts.set(result.status, (counts.get(result.status) || 0) + 1);
    const parts = [];
    for (const [status, label] of [
      ["admitted", "создание карточки поставлено в очередь"],
      ["pending_ocr", "ждут OCR до создания карточки"],
      ["withheld", "удержано для проверки"],
      ["existing", "запрос создания уже зарегистрирован"],
      ["queue_uncertain", "передача в очередь не подтверждена"],
      ["missing_task", "без задания"],
    ]) {
      const count = counts.get(status) || 0;
      if (count) parts.push(`${label}: ${count}`);
    }
    return parts.length ? parts.join(" · ") : "сервер не вернул состояния по отдельным файлам";
  }

  function saveConfirmation(count) {
    return `Сохранить в СРО выбранные карточки: ${count}. Вы подтверждаете, что проверили предложенную роль, поля и снимки?`;
  }

  function blocksSaveRetry(status) {
    return ["state_uncertain", "queue_uncertain", "stale_or_unavailable", "save_started", "saved", "save_unknown"]
      .includes(status);
  }

  // One request at a time. Requests made while loading coalesce into one fresh
  // read; an invalidated response (including an error) never changes the UI.
  function createListRefresher(load, apply, onError, canLoad = () => true) {
    let generation = 0;
    let pending = null;
    let again = false;
    let lastSnapshot;
    function refresh() {
      if (pending) { again = true; return pending; }
      pending = Promise.resolve().then(async () => {
        while (canLoad()) {
          again = false;
          const started = generation;
          try {
            const state = await load();
            if (started === generation && canLoad()) {
              const snapshot = JSON.stringify(state);
              if (snapshot !== lastSnapshot) {
                apply(state);
                lastSnapshot = snapshot;
              }
            }
          } catch (error) {
            if (started === generation && canLoad()) {
              lastSnapshot = undefined;
              onError(error);
            }
          }
          if (!again) break;
        }
      }).finally(() => { pending = null; });
      return pending;
    }
    refresh.invalidate = () => { generation += 1; lastSnapshot = undefined; };
    return refresh;
  }

  function initWork(documentApi, fetchImpl, cryptoApi) {
    const rootNode = documentApi.querySelector("#mixed-batch[data-api-url]");
    if (!rootNode) return;
    const selected = new Set();
    let latestState = null;
    let busy = false;
    const handlers = {
      root: rootNode,
      selected,
      results: new Map(),
      blocked: new Set(),
      save: async (indices) => {
        const rows = indices.map((index) => Object.values(latestState.groups).flat().find((row) => row.file_index === index));
        const eligible = rows.filter((row) => row && row.can_save && row.preview_token && !handlers.blocked.has(row.file_index));
        if (!eligible.length || busy) return;
        const count = eligible.length;
        if (!root.confirm(saveConfirmation(count))) return;
        refresh.invalidate();
        busy = true;
        const results = await runAction(rootNode, "save", {
          items: eligible.map((row) => ({ file_index: row.file_index, preview_token: row.preview_token })),
          snapshot_token: latestState.snapshot_token,
          request_key: randomRequestKey(cryptoApi),
        }, fetchImpl, selected);
        busy = false;
        showResults(rootNode, results, handlers);
        await refresh();
      },
      prepare: async (indices) => {
        const rows = indices.map((index) => Object.values(latestState.groups).flat().find((row) => row.file_index === index));
        const eligible = rows.filter((row) => row && row.can_prepare);
        if (!eligible.length || busy) return;
        refresh.invalidate();
        busy = true;
        const results = await runAction(rootNode, "prepare", {
          file_indices: eligible.map((row) => row.file_index),
          snapshot_token: latestState.snapshot_token,
          row_tokens: Object.fromEntries(eligible.map((row) => [row.file_index, row.row_token])),
          request_key: randomRequestKey(cryptoApi),
        }, fetchImpl, selected);
        busy = false;
        showResults(rootNode, results, handlers);
        await refresh();
      },
      reconcile: async (fileIndex) => {
        if (busy || !latestState) return;
        refresh.invalidate();
        busy = true;
        try {
          const result = await postAction(rootNode.dataset.reconcileUrl, {
            file_index: fileIndex,
            snapshot_token: latestState.snapshot_token,
            request_key: randomRequestKey(cryptoApi),
            employee: rootNode.dataset.employee,
          }, fetchImpl);
          const statusKey = result.status === "succeeded" ? "local_finalization_succeeded"
            : result.status === "failed" ? "local_finalization_failed"
              : result.status === "pending" ? "local_finalization_pending" : result.status;
          showResults(rootNode, [{ ...result, status: statusKey }], handlers);
        } catch (error) {
          showResults(rootNode, [{ file_index: fileIndex, status: "state_uncertain" }], handlers);
        }
        busy = false;
        await refresh();
      },
    };
    // Only the recognition queue supports filtering. Never hide a selection
    // from an employee preparing a batch save.
    const tools = rootNode.querySelector(".batch-tools");
    function filterRows() {
      if (!tools) return;
      const query = tools.querySelector("[data-batch-query]").value.trim().toLowerCase();
      const filter = tools.querySelector("[data-batch-filter]").value;
      tools.hidden = !filter && !query && latestState.total < 8;
      let visible = 0;
      for (const group of rootNode.querySelectorAll(".mixed-batch-group")) {
        let matches = 0;
        for (const row of group.querySelectorAll(".mixed-batch-row")) {
          const name = row.querySelector("strong").textContent.toLowerCase();
          const state = row.dataset.state;
          const accepted = !filter || (filter === "pending"
            ? ["new", "recognizing", "pending"].includes(state)
            : filter === "needs_review" ? ["needs_review", "writing", "awaiting_preview"].includes(state) : state === filter);
          row.hidden = !accepted || !name.includes(query);
          if (!row.hidden) matches++;
        }
        group.hidden = !matches;
        visible += matches;
      }
      text(tools.querySelector("[data-batch-found]"), query || filter ? `Найдено: ${visible}` : "");
    }
    if (tools) tools.addEventListener("input", filterRows);
    const refresh = createListRefresher(
      () => {
        const initial = rootNode.dataset.initialState;
        if (!initial) return getState(rootNode.dataset.apiUrl, fetchImpl);
        delete rootNode.dataset.initialState;
        return JSON.parse(initial);
      },
      (state) => {
        latestState = state;
        for (const index of [...selected]) {
          const row = Object.values(latestState.groups).flat().find((item) => item.file_index === index);
          if (!row || !row.can_save || !row.preview_token) selected.delete(index);
        }
        render(rootNode, latestState, handlers);
        filterRows();
      },
      (error) => {
        const progress = rootNode.querySelector("[data-mixed-progress]");
        if (progress) text(progress, "Обновляем список. Повторно загружать файлы не нужно.");
      },
      () => !busy,
    );
    rootNode.refreshMixedBatch = refresh;
    // Settled batches may still change when colleagues review a document.
    let timer;
    async function poll() {
      root.clearTimeout(timer);
      if (documentApi.hidden && !rootNode.dataset.initialState) return;
      await refresh();
      if (documentApi.hidden) return;
      const counts = latestState?.all_counts || latestState?.counts;
      const idle = rootNode.dataset.recognitionOnly === "true" && counts?.pending === 0;
      root.clearTimeout(timer);
      timer = root.setTimeout(poll, idle ? 30000 : 3000);
    }
    documentApi.addEventListener("visibilitychange", poll);
    root.addEventListener("pageshow", event => { if (event.persisted) poll(); });
    poll();
  }

  async function runAction(rootNode, action, payload, fetchImpl) {
    const url = action === "save" ? rootNode.dataset.saveUrl : rootNode.dataset.prepareUrl;
    const indices = payload.items ? payload.items.map(item => item.file_index) : payload.file_indices;
    const uncertain = indices.map(file_index => ({ file_index, status: "state_uncertain" }));
    try {
      const response = await postAction(url, { ...payload, employee: rootNode.dataset.employee }, fetchImpl);
      if (!rootNode.dataset.batchId || response.batch_id !== rootNode.dataset.batchId
        || !Array.isArray(response.results) || response.results.length !== indices.length) return uncertain;
      const expected = new Set(indices);
      const saveStatuses = new Set(["missing_task", "manual_save_required", "not_ready",
        "stale_or_unavailable", "state_uncertain", "queue_uncertain", "save_requested",
        "save_started", "saved", "save_unknown"]);
      for (const row of response.results) {
        if (!row || !expected.delete(row.file_index) || typeof row.status !== "string"
          || !(action === "save" ? saveStatuses.has(row.status) : Object.hasOwn(STATUS_LABELS, row.status))) return uncertain;
      }
      return response.results;
    } catch (_) {
      return uncertain;
    }
  }

  function showResults(rootNode, results, handlers) {
    for (const result of results || []) {
      const line = rootNode.querySelector(`[data-mixed-result="${Number(result.file_index)}"]`);
      const message = resultMessage(result.status);
      if (line) text(line, message);
      if (handlers) {
        if (handlers.results) handlers.results.set(Number(result.file_index), message);
        if (blocksSaveRetry(result.status)) {
          handlers.blocked.add(Number(result.file_index));
          const row = rootNode.querySelector(`[data-file-index="${Number(result.file_index)}"]`);
          const checkbox = row && row.querySelector("input[type='checkbox']");
          if (checkbox) {
            checkbox.checked = false;
            checkbox.disabled = true;
          }
          const save = row?.querySelector("[data-mixed-save]");
          if (save) save.disabled = true;
          if (handlers.selected) {
            handlers.selected.delete(Number(result.file_index));
            updateSelection(rootNode, handlers.selected);
          }
        }
      }
    }
  }

  const api = { runAction, createListRefresher, randomRequestKey, readJSON, getState, postAction, render, statusText, recognitionStatusText, shouldShowPrepare, prepareButtonLabel, assignmentStatusText, resultMessage, preparationSummary, saveConfirmation, blocksSaveRetry };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (!root.document) return;
  initWork(root.document, root.fetch.bind(root), root.crypto);
}(typeof window !== "undefined" ? window : globalThis));
