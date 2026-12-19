"""The "mfcam" virtual-camera backend: realX's side of a native Windows 11 Media Foundation camera.

Why it exists: the WhatsApp app from the Microsoft Store lists only cameras made with `MFCreateVirtualCamera`; the
DirectShow cameras (OBS, pyvirtualcam, Softcam) are invisible to it. The native source lives in `native/vcam_mf`
and runs inside the Windows Frame Server. It cannot reach this process directly, so realX serves finished pictures
on a named pipe and the native source reads them.

Safety (the same order as every other backend, see `realx.vcam`)
    * This module only ever sees pictures that `VirtualCamera.prepare` already marked: the visible label bar and the
      watermark are drawn *before* `send`. Nothing here draws or removes them.
    * The pipe name is a constant. No path, DLL or pipe name is taken from a request, a settings file or the picture.
    * The pipe is created with FILE_FLAG_FIRST_PIPE_INSTANCE: if another process already owns the name, `open` fails
      instead of sharing it, so a stranger cannot sit on the name and feed unmarked pictures to the camera.
    * Nothing leaves this computer: a local pipe has no network side (PIPE_REJECT_REMOTE_CLIENTS).

Wire format (little endian), one message per picture
    header, 32 bytes: magic b"RXMF", u32 version (1), u32 width, u32 height, u32 pixel format (1 = NV12),
                      u64 sequence number, u32 payload size
    payload: NV12, width*height luma bytes then width*height/2 interleaved U/V bytes.
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import numpy as np

from realx.vcam import VcamError

PIPE_NAME = r"\\.\pipe\realx-mfcam-v1"
MAGIC = b"RXMF"
VERSION = 1
FORMAT_NV12 = 1
HEADER = struct.Struct("<4sIIIIQI") if False else __import__("struct").Struct("<4sIIIIQI")  # 32 bytes
assert HEADER.size == 32


def rgb_to_nv12(rgb: np.ndarray) -> bytes:
    """RGB uint8 HxWx3 -> NV12 bytes (BT.601 limited range, fixed-point integer math)."""
    if rgb.dtype != np.uint8 or rgb.ndim != 3 or rgb.shape[2] != 3:
        raise VcamError("bad_frame", "frame must be HxWx3 uint8 RGB")
    h, w = rgb.shape[:2]
    if h % 2 or w % 2:
        raise VcamError("bad_frame", "NV12 needs an even width and height")

    out = np.empty(h * w * 3 // 2, dtype=np.uint8)
    r = rgb[:, :, 0].astype(np.int32)
    g = rgb[:, :, 1].astype(np.int32)
    b = rgb[:, :, 2].astype(np.int32)

    y_plane = out[: h * w].reshape(h, w)
    y_val = ((66 * r + 129 * g + 25 * b + 128) >> 8) + 16
    np.clip(y_val, 16, 235, out=y_val)
    y_plane[:] = y_val

    # Downsample RGB 2x2 before computing chroma (4x fewer operations than full-res chroma).
    r2 = (r[0::2, 0::2] + r[0::2, 1::2] + r[1::2, 0::2] + r[1::2, 1::2] + 2) >> 2
    g2 = (g[0::2, 0::2] + g[0::2, 1::2] + g[1::2, 0::2] + g[1::2, 1::2] + 2) >> 2
    b2 = (b[0::2, 0::2] + b[0::2, 1::2] + b[1::2, 0::2] + b[1::2, 1::2] + 2) >> 2

    u_val = ((-38 * r2 - 74 * g2 + 112 * b2 + 128) >> 8) + 128
    v_val = ((112 * r2 - 94 * g2 - 18 * b2 + 128) >> 8) + 128
    np.clip(u_val, 16, 240, out=u_val)
    np.clip(v_val, 16, 240, out=v_val)

    uv_plane = out[h * w :].reshape(h // 2, w)
    uv_plane[:, 0::2] = u_val
    uv_plane[:, 1::2] = v_val
    return out.tobytes()


def pack_message(rgb: np.ndarray, sequence: int) -> bytes:
    payload = rgb_to_nv12(rgb)
    h, w = rgb.shape[:2]
    return HEADER.pack(MAGIC, VERSION, w, h, FORMAT_NV12, sequence, len(payload)) + payload


def parse_header(blob: bytes) -> dict:
    magic, version, w, h, fmt, seq, size = HEADER.unpack(blob[: HEADER.size])
    if magic != MAGIC or version != VERSION:
        raise VcamError("bad_frame", "unknown mfcam message")
    return {"width": w, "height": h, "format": fmt, "sequence": seq, "size": size}


def find_register_exe() -> Path | None:
    """Locate `realx_vcam_register.exe` from fixed, safe application locations only."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "vcam_mf" / "realx_vcam_register.exe")
    candidates.append(
        Path(__file__).resolve().parents[2] / "native" / "vcam_mf" / "build" / "Release" / "realx_vcam_register.exe"
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def diagnose_vcam() -> dict[str, Any]:
    """Return safe, non-sensitive virtual camera capability and registration diagnostics."""
    win_build: int | None = None
    if sys.platform == "win32":
        try:
            win_build = int(sys.getwindowsversion().build)
        except Exception:
            win_build = None
    helper = find_register_exe()
    probe: dict[str, Any] | None = None
    if sys.platform == "win32" and helper is not None:
        try:
            proc = subprocess.run(
                [str(helper), "probe"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            first_line = (proc.stdout or "").strip().splitlines()[0] if (proc.stdout or "").strip() else ""
            if first_line:
                parsed = json.loads(first_line)
                if isinstance(parsed, dict):
                    probe = {
                        "ok": bool(parsed.get("ok")),
                        "clsid_registered": bool(parsed.get("clsid_registered")),
                        "dll_exists": bool(parsed.get("dll_exists")),
                        "mf_ok": bool(parsed.get("mf_ok")),
                        "hresult": str(parsed.get("hresult") or ""),
                    }
        except Exception:
            probe = None

    return {
        "platform": sys.platform,
        "windows_build": win_build,
        "win11_mf_supported": bool(sys.platform == "win32" and win_build is not None and win_build >= 22000),
        "pyvirtualcam_installed": importlib.util.find_spec("pyvirtualcam") is not None,
        "mfcam_helper_found": helper is not None,
        "mfcam_probe": probe,
    }


# -- Windows named pipe (ctypes, no extra dependency) ---------------------------------------------------------------

_PIPE_ACCESS_OUTBOUND = 0x2
_FIRST_INSTANCE = 0x00080000
_PIPE_TYPE_BYTE = 0x0
_PIPE_NOWAIT = 0x1
_PIPE_REJECT_REMOTE = 0x8
_ERROR_PIPE_CONNECTED = 535
_ERROR_NO_DATA = 232
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class MfCamBackend:
    """A `realx.vcam.Backend`: serves pictures to the native Media Foundation source. Never blocks the sender thread."""

    name = "mfcam"

    def __init__(self, pipe_name: str = PIPE_NAME, auto_register: bool | None = None) -> None:
        self._pipe_name = pipe_name  # only tests change it; the config has no field for it
        self._auto_register = (pipe_name == PIPE_NAME) if auto_register is None else bool(auto_register)
        self._k32 = None
        self._handle: int | None = None
        self._helper: subprocess.Popen[str] | None = None
        self._client = False
        self._seq = 0
        self._size = (0, 0)

    def _start_helper(self) -> None:
        if not self._auto_register:
            return
        helper = find_register_exe()
        if helper is None:
            return
        proc = subprocess.Popen(
            [str(helper), "run"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        line_box: list[str] = []

        def _read_first() -> None:
            if proc.stdout is not None:
                line_box.append(proc.stdout.readline())

        t = threading.Thread(target=_read_first, daemon=True)
        t.start()
        t.join(timeout=5.0)

        if not line_box or not line_box[0].strip():
            self._stop_helper(proc)
            raise VcamError("device_unavailable", "Media Foundation camera helper timed out")

        try:
            msg = json.loads(line_box[0])
        except ValueError as exc:
            self._stop_helper(proc)
            raise VcamError("device_unavailable", "Media Foundation camera helper returned invalid status") from exc

        if msg.get("event") == "error":
            detail = str(msg.get("detail") or "unknown")
            self._stop_helper(proc)
            raise VcamError("device_unavailable", f"Media Foundation camera failed ({detail})")
        if msg.get("event") != "ready":
            self._stop_helper(proc)
            raise VcamError("device_unavailable", "Media Foundation camera did not become ready")

        self._helper = proc

    @staticmethod
    def _stop_helper(proc: subprocess.Popen[str] | None) -> None:
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def open(self, width: int, height: int, fps: float) -> None:
        if sys.platform != "win32":
            raise VcamError("backend_missing", "the Media Foundation camera exists on Windows only")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateNamedPipeW.restype = ctypes.c_void_p
        k32.CreateNamedPipeW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                         ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        k32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        k32.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        buf = max(width * height * 3 // 2 + HEADER.size, 1 << 16) * 2
        class _SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("nLength", ctypes.c_uint32),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", ctypes.c_int),
            ]

        sd = ctypes.c_void_p(None)
        sa_ptr = None
        try:
            adv = ctypes.WinDLL("advapi32", use_last_error=True)
            adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
                ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32),
            ]
            adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int
            # SYSTEM, Builtin Admins, Owner/current user: GA; LOCAL SERVICE (FrameServer): GR
            sddl = "D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;OW)(A;;GR;;;LS)"
            if adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
                sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), sd.value, 0)
                sa_ptr = ctypes.byref(sa)
        except Exception:
            sd = ctypes.c_void_p(None)
            sa_ptr = None

        try:
            handle = k32.CreateNamedPipeW(self._pipe_name, _PIPE_ACCESS_OUTBOUND | _FIRST_INSTANCE,
                                          _PIPE_TYPE_BYTE | _PIPE_NOWAIT | _PIPE_REJECT_REMOTE, 1, buf, 0, 0, sa_ptr)
        finally:
            if sd.value:
                k32.LocalFree.argtypes = [ctypes.c_void_p]
                k32.LocalFree.restype = ctypes.c_void_p
                k32.LocalFree(sd)
        if handle in (None, _INVALID_HANDLE):
            raise VcamError("device_unavailable", "the mfcam pipe is already in use by another process")
        self._k32, self._handle, self._size = k32, handle, (width, height)
        try:
            self._start_helper()
        except Exception:
            self.close()
            raise

    def _poll_client(self) -> bool:
        assert self._k32 is not None and self._handle is not None
        if self._client:
            return True
        ok = self._k32.ConnectNamedPipe(self._handle, None)
        if ok or ctypes.get_last_error() == _ERROR_PIPE_CONNECTED:
            self._client = True
        return self._client

    def send(self, frame_rgb: np.ndarray) -> None:
        if self._handle is None or not self._poll_client():
            return  # nobody is reading: the picture is simply not delivered
        if frame_rgb.shape[1::-1] != self._size:
            raise VcamError("bad_frame", "picture size differs from the camera size")
        self._seq += 1
        msg = pack_message(frame_rgb, self._seq)
        written = ctypes.c_uint32(0)
        ok = self._k32.WriteFile(self._handle, msg, len(msg), ctypes.byref(written), None)
        if not ok or written.value != len(msg):
            if ctypes.get_last_error() == _ERROR_NO_DATA or not ok:  # the reader went away: wait for the next one
                self._k32.DisconnectNamedPipe(self._handle)
                self._client = False
            # a partial write on a full pipe is dropped on purpose; the reader resynchronises on the next header

    def connected(self) -> bool | None:
        return self._client if self._handle is not None else None

    def close(self) -> None:
        helper, self._helper = self._helper, None
        self._stop_helper(helper)
        handle, self._handle = self._handle, None
        self._client = False
        if handle is not None and self._k32 is not None:
            try:
                self._k32.DisconnectNamedPipe(handle)
            except Exception:
                pass
            try:
                self._k32.CloseHandle(handle)
            except Exception:
                pass
