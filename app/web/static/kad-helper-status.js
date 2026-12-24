(() => {
  const status = document.querySelector('#kad-browser-status');
  const install = document.querySelector('#kad-helper-install');
  if (!status || !install) return;

  const note = document.querySelector('.kad-background-note');
  const update = () => {
    install.hidden = status.dataset.state !== 'unavailable';
    // Older store versions use this exact message before any import begins.
    if (status.textContent === 'КАД вернул документ с неожиданным типом содержимого. Распознавание не запущено.' &&
        !document.querySelector('#kad-receipt-recovery:not([hidden])')) {
      status.textContent = 'Распознавание не запущено. Проверьте загрузки браузера. Если PDF нет, откройте выбранный акт в КАД и скачайте его. Загрузите PDF вручную.';
    }
    if (note) note.hidden = status.textContent.includes('Распознавание не запущено.');
  };
  update();
  new MutationObserver(update).observe(status, {attributes: true, attributeFilter: ['data-state'], childList: true});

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
