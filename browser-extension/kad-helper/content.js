/* UI-only acquisition: normal KAD controls; no server APIs or PDF extraction. */
(() => {
  const A = SroKadAutomation;
  const P = SroKadProtocol;
  const extensionApi = globalThis.browser || globalThis.chrome;
  if (/^\/(Kad\/PdfDocument|Document\/Pdf)\//i.test(location.pathname)) {
    // The failed document must still be a plain server error, not a challenge,
    // an interactive form, another document or a viewer.
    extensionApi.runtime.onMessage.addListener((message, sender, reply) => {
      if (message.type !== 'pdf-retry-check' || sender.id !== extensionApi.runtime.id) return;
      const state = A.inspectPage(document).state;
      const gateway = state === 'gateway-unavailable' ||
        (state === 'ok' && message.status === 500 && /500 internal server error/i.test(document.body?.innerText));
      const html = document.documentElement.outerHTML;
      reply({retry: message.url === location.href && gateway && html.length <= 32768 &&
        !P.accessMarker(html.toLowerCase()) &&
        !document.querySelector('form, input, iframe, object, embed, script, [data-sitekey], [class*="captcha" i]')});
    });
    return;
  }
  if (location.pathname !== '/' && location.pathname !== '/Card' && !/^\/Card\/[0-9a-f-]+$/i.test(location.pathname)) return;
  const abort = new AbortController();
  let job;
  let panel;
  let status;
  let choices;
  let stop;
  const messages = {
    document_date_missing: 'У части PDF дата акта не подтверждена. Автоматический выбор остановлен.',
    document_date_not_found: 'PDF с указанной датой судебного акта не найден.',
    ambiguous_document_date: 'На указанную дату найдено несколько PDF. Нужен выбор сотрудника.',
    'challenge': 'КАД требует проверку доступа. Помощник остановлен.',
    'rate-limited': 'КАД ограничил запросы. Помощник остановлен без повтора.',
    'search-limit': 'КАД временно ограничил поиск (429). Состояние поиска видно в СРО Робот.',
    'gateway-unavailable': 'КАД временно недоступен. Повторная загрузка не помогла, поиск остановлен.',
    'gateway-after-submit': 'КАД показал ошибку сервера после команды «Найти». Поиск не повторялся.',
    'wasm-error': 'Ошибка загрузки модуля КАД. Поиск не завершён.',
    'script-error': 'Ошибка сценария страницы КАД. Поиск не завершён.',
    'timeout': 'КАД не подтвердил результат за 75 секунд. Документ не получен.',
    'search-controls': 'Форма поиска не загрузилась. Номер дела не отправлен.',
    'search-button': 'Кнопка «Найти» недоступна. Номер дела не отправлен.',
    'card-identity': 'Номер или адрес карточки не совпал с запросом. Открытие остановлено.',
    'card-chronology': 'Не удалось определить раскрываемую хронологию для номера дела.',
    'documents-timeout': 'Хронология раскрыта, но КАД не показал в ней доступные PDF-документы.',
    'card-section': 'Не удалось определить раздел «Электронное дело».',
    'search-control': 'Не удалось определить поле или кнопку поиска КАД.',
    'search-filter': 'КАД не закрепил номер в фильтре. Кнопка «Найти» не нажималась.',
    'page-ready': 'Страница КАД не закончила загрузку. Следующий шаг не выполнялся.',
    'aborted': 'Поиск остановлен сотрудником.',
  };
  async function send(type, values = {}) {
    const response = await extensionApi.runtime.sendMessage({type, requestId: job?.requestId, ...values});
    if (!response || response.error) {
      const error = new Error('Помощник остановлен: ' + (response?.error || 'Потеряна связь с помощником.'));
      error.code = response?.code || 'helper_state';
      throw error;
    }
    return response;
  }
  function show(text) {
    if (!panel) {
      panel = document.createElement('section');
      panel.id = 'sro-kad-helper';
      panel.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;box-sizing:border-box;width:380px;max-width:90vw;max-height:60vh;overflow:auto;overflow-wrap:anywhere;background:white;color:#191e30;border:1px solid #dfe2eb;border-radius:12px;padding:20px;font:15px/1.5 system-ui,sans-serif;box-shadow:0 6px 24px #191e3026';
      const title = document.createElement('strong');
      title.style.cssText = 'font:650 16px system-ui,sans-serif;color:#4347cb';
      title.textContent = 'СРО Робот — КАД · ' + extensionApi.runtime.getManifest().version;
      status = document.createElement('p');
      status.setAttribute('role', 'status');
      choices = document.createElement('div');
      stop = document.createElement('button');
      stop.style.cssText = 'background:white;color:#b22b3b;border:1px solid #efb4bd;border-radius:8px;padding:8px 14px;font:550 14px system-ui,sans-serif;cursor:pointer';
      stop.textContent = 'Остановить';
      stop.addEventListener('click', () => {
        abort.abort();
        choices.replaceChildren();
        status.textContent = 'Останавливаю…';
        if (job) send('stop', {reason: 'aborted'})
          .then(() => { status.textContent = messages.aborted; })
          .catch(error => { status.textContent = error.message; });
        else status.textContent = messages.aborted;
      });
      panel.append(title, status, choices, stop);
      document.body.append(panel);
    }
    status.textContent = text;
  }
  const sleep = () => send('tick');
  let opening = false, chosen = null;
  function documentIsCurrent(candidate, automatic) {
    if (abort.signal.aborted || location.href !== (job.directUrl || job.cardUrl)) return false;
    const {state} = A.inspectPage(document);
    if (state !== 'ok') throw Object.assign(new Error(state), {code: state});
    const sections = job.moreInstances
      ? A.chronologySections(document, job.caseNumber).filter(section => section.expanded) : undefined;
    if (job.chronologyPage && A.currentChronologyPage(document, job.caseNumber, sections) !== job.chronologyPage) return false;
    const current = A.collectOpenChronologyCandidates(document, job.caseNumber, job.cardUrl, sections);
    if (!current) return false;
    const normalizedInventory = items => items.map(item => ({
      url: item.url || item.href, label: item.label, actDate: item.actDate || null,
    })).sort((left, right) => left.url.localeCompare(right.url));
    const inventory = normalizedInventory(current);
    if (JSON.stringify(inventory) !== JSON.stringify(normalizedInventory(job.candidates || []))) return false;
    return !P.documentSelection(inventory, job.actDate, candidate.url, automatic,
      !!job.bridge && job.verifyPrintedDate === true).error;
  }
  async function openDocument(candidate, automatic, onReadyToAcquire = null) {
    if (opening) throw Object.assign(new Error('selection_in_progress'), {code: 'invalid_selection'});
    if (abort.signal.aborted) throw Object.assign(new Error('Передача отменена.'), {code: 'aborted'});
    opening = true;
    if (!documentIsCurrent(candidate, automatic)) throw Object.assign(new Error('document_changed'), {code: 'document_changed'});
    // Record the reason before navigating. Ordinary navigation uses the browser's
    // PDF viewer; no download API, blob, file write or download attribute is used.
    await send('select', {url: candidate.url, automatic});
    if (abort.signal.aborted) throw Object.assign(new Error('Передача отменена.'), {code: 'aborted'});
    if (!documentIsCurrent(candidate, automatic)) throw Object.assign(new Error('document_changed'), {code: 'document_changed'});
    if (job.bridge) {
      show('Передаю PDF в СРО Робот на распознавание…');
      // Confirm the revalidated choice before the native PDF handoff navigates
      // this content script away. The background owns acquisition and receipt.
      chosen = {candidate, automatic};
      onReadyToAcquire?.();
      await send('acquire');
    } else location.assign(candidate.url);
  }
  async function showDocuments(candidates) {
    if (job.selectedUrl) {
      show('PDF уже открывался в этом запуске. Для нового поиска используйте расширение.');
      return;
    }
    if (job.inspectSingle && P.inspectSingle(job)) {
      show('Проверяю единственный видимый PDF по содержанию…');
      await openDocument(candidates[0], true);
      return;
    }
    if (job.bridge) {
      show(`В текущей раскрытой хронологии дела ${job.caseNumber} видимых PDF: ${candidates.length}. Полнота списка страниц не подтверждена; проверьте заголовок и дату в сервисе и явно выберите документ для проверки в СРО Робот.`);
      return;
    }
    show(`В раскрытой хронологии видно PDF: ${candidates.length}. Полнота списка не подтверждена. Проверьте заголовок и дату и выберите документ для просмотра.`);
    choices.replaceChildren();
    for (const candidate of candidates) {
      const row = document.createElement('p');
      const dateLabel = candidate.actDate ? new Date(`${candidate.actDate}T00:00:00Z`).toLocaleDateString('ru-RU', {timeZone: 'UTC'}) : 'дата не указана';
      const eligible = !job.actDate || candidate.actDate === job.actDate;
      if (!eligible) {
        row.textContent = `${candidate.label} · ${dateLabel} · не соответствует указанной дате`;
        choices.append(row);
        continue;
      }
      const link = document.createElement('a');
      link.textContent = `${candidate.label} · ${dateLabel} · проверить этот PDF`;
      link.style.cssText = 'color:#4347cb;font:550 14px/1.5 system-ui,sans-serif';
      link.href = candidate.url;
      link.addEventListener('click', event => {
        event.preventDefault();
        openDocument(candidate, false).catch(stopWithError);
      });
      row.append(link);
      choices.append(row);
    }
    if (job.actDate && !candidates.some(candidate => candidate.actDate === job.actDate))
      show(`PDF с указанной датой акта ${job.actDate} в видимой хронологии нет. Ничего не выбрано.`);
  }
  extensionApi.runtime.onMessage.addListener((message, _sender, reply) => {
    if (message?.type === 'pdf-current') {
      let ok = false;
      try {
        ok = _sender.id === extensionApi.runtime.id && !!chosen && message.requestId === job.requestId &&
          message.url === chosen.candidate.url && documentIsCurrent(chosen.candidate, chosen.automatic);
      } catch (error) {
        reply({ok: false, code: error.code});
        return false;
      }
      reply({ok});
      return false;
    }
    if (message?.type === 'service-expand') {
      if (_sender.id !== extensionApi.runtime.id || !job?.bridge || !job.moreInstances ||
          message.requestId !== job.requestId || opening || abort.signal.aborted) {
        reply({error: 'invalid_selection'});
        return false;
      }
      opening = true;
      send('expand').then(result => {
        job = result.job;
        opening = false;
        reply({ok: true});
        collectCard().catch(stopWithError);
      }, () => { opening = false; reply({error: 'invalid_selection'}); });
      return true;
    }
    if (message?.type !== 'service-select') return false;
    if (!job?.bridge || message.requestId !== job.requestId || opening) {
      reply({error: 'invalid_selection'});
      return false;
    }
    const {candidate, error} = P.documentSelection(job.candidates || [], job.actDate, message.url, false,
      job.verifyPrintedDate);
    if (error) {
      reply({error});
      return false;
    }
    let acknowledged = false;
    openDocument(candidate, false, () => { acknowledged = true; reply({ok: true}); }).catch(error => {
      if (acknowledged) {
        // After acknowledgement, PDF navigation may intentionally destroy this
        // page. Acquisition errors are reported by the background status poll.
        if (abort.signal.aborted) return;
        show('СРО Робот проверяет передачу PDF. Дождитесь результата в списке заданий перед повтором.');
        return;
      }
      stopWithError(error).finally(() => reply({error: error?.code || 'document_changed'}));
    });
    return true;
  });
  async function stopWithError(error) {
    if (error?.code === 'search-limit') {
      const state = A.inspectPage(document).state;
      if (state !== 'ok') error = {code: state};
    }
    show(messages[error?.code] || (error?.code ? error.message : null) || 'Помощник остановлен: страница или состояние запуска изменились. Проверьте КАД и запустите новый поиск из сервиса.');
    choices.replaceChildren();
    if (error?.code === 'timeout') {
      stop.hidden = true;
      const close = document.createElement('button');
      close.textContent = 'Скрыть';
      close.addEventListener('click', () => panel.remove());
      choices.append(close);
    }
    if (job) await send('stop', {reason: error?.code}).catch(() => {});
  }
  async function recoverPage(error) {
    if (abort.signal.aborted || !job) return false;
    const controls = error?.code === 'search-controls';
    if (!controls && error?.code !== 'gateway-unavailable') return false;
    if (controls && (job.phase !== 'searching' || job.gatewayReloads || !document.querySelector('#sug-cases, #b-form-submit') ||
        A.inspectPage(document).state !== 'ok')) return false;
    let response;
    try {
      response = await send('gateway-reload', {reason: error.code});
    } catch (reloadError) {
      if (reloadError.code !== 'gateway-unavailable') throw reloadError;
      show(messages['gateway-unavailable']);
      await send('stop', {reason: 'gateway-unavailable'}).catch(() => {});
      return true;
    }
    const attempt = response.job?.gatewayReloads || 1;
    const limit = response.reloadLimit || 2;
    show(controls ? 'Форма КАД не загрузилась. Обновляю страницу…'
      : `КАД временно недоступен. Обновляю страницу, попытка ${attempt} из ${limit}…`);
    const delay = Number.isInteger(response.delayMs) ? Math.min(Math.max(response.delayMs, 0), 10000) : 2000;
    for (let i = 0; i < Math.ceil(delay / 250); i++) {
      if (abort.signal.aborted) return true;
      await sleep();
    }
    if (!abort.signal.aborted) {
      const state = A.inspectPage(document).state;
      if (state !== 'ok' && state !== 'gateway-unavailable') throw Object.assign(new Error(state), {code: state});
      if (controls && state === 'ok' && A.searchControls(document)) {
        job = (await send('gateway-resumed')).job;
        if (!abort.signal.aborted) await continueSearch();
        return true;
      }
      location.reload();
    }
    return true;
  }
  function manualSearch(event) {
    if (!event.isTrusted || abort.signal.aborted || (job && job.phase !== 'searching')) return;
    if (event.type === 'click' && !event.target.closest?.('#b-form-submit, button[type=submit]')) return;
    if (event.type === 'keydown' && event.key !== 'Enter') return;
    if (event.target.closest?.('#sro-kad-helper')) return;
    abort.abort();
    panel?.remove();
    if (job) send('stop', {reason: 'manual-search'}).catch(() => {});
  }
  async function continueSearch() {
    if (abort.signal.aborted) return;
    show(`Ищу дело ${job.caseNumber}…`);
    const result = await A.runSearch(document, job.caseNumber, {
      signal: abort.signal, timeoutMs: 45000, resultTimeoutMs: 75000, sleep,
      beforeSubmit: async () => {
        const deadline = Date.now() + 90000;
        while (!abort.signal.aborted) {
          if (Date.now() >= deadline) throw Object.assign(new Error(), {code: 'search-busy'});
          const claim = await send('claim-search');
          if (!claim.waitMs) return;
          show('Соблюдаю интервал между поисками. Номер ещё не отправлен.');
          await new Promise(resolve => setTimeout(resolve, claim.waitMs));
        }
      },
      onProgress: stage => show({
        ready: 'Ожидаю загрузку страницы КАД…',
        input: 'Ожидаю поле номера дела…',
        filter: 'Номер введён. Закрепляю его в фильтре КАД…',
        button: 'Номер закреплён в фильтре. Ожидаю кнопку «Найти»…',
        submitted: 'Команда «Найти» отправлена. Ожидаю результат КАД…',
      }[stage]),
    });
    if (abort.signal.aborted) return;
    if (result.state !== 'matched') {
      show(result.state === 'no-results' ? 'КАД подтвердил: дел по этому номеру не найдено.' : 'КАД показал неоднозначный результат. Проверьте его вручную.');
      await send('stop');
      return;
    }
    const cardUrl = result.links[0].href;
    await send('card', {cardUrl});
    if (!abort.signal.aborted) location.assign(cardUrl);
  }
  async function main() {
    if (location.pathname === '/' && !location.search)
      for (const type of ['click', 'input', 'keydown'])
        document.addEventListener(type, manualSearch, {capture: true, signal: abort.signal});
    const params = new URLSearchParams(location.hash.slice(1));
    if (location.pathname === '/' && params.get('sro_robot') === '1') {
      // Remove the handoff from browser history before any navigation.
      history.replaceState(null, '', location.pathname + location.search);
      const started = await send('begin', {caseNumber: params.get('case'), requestId: params.get('run'), actDate: params.get('act_date')});
      job = started.job;
      if (abort.signal.aborted) return send('stop', {reason: 'manual-search'});
      if (started.replay) throw new Error('interrupted');
      await continueSearch();
      return;
    }
    job = (await send('get')).job;
    if (!job) return;
    if (job.directUrl && job.searchDenied) throw Object.assign(new Error(), {code: job.searchDenied});
    if (abort.signal.aborted && job.phase === 'searching') return send('stop', {reason: 'manual-search'});
    if (job.gatewayResume && job.phase === 'searching' && location.pathname === '/' && !location.search) {
      // Only the helper's own reload sets this flag. A manual refresh does not.
      await send('gateway-resumed');
      job = {...job, gatewayResume: false};
      await continueSearch();
      return;
    }
    if (job.phase === 'documents' && location.href === (job.directUrl || job.cardUrl)) {
      await showDocuments(job.candidates);
      return;
    }
    if (job.gatewayResume && job.phase === 'card' && location.href === (job.directUrl || job.cardUrl))
      await send('gateway-resumed');
    if (job.phase !== 'card' || location.href !== (job.directUrl || job.cardUrl)) {
      show('Предыдущий запуск завершён или прерван. Новый поиск запускается из СРО Робот.');
      return;
    }
    await collectCard();
  }
  async function collectCard() {
    show(`Проверяю карточку ${job.caseNumber} и раскрываю хронологию дела…`);
    const result = await A.runCard(document, job.caseNumber, {
      signal: abort.signal, cardUrl: job.directUrl || job.cardUrl, timeoutMs: 45000, sleep,
      selective: !!job.directUrl && !job.expandAll && !job.verifyPrintedDate,
      inspectSingle: job.inspectSingle, requestedDate: job.verifyPrintedDate ? null : job.actDate,
    });
    const candidates = result.candidates.map(item => ({url: item.href, label: item.label, ...(item.actDate ? {actDate: item.actDate} : {})}));
    job = (await send('candidates', {candidates, moreInstances: result.moreInstances === true, cardUrl: result.cardUrl, inventoryComplete: result.inventoryComplete,
      ...(result.chronologyPage ? {chronologyPage: result.chronologyPage} : {})})).job;
    if (!abort.signal.aborted) await showDocuments(candidates);
  }
  main().catch(async error => {
    if (abort.signal.aborted) return;
    try {
      if (await recoverPage(error)) return;
    } catch (recoveryError) {
      error = recoveryError;
    }
    if (!abort.signal.aborted) await stopWithError(error);
  });
})();
