// STRANGLER SHIM (mushy-code extraction, 2026-08-06): the vendored base class
// lives under harness/src/vendor/mushy-author/ports/fakes/fakeTenantRepo.ts and
// stays synced by scripts/sync-mushy-code.py. This wrapper preserves the exact
// exported API while materializing one read-only template git repo per fixture
// directory and copying it into each test's isolated temp directory instead of
// spawning 3-6 git init/add/commit/push subprocesses on every test case.
import { execFileSync } from "node:child_process";
import { cpSync, mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import type { HarnessIdentity, TenantBareRepo, TenantRepo } from "../index.js";
import { FakeTenantRepoProvider as VendorFakeTenantRepoProvider } from "../../vendor/mushy-author/ports/fakes/fakeTenantRepo.js";

const SEED_IDENTITY: HarnessIdentity = {
  name: "fixture-seed",
  email: "seed@fixture.local",
};

function git(cwd: string, args: string[], identity?: HarnessIdentity): string {
  const base = [
    // A background maintenance.lock can disappear while cpSync copies the seed.
    "-c", "maintenance.auto=false",
    "-c", "gc.auto=0",
    "-c",
    "core.autocrlf=false",
    "-c",
    `user.name=${identity?.name ?? SEED_IDENTITY.name}`,
    "-c",
    `user.email=${identity?.email ?? SEED_IDENTITY.email}`,
  ];
  return execFileSync("git", [...base, ...args], {
    cwd,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

class CachedFakeTenantRepo implements TenantRepo {
  constructor(readonly dir: string) {}

  async commit(message: string, identity: HarnessIdentity): Promise<{ commit: string }> {
    git(this.dir, ["add", "-A"], identity);
    git(this.dir, ["commit", "-m", message, `--author=${identity.name} <${identity.email}>`], identity);
    const commit = git(this.dir, ["rev-parse", "HEAD"]).trim();
    return { commit };
  }
}

const checkoutTemplates = new Map<string, string>();
const bareTemplates = new Map<string, string>();
const templateRoots: string[] = [];
let exitCleanupRegistered = false;

function registerTemplateRoot(root: string): void {
  templateRoots.push(root);
  if (exitCleanupRegistered) return;
  exitCleanupRegistered = true;
  process.once("exit", () => {
    for (const dir of templateRoots) {
      try { rmSync(dir, { recursive: true, force: true }); } catch { /* best-effort cleanup */ }
    }
  });
}

function getCheckoutTemplate(fixtureDir: string): string {
  const existing = checkoutTemplates.get(fixtureDir);
  if (existing) return existing;
  const dir = mkdtempSync(join(tmpdir(), "leaf-tenant-tpl-work-"));
  registerTemplateRoot(dir);
  cpSync(fixtureDir, dir, { recursive: true });
  git(dir, ["init", "-q"]);
  git(dir, ["add", "-A"]);
  git(dir, ["commit", "-q", "-m", "seed: pristine tenant fixture", `--author=${SEED_IDENTITY.name} <${SEED_IDENTITY.email}>`]);
  checkoutTemplates.set(fixtureDir, dir);
  return dir;
}

function getBareTemplate(fixtureDir: string): string {
  const existing = bareTemplates.get(fixtureDir);
  if (existing) return existing;
  const root = mkdtempSync(join(tmpdir(), "leaf-tenant-tpl-bare-"));
  registerTemplateRoot(root);
  const seed = join(root, "seed");
  const dir = join(root, "tenant.git");
  mkdirSync(seed, { recursive: true });
  cpSync(getCheckoutTemplate(fixtureDir), seed, { recursive: true });
  git(root, ["init", "-q", "--bare", dir]);
  git(seed, ["remote", "add", "origin", dir]);
  git(seed, ["push", "-q", "origin", "HEAD:refs/heads/main"]);
  rmSync(seed, { recursive: true, force: true });
  bareTemplates.set(fixtureDir, dir);
  return dir;
}

export class FakeTenantRepoProvider extends VendorFakeTenantRepoProvider {
  private readonly resolvedFixtureDir: string;
  private readonly cachedBareRepos = new Map<string, TenantBareRepo>();

  constructor(fixtureDir: string) {
    super(fixtureDir);
    this.resolvedFixtureDir = resolve(fixtureDir);
  }

  override async checkout(tenantId: string): Promise<TenantRepo> {
    const dir = mkdtempSync(join(tmpdir(), `leaf-tenant-${tenantId}-`));
    cpSync(getCheckoutTemplate(this.resolvedFixtureDir), dir, { recursive: true });
    const repo = new CachedFakeTenantRepo(dir);
    this.lastCheckout = repo;
    this.checkouts.push(repo);
    return repo;
  }

  override async bare(tenantId: string): Promise<TenantBareRepo> {
    const existing = this.cachedBareRepos.get(tenantId);
    if (existing) return existing;
    const root = mkdtempSync(join(tmpdir(), `leaf-tenant-bare-${tenantId}-`));
    const dir = join(root, "tenant.git");
    cpSync(getBareTemplate(this.resolvedFixtureDir), dir, { recursive: true });
    const repo = { dir };
    this.cachedBareRepos.set(tenantId, repo);
    return repo;
  }
}
