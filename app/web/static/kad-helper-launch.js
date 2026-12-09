/* The installed service content script owns automatic acquisition. */
(() => {
  const form = document.querySelector('#kad-browser-search');
  if (!form) return;
  const local = ['http://127.0.0.1:8000', 'http://localhost:8000'].includes(window.location?.origin);
  const localHelp = 'Помощник не подключён к локальному адресу. Для этого стенда нужна локальная сборка помощника.';
  const button = form.querySelector('button[type="submit"]');
  const status = document.querySelector('#kad-browser-status');
  const setup = document.querySelector('#kad-helper-setup');
  if (status && setup) {
    const showSetup = () => { setup.hidden = status.dataset.state === 'ready'; };
    showSetup();
    new MutationObserver(showSetup).observe(status, {attributes: true, attributeFilter: ['data-state']});
  }
  const recovery = document.querySelector('#kad-receipt-recovery');
  if (status && recovery) {
    const check = recovery.querySelector('button');
    const pendingReceiptKey = () => {
      try {
        const pending = JSON.parse(sessionStorage.getItem('sro-kad-pending-v1') || 'null');
        if (pending?.importStarted === true && (!pending.employee || pending.employee === form.dataset.kadEmployee) &&
            typeof pending.requestId === 'string' &&
            /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(pending.requestId)) {
          return pending.requestId.replace(/-/g, '').toLowerCase() + '0000000000000000';
        }
      } catch { /* a blocked or invalid browser store has no known receipt */ }
      return null;
    };
    const showRecovery = () => {
      const available = ['permission', 'unavailable'].includes(status.dataset.state) && pendingReceiptKey();
      if (available && recovery.hidden) status.textContent = 'Проверьте приём ранее отправленного PDF перед новой загрузкой.';
      recovery.hidden = !available;
    };
    showRecovery();
    new MutationObserver(showRecovery).observe(status, {attributes: true, attributeFilter: ['data-state']});
    window.addEventListener('pageshow', showRecovery);
    check.addEventListener('click', async () => {
      const key = pendingReceiptKey();
      if (!key || recovery.hidden || check.disabled) return;
      const wasFocused = document.activeElement === check;
      check.disabled = true;
      status.textContent = 'Проверяю приём PDF…';
      try {
        const response = await fetch(`/kad-helper/receipt/${key}`, {
          credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(10000),
        });
        if (pendingReceiptKey() !== key) return;
        if (response.status === 404) {
          status.textContent = 'Приём PDF пока не подтверждён. Проверьте его позже перед повторной загрузкой.';
          return;
        }
        if (!response.ok) throw new Error('receipt unavailable');
        const {task_url: path} = await response.json();
        if (typeof path !== 'string' || !/^\/tasks\/[1-9]\d*$/.test(path)) throw new Error('invalid receipt target');
        if (pendingReceiptKey() !== key) return;
        const target = new URL(path, location.origin);
        const registry = new URL(location.href).searchParams.get('registry');
        if (['persons', 'organizations', 'assignments'].includes(registry)) target.searchParams.set('registry', registry);
        // Keep the extension's binding available for its normal close-and-reconcile path.
        location.assign(target.pathname + target.search);
      } catch {
        if (pendingReceiptKey() === key) {
          status.textContent = 'Не удалось проверить приём PDF. Если вход истёк, войдите снова и повторите проверку.';
        }
      } finally {
        check.disabled = false;
        if (wasFocused && document.activeElement === document.body && !recovery.hidden) check.focus();
      }
    });
  }
  const date = form.elements.act_date;
  date?.addEventListener('input', () => date.setCustomValidity(''));
  date?.addEventListener('paste', event => {
    const text = event.clipboardData?.getData('text/plain').trim() || '';
    const parts = /^(\d{1,2})\.(\d{1,2})\.(\d{4})$/.exec(text);
    const iso = parts ? `${parts[3]}-${parts[2].padStart(2, '0')}-${parts[1].padStart(2, '0')}` : text;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(iso)) return;
    event.preventDefault();
    const previous = date.value;
    date.value = iso;
    if (date.value !== iso) {
      date.value = previous;
      date.setCustomValidity('Проверьте дату судебного акта.');
      date.reportValidity();
      return;
    }
    date.dispatchEvent(new Event('input', {bubbles: true}));
  });
  if (button && !(form.dataset.kadProtocol === '1' && form.dataset.kadBridge === 'ready')) button.disabled = true;
  // Run before legacy form listeners; no search starts without the current handshake.
  document.addEventListener('submit', event => {
    if (event.target !== form || form.dataset.kadProtocol === '1' && form.dataset.kadBridge === 'ready') return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (form.dataset.kadBridge === 'employee-changed') return;
    status.textContent = local ? localHelp : 'Помощник не подключён или его версия несовместима. Установите версию помощника из официального магазина и обновите страницу.';
  }, true);
  form.addEventListener('submit', event => {
    event.preventDefault();
    status.textContent = local ? localHelp : 'Помощник не подключён. Откройте страницу настройки и установите его из официального магазина.';
  });
  window.setTimeout(() => {
    if (form.dataset.kadBridge !== 'ready' && (!status.dataset.state || status.dataset.state === 'checking')) {
      status.textContent = local ? localHelp : 'Помощник не подключён. Настройте его для этого браузера, затем вернитесь к поиску.';
      status.dataset.state = 'unavailable';
    }
  }, 1500);
})();
