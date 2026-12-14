#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fleet client: one controller, many PCs running PC Visual Agent.

Standard library only. Speaks the same HTTP protocol as
client/pc_client.py, but addresses nodes by name from a JSON registry
instead of a single host/port/token triple.

Node registry (see nodes.example.json):

    {
      "nodes": [
        {"name": "node-a", "host": "node-a.example.ts.net", "port": 8765,
         "token_env": "PC_AGENT_TOKEN_NODE_A", "roles": ["gpu"]},
        {"name": "node-b", "host": "node-b.example.ts.net", "port": 8765,
         "token_env": "PC_AGENT_TOKEN_NODE_B", "roles": ["office"]}
      ]
    }

Tokens are referenced by environment-variable NAME only. A config file
that contains a literal token is rejected on load — the registry is
meant to be safe to keep in a dotfiles repo, the tokens are not.

One-driver discipline: `lock <node>` claims a desktop for one holder
(local lockfile with holder + timestamp). `act` and `exec` refuse to
run on a node locked by someone else unless --force is given. This is
a cooperative convention between controllers that share the lock
directory, not a security boundary — the token is the security
boundary. See docs/fleet-orchestration.md for the full discipline.

Examples:
  python fleet_client.py --config nodes.json status
  python fleet_client.py --config nodes.json route gpu
  python fleet_client.py --config nodes.json lock node-a
  python fleet_client.py --config nodes.json screenshot node-a --out a.jpg
  python fleet_client.py --config nodes.json exec node-a "Get-Process"
  python fleet_client.py --config nodes.json act node-a '{"type":"click","x":640,"y":360}'
  python fleet_client.py --config nodes.json unlock node-a
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PORT = 8765
DEFAULT_LOCK_DIR = Path.home() / ".pc-visual-agent" / "fleet-locks"


class FleetError(Exception):
    """Configuration, lock, or node-access problem (message is user-safe)."""


@dataclass
class Node:
    name: str
    host: str
    port: int = DEFAULT_PORT
    token_env: str = ""
    roles: list = field(default_factory=list)

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"

    def token(self) -> str:
        value = os.environ.get(self.token_env, "") if self.token_env else ""
        if not value:
            raise FleetError(
                f"node {self.name!r}: environment variable "
                f"{self.token_env or '<unset token_env>'} is not set"
            )
        return value


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_config(path: str | Path) -> list[Node]:
    """Load and validate the node registry. Rejects literal tokens."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FleetError(f"config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise FleetError(f"config file is not valid JSON: {path} ({exc})") from exc

    entries = raw.get("nodes") if isinstance(raw, dict) else None
    if not isinstance(entries, list) or not entries:
        raise FleetError("config must contain a non-empty 'nodes' list")

    nodes: list[Node] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise FleetError(f"node entry must be an object: {entry!r}")
        if "token" in entry:
            raise FleetError(
                "config must not contain literal tokens; use 'token_env' "
                "to name an environment variable instead"
            )
        name = str(entry.get("name", "")).strip()
        host = str(entry.get("host", "")).strip()
        token_env = str(entry.get("token_env", "")).strip()
        if not name or not host or not token_env:
            raise FleetError(
                "each node needs non-empty 'name', 'host', and 'token_env'"
            )
        if name in seen:
            raise FleetError(f"duplicate node name: {name!r}")
        seen.add(name)
        roles = entry.get("roles", [])
        if not isinstance(roles, list) or not all(
            isinstance(r, str) for r in roles
        ):
            raise FleetError(f"node {name!r}: 'roles' must be a list of strings")
        nodes.append(
            Node(
                name=name,
                host=host,
                port=int(entry.get("port", DEFAULT_PORT)),
                token_env=token_env,
                roles=list(roles),
            )
        )
    return nodes


def get_node(nodes: list[Node], name: str) -> Node:
    for node in nodes:
        if node.name == name:
            return node
    known = ", ".join(n.name for n in nodes)
    raise FleetError(f"unknown node {name!r} (known: {known})")


# --------------------------------------------------------------------------
# HTTP (same protocol as client/pc_client.py)
# --------------------------------------------------------------------------

class NodeClient:
    def __init__(self, node: Node, timeout: float = 130):
        self.node = node
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict | None = None,
                 params: dict | None = None) -> bytes:
        url = self.node.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = {"X-Token": self.node.token()}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise FleetError(
                f"node {self.node.name!r}: HTTP {exc.code} from agent: {body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise FleetError(
                f"node {self.node.name!r}: cannot reach agent at "
                f"{self.node.base} ({exc.reason})"
            ) from exc

    def get_json(self, path: str, params: dict | None = None) -> dict:
        return json.loads(self._request("GET", path, params=params))

    def post_json(self, path: str, payload: dict) -> dict:
        return json.loads(self._request("POST", path, payload=payload))

    def ping(self) -> dict:
        return self.get_json("/ping")

    def info(self) -> dict:
        return self.get_json("/info")

    def screenshot(self, out_path: str, width: int = 1280,
                   quality: int = 70, fmt: str = "jpg") -> int:
        data = self._request("GET", "/screenshot",
                             params={"w": width, "q": quality, "fmt": fmt})
        with open(out_path, "wb") as f:
            f.write(data)
        return len(data)

    def act(self, action: dict) -> dict:
        return self.post_json("/act", action)

    def exec(self, cmd: str, shell: str | None = None,
             timeout: float = 120) -> dict:
        payload = {"cmd": cmd, "timeout": timeout}
        if shell:
            payload["shell"] = shell
        return self.post_json("/exec", payload)


# --------------------------------------------------------------------------
# One-driver locks (cooperative, local lockfiles)
# --------------------------------------------------------------------------

class LockManager:
    def __init__(self, lock_dir: str | Path):
        self.lock_dir = Path(lock_dir)

    def _path(self, node_name: str) -> Path:
        # Node names come from the operator's own config; still, keep the
        # filename flat and predictable.
        safe = "".join(c if c.isalnum() or c in "-_." else "_"
                       for c in node_name)
        return self.lock_dir / f"{safe}.lock"

    def read(self, node_name: str) -> dict | None:
        path = self._path(node_name)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"holder": "<unreadable lockfile>", "timestamp": ""}
        return data if isinstance(data, dict) else None

    def acquire(self, node_name: str, holder: str,
                force: bool = False) -> dict:
        existing = self.read(node_name)
        if existing and existing.get("holder") not in (None, holder) \
                and not force:
            raise FleetError(
                f"node {node_name!r} is locked by "
                f"{existing.get('holder')!r} since "
                f"{existing.get('timestamp', '?')} "
                "(use --force only if you know that driver is done)"
            )
        record = {
            "holder": holder,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pid": os.getpid(),
        }
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        self._path(node_name).write_text(
            json.dumps(record, indent=2), encoding="utf-8")
        return record

    def release(self, node_name: str, holder: str,
                force: bool = False) -> bool:
        existing = self.read(node_name)
        if existing is None:
            return False
        if existing.get("holder") not in (None, holder) and not force:
            raise FleetError(
                f"node {node_name!r} is locked by "
                f"{existing.get('holder')!r}, not {holder!r} "
                "(use --force only if you know that driver is done)"
            )
        self._path(node_name).unlink(missing_ok=True)
        return True

    def check_permission(self, node_name: str, holder: str,
                         force: bool = False) -> None:
        """Refuse act/exec on a desktop another driver has claimed."""
        existing = self.read(node_name)
        if existing and existing.get("holder") not in (None, holder) \
                and not force:
            raise FleetError(
                f"refusing to drive node {node_name!r}: locked by "
                f"{existing.get('holder')!r} since "
                f"{existing.get('timestamp', '?')} "
                "(one driver per desktop; --force overrides)"
            )


# --------------------------------------------------------------------------
# Status + routing
# --------------------------------------------------------------------------

def check_node(node: Node, locks: LockManager,
               timeout: float = 5) -> dict:
    """Health-check one node. Never raises; failure is data."""
    started = time.monotonic()
    result = {
        "name": node.name,
        "roles": list(node.roles),
        "up": False,
        "latency_ms": None,
        "foreground": "",
        "screen": "",
        "lock_holder": (locks.read(node.name) or {}).get("holder", ""),
        "error": "",
    }
    try:
        client = NodeClient(node, timeout=timeout)
        client.ping()
        info = client.info()
        result["latency_ms"] = round((time.monotonic() - started) * 1000)
        result["up"] = True
        foreground = info.get("foreground") or {}
        result["foreground"] = str(foreground.get("title", ""))
        screen = info.get("screen") or {}
        if screen.get("width") and screen.get("height"):
            result["screen"] = f"{screen['width']}x{screen['height']}"
    except Exception as exc:  # health check: report, don't crash the table
        result["error"] = str(exc)
    return result


def collect_status(nodes: list[Node], locks: LockManager,
                   timeout: float = 5) -> list[dict]:
    """Parallel health check, results in config order."""
    with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as pool:
        return list(pool.map(lambda n: check_node(n, locks, timeout), nodes))


def format_status_table(rows: list[dict]) -> str:
    header = ("NODE", "STATE", "MS", "ROLES", "SCREEN", "LOCK", "FOREGROUND")
    body = []
    for row in rows:
        body.append((
            row["name"],
            "up" if row["up"] else "DOWN",
            str(row["latency_ms"]) if row["latency_ms"] is not None else "-",
            ",".join(row["roles"]) or "-",
            row["screen"] or "-",
            row["lock_holder"] or "-",
            (row["foreground"] or row["error"] or "-")[:60],
        ))
    widths = [max(len(str(cell)) for cell in column)
              for column in zip(header, *body)] if body else \
        [len(h) for h in header]

    def render(cells) -> str:
        return "  ".join(str(c).ljust(w) for c, w in zip(cells, widths)).rstrip()

    lines = [render(header), render(tuple("-" * w for w in widths))]
    lines.extend(render(row) for row in body)
    up = sum(1 for row in rows if row["up"])
    lines.append(f"{up}/{len(rows)} nodes up")
    return "\n".join(lines)


def choose_route(nodes: list[Node], rows: list[dict],
                 role: str) -> Node | None:
    """First healthy node with the role; prefer one nobody is driving."""
    by_name = {node.name: node for node in nodes}
    candidates = [row for row in rows
                  if row["up"] and role in row["roles"]]
    if not candidates:
        return None
    unlocked = [row for row in candidates if not row["lock_holder"]]
    chosen = (unlocked or candidates)[0]
    return by_name[chosen["name"]]


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fleet client: one controller, many PC Visual Agent nodes")
    parser.add_argument(
        "--config",
        default=os.environ.get("FLEET_CONFIG", "nodes.json"),
        help="node registry JSON (or set FLEET_CONFIG)")
    parser.add_argument(
        "--lock-dir",
        default=os.environ.get("FLEET_LOCK_DIR", str(DEFAULT_LOCK_DIR)),
        help="directory for one-driver lockfiles")
    parser.add_argument(
        "--holder",
        default=os.environ.get("FLEET_HOLDER") or getpass.getuser(),
        help="identity recorded in lockfiles (or set FLEET_HOLDER)")
    parser.add_argument("--timeout", type=float, default=5,
                        help="per-node health-check timeout, seconds")
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="parallel health check of all nodes")
    status.add_argument("--json", action="store_true",
                        help="machine-readable output")

    route = sub.add_parser("route",
                           help="print a healthy node with the given role")
    route.add_argument("role")

    for verb, help_text in (("lock", "claim a desktop (one-driver lock)"),
                            ("unlock", "release a desktop lock")):
        cmd = sub.add_parser(verb, help=help_text)
        cmd.add_argument("node")
        cmd.add_argument("--force", action="store_true",
                         help="override another holder's lock")

    shot = sub.add_parser("screenshot", help="save a node's screenshot")
    shot.add_argument("node")
    shot.add_argument("--out", default=None,
                      help="output file (default <node>.jpg)")
    shot.add_argument("--width", type=int, default=1280)
    shot.add_argument("--quality", type=int, default=70)
    shot.add_argument("--fmt", choices=["jpg", "png"], default="jpg")

    act = sub.add_parser("act", help="send one action JSON to a node")
    act.add_argument("node")
    act.add_argument("action_json",
                     help='e.g. \'{"type":"click","x":640,"y":360}\'')
    act.add_argument("--force", action="store_true",
                     help="drive even if another holder locked the node")

    exec_cmd = sub.add_parser("exec", help="run a shell command on a node")
    exec_cmd.add_argument("node")
    exec_cmd.add_argument("cmd")
    exec_cmd.add_argument("--shell", choices=["powershell", "cmd"],
                          default=None)
    exec_cmd.add_argument("--exec-timeout", type=float, default=120)
    exec_cmd.add_argument("--force", action="store_true",
                          help="run even if another holder locked the node")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        nodes = load_config(args.config)
        locks = LockManager(args.lock_dir)

        if args.command == "status":
            rows = collect_status(nodes, locks, timeout=args.timeout)
            if args.json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            else:
                print(format_status_table(rows))
            return 0 if all(row["up"] for row in rows) else 1

        if args.command == "route":
            rows = collect_status(nodes, locks, timeout=args.timeout)
            node = choose_route(nodes, rows, args.role)
            if node is None:
                print(f"no healthy node with role {args.role!r}",
                      file=sys.stderr)
                return 1
            print(node.name)
            return 0

        node = get_node(nodes, args.node)

        if args.command == "lock":
            record = locks.acquire(node.name, args.holder, force=args.force)
            print(f"locked {node.name} for {record['holder']} "
                  f"at {record['timestamp']}")
            return 0
        if args.command == "unlock":
            released = locks.release(node.name, args.holder, force=args.force)
            print(f"unlocked {node.name}" if released
                  else f"{node.name} was not locked")
            return 0

        client = NodeClient(node)
        if args.command == "screenshot":
            out = args.out or f"{node.name}.jpg"
            size = client.screenshot(out, args.width, args.quality, args.fmt)
            print(f"saved {out} ({size} bytes)")
            return 0
        if args.command == "act":
            locks.check_permission(node.name, args.holder, force=args.force)
            try:
                action = json.loads(args.action_json)
            except json.JSONDecodeError as exc:
                raise FleetError(f"action is not valid JSON: {exc}") from exc
            print(json.dumps(client.act(action), indent=2,
                             ensure_ascii=False))
            return 0
        if args.command == "exec":
            locks.check_permission(node.name, args.holder, force=args.force)
            result = client.exec(args.cmd, shell=args.shell,
                                 timeout=args.exec_timeout)
            if result.get("stdout"):
                print(result["stdout"],
                      end="" if result["stdout"].endswith("\n") else "\n")
            if result.get("stderr"):
                print(result["stderr"], file=sys.stderr)
            return 0 if result.get("ok") else int(result.get("code") or 1)
    except FleetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
