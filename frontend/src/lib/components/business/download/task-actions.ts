import { api } from '$lib/api';
import type { DownloadAction, DownloadTaskActionResult, Resp } from '$lib/types';
import { isHTTPError } from 'ky';

const requestErrors: Partial<Record<number, string>> = {
  400: 'bad_request',
  401: 'unauthorized',
  403: 'forbidden',
  422: 'bad_request'
};
const unconfirmed = { status: 'uncertain', reason: 'outcome_unknown' } as const;

/**
 * Submit download controls and keep unconfirmed deliveries out of retries.
 *
 * @param action - Requested task action.
 * @param ids - Task IDs from the current selection or its failed items.
 * @param local - Whether deletion should include downloaded files.
 * @returns One outcome per submitted ID in selection order.
 */
export async function applyTaskAction(
  action: Exclude<DownloadAction, 'cancel'>,
  ids: number[],
  local = false
): Promise<DownloadTaskActionResult[]> {
  try {
    const { data } = await api
      .post(`download/${action === 'resume' ? 'start' : action}`, {
        json: { ids, report: true, ...(action === 'delete' ? { local } : {}) },
        context: { silentErrors: true },
        retry: 0
      })
      .json<Resp<DownloadTaskActionResult[]>>();
    const reported = new Map(data.map((item) => [item.id, item]));
    return ids.map((id) => reported.get(id) ?? { id, ...unconfirmed });
  } catch (error) {
    if (isHTTPError(error)) {
      const reason = requestErrors[error.response.status];
      if (reason) return ids.map((id) => ({ id, status: 'failed', reason }));
    }
    return ids.map((id) => ({ id, ...unconfirmed }));
  }
}

/**
 * Keep failed tasks and unrelated selections checked after receiving outcomes.
 *
 * @param keys - Selected keys from the download table.
 * @param results - Outcomes for the just-submitted tasks.
 */
export function retainFailedSelection(keys: string[], results: DownloadTaskActionResult[]): void {
  const handled = new Set(results.filter((item) => item.status !== 'failed').map((item) => String(item.id)));
  keys.splice(0, keys.length, ...keys.filter((key) => !handled.has(key)));
}
