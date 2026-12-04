import type { Plugin } from 'vite';

const publicPage = /\/src\/routes\/(?:\+layout|(?:login|setup)\/\+page)\.svelte$/;

/**
 * Collect the public shell's fingerprinted scripts and styles for the service worker.
 *
 * @param files - Output URLs consumed by the PWA manifest generator after the client build.
 * @returns A Vite plugin that follows static imports from the public entry points.
 */
export function collectShellAssets(files: Set<string>): Plugin {
  return {
    name: 'kaloscope-pwa-shell',
    apply: 'build',
    applyToEnvironment: (environment) => environment.name === 'client',
    generateBundle: {
      order: 'post',
      /**
       * Record the public entries and their dependencies after Vite associates CSS with each chunk.
       *
       * @param _ - Output options supplied by Vite.
       * @param bundle - Files emitted by the client build.
       */
      handler(_, bundle) {
        files.clear();
        const pending: string[] = [];
        for (const chunk of Object.values(bundle)) {
          if (chunk.type !== 'chunk') continue;
          const publicModule = chunk.moduleIds.some(
            (id) => publicPage.test(id) || id.endsWith('/runtime/components/error.svelte')
          );
          if (publicModule || chunk.name.startsWith('entry/')) pending.push(chunk.fileName);
          // startup imports the client runtime, and the public layout imports its locales and update prompt
          if (publicModule || chunk.name === 'entry/start') pending.push(...chunk.dynamicImports);
        }

        for (const file of pending) {
          const chunk = bundle[file];
          if (files.has(file) || chunk?.type !== 'chunk') continue;
          files.add(file);
          for (const css of chunk.viteMetadata?.importedCss ?? []) files.add(css);
          pending.push(...chunk.imports);
        }
      }
    }
  };
}
