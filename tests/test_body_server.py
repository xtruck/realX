"""Server side of full-body tracking: message validation, the /mp asset routes, the publish relay and body mode."""

import base64
import dataclasses
import hashlib
import http.client
import json
import os
import re
import socket
import struct
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from conftest import TEST_TOKEN

from realx import rig, ws
from realx.types import FrameContext

ROOT = Path(__file__).resolve().parents[1]


# --- message validation -------------------------------------------------------------------------------
def good(**over):
    msg = {"type": "body", "f": 3, "q": [0.0, 0.0, 0.0, 1.0] * 53, "e": [0.0] * 11, "r": [0.1, -0.2, 1.1]}
    msg.update(over)
    return msg


def test_a_valid_message_is_returned_as_canonical_compact_json_not_the_raw_text():
    raw = json.dumps(good(q=[0.123456789, 0.0, 0.0, 0.992] * 53, r=[0.123456, 0.0, 1.0]), indent=3)
    out = rig.parse_body_message(raw)
    assert out != raw and ", " not in out and ": " not in out and "\n" not in out
    back = json.loads(out)
    assert list(back) == ["type", "f", "q", "e", "r"]
    assert back["q"][0] == 0.1235 and back["r"][0] == 0.123  # rounded like the browser rounds
    assert rig.parse_body_message(out) == out                 # canonical form is stable


def _deep():
    return "[" * 5000


BAD = {
    "not json": "{",
    "array": "[]",
    "number": "5",
    "deep nesting": _deep(),
    "empty": "",
    "extra key": json.dumps(good(extra=1)),
    "missing key": json.dumps({k: v for k, v in good().items() if k != "e"}),
    "wrong type": json.dumps(good(type="rig")),
    "f bool": json.dumps(good(f=True)),
    "f too big": json.dumps(good(f=32)),
    "f negative": json.dumps(good(f=-1)),
    "f float": json.dumps(good(f=1.5)),
    "f string": json.dumps(good(f="1")),
    "q short": json.dumps(good(q=[0, 0, 0, 1] * 52 + [0, 0, 0])),
    "q long": json.dumps(good(q=[0, 0, 0, 1] * 54)),
    "q nan": json.dumps(good(q=[float("nan"), 0, 0, 1] + [0, 0, 0, 1] * 52)),
    "q inf": json.dumps(good(q=[float("inf"), 0, 0, 1] + [0, 0, 0, 1] * 52)),
    "q huge": json.dumps(good(q=[2.0, 0, 0, 1] + [0, 0, 0, 1] * 52)),
    "q zero quaternion": json.dumps(good(q=[0, 0, 0, 0] + [0, 0, 0, 1] * 52)),
    "q too long quaternion": json.dumps(good(q=[0.8, 0.8, 0.0, 0.0] + [0, 0, 0, 1] * 52)),
    "q string": json.dumps(good(q=["0"] + [0, 0, 1] + [0, 0, 0, 1] * 52)),
    "q bool": json.dumps(good(q=[True, 0, 0, 0] + [0, 0, 0, 1] * 52)),
    "q null": json.dumps(good(q=[None, 0, 0, 1] + [0, 0, 0, 1] * 52)),
    "e short": json.dumps(good(e=[0.0] * 8)),
    "e big": json.dumps(good(e=[1.5] + [0.0] * 8)),
    "e nan": json.dumps(good(e=[float("nan")] + [0.0] * 8)),
    "r short": json.dumps(good(r=[0, 0])),
    "r far": json.dumps(good(r=[50, 0, 1])),
    "r zero depth": json.dumps(good(r=[0, 0, 0.01])),
    "r deep": json.dumps(good(r=[0, 0, 7])),
    "r string": json.dumps(good(r=[0, 0, "1"])),
}
# A 400-digit integer: math.isfinite() raises OverflowError on it, which must still end as a plain ValueError.
HUGE = "9" * 400
OVERFLOW = {
    "q huge int": json.dumps(good()).replace('"q": [0.0,', f'"q": [{HUGE},', 1),
    "e huge int": json.dumps(good()).replace('"e": [0.0,', f'"e": [{HUGE},', 1),
    "r huge int": json.dumps(good()).replace('"r": [0.1,', f'"r": [{HUGE},', 1),
    "q huge negative int": json.dumps(good()).replace('"q": [0.0,', f'"q": [-{HUGE},', 1),
    "q float overflow": json.dumps(good()).replace('"q": [0.0,', '"q": [1e999,', 1),
}
BAD.update(OVERFLOW)


@pytest.mark.parametrize("name", list(BAD))
def test_hostile_or_broken_messages_are_rejected(name):
    with pytest.raises(ValueError):
        rig.parse_body_message(BAD[name])


def test_oversized_messages_are_rejected_before_parsing():
    padded = json.dumps(good()) + " " * 6200
    assert len(padded.encode()) > rig.MAX_BODY_BYTES
    with pytest.raises(ValueError, match="large"):
        rig.parse_body_message(padded)
    assert rig.MAX_BODY_BYTES == 6144
    with pytest.raises(ValueError):
        rig.parse_body_message(None)  # type: ignore[arg-type]


# --- helpers for sockets and HTTP -----------------------------------------------------------------------
def masked(opcode, payload, fin=True):
    key = os.urandom(4)
    body = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    n = len(payload)
    b0 = (0x80 if fin else 0) | opcode
    if n < 126:
        head = bytes([b0, 0x80 | n])
    elif n < 65536:
        head = bytes([b0, 0x80 | 126]) + struct.pack("!H", n)
    else:
        head = bytes([b0, 0x80 | 127]) + struct.pack("!Q", n)
    return head + key + body


def handshake(srv, path="/ws/rig", origin="auto", host=None):
    sock = socket.create_connection(("127.0.0.1", srv.port), timeout=10)
    origin = f"http://127.0.0.1:{srv.port}" if origin == "auto" else origin
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: {host or f'127.0.0.1:{srv.port}'}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}",
        "Sec-WebSocket-Version: 13",
        f"Cookie: realx_token={TEST_TOKEN}",  # what a browser sends after the first page load
    ]
    if origin:
        lines.append(f"Origin: {origin}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return sock, head.decode(), rest


class Reader:
    """Reads server frames (text and close) from a socket."""

    def __init__(self, sock, rest=b""):
        self.sock, self.buf = sock, rest

    def frame(self, timeout=5.0):
        """(opcode, payload) of the next frame, or None when the peer closed the connection."""
        end = time.time() + timeout
        while True:
            if len(self.buf) >= 2:
                n, pos = self.buf[1] & 0x7F, 2
                if n == 126 and len(self.buf) >= 4:
                    (n,), pos = struct.unpack("!H", self.buf[2:4]), 4
                if n < 126 or pos > 2:
                    if len(self.buf) >= pos + n:
                        op, payload = self.buf[0] & 0x0F, self.buf[pos : pos + n]
                        self.buf = self.buf[pos + n :]
                        return op, payload
            self.sock.settimeout(max(0.05, end - time.time()))
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise AssertionError("timed out waiting for a frame") from None
            except OSError:
                return None
            if not chunk:
                return None
            self.buf += chunk

    def until(self, kind, timeout=8.0):
        """The first text message whose "type" is `kind`."""
        end = time.time() + timeout
        while time.time() < end:
            f = self.frame(timeout=max(0.1, end - time.time()))
            if f is None:
                raise AssertionError(f"connection closed before a {kind!r} message")
            if f[0] == ws.OP_TEXT:
                msg = json.loads(f[1])
                if msg["type"] == kind:
                    return msg
        raise AssertionError(f"no {kind!r} message within {timeout}s")

    def closed_with(self, timeout=5.0):
        """Close code if the server sent a close frame, 'eof' if it just hung up. Fails on a timeout."""
        end = time.time() + timeout
        while time.time() < end:
            f = self.frame(timeout=max(0.1, end - time.time()))
            if f is None:
                return "eof"
            if f[0] == ws.OP_CLOSE:
                return struct.unpack("!H", f[1][:2])[0] if len(f[1]) >= 2 else 1005
        raise AssertionError("connection was not closed")


def get(srv, path, headers=None, method="GET", host=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
    c.request(method, path, headers={"Host": host or f"127.0.0.1:{srv.port}", **(headers or {})})
    r = c.getresponse()
    out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
    c.close()
    return out


@pytest.fixture()
def server():
    """A server in body mode: no video pipeline, so these tests need no model or camera."""
    from realx.server import Engine, Server

    srv = Server(Engine(source="demo:static", mode="body"), port=0)
    srv.start()
    yield srv
    srv.stop()


def body_text(**over):
    return json.dumps(good(**over))


# --- /mp routes ---------------------------------------------------------------------------------------
def test_wasm_runtime_files_are_served_from_a_whitelist(server):
    wasm_dir = ROOT / "src/realx/web/mp/wasm"
    names = sorted(p.name for p in wasm_dir.iterdir() if re.fullmatch(r"[a-z0-9_]+\.(js|wasm)", p.name))
    assert names, "the MediaPipe runtime is bundled"
    for name in names:
        status, h, data = get(server, f"/mp/wasm/{name}")
        assert status == 200, name
        assert h["content-type"].startswith("application/wasm" if name.endswith(".wasm") else "text/javascript")
        assert h["x-content-type-options"] == "nosniff"
        assert len(data) == (wasm_dir / name).stat().st_size
    for bad in ("nope.js", "../avatar.html", "..%2favatar.html", "%2e%2e/avatar.html", "vision_wasm_internal.wasm/", "a%20b.js", ""):
        assert get(server, f"/mp/wasm/{bad}")[0] == 404, bad
    assert get(server, "/mp/wasm")[0] == 404


@pytest.fixture()
def fake_models(tmp_path, monkeypatch):
    """Three small stand-ins for the MediaPipe models, with matching pinned hashes. Nothing is downloaded."""
    from realx import models, server as server_mod

    monkeypatch.setenv("REALX_MODELS_DIR", str(tmp_path))
    contents = {}
    for key in ("mp_face", "mp_pose", "mp_hand"):
        spec = models.MANIFEST[key]
        data = (key + "-bytes-").encode() * 100
        (tmp_path / spec.filename).write_bytes(data)
        monkeypatch.setitem(models.MANIFEST, key, dataclasses.replace(spec, sha256=hashlib.sha256(data).hexdigest()))
        contents[spec.filename] = data
    monkeypatch.setattr(server_mod, "ensure_model", models.ensure_model)
    return contents


def test_model_files_are_served_after_a_hash_check(server, fake_models):
    for name, data in fake_models.items():
        status, h, body = get(server, f"/mp/models/{name}")
        assert status == 200 and body == data, name
        assert h["content-type"].startswith("application/octet-stream")
    for bad in ("face_detection_yunet_2023mar.onnx", "../models/x", "%2e%2e/x", "inswapper_128.onnx", "face_landmarker.task/", ""):
        assert get(server, f"/mp/models/{bad}")[0] == 404, bad


def test_a_tampered_or_unavailable_model_is_a_503_and_never_served(server, fake_models, tmp_path, monkeypatch):
    from realx import models, server as server_mod

    name = models.MANIFEST["mp_pose"].filename
    (tmp_path / name).write_bytes(b"tampered")
    status, _, body = get(server, f"/mp/models/{name}")
    assert status == 503 and b"tampered" not in body and "error" in json.loads(body)

    def boom(*_a, **_k):
        raise models.ModelError("offline")

    hand = models.MANIFEST["mp_hand"].filename
    assert get(server, f"/mp/models/{hand}")[0] == 200  # verified once, now cached in memory
    monkeypatch.setattr(server_mod, "ensure_model", boom)
    assert get(server, f"/mp/models/{hand}")[0] == 200, "a cached, verified model needs no second download"
    assert get(server, f"/mp/models/{models.MANIFEST['mp_face'].filename}")[0] == 503, "an uncached model is refused"
    # a fresh server has an empty cache, so even the hand model is refused there
    from realx.server import Engine, Server

    fresh = Server(Engine(source="demo:static", mode="body"), port=0)
    fresh.start()
    try:
        assert get(fresh, f"/mp/models/{hand}")[0] == 503
    finally:
        fresh.stop()


def test_mp_routes_apply_the_same_host_and_site_checks(server, fake_models):
    name = next(iter(fake_models))
    assert get(server, f"/mp/models/{name}", host="evil.example")[0] == 403
    assert get(server, "/mp/wasm/vision_wasm_internal.js", host="evil.example")[0] == 403
    assert get(server, f"/mp/models/{name}", headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    c = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    c.request("POST", f"/mp/models/{name}", body=b"x", headers={"Host": f"127.0.0.1:{server.port}", "Content-Type": "application/json"})
    assert c.getresponse().status == 404


# --- policy headers -----------------------------------------------------------------------------------
# --- publishing ---------------------------------------------------------------------------------------
def _wait_until_idle(server):
    deadline = time.time() + 5
    while time.time() < deadline and server.engine.stats()["body"]["publishing"]:
        time.sleep(0.05)
    assert not server.engine.stats()["body"]["publishing"], "the publisher slot must be released"


# --- body mode ----------------------------------------------------------------------------------------
class FakeCamera:
    """Stands in for the Python camera: counts how often it is opened and closed."""

    def __init__(self):
        self.opened = 0
        self.closed = threading.Event()
        self.close_count = 0

    def source(self):
        self.opened += 1
        self.closed.clear()
        cam = self

        class Frames:
            def __iter__(self):
                return self

            def __next__(self):
                time.sleep(0.01)
                return FrameContext(pixels=np.zeros((48, 64, 3), np.uint8))

            def close(self):
                cam.close_count += 1
                cam.closed.set()

        return Frames()


# --- caching, downloads and who may open the camera page ------------------------------------------------
def test_pinned_assets_are_cacheable_and_everything_else_is_not(server, fake_models):
    name = next(iter(fake_models))
    for path in ("/mp/wasm/vision_wasm_internal.js", "/mp/wasm/vision_wasm_internal.wasm", f"/mp/models/{name}"):
        status, h, _ = get(server, path)
        assert status == 200 and h["cache-control"] == "private, max-age=3600", path
    for path in ("/", "/facemesh.bundle.js", "/cloud", "/cloud.bundle.js", "/api/safety"):
        status, h, _ = get(server, path)
        assert status == 200 and h["cache-control"] == "no-store", path
    status, h, _ = get(server, "/mp/models/nope.task")
    assert status == 404 and h["cache-control"] == "no-store", "errors are never cached"


def test_a_slow_download_of_one_model_does_not_block_the_others(server, fake_models, monkeypatch):
    from realx import models, server as server_mod

    slow_started, release = threading.Event(), threading.Event()

    def ensure(key, *a, **k):
        if key == "mp_pose":
            slow_started.set()
            release.wait(20)  # a model "still downloading"
        return models.ensure_model(key)

    monkeypatch.setattr(server_mod, "ensure_model", ensure)
    pose, hand, face = (models.MANIFEST[k].filename for k in ("mp_pose", "mp_hand", "mp_face"))
    slow = {}
    t = threading.Thread(target=lambda: slow.update(r=get(server, f"/mp/models/{pose}")))
    t.start()
    try:
        assert slow_started.wait(5)
        started = time.time()
        assert get(server, f"/mp/models/{hand}")[0] == 200
        assert get(server, f"/mp/models/{face}")[0] == 200
        assert time.time() - started < 5, "other models were served while the pose download was still running"
        assert t.is_alive(), "the slow request really was still waiting"
    finally:
        release.set()
        t.join(20)
    assert slow["r"][0] == 200 and slow["r"][2] == fake_models[pose]


def post_config(srv, changes):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    c.request("POST", "/api/config", body=json.dumps(changes), headers={"Host": f"127.0.0.1:{srv.port}", "Content-Type": "application/json"})
    r = c.getresponse()
    r.read()
    c.close()
    return r.status


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
@pytest.mark.parametrize("dest", [None, "document", "iframe"])
def test_the_camera_page_cannot_be_opened_from_another_site(server, site, dest):
    headers = {"Sec-Fetch-Site": site, **({"Sec-Fetch-Dest": dest} if dest else {})}
    for path in ("/avatar?track=1&publish=1", "/avatar", "/"):
        assert get(server, path, headers=headers)[0] == 403, (path, site, dest)
