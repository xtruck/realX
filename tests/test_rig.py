import base64
import math
import os
import struct

import numpy as np
import pytest

from realx import ws
from realx.rig import TRACKED, RigSolver, hello_message, rig_message
from realx.types import Face


def make_face(track_id=1, center=(320, 240), size=160, yaw=0.0, pitch_ratio=0.5, roll=0.0, smile=1.0):
    """A face whose 5 landmarks follow the geometry the solver assumes."""
    iod = size * 0.4
    c = np.array(center, dtype=float)
    axis = np.array([math.cos(roll), math.sin(roll)])
    down = np.array([-axis[1], axis[0]])
    eye_mid = c - down * size * 0.1
    e0, e1 = eye_mid - axis * iod / 2, eye_mid + axis * iod / 2
    mouth_mid = eye_mid + down * iod * 1.1
    nose = eye_mid + axis * math.sin(yaw) * 0.6 * iod + down * (iod * 1.1) * pitch_ratio
    half = iod * 0.4 * smile
    lm = np.array([e0, e1, nose, mouth_mid - axis * half, mouth_mid + axis * half])
    box = np.array([c[0] - size / 2, c[1] - size / 2, c[0] + size / 2, c[1] + size / 2])
    return Face(bbox=box, landmarks=lm, track_id=track_id)


def settle(solver, **kw):
    for _ in range(25):
        out = solver.solve([make_face(**kw)], (640, 480))
    return out[0]


def test_neutral_face_reads_as_neutral_after_calibration():
    s = settle(RigSolver())
    assert abs(s["yaw"]) < 0.05 and abs(s["pitch"]) < 0.05 and abs(s["roll"]) < 0.05
    assert s["depth"] == pytest.approx(1.0, abs=0.01) and s["smile"] == pytest.approx(0.0, abs=0.05)


def test_head_turn_tilt_and_nod_have_the_documented_signs():
    solver = RigSolver()
    settle(solver)
    right = solver.solve([make_face(yaw=0.5)], (640, 480))[0]
    left = solver.solve([make_face(yaw=-0.5)], (640, 480))[0]
    assert right["yaw"] > 0.3 > -left["yaw"] * 0 and left["yaw"] < -0.3  # toward image right is positive
    tilt = solver.solve([make_face(roll=0.4)], (640, 480))[0]
    assert tilt["roll"] == pytest.approx(0.4, abs=0.02)  # top of head toward image right is positive
    up = solver.solve([make_face(pitch_ratio=0.38)], (640, 480))[0]
    down = solver.solve([make_face(pitch_ratio=0.62)], (640, 480))[0]
    assert up["pitch"] > 0.1 and down["pitch"] < -0.1


def test_smile_and_depth_follow_the_face():
    solver = RigSolver()
    settle(solver)
    wide = solver.solve([make_face(smile=1.4)], (640, 480))[0]
    assert wide["smile"] > 0.2
    near = solver.solve([make_face(size=240)], (640, 480))[0]
    assert near["depth"] == pytest.approx(1.5, abs=0.05)


def test_position_is_normalized_and_biggest_face_comes_first():
    solver = RigSolver()
    faces = [make_face(1, (100, 100), 60), make_face(2, (480, 360), 200)]
    out = solver.solve(faces, (640, 480))
    assert [f["id"] for f in out] == [2, 1]
    assert out[0]["x"] == pytest.approx(0.5, abs=0.01) and out[0]["y"] == pytest.approx(0.5, abs=0.01)


def test_bad_input_never_produces_nan_or_crashes():
    solver = RigSolver()
    bad = make_face()
    bad.landmarks[2] = np.nan
    out = solver.solve([bad, Face(bbox=np.array([5, 5, 5, 5.0]), track_id=3), Face(bbox=np.zeros(4))], (640, 480))
    assert len(out) == 1 and all(math.isfinite(v) for v in out[0].values() if isinstance(v, float))
    flat = make_face()
    flat.landmarks[1] = flat.landmarks[0]  # zero eye distance
    assert solver.solve([flat], (640, 480))[0]["yaw"] == 0.0


def test_messages_carry_numbers_and_an_honest_provenance_statement_only():
    msg = rig_message(7, 1.23456789, (640, 480), [{"id": 1, "yaw": 0.123456789, "predicted": False}])
    assert msg["faces"][0]["yaw"] == 0.1235 and msg["type"] == "rig"
    hello = hello_message("9.9")
    assert hello["provenance"]["synthetic"] is True and hello["provenance"]["real_person_likeness"] is False
    assert hello["tracked"] == list(TRACKED) and "blink" not in hello["tracked"]


# --- websocket framing -------------------------------------------------------------
def masked(opcode, payload, key=b"\x01\x02\x03\x04"):
    body = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    n = len(payload)
    head = bytes([0x80 | opcode, 0x80 | n]) if n < 126 else bytes([0x80 | opcode, 0x80 | 126]) + struct.pack("!H", n)
    return head + key + body


def test_accept_key_matches_the_rfc_example():
    assert ws.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


@pytest.mark.parametrize("n", [0, 5, 125, 126, 70000])
def test_text_frames_round_trip_all_length_forms(n):
    frame = ws.encode_text("a" * n)
    assert frame[0] == 0x81
    body = frame[{True: 2, False: 4}[n < 126] if n < 65536 else 10 :]
    assert body == b"a" * n


def test_client_frames_are_parsed_and_abuse_is_rejected():
    assert ws.parse_client_frame(masked(ws.OP_PING, b"hi")) == (ws.OP_PING, b"hi", 8)
    assert ws.parse_client_frame(masked(ws.OP_PING, b"hi")[:5]) is None
    with pytest.raises(ws.WebSocketError):
        ws.parse_client_frame(bytes([0x81, 0x02]) + b"hi")  # unmasked
    with pytest.raises(ws.WebSocketError):
        ws.parse_client_frame(bytes([0x81, 0x80 | 127]) + struct.pack("!Q", 1 << 40) + b"\0" * 4)  # huge
    with pytest.raises(ws.WebSocketError):
        ws.parse_client_frame(bytes([0x01, 0x80, 0, 0, 0, 0]))  # fragmented
    assert ws.valid_client_key(base64.b64encode(os.urandom(16)).decode())
    assert not ws.valid_client_key("short") and not ws.valid_client_key(None)


