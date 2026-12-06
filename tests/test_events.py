import tempfile
import unittest

from aif.events import EventStore
from aif.memory import ContextGraph
from aif.protocol import InputEvent, Modality, Task, TaskStatus, TerminalKind


class EventStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = EventStore(self.temp.name + "/aif.db")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_device_and_session(self):
        device = self.store.upsert_device("dev", name="here",
                                          terminal=TerminalKind.DESKTOP,
                                          platform="linux")
        self.assertEqual(device.device_id, "dev")
        session = self.store.upsert_session("s", device_id="dev", title="hello")
        self.assertEqual(session["title"], "hello")
        self.assertEqual(self.store.get_session("s")["device_id"], "dev")

    def test_event_roundtrip(self):
        event = InputEvent(session_id="s", device_id="d", modality=Modality.KEYBOARD,
                           payload_type="keyboard", payload={"text": "hi"})
        self.store.append_event(event)
        values = self.store.list_events("s")
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0]["event_id"], event.event_id)

    def test_task_lifecycle(self):
        task = Task(session_id="s", goal="do it", status=TaskStatus.CREATED)
        self.store.create_task(task)
        self.store.update_task(task.task_id, status=TaskStatus.RUNNING)
        stored = self.store.get_task(task.task_id)
        self.assertEqual(stored["status"], "running")
        self.assertEqual(len(self.store.list_tasks("s")), 1)

    def test_memory_fts(self):
        graph = ContextGraph(self.store)
        graph.remember_turn("s", "请记住：我喜欢深色主题。")
        hits = graph.recall("深色主题", session_id="s")
        self.assertTrue(hits)
        self.assertIn("深色主题", hits[0].value)
        block = graph.context_block("深色主题", session_id="s")
        self.assertIn("偏好", block)

    def test_durable_fact_recalls_across_sessions(self):
        graph = ContextGraph(self.store)
        graph.remember_turn("s1", "请记住：我的项目在 /tmp/project。")
        block = graph.context_block("项目", session_id="s2")
        self.assertIn("/tmp/project", block)

    def test_session_history_roundtrip(self):
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi", "reasoning_content": "r"},
            {"role": "user", "content": "again"},
        ]
        self.store.replace_messages("s", messages)
        loaded = self.store.load_messages("s")
        self.assertEqual([item["content"] for item in loaded], ["hello", "hi", "again"])
        self.assertEqual(loaded[1]["reasoning_content"], "r")

    def test_session_history_append_and_limit(self):
        self.store.append_messages("s", [{"role": "user", "content": "a"}])
        self.store.append_messages("s", [{"role": "assistant", "content": "b"}])
        self.assertEqual(len(self.store.load_messages("s")), 2)
        limited = self.store.load_messages("s", limit=1)
        self.assertEqual(limited[0]["content"], "b")

    def test_delete_task_can_purge_session_messages(self):
        task = Task(session_id="purge-s", goal="do it", status=TaskStatus.CREATED)
        self.store.create_task(task)
        self.store.append_messages("purge-s", [{"role": "user", "content": "hi"}])
        self.assertTrue(self.store.delete_task(task.task_id, purge_session=True))
        self.assertEqual(self.store.load_messages("purge-s"), [])

    def test_delete_task_removes_steps_and_events(self):
        task = Task(session_id="s", goal="do it", status=TaskStatus.CREATED)
        self.store.create_task(task)
        self.store.append_agent_event("test", task_id=task.task_id,
                                      payload={"x": 1})
        self.assertTrue(self.store.delete_task(task.task_id))
        self.assertIsNone(self.store.get_task(task.task_id))
        self.assertEqual(self.store.list_agent_events(
            task_id=task.task_id), [])

    def test_audit(self):
        self.store.audit("capability", "execute", "run_shell", risk="high",
                         allowed=False, detail={"command": "id"})
        row = self.store._conn.execute("SELECT * FROM audit").fetchone()
        self.assertEqual(row["target"], "run_shell")
        self.assertEqual(row["allowed"], 0)


if __name__ == "__main__":
    unittest.main()
