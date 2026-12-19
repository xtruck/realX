import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { VCAM_ORIENTATIONS, VcamSink, computeCoverRect } from "../src/facemesh/vcam.js";
import { buildViduStreamUrl, createViduRealtimeClient } from "../src/app/vidu_realtime.js";

test("computeCoverRect center-crops landscape video cleanly into 9:16 portrait", () => {
  const crop = computeCoverRect(1280, 720, 720, 1280);
  assert.deepEqual(crop, { sx: 438, sy: 0, sw: 405, sh: 720 });
  assert.equal(computeCoverRect(0, 720, 720, 1280), null);
});

test("VcamSink supports 9:16 portrait orientation and defaults to 1280x720", async () => {
  const payloads = [];
  const sink = new VcamSink({
    fetchFn: async (_p, init) => {
      payloads.push(JSON.parse(init.body));
      return { status: 200, json: async () => ({ state: "running" }) };
    },
    wsFactory: null,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });
  await sink.start({ backend: "mfcam", orientation: "portrait" });
  assert.deepEqual(payloads[0], { width: VCAM_ORIENTATIONS.portrait.width, height: VCAM_ORIENTATIONS.portrait.height, fps: 24, backend: "mfcam" });
});

test("createViduRealtimeClient handles CONN_INIT, live EDITING updates (max 2 images), and HANGUP", async () => {
  const sent = [];
  const fakeWs = {
    readyState: 0,
    listeners: {},
    addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); },
    emit(ev, data) { for (const fn of this.listeners[ev] || []) fn(data); },
    send(raw) {
      const msg = JSON.parse(raw);
      sent.push(msg);
      if (msg.type === "CONN_INIT") {
        queueMicrotask(() => this.emit("message", { data: JSON.stringify({ type: "CONN_INIT_ACK", payload: { conn_init_ack: { success: true } } }) }));
      } else if (msg.type === "EDITING") {
        queueMicrotask(() => this.emit("message", { data: JSON.stringify({ type: "EDITING_RESULT", seq_id: msg.seq_id, payload: { msg: { success: true } } }) }));
      }
    },
    close() { this.readyState = 3; },
  };

  const url = buildViduStreamUrl("live_1", 1, "sec_1");
  assert.match(url, /^wss:\/\/api\.vidu\.com\/live\/s_editing\/realtime\/live_1\/stream\?/);

  const client = createViduRealtimeClient({
    liveId: "live_1",
    clientSecret: "sec_1",
    wsFactory: () => {
      queueMicrotask(() => { fakeWs.readyState = 1; fakeWs.emit("open", {}); });
      return fakeWs;
    },
  });

  await client.connect();
  assert.equal(client.isConnected(), true);
  assert.equal(sent[0].type, "CONN_INIT");

  await client.updateEditing({ prompt: "cyberpunk", images: ["a", "b", "c"] });
  assert.equal(sent[1].type, "EDITING");
  assert.equal(sent[1].payload.editing.images.length, 2, "capped to 2 reference images");

  client.disconnect();
  assert.equal(sent.at(-1).type, "HANGUP");
  assert.equal(client.isConnected(), false);
});

test("createViduRealtimeClient retries reconnect after failed attempt and rejects pending EDITING on drop", async () => {
  let attempt = 0;
  const states = [];
  let activeSock = null;
  const client = createViduRealtimeClient({
    liveId: "live_2",
    clientSecret: "sec_2",
    onStateChange: (s) => states.push(s),
    onError: () => {},
    wsFactory: () => {
      attempt += 1;
      const sock = {
        readyState: 0,
        listeners: {},
        addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); },
        emit(ev, data) { for (const fn of this.listeners[ev] || []) fn(data); },
        send(raw) {
          const msg = JSON.parse(raw);
          if (msg.type === "CONN_INIT") {
            queueMicrotask(() => this.emit("message", { data: JSON.stringify({ type: "CONN_INIT_ACK", payload: { conn_init_ack: { success: true } } }) }));
          }
        },
        close() { this.readyState = 3; },
      };
      activeSock = sock;
      if (attempt === 2) {
        queueMicrotask(() => sock.emit("close", {}));
      } else {
        queueMicrotask(() => { sock.readyState = 1; sock.emit("open", {}); });
      }
      return sock;
    },
  });

  await client.connect();
  const editPromise = client.updateEditing({ prompt: "neon" });
  activeSock.emit("close", {});
  await assert.rejects(editPromise, /vidu_connection_lost/);
  await new Promise((r) => setTimeout(r, 2300));
  assert.ok(attempt >= 3, `expected >= 3 attempts across failed reconnect, got ${attempt}`);
  assert.equal(client.isConnected(), true);
  client.disconnect();
});

test("app.html enforces strict CSP (zero inline scripts or onclick) and defaults virtual camera to mfcam", () => {
  const html = readFileSync(new URL("../src/app/app.html", import.meta.url), "utf8");
  assert.ok(!/onclick=/i.test(html), "no inline onclick handlers");
  assert.ok(!/<script>\s*\S/i.test(html), "no inline script blocks");
  assert.ok(html.includes("/app.bundle.js"));
  assert.ok(html.includes('value="mfcam" selected'), "Media Foundation native camera is the default");
  assert.ok(html.includes('id="authView"') && html.includes('id="studioView"') && html.includes('id="billingModal"'));
});
