"""The Media Foundation camera's realX side: colour conversion, message format and the local pipe."""

from __future__ import annotations

import sys
import time

import numpy as np
import pytest

from realx import mfcam
from realx.vcam import BACKENDS, VcamError, VirtualCamera, VirtualCameraConfig, make_backend


def test_backend_is_known_and_built_by_make_backend():
    assert "mfcam" in BACKENDS
    backend = make_backend(VirtualCameraConfig(backend="mfcam"))
    assert backend.name == "mfcam"


def test_the_config_has_no_field_that_names_a_pipe_or_a_dll():
    fields = set(VirtualCameraConfig.__dataclass_fields__)
    assert not {f for f in fields if "pipe" in f}
    assert mfcam.PIPE_NAME.startswith("\\\\.\\pipe\\")


def test_nv12_size_and_known_colours():
    black = mfcam.rgb_to_nv12(np.zeros((4, 4, 3), np.uint8))
    white = mfcam.rgb_to_nv12(np.full((4, 4, 3), 255, np.uint8))
    assert len(black) == 4 * 4 * 3 // 2
    assert set(black[:16]) == {16} and set(white[:16]) == {235}
    assert set(black[16:]) == {128} and set(white[16:]) == {128}  # grey has neutral chroma


def test_nv12_red_has_high_v():
    red = np.zeros((2, 2, 3), np.uint8)
    red[:, :, 0] = 255
    out = mfcam.rgb_to_nv12(red)
    assert out[4] < 128 < out[5]  # U below, V above neutral


@pytest.mark.parametrize("shape", [(3, 4, 3), (4, 3, 3), (4, 4), (4, 4, 4)])
def test_bad_shapes_are_refused(shape):
    with pytest.raises(VcamError):
        mfcam.rgb_to_nv12(np.zeros(shape, np.uint8))


def test_message_header_round_trip():
    frame = np.zeros((8, 16, 3), np.uint8)
    msg = mfcam.pack_message(frame, 7)
    head = mfcam.parse_header(msg)
    assert head == {"width": 16, "height": 8, "format": 1, "sequence": 7, "size": 16 * 8 * 3 // 2}
    assert len(msg) == mfcam.HEADER.size + head["size"]
    with pytest.raises(VcamError):
        mfcam.parse_header(b"XXXX" + msg[4:])


def test_the_virtual_camera_marks_the_picture_before_the_backend_sees_it():
    class Spy:
        name = "mfcam"
        seen = None

        def open(self, w, h, fps): ...
        def send(self, frame): Spy.seen = frame.copy()
        def connected(self): return None
        def close(self): ...

    cam = VirtualCamera(VirtualCameraConfig(enabled=True, backend="mfcam", width=64, height=64, fps=60),
                        backend_factory=lambda cfg: Spy())
    cam.start()
    try:
        cam.offer(np.full((64, 64, 3), 200, np.uint8))
        for _ in range(100):
            if Spy.seen is not None:
                break
            time.sleep(0.02)
    finally:
        cam.stop()
    assert Spy.seen is not None
    assert (Spy.seen != 200).any()  # the label bar changed the picture: nothing leaves bare


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes of this kind exist on Windows only")
def test_a_reader_receives_whole_pictures_over_the_pipe_and_a_second_owner_is_refused(tmp_path):
    name = rf"\\.\pipe\realx-mfcam-test-{time.time_ns()}"
    backend = mfcam.MfCamBackend(name)
    backend.open(16, 8, 30)
    try:
        assert backend.connected() is False
        other = mfcam.MfCamBackend(name)
        with pytest.raises(VcamError):
            other.open(16, 8, 30)  # FILE_FLAG_FIRST_PIPE_INSTANCE: nobody else may own the name
        frame = np.full((8, 16, 3), 90, np.uint8)
        backend.send(frame)  # no reader yet: dropped quietly
        with open(name, "rb", buffering=0) as reader:
            backend.send(frame)
            assert backend.connected() is True
            backend.send(frame)
            blob = reader.read(mfcam.HEADER.size + 16 * 8 * 3 // 2)
        head = mfcam.parse_header(blob)
        assert (head["width"], head["height"], head["format"]) == (16, 8, 1)
        assert len(blob) == mfcam.HEADER.size + head["size"]
    finally:
        backend.close()
    assert backend.connected() is None


def test_diagnose_vcam_returns_safe_structure():
    doc = mfcam.diagnose_vcam()
    assert doc["platform"] == sys.platform
    assert isinstance(doc["win11_mf_supported"], bool)
    assert isinstance(doc["pyvirtualcam_installed"], bool)
    assert isinstance(doc["mfcam_helper_found"], bool)
    assert doc["mfcam_probe"] is None or isinstance(doc["mfcam_probe"], dict)
    if sys.platform == "win32" and doc["mfcam_helper_found"] and doc["mfcam_probe"] is not None:
        probe = doc["mfcam_probe"]
        for key in ("ok", "clsid_registered", "dll_exists", "mf_ok"):
            assert isinstance(probe[key], bool), f"expected bool for mfcam_probe[{key}]"

