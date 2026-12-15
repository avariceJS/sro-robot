// Notify other Office tabs only after the server renders the new mode.
(() => {
  const selector = document.querySelector('#workspace-mode');
  if (!selector) return;
  const testing = selector.elements.mode.value === 'office';
  selector.addEventListener('submit', event => {
    if (testing && !window.confirm('Выключить TEST? Новые сохранения в СРОАрбитре будут настоящими. Тестовые записи останутся в отдельной базе.')) {
      event.preventDefault();
    }
  });
  const key = 'sro-office-workspace';
  const mode = testing ? 'test' : 'office';
  const check = () => {
    try {
      const current = localStorage.getItem(key);
      if (current && current !== mode) location.replace('/debtors/intake');
    } catch { /* Server-side isolation remains authoritative. */ }
  };
  window.addEventListener('storage', event => { if (event.key === key) check(); });
  window.addEventListener('pageshow', event => { if (event.persisted) check(); });
  try { localStorage.setItem(key, mode); } catch { /* Storage is optional. */ }
})();
