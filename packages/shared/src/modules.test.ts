import assert from "node:assert/strict";
import { readdirSync } from "node:fs";
import { test } from "node:test";

// Node's coverage counts only the files a test loads: loading every module makes one that no test exercises count,
// with its lines uncovered, so the coverage floor (package.json "test") notices a module added without tests.
const SRC = new URL(".", import.meta.url);
const modules = readdirSync(SRC, { recursive: true, encoding: "utf8" })
  .filter((f) => f.endsWith(".ts") && !f.endsWith(".test.ts") && !f.endsWith(".d.ts"));

test("every module in src loads, so the coverage floor counts it", async () => {
  assert.ok(modules.length > 5, `found ${modules.length} modules: is the walk looking in src?`);
  for (const f of modules) await import(new URL(f, SRC).href);
});
