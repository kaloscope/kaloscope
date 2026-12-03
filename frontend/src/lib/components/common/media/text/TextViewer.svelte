<script lang="ts" module>
  import { persisted } from '$lib/stores.svelte';
  import type { Chapter, ContentBlock, ContentRun } from '$lib/types';
  import { matchChapterId } from '$lib/utils/chapter';
  import { settingsWithDefaults } from '$lib/utils/preferences';

  /** Delay in ms before auto-hiding the overlay controls. */
  const CONTROLS_HIDE_DELAY = 3000;

  /** Position within the current paragraph or block, independent of screen size. */
  export type TextPosition = { index: number; offset: number; percentage: number };

  /** Options passed to the text viewer mount function. */
  export type TextViewerOptions = {
    title?: string | null;
    chapters?: Chapter[];
    chapterId?: string | null;
    chapterChange?: (chapter: Chapter) => void;
    back?: () => void;
    position?: Pick<TextPosition, 'index' | 'offset'>;
    progress?: (position: TextPosition) => void;
    /** Let local readers check whether a failed image belongs to stale content. */
    imageError?: () => void;
  } & ({ text: string | string[]; blocks?: never } | { text?: never; blocks: ContentBlock[] });

  /** Color theme. */
  export type Theme = 'white' | 'cream' | 'sepia' | 'light' | 'green' | 'dark' | 'slate' | 'black';
  /** Font family. */
  export type Font = 'system' | 'serif' | 'sans' | 'kai' | 'mono';

  /** Persisted settings. */
  export type TextViewerSettings = {
    theme: Theme;
    font: Font;
    fontSize: number;
    lineHeight: number;
    paraSpacing: number;
    paddingX: number;
    sortDesc: boolean;
  };

  const THEMES: Record<Theme, { bg: string; text: string; muted: string; panel: string; bar: string }> = {
    white: {
      bg: '#fafaf5',
      text: '#333333',
      muted: '#999999',
      panel: '#ffffff',
      bar: 'rgba(0,0,0,0.06)'
    },
    cream: {
      bg: '#fdf6e3',
      text: '#5c4b3a',
      muted: '#9a8978',
      panel: '#ffffff',
      bar: 'rgba(0,0,0,0.08)'
    },
    sepia: {
      bg: '#f4ecd8',
      text: '#5b4636',
      muted: '#a08b76',
      panel: '#ffffff',
      bar: 'rgba(0,0,0,0.08)'
    },
    light: {
      bg: '#e6e6e6',
      text: '#444444',
      muted: '#888888',
      panel: '#ffffff',
      bar: 'rgba(0,0,0,0.08)'
    },
    green: {
      bg: '#dce8d8',
      text: '#3a4a3a',
      muted: '#6b7b6b',
      panel: '#ffffff',
      bar: 'rgba(0,0,0,0.08)'
    },
    dark: {
      bg: '#2b2b2b',
      text: '#cccccc',
      muted: '#666666',
      panel: '#222222',
      bar: 'rgba(0,0,0,0.5)'
    },
    slate: {
      bg: '#1a2128',
      text: '#b0bec5',
      muted: '#546e7a',
      panel: '#1e242c',
      bar: 'rgba(0,0,0,0.5)'
    },
    black: {
      bg: '#000000',
      text: '#aaaaaa',
      muted: '#444444',
      panel: '#1a1a1a',
      bar: 'rgba(0,0,0,0.5)'
    }
  };

  const FONTS: Record<Font, string> = {
    system: 'var(--font-sans)',
    sans: '"Noto Sans SC", "Noto Sans CJK SC", "Noto Sans", "PingFang SC", "Microsoft YaHei", sans-serif',
    serif: '"Noto Serif SC", "Noto Serif CJK SC", "Noto Serif", "Songti SC", "STSong", serif',
    kai: '"Kaiti SC", "KaiTi", "STKaiti", "ST Kaiti", "楷体", "楷体_GB2312", serif',
    mono: '"Noto Sans Mono CJK SC", "Noto Sans Mono", "SF Mono", "Cascadia Code", monospace'
  };

  const settings = persisted(
    'text-viewer',
    settingsWithDefaults<TextViewerSettings>(
      { theme: 'white', font: 'system', fontSize: 16, lineHeight: 1.8, paraSpacing: 1, paddingX: 2, sortDesc: false },
      { theme: Object.keys(THEMES), font: Object.keys(FONTS) }
    )
  );

  const SLIDER_CONFIGS = {
    fontSize: { i18n: 'media.text.font_size', min: 12, max: 28, step: 1, unit: 'px' },
    lineHeight: { i18n: 'media.text.line_height', min: 1.4, max: 3.0, step: 0.2, unit: '' },
    paraSpacing: { i18n: 'media.text.para_spacing', min: 0, max: 2, step: 0.5, unit: 'em' },
    paddingX: { i18n: 'media.text.padding_x', min: 0, max: 4, step: 0.5, unit: 'rem' }
  };

  /**
   * Normalize text payloads into the viewer's paragraph-based rendering model.
   *
   * @param text - Plain-text payload to display.
   * @returns Paragraphs retaining the indices supplied by local content APIs.
   */
  function normalizeTextContent(text: string | string[]): string[] {
    return (Array.isArray(text) ? text : text.split(/\n{2,}/)).map((paragraph) => paragraph.trim());
  }
</script>

<script lang="ts">
  import { _ } from '$lib/i18n';
  import { freeze, historyBack } from '$lib/stores.svelte';
  import { onMount, tick } from 'svelte';
  import ReaderFrame from '../ReaderFrame.svelte';

  // resource title
  let title = $state('');
  // paragraphs of the current chapter
  let paragraphs = $state<string[]>([]);
  // structured content of the current chapter
  let blocks = $state<ContentBlock[]>([]);
  // image failures in the current chapter
  let failedImages = $state<Record<string, boolean>>({});
  // callback to return from a local reading overlay
  let back = $state<(() => void) | undefined>(undefined);
  // the reading area's scroll container
  let scrollEl = $state<HTMLElement | undefined>(undefined);
  let contentEl = $state<HTMLDivElement | undefined>(undefined);
  // rendered anchors shared by paragraphs and structured blocks
  let blockEls = $state<HTMLElement[]>([]);
  let anchor: TextViewerOptions['position'];
  let progress: TextViewerOptions['progress'];
  let imageError: TextViewerOptions['imageError'];
  let restoring = false;
  let mountId = $state(0);
  let progressFrame = 0;
  let restoreFrame = 0;
  // available chapters
  let chapters = $state<Chapter[]>([]);
  // currently active chapter id from url or selection
  let chapterId = $state<string | null>(null);
  // index of the current chapter within the chapters array
  let chapterIndex = $derived(chapters.findIndex((c) => matchChapterId(c.id, chapterId)));
  // callback to notify parent of chapter change
  let chapterChange = $state<((c: Chapter) => void) | undefined>(undefined);
  // display title, resource title or current chapter title
  let currentTitle = $derived(title || (chapterIndex >= 0 ? chapters[chapterIndex] : null)?.title);
  // whether the chapter list is displayed in descending order
  let sortDesc = $derived(settings.current?.sortDesc ?? false);

  // whether the settings panel is open
  let settingsOpen = $state(false);
  // whether the chapters menu is open
  let chaptersOpen = $state(false);
  // whether the overlay controls are visible
  let controlsVisible = $state(true);

  // current theme colors
  let colors = $derived(THEMES[settings.current?.theme ?? 'white']);

  /**
   * Mount the text viewer with plain text or structured blocks.
   *
   * @param options - Text viewer options.
   */
  export async function mount(options: TextViewerOptions) {
    if (!options) {
      return;
    }
    const current = ++mountId;
    restoring = true;
    cancelAnimationFrame(progressFrame);
    cancelAnimationFrame(restoreFrame);
    progressFrame = 0;
    progress = options.progress;
    imageError = options.imageError;
    anchor = options.position ?? { index: 0, offset: 0 };
    blockEls = [];
    title = options.title ?? '';
    paragraphs = options.text === undefined ? [] : normalizeTextContent(options.text);
    blocks = options.blocks ?? [];
    failedImages = {};
    back = options.back;
    chapters = options.chapters ?? [];
    chapterId = options.chapterId ?? null;
    chapterChange = options.chapterChange;
    showControls();
    await tick();
    if (current !== mountId) return;
    restorePosition();
  }

  /**
   * Get currently visible paragraph or block and relative position inside it.
   *
   * @returns The current position, or null while content is hidden or being restored.
   */
  export function getPosition(): TextPosition | null {
    if (!scrollEl || !scrollEl.clientHeight || restoring) return null;
    const top = scrollEl.getBoundingClientRect().top + parseFloat(getComputedStyle(scrollEl).paddingTop);
    const index = blockEls.findIndex((el) => el && el.getBoundingClientRect().bottom > top);
    const block = blockEls[index];
    if (!block) return null;
    const rect = block.getBoundingClientRect();
    const offset = Math.max(0, Math.min(1, (top - rect.top) / Math.max(1, rect.height)));
    const end = scrollEl.scrollHeight - scrollEl.clientHeight;
    const percentage = end <= 0 || scrollEl.scrollTop >= end - 1 ? 100 : (scrollEl.scrollTop / end) * 100;
    return { index, offset: Math.round(offset * 1e6) / 1e6, percentage };
  }

  /** Keep the same anchor when restoring, resizing or loading EPUB illustrations. */
  function restorePosition() {
    const block = anchor && blockEls[anchor.index];
    if (!scrollEl || !block || !anchor) return;
    restoring = true;
    cancelAnimationFrame(progressFrame);
    progressFrame = 0;
    cancelAnimationFrame(restoreFrame);
    const rect = block.getBoundingClientRect();
    const top = scrollEl.getBoundingClientRect().top + parseFloat(getComputedStyle(scrollEl).paddingTop);
    scrollEl.scrollTo({
      top: scrollEl.scrollTop + rect.top - top + rect.height * anchor.offset,
      behavior: 'instant'
    });
    restoreFrame = requestAnimationFrame(() => {
      restoring = false;
      reportProgress();
    });
  }

  /** Report at most one position per frame; persistence belongs to the caller. */
  function reportProgress() {
    if (restoring || progressFrame) return;
    progressFrame = requestAnimationFrame(() => {
      progressFrame = 0;
      const position = getPosition();
      if (!position) return;
      anchor = position;
      progress?.(position);
    });
  }

  $effect(() => {
    if (!contentEl || !scrollEl) return;
    const observer = new ResizeObserver(restorePosition);
    observer.observe(contentEl);
    observer.observe(scrollEl);
    return () => observer.disconnect();
  });

  /**
   * Select a chapter and notify the parent page.
   *
   * @param chapter - Chapter to select.
   */
  function selectChapter(chapter: Chapter) {
    chapterId = chapter.id ?? null;
    chapterChange?.(chapter);
  }

  /**
   * Toggle the persisted chapter list display order.
   */
  function toggleSort() {
    if (settings.current !== null) {
      settings.current.sortDesc = !(settings.current.sortDesc ?? false);
    }
  }

  /**
   * Adjust a numeric reader setting within its configured range.
   *
   * @param key - Setting key to adjust.
   * @param delta - Amount to add to the current value.
   */
  function clamp(key: keyof typeof SLIDER_CONFIGS, delta: number) {
    if (settings.current === null) {
      return;
    }
    const { min, max, step } = SLIDER_CONFIGS[key];
    const value = settings.current[key] + delta;
    settings.current[key] = Math.max(min, Math.min(max, Math.round(value / step) * step));
  }

  // auto-hide timer for controls
  let hideTimer: ReturnType<typeof setTimeout>;

  /**
   * Show transient controls and restart the auto-hide timer.
   */
  function showControls() {
    controlsVisible = true;
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => (controlsVisible = false), CONTROLS_HIDE_DELAY);
  }

  onMount(() => {
    freeze.current = true;
    showControls();
    return () => {
      mountId++;
      cancelAnimationFrame(progressFrame);
      cancelAnimationFrame(restoreFrame);
      freeze.current = false;
      clearTimeout(hideTimer);
    };
  });
</script>

<svelte:window onmousemove={showControls} />

<ReaderFrame
  label={$_('media.text_viewer')}
  theme="light"
  {colors}
  title={currentTitle}
  {chapters}
  {chapterId}
  {sortDesc}
  {controlsVisible}
  bind:chaptersOpen
  bind:settingsOpen
  onback={() => (back ?? historyBack)()}
  onselect={selectChapter}
  onsort={toggleSort}
  onchaptersopen={() => clearTimeout(hideTimer)}
>
  <!-- reading area -->
  {#if settings.current !== null}
    <article
      bind:this={scrollEl}
      class="min-w-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-none transition-colors duration-300 [overflow-anchor:none]"
      style:padding="2.5rem {settings.current.paddingX}rem"
      onscroll={reportProgress}
    >
      {#key mountId}
        {#if paragraphs.length || blocks.length}
          <div
            bind:this={contentEl}
            class="mx-auto max-w-3xl min-w-0 wrap-break-word [word-break:normal] transition-colors duration-300"
            style:font-family={FONTS[settings.current.font]}
            style:font-size="{settings.current.fontSize}px"
            style:line-height={settings.current.lineHeight}
            style:color={colors.text}
          >
            {#if blocks.length}
              {#each blocks as block, index (block.id)}
                {#if block.type === 'paragraph'}
                  <p
                    bind:this={blockEls[index]}
                    class="whitespace-pre-line"
                    style:margin-bottom="{settings.current.paraSpacing}em"
                  >
                    {@render textRuns(block.runs)}
                  </p>
                {:else if block.type === 'heading'}
                  <svelte:element
                    this={`h${block.level ?? 2}`}
                    bind:this={blockEls[index]}
                    class="font-bold whitespace-pre-line"
                    style:font-size={block.level === 1 ? '1.5em' : block.level === 2 ? '1.25em' : '1.125em'}
                    style:margin-bottom="{settings.current.paraSpacing}em"
                  >
                    {@render textRuns(block.runs)}
                  </svelte:element>
                {:else if block.type === 'quote'}
                  <blockquote
                    bind:this={blockEls[index]}
                    class="border-s-2 border-current/30 ps-4 whitespace-pre-line"
                    style:margin-bottom="{settings.current.paraSpacing}em"
                  >
                    {@render textRuns(block.runs)}
                  </blockquote>
                {:else if block.type === 'list'}
                  <svelte:element
                    this={block.ordered ? 'ol' : 'ul'}
                    bind:this={blockEls[index]}
                    start={block.ordered ? (block.start ?? 1) : undefined}
                    class="space-y-1 ps-8 {block.ordered ? 'list-decimal' : 'list-disc'}"
                    style:margin-bottom="{settings.current.paraSpacing}em"
                  >
                    {#each block.items as runs, i (i)}
                      <li class="whitespace-pre-line">{@render textRuns(runs)}</li>
                    {/each}
                  </svelte:element>
                {:else if block.type === 'image'}
                  <figure bind:this={blockEls[index]} style:margin-bottom="{settings.current.paraSpacing}em">
                    {#if !block.url || failedImages[block.id]}
                      <div
                        role="status"
                        class="flex min-h-32 flex-col items-center justify-center gap-2 rounded-field border border-current/20 p-4 text-center text-sm"
                      >
                        {#if block.alt}
                          <p>{block.alt}</p>
                        {/if}
                        <p>{$_(block.url ? 'media.text.image_load_failed' : 'media.text.image_unavailable')}</p>
                        {#if block.url}
                          <button
                            class="btn border-0 btn-ghost shadow-none btn-sm"
                            style:color={colors.text}
                            onclick={() => delete failedImages[block.id]}
                          >
                            {$_('action.retry')}
                          </button>
                        {/if}
                      </div>
                    {:else}
                      <img
                        src={block.url}
                        alt={block.alt}
                        class="mx-auto h-auto max-w-full"
                        loading="lazy"
                        decoding="async"
                        onerror={(event) => {
                          if (!event.currentTarget.isConnected) return;
                          failedImages[block.id] = true;
                          imageError?.();
                        }}
                      />
                    {/if}
                  </figure>
                {/if}
              {/each}
            {:else}
              {#each paragraphs as para, i (i)}
                <p
                  bind:this={blockEls[i]}
                  class="indent-2 whitespace-pre-line"
                  style:margin-bottom="{settings.current.paraSpacing}em"
                >
                  {#if para}
                    {para}
                  {:else}
                    &nbsp;
                  {/if}
                </p>
              {/each}
            {/if}
          </div>
        {/if}
      {/key}
    </article>
  {/if}
  {#snippet settingsPanel()}
    {#if settings.current !== null}
      <div>
        <span class="mb-1.5 block text-sm font-semibold opacity-60">{$_('media.text.theme')}</span>
        <div class="grid grid-cols-4 gap-2">
          {#each Object.entries(THEMES) as [key, t] (key)}
            <label
              class="flex cursor-pointer flex-col items-center gap-1.5 rounded-field py-2 text-xs transition-all
              {settings.current.theme === key ? 'ring-2 ring-primary' : 'opacity-60 hover:opacity-100'}"
            >
              <input type="radio" class="hidden" value={key} bind:group={settings.current.theme} />
              <span
                class="size-5 rounded-full border shadow-sm"
                style:background-color={t.bg}
                style:border-color="{t.muted}50 !important"
              ></span>
              <span>{$_(`media.text.theme_options.${key}`)}</span>
            </label>
          {/each}
        </div>
      </div>
      <div>
        <span class="mb-1.5 block text-sm font-semibold opacity-60">{$_('media.text.font')}</span>
        <div class="grid grid-cols-3 gap-2">
          {#each Object.entries(FONTS) as [key] (key)}
            <label
              class="cursor-pointer rounded-field py-2 text-center text-xs font-medium transition-opacity
              {settings.current.font === key ? 'bg-primary/15 outline' : 'opacity-50 hover:opacity-80'}"
            >
              <input type="radio" class="hidden" value={key} bind:group={settings.current.font} />
              {$_(`media.text.font_options.${key}`)}
            </label>
          {/each}
        </div>
      </div>
      {@render slider('fontSize')}
      {@render slider('lineHeight')}
      {@render slider('paraSpacing')}
      {@render slider('paddingX')}
    {/if}
  {/snippet}
</ReaderFrame>

{#snippet textRuns(runs: ContentRun[])}
  {#each runs as run, i (i)}
    {#if run.marks.includes('strong') && run.marks.includes('em')}
      <strong><em>{run.text}</em></strong>
    {:else if run.marks.includes('strong')}
      <strong>{run.text}</strong>
    {:else if run.marks.includes('em')}
      <em>{run.text}</em>
    {:else}
      {run.text}
    {/if}
  {/each}
{/snippet}

{#snippet slider(key: keyof typeof SLIDER_CONFIGS)}
  {@const { min, max, step, unit } = SLIDER_CONFIGS[key]}
  <div>
    <span class="mb-1.5 flex items-center justify-between text-sm font-semibold opacity-60">
      <span>{$_(SLIDER_CONFIGS[key].i18n)}</span>
      <span class="tabular-nums">{settings.current?.[key]}{unit}</span>
    </span>
    <div class="flex items-center gap-2">
      <button class="btn border! font-mono text-sm opacity-50 shadow-none btn-xs" onclick={() => clamp(key, -step)}>
        -
      </button>
      {#if settings.current !== null}
        <input type="range" class="range flex-1 range-xs" {min} {max} {step} bind:value={settings.current[key]} />
      {/if}
      <button class="btn border! font-mono text-sm opacity-50 shadow-none btn-xs" onclick={() => clamp(key, step)}>
        +
      </button>
    </div>
  </div>
{/snippet}
