// The shadow drawn round an open mouth must stay faint: at 0.78 (22% darker) the owner saw dark grey-purple lips on a real webcam.
// The shader is a string, so the rule is checked on its source: the lip rim may darken the photo by at most 12%.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync(new URL("../src/facemesh/compositor.js", import.meta.url), "utf8");

test("the shadow round the open mouth darkens the photo's lips by at most 12%", () => {
  const m = src.match(/colour \*= mix\(1\.0, ([0-9.]+), lipRim\);/);
  assert.ok(m, "the lip rim line is there");
  const factor = Number(m[1]);
  assert.ok(factor >= 0.88 && factor <= 1.0, `lip rim factor ${factor} must be between 0.88 and 1.0`);
});

test("upper-body roomGain floor stays >= 0.90 to avoid grey wash on light photo shirts", () => {
  const m = src.match(/float roomGain = mix\(1\.0, clamp\(\(cL \+ cR\) \/ max\(pL \+ pR, 0\.06\), ([0-9.]+), ([0-9.]+)\)/);
  assert.ok(m, "the roomGain clamp line is present");
  const lo = Number(m[1]), hi = Number(m[2]);
  assert.ok(lo >= 0.90 && lo <= 1.0, `roomGain lower bound ${lo} must be >= 0.90`);
  assert.ok(hi >= 1.0 && hi <= 1.2, `roomGain upper bound ${hi} must be <= 1.2`);
});
