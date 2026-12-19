"""Pluggable NVIDIA H100 neural video-swap engines and true neural 4K upscaler for realX Cloud GPU.

Wired to the exact upstream Python APIs of:
  - GVCLab/EditaLive (`editalive/pipeline/editalive_streaming.py` + `webcam/extractor.py`) — 14B full-body causal streaming
  - GVCLab/PersonaLive (`src/wrapper.py`, Apache-2.0) — fast single-photo portrait/upper-body streaming
  - Real-ESRGAN Compact x4 (`realesr-general-x4v3.pth`, BSD-3-Clause) via `spandrel` in CUDA FP16 — real-time neural 4K
  - LoopbackEngine (zero-GPU) — end-to-end transport, auth, consent, and 4K scaling verification

All reference photos and live frames remain strictly in RAM/VRAM (never written to disk).
Every output frame carries a mandatory burned-in disclosure badge.
"""

from __future__ import annotations

import collections
import contextlib
import functools
import hashlib
import logging
import os
import re
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np

log = logging.getLogger("realx.cloud_gpu.engines")

RESOLUTIONS: dict[str, tuple[int, int]] = {
    "720p": (1280, 720),
    "1080p": (1920, 1080),
    "4k": (3840, 2160),
}
MAX_REFERENCE_BYTES = 16 * 1024 * 1024  # 16 MB
MAX_IMAGE_SIDE = 4096
VALID_ENGINES = ("editalive", "personalive", "loopback")
VALID_UPSCALERS = ("auto", "realesrgan", "lanczos", "none")
_UPSCALER_ALIASES = {"flashvsr": "realesrgan", "neural": "realesrgan"}

_CHDIR_LOCK = threading.Lock()


@contextlib.contextmanager
def _pushd(target: Path):
    """Thread-safe temporary chdir for upstream configs that resolve ./pretrained_weights relative to cwd."""
    with _CHDIR_LOCK:
        prev = os.getcwd()
        os.chdir(str(target))
        try:
            yield
        finally:
            os.chdir(prev)


def check_image_header_dims(raw: bytes, max_side: int = MAX_IMAGE_SIDE) -> tuple[int, int] | None:
    """Inspect PNG, JPEG, or WebP header dimensions before decoding to block decompression bombs."""
    dims: tuple[int, int] | None = None
    if len(raw) >= 24 and raw.startswith(b"\x89PNG\r\n\x1a\n") and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        dims = (w, h)
    elif len(raw) >= 4 and raw[:2] == b"\xff\xd8":
        i = 2
        n = len(raw)
        while i + 4 <= n:
            if raw[i] != 0xFF:
                break
            while i < n and raw[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = raw[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3) and seg_len >= 7:
                h, w = struct.unpack(">HH", raw[i + 3 : i + 7])
                dims = (w, h)
                break
            i += seg_len
    elif len(raw) >= 30 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        chunk = raw[12:16]
        if chunk == b"VP8X" and len(raw) >= 30:
            w = 1 + int.from_bytes(raw[24:27], "little")
            h = 1 + int.from_bytes(raw[27:30], "little")
            dims = (w, h)
        elif chunk == b"VP8 " and len(raw) >= 30 and raw[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", raw[26:30])
            dims = (w & 0x3FFF, h & 0x3FFF)
        elif chunk == b"VP8L" and len(raw) >= 25 and raw[20] == 0x2F:
            bits = struct.unpack("<I", raw[21:25])[0]
            dims = ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)

    if dims is not None:
        w, h = dims
        if w <= 0 or h <= 0 or w > max_side or h > max_side or (w * h) > (max_side * max_side):
            raise ValueError(f"image dimensions exceed {max_side}x{max_side} limit")
    return dims


def _center_crop_resize(img: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """Scale to cover (target_w, target_h) and center-crop without letterboxing."""
    h, w = img.shape[:2]
    scale = max(target_w / max(1, w), target_h / max(1, h))
    nw, nh = max(target_w, int(round(w * scale))), max(target_h, int(round(h * scale)))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    resized = cv2.resize(img, (nw, nh), interpolation=interp)
    y0 = max(0, (nh - target_h) // 2)
    x0 = max(0, (nw - target_w) // 2)
    return resized[y0 : y0 + target_h, x0 : x0 + target_w].copy()


@dataclass(frozen=True)
class GPUInfo:
    available: bool
    name: str
    vram_total_gb: float
    vram_used_gb: float
    cuda_version: str
    compute_capability: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "name": self.name,
            "vram_total_gb": round(self.vram_total_gb, 2),
            "vram_used_gb": round(self.vram_used_gb, 2),
            "cuda_version": self.cuda_version,
            "compute_capability": self.compute_capability,
        }


def probe_gpu() -> GPUInfo:
    """Inspect local CUDA GPU via torch or nvidia-smi without failing on CPU-only machines."""
    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            free_b, total_b = torch.cuda.mem_get_info(0)
            used_gb = (total_b - free_b) / (1024**3)
            major, minor = torch.cuda.get_device_capability(0)
            return GPUInfo(
                available=True,
                name=props.name,
                vram_total_gb=total_b / (1024**3),
                vram_used_gb=used_gb,
                cuda_version=str(torch.version.cuda or "unknown"),
                compute_capability=f"{major}.{minor}",
            )
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used", "--format=csv,noheader,nounits"],
            timeout=3,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if out:
            name, total_mb, used_mb = [p.strip() for p in out.splitlines()[0].split(",")[:3]]
            return GPUInfo(
                available=True,
                name=name,
                vram_total_gb=float(total_mb) / 1024.0,
                vram_used_gb=float(used_mb) / 1024.0,
                cuda_version="nvidia-smi",
            )
    except Exception:
        pass
    return GPUInfo(available=False, name="CPU (no NVIDIA GPU detected)", vram_total_gb=0.0, vram_used_gb=0.0, cuda_version="none")


WATERMARK_TEXT = "AI-GENERATED"


@functools.lru_cache(maxsize=4)
def _watermark_mask(h: int, w: int) -> np.ndarray:
    """A tiled, staggered "AI-GENERATED" text pattern covering the whole frame (255 on the letters); cached per size."""
    mask = np.zeros((h, w), dtype=np.uint8)
    scale = max(0.5, min(2.4, w / 1280.0 * 0.8))
    thickness = max(1, int(round(scale * 1.6)))
    (tw, th), base = cv2.getTextSize(WATERMARK_TEXT, cv2.FONT_HERSHEY_SIMPLEX, scale, thickness)
    step_x, step_y = int(tw * 2.2), int((th + base) * 5)
    for row, y in enumerate(range(th + 10, h, step_y)):
        for x in range(-(step_x // 2) * (row % 2), w, step_x):
            cv2.putText(mask, WATERMARK_TEXT, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, 255, thickness, cv2.LINE_AA)
    return (mask > 96).astype(np.uint8) * 255


def burn_watermark(frame: np.ndarray) -> np.ndarray:
    """Stamp a faint, repeated "AI-GENERATED" pattern over the whole picture, so cropping the badge corner does not remove it.

    Two colour bits are flipped on the letters' pixels (one vectorised OpenCV call), which changes the value by 16 to 48
    whatever the background is, so the pattern shows on dark and bright areas alike and costs a few milliseconds at 4K.
    """
    h, w = frame.shape[:2]
    out = frame.copy()
    cv2.bitwise_xor(frame, (48, 48, 48, 0), dst=out, mask=_watermark_mask(h, w))
    return out


def burn_disclosure_badge(frame: np.ndarray, text: str = "AI-generated virtual face | Cloud GPU") -> np.ndarray:
    """Burn a non-removable semi-transparent disclosure badge into the bottom-left pixels of every frame."""
    h, w = frame.shape[:2]
    scale = max(0.45, min(1.8, w / 1280.0 * 0.65))
    thickness = max(1, int(round(scale * 2.2)))
    (tw, th), baseline = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, thickness)
    pad_x, pad_y = int(round(12 * scale)), int(round(8 * scale))
    x0 = max(8, int(w * 0.015))
    y1 = h - max(8, int(h * 0.02))
    y0 = max(0, y1 - th - baseline - 2 * pad_y)
    x1 = min(w - 1, x0 + tw + 2 * pad_x)
    out = frame.copy()
    roi = out[y0:y1, x0:x1]
    if roi.size > 0:
        dark = np.zeros_like(roi)
        dark[:] = (20, 14, 10)  # dark navy BGR
        cv2.addWeighted(dark, 0.72, roi, 0.28, 0.0, dst=roi)
    cv2.putText(
        out,
        text,
        (x0 + pad_x, y1 - pad_y - baseline // 2),
        cv2.FONT_HERSHEY_SIMPLEX,
        scale,
        (255, 255, 255),
        thickness,
        cv2.LINE_AA,
    )
    return out


class Upscaler:
    """Real-time neural 4K super-resolution via `spandrel` + `realesr-general-x4v3.pth` (FP16 on H100), with Lanczos fallback."""

    DEFAULT_WEIGHT_PATHS = (
        "/workspace/weights/upscaler/realesr-general-x4v3.pth",
        "/workspace/weights/upscaler/RealESRGAN_x4plus.pth",
    )

    def __init__(self, mode: str = "auto", *, model_override: Any = None, scale_override: int = 4) -> None:
        norm = _UPSCALER_ALIASES.get(mode, mode)
        self.mode = norm if norm in VALID_UPSCALERS else "auto"
        self._model: Any = model_override
        self._scale: int = max(1, int(scale_override))
        self._device: Any = None
        self._dtype: Any = None
        self._neural_ready = model_override is not None
        self._detail = "neural override" if model_override is not None else "lanczos"
        if not self._neural_ready:
            self._try_load_neural()

    def _find_weight_file(self) -> Path | None:
        env_path = os.environ.get("REALX_UPSCALER_WEIGHTS", "").strip()
        candidates = [Path(env_path)] if env_path else [Path(p) for p in self.DEFAULT_WEIGHT_PATHS]
        for path in candidates:
            if path.is_file():
                return path
        return None

    def _try_load_neural(self) -> None:
        if self.mode in ("lanczos", "none"):
            return
        weight_path = self._find_weight_file()
        if weight_path is None:
            self._detail = "realesr-general-x4v3.pth not found; using Lanczos"
            return
        try:
            import torch  # type: ignore
            from spandrel import ModelLoader  # type: ignore

            if not torch.cuda.is_available():
                self._detail = "CUDA unavailable for neural 4K; using Lanczos"
                return
            descriptor = ModelLoader().load_from_file(str(weight_path))
            self._scale = max(1, int(getattr(descriptor, "scale", 4)))
            self._device = torch.device("cuda")
            self._dtype = torch.float16
            self._model = descriptor.model.to(device=self._device, dtype=self._dtype).eval()
            self._neural_ready = True
            self._detail = f"spandrel/{weight_path.name} ({self._scale}x FP16 CUDA)"
            log.info("Neural 4K upscaler ready: %s", self._detail)
        except Exception as exc:
            self._neural_ready = False
            self._detail = f"neural upscaler unavailable ({exc}); using Lanczos"
            log.info(self._detail)

    @property
    def active_backend(self) -> str:
        if self.mode == "none":
            return "none"
        if self._neural_ready and self.mode in ("auto", "realesrgan"):
            return "realesrgan_x4_fp16"
        return "lanczos"

    @property
    def detail(self) -> str:
        return self._detail

    def _run_neural(self, frame_bgr: np.ndarray, tw: int, th: int) -> np.ndarray:
        """Run single-frame FP16 super-resolution so 4x output lands directly at or near 4K (3840x2160)."""
        h, w = frame_bgr.shape[:2]
        # Cap pre-SR dimensions so 4x SR targets at most (tw, th) (e.g., 960x540 -> exact 3840x2160 4K!)
        max_in_w = max(64, int(round(tw / self._scale)))
        max_in_h = max(64, int(round(th / self._scale)))
        src = frame_bgr
        if w > max_in_w or h > max_in_h:
            src = _center_crop_resize(frame_bgr, max_in_w, max_in_h)
        rgb = cv2.cvtColor(src, cv2.COLOR_BGR2RGB)
        if self._device is not None:
            import torch  # type: ignore

            inp = torch.from_numpy(np.ascontiguousarray(rgb)).to(device=self._device, dtype=self._dtype)
            inp = inp.permute(2, 0, 1).unsqueeze(0).div_(255.0)
            with torch.inference_mode():
                out = self._model(inp)
            out_u8 = out.squeeze(0).clamp_(0.0, 1.0).mul_(255.0).permute(1, 2, 0).byte().cpu().numpy()
        else:
            # Pure numpy/callable test path for unit verification without CUDA
            inp = rgb.astype(np.float32).transpose(2, 0, 1)[None, ...] / 255.0
            out = self._model(inp)
            out_u8 = np.clip(out[0].transpose(1, 2, 0) * 255.0, 0, 255).astype(np.uint8)
        sr_bgr = cv2.cvtColor(out_u8, cv2.COLOR_RGB2BGR)
        sh, sw = sr_bgr.shape[:2]
        if sw == tw and sh == th:
            return sr_bgr
        return _center_crop_resize(sr_bgr, tw, th)

    def upscale(self, frame: np.ndarray, target_res: str) -> np.ndarray:
        if self.mode == "none" or target_res not in RESOLUTIONS:
            return frame
        tw, th = RESOLUTIONS[target_res]
        h, w = frame.shape[:2]
        if w == tw and h == th:
            return frame
        if self.active_backend == "realesrgan_x4_fp16" and self._model is not None and (tw > w or th > h):
            try:
                return self._run_neural(frame, tw, th)
            except Exception as exc:
                log.warning("Neural 4K upscaler error (%s); falling back to Lanczos", exc)
                self._neural_ready = False
                self._detail = f"fallback lanczos ({exc})"
        return _center_crop_resize(frame, tw, th)


class BaseEngine:
    """Common interface for H100 neural swap backends."""

    engine_id: str = "base"
    display_name: str = "Base"
    license_name: str = "Apache-2.0"

    def __init__(self) -> None:
        self.reference_bgr: np.ndarray | None = None
        self.reference_sha256: str = ""
        self.prompt: str = ""
        self.loaded: bool = False
        self.ready_detail: str = "uninitialized"

    def load(self) -> None:
        self.loaded = True
        self.ready_detail = "ready"

    def set_reference(self, image_bgr: np.ndarray, sha256: str, prompt: str = "") -> None:
        self.reference_bgr = image_bgr.copy()
        self.reference_sha256 = sha256
        self.prompt = (prompt or "").strip()[:300]

    def clear_reference(self) -> None:
        self.reference_bgr = None
        self.reference_sha256 = ""
        self.prompt = ""

    def infer_frame(self, frame_bgr: np.ndarray) -> np.ndarray:
        raise NotImplementedError


class LoopbackEngine(BaseEngine):
    """Zero-GPU real-time loopback engine for verifying WebRTC/WSS transport, auth, consent, and 1080p/4K scaling."""

    engine_id = "loopback"
    display_name = "Loopback Test (Zero-GPU)"
    license_name = "MIT"

    def load(self) -> None:
        self.loaded = True
        self.ready_detail = "loopback active (no GPU required)"

    def infer_frame(self, frame_bgr: np.ndarray) -> np.ndarray:
        out = frame_bgr.copy()
        if self.reference_bgr is not None:
            h, w = out.shape[:2]
            tw = max(64, w // 6)
            rh, rw = self.reference_bgr.shape[:2]
            th = max(48, int(round(tw * (rh / max(1, rw)))))
            if th < h - 24 and tw < w - 24:
                thumb = cv2.resize(self.reference_bgr, (tw, th), interpolation=cv2.INTER_AREA)
                out[14 : 14 + th, w - 14 - tw : w - 14] = thumb
                cv2.rectangle(out, (w - 14 - tw, 14), (w - 14, 14 + th), (246, 130, 59), 2)
        return out


class EditaLiveEngine(BaseEngine):
    """Full-body causal streaming engine wired to the exact GVCLab/EditaLive API (Wan2.2-Animate-14B).

    Exact upstream entrypoints used:
      - `editalive.configs.editalive_14B`
      - `editalive.pipeline.editalive_streaming.EditaLiveStreamingPipeline`
      - `webcam.extractor.OnlineExtractor` (YOLOv10m + ViTPose-H whole-body ONNX)
      - Chunk protocol: 9 frames for chunk 0, 12 frames per subsequent chunk (`session.expected_frames`).
    """

    engine_id = "editalive"
    display_name = "EditaLive Full-Body 14B (H100)"
    license_name = "Academic Research (GVCLab/EditaLive + Wan2.2-Animate)"
    DEFAULT_PROMPT = "Keep exact person, face, hair, body, and outfit from the reference image, photorealistic live video."

    def __init__(self, *, repo_dir: Path | None = None, pipeline_override: Any = None, extractor_override: Any = None) -> None:
        super().__init__()
        self._repo_dir = Path(repo_dir or os.environ.get("REALX_EDITALIVE_DIR", "/workspace/engines/EditaLive"))
        res_env = int(os.environ.get("REALX_EDITALIVE_RES", "480"))
        self._height, self._width = (384, 672) if res_env == 384 else (480, 832)
        self._pipeline: Any = pipeline_override
        self._extractor: Any = extractor_override
        self._session: Any = None
        self._device: Any = None
        self._generator: Any = None
        self._fast_decode: bool = False
        self._in_frames: list[np.ndarray] = []
        self._out_frames: collections.deque[np.ndarray] = collections.deque()
        self._last_frame: np.ndarray | None = None
        self._last_face_crop: np.ndarray | None = None
        if pipeline_override is not None and extractor_override is not None:
            self.loaded = True
            self.ready_detail = f"EditaLive override ready ({self._width}x{self._height})"

    def _validate_weights(self) -> tuple[Path, list[str], Path | None, list[str]]:
        ckpt = self._repo_dir / "weights" / "Wan-Animate"
        lora_dir = self._repo_dir / "weights" / "EditaLive"
        loras = [
            str(lora_dir / "editalive_edit.safetensors"),
            str(lora_dir / "lightx2v.safetensors"),
            str(lora_dir / "editalive_streaming.safetensors"),
        ]
        flash_vaed = self._repo_dir / "weights" / "Flash-VAED" / "Flash_VAED_Wan.pth"
        required = [
            ckpt,
            ckpt / "process_checkpoint" / "det" / "yolov10m.onnx",
            ckpt / "process_checkpoint" / "pose2d" / "vitpose_h_wholebody.onnx",
            *[Path(p) for p in loras],
        ]
        missing = [str(p) for p in required if not p.exists()]
        return ckpt, loras, (flash_vaed if flash_vaed.is_file() else None), missing

    def load(self) -> None:
        if self._pipeline is not None and self._extractor is not None:
            self.loaded = True
            return
        ckpt, loras, flash_vaed, missing = self._validate_weights()
        if missing:
            self.loaded = False
            self.ready_detail = f"Missing EditaLive weights ({len(missing)} items, e.g. {missing[0]}); run setup_h100.sh --engine editalive"
            return
        try:
            import torch  # type: ignore

            if not torch.cuda.is_available():
                self.loaded = False
                self.ready_detail = "NVIDIA CUDA GPU (H100 80 GB recommended) required for EditaLive"
                return
            repo_str = str(self._repo_dir)
            if repo_str not in sys.path:
                sys.path.insert(0, repo_str)
            from editalive.compile_config import configure_compile  # type: ignore
            from editalive.configs import editalive_14B  # type: ignore
            from editalive.pipeline.editalive_streaming import EditaLiveStreamingPipeline  # type: ignore
            from webcam.extractor import OnlineExtractor  # type: ignore

            enable_compile = os.environ.get("REALX_EDITALIVE_COMPILE", "0").strip() == "1"
            configure_compile(enable_compile)
            self._device = torch.device("cuda:0")
            can_fp8 = torch.cuda.get_device_capability(self._device) >= (8, 9) and hasattr(torch, "_scaled_mm")
            self._fast_decode = flash_vaed is not None
            vsa_backend = os.environ.get("REALX_VSA_BACKEND", "auto")

            log.info(
                "Loading EditaLive 14B on %s (res=%dx%d, fp8=%s, flash_vaed=%s, vsa=%s)...",
                torch.cuda.get_device_name(self._device),
                self._width,
                self._height,
                can_fp8,
                self._fast_decode,
                vsa_backend,
            )
            self._pipeline = EditaLiveStreamingPipeline.from_pretrained(
                str(ckpt),
                editalive_14B,
                device=self._device,
                vae_device=self._device,
                lora_paths=loras,
                fp8=can_fp8,
                fast_decode=self._fast_decode,
                fast_decoder_pth=str(flash_vaed) if flash_vaed else None,
                vsa_sparsity=0.75,
                vsa_backend=vsa_backend,
            )
            self._pipeline.prepare_stream_model(self._height, self._width, fast_decode=self._fast_decode)
            self._extractor = OnlineExtractor(str(ckpt), self._device, (self._width, self._height))
            self._extractor.warmup((9, 12))
            self._generator = torch.Generator(device=self._device).manual_seed(42)
            self.loaded = True
            mode_tag = "FP8" if can_fp8 else "BF16"
            dec_tag = "Flash-VAED" if self._fast_decode else "WanVAE"
            self.ready_detail = f"EditaLive 14B ready ({self._width}x{self._height}, {mode_tag}, {dec_tag})"
            log.info(self.ready_detail)
        except Exception as exc:
            self.loaded = False
            self.ready_detail = f"EditaLive load failed: {exc}"
            log.exception("EditaLive load failed")

    def _close_session(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None
        self._in_frames.clear()
        self._out_frames.clear()
        self._last_frame = None
        self._last_face_crop = None
        if self._extractor is not None and hasattr(self._extractor, "reset"):
            try:
                self._extractor.reset()
            except Exception:
                pass

    def set_reference(self, image_bgr: np.ndarray, sha256: str, prompt: str = "") -> None:
        super().set_reference(image_bgr, sha256, prompt)
        self._close_session()
        if self._pipeline is None:
            return
        ref_rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
        if hasattr(self._pipeline, "resize_and_center_crop"):
            ref_cropped = self._pipeline.resize_and_center_crop(ref_rgb, target_height=self._height, target_width=self._width)
        else:
            ref_cropped = _center_crop_resize(ref_rgb, self._width, self._height)
        effective_prompt = self.prompt or self.DEFAULT_PROMPT
        prepared = None
        if hasattr(self._pipeline, "prepare_stream"):
            prepared = self._pipeline.prepare_stream(effective_prompt, self._height, self._width, fast_decode=self._fast_decode)
        self._session = self._pipeline.stream_start(
            ref_cropped,
            effective_prompt,
            generator=self._generator,
            fast_decode=self._fast_decode,
            prepared=prepared,
        )
        # Hold cropped reference as initial frame during chunk-0 buffering so raw webcam face never flashes
        self._last_frame = cv2.cvtColor(ref_cropped, cv2.COLOR_RGB2BGR)

    def clear_reference(self) -> None:
        super().clear_reference()
        self._close_session()

    def _extract_chunk(self, rgb_frames: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
        """Run EditaLive's OnlineExtractor pose + face extraction directly on in-memory RGB frames."""
        poses: list[np.ndarray] = []
        faces: list[np.ndarray] = []
        metas = self._extractor.pose(rgb_frames)
        for img, meta in zip(rgb_frames, metas):
            face_crop: np.ndarray | None = None
            try:
                x0, x1, y0, y1 = self._extractor.face_box(meta["keypoints_face"][:, :2], scale=1.3, image_shape=img.shape[:2])
                crop = img[max(0, int(y0)) : int(y1), max(0, int(x0)) : int(x1)]
                if crop.size > 0:
                    face_crop = cv2.resize(crop, (512, 512), interpolation=cv2.INTER_LINEAR)
                    self._last_face_crop = face_crop
            except Exception:
                pass
            if face_crop is None:
                face_crop = self._last_face_crop if self._last_face_crop is not None else _center_crop_resize(img, 512, 512)
            faces.append(face_crop)
            canvas = np.zeros((self._height, self._width, 3), dtype=np.uint8)
            pose_meta = self._extractor.meta_class.from_humanapi_meta(meta).resize(self._width, self._height)
            poses.append(self._extractor.draw(canvas, pose_meta))
        return np.stack(poses), np.stack(faces)

    def infer_frame(self, frame_bgr: np.ndarray) -> np.ndarray:
        if self._session is None or self.reference_bgr is None:
            return frame_bgr
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        self._in_frames.append(rgb)
        needed = int(getattr(self._session, "expected_frames", 12))
        if len(self._in_frames) >= needed:
            batch = self._in_frames[:needed]
            self._in_frames = self._in_frames[needed:]
            chunk = self._extract_chunk(batch)
            if self._device is not None:
                import torch  # type: ignore

                noise = torch.randn(self._session.noise_shape, device=self._device, dtype=torch.float32, generator=self._generator)
            else:
                noise = np.zeros(self._session.noise_shape, dtype=np.float32)
            result, ready = self._session.push(chunk, noise, display=True)
            if ready is not None and hasattr(ready, "synchronize"):
                ready.synchronize()
            arr = result.numpy() if hasattr(result, "numpy") else np.asarray(result)
            for out_rgb in arr:
                self._out_frames.append(cv2.cvtColor(out_rgb, cv2.COLOR_RGB2BGR))
            # Prevent unbounded playback lag if caller consumes slower than chunks arrive
            while len(self._out_frames) > needed * 2:
                self._out_frames.popleft()
        if self._out_frames:
            self._last_frame = self._out_frames.popleft()
        return self._last_frame if self._last_frame is not None else frame_bgr


class PersonaLiveEngine(BaseEngine):
    """Real-time single-photo portrait/upper-body streaming wired to exact GVCLab/PersonaLive API (`src/wrapper.py`, Apache-2.0)."""

    engine_id = "personalive"
    display_name = "PersonaLive Portrait/Upper-Body (Apache-2.0)"
    license_name = "Apache-2.0"

    def __init__(self, *, repo_dir: Path | None = None, pipeline_override: Any = None) -> None:
        super().__init__()
        self._repo_dir = Path(repo_dir or os.environ.get("REALX_PERSONALIVE_DIR", "/workspace/engines/PersonaLive"))
        self._pipeline: Any = pipeline_override
        self._device: Any = None
        self._chunk_size: int = 4
        self._in_frames: list[Any] = []
        self._out_frames: collections.deque[np.ndarray] = collections.deque()
        self._last_frame: np.ndarray | None = None
        if pipeline_override is not None:
            self.loaded = True
            self.ready_detail = "PersonaLive override ready (512x512)"

    def load(self) -> None:
        if self._pipeline is not None:
            self.loaded = True
            return
        cfg_path = self._repo_dir / "configs" / "prompts" / "personalive_online.yaml"
        weights_dir = self._repo_dir / "pretrained_weights" / "personalive"
        if not cfg_path.is_file() or not weights_dir.is_dir():
            self.loaded = False
            self.ready_detail = f"PersonaLive weights not found at {weights_dir}; run setup_h100.sh --engine personalive"
            return
        try:
            import torch  # type: ignore

            if not torch.cuda.is_available():
                self.loaded = False
                self.ready_detail = "NVIDIA CUDA GPU (12+ GB VRAM) required for PersonaLive"
                return
            repo_str = str(self._repo_dir)
            if repo_str not in sys.path:
                sys.path.insert(0, repo_str)
            self._device = torch.device("cuda:0")
            # personalive_online.yaml uses ./pretrained_weights relative paths; chdir during init!
            with _pushd(self._repo_dir):
                from src.wrapper import PersonaLive  # type: ignore

                args = SimpleNamespace(config_path=str(cfg_path))
                self._pipeline = PersonaLive(args, device=self._device)
            self._chunk_size = int(getattr(self._pipeline, "temporal_window_size", 4))
            self.loaded = True
            self.ready_detail = f"PersonaLive ready on CUDA FP16 (chunk={self._chunk_size})"
            log.info(self.ready_detail)
        except Exception as exc:
            self.loaded = False
            self.ready_detail = f"PersonaLive load failed: {exc}"
            log.exception("PersonaLive load failed")

    def set_reference(self, image_bgr: np.ndarray, sha256: str, prompt: str = "") -> None:
        super().set_reference(image_bgr, sha256, prompt)
        self._in_frames.clear()
        self._out_frames.clear()
        if self._pipeline is None:
            return
        from PIL import Image

        ref_sq = _center_crop_resize(image_bgr, 512, 512)
        pil_rgb = Image.fromarray(cv2.cvtColor(ref_sq, cv2.COLOR_BGR2RGB))
        if hasattr(self._pipeline, "reset"):
            self._pipeline.reset()
        self._pipeline.fuse_reference(pil_rgb)
        self._last_frame = ref_sq

    def clear_reference(self) -> None:
        super().clear_reference()
        self._in_frames.clear()
        self._out_frames.clear()
        self._last_frame = None
        if self._pipeline is not None and hasattr(self._pipeline, "reset"):
            try:
                self._pipeline.reset()
            except Exception:
                pass

    def infer_frame(self, frame_bgr: np.ndarray) -> np.ndarray:
        if self._pipeline is None or self.reference_bgr is None:
            return frame_bgr
        sq_rgb = cv2.cvtColor(_center_crop_resize(frame_bgr, 512, 512), cv2.COLOR_BGR2RGB)
        if self._device is not None:
            import torch  # type: ignore

            t = torch.from_numpy(sq_rgb).to(device=self._device, dtype=torch.float32) / 255.0
            t = (t * 2.0 - 1.0).permute(2, 0, 1).unsqueeze(0)
            self._in_frames.append(t)
        else:
            t = (sq_rgb.astype(np.float32) / 255.0 * 2.0 - 1.0).transpose(2, 0, 1)[None, ...]
            self._in_frames.append(t)

        if len(self._in_frames) >= self._chunk_size:
            batch_items = self._in_frames[: self._chunk_size]
            self._in_frames = self._in_frames[self._chunk_size :]
            if self._device is not None:
                import torch  # type: ignore

                batch = torch.cat(batch_items, dim=0)
            else:
                batch = np.concatenate(batch_items, axis=0)
            video = self._pipeline.process_input(batch)  # (chunk, 512, 512, 3) float in [0, 1] RGB
            for frame_f in video:
                u8_rgb = np.clip(frame_f * 255.0, 0, 255).astype(np.uint8)
                self._out_frames.append(cv2.cvtColor(u8_rgb, cv2.COLOR_RGB2BGR))
            while len(self._out_frames) > self._chunk_size * 2:
                self._out_frames.popleft()
        if self._out_frames:
            self._last_frame = self._out_frames.popleft()
        return self._last_frame if self._last_frame is not None else frame_bgr


def create_engine(engine_id: str) -> BaseEngine:
    if engine_id == "editalive":
        return EditaLiveEngine()
    if engine_id == "personalive":
        return PersonaLiveEngine()
    if engine_id == "loopback":
        return LoopbackEngine()
    raise ValueError(f"unsupported engine: {engine_id!r}; expected one of {VALID_ENGINES}")


class CloudPipeline:
    """Thread-safe controller holding the active neural engine, 4K upscaler, reference state, and telemetry."""

    def __init__(self, engine_id: str = "editalive", resolution: str = "4k", upscaler_mode: str = "auto") -> None:
        self._lock = threading.RLock()
        self.gpu = probe_gpu()
        self.resolution = resolution if resolution in RESOLUTIONS else "4k"
        self.upscaler = Upscaler(upscaler_mode)
        self.engine = create_engine(engine_id)
        self.engine.load()
        if not self.engine.loaded and engine_id != "loopback" and not self.gpu.available:
            log.info("No CUDA GPU detected; keeping %s selected with passthrough fallback", engine_id)
        self.fps = 0.0
        self.infer_ms = 0.0
        self._frames = 0
        self._window_t0 = time.monotonic()

    @property
    def has_reference(self) -> bool:
        with self._lock:
            return self.engine.reference_bgr is not None

    def configure(
        self,
        *,
        engine: str | None = None,
        resolution: str | None = None,
        upscaler: str | None = None,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if resolution is not None:
                if resolution not in RESOLUTIONS:
                    raise ValueError(f"resolution must be one of {tuple(RESOLUTIONS)}")
                self.resolution = resolution
            if upscaler is not None:
                norm_up = _UPSCALER_ALIASES.get(upscaler, upscaler)
                if norm_up not in VALID_UPSCALERS:
                    raise ValueError(f"upscaler must be one of {VALID_UPSCALERS}")
                if norm_up != self.upscaler.mode:
                    self.upscaler = Upscaler(norm_up)
            if engine is not None and engine != self.engine.engine_id:
                prev_ref = self.engine.reference_bgr
                prev_sha = self.engine.reference_sha256
                prev_prompt = self.engine.prompt
                self.engine.clear_reference()
                new_engine = create_engine(engine)
                new_engine.load()
                if prev_ref is not None:
                    new_engine.set_reference(prev_ref, prev_sha, prompt if prompt is not None else prev_prompt)
                self.engine = new_engine
            elif prompt is not None and self.engine.reference_bgr is not None:
                self.engine.set_reference(self.engine.reference_bgr, self.engine.reference_sha256, prompt)
            return self.health()

    def set_reference_bytes(self, raw: bytes, prompt: str = "", expected_sha256: str = "") -> dict[str, Any]:
        if not raw or len(raw) > MAX_REFERENCE_BYTES:
            raise ValueError(f"reference image must be 1..{MAX_REFERENCE_BYTES} bytes")
        digest = hashlib.sha256(raw).hexdigest()
        claimed = (expected_sha256 or "").lower().strip()
        # No consent hash, no reference photo: the page issues a consent record for one exact photo and sends its hash.
        if not re.fullmatch(r"[0-9a-f]{64}", claimed):
            raise ValueError("a consent SHA-256 for this exact photo is required (consent_sha256); nothing was loaded")
        if digest != claimed:
            raise ValueError("reference image SHA-256 does not match the signed consent hash")
        check_image_header_dims(raw)
        arr = np.frombuffer(raw, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None or img.size == 0:
            raise ValueError("could not decode reference image")
        with self._lock:
            self.engine.set_reference(img, digest, prompt)
            return {
                "ok": True,
                "sha256": digest,
                "width": int(img.shape[1]),
                "height": int(img.shape[0]),
                "engine": self.engine.engine_id,
                "engine_loaded": self.engine.loaded,
            }

    def clear_session(self) -> None:
        with self._lock:
            self.engine.clear_reference()
            self.fps = 0.0
            self.infer_ms = 0.0
            self._frames = 0
            self._window_t0 = time.monotonic()

    def process_frame(self, frame_bgr: np.ndarray) -> np.ndarray:
        t0 = time.perf_counter()
        with self._lock:
            out = self.engine.infer_frame(frame_bgr)
            out = self.upscaler.upscale(out, self.resolution)
            res_tag = self.resolution.upper()
            # the mark is applied here, the one place every output path (WebRTC, WebSocket, single frame) goes through
            out = burn_watermark(out)
            out = burn_disclosure_badge(out, f"AI-generated virtual face | Cloud GPU ({res_tag})")
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.infer_ms = dt_ms if self.infer_ms == 0.0 else (0.8 * self.infer_ms + 0.2 * dt_ms)
            self._frames += 1
            now = time.monotonic()
            elapsed = now - self._window_t0
            if elapsed >= 0.5:
                self.fps = self._frames / elapsed
                self._frames = 0
                self._window_t0 = now
            return out

    def health(self) -> dict[str, Any]:
        with self._lock:
            self.gpu = probe_gpu()
            w, h = RESOLUTIONS[self.resolution]
            return {
                "ok": True,
                "gpu": self.gpu.to_dict(),
                "engine": self.engine.engine_id,
                "engine_name": self.engine.display_name,
                "engine_license": self.engine.license_name,
                "engine_loaded": self.engine.loaded,
                "engine_detail": self.engine.ready_detail,
                "has_reference": self.engine.reference_bgr is not None,
                "has_reference_photo": self.engine.reference_bgr is not None,
                "reference_sha256": self.engine.reference_sha256[:16] if self.engine.reference_sha256 else "",
                "resolution": self.resolution,
                "target_size": [w, h],
                "upscaler_mode": self.upscaler.mode,
                "upscaler_backend": self.upscaler.active_backend,
                "upscaler_detail": self.upscaler.detail,
                "fps": round(self.fps, 1),
                "infer_ms": round(self.infer_ms, 1),
                "available_engines": list(VALID_ENGINES),
                "available_resolutions": list(RESOLUTIONS.keys()),
            }
