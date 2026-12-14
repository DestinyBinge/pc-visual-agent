"""Fleet tests: config loading, routing, locks, status (mocked HTTP)."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fleet = load_module("fleet_client", ROOT / "fleet" / "fleet_client.py")


def write_config(tmpdir, payload):
    path = Path(tmpdir) / "nodes.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


GOOD_CONFIG = {
    "nodes": [
        {"name": "node-a", "host": "node-a.example.ts.net", "port": 8765,
         "token_env": "TOK_A", "roles": ["gpu", "render"]},
        {"name": "node-b", "host": "node-b.example.ts.net",
         "token_env": "TOK_B", "roles": ["office"]},
        {"name": "node-c", "host": "node-c.example.ts.net",
         "token_env": "TOK_C", "roles": ["gpu", "dedicated"]},
    ]
}


class FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ConfigTests(unittest.TestCase):
    def test_loads_nodes_with_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            nodes = fleet.load_config(write_config(tmp, GOOD_CONFIG))
        self.assertEqual([n.name for n in nodes],
                         ["node-a", "node-b", "node-c"])
        self.assertEqual(nodes[1].port, fleet.DEFAULT_PORT)
        self.assertEqual(nodes[0].roles, ["gpu", "render"])

    def test_literal_token_rejected(self):
        bad = {"nodes": [{"name": "x", "host": "h", "token_env": "T",
                          "token": "should-not-be-here"}]}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(fleet.FleetError):
                fleet.load_config(write_config(tmp, bad))

    def test_duplicate_names_rejected(self):
        entry = {"name": "x", "host": "h", "token_env": "T"}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(fleet.FleetError):
                fleet.load_config(write_config(tmp, {"nodes": [entry, entry]}))

    def test_missing_fields_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(fleet.FleetError):
                fleet.load_config(write_config(
                    tmp, {"nodes": [{"name": "x", "host": "h"}]}))
            with self.assertRaises(fleet.FleetError):
                fleet.load_config(write_config(tmp, {"nodes": []}))

    def test_token_comes_from_env_only(self):
        node = fleet.Node("node-a", "host", token_env="TOK_A")
        with mock.patch.dict(os.environ, {"TOK_A": "from-env"}, clear=True):
            self.assertEqual(node.token(), "from-env")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(fleet.FleetError):
                node.token()

    def test_example_config_is_valid(self):
        nodes = fleet.load_config(ROOT / "fleet" / "nodes.example.json")
        self.assertEqual(len(nodes), 3)
        self.assertTrue(all(n.token_env for n in nodes))


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.locks = fleet.LockManager(Path(self.tmp.name) / "locks")

    def tearDown(self):
        self.tmp.cleanup()

    def test_acquire_read_release(self):
        record = self.locks.acquire("node-a", "alice")
        self.assertEqual(record["holder"], "alice")
        self.assertTrue(record["timestamp"])
        self.assertEqual(self.locks.read("node-a")["holder"], "alice")
        self.assertTrue(self.locks.release("node-a", "alice"))
        self.assertIsNone(self.locks.read("node-a"))
        self.assertFalse(self.locks.release("node-a", "alice"))

    def test_other_holder_blocked_everywhere(self):
        self.locks.acquire("node-a", "alice")
        with self.assertRaises(fleet.FleetError):
            self.locks.acquire("node-a", "bob")
        with self.assertRaises(fleet.FleetError):
            self.locks.release("node-a", "bob")
        with self.assertRaises(fleet.FleetError):
            self.locks.check_permission("node-a", "bob")
        # Same holder is fine; force overrides for a deliberate takeover.
        self.locks.check_permission("node-a", "alice")
        self.locks.check_permission("node-a", "bob", force=True)
        self.locks.acquire("node-a", "bob", force=True)
        self.assertEqual(self.locks.read("node-a")["holder"], "bob")

    def test_unlocked_node_permission_ok(self):
        self.locks.check_permission("node-b", "anyone")


class StatusAndRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.locks = fleet.LockManager(Path(self.tmp.name) / "locks")
        self.env = mock.patch.dict(
            os.environ, {"TOK_A": "a", "TOK_B": "b", "TOK_C": "c"})
        self.env.start()
        config = write_config(self.tmp.name, GOOD_CONFIG)
        self.nodes = fleet.load_config(config)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def fake_urlopen_factory(self, down_hosts=()):
        def fake_urlopen(req, timeout=None):
            if any(host in req.full_url for host in down_hosts):
                raise urllib.error.URLError("connection refused")
            if req.full_url.endswith("/ping"):
                return FakeResponse(json.dumps({"ok": True}).encode())
            if req.full_url.endswith("/info"):
                return FakeResponse(json.dumps({
                    "ok": True,
                    "screen": {"width": 1920, "height": 1080},
                    "foreground": {"title": "Some App"},
                }).encode())
            raise AssertionError(f"unexpected URL {req.full_url}")
        return fake_urlopen

    def test_status_aggregation_mixed_health(self):
        self.locks.acquire("node-c", "alice")
        with mock.patch.object(fleet.urllib.request, "urlopen",
                               self.fake_urlopen_factory(
                                   down_hosts=("node-b",))):
            rows = fleet.collect_status(self.nodes, self.locks)
        self.assertEqual([r["name"] for r in rows],
                         ["node-a", "node-b", "node-c"])  # config order
        self.assertTrue(rows[0]["up"])
        self.assertEqual(rows[0]["screen"], "1920x1080")
        self.assertEqual(rows[0]["foreground"], "Some App")
        self.assertIsNotNone(rows[0]["latency_ms"])
        self.assertFalse(rows[1]["up"])
        self.assertIn("cannot reach", rows[1]["error"])
        self.assertEqual(rows[2]["lock_holder"], "alice")
        table = fleet.format_status_table(rows)
        self.assertIn("2/3 nodes up", table)
        self.assertIn("DOWN", table)

    def test_route_prefers_healthy_unlocked(self):
        self.locks.acquire("node-a", "alice")  # first gpu node is driven
        with mock.patch.object(fleet.urllib.request, "urlopen",
                               self.fake_urlopen_factory()):
            rows = fleet.collect_status(self.nodes, self.locks)
        self.assertEqual(fleet.choose_route(self.nodes, rows, "gpu").name,
                         "node-c")
        self.assertEqual(fleet.choose_route(self.nodes, rows, "office").name,
                         "node-b")
        self.assertIsNone(fleet.choose_route(self.nodes, rows, "nope"))

    def test_route_none_when_all_matching_down(self):
        with mock.patch.object(fleet.urllib.request, "urlopen",
                               self.fake_urlopen_factory(
                                   down_hosts=("node-a", "node-c"))):
            rows = fleet.collect_status(self.nodes, self.locks)
        self.assertIsNone(fleet.choose_route(self.nodes, rows, "gpu"))


class CliTests(unittest.TestCase):
    def test_parser_commands(self):
        parser = fleet.build_parser()
        args = parser.parse_args(["status", "--json"])
        self.assertEqual(args.command, "status")
        self.assertTrue(args.json)
        args = parser.parse_args(["route", "gpu"])
        self.assertEqual((args.command, args.role), ("route", "gpu"))
        args = parser.parse_args(["exec", "node-a", "hostname", "--force"])
        self.assertTrue(args.force)

    def test_act_refused_on_others_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = write_config(tmp, GOOD_CONFIG)
            lock_dir = Path(tmp) / "locks"
            fleet.LockManager(lock_dir).acquire("node-a", "alice")
            code = fleet.main([
                "--config", str(config), "--lock-dir", str(lock_dir),
                "--holder", "bob",
                "act", "node-a", '{"type": "click", "x": 1, "y": 2}',
            ])
            self.assertEqual(code, 2)

    def test_lock_unlock_roundtrip_via_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = write_config(tmp, GOOD_CONFIG)
            lock_dir = str(Path(tmp) / "locks")
            base = ["--config", str(config), "--lock-dir", lock_dir,
                    "--holder", "alice"]
            self.assertEqual(fleet.main(base + ["lock", "node-a"]), 0)
            self.assertEqual(fleet.main(base + ["unlock", "node-a"]), 0)


if __name__ == "__main__":
    unittest.main()
