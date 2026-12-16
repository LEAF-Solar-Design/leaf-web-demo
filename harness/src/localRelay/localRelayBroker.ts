// In-memory relay broker. A single harness task is assumed: during a rolling
// deploy overlap (staging max 200%) a turn whose claim lands on the other task
// fails visibly with `local_model_unavailable`, never silently. S2b (a Postgres
// queue) is required before the harness desired count is raised above 1.
import { createHash, randomBytes, randomUUID, timingSafeEqual } from "node:crypto";

// deviceId is the canonical lower-case LocalLink device UUID the server verified.
export interface RelayPair { tenantId: string; subject: string; deviceId: string }
type Claim = { requestId: string; leaseToken: string; body: unknown };
type Code = "local_model_unavailable" | "first_token_timeout" | "idle_timeout"
  | "total_timeout" | "too_large" | "cancelled" | "refused";

export class LocalRelayError extends Error {
  constructor(readonly code: Code) { super(code); }
}

export const MAX_LINE = 1024 * 1024;
export const MAX_STREAM = 32 * MAX_LINE;

interface Clock {
  now(): number;
  setTimeout(callback: () => void, ms: number): NodeJS.Timeout;
  clearTimeout(timer: NodeJS.Timeout): void;
}

interface Pending {
  id: string;
  body: unknown;
  token?: Buffer;
  claimedAt?: number;
  firstTokenMs: number;
  deadline: number;
  expire(): boolean;
  arm(ms: number, code: Code): void;
  finish(code?: Code): void;
  ended: boolean;
  error?: LocalRelayError;
  wake?: () => void;
  drained?: () => void;
  stopUpload?: () => void;
  lines: string[];
}

type Waiter = (request: Pending | null) => boolean;
interface Slot {
  key: string;
  requests: Map<string, Pending>;
  waiters: Set<Waiter>;
}

const DEVICE_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function key(pair: RelayPair): string {
  if (!pair.tenantId.trim() || !pair.subject.trim()
      || typeof pair.deviceId !== "string" || !DEVICE_ID.test(pair.deviceId)) throw new LocalRelayError("refused");
  return JSON.stringify([pair.tenantId, pair.subject, pair.deviceId]);
}

function digest(token: string): Buffer {
  return createHash("sha256").update(token).digest();
}

async function* output(request: Pending): AsyncGenerator<string> {
  try {
    while (true) {
      if (request.error) throw request.error;
      if (request.lines.length) {
        const batch = request.lines;
        request.lines = [];
        request.drained?.();
        request.drained = undefined;
        for (const line of batch) {
          if (request.error) throw request.error;
          yield line;
        }
      } else if (request.ended) return;
      else await new Promise<void>(resolve => { request.wake = resolve; });
    }
  } finally {
    request.finish("cancelled");
  }
}

export class LocalRelayBroker {
  private readonly slots = new Map<string, Slot>();
  private readonly idle = new Set<string>();

  constructor(private readonly clock: Clock = {
    now: () => performance.now(),
    setTimeout: (callback, ms) => setTimeout(callback, ms),
    clearTimeout: timer => clearTimeout(timer),
  }) {}

  private slot(pair: RelayPair): Slot {
    const id = key(pair);
    let slot = this.slots.get(id);
    if (!slot) {
      if (this.slots.size >= 10_000) {
        const oldest = this.idle.values().next().value;
        if (oldest === undefined) throw new LocalRelayError("local_model_unavailable");
        this.slots.delete(oldest);
        this.idle.delete(oldest);
      }
      slot = { key: id, requests: new Map(), waiters: new Set() };
      this.slots.set(id, slot);
    }
    this.idle.delete(id);
    return slot;
  }

  private release(slot: Slot): void {
    if (!slot.requests.size && !slot.waiters.size) this.idle.add(slot.key);
  }

  enqueue(pair: RelayPair, body: unknown,
          { signal, firstTokenMs = 60_000 }: { signal?: AbortSignal; firstTokenMs?: number } = {}): AsyncIterable<string> {
    if (signal?.aborted) throw new LocalRelayError("cancelled");
    // The local_device route passes 180000; anything outside 1..180000 is refused.
    if (!Number.isInteger(firstTokenMs) || firstTokenMs < 1 || firstTokenMs > 180_000) {
      throw new LocalRelayError("refused");
    }
    const json = JSON.stringify(body);
    if (json === undefined || Buffer.byteLength(json) > 2_000_000) throw new LocalRelayError("too_large");
    const slot = this.slot(pair);
    if (slot.requests.size >= 4) throw new LocalRelayError("local_model_unavailable");

    const totalDeadline = this.clock.now() + 15 * 60_000;
    let timer: NodeJS.Timeout | undefined;
    let timeout: Code;
    const abort = () => request.finish("cancelled");
    const request: Pending = {
      id: randomUUID(), body: JSON.parse(json), lines: [], ended: false, deadline: 0, firstTokenMs,
      arm: (ms, code) => {
        if (timer !== undefined) this.clock.clearTimeout(timer);
        const now = this.clock.now();
        request.deadline = Math.min(now + ms, totalDeadline);
        timeout = request.deadline === totalDeadline ? "total_timeout" : code;
        timer = this.clock.setTimeout(() => request.finish(timeout), Math.ceil(request.deadline - now));
      },
      expire: () => {
        if (this.clock.now() >= request.deadline) request.finish(timeout);
        return request.ended;
      },
      finish: code => {
        if (request.ended) return;
        request.ended = true;
        if (timer !== undefined) this.clock.clearTimeout(timer);
        signal?.removeEventListener("abort", abort);
        slot.requests.delete(request.id);
        request.body = undefined;
        request.token = undefined;
        this.release(slot);
        if (code) {
          request.error = new LocalRelayError(code);
          request.lines = [];
          request.drained?.();
          request.stopUpload?.();
        }
        request.wake?.();
      },
    };
    slot.requests.set(request.id, request);
    signal?.addEventListener("abort", abort, { once: true });
    request.arm(5000, "local_model_unavailable");
    // A reconnect can arrive before the old socket's close notification.
    for (const waiter of [...slot.waiters].reverse()) {
      if (waiter(request)) break;
    }
    return output(request);
  }

  private lease(request: Pending): Claim {
    const leaseToken = randomBytes(32).toString("base64url");
    request.token = digest(leaseToken);
    request.claimedAt = this.clock.now();
    request.arm(5000, "local_model_unavailable");
    return { requestId: request.id, leaseToken, body: request.body };
  }

  async claim(pair: RelayPair, { waitMs = 25_000, signal }: { waitMs?: number; signal?: AbortSignal } = {}): Promise<Claim | null> {
    if (signal?.aborted) throw new LocalRelayError("cancelled");
    const slot = this.slot(pair);
    for (const request of slot.requests.values()) {
      if (request.claimedAt === undefined && !request.expire()) return this.lease(request);
    }
    if (waitMs <= 0) {
      this.release(slot);
      return null;
    }
    if (slot.waiters.size >= 2) throw new LocalRelayError("refused");
    this.idle.delete(slot.key);
    return new Promise((resolve, reject) => {
      const done: Waiter = request => {
        this.clock.clearTimeout(timer);
        signal?.removeEventListener("abort", abort);
        slot.waiters.delete(done);
        this.release(slot);
        if (signal?.aborted) {
          reject(new LocalRelayError("cancelled"));
          return false;
        }
        resolve(request ? this.lease(request) : null);
        return true;
      };
      const abort = () => done(null);
      const timer = this.clock.setTimeout(abort, Math.min(waitMs, 25_000));
      slot.waiters.add(done);
      signal?.addEventListener("abort", abort, { once: true });
    });
  }

  async respond(pair: RelayPair, requestId: string, leaseToken: string, chunks: AsyncIterable<string>): Promise<void> {
    const request = this.slots.get(key(pair))?.requests.get(requestId);
    if (!request?.token || request.expire() || !timingSafeEqual(request.token, digest(leaseToken))) {
      throw new LocalRelayError("refused");
    }
    // Consume synchronously, before touching the caller's iterator.
    request.token = undefined;
    request.arm(request.firstTokenMs - (this.clock.now() - request.claimedAt!), "first_token_timeout");
    const stopped = new Promise<void>(resolve => { request.stopUpload = resolve; });
    const pump = async () => {
      let total = 0;
      for await (const line of chunks) {
        if (request.expire()) return;
        const bytes = Buffer.byteLength(line);
        total += bytes;
        if (bytes > MAX_LINE || total > MAX_STREAM) {
          request.finish("too_large");
          return;
        }
        const payload = line.startsWith("data:") ? line.slice(5).trim() : "";
        if (payload && payload !== "[DONE]") request.arm(30_000, "idle_timeout");
        request.lines.push(line);
        request.wake?.();
        request.wake = undefined;
        if (payload === "[DONE]") {
          request.finish();
          return;
        }
        // Bound queue overhead for streams made of many tiny SSE lines.
        if (request.lines.length >= 1024) {
          await new Promise<void>(resolve => { request.drained = resolve; });
          if (request.ended) return;
        }
      }
      if (!request.expire()) request.finish();
    };
    try {
      await Promise.race([stopped, pump()]);
    } catch (error) {
      request.finish(error instanceof LocalRelayError ? error.code : "cancelled");
    }
    if (request.error) throw request.error;
  }
}

export const localRelayBroker = new LocalRelayBroker();
