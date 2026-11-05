import assert from "node:assert/strict";
import { test } from "node:test";

import { DELAYED_MESSAGE } from "@searchsvc/shared/upload";

import { statusBadge, type BadgeFile } from "./statusBadge.ts";

const file = (over: Partial<BadgeFile>): BadgeFile => ({
  status: "indexed", reason_code: null, reason: null, current_version: 1, version: 1, ...over,
});

test("a ready file is Ready", () => {
  assert.deepEqual(statusBadge(file({})), { tone: "ok", text: "Ready" });
});

test("a ready file whose new version was canceled is still Ready, not a busy 'deleted'", () => {
  // canceling a new version is the user's choice, not a problem: v1 is usable
  assert.deepEqual(statusBadge(file({ status: "deleted", version: 2, current_version: 1, reason_code: "canceled" })),
    { tone: "ok", text: "Ready" });
});

test("a file with nothing usable whose last version was canceled says Canceled", () => {
  // v1 failed, v2 canceled: under the list's "Failed" filter (nothing usable), but the badge says what
  // happened: the user canceled it ("Failed" in the glossary means the service couldn't finish)
  const b = statusBadge(file({ status: "deleted", version: 2, current_version: null, reason_code: "canceled" }));
  assert.deepEqual([b.tone, b.text], ["error", "Canceled"]);
  assert.ok(b.title);
});

test("a file with nothing usable whose last version the owner deleted says Deleted", () => {
  const b = statusBadge(file({ status: "deleted", version: 2, current_version: null, reason_code: "deleted" }));
  assert.deepEqual([b.tone, b.text], ["error", "Deleted"]);
});

test("a failed new version of a ready file says which version failed", () => {
  const b = statusBadge(file({ status: "rejected", version: 3, current_version: 1, reason_code: "malware" }));
  assert.deepEqual([b.tone, b.text], ["error", "v3 failed"]);
});

test("a file that failed outright says Failed, with the reason as its title", () => {
  const b = statusBadge(file({ status: "rejected", current_version: null, reason_code: "malware" }));
  assert.deepEqual([b.tone, b.text], ["error", "Failed"]);
  assert.match(b.title ?? "", /malware/i);
});

test("a processing file shows its step, or the delay when it takes longer than usual", () => {
  assert.deepEqual(statusBadge(file({ status: "scanned", current_version: null })),
    { tone: "busy", text: "Reading text…" });
  assert.deepEqual(statusBadge(file({ status: "scanned", current_version: null, delayed: true })),
    { tone: "busy", text: DELAYED_MESSAGE });
});
