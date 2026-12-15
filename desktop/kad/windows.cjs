const {BrowserWindow, dialog, session, shell} = require('electron');
const path = require('node:path');
const {office, version} = require('./package.json');
const origins = {office, kad: 'https://kad.arbitr.ru'};
const windows = new Map();
let closed;
let primary;

function allowed(raw, role) {
  try {
    const url = new URL(raw);
    return ['https:', 'http:'].includes(url.protocol) && url.origin === origins[role] &&
      !url.username && !url.password;
  } catch {
    return false;
  }
}

function get(id, role) {
  const item = windows.get(id);
  if (!item || (role && role !== item.role) || item.win.isDestroyed()) throw new Error('invalid_tab');
  return item.win;
}

function authorized(event, role) {
  const item = windows.get(event.sender.id);
  const frame = event.senderFrame;
  return item?.role === role && item.win.webContents === event.sender && frame &&
    frame === event.sender.mainFrame && frame.url === event.sender.getURL() && allowed(frame.url, role);
}

function partition(role) {
  return session.fromPartition('persist:' + role);
}

function protectSessions() {
  for (const role of Object.keys(origins)) {
    const profile = partition(role);
    profile.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    profile.setPermissionCheckHandler(() => false);
    profile.on('will-download', (event, item) => {
      const url = item.getURL();
      if (allowed(url, role) || (role === 'office' && url.startsWith('blob:' + office + '/'))) return;
      event.preventDefault();
    });
  }
}

function create(role) {
  const isOffice = role === 'office';
  const win = new BrowserWindow({
    title: isOffice ? 'СРО Офис' : 'Картотека арбитражных дел',
    icon: path.join(__dirname, 'icon.png'),
    width: 1360, height: 900, minWidth: 850, minHeight: 600,
    backgroundColor: '#f7f8fb', show: false, autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, role + '.cjs'), session: partition(role),
      sandbox: true, contextIsolation: true, nodeIntegration: false,
      webviewTag: false, devTools: false, backgroundThrottling: false,
    },
  });
  const contents = win.webContents;
  const id = contents.id;
  windows.set(id, {win, role});
  win.once('closed', () => {
    windows.delete(id);
    closed(id);
  });
  contents.on('page-title-updated', (event, title) => {
    event.preventDefault();
    win.setTitle((isOffice ? 'СРО Офис' : 'КАД') + ' · ' + version + ' — ' + title);
  });
  for (const event of ['will-navigate', 'will-redirect']) {
    contents.on(event, e => { if (!allowed(e.url, role)) e.preventDefault(); });
  }
  contents.setWindowOpenHandler(({url}) => {
    if (isOffice && allowed(url, role)) openOffice(url);
    if (isOffice && allowed(url, 'kad')) {
      const target = new URL(url);
      if (!target.hash && (target.pathname === '/' || /^\/(Card|Kad\/PdfDocument|Document\/Pdf)\//i.test(target.pathname))) {
        shell.openExternal(target.href).catch(() => dialog.showErrorBox('КАД', 'Не удалось открыть ссылку в браузере.'));
      }
    }
    return {action: 'deny'};
  });
  contents.on('did-fail-load', (_event, code, _message, _url, mainFrame) => {
    if (!isOffice || !mainFrame || code === -3 || win.isDestroyed()) return;
    dialog.showMessageBox(win, {
      type: 'error', message: 'Не удалось открыть СРО Офис',
      detail: 'Проверьте соединение и откройте поиск снова. Сначала проверьте историю приёма документов.',
      buttons: ['Закрыть'],
    });
  });
  contents.on('before-input-event', (event, input) => {
    if (isOffice && input.type === 'keyDown' && input.alt && input.key === 'ArrowLeft' &&
        contents.navigationHistory.canGoBack()) {
      event.preventDefault();
      contents.navigationHistory.goBack();
    }
  });
  // Keep the search visible while the employee works. Failed PDFs remain accessible.
  if (isOffice) win.show();
  else win.showInactive();
  return win;
}

function openOffice(url = office + '/debtors/intake') {
  const win = create('office');
  win.loadURL(url).catch(() => {}); // did-fail-load reports navigation failures.
  return win;
}

function activate() {
  if (!primary || primary.isDestroyed()) {
    primary = openOffice();
  } else {
    if (primary.isMinimized()) primary.restore();
    primary.show();
    primary.focus();
  }
  return primary;
}

module.exports = {allowed, authorized, create, get, partition, protectSessions, activate,
  onClosed(handler) { closed = handler; }};
