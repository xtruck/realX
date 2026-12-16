"""The active background photo reaches the avatar page (for its lighting) as a tiny same-origin picture."""
import json

from realx.rig import rig_message


def test_rig_message_carries_the_background_only_when_given():
    assert "background" not in rig_message(1, 0.0, (0, 0), [])
    msg = rig_message(1, 0.0, (0, 0), [], None, {"url": "/avatar/background.png?v=3"})
    assert msg["background"] == {"url": "/avatar/background.png?v=3"}
    json.dumps(msg)
