import { LEAF_STD_CSX, LEAF_STD_PATH } from "../vendor/mushy-author/agent/leafStd.js";
import { BranchPackageError, type BranchDiagnostic, type BranchManifest } from "../vendor/mushy-author/registry/branchPackageSchema.js";

// Only reason about the vetted grid helpers with statically named arguments.
// Direct context reads, delegated access or computed keys need execution evidence.
export function checkGridInputs(params: BranchManifest["params"], files: Record<string, string>, description = "") {
  const properties = params.properties;
  if (!properties || typeof properties !== "object" || Array.isArray(properties)) return;
  // Only bind an explicit list of input identifiers, never infer names from prose.
  const named = /\bexpose\s+([a-zA-Z0-9_,\s]{1,240})\s+as inputs\b/i.exec(description);
  const requested = named?.[1].split(/(?:\s*,\s*|\s+and\s+)/i).map(k => k.replace(/^and\s+/i, ""));
  const aliases: BranchDiagnostic[] = [];
  for (const key of ["moduleWidth", "moduleHeight", "stringCount", "modulesPerString"]) {
    if (!requested?.includes(key) || Object.hasOwn(properties, key)) continue;
    const alias = key.replace(/[A-Z]/g, c => "_" + c.toLowerCase());
    if (Object.hasOwn(properties, alias)) aliases.push({ rule: "V7", path: "params.properties." + alias,
      message: "Use the requested name " + key + " in both params and the C# argument read." });
  }
  if (aliases.length) {
    // A renamed input can hide an independent fit error. Give repair guidance
    // without refusing valid custom spacing calculations on their own.
    if (requested?.includes("gap") && Object.hasOwn(properties, "gap") &&
        files[LEAF_STD_PATH] === LEAF_STD_CSX && /\bLeaf_RectGrid\s*\(/.test(files["main.csx"] ?? "")) {
      aliases[0].message += " Check spacing too. Use Leaf_RectGrid(tr, ms, layer, inset, width, height, maxCells, gap)."
        + " Pass actual module dimensions instead of pitches. Adding the gap to width or height loses the last row or column on an exact fit.";
    }
    throw new BranchPackageError(aliases);
  }
  if (files[LEAF_STD_PATH] !== LEAF_STD_CSX) return;
  const source = Object.entries(files).filter(([path]) => path !== LEAF_STD_PATH && path.endsWith(".csx"))
    .map(([, text]) => text).join("\n");
  if (!/\bLeaf_(?:RectGrid|Grid)\s*\(/.test(source) ||
      /\bArgs\b|\bCtx\b(?!\s*\.\s*(?:Cancel|Db)\b)|\\[uU]/.test(source)) return;
  const reads = new Set<string>();
  const rest = source.replace(/\bLeaf_(?:Num|Int|Str|PointArg)\s*\(\s*"([a-zA-Z0-9_]+)"\s*[,)]/g,
    (_, key: string) => { reads.add(key); return ""; });
  if (/\bLeaf_(?:Num|Int|Str|PointArg)\b/.test(rest)) return;
  const issues: BranchDiagnostic[] = [];
  for (const key of ["width", "height", "setback", "rows", "cols", "gap", "moduleWidth", "moduleHeight", "stringCount", "modulesPerString"]) {
    if (!Object.hasOwn(properties, key) || reads.has(key)) continue;
    const property: unknown = Reflect.get(properties, key);
    if (!property || typeof property !== "object" || !("type" in property)) continue;
    const helper = property.type === "integer" ? "Leaf_Int" : property.type === "number" ? "Leaf_Num" : null;
    if (helper) issues.push({ rule: "V7", path: "params.properties." + key,
      message: `Grid input "${key}" is never read. Use ${helper}("${key}", fallback) with the requested default and pass the value to the grid. Keep the input.` });
  }
  if (issues.length) throw new BranchPackageError(issues);
}
