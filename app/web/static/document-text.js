(function () {
  "use strict";
  const layer = document.querySelector("[data-source-text-layer]");
  const viewer = layer?.closest("[data-tiff-preview]");
  if (!viewer) return;
  const image = viewer.querySelector("#source-image");
  const status = viewer.querySelector("[data-source-text-status]");
  const measure = document.createElement("canvas").getContext("2d");
  let request;
  let words = [];

  function report(message) {
    status.textContent = message;
    status.hidden = !message;
  }

  function fitWords() {
    const width = layer.clientWidth;
    const height = layer.clientHeight;
    if (!width || !height) return;
    for (const { span, word, rotation } of words) {
      const sideways = rotation === 90 || rotation === 270;
      const fontSize = sideways ? word.width * width : word.height * height;
      const wordWidth = sideways ? word.height * height : word.width * width;
      measure.font = `${fontSize}px sans-serif`;
      const naturalWidth = measure.measureText(word.text).width;
      span.style.fontSize = `${fontSize}px`;
      span.style.lineHeight = `${fontSize}px`;
      span.style.transform = `rotate(${rotation}deg) scaleX(${naturalWidth ? wordWidth / naturalWidth : 1})`;
    }
  }

  function showLines(lines, rotation) {
    if (![0, 90, 180, 270].includes(rotation)) rotation = 0;
    const fragment = document.createDocumentFragment();
    lines.forEach((line, lineIndex) => {
      if (lineIndex) fragment.append("\n");
      line.forEach((word, wordIndex) => {
        if (wordIndex) fragment.append(" ");
        const span = document.createElement("span");
        span.textContent = word.text;
        const x = word.x + ([90, 180].includes(rotation) ? word.width : 0);
        const y = word.y + ([180, 270].includes(rotation) ? word.height : 0);
        span.style.left = `${x * 100}%`;
        span.style.top = `${y * 100}%`;
        fragment.append(span);
        words.push({ span, word, rotation });
      });
    });
    layer.append(fragment);
    layer.hidden = words.length === 0;
    fitWords();
  }

  async function loadPageText() {
    request?.abort();
    request = new AbortController();
    const signal = request.signal;
    const { documentFrame, loadedPage } = image.dataset;
    const snapshot = document.querySelector('input[name="review_token"]')?.value;
    words = [];
    layer.replaceChildren();
    layer.hidden = true;
    report("");
    if (!documentFrame || !loadedPage || loadedPage === "0") return;
    const url = new URL(viewer.dataset.previewUrl, window.location.href);
    url.searchParams.set("page", loadedPage);
    let recovered = {};
    const pending = window.setTimeout(() => {
      if (!signal.aborted) report("Загружаем текст страницы и ищем источники полей…");
    }, 750);
    try {
      let response;
      for (let attempt = 0; attempt < 8; attempt += 1) {
        response = await fetch(url, {
          credentials: "same-origin", cache: "no-store",
          headers: { Accept: "application/json", "X-Document-Frame": documentFrame,
            ...(snapshot ? { "X-Review-Token": snapshot } : {}) },
          signal: AbortSignal.any([signal, AbortSignal.timeout(45000)]),
        });
        if (response.status !== 503 || attempt === 7) break;
        await new Promise((resolve) => window.setTimeout(resolve, 2000));
        if (signal.aborted) return;
      }
      if (signal.aborted) return;
      if (response.status === 409) {
        report("Страница изменилась. Обновите просмотр, чтобы выделять текст.");
        return;
      }
      if (!response.ok) throw new Error("Page text unavailable");
      const { lines, rotation, marks = {} } = await response.json();
      if (signal.aborted) return;
      report("");
      showLines(lines, rotation);
      if (snapshot === document.querySelector('input[name="review_token"]')?.value) {
        recovered = marks;
      }
      if (layer.hidden) report("На этой странице не удалось распознать текст для копирования.");
    } catch {
      if (!signal.aborted) report("Текст страницы временно недоступен. Обновите просмотр, чтобы повторить.");
    } finally {
      window.clearTimeout(pending);
      if (!signal.aborted) image.dispatchEvent(new CustomEvent("source-marks", {
        detail: { page: Number(loadedPage), frame: documentFrame, marks: recovered },
      }));
    }
  }

  // Positioned words preserve the original visual layout. Copy their DOM text
  // with the actual word/line separators, including partial word selections.
  document.addEventListener("copy", (event) => {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || !event.clipboardData) return;
    const range = selection.getRangeAt(0);
    if (!layer.contains(range.commonAncestorContainer)) return;
    event.clipboardData.setData("text/plain", range.toString());
    event.preventDefault();
  });
  new ResizeObserver(fitWords).observe(layer);
  image.addEventListener("source-pagechange", loadPageText);
  if (image.dataset.documentFrame) loadPageText();
})();
