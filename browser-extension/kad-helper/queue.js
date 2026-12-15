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
  function nextRow() {
    return items.find(item => !item.task_url && !saved.deferred?.includes(item.requestId));
  }
  function render(active = null) {
    const accepted = items.filter(item => item.task_url).length;
    const complete = items.length > 0 && accepted === items.length;
    const next = nextRow();
    entry.hidden = !!saved;
    control('hint').hidden = !!saved;
    input.disabled = busy;
    clear.hidden = !saved || busy;
    clear.textContent = complete ? 'Новый список' : 'Убрать список';
    start.hidden = complete;
    start.disabled = busy;
    start.textContent = !saved ? 'Проверить список' : saved.transferring ? 'Проверить приём PDF'
      : !items.length ? 'Восстановить список' : !next ? 'Вернуться к отложенным'
      : accepted || saved.deferred?.length ? 'Продолжить поиск' : 'Начать поиск';
    pause.hidden = !active;
    pause.disabled = stopping;
    if (items.length) {
      const held = items.filter(item => !item.task_url && saved.deferred?.includes(item.requestId)).length;
      message('Принято PDF · ' + accepted + ' из ' + items.length + (held ? ' · Отложено ' + held : ''));
    }
    list.replaceChildren();
    for (const item of items) {
      const row = document.createElement('li');
      const number = document.createElement('span');
      number.textContent = item.caseNumber + (item.actDate ? ' | ' + item.actDate.split('-').reverse().join('.') : '');
      const result = document.createElement(item.task_url ? 'a' : 'span');
      if (item.task_url) {
        result.href = item.task_url + '?pipeline=1';
        result.textContent = 'Открыть задание';
        result.target = '_blank';
        result.rel = 'noopener';
      } else if (active === item) {
        row.setAttribute('aria-current', 'step');
        result.textContent = stopping ? 'Завершаем поиск' : 'Поиск в КАД';
      } else {
        result.textContent = saved.transferring === item.requestId ? 'Приём не подтверждён'
          : saved.deferred?.includes(item.requestId) ? 'Отложено' : 'В очереди';
        if (!busy && !saved.transferring && item === next && items.length - accepted > 1) {
          const defer = document.createElement('button');
          defer.textContent = 'Отложить';
          defer.type = 'button';
          defer.setAttribute('aria-label', 'Отложить дело ' + item.caseNumber);
          defer.addEventListener('click', () => execute('defer', item.requestId));
          result.replaceChildren(defer);
        }
      }
      row.append(number, result);
      list.append(row);
      if (active === item) list.scrollTop = row.offsetTop - list.offsetTop;
    }
  }
  async function refresh(raw = '') {
    if (saved?.damaged) throw new Error('Список повреждён. Уберите его и проверьте журнал КАД.');
    const body = new URLSearchParams({employee, dated_queue: '1', ...(saved ? {token: saved.token} : {dockets: raw})});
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
    if (!data.token || (saved && data.token !== saved.token) || !data.items?.length ||
        data.items.some(row => row.task_url && !/^\/tasks\/\d+$/.test(row.task_url))) {
      throw new Error('Не удалось сверить список дел.');
    }
    if (!saved) write({token: data.token});
    items = data.items;
    if (saved.transferring && items.some(row => row.requestId === saved.transferring && row.task_url)) {
      const {transferring, fingerprint, ...rest} = saved;
      write(rest);
    }
  }
  async function execute(mode, id = null) {
    if (busy) return;
    busy = true;
    stopping = false;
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
        await bridge.reconcile(items, mode);
        if (mode === 'restore') return;
        if (mode === 'defer') {
          if (saved.transferring || nextRow()?.requestId !== id) throw new Error(changed);
          write({...saved, deferred: [...(saved.deferred || []), id]});
          return;
        }
        if (mode === 'clear') {
          write(null);
          items = [];
          message('');
          return;
        }
        if (checkOnly) {
          if (saved.transferring) {
            if (!window.confirm('Квитанции пока нет. Продолжить приём с тем же ключом? При утрате PDF помощник заново найдёт дело в КАД.')) return;
          } else return;
        }
        if (!nextRow() && saved.deferred?.length) write({...saved, deferred: [], manual: true});
        while (!stopping) {
          const row = nextRow();
          if (!row) break;
          if (saved.transferring && saved.transferring !== row.requestId) {
            throw new Error('Сначала проверьте незавершённый приём PDF.');
          }
          render(row);
          const url = await bridge.run(row, fingerprint => {
            if (saved.transferring && fingerprint !== saved.fingerprint) {
              throw new Error('Для повтора нужен тот же PDF. Сверьте документ в журнале КАД.');
            }
            // Only a new marker can be released on a definitive rejection.
            // A replay must keep the original fingerprint until its receipt.
            if (saved.transferring) return;
            const previous = saved;
            write({...saved, transferring: row.requestId, fingerprint});
            return () => write(previous);
          }, !saved.manual && !saved.transferring && items.length > 1);
          await refresh();
          const receipt = items.find(item => item.requestId === row.requestId)?.task_url;
          if (url?.deferred === true && !receipt && !saved.transferring && nextRow()?.requestId === row.requestId) {
            write({...saved, deferred: [...(saved.deferred || []), row.requestId]});
          } else if (!receipt || !url || url !== receipt) {
            notice = saved.transferring ? 'Приём не подтверждён. Проверьте квитанцию перед продолжением.'
              : 'Поиск приостановлен. Проверьте результат текущего дела.';
            break;
          }
          if (nextRow() && !stopping) {
            await new Promise(resolve => setTimeout(resolve, 1500));
          }
        }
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
  panel.dataset.datedQueue = '1';
  panel.hidden = false;
  start.addEventListener('click', () => execute('start'));
  clear.addEventListener('click', () => execute('clear'));
  pause.addEventListener('click', () => {
    stopping = true;
    pause.disabled = true;
    message('Остановимся после текущего дела.');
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
