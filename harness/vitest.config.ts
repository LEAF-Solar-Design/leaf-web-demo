import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    // Worker threads avoid spawning a separate Node process per worker while
    // preserving full file-level module isolation across tests that use vi.mock.
    pool: "threads",
  },
});
