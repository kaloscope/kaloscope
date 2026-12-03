import { redirect } from '@sveltejs/kit';
import type { PageLoad } from './$types';

/**
 * Discard legacy password parameters before the login page makes requests.
 *
 * @param event - Navigation to the login page.
 * @throws A redirect to the same page with the password parameters removed.
 */
export const load: PageLoad = ({ url }) => {
  if (url.searchParams.has('password')) {
    const clean = new URL(url.href);
    clean.searchParams.delete('password');
    redirect(307, clean.pathname + clean.search + clean.hash);
  }
};
