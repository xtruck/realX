// The studio's engine choice: which picture is shown, and that the pod is only ever reached from the gated branch of the frame loop.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { GpuEngine, gpuWanted, pickSource } from "../src/facemesh/gpu.js";

const page = readFileSync(new URL("../src/facemesh/page.js", import.meta.url), "utf8");

test("local mode never shows the GPU picture, even when one is fresh", () => {
  assert.equal(pickSource("local", true), "local");
  assert.equal(pickSource("local", false), "local");
});

test("gpu and auto show the GPU picture only while it is fresh; otherwise the local render takes over", () => {
  for (const mode of ["gpu", "auto"]) {
    assert.equal(pickSource(mode, true), "gpu");
    assert.equal(pickSource(mode, false), "local");
  }
});

test("only gpu and auto want a pod", () => {
  assert.equal(gpuWanted("local"), false);
  assert.equal(gpuWanted("gpu"), true);
  assert.equal(gpuWanted("auto"), true);
  assert.equal(gpuWanted("anything else"), false);
});

test("camera pictures reach the pod only after the consent and label gates of the frame loop", () => {
  const tick = page.indexOf("gpu.tick(video, now)");
  const consentGate = page.indexOf("const verdict = consent.valid();");
  const labelGate = page.indexOf("else if (gate.label)");
  assert.ok(tick > 0 && consentGate > 0 && labelGate > 0);
  assert.ok(tick > labelGate && labelGate > consentGate, "gpu.tick comes after both gates, in the branch that passed them");
  assert.equal(page.split("gpu.tick(").length - 1, 1, "there is exactly one place that sends a picture to the pod");
});

test("the pod address and token are never written to storage", () => {
  const gpuSrc = readFileSync(new URL("../src/facemesh/gpu.js", import.meta.url), "utf8");
  for (const text of [page, gpuSrc]) assert.ok(!/localStorage|sessionStorage|indexedDB/.test(text.replace(/\/\/.*$/gm, "")));
});

test("GpuEngine.tick ignores frames safely when scratch 2D context is null", () => {
  const origDoc = globalThis.document;
  globalThis.document = {
    createElement: (tag) => {
      if (tag === "img") return { removeAttribute: () => {} };
      return { width: 0, height: 0, getContext: () => null, toBlob: () => {} };
    },
  };
  try {
    const eng = new GpuEngine({ onState: () => {} });
    eng._authed = true;
    eng._ws = { readyState: 1, bufferedAmount: 0 };
    assert.doesNotThrow(() => eng.tick({ readyState: 2, videoWidth: 640, videoHeight: 480 }, 10_000));
  } finally {
    globalThis.document = origDoc;
  }
});
