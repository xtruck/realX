// Sends the finished studio picture to the local virtual camera (Zoom, Meet, Teams, OBS).
//
// What leaves here is the camera picture with the photo drawn over it, as JPEG, to this same computer only
// (same-origin POST, the access cookie). The page calls `push` only from the branch that really drew a photo, so the
// consent and label checks that gate the drawing gate this output too. When pushes stop (consent ended, label missing,
// photo removed, page stalled) a watchdog sends one black picture so the camera driver cannot keep showing the last face.
// The server then draws the visible "avatar" bar and the watermark on whatever it forwards.

export const VCAM_FPS = 24;
export const VCAM_WIDTH = 1280;
export const VCAM_HEIGHT = 720;
export const STALE_MS = 700;      // no picture pushed for this long: blank the output
const WATCHDOG_MS = 300;
const JPEG_QUALITY = 0.85;

// What to tell the person for each fixed error code the server can return.
export function explainVcam(code) {
  if (code === "backend_missing") return "The virtual camera library is missing: run `pip install pyvirtualcam` once, then restart realx.";
  if (code === "device_unavailable") return "No virtual camera was found: install OBS Studio and start its Virtual Camera once, then try again.";
  return `The virtual camera could not start (${code}).`;
}

export class VcamSink {
  constructor({
    fetchFn = (...args) => fetch(...args),
    makeCanvas = () => document.createElement("canvas"),
    now = () => performance.now(),
    setIntervalFn = (fn, ms) => setInterval(fn, ms),
    clearIntervalFn = (id) => clearInterval(id),
    fps = VCAM_FPS,
    maxFails = 5,
    onStop = () => {},
  } = {}) {
    Object.assign(this, { fetchFn, makeCanvas, now, setIntervalFn, clearIntervalFn, maxFails, onStop });
    this.interval = 1000 / fps;
    this.fps = fps;
    this.active = false;
    this.inFlight = false;
    this.lastPush = 0;
    this.sentAt = -Infinity;
    this.blanked = false;
    this.fails = 0;
    this.sent = 0;
    this.canvas = null;
    this.timer = null;
  }

  async _post(path, body) {
    const response = await this.fetchFn(path, {
      method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", body: JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch { /* an empty or broken body is reported by the status below */ }
    return { status: response.status, data };
  }

  // Opens the virtual camera. Resolves { ok, error }: the error is a short fixed code from the server, never a path or a picture.
  async start({ backend } = {}) {
    const payload = { width: VCAM_WIDTH, height: VCAM_HEIGHT, fps: this.fps };
    if (backend === "pyvirtualcam" || backend === "mfcam") payload.backend = backend;
    const { status, data } = await this._post("/api/vcam/start", payload);
    if (status !== 200 || data.state !== "running") {
      this.active = false;
      return { ok: false, error: data.error || (status === 200 ? data.state : `http ${status}`) || "unavailable" };
    }
    this.active = true; this.fails = 0; this.blanked = false; this.lastPush = this.now();
    this.timer = this.setIntervalFn(() => this._watchdog(), WATCHDOG_MS);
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
    const scale = Math.min(1, VCAM_WIDTH / vw);
    const w = Math.max(16, Math.round(vw * scale)), h = Math.max(16, Math.round(vh * scale));
    const canvas = this.canvas || (this.canvas = this.makeCanvas());
    canvas.width = w; canvas.height = h;
    const ctx = canvas.getContext("2d");
    for (const layer of layers) ctx.drawImage(layer, 0, 0, w, h);   // not mirrored: other people see a normal camera
    this.blanked = false;
    return this._send(canvas, t);
  }

  _send(canvas, t) {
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
