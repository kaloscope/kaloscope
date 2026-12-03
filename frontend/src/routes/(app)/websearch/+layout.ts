import { api } from '$lib/api';
import { icons } from '$lib/icons';
import type { FlowGraph, Menu, Resp } from '$lib/types';
import type { LayoutLoad } from './$types';

/**
 * Build search navigation from the available indexer graphs.
 * @returns Data used by the layout or page.
 */
export const load: LayoutLoad = async () => {
  const menus: Menu[] = [
    {
      title: 'nav.websearch.global.title',
      routes: [
        {
          title: 'nav.websearch.global.search',
          path: '/websearch/global',
          icon: icons.search
        },
        {
          title: 'nav.websearch.global.favorites',
          path: '/websearch/favorites',
          icon: icons.star
        }
      ]
    }
  ];

  const { data: indexers } = await api.get('flow/indexer/list').json<Resp<Pick<FlowGraph, 'id' | 'name' | 'icon'>[]>>();
  menus.push({
    title: 'nav.websearch.indexers',
    routes: indexers.map((indexer) => ({
      title: indexer.name,
      path: `/websearch/${indexer.id}`,
      icon: indexer.icon ?? icons.globe,
      translate: false
    }))
  });

  return { menus };
};
