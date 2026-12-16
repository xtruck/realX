"""Fixed error codes and the stop state: what the control room tells a person, and that the old `error` text still works."""

from __future__ import annotations


import pytest

from realx.errors import classify, stop_state

pytestmark = pytest.mark.raw_http

TOKEN = "err-token-0123456789abcdefghij"


@pytest.mark.parametrize(
    "message, code, retryable",
    [
        ("cannot open camera 0. Close other apps using it and check Windows Settings > Privacy > Camera allows desktop apps.", "camera_unavailable", True),
        ("camera stopped delivering frames", "camera_stalled", True),
        ("cannot open video C:/x.mp4", "video_unreadable", False),
        ("The video source stopped.", "source_ended", True),
        ("model face_mesh is not downloaded", "model_not_ready", True),
        ("ValueError: bad shape (3, 4)", "engine_error", True),
        ("something nobody planned for", "unknown", True),
    ],
)
def test_messages_get_a_fixed_code(message, code, retryable):
    info = classify(message)
    assert info.code == code and info.retryable is retryable
    assert info.title and info.hint and info.detail.startswith(message[:20])


def test_no_error_means_no_info():
    assert classify(None) is None and classify("") is None


def test_detail_is_clipped_and_codes_are_a_closed_set():
    info = classify("cannot open camera 0 " + "x" * 5000)
    assert len(info.detail) <= 200 and info.code == "camera_unavailable"
    codes = {classify(m).code for m in ("cannot open camera", "camera stopped delivering frames", "cannot open video", "video source stopped", "a model", "E: x", "zzz")}
    assert codes == {"camera_unavailable", "camera_stalled", "video_unreadable", "source_ended", "model_not_ready", "engine_error", "unknown"}


def test_hints_never_blame_the_user_with_raw_exception_text():
    info = classify("RuntimeError: C:\\Users\\someone\\secret\\path failed")
    assert "someone" not in info.title and "someone" not in info.hint


@pytest.mark.parametrize("alive, requested, state, retry", [(False, False, "stopped", False), (False, True, "stopped", False),
                                                            (True, False, "running", False), (True, True, "pending", True)])
def test_stop_state(alive, requested, state, retry):
    assert stop_state(alive, requested) == {"state": state, "retryable": retry}


# --- session state ----------------------------------------------------------------------------------------------------

from realx.errors import ErrorInfo, session_state  # noqa: E402

_RETRY = ErrorInfo("camera_stalled", "t", "h", True)
_FATAL = ErrorInfo("video_unreadable", "t", "h", False)
_RUN = {"state": "running", "retryable": False}
_PEND = {"state": "pending", "retryable": True}
_STOPPED = {"state": "stopped", "retryable": False}


@pytest.mark.parametrize(
    "running, frames, error, stop, expected",
    [
        (False, 0, None, _STOPPED, "stopped"),
        (False, 50, None, _STOPPED, "stopped"),
        (True, 0, None, _RUN, "connecting"),
        (True, 1, None, _RUN, "live"),
        (True, 99, _RETRY, _RUN, "reconnecting"),
        (True, 0, _RETRY, _RUN, "reconnecting"),
        (True, 5, _FATAL, _RUN, "failed"),
        (True, 5, None, _PEND, "stopping"),
        (True, 5, _RETRY, _PEND, "stopping"),
    ],
)
def test_session_state_table(running, frames, error, stop, expected):
    assert session_state(running, frames, error, stop) == expected
