// Unit tests for the realX Cloud NVIDIA H100 4K Studio protocol, RunPod WSS routing, fail-closed consent checks, and strict-CSP HTML.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  buildIceServers,
  buildPodBootstrapCommand,
  estimateGpuCost,
  evaluateCloudReadiness,
  isTcpOnlyProxyUrl,
  normalizePodUrl,
  podWsUrl,
  resolveStreamMode,
  validateCloudConsent,
} from "../src/cloud/protocol.js";

test("normalizePodUrl accepts HTTPS remote pods and HTTP localhost, rejects insecure remote HTTP or embedded creds", () => {
  assert.deepEqual(normalizePodUrl("https://abc123-8765.proxy.runpod.net/"), {
    ok: true, url: "https://abc123-8765.proxy.runpod.net", reason: "",
  });
  assert.deepEqual(normalizePodUrl("http://127.0.0.1:8766/"), {
    ok: true, url: "http://127.0.0.1:8766", reason: "",
  });
  assert.equal(normalizePodUrl("http://198.51.100.10:8765").ok, false, "remote plain HTTP is refused");
  assert.equal(normalizePodUrl("https://user:pass@pod.example.com").ok, false, "embedded URL credentials refused");
  assert.equal(normalizePodUrl("").ok, false);
  assert.equal(normalizePodUrl("not a url").ok, false);
});

test("podWsUrl and isTcpOnlyProxyUrl map RunPod HTTPS proxies cleanly to encrypted WSS /ws/stream", () => {
  assert.equal(podWsUrl("https://abc123-8765.proxy.runpod.net/"), "wss://abc123-8765.proxy.runpod.net/ws/stream");
  assert.equal(podWsUrl("http://127.0.0.1:8766"), "ws://127.0.0.1:8766/ws/stream");
  assert.equal(podWsUrl("http://198.51.100.10:8765"), "");
  assert.equal(isTcpOnlyProxyUrl("https://abc123-8765.proxy.runpod.net"), true);
  assert.equal(isTcpOnlyProxyUrl("http://127.0.0.1:8766"), false);
});

test("buildIceServers always provides STUN and cleanly appends optional TURN credentials", () => {
  const base = buildIceServers();
  assert.ok(base.length >= 1 && base[0].urls[0].startsWith("stun:"));
  const withTurn = buildIceServers({
    turnUrl: "turn:turn.cloudflare.com:3478?transport=tcp",
    turnUser: "u1",
    turnPass: "p1",
  });
  assert.equal(withTurn.length, 2);
  assert.deepEqual(withTurn[1], {
    urls: ["turn:turn.cloudflare.com:3478?transport=tcp"],
    username: "u1",
    credential: "p1",
  });
});

test("validateCloudConsent fails closed until SHA-256 photo hash, photo consent, and cloud opt-in are all present", () => {
  const sha = "a".repeat(64);
  assert.equal(validateCloudConsent("", true, true).ok, false);
  assert.equal(validateCloudConsent("short", true, true).ok, false);
  assert.equal(validateCloudConsent(sha, false, true).ok, false);
  assert.equal(validateCloudConsent(sha, true, false).ok, false);
  assert.equal(validateCloudConsent(sha, true, true).ok, true);
});

test("resolveStreamMode auto-picks WSS on RunPod HTTPS proxies, WebRTC on direct pods, and HTTP fallback otherwise", () => {
  assert.equal(resolveStreamMode({ webrtc_ready: true, ws_ready: true }, "https://abc-8765.proxy.runpod.net", "auto"), "wss");
  assert.equal(resolveStreamMode({ webrtc_ready: true, ws_ready: true }, "https://gpu.example.com:8765", "auto"), "webrtc");
  assert.equal(resolveStreamMode({ webrtc_ready: false, ws_ready: true }), "wss");
  assert.equal(resolveStreamMode({ webrtc_ready: true }), "webrtc");
  assert.equal(resolveStreamMode({ webrtc_ready: false }), "http-frames");
  assert.equal(resolveStreamMode(null), "http-frames");
});

test("cloud.html has strict CSP compliance (zero inline scripts or onclick handlers) and supports H100 4K + WSS", () => {
  const html = readFileSync(new URL("../src/cloud/cloud.html", import.meta.url), "utf8");
  assert.ok(!/onclick=/i.test(html), "no inline onclick handlers");
  assert.ok(!/<script>\s*\S/i.test(html), "no inline script blocks");
  assert.ok(html.includes("/cloud.bundle.js"));
  assert.ok(html.includes('id="transportSelect"') && html.includes('value="wss"'));
  assert.ok(html.includes('value="editalive"') && html.includes('value="personalive"') && html.includes('value="4k"'));
  assert.ok(html.includes('value="personalive" selected'), "Apache-2.0 PersonaLive is the default engine");
  assert.ok(html.includes('value="720p" selected'), "720p is the default resolution for smooth T4/4090 streaming");
  assert.ok(html.includes('id="rentTier"') && html.includes('id="rentBtn"') && html.includes('id="terminatePodBtn"'));
});

test("estimateGpuCost, buildPodBootstrapCommand, and evaluateCloudReadiness work accurately", () => {
  const q = estimateGpuCost("rtx4090-24gb", 15);
  assert.equal(q.ok, true);
  assert.equal(q.usd, 0.11);
  assert.equal(estimateGpuCost("unknown", 60).ok, false);
  assert.equal(estimateGpuCost("h100-80gb", 0).ok, false);

  assert.ok(buildPodBootstrapCommand("personalive").includes("--engine personalive"));
  assert.ok(buildPodBootstrapCommand("invalid").includes("--engine personalive"));

  const r0 = evaluateCloudReadiness({ podUrlValid: false, podChecked: false, hasPhoto: false, photoConsent: false, cloudConsent: false });
  assert.equal(r0.readyToStart, false);
  const r1 = evaluateCloudReadiness({ podUrlValid: true, podChecked: true, hasPhoto: true, photoConsent: true, cloudConsent: true });
  assert.equal(r1.readyToStart, true);
  assert.equal(r1.stepConnect && r1.stepPhoto && r1.stepConsent, true);
});
