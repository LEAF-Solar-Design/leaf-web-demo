/** Test-facing host adapter for the blank drawing addition. */
import { FakeAppRunClient as BaseFakeAppRunClient } from "../fakes/fakeAppRunClient.js";
import type { CreateBlankDrawingInput } from "../index.js";

export class FakeAppRunClient extends BaseFakeAppRunClient {
  readonly blankDrawingCalls: Array<{ tenantId: string; body: CreateBlankDrawingInput;
    authority: { sessionId: string; turnId: string }; idempotencyKey: string }> = [];
  blankDrawingResult: Record<string, unknown> = { ok: true, drawing_mutated: true,
    drawing_version: { seq: 1 } };

  async createBlankDrawing(tenantId: string, body: CreateBlankDrawingInput,
    authority: { sessionId: string; turnId: string }, idempotencyKey: string): Promise<Record<string, unknown>> {
    this.blankDrawingCalls.push({ tenantId, body, authority, idempotencyKey });
    return structuredClone(this.blankDrawingResult);
  }
}
