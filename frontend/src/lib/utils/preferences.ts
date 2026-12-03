/**
 * Read one JSON preference and repair its stored value when the decoder supplies a fallback.
 *
 * @param storage - Storage containing the preference.
 * @param key - Preference key to read.
 * @param restore - Restores the expected shape and returns valid input unchanged.
 * @param options - Set `repair` to false for notifications from another writer.
 * @returns A usable value, including the default for a missing key.
 */
export function readPreference<T>(
  storage: Storage,
  key: string,
  restore: (input: unknown) => T,
  { repair = true } = {}
): T {
  const raw = storage.getItem(key);
  if (raw === null) return restore(null);

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    // pass missing and unreadable values through the same decoder
  }
  const value = restore(parsed);
  if (!repair || (value !== null && value === parsed)) return value;
  if (storage.getItem(key) !== raw) return value;
  if (value === null) {
    storage.removeItem(key);
  } else {
    try {
      storage.setItem(key, JSON.stringify(value));
    } catch (error) {
      // a larger repaired object can exceed the quota even though its old version fit
      if (!(error instanceof DOMException && error.name === 'QuotaExceededError')) throw error;
    }
  }
  return value;
}

/**
 * Check whether a parsed JSON value is an object with named fields.
 *
 * @param value - Parsed JSON value.
 * @returns Whether the value is a record.
 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * Build a decoder for a preference indexed by route or account.
 *
 * @param accepts - Checks a stored entry's value and key.
 * @returns A decoder that keeps valid entries and uses `null` for a missing or incompatible map.
 */
export function recordOf<T>(accepts: (value: unknown, key: string) => value is T) {
  return (input: unknown): Record<string, T> | null => {
    if (!isRecord(input)) return null;
    const entries = Object.entries(input);
    const valid = entries.filter((entry): entry is [string, T] => accepts(entry[1], entry[0]));
    return valid.length === entries.length ? (input as Record<string, T>) : Object.fromEntries(valid);
  };
}

/**
 * Build a decoder for settings with scalar fields or lists of allowed choices.
 *
 * @param defaults - Current defaults for missing or incompatible fields.
 * @param choices - Allowed values for individual fields or their list elements.
 * @returns A decoder that repairs individual fields and preserves compatible saved settings.
 */
export function settingsWithDefaults<T extends Record<string, unknown>>(
  defaults: T,
  choices: Partial<Record<keyof T, readonly unknown[]>> = {}
) {
  return (input: unknown): T => {
    if (!isRecord(input)) return defaults;
    const repairs = Object.entries(defaults).filter(([key, fallback]) => {
      const value = input[key];
      const allowed = choices[key];
      if (Array.isArray(fallback)) {
        return !Array.isArray(value) || (allowed && !value.every((item) => allowed.includes(item)));
      }
      return (
        typeof value !== typeof fallback ||
        (typeof value === 'number' && !Number.isFinite(value)) ||
        (allowed && !allowed.includes(value))
      );
    });
    return (repairs.length ? { ...input, ...Object.fromEntries(repairs) } : input) as T;
  };
}
