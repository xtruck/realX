"""Full-body tracking in a real browser, with a fake camera.

Chromium plays a short clip (the public-domain astronaut portrait, nudged side to side) as the webcam.
The tracking page runs the three MediaPipe models on it, and a second page that has no camera shows
the same body through the server's relay. The checks are about what must hold for a live stream:

* the tracking page works, and keeps working with the CPU path when the GPU is not used
* only small number-only messages leave the page; no request carries a picture
* a viewer (OBS Browser Source) gets the body without ever touching a camera
* refusing the camera leaves the character page usable and says why
"""

import json
import math
import re
import time
from pathlib import Path

import pytest
from conftest import find_chromium, token_cookie

ROOT = Path(__file__).resolve().parents[1]
ARGS = ["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"]
FAKE_CAMERA = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
SOURCES = ["tracker.js", "body.js", "assign.js", "idle.js", "recover.js"]
FORBIDDEN = [  # calls that would read, copy, encode or ship camera pixels
    "toDataURL", "toBlob", "getImageData", "createImageBitmap", "MediaRecorder", "captureStream", "ImageCapture",
    "readPixels", "drawImage", "sendBeacon", "XMLHttpRequest", "fetch(", "WebSocket(", "RTCPeerConnection",
]


def _chromium():
    return find_chromium()


def test_tracker_sources_never_touch_camera_pixels():
    for name in SOURCES:
        text = (ROOT / "webapp/src" / name).read_text(encoding="utf-8")
        code = "\n".join(re.sub(r"//.*$", "", line) for line in text.splitlines())  # comments may name the rules
        for needle in FORBIDDEN:
            assert needle not in code, f"{name} uses {needle}"


def _write_clip(path: Path, frames: int = 30) -> None:
    import cv2
    import numpy as np
    from skimage import data

    portrait = cv2.resize(data.astronaut(), (480, 480))
    with open(path, "wb") as fh:
        fh.write(b"YUV4MPEG2 W640 H480 F30:1 Ip A1:1 C420jpeg\n")
        for i in range(frames):
            canvas = np.zeros((480, 640, 3), np.uint8)
            x0 = 80 + int(round(4 * math.sin(i / 3)))
            canvas[:, x0 : x0 + 480] = portrait
            fh.write(b"FRAME\n" + cv2.cvtColor(canvas, cv2.COLOR_RGB2YUV_I420).tobytes())


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    sync_api = pytest.importorskip("playwright.sync_api")
    pytest.importorskip("skimage")
    pytest.importorskip("cv2")
    exe = _chromium()
    if not exe:
        pytest.skip("no Chromium found (set REALX_CHROMIUM)")
    from realx.models import ensure_model

    try:
        for name in ("mp_face", "mp_pose", "mp_hand"):
            ensure_model(name)
    except Exception as exc:
        pytest.skip(f"MediaPipe models unavailable: {exc}")
    clip = tmp_path_factory.mktemp("cam") / "portrait.y4m"
    _write_clip(clip)
    from realx.server import Engine, Server

    srv = Server(Engine(source="demo:static", mode="body"), port=0)
    srv.start()
    with sync_api.sync_playwright() as p:
        yield p, exe, clip, srv
    srv.stop()


def _launch(p, exe, extra):
    return p.chromium.launch(executable_path=exe, args=ARGS + extra)


def _wait(page, expr, timeout):
    # polled with plain evaluate calls: the page's CSP forbids the eval that wait_for_function needs
    end = time.time() + timeout
    while time.time() < end:
        if page.evaluate(f"!!({expr})"):
            return
        time.sleep(0.25)
    raise AssertionError(f"timed out after {timeout}s waiting for: {expr}; state={page.evaluate('window.__realx')}")


_COLLECT = "window.__msgs = []; window.addEventListener('message', (e) => window.__msgs.push({origin: e.origin, data: e.data}))"
_EMBED = "(src) => { const f = document.createElement('iframe'); f.id = 'tr'; f.allow = 'camera'; f.src = src; f.style.width = '480px'; f.style.height = '480px'; document.body.append(f); }"


def _finite(value):
    if isinstance(value, dict):
        return all(_finite(v) for v in value.values())
    if isinstance(value, list):
        return all(_finite(v) for v in value)
    return not (isinstance(value, float) and not math.isfinite(value))


def _write_speech_wav(path: Path, seconds: float = 6.0, rate: int = 48000) -> None:
    """A synthetic vowel /a/ (harmonics of 120 Hz shaped by formants near 700 and 1100 Hz), 1 s on, 1 s off."""
    import wave

    import numpy as np

    t = np.arange(int(seconds * rate)) / rate
    voice = sum(np.sin(2 * np.pi * 120 * k * t) * (np.exp(-((120 * k - 700) / 180) ** 2) + 0.7 * np.exp(-((120 * k - 1100) / 220) ** 2)) for k in range(1, 20))
    gate = ((t % 2.0) < 1.0).astype(float)
    sig = voice / np.max(np.abs(voice)) * gate * 0.6
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes((sig * 32767).astype("<i2").tobytes())


def _write_black_clip(path: Path, frames: int = 30) -> None:
    """Frames with nobody in them: the face is never found, so only the microphone can move the mouth."""
    import numpy as np

    with open(path, "wb") as fh:
        fh.write(b"YUV4MPEG2 W640 H480 F30:1 Ip A1:1 C420jpeg\n")
        for _ in range(frames):
            fh.write(b"FRAME\n" + bytes([16]) * (640 * 480) + bytes([128]) * (640 * 480 // 2))


def _tracking_page(browser, srv, clip_flags_ok=True):
    ctx = browser.new_context(viewport={"width": 480, "height": 480}, permissions=["camera"])
    ctx.add_cookies(token_cookie(srv.port))
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"http://127.0.0.1:{srv.port}/avatar?track=1&preview=1&delegate=cpu&quality=low")
    _wait(page, "window.__realx && window.__realx.tracking && window.__realx.tracking.frames >= 10", 180)
    return page, errors
