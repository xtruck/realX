"""realX Cloud GPU Worker on Modal (PersonaLive Apache-2.0 + Real-ESRGAN 4x).

Deploy or test on your own Modal account (billed by the second; auto-scales to zero):
    1. pip install modal
    2. modal setup
    3. modal serve cloud_gpu/modal_app.py

Copy the printed HTTPS URL and REALX_CLOUD_TOKEN into realX (/cloud).
"""

from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

import modal

APP_NAME = "realx-cloud-gpu"
GPU_TYPE = os.environ.get("REALX_MODAL_GPU", "L4")  # 24 GB VRAM, ~$0.80/h (~$0.20 per 15 min)
CLOUD_TOKEN = os.environ.get("REALX_CLOUD_TOKEN") or "realx-modal-" + secrets.token_urlsafe(18)

app = modal.App(APP_NAME)
weights_vol = modal.Volume.from_name("realx-personalive-weights", create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("git", "git-lfs", "curl", "ffmpeg", "libgl1", "libglib2.0-0")
    .run_commands(
        "pip install --no-cache-dir torch==2.1.0 torchvision==0.16.0 --index-url https://download.pytorch.org/whl/cu121",
        "git clone --depth 1 https://github.com/GVCLab/PersonaLive.git /workspace/engines/PersonaLive",
        "sed -i 's/mediapipe==0.10.11/mediapipe==0.10.21/g' /workspace/engines/PersonaLive/requirements_base.txt && pip install --no-cache-dir -r /workspace/engines/PersonaLive/requirements_base.txt",
        "pip install --no-cache-dir 'fastapi>=0.115.0' 'uvicorn[standard]>=0.32.0' 'websockets>=13.0' 'python-multipart>=0.0.12' 'pydantic>=2.9.0' 'opencv-python-headless>=4.9.0' 'numpy>=1.26.0,<2.0' 'Pillow>=10.0.0' 'huggingface_hub>=0.25.0' 'spandrel>=0.4.1'",  # quoted: an unquoted >= is a shell redirect
        "mkdir -p /workspace/weights/upscaler",
        "curl -fL --retry 3 https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth -o /workspace/weights/upscaler/realesr-general-x4v3.pth",
    )
    .add_local_dir(str(Path(__file__).resolve().parent), remote_path="/workspace/realX/cloud_gpu")
)


def _ensure_personalive_weights() -> None:
    """Download PersonaLive checkpoints once into the persistent Modal Volume."""
    import subprocess

    target = Path("/workspace/engines/PersonaLive/pretrained_weights")
    cached = Path("/vol/pretrained_weights")
    cached.mkdir(parents=True, exist_ok=True)
    if target.exists() and not target.is_symlink():
        import shutil
        shutil.rmtree(target)
    if not target.exists():
        target.symlink_to(cached)

    marker = cached / ".downloaded_ok"
    if not marker.exists():
        subprocess.run(
            [sys.executable, "tools/download_weights.py"],
            cwd="/workspace/engines/PersonaLive",
            check=True,
        )
        marker.write_text("ok\n", encoding="utf-8")
        weights_vol.commit()


@app.function(
    image=image,
    gpu=GPU_TYPE,
    volumes={"/vol": weights_vol},
    scaledown_window=180,
    timeout=3600,
    max_containers=1,
    env={
        "REALX_CLOUD_ENGINE": "personalive",
        "REALX_CLOUD_RES": "1080p",
        "REALX_CLOUD_UPSCALER": "auto",
        "REALX_CLOUD_TOKEN": CLOUD_TOKEN,
        "PERSONALIVE_DIR": "/workspace/engines/PersonaLive",
        "REALX_UPSCALER_PATH": "/workspace/weights/upscaler/realesr-general-x4v3.pth",
    },
)
@modal.asgi_app()
def web():
    if "/workspace/realX/cloud_gpu" not in sys.path:
        sys.path.insert(0, "/workspace/realX/cloud_gpu")
    _ensure_personalive_weights()
    from server import create_app

    tok = os.environ["REALX_CLOUD_TOKEN"]
    print("=" * 72, flush=True)
    print(f"realX Modal GPU Ready (GPU={GPU_TYPE}, Engine=personalive)", flush=True)
    print(f"REALX_CLOUD_TOKEN={tok}", flush=True)
    print("=" * 72, flush=True)
    return create_app(token=tok, engine_id="personalive", resolution="1080p", upscaler="auto")
