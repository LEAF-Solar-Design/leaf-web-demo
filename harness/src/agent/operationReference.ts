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

/** Static authoring documentation only. Never register these verbs as executable tools. */
export function operationReference(query: string) {
  const key = query.trim().toLowerCase();
  if (!key.startsWith("sdk:")) return undefined;
  const [, host, verb, ...extra] = key.split(":");
  const meta = { reference_only: true, registryVersion: registry.registryVersion, sha256: PIECES_REGISTRY_SHA256 };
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
