#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PC Visual Agent — a small HTTP bridge that lets an AI agent (or any program
you control) *see* and *operate* a Windows desktop: screenshots, mouse,
keyboard, clipboard paste, shell commands, and file transfer.

SECURITY: this is remote control by design. Anyone holding the token can
run arbitrary commands on the machine. Run it only on a private network
(e.g. Tailscale) or localhost. NEVER expose it to the public internet.
See SECURITY.md and the README's security section before first use.

Token handling:
  1. If the PC_VISUAL_AGENT_TOKEN environment variable is set, it is used.
  2. Otherwise a random token is generated on first run and stored in a
     local config file (default: ~/.pc-visual-agent/config.json, override
     with PC_VISUAL_AGENT_CONFIG). The token is printed to the local
     console only on that first run. It is never hard-coded.

Binding:
  Default is 127.0.0.1 (localhost only).
  --bind tailscale   bind to this machine's Tailscale (CGNAT) address
  --bind <address>   bind to a specific address
  --bind 0.0.0.0     bind everywhere (loud warning; strongly discouraged)

Dependencies (Windows host): pyautogui, pillow. See requirements.txt.
The module imports cleanly without them (lazy backend loading) so the
config/auth logic can be unit-tested anywhere.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "0.1.0"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 64 * 1024 * 1024          # cap request bodies (file uploads)
MAX_EXEC_TIMEOUT = 600.0                    # seconds
ENV_TOKEN = "PC_VISUAL_AGENT_TOKEN"
ENV_CONFIG = "PC_VISUAL_AGENT_CONFIG"


# --------------------------------------------------------------------------
# Config / token handling
# --------------------------------------------------------------------------

def default_config_path() -> Path:
    override = os.environ.get(ENV_CONFIG)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".pc-visual-agent" / "config.json"


def _read_config(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_config(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write then restrict permissions where the OS supports it.
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows ACLs differ; the file lives in the user's profile.


def load_or_create_token(config_path: Path | None = None) -> tuple[str, bool]:
    """Return (token, created_now).

    Precedence: environment variable > existing config file > generate new.
    """
    env_token = os.environ.get(ENV_TOKEN, "").strip()
    if env_token:
        return env_token, False
    path = config_path or default_config_path()
    existing = str(_read_config(path).get("token", "")).strip()
    if existing:
        return existing, False
    token = secrets.token_hex(32)
    _write_config(path, {"token": token})
    return token, True


def token_matches(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided, expected)


# --------------------------------------------------------------------------
# Bind-address resolution
# --------------------------------------------------------------------------

def _is_tailscale_address(ip: str) -> bool:
    """True for addresses in the CGNAT shared address space Tailscale uses."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    # CGNAT range, built arithmetically to keep the check self-documenting.
    network = ipaddress.ip_network(((100 << 24) | (64 << 16), 10))
    return addr in network


def detect_tailscale_address() -> str | None:
    """Best-effort detection of this machine's Tailscale IPv4 address."""
    candidates: set[str] = set()
    try:
        _, _, addrs = socket.gethostbyname_ex(socket.gethostname())
        candidates.update(addrs)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidates.add(info[4][0])
    except OSError:
        pass
    for ip in sorted(candidates):
        if _is_tailscale_address(ip):
            return ip
    return None


def resolve_bind(bind: str) -> str:
    """Resolve --bind value ('localhost' | 'tailscale' | literal address)."""
    if not (bind or "").strip():
        return "127.0.0.1"
    value = bind.strip().lower()
    if value in ("localhost", "loopback"):
        return "127.0.0.1"
    if value == "tailscale":
        addr = detect_tailscale_address()
        if not addr:
            raise SystemExit(
                "Could not detect a Tailscale address on this machine. "
                "Is Tailscale running and connected? Alternatively pass an "
                "explicit private address with --bind <address>."
            )
        return addr
    return bind.strip()


# --------------------------------------------------------------------------
# Desktop backend (lazy Windows imports; injectable for tests)
# --------------------------------------------------------------------------

class DesktopBackend:
    """Real desktop control via pyautogui + Pillow. Imported lazily."""

    def __init__(self) -> None:
        import pyautogui  # noqa: F401  (Windows host dependency)
        from PIL import Image  # noqa: F401

        self._pyautogui = pyautogui
        pyautogui.FAILSAFE = True   # slam mouse to top-left corner to abort
        pyautogui.PAUSE = 0.05

    # -- info ------------------------------------------------------------
    def screen_size(self) -> tuple[int, int]:
        size = self._pyautogui.size()
        return int(size.width), int(size.height)

    def position(self) -> dict:
        pos = self._pyautogui.position()
        return {"x": int(pos.x), "y": int(pos.y)}

    def foreground_window(self) -> dict:
        """Title of the foreground window (Windows only; {} elsewhere)."""
        if sys.platform != "win32":
            return {}
        try:
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            return {"title": buf.value}
        except Exception:
            return {}

    # -- mouse / keyboard --------------------------------------------------
    def move(self, x: int, y: int, duration: float = 0.1) -> dict:
        self._pyautogui.moveTo(int(x), int(y), duration=float(duration))
        return self.position()

    def click(self, x=None, y=None, button: str = "left", clicks: int = 1,
              duration: float = 0.1) -> dict:
        if x is not None and y is not None:
            self._pyautogui.moveTo(int(x), int(y), duration=float(duration))
        self._pyautogui.click(button=button, clicks=int(clicks))
        return self.position()

    def double_click(self, x=None, y=None, duration: float = 0.1) -> dict:
        if x is not None and y is not None:
            self._pyautogui.moveTo(int(x), int(y), duration=float(duration))
        self._pyautogui.doubleClick()
        return self.position()

    def scroll(self, amount: int = -5) -> None:
        self._pyautogui.scroll(int(amount))

    def drag(self, x1: int, y1: int, x2: int, y2: int,
             duration: float = 0.6) -> dict:
        self._pyautogui.moveTo(int(x1), int(y1))
        self._pyautogui.dragTo(int(x2), int(y2), duration=float(duration),
                               button="left")
        return {"x": int(x2), "y": int(y2)}

    def mouse_down(self, button: str = "left") -> None:
        self._pyautogui.mouseDown(button=button)

    def mouse_up(self, button: str = "left") -> None:
        self._pyautogui.mouseUp(button=button)

    def key(self, keys) -> None:
        if isinstance(keys, str):
            keys = [keys]
        keys = [str(k) for k in keys]
        if len(keys) > 1:
            self._pyautogui.hotkey(*keys)
        elif keys:
            self._pyautogui.press(keys[0])

    def type_text(self, text: str, interval: float = 0.01) -> None:
        # Note: pyautogui.write handles ASCII reliably; for CJK / IME text
        # use paste_text (clipboard) instead — see README discipline notes.
        self._pyautogui.write(text, interval=float(interval))

    # -- clipboard ---------------------------------------------------------
    def clipboard_set(self, text: str) -> None:
        if sys.platform == "win32":
            self._clipboard_set_windows(text)
        else:
            self._pyautogui.copy(text)  # may not exist on all platforms

    @staticmethod
    def _clipboard_set_windows(text: str) -> None:
        import ctypes
        from ctypes import wintypes

        data = text.encode("utf-16-le") + b"\x00\x00"
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        if not user32.OpenClipboard(None):
            raise RuntimeError("OpenClipboard failed")
        try:
            user32.EmptyClipboard()
            handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
            ptr = kernel32.GlobalLock(handle)
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
                raise RuntimeError("SetClipboardData failed")
        finally:
            user32.CloseClipboard()

    def paste_text(self, text: str) -> None:
        self.clipboard_set(text)
        self._pyautogui.hotkey("ctrl", "v")

    # -- screenshot ----------------------------------------------------------
    def screenshot_image(self):
        return self._pyautogui.screenshot()


def encode_screenshot(image, width: int = 1280, quality: int = 70,
                      fmt: str = "jpg", crop: dict | None = None) -> bytes:
    """Crop (original-pixel coords), downscale, and encode a PIL image."""
    from PIL import Image

    img = image
    if crop:
        cx, cy = int(crop.get("x", 0)), int(crop.get("y", 0))
        cw, ch = int(crop.get("w", 0)), int(crop.get("h", 0))
        if cw > 0 and ch > 0:
            img = img.crop((cx, cy, cx + cw, cy + ch))
    if width and img.width > width:
        img = img.resize((width, int(img.height * width / img.width)),
                         Image.LANCZOS)
    buf = io.BytesIO()
    if (fmt or "jpg").lower() == "png":
        img.save(buf, format="PNG")
    else:
        img.convert("RGB").save(buf, format="JPEG", quality=int(quality))
    return buf.getvalue()


# --------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------

def do_action(backend, act: dict) -> dict:
    t = act.get("type")
    if t == "move":
        return {"ok": True, "pos": backend.move(act["x"], act["y"],
                                                act.get("duration", 0.1))}
    if t == "click":
        return {"ok": True, "pos": backend.click(
            act.get("x"), act.get("y"), act.get("button", "left"),
            act.get("clicks", 1), act.get("duration", 0.1))}
    if t == "double_click":
        return {"ok": True, "pos": backend.double_click(
            act.get("x"), act.get("y"), act.get("duration", 0.1))}
    if t == "scroll":
        backend.scroll(act.get("amount", -5))
        return {"ok": True}
    if t in ("key", "hotkey"):
        backend.key(act.get("keys", []))
        return {"ok": True}
    if t == "type":
        backend.type_text(act.get("text", ""), act.get("interval", 0.01))
        return {"ok": True}
    if t == "clipboard_set":
        backend.clipboard_set(act.get("text", ""))
        return {"ok": True}
    if t == "paste":
        backend.paste_text(act.get("text", ""))
        return {"ok": True}
    if t == "drag":
        return {"ok": True, "pos": backend.drag(
            act["x1"], act["y1"], act["x2"], act["y2"],
            act.get("duration", 0.6))}
    if t == "mousedown":
        backend.mouse_down(act.get("button", "left"))
        return {"ok": True}
    if t == "mouseup":
        backend.mouse_up(act.get("button", "left"))
        return {"ok": True}
    if t == "wait":
        time.sleep(min(float(act.get("seconds", 1)), 60.0))
        return {"ok": True}
    if t == "info":
        width, height = backend.screen_size()
        return {"ok": True, "version": VERSION,
                "screen": {"width": width, "height": height},
                "pos": backend.position(),
                "foreground": backend.foreground_window()}
    if t == "foreground":
        return {"ok": True, "foreground": backend.foreground_window()}
    return {"ok": False, "error": f"unknown action type: {t}"}


def run_actions(backend, actions, continue_on_error: bool = False) -> dict:
    results = []
    for act in actions or []:
        try:
            result = do_action(backend, act)
        except Exception as exc:  # one bad action must not kill the server
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        results.append(result)
        if not result.get("ok") and not continue_on_error:
            break
    return {"ok": all(r.get("ok") for r in results), "results": results}


# --------------------------------------------------------------------------
# Shell execution
# --------------------------------------------------------------------------

def _decode_output(raw: bytes | None) -> str:
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", errors="replace")


def _shell_args(cmd: str, shell: str) -> list[str]:
    shell = (shell or "").lower()
    if sys.platform == "win32":
        if shell == "cmd":
            return ["cmd", "/c", cmd]
        # PowerShell via -EncodedCommand avoids quoting/encoding pitfalls
        # when commands contain non-ASCII text.
        encoded = base64.b64encode(cmd.encode("utf-16-le")).decode()
        return ["powershell", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
    return ["/bin/sh", "-c", cmd]


def do_exec(req: dict) -> dict:
    cmd = req.get("cmd", "")
    if not cmd:
        return {"ok": False, "error": "missing cmd"}
    shell = req.get("shell") or ("powershell" if sys.platform == "win32" else "sh")
    timeout = min(float(req.get("timeout", 120)), MAX_EXEC_TIMEOUT)
    cwd = req.get("cwd") or None
    args = _shell_args(cmd, shell)
    if req.get("detached"):
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         **kwargs)
        return {"ok": True, "detached": True}
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True,
                              timeout=timeout)
        return {"ok": proc.returncode == 0, "code": proc.returncode,
                "stdout": _decode_output(proc.stdout)[-200_000:],
                "stderr": _decode_output(proc.stderr)[-50_000:]}
    except subprocess.TimeoutExpired as exc:
        return {"ok": False, "error": f"timeout after {timeout}s",
                "stdout": _decode_output(exc.stdout)[-50_000:],
                "stderr": _decode_output(exc.stderr)[-20_000:]}


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

def make_handler(token: str, backend, quiet: bool = False):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # never log query strings/tokens
            if not quiet:
                sys.stderr.write(f"{self.command} {urlparse(self.path).path}\n")

        # -- helpers ------------------------------------------------------
        def _authorized(self) -> bool:
            if token_matches(self.headers.get("X-Token"), token):
                return True
            body = b"forbidden"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False

        def _json(self, obj, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _bytes(self, data: bytes, content_type: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body_json(self) -> dict:
            length = int(self.headers.get("Content-Length", 0))
            if length > MAX_BODY_BYTES:
                raise ValueError("request body too large")
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw or b"{}")

        # -- GET ------------------------------------------------------------
        def do_GET(self):
            if not self._authorized():
                return
            parsed = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            try:
                if parsed.path == "/ping":
                    self._json({"ok": True, "version": VERSION})
                elif parsed.path == "/info":
                    self._json(do_action(backend, {"type": "info"}))
                elif parsed.path == "/screenshot":
                    crop = None
                    if "cw" in q and "ch" in q:
                        crop = {"x": q.get("cx", 0), "y": q.get("cy", 0),
                                "w": q["cw"], "h": q["ch"]}
                    fmt = (q.get("fmt") or "jpg").lower()
                    data = encode_screenshot(
                        backend.screenshot_image(),
                        width=int(q.get("w", 1280)),
                        quality=int(q.get("q", 70)), fmt=fmt, crop=crop)
                    self._bytes(data, "image/png" if fmt == "png"
                                else "image/jpeg")
                elif parsed.path == "/file_info":
                    path = q.get("path", "")
                    if not os.path.isfile(path):
                        self._json({"ok": False, "error": "not a file"}, 404)
                        return
                    digest = hashlib.md5()
                    with open(path, "rb") as f:
                        for chunk in iter(lambda: f.read(1 << 20), b""):
                            digest.update(chunk)
                    self._json({"ok": True, "path": path,
                                "size": os.path.getsize(path),
                                "md5": digest.hexdigest()})
                elif parsed.path == "/read_file":
                    path = q.get("path", "")
                    if not os.path.isfile(path):
                        self._json({"ok": False, "error": "not a file"}, 404)
                        return
                    with open(path, "rb") as f:
                        self._bytes(f.read(), "application/octet-stream")
                else:
                    self._json({"ok": False, "error": "not found"}, 404)
            except Exception as exc:
                self._json({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}, 500)

        # -- POST -----------------------------------------------------------
        def do_POST(self):
            if not self._authorized():
                return
            parsed = urlparse(self.path)
            try:
                req = self._body_json()
                if parsed.path == "/act":
                    self._json(do_action(backend, req))
                elif parsed.path == "/batch":
                    self._json(run_actions(
                        backend, req.get("actions", []),
                        bool(req.get("continue_on_error"))))
                elif parsed.path == "/do":
                    # Batch actions + optional screenshot in one round trip.
                    out = run_actions(backend, req.get("actions", []),
                                      bool(req.get("continue_on_error")))
                    shot = req.get("shot")
                    if shot is not None:
                        opts = shot if isinstance(shot, dict) else {}
                        data = encode_screenshot(
                            backend.screenshot_image(),
                            width=int(opts.get("w", 1280)),
                            quality=int(opts.get("q", 70)),
                            fmt=opts.get("fmt", "jpg"),
                            crop=opts.get("crop"))
                        out["shot_b64"] = base64.b64encode(data).decode()
                        out["shot_size"] = len(data)
                    self._json(out)
                elif parsed.path == "/exec":
                    self._json(do_exec(req))
                elif parsed.path == "/write_file":
                    path = req["path"]
                    parent = os.path.dirname(os.path.abspath(path))
                    os.makedirs(parent, exist_ok=True)
                    data = base64.b64decode(req.get("b64", ""))
                    mode = "ab" if req.get("append") else "wb"
                    with open(path, mode) as f:
                        f.write(data)
                    self._json({"ok": True, "path": path,
                                "size": os.path.getsize(path)})
                else:
                    self._json({"ok": False, "error": "not found"}, 404)
            except Exception as exc:
                self._json({"ok": False,
                            "error": f"{type(exc).__name__}: {exc}"}, 500)

    return Handler


def make_server(bind: str, port: int, token: str, backend=None,
                quiet: bool = False) -> ThreadingHTTPServer:
    if backend is None:
        backend = DesktopBackend()
    return ThreadingHTTPServer((bind, port),
                               make_handler(token, backend, quiet=quiet))


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="PC Visual Agent — screenshot/mouse/keyboard/exec "
                    "bridge for a desktop you own. Private network only!")
    parser.add_argument("--bind", default="127.0.0.1",
                        help="127.0.0.1 (default), 'tailscale', a specific "
                             "private address, or 0.0.0.0 (discouraged)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--quiet", action="store_true",
                        help="suppress per-request logging")
    args = parser.parse_args(argv)

    bind = resolve_bind(args.bind)
    token, created = load_or_create_token()
    if created:
        print("=" * 68)
        print("First run: a new access token was generated and saved to")
        print(f"  {default_config_path()}")
        print("Copy it into your client configuration now. Anyone holding")
        print("this token can fully control this machine — treat it like a")
        print("password and never share it or commit it to a repository.")
        print(f"Token: {token}")
        print("=" * 68)
    if bind == "0.0.0.0":
        print("!" * 68)
        print("WARNING: binding to 0.0.0.0 exposes this remote-control")
        print("service on EVERY network interface. If any of them faces")
        print("the public internet, anyone who finds the port and token")
        print("owns this machine. Prefer --bind tailscale or localhost")
        print("plus a private tunnel. You were warned.")
        print("!" * 68)

    server = make_server(bind, args.port, token, quiet=args.quiet)
    print(f"PC Visual Agent v{VERSION} listening on {bind}:{args.port}")
    print("Keep this window open; Ctrl+C or closing it stops the agent. "
          "Mouse slammed to the top-left corner triggers the failsafe.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
