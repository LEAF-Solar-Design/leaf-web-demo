import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, it } from "vitest";
import { revitHeightRevision, revitProposal } from "../src/agent/revitRecipes.js";
import { AuthorLoop } from "../src/vendor/mushy-author/agent/authorLoop.js";
import { FsTenantRepo } from "../src/vendor/mushy-author/agent/tools/fsTenantRepo.js";
import { submitBranchToolProposal } from "../src/vendor/mushy-author/agent/tools/submitBranchToolProposal.js";

it("seeds a published Revit building from Git and preserves the other storey across edits", () => {
  const dir = mkdtempSync(join(tmpdir(), "revit-edit-"));
  const git = (...args: string[]) => execFileSync("git", args, { cwd: dir, encoding: "utf8" }).trim();
  try {
    git("init", "-q");
    git("config", "user.email", "test@example.com");
    git("config", "user.name", "test");
    git("config", "core.autocrlf", "false");
    git("commit", "--allow-empty", "-qm", "base");
    const base = git("rev-parse", "HEAD");
    const name = "test-building";
    const initial = revitProposal("Turn a selected footprint into a two-story building with floors, exterior walls, windows and a roof.", name);
    const options = { target: "revit" as const, session: "revit-author:test", now: new Date("2026-01-01T00:00:00Z") };
    submitBranchToolProposal(dir, initial, options);
    git("add", "revit-tools");
    git("commit", "-qm", "published");
    const sha = git("rev-parse", "HEAD");
    git("checkout", "-q", "--detach", base);
    const loop: AuthorLoop = Object.create(AuthorLoop.prototype);
    const revision = loop["prepareBranchRevision"](dir, name, sha, true)!;
    const input = { ...options, revision, fsTenantRepo: new FsTenantRepo(dir), description: "Change the lower storey height to 3.8 m." };
    const edit = revitHeightRevision(input)!;
    expect(edit.version).toBe("1.0.1");
    expect(edit.main_csx).toBe(initial!.main_csx.replace("?? 3.2,", "?? 3.8,"));
    const replace = { ...options, targetToolName: name, now: new Date("2026-01-02T00:00:00Z") };
    const result = submitBranchToolProposal(dir, edit, replace);
    expect(JSON.parse(result.contents["tool.json"]).provenance.created).toBe(options.now.toISOString());
    expect(() => submitBranchToolProposal(dir, edit, replace)).toThrow();
    const upper = { ...input, revision: { ...revision, version: edit.version }, description: "Set upper floor to 4 m" };
    expect(revitHeightRevision(upper)?.main_csx).toContain('?? 3.8, Ctx.Args.Value<double?>("upperHeight") ?? 4.0');
    expect(revitHeightRevision({ ...upper, description: "Set upper floor to 4 m and add doors" })).toBeUndefined();
    writeFileSync(join(dir, revision.packagePath, "main.csx"), edit.main_csx + "// custom");
    expect(revitHeightRevision(upper)).toBeUndefined();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
