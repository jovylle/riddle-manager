"""On-demand serving: the server can take a listening socket from its caller (launchd's Sockets key), stops after
an idle period, and writes the UI login link to a private file when asked. Real loopback sockets, made-up
fixtures, temporary RIDDLES_HOME. Nothing here reaches the real home or a real host."""
from __future__ import annotations

import ctypes
import http.client
import os
import platform
import socket
import stat
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from pathlib import Path
from typing import Any
from unittest import mock

from riddles import api, cli
from riddles.models import RiddleError


def _listener() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    return sock


def _fake_libsystem(fds: list[int]) -> mock.Mock:
    """A libSystem stand-in whose launch_activate_socket reports the given descriptors, as launchd does."""
    lib = mock.Mock()
    array = (ctypes.c_int * len(fds))(*fds)  # the closure keeps this array alive while the fake is in use

    def activate(_name: bytes, out_fds: Any, out_count: Any) -> int:
        out_fds.contents = ctypes.c_int.from_address(ctypes.addressof(array))
        out_count.value = len(fds)
        return 0

    lib.launch_activate_socket.side_effect = activate
    return lib


class _CoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"RIDDLES_HOME": str(self.root / "home")})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()


class AdoptListeningSocketTests(_CoreCase):
    def test_server_uses_the_socket_it_is_given(self) -> None:
        from riddles.core import Core
        from riddles.db import connect
        from riddles.tokens import TokenStore

        sock = _listener()
        self.addCleanup(sock.close)
        core = Core(connect(":memory:"))
        self.addCleanup(core.conn.close)
        server = api.make_server(core, TokenStore(self.root / "tokens.json"), listen_socket=sock)
        self.addCleanup(server.server_close)
        self.assertEqual(server.server_address[1], sock.getsockname()[1])
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", sock.getsockname()[1], timeout=5)
        conn.request("GET", "/healthz")
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()


class IdleStopTests(_CoreCase):
    def _server(self) -> tuple[api._Server, threading.Thread]:
        from riddles.core import Core
        from riddles.db import connect
        from riddles.tokens import TokenStore

        core = Core(connect(":memory:"))
        self.addCleanup(core.conn.close)
        server = api.make_server(core, TokenStore(self.root / "tokens.json"), listen_socket=_listener())
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        return server, thread

    def test_stops_after_idle_period(self) -> None:
        server, thread = self._server()
        watcher = threading.Thread(target=api._stop_when_idle, args=(server, 0.3), daemon=True)
        watcher.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "serve_forever should return once the server is idle")

    def test_open_connection_keeps_it_running(self) -> None:
        server, thread = self._server()
        port = server.server_address[1]
        held = socket.create_connection(("127.0.0.1", port), timeout=5)  # connected, nothing sent yet
        self.addCleanup(held.close)
        time.sleep(0.1)
        self.assertFalse(server.is_idle_for(0.0))
        watcher = threading.Thread(target=api._stop_when_idle, args=(server, 0.3), daemon=True)
        watcher.start()
        thread.join(timeout=0.8)
        self.assertTrue(thread.is_alive(), "an open connection must keep the server up")
        held.close()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())


class LaunchdSocketTests(unittest.TestCase):
    def test_not_started_by_launchd_returns_none(self) -> None:
        # libSystem is replaced by a fake that reports an error, as launchd does for a process it did not start.
        # The fake makes this run on every platform, so the test is never skipped.
        lib = mock.Mock()
        lib.launch_activate_socket.return_value = 1
        with mock.patch.object(platform, "system", return_value="Darwin"), \
                mock.patch.object(ctypes, "CDLL", return_value=lib):
            self.assertIsNone(cli._launchd_socket())
        lib.launch_activate_socket.assert_called_once()
        self.assertEqual(lib.launch_activate_socket.call_args.args[0], b"Listeners")

    def test_non_darwin_returns_none(self) -> None:
        with mock.patch.object(platform, "system", return_value="Linux"):
            self.assertIsNone(cli._launchd_socket())

    def test_several_listeners_are_all_closed_and_refused(self) -> None:
        lib = _fake_libsystem([41, 42])
        with mock.patch.object(platform, "system", return_value="Darwin"), \
                mock.patch.object(ctypes, "CDLL", return_value=lib), \
                mock.patch.object(ctypes, "byref", side_effect=lambda obj: obj), \
                mock.patch.object(os, "close") as close:
            with self.assertRaisesRegex(RuntimeError, "2 listeners"):
                cli._launchd_socket()
        self.assertEqual([c.args[0] for c in close.call_args_list], [41, 42])
        lib.free.assert_called_once()

    def test_one_listener_is_adopted(self) -> None:
        sock = _listener()
        self.addCleanup(sock.close)
        lib = _fake_libsystem([os.dup(sock.fileno())])
        with mock.patch.object(platform, "system", return_value="Darwin"), \
                mock.patch.object(ctypes, "CDLL", return_value=lib), \
                mock.patch.object(ctypes, "byref", side_effect=lambda obj: obj):
            adopted = cli._launchd_socket()
        self.assertIsNotNone(adopted)
        assert adopted is not None
        self.addCleanup(adopted.close)
        self.assertEqual(adopted.getsockname(), sock.getsockname())


class ServeCommandTests(_CoreCase):
    def test_non_loopback_inherited_listener_is_refused(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("0.0.0.0", 0))
        sock.listen(1)
        with mock.patch.object(cli, "_launchd_socket", return_value=sock), \
                self.assertRaisesRegex(RiddleError, "non-loopback IPv4 listener"):
            cli.cmd_serve(Namespace(host="127.0.0.1", port=0, idle_exit=0.5))
        self.assertEqual(sock.fileno(), -1, "the refused listener must be closed")

    def test_writes_login_link_to_private_file_and_exits_when_idle(self) -> None:
        link_file = self.root / "run" / "ui-login.url"
        extra = {"RIDDLES_UI_LINK_FILE": str(link_file)}
        with mock.patch.dict(os.environ, extra), mock.patch.object(cli, "_launchd_socket", return_value=None):
            code = cli.cmd_serve(Namespace(host="127.0.0.1", port=0, idle_exit=0.5))
        self.assertEqual(code, 0)
        text = link_file.read_text(encoding="utf-8")
        self.assertIn("#token=", text)
        self.assertEqual(stat.S_IMODE(link_file.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
