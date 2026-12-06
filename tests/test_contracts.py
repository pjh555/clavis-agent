from __future__ import annotations

import unittest

from aif.contracts import ApprovalView, ToolResult
from aif.errors import ErrorKind
from aif.terminal.failure import classify_error


class ContractTests(unittest.TestCase):
    def test_tool_result_round_trip(self):
        value = ToolResult(False, error="denied", kind=ErrorKind.PERMISSION_DENIED,
                           trace_id="trace_1")
        self.assertEqual(ToolResult.from_dict(value.as_dict()), value)

    def test_approval_view_from_task(self):
        task = {"task_id": "t1", "session_id": "s1", "goal": "send",
                "meta": {"trace_id": "trace_1"}}
        step = {"step_id": "step1", "capability": "send_file_to_device",
                "risk": "high", "arguments_preview": "{}"}
        proof = {"id": "a1", "issued_at": 10.0, "expires_at": 20.0,
                 "binding": {"target": {"device": "phone"}}}
        view = ApprovalView.from_task(task, step, proof)
        self.assertEqual(view.id, "a1")
        self.assertEqual(view.target["device"], "phone")
        self.assertEqual(view.as_dict()["trace_id"], "trace_1")

    def test_error_kind_mapping(self):
        self.assertEqual(classify_error("需要用户确认"), ErrorKind.NEEDS_APPROVAL)
        self.assertEqual(classify_error("找不到控件"), ErrorKind.GROUNDING_ERROR)
        self.assertEqual(classify_error(None), ErrorKind.NONE)


if __name__ == "__main__":
    unittest.main()
