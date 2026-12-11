// P4-S2 per-turn USD budget (money path). Hermetic: a scripted fake Agent SDK, no
// network, no real credential. Asserts the wire order turn_usage -> turn_complete
// on every cap path, and that a turn without a budget is unchanged.
import { afterEach, describe, expect, it, vi } from "vitest";
import { execFileSync } from "node:child_process";
import { rmSync } from "node:fs";
import type { Server } from "node:http";
import type { AddressInfo } from "node:net";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import {
  AgentSdkTurnRunner,
  estimateStepUsd,
  type AgentSdkTurnRunnerOptions,
} from "../src/ports/impl/agentSdkTurnRunner.js";
import type { ConverseTurnInput, HarnessTurnEvent } from "../src/ports/index.js";
import { createHarness, validateConverseTurnInput } from "../src/server.js";
import { ConverseSdkRunner, usdToUnits } from "../src/ports/impl/converseSdkRunner.js";
import { AgentSdkRunner, markAuthorBudgetExhausted, withAuthorCost } from "../src/ports/impl/agentSdkRunner.js";
import { AppRunClientError, HttpAppRunClient } from "../src/ports/impl/appRunClient.js";
import { UsdBudgetMeter } from "../src/vendor/mushy-author/ports/impl/usdBudget.js";
import { FakeTenantRepoProvider } from "../src/ports/fakes/fakeTenantRepo.js";
import { FakeBrokerApsClient } from "../src/ports/fakes/fakeBrokerApsClient.js";
import { FakeAgentRunner } from "../src/ports/fakes/fakeAgentRunner.js";
import type { AgentGrant, AgentRunInput, AgentRunner, ConverseRunInput, HarnessPorts } from "../src/ports/index.js";
import { SpineTurnAdapter } from "../src/agent/spineTurnAdapter.js";
import { AuthorStandardServicesRunner, StandardServicesOAuthGrantProvider } from "../src/ports/impl/leafStandardServicesResolver.js";
import { GrantRequiredError } from "../src/ports/impl/oauthGrantProvider.js";
import { FakeAppRunClient } from "../src/ports/fakes/fakeAppRunClient.js";
import { FakeGateClient } from "../src/ports/fakes/fakeGateClient.js";
import { FakeOAuthGrantProvider } from "../src/ports/fakes/fakeOAuthGrant.js";
import { FakeSessionStore } from "../src/ports/fakes/fakeSessionStore.js";
import { ConverseLoop, type ConverseMessageInput, type ConversePorts } from "../src/agent/converseLoop.js";
import { OpenAiConverseRunner } from "../src/ports/impl/openaiConverseRunner.js";

// The AUTHOR runner loads the real SDK module by name (no seam); capture its options.
// A test may set `script` to stream those messages instead; `pulled` counts how many
// the runner actually consumed.
const authorSdk = vi.hoisted(() => ({
  options: [] as Array<Record<string, unknown>>,
  script: null as unknown[] | null,
  pulled: 0,
}));
vi.mock("@anthropic-ai/claude-agent-sdk", () => ({
  query: ({ options }: { options: Record<string, unknown> }) => {
    authorSdk.options.push(options);
    const script = authorSdk.script;
    const abort = options.abortController as AbortController | undefined;
    return (async function* () {
      if (!script) throw new Error("fixture_stop");
      for (const message of script) {
        if (abort?.signal.aborted) return;
        authorSdk.pulled += 1;
        yield message;
      }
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

// --------------------------------------------------------------------------- //
// P4-S2c-1: USD cap on the LIVE author runner, the /author wire contract, and author
// spend folded into the conversation turn's meter and turn_usage.
// --------------------------------------------------------------------------- //

const SENTINEL_KEY = "sk-ant-test-sentinel-1234567890abcdef";
const TENANT_REPO_FIXTURE = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "tenant-repo");
const STAGE_BODY = {
  description: "count entities per layer",
  changeSetId: "e37919b5-5ccc-4731-8a1c-7f381d5d0954",
  expectedBaseSha: "a".repeat(40),
  platformRelease: "fixture-release",
  workspaceContractDigest: "b".repeat(64),
  idempotencyKey: "fixture-key",
};

function captureLogs(): () => string {
  const lines: string[] = [];
  for (const method of ["log", "info", "warn", "error", "debug"] as const) {
    vi.spyOn(console, method).mockImplementation((...args: unknown[]) => {
      lines.push(args.map((a) => (a instanceof Error ? `${a.message} ${a.stack}` : String(a))).join(" "));
    });
  }
  return () => lines.join("\n");
}

function authorRunInput(extra: Record<string, unknown> = {}): AgentRunInput {
  return {
    description: "fixture",
    systemPrompt: "fixture",
    repoDir: ".",
    grant: { kind: "api_key", apiKey: "fixture" },
    toolset: {},
    ...extra,
  } as unknown as AgentRunInput;
}

async function runAuthor(runner: AgentSdkRunner, extra: Record<string, unknown> = {}): Promise<unknown> {
  return runner.run(authorRunInput(extra)).then(() => null, (error: unknown) => error);
}

describe("P4-S2c-1: live AgentSdkRunner USD cap", () => {
  afterEach(() => {
    authorSdk.script = null;
    authorSdk.pulled = 0;
    authorSdk.options.length = 0;
  });

  it("aborts before the next step once author spend reaches budgetUsd, carrying the spend", async () => {
    authorSdk.script = [assistant("one", SONNET_STEP), assistant("two", SONNET_STEP), RESULT];
    const runner = new AgentSdkRunner({ model: "claude-sonnet-5-5", maxWallTimeMs: 5_000 });
    const error = await runAuthor(runner, { budgetUsd: 0.05 }) as Record<string, unknown>;
    expect(error).toBeInstanceOf(Error);
    expect(error.authorBudgetExhausted).toBe(true);
    expect(error.authorCostUsd).toBe(0.06);
    expect(runner.lastRun!.total_cost_usd).toBe(0.06);
    expect(authorSdk.pulled).toBe(1); // the second step was never consumed
    // Non-enumerable: never serialized into a response or capture by accident.
    expect(Object.keys(error)).not.toContain("authorCostUsd");
  });

  it("leaves a run without budgetUsd unchanged", async () => {
    authorSdk.script = [assistant("one", SONNET_STEP), assistant("two", SONNET_STEP), RESULT];
    const runner = new AgentSdkRunner({ model: "claude-sonnet-5-5", maxWallTimeMs: 5_000 });
    const error = await runAuthor(runner) as Record<string, unknown>;
    expect(error).toBeInstanceOf(Error);
    expect(error.authorBudgetExhausted).toBeUndefined();
    expect(authorSdk.pulled).toBe(3);
    expect(runner.lastRun!.total_cost_usd).toBe(0.001);
    expect(String((error as unknown as Error).message)).toContain("without a validated tool");
  });

  it("refuses a malformed budgetUsd before any SDK query", async () => {
    for (const bad of [0, -1, Number.NaN, Number.POSITIVE_INFINITY, "0.5", null]) {
      const error = await runAuthor(new AgentSdkRunner({ maxWallTimeMs: 5_000 }), { budgetUsd: bad });
      expect((error as Error).message).toBe("agent_sdk_author_budget_invalid");
    }
    expect(authorSdk.options).toHaveLength(0);
  });
});

describe("P4-S2c-1: POST /author and /author/stage budget_usd and credential_grant", () => {
  let server: Server | undefined;

  afterEach(() => {
    server?.close();
    server = undefined;
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  function start(agentRunner: AgentRunner) {
    vi.stubEnv("LEAF_AUTHORED_EXECUTION", "1");
    const oauth = new FakeOAuthGrantProvider();
    const getGrant = vi.spyOn(oauth, "getGrant");
    const ports = {
      oauth,
      tenantRepo: new FakeTenantRepoProvider(TENANT_REPO_FIXTURE),
      broker: new FakeBrokerApsClient(),
      agentRunner,
    } as unknown as HarnessPorts;
    const harness = createHarness(ports, { auth: { enabled: false, secret: "" } });
    server = harness.listen(0);
    const baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    const post = async (path: string, body: Record<string, unknown>) => {
      const res = await fetch(`${baseUrl}${path}`, {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
      });
      const text = await res.text();
      return { status: res.status, text, json: JSON.parse(text) as Record<string, unknown> };
    };
    return { harness, post, getGrant, oauth };
  }

  it("threads budget_usd and credential_grant through /author with standard services enabled", async () => {
    const logs = captureLogs();
    const inputs: AgentRunInput[] = [];
    const fake = new FakeAgentRunner();
    const { post, getGrant, oauth } = start(new AuthorStandardServicesRunner({
      run: async (input) => { inputs.push(input); return fake.run(input); },
    }, true));
    const acquire = "acquireGrant" in oauth ? vi.spyOn(oauth as never, "acquireGrant" as never) : null;
    const res = await post("/author", {
      description: "count entities per layer",
      budget_usd: 0.19,
      credential_grant: { kind: "api_key", api_key: SENTINEL_KEY },
    });
    expect(res.status).toBe(200);
    expect(inputs).toHaveLength(1);
    expect(inputs[0].budgetUsd).toBe(0.19);
    expect(inputs[0].grant).toEqual({ kind: "api_key", apiKey: SENTINEL_KEY });
    expect(inputs[0].standardServicesContext).toBeUndefined();
    expect(getGrant).not.toHaveBeenCalled();
    if (acquire) expect(acquire).not.toHaveBeenCalled();
    expect(res.text).not.toContain(SENTINEL_KEY);
    expect(logs()).not.toContain(SENTINEL_KEY);
  });

  it("forwards budget_usd and credential_grant on /author/stage to AuthorLoop.stage", async () => {
    const logs = captureLogs();
    const { harness, post } = start(new FakeAgentRunner());
    const requests: Array<Record<string, unknown>> = [];
    vi.spyOn(harness.loop, "stage").mockImplementation(async (_tenant, _description, request) => {
      requests.push(request as unknown as Record<string, unknown>);
      return { receipt: { contract: "leaf.customization.v1" }, author_cost_usd: 0.04 } as never;
    });
    const res = await post("/author/stage", {
      ...STAGE_BODY, budget_usd: 0.19, credential_grant: { kind: "api_key", api_key: SENTINEL_KEY },
    });
    expect(res.status).toBe(200);
    expect(res.json.author_cost_usd).toBe(0.04);
    expect(requests).toHaveLength(1);
    expect(requests[0].budgetUsd).toBe(0.19);
    expect(requests[0].credentialGrant).toEqual({ kind: "api_key", apiKey: SENTINEL_KEY });
    expect(res.text).not.toContain(SENTINEL_KEY);
    expect(logs()).not.toContain(SENTINEL_KEY);
    // Unbudgeted: the stage request carries neither field (unchanged).
    await post("/author/stage", STAGE_BODY);
    expect("budgetUsd" in requests[1]).toBe(false);
    expect("credentialGrant" in requests[1]).toBe(false);
  });

  it("refuses budget_usd on a non-studio target (422) and a malformed budget_usd (400)", async () => {
    const { harness, post } = start(new FakeAgentRunner());
    const stage = vi.spyOn(harness.loop, "stage");
    for (const target of ["branch", "archicad"]) {
      expect((await post("/author/stage", { ...STAGE_BODY, target, budget_usd: 0.19 })).status).toBe(422);
    }
    expect((await post("/author", { description: "x", target: "branch", budget_usd: 0.19 })).status).toBe(422);
    for (const bad of [0, -1, "0.5", null]) {
      expect((await post("/author/stage", { ...STAGE_BODY, budget_usd: bad })).status).toBe(400);
      expect((await post("/author", { description: "x", budget_usd: bad })).status).toBe(400);
    }
    expect((await post("/author/stage", { ...STAGE_BODY, credential_grant: { kind: "nope" } })).status).toBe(400);
    expect(stage).not.toHaveBeenCalled();
  });

  it("maps author budget exhaustion to 402 with author_cost_usd and no reason", async () => {
    const capped = () => markAuthorBudgetExhausted(withAuthorCost(new Error("author_budget_exhausted"), 0.06));
    const { harness, post } = start({ run: async () => { throw capped(); } });
    // Through the real AuthorLoop: the runner's cap mark becomes the loop's 402.
    const built = await post("/author", { description: "count entities per layer", budget_usd: 0.05 });
    expect(built.status).toBe(402);
    expect(built.json.author_cost_usd).toBe(0.06);
    expect((built.json.error as Record<string, unknown>).message).toBe("author_budget_exhausted");
    expect((built.json.error as Record<string, unknown>).reason).toBeUndefined();
    // /author/stage relays the same 402 contract.
    const { AuthorLoopError } = await import("../src/agent/authorLoop.js");
    vi.spyOn(harness.loop, "stage").mockImplementation(async () => {
      throw withAuthorCost(new AuthorLoopError("author_budget_exhausted", 402), 0.14);
    });
    const staged = await post("/author/stage", { ...STAGE_BODY, budget_usd: 0.19 });
    expect(staged.status).toBe(402);
    expect(staged.json.author_cost_usd).toBe(0.14);
    expect((staged.json.error as Record<string, unknown>).message).toBe("author_budget_exhausted");
  });
});

describe("P4-S3 grant: per-turn credential_grant with standardServicesResolver", () => {
  const wireGrant = { kind: "api_key", api_key: SENTINEL_KEY } as const;
  let server: Server | undefined;
  let bareRoot: string | undefined;

  afterEach(() => {
    server?.close();
    if (bareRoot) rmSync(bareRoot, { recursive: true, force: true });
    server = undefined;
    bareRoot = undefined;
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  function missingMountedGrant() {
    const reject = async (tenantId: string) => { throw new GrantRequiredError(tenantId); };
    return { getGrant: vi.fn(reject), acquireGrant: vi.fn(reject), settleGrant: vi.fn(async () => {}) };
  }

  function spineWithServices(oauth: StandardServicesOAuthGrantProvider) {
    const resolve = vi.fn(async () => { throw new Error("unexpected standard services resolution"); });
    const run = vi.fn(async function* (input: ConverseRunInput) {
      yield { type: "text_delta", text: input.userMessage } as const;
      yield { type: "done", stopReason: "end_turn", sdkSessionId: null } as const;
    });
    const runnerFor = vi.fn((_grant: AgentGrant) => ({ run }));
    const adapter = new SpineTurnAdapter({
      oauth,
      standardServicesResolver: { resolve },
      appRun: new FakeAppRunClient(),
      gate: new FakeGateClient(),
      store: new FakeSessionStore(),
      runnerFor,
    });
    return { adapter, resolve, run, runnerFor };
  }

  it("runs a budgeted turn without reading a mounted grant or exposing the per-turn key", async () => {
    const logs = captureLogs();
    const grants = missingMountedGrant();
    const { adapter, resolve, run, runnerFor } = spineWithServices(new StandardServicesOAuthGrantProvider(grants));
    const events = await collect(adapter.runTurn(turn({
      credential_grant: wireGrant,
      budget_usd: 0.25,
      text: `hello ${SENTINEL_KEY}`,
    })));
    expect(events.at(-1)).toEqual({ type: "turn_complete", data: { stop_reason: "end_turn" } });
    expect(runnerFor).toHaveBeenCalledExactlyOnceWith({ kind: "api_key", apiKey: SENTINEL_KEY });
    expect(run).toHaveBeenCalledTimes(1);
    expect(run.mock.calls[0][0].standardServicesContext).toBeUndefined();
    expect(run.mock.calls[0][0].budgetUsd).toBe(0.25);
    expect(grants.getGrant).not.toHaveBeenCalled();
    expect(grants.acquireGrant).not.toHaveBeenCalled();
    expect(grants.settleGrant).not.toHaveBeenCalled();
    expect(resolve).not.toHaveBeenCalled();
    expect(JSON.stringify(events)).not.toContain(SENTINEL_KEY);
    expect(logs()).not.toContain(SENTINEL_KEY);
  });

  it("still rejects a turn without either a per-turn credential or a mounted grant", async () => {
    const grants = missingMountedGrant();
    const { adapter, runnerFor } = spineWithServices(new StandardServicesOAuthGrantProvider(grants));
    await expect(collect(adapter.runTurn(turn()))).rejects.toBeInstanceOf(GrantRequiredError);
    expect(grants.acquireGrant).toHaveBeenCalledExactlyOnceWith("t1");
    expect(runnerFor).not.toHaveBeenCalled();
  });

  it("still passes the mounted grant's services context and settles its lease", async () => {
    const grant = { kind: "oauth", oauthToken: "fixture-mounted-grant" } as const;
    const grants = {
      ...missingMountedGrant(),
      acquireGrant: vi.fn(async () => ({ grant, account_id: "acct-1", lease_id: "lease-1" })),
    };
    const { adapter, run, runnerFor } = spineWithServices(new StandardServicesOAuthGrantProvider(grants));
    await collect(adapter.runTurn(turn()));
    expect(runnerFor).toHaveBeenCalledExactlyOnceWith(grant);
    expect(run).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      standardServicesContext: {
        tenant_id: "t1", session_id: "s1", subscription_mount_id: "acct-1",
        authority_session_id: "s1", authority_turn_id: "turn1",
      },
    }));
    expect(grants.settleGrant).toHaveBeenCalledExactlyOnceWith("t1", "lease-1", expect.objectContaining({
      stop_reason: "end_turn",
    }));
  });

  it("stages with a per-turn grant and still validates authority headers and mounted grants", async () => {
    vi.stubEnv("LEAF_AUTHORED_EXECUTION", "1");
    vi.stubEnv("LEAF_TENANT_MCP_BROKER_URL", "https://staging-api.leafdesign.ai");
    const logs = captureLogs();
    const tenantId = "p4-s3-tenant";
    const tenantRepo = new FakeTenantRepoProvider(TENANT_REPO_FIXTURE);
    const { dir } = await tenantRepo.bare(tenantId);
    bareRoot = dirname(dir);
    const expectedBaseSha = execFileSync("git", ["rev-parse", "refs/heads/main"], { cwd: dir, encoding: "utf8" }).trim();
    const grants = missingMountedGrant();
    const fake = new FakeAgentRunner();
    const run = vi.spyOn(fake, "run");
    const recordStaged = vi.fn(async () => {});
    const harness = createHarness({
      oauth: new StandardServicesOAuthGrantProvider(grants),
      tenantRepo,
      broker: new FakeBrokerApsClient(),
      agentRunner: new AuthorStandardServicesRunner(fake, true),
      customizationCoordination: { recordStaged, authorizePublish: async () => {} },
    }, { auth: { enabled: false, secret: "" } });
    server = harness.listen(0);
    const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/author/stage`;
    const authority = { "X-Authority-Session-Id": "app-session", "X-Authority-Turn-Id": "app-turn" };
    const post = (headers: Record<string, string>, body: Record<string, unknown>) => fetch(url, {
      method: "POST",
      headers: { "content-type": "application/json", ...headers },
      body: JSON.stringify({ ...STAGE_BODY, tenant_id: tenantId, expectedBaseSha, ...body }),
    });
    const spend = { credential_grant: wireGrant, budget_usd: 0.19 };

    const staged = await post(authority, spend);
    const stagedText = await staged.text();
    expect(staged.status, stagedText).toBe(200);
    expect(run).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      grant: { kind: "api_key", apiKey: SENTINEL_KEY }, budgetUsd: 0.19,
    }));
    expect(run.mock.calls[0][0].standardServicesContext).toBeUndefined();
    expect(recordStaged).toHaveBeenCalledTimes(1);
    expect(grants.acquireGrant).not.toHaveBeenCalled();
    expect(grants.getGrant).not.toHaveBeenCalled();

    const missingHeaders = await post({}, spend);
    expect(missingHeaders.status).toBe(409);
    expect(await missingHeaders.text()).not.toContain(SENTINEL_KEY);

    const missingGrant = await post(authority, {
      changeSetId: "7e22b08a-dbb5-47ed-8477-9154dcf5bf02", idempotencyKey: "mounted-fixture-key",
    });
    expect(missingGrant.status).toBe(401);
    expect(await missingGrant.json()).toMatchObject({ grant_required: true });
    expect(grants.acquireGrant).toHaveBeenCalledExactlyOnceWith(tenantId);
    expect(run).toHaveBeenCalledTimes(1);
    expect(stagedText).not.toContain(SENTINEL_KEY);
    expect(logs()).not.toContain(SENTINEL_KEY);
  });
});

// A converse SDK that can call spine tool handlers between steps, the way the real
// SDK runs a tool_use block before the next model step.
type ConverseScriptItem =
  | { step: Step }
  | { author: Array<Record<string, unknown>>; parallel?: boolean }
  | { message: unknown };
type ToolCallResult = { content: Array<{ type: string; text: string }>; isError?: boolean };

function toolSdk(script: ConverseScriptItem[], toolResults: ToolCallResult[]) {
  return {
    query: ({ options }: { options: Record<string, unknown> }) => {
      const abort = options.abortController as AbortController;
      const servers = options.mcpServers as Record<string, { tools?: Array<{ name: string; handler: (a: Record<string, unknown>) => Promise<ToolCallResult> }> }>;
      const authorTool = () => servers.spine.tools!.find((t) => t.name === "author_tool")!.handler;
      return (async function* () {
        for (const item of script) {
          if (abort.signal.aborted) return;
          if ("step" in item) {
            yield { type: "stream_event", event: { type: "content_block_delta", delta: { type: "text_delta", text: item.step.text } } };
            yield { type: "assistant", session_id: "sdk-1", message: { content: [{ type: "text", text: item.step.text }], usage: item.step.usage } };
          } else if ("author" in item) {
            const handler = authorTool();
            if (item.parallel) toolResults.push(...await Promise.all(item.author.map((args) => handler(args))));
            else for (const args of item.author) toolResults.push(await handler(args));
          } else {
            yield item.message;
          }
        }
      })();
    },
    tool: (name: string, _description: string, _shape: unknown, handler: unknown) => ({ name, handler }),
    createSdkMcpServer: (options: Record<string, unknown>) => ({ ...options }),
  };
}

async function budgetedAuthorTurn(script: ConverseScriptItem[], appRun: FakeAppRunClient, budgetUsd?: number) {
  const toolResults: ToolCallResult[] = [];
  const store = new FakeSessionStore();
  const grant = await new FakeOAuthGrantProvider().getGrant("budget-tenant");
  const runner = new ConverseSdkRunner({
    grant, model: "claude-sonnet-5-5", sdkImport: async () => toolSdk(script, toolResults),
  });
  const gate = { check: async () => ({ decision: "allow" as const }) };
  const loop = new ConverseLoop({ runner, appRun, store, gate } as unknown as ConversePorts, { model: "claude-sonnet-5-5" });
  const session = await loop.createOrGetSession("budget-tenant", "rooftop_demo");
  const { turnId, done } = await loop.handleMessage({
    text: "build a panel gap checker",
    sessionId: session.session_id,
    tenantId: "budget-tenant",
    contextPacket: {},
    authoritySessionId: "app-budget-session",
    authorityTurnId: "app-budget-turn",
    ...(budgetUsd !== undefined ? { budgetUsd } : {}),
  });
  await done;
  const events = (await store.eventsAfter(session.session_id, 0))
    .filter((event) => event.turn_id === turnId) as unknown as HarnessTurnEvent[];
  return { events, toolResults };
}

const AUTHORED = { tool: { name: "panel-gap-checker", capabilities: ["drawing.read"] }, preview: "Created.", source: "harness" };
const STEP_ONE: ConverseScriptItem = { step: { text: "one", usage: SONNET_STEP } }; // $0.06
const AUTHOR_CALL = { description: "build a panel gap checker" };

describe("P4-S2c-1: author_tool spend is charged to the turn's budget", () => {
  it("forwards the remaining budget and folds author spend into turn_usage", async () => {
    const appRun = new FakeAppRunClient();
    appRun.authorResponder = () => ({ ...AUTHORED, author_cost_usd: 0.14 });
    const { events } = await budgetedAuthorTurn([
      STEP_ONE,
      { author: [AUTHOR_CALL] },
      { step: { text: "two", usage: { input_tokens: 10, output_tokens: 5 } } },
      { message: { ...CONVERSE_RESULT, total_cost_usd: 0.08 } },
    ], appRun, 0.25);
    expect(appRun.authorCalls).toHaveLength(1);
    expect(appRun.authorCalls[0].budgetUsd).toBe(0.19);
    expect(usageOf(events).total_cost_usd).toBe(0.22); // 0.08 + 0.14: author spend is not lost
    expect(events.at(-1)!.data).toEqual({ stop_reason: "end_turn" });
    expect(texts(events)).toEqual(["one", "two"]);
  });

  it("caps the turn when author spend exhausts the budget, before any further converse step", async () => {
    const appRun = new FakeAppRunClient();
    appRun.authorResponder = () => ({ ...AUTHORED, author_cost_usd: 0.19 });
    const { events } = await budgetedAuthorTurn([
      STEP_ONE,
      { author: [AUTHOR_CALL] },
      { step: { text: "two", usage: SONNET_STEP } },
      { message: CONVERSE_RESULT },
    ], appRun, 0.25);
    const types = events.map((e) => e.type);
    expect(types.slice(-3)).toEqual(["turn_usage", "error", "turn_complete"]);
    expect(usageOf(events).total_cost_usd).toBe(0.25);
    expect((events.at(-2)!.data.error as Record<string, unknown>).error_code).toBe("cap_hit");
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
    expect(texts(events)).toEqual(["one"]);
  });

  it("refuses an author_tool call once the budget is spent, without calling the app", async () => {
    const appRun = new FakeAppRunClient();
    appRun.authorResponder = () => ({ ...AUTHORED, author_cost_usd: 0.19 });
    const { toolResults } = await budgetedAuthorTurn([
      STEP_ONE,
      { author: [AUTHOR_CALL, { description: "and another" }] },
    ], appRun, 0.25);
    expect(appRun.authorCalls).toHaveLength(1);
    expect(toolResults[1].isError).toBe(true);
    expect(toolResults[1].content[0].text).toContain("budget_exhausted");
  });

  it("refuses a parallel author_tool call while one is in flight", async () => {
    const appRun = new FakeAppRunClient();
    appRun.authorResponder = async () => {
      await new Promise((resolve) => setTimeout(resolve, 5));
      return { ...AUTHORED, author_cost_usd: 0.05 };
    };
    const { toolResults } = await budgetedAuthorTurn([
      STEP_ONE,
      { author: [AUTHOR_CALL, { description: "a parallel one" }], parallel: true },
      { message: CONVERSE_RESULT },
    ], appRun, 0.25);
    expect(appRun.authorCalls).toHaveLength(1);
    expect(toolResults.filter((r) => r.isError).map((r) => r.content[0].text)).toEqual(
      [expect.stringContaining("budget_in_flight")],
    );
  });

  it("charges the spend a failed author call reports", async () => {
    const appRun = new FakeAppRunClient();
    appRun.authorResponder = () => {
      throw new AppRunClientError("author_budget_exhausted", 402, "budget_exhausted", 0.12);
    };
    const { events, toolResults } = await budgetedAuthorTurn([
      STEP_ONE,
      { author: [AUTHOR_CALL] },
      { step: { text: "two", usage: {} } },
      { message: CONVERSE_RESULT },
    ], appRun, 0.25);
    expect(toolResults[0].isError).toBe(true);
    expect(usageOf(events).total_cost_usd).toBe(0.18); // 0.06 + 0.12
  });

  it("fails closed on a 504 with no reported cost: the whole sub-budget is charged", async () => {
    const appRun = new FakeAppRunClient();
    appRun.authorResponder = () => {
      throw new AppRunClientError("app back-edge 504 on /api/author", 504);
    };
    const { events, toolResults } = await budgetedAuthorTurn([
      STEP_ONE,
      { author: [AUTHOR_CALL, { description: "retry" }] },
      { step: { text: "two", usage: SONNET_STEP } },
      { message: CONVERSE_RESULT },
    ], appRun, 0.25);
    expect(appRun.authorCalls).toHaveLength(1);
    expect(toolResults[1].content[0].text).toContain("budget_exhausted");
    expect(usageOf(events).total_cost_usd).toBe(0.25);
    expect(events.at(-1)!.data).toEqual({ stop_reason: "cap_hit" });
  });

  it("leaves an unbudgeted turn's author_tool call unchanged (no budget_usd)", async () => {
    const appRun = new FakeAppRunClient();
    const { events } = await budgetedAuthorTurn([
      STEP_ONE,
      { author: [AUTHOR_CALL] },
      { message: CONVERSE_RESULT },
    ], appRun);
    expect(appRun.authorCalls).toHaveLength(1);
    expect("budgetUsd" in appRun.authorCalls[0]).toBe(false);
    expect(usageOf(events).total_cost_usd).toBe(0.001);
  });
});

describe("P4-S2c-1: HttpAppRunClient budget_usd and author_cost_usd", () => {
  function client(response: () => Response) {
    const bodies: Array<Record<string, unknown>> = [];
    const fetchImpl = vi.fn<typeof fetch>(async (_url, init) => {
      bodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
      return response();
    });
    return { app: new HttpAppRunClient({ baseUrl: "http://app.test", dispatchSecret: "fixture", fetchImpl }), bodies };
  }

  it("omits budget_usd when unbudgeted and forwards it when budgeted", async () => {
    const { app, bodies } = client(() => Response.json(AUTHORED));
    await app.authorTool("t1", "describe", "build", "key-1");
    await app.authorTool("t1", "describe", "build", "key-2", undefined, undefined, undefined, 0.19);
    expect(bodies[0]).toEqual({ description: "describe", mode: "build" });
    expect(bodies[1]).toEqual({ description: "describe", mode: "build", budget_usd: 0.19 });
  });

  it("reads author_cost_usd from an error body onto AppRunClientError", async () => {
    const { app } = client(() => Response.json(
      { error: { message: "author_budget_exhausted" }, author_cost_usd: 0.14 }, { status: 402 }));
    const error = await app.authorTool("t1", "describe", "build", "key-1", undefined, undefined, undefined, 0.19)
      .then(() => null, (e: unknown) => e);
    expect(error).toBeInstanceOf(AppRunClientError);
    expect((error as AppRunClientError).status).toBe(402);
    expect((error as AppRunClientError).authorCostUsd).toBe(0.14);
  });
});

describe("P4-S2c-1: shared UsdBudgetMeter", () => {
  it("adds external spend on top of the SDK result and floors the remaining budget", () => {
    const meter = new UsdBudgetMeter(0.25, "claude-sonnet-5-5");
    meter.observe({ type: "assistant", message: { usage: SONNET_STEP } });
    expect(meter.remainingUsd()).toBe(0.19);
    meter.addExternalUsd(0.14);
    expect(meter.hit).toBe(false);
    expect(meter.settleUsd(0.08)).toBe(0.22);
    expect(meter.remainingUsd()).toBe(0.05);
    meter.addExternalUsd(0.05);
    expect(meter.hit).toBe(true);
    expect(meter.remainingUsd()).toBe(0);
    expect(() => meter.addExternalUsd(-1)).toThrow("converse_turn_budget_invalid");
  });
});

// --------------------------------------------------------------------------- //
// F13 (money path): a failed or refused guest turn charges actual model tokens only.
// --------------------------------------------------------------------------- //

// One Haiku API response (text + tool_use blocks) as metered on staging: 4,521,025
// units = $0.04521025, ceiled to $0.045211; cost tokens 10 + 1,333 + 25,061.
const HAIKU_STEP = {
  input_tokens: 10, output_tokens: 1_333, cache_creation_input_tokens: 25_061, cache_read_input_tokens: 72_090,
};

function haikuFrame(id: string, usage: Record<string, number>, text = "t") {
  return {
    type: "assistant", session_id: "sdk-1",
    message: { id, model: "claude-haiku-5-5", content: [{ type: "text", text }], usage },
  };
}

describe("F13: UsdBudgetMeter counts one API message once", () => {
  it("dedupes frames sharing message.id and adds only monotonic deltas", () => {
    const meter = new UsdBudgetMeter(1.0, "claude-haiku-5-5");
    meter.observe(haikuFrame("msg_1", HAIKU_STEP));
    meter.observe(haikuFrame("msg_1", HAIKU_STEP));
    expect(meter.settleUsd()).toBe(0.045211); // never ~2x (0.090421)
    expect(meter.costTokens).toBe(26_404);
    meter.observe(haikuFrame("msg_2", { input_tokens: 100, output_tokens: 20 }));
    expect(meter.settleUsd()).toBe(0.045411);
    expect(meter.costTokens).toBe(26_524);
    meter.observe(haikuFrame("msg_1", { ...HAIKU_STEP, output_tokens: 1_433 }));
    expect(meter.settleUsd()).toBe(0.045911);
    expect(meter.costTokens).toBe(26_624);
    meter.observe(haikuFrame("msg_1", HAIKU_STEP)); // a smaller repeat never subtracts or re-adds
    expect(meter.settleUsd()).toBe(0.045911);
    expect(meter.costTokens).toBe(26_624);
  });

  it("settles a live ConverseSdkRunner turn at the single-count cost", async () => {
    const sdk = {
      query: () => (async function* () {
        yield haikuFrame("msg_1", HAIKU_STEP, "one");
        yield haikuFrame("msg_1", HAIKU_STEP, "one");
        yield { ...CONVERSE_RESULT, total_cost_usd: 0.001 };
      })(),
      tool: (name: string, _description: string, _shape: unknown, handler: unknown) => ({ name, handler }),
      createSdkMcpServer: (options: Record<string, unknown>) => ({ ...options }),
    };
    const events = await converseTurn(sdk, { budget_usd: 1.0 });
    expect(usageOf(events).total_cost_usd).toBe(0.045211);
    expect(events.at(-1)!.data).toEqual({ stop_reason: "end_turn" });
  });
});

type SpineScriptItem =
  | { step: Step }
  | { call: string; args: Record<string, unknown> }
  | { message: unknown };

/** A converse SDK that calls any spine tool handler between steps. */
function spineToolSdk(script: SpineScriptItem[], toolResults: ToolCallResult[]) {
  return {
    query: ({ options }: { options: Record<string, unknown> }) => {
      const abort = options.abortController as AbortController;
      const servers = options.mcpServers as Record<string, { tools?: Array<{ name: string; handler: (a: Record<string, unknown>) => Promise<ToolCallResult> }> }>;
      return (async function* () {
        for (const item of script) {
          if (abort.signal.aborted) return;
          if ("step" in item) {
            yield { type: "stream_event", event: { type: "content_block_delta", delta: { type: "text_delta", text: item.step.text } } };
            yield { type: "assistant", session_id: "sdk-1", message: { content: [{ type: "text", text: item.step.text }], usage: item.step.usage } };
          } else if ("call" in item) {
            const handler = servers.spine.tools!.find((t) => t.name === item.call)?.handler;
            try {
              toolResults.push(handler
                ? await handler(item.args)
                : { content: [{ type: "text", text: `missing ${item.call}` }], isError: true });
            } catch (e) {
              toolResults.push({ content: [{ type: "text", text: String(e) }], isError: true });
            }
          } else {
            yield item.message;
          }
        }
      })();
    },
    tool: (name: string, _description: string, _shape: unknown, handler: unknown) => ({ name, handler }),
    createSdkMcpServer: (options: Record<string, unknown>) => ({ ...options }),
  };
}

async function budgetedLoopTurn(runner: ConversePorts["runner"], appRun: FakeAppRunClient, budgetUsd: number) {
  const store = new FakeSessionStore();
  const gate = { check: async () => ({ decision: "allow" as const }) };
  const loop = new ConverseLoop({ runner, appRun, store, gate } as unknown as ConversePorts, { model: "claude-sonnet-5-5" });
  const session = await loop.createOrGetSession("budget-tenant", "rooftop_demo");
  const { turnId, done } = await loop.handleMessage({
    text: "build a panel gap checker",
    sessionId: session.session_id,
    tenantId: "budget-tenant",
    contextPacket: {},
    authoritySessionId: "app-budget-session",
    authorityTurnId: "app-budget-turn",
    budgetUsd,
  });
  await done;
  return (await store.eventsAfter(session.session_id, 0))
    .filter((event) => event.turn_id === turnId) as unknown as HarnessTurnEvent[];
}

describe("F13: a refused author_tool call never charges the remaining hold", () => {
  const refusals: Array<[string, () => AppRunClientError]> = [
    ["409 stage_authority_invalid", () => new AppRunClientError("refused", 409, "stage_authority_invalid")],
    ["429 author_quota_exceeded", () => new AppRunClientError("quota", 429, "author_quota_exceeded")],
    ["503 harness_not_called", () => new AppRunClientError("store", 503, "author_quota_unavailable", undefined, true)],
    ["502 with author_cost_usd 0", () => new AppRunClientError("job failed", 502, "customization_author_job_failed", 0)],
  ];

  for (const [name, refusal] of refusals) {
    it(`charges only model tokens on ${name}`, async () => {
      const appRun = new FakeAppRunClient();
      let calls = 0;
      appRun.authorResponder = () => {
        calls += 1;
        if (calls === 1) throw refusal();
        return { ...AUTHORED, author_cost_usd: 0 };
      };
      const { events, toolResults } = await budgetedAuthorTurn([
        STEP_ONE,
        { author: [AUTHOR_CALL, { description: "try again" }] },
        { message: CONVERSE_RESULT },
      ], appRun, 1.0);
      expect(toolResults[0].isError).toBe(true);
      expect(appRun.authorCalls).toHaveLength(2); // the next call is not budget_exhausted
      expect(toolResults[1].content[0].text).not.toContain("budget_exhausted");
      expect(usageOf(events).total_cost_usd).toBe(0.06);
      expect(events.at(-1)!.data).toEqual({ stop_reason: "end_turn" });
    });
  }

  it("settles an all-refused mixed tool turn at the model tokens only", async () => {
    const appRun = new FakeAppRunClient();
    appRun.authorResponder = () => {
      throw new AppRunClientError("quota", 429, "author_quota_exceeded");
    };
    Object.assign(appRun, {
      createBlankDrawing: vi.fn(async () => {
        throw new AppRunClientError("forbidden", 403);
      }),
    });
    const toolResults: ToolCallResult[] = [];
    const grant = await new FakeOAuthGrantProvider().getGrant("budget-tenant");
    const runner = new ConverseSdkRunner({
      grant, model: "claude-sonnet-5-5",
      sdkImport: async () => spineToolSdk([
        STEP_ONE,
        { call: "run_capability", args: { tool: "not-in-catalog" } },
        { call: "author_tool", args: AUTHOR_CALL },
        { call: "author_tool", args: { description: "again" } },
        { call: "create_blank_drawing", args: { target: "current_project" } },
        { message: CONVERSE_RESULT },
      ], toolResults),
    });
    const events = await budgetedLoopTurn(runner, appRun, 1.0);
    expect(toolResults).toHaveLength(4);
    expect(toolResults.every((r) => r.isError === true)).toBe(true);
    for (const ev of events.filter((e) => e.type === "tool_result")) expect(ev.data.ok).toBe(false);
    expect(usageOf(events).total_cost_usd).toBe(0.06);
    expect(events.at(-1)!.data).toEqual({ stop_reason: "end_turn" });
  });
});

describe("F13: a runner that throws after metered spend settles that spend", () => {
  it("emits turn_usage before error{internal} with the observed model tokens", async () => {
    const runner: ConversePorts["runner"] = {
      // eslint-disable-next-line require-yield
      async *run(input) {
        input.budgetMeter!.observe({ type: "assistant", message: { id: "m1", usage: SONNET_STEP } });
        throw new Error("unexpected_runner_crash");
      },
    };
    const events = await budgetedLoopTurn(runner, new FakeAppRunClient(), 1.0);
    const types = events.map((e) => e.type);
    const usageAt = types.indexOf("turn_usage");
    const errorAt = types.indexOf("error");
    expect(usageAt).toBeGreaterThanOrEqual(0);
    expect(usageAt).toBeLessThan(errorAt);
    expect(usageOf(events)).toMatchObject({ total_cost_usd: 0.06, cost_tokens: 12_000 });
    expect((events[errorAt].data.error as Record<string, unknown>).error_code).toBe("internal");
  });

  it("emits no turn_usage when it throws before any metered step (fails closed)", async () => {
    const runner: ConversePorts["runner"] = {
      // eslint-disable-next-line require-yield
      async *run() {
        throw new Error("unexpected_runner_crash");
      },
    };
    const events = await budgetedLoopTurn(runner, new FakeAppRunClient(), 1.0);
    expect(events.some((e) => e.type === "turn_usage")).toBe(false);
    expect(events.some((e) => e.type === "error")).toBe(true);
  });
});

describe("F13: HttpAppRunClient reads harness_not_called", () => {
  function client(response: () => Response) {
    const fetchImpl = vi.fn<typeof fetch>(async () => response());
    return new HttpAppRunClient({ baseUrl: "http://app.test", dispatchSecret: "fixture", fetchImpl });
  }

  it("sets harnessNotCalled only when the app body says so", async () => {
    const refused = await client(() => Response.json({
      error: { message: "quota store unavailable" }, reason_code: "author_quota_unavailable", harness_not_called: true,
    }, { status: 503 })).authorTool("t1", "describe", "build", "key-1", undefined, undefined, undefined, 0.19)
      .then(() => null, (e: unknown) => e);
    expect(refused).toBeInstanceOf(AppRunClientError);
    expect((refused as AppRunClientError).status).toBe(503);
    expect((refused as AppRunClientError).harnessNotCalled).toBe(true);

    const timeout = await client(() => Response.json({ error: { message: "gateway" } }, { status: 504 }))
      .authorTool("t1", "describe", "build", "key-2", undefined, undefined, undefined, 0.19)
      .then(() => null, (e: unknown) => e);
    expect(timeout).toBeInstanceOf(AppRunClientError);
    expect((timeout as AppRunClientError).harnessNotCalled).toBeUndefined();
  });
});
