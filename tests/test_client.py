"""Client tests: argument parsing and request construction (mocked HTTP)."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


client_mod = load_module("pc_client", ROOT / "client" / "pc_client.py")


class FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ClientTests(unittest.TestCase):
    def test_info_request_carries_token_header(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["token"] = req.headers.get("X-token")
            captured["method"] = req.get_method()
            return FakeResponse(json.dumps({"ok": True}).encode())

        client = client_mod.Client("127.0.0.1", 8765, "tok-for-test")
        with mock.patch.object(client_mod.urllib.request, "urlopen",
                               fake_urlopen):
            result = client.info()
        self.assertTrue(result["ok"])
        self.assertEqual(captured["url"], "http://127.0.0.1:8765/info")
        self.assertEqual(captured["token"], "tok-for-test")
        self.assertEqual(captured["method"], "GET")

    def test_exec_payload(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["payload"] = json.loads(req.data.decode())
            return FakeResponse(json.dumps(
                {"ok": True, "stdout": "hi\n", "stderr": ""}).encode())

        client = client_mod.Client("127.0.0.1", 8765, "tok-for-test")
        with mock.patch.object(client_mod.urllib.request, "urlopen",
                               fake_urlopen):
            client.exec("echo hi", shell="powershell", timeout=5)
        self.assertEqual(captured["payload"]["cmd"], "echo hi")
        self.assertEqual(captured["payload"]["shell"], "powershell")
        self.assertEqual(captured["payload"]["timeout"], 5)

    def test_parser_defaults_and_commands(self):
        parser = client_mod.build_parser()
        args = parser.parse_args(["--token", "x", "click", "10", "20"])
        self.assertEqual((args.command, args.x, args.y), ("click", 10, 20))
        args = parser.parse_args(["--token", "x", "key", "ctrl", "s"])
        self.assertEqual(args.keys, ["ctrl", "s"])
        args = parser.parse_args(["--token", "x", "screenshot"])
        self.assertEqual(args.out, "screenshot.jpg")

    def test_missing_token_exits_with_code_2(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            code = client_mod.main(["info"])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
