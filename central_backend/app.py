"""Zero-dependency HTTP/JSON server for the realX Central SaaS Backend."""

from __future__ import annotations

import argparse
import base64
from collections import deque
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from central_backend.billing import UNIFIED_PACKS, create_checkout, verify_stripe_signature
from central_backend.db import CentralStore, verify_password
from central_backend.router import PolicyError, bill_heartbeat, provision_session

_LOG = logging.getLogger("realx.central")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64u(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def issue_jwt(user_id: str, secret: str, ttl_seconds: int = 86400, token_version: int = 1) -> str:
    now = int(time.time())
    header = _b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64u(
        json.dumps(
            {"sub": user_id, "iat": now, "exp": now + ttl_seconds, "ver": token_version},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing = f"{header}.{payload}".encode("ascii")
    sig = _b64u(hmac.new(secret.encode("utf-8"), signing, hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def verify_jwt_claims(token: str, secret: str) -> dict[str, Any] | None:
    try:
        header_b64, payload_b64, sig = token.split(".", 2)
        hdr = json.loads(_unb64u(header_b64).decode("utf-8"))
        if not isinstance(hdr, dict) or hdr.get("alg") != "HS256" or hdr.get("typ") not in (None, "JWT"):
            return None
        signing = f"{header_b64}.{payload_b64}".encode("ascii")
        expected = _b64u(hmac.new(secret.encode("utf-8"), signing, hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        claims = json.loads(_unb64u(payload_b64).decode("utf-8"))
        if not isinstance(claims, dict) or int(claims.get("exp", 0)) <= int(time.time()):
            return None
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            return None
        return claims
    except Exception:
        return None


def verify_jwt(token: str, secret: str) -> str | None:
    claims = verify_jwt_claims(token, secret)
    return str(claims["sub"]) if claims else None


def _verify_google_id_token_online(id_token: str, expected_aud: str) -> dict[str, Any] | None:
    if not id_token or not expected_aud:
        return None
    url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(id_token, safe="")
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            info = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    if info.get("aud") != expected_aud:
        return None
    if info.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        return None
    if str(info.get("email_verified", "")).lower() != "true" and info.get("email_verified") is not True:
        return None
    try:
        if int(info.get("exp", 0)) <= int(time.time()):
            return None
    except (TypeError, ValueError):
        return None
    email = str(info.get("email") or "").strip().lower()
    sub = str(info.get("sub") or "").strip()
    if not _EMAIL_RE.match(email) or not sub:
        return None
    return {"email": email, "sub": sub, "name": str(info.get("name") or email.split("@")[0]).strip()}


class _RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], deque[float]] = {}

    def allow(self, key: str, bucket: str, *, limit: int, window_seconds: float = 60.0) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            q = self._hits.setdefault((bucket, key), deque())
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True


def _public_user(user: dict[str, Any], balance: int) -> dict[str, Any]:
    return {
        "id": user["id"],
        "email": user["email"],
        "display_name": user["display_name"],
        "terms_accepted": bool(user.get("terms_accepted_at")),
        "credits": balance,
    }


def _parse_allowed_cors_origins(raw: str) -> set[str]:
    return {item.strip().rstrip("/") for item in raw.split(",") if item.strip()}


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
    google_client_id: str | None = None,
    google_verifier: Callable[[str], dict[str, Any] | None] | None = None,
    cors_origins: str | None = None,
    demo_mode: bool | None = None,
    auth_rate_limit: int = 20,
) -> tuple[ThreadingHTTPServer, CentralStore]:
    env_mode = os.environ.get("REALX_ENV", "").strip().lower()
    is_demo = (os.environ.get("REALX_DEMO_MODE", "").strip() == "1") if demo_mode is None else bool(demo_mode)
    if env_mode == "production" and is_demo:
        raise RuntimeError("REALX_DEMO_MODE cannot be enabled when REALX_ENV=production")

    raw_secret = jwt_secret if jwt_secret is not None else os.environ.get("REALX_JWT_SECRET", "")
    if not is_demo and len(raw_secret) < 32:
        raise RuntimeError("REALX_JWT_SECRET (>= 32 chars) is required outside demo mode")
    secret = raw_secret or secrets.token_urlsafe(32)

    s_secret = stripe_secret if stripe_secret is not None else os.environ.get("STRIPE_SECRET_KEY", "")
    s_wh = stripe_webhook_secret if stripe_webhook_secret is not None else os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    v_key = vidu_api_key if vidu_api_key is not None else os.environ.get("VIDU_API_KEY", "")
    g_url = gpu_pool_url if gpu_pool_url is not None else os.environ.get("REALX_GPU_POOL_URL", "")
    g_tok = gpu_pool_token if gpu_pool_token is not None else os.environ.get("REALX_GPU_POOL_TOKEN", "")
    g_client_id = google_client_id if google_client_id is not None else os.environ.get("GOOGLE_CLIENT_ID", "")
    allowed_origins = _parse_allowed_cors_origins(
        cors_origins if cors_origins is not None else os.environ.get("REALX_CORS_ORIGINS", "")
    )
    limiter = _RateLimiter()
    store = CentralStore(db_path=db_path)

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            try:
                self.request.settimeout(15.0)
            except Exception:
                pass

        def log_message(self, *args) -> None:
            pass

        def _client_ip(self) -> str:
            return str(self.client_address[0]) if self.client_address else "unknown"

        def _audit_log(self, event: str, status: int, **fields: Any) -> None:
            _LOG.info(json.dumps({"event": event, "status": status, **fields}, separators=(",", ":")))

        def _cors(self) -> None:
            origin = (self.headers.get("Origin") or "").strip()
            self.send_header("Vary", "Origin")
            if not origin:
                return
            parsed = urlparse(origin)
            is_loopback = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
            if is_loopback or origin.rstrip("/") in allowed_origins:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")

        def _send(self, code: int, payload: dict[str, Any], *, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self, limit: int = 64 * 1024) -> bytes:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                n = int(raw_len)
            except ValueError:
                raise ValueError("invalid_content_length") from None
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
            claims = verify_jwt_claims(auth[7:].strip(), secret)
            if not claims:
                return None
            user = store.get_user_by_id(str(claims["sub"]))
            if not user:
                return None
            if int(user.get("token_version", 1)) != int(claims.get("ver", 1)):
                return None
            return user

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            try:
                if path == "/v1/health":
                    ok = store.health_check()
                    return self._send(200 if ok else 503, {"ok": ok, "demo_mode": is_demo})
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
            except Exception as exc:
                self._audit_log("get_error", 500, path=path, error=type(exc).__name__)
                return self._send(500, {"error": "internal_error"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                if path.startswith("/v1/auth/") and not limiter.allow(self._client_ip(), "auth", limit=auth_rate_limit):
                    self._audit_log("rate_limited", 429, path=path)
                    return self._send(429, {"error": "rate_limited"}, extra_headers={"Retry-After": "60"})
                if path.startswith("/v1/billing/") and path != "/v1/billing/webhook/stripe":
                    if not limiter.allow(self._client_ip(), "billing", limit=30):
                        return self._send(429, {"error": "rate_limited"}, extra_headers={"Retry-After": "60"})

                if path == "/v1/billing/webhook/stripe":
                    raw = self._read_body(256 * 1024)
                    sig = self.headers.get("Stripe-Signature") or ""
                    if not verify_stripe_signature(raw, sig, s_wh):
                        self._audit_log("stripe_webhook_invalid", 400)
                        return self._send(400, {"error": "invalid_signature"})
                    event = json.loads(raw.decode("utf-8"))
                    eid = str(event.get("id") or "")
                    ref = ""
                    if event.get("type") == "checkout.session.completed":
                        obj = (event.get("data") or {}).get("object") or {}
                        ref = str(obj.get("client_reference_id") or obj.get("id") or "")
                    dup, tx = store.record_webhook_and_complete(eid or None, ref)
                    self._audit_log("stripe_webhook", 200, event_id=eid, duplicate=dup, credited=bool(tx))
                    return self._send(200, {"received": True, "duplicate": dup})

                body = self._json()
                if path == "/v1/auth/signup":
                    email = str(body.get("email") or "").strip().lower()
                    password = str(body.get("password") or "")
                    name = str(body.get("display_name") or "").strip()
                    if not _EMAIL_RE.match(email) or len(password) < 8:
                        return self._send(400, {"error": "invalid_credentials_format"})
                    user = store.create_user(email=email, display_name=name, password=password)
                    token = issue_jwt(user["id"], secret, token_version=int(user.get("token_version", 1)))
                    self._audit_log("auth_signup", 201, user_id=user["id"])
                    return self._send(201, {"token": token, "user": _public_user(user, 0)})

                if path == "/v1/auth/login":
                    email = str(body.get("email") or "").strip().lower()
                    password = str(body.get("password") or "")
                    user = store.get_user_by_email(email)
                    if not user or not verify_password(password, user["password_hash"]):
                        self._audit_log("auth_login_failed", 401)
                        return self._send(401, {"error": "invalid_email_or_password"})
                    token = issue_jwt(user["id"], secret, token_version=int(user.get("token_version", 1)))
                    self._audit_log("auth_login", 200, user_id=user["id"])
                    return self._send(200, {"token": token, "user": _public_user(user, store.get_balance(user["id"]))})

                if path == "/v1/auth/google":
                    id_token = str(body.get("id_token") or "").strip()
                    info: dict[str, Any] | None = None
                    if id_token:
                        if google_verifier is not None:
                            info = google_verifier(id_token)
                        elif g_client_id:
                            info = _verify_google_id_token_online(id_token, g_client_id)
                        else:
                            return self._send(501, {"error": "google_oauth_not_configured"})
                        if not info:
                            self._audit_log("auth_google_failed", 401)
                            return self._send(401, {"error": "invalid_google_token"})
                    elif is_demo and body.get("demo_google") is True:
                        email = str(body.get("email") or "").strip().lower()
                        if not _EMAIL_RE.match(email):
                            return self._send(400, {"error": "invalid_google_email"})
                        info = {
                            "email": email,
                            "sub": f"demo_{email}",
                            "name": str(body.get("display_name") or email.split("@")[0]).strip(),
                        }
                    else:
                        code = 501 if not (google_verifier or g_client_id or is_demo) else 400
                        err = "google_oauth_not_configured" if code == 501 else "google_id_token_required"
                        return self._send(code, {"error": err})

                    user = store.get_user_by_email(info["email"])
                    if user:
                        if user.get("password_hash") and user.get("google_sub") != info["sub"]:
                            return self._send(409, {"error": "account_exists_use_password"})
                        if user.get("google_sub") and user.get("google_sub") != info["sub"]:
                            return self._send(403, {"error": "google_sub_mismatch"})
                        if not user.get("google_sub"):
                            user = store.link_google_sub(user["id"], info["sub"])
                    else:
                        user = store.create_user(email=info["email"], display_name=info["name"], google_sub=info["sub"])
                    token = issue_jwt(user["id"], secret, token_version=int(user.get("token_version", 1)))
                    self._audit_log("auth_google", 200, user_id=user["id"])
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
                    self._audit_log("billing_checkout", 200, user_id=user["id"], tx_id=res["transaction_id"], mode=res["mode"])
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
                    self._audit_log("live_start", 200, user_id=user["id"], session_id=res["session_id"], provider=res["provider"])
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
                    res = bill_heartbeat(store, user_id=user["id"], session_id=sid, cumulative_seconds=secs, stop=True)
                    self._audit_log("live_stop", 200, user_id=user["id"], session_id=sid, debited=res["credits_debited"])
                    return self._send(200, {**res, "stopped": True})

                return self._send(404, {"error": "not_found"})
            except PolicyError as exc:
                return self._send(exc.status, {"error": exc.code, "message": str(exc), **exc.extra})
            except ValueError as exc:
                code = str(exc)
                status = (
                    409 if code == "email_already_registered"
                    else 501 if code == "mobile_money_not_configured"
                    else 503 if code == "stripe_not_configured"
                    else 502 if code == "payment_provider_error"
                    else 400
                )
                return self._send(status, {"error": code})
            except json.JSONDecodeError:
                return self._send(400, {"error": "invalid_json"})
            except Exception as exc:
                self._audit_log("post_error", 500, path=path, error=type(exc).__name__)
                return self._send(500, {"error": "internal_error"})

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
