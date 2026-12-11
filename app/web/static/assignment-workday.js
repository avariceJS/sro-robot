(() => {
  const receive = document.querySelector('#receive-workday-forms');
  if (receive) {
    const choices = [...document.querySelectorAll('input[data-workday-sro-url]')];
    const message = document.querySelector('#workday-receive-status');
    const update = () => { receive.disabled = !choices.some(input => input.checked && !input.disabled); };
    for (const input of choices) input.addEventListener('change', update);
    update();
    receive.addEventListener('click', async () => {
      const selected = choices.filter(input => input.checked && !input.disabled);
      if (!selected.length) return;
      for (const input of choices) input.disabled = true;
      receive.disabled = true;
      message.hidden = false;
      let loaded = 0;
      try {
        for (const [index, input] of selected.entries()) {
          message.textContent = `Получаем документы: ${index + 1} из ${selected.length} дел.`;
          const forms = JSON.parse(input.dataset.forms);
          const response = await fetch(input.dataset.workdaySroUrl, {
            method: 'POST', redirect: 'error', signal: AbortSignal.timeout(120_000),
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ forms }),
          });
          const result = await response.json();
          const count = result.loaded?.length || 0;
          loaded += count;
          if (!response.ok || count !== forms.length) {
            throw new Error(result.detail || Object.values(result.errors || {})[0] || 'СРОАрбитр не выдал все документы.');
          }
        }
        message.textContent = `Получено файлов: ${loaded}. Откройте комплекты и подтвердите сверку.`;
      } catch (error) {
        message.textContent = `Получено файлов: ${loaded}. ${error.message} Обновите страницу перед повтором.`;
      }
    });
  }

  const button = document.querySelector('#save-workday-folder');
  if (!button || typeof window.showDirectoryPicker !== 'function' || !navigator.locks) return;
  button.hidden = false;
  const status = document.querySelector('#workday-folder-status');
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const day = button.dataset.day;

  async function localEntries(zip) {
    const entries = [];
    let offset = 0;
    // The server produces a seekable stored ZIP, so local headers contain each file size.
    while (offset + 30 <= zip.size) {
      const header = new DataView(await zip.slice(offset, offset + 30).arrayBuffer());
      const signature = header.getUint32(0, true);
      if (signature === 0x02014b50 && entries.length) return entries;
      if (signature !== 0x04034b50 || header.getUint16(8, true) !== 0 || header.getUint16(6, true) & ~0x800) break;
      const size = header.getUint32(18, true);
      const nameEnd = offset + 30 + header.getUint16(26, true);
      const start = nameEnd + header.getUint16(28, true);
      const end = start + size;
      if (end > zip.size || header.getUint32(22, true) !== size) break;
      const name = decoder.decode(await zip.slice(offset + 30, nameEnd).arrayBuffer());
      const folder = name.endsWith('/');
      const [root, ...parts] = (folder ? name.slice(0, -1) : name).split('/');
      if (root !== day || !parts.length || parts.some(p => !p || p === '.' || p === '..' || /[\\:\0]/.test(p))) break;
      entries.push({ parts, folder, start, end });
      offset = end;
    }
    throw new Error('Выгрузка документов повреждена.');
  }

  async function newDayFolder(parent) {
    const existing = new Set();
    for await (const name of parent.keys()) existing.add(name.toLowerCase());
    let name = day;
    for (let i = 2; existing.has(name.toLowerCase()); i++) name = `${day} (${i})`;
    return parent.getDirectoryHandle(name, { create: true });
  }

  button.addEventListener('click', async () => {
    button.disabled = true;
    let destination;
    try {
      const parent = await window.showDirectoryPicker({ id: 'sro-workday', mode: 'readwrite' });
      status.hidden = false;
      status.textContent = 'Готовим документы…';
      const response = await fetch(button.dataset.url, { redirect: 'error' });
      if (!response.ok) throw new Error('Не удалось получить документы за выбранный день.');
      const zip = await response.blob();
      const entries = await localEntries(zip);
      await navigator.locks.request(`sro-workday-folder-${day}`, async () => {
        destination = await newDayFolder(parent);
        let written = 0;
        for (const { parts, folder, start, end } of entries) {
          let current = destination;
          for (const part of folder ? parts : parts.slice(0, -1)) {
            current = await current.getDirectoryHandle(part, { create: true });
          }
          if (folder) continue;
          const handle = await current.getFileHandle(parts.at(-1), { create: true });
          await zip.slice(start, end).stream().pipeTo(await handle.createWritable());
          written++;
        }
        status.textContent = `Сохранено в «${parent.name} / ${destination.name}». Файлов: ${written}.`;
      });
    } catch (error) {
      if (!destination && error.name === 'AbortError') return;
      status.hidden = false;
      status.textContent = destination ? `Сохранение в «${destination.name}» прервалось. Повторите выгрузку.` : error.message;
    } finally {
      button.disabled = false;
    }
  });
})();
