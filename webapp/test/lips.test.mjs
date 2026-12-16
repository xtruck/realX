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
