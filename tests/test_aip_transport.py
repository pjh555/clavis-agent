from __future__ import annotations

import unittest

from aif.aip import (AipSupervisor, Heartbeat, InProcessTransport,
                     LoopbackTransport, ReconnectPolicy, TimeoutPolicy)


class AipTransportTests(unittest.TestCase):
    def test_in_process_dispatch_and_close(self):
        transport = InProcessTransport(lambda cmd: {"ok": True, "echo": cmd})
        self.assertTrue(transport.is_connected())
        self.assertEqual(transport.send({"command": "ping"})["echo"]["command"], "ping")
        transport.close()
        self.assertFalse(transport.is_connected())
        with self.assertRaises(ConnectionError):
            transport.send({"command": "ping"})

    def test_loopback_records_commands(self):
        transport = LoopbackTransport()
        transport.send({"command": "task", "task_id": "t1"})
        self.assertEqual(transport.sent[0]["task_id"], "t1")

    def test_heartbeat_tracks_misses(self):
        heartbeat = Heartbeat(interval=10, max_misses=2)
        heartbeat.observe(100)
        self.assertTrue(heartbeat.check(105))
        self.assertTrue(heartbeat.check(111))
        self.assertFalse(heartbeat.check(122))
        heartbeat.observe(130)
        self.assertEqual(heartbeat.misses, 0)

    def test_reconnect_backoff(self):
        policy = ReconnectPolicy(base_delay=0.5, max_delay=2.0)
        self.assertEqual(policy.next_delay(), 0.5)
        self.assertEqual(policy.next_delay(), 1.0)
        self.assertEqual(policy.next_delay(), 2.0)
        self.assertEqual(policy.next_delay(), 2.0)
        policy.reset()
        self.assertEqual(policy.attempts, 0)

    def test_supervisor_reconnects_on_failure(self):
        transports = []

        def factory():
            transport = InProcessTransport(lambda cmd: {"ok": True})
            transports.append(transport)
            return transport

        supervisor = AipSupervisor(factory, reconnect=ReconnectPolicy(base_delay=1))
        first = supervisor.transport
        first.close()
        result = supervisor.send({"command": "ping"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["retry_after"], 1)
        self.assertIsNot(supervisor.transport, first)
        self.assertEqual(supervisor.send({"command": "pong"})["ok"], True)

    def test_timeout_policy(self):
        policy = TimeoutPolicy(seconds=2)
        self.assertFalse(policy.expired(100, 101))
        self.assertTrue(policy.expired(100, 103))


if __name__ == "__main__":
    unittest.main()
