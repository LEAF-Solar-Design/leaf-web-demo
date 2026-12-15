import { createHash, randomUUID } from "node:crypto";
import { lstat, mkdir, open, rename, unlink } from "node:fs/promises";
import { join } from "node:path";
import { z } from "zod";
import { canonicalDigest, forScope, standardTemplates } from "../../agent/library/registry.js";
import { readLibraryBytes, ProjectLibraryPack, PROJECT_LIBRARY_BYTES } from "./projectLibrary.js";
import { deploymentProviderOverride, FileTenantProviderStore, tenantBase } from "./tenantProviderStore.js";

const hash = (bytes: string | Buffer) => createHash("sha256").update(bytes).digest("hex");
const missing = (err: unknown) => (err as NodeJS.ErrnoException)?.code === "ENOENT";
export class Refused extends Error {}

const Standard = z.strictObject({
  schema: z.literal("studio.project-standard.v1"),
  project: z.string().uuid(),
  component: z.string().max(160),
  title: z.string().trim().min(1).max(64),
  rule: z.string().trim().min(1).max(240),
  version: z.string().regex(/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/),
});

// Pin the component as a reference. Never inherit its executable permissions,
// native verification, samples or implementation ownership.
function expandStandard(raw: unknown, refs: Map<string, string[]>) {
  if (!raw || typeof raw !== "object" || !("schema" in raw) || raw.schema !== "studio.project-standard.v1") return raw;
  const standard = Standard.parse(raw);
  const { project, component, title, rule, version } = standard;
  const hosts = refs.get(component);
  if (!hosts) throw new Refused("Choose an active component.");
  const source = JSON.stringify(standard);
  const digest = hash(source);
  const [id, range] = component.split("@");
  return {
    schema: "leaf.library-entry.v1", version, status: "active", kind: "asset",
    id: "standard." + hash(JSON.stringify([project, component, title])).slice(0, 24),
    visibility: "project:" + project, owner: "team:workspace", title, purpose: rule,
    guidance: [rule], avoid_when: ["Outside this project or when the referenced component is unavailable."],
    dependencies: [{ id, range }], examples: [{ args: { component }, note: rule }],
    ports: { inputs: [], outputs: [] }, hosts: [...new Set(["studio", ...hosts])].map(host => ({ host, status: "implemented" })),
    permissions: [], side_effects: { drawing: "none", network: "none", files: "none" },
    undo: { mode: "not-needed", verified_on: "none" }, cost: { class: "instant" },
    verification: { state: "implemented-unverified" },
    license: { spdx: "LicenseRef-Workspace-Private", redistribution: "reference-only" },
    sources: [{ repo: "tenant", revision: digest.slice(0, 40), target: "studio",
      files: [{ path: "standard.json", bytes: Buffer.byteLength(source), sha256: "sha256:" + digest }] }],
  };
}

async function draft(tenant: string, dir: string, value: unknown) {
  const input = ProjectLibraryPack.omit({ provider_sha256: true }).parse(value);
  if (input.tenant_id !== tenant || Date.parse(input.expires_at) <= Date.now() ||
      new Set(input.project_ids).size !== input.project_ids.length) throw new Refused("Check tenant, expiry and projects.");
  const refs = new Map(standardTemplates().map(t => [t.ref, t.hosts]));
  const entries = input.entries.map(raw => {
    const entry = expandStandard(raw, refs);
    const digest = canonicalDigest(entry);
    const record = entry as Record<string, unknown>;
    if ("digest" in record && record.digest !== digest) throw new Refused("Entry digest mismatch.");
    return { ...record, digest };
  });
  forScope({ tenantId: tenant, projectIds: input.project_ids }, { ownerTenantId: tenant, entries }, counts => {
    if (counts.excluded_integrity || counts.excluded_scope) throw new Refused("Check entry integrity, scope and duplicates.");
  });
  const provider = await new FileTenantProviderStore(dir).get(tenant);
  if (!provider || typeof provider !== "object" || !("updated_at" in provider) ||
      typeof provider.updated_at !== "string" || !provider.updated_at)
    throw new Refused("A saved provider revision is required.");
  const target = deploymentProviderOverride(provider, process.env);
  if (target.provider !== "openai_compatible")
    throw new Refused("A saved compatible provider revision is required.");
  const pack = ProjectLibraryPack.parse({ ...input, entries, provider_sha256: hash(JSON.stringify(provider)) });
  const bytes = JSON.stringify(pack) + "\n";
  if (Buffer.byteLength(bytes) > PROJECT_LIBRARY_BYTES) throw new Refused("Pack exceeds the size limit.");
  return { bytes, pack, host: new URL(target.base_url).host, model: target.model };
}

async function installed(file: string) {
  try {
    if (!(await lstat(file)).isFile()) throw new Refused("Unexpected installed file.");
    const bytes = await readLibraryBytes(file);
    if (!bytes) throw new Refused("Unreadable installed pack.");
    return hash(bytes);
  } catch (err) {
    if (missing(err)) return null;
    throw err;
  }
}

export async function administerLibrary(dir: string, name: string, command: string,
  expected: string | undefined, value: unknown) {
  const write = command === "publish" || command === "withdraw";
  if (!dir || !name || (write ? !expected?.match(/^[a-f0-9]{64}$/) :
      expected !== undefined || (command !== "review" && command !== "status")))
    throw new Refused("Set LEAF_GRANTS_DIR and use review, publish, status or withdraw with a tenant and required digest.");
  const tenant = tenantBase(name);
  const folder = join(dir, "studio-library");
  const file = join(folder, tenant + ".json");
  const parent = await lstat(folder).catch(err => { if (!missing(err)) throw err; });
  if (parent && !parent.isDirectory()) throw new Refused("Invalid grant directory.");
  const prior = await installed(file);
  if (command === "status") return { installed: prior, templates: standardTemplates() };
  const candidate = command === "withdraw" ? null : await draft(tenant, dir, value);
  if (candidate && prior) {
    const bytes = await readLibraryBytes(file);
    if (!bytes || hash(bytes) !== prior) throw new Refused("Installed pack changed.");
    const old = ProjectLibraryPack.parse(JSON.parse(bytes.toString("utf8")));
    if (old.organization_id !== candidate.pack.organization_id || old.tenant_id !== tenant)
      throw new Refused("Cannot replace another organization's pack.");
    const versions = new Map(old.entries.map(entry => {
      const e = entry as Record<string, unknown>;
      return [JSON.stringify([e.id, e.version]), canonicalDigest(e)];
    }));
    for (const entry of candidate.pack.entries) {
      const e = entry as Record<string, unknown>;
      const digest = versions.get(JSON.stringify([e.id, e.version]));
      if (digest && digest !== e.digest) throw new Refused("Use a new version for a changed entry.");
    }
  }
  const review = candidate ? hash(JSON.stringify([tenant, prior, hash(candidate.bytes)])) : prior;
  if (command === "review" && candidate) {
    const { entries, ...scope } = candidate.pack;
    return { review, installed: prior, scope, entries: entries.length, host: candidate.host, model: candidate.model };
  }
  if (!write || !review || review !== expected) throw new Refused("Review or installed digest changed.");
  if (command === "publish") await mkdir(folder, { mode: 0o700 }).catch(err => {
    if (err.code !== "EEXIST") throw err;
  });
  const lock = file + ".lock";
  const guard = await open(lock, "wx", 0o600);
  try {
    if (await installed(file) !== prior) throw new Refused("Concurrent publication. Review again.");
    if (!candidate) {
      await unlink(file);
      return { withdrawn: prior };
    }
    const temp = file + "." + randomUUID();
    const handle = await open(temp, "wx", 0o600);
    try {
      try { await handle.writeFile(candidate.bytes); await handle.sync(); }
      finally { await handle.close(); }
      const current = await new FileTenantProviderStore(dir).get(tenant);
      if (hash(JSON.stringify(current)) !== candidate.pack.provider_sha256 || Date.parse(candidate.pack.expires_at) <= Date.now())
        throw new Refused("Provider or expiry changed. Review again.");
      await rename(temp, file);
    } catch (err) {
      await unlink(temp).catch(() => {});
      throw err;
    }
    const digest = hash(candidate.bytes);
    if (await installed(file) !== digest) throw new Refused("Published pack readback failed. Check status.");
    return { installed: digest, previous: prior };
  } finally { await guard.close(); await unlink(lock); }
}
