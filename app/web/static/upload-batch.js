(function (root) {
  "use strict";

  function chunkFiles(files, maximumPerRequest) {
    if (!Number.isInteger(maximumPerRequest) || maximumPerRequest < 1) {
      throw new TypeError("Invalid per-request file limit");
    }
    const chunks = [];
    for (let start = 0; start < files.length; start += maximumPerRequest) {
      chunks.push(files.slice(start, start + maximumPerRequest));
    }
    return chunks;
  }

  const supportedSuffixes = new Set([".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp", ".heic"]);

  function supportedFilename(name) {
    return supportedSuffixes.has(name.slice(name.lastIndexOf(".")).toLowerCase());
  }

  function folderSelection(entries) {
    const documents = entries.filter(({ file }) => supportedFilename(file.name));
    // The picker and the drop API enumerate independently. Match their order
    // for the existing exact-manifest retry without sending paths to the server.
    documents.sort((a, b) => a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
    return { files: documents.map(({ file }) => file), skipped: entries.length - documents.length };
  }

  async function readDroppedFolder(items, maxFiles) {
    const documents = [];
    let skipped = 0;
    function readEntry(callback) {
      return new Promise((resolve, reject) => {
        callback(resolve, () => reject(new Error("Не удалось прочитать все файлы. Выберите папку повторно.")));
      });
    }
    async function read(entry, fallbackFile) {
      if (entry?.isDirectory) {
        const reader = entry.createReader();
        while (true) {
          const children = await readEntry(reader.readEntries.bind(reader));
          if (!children.length) return;
          for (const child of children) await read(child, null);
        }
      }
      const name = entry?.name ?? fallbackFile?.name;
      if (!name) throw new Error("Не удалось прочитать все файлы. Выберите папку повторно.");
      if (!supportedFilename(name)) {
        skipped++;
        return;
      }
      if (documents.length === maxFiles) {
        throw new Error(`За один раз можно выбрать не более ${maxFiles} файлов.`);
      }
      const file = fallbackFile ?? await readEntry(entry.file.bind(entry));
      documents.push({ file, path: (entry?.fullPath || file.name).replace(/^\//, "") });
    }
    for (const { entry, file } of items) await read(entry, file);
    const selection = folderSelection(documents);
    selection.skipped += skipped;
    return selection;
  }

  function validateFiles(files, limits) {
    if (!files.length) return "Выберите хотя бы один файл.";
    if (files.length > limits.maxFiles) {
      return `За один раз можно выбрать не более ${limits.maxFiles} файлов.`;
    }
    let totalBytes = 0;
    for (const file of files) {
      if (!supportedFilename(file.name)) {
        return "Поддерживаются PDF, JPEG, PNG, HEIC, TIFF, BMP и WebP.";
      }
      if (file.size <= 0) return "Пустые файлы не принимаются.";
      if (file.name.length > 255) return `Имя файла «${file.name.slice(0, 40)}…» слишком длинное.`;
      if (file.size > limits.maxFileBytes) {
        return `Файл «${file.name}» превышает допустимый размер.`;
      }
      totalBytes += file.size;
      if (totalBytes > limits.maxBatchBytes) {
        return `Общий размер файлов превышает ${Math.floor(limits.maxBatchBytes / (1024 * 1024))} МиБ.`;
      }
    }
    return null;
  }

  async function chunkIdempotencyKey(baseKey, chunkIndex, cryptoApi) {
    if (!/^[0-9a-f]{48}$/.test(baseKey) || !cryptoApi || !cryptoApi.subtle) {
      throw new Error("Не удалось подготовить ключ безопасного повтора.");
    }
    const bytes = new TextEncoder().encode(`${baseKey}:${chunkIndex}`);
    const digest = await cryptoApi.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0"))
      .join("")
      .slice(0, 48);
  }

  async function chunkSelectionIdempotencyKey(baseKey, chunkFingerprint, cryptoApi) {
    if (!/^[0-9a-f]{48}$/.test(baseKey) || !/^[0-9a-f]{64}$/.test(chunkFingerprint)
      || !cryptoApi || !cryptoApi.subtle) {
      throw new Error("Не удалось подготовить ключ безопасного повтора.");
    }
    const bytes = new TextEncoder().encode(`${baseKey}:${chunkFingerprint}`);
    const digest = await cryptoApi.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0"))
      .join("")
      .slice(0, 48);
  }

  async function fileFingerprintEntries(files, cryptoApi, fingerprints) {
    if (!cryptoApi || !cryptoApi.subtle) throw new Error("Не удалось проверить выбранные файлы.");
    const entries = [];
    for (const file of files) {
      let pending = fingerprints?.get(file);
      if (!pending) {
        pending = file.arrayBuffer().then((bytes) => cryptoApi.subtle.digest("SHA-256", bytes));
        fingerprints?.set(file, pending);
      }
      const digest = await pending;
      entries.push({
        name: file.name,
        size: file.size,
        lastModified: file.lastModified,
        sha256: Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join(""),
      });
    }
    return entries;
  }

  async function entriesFingerprint(entries, cryptoApi) {
    const bytes = new TextEncoder().encode(JSON.stringify(entries));
    const digest = await cryptoApi.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  function requestIdentityEntries(entries) {
    return entries.map(({ name, size, sha256 }) => ({ name, size, sha256 }));
  }

  async function filesFingerprint(files, cryptoApi) {
    return entriesFingerprint(
      requestIdentityEntries(await fileFingerprintEntries(files, cryptoApi)),
      cryptoApi,
    );
  }

  async function transportManifest(files, cryptoApi, fingerprints) {
    const entries = await fileFingerprintEntries(files, cryptoApi, fingerprints);
    return requestIdentityEntries(entries).map(({ name, size, sha256 }) => ({
      filename: name,
      size,
      sha256,
    }));
  }

  async function requestKeyDigest(requestKey) {
    const prefix = new TextEncoder().encode("sro-robot/upload-transport-request-key/v1\0");
    const rawKey = Uint8Array.from(requestKey.match(/.{2}/g), (byte) => Number.parseInt(byte, 16));
    const bytes = new Uint8Array(prefix.length + rawKey.length);
    bytes.set(prefix);
    bytes.set(rawKey, prefix.length);
    const digest = await root.crypto.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  const checkBatchMessage = "Не удалось подтвердить загрузку. Откройте историю загрузок, чтобы проверить, какие файлы приняты.";

  async function readTransport(url, fetchImpl, wait = ms => new Promise(resolve => setTimeout(resolve, ms)), allowMissing = false) {
    for (const delay of [0, 750, 2500]) {
      if (delay) await wait(delay);
      try {
        const response = await fetchImpl(url, {
          credentials: "same-origin", cache: "no-store", redirect: "error",
          headers: { Accept: "application/json" }, signal: AbortSignal.timeout(10000),
        });
        if (response.redirected) break;
        if (response.ok) return await response.json();
        if (allowMissing && response.status === 404) return null;
        if ((response.status < 500 && response.status !== 408) || response.headers?.get("Retry-After")) break;
      } catch (_) { /* A read is safe to repeat after a disconnect. */ }
    }
    throw new Error(checkBatchMessage);
  }

  async function lookupTransport(options) {
    const result = await readTransport(
      options.endpoint + "?request_key=" + options.requestKey, options.fetchImpl, options.wait,
    );
    if (!Array.isArray(result?.batches) || result.batches.length > 1) throw new Error(checkBatchMessage);
    if (!result.batches.length) return null;
    return verifyManifest(result.batches[0], options);
  }

  async function verifyManifest(batch, options) {
    const size = batch?.files_per_chunk;
    if (!/^[0-9a-f]{32}$/.test(batch?.id || "") || !Number.isSafeInteger(size) || size < 1
        || (options.id ? batch.id !== options.id : batch.request_key_sha256 !== await requestKeyDigest(options.requestKey))
        || batch.file_count !== options.files.length || JSON.stringify(batch.files) !== JSON.stringify(options.files)
        || !Array.isArray(batch.chunks) || batch.chunks.length !== Math.ceil(batch.file_count / size)
        || !batch.chunks.every((part, i) => part?.index === i && (part.accepted === true
          ? Number.isSafeInteger(part.operation_id) && part.operation_id > 0
          : part.accepted === false && part.operation_id === null))) throw new Error(checkBatchMessage);
    return batch;
  }

  async function registerTransportBatch(options) {
    const headers = { Accept: "application/json", "Content-Type": "application/json" };
    if (options.employee) headers["X-Office-Employee"] = options.employee;
    let response;
    try {
      response = await options.fetchImpl(options.endpoint, {
        method: "POST", credentials: "same-origin", redirect: "error",
        signal: AbortSignal.timeout(30000), headers,
        body: JSON.stringify({
          request_key: options.requestKey,
          files_per_chunk: options.filesPerChunk,
          files: options.files,
        }),
      });
      if (response.ok) {
        const batch = await response.json();
        if (batch?.files_per_chunk === options.filesPerChunk) return await verifyManifest(batch, options);
      }
    } catch (_) { /* A registration may have committed before the connection closed. */ }
    if (response && !response.ok && response.status < 500 && response.status !== 408) {
      throw new Error((await response.json().catch(() => null))?.detail || checkBatchMessage);
    }
    const batch = await lookupTransport(options);
    if (!batch || batch.files_per_chunk !== options.filesPerChunk) throw new Error(checkBatchMessage);
    return batch;
  }

  function uploadWithProgress(url, body, xhrFactory, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = xhrFactory();
      xhr.open("POST", url, true);
      xhr.withCredentials = true;
      xhr.timeout = 300000;
      xhr.setRequestHeader("Accept", "application/json");
      xhr.upload.onprogress = (event) => onProgress?.({
        loaded: event.loaded, total: event.lengthComputable ? event.total : null,
      });
      xhr.onload = () => resolve({
        ok: xhr.status >= 200 && xhr.status < 300,
        status: xhr.status,
        url: xhr.responseURL || url,
        headers: { get: (name) => xhr.getResponseHeader?.(name) },
        json: async () => JSON.parse(xhr.responseText),
      });
      xhr.onerror = xhr.onabort = xhr.ontimeout = () => reject(new Error("Upload connection interrupted"));
      xhr.send(body);
    });
  }

  function acceptedFilesInBatch(batch) {
    return batch.chunks
      .filter((chunk) => chunk.accepted)
      .reduce((sum, chunk) => sum + Math.min(
        batch.files_per_chunk,
        batch.file_count - chunk.index * batch.files_per_chunk,
      ), 0);
  }

  // A lost POST response can follow a committed intake. Read the exact
  // receipt before considering one replay of the same immutable chunk.
  async function readChunkReceipt(options, chunk, completed) {
    const { batch } = options;
    if (!batch.files || !options.fetchImpl) return null;
    options.onRecover?.(completed);
    for (const delay of [750, 2500, 6000]) {
      await (options.wait || ((ms) => new Promise(resolve => setTimeout(resolve, ms))))(delay);
      try {
        const url = new URL("/upload-batches/" + batch.id, options.endpoint);
        const response = await options.fetchImpl(url.href, {
          credentials: "same-origin", cache: "no-store", redirect: "error",
          headers: { Accept: "application/json" }, signal: AbortSignal.timeout(10000),
        });
        if (response.status >= 500) continue;
        if (!response.ok || response.redirected) return null;
        const state = await response.json();
        if (state.id !== batch.id || state.file_count !== batch.file_count
          || state.files_per_chunk !== batch.files_per_chunk
          || JSON.stringify(state.files) !== JSON.stringify(batch.files)
          || !Array.isArray(state.chunks) || state.chunks.length !== batch.chunks.length
          || !state.chunks.every((part, i) => part.index === i && (!batch.chunks[i].accepted
            || (part.accepted === true && part.operation_id === batch.chunks[i].operation_id)))) return null;
        const receipt = state.chunks[chunk.index];
        if (receipt.accepted === false && receipt.operation_id === null) return false;
        return receipt.accepted === true && Number.isSafeInteger(receipt.operation_id)
          && receipt.operation_id > 0 ? receipt.operation_id : null;
      } catch (_) { /* Only the read can be retried without a receipt. */ }
    }
    return null;
  }

  async function sendTransportChunk(options, chunk, completed, endpoint, formData, fileCount) {
    const unknown = { complete: false, unknownOutcome: true, acceptedFiles: completed, failedChunk: chunk.index };
    for (let attempt = 0; attempt < 2; attempt++) {
      let response;
      try {
        const progress = (bytes) => options.onUploadProgress?.({
          ...bytes, chunkIndex: chunk.index, chunkCount: options.batch.chunks.length,
          acceptedFiles: completed, totalFiles: options.batch.file_count,
        });
        progress({ loaded: 0, total: null });
        response = options.xhrFactory
          ? await uploadWithProgress(endpoint.href, formData, options.xhrFactory, progress)
          : await options.fetchImpl(endpoint.href, {
            method: "POST", credentials: "same-origin", redirect: "follow",
            headers: { Accept: "application/json" }, body: formData, signal: AbortSignal.timeout(300000),
          });
      } catch (_) { /* Check the receipt below. */ }
      if (response) {
        if (response.url && new URL(response.url, endpoint).href !== endpoint.href) return unknown;
        if (response.ok) {
          const payload = await response.json().catch(() => null);
          if (payload?.batch_id === options.batch.id && payload.chunk_index === chunk.index && payload.accepted !== false
            && Number.isSafeInteger(payload.operation_id) && payload.operation_id > 0
            && Array.isArray(payload.task_ids) && payload.task_ids.length === fileCount
            && payload.task_ids.every(id => Number.isSafeInteger(id) && id > 0)) {
            return { operationId: payload.operation_id };
          }
          // A malformed successful response can be reconciled, never replayed.
        } else if (![408, 500, 502, 503, 504].includes(response.status)) {
          return { ...unknown, unknownOutcome: response.status >= 500,
            httpStatus: response.status,
            ...(response.status === 409 ? { detail: (await response.json().catch(() => null))?.detail } : {}) };
        }
      }
      const receipt = await readChunkReceipt(options, chunk, completed);
      if (receipt) return { operationId: receipt };
      if (receipt !== false || response?.ok || response?.headers?.get("Retry-After")) return unknown;
    }
    return unknown;
  }

  async function uploadTransportChunks(options) {
    let completed = acceptedFilesInBatch(options.batch);
    for (const chunk of options.batch.chunks) {
      if (chunk.accepted) continue;
      const start = chunk.index * options.batch.files_per_chunk;
      const selected = options.files.slice(start, start + options.batch.files_per_chunk);
      const formData = options.formDataFactory();
      if (options.employee) formData.append("employee", options.employee);
      for (const file of selected) formData.append("files", file, file.name);
      const endpoint = new URL(options.endpoint);
      endpoint.pathname = `${endpoint.pathname.replace(/\/upload\/?$/, "/upload-batches")}/${options.batch.id}/chunks/${chunk.index}`;
      const result = await sendTransportChunk(options, chunk, completed, endpoint, formData, selected.length);
      if (!result.operationId) return result;
      chunk.accepted = true;
      chunk.operation_id = result.operationId;
      completed += selected.length;
      if (options.onProgress) options.onProgress(completed, options.batch.file_count);
      if (options.refreshBatches) await options.refreshBatches();
    }
    if (completed !== options.files.length || completed !== options.batch.file_count) throw new Error(checkBatchMessage);
    if (options.onComplete) options.onComplete(options.batch);
    return { complete: true, unknownOutcome: false, acceptedFiles: completed };
  }

  async function chunkFingerprint(entries, chunkIndex, cryptoApi) {
    const bytes = new TextEncoder().encode(
      `${chunkIndex}:${JSON.stringify(requestIdentityEntries(entries))}`,
    );
    const digest = await cryptoApi.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  function storageCanRoundTrip(storage, storageKey) {
    if (!storage || typeof storage.getItem !== "function" || typeof storage.setItem !== "function") return false;
    const probeKey = `${storageKey}:probe`;
    try {
      storage.setItem(probeKey, "1");
      if (storage.getItem(probeKey) !== "1") {
        if (typeof storage.removeItem === "function") storage.removeItem(probeKey);
        return false;
      }
      if (typeof storage.removeItem === "function") storage.removeItem(probeKey);
      return true;
    } catch (_error) {
      try { storage.removeItem(probeKey); } catch (_ignored) { /* best effort */ }
      return false;
    }
  }

  async function resolveBatchKeys(files, generatedKey, filesPerRequest, options) {
    const primaryStorage = options.storage;
    const fallbackStorage = options.fallbackStorage;
    const primaryWritable = storageCanRoundTrip(primaryStorage, options.storageKey);
    const sourceStorage = primaryWritable ? primaryStorage : (fallbackStorage || primaryStorage);
    const otherStorage = sourceStorage === primaryStorage ? fallbackStorage : primaryStorage;
    const entries = await fileFingerprintEntries(files, options.cryptoApi, options.fingerprints);
    const fingerprint = await entriesFingerprint(requestIdentityEntries(entries), options.cryptoApi);
    const legacyFingerprint = await entriesFingerprint(entries, options.cryptoApi);
    const chunks = chunkFiles(files, filesPerRequest);
    const chunkFingerprints = [];
    for (let index = 0; index < chunks.length; index += 1) {
      const start = index * filesPerRequest;
      chunkFingerprints.push(
        await chunkFingerprint(entries.slice(start, start + filesPerRequest), index, options.cryptoApi),
      );
    }
    let stored = null;
    try { stored = JSON.parse(sourceStorage?.getItem(options.storageKey) || "null"); } catch (_error) { stored = null; }
    let fallbackStored = null;
    try { fallbackStored = JSON.parse(otherStorage?.getItem(options.storageKey) || "null"); } catch (_error) { fallbackStored = null; }
    let legacyStored = null;
    if (options.legacyStorage) {
      try {
        legacyStored = JSON.parse(options.legacyStorage.getItem(options.storageKey) || "null");
      } catch (_error) {
        legacyStored = null;
      }
    }
    const chunkKeys = {};
    const operations = {};
    const legacyBatches = {};
    if (stored && stored.version === 3 && stored.chunkKeys && typeof stored.chunkKeys === "object") {
      for (const [chunkFingerprint, key] of Object.entries(stored.chunkKeys)) {
        if (/^[0-9a-f]{64}$/.test(chunkFingerprint) && /^[0-9a-f]{48}$/.test(key)) {
          chunkKeys[chunkFingerprint] = key;
        }
      }
      if (stored.legacyBatches && typeof stored.legacyBatches === "object") {
        for (const [batchFingerprint, baseKey] of Object.entries(stored.legacyBatches)) {
          if (/^[0-9a-f]{64}$/.test(batchFingerprint) && /^[0-9a-f]{48}$/.test(baseKey)) {
            legacyBatches[batchFingerprint] = baseKey;
          }
        }
      }
      if (stored.operations && typeof stored.operations === "object") {
        for (const [chunkFingerprint, operationId] of Object.entries(stored.operations)) {
          if (/^[0-9a-f]{64}$/.test(chunkFingerprint)
            && Number.isSafeInteger(operationId) && operationId > 0) {
            operations[chunkFingerprint] = operationId;
          }
        }
      }
    } else if (stored && stored.version === 2 && stored.entries && typeof stored.entries === "object") {
      // Migrate the previous whole-batch map; per-chunk keys are derived below on an exact replay.
      for (const [batchFingerprint, baseKey] of Object.entries(stored.entries)) {
        if (/^[0-9a-f]{64}$/.test(batchFingerprint) && /^[0-9a-f]{48}$/.test(baseKey)) {
          legacyBatches[batchFingerprint] = baseKey;
        }
      }
    } else if (
      stored
      && /^[0-9a-f]{64}$/.test(stored.fingerprint || "")
      && /^[0-9a-f]{48}$/.test(stored.baseKey || "")
    ) {
      legacyBatches[stored.fingerprint] = stored.baseKey;
    }
    if (fallbackStored && fallbackStored.version === 3 && fallbackStored.chunkKeys
      && typeof fallbackStored.chunkKeys === "object") {
      for (const [chunkFingerprint, key] of Object.entries(fallbackStored.chunkKeys)) {
        if (/^[0-9a-f]{64}$/.test(chunkFingerprint) && /^[0-9a-f]{48}$/.test(key)
          && (!primaryWritable || !chunkKeys[chunkFingerprint])) chunkKeys[chunkFingerprint] = key;
      }
      if (fallbackStored.operations && typeof fallbackStored.operations === "object") {
        for (const [chunkFingerprint, operationId] of Object.entries(fallbackStored.operations)) {
          if (/^[0-9a-f]{64}$/.test(chunkFingerprint) && Number.isSafeInteger(operationId)
            && operationId > 0 && (!primaryWritable || !operations[chunkFingerprint])) operations[chunkFingerprint] = operationId;
        }
      }
      if (fallbackStored.legacyBatches && typeof fallbackStored.legacyBatches === "object") {
        for (const [batchFingerprint, baseKey] of Object.entries(fallbackStored.legacyBatches)) {
          if (/^[0-9a-f]{64}$/.test(batchFingerprint) && /^[0-9a-f]{48}$/.test(baseKey)
            && (!primaryWritable || !legacyBatches[batchFingerprint])) legacyBatches[batchFingerprint] = baseKey;
        }
      }
    }
    const validLegacy = legacyStored
      && /^[0-9a-f]{64}$/.test(legacyStored.fingerprint || "")
      && /^[0-9a-f]{48}$/.test(legacyStored.baseKey || "");
    if (validLegacy && !legacyBatches[legacyStored.fingerprint]) {
      legacyBatches[legacyStored.fingerprint] = legacyStored.baseKey;
    }
    const legacyBaseKey = legacyBatches[legacyFingerprint];
    const unresolvedExisting = Boolean(legacyBaseKey) || chunkFingerprints.some((chunkFingerprint) =>
      chunkKeys[chunkFingerprint] && !operations[chunkFingerprint]);
    if (options.requireResolved === true && unresolvedExisting) {
      throw new Error("Неизвестен результат предыдущей отправки. Сначала проверьте её в списке заданий.");
    }
    if (options.checkOnly === true) {
      return { hasUnresolved: unresolvedExisting, fingerprint, chunkFingerprints };
    }
    const keys = [];
    const newRun = options.newRun === true;
    if (newRun) {
      if (unresolvedExisting) {
        throw new Error("Неизвестен результат предыдущей отправки. Сначала проверьте её в списке заданий.");
      }
    }
    let requestBaseKey = generatedKey;
    if (newRun && options.cryptoApi && typeof options.cryptoApi.getRandomValues === "function") {
      const bytes = options.cryptoApi.getRandomValues(new Uint8Array(24));
      requestBaseKey = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
    }
    for (let index = 0; index < chunkFingerprints.length; index += 1) {
      const chunkFingerprint = chunkFingerprints[index];
      const key = (!newRun && chunkKeys[chunkFingerprint])
        || (!newRun && legacyBaseKey
          ? await chunkIdempotencyKey(legacyBaseKey, index, options.cryptoApi)
          : await chunkSelectionIdempotencyKey(requestBaseKey, chunkFingerprint, options.cryptoApi));
      chunkKeys[chunkFingerprint] = key;
      if (newRun) delete operations[chunkFingerprint];
      keys.push(key);
    }
    const migratedBaseKey = legacyBaseKey;
    if (migratedBaseKey && !newRun) delete legacyBatches[legacyFingerprint];
    // Keep unresolved keys indefinitely, but bound old, server-confirmed retry history.
    const confirmed = Object.keys(chunkKeys).filter((key) => operations[key] && !chunkFingerprints.includes(key));
    while (confirmed.length > 100) {
      const expired = confirmed.shift();
      delete chunkKeys[expired];
      delete operations[expired];
    }
    const serialized = JSON.stringify({ version: 3, chunkKeys, legacyBatches, operations });
    let activeStorage = null;
    const candidates = primaryWritable
      ? [primaryStorage, fallbackStorage]
      : [fallbackStorage, primaryStorage];
    for (const candidate of candidates) {
      if (!candidate || typeof candidate.getItem !== "function" || typeof candidate.setItem !== "function") continue;
      try {
        candidate.setItem(options.storageKey, serialized);
        if (candidate.getItem(options.storageKey) !== serialized) throw new Error("Browser storage read-back mismatch");
        activeStorage = candidate;
        break;
      } catch (_error) {
        // Try session storage or the per-page memory adapter before failing the upload.
      }
    }
    if (!activeStorage) throw new Error("Не удалось сохранить ключ безопасного повтора в браузере.");
    if (activeStorage === primaryStorage && otherStorage && otherStorage !== primaryStorage) {
      try { otherStorage.removeItem(options.storageKey); } catch (_error) { /* Primary now has the merged retry state. */ }
    }
    try {
      if (
        validLegacy
        && legacyStored.fingerprint === legacyFingerprint
        && migratedBaseKey === legacyStored.baseKey
        && options.legacyStorage
      ) {
        options.legacyStorage.removeItem(options.storageKey);
      }
    } catch (_error) { /* Old session metadata can be removed on a later successful upload. */ }
    return {
      keys,
      chunkFingerprints,
      fingerprint,
      operationIds: chunkFingerprints.map((chunkFingerprint) => operations[chunkFingerprint] || null),
      storage: activeStorage,
    };
  }

  function rememberOperation(options, chunkFingerprint, operationId) {
    if (!Number.isSafeInteger(operationId) || operationId <= 0) {
      throw new Error("Invalid intake operation identifier");
    }
    const stored = JSON.parse(options.storage.getItem(options.storageKey) || "null");
    if (!stored || stored.version !== 3 || !stored.chunkKeys || typeof stored.chunkKeys !== "object") {
      throw new Error("Retry metadata is unavailable");
    }
    const operations = stored.operations && typeof stored.operations === "object"
      ? { ...stored.operations }
      : {};
    operations[chunkFingerprint] = operationId;
    const serialized = JSON.stringify({
      version: 3,
      chunkKeys: stored.chunkKeys,
      legacyBatches: stored.legacyBatches && typeof stored.legacyBatches === "object"
        ? stored.legacyBatches
        : {},
      operations,
    });
    let savedStorage = null;
    for (const candidate of [options.storage, options.fallbackStorage]) {
      if (!candidate) continue;
      try {
        candidate.setItem(options.storageKey, serialized);
        if (candidate.getItem(options.storageKey) !== serialized) throw new Error("Retry metadata read-back mismatch");
        savedStorage = candidate;
        if (candidate === options.storage && options.fallbackStorage && options.fallbackStorage !== candidate) {
          try { options.fallbackStorage.removeItem(options.storageKey); } catch (_error) { /* best effort */ }
        }
        break;
      } catch (_error) { /* Keep the confirmed response in the fallback storage when possible. */ }
    }
    if (!savedStorage) throw new Error("Retry metadata could not be persisted");
    return savedStorage;
  }

  function clearChunkKeys(options, chunkFingerprints, keys) {
    try {
      const stored = JSON.parse(options.storage.getItem(options.storageKey) || "null");
      if (stored && stored.version === 3 && stored.chunkKeys && typeof stored.chunkKeys === "object") {
        const chunkKeys = { ...stored.chunkKeys };
        const operations = stored.operations && typeof stored.operations === "object"
          ? { ...stored.operations }
          : {};
        for (let index = 0; index < chunkFingerprints.length; index += 1) {
          if (chunkKeys[chunkFingerprints[index]] === keys[index]) {
            delete chunkKeys[chunkFingerprints[index]];
            delete operations[chunkFingerprints[index]];
          }
        }
        const legacyBatches = stored.legacyBatches && typeof stored.legacyBatches === "object"
          ? stored.legacyBatches
          : {};
        if (Object.keys(chunkKeys).length || Object.keys(legacyBatches).length || Object.keys(operations).length) {
          options.storage.setItem(options.storageKey, JSON.stringify({ version: 3, chunkKeys, legacyBatches, operations }));
        } else {
          options.storage.removeItem(options.storageKey);
        }
      }
    } catch (_error) {
      // Clearing browser storage is best-effort; it never changes server state.
    }
  }

  async function uploadChunks(options) {
    const chunks = chunkFiles(options.files, options.filesPerRequest);
    let acceptedFiles = 0;
    const operationIds = (options.operationIds || Array(chunks.length).fill(null)).slice();
    for (let index = 0; index < chunks.length; index += 1) {
      const formData = options.formDataFactory();
      const key = options.idempotencyKeys
        ? options.idempotencyKeys[index]
        : await chunkIdempotencyKey(options.baseKey, index, options.cryptoApi);
      formData.append("idempotency_key", key);
      if (options.employee) formData.append("employee", options.employee);
      for (const file of chunks[index]) formData.append("files", file, file.name);

      try {
        const response = await options.fetchImpl(options.action, {
          method: "POST",
          credentials: "same-origin",
          redirect: "follow",
          headers: { Accept: "application/json" },
          body: formData,
        });
        const responsePath = new URL(response.url || options.action, options.action).pathname;
        const actionPath = new URL(options.action).pathname;
        if (!response.ok || responsePath !== actionPath) {
          return {
            complete: false,
            acceptedFiles,
            failedChunk: index + 1,
            totalChunks: chunks.length,
            unknownOutcome: response.status >= 500 || responsePath === "/login",
            httpStatus: response.status,
            ...(response.status === 409 ? { detail: (await response.json().catch(() => null))?.detail } : {}),
          };
        }
        const payload = await response.json();
        if (!payload || !Number.isSafeInteger(payload.operation_id) || payload.operation_id <= 0
          || !Array.isArray(payload.task_ids) || payload.task_ids.length !== chunks[index].length
          || payload.task_ids.some((taskId) => !Number.isSafeInteger(taskId) || taskId <= 0)) {
          return {
            complete: false,
            acceptedFiles,
            failedChunk: index + 1,
            totalChunks: chunks.length,
            unknownOutcome: true,
          };
        }
        operationIds[index] = payload.operation_id;
        if (options.onOperation) options.onOperation(payload.operation_id, index);
      } catch (_error) {
        return {
          complete: false,
          acceptedFiles,
          failedChunk: index + 1,
          totalChunks: chunks.length,
          unknownOutcome: true,
        };
      }
      acceptedFiles += chunks[index].length;
      if (options.onProgress) options.onProgress(acceptedFiles, options.files.length);
    }
    return {
      complete: true,
      acceptedFiles,
      totalChunks: chunks.length,
      unknownOutcome: false,
      operationIds,
    };
  }

  function dispatchMixedUploadAccepted(target, batch) {
    if (!target || typeof target.CustomEvent !== "function"
      || typeof target.dispatchEvent !== "function"
      || !batch || typeof batch.id !== "string") return false;
    const detail = { batch_id: batch.id };
    const receipt = batch.file_count === 1 && batch.chunks?.length === 1 ? batch.chunks[0] : null;
    if (receipt?.accepted && Number.isSafeInteger(receipt.operation_id) && receipt.operation_id > 0) {
      detail.operation_id = receipt.operation_id;
    }
    return target.dispatchEvent(new target.CustomEvent("sro:mixed-upload-accepted", { detail }));
  }

  function clipboardFiles(data) {
    const files = Array.from(data?.files || []);
    if (!files.length) {
      for (const item of data?.items || []) {
        const file = item.kind === "file" && item.getAsFile();
        if (file) files.push(file);
      }
    }
    return files.map((file, index) => {
      const extension = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
        "image/heic": "heic", "image/tiff": "tif", "image/bmp": "bmp", "application/pdf": "pdf" }[file.type];
      if (!extension || file.name.includes(".")) return file;
      return new File([file], `Снимок-${index + 1}.${extension}`, { type: file.type });
    });
  }

  const api = {
    clipboardFiles,
    folderSelection,
    readDroppedFolder,
    chunkFiles,
    validateFiles,
    chunkIdempotencyKey,
    filesFingerprint,
    transportManifest,
    registerTransportBatch,
    uploadTransportChunks,
    uploadWithProgress,
    resolveBatchKeys,
    rememberOperation,
    clearChunkKeys,
    uploadChunks,
    dispatchMixedUploadAccepted,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;

  if (typeof document === "undefined") return;
  const form = document.querySelector("form#document-upload-form");
  if (!form) return;
  const fileInput = form.querySelector('input[type="file"]');
  const button = form.querySelector('button[type="submit"]');
  const status = document.querySelector("#document-upload-status");
  const dropZone = document.querySelector("#document-drop-zone");
  const selection = document.querySelector("#drop-selection");
  const commonSubmit = form.querySelector("#common-upload-submit");
  const acceptanceProgress = form.querySelector("#upload-acceptance-progress");
  const folderInput = form.querySelector("#document-folder");
  let readingFolder = false;
  function onFilePaste(handleFiles) {
    document.addEventListener("paste", (event) => {
      if (event.defaultPrevented || event.target.isContentEditable ||
          event.target.closest?.("input:not([type=file]), textarea, select, [role=textbox]")) return;
      const files = clipboardFiles(event.clipboardData);
      if (!files.length) return;
      event.preventDefault();
      handleFiles(files);
    });
  }
  if (!form.dataset.inlineRegistry && dropZone && typeof dropZone.addEventListener === "function"
    && typeof fileInput.addEventListener === "function") {
    const renderSelection = () => {
      if (acceptanceProgress) acceptanceProgress.hidden = true;
      const count = (fileInput.files || []).length;
      if (selection) selection.textContent = count ? `Выбрано файлов: ${count}` : "";
      if (commonSubmit) commonSubmit.hidden = !count;
    };
    renderSelection();
    fileInput.addEventListener("change", () => {
      if (folderInput) status.textContent = "";
      renderSelection();
    });
    async function selectFolder(readFiles) {
      if (busy || readingFolder) return;
      readingFolder = true;
      fileInput.value = "";
      button.disabled = true;
      fileInput.disabled = true;
      folderInput.disabled = true;
      renderSelection();
      status.textContent = "Читаю папку…";
      try {
        const { files, skipped } = await readFiles();
        if (!files.length) {
          status.textContent = "В папке нет PDF или поддерживаемых изображений.";
          return;
        }
        const invalid = validateFiles(files, limits);
        if (invalid) {
          status.textContent = invalid;
          return;
        }
        const transfer = new root.DataTransfer();
        files.forEach((file) => transfer.items.add(file));
        fileInput.files = transfer.files;
        renderSelection();
        status.textContent = skipped ? `Пропущено файлов неподдерживаемых форматов: ${skipped}.` : "";
      } catch (error) {
        status.textContent = error instanceof Error ? error.message : "Не удалось прочитать папку. Выберите её повторно.";
      } finally {
        readingFolder = false;
        button.disabled = false;
        fileInput.disabled = false;
        folderInput.disabled = false;
      }
    }
    if (folderInput && "webkitdirectory" in folderInput && typeof root.DataTransfer === "function") {
      const folderButton = form.querySelector("#choose-document-folder");
      folderButton.hidden = false;
      folderButton.addEventListener("click", () => { if (!busy && !readingFolder) folderInput.click(); });
      folderInput.addEventListener("change", () => {
        const files = Array.from(folderInput.files);
        folderInput.value = "";
        if (files.length) selectFolder(() => folderSelection(
          files.map((file) => ({ file, path: file.webkitRelativePath || file.name })),
        ));
      });
    }
    dropZone.addEventListener("dragover", (event) => {
      event.preventDefault();
      dropZone.classList.add("dragover");
    });
    for (const eventName of ["dragleave", "drop"]) {
      dropZone.addEventListener(eventName, () => dropZone.classList.remove("dragover"));
    }
    dropZone.addEventListener("drop", (event) => {
      event.preventDefault();
      if (busy || readingFolder || !event.dataTransfer) return;
      const transfer = event.dataTransfer;
      if (folderInput && typeof root.DataTransfer === "function") {
        // Acquire entries during the drop event, before the browser protects the drag data.
        const items = Array.from(transfer.items || []).filter((item) => item.kind === "file")
          .map((item) => ({ entry: item.webkitGetAsEntry?.(), file: item.getAsFile() }));
        if (items.some(({ entry }) => entry?.isDirectory)) {
          selectFolder(() => readDroppedFolder(items, limits.maxFiles));
          return;
        }
      }
      if (transfer.files) {
        if (folderInput) status.textContent = "";
        fileInput.files = transfer.files;
        renderSelection();
      }
    });
    if (commonSubmit && typeof root.DataTransfer === "function") {
      onFilePaste((files) => {
        if (busy || readingFolder) return;
        const transfer = new root.DataTransfer();
        files.forEach((file) => transfer.items.add(file));
        fileInput.files = transfer.files;
        fileInput.dispatchEvent(new Event("change", { bubbles: true }));
      });
    }
  }
  let generatedBaseKey = form.querySelector('input[name="idempotency_key"]').value;
  const newRunInput = form.querySelector('input[name="new_processing_run"]');
  // Keep the storage slot name so pending v1 keys survive a code deployment.
  const storageKey = "sro-upload-batch-v1";
  let batchStorage;
  let legacyBatchStorage;
  try {
    batchStorage = root.localStorage;
  } catch (_error) {
    batchStorage = null;
  }
  try {
    legacyBatchStorage = root.sessionStorage;
  } catch (_error) {
    legacyBatchStorage = null;
  }
  const pageStorage = (() => {
    const values = new Map();
    return {
      getItem: (key) => values.has(key) ? values.get(key) : null,
      setItem: (key, value) => values.set(key, String(value)),
      removeItem: (key) => values.delete(key),
    };
  })();
  let batchKeys = null;
  let busy = false;
  root.addEventListener("beforeunload", (event) => {
    if (!busy) return;
    event.preventDefault();
    event.returnValue = "";
  });
  document.addEventListener("click", (event) => {
    const anchor = event.target.closest?.("a[href]");
    if (!busy || !anchor) return;
    if (anchor.dataset.uploadProgressLink === "true" && anchor.target === "_blank") return;
    event.preventDefault();
    status.textContent = "Файлы ещё отправляются. Дождитесь окончания загрузки перед переходом.";
  }, true);
  let memoryOnly = false;
  const recoveryPanel = typeof document.getElementById === "function"
    ? document.getElementById("upload-batch-recovery")
    : null;
  let selectedTransportBatch = null;
  let selectingTransportBatch = false;
  let batchListPage = 0;
  let listRefreshGeneration = 0;
  let batchSelectionGeneration = 0;
  const linkedResumeBatchId = new URL(
    root.location?.href || root.location?.pathname || "/",
    form.action,
  ).searchParams.get("resume_batch");
  let linkedResumeAttempted = false;
  let linkedResumeState = linkedResumeBatchId === null
    ? "none"
    : (/^[0-9a-f]{32}$/.test(linkedResumeBatchId) ? "pending" : "invalid");

  function showSelectedBatch() {
    for (const option of recoveryPanel.querySelectorAll("button[data-resume-batch]")) {
      option.setAttribute("aria-pressed", String(option.dataset.resumeBatch === selectedTransportBatch?.id));
    }
  }

  async function selectTransportBatch(batchId, { linked = false } = {}) {
    const selectionGeneration = ++batchSelectionGeneration;
    selectedTransportBatch = null;
    selectingTransportBatch = true;
    linkedResumeState = "pending";
    status.textContent = linked
      ? "Открываю указанную партию для продолжения…"
      : "Открываю выбранную партию…";
    try {
      const detail = await root.fetch(`${new URL(form.action).origin}/upload-batches/${batchId}`, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
      if (!detail.ok) throw new Error("Batch detail unavailable");
      const selected = await detail.json();
      if (selected.id !== batchId) throw new Error("Batch identity mismatch");
      if (selectionGeneration !== batchSelectionGeneration) return false;
      selectedTransportBatch = selected;
      linkedResumeState = "resolved";
      status.textContent = `Партия выбрана: ${selected.id.slice(0, 8)}. Выберите полный исходный набор из ${selected.file_count} файлов в исходном порядке и нажмите «Загрузить».`;
      return true;
    } catch (_error) {
      if (selectionGeneration === batchSelectionGeneration) {
        linkedResumeState = "failed";
        status.textContent = linked
          ? "Не удалось открыть указанную партию. Отправка заблокирована; обновите список или выберите партию вручную."
          : "Не удалось открыть партию. Список будет обновлён; повторите выбор.";
      }
      return false;
    } finally {
      if (selectionGeneration === batchSelectionGeneration) selectingTransportBatch = false;
    }
  }

  async function openLinkedResumeIfNeeded() {
    if (linkedResumeState === "invalid") {
      linkedResumeAttempted = true;
      linkedResumeState = "failed";
      status.textContent = "Некорректная ссылка продолжения. Отправка заблокирована; выберите партию из общего списка.";
    } else if (linkedResumeBatchId && linkedResumeState === "pending" && !linkedResumeAttempted) {
      linkedResumeAttempted = true;
      await selectTransportBatch(linkedResumeBatchId, { linked: true });
    }
  }

  function freshTransportRequestKey() {
    if (!root.crypto || typeof root.crypto.getRandomValues !== "function") {
      throw new Error("Не удалось подготовить ключ новой партии.");
    }
    return Array.from(root.crypto.getRandomValues(new Uint8Array(24)), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("");
  }

  async function sharedTransportIdentity(files, filesPerChunk, fingerprints) {
    const descriptors = await transportManifest(files, root.crypto, fingerprints);
    const canonical = JSON.stringify({
      files: descriptors.map(({ filename, size, sha256 }) => ({ filename, sha256, size })),
      files_per_chunk: filesPerChunk,
      version: 1,
    });
    const bytes = new TextEncoder().encode(`sro-robot/upload-transport-manifest/v1\0${canonical}`);
    const digest = await root.crypto.subtle.digest("SHA-256", bytes);
    const fingerprint = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
    return { descriptors, fingerprint, defaultRequestKey: fingerprint.slice(0, 48) };
  }

  function explicitSharedRequestKey(fingerprint) {
    const key = `sro-upload-transport-new-run-v1:${fingerprint}`;
    for (const storage of [batchStorage, pageStorage]) {
      if (!storage) continue;
      try {
        const existing = storage.getItem(key);
        if (existing && /^[0-9a-f]{48}$/.test(existing)) return existing;
        const created = freshTransportRequestKey();
        storage.setItem(key, created);
        return created;
      } catch (_error) {
        // Continue with page memory if browser storage is unavailable.
      }
    }
    return freshTransportRequestKey();
  }

  function pendingExplicitRequestKey(fingerprint) {
    const key = `sro-upload-transport-new-run-v1:${fingerprint}`;
    for (const storage of [batchStorage, pageStorage]) {
      if (!storage) continue;
      try {
        const existing = storage.getItem(key);
        if (existing && /^[0-9a-f]{48}$/.test(existing)) return existing;
      } catch (_error) {
        // Continue to the in-memory fallback if browser storage is unavailable.
      }
    }
    return null;
  }

  function currentSharedBatchId(fingerprint) {
    const key = `sro-upload-transport-current-v1:${fingerprint}`;
    for (const storage of [batchStorage, pageStorage]) {
      if (!storage) continue;
      try {
        const existing = storage.getItem(key);
        if (existing && /^[0-9a-f]{32}$/.test(existing)) return existing;
      } catch (_error) {
        // Fall back to registering the deterministic manifest identity.
      }
    }
    return null;
  }

  function rememberCurrentSharedBatchId(fingerprint, batchId) {
    const key = `sro-upload-transport-current-v1:${fingerprint}`;
    for (const storage of [batchStorage, pageStorage]) {
      if (!storage) continue;
      try {
        storage.setItem(key, batchId);
        return true;
      } catch (_error) {
        // Continue to the in-memory fallback if browser storage is unavailable.
      }
    }
    return false;
  }

  function forgetPendingExplicitRequestKey(fingerprint, expectedRequestKey) {
    const key = `sro-upload-transport-new-run-v1:${fingerprint}`;
    if (!/^[0-9a-f]{48}$/.test(expectedRequestKey || "")) return;
    for (const storage of [batchStorage, pageStorage]) {
      if (!storage) continue;
      try {
        if (storage.getItem(key) === expectedRequestKey) storage.removeItem(key);
      } catch (_error) {
        // Continue to the in-memory fallback if browser storage is unavailable.
      }
    }
  }

  async function clearPendingExplicitRequestKeyForBatch(fingerprint, batch) {
    const requestKey = pendingExplicitRequestKey(fingerprint);
    if (!requestKey || !batch || !/^[0-9a-f]{64}$/.test(batch.request_key_sha256 || "")) return;
    const fingerprintOfKey = await requestKeyDigest(requestKey);
    if (fingerprintOfKey === batch.request_key_sha256) {
      forgetPendingExplicitRequestKey(fingerprint, requestKey);
    }
  }

  async function refreshTransportBatches() {
    if (!recoveryPanel) return;
    const generation = ++listRefreshGeneration;
    try {
      const response = await root.fetch(`${new URL(form.action).origin}/upload-batches?unfinished=true&page=${batchListPage}`, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
      if (!response.ok) throw new Error("Batch list unavailable");
      const payload = await response.json();
      if (generation !== listRefreshGeneration) return;
      recoveryPanel.replaceChildren();
      const batches = Array.isArray(payload.batches) ? payload.batches : [];
      recoveryPanel.parentElement.hidden = !batches.length && !batchListPage;
      const renderPager = () => {
        const pager = document.createElement("p");
        pager.className = "upload-batch-pagination";
        if (batchListPage > 0) {
          const newer = document.createElement("button");
          newer.type = "button";
          newer.className = "btn-secondary";
          newer.textContent = "Новее →";
          newer.addEventListener("click", () => {
            batchListPage = Math.max(0, batchListPage - 1);
            refreshTransportBatches();
          });
          pager.appendChild(newer);
        }
        if (payload.has_more) {
          const older = document.createElement("button");
          older.type = "button";
          older.className = "btn-secondary";
          older.textContent = "Старее →";
          older.addEventListener("click", () => {
            batchListPage += 1;
            refreshTransportBatches();
          });
          pager.appendChild(older);
        }
        if (pager.childElementCount) recoveryPanel.appendChild(pager);
      };
      if (!batches.length) {
        const empty = document.createElement("p");
        empty.className = "muted";
        empty.textContent = batchListPage
          ? "На этой странице больше нет партий загрузки."
          : "Общих партий загрузки пока нет.";
        recoveryPanel.appendChild(empty);
        renderPager();
        await openLinkedResumeIfNeeded();
        return;
      }
      const container = document.createElement("div");
      container.className = "table-container";
      container.tabIndex = 0;
      container.setAttribute("role", "region");
      container.setAttribute("aria-label", "Партии загрузки");
      const table = document.createElement("table");
      table.className = "table";
      table.setAttribute("role", "table");
      const header = table.createTHead().insertRow();
      for (const title of ["Партия", "Добавлено", "Файлы", "Приём файлов", "Действия"]) {
        const column = document.createElement("th");
        column.scope = "col";
        column.textContent = title;
        header.append(column);
      }
      const tableBody = table.createTBody();
      container.append(table);
      recoveryPanel.append(container);
      const formatTime = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" });
      for (const batch of batches) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "btn";
        button.dataset.variant = "outline";
        button.dataset.resumeBatch = batch.id;
        button.textContent = "Продолжить загрузку";
        button.setAttribute("aria-pressed", String(selectedTransportBatch?.id === batch.id));
        button.addEventListener("click", async () => {
          if (busy) return;
          button.disabled = true;
          await selectTransportBatch(batch.id);
          button.disabled = false;
          showSelectedBatch();
        });
        const workLink = document.createElement("a");
        workLink.className = "btn";
        workLink.dataset.variant = "ghost";
        workLink.href = `${new URL(form.action).origin}/upload-batches/${batch.id}/work`;
        workLink.textContent = "Открыть партию";
        const row = tableBody.insertRow();
        row.setAttribute("role", "row");
        const label = batch.id.slice(0, 8);
        const files = acceptedFilesInBatch(batch);
        const time = new Date(batch.created_at);
        row.insertCell().textContent = label;
        row.insertCell().textContent = batch.created_at && !Number.isNaN(time.valueOf()) ? formatTime.format(time) : "—";
        row.insertCell().textContent = `${files} из ${batch.file_count}`;
        const status = document.createElement("span");
        status.className = "status";
        status.dataset.state = files === batch.file_count ? "done" : "needs_review";
        status.textContent = files === batch.file_count ? "Приняты" : files ? "Приняты частично" : "Ожидает файлов";
        row.insertCell().append(status);
        const actions = row.insertCell();
        workLink.setAttribute("aria-label", `Открыть партию ${label}`);
        button.setAttribute("aria-label", `Продолжить загрузку партии ${label}`);
        actions.append(workLink);
        if (files < batch.file_count) actions.append(button);
      }
      renderPager();
      await openLinkedResumeIfNeeded();
      showSelectedBatch();
    } catch (_error) {
      if (generation !== listRefreshGeneration) return;
      recoveryPanel.parentElement.hidden = false;
      recoveryPanel.textContent = "Список незавершённых партий временно недоступен.";
      if (linkedResumeState === "pending" || linkedResumeState === "invalid") {
        linkedResumeAttempted = true;
        linkedResumeState = "failed";
        status.textContent = "Не удалось открыть список и проверить указанную партию. Отправка заблокирована до повторной проверки.";
      }
    }
  }

  async function resolveSharedTransport(files, selectedBatchAtSubmit, newProcessingRun) {
    // Reuse only within this submission; every later attempt reads fresh bytes.
    const fingerprints = new WeakMap();
    await resolveBatchKeys(files, generatedBaseKey, Number(form.dataset.filesPerRequest), {
      cryptoApi: root.crypto,
      storage: batchStorage,
      fallbackStorage: legacyBatchStorage || pageStorage,
      legacyStorage: legacyBatchStorage,
      storageKey,
      newRun: false,
      checkOnly: true,
      requireResolved: true,
      fingerprints,
    });

    const filesPerRequest = Number(form.dataset.filesPerRequest);
    const identity = await sharedTransportIdentity(files, filesPerRequest, fingerprints);
    const descriptors = identity.descriptors;
    const requestKey = newProcessingRun
      ? explicitSharedRequestKey(identity.fingerprint)
      : identity.defaultRequestKey;
    const options = {
      endpoint: `${new URL(form.action).origin}/upload-batches`,
      employee: form.dataset.employee, requestKey, filesPerChunk: Math.min(2, filesPerRequest),
      files: descriptors, fetchImpl: root.fetch.bind(root),
    };
    const id = selectedBatchAtSubmit?.id || (!newProcessingRun && currentSharedBatchId(identity.fingerprint));
    let batch;
    if (id) {
      batch = await readTransport(`${options.endpoint}/${id}`, options.fetchImpl, undefined, !selectedBatchAtSubmit);
      if (batch || selectedBatchAtSubmit) await verifyManifest(batch, { id, files: descriptors });
    }
    // Retain the accepted receipts and original chunk boundaries of older batches.
    if (!batch) batch = await lookupTransport(options);
    if (!batch) batch = await registerTransportBatch(options);
    const batchIdentityStored = rememberCurrentSharedBatchId(identity.fingerprint, batch.id);
    if (batchIdentityStored) await clearPendingExplicitRequestKeyForBatch(identity.fingerprint, batch);
    return { batch, identity };
  }

  async function processSharedTransport(files, selectedBatchAtSubmit, newProcessingRun) {
    const { batch, identity } = await resolveSharedTransport(files, selectedBatchAtSubmit, newProcessingRun);
    selectedTransportBatch = batch;
    // The intent applies to this plan only. Resuming it must use its existing ID.
    if (newRunInput) newRunInput.checked = false;
    const progressText = document.createTextNode("");
    const workLink = document.createElement("a");
    workLink.href = `${new URL(form.action).origin}/upload-batches/${batch.id}/work`;
    workLink.target = "_blank";
    workLink.rel = "noopener";
    workLink.dataset.uploadProgressLink = "true";
    workLink.textContent = "Посмотреть результаты в новой вкладке";
    status.replaceChildren(progressText, document.createTextNode(" Не закрывайте эту вкладку до окончания отправки. "), workLink);
    if (acceptanceProgress) {
      acceptanceProgress.hidden = false;
      acceptanceProgress.setAttribute("aria-valuemax", String(files.length));
    }
    let previousAccepted;
    const showUploadStatus = (message, accepted) => {
      if (progressText.data !== message) progressText.data = message;
      if (acceptanceProgress && previousAccepted !== accepted) {
        previousAccepted = accepted;
        acceptanceProgress.setAttribute("aria-valuenow", String(accepted));
        acceptanceProgress.firstElementChild.style.width = `${100 * accepted / files.length}%`;
      }
    };
    showUploadStatus("Начинаю отправку файлов на сервер.", acceptedFilesInBatch(batch));
    const result = await uploadTransportChunks({
      endpoint: form.action,
      employee: form.dataset.employee,
      batch,
      files,
      formDataFactory: () => new FormData(),
      fetchImpl: root.fetch.bind(root),
      xhrFactory: typeof root.XMLHttpRequest === "function" ? () => new root.XMLHttpRequest() : undefined,
      onRecover: (accepted) => showUploadStatus("Проверяем, какие файлы уже приняты. Оставьте вкладку открытой.", accepted),
      onUploadProgress: ({loaded, total, chunkIndex, chunkCount, acceptedFiles, totalFiles}) => {
        const mb = (bytes) => (bytes / (1024 * 1024)).toFixed(1);
        const percent = total ? Math.min(100, Math.floor(loaded * 100 / total)) : null;
        const transferred = total ? `${mb(loaded)} из ${mb(total)} МБ (${percent}%)` : `${mb(loaded)} МБ`;
        showUploadStatus(`Принято сервером ${acceptedFiles} из ${totalFiles} файлов. Часть ${chunkIndex + 1} из ${chunkCount}: ${transferred}.${percent === 100 ? " Файлы переданы; ожидаем подтверждение сервера." : ""}`, acceptedFiles);
      },
      onProgress: (accepted, total) => { showUploadStatus(`Принято сервером ${accepted} из ${total} файлов. Принятые документы сохранены.`, accepted); },
      onComplete: (acceptedBatch) => dispatchMixedUploadAccepted(root, acceptedBatch),
    });
    if (acceptanceProgress && result.complete) acceptanceProgress.hidden = true;
    await refreshTransportBatches();
    if (result.complete) {
      if (selectedTransportBatch?.id === batch.id) selectedTransportBatch = null;
      rememberCurrentSharedBatchId(identity.fingerprint, batch.id);
      const link = document.createElement("a");
      const target = new URL("/upload-batches/" + batch.id + "/work", form.action);
      if (batch.file_count === 1) {
        target.searchParams.set("open_document", "1");
        const registry = new URL(root.location.href).searchParams.get("return_registry");
        if (["persons", "organizations", "assignments"].includes(registry)) target.searchParams.set("registry", registry);
      }
      link.href = target.href;
      link.textContent = batch.file_count === 1 ? "Открыть документ" : "Открыть результаты";
      status.replaceChildren(document.createTextNode("Все части приняты. "), link);
    } else {
      status.textContent = result.detail || (result.unknownOutcome
        ? `Загрузка прервалась: принято ${result.acceptedFiles} из ${files.length} файлов. Ответ на часть ${result.failedChunk + 1} не подтверждён. Выберите эту партию, затем нажмите «Загрузить», чтобы продолжить.`
        : result.httpStatus === 403 || result.httpStatus === 401
          ? "Войдите под своей учётной записью и продолжите загрузку из истории."
          : result.httpStatus === 429 ? "Сервис занят. Продолжите эту загрузку позже из истории."
          : `Часть ${result.failedChunk + 1} не принята. Ранее принятые части сохранены. Проверьте формат и размер файлов этой части.`);
    }
  }

  const limits = {
    maxFiles: Number(form.dataset.maxFiles),
    maxFileBytes: Number(form.dataset.maxFileBytes),
    maxBatchBytes: Number(form.dataset.maxBatchBytes),
  };

  if (form.dataset.inlineRegistry) {
    installRegistryUpload();
    return;
  }

  function installRegistryUpload() {
    const registry = form.dataset.inlineRegistry;
    const container = document.getElementById("registry-results");
    const storageSlot = `sro-registry-uploads:${form.dataset.employee}:${registry}`;
    const shortcut = dropZone.querySelector("kbd");
    if (/Mac|iPhone|iPad/.test(root.navigator.platform)) shortcut.textContent = "⌘ V";
    const batchPrefix = storageSlot + ":";
    const updateKey = storageSlot + "-updated";
    const validBatch = (id) => /^[a-f0-9]{32}$/.test(id);
    // One key per batch prevents two tabs from overwriting each other's uploads.
    // Keep an in-page fallback when persistent storage is blocked.
    const unsynced = new Map();
    function storeBatch(id, order) {
      try {
        if (order === null) root.localStorage.removeItem(batchPrefix + id);
        else root.localStorage.setItem(batchPrefix + id, String(order));
        unsynced.delete(id);
        return true;
      } catch (_) {
        unsynced.set(id, order);
        return false;
      }
    }

    try {
      const legacy = root.sessionStorage.getItem(storageSlot);
      if (legacy !== null) {
        const ids = legacy.split(",").filter(validBatch);
        const now = Date.now();
        const migrated = ids.map((id, index) => {
          try { if (root.localStorage.getItem(batchPrefix + id) !== null) return true; } catch (_) {}
          return storeBatch(id, now - index);
        });
        if (migrated.every(Boolean)) root.sessionStorage.removeItem(storageSlot);
      }
    } catch (_) {}

    const pendingRefresh = new Set();
    let activeRefreshes = 0;
    function runRefreshes() {
      while (pendingRefresh.size && activeRefreshes < 4) {
        const refresh = pendingRefresh.values().next().value;
        pendingRefresh.delete(refresh);
        activeRefreshes++;
        refresh().finally(() => {
          activeRefreshes--;
          runRefreshes();
        });
      }
    }
    function scheduleRefresh(refresh) {
      pendingRefresh.add(refresh);
      runRefreshes();
    }

    function showResults(id, justUploaded = false, position = 0) {
      if (!validBatch(id)) return;
      container.querySelector(`[data-batch="${id}"]`)?.remove();
      const panel = document.createElement("div");
      panel.className = "registry-results";
      panel.dataset.batch = id;
      const list = document.createElement("ul");
      const close = document.createElement("button");
      close.type = "button";
      close.textContent = "×";
      close.setAttribute("aria-label", "Скрыть результаты загрузки");
      close.onclick = () => { panel.remove(); storeBatch(id, null); };
      panel.append(list, close);
      container.insertBefore(panel, container.children[position] || null);

      let last = "";
      let timer;
      let generation = 0;
      let interruptions = 0;
      const schedule = () => scheduleRefresh(refresh);
      async function refresh() {
        if (!panel.isConnected || document.hidden) return;
        root.clearTimeout(timer);
        const current = ++generation;
        try {
          const response = await root.fetch(`/upload-batches/${id}/recognition`, {
            headers: { Accept: "application/json" }, redirect: "error", cache: "no-store", signal: AbortSignal.timeout(15000),
          });
          if (!response.ok) throw new Error();
          const received = await response.json();
          if (current !== generation || !panel.isConnected) return;
          interruptions = 0;
          const rows = received.filter((row) => row.card_reviewed !== true && row.status !== "rejected");
          if (!rows.length && received.length) {
            panel.remove();
            storeBatch(id, null);
            if (justUploaded && !busy && !status.textContent && received.every(row => row.card_reviewed)) {
              status.textContent = received.length === 1 ? "Карточка уже сохранена." : "Карточки уже сохранены.";
            }
            return;
          }
          justUploaded = false;
          const resumeNeeded = rows.some(row => row.task_id === null);
          const compact = rows.length > 3;
          const overview = compact && [
            ["В работе", rows.filter(file => ["new", "recognizing"].includes(file.status)).length],
            ["К сверке", rows.filter(file => file.status === "needs_review").length],
            ["Требуют внимания", rows.filter(file => file.status === "failed").length],
          ].filter(([, count]) => count).map(([title, count]) => `${title}: ${count}`).join(" · ");
          const snapshot = JSON.stringify(compact ? [rows[0].filename, rows.length, overview, resumeNeeded] : rows);
          if (snapshot !== last) {
            // The batch page owns longer lists. Keep direct review links for a few remaining files.
            list.replaceChildren(...(compact ? rows.slice(0, 1) : rows).map((row) => {
              const item = document.createElement("li");
              const name = document.createElement("strong");
              const label = document.createElement("span");
              if (compact) {
                name.textContent = `${row.filename} и ещё ${rows.length - 1}`;
                label.textContent = overview;
                const link = document.createElement("a");
                link.href = `/upload-batches/${id}/work`;
                link.textContent = "Открыть результаты";
                item.append(name, label, link);
                return item;
              }
              name.textContent = row.filename;
              label.textContent = ({
                new: "В очереди", recognizing: "Распознаём…", needs_review: "К сверке",
                failed: "Не удалось распознать", duplicate: "Возможный дубль",
                approved: "Проверено", writing: "В обработке", awaiting_preview: "На проверке", done: "Готово",
              })[row.status] || "Загрузка не подтверждена";
              item.append(name, label);
              if (Number.isSafeInteger(row.task_id) && row.task_id > 0) {
                const link = document.createElement("a");
                link.href = `/tasks/${row.task_id}?registry=${registry}`;
                link.textContent = row.status === "needs_review" ? "Проверить данные" : "Открыть";
                item.append(link);
              }
              return item;
            }));
            if (resumeNeeded) {
              const resume = document.createElement("button");
              resume.type = "button";
              resume.textContent = "Выбрать те же файлы и продолжить";
              resume.onclick = () => {
                const picker = fileInput.cloneNode();
                picker.removeAttribute("id");
                picker.onchange = () => addFiles(Array.from(picker.files), { id });
                picker.click();
              };
              const item = document.createElement("li");
              item.append(resume);
              list.append(item);
            }
            last = snapshot;
          }
          if (rows.some((row) => ["new", "recognizing"].includes(row.status))) timer = root.setTimeout(schedule, 2500);
        } catch (_) {
          if (current !== generation || !panel.isConnected) return;
          if (++interruptions <= 3) {
            if (!list.childElementCount) {
              const item = document.createElement("li");
              item.textContent = "Восстанавливаем связь. Повторно добавлять файлы не нужно.";
              list.append(item);
            }
            timer = root.setTimeout(schedule, 2000 * 2 ** (interruptions - 1));
            return;
          }
          const retry = document.createElement("button");
          retry.type = "button";
          retry.textContent = "Обновить";
          retry.onclick = schedule;
          const item = document.createElement("li");
          item.append("Не удалось получить состояние файлов.", retry);
          list.replaceChildren(item);
          last = "";
        }
      }
      panel.addEventListener("refresh-results", schedule);
      schedule();
    }
    function restoreResults() {
      if (document.hidden) return;
      const orders = new Map();
      try {
        for (const key of Object.keys(root.localStorage)) {
          if (!key.startsWith(batchPrefix)) continue;
          const id = key.slice(batchPrefix.length);
          const order = root.localStorage.getItem(key);
          if (validBatch(id) && order !== null) orders.set(id, Number(order));
        }
      } catch (_) {
        for (const panel of container.children) orders.set(panel.dataset.batch, 0);
      }
      for (const [id, order] of unsynced) {
        if (order === null) orders.delete(id);
        else orders.set(id, order);
      }
      for (const panel of Array.from(container.children)) {
        if (!orders.has(panel.dataset.batch)) panel.remove();
      }
      const batches = [...orders.keys()].sort((a, b) => orders.get(b) - orders.get(a));
      for (const [position, id] of batches.entries()) {
        const panel = container.querySelector(`[data-batch="${id}"]`);
        if (panel) {
          const target = container.children[position];
          if (target !== panel) container.insertBefore(panel, target || null);
          panel.dispatchEvent(new Event("refresh-results"));
        } else {
          showResults(id, false, position);
        }
      }
    }
    document.addEventListener("visibilitychange", restoreResults);
    root.addEventListener("pageshow", (event) => { if (event.persisted) restoreResults(); });
    root.addEventListener("storage", (event) => {
      if (document.hidden || event.storageArea !== root.localStorage) return;
      if (event.key === null) return restoreResults();
      const updated = event.key === updateKey;
      if (!updated && !event.key.startsWith(batchPrefix)) return;
      const id = updated ? event.newValue?.split(":")[0] : event.key.slice(batchPrefix.length);
      if (!validBatch(id)) return;
      const panel = container.querySelector(`[data-batch="${id}"]`);
      if (root.localStorage.getItem(batchPrefix + id) === null) panel?.remove();
      else if (panel) panel.dispatchEvent(new Event("refresh-results"));
      else showResults(id);
    });
    restoreResults();

    const queue = [];
    async function addFiles(files, resume = null) {
      if (!files.length) return;
      const error = validateFiles(files, limits);
      if (error) {
        status.textContent = error;
        return;
      }
      queue.push({ files, resume });
      if (busy) return;
      busy = true;
      try {
        while (queue.length) {
          const { files: selection, resume: selected } = queue.shift();
          status.textContent = "Проверяем файлы…";
          const { batch } = await resolveSharedTransport(selection, selected, false);
          storeBatch(batch.id, Date.now());
          status.textContent = "Загружаем файлы…";
          let result;
          try {
            result = await uploadTransportChunks({
              endpoint: form.action, employee: form.dataset.employee, batch, files: selection,
              formDataFactory: () => new FormData(), fetchImpl: root.fetch.bind(root),
              onRecover: () => { status.textContent = "Проверяем приём файлов. Оставьте вкладку открытой."; },
              onProgress: (done, total) => { status.textContent = `Загружено ${done} из ${total}`; },
            });
          } finally {
            // Notify other tabs without recreating a batch they have dismissed.
            try {
              root.localStorage.setItem(updateKey, `${batch.id}:${root.crypto.randomUUID()}`);
            } catch (_) {}
          }
          let visible = true;
          try {
            visible = unsynced.has(batch.id) || root.localStorage.getItem(batchPrefix + batch.id) !== null;
          } catch (_) {}
          if (visible) showResults(batch.id, result.complete);
          if (!result.complete) throw new Error(result.detail || "Загрузка не подтверждена. Добавьте те же файлы для продолжения.");
          status.textContent = "";
        }
      } catch (error) {
        status.textContent = error instanceof TypeError || !error.message
          ? "Не удалось загрузить документы. Добавьте те же файлы повторно." : error.message;
        if (queue.length) status.append(" Остальные файлы не отправлены.");
        queue.length = 0;
      } finally {
        busy = false;
      }
    }

    form.addEventListener("submit", (event) => event.preventDefault());
    fileInput.addEventListener("change", () => {
      const files = Array.from(fileInput.files);
      fileInput.value = "";
      addFiles(files);
    });
    dropZone.addEventListener("dragover", (event) => {
      event.preventDefault();
      dropZone.classList.add("dragover");
    });
    dropZone.addEventListener("dragleave", (event) => {
      if (!dropZone.contains(event.relatedTarget)) dropZone.classList.remove("dragover");
    });
    dropZone.addEventListener("drop", (event) => {
      event.preventDefault();
      dropZone.classList.remove("dragover");
      addFiles(Array.from(event.dataTransfer.files));
    });
    onFilePaste(addFiles);
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy || readingFolder) return;
    if (selectingTransportBatch) {
      status.textContent = "Подождите, пока выбранная партия откроется.";
      return;
    }
    if (["pending", "failed", "invalid"].includes(linkedResumeState)) {
      status.textContent = "Сначала подтвердите точную партию в общем списке. Файлы не отправлены.";
      return;
    }
    const files = Array.from(fileInput.files || []);
    const validationError = validateFiles(files, limits);
    if (validationError) {
      status.textContent = validationError;
      return;
    }

    const sharedTransport = form.dataset.mixedBatch === "true"
      || Boolean(selectedTransportBatch)
      || linkedResumeState === "resolved";
    if (sharedTransport) {
      if (selectedTransportBatch && newRunInput && newRunInput.checked) {
        status.textContent = "Снимите флаг нового запуска, чтобы продолжить выбранную партию. Для нового запуска сначала завершите текущий.";
        return;
      }
      busy = true;
      button.disabled = true;
      fileInput.disabled = true;
      if (newRunInput) newRunInput.disabled = true;
      const submitLabel = button.textContent;
      button.textContent = "Загружаю партию…";
      status.textContent = "Проверяю файлы и сохраняю план партии…";
      try {
        await processSharedTransport(files, selectedTransportBatch, Boolean(newRunInput && newRunInput.checked));
      } catch (error) {
        await refreshTransportBatches();
        status.textContent = error && error.message
          ? error.message
          : "Не удалось продолжить партию. Проверьте её состояние в списке перед повтором.";
      } finally {
        busy = false;
        button.disabled = false;
        fileInput.disabled = false;
        if (newRunInput) newRunInput.disabled = false;
        button.textContent = submitLabel;
      }
      return;
    }

    busy = true;
    button.disabled = true;
    fileInput.disabled = true;
    button.textContent = "Загрузка…";
    status.textContent = `Отправлено 0 из ${files.length} файлов.`;
    let keysReady = false;
    try {
      batchKeys = await resolveBatchKeys(files, generatedBaseKey, Number(form.dataset.filesPerRequest), {
        cryptoApi: root.crypto,
        storage: batchStorage,
        fallbackStorage: legacyBatchStorage || pageStorage,
        legacyStorage: legacyBatchStorage,
        storageKey,
        newRun: Boolean(newRunInput && newRunInput.checked),
      });
      batchStorage = batchKeys.storage;
      memoryOnly = batchStorage === pageStorage;
      keysReady = true;
    } catch (error) {
      var preparationError = error;
    }

    if (!keysReady) {
      busy = false;
      button.disabled = false;
      fileInput.disabled = false;
      button.textContent = "Повторить подготовку загрузки";
      status.textContent = preparationError && preparationError.message
        ? preparationError.message
        : "Не удалось подготовить безопасный повтор. Файлы не отправлялись.";
      return;
    }

    let result;
    try {
      result = await uploadChunks({
        action: form.action,
        employee: form.dataset.employee,
        idempotencyKeys: batchKeys.keys,
        files,
        filesPerRequest: Number(form.dataset.filesPerRequest),
        operationIds: batchKeys.operationIds,
        onOperation: (operationId, index) => {
          batchKeys.storage = rememberOperation(
            { storage: batchKeys.storage, fallbackStorage: legacyBatchStorage || pageStorage, storageKey },
            batchKeys.chunkFingerprints[index],
            operationId,
          );
        },
        cryptoApi: root.crypto,
        formDataFactory: () => new FormData(),
        fetchImpl: root.fetch.bind(root),
        onProgress: (accepted, total) => {
          status.textContent = `Отправлено ${accepted} из ${total} файлов.`;
        },
      });
    } catch (_error) {
      result = {
        complete: false,
        acceptedFiles: 0,
        failedChunk: 1,
        totalChunks: Math.ceil(files.length / Number(form.dataset.filesPerRequest)),
        unknownOutcome: true,
      };
    }

    busy = false;
    if (result.complete) {
      button.textContent = "Принято";
      status.textContent = `Принято ${result.acceptedFiles} файлов. Открываю список карточек для проверки…`;
      const validOperationIds = result.operationIds.filter(
        (operationId) => Number.isSafeInteger(operationId) && operationId > 0,
      );
      if (validOperationIds.length !== result.totalChunks || validOperationIds.length > 100) {
        button.disabled = false;
        fileInput.disabled = false;
        button.textContent = "Повторить с теми же файлами";
        status.textContent = "Загрузка принята, но список операций не подтверждён. Повтор безопасно запросит прежние операции.";
        return;
      }
      const resultsPath = "/debtors/intake";
      const registry = new URL(root.location.href || "/", "http://localhost").searchParams.get("registry");
      const registryQuery = ["persons", "organizations", "assignments"].includes(registry) ? `&registry=${registry}` : "";
      root.setTimeout(() => root.location.assign(`${resultsPath}?intake=${validOperationIds.join(",")}${registryQuery}`), 500);
      return;
    }

    button.disabled = false;
    fileInput.disabled = false;
    if (result.detail) {
      button.textContent = "Загрузить";
      status.textContent = result.detail;
      return;
    }
    if (!result.unknownOutcome && result.httpStatus >= 400 && result.httpStatus < 500) {
      if (result.acceptedFiles > 0 && batchKeys) {
        const failedIndex = result.failedChunk - 1;
        clearChunkKeys(
          { storage: batchKeys.storage, storageKey },
          [batchKeys.chunkFingerprints[failedIndex]],
          [batchKeys.keys[failedIndex]],
        );
      } else if (batchKeys) {
        clearChunkKeys({ storage: batchKeys.storage, storageKey }, batchKeys.chunkFingerprints, batchKeys.keys);
      }
      button.textContent = "Загрузить исправленные файлы";
      status.textContent = `Сервер отклонил часть ${result.failedChunk} из ${result.totalChunks} (HTTP ${result.httpStatus}). Исправьте выбор и отправьте снова; подтверждённые ${result.acceptedFiles} файлов уже приняты.`;
      return;
    }
    button.textContent = "Повторить с теми же файлами";
    const outcome = result.unknownOutcome ? "Ответ сервера не подтверждён" : "Сервер отклонил часть загрузки";
    const storageNote = memoryOnly ? " Хранилище браузера недоступно: не закрывайте вкладку до подтверждения результата." : "";
    status.textContent = `${outcome}. Подтверждено ${result.acceptedFiles} из ${files.length} файлов; часть ${result.failedChunk} из ${result.totalChunks}. Повтор безопасно использует те же ключи для уже принятых частей.${storageNote}`;
  });

  refreshTransportBatches();

})(typeof globalThis === "undefined" ? window : globalThis);
