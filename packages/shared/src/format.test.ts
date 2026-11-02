import assert from "node:assert/strict";
import { test } from "node:test";

import { first, formatBytes, formatNumber, formatPct, formatTime, gbToBytes, parseDays, quotaLevel, relativeTime, safeNextPath, shortDay, text, trend } from "./format.ts";
import type { UsagePoint } from "./types.ts";

test("formatBytes", () => {
  assert.equal(formatBytes(0), "0 B");
  assert.equal(formatBytes(1023), "1023 B");
  assert.equal(formatBytes(1536), "1.5 KB");
  assert.equal(formatBytes(10 * 1024 ** 3), "10.0 GB");
  assert.equal(formatBytes(250 * 1024 ** 2), "250 MB");
  assert.equal(formatBytes(-1), "—");
  assert.equal(formatBytes(Number.NaN), "—");
});

test("formatNumber and formatPct", () => {
  assert.equal(formatNumber(1234), "1,234");
  assert.equal(formatNumber(12_345), "12.3k");
  assert.equal(formatNumber(2_500_000), "2.5M");
  assert.equal(formatPct(4.25), "4.3%");
  assert.equal(formatPct(87.6), "88%");
  assert.equal(formatPct(null), "—");
});

test("time formatting is UTC and stable", () => {
  assert.equal(formatTime(1793451390), "2026-10-31 12:56 UTC");
  assert.equal(formatTime(0), "—");
  const now = 1_800_000_000;
  assert.equal(relativeTime(now - 30, now), "just now");
  assert.equal(relativeTime(now - 600, now), "10m ago");
  assert.equal(relativeTime(now - 7200, now), "2h ago");
  assert.equal(relativeTime(now - 3 * 86400, now), "3d ago");
  assert.equal(relativeTime(0, now), "never");
  assert.equal(shortDay("2026-10-31"), "Oct 31");
  assert.equal(shortDay("garbage"), "garbage");
});

test("quotaLevel thresholds", () => {
  assert.equal(quotaLevel(10), "ok");
  assert.equal(quotaLevel(80), "warn");
  assert.equal(quotaLevel(97), "critical");
  assert.equal(quotaLevel(null), "ok");
});

const point = (day: string, searches: number): UsagePoint => ({
  day, searches, storage_bytes: 0, files: 0, versions: 0, users: 0, uploads: 0, downloads: 0, asks: 0, llm_tokens: 0,
});

test("trend compares halves of a series", () => {
  assert.equal(trend([point("a", 10), point("b", 10), point("c", 15), point("d", 15)], "searches"), 50);
  assert.equal(trend([point("a", 0), point("b", 5)], "searches"), null);
  assert.equal(trend([point("a", 1)], "searches"), null);
});

test("input parsing", () => {
  assert.equal(parseDays("7"), 7);
  assert.equal(parseDays("8"), 30);
  assert.equal(parseDays(undefined), 30);
  assert.equal(parseDays(["90", "7"]), 90);
  assert.equal(gbToBytes("1"), 1024 ** 3);
  assert.equal(gbToBytes("0"), null);
  assert.equal(gbToBytes("abc"), null);
  assert.equal(first(["a", "b"]), "a");
});

test("safeNextPath only allows paths on this site", () => {
  assert.equal(safeNextPath("/files?status=ready"), "/files?status=ready");
  assert.equal(safeNextPath("/signed-in"), "/signed-in");
  for (const bad of ["//evil.test", "https://evil.test", "/\\evil.test", "files", "", null, undefined, 42,
    "/ok\nSet-Cookie: x", "/" + "a".repeat(600)]) {
    assert.equal(safeNextPath(bad), "/files", String(bad));
  }
  assert.equal(safeNextPath("//x", "/login"), "/login");
});

test("text: only strings pass; a File posted where a field was expected becomes empty, not '[object File]'", () => {
  assert.equal(text("alice"), "alice");
  assert.equal(text(new File(["x"], "evil.txt")), "");
  for (const v of [null, undefined, 42, { a: 1 }, ["a"]]) assert.equal(text(v), "");
  const form = new FormData();
  form.set("email", new File(["x"], "x.html"));
  assert.equal(text(form.get("email")), "");
});
