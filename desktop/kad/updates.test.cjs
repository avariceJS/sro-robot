const {test} = require('node:test');
const assert = require('node:assert/strict');
const {generateKeyPairSync, createHash, sign} = require('node:crypto');
const {mkdtempSync, rmSync, readFileSync, writeFileSync, readdirSync} = require('node:fs');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const {installed, installing, stage, launch} = require('./updates.cjs');

const {publicKey, privateKey} = generateKeyPairSync('rsa', {modulusLength: 3072});
const setup = Buffer.from('synthetic package');
const base = 'https://sro-office.ru/kad-desktop/';

function feed(version) {
  const sha256 = createHash('sha256').update(setup).digest('hex');
  const message = 'SRO-KAD-v1 SroKadSetup-' + version + '.exe ' + sha256;
  return {version, sha256, signature: sign('sha256', Buffer.from(message), privateKey).toString('hex')};
}

function directory(t) {
  const dir = mkdtempSync(join(tmpdir(), 'kad-test-'));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  return dir;
}

function request(manifest, exe = setup, options = {}) {
  return async (url, init) => {
    assert.equal(init.redirect, 'error');
    assert.equal(init.credentials, 'omit');
    assert.ok(init.signal instanceof AbortSignal);
    const json = url === base + 'setup.json';
    if (!json) {
      assert.equal(url, base + 'SroKadSetup-' + manifest.version + '.exe');
      assert.ok(exe, 'must not fetch an installer');
    }
    const response = new Response(json ? JSON.stringify(manifest) : exe, options);
    Object.defineProperty(response, 'url', {value: options.redirectedTo || url});
    return response;
  };
}

test('updates are exclusive to the packaged per-user Office application', () => {
  const office = 'https://sro-office.ru';
  const env = {LOCALAPPDATA: 'C:\\User\\Local'};
  const runtime = {platform: 'win32', arch: 'x64', env,
    execPath: 'C:\\User\\Local\\Programs\\SroKad\\SroKad.exe'};
  const enabled = (flags, origin = office, isPackaged = true) =>
    installed({isPackaged}, {office: origin}, {...runtime, ...flags});
  assert.equal(enabled({}), true);
  const active = stat => installing({isPackaged: true}, {office}, runtime, stat);
  assert.equal(active(name => assert.ok(name.endsWith('installing.flag'))), true);
  assert.equal(active(() => { throw Object.assign(Error(), {code: 'EACCES'}); }), true);
  assert.equal(active(() => { throw Object.assign(Error(), {code: 'ENOENT'}); }), false);
  assert.equal(enabled({}, office, false), false);
  assert.equal(enabled({}, 'http://127.0.0.1:8000'), false);
  for (const flags of [{platform: 'darwin'}, {windowsStore: true}, {env: {}},
    {execPath: 'C:\\Program Files\\WindowsApps\\SroKad.exe'}]) assert.ok(!enabled(flags));
});

test('accept a signed newer package, recheck at exit, discard stale staging files', async t => {
  const dir = directory(t);
  const manifest = feed('0.3.12');
  const update = await stage(dir, '0.3.9', publicKey, request(manifest));
  assert.deepEqual(readFileSync(update.file), setup);
  const run = t.mock.fn(() => ({on() {}, unref() {}}));
  launch(update, run);
  const [file, args, settings] = run.mock.calls[0].arguments;
  assert.equal(file, update.file);
  assert.deepEqual(args, ['/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
    '/NOCLOSEAPPLICATIONS', '/NORESTARTAPPLICATIONS']);
  assert.ok(settings.detached && !settings.shell);
  writeFileSync(update.file, 'replaced');
  assert.throws(() => launch(update, run), /changed/);
  assert.equal(run.mock.callCount(), 1);
  for (const current of ['0.3.12', '0.4.0', '1.0.0']) {
    assert.equal(await stage(dir, current, publicKey, request(manifest, null)), undefined);
  }
  assert.deepEqual(readdirSync(dir), []);
});

test('reject replay under another name, invalid proof, redirects, excess size and corrupted bytes', async t => {
  const dir = directory(t);
  const m = feed('0.3.12');
  const attempt = req => stage(dir, '0.3.11', publicKey, req);
  for (const edit of [{version: '0.3.13'}, {signature: '0'.repeat(768)}, {sha256: '0'.repeat(64)}]) {
    await assert.rejects(attempt(request({...m, ...edit}, null)), /signature/);
  }
  await assert.rejects(attempt(request({...m, version: '../../setup'}, null)), /version/);
  await assert.rejects(attempt(request(m, null, {redirectedTo: base + 'bad'})), /response/);
  await assert.rejects(attempt(request(m, null, {status: 206})), /response/);
  await assert.rejects(attempt(request({...m, extra: 'A'.repeat(4096)}, null)), /Oversize/);
  await assert.rejects(attempt(request(m, 'corrupt')), /Corrupt/);
  assert.deepEqual(readdirSync(dir), []);
});
