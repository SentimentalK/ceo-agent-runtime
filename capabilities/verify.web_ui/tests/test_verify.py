"""Unit tests for capabilities/verify.web_ui/verify.py.

Run: python3 -m unittest discover -s capabilities/verify.web_ui/tests -v

The tests never launch a real browser for the page checks.  The cleanup tests
launch a stub script through the real ``subprocess`` path.  All tests are
offline and use no external network.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

CAPABILITY_DIR = Path(__file__).resolve().parents[1]
VERIFY = CAPABILITY_DIR / "verify.py"
RUN = CAPABILITY_DIR / "run"
REQUIRED_KEYS = {
    "ok",
    "url",
    "final_url",
    "title",
    "viewports",
    "screenshots",
    "assertions",
    "console_errors",
    "page_errors",
    "duration_ms",
    "dry_run",
    "login",
    "ignored_console_errors",
}
STUB_CHROME = r"""#!/usr/bin/env bash
set -u
data_dir=""
for arg in "$@"; do
    case "$arg" in
        --user-data-dir=*) data_dir="${arg#--user-data-dir=}" ;;
    esac
done
printf '%s\n' "$@" > "$STUB_ARGV_LOG"
printf '%s\n' "$$" > "$STUB_PID_LOG"
printf '%s' "${UI_TOKEN:-}" > "$STUB_ENV_LOG"
printf '9\n/devtools/browser/fake\n' > "$data_dir/DevToolsActivePort"
sleep 30
"""


def load_verify():
    spec = importlib.util.spec_from_file_location("verify_web_ui_under_test", VERIFY)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


verify = load_verify()


class FakeBrowser:
    """A browser seam for tests. It starts no process."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.started = False
        self.closed = False

    def start(self, deadline):
        self.started = True
        return 9222

    def page_websocket_url(self, deadline):
        return "ws://127.0.0.1:9222/devtools/page/fake"

    def close(self):
        self.closed = True


class FakePage:
    """A page seam for tests. It records calls and writes dummy screenshots."""

    def __init__(
        self,
        browser,
        cfg,
        deadline,
        *,
        counts=None,
        text="",
        console_errors=(),
        page_errors=(),
        login_result=None,
        login_error=None,
        fail_on=None,
    ):
        self.cfg = cfg
        self.counts = dict(counts or {})
        self.text = text
        self.console_errors = [dict(item) for item in console_errors]
        self.page_errors = [dict(item) for item in page_errors]
        self.login_result = login_result if login_result is not None else {"status": 204}
        self.login_error = login_error
        self.fail_on = fail_on
        self.viewports = []
        self.cleared = 0
        self.navigations = []
        self.waits = []
        self.waited_selectors = []
        self.screenshot_paths = []
        self.login_calls = []
        self.closed = False

    def set_viewport(self, width, height):
        self.viewports.append((width, height))

    def clear_viewport(self):
        self.cleared += 1

    def navigate(self, url):
        if self.fail_on == "navigate":
            raise verify.VerifyError("navigation failed")
        self.navigations.append(url)

    def wait_ms(self, milliseconds):
        self.waits.append(milliseconds)

    def wait_for_selector(self, selector):
        self.waited_selectors.append(selector)

    def count_selector(self, selector):
        return self.counts.get(selector, 0)

    def body_inner_text(self):
        return self.text

    def title(self):
        return "Example Domain"

    def final_url(self):
        return self.cfg.url

    def screenshot(self, path):
        self.screenshot_paths.append(path)
        path.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    def login(self, login_url, token):
        self.login_calls.append((login_url, token))
        if self.login_error is not None:
            raise verify.LoginError(self.login_error)
        return self.login_result

    def close(self):
        self.closed = True


def fake_page_factory(**kwargs):
    def factory(browser, cfg, deadline):
        return FakePage(browser, cfg, deadline, **kwargs)

    return factory


def fake_browser_factory(cfg):
    return FakeBrowser(cfg)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out_dir = Path(self.tmp.name) / "out"

    def run_main(self, argv, *, page_factory=None, browser_factory=fake_browser_factory):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = verify.main(argv, page_factory=page_factory, browser_factory=browser_factory)
        return code, stdout.getvalue(), stderr.getvalue()

    def run_cli(self, *args, env=None):
        environment = os.environ.copy()
        environment.pop("UI_TOKEN", None)
        if env:
            environment.update(env)
        return subprocess.run(
            [sys.executable, str(VERIFY), *args],
            capture_output=True,
            text=True,
            timeout=20,
            env=environment,
        )

    def create_stub_chrome(self):
        path = Path(self.tmp.name) / "stub-chrome"
        path.write_text(STUB_CHROME, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path


class CliValidationTest(Case):
    def test_missing_url_exits_2(self):
        result = self.run_cli("--out-dir", str(self.out_dir))
        self.assertEqual(result.returncode, 2)

    def test_missing_out_dir_exits_2(self):
        result = self.run_cli("--url", "https://example.com/")
        self.assertEqual(result.returncode, 2)

    def test_bad_viewport_exits_2(self):
        result = self.run_cli(
            "--url", "https://example.com/", "--out-dir", str(self.out_dir), "--viewport", "1440"
        )
        self.assertEqual(result.returncode, 2)

    def test_zero_viewport_exits_2(self):
        result = self.run_cli(
            "--url", "https://example.com/", "--out-dir", str(self.out_dir), "--viewport", "0x900"
        )
        self.assertEqual(result.returncode, 2)

    def test_bad_ignore_regex_exits_2(self):
        result = self.run_cli(
            "--url",
            "https://example.com/",
            "--out-dir",
            str(self.out_dir),
            "--ignore-console-pattern",
            "[",
        )
        self.assertEqual(result.returncode, 2)

    def test_login_url_without_token_env_exits_2(self):
        result = self.run_cli(
            "--url",
            "https://example.com/",
            "--out-dir",
            str(self.out_dir),
            "--login-url",
            "https://example.com/auth/login",
        )
        self.assertEqual(result.returncode, 2)

    def test_login_token_env_without_url_exits_2(self):
        result = self.run_cli(
            "--url",
            "https://example.com/",
            "--out-dir",
            str(self.out_dir),
            "--login-token-env",
            "UI_TOKEN",
            env={"UI_TOKEN": "token"},
        )
        self.assertEqual(result.returncode, 2)

    def test_unknown_flag_exits_2(self):
        result = self.run_cli(
            "--url", "https://example.com/", "--out-dir", str(self.out_dir), "--bogus"
        )
        self.assertEqual(result.returncode, 2)

    def test_non_http_url_exits_2(self):
        result = self.run_cli("--url", "file:///etc/passwd", "--out-dir", str(self.out_dir))
        self.assertEqual(result.returncode, 2)

    def test_non_positive_timeout_exits_2(self):
        result = self.run_cli(
            "--url", "https://example.com/", "--out-dir", str(self.out_dir), "--timeout", "0"
        )
        self.assertEqual(result.returncode, 2)

    def test_help_exits_0(self):
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--assert-selector", result.stdout)


class DryRunTest(Case):
    def test_dry_run_prints_one_json_object_without_launching(self):
        with patch("subprocess.Popen") as popen:
            code, stdout, _ = self.run_main(
                [
                    "--url",
                    "https://example.com/",
                    "--out-dir",
                    str(self.out_dir),
                    "--dry-run",
                    "--json",
                ],
                browser_factory=None,
            )
        popen.assert_not_called()
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(REQUIRED_KEYS, set(result) & REQUIRED_KEYS)
        self.assertTrue(REQUIRED_KEYS.issubset(result))
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["screenshots"], [])
        self.assertEqual(result["duration_ms"], 0)
        self.assertEqual(result["viewports"], [{"width": 1440, "height": 900, "mobile": False}])
        self.assertIsNone(result["login"])

    def test_dry_run_keeps_each_viewport_and_reports_login_not_completed(self):
        with patch.dict(os.environ, {"UI_TOKEN": "planned-token"}):
            code, stdout, _ = self.run_main(
                [
                    "--url",
                    "https://example.com/",
                    "--out-dir",
                    str(self.out_dir),
                    "--viewport",
                    "1440x900",
                    "--viewport",
                    "390x844",
                    "--login-url",
                    "https://example.com/auth/login",
                    "--login-token-env",
                    "UI_TOKEN",
                    "--dry-run",
                    "--json",
                ],
                browser_factory=None,
            )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual([item["width"] for item in result["viewports"]], [1440, 390])
        self.assertTrue(result["viewports"][1]["mobile"])
        self.assertIs(result["login"], False)


class WebSocketFrameTest(Case):
    def socket_pair(self):
        client_sock, server_sock = socket.socketpair()
        self.addCleanup(client_sock.close)
        self.addCleanup(server_sock.close)
        server_sock.settimeout(1.0)
        return verify.WebSocketConnection(client_sock, timeout=1.0), server_sock

    def read_server_frame(self, server_sock):
        data = b""
        while True:
            parsed = verify.parse_frame(data)
            if parsed is not None:
                return parsed[:3]
            data += server_sock.recv(65536)

    def test_client_frames_are_masked(self):
        raw = verify.encode_frame(verify.OPCODE_TEXT, b"hi", mask_key=b"\x01\x02\x03\x04")
        self.assertTrue(raw[1] & 0x80)
        fin, opcode, payload, consumed = verify.parse_frame(raw)
        self.assertTrue(fin)
        self.assertEqual(opcode, verify.OPCODE_TEXT)
        self.assertEqual(payload, b"hi")
        self.assertEqual(consumed, len(raw))

    def test_payload_length_125_uses_one_length_byte(self):
        raw = verify.encode_frame(verify.OPCODE_TEXT, b"a" * 125, mask_key=b"1234")
        self.assertEqual(raw[1] & 0x7F, 125)
        self.assertEqual(verify.parse_frame(raw)[2], b"a" * 125)

    def test_payload_length_126_uses_two_length_bytes(self):
        raw = verify.encode_frame(verify.OPCODE_TEXT, b"a" * 126, mask_key=b"1234")
        self.assertEqual(raw[1] & 0x7F, 126)
        self.assertEqual(verify.parse_frame(raw)[2], b"a" * 126)

    def test_payload_length_65536_uses_eight_length_bytes(self):
        payload = b"a" * 65536
        raw = verify.encode_frame(verify.OPCODE_BINARY, payload, mask_key=b"1234")
        self.assertEqual(raw[1] & 0x7F, 127)
        self.assertEqual(verify.parse_frame(raw)[2], payload)

    def test_server_frames_are_not_masked(self):
        raw = verify.encode_frame(verify.OPCODE_TEXT, b"hello")
        self.assertFalse(raw[1] & 0x80)
        self.assertEqual(verify.parse_frame(raw)[2], b"hello")

    def test_partial_frame_returns_none(self):
        raw = verify.encode_frame(verify.OPCODE_TEXT, b"hello", mask_key=b"1234")
        self.assertIsNone(verify.parse_frame(raw[:-1]))

    def test_text_message_from_server(self):
        client, server = self.socket_pair()
        server.sendall(verify.encode_frame(verify.OPCODE_TEXT, b"payload"))
        self.assertEqual(client.recv_message(), b"payload")

    def test_ping_is_answered_with_pong(self):
        client, server = self.socket_pair()
        server.sendall(verify.encode_frame(verify.OPCODE_PING, b"beat"))
        server.sendall(verify.encode_frame(verify.OPCODE_TEXT, b"after"))
        self.assertEqual(client.recv_message(), b"after")
        _, opcode, payload = self.read_server_frame(server)
        self.assertEqual(opcode, verify.OPCODE_PONG)
        self.assertEqual(payload, b"beat")

    def test_close_frame_returns_none_and_client_closes(self):
        client, server = self.socket_pair()
        server.sendall(verify.encode_frame(verify.OPCODE_CLOSE, b""))
        self.assertIsNone(client.recv_message())
        _, opcode, _ = self.read_server_frame(server)
        self.assertEqual(opcode, verify.OPCODE_CLOSE)

    def test_fragmented_text_is_assembled(self):
        client, server = self.socket_pair()
        server.sendall(verify.encode_frame(verify.OPCODE_TEXT, b"frag", fin=False))
        server.sendall(verify.encode_frame(verify.OPCODE_CONTINUATION, b"ment", fin=False))
        server.sendall(verify.encode_frame(verify.OPCODE_CONTINUATION, b"ed", fin=True))
        self.assertEqual(client.recv_message(), b"fragmented")

    def test_handshake_request_has_no_origin_header(self):
        request = verify.build_handshake_request(
            "127.0.0.1", 9222, "/devtools/page/1", "dGhlIHNhbXBsZSBub25jZQ=="
        )
        self.assertIn("Upgrade: websocket", request)
        self.assertIn("Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==", request)
        self.assertNotIn("Origin:", request)


class AssertionTest(Case):
    def cfg(self, *extra):
        return verify.parse_args(
            ["--url", "https://example.com/", "--out-dir", str(self.out_dir), *extra]
        )

    def test_selector_assertion_passes_when_count_is_one_or_more(self):
        cfg = self.cfg("--assert-selector", "table tbody tr")
        page = FakePage(None, cfg, verify.Deadline(5), counts={"table tbody tr": 3})
        assertions = verify.evaluate_assertions(cfg, page)
        self.assertEqual(
            assertions,
            [{"type": "selector", "selector": "table tbody tr", "count": 3, "ok": True}],
        )

    def test_selector_assertion_fails_when_count_is_zero(self):
        cfg = self.cfg("--assert-selector", "main")
        page = FakePage(None, cfg, verify.Deadline(5), counts={})
        self.assertFalse(verify.evaluate_assertions(cfg, page)[0]["ok"])

    def test_text_assertion_checks_visible_body_text(self):
        cfg = self.cfg("--assert-text", "Example Domain", "--assert-text", "Missing")
        page = FakePage(None, cfg, verify.Deadline(5), text="Example Domain page")
        assertions = verify.evaluate_assertions(cfg, page)
        self.assertTrue(assertions[0]["ok"])
        self.assertFalse(assertions[1]["ok"])
        self.assertEqual(assertions[0]["text"], "Example Domain")

    def test_passing_assertions_exit_0(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--assert-selector",
                "main",
                "--assert-text",
                "Example",
                "--json",
            ],
            page_factory=fake_page_factory(counts={"main": 1}, text="Example Domain"),
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["assertions"]), 2)

    def test_failing_assertion_exits_1(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--assert-selector",
                "main",
                "--json",
            ],
            page_factory=fake_page_factory(counts={"main": 0}),
        )
        self.assertEqual(code, 1)
        result = json.loads(stdout)
        self.assertFalse(result["ok"])
        self.assertFalse(result["assertions"][0]["ok"])

    def test_console_error_assertion_fails_only_on_kept_errors(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--assert-no-console-errors",
                "--json",
            ],
            page_factory=fake_page_factory(
                console_errors=[{"source": "console", "text": "Uncaught TypeError"}]
            ),
        )
        self.assertEqual(code, 1)
        result = json.loads(stdout)
        self.assertEqual(result["assertions"][0]["type"], "console_errors")
        self.assertFalse(result["assertions"][0]["ok"])


class ConsoleFilterTest(Case):
    def test_filter_removes_matching_entries_and_counts_them(self):
        errors = [
            {"source": "console", "text": "cloudflareinsights script failed"},
            {"source": "log", "text": "real failure"},
        ]
        kept, ignored = verify.filter_errors(errors, [re.compile("cloudflareinsights")])
        self.assertEqual(kept, [{"source": "log", "text": "real failure"}])
        self.assertEqual(ignored, 1)

    def test_ignored_console_errors_are_reported_and_not_asserted(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--ignore-console-pattern",
                "cloudflareinsights",
                "--assert-no-console-errors",
                "--json",
            ],
            page_factory=fake_page_factory(
                console_errors=[
                    {"source": "console", "text": "cloudflareinsights block"},
                    {"source": "console", "text": "cloudflareinsights retry"},
                ]
            ),
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(result["console_errors"], [])
        self.assertEqual(result["ignored_console_errors"], 2)
        self.assertTrue(result["ok"])

    def test_non_matching_console_errors_fail_the_check(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--ignore-console-pattern",
                "cloudflareinsights",
                "--assert-no-console-errors",
                "--json",
            ],
            page_factory=fake_page_factory(
                console_errors=[
                    {"source": "console", "text": "cloudflareinsights block"},
                    {"source": "log", "text": "app crashed"},
                ]
            ),
        )
        self.assertEqual(code, 1)
        result = json.loads(stdout)
        self.assertEqual(
            result["console_errors"],
            [{"source": "log", "text": "app crashed", "url": None}],
        )
        self.assertEqual(result["ignored_console_errors"], 1)
        self.assertFalse(result["ok"])

    def test_log_entry_url_is_recorded_and_matched_by_ignore_pattern(self):
        page = object.__new__(verify.CdpPage)
        page.console_errors = []
        page.page_errors = []
        page._seen = set()
        verify.CdpPage._on_event(
            page,
            "Log.entryAdded",
            {
                "entry": {
                    "level": "error",
                    "source": "network",
                    "text": "beacon returned 404",
                    "url": "https://cdn.example.com/beacon",
                }
            },
        )
        self.assertEqual(
            page.console_errors,
            [
                {
                    "source": "network",
                    "text": "beacon returned 404",
                    "url": "https://cdn.example.com/beacon",
                }
            ],
        )
        kept, ignored = verify.filter_errors(
            page.console_errors, [re.compile(r"cdn\.example\.com/beacon")]
        )
        self.assertEqual(kept, [])
        self.assertEqual(ignored, 1)

    def test_kept_console_error_exposes_its_url_in_json(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--json",
            ],
            page_factory=fake_page_factory(
                console_errors=[
                    {
                        "source": "network",
                        "text": "beacon returned 404",
                        "url": "https://cdn.example.com/beacon",
                    }
                ]
            ),
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(result["console_errors"][0]["url"], "https://cdn.example.com/beacon")

    def test_url_ignore_pattern_drops_a_third_party_beacon(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--ignore-console-pattern",
                "cdn.example.com/beacon",
                "--assert-no-console-errors",
                "--json",
            ],
            page_factory=fake_page_factory(
                console_errors=[
                    {
                        "source": "network",
                        "text": "beacon returned 404",
                        "url": "https://cdn.example.com/beacon",
                    }
                ]
            ),
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(result["console_errors"], [])
        self.assertEqual(result["ignored_console_errors"], 1)

    def test_uncaught_page_error_fails_no_console_errors_assertion(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--assert-no-console-errors",
                "--json",
            ],
            page_factory=fake_page_factory(
                page_errors=[{"source": "exception", "text": "Uncaught ReferenceError"}]
            ),
        )
        self.assertEqual(code, 1)
        result = json.loads(stdout)
        self.assertFalse(result["ok"])
        page_assertion = [item for item in result["assertions"] if item["type"] == "page_errors"]
        self.assertEqual(page_assertion, [{"type": "page_errors", "count": 1, "ok": False}])

    def test_ignored_page_error_does_not_fail_no_console_errors_assertion(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--ignore-console-pattern",
                "favicon",
                "--assert-no-console-errors",
                "--json",
            ],
            page_factory=fake_page_factory(
                page_errors=[
                    {
                        "source": "exception",
                        "text": "favicon load failed",
                        "url": "https://example.com/favicon.ico",
                    }
                ]
            ),
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertTrue(result["ok"])
        page_assertion = [item for item in result["assertions"] if item["type"] == "page_errors"]
        self.assertEqual(page_assertion, [{"type": "page_errors", "count": 0, "ok": True}])

    def test_pattern_also_filters_page_errors(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--ignore-console-pattern",
                "favicon",
                "--assert-no-console-errors",
                "--json",
            ],
            page_factory=fake_page_factory(
                page_errors=[{"source": "exception", "text": "favicon load failed"}]
            ),
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(result["ignored_console_errors"], 1)
        self.assertTrue(result["ok"])


class LoginTest(Case):
    LOGIN = "https://example.com/auth/login"

    def login_args(self):
        return [
            "--url",
            "https://example.com/app",
            "--out-dir",
            str(self.out_dir),
            "--login-url",
            self.LOGIN,
            "--login-token-env",
            "UI_TOKEN",
            "--json",
        ]

    def test_missing_token_env_exits_2(self):
        result = self.run_cli(
            "--url",
            "https://example.com/app",
            "--out-dir",
            str(self.out_dir),
            "--login-url",
            self.LOGIN,
            "--login-token-env",
            "UI_TOKEN",
        )
        self.assertEqual(result.returncode, 2)

    def test_empty_token_env_exits_2(self):
        result = self.run_cli(
            "--url",
            "https://example.com/app",
            "--out-dir",
            str(self.out_dir),
            "--login-url",
            self.LOGIN,
            "--login-token-env",
            "UI_TOKEN",
            env={"UI_TOKEN": ""},
        )
        self.assertEqual(result.returncode, 2)

    def test_token_comes_from_environment_only(self):
        token = "env-token-value"
        with patch.dict(os.environ, {"UI_TOKEN": token}):
            cfg = verify.parse_args(self.login_args())
            self.assertFalse(hasattr(cfg, "token"))
        page = FakePage(None, cfg, verify.Deadline(5))
        with patch.dict(os.environ, {"UI_TOKEN": token}):
            verify.perform_login(page, cfg)
        self.assertEqual(page.login_calls, [(self.LOGIN, token)])
        self.assertEqual(page.navigations, [self.LOGIN])

    def test_token_never_appears_in_stdout_stderr_or_json(self):
        token = "super-secret-token-42"
        page_factory = fake_page_factory(login_error=f"login rejected token {token}")
        with patch.dict(os.environ, {"UI_TOKEN": token}):
            code, stdout, stderr = self.run_main(self.login_args(), page_factory=page_factory)
        self.assertEqual(code, 1)
        self.assertNotIn(token, stdout)
        self.assertNotIn(token, stderr)
        result = json.loads(stdout)
        self.assertFalse(result["login"])
        self.assertIn("login_error", result)
        self.assertIn(verify.MASK, result["login_error"])

    def test_http_login_status_is_a_failure_without_the_token(self):
        page_factory = fake_page_factory(login_result={"status": 401})
        with patch.dict(os.environ, {"UI_TOKEN": "token-abc"}):
            code, stdout, stderr = self.run_main(self.login_args(), page_factory=page_factory)
        self.assertEqual(code, 1)
        self.assertNotIn("token-abc", stdout + stderr)
        self.assertIn("login_error", json.loads(stdout))

    def test_successful_login_reports_true_and_sends_the_token(self):
        token = "login-ok-token"
        page_holder = {}

        def factory(browser, cfg, deadline):
            page_holder["page"] = FakePage(browser, cfg, deadline, login_result={"status": 204})
            return page_holder["page"]

        with patch.dict(os.environ, {"UI_TOKEN": token}):
            code, stdout, _ = self.run_main(self.login_args(), page_factory=factory)
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertIs(result["login"], True)
        self.assertEqual(page_holder["page"].login_calls, [(self.LOGIN, token)])

    def test_browser_start_failure_reports_login_false(self):
        class BrokenBrowser(FakeBrowser):
            def start(self, deadline):
                raise verify.VerifyError("browser failed to start")

        with patch.dict(os.environ, {"UI_TOKEN": "some-token"}):
            code, stdout, stderr = self.run_main(
                self.login_args(),
                browser_factory=lambda cfg: BrokenBrowser(cfg),
            )
        self.assertEqual(code, 1)
        self.assertIn("browser failed to start", stderr)
        result = json.loads(stdout)
        self.assertIs(result["login"], False)

    def test_login_expression_posts_json_with_credentials(self):
        expression = verify.build_login_expression(self.LOGIN, "abc123")
        self.assertIn("credentials: 'include'", expression)
        self.assertIn("Content-Type", expression)
        self.assertIn("JSON.stringify({token})", expression)
        self.assertIn(self.LOGIN, expression)

    def test_token_is_not_in_chrome_argv(self):
        token = "argv-secret-token"
        argv = verify.chrome_argv("/usr/bin/chromium", "/tmp/profile")
        for value in argv:
            self.assertNotIn(token, value)
        with patch.dict(os.environ, {"UI_TOKEN": token}):
            cfg = verify.parse_args(self.login_args())
        self.assertNotIn(token, repr(cfg))


class CleanupTest(Case):
    def stub_env(self):
        argv_log = Path(self.tmp.name) / "argv.log"
        pid_log = Path(self.tmp.name) / "pid.log"
        env_log = Path(self.tmp.name) / "env.log"
        self.chrome = self.create_stub_chrome()
        environment = {
            "VERIFY_WEB_UI_CHROME": str(self.chrome),
            "STUB_ARGV_LOG": str(argv_log),
            "STUB_PID_LOG": str(pid_log),
            "STUB_ENV_LOG": str(env_log),
        }
        return argv_log, pid_log, env_log, environment

    def assert_gone(self, pid_log):
        pid = int(pid_log.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)
        self.fail(f"Chrome stub process {pid} is still running.")

    def assert_profile_removed(self, argv_log):
        text = argv_log.read_text(encoding="utf-8")
        profile = ""
        for line in text.splitlines():
            if line.startswith("--user-data-dir="):
                profile = line.split("=", 1)[1]
        self.assertTrue(profile, "Chrome stub did not receive a user data directory.")
        self.assertFalse(Path(profile).exists(), "The temp user data directory was not removed.")

    def test_cleanup_kills_chrome_and_removes_profile_after_success(self):
        argv_log, pid_log, env_log, environment = self.stub_env()
        with patch.dict(os.environ, environment):
            code, stdout, stderr = self.run_main(
                ["--url", "https://example.com/", "--out-dir", str(self.out_dir), "--json"],
                page_factory=fake_page_factory(counts={"main": 1}),
                browser_factory=None,
            )
        self.assertEqual(code, 0, stderr)
        self.assert_gone(pid_log)
        self.assert_profile_removed(argv_log)
        result = json.loads(stdout)
        self.assertTrue(result["ok"])

    def test_cleanup_kills_chrome_after_failure(self):
        argv_log, pid_log, env_log, environment = self.stub_env()
        with patch.dict(os.environ, environment):
            code, _, stderr = self.run_main(
                ["--url", "https://example.com/", "--out-dir", str(self.out_dir), "--json"],
                page_factory=fake_page_factory(fail_on="navigate"),
                browser_factory=None,
            )
        self.assertEqual(code, 1)
        self.assertIn("navigation failed", stderr)
        self.assert_gone(pid_log)
        self.assert_profile_removed(argv_log)

    def test_failing_clear_does_not_mask_the_navigation_error(self):
        class ClearFailingPage(FakePage):
            def clear_viewport(self):
                raise verify.VerifyError("clear failed")

        def factory(browser, cfg, deadline):
            return ClearFailingPage(browser, cfg, deadline, fail_on="navigate")

        code, stdout, stderr = self.run_main(
            ["--url", "https://example.com/", "--out-dir", str(self.out_dir), "--json"],
            page_factory=factory,
        )
        self.assertEqual(code, 1)
        self.assertIn("navigation failed", stderr)
        self.assertNotIn("clear failed", stderr)
        self.assertEqual(json.loads(stdout)["error"], "navigation failed")

    def test_failing_clear_alone_is_a_runtime_failure(self):
        class ClearFailingPage(FakePage):
            def clear_viewport(self):
                raise verify.VerifyError("clear failed")

        def factory(browser, cfg, deadline):
            return ClearFailingPage(browser, cfg, deadline)

        code, stdout, stderr = self.run_main(
            ["--url", "https://example.com/", "--out-dir", str(self.out_dir), "--json"],
            page_factory=factory,
        )
        self.assertEqual(code, 1)
        self.assertIn("clear failed", stderr)

    def test_login_token_is_absent_from_child_env_and_masked_in_errors(self):
        token = "leak-check-token"
        argv_log, pid_log, env_log, environment = self.stub_env()
        page_holder = {}

        def factory(browser, cfg, deadline):
            page_holder["page"] = FakePage(
                browser,
                cfg,
                deadline,
                login_result={"status": 204},
                console_errors=[
                    {"source": "console", "text": f"beacon rejected {token}"},
                    {"source": "log", "text": "clean error"},
                ],
                page_errors=[{"source": "exception", "text": f"uncaught {token}"}],
            )
            return page_holder["page"]

        args = [
            "--url",
            "https://example.com/app",
            "--out-dir",
            str(self.out_dir),
            "--login-url",
            "https://example.com/auth/login",
            "--login-token-env",
            "UI_TOKEN",
            "--json",
        ]
        with patch.dict(os.environ, environment), patch.dict(
            os.environ, {"UI_TOKEN": token}
        ):
            code, stdout, stderr = self.run_main(
                args, page_factory=factory, browser_factory=None
            )
        self.assertEqual(code, 0, stderr)
        self.assertNotIn(token, stdout)
        self.assertNotIn(token, stderr)
        result = json.loads(stdout)
        self.assertTrue(result["login"])
        self.assertEqual(result["console_errors"][0]["text"], "beacon rejected ***")
        self.assertEqual(result["page_errors"][0]["text"], "uncaught ***")
        self.assertEqual(env_log.read_text(encoding="utf-8"), "")
        self.assertEqual(page_holder["page"].login_calls, [("https://example.com/auth/login", token)])

    def test_missing_browser_is_a_runtime_failure(self):
        with patch.dict(os.environ, {"VERIFY_WEB_UI_CHROME": "/nonexistent/chrome"}):
            with patch("subprocess.Popen") as popen:
                code, stdout, stderr = self.run_main(
                    ["--url", "https://example.com/", "--out-dir", str(self.out_dir), "--json"],
                    browser_factory=None,
                )
        popen.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("does not point to an executable", stderr)
        self.assertFalse(json.loads(stdout)["ok"])

    def test_cleanup_closes_page_and_browser(self):
        page_holder = {}
        browser_holder = {}

        def factory(browser, cfg, deadline):
            page_holder["page"] = FakePage(browser, cfg, deadline)
            browser_holder["browser"] = browser
            return page_holder["page"]

        def browser_factory(cfg):
            browser_holder["browser"] = FakeBrowser(cfg)
            return browser_holder["browser"]

        code, _, _ = self.run_main(
            ["--url", "https://example.com/", "--out-dir", str(self.out_dir), "--json"],
            page_factory=factory,
            browser_factory=browser_factory,
        )
        self.assertEqual(code, 0)
        self.assertTrue(page_holder["page"].closed)
        self.assertTrue(browser_holder["browser"].closed)


class RunChecksTest(Case):
    def test_each_viewport_is_captured_and_named(self):
        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--viewport",
                "1440x900",
                "--viewport",
                "390x844",
                "--wait-ms",
                "10",
                "--wait-selector",
                "main",
                "--json",
            ],
            page_factory=fake_page_factory(counts={"main": 1}),
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        names = [Path(path).name for path in result["screenshots"]]
        self.assertEqual(names, ["viewport-1440x900.png", "viewport-390x844.png"])
        self.assertTrue(all(Path(path).is_absolute() for path in result["screenshots"]))

    def test_duplicate_viewports_capture_one_screenshot(self):
        page_holder = {}

        def factory(browser, cfg, deadline):
            page_holder["page"] = FakePage(browser, cfg, deadline)
            return page_holder["page"]

        code, stdout, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--viewport",
                "1440x900",
                "--viewport",
                "1440x900",
                "--json",
            ],
            page_factory=factory,
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(len(result["screenshots"]), 1)
        self.assertEqual(Path(result["screenshots"][0]).name, "viewport-1440x900.png")
        self.assertEqual(result["viewports"], [{"width": 1440, "height": 900, "mobile": False}])
        self.assertEqual(page_holder["page"].viewports, [(1440, 900)])

    def test_viewport_flag_mobile_and_clear(self):
        page_holder = {}

        def factory(browser, cfg, deadline):
            page_holder["page"] = FakePage(browser, cfg, deadline)
            return page_holder["page"]

        code, _, _ = self.run_main(
            [
                "--url",
                "https://example.com/",
                "--out-dir",
                str(self.out_dir),
                "--viewport",
                "390x844",
                "--json",
            ],
            page_factory=factory,
        )
        self.assertEqual(code, 0)
        page = page_holder["page"]
        self.assertEqual(page.viewports, [(390, 844)])
        self.assertEqual(page.cleared, 1)


if __name__ == "__main__":
    unittest.main()
