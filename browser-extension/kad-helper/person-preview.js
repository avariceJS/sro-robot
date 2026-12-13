/* Load the official form in one inactive Chrome tab, then expose a read-only preview. */
(() => {
  const api = globalThis.chrome;
  const office = new Set(['http://127.0.0.1:8000', 'http://localhost:8000']);
  const vendor = 'https://sroarbitr.sro-service.ru';
  const fields = {
    last_name: '#ctl00_pContent_TabContainer1_TabPanel1_txt_pn_name_last',
    first_name: '#ctl00_pContent_TabContainer1_TabPanel1_txt_pn_name_first',
    middle_name: '#ctl00_pContent_TabContainer1_TabPanel1_txt_pn_name_mid',
    inn: '#ctl00_pContent_TabContainer1_TabPanel1_txt_id_inn',
    comment: '#ctl00_pContent_TabContainer1_TabPanel1_txt_pn_comment',
    sex_select: '#ctl00_pContent_TabContainer1_TabPanel1_dd_pn_sex',
    status_select: '#ctl00_pContent_TabContainer1_TabPanel1_dd_dic_id',
  };

  function renderPreview(target, values, selectors, blank, address) {
    if (location.href !== target || !document.body?.textContent.includes('Вы вошли как')) return 'waiting';
    const nodes = Object.fromEntries(Object.entries(selectors).map(([key, selector]) => [key, document.querySelector(selector)]));
    if (Object.values(nodes).some(node => !node)) return 'waiting';
    const form = nodes.last_name.closest('form');
    if (!form || Object.values(nodes).some(node => node.closest('form') !== form)) return 'invalid';
    if (blank) {
      if (!['', 'фамилия не указана', '* фамилия не указана'].includes(nodes.last_name.value.trim().toLowerCase())
          || ['first_name', 'middle_name', 'inn', 'comment'].some(key => nodes[key].value.trim())) return 'mismatch';
    } else {
      const sameName = ['last_name', 'first_name', 'middle_name'].every(key =>
        nodes[key].value.trim().toLowerCase() === values[key].trim().toLowerCase());
      if (!sameName || !values.inn || nodes.inn.value.trim() !== values.inn) return 'mismatch';
    }

    // Detach from WebForms before writing any display value. The original form
    // and its event handlers never receive the preview content.
    const preview = document.createElement('div');
    preview.id = form.id;
    preview.className = form.className;
    for (const child of form.children) preview.append(child.cloneNode(true));
    preview.querySelectorAll('script, iframe, object, embed, input[type=hidden], #ctl00_pContent_BtnItemPersonOk')
      .forEach(node => node.remove());
    preview.querySelectorAll('*').forEach(node => {
      for (const name of node.getAttributeNames()) if (name.startsWith('on')) node.removeAttribute(name);
      if (node instanceof HTMLAnchorElement) node.removeAttribute('href');
      if (node instanceof HTMLInputElement || node instanceof HTMLTextAreaElement) {
        node.readOnly = true;
        if (node instanceof HTMLInputElement && !['text', 'search', 'number'].includes(node.type)) node.disabled = true;
      }
      if (node instanceof HTMLSelectElement || node instanceof HTMLButtonElement) node.disabled = true;
    });
    for (const [key, selector] of Object.entries(selectors)) {
      const node = preview.querySelector(selector);
      if (node instanceof HTMLSelectElement) {
        if (!values[key]) continue;
        const option = Array.from(node.options).find(item => item.textContent.trim().toLowerCase() === values[key].toLowerCase());
        if (!option) return 'mismatch';
        node.value = option.value;
      } else {
        node.value = values[key];
        if (node.value !== values[key]) return 'mismatch';
      }
    }
    // Surface the cloned Street input inline without opening the nested
    // editor. The public website's postal address is a different field.
    if (blank && address) {
      const contacts = preview.querySelector('#ctl00_pContent_TabContainer1_TabPanel5');
      const street = contacts?.querySelector('#ctl00_pContent_TabContainer1_TabPanel5_ctrl_contact1_TabContainer1_TabPanel1_txt_addr_street');
      if (!(street instanceof HTMLInputElement) || street.type !== 'text' || street.value) return 'address';
      const label = document.createElement('label');
      label.htmlFor = street.id;
      label.textContent = address.label;
      street.value = address.line;
      if (street.value !== address.line) return 'address';
      street.style.cssText = 'display:block;width:100%;box-sizing:border-box;margin-bottom:12px';
      contacts.prepend(label, street);
    }
    // The WebForms tab handlers were detached with the form. Switch only
    // the main person sections. Nested editors stay closed.
    const header = preview.querySelector('#ctl00_pContent_TabContainer1_header.ajax__tab_header');
    if (header) {
      const container = header.parentElement;
      const tabs = [];
      for (const tab of header.querySelectorAll('a.ajax__tab_tab[id^="__tab_ctl00_pContent_"]')) {
        const item = tab.closest('.ajax__tab');
        const id = tab.id.slice('__tab_'.length);
        const panel = container.querySelector('#' + CSS.escape(id));
        if (item?.parentElement !== header || item.id !== id + '_tab'
            || !panel?.matches('.ajax__tab_panel') || panel.closest('.ajax__tab_container') !== container
            || item.classList.contains('ajax__tab_disabled') || tab.getAttribute('aria-disabled') === 'true') continue;
        tabs.push({item, tab, panel});
      }
      if (!tabs.length) return 'invalid';
      header.setAttribute('role', 'tablist');
      function select(index) {
        tabs.forEach(({item, tab, panel}, i) => {
          const active = i === index;
          item.classList.toggle('ajax__tab_active', active);
          tab.setAttribute('aria-selected', String(active));
          tab.tabIndex = active ? 0 : -1;
          panel.style.display = active ? '' : 'none';
          panel.style.visibility = active ? 'visible' : 'hidden';
        });
      }
      tabs.forEach(({item, tab, panel}, index) => {
        tab.setAttribute('role', 'tab');
        tab.setAttribute('aria-controls', panel.id);
        panel.setAttribute('role', 'tabpanel');
        panel.setAttribute('aria-labelledby', tab.id);
        item.style.cursor = tab.style.cursor = 'pointer';
        item.style.userSelect = 'none';
        item.addEventListener('click', event => {
          event.preventDefault();
          select(index);
          tab.focus({preventScroll: true});
        });
        tab.addEventListener('keydown', event => {
          if (!['ArrowLeft', 'ArrowRight', 'Enter', ' '].includes(event.key)) return;
          event.preventDefault();
          const step = event.key === 'ArrowLeft' ? -1 : event.key === 'ArrowRight' ? 1 : 0;
          const next = (index + step + tabs.length) % tabs.length;
          select(next);
          tabs[next].tab.focus({preventScroll: true});
        });
      });
      select(Math.max(0, tabs.findIndex(({item}) => item.classList.contains('ajax__tab_active'))));
    }
    const note = document.createElement('p');
    note.textContent = 'Просмотр из СРО Робота. Можно переключать разделы. Изменение и сохранение отключены.';
    note.style.cssText = 'background:#fff8df;color:#402c00;padding:12px;margin:0;font:600 14px sans-serif';
    document.body.replaceChildren(note, preview);
    return 'ready';
  }

  const failures = {
    address: 'Не удалось найти пустое поле адреса в разделе «Контакты».',
    login: 'Войди в СРОАрбитр в этом профиле Chrome и снова открой форму из офиса.',
    mismatch: 'Открытая карточка СРО не совпала с проверенными реквизитами. Показ остановлен.',
    timeout: 'СРОАрбитр не открыл форму вовремя.',
  };

  async function open(message, sender) {
    const source = new URL(sender.url);
    const target = new URL(message.form?.url);
    const values = message.form?.fields;
    const address = message.form?.address ?? null;
    if (sender.id !== api.runtime.id || sender.frameId !== 0 || !Number.isInteger(sender.tab?.windowId)
        || !office.has(source.origin) || !/^\/(tasks|debtors|assignments)\/\d+$/.test(source.pathname)
        || target.origin !== vendor || target.pathname.toLowerCase() !== '/register/person_card.aspx'
        || target.username || target.password || target.hash || !/^\?id=[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(target.search)
        || typeof message.form.blank !== 'boolean'
        || (address !== null && (!message.form.blank
          || typeof address.line !== 'string' || !address.line.trim() || address.line.length > 2048
          || typeof address.label !== 'string' || !address.label.trim() || address.label.length > 64))
        || !values || Object.keys(values).length !== Object.keys(fields).length
        || Object.keys(fields).some(key => typeof values[key] !== 'string' || values[key].length > 512)) {
      throw new Error('invalid');
    }
    const tab = await api.tabs.create({windowId: sender.tab.windowId, active: false, url: 'about:blank'});
    const debuggee = {tabId: tab.id};
    const send = (method, params = {}) => api.debugger.sendCommand(debuggee, method, params);
    let attached = false;
    let visible = false;
    let networkLocked = false;
    let mainFrameId = null;
    function detached(source) {
      if (source.tabId !== tab.id) return;
      attached = false;
      cleanup();
      api.tabs.remove(tab.id).catch(() => {});
    }
    function cleanup() {
      api.debugger.onDetach.removeListener(detached);
      api.debugger.onEvent.removeListener(intercept);
    }
    function intercept(source, method, event) {
      if (source.tabId !== tab.id || method !== 'Fetch.requestPaused') return;
      const {url, method: verb} = event.request;
      let allowed = false;
      try {
        allowed = !networkLocked && ['GET', 'HEAD'].includes(verb) && new URL(url).origin === vendor;
        if (allowed && event.resourceType === 'Document' && url !== target.href) {
          allowed = false;
          if (event.frameId === mainFrameId) loginRedirect = true;
        }
      } catch {}
      send(allowed ? 'Fetch.continueRequest' : 'Fetch.failRequest', {
        requestId: event.requestId, ...(allowed ? {} : {errorReason: 'BlockedByClient'}),
      }).catch(() => api.tabs.remove(tab.id).catch(() => {}));
    }

    let loginRedirect = false;
    try {
      if (!api.debugger) throw new Error('invalid');
      await api.debugger.attach(debuggee, '1.3');
      attached = true;
      api.debugger.onDetach.addListener(detached);
      api.debugger.onEvent.addListener(intercept);
      await send('Network.enable');
      await send('Network.setBypassServiceWorker', {bypass: true});
      const {frameTree} = await send('Page.getFrameTree');
      mainFrameId = frameTree.frame.id;
      await send('Fetch.enable', {patterns: [{urlPattern: '*'}]});
      await api.tabs.update(tab.id, {url: target.href});
      const deadline = Date.now() + 45000;
      let reason = 'timeout';
      while (attached && Date.now() < deadline) {
        if (loginRedirect) {
          reason = 'login';
          break;
        }
        let response;
        try {
          const readiness = await send('Runtime.evaluate', {
            expression: `document.readyState === 'complete' && location.href === ${JSON.stringify(target.href)}`,
            returnByValue: true,
          });
          if (readiness.result?.value !== true) {
            await new Promise(resolve => setTimeout(resolve, 300));
            continue;
          }
          networkLocked = true;
          response = await send('Runtime.evaluate', {
            expression: `(${renderPreview.toString()})(${[target.href, values, fields, message.form.blank, address].map(x => JSON.stringify(x)).join(',')})`,
            returnByValue: true,
          });
        } catch { /* The document's execution context is changing during navigation. */ }
        if (response?.result?.value === 'ready') {
          await api.tabs.update(tab.id, {active: true});
          visible = true;
          return {ok: true};
        }
        if (response?.result?.value === 'address') throw new Error('address');
        if (['mismatch', 'invalid'].includes(response?.result?.value)) throw new Error('mismatch');
        if (response?.result?.value === 'waiting') throw new Error('login');
        await new Promise(resolve => setTimeout(resolve, 300));
      }
      throw new Error(reason);
    } finally {
      if (!visible) {
        cleanup();
        await api.tabs.remove(tab.id).catch(() => {});
      }
    }
  }

  globalThis.SroPersonPreview = async (message, sender) => {
    if (message.type === 'person-preview-capabilities') {
      try {
        const source = new URL(sender.url);
        return {ok: sender.id === api.runtime.id && sender.frameId === 0 && !!api.debugger
          && office.has(source.origin) && /^\/(tasks|debtors|assignments)\/\d+$/.test(source.pathname)};
      } catch {
        return {ok: false};
      }
    }
    try { return await open(message, sender); }
    catch (error) { return {error: failures[error.message] || 'Не удалось открыть безопасный просмотр в Chrome.'}; }
  };
})();
