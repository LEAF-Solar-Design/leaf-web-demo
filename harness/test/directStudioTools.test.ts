import { expect, it } from "vitest";
import { z } from "zod";
import { ConverseSdkRunner } from "../src/ports/impl/converseSdkRunner.js";
import { studioDirectPrompt } from "../src/agent/spineSystemPrompt.js";
import type { ConverseRunInput } from "../src/ports/index.js";

it("loads the mounted build schema upfront only for direct Studio authoring", async () => {
  const options: Record<string, unknown>[] = [];
  const sdk = {
    tool: (name: string) => ({ name }),
    createSdkMcpServer: () => ({ type: "sdk", name: "spine", instance: {} }),
    query(args: { options: Record<string, unknown> }) {
      options.push(args.options);
      return (async function* () {
        yield { type: "result", subtype: "success", result: "ok", num_turns: 1, usage: {}, modelUsage: {} };
      })();
    },
  };
  const runner = new ConverseSdkRunner({
    grant: { kind: "api_key", apiKey: "test-only" },
    sdkImport: async () => sdk,
    zodImport: async () => ({ z }),
  });
  for (const [directStudio, mounted] of [[true, true], [false, true], [true, false]] as const) {
    const input = {
      directStudio,
      systemPrompt: studioDirectPrompt({ inline_authoring: { studio_direct: directStudio } }),
      userMessage: "Build a panel counter",
      tools: {
        list: () => mounted ? ["author_tool"] : [],
        execute: async () => { throw new Error("No actual tool call"); },
      },
      canUseTool: async () => ({ behavior: "deny", message: "no" }),
    } as unknown as ConverseRunInput;
    for await (const _ of runner.run(input)) { /* drain */ }
  }
  expect(options).toHaveLength(3);
  const [direct, other, absent] = options;
  expect(direct!.systemPrompt).toContain("never XML");
  expect(other!.systemPrompt).not.toContain("never XML");
  expect(direct!.env).toEqual({ ...(other!.env as object), ENABLE_TOOL_SEARCH: "false" });
  expect(other!.env).not.toHaveProperty("ENABLE_TOOL_SEARCH");
  expect(absent!.env).not.toHaveProperty("ENABLE_TOOL_SEARCH");
  expect(direct!.tools).toEqual([]);
  const check = direct!.canUseTool as (name: string, args: object) => Promise<unknown>;
  expect(await check("mcp__spine__author_tool", {})).toMatchObject({ behavior: "deny" });
});
