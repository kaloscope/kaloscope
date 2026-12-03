<script lang="ts">
  import { tooltip } from '$lib/actions';
  import { selectedKeys } from '$lib/components/common/interaction/Checkbox.svelte';
  import { api } from '$lib/api';
  import { registerAssistantContext } from '$lib/assistant/context';
  import { downloadPaths } from '$lib/assistant/navigation';
  import {
    alert,
    Badge,
    Button,
    Cell,
    Checkbox,
    DataView,
    DownloadRemove,
    DownloaderEmpty,
    Empty,
    HCell,
    Paginator,
    Search,
    Select,
    type PaginatorProps
  } from '$lib/components';
  import { retainFailedSelection } from '$lib/components/business/download/task-actions';
  import { copyText, createLoading, createSortField } from '$lib/helpers';
  import { _, dateTime } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import type { Downloader, DownloadTask, Page, Resp } from '$lib/types';
  import { pollWhileVisible } from '$lib/utils/timing';
  import { onMount, untrack } from 'svelte';

  let tasks: DownloadTask[] = $state([]);
  let name: string = $state('');
  let downloader: number | null = $state(null);
  let downloaders: Downloader[] = $state([]);
  // whether the downloader list has loaded without any entry
  let noDownloader: boolean = $state(false);
  let removeConfirm: DownloadRemove;
  let headerCheckbox: Checkbox;
  let navigatorClipboard = $state(false);

  const pagination: PaginatorProps = $state({ current: 1, size: 50, onchange: search });
  const ordering = createSortField();
  const loading = createLoading();

  // filters and page of the displayed tasks, so the assistant never reads unsubmitted input
  let displayed: {
    name: string;
    downloader_id: number | null;
    ordering: string;
    page_num: number;
    page_size: number;
  } | null = null;

  /**
   * Search for download tasks.
   *
   * @param page - Page number.
   * @param size - Page size.
   * @param auto - Whether to search automatically.
   */
  function search(page: number = 1, size: number = pagination.size, auto: boolean = false) {
    if (!auto) {
      loading.start();
    } else if ($loading !== null) {
      return;
    }
    const filters = { name, downloader_id: downloader || null, ordering: $ordering, page_num: page, page_size: size };
    api
      .get('download/list', {
        searchParams: {
          page_num: page,
          page_size: size,
          ordering: $ordering,
          downloader_id: downloader || 0,
          name: name,
          state: 'completed'
        }
      })
      .json<Resp<Page<DownloadTask>>>()
      .then(({ data }) => {
        pagination.current = page;
        pagination.size = size;
        pagination.total = data.total;
        tasks = data.items;
        displayed = filters;
      })
      .finally(() => {
        loading.end();
        syncSelection(auto);
      });
  }

  /**
   * Keep selected task IDs aligned with the current page.
   *
   * @param preserve - Whether to preserve selection across automatic refresh.
   */
  function syncSelection(preserve: boolean = false) {
    if (!headerCheckbox) {
      return;
    }
    if (!preserve) {
      headerCheckbox.unselectAll();
      return;
    }
    const currentKeys = new Set(tasks.map((task) => String(task.id)));
    const nextKeys = selectedKeys.filter((key) => currentKeys.has(key));
    selectedKeys.splice(0, selectedKeys.length, ...nextKeys);
  }

  /**
   * Delete selected download tasks.
   */
  function batchDelete() {
    const keys = new Set(selectedKeys);
    const selected = tasks.filter((task) => keys.has(String(task.id)));
    if (!selected.length) {
      alert({ message: 'select_delete_items' });
      return;
    }
    removeConfirm.showModal(selected);
  }

  /**
   * Build deduplicated error tooltip for a download task.
   *
   * @param task - Download task.
   * @returns The localized structured error and optional driver message.
   */
  function errorTooltip(task: DownloadTask): string {
    const kind = task.error_kind ? $_(`download.error.${task.error_kind}`) : '';
    return [...new Set([kind, task.error_msg].filter(Boolean))].join('\n');
  }

  /**
   * Copy the magnet link of a download task.
   *
   * @param task - Download task.
   */
  async function copyMagnetLink(task: DownloadTask) {
    if (task.magnet_link) {
      await copyText(task.magnet_link, 'magnet_link_copied');
    }
  }

  $effect(() => {
    $ordering; // eslint-disable-line
    untrack(() => search());
  });

  onMount(() =>
    registerAssistantContext(() =>
      displayed
        ? {
            page_type: 'completed_downloads',
            route: downloadPaths.completed_downloads,
            // only rows still displayed count as selected
            selected_ids: (headerCheckbox?.getSelectedKeys() ?? [])
              .map(Number)
              .filter((id) => tasks.some((task) => task.id === id)),
            filters: { ...displayed, name: displayed.name.slice(0, 255) }
          }
        : null
    )
  );

  onMount(() => {
    navigatorClipboard = !!navigator.clipboard;
    api
      .get('download/manager/list')
      .json<Resp<Downloader[]>>()
      .then(({ data }) => {
        downloaders = data;
        noDownloader = data.length === 0;
      });
    // refresh every 5 seconds while the page is visible
    const stopPolling = pollWhileVisible(() => search(pagination.current, pagination.size, true), 5000);
    // show an assistant action at once, keeping the page and selection
    const changed = () => search(pagination.current, pagination.size, true);
    window.addEventListener('download-task-changed', changed);
    return () => {
      stopPolling();
      window.removeEventListener('download-task-changed', changed);
    };
  });
</script>

<DataView dvh rowSelect loading={$loading} data={tasks} uniqueKey="id">
  {#snippet empty()}
    {#if noDownloader}
      <DownloaderEmpty />
    {:else}
      <Empty />
    {/if}
  {/snippet}
  {#snippet filters()}
    <Select
      filter
      options={[{ value: '', label: $_('enum.all') }, ...downloaders.map((d) => ({ value: d.id, label: d.name }))]}
      bind:value={downloader}
      label={$_('download.downloader.title')}
      onchange={() => search()}
    />
    <Search label={$_('field.name')} bind:value={name} onsearch={() => search()} />
  {/snippet}
  {#snippet actions()}
    <Button
      size="md"
      icon={icons.delete}
      text={$_('action.batch_delete', $_('entity.tasks'))}
      onclick={() => batchDelete()}
    />
  {/snippet}
  {#snippet header()}
    <HCell width="2rem">
      <Checkbox batch={tasks.length} bind:this={headerCheckbox} />
    </HCell>
    <HCell width={['8rem', null]} text={$_('download.downloader.title')} sort={ordering.bind('downloader_id')} />
    <HCell width="100%" text={$_('field.name')} sort={ordering.bind('name')} />
    <HCell actions />
  {/snippet}
  {#snippet row(task)}
    <Cell>
      <Checkbox key={String(task.id)} checked={selectedKeys.includes(String(task.id))} />
    </Cell>
    <Cell class="max-lg:hidden">
      {@const downloader = downloaders.find((d) => d.id === task.downloader_id)}
      {#if downloader}
        <Badge>{downloader.name}</Badge>
      {/if}
    </Cell>
    <Cell>
      <div class="flex w-full flex-col gap-2 pr-2">
        <div class="flex items-start justify-between gap-2">
          <span class="min-w-0 text-sm wrap-break-word">{task.name}</span>
          <div class="flex shrink-0 items-center gap-1 opacity-80">
            {#if task.error_kind || task.error_msg}
              <iconify-icon
                use:tooltip={{ content: errorTooltip(task), placement: 'left' }}
                icon={icons.warning}
                width="1.25rem"
                class="text-warning"
              ></iconify-icon>
            {/if}
          </div>
        </div>
        <div class="flex justify-between gap-2 text-xs opacity-50">
          <span>{task.ratio.slice(0, -6)}</span>
          <span>{$dateTime(task.completed_at)}</span>
        </div>
      </div>
    </Cell>
    <Cell
      actions={[
        {
          condition: !!task.magnet_link && navigatorClipboard,
          icon: icons.magnetUp,
          text: $_('action.copy', $_('field.link')),
          onclick: () => copyMagnetLink(task)
        },
        {
          condition: task.capabilities.includes('delete'),
          icon: icons.delete,
          text: $_('action.delete', $_('entity.task')),
          onclick: () => removeConfirm.showModal([task])
        }
      ]}
    />
  {/snippet}
  {#snippet paginator(disabled)}
    <Paginator {disabled} {...pagination} />
  {/snippet}
</DataView>

<DownloadRemove
  bind:this={removeConfirm}
  onconfirm={(results) => {
    retainFailedSelection(selectedKeys, results);
    search(pagination.current, pagination.size, true);
  }}
/>
