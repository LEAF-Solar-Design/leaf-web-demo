import registry from "../vendor/mushy-author/registry/pieces-registry.json" with { type: "json" };
import { PIECES_REGISTRY_SHA256, type PiecesHost } from "../vendor/mushy-author/registry/pieces.generated.js";
import { LIBRARY_INDEX } from "./library/index.generated.js";

// The library index is the single source for example arguments and search keywords.
// Built once at module load, keyed by SDK verb name (the entry's first alias); only
// leaf.pieces.* entries that carry an example are referenceable.
const examples = new Map<string, object>();
const placeholders = new Map<string, string>();
const keywords = new Map<string, string>();
for (const entry of LIBRARY_INDEX.entries) {
  const verb = entry.aliases?.[0];
  const example = entry.examples?.[0];
  if (!entry.id.startsWith("leaf.pieces.") || !verb || !example) continue;
  examples.set(verb, example.args);
  if (example.note) placeholders.set(verb, example.note);
  if (entry.keywords?.length) keywords.set(verb, entry.keywords.join(" "));
}

// Include only the transitive types used by this contract. References stay relative
// to the returned card, as they are in the source registry.
function referencedTypes(...schemas: unknown[]) {
  const types = new Map<string, unknown>();
  function visit(value: unknown) {
    if (!value || typeof value !== "object") return;
    if ("$ref" in value && typeof value.$ref === "string") {
      const name = value.$ref.split("/").at(-1)!;
      if (!types.has(name) && Object.hasOwn(registry.types, name)) {
        const type = registry.types[name as keyof typeof registry.types];
        types.set(name, type);
        visit(type);
      }
    }
    Object.values(value).forEach(visit);
  }
  visit(schemas);
  return Object.fromEntries(types);
}

// Search hints come from the library index (above). The registry still determines
// which operations exist on each host. Preview routes use supplied coordinates,
// never a drawing.
const previews = [
  { prefix: "sdk:groups:", terms: "group groups cluster clusters touching adjacent adjacency nearby connected gap neighbors neighbours",
    summary: "Group supplied boxes transitively by inclusive Euclidean gap. Includes touching." },
  { prefix: "sdk:clashes:", terms: "clash clashes collision collisions overlap overlapping interference intersect intersecting intersections",
    summary: "Find strictly overlapping supplied boxes. Excludes touching. Verify actual shapes separately." },
];

// Only curated, public, read-only authoring templates. A search can suggest
// a format, never construct an invocation or supply project dimensions.
const takeoffs = LIBRARY_INDEX.entries.filter(e =>
  ["leaf.recipe.archicad.grid-takeoff", "leaf.recipe.archicad.route-takeoff", "leaf.recipe.archicad.solar-field"].includes(e.id) &&
  e.visibility === "public" && e.status === "active" && e.guidance?.length &&
  e.hosts.some(h => h.host === "archicad" && h.status === "implemented") &&
  !e.permissions.length && Object.values(e.side_effects).every(v => v === "none"));
const recipeQuery = (id: string) => "sdk:recipe:archicad:" + id.split(".").at(-1);

const drawingChange = /\b(?:draw|place|delete|move|modify|install)\b/;
function findReferences(host: "archicad" | "autocad" | "revit", task: string, detailed = false, explainLimits = false) {
  const terms = new Set(task.split(/[^a-z0-9]+/).filter(t => t.length > 1));
  const score = (words: string) => [...new Set(words.split(" "))].filter(t => terms.has(t)).length;
  const cards = registry.verbs.flatMap(v => {
    if (v.hosts[host]?.status !== "implemented" || !examples.has(v.name)) return [];
    const hits = task === v.name ? 100 : score(keywords.get(v.name) ?? v.name.split(".").join(" "));
    return hits ? [{ hits, card: { kind: "operation", query: "sdk:" + host + ":" + v.name, summary: v.summary } }] : [];
  });
  const boxes = [{ id: "A", min: [0, 0], max: [2, 2] }, { id: "B", min: [1, 1], max: [3, 3] }];
  const tools = previews.map(p => ({
    hits: score(p.terms), card: {
      kind: "preview", prefix: p.prefix, summary: p.summary,
      example_query: p.prefix + JSON.stringify({ version: 1, units: "drawing", boxes,
        ...(p.prefix === "sdk:groups:" ? { gap: 0 } : {}) }),
    },
  })).filter(p => p.hits);
  const recipes = host !== "archicad" || /\b(?:revit|autocad)\b/.test(task) || (!explainLimits && drawingChange.test(task))
    ? [] : takeoffs.flatMap(e => {
      const anchor = e.id.endsWith("solar-field")
        ? /\b(?:solar|pv)\b/ : e.id.endsWith("grid-takeoff")
        ? /\b(?:grid|tiles?|staggered|stagger)\b/ : /\b(?:route|stationing|polyline|path)\b/;
      const hits = score((e.keywords ?? []).filter(k => k !== host).join(" "));
      if (!anchor.test(task) || hits < 2) return [];
      return [{ hits: hits + 2, card: { kind: "recipe", query: recipeQuery(e.id), summary: e.purpose } }];
    });
  const ranked = [...tools, ...cards, ...recipes].sort((a,b) => b.hits-a.hits);
  // Longer specifications often mention unrelated verbs. Avoid single-word hits and ties.
  if (detailed && (!ranked.length || ranked[0].hits < 2 || ranked[0].hits === ranked[1]?.hits)) return [];
  return ranked.slice(0,5).map(p => p.card);
}

// Match only against public SDK metadata. Do not put the search text, tenant
// tools, or any customer arguments into the reference block.
export function taskReference(host: "archicad" | "autocad" | "revit", text: string): string {
  if (!text || text.length > 4096) return "";
  const task = text.trim().toLowerCase();
  if (task.match(/\b(?:archicad|autocad|revit)\b/g)?.some(name => name !== host)) return "";
  const card = findReferences(host, task, text.length > 256, true)[0];
  if (!card) return "";
  // A secondary word like "segment" must not turn a takeoff into a line command.
  if (card.kind === "recipe" && drawingChange.test(task)) {
    return "\n\nCAD REFERENCE (advisory only, archicad)\nThe matching takeoff recipe only previews results. For drawing changes, verify a separate supported operation. Never report a preview as a drawing change.";
  }
  // Full examples remain available on explicit lookup. Automatic hints should
  // not suggest synthetic geometry as a substitute for missing user input.
  const lookup = "query" in card ? card.query : card.prefix + "<verified JSON>";
  const hint = "\n\nCAD REFERENCE (advisory only, " + host + ")\ncatalog_search " + lookup + "\n" + card.summary;
  return Buffer.byteLength(hint) <= 256 ? hint : "";
}

/** Static authoring documentation only. Never register these verbs as executable tools. */
export function operationReference(query: string, defaultHost?: "autocad" | "archicad" | "revit") {
  const key = query.trim().toLowerCase();
  if (!key.startsWith("sdk:")) return undefined;
  const [, rawHost, rawVerb, ...extra] = key.split(":");
  let host: string | undefined = rawHost;
  let verb: string | undefined = rawVerb;
  const meta = { reference_only: true, registryVersion: registry.registryVersion, sha256: PIECES_REGISTRY_SHA256 };
  if (host === "recipe") {
    const entry = takeoffs.find(e => recipeQuery(e.id) === key);
    if (!entry) return { reference_only: true, error: "Unknown recipe reference." };
    const { id, version, digest, guidance, avoid_when, ports, verification, hosts } = entry;
    const measures = id.endsWith("solar-field") ? "panels, skipped, capacity_kw_dc"
      : id.endsWith("grid-takeoff") ? "pieces, skipped, area_m2, order_quantity"
      : "length_m, segment_count, stock_lengths (only with stock)";
    return { reference_only: true, host: "archicad", id, version, digest, guidance, avoid_when,
      preview_query: "library:preview:"+JSON.stringify({recipe:id.split(".").at(-1),params:
        Object.fromEntries(ports.inputs.filter(p=>!("optional" in p && p.optional)).map(p=>[p.name,null]))}),
      preview_help: "Replace nulls with confirmed values in the listed units. Omit unknown inputs. Optional calculate is a string: field = expression. Preview includes calculated values. For exact user targets add expect as a map of output names to numbers. A mismatch withholds author_tool. Never change targets to match results.",
      calculation: "For a requested numeric output append '. Also calculate field = expression' to the complete build request. " +
        "Use a new lowercase field name, parentheses, + - *, division by a positive constant and verified values only. Measures: " + measures,
      ports, verification, hosts, usage: "Read-only author_tool description format. Use only supplied values. Ask for missing dimensions. Never omit extra requirements." };
  }
  if (host === "find") {
    const explicitHost: "autocad" | "archicad" | "revit" | undefined =
      verb === "autocad" || verb === "archicad" || verb === "revit" ? verb : undefined;
    const resolvedHost = explicitHost ?? defaultHost;
    const task = (explicitHost ? extra : [verb ?? "", ...extra]).join(":").trim();
    if (!resolvedHost || !task || task.length > 256)
      return { ...meta, error: "Use sdk:find:<autocad|archicad|revit>:<task up to 256 characters>." };
    return { ...meta, host: resolvedHost, results: findReferences(resolvedHost, task) };
  }
  if (defaultHost && host !== "autocad" && host !== "archicad" && host !== "revit" && !extra.length && verb === undefined) {
    if (!host) {
      host = defaultHost;
      verb = undefined;
    } else if (host.includes(".")) {
      verb = host;
      host = defaultHost;
    }
  }
  if ((host !== "autocad" && host !== "archicad" && host !== "revit") || extra.length || verb === "") {
    return { ...meta, error: "Use sdk:<autocad|archicad|revit> optionally followed by :<operation>." };
  }
  const available = registry.verbs.filter(v => v.hosts[host as PiecesHost]?.status === "implemented");
  if (!verb) return { ...meta, host, operations: available.map(v => v.name) };
  const entry = available.find(v => v.name === verb);
  const example = examples.get(verb);
  if (!entry || !example) return { ...meta, host, error: "No implemented reference for this host and operation." };
  const { name, summary, args, returns, errors, idempotent } = entry;
  return { ...meta, host, name, summary, binding: entry.hosts[host], args, returns,
    types: referencedTypes(args, returns), errors, idempotent, example_args: example,
    ...(placeholders.has(name) ? { placeholder: placeholders.get(name) } : {}) };
}
