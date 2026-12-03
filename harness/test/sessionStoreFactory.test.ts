import { describe, expect, it, vi } from "vitest";
import type { Pool } from "pg";

import { PgSessionStore } from "../src/ports/impl/pgSessionStore.js";
import { FileSessionStore } from "../src/ports/impl/sessionStore.js";
import { createProbedSessionStore, createSessionStore } from "../src/ports/impl/sessionStoreFactory.js";

describe("createSessionStore", () => {
  it.each([createSessionStore, createProbedSessionStore])("logs pool errors without exposing connection details (%#)", async factory => {
    const handle = factory({
      LEAF_HARNESS_SESSION_STORE: "postgres",
      LEAF_HARNESS_DATABASE_URL: "postgresql://user:secret@invalid.invalid/leaf",
    });
    const pool = (handle.store as unknown as { pool: Pool }).pool;
    const log = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      expect(pool.listenerCount("error")).toBe(1);
      expect(() => pool.emit("error", Object.assign(new Error("secret query"), { code: "ECONNRESET" }))).not.toThrow();
      expect(log).toHaveBeenCalledExactlyOnceWith("[harness] pg pool error code=ECONNRESET");
    } finally {
      log.mockRestore();
      await handle.close();
    }
  });
  it("keeps the file store as the default", async () => {
    const handle = createSessionStore({});
    expect(handle.kind).toBe("file");
    expect(handle.store).toBeInstanceOf(FileSessionStore);
    await handle.close();
  });

  it("rejects an unknown authority", () => {
    expect(() =>
      createSessionStore({ LEAF_HARNESS_SESSION_STORE: "redis" }),
    ).toThrow(/use file or postgres/);
  });

  it("fails closed when PostgreSQL is requested without a URL", () => {
    expect(() =>
      createSessionStore({ LEAF_HARNESS_SESSION_STORE: "postgres" }),
    ).toThrow(/requires LEAF_HARNESS_DATABASE_URL or DATABASE_URL/);
  });

  it("constructs PostgreSQL explicitly without creating schema", async () => {
    const handle = createSessionStore({
      LEAF_HARNESS_SESSION_STORE: "postgres",
      LEAF_HARNESS_DATABASE_URL: "postgresql://invalid.invalid/leaf",
    });
    expect(handle.kind).toBe("postgres");
    expect(handle.store).toBeInstanceOf(PgSessionStore);
    await handle.close();
  });
});
