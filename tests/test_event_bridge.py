from __future__ import annotations

import unittest

from aif.protocol import Modality, to_jsonable
from aif.surfaces.event_bridge import to_input_event


class EventBridgeTests(unittest.TestCase):
    def test_voice_events_use_voice_modality(self):
        for kind in ("wake", "voice"):
            event = to_input_event({"kind": kind, "text": "你好"})
            self.assertEqual(event.modality, Modality.VOICE)
            self.assertEqual(event.meta["text"], "你好")
            self.assertTrue(event.event_id.startswith("evt"))

    def test_click_uses_pointer(self):
        event = to_input_event({"kind": "click", "x": 10, "y": 20})
        self.assertEqual(event.modality, Modality.POINTER)
        self.assertEqual(event.payload["x"], 10)

    def test_tick_is_unspecified(self):
        event = to_input_event({"kind": "tick"})
        self.assertEqual(event.modality, Modality.UNSPECIFIED)

    def test_event_is_serializable(self):
        event = to_input_event({"kind": "wake", "text": "hi"})
        data = to_jsonable(event)
        self.assertEqual(data["payload_type"], "interaction.wake")
        self.assertEqual(data["source"], "interaction")


if __name__ == "__main__":
    unittest.main()
