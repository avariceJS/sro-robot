(() => {
  // This is the employee's request for comparison, never source provenance.
  const key = "sro-kad-upload-comparison-v1";
  const caseNumber = (value) => {
    const normalized = value.trim().replace(/\s+/gu, "").toUpperCase()
      .replace(/^№/, "").replace(/^A/, "А").replace(/[‐‑‒–—−]/gu, "-");
    return normalized.length <= 64 && /^А\d{1,3}-\d+\/\d{4}$/.test(normalized) ? normalized : "";
  };
  const actDate = (value) => {
    const text = value.trim();
    const parts = /^(\d{1,2})\.(\d{1,2})\.(\d{4})$/.exec(text);
    if (parts) return `${parts[3]}-${parts[2].padStart(2, "0")}-${parts[1].padStart(2, "0")}`;
    return /^\d{4}-\d{2}-\d{2}$/.test(text) ? text : "";
  };
  function storedRequest(employee, operation) {
    if (!employee || !operation) return null;
    let request;
    try { request = JSON.parse(sessionStorage.getItem(key) || "null"); }
    catch { return null; }
    if (request?.employee !== employee || request.operation !== operation
        || typeof request.docket !== "string" || typeof request.date !== "string") return null;
    const docket = caseNumber(request.docket);
    const date = actDate(request.date);
    return docket || date ? { docket, date, employee } : null;
  }

  const fallback = document.getElementById("kad-manual-upload");
  if (fallback) {
    const search = document.getElementById("kad-browser-search");
    const upload = document.getElementById("document-upload-form");
    const input = upload.querySelector('input[type="file"]');
    const url = new URL(location.href);
    const retryOperation = url.searchParams.get("retry_kad_upload");
    let request = storedRequest(fallback.dataset.employee, retryOperation);
    if (retryOperation !== null) {
      url.searchParams.delete("retry_kad_upload");
      history.replaceState(history.state, "", url.pathname + url.search + url.hash);
    }
    if (request) {
      search.elements.case_number.value = request.docket;
      search.elements.act_date.value = request.date;
    }
    fallback.addEventListener("click", (event) => {
      if (event.defaultPrevented) return;
      const docket = caseNumber(search.elements.case_number.value);
      const date = actDate(search.elements.act_date.value);
      request = docket || date ? { docket, date, employee: fallback.dataset.employee } : null;
    });
    window.addEventListener("sro:kad-manual-upload", (event) => {
      let context;
      try { context = JSON.parse(event.detail); } catch { return; }
      if (context?.employee !== fallback.dataset.employee || typeof context.docket !== "string"
          || typeof context.date !== "string") return;
      const docket = caseNumber(context.docket);
      const date = actDate(context.date);
      if (docket) request = { docket, date, employee: context.employee };
    });
    upload.addEventListener("submit", () => {
      if (input.files.length !== 1 || !/\.pdf$/i.test(input.files[0].name)) request = null;
    }, true);
    window.addEventListener("sro:mixed-upload-accepted", (event) => {
      const operation = event.detail?.operation_id;
      if (request && Number.isSafeInteger(operation) && operation > 0) {
        try { sessionStorage.setItem(key, JSON.stringify({ ...request, operation: String(operation) })); }
        catch { /* Comparison is optional when browser storage is blocked. */ }
      }
      request = null;
    });
    return;
  }

  const notice = document.getElementById("kad-upload-comparison");
  if (!notice) return;
  const request = storedRequest(notice.dataset.employee, notice.dataset.operation);
  if (!request) return;
  const { docket, date } = request;
  notice.querySelector("[data-requested]").textContent = ["Запрос КАД", docket, date.split("-").reverse().join(".")]
    .filter(Boolean).join(" · ");
  const form = document.getElementById("review-form");
  if (form && notice.hasAttribute("data-fields-ready")) {
    const fields = [
      { expected: docket, actual: caseNumber(form.elements.case_number?.value || ""), label: "номер дела" },
      { expected: date, actual: actDate(form.elements.doc_date?.value || ""), label: "дату акта" },
    ].filter(({ expected }) => expected);
    const check = fields.filter(({ expected, actual }) => expected !== actual);
    const result = notice.querySelector("[data-comparison-result]");
    result.textContent = check.length
      ? `Сверьте ${check.map(({ label }) => label).join(" и ")} по оригиналу.`
      : "Реквизиты в полях совпадают с запросом.";
    result.classList.toggle("field-warning", check.length > 0);
    result.classList.toggle("muted", check.length === 0);
    notice.querySelector("[data-comparison-recovery]").hidden = check.length === 0;
  }
  notice.hidden = false;
})();
