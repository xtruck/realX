import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { STALE_MS, VCAM_WIDTH, VcamSink, explainVcam, packRawRgbaFrame } from "../src/facemesh/vcam.js";

// --- stand-ins: a server, a clock, canvases ---------------------------------------------------------------------------------

function rig({ startReply = { status: 200, body: { state: "running", error: null } }, frameStatus = 204, fps = 24, maxFails = 5 } = {}) {
  const calls = [];
  const clock = { t: 1000 };
  const timers = [];
  const canvases = [];
  const reply = (status, body) => ({ status, ok: status < 400, json: async () => body });
  const fetchFn = async (path, init = {}) => {
    calls.push({ path, init });
    if (path === "/api/vcam/start") return reply(startReply.status, startReply.body);
    if (path === "/api/vcam/stop") return reply(200, { state: "off" });
    if (path === "/api/vcam/frame") return { status: typeof frameStatus === "function" ? frameStatus() : frameStatus };
    return reply(404, {});
  };
  const makeCanvas = () => {
    const ops = [];
    const canvas = {
      width: 0, height: 0, ops,
      getContext: () => ({ drawImage: (src) => ops.push(["draw", src.name]), fillRect: () => ops.push(["fill"]), set fillStyle(v) { ops.push(["style", v]); } }),
      toBlob: (cb, type, quality) => { ops.push(["blob", type, quality]); cb({ size: 1234, type }); },
    };
    canvases.push(canvas);
    return canvas;
  };
  const stops = [];
  const sink = new VcamSink({
    fetchFn, makeCanvas, now: () => clock.t, fps, maxFails, onStop: (why) => stops.push(why),
    setIntervalFn: (fn) => { timers.push(fn); return timers.length; },
    clearIntervalFn: (id) => { timers[id - 1] = null; },
  });
  return { sink, calls, clock, timers, canvases, stops };
}

const video = { name: "video", videoWidth: 1920, videoHeight: 1080 };
const overlay = { name: "face" };
const frames = (calls) => calls.filter((c) => c.path === "/api/vcam/frame");
const settle = () => new Promise((r) => setTimeout(r, 0));

// --- start and stop -------------------------------------------------------------------------------------------------------

test("start asks the local server for the camera and reports success only when it is running", async () => {
  const { sink, calls } = rig();
  const r = await sink.start();
  assert.deepEqual(r, { ok: true, error: null });
  assert.equal(sink.active, true);
  assert.equal(calls[0].path, "/api/vcam/start");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.deepEqual(JSON.parse(calls[0].init.body), { width: 1280, height: 720, fps: 24 });
  assert.ok(calls.every((c) => c.path.startsWith("/")), "only same-origin paths are ever requested");
});

test("a driver that cannot open is reported by its fixed code and nothing is sent afterwards", async () => {
  const { sink, calls } = rig({ startReply: { status: 200, body: { state: "error", error: "backend_missing" } } });
  const r = await sink.start();
  assert.deepEqual(r, { ok: false, error: "backend_missing" });
  assert.equal(sink.active, false);
  assert.equal(sink.push(video, overlay), false);
  assert.equal(frames(calls).length, 0);
});

test("a refused start (bad settings, no token) is an error too", async () => {
  for (const status of [400, 401, 403]) {
    const { sink } = rig({ startReply: { status, body: { error: "no" } } });
    const r = await sink.start();
    assert.equal(r.ok, false);
    assert.equal(sink.active, false);
  }
});

test("stop closes the camera on the server and stops the watchdog", async () => {
  const { sink, calls, timers } = rig();
  await sink.start();
  assert.equal(typeof timers[0], "function");
  await sink.stop();
  assert.equal(sink.active, false);
  assert.equal(timers[0], null);
  assert.equal(calls.at(-1).path, "/api/vcam/stop");
  await sink.stop();                                   // a second stop sends nothing more
  assert.equal(calls.filter((c) => c.path === "/api/vcam/stop").length, 1);
});

// --- pushing pictures -----------------------------------------------------------------------------------------------------

test("a pushed picture is the camera with the photo drawn over it, as JPEG, scaled to at most 1280 wide, not mirrored", async () => {
  const { sink, calls, canvases } = rig();
  await sink.start();
  assert.equal(sink.push(video, overlay), true);
  await settle();
  const c = canvases[0];
  assert.deepEqual(c.ops.filter((o) => o[0] === "draw").map((o) => o[1]), ["video", "face"], "camera first, photo over it");
  assert.equal(c.width, VCAM_WIDTH);
  assert.equal(c.height, 720);
  assert.deepEqual(c.ops.find((o) => o[0] === "blob"), ["blob", "image/jpeg", 0.85]);
  const f = frames(calls);
  assert.equal(f.length, 1);
  assert.equal(f[0].init.headers["Content-Type"], "image/jpeg");
  assert.equal(f[0].init.credentials, "same-origin");
});

test("the cloud path sends one finished picture (a video or an image element) as it is, scaled to at most 1280 wide", async () => {
  const { sink, calls, canvases } = rig();
  await sink.start();
  const image = { name: "gpu-image", naturalWidth: 3840, naturalHeight: 2160 };   // an <img> only has natural sizes
  assert.equal(sink.pushSource(image), true);
  await settle();
  assert.deepEqual(canvases[0].ops.filter((o) => o[0] === "draw").map((o) => o[1]), ["gpu-image"], "just the GPU picture, nothing drawn over it");
  assert.equal(canvases[0].width, 1280);
  assert.equal(canvases[0].height, 720);
  assert.equal(frames(calls).length, 1);
});

test("a picture that has not loaded yet is not sent and does not count as fresh", async () => {
  const { sink, calls, clock, timers } = rig();
  await sink.start();
  assert.equal(sink.pushSource({ name: "img", naturalWidth: 0, naturalHeight: 0 }), false);
  clock.t += 2000; timers[0](); await settle();
  assert.equal(frames(calls).length, 1, "only the black picture, because nothing real was ever shown");
});

test("nothing is sent before start, after stop, or for a camera with no picture yet", async () => {
  const { sink, calls } = rig();
  assert.equal(sink.push(video, overlay), false);
  await sink.start();
  assert.equal(sink.push({ name: "v", videoWidth: 0, videoHeight: 0 }, overlay), false);
  await sink.stop();
  assert.equal(sink.push(video, overlay), false);
  assert.equal(frames(calls).length, 0);
});

test("the rate is capped and only one picture is ever in flight (a slow driver cannot build a backlog)", async () => {
  const { sink, calls, clock } = rig({ fps: 20 });          // 50 ms apart
  await sink.start();
  assert.equal(sink.push(video, overlay), true);
  clock.t += 10; assert.equal(sink.push(video, overlay), false, "too soon");
  await settle();
  clock.t += 60; assert.equal(sink.push(video, overlay), true);
  assert.equal(sink.push(video, overlay), false, "the previous one has not been answered yet");
  await settle();
  assert.equal(frames(calls).length, 2);
});

// --- the stale-picture watchdog -------------------------------------------------------------------------------------------

test("when the photo stops being drawn, one black picture replaces the last face", async () => {
  const { sink, calls, clock, timers, canvases } = rig();
  await sink.start();
  sink.push(video, overlay);
  await settle();
  clock.t += STALE_MS - 50; timers[0]();
  await settle();
  assert.equal(frames(calls).length, 1, "still fresh: nothing extra is sent");
  clock.t += 100; timers[0]();
  await settle();
  assert.equal(frames(calls).length, 2, "stale: one black picture");
  assert.ok(canvases[0].ops.some((o) => o[0] === "style" && o[1] === "#000"), "the blank picture is black");
  assert.ok(canvases[0].ops.some((o) => o[0] === "fill"));
  clock.t += 5000; timers[0]();
  await settle();
  assert.equal(frames(calls).length, 2, "and only one, not one every tick");
});

test("a photo drawn again after a blank resumes the output", async () => {
  const { sink, calls, clock, timers } = rig();
  await sink.start();
  clock.t += 2000; timers[0](); await settle();
  assert.equal(frames(calls).length, 1);
  clock.t += 100;
  assert.equal(sink.push(video, overlay), true);
  await settle();
  assert.equal(frames(calls).length, 2);
  clock.t += 2000; timers[0](); await settle();
  assert.equal(frames(calls).length, 3, "a new stall blanks again");
});

// --- failures -------------------------------------------------------------------------------------------------------------

test("repeated refusals stop the output and say so; one good answer resets the count", async () => {
  let n = 0;
  const { sink, clock, stops } = rig({ frameStatus: () => (n++ % 3 === 2 ? 204 : 409), maxFails: 3 });
  await sink.start();
  for (let i = 0; i < 6; i++) { clock.t += 100; sink.push(video, overlay); await settle(); }
  assert.equal(sink.active, true, "an occasional failure is tolerated");
  const dead = rig({ frameStatus: 409, maxFails: 3 });
  await dead.sink.start();
  for (let i = 0; i < 5; i++) { dead.clock.t += 100; dead.sink.push(video, overlay); await settle(); }
  assert.equal(dead.sink.active, false);
  assert.equal(dead.stops.length, 1);
  assert.equal(stops.length, 0);
});

// --- wiring in the page: the output is gated by the same branch that draws the photo --------------------------------------

const page = readFileSync(new URL("../src/facemesh/page.js", import.meta.url), "utf8");

test("the page pushes pictures only from the branch that drew a photo, after the consent and label checks", () => {
  const calls = [...page.matchAll(/vcam\.push\(/g)];
  assert.equal(calls.length, 1, "exactly one place sends a picture");
  const at = calls[0].index;
  const drawAt = page.indexOf("probe.drawn = compositor.draw(", 0);
  const gateAt = page.indexOf("else if (gate.label) { compositor.clear(); probe.drawn = 0; }");
  assert.ok(gateAt > 0 && drawAt > gateAt && at > drawAt, "push comes after the label gate and after compositor.draw");
  const block = page.slice(gateAt, at);
  assert.ok(!/\bendPhoto\b|\bcompositor\.clear\(\)/.test(page.slice(drawAt, at)), "no path that cleared the photo reaches the push");
  assert.ok(block.includes("probe.drawn = compositor.draw("));
  assert.match(page.slice(at - 80, at + 120), /probe\.drawn\s*>\s*0/, "and only when something was really drawn");
});

const cloud = readFileSync(new URL("../src/cloud/cloud.js", import.meta.url), "utf8");
const cloudHtml = readFileSync(new URL("../src/cloud/cloud.html", import.meta.url), "utf8");

test("the cloud page sends the GPU picture from one place, and only while the stream is live and the label guard passes", () => {
  assert.equal([...cloud.matchAll(/vcam\.pushSource\(/g)].length, 1, "exactly one place sends a picture");
  const fn = cloud.slice(cloud.indexOf("function outputElement()"), cloud.indexOf("function syncVcamButton()"));
  assert.match(fn, /!streamActive\s*\|\|\s*probe\.label/, "no element is offered unless the stream is active and the label is fine");
  assert.match(cloud, /const el = outputElement\(\);\s*if \(el\) vcam\.pushSource\(el\)/, "the pump sends only what outputElement allows");
});

test("stopping the cloud stream closes the virtual camera, and the page has its button", () => {
  const stop = cloud.slice(cloud.indexOf("async function stopStream("), cloud.indexOf("function wireUi()"));
  assert.ok(stop.includes("endVcamPump()") && stop.includes("vcam.stop()"));
  assert.match(cloudHtml, /<button id="vcamBtn"/);
  assert.ok(!/onclick=/.test(cloudHtml), "no inline handler (strict CSP)");
});

test("ending a photo or stopping the session closes the virtual camera path as well", () => {
  assert.match(page, /async function stopSession|function stopSession|stopped = true/);
  assert.ok(page.includes("vcam.stop()"), "the page stops the virtual camera when the session stops");
});

test("start forwards whitelisted mfcam/pyvirtualcam backend and ignores unlisted backends", async () => {
  const sent = [];
  const sink = new VcamSink({
    fetchFn: async (_url, init) => {
      sent.push(JSON.parse(init.body));
      return { status: 200, json: async () => ({ state: "running" }) };
    },
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });
  await sink.start({ backend: "mfcam" });
  assert.equal(sent[0].backend, "mfcam");
  await sink.start({ backend: "softcam" });
  assert.equal("backend" in sent[1], false, "unlisted backend is omitted");
  assert.match(cloudHtml, /<select id="vcamBackend"/);
});

test("explainVcam provides mfcam-specific instructions and binary wsFactory sends RXRF packets with backpressure", async () => {
  assert.match(explainVcam("device_unavailable", "mfcam"), /regsvr32/i);
  assert.match(explainVcam("backend_missing", "mfcam"), /Windows 11/i);

  const wsSent = [];
  const fakeWs = {
    readyState: 1,
    bufferedAmount: 0,
    send: (pkt) => wsSent.push(pkt),
    close: () => { fakeWs.readyState = 3; },
  };
  const sink = new VcamSink({
    fetchFn: async () => ({ status: 200, ok: true, json: async () => ({ state: "running" }) }),
    wsFactory: () => fakeWs,
    makeCanvas: () => ({
      width: 0, height: 0,
      getContext: () => ({
        drawImage: () => {},
        getImageData: (_x, _y, w, h) => ({ data: new Uint8Array(w * h * 4).fill(77) }),
      }),
    }),
    now: () => 1000,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });
  await sink.start({ backend: "mfcam" });
  assert.equal(sink.push(video, overlay), true);
  assert.equal(wsSent.length, 1);
  const pkt = wsSent[0];
  assert.equal(String.fromCharCode(pkt[0], pkt[1], pkt[2], pkt[3]), "RXRF");
  assert.equal(pkt.byteLength, 12 + 1280 * 720 * 4);

  // Backpressure drops frame instead of queueing
  fakeWs.bufferedAmount = 100 * 1024 * 1024;
  sink.sentAt = 0;
  assert.equal(sink.push(video, overlay), false);
  assert.equal(wsSent.length, 1);

  const raw = packRawRgbaFrame(4, 2, 9, new Uint8Array(4 * 2 * 4));
  assert.equal(raw.byteLength, 12 + 32);

  // Buffer reuse avoids per-frame allocations
  const reused = packRawRgbaFrame(4, 2, 10, new Uint8Array(4 * 2 * 4), raw);
  assert.equal(reused, raw);

  // VcamSink requests { willReadFrequently: true }
  const ctxOpts = [];
  const sink2 = new VcamSink({
    fetchFn: async () => ({ status: 200, ok: true, json: async () => ({ state: "running" }) }),
    wsFactory: () => fakeWs,
    makeCanvas: () => ({
      width: 0, height: 0,
      getContext: (_t, opts) => {
        ctxOpts.push(opts);
        return { drawImage: () => {}, getImageData: (_x, _y, w, h) => ({ data: new Uint8Array(w * h * 4) }) };
      },
    }),
    now: () => 1000,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });
  await sink2.start({ backend: "mfcam" });
  sink2.push(video, overlay);
  assert.equal(ctxOpts[0]?.willReadFrequently, true);
});

test("VcamSink auto-reconnects /ws/vcam up to 3 times on micro-cuts, resets on open, and halts on stop", async () => {
  const socks = [];
  const timers = [];
  const sink = new VcamSink({
    fetchFn: async () => ({ status: 200, ok: true, json: async () => ({ state: "running" }) }),
    wsFactory: () => {
      const s = { readyState: 1, bufferedAmount: 0, send: () => {}, close: () => { s.readyState = 3; } };
      socks.push(s);
      return s;
    },
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
    setTimeoutFn: (fn) => { timers.push(fn); return timers.length; },
    clearTimeoutFn: () => {},
  });

  await sink.start({ backend: "mfcam" });
  assert.equal(socks.length, 1);

  // Drop 1 -> schedules retry 1
  socks[0].onclose();
  assert.equal(timers.length, 1);
  timers.shift()();
  assert.equal(socks.length, 2);

  // Open resets retry counter, so 3 more consecutive drops each retry
  socks[1].onopen();
  for (let i = 0; i < 3; i++) {
    socks.at(-1).onclose();
    assert.equal(timers.length, 1, `retry ${i + 1} should be scheduled`);
    timers.shift()();
  }
  assert.equal(socks.length, 5);

  // 4th consecutive drop without open does NOT schedule another retry (bounded at 3)
  socks.at(-1).onclose();
  assert.equal(timers.length, 0);

  await sink.stop();
});
