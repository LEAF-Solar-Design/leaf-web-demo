// P4-S2 per-turn USD budget (money path). Hermetic: a scripted fake Agent SDK, no
// network, no real credential. Asserts the wire order turn_usage -> turn_complete
// on every cap path, and that a turn without a budget is unchanged.
import { describe, expect, it } from "vitest";
import {
  AgentSdkTurnRunner,
  estimateStepUsd,
  type AgentSdkTurnRunnerOptions,
} from "../src/ports/impl/agentSdkTurnRunner.js";
import type { ConverseTurnInput, HarnessTurnEvent } from "../src/ports/index.js";
import { validateConverseTurnInput } from "../src/server.js";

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
