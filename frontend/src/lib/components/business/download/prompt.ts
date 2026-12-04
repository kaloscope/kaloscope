import { createContext } from 'svelte';

/** Open the shared download form for an optional URI and notify its caller after creation. */
export const [getDownloadPrompt, setDownloadPrompt] =
  createContext<(uri?: string | null, oncreate?: () => void) => void>();
