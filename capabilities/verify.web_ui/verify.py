#!/usr/bin/env python3
"""Verify a web page in headless Chrome over the Chrome DevTools Protocol.

The tool starts Chrome with a remote debugging port, opens one WebSocket to
the page target, and captures one screenshot for each viewport.  It checks DOM
selectors and visible text, and it records console errors and page errors.  A
login step can post a token from an environment variable before the checks.

Only the Python standard library is used.  The WebSocket client and the CDP
client are minimal and live in this file.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

CHROME_NAMES = ("google-chrome", "chromium", "chromium-browser")
CHROME_ENV = "VERIFY_WEB_UI_CHROME"
DEFAULT_VIEWPORT = (1440, 900)
DEFAULT_TIMEOUT = 30
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MASK = "***"
OPCODE_CONTINUATION = 0x0
OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA
POLL_SECONDS = 0.05
TERM_GRACE_SECONDS = 5.0


class VerifyError(RuntimeError):
    """The run cannot continue. The message is safe for the user."""

    exit_code = 1


class LoginError(VerifyError):
    """The login request failed. The message never contains the token."""


def log(message: str) -> None:
    """Write one status line to stderr. Keep stdout for JSON and results."""
    print(message, file=sys.stderr, flush=True)


def mask_secret(text: str, secret: Optional[str]) -> str:
    """Remove a secret from a message."""
    if secret and secret in text:
        return text.replace(secret, MASK)
    return text


def parse_viewport(text: str) -> tuple[int, int]:
    """Parse ``1440x900`` into a pair of positive integers."""
    match = re.fullmatch(r"(\d+)x(\d+)", text.strip())
    if not match:
        raise argparse.ArgumentTypeError(f"Bad viewport '{text}'. Use WIDTHxHEIGHT, for example 1440x900.")
    width = int(match.group(1))
    height = int(match.group(2))
    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError(f"Bad viewport '{text}'. Width and height must be positive.")
    return width, height


def validate_http_url(value: str, flag: str, parser: argparse.ArgumentParser) -> str:
    """Stop when a URL is not http or https."""
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        parser.error(f"{flag} must be an http or https URL: {value}")
    return value


class Deadline:
    """One deadline for the whole run, in seconds."""

    def __init__(self, seconds: float) -> None:
        self.timeout = seconds
        self.end = time.monotonic() + seconds

    def remaining(self) -> float:
        return max(0.0, self.end - time.monotonic())

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def require(self, action: str) -> None:
        if self.expired():
            raise VerifyError(f"Timeout after {self.timeout:g}s while {action}.")


@dataclass
class Config:
    """The command line options of one verification run."""

    url: str
    out_dir: Path
    viewports: tuple[tuple[int, int], ...]
    wait_ms: int = 0
    wait_selector: Optional[str] = None
    assert_selectors: tuple[str, ...] = ()
    assert_texts: tuple[str, ...] = ()
    assert_no_console_errors: bool = False
    ignore_patterns: tuple[re.Pattern[str], ...] = ()
    login_url: Optional[str] = None
    login_token_env: Optional[str] = None
    timeout: int = DEFAULT_TIMEOUT
    dry_run: bool = False
    json_output: bool = False

    @property
    def login_configured(self) -> bool:
        return bool(self.login_url and self.login_token_env)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run",
        description=(
            "Open a page in headless Chrome over CDP. Capture desktop and mobile "
            "screenshots. Check selectors and text. Collect console errors."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  run --url https://example.com/ --out-dir ./out \\\n"
            "      --viewport 1440x900 --viewport 390x844 \\\n"
            "      --assert-selector 'main' --assert-text 'Example Domain'\n"
            "  run --url https://example.com/app --out-dir ./out \\\n"
            "      --login-url https://example.com/auth/login \\\n"
            "      --login-token-env UI_TOKEN --assert-no-console-errors --json\n"
        ),
    )
    parser.add_argument("--url", required=True, help="Page URL to open.")
    parser.add_argument("--out-dir", required=True, help="Directory for the screenshots.")
    parser.add_argument(
        "--viewport",
        action="append",
        type=parse_viewport,
        dest="viewports",
        help="Viewport WIDTHxHEIGHT. Repeat for more viewports. Default: 1440x900.",
    )
    parser.add_argument("--wait-ms", type=int, default=0, help="Wait time after each page load. Default: 0.")
    parser.add_argument("--wait-selector", default=None, help="Wait until this selector exists.")
    parser.add_argument(
        "--assert-selector",
        action="append",
        default=[],
        help="Require at least one element for this selector. Repeat for more selectors.",
    )
    parser.add_argument(
        "--assert-text",
        action="append",
        default=[],
        help="Require this text in the visible body text. Repeat for more texts.",
    )
    parser.add_argument(
        "--assert-no-console-errors",
        action="store_true",
        help="Require no console errors after filtering.",
    )
    parser.add_argument(
        "--ignore-console-pattern",
        action="append",
        default=[],
        help="Python regex. Drop matching console and page errors. Repeat for more patterns.",
    )
    parser.add_argument("--login-url", default=None, help="Login endpoint. Use with --login-token-env.")
    parser.add_argument(
        "--login-token-env",
        default=None,
        help="Environment variable that holds the login token. Use with --login-url.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Timeout in seconds for the whole run. Default: {DEFAULT_TIMEOUT}.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Validate the options. Launch nothing.")
    parser.add_argument("--json", action="store_true", help="Print one JSON object on stdout.")
    return parser


def parse_args(argv: Optional[Sequence[str]] = None) -> Config:
    parser = build_parser()
    args = parser.parse_args(argv)

    validate_http_url(args.url, "--url", parser)
    if args.wait_ms < 0:
        parser.error("--wait-ms must be 0 or more.")
    if args.timeout < 1:
        parser.error("--timeout must be 1 second or more.")
    if (args.login_url is None) != (args.login_token_env is None):
        parser.error("--login-url and --login-token-env must be given together.")
    if args.login_url is not None:
        validate_http_url(args.login_url, "--login-url", parser)
        token = os.environ.get(args.login_token_env, "")
        if not token:
            parser.error(
                f"Environment variable {args.login_token_env} is empty or not set. "
                "The login token comes from the environment only."
            )

    patterns = []
    for text in args.ignore_console_pattern:
        try:
            patterns.append(re.compile(text))
        except re.error as exc:
            parser.error(f"Bad --ignore-console-pattern '{text}': {exc}")

    requested = tuple(args.viewports) if args.viewports else (DEFAULT_VIEWPORT,)
    viewports = tuple(dict.fromkeys(requested))
    return Config(
        url=args.url,
        out_dir=Path(args.out_dir).expanduser().resolve(),
        viewports=viewports,
        wait_ms=args.wait_ms,
        wait_selector=args.wait_selector,
        assert_selectors=tuple(args.assert_selector),
        assert_texts=tuple(args.assert_text),
        assert_no_console_errors=args.assert_no_console_errors,
        ignore_patterns=tuple(patterns),
        login_url=args.login_url,
        login_token_env=args.login_token_env,
        timeout=args.timeout,
        dry_run=args.dry_run,
        json_output=args.json,
    )


def base_result(cfg: Config) -> dict:
    """Return the result object with every required key."""
    return {
        "ok": False,
        "url": cfg.url,
        "final_url": None,
        "title": None,
        "viewports": [
            {"width": width, "height": height, "mobile": width < 600}
            for width, height in cfg.viewports
        ],
        "screenshots": [],
        "assertions": [],
        "console_errors": [],
        "page_errors": [],
        "duration_ms": 0,
        "dry_run": cfg.dry_run,
        "login": None,
        "ignored_console_errors": 0,
    }


# --------------------------------------------------------------------- frames


def encode_frame(
    opcode: int,
    payload: bytes,
    mask_key: Optional[bytes] = None,
    fin: bool = True,
) -> bytes:
    """Encode one WebSocket frame. Mask client-to-server frames."""
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    header = bytearray([first])
    length = len(payload)
    mask_bit = 0x80 if mask_key is not None else 0x00
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header += struct.pack("!H", length)
    else:
        header.append(mask_bit | 127)
        header += struct.pack("!Q", length)
    if mask_key is not None:
        if len(mask_key) != 4:
            raise ValueError("A WebSocket mask key has four bytes.")
        header += mask_key
        payload = bytes(byte ^ mask_key[index % 4] for index, byte in enumerate(payload))
    return bytes(header) + payload


def parse_frame(data: bytes) -> Optional[tuple[bool, int, bytes, int]]:
    """Parse one frame. Return ``(fin, opcode, payload, consumed)`` or None."""
    if len(data) < 2:
        return None
    first, second = data[0], data[1]
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    offset = 2
    if length == 126:
        if len(data) < 4:
            return None
        length = struct.unpack("!H", data[2:4])[0]
        offset = 4
    elif length == 127:
        if len(data) < 10:
            return None
        length = struct.unpack("!Q", data[2:10])[0]
        offset = 10
    mask_key = None
    if masked:
        if len(data) < offset + 4:
            return None
        mask_key = data[offset : offset + 4]
        offset += 4
    if len(data) < offset + length:
        return None
    payload = data[offset : offset + length]
    if mask_key is not None:
        payload = bytes(byte ^ mask_key[index % 4] for index, byte in enumerate(payload))
    return fin, opcode, payload, offset + length


def build_handshake_request(host: str, port: int, path: str, key: str) -> str:
    """Build the HTTP upgrade request. Do not send an Origin header."""
    host_header = host if port == 80 else f"{host}:{port}"
    return (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    )


class WebSocketConnection:
    """A minimal WebSocket client for the CDP connection."""

    def __init__(self, sock: socket.socket, timeout: float, initial: bytes = b"") -> None:
        self.sock = sock
        self._buffer = initial
        self._closed = False
        self.sock.settimeout(max(0.1, timeout))

    @classmethod
    def connect(cls, host: str, port: int, path: str, timeout: float) -> "WebSocketConnection":
        sock = socket.create_connection((host, port), timeout=max(0.5, timeout))
        try:
            initial = cls._handshake(sock, host, port, path, timeout)
        except BaseException:
            sock.close()
            raise
        return cls(sock, timeout, initial)

    @staticmethod
    def _handshake(sock: socket.socket, host: str, port: int, path: str, timeout: float) -> bytes:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = build_handshake_request(host, port, path, key)
        sock.sendall(request.encode("ascii"))
        sock.settimeout(max(0.5, timeout))
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                raise VerifyError("The WebSocket handshake closed the connection early.")
            data += chunk
            if len(data) > 65536:
                raise VerifyError("The WebSocket handshake response is too large.")
        head, _, initial = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        status = lines[0].split(" ", 2)
        if len(status) < 2 or status[1] != "101":
            raise VerifyError(f"Chrome refused the WebSocket upgrade: {lines[0]!r}")
        headers = {}
        for line in lines[1:]:
            name, separator, value = line.partition(":")
            if separator:
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise VerifyError("The WebSocket handshake has a bad Sec-WebSocket-Accept value.")
        return initial

    def send_text(self, text: str) -> None:
        self._send_frame(OPCODE_TEXT, text.encode("utf-8"))

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise VerifyError("The WebSocket is closed.")
        self.sock.sendall(encode_frame(opcode, payload, mask_key=os.urandom(4)))

    def _read_frame(self) -> Optional[tuple[bool, int, bytes]]:
        while True:
            parsed = parse_frame(self._buffer)
            if parsed is not None:
                fin, opcode, payload, consumed = parsed
                self._buffer = self._buffer[consumed:]
                return fin, opcode, payload
            chunk = self.sock.recv(65536)
            if not chunk:
                return None
            self._buffer += chunk

    def recv_message(self) -> Optional[bytes]:
        """Return one complete text or binary message. Return None on close."""
        fragments: list[bytes] = []
        fragment_opcode: Optional[int] = None
        while True:
            frame = self._read_frame()
            if frame is None:
                return None
            fin, opcode, payload = frame
            if opcode == OPCODE_CLOSE:
                try:
                    self._send_frame(OPCODE_CLOSE, b"")
                except (OSError, VerifyError):
                    pass
                return None
            if opcode == OPCODE_PING:
                self._send_frame(OPCODE_PONG, payload)
                continue
            if opcode == OPCODE_PONG:
                continue
            if opcode in (OPCODE_TEXT, OPCODE_BINARY):
                if fin:
                    return payload
                fragments = [payload]
                fragment_opcode = opcode
                continue
            if opcode == OPCODE_CONTINUATION:
                if fragment_opcode is None:
                    raise VerifyError("Unexpected WebSocket continuation frame.")
                fragments.append(payload)
                if fin:
                    return b"".join(fragments)
                continue
            raise VerifyError(f"Unsupported WebSocket opcode {opcode}.")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.sock.sendall(encode_frame(OPCODE_CLOSE, b"", mask_key=os.urandom(4)))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ----------------------------------------------------------------------- CDP


def remote_text(obj: dict) -> str:
    """Return a readable text for one Runtime.RemoteObject."""
    if "unserializableValue" in obj:
        return str(obj["unserializableValue"])
    if obj.get("description"):
        return str(obj["description"])
    if "value" in obj:
        value = obj["value"]
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return str(obj.get("type") or "")


def exception_text(details: dict) -> str:
    """Return the text of one Runtime.ExceptionDetails."""
    exception = details.get("exception") or {}
    text = remote_text(exception) if isinstance(exception, dict) else ""
    if text:
        return text
    return str(details.get("text") or "")


class CdpConnection:
    """Send CDP JSON commands. Dispatch events to a handler."""

    def __init__(
        self,
        ws: WebSocketConnection,
        deadline: Deadline,
        handler: Optional[Callable[[str, dict], None]] = None,
    ) -> None:
        self.ws = ws
        self.deadline = deadline
        self.handler = handler
        self._next_id = 0

    def send(self, method: str, params: Optional[dict] = None) -> dict:
        self._next_id += 1
        message_id = self._next_id
        message = {"id": message_id, "method": method}
        if params:
            message["params"] = params
        self.ws.send_text(json.dumps(message))
        while True:
            remaining = self.deadline.remaining()
            if remaining <= 0.0:
                raise VerifyError(f"Timeout after {self.deadline.timeout:g}s while waiting for {method}.")
            self.ws.sock.settimeout(max(0.1, remaining))
            try:
                raw = self.ws.recv_message()
            except socket.timeout as exc:
                raise VerifyError(f"Timeout after {self.deadline.timeout:g}s while waiting for {method}.") from exc
            except OSError as exc:
                raise VerifyError(f"The CDP connection failed during {method}: {exc}") from exc
            if raw is None:
                raise VerifyError(f"Chrome closed the CDP connection during {method}.")
            try:
                incoming = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if incoming.get("id") == message_id:
                error = incoming.get("error")
                if error:
                    detail = error.get("message", "") if isinstance(error, dict) else str(error)
                    raise VerifyError(f"{method} failed: {detail}")
                return incoming.get("result") or {}
            if "method" in incoming and self.handler is not None:
                self.handler(str(incoming["method"]), incoming.get("params") or {})


class CdpPage:
    """Page operations for one Chrome page target."""

    def __init__(self, cdp: CdpConnection, out_dir: Path, deadline: Deadline) -> None:
        self.cdp = cdp
        self.out_dir = out_dir
        self.deadline = deadline
        self.console_errors: list[dict] = []
        self.page_errors: list[dict] = []
        self._seen: set[tuple[str, str]] = set()
        cdp.handler = self._on_event
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Log.enable")

    @classmethod
    def connect(cls, browser: "ChromeBrowser", cfg: Config, deadline: Deadline) -> "CdpPage":
        ws_url = browser.page_websocket_url(deadline)
        parts = urllib.parse.urlsplit(ws_url)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        host = parts.hostname or "127.0.0.1"
        port = parts.port or 80
        timeout = max(0.5, deadline.remaining())
        ws = WebSocketConnection.connect(host, port, path, timeout)
        try:
            return cls(CdpConnection(ws, deadline), cfg.out_dir, deadline)
        except BaseException:
            ws.close()
            raise

    # --------------------------------------------------------------- recording
    def _add_console(self, source: str, text: str, url: Optional[str] = None) -> None:
        key = (source, text, url)
        if key in self._seen:
            return
        self._seen.add(key)
        self.console_errors.append({"source": source, "text": text, "url": url})

    def _on_event(self, method: str, params: dict) -> None:
        if method == "Runtime.consoleAPICalled":
            if params.get("type") != "error":
                return
            args = params.get("args") or []
            self._add_console(
                "console",
                " ".join(remote_text(arg) for arg in args if isinstance(arg, dict)),
            )
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") == "error":
                url = entry.get("url")
                self._add_console(
                    str(entry.get("source") or "log"),
                    str(entry.get("text") or ""),
                    str(url) if url else None,
                )
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = exception_text(details)
            url = details.get("url")
            url = str(url) if url else None
            if not any(
                item["text"] == text and item.get("url") == url for item in self.page_errors
            ):
                self.page_errors.append({"source": "exception", "text": text, "url": url})

    # ----------------------------------------------------------------- page API
    def set_viewport(self, width: int, height: int) -> None:
        self.cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": 1,
                "mobile": width < 600,
            },
        )

    def clear_viewport(self) -> None:
        self.cdp.send("Emulation.clearDeviceMetricsOverride")

    def navigate(self, url: str) -> None:
        result = self.cdp.send("Page.navigate", {"url": url})
        error_text = result.get("errorText")
        if error_text:
            raise VerifyError(f"Cannot open {url}: {error_text}")
        while True:
            if self.evaluate("document.readyState") == "complete":
                return
            self.deadline.require("waiting for the page to load")
            time.sleep(min(POLL_SECONDS, self.deadline.remaining()))

    def evaluate(self, expression: str, await_promise: bool = False):
        result = self.cdp.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": await_promise},
        )
        details = result.get("exceptionDetails")
        if details:
            raise VerifyError(f"Cannot evaluate the page: {exception_text(details)}")
        return (result.get("result") or {}).get("value")

    def wait_ms(self, milliseconds: int) -> None:
        if milliseconds <= 0:
            return
        self.deadline.require(f"waiting {milliseconds}ms")
        seconds = min(milliseconds / 1000.0, self.deadline.remaining())
        time.sleep(seconds)

    def wait_for_selector(self, selector: str) -> None:
        expression = f"document.querySelector({json.dumps(selector)}) !== null"
        while True:
            if self.evaluate(expression) is True:
                return
            self.deadline.require(f"waiting for selector {selector!r}")
            time.sleep(min(POLL_SECONDS, self.deadline.remaining()))

    def count_selector(self, selector: str) -> int:
        value = self.evaluate(f"document.querySelectorAll({json.dumps(selector)}).length")
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def body_inner_text(self) -> str:
        return str(self.evaluate("document.body ? document.body.innerText : ''") or "")

    def title(self) -> str:
        return str(self.evaluate("document.title") or "")

    def final_url(self) -> str:
        return str(self.evaluate("location.href") or "")

    def screenshot(self, path: Path) -> None:
        result = self.cdp.send(
            "Page.captureScreenshot",
            {"format": "png", "captureBeyondViewport": False, "fromSurface": True},
        )
        data = result.get("data") or ""
        if not data:
            raise VerifyError("Chrome returned an empty screenshot.")
        path.write_bytes(base64.b64decode(data))

    def login(self, login_url: str, token: str) -> dict:
        return self.evaluate(build_login_expression(login_url, token), await_promise=True)

    def close(self) -> None:
        self.cdp.ws.close()


def build_login_expression(login_url: str, token: str) -> str:
    """Return the in-page async fetch that posts the token."""
    return (
        "(async () => {\n"
        f"  const url = {json.dumps(login_url)};\n"
        f"  const token = {json.dumps(token)};\n"
        "  try {\n"
        "    const response = await fetch(url, {\n"
        "      method: 'POST',\n"
        "      headers: {'Content-Type': 'application/json'},\n"
        "      body: JSON.stringify({token}),\n"
        "      credentials: 'include'\n"
        "    });\n"
        "    return {status: response.status};\n"
        "  } catch (error) {\n"
        "    return {error: String(error && error.message ? error.message : error)};\n"
        "  }\n"
        "})()"
    )


# -------------------------------------------------------------------- browser


def chrome_argv(chrome: str, user_data_dir: str) -> list[str]:
    """Return the Chrome command line. It never holds a secret."""
    return [
        chrome,
        "--headless=new",
        "--remote-debugging-port=0",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--hide-scrollbars",
        "--mute-audio",
        "about:blank",
    ]


def chrome_environment(cfg: Config) -> dict:
    """Return the Chrome environment without the login token variable."""
    environment = dict(os.environ)
    if cfg.login_token_env:
        environment.pop(cfg.login_token_env, None)
    return environment


def find_chrome() -> str:
    """Return the Chrome executable. Accept an environment override."""
    override = os.environ.get(CHROME_ENV, "").strip()
    if override:
        if os.path.isfile(override) and os.access(override, os.X_OK):
            return override
        found = shutil.which(override)
        if found:
            return found
        raise VerifyError(f"{CHROME_ENV} does not point to an executable: {override}")
    for name in CHROME_NAMES:
        found = shutil.which(name)
        if found:
            return found
    raise VerifyError(
        "Chrome not found. Install google-chrome or chromium, or set "
        f"{CHROME_ENV} to the Chrome executable."
    )


def terminate_process_group(proc: subprocess.Popen) -> None:
    """Terminate a process group with SIGTERM, then SIGKILL. Be idempotent."""
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        return
    for sig, grace in ((signal.SIGTERM, TERM_GRACE_SECONDS), (signal.SIGKILL, TERM_GRACE_SECONDS)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            break
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


class ChromeBrowser:
    """One Chrome process with a temporary user data directory."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.proc: Optional[subprocess.Popen] = None
        self.user_data_dir: Optional[str] = None
        self.port: Optional[int] = None
        self._closed = False

    def start(self, deadline: Deadline) -> int:
        chrome = find_chrome()
        self.user_data_dir = tempfile.mkdtemp(prefix="verify-web-ui-")
        argv = chrome_argv(chrome, self.user_data_dir)
        log(f"Launch {chrome} headless.")
        try:
            self.proc = subprocess.Popen(
                argv,
                env=chrome_environment(self.cfg),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise VerifyError(f"Cannot start Chrome: {exc}") from exc
        self.port = self._wait_for_port(deadline)
        return self.port

    def _wait_for_port(self, deadline: Deadline) -> int:
        assert self.user_data_dir is not None
        assert self.proc is not None
        port_file = Path(self.user_data_dir) / "DevToolsActivePort"
        while True:
            try:
                lines = port_file.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            if lines and lines[0].strip().isdigit():
                port = int(lines[0].strip())
                if 0 < port < 65536:
                    return port
            if self.proc.poll() is not None:
                raise VerifyError(
                    f"Chrome exited with code {self.proc.returncode} before the debugging port opened."
                )
            deadline.require("waiting for the Chrome debugging port")
            time.sleep(min(POLL_SECONDS, deadline.remaining()))

    def page_websocket_url(self, deadline: Deadline) -> str:
        if self.port is None:
            raise VerifyError("Chrome is not running.")
        timeout = max(0.5, min(5.0, deadline.remaining()))
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request("GET", "/json/list")
            response = connection.getresponse()
            body = response.read()
        except OSError as exc:
            raise VerifyError(f"Cannot read the Chrome target list: {exc}") from exc
        finally:
            connection.close()
        if response.status != 200:
            raise VerifyError(f"The Chrome target list returned HTTP {response.status}.")
        try:
            targets = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VerifyError("The Chrome target list is not valid JSON.") from exc
        pages = [
            target
            for target in targets
            if isinstance(target, dict)
            and target.get("type") == "page"
            and target.get("webSocketDebuggerUrl")
        ]
        if not pages:
            raise VerifyError("Chrome has no page target to attach to.")
        return str(pages[0]["webSocketDebuggerUrl"])

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc, self.proc = self.proc, None
        if proc is not None:
            terminate_process_group(proc)
        directory, self.user_data_dir = self.user_data_dir, None
        if directory:
            shutil.rmtree(directory, ignore_errors=True)


# --------------------------------------------------------------------- checks


def filter_errors(
    errors: Sequence[dict], patterns: Sequence[re.Pattern[str]]
) -> tuple[list[dict], int]:
    """Drop matching entries. Return the kept entries and the dropped count."""
    kept = []
    ignored = 0
    for item in errors:
        haystack = f"{item.get('source', '')} {item.get('text', '')} {item.get('url') or ''}"
        if any(pattern.search(haystack) for pattern in patterns):
            ignored += 1
            continue
        kept.append(item)
    return kept, ignored


def mask_error_record(item: dict, token: Optional[str]) -> dict:
    """Return an error record with the token removed from its text and URL."""
    url = item.get("url")
    return {
        "source": item.get("source", ""),
        "text": mask_secret(str(item.get("text", "")), token),
        "url": mask_secret(str(url), token) if url else None,
    }


def evaluate_assertions(cfg: Config, page) -> list[dict]:
    """Run the selector and text checks. Return one record for each check."""
    assertions: list[dict] = []
    for selector in cfg.assert_selectors:
        count = page.count_selector(selector)
        assertions.append(
            {"type": "selector", "selector": selector, "count": count, "ok": count >= 1}
        )
    if cfg.assert_texts:
        text = page.body_inner_text()
        for needle in cfg.assert_texts:
            assertions.append({"type": "text", "text": needle, "ok": needle in text})
    return assertions


def perform_login(page, cfg: Config) -> None:
    """Read the token from the environment and post it from the page."""
    assert cfg.login_url and cfg.login_token_env
    token = os.environ.get(cfg.login_token_env, "")
    if not token:
        raise LoginError(
            f"Environment variable {cfg.login_token_env} is empty. The login token comes "
            "from the environment only."
        )
    page.navigate(cfg.login_url)
    try:
        outcome = page.login(cfg.login_url, token)
    except VerifyError as exc:
        raise LoginError(mask_secret(f"Login request failed: {exc}", token)) from None
    status = outcome.get("status") if isinstance(outcome, dict) else None
    if isinstance(outcome, dict) and outcome.get("error"):
        raise LoginError(mask_secret(f"Login request failed: {outcome['error']}", token))
    if not isinstance(status, int) or not 200 <= status < 400:
        raise LoginError(f"Login failed: the login URL returned HTTP {status}.")


def run_page_checks(cfg: Config, page, result: dict) -> None:
    """Capture every viewport, run the assertions, and fill the result."""
    cfg.out_dir.mkdir(parents=True, exist_ok=True)

    token = os.environ.get(cfg.login_token_env, "") if cfg.login_token_env else None

    if cfg.login_configured:
        log(f"Login through {cfg.login_url}.")
        perform_login(page, cfg)
        result["login"] = True

    for width, height in cfg.viewports:
        log(f"Viewport {width}x{height}.")
        page.set_viewport(width, height)
        failed = False
        try:
            page.navigate(cfg.url)
            if cfg.wait_selector:
                page.wait_for_selector(cfg.wait_selector)
            page.wait_ms(cfg.wait_ms)
            screenshot = cfg.out_dir / f"viewport-{width}x{height}.png"
            page.screenshot(screenshot)
            result["screenshots"].append(str(screenshot.resolve()))
            result["final_url"] = page.final_url()
            result["title"] = page.title()
        except BaseException:
            failed = True
            raise
        finally:
            try:
                page.clear_viewport()
            except Exception:
                if not failed:
                    raise

    console_errors, ignored_console = filter_errors(page.console_errors, cfg.ignore_patterns)
    page_errors, ignored_pages = filter_errors(page.page_errors, cfg.ignore_patterns)
    result["console_errors"] = [mask_error_record(item, token) for item in console_errors]
    result["page_errors"] = [mask_error_record(item, token) for item in page_errors]
    result["ignored_console_errors"] = ignored_console + ignored_pages

    assertions = evaluate_assertions(cfg, page)
    if cfg.assert_no_console_errors:
        assertions.append(
            {"type": "console_errors", "count": len(console_errors), "ok": not console_errors}
        )
        assertions.append(
            {"type": "page_errors", "count": len(page_errors), "ok": not page_errors}
        )
    result["assertions"] = assertions
    result["ok"] = all(item["ok"] for item in assertions)


def verify(
    cfg: Config,
    result: Optional[dict] = None,
    *,
    page_factory: Optional[Callable] = None,
    browser_factory: Optional[Callable] = None,
) -> dict:
    """Run one verification. Always close the browser and the temp directory."""
    if result is None:
        result = base_result(cfg)
    if cfg.dry_run:
        result["ok"] = True
        result["duration_ms"] = 0
        if cfg.login_configured:
            result["login"] = False
        return result

    started = time.monotonic()
    deadline = Deadline(cfg.timeout)
    browser = (browser_factory or ChromeBrowser)(cfg)
    page = None
    try:
        browser.start(deadline)
        if page_factory is not None:
            page = page_factory(browser, cfg, deadline)
        else:
            page = CdpPage.connect(browser, cfg, deadline)
        try:
            run_page_checks(cfg, page, result)
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
    finally:
        browser.close()
        result["duration_ms"] = int((time.monotonic() - started) * 1000)
    return result


def exit_code_for(result: dict) -> int:
    return 0 if result.get("ok") else 1


# --------------------------------------------------------------------- output


def human_summary(result: dict) -> None:
    """Print the result in a readable form."""
    print("Status: " + ("OK" if result.get("ok") else "FAILED"))
    print(f"URL: {result.get('url')}")
    if result.get("final_url"):
        print(f"Final URL: {result['final_url']}")
    if result.get("title") is not None:
        print(f"Title: {result['title']}")
    print(f"Duration ms: {result.get('duration_ms')}")
    for screenshot in result.get("screenshots") or []:
        print(f"Screenshot: {screenshot}")
    for assertion in result.get("assertions") or []:
        state = "pass" if assertion.get("ok") else "FAIL"
        label = assertion.get("selector") or assertion.get("text") or assertion.get("type")
        print(f"Assertion {state}: {assertion.get('type')} {label}")
    for error in result.get("console_errors") or []:
        print(f"Console error [{error.get('source')}]: {error.get('text')}")
    for error in result.get("page_errors") or []:
        print(f"Page error [{error.get('source')}]: {error.get('text')}")
    if result.get("ignored_console_errors"):
        print(f"Ignored errors: {result['ignored_console_errors']}")


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    page_factory: Optional[Callable] = None,
    browser_factory: Optional[Callable] = None,
) -> int:
    cfg = parse_args(argv)
    token = os.environ.get(cfg.login_token_env, "") if cfg.login_token_env else None
    result = base_result(cfg)
    code = 0
    try:
        verify(cfg, result, page_factory=page_factory, browser_factory=browser_factory)
    except VerifyError as exc:
        result["ok"] = False
        message = mask_secret(str(exc), token)
        result["error"] = message
        if cfg.login_configured and result.get("login") is not True:
            result["login"] = False
        if isinstance(exc, LoginError):
            result["login_error"] = message
        log(f"Error: {message}")
        code = exc.exit_code
    except OSError as exc:
        result["ok"] = False
        message = mask_secret(str(exc), token)
        result["error"] = message
        if cfg.login_configured and result.get("login") is not True:
            result["login"] = False
        log(f"Error: {message}")
        code = 1
    if code == 0:
        code = exit_code_for(result)
    if cfg.json_output or cfg.dry_run:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        human_summary(result)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("Interrupted.")
        sys.exit(130)
