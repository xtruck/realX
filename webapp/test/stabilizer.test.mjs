import test from "node:test";
import assert from "node:assert/strict";
import { CREATIVE_MODES, buildCreativePrompt } from "../src/cloud/protocol.js";
import { adaptiveTemporalBlend, createCloudStabilizer, createFrameFreezeMonitor } from "../src/cloud/stabilizer.js";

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

test("createCloudStabilizer caches WebGL2 uniform locations and handles webglcontextlost", () => {
  let uniformLookups = 0;
  let attribLookups = 0;
  const listeners = {};
  const fakeGl = {
    VERTEX_SHADER: 1, FRAGMENT_SHADER: 2, COMPILE_STATUS: 3, LINK_STATUS: 4,
    ARRAY_BUFFER: 5, STATIC_DRAW: 6, TEXTURE_2D: 7, TEXTURE_MIN_FILTER: 8, TEXTURE_MAG_FILTER: 9,
    LINEAR: 10, TEXTURE_WRAP_S: 11, TEXTURE_WRAP_T: 12, CLAMP_TO_EDGE: 13,
    RGBA: 14, UNSIGNED_BYTE: 15, FLOAT: 16, TEXTURE0: 17, TEXTURE1: 18,
    FRAMEBUFFER: 19, COLOR_ATTACHMENT0: 20, TRIANGLE_STRIP: 21,
    createShader: () => ({}),
    shaderSource: () => {},
    compileShader: () => {},
    getShaderParameter: () => true,
    deleteShader: () => {},
    createProgram: () => ({}),
    attachShader: () => {},
    linkProgram: () => {},
    getProgramParameter: () => true,
    deleteProgram: () => {},
    createBuffer: () => ({}),
    deleteBuffer: () => {},
    bindBuffer: () => {},
    bufferData: () => {},
    createTexture: () => ({}),
    deleteTexture: () => {},
    bindTexture: () => {},
    texParameteri: () => {},
    texImage2D: () => {},
    createFramebuffer: () => ({}),
    deleteFramebuffer: () => {},
    bindFramebuffer: () => {},
    framebufferTexture2D: () => {},
    useProgram: () => {},
    getAttribLocation: () => { attribLookups += 1; return 0; },
    getUniformLocation: () => { uniformLookups += 1; return {}; },
    enableVertexAttribArray: () => {},
    vertexAttribPointer: () => {},
    activeTexture: () => {},
    viewport: () => {},
    uniform1i: () => {},
    uniform1f: () => {},
    drawArrays: () => {},
  };
  const canvas = {
    width: 0, height: 0,
    getContext: (kind) => (kind === "webgl2" ? fakeGl : null),
    addEventListener: (ev, fn) => { listeners[ev] = fn; },
    removeEventListener: (ev) => { delete listeners[ev]; },
  };
  const stab = createCloudStabilizer(canvas);
  assert.equal(stab.mode, "webgl2");
  const initUniforms = uniformLookups;
  const initAttribs = attribLookups;
  assert.equal(stab.draw({ width: 64, height: 64 }), true);
  assert.equal(stab.draw({ width: 64, height: 64 }), true);
  assert.equal(uniformLookups, initUniforms, "uniform locations must be cached, not queried per frame");
  assert.equal(attribLookups, initAttribs, "attrib locations must be cached, not queried per frame");

  let prevented = false;
  listeners.webglcontextlost({ preventDefault: () => { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(stab.isContextLost(), true);
  assert.equal(stab.draw({ width: 64, height: 64 }), false);
  stab.dispose();
  assert.equal(listeners.webglcontextlost, undefined);
});
