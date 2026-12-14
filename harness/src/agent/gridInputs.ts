import { LEAF_STD_CSX, LEAF_STD_PATH } from "../vendor/mushy-author/agent/leafStd.js";
import { BranchPackageError, type BranchDiagnostic, type BranchManifest } from "../vendor/mushy-author/registry/branchPackageSchema.js";

// Keep literal keys, but never treat comments or displayed examples as code.
// Interpolations can contain arbitrary expressions. Preserve the existing
// conservative check for those, raw strings, or incomplete literals.
function gridCode(text: string): string {
  const token = /\/\/[^\r\n\u0085\u2028\u2029]*|\/\*[\s\S]*?\*\/|@"(?:[^"]|"")*"|"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*'/y;
  const start = /\/[/*]|[$@]?[$@]?"|'/g;
  const chunks: string[] = [];
  let from = 0;
  for (let match; (match = start.exec(text));) {
    const i = match.index;
    if (match[0].includes("$") || text.startsWith('"""', i)) return text;
    token.lastIndex = i;
    const value = token.exec(text)?.[0];
    if (!value) return text;
    chunks.push(text.slice(from, i));
    if (value.startsWith("/")) chunks.push(" ");
    else if (/^@?"(?:Args|Ctx|Leaf_Num|Leaf_Int|Leaf_Str|Leaf_PointArg)"$/.test(value)) chunks.push('"_"');
    else if (/^@?"[a-zA-Z0-9_]+"$/.test(value)) chunks.push(value.replace(/^@/, ""));
    else chunks.push('""');
    from = start.lastIndex = token.lastIndex;
  }
  return chunks.join("") + text.slice(from);
}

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
    .map(([, text]) => gridCode(text)).join("\n");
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
