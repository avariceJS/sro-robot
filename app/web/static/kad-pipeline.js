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
  const complete = () => list.children.length && list.querySelectorAll('a[href]').length === list.children.length;
  const numbers = () => Array.from(list.children, row => row.firstElementChild.textContent);
  const appended = () => pending.length && JSON.stringify(numbers().slice(-pending.length)) === JSON.stringify(pending);
  let opened = false, restored = false, expanded = false;
  try { restored = !!localStorage.getItem(currentKey); } catch { /* The helper reports unavailable storage. */ }
  let pending = [], token = '', running = false, auto = false, initialized = false;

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
    if (!opened) {
      opened = true;
      if (!get('case-number').value && !get('act-date').value) {
        get('single').open = false;
        if (document.activeElement === document.body || document.activeElement === get('case-number')) input.focus();
      }
    }
    submit.disabled = running;
    upload.disabled = running;
    const count = list.children.length;
    const accepted = list.querySelectorAll('a[href]').length;
    download.hidden = !count;
    if ((expanded && empty()) || (start.disabled && list.querySelector('[aria-current]'))) restored = false;
    const paused = restored && count && accepted < count && !start.disabled;
    get('restored').hidden = !paused;
    get('list-summary').textContent = count
      ? ' · ' + (paused ? 'пауза · ' : '') + 'принято PDF ' + accepted + ' из ' + count : '';
    get('version').hidden = dated();
    get('parallel-hint').hidden = search.dataset.kadParallel !== '3';
    resume.hidden = !pending.length || auto || running || start.disabled || !(empty() || complete());
    waiting.textContent = pending.length ? 'Ожидают поиска (' + pending.length + ') · ' + pending.join(', ') : '';
    panel.classList.toggle('pipeline-empty', empty() && !start.disabled);
    if (empty()) expanded = false;
    if (count && !expanded && !start.disabled) {
      panel.open = !complete();
      expanded = true;
    }
    if (start.disabled && !complete() && count) panel.open = true;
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
          if (next.rows.some(number => numbers().includes(number))) {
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
      status.textContent = 'Строк из Excel · ' + data.dockets.split('\n').length + '. Нажмите «Распознать».';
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
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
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
  const observer = new MutationObserver(sync);
  observer.observe(search, {attributes: true, attributeFilter: ['data-kad-bridge', 'data-kad-protocol']});
  for (const element of [panel, entry, start, clear]) {
    observer.observe(element, {attributes: true, attributeFilter: ['hidden', 'disabled']});
  }
  observer.observe(list, {childList: true});
  sync();
})();
