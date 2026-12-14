# Security Policy

## Threat model — please read

PC Visual Agent is a **remote-control bridge by design**. Its token is
not a limited API key; it is equivalent to full administrative access to
the host machine:

- arbitrary shell command execution (`/exec`),
- arbitrary file read/write (`/read_file`, `/write_file`),
- full screen visibility (`/screenshot`),
- mouse/keyboard/clipboard control (`/act`, `/batch`, `/do`).

There is no sandbox and no per-action authorization. The security model
is therefore entirely about **who can reach the port and who holds the
token**:

1. **Network reachability is the first wall.** Run the agent only on
   localhost (default) or a private overlay network such as Tailscale
   (`--bind tailscale`). Never expose it to the public internet, never
   port-forward it, and never put it behind a public tunnel or reverse
   proxy. Plain HTTP is used because the private overlay already
   encrypts traffic; on an untrusted LAN, the token and screen contents
   would be visible to other devices.
2. **The token is the second wall.** It is randomly generated on first
   run, stored only in a local config file in the user's profile, shown
   once on the local console, compared in constant time, and never
   written to logs. Treat it like a password. If it may have leaked,
   rotate it immediately (delete the config file or change
   `PC_VISUAL_AGENT_TOKEN` and restart) — and assume the machine may
   already be compromised.
3. **Physical/session control is the kill switch.** Closing the agent
   window, pressing Ctrl+C, or slamming the mouse into the top-left
   corner (pyautogui failsafe) stops control immediately. Only run the
   agent in a session you own and can interrupt.

## What this project will not do

- No unauthenticated endpoints, ever.
- No token logging, no telemetry, no phone-home.
- No default binding beyond localhost.

Changes that weaken any of these will not be merged.

## Reporting a vulnerability

Please do **not** open a public issue for security problems. Use
GitHub's private vulnerability reporting for this repository
(Security tab → "Report a vulnerability") if enabled, or contact the
maintainer through the address on their GitHub profile. Include steps
to reproduce and the version/commit you tested. We aim to acknowledge
reports within a few days.

Note that "anyone with the token can control the machine" is the
documented design, not a vulnerability. Reports about token leakage
paths, authentication bypass, or unsafe defaults are very welcome.
