// Pure protocol & validation helpers for the realX Cloud H100 4K Live Studio (zero DOM; unit-tested in Node).

/**
 * Validates and normalises a rented Cloud GPU Pod URL.
 * Requires HTTPS for remote pods (encrypted transport), allowing plain HTTP only for local loopback testing.
 */
export function normalizePodUrl(raw) {
  if (typeof raw !== "string" || !raw.trim()) return { ok: false, url: "", reason: "Enter your Cloud GPU Pod URL" };
  let parsed;
  try {
    parsed = new URL(raw.trim());
  } catch {
    return { ok: false, url: "", reason: "Invalid URL format (example: https://abc123-8765.proxy.runpod.net)" };
  }
  const isLocal = parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost";
  if (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && isLocal)) {
    return { ok: false, url: "", reason: "Remote GPU pods must use HTTPS (plain HTTP is allowed only for 127.0.0.1 / localhost)" };
  }
  if (parsed.username || parsed.password) {
    return { ok: false, url: "", reason: "Do not embed credentials in the URL; use the Bearer Token field" };
  }
  const clean = `${parsed.origin}${parsed.pathname.replace(/\/+$/, "")}`;
  return { ok: true, url: clean, reason: "" };
}

/** Converts a normalised HTTP(S) Pod URL into its matching WS(S) `/ws/stream` endpoint. */
export function podWsUrl(podUrl) {
  const norm = normalizePodUrl(podUrl);
  if (!norm.ok) return "";
  return norm.url.replace(/^http/i, "ws") + "/ws/stream";
}

/** Returns true when the pod URL goes through a TCP-only HTTPS reverse proxy (like RunPod proxy.runpod.net). */
export function isTcpOnlyProxyUrl(podUrl) {
  if (typeof podUrl !== "string") return false;
  try {
    const host = new URL(podUrl).hostname.toLowerCase();
    return host.endsWith(".proxy.runpod.net") || host.endsWith(".trycloudflare.com") || host.endsWith(".ngrok-free.app");
  } catch {
    return false;
  }
}

/**
 * Builds the WebRTC RTCIceServer list from default STUN/TURN entries plus optional user-provided TURN relay credentials.
 */
export function buildIceServers({ turnUrl = "", turnUser = "", turnPass = "", serverDefaults = [] } = {}) {
  const out = [];
  if (Array.isArray(serverDefaults)) {
    for (const s of serverDefaults) {
      if (s && s.urls) out.push(s);
    }
  }
  if (!out.length) out.push({ urls: ["stun:stun.l.google.com:19302"] });
  const t = (turnUrl || "").trim();
  if (t) {
    const entry = { urls: [t] };
    if ((turnUser || "").trim()) entry.username = turnUser.trim();
    if ((turnPass || "").trim()) entry.credential = turnPass.trim();
    out.push(entry);
  }
  return out;
}

/**
 * Fail-closed check before sending any reference photo or webcam frame to a rented GPU pod.
 * Requires a valid 64-char SHA-256 photo hash, photo ownership/consent attestation, AND explicit cloud opt-in.
 */
export function validateCloudConsent(photoSha256, attestedPhoto, attestedCloud) {
  if (typeof photoSha256 !== "string" || !/^[0-9a-f]{64}$/.test(photoSha256)) {
    return { ok: false, reason: "Choose a reference photo first" };
  }
  if (attestedPhoto !== true) {
    return { ok: false, reason: "Confirm you own and consent to using this photo" };
  }
  if (attestedCloud !== true) {
    return { ok: false, reason: "Confirm the Cloud GPU encrypted streaming opt-in" };
  }
  return { ok: true, reason: "" };
}

/**
 * Selects the best streaming transport for the connected H100 pod:
 *  - RunPod/Cloudflare/ngrok HTTPS proxies do not pass raw UDP, so `auto` picks encrypted WSS binary stream (`/ws/stream`).
 *  - Direct public IP / TURN pods use WebRTC (`webrtc`) when `aiortc` is ready, falling back to `wss` or `http-frames`.
 */
export function resolveStreamMode(health, podUrl = "", preferred = "auto") {
  const wsReady = Boolean(health && health.ws_ready === true);
  const rtcReady = Boolean(health && health.webrtc_ready === true);
  if (preferred === "wss") return wsReady ? "wss" : "http-frames";
  if (preferred === "webrtc") return rtcReady ? "webrtc" : (wsReady ? "wss" : "http-frames");
  if (preferred === "http") return "http-frames";
  if (isTcpOnlyProxyUrl(podUrl) && wsReady) return "wss";
  if (rtcReady) return "webrtc";
  if (wsReady) return "wss";
  return "http-frames";
}
