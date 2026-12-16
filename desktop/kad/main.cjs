const {app, Menu} = require('electron');
const updates = require('./updates.cjs');
const windows = require('./windows.cjs');

app.enableSandbox();
// Activation is a fixed shortcut. Never interpret arguments as a URL, a job or credentials.
function activate() {
  if (app.isReady()) windows.activate();
}
if (updates.installing(app) || !app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', activate);
  app.on('open-url', event => { event.preventDefault(); activate(); });
  app.on('activate', activate);
  app.on('window-all-closed', () => app.quit());
  app.whenReady().then(() => {
    windows.protectSessions();
    require('./adapter.cjs').install(windows);
    Menu.setApplicationMenu(Menu.buildFromTemplate([
      ...(process.platform === 'darwin' ? [{role: 'appMenu'}] : []),
      {role: 'editMenu'},
      {role: 'windowMenu'},
    ]));
    windows.activate();
    void updates.schedule(app);
  });
}
