# PC Visual Agent

A tiny HTTP bridge that lets an AI agent — or any program you control —
**see and operate a Windows desktop**: screenshots, mouse, keyboard,
clipboard paste, shell commands, and file transfer, all behind a single
token and meant to run on a private network only.

中文说明见 [README.zh-CN.md](README.zh-CN.md)。

## ⚠️ Security first — read this before installing

**This is remote control by design. The token is equivalent to full
administrative access to the machine**: anyone holding it can run
arbitrary commands, read and write files, and see the screen.

- Run it **only** on localhost or a private overlay network such as
  [Tailscale](https://tailscale.com/). **Never** port-forward it, never
  expose it to the public internet, never put it behind a public tunnel.
- The default bind is `127.0.0.1`. `--bind tailscale` binds only to your
  Tailscale address. `--bind 0.0.0.0` exists for completeness and prints
  a loud warning — you almost certainly don't want it.
- A random token is generated on first run and stored in a local config
  file in your user profile. Treat it like a password: don't share it,
  don't commit it, rotate it by deleting the config file (or setting
  `PC_VISUAL_AGENT_TOKEN`) if it may have leaked.
- Only run this on machines you own, in a session you can physically
  interrupt. The pyautogui failsafe (mouse slammed to the top-left
  corner) and closing the agent window both stop it immediately.

See [SECURITY.md](SECURITY.md) for the full model and reporting policy.

## Why visual control?

Command-only bridges (SSH, remote shells, "run this script" APIs) are
great until the task lives in a GUI: a desktop app with no API, a web
page that only works in a real logged-in browser, a dialog that needs a
human-shaped click. An agent that can take a screenshot, ground a click
in real pixels, paste text, and verify the result on screen can finish
those tasks end-to-end — and, just as importantly, can *check its own
work* instead of assuming a command succeeded.

PC Visual Agent is the minimal version of that idea: one Python file on
the Windows host, one stdlib-only client anywhere else, plain HTTP+JSON
so any agent framework can call it.

## Architecture

```
┌─────────────────────────────┐        private network        ┌──────────────────────────────┐
│  Controller (anywhere)      │        (Tailscale / LAN /     │  Windows PC (your machine)   │
│                             │         localhost tunnel)     │                              │
│  AI agent / script / human  │ ──── HTTP + X-Token ────────► │  pc_visual_agent.py          │
│  client/pc_client.py        │ ◄─── JSON / JPEG / files ──── │   ├─ screenshot (resize/crop)│
│  fleet/fleet_client.py      │                               │   ├─ mouse / keyboard        │
│  (stdlib only)              │        …or a whole fleet…     │   ├─ clipboard paste (CJK)   │
└─────────────────────────────┘                               │   ├─ PowerShell / cmd exec   │
          │                                                   │   └─ file read / write       │
          ├──────────────► node-b (role: office)              └──────────────────────────────┘
          └──────────────► node-c (role: dedicated)
```

Endpoints (all require header `X-Token: <token>`):

| Method | Path | Purpose |
|---|---|---|
| GET | `/ping` | liveness + version |
| GET | `/info` | screen size, mouse position, foreground window title |
| GET | `/screenshot?w=1280&q=70&fmt=jpg` | screenshot, optional crop `cx,cy,cw,ch` in original pixels |
| GET | `/file_info?path=...` | file size + MD5 |
| GET | `/read_file?path=...` | download a file |
| POST | `/act` | one action: `move` `click` `double_click` `scroll` `key` `type` `paste` `clipboard_set` `drag` `mousedown` `mouseup` `wait` `info` `foreground` |
| POST | `/batch` | `{"actions": [...]}` run in sequence |
| POST | `/do` | batch + optional screenshot in the same round trip (`"shot": {"w":1280,"q":70}`) |
| POST | `/exec` | `{"cmd": "...", "shell": "powershell"\|"cmd", "timeout": 120, "detached": false}` |
| POST | `/write_file` | `{"path": "...", "b64": "...", "append": false}` |

## Quickstart (Windows host)

Requirements: Python 3.10+, and the two host dependencies.

```powershell
git clone <this-repo>
cd pc-visual-agent
pip install -r requirements.txt

# Localhost only (controller on the same machine / via tunnel):
python agent\pc_visual_agent.py

# Or bind to your Tailscale address (recommended for remote controllers):
python agent\pc_visual_agent.py --bind tailscale
```

On first run the agent generates a token, saves it to
`%USERPROFILE%\.pc-visual-agent\config.json`, and prints it once to the
local console. Copy it into your controller's configuration.

To supply your own token instead, set the environment variable before
starting:

```powershell
$env:PC_VISUAL_AGENT_TOKEN = "<your-long-random-token>"
python agent\pc_visual_agent.py --bind tailscale
```

## Quickstart (controller)

The client is standard-library only and runs anywhere Python does:

```bash
export PC_VISUAL_AGENT_HOST=<tailscale-address-of-the-pc>
export PC_VISUAL_AGENT_TOKEN=<token-from-first-run>

python client/pc_client.py info
python client/pc_client.py screenshot --out screen.jpg --width 1280
python client/pc_client.py click 640 360
python client/pc_client.py paste "clipboard paste handles 中文 and emoji-free text alike"
python client/pc_client.py key ctrl s
python client/pc_client.py exec "Get-Process | Select-Object -First 5"
python client/pc_client.py upload ./notes.txt "C:\Temp\notes.txt"
python client/pc_client.py download "C:\Temp\notes.txt" ./notes.txt
```

Coordinates are always in **original screen pixels**, regardless of how
much you downscaled the screenshot you looked at — scale back up before
clicking (see discipline notes below).

## Operating discipline (learned the hard way)

These rules come from running this kind of bridge daily. They matter
more than the code:

1. **Verify the foreground window before any paste / Enter / send.**
   Check `/info`'s foreground title (or take a screenshot) immediately
   before the action, and re-check after any focus change or pause. A
   paste that lands in the wrong window is the classic accident.
2. **Screenshot-verify after actions.** Don't assume a click worked.
   `/do` returns a screenshot with the action results precisely so the
   controller can confirm the new state before continuing.
3. **Mind coordinate scaling.** If you view a 1280-wide screenshot of a
   3840-wide screen, multiply coordinates by 3 before clicking. Display
   scaling (125%/150%/200%) and multi-monitor offsets are the other
   usual suspects when clicks land "near but not on" a target. When
   precision matters, crop the region at original resolution
   (`cx,cy,cw,ch`) and ground the click there.
4. **Paste, don't type, for non-ASCII text.** Keystroke typing mangles
   CJK/IME input; clipboard paste (`paste` action) is reliable. Type
   only short ASCII.
5. **Some SPA buttons ignore synthetic clicks.** If a web app's main
   button does nothing after a grounded click, fall back to Windows UI
   Automation (enumerate the accessibility tree by name/control type and
   invoke the element) before declaring the UI unclickable.
6. **One driver at a time.** Two controllers sharing one desktop will
   eventually paste into each other's windows. Serialize access, or
   give each controller its own machine/session.
7. **Keep the kill switch reachable.** Know how you'll stop the agent
   (close its window, Ctrl+C, mouse-to-corner failsafe) before you
   start a long unattended run.

## Fleet: one agent, many PCs

One controller rarely stops at one machine. A GPU desktop for heavy
work, a light laptop for office/browser tasks, a dedicated box that
must not be disturbed — `fleet/fleet_client.py` manages them as a
fleet: a JSON node registry (tokens referenced by env-var name, never
stored), parallel health checks, role-based routing, and cooperative
one-driver locks so two controllers never drive the same desktop at
once.

```bash
cp fleet/nodes.example.json nodes.json   # edit names/hosts/roles
export PC_AGENT_TOKEN_NODE_A=<token from node-a>
# …one env var per node…

python fleet/fleet_client.py --config nodes.json status
python fleet/fleet_client.py --config nodes.json route gpu
python fleet/fleet_client.py --config nodes.json lock node-a
python fleet/fleet_client.py --config nodes.json screenshot node-a
python fleet/fleet_client.py --config nodes.json unlock node-a
```

The code is the small part. The operating disciplines — one driver
per desktop, foreground lock before paste/Enter, clipboard staggering,
watchdog self-recovery, backup channels, laptop screen-off pitfalls,
per-node coordinate scaling — are written up in
[docs/fleet-orchestration.md](docs/fleet-orchestration.md)
([中文](docs/fleet-orchestration.zh-CN.md)), including a failure-mode
table.

## Development / tests

The agent module imports without pyautogui/Pillow (lazy backend), so the
config, auth, bind-resolution, and HTTP layers are testable anywhere:

```bash
python -m unittest discover -s tests -v
```

## Roadmap

- [ ] Optional TLS / mTLS for non-Tailscale private networks
- [ ] Per-action audit log (who did what, when) on the host
- [ ] Read-only token scope (screenshot/info only) vs full-control token
- [ ] UI Automation helper endpoints (find/invoke element by name)
- [ ] Multi-monitor aware screenshot/click mapping
- [ ] Signed release builds / one-file executable for the host

## Contributing

Issues and PRs welcome. Please keep the security posture intact in any
change: localhost/private-network defaults, no token logging, no new
unauthenticated endpoints. If you find a security issue, see
[SECURITY.md](SECURITY.md) instead of opening a public issue.

## License

[MIT](LICENSE)
