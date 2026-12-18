import { GridPoints, previewGeometry } from "./geometryPreview.js";
import { Ajv, type ValidateFunction } from "ajv";
import { z } from "zod";
import registry from "../vendor/mushy-author/registry/pieces-registry.json" with { type: "json" };
import { PIECES_REGISTRY_SHA256 } from "../vendor/mushy-author/registry/pieces.generated.js";

const identifier = /^[a-zA-Z][a-zA-Z0-9_]{0,39}$/;
const graph = z.strictObject({
  version: z.literal(registry.registryVersion),
  host: z.enum(["autocad", "archicad", "revit"]),
  units: z.literal("drawing"),
  permissions: z.array(z.enum(["drawing.read", "drawing.write"])).max(2),
  nodes: z.array(z.strictObject({
    id: z.string().regex(identifier), op: z.string().max(64),
    args: z.record(z.string(), z.unknown()),
  })).min(1).max(32),
});
const connection = z.strictObject({ from: z.string().regex(/^[A-Za-z][A-Za-z0-9_]{0,39}\.[A-Za-z][A-Za-z0-9_]{0,39}$/) });
type Node = z.infer<typeof graph>["nodes"][number];
type Port = { minItems?: number; maxItems?: number; type?: string; $ref?: string; items?: Port; "x-leaf-unit"?: string };
type Verb = typeof registry.verbs[number];

function shape(port: Port): string {
  if (port.$ref) return port.$ref;
  if (port.items) return "array:" + shape(port.items);
  return String(port.type) + ":" + (port["x-leaf-unit"] ?? "");
}

// Compile only trusted registry schemas. Never compile a model-supplied schema.
const validator = new Ajv({ strict: false, ownProperties: true });
const checks = new Map<Port, ValidateFunction>();
function checkValue(port: Port) {
  let validate = checks.get(port);
  if (!validate) {
    validate = validator.compile({ ...port, types: registry.types });
    checks.set(port, validate);
  }
  return validate;
}

const meta = { proposal_only: true, registry_sha256: PIECES_REGISTRY_SHA256 };
function reject(path: string, error: string) {
  return { ...meta, valid: false as const, path, error };
}

/** Static preflight. Declarations are requirements, never caller authority.
 * A host must still authorize execution and validate resolved values at runtime. */
export function composeOperations(raw: string, defaultHost?: "autocad" | "archicad" | "revit") {
  if (Buffer.byteLength(raw) > 32768) return reject("graph", "Limit the proposal to 32 KiB.");
  let data: unknown;
  try {
    data = JSON.parse(raw, (key, value) => {
      if (typeof value === "number" && !Number.isFinite(value)) throw new Error();
      if (key === "__proto__" || key === "constructor" || key === "prototype") throw new Error();
      return value;
    });
  } catch { return reject("graph", "Expected a JSON object with finite numbers and safe keys."); }
  if (defaultHost && data && typeof data === "object" && !Array.isArray(data) && !("host" in data)) {
    data = { ...(data as Record<string, unknown>), host: defaultHost };
  }
  const result = graph.safeParse(data);
  if (!result.success) {
    const issue = result.error.issues[0]!;
    return reject(issue.path.join(".") || "graph", issue.message.slice(0, 160));
  }
  const { nodes, host, permissions } = result.data;
  const known = new Map<string, { node: Node; verb: Verb }>();
  const required = new Set<string>();
  for (const node of nodes) {
    if (known.has(node.id)) return reject(node.id, "Duplicate node ID.");
    const verb = registry.verbs.find(v => v.name === node.op && v.hosts[host]?.status === "implemented");
    if (!verb) return reject(node.id, "Choose an implemented operation for this host.");
    const permission = node.op.startsWith("geom.") || node.op.startsWith("electrical.") ? undefined :
      node.op.startsWith("select.") || node.op === "entity.props" ? "drawing.read" : "drawing.write";
    if (permission) {
      if (!permissions.includes(permission)) return reject(node.id, "Missing declaration for " + permission);
      required.add(permission);
    }
    known.set(node.id, { node, verb });
  }

  const dependencies = new Map<string, Set<string>>();
  const connections: string[] = [];
  for (const { node, verb } of known.values()) {
    const deps = new Set<string>();
    dependencies.set(node.id, deps);
    for (const key of verb.args.required) {
      if (!Object.hasOwn(node.args, key)) return reject(node.id + "." + key, "Missing required input.");
    }
    const inputs = new Map<string, Port>(Object.entries(verb.args.properties));
    for (const [key, value] of Object.entries(node.args)) {
      const path = node.id + "." + key.slice(0, 64);
      const target = inputs.get(key);
      if (!target) return reject(path, "Unknown input.");
      const link = connection.safeParse(value);
      if (!link.success) {
        const validate = checkValue(target);
        if (!validate(value)) {
          const issue = validate.errors?.[0];
          return reject(path + (issue?.instancePath ?? ""), issue?.message ?? "Invalid value.");
        }
        continue;
      }
      const [source, field] = link.data.from.split(".");
      const upstream = known.get(source);
      if (!upstream) return reject(path, "Unknown source node.");
      const output = new Map<string, Port>(Object.entries(upstream.verb.returns.properties)).get(field);
      if (!output) return reject(path, "Unknown source output.");
      if (shape(output) !== shape(target)) return reject(path, "Incompatible type or units from " + link.data.from);
      deps.add(source);
      connections.push(path);
    }
  }
  const order: string[] = [];
  while (dependencies.size) {
    const next = [...dependencies].find(([, deps]) => !deps.size);
    if (!next) return reject("nodes", "Cycle among unresolved nodes: " + [...dependencies.keys()].join(", ").slice(0, 240));
    const [id] = next;
    order.push(id);
    dependencies.delete(id);
    for (const deps of dependencies.values()) deps.delete(id);
  }
  // Preview only pure operations. Preserve the runtime recheck list even when
  // a preview succeeds, since the host must validate its own actual results.
  const values = new Map<string, unknown>();
  const preview = [];
  for (const id of order) {
    const { node, verb } = known.get(id)!;
    const args = { ...node.args };
    const inputs = new Map<string, Port>(Object.entries(verb.args.properties));
    let resolved = true;
    for (const [key, arg] of Object.entries(args)) {
      const link = connection.safeParse(arg);
      if (!link.success) continue;
      const source = link.data.from;
      if (!values.has(source)) {
        resolved = false;
        continue;
      }
      const value = values.get(source);
      const target = inputs.get(key)!;
      if (value instanceof GridPoints) {
        if (value.count < (target.minItems ?? 0) || value.count > (target.maxItems ?? Infinity))
          return reject(id + "." + key, "Grid point count outside input limits from " + source);
      } else if (!checkValue(target)(value)) {
        return reject(id + "." + key, "Resolved input outside schema limits from " + source);
      }
      args[key] = value;
    }
    if (!resolved) continue;
    const geometry = previewGeometry(node.op, args);
    if (!geometry) continue;
    if (geometry.error) return reject(id, geometry.error);
    values.set(id + "." + geometry.field, geometry.value);
    preview.push({ id, ...geometry.summary });
  }
  return { ...meta, valid: true as const, host, version: result.data.version, units: result.data.units,
    order, preview, required_permissions: [...required], validate_after_resolution: connections };
}
