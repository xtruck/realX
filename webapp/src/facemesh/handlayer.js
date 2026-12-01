// Your own hands, and what is in them, drawn on top of the photo's body (step S10c).
//
// The photo's shirt and arms are drawn over your live body, which would also cover your hands and a bottle you hold. So the live
// picture is drawn back on top, but only inside shapes around the tracked hands: a big soft circle for the palm and a chain of
// smaller circles along each finger, each with a soft edge. This file makes those shapes as triangles. The compositor fills them
// with the live picture (it never reads that picture back; see compositor.js).
//
// How much of a held object shows depends on `reach`: the shapes cover a bottle's width only as far as they extend. An object much
// bigger than the hand is cut off at the edge of the shapes. Finding the held object itself is a later step.
//
// Pure numbers in, numbers out: no DOM, no WebGL, so node can test it.

const CHAINS = [[1, 2, 3, 4], [5, 6, 7, 8], [9, 10, 11, 12], [13, 14, 15, 16], [17, 18, 19, 20]];
const PALM = [0, 5, 9, 13, 17];
const SEGMENTS = 14;                 // sides of each circle
const CORE = 0.62;                   // the share of a circle's radius that is fully solid; the rest fades out
export const MAX_CIRCLES = 80;
export const FAN_VERTS = 1 + 2 * SEGMENTS;   // vertices per circle in handFans(), so other layers can add per-circle data

/**
 * The circles to show for the hands, as { x, y, r } in image heights (x already times the aspect), like hairsim's units.
 * `hands` is a list of 21-point hands ({x, y} each, normalised 0..1), `aspect` the camera's width / height, `faceWidth` the live
 * face's width in the same units (so a bigger face means a bigger hand), `reach` scales every circle (1 = normal).
 */
export function handShapes(hands, aspect, faceWidth, reach = 1) {
  if (!Array.isArray(hands) || !(aspect > 0) || !(faceWidth > 0) || !(reach > 0)) return [];
  const R = Math.min(3, reach);
  const out = [];
  for (const hand of hands) {
    if (!hand || hand.length < 21) continue;
    const p = (i) => [hand[i].x * aspect, hand[i].y];
    const add = (x, y, r) => { if (Number.isFinite(x) && Number.isFinite(y) && out.length < MAX_CIRCLES) out.push({ x, y, r: r * R }); };
    const palm = PALM.map(p);
    add(palm.reduce((s, q) => s + q[0], 0) / palm.length, palm.reduce((s, q) => s + q[1], 0) / palm.length, faceWidth * 0.36);
    const [wx, wy] = p(0);
    add(wx, wy, faceWidth * 0.20);                                    // the wrist: the live hand joins the photo's sleeve here
    for (const chain of CHAINS) {
      for (let k = 0; k < chain.length; k++) {
        const [x, y] = p(chain[k]);
        add(x, y, faceWidth * (k === chain.length - 1 ? 0.11 : 0.12));
        if (k > 0) { const [qx, qy] = p(chain[k - 1]); add((x + qx) / 2, (y + qy) / 2, faceWidth * 0.11); }
      }
    }
  }
  return out;
}

/**
 * Triangle fans for the circles, in 0..1 screen coordinates (x divided back by the aspect). Each circle is a solid inner disc and a
 * ring that fades to nothing. Returns { positions, alphas, indices, count } (count is the number of vertices), or null when empty.
 */
export function handFans(circles, aspect) {
  if (!circles || circles.length === 0 || !(aspect > 0)) return null;
  const per = 1 + 2 * SEGMENTS;
  const n = circles.length;
  if (n * per > 65535) return null;
  const positions = new Float32Array(n * per * 2), alphas = new Float32Array(n * per), indices = new Uint16Array(n * SEGMENTS * 9);
  let ii = 0;
  circles.forEach((c, k) => {
    const base = k * per;
    const put = (v, x, y, a) => { positions[2 * (base + v)] = x / aspect; positions[2 * (base + v) + 1] = y; alphas[base + v] = a; };
    put(0, c.x, c.y, 1);
    for (let s = 0; s < SEGMENTS; s++) {
      const t = (s / SEGMENTS) * 2 * Math.PI, cx = Math.cos(t), cy = Math.sin(t);
      put(1 + s, c.x + cx * c.r * CORE, c.y + cy * c.r * CORE, 1);                // the solid edge
      put(1 + SEGMENTS + s, c.x + cx * c.r, c.y + cy * c.r, 0);                   // the faded edge
    }
    for (let s = 0; s < SEGMENTS; s++) {
      const n1 = (s + 1) % SEGMENTS;
      const a = base + 1 + s, b = base + 1 + n1, A = base + 1 + SEGMENTS + s, B = base + 1 + SEGMENTS + n1;
      indices[ii++] = base; indices[ii++] = a; indices[ii++] = b;                  // the solid disc
      indices[ii++] = a; indices[ii++] = A; indices[ii++] = b;                     // the soft ring
      indices[ii++] = b; indices[ii++] = A; indices[ii++] = B;
    }
  });
  return { positions, alphas, indices: indices.subarray(0, ii), count: n * per };
}

// --- the grip shape (step S10d): a guess about what a curled hand is holding ----------------------------------------------------
//
// No detector is used (the available object-detector weights have no verified licence, and the others would need the camera pixels
// in JavaScript; see docs/LICENSE-AUDIT.md). The guess is geometric: when a hand is curled around a bottle or a cup, the four
// fingers stack ALONG the object's long axis, which is the line from the index knuckle (point 5) to the little-finger knuckle
// (point 17). So the visible area is stretched along that line, centred just in front of the palm. It is a guess: a thin object, an
// object held differently, or a bigger one are not covered, and the shape also shows whatever else is in that area of the live picture.

export const GRIP_RATIO = 1.9;       // wrist-to-fingertip over wrist-to-knuckle: about 3 for an open hand, about 1 to 1.8 for a curled one
const GRIP_RADIUS = 0.27;            // of the face width: a bottle is about half a face wide
const GRIP_HALF = 0.9;               // of the face width, at extent 1: the shape reaches this far each way along the knuckle line
const GRIP_MAX_PER_HAND = 14;

/** True when the hand is curled around something. `hand` is 21 points ({x, y} normalised); `aspect` makes x and y the same unit. */
export function isGripping(hand, aspect = 1) {
  if (!hand || hand.length < 21 || !(aspect > 0)) return false;
  const d = (a, b) => Math.hypot((hand[a].x - hand[b].x) * aspect, hand[a].y - hand[b].y);
  const knuckle = d(0, 9), tip = d(0, 12);
  if (!Number.isFinite(knuckle) || !Number.isFinite(tip) || !(knuckle > 1e-6)) return false;
  return tip < knuckle * GRIP_RATIO;
}

/**
 * Circles that stretch the visible area along the knuckle line of each curled hand, as { x, y, r } in the same units as handShapes.
 * `extent` scales how far they reach (1 = about a face width each way); 0 or less gives none.
 */
export function gripShapes(hands, aspect, faceWidth, extent = 1) {
  if (!Array.isArray(hands) || !(aspect > 0) || !(faceWidth > 0) || !(extent > 0)) return [];
  const out = [];
  for (const hand of hands) {
    if (!isGripping(hand, aspect)) continue;
    const p = (i) => [hand[i].x * aspect, hand[i].y];
    const [ax, ay] = p(5), [bx, by] = p(17);
    const len = Math.hypot(ax - bx, ay - by);
    if (!(len > 1e-9)) continue;
    const ux = (ax - bx) / len, uy = (ay - by) / len;
    const palm = [0, 5, 9, 13, 17].map(p);
    const px = palm.reduce((s, q) => s + q[0], 0) / 5, py = palm.reduce((s, q) => s + q[1], 0) / 5;
    const [mx, my] = p(9);
    const cx = (px + mx) / 2, cy = (py + my) / 2;                       // just in front of the palm, where the object sits
    const half = Math.min(3, extent) * GRIP_HALF * faceWidth, r = GRIP_RADIUS * faceWidth, step = r * 0.8;
    const steps = Math.min(GRIP_MAX_PER_HAND, Math.max(1, Math.round((2 * half) / step) + 1));
    for (let k = 0; k < steps; k++) {
      const t = steps === 1 ? 0 : -half + (2 * half * k) / (steps - 1);
      const x = cx + ux * t, y = cy + uy * t;
      if (Number.isFinite(x) && Number.isFinite(y)) out.push({ x, y, r });
    }
  }
  return out;
}

// --- Smart eating / drinking / pinch-to-mouth occlusion -------------------------------------------------------------------------
// When a hand approaches the mouth holding food, a utensil, or a cup (pinch between thumb 4 and index 8 / middle 12, or curled
// grip near the mouth), reveal a soft foreground bridge from the fingertips toward the mouth so food/utensils/cups stay cleanly
// in front of the swapped face instead of being painted over. Pure geometry, no pixel read-back.
export const PINCH_RATIO = 0.55;
const EAT_NEAR = 1.25;               // hand-to-mouth activation distance in face widths
const EAT_MAX_PER_HAND = 6;

/** True when thumb tip (4) is pinched close to index tip (8) or middle tip (12), as when holding food or a fork/spoon. */
export function isPinching(hand, aspect = 1) {
  if (!hand || hand.length < 21 || !(aspect > 0)) return false;
  const d = (a, b) => Math.hypot((hand[a].x - hand[b].x) * aspect, hand[a].y - hand[b].y);
  const knuckle = d(0, 9);
  if (!Number.isFinite(knuckle) || !(knuckle > 1e-6)) return false;
  return Math.min(d(4, 8), d(4, 12)) < knuckle * PINCH_RATIO;
}

/**
 * Extra foreground reveal circles when a hand brings food, a utensil, or a cup near the mouth.
 * `mouth` is [mx, my] in image heights (x already times aspect); returns { x, y, r } circles in the same units.
 */
export function eatingShapes(hands, mouth, aspect, faceWidth, extent = 1) {
  if (!Array.isArray(hands) || !mouth || mouth.length < 2 || !(aspect > 0) || !(faceWidth > 0) || !(extent > 0)) return [];
  const [mx, my] = mouth;
  if (!Number.isFinite(mx) || !Number.isFinite(my)) return [];
  const out = [];
  const scale = Math.min(2, extent);
  for (const hand of hands) {
    if (!hand || hand.length < 21) continue;
    const pinch = isPinching(hand, aspect);
    const grip = isGripping(hand, aspect);
    const tx = ((hand[4].x + hand[8].x) * 0.5) * aspect;
    const ty = (hand[4].y + hand[8].y) * 0.5;
    if (!Number.isFinite(tx) || !Number.isFinite(ty)) continue;
    const dist = Math.hypot(mx - tx, my - ty);
    if (dist > EAT_NEAR * faceWidth * scale) continue;
    if (!pinch && !grip && dist > 0.75 * faceWidth * scale) continue;
    // Soft bridge from the fingertips/pinch point partway toward the mouth (covers fork tip, food bite, or cup rim)
    const reach = Math.min(dist * 0.85, 0.55 * faceWidth * scale);
    const ux = dist > 1e-6 ? (mx - tx) / dist : 0;
    const uy = dist > 1e-6 ? (my - ty) / dist : -1;
    const r = (grip ? 0.28 : 0.21) * faceWidth * Math.min(1.5, scale);
    const count = Math.min(EAT_MAX_PER_HAND, Math.max(2, Math.round(reach / Math.max(r * 0.6, 1e-4)) + 1));
    for (let k = 0; k < count; k++) {
      const f = count === 1 ? 0 : k / (count - 1);
      const x = tx + ux * reach * f, y = ty + uy * reach * f;
      if (Number.isFinite(x) && Number.isFinite(y)) out.push({ x, y, r: r * (1 - 0.18 * f) });
    }
  }
  return out;
}
