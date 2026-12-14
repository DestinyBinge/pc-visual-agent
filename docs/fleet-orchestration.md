# Fleet orchestration: one agent, many PCs

中文版见 [fleet-orchestration.zh-CN.md](fleet-orchestration.zh-CN.md)。

The single-PC bridge ([README](../README.md)) answers "how does an AI
agent operate *a* Windows desktop?" This layer answers the next
question: **how does one controller operate *several* desktops at once
without them stepping on each other?**

`fleet/fleet_client.py` is a stdlib-only multi-node client: a JSON node
registry, parallel health checks, role-based routing, and cooperative
one-driver locks. The disciplines below are the part that actually
matters — they come from running multiple machines under one controller
daily, and most of them exist because something went wrong first.

## Why more than one PC?

- **Role allocation by hardware.** A desktop with a strong GPU is the
  production stage (rendering, generation, heavy builds). A light
  laptop is for office work, browsing, downloads, and long-running
  light tasks. Sending heavy work to the light machine — or tying up
  the GPU machine with a browser task — wastes both.
- **Isolation.** Separate machines mean separate logged-in accounts,
  separate browser profiles, separate blast radius. A task that needs
  account X never runs on the machine logged into account Y, and a
  wedged desktop doesn't take the other lines down with it.
- **Parallelism with a human-shaped bottleneck removed.** Unattended
  work (a render queue, a download, a long export) can run on one node
  while the controller drives a GUI task on another. The scarce
  resource stops being "the desktop" and becomes "the driver's
  attention" — which is what the lock discipline below manages.
- **A dedicated node stays dedicated.** If one machine belongs to a
  long-running project (or another agent), mark it `dedicated` and
  treat it as read-mostly: health-check it, screenshot it, but don't
  drive it without coordinating first.

## Architecture

```
                        ┌────────────────────────────────────────────┐
                        │  Controller (one AI agent / script / human)│
                        │                                            │
                        │  fleet/fleet_client.py                     │
                        │   ├─ nodes.json      (registry, no tokens) │
                        │   ├─ status          (parallel health)     │
                        │   ├─ route <role>    (pick a healthy node) │
                        │   └─ lock / unlock   (one driver per node) │
                        └──────┬──────────────┬──────────────┬───────┘
                    private network (Tailscale / LAN) — never public
                        ┌──────▼─────┐ ┌──────▼─────┐ ┌──────▼─────┐
                        │  node-a    │ │  node-b    │ │  node-c    │
                        │  role: gpu │ │ role:office│ │ dedicated  │
                        │  agent     │ │  agent     │ │  agent     │
                        │  (token A) │ │  (token B) │ │  (token C) │
                        └────────────┘ └────────────┘ └────────────┘
```

Each node runs the same `agent/pc_visual_agent.py` with its **own**
token. The registry (`fleet/nodes.example.json` shows the shape)
stores only the *name of the environment variable* holding each token
(`token_env`), never the token itself — the loader rejects a config
containing a literal token. A leaked registry reveals your topology
names, not control of your machines; a leaked token still controls
exactly one machine, and can be rotated independently.

Quickstart:

```bash
cp fleet/nodes.example.json nodes.json   # edit names/hosts/roles
export PC_AGENT_TOKEN_NODE_A=<token printed on node-a first run>
export PC_AGENT_TOKEN_NODE_B=<token printed on node-b first run>
export PC_AGENT_TOKEN_NODE_C=<token printed on node-c first run>

python fleet/fleet_client.py --config nodes.json status
python fleet/fleet_client.py --config nodes.json route gpu
python fleet/fleet_client.py --config nodes.json lock node-a
python fleet/fleet_client.py --config nodes.json screenshot node-a
python fleet/fleet_client.py --config nodes.json exec node-a "hostname"
python fleet/fleet_client.py --config nodes.json unlock node-a
```

`status` health-checks all nodes in parallel (ping + info) and prints
state, latency, roles, screen size, lock holder, and the foreground
window title per node. `route <role>` prints the first healthy node
with that role, preferring one nobody is currently driving.

## Operating disciplines

### 1. One driver per desktop

Two controllers sharing one desktop *will* eventually paste into each
other's windows, press Enter in each other's dialogs, or fight over
the mouse. The rule: **a desktop has at most one driver at a time,
and claiming it is explicit.**

`fleet_client.py lock <node>` writes a local lockfile (holder +
timestamp); `status` shows who holds each node; `act`/`exec` refuse to
run on a node locked by someone else unless `--force`. The lock is
cooperative — it only works between controllers sharing the lock
directory, and it is not a security boundary — but it turns an
invisible race into a visible, deliberate override.

Corollary: unattended work and interactive driving *can* share a
machine (a render queue polling in the background while you drive a
browser), but only under the same rules as two drivers: foreground
verification before every input action, and the interactive line
yields the desktop the moment the unattended line needs it.

### 2. Foreground lock before paste / Enter / send

Before any paste, keystroke, Enter, or send action, **verify the
foreground window is the intended target** — check the foreground
title from `/info` (shown in `status`) or take a screenshot,
immediately before the action. Re-verify after any focus change,
window switch, or pause. In a fleet this matters more, not less: the
controller's mental model of "which window is in front" goes stale on
every node it isn't currently looking at.

### 3. Clipboard staggering

The clipboard is a single shared slot per desktop. If two lines use
clipboard-based transfer or paste on the same node at the same moment,
one of them pastes the other's content. Stagger clipboard work:
whoever is transferring files or pasting owns the clipboard until
done, and the other line waits. (Across *different* nodes there is no
conflict — each desktop has its own clipboard. That's another argument
for splitting lines across machines.)

### 4. Health checks and self-recovery

A node you can't reach is a node that isn't working. Build the
recovery chain before you need it:

- **Autostart the agent** so a reboot returns the node to service
  without a human visit (logon task / startup entry).
- **Watchdog relaunch**: a scheduled task every few minutes that
  checks whether the agent process is alive and restarts it if not.
  Generic template (adjust paths; run as the desktop user):

  ```powershell
  # watchdog.ps1 — relaunch the agent if its process is gone
  $agent = "C:\path\to\pc_visual_agent.py"
  $python = "C:\path\to\python.exe"
  $running = Get-CimInstance Win32_Process |
      Where-Object { $_.CommandLine -like "*pc_visual_agent.py*" }
  if (-not $running) {
      Start-Process $python -ArgumentList "`"$agent`" --bind tailscale" `
          -WindowStyle Minimized
  }
  ```

  Register it with Task Scheduler (trigger: every 5 minutes; run only
  when the user is logged on — the agent needs the interactive
  desktop session to see and drive the screen).
- **Auto-logon** (optional, home machines only): if a node must
  recover from a power cut unattended, automatic logon + autostart +
  watchdog closes the loop. Weigh it against physical security; never
  on a machine that leaves your control.
- **Health-check from the controller**: `status` before dispatching
  work, not after it fails. A node that answers `/ping` but whose
  screenshot times out is telling you something specific (see
  failure table).

### 5. Backup channel concept

If the primary path to a node dies (overlay network hiccup, agent
wedged, route change), a second, independent way in turns a site
visit into a remote fix. The pattern, without specifics: a private,
authenticated relay or share that reaches the node's agent port
through a *different* path than the primary network, kept off or
minimal until needed, with its own credentials, and tested
periodically (an untested backup channel is a rumor). Keep the number
of doors small: every additional path in is attack surface, so a node
that doesn't need a backup channel shouldn't have one.

### 6. Screen-off pitfalls on laptops

"Turn the display off to save power" interacts badly with desktop
automation, and the failure mode is machine-specific: on some
laptops, a software display-off command wedges screenshot/control
entirely until a human wakes the screen; on others, a hardware
backlight-off key is harmless because the framebuffer keeps rendering.
Don't generalize from one machine to another — test each node:
issue the display-off, then try `status` + `screenshot`. For nodes
that wedge, set display/sleep to *never* while they are in service
and dim the backlight instead of switching the panel off. A locked
screen is the same class of problem: the agent sees the lock screen,
not the desktop.

### 7. Coordinate scaling is per-node

Every node has its own resolution, display scaling (100%/125%/150%),
and monitor layout. Coordinates are original screen pixels *of that
node*. A click grounded on node-a's 1280-wide screenshot does not
transfer to node-b. Keep per-node notes (resolution, scaling factor,
screenshot-to-real multiplier) in your registry comments or runbook,
re-derive them from `/info` after any display change, and when
precision matters, crop at original resolution and ground there.

## Failure modes

| Symptom | Likely cause | Recovery |
|---|---|---|
| Node DOWN in `status`, others fine | Agent crashed, machine asleep/off, overlay network down on that node | Watchdog should relaunch the agent; if the machine itself is unreachable, check power/sleep settings; use the backup channel if you built one |
| `/ping` answers, screenshot times out | Display off / locked screen / wedged capture path (common on laptops after display-off) | Wake the screen (human or wake-on-LAN + auto-logon), disable display-off on that node, re-test |
| Paste landed in the wrong window | Foreground changed between check and paste; second driver on the same desktop | Stop, screenshot to see actual state, undo if possible; enforce one-driver lock + foreground re-verification |
| Pasted content is another line's text | Clipboard collision: two lines pasting/transferring on one node simultaneously | Re-copy and re-paste; stagger clipboard work; split lines across nodes |
| Clicks land near but not on targets | Wrong scaling factor for that node; display settings changed | Re-read `/info` screen size, recompute multiplier, crop-and-ground at original resolution |
| `act`/`exec` refused: node locked | Another holder claimed the desktop (or a stale lock from a crashed driver) | Check `status` for holder + timestamp; coordinate with the holder; `--force` only when you know that driver is done, then re-lock under your name |
| Agent answers but actions do nothing | Session locked, UAC prompt on secure desktop, or the target app ignores synthetic input | Screenshot to see what's actually on screen; unlock session; for SPA buttons, fall back to UI Automation |
| Whole fleet unreachable | Controller-side network/overlay problem, not the nodes | Check the controller's own overlay connection first before touching any node |

## Security notes (fleet edition)

- One token per node, rotated independently; the registry holds only
  env-var names. Never commit a filled-in `nodes.json` with real
  hostnames if you consider your topology sensitive — and never with
  tokens, which the loader rejects anyway.
- Locks are coordination, not authorization. Anyone with a node's
  token can drive it regardless of lockfiles.
- More nodes = more doors. Every node follows the same rules as the
  single-PC setup: private network only, no port forwarding, no
  public tunnels. See [SECURITY.md](../SECURITY.md).
