/* The office supplies reviewed fields on demand. They never enter a URL or storage. */
(() => {
  const office = new Set(['http://127.0.0.1:8000', 'http://localhost:8000']);
  if (!office.has(location.origin) || !/^\/(tasks|debtors|assignments)\/\d+$/.test(location.pathname)) return;
  const api = globalThis.browser || globalThis.chrome;
  const panel = document.querySelector('[data-sro-person-preview]');
  const reviewButtons = document.querySelectorAll('[data-sro-person-requires-helper]');
  const helperStatus = document.querySelector('[data-sro-person-helper-status]');
  if (reviewButtons.length) {
    api.runtime.sendMessage({type: 'person-preview-capabilities'}).then(result => {
      if (!result?.ok) return;
      reviewButtons.forEach(button => { button.disabled = false; });
      if (helperStatus) helperStatus.hidden = true;
    }).catch(() => {});
  }
  if (!panel) return;
  const endpoint = panel.dataset.sroPersonPreview;
  if (!/^\/(tasks|debtors|assignments)\/\d+\/sro-person-preview$/.test(endpoint)) return;
  const button = panel.querySelector('button');
  const status = panel.querySelector('[role=status]');
  let busy = false;

  async function open(method, afterLocalSave = false) {
    if (busy) return;
    busy = true;
    button.disabled = true;
    status.textContent = 'Готовим форму СРОАрбитра…';
    try {
      let response, body, blankRequest;
      const deadline = Date.now() + 150000;
      do {
        response = await fetch(endpoint, {method, credentials: 'same-origin', redirect: 'error',
          headers: blankRequest ? {'X-SRO-Blank-Request': blankRequest} : {},
          signal: AbortSignal.timeout(60000)});
        body = await response.json();
        if (response.status !== 202) break;
        if (!blankRequest && /^[a-f0-9]{32}$/.test(body.blank_request)) blankRequest = body.blank_request;
        method = 'GET';
        if (Date.now() >= deadline) throw new Error('Форма ещё готовится. Проверьте состояние задания.');
        await new Promise(resolve => setTimeout(resolve, 1250));
      } while (true);
      if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : 'Не удалось подготовить форму СРОАрбитра.');
      const result = await api.runtime.sendMessage({type: 'person-preview-open', form: body});
      if (!result?.ok) throw new Error(result?.error || 'Помощник Chrome не открыл форму.');
      status.textContent = 'Форма открыта в новой вкладке для просмотра.';
    } catch (error) {
      const notice = error.message || 'Не удалось открыть форму СРОАрбитра.';
      status.textContent = afterLocalSave ? 'Данные у нас сохранены. ' + notice : notice;
    } finally {
      if (new URL(location.href).searchParams.has('chrome_preview')) {
        const url = new URL(location.href);
        url.searchParams.delete('chrome_preview');
        history.replaceState(history.state, '', url.href);
      }
      button.disabled = false;
      busy = false;
    }
  }

  api.runtime.sendMessage({type: 'person-preview-capabilities'}).then(result => {
    if (!result?.ok) return;
    status.textContent = '';
    button.onclick = () => open('POST');
    button.disabled = false;
    if (panel.dataset.sroPersonAutostart === 'start') open('POST', true);
    if (panel.dataset.sroPersonAutostart === 'poll') open('GET');
  }).catch(() => {});
})();
