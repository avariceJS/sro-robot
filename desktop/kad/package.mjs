import {packager} from '@electron/packager';
import {flipFuses, FuseVersion, FuseV1Options as Fuse} from '@electron/fuses';
import {execFileSync} from 'node:child_process';
import {readFileSync, writeFileSync} from 'node:fs';
import {join} from 'node:path';

const metadata = JSON.parse(readFileSync('out/app/package.json'));
const electron = JSON.parse(readFileSync('node_modules/electron/package.json'));
const mac = process.platform === 'darwin';
const local = metadata.office === 'http://127.0.0.1:8000';
if (!mac && (process.platform !== 'win32' || process.arch !== 'x64' || local)) {
  throw Error('Windows packages require the x64 production build');
}
const name = local ? 'SRO KAD Local' : 'SRO KAD';
const scheme = local ? 'srokad-local' : 'srokad';
const png = readFileSync('out/app/icon.png');
if (mac) {
  const header = Buffer.from('icns0000ic070000');
  header.writeUInt32BE(png.length + 16, 4);
  header.writeUInt32BE(png.length + 8, 12);
  writeFileSync('out/icon.icns', Buffer.concat([header, png]));
} else {
  const header = Buffer.from('00000100010080800000010020000000000016000000', 'hex');
  header.writeUInt32LE(png.length, 14);
  writeFileSync('out/icon.ico', Buffer.concat([header, png]));
}
const [folder] = await packager({
  dir: 'out/app', out: 'out/bin', overwrite: true, name, executableName: 'SroKad',
  win32metadata: {CompanyName: 'СРО Офис', FileDescription: 'СРО Офис — КАД'},
  appBundleId: 'ru.sro-office.' + scheme, protocols: [{name, schemes: [scheme]}],
  icon: mac ? 'out/icon.icns' : 'out/icon.ico',
  appVersion: metadata.version, electronVersion: electron.version,
  asar: true, prune: false,
});
const binary = join(folder, mac ? name + '.app' : 'SroKad.exe');
await flipFuses(binary, {
  version: FuseVersion.V1,
  [Fuse.RunAsNode]: false,
  [Fuse.EnableCookieEncryption]: true,
  [Fuse.EnableNodeOptionsEnvironmentVariable]: false,
  [Fuse.EnableNodeCliInspectArguments]: false,
  [Fuse.EnableEmbeddedAsarIntegrityValidation]: true,
  [Fuse.OnlyLoadAppFromAsar]: true,
  [Fuse.GrantFileProtocolExtraPrivileges]: false,
});
if (mac) {
  // For the developer's own Mac. Distribution needs Developer ID and notarization.
  execFileSync('codesign', ['--force', '--deep', '--sign', '-', binary]);
  execFileSync('codesign', ['--verify', '--deep', '--strict', binary]);
}
console.log(binary);
