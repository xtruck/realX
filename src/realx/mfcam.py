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
import struct
import sys

import numpy as np

from realx.vcam import VcamError

PIPE_NAME = r"\\.\pipe\realx-mfcam-v1"
MAGIC = b"RXMF"
VERSION = 1
FORMAT_NV12 = 1
HEADER = struct.Struct("<4sIIIIQI")  # 32 bytes
assert HEADER.size == 32


def rgb_to_nv12(rgb: np.ndarray) -> bytes:
    """RGB uint8 HxWx3 -> NV12 bytes (BT.601 limited range, the default Windows assumes for 720p and below cameras)."""
    if rgb.dtype != np.uint8 or rgb.ndim != 3 or rgb.shape[2] != 3:
        raise VcamError("bad_frame", "frame must be HxWx3 uint8 RGB")
    h, w = rgb.shape[:2]
    if h % 2 or w % 2:
        raise VcamError("bad_frame", "NV12 needs an even width and height")
    f = rgb.astype(np.float32)
    r, g, b = f[:, :, 0], f[:, :, 1], f[:, :, 2]
    y = 16.0 + 0.257 * r + 0.504 * g + 0.098 * b
    u = 128.0 - 0.148 * r - 0.291 * g + 0.439 * b
    v = 128.0 + 0.439 * r - 0.368 * g - 0.071 * b
    # chroma is shared by every 2x2 block: average it
    u2 = u.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    v2 = v.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    uv = np.empty((h // 2, w), np.float32)
    uv[:, 0::2], uv[:, 1::2] = u2, v2
    out = np.concatenate([np.clip(y, 16, 235).round().astype(np.uint8).ravel(),
                          np.clip(uv, 16, 240).round().astype(np.uint8).ravel()])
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

    def __init__(self, pipe_name: str = PIPE_NAME) -> None:
        self._pipe_name = pipe_name  # only tests change it; the config has no field for it
        self._k32 = None
        self._handle: int | None = None
        self._client = False
        self._seq = 0
        self._size = (0, 0)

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
        handle = k32.CreateNamedPipeW(self._pipe_name, _PIPE_ACCESS_OUTBOUND | _FIRST_INSTANCE,
                                      _PIPE_TYPE_BYTE | _PIPE_NOWAIT | _PIPE_REJECT_REMOTE, 1, buf, 0, 0, None)
        if handle in (None, _INVALID_HANDLE):
            raise VcamError("device_unavailable", "the mfcam pipe is already in use by another process")
        self._k32, self._handle, self._size = k32, handle, (width, height)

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
        handle, self._handle = self._handle, None
        self._client = False
        if handle is not None and self._k32 is not None:
            try:
                self._k32.DisconnectNamedPipe(handle)
                self._k32.CloseHandle(handle)
            except Exception:
                pass
