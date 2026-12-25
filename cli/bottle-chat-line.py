#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["websockets>=13.0"]
# ///
"""Bottle-Chat: interactive terminal breakout client for live Pi Roam sessions (zero-drift sync with browser).

Connects to the `roam.tty` plugin's loopback HTTP + WebSocket bridge on localhost:8799.

Usage:
  uv run cli/bottle-chat-line.py --list
  uv run cli/bottle-chat-line.py [--session <id-or-name>] [--author "tty"] [--once]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.parse
import urllib.request
from typing import Any

import websockets

RST = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
CYAN = "\x1b[38;2;56;189;248m"
TEAL = "\x1b[38;2;94;234;212m"
AMBER = "\x1b[38;2;251;191;36m"
ROSE = "\x1b[38;2;251;113;133m"
SLATE = "\x1b[38;2;148;163;184m"


def http_json(url: str, token: str | None = None, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_sessions(base_url: str, token: str | None) -> list[dict[str, Any]]:
    data = http_json(f"{base_url.rstrip('/')}/chat/sessions", token=token)
    return list(data.get("sessions") or [])


def print_sessions(sessions: list[dict[str, Any]]) -> None:
    if not sessions:
        print(f"{SLATE}No live Pi Roam sessions found.{RST}")
        return
    print(f"{BOLD}{TEAL}Live Pi Roam Sessions:{RST}")
    for i, s in enumerate(sessions, 1):
        st = s.get("state") or "idle"
        color = AMBER if st in ("tools", "thinking", "working") else TEAL if st == "idle" else ROSE
        model = s.get("model") or "—"
        viewers = s.get("viewers", 0)
        print(
            f"  {BOLD}{i}.{RST} {CYAN}{s.get('name', s['session'][:8])}{RST}  "
            f"{color}[{st}]{RST}  {SLATE}{model} · here:{viewers} · {s['session']}{RST}"
        )


def resolve_session(sessions: list[dict[str, Any]], query: str | None) -> dict[str, Any] | None:
    if not sessions:
        return None
    if query:
        q = query.strip().lower()
        for s in sessions:
            if s["session"].lower() == q or s["session"].lower().startswith(q):
                return s
        for s in sessions:
            if (s.get("name") or "").strip().lower() == q or q in (s.get("name") or "").strip().lower():
                return s
        return {"session": query.strip(), "name": query.strip()[:8]}
    if len(sessions) == 1:
        return sessions[0]
    print_sessions(sessions)
    try:
        raw = input(f"\n{BOLD}Pick session [1-{len(sessions)}] (default 1): {RST}").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not raw:
        return sessions[0]
    if raw.isdigit() and 1 <= int(raw) <= len(sessions):
        return sessions[int(raw) - 1]
    return resolve_session(sessions, raw)


def render_entry(entry: dict[str, Any]) -> None:
    role = entry.get("role")
    author = entry.get("author") or role or "msg"
    text = (entry.get("text") or "").strip()
    tools = entry.get("tools") or []

    if role == "user":
        print(f"\n{BOLD}{CYAN}▸ {author}{RST}")
        print(text)
    elif role == "assistant":
        print(f"\n{BOLD}{TEAL}◂ Assistant{RST}")
        if text:
            print(text)
        if tools:
            print(f"{DIM}{AMBER}  ⚙ tools: {', '.join(tools)}{RST}")
    elif role == "tool":
        snippet = text[:120]
        print(f"{DIM}{SLATE}  ↳ [{author}] {snippet}{RST}")


async def run_session(base_url: str, session_id: str, session_name: str, author: str, token: str | None, once: bool) -> int:
    ws_base = base_url.rstrip("/").replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    qs = urllib.parse.urlencode({"session": session_id, **({"token": token} if token else {})})
    ws_url = f"{ws_base}/chat/ws?{qs}"

    print(f"{BOLD}{TEAL}╭─ Bottle-Chat · {session_name} ({session_id[:8]}…){RST}")
    print(f"{SLATE}│ Commands: /stop  /steer <msg>  /sessions  /quit{RST}")
    print(f"{BOLD}{TEAL}╰─ Connecting to {ws_base}/chat/ws …{RST}")

    seen_ids: set[int] = set()
    streamed_len = 0
    in_stream = False
    last_tools_sig = ""
    stop_event = asyncio.Event()

    async with websockets.connect(ws_url, ping_interval=None) as ws:
        async def reader() -> None:
            nonlocal streamed_len, in_stream, last_tools_sig
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                mtype = msg.get("type")
                if mtype == "ping":
                    continue
                if mtype == "error":
                    print(f"\n{ROSE}[error] {msg.get('message')}{RST}", flush=True)
                    continue
                if mtype == "ack":
                    if msg.get("action") == "stop":
                        print(f"\n{AMBER}[stopped={msg.get('stopped')}]{RST}", flush=True)
                    continue
                if mtype != "snapshot":
                    continue

                data = msg.get("data") or {}
                entries = data.get("entries") or []
                streaming = data.get("streamingText") or ""
                active_tools = data.get("activeTools") or []
                state = data.get("state") or "idle"

                # Print any newly committed entries
                for entry in entries:
                    eid = int(entry.get("id") or 0)
                    if eid and eid not in seen_ids:
                        if in_stream:
                            print("", flush=True)
                            in_stream = False
                            streamed_len = 0
                        seen_ids.add(eid)
                        render_entry(entry)

                # Print incremental live streaming tokens
                if state == "working" and streaming:
                    if not in_stream:
                        print(f"\n{BOLD}{TEAL}◂ Assistant (live){RST}", flush=True)
                        in_stream = True
                        streamed_len = 0
                    if len(streaming) > streamed_len:
                        sys.stdout.write(streaming[streamed_len:])
                        sys.stdout.flush()
                        streamed_len = len(streaming)
                elif state == "idle" and in_stream:
                    print("", flush=True)
                    in_stream = False
                    streamed_len = 0

                # Print live tool activity changes
                tools_sig = ",".join(f"{t.get('name')}:{t.get('status')}" for t in active_tools)
                if tools_sig and tools_sig != last_tools_sig:
                    last_tools_sig = tools_sig
                    print(f"\n{DIM}{AMBER}  ⚙ {tools_sig}{RST}", flush=True)
                elif not tools_sig:
                    last_tools_sig = ""

                if once:
                    stop_event.set()
                    return

        async def writer() -> None:
            loop = asyncio.get_running_loop()
            while not stop_event.is_set():
                try:
                    line = await loop.run_in_executor(None, lambda: input(f"\n{BOLD}{CYAN}> {RST}"))
                except (EOFError, KeyboardInterrupt):
                    stop_event.set()
                    break
                text = line.strip()
                if not text:
                    continue
                if text in ("/quit", "/exit", "/q"):
                    stop_event.set()
                    break
                if text == "/stop":
                    await ws.send(json.dumps({"type": "stop"}))
                    continue
                if text == "/sessions":
                    try:
                        print_sessions(fetch_sessions(base_url, token))
                    except Exception as exc:
                        print(f"{ROSE}Error listing sessions: {exc}{RST}")
                    continue
                when_busy = "followUp"
                if text.startswith("/steer "):
                    when_busy = "steer"
                    text = text[7:].strip()
                    if not text:
                        continue
                await ws.send(
                    json.dumps(
                        {
                            "type": "send",
                            "text": text,
                            "whenBusy": when_busy,
                            "authorName": author,
                        }
                    )
                )

        r_task = asyncio.create_task(reader())
        w_task = None if once else asyncio.create_task(writer())
        await stop_event.wait()
        r_task.cancel()
        if w_task:
            w_task.cancel()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Interactive terminal breakout client for Pi Roam sessions")
    ap.add_argument("--url", default=os.environ.get("BOTTLE_CHAT_URL", "http://127.0.0.1:8799"))
    ap.add_argument("--token", default=os.environ.get("BOTTLE_CHAT_TOKEN", ""))
    ap.add_argument("--session", "-s", default="", help="Session ID (or prefix/name) to attach to")
    ap.add_argument("--author", default=os.environ.get("BOTTLE_CHAT_AUTHOR") or os.environ.get("USER") or "tty")
    ap.add_argument("--list", "-l", action="store_true", help="List live Pi Roam sessions and exit")
    ap.add_argument("--once", action="store_true", help="Print initial snapshot and exit")
    args = ap.parse_args()

    token = args.token.strip() or None
    sessions = fetch_sessions(args.url, token)
    if args.list:
        print_sessions(sessions)
        return 0

    chosen = resolve_session(sessions, args.session or None)
    if not chosen:
        print(f"{ROSE}No session selected.{RST}")
        return 1

    try:
        return asyncio.run(
            run_session(args.url, chosen["session"], chosen.get("name") or chosen["session"][:8], args.author, token, args.once)
        )
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
