(() => {
  const status = document.querySelector('#kad-browser-status');
  const install = document.querySelector('#kad-helper-install');
  if (!status || !install) return;

  const showInstall = () => { install.hidden = status.dataset.state !== 'unavailable'; };
  showInstall();
  new MutationObserver(showInstall).observe(status, {attributes: true, attributeFilter: ['data-state']});

  if (!install.querySelector('[data-kad-store-link]')) return;
  let openedStore = false;
  let edited = false;
  for (const event of ['input', 'change', 'paste', 'drop', 'submit']) {
    document.addEventListener(event, () => { edited = true; }, {capture: true, once: true});
  }
  install.addEventListener('click', event => {
    if (event.target instanceof Element && event.target.closest('[data-kad-store-link]')) openedStore = true;
  });
  document.addEventListener('visibilitychange', () => {
    if (!openedStore || document.visibilityState !== 'visible') return;
    openedStore = false;
    if (status.dataset.state !== 'unavailable' || document.querySelector('#kad-receipt-recovery:not([hidden])')) return;
    if (edited) {
      status.textContent = 'После установки обновите страницу, чтобы включить поиск.';
    } else {
      location.reload();
    }
  });
})();
