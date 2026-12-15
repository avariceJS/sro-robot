// The existing KAD worker owns selection, response validation and receipt handling.
// Only this process can select windows or issue DevTools commands.
const {ipcMain} = require('electron');
const {randomUUID} = require('node:crypto');
const {helperVersion} = require('./package.json');

function signal() {
  const handlers = new Set();
  return {
    addListener: handler => handlers.add(handler),
    removeListener: handler => handlers.delete(handler),
    emit(...args) {
      for (const handler of handlers) handler(...args);
    },
  };
}

function install(windows) {
  const storage = new Map();
  const removed = signal();
  const events = signal();
  const detached = signal();
  const questions = new Map();
  let dispatch;
  const id = 'sro-kad';
  const kad = tabId => windows.get(tabId, 'kad').webContents;
  const runtime = {
    id,
    getManifest: () => ({version: helperVersion}),
    getURL: () => 'about:blank',
    onMessage: {addListener(handler) { dispatch = handler; }},
  };

  windows.onClosed(tabId => {
    for (const pending of questions.values()) {
      if (pending.tabId === tabId) pending.finish(null);
    }
    removed.emit(tabId);
  });

  ipcMain.handle('kad:request', (event, message) => {
    const role = message?.type?.startsWith('bridge-') ? 'office' : 'kad';
    if (!windows.authorized(event, role)) return {error: 'invalid_sender'};
    const sender = {id, frameId: 0, url: event.senderFrame.url, tab: {id: event.sender.id}};
    return new Promise(resolve => dispatch(message, sender, resolve));
  });

  ipcMain.on('kad:answer', (event, key, answer) => {
    const pending = questions.get(key);
    if (pending && windows.authorized(event, 'kad') && pending.frame === event.senderFrame &&
        pending.tabId === event.sender.id && pending.url === event.senderFrame.url) pending.finish(answer);
  });

  const tabs = {
    onRemoved: removed,
    async create() {
      const contents = windows.create('kad').webContents;
      const tabId = contents.id;
      contents.debugger.on('message', (_event, method, params, sessionId) => {
        if (!sessionId) events.emit({tabId}, method, params);
      });
      contents.debugger.on('detach', () => detached.emit({tabId}));
      await contents.loadURL('about:blank');
      return {id: tabId};
    },
    async get(tabId) {
      const contents = windows.get(tabId).webContents;
      const loading = contents.isLoadingMainFrame();
      const url = contents.getURL();
      return {id: tabId, url, status: loading ? 'loading' : 'complete',
        pendingUrl: loading && url !== 'about:blank' ? 'pending' : undefined};
    },
    async update(tabId, {url}) {
      if (!windows.allowed(url, 'kad')) throw new Error('invalid_url');
      const contents = kad(tabId);
      // A PDF may commit in the viewer or replace the initiating document.
      // Capture follows the actual Network/Fetch lifecycle in native-pdf.js.
      contents.loadURL(url).catch(() => {});
    },
    async remove(tabId) { windows.get(tabId, 'kad').close(); },
    async sendMessage(tabId, message) {
      const frame = kad(tabId).mainFrame;
      const key = randomUUID();
      return new Promise(resolve => {
        const finish = result => {
          clearTimeout(timer);
          questions.delete(key);
          resolve(result);
        };
        const timer = setTimeout(() => finish(null), 10000);
        questions.set(key, {tabId, frame, url: frame.url, finish});
        frame.send('kad:question', key, message);
      });
    },
  };

  globalThis.browser = {
    runtime, tabs,
    permissions: {contains: async ({permissions}) => permissions.length === 1 && permissions[0] === 'debugger'},
    storage: {session: {
      async get(key) {
        return structuredClone(key === null ? Object.fromEntries(storage) : {[key]: storage.get(key)});
      },
      async set(items) {
        for (const [key, value] of Object.entries(items)) storage.set(key, structuredClone(value));
      },
      async remove(keys) {
        for (const key of [keys].flat()) storage.delete(key);
      },
    }},
    debugger: {
      onEvent: events,
      onDetach: detached,
      async attach({tabId}, protocol) {
        const contents = kad(tabId);
        if (!windows.allowed(contents.getURL(), 'kad')) throw new Error('invalid_url');
        contents.debugger.attach(protocol);
      },
      async sendCommand({tabId}, method, params) {
        return kad(tabId).debugger.sendCommand(method, params);
      },
      async detach({tabId}) { kad(tabId).debugger.detach(); },
    },
  };
  require('./worker.cjs');
}

module.exports = {install};
