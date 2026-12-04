<script lang="ts">
  import { enhance } from '$app/forms';
  import { api } from '$lib/api';
  import { FileTree, Label, Modal, Select } from '$lib/components';
  import { DEFAULT_SUB_PATTERN, DEFAULT_SUB_REPL } from '$lib/constants';
  import { TransferMethod } from '$lib/enums';
  import { createFormSchema, createLoading } from '$lib/helpers';
  import { _ } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import type { DownloadDir, Downloader, MediaLib, Resp } from '$lib/types';
  import { onDestroy } from 'svelte';

  // the modal dialog and file tree instance
  let modal: Modal;
  let fileTree: FileTree;

  // the download directory and download clients
  let directory: DownloadDir | null = $state(null);
  let downloaders: Downloader[] = $state([]);
  let downloaderId: number = $state(0);

  // the media libraries and transfer options
  let mediaLibs: MediaLib[] = $state([]);
  let transferLibId: number = $state(0);
  let transferMethod: keyof typeof TransferMethod = $state('hardlink');
  let supportsHardlink: boolean = $state(true);
  let subPattern: string = $state(DEFAULT_SUB_PATTERN);
  let subRepl: string = $state(DEFAULT_SUB_REPL);

  const platformReady = getPlatform().then((platform) => {
    supportsHardlink = platform !== 'win32';
    transferMethod = supportsHardlink ? 'hardlink' : 'symlink';
  });

  // the torrent input and magnet link
  let files: FileList | null = $state(null);
  let link: string = $state('');

  // the selected downloader and its source capabilities
  let selectedDownloader = $derived(downloaders.find((downloader) => downloader.id === downloaderId));
  let isOpenList = $derived(selectedDownloader?.driver === 'openlist');
  let acceptsTorrent = $derived(selectedDownloader?.source_types.includes('torrent') ?? false);
  let supportsPausedSubmission = $derived(selectedDownloader?.driver === 'rpc');

  // the submittable state
  let submittable = $derived.by(() => {
    if (downloaderId === 0) {
      return false;
    }
    if (files && files.length > 0) {
      return acceptsTorrent;
    }
    return link.trim() !== '';
  });

  // the loading state and form schema
  const loading = createLoading();
  const schema = createFormSchema(({ text }) => ({
    sub_pattern: text().maxlength(512).required(false),
    sub_repl: text().maxlength(512).required(false)
  }));

  // callback after task creation
  let oncreate: (() => void) | null;

  let openRequest = 0;
  onDestroy(() => openRequest++);

  /**
   * Open the form with the latest download destinations and optional source.
   *
   * @param uri - Download URI, or try the clipboard when omitted.
   * @param callback - Callback to run after creating the task.
   * @returns A promise that settles when the prompt opens or is superseded.
   */
  export async function show(uri?: string | null, callback?: () => void): Promise<void> {
    const request = ++openRequest;
    const [directories, clients, libraries] = await Promise.all([
      getDirectories(),
      getDownloaders(),
      getMediaLibs(),
      platformReady
    ]);
    if (request !== openRequest) return;
    downloaders = clients;
    mediaLibs = libraries;
    directory ??= directories[0] ?? null;
    if (!clients.length) downloaderId = 0;
    else if (!downloaderId) downloaderId = clients.find((client) => client.status !== 'down')?.id ?? 0;

    if (!uri && navigator.clipboard) {
      try {
        const text = (await navigator.clipboard.readText()).trim();
        if (text && text !== link) {
          const { data } = await api
            .post('download/validate', {
              body: text,
              searchParams: downloaderId ? { downloader_id: downloaderId } : undefined
            })
            .json<Resp<boolean>>();
          if (data) uri = text;
        }
      } catch {
        // manual entry is available when clipboard access or link validation fails
      }
    }
    if (request !== openRequest) return;
    if (uri) {
      link = uri;
      files = null;
    }
    oncreate = callback ?? null;
    modal.show();
  }

  /**
   * Get download directories.
   */
  async function getDirectories(): Promise<DownloadDir[]> {
    try {
      const resp = await api.get('download/dir/list').json<Resp<DownloadDir[]>>();
      return resp.data;
    } catch (error) {
      console.error(error);
      return [];
    }
  }

  /**
   * Get download clients.
   */
  async function getDownloaders(): Promise<Downloader[]> {
    try {
      const resp = await api.get('download/manager/list').json<Resp<Downloader[]>>();
      return resp.data;
    } catch (error) {
      console.error(error);
      return [];
    }
  }

  /**
   * Get media libraries.
   */
  async function getMediaLibs(): Promise<MediaLib[]> {
    try {
      const resp = await api.get('media/lib/list').json<Resp<MediaLib[]>>();
      return resp.data;
    } catch (error) {
      console.error(error);
      return [];
    }
  }

  /**
   * Get platform.
   */
  async function getPlatform(): Promise<string> {
    try {
      const resp = await api.get('system/platform').json<Resp<{ platform: string }>>();
      return resp.data.platform;
    } catch (error) {
      console.error(error);
      return '';
    }
  }

  /**
   * Add a download task.
   *
   * @param data - Form data.
   */
  function addTask(data: FormData) {
    loading.start();
    // append the `pause` field when the selected downloader supports it
    data.append('pause', (supportsPausedSubmission && !data.get('start')).toString());
    data.delete('start');
    // delete the transfer fields if no media library is selected
    if (!transferLibId) {
      data.delete('transfer_lib_id');
      data.delete('transfer_method');
      data.delete('sub_pattern');
      data.delete('sub_repl');
    }
    api
      .post('download/add', { body: data })
      .then(() => {
        modal.close();
        oncreate?.();
        setTimeout(() => {
          // reset the form
          transferLibId = 0;
          transferMethod = supportsHardlink ? 'hardlink' : 'symlink';
          subPattern = DEFAULT_SUB_PATTERN;
          subRepl = DEFAULT_SUB_REPL;
        }, 200);
      })
      .finally(() => {
        loading.end();
      });
  }

  $effect(() => {
    if (!acceptsTorrent) {
      files = null;
    }
  });
</script>

<Modal icon={icons.download} title={$_('action.add', $_('entity.download'))} maxWidth="36rem" bind:this={modal}>
  <form
    method="post"
    enctype="multipart/form-data"
    use:enhance={({ formData, cancel }) => {
      cancel();
      addTask(formData);
    }}
  >
    <fieldset class="fieldset">
      <Label required>{$_('download.downloader.title')}</Label>
      <Select
        required
        options={downloaders.map((d) => ({
          value: d.id,
          label: d.name,
          disabled: d.status === 'down'
        }))}
        bind:value={downloaderId}
        name="downloader_id"
        class="w-full"
      />
      <Label required>{$_('download.dir')}</Label>
      {#if directory}
        <button type="button" class="input w-full cursor-pointer" onclick={() => fileTree.showModal(directory?.path)}>
          <iconify-icon icon={icons.folder} width="1.5rem" class="opacity-50"></iconify-icon>
          <input
            type="text"
            autocomplete="off"
            class="grow cursor-pointer truncate text-left direction-rtl"
            value={directory.path.split('').reverse().join('')}
            readonly
          />
          <input type="text" class="hidden" name="dir" value={directory.path} />
          <span class="italic-text">{directory.free}</span>
        </button>
      {:else}
        <label class="input w-full">
          <iconify-icon icon={icons.folder} width="1.5rem" class="opacity-50"></iconify-icon>
          <input type="text" class="grow" name="dir" />
        </label>
      {/if}
      <Label required class="mt-6">{$_('download.prompt')}</Label>
      <textarea
        rows={5}
        placeholder={isOpenList ? $_('download.downloader.openlist.supported') : $_('download.supported')}
        class="textarea w-full"
        name="link"
        bind:value={link}
        disabled={files && files.length > 0}></textarea>
      {#if acceptsTorrent}
        <input type="file" accept=".torrent" class="file-input w-full file-input-sm" name="torrent" bind:files />
      {/if}
      {#if supportsPausedSubmission}
        <label class="mt-2 fieldset-label w-fit">
          <input type="checkbox" class="checkbox checkbox-sm" checked={true} name="start" />
          <span class="text-sm text-base-content/80">{$_('download.start')}</span>
        </label>
      {/if}
      <Label class="mt-6">{$_('download.transfer.title')}</Label>
      <Select
        options={[
          { value: 0, label: $_('download.transfer.none') },
          ...mediaLibs.map((lib) => ({ value: lib.id, label: lib.name }))
        ]}
        bind:value={transferLibId}
        name="transfer_lib_id"
        class="w-full"
      />
      {#if transferLibId}
        <Label required>{$_('download.transfer.method')}</Label>
        <div class="flex flex-wrap gap-4">
          {#each Object.entries(TransferMethod) as [value, method] (value)}
            {#if value !== 'hardlink' || supportsHardlink}
              <label class="flex cursor-pointer items-center gap-1.5">
                <input type="radio" class="radio radio-sm" name="transfer_method" {value} bind:group={transferMethod} />
                <span class="text-sm">{$_(method.label)}</span>
              </label>
            {/if}
          {/each}
        </div>
        <Label>{$_('download.transfer.substitution')}</Label>
        <div class="flex gap-2">
          <input
            placeholder={$_('download.transfer.sub_pattern')}
            class="input w-full truncate"
            bind:value={subPattern}
            {...schema.sub_pattern}
          />
          <input
            placeholder={$_('download.transfer.sub_repl')}
            class="input w-full truncate"
            bind:value={subRepl}
            {...schema.sub_repl}
            disabled={!subPattern}
          />
        </div>
      {/if}
    </fieldset>
    <div class="modal-action">
      <button type="button" class="btn" onclick={() => modal.close()}>
        {$_('message.cancel')}
      </button>
      <button type="submit" class="btn btn-submit" disabled={$loading !== null || !submittable}>
        {$_('message.confirm')}
        {#if $loading}
          <span class="loading loading-xs loading-dots"></span>
        {/if}
      </button>
    </div>
  </form>
</Modal>

<FileTree
  bind:this={fileTree}
  onlyDirs={true}
  onconfirm={(stats) => {
    directory = { path: stats.path, free: stats.free };
  }}
/>
