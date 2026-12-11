import { describe, expect, it } from "vitest";
import { ConverseLoop, STUDIO_PLATFORM_EDIT_DENIED } from "../src/agent/converseLoop.js";
import { SPINE_SYSTEM_PROMPT, studioDirectPrompt } from "../src/agent/spineSystemPrompt.js";
import { FakeAppRunClient } from "../src/ports/fakes/fakeAppRunClient.js";
import { FakeConverseRunner } from "../src/ports/fakes/fakeConverseRunner.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";

const STUDIO_DIRECT_PACKET = { inline_authoring: { studio_direct: true } };

async function turn(contextPacket: Record<string, unknown>, text: string) {
  const runner = new FakeConverseRunner();
  const gate = new FakeGateClient();
  const store = new FakeSessionStore();
  const loop = new ConverseLoop({ runner, appRun: new FakeAppRunClient(), gate, store });
  const session = await loop.createOrGetSession("demo-tenant", "rooftop_demo");
  const { turnId, done } = await loop.handleMessage({
    sessionId: session.session_id, tenantId: "demo-tenant", text, contextPacket,
  });
  await done;
  const events = (await store.eventsAfter(session.session_id, 0)).filter(ev => ev.turn_id === turnId);
  return { runner, gate, events };
}

describe("customize_platform in Studio sessions", () => {
  it("is hidden from the model and refused when a studio_direct turn forces it", async () => {
    const { runner, gate, events } = await turn(STUDIO_DIRECT_PACKET, "CUSTOMIZE:AddTestButton");
    const run = runner.runs[0]!;
    expect(run.tools.list()).not.toContain("customize_platform");

    const text = events.filter(ev => ev.type === "text_delta").map(ev => String(ev.data.text)).join("");
    expect(text).toContain(STUDIO_PLATFORM_EDIT_DENIED);
    expect(gate.checks.some(check => check.action === "customize_platform")).toBe(false);
    expect(events.some(ev => ev.type === "tool_call" && ev.data.tool === "customize_platform")).toBe(false);

    // The executor refuses on its own too, even if a runner skipped canUseTool.
    const direct = await run.tools.execute("customize_platform", { op: "propose", title: "x", edits: [] });
    expect(direct.isError).toBe(true);
    expect(direct.content).toContain(STUDIO_PLATFORM_EDIT_DENIED);
    expect(gate.checks.some(check => check.action === "customize_platform")).toBe(false);

    expect(run.systemPrompt).toContain("NEVER call or offer customize_platform");
    expect(studioDirectPrompt(STUDIO_DIRECT_PACKET)).toContain("customize_platform is unavailable here");
  });

  it("stays available to non-Studio sessions", async () => {
    const { runner } = await turn({}, "hello");
    const run = runner.runs[0]!;
    expect(run.tools.list()).toContain("customize_platform");
    const verdict = await run.canUseTool("mcp__spine__customize_platform", { op: "list" });
    expect(verdict.behavior).toBe("allow");
    expect(SPINE_SYSTEM_PROMPT).toContain("Test tool button in the Builds");
  });
});
