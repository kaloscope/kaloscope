<script lang="ts">
  import { _ } from '$lib/i18n';
  import type { SearchFavorites } from './favorites.svelte';

  let { favorites }: { favorites?: SearchFavorites } = $props();
</script>

{#if favorites?.hasUnknown}
  <div class="mx-2 flex items-center gap-2 text-sm">
    <span role="status">{$_('status.favorite_unknown')}</span>
    <button type="button" class="btn btn-subtle btn-sm" onclick={favorites.retry}>{$_('action.retry')}</button>
  </div>
{/if}
