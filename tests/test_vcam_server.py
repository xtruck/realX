"""The studio page hands finished pictures to the virtual camera through the local server.

A fake driver stands in for OBS Virtual Camera. What matters here: every route needs the token and the same host/origin
checks as the rest, a picture is only accepted while the camera is open, hostile pictures are refused before they are
decoded, and what reaches the driver has been marked by `VirtualCamera.prepare` (never the raw picture).
"""

from __future__ import annotations

import http.client
import json
import time

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from realx.server import MAX_FRAME, Engine, Server, _jpeg_dims  # noqa: E402
from realx.vcam import VcamError, _fit  # noqa: E402

pytestmark = pytest.mark.raw_http

TOKEN = "vcam-server-token-abcdef0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeDriver:
    name = "fake"

    def __init__(self, fail_open: str | None = None) -> None:
        self.fail_open, self.opened, self.closed, self.frames = fail_open, None, False, []

    def open(self, width, height, fps):
        if self.fail_open:
            raise VcamError(self.fail_open)
        self.opened = (width, height, fps)

    def send(self, frame_rgb):
        self.frames.append(frame_rgb.copy())

    def connected(self):
        return None

    def close(self):
        self.closed = True


@pytest.fixture
def rig():
    driver = FakeDriver()
    engine = Engine()
    engine.vcam_backend_factory = lambda _config: driver
    srv = Server(engine, port=0, token=TOKEN)
    srv.start()
    yield srv, driver
    srv.stop()


def call(srv, method, path, body=None, headers=None, auth=True):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    h = {"Host": f"127.0.0.1:{srv.port}", **(AUTH if auth else {}), **(headers or {})}
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def post_json(srv, path, payload, **kw):
    return call(srv, "POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"}, **kw)


def jpeg(w=320, h=180, colour=(40, 90, 200)):
    img = np.zeros((h, w, 3), np.uint8)
    img[:] = colour
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


def post_frame(srv, data, ctype="image/jpeg", **kw):
    return call(srv, "POST", "/api/vcam/frame", data, {"Content-Type": ctype}, **kw)


def wait_for(cond, secs=5.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_status_is_off_before_anything_starts(rig):
    srv, _ = rig
    status, body = call(srv, "GET", "/api/vcam/status")
    assert status == 200 and json.loads(body)["state"] == "off"


def test_a_picture_is_refused_while_the_camera_is_closed(rig):
    srv, driver = rig
    assert post_frame(srv, jpeg())[0] == 409
    assert driver.frames == []


def test_start_opens_the_driver_and_a_picture_reaches_it_marked(rig):
    srv, driver = rig
    status, body = post_json(srv, "/api/vcam/start", {"width": 640, "height": 360, "fps": 30})
    state = json.loads(body)
    assert status == 200 and state["state"] == "running" and driver.opened == (640, 360, 30.0)
    raw = jpeg(640, 360)
    assert post_frame(srv, raw)[0] == 204
    assert wait_for(lambda: driver.frames), "the picture never reached the driver"
    sent = driver.frames[0]
    assert sent.shape == (360, 640, 3) and sent.dtype == np.uint8
    plain = _fit(cv2.cvtColor(cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB), 640, 360)
    assert not np.array_equal(sent, plain), "the driver got the picture without the label and watermark"


def test_a_driver_that_cannot_open_is_reported_and_no_picture_is_taken(rig):
    srv, _ = rig
    srv.engine.vcam_backend_factory = lambda _config: FakeDriver(fail_open="device_unavailable")
    status, body = post_json(srv, "/api/vcam/start", {})
    reply = json.loads(body)
    assert status == 200 and reply["state"] == "error" and reply["error"] == "device_unavailable"
    assert post_frame(srv, jpeg())[0] == 409


@pytest.mark.parametrize(
    "settings",
    [{"hack": 1}, {"width": True}, {"width": 641.5}, {"width": 15, "height": 360}, {"width": 6000}, {"fps": 0}, {"fps": "30"}, {"width": 642}],
)
def test_bad_settings_are_refused(rig, settings):
    srv, driver = rig
    assert post_json(srv, "/api/vcam/start", settings)[0] == 400
    assert driver.opened is None


def test_a_request_cannot_name_an_unlisted_driver_or_a_library_path(rig):
    srv, driver = rig
    for payload in ({"backend": "softcam"}, {"softcam_dll": "C:\\evil.dll"}, {"backend": "C:\\evil.dll"}, {"backend": 123}):
        assert post_json(srv, "/api/vcam/start", payload)[0] == 400, payload
    assert driver.opened is None


def test_start_allows_whitelisted_pyvirtualcam_and_mfcam_backends(rig):
    srv, _ = rig
    seen_backends: list[str] = []

    def factory(cfg):
        seen_backends.append(cfg.backend)
        return FakeDriver()

    srv.engine.vcam_backend_factory = factory
    for b in ("pyvirtualcam", "mfcam"):
        st, body = post_json(srv, "/api/vcam/start", {"width": 1280, "height": 720, "fps": 30, "backend": b})
        assert st == 200 and json.loads(body)["state"] == "running"
    assert seen_backends == ["pyvirtualcam", "mfcam"]


def test_hostile_pictures_are_refused_before_decoding(rig):
    srv, driver = rig
    post_json(srv, "/api/vcam/start", {"width": 320, "height": 180})
    good = jpeg()
    assert post_frame(srv, good, ctype="image/png")[0] == 400
    assert post_frame(srv, good, ctype="text/plain")[0] == 400
    assert post_frame(srv, b"not a picture at all")[0] == 400
    assert post_frame(srv, b"")[0] == 400
    assert post_frame(srv, good[: len(good) // 2] + b"\x00" * 10)[0] in (400, 204)  # truncated data may or may not decode
    # a tiny file whose header claims 60000 x 60000 pixels must be refused without allocating the picture
    claim = bytearray(good)
    sof = claim.index(b"\xff\xc0")
    claim[sof + 5 : sof + 9] = (60000).to_bytes(2, "big") + (60000).to_bytes(2, "big")
    assert _jpeg_dims(bytes(claim)) == (60000, 60000)
    assert post_frame(srv, bytes(claim))[0] == 400
    # over the size limit: refused before the body is read, so the client sees either the 400 or the cut connection
    try:
        assert post_frame(srv, good + b"\x00" * MAX_FRAME)[0] == 400
    except ConnectionError:
        pass
    assert driver.frames == [] or all(f.shape == (180, 320, 3) for f in driver.frames)


def test_stop_closes_the_driver_and_later_pictures_are_refused(rig):
    srv, driver = rig
    post_json(srv, "/api/vcam/start", {"width": 320, "height": 180})
    status, body = post_json(srv, "/api/vcam/stop", {})
    assert status == 200 and json.loads(body)["state"] == "off" and driver.closed
    assert post_frame(srv, jpeg())[0] == 409


def test_stopping_the_engine_closes_the_camera(rig):
    srv, driver = rig
    post_json(srv, "/api/vcam/start", {"width": 320, "height": 180})
    srv.engine.stop()
    assert driver.closed and srv.engine.vcam_status()["state"] == "off"


def test_starting_again_closes_the_previous_camera_first(rig):
    srv, driver = rig
    post_json(srv, "/api/vcam/start", {"width": 320, "height": 180})
    first = driver
    srv.engine.vcam_backend_factory = lambda _config: FakeDriver()
    post_json(srv, "/api/vcam/start", {"width": 640, "height": 360})
    assert first.closed


@pytest.mark.parametrize("method,path", [("GET", "/api/vcam/status"), ("POST", "/api/vcam/start"), ("POST", "/api/vcam/stop"), ("POST", "/api/vcam/frame")])
def test_every_vcam_route_needs_the_token(rig, method, path):
    srv, driver = rig
    body = b"{}" if method == "POST" else None
    status, _ = call(srv, method, path, body, {"Content-Type": "application/json"}, auth=False)
    assert status == 401 and driver.opened is None


def test_foreign_origins_and_hosts_cannot_use_the_camera(rig):
    srv, driver = rig
    payload = json.dumps({}).encode()
    h = {"Content-Type": "application/json"}
    assert call(srv, "POST", "/api/vcam/start", payload, {**h, "Origin": "http://evil.example"})[0] == 403
    assert call(srv, "POST", "/api/vcam/start", payload, {**h, "Sec-Fetch-Site": "cross-site"})[0] == 403
    assert call(srv, "POST", "/api/vcam/start", payload, {**h, "Host": "evil.example"})[0] == 403
    assert driver.opened is None


def test_jpeg_header_reading():
    assert _jpeg_dims(jpeg(320, 180)) == (320, 180)
    assert _jpeg_dims(jpeg(33, 17)) == (33, 17)
    for bad in (b"", b"\xff\xd8", b"\xff\xd8\xff", b"GIF89a", b"\xff\xd8\xff\xe0\x00\x02", b"\xff\xd8\xff\xda\x00\x02", b"\x00" * 50):
        assert _jpeg_dims(bad) is None


def test_diagnose_route_requires_token_and_returns_report(rig):
    srv, _ = rig
    assert call(srv, "GET", "/api/vcam/diagnose", auth=False)[0] == 401
    status, body = call(srv, "GET", "/api/vcam/diagnose")
    doc = json.loads(body)
    assert status == 200
    assert "status" in doc and "diagnose" in doc


def test_binary_ws_vcam_streams_marked_raw_frame_and_rejects_closed(rig):
    import base64
    import os
    import socket
    import struct
    from realx import ws as rws
    from realx.server import RAW_FRAME_HEADER, RAW_FRAME_MAGIC

    srv, driver = rig
    assert call(srv, "GET", "/ws/vcam", auth=False)[0] == 401

    def open_ws():
        sock = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /ws/vcam HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{srv.port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)
        resp = sock.recv(4096)
        assert b"101 Switching Protocols" in resp
        return sock

    def send_masked_binary(sock, payload: bytes):
        mask = b"\x12\x34\x56\x78"
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | rws.OP_BINARY, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | rws.OP_BINARY, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | rws.OP_BINARY, 0x80 | 127, n)
        masked = rws._unmask(mask, payload)
        sock.sendall(head + mask + masked)

    # Closed camera -> server closes with 4009
    s_closed = open_ws()
    try:
        rgba = np.full((16, 32, 4), 180, np.uint8).tobytes()
        pkt = RAW_FRAME_HEADER.pack(RAW_FRAME_MAGIC, 32, 16, 1, 0, 1) + rgba
        send_masked_binary(s_closed, pkt)
        reply = s_closed.recv(64)
        assert reply[:2] == b"\x88\x02" and struct.unpack("!H", reply[2:4])[0] == 4009
    finally:
        s_closed.close()

    # Running camera -> marked RGB frame reaches driver
    post_json(srv, "/api/vcam/start", {"width": 32, "height": 16, "fps": 30})
    s_live = open_ws()
    try:
        rgba = np.full((16, 32, 4), 180, np.uint8).tobytes()
        pkt = RAW_FRAME_HEADER.pack(RAW_FRAME_MAGIC, 32, 16, 1, 0, 1) + rgba
        send_masked_binary(s_live, pkt)
        assert wait_for(lambda: driver.frames), "raw WS frame never reached driver"
        assert driver.frames[0].shape == (16, 32, 3)
        assert (driver.frames[0] != 180).any(), "label and watermark must mark WS frames"
    finally:
        s_live.close()

    # Unexpected exception inside vcam_raw_frame closes WS cleanly with 1011 (never HTTP 500)
    s_err = open_ws()
    orig_raw = srv.engine.vcam_raw_frame
    try:
        def boom(_blob):
            raise RuntimeError("simulated frame failure")

        srv.engine.vcam_raw_frame = boom
        rgba = np.full((16, 32, 4), 180, np.uint8).tobytes()
        pkt = RAW_FRAME_HEADER.pack(RAW_FRAME_MAGIC, 32, 16, 1, 0, 2) + rgba
        send_masked_binary(s_err, pkt)
        reply = s_err.recv(64)
        assert reply[:2] == b"\x88\x02" and struct.unpack("!H", reply[2:4])[0] == 1011
    finally:
        srv.engine.vcam_raw_frame = orig_raw
        s_err.close()
