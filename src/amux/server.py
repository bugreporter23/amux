import asyncio
import copy
import itertools
import json
import os
from pathlib import Path
import signal
import secrets
import shutil
import socket
import sys
import tempfile
import time

from . import PROTOCOL_VERSION, __version__
from .model import SESSION_FIELDS, WINDOW_FIELDS, CommandError, Session, Window, integer, label
from .commands import HELP, parse
from .config import load_server
from .arrangement import snapshot as arrangement_snapshot, prepare as prepare_arrangement
from .editor import Editor
from .terminal import Terminal
from .trace import Trace, take_id


SERVER_OPERATIONS = {"hello", "help", "list", "list_panes", "reload", "create", "attach", "detach", "destroy",
                     "terminal", "terminal_size", "history", "editor", "capture",
                     "clear_history", "session_new", "session_select", "session_last",
                     "view_retry", "surface_gone", "arrangement", "arrangement_apply"}
OPERATIONS = frozenset(SERVER_OPERATIONS | SESSION_FIELDS.keys() | WINDOW_FIELDS.keys())


def foreground(application):
    """Sample the foreground job leader, or the editor itself, only on discovery."""
    pid = name = cwd = None
    try:
        if isinstance(application, Terminal):
            group = os.tcgetpgrp(application.fd)
            if group > 0 and os.getsid(group) == application.pid:
                pid = group
        else:
            pid = application.pid
    except OSError:
        pass                                                         
    if pid is not None:
        process = Path(f"/proc/{pid}")
        try:
            name = (process / "comm").read_text(errors="replace").removesuffix("\n")
        except OSError:
            pass
        try:
            cwd = os.readlink(process / "cwd")
        except OSError:
            pass
    return {"foreground_pid": pid, "foreground_process": name, "cwd": cwd}


def position(rect, viewport):
    def edge(start, size, extent, low, high):
        if size == extent:
            return ""
        if start == 0:
            return low
        return high if start + size == extent else "center"

    vertical = edge(rect["y"], rect["height"], viewport["height"], "upper", "lower")
    horizontal = edge(rect["x"], rect["width"], viewport["width"], "left", "right")
    if vertical == horizontal:
        return vertical or "full"
    return "-".join(filter(None, (vertical, horizontal)))


class SessionRuntime:
    """Own applications by pane ID; presentation connections are a separate lease.

    Terminal and Editor provide kind, pid, directory, set_presented, disconnect
    and close. Only terminal protocol operations require a Terminal instance.
    """

    def __init__(self, session, retire):
        self.session = session
        self.writer = None
        self.events = False
        self.key = None
        self.retire = retire
        self.applications = {}
        self.history_clients = {}
        self.focus = (None, 0.0)
        self.attention = set()

    def roster(self):
        return {"session": self.session.identity, "name": self.session.name,
                "attached": self.writer is not None,
                "window_count": len(self.session.windows)}

    def snapshot(self):
        state = self.session.snapshot()
        state["attached"] = self.writer is not None
        for window in state["windows"]:
            for pane in window["panes"]:
                leaf = self.applications[pane["id"]]
                pane["kind"] = leaf.kind
                pane[pane["kind"]] = {"pid": leaf.pid}
                pane["attention"] = pane["id"] in self.attention
        return state

    def list_panes(self):
        state = self.session.snapshot()
        attached = self.writer is not None
        for window in state["windows"]:
            active = window["window"] == state["active_window"]
            for pane in window["panes"]:
                app = self.applications[pane["id"]]
                yield {"session": state["session"], "session_name": state["name"], "attached": attached,
                       "window": window["window"], "window_number": window["number"],
                       "window_name": window["name"], "window_active": active,
                       "pane": pane["id"], "pane_name": pane["name"], "kind": app.kind,
                       "focused": active and pane["id"] == window["focus"],
                       "visible": attached and active and pane["visible"],
                       "zoomed": window["zoomed"] and pane["visible"],
                       "rect": pane["rect"], "viewport": state["viewport"],
                       "position": position(pane["rect"], state["viewport"]), **foreground(app)}

    def notify(self):
        if self.events and self.writer is not None and not self.writer.is_closing():
            send(self.writer, {"event": "state", "state": self.snapshot()})

    def present(self, trace_id=None):
        current = self.session.current
        focus = current.focus if current and self.writer is not None else None
        if focus != self.focus[0]:
            self.focus = (focus, time.monotonic())
        self.attention.discard(focus)
        visible = {p["id"] for p in current.snapshot()["panes"] if p["visible"]} if current else set()
        for pane, application in self.applications.items():
            application.set_presented(self.writer is not None and pane in visible, trace_id)

    def signal(self, pane, signals):
        """Record a pane's bell or notification and forward it to the attached GUI."""
        if pane != self.focus[0] and pane not in self.attention:
            self.attention.add(pane)
            self.notify()
        if self.events and self.writer is not None and not self.writer.is_closing():
            send(self.writer, {"event": "attention", "pane": pane, **signals})

    def close(self):
        for application in self.applications.values():
            self.retire(application)
        self.applications.clear()


def send(writer, message):
    writer.write((json.dumps(message, separators=(",", ":")) + "\n").encode())


async def serve(path, shell, editor=("nvim",), *, config=None, overrides=None):
    trace = Trace("server")
    editors = None
    incarnation = secrets.token_hex(16)
    sessions = {}
    attachments = {}
    children = {}
    session_ids = itertools.count(1)
    window_ids = itertools.count(1)
    pane_ids = itertools.count(1)
    clients = set()
    closing = set()

    def retire(application):
        task = application.close()
        closing.add(task)
        task.add_done_callback(closing.discard)

    def release(owner, key):
        if owner.key != key:
            return
        attachments.pop(key, None)
        owner.key = None
        owner.writer = None
        owner.events = False
        owner.present()
        for task in list(owner.history_clients):
            task.cancel()
        for application in owner.applications.values():
            application.disconnect()

    def bind(owner, writer, events):
        owner.writer, owner.events = writer, events
        owner.key = secrets.token_urlsafe(24)
        attachments[owner.key] = owner
        owner.present()
        return owner.key

    def create(width, height, trace_id, name=None):
        name = label(name) if name is not None else None
        session = Session(next(session_ids), window_ids.__next__, pane_ids.__next__, width, height)
        if name is not None:
            session.name = name
        owner = SessionRuntime(session, retire)
        try:
            materialize(owner, trace_id)
        except OSError:
            owner.close()
            raise
        sessions[session.identity] = owner
        return owner

    def drop_pane(attachment, pane):
        if pane not in attachment.applications:
            return
        window = attachment.session.window_for(pane)
        attachment.session.apply_window(window, {"op": "close", "pane": pane})
        retire(attachment.applications.pop(pane))
        attachment.attention.discard(pane)
        trace.emit("terminal_removed", window=window.identity, pane=pane)
        attachment.present()
        attachment.notify()

    def reap():
        for pid in list(children):
            try:
                exited, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                exited = pid
            if not exited:
                continue
            attachment, pane, application = children.pop(pid)
            application.running = False
            if attachment.applications.get(pane) is application:
                drop_pane(attachment, pane)

    def spawn(attachment, pane, window, trace_id=None, cwd=None, editing=False):
        trace.emit("terminal_create_begin", window=window.identity, pane=pane, trace_id=trace_id)
        if editing:
            application = Editor(editor, f"{editors}/{pane}.sock", cwd)
        else:
            application = Terminal(shell, lambda: drop_pane(attachment, pane), trace, pane, cwd,
                                   lambda: attachment.focus,
                                   lambda signals: attachment.signal(pane, signals))
        children[application.pid] = attachment, pane, application
        trace.emit("terminal_create_end", window=window.identity, pane=pane,
                   child_pid=application.pid, trace_id=trace_id)
        return application

    def materialize(attachment, trace_id=None, cwd=None, editing=False):
        wanted = {node.pane: window for window in attachment.session.windows.values()
                  for node, _ in window.leaves()}
        for pane in wanted.keys() - attachment.applications.keys():
            attachment.applications[pane] = spawn(attachment, pane, wanted[pane], trace_id, cwd, editing)
        for pane in attachment.applications.keys() - wanted.keys():
            retire(attachment.applications.pop(pane))
            attachment.attention.discard(pane)

    def arrange(base, proposed, viewport, caller, trace_id):
        models = {identity: owner.session for identity, owner in sessions.items()}
        plan = prepare_arrangement(models, base, proposed, viewport)
        applications = {pane: (owner, application) for owner in sessions.values()
                        for pane, application in owner.applications.items()}
        attention = set().union(*(owner.attention for owner in sessions.values()))
        prepared, owners, created = [], dict(sessions), []
        try:
            for target, name, windows in plan:
                fresh = isinstance(target, int)
                session = Session(next(session_ids), window_ids.__next__, pane_ids.__next__, *viewport) if fresh else target
                owner = SessionRuntime(session, retire) if fresh else sessions[session.identity]
                owners[session.identity] = owner
                ordered = []
                for window, window_name in windows:
                    if isinstance(window, int):
                        window = Window(next(window_ids), pane_ids.__next__, session.width, session.height)
                        window.name, window.automatic_name = window_name, False
                        ordered.append((window, window_name, True))
                    else:
                        ordered.append((window, window_name, False))
                if fresh and not ordered:
                    ordered.append((session.current, "window 1", True))
                for window, _, new in ordered:
                    if not new:
                        continue
                    cwd = owner.applications[session.current.focus].directory() if session.current and owner.applications else None
                    try:
                        application = spawn(owner, window.focus, window, trace_id, cwd)
                    finally:
                        if cwd is not None:
                            os.close(cwd)
                    created.append(application)
                    applications[window.focus] = owner, application
                prepared.append((session, name, [(window, title) for window, title, _ in ordered]))
        except OSError as error:
            for application in created:
                retire(application)
            raise CommandError(f"terminal creation failed: {error}") from error
        for session, name, windows in prepared:
            session.name = name
            for window, window_name in windows:
                if window_name != window.name:
                    window.name, window.automatic_name = window_name, False
            session.arrange_windows([window for window, _ in windows])
        sessions.clear()
        sessions.update((session.identity, owners[session.identity]) for session, _, _ in prepared)
        for owner in sessions.values():
            panes = {leaf.pane for window in owner.session.windows.values() for leaf, _ in window.leaves()}
            owner.applications = {pane: applications[pane][1] for pane in panes}
            owner.attention = attention & panes
        retained = {pane for owner in sessions.values() for pane in owner.applications}
        for pane in applications.keys() - retained:
            old_owner, application = applications[pane]
            for task, history_pane in list(old_owner.history_clients.items()):
                if history_pane == pane:
                    task.cancel()
            retire(application)
            trace.emit("terminal_removed", pane=pane, trace_id=trace_id)
        for owner in sessions.values():
            for pane, application in owner.applications.items():
                old_owner = applications[pane][0]
                if old_owner is owner:
                    continue
                application.disconnect()
                for task, history_pane in list(old_owner.history_clients.items()):
                    if history_pane == pane:
                        task.cancel()
                children[application.pid] = owner, pane, application
                if isinstance(application, Terminal):
                    application.gone = lambda owner=owner, pane=pane: drop_pane(owner, pane)
                    application.focus = lambda owner=owner: owner.focus
                    application.attention = lambda signals, owner=owner, pane=pane: owner.signal(pane, signals)
            owner.present(trace_id)
            if owner is not caller:
                owner.notify()
        return arrangement_snapshot({identity: owner.session for identity, owner in sessions.items()})

    def apply(attachment, message, trace_id):
        session = attachment.session
        before = session.windows.copy(), session.active, session.previous, session.width, session.height
        if session.current is not None:
            saved = copy.copy(session.current)
            saved.root = copy.deepcopy(saved.root)
            saved.names = saved.names.copy()
            before[0][session.active] = saved
        old_panes = set(attachment.applications)
        cwd = None
        try:
            editing = message.get("op") == "edit"
            if message.get("op") in ("split", "window_new", "edit") and session.current is not None:
                source = message.get("pane", session.current.focus) if message["op"] != "window_new" else session.current.focus
                session.current.target({"pane": source})
                if editing and not isinstance(attachment.applications[source], Terminal):
                    raise CommandError("pane is not a terminal")
                cwd = attachment.applications[source].directory()
            session.apply(message)
            materialize(attachment, trace_id, cwd, editing)
        except OSError as error:
            session.windows, session.active, session.previous, session.width, session.height = before
            for window in session.windows.values():
                window.width, window.height = session.width, session.height
            for pane in attachment.applications.keys() - old_panes:
                retire(attachment.applications.pop(pane))
            raise CommandError(f"terminal creation failed: {error}") from error
        finally:
            if cwd is not None:
                os.close(cwd)
        attachment.present(trace_id)
        return attachment.snapshot()

    async def handle(reader, writer):
        nonlocal shell, editor
        task = asyncio.current_task()
        clients.add(task)
        attachment = None
        attachment_key = None
        terminal_attachment = None
        terminal_pane = None
        history_owner = None
        history_terminal = None
        previous_session = None
        try:
            while frame := await reader.readline():
                received_ns = time.monotonic_ns() if trace.enabled else None
                if not frame.endswith(b"\n"):
                    break
                detach = False
                trace_id = None
                operation = None
                try:
                    message = json.loads(frame)
                    if not isinstance(message, dict):
                        raise CommandError("request must be an object")
                    try:
                        trace_id = take_id(message)
                    except ValueError as error:
                        raise CommandError(str(error)) from error
                    version = message.pop("version", None)
                    protocol = message.pop("protocol", None)
                    if type(protocol) is not int or protocol != PROTOCOL_VERSION:
                        raise CommandError(f"protocol mismatch: client {protocol!r} ({version}), server {PROTOCOL_VERSION} ({__version__}); exact protocol match required")
                    operation = message.get("op")
                    if operation == "command":
                        if set(message) != {"op", "text"} or not isinstance(message["text"], str):
                            raise CommandError("command requires text")
                        message = parse(message["text"])
                        if message is None:
                            raise CommandError("empty command")
                        operation = message["op"]
                    trace.emit("request_received", at_ns=received_ns, trace_id=trace_id,
                               op=operation if isinstance(operation, str) and operation in OPERATIONS else "invalid")
                    if history_owner is not None and operation != "history":
                        raise CommandError("history connections are read-only")
                    if operation == "hello":
                        if set(message) != {"op"}:
                            raise CommandError("unexpected hello fields")
                        reply = {"ok": True, "protocol": PROTOCOL_VERSION, "version": __version__, "incarnation": incarnation}
                    elif operation == "help":
                        if set(message) != {"op"}:
                            raise CommandError("unexpected help fields")
                        reply = {"ok": True, "help": HELP}
                    elif operation == "list":
                        if set(message) != {"op"}:
                            raise CommandError("unexpected request fields")
                        reply = {"ok": True, "sessions": [a.roster() for a in sessions.values()]}
                    elif operation == "list_panes":
                        if set(message) - {"op", "session"}:
                            raise CommandError("unexpected request fields")
                        owners = sessions.values()
                        if "session" in message:
                            owner = sessions.get(integer(message["session"], "session"))
                            if owner is None:
                                raise CommandError("select an existing session")
                            owners = [owner]
                        reply = {"ok": True, "panes": [p for a in owners for p in a.list_panes()]}
                    elif operation == "reload":
                        if set(message) != {"op"}:
                            raise CommandError("unexpected reload fields")
                        settings = load_server(config)
                        settings.update(overrides or {})
                        shell, editor = settings["shell"], settings["editor"]
                        reply = {"ok": True, "reloaded": True}
                    elif operation in ("arrangement", "arrangement_apply"):
                        if operation == "arrangement":
                            if set(message) != {"op"}:
                                raise CommandError("unexpected arrangement fields")
                            structure = arrangement_snapshot({i: a.session for i, a in sessions.items()})
                        else:
                            required = {"op", "base", "arrangement"}
                            if set(message) - (required | {"width", "height"}) or not required <= set(message):
                                raise CommandError("arrangement apply requires base and arrangement")
                            viewport = None
                            if "width" in message or "height" in message:
                                width, height = integer(message.get("width"), "width"), integer(message.get("height"), "height")
                                if width < 1 or height < 1:
                                    raise CommandError("viewport dimensions must be positive")
                                viewport = width, height
                            structure = arrange(message["base"], message["arrangement"], viewport, attachment, trace_id)
                        reply = {"ok": True, "arrangement": structure}
                        if attachment is not None:
                            reply["state"] = attachment.snapshot()
                    elif operation in ("terminal", "terminal_size", "history"):
                        expected = {"op", "key", "pane"}
                        if operation == "history":
                            expected |= {"read"}
                        if operation == "terminal_size":
                            expected |= {"columns", "rows"}
                        if set(message) != expected:
                            raise CommandError("unexpected terminal request fields")
                        key = message["key"]
                        if not isinstance(key, str) or key not in attachments:
                            raise CommandError("unknown attachment key")
                        owner = attachments[key]
                        pane = integer(message["pane"], "pane")
                        terminal = owner.applications.get(pane)
                        if not isinstance(terminal, Terminal):
                            raise CommandError("unknown terminal pane")
                        if operation == "history":
                            if history_owner is not None and history_owner is not owner:
                                raise CommandError("history stream belongs to another attachment")
                            if history_terminal is not None and history_terminal is not terminal:
                                raise CommandError("history stream belongs to another pane")
                            history_terminal = terminal
                            history_owner = owner
                            owner.history_clients[task] = pane
                            page = await terminal.history(task, message["read"])
                            if attachments.get(key) is not owner or owner.applications.get(pane) is not terminal:
                                raise CommandError("attachment expired")
                            reply = {"ok": True, "incarnation": incarnation, **page}
                        elif operation == "terminal_size":
                            columns = integer(message["columns"], "columns")
                            rows = integer(message["rows"], "rows")
                            if not 1 <= columns <= 65535 or not 1 <= rows <= 65535:
                                raise CommandError("terminal dimensions must fit positive winsize fields")
                            await terminal.resize(columns, rows)
                            trace.emit("terminal_resized", trace_id=trace_id, pane=pane,
                                       columns=columns, rows=rows)
                            reply = {"ok": True}
                        else:
                            if terminal.connection is not None or attachment is not None:
                                raise CommandError("terminal requires a separate unused connection")
                            terminal_attachment, terminal_pane = owner, pane
                            terminal.connection = task
                            reply = {"ok": True}
                            if trace_id is not None:
                                reply["_trace"] = trace_id
                            trace.emit("decision_complete", trace_id=trace_id, op=operation, ok=True)
                            trace.emit("reply_queued", trace_id=trace_id, op=operation)
                            try:
                                await terminal.bridge(reader, writer, reply)
                            except OSError:
                                pass
                            break
                    elif operation == "editor":
                        if set(message) != {"op", "key", "pane"}:
                            raise CommandError("unexpected editor request fields")
                        key = message["key"]
                        if not isinstance(key, str) or key not in attachments or attachment is not None:
                            raise CommandError("editor requires a separate connection with a known attachment key")
                        leaf = attachments[key].applications.get(integer(message["pane"], "pane"))
                        if not isinstance(leaf, Editor):
                            raise CommandError("unknown editor pane")
                        reply = {"ok": True}
                        if trace_id is not None:
                            reply["_trace"] = trace_id
                        try:
                            await leaf.bridge(reader, writer, reply)
                        except OSError as error:
                            send(writer, {"ok": False, "error": str(error)})
                        break
                    elif operation == "create":
                        if set(message) - {"op", "width", "height", "name"} or not {"width", "height"} <= set(message):
                            raise CommandError("create requires width and height")
                        owner = create(message["width"], message["height"], trace_id, message.get("name"))
                        reply = {"ok": True, "state": owner.snapshot()}
                    elif operation in ("capture", "clear_history"):
                        allowed = {"op", "session", "pane"} | ({"history"} if operation == "capture" else set())
                        if set(message) - allowed:
                            raise CommandError("unexpected pane command fields")
                        owner = sessions.get(integer(message["session"], "session")) if "session" in message else attachment
                        if owner is None:
                            raise CommandError("select an existing session")
                        if "pane" in message:
                            pane = integer(message["pane"], "pane")
                        elif owner.session.current is not None:
                            pane = owner.session.current.focus
                        else:
                            raise CommandError("session has no panes")
                        terminal = owner.applications.get(pane)
                        if not isinstance(terminal, Terminal):
                            raise CommandError("unknown terminal pane")
                        if operation == "capture":
                            history = integer(message.get("history", 0), "history")
                            if not 0 <= history <= 10000:
                                raise CommandError("history must be between 0 and 10000 rows")
                            reply = {"ok": True, "text": await terminal.capture(history)}
                        else:
                            await terminal.clear_history()
                            reply = {"ok": True, "cleared": pane}
                    elif operation == "attach":
                        if attachment is not None:
                            raise CommandError("connection already attached")
                        if set(message) - {"op", "session", "width", "height", "events"} or not {"width", "height"} <= set(message):
                            raise CommandError("attach requires width and height")
                        events = message.get("events", False)
                        if type(events) is not bool:
                            raise CommandError("events must be boolean")
                        if "session" in message:
                            identity = integer(message["session"], "session")
                            owner = sessions.get(identity)
                            if owner is None:
                                raise CommandError("unknown session")
                            if owner.writer is not None:
                                raise CommandError("session already has an active attachment")
                            owner.session.viewport(message["width"], message["height"])
                        else:
                            owner = create(message["width"], message["height"], trace_id)
                        attachment = owner
                        attachment_key = bind(attachment, writer, events)
                        reply = {"ok": True, "key": attachment_key, "state": attachment.snapshot()}
                    elif operation == "destroy":
                        if set(message) - {"op", "session", "if_empty", "select_next"}:
                            raise CommandError("unexpected destroy fields")
                        if_empty = message.get("if_empty", False)
                        if type(if_empty) is not bool:
                            raise CommandError("if_empty must be boolean")
                        select_next = message.get("select_next", False)
                        if type(select_next) is not bool:
                            raise CommandError("select_next must be boolean")
                        identity = integer(message.get("session", attachment.session.identity if attachment else None), "session")
                        owner = sessions.get(identity)
                        if owner is None:
                            raise CommandError("unknown session")
                        if if_empty and owner.applications:
                            raise CommandError("session is not empty")
                        if select_next and attachment is not owner:
                            raise CommandError("select_next requires destroying the attached session")
                        candidates = [sessions.get(previous_session), *sorted(sessions.values(), key=lambda a: a.session.identity, reverse=True)]
                        successor = next((a for a in candidates if a is not None
                                          if a is not owner and a.writer is None), None) if select_next else None
                        if successor is not None:
                            successor.session.viewport(owner.session.width, owner.session.height)
                        events = owner.events
                        active_writer = owner.writer
                        release(owner, owner.key)
                        sessions.pop(identity)
                        owner.close()
                        if active_writer is not None and active_writer is not writer:
                            send(active_writer, {"event": "destroyed", "session": identity})
                            active_writer.close()
                        if attachment is owner:
                            attachment = None
                            detach = successor is None
                        if previous_session == identity or (successor is not None and previous_session == successor.session.identity):
                            previous_session = None
                        reply = {"ok": True, "destroyed": identity}
                        if successor is not None:
                            attachment = successor
                            attachment_key = bind(attachment, writer, events)
                            reply.update(key=attachment_key, state=attachment.snapshot())
                    elif attachment is None:
                        raise CommandError("attach before sending window commands")
                    elif operation in ("session_select", "session_new", "session_last"):
                        allowed = {"op", "session"} if operation == "session_select" else {"op", "name"} if operation == "session_new" else {"op"}
                        if set(message) - allowed or (operation == "session_select" and "session" not in message):
                            raise CommandError("unexpected session fields")
                        if operation == "session_new":
                            owner = create(attachment.session.width, attachment.session.height, trace_id, message.get("name"))
                        else:
                            identity = previous_session if operation == "session_last" else integer(message["session"], "session")
                            owner = sessions.get(identity)
                            if owner is None:
                                raise CommandError("no previous session" if operation == "session_last" else "unknown session")
                            if owner.writer is not None and owner is not attachment:
                                raise CommandError("session already has an active attachment")
                            owner.session.viewport(attachment.session.width, attachment.session.height)
                        if owner is not attachment:
                            events = attachment.events
                            previous_session = attachment.session.identity
                            release(attachment, attachment_key)
                            attachment = owner
                            attachment_key = bind(owner, writer, events)
                        reply = {"ok": True, "key": attachment_key, "state": attachment.snapshot()}
                    elif operation == "detach":
                        if set(message) != {"op"}:
                            raise CommandError("unexpected request fields")
                        identity = attachment.session.identity
                        release(attachment, attachment_key)
                        attachment = None
                        detach = True
                        reply = {"ok": True, "detached": identity}
                    else:
                        if operation == "view_retry":
                            if set(message) - {"op", "pane"}:
                                raise CommandError("unexpected view retry fields")
                            if attachment.session.current is None:
                                raise CommandError("session has no panes")
                            pane = message.get("pane", attachment.session.current.focus)
                            attachment.session.current.target({"pane": pane})
                            reply = {"ok": True, "retry_view": pane, "state": attachment.snapshot()}
                        elif operation == "surface_gone":
                            if set(message) != {"op", "pane"}:
                                raise CommandError("unexpected surface event fields")
                            pane = integer(message["pane"], "pane")
                            reap()
                            reply = {"ok": True, "state": attachment.snapshot()}
                        else:
                            reply = {"ok": True, "state": apply(attachment, message, trace_id)}
                except (ValueError, OSError, UnicodeDecodeError) as error:
                    reply = {"ok": False, "error": str(error)}
                    if attachment is not None and attachment.session.identity in sessions:
                        reply["state"] = attachment.snapshot()
                if trace_id is not None:
                    reply["_trace"] = trace_id
                trace.emit("decision_complete", trace_id=trace_id, ok=reply["ok"],
                           panes=sum(len(w["panes"]) for w in reply.get("state", {}).get("windows", [])))
                send(writer, reply)
                trace.emit("reply_queued", trace_id=trace_id)
                await writer.drain()
                if detach:
                    break
        except (ConnectionError, ValueError):
            pass
        finally:
            if history_owner is not None:
                history_owner.history_clients.pop(task, None)
                try:
                    await history_terminal.release_history(task)
                except OSError:
                    pass
            if terminal_attachment is not None:
                terminal = terminal_attachment.applications.get(terminal_pane)
                if terminal is not None:
                    if terminal.connection is task:
                        terminal.disconnect()
            if attachment is not None:
                release(attachment, attachment_key)
            clients.discard(task)
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as bound:
        bound.bind(path)
        listener = None
        try:
            os.chmod(path, 0o600)
            editors = tempfile.mkdtemp(prefix=".editors-", dir=os.path.dirname(os.path.abspath(path)))
            bound.setblocking(False)
            listener = await asyncio.start_unix_server(handle, sock=bound, cleanup_socket=False)
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(signum, stop.set)
            loop.add_signal_handler(signal.SIGCHLD, reap)
            print(f"amux {__version__} server: {path}", file=sys.stderr, flush=True)
            await stop.wait()
        finally:
            if listener is not None:
                listener.close()
                listener.close_clients()
            for owner in list(sessions.values()):
                release(owner, owner.key)
                owner.close()
            sessions.clear()
            pending = list(clients)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if listener is not None:
                await listener.wait_closed()
            await asyncio.gather(*list(closing), return_exceptions=True)
            for pid in list(children):
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
            Path(path).unlink()
            if editors is not None:
                shutil.rmtree(editors, ignore_errors=True)


def run(path, shell, editor=("nvim",), *, config=None, overrides=None):
    asyncio.run(serve(path, shell, editor, config=config, overrides=overrides))
