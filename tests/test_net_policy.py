from __future__ import annotations

import socket
import unittest

from aif.net_policy import (
    FetchError, FetchResult, UnsafeUrlError, safe_fetch, validate_url,
)


def resolver_for(*ips: str):
    def resolve(host, port, type=socket.SOCK_STREAM):
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET,
             socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in ips
        ]
    return resolve


PUBLIC = resolver_for("93.184.216.34")
PRIVATE = resolver_for("127.0.0.1")


class ValidateUrlTests(unittest.TestCase):
    def test_public_url_is_accepted(self):
        target = validate_url("https://example.com/a?b=1", resolver=PUBLIC)
        self.assertEqual(target.host, "example.com")
        self.assertEqual(target.port, 443)
        self.assertEqual(target.path, "/a?b=1")
        self.assertEqual(target.ips, ("93.184.216.34",))
        self.assertEqual(target.host_header, "example.com")

    def test_loopback_and_private_are_rejected(self):
        for url in ("http://127.0.0.1/", "http://192.168.1.2/",
                    "http://10.0.0.1/", "http://169.254.169.254/latest"):
            with self.subTest(url=url):
                with self.assertRaises(UnsafeUrlError):
                    validate_url(url, resolver=PRIVATE)

    def test_ipv6_loopback_and_mapped_are_rejected(self):
        for address in ("::1", "::ffff:127.0.0.1"):
            with self.subTest(address=address):
                with self.assertRaises(UnsafeUrlError):
                    validate_url(f"http://[{address}]/",
                                 resolver=resolver_for(address))

    def test_localhost_and_internal_suffixes_are_rejected(self):
        for host in ("localhost", "printer.local", "service.internal"):
            with self.subTest(host=host):
                with self.assertRaises(UnsafeUrlError):
                    validate_url(f"http://{host}/", resolver=PUBLIC)

    def test_credentials_scheme_and_bad_port_are_rejected(self):
        with self.assertRaises(UnsafeUrlError):
            validate_url("http://user:pass@example.com/", resolver=PUBLIC)
        with self.assertRaises(UnsafeUrlError):
            validate_url("ftp://example.com/", resolver=PUBLIC)
        with self.assertRaises(UnsafeUrlError):
            validate_url("http://example.com:99999/", resolver=PUBLIC)

    def test_allowlist_matches_exact_and_suffix(self):
        target = validate_url("https://api.example.com/v1", resolver=PUBLIC,
                              allowed_hosts=["example.com"])
        self.assertEqual(target.host, "api.example.com")
        with self.assertRaises(UnsafeUrlError):
            validate_url("https://other.test/v1", resolver=PUBLIC,
                         allowed_hosts=["example.com"])

    def test_allow_private_opt_in(self):
        target = validate_url("http://127.0.0.1:8765/", resolver=PRIVATE,
                              allow_private=True)
        self.assertEqual(target.ips, ("127.0.0.1",))
        self.assertEqual(target.host_header, "127.0.0.1:8765")


class SafeFetchTests(unittest.TestCase):
    def test_redirect_to_private_is_rejected(self):
        calls = []

        def transport(target, timeout, max_bytes, user_agent):
            calls.append(target.url)
            return FetchResult(target.url, target.url, 302,
                               {"location": "http://127.0.0.1/secret"}, b"")

        with self.assertRaises(UnsafeUrlError):
            safe_fetch("https://example.com/start", resolver=PUBLIC,
                       transport=transport)
        self.assertEqual(len(calls), 1)

    def test_public_fetch_returns_body(self):
        def transport(target, timeout, max_bytes, user_agent):
            return FetchResult(target.url, target.url, 200,
                               {"content-type": "text/plain"},
                               b"hello", truncated=False)

        result = safe_fetch("https://example.com/", resolver=PUBLIC,
                            transport=transport)
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body, b"hello")
        self.assertEqual(result.final_url, "https://example.com/")

    def test_redirect_limit_is_enforced(self):
        def transport(target, timeout, max_bytes, user_agent):
            return FetchResult(target.url, target.url, 302,
                               {"location": target.url}, b"")

        with self.assertRaises(FetchError):
            safe_fetch("https://example.com/", resolver=PUBLIC,
                       transport=transport, max_redirects=2)


if __name__ == "__main__":
    unittest.main()
