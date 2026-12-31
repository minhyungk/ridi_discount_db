import { timingSafeEqual } from "node:crypto";
import { invalidateCatalog } from "@/lib/catalog-cache";

export async function POST(request: Request) {
  const secret = process.env.REVALIDATE_SECRET;
  if (!secret) return Response.json({ error: "Invalidation is not configured" }, { status: 503 });
  const actual = Buffer.from(request.headers.get("authorization") ?? "");
  const expected = Buffer.from(`Bearer ${secret}`);
  if (actual.length !== expected.length || !timingSafeEqual(actual, expected)) {
    return Response.json({ error: "Unauthorized" }, { status: 401 });
  }
  try {
    await invalidateCatalog();
    return Response.json({ revalidated: true });
  } catch {
    return Response.json({ error: "Cache invalidation failed" }, { status: 503 });
  }
}
