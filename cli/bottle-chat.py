#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=2.0.0", "websockets>=13.0"]
# ///
"""Bottle-Chat: fast Textual terminal interface for browsing and interacting with live Pi Roam sessions.

Features:
  - Project-grouped session rail (Global at top, sorted by most recently active)
  - Fast Rich-Markdown transcript cards tuned for iPad trackpad & mouse scrolling
  - Live zero-flicker WebSocket streaming, tool-trace toggle (Ctrl+T), quick filter (Ctrl+K)
  - Multi-line composer (Enter sends, Shift+Enter / Ctrl+J newline, /steer, /stop)

Usage:
  uv run cli/bottle-chat.py [--session <id-or-name>] [--author "tty"] [--url http://127.0.0.1:8799]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import urllib.parse
import urllib.request
from typing import Any

import websockets
from rich.markdown import Markdown as RichMarkdown
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Input, Label, ListItem, ListView, Static, TextArea


def http_json(url: str, token: str | None = None, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=8.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_sessions(base_url: str, token: str | None) -> list[dict[str, Any]]:
    data = http_json(f"{base_url.rstrip('/')}/chat/sessions", token=token)
    return list(data.get("sessions") or [])


def status_dot(state: str) -> tuple[str, str]:
    if state in ("tools", "thinking", "working", "compacting"):
        return "◐", "#fbbf24"
    if state == "failed":
        return "✕", "#fb7185"
    if state == "stopped":
        return "■", "#94a3b8"
    return "●", "#5eead4"


def clip(text: str, width: int) -> str:
    s = (text or "").replace("\n", " ").strip()
    return s if len(s) <= width else s[: max(1, width - 1)] + "…"


def short_model(model: str | None) -> str:
    if not model:
        return "—"
    m = model.strip()
    if "/" in m:
        m = m.rsplit("/", 1)[-1]
    return clip(m, 16)


def format_age(epoch_ms: int | float | None) -> str:
    if not epoch_ms:
        return ""
    sec = max(0, int(time.time() - (float(epoch_ms) / 1000.0)))
    if sec < 60:
        return "now"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h"
    return f"{sec // 86400}d"


def bot_label_for_project(project: str | None) -> str:
    p = (project or "").strip()
    if not p or p.lower() == "global":
        return "Assistant"
    if p.lower().endswith("-workspace"):
        p = p[: -len("-workspace")]
    return p or "Assistant"


def group_sessions(rows: list[dict[str, Any]], query: str = "") -> list[tuple[str, list[dict[str, Any]]]]:
    q = query.strip().lower()
    filtered: list[dict[str, Any]] = []
    for r in rows:
        if not q:
            filtered.append(r)
            continue
        hay = f"{r.get('name', '')} {r.get('project', '')} {r.get('model', '')} {r.get('session', '')}".lower()
        if q in hay:
            filtered.append(r)

    buckets: dict[str, list[dict[str, Any]]] = {}
    for r in filtered:
        proj = str(r.get("project") or "Global")
        buckets.setdefault(proj, []).append(r)

    for items in buckets.values():
        items.sort(key=lambda x: int(x.get("lastActivityAt") or 0), reverse=True)

    def sort_key(pair: tuple[str, list[dict[str, Any]]]) -> tuple[int, int]:
        proj, items = pair
        newest = int(items[0].get("lastActivityAt") or 0) if items else 0
        # Global always sits at the very top, then projects by most recent activity
        return (0 if proj.lower() == "global" else 1, -newest)

    return sorted(buckets.items(), key=sort_key)


class FastScroll(VerticalScroll):
    """VerticalScroll with snappy 5-line scroll steps for iPad trackpads and touch scrolling."""

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self.scroll_relative(y=-5, animate=False)
        event.stop()

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self.scroll_relative(y=5, animate=False)
        event.stop()


class ProjectHeaderItem(ListItem):
    def __init__(self, project_name: str, count: int, collapsed: bool = False) -> None:
        super().__init__(classes="proj-header")
        self.project_name = project_name
        self.count = count
        self.collapsed = collapsed

    def compose(self) -> ComposeResult:
        caret = "▸" if self.collapsed else "▾"
        icon = "🌐" if self.project_name.lower() == "global" else "📁"
        yield Label(
            f"[bold #94a3b8]{caret} {icon} {clip(self.project_name, 20)}[/] [dim]({self.count})[/]",
            markup=True,
        )


class SessionListItem(ListItem):
    def __init__(self, session_row: dict[str, Any]) -> None:
        super().__init__(classes="sess-item")
        self.session_row = session_row
        self.session_id: str = str(session_row["session"])

    def compose(self) -> ComposeResult:
        st = str(self.session_row.get("state") or "idle")
        dot, color = status_dot(st)
        name = clip(str(self.session_row.get("name") or self.session_id[:8]), 26)
        model = short_model(self.session_row.get("model"))
        age = format_age(self.session_row.get("lastActivityAt"))
        viewers = int(self.session_row.get("viewers") or 0)
        meta_parts = [model, age]
        if viewers > 0:
            meta_parts.append(f"👁{viewers}")
        meta = " · ".join(p for p in meta_parts if p)
        yield Label(f"[{color}]{dot}[/] [bold]{name}[/]", markup=True)
        yield Label(f"[dim]{meta}[/]", markup=True, classes="sess-meta")


class MessageCard(Vertical):
    """Lightweight message card using Rich Markdown inside Static for fast trackpad scrolling."""

    def __init__(self, entry: dict[str, Any], bot_name: str) -> None:
        role = str(entry.get("role") or "assistant")
        text = str(entry.get("text") or "").strip()
        tools = list(entry.get("tools") or [])
        is_tool_only = role == "tool" or (role == "assistant" and not text and bool(tools))
        cls = f"msg-card msg-{role}" + (" tool-trace" if is_tool_only else "")
        super().__init__(classes=cls)
        self.entry = entry
        self.bot_name = bot_name
        self.is_tool_only = is_tool_only

    def compose(self) -> ComposeResult:
        role = str(self.entry.get("role") or "assistant")
        author = str(self.entry.get("author") or ("User" if role == "user" else self.bot_name))
        text = str(self.entry.get("text") or "").strip()
        tools = list(self.entry.get("tools") or [])

        if role == "user":
            yield Label(f"[bold #38bdf8]▸ {author}[/]", markup=True, classes="msg-header")
            if text:
                yield Static(text, classes="msg-body")
        elif role == "assistant":
            if self.is_tool_only:
                yield Label(f"[dim #fbbf24]  ⚙ {', '.join(tools)}[/]", markup=True, classes="tool-line")
            else:
                yield Label(f"[bold #5eead4]◂ {self.bot_name}[/]", markup=True, classes="msg-header")
                if text:
                    yield Static(RichMarkdown(text, code_theme="monokai"), classes="msg-md")
                if tools:
                    yield Label(f"[#fbbf24]⚙ tools: {', '.join(tools)}[/]", markup=True, classes="tool-pill")
        elif role == "tool":
            snippet = clip(text, 100)
            yield Label(f"[dim]  ↳ [{author}] {snippet}[/]", markup=True, classes="tool-line")


class ComposerArea(TextArea):
    """Multi-line composer: Enter submits, Shift+Enter or Ctrl+J inserts a newline."""

    class Submitted(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            val = self.text.strip()
            self.clear()
            if val:
                self.post_message(self.Submitted(val))
            return
        if event.key in ("shift+enter", "ctrl+j"):
            event.prevent_default()
            event.stop()
            self.insert("\n")
            return
        await super()._on_key(event)


class ActionMenuScreen(ModalScreen[tuple[str, str | None] | None]):
    """1-tap / keyboard action menu for iPad & desktop (Rename, Copy ID, Stop, Tools, Focus)."""

    CSS = """
    ActionMenuScreen {
        align: center middle;
        background: rgba(5, 10, 16, 0.72);
    }
    #action-card {
        width: 48;
        max-width: 92%;
        height: auto;
        background: #0f1722;
        border: round #38bdf8;
        padding: 1 2;
    }
    #action-title {
        color: #5eead4;
        text-style: bold;
        margin-bottom: 1;
    }
    #rename-input {
        display: none;
        margin: 1 0;
        border: round #5eead4;
        background: #0b1218;
    }
    #rename-input.visible {
        display: block;
    }
    #action-card Button {
        width: 100%;
        margin: 0 0 1 0;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Close")]

    def __init__(self, session_name: str, project_name: str, has_project: bool) -> None:
        super().__init__()
        self.session_name = session_name
        self.project_name = project_name
        self.has_project = has_project
        self._rename_mode: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="action-card"):
            yield Static(f"⋯ Actions · {clip(self.session_name, 30)}", id="action-title")
            yield Input(placeholder="New name… (Enter to save, Esc to cancel)", id="rename-input")
            yield Button("✏️  Rename Session", id="act-rename-session", variant="primary")
            if self.has_project:
                yield Button(f"📁  Rename Project ({clip(self.project_name, 16)})", id="act-rename-project")
            yield Button("📋  Copy Session ID", id="act-copy-id")
            yield Button("⚙   Toggle Tool Traces", id="act-toggle-tools")
            yield Button("⏹   Stop Active Run", id="act-stop", variant="warning")
            yield Button("Close", id="act-close")

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed)
    def handle_btn(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "act-close":
            self.dismiss(None)
        elif bid == "act-rename-session":
            self._rename_mode = "rename_session"
            inp = self.query_one("#rename-input", Input)
            inp.value = self.session_name
            inp.add_class("visible")
            inp.focus()
        elif bid == "act-rename-project":
            self._rename_mode = "rename_project"
            inp = self.query_one("#rename-input", Input)
            inp.value = self.project_name
            inp.add_class("visible")
            inp.focus()
        elif bid == "act-copy-id":
            self.dismiss(("copy_id", None))
        elif bid == "act-toggle-tools":
            self.dismiss(("toggle_tools", None))
        elif bid == "act-stop":
            self.dismiss(("stop", None))

    @on(Input.Submitted, "#rename-input")
    def handle_rename_submit(self, event: Input.Submitted) -> None:
        val = event.value.strip()
        if val and self._rename_mode:
            self.dismiss((self._rename_mode, val))
        else:
            self.dismiss(None)


class RoamTuiApp(App[None]):
    TITLE = "Bottle-Chat"
    CSS = """
    Screen {
        background: #0b1218;
        color: #e2e8f0;
    }
    #layout {
        height: 1fr;
    }
    #sidebar {
        width: 34;
        min-width: 24;
        max-width: 42;
        background: #0f1722;
        border-right: solid #1e293b;
        padding: 0 1;
    }
    #sidebar.hidden {
        display: none;
    }
    #sidebar-title {
        padding: 1 0 0 1;
        color: #5eead4;
        text-style: bold;
    }
    #filter-input {
        display: none;
        margin: 1 0 0 0;
        border: round #38bdf8;
        background: #0b1218;
    }
    #filter-input.visible {
        display: block;
    }
    #session-list {
        height: 1fr;
        background: transparent;
        border: none;
        margin-top: 1;
    }
    #session-list > ListItem.proj-header {
        padding: 0 1;
        margin: 1 0 0 0;
        background: transparent;
        border: none;
        height: auto;
    }
    #session-list > ListItem.sess-item {
        padding: 0 1;
        margin: 0 0 1 0;
        background: #111c29;
        border: round #1e293b;
        height: auto;
    }
    #session-list > ListItem.sess-item.-highlight {
        background: #17283b;
        border: round #38bdf8;
    }
    .sess-meta {
        color: #94a3b8;
    }
    #main {
        width: 1fr;
        height: 1fr;
    }
    #topbar-row {
        height: auto;
        min-height: 1;
        background: #0f1722;
        border-bottom: solid #1e293b;
        align: left middle;
    }
    #topbar {
        width: 1fr;
        height: auto;
        min-height: 1;
        padding: 0 2;
        color: #e2e8f0;
    }
    #menu-btn {
        min-width: 5;
        width: 5;
        height: 1;
        border: none;
        background: #17283b;
        color: #5eead4;
        margin: 0 1 0 0;
        padding: 0;
    }
    #transcript {
        height: 1fr;
        padding: 1 2;
    }
    #transcript.hide-tools .tool-trace {
        display: none;
    }
    .msg-card {
        height: auto;
        margin: 0 0 1 0;
        padding: 0 1;
    }
    .msg-user {
        background: #0f1f2e;
        border-left: thick #38bdf8;
        padding: 1 1;
    }
    .msg-assistant {
        background: #0d1822;
        border-left: thick #5eead4;
        padding: 1 1;
    }
    .msg-assistant.tool-trace {
        background: transparent;
        border-left: none;
        margin: 0 0 0 1;
        padding: 0;
    }
    .msg-tool {
        margin: 0 0 0 1;
        padding: 0;
    }
    .msg-header {
        margin: 0;
    }
    .msg-body {
        margin-top: 0;
    }
    .msg-md {
        margin: 0;
        padding: 0;
    }
    .tool-pill {
        margin-top: 1;
    }
    .tool-line {
        color: #94a3b8;
    }
    #live-box {
        height: auto;
        display: none;
        background: #10202b;
        border-left: thick #fbbf24;
        padding: 1 1;
        margin: 0 0 1 0;
    }
    #live-box.active {
        display: block;
    }
    #composer-row {
        height: auto;
        padding: 0 1 1 1;
        background: #0b1218;
    }
    #composer {
        height: 4;
        max-height: 8;
        border: round #334155;
        background: #0f1722;
    }
    #composer:focus {
        border: round #5eead4;
    }
    """

    BINDINGS = [
        Binding("ctrl+b", "toggle_sidebar", "Rail", priority=True),
        Binding("ctrl+k", "toggle_filter", "Jump", priority=True),
        Binding("ctrl+e", "open_actions", "Menu", priority=True),
        Binding("ctrl+t", "toggle_tools", "Tools", priority=True),
        Binding("ctrl+r", "refresh_sessions", "Refresh", priority=True),
        Binding("ctrl+x", "stop_run", "Stop", priority=True),
        Binding("ctrl+u", "page_up", "Up", show=False, priority=True),
        Binding("ctrl+d", "page_down", "Down", show=False, priority=True),
        Binding("ctrl+q", "quit", "Quit", priority=True),
    ]

    def __init__(
        self,
        *,
        base_url: str,
        token: str | None,
        initial_session: str | None,
        author: str,
    ) -> None:
        super().__init__()
        self.base_url = base_url
        self.token = token
        self.initial_session = initial_session
        self.author = author
        self.sessions: list[dict[str, Any]] = []
        self.active_session: dict[str, Any] | None = None
        self._filter_query = ""
        self._collapsed_projects: set[str] = set()
        self._show_tools = True
        self._ws: Any = None
        self._ws_worker: Any = None
        self._seen_ids: set[int] = set()
        self._last_stream_text = ""
        self._last_tools_sig = ""

    def compose(self) -> ComposeResult:
        with Horizontal(id="layout"):
            with Vertical(id="sidebar"):
                yield Static("🧜‍♀️ Pi Roam Sessions", id="sidebar-title")
                yield Input(placeholder="Filter sessions… (Enter jump, Esc close)", id="filter-input")
                yield ListView(id="session-list")
            with Vertical(id="main"):
                with Horizontal(id="topbar-row"):
                    yield Static("Connecting to Pi Roam…", id="topbar", markup=True)
                    yield Button("⋯", id="menu-btn")
                with FastScroll(id="transcript"):
                    with Vertical(id="live-box"):
                        yield Label("[bold #fbbf24]◂ Assistant (live)[/]", markup=True, id="live-header")
                        yield Static("", id="live-md")
                        yield Label("", id="live-tools", markup=True)
                with Horizontal(id="composer-row"):
                    yield ComposerArea(
                        id="composer",
                        soft_wrap=True,
                        show_line_numbers=False,
                    )
        yield Footer()

    def on_mount(self) -> None:
        if self.size.width < 88:
            self.query_one("#sidebar").add_class("hidden")
        self.load_sessions(select_initial=True)
        self.set_interval(5.0, self._periodic_refresh)
        self.query_one("#composer", ComposerArea).focus()

    def _periodic_refresh(self) -> None:
        if not self.query_one("#filter-input").has_class("visible"):
            self.load_sessions(select_initial=False)

    def action_toggle_sidebar(self) -> None:
        self.query_one("#sidebar").toggle_class("hidden")

    def action_toggle_filter(self) -> None:
        sidebar = self.query_one("#sidebar")
        filt = self.query_one("#filter-input", Input)
        if filt.has_class("visible"):
            filt.remove_class("visible")
            filt.value = ""
            self._filter_query = ""
            self._rebuild_session_list()
            self.query_one("#composer", ComposerArea).focus()
        else:
            sidebar.remove_class("hidden")
            filt.add_class("visible")
            filt.focus()

    def action_toggle_tools(self) -> None:
        self._show_tools = not self._show_tools
        tr = self.query_one("#transcript")
        if self._show_tools:
            tr.remove_class("hide-tools")
        else:
            tr.add_class("hide-tools")
        self._update_topbar()

    def action_refresh_sessions(self) -> None:
        self.load_sessions(select_initial=False)

    def action_stop_run(self) -> None:
        self.send_ws_payload({"type": "stop"})

    def action_open_actions(self) -> None:
        if not self.active_session:
            return
        sess_name = str(self.active_session.get("name") or self.active_session["session"][:8])
        proj_name = str(self.active_session.get("project") or "Global")
        has_project = bool(self.active_session.get("projectId"))

        def on_action(result: tuple[str, str | None] | None) -> None:
            if not result:
                return
            kind, val = result
            if kind == "rename_session" and val and self.active_session:
                self._rename_target(str(self.active_session["session"]), val)
            elif kind == "rename_project" and val and self.active_session and self.active_session.get("projectId"):
                self._rename_target(str(self.active_session["projectId"]), val)
            elif kind == "copy_id" and self.active_session:
                sid = str(self.active_session["session"])
                self.copy_to_clipboard(sid)
                self.notify(f"Copied session ID: {sid[:12]}…")
            elif kind == "toggle_tools":
                self.action_toggle_tools()
            elif kind == "stop":
                self.action_stop_run()

        self.push_screen(ActionMenuScreen(sess_name, proj_name, has_project), on_action)

    @on(Button.Pressed, "#menu-btn")
    def handle_menu_btn(self) -> None:
        self.action_open_actions()

    @work(group="rename")
    async def _rename_target(self, target_id: str, new_name: str) -> None:
        try:
            await asyncio.to_thread(
                http_json,
                f"{self.base_url.rstrip('/')}/chat/rename",
                self.token,
                "POST",
                {"target": target_id, "name": new_name},
            )
            self.notify(f"Renamed to: {new_name}")
            self.load_sessions(select_initial=False)
        except Exception as exc:
            self.notify(f"Rename failed: {exc}", severity="error")

    def action_page_up(self) -> None:
        tr = self.query_one("#transcript", FastScroll)
        tr.scroll_relative(y=-max(6, tr.size.height // 2), animate=False)

    def action_page_down(self) -> None:
        tr = self.query_one("#transcript", FastScroll)
        tr.scroll_relative(y=max(6, tr.size.height // 2), animate=False)

    def _bot_name(self) -> str:
        return bot_label_for_project(self.active_session.get("project") if self.active_session else None)

    @work(exclusive=True, group="sessions")
    async def load_sessions(self, select_initial: bool = False) -> None:
        try:
            rows = await asyncio.to_thread(fetch_sessions, self.base_url, self.token)
        except Exception as exc:
            self.query_one("#topbar", Static).update(f"[#fb7185]Feed error: {exc}[/]")
            return

        self.sessions = rows
        cur_id = self.active_session["session"] if self.active_session else None
        for r in rows:
            if cur_id and r["session"] == cur_id:
                self.active_session = r
                break

        await self._rebuild_session_list_async()

        if select_initial and rows:
            target = self._match_session(rows, self.initial_session) or rows[0]
            self.attach_session(target)
        elif self.active_session:
            self._update_topbar()

    @work(exclusive=True, group="rebuild_list")
    async def _rebuild_session_list(self) -> None:
        await self._rebuild_session_list_async()

    async def _rebuild_session_list_async(self) -> None:
        lv = self.query_one("#session-list", ListView)
        cur_id = self.active_session["session"] if self.active_session else None
        await lv.clear()
        grouped = group_sessions(self.sessions, self._filter_query)
        selected_idx: int | None = None
        flat_idx = 0
        for proj_name, items in grouped:
            is_collapsed = (proj_name in self._collapsed_projects) and not bool(self._filter_query.strip())
            await lv.append(ProjectHeaderItem(proj_name, len(items), collapsed=is_collapsed))
            flat_idx += 1
            if is_collapsed:
                continue
            for row in items:
                await lv.append(SessionListItem(row))
                if cur_id and row["session"] == cur_id:
                    selected_idx = flat_idx
                flat_idx += 1
        if selected_idx is not None:
            lv.index = selected_idx

    @on(Input.Changed, "#filter-input")
    def handle_filter_changed(self, event: Input.Changed) -> None:
        self._filter_query = event.value
        self._rebuild_session_list()

    @on(Input.Submitted, "#filter-input")
    def handle_filter_submit(self, event: Input.Submitted) -> None:
        grouped = group_sessions(self.sessions, event.value)
        for _proj, items in grouped:
            if items:
                self.attach_session(items[0])
                break
        filt = self.query_one("#filter-input", Input)
        filt.remove_class("visible")
        filt.value = ""
        self._filter_query = ""
        self._rebuild_session_list()
        self.query_one("#composer", ComposerArea).focus()

    def on_key(self, event: events.Key) -> None:
        if event.key == "escape":
            filt = self.query_one("#filter-input", Input)
            if filt.has_class("visible"):
                self.action_toggle_filter()
                event.stop()

    def _match_session(self, rows: list[dict[str, Any]], query: str | None) -> dict[str, Any] | None:
        if not query:
            return None
        q = query.strip().lower()
        for r in rows:
            if r["session"].lower() == q or r["session"].lower().startswith(q):
                return r
        for r in rows:
            if q in str(r.get("name") or "").lower():
                return r
        return None

    def _update_topbar(self, live_state: str | None = None) -> None:
        if not self.active_session:
            return
        st = live_state or str(self.active_session.get("state") or "idle")
        dot, color = status_dot(st)
        proj = str(self.active_session.get("project") or "Global")
        name = clip(str(self.active_session.get("name") or self.active_session["session"][:8]), 42)
        model = short_model(self.active_session.get("model"))
        thinking = str(self.active_session.get("thinking") or "")
        model_disp = f"{model} ({thinking})" if thinking else model
        viewers = int(self.active_session.get("viewers") or 0)
        trace_tag = "tools:on" if self._show_tools else "tools:off"
        self.query_one("#topbar", Static).update(
            f"[{color}]{dot} {st.upper()}[/]  [bold #38bdf8]{proj}[/] / [bold]{name}[/]  "
            f"[dim]· {model_disp} · 👁{viewers} · {trace_tag}[/]"
        )
        # Standard OSC tab/window title (works in Rex, Ghostty, and tmux automatically)
        self.console.set_window_title(f"{dot} {self._bot_name()} · {st}")

    @on(ListView.Selected, "#session-list")
    def handle_session_pick(self, event: ListView.Selected) -> None:
        item = event.item
        if isinstance(item, ProjectHeaderItem):
            if item.project_name in self._collapsed_projects:
                self._collapsed_projects.remove(item.project_name)
            else:
                self._collapsed_projects.add(item.project_name)
            self._rebuild_session_list()
            return
        if isinstance(item, SessionListItem):
            if not self.active_session or self.active_session["session"] != item.session_id:
                self.attach_session(item.session_row)
            self.query_one("#composer", ComposerArea).focus()

    def attach_session(self, row: dict[str, Any]) -> None:
        self.active_session = row
        self._seen_ids.clear()
        self._last_stream_text = ""
        self._last_tools_sig = ""
        self._update_topbar()
        self.query_one("#live-header", Label).update(f"[bold #fbbf24]◂ {self._bot_name()} (live)[/]")
        self._reset_transcript()
        if self._ws_worker is not None:
            self._ws_worker.cancel()
        self._ws_worker = self._stream_session(str(row["session"]))

    def _reset_transcript(self) -> None:
        scroll = self.query_one("#transcript", FastScroll)
        for child in list(scroll.children):
            if child.id != "live-box":
                child.remove()
        live_box = self.query_one("#live-box")
        live_box.remove_class("active")
        self.query_one("#live-md", Static).update("")
        self.query_one("#live-tools", Label).update("")

    @work(exclusive=True, group="ws")
    async def _stream_session(self, session_id: str) -> None:
        ws_base = self.base_url.rstrip("/").replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        qs = urllib.parse.urlencode({"session": session_id, **({"token": self.token} if self.token else {})})
        ws_url = f"{ws_base}/chat/ws?{qs}"

        while True:
            try:
                async with websockets.connect(ws_url, ping_interval=None) as ws:
                    self._ws = ws
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        mtype = msg.get("type")
                        if mtype == "snapshot":
                            await self._apply_snapshot(msg.get("data") or {})
                        elif mtype == "error":
                            self.notify(str(msg.get("message") or "WS error"), severity="error")
                        elif mtype == "ack" and msg.get("action") == "stop":
                            self.notify(f"Stop: {'aborted' if msg.get('stopped') else 'already idle'}")
            except asyncio.CancelledError:
                self._ws = None
                return
            except Exception as exc:
                self._ws = None
                self.notify(f"Reconnecting ({exc})…", severity="warning")
                await asyncio.sleep(2.0)

    async def _apply_snapshot(self, data: dict[str, Any]) -> None:
        scroll = self.query_one("#transcript", FastScroll)
        live_box = self.query_one("#live-box")
        near_bottom = scroll.scroll_y >= max(0, scroll.max_scroll_y - 4)
        bot_name = self._bot_name()

        entries = data.get("entries") or []
        added = False
        for entry in entries:
            eid = int(entry.get("id") or 0)
            if eid and eid not in self._seen_ids:
                self._seen_ids.add(eid)
                await scroll.mount(MessageCard(entry, bot_name), before=live_box)
                added = True

        state = str(data.get("state") or "idle")
        streaming = str(data.get("streamingText") or "")
        active_tools = data.get("activeTools") or []
        tools_sig = ", ".join(f"{t.get('name')}:{t.get('status')}" for t in active_tools)

        self._update_topbar(live_state=state)

        if state == "working" and (streaming or tools_sig):
            live_box.add_class("active")
            if streaming != self._last_stream_text:
                self._last_stream_text = streaming
                self.query_one("#live-md", Static).update(RichMarkdown(streaming, code_theme="monokai"))
            if tools_sig != self._last_tools_sig:
                self._last_tools_sig = tools_sig
                self.query_one("#live-tools", Label).update(
                    f"[#fbbf24]⚙ {tools_sig}[/]" if tools_sig else ""
                )
        else:
            live_box.remove_class("active")
            self._last_stream_text = ""
            self._last_tools_sig = ""

        if (added or streaming) and near_bottom:
            scroll.scroll_end(animate=False)

    @work(group="send")
    async def send_ws_payload(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            self.notify("Not connected to session yet.", severity="warning")
            return
        try:
            await ws.send(json.dumps(payload))
        except Exception as exc:
            self.notify(f"Send failed: {exc}", severity="error")

    @work(group="model")
    async def _update_model(self, *, model: str | None = None, thinking: str | None = None) -> None:
        if not self.active_session:
            return
        payload: dict[str, Any] = {"session": str(self.active_session["session"])}
        if model:
            payload["model"] = model
        if thinking:
            payload["thinking"] = thinking
        try:
            res = await asyncio.to_thread(
                http_json,
                f"{self.base_url.rstrip('/')}/chat/model",
                self.token,
                "POST",
                payload,
            )
            m = res.get("model") or {}
            self.notify(f"Updated: {m.get('model')} ({m.get('thinking')})")
            self.load_sessions(select_initial=False)
        except Exception as exc:
            self.notify(f"Model/effort update failed: {exc}", severity="error")

    @on(ComposerArea.Submitted)
    def handle_submit(self, event: ComposerArea.Submitted) -> None:
        text = event.text.strip()
        if not text:
            return
        if text in ("/quit", "/exit", "/q"):
            self.exit()
            return
        if text == "/stop":
            self.send_ws_payload({"type": "stop"})
            return
        if text == "/help":
            self.notify("Commands: /status · /model [id] · /effort <off|low|medium|high|max> · /steer <msg> · /stop · /compact")
            return
        if text == "/status":
            if self.active_session:
                s = self.active_session
                self.notify(
                    f"{s.get('project')}/{clip(str(s.get('name')), 24)} · "
                    f"{s.get('model')} ({s.get('thinking') or '—'}) · {s.get('state')} · "
                    f"👁{s.get('viewers', 0)} · {str(s.get('session'))[:12]}"
                )
            return
        if text == "/model" or text.startswith("/model "):
            arg = text[6:].strip()
            if not arg:
                if self.active_session:
                    self.notify(
                        f"Model: {self.active_session.get('model')} ({self.active_session.get('thinking') or '—'})"
                    )
            else:
                self._update_model(model=arg)
            return
        if text == "/effort" or text.startswith("/effort "):
            arg = text[7:].strip().lower()
            valid = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
            if not arg:
                if self.active_session:
                    self.notify(f"Effort: {self.active_session.get('thinking') or '—'} (valid: {', '.join(valid)})")
            elif arg not in valid:
                self.notify(f"Invalid effort '{arg}'. Use: {', '.join(valid)}", severity="warning")
            else:
                self._update_model(thinking=arg)
            return
        when_busy = "followUp"
        if text.startswith("/steer "):
            when_busy = "steer"
            text = text[7:].strip()
            if not text:
                return
        self.send_ws_payload(
            {
                "type": "send",
                "text": text,
                "whenBusy": when_busy,
                "authorName": self.author,
            }
        )


def main() -> int:
    ap = argparse.ArgumentParser(description="Textual TUI for live Pi Roam sessions")
    ap.add_argument("--url", default=os.environ.get("BOTTLE_CHAT_URL", "http://127.0.0.1:8799"))
    ap.add_argument("--token", default=os.environ.get("BOTTLE_CHAT_TOKEN", ""))
    ap.add_argument("--session", "-s", default="", help="Initial session ID (or prefix/name)")
    ap.add_argument("--author", default=os.environ.get("BOTTLE_CHAT_AUTHOR") or os.environ.get("USER") or "tty")
    args = ap.parse_args()

    app = RoamTuiApp(
        base_url=args.url,
        token=args.token.strip() or None,
        initial_session=args.session.strip() or None,
        author=args.author,
    )
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
