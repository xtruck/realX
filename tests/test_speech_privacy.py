"""The studio never listens: no browser source asks for, plays, records, stores or sends sound.

Static check over every file in webapp/src, like the one for the camera tracker. (Comments may name
these calls, which is why they are stripped first.) The only media request is the camera, and it must
say `audio: false`.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted(p for p in (ROOT / "webapp/src").rglob("*.js"))
FORBIDDEN = [
    "MediaRecorder", "createScriptProcessor", "ScriptProcessor", "AudioWorklet", "audioWorklet",
    "createMediaStreamDestination", "MediaStreamDestination", "createMediaStreamSource", "AudioContext",
    "SpeechRecognition", "webkitSpeechRecognition", "decodeAudioData", "createBufferSource",
    "audio: true", "audio:true",
]


def _code(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(re.sub(r"(?<!:)//.*$", "", line) for line in text.splitlines())


def test_there_are_sources_to_check():
    assert len(SOURCES) >= 20, "webapp/src moved: update this privacy check"


def test_no_source_listens_records_or_plays_sound():
    for path in SOURCES:
        code = _code(path)
        for needle in FORBIDDEN:
            assert needle not in code, f"{path.name} uses {needle}"


def test_every_media_request_is_video_only():
    requests = [p for p in SOURCES if "getUserMedia(" in _code(p)]
    assert requests, "expected the camera helper to request a stream"
    for path in requests:
        code = _code(path)
        assert "audio: false" in code, f"{path.name} asks for media without saying audio: false"
