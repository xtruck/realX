"""Vidu video-generation API backend (https://api.vidu.com/ent/v2/*).

Supports asynchronous clip generation (`img2video` and `reference2video`) and task
polling (`GET /ent/v2/tasks/{id}/creations`) using Vidu's `Authorization: Token <key>`
scheme. API keys are never persisted or logged, `REALX_OFFLINE=1` blocks outbound
calls, and every real-person image submission in `server.py` is gated by a signed
`FaceMeshConsent` record matching the image's SHA-256.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Callable

VIDU_BASE_URL = "https://api.vidu.com"
VALID_MODES = ("img2video", "reference2video")
VALID_RESOLUTIONS = ("360p", "540p", "720p", "1080p")
DEFAULT_MODEL = "viduq3-turbo"
MODELS = (
    {"id": "viduq3-turbo", "label": "Vidu Q3 Turbo (Fast)"},
    {"id": "viduq4-preview", "label": "Vidu Q4 Preview"},
    {"id": "viduq2-pro", "label": "Vidu Q2 Pro"},
    {"id": "viduq2-turbo", "label": "Vidu Q2 Turbo"},
)
_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_DATA_URI_RE = re.compile(r"^data:image/(png|jpeg|jpg|webp);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)
MAX_IMAGE_BYTES = 4 * 1024 * 1024


def _offline_active() -> bool:
    return os.environ.get("REALX_OFFLINE", "").strip().lower() in ("1", "true", "yes", "on")


def resolve_api_key(api_key: str | None = None) -> str:
    """Resolve Vidu API key from request or VIDU_API_KEY env var (never logged/saved)."""
    key = (api_key or os.environ.get("VIDU_API_KEY") or "").strip()
    if not (8 <= len(key) <= 256):
        raise ValueError("valid Vidu API key required (paste key or set VIDU_API_KEY)")
    return key


def decode_and_hash_image_data_uri(data_uri: str) -> tuple[str, str]:
    """Validate an image data URI and return (clean_data_uri, sha256_hex_of_raw_bytes)."""
    if not isinstance(data_uri, str):
        raise ValueError("image_data_uri must be a data:image/...;base64,... string")
    m = _DATA_URI_RE.match(data_uri.strip())
    if not m:
        raise ValueError("image_data_uri must be a valid base64 PNG, JPEG, or WebP data URI")
    mime_ext = m.group(1).lower()
    if mime_ext == "jpg":
        mime_ext = "jpeg"
    b64_clean = re.sub(r"\s+", "", m.group(2))
    try:
        raw = base64.b64decode(b64_clean, validate=True)
    except Exception as exc:
        raise ValueError("invalid base64 image data") from exc
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError(f"image size must be between 1 byte and {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
    sha = hashlib.sha256(raw).hexdigest()
    return f"data:image/{mime_ext};base64,{b64_clean}", sha


def status_doc() -> dict[str, Any]:
    return {
        "provider": "vidu",
        "base_url": VIDU_BASE_URL,
        "env_key_configured": bool((os.environ.get("VIDU_API_KEY") or "").strip()),
        "offline": _offline_active(),
        "modes": list(VALID_MODES),
        "resolutions": list(VALID_RESOLUTIONS),
        "default_model": DEFAULT_MODEL,
        "models": list(MODELS),
        "realtime": False,
        "note": "Vidu is an asynchronous video-clip generation API (not a real-time webcam stream).",
    }


def _default_http(method: str, url: str, headers: dict[str, str], payload: dict[str, Any] | None) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:240]
        raise ValueError(f"Vidu API HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"Vidu API unreachable: {exc.reason}") from exc


def submit_generation(
    *,
    api_key: str | None = None,
    mode: str = "reference2video",
    model: str = DEFAULT_MODEL,
    image_data_uri: str,
    prompt: str = "",
    duration: int = 5,
    resolution: str = "720p",
    http_fn: Callable[[str, str, dict[str, str], dict[str, Any] | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Submit an async Vidu `img2video` or `reference2video` job and return its task_id."""
    if _offline_active():
        raise ValueError("REALX_OFFLINE is enabled; outbound Vidu API calls are disabled")
    key = resolve_api_key(api_key)
    if mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {VALID_MODES}")
    if not isinstance(model, str) or not _MODEL_RE.match(model.strip()):
        raise ValueError("invalid Vidu model name")
    if resolution not in VALID_RESOLUTIONS:
        raise ValueError(f"resolution must be one of {VALID_RESOLUTIONS}")
    if isinstance(duration, bool) or not isinstance(duration, int) or not (1 <= duration <= 16):
        raise ValueError("duration must be an integer between 1 and 16 seconds")
    if not isinstance(prompt, str) or len(prompt) > 2000:
        raise ValueError("prompt must be a string up to 2000 characters")

    clean_uri, sha = decode_and_hash_image_data_uri(image_data_uri)
    payload: dict[str, Any] = {
        "model": model.strip(),
        "images": [clean_uri],
        "prompt": prompt.strip() or "Natural subtle motion keeping exact identity and lighting.",
        "duration": duration,
        "resolution": resolution,
    }
    headers = {
        "Authorization": f"Token {key}",
        "Content-Type": "application/json",
    }
    url = f"{VIDU_BASE_URL}/ent/v2/{mode}"
    sender = http_fn or _default_http
    data = sender("POST", url, headers, payload)
    task_id = data.get("task_id") or data.get("id")
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
        raise ValueError(f"Vidu API did not return a valid task_id: {str(data)[:160]}")
    return {
        "provider": "vidu",
        "task_id": task_id,
        "state": str(data.get("state") or data.get("task_status") or "created"),
        "mode": mode,
        "model": model.strip(),
        "resolution": resolution,
        "duration": duration,
        "image_sha256": sha,
    }


def poll_task(
    *,
    api_key: str | None = None,
    task_id: str,
    http_fn: Callable[[str, str, dict[str, str], dict[str, Any] | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Poll `GET /ent/v2/tasks/{id}/creations` and return normalized status and output URLs."""
    if _offline_active():
        raise ValueError("REALX_OFFLINE is enabled; outbound Vidu API calls are disabled")
    key = resolve_api_key(api_key)
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id.strip()):
        raise ValueError("valid Vidu task_id required")
    clean_id = task_id.strip()
    headers = {
        "Authorization": f"Token {key}",
        "Content-Type": "application/json",
    }
    url = f"{VIDU_BASE_URL}/ent/v2/tasks/{clean_id}/creations"
    sender = http_fn or _default_http
    data = sender("GET", url, headers, None)
    state = str(data.get("state") or data.get("task_status") or "unknown")
    creations = data.get("creations")
    if not isinstance(creations, list):
        creations = []
    safe_creations = []
    for item in creations[:8]:
        if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"].startswith("https://"):
            safe_creations.append({
                "id": str(item.get("id") or ""),
                "url": item["url"],
                "cover_url": item["cover_url"] if isinstance(item.get("cover_url"), str) and item["cover_url"].startswith("https://") else "",
            })
    return {
        "provider": "vidu",
        "task_id": clean_id,
        "state": state,
        "creations": safe_creations,
        "err_code": str(data.get("err_code") or ""),
    }
