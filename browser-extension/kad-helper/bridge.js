/* Service bridge. PDF bytes live in memory until the service acknowledges receipt. */
(() => {
  const SERVICE_ORIGINS = Object.freeze(/* SRO_SERVICE_ORIGINS */['http://localhost:8000', 'http://127.0.0.1:8000']);
  const api = globalThis.browser || globalThis.chrome;
  function nativePdfPermissions() {
    if (typeof api.runtime?.getBrowserInfo === 'function') return ['webRequest', 'webRequestBlocking', 'webRequestFilterResponse'];
    const agent = globalThis.navigator?.userAgent || '';
    if (api.debugger?.attach || (/Chrome\/|Edg\//.test(agent) && !/Firefox\//.test(agent))) return ['debugger'];
    return null;
  }
  const P = globalThis.SroKadProtocol;
  const buffers = new Map();
  const controllers = new Map();
  const acquisitions = new Map();
  const MAX = 25 * 1024 * 1024;
  const lanes = [0, 1, 2];
  const serviceKey = (id, lane = 0) => lane ? `service:${id}:${lane}` : `service:${id}`;
  const kadKey = id => `kad:${id}`;
  function serviceURL(raw, messageType) {
    const url = new URL(raw);
    const intakeAnchor = url.pathname === '/debtors/intake' && url.hash === '#kad-search';
    if (!SERVICE_ORIGINS.includes(url.origin) || url.username || url.password ||
        (!['/', '/debtors/intake'].includes(url.pathname) &&
         !(url.pathname === '/kad-helper' && messageType === 'bridge-capabilities')) ||
        (url.hash && !intakeAnchor)) throw new Error('invalid_service');
    return url.origin;
  }
  async function get(key) { return (await api.storage.session.get(key))[key]; }
  async function cleanup(serviceTab, binding, {keepTab = false, taskUrl, cooldown = false} = {}) {
    const id = binding.tabId;
    controllers.get(id)?.abort();
    const active = acquisitions.get(id);
    const job = await globalThis.SroKadWithLock(id, async () => {
      // Selection may have committed while the Office tab was closing.
      const current = await get(kadKey(id));
      if (cooldown && (binding.importStarted || binding.terminalReason || current?.requestId !== binding.requestId ||
          current.phase !== 'stopped' || current.flowControl !== 'cooldown' || !current.pause))
        throw new Error('invalid_transition');
      buffers.delete(id);
      controllers.delete(id);
      acquisitions.delete(id);
      await api.storage.session.remove([serviceKey(serviceTab, binding.lane), kadKey(id)]);
      return current;
    });
    if (keepTab || active?.keepTab || job?.keepTab || job?.requestId !== binding.requestId) return;
    const selected = job.selectedUrl || active?.selectedUrl;
    if (selected || binding.importStarted) {
      // A PDF in Chrome is not a receipt. A failure, lost reply or closed
      // Office tab must leave this document available for manual recovery.
      if (!binding.importStarted || job.phase !== 'ready' || !selected ||
          typeof taskUrl !== 'string' || !/^\/tasks\/[1-9]\d*$/.test(taskUrl)) return;
    }
    const tab = await api.tabs.get(id).catch(() => null);
    if (!tab || tab.pendingUrl || !tab.url) return;
    if (selected) {
      if (tab.status !== 'complete' || !globalThis.SroKadNativePdf.ownsDocument(tab.url, selected)) return;
    } else if (job.directUrl) {
      if (tab.url !== api.runtime.getURL('opening.html') && tab.url !== job.directUrl) return;
    } else if (tab.url !== api.runtime.getURL('opening.html') && tab.url !== job.cardUrl &&
               tab.url !== 'https://kad.arbitr.ru/' && tab.url !== P.launchURL(job.caseNumber, job.requestId, job.actDate)) return;
    await api.tabs.remove(id).catch(() => {});
  }
  async function showOpeningPage(tabId) {
    // Let the local document commit before starting a potentially slow navigation.
    // Never issue a second navigation when the employee has left this page.
    const opening = api.runtime.getURL('opening.html');
    // Background tabs can take longer than two seconds to commit under load.
    // Wait for this exact local page, without launching another tab or request.
    for (let attempt = 0; attempt < 120; attempt++) {
      const tab = await api.tabs.get(tabId);
      if (tab.pendingUrl && tab.pendingUrl !== opening) throw new Error('invalid_binding');
      if (tab.url === opening && tab.status === 'complete') return;
      if (!tab.url && tab.status === 'complete') {
        const ack = await api.runtime.sendMessage({type: 'opening-check', tabId}).catch(() => null);
        if (ack?.tabId === tabId) return;
      }
      if (tab.url && tab.url !== opening && tab.url !== 'about:blank') throw new Error('invalid_binding');
      await new Promise(resolve => setTimeout(resolve, 50));
    }
    throw new Error('opening_timeout');
  }
  async function receive(message, sender) {
    const origin = serviceURL(sender.url, message.type);
    const lane = message.lane ?? 0;
    if (!lanes.includes(lane)) throw new Error('invalid_binding');
    const key = serviceKey(sender.tab.id, lane);
    let binding = await get(key);
    if (message.type === 'bridge-capabilities') {
      const required = nativePdfPermissions();
      const pdfPermissionReady = !!required && await api.permissions.contains({permissions: required});
      return {
        protocol: 1, parallelQueue: lanes.length,
        version: api.runtime.getManifest().version,
        capabilities: ['https-origin', 'explicit-document-choice', 'receipt-reconciliation'],
        pdfPermissionReady,
        pdfPermissionMode: required?.includes('debugger') ? 'browser-required' : 'user-enable',
      };
    }
    if (binding && binding.origin !== origin) throw new Error('invalid_binding');
    if (binding?.employee && binding.employee !== message.employee) throw new Error('service_employee_changed');
    if (message.type === 'bridge-resume') return binding ? {requestId: binding.requestId, importStarted: !!binding.importStarted} : {requestId: null};
    if (message.type === 'bridge-start') {
      if (binding) throw new Error('service_busy');
      const pause = await globalThis.SroKadSearchPause?.();
      if (pause) return {phase: 'cooldown', ...pause};
      const pdfPermissions = nativePdfPermissions();
      if (!pdfPermissions) throw new Error('native_pdf_unavailable');
      if (!await api.permissions.contains({permissions: pdfPermissions})) throw new Error('native_pdf_permission');
      const requestId = P.requestId(message.requestId);
      for (const other of lanes) {
        if (other === lane) continue;
        const sibling = await get(serviceKey(sender.tab.id, other));
        if (sibling && (sibling.requestId === requestId || sibling.origin !== origin ||
            sibling.employee !== message.employee)) throw new Error('invalid_binding');
      }
      const caseNumber = P.normalizeCase(message.caseNumber);
      const actDate = P.actDate(message.actDate);
      const verifyPrintedDate = message.verifyPrintedDate === true;
      if (verifyPrintedDate && !actDate) throw new Error('invalid_act_date');
      const employee = message.employee;
      if (employee !== undefined && (typeof employee !== 'string' || !/^[1-9]\d{0,18}$/.test(employee))) throw new Error('invalid_service');
      // Do not open a KAD tab while another lane owns the next navigation.
      const directUrl = message.directCard === true ? P.numberURL(caseNumber) : null;
      const claim = directUrl && await globalThis.SroKadSearchPause(true);
      if (claim?.waitMs) return {phase: 'pacing', waitMs: claim.waitMs};
      if (claim?.retryAt) return {phase: 'cooldown', ...claim};
      const tab = await api.tabs.create({url: api.runtime.getURL('opening.html'), active: false, windowId: sender.tab.windowId});
      binding = {requestId, ...(lane ? {lane} : {}), tabId: tab.id, origin, ...(employee ? {employee} : {})};
      const job = {requestId, caseNumber, actDate, phase: directUrl ? 'card' : 'prepared', startedAt: Date.now(),
                   ...(directUrl ? {directUrl, searchClaimedAt: claim.claimedAt} : {}),
                   ...(message.inspectSingle === true && employee && !actDate ? {inspectSingle: true} : {}),
                   ...(verifyPrintedDate ? {verifyPrintedDate} : {}),
                   bridge: {serviceTab: sender.tab.id, origin, ...(lane ? {lane} : {})}};
      let confirmed = false;
      try {
        await api.storage.session.set({[key]: binding, [kadKey(tab.id)]: job});
        await showOpeningPage(tab.id);
        confirmed = true;
        await api.tabs.update(tab.id, {url: directUrl || P.launchURL(caseNumber, requestId, actDate)});
      } catch (error) {
        await cleanup(sender.tab.id, binding, {keepTab: !confirmed});
        throw error;
      }
      return {phase: job.phase === 'card' ? 'card' : 'searching'};
    }
    if (!binding || binding.origin !== origin || binding.requestId !== message.requestId) throw new Error('invalid_binding');
    const job = await get(kadKey(binding.tabId));
    if (message.type === 'bridge-importing') {
      if (binding.terminalReason) throw new Error('run_stopped');
      if (controllers.get(binding.tabId)?.signal.aborted) throw new Error('aborted');
      if (job?.phase !== 'ready') throw new Error('pdf_not_ready');
      try { await api.tabs.get(binding.tabId); }
      catch {
        binding = {...binding, terminalReason: 'Вкладка КАД закрыта. Передача документа не выполнена; запустите новый поиск.'};
        await api.storage.session.set({[key]: binding});
        throw new Error('run_stopped');
      }
      // Synchronous admission point: cancellation is no longer promised after this.
      const active = acquisitions.get(binding.tabId);
      if (active) active.importStarted = true;
      await api.storage.session.set({[key]: {...binding, importStarted: true}});
      return {ok: true};
    }
    if (message.type === 'bridge-finish') {
      // The service has an acknowledged task, or explicitly stopped after error.
      await cleanup(sender.tab.id, binding, {taskUrl: message.taskUrl, cooldown: message.cooldown === true});
      return {ok: true};
    }
    if (message.type === 'bridge-expand') {
      if (binding.terminalReason || job?.phase !== 'documents' || !job.moreInstances || job.selectedUrl)
        throw new Error('invalid_selection');
      const response = await api.tabs.sendMessage(binding.tabId, {
        type: 'service-expand', requestId: job.requestId,
      }, {frameId: 0});
      if (!response?.ok) throw new Error('invalid_selection');
      return {phase: 'card'};
    }
    if (message.type === 'bridge-select') {
      if (binding.terminalReason || job?.phase !== 'documents' || job.selectedUrl || P.inspectSingle(job) || job.candidateInventoryComplete !== false) throw new Error('invalid_selection');
      const selection = P.documentSelection(job.candidates || [], job.actDate, message.url, false, job.verifyPrintedDate);
      if (selection.error) throw new Error(selection.error);
      const response = await api.tabs.sendMessage(binding.tabId, {
        type: 'service-select', requestId: job.requestId, url: selection.candidate.url,
      }, {frameId: 0}).catch(() => null);
      if (!response) {
        // Navigation can close the reply channel after the click. Never
        // replay selection. Require an actual acquisition of this same act.
        const active = acquisitions.get(binding.tabId);
        if (active?.requestId === job.requestId && active.selectedUrl === selection.candidate.url)
          return {phase: 'acquiring'};
        throw new Error('invalid_selection');
      }
      if (!response?.ok) throw new Error(response?.error || 'invalid_selection');
      return {phase: 'acquiring'};
    }
    if (message.type !== 'bridge-status') throw new Error('invalid_bridge_message');
    if (binding.terminalReason) return {phase: 'stopped', reason: binding.terminalReason};
    if (!job || Date.now() - (job.readyAt ?? job.selectedAt ?? job.startedAt) > 5 * 60 * 1000) return {phase: 'stopped', reason: 'Запуск прерван или истёк. Повтор автоматически не выполнялся.'};
    if (job.phase === 'ready') {
      if (controllers.get(binding.tabId)?.signal.aborted) return {phase: 'stopped', reason: 'Передача PDF отменена сотрудником.'};
      const body = buffers.get(binding.tabId);
      if (!body) return {phase: 'stopped', reason: 'Браузер перезапустился до передачи документа. Запустите новый поиск.'};
      return {phase: 'ready', body, source: {requestId: job.requestId, caseNumber: job.caseNumber,
        cardUrl: job.cardUrl, candidates: job.candidates, selectedUrl: job.selectedUrl,
        selectionReason: job.selectionReason, candidateInventoryComplete: false,
        ...(job.actDate ? {actDate: job.actDate} : {})}};
    }
    const status = {phase: (job.selectedUrl || P.inspectSingle(job)) && job.phase === 'documents' ? 'acquiring' : job.phase, reason: job.reason};
    if (job.pdfFailed) {
      status.pdfFailed = true;
      const selected = job.candidates?.find(candidate => candidate.url === job.selectedUrl);
      if (selected && !binding.importStarted && job.flowControl !== 'stop') {
        status.recovery = {cardUrl: job.cardUrl, selectedUrl: selected.url, label: selected.label,
          actDate: job.actDate || selected.actDate || null};
      }
    }
    if (job.flowControl) status.flowControl = job.flowControl;
    if (job.flowControl === 'cooldown' && job.phase === 'stopped' && !binding.importStarted)
      Object.assign(status, job.pause);
    const active = acquisitions.get(binding.tabId);
    const loading = job.phase === 'searching' || (job.directUrl && job.phase === 'card');
    if (!status.flowControl && (job.gatewayResume || active?.retry ||
        (loading && job.searchClaimedAt && Date.now() - job.searchClaimedAt >= 15000)))
      status.flowControl = 'slow';
    if (status.phase === 'acquiring' && active?.requestId === job.requestId) {
      if (active.pacing) status.notice = 'Жду очереди загрузки PDF…';
      else if (active.retry) status.notice = 'КАД временно недоступен. Жду выдачу выбранного PDF…';
    }
    if (status.phase === 'documents')
      Object.assign(status, {caseNumber: job.caseNumber, requestedDate: job.actDate || null,
        ...(job.verifyPrintedDate ? {verifyPrintedDate: true} : {}),
        ...(job.moreInstances ? {moreInstances: true} : {}),
        candidateInventoryComplete: false,
        candidates: job.candidates.map(({url, label, actDate}) => ({url, label, ...(actDate ? {actDate} : {})}))});
    if (job.phase === 'prepared' && Date.now() - job.startedAt >= 8000)
      status.notice = 'КАД загружается дольше обычного. Номер дела ещё не отправлен.';
    if (job.phase === 'searching' && !job.searchClaimedAt && Date.now() - job.startedAt >= 8000)
      status.notice = 'Жду форму поиска КАД. Номер дела ещё не отправлен.';
    if (job.phase === 'searching' && !job.searchClaimedAt && job.pacing) {
      status.notice = 'Жду очереди отправки в КАД…';
      status.pacing = true;
    }
    if (job.phase === 'searching' && job.searchClaimedAt)
      status.notice = Date.now() - job.searchClaimedAt >= 15000
        ? 'КАД отвечает дольше обычного. Жду результат первого запроса…'
        : 'Ожидаю ответ КАД по номеру дела…';
    if (job.gatewayResume && (job.phase === 'searching' || job.phase === 'card'))
      status.notice = 'КАД временно недоступен. Обновляю страницу…';
    return status;
  }
  const PDF_RETRY_DELAYS = [2000, 6000];
  async function captureSelected(job, tabId, active, signal) {
    let failure;
    async function canNavigate() {
      const proof = await api.tabs.sendMessage(tabId, {
        type: 'pdf-retry-check', url: failure.gatewayUrl, status: failure.httpStatus,
      }, {frameId: 0});
      if (!proof?.retry || signal.aborted) return false;
      const owner = await api.tabs.get(job.bridge.serviceTab);
      const binding = await get(serviceKey(job.bridge.serviceTab, job.bridge.lane));
      const tab = await api.tabs.get(tabId);
      return !signal.aborted && serviceURL(owner.url) === job.bridge.origin &&
        binding?.tabId === tabId && binding.requestId === job.requestId &&
        !binding.importStarted && !binding.terminalReason &&
        tab.status === 'complete' && !tab.pendingUrl && tab.url === failure.gatewayUrl;
    }
    for (let attempt = 0; ; attempt++) {
      try {
        // Wait before attaching to a tab. No KAD request is made while waiting.
        while (true) {
          if (signal.aborted) throw new Error('acquisition_cancelled');
          const slot = await globalThis.SroKadSearchPause('pdf');
          if (slot.retryAt) throw new Error('search-limit');
          if (!slot.waitMs) break;
          active.pacing = true;
          await new Promise(resolve => setTimeout(resolve, slot.waitMs));
        }
        if (active.pacing && !failure) {
          const proof = await api.tabs.sendMessage(tabId, {
            type: 'pdf-current', requestId: job.requestId, url: job.selectedUrl,
          }, {frameId: 0}).catch(() => null);
          if (!proof?.ok) throw new Error(['challenge', 'rate-limited', 'search-limit'].includes(proof?.code)
            ? proof.code : 'document_changed');
        }
        active.pacing = false;
        const office = await api.tabs.get(job.bridge.serviceTab);
        if (signal.aborted || serviceURL(office.url) !== job.bridge.origin) throw new Error('service_left');
        return await globalThis.SroKadNativePdf.capture({tabId, url: job.selectedUrl, signal,
          ...(failure ? {canNavigate} : {})});
      } catch (error) {
        if (error.message === 'pdf_retry_cancelled') {
          active.keepTab = true;
          throw failure || new Error('acquisition_cancelled');
        }
        if (error.message !== 'pdf_http' || !error.gatewayUrl || attempt >= PDF_RETRY_DELAYS.length) throw error;
        active.retry = true;
        failure = error;
        await new Promise(resolve => setTimeout(resolve, PDF_RETRY_DELAYS[attempt]));
        if (signal.aborted) throw new Error('acquisition_cancelled');
        // Check before attaching and again immediately before navigating.
        if (!await canNavigate().catch(() => false)) {
          active.keepTab = true;
          throw error;
        }
        // Start from the chosen public link only. Never replay a form, rerun
        // Find or retry an import. The browser handles any new KAD handoff.
      }
    }
  }
  async function acquire(job, tabId) {
    const inspect = P.inspectSingle(job);
    const selection = P.documentSelection(job.candidates || [], job.actDate, job.selectedUrl, inspect, job.verifyPrintedDate);
    if (!job.bridge || job.candidateInventoryComplete !== false || job.phase !== 'documents' || selection.error ||
        job.selectionReason !== (inspect ? 'office_pdf_inspection' : selection.reason))
      throw new Error('invalid_acquisition');
    const controller = new AbortController();
    controllers.set(tabId, controller);
    const active = {requestId: job.requestId, pageUrl: job.directUrl || job.cardUrl, selectedUrl: job.selectedUrl};
    acquisitions.set(tabId, active);
    const bytes = await captureSelected(job, tabId, active, controller.signal);
    if (bytes.length > MAX) throw new Error('pdf_too_large');
    if (new TextDecoder().decode(bytes.slice(0, 5)) !== '%PDF-') throw new Error('not_pdf');
    let binary = '';
    for (let at = 0; at < bytes.length; at += 32768) binary += String.fromCharCode(...bytes.subarray(at, at + 32768));
    const binding = await get(serviceKey(job.bridge.serviceTab, job.bridge.lane));
    if (controller.signal.aborted || !binding || binding.tabId !== tabId || binding.requestId !== job.requestId) throw new Error('acquisition_cancelled');
    buffers.set(tabId, btoa(binary));
    // Keep cancellation identity through ready/receipt, including the async state write.
    return {...job, phase: 'ready', readyAt: Date.now()};
  }
  api.tabs.onRemoved.addListener(async id => {
    controllers.get(id)?.abort();
    buffers.delete(id);
    controllers.delete(id);
    acquisitions.delete(id);
    const all = await api.storage.session.get(null);
    const owner = Object.entries(all).find(([storedKey, value]) =>
      storedKey.startsWith('service:') && value?.tabId === id);
    if (owner) {
      const [storedKey, binding] = owner;
      const serviceTab = Number(storedKey.split(':')[1]);
      await globalThis.SroKadWithLock(serviceTab, async () => {
        const current = await get(storedKey);
        if (current?.tabId !== id || current.requestId !== binding.requestId) return;
        await api.storage.session.set({[storedKey]: {
          ...current,
          terminalReason: 'Вкладка КАД закрыта. Передача документа не выполнена; запустите новый поиск.',
        }});
        await api.storage.session.remove(kadKey(id));
      });
      return;
    }
    for (const lane of lanes) {
      const binding = await get(serviceKey(id, lane));
      if (binding) await cleanup(id, binding);
    }
  });
  function cancel(tabId, requestId, url) {
    const active = acquisitions.get(tabId);
    try {
      if (active && !active.importStarted && active.requestId === requestId && P.kadURL(url).href === active.pageUrl)
        controllers.get(tabId)?.abort();
    } catch {} // An unrelated page/run cannot cancel the owned capture.
  }
  function importStarted(tabId, requestId) {
    const active = acquisitions.get(tabId);
    return !!active && active.requestId === requestId && !!active.importStarted;
  }
  globalThis.SroKadBridge = {receive, acquire, cancel, importStarted};
})();
