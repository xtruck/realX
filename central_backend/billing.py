"""Unified credit packs, Stripe + Mobile Money checkout, and webhook verification."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from central_backend.db import CentralStore

_LOG = logging.getLogger("realx.central.billing")

UNIFIED_PACKS: dict[str, dict[str, Any]] = {
    "starter_30m": {
        "id": "starter_30m",
        "name": "Standard 30 min",
        "subtitle": "Cloud GPU RTX 4090 • 720p/1080p",
        "credits": 300,
        "minutes_estimate": 30,
        "amount_cents": 499,
        "currency": "USD",
        "fcfa": 3000,
        "badge": "Idéal test",
    },
    "fusion_30m": {
        "id": "fusion_30m",
        "name": "Pro Fusion 30 min",
        "subtitle": "Vidu Realtime + Stabilisation GPU",
        "credits": 1800,
        "minutes_estimate": 30,
        "amount_cents": 1799,
        "currency": "USD",
        "fcfa": 11000,
        "badge": "Populaire",
    },
    "creator_2h": {
        "id": "creator_2h",
        "name": "Creator 2h",
        "subtitle": "7 200 crédits unifiés GPU + Vidu",
        "credits": 7200,
        "minutes_estimate": 120,
        "amount_cents": 5999,
        "currency": "USD",
        "fcfa": 36000,
        "badge": "Meilleur prix",
    },
}

TIER_RATES: dict[str, dict[str, Any]] = {
    "local_free": {"id": "local_free", "credits_per_min": 0, "min_credits": 0, "label": "Local (Gratuit)"},
    "standard_gpu": {"id": "standard_gpu", "credits_per_min": 10, "min_credits": 10, "label": "Standard HD (Cloud GPU)"},
    "fusion_vidu": {"id": "fusion_vidu", "credits_per_min": 60, "min_credits": 30, "label": "Pro Fusion (Vidu Realtime + GPU)"},
}


def verify_stripe_signature(
    payload: bytes,
    sig_header: str,
    secret: str,
    *,
    tolerance_seconds: int = 300,
    now: float | None = None,
) -> bool:
    """Verify Stripe's `Stripe-Signature: t=...,v1=...` header with timestamp replay protection."""
    if not payload or not sig_header or not secret:
        return False
    ts = ""
    sigs: list[str] = []
    for part in sig_header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            ts = v
        elif k == "v1":
            sigs.append(v)
    if not ts or not sigs:
        return False
    try:
        ts_int = int(ts)
    except ValueError:
        return False
    cur = int(now if now is not None else time.time())
    if abs(cur - ts_int) > tolerance_seconds:
        return False
    signed = f"{ts}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


def create_checkout(
    store: CentralStore,
    *,
    user_id: str,
    pack_id: str,
    method: str,
    success_url: str | None = None,
    cancel_url: str | None = None,
    stripe_secret: str = "",
    demo_mode: bool = False,
) -> dict[str, Any]:
    pack = UNIFIED_PACKS.get(pack_id)
    if not pack:
        raise ValueError("unknown_pack")
    if method not in ("stripe", "mobile_money"):
        raise ValueError("unsupported_payment_method")

    if not demo_mode:
        if method == "mobile_money":
            raise ValueError("mobile_money_not_configured")
        if method == "stripe" and not stripe_secret:
            raise ValueError("stripe_not_configured")

    s_url = success_url or os.environ.get("REALX_CHECKOUT_SUCCESS_URL", "http://127.0.0.1:8765/app?payment=success")
    c_url = cancel_url or os.environ.get("REALX_CHECKOUT_CANCEL_URL", "http://127.0.0.1:8765/app?payment=cancel")

    tx = store.create_transaction(
        user_id=user_id,
        provider=method,
        pack_id=pack_id,
        credits=pack["credits"],
        amount_cents=pack["amount_cents"],
        currency=pack["currency"],
    )

    if method == "stripe" and stripe_secret and not demo_mode:
        form = urllib.parse.urlencode(
            {
                "mode": "payment",
                "success_url": s_url,
                "cancel_url": c_url,
                "client_reference_id": tx["id"],
                "line_items[0][price_data][currency]": "usd",
                "line_items[0][price_data][product_data][name]": f"realX — {pack['name']}",
                "line_items[0][price_data][unit_amount]": str(pack["amount_cents"]),
                "line_items[0][quantity]": "1",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://api.stripe.com/v1/checkout/sessions",
            data=form,
            headers={"Authorization": f"Bearer {stripe_secret}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            _LOG.warning("stripe checkout request failed for tx=%s: %s", tx["id"], type(exc).__name__)
            raise ValueError("payment_provider_error") from exc
        return {
            "mode": "live",
            "transaction_id": tx["id"],
            "checkout_url": data.get("url"),
            "pack": pack,
        }

    return {
        "mode": "sandbox",
        "transaction_id": tx["id"],
        "demo_confirm_url": "/v1/billing/demo-complete",
        "pack": pack,
    }
