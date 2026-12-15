// Standalone test entry point, never included in the application.
const electron = require('electron');
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {X509Certificate, createHash} = require('node:crypto');
const {existsSync, mkdtempSync, readFileSync, rmSync} = require('node:fs');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const https = require('node:https');
const {setTimeout: delay} = require('node:timers/promises');
// Chromium keeps files open past the quit event on Windows. The parent owns cleanup.
if (!process.versions.electron) {
  const profile = mkdtempSync(join(tmpdir(), 'sro-kad-smoke-'));
  try {
    execFileSync(electron, [__filename, profile], {stdio: 'inherit', timeout: 240000});
  } finally {
    rmSync(profile, {recursive: true, force: true, maxRetries: 6});
  }
  return;
}
const {app, BrowserWindow} = electron;
const windows = require('./out/app/windows.cjs');
const {office} = require('./out/app/package.json');

const profile = process.argv[2];
assert.ok(profile, 'Launch the smoke test through Node');
app.setPath('userData', profile);
app.enableSandbox();
const fixture = JSON.parse(execFileSync(process.platform === 'win32' ? 'python' : 'python3', ['-c', [
  'from scripts.dev.kad_browser_fixtures import CASE, SELECTED_PDF_PATH, search_fixture, card_fixture',
  'import json',
  'print(json.dumps([CASE, SELECTED_PDF_PATH, search_fixture(), card_fixture()]))',
].join('\n')], {cwd: join(__dirname, '../..')}));
const [number, selected, search, card] = fixture;
const intake = `<!doctype html><meta charset="utf-8">
  <form id="kad-browser-search" data-kad-employee="7" data-kad-import-employee="1">
    <input name="case_number" value="${number}">
    <input name="act_date" type="date" value="2026-02-10">
    <button type="submit" disabled>Найти</button>
  </form>
  <div id="kad-browser-status"></div><div id="kad-candidate-choices"></div>`;
const key = join(profile, 'key.pem');
const cert = join(profile, 'cert.pem');
const gitSSL = 'C:/Program Files/Git/usr/bin/openssl.exe';
const openssl = process.platform === 'win32' && existsSync(gitSSL) ? gitSSL : 'openssl';
execFileSync(openssl, ['req', '-x509', '-nodes', '-newkey', 'rsa:2048', '-days', '1',
  '-keyout', key, '-out', cert, '-subj', '/CN=localhost'], {stdio: 'ignore'});
const publicKey = new X509Certificate(readFileSync(cert)).publicKey.export({type: 'spki', format: 'der'});
app.commandLine.appendSwitch('ignore-certificate-errors-spki-list', createHash('sha256').update(publicKey).digest('base64'));
app.commandLine.appendSwitch('no-proxy-server');
let posts = 0;
let checks = 0;
let mode = 'direct';
let pdf;
let receipt;
const server = https.createServer({key: readFileSync(key), cert: readFileSync(cert)}, async (req, res) => {
  const path = req.url;
  const html = body => {
    res.writeHead(200, {'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store'});
    res.end(body);
  };
  if (req.headers.host === 'kad.arbitr.ru') {
    assert.equal(req.headers.cookie, undefined);
    if (path === '/') return html(search);
    if (path.startsWith('/Card/')) return html(card);
    const redirect = selected.replace('/Kad/PdfDocument/', '/Document/Pdf/');
    if (mode === 'handoff' && path === selected) {
      res.writeHead(302, {Location: redirect, 'Cache-Control': 'no-store'});
      return res.end();
    }
    if (path === selected || path === redirect) {
      if (mode === 'handoff' && req.method === 'GET') {
        return html('<form method="post"></form><script>window.onload=()=>setTimeout(()=>document.forms[0].submit(),300)</script>');
      }
      if (mode === 'handoff') assert.equal(req.method, 'POST');
      res.writeHead(200, {'Content-Type': 'application/pdf', 'Cache-Control': 'no-store'});
      return res.end(mode === 'invalid' ? 'Not a PDF' : pdf);
    }
  } else if (req.headers.host === 'sro-office.ru') {
    if (path === '/debtors/intake') {
      res.setHeader('Set-Cookie', 'synthetic=yes; Secure; HttpOnly; SameSite=Strict; Path=/');
      return html(intake);
    }
    if (path === '/kad-helper/import') {
      assert.equal(req.method, 'POST');
      assert.equal(req.headers.cookie, 'synthetic=yes');
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const data = await new Response(Buffer.concat(chunks), {headers: {'content-type': req.headers['content-type']}}).formData();
      assert.equal(data.get('employee'), '7');
      assert.equal(JSON.parse(data.get('source')).selectedUrl, 'https://kad.arbitr.ru' + selected);
      assert.deepEqual(Buffer.from(await data.get('file').arrayBuffer()), pdf);
      receipt = '/kad-helper/receipt/' + data.get('idempotency_key');
      posts++;
      if (mode === 'handoff') res.writeHead(503);
      return res.end(JSON.stringify({task_url: '/tasks/42'}));
    }
    if (path === receipt) {
      checks++;
      return res.end(JSON.stringify({task_url: '/tasks/42'}));
    }
    if (path === '/tasks/42') return html('<p id="review">Review</p>');
  }
  res.writeHead(404);
  res.end();
});
async function waitFor(contents, expression) {
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (await contents.executeJavaScript(expression).catch(() => false)) return;
    await delay(120);
  }
  throw Error('Timed out: ' + expression + ' / ' +
    await contents.executeJavaScript('document.body?.innerText.slice(0, 400)'));
}

async function test() {
  assert.equal(office, 'https://sro-office.ru');
  assert.equal(windows.allowed('https://sro-office.ru@invalid.example/', 'office'), false);
  assert.equal(windows.allowed('https://kad.arbitr.ru.evil.example/', 'kad'), false);
  assert.equal(windows.allowed('file:///etc/hosts', 'kad'), false);
  windows.protectSessions();
  require('./out/app/adapter.cjs').install(windows);
  const win = windows.activate();
  const contents = win.webContents;
  for (mode of ['direct', 'cancel', 'handoff', 'invalid']) {
    if (mode !== 'direct') await contents.loadURL(office + '/debtors/intake');
    await waitFor(contents, 'document.querySelector("form")?.dataset.kadBridge === "ready"');
    assert.equal(await contents.executeJavaScript('typeof require + ":" + typeof window.SroKadProtocol'), 'undefined:undefined');
    if (!pdf) pdf = await contents.printToPDF({});
    await contents.executeJavaScript('document.querySelector("form").requestSubmit()');
    await waitFor(contents, 'document.querySelectorAll("article button").length === 2');
    assert.equal(windows.activate(), win);
    assert.equal(await contents.executeJavaScript('document.querySelectorAll("article button:enabled").length'), 1);
    if (mode === 'cancel') {
      await contents.executeJavaScript('document.querySelector("#kad-candidate-choices .btn-secondary").click()');
      await waitFor(contents, 'document.querySelector("#kad-browser-status").textContent.includes("остановлен")');
      assert.equal(posts, 1);
      assert.equal(BrowserWindow.getAllWindows().length, 1);
      console.log('Passed: cancel');
      continue;
    }
    await contents.executeJavaScript('document.querySelector("article button:enabled").click()');
    if (mode === 'invalid') {
      await waitFor(contents, 'document.querySelector("#kad-browser-status")?.textContent.includes("Office не получил PDF")');
      assert.equal(BrowserWindow.getAllWindows().length, 2);
    } else {
      await waitFor(contents, '!!document.querySelector("#review")');
      assert.equal(BrowserWindow.getAllWindows().length, 1);
    }
    console.log('Passed: ' + mode);
  }
  assert.equal(posts, 2);
  assert.equal(checks, 1);
}

server.listen(0, '127.0.0.1', () => {
  const port = server.address().port;
  app.commandLine.appendSwitch('host-resolver-rules',
    'MAP sro-office.ru 127.0.0.1:' + port + ', MAP kad.arbitr.ru 127.0.0.1:' + port + ', MAP * ~NOTFOUND');
  app.whenReady().then(test).then(() => app.exit(0), error => {
    console.error(error);
    app.exit(1);
  });
});
app.on('quit', () => server.close());
