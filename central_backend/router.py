"""Hidden provider provisioning (Vidu Realtime + Cloud GPU Pool) and per-second credit metering."""

from __future__ import annotations

import math
import re
import secrets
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
    demo_mode: bool = True,
) -> dict[str, Any]:
    if not user.get("terms_accepted_at"):
        raise PolicyError(403, "terms_required", "Accept the terms and responsible-use policy before starting a live session.")
    if tier not in TIER_RATES:
        raise PolicyError(400, "invalid_tier", "Unknown quality tier.")
    if not isinstance(consent_sha256, str) or not _SHA256_RE.match(consent_sha256):
        raise PolicyError(400, "consent_required", "A valid 64-char SHA-256 photo consent hash is required.")

    rate = TIER_RATES[tier]
    balance = store.get_balance(user["id"])
    if balance < rate["min_credits"]:
        raise PolicyError(
            402,
            "insufficient_credits",
            f"Solde insuffisant ({balance} crédits). Minimum requis : {rate['min_credits']} crédits.",
            {"balance": balance, "required": rate["min_credits"], "packs": list(UNIFIED_PACKS.values())},
        )

    if tier == "local_free":
        provider = "local_webgl"
        connection: dict[str, Any] = {"transport": "local"}
    elif tier == "standard_gpu":
        if gpu_pool_url and gpu_pool_token:
            provider = "cloud_gpu"
            connection = {"transport": "wss_gpu", "pod_url": gpu_pool_url, "pod_token": gpu_pool_token}
        elif demo_mode:
            provider = "sandbox_gpu"
            connection = {"transport": "sandbox", "note": "Sandbox Cloud GPU (set REALX_GPU_POOL_URL & REALX_GPU_POOL_TOKEN for live pod)"}
        else:
            raise PolicyError(503, "gpu_unavailable", "No Cloud GPU worker is currently available.")
    else:  # fusion_vidu
        if vidu_api_key:
            provider = "vidu_realtime"
            connection = {
                "transport": "vidu_ws",
                "live_id": "vidu_" + secrets.token_hex(8),
                "client_secret": secrets.token_urlsafe(24),
                "ws_base": "wss://api.vidu.com",
            }
        elif demo_mode:
            provider = "sandbox_fusion"
            connection = {"transport": "sandbox", "note": "Sandbox Pro Fusion (set VIDU_API_KEY for live Vidu Realtime)"}
        else:
            raise PolicyError(503, "vidu_unavailable", "Vidu Realtime backend is not configured.")

    sess = store.create_session(
        user_id=user["id"],
        tier=tier,
        mode=mode or "character",
        provider=provider,
        consent_sha256=consent_sha256,
    )
    return {
        "session_id": sess["id"],
        "tier": tier,
        "provider": provider,
        "credits_per_min": rate["credits_per_min"],
        "balance": balance,
        "connection": connection,
    }


def bill_heartbeat(store: CentralStore, *, user_id: str, session_id: str, cumulative_seconds: int) -> dict[str, Any]:
    sess = store.get_session(session_id)
    if not sess or sess["user_id"] != user_id:
        raise PolicyError(404, "session_not_found", "Live session not found.")
    if sess["status"] != "active":
        return {
            "session_id": session_id,
            "credits_balance": store.get_balance(user_id),
            "credits_debited": sess["credits_debited"],
            "seconds_billed": sess["seconds_billed"],
            "exhausted": True,
        }

    secs = max(int(sess["seconds_billed"]), max(0, int(cumulative_seconds)))
    rate_per_min = TIER_RATES.get(sess["tier"], TIER_RATES["local_free"])["credits_per_min"]
    target_total_credits = math.ceil((secs / 60.0) * rate_per_min) if rate_per_min > 0 else 0
    delta = max(0, target_total_credits - int(sess["credits_debited"]))
    debited_now, remaining = store.debit_wallet(user_id, delta)
    new_total_debited = int(sess["credits_debited"]) + debited_now
    exhausted = rate_per_min > 0 and remaining <= 0
    store.update_session_billing(
        session_id,
        secs,
        new_total_debited,
        status="stopped" if exhausted else None,
    )
    return {
        "session_id": session_id,
        "credits_balance": remaining,
        "credits_debited": new_total_debited,
        "seconds_billed": secs,
        "exhausted": exhausted,
    }
