import assert from "node:assert/strict";
import { test } from "node:test";

import { askTimeoutMs } from "./askTimeout.ts";

test("ASK_TIMEOUT_MS: whole milliseconds as digits, else the default", () => {
  assert.equal(askTimeoutMs("120000"), 120_000);
  assert.equal(askTimeoutMs(undefined), 45_000);
  // anything else falls back: "120s" is not 120 ms, and number forms beyond plain digits aren't accepted
  for (const bad of ["", "120s", "1e5", "0x10", "-5", "0", "1.5", " 90000"]) assert.equal(askTimeoutMs(bad), 45_000, bad);
});
