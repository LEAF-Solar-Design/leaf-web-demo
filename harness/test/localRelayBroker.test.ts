import type { IncomingMessage, ServerResponse } from "node:http";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocalRelayBroker, localRelayBroker, MAX_LINE } from "../src/localRelay/localRelayBroker.js";
import { createHarness } from "../src/server.js";
import type { HarnessPorts } from "../src/ports/index.js";

const owner = { tenantId: "T", subject: "A" };
async function* lines(...values: string[]) { yield* values; }

describe("local relay ownership and resource limits", () => {
  let broker: LocalRelayBroker;
  beforeEach(() => {
    vi.useFakeTimers();
    broker = new LocalRelayBroker();
  });
  afterEach(() => { vi.useRealTimers(); });

  it("skips an aborted poll and prefers the newest live connection", async () => {
    const controller = new AbortController();
    const dead = broker.claim(owner, { signal: controller.signal });
    controller.abort();
    await expect(dead).rejects.toMatchObject({ code: "cancelled" });
    const older = broker.claim(owner);
    const newest = broker.claim(owner);
    broker.enqueue(owner, { sequence: 1 });
    broker.enqueue(owner, { sequence: 2 });
    expect((await newest)?.body).toEqual({ sequence: 1 });
    expect((await older)?.body).toEqual({ sequence: 2 });
  });

  it("isolates unclaimed work and consumes its token before reading the first line", async () => {
    const output = broker.enqueue(owner, { prompt: "private" })[Symbol.asyncIterator]();
    const others = [{ ...owner, subject: "B" }, { ...owner, tenantId: "T2" }];
    for (const other of others) {
      expect(await broker.claim(other, { waitMs: 0 })).toBeNull();
    }
    const claim = (await broker.claim(owner, { waitMs: 0 }))!;
    expect(claim.body).toEqual({ prompt: "private" });
    const { requestId, leaseToken } = claim;
    expect(Buffer.from(leaseToken, "base64url")).toHaveLength(32);
    const read = vi.fn();
    async function* forbidden() { read(); yield "wrong"; }
    for (const other of others) {
      await expect(broker.respond(other, requestId, leaseToken, forbidden())).rejects.toMatchObject({ code: "refused" });
    }
    await expect(broker.respond(owner, requestId, "bad", forbidden())).rejects.toMatchObject({ code: "refused" });
    const upload = broker.respond(owner, requestId, leaseToken, lines("one", "two"));
    await expect(broker.respond(owner, requestId, leaseToken, forbidden())).rejects.toMatchObject({ code: "refused" });
    expect(read).not.toHaveBeenCalled();
    expect((await output.next()).value).toBe("one");
    expect((await output.next()).value).toBe("two");
    expect((await output.next()).done).toBe(true);
    await upload;
  });

  it.each([false, true])("expires unclaimed or unanswered work (claimed=%s)", async claimed => {
    const stream = broker.enqueue(owner, {});
    const lease = claimed ? await broker.claim(owner) : null;
    vi.advanceTimersByTime(5000);
    await expect(stream[Symbol.asyncIterator]().next()).rejects.toMatchObject({ code: "local_model_unavailable" });
    if (lease) {
      await expect(broker.respond(owner, lease.requestId, lease.leaseToken, lines("late")))
        .rejects.toMatchObject({ code: "refused" });
    }
  });

  it.each(["first_token_timeout", "idle_timeout"])("terminates stalled uploads with %s", async code => {
    const stream = broker.enqueue(owner, {})[Symbol.asyncIterator]();
    const lease = (await broker.claim(owner))!;
    vi.advanceTimersByTime(1000);
    async function* stalled() {
      if (code === "idle_timeout") yield "first";
      await new Promise<void>(() => {});
    }
    const upload = broker.respond(owner, lease.requestId, lease.leaseToken, stalled());
    if (code === "idle_timeout") expect((await stream.next()).value).toBe("first");
    vi.advanceTimersByTime(code === "idle_timeout" ? 30_000 : 59_000);
    await expect(stream.next()).rejects.toMatchObject({ code });
    await expect(upload).rejects.toMatchObject({ code });
  });

  it("frees a cancelled slot and invalidates the lease immediately", async () => {
    const controller = new AbortController();
    const stream = broker.enqueue(owner, {}, { signal: controller.signal });
    const lease = (await broker.claim(owner))!;
    for (let i = 0; i < 3; i++) broker.enqueue(owner, {});
    expect(() => broker.enqueue(owner, {})).toThrow("local_model_unavailable");
    controller.abort();
    broker.enqueue(owner, {});
    await expect(stream[Symbol.asyncIterator]().next()).rejects.toMatchObject({ code: "cancelled" });
    await expect(broker.respond(owner, lease.requestId, lease.leaseToken, lines("late")))
      .rejects.toMatchObject({ code: "refused" });
  });

  it("cancels both sides while the uploader is waiting for the model", async () => {
    const controller = new AbortController();
    const stream = broker.enqueue(owner, {}, { signal: controller.signal })[Symbol.asyncIterator]();
    const lease = (await broker.claim(owner))!;
    async function* stalled() {
      yield "first";
      await new Promise<void>(() => {});
    }
    const upload = broker.respond(owner, lease.requestId, lease.leaseToken, stalled());
    expect((await stream.next()).value).toBe("first");
    controller.abort();
    await expect(upload).rejects.toMatchObject({ code: "cancelled" });
    await expect(stream.next()).rejects.toMatchObject({ code: "cancelled" });
  });

  it("limits parked claimers and caps the long poll", async () => {
    const waiting = [broker.claim(owner), broker.claim(owner, { waitMs: 100_000 })];
    await expect(broker.claim(owner)).rejects.toMatchObject({ code: "refused" });
    vi.advanceTimersByTime(25_000);
    expect(await Promise.all(waiting)).toEqual([null, null]);
  });

  it("counts encoded bytes per request, line and stream", async () => {
    expect(() => broker.enqueue(owner, "é".repeat(1_000_000))).toThrow("too_large");
    const full = "a".repeat(MAX_LINE);
    for (const chunks of [lines(full + "a"), lines(...Array(32).fill(full), "x")]) {
      const stream = broker.enqueue(owner, {});
      const lease = (await broker.claim(owner))!;
      await expect(broker.respond(owner, lease.requestId, lease.leaseToken, chunks))
        .rejects.toMatchObject({ code: "too_large" });
      await expect(stream[Symbol.asyncIterator]().next()).rejects.toMatchObject({ code: "too_large" });
    }
  });
});

it("binds an authenticated response to both query fields before reading the upload", async () => {
  const harness = createHarness({} as HarnessPorts, { auth: { enabled: false, secret: "expected" } });
  const output = localRelayBroker.enqueue(owner, {})[Symbol.asyncIterator]();
  const lease = (await localRelayBroker.claim(owner, { waitMs: 0 }))!;
  const iterator = vi.fn(async function* () { yield Buffer.from("ok\n"); });
  async function upload(query: string) {
    const req = {
      url: `/internal/local-llm/relay/requests/${lease.requestId}/response?${query}`,
      method: "POST", iterator,
      headers: { "x-harness-secret": "expected", "x-relay-lease": lease.leaseToken },
    } as unknown as IncomingMessage;
    const writeHead = vi.fn().mockReturnThis();
    const res = { writeHead, end: vi.fn(), setHeader: vi.fn() } as unknown as ServerResponse;
    await harness.handler(req, res);
    return writeHead.mock.calls[0][0];
  }
  expect(await upload("tenantId=T&subject=B")).toBe(409);
  expect(await upload("tenantId=T2&subject=A")).toBe(409);
  expect(iterator).not.toHaveBeenCalled();
  expect(await upload("tenantId=T&subject=A")).toBe(204);
  expect((await output.next()).value).toBe("ok\n");
  expect((await output.next()).done).toBe(true);
});

it("requires the internal secret before either route reads a body even with general auth off", async () => {
  const harness = createHarness({} as HarnessPorts, { auth: { enabled: false, secret: "expected" } });
  for (const path of ["claim", "requests/abc/response"]) {
    for (const provided of [undefined, "wrong"]) {
      const read = vi.fn();
      const req = {
        url: "/internal/local-llm/relay/" + path, method: "POST",
        headers: { "x-harness-secret": provided }, on: read, iterator: read,
      } as unknown as IncomingMessage;
      const writeHead = vi.fn();
      const res = { writeHead, end: vi.fn(), setHeader: vi.fn() } as unknown as ServerResponse;
      await harness.handler(req, res);
      expect(writeHead.mock.calls[0][0]).toBe(401);
      expect(read).not.toHaveBeenCalled();
    }
  }
});
