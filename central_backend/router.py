"""Hidden provider provisioning (Vidu Realtime + Cloud GPU Pool) and per-second credit metering."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any

from central_backend.billing import TIER_RATES, UNIFIED_PACKS
from central_backend.db import CentralStore

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class PolicyError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = extra or {}


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64u(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def issue_session_ticket(session_id: str, user_id: str, pool_secret: str, ttl_seconds: int = 3600) -> str:
    """Issue a short-lived, session-scoped HMAC ticket instead of leaking the raw pool secret."""
    payload = _b64u(
        json.dumps(
            {"sid": session_id, "uid": user_id, "exp": int(time.time()) + ttl_seconds},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    sig = _b64u(hmac.new(pool_secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest())
    return f"rxt1.{payload}.{sig}"


def verify_session_ticket(ticket: str, pool_secret: str) -> dict[str, Any] | None:
    try:
        prefix, payload, sig = ticket.split(".", 2)
        if prefix != "rxt1":
            return None
        expected = _b64u(hmac.new(pool_secret.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        claims = json.loads(_unb64u(payload).decode("utf-8"))
        if int(claims.get("exp", 0)) <= int(time.time()):
            return None
        return claims if isinstance(claims, dict) else None
    except Exception:
        return None


def provision_session(
    store: CentralStore,
    *,
    user: dict[str, Any],
    tier: str,
    mode: str,
    consent_sha256: str,
    vidu_api_key: str = "",
    gpu_pool_url: str = "",
    gpu_pool_token: str = "",
    demo_mode: bool = False,
) -> dict[str, Any]:
    if not user.get("terms_accepted_at"):
        raise PolicyError(403, "terms_required", "Accept the terms and responsible-use policy before starting a live session.")
    if tier not in TIER_RATES:
        raise PolicyError(400, "invalid_tier", "Unknown quality tier.")
    if not isinstance(consent_sha256, str) or not _SHA256_RE.match(consent_sha256):
        raise PolicyError(400, "consent_required", "A valid 64-char SHA-256 photo consent hash is required.")

    rate = TIER_RATES[tier]
    if tier == "local_free":
        provider = "local_webgl"
        connection: dict[str, Any] = {"transport": "local"}
    elif tier == "standard_gpu":
        if gpu_pool_url and gpu_pool_token:
            provider = "cloud_gpu"
            connection = {"transport": "wss_gpu", "pod_url": gpu_pool_url}
        elif demo_mode:
            provider = "sandbox_gpu"
            connection = {"transport": "sandbox", "note": "Sandbox Cloud GPU (set REALX_GPU_POOL_URL & REALX_GPU_POOL_TOKEN for live pod)"}
        else:
            raise PolicyError(503, "gpu_unavailable", "No Cloud GPU worker is currently available.")
    else:  # fusion_vidu
        if not demo_mode:
            raise PolicyError(
                501,
                "vidu_realtime_media_not_ready",
                "Pro Fusion (Vidu Realtime media) n'est pas encore activé en production ; utilisez Standard HD (Cloud GPU).",
            )
        provider = "sandbox_fusion"
        connection = {"transport": "sandbox", "note": "Sandbox Pro Fusion (media transport pending)"}

    sess, balance, err = store.start_session_atomic(
        user_id=user["id"],
        tier=tier,
        mode=mode or "character",
        provider=provider,
        consent_sha256=consent_sha256,
        min_credits=rate["min_credits"],
    )
    if err == "insufficient_credits":
        raise PolicyError(
            402,
            "insufficient_credits",
            f"Solde insuffisant ({balance} crédits). Minimum requis : {rate['min_credits']} crédits.",
            {"balance": balance, "required": rate["min_credits"], "packs": list(UNIFIED_PACKS.values())},
        )
    if err == "active_session_exists" or sess is None:
        raise PolicyError(409, "active_session_exists", "Une session payante est déjà active pour ce compte.")

    if provider == "cloud_gpu":
        connection["session_ticket"] = issue_session_ticket(sess["id"], user["id"], gpu_pool_token)

    return {
        "session_id": sess["id"],
        "tier": tier,
        "provider": provider,
        "credits_per_min": rate["credits_per_min"],
        "balance": balance,
        "connection": connection,
    }


def bill_heartbeat(
    store: CentralStore,
    *,
    user_id: str,
    session_id: str,
    cumulative_seconds: int,
    stop: bool = False,
) -> dict[str, Any]:
    sess = store.get_session(session_id)
    if not sess or sess["user_id"] != user_id:
        raise PolicyError(404, "session_not_found", "Live session not found.")
    rate_per_min = TIER_RATES.get(sess["tier"], TIER_RATES["local_free"])["credits_per_min"]
    res = store.bill_session_atomic(
        user_id=user_id,
        session_id=session_id,
        cumulative_seconds=cumulative_seconds,
        rate_per_min=rate_per_min,
        stop=stop,
    )
    if res is None:
        raise PolicyError(404, "session_not_found", "Live session not found.")
    return res
