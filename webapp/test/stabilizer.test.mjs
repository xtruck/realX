import test from "node:test";
import assert from "node:assert/strict";
import { CREATIVE_MODES, buildCreativePrompt } from "../src/cloud/protocol.js";
import { adaptiveTemporalBlend, createFrameFreezeMonitor } from "../src/cloud/stabilizer.js";

test("adaptiveTemporalBlend smooths static pixels strongly and preserves fast-moving pixels", () => {
  // 2 pixels: pixel 0 is static (diff = 3), pixel 1 is fast-moving (diff = 200)
  const prev = new Uint8ClampedArray([100, 100, 100, 255, 10, 10, 10, 255]);
  const cur = new Uint8ClampedArray([101, 101, 101, 255, 110, 60, 60, 255]);
  adaptiveTemporalBlend(cur, prev, { diffLow: 8, diffHigh: 48, staticBlend: 0.72, motionBlend: 0.08 });

  // Static pixel blends heavily toward prev (101*0.28 + 100*0.72 = 100)
  assert.equal(cur[0], 100);
  // Fast-moving pixel keeps ~92% of cur (110*0.92 + 10*0.08 = 102)
  assert.equal(cur[4], 102);
  // Alpha untouched
  assert.equal(cur[3], 255);
  assert.equal(cur[7], 255);
});

test("createFrameFreezeMonitor detects stalls past threshold and recovers on next frame", () => {
  let t = 1000;
  let tickFn = null;
  const events = [];
  const mon = createFrameFreezeMonitor({
    freezeThresholdMs: 1000,
    now: () => t,
    setIntervalFn: (fn) => { tickFn = fn; return 1; },
    clearIntervalFn: () => { tickFn = null; },
    onFreezeChange: (frozen, gapMs) => events.push({ frozen, gapMs }),
  });

  mon.recordFrame(1000);
  t = 1500;
  tickFn();
  assert.equal(events.length, 0, "within threshold");

  t = 2200;
  tickFn();
  assert.equal(events.length, 1);
  assert.equal(events[0].frozen, true);
  assert.equal(mon.snapshot().frozen, true);

  t = 2300;
  mon.recordFrame(2300);
  assert.equal(events.length, 2);
  assert.equal(events[1].frozen, false);
  assert.equal(mon.snapshot().frozen, false);
  assert.equal(mon.snapshot().freezeCount, 1);

  mon.stop();
  assert.equal(tickFn, null);
});

test("CREATIVE_MODES and buildCreativePrompt cover all 5 modes and cap length at 300 chars", () => {
  for (const mode of ["character", "tryon", "local", "style", "background"]) {
    assert.ok(CREATIVE_MODES[mode]);
    const p = buildCreativePrompt(mode, "test detail");
    assert.ok(p.length > 0 && p.length <= 300);
  }
  const longText = "x".repeat(500);
  assert.equal(buildCreativePrompt("style", longText).length, 300);
  assert.match(buildCreativePrompt("unknown", ""), /Substitute the person/);
});
