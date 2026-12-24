"use strict";

const collection = document.querySelector("[data-collection-progress]");
if (collection) {
  const url = new URL(location.href);
  url.searchParams.delete("collecting");
  const displayed = new Set(Array.from(document.querySelectorAll("[data-form-kind]"), link => link.dataset.formKind));
  const deadline = history.state?.collectionDeadline ?? Date.now() + 600_000;
  history.replaceState({...history.state, collectionDeadline: deadline}, "");
  let failures = 0;
  let stopped = false;
  // Never navigate away while staff are selecting files or editing print settings.
  function stopCollection() {
    stopped = true;
    collection.hidden = true;
  }
  function incomplete() {
    history.replaceState(history.state, "", url);
    collection.hidden = false;
    collection.textContent = "Обновите комплект и проверьте результат в СРОАрбитре. Не повторяйте сохранение и печать.";
  }
  for (const event of ["input", "submit", "pagehide"]) {
    window.addEventListener(event, stopCollection, {once: true});
  }
  document.getElementById("package-folder")?.addEventListener("click", stopCollection, {once: true});
  async function checkCollection() {
    if (stopped) return;
    try {
      const response = await fetch(collection.dataset.collectionProgress, {
        mode: "same-origin", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(10000),
      });
      if (stopped) return;
      if (response.status >= 400 && response.status < 500) return incomplete();
      if (!response.ok) throw new Error();
      const { received, total } = await response.json();
      if (stopped) return;
      failures = 0;
      const done = received.length === total || Date.now() >= deadline;
      if (done) history.replaceState(history.state, "", url);
      // Show newly available downloads while waiting for the remaining forms.
      if (received.some(kind => !displayed.has(kind) && !history.state.shownForms?.includes(kind))) {
        history.replaceState({...history.state, shownForms: received}, "");
        return location.reload();
      }
      if (done) return received.length === total ? stopCollection() : incomplete();
      collection.hidden = false;
      collection.textContent = `Получено форм СРО — ${received.length} из ${total}. Ожидаем остальные…`;
      if (Date.now() >= deadline - 510_000) {
        collection.textContent += " Если формы не поступают, откройте назначение и нажмите «Сверить сохранение». Не повторяйте печать.";
      }
      window.setTimeout(checkCollection, 5000);
    } catch {
      if (stopped) return;
      collection.hidden = false;
      if (++failures <= 2 && Date.now() < deadline) {
        collection.textContent = "Проверяем готовность форм СРО…";
        window.setTimeout(checkCollection, 5000);
        return;
      }
      incomplete();
    }
  }
  checkCollection();
}

const folderExport = document.getElementById("package-folder");
if (folderExport && typeof window.showDirectoryPicker === "function") {
  const links = Array.from(document.querySelectorAll("[data-folder-file]"));
  const button = folderExport.querySelector("button");
  const format = folderExport.querySelector("select");
  const selection = folderExport.querySelector("[data-folder-selection]");
  if (selection && links.length > 1) {
    selection.hidden = false;
    for (const [index, link] of links.entries()) selection.add(new Option(link.title, String(index)));
  }
  if (format) format.hidden = !links.some(link => link.dataset.original);
  const pairs = format?.querySelector('option[value="pairs"]');
  if (pairs && selection) selection.addEventListener("change", () => {
    pairs.disabled = !!selection.value && !links[Number(selection.value)].dataset.original;
    if (pairs.disabled && format.value === "pairs") format.value = "pdf";
  });
  const status = folderExport.querySelector("[role=status]");
  folderExport.hidden = !links.length;
  button.addEventListener("click", async () => {
    if (button.disabled) return;
    button.disabled = true;
    const both = format?.value === "pairs";
    const chosen = selection?.value ? [links[Number(selection.value)]] : links;
    const downloads = chosen.flatMap(link => {
      if (both && link.dataset.formKind === "consent") return [];
      const docx = link.dataset.original;
      if (both) return [{link}, {link, docx}];
      return [{link, docx: format?.value === "original" && docx}];
    });
    if (selection) selection.disabled = true;
    if (format) format.disabled = true;
    status.textContent = "";
    let written = 0;
    try {
      const directory = await window.showDirectoryPicker({ mode: "readwrite" });
      status.textContent = "Проверяем файлы…";
      // Fetch the displayed versions before creating any local file.
      const files = [];
      for (const {link, docx} of downloads) {
        const response = await fetch(docx || link.href, {
          mode: "same-origin", redirect: "error", cache: "no-store",
        });
        const mime = docx ? "application/vnd.openxmlformats-officedocument.wordprocessingml.document" : "application/pdf";
        if (!response.ok || response.headers.get("content-type") !== mime) {
          status.textContent = "Обновите комплект и проверьте доступность файлов.";
          return;
        }
        const blob = await response.blob();
        const signature = docx ? "PK" : "%PDF-";
        if ((await blob.slice(0, signature.length).text()) !== signature) throw new Error("Invalid file");
        const name = docx ? link.dataset.folderFile.replace(/\.pdf$/, ".docx") : link.dataset.folderFile;
        files.push({ name, blob });
      }
      for (const { name } of files) {
        try {
          await directory.getFileHandle(name);
          status.textContent = "В папке уже есть файл с таким именем. Выберите другую папку.";
          return;
        } catch (error) {
          if (error.name !== "NotFoundError") throw error;
        }
      }
      for (const { name, blob } of files) {
        const handle = await directory.getFileHandle(name, { create: true });
        if ((await handle.getFile()).size) throw new Error("File changed");
        const stream = await handle.createWritable({ mode: "exclusive" });
        try {
          await stream.write(blob);
          await stream.close();
        } catch (error) {
          await stream.abort().catch(() => {});
          throw error;
        }
        written++;
      }
      status.textContent = `Сохранено в «${directory.name}» — ${written} из ${downloads.length}.`;
    } catch (error) {
      status.textContent = error.name === "AbortError" && !written ? "Сохранение отменено."
        : `Сохранено ${written} из ${downloads.length}. Проверьте папку и доступ к ней.`;
    } finally {
      button.disabled = false;
      if (selection) selection.disabled = false;
      if (format) format.disabled = false;
    }
  });
}

const singleUpload = document.querySelector("[data-court-file-upload]");
if (singleUpload) {
  const submit = singleUpload.querySelector('button[type="submit"]');
  const status = singleUpload.querySelector("[data-upload-status]");
  singleUpload.addEventListener("submit", () => {
    submit.disabled = true;
    status.textContent = "Загружаем файл и готовим PDF…";
  });
  window.addEventListener("pageshow", () => {
    submit.disabled = false;
    status.textContent = "";
  });
}

const packageUpload = document.getElementById("court-package-upload");
const sroPrint = document.getElementById("court-package-sro");

if (sroPrint) {
  const slots = JSON.parse(sroPrint.dataset.slots);
  const inputs = Array.from(sroPrint.querySelectorAll('input[name="form"]'));
  const button = sroPrint.querySelector('button[type="submit"]');
  const status = sroPrint.querySelector("[data-sro-status]");
  const reload = sroPrint.querySelector("[data-sro-reload]");
  sroPrint.addEventListener("change", () => {
    button.disabled = inputs.every(input => !input.checked);
  });
  sroPrint.addEventListener("submit", async event => {
    event.preventDefault();
    if (button.disabled) return;
    const forms = slots.filter(slot => inputs.some(input => input.checked && input.value === slot.kind))
      .map(({ kind, scope, version }) => ({ kind, scope, version }));
    button.disabled = true;
    inputs.forEach(input => { input.disabled = true; });
    status.textContent = "Получаем выбранные документы из СРОАрбитр…";
    try {
      const response = await fetch(sroPrint.action, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ forms, employee: Number(sroPrint.dataset.employee) }),
        signal: AbortSignal.timeout(300_000),
      });
      const result = await response.json();
      const count = result.loaded?.length || 0;
      if (response.ok && count === forms.length) {
        window.location.reload();
        return;
      }
      const errors = forms.map(({ kind }) => {
        const error = result.errors?.[kind];
        return error ? `${slots.find(slot => slot.kind === kind).label}. ${error}` : "";
      }).filter(Boolean);
      if (typeof result.detail === "string") errors.push(result.detail);
      status.textContent = [`Получено ${count} из ${forms.length}.`, ...errors,
        count + errors.length < forms.length ? "Остальные формы не запрашивались." : ""].filter(Boolean).join(" ");
    } catch {
      status.textContent = "Не удалось подтвердить результат. Обновите комплект и проверьте полученные файлы.";
    }
    reload.hidden = false;
  });
}

if (packageUpload) {
  const slots = JSON.parse(packageUpload.dataset.slots);
  const form = packageUpload.querySelector("form");
  const fileInput = form.querySelector('input[type="file"]');
  const choices = form.querySelector("[data-file-choices]");
  const status = form.querySelector("[data-upload-status]");
  const reload = form.querySelector("[data-upload-reload]");
  const submit = form.querySelector('button[type="submit"]');
  const uploadTimeout = 120_000; // Word conversion and PDF inspection run before the upload response.
  const refusalPackage = slots.some((slot) => slot.kind === "refusal_extract");
  const cover = slots.find((slot) => slot.kind.startsWith("cover") || slot.kind === "refusal_cover");
  const regionalCoverNames = {
    cover_dagestan: "дагестан",
    cover_krasnodar: "краснодар",
    cover_arkhangelsk: "архангельск",
  };
  let entries = [];

  function suggestSlot(filename) {
    const words = filename.toLowerCase().split(/[^\p{L}\p{N}]+/u);
    const name = words.join(" ");
    const candidacy = words.includes("кандидатура");
    if (words.includes("отказался") || (refusalPackage ? candidacy : words.includes("отказ"))) return "";
    if (name.includes("выписка из протокола")) {
      return refusalPackage ? "refusal_extract" : "extract";
    }
    if (name.includes("сопроводительное")) {
      const namedRegions = Object.entries(regionalCoverNames)
        .filter(([, label]) => words.some((word) => word.startsWith(label)))
        .map(([kind]) => kind);
      if (namedRegions.length && !namedRegions.includes(cover?.kind)) return "";
      if (!namedRegions.length && candidacy && regionalCoverNames[cover?.kind]) return "";
      return cover?.kind;
    }
    if (name.includes("информация о соответствии") || name.includes("сведения о соответствии")) {
      return "eligibility";
    }
    return words.includes("согласие") ? "consent" : "";
  }

  function checkChoices() {
    const types = entries.map(({ select }) => select.value).filter(Boolean);
    const duplicate = new Set(types).size !== types.length;
    submit.disabled = !entries.length || types.length !== entries.length || duplicate;
    status.textContent = duplicate ? "Для каждой формы выберите один файл." : "";
  }

  fileInput.addEventListener("change", () => {
    const files = Array.from(fileInput.files);
    choices.replaceChildren();
    entries = [];
    if (files.length > slots.length) {
      submit.disabled = true;
      status.textContent = `Выберите не более ${slots.length} файлов для этого комплекта.`;
      return;
    }
    const suggestions = files.map((file) => suggestSlot(file.name));
    for (const [index, file] of files.entries()) {
      const row = document.createElement("p");
      const label = document.createElement("label");
      label.textContent = file.name;
      const selection = document.createElement("select");
      selection.className = "select";
      selection.id = `court-package-type-${index}`;
      selection.required = true;
      label.htmlFor = selection.id;
      selection.add(new Option("Выберите форму", ""));
      for (const slot of slots) {
        if (slot.kind === "consent" && !file.name.toLowerCase().endsWith(".pdf")) continue;
        selection.add(new Option(
          slot.version === "0" ? slot.label : `${slot.label} (заменить файл)`, slot.kind,
        ));
      }
      const suggestion = suggestions[index];
      const suggestedSlot = slots.find((slot) => slot.kind === suggestion);
      if (suggestedSlot?.version === "0" && suggestions.indexOf(suggestion) === suggestions.lastIndexOf(suggestion)) {
        selection.value = Array.from(selection.options).some((option) => option.value === suggestion) ? suggestion : "";
      }
      selection.addEventListener("change", checkChoices);
      const note = document.createElement("span");
      note.className = "field-evidence";
      row.append(label, selection, note);
      choices.append(row);
      entries.push({ file, select: selection, note });
    }
    checkChoices();
  });

  async function uploadFile(entry) {
    const slot = slots.find((item) => item.kind === entry.select.value);
    const data = new FormData();
    data.set("scope", slot.scope);
    data.set("version", slot.version);
    if (packageUpload.dataset.employee) data.set("employee", packageUpload.dataset.employee);
    data.set("file", entry.file);
    try {
      const response = await fetch(slot.uploadUrl, {
        method: "POST", credentials: "same-origin", body: data, signal: AbortSignal.timeout(uploadTimeout),
      });
      if (response.ok && response.redirected && response.url === slot.documentUrl) {
        entry.note.textContent = "Файл в комплекте.";
        return true;
      }
      if (!response.redirected) {
        const contentType = response.headers.get("content-type") || "";
        if ([400, 404, 409, 422].includes(response.status) && contentType.includes("application/json")) {
          const payload = await response.json();
          if (typeof payload.detail === "string") {
            entry.note.textContent = payload.detail;
            return false;
          }
        }
        if ([422, 503].includes(response.status) && contentType.includes("text/html")) {
          const html = new DOMParser().parseFromString(await response.text(), "text/html");
          const error = html.getElementById("court-file-error");
          if (error) {
            entry.note.textContent = error.textContent.trim();
            return false;
          }
        }
      }
    } catch {
      // Reopen the authoritative package before retrying an upload with no response.
    }
    entry.note.textContent = "Не удалось подтвердить загрузку. Откройте комплект, чтобы проверить файл.";
    return null;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    fileInput.disabled = true;
    document.getElementById("court-package-summary").hidden = true;
    const download = document.getElementById("court-package-download");
    if (download) download.hidden = true;
    entries.forEach(({ select }) => { select.disabled = true; });
    let accepted = 0;
    for (const [index, entry] of entries.entries()) {
      status.textContent = `Загрузка ${index + 1} из ${entries.length}…`;
      const uploaded = await uploadFile(entry);
      if (uploaded === null) break;
      if (uploaded) accepted += 1;
    }
    if (accepted === entries.length) {
      window.location.reload();
      return;
    }
    status.textContent = `Подтверждена загрузка ${accepted} из ${entries.length}. Проверьте сообщения у файлов.`;
    reload.hidden = false;
  });

  packageUpload.hidden = false;
}

const numbered = document.getElementById("eligibility-print");
if (numbered) {
  numbered.addEventListener("submit", async event => {
    event.preventDefault();
    const button = numbered.querySelector("button");
    if (button.disabled) return;
    const status = numbered.querySelector('[role="status"]');
    const body = {
      scope: numbered.dataset.scope, version: numbered.dataset.version,
      first: numbered.elements.first.valueAsNumber, copies: numbered.elements.copies.valueAsNumber,
      employee: Number(numbered.dataset.employee),
    };
    button.disabled = true;
    status.textContent = "Проверяем управляющего и получаем сведения…";
    try {
      const response = await fetch(numbered.action, {
        method: "POST", credentials: "same-origin", redirect: "error",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
        signal: AbortSignal.timeout(240000),
      });
      const payload = await response.json();
      if (response.ok && payload.result === "received") {
        window.location.reload();
        return;
      }
      if (response.status === 422) {
        status.textContent = typeof payload.detail === "string" ? payload.detail : "Проверьте первый номер и количество экземпляров.";
        button.disabled = false;
        return;
      }
      status.textContent = typeof payload.detail === "string" ? payload.detail : "Сверьте комплект и результат печати.";
    } catch {
      status.textContent = "Ответ не получен. Не повторяйте печать. Сверьте комплект и СРОАрбитр.";
    }
  });
}
