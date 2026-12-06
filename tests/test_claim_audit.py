from __future__ import annotations

import unittest

from aif.cognitive.claim_audit import audit_claims


class ClaimAuditTests(unittest.TestCase):
    def test_supported_number_and_cited_url(self):
        audit = audit_claims(
            "用户有 3 条消息，来源 https://example.com",
            {"messages": 3},
            [{"url": "https://example.com"}])
        self.assertTrue(audit.ok)
        self.assertEqual(audit.supported_numbers, 1)

    def test_unsupported_number_and_url(self):
        audit = audit_claims(
            "增长了 42%，来源 https://evil.example",
            {"messages": 3})
        self.assertFalse(audit.ok)
        self.assertIn("42%", audit.unsupported_numbers)
        self.assertIn("https://evil.example", audit.unsupported_urls)
        self.assertIn("42%", audit.unsupported_numbers)

    def test_quote_date_version_are_checked(self):
        audit = audit_claims(
            '文档写着“未经证实的引文”，时间是 2026-12-01，版本 v9.9.9',
            {"version": "1.2.3"})
        self.assertFalse(audit.ok)
        self.assertTrue(audit.unsupported_quotes)
        self.assertIn("2026-12-01", audit.unsupported_dates)
        self.assertIn("v9.9.9", audit.unsupported_versions)


if __name__ == "__main__":
    unittest.main()
