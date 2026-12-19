"""Tests for the realX Cloud NVIDIA H100 4K studio route (/cloud), exact upstream engine contracts, 4K neural upscaling, and selftest CLI."""

from __future__ import annotations

import hashlib
import http.client
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

from realx.server import Server

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "cloud_gpu") not in sys.path:
    sys.path.insert(0, str(ROOT / "cloud_gpu"))

from engines import (  # noqa: E402
    CloudPipeline,
    EditaLiveEngine,
    PersonaLiveEngine,
    RESOLUTIONS,
    Upscaler,
    burn_disclosure_badge,
    burn_watermark,
)

TOKEN = "cloud-h100-route-token-0123456789"


@pytest.fixture(scope="module")
def srv():
    s = Server(port=0, token=TOKEN)
    s.start()
    yield s
    s.stop()


def _get(srv, path, *, token=True):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    headers = {"Host": f"127.0.0.1:{srv.port}"}
    if token:
        headers["Cookie"] = f"realx_token={TOKEN}"
    c.request("GET", path, headers=headers)
    r = c.getresponse()
    out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
    c.close()
    return out


def test_cloud_route_and_bundle_require_access_token_and_enforce_strict_csp(srv):
    assert _get(srv, "/cloud", token=False)[0] == 401
    assert _get(srv, "/cloud.bundle.js", token=False)[0] == 401

    status, h, body = _get(srv, "/cloud")
    assert status == 200 and h["content-type"].startswith("text/html")
    assert b"/cloud.bundle.js" in body
    csp = h["content-security-policy"]
    assert "'unsafe-eval'" not in csp and "script-src 'self'" in csp
    assert "connect-src 'self' https: wss:" in csp
    assert h["permissions-policy"] == "camera=(self), microphone=(), geolocation=()"

    js_status, js_h, js = _get(srv, "/cloud.bundle.js")
    assert js_status == 200 and js_h["content-type"].startswith("text/javascript") and len(js) > 5_000


def test_cloud_pipeline_scales_to_720p_1080p_and_4k_and_burns_disclosure_badge():
    pipe = CloudPipeline(engine_id="loopback", resolution="1080p", upscaler_mode="lanczos")
    ref = np.full((128, 128, 3), (40, 120, 210), dtype=np.uint8)
    ok, enc = cv2.imencode(".png", ref)
    assert ok
    raw = enc.tobytes()
    sha = hashlib.sha256(raw).hexdigest()

    with pytest.raises(ValueError, match="SHA-256"):
        pipe.set_reference_bytes(raw, expected_sha256="0" * 64)

    res = pipe.set_reference_bytes(raw, prompt="keep exact outfit", expected_sha256=sha)
    assert res["sha256"] == sha and pipe.health()["has_reference_photo"] is True

    frame = np.full((360, 640, 3), (80, 90, 100), dtype=np.uint8)
    for target in ("720p", "1080p", "4k"):
        pipe.configure(resolution=target)
        out = pipe.process_frame(frame)
        tw, th = RESOLUTIONS[target]
        assert out.shape == (th, tw, 3)
        plain = cv2.resize(frame, (tw, th), interpolation=cv2.INTER_LANCZOS4)
        bl_diff = np.abs(out[th - 160 :, :500].astype(int) - plain[th - 160 :, :500].astype(int)).mean()
        assert bl_diff > 1.0, f"disclosure badge missing on {target}"

    pipe.clear_session()
    assert pipe.health()["has_reference_photo"] is False


def test_cloud_pipeline_switches_between_editalive_personalive_and_loopback_and_rejects_bad_config():
    pipe = CloudPipeline(engine_id="loopback", resolution="720p")
    for eng in ("editalive", "personalive", "loopback"):
        h = pipe.configure(engine=eng)
        assert h["engine"] == eng
    with pytest.raises(ValueError):
        pipe.configure(engine="nonexistent")
    with pytest.raises(ValueError):
        pipe.configure(resolution="8k")
    badged = burn_disclosure_badge(np.zeros((240, 320, 3), dtype=np.uint8))
    assert badged.sum() > 0


def test_editalive_engine_matches_exact_upstream_chunk_protocol_9_then_12():
    """Verify EditaLiveEngine follows exact GVCLab/EditaLive API: prepare_stream -> stream_start -> 9-frame chunk 0 -> 12-frame chunk 1."""
    calls: list[tuple[str, int]] = []

    class FakeSession:
        def __init__(self, h: int, w: int):
            self.chunk_index = 0
            self.height = h
            self.width = w
            self.noise_shape = (16, 3, h // 8, w // 8)
            self.closed = False

        @property
        def expected_frames(self) -> int:
            return 9 if self.chunk_index == 0 else 12

        def push(self, chunk, noise, display=False):
            poses, faces = chunk
            assert poses.shape == (self.expected_frames, self.height, self.width, 3)
            assert faces.shape == (self.expected_frames, 512, 512, 3)
            assert noise.shape == self.noise_shape
            assert display is True
            calls.append(("push", self.expected_frames))
            out = np.full((self.expected_frames, self.height, self.width, 3), (20, 200, 40), dtype=np.uint8)
            self.chunk_index += 1

            class _Ready:
                def synchronize(self):
                    return None

            return out, _Ready()

        def close(self):
            self.closed = True

    class FakePipeline:
        def prepare_stream(self, prompt, h, w, fast_decode=False):
            calls.append(("prepare_stream", h))
            return {"prompt": prompt, "key": (h, w, fast_decode)}

        def stream_start(self, ref_rgb, prompt, generator=None, fast_decode=False, prepared=None):
            assert ref_rgb.shape == (480, 832, 3)
            calls.append(("stream_start", ref_rgb.shape[0]))
            return FakeSession(480, 832)

    class FakeMeta:
        @classmethod
        def from_humanapi_meta(cls, meta):
            return cls()

        def resize(self, w, h):
            return self

    class FakeExtractor:
        meta_class = FakeMeta

        def pose(self, frames):
            return [{"keypoints_face": np.array([[100, 100], [220, 220]], dtype=np.float32)} for _ in frames]

        def face_box(self, kps, scale=1.3, image_shape=(480, 640)):
            return (80, 240, 80, 240)

        def draw(self, canvas, pose_meta):
            return canvas

        def reset(self):
            return None

    eng = EditaLiveEngine(pipeline_override=FakePipeline(), extractor_override=FakeExtractor())
    ref = np.full((600, 800, 3), (10, 20, 220), dtype=np.uint8)  # red BGR
    eng.set_reference(ref, "a" * 64, prompt="keep exact outfit")

    live = np.full((480, 640, 3), (255, 255, 255), dtype=np.uint8)
    # First 8 frames buffer chunk 0: must hold reference (never leak white raw webcam!)
    for _ in range(8):
        out = eng.infer_frame(live)
        assert out.shape == (480, 832, 3)
        assert int(out[240, 416, 2]) > 200 and int(out[240, 416, 0]) < 30

    # Frame 9 triggers chunk 0 push (9 frames) and yields green generated output (RGB 20,200,40 -> BGR 40,200,20)
    out9 = eng.infer_frame(live)
    assert int(out9[240, 416, 1]) == 200
    assert ("push", 9) in calls

    # 12 more frames trigger chunk 1 push (12 frames)
    for _ in range(12):
        eng.infer_frame(live)
    assert ("push", 12) in calls
    eng.clear_reference()


def test_personalive_engine_matches_exact_upstream_pil_and_4frame_tensor_api():
    """Verify PersonaLiveEngine passes PIL.Image to fuse_reference and (4,3,512,512) [-1,1] batch to process_input."""
    from PIL import Image

    seen: dict[str, object] = {}

    class FakePersonaLive:
        temporal_window_size = 4

        def reset(self):
            seen["reset"] = True

        def fuse_reference(self, pil_img):
            assert isinstance(pil_img, Image.Image) and pil_img.size == (512, 512)
            seen["fused"] = True

        def process_input(self, batch):
            assert batch.shape == (4, 3, 512, 512)
            assert float(batch.min()) >= -1.01 and float(batch.max()) <= 1.01
            seen["batches"] = int(seen.get("batches", 0)) + 1
            return np.full((4, 512, 512, 3), (0.1, 0.8, 0.2), dtype=np.float32)

    eng = PersonaLiveEngine(pipeline_override=FakePersonaLive())
    ref = np.full((400, 600, 3), (200, 30, 30), dtype=np.uint8)
    eng.set_reference(ref, "b" * 64)
    assert seen.get("fused") is True

    live = np.full((480, 640, 3), (255, 255, 255), dtype=np.uint8)
    for _ in range(3):
        out = eng.infer_frame(live)
        assert out.shape == (512, 512, 3) and int(out[256, 256, 0]) == 200  # still reference, never raw white webcam
    out4 = eng.infer_frame(live)
    assert seen["batches"] == 1
    assert out4.shape == (512, 512, 3) and int(out4[256, 256, 1]) > 190


def test_neural_4x_upscaler_produces_exact_4k_3840x2160():
    """Verify neural 4x Upscaler runs exact 4x SR tensor pipeline and outputs true 3840x2160 4K frames."""
    invoked: list[tuple[int, int]] = []

    def fake_4x_sr(inp: np.ndarray) -> np.ndarray:
        # inp: (1, 3, H, W) float32 in [0, 1]
        _, c, h, w = inp.shape
        invoked.append((w, h))
        return np.repeat(np.repeat(inp, 4, axis=2), 4, axis=3)

    up = Upscaler("auto", model_override=fake_4x_sr, scale_override=4)
    assert up.active_backend == "realesrgan_x4_fp16"

    # EditaLive native 832x480 -> 4x SR (3328x1920) -> exact 4K (3840x2160)
    out = up.upscale(np.full((480, 832, 3), (50, 120, 200), dtype=np.uint8), "4k")
    assert out.shape == (2160, 3840, 3)
    assert invoked[-1] == (832, 480)

    # Larger input (1280x720) caps pre-SR to 960x540 so 4x lands directly at exact 3840x2160!
    out2 = up.upscale(np.full((720, 1280, 3), (50, 120, 200), dtype=np.uint8), "4k")
    assert out2.shape == (2160, 3840, 3)
    assert invoked[-1] == (960, 540)


def test_selftest_h100_cli_passes_at_4k_loopback():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "cloud_gpu" / "selftest_h100.py"), "--engine", "loopback", "--resolution", "4k", "--frames", "2"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "3840x2160" in proc.stdout and "PASS:" in proc.stdout


def test_reference_photo_needs_a_consent_hash_and_every_frame_carries_badge_and_watermark():
    pipe = CloudPipeline(engine_id="loopback", resolution="720p", upscaler_mode="lanczos")
    ok, enc = cv2.imencode(".png", np.full((96, 96, 3), (30, 90, 160), dtype=np.uint8))
    assert ok
    raw = enc.tobytes()

    # without the consent hash for this exact photo nothing is loaded (empty, malformed, or someone else's hash)
    for bad in ("", "abc", "z" * 64, None):
        with pytest.raises(ValueError, match="consent"):
            pipe.set_reference_bytes(raw, expected_sha256=bad)
    assert pipe.health()["has_reference_photo"] is False
    pipe.set_reference_bytes(raw, expected_sha256=hashlib.sha256(raw).hexdigest())

    # the watermark reaches the middle of the picture, away from the badge corner, and cannot be skipped by process_frame
    frame = np.full((360, 640, 3), (60, 60, 60), dtype=np.uint8)
    marked = burn_watermark(frame)
    assert marked.shape == frame.shape and (marked != frame).any(axis=2).mean() > 0.01
    top = pipe.process_frame(frame)[:360]
    plain = cv2.resize(frame, (1280, 720), interpolation=cv2.INTER_LANCZOS4)[:360]
    assert np.abs(top.astype(int) - plain.astype(int)).mean() > 0.2, "watermark missing from the upper half of the frame"


def test_ws_stream_live_control_config_and_hotswap_reference_with_consent():
    import base64
    import json

    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from server import create_app

    app = create_app(token="ws-ctrl-test-token", engine_id="loopback", resolution="720p", upscaler="lanczos")
    ok, ref_enc = cv2.imencode(".png", np.full((64, 64, 3), (20, 140, 220), dtype=np.uint8))
    assert ok
    ref_raw = ref_enc.tobytes()
    ref_sha = hashlib.sha256(ref_raw).hexdigest()
    ref_uri = "data:image/png;base64," + base64.b64encode(ref_raw).decode("ascii")

    ok2, frm_enc = cv2.imencode(".jpg", np.full((180, 320, 3), (70, 80, 90), dtype=np.uint8))
    assert ok2

    with TestClient(app) as client:
        with client.websocket_connect("/ws/stream") as ws:
            ws.send_text(json.dumps({"type": "auth", "token": "ws-ctrl-test-token"}))
            ready = json.loads(ws.receive_text())
            assert ready["type"] == "ready"

            ws.send_text(json.dumps({"type": "config", "resolution": "720p", "prompt": "cyberpunk"}))
            cfg_ack = json.loads(ws.receive_text())
            assert cfg_ack["type"] == "config_ack" and cfg_ack["ok"] is True

            # Bad consent hash is refused without killing the stream
            ws.send_text(json.dumps({"type": "switch_reference", "image_data_uri": ref_uri, "consent_sha256": "0" * 64}))
            ctrl_err = json.loads(ws.receive_text())
            assert ctrl_err["type"] == "control_error"

            # Valid consent hash succeeds and updates reference live
            ws.send_text(json.dumps({"type": "switch_reference", "image_data_uri": ref_uri, "consent_sha256": ref_sha, "prompt": "cyberpunk"}))
            ref_ack = json.loads(ws.receive_text())
            assert ref_ack["type"] == "reference_ack" and ref_ack["ok"] is True and ref_ack["sha256"] == ref_sha

            # Binary frame continues working on the same socket
            ws.send_bytes(frm_enc.tobytes())
            out_bytes = ws.receive_bytes()
            assert len(out_bytes) > 100


def test_check_image_header_dims_blocks_decompression_bombs():
    import struct
    from engines import check_image_header_dims

    # Forged PNG IHDR claiming 16000x16000 pixels
    forged_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 16000, 16000) + b"\x08\x02\x00\x00\x00"
    with pytest.raises(ValueError, match="limit"):
        check_image_header_dims(forged_png)

    # Forged JPEG SOF0 claiming 9000x9000 pixels
    forged_jpeg = b"\xff\xd8\xff\xc0" + struct.pack(">HBHH", 11, 8, 9000, 9000) + b"\x03\x01\x11\x00"
    with pytest.raises(ValueError, match="limit"):
        check_image_header_dims(forged_jpeg)

    valid_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 1280, 720) + b"\x08\x02\x00\x00\x00"
    assert check_image_header_dims(valid_png) == (1280, 720)


def test_setup_h100_does_not_embed_plaintext_cloud_token_in_launcher():
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "cloud_gpu" / "setup_h100.sh").read_text(encoding="utf-8")
    assert "${REALX_CLOUD_TOKEN:-$CLOUD_TOKEN}" not in script
    assert "chmod 700 \"$WORKSPACE/start_h100.sh\"" in script
