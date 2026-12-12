import { z } from "zod";

type Args = Record<string, unknown>;
export interface ToolEntry {
  schema: z.ZodObject;
  qualified: string;
  description: string;
  handler(args: Args): Promise<{ content: { text?: string }[]; isError?: boolean }>;
}
export type ToolCatalog = Map<string, ToolEntry>;
type Call = { call_id: string; name: string; arguments: string };
type Permission = (name: string, args: Args) => Promise<{ behavior: string; updatedInput?: Args; message?: string }>;

export function functionsFor(tools: ToolCatalog) {
  return [...tools].map(([name, tool]) => ({ type: "function", name, description: tool.description,
    strict: false, parameters: z.toJSONSchema(tool.schema, { io: "input" }) }));
}

export async function executeCalls(calls: Call[], tools: ToolCatalog, approve: Permission | undefined,
    seen: Set<string>, signal: AbortSignal, input: Args[], branch = false) {
  const prepared = calls.map(call => {
    if (typeof call.call_id !== "string" || !call.call_id || seen.has(call.call_id))
      throw new Error("Invalid provider call ID");
    seen.add(call.call_id);
    const tool = tools.get(call.name);
    if (!tool || !approve) throw new Error("Provider tool denied");
    let args: unknown;
    try { args = JSON.parse(call.arguments); } catch { throw new Error("Invalid tool arguments"); }
    const parsed = tool.schema.safeParse(args);
    if (!parsed.success) throw new Error("Invalid tool arguments");
    return { call, tool, args: parsed.data };
  });
  if (branch && calls.filter(c => c.name === "submitBranchToolProposal").length > 1)
    throw new Error("Duplicate proposal");
  for (const { call, tool, args } of prepared) {
    signal.throwIfAborted();
    const permission = await approve!(tool.qualified, args);
    let output = permission.message ?? "Tool denied";
    if (permission.behavior === "allow") {
      const validated = tool.schema.safeParse(permission.updatedInput ?? args);
      if (!validated.success) throw new Error("Invalid tool arguments");
      signal.throwIfAborted();
      const result = await tool.handler(validated.data);
      if (branch && !result.isError && call.name === "submitBranchToolProposal") return true;
      output = result.content.map(block => block.text).join("\n");
    } else if (branch) throw new Error("Branch author tool denied");
    input.push({ type: "function_call_output", call_id: call.call_id, output });
  }
  return false;
}
