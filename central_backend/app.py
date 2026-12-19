"""Zero-dependency HTTP/JSON server for the realX Central SaaS Backend."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from central_backend.billing import UNIFIED_PACKS, create_checkout, verify_stripe_signature
from central_backend.db import CentralStore, verify_password
from central_backend.router import PolicyError, bill_heartbeat, provision_session


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64u(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def issue_jwt(user_id: str, secret: str, ttl_seconds: int = 86400 * 7) -> str:
    header = _b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64u(json.dumps({"sub": user_id, "exp": int(time.time()) + ttl_seconds}, separators=(",", ":")).encode("utf-8"))
    signing = f"{header}.{payload}".encode("ascii")
    sig = _b64u(hmac.new(secret.encode("utf-8"), signing, hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def verify_jwt(token: str, secret: str) -> str | None:
    try:
        header, payload, sig = token.split(".", 2)
        signing = f"{header}.{payload}".encode("ascii")
        expected = _b64u(hmac.new(secret.encode("utf-8"), signing, hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        claims = json.loads(_unb64u(payload).decode("utf-8"))
        if int(claims.get("exp", 0)) < int(time.time()):
            return None
        sub = claims.get("sub")
        return str(sub) if isinstance(sub, str) and sub else None
    except Exception:
        return None


def _public_user(user: dict[str, Any], balance: int) -> dict[str, Any]:
    return {
        "id": user["id"],
        "email": user["email"],
        "display_name": user["display_name"],
        "terms_accepted": bool(user.get("terms_accepted_at")),
        "credits": balance,
    }


def create_central_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
    db_path: str | None = None,
    jwt_secret: str | None = None,
    stripe_secret: str | None = None,
    stripe_webhook_secret: str | None = None,
    vidu_api_key: str | None = None,
    gpu_pool_url: str | None = None,
    gpu_pool_token: str | None = None,
    demo_mode: bool | None = None,
) -> tuple[ThreadingHTTPServer, CentralStore]:
    store = CentralStore(db_path=db_path)
    secret = jwt_secret or os.environ.get("REALX_JWT_SECRET") or secrets.token_urlsafe(32)
    s_secret = stripe_secret if stripe_secret is not None else os.environ.get("STRIPE_SECRET_KEY", "")
    s_wh = stripe_webhook_secret if stripe_webhook_secret is not None else os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    v_key = vidu_api_key if vidu_api_key is not None else os.environ.get("VIDU_API_KEY", "")
    g_url = gpu_pool_url if gpu_pool_url is not None else os.environ.get("REALX_GPU_POOL_URL", "")
    g_tok = gpu_pool_token if gpu_pool_token is not None else os.environ.get("REALX_GPU_POOL_TOKEN", "")
    is_demo = (not (s_secret or v_key or g_url)) if demo_mode is None else demo_mode

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def _cors(self) -> None:
            origin = self.headers.get("Origin") or ""
            if origin.startswith(("http://127.0.0.1:", "http://localhost:", "http://127.0.0.1", "http://localhost")):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self, limit: int = 64 * 1024) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0 or n > limit:
                raise ValueError("request_too_large")
            return self.rfile.read(n) if n > 0 else b""

        def _json(self) -> dict[str, Any]:
            raw = self._read_body()
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(data, dict):
                raise ValueError("json_object_expected")
            return data

        def _auth_user(self) -> dict[str, Any] | None:
            auth = self.headers.get("Authorization") or ""
            if not auth.lower().startswith("bearer "):
                return None
            uid = verify_jwt(auth[7:].strip(), secret)
            if not uid:
                return None
            return store.get_user_by_id(uid)

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/v1/health":
                return self._send(200, {"ok": True, "demo_mode": is_demo})
            if path == "/v1/billing/packs":
                return self._send(200, {"packs": list(UNIFIED_PACKS.values()), "demo_mode": is_demo})
            user = self._auth_user()
            if not user:
                return self._send(401, {"error": "unauthorized"})
            if path == "/v1/auth/me":
                return self._send(200, {"user": _public_user(user, store.get_balance(user["id"]))})
            if path == "/v1/billing/wallet":
                return self._send(
                    200,
                    {"credits": store.get_balance(user["id"]), "transactions": store.list_transactions(user["id"])},
                )
            return self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                if path == "/v1/billing/webhook/stripe":
                    raw = self._read_body(256 * 1024)
                    sig = self.headers.get("Stripe-Signature") or ""
                    if not verify_stripe_signature(raw, sig, s_wh):
                        return self._send(400, {"error": "invalid_signature"})
                    event = json.loads(raw.decode("utf-8"))
                    if event.get("type") == "checkout.session.completed":
                        obj = (event.get("data") or {}).get("object") or {}
                        ref = obj.get("client_reference_id") or obj.get("id")
                        if ref:
                            store.complete_transaction(str(ref))
                    return self._send(200, {"received": True})

                body = self._json()
                if path == "/v1/auth/signup":
                    email = str(body.get("email") or "").strip().lower()
                    password = str(body.get("password") or "")
                    name = str(body.get("display_name") or "").strip()
                    if "@" not in email or len(password) < 6:
                        return self._send(400, {"error": "invalid_credentials_format"})
                    user = store.create_user(email=email, display_name=name, password=password)
                    token = issue_jwt(user["id"], secret)
                    return self._send(201, {"token": token, "user": _public_user(user, 0)})

                if path == "/v1/auth/login":
                    email = str(body.get("email") or "").strip().lower()
                    password = str(body.get("password") or "")
                    user = store.get_user_by_email(email)
                    if not user or not verify_password(password, user["password_hash"]):
                        return self._send(401, {"error": "invalid_email_or_password"})
                    token = issue_jwt(user["id"], secret)
                    return self._send(200, {"token": token, "user": _public_user(user, store.get_balance(user["id"]))})

                if path == "/v1/auth/google":
                    email = str(body.get("email") or "").strip().lower()
                    name = str(body.get("display_name") or "Google User").strip()
                    sub = str(body.get("google_sub") or email).strip()
                    if "@" not in email:
                        return self._send(400, {"error": "invalid_google_email"})
                    user = store.get_user_by_email(email)
                    if not user:
                        user = store.create_user(email=email, display_name=name, google_sub=sub)
                    token = issue_jwt(user["id"], secret)
                    return self._send(200, {"token": token, "user": _public_user(user, store.get_balance(user["id"]))})

                user = self._auth_user()
                if not user:
                    return self._send(401, {"error": "unauthorized"})

                if path == "/v1/auth/accept-terms":
                    updated = store.accept_terms(user["id"])
                    return self._send(200, {"user": _public_user(updated, store.get_balance(user["id"]))})

                if path == "/v1/billing/checkout":
                    res = create_checkout(
                        store,
                        user_id=user["id"],
                        pack_id=str(body.get("pack_id") or ""),
                        method=str(body.get("method") or "stripe"),
                        stripe_secret=s_secret,
                        demo_mode=is_demo,
                    )
                    return self._send(200, res)

                if path == "/v1/billing/demo-complete":
                    if not is_demo:
                        return self._send(403, {"error": "demo_disabled"})
                    tx = store.complete_transaction(str(body.get("transaction_id") or ""))
                    if not tx or tx["user_id"] != user["id"]:
                        return self._send(404, {"error": "transaction_not_found"})
                    return self._send(200, {"ok": True, "credits": store.get_balance(user["id"]), "transaction": tx})

                if path == "/v1/live/start":
                    res = provision_session(
                        store,
                        user=user,
                        tier=str(body.get("tier") or "standard_gpu"),
                        mode=str(body.get("mode") or "character"),
                        consent_sha256=str(body.get("consent_sha256") or ""),
                        vidu_api_key=v_key,
                        gpu_pool_url=g_url,
                        gpu_pool_token=g_tok,
                        demo_mode=is_demo,
                    )
                    return self._send(200, res)

                if path == "/v1/live/heartbeat":
                    res = bill_heartbeat(
                        store,
                        user_id=user["id"],
                        session_id=str(body.get("session_id") or ""),
                        cumulative_seconds=int(body.get("cumulative_seconds") or 0),
                    )
                    return self._send(200, res)

                if path == "/v1/live/stop":
                    sid = str(body.get("session_id") or "")
                    secs = int(body.get("cumulative_seconds") or 0)
                    res = bill_heartbeat(store, user_id=user["id"], session_id=sid, cumulative_seconds=secs)
                    store.update_session_billing(sid, res["seconds_billed"], res["credits_debited"], status="stopped")
                    return self._send(200, {**res, "stopped": True})

                return self._send(404, {"error": "not_found"})
            except PolicyError as exc:
                return self._send(exc.status, {"error": exc.code, "message": str(exc), **exc.extra})
            except ValueError as exc:
                code = str(exc)
                status = 409 if code == "email_already_registered" else 400
                return self._send(status, {"error": code})
            except json.JSONDecodeError:
                return self._send(400, {"error": "invalid_json"})

    server = ThreadingHTTPServer((host, port), Handler)
    return server, store


def main() -> None:
    parser = argparse.ArgumentParser(description="realX Central SaaS Backend")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8780")))
    args = parser.parse_args()
    srv, store = create_central_server(host=args.host, port=args.port)
    print(f"realX Central Backend listening on http://{args.host}:{srv.server_address[1]}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        store.close()
