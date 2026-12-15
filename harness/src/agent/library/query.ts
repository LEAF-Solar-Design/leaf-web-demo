import { directPreview, previewInput, previewRefs } from "./previewInput.js";
import { calculatedPreview } from "../calculatedProposal.js";
import { randomBytes } from "node:crypto";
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

// One bounded, public-catalog proposal per turn. Never persist it on a session or in a transcript.
const drafts = new WeakMap<object, { id: string; tenant: string; source: string; paths: Set<string> }>();

// A checked preview restricts a subsequent build. It never grants permission.
// Null means the latest check is incomplete or failed. State dies with the turn.
const checked = new WeakMap<object, {tenant:string; description:string} | null>();

export function matchesCheckedPreview(turn:object, tenant:string, args:Record<string,unknown>) {
  const prior=checked.get(turn);
  return prior===undefined || (prior!==null && prior.tenant===tenant &&
    args.target==="archicad" && args.mode==="build" && args.target_tool_name===undefined &&
    args.description===prior.description);
}

function fill(turn: object, tenant: string, input: unknown): string | undefined {
  const prior = drafts.get(turn);
  if (!prior || prior.tenant !== tenant || !input || typeof input !== "object") return;
  const {draft, values, ...extra} = input as Record<string, unknown>;
  if (draft !== prior.id || Object.keys(extra).length || !values || typeof values !== "object" || Array.isArray(values)) return;
  const updates = Object.entries(values);
  if (!updates.length || updates.some(([path]) => !prior.paths.has(path))) return;
  // Parse a fresh copy so failed edits leave the previous proposal intact.
  const graph = JSON.parse(prior.source) as {nodes: {id:string; params?: Record<string,unknown>}[]};
  for (const [path, value] of updates) {
    const [id, , port] = path.split(".");
    const node = graph.nodes.find(n => n.id === id);
    if (!node || !port || Object.hasOwn(node.params ?? {}, port)) return;
    node.params = {...node.params, [port]: value};
  }
  return JSON.stringify(graph);
}

// Only standalone exact assertions from the original turn. Do not treat dimensions,
// approximate goals or text from model arguments as customer acceptance criteria.
function requestedTargets(text:string) {
  const targets:Record<string,number> = {};
  if (text.length>4096) return /expected results?:|must be exactly/i.test(text) ? undefined : targets;
  for (const clause of text.trim().split(/(?:[.!?;]\s+|[\r\n]+)/)) {
    const line=clause.trim().replace(/\.$/,"");
    const natural=/^(?:the )?([a-z][a-z0-9_]{0,31}) must be exactly (.+)$/i.exec(line);
    const list=/^expected results?:\s*(.*)$/i.exec(line);
    if (!list && !natural) continue;
    const fields=natural ? [natural[1]+"="+natural[2]] : list![1].split(",");
    for (const field of fields) {
      const pair=/^([a-z][a-z0-9_]{0,31})\s*=\s*(-?(?:0|[1-9]\d{0,14})(?:\.\d{1,12})?)$/.exec(field.trim());
      if (!pair || pair[2].replace(/[-.]/g,"").length>15) return;
      const name=pair[1].toLowerCase(), value=Number(pair[2]);
      if (name==="constructor" || name==="prototype" || Math.abs(value)>Number.MAX_SAFE_INTEGER ||
          (Object.hasOwn(targets,name) && targets[name]!==value)) return;
      targets[name]=value;
    }
  }
  return targets;
}

export function directTargetError(request:string, description:string) {
  const targets=requestedTargets(request);
  if (targets && !Object.keys(targets).length) return;
  const preview=directPreview(description);
  if (preview===undefined) return;
  if (!targets || !preview || Object.keys(targets).length>8)
    return "Clarify the exact numeric targets and calculation before building.";
  for (const [field,target] of Object.entries(targets)) {
    if (!Object.hasOwn(preview,field)) return "The preview does not return "+field+". Check the requested output.";
    const actual=Reflect.get(preview,field);
    if (actual!==target) return "The preview gives "+field+" = "+actual+", but the requested value is "+target+". Check the inputs or formula.";
  }
  return null;
}

export async function libraryQuery(query: string, tenantId: string, access?: {
  sessionId: string; turnId: string; resolve: ResolveLibrary;
}, turn?: object, request?: string): Promise<string> {
  const invalid = (message: string) => JSON.stringify({ error: "invalid_input", message, reference_only: true });
  if (turn && checked.has(turn) && /^library:(preview|compose|fill):/.test(query)) checked.set(turn,null);
  if (Buffer.byteLength(query) > 8192) return invalid("Keep the library query within 8192 bytes.");
  const match = /^library:(find|inspect|compose|fill|preview):([\s\S]+)$/.exec(query);
  if (!match) return invalid("Use library:find:, library:inspect: or library:compose: followed by JSON.");
  try {
    let source = match[2]!;
    let input = JSON.parse(source) as unknown;
    if (match[1] === "fill") {
      const updated = turn && fill(turn, tenantId, input);
      if (!updated) return invalid("Use the current draft and only its missing input paths, or compose again.");
      if (Buffer.byteLength("library:compose:" + updated) > 8192) return invalid("Split the graph into smaller proposals.");
      source = updated;
      input = JSON.parse(source) as unknown;
    }
    // A private reference is never a grant to build or execute a graph.
    const grant = access && (match[1] === "find" || match[1] === "inspect")
      ? await access.resolve({tenantId, sessionId: access.sessionId, turnId: access.turnId}).catch(() => null)
      : null;
    const scoped = grant && access && grant.tenantId === tenantId && grant.sessionId === access.sessionId &&
      grant.turnId === access.turnId && grant.pack?.ownerTenantId === tenantId ? grant : null;
    const handle = forScope({tenantId, projectIds: scoped ? scoped.projectIds : []}, scoped?.pack);
    if (match[1] === "find") return JSON.stringify(handle.find(input));
    if (match[1] === "inspect") return JSON.stringify(handle.inspect(input));
    if (!input || typeof input !== "object" || Array.isArray(input)) return invalid("Expected a graph object.");
    if (match[1] === "preview") {
      const {recipe, params, calculate, expect, ...extra} = input as Record<string,unknown>;
      const ref = typeof recipe === "string" && previewRefs.get(recipe);
      if (!ref || Object.keys(extra).length) return invalid("Use recipe, params and optional calculate or expect.");
      source = JSON.stringify({version:1,host:"archicad",permissions:[],nodes:[{id:"preview",ref,params}],calculate,expect});
      if (Buffer.byteLength("library:compose:"+source)>8192) return invalid("Reduce the preview inputs.");
      input=JSON.parse(source);
    }
    const {permissions, required_only, calculate, expect, ...graph} = input as Record<string, unknown>;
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
      const ref = result.nodes?.[0]?.ref;
      const supported = graph.host === "archicad" && result.order.length===1 &&
        ref && [...previewRefs.values()].includes(ref);
      if (expect!==undefined && (!supported || !expect || typeof expect!=="object" || Array.isArray(expect) ||
          !Object.keys(expect).length || Object.keys(expect).length>8 ||
          Object.entries(expect).some(([key,value])=>!/^[a-z][a-z0-9_]{0,31}$/.test(key) ||
            !Number.isFinite(value) || Math.abs(value)>Number.MAX_SAFE_INTEGER)))
        return invalid("Use expect with one to eight numeric output targets on one supported preview.");
      const requested = supported ? requestedTargets(request ?? "") : {};
      const checkBuild=supported && (!requested || Object.keys(requested).length>0);
      if (turn && checkBuild) checked.set(turn,null);
      if (!requested) return invalid("Clarify the exact numeric targets in the request.");
      const targets = {...requested};
      for (const [key,value] of Object.entries(expect ?? {})) {
        if (Object.hasOwn(requested,key) && requested[key]!==value)
          return invalid("Keep the exact target from the original request.");
        targets[key]=Number(value);
      }
      if (Object.keys(targets).length>8) return invalid("Use at most eight exact output targets.");
      if (calculate!==undefined && (!supported || typeof calculate!=="string" ||
          !/^[a-z][a-z0-9_]{0,31} *= *[a-z0-9_ .()+*/-]{1,160}$/.test(calculate)))
        return invalid("Use a single supported preview and calculate as field = expression.");
      if (supported && !result.missing.length && Array.isArray(graph.nodes)) {
        const build = previewInput(ref,graph.nodes[0].params);
        if (!build) return JSON.stringify({valid:false,proposal_only:true,path:result.order[0],
          error:"Check dimensions, spacing, coordinates and exclusions. Limit the layout or route to 2000 positions."});
        let preview:object=build.preview;
        if (typeof calculate==="string") {
          const description=build.author_tool.description+" Also calculate "+calculate+".";
          const computed=calculatedPreview(description,build.preview);
          if (!computed) return invalid("Use available numeric outputs and bounded arithmetic.");
          preview=computed;
          build.author_tool.description=description;
        }
        if (turn) drafts.delete(turn);
        if (Object.keys(targets).length) {
          for (const [field,target] of Object.entries(targets)) {
            if (!Object.hasOwn(preview,field)) return invalid("Check the expected output name against the recipe.");
            const actual=Reflect.get(preview,field);
            if (!Number.isFinite(actual) || Math.abs(actual)>Number.MAX_SAFE_INTEGER)
              return invalid("Expected outputs must be finite numbers within the safe range.");
            if (actual!==target) return JSON.stringify({valid:false,proposal_only:true,
              error:"preview_mismatch",field,target,actual,
              message:"Check inputs and formula against the request. Keep the requested target unchanged."});
          }
        }
        const enriched = JSON.stringify({...result, ...build, preview});
        if (Buffer.byteLength(enriched) <= 8192) {
          if (turn && checkBuild)
            checked.set(turn,{tenant:tenantId,description:build.author_tool.description});
          return enriched;
        }
        if (Object.keys(targets).length || calculate!==undefined || match[1]==="preview") return invalid("Shorten the preview to fit the response limit.");
      }
      if (turn) {
        const paths = new Set(result.missing.filter(m => m.decision === "input").map(m => m.path));
        drafts.delete(turn);
        if (paths.size) {
          const id = randomBytes(8).toString("hex");
          const reply = JSON.stringify({...result, draft:id});
          if (Buffer.byteLength(reply) <= 8192) {
            drafts.set(turn, {id, tenant:tenantId, source, paths});
            // Give small models the exact query shape. Null is never a valid literal.
            const values = Object.fromEntries([...paths].map(path => [path, null]));
            const fill_template = "library:fill:" + JSON.stringify({draft:id, values});
            const guided = JSON.stringify({...result, draft:id, fill_template});
            return Buffer.byteLength(guided) <= 8192 ? guided : reply;
          }
        }
      }
    }
    return JSON.stringify(result);
  } catch {
    return invalid("Check the library request and JSON format.");
  }
}
