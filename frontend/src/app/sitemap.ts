import { unstable_cache } from "next/cache";
import type { MetadataRoute } from "next";
import { getDb } from "@/lib/db";
import { books } from "@/db/schema";
import { desc } from "drizzle-orm";

export const dynamic = "force-dynamic";

const getSitemapRows = unstable_cache(async () => getDb()
  .select({ book_id: books.book_id, updated_at: books.updated_at })
  .from(books).orderBy(desc(books.updated_at)),
  ["sitemap-rows-v1"], { revalidate: 3600 });

export default async function sitemap(): Promise<MetadataRoute.Sitemap> {
  const base = process.env.NEXT_PUBLIC_SITE_URL ?? "http://localhost:3000";

  const rows = await getSitemapRows();

  const now = new Date();

  return [
    { url: `${base}/`, lastModified: now, changeFrequency: "daily", priority: 1 },
    { url: `${base}/calendar`, lastModified: now, changeFrequency: "daily", priority: 0.8 },
    ...rows.map((b) => ({
      url: `${base}/books/${b.book_id}`,
      lastModified: b.updated_at,
      changeFrequency: "daily" as const,
      priority: 0.6,
    })),
  ];
}
