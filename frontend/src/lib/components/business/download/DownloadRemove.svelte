<script lang="ts">
  import { Modal } from '$lib/components';
  import { _ } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import type { DownloadTask, DownloadTaskActionResult } from '$lib/types';
  import { onDestroy, tick } from 'svelte';
  import { applyTaskAction } from './task-actions';

  let { onconfirm }: { onconfirm?: (results: DownloadTaskActionResult[]) => void } = $props();
  let tasks = $state<Pick<DownloadTask, 'id' | 'name'>[]>([]);
  let results = $state<DownloadTaskActionResult[]>([]);
  let local = $state(false);
  let submitting = $state(false);
  let generation = 0;
  let modal: Modal;
  let closeButton: HTMLButtonElement;

  const names = $derived(new Map(tasks.map((task) => [task.id, task.name])));
  const remaining = $derived(results.filter((item) => item.status !== 'completed'));
  const ids = $derived(
    results.length
      ? results.filter((item) => item.status === 'failed').map((item) => item.id)
      : tasks.map((task) => task.id)
  );
  const title = $derived(
    results.length
      ? $_('download.delete_results')
      : tasks.length > 1
        ? $_('download.batch_delete_title', tasks.length)
        : $_('action.delete', $_('entity.download'))
  );

  /**
   * Open a fresh confirmation for the selected tasks.
   *
   * @param selection - Tasks displayed when the user chose to delete.
   */
  export function showModal(selection: Pick<DownloadTask, 'id' | 'name'>[]) {
    generation++;
    tasks = selection.map(({ id, name }) => ({ id, name }));
    results = [];
    local = false;
    submitting = false;
    modal.show();
  }

  /**
   * Delete the selection or retry only its confirmed failures.
   *
   * @param event - Form submission for the current confirmation.
   * @returns A promise that settles after recording the outcome.
   */
  async function del(event: SubmitEvent) {
    event.preventDefault();
    if (submitting || !ids.length) return;
    const opened = generation;
    submitting = true;
    const reported = await applyTaskAction('delete', ids, local);
    if (opened !== generation) return;
    submitting = false;
    onconfirm?.(reported);
    if (!modal.isOpen()) return;
    const latest = new Map([...results, ...reported].map((item) => [item.id, item]));
    results = [...latest.values()];
    if (results.every((item) => item.status === 'completed')) {
      modal.close();
    } else if (!ids.length) {
      await tick();
      if (opened === generation && modal.isOpen()) closeButton?.focus();
    }
  }
  onDestroy(() => generation++);
</script>

<Modal icon={icons.delete} {title} bind:this={modal}>
  <form method="post" onsubmit={del}>
    <div aria-live="polite">
      {#if results.length}
        <p class="mt-3 text-sm">{$_('download.delete_summary', [results.length - remaining.length, results.length])}</p>
        <ul class="mt-2 max-h-[40dvh] divide-y divide-base-content/10 overflow-y-auto">
          {#each remaining as item (item.id)}
            <li class="py-2 text-sm">
              <p class="font-medium wrap-anywhere">
                {names.get(item.id)} <span class="font-normal opacity-65">#{item.id}</span>
              </p>
              {#if item.status === 'accepted'}
                <p class="text-base-content/75">{$_('alert.download_action_accepted')}</p>
              {:else if item.status === 'failed'}
                <p class="flex items-start gap-1.5 text-base-content">
                  <iconify-icon icon={icons.warning} width="1rem" class="mt-0.5 shrink-0 text-error" aria-hidden="true"
                  ></iconify-icon>
                  {$_('download.delete_failed', $_(`alert.${item.reason}`))}
                </p>
              {:else}
                <p class="text-base-content/75">{$_('alert.outcome_unknown')}</p>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
    </div>
    <fieldset class="mt-2 fieldset">
      <label class="mt-2 fieldset-label w-fit">
        <input
          type="checkbox"
          class="checkbox"
          bind:checked={local}
          disabled={submitting || !!results.length}
          name="local"
        />
        <span class="text-sm text-base-content/80">{$_('download.delete_local')}</span>
      </label>
    </fieldset>
    <div class="modal-action">
      <button type="button" class="btn" bind:this={closeButton} onclick={() => modal.close()}>
        {results.length ? $_('action.close') : $_('message.cancel')}
      </button>
      {#if ids.length}
        <button type="submit" class="btn btn-submit" disabled={submitting}>
          {results.length ? $_('download.retry_failed', ids.length) : $_('message.confirm')}
          {#if submitting}
            <span class="loading loading-xs loading-dots"></span>
          {/if}
        </button>
      {/if}
    </div>
  </form>
</Modal>
