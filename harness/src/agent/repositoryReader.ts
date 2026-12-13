import { createHash } from "node:crypto";
import type { ReadonlyFsTenantRepoTool } from "../vendor/mushy-author/ports/index.js";

// Charge escaped bytes, including the string quotes in a JSON tool reply.
const cost = (text: string) => Buffer.byteLength(JSON.stringify(text), "utf8");
const exhausted = "Repository context budget exhausted. Stop inspecting. Report missing source rather than guessing.";
const invalid = "Invalid repository page or changed source. Start the read again without a cursor.";

/** One budget per author session, shared by all paths. No cross-tenant page cache. */
export function repositoryReader(repo: ReadonlyFsTenantRepoTool, compatible: boolean) {
  const pageBytes = compatible ? 8192 : 32768;
  let remaining = compatible ? 24576 : 131072;
  const cursors = new Map<string, { action:string; path:string; offset:number; digest:string }>();
  return (action: "read" | "list", path: string, cursor?: unknown): string => {
    const previous = typeof cursor === "string" ? cursors.get(cursor) : undefined;
    if (cursor != null && (!previous || previous.action !== action || previous.path !== path))
      throw new Error(invalid);
    if (remaining < 256) throw new Error(exhausted);
    const source = action === "read" ? repo.readFile(path) : repo.listDir(path || ".");
    const text = typeof source === "string" ? source : JSON.stringify(source);
    const limit = Math.min(pageBytes, remaining);
    const size = !previous && text.length <= limit ? cost(text) : Infinity;
    if (size <= limit) {
      remaining -= size;
      return text;
    }
    const digest = createHash("sha256").update(text).digest("hex");
    if (previous && previous.digest !== digest) throw new Error(invalid);
    const start = previous?.offset ?? 0;
    // Search within one page, never split a directory entry or UTF-16 pair.
    const key = String(cursors.size + 1);
    let lo = start, hi = Math.min(source.length, start + limit);
    function page(end: number) {
      return JSON.stringify({ partial: true, offset: start, total: source.length,
        next_cursor: end < source.length ? key : null, data: source.slice(start, end) });
    }
    while (lo < hi) {
      const mid = Math.ceil((lo + hi) / 2);
      if (cost(page(mid)) <= limit) lo = mid;
      else hi = mid - 1;
    }
    if (typeof source === "string" && lo < source.length && lo > start &&
        /[\uD800-\uDBFF]/.test(source[lo - 1]) && /[\uDC00-\uDFFF]/.test(source[lo])) lo--;
    if (lo === start) throw new Error(exhausted);
    const result = page(lo);
    if (lo < source.length) cursors.set(key, { action, path, offset:lo, digest });
    remaining -= cost(result);
    return result;
  };
}
