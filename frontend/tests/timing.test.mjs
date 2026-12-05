import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate as nextTurn } from 'node:timers/promises';
import { debounce } from '../src/lib/utils/timing.ts';

test('a burst settles each superseded call and runs only the latest arguments', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const called = [];
  const run = debounce((...args) => {
    called.push(args);
    return args.join(':');
  }, 20);

  const skipped = Array.from({ length: 32 }, (_, i) => run('old', i));
  t.mock.timers.tick(15);
  const last = run('last', 0);

  assert.deepEqual(await Promise.race([Promise.all(skipped), nextTurn('pending')]), Array(32).fill(undefined));
  t.mock.timers.tick(19);
  assert.deepEqual(called, []);
  t.mock.timers.tick(1);
  assert.equal(await last, 'last:0');
  assert.deepEqual(called, [['last', 0]]);
});

test('leading calls run immediately and suppressed calls extend the quiet period', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const called = [];
  const run = debounce(
    (value) => {
      called.push(value);
      return value;
    },
    20,
    true
  );

  const first = run(0);
  assert.deepEqual(called, [0]);
  assert.equal(await first, 0);
  t.mock.timers.tick(15);
  assert.equal(await run(1), undefined);
  t.mock.timers.tick(15);
  assert.equal(await run(2), undefined);
  t.mock.timers.tick(20);
  assert.equal(await run(3), 3);
  assert.deepEqual(called, [0, 3]);
});

for (const immediate of [false, true]) {
  const mode = immediate ? 'leading' : 'trailing';

  test(mode + ' calls propagate callback failures and recover for the next burst', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const failure = new Error('callback failed');
    const run = debounce(
      (value) => {
        if (value === 'throw') throw failure;
        if (value === 'reject') return Promise.reject(failure);
        return Promise.resolve(value);
      },
      10,
      immediate
    );

    for (const value of ['throw', 'reject']) {
      const rejected = assert.rejects(run(value), (error) => error === failure);
      t.mock.timers.tick(10);
      await rejected;
    }

    const next = run(42);
    t.mock.timers.tick(10);
    assert.equal(await next, 42);
  });

  test(mode + ' calls preserve the result of an already running callback', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const slow = Promise.withResolvers();
    const run = debounce((value) => (value === 'slow' ? slow.promise : value), 10, immediate);

    const first = run('slow');
    t.mock.timers.tick(10);
    const second = run('fast');
    t.mock.timers.tick(10);
    assert.equal(await second, 'fast');
    slow.resolve('finished');
    assert.equal(await first, 'finished');
  });
}

test('a trailing callback can schedule a new burst that can still be superseded', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const called = [];
  let nested;
  const run = debounce((value) => {
    called.push(value);
    if (value === 'outer') nested = run('nested');
    return value;
  }, 10);

  const outer = run('outer');
  t.mock.timers.tick(10);
  assert.equal(await outer, 'outer');
  const latest = run('latest');
  t.mock.timers.tick(10);
  assert.deepEqual(await Promise.race([Promise.all([nested, latest]), nextTurn('pending')]), [undefined, 'latest']);
  assert.deepEqual(called, ['outer', 'latest']);
});

test('a leading callback suppresses a nested call during its own quiet period', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const called = [];
  let nested;
  const run = debounce(
    (value) => {
      called.push(value);
      if (value === 'outer') nested = run('nested');
      return value;
    },
    10,
    true
  );

  assert.equal(await run('outer'), 'outer');
  assert.equal(await nested, undefined);
  assert.deepEqual(called, ['outer']);
});
