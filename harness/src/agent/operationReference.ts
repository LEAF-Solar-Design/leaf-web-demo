import registry from "../vendor/mushy-author/registry/pieces-registry.json" with { type: "json" };
import { PIECES_REGISTRY_SHA256, type PiecesHost } from "../vendor/mushy-author/registry/pieces.generated.js";

const origin = { x: 0, y: 0 };
const points = [origin, { x: 6, y: 0 }, { x: 6, y: 4 }, { x: 0, y: 4 }];
const polyline = { points, closed: true };
const id = "<selected-id>";
const examples = new Map<string, object>([
  ["layer.ensure", { name: "Survey" }],
  ["draw.lwpolyline", { points, closed: true }],
  ["draw.line", { start: origin, end: points[1] }],
  ["draw.circle", { center: origin, radius: 3 }],
  ["draw.arc", { center: origin, radius: 3, start_angle: 0, end_angle: 90 }],
  ["draw.text", { text: "North", at: origin, height: 1 }],
  ["draw.region", { outline: points }],
  ["select.by_layer", { layer: "Survey" }],
  ["select.by_kind", { kind: "line" }],
  ["select.picked", {}],
  ["entity.props", { id }],
  ["entity.move", { ids: [id], dx: 2, dy: 0 }],
  ["entity.delete", { ids: [id] }],
  ["geom.grid", { origin, rows: 2, cols: 3, dx: 6, dy: 4 }],
  ["geom.offset", { polyline, distance: 1 }],
  ["geom.area", { polyline }],
  ["geom.center", { points }],
]);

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

// Static search hints only. The registry still determines which operations
// exist on each host. Preview routes use supplied coordinates, never a drawing.
const keywords = new Map<string, string>([
  ["layer.ensure", "ensure layer layers missing create"],
  ["select.by_layer", "select filter find layer layers"],
  ["select.by_kind", "select filter find kind type types"],
  ["select.picked", "selection selected picked current"],
  ["entity.props", "inspect read properties property attributes colour color"],
  ["entity.move", "translate translation move shift copy duplicate copies displacement vector"],
  ["entity.delete", "remove erase delete"],
  ["draw.lwpolyline", "polyline polylines path paths connected vertices"],
  ["draw.line", "line lines segment segments straight"],
  ["draw.circle", "circle circles circular radius diameter"],
  ["draw.arc", "arc arcs sweep angles"],
  ["draw.region", "region hatch filled fill outline polygon"],
  ["draw.text", "text label labels annotation annotate"],
  ["geom.grid", "grid array rows columns spacing lattice points"],
  ["geom.center", "center centre midpoint bounding extents"],
  ["geom.area", "area measure enclosed polygon footprint"],
  ["geom.offset", "offset parallel buffer"],
]);
const previews = [
  { prefix: "sdk:groups:", terms: "group groups cluster clusters touching adjacent adjacency nearby connected gap neighbors neighbours",
    summary: "Group supplied boxes transitively by inclusive Euclidean gap. Includes touching." },
  { prefix: "sdk:clashes:", terms: "clash clashes collision collisions overlap overlapping interference intersect intersecting intersections",
    summary: "Find strictly overlapping supplied boxes. Excludes touching. Verify actual shapes separately." },
];

function findReferences(host: "archicad" | "autocad" | "revit", task: string) {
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
  return [...tools, ...cards].sort((a, b) => b.hits - a.hits).slice(0, 5).map(p => p.card);
}

// Match only against public SDK metadata. Do not put the search text, tenant
// tools, or any customer arguments into the reference block.
export function taskReference(host: "archicad" | "autocad" | "revit", text: string): string {
  if (!text || text.length > 256) return "";
  const task = text.trim().toLowerCase();
  if (task.match(/\b(?:archicad|autocad|revit)\b/g)?.some(name => name !== host)) return "";
  const card = findReferences(host, task)[0];
  if (!card) return "";
  // Full examples remain available on explicit lookup. Automatic hints should
  // not suggest synthetic geometry as a substitute for missing user input.
  const lookup = "query" in card ? card.query : card.prefix + "<verified JSON>";
  const hint = "\n\nCAD REFERENCE (advisory only, " + host + ")\ncatalog_search " + lookup + "\n" + card.summary;
  return Buffer.byteLength(hint) <= 256 ? hint : "";
}

/** Static authoring documentation only. Never register these verbs as executable tools. */
export function operationReference(query: string) {
  const key = query.trim().toLowerCase();
  if (!key.startsWith("sdk:")) return undefined;
  const [, host, verb, ...extra] = key.split(":");
  const meta = { reference_only: true, registryVersion: registry.registryVersion, sha256: PIECES_REGISTRY_SHA256 };
  if (host === "find") {
    const task = extra.join(":").trim();
    if ((verb !== "autocad" && verb !== "archicad" && verb !== "revit") || !task || task.length > 256)
      return { ...meta, error: "Use sdk:find:<autocad|archicad|revit>:<task up to 256 characters>." };
    return { ...meta, host: verb, results: findReferences(verb, task) };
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
    ...(name.startsWith("entity.") ? { placeholder: "Replace <selected-id> with a verified selection ID." } : {}) };
}
