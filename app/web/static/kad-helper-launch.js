/* The installed service content script owns automatic acquisition. */
(() => {
  const form = document.querySelector('#kad-browser-search');
  if (!form) return;
  const local = ['http://127.0.0.1:8000', 'http://localhost:8000'].includes(window.location?.origin);
  const localHelp = 'Помощник не подключён к локальному адресу. Для этого стенда нужна локальная сборка помощника.';
  const button = form.querySelector('button[type="submit"]');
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
    document.querySelector('#kad-browser-status').textContent = local ? localHelp : 'Помощник не подключён или его версия несовместима. Установите версию помощника из официального магазина и обновите страницу.';
  }, true);
  form.addEventListener('submit', event => {
    event.preventDefault();
    document.querySelector('#kad-browser-status').textContent = local ? localHelp : 'Помощник не подключён. Откройте страницу настройки и установите его из официального магазина.';
  });
  window.setTimeout(() => {
    const status = document.querySelector('#kad-browser-status');
    if (form.dataset.kadBridge !== 'ready' && (!status.dataset.state || status.dataset.state === 'checking')) {
      status.textContent = local ? localHelp : 'Помощник не подключён. Настройте его для этого браузера, затем вернитесь к поиску.';
      status.dataset.state = 'unavailable';
    }
  }, 1500);
})();
