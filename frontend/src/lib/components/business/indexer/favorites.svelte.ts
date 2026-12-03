import { api } from '$lib/api';
import { alert } from '$lib/components/common/notice/Alerts.svelte';
import { user } from '$lib/stores.svelte';
import type { Favorite, Page, Resource, Resp } from '$lib/types';
import { isHTTPError } from 'ky';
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
    return pending.get(key) ?? new ResourceFavorite(indexerId, String(id), key, saved);
  }

  /**
   * Change a confirmed favorite or look up its state if it is unknown.
   *
   * @param resource - Resource metadata to save when adding a favorite.
   * @param url - Details URL to keep with the favorite.
   * @returns A promise that settles after confirmation or a recovery lookup.
   */
  async toggle(resource: Resource, url: string | null): Promise<void> {
    if (this.busy) return;
    if (this.saved === null) return readFavorites(this.indexerId, [this]);

    if (pending.has(this.key)) return;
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
        alert({ level: 'error', message: 'favorite_change_unconfirmed' });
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
 * @returns A promise that settles with confirmed states or an unknown state for retry.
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
        context: { silentErrors: true }
      })
      .json<Resp<Page<Favorite>>>();
    if (!signal?.aborted && Array.isArray(data?.items)) {
      const ids = new Set(data.items.map((item) => item.rsrc_id));
      for (const entry of entries) entry.saved = ids.has(entry.id);
    }
  } catch {
    // unknown entries stay available for an explicit retry
  } finally {
    for (const entry of entries) entry.busy = false;
  }
}

/**
 * Start the personal favorite lookup independently of rendering an indexer's results.
 *
 * @param indexerId - Source indexer.
 * @param resources - Results on the current page.
 * @param signal - Cancels lookups for a superseded page.
 * @returns Favorite controls keyed by resource ID, with a batch retry for unresolved entries.
 */
export function searchFavorites(indexerId: string | number, resources: Resource[], signal: AbortSignal) {
  const entries = new SvelteMap<string, ResourceFavorite>();
  for (const { id } of resources) {
    if (id && !entries.has(String(id))) entries.set(String(id), ResourceFavorite.for(indexerId, id));
  }
  const items = Array.from(entries.values());
  /**
   * Identify a resource whose last check left its favorite state unknown.
   *
   * @param entry - Resource to check.
   * @returns Whether a new lookup can be started for the resource.
   */
  function unknown(entry: ResourceFavorite): boolean {
    return entry.saved === null && !entry.busy;
  }

  /** Retry only unresolved resources on the current results page. */
  function retry() {
    if (signal.aborted) return;
    const unresolved = items.filter(unknown);
    // the favorites endpoint accepts up to 999 resource IDs per request
    for (let start = 0; start < unresolved.length; start += 999) {
      void readFavorites(indexerId, unresolved.slice(start, start + 999), signal);
    }
  }
  retry();
  return {
    entries,
    retry,
    get hasUnknown() {
      return !signal.aborted && items.some(unknown);
    }
  };
}

export type SearchFavorites = ReturnType<typeof searchFavorites>;
