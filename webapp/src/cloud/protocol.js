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
    return host.endsWith(".proxy.runpod.net") || host.endsWith(".modal.run") || host.endsWith(".trycloudflare.com") || host.endsWith(".ngrok-free.app");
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

export const GPU_TIERS = {
  "rtx4090-24gb": { id: "rtx4090-24gb", name: "NVIDIA RTX 4090 (24 GB)", vramGb: 24, hourlyUsd: 0.44 },
  "h100-80gb": { id: "h100-80gb", name: "NVIDIA H100 (80 GB)", vramGb: 80, hourlyUsd: 1.99 },
  "loopback-cpu": { id: "loopback-cpu", name: "Local Loopback Test (Free)", vramGb: 0, hourlyUsd: 0 },
};

/** Estimates the session cost in USD for a rented GPU tier and duration in minutes. */
export function estimateGpuCost(tierId, minutes) {
  const tier = GPU_TIERS[tierId];
  if (!tier) return { ok: false, usd: 0, reason: "Unknown GPU tier" };
  const mins = Number(minutes);
  if (!Number.isFinite(mins) || mins <= 0 || mins > 1440) {
    return { ok: false, usd: 0, reason: "Duration must be between 1 and 1440 minutes" };
  }
  const usd = Math.round(tier.hourlyUsd * (mins / 60) * 100) / 100;
  return { ok: true, usd, hourlyUsd: tier.hourlyUsd, tierName: tier.name, reason: "" };
}

/** Builds the exact one-line setup command to run on a rented RunPod / Vast.ai GPU pod. */
export function buildPodBootstrapCommand(engineId = "personalive") {
  const safe = engineId === "editalive" || engineId === "loopback" ? engineId : "personalive";
  return `cd /workspace && git clone https://github.com/xtruck/realX.git && cd /workspace/realX && bash cloud_gpu/setup_h100.sh --engine ${safe} && /workspace/start_h100.sh`;
}

/** Computes the 3-step studio readiness state so the UI guides the user clearly. */
export function evaluateCloudReadiness({ podUrlValid = false, podChecked = false, hasPhoto = false, photoConsent = false, cloudConsent = false } = {}) {
  const stepConnect = Boolean(podUrlValid && podChecked);
  const stepPhoto = Boolean(hasPhoto);
  const stepConsent = Boolean(photoConsent && cloudConsent);
  const readyToStart = stepConnect && stepPhoto && stepConsent;
  let nextHint = "Ready to start live GPU stream.";
  if (!podUrlValid) nextHint = "Step 1: Rent a GPU pod or paste your Pod URL.";
  else if (!podChecked) nextHint = "Step 1: Click Check Pod to verify connection.";
  else if (!stepPhoto) nextHint = "Step 2: Choose a consented reference photo.";
  else if (!stepConsent) nextHint = "Step 3: Tick both consent checkboxes before starting.";
  return { stepConnect, stepPhoto, stepConsent, readyToStart, nextHint };
}

export const CREATIVE_MODES = {
  character: { id: "character", label: "Character Swap", placeholder: "Garder exactement le visage, la coiffure et les expressions" },
  tryon: { id: "tryon", label: "Virtual Try-On", placeholder: "ex. veste en cuir noire, chemise blanche" },
  local: { id: "local", label: "Local Editing", placeholder: "ex. ajouter des lunettes de soleil, cheveux bleus" },
  style: { id: "style", label: "Style Transfer", placeholder: "ex. anime, peinture à l'huile, cyberpunk" },
  background: { id: "background", label: "Background Swap", placeholder: "ex. bureau lumineux moderne, studio cinéma" },
};

/** Builds a bounded (<= 300 chars) live prompt for the selected creative mode. */
export function buildCreativePrompt(mode = "character", userText = "") {
  const clean = String(userText || "").trim();
  const kind = Object.prototype.hasOwnProperty.call(CREATIVE_MODES, mode) ? mode : "character";
  let out = "";
  if (kind === "character") {
    out = clean
      ? `Substitute the person with the reference character, keeping pose, movement and expressions. ${clean}`
      : "Substitute the person with the reference character, keeping pose, movement and expressions.";
  } else if (kind === "tryon") {
    out = clean
      ? `Keep the person's identity, pose and expressions; change outfit to: ${clean}`
      : "Keep the person's identity, pose and expressions; wear the reference outfit.";
  } else if (kind === "local") {
    out = clean || "Keep the scene and person natural with clean lighting.";
  } else if (kind === "style") {
    out = clean
      ? `Render the live scene in style: ${clean}, keeping identity and motion.`
      : "Render the live scene in cinematic style, keeping identity and motion.";
  } else if (kind === "background") {
    out = clean
      ? `Keep the person unchanged; replace the background with: ${clean}`
      : "Keep the person unchanged; replace the background cleanly.";
  }
  return out.slice(0, 300);
}

