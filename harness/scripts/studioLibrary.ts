// Server administrator only. Run with the harness grant volume and environment.
// node dist/scripts/studioLibrary.js review TENANT < draft.json
// node dist/scripts/studioLibrary.js publish TENANT REVIEW_DIGEST < draft.json
// node dist/scripts/studioLibrary.js status TENANT
// node dist/scripts/studioLibrary.js withdraw TENANT INSTALLED_DIGEST
// The reviewed draft uses studio.project-library.v1 without provider_sha256.
// An entry may omit its digest. A supplied digest must match. Only publish
// approved internal references suitable for the named provider and projects.
import { createHash, randomUUID } from "node:crypto";
import { lstat, mkdir, open, rename, unlink } from "node:fs/promises";
import { join } from "node:path";
import { canonicalDigest, forScope } from "../src/agent/library/registry.js";
import { readLibraryBytes, ProjectLibraryPack, PROJECT_LIBRARY_BYTES } from "../src/ports/impl/projectLibrary.js";
import { deploymentProviderOverride, FileTenantProviderStore, tenantBase } from "../src/ports/impl/tenantProviderStore.js";

const hash = (bytes: string | Buffer) => createHash("sha256").update(bytes).digest("hex");
const missing = (err: unknown) => (err as NodeJS.ErrnoException)?.code === "ENOENT";
class Refused extends Error {}

async function draft(tenant: string, dir: string) {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of process.stdin) {
    size += chunk.length;
    if (size > PROJECT_LIBRARY_BYTES) throw new Refused("Draft exceeds the pack limit.");
    chunks.push(chunk);
  }
  const input = ProjectLibraryPack.omit({ provider_sha256: true }).parse(
    JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks))));
  if (input.tenant_id !== tenant || Date.parse(input.expires_at) <= Date.now() ||
      new Set(input.project_ids).size !== input.project_ids.length) throw new Refused("Check tenant, expiry and projects.");
  const entries = input.entries.map(entry => {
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

async function main() {
  const [command, name, expected, ...extra] = process.argv.slice(2);
  const dir = process.env.LEAF_GRANTS_DIR;
  const write = command === "publish" || command === "withdraw";
  if (!dir || !name || extra.length || (write ? !expected?.match(/^[a-f0-9]{64}$/) :
      expected !== undefined || (command !== "review" && command !== "status")))
    throw new Refused("Set LEAF_GRANTS_DIR and use review, publish, status or withdraw with a tenant and required digest.");
  const tenant = tenantBase(name);
  const folder = join(dir, "studio-library");
  const file = join(folder, tenant + ".json");
  const parent = await lstat(folder).catch(err => { if (!missing(err)) throw err; });
  if (parent && !parent.isDirectory()) throw new Refused("Invalid grant directory.");
  const prior = await installed(file);
  if (command === "status") return { installed: prior };
  const candidate = command === "withdraw" ? null : await draft(tenant, dir);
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

main().then(result => console.log(JSON.stringify(result))).catch(err => {
  console.error(err instanceof Refused ? err.message : "Library operation failed. Check the draft, provider and grant directory.");
  process.exitCode = 1;
});
