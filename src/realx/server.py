"""Local Photoreal Live Swap Studio server.

Binds to 127.0.0.1 only. Defences against a hostile web page or local process:
a per-run access token on every route, exact Host match (DNS rebinding), Sec-Fetch-Site/Origin
checks (cross-site embedding and CSRF), strict CSP, request size and time limits, and a connection cap.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlencode, urlparse

from realx import __version__
from realx import cloud_rental
from realx import hardware
from realx import log as rlog
from realx import mfcam
from realx import vidu
from realx import ws
from realx.models import BLOCKED, MANIFEST, ModelError, ensure_model
from realx.safety.consent import ConsentError
from realx.safety.facemesh_consent import FaceMeshConsent
from realx.vcam import VirtualCamera, VirtualCameraConfig, make_backend

log = rlog.get_logger("server")

MAX_JSON = 4096
MAX_VIDU_JSON = 6 * 1024 * 1024  # base64 reference image + generation metadata for /api/vidu/generate
MAX_FRAME = 3 * 1024 * 1024  # one JPEG picture for the virtual camera
RAW_FRAME_MAGIC = b"RXRF"
RAW_FRAME_HEADER = struct.Struct("<4sHHBBI")  # magic, width, height, fmt(1=RGBA,2=JPEG), flags, seq
MAX_WS_VCAM_FRAME = 1280 * 720 * 4 + 16
VCAM_MAX_SIDE = 4096  # checked in the JPEG header, before decoding, so a tiny file cannot claim a huge picture
MAX_CONNECTIONS = 16
SOCKET_TIMEOUT = 15.0
HEAD_DEADLINE = 10.0
TOKEN_COOKIE = "realx_token"
TOKEN_ENV = "REALX_TOKEN"
_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9._~-]{16,128}")
DRAIN_LIMIT = 64 * 1024
PERMISSIONS = "camera=(self), microphone=(), geolocation=()"
ASSET_MAX_AGE = 3600
MP_MODELS = ("mp_face", "mp_pose", "mp_hand", "mp_segmenter")
PREFETCH_MODELS = ("mp_face", "mp_pose", "mp_hand")
_WASM_NAME = re.compile(r"[a-z0-9_]+\.(js|wasm)")

_GZIP_LOCK = threading.Lock()
_GZIP_CACHE: dict[str, bytes] = {}


def resolve_token(explicit: str | None = None) -> str:
    """The access token: the argument, else REALX_TOKEN, else a fresh random one."""
    token = explicit if explicit is not None else os.environ.get(TOKEN_ENV)
    if not token:
        return secrets.token_urlsafe(32)
    if not _TOKEN_SHAPE.fullmatch(token):
        raise ValueError("the access token must be 16-128 characters from A-Z a-z 0-9 . _ ~ -")
    return token


def studio_csp() -> str:
    """Strict CSP for the local Photoreal Live Swap Studio: no inline scripts, no eval, local assets only."""
    return (
        "default-src 'none'; img-src 'self' blob: data:; connect-src 'self'; "
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'wasm-unsafe-eval'; "
        "base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'self'"
    )


def studio_gpu_csp() -> str:
    """The studio's CSP plus connections to the user's rented pod. Served only on /facemesh-gpu, so the plain studio stays closed."""
    return studio_csp().replace(
        "connect-src 'self';",
        "connect-src 'self' https: wss: http://127.0.0.1:* http://localhost:* ws://127.0.0.1:* ws://localhost:*;",
    )


def cloud_csp() -> str:
    """Strict CSP for the Cloud H100 Live Studio: allows HTTPS/WSS/localhost signaling to the user's rented pod."""
    return (
        "default-src 'none'; img-src 'self' blob: data:; media-src 'self' blob:; "
        "connect-src 'self' https: wss: http://127.0.0.1:* http://localhost:* ws://127.0.0.1:* ws://localhost:*; "
        "style-src 'self' 'unsafe-inline'; script-src 'self'; "
        "base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'self'"
    )


def _asset(name: str) -> bytes:
    return resources.files("realx.web").joinpath(name).read_bytes()


def _gzip_asset(name: str) -> bytes:
    with _GZIP_LOCK:
        cached = _GZIP_CACHE.get(name)
    if cached is not None:
        return cached
    packed = gzip.compress(_asset(name), compresslevel=6)
    with _GZIP_LOCK:
        return _GZIP_CACHE.setdefault(name, packed)


def _accepts_gzip(header: str | None) -> bool:
    allowed = None
    for part in (header or "").split(","):
        name, _, params = part.strip().partition(";")
        name = name.strip().lower()
        if name not in ("gzip", "x-gzip", "*"):
            continue
        q = 1.0
        params = params.strip().lower()
        if params.startswith("q="):
            try:
                q = float(params[2:])
            except ValueError:
                q = 0.0
        if name != "*" or allowed is None:
            allowed = q > 0
        if name != "*":
            break
    return bool(allowed)


class VcamNotRunning(Exception):
    """A picture arrived while no virtual camera is open (HTTP 409)."""


def _jpeg_dims(data: bytes) -> tuple[int, int] | None:
    """(width, height) read from the JPEG header without decoding, or None if this is not a JPEG we can size."""
    if data[:3] != b"\xff\xd8\xff":
        return None
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0x01, *range(0xD0, 0xDA)):  # markers without a length
            i += 2
            continue
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        if length < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):  # start of frame
            if i + 9 > n:
                return None
            return int.from_bytes(data[i + 7 : i + 9], "big"), int.from_bytes(data[i + 5 : i + 7], "big")
        if marker == 0xDA:  # start of scan reached with no frame header
            return None
        i += 2 + length
    return None


class Engine:
    """Lightweight session state holder for the browser-driven photoreal studio (zero background CPU overhead).

    It also owns the optional virtual camera. The studio page draws the picture; this only hands finished frames to the
    camera driver on this PC, after `VirtualCamera.prepare` has drawn the visible label and the watermark on each one.
    """

    def __init__(self, source: str = "browser", mode: str = "photoreal", **_kwargs) -> None:
        self.source = source
        self.mode = mode
        self.token_fixed = False
        self.stopped = False
        self._dedup = rlog.Dedup()
        self._vcam: VirtualCamera | None = None
        self._vcam_lock = threading.Lock()
        self.vcam_backend_factory = make_backend  # tests replace this with a fake driver

    def start(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True
        self.vcam_stop()

    # -- virtual camera (Zoom, Meet, Teams, OBS) ----------------------------------------------------------------

    def vcam_start(self, settings: dict) -> dict:
        """Open the virtual camera. A driver that cannot open is reported in the returned status, not raised."""
        unknown = set(settings) - {"width", "height", "fps", "backend"}
        if unknown:
            raise ValueError("unknown setting: " + ", ".join(sorted(map(str, unknown)))[:80])
        width, height = settings.get("width", 1280), settings.get("height", 720)
        fps = settings.get("fps", 30)
        backend = settings.get("backend", "pyvirtualcam")
        if not isinstance(backend, str) or backend not in ("pyvirtualcam", "mfcam"):
            raise ValueError("backend must be 'pyvirtualcam' or 'mfcam'")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (width, height, fps)):
            raise ValueError("width, height and fps must be numbers")
        if width != int(width) or height != int(height):
            raise ValueError("width and height must be whole numbers")
        # Only the fixed built-in backends above can be opened from a request: a request never names a DLL or a path.
        config = VirtualCameraConfig(enabled=True, backend=backend, width=int(width), height=int(height), fps=float(fps))
        cam = VirtualCamera(config, backend_factory=self.vcam_backend_factory)
        with self._vcam_lock:
            old, self._vcam = self._vcam, None
        if old is not None:
            old.stop()
        status = cam.start()
        if status["state"] == "running":
            with self._vcam_lock:
                self._vcam = cam
        return status

    def vcam_stop(self) -> dict:
        with self._vcam_lock:
            cam, self._vcam = self._vcam, None
        if cam is not None:
            cam.stop()
        return self.vcam_status()

    def vcam_status(self) -> dict:
        cam = self._vcam
        return cam.status() if cam is not None else {"enabled": False, "state": "off", "error": None}

    def vcam_frame(self, jpeg: bytes) -> None:
        cam = self._vcam
        if cam is None:
            raise VcamNotRunning("the virtual camera is not running")
        dims = _jpeg_dims(jpeg)
        if dims is None or not (16 <= min(dims) and max(dims) <= VCAM_MAX_SIDE):
            raise ValueError("the picture must be a JPEG between 16 and 4096 pixels on each side")
        import cv2
        import numpy as np

        bgr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if bgr is None:
            raise ValueError("the JPEG could not be decoded")
        cam.offer(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))

    def vcam_raw_frame(self, payload: bytes) -> None:
        cam = self._vcam
        if cam is None:
            raise VcamNotRunning("the virtual camera is not running")
        if len(payload) < RAW_FRAME_HEADER.size:
            raise ValueError("raw frame header too short")
        magic, width, height, fmt, _flags, _seq = RAW_FRAME_HEADER.unpack(payload[: RAW_FRAME_HEADER.size])
        if magic != RAW_FRAME_MAGIC:
            raise ValueError("invalid raw frame magic")
        if not (16 <= width <= 1920 and 16 <= height <= 1080):
            raise ValueError("raw frame dimensions out of range")
        body = payload[RAW_FRAME_HEADER.size :]
        if fmt == 1:
            expected = width * height * 4
            if len(body) != expected:
                raise ValueError("raw RGBA payload size mismatch")
            import numpy as np

            rgb = np.frombuffer(body, np.uint8).reshape(height, width, 4)[:, :, :3].copy()
            cam.offer(rgb)
        elif fmt == 2:
            self.vcam_frame(body)
        else:
            raise ValueError("unsupported raw frame format")


class _BoundedServer(ThreadingHTTPServer):
    """Caps simultaneous connections so slow clients cannot exhaust threads."""

    daemon_threads = True

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    if os.name == "nt":
        allow_reuse_address = False

        def server_bind(self) -> None:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    def handle_error(self, request, client_address) -> None:
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, OSError):
            log.debug("client connection ended: %s", type(exc).__name__)
            return
        log.error("unhandled error serving a request: %s", rlog.clip(f"{type(exc).__name__}: {exc}"))

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_handler(engine: Engine, port_getter, token: str):
    wasm_root = resources.files("realx.web").joinpath("mp/wasm")
    wasm_files = {p.name: p for p in wasm_root.iterdir() if _WASM_NAME.fullmatch(p.name)} if wasm_root.is_dir() else {}
    hw_lock = threading.Lock()
    hw_cache: dict = {"t": 0.0, "doc": None}
    facemesh_consent = FaceMeshConsent()

    def hardware_doc() -> dict:
        with hw_lock:
            if hw_cache["doc"] is None or time.monotonic() - hw_cache["t"] > 30.0:
                profile = hardware.detect()
                hw_cache["doc"] = hardware.to_dict(profile, hardware.recommend(profile))
                hw_cache["t"] = time.monotonic()
            return hw_cache["doc"]

    model_cache: dict[str, bytes] = {}
    model_locks = {key: threading.Lock() for key in MP_MODELS}

    def verified_model(key: str) -> bytes:
        spec = MANIFEST[key]
        with model_locks[key]:
            cached = model_cache.get(spec.sha256)
            if cached is not None:
                return cached
            data = ensure_model(key).read_bytes()
            if hashlib.sha256(data).hexdigest() != spec.sha256:
                raise ModelError(f"{spec.filename}: checksum mismatch")
            model_cache[spec.sha256] = data
            return data

    class Handler(BaseHTTPRequestHandler):
        server_version = "realX"
        sys_version = ""
        timeout = SOCKET_TIMEOUT
        _body_taken = False
        _head_timer: threading.Timer | None = None

        def _end_head_deadline(self) -> None:
            timer, self._head_timer = self._head_timer, None
            if timer is not None:
                timer.cancel()

        def handle_one_request(self) -> None:
            conn = self.connection

            def cut() -> None:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            self._head_timer = threading.Timer(HEAD_DEADLINE, cut)
            self._head_timer.daemon = True
            self._head_timer.start()
            try:
                super().handle_one_request()
            finally:
                self._end_head_deadline()

        def parse_request(self) -> bool:
            try:
                return super().parse_request()
            finally:
                self._end_head_deadline()

        def log_message(self, *args) -> None:
            pass

        def _static(self, name: str, content_type: str, extra: tuple[tuple[str, str], ...] = ()) -> None:
            gz = _accepts_gzip(self.headers.get("Accept-Encoding"))
            body = _gzip_asset(name) if gz else _asset(name)
            self.send_response(200)
            self._headers(content_type, len(body), encoding="gzip" if gz else None)
            for key, value in extra:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _headers(
            self,
            content_type: str,
            length: int | None = None,
            cache: bool = True,
            max_age: int | None = None,
            encoding: str | None = None,
        ) -> None:
            self.send_header("Content-Type", content_type)
            if length is not None:
                self.send_header("Content-Length", str(length))
            if encoding:
                self.send_header("Content-Encoding", encoding)
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Referrer-Policy", "no-referrer")
            if max_age is not None:
                self.send_header("Cache-Control", f"private, max-age={max_age}")
            elif cache:
                self.send_header("Cache-Control", "no-store")

        def _local_host(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            port = port_getter()
            return host in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            return origin.lower() in (f"http://127.0.0.1:{port_getter()}", f"http://localhost:{port_getter()}")

        def _not_cross_site(self) -> bool:
            return self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")

        def _supplied_tokens(self, allow_query: bool) -> list[tuple[str, str]]:
            found: list[tuple[str, str]] = []
            auth = self.headers.get("Authorization") or ""
            if auth[:7].lower() == "bearer ":
                found.append(("header", auth[7:].strip()))
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == TOKEN_COOKIE:
                    found.append(("cookie", value))
            if allow_query:
                for value in parse_qs(urlparse(self.path).query).get("token", []):
                    found.append(("query", value))
            return found

        def _auth_source(self, allow_query: bool) -> str | None:
            want = token.encode()
            for source, value in self._supplied_tokens(allow_query):
                if hmac.compare_digest(value.encode("utf-8", "replace"), want):
                    return source
            return None

        def _drain(self) -> None:
            if self.command != "POST" or self._body_taken or self.headers.get("Transfer-Encoding"):
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 0:
                    self.rfile.read(min(n, DRAIN_LIMIT))
            except (ValueError, OSError):
                pass
            self.close_connection = True

        def _deny(self, code: int, msg: str) -> None:
            self._drain()
            body = json.dumps({"error": msg}).encode()
            self.send_response(code)
            self._headers("application/json", len(body))
            if code == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: dict, code: int = 200) -> None:
            body = json.dumps(payload).encode()
            self.send_response(code)
            self._headers("application/json", len(body))
            self.end_headers()
            self.wfile.write(body)

        def _json_object(self) -> dict:
            if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
                raise ValueError("Content-Type must be application/json")
            body = json.loads(self._body(MAX_JSON) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            return body

        def _body(self, limit: int) -> bytes:
            self._body_taken = True
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("chunked uploads are not supported")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ValueError("invalid Content-Length") from None
            if n < 0 or n > limit:
                raise ValueError("request body too large")
            return self.rfile.read(n)

        def do_GET(self) -> None:
            try:
                self._get()
            except OSError:
                return
            except Exception:
                log.exception("unexpected error handling GET %s", rlog.clip(urlparse(self.path).path, 120))
                try:
                    self._deny(500, "internal error")
                except OSError:
                    pass

        def _get(self) -> None:
            if not self._local_host():
                return self._deny(403, "forbidden host")
            if not self._not_cross_site() or not self._same_origin():
                return self._deny(403, "cross-site requests are not allowed")
            source = self._auth_source(allow_query=True)
            if source is None:
                return self._deny(401, "access token required")
            path = urlparse(self.path).path
            if source == "query" and path in ("/", "/facemesh", "/facemesh-gpu", "/cloud", "/app"):
                return self._adopt_token(path)
            if path in ("/", "/facemesh"):
                self._static(
                    "facemesh.html",
                    "text/html; charset=utf-8",
                    (
                        ("Content-Security-Policy", studio_csp()),
                        ("Permissions-Policy", PERMISSIONS),
                        ("X-Frame-Options", "SAMEORIGIN"),
                    ),
                )
            elif path == "/facemesh-gpu":
                self._static(
                    "facemesh.html",
                    "text/html; charset=utf-8",
                    (
                        ("Content-Security-Policy", studio_gpu_csp()),
                        ("Permissions-Policy", PERMISSIONS),
                        ("X-Frame-Options", "SAMEORIGIN"),
                    ),
                )
            elif path == "/facemesh.bundle.js":
                self._static("facemesh.bundle.js", "text/javascript; charset=utf-8")
            elif path == "/cloud":
                self._static(
                    "cloud.html",
                    "text/html; charset=utf-8",
                    (
                        ("Content-Security-Policy", cloud_csp()),
                        ("Permissions-Policy", PERMISSIONS),
                        ("X-Frame-Options", "SAMEORIGIN"),
                    ),
                )
            elif path == "/cloud.bundle.js":
                self._static("cloud.bundle.js", "text/javascript; charset=utf-8")
            elif path == "/app":
                self._static(
                    "app.html",
                    "text/html; charset=utf-8",
                    (
                        ("Content-Security-Policy", cloud_csp()),
                        ("Permissions-Policy", PERMISSIONS),
                        ("X-Frame-Options", "SAMEORIGIN"),
                    ),
                )
            elif path == "/app.bundle.js":
                self._static("app.bundle.js", "text/javascript; charset=utf-8")
            elif path.startswith("/mp/wasm/"):
                self._mp_wasm(path[len("/mp/wasm/") :])
            elif path.startswith("/mp/models/"):
                self._mp_model(path[len("/mp/models/") :])
            elif path == "/favicon.ico":
                self.send_response(204)
                self._headers("image/x-icon", 0)
                self.end_headers()
            elif path == "/api/hardware":
                self._json(hardware_doc())
            elif path == "/api/facemesh/terms":
                self._json(facemesh_consent.terms())
            elif path == "/api/vcam/status":
                self._json(engine.vcam_status())
            elif path == "/api/vcam/diagnose":
                self._json({"status": engine.vcam_status(), "diagnose": mfcam.diagnose_vcam()})
            elif path == "/ws/vcam":
                self._ws_vcam()
            elif path == "/api/cloud/catalog":
                self._json(cloud_rental.catalog_doc())
            elif path == "/api/vidu/status":
                self._json(vidu.status_doc())
            elif path == "/api/safety":
                self._json(
                    {
                        "consent": "required before any real-person face or body synthesis",
                        "models": {
                            n: {"license": m.license, "commercial_ok": m.commercial_ok} for n, m in MANIFEST.items()
                        },
                        "blocked": BLOCKED,
                    }
                )
            else:
                self._deny(404, "not found")

        def _ws_vcam(self) -> None:
            upgrade = (self.headers.get("Upgrade") or "").strip().lower()
            key = self.headers.get("Sec-WebSocket-Key")
            if upgrade != "websocket" or not ws.valid_client_key(key):
                return self._deny(400, "invalid websocket upgrade")
            assert key is not None
            self.send_response(101, "Switching Protocols")
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", ws.accept_key(key))
            self.end_headers()
            self.close_connection = True
            conn = ws.Connection(self.connection, max_payload=MAX_WS_VCAM_FRAME, allow_binary=True)
            last_activity = time.monotonic()
            idle_limit = 120.0
            try:
                while not conn.closed and not engine.stopped:
                    msgs = conn.poll_messages(timeout=0.5)
                    if msgs:
                        last_activity = time.monotonic()
                        for opcode, data in msgs:
                            if opcode == ws.OP_BINARY:
                                engine.vcam_raw_frame(data)
                    elif time.monotonic() - last_activity > idle_limit:
                        conn.send_close(1000)
                        break
            except VcamNotRunning:
                conn.send_close(4009)
            except ValueError:
                conn.send_close(1003)
            except ws.WebSocketError as exc:
                conn.send_close(exc.code)
            except OSError:
                pass
            except Exception:
                log.exception("unexpected error in /ws/vcam")
                conn.send_close(1011)

        def _adopt_token(self, path: str) -> None:
            rest = {k: v for k, v in parse_qs(urlparse(self.path).query).items() if k != "token"}
            target = path + (("?" + urlencode(rest, doseq=True)) if rest else "")
            self.send_response(303)
            self.send_header("Location", target)
            self.send_header("Set-Cookie", f"{TOKEN_COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/")
            self.send_header("Content-Length", "0")
            self._headers("text/plain")
            self.end_headers()

        def _mp_wasm(self, name: str) -> None:
            entry = wasm_files.get(name)
            if entry is None:
                return self._deny(404, "not found")
            data = entry.read_bytes()
            self.send_response(200)
            self._headers(
                "application/wasm" if name.endswith(".wasm") else "text/javascript; charset=utf-8",
                len(data),
                max_age=ASSET_MAX_AGE,
            )
            self.end_headers()
            self.wfile.write(data)

        def _mp_model(self, name: str) -> None:
            key = next((k for k in MP_MODELS if MANIFEST[k].filename == name), None)
            if key is None:
                return self._deny(404, "not found")
            try:
                data = verified_model(key)
            except (ModelError, OSError) as exc:
                if engine._dedup.first(("model", key, str(exc))):
                    log.warning("model %s unavailable: %s: %s", key, type(exc).__name__, rlog.clip(exc))
                return self._deny(503, "model unavailable; run `realx models fetch` and reload")
            self.send_response(200)
            self._headers("application/octet-stream", len(data), max_age=ASSET_MAX_AGE)
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            self._body_taken = False
            if not self._local_host() or not self._same_origin() or not self._not_cross_site():
                return self._deny(403, "forbidden origin")
            if self._auth_source(allow_query=False) is None:
                return self._deny(401, "access token required")
            parsed = urlparse(self.path)
            try:
                if parsed.path == "/api/facemesh/consent":
                    body = self._json_object()
                    record = facemesh_consent.issue(body.get("sha256"), body.get("attested"), body.get("hours", 2.0))
                    self._json({"record": record, "seconds": record["expires_at"] - time.time()})
                elif parsed.path == "/api/facemesh/consent/check":
                    body = self._json_object()
                    left = facemesh_consent.check(body.get("record"), body.get("sha256"))
                    self._json({"ok": True, "seconds": left})
                elif parsed.path == "/api/facemesh/consent/check-batch":
                    self._json({"results": facemesh_consent.check_many(self._json_object().get("items"))})
                elif parsed.path == "/api/facemesh/consent/revoke":
                    facemesh_consent.revoke(self._json_object().get("record"))
                    self._json({"ok": True})
                elif parsed.path == "/api/vcam/start":
                    self._json(engine.vcam_start(self._json_object()))
                elif parsed.path == "/api/vcam/stop":
                    self._json_object()
                    self._json(engine.vcam_stop())
                elif parsed.path == "/api/vcam/frame":
                    if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "image/jpeg":
                        raise ValueError("Content-Type must be image/jpeg")
                    engine.vcam_frame(self._body(MAX_FRAME))
                    self.send_response(204)
                    self._headers("application/json", 0)
                    self.end_headers()
                elif parsed.path == "/api/cloud/quote":
                    body = self._json_object()
                    self._json(
                        cloud_rental.quote_rental(
                            body.get("tier_id", "rtx4090-24gb"),
                            body.get("minutes", 60),
                            body.get("engine", "personalive"),
                        )
                    )
                elif parsed.path == "/api/cloud/provision":
                    body = self._json_object()
                    self._json(
                        cloud_rental.provision_runpod_pod(
                            api_key=body.get("api_key", ""),
                            tier_id=body.get("tier_id", "rtx4090-24gb"),
                            engine_id=body.get("engine", "personalive"),
                            pod_name=body.get("pod_name", "realx-cloud-gpu"),
                        )
                    )
                elif parsed.path == "/api/cloud/terminate":
                    body = self._json_object()
                    self._json(
                        cloud_rental.terminate_runpod_pod(
                            api_key=body.get("api_key", ""),
                            pod_id=body.get("pod_id", ""),
                        )
                    )
                elif parsed.path == "/api/vidu/generate":
                    raw = self._body(MAX_VIDU_JSON)
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                    if not isinstance(body, dict):
                        raise ValueError("JSON body must be an object")
                    _, img_sha = vidu.decode_and_hash_image_data_uri(body.get("image_data_uri", ""))
                    # Structural safety gate: every real-person image sent to Vidu must have a valid signed consent record.
                    facemesh_consent.check(body.get("consent_record"), img_sha)
                    self._json(
                        vidu.submit_generation(
                            api_key=body.get("api_key"),
                            mode=body.get("mode", "reference2video"),
                            model=body.get("model", vidu.DEFAULT_MODEL),
                            image_data_uri=body.get("image_data_uri", ""),
                            prompt=body.get("prompt", ""),
                            duration=body.get("duration", 5),
                            resolution=body.get("resolution", "720p"),
                        )
                    )
                elif parsed.path == "/api/vidu/poll":
                    body = self._json_object()
                    self._json(
                        vidu.poll_task(
                            api_key=body.get("api_key"),
                            task_id=body.get("task_id", ""),
                        )
                    )
                else:
                    self._deny(404, "not found")
            except VcamNotRunning as exc:
                self._deny(409, str(exc)[:200])
            except (ValueError, json.JSONDecodeError, RecursionError) as exc:
                self._deny(400, str(exc)[:200])
            except ConsentError as exc:
                self._deny(403, str(exc)[:200])
            except OSError:
                return
            except Exception:
                log.exception("unexpected error handling POST %s", rlog.clip(parsed.path, 120))
                self._deny(500, "internal error")

    return Handler


class Server:
    def __init__(self, engine: Engine | None = None, port: int = 8765, token: str | None = None) -> None:
        self.engine = engine or Engine()
        self.token = resolve_token(token)
        self.engine.token_fixed = token is not None or bool(os.environ.get(TOKEN_ENV))
        self._httpd = _BoundedServer(("127.0.0.1", port), make_handler(self.engine, lambda: self.port, self.token))
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    def start(self) -> None:
        self.engine.start()
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        log.info("realx photoreal studio listening on http://127.0.0.1:%d/ (this computer only)", self.port)

    def stop(self) -> None:
        self.engine.stop()
        if self._thread:
            self._httpd.shutdown()
        self._httpd.server_close()
        log.info("realx photoreal studio stopped")
