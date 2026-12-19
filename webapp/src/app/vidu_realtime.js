// Vidu Realtime WebSocket control connector (wss://api.vidu.com/live/s_editing/realtime/<live_id>/stream).
// Pure protocol client: supports CONN_INIT handshake, live EDITING updates (max 2 reference images), and clean hangup.

export const VIDU_WS_BASE = "wss://api.vidu.com";
const INIT_TIMEOUT_MS = 20000;
const EDIT_TIMEOUT_MS = 20000;
const RECONNECT_WINDOW_MS = 12000;

export function buildViduStreamUrl(liveId, connId, clientSecret, wsBase = VIDU_WS_BASE) {
  const base = String(wsBase || VIDU_WS_BASE).replace(/\/+$/, "");
  const q = new URLSearchParams({ conn_id: String(connId), client_secret: String(clientSecret || "") });
  return `${base}/live/s_editing/realtime/${encodeURIComponent(String(liveId || ""))}/stream?${q.toString()}`;
}

export function createViduRealtimeClient({
  liveId,
  clientSecret,
  wsBase = VIDU_WS_BASE,
  wsFactory = (url) => new WebSocket(url),
  onEvent = () => {},
  onError = () => {},
  onStateChange = () => {},
} = {}) {
  let socket = null;
  let connId = 0;
  let seq = 1;
  let closedByUs = false;
  let reconnectDeadline = 0;
  let reconnectTimer = null;
  const pending = new Map();

  const nextSeq = () => {
    seq += 1;
    return seq;
  };

  const envelope = (type, cid, sid, payload) => ({
    type,
    live_id: liveId,
    conn_id: String(cid),
    seq_id: sid,
    payload,
  });

  function clearPending(err) {
    for (const [k, item] of pending.entries()) {
      clearTimeout(item.timer);
      item.reject(err);
      pending.delete(k);
    }
  }

  function handleMessage(raw) {
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "EDITING_RESULT") {
      const res = msg.payload?.msg || {};
      const item = pending.get(msg.seq_id);
      if (item) {
        pending.delete(msg.seq_id);
        clearTimeout(item.timer);
        if (res.success === true) item.resolve(res);
        else item.reject(new Error(res.code || res.message || "editing_failed"));
      }
      return;
    }
    if (msg.type === "SERVER_HANGUP") {
      onStateChange("disconnected");
      onEvent("server_hangup", msg.payload?.hangup || {});
      disconnect();
      return;
    }
    onEvent(msg.type, msg.payload || {});
  }

  function openOnce() {
    connId += 1;
    const cid = connId;
    const sid = nextSeq();
    const url = buildViduStreamUrl(liveId, cid, clientSecret, wsBase);
    const ws = wsFactory(url);
    socket = ws;
    onStateChange("connecting");

    return new Promise((resolve, reject) => {
      let settled = false;
      const done = (err) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (err) {
          try { ws.close(); } catch { /* ignore */ }
          reject(err);
        } else {
          reconnectDeadline = 0;
          onStateChange("connected");
          resolve();
        }
      };

      const timer = setTimeout(() => done(new Error("vidu_conn_init_timeout")), INIT_TIMEOUT_MS);

      const onOpen = () => {
        ws.send(JSON.stringify(envelope("CONN_INIT", cid, sid, { conn_init: { version: 1 } })));
      };
      const onMsg = (ev) => {
        let parsed;
        try { parsed = JSON.parse(ev.data); } catch { return; }
        if (!settled && parsed?.type === "CONN_INIT_ACK") {
          const ack = parsed.payload?.conn_init_ack || {};
          if (ack.success === true) done();
          else done(new Error(ack.error_code || ack.error_msg || "conn_init_failed"));
          return;
        }
        handleMessage(ev.data);
      };
      const onClose = () => {
        if (!settled) {
          done(new Error("vidu_realtime_connection_failed"));
          return;
        }
        if (ws === socket && !closedByUs) {
          clearPending(new Error("vidu_connection_lost"));
          scheduleReconnect();
        }
      };
      const onErr = () => {
        if (!settled) done(new Error("vidu_realtime_socket_error"));
      };

      if (typeof ws.addEventListener === "function") {
        ws.addEventListener("open", onOpen);
        ws.addEventListener("message", onMsg);
        ws.addEventListener("close", onClose);
        ws.addEventListener("error", onErr);
      } else {
        ws.onopen = onOpen;
        ws.onmessage = onMsg;
        ws.onclose = onClose;
        ws.onerror = onErr;
      }
    });
  }

  function scheduleReconnect() {
    if (closedByUs) return;
    const now = Date.now();
    if (!reconnectDeadline) reconnectDeadline = now + RECONNECT_WINDOW_MS;
    if (now >= reconnectDeadline) {
      onStateChange("disconnected");
      onError(new Error("vidu_reconnect_exhausted"));
      return;
    }
    onStateChange("reconnecting");
    reconnectTimer = setTimeout(() => {
      if (closedByUs) return;
      openOnce().catch((e) => {
        onError(e);
        if (!closedByUs) scheduleReconnect();
      });
    }, 1000);
  }

  function updateEditing({ prompt = "", images = [], enhance = true } = {}) {
    if (closedByUs || !socket || socket.readyState !== 1) {
      return Promise.reject(new Error("vidu_not_connected"));
    }
    const sid = nextSeq();
    const safeImages = Array.isArray(images) ? images.slice(0, 2) : [];
    const body = envelope("EDITING", connId, sid, {
      editing: { prompt: String(prompt || ""), images: safeImages, enhance: Boolean(enhance) },
    });
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(sid);
        reject(new Error("vidu_editing_timeout"));
      }, EDIT_TIMEOUT_MS);
      pending.set(sid, { resolve, reject, timer });
      socket.send(JSON.stringify(body));
    });
  }

  function disconnect() {
    if (closedByUs) return;
    closedByUs = true;
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    clearPending(new Error("vidu_disconnected"));
    if (socket) {
      try {
        if (socket.readyState === 1) socket.send(JSON.stringify(envelope("HANGUP", connId, nextSeq(), {})));
        socket.close();
      } catch { /* ignore */ }
      socket = null;
    }
    onStateChange("disconnected");
  }

  return {
    connect: openOnce,
    updateEditing,
    disconnect,
    isConnected: () => Boolean(socket && socket.readyState === 1 && !closedByUs),
  };
}
