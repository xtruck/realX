// Consumer SaaS Studio controller (/app) — Auth + Unified Billing + Native MF VCam + Vidu/GPU live router.
import { openCameraStream } from "../camera.js";
import { buildCreativePrompt } from "../cloud/protocol.js";
import { createCloudStabilizer, createFrameFreezeMonitor } from "../cloud/stabilizer.js";
import { ConsentClient, sha256Hex } from "../facemesh/consent.js";
import { VcamSink, explainVcam } from "../facemesh/vcam.js";
import { createViduRealtimeClient } from "./vidu_realtime.js";

const $ = (id) => document.getElementById(id);
const JWT_KEY = "realx.saas.jwt";
const URL_KEY = "realx.saas.url";

let authMode = "login";
let jwt = localStorage.getItem(JWT_KEY) || "";
let centralUrl = localStorage.getItem(URL_KEY) || "http://127.0.0.1:8780";
let currentUser = null;
let selectedTier = "standard_gpu";
let selectedCreativeMode = "character";
let selectedPack = "fusion_30m";
let selectedRail = "stripe";
let selectedFile = null;
let selectedSha = "";
let localStream = null;
let sessionActive = false;
let activeSessionId = "";
let sessionStartMs = 0;
let heartbeatTimer = null;
let vcamPump = null;
let vcamOrientation = "landscape";
let stabilizeEnabled = true;
let stabilizer = null;
let stabilizeRaf = null;
let freezeMonitor = null;
let viduClient = null;
let resumeLaunchAfterPay = false;
const consent = new ConsentClient();

const vcam = new VcamSink({
  onStop: (why) => {
    endVcamPump();
    syncVcamUi();
    setStudioStatus(`Caméra virtuelle arrêtée : ${why}`, true);
  },
});

function setAuthAlert(msg, isOk = false) {
  const el = $("authAlert");
  if (!el) return;
  el.hidden = !msg;
  el.className = isOk ? "alert ok" : "alert err";
  el.textContent = msg || "";
}

function setStudioStatus(msg, isErr = false) {
  const el = $("studioStatus");
  if (!el) return;
  el.textContent = msg;
  el.style.color = isErr ? "#fecaca" : "#94a3b8";
}

function setBillingMsg(msg, isOk = false) {
  const el = $("billingMsg");
  if (!el) return;
  el.hidden = !msg;
  el.className = isOk ? "alert ok" : "alert err";
  el.textContent = msg || "";
}

async function api(path, { method = "GET", body = null, auth = true } = {}) {
  const headers = {};
  if (body !== null) headers["Content-Type"] = "application/json";
  if (auth && jwt) headers["Authorization"] = `Bearer ${jwt}`;
  const resp = await fetch(`${centralUrl.replace(/\/+$/, "")}${path}`, {
    method,
    headers,
    body: body !== null ? JSON.stringify(body) : undefined,
  });
  let data = {};
  try { data = await resp.json(); } catch { /* ignore */ }
  return { status: resp.status, ok: resp.ok, data };
}

function renderUser(user) {
  currentUser = user;
  $("walletCredits").textContent = String(user?.credits ?? 0);
  $("userEmailPill").textContent = user?.email || "";
}

function showView(view) {
  $("authView").hidden = view !== "auth";
  $("studioView").hidden = view !== "studio";
}

async function refreshVcamDiag() {
  const pill = $("vcamDiagPill");
  if (!pill) return;
  try {
    const r = await fetch("/api/vcam/diagnose", { credentials: "same-origin" });
    if (!r.ok) { pill.textContent = "Diagnostic indisponible"; return; }
    const doc = await r.json();
    const probe = doc?.diagnose?.mfcam_probe;
    if (probe && probe.ok) {
      pill.textContent = "● Caméra native realX prête";
      pill.className = "tag ok";
    } else if (doc?.diagnose?.win11_mf_supported) {
      pill.textContent = "⚠ Exécutez Register-realX-Camera.cmd (1 clic Admin)";
      pill.className = "tag";
    } else {
      pill.textContent = "OBS Virtual Camera (repli)";
      pill.className = "tag";
    }
  } catch {
    pill.textContent = "Caméra prête";
  }
}

function syncVcamUi() {
  const btn = $("vcamBtn");
  if (!btn) return;
  btn.setAttribute("aria-pressed", String(vcam.active));
  btn.textContent = vcam.active ? "🎥 Caméra Virtuelle : ACTIVE" : "🎥 Caméra Virtuelle";
}

function endVcamPump() {
  if (vcamPump) { clearInterval(vcamPump); vcamPump = null; }
}

function currentStageElement() {
  if (stabilizeEnabled && $("stabilizedOut") && !$("stabilizedOut").hidden && $("stabilizedOut").width > 0) {
    return $("stabilizedOut");
  }
  const rImg = $("remoteImg");
  if (rImg && !rImg.hidden && rImg.src) return rImg;
  const cam = $("localCam");
  if (cam && cam.srcObject && cam.readyState >= 2) return cam;
  return null;
}

async function toggleVcam() {
  if (vcam.active) {
    endVcamPump();
    await vcam.stop();
    syncVcamUi();
    setStudioStatus("Caméra virtuelle arrêtée.");
    return;
  }
  const backend = $("vcamBackend").value || "mfcam";
  $("vcamBtn").disabled = true;
  const res = await vcam.start({ backend, orientation: vcamOrientation }).catch(() => ({ ok: false, error: "unreachable" }));
  $("vcamBtn").disabled = false;
  syncVcamUi();
  if (!res.ok) {
    setStudioStatus(explainVcam(res.error, backend), true);
    return;
  }
  vcamPump = setInterval(() => {
    const el = currentStageElement();
    if (el) vcam.pushSource(el);
  }, 1000 / 24);
  setStudioStatus(`Caméra virtuelle active (${backend === "mfcam" ? "realX Native" : "OBS"}, ${vcamOrientation}).`);
}

function stopStabilizer() {
  if (stabilizeRaf !== null) { cancelAnimationFrame(stabilizeRaf); stabilizeRaf = null; }
  if (stabilizer) { stabilizer.dispose(); stabilizer = null; }
  if ($("stabilizedOut")) $("stabilizedOut").hidden = true;
}

function startStabilizer() {
  stopStabilizer();
  if (!stabilizeEnabled) return;
  const canvas = $("stabilizedOut");
  if (!canvas) return;
  stabilizer = createCloudStabilizer(canvas);
  canvas.hidden = false;
  const loop = () => {
    if (!stabilizeEnabled || !stabilizer) return;
    const rImg = $("remoteImg");
    const src = rImg && !rImg.hidden && rImg.src ? rImg : ($("localCam").srcObject ? $("localCam") : null);
    if (src) stabilizer.draw(src);
    stabilizeRaf = requestAnimationFrame(loop);
  };
  stabilizeRaf = requestAnimationFrame(loop);
}

async function ensureCamera() {
  if (localStream && localStream.getVideoTracks().some((t) => t.readyState === "live")) return localStream;
  localStream = await openCameraStream({ width: 1280, height: 720, frameRate: 30 });
  $("localCam").srcObject = localStream;
  await $("localCam").play().catch(() => {});
  if (stabilizeEnabled) startStabilizer();
  return localStream;
}

function openBillingModal(reason = "") {
  setBillingMsg(reason, false);
  $("billingModal").hidden = false;
}

function closeBillingModal() {
  $("billingModal").hidden = true;
  resumeLaunchAfterPay = false;
}

async function handleCheckout() {
  $("confirmPayBtn").disabled = true;
  setBillingMsg("Préparation du paiement...", true);
  try {
    const res = await api("/v1/billing/checkout", {
      method: "POST",
      body: { pack_id: selectedPack, method: selectedRail },
    });
    if (!res.ok) throw new Error(res.data?.error || "checkout_failed");
    if (res.data.mode === "live" && res.data.checkout_url) {
      window.open(res.data.checkout_url, "_blank", "noopener,noreferrer");
      setBillingMsg("Finalisez le paiement dans la fenêtre ouverte, puis rechargez votre solde.", true);
      return;
    }
    const done = await api("/v1/billing/demo-complete", {
      method: "POST",
      body: { transaction_id: res.data.transaction_id },
    });
    if (!done.ok) throw new Error(done.data?.error || "demo_complete_failed");
    renderUser({ ...currentUser, credits: done.data.credits });
    setBillingMsg(`+${done.data.transaction.credits} crédits ajoutés !`, true);
    const shouldResume = resumeLaunchAfterPay;
    setTimeout(() => {
      closeBillingModal();
      if (shouldResume) void launchCall();
    }, 550);
  } catch (err) {
    setBillingMsg(err?.message || "Erreur de paiement", false);
  } finally {
    $("confirmPayBtn").disabled = false;
  }
}

async function stopCall(reason = "Appel arrêté.") {
  sessionActive = false;
  if (heartbeatTimer) { clearInterval(heartbeatTimer); heartbeatTimer = null; }
  if (freezeMonitor) { freezeMonitor.stop(); freezeMonitor = null; }
  if (viduClient) { viduClient.disconnect(); viduClient = null; }
  if (activeSessionId && jwt) {
    const secs = Math.max(0, Math.round((Date.now() - sessionStartMs) / 1000));
    const r = await api("/v1/live/stop", {
      method: "POST",
      body: { session_id: activeSessionId, cumulative_seconds: secs },
    }).catch(() => null);
    if (r?.ok && typeof r.data?.credits_balance === "number") {
      renderUser({ ...currentUser, credits: r.data.credits_balance });
    }
    activeSessionId = "";
  }
  $("livePill").hidden = true;
  $("disclosureBadge").hidden = true;
  $("stopCallBtn").hidden = true;
  $("launchCallBtn").disabled = false;
  setStudioStatus(reason);
}

async function launchCall() {
  if (!selectedFile || !selectedSha) {
    setStudioStatus("Choisissez d'abord votre photo de référence.", true);
    return;
  }
  if (!$("photoConsentCheck").checked) {
    setStudioStatus("Cochez la confirmation d'autorisation pour cette photo.", true);
    return;
  }
  $("launchCallBtn").disabled = true;
  setStudioStatus("Démarrage du flux vidéo...");
  try {
    await ensureCamera();
    await consent.issue(selectedSha, 2, true);

    const res = await api("/v1/live/start", {
      method: "POST",
      body: { tier: selectedTier, mode: selectedCreativeMode, consent_sha256: selectedSha },
    });
    if (res.status === 402) {
      resumeLaunchAfterPay = true;
      $("launchCallBtn").disabled = false;
      openBillingModal(res.data?.message || "Crédits insuffisants pour ce mode.");
      return;
    }
    if (!res.ok) throw new Error(res.data?.message || res.data?.error || "start_failed");

    activeSessionId = res.data.session_id;
    sessionActive = true;
    sessionStartMs = Date.now();
    $("livePill").hidden = false;
    $("disclosureBadge").hidden = false;
    $("stopCallBtn").hidden = false;
    renderUser({ ...currentUser, credits: res.data.balance });

    if (res.data.provider === "vidu_realtime" && res.data.connection?.live_id) {
      const prompt = buildCreativePrompt(selectedCreativeMode, $("promptInput").value || "");
      viduClient = createViduRealtimeClient({
        liveId: res.data.connection.live_id,
        clientSecret: res.data.connection.client_secret,
        wsBase: res.data.connection.ws_base,
        onError: () => setStudioStatus("Connexion Vidu interrompue, bascule locale active.", true),
      });
      await viduClient.connect().catch(() => {});
      if (viduClient.isConnected()) {
        await viduClient.updateEditing({ prompt }).catch(() => {});
      }
    }

    freezeMonitor = createFrameFreezeMonitor({
      freezeThresholdMs: 1200,
      onFreezeChange: (frozen) => {
        if (frozen && sessionActive) setStudioStatus("Flux ralenti — stabilisation active.");
      },
    });
    freezeMonitor.attachVideo($("localCam"));

    heartbeatTimer = setInterval(async () => {
      if (!sessionActive || !activeSessionId) return;
      const secs = Math.max(1, Math.round((Date.now() - sessionStartMs) / 1000));
      const hb = await api("/v1/live/heartbeat", {
        method: "POST",
        body: { session_id: activeSessionId, cumulative_seconds: secs },
      }).catch(() => null);
      if (hb?.ok) {
        renderUser({ ...currentUser, credits: hb.data.credits_balance });
        if (hb.data.exhausted) {
          await stopCall("Crédits épuisés — rechargez pour continuer.");
          openBillingModal("Votre solde est à 0 crédit.");
        }
      }
    }, 5000);

    setStudioStatus(`En direct (${res.data.provider}) — activez la Caméra Virtuelle pour WhatsApp / Zoom.`);
  } catch (err) {
    await stopCall(err?.message || "Impossible de démarrer l'appel.");
    setStudioStatus(err?.message || "Impossible de démarrer l'appel.", true);
  } finally {
    if (!sessionActive) $("launchCallBtn").disabled = false;
  }
}

async function enterStudio(user) {
  renderUser(user);
  showView("studio");
  await refreshVcamDiag();
  ensureCamera().catch(() => {});
}

function wireAuth() {
  $("centralUrl").value = centralUrl;
  $("centralUrl").addEventListener("input", () => {
    centralUrl = $("centralUrl").value.trim() || "http://127.0.0.1:8780";
    localStorage.setItem(URL_KEY, centralUrl);
  });

  const setTab = (mode) => {
    authMode = mode;
    $("tabLogin").setAttribute("aria-selected", String(mode === "login"));
    $("tabSignup").setAttribute("aria-selected", String(mode === "signup"));
    $("nameField").hidden = mode !== "signup";
    $("authSubmitBtn").textContent = mode === "signup" ? "Créer mon compte" : "Se connecter";
    setAuthAlert("");
  };
  $("tabLogin").addEventListener("click", () => setTab("login"));
  $("tabSignup").addEventListener("click", () => setTab("signup"));

  $("authForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!$("authTerms").checked) {
      setAuthAlert("Veuillez accepter les conditions d'utilisation responsable.");
      return;
    }
    setAuthAlert("");
    const email = $("authEmail").value.trim();
    const password = $("authPassword").value;
    const display_name = $("authName").value.trim();
    const path = authMode === "signup" ? "/v1/auth/signup" : "/v1/auth/login";
    const res = await api(path, { method: "POST", body: { email, password, display_name }, auth: false }).catch(() => null);
    if (!res || !res.ok) {
      setAuthAlert(res?.data?.error || "Impossible de joindre le serveur central.");
      return;
    }
    jwt = res.data.token;
    localStorage.setItem(JWT_KEY, jwt);
    const acc = await api("/v1/auth/accept-terms", { method: "POST", body: {} });
    await enterStudio(acc.ok ? acc.data.user : res.data.user);
  });

  $("googleAuthBtn").addEventListener("click", async () => {
    if (!$("authTerms").checked) {
      setAuthAlert("Veuillez accepter les conditions d'utilisation responsable.");
      return;
    }
    const email = $("authEmail").value.trim() || "demo.client@realx.local";
    const res = await api("/v1/auth/google", {
      method: "POST",
      body: { email, display_name: email.split("@")[0] },
      auth: false,
    }).catch(() => null);
    if (!res || !res.ok) {
      setAuthAlert(res?.data?.error || "Connexion Google indisponible.");
      return;
    }
    jwt = res.data.token;
    localStorage.setItem(JWT_KEY, jwt);
    const acc = await api("/v1/auth/accept-terms", { method: "POST", body: {} });
    await enterStudio(acc.ok ? acc.data.user : res.data.user);
  });
}

function wireStudio() {
  $("logoutBtn").addEventListener("click", async () => {
    await stopCall();
    endVcamPump();
    await vcam.stop().catch(() => {});
    jwt = "";
    localStorage.removeItem(JWT_KEY);
    showView("auth");
  });
  $("topupBtn").addEventListener("click", () => openBillingModal());
  $("closeBillingBtn").addEventListener("click", closeBillingModal);
  $("confirmPayBtn").addEventListener("click", handleCheckout);
  $("vcamBtn").addEventListener("click", toggleVcam);
  $("launchCallBtn").addEventListener("click", launchCall);
  $("stopCallBtn").addEventListener("click", () => stopCall());

  $("pickPhotoBtn").addEventListener("click", () => $("photoInput").click());
  $("photoInput").addEventListener("change", async (e) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = "";
    if (!f) return;
    selectedFile = f;
    selectedSha = await sha256Hex(f);
    $("photoLabel").textContent = `${f.name} (${Math.round(f.size / 1024)} Ko)`;
    $("avatarPreview").src = URL.createObjectURL(f);
    $("avatarPreview").hidden = false;
  });

  $("orientBtn").addEventListener("click", (e) => {
    vcamOrientation = vcamOrientation === "landscape" ? "portrait" : "landscape";
    const isPort = vcamOrientation === "portrait";
    $("stage").classList.toggle("portrait", isPort);
    e.currentTarget.setAttribute("aria-pressed", String(isPort));
    e.currentTarget.textContent = isPort ? "9:16 Portrait" : "16:9 Paysage";
  });

  $("stabilizeBtn").addEventListener("click", (e) => {
    stabilizeEnabled = !stabilizeEnabled;
    e.currentTarget.setAttribute("aria-pressed", String(stabilizeEnabled));
    if (stabilizeEnabled) startStabilizer();
    else stopStabilizer();
  });

  $("mirrorBtn").addEventListener("click", (e) => {
    const on = $("stage").classList.toggle("mirror");
    e.currentTarget.setAttribute("aria-pressed", String(on));
  });

  for (const btn of document.querySelectorAll(".tier-btn")) {
    btn.addEventListener("click", () => {
      selectedTier = btn.dataset.tier || "standard_gpu";
      for (const b of document.querySelectorAll(".tier-btn")) {
        b.setAttribute("aria-pressed", String(b === btn));
      }
      const tag = $("tierTag");
      if (tag) tag.textContent = selectedTier === "local_free" ? "Local" : selectedTier === "fusion_vidu" ? "Pro Fusion" : "Standard HD";
    });
  }

  for (const btn of document.querySelectorAll(".mode-pill")) {
    btn.addEventListener("click", () => {
      selectedCreativeMode = btn.dataset.mode || "character";
      for (const b of document.querySelectorAll(".mode-pill")) b.setAttribute("aria-pressed", String(b === btn));
    });
  }

  for (const btn of document.querySelectorAll(".pack-card")) {
    btn.addEventListener("click", () => {
      selectedPack = btn.dataset.pack || "fusion_30m";
      for (const b of document.querySelectorAll(".pack-card")) b.setAttribute("aria-pressed", String(b === btn));
    });
  }

  for (const btn of document.querySelectorAll(".rail-btn")) {
    btn.addEventListener("click", () => {
      selectedRail = btn.dataset.rail || "stripe";
      for (const b of document.querySelectorAll(".rail-btn")) b.setAttribute("aria-pressed", String(b === btn));
    });
  }
}

async function boot() {
  wireAuth();
  wireStudio();
  if (jwt) {
    const me = await api("/v1/auth/me").catch(() => null);
    if (me?.ok && me.data?.user) {
      await enterStudio(me.data.user);
      return;
    }
    jwt = "";
    localStorage.removeItem(JWT_KEY);
  }
  showView("auth");
}

void boot();
