(function () {
  "use strict";
  const image = document.getElementById("source-image");
  const stage = image?.closest("[data-source-image-stage]");
  if (!image || !stage) return;
  const viewport = image.closest(".image-preview-viewport");
  const workspace = stage.closest(".review-workspace");
  const selectable = document.querySelector("[data-source-text-layer]");
  const pageViewer = image.closest("[data-source-page-jump]");
  const visibilityToggle = document.querySelector("[data-source-toggle]");
  let enabled = true;
  const fields = [];
  const recovered = new Map();
  const manual = new Map();
  let searching = !!selectable;
  let placing = null;
  let placement = null;
  let imageOverlay = null;
  let pointers = null;
  let hovered = null;
  let pinned = null;
  let pendingPin = null;
  let unavailable = false;
  let loadedPage = Number(image.dataset.loadedPage || 1);
  const palette = ["#2457a7", "#a13e83", "#16805d", "#b45c12", "#6741a5", "#087e8b"];

  function boxesFor(marker, page = loadedPage, automatic = false) {
    try {
      const local = (!automatic && manual.get(marker)) || recovered.get(marker);
      const boxes = local?.boxes || JSON.parse(marker.dataset.sourceBoxes || "[]");
      const valid = Array.isArray(boxes) ? boxes.filter((box) => Number.isInteger(Number(box.page)) && Number(box.page) > 0
        && [box.x, box.y, box.width, box.height].every((v) => Number.isFinite(Number(v)) && Number(v) >= 0 && Number(v) <= 1)
        && Number(box.width) > 0 && Number(box.height) > 0
        && Number(box.x) + Number(box.width) <= 1.001 && Number(box.y) + Number(box.height) <= 1.001) : [];
      if (local || image.dataset.photoSpread !== "1") {
        return valid.filter((box) => page === null || Number(box.page) === page);
      }
      // OCR stores the oriented full photo. Only the preview knows the
      // precise cut, which can differ from an OCR crop's boundaries.
      const split = Number(image.dataset.photoSplit);
      if (!(split > 0 && split < 1)) return [];
      return valid.flatMap((box) => {
        if (Number(box.page) !== 1) return [];
        const x = Number(box.x), width = Number(box.width);
        const side = x + width <= split ? 1 : x >= split ? 2 : null;
        if (!side || (page !== null && side !== page)) return [];
        const extent = side === 1 ? split : 1 - split;
        return [{ ...box, page: side, x: (x - (side === 1 ? 0 : split)) / extent, width: width / extent }];
      });
    } catch { return []; }
  }
  function displayBoxesFor(marker) {
    const lines = [];
    for (const box of boxesFor(marker)) {
      const previous = lines.at(-1), last = previous?.at(-1);
      // Follow adjacent words along tilted baselines, starting a new underline
      // when the OCR reading order wraps to another printed line.
      if (last && Number(box.x) >= Number(last.x)
        && Math.min(Number(last.y) + Number(last.height), Number(box.y) + Number(box.height))
          > Math.max(Number(last.y), Number(box.y))) previous.push(box);
      else lines.push([box]);
    }
    return lines.map((words) => ({ words }));
  }
  function outlinePadding() {
    // Keep a full CSS pixel outside the glyphs, also after zoom or rotation.
    const matrix = imageOverlay.getScreenCTM?.();
    const scaleX = matrix ? Math.hypot(matrix.a, matrix.b) : image.clientWidth / 1000;
    const scaleY = matrix ? Math.hypot(matrix.c, matrix.d) : image.clientHeight / 1000;
    return { x: scaleX > 0 ? 1 / scaleX : 0, y: scaleY > 0 ? 1 / scaleY : 0 };
  }
  function report(item, message) {
    const notice = item.notice;
    if (notice && notice.textContent !== message) { notice.textContent = message; notice.hidden = !message; }
  }
  // A temporary annotation on the displayed raster, including scans with no
  // selectable words. It is never posted as recognition or approval evidence.
  function stopPlacement() {
    placement?.remove();
    placement = placing = null;
  }
  function startPlacement(item) {
    const cancel = placing === item;
    stopPlacement();
    if (cancel || !enabled || !loadedPage || unavailable) { render(); return; }
    placing = item;
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    placement = svg;
    svg.setAttribute("viewBox", "0 0 1000 1000");
    svg.setAttribute("preserveAspectRatio", "none");
    Object.assign(svg.style, { position: "absolute", inset: "0", width: "100%", height: "100%",
      zIndex: "2", touchAction: "none", cursor: "crosshair" });
    const rect = document.createElementNS(svg.namespaceURI, "rect");
    rect.setAttribute("fill", "#3478d866");
    svg.append(rect);
    stage.append(svg);
    let start;
    function point(event) {
      const p = new DOMPoint(event.clientX, event.clientY).matrixTransform(svg.getScreenCTM().inverse());
      const clamp = (n) => Math.min(1000, Math.max(0, n));
      return { x: clamp(p.x), y: clamp(p.y), id: event.pointerId };
    }
    function bounds(event) {
      const end = point(event);
      return { x: Math.min(start.x, end.x), y: Math.min(start.y, end.y),
        width: Math.abs(start.x - end.x), height: Math.abs(start.y - end.y) };
    }
    svg.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || !event.isPrimary) return;
      event.preventDefault();
      svg.setPointerCapture(event.pointerId);
      start = point(event);
    });
    svg.addEventListener("pointermove", (event) => {
      if (start?.id !== event.pointerId) return;
      for (const [key, value] of Object.entries(bounds(event))) rect.setAttribute(key, value);
    });
    svg.addEventListener("pointercancel", () => { stopPlacement(); render(); });
    svg.addEventListener("pointerup", (event) => {
      if (start?.id !== event.pointerId || placing !== item) return;
      const { x, y, width, height } = bounds(event);
      if (width > 2 && height > 2) {
        manual.set(item.marker, { value: item.input.value, frame: image.dataset.documentFrame,
          boxes: [{ page: loadedPage, x: x / 1000, y: y / 1000, width: width / 1000, height: height / 1000 }] });
        pinned = item;
      }
      stopPlacement();
      render();
    });
    render();
  }
  function syncLayout() {
    const nw = Number(image.naturalWidth), nh = Number(image.naturalHeight);
    const aw = Number(viewport?.clientWidth), ah = Number(viewport?.clientHeight);
    if (!(nw > 0 && nh > 0 && aw > 0 && ah > 0)) return;
    const fit = Math.min(1, aw / nw, ah / nh), width = nw * fit, height = nh * fit;
    stage.style.width = `${width}px`; stage.style.height = `${height}px`;
    image.style.width = `${width}px`; image.style.height = `${height}px`;
    image.style.maxWidth = "none"; image.style.maxHeight = "none";
    render();
  }
  function render() {
    for (const item of fields) {
      const placed = manual.get(item.marker);
      item.stale = item.input.value !== (placed?.value ?? item.marker.dataset.sourceValue);
      if (item.place) {
        item.place.hidden = !enabled || unavailable || !loadedPage || !item.input.value || (searching && !placed && !item.stale)
          || (!placed && !item.stale && !!item.sourcePage && placing !== item);
        const action = placing === item ? "Отмена" : placed ? "Убрать отметку" : "Указать на странице";
        item.place.querySelector("span").textContent = action;
        item.place.classList.toggle("place-icon", placing !== item && !placed);
        item.place.title = placing === item || placed ? action : "Источник не найден. Укажите его на странице.";
        item.place.setAttribute("aria-label", action + " · " + item.marker.dataset.fieldSourceTitle);
        if (!unavailable) report(item, item.place.hidden ? "" : placing === item
          ? "Обведите нужный фрагмент на документе." : placed ? "Ручная отметка до закрытия страницы."
            : item.stale ? "Значение изменено вручную. Источник для него не размечен." : "");
      }
      if (item.jump) {
        const page = enabled && !unavailable && !item.stale && item.sourcePage;
        item.jump.hidden = !page || page === loadedPage;
        if (!item.jump.hidden) {
          item.jump.textContent = `Стр. ${page}`;
          item.jump.setAttribute("aria-label", `Показать источник поля «${item.marker.dataset.fieldSourceTitle}» на странице ${page}`);
        }
      }
    }
    if (!enabled) {
      imageOverlay?.remove(); imageOverlay = null;
      pointers?.remove(); pointers = null;
      setActive();
      return;
    }
    if (unavailable || image.isConnected === false || !(image.naturalWidth > 0 && image.naturalHeight > 0)) return;
    imageOverlay?.remove(); imageOverlay = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    imageOverlay.setAttribute("class", "source-image-overlay"); imageOverlay.setAttribute("viewBox", "0 0 1000 1000"); imageOverlay.setAttribute("preserveAspectRatio", "none"); imageOverlay.setAttribute("aria-hidden", "true");
    const workspaceRect = workspace?.getBoundingClientRect();
    if (workspace && workspaceRect) {
      pointers?.remove(); pointers = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      pointers.setAttribute("class", "source-pointer-lines");
      workspace.append(pointers);
      const defs = document.createElementNS("http://www.w3.org/2000/svg", "defs");
      const arrow = document.createElementNS("http://www.w3.org/2000/svg", "marker");
      arrow.setAttribute("id", "source-pointer-arrow"); arrow.setAttribute("markerWidth", "7"); arrow.setAttribute("markerHeight", "7"); arrow.setAttribute("refX", "6"); arrow.setAttribute("refY", "3.5"); arrow.setAttribute("orient", "auto");
      const head = document.createElementNS("http://www.w3.org/2000/svg", "path"); head.setAttribute("d", "M0,0 L7,3.5 L0,7 z"); arrow.append(head); defs.append(arrow); pointers.append(defs);
    }
    stage.append(imageOverlay);
    const padding = outlinePadding();
    fields.forEach((item, index) => {
      item.available = false;
      if (item.stale) return;
      const boxes = displayBoxesFor(item.marker);
      if (!boxes.length) return;
      item.available = true;
      if (!item.place) report(item, "");
      boxes.forEach((box) => {
        const points = box.words.flatMap((word, wordIndex) => {
          const y = (Number(word.y) + Number(word.height)) * 1000 + padding.y;
          const left = Number(word.x) * 1000 - (wordIndex === 0 ? padding.x : 0);
          const right = (Number(word.x) + Number(word.width)) * 1000
            + (wordIndex === box.words.length - 1 ? padding.x : 0);
          return [[left, y], [right, y]];
        });
        const underline = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
        underline.setAttribute("points", points.map((point) => point.join(",")).join(" "));
        underline.dataset.sourceIndex = String(index);
        underline.dataset.sourceEndX = String(points.at(-1)[0]);
        underline.dataset.sourceEndY = String(points.at(-1)[1]);
        underline.style.stroke = palette[index % palette.length];
        imageOverlay.append(underline);
      });
    });
    if (pointers && workspaceRect) fields.forEach((item, index) => {
      if (item.stale || !item.available) return;
      const sourceMarker = Array.from(imageOverlay.querySelectorAll(`[data-source-index="${index}"]`)).at(-1);
      let sourceRect = sourceMarker?.getBoundingClientRect();
      if (sourceMarker?.dataset.sourceEndX !== undefined) {
        const matrix = sourceMarker.getScreenCTM?.();
        if (matrix) {
          const x = Number(sourceMarker.dataset.sourceEndX), y = Number(sourceMarker.dataset.sourceEndY);
          const screenX = matrix.a * x + matrix.c * y + matrix.e;
          const screenY = matrix.b * x + matrix.d * y + matrix.f;
          sourceRect = { left: screenX, right: screenX, top: screenY, bottom: screenY, height: 0 };
        }
      }
      const target = item.label?.getBoundingClientRect();
      if (!sourceRect || !target?.width || !target.height) return;
      const clip = viewport?.getBoundingClientRect?.();
      if (clip && (sourceRect.right <= clip.left || sourceRect.left >= clip.right
        || sourceRect.bottom <= clip.top || sourceRect.top >= clip.bottom)) return;
      const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
      const sourceX = clip ? Math.min(sourceRect.right, clip.right) : sourceRect.right;
      const centerY = sourceRect.top + sourceRect.height / 2;
      const sourceY = clip ? Math.max(clip.top, Math.min(centerY, clip.bottom)) : centerY;
      const x1 = String(sourceX - workspaceRect.left), y1 = String(sourceY - workspaceRect.top);
      const x2 = String(target.left - 4 - workspaceRect.left), y2 = String(target.top + target.height / 2 - workspaceRect.top);
      line.setAttribute("x1", x1); line.setAttribute("y1", y1); line.setAttribute("x2", x2); line.setAttribute("y2", y2);
      line.setAttribute("stroke", palette[index % palette.length]); line.dataset.sourceIndex = String(index); line.setAttribute("aria-hidden", "true"); pointers.append(line);
      const hit = document.createElementNS("http://www.w3.org/2000/svg", "line");
      // A connector's visible tail can cross words on the document. Reserve
      // that part for text selection and keep the gutter and label clickable.
      const endX = Number(x2), startX = Number(x1);
      const hitX = selectable && clip
        ? Math.min(endX, Math.max(startX, clip.right + 5 - workspaceRect.left))
        : startX;
      const fraction = endX > startX ? (hitX - startX) / (endX - startX) : 0;
      hit.setAttribute("x1", String(hitX));
      hit.setAttribute("y1", String(Number(y1) + fraction * (Number(y2) - Number(y1))));
      hit.setAttribute("x2", x2); hit.setAttribute("y2", y2);
      hit.setAttribute("class", "source-pointer-hit"); hit.setAttribute("role", "button"); hit.setAttribute("tabindex", "0");
      hit.setAttribute("aria-label", `Закрепить источник: ${item.marker.dataset.fieldSourceTitle || item.input.name || item.input.id}`);
      hit.setAttribute("aria-pressed", String(pinned === item)); hit.dataset.sourceIndex = String(index);
      hit.addEventListener("click", () => togglePin(item));
      hit.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); togglePin(item); } });
      hit.addEventListener("mouseenter", () => setHover(item)); hit.addEventListener("mouseleave", () => { hovered = null; setActive(); });
      hit.addEventListener("focus", () => setHover(item)); hit.addEventListener("blur", () => { hovered = null; setActive(); });
      pointers.append(hit);
    });
    setActive();
  }
  function setActive() {
    const usable = (item) => item?.available && !item.stale;
    const item = enabled && !unavailable && (usable(hovered) ? hovered : usable(pinned) ? pinned : null);
    for (const field of fields) field.label?.classList?.toggle("is-source-active", field === item);
    for (const el of [imageOverlay, pointers]) if (el) {
      el.classList.toggle("has-active", Boolean(item));
      for (const node of el.querySelectorAll("[data-source-index]")) node.classList.toggle("is-active", Number(node.dataset.sourceIndex) === fields.indexOf(item));
    }
  }
  function setHover(item) { if (!enabled) return; hovered = item; setActive(); }
  function interruptPage() {
    pendingPin = null;
    if (pageViewer?.dataset?.sourcePageAvailable === "0") {
      pageViewer.dispatchEvent(new Event("source-page-interrupt"));
    }
  }
  function revealMark(item) {
    if (!enabled || !item.available || !imageOverlay || item.stale || unavailable) return;
    const mark = imageOverlay.querySelectorAll(`[data-source-index="${fields.indexOf(item)}"]`)[0];
    if (!mark) return;
    const rect = mark.getBoundingClientRect();
    const clip = viewport?.getBoundingClientRect();
    if (clip && (rect.top < clip.top || rect.bottom > clip.bottom || rect.left < clip.left || rect.right > clip.right)) {
      viewport.scrollBy?.((rect.left + rect.right - clip.left - clip.right) / 2,
        (rect.top + rect.bottom - clip.top - clip.bottom) / 2);
    }
    if (window.matchMedia?.("(max-width: 960px)").matches) {
      viewport?.scrollIntoView({block: "center"});
    }
  }
  function togglePin(item) {
    if (!enabled || item.stale || !item.available || unavailable) return false;
    pinned = pinned === item ? null : item;
    hovered = null;
    setActive();
    for (const hit of pointers?.querySelectorAll(".source-pointer-hit") || []) hit.setAttribute("aria-pressed", String(Number(hit.dataset.sourceIndex) === fields.indexOf(pinned)));
    return true;
  }
  for (const marker of document.querySelectorAll("[data-field-source-marker], [data-field-source-pending]")) {
    const input = document.getElementById(marker.dataset.fieldSourceMarker || marker.dataset.fieldSourcePending);
    if (!input) continue;
    const group = marker.parentElement;
    const label = group?.querySelector("label");
    const notice = group?.querySelector("[data-field-source-notice]");
    const jump = pageViewer && group?.querySelector("[data-field-source-jump]");
    const place = group?.querySelector("[data-source-place]");
    const item = { marker, input, label, notice, jump, place, stale: false,
      get sourcePage() {
        const pages = new Set(boxesFor(marker, null).map((box) => Number(box.page)));
        return pages.size === 1 ? pages.values().next().value : null;
      },
    };
    fields.push(item);
    place?.addEventListener("click", () => {
      if (manual.delete(marker)) {
        if (pinned === item) pinned = null;
        render();
      } else startPlacement(item);
    });
    marker.dataset.sourceIndex = String(fields.length - 1);
    input.addEventListener("focus", () => setHover(item)); input.addEventListener("blur", () => { hovered = null; setActive(); });
    input.addEventListener("mouseenter", () => setHover(item)); input.addEventListener("mouseleave", () => { hovered = null; setActive(); });
    label?.addEventListener("mouseenter", () => setHover(item)); label?.addEventListener("mouseleave", () => { hovered = null; setActive(); });
    function selectSource(event) {
      if (!enabled || item.stale || unavailable) return;
      interruptPage();
      const sourcePage = item.sourcePage;
      if (item.available) {
        togglePin(item);
        event.preventDefault();
        if (pinned === item) revealMark(item);
      } else if (sourcePage && sourcePage !== loadedPage && pageViewer) {
        const request = new CustomEvent("source-page-request", { detail: sourcePage, cancelable: true });
        if (!pageViewer.dispatchEvent(request)) {
          pendingPin = item;
          event.preventDefault();
          pageViewer.scrollIntoView({ block: "nearest" });
        }
      }
    }
    label?.addEventListener("click", selectSource);
    jump?.addEventListener("click", selectSource);
    if (label) label.style.cursor = "pointer";
    function changed() {
      if (placing === item) stopPlacement();
      if (manual.get(marker)?.value !== input.value) manual.delete(marker);
      item.stale = input.value !== marker.dataset.sourceValue;
      if (item.stale && pinned === item) pinned = null;
      report(item, item.stale ? "Значение изменено вручную. Источник для него не размечен." : ""); render();
    }
    input.addEventListener("input", changed);
    input.addEventListener("change", changed);
  }
  if (visibilityToggle && !fields.length) visibilityToggle.hidden = true;
  visibilityToggle?.addEventListener("click", () => {
    stopPlacement();
    enabled = !enabled;
    visibilityToggle.setAttribute("aria-checked", String(enabled));
    hovered = null;
    pendingPin = null;
    for (const item of fields) if (item.label) item.label.style.cursor = enabled ? "pointer" : "";
    render();
  });
  pageViewer?.addEventListener("source-page-cancel", () => { pendingPin = null; });
  image.addEventListener("source-marks", ({ detail: { page, frame, marks } }) => {
    if (!frame || frame !== image.dataset.documentFrame || page !== loadedPage) return;
    searching = false;
    for (const item of fields) {
      const mark = marks[item.input.id === "review-issuing-court" ? "court" : item.input.id];
      if (!mark?.boxes?.length || mark.value !== item.marker.dataset.sourceValue) continue;
      if (boxesFor(item.marker, null, true).some((box) => box.page < page)) continue;
      recovered.set(item.marker, { ...mark, frame });
      if (placing === item && item.input.value === mark.value) stopPlacement();
    }
    render();
  });
  image.addEventListener("source-pagechange", () => {
    stopPlacement();
    loadedPage = Number(image.dataset.loadedPage || 0);
    searching = !!selectable && !!image.dataset.documentFrame;
    for (const map of [manual, recovered]) {
      for (const [marker, mark] of map) {
        if (!loadedPage || (mark.boxes[0].page === loadedPage && mark.frame !== image.dataset.documentFrame)) map.delete(marker);
      }
    }
    hovered = null;
    pinned = pendingPin?.sourcePage === loadedPage && !pendingPin.stale ? pendingPin : null;
    pendingPin = null;
    render();
    if (pinned) revealMark(pinned);
  });
  image.addEventListener("load", () => { unavailable = false; for (const item of fields) { if (item.previewError) { item.previewError = false; report(item, item.stale ? "Значение изменено вручную. Источник для него не размечен." : ""); } } syncLayout(); });
  image.addEventListener("error", () => {
    stopPlacement();
    unavailable = true; pinned = null; pendingPin = null; hovered = null;
    imageOverlay?.remove(); imageOverlay = null; pointers?.remove(); pointers = null;
    setActive();
    for (const item of fields) {
      if (item.jump) item.jump.hidden = true;
      item.previewError = !item.stale;
      if (!item.stale) report(item, "Предпросмотр документа недоступен.");
    }
  });
  if (typeof ResizeObserver === "function" && viewport) new ResizeObserver(syncLayout).observe(viewport);
  workspace?.addEventListener("scroll", render, true);
  stage.addEventListener("transitionend", render);
  if (typeof window !== "undefined") {
    window.addEventListener("keydown", (event) => {
      if (placing && event.key === "Escape") { stopPlacement(); render(); }
    });
    window.addEventListener("resize", render);
    window.addEventListener("scroll", render, { passive: true });
  }
  if (typeof MutationObserver === "function") new MutationObserver(render).observe(stage, { attributes: true, attributeFilter: ["style"] });
  syncLayout();
})();
