// P4-S2 per-turn USD budget (money path). Hermetic: a scripted fake Agent SDK, no
// network, no real credential. Asserts the wire order turn_usage -> turn_complete
// on every cap path, and that a turn without a budget is unchanged.
import { describe, expect, it, vi } from "vitest";
import {
  AgentSdkTurnRunner,
  estimateStepUsd,
  type AgentSdkTurnRunnerOptions,
} from "../src/ports/impl/agentSdkTurnRunner.js";
import type { ConverseTurnInput, HarnessTurnEvent } from "../src/ports/index.js";
import { validateConverseTurnInput } from "../src/server.js";
import { ConverseSdkRunner, usdToUnits } from "../src/ports/impl/converseSdkRunner.js";
import { AgentSdkRunner } from "../src/ports/impl/agentSdkRunner.js";
import { SpineTurnAdapter } from "../src/agent/spineTurnAdapter.js";
import { FakeAppRunClient } from "../src/ports/fakes/fakeAppRunClient.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeOAuthGrantProvider } from "../src/ports/fakes/fakeOAuthGrant.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";
import { ConverseLoop, type ConverseMessageInput, type ConversePorts } from "../src/agent/converseLoop.js";
import { OpenAiConverseRunner } from "../src/ports/impl/openaiConverseRunner.js";

// The AUTHOR runner loads the real SDK module by name (no seam); capture its options.
const authorSdk = vi.hoisted(() => ({ options: [] as Array<Record<string, unknown>> }));
vi.mock("@anthropic-ai/claude-agent-sdk", () => ({
  query: ({ options }: { options: Record<string, unknown> }) => {
    authorSdk.options.push(options);
    return (async function* () {
      throw new Error("fixture_stop");
    })();
  },
  tool: (name: string) => ({ name }),
  createSdkMcpServer: (options: Record<string, unknown>) => ({ ...options }),
}));

type Chain = { optional(): Chain; min(): Chain; max(): Chain };
function chain(): Chain {
  const o: Chain = { optional: () => o, min: () => o, max: () => o };
  return o;
}
const fakeZod = {
  z: { string: chain, number: chain, boolean: chain, unknown: chain, enum: chain, record: chain, array: chain, object: chain },
};

function fakeSdk(messages: unknown[]) {
  return {
    query: ({ options }: { options: { abortController: AbortController } }) =>
      (async function* () {
        for (const m of messages) {
          if (options.abortController.signal.aborted) return;
          yield m;
        }
      })(),
    createSdkMcpServer: () => ({}),
    tool: (name: string) => ({ name }),
  };
}

function assistant(text: string, usage: Record<string, number>) {
  return { type: "assistant", message: { content: [{ type: "text", text }], usage } };
}

const RESULT = {
  type: "result",
  subtype: "success",
  stop_reason: "end_turn",
  usage: { input_tokens: 10, output_tokens: 5, cache_creation_input_tokens: 0 },
  total_cost_usd: 0.001,
};

function runner(messages: unknown[], opts: AgentSdkTurnRunnerOptions = {}) {
  return new AgentSdkTurnRunner(
    {
      oauth: { getGrant: async () => ({ kind: "api_key", apiKey: "fixture" }) },
      tenantRepo: {},
      broker: {},
    } as never,
    { ...opts, sdkImport: async () => fakeSdk(messages), zodImport: async () => fakeZod },
  );
}

function turn(extra: Record<string, unknown> = {}): ConverseTurnInput {
  return {
    tenant_id: "t1",
    session_id: "s1",
    turn_id: "turn1",
    drawing_id: "d1",
    messages: [],
    text: "hello",
    model: "claude-sonnet-5-5",
    ...extra,
  } as ConverseTurnInput;
}

async function collect(it: AsyncIterable<HarnessTurnEvent>): Promise<HarnessTurnEvent[]> {
  const out: HarnessTurnEvent[] = [];
  for await (const ev of it) out.push(ev);
  return out;
}

describe("per-turn USD budget", () => {
  it("stops a turn that reaches budget_usd with turn_usage BEFORE turn_complete cap_hit", async () => {
    // Sonnet list price: 10k in x $3 + 2k out x $15 = $0.06 per step; budget $0.05.
    const step = { input_tokens: 10_000, output_tokens: 2_000 };
    const events = await collect(
      runner([assistant("one", step), assistant("two", step), RESULT]).runTurn(turn({ budget_usd: 0.05 })),
    );
    const types = events.map((e) => e.type);
    expect(types.slice(-2)).toEqual(["turn_usage", "turn_complete"]);
    const usage = events.at(-2)!.data as Record<string, number>;
    expect(usage.cost_tokens).toBe(12_000);
    expect(usage.total_cost_usd).toBeCloseTo(0.06, 4);
    expect(usage.total_cost_usd).toBeGreaterThanOrEqual(0.05);
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
    // The second step was never relayed.
    expect(events.filter((e) => e.type === "text_delta").map((e) => e.data.text)).toEqual(["one"]);
  });

  it("emits turn_usage on the existing cost-token cap path too", async () => {
    const events = await collect(
      runner([assistant("x", { input_tokens: 500, output_tokens: 10 }), RESULT], { maxTotalTokens: 100 })
        .runTurn(turn()),
    );
    expect(events.map((e) => e.type).slice(-2)).toEqual(["turn_usage", "turn_complete"]);
    const usage = events.at(-2)!.data as Record<string, number>;
    expect(usage.cost_tokens).toBe(510);
    expect(usage.total_cost_usd).toBeGreaterThan(0);
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
  });

  it("leaves a turn without budget_usd unchanged, and an unreached budget changes nothing", async () => {
    const script = [assistant("fine", { input_tokens: 10, output_tokens: 5 }), RESULT];
    const plain = await collect(runner(script).runTurn(turn()));
    expect(plain).toEqual([
      { type: "text_delta", data: { text: "fine" } },
      { type: "turn_usage", data: { cost_tokens: 15, total_cost_usd: 0.001 } },
      { type: "turn_complete", data: { stop_reason: "end_turn" } },
    ]);
    const budgeted = await collect(runner(script).runTurn(turn({ budget_usd: 1 })));
    expect(budgeted).toEqual(plain);
  });

  it("refuses a malformed budget_usd in the runner snapshot", async () => {
    for (const bad of [0, -1, Number.NaN, Number.POSITIVE_INFINITY, "1"]) {
      await expect(collect(runner([RESULT]).runTurn(turn({ budget_usd: bad })))).rejects.toThrow(
        "agent_sdk_turn_input_invalid",
      );
    }
  });

  it("prices unknown models at the most expensive family (fails closed)", () => {
    const usage = { input_tokens: 1_000_000 };
    expect(estimateStepUsd(usage, "claude-haiku-5-5")).toBe(1);
    expect(estimateStepUsd(usage, "claude-sonnet-5-5")).toBe(3);
    expect(estimateStepUsd(usage, undefined)).toBe(15);
    expect(estimateStepUsd(usage, "claude-fable-5")).toBe(15);
  });
});

describe("POST /turn budget_usd validation", () => {
  const base = { tenant_id: "t1", session_id: "s1", turn_id: "turn1", drawing_id: "d1", text: "hi" };

  it("forwards a positive budget_usd and omits it when absent", () => {
    const ok = validateConverseTurnInput({ ...base, budget_usd: 0.5 });
    expect(ok.ok && (ok.input as { budget_usd?: number }).budget_usd).toBe(0.5);
    const none = validateConverseTurnInput(base);
    expect(none.ok && "budget_usd" in none.input).toBe(false);
  });

  it("rejects a malformed budget_usd", () => {
    for (const bad of [0, -1, "0.5", null, Number.NaN]) {
      expect(validateConverseTurnInput({ ...base, budget_usd: bad }).ok).toBe(false);
    }
  });
});

// --------------------------------------------------------------------------- //
// P4-S2 part 2: the LIVE conversation path (SpineTurnAdapter -> ConverseLoop ->
// ConverseSdkRunner), driven end to end over a scripted SDK.
// --------------------------------------------------------------------------- //

type Step = { text: string; usage: Record<string, number> };

function converseSdk(steps: Step[], tail: unknown[] = []) {
  return {
    query: ({ options }: { options: Record<string, unknown> }) => {
      const abort = options.abortController as AbortController;
      return (async function* () {
        for (const step of steps) {
          if (abort.signal.aborted) return;
          yield { type: "stream_event", event: { type: "content_block_delta", delta: { type: "text_delta", text: step.text } } };
          yield { type: "assistant", session_id: "sdk-1", message: { content: [{ type: "text", text: step.text }], usage: step.usage } };
        }
        for (const message of tail) {
          if (abort.signal.aborted) return;
          yield message;
        }
      })();
    },
    tool: (name: string, _description: string, _shape: unknown, handler: unknown) => ({ name, handler }),
    createSdkMcpServer: (options: Record<string, unknown>) => ({ ...options }),
  };
}

const CONVERSE_RESULT = {
  type: "result",
  subtype: "success",
  num_turns: 1,
  usage: { input_tokens: 10, output_tokens: 5, cache_creation_input_tokens: 0 },
  total_cost_usd: 0.001,
};

async function converseTurn(sdk: unknown, extra: Record<string, unknown> = {}): Promise<HarnessTurnEvent[]> {
  const adapter = new SpineTurnAdapter({
    oauth: new FakeOAuthGrantProvider(),
    appRun: new FakeAppRunClient(),
    gate: new FakeGateClient(),
    store: new FakeSessionStore(),
    runnerFor: (grant) => new ConverseSdkRunner({ grant, sdkImport: async () => sdk }),
  });
  return collect(adapter.runTurn({
    tenant_id: "demo-tenant",
    session_id: "app-1",
    turn_id: "turn-1",
    drawing_id: "rooftop_demo",
    text: "hello",
    messages: [],
    model: "claude-sonnet-5-5",
    ...extra,
  } as ConverseTurnInput));
}

function texts(events: HarnessTurnEvent[]): unknown[] {
  return events.filter((e) => e.type === "text_delta").map((e) => e.data.text);
}

describe("per-turn USD budget on the live conversation runner", () => {
  it("stops a budgeted converse turn over budget with turn_usage BEFORE turn_complete cap_hit", async () => {
    // Sonnet list price: 10k in x $3 + 2k out x $15 = $0.06 per step; budget $0.05.
    const step = { input_tokens: 10_000, output_tokens: 2_000 };
    const events = await converseTurn(
      converseSdk([{ text: "one", usage: step }, { text: "two", usage: step }], [CONVERSE_RESULT]),
      { budget_usd: 0.05 },
    );
    const types = events.map((e) => e.type);
    const usageAt = types.indexOf("turn_usage");
    expect(usageAt).toBeGreaterThanOrEqual(0);
    expect(usageAt).toBeLessThan(types.indexOf("turn_complete"));
    expect(types.at(-1)).toBe("turn_complete");
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
    const usage = events[usageAt].data as Record<string, unknown>;
    expect(usage.cost_tokens).toBe(12_000);
    expect(usage.total_cost_usd).toBe(0.06);
    expect(usage.unmetered ?? []).not.toContain("cost_tokens");
    const error = events.find((e) => e.type === "error")!.data.error as Record<string, unknown>;
    expect(error.error_code).toBe("cap_hit");
    // The step after the one that reached the budget was never relayed.
    expect(texts(events)).toEqual(["one"]);
  });

  it("counts in integer units, so steps a float sum would under-count still trip the budget", async () => {
    // Haiku input $1/MTok: $0.70 + $0.10 is 0.7999999999999999 in floats, < 0.8.
    const events = await converseTurn(
      converseSdk([
        { text: "a", usage: { input_tokens: 700_000 } },
        { text: "b", usage: { input_tokens: 100_000 } },
        { text: "c", usage: { input_tokens: 1 } },
      ], [CONVERSE_RESULT]),
      { budget_usd: 0.8, model: "claude-haiku-5-5" },
    );
    expect(texts(events)).toEqual(["a", "b"]);
    expect(events.find((e) => e.type === "turn_usage")!.data.total_cost_usd).toBe(0.8);
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
    expect(0.7 + 0.1 < 0.8).toBe(true); // the float trap this guards against
    expect(usdToUnits(0.7, "floor") + usdToUnits(0.1, "floor")).toBe(usdToUnits(0.8, "floor"));
  });

  it("prefers an SDK-reported running cost over the token estimate", async () => {
    const events = await converseTurn(
      converseSdk([{ text: "one", usage: { input_tokens: 10, output_tokens: 5 } }], [
        { type: "system", subtype: "status", total_cost_usd: 0.2 },
        { type: "stream_event", event: { type: "content_block_delta", delta: { type: "text_delta", text: "late" } } },
        CONVERSE_RESULT,
      ]),
      { budget_usd: 0.1 },
    );
    expect(texts(events)).toEqual(["one"]);
    expect(events.find((e) => e.type === "turn_usage")!.data.total_cost_usd).toBe(0.2);
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
  });

  it("caps a turn whose terminal result reports a cumulative cost at or above the budget", async () => {
    // The step estimate stays far under $0.10; only the result's total_cost_usd reaches it.
    const events = await converseTurn(
      converseSdk([{ text: "one", usage: { input_tokens: 10, output_tokens: 5 } }], [
        { ...CONVERSE_RESULT, total_cost_usd: 0.2 },
      ]),
      { budget_usd: 0.1 },
    );
    const types = events.map((e) => e.type);
    const usageAt = types.indexOf("turn_usage");
    const errorAt = types.indexOf("error");
    expect(usageAt).toBeGreaterThanOrEqual(0);
    expect(errorAt).toBeGreaterThan(usageAt);
    expect(types.indexOf("turn_complete")).toBeGreaterThan(errorAt);
    expect(types.at(-1)).toBe("turn_complete");
    expect(events[usageAt].data.total_cost_usd).toBe(0.2);
    expect((events[errorAt].data.error as Record<string, unknown>).error_code).toBe("cap_hit");
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
    expect(texts(events)).toEqual(["one"]);
  });

  it("leaves a converse turn without budget_usd unchanged, and an unreached budget changes nothing", async () => {
    const script = (): unknown => converseSdk([{ text: "fine", usage: { input_tokens: 10, output_tokens: 5 } }], [CONVERSE_RESULT]);
    const plain = await converseTurn(script());
    expect(plain.map((e) => e.type)).toEqual(["text_delta", "turn_usage", "turn_complete"]);
    expect(plain.at(-1)!.data).toEqual({ stop_reason: "end_turn" });
    expect(plain[1].data.total_cost_usd).toBe(0.001);
    expect(await converseTurn(script(), { budget_usd: 1 })).toEqual(plain);
  });

  it("the existing SDK-turn cap path already emits turn_usage before turn_complete cap_hit", async () => {
    const events = await converseTurn(converseSdk([{ text: "x", usage: { input_tokens: 10, output_tokens: 5 } }], [
      { ...CONVERSE_RESULT, subtype: "error_max_turns" },
    ]));
    const types = events.map((e) => e.type);
    expect(types.indexOf("turn_usage")).toBeGreaterThanOrEqual(0);
    expect(types.indexOf("turn_usage")).toBeLessThan(types.indexOf("turn_complete"));
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
  });

  it("refuses a malformed budget_usd before any stream (fails closed)", async () => {
    for (const bad of [0, -1, Number.NaN, Number.POSITIVE_INFINITY, "0.5", null]) {
      await expect(converseTurn(converseSdk([], [CONVERSE_RESULT]), { budget_usd: bad })).rejects.toThrow(
        "converse_turn_budget_invalid",
      );
    }
  });

  it("converts USD to integer units from the decimal form, flooring budgets and ceiling costs", () => {
    expect(usdToUnits(0.29, "floor")).toBe(29_000_000n);
    expect(usdToUnits(0.1 + 0.2, "floor")).toBe(30_000_000n);
    expect(usdToUnits(0.1 + 0.2, "ceil")).toBe(30_000_001n);
    expect(usdToUnits(1e-7, "floor")).toBe(10n);
    expect(usdToUnits(1.5e-9, "ceil")).toBe(1n);
    expect(usdToUnits(1.5e-9, "floor")).toBe(0n);
    expect(() => usdToUnits(Number.NaN, "floor")).toThrow("converse_turn_budget_invalid");
    expect(() => usdToUnits(-1, "floor")).toThrow("converse_turn_budget_invalid");
  });
});

// --------------------------------------------------------------------------- //
// P4-S2 fix 2 (S2b-1..S2b-5) on the live ConverseSdkRunner path.
// --------------------------------------------------------------------------- //

const SONNET_STEP = { input_tokens: 10_000, output_tokens: 2_000 }; // $0.06 at Sonnet list price

/** Like converseSdk, then a mid-stream throw instead of a result message. */
function faultingSdk(steps: Step[]) {
  return {
    query: ({ options }: { options: Record<string, unknown> }) => {
      const abort = options.abortController as AbortController;
      return (async function* () {
        for (const step of steps) {
          if (abort.signal.aborted) return;
          yield { type: "stream_event", event: { type: "content_block_delta", delta: { type: "text_delta", text: step.text } } };
          yield { type: "assistant", session_id: "sdk-1", message: { content: [{ type: "text", text: step.text }], usage: step.usage } };
        }
        throw new Error("fixture_stream_fault");
      })();
    },
    tool: (name: string, _description: string, _shape: unknown, handler: unknown) => ({ name, handler }),
    createSdkMcpServer: (options: Record<string, unknown>) => ({ ...options }),
  };
}

function abortError(): Error {
  const e = new Error("The operation was aborted");
  e.name = "AbortError";
  return e;
}

/** An SDK whose stream rejects with AbortError on next() or return() once its abort signal fired. */
function abortingSdk(steps: Step[]) {
  return {
    query: ({ options }: { options: Record<string, unknown> }) => {
      const abort = options.abortController as AbortController;
      const queue: unknown[] = steps.flatMap((step) => [
        { type: "stream_event", event: { type: "content_block_delta", delta: { type: "text_delta", text: step.text } } },
        { type: "assistant", session_id: "sdk-1", message: { content: [{ type: "text", text: step.text }], usage: step.usage } },
      ]);
      queue.push(CONVERSE_RESULT);
      const iterator: AsyncIterableIterator<unknown> = {
        [Symbol.asyncIterator]: () => iterator,
        next: async () => {
          if (abort.signal.aborted) throw abortError();
          return queue.length ? { done: false, value: queue.shift() } : { done: true, value: undefined };
        },
        return: async () => {
          if (abort.signal.aborted) throw abortError();
          return { done: true, value: undefined };
        },
      };
      return iterator;
    },
    tool: (name: string, _description: string, _shape: unknown, handler: unknown) => ({ name, handler }),
    createSdkMcpServer: (options: Record<string, unknown>) => ({ ...options }),
  };
}

function usageOf(events: HarnessTurnEvent[]): Record<string, unknown> {
  const ev = events.find((e) => e.type === "turn_usage");
  expect(ev).toBeDefined();
  return ev!.data as Record<string, unknown>;
}

describe("S2b-1: a budgeted turn settles metered USD on every terminal path", () => {
  it("meters total_cost_usd and cost_tokens when the stream faults after a step", async () => {
    const events = await converseTurn(faultingSdk([{ text: "one", usage: SONNET_STEP }]), { budget_usd: 0.25 });
    const usage = usageOf(events);
    expect(usage.total_cost_usd).toBe(0.06);
    expect(usage.cost_tokens).toBe(12_000);
    expect(usage.unmetered ?? []).not.toContain("total_cost_usd");
    expect(usage.unmetered ?? []).not.toContain("cost_tokens");
    expect(events.at(-1)!.type).toBe("turn_complete");
  });

  it("meters total_cost_usd and cost_tokens when a rate_limit ends the turn with no result", async () => {
    const events = await converseTurn(
      converseSdk([{ text: "one", usage: SONNET_STEP }], [
        { type: "assistant", session_id: "sdk-1", error: "rate_limit", message: { content: [], usage: {} } },
        CONVERSE_RESULT,
      ]),
      { budget_usd: 0.25 },
    );
    const usage = usageOf(events);
    expect(usage.total_cost_usd).toBe(0.06);
    expect(usage.cost_tokens).toBe(12_000);
    expect(usage.unmetered ?? []).not.toContain("total_cost_usd");
    expect(usage.unmetered ?? []).not.toContain("cost_tokens");
    expect(events.at(-1)!.data).not.toEqual({ stop_reason: "cap_hit" });
  });

  it("leaves total_cost_usd unmetered when the stream faults before any message (fails closed)", async () => {
    const events = await converseTurn(faultingSdk([]), { budget_usd: 0.25 });
    const usage = usageOf(events);
    expect(usage.total_cost_usd).toBeUndefined();
    expect(usage.unmetered).toContain("total_cost_usd");
  });
});

describe("S2b-3: an AbortError while tearing down a capped stream is the cap, never internal", () => {
  it("ends turn_usage -> error{cap_hit} -> turn_complete{cap_hit}", async () => {
    const events = await converseTurn(
      abortingSdk([{ text: "one", usage: SONNET_STEP }, { text: "two", usage: SONNET_STEP }]),
      { budget_usd: 0.05 },
    );
    const types = events.map((e) => e.type);
    expect(types.slice(-3)).toEqual(["turn_usage", "error", "turn_complete"]);
    expect((events.at(-2)!.data.error as Record<string, unknown>).error_code).toBe("cap_hit");
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
    expect(usageOf(events).total_cost_usd).toBe(0.06);
    for (const ev of events.filter((e) => e.type === "error")) {
      expect((ev.data.error as Record<string, unknown>).error_code).not.toBe("internal");
    }
    expect(texts(events)).toEqual(["one"]);
  });
});

describe("S2b-4: a capped approved-plan turn never dispatches the fallback author_tool", () => {
  const PLAN_ID = "budget-approved-plan";
  const PLAN = {
    schema: "leaf.build-plan.v1", target: "archicad", change_kind: "create", tool_name: "test-archicad",
    title: "Archicad tally", summary: "Count the current selection", behavior: ["Read the current selection"],
    inputs: [], output: "Element count", capabilities: ["drawing.read"], undo: "", assumptions: [], acceptance: [], answers: {},
  };

  async function approvedPlanTurn(confirmRunner: ConversePorts["runner"], budgetUsd?: number) {
    const store = new FakeSessionStore();
    const appRun = new FakeAppRunClient();
    const authorToolFromPlan = vi.fn(async () => ({
      contract: "leaf.customization-stage-job.v1",
      change_set_id: "e37919b5-5ccc-4731-8a1c-7f381d5d0954",
      status: "queued",
      tool_target: "archicad",
    }));
    Object.assign(appRun, { authorToolFromPlan });
    const check = vi.fn<ConversePorts["gate"]["check"]>(async (action) => action === "propose_build_plan"
      ? { decision: "awaiting_approval", confirmation_id: PLAN_ID }
      : { decision: "allow" });
    let turnNo = 0;
    const runner: ConversePorts["runner"] = {
      async *run(input) {
        turnNo += 1;
        if (turnNo === 1) {
          await input.tools.execute("propose_plan", { plan: PLAN });
          yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
          return;
        }
        yield* confirmRunner.run(input);
      },
    };
    const loop = new ConverseLoop({ runner, appRun, store, gate: { check } } as unknown as ConversePorts);
    const session = await loop.createOrGetSession("budget-tenant", "rooftop_demo");
    const send = async (input: Pick<ConverseMessageInput, "text" | "confirm" | "budgetUsd">) => {
      const { turnId, done } = await loop.handleMessage({
        ...input, sessionId: session.session_id, tenantId: "budget-tenant",
        contextPacket: { inline_authoring: { plan_mode: true } },
        authoritySessionId: "app-budget-session",
        authorityTurnId: input.confirm ? "app-confirm-turn" : "app-propose-turn",
      });
      await done;
      return (await store.eventsAfter(session.session_id, 0)).filter((event) => event.turn_id === turnId);
    };
    const proposed = await send({ text: "Build an Archicad tally" });
    expect(proposed.find((event) => event.type === "plan_proposed")?.data).toMatchObject({ confirmation_id: PLAN_ID });
    const events = await send({
      confirm: { confirmationId: PLAN_ID, approved: true },
      ...(budgetUsd !== undefined ? { budgetUsd } : {}),
    });
    return { events, authorToolFromPlan };
  }

  it("dispatches nothing when the model hits budget_usd without calling author_tool", async () => {
    const grant = await new FakeOAuthGrantProvider().getGrant("budget-tenant");
    const sdkRunner = new ConverseSdkRunner({
      grant,
      model: "claude-sonnet-5-5",
      sdkImport: async () => converseSdk(
        [{ text: "one", usage: SONNET_STEP }, { text: "two", usage: SONNET_STEP }], [CONVERSE_RESULT]),
    });
    const { events, authorToolFromPlan } = await approvedPlanTurn(sdkRunner, 0.05);
    expect(authorToolFromPlan).toHaveBeenCalledTimes(0);
    const complete = events.filter((e) => e.type === "turn_complete").at(-1)!;
    expect(complete.data).toMatchObject({ stop_reason: "cap_hit" });
  });

  it("still dispatches the fallback once on a normal end_turn (control)", async () => {
    const { authorToolFromPlan } = await approvedPlanTurn({
      async *run() {
        yield { type: "done", stopReason: "end_turn", sdkSessionId: null };
      },
    });
    expect(authorToolFromPlan).toHaveBeenCalledTimes(1);
  });
});

describe("S2b-5: a budgeted turn on an unmetered provider runner fails closed", () => {
  it("SpineTurnAdapter refuses before emitting any event", async () => {
    const sdk = converseSdk([{ text: "one", usage: SONNET_STEP }], [CONVERSE_RESULT]);
    const tenantRunner = { run: vi.fn() };
    const adapter = new SpineTurnAdapter({
      oauth: new FakeOAuthGrantProvider(),
      appRun: new FakeAppRunClient(),
      gate: new FakeGateClient(),
      store: new FakeSessionStore(),
      runnerFor: (grant) => new ConverseSdkRunner({ grant, sdkImport: async () => sdk }),
      tenantRunnerFor: async () => ({ runner: tenantRunner as never, secrets: [] }),
    });
    const seen: HarnessTurnEvent[] = [];
    await expect((async () => {
      for await (const ev of adapter.runTurn({
        tenant_id: "demo-tenant", session_id: "app-1", turn_id: "turn-1", drawing_id: "rooftop_demo",
        text: "hello", messages: [], model: "claude-sonnet-5-5", budget_usd: 0.25,
      } as ConverseTurnInput)) seen.push(ev);
    })()).rejects.toThrow("converse_turn_budget_unsupported_provider");
    expect(seen).toEqual([]);
    expect(tenantRunner.run).not.toHaveBeenCalled();
  });

  it("OpenAiConverseRunner refuses a budgetUsd before any model call", async () => {
    const fetchImpl = vi.fn<typeof fetch>(async () => Response.json({}));
    const openai = new OpenAiConverseRunner({ apiKey: "fixture", model: "gpt-fixture", fetchImpl } as never);
    await expect(collect(openai.run({ budgetUsd: 0.25 } as never) as AsyncIterable<HarnessTurnEvent>))
      .rejects.toThrow("converse_turn_budget_unsupported_provider");
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});

describe("author runner defence in depth (S-1)", () => {
  it("passes tools: [] to the SDK query while keeping its MCP tools", async () => {
    authorSdk.options.length = 0;
    await new AgentSdkRunner({ maxWallTimeMs: 5_000 }).run({
      description: "fixture",
      systemPrompt: "fixture",
      repoDir: ".",
      grant: { kind: "api_key", apiKey: "fixture" },
      toolset: {},
    } as never).catch(() => undefined);
    expect(authorSdk.options).toHaveLength(1);
    const options = authorSdk.options[0];
    expect(options.tools).toEqual([]);
    expect(Object.keys(options.mcpServers as Record<string, unknown>)).toContain("author");
    expect(options.allowedTools).toEqual(expect.arrayContaining([expect.stringMatching(/^mcp__author__/)]));
  });
});
