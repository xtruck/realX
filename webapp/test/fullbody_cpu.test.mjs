// Tests for the no-NVIDIA CPU/iGPU Photoreal Full-Body upgrades:
// 9-bone full-body skinning & anti-tear limb damping, live iris gaze & blink shading,
// smart eating/drinking occlusion bridge, multi-angle whole-head crossfade, and strict-CSP studio HTML.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { BONES, buildBodyPuppet, jointsFromPose, shouldersFromFace } from "../src/facemesh/puppet.js";
import { buildMesh, eyeGaze, mouthOpening, shapeWeights } from "../src/facemesh/mesh.js";
import { eatingShapes, isPinching } from "../src/facemesh/handlayer.js";
import { MeshCompositor } from "../src/facemesh/compositor.js";
import { RING_TRIANGLES } from "../src/facemesh/head.js";
import { TRIANGLE_COUNT } from "../src/facemesh/mesh.js";

function fullBodyPose(overrides = {}) {
  const lm = Array.from({ length: 33 }, () => ({ x: 0, y: 0, z: 0, visibility: 0 }));
  const set = (i, x, y, v = 0.99) => { lm[i] = { x, y, z: 0, visibility: v }; };
  set(11, 0.62, 0.25); set(12, 0.38, 0.25);
  set(13, 0.72, 0.38); set(14, 0.28, 0.38);
  set(15, 0.74, 0.50); set(16, 0.26, 0.50);
  set(23, 0.58, 0.52); set(24, 0.42, 0.52);
  set(25, 0.58, 0.72); set(26, 0.42, 0.72);
  set(27, 0.58, 0.92); set(28, 0.42, 0.92);
  for (const [i, v] of Object.entries(overrides)) lm[Number(i)] = { ...lm[Number(i)], ...v };
  return lm;
}

function fullBodyMask(w = 200, h = 400) {
  const data = new Uint8Array(w * h);
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const nx = x / w, ny = y / h;
    if (nx >= 0.22 && nx <= 0.78 && ny >= 0.22 && ny <= 0.96) data[y * w + x] = 255;
  }
  return { width: w, height: h, data };
}

test("full-body puppet supports 9 bones (torso, arms, and legs) and damps extreme foreshortening", () => {
  assert.equal(BONES.length, 9);
  const mask = fullBodyMask();
  const aspect = mask.width / mask.height;
  const p = buildBodyPuppet(mask, fullBodyPose(), aspect);
  assert.ok(p && p.stats.bones === 9, JSON.stringify(p && p.stats));
  // Move right ankle out and check lower-body vertices follow without NaN or blow-up
  assert.equal(p.update(jointsFromPose(fullBodyPose({ 28: { x: 0.30, y: 0.88 } }), aspect)), true);
  assert.ok(p.pos.every(Number.isFinite));
  // Limb damping reduces extreme arm snap compared to full 1.0 blend
  const raw = buildBodyPuppet(mask, fullBodyPose(), aspect);
  const damped = buildBodyPuppet(mask, fullBodyPose(), aspect);
  damped.limbBlend = 0.5;
  const extreme = jointsFromPose(fullBodyPose({ 16: { x: 0.10, y: 0.25 } }), aspect);
  raw.update(extreme); damped.update(extreme);
  let maxRaw = 0, maxDamped = 0;
  for (let i = 0; i < raw.count; i++) {
    maxRaw = Math.max(maxRaw, Math.hypot(raw.pos[2 * i] - raw.rest[2 * i], raw.pos[2 * i + 1] - raw.rest[2 * i + 1]));
    maxDamped = Math.max(maxDamped, Math.hypot(damped.pos[2 * i] - damped.rest[2 * i], damped.pos[2 * i + 1] - damped.rest[2 * i + 1]));
  }
  assert.ok(maxDamped < maxRaw && maxDamped > 0.01, `damped=${maxDamped} raw=${maxRaw}`);
});

test("eyeGaze tracks iris shift and blink openness from 478 landmarks", () => {
  const lm = Array.from({ length: 478 }, () => ({ x: 0.5, y: 0.5, z: 0 }));
  // Right eye corners (33/133), lids (159/145), iris (468) shifted right
  lm[33] = { x: 0.35, y: 0.40, z: 0 }; lm[133] = { x: 0.45, y: 0.40, z: 0 };
  lm[159] = { x: 0.40, y: 0.385, z: 0 }; lm[145] = { x: 0.40, y: 0.415, z: 0 };
  lm[468] = { x: 0.42, y: 0.40, z: 0 };
  // Left eye corners (362/263), blinked shut lids (386/374)
  lm[362] = { x: 0.55, y: 0.40, z: 0 }; lm[263] = { x: 0.65, y: 0.40, z: 0 };
  lm[386] = { x: 0.60, y: 0.399, z: 0 }; lm[374] = { x: 0.60, y: 0.401, z: 0 };
  lm[473] = { x: 0.60, y: 0.40, z: 0 };
  const g = eyeGaze(lm, 1);
  assert.ok(g.lx > 0.15 && g.lx <= 0.35, `lx=${g.lx}`);
  assert.ok(g.openL > 0.8, `openL=${g.openL}`);
  assert.ok(g.openR < 0.1, `openR=${g.openR}`);
});

test("eatingShapes builds a foreground bridge when pinching food near the mouth", () => {
  const hand = Array.from({ length: 21 }, () => ({ x: 0.5, y: 0.65, z: 0 }));
  hand[0] = { x: 0.5, y: 0.78, z: 0 };
  hand[9] = { x: 0.5, y: 0.66, z: 0 };
  hand[4] = { x: 0.505, y: 0.58, z: 0 };
  hand[8] = { x: 0.51, y: 0.585, z: 0 };
  assert.equal(isPinching(hand, 1), true);
  const near = eatingShapes([hand], [0.5, 0.52], 1, 0.25, 1);
  assert.ok(near.length >= 2, `expected eating bridge circles, got ${near.length}`);
  const far = eatingShapes([hand], [0.1, 0.1], 1, 0.25, 1);
  assert.equal(far.length, 0, "far hand does not trigger eating occlusion");
});

test("multi-angle addAngle with headMask draws whole head (face + ring) from side photo", () => {
  const calls = [];
  const gl = new Proxy({}, {
    get(_t, name) {
      if (name === "getParameter") return () => 4096;
      if (name === "getShaderParameter" || name === "getProgramParameter") return () => true;
      if (typeof name === "string" && /^[A-Z_0-9]+$/.test(name)) return name;
      return (...args) => { calls.push([name, ...args]); return { id: calls.length }; };
    },
  });
  const face = (x, y) => Array.from({ length: 478 }, (_, i) => ({ x: x + (i % 10) / 100, y: y + Math.floor(i / 10) / 1000, z: 0 }));
  const c = new MeshCompositor({ width: 640, height: 480, getContext: () => gl }, buildMesh());
  const photo = { naturalWidth: 640, naturalHeight: 480 };
  const mask = { width: 2, height: 2, data: new Uint8Array(4).fill(255) };
  c.setPhoto(photo, face(0.2, 0.2));
  c.setHeadMask(mask); c.setHead(true);
  const id = c.addAngle(photo, face(0.25, 0.2), mask);
  c.setFaceMix({ from: id, to: id, t: 1 });
  const before = calls.length;
  c.draw(face(0.3, 0.3));
  const draws = calls.slice(before).filter((k) => k[0] === "drawElements");
  assert.equal(draws.length, 1);
  assert.equal(draws[0][2], (TRIANGLE_COUNT + RING_TRIANGLES) * 3);
});

test("streamlined photoreal studio HTML has zero avatar links and zero inline scripts (strict CSP)", () => {
  const html = readFileSync(new URL("../src/facemesh/facemesh.html", import.meta.url), "utf8");
  assert.ok(!html.includes("/avatar"), "no 3D avatar link remains");
  assert.ok(!/onclick=/i.test(html), "no inline onclick handlers (blocked by CSP)");
  assert.ok(!/<script>\s*\S/i.test(html), "no inline <script> block (blocked by CSP)");
  assert.ok(!html.includes("fonts.googleapis.com"), "100% local assets, no external CDN fonts");
});

test("buildBodyPuppet falls back to face-estimated shoulders on close-up portraits when Pose misses shoulders", () => {
  const mask = fullBodyMask(200, 260);
  const faceLm = Array.from({ length: 478 }, () => ({ x: 0.5, y: 0.4, z: 0 }));
  faceLm[234] = { x: 0.35, y: 0.35, z: 0 };
  faceLm[454] = { x: 0.65, y: 0.35, z: 0 };
  faceLm[10] = { x: 0.5, y: 0.15, z: 0 };
  faceLm[152] = { x: 0.5, y: 0.55, z: 0 };
  const est = shouldersFromFace(faceLm, 200 / 260);
  assert.ok(est && est.lSh && est.rSh && est.lSh[1] > 0.55);
  const p = buildBodyPuppet(mask, null, 200 / 260, { photoFace: faceLm });
  assert.ok(p && p.stats.points > 12 && p.stats.bones === 1, "torso puppet built from portrait face landmarks");
  // Even without Pose landmarks, head-pinned liveHead drives the body puppet cleanly at 30 FPS
  assert.equal(p.update(null, { chin: [0.55 * (200 / 260), 0.60], faceW: 0.30 * (200 / 260) }), true);
  assert.ok(p.pos.every(Number.isFinite));
});

test("mouthOpening reports 0 when closed, >0.8 when open, and outer lips stay 100% live in shapeWeights", () => {
  const w = shapeWeights();
  assert.equal(w[61], 0, "mouth corner stays 100% live");
  assert.equal(w[17], 0, "lower outer lip stays 100% live so opening mouth never folds lips");
  const lm = Array.from({ length: 478 }, () => ({ x: 0.5, y: 0.5, z: 0 }));
  lm[10] = { x: 0.5, y: 0.2, z: 0 }; lm[152] = { x: 0.5, y: 0.8, z: 0 };
  lm[78] = { x: 0.42, y: 0.6, z: 0 }; lm[308] = { x: 0.58, y: 0.6, z: 0 };
  lm[13] = { x: 0.5, y: 0.598, z: 0 }; lm[14] = { x: 0.5, y: 0.602, z: 0 };
  assert.equal(mouthOpening(lm, 1).open, 0, "closed lips give open = 0");
  lm[13] = { x: 0.5, y: 0.58, z: 0 }; lm[14] = { x: 0.5, y: 0.64, z: 0 };
  const opened = mouthOpening(lm, 1);
  assert.ok(opened.open > 0.8 && opened.rx > 0.05 && opened.ry > 0.02, JSON.stringify(opened));
});
