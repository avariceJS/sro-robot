// Notify other Office tabs only after the server renders the new mode.
(() => {
  const selector = document.querySelector('#workspace-mode');
  if (!selector) return;
  const switchButton = selector.elements.mode;
  const testing = switchButton.value === 'office';
  const confirmation = document.getElementById('workspace-mode-confirmation');
  let confirmed = false;
  selector.addEventListener('submit', event => {
    if (!testing || confirmed) return;
    if (typeof confirmation?.showModal === 'function') {
      event.preventDefault();
      if (!confirmation.open) confirmation.showModal();
      return;
    }
    if (!window.confirm('Выключить TEST? Новые сохранения в СРОАрбитре будут настоящими. Тестовые записи останутся в отдельной базе.')) event.preventDefault();
  });
  document.getElementById('workspace-mode-confirm')?.addEventListener('click', () => {
    if (!confirmation.open) return;
    confirmation.close();
    confirmed = true;
    try { selector.requestSubmit(switchButton); }
    finally { confirmed = false; }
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
