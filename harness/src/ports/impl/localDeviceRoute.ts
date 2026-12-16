// LocalLink `local_device` model route (DESIGN 3.1, 3.2, A1; contract LEAF-LINK.md 6, 7, 11).
//
// One record per (tenant, user): `<grantsDir>/local-device/<tenant>/<sha256hex(subject)>.json`.
// The record names a device id, never a URL or a credential, so the tenant provider host
// allowlist stays closed. The subject is never written in clear to a file name. Every turn
// re-checks that the device is still owned by the turn's (tenant, subject) and not revoked,
// and a user runs at most one local turn at a time (`local_turn_busy`, never queued).
import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { Pool } from "pg";
import { z } from "zod";
import { logPgPoolErrors } from "./pgSessionStore.js";

const TENANT_ID_RE = /^[a-z0-9][a-z0-9_-]{0,62}$/;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;
const LABEL_RE = /^[A-Za-z0-9][A-Za-z0-9 .,()'&/+-]{0,63}$/;
const MAX_RECORD_BYTES = 4096;
export const LOCAL_DEVICE_DEFAULT_LABEL = "LocalLink";

export class LocalDeviceRouteError extends Error {
  constructor(readonly code: string, readonly status: number) {
    super(code);
    this.name = "LocalDeviceRouteError";
  }
}

/** The turn user does not own the device, or it is revoked. 404, never confirms the device. */
export class LocalDeviceForbiddenError extends LocalDeviceRouteError {
  constructor() {
    super("local_device_forbidden", 404);
    this.name = "LocalDeviceForbiddenError";
  }
}

/** A local turn is already running for this (tenant, subject). 429, never queued. */
export class LocalTurnBusyError extends LocalDeviceRouteError {
  constructor() {
    super("local_turn_busy", 429);
    this.name = "LocalTurnBusyError";
  }
}

const deviceId = z.string().regex(UUID_RE).transform(id => id.toLowerCase());
const model = z.string().regex(MODEL_RE);
const label = z.string().regex(LABEL_RE);
const offlinePolicy = z.enum(["ask", "credit_model"]);

/** The stored record. Strict: a base_url, api_key_env or any other field is rejected. */
export const LocalDeviceRouteRecord = z.strictObject({
  provider: z.literal("local_device"),
  device_id: deviceId,
  model,
  label,
  offline_policy: offlinePolicy,
  updated_at: z.string().min(1).max(64),
});
export type LocalDeviceRouteRecord = z.infer<typeof LocalDeviceRouteRecord>;

/** A user's route selection as accepted by ModelRouteAdmin.set. */
export const LocalDeviceSelection = z.strictObject({
  provider: z.literal("local_device"),
  device_id: deviceId,
  model,
  label: label.optional(),
  offline_policy: offlinePolicy.optional(),
});
export type LocalDeviceSelection = z.infer<typeof LocalDeviceSelection>;

export function isLocalDeviceSelection(value: unknown): boolean {
  return !!value && typeof value === "object" && (value as { provider?: unknown }).provider === "local_device";
}

function checkTenant(tenantId: string): string {
  if (typeof tenantId !== "string" || !TENANT_ID_RE.test(tenantId)) throw new Error("invalid tenant id");
  return tenantId;
}

/** File-name key for a subject: lowercase sha256 hex, so the subject never appears in clear. */
export function subjectKey(subject: string): string {
  if (typeof subject !== "string" || !subject || subject.length > 512) throw new Error("invalid subject");
  return createHash("sha256").update(subject, "utf8").digest("hex");
}

/** File-backed per-(tenant, subject) route store beside the tenant provider records. Reads are uncached. */
export class LocalDeviceRouteStore {
  constructor(private readonly grantsDir: string) {}

  path(tenantId: string, subject: string): string {
    return join(this.grantsDir, "local-device", checkTenant(tenantId), `${subjectKey(subject)}.json`);
  }

  async get(tenantId: string, subject: string): Promise<LocalDeviceRouteRecord | null> {
    let text: string;
    try {
      text = await readFile(this.path(tenantId, subject), "utf8");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
      throw new Error("local device route unreadable");
    }
    if (Buffer.byteLength(text) > MAX_RECORD_BYTES) throw new Error("local device route too large");
    let raw: unknown;
    try {
      raw = JSON.parse(text);
    } catch {
      throw new Error("local device route unreadable");
    }
    const parsed = LocalDeviceRouteRecord.safeParse(raw);
    if (!parsed.success) throw new Error("local device route invalid");
    return parsed.data;
  }

  /** Validate and write atomically. Returns the stored record. */
  async put(tenantId: string, subject: string, selection: LocalDeviceSelection): Promise<LocalDeviceRouteRecord> {
    const target = this.path(tenantId, subject);
    const record = LocalDeviceRouteRecord.parse({
      provider: "local_device",
      device_id: selection.device_id,
      model: selection.model,
      label: selection.label ?? LOCAL_DEVICE_DEFAULT_LABEL,
      offline_policy: selection.offline_policy ?? "ask",
      updated_at: new Date().toISOString(),
    });
    await mkdir(join(this.grantsDir, "local-device", checkTenant(tenantId)), { recursive: true });
    const temp = `${target}.${randomUUID()}.tmp`;
    await writeFile(temp, JSON.stringify(record) + "\n", { encoding: "utf8", mode: 0o600 });
    await rename(temp, target);
    return record;
  }

  async remove(tenantId: string, subject: string): Promise<void> {
    await rm(this.path(tenantId, subject), { force: true });
  }
}

/** True only when the device is owned by (tenantId, subject), not revoked and seen within 30 days. */
export type DeviceOwnershipCheck = (tenantId: string, subject: string, deviceId: string) => Promise<boolean>;

const OWNERSHIP_SQL = "SELECT 1 FROM link_devices WHERE device_id = $1 AND tenant_id = $2 AND owner_subject = $3 " +
  "AND revoked_at IS NULL AND last_seen > now() - interval '30 days' LIMIT 1";

/** Postgres ownership check over the S1 `link_devices` registry. No database configured: always false (fail closed). */
export function pgDeviceOwnership(env: NodeJS.ProcessEnv = process.env): DeviceOwnershipCheck {
  const connectionString = (env.LEAF_HARNESS_DATABASE_URL ?? env.DATABASE_URL ?? "").trim();
  if (!connectionString) return async () => false;
  let pool: Pool | undefined;
  return async (tenantId, subject, device) => {
    if (typeof device !== "string" || !UUID_RE.test(device) || !tenantId || !subject) return false;
    if (!pool) {
      pool = new Pool({ connectionString, application_name: "leaf-local-device-route", max: 2 });
      logPgPoolErrors(pool);
    }
    const result = await pool.query(OWNERSHIP_SQL, [device.toLowerCase(), tenantId, subject]);
    return (result.rowCount ?? 0) > 0;
  };
}

/**
 * The (tenant, subject) local route for one turn: null when the user has none (the tenant route
 * applies). Throws LocalDeviceForbiddenError when a record exists but the device is no longer owned.
 */
export async function resolveLocalDeviceTurn(tenantId: string, subject: string,
  deps: { store: Pick<LocalDeviceRouteStore, "get">; ownership: DeviceOwnershipCheck }): Promise<LocalDeviceRouteRecord | null> {
  const record = await deps.store.get(tenantId, subject);
  if (!record) return null;
  if (!await deps.ownership(tenantId, subject, record.device_id)) throw new LocalDeviceForbiddenError();
  return record;
}

const GATE_MAX_KEYS = 10_000;

/** At most one concurrent local turn per (tenant, subject), across all of that user's devices. */
export class LocalTurnGate {
  private readonly active = new Map<string, number>();

  constructor(private readonly maxKeys = GATE_MAX_KEYS) {}

  /** Returns an idempotent release function, or throws LocalTurnBusyError at once (never queues). */
  acquire(tenantId: string, subject: string): () => void {
    const key = JSON.stringify([tenantId, subject]);
    if ((this.active.get(key) ?? 0) > 0) throw new LocalTurnBusyError();
    if (!this.active.has(key) && this.active.size >= this.maxKeys) {
      for (const [k, n] of this.active) if (n <= 0) this.active.delete(k);
      if (this.active.size >= this.maxKeys) throw new LocalTurnBusyError();
    }
    this.active.set(key, 1);
    let released = false;
    return () => {
      if (released) return;
      released = true;
      const n = (this.active.get(key) ?? 1) - 1;
      if (n <= 0) this.active.delete(key);
      else this.active.set(key, n);
    };
  }

  /** Number of tracked keys (bounded by maxKeys). */
  get size(): number {
    return this.active.size;
  }
}

/** Process-wide gate used by the turn path (S4). */
export const localTurnGate = new LocalTurnGate();
