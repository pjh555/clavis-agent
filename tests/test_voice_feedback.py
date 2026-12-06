from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.terminal.voice_feedback import VoiceFeedbackStore


class VoiceFeedbackTests(unittest.TestCase):
    def test_auto_metrics_and_human_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            store = VoiceFeedbackStore(Path(temp) / "aif.sqlite3")
            store.record("pb_1", "/tmp/a.wav", {"peak": 1000, "rms": 100,
                                                "audible": True})
            record = store.get("pb_1")
            self.assertEqual(record["audible"], 1)
            self.assertIsNone(record["human_audible"])
            confirmed = store.confirm("pb_1", True, "heard it")
            self.assertTrue(confirmed["human_audible"])
            self.assertEqual(store.get("pb_1")["human_audible"], 1)
            self.assertEqual(store.latest()["playbacks"][0]["playback_id"], "pb_1")


if __name__ == "__main__":
    unittest.main()
