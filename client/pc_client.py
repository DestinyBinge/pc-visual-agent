#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Generic CLI client for PC Visual Agent. Standard library only.

Configuration (flags override environment):
  --host / PC_VISUAL_AGENT_HOST    agent host (default 127.0.0.1)
  --port / PC_VISUAL_AGENT_PORT    agent port (default 8765)
  --token / PC_VISUAL_AGENT_TOKEN  access token (required; never printed)

Examples:
  python pc_client.py info
  python pc_client.py screenshot --out screen.jpg --width 1280
  python pc_client.py click 640 360
  python pc_client.py type "hello"
  python pc_client.py paste "text with 中文 works via clipboard"
  python pc_client.py key ctrl s
  python pc_client.py exec "Get-Process | Select-Object -First 5"
  python pc_client.py upload ./local.txt "C:\\Temp\\remote.txt"
  python pc_client.py download "C:\\Temp\\remote.txt" ./local.txt

The token grants full control of the target machine. Keep it in an
environment variable or a local config file outside any repository.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class Client:
    def __init__(self, host: str, port: int, token: str, timeout: float = 130):
        self.base = f"http://{host}:{port}"
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict | None = None,
                 params: dict | None = None) -> bytes:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = {"X-Token": self.token}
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
            raise SystemExit(f"HTTP {exc.code} from agent: {body}") from exc
        except urllib.error.URLError as exc:
            raise SystemExit(
                f"Cannot reach agent at {self.base} ({exc.reason}). "
                "Is the agent running, and are host/port/token correct?"
            ) from exc

    def get_json(self, path: str, params: dict | None = None) -> dict:
        return json.loads(self._request("GET", path, params=params))

    def post_json(self, path: str, payload: dict) -> dict:
        return json.loads(self._request("POST", path, payload=payload))

    # -- high-level commands -------------------------------------------------
    def info(self) -> dict:
        return self.get_json("/info")

    def ping(self) -> dict:
        return self.get_json("/ping")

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

    def upload(self, local_path: str, remote_path: str) -> dict:
        with open(local_path, "rb") as f:
            data = f.read()
        return self.post_json("/write_file", {
            "path": remote_path,
            "b64": base64.b64encode(data).decode(),
        })

    def download(self, remote_path: str, local_path: str) -> int:
        data = self._request("GET", "/read_file",
                             params={"path": remote_path})
        with open(local_path, "wb") as f:
            f.write(data)
        return len(data)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PC Visual Agent client")
    parser.add_argument("--host",
                        default=os.environ.get("PC_VISUAL_AGENT_HOST",
                                               DEFAULT_HOST))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PC_VISUAL_AGENT_PORT",
                                                   DEFAULT_PORT)))
    parser.add_argument("--token",
                        default=os.environ.get("PC_VISUAL_AGENT_TOKEN", ""),
                        help="access token (or set PC_VISUAL_AGENT_TOKEN)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ping", help="check the agent is reachable")
    sub.add_parser("info", help="screen size, mouse position, foreground window")

    shot = sub.add_parser("screenshot", help="save a screenshot to a file")
    shot.add_argument("--out", default="screenshot.jpg")
    shot.add_argument("--width", type=int, default=1280,
                      help="downscale to this width (0 = original size)")
    shot.add_argument("--quality", type=int, default=70)
    shot.add_argument("--fmt", choices=["jpg", "png"], default="jpg")

    click = sub.add_parser("click", help="click at x y (original pixels)")
    click.add_argument("x", type=int)
    click.add_argument("y", type=int)
    click.add_argument("--button", default="left",
                       choices=["left", "right", "middle"])
    click.add_argument("--double", action="store_true")

    move = sub.add_parser("move", help="move mouse to x y")
    move.add_argument("x", type=int)
    move.add_argument("y", type=int)

    scroll = sub.add_parser("scroll", help="scroll (negative = down)")
    scroll.add_argument("amount", type=int, nargs="?", default=-5)

    type_cmd = sub.add_parser("type", help="type ASCII text keystroke by keystroke")
    type_cmd.add_argument("text")

    paste = sub.add_parser("paste",
                           help="paste text via clipboard (CJK-safe)")
    paste.add_argument("text")

    key = sub.add_parser("key", help="press a key or hotkey, e.g. key ctrl s")
    key.add_argument("keys", nargs="+")

    exec_cmd = sub.add_parser("exec", help="run a shell command on the agent host")
    exec_cmd.add_argument("cmd")
    exec_cmd.add_argument("--shell", choices=["powershell", "cmd"],
                          default=None)
    exec_cmd.add_argument("--timeout", type=float, default=120)

    upload = sub.add_parser("upload", help="upload a local file to the agent host")
    upload.add_argument("local_path")
    upload.add_argument("remote_path")

    download = sub.add_parser("download",
                              help="download a file from the agent host")
    download.add_argument("remote_path")
    download.add_argument("local_path")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not args.token:
        print("No token: pass --token or set PC_VISUAL_AGENT_TOKEN.",
              file=sys.stderr)
        return 2
    client = Client(args.host, args.port, args.token)

    if args.command == "ping":
        print(json.dumps(client.ping(), indent=2))
    elif args.command == "info":
        print(json.dumps(client.info(), indent=2, ensure_ascii=False))
    elif args.command == "screenshot":
        size = client.screenshot(args.out, args.width, args.quality, args.fmt)
        print(f"saved {args.out} ({size} bytes)")
    elif args.command == "click":
        action = {"type": "double_click" if args.double else "click",
                  "x": args.x, "y": args.y, "button": args.button}
        print(json.dumps(client.act(action), indent=2))
    elif args.command == "move":
        print(json.dumps(client.act({"type": "move", "x": args.x,
                                     "y": args.y}), indent=2))
    elif args.command == "scroll":
        print(json.dumps(client.act({"type": "scroll",
                                     "amount": args.amount}), indent=2))
    elif args.command == "type":
        print(json.dumps(client.act({"type": "type", "text": args.text}),
                         indent=2))
    elif args.command == "paste":
        print(json.dumps(client.act({"type": "paste", "text": args.text}),
                         indent=2))
    elif args.command == "key":
        print(json.dumps(client.act({"type": "key", "keys": args.keys}),
                         indent=2))
    elif args.command == "exec":
        result = client.exec(args.cmd, shell=args.shell,
                             timeout=args.timeout)
        if result.get("stdout"):
            print(result["stdout"], end="" if result["stdout"].endswith("\n")
                  else "\n")
        if result.get("stderr"):
            print(result["stderr"], file=sys.stderr)
        return 0 if result.get("ok") else int(result.get("code") or 1)
    elif args.command == "upload":
        print(json.dumps(client.upload(args.local_path, args.remote_path),
                         indent=2))
    elif args.command == "download":
        size = client.download(args.remote_path, args.local_path)
        print(f"saved {args.local_path} ({size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
