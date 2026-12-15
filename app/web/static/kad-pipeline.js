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
  const entry = get('queue-entry'), list = get('queue-results');
  const start = get('queue-start'), clear = get('queue-clear');
  const ready = () => !panel.hidden && search.dataset.kadBridge === 'ready' && search.dataset.kadProtocol === '1';
  const empty = () => !entry.hidden && !list.children.length;
  const complete = () => list.children.length && list.querySelectorAll('a[href]').length === list.children.length;
  const numbers = () => Array.from(list.children, row => row.firstElementChild.textContent);
  let opened = false;
  let pending = [], token = '', running = false, auto = false, initialized = false;

  async function validate(fields) {
    const response = await fetch('/kad-helper/queue', {
      method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
      body: new URLSearchParams({employee, ...fields}), signal: AbortSignal.timeout(15000),
    });
    const data = await response.json();
    if (!response.ok || !data.token || !data.items?.length) {
      throw new Error(typeof data.detail === 'string' ? data.detail : 'Проверьте список дел.');
    }
    return {token: data.token, rows: data.items.map(item => item.caseNumber)};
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
    resume.hidden = !pending.length || auto || running || start.disabled || !(empty() || complete());
    waiting.textContent = pending.length ? 'Ожидают поиска (' + pending.length + ') · ' + pending.join(', ') : '';
    panel.classList.toggle('pipeline-empty', empty() && !start.disabled);
    if (!empty()) panel.open = true;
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
  async function advance() {
    if (!pending.length || !auto || start.disabled || !ready()) return;
    if (JSON.stringify(numbers()) === JSON.stringify(pending)) {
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
          if (pending.length && JSON.stringify(numbers()) === JSON.stringify(pending)) persist(null);
        }
        if (action === 'add') {
          const raw = input.value;
          const next = await validate({dockets: [...pending, raw].join('\n')});
          if (next.rows.some(number => numbers().includes(number))) {
            throw new Error('Дело уже есть в текущем списке. Проверьте очередь сверки.');
          }
          if (!ready()) throw new Error('Проверьте подключение помощника.');
          persist(next);
          if (input.value === raw) input.value = '';
          status.textContent = 'Добавлено в очередь';
          input.focus();
          auto = true;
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
  observer.observe(panel, {attributes: true, subtree: true, attributeFilter: ['hidden', 'disabled'], childList: true});
  sync();
})();
