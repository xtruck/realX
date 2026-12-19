// Sends the finished studio picture to the local virtual camera (Zoom, Meet, Teams, OBS).
//
// What leaves here is the camera picture with the photo drawn over it, over a local binary WebSocket (/ws/vcam) when
// available or JPEG POST (/api/vcam/frame) fallback, to this same computer only. The page calls `push` only from the
// branch that really drew a photo, so the consent and label checks that gate the drawing gate this output too. When
// pushes stop (consent ended, label missing, photo removed, page stalled) a watchdog sends one black picture so the
// camera driver cannot keep showing the last face. The server then draws the visible "avatar" bar and the watermark.

export const VCAM_FPS = 24;
export const VCAM_WIDTH = 1280;
export const VCAM_HEIGHT = 720;
export const VCAM_ORIENTATIONS = {
  landscape: { width: 1280, height: 720 },
  portrait: { width: 720, height: 1280 },
};

export function computeCoverRect(srcW, srcH, dstW, dstH) {
  if (!(srcW > 0 && srcH > 0 && dstW > 0 && dstH > 0)) return null;
  const srcRatio = srcW / srcH;
  const dstRatio = dstW / dstH;
  if (srcRatio > dstRatio) {
    const sw = Math.max(1, Math.round(srcH * dstRatio));
    return { sx: Math.max(0, Math.round((srcW - sw) / 2)), sy: 0, sw, sh: srcH };
  }
  const sh = Math.max(1, Math.round(srcW / dstRatio));
  return { sx: 0, sy: Math.max(0, Math.round((srcH - sh) / 2)), sw: srcW, sh };
}
export const STALE_MS = 700;      // no picture pushed for this long: blank the output
export const RAW_FRAME_MAGIC = "RXRF";
const WATCHDOG_MS = 300;
const STATUS_POLL_MS = 2000;
const JPEG_QUALITY = 0.85;
const MAX_WS_BUFFERED = 2 * (VCAM_WIDTH * VCAM_HEIGHT * 4 + 16);

function defaultWsFactory() {
  if (typeof location !== "undefined" && (location.protocol === "http:" || location.protocol === "https:") && typeof WebSocket === "function") {
    return (url) => new WebSocket(url);
  }
  return null;
}

export function packRawRgbaFrame(width, height, seq, rgbaBytes, reuseBuf = null) {
  const needed = 12 + rgbaBytes.byteLength;
  const packet = (reuseBuf && reuseBuf.byteLength === needed) ? reuseBuf : new Uint8Array(needed);
  const view = new DataView(packet.buffer, packet.byteOffset, packet.byteLength);
  packet[0] = 0x52; packet[1] = 0x58; packet[2] = 0x52; packet[3] = 0x46; // "RXRF"
  view.setUint16(4, width, true);
  view.setUint16(6, height, true);
  packet[8] = 1; // fmt = 1 (RGBA)
  packet[9] = 0; // flags
  view.setUint32(10, seq >>> 0, true);
  packet.set(rgbaBytes, 12);
  return packet;
}

// What to tell the person for each fixed error code the server can return.
export function explainVcam(code, backend = "pyvirtualcam") {
  if (backend === "mfcam") {
    if (code === "backend_missing") return "Media Foundation virtual camera is only available on Windows 11.";
    if (code === "device_unavailable") return "Could not start the realX Media Foundation camera. Register realx_vcam_mf.dll once as Administrator (regsvr32), then retry.";
  }
  if (code === "backend_missing") return "The virtual camera library is missing: run `pip install pyvirtualcam` once, then restart realx.";
  if (code === "device_unavailable") return "No virtual camera was found: install OBS Studio and start its Virtual Camera once, then try again.";
  return `The virtual camera could not start (${code}).`;
}

export class VcamSink {
  constructor({
    fetchFn = (...args) => fetch(...args),
    wsFactory = defaultWsFactory(),
    makeCanvas = () => document.createElement("canvas"),
    now = () => performance.now(),
    setIntervalFn = (fn, ms) => setInterval(fn, ms),
    clearIntervalFn = (id) => clearInterval(id),
    setTimeoutFn = (fn, ms) => setTimeout(fn, ms),
    clearTimeoutFn = (id) => clearTimeout(id),
    fps = VCAM_FPS,
    maxFails = 5,
    onStop = () => {},
    onStatus = null,
  } = {}) {
    Object.assign(this, { fetchFn, wsFactory, makeCanvas, now, setIntervalFn, clearIntervalFn, setTimeoutFn, clearTimeoutFn, maxFails, onStop, onStatus });
    this.interval = 1000 / fps;
    this.fps = fps;
    this.active = false;
    this.inFlight = false;
    this.lastPush = 0;
    this.sentAt = -Infinity;
    this.blanked = false;
    this.fails = 0;
    this.sent = 0;
    this.seq = 0;
    this.orientation = "landscape";
    this.targetWidth = VCAM_WIDTH;
    this.targetHeight = VCAM_HEIGHT;
    this.canvas = null;
    this.timer = null;
    this.statusTimer = null;
    this._ws = null;
    this._wsReconnects = 0;
    this._wsReconnectTimer = null;
  }

  async _post(path, body) {
    const response = await this.fetchFn(path, {
      method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", body: JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch { /* an empty or broken body is reported by the status below */ }
    return { status: response.status, data };
  }

  _scheduleWsReconnect() {
    if (!this.active || !this.wsFactory || this._wsReconnectTimer !== null || this._wsReconnects >= 3) return;
    this._wsReconnects += 1;
    this._wsReconnectTimer = this.setTimeoutFn(() => {
      this._wsReconnectTimer = null;
      if (this.active && !this._ws) this._openWs();
    }, 1500);
  }

  _openWs() {
    if (!this.wsFactory) return;
    try {
      const proto = typeof location !== "undefined" && location.protocol === "https:" ? "wss:" : "ws:";
      const host = typeof location !== "undefined" && location.host ? location.host : "127.0.0.1:8765";
      const sock = this.wsFactory(`${proto}//${host}/ws/vcam`);
      sock.binaryType = "arraybuffer";
      sock.onopen = () => { if (this._ws === sock) this._wsReconnects = 0; };
      sock.onclose = () => {
        if (this._ws === sock) {
          this._ws = null;
          this._scheduleWsReconnect();
        }
      };
      sock.onerror = () => { if (this._ws === sock) this._ws = null; };
      this._ws = sock;
    } catch {
      this._ws = null;
      this._scheduleWsReconnect();
    }
  }

  async _pollStatus() {
    if (!this.active || !this.onStatus) return;
    try {
      const r = await this.fetchFn("/api/vcam/status", { credentials: "same-origin" });
      if (r && r.ok) {
        const data = await r.json();
        if (this.active && this.onStatus) this.onStatus(data);
      }
    } catch { /* ignore transient poll errors */ }
  }

  // Opens the virtual camera. Resolves { ok, error }: the error is a short fixed code from the server, never a path or a picture.
  async start({ backend, orientation } = {}) {
    const orient = orientation === "portrait" ? "portrait" : "landscape";
    const dims = VCAM_ORIENTATIONS[orient];
    this.orientation = orient;
    this.targetWidth = dims.width;
    this.targetHeight = dims.height;
    const payload = { width: dims.width, height: dims.height, fps: this.fps };
    if (backend === "pyvirtualcam" || backend === "mfcam") payload.backend = backend;
    const { status, data } = await this._post("/api/vcam/start", payload);
    if (status !== 200 || data.state !== "running") {
      this.active = false;
      return { ok: false, error: data.error || (status === 200 ? data.state : `http ${status}`) || "unavailable" };
    }
    this.active = true; this.fails = 0; this.blanked = false; this.lastPush = this.now();
    this._wsReconnects = 0;
    this._openWs();
    this.timer = this.setIntervalFn(() => this._watchdog(), WATCHDOG_MS);
    if (this.onStatus) {
      this.onStatus(data);
      this.statusTimer = this.setIntervalFn(() => this._pollStatus(), STATUS_POLL_MS);
    }
    return { ok: true, error: null };
  }

  async stop() {
    const wasActive = this.active;
    this._halt();
    if (wasActive) { try { await this._post("/api/vcam/stop", {}); } catch { /* the server closes it when the page is gone */ } }
  }

  _halt() {
    this.active = false;
    if (this.timer !== null) { this.clearIntervalFn(this.timer); this.timer = null; }
    if (this.statusTimer !== null) { this.clearIntervalFn(this.statusTimer); this.statusTimer = null; }
    if (this._wsReconnectTimer !== null) { this.clearTimeoutFn(this._wsReconnectTimer); this._wsReconnectTimer = null; }
    if (this._ws) { try { this._ws.close(); } catch { /* ignore */ } this._ws = null; }
  }

  // Called once per drawn frame, only where a photo was drawn. Returns true when a picture was started on its way.
  push(video, overlay) { return this._push([video, overlay]); }   // studio: the camera, then the photo drawn over it

  pushSource(source) { return this._push([source]); }               // cloud: the finished picture from the GPU (video or image element)

  _push(layers) {
    if (!this.active) return false;
    const base = layers[0];
    const vw = base.videoWidth || base.naturalWidth || 0, vh = base.videoHeight || base.naturalHeight || 0;
    if (!vw || !vh) return false;                  // nothing to show yet: this is not a fresh picture, so the watchdog keeps counting
    const t = this.now();
    this.lastPush = t;
    if (this.inFlight || t - this.sentAt < this.interval) return false;
    let w, h;
    const canvas = this.canvas || (this.canvas = this.makeCanvas());
    if (this.orientation === "portrait") {
      w = this.targetWidth;
      h = this.targetHeight;
      canvas.width = w; canvas.height = h;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      const crop = computeCoverRect(vw, vh, w, h);
      for (const layer of layers) {
        if (crop) ctx.drawImage(layer, crop.sx, crop.sy, crop.sw, crop.sh, 0, 0, w, h);
        else ctx.drawImage(layer, 0, 0, w, h);
      }
    } else {
      const scale = Math.min(1, VCAM_WIDTH / vw);
      w = Math.max(16, Math.round(vw * scale));
      h = Math.max(16, Math.round(vh * scale));
      canvas.width = w; canvas.height = h;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      for (const layer of layers) ctx.drawImage(layer, 0, 0, w, h);   // not mirrored: other people see a normal camera
    }
    this.blanked = false;
    return this._send(canvas, t);
  }

  _send(canvas, t) {
    const ws = this._ws;
    if (ws && ws.readyState === 1) {
      if ((ws.bufferedAmount || 0) > MAX_WS_BUFFERED) return false;
      const ctx = canvas.getContext && canvas.getContext("2d", { willReadFrequently: true });
      if (ctx && typeof ctx.getImageData === "function") {
        const img = ctx.getImageData(0, 0, canvas.width, canvas.height);
        this.seq = (this.seq + 1) >>> 0;
        const packet = packRawRgbaFrame(canvas.width, canvas.height, this.seq, img.data, this._wsPacket);
        this._wsPacket = packet;
        ws.send(packet);
        this.sentAt = t;
        this.fails = 0;
        this.sent += 1;
        return true;
      }
    }
    this.inFlight = true; this.sentAt = t;
    canvas.toBlob((blob) => {
      if (!blob) { this.inFlight = false; return; }
      Promise.resolve()
        .then(() => this.fetchFn("/api/vcam/frame", { method: "POST", headers: { "Content-Type": "image/jpeg" }, credentials: "same-origin", body: blob }))
        .then((r) => { if (r.status === 204) { this.fails = 0; this.sent += 1; } else this._fail(r.status); })
        .catch(() => this._fail(0))
        .finally(() => { this.inFlight = false; });
    }, "image/jpeg", JPEG_QUALITY);
    return true;
  }

  _fail() {
    this.fails += 1;
    if (this.fails >= this.maxFails && this.active) { this._halt(); this.onStop("the virtual camera stopped answering"); }
  }

  _watchdog() {
    if (!this.active || this.blanked || this.inFlight) return;
    if (this.now() - this.lastPush < STALE_MS) return;
    const canvas = this.canvas || (this.canvas = this.makeCanvas());
    canvas.width = 320; canvas.height = 180;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#000"; ctx.fillRect(0, 0, 320, 180);
    this.blanked = true;
    this._send(canvas, this.now());
  }
}
