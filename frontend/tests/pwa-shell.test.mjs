import assert from 'node:assert/strict';
import test from 'node:test';
import { collectShellAssets } from '../pwa-shell.ts';

test('precache includes public route dependencies and leaves optional routes and fonts on demand', () => {
  const files = new Set(['previous-build.js']);
  const chunks = [
    { name: 'entry/start', dynamicImports: ['runtime.js'] },
    { name: 'entry/app', dynamicImports: ['17.js', '21.js', 'private.js'] },
    { name: 'runtime', imports: ['shared.js'] },
    { name: 'shared', imports: ['runtime.js'] },
    { name: '0', moduleIds: ['/app/src/routes/+layout.svelte'], dynamicImports: ['locale.js'] },
    { name: 'locale' },
    { name: '17', moduleIds: ['/app/src/routes/login/+page.svelte'], imports: ['form.js'] },
    { name: '21', moduleIds: ['/app/src/routes/setup/+page.svelte'], imports: ['form.js'] },
    {
      name: 'form',
      viteMetadata: { importedCss: new Set(['form.css']), importedAssets: new Set(['font.woff2']) }
    },
    { name: 'private', moduleIds: ['/app/src/routes/(app)/dashboard/+page.svelte'] }
  ];
  const bundle = Object.fromEntries(
    chunks.map((chunk) => {
      const fileName = chunk.name + '.js';
      return [fileName, { type: 'chunk', fileName, imports: [], dynamicImports: [], moduleIds: [], ...chunk }];
    })
  );

  collectShellAssets(files).generateBundle.handler({}, bundle);

  assert.deepEqual(
    files,
    new Set([
      'entry/start.js',
      'entry/app.js',
      'runtime.js',
      'shared.js',
      '0.js',
      'locale.js',
      '17.js',
      '21.js',
      'form.js',
      'form.css'
    ])
  );
});
