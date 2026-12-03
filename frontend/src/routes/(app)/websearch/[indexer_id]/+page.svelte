<script lang="ts">
  import { registerAssistantContext } from '$lib/assistant/context';
  import { enhance } from '$app/forms';
  import { beforeNavigate } from '$app/navigation';
  import { page } from '$app/state';
  import { api } from '$lib/api';
  import {
    alert,
    Button,
    confirm,
    Container,
    DataView,
    FavoriteNotice,
    HCell,
    Label,
    Modal,
    Paginator,
    Search,
    SearchHit,
    searchFavorites,
    Skeleton,
    type PaginatorProps,
    type SearchFavorites
  } from '$lib/components';
  import { createFormSchema, createLoading } from '$lib/helpers';
  import { _ } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import { captureScrollPosition, restorePosition } from '$lib/stores.svelte';
  import type { IndexerAuth, Page, Resource, Resp, ViewMode, ViewModes } from '$lib/types';
  import { sniffer } from '$lib/utils/browser';
  import { aspectRatio } from '$lib/utils/number';
  import { onDestroy, onMount, tick, untrack } from 'svelte';
  import { MediaQuery } from 'svelte/reactivity';
  import { queryParameters, ssp } from 'sveltekit-search-params';
  import type { PageData } from './$types';

  // the indexer configurations
  let { data }: { data: PageData } = $props();
  let { display, keyword, filters: querySchema } = $derived(data.config.search ?? {});
  let { login: loginConfig } = $derived(data.config.auth ?? {});

  // the indexer ID
  let indexerId: string = $derived(page.params.indexer_id ?? '');

  // the URL query parameters
  const query = queryParameters(
    {
      view_mode: ssp.string(),
      page_num: ssp.number(0),
      page_size: ssp.number(0),
      keyword: ssp.string(''),
      filters: ssp.string()
    },
    {
      pushHistory: false
    }
  );

  // the grid columns for the cover shape
  let gridClass = $derived(
    `grid-cols-2 ${aspectRatio(display?.cover_ratio) > 1 ? 'grid-cols-sparse' : 'grid-cols-compact'}`
  );

  // the data view instance
  let view: DataView<Resource>;
  let viewModes: ViewModes | undefined = $state(undefined);

  // the resources to display
  let resources: Resource[] = $state([]);
  let favorites: SearchFavorites | undefined = $state();
  let pagination: Omit<PaginatorProps, 'current' | 'size'> = $state({ onchange: () => search(true) });

  // the login modal and user credentials
  let loginModal: Modal;
  let loggedUser: string | null = $state(null);
  let username: string | null = $state(null);
  let password: string | null = $state(null);
  const loginSchema = createFormSchema(({ text, password }) => ({
    username: text().maxlength(64),
    password: password().maxlength(64)
  }));

  // the loading states
  const outerLoading = createLoading();
  const innerLoading = createLoading();
  const loginLoading = createLoading();
  const authLoading = createLoading();

  // the abort controller
  let abortController: AbortController | null = null;

  // the standalone display mode media query
  const standaloneMode = new MediaQuery('(display-mode: standalone)');

  // capture the scroll position of the current page
  beforeNavigate(({ from, to }) => {
    captureScrollPosition(from, to, view, standaloneMode.current);
  });

  /**
   * Get auth status.
   *
   * @param warning - Whether to show a warning message.
   */
  async function auth(warning: boolean = false): Promise<void> {
    if (loginConfig) {
      authLoading.start();
      try {
        const resp = await api.get(`flow/indexer/${indexerId}/auth`).json<Resp<IndexerAuth>>();
        // if the user is logged in, get the user name from the response
        loggedUser = resp.data?.name ?? null;
        if (warning && loggedUser === null) {
          alert({ level: 'warning', message: 'login_failed' });
        }
      } finally {
        authLoading.end();
      }
    }
  }

  /**
   * Login to the indexer with the provided credentials.
   *
   * @param loginForm - Form element.
   */
  function login(loginForm: HTMLFormElement) {
    loginLoading.start();
    api
      .post(`flow/graph/${indexerId}/execute`, {
        json: {
          $start: 'auth_start',
          username: username,
          password: password
        }
      })
      .then(() => {
        loginModal.close();
        auth(true).then(() => search());
        setTimeout(() => loginForm.reset(), 200);
      })
      .finally(() => {
        loginLoading.end();
      });
  }

  /**
   * Logout the user from the indexer.
   */
  async function logout(): Promise<void> {
    authLoading.start();
    try {
      const resp = await api.post(`flow/indexer/${indexerId}/logout`);
      // if the user is logged out, set the user name to null
      if (resp.ok) {
        loggedUser = null;
      }
    } finally {
      authLoading.end();
    }
  }

  /**
   * Search for resources.
   *
   * @param toTop - Whether to scroll to the top of the page after the search.
   */
  function search(toTop: boolean = false) {
    // abort the previous request
    abortController?.abort();

    // check if the keyword is required but not provided, or the user is not logged in
    if ((keyword?.required && !query.keyword) || (loginConfig?.required && loggedUser === null)) {
      resources = [];
      favorites = undefined;
      pagination.total = null;
      pagination.totalPages = null;
      innerLoading.end();
      outerLoading.end();
      return;
    }

    // execute the search request
    abortController = new AbortController();
    const { signal } = abortController;
    const id = indexerId;
    const hasDetails = !!data.config.details;
    innerLoading.start();
    api
      .post(`flow/graph/${id}/execute`, {
        signal,
        json: {
          $start: 'search_start',
          page_num: query.page_num,
          page_size: query.page_size,
          keyword: query.keyword,
          mobile: sniffer.isMobile(),
          ...(query.filters ? JSON.parse(query.filters) : {})
        }
      })
      .json<Resp<Page<Resource>>>()
      .then(({ data }) => {
        if (signal.aborted) return;
        if (!data || !data.items) {
          resources = [];
          favorites = undefined;
          pagination.total = null;
          pagination.totalPages = null;
          return;
        }
        resources = data.items;
        favorites = hasDetails ? searchFavorites(id, data.items, signal) : undefined;
        if (data.total === null || data.total === undefined) {
          if (data.totalPages) {
            pagination.total = null;
            pagination.totalPages = data.totalPages;
            pagination.simpleMode = false;
          } else {
            pagination.total = resources.length;
            pagination.simpleMode = true;
          }
        } else {
          pagination.total = data.total;
          pagination.simpleMode = false;
        }
      })
      .catch((error) => {
        if (!signal.aborted && error.name !== 'AbortError') {
          resources = [];
          favorites = undefined;
          pagination.total = null;
          pagination.totalPages = null;
        }
      })
      .finally(() => {
        if (!signal.aborted) {
          innerLoading.end();
          outerLoading.end();
          tick().then(() => {
            restorePosition(standaloneMode.current ? view : window, toTop);
          });
        }
      });

    // record search history
    if (query.keyword && indexerId) {
      api.post('user/history/record', {
        json: { rel_type: 'search', rel_id: indexerId, keyword: query.keyword }
      });
    }
  }

  let _indexerId: string | null = null;
  $effect(() => {
    if (_indexerId !== indexerId) {
      untrack(() => {
        outerLoading.start();
        // get supported view modes from config
        const modes = display?.view_modes ?? [];
        viewModes = (Array.isArray(modes) && modes.length > 0 ? modes : ['table']) as ViewModes;
        // initialize query parameters
        const params = page.url.searchParams;
        query.keyword = params.get('keyword') || '';
        query.filters = params.get('filters') || '';
        query.page_num = Number(params.get('page_num')) || 1;
        query.page_size = (display?.page_size ?? Number(params.get('page_size'))) || 20;
        let viewMode = params.get('view_mode') as ViewMode | null;
        if (!viewMode || !viewModes.includes(viewMode)) {
          viewMode = viewModes[0];
        }
        query.view_mode = viewMode;
        // search for resources
        if (loginConfig?.required) {
          auth().then(() => search());
        } else {
          auth();
          search();
        }
        _indexerId = indexerId;
      });
    }
  });
  onDestroy(() => abortController?.abort());
  onMount(() =>
    registerAssistantContext(() => {
      const workflowId = Number(indexerId);
      if (!Number.isSafeInteger(workflowId) || workflowId < 1 || String(workflowId) !== indexerId) return null;
      return {
        page_type: 'web_search',
        route: `/websearch/${indexerId}`,
        workflow_id: workflowId,
        keyword: (query.keyword ?? '').slice(0, 255)
      };
    })
  );
</script>

<Container class="pull-to-refresh" loading={$outerLoading}>
  {#snippet skeleton()}
    <div class="flex w-full flex-col lg:px-2">
      <div class="flex min-h-14 items-center justify-center gap-2 p-2">
        <Skeleton type="block" class="h-8 w-full max-w-xl" />
      </div>
      {#if viewModes?.[0] === 'grid'}
        <ul class="grid grid-cols-2 gap-2 px-2 py-4 lg:gap-4 {gridClass}">
          <Skeleton count={12} ratio={display?.cover_ratio ?? '16/9'} />
        </ul>
      {:else}
        <div class="px-1 py-2">
          <Skeleton
            type="row"
            count={8}
            ratio={display?.cover_ratio ?? '16/9'}
            class="border-b border-base-content/10"
          />
        </div>
      {/if}
    </div>
  {/snippet}

  <FavoriteNotice {favorites} />
  <DataView
    bind:this={view}
    bind:mode={query.view_mode as ViewMode}
    modes={viewModes}
    data={resources}
    loading={$innerLoading}
    hideOnScroll={standaloneMode.current}
    filtersClass="sm:justify-center"
    {gridClass}
    itemClass="card-surface card-hover overflow-hidden"
    skeleton={{ ratio: display?.cover_ratio ?? '16/9' }}
  >
    {#snippet filters()}
      <Search
        manual
        required={keyword?.required}
        label={$_('field.keyword')}
        bind:value={query.keyword}
        onsearch={() => {
          query.page_num = 1;
          search(true);
        }}
        schema={querySchema}
        filters={query.filters}
        onfilter={(value) => {
          query.page_num = 1;
          query.filters = value;
          search(true);
        }}
        maxWidth="36rem"
      />
    {/snippet}

    {#snippet actions()}
      {#if loginConfig}
        {#if loggedUser !== null}
          <Button
            square={!loggedUser}
            ghost={false}
            icon={icons.userFill}
            text={loggedUser}
            class="max-w-36 *:last:max-sm:hidden"
            disabled={$authLoading !== null}
            loading={$authLoading}
            onclick={() => {
              confirm({
                icon: icons.user,
                title: $_('app.logout'),
                onconfirm: () => logout().then(() => search())
              });
            }}
          />
        {:else}
          <Button
            square={false}
            icon={icons.user}
            text={$_('app.login')}
            class="max-w-36 bg-base-300 opacity-50!"
            disabled={$authLoading !== null}
            loading={$authLoading}
            onclick={() => loginModal.show()}
          />
        {/if}
      {/if}
    {/snippet}

    <!-- table view -->
    {#snippet header()}
      <HCell width="100%" />
      <HCell width={['6rem', '3rem']} />
    {/snippet}
    {#snippet row(rsrc)}
      <SearchHit
        mode="table"
        {rsrc}
        {indexerId}
        {favorites}
        indexerConfig={data.config}
        coverRatio={display?.cover_ratio}
      />
    {/snippet}

    <!-- grid view -->
    {#snippet item(rsrc)}
      <SearchHit
        mode="grid"
        {rsrc}
        {indexerId}
        {favorites}
        indexerConfig={data.config}
        coverRatio={display?.cover_ratio}
      />
    {/snippet}

    {#snippet paginator(disabled)}
      <Paginator {disabled} {...pagination} bind:current={query.page_num} size={query.page_size} />
    {/snippet}
  </DataView>
</Container>

<Modal title={$_('app.login')} bind:this={loginModal}>
  <form
    method="post"
    use:enhance={({ formElement, cancel }) => {
      cancel();
      login(formElement);
    }}
  >
    <fieldset class="fieldset">
      <Label>{$_('field.username')}</Label>
      <label class="input w-full">
        <iconify-icon icon={icons.user}></iconify-icon>
        <input class="grow" bind:value={username} {...loginSchema.username} />
      </label>
      <Label>{$_('field.password')}</Label>
      <label class="input w-full">
        <iconify-icon icon={icons.key}></iconify-icon>
        <input class="grow" bind:value={password} {...loginSchema.password} />
      </label>
    </fieldset>
    <div class="modal-action">
      <button type="button" class="btn" onclick={() => loginModal.close()}>
        {$_('message.cancel')}
      </button>
      <button type="submit" class="btn btn-submit" disabled={$loginLoading !== null}>
        {$_('app.login')}
        {#if $loginLoading}
          <span class="loading loading-xs loading-dots"></span>
        {/if}
      </button>
    </div>
  </form>
</Modal>
