import { composeLibrary, PERMISSION_ORDER } from "./compose.js";
import { forScope, type LibraryPrivateSet } from "./registry.js";

export interface LibraryAuthority {
  readonly tenantId: string;
  readonly sessionId: string;
  readonly turnId: string;
}

/** Only a runner authorized to receive private material may supply this port.
 * Recheck the active provider connection and actor grants on every lookup.
 * Never derive grants from model arguments, prompt history or the context packet. */
export type ResolveLibrary = (authority: Readonly<LibraryAuthority>) => Promise<(
  LibraryAuthority & { projectIds: readonly string[]; pack: LibraryPrivateSet }
) | null>;

export async function libraryQuery(query: string, tenantId: string, access?: {
  sessionId: string; turnId: string; resolve: ResolveLibrary;
}): Promise<string> {
  const invalid = (message: string) => JSON.stringify({ error: "invalid_input", message, reference_only: true });
  if (Buffer.byteLength(query) > 8192) return invalid("Keep the library query within 8192 bytes.");
  const match = /^library:(find|inspect|compose):([\s\S]+)$/.exec(query);
  if (!match) return invalid("Use library:find:, library:inspect: or library:compose: followed by JSON.");
  try {
    const input = JSON.parse(match[2]!) as unknown;
    // A private reference is never a grant to build or execute a graph.
    const grant = access && match[1] !== "compose"
      ? await access.resolve({tenantId, sessionId: access.sessionId, turnId: access.turnId}).catch(() => null)
      : null;
    const scoped = grant && access && grant.tenantId === tenantId && grant.sessionId === access.sessionId &&
      grant.turnId === access.turnId && grant.pack?.ownerTenantId === tenantId ? grant : null;
    const handle = forScope({tenantId, projectIds: scoped ? scoped.projectIds : []}, scoped?.pack);
    if (match[1] === "find") return JSON.stringify(handle.find(input));
    if (match[1] === "inspect") return JSON.stringify(handle.inspect(input));
    if (!input || typeof input !== "object" || Array.isArray(input)) return invalid("Expected a graph object.");
    const {permissions, required_only, ...graph} = input as Record<string, unknown>;
    if (required_only !== undefined && typeof required_only !== "boolean")
      return invalid("Use true or false for required_only.");
    if (!Array.isArray(permissions) || permissions.some(p => typeof p !== "string"))
      return invalid("Declare intended permissions as an array. Use [] for none.");
    if (permissions.some(p => !PERMISSION_ORDER.includes(p)))
      return invalid("Unknown permission. Supported permissions are " + PERMISSION_ORDER.join(", ") + ".");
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
