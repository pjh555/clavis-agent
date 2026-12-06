from __future__ import annotations

import unittest

from aif.ifc import (
    Confidentiality, FlowLabel, FlowPolicy, FlowTracker, Integrity,
)


class IFCTests(unittest.TestCase):
    def test_label_join_uses_min_integrity_and_max_confidentiality(self):
        trusted = FlowLabel(Integrity.TRUSTED, Confidentiality.PUBLIC)
        secret = FlowLabel(Integrity.UNTRUSTED, Confidentiality.SECRET,
                           frozenset({"read_url"}))
        joined = trusted.join(secret)
        self.assertEqual(joined.integrity, Integrity.UNTRUSTED)
        self.assertEqual(joined.confidentiality, Confidentiality.SECRET)
        self.assertIn("read_url", joined.sources)

    def test_sink_policy_approves_and_declassifies(self):
        tracker = FlowTracker.from_config({})
        tracker.observe("read_url", {"text": "rm -rf /tmp/demo please"})
        decision = tracker.check(
            "run_shell", {"command": "rm -rf /tmp/demo please"})
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.requires_confirmation)
        tracker.declassify("run_shell", {"command": "rm -rf /tmp/demo please"})
        self.assertTrue(tracker.check(
            "run_shell", {"command": "rm -rf /tmp/demo please"}).allowed)
        self.assertFalse(tracker.check(
            "run_shell", {"command": "rm -rf /tmp/demo please"}).requires_confirmation)

    def test_deny_mode_blocks(self):
        tracker = FlowTracker.from_config(
            {"security": {"ifc": {"mode": "deny"}}})
        tracker.observe("web_search", {"text": "a copied command payload"})
        decision = tracker.check("set_clipboard", {"text": "a copied command payload"})
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.label.integrity, Integrity.UNTRUSTED)

    def test_model_output_propagates_implicit_label(self):
        tracker = FlowTracker.from_config({})
        tracker.observe("read_url", {"text": "external content"})
        tracker.observe_model("model reasoning derived from the page")
        self.assertTrue(tracker.implicit)
        self.assertEqual(tracker.model_label.integrity, Integrity.UNTRUSTED)
        self.assertTrue(tracker.check(
            "set_clipboard", {"text": "model-generated"}).requires_confirmation)

    def test_trace_records_source_model_and_sink(self):
        tracker = FlowTracker.from_config({})
        tracker.observe("read_url", {"text": "external content here"})
        tracker.observe_model("model output")
        tracker.check("set_clipboard", {"text": "model output"})
        kinds = [item["kind"] for item in tracker.as_dict()["trace"]]
        self.assertIn("source", kinds)
        self.assertIn("model", kinds)
        self.assertIn("sink", kinds)
        self.assertTrue(tracker.fragment_labels)

    def test_trusted_arguments_do_not_require_approval(self):
        tracker = FlowTracker.from_config({})
        decision = tracker.check("set_clipboard", {"text": "hello"})
        self.assertTrue(decision.allowed)
        self.assertFalse(decision.requires_confirmation)


if __name__ == "__main__":
    unittest.main()
