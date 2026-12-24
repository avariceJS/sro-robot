/* Authenticated same-origin service handoff; no document text enters page storage. */
(() => {
  const SERVICE_ORIGINS = Object.freeze(/* SRO_SERVICE_ORIGINS */['http://localhost:8000', 'http://127.0.0.1:8000']);
  const SERVICE_PATHS = new Set(['/', '/debtors/intake', '/kad-helper']);
  if (!SERVICE_ORIGINS.includes(location.origin) || !SERVICE_PATHS.has(location.pathname)) return;
  function supportedVersion(value) {
    if (typeof value !== 'string' || !/^\d+\.\d+\.\d+$/.test(value)) return false;
    const [major, minor, patch] = value.split('.').map(Number);
    return major > 0 || minor > 3 || minor === 3 && patch >= 0;
  }
  const api = globalThis.browser || globalThis.chrome;
  const protocol = globalThis.SroKadProtocol;
  const form = document.querySelector('#kad-browser-search');
  const status = document.querySelector('#kad-browser-status');
  const connectionStatus = document.querySelector('#kad-helper-connection-status');
  const choices = document.querySelector('#kad-candidate-choices');
  const newSearchTab = document.querySelector('#kad-new-search-tab');
  const manualSearch = document.querySelector('#kad-manual-search');
  if (!form) {
    if (!connectionStatus) return;
    const checkConnection = () => api.runtime.sendMessage({type: 'bridge-capabilities'}).then(result => {
      const required = ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'];
      const compatible = result?.protocol === 1 && supportedVersion(result.version) && required.every(item => result.capabilities?.includes(item));
      connectionStatus.textContent = !compatible
        ? 'Установленная версия помощника несовместима. Поиск отключён до установки актуальной версии.'
        : result.pdfPermissionReady
          ? 'Помощник подключён и готов к поиску и передаче выбранного PDF.'
          : result.pdfPermissionMode === 'user-enable'
            ? 'Помощник подключён. Включите передачу PDF в меню расширения и обновите страницу, если статус не изменился.'
            : 'Помощник подключён, но браузер не подтвердил доступ для передачи PDF. Проверьте доступ расширения в настройках браузера.';
      connectionStatus.dataset.state = !compatible ? 'unavailable' : result.pdfPermissionReady ? 'ready' : 'permission';
    }).catch(() => {
      connectionStatus.textContent = 'Не удалось связаться с помощником. Перезагрузите страницу и проверьте установку.';
      connectionStatus.dataset.state = 'unavailable';
    });
    checkConnection();
    window.addEventListener('focus', checkConnection);
    window.addEventListener('pointerdown', () => {
      if (connectionStatus.dataset.state === 'permission') checkConnection();
    });
    return;
  }
  if (!status || !choices) return;
  const submitButton = form.querySelector('button[type="submit"]');
  const searchLabel = submitButton?.textContent;
  if (submitButton) submitButton.disabled = true;
  const employee = form.dataset.kadEmployee;
  const panel = document.querySelector('#kad-queue');
  const choicePanel = choices;
  const mainStatus = status;
  const waiting = new Map();
  let initialized = Promise.resolve();
  let queueBusy = false;
  let parallel = false;
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

  function recoveryActions(recovery, caseNumber) {
    let actUrl, cardUrl, docket, date;
    try {
      cardUrl = protocol.cardURL(recovery.cardUrl);
      actUrl = protocol.documentURL(recovery.selectedUrl, cardUrl);
      docket = protocol.normalizeCase(caseNumber);
      date = protocol.actDate(recovery.actDate);
    } catch { return null; }
    const upload = document.querySelector('#kad-manual-upload');
    const panel = document.createElement('div');
    panel.className = 'kad-pdf-recovery';
    const description = document.createElement('p');
    description.textContent = `Проверьте загрузки браузера. Если PDF нет, откройте выбранный акт в КАД и скачайте его. Загрузите PDF для распознавания. ${docket}${date ? ' · ' + date.split('-').reverse().join('.') : ''}${recovery.label ? ' · ' + recovery.label : ''}`;
    const actions = document.createElement('div');
    actions.className = 'kad-queue-actions';
    panel.append(description, actions);
    for (const [url, label] of [[actUrl, 'Открыть выбранный акт в КАД'], [cardUrl, 'Открыть карточку дела']]) {
      const link = document.createElement('a');
      link.href = url;
      link.textContent = label;
      link.className = 'btn-secondary';
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      actions.append(link);
    }
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn-secondary';
    button.textContent = 'Загрузить скачанный PDF';
    button.addEventListener('click', () => {
      if (upload && !upload.parentElement.open) upload.click();
      window.dispatchEvent(new CustomEvent('sro:kad-manual-upload', {
        detail: JSON.stringify({employee, docket, date: date || ''}),
      }));
      document.querySelector('#document-files')?.click();
    });
    actions.append(button);
    return panel;
  }

  // Keep the current decision stable when a different tab finishes loading.
  function present() {
    const next = waiting.values().next().value;
    if (next) choicePanel.replaceChildren(next);
    else choicePanel.replaceChildren();
  }

  function createLane(lane) {
    let choices = choicePanel;
    let status = mainStatus;
    let progress;
    function dismiss() {
      if (choices === choicePanel) choices.replaceChildren();
      else {
        const first = waiting.keys().next().value === lane;
        waiting.delete(lane);
        if (first) present();
        choices.replaceChildren();
      }
    }
    const storageKey = 'sro-kad-pending-v1' + (lane ? ':' + lane : '');
    let pending = null;
    try { pending = JSON.parse(sessionStorage.getItem(storageKey) || 'null'); } catch { /* no stored run */ }
    if (pending && !/^[0-9a-f-]{36}$/i.test(pending.requestId || '')) pending = null;
    let busy = false;
    let completedRow = null;
    let candidateSignature = '';
    let selectedAt = null;
    let candidateError = null;
    let dateCheckRetry = null;
    const save = () => pending ? sessionStorage.setItem(storageKey, JSON.stringify(pending)) : sessionStorage.removeItem(storageKey);
    const keyFor = id => id.replace(/-/g, '').toLowerCase() + '0000000000000000';
    async function send(type, requestId, extra = {}) {
      let result;
      try {
        result = await api.runtime.sendMessage({type, requestId, ...(lane ? {lane} : {}), ...(employee ? {employee} : {}), ...extra});
      } catch {
        throw Object.assign(new Error('Связь с помощником потеряна. Обновите страницу и продолжите поиск.'), {code: 'helper_state'});
      }
      if (!result || result.error) {
        const error = new Error(result?.error || 'Расширение потеряло связь с запуском. Проверьте список заданий перед повтором.');
        error.code = result ? result.code : 'helper_state';
        throw error;
      }
      return result;
    }
    async function checkBridgeState(type, requestId) {
      try {
        return await send(type, requestId);
      } catch (error) {
        if (error.code !== 'helper_state') throw error;
        // Repeat only a read, with the original lane and request identity.
        await pause(250);
        return send(type, requestId);
      }
    }
    function taskURL(result) {
      if (!/^\/tasks\/\d+$/.test(result.task_url)) throw new Error('Некорректный ответ сервиса. Проверьте список заданий.');
      return result.task_url;
    }
    async function receipt(key) {
      const response = await fetch(`/kad-helper/receipt/${key}`, {credentials: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(10000)});
      if (response.status === 404) return null;
      if (!response.ok) throw new Error('Не удалось проверить приём. Войдите в сервис и повторите проверку.');
      return taskURL(await response.json());
    }
    async function complete(url) {
      if (!pending.local) await send('bridge-finish', pending.requestId, {taskUrl: url}).catch(() => {});
      pending = null; save();
      if (queueBusy) {
        completedRow = url;
        return;
      }
      const target = new URL(url, location.origin);
      const registry = new URL(location.href || location.pathname, location.origin).searchParams.get("registry");
      if (["persons", "organizations", "assignments"].includes(registry)) target.searchParams.set("registry", registry);
      location.assign(target.pathname + target.search);
    }
    const cancelUnconfirmed = 'Остановка прежнего поиска не подтверждена. Проверьте её перед новым поиском.';
    function showEmployeeChange() {
      mainStatus.textContent = 'Учётная запись изменилась. Поиск остановлен.';
      delete mainStatus.dataset.quiet;
      form.dataset.kadBridge = 'employee-changed';
      status.dataset.state = 'employee-changed';
      status.textContent = 'Поиск начат под другой учётной записью. Откройте новый поиск или войдите под прежней учётной записью.';
      choices.replaceChildren();
      if (newSearchTab) newSearchTab.hidden = false;
    }
    function searchQuery(caseNumber, actDate) {
      if (!employee) return null;
      try {
        return {employee, caseNumber: protocol.normalizeCase(caseNumber), actDate: protocol.actDate(actDate)};
      } catch { return null; }
    }
    function restoreSearchQuery(existing) {
      const saved = pending?.query;
      if (!saved) return;
      if (saved.employee !== employee || pending.importStarted || existing.importStarted) {
        delete pending.query;
        save();
        return;
      }
      const docket = form.elements.case_number;
      const date = form.elements.act_date;
      if (docket.value || date?.value || (existing.requestId && existing.requestId !== pending.requestId)) return;
      const query = searchQuery(saved.caseNumber, saved.actDate);
      if (!query) return;
      docket.value = query.caseNumber;
      if (date) date.value = query.actDate || '';
    }
    function updateSearchAction() {
      if (!submitButton || lane || queueBusy) return;
      submitButton.formNoValidate = !!pending;
      submitButton.textContent = pending?.cancelRequested ? 'Проверить остановку'
        : pending?.importStarted ? 'Продолжить приём PDF'
        : pending ? 'Продолжить прежний поиск' : searchLabel;
    }
    function nearbyActDates(candidates, requestedDate) {
      const target = Date.parse(requestedDate);
      const dates = new Set(candidates.map(candidate => candidate.actDate)
        .filter(date => /^\d{4}-\d{2}-\d{2}$/.test(date) && Number.isFinite(Date.parse(date)) &&
          new Date(date).toISOString().slice(0, 10) === date));
      return [...dates]
        .sort((left, right) => Math.abs(Date.parse(left) - target) - Math.abs(Date.parse(right) - target) ||
          left.localeCompare(right))
        .slice(0, 3)
        .map(date => date.split('-').reverse().join('.'));
    }
    async function finishCancelledSearch(reconcile = false) {
      try {
        const active = reconcile ? await checkBridgeState('bridge-resume') : {requestId: pending.requestId};
        if (active.requestId && active.requestId !== pending.requestId) {
          throw new Error('different KAD search');
        }
        if (active.requestId && active.importStarted) {
          pending.importStarted = true;
          delete pending.query;
          delete pending.cancelRequested;
          save();
          return;
        }
        if (active.requestId) await send('bridge-finish', active.requestId);
      } catch {
        throw new Error(cancelUnconfirmed);
      }
      pending = null; save();
      if (!queueBusy && form.elements.kad_reprocess) form.elements.kad_reprocess.disabled = false;
    }
    function showCandidateChoices(result) {
      if (selectedAt) return;
      const candidates = Array.isArray(result.candidates) ? result.candidates : [];
      const verifyPrintedDate = result.verifyPrintedDate === true && !!result.requestedDate &&
        !candidates.some(item => item.actDate === result.requestedDate);
      const signature = JSON.stringify([result.caseNumber, result.requestedDate, verifyPrintedDate, result.moreInstances, candidates]);
      if (signature === candidateSignature) return;
      candidateSignature = signature;
      choices.replaceChildren();
      const matchesDate = candidate =>
        verifyPrintedDate || !result.requestedDate || candidate.actDate === result.requestedDate;
      const otherCount = candidates.filter(candidate => !matchesDate(candidate)).length;
      const intro = document.createElement('p');
      intro.className = 'kad-choices-intro';
      // A title is only a way to order the list. Keep the original inventory
      // and send the employee's exact URL back for a fresh on-page check.
      const titledOrder = item => /(?:^|[^а-яё])определение(?:$|[^а-яё])/iu.test(item.label);
      const prioritize = !result.requestedDate && candidates.length > 1 && candidates.some(titledOrder)
        && !candidates.every(titledOrder);
      const ordered = prioritize
        ? [...candidates].sort((a, b) => Number(titledOrder(b)) - Number(titledOrder(a))) : candidates;
      intro.textContent = verifyPrintedDate
        ? `Дело ${result.caseNumber}. В хронологии нет PDF с указанной датой. Выберите документ для сверки даты на первой странице. При совпадении задание откроется на проверку.`
        : `Дело ${result.caseNumber} · Видимых PDF: ${candidates.length}` +
          (prioritize ? ' · Сначала документы со словом «определение» в названии' : '');
      choices.append(intro);
      const rows = [];
      if (ordered.filter(matchesDate).length > 4) {
        const filter = document.createElement('input');
        filter.type = 'search';
        filter.className = 'kad-choices-filter';
        filter.placeholder = 'Фильтр по названию или дате';
        filter.setAttribute('aria-label', filter.placeholder);
        const count = document.createElement('span');
        count.className = 'kad-choices-count';
        filter.addEventListener('input', () => {
          const query = filter.value.trim().toLowerCase();
          let visible = 0;
          for (const [row, text] of rows) {
            row.hidden = !text.includes(query);
            if (!row.hidden) visible++;
          }
          count.textContent = query ? `Найдено: ${visible}` : '';
        });
        choices.append(filter, count);
      }
      const otherDocuments = document.createElement('details');
      const otherSummary = document.createElement('summary');
      otherSummary.className = 'cursor-pointer py-2 text-sm text-slate-700';
      otherSummary.textContent = `PDF без совпадения по дате (${otherCount})`;
      otherDocuments.append(otherSummary);
      for (const candidate of ordered) {
        const row = document.createElement('article');
        row.className = 'kad-candidate-choice';
        const heading = document.createElement('div');
        heading.className = 'kad-candidate-heading';
        const title = document.createElement('h3');
        title.className = 'kad-candidate-title';
        title.textContent = candidate.label;
        const date = document.createElement('span');
        date.className = 'kad-candidate-date';
        const shownDate = candidate.actDate ? new Date(`${candidate.actDate}T00:00:00Z`).toLocaleDateString('ru-RU', {timeZone: 'UTC'}) : 'Дата не указана';
        date.textContent = shownDate;
        if (progress && candidate.actDate && matchesDate(candidate)) date.hidden = true;
        const button = document.createElement('button');
        button.className = 'kad-candidate-action';
        button.type = 'button';
        button.textContent = verifyPrintedDate ? 'Сверить дату по этому PDF'
          : progress ? (candidate.actDate ? 'Выбрать · ' + shownDate : 'Выбрать PDF') : 'Выбрать этот PDF для распознавания';
        button.disabled = !matchesDate(candidate);
        if (!button.disabled) rows.push([row, (candidate.label + ' ' + shownDate).toLowerCase()]);
        button.addEventListener('click', async event => {
          if (progress && event?.detail > 1) return;
          if (button.disabled || selectedAt || candidateError || !pending || pending.cancelRequested ||
              candidateSignature !== signature || (progress && (waiting.keys().next().value !== lane || progress.blocked()))) return;
          selectedAt = Date.now();
          for (const other of choices.querySelectorAll('button')) other.disabled = true;
          if (progress) {
            dismiss();
            progress.stage('Получаю PDF');
          }
          status.textContent = `Вы выбрали «${candidate.label}». Проверяю ссылку в открытой карточке дела и получаю PDF…`;
          try {
            await send('bridge-select', pending.requestId, {url: candidate.url});
          } catch (error) {
            candidateError = error;
            status.textContent = error.message || 'Выбор не подтверждён. Запустите новый поиск.';
            choices.replaceChildren();
          }
        });
        heading.append(title, date);
        row.append(heading, button);
        (button.disabled ? otherDocuments : choices).append(row);
      }
      if (otherCount) choices.append(otherDocuments);
      if (result.moreInstances) {
        const expand = document.createElement('button');
        expand.className = 'btn-secondary';
        expand.type = 'button';
        expand.textContent = 'Показать остальные инстанции';
        expand.addEventListener('click', async () => {
          if (expand.disabled || selectedAt || !pending || pending.cancelRequested || candidateSignature !== signature ||
              (progress && (waiting.keys().next().value !== lane || progress.blocked()))) return;
          for (const other of choices.querySelectorAll('button')) other.disabled = true;
          status.textContent = 'Раскрываю остальные инстанции в той же карточке…';
          try {
            await send('bridge-expand', pending.requestId);
            dismiss();
          } catch (error) { candidateError = error; }
        });
        choices.append(expand);
      }
      if (candidates.some(matchesDate) || progress) {
        const cancel = document.createElement('button');
        cancel.className = 'btn-secondary';
        cancel.type = 'button';
        cancel.textContent = progress ? 'Отложить это дело' : 'Изменить номер дела или дату';
        cancel.addEventListener('click', () => {
          if (cancel.disabled || selectedAt || candidateError || !pending || pending.importStarted) return;
          if (candidateSignature !== signature || (progress && waiting.keys().next().value !== lane)) return;
          pending.cancelRequested = true;
          save();
          dismiss();
          status.textContent = 'Останавливаю поиск…';
          if (!progress) form.elements.case_number.focus();
        });
        if (progress) intro.append(cancel);
        else choices.append(cancel);
      }
      if (progress && !waiting.has(lane)) {
        waiting.set(lane, choices);
        if (waiting.size === 1) present();
      }
    }
    function offerDateCheck(caseNumber, actDate) {
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'kad-candidate-action';
      retry.textContent = 'Повторить поиск для сверки даты по PDF';
      retry.addEventListener('click', () => {
        if (busy) return;
        if (form.elements.case_number.value !== caseNumber || form.elements.act_date.value !== actDate) {
          status.textContent = 'Номер дела или дата изменились. Запустите обычный поиск с новыми данными.';
          choices.replaceChildren();
          return;
        }
        dateCheckRetry = {caseNumber, actDate};
        form.requestSubmit();
        dateCheckRetry = null;
      });
      choices.append(retry);
    }
    let checking = null;
    async function checkConnection() {
      if (checking) return checking;
      checking = (async () => {
      const capabilities = await checkBridgeState('bridge-capabilities');
      const requiredCapabilities = ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'];
      if (capabilities.protocol !== 1 || !supportedVersion(capabilities.version) ||
          !requiredCapabilities.every(item => capabilities.capabilities?.includes(item))) {
        throw new Error('Установленная версия помощника несовместима. Поиск отключён до установки актуальной версии.');
      }
      if (!capabilities.pdfPermissionReady) {
        form.dataset.kadBridge = 'unavailable';
        status.textContent = capabilities.pdfPermissionMode === 'user-enable'
          ? 'Помощник подключён, но передача PDF отключена. Включите её в меню расширения и обновите страницу, если поиск ещё отключён.'
          : 'Помощник подключён, но браузер не подтвердил доступ для передачи PDF. Проверьте настройки расширения.';
        status.dataset.state = 'permission';
        if (submitButton) submitButton.disabled = true;
        return;
      }
      parallel = capabilities.parallelQueue === 3;
      if (parallel) form.dataset.kadParallel = '3';
      const existing = await checkBridgeState('bridge-resume');
      if (!pending && existing.requestId) {
        pending = {requestId: existing.requestId, importStarted: !!existing.importStarted, reprocess: false,
          ...(employee ? {employee} : {})};
        save();
      }
      restoreSearchQuery(existing);
      if (pending?.waiting && !pending.importStarted && !existing.requestId) {
        pending = null;
        save();
      }
      const reprocessControl = form.elements.kad_reprocess;
      if (reprocessControl && pending) {
        reprocessControl.checked = pending.reprocess === true;
        reprocessControl.disabled = true;
      }
      status.textContent = pending?.cancelRequested ? cancelUnconfirmed : pending
        ? 'Есть незавершённый запуск. Продолжите его, чтобы проверить результат.'
        : 'Помощник подключён и совместим.';
      form.dataset.kadBridge = 'ready';
      form.dataset.kadActDate = 'ready';
      form.dataset.kadProtocol = '1';
      status.dataset.state = 'ready';
      if (!pending) status.dataset.quiet = '';
      updateSearchAction();
      if (submitButton) submitButton.disabled = false;
      })().catch(error => {
      if (error.code === 'service_employee_changed') showEmployeeChange();
      else {
        form.dataset.kadBridge = 'unavailable';
        status.textContent = error.message || 'Помощник не подключён. Перезагрузите страницу и проверьте установку.';
        status.dataset.state = 'unavailable';
      }
      if (submitButton) submitButton.disabled = true;
      }).finally(() => { checking = null; });
      initialized = checking;
      return checking;
    }
    if (!lane) {
      initialized = checkConnection();
      window.addEventListener('focus', () => {
        if (!busy && !['ready', 'employee-changed'].includes(form.dataset.kadBridge)) initialized = checkConnection();
      });
      // Closing Firefox's toolbar popup may leave the page focused throughout.
      window.addEventListener('pointerdown', () => {
        if (!busy && status.dataset.state === 'permission') initialized = checkConnection();
      });
    }
    async function waitForSearch(retryAt, caseNumber, actDate, manual) {
      pending.waiting = true;
      save();
      const cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.textContent = 'Отменить повтор';
      let cancelled = false, wake;
      cancel.addEventListener('click', () => { cancelled = true; wake?.(); });
      choices.replaceChildren(cancel);
      const check = () => {
        if (cancelled) throw new Error('Автоматический повтор отменён.');
        if (form.elements.case_number.value !== caseNumber || (form.elements.act_date?.value || null) !== actDate ||
            form.elements.kad_manual_pick?.checked !== manual || form.dataset.kadEmployee !== employee ||
            form.dataset.kadBridge !== 'ready')
          throw new Error('Параметры изменились. Проверьте дело и начните поиск заново.');
      };
      while (Date.now() < retryAt) {
        let timer;
        await new Promise(resolve => { wake = resolve; timer = setTimeout(resolve, retryAt - Date.now()); });
        clearTimeout(timer);
        check();
      }
      check();
      // The Office session may have changed in another tab during the pause.
      const validation = await fetch('/kad-helper/queue', {
        method: 'POST', credentials: 'same-origin', redirect: 'error', cache: 'no-store',
        signal: AbortSignal.timeout(15000), body: new URLSearchParams({employee, dockets: caseNumber}),
      });
      if (!validation.ok || (await validation.json()).items?.[0]?.caseNumber !== protocol.normalizeCase(caseNumber))
        throw new Error('Не удалось подтвердить учётную запись и дело. Обновите страницу.');
      check();
      const known = await receipt(keyFor(pending.requestId));
      check();
      choices.replaceChildren();
      delete pending.waiting;
      save();
      return known;
    }
    async function chooseSaved(params, row) {
      const response = await fetch('/kad-helper/saved', {method: 'POST', credentials: 'same-origin',
        redirect: 'error', body: params, signal: AbortSignal.timeout(15000)});
      if (!response.ok) throw new Error('Не удалось проверить сохранённые акты. Обновите страницу.');
      const {acts} = await response.json();
      if (!acts.length) return null;
      const intro = document.createElement('p');
      intro.className = 'kad-choices-intro';
      intro.textContent = 'Дело ' + params.get('case_number') + '. В Office есть сохранённые PDF. В КАД могут быть обновления.';
      choices.append(intro);
      let selection;
      function option(title, value) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'kad-candidate-action';
        button.textContent = title;
        button.addEventListener('click', event => {
          if (selection !== undefined || event?.detail > 1 || progress?.blocked() ||
              (progress && waiting.keys().next().value !== lane)) return;
          selection = value;
        });
        choices.append(button);
      }
      for (const act of acts) {
        const action = params.get('reprocess') === 'true' ? 'Распознать заново' : 'Использовать';
        const date = act.date ? act.date.split('-').reverse().join('.') : 'без даты';
        option(action + ' · ' + date + ' · ' + act.label + ' · №' + act.task, act.task);
      }
      option('Найти свежий документ в КАД', null);
      option(row ? 'Отложить это дело' : 'Отменить', false);
      if (progress) {
        progress.stage('Выберите источник');
        waiting.set(lane, choices);
        if (waiting.size === 1) present();
      }
      while (selection === undefined && !progress?.blocked()) await pause(150);
      dismiss();
      return selection;
    }

    async function search(row = null, beforeTransfer = null, deferChoices = false) {
      if (busy) return;
      busy = true;
      if (manualSearch) manualSearch.hidden = true;
      delete status.dataset.quiet;
      const caseNumber = row?.caseNumber || form.elements.case_number.value;
      const actDate = row ? row.actDate || null : form.elements.act_date?.value || null;
      const manual = form.elements.kad_manual_pick?.checked;
      const verifyPrintedDate = !!actDate && dateCheckRetry?.caseNumber === caseNumber &&
        dateCheckRetry.actDate === actDate;
      let offerPrintedDate = false;
      let posted = false;
      let releaseFirstTransfer;
      const button = form.querySelector('button[type=submit]');
      if (button) button.disabled = true;
      candidateSignature = '';
      selectedAt = null;
      candidateError = null;
      choices.replaceChildren();
      try {
        await initialized;
        if (form.dataset.kadBridge !== 'ready') throw new Error(status.textContent || 'Помощник не подключён или несовместим. Настройте его и повторите попытку.');
        if (pending?.cancelRequested) {
          await finishCancelledSearch(true);
          if (!pending) {
            status.textContent = 'Прежний поиск остановлен. Укажите номер дела и начните новый поиск.';
            if (!progress) form.elements.case_number.focus();
            return;
          }
        }
        const startSearch = async () => {
          const id = pending.requestId;
          try {
            return await send('bridge-start', id, {
              caseNumber, actDate, directCard: true, ...(verifyPrintedDate ? {verifyPrintedDate} : {}),
              ...(!actDate && employee && !pending.reprocess && !form.elements.kad_manual_pick?.checked && form.dataset.kadInspectSingle === '1'
                ? {inspectSingle: true} : {}),
            });
          } catch (error) {
            if (error.code !== 'helper_state') throw error;
            const active = await checkBridgeState('bridge-resume');
            if (active.requestId !== id || active.importStarted) throw error;
            return {phase: 'searching'};
          }
        };
        let admission;
        if (pending) {
          const known = await receipt(keyFor(pending.requestId));
          if (known) { await complete(known); return; }
          if (pending.local) throw new Error('Приём сохранённого акта пока не подтверждён.');
        } else {
          const query = searchQuery(caseNumber, actDate);
          const reprocess = !row && form.elements.kad_reprocess?.checked === true;
          let stored = null, params;
          if (employee && form.dataset.kadReuse === '1' && !verifyPrintedDate && !manual) {
            params = new URLSearchParams({employee, case_number: protocol.normalizeCase(caseNumber),
              act_date: actDate || '', reprocess: String(reprocess)});
            stored = await chooseSaved(params, row);
            if (stored === false || progress?.blocked()) {
              if (row) completedRow = {deferred: true};
              status.textContent = 'Поиск отменён.';
              return;
            }
            if (!row && (form.elements.case_number.value !== caseNumber ||
                (form.elements.act_date?.value || null) !== actDate || form.elements.kad_manual_pick?.checked !== manual ||
                (form.elements.kad_reprocess?.checked === true) !== reprocess))
              throw new Error('Параметры изменились. Запустите поиск заново.');
          }
          pending = {
            requestId: row?.requestId || crypto.randomUUID(),
            importStarted: false,
            reprocess,
            ...(employee ? {employee} : {}),
            ...(row ? {queue: true} : query ? {query} : {}),
          };
          if (form.elements.kad_reprocess) form.elements.kad_reprocess.disabled = true;
          if (stored) {
            params.set('run', pending.requestId);
            params.set('task_id', String(stored));
            if (beforeTransfer) {
              const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode('saved:' + stored));
              releaseFirstTransfer = beforeTransfer(Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2, '0')).join(''));
            }
            pending.local = pending.importStarted = true;
            save();
            posted = true;
            const response = await fetch('/kad-helper/reuse', {method: 'POST', body: params,
              credentials: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(30000)});
            if ([409, 422].includes(response.status)) {
              releaseFirstTransfer?.();
              pending = null; save();
              if (!queueBusy && form.elements.kad_reprocess) form.elements.kad_reprocess.disabled = false;
              throw new Error('Акт или учётная запись изменились. Проверьте задание или выберите PDF вручную.');
            }
            if (!response.ok) throw new Error('Проверьте приём сохранённого акта.');
            await complete(taskURL(await response.json()));
            return;
          }
          save();
          admission = await startSearch();
        }
        let searchStarted = Date.now();
        let result, retried = false;
        while (Date.now() - (selectedAt ?? searchStarted) < 5 * 60 * 1000) {
          if (pending.cancelRequested) break;
          if (candidateError) throw candidateError;
          if (admission?.phase === 'pacing') {
            if (progress?.blocked()) { pending.cancelRequested = true; break; }
            if (!pending.waiting) { pending.waiting = true; save(); }
            status.textContent = 'Жду очереди открытия карточки КАД…';
            progress?.stage(status.textContent);
            await pause(admission.waitMs);
            if (pending.cancelRequested || progress?.blocked()) continue;
            if (!row && (form.elements.case_number.value !== caseNumber ||
                (form.elements.act_date?.value || null) !== actDate || form.elements.kad_manual_pick?.checked !== manual))
              throw new Error('Параметры изменились. Проверьте дело и начните поиск заново.');
            admission = await startSearch();
            if (admission.phase !== 'pacing') { delete pending.waiting; save(); }
            continue;
          }
          const gated = admission?.phase === 'cooldown';
          result = gated ? admission : await checkBridgeState('bridge-status', pending.requestId);
          if (pending.cancelRequested) break;
          if (candidateError) throw candidateError;
          if (result.phase === 'ready') break;
          if (result.pacing && progress?.blocked()) {
            pending.cancelRequested = true;
            save();
            break;
          }
          if (gated || (result.phase === 'stopped' && result.flowControl === 'cooldown')) {
            if (pending.importStarted || selectedAt || !Number.isSafeInteger(result.retryAt))
              throw new Error('Проверьте приём документа перед продолжением.');
            if (!gated) await send('bridge-finish', pending.requestId, {cooldown: true});
            if (row) {
              completedRow = {retryAt: result.retryAt, persistent: result.persistent};
              pending = null;
              save();
              return;
            }
            const until = new Date(result.retryAt).toLocaleString('ru-RU');
            if (retried || result.persistent || result.retryAt - Date.now() > 900000 || !admission || !employee)
              throw new Error('КАД ограничил поиск (429). Повторите после ' + until + '. Номер дела сохранён в форме.');
            retried = true;
            status.textContent = 'КАД ограничил поиск (429). Попробую снова после ' + until + '. Оставьте вкладку открытой.';
            const known = await waitForSearch(result.retryAt, caseNumber, actDate, manual);
            if (known) { await complete(known); return; }
            admission = await startSearch();
            searchStarted = Date.now();
            continue;
          }
          if (result.flowControl === 'slow') progress?.slow();
          if (result.flowControl === 'stop') progress?.stop(new Error(result.reason));
          if (result.phase === 'stopped') {
            const error = new Error(result.reason || 'КАД не подтвердил документ. Поиск остановлен.');
            error.pdfFailed = result.pdfFailed;
            if (result.pdfFailed) error.recovery = result.recovery;
            error.rowOnly = result.flowControl === 'row' || result.flowControl === 'slow';
            throw error;
          }
          if (result.phase === 'documents') {
            // Only defer a known choice before acquisition, never a challenge,
            // a transfer, an uncertain receipt or an incomplete empty inventory.
            if (deferChoices && row && !selectedAt && !pending.importStarted &&
                !form.elements.kad_manual_pick?.checked && result.caseNumber === row.caseNumber &&
                (result.requestedDate || null) === actDate && result.candidates?.length &&
                (result.candidates.length > 1 || actDate)) {
              pending.cancelRequested = true;
              save();
              await finishCancelledSearch();
              completedRow = {deferred: true};
              return;
            }
            if (row && (result.caseNumber !== row.caseNumber || (result.requestedDate || null) !== actDate))
              throw new Error('Вкладка КАД относится к другому делу. Проверьте очередь.');
            if (progress && !selectedAt) {
              if (progress.blocked()) {
                pending.cancelRequested = true;
                save();
                break;
              }
              progress.stage('Выберите акт');
            }
            status.textContent = 'Выберите судебный акт ниже.';
            showCandidateChoices(result);
            if (!(result.candidates || []).length) {
              throw new Error('В раскрытой хронологии не видно PDF. Полнота списка не подтверждена.');
            }
            if (result.requestedDate && result.verifyPrintedDate !== true &&
                !(result.candidates || []).some(item => item.actDate === result.requestedDate)) {
              offerPrintedDate = form.dataset.kadVerifyPdfDate === '1' && actDate === result.requestedDate &&
                (caseNumber.trim().toUpperCase().replace(/^A/, 'А') === result.caseNumber);
              const dates = nearbyActDates(result.candidates, result.requestedDate);
              const nearby = dates.length ? ` Ближайшие видимые даты актов — ${dates.join(', ')}.` : '';
              throw Object.assign(new Error(`В видимой хронологии нет PDF с указанной датой. Ничего не импортировано.${nearby}`), {rowOnly: true});
            }
            await pause(750);
            continue;
          }
          if (result.phase === 'acquiring') {
            selectedAt ??= Date.now();
            progress?.stage('Получаю PDF');
            if (progress) dismiss();
          }
          status.textContent = result.notice || ({prepared: 'Открываю КАД…', searching: 'Ищу дело в КАД…', card: 'Открываю хронологию дела…', acquiring: 'Выбор принят. Получаю PDF…'})[result.phase] || 'Ожидаю документ…';
          if (result.phase === 'searching' || result.phase === 'prepared' || result.phase === 'card')
            progress?.stage(status.textContent);
          await pause(1000);
        }
        if (pending.cancelRequested) {
          await finishCancelledSearch(admission?.phase === 'pacing');
          if (progress) completedRow = {deferred: true};
          status.textContent = 'Поиск остановлен. Уточните номер дела или дату и нажмите «Найти дело в КАД».';
          return;
        }
        if (result?.phase !== 'ready') throw new Error('Истекло время ожидания. Поиск не повторялся.');
        progress?.stage('Передаю PDF');
        status.textContent = 'Передаю PDF на распознавание…';
        if (row && (row.caseNumber !== result.source?.caseNumber || row.requestId !== result.source?.requestId ||
            (result.source?.actDate || null) !== actDate)) {
          throw new Error('Документ относится к другому запуску. Проверьте дело.');
        }
        const binary = atob(result.body);
        const bytes = Uint8Array.from(binary, char => char.charCodeAt(0));
        const body = new FormData();
        body.append('file', new Blob([bytes], {type: 'application/pdf'}), 'kad-document.pdf');
        body.append('idempotency_key', keyFor(pending.requestId));
        body.append('reprocess', pending.reprocess === true ? 'true' : 'false');
        if (form.dataset.kadImportEmployee === '1' && (pending.employee || employee)) {
          body.append('employee', pending.employee || employee);
        }
        const sourceJSON = JSON.stringify(result.source);
        if (new Blob([sourceJSON]).size > 16384) throw new Error('Список документов слишком велик для автоматической передачи. Нужна ручная проверка.');
        body.append('source', sourceJSON);
        if (beforeTransfer) {
          const digest = await crypto.subtle.digest('SHA-256', bytes);
          const identity = JSON.stringify([result.source.cardUrl, result.source.selectedUrl, ...new Uint8Array(digest)]);
          const fingerprint = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(identity));
          releaseFirstTransfer = beforeTransfer(Array.from(new Uint8Array(fingerprint), n => n.toString(16).padStart(2, '0')).join(''));
        }
        const resumingImport = pending.importStarted;
        await send('bridge-importing', pending.requestId);
        pending.importStarted = true;
        delete pending.query;
        save();
        posted = true;
        const response = await fetch('/kad-helper/import', {method: 'POST', body, credentials: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(90000)});
        if (!response.ok) {
          const payload = await response.json().catch(() => null);
          const detail = payload?.detail;
          if (response.status === 409 && detail?.code === 'kad_employee_changed') {
            showEmployeeChange();
            return;
          }
          if ((!resumingImport && (response.status === 413 || response.status === 422)) ||
              (response.status === 409 && detail?.code === 'kad_source_conflict')) {
            releaseFirstTransfer?.();
            await send('bridge-finish', pending.requestId).catch(() => {});
            pending = null;
            save();
            if (!queueBusy && form.elements.kad_reprocess) form.elements.kad_reprocess.disabled = false;
            if (response.status === 413) throw new Error('PDF превышает допустимый размер для загрузки в Office. Проверьте документ во вкладке КАД.');
            if (response.status === 422) throw new Error('Office отклонил PDF или сведения о деле. Проверьте документ во вкладке КАД.');
            throw new Error(detail.message || 'Выбранный источник уже обрабатывается. Проверьте список заданий.');
          }
          throw new Error('Приём документа не подтверждён. Повторное нажатие проверит результат и использует тот же ключ.');
        }
        await complete(taskURL(await response.json()));
        choices.replaceChildren();
      } catch (error) {
        status.textContent = pending?.cancelRequested ? cancelUnconfirmed
          : error.message || 'Запуск остановлен. Проверьте список заданий.';
        candidateSignature = '';
        choices.replaceChildren();
        if (offerPrintedDate && !progress) offerDateCheck(caseNumber, actDate);
        if (pending?.importStarted) {
          // A lost response can race the Office commit. Only retry receipt
          // reads after a POST, never Find, PDF navigation or the POST itself.
          if (posted) {
            status.textContent = 'Проверяю, получил ли Office документ…';
            try {
              const key = keyFor(pending.requestId);
              let known = await receipt(key);
              if (!known) {
                await pause(1500);
                known = await receipt(key);
              }
              if (known) { await complete(known); return; }
            } catch { /* Keep the same key for explicit recovery. */ }
            status.textContent = 'Office не подтвердил приём PDF. Нажмите «Продолжить приём PDF» для сверки перед повтором.';
          } else if (!queueBusy) {
            // A receipt can appear while a resumed job is reporting a lost buffer.
            try {
              const known = await receipt(keyFor(pending.requestId));
              if (known) { await complete(known); return; }
            } catch { /* Leave the pending receipt accessible. */ }
            status.textContent = 'Приём PDF пока не подтверждён. Проверьте «Мои поступления из КАД» перед повтором. Для другого дела откройте поиск в новой вкладке.';
            if (newSearchTab) newSearchTab.hidden = false;
          }
        } else if (pending && !pending.cancelRequested) {
          if (!posted) releaseFirstTransfer?.();
          await send('bridge-finish', pending.requestId).catch(() => {});
          pending = null; save();
          if (['helper_state', 'opening_timeout', 'invalid_binding', 'invalid_selection', 'pdf_not_ready'].includes(error.code)) {
            if (error.code === 'helper_state')
              status.textContent = row ? 'Поиск прервался до передачи PDF.' : 'PDF не передан. Повторите поиск дела.';
            error.rowOnly = true;
          }
          const recovery = error.recovery;
          if (error.pdfFailed) status.textContent += recovery
            ? ' Распознавание не запущено.'
            : ' Если файл уже скачан, выберите «Загрузить PDF с компьютера».';
          if (error.rowOnly) completedRow = {rowError: status.textContent, recovery};
          if (!row && recovery) {
            const actions = recoveryActions(recovery, caseNumber);
            if (actions) choices.append(actions);
          }
          if (manualSearch) manualSearch.hidden = error.pdfFailed === true;
          if (!queueBusy && form.elements.kad_reprocess) form.elements.kad_reprocess.disabled = false;
        }
      } finally {
        busy = false;
        updateSearchAction();
        if (button) button.disabled = queueBusy || form.dataset.kadBridge !== 'ready';
      }
    }
    return {
      get busy() { return busy; },
      get pending() { return pending; },
      updateSearchAction, search,
      async reconcile(items, mode) {
        // Clearing the encrypted local list never requires PDF permission.
        // Leave an unrelated single lookup or another account's tab untouched.
        if (mode === 'clear') {
          if (!pending?.queue || pending.employee !== employee) return;
          try {
            const active = await checkBridgeState('bridge-resume');
            if (active.requestId === pending.requestId) await send('bridge-finish', active.requestId);
          } catch {
            status.textContent = 'Состояние вкладки КАД неизвестно. Проверьте журнал и откройте поиск в новой вкладке.';
            delete status.dataset.quiet;
            if (newSearchTab) newSearchTab.hidden = false;
          }
          pending = null; save();
          return;
        }
        const active = await checkBridgeState('bridge-resume');
        const id = pending?.requestId || active.requestId;
        if (!id) return;
        const row = items.find(item => item.requestId === id);
        if (!row && mode === 'restore') return;
        if (!row || (active.requestId && active.requestId !== id)) {
          throw new Error('Сначала завершите прежний поиск в этой вкладке.');
        }
        if (mode === 'restore' && !row.task_url) return;
        if (mode === 'defer' && !row.task_url) throw new Error('Сначала завершите прежний поиск.');
        const expired = active.importStarted && !row.task_url &&
          (await checkBridgeState('bridge-status', id)).phase === 'stopped';
        if (row.task_url || !active.requestId || expired) {
          if (active.requestId) await send('bridge-finish', id, {taskUrl: row.task_url});
          pending = null; save();
          status.textContent = '';
          status.dataset.quiet = '';
        } else {
          pending = {requestId: id, employee, queue: true, importStarted: !!active.importStarted};
          save();
        }
      },
      async run(row, beforeTransfer, deferChoices, observer) {
        if (pending && pending.requestId !== row.requestId) throw new Error('Сначала завершите прежний поиск.');
        completedRow = null;
        if (observer) {
          progress = observer;
          status = document.createElement('span');
          choices = document.createElement('section');
        }
        try {
          await search(row, beforeTransfer, deferChoices);
          if (observer && !completedRow) throw new Error(status.textContent || 'Проверьте приём документа.');
          if (!observer && completedRow) {
            status.textContent = '';
            status.dataset.quiet = '';
          }
          return completedRow;
        } finally {
          if (observer) dismiss();
          progress = null;
          status = mainStatus;
          choices = choicePanel;
        }
      },
    };
  }

  const lanes = [0, 1, 2].map(createLane);
  const primary = lanes[0];
  form.addEventListener('submit', async event => {
    event.preventDefault(); event.stopImmediatePropagation();
    if (queueBusy) return;
    if (lanes.some(slot => slot.pending?.queue)) {
      if (panel && !panel.hidden) {
        panel.open = true;
        panel.querySelector('#kad-queue-start').focus();
        return;
      }
    }
    await primary.search();
  }, true);

  if (panel && employee && globalThis.SroKadQueue) {
    globalThis.SroKadQueue(panel, employee, {
      async enter(mode) {
        await initialized;
        if (primary.busy || queueBusy || (mode !== 'clear' && form.dataset.kadBridge !== 'ready')) {
          throw new Error('Завершите текущий поиск и проверьте подключение помощника.');
        }
        queueBusy = true;
        if (form.elements.kad_reprocess) form.elements.kad_reprocess.disabled = true;
        submitButton.disabled = true;
      },
      leave() {
        queueBusy = false;
        primary.updateSearchAction();
        if (form.elements.kad_reprocess) form.elements.kad_reprocess.disabled = !!primary.pending;
        submitButton.disabled = form.dataset.kadBridge !== 'ready';
      },
      get width() { return parallel ? lanes.length : 1; },
      recoveryActions,
      async reconcile(items, mode) {
        for (const slot of lanes.slice(0, this.width)) await slot.reconcile(items, mode);
        return lanes.map(slot => slot.pending?.requestId);
      },
      run(row, beforeTransfer, deferChoices, observer) {
        return lanes[observer?.lane ?? 0].run(row, beforeTransfer, deferChoices, observer);
      },
    });
  }
})();
