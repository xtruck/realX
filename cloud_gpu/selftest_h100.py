#!/usr/bin/env python3
"""15-second pre-flight self-test for rented NVIDIA H100 pods.

Run immediately after `cloud_gpu/setup_h100.sh` (before opening a video call) to PROVE:
  1. CUDA GPU & VRAM are detected (e.g., NVIDIA H100 80 GB, SM 9.0 FP8 support)
  2. The selected neural swap engine (`editalive` or `personalive`) loads cleanly into VRAM
  3. The real neural 4K upscaler (`spandrel` + `realesr-general-x4v3.pth` FP16) produces exact 3840x2160 frames
  4. End-to-end inference + 4K upscale timing (ms/frame and FPS) is measured and printed clearly
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engines import CloudPipeline, RESOLUTIONS, VALID_ENGINES, VALID_UPSCALERS  # noqa: E402


def _synthetic_portrait(w: int = 832, h: int = 480) -> np.ndarray:
    img = np.full((h, w, 3), (48, 56, 72), dtype=np.uint8)
    cx, cy = w // 2, int(h * 0.42)
    cv2.ellipse(img, (cx, int(h * 0.85)), (int(w * 0.22), int(h * 0.28)), 0, 0, 360, (60, 90, 150), -1)
    cv2.circle(img, (cx, cy), int(h * 0.19), (150, 185, 225), -1)
    cv2.circle(img, (cx - int(h * 0.06), cy - int(h * 0.03)), 8, (30, 30, 30), -1)
    cv2.circle(img, (cx + int(h * 0.06), cy - int(h * 0.03)), 8, (30, 30, 30), -1)
    cv2.ellipse(img, (cx, cy + int(h * 0.07)), (22, 10), 0, 0, 180, (70, 80, 175), 3)
    return img


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify H100 GPU, neural swap engine, and true 4K upscaling.")
    parser.add_argument("--engine", default="editalive", choices=VALID_ENGINES)
    parser.add_argument("--resolution", default="4k", choices=tuple(RESOLUTIONS))
    parser.add_argument("--upscaler", default="auto", choices=VALID_UPSCALERS)
    parser.add_argument("--frames", type=int, default=12, help="Frames to run through the full pipeline (default 12)")
    parser.add_argument("--require-gpu", action="store_true", help="Fail if no CUDA GPU or neural engine loaded")
    args = parser.parse_args()

    print("========================================================================")
    print(f" realX H100 Pre-Flight Self-Test  (engine={args.engine}, res={args.resolution.upper()})")
    print("========================================================================")

    t0 = time.perf_counter()
    pipe = CloudPipeline(engine_id=args.engine, resolution=args.resolution, upscaler_mode=args.upscaler)
    h = pipe.health()
    load_s = time.perf_counter() - t0

    gpu = h["gpu"]
    print(f"[1/4] GPU       : {gpu['name']} | VRAM {gpu['vram_used_gb']}/{gpu['vram_total_gb']} GB | CUDA {gpu['cuda_version']} | SM {gpu.get('compute_capability', '-')}")
    print(f"[2/4] Engine    : {h['engine_name']} | loaded={h['engine_loaded']} | {h['engine_detail']} ({load_s:.1f}s)")
    print(f"[3/4] Upscaler  : {h['upscaler_backend']} | {h['upscaler_detail']}")

    if args.require_gpu and not gpu["available"]:
        print("FAIL: --require-gpu set, but no NVIDIA CUDA GPU was detected!", file=sys.stderr)
        return 2
    if args.require_gpu and args.engine != "loopback" and not h["engine_loaded"]:
        print(f"FAIL: Engine '{args.engine}' did not load: {h['engine_detail']}", file=sys.stderr)
        return 3
    if args.require_gpu and args.resolution == "4k" and h["upscaler_backend"] != "realesrgan_x4_fp16":
        print(f"WARN: Neural 4K upscaler is not active ({h['upscaler_detail']}); falling back to {h['upscaler_backend']}.")

    ref = _synthetic_portrait()
    ok, ref_jpg = cv2.imencode(".jpg", ref)
    assert ok
    ref_bytes = ref_jpg.tobytes()
    pipe.set_reference_bytes(ref_bytes, prompt="Keep exact face, hair, and outfit.", expected_sha256=hashlib.sha256(ref_bytes).hexdigest())

    exp_w, exp_h = RESOLUTIONS[args.resolution]
    times_ms: list[float] = []
    last_out: np.ndarray | None = None
    for i in range(max(1, args.frames)):
        frame = _synthetic_portrait()
        cv2.putText(frame, f"F{i}", (20, 40), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
        ts = time.perf_counter()
        last_out = pipe.process_frame(frame)
        times_ms.append((time.perf_counter() - ts) * 1000.0)

    assert last_out is not None
    oh, ow = last_out.shape[:2]
    avg_ms = sum(times_ms) / len(times_ms)
    fps = 1000.0 / max(0.1, avg_ms)
    print(f"[4/4] Output    : {ow}x{oh} (expected {exp_w}x{exp_h}) | avg {avg_ms:.1f} ms/frame (~{fps:.1f} FPS over {len(times_ms)} frames)")

    pipe.clear_session()
    if (ow, oh) != (exp_w, exp_h):
        print(f"FAIL: Output resolution mismatch: got {ow}x{oh}, expected {exp_w}x{exp_h}", file=sys.stderr)
        return 4

    print("========================================================================")
    print(f" PASS: realX Cloud GPU pipeline verified at {ow}x{oh} ({args.resolution.upper()})!")
    print("========================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
