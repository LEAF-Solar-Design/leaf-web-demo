// Server administrator only. Run with the harness grant volume and environment.
// node dist/scripts/studioLibrary.js review TENANT < draft.json
// node dist/scripts/studioLibrary.js publish TENANT REVIEW_DIGEST < draft.json
// node dist/scripts/studioLibrary.js status TENANT
// node dist/scripts/studioLibrary.js withdraw TENANT INSTALLED_DIGEST
// The reviewed draft uses studio.project-library.v1 without provider_sha256.
// An entry may omit its digest. A supplied digest must match. Only publish
// approved internal references suitable for the named provider and projects.
import { administerLibrary, Refused } from "../src/ports/impl/libraryAdmin.js";
import { PROJECT_LIBRARY_BYTES } from "../src/ports/impl/projectLibrary.js";

async function readDraft() {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of process.stdin) {
    size += chunk.length;
    if (size > PROJECT_LIBRARY_BYTES) throw new Refused("Draft exceeds the pack limit.");
    chunks.push(chunk);
  }
  return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)));
}

async function main() {
  const [command, name, expected, ...extra] = process.argv.slice(2);
  const dir = process.env.LEAF_GRANTS_DIR;
  if (!command || !dir || !name || extra.length) throw new Refused("Set LEAF_GRANTS_DIR and supply command and tenant.");
  return administerLibrary(dir, name, command, expected,
    command === "review" || command === "publish" ? await readDraft() : undefined);
}

main().then(result => console.log(JSON.stringify(result))).catch(err => {
  console.error(err instanceof Refused ? err.message : "Library operation failed. Check the draft, provider and grant directory.");
  process.exitCode = 1;
});
