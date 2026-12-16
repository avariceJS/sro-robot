// Updates are for the per-user installer only. MSIX owns its own update channel.
const {spawn} = require('node:child_process');
const {createHash, randomUUID, verify, constants, X509Certificate} = require('node:crypto');
const fs = require('node:fs');
const {mkdir, readdir, unlink} = fs.promises;
const path = require('node:path');
const {pipeline} = require('node:stream/promises');

const base = 'https://sro-office.ru/kad-desktop/';
const maxBytes = 256 * 1024 * 1024;

function installed(app, metadata, runtime) {
  const local = runtime.env.LOCALAPPDATA;
  return runtime.platform === 'win32' && runtime.arch === 'x64' && app.isPackaged &&
    !runtime.windowsStore && metadata.office === 'https://sro-office.ru' &&
    !!local && path.win32.isAbsolute(local) && runtime.execPath.toLowerCase() ===
      path.win32.join(local, 'Programs', 'SroKad', 'SroKad.exe').toLowerCase();
}

// Setup holds a delete-on-close file while it replaces the installed files.
function installing(app, metadata = require('./package.json'), runtime = process, stat = fs.statSync) {
  if (!installed(app, metadata, runtime)) return false;
  try {
    stat(path.join(runtime.env.LOCALAPPDATA, 'SroKad-Updates', 'installing.flag'));
    return true;
  } catch (error) {
    return ['EBUSY', 'EACCES', 'EPERM'].includes(error.code);
  }
}

function versionParts(value) {
  if (typeof value !== 'string' || !/^(?:0|[1-9]\d{0,4})(?:\.(?:0|[1-9]\d{0,4})){2}$/.test(value)) {
    throw Error('Invalid desktop version');
  }
  return value.split('.').map(Number);
}

async function* download(request, name, limit, timeout) {
  const url = base + name;
  const response = await request(url, {
    redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(timeout),
    headers: {'Accept-Encoding': 'identity'},
  });
  if (response.status !== 200 || response.url !== url ||
      Number(response.headers.get('content-length')) > limit) {
    await response.body?.cancel();
    throw Error('Unexpected update response');
  }
  let total = 0;
  for await (const chunk of response.body) {
    total += chunk.length;
    if (total > limit) throw Error('Oversize update');
    yield chunk;
  }
}

async function stage(dir, current, publicKey, request = fetch) {
  await mkdir(dir, {recursive: true});
  if (!fs.lstatSync(dir).isDirectory()) throw Error('Invalid update directory');
  // Discard only our own prior downloads, including interrupted writes.
  for (const name of await readdir(dir)) {
    if (/^SroKadSetup-[a-f0-9-]{36}\.exe$/.test(name)) await unlink(path.join(dir, name));
  }
  const chunks = [];
  for await (const chunk of download(request, 'setup.json', 4096, 20000)) chunks.push(chunk);
  const {version, sha256, signature} = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  const previous = versionParts(current);
  const delta = versionParts(version).map((part, i) => part - previous[i]).find(n => n !== 0);
  if (!(delta > 0)) return;
  const name = 'SroKadSetup-' + version + '.exe';
  if (typeof sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(sha256) ||
      typeof signature !== 'string' || !/^[a-f0-9]{768}$/.test(signature) ||
      !verify('sha256', Buffer.from('SRO-KAD-v1 ' + name + ' ' + sha256, 'ascii'),
        {key: publicKey, padding: constants.RSA_PKCS1_PADDING}, Buffer.from(signature, 'hex'))) {
    throw Error('Invalid update signature');
  }
  const file = path.join(dir, 'SroKadSetup-' + randomUUID() + '.exe');
  const hash = createHash('sha256');
  try {
    await pipeline(download(request, name, maxBytes, 900000), async function* (source) {
      for await (const chunk of source) {
        hash.update(chunk);
        yield chunk;
      }
    }, fs.createWriteStream(file, {flags: 'wx'}));
    if (hash.digest('hex') !== sha256) throw Error('Corrupt update');
    return {file, sha256};
  } catch (error) {
    await unlink(file).catch(() => {});
    throw error;
  }
}

function launch({file, sha256}, run = spawn) {
  // A file can spend hours on disk while the user works. Recheck the actual
  // bytes at exit and keep the descriptor open through process creation.
  const fd = fs.openSync(file, 'r');
  try {
    const stat = fs.fstatSync(fd, {bigint: true});
    if (!stat.isFile() || stat.nlink !== 1n || !stat.size || stat.size > maxBytes) {
      throw Error('Invalid staged file');
    }
    const hash = createHash('sha256');
    const chunk = Buffer.alloc(1024 * 1024);
    for (let left = Number(stat.size); left > 0;) {
      const n = fs.readSync(fd, chunk, 0, Math.min(chunk.length, left));
      if (!n) throw Error('Truncated update');
      hash.update(chunk.subarray(0, n));
      left -= n;
    }
    const now = fs.lstatSync(file, {bigint: true});
    if (!now.isFile() || ['ino', 'dev', 'size', 'mtimeNs', 'ctimeNs', 'nlink'].some(k => now[k] !== stat[k]) ||
        hash.digest('hex') !== sha256) throw Error('Staged update changed');
    const child = run(file, ['/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
      '/NOCLOSEAPPLICATIONS', '/NORESTARTAPPLICATIONS'], {
      cwd: path.dirname(file), detached: true, stdio: 'ignore', shell: false,
    });
    child.on('error', unavailable);
    child.unref();
  } finally {
    fs.closeSync(fd);
  }
}

function unavailable() {
  console.warn('KAD update deferred until next launch.');
}

async function schedule(app) {
  const metadata = require('./package.json');
  if (!installed(app, metadata, process)) return;
  try {
    const cert = new X509Certificate(fs.readFileSync(path.join(__dirname, 'SroKad.cer')));
    if (Date.now() < cert.validFromDate || Date.now() > cert.validToDate) return;
    const pending = await stage(path.join(process.env.LOCALAPPDATA, 'SroKad-Updates'),
      metadata.version, cert.publicKey);
    if (pending) app.once('quit', (_event, code) => {
      if (code === 0) {
        try { launch(pending); } catch { unavailable(); }
      }
    });
  } catch { unavailable(); }
}

module.exports = {installed, installing, stage, launch, schedule};
