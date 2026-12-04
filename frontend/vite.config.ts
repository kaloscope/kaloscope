import adapter from '@sveltejs/adapter-static';
import { vitePreprocess } from '@sveltejs/vite-plugin-svelte';
import tailwindcss from '@tailwindcss/vite';
import { withPwa } from '@vite-pwa/sveltekit';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';
import devtoolsJson from 'vite-plugin-devtools-json';
import { collectShellAssets } from './pwa-shell.ts';

const shellAssets = new Set<string>();

export default defineConfig({
  plugins: [
    devtoolsJson(),
    tailwindcss(),
    collectShellAssets(shellAssets),
    withPwa(
      {
        preprocess: vitePreprocess(),
        adapter: adapter({
          pages: 'build',
          assets: 'build',
          fallback: '404.html',
          precompress: false,
          strict: true
        }),
        paths: {
          relative: false
        },
        serviceWorker: {
          register: false
        },
        compilerOptions: {
          runes: true
        }
      },
      {
        strategies: 'buildSW',
        filename: 'service-worker.js',
        /**
         * Emit the public shell's URLs after the client build has assigned their content hashes.
         *
         * @returns Manifest entries whose URLs identify their revisions.
         */
        async *additionalManifestEntriesGenerator() {
          for (const url of [...shellAssets].sort()) yield { url, revision: null };
          return undefined;
        },
        scope: '/',
        base: '/',
        pwaAssets: {
          config: true
        },
        manifest: {
          short_name: 'Kaloscope',
          name: 'Kaloscope',
          start_url: '/',
          scope: '/',
          display: 'standalone',
          theme_color: '#ffffff',
          background_color: '#ffffff'
        },
        buildSW: {
          swSrc: 'src/pwa/service-worker.ts',
          globPatterns: ['client/**/*.{ico,png,svg,webp}']
        },
        devOptions: {
          enabled: true,
          type: 'module',
          navigateFallback: '/'
        },
        kit: {
          includeVersionFile: true
        }
      }
    )
  ],
  build: {
    rolldownOptions: {
      treeshake: {
        // these three indexes only re-export components, so initialize each feature through its actual imports
        moduleSideEffects: [{ test: /\/src\/lib\/components\/(?:common\/|business\/)?index\.ts$/, sideEffects: false }]
      }
    }
  },
  resolve: {
    alias: {
      $lib: fileURLToPath(new URL('./src/lib', import.meta.url))
    }
  },
  server: {
    strictPort: true,
    host: '0.0.0.0',
    proxy: {
      '/_api': 'http://127.0.0.1:8000'
    }
  }
});
