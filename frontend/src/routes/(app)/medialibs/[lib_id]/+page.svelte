<script lang="ts">
  import { beforeNavigate, goto } from '$app/navigation';
  import { page } from '$app/state';
  import { tooltip } from '$lib/actions';
  import { api } from '$lib/api';
  import { registerAssistantContext } from '$lib/assistant/context';
  import {
    alert,
    Backdrop,
    BatchPlanDialog,
    Container,
    DataView,
    Empty,
    Image,
    MediaActions,
    MediaLibEmpty,
    Paginator,
    Rating,
    Search,
    Skeleton
  } from '$lib/components';
  import { LibType } from '$lib/enums';
  import { createLoading } from '$lib/helpers';
  import { _, locale, number } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import { captureScrollPosition, restorePosition, subroutes, user } from '$lib/stores.svelte';
  import type { MediaItem, Page, Resp } from '$lib/types';
  import { describeEmptyReview, reviewItemDeletion } from '$lib/utils/media-batches';
  import { compactRecord } from '$lib/utils/object';
  import { debounce, pollWhileVisible } from '$lib/utils/timing';
  import { isHTTPError } from 'ky';
  import { getAbortSignal, onDestroy, onMount, tick, untrack } from 'svelte';
  import { MediaQuery } from 'svelte/reactivity';
  import { queryParameters, ssp } from 'sveltekit-search-params';
  import type { PageData } from './$types';

  let { data }: { data: PageData } = $props();

  // the library ID
  let libId: string = $derived(page.params.lib_id ?? '');
  const lib = $derived(data.libs.find((lib) => lib.id === Number(libId)));

  // the URL query parameters
  const query = queryParameters(
    {
      page_num: ssp.number(0),
      page_size: ssp.number(0),
      keyword: ssp.string('')
    },
    {
      pushHistory: false
    }
  );

  // the data view instance
  let view: DataView<MediaItem> | undefined = $state();

  // the items to display
  let result = $state.raw<Page<MediaItem> | null>(null);
  const items = $derived(result?.items ?? []);
  let listError = $state('');
  let backdrop: string | null = $derived(items.length > 0 ? (items[0].backdrop ?? items[0].poster) : null);
  // wait for the pointer to settle so sweeping across posters only switches to the last one hovered
  const hoverBackdrop = debounce((item: MediaItem) => (backdrop = item.backdrop ?? item.poster ?? backdrop), 150);

  // the loading states
  const outerLoading = createLoading();
  const innerLoading = createLoading();
  const reviewLoading = createLoading();

  // items picked for one reviewed batch, on the shown page only
  let selecting = $state(false);
  let selected: number[] = $state([]);
  let planDialog: BatchPlanDialog | undefined = $state();

  let abortController: AbortController | null = null;
  let queryKey = '';
  let disposed = false;
  onDestroy(() => {
    disposed = true;
    abortController?.abort();
  });

  // the standalone display mode media query
  const standaloneMode = new MediaQuery('(display-mode: standalone)');

  // capture the scroll position of the current page
  beforeNavigate(({ from, to }) => {
    captureScrollPosition(from, to, view, standaloneMode.current);
  });

  // show completed assistant changes in this library's current list
  onMount(() => {
    const changed = (event: Event) => {
      if ((event as CustomEvent<{ library_id?: number }>).detail?.library_id === lib?.id) search();
    };
    window.addEventListener('media-item-changed', changed);
    window.addEventListener('media-library-changed', changed);
    return () => {
      window.removeEventListener('media-item-changed', changed);
      window.removeEventListener('media-library-changed', changed);
    };
  });

  // read the library and list filters when a message is sent, since this page is reused across libraries
  onMount(() =>
    registerAssistantContext(() =>
      lib
        ? {
            page_type: 'media_library',
            route: page.url.pathname.replace(/\/$/, ''),
            resource_id: lib.id,
            filters: {
              keyword: query.keyword.slice(0, 255),
              page_num: Math.max(1, query.page_num || 1),
              page_size: Math.min(100, Math.max(1, query.page_size || 20))
            }
          }
        : null
    )
  );

  /**
   * Open an item, or pick it while items are being selected.
   *
   * @param item - Item that was clicked.
   */
  function open(item: MediaItem) {
    if (!selecting) {
      goto(`${page.url.pathname}/${item.id}`);
    } else if (selected.includes(item.id)) {
      selected = selected.filter((id) => id !== item.id);
    } else {
      selected = [...selected, item.id];
    }
  }

  /**
   * Start or leave selection without keeping earlier picks.
   */
  function toggleSelecting() {
    selecting = !selecting;
    selected = [];
  }

  /**
   * Review deleting the selected items and show the plan for confirmation.
   */
  function reviewDeletion() {
    if (!lib || selected.length === 0) {
      return;
    }
    reviewLoading.start();
    reviewItemDeletion(lib.id, selected)
      .then((data) => {
        if (data.batch_id) {
          planDialog?.showModal(data.batch_id);
        } else {
          alert({ level: 'warning', message: describeEmptyReview(data, $_, $number, $locale) });
        }
      })
      .finally(() => reviewLoading.end());
  }

  /**
   * Load a library page, retaining a previous result only for the same account and query.
   *
   * @param toTop - Whether to scroll to the top of the page after the search.
   * @returns A promise that settles when this request finishes or is superseded.
   */
  async function search(toTop: boolean = false): Promise<void> {
    if (disposed || !lib || !user.current) return;
    const searchParams = {
      lib_id: lib.id,
      keyword: query.keyword,
      page_num: query.page_num,
      page_size: query.page_size
    };
    const key = JSON.stringify([user.current.id, searchParams]);
    abortController?.abort();
    abortController = new AbortController();
    const { signal } = abortController;
    if (key !== queryKey) {
      queryKey = key;
      result = null;
      listError = '';
      selected = [];
    }
    const restoreScroll = toTop || !result;
    if (!result && !listError) innerLoading.start();
    try {
      const { data } = await api
        .get('media/list', {
          signal,
          searchParams,
          context: { silentErrors: true },
          retry: { limit: 1, statusCodes: [408, 429, 500, 502, 503, 504], retryOnTimeout: true }
        })
        .json<Resp<Page<MediaItem>>>();
      if (signal.aborted) return;
      if (!Array.isArray(data?.items)) throw new TypeError('Expected a page of media items.');
      result = data;
      listError = '';
      selected = [];
    } catch (error) {
      if (signal.aborted) return;
      const status = isHTTPError(error) ? error.response.status : undefined;
      listError = 'media.list_failed';
      if (status && status >= 400 && status < 500 && status !== 408 && status !== 429) {
        result = null;
        selected = [];
        listError = 'alert.bad_request';
        if (status === 401 || status === 403) listError = 'alert.permission_denied';
        if (status === 404) listError = 'alert.not_found';
      }
    } finally {
      if (!signal.aborted) {
        innerLoading.end();
        outerLoading.end();
        if (result && restoreScroll) {
          await tick();
          if (!signal.aborted) restorePosition(standaloneMode.current ? view : window, toTop);
        }
        if (!signal.aborted) abortController = null;
      }
    }
  }

  /** Retry the current failed read once when no request is already in progress. */
  function retryList() {
    if (!document.hidden && !abortController && listError === 'media.list_failed') void search();
  }

  $effect(() => {
    if (listError !== 'media.list_failed') return;
    window.addEventListener('online', retryList, { signal: getAbortSignal() });
    return pollWhileVisible(retryList, 30_000);
  });

  let previousLibrary = '';
  $effect(() => {
    const current = JSON.stringify([user.current?.id, libId, !!lib]);
    if (current !== previousLibrary) {
      previousLibrary = current;
      untrack(() => {
        // check if the library ID is valid
        if (!user.current || !lib) {
          abortController?.abort();
          abortController = null;
          result = null;
          listError = '';
          selected = [];
          if (!user.current) return;
          const route = data.menus[0]?.routes[0]?.path;
          if (!route) {
            setTimeout(() => {
              const _subroutes = { ...(subroutes.current ?? {}) };
              delete _subroutes['/medialibs'];
              subroutes.current = compactRecord(_subroutes);
            });
          } else {
            goto(route, { replaceState: true });
          }
          return;
        }
        outerLoading.start();
        // selection belongs to the previous library
        selecting = false;
        selected = [];
        // initialize query parameters
        const params = page.url.searchParams;
        query.keyword = params.get('keyword') || '';
        query.page_num = Number(params.get('page_num')) || 1;
        query.page_size = Number(params.get('page_size')) || 20;
        search();
      });
    }
  });
</script>

{#if data.libs.length === 0}
  <MediaLibEmpty />
{:else}
  <Container class="pull-to-refresh" loading={$outerLoading}>
    {#snippet skeleton()}
      <div class="flex w-full flex-col lg:px-2">
        <div class="flex min-h-14 items-center justify-center gap-2 p-2">
          <Skeleton type="block" class="h-8 w-full max-w-xl" />
        </div>
        <ul class="grid grid-cols-compact grid-cols-2 gap-2 px-2 py-4 lg:gap-4">
          <Skeleton plain count={16} ratio="2/3" />
        </ul>
      </div>
    {/snippet}
    <DataView
      bind:this={view}
      mode="grid"
      data={items}
      loading={$innerLoading}
      hideOnScroll={standaloneMode.current}
      filtersClass="flex-wrap items-center sm:grid sm:grid-cols-[1fr_minmax(0,36rem)_1fr]"
      gridClass="grid-cols-2 grid-cols-compact"
      itemClass="mb-3 z-1"
      skeleton={{ ratio: '2/3', plain: true }}
    >
      {#snippet filters()}
        <Search
          label={$_('field.keyword')}
          bind:value={query.keyword}
          onsearch={() => {
            query.page_num = 1;
            search(true);
          }}
          maxWidth="36rem"
          class="sm:col-start-2 sm:w-full"
        />
        {#if user.current?.role === 'admin'}
          <!-- the batch controls sit at the far right on wider screens: count, delete, then cancel -->
          <div class="contents sm:col-start-3 sm:flex sm:items-center sm:gap-2 sm:justify-self-end">
            {#if selecting}
              <div class="flex w-full items-center justify-between gap-2 max-sm:order-1 sm:w-auto sm:justify-start">
                <span class="text-sm whitespace-nowrap text-base-content/60" role="status">
                  {$_('media.batch.selected', $number(selected.length))}
                </span>
                <button
                  type="button"
                  class="btn shrink-0 btn-outline btn-error btn-sm"
                  disabled={selected.length === 0 || $reviewLoading !== null}
                  onclick={reviewDeletion}
                >
                  <iconify-icon icon={icons.delete} width="1rem" aria-hidden="true"></iconify-icon>
                  {$_('media.batch.delete_selected')}
                </button>
              </div>
            {/if}
            <button
              type="button"
              class="btn btn-square shrink-0 btn-sm"
              class:btn-active={selecting}
              aria-label={$_(selecting ? 'message.cancel' : 'media.batch.select')}
              aria-pressed={selecting}
              disabled={!selecting && items.length === 0}
              use:tooltip={{ content: $_(selecting ? 'message.cancel' : 'media.batch.select'), followCursor: true }}
              onclick={toggleSelecting}
            >
              <iconify-icon icon={selecting ? icons.dismiss : icons.listCheck} width="1rem" aria-hidden="true"
              ></iconify-icon>
            </button>
          </div>
        {/if}
      {/snippet}

      {#snippet empty()}
        {#if listError || (result && !result.total)}
          <div role="status" class="w-full">
            <Empty title={$_(listError || (query.keyword ? 'media.no_matches' : 'media.library_empty'))}>
              {#if listError === 'media.list_failed'}
                <button type="button" class="empty-action" onclick={retryList}>{$_('action.reload')}</button>
              {/if}
            </Empty>
          </div>
        {/if}
      {/snippet}

      <!-- grid view -->
      {#snippet item(item)}
        {@const pointerClass = 'cursor-pointer transition-colors hover:text-primary'}
        {@const transClass = 'transition-all duration-300'}
        <!-- only administrators get the actions menu, whose white trigger needs the poster dimmed behind it -->
        {@const actionable = user.current?.role === 'admin' && !selecting}
        {@const btnClass = 'text-white hover:bg-base-300 hover:text-base-content'}
        <!-- items open as links, or toggle their selection while items are being selected -->
        {@const href = selecting ? undefined : `${page.url.pathname}/${item.id}`}
        {@const picked = selected.includes(item.id)}
        <div role="presentation" class="lib-cover group @container relative" onmouseenter={() => hoverBackdrop(item)}>
          <Rating
            score={item.rating}
            class="pointer-events-none absolute top-1.5 left-1.5 z-1 text-[clamp(0.875rem,8cqw,1rem)]"
          />
          {#if selecting}
            <input
              type="checkbox"
              class="pointer-events-none checkbox absolute top-1.5 right-1.5 z-1 checkbox-sm checkbox-primary not-checked:bg-base-100"
              checked={picked}
              tabindex="-1"
              aria-hidden="true"
            />
          {/if}
          <div
            class:hidden={!actionable}
            class="absolute right-0 bottom-0 z-1 p-1.5 opacity-0 group-focus-within:opacity-100 group-hover:opacity-100 {transClass}"
          >
            <MediaActions
              {item}
              libraryId={Number(libId)}
              danmaku={lib?.lib_type === 'movie' || lib?.lib_type === 'tv_show'}
              class="dropdown-left dropdown-end"
              triggerClass={btnClass}
              onscrape={() => search()}
              ondelete={() => search()}
            />
          </div>
          <!-- the title below is the keyboard and screen-reader entry; the cover only widens the click
          target, and stays one element in both modes so toggling selection never rebuilds the poster -->
          <a
            {href}
            tabindex="-1"
            aria-hidden="true"
            class="block w-full cursor-pointer"
            onclick={(event) => {
              if (selecting) {
                event.preventDefault();
                open(item);
              }
            }}
          >
            <Image
              proxy="store"
              src={item.poster}
              icon={lib ? LibType[lib.lib_type].icon : undefined}
              width="100%"
              ratio="2/3"
              class="lib-poster rounded-card! {actionable ? 'group-hover:brightness-75' : ''} {transClass}"
            />
          </a>
        </div>
        <div class="@container flex-col-center gap-0.5 px-1 pt-2">
          <svelte:element
            this={selecting ? 'button' : 'a'}
            {href}
            type={selecting ? 'button' : undefined}
            class="line-clamp-1 text-center text-[clamp(0.8125rem,8cqw,0.9375rem)] font-semibold focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary {pointerClass}"
            title={item.title ?? item.name}
            role={selecting ? 'button' : 'link'}
            aria-pressed={selecting ? picked : undefined}
            onclick={selecting ? () => open(item) : undefined}
          >
            {item.title ?? item.name}
          </svelte:element>
          <div class="min-h-4 text-xs opacity-50">{item.year}</div>
        </div>
      {/snippet}

      {#snippet paginator(disabled)}
        <Paginator
          {disabled}
          total={result?.total}
          bind:current={query.page_num}
          size={query.page_size}
          onchange={() => search(true)}
        />
      {/snippet}
    </DataView>
  </Container>

  <Backdrop proxy="store" src={backdrop} />

  <BatchPlanDialog
    bind:this={planDialog}
    onfinish={() => {
      selecting = false;
      search();
    }}
  />
{/if}

<style>
  /* lift the poster off the page and raise it on hover */
  :global(.lib-poster) {
    box-shadow:
      0 0 0 1px color-mix(in oklab, var(--color-base-content) 8%, transparent),
      0 4px 10px -4px color-mix(in oklab, var(--color-shade) 22%, transparent);
  }

  /* the whole cover moves, so the rating, checkbox, and actions menu rise with the poster */
  :global(.lib-cover) {
    transition: transform 300ms ease;
  }

  /* keep an open actions menu above neighboring covers */
  :global(.lib-cover:hover),
  :global(.lib-cover:focus-within) {
    z-index: 2;
  }

  @media (hover: hover) and (width >= 64rem) {
    :global(.lib-cover:hover) {
      transform: translateY(-3px);
    }

    :global(.group:hover .lib-poster) {
      box-shadow:
        0 0 0 1px color-mix(in oklab, var(--color-base-content) 10%, transparent),
        0 16px 28px -12px color-mix(in oklab, var(--color-shade) 34%, transparent);
    }
  }
</style>
