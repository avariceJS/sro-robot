import { copyFile, readFile, writeFile, mkdir } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';
import { createHash } from 'node:crypto';
import postcss from 'postcss';
import tailwindcss from '@tailwindcss/postcss';

const input = resolve('app/web/styles/app.css');
const output = resolve('app/web/static/app.css');
const css = await readFile(input, 'utf8');
const result = await postcss([tailwindcss()]).process(css, { from: input, to: output });
await mkdir(dirname(output), { recursive: true });

const iconDirectory = resolve('app/web/static/ui-icons');
const icons = new Map();
let extractedIcons = 0;
const builtCss = result.css.replace(/url\((['"])data:image\/svg\+xml(?:;utf8)?,(.*?)\1\)/gs, (_match, _quote, encodedSvg) => {
  let svg;
  try {
    svg = decodeURIComponent(encodedSvg);
  } catch (error) {
    throw new Error('Could not decode generated SVG data URI', { cause: error });
  }
  if (!svg.startsWith('<svg ') || !svg.endsWith('</svg>')) {
    throw new Error('Generated SVG data URI did not contain a complete SVG');
  }
  const asset = `${svg}\n`;
  const digest = createHash('sha256').update(asset).digest('hex');
  const filename = `${digest}.svg`;
  icons.set(filename, asset);
  extractedIcons += 1;
  return `url("ui-icons/${filename}")`;
});

await mkdir(iconDirectory, { recursive: true });
for (const [filename, svg] of icons) {
  await writeFile(resolve(iconDirectory, filename), svg);
}
if (/url\(\s*["']?data:/i.test(builtCss)) {
  throw new Error('Generated CSS still contains a data: URL');
}
if (/url\(\s*["']?https?:\/\//i.test(builtCss)) {
  throw new Error('Generated CSS still contains a remote asset URL');
}
await writeFile(output, builtCss);
console.log(`Built ${output}; extracted ${extractedIcons} SVG references into ${icons.size} local icons; no data or remote asset URLs.`);

const inter = resolve('node_modules/@fontsource-variable/inter');
for (const subset of ['latin', 'cyrillic']) {
  const name = `inter-${subset}-wght-normal.woff2`;
  await copyFile(resolve(inter, 'files', name), resolve(dirname(output), name));
}
await copyFile(resolve(inter, 'LICENSE'), resolve(dirname(output), 'licenses/inter-OFL.txt'));

const basecoat = resolve('node_modules/basecoat-css');
await copyFile(resolve(basecoat, 'LICENSE.md'), resolve(dirname(output), 'licenses/basecoat.txt'));
for (const name of ['basecoat', 'tabs']) {
  await copyFile(resolve(basecoat, 'dist/js', `${name}.min.js`), resolve(dirname(output), `ui-${name}.js`));
}

const lucide = resolve('node_modules/lucide-static');
const lucideNames = [
  'search', 'clipboard-check', 'upload', 'users-round', 'building-2', 'briefcase-business',
  'folder', 'history', 'chart-no-axes-column', 'log-out', 'plus', 'file-text', 'arrow-up-right',
  'chevron-right', 'chevron-down', 'paperclip', 'layers', 'circle-alert',
];
const symbols = await Promise.all(lucideNames.map(async name => {
  const source = await readFile(resolve(lucide, 'icons', `${name}.svg`), 'utf8');
  const markup = source.match(/<svg\b[^>]*>([\s\S]+)<\/svg>/)?.[1];
  if (!markup) throw new Error(`Could not read Lucide icon ${name}`);
  return `<symbol id="${name}" viewBox="0 0 24 24">${markup}</symbol>`;
}));
await writeFile(resolve(dirname(output), 'lucide.svg'), `<svg xmlns="http://www.w3.org/2000/svg">\n${symbols.join('\n')}\n</svg>\n`);
await copyFile(resolve(lucide, 'LICENSE'), resolve(dirname(output), 'licenses/lucide.txt'));
