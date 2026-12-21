/* One browser profile, one employee. The server alone confirms accepted rows. */
globalThis.SroKadQueue = function (panel, employee, bridge) {
  const key = 'sro-kad-queue-v1:' + employee;
  const control = id => panel.querySelector('#kad-queue-' + id);
  const input = control('list'), entry = control('entry'), state = control('state');
  const start = control('start'), pause = control('pause'), clear = control('clear');
  const list = control('results');
  let saved = null, items = [], busy = false, stopping = false;
  const message = text => { state.textContent = text; };
  const problem = 'Не удалось сохранить очередь в этом браузере. Проверьте настройки хранения данных.';
  const changed = 'Список изменился в другой вкладке. Обновите страницу.';
  function read() {
    try {
      const raw = localStorage.getItem(key);
      if (!raw) return null;
      try {
        const data = JSON.parse(raw);
        if (typeof data.token === 'string' && data.token &&
            (!data.deferred || Array.isArray(data.deferred))) return data;
      } catch { /* Damaged site data can still be removed explicitly. */ }
      return {damaged: raw};
    } catch { throw new Error(problem); }
  }
  function write(next) {
    if (JSON.stringify(read()) !== JSON.stringify(saved)) throw new Error(changed);
    try {
      if (next) localStorage.setItem(key, JSON.stringify(next));
      else localStorage.removeItem(key);
    } catch { throw new Error(problem); }
    saved = next;
  }
  const stages = new Map(), errors = new Map();
  let limited = false, append = null, pauseRun = null;
  // Retain the first marker in the format used by earlier installations.
  function transfers() {
    return saved?.transferring
      ? {[saved.transferring]: saved.fingerprint, ...saved.additional} : {};
  }
  function updateTransfers(values) {
    const {transferring, fingerprint, additional, ...plan} = saved;
    const entries = Object.entries(values);
    if (entries.length) {
      [plan.transferring, plan.fingerprint] = entries.shift();
      if (entries.length) plan.additional = Object.fromEntries(entries);
    }
    write(plan);
  }
  function mark(id, fingerprint) {
    const current = transfers();
    if (Object.hasOwn(current, id)) {
      if (fingerprint !== current[id]) throw new Error('Для повтора нужен тот же PDF. Сверьте документ в журнале КАД.');
      return;
    }
    updateTransfers({...current, [id]: fingerprint});
    return () => {
      const latest = transfers();
      delete latest[id];
      updateTransfers(latest);
    };
  }
  function nextRow() {
    return items.find(item => !item.task_url && !saved.deferred?.includes(item.requestId));
  }
  function render() {
    const accepted = items.filter(item => item.task_url).length;
    const complete = items.length > 0 && accepted === items.length;
    const next = nextRow();
    const active = items.filter(item => !item.task_url && !saved.deferred?.includes(item.requestId));
    const retry = !busy && next && !saved.retryAt && active.every(item => errors.has(item.requestId));
    entry.hidden = !!saved;
    control('hint').hidden = !!saved;
    input.disabled = busy;
    clear.hidden = !saved || busy;
    clear.textContent = complete ? 'Новый список' : 'Убрать список';
    start.hidden = complete || !!pauseRun;
    start.disabled = busy;
    start.textContent = !saved ? 'Проверить список' : saved.transferring ? 'Проверить приём PDF'
      : !items.length ? 'Восстановить список' : !next ? 'Вернуться к отложенным'
      : retry ? active.length === 1 ? 'Повторить поиск · ' + next.caseNumber : 'Повторить поиск'
      : accepted || saved.retryAt || saved.deferred?.length ? 'Продолжить поиск' : 'Начать поиск';
    pause.hidden = !pauseRun;
    pause.disabled = stopping;
    if (items.length) {
      const held = items.filter(item => !item.task_url && saved.deferred?.includes(item.requestId)).length;
      const hold = saved.retryAt && !complete
        ? ' · КАД ограничил поиск (429). Список сохранён. ' +
          (pauseRun && !stopping ? 'Продолжу автоматически после ' : 'Можно продолжить после ') +
          new Date(saved.retryAt).toLocaleString('ru-RU') + (pauseRun && !stopping ? '. Оставьте вкладку открытой.' : '.')
        : limited && !complete ? ' · Поиск по одному делу' : '';
      message('Принято PDF · ' + accepted + ' из ' + items.length + (held ? ' · Отложено ' + held : '') +
        (stages.size ? ' · В работе ' + stages.size : '') + hold);
    }
    list.replaceChildren();
    for (const item of items) {
      const row = document.createElement('li');
      const number = document.createElement('span');
      number.textContent = item.caseNumber + (item.actDate ? ' | ' + item.actDate.split('-').reverse().join('.') : '');
      const error = errors.get(item.requestId);
      const result = document.createElement(item.task_url ? 'a' : error?.recovery ? 'div' : 'span');
      if (item.task_url) {
        result.href = item.task_url + '?pipeline=1';
        result.textContent = 'Открыть задание';
        result.target = '_blank';
        result.rel = 'noopener';
      } else if (stages.has(item.requestId)) {
        row.setAttribute('aria-current', 'step');
        result.textContent = stages.get(item.requestId);
      } else {
        result.textContent = Object.hasOwn(transfers(), item.requestId) ? 'Приём не подтверждён'
          : error?.message || (saved.deferred?.includes(item.requestId) ? 'Отложено' : 'В очереди');
        if (error?.recovery && !Object.hasOwn(transfers(), item.requestId)) {
          const actions = bridge.recoveryActions(error.recovery, item.caseNumber);
          if (actions) result.append(actions);
        }
        if (!busy && !saved.transferring && item === next && items.length - accepted > 1) {
          const defer = document.createElement('button');
          defer.textContent = 'Отложить';
          defer.type = 'button';
          defer.setAttribute('aria-label', 'Отложить дело ' + item.caseNumber);
          defer.addEventListener('click', () => execute('defer', item.requestId));
          if (errors.has(item.requestId)) result.append(defer);
          else result.replaceChildren(defer);
        }
      }
      row.append(number, result);
      list.append(row);
      if (stages.keys().next().value === item.requestId) list.scrollTop = row.offsetTop - list.offsetTop;
    }
  }
  // A slow snapshot must never overwrite receipts returned by a later one.
  let reading = Promise.resolve();
  function refresh(raw = '', extra = '') {
    const turn = reading.then(() => readPlan(raw, extra));
    reading = turn.catch(() => {});
    return turn;
  }
  async function readPlan(raw, extra) {
    if (saved?.damaged) throw new Error('Список повреждён. Уберите его и проверьте журнал КАД.');
    const body = new URLSearchParams({employee, dated_queue: '1', ...(saved ? {token: saved.token} : {dockets: raw})});
    if (extra) body.set('append_token', extra);
    const response = await fetch('/kad-helper/queue', {
      method: 'POST', credentials: 'same-origin', redirect: 'error', cache: 'no-store',
      signal: AbortSignal.timeout(15000), body,
    });
    const data = await response.json();
    if (!response.ok) {
      const error = new Error(typeof data.detail === 'string' ? data.detail : 'Проверьте список дел.');
      error.status = response.status;
      throw error;
    }
    if (!data.token || (saved && !extra && data.token !== saved.token) || !data.items?.length ||
        data.items.some(row => row.task_url && !/^\/tasks\/\d+$/.test(row.task_url))) {
      throw new Error('Не удалось сверить список дел.');
    }
    if (extra) {
      if (data.items.length <= items.length || items.some((item, i) => item.requestId !== data.items[i].requestId))
        throw new Error(changed);
      write({...saved, token: data.token});
    } else if (!saved) write({token: data.token});
    items = data.items;
    const pending = transfers();
    const accepted = items.filter(row => row.task_url && Object.hasOwn(pending, row.requestId));
    if (accepted.length) {
      for (const row of accepted) delete pending[row.requestId];
      updateTransfers(pending);
    }
  }

  async function processRows(reserved) {
    const width = bridge.width || 1;
    const running = new Map(), attempted = new Set();
    let failure, wake, appending, nextStart = 0, resumed = false;
    const recovery = Object.keys(transfers());
    pauseRun = () => { stopping = true; wake?.(); };
    function stop(error) {
      failure ||= error;
      stopping = true;
      wake?.();
    }
    function defer(id) {
      write({...saved, deferred: [...(saved.deferred || []), id]});
    }
    function stage(id, value) {
      if (stages.get(id) === value) return;
      stages.set(id, value);
      render();
    }
    function wait(delay) {
      let timer;
      return new Promise(resolve => {
        wake = resolve;
        if (delay !== undefined) timer = setTimeout(resolve, delay);
      }).finally(() => clearTimeout(timer));
    }
    async function run(row, lane) {
      const id = row.requestId;
      try {
        errors.delete(id);
        stage(id, 'Поиск в КАД');
        const result = await bridge.run(row, fingerprint => mark(id, fingerprint),
          width === 1 && !saved.manual && !saved.transferring && items.length > 1,
          width > 1 ? {
            lane, stop, blocked: () => stopping,
            stage: label => stage(id, label),
            slow() { if (!limited) { limited = true; render(); } },
          } : null);
        if (result?.retryAt && !Object.hasOwn(transfers(), id)) {
          limited = true;
          attempted.delete(id);
          write({...saved, retryAt: Math.max(saved.retryAt || 0, result.retryAt)});
          if (resumed || result.persistent || saved.retryAt - Date.now() > 900000) stopping = true;
          return;
        }
        await refresh();
        const receipt = items.find(item => item.requestId === id)?.task_url;
        if ((result?.deferred || result?.rowError) && !receipt && !Object.hasOwn(transfers(), id)) {
          // attempted prevents automatic replay in this pass. Only an explicit
          // deferral (or a pending document choice) belongs in the held list.
          if (result.rowError) errors.set(id, {message: result.rowError, recovery: result.recovery});
          else defer(id);
        } else if (!receipt || receipt !== result) {
          throw new Error(Object.hasOwn(transfers(), id) ? 'Приём не подтверждён. Проверьте квитанцию перед продолжением.'
            : 'Поиск приостановлен. Проверьте результат текущего дела.');
        }
      } catch (error) {
        errors.set(id, {message: error.message});
        stop(error);
      } finally {
        stages.delete(id);
        running.delete(lane);
        render();
        wake?.();
      }
    }
    // A single dispatcher owns admission. Each active request keeps its lane
    // until Office has reconciled that exact row, even across a page reload.
    function pick(lane) {
      const own = reserved[lane];

      return items.find(row => !row.task_url && !attempted.has(row.requestId) &&
        (own ? row.requestId === own : !reserved.includes(row.requestId)) &&
        (!recovery.some(id => !attempted.has(id)) || recovery.includes(row.requestId) || own) &&
        !saved.deferred?.includes(row.requestId));
    }
    if (width > 1) {
      panel.dataset.parallel = '3';
      append = () => {
        if (stopping || appending || (saved.transferring && !stages.size)) return;
        const token = localStorage.getItem('sro-kad-waiting-v1:' + employee);
        if (!token) return;
        panel.dataset.appending = '1';
        appending = refresh('', token).then(render, error => message(error.message))
          .finally(() => { appending = null; delete panel.dataset.appending; wake?.(); });
      };
    }
    try {
      if (saved.retryAt) render();
      while (true) {
        if (!stopping && saved.retryAt) {
          limited = true;
          const delay = saved.retryAt - Date.now();
          if (delay > 900000) { stopping = true; continue; }
          if (running.size || appending) { await wait(); continue; }
          if (delay > 0) { await wait(delay); continue; }
          // Reconcile after the wait, before admitting even the first probe.
          await refresh();
          if (stopping) break;
          if (Object.keys(transfers()).some(id => !recovery.includes(id)))
            throw new Error('Проверьте приём PDF перед продолжением.');
          const {retryAt, ...plan} = saved;
          write(plan);
          resumed = true;
          render();
          continue;
        }
        const free = Array.from({length: width}, (_, lane) => lane)
          .filter(lane => !running.has(lane));
        const lane = free.find(n => reserved[n] && pick(n)) ?? free.find(n => pick(n));
        const admit = !stopping && lane !== undefined && running.size < (limited ? 1 : width);
        const delay = nextStart - Date.now();
        if (admit && delay <= 0) {
          const row = pick(lane);
          reserved[lane] = null;
          nextStart = Date.now() + 1500;
          attempted.add(row.requestId);
          running.set(lane, Promise.resolve().then(() => run(row, lane)));
          continue;
        }
        if (!running.size && !appending && !admit) break;
        await wait(admit ? delay : undefined);
      }
    } finally {
      pauseRun = null;
      append = null;
      delete panel.dataset.parallel;
      await Promise.allSettled([...running.values()]);
    }
    if (failure) throw failure;
  }

  async function execute(mode, id = null) {
    if (busy) return;
    busy = true;
    stopping = false;
    limited = false;
    let entered = false, notice = '';
    try {
      await navigator.locks.request(key, {ifAvailable: true}, async lock => {
        if (!lock) throw new Error('Список открыт в другой вкладке. Продолжите поиск там.');
        if (JSON.stringify(read()) !== JSON.stringify(saved)) throw new Error(changed);
        render();
        if (!saved) {
          if (!input.value.trim()) throw new Error('Введите номера дел.');
          await refresh(input.value);
          input.value = '';
          return;
        }
        const checkOnly = !items.length || !!saved.transferring;
        const returnToHeld = mode === 'start' && !checkOnly && !nextRow() && saved.deferred?.length;
        let unreadable = false;
        try { await refresh(); }
        catch (error) {
          if (mode !== 'clear' || (error.status !== 422 && !saved.damaged)) throw error;
          unreadable = true;
        }
        if (mode === 'clear' && (unreadable || !items.every(item => item.task_url))) {
          const warning = unreadable || saved.transferring
            ? 'Квитанции не проверены. Убрать список из браузера? Перед повтором проверьте поступления из КАД.'
            : 'Убрать список из браузера? Принятые документы останутся в журнале.';
          if (!window.confirm(warning)) return;
        }
        await bridge.enter(mode);
        entered = true;
        const reserved = await bridge.reconcile(items, mode) || [];
        if (mode === 'start' && Object.keys(transfers()).some(id => !items.some(row => row.requestId === id)))
          throw new Error('Проверьте незавершённую передачу PDF в журнале.');
        if (mode === 'restore') return;
        if (mode === 'defer') {
          if (saved.transferring || nextRow()?.requestId !== id) throw new Error(changed);
          write({...saved, deferred: [...(saved.deferred || []), id]});
          return;
        }
        if (mode === 'clear') {
          errors.clear();
          write(null);
          items = [];
          message('');
          return;
        }
        if (checkOnly) {
          if (saved.transferring) {
            const count = Object.keys(transfers()).length;
            if (!window.confirm(`Без подтверждения приёма PDF — ${count}. Продолжить с теми же ключами? При утрате PDF помощник заново найдёт дело в КАД.`)) return;
          } else return;
        }
        // A late receipt can finish the last active row during refresh.
        // Never reinterpret Continue as permission to release held cases.
        if (returnToHeld) write({...saved, deferred: [], manual: true});
        await processRows(reserved);
      });
    } catch (error) {
      notice = error instanceof TypeError || error.name === 'TimeoutError'
        ? 'Связь с сервисом прервалась. Проверьте подключение и продолжите список.' : error.message;
    } finally {
      if (entered) bridge.leave();
      busy = false;
      render();
      if (notice) message(notice);
    }
  }
  if (!navigator.locks) return;
  panel.addEventListener('kad-append', () => append?.());
  panel.dataset.datedQueue = '1';
  panel.hidden = false;
  start.addEventListener('click', () => execute('start'));
  clear.addEventListener('click', () => execute('clear'));
  pause.addEventListener('click', () => {
    pauseRun?.();
    pause.disabled = true;
    message('Новые поиски приостановлены. Завершаем начатые передачи PDF.');
  });
  function restore() {
    if (busy) return;
    try {
      saved = read();
      items = [];
      message('');
      render();
      if (saved) {
        panel.open = true;
        execute('restore');
      }
    } catch (error) { message(error.message); start.disabled = true; }
  }
  window.addEventListener('storage', event => { if (!event.key || event.key === key) restore(); });
  restore();
};
