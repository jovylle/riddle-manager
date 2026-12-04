"""Hardening for publishing behind a tunnel: public Host names, /healthz, rate limits, the sign-in lockout,
the trusted client address and the response headers. Real HTTP on an ephemeral loopback port, a fake clock
for the windows, made-up fixtures only. Nothing here reaches a real host."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from riddles import api, mcp
from riddles.core import Core
from riddles.db import connect
from riddles.models import ALL_SCOPES, VIDEO_THREAD_SCOPES, admin
from riddles.tokens import MAX_KEYS, RateLimiter, TokenStore

ANSWER = "zorbulon"
LINE = "I hum in the dark and nobody sees my face."
PUBLIC = "riddles.example.test"
BAD_TOKEN = "rm_not-a-real-token"


class FakeClock:
    """Stands in for time.monotonic. Only moves when a test says so."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass(frozen=True)
class Resp:
    status: int
    headers: dict[str, str]
    body: bytes

    def data(self) -> Any:
        return json.loads(self.body)


class HardeningCase(unittest.TestCase):
    """A core with one riddle, a boss token, a video-thread token and a server on port 0 with a fake clock."""

    trust_proxy: bool = False

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "videos").mkdir()
        (self.root / "cast").mkdir()
        self.env = mock.patch.dict(os.environ, {"RIDDLES_HOME": str(self.root / "home")})
        self.env.start()
        self.core = Core(connect(":memory:"))
        self.tokens = TokenStore(self.root / "tokens.json")
        # A stored token, not an in-memory one: the in-memory UI token is refused on edge requests
        # (see EphemeralTokenTests).
        self.boss = self.tokens.create("boss", ALL_SCOPES)[0]
        self.thread_token, _ = self.tokens.create("video-thread", VIDEO_THREAD_SCOPES)
        self.rid = int(self.core.create_riddle(
            admin(), language="en", text=LINE, answer=ANSWER, tags=["dark"], status="approved", strict=False)["id"])
        self.clock = FakeClock()
        self.servers: list[tuple[Any, threading.Thread]] = []
        self.port = 0
        self.start(trust_proxy=self.trust_proxy)

    def tearDown(self) -> None:
        for server, thread in self.servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.core.conn.close()
        self.env.stop()
        self.tmp.cleanup()

    def mcp_hook(self, body: bytes, who: Any) -> tuple[int, bytes]:
        return mcp.handle_http(body, who, self.core, None)

    def start(self, *, trust_proxy: bool) -> None:
        server = api.make_server(
            self.core, self.tokens, None, None, "127.0.0.1", 0, videos_dir=self.root / "videos",
            cast_dir=self.root / "cast", mcp_handler=self.mcp_hook,
            public_hosts=api.parse_public_hosts(PUBLIC), trust_proxy=trust_proxy, clock=self.clock)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.servers.append((server, thread))
        self.port = int(server.server_address[1])

    def send(self, method: str, path: str, *, body: Any = None, token: str | None = None,
             headers: dict[str, str] | None = None) -> Resp:
        payload = None if body is None else json.dumps(body).encode("utf-8")
        hdrs: dict[str, str] = {"Content-Type": "application/json"} if payload is not None else {}
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        hdrs.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            return Resp(resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read())
        finally:
            conn.close()

    def boss_get(self, path: str = "/api/v1/me", **kw: Any) -> Resp:
        return self.send("GET", path, token=self.boss, **kw)

    def leak_check(self, token: str) -> Resp:
        return self.send("POST", "/api/v1/leak-check", token=token,
                         body={"riddle": self.rid, "text": "a caption with nothing secret in it"})

    def mcp_call(self, name: str, token: str, arguments: dict[str, Any]) -> Resp:
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        return self.send("POST", "/mcp", body=message, token=token)

    def leak_args(self) -> dict[str, Any]:
        return {"ref": self.rid, "text": "a caption with nothing secret in it"}

    def fail_auth(self, times: int, **kw: Any) -> None:
        for _ in range(times):
            self.assertEqual(self.send("GET", "/api/v1/me", token=BAD_TOKEN, **kw).status, 401)


class PublicHostTests(HardeningCase):
    def test_public_host_is_accepted_with_any_port_and_case(self) -> None:
        for host in (PUBLIC, f"{PUBLIC}:8443", PUBLIC.upper()):
            with self.subTest(host=host):
                self.assertEqual(self.send("GET", "/healthz", headers={"Host": host}).status, 200)

    def test_unknown_hosts_are_refused_with_403(self) -> None:
        for host in ("evil.example.test", f"{PUBLIC}.evil.example.test", "example.test"):
            with self.subTest(host=host):
                resp = self.send("GET", "/healthz", headers={"Host": host})
                self.assertEqual(resp.status, 403)
                self.assertEqual(resp.data()["error"]["code"], "forbidden")

    def test_public_host_gets_no_exemption_from_auth(self) -> None:
        resp = self.send("GET", "/api/v1/riddles", headers={"Host": PUBLIC})
        self.assertEqual(resp.status, 401)

    def test_loopback_hosts_still_work_when_public_hosts_are_set(self) -> None:
        self.assertEqual(self.send("GET", "/healthz", headers={"Host": "localhost:8080"}).status, 200)


class ParsePublicHostsTests(unittest.TestCase):
    def test_entries_are_trimmed_lower_cased_and_invalid_ones_dropped(self) -> None:
        text = (" Riddles.Example.Test , ,https://x.example.test,*.example.test,"
                "a.example.test:443,a/b.test, b-2.example.test ,")
        self.assertEqual(api.parse_public_hosts(text), frozenset({"riddles.example.test", "b-2.example.test"}))

    def test_empty_setting_means_no_public_hosts(self) -> None:
        self.assertEqual(api.parse_public_hosts(""), frozenset())
        self.assertEqual(api.parse_public_hosts(" , "), frozenset())


class HealthzTests(HardeningCase):
    def test_healthz_needs_no_token_and_returns_only_status_ok(self) -> None:
        resp = self.send("GET", "/healthz")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.data(), {"status": "ok"})

    def test_healthz_is_logged_at_debug_level_only(self) -> None:
        with self.assertLogs("riddles.api", level="DEBUG") as logs:
            self.send("GET", "/healthz?probe=1")
        self.assertEqual(logs.output, ["DEBUG:riddles.api:GET /healthz 200"])

    def test_healthz_does_not_expose_anything_about_the_data(self) -> None:
        resp = self.send("GET", "/healthz")
        self.assertNotIn(LINE.encode(), resp.body)
        self.assertNotIn(b"version", resp.body)
        self.assertNotIn(b"count", resp.body)


class RequestLimitTests(HardeningCase):
    def test_request_limit_is_429_with_retry_after_then_recovers(self) -> None:
        for _ in range(api.RATE_LIMIT):
            self.assertEqual(self.boss_get().status, 200)
        over = self.boss_get()
        self.assertEqual(over.status, 429)
        self.assertEqual(over.headers["retry-after"], "60")
        self.assertEqual(over.data()["error"]["code"], "rate_limited")
        self.clock.advance(api.RATE_WINDOW)
        self.assertEqual(self.boss_get().status, 200)

    def test_the_request_limit_is_per_principal(self) -> None:
        for _ in range(api.RATE_LIMIT):
            self.boss_get()
        self.assertEqual(self.boss_get().status, 429)
        self.assertEqual(self.send("GET", "/api/v1/me", token=self.thread_token).status, 200)

    def test_mcp_calls_count_against_the_request_limit(self) -> None:
        listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        for _ in range(api.RATE_LIMIT):
            self.assertEqual(self.send("POST", "/mcp", body=listing, token=self.boss).status, 200)
        resp = self.send("POST", "/mcp", body=listing, token=self.boss)
        self.assertEqual(resp.status, 429)
        self.assertEqual(resp.data()["error"]["code"], "rate_limited")

    def test_leak_check_has_a_stricter_limit_and_other_routes_keep_working(self) -> None:
        for _ in range(api.LEAK_RATE_LIMIT):
            self.assertEqual(self.leak_check(self.boss).status, 200)
        resp = self.leak_check(self.boss)
        self.assertEqual(resp.status, 429)
        self.assertEqual(resp.headers["retry-after"], "60")
        self.assertEqual(resp.data()["error"]["code"], "rate_limited")
        self.assertEqual(self.boss_get().status, 200)

    def test_rest_and_mcp_leak_checks_share_one_leak_limit(self) -> None:
        half = api.LEAK_RATE_LIMIT // 2
        for _ in range(half):
            self.assertEqual(self.leak_check(self.boss).status, 200)
        for _ in range(api.LEAK_RATE_LIMIT - half):
            self.assertEqual(self.mcp_call("check_text_for_leaks", self.boss, self.leak_args()).status, 200)
        self.assertEqual(self.leak_check(self.boss).status, 429)
        self.assertEqual(self.mcp_call("check_text_for_leaks", self.boss, self.leak_args()).status, 429)

    def test_other_mcp_tools_do_not_use_the_leak_limit(self) -> None:
        for _ in range(api.LEAK_RATE_LIMIT + 1):
            self.assertEqual(self.mcp_call("get_riddle", self.boss, {"ref": self.rid}).status, 200)


class LockoutTests(HardeningCase):
    def test_five_bad_tokens_lock_the_address_out_even_with_a_valid_token(self) -> None:
        self.fail_auth(api.AUTH_FAILURE_LIMIT)
        locked = self.boss_get()
        self.assertEqual(locked.status, 429)
        self.assertEqual(locked.headers["retry-after"], str(int(api.LOCKOUT_SECONDS)))
        self.assertEqual(locked.data()["error"]["code"], "rate_limited")

    def test_the_lockout_covers_every_route(self) -> None:
        self.fail_auth(api.AUTH_FAILURE_LIMIT)
        for path in ("/healthz", "/", "/api/v1/stats"):
            with self.subTest(path=path):
                self.assertEqual(self.send("GET", path, token=self.boss).status, 429)

    def test_the_lockout_lasts_five_minutes_then_a_valid_token_works(self) -> None:
        self.fail_auth(api.AUTH_FAILURE_LIMIT)
        self.clock.advance(api.LOCKOUT_SECONDS - 1)
        still = self.boss_get()
        self.assertEqual(still.status, 429)
        self.assertEqual(still.headers["retry-after"], "1")
        self.clock.advance(2)
        self.assertEqual(self.boss_get().status, 200)

    def test_four_bad_tokens_do_not_lock(self) -> None:
        self.fail_auth(api.AUTH_FAILURE_LIMIT - 1)
        self.assertEqual(self.boss_get().status, 200)

    def test_failures_older_than_the_window_do_not_count(self) -> None:
        self.fail_auth(api.AUTH_FAILURE_LIMIT - 1)
        self.clock.advance(api.AUTH_FAILURE_WINDOW + 1)
        self.fail_auth(api.AUTH_FAILURE_LIMIT - 1)
        self.assertEqual(self.boss_get().status, 200)

    def test_a_valid_token_does_not_count_as_a_failure(self) -> None:
        for _ in range(api.AUTH_FAILURE_LIMIT * 2):
            self.assertEqual(self.boss_get().status, 200)
        self.assertEqual(self.boss_get().status, 200)


class PeerAddressTests(HardeningCase):
    trust_proxy = False

    def test_cf_connecting_ip_is_ignored_without_trust_proxy(self) -> None:
        header = {"CF-Connecting-IP": "198.51.100.7"}
        self.fail_auth(api.AUTH_FAILURE_LIMIT, headers=header)
        other_client = {"CF-Connecting-IP": "198.51.100.8"}
        self.assertEqual(self.boss_get(headers=other_client).status, 429)


class TrustedProxyTests(HardeningCase):
    trust_proxy = True

    def test_cf_connecting_ip_keys_the_lockout_when_trusted(self) -> None:
        self.fail_auth(api.AUTH_FAILURE_LIMIT, headers={"CF-Connecting-IP": "198.51.100.7"})
        self.assertEqual(self.boss_get(headers={"CF-Connecting-IP": "198.51.100.8"}).status, 200)
        self.assertEqual(self.boss_get(headers={"CF-Connecting-IP": "198.51.100.7"}).status, 429)

    def test_garbage_cf_connecting_ip_falls_back_to_the_peer(self) -> None:
        self.fail_auth(api.AUTH_FAILURE_LIMIT, headers={"CF-Connecting-IP": "not-an-ip"})
        self.assertEqual(self.boss_get().status, 429)
        self.assertEqual(self.boss_get(headers={"CF-Connecting-IP": "198.51.100.300"}).status, 429)


class McpOriginTests(HardeningCase):
    def listing(self, origin: str) -> Resp:
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        return self.send("POST", "/mcp", body=message, token=self.boss,
                         headers={"Host": PUBLIC, "Origin": origin})

    def test_public_host_origin_is_accepted(self) -> None:
        self.assertEqual(self.listing(f"https://{PUBLIC}").status, 200)

    def test_a_foreign_origin_is_403_even_with_public_hosts_set(self) -> None:
        self.assertEqual(self.listing("https://evil.example.test").status, 403)
        self.assertEqual(self.listing(f"https://{PUBLIC}.evil.example.test").status, 403)


class HygieneHeaderTests(HardeningCase):
    def test_api_mcp_and_healthz_carry_the_hygiene_headers(self) -> None:
        listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        responses = (
            self.boss_get(),
            self.send("POST", "/mcp", body=listing, token=self.boss),
            self.send("GET", "/healthz"),
        )
        for resp in responses:
            with self.subTest(status=resp.status):
                self.assertEqual(resp.headers["cache-control"], "no-store")
                self.assertEqual(resp.headers["x-content-type-options"], "nosniff")
                self.assertEqual(resp.headers["referrer-policy"], "no-referrer")
                self.assertNotIn("strict-transport-security", resp.headers)

    def test_request_handler_has_a_15_second_read_timeout(self) -> None:
        self.assertEqual(self.servers[0][0].RequestHandlerClass.timeout, 15)


class RateLimiterTests(unittest.TestCase):
    def test_allows_up_to_the_limit_then_refuses_per_key(self) -> None:
        limiter = RateLimiter(2, 10.0, FakeClock())
        self.assertTrue(limiter.allow("a"))
        self.assertTrue(limiter.allow("a"))
        self.assertFalse(limiter.allow("a"))
        self.assertTrue(limiter.allow("b"))

    def test_the_window_slides(self) -> None:
        clock = FakeClock(0.0)
        limiter = RateLimiter(2, 10.0, clock)
        self.assertTrue(limiter.allow("a"))
        clock.now = 5.0
        self.assertTrue(limiter.allow("a"))
        clock.now = 6.0
        self.assertFalse(limiter.allow("a"))
        clock.now = 10.0  # the hit at 0 is now 10 seconds old
        self.assertTrue(limiter.allow("a"))

    def test_retry_after_is_whole_seconds_until_a_slot_frees(self) -> None:
        clock = FakeClock(0.0)
        limiter = RateLimiter(2, 60.0, clock)
        limiter.allow("a")
        clock.now = 10.0
        limiter.allow("a")
        clock.now = 20.0
        self.assertFalse(limiter.allow("a"))
        self.assertEqual(limiter.retry_after("a"), 40)
        clock.now = 60.0
        self.assertEqual(limiter.retry_after("a"), 0)
        self.assertTrue(limiter.allow("a"))

    def test_retry_after_rounds_up(self) -> None:
        clock = FakeClock(0.0)
        limiter = RateLimiter(1, 1.5, clock)
        limiter.allow("a")
        clock.now = 0.2
        self.assertEqual(limiter.retry_after("a"), 2)

    def test_retry_after_is_zero_for_an_unknown_key(self) -> None:
        self.assertEqual(RateLimiter(1, 60.0, FakeClock()).retry_after("nobody"), 0)

    def test_an_empty_key_is_dropped(self) -> None:
        clock = FakeClock(0.0)
        limiter = RateLimiter(1, 10.0, clock)
        limiter.allow("a")
        clock.now = 10.0
        self.assertEqual(limiter.retry_after("a"), 0)
        self.assertNotIn("a", limiter._hits)

    def test_key_count_is_capped_and_the_least_recently_used_key_goes_first(self) -> None:
        limiter = RateLimiter(1, 3600.0, FakeClock())
        for i in range(MAX_KEYS):
            limiter.allow(f"k{i}")
        self.assertTrue(limiter.allow("extra"))  # evicts k0, the oldest
        self.assertLessEqual(len(limiter._hits), MAX_KEYS)
        self.assertTrue(limiter.allow("k0"))  # k0 was evicted, so it has room again
        self.assertFalse(limiter.allow("k5000"))  # still tracked, still at its limit

    def test_the_limit_holds_across_threads(self) -> None:
        limiter = RateLimiter(100, 60.0, lambda: 0.0)
        results: list[bool] = []
        lock = threading.Lock()

        def hammer() -> None:
            local = [limiter.allow("shared") for _ in range(50)]
            with lock:
                results.extend(local)

        threads = [threading.Thread(target=hammer) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count(True), 100)

    def test_bad_settings_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            RateLimiter(0, 60.0)
        with self.assertRaises(ValueError):
            RateLimiter(5, 0.0)


class LogSafetyTests(HardeningCase):
    def test_a_lockout_never_logs_the_token(self) -> None:
        with self.assertLogs("riddles.api", level="DEBUG") as logs:
            self.fail_auth(api.AUTH_FAILURE_LIMIT)
            self.boss_get()
        text = "\n".join(logs.output)
        self.assertNotIn(BAD_TOKEN, text)
        self.assertNotIn(self.boss, text)


if __name__ == "__main__":
    unittest.main()
