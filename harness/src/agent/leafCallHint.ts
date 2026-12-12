import { leafPiecesEnabled, LEAF_STD_SIGNATURES } from "../vendor/mushy-author/agent/leafStd.js";

// Keep feedback in sync with the signatures in the author prompt. Only echo
// library text, never an identifier or a suggested edit from model source.
const signatures = new Map<string, string>();
for (const line of LEAF_STD_SIGNATURES.split("\n")) {
  const match = /^(.+? (Leaf_\w+)(?:<\w+>)?\([^)]*\))/.exec(line);
  if (match) signatures.set(match[2], match[1]);
}

export function leafCallHint(diagnostics: readonly string[]): string {
  if (!leafPiecesEnabled()) return "";
  for (const diagnostic of diagnostics.slice(0, 10)) {
    // Roslyn includes the method name for bad arity, named arguments,
    // missing required arguments and failed generic inference.
    const call = /\bCS(?:1501|1739|7036|0411): [^'\n]*(?:'[^'\n]+' of )?'(?:\w+\.)*(Leaf_\w+)(?=['(<])/.exec(diagnostic);
    if (!call) continue;
    const signature = signatures.get(call[1]);
    if (signature) return " Check the call against the library signature: " + signature;
  }
  return "";
}
