/* Local owner feedback. Source values never become HTML or independent gold. */
(function (root) {
  "use strict";
  const FIELDS = [
    ["last_name", "Фамилия"], ["first_name", "Имя"], ["middle_name", "Отчество"], ["fio_raw", "Исходное ФИО из документа"], ["inn", "ИНН"], ["snils", "СНИЛС"],
    ["address", "Полный адрес, включая квартиру"], ["address_kind", "Тип адреса"],
    ["case_number", "Номер дела"], ["doc_date", "Дата судебного акта"], ["court", "Суд"],
    ["entity_kind", "Тип должника"], ["legal_name", "Наименование должника"],
    ["short_name", "Краткое наименование"], ["legal_form", "Организационно-правовая форма"],
    ["debtor_name", "ФИО ИП"], ["ogrn", "ОГРН"], ["ogrnip", "ОГРНИП"],
    ["kpp", "КПП"], ["doc_type", "Вид судебного акта"]
  ];
  const COMMON_FIELDS = ["case_number", "doc_date", "court", "doc_type"];
  const APPOINTMENT_LABELS = { case_number: "Номер дела", court: "Арбитражный суд", doc_date: "Дата судебного акта",
    applicant: "Заявитель", debtor_name: "Должник", hearing_date: "Дата следующего судебного заседания",
    practitioner: "Арбитражный управляющий" };
  const KIND_FIELDS = {
    person: ["last_name", "first_name", "middle_name", "inn", "snils", "address", "address_kind"],
    legal_entity: ["legal_name", "short_name", "legal_form", "inn", "ogrn", "kpp", "address", "address_kind"],
    sole_proprietor: ["debtor_name", "inn", "ogrnip", "address", "address_kind"],
    unknown: []
  };
  const ROLE_LABELS = { debtor: "Должник", defendant: "Ответчик", plaintiff: "Истец", applicant: "Заявитель", interested_party: "Заинтересованное лицо" };
  const ROLE_GENITIVES = { debtor: "должника", defendant: "ответчика", plaintiff: "истца", applicant: "заявителя", interested_party: "заинтересованного лица" };
  function subjectInfo(doc, selectedCandidateId = null) {
    const projection = doc.review_projection || {};
    const candidate = selectedCandidateId && (projection.candidates || []).find((item) => item.id === selectedCandidateId);
    const sourceRole = selectedCandidateId ? candidate && candidate.role : projection.subject_role;
    const role = Object.hasOwn(ROLE_LABELS, sourceRole) ? sourceRole : null;
    return { role, label: role ? ROLE_LABELS[role] : candidate || (!selectedCandidateId && projection.selected_candidate_id) ? "Роль участника не подтверждена" : "Участник не выбран",
      selected: selectedCandidateId ? Boolean(candidate) : Boolean(projection.selected_candidate_id || role), isDebtor: role === "debtor",
      warning: selectedCandidateId && !candidate ? "Сохранённый выбор участника относится к другой версии результата. Сверьте документ и выберите участника заново." : (candidate && (candidate.role_warning || candidate.warning)) || projection.subject_warning || "Сверьте роль и принадлежность реквизитов выбранного участника по оригиналу.",
      roleLocation: selectedCandidateId ? candidate && candidate.role_location : projection.subject_role_location };
  }
  function fieldTitle(key, subject) {
    const owner = ROLE_GENITIVES[subject.role] || "участника";
    if (key === "entity_kind") return subject.isDebtor ? "Тип должника" : "Тип участника";
    if (key === "fio_raw") return "Исходное ФИО из документа";
    if (key === "last_name") return "Фамилия " + owner;
    if (key === "first_name") return "Имя " + owner;
    if (key === "middle_name") return "Отчество " + owner;
    if (key === "legal_name") return "Полное наименование " + owner;
    if (key === "short_name") return "Сокращённое наименование из документа";
    if (key === "debtor_name") return "ФИО индивидуального предпринимателя";
    if (key === "legal_form") return "Организационно-правовая форма (ОПФ)";
    return FIELDS.find(([name]) => name === key)[1];
  }
  const DISPLAY_ORDER = ["entity_kind", "last_name", "first_name", "middle_name", "fio_raw", "legal_name", "debtor_name", "short_name", "legal_form", "inn", "snils", "ogrn", "ogrnip", "kpp", "address", "address_kind", ...COMMON_FIELDS];
  function canonicalKind(value) {
    const kind = stringValue(value);
    return ["person", "legal_entity", "sole_proprietor"].includes(kind) ? kind : "unknown";
  }
  function reviewFields(doc) { return (doc.review_projection && doc.review_projection.fields) || doc.fields || doc.original_fields || {}; }
  function visibleFields(kind, showAll = false) {
    if (showAll) return FIELDS.map(([key]) => key);
    const selected = new Set(["entity_kind", ...(KIND_FIELDS[canonicalKind(kind)] || []), ...COMMON_FIELDS]);
    return FIELDS.map(([key]) => key).filter((key) => selected.has(key));
  }
  const STATUS_KEYS = ["downloading", "processing", "pending_review", "approved", "rejected", "error", "total"];
  const PENDING_KEY = "sro-local-review-pending-v1" + (root.location && new URLSearchParams(root.location.search).get("queue") === "appointments" ? "-appointments" : "");
  const stringValue = (field) => {
    const value = field && typeof field === "object" ? field.value : field;
    return value == null ? "" : String(value);
  };
  function correctedFields(original, values) {
    const result = {};
    for (const [key] of FIELDS) {
      const value = String(values[key] == null ? "" : values[key]);
      if (key === "entity_kind" ? canonicalKind(value) !== canonicalKind(original[key]) : value !== stringValue(original[key])) result[key] = key === "entity_kind" && canonicalKind(value) === "unknown" ? null : value;
    }
    return result;
  }
  function candidateDraft(candidate, current) {
    const result = { ...current };
    for (const [key] of FIELDS) {
      if (COMMON_FIELDS.includes(key)) continue;
      result[key] = key === "entity_kind" ? canonicalKind(candidate.entity_kind || (candidate.fields || {})[key]) : stringValue((candidate.fields || {})[key]);
    }
    return result;
  }
  function makePayload(doc, values, incorrect, comment, decision, actionId, options = {}) {
    if (!doc || !["approved", "rejected"].includes(decision)) throw new Error("invalid_review");
    if (!/^[0-9a-f]{64}$/.test(doc.snapshot_sha256 || "")) throw new Error("review_version_unavailable");
    const corrections = correctedFields(reviewFields(doc), values);
    const names = FIELDS.map(([key]) => key).filter((key) => incorrect.includes(key) || key in corrections);
    if (decision === "approved" && (names.length || String(comment).trim())) throw new Error("edited_card_requires_rejection");
    if (decision === "approved" && doc.review_projection && doc.review_projection.selection_required && !options.selectedCandidateId) throw new Error("subject_selection_required");
    if (decision === "rejected" && !names.length && !String(comment).trim()) throw new Error("rejection_reason_required");
    const reviewed = visibleFields(values.entity_kind, options.showAll === true);
    if (decision === "approved" && canonicalKind(values.entity_kind) === "unknown" && options.showAll !== true) throw new Error("entity_kind_required");
    if (names.some((key) => !reviewed.includes(key))) throw new Error("hidden_corrections_require_expansion");
    return { action_id: actionId, expected_revision: doc.revision, expected_snapshot_sha256: doc.snapshot_sha256, decision,
      corrected_fields: corrections, incorrect_fields: names, comment: String(comment), reviewed_fields: reviewed,
      ...(options.selectedCandidateId && decision === "rejected" ? { selected_candidate_id: options.selectedCandidateId } : {}) };
  }
  function makeVerdictPayload(doc, decision, actionId, reason = "", confirmRoleOnClick = false) {
    const reviewed = doc && doc.review_projection && doc.review_projection.applicable_fields;
    if (!doc || !Array.isArray(reviewed) || !["approved", "rejected"].includes(decision)) throw new Error("invalid_verdict");
    if (!/^[0-9a-f]{64}$/.test(doc.snapshot_sha256 || "")) throw new Error("review_version_unavailable");
    const comment = decision === "rejected" ? reason.trim() : "";
    const confirmDebtorRole = confirmRoleOnClick && decision === "approved" && doc.review_projection.manual_debtor_confirmation_allowed === true;
    if (decision === "approved" && doc.review_projection.approval_allowed === false && !confirmDebtorRole) throw new Error("appointment_evidence_incomplete");
    if (decision === "rejected" && !comment) throw new Error("rejection_reason_required");
    return { action_id: actionId, expected_revision: doc.revision, expected_snapshot_sha256: doc.snapshot_sha256,
      decision, reviewed_fields: [...reviewed], corrected_fields: {}, incorrect_fields: [], comment,
      ...(confirmDebtorRole ? { confirm_debtor_role: true } : {}) };
  }
  function shortcut(event) {
    if (event.isComposing || event.repeat || event.defaultPrevented) return null;
    if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key === "Enter") return event.shiftKey ? "reject" : "approve";
    if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && event.key === "ArrowRight") return "skip";
    return null;
  }
  function safeOriginalURL(value, docId, base) {
    const fallback = "/api/documents/" + encodeURIComponent(docId) + "/original";
    try {
      const origin = new URL(base);
      const url = new URL(value || fallback, origin);
      if (url.origin === origin.origin && url.pathname.startsWith("/api/documents/") && !url.username && !url.password) return url.pathname + url.search;
    } catch (_) { /* Fixed local fallback only. */ }
    return fallback;
  }
  function validPending(value) {
    return value && typeof value === "object" && typeof value.documentId === "string"
      && value.payload && typeof value.payload.action_id === "string"
      && ["approved", "rejected"].includes(value.payload.decision)
      && value.payload.corrected_fields && typeof value.payload.corrected_fields === "object"
      && Array.isArray(value.payload.incorrect_fields);
  }
  const exports = { FIELDS, COMMON_FIELDS, KIND_FIELDS, APPOINTMENT_LABELS, ROLE_LABELS, subjectInfo, fieldTitle, STATUS_KEYS, canonicalKind, reviewFields, visibleFields, candidateDraft, stringValue, correctedFields, makePayload, makeVerdictPayload, shortcut, safeOriginalURL, validPending };
  if (typeof module !== "undefined" && module.exports) module.exports = exports;
  root.SROLocalReview = exports;
  if (!root.document) return;

  const document = root.document;
  const byId = (id) => document.getElementById(id);
  const appointmentQueue = new URLSearchParams(root.location.search).get("queue") === "appointments";
  const verdictMode = document.body.dataset.reviewMode === "verdict" || appointmentQueue;
  if (verdictMode) document.body.classList.add("verdict-mode");
  function queuePath(path) { return appointmentQueue ? path + (path.includes("?") ? "&" : "?") + "queue=appointments" : path; }
  const state = { current: null, inputs: {}, checks: {}, rows: {}, busy: false, conflict: false,
    showAll: false, selectedCandidateId: null, pending: null, page: 1, zoom: 100, previewRetry: 0, originalURL: "", rejectionOpen: false, polling: false, loading: false, statsEpoch: 0 };
  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
  }
  function message(text, error = false) {
    byId("notice").textContent = text;
    byId("notice").hidden = !text;
    byId("notice").classList.toggle("error", error);
  }
  function connection(online) {
    byId("connection-dot").classList.toggle("online", online);
    byId("connection-label").textContent = online ? "Очередь обновляется автоматически" : "Нет связи с локальным сервером";
  }
  function updateStats(stats) {
    for (const key of STATUS_KEYS) {
      const value = Number(stats && stats[key]);
      byId("count-" + key).textContent = Number.isFinite(value) && value >= 0 ? String(value) : "—";
    }
  }
  async function request(path, options = {}) {
    let response;
    try { response = await root.fetch(path, { credentials: "same-origin", cache: "no-store", ...options }); }
    catch (_) { connection(false); throw new Error("network_unavailable"); }
    if (response.status === 401 || response.status === 403) throw new Error("session_unavailable");
    if (!response.ok) { const error = new Error(response.status === 409 ? "review_conflict" : "request_failed"); error.status = response.status; throw error; }
    connection(true);
    return response.json();
  }
  function formValues() { return Object.fromEntries(FIELDS.map(([key]) => [key, state.inputs[key] ? state.inputs[key].value : ""])); }
  function wrongFields() { return FIELDS.map(([key]) => key).filter((key) => state.checks[key] && state.checks[key].checked); }
  function hasEdits() {
    return state.current && (byId("review-comment").value.trim().length > 0 || (!verdictMode &&
      (Object.keys(correctedFields(reviewFields(state.current), formValues())).length > 0 || wrongFields().length > 0)));
  }
  function updateButtons() {
    const enabled = Boolean(state.current) && !state.busy && !state.conflict && !state.pending;
    byId("approve").disabled = !enabled;
    byId("reject").disabled = !enabled;
    byId("skip").disabled = !enabled;
    byId("reject").textContent = state.rejectionOpen ? "Сохранить отклонение →" : "✕ Неправильно";
    for (const [key] of FIELDS) {
      if (state.inputs[key]) { state.inputs[key].readOnly = state.busy || Boolean(state.pending) || state.conflict; if (key === "entity_kind") state.inputs[key].disabled = state.busy || Boolean(state.pending) || state.conflict; }
      if (state.checks[key]) state.checks[key].disabled = state.busy || Boolean(state.pending) || state.conflict;
    }
    byId("show-all-fields").disabled = !state.current;
    byId("candidate-choice").disabled = state.busy || Boolean(state.pending) || state.conflict;
    byId("apply-candidate").disabled = state.busy || Boolean(state.pending) || state.conflict;
    byId("review-comment").readOnly = state.busy || Boolean(state.pending) || state.conflict;
    if (verdictMode) {
      byId("skip").hidden = true;
      const manualRole = state.current?.review_projection.manual_debtor_confirmation_allowed === true;
      byId("approve").disabled = !enabled || state.rejectionOpen || (!manualRole && state.current.review_projection.approval_allowed === false);
      byId("approve").textContent = manualRole ? "✓ Верно, роль сверена" : "✓ Верно";
      byId("reject").textContent = state.rejectionOpen ? "Сохранить отзыв" : "✕ Неверно";
      byId("cancel-rejection").hidden = !state.rejectionOpen;
      byId("cancel-rejection").disabled = !enabled;
      byId("conflict-next").textContent = "Очистить конфликт и перейти дальше";
      byId("shortcut-hints").textContent = manualRole ? "⌘ / Ctrl + Shift + Enter — неверно"
        : "⌘ / Ctrl + Enter — верно · + Shift — неверно";
    }
  }
  function changed(key) {
    const baseline = reviewFields(state.current)[key];
    const edited = key === "entity_kind" ? canonicalKind(state.inputs[key].value) !== canonicalKind(baseline) : state.inputs[key].value !== stringValue(baseline);
    if (edited) state.checks[key].checked = true;
    state.rows[key].classList.toggle("is-edited", edited);
    state.rows[key].classList.toggle("is-incorrect", state.checks[key].checked);
    state.rows[key].querySelector(".original-value").hidden = !edited;
    if (state.checks[key].checked) openRejection(false);
    if (key === "entity_kind") applyVisibility();
  }
  function openRejection(focus = true) {
    state.rejectionOpen = true;
    byId("rejection-panel").hidden = false;
    updateButtons();
    if (focus) { byId("rejection-panel").scrollIntoView({ block: "nearest", behavior: "smooth" }); byId("review-comment").focus(); }
  }
  function participant(title, items, note) {
    const node = element("div", "participant-item"); node.append(element("strong", "", title));
    for (const text of items.filter(Boolean)) node.append(element("p", "", text));
    if (note) node.append(element("small", "", note));
    byId("participants").append(node);
  }
  function renderSubject() {
    if (!state.current) { byId("subject-status").hidden = true; return; }
    const subject = subjectInfo(state.current, state.selectedCandidateId);
    byId("subject-status").hidden = false;
    byId("subject-role").textContent = "Роль в документе: " + subject.label;
    byId("review-heading").textContent = subject.role ? "Карточка участника: " + subject.label : subject.selected ? "Проверьте выбранного участника" : "Выберите участника по документу";
    byId("subject-warning").textContent = subject.warning;
    byId("subject-source").replaceChildren();
    const page = subject.roleLocation && (subject.roleLocation.source_page || subject.roleLocation.page);
    if (Number.isInteger(Number(page)) && Number(page) > 0) {
      const button = element("button", "field-page", "Роль указана на странице " + page); button.type = "button"; button.addEventListener("click", () => setPage(Number(page))); byId("subject-source").append(button);
    }
    for (const [key] of FIELDS) {
      const label = state.rows[key] && state.rows[key].querySelector(".field-label");
      const title = fieldTitle(key, subject);
      if (label) label.textContent = title;
      if (state.checks[key]) state.checks[key].setAttribute("aria-label", "Ошибка в поле: " + title);
    }
  }
  function renderParticipants(doc) {
    byId("participants").replaceChildren();
    const observed = doc.observed_pipeline || {};
    if (observed.applicant_evidence && observed.applicant_evidence.name) participant("Заявитель — сведения из документа", [observed.applicant_evidence.name], "Сверьте роль и принадлежность этих реквизитов по документу.");
    const participantLabels = { fio: "ФИО", last_name: "Фамилия", first_name: "Имя", middle_name: "Отчество", inn: "ИНН", snils: "СНИЛС", address: "Адрес", birth_date: "Дата рождения", birth_place: "Место рождения", entity_kind: "Тип участника", legal_name: "Организация", debtor_name: "ФИО ИП", ogrn: "ОГРН", ogrnip: "ОГРНИП", kpp: "КПП", short_name: "Краткое наименование", legal_form: "Организационно-правовая форма" };
    const candidates = (doc.review_projection && Array.isArray(doc.review_projection.candidates)) ? doc.review_projection.candidates : Array.isArray(observed.review_suggestions) ? observed.review_suggestions : [];
    for (const candidate of candidates.slice(0, 30)) {
      const values = candidate.fields || {};
      const lines = Object.entries(values).filter(([key]) => key in participantLabels)
        .map(([key, field]) => participantLabels[key] + ": " + stringValue(field));
      const role = Object.hasOwn(ROLE_LABELS, candidate.role) ? ROLE_LABELS[candidate.role] : "Участник: роль не подтверждена";
      participant(role + " — кандидат для сверки", lines, candidate.role_warning || candidate.warning || "Принадлежность реквизитов требует проверки по оригиналу.");
    }
    if (observed.review_suggestions_complete === false || candidates.length > 30) participant("Список кандидатов неполный", ["Других участников и их реквизиты проверьте по оригиналу."], "Отсутствие кандидата в этом списке не доказывает отсутствие участника.");
  }
  function applyVisibility() {
    if (!state.current || !state.inputs.entity_kind) return;
    const kind = canonicalKind(state.inputs.entity_kind.value);
    const visible = new Set(visibleFields(kind, state.showAll));
    let hiddenValues = 0, hiddenDrafts = 0;
    const corrections = correctedFields(reviewFields(state.current), formValues());
    for (const [key] of FIELDS) {
      state.rows[key].hidden = !visible.has(key);
      if (!visible.has(key) && stringValue(state.inputs[key].value)) hiddenValues += 1;
      if (!visible.has(key) && (key in corrections || state.checks[key].checked)) hiddenDrafts += 1;
    }
    byId("visible-field-count").textContent = visible.size + " из " + FIELDS.length + " полей";
    let guidance = kind === "unknown" ? (state.showAll ? "Тип участника не определён. Все поля открыты для ручной сверки; принадлежность данных и тип требуют отдельной проверки." : "Тип участника не определён. Выберите физическое лицо, организацию или ИП. Для неопределённого случая откройте все поля и сверьте их вручную.") : (state.showAll ? "Открыты все 20 полей для сверки. При принятии подтверждаются только поля выбранного типа участника; остальные остаются непроверенными." : "Показаны поля выбранного типа участника и реквизиты судебного акта.");
    if (!state.showAll && hiddenValues) guidance += " В остальных полях сохранено значений: " + hiddenValues + ". Они не будут подтверждены этой проверкой.";
    if (hiddenDrafts) guidance += " Есть исправления в скрытых полях: " + hiddenDrafts + ". Откройте все поля перед сохранением.";
    byId("classification-guidance").textContent = guidance;
    byId("show-all-fields").checked = state.showAll;
  }
  function renderCandidateChoices(doc) {
    const candidates = (doc.review_projection && doc.review_projection.candidates) || [];
    byId("candidate-choice").replaceChildren();
    const placeholder = element("option", "", "Выберите по оригиналу"); placeholder.value = ""; byId("candidate-choice").append(placeholder);
    for (const candidate of candidates) {
      const fields = candidate.fields || {};
      const name = stringValue(fields.legal_name) || stringValue(fields.debtor_name) || stringValue(fields.fio_raw) || "Участник без выделенного имени";
      const role = Object.hasOwn(ROLE_LABELS, candidate.role) ? ROLE_LABELS[candidate.role] : "Роль не подтверждена";
      const option = element("option", "", role + " — " + name); option.value = candidate.id; byId("candidate-choice").append(option);
    }
    byId("candidate-picker").hidden = candidates.length === 0;
    const projection = doc.review_projection || {};
    byId("candidate-warning").textContent = projection.warning || "Подставляйте участника только после сверки с оригиналом. Полный набор его реквизитов заменит данные прежнего участника как ваше исправление.";
  }
  function applyCandidate() {
    if (!state.current || state.busy || state.pending || state.conflict) return;
    const candidates = (state.current.review_projection && state.current.review_projection.candidates) || [];
    const selected = candidates.find((candidate) => candidate.id === byId("candidate-choice").value);
    if (!selected) { message("Выберите участника по оригиналу. Ни один кандидат не выбирается автоматически.", true); return; }
    if (hasEdits() && !root.confirm("Реквизиты участника заменят введённые значения. Исходный результат SRO сохранится. Подставить выбранного участника?")) return;
    const values = candidateDraft(selected, formValues());
    state.selectedCandidateId = selected.id;
    for (const [key] of FIELDS) {
      if (COMMON_FIELDS.includes(key)) continue;
      state.inputs[key].value = values[key];
      state.checks[key].checked = false;
      changed(key);
      const source = (selected.fields || {})[key] || {};
      const meta = state.rows[key].querySelector(".field-meta"); meta.replaceChildren();
      if (source.source_page) {
        const page = element("button", "field-page", "Страница " + source.source_page); page.type = "button"; page.addEventListener("click", () => setPage(Number(source.source_page))); meta.append(page);
      }
      let warning = state.rows[key].querySelector(".field-warning");
      if (!warning) { warning = element("div", "field-warning"); state.rows[key].append(warning); }
      warning.textContent = source.warning || selected.warning || "Кандидат: проверьте принадлежность реквизита выбранному участнику.";
    }
    openRejection(false); applyVisibility(); renderSubject(); renderParticipants(state.current);
    message("Выбранный участник подставлен как исправление. Проверьте его поля и сохраните отклонение исходного результата.");
  }
  function renderFields(doc) {
    byId("fields").replaceChildren(); state.inputs = {}; state.checks = {}; state.rows = {};
    if (verdictMode) {
      const applicable = doc.review_projection && doc.review_projection.applicable_fields;
      if (!Array.isArray(applicable)) throw new Error("review_scope_unavailable");
      const labels = new Map(FIELDS);
      const appointment = doc.review_projection.review_kind === "appointment";
      const keys = appointment && !applicable.includes("debtor_name") ? ["debtor_name", ...applicable] : applicable;
      for (const key of keys) {
        const row = element("div", "field-row verdict-field");
        const field = (doc.fields || {})[key];
        let label = appointment ? APPOINTMENT_LABELS[key] || key : labels.get(key) || key;
        if (key === "fio_raw") label = "ФИО должника";
        if (key === "address" && doc.review_projection.entity_kind === "person") {
          label = field?.address_kind === "actual" ? "Адрес проживания" : "Адрес регистрации";
        }
        row.append(element("div", "field-label", label));
        const empty = appointment && key === "debtor_name" ? "Не распознан" : "—";
        row.append(element("div", "verdict-value", stringValue(field) || empty));
        if (field?.name_case_uncertain) {
          row.append(element("div", "field-warning", "У ФИО возможны разные формы. Сверьте именительный падеж по документам."));
        }
        if (field?.source === "appointment:caption-inferred") {
          row.append(element("div", "field-warning", "ФИО из вводной части. Сверьте роль должника."));
        }
        if (field?.source === "appointment:repeated-filer") {
          row.append(element("div", "field-warning", "ФИО заявителя найдено. Роль должника требует подтверждения по акту."));
        }
        if (field?.source === "appointment:spread-continuation") {
          row.append(element("div", "field-warning", "Дата со второй страницы. Сверьте, что обе страницы относятся к одному делу."));
        }
        if (appointment && doc.page_count > 1 && doc.preview_layout !== "visual" && Number.isInteger(field?.source_page)) {
          const page = element("button", "field-page", "Страница " + field.source_page);
          page.type = "button"; page.addEventListener("click", () => setPage(field.source_page)); row.append(page);
        }
        byId("fields").append(row);
      }
      if (appointment && !applicable.length) byId("fields").append(element("p", "appointment-empty", "Поля назначения не распознаны. Оригинал доступен для проверки; укажите причину отклонения."));
      byId("visible-field-count").textContent = applicable.length + " полей";
      return;
    }
    for (const key of DISPLAY_ORDER) {
      const title = fieldTitle(key, subjectInfo(doc, state.selectedCandidateId));
      const field = reviewFields(doc)[key] || {};
      const original = (doc.original_fields || doc.fields || {})[key];
      const row = element("div", "field-row"); const head = element("div", "field-head");
      const label = element("label", "field-label", title); label.htmlFor = "field-" + key;
      const wrong = element("label", "incorrect-toggle"); const check = element("input"); check.type = "checkbox"; check.setAttribute("aria-label", "Ошибка в поле: " + title); wrong.append(check, document.createTextNode("Ошибка"));
      head.append(label, wrong);
      const input = element(key === "entity_kind" ? "select" : "textarea"); input.id = "field-" + key;
      if (key === "entity_kind") {
        for (const [kind, label] of [["unknown", "Не определён"], ["person", "Физическое лицо"], ["legal_entity", "Юридическое лицо / организация"], ["sole_proprietor", "Индивидуальный предприниматель"]]) {
          const option = element("option", "", label); option.value = kind; input.append(option);
        }
        input.value = canonicalKind(field);
      } else {
        input.rows = key === "address" || key === "legal_name" ? 2 : 1; input.value = stringValue(field); input.placeholder = "SRO не выделил значение — это не доказанное отсутствие"; input.maxLength = 20000; input.autocomplete = "off"; input.spellcheck = false;
      }
      const meta = element("div", "field-meta");
      if (field.source_page && Number.isInteger(Number(field.source_page))) { const page = element("button", "field-page", "Страница " + field.source_page); page.type = "button"; page.addEventListener("click", () => setPage(Number(field.source_page))); meta.append(page); }
      if (field.confidence != null && field.confidence !== "") meta.append(element("span", "", "Оценка SRO: " + field.confidence));
      const old = element("details", "original-value"); old.hidden = true; old.append(element("summary", "", "Исходный результат SRO"), element("p", "", stringValue(original) || "Не заполнено"));
      row.append(head, input, meta);
      if (field.warning) row.append(element("div", "field-warning", field.warning));
      row.append(old); byId("fields").append(row);
      state.inputs[key] = input; state.checks[key] = check; state.rows[key] = row;
      input.addEventListener(key === "entity_kind" ? "change" : "input", () => changed(key)); check.addEventListener("change", () => changed(key));
    }
  }
  function renderViewer() {
    const doc = state.current;
    const pdf = byId("document-pdf"), photo = byId("photo-viewport"), image = byId("document-photo");
    const inlinePDF = doc && doc.media_type === "application/pdf"
      && !root.matchMedia("(max-width: 720px), (pointer: coarse)").matches;
    pdf.hidden = !inlinePDF; photo.hidden = !doc || inlinePDF;
    byId("viewer-placeholder").hidden = Boolean(doc);
    byId("page-number").value = String(state.page); byId("page-total").textContent = "/ " + (doc ? Number(doc.page_count) || 1 : "—");
    byId("zoom-reset").textContent = state.zoom + "%";
    const pages = doc ? Math.max(1, Number(doc.page_count) || 1) : 1;
    byId("page-number").disabled = !doc || pages === 1; byId("previous-page").disabled = !doc || state.page <= 1; byId("next-page").disabled = !doc || state.page >= pages;
    for (const key of ["zoom-in", "zoom-out", "zoom-reset"]) byId(key).disabled = !doc;
    if (!doc) { pdf.removeAttribute("src"); image.removeAttribute("src"); return; }
    if (inlinePDF) {
      image.removeAttribute("src");
      pdf.src = state.originalURL + "#toolbar=1&navpanes=0&page=" + state.page + "&zoom=" + state.zoom;
    } else {
      pdf.removeAttribute("src");
      const options = new URLSearchParams();
      if (doc.preview_layout === "visual") options.set("layout", "visual");
      if (state.previewRetry) options.set("retry", state.previewRetry);
      const query = options.size ? "?" + options.toString() : "";
      const imageURL = "/api/documents/" + encodeURIComponent(doc.id) + "/preview/" + state.page + query;
      if (image.getAttribute("src") !== imageURL) {
        byId("preview-error").hidden = true;
        image.hidden = false;
        image.src = imageURL;
      }
      image.style.width = state.zoom + "%";
    }
  }
  function setPage(value) {
    if (!state.current) return;
    const page = Math.max(1, Math.min(Number(state.current.page_count) || 1, Number(value) || 1));
    if (state.page !== page) state.previewRetry = 0;
    state.page = page; renderViewer();
  }
  function setZoom(value) { state.zoom = Math.max(30, Math.min(400, value)); renderViewer(); }
  function renderDocument(doc) {
    document.body.classList.toggle("appointment-mode", Boolean(doc && doc.review_projection.review_kind === "appointment"));
    state.current = doc; state.showAll = false; state.selectedCandidateId = null; state.page = 1; state.zoom = 100; state.previewRetry = 0; state.rejectionOpen = false; state.conflict = false;
    byId("rejection-panel").hidden = true; byId("review-comment").value = "";
    byId("conflict-actions").hidden = true; byId("retry-action").hidden = true;
    byId("review-content").scrollTop = 0; message("");
    byId("participant-context").hidden = !doc;
    byId("classification-guidance").hidden = !doc; byId("show-all-fields").parentElement.hidden = !doc;
    if (verdictMode) {
      byId("subject-status").hidden = true;
      byId("classification-guidance").hidden = true;
      byId("show-all-fields").parentElement.hidden = true;
      byId("candidate-picker").hidden = true;
      byId("participant-context").hidden = true;
      byId("rejection-panel").hidden = true;
      byId("visible-field-count").hidden = !doc;
      const kind = doc && doc.review_projection.entity_kind;
      const kinds = { person: "Физическое лицо", legal_entity: "Юридическое лицо", sole_proprietor: "Индивидуальный предприниматель" };
      byId("review-heading").textContent = kinds[kind] || "Результат распознавания";
      byId("feedback-note").hidden = !doc;
      byId("feedback-note").textContent = "Сверьте значения с оригиналом.";
      if (doc && doc.review_projection.review_kind === "appointment") {
        const event = doc.review_projection.appointment_event;
        byId("review-heading").textContent = event === "practitioner" ? "Назначение арбитражного управляющего"
          : event === "hearing" ? "Назначение судебного заседания" : "Назначение по судебному акту";
        const missing = doc.review_projection.missing_required_fields || [];
        byId("classification-guidance").hidden = false;
        byId("classification-guidance").textContent = doc.review_projection.appointment_block_reason === "spread_case_unverified"
          ? "Фото разделено на две страницы, но номер дела на правой странице не подтверждён. Поля с неё не использованы."
          : doc.review_projection.appointment_block_reason === "spread_layout_unverified"
          ? "На фото две страницы, но отдельное чтение не удалось. Откройте оригинал для проверки."
          : doc.review_projection.manual_debtor_confirmation_allowed === true
          ? "Если указанное лицо действительно должник и реквизиты верны, нажмите «Верно, роль сверена»."
          : doc.fields?.debtor_name?.source === "appointment:repeated-filer"
          ? (missing.includes("hearing_date")
            ? "Сверьте роль должника. В распознанном тексте нет распоряжения с датой следующего заседания."
            : "Подтверждение недоступно до сверки роли должника в оригинале.")
          : event === "unknown" && missing.length === 1 && missing[0] === "hearing_date"
          ? "Подтверждение недоступно: в распознанном тексте нет даты следующего судебного заседания."
          : missing.length
          ? "Подтверждение недоступно: не распознаны обязательные сведения — " + missing.map((key) => APPOINTMENT_LABELS[key] || key).join(", ") + ". Можно отклонить результат с пояснением."
          : "Сверьте реквизиты назначения с оригиналом. Отсутствующие дополнительные поля остаются непроверенными.";
        byId("review-comment").placeholder = "Например: не распознаны или неверно указаны реквизиты назначения";
      }
    }
    if (doc) {
      renderFields(doc);
      if (!verdictMode) {
        applyVisibility(); renderCandidateChoices(doc); renderSubject(); renderParticipants(doc);
      }
      byId("participant-context").open = false;
      state.originalURL = safeOriginalURL(doc.original_url, doc.id, root.location.href);
      byId("open-original").href = safeOriginalURL(doc.original_url, doc.id, root.location.href); byId("open-original").hidden = false;
      byId("document-id").textContent = "Документ " + String(doc.id).slice(0, 12);
      const identity = doc.parser_identity || {}; byId("document-version").textContent = "Парсер " + String(identity.revision || "версия сохранена").slice(0, 12) + (identity.source_dirty ? " · локальные изменения" : "");
    } else {
      byId("fields").replaceChildren(); state.inputs = {}; state.checks = {}; state.rows = {};
      byId("subject-status").hidden = true; byId("candidate-picker").hidden = true; byId("open-original").hidden = true; byId("document-id").textContent = "Очередь проверки пуста"; byId("document-version").textContent = "";
      byId("placeholder-title").textContent = verdictMode ? "Нет готовых карточек" : "Всё проверено"; byId("placeholder-detail").textContent = verdictMode ? "Готовые карточки появятся здесь после обработки." : "Новые документы появятся здесь автоматически после обработки.";
    }
    renderViewer(); updateButtons();
  }
  async function loadNext(after = "") {
    if (state.loading || state.busy || state.pending) return;
    state.loading = true;
    try { const response = await request(queuePath("/api/next" + (after ? "?after=" + encodeURIComponent(after) : ""))); updateStats(response.stats); renderDocument(response.document); }
    catch (error) { message(error.message === "session_unavailable" ? "Сессия недоступна. Откройте локальный адрес, показанный при запуске сервиса." : "Не удалось загрузить очередь. Повторное подключение выполняется автоматически.", true); }
    finally { state.loading = false; }
  }
  function savePending(value) {
    state.pending = value;
    try { if (value) root.sessionStorage.setItem(PENDING_KEY, JSON.stringify(value)); else root.sessionStorage.removeItem(PENDING_KEY); } catch (_) { /* Current in-memory retry stays valid. */ }
  }
  async function submitPending() {
    if (!state.pending || state.busy) return;
    const pending = state.pending; state.statsEpoch += 1; state.busy = true; updateButtons(); byId("retry-action").hidden = true; message("Сохраняем решение…");
    let advance = false;
    try {
      const response = await request("/api/documents/" + encodeURIComponent(pending.documentId) + "/review", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(pending.payload) });
      updateStats(response.stats); savePending(null); advance = true;
    } catch (error) {
      if (error.message === "review_conflict") {
        state.conflict = true;
        message(verdictMode ? "Карточка уже проверена или результат обновился."
          : "Карточка уже изменена в другой вкладке или версия исходного результата отличается. Ваши введённые значения сохранены здесь для сверки; они не перезаписали другую проверку и не применились к другому снимку.", true);
        byId("conflict-actions").hidden = false;
      } else if (error.status === 422 && !verdictMode) { message("Сервер не принял решение. Исправления сохранены в форме; проверьте отмеченные поля и комментарий.", true); savePending(null); }
      else if (error.status === 422) { state.conflict = true; message("Сохранённое действие относится к старой форме проверки.", true); byId("conflict-actions").hidden = false; }
      else { message(error.message === "session_unavailable" ? "Сессия недоступна. Решение сохранено в этой вкладке. Откройте адрес запуска сервиса, затем повторите сохранение." : "Ответ о сохранении не получен. Решение сохранено в этой вкладке; повторная отправка использует тот же идентификатор действия.", true); byId("retry-action").hidden = false; }
    } finally { state.busy = false; updateButtons(); }
    if (advance) { renderDocument(null); await loadNext(pending.documentId); }
  }
  async function decide(decision, confirmRoleOnClick = false) {
    if (!state.current || state.busy || state.pending || state.conflict) return;
    if (verdictMode) {
      if (decision === "approved" && state.rejectionOpen) return;
      if (decision === "rejected" && !state.rejectionOpen) { openRejection(); return; }
      let payload;
      try { payload = makeVerdictPayload(state.current, decision, root.crypto.randomUUID(), byId("review-comment").value, confirmRoleOnClick); }
      catch (error) {
        if (error.message === "rejection_reason_required") {
          message("Укажите, что именно неверно.", true);
          byId("review-comment").focus();
        } else if (error.message === "appointment_evidence_incomplete") {
          message(byId("classification-guidance").textContent, true);
        } else {
          message("Не удалось подтвердить версию или область проверки. Обновите карточку и сверьте её заново.", true);
        }
        return;
      }
      savePending({ documentId: state.current.id, payload }); await submitPending(); return;
    }
    if (decision === "rejected" && !state.rejectionOpen) { openRejection(); return; }
    let payload;
    try { payload = makePayload(state.current, formValues(), wrongFields(), byId("review-comment").value, decision, root.crypto.randomUUID(), { showAll: state.showAll, selectedCandidateId: state.selectedCandidateId }); }
    catch (error) {
      if (error.message === "hidden_corrections_require_expansion") {
        state.showAll = true; applyVisibility(); openRejection(false); message("Исправления в скрытых полях сохранены и сейчас показаны. Проверьте их и нажмите сохранение ещё раз.", true);
      } else if (error.message === "subject_selection_required") { message("В документе несколько возможных участников. Выберите одного по оригиналу и сверьте весь набор его реквизитов перед сохранением.", true); byId("candidate-choice").focus(); }
      else if (error.message === "entity_kind_required") { message("Выберите тип участника или явно откройте все поля для ручной сверки неопределённого случая.", true); state.inputs.entity_kind.focus(); }
      else if (error.message === "review_version_unavailable") { message("Версия результата не подтверждена. Обновите страницу и заново сверьте документ перед сохранением.", true); }
      else if (error.message === "edited_card_requires_rejection") { openRejection(false); message("Есть исправления или отмеченные ошибки. Сохраните их кнопкой «Сохранить отклонение», чтобы исходная ошибка попала в разбор.", true); }
      else { openRejection(); message("Отметьте неправильное поле или добавьте комментарий о причине отклонения.", true); }
      return;
    }
    savePending({ documentId: state.current.id, payload }); await submitPending();
  }
  async function skip(force = false) {
    if ((!state.current && !(force && state.pending && state.conflict)) || state.busy || (state.pending && !force)) return;
    if (!force && hasEdits() && !root.confirm("Пропустить документ без сохранения введённых исправлений?")) return;
    const id = state.current ? state.current.id : state.pending.documentId; if (force) { savePending(null); state.conflict = false; }
    await loadNext(id);
  }
  async function poll() {
    if (state.polling || state.busy) return; state.polling = true; const epoch = state.statsEpoch;
    try { const stats = await request(queuePath("/api/stats")); if (epoch !== state.statsEpoch) return; updateStats(stats); if (!state.current && !state.pending && !state.loading && Number(stats.pending_review) > 0) await loadNext(); }
    catch (_) { connection(false); }
    finally { state.polling = false; }
  }
  async function start() {
    const queues = element("nav", "review-queues"); queues.setAttribute("aria-label", "Очередь проверки");
    for (const [url, label, selected] of [["/", "Карточки банкротства", !appointmentQueue], ["/?queue=appointments", "Назначения заседаний", appointmentQueue]]) {
      const link = element("a", "", label); link.href = url;
      if (selected) link.setAttribute("aria-current", "page");
      queues.append(link);
    }
    document.querySelector(".queue-strip").prepend(queues);
    if (verdictMode) {
      byId("review-comment-label").textContent = "Что именно неверно?";
      byId("cancel-rejection").addEventListener("click", () => {
        state.rejectionOpen = false;
        byId("rejection-panel").hidden = true;
        byId("review-comment").value = "";
        message("");
        updateButtons();
        byId("reject").focus();
      });
    }
    byId("apply-candidate").addEventListener("click", applyCandidate);
    byId("show-all-fields").addEventListener("change", (event) => { state.showAll = event.target.checked; applyVisibility(); });
    byId("approve").addEventListener("click", () => decide("approved", true)); byId("reject").addEventListener("click", () => decide("rejected")); byId("skip").addEventListener("click", () => skip());
    byId("retry-action").addEventListener("click", submitPending); byId("conflict-next").addEventListener("click", () => skip(true));
    byId("previous-page").addEventListener("click", () => setPage(state.page - 1)); byId("next-page").addEventListener("click", () => setPage(state.page + 1)); byId("page-number").addEventListener("change", (event) => setPage(Number(event.target.value)));
    byId("zoom-in").addEventListener("click", () => setZoom(state.zoom + 25)); byId("zoom-out").addEventListener("click", () => setZoom(state.zoom - 25)); byId("zoom-reset").addEventListener("click", () => setZoom(100));
    byId("document-photo").addEventListener("error", (event) => {
      if (byId("photo-viewport").hidden || !event.currentTarget.hasAttribute("src")) return;
      event.currentTarget.hidden = true;
      byId("preview-error").hidden = false;
    });
    byId("retry-preview").addEventListener("click", () => {
      state.previewRetry += 1;
      renderViewer();
    });
    root.matchMedia("(max-width: 720px), (pointer: coarse)").addEventListener("change", renderViewer);
    document.addEventListener("keydown", (event) => { const action = shortcut(event); if (!action || (verdictMode && action === "skip")) return; event.preventDefault(); if (action === "approve") decide("approved"); if (action === "reject") decide("rejected"); if (action === "skip") skip(); });
    root.addEventListener("beforeunload", (event) => { if (state.pending || hasEdits()) { event.preventDefault(); event.returnValue = ""; } });
    const viewport = byId("photo-viewport"); let drag = null;
    viewport.addEventListener("pointerdown", (event) => { if (event.pointerType === "touch" || event.button !== 0 || event.target.closest("button")) return; drag = { x: event.clientX, y: event.clientY, left: viewport.scrollLeft, top: viewport.scrollTop }; viewport.setPointerCapture(event.pointerId); viewport.classList.add("dragging"); });
    viewport.addEventListener("pointermove", (event) => { if (drag) { viewport.scrollLeft = drag.left - event.clientX + drag.x; viewport.scrollTop = drag.top - event.clientY + drag.y; } });
    const stopDrag = () => { drag = null; viewport.classList.remove("dragging"); }; viewport.addEventListener("pointerup", stopDrag); viewport.addEventListener("pointercancel", stopDrag);
    let pending = null;
    try { pending = JSON.parse(root.sessionStorage.getItem(PENDING_KEY) || "null"); } catch (_) { /* No draft. */ }
    if (validPending(pending)) {
      if (verdictMode) {
        // Replay the exact stored nonce first; held cards may not be readable by direct GET.
        savePending(pending);
        await submitPending();
        root.setInterval(poll, 2000);
        return;
      }
      try {
        const response = await request("/api/documents/" + encodeURIComponent(pending.documentId)); renderDocument(response.document);
        for (const [key, value] of Object.entries(pending.payload.corrected_fields)) if (state.inputs[key]) { state.inputs[key].value = key === "entity_kind" ? canonicalKind(value) : value == null ? "" : String(value); changed(key); }
        for (const key of pending.payload.incorrect_fields) if (state.checks[key]) { state.checks[key].checked = true; changed(key); }
        byId("review-comment").value = String(pending.payload.comment || "");
        state.showAll = Array.isArray(pending.payload.reviewed_fields) && pending.payload.reviewed_fields.length === FIELDS.length; state.selectedCandidateId = pending.payload.selected_candidate_id || null; applyVisibility(); renderSubject(); savePending(pending);
        // Replay the exact accepted legacy nonce if it exists. The server checks
        // new scope/projection requirements only after its durable replay lookup.
        await submitPending();
      } catch (_) { savePending(pending); message("Сохранённое решение ожидает связи с локальным сервером. Перезагрузите страницу после восстановления сервиса.", true); }
    } else await loadNext();
    root.setInterval(poll, 2000);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start, { once: true }); else start();
})(typeof window !== "undefined" ? window : globalThis);
