// Catalog integrity: a create staged on an older catalog publishes by replaying its
// one tool onto the catalog main moved to, and a real conflict is refused.
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";

import {
  GitRefConflictError,
  StaleCatalogBaseError,
  TenantChangeRepo,
  type TenantChangeSet,
} from "../src/ports/impl/tenantChangeRepo.js";

const CHANGE_ID = "6f1d2c3b-4a5e-4f60-8a7b-9c0d1e2f3a4b";
const roots: string[] = [];

function git(cwd: string, ...args: string[]): string {
  return execFileSync("git", [
    "-c", "user.name=t", "-c", "user.email=t@example.invalid",
    "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", ...args,
  ], { cwd, encoding: "utf8" }).trim();
}

function registry(work: string, rows: Array<{ name: string; dir: string }>): void {
  const tools = rows.map(({ name, dir }) => ({ name, version: "1.0.0", entry: `tools/${dir}/tool.py` }));
  writeFileSync(join(work, "registry.json"), JSON.stringify({ version: 1, tools }, null, 2) + "\n");
}

function toolBranch(work: string, branch: string, name: string, dir: string): string {
  git(work, "checkout", "-q", "-b", branch, "main");
  mkdirSync(join(work, "tools", dir), { recursive: true });
  writeFileSync(join(work, "tools", dir, "tool.py"), `def run():\n    return "${name}"\n`);
  writeFileSync(join(work, "tools", dir, "tool.json"), JSON.stringify({ name }));
  registry(work, [{ name, dir }]);
  git(work, "add", "-A");
  git(work, "commit", "-q", "-m", `add tool ${name}`);
  const commit = git(work, "rev-parse", "HEAD");
  git(work, "checkout", "-q", "main");
  return commit;
}

function catalog() {
  const root = mkdtempSync(join(tmpdir(), "publish-rebase-"));
  roots.push(root);
  const work = join(root, "work");
  const bare = join(root, "tenant.git");
  mkdirSync(work);
  git(work, "init", "-q", "-b", "main");
  registry(work, []);
  git(work, "add", "-A");
  git(work, "commit", "-q", "-m", "empty catalog");
  const base = git(work, "rev-parse", "HEAD");
  const alpha = toolBranch(work, "alpha", "alpha", "alpha");
  const beta = toolBranch(work, "beta", "beta", "beta");
  const sameName = toolBranch(work, "same-name", "alpha", "alpha-two");
  const samePath = toolBranch(work, "same-path", "gamma", "alpha");
  git(root, "init", "-q", "--bare", "-b", "main", bare);
  git(work, "push", "-q", bare, "main", "alpha", "beta", "same-name", "same-path");
  // Another tool (alpha) was published after beta was staged on base.
  git(bare, "update-ref", "refs/heads/main", alpha, base);
  git(bare, "update-ref", `refs/leaf/changes/${CHANGE_ID}`, beta);
  const repo = new TenantChangeRepo({ repoDir: bare, identity: { name: "t", email: "t@example.invalid" } });
  return { bare, base, alpha, beta, sameName, samePath, repo };
}

afterEach(() => {
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});

describe("publish rebase onto a moved catalog", () => {
  it("builds the replayed commit on current main with both tools and both registry rows", () => {
    const { bare, base, alpha, beta, repo } = catalog();
    const rebased = repo.buildRebasedAddition(base, beta, alpha);

    expect(git(bare, "rev-parse", `${rebased}^@`)).toBe(alpha);
    expect(git(bare, "ls-tree", "-r", "--name-only", rebased).split("\n").sort()).toEqual([
      "registry.json", "tools/alpha/tool.json", "tools/alpha/tool.py",
      "tools/beta/tool.json", "tools/beta/tool.py",
    ]);
    expect(git(bare, "rev-parse", `${rebased}:tools/beta`)).toBe(git(bare, "rev-parse", `${beta}:tools/beta`));
    const rows = JSON.parse(git(bare, "show", `${rebased}:registry.json`)).tools as Array<{ name: string }>;
    expect(rows.map((row) => row.name)).toEqual(["alpha", "beta"]);
    const stagedRow = (JSON.parse(git(bare, "show", `${beta}:registry.json`)).tools as unknown[])[0];
    expect(rows[1]).toEqual(stagedRow);
    // Deterministic: a retry rebuilds the same commit.
    expect(repo.buildRebasedAddition(base, beta, alpha)).toBe(rebased);

    const change: TenantChangeSet = {
      id: CHANGE_ID, ref: `refs/leaf/changes/${CHANGE_ID}`, dir: "", expectedBaseSha: base, stagedSha: beta,
    };
    expect(repo.publishRebasedToMain(change, rebased, alpha)).toBe(rebased);
    expect(git(bare, "rev-parse", "refs/heads/main")).toBe(rebased);
  });

  it("refuses a name already published and a path overlap", () => {
    const { base, alpha, sameName, samePath, repo } = catalog();
    expect(() => repo.buildRebasedAddition(base, sameName, alpha)).toThrow(StaleCatalogBaseError);
    expect(() => repo.buildRebasedAddition(base, samePath, alpha)).toThrow(StaleCatalogBaseError);
  });

  it("rethrows an unreadable object instead of calling it stale (stays retryable)", () => {
    const { base, beta, repo } = catalog();
    const missing = "0123456789abcdef0123456789abcdef01234567";
    let thrown: unknown;
    try { repo.buildRebasedAddition(base, beta, missing); } catch (error) { thrown = error; }
    expect(thrown).toBeInstanceOf(Error);
    expect(thrown).not.toBeInstanceOf(StaleCatalogBaseError);
  });

  it("refuses when main moves again mid-publish", () => {
    const { bare, base, alpha, beta, repo } = catalog();
    const rebased = repo.buildRebasedAddition(base, beta, alpha);
    const moved = git(bare, "commit-tree", `${alpha}^{tree}`, "-p", alpha, "-m", "another publish");
    git(bare, "update-ref", "refs/heads/main", moved, alpha);

    const change: TenantChangeSet = {
      id: CHANGE_ID, ref: `refs/leaf/changes/${CHANGE_ID}`, dir: "", expectedBaseSha: base, stagedSha: beta,
    };
    expect(() => repo.publishRebasedToMain(change, rebased, alpha)).toThrow(GitRefConflictError);
    expect(git(bare, "rev-parse", "refs/heads/main")).toBe(moved);
  });
});
