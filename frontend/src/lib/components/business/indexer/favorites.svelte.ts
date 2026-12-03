import { api } from '$lib/api';
import { user } from '$lib/stores.svelte';
import type { Favorite, Page, Resource, Resp } from '$lib/types';
import { pollWhileVisible } from '$lib/utils/timing';
import { isHTTPError } from 'ky';
import { getAbortSignal, untrack } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';

// keep a pending change attached to the same account and resource across result pages
const pending = new SvelteMap<string, ResourceFavorite>();

export class ResourceFavorite {
  saved = $state<boolean | null>(null);
  busy = $state(false);

  /**
   * Track a resource while its personal favorite state is being read or changed.
   *
   * @param indexerId - Source indexer.
   * @param id - Resource identifier within that indexer.
   * @param key - Identity of a pending change for the current account.
   * @param saved - Confirmed initial state, or `null` before lookup.
   */
  private constructor(
    readonly indexerId: string | number,
    readonly id: string,
    private readonly key: string,
    saved: boolean | null
  ) {
    this.saved = saved;
  }

  /**
   * Reuse an outstanding write when the same resource appears in new results.
   *
   * @param indexerId - Source indexer.
   * @param id - Resource identifier.
   * @param saved - Known state supplied by a caller that already has it.
   * @returns The state shared with any pending write.
   */
  static for(indexerId: string | number, id: string, saved: boolean | null = null): ResourceFavorite {
    const key = JSON.stringify([user.current?.id, String(indexerId), String(id)]);
    return untrack(() => pending.get(key)) ?? new ResourceFavorite(indexerId, String(id), key, saved);
  }

  /**
   * Change a confirmed favorite and check the server if the write outcome is uncertain.
   *
   * @param resource - Resource metadata to save when adding a favorite.
   * @param url - Details URL to keep with the favorite.
   * @returns A promise that settles after confirmation or a recovery lookup.
   */
  async toggle(resource: Resource, url: string | null): Promise<void> {
    if (this.saved === null || this.busy || pending.has(this.key)) return;
    const save = !this.saved;
    this.busy = true;
    pending.set(this.key, this);
    try {
      await api.post(`flow/indexer/${this.indexerId}/${save ? 'favorite' : 'unfavorite'}`, {
        json: save ? { rsrc_id: this.id, rsrc: resource, url } : { rsrc_id: this.id },
        retry: 0,
        context: { silentErrors: true }
      });
      this.saved = save;
    } catch (error) {
      this.saved = null;
      if (!isHTTPError(error) || error.response.status !== 401) {
        await readFavorites(this.indexerId, [this]);
      }
    } finally {
      this.busy = false;
      pending.delete(this.key);
    }
  }
}

/**
 * Read one batch of favorite states without changing its search results.
 *
 * @param indexerId - Source indexer.
 * @param entries - Resources awaiting a status check.
 * @param signal - Cancels a lookup for superseded results.
 * @returns A promise that settles after this batch has been checked.
 */
async function readFavorites(
  indexerId: string | number,
  entries: ResourceFavorite[],
  signal?: AbortSignal
): Promise<void> {
  for (const entry of entries) entry.busy = true;
  try {
    const { data } = await api
      .post('user/favorite/list', {
        json: {
          page_num: 1,
          page_size: entries.length,
          indexer_id: indexerId,
          rsrc_ids: entries.map((entry) => entry.id)
        },
        signal,
        // this POST only reads state, so a transient failure can be retried safely
        retry: { limit: 1, methods: ['post'], statusCodes: [408, 429, 500, 502, 503, 504], retryOnTimeout: true },
        context: { silentErrors: true }
      })
      .json<Resp<Page<Favorite>>>();
    if (!signal?.aborted && Array.isArray(data?.items)) {
      const ids = new Set(data.items.map((item) => item.rsrc_id));
      for (const entry of entries) entry.saved = ids.has(entry.id);
    }
  } catch {
    // unresolved entries are checked again while their results are visible
  } finally {
    for (const entry of entries) entry.busy = false;
  }
}

/**
 * Check unresolved favorites while their results are visible and when the connection returns.
 *
 * @param indexerId - Source indexer.
 * @param items - Favorite states for the current results.
 * @param signal - Cancels outstanding reads and the reconnect listener when the results change.
 * @returns A cleanup function that stops polling on the active page.
 */
export function syncUnknownFavorites(indexerId: string | number, items: ResourceFavorite[], signal: AbortSignal) {
  /** Read only unknown entries that have no outstanding operation. */
  function refresh() {
    if (signal.aborted || document.hidden) return;
    const unresolved = items.filter((entry) => entry.saved === null && !entry.busy);
    // the favorites endpoint accepts up to 999 resource IDs per request
    for (let start = 0; start < unresolved.length; start += 999) {
      void readFavorites(indexerId, unresolved.slice(start, start + 999), signal);
    }
  }
  untrack(refresh);
  window.addEventListener('online', refresh, { signal });
  return pollWhileVisible(refresh, 30_000);
}

/**
 * Start the personal favorite lookup independently of rendering an indexer's results.
 *
 * @param indexerId - Source indexer.
 * @param resources - Results on the current page.
 * @param signal - Cancels lookups for a superseded page.
 * @returns Favorite states keyed by resource ID.
 */
export function searchFavorites(indexerId: string | number, resources: Resource[], signal: AbortSignal) {
  const entries = new SvelteMap<string, ResourceFavorite>();
  for (const { id } of resources) {
    if (id && !entries.has(String(id))) entries.set(String(id), ResourceFavorite.for(indexerId, id));
  }
  const items = Array.from(entries.values());
  if (items.length && !signal.aborted) {
    const stop = $effect.root(() => {
      const hasUnknown = $derived(items.some((entry) => entry.saved === null));
      $effect(() => {
        if (hasUnknown) return syncUnknownFavorites(indexerId, items, getAbortSignal());
      });
    });
    signal.addEventListener('abort', stop, { once: true });
  }
  return entries;
}

export type SearchFavorites = ReturnType<typeof searchFavorites>;
