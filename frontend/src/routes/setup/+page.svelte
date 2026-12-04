<script lang="ts">
  import { enhance } from '$app/forms';
  import { goto } from '$app/navigation';
  import { api } from '$lib/api';
  import { Label, Logo, Navbar, alert } from '$lib/components';
  import { createFormSchema, createLoading } from '$lib/helpers';
  import { _, headTitle } from '$lib/i18n';
  import { icons } from '$lib/icons';
  import type { Resp } from '$lib/types';
  import { isHTTPError } from 'ky';
  import { onMount } from 'svelte';

  // the loading state and form schema
  const loading = createLoading();
  const schema = createFormSchema(({ text, password }) => ({
    username: text().maxlength(32).autocomplete('username'),
    password: password().minlength(6).maxlength(64).autocomplete('new-password'),
    confirm_pwd: password().minlength(6).maxlength(64).autocomplete('new-password')
  }));

  /**
   * Create the first administrator or direct the user to an existing account.
   *
   * @param data - Form data.
   * @returns A promise that settles after submission and any navigation.
   */
  async function createAdmin(data: FormData) {
    if (data.get('password') !== data.get('confirm_pwd')) {
      alert({ level: 'error', message: 'passwords_mismatch' });
      return;
    }
    loading.start();
    try {
      await api.post('user/create_admin', { body: data });
    } catch (error) {
      // the API client announces the server's localized message
      if (!isHTTPError(error) || error.response.status !== 409 || error.message !== 'setup_already_completed') return;
    } finally {
      loading.end();
    }
    await goto('/login', { replaceState: true });
  }

  onMount(() => {
    // check if there are already users, if so redirect to login
    api
      .get('user/count')
      .json<Resp<number>>()
      .then(({ data }) => {
        if (data > 0) {
          alert({ message: 'setup_already_completed' });
          goto('/login', { replaceState: true });
        }
      });
  });
</script>

<svelte:head>
  <title>{$headTitle('app.setup')}</title>
</svelte:head>

<!-- one background behind the bar and the form, so there is no seam between them -->
<div class="min-h-dvh bg-aurora">
  <Navbar />
  <main class="hero min-h-(--ks-lvh)">
    <div class="hero-content mb-20 w-full flex-col gap-8">
      <div class="flex-center flex-col gap-4">
        <div class="flex-center gap-2">
          <Logo size="2.5rem" />
          <span class="app-name text-4xl text-shadow-md">{$_('app.name', { locale: 'en-US' })}</span>
        </div>
        <div class="text-center">
          <h2 class="text-2xl font-bold tracking-tight text-surface">{$_('app.setup_welcome')}</h2>
          <p class="mt-2 text-sm opacity-70">{$_('app.setup_description')}</p>
        </div>
      </div>
      <div class="w-full max-w-96 card-auth">
        <form
          method="post"
          class="p-6 sm:p-7"
          use:enhance={({ formData, cancel }) => {
            cancel();
            createAdmin(formData);
          }}
        >
          <fieldset class="fieldset gap-y-2">
            <Label for="setup-username">{$_('field.username')}</Label>
            <label class="input w-full">
              <iconify-icon icon={icons.user}></iconify-icon>
              <input id="setup-username" class="grow" {...schema.username} />
            </label>
            <Label for="setup-password">{$_('password.initial')}</Label>
            <label class="input w-full">
              <iconify-icon icon={icons.key}></iconify-icon>
              <input id="setup-password" class="grow" {...schema.password} />
            </label>
            <Label for="setup-confirm-password">{$_('password.confirm')}</Label>
            <label class="input w-full">
              <iconify-icon icon={icons.key}></iconify-icon>
              <input id="setup-confirm-password" class="grow" {...schema.confirm_pwd} />
            </label>
            <button type="submit" class="btn mt-6 h-11 rounded-full shadow-sm btn-primary" disabled={$loading !== null}>
              {$_('app.setup_create_admin')}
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
