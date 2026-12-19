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
from central_backend.router import verify_session_ticket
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
        auth_rate_limit=200,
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
    out = r.status, json.loads(r.read().decode("utf-8") or "{}"), {k.lower(): v for k, v in r.getheaders()}
    c.close()
    return out


def test_auth_terms_gate_and_insufficient_credits_paywall(central):
    _, port, _ = central
    st, reg, _ = _req(port, "POST", "/v1/auth/signup", {"email": "Alice@example.com", "password": "secret1234", "display_name": "Alice"})
    assert st == 201 and reg["user"]["email"] == "alice@example.com" and reg["user"]["credits"] == 0
    tok = reg["token"]

    # Duplicate email -> 409
    assert _req(port, "POST", "/v1/auth/signup", {"email": "alice@example.com", "password": "secret1234"})[0] == 409
    # Bad login -> 401
    assert _req(port, "POST", "/v1/auth/login", {"email": "alice@example.com", "password": "wrong"})[0] == 401
    # Good login -> 200
    assert _req(port, "POST", "/v1/auth/login", {"email": "alice@example.com", "password": "secret1234"})[0] == 200

    sha = "a" * 64
    # Must accept terms first -> 403
    st, body, _ = _req(port, "POST", "/v1/live/start", {"tier": "standard_gpu", "consent_sha256": sha}, token=tok)
    assert st == 403 and body["error"] == "terms_required"

    st, acc, _ = _req(port, "POST", "/v1/auth/accept-terms", {}, token=tok)
    assert st == 200 and acc["user"]["terms_accepted"] is True

    # 0 credits -> 402 Paywall with unified packs
    st, pay, _ = _req(port, "POST", "/v1/live/start", {"tier": "standard_gpu", "consent_sha256": sha}, token=tok)
    assert st == 402 and pay["error"] == "insufficient_credits" and len(pay["packs"]) == 3


def test_stripe_webhook_idempotent_replay_protection_and_metering(central):
    _, port, _ = central
    st, reg, _ = _req(port, "POST", "/v1/auth/google", {"demo_google": True, "email": "bob@example.com", "display_name": "Bob"})
    assert st == 200
    tok = reg["token"]
    _req(port, "POST", "/v1/auth/accept-terms", {}, token=tok)

    st, chk, _ = _req(port, "POST", "/v1/billing/checkout", {"pack_id": "fusion_30m", "method": "stripe"}, token=tok)
    assert st == 200 and chk["mode"] == "sandbox"
    tx_id = chk["transaction_id"]

    # Stale Stripe webhook timestamp (> 300s) rejected
    old_ts = str(int(time.time()) - 600)
    ev = json.dumps({"id": "evt_1", "type": "checkout.session.completed", "data": {"object": {"client_reference_id": tx_id}}}).encode("utf-8")
    old_sig = hmac.new(b"whsec_test_secret", f"{old_ts}.".encode("utf-8") + ev, hashlib.sha256).hexdigest()
    assert verify_stripe_signature(ev, f"t={old_ts},v1={old_sig}", "whsec_test_secret") is False

    # Valid fresh Stripe webhook credits once; duplicate event_id is deduplicated
    ts = str(int(time.time()))
    sig = hmac.new(b"whsec_test_secret", f"{ts}.".encode("utf-8") + ev, hashlib.sha256).hexdigest()
    assert verify_stripe_signature(ev, f"t={ts},v1={sig}", "whsec_test_secret") is True

    assert _req(port, "POST", "/v1/billing/webhook/stripe", ev, headers={"Stripe-Signature": f"t={ts},v1=deadbeef"})[0] == 400
    st1, b1, _ = _req(port, "POST", "/v1/billing/webhook/stripe", ev, headers={"Stripe-Signature": f"t={ts},v1={sig}"})
    st2, b2, _ = _req(port, "POST", "/v1/billing/webhook/stripe", ev, headers={"Stripe-Signature": f"t={ts},v1={sig}"})
    assert st1 == 200 and b1["duplicate"] is False
    assert st2 == 200 and b2["duplicate"] is True

    _, wallet, _ = _req(port, "GET", "/v1/billing/wallet", token=tok)
    assert wallet["credits"] == 1800

    # Start standard_gpu session -> returns signed session_ticket, NEVER raw gpu_pool_token
    assert _req(port, "POST", "/v1/live/start", {"tier": "standard_gpu", "consent_sha256": "bad"}, token=tok)[0] == 400
    st, live, _ = _req(port, "POST", "/v1/live/start", {"tier": "standard_gpu", "mode": "character", "consent_sha256": "b" * 64}, token=tok)
    assert st == 200 and live["provider"] == "cloud_gpu"
    assert "pod_token" not in live["connection"]
    ticket = live["connection"]["session_ticket"]
    claims = verify_session_ticket(ticket, "pod_tok_123")
    assert claims is not None and claims["sid"] == live["session_id"]

    # Second concurrent paid session rejected (409)
    st_dup, dup_body, _ = _req(port, "POST", "/v1/live/start", {"tier": "standard_gpu", "consent_sha256": "b" * 64}, token=tok)
    assert st_dup == 409 and dup_body["error"] == "active_session_exists"

    sid = live["session_id"]
    # Heartbeat at 30s (10 cr/min => 5 credits)
    st, hb, _ = _req(port, "POST", "/v1/live/heartbeat", {"session_id": sid, "cumulative_seconds": 30}, token=tok)
    assert st == 200 and hb["credits_debited"] == 5 and hb["credits_balance"] == 1795 and hb["exhausted"] is False

    st, stop, _ = _req(port, "POST", "/v1/live/stop", {"session_id": sid, "cumulative_seconds": 60}, token=tok)
    assert st == 200 and stop["stopped"] is True and stop["credits_debited"] == 10 and stop["credits_balance"] == 1790


def test_security_hardening_google_auth_cors_ratelimit_and_failclosed(monkeypatch):
    # Fail-closed defaults outside demo mode
    monkeypatch.delenv("REALX_DEMO_MODE", raising=False)
    monkeypatch.delenv("REALX_JWT_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        create_central_server(port=0, db_path=":memory:")

    monkeypatch.setenv("REALX_ENV", "production")
    with pytest.raises(RuntimeError):
        create_central_server(port=0, db_path=":memory:", jwt_secret="prod-jwt-secret-0123456789abcdef", demo_mode=True)
    monkeypatch.delenv("REALX_ENV", raising=False)

    def fake_google_verifier(tok: str):
        if tok == "good_tok_alice":
            return {"email": "alice@example.com", "sub": "sub_alice", "name": "Alice"}
        if tok == "good_tok_carol":
            return {"email": "carol@example.com", "sub": "sub_carol", "name": "Carol"}
        return None

    srv, store = create_central_server(
        host="127.0.0.1",
        port=0,
        db_path=":memory:",
        jwt_secret="prod-jwt-secret-0123456789abcdef",
        google_verifier=fake_google_verifier,
        demo_mode=False,
        auth_rate_limit=6,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    port = srv.server_address[1]
    try:
        # CORS prefix bypass blocked; exact loopback allowed with Vary: Origin
        st, _, hdrs = _req(port, "GET", "/v1/health", headers={"Origin": "http://localhost.evil.com"})
        assert st == 200 and "access-control-allow-origin" not in hdrs and hdrs.get("vary") == "Origin"
        st, _, hdrs2 = _req(port, "GET", "/v1/health", headers={"Origin": "http://127.0.0.1:8765"})
        assert st == 200 and hdrs2.get("access-control-allow-origin") == "http://127.0.0.1:8765"

        # Signup Alice with password -> Google OAuth for alice@example.com cannot take over her password account (409)
        st, reg, _ = _req(port, "POST", "/v1/auth/signup", {"email": "alice@example.com", "password": "strongpassword1"})
        assert st == 201
        tok_alice = reg["token"]
        assert _req(port, "POST", "/v1/auth/google", {"email": "alice@example.com"})[0] == 400
        assert _req(port, "POST", "/v1/auth/google", {"id_token": "bad_tok"})[0] == 401
        assert _req(port, "POST", "/v1/auth/google", {"id_token": "good_tok_alice"})[0] == 409

        # Verified Google signup for Carol works; demo-complete & mobile_money fail closed
        st, g_carol, _ = _req(port, "POST", "/v1/auth/google", {"id_token": "good_tok_carol"})
        assert st == 200
        tok_carol = g_carol["token"]
        assert _req(port, "POST", "/v1/billing/demo-complete", {"transaction_id": "tx_1"}, token=tok_carol)[0] == 403
        assert _req(port, "POST", "/v1/billing/checkout", {"pack_id": "starter_30m", "method": "mobile_money"}, token=tok_carol)[0] == 501

        # Rate limiter triggers 429 on /v1/auth/*
        statuses = [_req(port, "POST", "/v1/auth/login", {"email": "alice@example.com", "password": "wrong"})[0] for _ in range(3)]
        assert 429 in statuses
    finally:
        srv.shutdown()
        srv.server_close()
        store.close()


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
