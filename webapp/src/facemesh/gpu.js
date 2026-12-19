// The rented-GPU engine of the studio page: the same pod protocol as the /cloud page (config, reference photo with its consent
// hash, WSS frame stream), but driven by the studio's own gates. The page calls tick() only from the branch where consent and
// the label have passed, and it shows or hides the output itself, so nothing here can send or show a picture on its own.
import { normalizePodUrl, podWsUrl } from "../cloud/protocol.js";
import { createFrameFreezeMonitor } from "../cloud/stabilizer.js";

export const FRESH_MS = 1500;      // a GPU picture older than this is not shown: the local render takes over (Auto)
const SEND_EVERY_MS = 40;          // at most 25 camera frames a second leave for the pod
const MAX_IN_FLIGHT = 2;           // allow pipelining 2 frames so internet RTT does not halve FPS
const MAX_WIDTH = 832;
const MAX_BUFFERED = 512 * 1024;

/** True when the engine choice means the GPU picture should be shown while it is fresh. */
export function gpuWanted(mode) { return mode === "gpu" || mode === "auto"; }

/** What the page shows: the GPU picture while it is fresh, else the local render. Pure, so it is unit-tested. */
export function pickSource(mode, gpuFresh) {
  if (mode === "gpu" || mode === "auto") return gpuFresh ? "gpu" : "local";
  return "local";
}

export class GpuEngine {
  constructor(img, { onChange = () => {} } = {}) {
    this.img = img;
    this.onChange = onChange;
    this.state = "off";            // off | connecting | live | lost
    this.detail = "";
    this.fps = 0;
    this.frozen = false;
    this._ws = null; this._podUrl = ""; this._token = "";
    this._authed = false; this._inFlight = 0; this._lastSend = 0; this._lastAt = 0; this._prevUrl = "";
    this._frames = 0; this._fpsAt = 0;
    this._freezeMonitor = null;
    this._scratch = document.createElement("canvas");
  }

  fresh(now) { return this.state === "live" && !this.frozen && now - this._lastAt < FRESH_MS; }

  _set(state, detail = "") { this.state = state; this.detail = detail; this.onChange(state, detail); }

  async _fetch(path, options = {}) {
    const headers = new Headers(options.headers || {});
    headers.set("Authorization", `Bearer ${this._token}`);
    const resp = await fetch(`${this._podUrl}${path}`, { ...options, headers });
    if (!resp.ok) {
      let detail = `${resp.status} ${resp.statusText}`;
      try { const body = await resp.json(); if (body && body.detail) detail = body.detail; } catch { /* plain error */ }
      throw new Error(detail);
    }
    return resp;
  }

  /** Connects: pod check, engine config, the photo with its consent hash, then the frame socket. Throws with a readable reason. */
  async start({ podUrl, token, file, sha, engine = "personalive", resolution = "1080p", prompt = "" }) {
    await this.stop();
    const norm = normalizePodUrl(podUrl);
    if (!norm.ok) throw new Error(norm.reason);
    if (!token || !token.trim()) throw new Error("Paste the pod access token printed by start_h100.sh");
    if (!/^[0-9a-f]{64}$/.test(sha || "")) throw new Error("no consent hash for this photo");
    this._podUrl = norm.url; this._token = token.trim();
    this._set("connecting", "checking the pod");
    try {
      await this._fetch("/api/health");
      this._set("connecting", "configuring the engine");
      await this._fetch("/api/config", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ engine, resolution, upscaler: "auto", prompt }),
      });
      this._set("connecting", "sending the photo (kept in the pod's memory only)");
      const fd = new FormData();
      fd.append("file", file); fd.append("prompt", prompt); fd.append("consent_sha256", sha);
      await this._fetch("/api/reference", { method: "POST", body: fd });
      await this._openSocket();
    } catch (err) {
      await this.stop();
      throw err;
    }
  }

  _openSocket() {
    const wsUrl = podWsUrl(this._podUrl);
    if (!wsUrl) return Promise.reject(new Error("Invalid pod WebSocket address"));
    if (this._freezeMonitor) { this._freezeMonitor.stop(); this._freezeMonitor = null; }
    this.frozen = false;
    this._freezeMonitor = createFrameFreezeMonitor({
      freezeThresholdMs: 1200,
      onFreezeChange: (f) => {
        this.frozen = f;
        if (this.state === "live") this._set("live", f ? "stream stalled (auto fallback)" : "stream open");
      },
    });
    return new Promise((resolve, reject) => {
      const sock = new WebSocket(wsUrl);
      sock.binaryType = "blob";
      this._ws = sock;
      sock.onopen = () => sock.send(JSON.stringify({ type: "auth", token: this._token }));
      sock.onmessage = (ev) => {
        if (typeof ev.data === "string") {
          try {
            if (JSON.parse(ev.data).type === "ready") { this._authed = true; this._lastAt = 0; this._set("live", "stream open"); resolve(); }
          } catch { /* ignore a malformed control frame */ }
          return;
        }
        if (ev.data instanceof Blob) {
          this._inFlight = Math.max(0, this._inFlight - 1);
          if (this._freezeMonitor) this._freezeMonitor.recordFrame();
          const url = URL.createObjectURL(ev.data);
          this.img.src = url;
          if (this._prevUrl) URL.revokeObjectURL(this._prevUrl);
          this._prevUrl = url;
          const now = performance.now();
          this._lastAt = now;
          this._frames++;
          if (now - this._fpsAt > 1000) { this.fps = this._frames * 1000 / (now - this._fpsAt); this._frames = 0; this._fpsAt = now; }
        }
      };
      sock.onerror = () => { if (!this._authed) reject(new Error("WebSocket connection to the pod failed")); };
      sock.onclose = (ev) => {
        const was = this._authed;
        this._authed = false;
        if (!was) reject(new Error(ev.reason || `WebSocket closed (${ev.code})`));
        else if (this.state === "live") this._set("lost", `stream closed (${ev.code})`);
      };
    });
  }

  /** Sends the camera frame when one is due. The page calls this only from the branch where consent and the label passed. */
  tick(video, now) {
    const sock = this._ws;
    if (!this._authed || !sock || sock.readyState !== WebSocket.OPEN) return;
    if (this._inFlight >= MAX_IN_FLIGHT && now - this._lastSend < 2000) return;       // pipeline up to 2 frames; reset after 2 s stall
    if (now - this._lastSend >= 2000) this._inFlight = 0;
    if (now - this._lastSend < SEND_EVERY_MS || sock.bufferedAmount > MAX_BUFFERED) return;
    if (!(video.readyState >= 2 && video.videoWidth > 0)) return;
    const c = this._scratch;
    c.width = Math.min(MAX_WIDTH, video.videoWidth);
    c.height = Math.round(c.width * (video.videoHeight / video.videoWidth));
    const ctx = c.getContext("2d");
    if (!ctx) return;
    ctx.drawImage(video, 0, 0, c.width, c.height);
    this._inFlight += 1; this._lastSend = now;
    c.toBlob((blob) => {
      if (blob && this._ws === sock && sock.readyState === WebSocket.OPEN) sock.send(blob);
      else this._inFlight = Math.max(0, this._inFlight - 1);
    }, "image/jpeg", 0.8);
  }

  /** Hot-swaps the consented reference photo on a live pod without interrupting the stream. */
  async switchReference({ file, sha, prompt = "" }) {
    if (!/^[0-9a-f]{64}$/.test(sha || "")) throw new Error("no consent hash for this photo");
    if (!this._podUrl || !this._token) throw new Error("GPU engine is not connected");
    if (this._ws && this._authed && this._ws.readyState === WebSocket.OPEN) {
      const dataUri = await new Promise((resolve, reject) => {
        const r = new FileReader();
        r.onload = () => resolve(String(r.result));
        r.onerror = () => reject(new Error("Could not read reference image"));
        r.readAsDataURL(file);
      });
      this._ws.send(JSON.stringify({ type: "switch_reference", image_data_uri: dataUri, consent_sha256: sha, prompt }));
      return;
    }
    const fd = new FormData();
    fd.append("file", file); fd.append("prompt", prompt); fd.append("consent_sha256", sha);
    await this._fetch("/api/reference", { method: "POST", body: fd });
  }

  /** Ends the stream, asks the pod to wipe the photo, and forgets the address and token. */
  async stop() {
    if (this._freezeMonitor) { this._freezeMonitor.stop(); this._freezeMonitor = null; }
    this.frozen = false;
    const ws = this._ws, podUrl = this._podUrl, token = this._token;
    this._ws = null; this._authed = false; this._inFlight = 0; this._lastAt = 0;
    if (ws) { try { ws.close(1000, "User stopped"); } catch { /* already closed */ } }
    if (podUrl && token) {
      try { await fetch(`${podUrl}/api/session/clear`, { method: "POST", headers: { Authorization: `Bearer ${token}` } }); } catch { /* best-effort wipe */ }
    }
    this._podUrl = ""; this._token = "";
    if (this._prevUrl) { URL.revokeObjectURL(this._prevUrl); this._prevUrl = ""; }
    this.img.removeAttribute("src");
    if (this.state !== "off") this._set("off", "");
  }
}
