"""Cloud GPU rental catalog, cost quoting, and optional BYOK RunPod provisioning.

All network calls are strictly opt-in (when the user submits their own API key),
never log or persist credentials, and are blocked when REALX_OFFLINE=1 is active.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

RUNPOD_GRAPHQL_URL = "https://api.runpod.io/graphql"
RUNPOD_IMAGE = "runpod/pytorch:2.4.0-py3.11-cuda12.4.1-devel-ubuntu22.04"
_POD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


@dataclass(frozen=True)
class GpuTier:
    id: str
    name: str
    vram_gb: int
    hourly_usd: float
    runpod_gpu_id: str
    recommended_engines: tuple[str, ...]
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "vram_gb": self.vram_gb,
            "hourly_usd": self.hourly_usd,
            "runpod_gpu_id": self.runpod_gpu_id,
            "recommended_engines": list(self.recommended_engines),
            "note": self.note,
        }


GPU_CATALOG: dict[str, GpuTier] = {
    "rtx4090-24gb": GpuTier(
        id="rtx4090-24gb",
        name="NVIDIA RTX 4090 (24 GB)",
        vram_gb=24,
        hourly_usd=0.44,
        runpod_gpu_id="NVIDIA GeForce RTX 4090",
        recommended_engines=("personalive", "loopback"),
        note="Best value for PersonaLive (Apache-2.0); ~12 GB VRAM needed.",
    ),
    "h100-80gb": GpuTier(
        id="h100-80gb",
        name="NVIDIA H100 (80 GB)",
        vram_gb=80,
        hourly_usd=1.99,
        runpod_gpu_id="NVIDIA H100 80GB HBM3",
        recommended_engines=("personalive", "editalive", "loopback"),
        note="Verified 4K Real-ESRGAN + highest FPS; required for EditaLive 14B.",
    ),
    "loopback-cpu": GpuTier(
        id="loopback-cpu",
        name="Local Loopback Test (No GPU)",
        vram_gb=0,
        hourly_usd=0.0,
        runpod_gpu_id="",
        recommended_engines=("loopback",),
        note="Free connection, consent, and virtual-camera test on 127.0.0.1.",
    ),
}

CLOUD_ENGINES: dict[str, dict[str, Any]] = {
    "personalive": {
        "id": "personalive",
        "label": "PersonaLive (Apache-2.0)",
        "license": "Apache-2.0",
        "commercial_ok": True,
        "min_vram_gb": 12,
    },
    "editalive": {
        "id": "editalive",
        "label": "EditaLive 14B (Academic Research Only)",
        "license": "Academic Research Only",
        "commercial_ok": False,
        "min_vram_gb": 48,
    },
    "loopback": {
        "id": "loopback",
        "label": "Loopback Test (Zero-GPU)",
        "license": "MIT",
        "commercial_ok": True,
        "min_vram_gb": 0,
    },
}

PROVIDER_LINKS: dict[str, dict[str, str]] = {
    "runpod": {
        "name": "RunPod",
        "deploy_url": "https://www.runpod.io/console/gpu-cloud",
        "billing_url": "https://www.runpod.io/console/user/billing",
        "apikeys_url": "https://www.runpod.io/console/user/settings",
    },
    "vast": {
        "name": "Vast.ai",
        "deploy_url": "https://cloud.vast.ai/",
        "billing_url": "https://cloud.vast.ai/billing/",
        "apikeys_url": "https://cloud.vast.ai/account/",
    },
}


def bootstrap_command(engine_id: str = "personalive") -> str:
    """Return the exact shell command to run inside a fresh rented GPU pod."""
    if engine_id not in CLOUD_ENGINES:
        raise ValueError(f"unknown cloud engine: {engine_id}")
    return (
        "cd /workspace && git clone https://github.com/xtruck/realX.git && "
        f"cd /workspace/realX && bash cloud_gpu/setup_h100.sh --engine {engine_id} && "
        "/workspace/start_h100.sh"
    )


def catalog_doc() -> dict[str, Any]:
    """Return the public catalog of GPU tiers, engines, and provider billing links."""
    return {
        "tiers": [t.to_dict() for t in GPU_CATALOG.values()],
        "engines": list(CLOUD_ENGINES.values()),
        "providers": PROVIDER_LINKS,
        "default_engine": "personalive",
        "default_tier": "rtx4090-24gb",
    }


def quote_rental(tier_id: str, minutes: float, engine_id: str = "personalive") -> dict[str, Any]:
    """Compute a transparent cost estimate for a rented GPU session."""
    if tier_id not in GPU_CATALOG:
        raise ValueError(f"unknown GPU tier: {tier_id}")
    if engine_id not in CLOUD_ENGINES:
        raise ValueError(f"unknown cloud engine: {engine_id}")
    if not isinstance(minutes, (int, float)) or isinstance(minutes, bool) or minutes <= 0 or minutes > 24 * 60:
        raise ValueError("minutes must be between 1 and 1440")
    tier = GPU_CATALOG[tier_id]
    engine = CLOUD_ENGINES[engine_id]
    est_usd = round(tier.hourly_usd * (float(minutes) / 60.0), 2)
    compatible = tier.vram_gb >= engine["min_vram_gb"] or engine_id == "loopback"
    warning = ""
    if not compatible:
        warning = f"{engine['label']} needs ~{engine['min_vram_gb']} GB VRAM; {tier.name} has {tier.vram_gb} GB."
    elif not engine["commercial_ok"]:
        warning = "EditaLive is Academic Research Only. Pick PersonaLive (Apache-2.0) for public or commercial use."
    return {
        "tier": tier.to_dict(),
        "engine": engine,
        "minutes": float(minutes),
        "estimated_usd": est_usd,
        "compatible": compatible,
        "warning": warning,
        "bootstrap_cmd": bootstrap_command(engine_id),
    }


def _offline_active() -> bool:
    return os.environ.get("REALX_OFFLINE", "").strip().lower() in ("1", "true", "yes", "on")


def _academic_ok() -> bool:
    return os.environ.get("REALX_ALLOW_ACADEMIC_ENGINES", "").strip().lower() in ("1", "true", "yes", "on")


def _default_post_json(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        raise ValueError(f"provider HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"provider unreachable: {exc.reason}") from exc


def provision_runpod_pod(
    *,
    api_key: str,
    tier_id: str = "rtx4090-24gb",
    engine_id: str = "personalive",
    pod_name: str = "realx-cloud-gpu",
    post_json: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create an on-demand RunPod GPU pod using the user's own RunPod API key (never stored or logged)."""
    if _offline_active():
        raise ValueError("REALX_OFFLINE is enabled; outbound cloud provisioning is disabled")
    if not isinstance(api_key, str) or not (10 <= len(api_key.strip()) <= 256):
        raise ValueError("valid RunPod API key required")
    if tier_id not in GPU_CATALOG or not GPU_CATALOG[tier_id].runpod_gpu_id:
        raise ValueError("select a rentable GPU tier (rtx4090-24gb or h100-80gb)")
    if engine_id not in CLOUD_ENGINES:
        raise ValueError(f"unknown cloud engine: {engine_id}")

    tier = GPU_CATALOG[tier_id]
    engine = CLOUD_ENGINES[engine_id]
    # Guards that cost real money if they are missing: the server, not only the page, refuses a rental that cannot work
    # (a GPU too small for the engine) or that the licence does not allow (EditaLive is Academic Research Only).
    if tier.vram_gb < engine["min_vram_gb"]:
        raise ValueError(
            f"{engine['label']} needs ~{engine['min_vram_gb']} GB VRAM; {tier.name} has {tier.vram_gb} GB. Nothing was rented."
        )
    if not engine["commercial_ok"] and not _academic_ok():
        raise ValueError(
            "EditaLive is Academic Research Only and is not rented from realX by default. "
            "Use PersonaLive (Apache-2.0), or set REALX_ALLOW_ACADEMIC_ENGINES=1 for private research use. Nothing was rented."
        )
    safe_name = re.sub(r"[^A-Za-z0-9_-]", "-", (pod_name or "realx-cloud-gpu"))[:48] or "realx-cloud-gpu"
    cloud_token = secrets.token_urlsafe(24)
    query = """
    mutation($input: PodFindAndDeployOnDemandInput!) {
      podFindAndDeployOnDemand(input: $input) {
        id
        desiredStatus
        machine { gpuDisplayName }
      }
    }
    """
    variables = {
        "input": {
            "cloudType": "ALL",
            "gpuCount": 1,
            "volumeInGb": 40,
            "containerDiskInGb": 40,
            "minVcpuCount": 4,
            "minMemoryInGb": 24,
            "gpuTypeId": tier.runpod_gpu_id,
            "name": safe_name,
            "imageName": RUNPOD_IMAGE,
            "ports": "8765/http,22/tcp",
            "env": [
                {"key": "REALX_CLOUD_TOKEN", "value": cloud_token},
                {"key": "REALX_CLOUD_ENGINE", "value": engine_id},
            ],
        }
    }
    sender = post_json or _default_post_json
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key.strip()}",
    }
    data = sender(RUNPOD_GRAPHQL_URL, headers, {"query": query, "variables": variables})
    if data.get("errors"):
        msg = data["errors"][0].get("message", "RunPod API error")
        raise ValueError(str(msg)[:200])
    pod = (data.get("data") or {}).get("podFindAndDeployOnDemand") or {}
    pod_id = pod.get("id")
    if not isinstance(pod_id, str) or not _POD_ID_RE.match(pod_id):
        raise ValueError("RunPod did not return a valid pod id")
    return {
        "provider": "runpod",
        "pod_id": pod_id,
        "status": pod.get("desiredStatus") or "RUNNING",
        "gpu": (pod.get("machine") or {}).get("gpuDisplayName") or tier.name,
        "pod_url": f"https://{pod_id}-8765.proxy.runpod.net",
        "cloud_token": cloud_token,
        "bootstrap_cmd": bootstrap_command(engine_id),
    }


def terminate_runpod_pod(
    *,
    api_key: str,
    pod_id: str,
    post_json: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Terminate a RunPod pod so billing stops immediately."""
    if _offline_active():
        raise ValueError("REALX_OFFLINE is enabled; outbound cloud calls are disabled")
    if not isinstance(api_key, str) or not (10 <= len(api_key.strip()) <= 256):
        raise ValueError("valid RunPod API key required")
    if not isinstance(pod_id, str) or not _POD_ID_RE.match(pod_id.strip()):
        raise ValueError("valid pod_id required")
    clean_id = pod_id.strip()
    query = """
    mutation($input: PodTerminateInput!) {
      podTerminate(input: $input)
    }
    """
    sender = post_json or _default_post_json
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key.strip()}",
    }
    data = sender(RUNPOD_GRAPHQL_URL, headers, {"query": query, "variables": {"input": {"podId": clean_id}}})
    if data.get("errors"):
        msg = data["errors"][0].get("message", "RunPod terminate error")
        raise ValueError(str(msg)[:200])
    return {"provider": "runpod", "pod_id": clean_id, "terminated": True}
