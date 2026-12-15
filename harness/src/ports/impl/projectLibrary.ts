import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { open } from "node:fs/promises";
import { join } from "node:path";
import { z } from "zod";
import type { LibraryAuthority, ResolveLibrary } from "../../agent/library/query.js";
import type { AppRunClient } from "../index.js";
import { tenantBase } from "./tenantProviderStore.js";

// Written only by the trusted publisher under the server grant directory.
// Each opt-in covers one exact saved provider revision and a list of approved projects.
// Keep credentials, model arguments and user paths out of this file.
export const ProjectLibraryPack = z.strictObject({
  schema: z.literal("studio.project-library.v1"),
  tenant_id: z.string().min(1).max(63),
  organization_id: z.string().uuid(),
  project_ids: z.array(z.string().uuid()).min(1).max(256),
  provider_sha256: z.string().regex(/^[0-9a-f]{64}$/),
  expires_at: z.string().datetime(),
  entries: z.array(z.unknown()).min(1).max(2048),
});
export const PROJECT_LIBRARY_BYTES = 2 * 1024 * 1024;

export async function readLibraryBytes(file: string) {
  const fd = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = await fd.stat();
    if (!stat.isFile() || stat.size > PROJECT_LIBRARY_BYTES || stat.size < 1) return null;
    const bytes = Buffer.alloc(stat.size + 1);
    const { bytesRead } = await fd.read(bytes, 0, bytes.length, 0);
    if (bytesRead !== stat.size) return null;
    return bytes.subarray(0, bytesRead);
  } finally {
    await fd.close();
  }
}

export async function projectLibrary(
  dir: string, tenantId: string, app: AppRunClient,
  record: unknown, stillCurrent: () => Promise<boolean>,
): Promise<{ resolveStudioLibrary: ResolveLibrary; fetchImpl: typeof fetch } | undefined> {
  try {
    if (!app.forTurn || !record || typeof record !== "object" || !("updated_at" in record) ||
        typeof record.updated_at !== "string" || !record.updated_at) return;
    const file = join(dir, "studio-library", tenantBase(tenantId) + ".json");
    const digest = createHash("sha256").update(JSON.stringify(record)).digest("hex");
    const load = async () => {
      const bytes = await readLibraryBytes(file);
      if (!bytes) return null;
      const pack = ProjectLibraryPack.parse(JSON.parse(bytes.toString("utf8")));
      return pack && pack.tenant_id === tenantId && pack.provider_sha256 === digest &&
        Date.parse(pack.expires_at) > Date.now() ? pack : null;
    };
    if (!await load()) return;
    const resolve: ResolveLibrary = async authority => {
      if (authority.tenantId !== tenantId) return null;
      // The app rechecks active turn, actor membership and the pinned project
      // on every call. Never trust a cached or model-provided drawing summary.
      const state = await app.forTurn?.(authority).getProjectDrawingState?.();
      if (!state || !await stillCurrent()) return null;
      const pack = await load();
      if (!pack || state.binding.organization_id !== pack.organization_id ||
          !pack.project_ids.includes(state.binding.project_id)) return null;
      return { ...authority, projectIds: [state.binding.project_id],
        pack: { ownerTenantId: tenantId, entries: pack.entries } };
    };
    // A Responses continuation repeats earlier tool outputs and model text.
    // Pin the first authorization for this turn and recheck before every send,
    // including retries. Never forward even a summary after a grant change.
    let pinned: { authority: LibraryAuthority; digest: string } | undefined;
    const fingerprint = (grant: unknown) => createHash("sha256").update(JSON.stringify(grant)).digest("hex");
    return {
      async resolveStudioLibrary(authority) {
        const grant = await resolve(authority);
        if (grant && !pinned) pinned = { authority: { ...authority }, digest: fingerprint(grant) };
        return grant && fingerprint(grant) === pinned?.digest ? grant : null;
      },
      async fetchImpl(url, init) {
        if (pinned) {
          const current = await resolve(pinned.authority).catch(() => null);
          if (!current || fingerprint(current) !== pinned.digest) {
            return new Response(null, { status: 403 });
          }
        }
        return fetch(url, init);
      },
    };
  } catch {
    // Absent or invalid opt-in leaves ordinary public discovery available.
    return;
  }
}
