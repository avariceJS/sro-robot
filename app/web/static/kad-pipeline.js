/* Keep the acquisition tab alive. The installed helper owns PDF selection,
   transfer, recovery and receipts. Stage only encrypted, unstarted numbers. */
(() => {
  const get = id => document.getElementById('kad-' + id);
  const search = get('browser-search'), panel = get('queue'), form = get('pipeline');
  if (!form || !navigator.locks) return;
  const employee = search.dataset.kadEmployee;
  const key = 'sro-kad-waiting-v1:' + employee;
  const input = get('numbers'), submit = get('add'), resume = get('resume');
  const waiting = get('waiting'), status = get('pipeline-status');
  const file = get('xlsx'), upload = get('import'), download = get('export');
  const currentKey = 'sro-kad-queue-v1:' + employee;
  const dated = () => panel.dataset.datedQueue === '1';
  const entry = get('queue-entry'), list = get('queue-results');
  const start = get('queue-start'), clear = get('queue-clear');
  const ready = () => !panel.hidden && search.dataset.kadBridge === 'ready' && search.dataset.kadProtocol === '1';
  const empty = () => !entry.hidden && !list.children.length;
  // Recovery links open the source in KAD. Only a direct task link is an Office receipt.
  const receipts = () => list.querySelectorAll(':scope > li > a[href^="/tasks/"]').length;
  const complete = () => list.children.length && receipts() === list.children.length;
  const numbers = () => Array.from(list.children, row => row.firstElementChild.textContent);
  const appended = () => pending.length && JSON.stringify(numbers().slice(-pending.length)) === JSON.stringify(pending);
  let restored = false, expanded = false;
  try { restored = !!localStorage.getItem(currentKey); } catch { /* The helper reports unavailable storage. */ }
  let pending = [], token = '', running = false, auto = false, initialized = false;

  // Store helpers through 0.3.14 use one message for several interruptions.
  // Keep the extension's controls, transfer checks and encrypted plan intact.
  function explainInterruption() {
    const legacy = 'Потеряна связь с состоянием запуска помощника.';
    const state = get('queue-state');
    if (!list.textContent.includes(legacy) && state.textContent !== legacy) return;
    const rows = Array.from(list.children).filter(row => !row.querySelector(':scope > a[href^="/tasks/"]'));
    const active = rows.filter(row => row.lastElementChild.textContent !== 'Отложено');
    const interrupted = active.filter(row => row.lastElementChild.firstChild?.nodeValue?.startsWith(legacy));
    if (!interrupted.length && state.textContent !== legacy) return;
    for (const row of interrupted) {
      const text = row.lastElementChild.firstChild;
      text.nodeValue = text.nodeValue.replace(legacy, 'Поиск прервался.');
    }
    if (start.disabled || start.hidden) return;
    if (state.textContent === legacy) {
      state.textContent = start.textContent === 'Проверить приём PDF'
        ? 'Сначала проверьте, получен ли PDF.'
        : 'Список сохранён. Продолжите поиск с места остановки.';
    }
    if (interrupted.length === 1 && active.length === 1 &&
        ['Начать поиск', 'Продолжить поиск'].includes(start.textContent)) {
      start.textContent = 'Повторить поиск · ' + active[0].firstElementChild.textContent;
    }
  }

  async function validate(fields) {
    const response = await fetch('/kad-helper/queue', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
      body: new URLSearchParams({employee, dated_queue: dated() ? "1" : "0", ...fields}), signal: AbortSignal.timeout(15000),
    });
    const data = await response.json();
    if (!response.ok || !data.token || !data.items?.length) {
      throw new Error(typeof data.detail === 'string' ? data.detail : 'Проверьте список дел.');
    }
    return {token: data.token, rows: data.items.map(item =>
      item.caseNumber + (item.actDate ? ' | ' + item.actDate.split('-').reverse().join('.') : ''))};
  }
  function show() {
    form.hidden = !ready();
    if (form.hidden) return;
    submit.disabled = running;
    upload.disabled = running;
    const count = list.children.length;
    if (count) explainInterruption();
    const accepted = receipts();
    const received = count > 0 && accepted === count;
    const finished = received && !start.disabled && !pending.length;
    panel.classList.toggle('pipeline-finished', finished);
    get('review-link').hidden = !finished;
    if (finished && status.textContent === 'Добавлено в очередь') status.textContent = '';
    download.hidden = !count;
    if ((expanded && empty()) || (start.disabled && list.querySelector('[aria-current]'))) restored = false;
    const paused = restored && count && accepted < count && !start.disabled;
    get('restored').hidden = !paused;
    get('list-summary').textContent = count
      ? ' · ' + (paused ? 'пауза · ' : '') + 'принято PDF ' + accepted + ' из ' + count : '';
    get('version').hidden = dated();
    const progress = get('progress');
    progress.hidden = !count;
    progress.max = count || 1;
    progress.value = accepted;
    resume.hidden = !pending.length || auto || running || start.disabled || !(empty() || complete());
    waiting.textContent = pending.length ? 'Ожидают поиска · ' + pending.length : '';
    panel.classList.toggle('pipeline-empty', empty() && !start.disabled);
    if (empty()) expanded = false;
    if (count && !expanded && !start.disabled) {
      panel.open = true;
      expanded = true;
    }
    if (start.disabled && count && !panel.open) panel.open = true;
  }
  function persist(next) {
    if ((localStorage.getItem(key) || '') !== token) throw new Error('Очередь изменилась в другой вкладке. Обновите страницу.');
    if (next) localStorage.setItem(key, next.token);
    else localStorage.removeItem(key);
    token = next?.token || '';
    pending = next?.rows || [];
  }

  // Wait for one non-acquiring helper action (validation or clearing a fully
  // receipted list). Never click Continue, retry an upload or dismiss a prompt.
  function control(button) {
    return new Promise((resolve, reject) => {
      const observer = new MutationObserver(() => {
        if (start.disabled) return;
        observer.disconnect();
        clearTimeout(timeout);
        resolve();
      });
      const timeout = setTimeout(() => {
        observer.disconnect();
        reject(new Error('Проверьте состояние списка перед продолжением.'));
      }, 20000);
      observer.observe(start, {attributes: true, attributeFilter: ['disabled']});
      button.click();
    });
  }
  async function joinRunningList() {
    if (panel.dataset.parallel !== '3' || pending.length + list.children.length > 50) return;
    // The helper owns the active Web Lock and merges both employee-bound tokens.
    panel.dispatchEvent(new Event('kad-append'));
    if (!panel.dataset.appending) return;
    await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        observer.disconnect();
        reject(new Error('Проверьте добавленные дела в списке перед продолжением.'));
      }, 70000);
      const observer = new MutationObserver(() => {
        if (panel.dataset.appending) return;
        clearTimeout(timeout);
        observer.disconnect();
        resolve();
      });
      observer.observe(panel, {attributes: true, attributeFilter: ['data-appending']});
    });
    if (appended()) {
      persist(null);
      auto = false;
    }
  }
  async function advance() {
    if (!pending.length || !auto || start.disabled || !ready()) return;
    if (!dated() && pending.some(row => row.includes('|'))) throw new Error(get('version').textContent);
    if (appended()) {
      // A reload between validation and handoff must not submit the same batch again.
      persist(null);
      auto = false;
      return;
    }
    if (complete() && !clear.hidden) await control(clear);
    if (!empty() || !ready() || start.disabled) return;
    get('queue-list').value = pending.join('\n');
    await control(start);
    if (!ready() || start.disabled || JSON.stringify(numbers()) !== JSON.stringify(pending)) {
      throw new Error('Проверьте список перед продолжением.');
    }
    persist(null);
    auto = false;
    start.click();
  }
  async function update(action) {
    if (running) return;
    running = true;
    show();
    try {
      await navigator.locks.request(key, {ifAvailable: true}, async lock => {
        if (!lock || (initialized && (localStorage.getItem(key) || '') !== token)) {
          throw new Error('Очередь меняется в другой вкладке. Обновите страницу.');
        }
        if (!initialized) {
          token = localStorage.getItem(key) || '';
          if (token) pending = (await validate({token})).rows;
          initialized = true;
          if (appended()) persist(null);
        }
        if (action === 'add') {
          const raw = input.value;
          const next = await validate({dockets: [...pending, raw].join('\n')});
          if (!dated() && next.rows.some(row => row.includes('|'))) throw new Error(get('version').textContent);
          if (!complete() && next.rows.some(number => numbers().includes(number))) {
            throw new Error('Дело уже есть в текущем списке. Проверьте очередь сверки.');
          }
          if (!ready()) throw new Error('Проверьте подключение помощника.');
          persist(next);
          if (input.value === raw) {
            input.value = '';
            input.dispatchEvent(new Event('input'));
          }
          status.textContent = !empty() && !complete() && !start.disabled
            ? 'Новые дела ждут. Продолжите текущий список или уберите его и нажмите «Продолжить очередь».'
            : 'Добавлено в очередь';
          input.focus();
          auto = true;
          if (start.disabled) await joinRunningList();
        }
        if (action === 'resume') auto = true;
        await advance();
      });
    } catch (error) {
      auto = false;
      status.textContent = error.name === 'Error' ? error.message : 'Не удалось обновить очередь. Проверьте подключение и хранение данных в браузере.';
    } finally {
      running = false;
      show();
    }
  }
  upload.addEventListener('click', () => file.click());
  file.addEventListener('change', async () => {
    const sheet = file.files[0];
    file.value = '';
    if (!sheet || running) return;
    if (!/\.xlsx$/i.test(sheet.name) || sheet.size > 1048576) {
      status.textContent = 'Выберите файл XLSX до 1 МБ.';
      return;
    }
    upload.disabled = true;
    try {
      const response = await fetch('/kad-review/import.xlsx?employee=' + encodeURIComponent(employee), {
        method: 'POST', credentials: 'same-origin', redirect: 'error', body: sheet,
        signal: AbortSignal.timeout(15000),
      });
      const data = await response.json();
      if (!response.ok || !data.dockets) throw new Error(data.detail || 'Проверьте таблицу.');
      const text = [input.value.trim(), data.dockets].filter(Boolean).join('\n');
      if (text.length > input.maxLength) throw new Error('В списке слишком много данных.');
      input.value = text;
      input.dispatchEvent(new Event('input'));
      status.textContent = 'Строк из Excel · ' + data.dockets.split('\n').length + '. Нажмите «Найти дела».';
      input.focus();
    } catch (error) {
      status.textContent = error.name === 'Error' ? error.message : 'Не удалось прочитать Excel.';
    } finally { upload.disabled = running; }
  });
  download.addEventListener('click', async () => {
    download.disabled = true;
    try {
      const current = JSON.parse(localStorage.getItem(currentKey));
      const response = await fetch('/kad-review/results.xlsx', {
        method: 'POST', credentials: 'same-origin', redirect: 'error', cache: 'no-store',
        body: new URLSearchParams({employee, token: current.token}), signal: AbortSignal.timeout(20000),
      });
      if (!response.ok) throw new Error();
      const link = document.createElement('a');
      link.href = URL.createObjectURL(await response.blob());
      link.download = 'kad-results.xlsx';
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 30000);
    } catch { status.textContent = 'Не удалось получить результаты списка. Проверьте очередь сверки.'; }
    finally { download.disabled = false; }
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (input.value.trim() && ready()) update('add');
  });
  // A single-line input silently strips line breaks from pasted dockets.
  search.elements.case_number.addEventListener('paste', event => {
    const raw = event.clipboardData?.getData('text/plain')?.trim();
    if (!raw || !/[\r\n]/.test(raw)) return;
    event.preventDefault();
    get('list-input-tab').click();
    const merged = [input.value.trim(), raw].filter(Boolean).join('\n');
    if (merged.length > input.maxLength) {
      status.textContent = 'Слишком длинный список. Вставьте меньше строк.';
      return;
    }
    input.value = merged;
    input.dispatchEvent(new Event('input', {bubbles: true}));
    if (ready()) input.focus();
  });
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.isComposing) {
      event.preventDefault();
      if (!running) form.requestSubmit();
    }
  });
  resume.addEventListener('click', () => update('resume'));
  get('queue-pause').addEventListener('click', () => { auto = false; });
  clear.addEventListener('click', event => { if (event.isTrusted) auto = false; });
  window.addEventListener('storage', event => {
    if (event.key === key || !event.key) {
      auto = false;
      initialized = false;
      pending = [];
      sync();
    }
  });
  function sync() {
    if (running) return;
    show();
    if (ready() && (!initialized || (auto && pending.length && complete() && !start.disabled))) update('sync');
  }
  // The installed helper still needs this page until receipts arrive.
  window.addEventListener('beforeunload', event => {
    if (!running && (!start.disabled || complete())) return;
    event.preventDefault();
    event.returnValue = '';
  });
  const observer = new MutationObserver(sync);
  observer.observe(search, {attributes: true, attributeFilter: ['data-kad-bridge', 'data-kad-protocol']});
  for (const element of [panel, entry, start, clear]) {
    observer.observe(element, {attributes: true, attributeFilter: ['hidden', 'disabled']});
  }
  observer.observe(list, {childList: true});
  sync();
})();
