<script lang="ts">
  import { enhance } from '$app/forms';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { api } from '$lib/api';
  import { Label, Logo, Navbar } from '$lib/components';
  import { createFormSchema, createLoading } from '$lib/helpers';
  import { _, headTitle } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import { token, user } from '$lib/stores.svelte';
  import type { BaseResp, Resp, Token } from '$lib/types';
  import { isHTTPError, isNetworkError, isTimeoutError } from 'ky';
  import { onDestroy, onMount } from 'svelte';

  // the loading state and form schema
  const loading = createLoading();
  const schema = createFormSchema(({ text, password }) => ({
    username: text().maxlength(64).autocomplete('username'),
    password: password().maxlength(64).autocomplete('current-password')
  }));

  let usernameValue = $state('');
  let loginError = $state('');
  const requests = new AbortController();
  const { signal } = requests;
  onDestroy(() => requests.abort());

  /**
   * Submit the credentials once and keep the form available if signing in fails.
   *
   * @param data - Login form data.
   * @returns A promise that settles after the sign-in response is handled.
   */
  async function login(data: FormData): Promise<void> {
    if ($loading !== null) return;
    loginError = '';
    loading.start();
    try {
      const { data: session } = await api
        .post('auth/login', { body: data, signal, retry: 0, context: { loginForm: true, silentErrors: true } })
        .json<Resp<Token>>();
      if (signal.aborted) return;
      token.current = session.token;
      user.current = session.user;
      void goto('/');
    } catch (error) {
      if (signal.aborted) return;
      loginError = 'app.login_unavailable';
      if (isNetworkError(error) || isTimeoutError(error)) {
        loginError = 'app.login_connection_failed';
      } else if (
        isHTTPError(error) &&
        ((error.data as BaseResp | undefined)?.message === 'login_failed' || error.response.status === 401)
      ) {
        loginError = 'app.login_credentials_invalid';
      }
    } finally {
      loading.end();
    }
  }

  /**
   * Check whether this installation needs its first account.
   *
   * @returns A promise that settles after the account count has been checked.
   */
  async function checkSetup(): Promise<void> {
    try {
      const { data } = await api.get('user/count', { signal, context: { silentErrors: true } }).json<Resp<number>>();
      if (!signal.aborted && data === 0) void goto('/setup');
    } catch {
      if (!signal.aborted) window.addEventListener('online', checkSetup, { once: true, signal });
    }
  }

  onMount(async () => {
    const username = page.url.searchParams.get('username');
    if (username !== null) {
      usernameValue = username;
      const url = new URL(page.url.href);
      url.searchParams.delete('username');
      await goto(url, { replace: true, reset: false });
    }

    // redirect to home page if user is already logged in
    if (token.current) {
      goto('/');
      return;
    }

    // check if there are any users, if not redirect to setup page
    await checkSetup();
  });
</script>

<svelte:head>
  <title>{$headTitle('app.login')}</title>
</svelte:head>

<!-- one background behind the bar and the form, so there is no seam between them -->
<div class="min-h-dvh bg-aurora">
  <Navbar />
  <main class="hero min-h-(--ks-lvh)">
    <div class="hero-content mb-20 w-full flex-col gap-8">
      <div class="flex-center gap-2">
        <Logo size="2.5rem" />
        <span class="app-name text-4xl text-shadow-md">{$_('app.name', { locale: 'en-US' })}</span>
      </div>
      <div class="w-full max-w-96 card-auth">
        <form
          method="post"
          class="p-6 sm:p-7"
          oninput={() => (loginError = '')}
          use:enhance={({ formData, cancel }) => {
            cancel();
            login(formData);
          }}
        >
          <fieldset class="fieldset gap-y-2">
            <Label for="login-username">{$_('field.username')}</Label>
            <label class="input w-full">
              <iconify-icon icon={icons.user}></iconify-icon>
              <input id="login-username" class="grow" {...schema.username} value={usernameValue} />
            </label>
            <Label for="login-password">{$_('field.password')}</Label>
            <label class="input w-full">
              <iconify-icon icon={icons.key}></iconify-icon>
              <input id="login-password" class="grow" {...schema.password} />
            </label>
            {#if loginError}
              <p role="alert" class="text-sm text-error">{$_(loginError)}</p>
            {/if}
            <button type="submit" class="btn mt-6 h-11 rounded-full shadow-sm btn-primary" disabled={$loading !== null}>
              {$_('app.login')}
              {#if $loading}
                <span class="loading loading-xs loading-dots"></span>
              {/if}
            </button>
          </fieldset>
        </form>
      </div>
    </div>
  </main>
</div>
