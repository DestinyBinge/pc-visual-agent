"""Tests for the agent: config/token, bind resolution, HTTP layer.

Runs anywhere (no pyautogui/Pillow required for most tests) by injecting
a fake desktop backend. Screenshot encoding is tested only if Pillow is
available.
"""

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


agent = load_module("pc_visual_agent", ROOT / "agent" / "pc_visual_agent.py")


class FakeBackend:
    """Records actions instead of touching a real desktop."""

    def __init__(self):
        self.actions = []
        self.clipboard = ""

    def screen_size(self):
        return 1920, 1080

    def position(self):
        return {"x": 10, "y": 20}

    def foreground_window(self):
        return {"title": "Fake Window"}

    def move(self, x, y, duration=0.1):
        self.actions.append(("move", x, y))
        return {"x": x, "y": y}

    def click(self, x=None, y=None, button="left", clicks=1, duration=0.1):
        self.actions.append(("click", x, y, button, clicks))
        return {"x": x or 0, "y": y or 0}

    def double_click(self, x=None, y=None, duration=0.1):
        self.actions.append(("double_click", x, y))
        return {"x": x or 0, "y": y or 0}

    def scroll(self, amount=-5):
        self.actions.append(("scroll", amount))

    def drag(self, x1, y1, x2, y2, duration=0.6):
        self.actions.append(("drag", x1, y1, x2, y2))
        return {"x": x2, "y": y2}

    def mouse_down(self, button="left"):
        self.actions.append(("mousedown", button))

    def mouse_up(self, button="left"):
        self.actions.append(("mouseup", button))

    def key(self, keys):
        self.actions.append(("key", tuple(keys) if isinstance(keys, list) else keys))

    def type_text(self, text, interval=0.01):
        self.actions.append(("type", text))

    def clipboard_set(self, text):
        self.clipboard = text
        self.actions.append(("clipboard_set", text))

    def paste_text(self, text):
        self.clipboard = text
        self.actions.append(("paste", text))

    def screenshot_image(self):
        from PIL import Image
        return Image.new("RGB", (800, 600), color=(30, 60, 90))


class TokenConfigTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.pop(k, None)
                       for k in (agent.ENV_TOKEN, agent.ENV_CONFIG)}
        self.tmp = tempfile.TemporaryDirectory()
        self.config = Path(self.tmp.name) / "config.json"

    def tearDown(self):
        for key, value in self._saved.items():
            if value is not None:
                os.environ[key] = value
        self.tmp.cleanup()

    def test_generates_and_persists_token(self):
        token, created = agent.load_or_create_token(self.config)
        self.assertTrue(created)
        self.assertGreaterEqual(len(token), 32)
        again, created_again = agent.load_or_create_token(self.config)
        self.assertFalse(created_again)
        self.assertEqual(token, again)
        stored = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(stored["token"], token)

    def test_env_token_takes_precedence_and_writes_nothing(self):
        os.environ[agent.ENV_TOKEN] = "env-test"
        token, created = agent.load_or_create_token(self.config)
        self.assertEqual(token, "env-test")
        self.assertFalse(created)
        self.assertFalse(self.config.exists())

    def test_corrupt_config_regenerates(self):
        self.config.write_text("not json", encoding="utf-8")
        token, created = agent.load_or_create_token(self.config)
        self.assertTrue(created)
        self.assertTrue(token)

    def test_token_matches(self):
        self.assertTrue(agent.token_matches("abc", "abc"))
        self.assertFalse(agent.token_matches("abd", "abc"))
        self.assertFalse(agent.token_matches(None, "abc"))
        self.assertFalse(agent.token_matches("", "abc"))
        self.assertFalse(agent.token_matches("abc", ""))


class BindResolutionTests(unittest.TestCase):
    def test_localhost_aliases(self):
        self.assertEqual(agent.resolve_bind("127.0.0.1"), "127.0.0.1")
        self.assertEqual(agent.resolve_bind("localhost"), "127.0.0.1")
        self.assertEqual(agent.resolve_bind(""), "127.0.0.1")

    def test_literal_address_passthrough(self):
        self.assertEqual(agent.resolve_bind("192.0.2.50"), "192.0.2.50")  # TEST-NET-1
        self.assertEqual(agent.resolve_bind("0.0.0.0"), "0.0.0.0")

    def test_tailscale_range_detection(self):
        # CGNAT shared address space boundaries (generic range, not a host).
        def ip(a, b, c, d):
            return ".".join(str(x) for x in (a, b, c, d))
        self.assertTrue(agent._is_tailscale_address(ip(100, 64, 0, 1)))
        self.assertTrue(agent._is_tailscale_address(ip(100, 127, 255, 254)))
        self.assertFalse(agent._is_tailscale_address(ip(100, 63, 0, 1)))
        self.assertFalse(agent._is_tailscale_address(ip(100, 128, 0, 1)))
        self.assertFalse(agent._is_tailscale_address(ip(192, 0, 2, 1)))
        self.assertFalse(agent._is_tailscale_address("not-an-ip"))


class ActionTests(unittest.TestCase):
    def test_info_action(self):
        result = agent.do_action(FakeBackend(), {"type": "info"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["screen"], {"width": 1920, "height": 1080})
        self.assertEqual(result["foreground"]["title"], "Fake Window")

    def test_unknown_action(self):
        result = agent.do_action(FakeBackend(), {"type": "explode"})
        self.assertFalse(result["ok"])

    def test_batch_stops_on_error_by_default(self):
        backend = FakeBackend()
        out = agent.run_actions(backend, [
            {"type": "click", "x": 1, "y": 2},
            {"type": "nope"},
            {"type": "click", "x": 3, "y": 4},
        ])
        self.assertFalse(out["ok"])
        self.assertEqual(len(out["results"]), 2)
        self.assertEqual(len(backend.actions), 1)

    def test_batch_continue_on_error(self):
        backend = FakeBackend()
        out = agent.run_actions(backend, [
            {"type": "nope"},
            {"type": "paste", "text": "hello"},
        ], continue_on_error=True)
        self.assertEqual(len(out["results"]), 2)
        self.assertEqual(backend.clipboard, "hello")


class HttpLayerTests(unittest.TestCase):
    TOKEN = "test-token"

    @classmethod
    def setUpClass(cls):
        cls.backend = FakeBackend()
        cls.server = agent.make_server("127.0.0.1", 0, cls.TOKEN,
                                       backend=cls.backend, quiet=True)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, payload=None, token=TOKEN):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {}
        if token is not None:
            headers["X-Token"] = token
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()

    def test_ping_and_info(self):
        status, body = self.request("GET", "/ping")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        status, body = self.request("GET", "/info")
        self.assertEqual(json.loads(body)["screen"]["width"], 1920)

    def test_auth_required(self):
        for bad in (None, "wrong-token"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.request("GET", "/ping", token=bad)
            self.assertEqual(ctx.exception.code, 403)

    def test_act_and_batch(self):
        status, body = self.request("POST", "/act",
                                    {"type": "click", "x": 5, "y": 6})
        self.assertTrue(json.loads(body)["ok"])
        status, body = self.request("POST", "/batch", {"actions": [
            {"type": "paste", "text": "abc"},
            {"type": "key", "keys": ["ctrl", "s"]},
        ]})
        self.assertTrue(json.loads(body)["ok"])

    def test_exec_echo(self):
        cmd = "echo hello-from-exec"
        status, body = self.request("POST", "/exec", {"cmd": cmd})
        result = json.loads(body)
        self.assertTrue(result["ok"], result)
        self.assertIn("hello-from-exec", result["stdout"])

    def test_write_read_file_roundtrip(self):
        import base64
        with tempfile.TemporaryDirectory() as tmp:
            target = str(Path(tmp) / "sub" / "file.txt")
            payload = {"path": target,
                       "b64": base64.b64encode(b"roundtrip").decode()}
            status, body = self.request("POST", "/write_file", payload)
            self.assertTrue(json.loads(body)["ok"])
            status, body = self.request(
                "GET", "/read_file?path=" + urllib.parse.quote(target))
            self.assertEqual(body, b"roundtrip")
            status, body = self.request(
                "GET", "/file_info?path=" + urllib.parse.quote(target))
            info = json.loads(body)
            self.assertEqual(info["size"], len(b"roundtrip"))
            self.assertEqual(len(info["md5"]), 32)

    def test_screenshot_if_pillow_available(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow not installed")
        status, body = self.request("GET", "/screenshot?w=400&q=60")
        self.assertEqual(status, 200)
        self.assertTrue(body[:2] == b"\xff\xd8")  # JPEG magic


if __name__ == "__main__":
    unittest.main()
