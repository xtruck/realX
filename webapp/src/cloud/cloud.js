// realX Cloud NVIDIA H100 4K Live Studio controller (strict-CSP compliant; bundled into /cloud.bundle.js).
import { openCameraStream } from "../camera.js";
import { ConsentClient, sha256Hex } from "../facemesh/consent.js";
import { labelProblem, readLabel } from "../facemesh/guard.js";
import { VcamSink, explainVcam } from "../facemesh/vcam.js";
import { buildCreativePrompt, buildIceServers, buildPodBootstrapCommand, CREATIVE_MODES, estimateGpuCost, evaluateCloudReadiness, normalizePodUrl, podWsUrl, resolveStreamMode, validateCloudConsent } from "./protocol.js";
import { createCloudStabilizer, createFrameFreezeMonitor } from "./stabilizer.js";

const $ = (id) => document.getElementById(id);

const localVideo = $("localCam");
const remoteVideo = $("remoteVideo");
const fallbackImg = $("fallbackImg");
const stabilizedCanvas = $("stabilizedOut");
const badge = $("badge");

let localStream = null;
let pc = null;
let ws = null;
let activePodUrl = "";
let activeToken = "";
let selectedFile = null;
let selectedSha = "";
let consent = new ConsentClient();
let healthTimer = null;
let guardTimer = null;
let httpLoopActive = false;
let httpPrevUrl = "";
let thumbBlobUrl = "";
let stoppingStream = false;
let wsLoopActive = false;
let lastHealth = null;
let streamActive = false;
let vcamPump = null;
let podChecked = false;
let activePodId = "";
let activeViduTaskId = "";
let viduPollTimer = null;
let stabilizeEnabled = false;
let stabilizer = null;
let stabilizeRaf = null;
let freezeMonitor = null;
let detachVideoFreeze = null;
// Virtual camera for Zoom/Meet/Teams/WhatsApp/OBS: off until the user starts it. Only the finished GPU picture goes in,
// and only while the stream is live and the label guard passes (the same gates that decide what is visible on screen).
const vcam = new VcamSink({
  onStop: (why) => { endVcamPump(); syncVcamButton(); setStatus(`Virtual camera off: ${why}.`, "err"); },
  onStatus: (s) => renderVcamState(s),
});

const probe = (window.__cloud = {
  state: "idle",
  connected: false,
  mode: "none",
  engine: "personalive",
  resolution: "720p",
  upscaler: "-",
  gpu: "-",
  fps: 0,
  inferMs: 0,
  rttMs: 0,
  label: "",
  error: "",
});

function setStatus(msg, kind = "") {
  const el = $("status");
  if (!el) return;
  el.textContent = msg;
  el.dataset.kind = kind;
}

function showToast(msg) {
  const el = $("toast");
  if (!el) return;
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(window._cloudToast);
  window._cloudToast = setTimeout(() => { el.hidden = true; }, 3500);
}

async function podFetch(path, options = {}) {
  const res = normalizePodUrl($("podUrl").value);
  if (!res.ok) throw new Error(res.reason);
  const tok = ($("podToken").value || "").trim();
  if (!tok) throw new Error("Paste the Pod Access Token printed by start_h100.sh");
  const headers = new Headers(options.headers || {});
  headers.set("Authorization", `Bearer ${tok}`);
  const resp = await fetch(`${res.url}${path}`, { ...options, headers });
  if (!resp.ok) {
    let detail = `${resp.status} ${resp.statusText}`;
    try {
      const body = await resp.json();
      if (body && body.detail) detail = body.detail;
    } catch { /* plain error */ }
    throw new Error(detail);
  }
  return resp;
}

// The element showing the live GPU picture, or null when nothing may leave the page.
function outputElement() {
  if (!streamActive || probe.label) return null;
  if (stabilizeEnabled && stabilizedCanvas && !stabilizedCanvas.hidden && stabilizedCanvas.width > 0) return stabilizedCanvas;
  if (!remoteVideo.hidden && remoteVideo.srcObject) return remoteVideo;
  if (!fallbackImg.hidden && fallbackImg.src) return fallbackImg;
  return null;
}

function renderVcamState(s) {
  const el = $("vcamState");
  if (!el) return;
  if (!vcam.active || !s || s.state !== "running") { el.hidden = true; el.textContent = ""; return; }
  el.hidden = false;
  const n = Number(s.sent || 0);
  if (s.app_connected === true) el.textContent = `● App connectée (${n})`;
  else if (s.app_connected === false) el.textContent = "● En attente d'une app";
  else el.textContent = `● Actif (${n})`;
}

function syncVcamButton() {
  const on = vcam.active;
  $("vcamBtn").setAttribute("aria-pressed", String(on));
  $("vcamBtn").textContent = on ? "🎥 Caméra virtuelle : ACTIVE" : "🎥 Caméra virtuelle (Zoom/Meet)";
  if (!on) renderVcamState(null);
}

function endVcamPump() {
  if (vcamPump) clearInterval(vcamPump);
  vcamPump = null;
}

async function toggleVcam() {
  if (vcam.active) {
    endVcamPump();
    await vcam.stop();
    syncVcamButton();
    setStatus("Caméra virtuelle arrêtée.");
    return;
  }
  const backend = ($("vcamBackend") && $("vcamBackend").value) || "pyvirtualcam";
  $("vcamBtn").disabled = true;
  const r = await vcam.start({ backend }).catch(() => ({ ok: false, error: "unreachable" }));
  $("vcamBtn").disabled = false;
  syncVcamButton();
  if (!r.ok) { setStatus(explainVcam(r.error, backend), "err"); return; }
  vcamPump = setInterval(() => {
    const el = outputElement();
    if (el) vcam.pushSource(el);
  }, 1000 / 24);
  const pickName = backend === "mfcam" ? "realX (Media Foundation)" : "OBS Virtual Camera";
  setStatus(`Caméra virtuelle active : sélectionnez "${pickName}" dans Zoom, Meet, Teams ou WhatsApp. L'image GPU est envoyée uniquement pendant le direct.`, "ok");
}

function renderHealth(h) {
  lastHealth = h;
  probe.gpu = h.gpu ? `${h.gpu.name} (${h.gpu.vram_used_gb}/${h.gpu.vram_total_gb} GB)` : "-";
  probe.fps = h.fps || 0;
  probe.inferMs = h.infer_ms || 0;
  probe.engine = h.engine || probe.engine;
  probe.resolution = h.resolution || probe.resolution;
  probe.upscaler = h.upscaler_backend || "-";
  $("hudGpu").textContent = h.gpu ? h.gpu.name : "-";
  $("hudVram").textContent = h.gpu && h.gpu.vram_total_gb ? `${h.gpu.vram_used_gb} / ${h.gpu.vram_total_gb} GB` : "CPU / Test";
  $("hudFps").textContent = h.fps ? `${h.fps.toFixed(1)}` : "-";
  $("hudLatency").textContent = h.infer_ms ? `${h.infer_ms.toFixed(0)} ms` : "-";
  const upTag = h.upscaler_backend === "realesrgan_x4_fp16" ? "Neural 4K" : (h.upscaler_backend || "");
  $("hudRes").textContent = `${(h.resolution || "-").toUpperCase()}${upTag ? ` (${upTag})` : ""}`;
  $("hudEngine").textContent = `${h.engine || "-"} (${h.engine_loaded ? "ready" : "standby"})`;
}

async function checkPod() {
  setStatus("Vérification du Pod Cloud GPU...");
  try {
    const t0 = performance.now();
    const resp = await podFetch("/api/health");
    const rtt = Math.round(performance.now() - t0);
    const h = await resp.json();
    probe.rttMs = rtt;
    $("hudRtt").textContent = `${rtt} ms`;
    renderHealth(h);
    podChecked = true;
    refreshReadiness();
    const transport = h.ws_ready ? "WSS 4K + WebRTC" : (h.webrtc_ready ? "WebRTC" : "HTTP fallback");
    setStatus(`Connecté à ${h.gpu.name} — ${h.engine_detail} | Upscaler : ${h.upscaler_backend || "lanczos"} (latence ${rtt} ms, ${transport}).`, "ok");
    showToast(`Pod en ligne : ${h.gpu.name}`);
    return h;
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    probe.error = msg;
    setStatus(`Impossible de joindre le Pod Cloud GPU : ${msg}`, "err");
    return null;
  }
}

async function ensureCamera() {
  if (localStream && localStream.getVideoTracks().some((t) => t.readyState === "live")) return localStream;
  localStream = await openCameraStream({ width: 1280, height: 720, frameRate: 30 });
  localVideo.srcObject = localStream;
  await localVideo.play();
  return localStream;
}

function checkLabelGuard() {
  if (!streamActive) { probe.label = ""; return; }
  const view = { width: document.documentElement.clientWidth, height: document.documentElement.clientHeight };
  const prob = labelProblem(readLabel(document, window, badge), view);
  probe.label = prob;
  remoteVideo.style.visibility = prob ? "hidden" : "visible";
  fallbackImg.style.visibility = prob ? "hidden" : "visible";
  if (prob) setStatus(`Output paused: ${prob}`, "err");
}

function startTimers() {
  stopTimers();
  guardTimer = setInterval(checkLabelGuard, 250);
  let healthFails = 0;
  healthTimer = setInterval(async () => {
    if (!streamActive) return;
    try {
      await consent.check();
      const v = consent.valid();
      if (!v.ok) {
        await stopStream(`Local consent ended: ${v.reason}`);
        return;
      }
      const t0 = performance.now();
      const resp = await podFetch("/api/health");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      healthFails = 0;
      probe.rttMs = Math.round(performance.now() - t0);
      $("hudRtt").textContent = `${probe.rttMs} ms`;
      renderHealth(await resp.json());
    } catch {
      healthFails += 1;
      if (healthFails >= 3 && streamActive) {
        setStatus("Pod H100 injoignable (3 échecs /api/health) — vérifiez la connexion.", "err");
      }
    }
  }, 2000);
}

function stopTimers() {
  if (guardTimer) clearInterval(guardTimer);
  if (healthTimer) clearInterval(healthTimer);
  guardTimer = null;
  healthTimer = null;
}

async function startWssBinaryStream() {
  const wsUrl = podWsUrl(activePodUrl);
  if (!wsUrl) throw new Error("Invalid Pod WebSocket URL");
  wsLoopActive = true;
  remoteVideo.hidden = true;
  fallbackImg.hidden = false;
  probe.mode = "wss";
  probe.state = "connecting";

  await new Promise((resolve, reject) => {
    const sock = new WebSocket(wsUrl);
    ws = sock;
    sock.binaryType = "blob";
    let prevUrl = "";
    let authed = false;
    let inFlight = 0;
    let lastSendAt = 0;
    let rafScheduled = false;
    const MAX_IN_FLIGHT = 2;
    const scratch = document.createElement("canvas");
    const sctx = scratch.getContext("2d");

    const scheduleNextFrame = () => {
      if (rafScheduled || !wsLoopActive || !streamActive) return;
      rafScheduled = true;
      requestAnimationFrame(() => {
        rafScheduled = false;
        sendNextFrame();
      });
    };

    const sendNextFrame = () => {
      if (!wsLoopActive || !streamActive || !authed || sock.readyState !== WebSocket.OPEN) return;
      const now = performance.now();
      if (inFlight >= MAX_IN_FLIGHT && now - lastSendAt >= 2000) inFlight = 0;
      if (inFlight >= MAX_IN_FLIGHT || sock.bufferedAmount > 512 * 1024) {
        setTimeout(sendNextFrame, 20);
        return;
      }
      if (localVideo.readyState >= 2 && localVideo.videoWidth > 0) {
        const maxW = $("engineSelect").value === "personalive" ? 640 : 832;
        const jpegQ = probe.rttMs > 250 ? 0.62 : 0.72;
        scratch.width = Math.min(maxW, localVideo.videoWidth);
        scratch.height = Math.round(scratch.width * (localVideo.videoHeight / localVideo.videoWidth));
        sctx.drawImage(localVideo, 0, 0, scratch.width, scratch.height);
        inFlight += 1;
        lastSendAt = now;
        scratch.toBlob((blob) => {
          if (blob && wsLoopActive && sock.readyState === WebSocket.OPEN) {
            sock.send(blob);
          } else {
            inFlight = Math.max(0, inFlight - 1);
          }
        }, "image/jpeg", jpegQ);
      } else {
        setTimeout(sendNextFrame, 50);
      }
    };

    sock.onopen = () => {
      sock.send(JSON.stringify({ type: "auth", token: activeToken }));
    };
    sock.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === "ready") {
            authed = true;
            probe.connected = true;
            probe.state = "connected";
            if (msg.health) renderHealth(msg.health);
            setStatus("Live H100 WSS 4K stream active! Click Clean OBS Stage to capture into OBS Virtual Camera.", "ok");
            resolve();
            sendNextFrame();
          } else if (msg.type === "config_ack") {
            if (msg.health) renderHealth(msg.health);
            showToast(`Réglages appliqués en direct (${msg.health?.resolution?.toUpperCase() || ""})`);
          } else if (msg.type === "reference_ack") {
            showToast("Photo de référence changée en direct !");
          } else if (msg.type === "control_error") {
            setStatus(`Contrôle en direct refusé : ${msg.detail || "erreur"}`, "err");
          }
        } catch { /* ignore malformed control frame */ }
        return;
      }
      if (ev.data instanceof Blob) {
        inFlight = Math.max(0, inFlight - 1);
        if (freezeMonitor) freezeMonitor.recordFrame();
        const url = URL.createObjectURL(ev.data);
        fallbackImg.src = url;
        if (prevUrl) URL.revokeObjectURL(prevUrl);
        prevUrl = url;
        if (wsLoopActive && streamActive) scheduleNextFrame();
      }
    };
    sock.onerror = () => {
      if (!authed) reject(new Error("WebSocket connection to H100 pod failed"));
    };
    sock.onclose = (ev) => {
      wsLoopActive = false;
      if (prevUrl) URL.revokeObjectURL(prevUrl);
      if (!authed) reject(new Error(ev.reason || `WebSocket closed (${ev.code})`));
      else if (streamActive) {
        void stopStream(`H100 WebSocket stream closed (${ev.code}). Click Start to reconnect.`, "err");
      }
    };
  });
}

async function startWebRtc(stream, health) {
  const iceServers = buildIceServers({
    turnUrl: $("turnUrl").value,
    turnUser: $("turnUser").value,
    turnPass: $("turnPass").value,
    serverDefaults: health.default_ice_servers || [],
  });
  pc = new RTCPeerConnection({ iceServers });
  pc.ontrack = (ev) => {
    if (ev.streams && ev.streams[0]) {
      remoteVideo.srcObject = ev.streams[0];
      remoteVideo.hidden = false;
      fallbackImg.hidden = true;
      remoteVideo.play().catch(() => {});
    }
  };
  pc.onconnectionstatechange = async () => {
    const s = pc ? pc.connectionState : "closed";
    probe.state = s;
    if (s === "connected") {
      probe.connected = true;
      setStatus("Live H100 WebRTC stream active! Click Clean OBS Stage to capture into OBS Virtual Camera.", "ok");
    } else if (s === "failed" && streamActive && health.ws_ready) {
      setStatus("WebRTC UDP blocked by firewall/proxy — automatically switching to encrypted WSS 4K stream...");
      try {
        if (pc) { pc.close(); pc = null; }
        await startWssBinaryStream();
      } catch (err) {
        setStatus(`Fallback WSS stream failed: ${err && err.message ? err.message : err}`, "err");
      }
    } else if (s === "failed" || s === "disconnected") {
      setStatus(`WebRTC connection ${s}. Switch Transport to WSS Binary Stream (works on every RunPod proxy) or add a TURN relay.`, "err");
    }
  };
  for (const track of stream.getVideoTracks()) {
    pc.addTrack(track, stream);
  }
  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  await new Promise((resolve) => {
    if (pc.iceGatheringState === "complete") return resolve();
    const timer = setTimeout(resolve, 1500);
    pc.onicegatheringstatechange = () => {
      if (pc && pc.iceGatheringState === "complete") { clearTimeout(timer); resolve(); }
    };
  });
  const resp = await podFetch("/api/offer", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      sdp: pc.localDescription.sdp,
      type: pc.localDescription.type,
      ice_servers: iceServers,
    }),
  });
  const answer = await resp.json();
  await pc.setRemoteDescription(new RTCSessionDescription(answer));
  probe.mode = "webrtc";
}

async function startHttpFrameBridge() {
  httpLoopActive = true;
  probe.mode = "http-frames";
  probe.connected = true;
  probe.state = "connected";
  remoteVideo.hidden = true;
  fallbackImg.hidden = false;
  const scratch = document.createElement("canvas");
  const sctx = scratch.getContext("2d");
  const pump = async () => {
    if (!httpLoopActive || !streamActive) return;
    if (localVideo.readyState >= 2 && localVideo.videoWidth > 0) {
      scratch.width = Math.min(832, localVideo.videoWidth);
      scratch.height = Math.round(scratch.width * (localVideo.videoHeight / localVideo.videoWidth));
      sctx.drawImage(localVideo, 0, 0, scratch.width, scratch.height);
      const blob = await new Promise((r) => scratch.toBlob(r, "image/jpeg", 0.82));
      if (blob && httpLoopActive) {
        try {
          const resp = await podFetch("/api/frame", { method: "POST", body: blob, headers: { "Content-Type": "image/jpeg" } });
          const outBlob = await resp.blob();
          const url = URL.createObjectURL(outBlob);
          fallbackImg.src = url;
          if (httpPrevUrl) URL.revokeObjectURL(httpPrevUrl);
          httpPrevUrl = url;
        } catch (err) {
          setStatus(`Frame bridge error: ${err && err.message ? err.message : err}`, "err");
        }
      }
    }
    if (httpLoopActive) setTimeout(pump, 50);
  };
  pump();
}

async function startStream() {
  const check = validateCloudConsent(selectedSha, $("consentPhoto").checked, $("consentCloud").checked);
  if (!check.ok) { setStatus(check.reason, "err"); return; }

  $("startBtn").disabled = true;
  try {
    const health = await checkPod();
    if (!health) return;
    setStatus("Issuing local signed consent record for this photo...");
    consent = new ConsentClient();
    await consent.issue(selectedSha, Number($("consentHours").value || 2), true);

    setStatus("Configuring H100 neural engine & 4K upscaler...");
    const engine = $("engineSelect").value;
    const resolution = $("resSelect").value;
    const upscaler = $("upscalerSelect").value;
    const modeKind = $("creativeMode") ? $("creativeMode").value : "character";
    const prompt = buildCreativePrompt(modeKind, $("stylePrompt").value || "");
    const cfgResp = await podFetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ engine, resolution, upscaler, prompt }),
    });
    const updatedHealth = await cfgResp.json();
    renderHealth(updatedHealth);

    setStatus("Uploading reference photo to H100 VRAM (RAM/VRAM only, never saved to disk)...");
    const fd = new FormData();
    fd.append("file", selectedFile);
    fd.append("prompt", prompt);
    fd.append("consent_sha256", selectedSha);
    await podFetch("/api/reference", { method: "POST", body: fd });

    setStatus("Opening local camera & establishing encrypted Cloud H100 stream...");
    const stream = await ensureCamera();
    activePodUrl = normalizePodUrl($("podUrl").value).url;
    activeToken = ($("podToken").value || "").trim();
    streamActive = true;
    badge.hidden = false;
    $("livePill").hidden = false;
    $("stopBtn").disabled = false;
    if ($("hotSwapBtn")) $("hotSwapBtn").disabled = false;

    freezeMonitor = createFrameFreezeMonitor({
      freezeThresholdMs: 1200,
      onFreezeChange: (isFrozen) => {
        probe.frozen = isFrozen;
        if (isFrozen && streamActive) showToast("Flux GPU ralenti / figé...");
      },
    });
    detachVideoFreeze = freezeMonitor.attachVideo(remoteVideo);

    const preferred = $("transportSelect") ? $("transportSelect").value : "auto";
    const mode = resolveStreamMode(updatedHealth, activePodUrl, preferred);
    if (mode === "webrtc") await startWebRtc(stream, updatedHealth);
    else if (mode === "wss") await startWssBinaryStream();
    else await startHttpFrameBridge();
    if (stabilizeEnabled) startStabilizeLoop();
    startTimers();
    showToast(`H100 Live Stream active (${resolution.toUpperCase()} via ${mode.toUpperCase()})`);
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    probe.error = msg;
    await stopStream(`Impossible de démarrer le flux : ${msg}`, "err");
  } finally {
    $("startBtn").disabled = false;
  }
}

async function stopStream(reason = "Session arrêtée : connexion fermée, VRAM GPU effacée, consentement local révoqué.", kind = "") {
  if (stoppingStream) return;
  stoppingStream = true;
  try {
    streamActive = false;
    endVcamPump();                                   // the session is over: nothing keeps leaving through the virtual camera
    await vcam.stop().catch(() => {});
    syncVcamButton();
    httpLoopActive = false;
    if (httpPrevUrl) {
      try { URL.revokeObjectURL(httpPrevUrl); } catch { /* ignore */ }
      httpPrevUrl = "";
    }
    wsLoopActive = false;
    stopTimers();
    stopStabilizeLoop();
    if (detachVideoFreeze) { detachVideoFreeze(); detachVideoFreeze = null; }
    if (freezeMonitor) { freezeMonitor.stop(); freezeMonitor = null; }
    probe.frozen = false;
    if ($("hotSwapBtn")) $("hotSwapBtn").disabled = true;
    if (ws) {
      try { ws.close(1000, "User stopped"); } catch { /* already closed */ }
      ws = null;
    }
    if (pc) {
      try { pc.close(); } catch { /* already closed */ }
      pc = null;
    }
    remoteVideo.srcObject = null;
    remoteVideo.hidden = false;
    fallbackImg.hidden = true;
    badge.hidden = true;
    $("livePill").hidden = true;
    $("stopBtn").disabled = true;
    probe.connected = false;
    probe.state = "idle";
    probe.mode = "none";
  } finally {
    stoppingStream = false;
  }

  if (activePodUrl && activeToken) {
    try {
      await fetch(`${activePodUrl}/api/session/clear`, {
        method: "POST",
        headers: { Authorization: `Bearer ${activeToken}` },
      });
    } catch { /* best-effort remote clear */ }
  }
  try { await consent.revoke(); } catch { /* best-effort */ }
  setStatus(reason, kind);
  showToast(kind === "err" ? "Erreur de démarrage" : "Session arrêtée et GPU effacé");
}

function refreshRentalQuote() {
  const tierId = $("rentTier").value;
  const mins = Number($("rentMinutes").value || 15);
  const q = estimateGpuCost(tierId, mins);
  if (!q.ok) return;
  const label = mins >= 60 ? `${mins / 60} h` : `${mins} min`;
  $("quoteLabel").textContent = `${q.tierName} • estimation ${label}`;
  $("rentQuote").textContent = q.usd === 0 ? "0,00 $" : `~${q.usd.toFixed(2).replace(".", ",")} $`;
}

function refreshEngineInfo() {
  const eng = $("engineSelect").value;
  $("hudEngine").textContent = eng;
  $("bootstrapCmd").textContent = buildPodBootstrapCommand(eng);
  const tag = $("engineLicenseTag");
  const warn = $("engineWarn");
  if (eng === "editalive") {
    tag.textContent = "Recherche uniquement";
    tag.classList.remove("ok");
    warn.hidden = false;
  } else if (eng === "loopback") {
    tag.textContent = "MIT • Gratuit";
    tag.classList.add("ok");
    warn.hidden = true;
  } else {
    tag.textContent = "Apache-2.0";
    tag.classList.add("ok");
    warn.hidden = true;
  }
}

function refreshReadiness() {
  const podUrlValid = normalizePodUrl($("podUrl").value).ok;
  const r = evaluateCloudReadiness({
    podUrlValid,
    podChecked,
    hasPhoto: Boolean(selectedFile && selectedSha),
    photoConsent: $("consentPhoto").checked,
    cloudConsent: $("consentCloud").checked,
  });
  $("step1").classList.toggle("done", r.stepConnect);
  $("step2").classList.toggle("done", r.stepPhoto);
  $("step3").classList.toggle("done", r.stepConsent);
}

async function rentRunpodPod() {
  const apiKey = ($("runpodKey").value || "").trim();
  const tierId = $("rentTier").value;
  const engine = $("engineSelect").value;
  if (!apiKey) {
    setStatus("Collez d'abord votre clé API RunPod (conservée en mémoire uniquement).", "err");
    return;
  }
  $("rentBtn").disabled = true;
  setStatus("Création du Pod GPU sur RunPod...");
  try {
    const resp = await fetch("/api/cloud/provision", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: apiKey, tier_id: tierId, engine }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || data.detail || `${resp.status}`);
    activePodId = data.pod_id;
    $("podUrl").value = data.pod_url;
    $("podToken").value = data.cloud_token;
    podChecked = false;
    $("terminatePodBtn").hidden = false;
    const info = $("activePodInfo");
    info.textContent = `Pod actif ${data.pod_id} (${data.gpu}) — collez la commande d'installation dans le terminal du Pod, puis cliquez sur Vérifier le Pod GPU.`;
    info.hidden = false;
    refreshReadiness();
    setStatus(`Pod ${data.pod_id} créé ! Collez la commande d'installation dans le terminal du Pod, puis cliquez sur Vérifier le Pod GPU.`, "ok");
    showToast(`Pod ${data.pod_id} démarré`);
  } catch (err) {
    setStatus(`Impossible de démarrer le Pod : ${err && err.message ? err.message : err}`, "err");
  } finally {
    $("rentBtn").disabled = false;
  }
}

async function terminateRunpodPod() {
  const apiKey = ($("runpodKey").value || "").trim();
  if (!apiKey || !activePodId) {
    setStatus("RunPod API key and active pod ID are required to terminate.", "err");
    return;
  }
  $("terminatePodBtn").disabled = true;
  try {
    const resp = await fetch("/api/cloud/terminate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_key: apiKey, pod_id: activePodId }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || data.detail || `${resp.status}`);
    setStatus(`Pod ${activePodId} supprimé — facturation arrêtée.`, "ok");
    showToast("Pod supprimé");
    activePodId = "";
    $("terminatePodBtn").hidden = true;
    $("activePodInfo").hidden = true;
  } catch (err) {
    setStatus(`Impossible de supprimer le Pod : ${err && err.message ? err.message : err}`, "err");
  } finally {
    $("terminatePodBtn").disabled = false;
  }
}

const SAVED_POD_URL_KEY = "realx.cloud.podUrl";
const LEGACY_POD_TOKEN_KEY = "realx.cloud.podToken";

function loadSavedCloudCreds() {
  try {
    const savedUrl = localStorage.getItem(SAVED_POD_URL_KEY) || "";
    if (savedUrl && !$("podUrl").value) $("podUrl").value = savedUrl;
    localStorage.removeItem(LEGACY_POD_TOKEN_KEY);
  } catch { /* private mode */ }
}

function saveCloudCreds() {
  try {
    localStorage.setItem(SAVED_POD_URL_KEY, ($("podUrl").value || "").trim());
    localStorage.removeItem(LEGACY_POD_TOKEN_KEY);
  } catch { /* private mode */ }
}

function fileToDataUri(file) {
  return new Promise((resolve, reject) => {
    const fr = new FileReader();
    fr.onload = () => resolve(String(fr.result || ""));
    fr.onerror = () => reject(new Error("Could not read reference image"));
    fr.readAsDataURL(file);
  });
}

async function generateViduClip() {
  const check = validateCloudConsent(selectedSha, $("consentPhoto").checked, $("consentCloud").checked);
  if (!check.ok) { setStatus(check.reason, "err"); return; }
  $("viduGenBtn").disabled = true;
  $("viduOut").textContent = "Envoi de la tâche Vidu (avec consentement signé)...";
  try {
    const viduConsent = new ConsentClient();
    await viduConsent.issue(selectedSha, Number($("consentHours").value || 2), true);
    const dataUri = await fileToDataUri(selectedFile);
    const resp = await fetch("/api/vidu/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        api_key: ($("viduKey").value || "").trim() || undefined,
        mode: $("viduMode").value,
        model: $("viduModel").value,
        prompt: ($("viduPrompt").value || "").trim(),
        duration: 5,
        resolution: "720p",
        image_data_uri: dataUri,
        consent_record: viduConsent.record,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || data.detail || `HTTP ${resp.status}`);
    activeViduTaskId = data.task_id;
    $("viduPollBtn").disabled = false;
    $("viduOut").textContent = `Tâche ${data.task_id} créée (${data.state}). Vérification automatique toutes les 10 s...`;
    setStatus(`Tâche Vidu ${data.task_id} lancée.`, "ok");
    if (viduPollTimer) clearInterval(viduPollTimer);
    viduPollTimer = setInterval(pollViduClip, 10000);
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    $("viduOut").textContent = `Erreur Vidu : ${msg}`;
    setStatus(`Erreur Vidu : ${msg}`, "err");
  } finally {
    $("viduGenBtn").disabled = false;
  }
}

async function pollViduClip() {
  if (!activeViduTaskId) return;
  try {
    const resp = await fetch("/api/vidu/poll", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        api_key: ($("viduKey").value || "").trim() || undefined,
        task_id: activeViduTaskId,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || data.detail || `HTTP ${resp.status}`);
    const st = String(data.state || "").toLowerCase();
    if (st === "success" || st === "succeeded") {
      if (viduPollTimer) { clearInterval(viduPollTimer); viduPollTimer = null; }
      const url = data.creations && data.creations[0] && data.creations[0].url;
      $("viduOut").textContent = url ? `Clip prêt : ${url}` : `Clip terminé (${data.state}).`;
      setStatus("Clip Vidu généré avec succès.", "ok");
    } else if (st === "failed" || st === "cancelled" || st === "canceled") {
      if (viduPollTimer) { clearInterval(viduPollTimer); viduPollTimer = null; }
      $("viduOut").textContent = `Échec Vidu (${data.state}${data.err_code ? `: ${data.err_code}` : ""}).`;
      setStatus(`Tâche Vidu terminée en erreur (${data.state}).`, "err");
    } else {
      $("viduOut").textContent = `Tâche ${activeViduTaskId} : ${data.state}...`;
    }
  } catch (err) {
    $("viduOut").textContent = `Erreur statut Vidu : ${err && err.message ? err.message : err}`;
  }
}

function wireUi() {
  $("checkBtn").addEventListener("click", checkPod);
  $("photoBtn").addEventListener("click", () => $("photoFile").click());
  $("photoFile").addEventListener("change", async (e) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = "";
    if (!f) return;
    selectedFile = f;
    selectedSha = await sha256Hex(f);
    $("photoName").textContent = `${f.name} (${Math.round(f.size / 1024)} KB • SHA-256 ${selectedSha.slice(0, 10)}...)`;
    const thumb = $("photoPreview");
    if (thumbBlobUrl) {
      try { URL.revokeObjectURL(thumbBlobUrl); } catch { /* ignore */ }
    }
    thumbBlobUrl = URL.createObjectURL(f);
    thumb.src = thumbBlobUrl;
    thumb.hidden = false;
    refreshReadiness();
    setStatus("Photo de référence prête. Cochez les deux cases de consentement puis cliquez sur Lancer le flux GPU en direct.");
  });
  $("pipBtn").addEventListener("click", (e) => {
    const show = localVideo.hidden;
    localVideo.hidden = !show;
    e.currentTarget.setAttribute("aria-pressed", String(show));
  });
  $("rentTier").addEventListener("change", refreshRentalQuote);
  $("rentMinutes").addEventListener("change", refreshRentalQuote);
  $("engineSelect").addEventListener("change", refreshEngineInfo);
  $("podUrl").addEventListener("input", () => { podChecked = false; saveCloudCreds(); refreshReadiness(); });
  $("podToken").addEventListener("input", saveCloudCreds);
  loadSavedCloudCreds();
  $("consentPhoto").addEventListener("change", refreshReadiness);
  $("consentCloud").addEventListener("change", refreshReadiness);
  $("copyCmdBtn").addEventListener("click", async () => {
    const cmd = $("bootstrapCmd").textContent || "";
    try {
      await navigator.clipboard.writeText(cmd);
      showToast("Commande d'installation copiée");
    } catch {
      setStatus("Sélectionnez et copiez la commande manuellement.", "err");
    }
  });
  $("rentBtn").addEventListener("click", rentRunpodPod);
  $("terminatePodBtn").addEventListener("click", terminateRunpodPod);
  $("viduGenBtn").addEventListener("click", generateViduClip);
  $("viduPollBtn").addEventListener("click", pollViduClip);
  refreshRentalQuote();
  refreshEngineInfo();
  refreshReadiness();
  $("startBtn").addEventListener("click", startStream);
  if ($("hotSwapBtn")) $("hotSwapBtn").addEventListener("click", hotSwapReference);
  if ($("stabilizeBtn")) {
    $("stabilizeBtn").addEventListener("click", (e) => {
      stabilizeEnabled = !stabilizeEnabled;
      e.currentTarget.setAttribute("aria-pressed", String(stabilizeEnabled));
      if (stabilizeEnabled && streamActive) startStabilizeLoop();
      else stopStabilizeLoop();
    });
  }
  if ($("creativeMode")) {
    $("creativeMode").addEventListener("change", () => {
      const info = CREATIVE_MODES[$("creativeMode").value];
      if (info && $("stylePrompt")) $("stylePrompt").placeholder = info.placeholder;
    });
  }
  $("vcamBtn").addEventListener("click", toggleVcam);
  $("stopBtn").addEventListener("click", () => stopStream());
  $("applyCfgBtn").addEventListener("click", async () => {
    const modeKind = $("creativeMode") ? $("creativeMode").value : "character";
    const prompt = buildCreativePrompt(modeKind, $("stylePrompt").value || "");
    const payload = {
      engine: $("engineSelect").value,
      resolution: $("resSelect").value,
      upscaler: $("upscalerSelect").value,
      prompt,
    };
    try {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "config", ...payload }));
        return;
      }
      const resp = await podFetch("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      renderHealth(await resp.json());
      showToast(`Applied ${payload.engine} @ ${payload.resolution.toUpperCase()}`);
    } catch (err) {
      setStatus(`Config update failed: ${err && err.message ? err.message : err}`, "err");
    }
  });
  $("mirrorBtn").addEventListener("click", (e) => {
    const on = $("stage").classList.toggle("mirror");
    e.currentTarget.setAttribute("aria-pressed", String(on));
  });
  const toggleStage = () => {
    const on = document.body.classList.toggle("stage-only");
    $("stageOnlyBtn").setAttribute("aria-pressed", String(on));
    if (on) showToast("Clean OBS Stage active — press Esc to return");
  };
  $("stageOnlyBtn").addEventListener("click", toggleStage);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && document.body.classList.contains("stage-only")) toggleStage();
  });
  if (new URLSearchParams(location.search).get("stage") === "1") document.body.classList.add("stage-only");
  window.addEventListener("pagehide", () => {
    stopStream();
    if (localStream) localStream.getTracks().forEach((t) => t.stop());
  });
}

function stopStabilizeLoop() {
  if (stabilizeRaf !== null) { cancelAnimationFrame(stabilizeRaf); stabilizeRaf = null; }
  if (stabilizer) { stabilizer.dispose(); stabilizer = null; }
  if (stabilizedCanvas) stabilizedCanvas.hidden = true;
}

function startStabilizeLoop() {
  stopStabilizeLoop();
  if (!stabilizeEnabled || !streamActive || !stabilizedCanvas) return;
  stabilizer = createCloudStabilizer(stabilizedCanvas);
  stabilizedCanvas.hidden = false;
  const tick = () => {
    if (!stabilizeEnabled || !streamActive || !stabilizer) return;
    const src = !remoteVideo.hidden && remoteVideo.srcObject ? remoteVideo : (!fallbackImg.hidden && fallbackImg.src ? fallbackImg : null);
    if (src) stabilizer.draw(src);
    stabilizeRaf = requestAnimationFrame(tick);
  };
  stabilizeRaf = requestAnimationFrame(tick);
}

async function hotSwapReference() {
  if (!streamActive || !selectedFile || !selectedSha) return;
  const check = validateCloudConsent(selectedSha, $("consentPhoto").checked, $("consentCloud").checked);
  if (!check.ok) { setStatus(check.reason, "err"); return; }
  const modeKind = $("creativeMode") ? $("creativeMode").value : "character";
  const prompt = buildCreativePrompt(modeKind, $("stylePrompt").value || "");
  if ($("hotSwapBtn")) $("hotSwapBtn").disabled = true;
  try {
    await consent.issue(selectedSha, Number($("consentHours").value || 2), true);
    if (ws && ws.readyState === WebSocket.OPEN) {
      const dataUri = await fileToDataUri(selectedFile);
      ws.send(JSON.stringify({
        type: "switch_reference",
        image_data_uri: dataUri,
        consent_sha256: selectedSha,
        prompt,
      }));
      setStatus("Changement de photo envoyé en direct sur le flux WSS...", "ok");
    } else {
      const fd = new FormData();
      fd.append("file", selectedFile);
      fd.append("prompt", prompt);
      fd.append("consent_sha256", selectedSha);
      await podFetch("/api/reference", { method: "POST", body: fd });
      showToast("Photo changée en direct !");
    }
  } catch (err) {
    setStatus(`Échec du changement en direct : ${err && err.message ? err.message : err}`, "err");
  } finally {
    if ($("hotSwapBtn")) $("hotSwapBtn").disabled = !streamActive;
  }
}

wireUi();
setStatus("Louez un GPU via RunPod/Vast.ai ou saisissez l'URL et le jeton de votre Pod pour vous connecter.");
