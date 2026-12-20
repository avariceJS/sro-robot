/* Job metadata only. No document content, cookies or external services. */
(() => {
  const CASE = /^[АA]\d{1,3}-\d+\/\d{4}$/i;
  const UUID = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
  const CHALLENGE_MARKERS = [
    'captcha', 'ddos.guard', 'ddos-guard', 'js.challenge', 'challenge-platform',
    '__js_p_', 'qrator', 'access denied', 'request blocked', 'request denied', 'forbidden', 'unauthorized',
  ];

  function accessMarker(lower) {
    return CHALLENGE_MARKERS.some(marker => lower.includes(marker));
  }
  function normalizeCase(value) {
    if (typeof value !== 'string') throw new Error('invalid_case');
    const result = value.trim().toUpperCase().replace(/^A/, 'А');
    if (!CASE.test(result) || result.length > 64) throw new Error('invalid_case');
    return result;
  }
  function kadURL(value) {
    if (typeof value !== 'string' || value.length > 2048 || /[\s\\]/u.test(value)) throw new Error('invalid_url');
    const url = new URL(value);
    if (url.origin !== 'https://kad.arbitr.ru' || url.username || url.password) throw new Error('invalid_url');
    return url;
  }
  function numberURL(value) {
    // The docket grammar allows a single year separator. Do not send Office
    // request IDs, dates or other workflow state to the public site.
    return 'https://kad.arbitr.ru/Card?number=' + encodeURI(normalizeCase(value));
  }
  function cardURL(value) {
    const url = kadURL(value);
    if (!new RegExp(`^/Card/${UUID}$`, 'i').test(url.pathname) || url.search || url.hash) throw new Error('invalid_card');
    return url.href;
  }
  function documentURL(value, card) {
    const url = kadURL(value);
    const cardId = new URL(cardURL(card)).pathname.split('/')[2];
    if (!new RegExp(`^/Kad/PdfDocument/${cardId}/${UUID}/[^/]+\\.pdf$`, 'i').test(url.pathname) ||
        url.search || url.hash) throw new Error('invalid_pdf');
    return url.href;
  }
  function requestId(value) {
    if (typeof value !== 'string' || !new RegExp(`^${UUID}$`, 'i').test(value)) throw new Error('invalid_request');
    return value;
  }
  function actDate(value) {
    if (value == null || value === '') return null;
    if (typeof value !== 'string' || !/^[1-9]\d{3}-\d{2}-\d{2}$/.test(value)) throw new Error('invalid_act_date');
    const date = new Date(value + 'T00:00:00Z');
    if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== value) throw new Error('invalid_act_date');
    return value;
  }
  function automaticDocument(candidates, requestedDate) {
    const date = actDate(requestedDate);
    if (date && candidates.some(item => !actDate(item.actDate))) return {error: 'document_date_missing'};
    const matches = date ? candidates.filter(item => item.actDate === date) : candidates;
    if (!matches.length) return {error: 'document_date_not_found'};
    if (matches.length !== 1) return {error: date ? 'ambiguous_document_date' : 'ambiguous_documents'};
    return {candidate: matches[0], reason: date ? 'unique_act_date' : 'only_visible_document'};
  }
  function inspectSingle(job) {
    return !job.moreInstances && job.inspectSingle === true && !!job.bridge && !job.actDate &&
      job.candidateInventoryComplete === false && job.candidates?.length === 1;
  }
  function documentSelection(candidates, requestedDate, selectedUrl, automatic, verifyPrintedDate = false) {
    if (automatic) {
      const automaticChoice = automaticDocument(candidates, requestedDate);
      if (automaticChoice.error || automaticChoice.candidate.url !== selectedUrl)
        return {error: 'invalid_auto_selection'};
      return {...automaticChoice, automatic: true};
    }
    const candidate = candidates.find(item => item.url === selectedUrl);
    if (!candidate) return {error: 'invalid_selection'};
    if (requestedDate && candidate.actDate !== requestedDate) {
      if (verifyPrintedDate !== true || candidates.some(item => item.actDate === requestedDate))
        return {error: 'invalid_selection'};
      return {candidate, reason: 'employee_selected_for_pdf_date_check', automatic: false};
    }
    return {candidate, reason: 'employee_selected_visible_document', automatic: false};
  }
  function launchURL(number, id, requestedDate) {
    const params = new URLSearchParams({sro_robot: '1', case: normalizeCase(number), run: requestId(id)});
    const date = actDate(requestedDate);
    if (date) params.set('act_date', date);
    return 'https://kad.arbitr.ru/#' + params;
  }
  globalThis.SroKadProtocol = {accessMarker, normalizeCase, kadURL, numberURL, cardURL, documentURL, requestId, actDate, automaticDocument, inspectSingle, documentSelection, launchURL};
})();
