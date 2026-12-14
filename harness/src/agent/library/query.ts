import { composeLibrary } from "./compose.js";
import { forScope } from "./registry.js";

// Only server-owned public references are available here. A proposal never grants access.
export function libraryQuery(query: string, tenantId: string): string {
  const invalid = (message: string) => JSON.stringify({ error: "invalid_input", message, reference_only: true });
  if (Buffer.byteLength(query) > 8192) return invalid("Keep the library query within 8192 bytes.");
  const match = /^library:(find|inspect|compose):([\s\S]+)$/.exec(query);
  if (!match) return invalid("Use library:find:, library:inspect: or library:compose: followed by JSON.");
  try {
    const input = JSON.parse(match[2]!) as unknown;
    const handle = forScope({tenantId, projectIds: []});
    if (match[1] === "find") return JSON.stringify(handle.find(input));
    if (match[1] === "inspect") return JSON.stringify(handle.inspect(input));
    if (!input || typeof input !== "object" || Array.isArray(input)) return invalid("Expected a graph object.");
    const {permissions, required_only, ...graph} = input as Record<string, unknown>;
    if (required_only !== undefined && typeof required_only !== "boolean")
      return invalid("Use true or false for required_only.");
    if (!Array.isArray(permissions) || permissions.some(p => typeof p !== "string"))
      return invalid("Declare intended permissions as an array. Use [] for none.");
    const result = composeLibrary(handle, graph, {requiredOnly:required_only === true});
    if ("valid" in result && result.valid) {
      const missing = result.required_permissions.filter(p => !permissions.includes(p));
      if (missing.length) return JSON.stringify({valid:false, proposal_only:true, path:"permissions",
        error:"Required permissions are undeclared.", missing_permissions:missing});
    }
    return JSON.stringify(result);
  } catch {
    return invalid("Check the library request and JSON format.");
  }
}
