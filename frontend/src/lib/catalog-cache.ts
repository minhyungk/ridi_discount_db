import { unstable_cache } from "next/cache";
import { cache } from "react";
import { getCloudflareContext } from "@opennextjs/cloudflare";

const VERSION_KEY = "ridi:catalog-version:v1";
type KV = { get(key: string, options?: { cacheTtl: number }): Promise<string | null>; put(key: string, value: string): Promise<void> };
const local = globalThis as typeof globalThis & { catalogVersion?: string };

function versionStore(): KV | undefined {
  let env: { NEXT_INC_CACHE_KV?: KV };
  try {
    env = getCloudflareContext().env as typeof env;
  } catch {
    // next start/dev: no Cloudflare runtime; keep invalidation process-local.
    return undefined;
  }
  if (!env.NEXT_INC_CACHE_KV) throw new Error("NEXT_INC_CACHE_KV binding missing");
  return env.NEXT_INC_CACHE_KV;
}

const getVersion = cache(async () => {
  const kv = versionStore();
  return kv ? (await kv.get(VERSION_KEY, { cacheTtl: 60 })) ?? "initial" : local.catalogVersion ?? "initial";
});

// Changing the namespace invalidates every catalog query, including filtered
// searches and individual books, without requiring a separate tag-cache service.
export function catalogCache<Args extends unknown[], Result>(
  fn: (...args: Args) => Promise<Result>, key: string,
): (...args: Args) => Promise<Result> {
  return async (...args) => {
    const version = await getVersion();
    return unstable_cache(fn, [key, version], { revalidate: 86400 })(...args);
  };
}

export async function invalidateCatalog() {
  const version = crypto.randomUUID();
  const kv = versionStore();
  if (kv) await kv.put(VERSION_KEY, version);
  else local.catalogVersion = version;
}
