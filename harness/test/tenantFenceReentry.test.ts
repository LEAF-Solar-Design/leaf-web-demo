import { execFileSync } from "node:child_process";
import { EventEmitter } from "node:events";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { Pool } from "pg";
import { describe, expect, it } from "vitest";
import {
  PgTenantRepoLeaseCoordinator,
  TenantRepoLeaseLostError,
  TenantRepoProviderImpl,
  tenantGitEnvironment,
} from "../src/ports/impl/tenantRepoProvider.js";

type Lease = Parameters<PgTenantRepoLeaseCoordinator["runFenced"]>[0];
type LeaseRow = { ownerToken: string; generation: string; active: boolean };

/** Transaction locks belong to sessions, not to the JavaScript promise awaiting them. */
class LockingPool extends EventEmitter {
  readonly rows = new Map<string, LeaseRow>();
  readonly clients: LockingClient[] = [];
  readonly attempts: { tenantId: string; client: LockingClient }[] = [];
  readonly acquisitions: { tenantId: string; client: LockingClient }[] = [];
  readonly statements: { client: LockingClient; sql: string }[] = [];
  private readonly locks = new Map<string, {
    client: LockingClient;
    waiters: (() => void)[];
  }>();

  async connect(): Promise<LockingClient> {
    const client = new LockingClient(this);
    this.clients.push(client);
    return client;
  }

  async lock(client: LockingClient, tenantId: string): Promise<void> {
    this.attempts.push({ tenantId, client });
    for (;;) {
      const held = this.locks.get(tenantId);
      if (!held) {
        this.locks.set(tenantId, { client, waiters: [] });
        break;
      }
      if (held.client === client) break;
      await new Promise<void>(resolve => { held.waiters.push(resolve); });
    }
    this.acquisitions.push({ tenantId, client });
  }

  unlock(client: LockingClient): void {
    for (const [tenantId, lock] of this.locks) {
      if (lock.client !== client) continue;
      this.locks.delete(tenantId);
      for (const resolve of lock.waiters) resolve();
    }
  }

  async query(sql: string, values: unknown[] = []) {
    const tenantId = String(values[0]);
    const row = this.rows.get(tenantId);
    if (sql.startsWith("INSERT INTO")) {
      if (row?.active) return { rows: [], rowCount: 0 };
      const next = {
        ownerToken: String(values[1]),
        generation: String(Number(row?.generation ?? 0) + 1),
        active: true,
      };
      this.rows.set(tenantId, next);
      return { rows: [{ owner_token: next.ownerToken, generation: next.generation }], rowCount: 1 };
    }
    if (sql.includes("FOR UPDATE") || sql.startsWith("UPDATE")) {
      const matches = row?.active && row.ownerToken === values[1] && row.generation === values[2];
      if (matches && sql.includes("expires_at = clock_timestamp()") && !sql.includes("interval")) {
        row.active = false;
      }
      return { rows: [], rowCount: matches ? 1 : 0 };
    }
    if (sql === "SELECT 1") return { rows: [], rowCount: 1 };
    throw new Error(`unexpected fake pool SQL: ${sql}`);
  }

  lease(tenantId: string): Lease {
    const lease = { tenantId, ownerToken: `owner-${tenantId}`, generation: "1", lost: false, repoDirs: new Set<string>() };
    this.rows.set(tenantId, { ...lease, active: true });
    return lease;
  }
}

class LockingClient extends EventEmitter {
  released = false;
  constructor(private readonly pool: LockingPool) { super(); }

  async query(sql: string, values: unknown[] = []) {
    if (this.released) throw new Error("query on released client");
    this.pool.statements.push({ client: this, sql });
    if (sql === "BEGIN") return { rows: [], rowCount: 0 };
    if (sql === "COMMIT" || sql === "ROLLBACK") {
      this.pool.unlock(this);
      return { rows: [], rowCount: 0 };
    }
    if (sql.includes("pg_advisory_xact_lock")) {
      await this.pool.lock(this, String(values[0]));
      return { rows: [], rowCount: 1 };
    }
    return this.pool.query(sql, values);
  }

  release(): void { this.released = true; }
}

function setup(tenantId = "tenant-alpha") {
  const pool = new LockingPool();
  const coordinator = new PgTenantRepoLeaseCoordinator({ pool: pool as unknown as Pool });
  const lease = pool.lease(tenantId);
  return { pool, coordinator, lease };
}

function commands(pool: LockingPool): string[] {
  return pool.statements.map(statement => statement.sql);
}

function git(dir: string, args: string[]): string {
  return execFileSync("git", ["-c", "core.autocrlf=false", "-c", "core.eol=lf",
    "-c", "user.name=Fence Test", "-c", "user.email=fence@example.com", ...args], {
    cwd: dir, env: tenantGitEnvironment(), encoding: "utf8", stdio: ["ignore", "pipe", "pipe"],
  }).trim();
}

describe("tenant fence re-entry", () => {
  it.each(["tenant-alpha", "tenant.beta", "tenant_003"])(
    "reuses one transaction for the same lease and an equivalent lease: %s",
    async tenantId => {
      const { pool, coordinator, lease } = setup(tenantId);
      let innerRuns = 0;
      const result = await coordinator.runFenced(lease, async () => {
        await coordinator.runFenced(lease, async () => { innerRuns++; });
        return coordinator.runFenced({ ...lease }, async () => { innerRuns++; return "done"; });
      });
      expect(result).toBe("done");
      expect(innerRuns).toBe(2);
      expect(pool.clients).toHaveLength(1);
      expect(pool.acquisitions.map(lock => lock.tenantId)).toEqual([tenantId]);
      expect(pool.attempts).toHaveLength(1);
      expect(commands(pool).filter(sql => sql.includes("FOR UPDATE"))).toHaveLength(1);
      expect(commands(pool).filter(sql => sql === "COMMIT")).toHaveLength(1);
      expect(commands(pool)).not.toContain("ROLLBACK");
    }, 5_000,
  );

  it.each([
    ["tenant-alpha", "print('alpha seed')\n"],
    ["tenant.beta", "def beta():\n    return 23\n"],
    ["tenant_003", "# third fixture\nVALUE = 'gamma'\n"],
  ])("backfills main through fenced uncached and cached bare(): %s", async (tenantId, body) => {
    const base = mkdtempSync(join(tmpdir(), "leaf-fence-reentry-"));
    try {
      const source = join(base, "source");
      const fixture = join(base, "fixture");
      const tool = `tools/${tenantId}/tool.py`;
      const extra = `tools/${tenantId}/extra.py`;
      mkdirSync(source);
      mkdirSync(join(fixture, "tools", tenantId), { recursive: true });
      writeFileSync(join(fixture, tool), body);
      const registry = JSON.stringify({ tools: [
        { name: "seed", entry: tool }, { name: "extra", entry: extra },
      ] });
      writeFileSync(join(source, "registry.json"), registry);
      writeFileSync(join(source, "tenant.txt"), `tenant-owned ${tenantId}\n`);
      git(source, ["init", "-q", "-b", "main"]);
      git(source, ["add", "."]);
      git(source, ["commit", "-qm", "existing seed"]);
      const seed = git(source, ["rev-parse", "main"]);
      const { pool, coordinator } = setup(tenantId);
      // withTenantLease must acquire its own real lease row.
      pool.rows.clear();
      const provider = new TenantRepoProviderImpl({
        locator: { async repoRef() { return source; } },
        inPlace: true, autoProvisionFrom: fixture, bareBase: join(base, "bare"),
        lease: coordinator, authoringMode: "singleton",
      });
      await provider.withTenantLease(tenantId, async runFenced => {
        const before = pool.acquisitions.length;
        const bare = await runFenced(() => provider.bare(tenantId));
        expect(pool.acquisitions).toHaveLength(before + 1);
        expect(git(bare.dir, ["show", `main:${tool}`])).toBe(body.trim());
        expect(git(bare.dir, ["rev-parse", "main^"])).toBe(seed);
        expect(git(bare.dir, ["log", "-1", "--format=%s", "main"]))
          .toBe("fixture backfill: add missing tenant fixture files");
        const firstBackfill = git(bare.dir, ["rev-parse", "main"]);
        writeFileSync(join(fixture, extra), `${body}# cached path\n`);
        const cached = await runFenced(() => provider.bare(tenantId));
        expect(cached).toBe(bare);
        expect(pool.acquisitions).toHaveLength(before + 2);
        expect(git(bare.dir, ["rev-parse", "main^"])).toBe(firstBackfill);
        expect(git(bare.dir, ["show", `main:${extra}`])).toBe(`${body}# cached path`.trim());
        expect(git(bare.dir, ["show", "main:registry.json"])).toBe(registry);
        expect(git(bare.dir, ["show", "main:tenant.txt"])).toBe(`tenant-owned ${tenantId}`);
        expect(git(source, ["rev-parse", "main"])).toBe(seed);
      });
      expect(pool.attempts).toHaveLength(4); // acquire, two outer fences, release
      expect(commands(pool)).not.toContain("ROLLBACK");
    } finally {
      rmSync(base, { recursive: true, force: true });
    }
  }, 20_000);

  it("takes a separate session lock for a nested different tenant", async () => {
    const { pool, coordinator, lease } = setup();
    const other = pool.lease("tenant.beta");
    await coordinator.runFenced(lease, async () => {
      await coordinator.runFenced(other, async () => "other tenant");
      await coordinator.runFenced(lease, async () => "original context restored");
    });
    expect(pool.acquisitions.map(lock => lock.tenantId)).toEqual([lease.tenantId, other.tenantId]);
    expect(pool.acquisitions[0].client).not.toBe(pool.acquisitions[1].client);
    expect(commands(pool).filter(sql => sql.includes("FOR UPDATE"))).toHaveLength(2);
    expect(commands(pool).filter(sql => sql === "COMMIT")).toHaveLength(2);
  }, 5_000);

  it.each([false, true])("rejects a lost nested lease and rolls back (equivalent=%s)", async equivalent => {
    const { pool, coordinator, lease } = setup();
    let innerRan = false;
    await expect(coordinator.runFenced(lease, async () => {
      const nestedLease = equivalent ? { ...lease } : lease;
      lease.lost = true;
      return coordinator.runFenced(nestedLease, async () => { innerRan = true; });
    })).rejects.toBeInstanceOf(TenantRepoLeaseLostError);
    expect(innerRan).toBe(false);
    expect(pool.clients).toHaveLength(1);
    expect(commands(pool).filter(sql => sql === "ROLLBACK")).toHaveLength(1);
    expect(commands(pool)).not.toContain("COMMIT");
  }, 5_000);

  it("propagates the nested action error and rolls back exactly once", async () => {
    const { pool, coordinator, lease } = setup();
    const error = new Error("nested action failed");
    await expect(coordinator.runFenced(lease, () => coordinator.runFenced(lease, async () => {
      throw error;
    }))).rejects.toBe(error);
    expect(lease.lost).toBe(false);
    expect(pool.clients).toHaveLength(1);
    expect(commands(pool).filter(sql => sql === "ROLLBACK")).toHaveLength(1);
    expect(commands(pool)).not.toContain("COMMIT");
  }, 5_000);

  it.each(["COMMIT", "ROLLBACK"])("keeps independent async contexts serialized until %s", async end => {
    const { pool, coordinator, lease } = setup();
    let finish!: () => void;
    let started!: () => void;
    const held = new Promise<void>(resolve => { finish = resolve; });
    const ready = new Promise<void>(resolve => { started = resolve; });
    const error = new Error("roll back owner");
    const first = coordinator.runFenced(lease, async () => {
      started();
      await held;
      if (end === "ROLLBACK") throw error;
    });
    const outcome = end === "ROLLBACK" ? expect(first).rejects.toBe(error) : expect(first).resolves.toBeUndefined();
    await ready;
    let secondRan = false;
    const second = coordinator.runFenced(lease, async () => { secondRan = true; });
    try {
      await new Promise(resolve => setImmediate(resolve));
      expect(pool.attempts).toHaveLength(2);
      expect(pool.acquisitions).toHaveLength(1);
      expect(secondRan).toBe(false);
    } finally { finish(); }
    await outcome;
    await second;
    expect(secondRan).toBe(true);
    expect(pool.acquisitions).toHaveLength(2);
  }, 5_000);

  it.each(["ownerToken", "generation"] as const)("does not reuse a different lease %s", async field => {
    const { pool, coordinator, lease } = setup();
    let attempted!: () => void;
    const attempt = new Promise<void>(resolve => { attempted = resolve; });
    const originalLock = pool.lock.bind(pool);
    pool.lock = async (client, tenantId) => {
      const locked = originalLock(client, tenantId);
      if (pool.attempts.length === 2) attempted();
      return locked;
    };
    let nested!: Promise<void>;
    let innerRan = false;
    let rejection!: Promise<unknown>;
    await coordinator.runFenced(lease, async () => {
      // Do not await the other lease while holding its tenant lock: it must wait.
      nested = coordinator.runFenced({ ...lease, [field]: "different" }, async () => { innerRan = true; });
      rejection = expect(nested).rejects.toBeInstanceOf(TenantRepoLeaseLostError);
      await attempt;
      expect(pool.acquisitions).toHaveLength(1);
      expect(innerRan).toBe(false);
    });
    await rejection;
    expect(pool.clients).toHaveLength(2);
    expect(pool.acquisitions).toHaveLength(2);
    expect(commands(pool).filter(sql => sql === "ROLLBACK")).toHaveLength(1);
    expect(innerRan).toBe(false);
  }, 5_000);

  it("does not reuse a completed transaction from a detached async descendant", async () => {
    const { pool, coordinator, lease } = setup();
    let resume!: () => void;
    const paused = new Promise<void>(resolve => { resume = resolve; });
    let descendant!: Promise<string>;
    await coordinator.runFenced(lease, async () => {
      descendant = (async () => {
        await paused;
        return coordinator.runFenced(lease, async () => "fresh transaction");
      })();
    });
    resume();
    await expect(descendant).resolves.toBe("fresh transaction");
    expect(pool.clients).toHaveLength(2);
    expect(pool.acquisitions).toHaveLength(2);
  }, 5_000);
});
