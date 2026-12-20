/* Small, conservative KAD DOM helpers. No network APIs or automatic document selection. */
(function (root, factory) {
  const api = factory();
  root.SroKadAutomation = api;
  if (typeof module === "object" && module.exports) module.exports = api;
})(globalThis, function () {
  "use strict";

  const CASE_TOKEN = /(^|[^A-Za-zА-Яа-яЁё0-9])([АA]\d+-\d+\/\d{2,4}(?:-\d+)?)(?![A-Za-zА-Яа-яЁё0-9/-])/g;
  const CASE_INPUT = 'input[placeholder="например, А50-5568/08"]';
  const CARD_PATH = /^\/Card\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i;
  const rowIds = new WeakMap();
  let nextRowId = 1;

  class KadAutomationError extends Error {
    constructor(code, message) {
      super(message);
      this.name = "KadAutomationError";
      this.code = code;
    }
  }
  const fail = (code, message) => { throw new KadAutomationError(code, message); };
  function rawAuthorityHasUserInfo(value) {
    const match = /^[a-z][a-z0-9+.-]*:\/\/([^/?#]*)/i.exec(value);
    return Boolean(match && match[1].includes("@"));
  }

  function normalizeCase(value) {
    if (typeof value !== "string") return "";
    const trimmed = value.trim();
    return /^[AaАа]/.test(trimmed) ? `А${trimmed.slice(1)}` : trimmed;
  }

  function validateCardUrl(value) {
    if (typeof value !== "string" || /[\s\u0000-\u001f\u007f]/.test(value) || rawAuthorityHasUserInfo(value)) return null;
    try {
      const url = new URL(value);
      const match = CARD_PATH.exec(url.pathname);
      if (url.protocol !== "https:" || url.hostname.toLowerCase() !== "kad.arbitr.ru" ||
          (url.port && url.port !== "443") || url.username || url.password || url.search ||
          url.hash || !match) return null;
      return { href: url.href, cardId: match[1].toLowerCase() };
    } catch (_) { return null; }
  }

  function caseTokens(text) {
    const tokens = [];
    const regex = new RegExp(CASE_TOKEN.source, CASE_TOKEN.flags);
    for (const match of String(text || "").matchAll(regex)) tokens.push(normalizeCase(match[2]));
    return tokens;
  }

  function visible(element) {
    if (!element || element.hidden || element.getAttribute?.("aria-hidden") === "true") return false;
    const view = element.ownerDocument?.defaultView;
    const style = view?.getComputedStyle?.(element);
    if (style && (style.display === "none" || style.visibility === "hidden" || style.opacity === "0")) return false;
    const rect = element.getBoundingClientRect?.();
    return !rect || (rect.width > 0 && rect.height > 0);
  }
  function visibleOutsideHelper(element, doc) {
    if (!element) return false;
    for (let node = element; node; node = node.parentElement) {
      if (node.id === "sro-kad-helper" || node.getAttribute?.("id") === "sro-kad-helper" || !visible(node)) return false;
      if (node === doc.body) break;
    }
    return true;
  }

  function rowsIn(doc) {
    return Array.from(doc.querySelectorAll("tr, [role=row]")).filter(row => visibleOutsideHelper(row, doc));
  }
  function idFor(row) {
    if (!rowIds.has(row)) rowIds.set(row, nextRowId++);
    return rowIds.get(row);
  }

  function resultCount(text) {
    const match = String(text || "").match(/Найдено\s+(\d+)\s+дел\w*/i);
    return match ? Number(match[1]) : null;
  }
  function snapshot(doc) {
    const body = siteText(doc);
    const rows = rowsIn(doc);
    return {
      rowIds: rows.map(idFor),
      rowCaseTokens: rows.map(row => caseTokens(row.innerText)),
      resultCount: resultCount(body),
      promptVisible: /Укажите атрибуты дела для поиска/i.test(body),
    };
  }
  function matchingIds(state, caseNumber) {
    const q = normalizeCase(caseNumber);
    const ids = new Set();
    (state.rowCaseTokens || []).forEach((tokens, i) => {
      if (tokens.includes(q) && state.rowIds?.[i] !== undefined) ids.add(state.rowIds[i]);
    });
    return ids;
  }
  function exactFreshIds(before, after, caseNumber) {
    const old = matchingIds(before, caseNumber);
    return [...matchingIds(after, caseNumber)].filter(id => !old.has(id));
  }
  function resultStateChanged(before, after) {
    return before.resultCount !== after.resultCount || before.promptVisible !== after.promptVisible ||
      JSON.stringify(before.rowIds) !== JSON.stringify(after.rowIds) ||
      JSON.stringify(before.rowCaseTokens) !== JSON.stringify(after.rowCaseTokens);
  }

  function siteText(doc) {
    if (!doc.body || typeof doc.createTreeWalker !== "function") return "";
    const walker = doc.createTreeWalker(doc.body, doc.defaultView?.NodeFilter?.SHOW_TEXT || 4);
    const chunks = [];
    let node;
    while ((node = walker.nextNode())) {
      if (!visibleOutsideHelper(node.parentElement, doc)) continue;
      const text = String(node.nodeValue || "").trim();
      if (text) chunks.push(text);
    }
    return chunks.join(" ");
  }
  const GATEWAY_MARKERS = [
    "503 service unavailable",
    "502 bad gateway",
    "504 gateway time-out",
    "504 gateway timeout",
    "no server is available to handle this request",
    "service temporarily unavailable",
    "сайт временно недоступен",
    "сервис временно недоступен",
  ];
  function kadApplicationShell(doc) {
    return Boolean(
      doc.querySelector?.("#b-form-submit") ||
      doc.querySelector?.("#sug-cases") ||
      doc.querySelector?.(".b-case-instance-number") ||
      doc.querySelector?.(".b-chrono-item-header") ||
      doc.querySelector?.(CASE_INPUT)
    );
  }
  function gatewayUnavailable(doc, visible) {
    // A proxy error document replaces KAD. The real search/card shell must not
    // be reloaded just because its text contains one of these phrases.
    if (kadApplicationShell(doc)) return false;
    return GATEWAY_MARKERS.some(marker => visible.includes(marker));
  }
  function inspectPage(doc, scriptErrors = []) {
    const body = siteText(doc).toLowerCase();
    const url = (() => { try { return new URL(doc.location?.href || doc.URL || ""); } catch (_) { return null; } })();
    if (!url || url.protocol !== "https:" || url.hostname.toLowerCase() !== "kad.arbitr.ru" || (url.port && url.port !== "443") || url.username || url.password)
      return { state: "unsafe-navigation" };
    const visible = `${String(doc.title || "").trim().toLowerCase()}\n${body}`;
    if (["ошибка 429", "too many requests", "лимит запросов"].some(x => visible.includes(x)))
      return { state: "rate-limited" };
    if (["captcha", "капча", "проверка, что вы не робот", "доступ ограничен", "доступ к сервису ограничен", "access denied"].some(x => visible.includes(x)))
      return { state: "challenge" };
    // The marker is advisory and stops a run. It cannot authorize any action.
    if (scriptErrors.includes("wasm") || doc.documentElement?.hasAttribute("data-sro-kad-wasm-failed"))
      return { state: "wasm-error" };
    if (gatewayUnavailable(doc, visible)) return { state: "gateway-unavailable" };
    if (scriptErrors.length) return { state: "script-error" };
    return { state: "ok" };
  }

  function installScriptErrorMonitor(win) {
    const kinds = new Set();
    const onError = event => {
      const text = `${event?.filename || ""} ${event?.message || ""}`.toLowerCase();
      kinds.add(/wasm|webassembly|__wbindgen_start/.test(text) ? "wasm" : "javascript");
    };
    const onRejection = () => kinds.add("javascript");
    win.addEventListener("error", onError);
    win.addEventListener("unhandledrejection", onRejection);
    return {
      getErrors: () => [...kinds],
      dispose: () => {
        win.removeEventListener("error", onError);
        win.removeEventListener("unhandledrejection", onRejection);
      },
    };
  }

  function collectExactCaseLinks(doc, caseNumber) {
    const q = normalizeCase(caseNumber);
    const exactRows = rowsIn(doc).filter(row => caseTokens(row.innerText).includes(q));
    const links = [];
    for (const row of exactRows) {
      for (const anchor of Array.from(row.querySelectorAll("a")).filter(anchor => visibleOutsideHelper(anchor, doc))) {
        const label = String(anchor.innerText || anchor.textContent || "").replace(/\s+/g, " ").trim();
        const card = validateCardUrl(anchor.href || anchor.getAttribute("href"));
        if (normalizeCase(label) === q && card)
          links.push({ rowId: idFor(row), href: card.href, cardId: card.cardId, label: q });
      }
    }
    return { exactRowIds: exactRows.map(idFor), links };
  }

  function abortIfNeeded(signal) {
    if (signal?.aborted) fail("aborted", "KAD operation was cancelled");
  }
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

  async function waitForPageReady(doc, monitor, {signal, deadline, now, sleep, pollIntervalMs, settleMs}) {
    let stableSince = now(), settled = false;
    while (now() <= deadline) {
      abortIfNeeded(signal);
      const page = inspectPage(doc, monitor.getErrors());
      if (page.state !== "ok") fail(page.state, `KAD page state: ${page.state}`);
      // The public KAD bundles are parser-blocking and register ready handlers.
      // At document_idle the DOM is parsed; let ready callbacks settle without
      // waiting for unrelated widgets or optional Resource Timing telemetry.
      if (!["interactive", "complete"].includes(doc.readyState)) {
        stableSince = now();
      } else if (now() - stableSince >= settleMs) { settled = true; break; }
      await sleep(pollIntervalMs);
    }
    if (!settled) fail("page-ready", "KAD page scripts did not settle before timeout");
  }

  function searchControls(doc) {
    const input = doc.querySelector(CASE_INPUT);
    const add = doc.querySelector("#sug-cases .tag > i.b-icon.add");
    const setter = Object.getOwnPropertyDescriptor(doc.defaultView.HTMLInputElement.prototype, "value")?.set;
    return visibleOutsideHelper(input, doc) && visibleOutsideHelper(add, doc) && typeof add.click === "function" && setter
      ? {input, add, setter} : null;
  }

  async function runSearch(doc, caseNumber, options = {}) {
    const q = normalizeCase(caseNumber);
    if (!/^А\d+-\d+\/\d{4}$/.test(q)) fail("invalid-case", "Case number format is not supported");
    const { signal, timeoutMs = 20000, pollIntervalMs = 250, sleep = pause, now = () => Date.now(), onProgress = () => {}, settleMs = 2000 } = options;
    const monitor = installScriptErrorMonitor(doc.defaultView);
    const deadline = now() + timeoutMs;
    try {
      abortIfNeeded(signal);
      onProgress("ready");
      let submitted = false;
      const rejectPage = () => {
        const page = inspectPage(doc, monitor.getErrors());
        if (page.state === "ok") return;
        // Find was already sent. Reloading would submit the search again.
        if (submitted && page.state === "gateway-unavailable")
          fail("gateway-after-submit", "KAD returned a gateway error after search was submitted");
        fail(page.state, `KAD page state: ${page.state}`);
      };
      await waitForPageReady(doc, monitor, {signal, deadline, now, sleep, pollIntervalMs, settleMs});
      let controls;
      onProgress("input");
      while (now() <= deadline) {
        abortIfNeeded(signal);
        rejectPage();
        controls = searchControls(doc);
        if (controls) break;
        await sleep(pollIntervalMs);
      }
      if (!controls) {
        rejectPage();
        fail("search-controls", "KAD search controls did not become ready before timeout");
      }
      const {input, add, setter} = controls;
      abortIfNeeded(signal);
      input.focus?.();
      setter.call(input, q);
      input.dispatchEvent(new doc.defaultView.Event("input", { bubbles: true }));
      input.dispatchEvent(new doc.defaultView.Event("change", { bubbles: true }));
      abortIfNeeded(signal);
      if (normalizeCase(input.value) !== q) fail("search-filter", "Case input did not retain the requested number");
      // KAD's placeholder handler marks an untouched input as g-ph. focus()
      // need not deliver a focus event in an inactive tab, so finish editing
      // through the site's blur handler before clicking its plus control.
      input.blur?.();
      input.dispatchEvent(new doc.defaultView.Event("blur", { bubbles: false }));
      onProgress("filter");
      // Let input/change handlers finish before committing the single case criterion.
      await sleep(pollIntervalMs);
      abortIfNeeded(signal);
      if (normalizeCase(input.value) !== q) fail("search-filter", "Case input changed before filter commit");
      add.click();
      const filterConfirmed = () => {
        const filter = doc.querySelector("#sug-cases");
        return visibleOutsideHelper(filter, doc) &&
          Array.from(filter?.querySelectorAll?.(".tag.added") || []).some(tag =>
            Array.from(tag.querySelectorAll("input")).some(el => normalizeCase(el.value) === q));
      };
      while (!filterConfirmed() && now() <= deadline) {
        abortIfNeeded(signal);
        rejectPage();
        await sleep(pollIntervalMs);
      }
      if (!filterConfirmed()) fail("search-filter", "KAD did not commit the case criterion; search was not submitted");
      onProgress("button");

      const findButton = () => {
        const scoped = Array.from(doc.querySelectorAll('#b-form-submit button[type="submit"]'));
        const candidates = scoped.length ? scoped : Array.from(doc.querySelectorAll('button[type="submit"]'));
        const labelled = candidates.filter(el => !el.disabled && visibleOutsideHelper(el, doc) &&
          String(el.innerText || el.textContent || "").trim().toLowerCase() === "найти");
        return labelled.length === 1 && typeof labelled[0].click === "function" ? labelled[0] : null;
      };
      let button = null;
      while (now() <= deadline) {
        abortIfNeeded(signal);
        rejectPage();
        button = findButton();
        if (button) break;
        await sleep(pollIntervalMs);
      }
      if (!button) fail("search-button", "A unique visible KAD search button did not become ready before timeout");
      // Claim Find before dispatch, so a delayed reload or a stale document
      // cannot obtain a second attempt for this search.
      if (options.beforeSubmit) await options.beforeSubmit();
      abortIfNeeded(signal);
      rejectPage();
      if (button !== findButton() || button.isConnected === false)
        fail("search-button", "Search button changed before submission");
      if (!filterConfirmed()) fail("search-filter", "Case criterion changed before submission");
      const before = snapshot(doc);
      abortIfNeeded(signal);
      button.click();
      submitted = true;
      onProgress("submitted");

      const resultDeadline = now() + (options.resultTimeoutMs ?? timeoutMs);
      let lastState = "unchanged";
      while (now() <= resultDeadline) {
        abortIfNeeded(signal);
        rejectPage();
        const after = snapshot(doc);
        const changed = resultStateChanged(before, after);
        const exact = collectExactCaseLinks(doc, q);
        const fresh = new Set(exactFreshIds(before, after, q));
        const freshLinks = exact.links.filter(link => fresh.has(link.rowId));
        if (changed && !after.promptVisible && after.resultCount !== null) {
          if (after.resultCount === 0 && exact.exactRowIds.length === 0 && before.resultCount !== 0)
            return { state: "no-results", resultCount: 0, links: [] };
          if (after.resultCount > 0 && fresh.size > 0) {
            if (after.resultCount !== 1)
              return { state: "ambiguous", resultCount: after.resultCount, links: [] };
            if (exact.exactRowIds.length !== 1 || freshLinks.length !== 1 || exact.links.length !== 1)
              return { state: "ambiguous", resultCount: after.resultCount, links: [] };
            return { state: "matched", resultCount: after.resultCount, links: freshLinks };
          }
          lastState = "changed-incomplete";
        }
        await sleep(pollIntervalMs);
      }
      fail("timeout", lastState === "unchanged"
        ? "KAD result state did not change before timeout"
        : "KAD did not show a fresh exact result with a completed visible count before timeout");
    } finally { monitor.dispose(); }
  }

  function pageCard(doc, caseNumber) {
    const href = doc.location?.href || doc.URL || "";
    const canonical = validateCardUrl(href);
    if (canonical) return canonical;
    // Number URLs do not redirect. Resolve the ID from the card's own
    // controls, independently of any PDF being considered for import.
    const protocol = globalThis.SroKadProtocol;
    if (!protocol || href !== protocol.numberURL(caseNumber)) return null;
    const ids = new Set();
    for (const link of doc.querySelectorAll('a[href*="/PrintCard/"], a[href*="/Calendar/CalendarExport?"]')) {
      try {
        const url = protocol.kadURL(link.href);
        const print = /^\/PrintCard\/([^/]+)$/i.exec(url.pathname);
        const calendar = url.pathname === "/Calendar/CalendarExport";
        if (!print && !calendar) continue;
        const values = print ? [print[1]] : url.searchParams.getAll("caseId");
        if (values.length !== 1) return null;
        const card = validateCardUrl("https://kad.arbitr.ru/Card/" + values[0]);
        if (!card || card.cardId !== values[0].toLowerCase()) return null;
        ids.add(card.cardId);
      } catch { return null; }
    }
    return ids.size === 1 ? validateCardUrl("https://kad.arbitr.ru/Card/" + [...ids][0]) : null;
  }

  function cardIdentity(doc, caseNumber) {
    const card = pageCard(doc, caseNumber);
    if (!card) return { ok: false, card: null };
    const q = normalizeCase(caseNumber);
    const titleMatches = normalizeCase(doc.title || "") === q;
    const headerMatches = Array.from(doc.querySelectorAll("h1, h2, h3, h4, [role=heading]"))
      .filter(node => visibleOutsideHelper(node, doc)).some(node => caseTokens(node.innerText).includes(q));
    const chronologyMatches = Array.from(doc.querySelectorAll(".b-case-instance-number"))
      .some(node => visibleOutsideHelper(node, doc) && normalizeCase(String(node.innerText || node.textContent || "").trim()) === q);
    return { ok: titleMatches && (headerMatches || chronologyMatches), card, titleMatches, headerMatches, chronologyMatches };
  }

  function parseChronologyDate(value) {
    const match = /^(\d{2})\.(\d{2})\.([1-9]\d{3})$/.exec(String(value || '').trim());
    if (!match) return null;
    const iso = `${match[3]}-${match[2]}-${match[1]}`;
    const date = new Date(iso + 'T00:00:00Z');
    return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === iso ? iso : null;
  }

  function candidateActDate(anchor) {
    const row = anchor.closest?.('.js-chrono-item');
    return row ? chronologyEventDate(row) : null;
  }

  function chronologyEventDate(row) {
    const raw = row.getAttribute('data-date');
    const label = row.querySelector('.case-date');
    const text = String(label?.innerText || label?.textContent || '').trim();
    const fromAttribute = parseChronologyDate(raw), fromText = parseChronologyDate(text);
    if ((raw && !fromAttribute) || (text && !fromText) || (fromAttribute && fromText && fromAttribute !== fromText)) return null;
    return fromAttribute || fromText;
  }

  function collectPdfCandidates(doc, caseNumber, cardUrl, scope = doc, headers = []) {
    const identity = cardIdentity(doc, caseNumber);
    const supplied = validateCardUrl(cardUrl);
    if (!identity.ok || !supplied || identity.card.cardId !== supplied.cardId) return [];
    const candidates = [];
    const seen = new Set();
    const uuid = supplied.cardId.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const pdfPath = new RegExp(`^/Kad/PdfDocument/${uuid}/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/[^/]+\\.pdf$`, "i");
    const roots = Array.isArray(scope) ? scope : [scope];
    const anchors = new Map(roots.flatMap(root => Array.from(root?.querySelectorAll?.("a") || []))
      .map(anchor => [anchor, null]));
    for (const header of headers) {
      const links = Array.from(header.querySelectorAll('.b-case-result > a')).filter(link => visibleOutsideHelper(link, doc));
      const dates = Array.from(header.querySelectorAll('.b-reg-date')).filter(date => visibleOutsideHelper(date, doc));
      if (links.length !== 1 || dates.length !== 1) continue;
      const date = parseChronologyDate(dates[0].innerText ?? dates[0].textContent);
      if (date) anchors.set(links[0], date);
    }
    for (const [anchor, headerDate] of anchors) {
      if (!visibleOutsideHelper(anchor, doc)) continue;
      const rawHref = anchor.getAttribute("href") || anchor.href || "";
      const href = anchor.href || rawHref;
      let url;
      try { url = new URL(href, doc.location.href); } catch (_) { continue; }
      if (url.protocol !== "https:" || url.hostname.toLowerCase() !== "kad.arbitr.ru" || (url.port && url.port !== "443") || url.username || url.password || rawAuthorityHasUserInfo(rawHref) || url.search || url.hash || !pdfPath.test(url.pathname)) continue;
      // The header can describe dates other than the act. Require the exact
      // docket and date in the same official PDF's filename before offering it.
      if (headerDate) {
        const filename = url.pathname.split('/').pop();
        const prefix = `${normalizeCase(caseNumber).replace('/', '-')}_${headerDate.replaceAll('-', '')}_`;
        if (!normalizeCase(filename).startsWith(prefix)) continue;
      }
      const actDate = headerDate || candidateActDate(anchor);
      if (seen.has(url.href)) {
        const prior = candidates.find(item => item.href === url.href);
        if ((prior.actDate || null) !== actDate) delete prior.actDate;
        continue;
      }
      const label = String(anchor.innerText || anchor.textContent || anchor.getAttribute("aria-label") || "").trim();
      if (!label) fail("candidate-label-missing", "A visible PDF candidate has no readable label");
      if (label.length > 2000) fail("candidate-label-too-long", "A PDF candidate label exceeds the supported size");
      seen.add(url.href);
      candidates.push({ href: url.href, label, ...(actDate ? {actDate} : {}), cardUrl: identity.card.href, cardId: identity.card.cardId });
      if (candidates.length > 100) fail("candidate-limit", "More than 100 visible PDF candidates were found");
    }
    return candidates;
  }

  function chronologySections(doc, caseNumber) {
    const q = normalizeCase(caseNumber);
    return Array.from(doc.querySelectorAll(".b-chrono-item-header"))
      .filter(header => visibleOutsideHelper(header, doc))
      .filter(header => {
        const numbers = Array.from(header.querySelectorAll(".b-case-instance-number"))
          .filter(node => visibleOutsideHelper(node, doc));
        return numbers.length === 1 && normalizeCase(numbers[0].innerText ?? numbers[0].textContent) === q;
      })
      .map(header => ({
        header,
        toggle: header.querySelector(".b-collapse.js-collapse") || header.querySelector(".b-collapse"),
        items: header.nextElementSibling?.matches?.(".js-chrono-items-container") ||
          header.nextElementSibling?.classList?.contains("js-chrono-items-container") ? header.nextElementSibling : null,
        expanded: header.classList?.contains("b-chrono-item-header-expanded") ??
          /(?:^|\s)b-chrono-item-header-expanded(?:\s|$)/.test(String(header.className || header.getAttribute?.("class") || "")),
      }));
  }

  function collectOpenChronologyCandidates(doc, caseNumber, cardUrl, sections = chronologySections(doc, caseNumber)) {
    if (!sections.length || sections.some(section => !section.expanded || !visibleOutsideHelper(section.items, doc))) return null;
    // A visible pager can precede its rows. Another instance's PDF (or a
    // persistent result link) must not make a partial inventory look ready.
    if (sections.some(section => visiblePagers(doc, section).length && !chronologyRows(doc, section).length)) return null;
    return collectPdfCandidates(doc, caseNumber, cardUrl,
      sections.map(section => section.items), sections.map(section => section.header));
  }

  function visiblePagers(doc, section) {
    return Array.from(section.items.querySelectorAll('.js-chrono-pagination'))
      .filter(node => visibleOutsideHelper(node, doc));
  }

  function chronologyPage(doc, sections) {
    // The selection receipt binds only one page number. Never choose between pagers.
    const pagers = sections.flatMap(section => visiblePagers(doc, section).map(pager => ({section, pager})));
    if (pagers.length !== 1) return null;
    const {section, pager} = pagers[0];
    const controls = Array.from(pager.querySelectorAll('.js-chrono-pagination-pager-item[data-page_num]'))
      .filter(node => visibleOutsideHelper(node, doc)
        && (node.innerText ?? node.textContent)?.trim() === node.getAttribute('data-page_num'));
    const active = controls.filter(node => node.classList.contains('js-chrono-pagination-pager-item--active'));
    const page = active.length === 1 ? active[0].getAttribute('data-page_num') : null;
    if (!/^[1-9]\d{0,3}$/.test(page || '')) return null;
    const next = controls.filter(node => node.getAttribute('data-page_num') === String(Number(page) + 1)
      && !node.disabled && node.getAttribute('aria-disabled') !== 'true' && typeof node.click === 'function');
    return {section, number: Number(page), next: next.length === 1 ? next[0] : null};
  }

  function chronologyRows(doc, section) {
    return Array.from(section.items.querySelectorAll('.js-chrono-items-wrapper .js-chrono-item'))
      .filter(node => visibleOutsideHelper(node, doc));
  }

  function currentChronologyPage(doc, caseNumber, sections = chronologySections(doc, caseNumber)) {
    if (sections.some(section => !section.expanded || !visibleOutsideHelper(section.items, doc))) return null;
    return chronologyPage(doc, sections)?.number ?? null;
  }

  async function runCard(doc, caseNumber, options = {}) {
    const q = normalizeCase(caseNumber);
    if (!/^А\d+-\d+\/\d{4}$/.test(q)) fail("invalid-case", "Case number format is not supported");
    const { signal, requestedDate, timeoutMs = 15000, pollIntervalMs = 250, sleep = pause, now = () => Date.now(), cardUrl = doc.location?.href || doc.URL, settleMs = 2000, candidateSettleMs = 750 } = options;
    let parsedCard = validateCardUrl(cardUrl);
    if (!parsedCard && cardUrl !== globalThis.SroKadProtocol?.numberURL(q)) fail("invalid-card-url", "Current page is not a public KAD card URL");
    const monitor = installScriptErrorMonitor(doc.defaultView);
    try {
      const clicked = new WeakSet();
      let didClick = false;
      let identityVerified = false;
      let inventorySignature = null, inventorySince = now();
      let pageTransition = null, pagesAdvanced = 0;
      const deadline = now() + timeoutMs;
      await waitForPageReady(doc, monitor, {signal, deadline, now, sleep, pollIntervalMs, settleMs});
      while (now() <= deadline) {
        abortIfNeeded(signal);
        const classification = inspectPage(doc, monitor.getErrors());
        if (classification.state !== "ok") fail(classification.state, `KAD page state: ${classification.state}`);
        const identity = cardIdentity(doc, q);
        if (!parsedCard && (doc.location?.href || doc.URL) === cardUrl) parsedCard = identity.card;
        if (!parsedCard || identity.card?.cardId !== parsedCard.cardId) fail("card-identity", "KAD card URL changed during verification");
        if (identity.ok) {
          identityVerified = true;
          const all = chronologySections(doc, q);
          if (all.length) {
            const closed = all.filter(section => !section.expanded);
            const sections = options.selective ? all.filter(section => section.expanded) : all;
            const expand = section => {
              if (!section?.toggle || clicked.has(section.toggle) || typeof section.toggle.click !== "function") return;
              clicked.add(section.toggle);
              didClick = true;
              inventorySignature = null;
              section.toggle.click();
            };
            if (!options.selective) closed.forEach(expand);
            else if (!sections.length) expand(closed[0]);
            const candidates = collectOpenChronologyCandidates(doc, q, parsedCard.href, sections);
            if (candidates) {
              const page = chronologyPage(doc, sections);
              const events = page ? chronologyRows(doc, page.section) : [];
              const rows = events.map(node => JSON.stringify([
                node.getAttribute('data-id'), node.getAttribute('data-date'), node.innerText ?? node.textContent,
              ]));
              if (pageTransition && (page?.number !== pageTransition.expected
                  || page.section.header !== pageTransition.header
                  || rows.some(row => pageTransition.previousRows.has(row)))) {
                inventorySignature = null;
                await sleep(pollIntervalMs);
                continue;
              }
              const signature = JSON.stringify([rows, candidates.map(item => `${item.href}|${item.actDate || ""}`).sort()]);
              if (signature !== inventorySignature) { inventorySignature = signature; inventorySince = now(); }
              if (now() - inventorySince >= candidateSettleMs) {
                // Without a date only skip fully loaded pages with no visible PDF.
                const needOlder = requestedDate
                  ? !candidates.some(item => item.actDate === requestedDate) && events.every(event => {
                      const date = chronologyEventDate(event);
                      return date && date > requestedDate;
                    })
                  : !candidates.length;
                const canAdvance = page?.next && events.length && pagesAdvanced < 3 && needOlder;
                if (canAdvance) {
                  pageTransition = {header: page.section.header, expected: page.number + 1, previousRows: new Set(rows)};
                  pagesAdvanced += 1;
                  didClick = true;
                  page.next.click();
                } else if (options.selective && closed.length && (!candidates.length ||
                    (requestedDate && !candidates.some(item => item.actDate === requestedDate)) ||
                    (options.inspectSingle && candidates.length === 1))) {
                  pageTransition = null;
                  expand(closed[0]);
                } else if (candidates.length) {
                  return { ...(closed.length ? {moreInstances: true} : {}), state: "candidates", cardUrl: parsedCard.href, cardId: parsedCard.cardId, candidates, inventoryComplete: false, selectionRequired: true,
                    ...(page ? {chronologyPage: page.number} : {}) };
                }
              }
            } else { inventorySignature = null; }
          }
        }
        await sleep(pollIntervalMs);
      }
      fail(didClick ? "documents-timeout" : identityVerified ? "card-chronology" : "card-identity", didClick
        ? "KAD chronology was expanded but no visible public PDF candidates appeared before timeout"
        : "KAD card identity or matching chronology section did not verify before timeout");
    } finally { monitor.dispose(); }
  }

  return { KadAutomationError, normalizeCase, validateCardUrl, inspectPage, installScriptErrorMonitor,
    snapshot, resultStateChanged, exactFreshIds, collectExactCaseLinks, collectPdfCandidates,
    chronologySections, collectOpenChronologyCandidates, currentChronologyPage, searchControls, runSearch, runCard };
});
