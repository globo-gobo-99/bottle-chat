# Bottle-Chat

Fast terminal chat client (Textual TUI + line-mode CLI) and loopback WebSocket/HTTP bridge for live **Pi Roam** sessions — zero-drift real-time sync with the browser UI and automatic **Bottle-Buddy** focus sync.

## Features

- **Collapsible project-grouped session rail** (`Global` at top, sorted by recency) with `Ctrl+K` quick jump.
- **Fast Rich-Markdown transcript** tuned for trackpad/touch scrolling, `Ctrl+T` tool-trace toggle, and live zero-flicker streaming.
- **Multi-line composer & top slash commands:** `/status`, `/model [id]`, `/effort <off|minimal|low|medium|high|xhigh|max>`, `/steer <msg>`, `/stop`, `/compact`, `/help`, plus a 1-tap `⋯` / `Ctrl+E` action menu (Rename session/project, Copy ID, Stop).
- **Focus-coupled with Bottle-Buddy:** Switching sessions automatically pings `/bottle/focus` so an adjacent **Bottle-Buddy** pane follows the active session.

## Install & Run

> **Prerequisites (bare Linux VMs):** `pi-roam plugin install git:...` requires system `git` and `npm` on `PATH` (e.g. `sudo apt-get install -y git npm` on Debian/Ubuntu), since Pi Roam bundles `node` without `npm`.

```bash
pi-roam plugin install git:github.com/globo-gobo-99/bottle-chat --yes
pi-roam plugin on bottle.chat

# Launch the Textual chat client
uv run cli/bottle-chat.py
```
