<script lang="ts">
  import { registerAssistantContext } from '$lib/assistant/context';
  import { api } from '$lib/api';
  import {
    Container,
    DataView,
    Empty,
    FavoriteNotice,
    HCell,
    Paginator,
    Search,
    SearchHit,
    searchFavorites,
    type SearchFavorites
  } from '$lib/components';
  import { _ } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import { restorePosition, user } from '$lib/stores.svelte';
  import type { IndexerAuth, IndexerConfig, Page, Resource, Resp } from '$lib/types';
  import { fly } from '$lib/utils/motion';
  import { onDestroy, onMount, untrack } from 'svelte';
  import { fade } from 'svelte/transition';
  import { queryParameters, ssp } from 'sveltekit-search-params';
  import type { PageData } from './$types';

  let { data }: { data: PageData } = $props();

  // the URL query parameters
  const query = queryParameters(
    {
      keyword: ssp.string(''),
      tab_id: ssp.string(),
      page_num: ssp.number(),
      page_size: ssp.number()
    },
    {
      pushHistory: false,
      showDefaults: false
    }
  );

  type Tab = {
    id: string;
    name: string;
    keyword: string;
    loading: boolean | null;
    resources: Resource[];
    favorites?: SearchFavorites;
    coverRatio: string;
    total: number | null;
    pageNum: number;
    pageSize: number;
    simpleMode: boolean;
    config: IndexerConfig;
  };
  let tabs: Record<string, Tab> = $state({});
  let isEmpty: boolean = $derived(!query.keyword && Object.keys(tabs).length === 0);
  let activeId: string | null = $state(null);
  let transition: boolean = $state(false);
  let requests: Record<string, AbortController> = {};
  let currentKeyword: string | undefined;
  let disposed = false;

  /**
   * Cancel the pending indexer requests for the current search.
   */
  function cancelRequests() {
    for (const request of Object.values(requests)) request.abort();
    requests = {};
  }

  /**
   * Start a search across the available indexers.
   *
   * @param keyword - Submitted keyword shared by this search and its pages.
   */
  function search(keyword: string) {
    currentKeyword = keyword;
    cancelRequests();
    tabs = {};
    if (!keyword) {
      activeId = null;
      return;
    }
    for (const route of data.menus[1].routes) {
      // '/websearch/id' => 'id'
      const id = route.path?.slice(11);
      if (!id) {
        continue;
      }
      load(id, keyword, route.title);
    }
    // record search history
    api.post('user/history/record', {
      json: { rel_type: 'search', rel_id: 0, keyword }
    });
  }

  /**
   * Load one indexer's page while its request is current.
   *
   * @param id - Indexer ID.
   * @param keyword - Keyword submitted for this tab.
   * @param name - Indexer name when opening a new tab.
   * @returns A promise that settles after the page is loaded or superseded.
   */
  async function load(id: string, keyword: string, name?: string): Promise<void> {
    requests[id]?.abort();
    const request = new AbortController();
    requests[id] = request;
    const { signal } = request;
    let loadingTimer: number | undefined;
    let restored = false;
    try {
      if (name !== undefined) {
        const { data: config } = await api.get(`flow/indexer/${id}/config`, { signal }).json<Resp<IndexerConfig>>();
        if (signal.aborted || !config.search?.keyword?.global) return;
        if (config.auth?.login?.required) {
          const { data: auth } = await api.get(`flow/indexer/${id}/auth`, { signal }).json<Resp<IndexerAuth>>();
          if (signal.aborted || auth?.name == null) return;
        }
        const display = config.search.display;
        restored = query.tab_id === id;
        tabs[id] = {
          id,
          name,
          keyword,
          loading: null,
          resources: [],
          total: null,
          pageNum: (restored && query.page_num) || 1,
          pageSize: (restored && query.page_size) || (display?.page_size ?? 20),
          simpleMode: false,
          coverRatio: display?.cover_ratio ?? '16/9',
          config
        };
        if (restored) activeId = id;
      }
      const tab = tabs[id];
      const { pageNum, pageSize } = tab;
      activeId ??= id;
      tab.loading = false;
      loadingTimer = window.setTimeout(() => {
        if (!signal.aborted) tab.loading = true;
      }, 500);
      const { data: results } = await api
        .post(`flow/graph/${id}/execute`, {
          signal,
          json: { $start: 'search_start', page_num: pageNum, page_size: pageSize, keyword }
        })
        .json<Resp<Page<Resource>>>();
      if (signal.aborted) return;
      if (!results?.items) {
        tab.resources = [];
        tab.favorites = undefined;
        tab.total = null;
        return;
      }
      tab.resources = results.items;
      tab.favorites = tab.config.details ? searchFavorites(id, results.items, signal) : undefined;
      tab.total = results.total ?? results.items.length;
      tab.simpleMode = results.total == null;
      if (name === undefined && activeId === id) {
        query.tab_id = id;
        query.page_num = pageNum;
        query.page_size = pageSize;
      }
    } catch (error) {
      if (signal.aborted) return;
      console.error(error);
      if (tabs[id]) {
        tabs[id].resources = [];
        tabs[id].favorites = undefined;
        tabs[id].total = null;
      }
    } finally {
      window.clearTimeout(loadingTimer);
      if (!signal.aborted) {
        if (tabs[id]) tabs[id].loading = null;
        else if (activeId === id) activeId = Object.keys(tabs)[0] ?? null;
        if (restored && activeId === id) restorePosition(window);
      }
    }
  }

  $effect(() => {
    const keyword = query.keyword;
    untrack(() => {
      if (keyword !== currentKeyword) search(keyword);
    });
  });
  onDestroy(() => {
    disposed = true;
    cancelRequests();
  });
  onMount(() =>
    registerAssistantContext(() => ({
      page_type: 'web_search',
      route: '/websearch/global',
      workflow_id: activeId && tabs[activeId] ? Number(activeId) : null,
      keyword: (query.keyword ?? '').slice(0, 255)
    }))
  );
</script>

<Container rowGap="1rem">
  <div class="flex-center {isEmpty ? 'mt-[25vh]' : 'mt-4'} {transition ? 'duration-500' : ''}">
    {#if isEmpty}
      <span class="app-name text-5xl text-shadow-lg" transition:fly={{ y: -50, duration: transition ? 200 : 0 }}>
        {$_('app.name', { locale: 'en-US' })}
      </span>
    {/if}
  </div>
  <div class="flex-center px-2">
    <Search
      manual
      label={$_('field.keyword')}
      value={query.keyword}
      onsearch={(keyword) => {
        if (disposed) return;
        transition = Object.keys(tabs).length === 0 ? !!keyword : !keyword;
        if (keyword === currentKeyword) search(keyword);
        else query.keyword = keyword;
      }}
      maxWidth="42rem"
      small={false}
    />
  </div>
  {#if isEmpty && !data.menus[1]?.routes.length}
    <Empty compact class="mt-6" title={$_('empty.indexers.title')} description={$_('empty.indexers.tip')}>
      {#if user.current?.role === 'admin'}
        <a href="/settings/workflows/templates" class="empty-action">
          <iconify-icon icon={icons.flowchart} width="1rem" aria-hidden="true"></iconify-icon>
          {$_('empty.browse_templates')}
        </a>
      {/if}
    </Empty>
  {/if}
  {#if !isEmpty}
    <div class="tabs-border tabs" in:fly={{ y: 100, duration: transition ? 200 : 0 }}>
      {#each Object.values(tabs) as tab (tab.id)}
        <label class="tab gap-1.25">
          <input
            type="radio"
            checked={activeId === tab.id}
            onclick={() => {
              activeId = tab.id;
              query.tab_id = activeId;
              query.page_num = tab.pageNum;
              query.page_size = tab.pageSize;
            }}
          />
          <span class="font-semibold {activeId === tab.id ? 'text-shadow-xs' : ''}">{tab.name}</span>
          {#if tab.total}
            <span class="min-w-5 pb-2 text-[10px] italic" in:fade>
              {tab.total > 99 ? '99+' : tab.total}
            </span>
          {:else if tab.loading}
            <span class="loading loading-xs min-w-5 loading-spinner" in:fade></span>
          {/if}
        </label>
        <div class="tab-content mt-2">
          <FavoriteNotice favorites={tab.favorites} />
          <DataView loading={tab.loading} data={tab.resources}>
            {#snippet header()}
              <HCell width="100%" />
              <HCell width={['6rem', '3rem']} />
            {/snippet}
            {#snippet row(rsrc)}
              <SearchHit
                mode="table"
                {rsrc}
                indexerId={tab.id}
                indexerConfig={tab.config}
                favorites={tab.favorites}
                coverRatio={tab.coverRatio}
              />
            {/snippet}
            {#snippet paginator(disabled)}
              <Paginator
                {disabled}
                bind:current={tab.pageNum}
                size={tab.pageSize}
                total={tab.total}
                simpleMode={tab.simpleMode}
                onchange={() => {
                  if (!disposed && tabs[tab.id] === tab) load(tab.id, tab.keyword);
                }}
              />
            {/snippet}
          </DataView>
        </div>
      {/each}
    </div>
  {/if}
</Container>
