const { test } = require('node:test');
const assert = require('node:assert/strict');
const ts = require('typescript');
const fs = require('node:fs');
const vm = require('node:vm');

function load(file, modules) {
  const code = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const exports = {};
  vm.runInNewContext(code, {
    exports, require: name => modules[name] ?? require(name),
    crypto: require('node:crypto').webcrypto, process, Buffer, Response,
  });
  return exports;
}

test('24-hour shared cache changes namespace after invalidation', async () => {
  const kv = new Map(), entries = new Map();
  let reads = 0;
  const modules = {
    react: { cache: fn => fn },
    '@opennextjs/cloudflare': { getCloudflareContext: () => ({ env: {
      NEXT_INC_CACHE_KV: {
        get: async key => kv.get(key) ?? null,
        put: async (key, value) => kv.set(key, value),
      },
    } }) },
    'next/cache': { unstable_cache: (fn, keys, options) => {
      assert.equal(options.revalidate, 86400);
      return async (...args) => {
        const key = JSON.stringify([keys, args]);
        if (!entries.has(key)) entries.set(key, await fn(...args));
        return entries.get(key);
      };
    } },
  };
  const a = load('src/lib/catalog-cache.ts', modules);
  const b = load('src/lib/catalog-cache.ts', modules);
  const first = a.catalogCache(async () => ++reads, 'list');
  const second = b.catalogCache(async () => ++reads, 'list');
  assert.equal(await first(), 1);
  assert.equal(await second(), 1);
  await a.invalidateCatalog();
  assert.equal(await second(), 2);
  assert.equal(await first(), 2);
});

test('invalidation endpoint rejects missing/bad secrets and reports backend failure', async () => {
  const original = process.env.REVALIDATE_SECRET;
  let calls = 0, fail = false;
  const { POST } = load('src/app/api/revalidate/route.ts', {
    '@/lib/catalog-cache': { invalidateCatalog: async () => {
      calls++;
      if (fail) throw Error('backend failure');
    } },
  });
  const req = token => new Request('https://example.test/api/revalidate', {
    method: 'POST', headers: token ? { authorization: `Bearer ${token}` } : {},
  });
  try {
    delete process.env.REVALIDATE_SECRET;
    assert.equal((await POST(req())).status, 503);
    process.env.REVALIDATE_SECRET = 'test-only-secret';
    assert.equal((await POST(req('wrong'))).status, 401);
    assert.equal(calls, 0);
    assert.equal((await POST(req('test-only-secret'))).status, 200);
    assert.equal(calls, 1);
    fail = true;
    assert.equal((await POST(req('test-only-secret'))).status, 503);
  } finally {
    if (original === undefined) delete process.env.REVALIDATE_SECRET;
    else process.env.REVALIDATE_SECRET = original;
  }
});
