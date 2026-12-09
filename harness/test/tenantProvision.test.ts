/**
 * TenantRepoProviderImpl auto-provision (wave 4).
 *
 * A brand-new tenant's mushy repo is materialized from the pristine fixture on first
 * checkout (copy + ensure __pycache__ .gitignore + git init + ONE seed commit). Later
 * checkouts backfill absent registry-declared fixture entries in one commit. Tenant files are never
 * clobbered. commit() still works (its Windows spawn-pressure retry is intact).
 */

import { execFileSync, spawnSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TenantRepoProviderImpl } from "../src/ports/impl/tenantRepoProvider.js";
import { HARNESS_IDENTITY } from "../src/registry/registerTool.js";
import { withLocalGitTrust } from "../src/vendor/mushy-author/ports/impl/tenantRepoProvider.js";
import type { PgTenantRepoLeaseCoordinator } from "../src/ports/impl/tenantRepoProvider.js";
import type { ForgeRemoteAuthority } from "../src/vendor/mushy-author/ports/impl/forgeRemoteAuthority.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const FIXTURE = join(HERE, "fixtures", "tenant-repo");

/**
 * The provider used to grant safe.directory trust by writing the USER'S GLOBAL
 * git config, and this helper silently inherited that side effect. It now
 * scopes trust to its own children via GIT_CONFIG_* env vars instead, which is
 * the safer behaviour (no ~/.gitconfig mutation) but means an independent git
 * call like this one is correctly NOT trusted. These tests deliberately create
 * dubious-ownership repos, so the helper opts itself in the same command-scoped
 * way rather than reaching for --global.
 */
function git(dir: string, args: string[]): string {
  return execFileSync("git", ["-c", "core.autocrlf=false", "-c", "core.eol=lf", "-C", dir, ...args], {
    encoding: "utf8",
    env: {
      ...process.env,
      GIT_CONFIG_COUNT: "1",
      GIT_CONFIG_KEY_0: "safe.directory",
      GIT_CONFIG_VALUE_0: "*",
    },
  });
}

function provider(base: string) {
  return new TenantRepoProviderImpl({
    locator: { async repoRef(tenantId: string) { return join(base, tenantId); } },
    inPlace: true,
    autoProvisionFrom: FIXTURE,
  });
}

function providerWithBareBase(base: string, bareBase: string) {
  return new TenantRepoProviderImpl({
    locator: { async repoRef(tenantId: string) { return join(base, tenantId); } },
    inPlace: true,
    autoProvisionFrom: FIXTURE,
    bareBase,
  });
}

describe("TenantRepoProviderImpl auto-provision", () => {
  let base: string;
  let previousGlobalConfig: string | undefined;

  beforeEach(() => {
    base = mkdtempSync(join(tmpdir(), "leaf-tenants-"));
    previousGlobalConfig = process.env.GIT_CONFIG_GLOBAL;
    process.env.GIT_CONFIG_GLOBAL = join(base, "test.gitconfig");
  });
  afterEach(() => {
    vi.restoreAllMocks();
    if (previousGlobalConfig === undefined) delete process.env.GIT_CONFIG_GLOBAL;
    else process.env.GIT_CONFIG_GLOBAL = previousGlobalConfig;
    rmSync(base, { recursive: true, force: true });
  });

  let olderTenantTpl: { root: string; fixture: string; dir: string; tool: string; body: string; registry: string; original: string } | null = null;
  afterAll(() => {
    if (olderTenantTpl) {
      rmSync(olderTenantTpl.root, { recursive: true, force: true });
      olderTenantTpl = null;
    }
  });
  async function olderTenant() {
    if (!olderTenantTpl) {
      const tplRoot = mkdtempSync(join(tmpdir(), "leaf-older-tenant-tpl-"));
      const tplFixture = join(tplRoot, "new-fixture");
      cpSync(FIXTURE, tplFixture, { recursive: true });
      const tool = "tools/count-by-layer/tool.py";
      const body = "def run(args):\n    return {'count': 0}\n";
      mkdirSync(dirname(join(tplFixture, tool)), { recursive: true });
      writeFileSync(join(tplFixture, tool), body);
      mkdirSync(join(tplFixture, "tools", "tenant-authored"), { recursive: true });
      writeFileSync(join(tplFixture, "tools", "tenant-authored", "tool.py"), "fixture default\n");
      const tplDir = join(tplRoot, "older");
      cpSync(tplFixture, tplDir, { recursive: true });
      rmSync(join(tplDir, tool));
      const registry = JSON.stringify({ tools: [
        { name: "count-by-layer", entry: tool, description: "tenant-edited description" },
        { name: "tenant-authored", entry: "tools/tenant-authored/tool.py" },
      ] });
      writeFileSync(join(tplDir, "registry.json"), registry);
      mkdirSync(join(tplDir, "tools", "tenant-authored"), { recursive: true });
      writeFileSync(join(tplDir, "tools", "tenant-authored", "tool.py"), "tenant code\n");
      git(tplDir, ["init", "-q", "-b", "main"]);
      // Provider-owned Git children must use the same bytes as the test helper.
      git(tplDir, ["config", "core.autocrlf", "false"]);
      git(tplDir, ["config", "core.eol", "lf"]);
      git(tplDir, ["add", "-A"]);
      git(tplDir, ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "older fixture"]);
      olderTenantTpl = { root: tplRoot, fixture: tplFixture, dir: tplDir, tool, body, registry, original: git(tplDir, ["rev-parse", "main"]).trim() };
    }
    const fixture = join(base, "new-fixture");
    const dir = join(base, "older");
    cpSync(olderTenantTpl.fixture, fixture, { recursive: true });
    cpSync(olderTenantTpl.dir, dir, { recursive: true });
    return { fixture, tool: olderTenantTpl.tool, body: olderTenantTpl.body, dir, registry: olderTenantTpl.registry, original: olderTenantTpl.original };
  }

  it.each(["checkout", "bare"] as const)("backfills an older tenant once through %s without changing tenant files", async operation => {
    const f = await olderTenant();
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture,
      bareBase: join(base, "bare"), lease: false,
    });
    const opened = await p[operation]("older");
    const main = git(opened.dir, ["rev-parse", "main"]).trim();
    expect(git(opened.dir, ["rev-list", "--count", `${f.original}..main`]).trim()).toBe("1");
    expect(git(opened.dir, ["diff", "--name-status", f.original, "main"]).trim()).toBe(`A\t${f.tool}`);
    expect(git(opened.dir, ["show", `main:${f.tool}`])).toBe(f.body);
    expect(git(opened.dir, ["show", "main:registry.json"])).toBe(f.registry);
    expect(git(opened.dir, ["show", "main:tools/tenant-authored/tool.py"])).toBe("tenant code\n");
    expect(git(opened.dir, ["log", "-1", "--format=%an <%ae>"]).trim())
      .toBe(`${HARNESS_IDENTITY.name} <${HARNESS_IDENTITY.email}>`);
    expect(git(opened.dir, ["log", "-1", "--format=%B"])).toContain("fixture backfill");
    expect(git(opened.dir, ["log", "-1", "--format=%B"])).toContain("pinned snapshot");
    if (operation === "checkout") {
      expect(readFileSync(join(f.dir, f.tool), "utf8")).toBe(f.body);
      expect(git(f.dir, ["status", "--porcelain"])).toBe("");
    }
    await p[operation]("older");
    expect(git(opened.dir, ["rev-parse", "main"]).trim()).toBe(main);
  });

  it.each(["checkout", "bare"] as const)("does not restore a tool removed from the tenant registry through %s", async operation => {
    const f = await olderTenant();
    writeFileSync(join(f.dir, "registry.json"), JSON.stringify({ tools: [
      { name: "tenant-authored", entry: "tools/tenant-authored/tool.py" },
    ] }));
    rmSync(dirname(join(f.dir, f.tool)), { recursive: true });
    git(f.dir, ["add", "-A"]);
    git(f.dir, ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "remove tool"]);
    const removed = git(f.dir, ["rev-parse", "main"]);
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture,
      bareBase: join(base, "bare"), lease: false,
    });
    const opened = await p[operation]("older");
    await p[operation]("older");
    expect(git(opened.dir, ["rev-parse", "main"])).toBe(removed);
    expect(git(opened.dir, ["ls-tree", "-r", "--name-only", "main", "--", f.tool])).toBe("");
    expect(existsSync(join(f.dir, f.tool))).toBe(false);
  });

  it("does not backfill fixture files absent from the tenant registry", async () => {
    const f = await olderTenant();
    writeFileSync(join(f.fixture, "README.md"), "new starter documentation\n");
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, lease: false,
    });
    await p.checkout("older");
    expect(git(f.dir, ["diff", "--name-status", f.original, "main"]).trim()).toBe(`A\t${f.tool}`);
    expect(existsSync(join(f.dir, "README.md"))).toBe(false);
    const main = git(f.dir, ["rev-parse", "main"]);
    await p.checkout("older");
    expect(git(f.dir, ["rev-parse", "main"])).toBe(main);
  });

  it("ignores traversal, absolute and backslash registry entry paths", async () => {
    const f = await olderTenant();
    writeFileSync(join(f.dir, "registry.json"), JSON.stringify({ tools: [
      { name: "traversal", entry: `../new-fixture/${f.tool}` },
      { name: "absolute", entry: join(f.fixture, f.tool) },
      { name: "windows-absolute", entry: "C:/tools/count-by-layer/tool.py" },
      { name: "backslash", entry: "tools\\count-by-layer\\tool.py" },
    ] }));
    git(f.dir, ["add", "registry.json"]);
    git(f.dir, ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "unsafe entries"]);
    const original = git(f.dir, ["rev-parse", "main"]);
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, lease: false,
    });
    await p.checkout("older");
    expect(git(f.dir, ["rev-parse", "main"])).toBe(original);
    expect(existsSync(join(f.dir, f.tool))).toBe(false);
  });

  it("ignores entry files reached through a fixture directory symlink outside the fixture", async () => {
    const f = await olderTenant();
    const outside = join(base, "outside-fixture");
    mkdirSync(outside);
    writeFileSync(join(outside, "tool.py"), "outside fixture\n");
    symlinkSync(outside, join(f.fixture, "tools", "escaped"), process.platform === "win32" ? "junction" : "dir");
    const registry = JSON.parse(f.registry);
    registry.tools.push({ name: "escaped", entry: "tools/escaped/tool.py" });
    writeFileSync(join(f.dir, "registry.json"), JSON.stringify(registry));
    git(f.dir, ["add", "registry.json"]);
    git(f.dir, ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "escaped entry"]);
    const original = git(f.dir, ["rev-parse", "main"]).trim();
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, lease: false,
    });
    await p.checkout("older");
    expect(git(f.dir, ["diff", "--name-status", original, "main"]).trim()).toBe(`A\t${f.tool}`);
    expect(existsSync(join(f.dir, "tools", "escaped"))).toBe(false);
  });

  it.each(["absent", "unparseable"])("logs once and skips backfill when the committed registry is %s", async state => {
    const f = await olderTenant();
    if (state === "absent") rmSync(join(f.dir, "registry.json"));
    else writeFileSync(join(f.dir, "registry.json"), "invalid JSON");
    git(f.dir, ["add", "-A"]);
    git(f.dir, ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "broken registry"]);
    const original = git(f.dir, ["rev-parse", "main"]);
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, lease: false,
    });
    expect((await p.checkout("older")).dir).toBe(f.dir);
    expect(git(f.dir, ["rev-parse", "main"])).toBe(original);
    expect(existsSync(join(f.dir, f.tool))).toBe(false);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith("[harness] tenant fixture backfill failed:", "older", expect.any(String));
  });

  it("backfills canonical bare main without rewinding it from the older seed worktree", async () => {
    const f = await olderTenant();
    const bareBase = join(base, "bare");
    mkdirSync(bareBase);
    const bareDir = join(bareBase, "older.git");
    git(base, ["clone", "--bare", f.dir, bareDir]);
    writeFileSync(join(f.dir, "published.txt"), "published\n");
    git(f.dir, ["add", "published.txt"]);
    git(f.dir, ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "published"]);
    const published = git(f.dir, ["rev-parse", "main"]).trim();
    git(bareDir, ["fetch", f.dir, "main:main"]);
    git(f.dir, ["reset", "--hard", f.original]);
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, bareBase, lease: false,
    });
    await p.bare("older");
    expect(git(bareDir, ["rev-parse", "main^"]).trim()).toBe(published);
    expect(git(bareDir, ["show", "main:published.txt"])).toBe("published\n");
    expect(git(f.dir, ["rev-parse", "main"]).trim()).toBe(f.original);
    const main = git(bareDir, ["rev-parse", "main"]);
    await p.bare("older");
    expect(git(bareDir, ["rev-parse", "main"])).toBe(main);
  });

  it("preserves unstaged registry edits and staged tenant code during checkout backfill", async () => {
    const f = await olderTenant();
    const registry = JSON.stringify({ tools: [{ name: "uncommitted tenant edit" }] });
    writeFileSync(join(f.dir, "registry.json"), registry);
    const tool = "tools/tenant-authored/tool.py";
    writeFileSync(join(f.dir, tool), "staged tenant code\n");
    git(f.dir, ["add", tool]);
    const staged = git(f.dir, ["diff", "--cached"]);
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, lease: false,
    });
    await p.checkout("older");
    expect(readFileSync(join(f.dir, f.tool), "utf8")).toBe(f.body);
    expect(readFileSync(join(f.dir, "registry.json"), "utf8")).toBe(registry);
    expect(readFileSync(join(f.dir, tool), "utf8")).toBe("staged tenant code\n");
    expect(git(f.dir, ["diff", "--cached"])).toBe(staged);
    expect(git(f.dir, ["diff", "--name-status", f.original, "main"]).trim()).toBe(`A\t${f.tool}`);
  });

  it("commits the backfill inside the existing tenant lease", async () => {
    const f = await olderTenant();
    const bareBase = join(base, "bare");
    mkdirSync(bareBase);
    const bareDir = join(bareBase, "older.git");
    git(base, ["clone", "--bare", f.dir, bareDir]);
    let acquisitions = 0;
    let fencedCommits = 0;
    const lease = {
      async withLease<T>(tenantId: string, action: (lease: object) => Promise<T>) {
        acquisitions++;
        return action({ tenantId, lost: false, repoDirs: new Set<string>() });
      },
      async runFenced<T>(_lease: object, action: () => Promise<T>) {
        const before = git(bareDir, ["rev-parse", "main"]);
        const result = await action();
        if (git(bareDir, ["rev-parse", "main"]) !== before) fencedCommits++;
        return result;
      },
    } as unknown as PgTenantRepoLeaseCoordinator;
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, bareBase, lease,
    });
    await p.withTenantReadLease("older", async () => {
      await p.bare("older");
      await p.bare("older");
    });
    expect(acquisitions).toBe(1);
    expect(fencedCommits).toBe(1);
    expect(git(bareDir, ["show", `main:${f.tool}`])).toBe(f.body);
  });

  it("logs backfill failures and still returns the tenant checkout", async () => {
    const f = await olderTenant();
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: join(base, "missing-fixture"), lease: false,
    });
    expect((await p.checkout("older")).dir).toBe(f.dir);
    expect(git(f.dir, ["rev-parse", "main"]).trim()).toBe(f.original);
    expect(log).toHaveBeenCalledWith("[harness] tenant fixture backfill failed:", "older", expect.any(String));
  });

  it("does not overwrite an ignored tenant file absent from main", async () => {
    const f = await olderTenant();
    writeFileSync(join(f.dir, ".git", "info", "exclude"), `${f.tool}\n`);
    writeFileSync(join(f.dir, f.tool), "tenant's ignored implementation\n");
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, lease: false,
    });
    expect((await p.checkout("older")).dir).toBe(f.dir);
    expect(readFileSync(join(f.dir, f.tool), "utf8")).toBe("tenant's ignored implementation\n");
    expect(git(f.dir, ["rev-parse", "main"]).trim()).toBe(f.original);
    expect(log).toHaveBeenCalled();
  });

  it("skips fixture backfill for a Forge tenant", async () => {
    const f = await olderTenant();
    const lease = {
      async withLease<T>(tenantId: string, action: (lease: object) => Promise<T>) {
        return action({ tenantId, lost: false, repoDirs: new Set<string>() });
      },
      async runFenced<T>(_lease: object, action: () => Promise<T>) { return action(); },
    } as unknown as PgTenantRepoLeaseCoordinator;
    const authority = {
      canonicalRemote: vi.fn(async () => f.dir),
      initialize: vi.fn(async (_tenant: string, dir: string) => { git(base, ["clone", "--bare", f.dir, dir]); }),
      bind: () => ({}),
    } as unknown as ForgeRemoteAuthority;
    const p = new TenantRepoProviderImpl({
      locator: { async repoRef() { return f.dir; } },
      inPlace: true, autoProvisionFrom: f.fixture, bareBase: join(base, "forge"),
      remoteAuthority: authority, isRemoteTenant: () => true, lease,
    });
    await p.withTenantReadLease("older", async () => {
      const bare = await p.bare("older");
      expect(git(bare.dir, ["rev-parse", "main"]).trim()).toBe(f.original);
      await p.bare("older");
      expect(git(bare.dir, ["rev-parse", "main"]).trim()).toBe(f.original);
    });
    expect(git(f.dir, ["rev-parse", "main"]).trim()).toBe(f.original);
  });

  it("provisions a brand-new tenant repo from the fixture on first checkout", async () => {
    const repo = await provider(base).checkout("brand-new");
    const dir = join(base, "brand-new");

    expect(repo.dir).toBe(dir);
    expect(existsSync(join(dir, "registry.json"))).toBe(true);
    expect(existsSync(join(dir, ".git"))).toBe(true);

    // the __pycache__ .gitignore is present
    const gi = readFileSync(join(dir, ".gitignore"), "utf8");
    expect(gi.split(/\r?\n/).some((l) => l.trim() === "__pycache__/")).toBe(true);

    // EXACTLY one seed commit
    const log = git(dir, ["log", "--oneline"]).split("\n").filter((l) => l.trim().length > 0);
    expect(log).toHaveLength(1);
    expect(git(dir, ["log", "-1", "--format=%s"]).trim()).toBe("seed: provision tenant repo");
  });

  it("provisions when Git treats the tenant directory as owned by another user", async () => {
    const previousOwnerTest = process.env.GIT_TEST_ASSUME_DIFFERENT_OWNER;
    process.env.GIT_TEST_ASSUME_DIFFERENT_OWNER = "1";
    try {
      const p = provider(base);
      const repo = await p.checkout("different-owner");
      expect(repo.dir).toBe(join(base, "different-owner"));
      expect(existsSync(join(repo.dir, ".git"))).toBe(true);
      const bare = await p.bare("different-owner");
      expect(git(bare.dir, ["show-ref", "--verify", "refs/heads/main"]).trim()).toContain("refs/heads/main");
    } finally {
      if (previousOwnerTest === undefined) delete process.env.GIT_TEST_ASSUME_DIFFERENT_OWNER;
      else process.env.GIT_TEST_ASSUME_DIFFERENT_OWNER = previousOwnerTest;
    }
  });

  it("recovers an interrupted provision and refreshes an existing empty bare clone", async () => {
    const dir = join(base, "interrupted");
    const bareBase = join(base, "tenant-git");
    const bareDir = join(bareBase, "interrupted.git");
    mkdirSync(dir, { recursive: true });
    mkdirSync(bareBase, { recursive: true });
    writeFileSync(
      join(dir, "registry.json"),
      JSON.stringify({ tools: [{ name: "preserved-tool" }] }),
      "utf8",
    );
    writeFileSync(join(dir, "preserved.txt"), "keep me", "utf8");
    git(dir, ["init", "-q", "-b", "main"]);
    git(bareBase, ["clone", "--bare", dir, bareDir]);

    const bare = await providerWithBareBase(base, bareBase).bare("interrupted");

    expect(git(dir, ["show-ref", "--verify", "refs/heads/main"]).trim())
      .toContain("refs/heads/main");
    expect(git(bare.dir, ["show-ref", "--verify", "refs/heads/main"]).trim())
      .toContain("refs/heads/main");
    expect(readFileSync(join(dir, "preserved.txt"), "utf8")).toBe("keep me");
    expect(JSON.parse(readFileSync(join(dir, "registry.json"), "utf8")))
      .toEqual({ tools: [{ name: "preserved-tool" }] });
    expect(git(dir, ["log", "--oneline"]).split("\n").filter(Boolean)).toHaveLength(1);
  });

  it("repairs an app-created empty bare repo without origin and preserves private refs", async () => {
    const dir = join(base, "missing-origin");
    const bareBase = join(base, "tenant-git");
    const bareDir = join(bareBase, "missing-origin.git");
    mkdirSync(dir, { recursive: true });
    mkdirSync(bareBase, { recursive: true });
    writeFileSync(join(dir, "registry.json"), JSON.stringify({ tools: [] }), "utf8");
    git(dir, ["init", "-q", "-b", "main"]);
    git(dir, [
      "-c", "user.name=Leaf Harness",
      "-c", "user.email=harness@leaf.local",
      "add", "registry.json",
    ]);
    git(dir, [
      "-c", "user.name=Leaf Harness",
      "-c", "user.email=harness@leaf.local",
      "commit", "-q", "-m", "seed",
    ]);

    git(bareBase, ["init", "-q", "--bare", bareDir]);
    git(bareDir, ["fetch", dir, "main:refs/leaf/changes/preserved"]);
    const privateRef = git(bareDir, ["rev-parse", "refs/leaf/changes/preserved"]).trim();
    expect(git(bareDir, ["remote"]).trim()).toBe("");

    const bare = await providerWithBareBase(base, bareBase).bare("missing-origin");

    expect(git(bare.dir, ["remote", "get-url", "origin"]).trim()).toBe(dir);
    expect(git(bare.dir, ["show-ref", "--verify", "refs/heads/main"]).trim())
      .toContain("refs/heads/main");
    expect(git(bare.dir, ["symbolic-ref", "HEAD"]).trim()).toBe("refs/heads/main");
    expect(git(bare.dir, ["rev-parse", "refs/leaf/changes/preserved"]).trim()).toBe(privateRef);
  });

  it("refuses to rewrite an existing bare origin for another repository", async () => {
    const bareBase = join(base, "tenant-git");
    const bareDir = join(bareBase, "wrong-origin.git");
    const wrongOrigin = join(base, "not-the-tenant-repo");
    mkdirSync(bareBase, { recursive: true });
    git(bareBase, ["init", "-q", "--bare", bareDir]);
    git(bareDir, ["remote", "add", "origin", wrongOrigin]);

    await expect(providerWithBareBase(base, bareBase).bare("wrong-origin"))
      .rejects.toThrow("existing bare origin does not match the canonical tenant repository");
    expect(git(bareDir, ["remote", "get-url", "origin"]).trim()).toBe(wrongOrigin);
    expect(() => git(bareDir, ["show-ref", "--verify", "refs/heads/main"])).toThrow();
    expect(existsSync(join(base, "wrong-origin"))).toBe(false);
  });

  it("does not rewind canonical bare main from the seed worktree on reuse", async () => {
    const bareBase = join(base, "tenant-git");
    const p = providerWithBareBase(base, bareBase);
    const bare = await p.bare("published-main");
    const sourceDir = join(base, "published-main");
    const originalMain = git(bare.dir, ["rev-parse", "refs/heads/main"]).trim();

    writeFileSync(join(sourceDir, "published.txt"), "published\n", "utf8");
    git(sourceDir, ["add", "published.txt"]);
    git(sourceDir, [
      "-c", "user.name=Leaf Harness",
      "-c", "user.email=harness@leaf.local",
      "commit", "-q", "-m", "published",
    ]);
    const published = git(sourceDir, ["rev-parse", "HEAD"]).trim();
    git(bare.dir, ["fetch", sourceDir, "main:refs/leaf/changes/published"]);
    git(bare.dir, ["update-ref", "refs/heads/main", published, originalMain]);
    git(sourceDir, ["reset", "--hard", originalMain]);

    const reopened = await p.bare("published-main");

    expect(git(reopened.dir, ["rev-parse", "refs/heads/main"]).trim()).toBe(published);
    expect(git(sourceDir, ["rev-parse", "refs/heads/main"]).trim()).toBe(originalMain);
  });

  it.each(["bare", "checkout"] as const)("opens a %s clone from an existing foreign-owned tenant repo", async operation => {
    const dir = join(base, "partial");
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "registry.json"), JSON.stringify({ tools: [] }), "utf8");
    git(dir, ["init", "-q", "-b", "main"]);
    git(dir, ["-c", "user.name=Leaf Harness", "-c", "user.email=harness@leaf.local", "add", "registry.json"]);
    git(dir, ["-c", "user.name=Leaf Harness", "-c", "user.email=harness@leaf.local", "commit", "-q", "-m", "seed"]);

    const previousOwnerTest = process.env.GIT_TEST_ASSUME_DIFFERENT_OWNER;
    process.env.GIT_TEST_ASSUME_DIFFERENT_OWNER = "1";
    try {
      const p = new TenantRepoProviderImpl({
        locator: { async repoRef(tenant) { return join(base, tenant); } },
        workBase: base, bareBase: join(base, "tenant-git"),
      });
      const cloned = await p[operation]("partial");
      expect(git(cloned.dir, ["rev-parse", "HEAD"])).toBe(git(dir, ["rev-parse", "HEAD"]));
    } finally {
      if (previousOwnerTest === undefined) delete process.env.GIT_TEST_ASSUME_DIFFERENT_OWNER;
      else process.env.GIT_TEST_ASSUME_DIFFERENT_OWNER = previousOwnerTest;
    }
  });

  it("limits child transport trust to the exact source and removes its private config", () => {
    const source = join(base, "source with spaces");
    const sibling = join(base, "untrusted-sibling");
    for (const dir of [source, sibling]) {
      mkdirSync(dir);
      git(dir, ["init", "-q", "-b", "main"]);
    }
    const callerConfig = process.env.GIT_CONFIG_GLOBAL!;
    writeFileSync(callerConfig, "[safe]\n\tdirectory = *\n");
    let privateConfig = "";
    withLocalGitTrust(source, env => {
      privateConfig = env.GIT_CONFIG_GLOBAL!;
      expect(privateConfig).not.toBe(callerConfig);
      if (process.platform !== "win32") expect(statSync(privateConfig).mode & 0o777).toBe(0o600);
      const childEnv = { ...env, GIT_CONFIG_COUNT: "0" };
      const entries = execFileSync("git", ["config", "--file", privateConfig, "--get-all", "safe.directory"], {
        encoding: "utf8", env: childEnv,
      }).split(/\r?\n/).slice(0, -1);
      const resolved = realpathSync(source).replaceAll("\\", "/");
      expect(entries).toEqual(["", resolved, `${resolved}/.git`]);
      const untrusted = spawnSync("git", ["-C", sibling, "status", "--porcelain"], {
        encoding: "utf8", env: { ...childEnv, GIT_TEST_ASSUME_DIFFERENT_OWNER: "1" },
      });
      expect(untrusted.status).toBe(128);
      expect(untrusted.stderr).toContain("dubious ownership");
    });
    expect(existsSync(dirname(privateConfig))).toBe(false);
    expect(readFileSync(callerConfig, "utf8")).toBe("[safe]\n\tdirectory = *\n");
  });

  it("removes private child trust when a Git transport command fails", () => {
    const source = join(base, "source");
    mkdirSync(source);
    let privateConfig = "";
    expect(() => withLocalGitTrust(source, env => {
      privateConfig = env.GIT_CONFIG_GLOBAL!;
      execFileSync("git", ["clone", "--no-local", join(base, "absent-source"), join(base, "failed-clone")], {
        env, stdio: "pipe",
      });
    })).toThrow();
    expect(privateConfig).not.toBe("");
    expect(existsSync(dirname(privateConfig))).toBe(false);
  });

  it("does not re-provision an existing repo on later checkout, and commit() works", async () => {
    const p = provider(base);
    const repo1 = await p.checkout("t1");
    const dir = join(base, "t1");

    // author a change + commit through the provider (retry path intact)
    writeFileSync(join(dir, "note.txt"), "hello", "utf8");
    const { commit } = await repo1.commit("author tool: note", HARNESS_IDENTITY);
    expect(commit).toMatch(/^[0-9a-f]{7,40}$/);

    // second checkout must NOT re-seed (history preserved: seed + author = 2 commits)
    const repo2 = await p.checkout("t1");
    expect(repo2.dir).toBe(dir);
    const log = git(dir, ["log", "--oneline"]).split("\n").filter((l) => l.trim().length > 0);
    expect(log).toHaveLength(2);
    expect(existsSync(join(dir, "note.txt"))).toBe(true);
  });

  it.each([false, true])("preserves an existing registry without warning when main is absent (git initialized: %s)", async initialized => {
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    const dir = join(base, "pre-existing");
    mkdirSync(dir, { recursive: true });
    const custom = { tools: [{ name: "pre-existing-tool" }] };
    writeFileSync(join(dir, "registry.json"), JSON.stringify(custom), "utf8");
    if (initialized) git(dir, ["init", "-q", "-b", "main"]);

    const repo = await provider(base).checkout("pre-existing");
    expect(repo.dir).toBe(dir);
    const reg = JSON.parse(readFileSync(join(dir, "registry.json"), "utf8")) as {
      tools: { name: string }[];
    };
    expect(reg.tools.map((t) => t.name)).toEqual(["pre-existing-tool"]); // untouched
    expect(log).not.toHaveBeenCalled();
  });
});
