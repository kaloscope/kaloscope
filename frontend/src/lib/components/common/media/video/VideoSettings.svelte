<script lang="ts" module>
  import { persisted } from '$lib/stores.svelte';
  import type { Danmaku, DanmakuAnime, Definition, MediaProbe, Resp, Subtitle } from '$lib/types';
  import { isWhite } from '$lib/utils/color';
  import { settingsWithDefaults } from '$lib/utils/preferences';
  import { escapeHTML } from '$lib/utils/text';
  import type { IconifyIcon } from 'iconify-icon';
  import { v4 as uuidv4 } from 'uuid';
  import type Player from 'xgplayer';
  import type { IUrl } from 'xgplayer/es/defaultConfig';
  import type DanmakuPlugin from 'xgplayer/es/plugins/danmu';
  import type PlaybackRatePlugin from 'xgplayer/es/plugins/playbackRate';
  import type RotatePlugin from 'xgplayer/es/plugins/rotate';
  import type StartPlugin from 'xgplayer/es/plugins/start';
  import type TextTrackPlugin from './plugins/texttrack';

  // video settings and types
  type LandscapeMode = 'rotate' | 'web_api';
  type PlaybackMode = 'direct' | 'transcode';
  type VideoSettings = {
    landscapeMode: LandscapeMode;
    playbackMode: PlaybackMode;
    pressRate?: number;
  };

  const DEFAULT_PRESS_RATE = 2;
  const PRESS_RATE_OPTIONS = Array.from({ length: 14 }, (_, index) => {
    const rate = 1.5 + index * 0.5;
    return { value: rate, label: `${rate.toFixed(1)}x` };
  });

  const video = persisted(
    'video',
    settingsWithDefaults<VideoSettings>(
      { landscapeMode: 'rotate', playbackMode: 'direct', pressRate: DEFAULT_PRESS_RATE },
      {
        landscapeMode: ['rotate', 'web_api'],
        playbackMode: ['direct', 'transcode'],
        pressRate: PRESS_RATE_OPTIONS.map((option) => option.value)
      }
    )
  );

  // subtitle settings and types
  type SubtitleDisplayMode = 'stroke' | 'bg';
  type SubtitleSettings = {
    autoShow: boolean;
    languagePreference: string;
    displayMode: SubtitleDisplayMode;
    timeOffset: number;
    fontScale: number;
    verticalPosition: number;
  };

  const subtitle = persisted(
    'subtitle',
    settingsWithDefaults<SubtitleSettings>(
      {
        autoShow: false,
        languagePreference: '',
        displayMode: 'stroke',
        timeOffset: 0,
        fontScale: 100,
        verticalPosition: 2
      },
      { displayMode: ['stroke', 'bg'] }
    )
  );

  type TrackWrapper = {
    id?: string | number | null;
    _language?: string | number | null;
    label?: string | null;
    url?: string | null;
    isDefault?: boolean;
  };

  // overlay comment settings and types
  type DanmakuMode = 'scroll' | 'top' | 'bottom' | 'color';
  type DanmakuSettings = {
    enabled: boolean;
    blocks: DanmakuMode[];
    area: number;
    opacity: number;
    fontSize: number;
    speed: number;
    merge?: boolean;
    blockPattern?: string;
  };

  const DANMAKU_MERGE_WINDOW = 10_000;
  const DANMAKU_MERGE_MIN_COUNT = 2;
  const DANMAKU_BLOCK_PATTERN_PRESET = '^\\d+$|^\\p{P}+$';

  const danmaku = persisted(
    'danmaku',
    settingsWithDefaults<DanmakuSettings>(
      { enabled: true, blocks: [], area: 75, opacity: 50, fontSize: 20, speed: 50, merge: false, blockPattern: '' },
      { blocks: ['scroll', 'top', 'bottom', 'color'] }
    )
  );

  type DanmakuMeta = DanmakuAnime & {
    episode_id: string;
    episode_title: string | null;
  };

  type DanmakuWrapper = {
    metadata: DanmakuMeta | null;
    comments: Danmaku[];
  };

  /**
   * Find the first subtitle track matching the language preference.
   *
   * @param tracks - Formatted subtitle tracks.
   * @param languagePreference - Regular expression used to match tracks.
   * @returns The preferred subtitle track, or the first track when no match is found.
   */
  export function findPreferredTrack<T extends TrackWrapper>(tracks: T[], languagePreference: string) {
    if (tracks.length === 0) {
      return null;
    }
    const pattern = languagePreference.trim();
    if (!pattern) {
      return tracks[0];
    }
    try {
      const regex = new RegExp(pattern, 'i');
      return (
        tracks.find((track) => {
          const t = [track.label, track._language].filter(Boolean).join('\n');
          return regex.test(t);
        }) ?? tracks[0]
      );
    } catch {
      return tracks[0];
    }
  }

  /**
   * Format subtitle track metadata for the TextTrack plugin.
   *
   * @param subtitles - List of subtitle tracks.
   * @param settings - Persisted subtitle settings.
   * @returns The formatted subtitles.
   */
  export function formatSubtitles(subtitles: Subtitle[] | null | undefined, settings?: SubtitleSettings | null) {
    if (!subtitles || subtitles.length === 0) {
      return [];
    }

    // format subtitle tracks
    const tracks = subtitles
      .filter((subtitle) => !!subtitle.url)
      .map((subtitle) => {
        return {
          id: subtitle.id,
          // keep backend language in `_language` for app-side preference matching, but do not pass it to xgplayer:
          // xgplayer treats tracks with the same language as the same subtitle and may switch to the wrong track
          // when multiple subtitles share a language marker
          _language: subtitle.language,
          // language: subtitle.language,
          label: subtitle.label,
          // xgplayer inserts `text` (defaulting to `label`) as HTML, and embedded track titles come from media files
          text: escapeHTML(subtitle.label),
          url: subtitle.url as string,
          isDefault: false
        };
      });

    // find the preferred track
    const preferredTrack = findPreferredTrack(tracks, settings?.autoShow ? settings.languagePreference : '');
    return tracks.map((track) => ({
      ...track,
      isDefault: track.id === preferredTrack?.id
    }));
  }

  /**
   * Format overlay comments to the format required by the player.
   *
   * @param danmakus - Video comments to format.
   * @param container - Overlay comment container element.
   * @param direction - Overlay comment direction.
   * @param settings - Persisted filtering settings.
   * @returns The formatted overlay comments.
   */
  export function formatDanmakus(
    danmakus: Danmaku[] | null | undefined,
    container?: HTMLDivElement,
    direction?: 'r2l' | 'b2t',
    settings: DanmakuSettings | null = danmaku.current
  ) {
    if (!danmakus || danmakus.length === 0) {
      return [];
    }

    // calculate dynamic duration based on container size
    let defaultDuration = 5000;
    if (container) {
      const size = direction === 'b2t' ? container.offsetHeight : container.offsetWidth;
      const duration = Math.round((size / 200) * 1000);
      // clamp between 5s and 10s
      defaultDuration = Math.max(5000, Math.min(10000, duration));
    }

    let blockPattern: RegExp | null = null;
    const pattern = settings?.blockPattern;
    if (pattern) {
      try {
        blockPattern = new RegExp(pattern, 'iu');
      } catch {
        // ignore invalid expressions while the user is editing the setting
      }
    }

    let comments = danmakus.filter((danmaku) => danmaku.text && !blockPattern?.test(danmaku.text));
    if (settings?.merge) {
      type DanmakuGroup = { comment: Danmaku; count: number; start: number };
      // eslint-disable-next-line svelte/prefer-svelte-reactivity
      const latestGroups = new Map<string, DanmakuGroup>();
      const mergedGroups: DanmakuGroup[] = [];
      comments.sort((a, b) => (a.start ?? 0) - (b.start ?? 0));
      for (const comment of comments) {
        const start = comment.start ?? 0;
        const group = latestGroups.get(comment.text);
        if (group && start - group.start <= DANMAKU_MERGE_WINDOW) {
          group.count += 1;
        } else {
          const nextGroup = { comment, count: 1, start };
          latestGroups.set(comment.text, nextGroup);
          mergedGroups.push(nextGroup);
        }
      }

      comments = mergedGroups.map(({ comment, count }) => ({
        ...comment,
        text: count >= DANMAKU_MERGE_MIN_COUNT ? `${comment.text} X${count}` : comment.text
      }));
    }

    // https://github.com/bytedance/danmu.js
    return comments.map(({ id, text, start, duration, mode, color }) => {
      return {
        id: id || uuidv4(), // unique id
        txt: text, // comment text
        start: start || 0, // start time in milliseconds
        duration: duration || defaultDuration, // duration in milliseconds
        mode: mode || 'scroll', // display mode: 'scroll', 'top', 'bottom'
        color: !!color && !isWhite(color), // mark the overlay comment as colored
        style: {
          color: color || '#fff' // comment color
        }
      };
    });
  }
</script>

<script lang="ts">
  import { tooltip } from '$lib/actions';
  import { api } from '$lib/api';
  import { alert, Button, confirm, Modal, Overlay, Range, Select } from '$lib/components';
  import { EMPTY_SIGN, MEDIA_STREAM_PREFIX } from '$lib/constants';
  import { createLoading } from '$lib/helpers';
  import { _ } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import { sniffer } from '$lib/utils/browser';
  import { extractStreamPath, isTranscodedStream } from '$lib/utils/media';
  import { tick } from 'svelte';
  import { fade } from 'svelte/transition';
  import { Events } from 'xgplayer';
  import HLS from 'xgplayer-hls';
  import { videoPlugins } from './plugins/preset';

  let { player, danmakuServer }: { player: Player | null; danmakuServer: string | null } = $props();
  // whether the current video is a local media file
  let localMedia: boolean = $derived.by(() => {
    const url = player?.config.url;
    return typeof url === 'string' && url.startsWith(MEDIA_STREAM_PREFIX);
  });

  // the plugins used in the settings
  let startPlugin: StartPlugin | null = $derived.by(() => player?.getPlugin('start'));
  let rotatePlugin: RotatePlugin | null = $derived.by(() => player?.getPlugin('rotate'));
  let danmakuPlugin: DanmakuPlugin | null = $derived.by(() => player?.getPlugin('danmu'));
  let textTrackPlugin: TextTrackPlugin | null = $derived.by(() => player?.getPlugin('texttrack'));
  let playbackRatePlugin: PlaybackRatePlugin | null = $derived.by(() => player?.getPlugin('playbackRate'));

  // the settings states
  let playbackRates: Record<string, number> = $state({});
  let playbackRate: number = $state(1);
  let rotateDegrees: number[] = $state([0, 90, 180, 270]);
  let rotateDegree: number = $state(0);
  let definitions: Definition[] = $state([]);
  let definition: string = $state('');

  // the modal dialog instance
  let modal: Modal;
  // the current active tab in the settings modal
  let tabId: string = $state('video');
  // whether the player is in rotate fullscreen mode
  let rotateFullscreen: boolean = $state(false);
  // identifies the latest playback switch so stale media events cannot clear its loading UI
  let playbackSwitchId = 0;

  // the overlay comment metadata matched with the current video
  let danmakuMeta: DanmakuMeta | null = $state(null);
  // whether local overlay comment cache exists for the current video
  let danmakuCache: boolean = $state(false);
  // the raw overlay comments for applying settings
  let rawDanmakus: Danmaku[] = [];

  // the manual overlay comment search states
  let mediaPath: string = $state('');
  let animeTitle: string = $derived.by(() => danmakuMeta?.anime_title ?? '');
  let results: DanmakuMeta[] = $state([]);
  let index: number = $state(-1);
  const searching = createLoading();
  const confirming = createLoading();
  const busy = $derived($searching !== null || $confirming !== null);

  /**
   * Show the settings modal.
   */
  export const showModal = () => modal.show();

  /**
   * Get current landscape mode setting.
   */
  export const landscapeMode = () => video.current?.landscapeMode;

  /**
   * Probe playback metadata for a local media stream.
   *
   * @param url - Media stream URL.
   * @returns The duration and progress markers used by the player.
   */
  export async function probeMedia(url: IUrl) {
    let metadata: MediaProbe | undefined;
    if (typeof url === 'string' && url.startsWith(MEDIA_STREAM_PREFIX)) {
      try {
        const path = extractStreamPath(url);
        const resp = await api.get('media/probe', { searchParams: { path } }).json<Resp<MediaProbe>>();
        metadata = resp.data;
      } catch {
        // continue playback if the probe failed
      }
    }

    return {
      duration: isTranscodedStream(url) ? metadata?.duration : undefined,
      progressDot: (metadata?.chapters ?? []).map((chapter) => ({
        id: chapter.id,
        text: chapter.title,
        time: chapter.start,
        duration: 0
      }))
    };
  }

  /**
   * Probe the full duration required by server-transcoded HLS playback.
   *
   * @param url - Media stream URL.
   * @returns The duration of the media stream in seconds.
   */
  async function probeDuration(url: IUrl): Promise<number | undefined> {
    if (!isTranscodedStream(url)) {
      return;
    }
    return (await probeMedia(url)).duration;
  }

  /**
   * Toggle the rotation direction of the modal.
   */
  export function toggleDirection() {
    const portrait = screen.orientation.type.includes('portrait');
    if (player) {
      rotateFullscreen = portrait && player.isRotateFullscreen;
    }
    // toggle the scroll direction of the overlay comments
    tick().then(() => {
      const danmujs = danmakuPlugin?.danmujs;
      if (danmujs) {
        const direction = portrait && rotateFullscreen ? 'b2t' : 'r2l';
        danmujs.stop();
        danmujs.setDirection(direction);
        danmujs.start();
        player?.paused && danmujs.pause();
      }
    });
  }

  /**
   * Initialize the settings.
   */
  export function init() {
    // playback mode
    if (localMedia && video.current !== null) {
      const url = player?.config.url;
      video.current.playbackMode = isTranscodedStream(url) ? 'transcode' : 'direct';
    }
    // playback rate
    changePressRate();
    if (playbackRatePlugin !== null) {
      for (const rate of [...playbackRatePlugin.config.list].reverse()) {
        playbackRates[rate.text] = rate.rate;
      }
      playbackRate = playbackRatePlugin.curValue;
      playbackRatePlugin.on(Events.RATE_CHANGE, () => {
        if (player?.playbackRate && playbackRate !== player.playbackRate) {
          playbackRate = player.playbackRate;
        }
      });
    }
    // definition
    updateDefinitions();
    // subtitle
    applySubtitleSettings();
    loadLocalSubtitles();
    // overlay comment
    if (danmaku.current !== null && danmakuPlugin !== null) {
      danmakuPlugin.setArea({ start: 0, end: danmaku.current.area / 100 || 0.1 });
      danmakuPlugin.setOpacity(danmaku.current.opacity / 100);
      danmakuPlugin.setFontSize(danmaku.current.fontSize, null);
      danmakuPlugin.danmujs?.setPlayRate('scroll', 1 + (danmaku.current.speed - 50) / 100);
      for (const mode of danmaku.current.blocks) {
        danmakuPlugin.hideMode(mode);
      }
      if (!danmaku.current.enabled) {
        danmakuPlugin.stop();
      }
    }
    loadLocalDanmakus();
  }

  /**
   * Refresh the definition options for the current video.
   */
  export function updateDefinitions() {
    definitions = ((player?.config.definitions as { list?: Definition[] } | undefined)?.list ?? []).filter(
      (d) => d.url && d.definition
    );
    definition = definitions.length > 0 && typeof player?.config.url === 'string' ? player.config.url : '';
  }

  /**
   * Change the playback mode of the video.
   *
   * @param mode - New playback mode.
   */
  export function changePlaybackMode(mode: PlaybackMode) {
    if (!player || !localMedia) {
      return;
    }
    const url = player.config.url as string;
    const isTranscoded = isTranscodedStream(url);
    if ((mode === 'transcode' && isTranscoded) || (mode === 'direct' && !isTranscoded)) {
      return;
    }
    // persist the new mode
    if (video.current !== null) {
      video.current.playbackMode = mode;
    }
    // switch the URL and restore the direct playback pipeline only when leaving a transcoded stream
    const newUrl = mode === 'transcode' ? url + '&transcode=true' : url.replace('&transcode=true', '');
    changePlaybackSource(newUrl, { restoreDirect: mode === 'direct' && isTranscoded });
  }

  /**
   * Apply the active playback mode to a chapter stream URL.
   *
   * @param url - Original chapter stream URL.
   * @returns The resolved chapter stream URL.
   */
  export function resolveChapterUrl(url: string): string {
    if (!url.startsWith(MEDIA_STREAM_PREFIX)) {
      return url;
    }
    if (video.current?.playbackMode === 'transcode') {
      return isTranscodedStream(url) ? url : `${url}&transcode=true`;
    }
    return url.replace('&transcode=true', '');
  }

  /**
   * Ensure transcoded HLS playback has the correct media plugin.
   *
   * xgplayer chooses media plugins when the player is created. Local files are
   * initially mounted as `/media/stream`, so switching to `&transcode=true`
   * needs to install HLS before restarting the playback pipeline.
   */
  function prepareTranscodePlayback() {
    if (!player || sniffer.isIos() || player.getPlugin('hls') || !HLS.isSupported()) {
      return;
    }
    for (const pluginName of ['flv', 'mp4', 'ShakaPlugin']) {
      player.unRegisterPlugin(pluginName, true);
    }
    player.registerPlugin(HLS);
  }

  /**
   * Restore the media pipeline that was replaced by server-side HLS transcoding.
   *
   * @param url - New video URL.
   */
  function prepareDirectPlayback(url: IUrl): boolean {
    if (!player || !player.getPlugin('hls')) {
      return false;
    }
    player.unRegisterPlugin('hls', true);
    // xgplayer-hls installs instance-level URL accessors and disables native
    // source handling; its destroy hook does not restore them
    Reflect.deleteProperty(player, 'switchURL');
    Reflect.deleteProperty(player, 'url');
    player.handleSource = true;
    for (const plugin of videoPlugins(player.config.videoType, url)) {
      player.registerPlugin(plugin);
    }
    return true;
  }

  /**
   * Show loading while a transcoded stream is being prepared and switched.
   */
  export function showSwitchLoading() {
    if (!player) {
      return;
    }
    const switchId = ++playbackSwitchId;
    player.addClass('xgplayer-switch-loading');

    // clear the loading indicator only for the current playback switch
    const remove = () => {
      if (switchId !== playbackSwitchId) {
        return;
      }
      player?.removeClass('xgplayer-switch-loading');
    };
    player.once(Events.ERROR, remove);
    player.once(Events.PLAYING, remove);
    player.once(Events.AUTOPLAY_PREVENTED, remove);
  }

  /**
   * Change the video playback source.
   *
   * @param url - New video URL.
   * @param options - Controls how the player switches sources.
   */
  export async function changePlaybackSource(url: IUrl, { restoreDirect = false }: { restoreDirect?: boolean } = {}) {
    if (!player) {
      return;
    }

    // handle transcoded HLS streams
    if (isTranscodedStream(url) && typeof url === 'string') {
      prepareTranscodePlayback();
      // start the new playback pipeline immediately
      player.playNext({ url });
      showSwitchLoading();
      definition = url;

      // probe the duration of the stream in parallel
      const duration = await probeDuration(url);
      if (player?.config.url === url && duration !== undefined) {
        player.setConfig({ customDuration: duration });
      }
      return;
    }

    const duration = await probeDuration(url);

    // handle restore direct playback pipeline
    const restoredToDirect = restoreDirect && prepareDirectPlayback(url);
    if (restoredToDirect) {
      player.playNext({ url, customDuration: duration });
      if (typeof url === 'string') {
        definition = url;
      }
      return;
    }

    // handle DASH streams
    if (player.config.videoType === 'dash' && typeof url === 'string') {
      // use playNext because switchURL can leave the Shaka pipeline stuck after manifest changes
      player.playNext({ url, customDuration: duration });
      definition = url;
      return;
    }

    // handle other streams
    player.setConfig({ url, customDuration: duration });
    const seamless = typeof MediaSource !== 'undefined' && typeof MediaSource.isTypeSupported === 'function';
    if (seamless) {
      // use seamless switching if supported
      player.switchURL(url, { seamless });
    } else {
      const isPlaying = player.isPlaying;
      startPlugin && (startPlugin.config.disableAnimate = true);
      player.switchURL(url)?.then(() => {
        startPlugin && (startPlugin.config.disableAnimate = false);
        // start the player if it was not playing before
        !isPlaying && player?.play();
      });
    }

    // update definition
    if (typeof url === 'string') {
      if (definition !== url) {
        definition = url;
      } else {
        // definition is changed by the select component
        player.emit('url_change', url);
      }
    }
  }

  /**
   * Change the playback rate of the video.
   *
   * @param rate - New playback rate.
   */
  function changePlaybackRate(rate: number) {
    if (!player) {
      return;
    }
    player.playbackRate = rate;
    playbackRate = rate;
  }

  /**
   * Change the press rate used by keyboard and mobile press gestures.
   */
  function changePressRate() {
    const rate = video.current?.pressRate ?? DEFAULT_PRESS_RATE;
    if (video.current !== null) {
      video.current.pressRate = rate;
    }
    const keyboardPlugin = player?.getPlugin('keyboard');
    if (keyboardPlugin) {
      keyboardPlugin.config.playbackRate = rate;
    }
    const mobilePlugin = player?.getPlugin('mobile');
    if (mobilePlugin) {
      mobilePlugin.config.pressRate = rate;
    }
    const rateElement = player?.root?.querySelector<HTMLElement>('xg-trigger.trigger .xg-playbackrate i');
    if (rateElement) {
      rateElement.textContent = `${rate}X`;
    }
  }

  /**
   * Change the rotation degree of the video.
   *
   * @param degree - New rotation degree.
   */
  function changeRotateDegree(degree: number) {
    if (!rotatePlugin) {
      return;
    }
    rotatePlugin.rotate(true, true, (degree - rotateDegree) / 90);
    rotateDegree = degree;
  }

  /**
   * Apply persisted subtitle settings to the text track plugin.
   *
   * @param autoSelect - Whether to select the preferred subtitle track.
   */
  function applySubtitleSettings(autoSelect: boolean = false) {
    if (subtitle.current === null || textTrackPlugin === null) {
      return;
    }
    textTrackPlugin.applySubtitleSettings(subtitle.current);
    if (!autoSelect || !subtitle.current.autoShow) {
      return;
    }

    // switch to the preferred subtitle track
    const tracks = (textTrackPlugin.config.list ?? []) as TrackWrapper[];
    const preferredTrack = findPreferredTrack(tracks, subtitle.current.languagePreference);
    if (!preferredTrack) {
      return;
    }
    textTrackPlugin.switchSubTitle({ id: preferredTrack.id ?? undefined });
  }

  /**
   * Load subtitle data for the current local video.
   */
  export function loadLocalSubtitles() {
    if (!localMedia || textTrackPlugin === null) {
      return;
    }
    // clear existing subtitles before loading new tracks
    textTrackPlugin.updateSubtitles([], true);
    const url = player?.config.url as string;
    const path = extractStreamPath(url);
    api
      .post('subtitle/tracks', { json: { path } })
      .json<Resp<Subtitle[]>>()
      .then(({ data }) => {
        updateSubtitles(data);
      });
  }

  /**
   * Update subtitles for the current video.
   *
   * @param data - Subtitle tracks.
   */
  function updateSubtitles(data: Subtitle[]) {
    if (textTrackPlugin === null) {
      return;
    }
    const subtitles = formatSubtitles(data, subtitle.current);
    textTrackPlugin.updateSubtitles(subtitles, true);
    applySubtitleSettings(true);
  }

  /**
   * Load overlay comment data for the current video.
   */
  export function loadLocalDanmakus() {
    if (!localMedia || danmakuPlugin === null) {
      return;
    }
    // clear the existing overlay comments before loading new ones
    danmakuPlugin.clear();
    rawDanmakus = [];
    danmakuMeta = null;
    danmakuCache = false;
    // fetch the overlay comments matched with the current video
    const url = player?.config.url as string;
    const path = extractStreamPath(url);
    mediaPath = path;
    api
      .post('danmaku/match', { json: { path } })
      .json<Resp<DanmakuWrapper>>()
      .then(({ data }) => {
        updateDanmakus(data);
      });
  }

  /**
   * Delete the locally cached overlay comments for the current video.
   */
  function deleteLocalDanmakus() {
    if (!localMedia || !danmakuCache) {
      return;
    }
    const url = player?.config.url as string;
    const path = extractStreamPath(url);
    confirm({
      icon: icons.delete,
      title: `${$_('action.delete', $_('media.danmaku.cache'))}`,
      onconfirm: () => {
        api.post('danmaku/delete', { json: { path } }).then(() => {
          danmakuCache = false;
        });
      }
    });
  }

  /**
   * Search for episodes matching the given title.
   */
  function searchEpisodes() {
    if (!localMedia || busy || !animeTitle.trim()) {
      return;
    }
    if (!danmakuServer) {
      alert({ level: 'warning', message: 'danmaku_server_required' });
      return;
    }
    searching.start();
    results = [];
    index = -1;
    const url = player?.config.url as string;
    const path = extractStreamPath(url);
    api
      .post('danmaku/search', {
        json: { path, title: animeTitle.trim() }
      })
      .json<Resp<DanmakuMeta[]>>()
      .then(({ data }) => {
        results = data;
      })
      .finally(() => {
        searching.end();
      });
  }

  /**
   * Confirm the selected episode match result.
   */
  function confirmEpisode() {
    if (!localMedia || danmakuPlugin === null || busy || index < 0) {
      return;
    }
    const result = results[index];
    if (!result) {
      return;
    }
    confirming.start();
    const url = player?.config.url as string;
    const path = extractStreamPath(url);
    api
      .post('danmaku/confirm', {
        json: { path, metadata: result }
      })
      .json<Resp<DanmakuWrapper>>()
      .then(({ data }) => {
        updateDanmakus(data);
        index = -1;
      })
      .finally(() => {
        confirming.end();
      });
  }

  /**
   * Store the raw overlay comments for applying settings.
   *
   * @param comments - Raw video comments.
   */
  export function setDanmakus(comments?: Danmaku[] | null) {
    rawDanmakus = comments ?? [];
  }

  /**
   * Update overlay comments for the current video.
   *
   * @param data - Overlay comment data wrapper.
   */
  function updateDanmakus(data: DanmakuWrapper) {
    if (danmakuPlugin === null) {
      return;
    }
    danmakuMeta = data.metadata;
    setDanmakus(data.comments);
    if (rawDanmakus.length > 0) {
      danmakuCache = true;
      applyDanmakuSettings();
    } else {
      danmakuCache = false;
    }
  }

  /**
   * Reapply the overlay comment settings to the current comments.
   *
   * @param settings - Settings to apply.
   */
  function applyDanmakuSettings(settings: DanmakuSettings | null = danmaku.current) {
    if (danmakuPlugin === null || rawDanmakus.length === 0) {
      return;
    }
    const danmujs = danmakuPlugin.danmujs;
    const comments = formatDanmakus(rawDanmakus, danmujs?.container, danmujs?.direction, settings);

    danmakuPlugin.clear();
    danmakuPlugin.updateComments(comments, true);

    // the font size needs to be reset after updating the comments;
    // the comment overlay may reset styles after an update
    if (settings !== null) {
      danmakuPlugin.setFontSize(settings.fontSize, null);
    }
  }
</script>

<Modal
  bind:this={modal}
  class="video-settings {rotateFullscreen ? 'inset-0 left-full h-dvw w-dvh origin-top-left rotate-90' : ''}"
  boxClass="bg-[hsla(0,0%,10%,0.9)] backdrop-blur-sm {rotateFullscreen ? '' : 'auto-margin-bottom'}"
  cornerClass="hidden"
>
  <div>
    <div class="video-settings-header">
      <div class="video-settings-tabs tabs-border tabs">
        {@render tabLabel('video', icons.videoFill, $_('media.video.settings'))}
        {#if localMedia}
          {@render tabLabel('subtitle', icons.subtitlesFilled, $_('media.xgplayer.texttrack'))}
        {/if}
        {@render tabLabel('danmaku', icons.danmakuFill, $_('media.danmaku.settings'))}
        {#if localMedia}
          {@render tabLabel('match', icons.slideSearchFilled, $_('media.danmaku.match'))}
        {/if}
      </div>

      <button
        type="button"
        class="video-settings-close"
        aria-label={$_('action.close')}
        onclick={(event) => modal.close(event)}
      >
        <iconify-icon icon={icons.dismiss} width="1rem"></iconify-icon>
      </button>
    </div>

    <!-- the video settings tab -->
    <div class="video-settings-content" hidden={tabId !== 'video'}>
      <div>
        {@render optionLabel($_('media.video.speed'))}
        <span
          class="join grid rounded-field"
          style="grid-template-columns: repeat({Object.keys(playbackRates).length}, minmax(0, 1fr));"
        >
          {#each Object.entries(playbackRates) as [text, rate] (rate)}
            <button
              class="btn join-item {playbackRate === rate ? 'btn-active' : 'hover:brightness-125'}"
              onclick={() => changePlaybackRate(rate)}
            >
              {text}
            </button>
          {/each}
        </span>
      </div>
      <div>
        {@render optionLabel($_('media.video.rotate'))}
        <span
          class="join grid rounded-field"
          style="grid-template-columns: repeat({rotateDegrees.length}, minmax(0, 1fr));"
        >
          {#each rotateDegrees as degree (degree)}
            <button
              class="btn join-item {rotateDegree === degree ? 'btn-active' : 'hover:brightness-125'}"
              onclick={() => changeRotateDegree(degree)}
            >
              {degree}°
            </button>
          {/each}
        </span>
      </div>
      <div>
        {@render optionLabel($_('media.video.definition'))}
        {#if definitions.length > 0}
          <Select
            native={!rotateFullscreen}
            options={definitions.map((d) => ({ value: d.url, label: String(d.definition) }))}
            bind:value={definition}
            onchange={() => changePlaybackSource(definition)}
            class="dropdown-top [&_p]:max-h-32!"
          />
        {:else}
          <Select translate options={[{ value: '', label: 'media.video.default' }]} disabled />
        {/if}
      </div>
      {#if video.current !== null}
        <div>
          {@render optionLabel($_('media.video.press_rate'))}
          <Select
            native={!rotateFullscreen}
            options={PRESS_RATE_OPTIONS}
            bind:value={video.current.pressRate}
            onchange={changePressRate}
            class="dropdown-top [&_p]:max-h-32!"
          />
        </div>
      {/if}
      {#if video.current !== null}
        <div>
          {@render optionLabel($_('media.video.landscape.title'), $_('media.video.landscape.tip'))}
          <Select
            translate
            native={!rotateFullscreen}
            options={[
              { value: 'rotate', label: 'media.video.landscape.rotate' },
              { value: 'web_api', label: 'media.video.landscape.web_api' }
            ]}
            bind:value={video.current.landscapeMode}
            class="dropdown-top [&_p]:max-h-32!"
          />
        </div>
        {#if localMedia}
          <div>
            {@render optionLabel($_('media.video.playback.title'), $_('media.video.playback.tip'))}
            <Select
              translate
              native={!rotateFullscreen}
              options={[
                { value: 'direct', label: 'media.video.playback.direct' },
                { value: 'transcode', label: 'media.video.playback.transcode' }
              ]}
              bind:value={video.current.playbackMode}
              onchange={() => changePlaybackMode(video.current!.playbackMode)}
              class="dropdown-top [&_p]:max-h-32!"
            />
          </div>
        {/if}
      {/if}
    </div>

    <!-- the subtitle settings tab -->
    {#if localMedia}
      <div class="video-settings-content" hidden={tabId !== 'subtitle'}>
        {#if subtitle.current !== null}
          <div>
            {@render optionLabel($_('media.subtitle.auto_show'))}
            <input
              type="checkbox"
              class="toggle"
              bind:checked={subtitle.current.autoShow}
              onchange={() => applySubtitleSettings(true)}
            />
          </div>
          <div>
            {@render optionLabel(
              $_('media.subtitle.language_preference'),
              $_('media.subtitle.language_preference_tip')
            )}
            <input
              class="subtitle-setting-field input"
              bind:value={subtitle.current.languagePreference}
              placeholder={$_('media.subtitle.language_preference_placeholder')}
              disabled={!subtitle.current.autoShow}
              onchange={() => applySubtitleSettings(true)}
            />
          </div>
          <div>
            {@render optionLabel($_('media.subtitle.display_mode'))}
            <Select
              translate
              native={!rotateFullscreen}
              options={[
                { value: 'stroke', label: 'media.subtitle.display_mode_options.stroke' },
                { value: 'bg', label: 'media.subtitle.display_mode_options.bg' }
              ]}
              bind:value={subtitle.current.displayMode}
              onchange={() => applySubtitleSettings()}
              class="dropdown-top [&_p]:max-h-32!"
            />
          </div>
          <div>
            {@render optionLabel($_('media.subtitle.time_offset'))}
            <label class="subtitle-setting-field subtitle-time-offset-field input">
              <input
                type="number"
                min="-3600"
                max="3600"
                step="0.1"
                bind:value={subtitle.current.timeOffset}
                onchange={() => {
                  if (subtitle.current !== null) {
                    const value = Number(subtitle.current.timeOffset);
                    const roundedValue = Math.round(value * 10) / 10;
                    subtitle.current.timeOffset = Number.isFinite(value)
                      ? Math.max(-3600, Math.min(3600, roundedValue))
                      : 0;
                    applySubtitleSettings();
                  }
                }}
              />
              <span class="subtitle-time-offset-unit">s</span>
            </label>
          </div>
          <div>
            {@render optionLabel($_('media.subtitle.font_scale'))}
            <Range
              bind:value={subtitle.current.fontScale}
              min={50}
              max={200}
              step={5}
              class="pt-2"
              textClass="text-white/80"
              sliderClass="range-primary"
              onchange={() => applySubtitleSettings()}
            />
          </div>
          <div>
            {@render optionLabel($_('media.subtitle.vertical_position'))}
            <Range
              bind:value={subtitle.current.verticalPosition}
              min={0}
              max={15}
              class="pt-2"
              textClass="text-white/80"
              sliderClass="range-primary"
              onchange={() => applySubtitleSettings()}
            />
          </div>
        {/if}
      </div>
    {/if}

    <!-- the overlay comment settings tab -->
    <div class="video-settings-content" hidden={tabId !== 'danmaku'}>
      {#if danmaku.current !== null && danmakuPlugin !== null}
        <div>
          {@render optionLabel($_('media.danmaku.toggle'))}
          <input
            type="checkbox"
            class="toggle"
            bind:checked={danmaku.current.enabled}
            onchange={() => {
              danmaku.current!.enabled ? danmakuPlugin.start() : danmakuPlugin.stop();
            }}
          />
        </div>
        <div>
          {@render optionLabel($_('media.danmaku.block'))}
          <div class="flex-center gap-6">
            {@render danmakuBlock('scroll', icons.mist)}
            {@render danmakuBlock('top', icons.alignBoxCenterTop)}
            {@render danmakuBlock('bottom', icons.alignBoxCenterBottom)}
            {@render danmakuBlock('color', icons.palette)}
          </div>
        </div>
        <div>
          {@render optionLabel($_('media.danmaku.area'))}
          <Range
            bind:value={danmaku.current.area}
            values={[10, 25, 50, 75, 100]}
            class="pt-2"
            textClass="text-white/80"
            sliderClass="range-primary"
            onchange={(value) => {
              danmakuPlugin.setArea({ start: 0, end: value / 100 });
            }}
          />
        </div>
        <div>
          {@render optionLabel($_('media.danmaku.opacity'))}
          <Range
            bind:value={danmaku.current.opacity}
            class="pt-2"
            textClass="text-white/80"
            sliderClass="range-primary"
            onchange={(value) => {
              danmakuPlugin.setOpacity(value / 100);
            }}
          />
        </div>
        <div>
          {@render optionLabel($_('media.danmaku.font_size'))}
          <Range
            bind:value={danmaku.current.fontSize}
            min={5}
            max={50}
            unit="px"
            class="pt-2"
            textClass="text-white/80"
            sliderClass="range-primary"
            onchange={(value) => {
              danmakuPlugin.setFontSize(value, null);
            }}
          />
        </div>
        <div>
          {@render optionLabel($_('media.danmaku.speed'))}
          <Range
            bind:value={danmaku.current.speed}
            values={[0.5, 0.75, '1.0', 1.25, 1.5]}
            unit="x"
            class="pt-2"
            textClass="text-white/80"
            sliderClass="range-primary"
            onchange={(value) => {
              danmakuPlugin.danmujs?.setPlayRate('scroll', value);
            }}
          />
        </div>
        <div>
          {@render optionLabel($_('media.danmaku.merge'), $_('media.danmaku.merge_tip'))}
          <input
            type="checkbox"
            class="toggle"
            bind:checked={danmaku.current.merge}
            onchange={(event) => applyDanmakuSettings({ ...danmaku.current!, merge: event.currentTarget.checked })}
          />
        </div>
        <div>
          {@render optionLabel($_('media.danmaku.block_pattern'), $_('media.danmaku.block_pattern_tip'))}
          <input
            class="input w-full max-w-xs"
            list="danmaku-block-pattern-presets"
            bind:value={danmaku.current.blockPattern}
            placeholder={DANMAKU_BLOCK_PATTERN_PRESET}
            oninput={(event) => applyDanmakuSettings({ ...danmaku.current!, blockPattern: event.currentTarget.value })}
          />
          <datalist id="danmaku-block-pattern-presets">
            {#if danmaku.current.blockPattern && DANMAKU_BLOCK_PATTERN_PRESET.startsWith(danmaku.current.blockPattern)}
              <option value={DANMAKU_BLOCK_PATTERN_PRESET}></option>
            {/if}
          </datalist>
        </div>
      {/if}
    </div>

    <!-- the comment match tab -->
    {#if localMedia}
      {@const btnClass = 'border-0 bg-primary/30 text-white shadow-none hover:bg-base-300 hover:text-base-content'}
      {@const btnDisabledClass = 'disabled:bg-primary/15 disabled:text-white/15'}
      <div class="video-settings-content" hidden={tabId !== 'match'}>
        {#if danmakuCache}
          <div class="mb-4 flex-col items-start! gap-1!">
            {@render optionLabel($_('media.danmaku.cache'))}
            <div class="flex w-full items-center justify-between gap-4">
              {#if danmakuMeta}
                <div class="flex min-w-0 flex-col gap-0.5">
                  <span class="truncate text-xs font-medium text-white/50" title={danmakuMeta.anime_title}>
                    {danmakuMeta.anime_title}
                  </span>
                  <span class="truncate text-xs text-white/30" title={danmakuMeta.episode_title}>
                    {danmakuMeta.episode_title}
                  </span>
                </div>
              {/if}
              <Button
                icon={icons.delete}
                text={$_('action.delete', $_('media.danmaku.cache'))}
                class={btnClass}
                onclick={() => deleteLocalDanmakus()}
              />
            </div>
          </div>
        {/if}
        <div class="flex-col items-start! gap-1!">
          {@render optionLabel($_('media.danmaku.manual'))}
          <div class="flex w-full gap-2">
            <input class="input grow" placeholder={$_('field.title')} bind:value={animeTitle} />
            <Button
              ghost={false}
              square={false}
              icon={icons.search}
              text={$_('action.search')}
              class="min-w-18 {btnClass} {btnDisabledClass}"
              disabled={busy || !animeTitle.trim()}
              onclick={() => searchEpisodes()}
            />
          </div>
          <div class="px-1 text-xs text-white/30">{mediaPath}</div>
          <div
            class="relative mt-2 h-40 w-full overflow-y-auto rounded-card border"
            style="border-color: color-mix(in oklab, #fff 10%, transparent) !important;"
          >
            <Overlay loading={$searching} fixed={false} animation="spinner" />
            <table class="table-pin-rows table table-fixed table-xs">
              <thead>
                <tr class="bg-[#1e1e1e]/95 text-xs font-semibold text-white/40 uppercase">
                  <th class="w-6 sm:w-8"></th>
                  <th class="w-16 sm:w-20">{$_('field.type')}</th>
                  <th class="w-1/4">{$_('field.title')}</th>
                  <th>{$_('field.episode_title')}</th>
                </tr>
              </thead>
              <tbody>
                {#if results.length > 0}
                  {#each results as result, i (i)}
                    <tr
                      class="cursor-pointer hover:bg-white/5 {index === i ? 'bg-primary/15' : ''}"
                      onclick={() => (index = index === i ? -1 : i)}
                    >
                      <td>
                        <input
                          type="radio"
                          class="pointer-events-none radio border-white/10 radio-xs"
                          checked={index === i}
                        />
                      </td>
                      <td class="truncate text-white/40" title={result.type_description || result.type}>
                        {result.type_description || result.type || EMPTY_SIGN}
                      </td>
                      <td class="truncate font-medium text-white/80" title={result.anime_title}>
                        {result.anime_title || EMPTY_SIGN}
                      </td>
                      <td class="truncate text-white/60" title={result.episode_title}>
                        {result.episode_title || EMPTY_SIGN}
                      </td>
                    </tr>
                  {/each}
                {:else if $searching === null}
                  <tr>
                    <td colspan="4" class="h-32 text-center text-sm text-white/20">
                      {$_('data.nodata')}
                    </td>
                  </tr>
                {/if}
              </tbody>
            </table>
          </div>
          <div class="mt-2 flex w-full justify-end">
            <Button
              ghost={false}
              square={false}
              text={$_('message.confirm')}
              class="min-w-18 {btnClass} {btnDisabledClass}"
              loading={$confirming}
              disabled={busy || index < 0}
              onclick={() => confirmEpisode()}
            />
          </div>
        </div>
      </div>
    {/if}
  </div>
</Modal>

<!-- the tab label rendering snippet -->
{#snippet tabLabel(id: string, icon: IconifyIcon, name: string)}
  {@const checked = tabId === id}
  {@const tabClass = checked ? '!text-white/80' : '!text-white/20 hover:!text-white/80'}
  <label class="tab -mt-0.5 mb-4 h-8 gap-1 rounded-field px-1.75 transition-colors {tabClass}">
    <input type="radio" {checked} value={id} bind:group={tabId} />
    <iconify-icon {icon} width="1.125rem" class="mt-0.5 size-4.5"></iconify-icon>
    <span class="text-base font-bold sm:text-lg">{name}</span>
  </label>
{/snippet}

<!-- the option label rendering snippet -->
{#snippet optionLabel(name: string, tip?: string)}
  <div class="max-w-40 min-w-20 shrink-0 text-white/60">
    <span class="text-base leading-tight font-semibold">{name}</span>
    {#if tip}
      <span class="option-label-tip" use:tooltip={{ content: tip, followCursor: true }}>
        <iconify-icon icon={icons.questionCircle} width="1.125rem"></iconify-icon>
      </span>
    {/if}
  </div>
{/snippet}

<!-- the overlay comment block rendering snippet -->
{#snippet danmakuBlock(mode: DanmakuMode, icon: IconifyIcon)}
  {@const blocked = danmaku.current?.blocks.includes(mode)}
  <button
    class="flex-col-center cursor-pointer transition-all {blocked
      ? 'text-white/80'
      : 'text-white/20 hover:text-white/50'}"
    onclick={() => {
      if (danmaku.current !== null && danmakuPlugin !== null) {
        if (blocked) {
          danmaku.current.blocks = danmaku.current.blocks.filter((m) => m !== mode);
          danmakuPlugin.showMode(mode);
        } else {
          danmaku.current.blocks = [...danmaku.current.blocks, mode];
          danmakuPlugin.hideMode(mode);
        }
      }
    }}
  >
    <span class="relative flex-center size-8">
      <iconify-icon {icon} width="1.75rem"></iconify-icon>
      {#if blocked}
        <iconify-icon
          icon={icons.line}
          width="2rem"
          class="absolute text-gray-200"
          rotate="90deg"
          transition:fade={{ duration: 150 }}
        ></iconify-icon>
      {/if}
    </span>
    <span class="text-xs">{$_(`media.danmaku.mode.${mode}`)}</span>
  </button>
{/snippet}

<style>
  :global {
    .video-settings {
      .auto-margin-bottom {
        @media (height >= 40rem) {
          margin-bottom: var(--ks-dock-h);
        }
      }

      .select {
        --size: 1.5rem;
        font-size: 0.6875rem;
        width: 8rem;
        color: color-mix(in oklab, #fff 80%, transparent);
        border-color: color-mix(in oklab, #fff 10%, transparent);
        background-color: hsla(0, 0%, 20%, 0.9);
        box-shadow: unset;
        &:is(:disabled, [disabled]) {
          opacity: 0.3;
        }
      }
    }
  }

  .btn {
    --size: 1.5rem;
    --btn-p: 0.5rem;
    --fontsize: 0.6875rem;
    color: color-mix(in oklab, #fff 20%, transparent);
    border-color: hsla(0, 0%, 20%, 0.9);
    background-color: hsla(0, 0%, 20%, 0.9);
    box-shadow: unset;
    &.btn-active {
      color: color-mix(in oklab, #fff 80%, transparent);
      border-color: hsla(0, 0%, 30%, 0.9);
      background-color: hsla(0, 0%, 30%, 0.9);
    }
  }

  .input {
    --size: 2rem;
    font-size: 0.75rem;
    color: color-mix(in oklab, #fff 80%, transparent);
    border-color: color-mix(in oklab, #fff 10%, transparent);
    background-color: color-mix(in oklab, #fff 5%, transparent);
    box-shadow: 0 0 #0000;
    &::placeholder {
      color: color-mix(in oklab, #fff 20%, transparent);
    }
  }

  .toggle {
    background-color: color-mix(in oklab, #fff 60%, transparent);
    box-shadow: unset;
    &:checked {
      color: var(--color-primary-content);
      border-color: var(--color-primary);
      background-color: var(--color-primary);
    }
  }

  .video-settings-header {
    display: flex;
    align-items: start;
    column-gap: 0.25rem;
  }

  .video-settings-tabs {
    flex: 1;
    min-width: 0;
  }

  .video-settings-close {
    display: flex;
    width: 1.75rem;
    height: 1.75rem;
    flex-shrink: 0;
    align-items: center;
    justify-content: center;
    border-radius: calc(infinity * 1px);
    color: color-mix(in oklab, #fff 60%, transparent);
    cursor: pointer;
    transition: all var(--default-transition-duration) var(--default-transition-timing-function);

    &:is(:hover, :focus-visible) {
      color: color-mix(in oklab, #fff 90%, transparent);
      background-color: color-mix(in oklab, #fff 12%, transparent);
    }
  }

  .video-settings-content {
    max-height: 30rem;
    border-top: var(--border) solid color-mix(in oklab, #fff 10%, transparent);
    > div {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 1rem;
      min-height: 3rem;
      margin-top: 0.25rem;
      &:first-child {
        margin-top: 0.75rem;
      }
    }
  }

  .option-label-tip {
    display: inline-flex;
    margin-left: 0.25rem;
    line-height: 1;
    vertical-align: middle;
    color: currentColor;
    cursor: help;
    transform: translateY(-0.0625rem);
  }

  .subtitle-setting-field {
    --size: 1.5rem;
    width: 8rem;
    height: var(--size);
    min-height: var(--size);
    font-size: 0.6875rem;
  }

  .subtitle-time-offset-field {
    gap: 0;
    input {
      appearance: textfield;
      padding-right: 1.25rem;
      &::-webkit-inner-spin-button,
      &::-webkit-outer-spin-button {
        appearance: none;
        margin: 0;
      }
    }
  }

  .subtitle-time-offset-unit {
    position: absolute;
    right: 1.125rem;
    color: color-mix(in oklab, #fff 80%, transparent);
    pointer-events: none;
  }
</style>
