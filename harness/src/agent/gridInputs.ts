import { LEAF_STD_CSX, LEAF_STD_PATH } from "../vendor/mushy-author/agent/leafStd.js";
import { BranchPackageError, type BranchDiagnostic, type BranchManifest } from "../vendor/mushy-author/registry/branchPackageSchema.js";

// Only reason about the vetted grid helpers with statically named arguments.
// Direct context reads, delegated access or computed keys need execution evidence.
export function checkGridInputs(params: BranchManifest["params"], files: Record<string, string>) {
  if (files[LEAF_STD_PATH] !== LEAF_STD_CSX) return;
  const properties = params.properties;
  if (!properties || typeof properties !== "object" || Array.isArray(properties)) return;
  const source = Object.entries(files).filter(([path]) => path !== LEAF_STD_PATH && path.endsWith(".csx"))
    .map(([, text]) => text).join("\n");
  if (!/\bLeaf_(?:RectGrid|Grid)\s*\(/.test(source) ||
      /\bArgs\b|\bCtx\b(?!\s*\.\s*(?:Cancel|Db)\b)|\\[uU]/.test(source)) return;
  const reads = new Set<string>();
  const rest = source.replace(/\bLeaf_(?:Num|Int|Str|PointArg)\s*\(\s*"([a-zA-Z0-9_]+)"\s*[,)]/g,
    (_, key: string) => { reads.add(key); return ""; });
  if (/\bLeaf_(?:Num|Int|Str|PointArg)\b/.test(rest)) return;
  const issues: BranchDiagnostic[] = [];
  for (const key of ["width", "height", "setback", "rows", "cols", "gap"]) {
    if (!Object.hasOwn(properties, key) || reads.has(key)) continue;
    const property: unknown = Reflect.get(properties, key);
    if (!property || typeof property !== "object" || !("type" in property)) continue;
    const helper = property.type === "integer" ? "Leaf_Int" : property.type === "number" ? "Leaf_Num" : null;
    if (helper) issues.push({ rule: "V7", path: "params.properties." + key,
      message: `Grid input "${key}" is never read. Use ${helper}("${key}", fallback) with the requested default and pass the value to the grid. Keep the input.` });
  }
  if (issues.length) throw new BranchPackageError(issues);
}
