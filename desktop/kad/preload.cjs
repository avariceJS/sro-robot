// Bundled into the isolated top-frame world. No IPC objects cross into the page.
const {contextBridge, ipcRenderer} = require('electron');
const id = 'sro-kad';
window.addEventListener('DOMContentLoaded', () => document.getElementById('kad-desktop')?.remove(), {once: true});
globalThis.browser = {
  runtime: {
    id,
    getManifest: () => ({version}),
    sendMessage: message => ipcRenderer.invoke('kad:request', message),
    onMessage: {
      addListener(listener) {
        ipcRenderer.on('kad:question', (_event, key, message) => {
          listener(message, {id}, result => ipcRenderer.send('kad:answer', key, result));
        });
      },
    },
  },
};
