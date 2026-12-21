if (typeof importScripts === 'function') {
  importScripts('protocol.js', 'native-pdf.js', 'bridge.js');
  /* LOCAL_PERSON_BEGIN */
  importScripts('person-preview.js');
  /* LOCAL_PERSON_END */
}
const P = globalThis.SroKadProtocol;
const extensionApi = globalThis.browser || globalThis.chrome;
const TTL = 30 * 60 * 1000;
const GATEWAY_RELOAD_LIMIT = 2;
const GATEWAY_RELOAD_DELAYS_MS = [2000, 6000];
const locks = new Map();
const keyFor = tabId => `kad:${tabId}`;
function withLock(id, action) {
  const pending = (locks.get(id) || Promise.resolve()).catch(() => {}).then(action);
  locks.set(id, pending);
  pending.finally(() => { if (locks.get(id) === pending) locks.delete(id); }).catch(() => {});
  return pending;
}
globalThis.SroKadWithLock = withLock;
// Only an owned, browser-confirmed 429 may authorize a retry.
// Retain a deadline across worker restarts, never the request or response body.
const searchGate = 'kadSearchBackoff';
const gateStore = extensionApi.storage.local || extensionApi.storage.session;
const searchPace = 'kadSearchPace';
async function gate() {
  return (await gateStore.get(searchGate))[searchGate] || {};
}
globalThis.SroKadSearchPause = (claim = false) => withLock(searchGate, async () => {
  const {until, persistent, probeUntil = 0} = await gate();
  const now = Date.now();
  if (until && Math.max(until, probeUntil) > now) return {retryAt: Math.max(until, probeUntil), persistent};
  if (!claim) return null;
  // A PDF must never become the probe following a refused lookup.
  if (claim === 'pdf' && until && now < until + 600000) return {retryAt: until, persistent: true};
  // Card loads, Find and PDF navigations share the same gate.
  // Without an observed success retain the longer interval.
  const pace = (await extensionApi.storage.session.get(searchPace))[searchPace] || {};
  if (pace.nextAt > now) return {waitMs: Math.min(1000, pace.nextAt - now)};
  const interval = claim === 'pdf' && !(pace.slowUntil > now) ? 5000 : 15000;
  const next = {claimedAt: now, nextAt: now + interval, slowUntil: pace.slowUntil || 0};
  if (until && now < until + 600000) next.slowUntil = now + 600000;
  await extensionApi.storage.session.set({[searchPace]: next});
  // Only one tab can probe after a pause. A lost tab cannot lock out the profile.
  if (until && now < until + 600000)
    await gateStore.set({[searchGate]: {until, persistent, probeUntil: now + 75000}});
  return {claimedAt: now};
});
function retryDeadline(headers, now) {
  const value = headers?.find(h => h.name.toLowerCase() === 'retry-after')?.value?.trim();
  if (!value) return 0;
  const time = /^\d+$/.test(value) ? now + Number(value) * 1000 : Date.parse(value);
  return Number.isNaN(time) ? 0 : Math.min(time, 8640000000000000);
}
if (extensionApi.webRequest?.onResponseStarted && !extensionApi.runtime.getBrowserInfo) {
  const filter = {urls: ['https://kad.arbitr.ru/Kad/SearchInstances*', 'https://kad.arbitr.ru/Card?number=*'],
    types: ['xmlhttprequest', 'main_frame']};
  const observe = (event, response) => {
    const {tabId, frameId, documentId, method, requestId, url, initiator} = event;
    if (frameId !== 0 || tabId < 0) return;
    const direct = event.type === 'main_frame' && method === 'GET';
    if (!direct && (!documentId || method !== 'POST' || initiator !== 'https://kad.arbitr.ru' ||
        new URL(url).pathname !== '/Kad/SearchInstances')) return;
    return withLock(tabId, async () => {
      const key = keyFor(tabId);
      const job = (await extensionApi.storage.session.get(key))[key];
      if (!job?.bridge || !job.searchClaimedAt) return;
      if (direct ? job.phase !== 'card' || job.directUrl !== url
                 : job.phase !== 'searching' || job.searchDocument !== documentId) return;
      if (!response) {
        const change = job.searchRequest ? {ambiguousSearch: true} : {searchRequest: requestId};
        if (job.searchDenied === 'search-limit') change.searchDenied = 'rate-limited';
        await extensionApi.storage.session.set({[key]: {...job, ...change}});
        return;
      }
      if (event.statusCode === 401 || event.statusCode === 403 || (direct && event.redirectUrl)) {
        // A redirect can leave the extension's permitted origin. Stop here
        // even if the destination never loads a content script.
        const stop = direct ? {phase: 'stopped', reason: stopReasons.challenge, flowControl: 'stop'} : {};
        await extensionApi.storage.session.set({[key]: {...job, ...stop, searchDenied: 'challenge'}});
        return;
      }
      const exact = job.searchRequest === requestId && !job.ambiguousSearch;
      if (event.statusCode !== 429) {
        if (exact && event.statusCode === 200) await withLock(searchGate, async () => {
          const pace = (await extensionApi.storage.session.get(searchPace))[searchPace];
          if (pace?.claimedAt === job.searchClaimedAt && pace.slowUntil <= Date.now())
            await extensionApi.storage.session.set({[searchPace]: {...pace, nextAt: pace.claimedAt + 5000}});
          const current = await gate();
          if (current.probeUntil && job.searchClaimedAt >= current.until)
            await gateStore.remove(searchGate);
        });
        return;
      }
      const pause = await withLock(searchGate, async () => {
        const previous = await gate();
        const now = Date.now();
        // Simultaneous rejections belong to the same wave, not to the probe.
        const persistent = !!previous.until && now < previous.until + 600000 &&
          (previous.persistent || job.searchClaimedAt >= previous.until);
        const until = Math.max(previous.until || 0, retryDeadline(event.responseHeaders, now),
          now + (persistent ? 300000 : 60000));
        await gateStore.set({[searchGate]: {until, persistent}});
        return {retryAt: until, persistent};
      });
      const searchDenied = job.searchDenied === 'challenge' ? 'challenge' : exact ? 'search-limit' : 'rate-limited';
      await extensionApi.storage.session.set({[key]: {...job, searchDenied, pause}});
    });
  };
  extensionApi.webRequest.onBeforeRequest.addListener(event => observe(event, false), filter);
  extensionApi.webRequest.onBeforeRedirect?.addListener(event => {
    if (event.type === 'main_frame') return observe(event, true);
  }, filter);
  extensionApi.webRequest.onResponseStarted.addListener(event => observe(event, true), filter, ['responseHeaders']);
}
const stopReasons = {
  'search-busy': 'КАД занят другими поисками. Номер не отправлен. Продолжите поиск позже.',
  'search-limit': 'КАД временно ограничил поиск дел (429).',
  'manual-search': 'Поиск продолжен вручную во вкладке КАД. Помощник остановлен.',
  challenge: 'КАД требует проверку доступа. Автоматический повтор запрещён.',
  'rate-limited': 'КАД ограничил запросы (429). Автоматический повтор запрещён.',
  'gateway-unavailable': 'КАД временно недоступен. Повторная загрузка страницы не помогла.',
  'gateway-after-submit': 'КАД показал ошибку сервера после команды «Найти». Поиск не повторялся.',
  'wasm-error': 'Модуль КАД не запустился. Поиск остановлен.',
  'script-error': 'Ошибка сценария КАД. Поиск остановлен.',
  ambiguous_documents: 'В деле несколько PDF. Нужен выбор документа через обычный режим расширения.',
  document_date_missing: 'У части PDF не удалось подтвердить дату акта. Автоматический выбор остановлен.',
  document_date_not_found: 'PDF с указанной датой судебного акта не найден.',
  ambiguous_document_date: 'На эту дату найдено несколько PDF. Нужен выбор сотрудника.',
  import_started: 'Передача в локальный сервис уже началась. Проверьте результат в списке заданий.',
  native_pdf_permission: 'Включите передачу PDF в меню помощника и повторите запуск.',
  native_pdf_unavailable: 'Для автоматической передачи PDF нужен обновлённый помощник Firefox или Chrome.',
  pdf_debug_detached: 'Chrome прервал чтение ответа PDF. Передача остановлена.',
  document_changed: 'Ссылка или дата выбранного PDF изменилась. Открытие остановлено.',
  invalid_auto_selection: 'Не удалось подтвердить единственный PDF по указанной дате.',
  invalid_acquisition: 'Выбор PDF не совпал с состоянием передачи.',
  invalid_transition: 'Состояние карточки изменилось перед передачей PDF.',
  invalid_pdf: 'Адрес документа не прошёл проверку принадлежности карточке.',
  invalid_act_date: 'Дата судебного акта имеет некорректный формат.',
  invalid_service: 'Не удалось подтвердить адрес вкладки локального сервиса.',
  service_left: 'Вкладка локального сервиса закрыта или её адрес изменился.',
  service_employee_changed: 'Поиск начат под другой учётной записью.',
  run_stopped: 'Вкладка КАД закрыта. Передача документа не выполнена; запустите новый поиск.',
  aborted: 'Передача PDF отменена. Повтор автоматически не выполнялся.',
  acquisition_cancelled: 'Передача PDF отменена: связь с запуском изменилась.',
  pdf_navigation: 'Браузер не смог открыть вкладку PDF.',
  pdf_stream: 'Не удалось прочитать поток PDF в Firefox.',
  pdf_capture: 'Не удалось начать передачу PDF.',
  pdf_duplicate_request: 'Запрос PDF изменился во время передачи.',
  pdf_duplicate_response: 'КАД вернул повторный ответ PDF. Передача остановлена.',
  pdf_network: 'Браузер не смог получить PDF: ошибка сетевого запроса.',
  pdf_timeout: 'Истекло время получения PDF. Повтор автоматически не выполнялся.',
  pdf_http: 'КАД не выдал полный PDF. Распознавание не запущено.',
  pdf_post_redirect: 'Выдача PDF перенаправлена на другой запрос. Передача остановлена.',
  pdf_redirect: 'Помощник не смог подтвердить, что КАД открывает выбранный акт.',
  pdf_navigation_mismatch: 'Вкладка перешла на другой адрес во время получения PDF. Передача остановлена.',
  pdf_handoff_mismatch: 'Последовательность выдачи PDF изменилась. Передача остановлена без повтора.',
  pdf_handoff_too_large: 'Промежуточная страница PDF превышает допустимый размер.',
  pdf_handoff_malformed: 'КАД вернул некорректную промежуточную страницу PDF.',
  pdf_handoff_unsupported_parser: 'Firefox не смог проверить промежуточную страницу PDF.',
  pdf_handoff_malformed_document: 'КАД вернул некорректную промежуточную страницу PDF.',
  pdf_handoff_missing_form: 'КАД вернул HTML без подтверждённой формы выдачи PDF. Вкладка сохранена.',
  pdf_handoff_multiple_forms: 'На промежуточной странице несколько форм. Передача PDF остановлена.',
  pdf_handoff_method_mismatch: 'Форма выдачи PDF изменилась. Автоматическая передача остановлена.',
  pdf_handoff_action_mismatch: 'Форма выдачи PDF ведёт на неподтверждённый адрес. Передача остановлена.',
  pdf_handoff_interactive_control: 'Структура промежуточной страницы PDF не подтверждена. Вкладка сохранена.',
  pdf_handoff_unsupported_fields: 'Поля формы выдачи PDF изменились. Передача остановлена.',
  pdf_handoff_missing_hidden_fields: 'КАД не предоставил подтверждённую форму выдачи PDF.',
  pdf_html_viewer: 'Firefox передал страницу просмотрщика вместо исходного PDF. Передача остановлена.',
  pdf_html_challenge: 'КАД запросил проверку доступа перед выдачей PDF. Передача остановлена.',
  pdf_html_original: 'Ссылка судебного акта вернула промежуточную страницу. Передача остановлена.',
  pdf_html_final: 'Конечный адрес документа вернул страницу вместо PDF. Передача остановлена.',
  pdf_html: 'Браузер вернул страницу вместо исходного PDF. Передача остановлена.',
  pdf_headers_missing: 'Браузер не подтвердил заголовки исходного PDF. Передача остановлена.',
  pdf_mime: 'КАД вернул документ с неожиданным типом содержимого.',
  pdf_viewer_shell: 'Chrome открыл просмотрщик, но помощник не получил исходный PDF. Передача остановлена.',
  not_pdf: 'Ответ КАД не содержит PDF-документ.',
  pdf_too_large: 'PDF превышает допустимый размер.',
  invalid_binding: 'Поиск в этой вкладке завершён. Начните поиск дела ещё раз.',
  service_busy: 'В этой вкладке уже идёт поиск. Продолжите его из списка.',
  invalid_selection: 'Список документов изменился. Найдите дело ещё раз и выберите акт.',
  pdf_not_ready: 'Браузер ещё не получил PDF. Повторите поиск дела.',
  opening_timeout: 'Вкладка КАД не открылась вовремя. Повторите поиск дела.',
  helper_state: 'Помощник не ответил. Обновите страницу и продолжите поиск.',
  timeout: 'КАД не подтвердил результат за 75 секунд. Документ не получен.',
  'search-controls': 'Форма поиска КАД не загрузилась. Номер дела не отправлен.',
  'search-button': 'Кнопка «Найти» недоступна. Номер дела не отправлен.',
  'search-filter': 'КАД не закрепил номер в фильтре. Кнопка «Найти» не нажималась.',
  'page-ready': 'Элементы страницы КАД не стали готовы вовремя. Поиск не отправлен.',
  'card-identity': 'Номер или адрес карточки не совпал с запросом.',
  'card-chronology': 'Не удалось раскрыть хронологию дела.',
  'documents-timeout': 'В раскрытой хронологии не появились доступные PDF.',
};

function onCardPage(job, page) {
  return page.href === (job.directUrl || job.cardUrl);
}
function onGatewayPage(job, page) {
  if (job.phase === 'searching') return page.pathname === '/' && !page.search;
  return job.phase === 'card' && onCardPage(job, page);
}
async function handle(message, sender) {
  if (sender.id !== extensionApi.runtime.id || !Number.isInteger(sender.tab?.id) || sender.frameId !== 0) throw new Error('invalid_sender');
  if (message.type?.startsWith('bridge-')) return SroKadBridge.receive(message, sender);
  const url = P.kadURL(sender.url);
  const key = keyFor(sender.tab.id);
  const saved = (await extensionApi.storage.session.get(key))[key];
  let job = saved && Date.now() - saved.startedAt < TTL ? saved : null;
  if (saved && !job) await extensionApi.storage.session.remove(key);
  if (message.type === 'begin') {
    if (job?.directUrl || url.pathname !== '/' || url.search) throw new Error('invalid_search_page');
    const id = P.requestId(message.requestId);
    if (job?.requestId === id && job.phase !== 'prepared') return {job, replay: true};
    const number = P.normalizeCase(message.caseNumber);
    const actDate = P.actDate(message.actDate);
    if (job?.bridge && (job.requestId !== id || job.caseNumber !== number || (job.actDate || null) !== actDate)) throw new Error('invalid_prepared_job');
    job = {...(job?.phase === 'prepared' ? job : {}), requestId: id, caseNumber: number, actDate, phase: 'searching', startedAt: Date.now(), gatewayReloads: 0, gatewayResume: false};
  } else if (message.type === 'get') {
    return {job};
  } else {
    if (!job || message.requestId !== job.requestId) throw new Error('expired_job');
    if (message.type === 'tick') {
      if (job.searchDenied) throw new Error(job.searchDenied);
      if (!['searching', 'card'].includes(job.phase) ||
          (job.phase === 'searching' ? url.pathname !== '/' || !!url.search : !onCardPage(job, url)))
        throw new Error('invalid_tick');
      // A short live message avoids Firefox's page-load deferral of content
      // timers. This is not a durable scheduler; a lost worker stops the run.
      await new Promise(resolve => setTimeout(resolve, 250));
      return {ok: true};
    } else if (message.type === 'claim-search') {
      if (job.phase !== 'searching' || job.searchClaimedAt || job.gatewayResume ||
          !onGatewayPage(job, url)) throw new Error('invalid_transition');
      const pause = await globalThis.SroKadSearchPause(true);
      if (pause.waitMs) {
        if (!job.pacing) await extensionApi.storage.session.set({[key]: {...job, pacing: true}});
        return pause;
      }
      if (pause.retryAt) {
        await extensionApi.storage.session.set({[key]: {...job, searchDenied: 'search-limit', pause}});
        throw new Error('search-limit');
      }
      job = {...job, searchClaimedAt: pause.claimedAt, searchDocument: sender.documentId};
    } else if (message.type === 'card') {
      if (job.searchDenied) throw new Error(job.searchDenied);
      if (job.phase !== 'searching' || url.pathname !== '/') throw new Error('invalid_transition');
      job = {...job, phase: 'card', cardUrl: P.cardURL(message.cardUrl), gatewayReloads: 0, gatewayResume: false};
    } else if (message.type === 'gateway-reload') {
      // Same-document reload only. This does not repeat a submitted search and
      // does not apply to an access check or a rate limit.
      if (job.searchDenied) throw new Error(job.searchDenied);
      if (!onGatewayPage(job, url) || (job.phase === 'searching' && job.searchClaimedAt))
        throw new Error('invalid_transition');
      const attempts = Number.isInteger(job.gatewayReloads) && job.gatewayReloads > 0 ? job.gatewayReloads : 0;
      if (message.reason === 'search-controls' && (job.phase !== 'searching' || attempts > 0))
        throw new Error('search-controls');
      if (attempts >= GATEWAY_RELOAD_LIMIT) throw new Error('gateway-unavailable');
      job = {...job, gatewayReloads: attempts + 1, gatewayResume: true};
      await extensionApi.storage.session.set({[key]: job});
      return {job, delayMs: GATEWAY_RELOAD_DELAYS_MS[attempts], reloadLimit: GATEWAY_RELOAD_LIMIT};
    } else if (message.type === 'gateway-resumed') {
      if (!job.gatewayResume || !onGatewayPage(job, url)) throw new Error('invalid_transition');
      job = {...job, gatewayResume: false};
    } else if (message.type === 'stop') {
      if (SroKadBridge.importStarted(sender.tab.id, message.requestId)) throw new Error('import_started');
      if (job.flowControl === 'stop') return {job};
      if (job.searchDenied === 'challenge' || job.searchDenied === 'rate-limited')
        message = {...message, reason: job.searchDenied};
      // The card transition may already be recorded while its sender is still
      // on the search page. A manual takeover there owns the tab.
      const manual = message.reason === 'manual-search' && ['searching', 'card'].includes(job.phase) &&
        url.pathname === '/' && !url.search;
      const keepTab = manual || (job.phase === 'card' && ['documents-timeout', 'card-chronology'].includes(message.reason))
        || (job.phase === 'searching' && message.reason === 'timeout' && !!job.searchClaimedAt);
      const confirmedLimit = message.reason === 'search-limit' && job.searchDenied === 'search-limit' &&
        (job.phase === 'searching' || (job.directUrl && job.phase === 'card'));
      const flowControl = confirmedLimit ? 'cooldown' : ['challenge', 'rate-limited', 'search-limit'].includes(message.reason) ? 'stop'
        : message.reason?.startsWith('gateway-') ? 'slow' : 'row';
      job = {...job, phase: 'stopped', gatewayResume: false, keepTab, flowControl, reason: stopReasons[message.reason] || 'КАД не подтвердил документ или запуск остановлен. Откройте обычный режим расширения для проверки.'};
    } else if (message.type === 'expand') {
      if (job.phase !== 'documents' || !job.moreInstances || !onCardPage(job, url) || job.selectedUrl)
        throw new Error('invalid_transition');
      job = {...job, phase: 'card', expandAll: true, moreInstances: false, candidates: [], chronologyPage: undefined};
    } else if (message.type === 'candidates') {
      if (job.searchDenied) throw new Error(job.searchDenied);
      if (job.phase !== 'card' || !onCardPage(job, url)) throw new Error('invalid_transition');
      if (job.directUrl) {
        const cardUrl = P.cardURL(message.cardUrl);
        if (job.expandAll && cardUrl !== job.cardUrl) throw new Error('document_changed');
        job = {...job, cardUrl, moreInstances: !job.expandAll && message.moreInstances === true};
      }
      if (message.inventoryComplete !== false) throw new Error('incomplete_inventory');
      const chronologyPage = message.chronologyPage;
      if (chronologyPage !== undefined && (!Number.isInteger(chronologyPage) || chronologyPage < 1 || chronologyPage > 9999)) {
        throw new Error('invalid_candidates');
      }
      if (!Array.isArray(message.candidates) || !message.candidates.length || message.candidates.length > 100) throw new Error('invalid_candidates');
      const candidates = message.candidates.map(item => {
        const pdf = P.documentURL(item.url, job.cardUrl);
        if (typeof item.label !== 'string' || !item.label.trim() || item.label.length > 2000) throw new Error('invalid_label');
        return {url: pdf, label: item.label, ...(P.actDate(item.actDate) ? {actDate: item.actDate} : {})};
      });
      if (new Set(candidates.map(item => item.url)).size !== candidates.length) throw new Error('duplicate_candidates');
      job = {...job, phase: 'documents', candidates, candidateInventoryComplete: false,
        ...(chronologyPage === undefined ? {} : {chronologyPage})};
    } else if (message.type === 'select') {
      if (job.phase !== 'documents' || !onCardPage(job, url) || !job.candidates.some(item => item.url === message.url)) throw new Error('invalid_selection');
      if (job.selectedUrl) throw new Error('invalid_selection');
      const inspect = P.inspectSingle(job);
      if ((message.automatic === true) !== inspect || job.candidateInventoryComplete !== false) throw new Error('invalid_auto_selection');
      const selection = P.documentSelection(job.candidates, job.actDate, message.url, inspect,
        !!job.bridge && job.verifyPrintedDate === true);
      if (selection.error) throw new Error(selection.error);
      job = {...job, selectedUrl: message.url, selectedAt: Date.now(), selectionReason: inspect ? 'office_pdf_inspection' : selection.reason};
    } else if (message.type === 'acquire') {
      if (!onCardPage(job, url)) throw new Error('invalid_acquisition_page');
      try { job = await SroKadBridge.acquire(job, sender.tab.id); }
      catch (error) {
        if (error?.message === 'rate-limited') await withLock(searchGate, async () => {
          const previous = await gate();
          const now = Date.now();
          const until = Math.max(previous.until || 0, now + 60000,
            retryDeadline([{name: 'retry-after', value: error.retryAfter}], now));
          await gateStore.set({[searchGate]: {until, persistent: true}});
        });
        const code = Object.hasOwn(stopReasons, error?.message) ? error.message : 'pdf_capture';
        const reason = code === 'pdf_http' && Number.isInteger(error.httpStatus)
          ? `КАД не выдал полный PDF (HTTP ${error.httpStatus}). Распознавание не запущено.`
          : stopReasons[code];
        const flowControl = ['challenge', 'rate-limited', 'search-limit', 'pdf_html_challenge'].includes(code) || [401, 403, 429].includes(error.httpStatus) ? 'stop'
          : ['pdf_http', 'pdf_timeout', 'pdf_network'].includes(code) ? 'slow' : 'row';
        job = {...job, phase: 'stopped', reason, pdfFailed: true, flowControl};
        await extensionApi.storage.session.set({[key]: job});
        throw new Error(code);
      }
    } else throw new Error('invalid_message');
  }
  await extensionApi.storage.session.set({[key]: job});
  return {job};
}

extensionApi.runtime.onMessage.addListener((message, sender, reply) => {
  const id = sender.tab?.id;
  /* LOCAL_PERSON_BEGIN */
  if (message.type === 'person-preview-open' || message.type === 'person-preview-capabilities') {
    withLock(id, () => globalThis.SroPersonPreview(message, sender)).then(reply, () =>
      reply({error: 'Не удалось запустить просмотр СРОАрбитра. Обнови помощник Chrome.'}));
    return true;
  }
  /* LOCAL_PERSON_END */
  // Cancellation must reach an in-flight capture before waiting for its tab lock.
  if (message.type === 'stop' && sender.id === extensionApi.runtime.id &&
      Number.isInteger(id) && sender.frameId === 0)
    SroKadBridge.cancel(id, message.requestId, sender.url);
  withLock(id, () => handle(message, sender)).then(reply, error => {
    const code = Object.hasOwn(stopReasons, error?.message) ? error.message : 'helper_state';
    reply({error: stopReasons[code], code});
  });
  return true;
});
extensionApi.tabs.onRemoved.addListener(tabId => withLock(tabId, () => extensionApi.storage.session.remove(keyFor(tabId))));
