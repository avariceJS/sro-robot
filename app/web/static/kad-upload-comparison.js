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

  const search = document.getElementById("kad-browser-search");
  if (search) {
    // Older installed helpers emit this event after a failed PDF transfer.
    // Hand off only the comparison request, never KAD provenance or a file.
    function handoff(docket, date) {
      const target = new URL("/debtors/intake?registry=mixed", location.origin);
      const registry = new URL(location.href).searchParams.get("registry");
      if (["persons", "organizations", "assignments"].includes(registry)) target.searchParams.set("return_registry", registry);
      if (docket) {
        try {
          const operation = crypto.randomUUID();
          sessionStorage.setItem(key, JSON.stringify({employee: search.dataset.kadEmployee, docket, date, operation}));
          target.searchParams.set("retry_kad_upload", operation);
        } catch { /* General upload still works without comparison. */ }
      }
      location.assign(target.pathname + target.search + "#document-upload");
    }
    window.addEventListener("sro:kad-manual-upload", (event) => {
      let context;
      try { context = JSON.parse(event.detail); } catch { return; }
      if (context?.employee !== search.dataset.kadEmployee || typeof context.docket !== "string"
          || typeof context.date !== "string") return;
      handoff(caseNumber(context.docket), actDate(context.date));
    });
    const general = document.querySelector('.app-nav-link[href*="registry=mixed"]');
    general?.addEventListener("click", event => {
      if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
      const docket = caseNumber(search.elements.case_number.value);
      if (!docket || search.closest('[role="tabpanel"]')?.hidden) return;
      event.preventDefault();
      handoff(docket, actDate(search.elements.act_date.value));
    });
    return;
  }
  const upload = document.getElementById("document-upload-form");
  if (upload) {
    const url = new URL(location.href);
    const operation = url.searchParams.get("retry_kad_upload");
    if (!operation) return;
    const request = storedRequest(upload.dataset.employee, operation);
    url.searchParams.delete("retry_kad_upload");
    history.replaceState(history.state, "", url.pathname + url.search);
    if (!request) return;
    const info = document.getElementById("kad-upload-request");
    const reset = document.createElement("a");
    reset.href = "/debtors/intake?registry=mixed";
    reset.textContent = "Сбросить";
    info.append(["Сравнить PDF с запросом КАД", request.docket, request.date.split("-").reverse().join(".")]
      .filter(Boolean).join(" · ") + " ", reset);
    info.hidden = false;
    window.addEventListener("sro:mixed-upload-accepted", event => {
      const accepted = event.detail?.operation_id;
      info.hidden = true;
      if (!Number.isSafeInteger(accepted) || accepted <= 0) return;
      try { sessionStorage.setItem(key, JSON.stringify({ ...request, operation: String(accepted) })); }
      catch { /* Comparison is optional when browser storage is blocked. */ }
    }, {once: true});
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
