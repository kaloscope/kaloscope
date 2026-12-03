import assert from 'node:assert/strict';
import test from 'node:test';
import { readPreference, recordOf, settingsWithDefaults } from '../src/lib/utils/preferences.ts';

function memoryStorage(entries = []) {
  const values = new Map(entries);
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key)
  };
}

const routes = recordOf((value) => typeof value === 'string');
const defaults = { mode: 'auto', size: 16, enabled: true, blocks: [] };
const settings = settingsWithDefaults(defaults, { mode: ['auto', 'paged'], blocks: ['top', 'bottom'] });

test('a malformed or incompatible entry only resets its own key', () => {
  for (const raw of ['', '{', 'null', '42', 'false', '"old"', '[]']) {
    const storage = memoryStorage([
      ['routes', raw],
      ['locale', 'zh-CN']
    ]);
    assert.equal(readPreference(storage, 'routes', routes), null);
    assert.equal(storage.getItem('routes'), null);
    assert.equal(storage.getItem('locale'), 'zh-CN');
  }
});

test('missing settings use defaults without recreating a deleted entry', () => {
  const storage = memoryStorage();
  assert.deepEqual(readPreference(storage, 'viewer', settings), defaults);
  assert.equal(storage.getItem('viewer'), null);
  storage.setItem('viewer', '{');
  assert.deepEqual(readPreference(storage, 'viewer', settings), defaults);
  assert.deepEqual(JSON.parse(storage.getItem('viewer')), defaults);
});

test('an old settings object keeps compatible fields and gains current defaults', () => {
  const storage = memoryStorage([['viewer', '{"mode":"paged","enabled":false,"extra":1}']]);
  const expected = { ...defaults, mode: 'paged', enabled: false, extra: 1 };
  assert.deepEqual(readPreference(storage, 'viewer', settings), expected);
  assert.deepEqual(JSON.parse(storage.getItem('viewer')), expected);
});

test('invalid scalar types, choices, and list elements recover independently', () => {
  for (const raw of [
    '{"mode":"old","size":1e400,"enabled":false,"blocks":["old"]}',
    '{"mode":[],"size":null,"enabled":false,"blocks":{}}'
  ]) {
    const storage = memoryStorage([['viewer', raw]]);
    const expected = { ...defaults, enabled: false };
    assert.deepEqual(readPreference(storage, 'viewer', settings), expected);
    assert.deepEqual(JSON.parse(storage.getItem('viewer')), expected);
  }
});

test('a map keeps valid entries and leaves valid JSON byte-for-byte intact', () => {
  const raw = '{ "/a": "/b" }';
  const storage = memoryStorage([['routes', raw]]);
  assert.deepEqual(readPreference(storage, 'routes', routes), { '/a': '/b' });
  assert.equal(storage.getItem('routes'), raw);
  storage.setItem('routes', '{"/a":"/b","/old":[]}');
  assert.deepEqual(readPreference(storage, 'routes', routes), { '/a': '/b' });
  assert.deepEqual(JSON.parse(storage.getItem('routes')), { '/a': '/b' });
});

test('a larger repair can use defaults in memory when storage is full', () => {
  const storage = memoryStorage([['viewer', '{"mode":"paged"}']]);
  storage.setItem = () => {
    throw new DOMException('Storage is full', 'QuotaExceededError');
  };
  assert.deepEqual(readPreference(storage, 'viewer', settings), { ...defaults, mode: 'paged' });
  assert.equal(storage.getItem('viewer'), '{"mode":"paged"}');
});

test('a repair leaves a newer stored value intact', () => {
  const raced = memoryStorage([['routes', '{']]);
  const recovered = readPreference(raced, 'routes', (value) => {
    raced.setItem('routes', '{"/a":"/new"}');
    return routes(value);
  });
  assert.equal(recovered, null);
  assert.equal(raced.getItem('routes'), '{"/a":"/new"}');
});

test('a cross-tab read uses the fallback without writing back an old snapshot', () => {
  const raw = '{"mode":"paged","blocks":false}';
  const storage = memoryStorage([['viewer', raw]]);
  const expected = { ...defaults, mode: 'paged' };
  assert.deepEqual(readPreference(storage, 'viewer', settings, { repair: false }), expected);
  assert.equal(storage.getItem('viewer'), raw);
  storage.setItem('viewer', '{"mode":"auto","blocks":["top"]}');
  assert.deepEqual(readPreference(storage, 'viewer', settings, { repair: false }), { ...defaults, blocks: ['top'] });
  storage.removeItem('viewer');
  assert.deepEqual(readPreference(storage, 'viewer', settings, { repair: false }), defaults);
  assert.equal(storage.getItem('viewer'), null);
});
