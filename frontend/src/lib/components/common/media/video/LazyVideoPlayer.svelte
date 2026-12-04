<script lang="ts">
  import { alert } from '$lib/components/common/notice/Alerts.svelte';
  import { onDestroy, tick } from 'svelte';
  import type VideoPlayer from './VideoPlayer.svelte';
  import type { VideoOptions, VideoPlayerOptions } from './VideoPlayer.svelte';

  const props: VideoPlayerOptions = $props();
  let Player = $state<typeof VideoPlayer>();
  let player: VideoPlayer | undefined = $state();

  let active = true;
  onDestroy(() => (active = false));

  /**
   * Load the player on first playback and reuse it for chapter and source changes.
   *
   * @param options - The media source and playback callbacks.
   * @returns A promise that settles after the player has opened the source.
   */
  export async function mount(options: VideoOptions): Promise<void> {
    if (!Player) {
      try {
        const module = await import('./VideoPlayer.svelte');
        if (!active) return;
        Player = module.default;
      } catch {
        if (active) {
          options.back?.();
          alert({ level: 'error', message: 'resource_load_failed' });
        }
        return;
      }
    }
    await tick();
    await player?.mount(options);
  }
</script>

{#if Player}
  <Player {...props} bind:this={player} />
{/if}
