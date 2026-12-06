from __future__ import annotations

import unittest

from aif.terminal.deepseek_routes import (
    DeepSeekRouteDependencies, register_deepseek_routes,
)
from aif.terminal.http_router import HttpRouter
from aif.terminal.transfer_routes import (
    TransferRouteDependencies, register_transfer_routes,
)


class ProviderRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        register_deepseek_routes(self.router, DeepSeekRouteDependencies(
            capabilities=lambda: {"ok": True},
            list_files=lambda purpose: {"purpose": purpose},
            delete_file=lambda file_id: {"id": file_id},
            search=lambda q, c, content, question: {"query": q, "count": c},
            fetch=lambda url: {"url": url},
            ocr=lambda path, purpose: {"path": path},
            asr=lambda path: {"path": path},
            tts=lambda text, voice: {"text": text, "voice": voice},
            upload_file=lambda path, purpose: {"path": path}))

    def test_capabilities(self):
        r = self.router.dispatch("GET", "/v1/deepseek/capabilities", {}, lambda: {})
        self.assertTrue(r.body["ok"])

    def test_search_body(self):
        r = self.router.dispatch("POST", "/v1/deepseek/search", {},
                                 lambda: {"query": "天气", "count": 3})
        self.assertEqual(r.body["query"], "天气")
        self.assertEqual(r.body["count"], 3)

    def test_delete_template(self):
        r = self.router.dispatch("DELETE", "/v1/deepseek/files/f1", {}, lambda: {})
        self.assertEqual(r.body["id"], "f1")


class TransferRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        register_transfer_routes(self.router, TransferRouteDependencies(
            devices=lambda: {"ok": True},
            jobs=lambda limit: [{"id": limit}],
            get_job=lambda job_id: {"id": job_id},
            send=lambda path, device, remote: {"ok": True, "path": path},
            pull=lambda remote, device, local: {"ok": True, "remote": remote},
            receive=lambda ip, port: {"ok": True, "ip": ip, "port": port},
            cancel=lambda job_id: True))

    def test_device_and_jobs(self):
        self.assertTrue(self.router.dispatch("GET", "/v1/transfer/devices", {}, lambda: {}).body["ok"])
        r = self.router.dispatch("GET", "/v1/transfer/jobs?limit=5", {}, lambda: {})
        self.assertEqual(r.body["jobs"], [{"id": 5}])

    def test_send_status(self):
        r = self.router.dispatch("POST", "/v1/transfer/send", {},
                                 lambda: {"path": "/tmp/a"})
        self.assertEqual(r.status, 200)

    def test_cancel_template(self):
        r = self.router.dispatch("POST", "/v1/transfer/jobs/j1/cancel", {}, lambda: {})
        self.assertTrue(r.body["ok"])


if __name__ == "__main__":
    unittest.main()
