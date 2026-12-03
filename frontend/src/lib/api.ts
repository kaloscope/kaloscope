import { goto } from '$app/navigation';
import { alert } from '$lib/components/common/notice/Alerts.svelte';
import { UserRole } from '$lib/enums';
import { token, user } from '$lib/stores.svelte';
import type { BaseResp, Resp, User } from '$lib/types';
import { sniffer } from '$lib/utils/browser';
import { redirect } from '@sveltejs/kit';
import ky, { isHTTPError } from 'ky';
import { untrack } from 'svelte';

/**
 * The API client for the application.
 */
export const api = ky.create({
  prefix: '/_api',
  timeout: 60000,
  retry: {
    limit: 2,
    // remove 500 from retry status codes
    statusCodes: [408, 413, 429, 502, 503, 504]
  },
  hooks: {
    beforeRequest: [
      ({ request }) => {
        const _token = token.current;
        if (_token) {
          // authorization tokens in the form `Token <token>` or `Bearer <token>` are supported
          // see https://sanic.dev/en/guide/basics/headers.html for more details
          request.headers.set('Authorization', `Token ${_token}`);
        }
      }
    ],
    afterResponse: [
      async ({ response }) => {
        if (response.ok && response.headers.get('Content-Type') === 'application/json') {
          const resp = await response.json<BaseResp>();
          if (resp.message) {
            alert({ level: 'success', message: resp.message });
          }
        }
      }
    ],
    beforeError: [
      async ({ error, options }) => {
        if (isHTTPError(error)) {
          const data = error.data;
          const message =
            data && typeof data === 'object' && 'message' in data && typeof data.message === 'string'
              ? data.message
              : undefined;
          const status = error.response.status;
          const unauthorized = status === 401;

          // goto login page if unauthorized
          if (unauthorized) {
            token.current = null;
            user.current = null;
            // the login form handles its own rejected submission in place
            if (options.context.loginForm) return error;
            if (!options.context.layoutLoad) goto('/login');
          }

          if (message) error.message = message;
          // allow callers to display errors in place while preserving login handling
          if (options.context.silentErrors && !unauthorized) {
            return error;
          }
          // alert error message
          if (message || status >= 500) {
            alert({
              level: 'error',
              message: message || 'internal_server_error',
              unique: unauthorized
            });
            return error;
          }

          // log other errors
          console.error(error);
        }
        return error;
      }
    ]
  }
});

/**
 * Proxy the image URL through the server.
 *
 * @param url - Original URL of the image.
 * @param policy - Policy for proxying the image.
 * @returns The proxied URL of the image.
 */
export function proxyImage(url: string | null, policy: boolean | 'auto' | 'store' = false): string | null {
  if (!url) {
    return url;
  }

  // serve icons and avatars directly from the API endpoint
  if (url.startsWith('icons/') || url.startsWith('avatars/')) {
    return `/_api/${url}`;
  }

  // local media assets use the current session and must bypass the remote proxy
  if (url.startsWith('/_api/media/')) {
    return url;
  }

  // return the original URL
  if (policy === false) {
    return url;
  }

  const buildProxyUrl = (store: boolean): string => `/_api/image/proxy?store=${store}&url=${encodeURIComponent(url)}`;

  // only proxy the image if the URL contains the query parameter `proxy=store` or `proxy=true`
  if (policy === 'auto') {
    const [, query = ''] = url.split('?', 2);
    const proxy = new URLSearchParams(query).get('proxy');
    if (proxy === 'store') {
      return buildProxyUrl(true);
    }
    // Android WebView often has issues loading mixed-content or cross-origin images,
    // so force proxy through the server when running on Android
    if (proxy !== 'true' && !sniffer.isAndroid()) {
      return url;
    }
    return buildProxyUrl(false);
  }

  // proxy the image and store it if the policy is 'store'
  if (policy === 'store') {
    return buildProxyUrl(true);
  }

  // proxy the image if the policy is true
  return buildProxyUrl(false);
}

/**
 * Get current user's role, retaining fetched details in the shared state.
 *
 * @param layoutLoad - Let the router handle expired sessions during a layout load.
 * @returns The current user's role.
 */
export async function getCurrentRole(layoutLoad = false): Promise<keyof typeof UserRole | null> {
  const role = untrack(() => user.current?.role);
  if (role) {
    return role;
  }
  try {
    const resp = await api.get('auth/current', { context: { layoutLoad } }).json<Resp<User>>();
    user.current = resp.data;
    return resp.data.role ?? null;
  } catch (error) {
    if (layoutLoad && isHTTPError(error) && error.response.status === 401) redirect(307, '/login');
    return null;
  }
}
