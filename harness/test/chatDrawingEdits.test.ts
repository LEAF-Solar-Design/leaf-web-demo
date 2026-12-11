import { describe, expect, it, vi } from "vitest";
import { CreateBlankDrawingInput, SPINE_TOOL_NAMES } from "../src/ports/index.js";
import { HttpAppRunClient } from "../src/ports/impl/appRunClient.js";

describe("direct drawing chat wire", () => {
  it("keeps blank creation input bounded", () => {
    expect(SPINE_TOOL_NAMES).toContain("create_blank_drawing");
    expect(CreateBlankDrawingInput.safeParse({ target: "new_project", insunits: 25 }).success).toBe(false);
    expect(CreateBlankDrawingInput.safeParse({ target: "current_project", name: "bad\nname" }).success).toBe(false);
  });

  it("accepts a synchronous project write and exposes its version", async () => {
    const fetchImpl = vi.fn(async (_url: string, _request: RequestInit) => new Response(JSON.stringify({ ok: true,
      version: { version_id: "v2" }, result: { mutations: {} }, producer: { request_id: "req-1" } }),
      { status: 200, headers: { "content-type": "application/json" } }));
    const client = new HttpAppRunClient({ baseUrl: "http://app.test", dispatchSecret: "secret",
      fetchImpl: fetchImpl as unknown as typeof fetch });
    const result = await client.submitRun({ tenantId: "t", tool: "edit-drawing-entities",
      params: {}, dwg: "v1", catalogDigest: "digest" });
    expect(result.status).toBe("complete");
    expect(result.drawing_mutated).toBe(true);
    expect(result.version).toEqual({ version_id: "v2" });
  });

  it("binds blank creation to the active turn and idempotency key", async () => {
    const fetchImpl = vi.fn(async (_url: string, _request: RequestInit) => new Response(JSON.stringify({ ok: true,
      project_id: "p", drawing_id: "d", drawing_version: { seq: 1 } }),
      { status: 201, headers: { "content-type": "application/json" } }));
    const client = new HttpAppRunClient({ baseUrl: "http://app.test", dispatchSecret: "secret",
      fetchImpl: fetchImpl as unknown as typeof fetch });
    const result = await client.createBlankDrawing("t", { target: "current_project" },
      { sessionId: "s", turnId: "turn" }, "blank-key");
    expect(result.ok).toBe(true);
    const [url, request] = fetchImpl.mock.calls[0]!;
    expect(url).toBe("http://app.test/api/projects/blank-drawing");
    expect(new Headers(request.headers).get("x-authority-turn-id")).toBe("turn");
    expect(new Headers(request.headers).get("idempotency-key")).toBe("blank-key");
  });
});
