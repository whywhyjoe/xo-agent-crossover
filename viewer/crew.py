"""Scoped crew companion routes for the shared XO viewer.

Ledger endpoints remain in server.py. This module is the only viewer HTTP
boundary allowed to submit room commands; it never writes room state directly.
"""

from __future__ import annotations

import hmac
import importlib
import json
import re
import secrets
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, unquote

from xo import paths

TOKEN = secrets.token_urlsafe(32)
TOKEN_PLACEHOLDER = "__XO_CREW_TOKEN__"
TOKEN_HEADER = "X-XO-Crew-Token"
BODY_CAP = 16_384
TEXT_CAP = 512_000
HERE = Path(__file__).resolve().parent.parent / "alpha" / "room"
LOGOS = Path(__file__).resolve().parent / "logos"
_NAV_LOCK = threading.Lock()
_NAV = {"epoch": secrets.token_hex(16), "seq": 0, "name": None}


def available() -> bool:
    """The crew is optional: a tree without alpha/room (the public release)
    still serves the ledger, and every crew route answers as absent."""
    return (HERE / "room.py").is_file()


def _absent(handler, parts: list[str], *, listing: bool = True) -> bool:
    """Answer a crew route when the crew isn't installed. The page reads
    `available: false` from GET /api/crew and hides the Rooms tab."""
    if listing and parts == ["api", "crew"]:
        handler._json({"rooms": [], "available": False})
        return True
    if parts[:2] == ["api", "crew"] or parts[:1] == ["crew"]:
        _refuse(handler, 404, "crew not installed")
        return True
    return False


def _modules():
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))  # room.py retains standalone absolute imports
    room = importlib.import_module("room")
    control = importlib.import_module("control")
    sessions = importlib.import_module("sessions")
    return control, room, sessions


def _name(raw: str) -> str | None:
    name = unquote(raw)
    if name != raw and ("/" in name or "\\" in name):
        return None
    try:
        paths.safe_component(name, "crew name")
    except ValueError:
        return None
    return name if len(name) <= 80 else None


def _room(raw: str) -> Path | None:
    name = _name(raw)
    if name is None:
        return None
    root = paths.xo_home() / "rooms"
    candidate = root / name
    try:
        if candidate.resolve().parent != root.resolve() or not (candidate / "config.json").is_file():
            return None
    except OSError:
        return None
    return candidate


def _snapshot(room_path: Path, port: int) -> dict:
    _, room, sessions = _modules()
    cfg = room.load_cfg(room_path)
    base = f"http://127.0.0.1:{port}/#/p/"
    # The room owns its ledger project key. Its path does not depend on the
    # mutable display title.
    key = paths.key_for(paths.repo_root(room_path) or room_path)
    result = room.room_snapshot(room_path, cfg, base + key + "/t/")
    result["service"] = sessions.health(room_path)
    return result


def _html(handler, filename: str, token: bool = False) -> None:
    body = (HERE / filename).read_bytes()
    if token:
        body = body.replace(TOKEN_PLACEHOLDER.encode("ascii"), TOKEN.encode("ascii"), 1)
    handler._send(200, body, "text/html; charset=utf-8")


def _document(handler, room_path: Path, query: str, kind: str) -> None:
    _, room, _ = _modules()
    if kind == "changes.md":
        try:
            text = room.changes_md(room_path, room.load_cfg(room_path))
        except (OSError, ValueError, IndexError):
            handler._error(404, "changes unavailable for this workspace")
            return
        handler._send(200, text[:TEXT_CAP].encode("utf-8"), "text/plain; charset=utf-8")
        return
    rel = parse_qs(query).get("path", [""])[0]
    if not rel or len(rel) > 1000:
        handler._error(400, "a document path is required")
        return
    if not _plain_path(rel):
        handler._error(404, "document unavailable")
        return
    try:
        state = importlib.import_module("control").view(room_path)
        workspace = state.get("workspace", {})
        roots = [Path(workspace["path"])] if workspace.get("path") else [room.work_dir(room_path)]
        roots += [Path(value) for p in workspace.get("references", [])
                  if (value := p if isinstance(p, str) else p.get("path", "") if isinstance(p, dict) else "")]
        found = None
        for root in roots:
            try:
                base = root.resolve(strict=True)
                candidate = (Path(rel) if Path(rel).is_absolute() else base / rel).resolve(strict=True)
                if candidate.is_relative_to(base) and candidate.is_file():
                    found = candidate
                    break
            except OSError:
                continue
        if found is None or found.stat().st_size > TEXT_CAP:
            handler._error(404, "document unavailable or too large")
            return
        body = found.read_bytes()
    except (OSError, ValueError, KeyError):
        handler._error(404, "document unavailable")
        return
    handler._send(200, body, "text/plain; charset=utf-8")


def get(handler, url, parts: list[str]) -> bool:
    """Return True only for the exact routes owned by this adapter."""
    if not available():
        return _absent(handler, parts)
    if parts == ["api", "crew"]:
        _, _, sessions = _modules()
        handler._json({"rooms": sessions.discover(), "available": True})
        return True
    if parts == ["api", "crew", "navigation"]:
        with _NAV_LOCK:
            handler._json(dict(_NAV))
        return True
    if parts == ["api", "crew", "create"]:
        handler._error(405, "POST only")
        return True
    if len(parts) == 4 and parts[:2] == ["api", "crew"] and parts[3] in {"snapshot", "control", "attendance", "changes", "open", "utility"}:
        room_path = _room(parts[2])
        if room_path is None:
            handler._error(404, "crew not found")
        elif parts[3] == "snapshot":
            handler._json(_snapshot(room_path, handler.server.server_address[1]))
        elif parts[3] == "changes":
            _modules()  # establish standalone room module imports before snapshot import
            snapshot = importlib.import_module("snapshot")
            cursor = parse_qs(url.query).get("cursor", [None])[0]
            if cursor is not None and len(cursor) > 120:
                handler._error(400, "cursor too long")
            else:
                handler._json(snapshot.changes(room_path, cursor))
        else:
            handler._error(405, "POST only")
        return True
    if len(parts) >= 2 and parts[0] == "crew":
        room_path = _room(parts[1])
        if room_path is None:
            handler._error(404, "crew not found")
            return True
        rest = parts[2:]
        if rest == []:
            handler.send_response(302)
            handler.send_header("Location", f"/crew/{parts[1]}/chat")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        elif rest == ["chat"]:
            _html(handler, "chat.html", token=True)
        elif rest == ["doc"]:
            _html(handler, "doc.html")
        elif rest == ["raw"] or rest == ["changes.md"]:
            _document(handler, room_path, url.query, rest[0])
        elif len(rest) == 2 and rest[0] == "logos" and re.fullmatch(r"[a-z]+\.svg", rest[1]):
            path = LOGOS / rest[1]
            if path.is_file():
                handler._send(200, path.read_bytes(), "image/svg+xml")
            else:
                handler._error(404, "logo not found")
        else:
            handler._error(404, "not found")
        return True
    return False


def _plain_path(rel: str) -> bool:
    r"""Refuse, as a string and before any filesystem call, paths that would
    make Windows reach out: UNC and device paths (\\host\share, //host,
    \\?\, \\.\) open a network or device handle the moment they are
    resolved, which can hand the user's NTLM hash to whatever host a web
    page names. Drive-relative (C:foo) and NUL-bearing paths go too."""
    if "\0" in rel:
        return False
    if rel[:2].replace("/", "\\") == "\\\\":
        return False
    if len(rel) >= 2 and rel[1] == ":" and (len(rel) == 2 or rel[2] not in "\\/"):
        return False
    return True


def _forbidden(handler, message: str) -> None:
    _refuse(handler, 403, message)


def _refuse(handler, code: int, message: str) -> None:
    # Closing with unread POST bytes can reset the socket on Windows before
    # the client receives its 403. Discard only a bounded, already-refused body;
    # never parse it or let a slow sender hold the handler indefinitely.
    try:
        size = int(handler.headers.get("Content-Length") or "0")
    except ValueError:
        size = 0
    if 0 < size <= BODY_CAP:
        previous = handler.connection.gettimeout()
        try:
            handler.connection.settimeout(1)
            handler.rfile.read(size)
        except OSError:
            pass
        finally:
            handler.connection.settimeout(previous)
    handler._error(code, message)


def _authorized(handler) -> bool:
    origin = handler.headers.get("Origin", "").rstrip("/")
    if origin not in handler._own_origins():
        _forbidden(handler, "origin refused")
        return False
    supplied = handler.headers.get(TOKEN_HEADER, "")
    if not hmac.compare_digest(supplied.encode("utf-8"), TOKEN.encode("ascii")):
        _forbidden(handler, "token refused")
        return False
    return True


def _body(handler) -> dict | None:
    content_type = (handler.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    try:
        size = int(handler.headers.get("Content-Length") or "0")
    except ValueError:
        size = -1
    if content_type != "application/json" or size < 1 or size > BODY_CAP:
        _refuse(handler, 400, "expected a small JSON body")
        return None
    try:
        data = json.loads(handler.rfile.read(size).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        handler._error(400, "malformed JSON")
        return None
    if not isinstance(data, dict):
        handler._error(400, "body must be an object")
        return None
    return data


def post(handler, url) -> bool:
    parts = [p for p in url.path.split("/") if p]
    if not available():
        return _absent(handler, parts, listing=False)
    if parts == ["api", "crew", "create"]:
        if not _authorized(handler):
            return True
        body = _body(handler)
        if body is None:
            return True
        if (set(body) - {"name", "id"} or not isinstance(body.get("name"), str)
                or _name(body["name"]) != body["name"]
                or ("id" in body and (not isinstance(body["id"], str)
                    or not re.fullmatch(r"[0-9a-f]{32}", body["id"])))):
            handler._error(400, "invalid crew name")
            return True
        _, _, sessions = _modules()
        try:
            room_path = sessions.create(body["name"], command_id=body.get("id"))
        except ValueError as exc:
            handler._error(409, str(exc))
            return True
        handler._json({"name": room_path.name, "status": "created"}, 201)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "crew"] and parts[3] in {"control", "attendance", "open", "utility"}:
        if not _authorized(handler):
            return True
        room_path = _room(parts[2])
        if room_path is None:
            _refuse(handler, 404, "crew not found")
            return True
        body = _body(handler)
        if body is None:
            return True
        control, _, sessions = _modules()
        if parts[3] == "open":
            if body != {}:
                handler._error(400, "open takes no arguments")
            else:
                with _NAV_LOCK:
                    _NAV["seq"] += 1
                    _NAV["name"] = room_path.name
                    handler._json(dict(_NAV))
            return True
        if parts[3] == "utility":
            if set(body) != {"action"} or body["action"] not in {"terminal", "editor"}:
                handler._error(400, "unknown utility")
            else:
                _, room, _ = _modules()
                handler._json({"message": room.utility(room_path, body["action"])})
            return True
        if parts[3] == "attendance":
            if body != {"visible": True}:
                handler._error(400, "selected visible tab required")
            else:
                sessions.attend(room_path)
                handler._json({"status": "attended"})
            return True
        if set(body) - {"id", "type", "args", "actor", "expected_revision"} or not isinstance(body.get("id"), str) or not re.fullmatch(r"[0-9a-f]{32}", body["id"]):
            handler._error(400, "invalid command")
            return True
        if body.get("actor", "human") != "human" or not isinstance(body.get("type"), str) or not isinstance(body.get("args", {}), dict):
            handler._error(400, "invalid command")
            return True
        if "expected_revision" in body and (type(body["expected_revision"]) is not int or body["expected_revision"] < 0):
            handler._error(400, "invalid revision")
            return True
        command = {**body, "actor": "human"}
        if command["type"] in {"start", "recover"}:
            if command.get("args", {}) != {}:
                handler._error(400, "service action takes no arguments")
                return True
            result = sessions.start(room_path)
        else:
            result = control.submit(room_path, command, local_human=True)
        handler._json(result)
        return True
    return False
