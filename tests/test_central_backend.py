"""Tests for central_backend (auth, terms gate, unified credits, Stripe webhook, GPU/Vidu router) and /app route security."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import threading
import time

import pytest

from central_backend.app import create_central_server
from central_backend.billing import verify_stripe_signature
from realx.server import Server

pytestmark = pytest.mark.raw_http


@pytest.fixture
def central():
    srv, store = create_central_server(
        host="127.0.0.1",
        port=0,
        db_path=":memory:",
        jwt_secret="test-jwt-secret-0123456789abcdef",
        stripe_webhook_secret="whsec_test_secret",
        vidu_api_key="vda_test_key_123456",
        gpu_pool_url="https://pod123-8765.proxy.runpod.net",
        gpu_pool_token="pod_tok_123",
        demo_mode=True,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv, srv.server_address[1], store
    srv.shutdown()
    srv.server_close()
    store.close()


def _req(port: int, method: str, path: str, body=None, headers=None, token: str | None = None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": f"127.0.0.1:{port}", **(headers or {})}
    if token:
        h["Authorization"] = f"Bearer {token}"
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
    if isinstance(body, dict):
        h.setdefault("Content-Type", "application/json")
    c.request(method, path, body=raw, headers=h)
    r = c.getresponse()
    out = r.status, json.loads(r.read().decode("utf-8") or "{}")
    c.close()
    return out


def test_auth_terms_gate_and_insufficient_credits_paywall(central):
    _, port, _ = central
    st, reg = _req(port, "POST", "/v1/auth/signup", {"email": "Alice@example.com", "password": "secret123", "display_name": "Alice"})
    assert st == 201 and reg["user"]["email"] == "alice@example.com" and reg["user"]["credits"] == 0
    tok = reg["token"]

    # Duplicate email -> 409
    assert _req(port, "POST", "/v1/auth/signup", {"email": "alice@example.com", "password": "secret123"})[0] == 409
    # Bad login -> 401
    assert _req(port, "POST", "/v1/auth/login", {"email": "alice@example.com", "password": "wrong"})[0] == 401
    # Good login -> 200
    assert _req(port, "POST", "/v1/auth/login", {"email": "alice@example.com", "password": "secret123"})[0] == 200

    sha = "a" * 64
    # Must accept terms first -> 403
    st, body = _req(port, "POST", "/v1/live/start", {"tier": "standard_gpu", "consent_sha256": sha}, token=tok)
    assert st == 403 and body["error"] == "terms_required"

    st, acc = _req(port, "POST", "/v1/auth/accept-terms", {}, token=tok)
    assert st == 200 and acc["user"]["terms_accepted"] is True

    # 0 credits -> 402 Paywall with unified packs
    st, pay = _req(port, "POST", "/v1/live/start", {"tier": "fusion_vidu", "consent_sha256": sha}, token=tok)
    assert st == 402 and pay["error"] == "insufficient_credits" and len(pay["packs"]) == 3


def test_stripe_webhook_idempotent_crediting_and_live_session_metering(central):
    _, port, _ = central
    _, reg = _req(port, "POST", "/v1/auth/google", {"email": "bob@example.com", "display_name": "Bob"})
    tok = reg["token"]
    _req(port, "POST", "/v1/auth/accept-terms", {}, token=tok)

    st, chk = _req(port, "POST", "/v1/billing/checkout", {"pack_id": "fusion_30m", "method": "stripe"}, token=tok)
    assert st == 200 and chk["mode"] == "sandbox"
    tx_id = chk["transaction_id"]

    # Simulate signed Stripe webhook completing the transaction
    ev = json.dumps({"type": "checkout.session.completed", "data": {"object": {"client_reference_id": tx_id}}}).encode("utf-8")
    ts = str(int(time.time()))
    sig = hmac.new(b"whsec_test_secret", f"{ts}.".encode("utf-8") + ev, hashlib.sha256).hexdigest()
    assert verify_stripe_signature(ev, f"t={ts},v1={sig}", "whsec_test_secret") is True

    # Invalid signature rejected
    assert _req(port, "POST", "/v1/billing/webhook/stripe", ev, headers={"Stripe-Signature": f"t={ts},v1=deadbeef"})[0] == 400

    # Valid webhook credits once; duplicate delivery is idempotent
    assert _req(port, "POST", "/v1/billing/webhook/stripe", ev, headers={"Stripe-Signature": f"t={ts},v1={sig}"})[0] == 200
    assert _req(port, "POST", "/v1/billing/webhook/stripe", ev, headers={"Stripe-Signature": f"t={ts},v1={sig}"})[0] == 200

    _, wallet = _req(port, "GET", "/v1/billing/wallet", token=tok)
    assert wallet["credits"] == 1800

    # Start Pro Fusion (Vidu) session -> requires valid 64-hex consent_sha256
    assert _req(port, "POST", "/v1/live/start", {"tier": "fusion_vidu", "consent_sha256": "bad"}, token=tok)[0] == 400
    st, live = _req(port, "POST", "/v1/live/start", {"tier": "fusion_vidu", "mode": "character", "consent_sha256": "b" * 64}, token=tok)
    assert st == 200 and live["provider"] == "vidu_realtime" and live["connection"]["transport"] == "vidu_ws"
    sid = live["session_id"]

    # Heartbeat at 30s (60 cr/min => 30 credits)
    st, hb = _req(port, "POST", "/v1/live/heartbeat", {"session_id": sid, "cumulative_seconds": 30}, token=tok)
    assert st == 200 and hb["credits_debited"] == 30 and hb["credits_balance"] == 1770 and hb["exhausted"] is False

    st, stop = _req(port, "POST", "/v1/live/stop", {"session_id": sid, "cumulative_seconds": 60}, token=tok)
    assert st == 200 and stop["stopped"] is True and stop["credits_debited"] == 60 and stop["credits_balance"] == 1740


def test_app_portal_route_requires_token_and_enforces_strict_csp():
    tok = "app-portal-token-0123456789abcdef"
    srv = Server(port=0, token=tok)
    srv.start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        c.request("GET", "/app", headers={"Host": f"127.0.0.1:{srv.port}"})
        assert c.getresponse().status == 401
        c.close()

        c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        c.request("GET", "/app", headers={"Host": f"127.0.0.1:{srv.port}", "Cookie": f"realx_token={tok}"})
        r = c.getresponse()
        h = {k.lower(): v for k, v in r.getheaders()}
        body = r.read()
        c.close()
        assert r.status == 200 and b"/app.bundle.js" in body
        assert "script-src 'self'" in h["content-security-policy"]
        assert "'unsafe-eval'" not in h["content-security-policy"]
        assert h["x-frame-options"] == "SAMEORIGIN"
    finally:
        srv.stop()
