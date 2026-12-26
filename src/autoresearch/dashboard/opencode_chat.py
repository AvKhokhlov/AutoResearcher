import json
import os
import shutil
import sqlite3
import subprocess
import threading
from pathlib import Path


def opencode_db_path():
    override = os.environ.get("AUTORESEARCH_OPENCODE_DB")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "opencode" / "opencode.db"


def _connect():
    path = opencode_db_path()
    if not path.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return None


def load_session_registry(path):
    registry_path = Path(path)
    if not registry_path.is_file():
        return set()
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if isinstance(data, dict):
        items = data.get("sessions") or data.get("ids") or []
    elif isinstance(data, list):
        items = data
    else:
        items = []
    return {str(item) for item in items if isinstance(item, str) and item}


def register_session(path, session_id):
    if not session_id:
        return
    registry_path = Path(path)
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    ids = load_session_registry(registry_path)
    if session_id in ids:
        return
    ids.add(session_id)
    payload = {"sessions": sorted(ids)}
    tmp = registry_path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, registry_path)


def _table_names(con):
    try:
        rows = con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {row[0] for row in rows}


def list_sessions(directory, limit=40, allowed_ids=None):
    directory = str(Path(directory).expanduser().resolve())
    if allowed_ids is not None and not allowed_ids:
        return []
    con = _connect()
    if con is None:
        return []
    try:
        tables = _table_names(con)
        if "session_v2" in tables:
            table = "session_v2"
        elif "session" in tables:
            table = "session"
        else:
            return []
        rows = con.execute(
            f"""
            SELECT id, title, directory, time_created, time_updated
            FROM {table}
            WHERE directory = ?
            ORDER BY COALESCE(NULLIF(time_updated, 0), NULLIF(time_created, 0), 0) DESC,
                     time_created DESC, id DESC
            LIMIT ?
            """,
            (directory, max(int(limit), 500)),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    allowed = set(allowed_ids) if allowed_ids is not None else None
    sessions = []
    for session_id, title, _directory, created, updated in rows:
        if allowed is not None and session_id not in allowed:
            continue
        sessions.append(
            {
                "id": session_id,
                "title": title or session_id,
                "created": created,
                "updated": updated,
            }
        )
        if len(sessions) >= int(limit):
            break
    return sessions


def load_session_messages(session_id):
    if not session_id:
        return []
    con = _connect()
    if con is None:
        return []
    try:
        tables = _table_names(con)
        v2 = {"session_message", "session_part"} <= tables
        if v2:
            message_rows = con.execute(
                """
                SELECT id, type, data, time_created, time_updated
                FROM session_message
                WHERE session_id = ? AND type IN ('user', 'assistant')
                ORDER BY seq, time_created, id
                """,
                (session_id,),
            ).fetchall()
            part_rows = con.execute(
                """
                SELECT message_id, type, data, ordinal
                FROM session_part
                WHERE session_id = ?
                ORDER BY ordinal, time_created
                """,
                (session_id,),
            ).fetchall()
        else:
            message_rows = con.execute(
                """
                SELECT id, data, time_created, time_updated
                FROM message
                WHERE session_id = ?
                ORDER BY time_created, id
                """,
                (session_id,),
            ).fetchall()
            part_rows = con.execute(
                """
                SELECT message_id, data, time_created
                FROM part
                WHERE session_id = ?
                ORDER BY time_created, id
                """,
                (session_id,),
            ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()

    parts_by_message = {}
    for row in part_rows:
        if v2:
            message_id, part_type, raw, _ordinal = row
        else:
            message_id, raw, _created = row
            part_type = None
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if part_type and not data.get("type"):
            data["type"] = part_type
        parts_by_message.setdefault(message_id, []).append(data)

    messages = []
    for row in message_rows:
        if v2:
            message_id, message_type, raw, created, updated = row
            role_hint = message_type
        else:
            message_id, raw, created, updated = row
            role_hint = None
        try:
            info = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(info, dict):
            continue
        role = role_hint or info.get("role") or "assistant"
        finish = info.get("finish")
        texts = []
        if role == "user" and info.get("text"):
            text = str(info["text"]).strip()
            if text:
                texts.append(text)
        reasoning = []
        tools = []
        tool_details = []
        tool_errors = []
        for part in parts_by_message.get(message_id, []):
            kind = part.get("type")
            if kind == "text":
                text = str(part.get("text") or "").strip()
                if text:
                    texts.append(text)
            elif kind == "reasoning":
                text = str(part.get("text") or "").strip()
                if text:
                    reasoning.append(text)
            elif kind == "tool":
                state = part.get("state") or {}
                title = state.get("title") or ""
                tool = part.get("tool") or part.get("name") or "tool"
                status = state.get("status") or ""
                error = str(state.get("error") or "").strip()
                label = f"{tool}{': ' + title if title else ''}"
                tools.append(label + (f" [{status}]" if status else ""))
                tool_details.append(
                    {
                        "tool": tool,
                        "title": title,
                        "status": status,
                        "error": error,
                    }
                )
                if status == "error" or error:
                    tool_errors.append(f"{tool} failed: {error or 'unknown error'}")
        messages.append(
            {
                "id": message_id,
                "role": role,
                "created": created,
                "updated": updated,
                "finish": finish,
                "in_progress": role == "assistant" and finish is None,
                "text": "\n\n".join(texts),
                "reasoning": "\n\n".join(reasoning),
                "tools": tools,
                "tool_details": tool_details,
                "tool_errors": tool_errors,
            }
        )
    return messages


def session_working(messages):
    if not messages:
        return False
    last = messages[-1]
    if last.get("role") == "user":
        return True
    if last.get("role") != "assistant":
        return False
    finish = last.get("finish")
    if finish is None:
        return True
    if finish == "tool-calls":
        tool_details = last.get("tool_details") or []
        if any(item.get("status") == "running" for item in tool_details):
            return True
        if any(item.get("status") == "error" for item in tool_details):
            return False
        return bool(tool_details) and not last.get("tool_errors")
    return False


def available_models():
    binary = shutil.which("opencode")
    if not binary:
        return []
    try:
        result = subprocess.run(
            [binary, "models"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    models = []
    for line in (result.stdout or "").splitlines():
        value = line.strip()
        if "/" in value and not value.startswith("{"):
            models.append(value)
    return list(dict.fromkeys(models))


def stream_message(
    prompt,
    *,
    session_id=None,
    model=None,
    directory=None,
    env=None,
    timeout=86400,
    auto_approve=False,
    on_event=None,
):
    binary = shutil.which("opencode")
    if not binary:
        return {"ok": False, "error": "opencode binary not found on PATH", "text": ""}
    directory = str(Path(directory or Path.cwd()).expanduser().resolve())
    cmd = [binary, "run", "--format", "json", "--thinking"]
    if model:
        cmd += ["-m", model]
    if session_id:
        cmd += ["--session", session_id]
    if auto_approve:
        cmd += ["--auto"]
    cmd.append(prompt)
    merged_env = os.environ.copy()
    if env:
        merged_env.update({str(k): str(v) for k, v in env.items()})
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=directory,
            env=merged_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        return {"ok": False, "error": f"failed to start opencode: {exc}", "text": ""}

    timed_out = {"value": False}

    def kill_on_timeout():
        timed_out["value"] = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, kill_on_timeout)
    timer.daemon = True
    timer.start()

    resolved_session = session_id
    texts = []
    reasoning = []
    tools = []
    errors = []
    raw_lines = []
    finish_reason = None
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            if not line.startswith("{"):
                raw_lines.append(line)
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                raw_lines.append(line)
                continue
            if event.get("sessionID"):
                resolved_session = event["sessionID"]
            kind = event.get("type")
            part = event.get("part") or {}
            if kind == "text" and part.get("text"):
                texts.append(str(part["text"]))
            elif kind == "reasoning" and part.get("text"):
                reasoning.append(str(part["text"]))
            elif kind == "tool_use":
                state = part.get("state") or {}
                title = state.get("title") or ""
                tool = part.get("tool") or "tool"
                status = state.get("status") or ""
                error = str(state.get("error") or "").strip()
                label = f"{tool}{': ' + title if title else ''}"
                tools.append(label + (f" [{status}]" if status else ""))
                if status == "error" or error:
                    errors.append(f"{tool} failed: {error or 'unknown error'}")
            elif kind == "step_finish":
                finish_reason = part.get("reason") or finish_reason
            elif kind == "error":
                error = event.get("error") or {}
                data = error.get("data") or {}
                errors.append(
                    str(data.get("message") or error.get("name") or "unknown error")
                )
            if on_event is not None:
                try:
                    on_event(event)
                except Exception:
                    pass
        exit_code = proc.wait()
    finally:
        timer.cancel()

    stderr = "\n".join(raw_lines).strip()
    if timed_out["value"]:
        return {
            "ok": False,
            "error": f"opencode run timed out after {timeout} s",
            "text": "\n".join(texts).strip(),
            "reasoning": "\n\n".join(reasoning).strip(),
            "tools": tools,
            "tool_errors": [item for item in errors if " failed:" in item],
            "session_id": resolved_session,
            "stderr": stderr,
        }
    if exit_code != 0 and not errors:
        errors.append(stderr or f"opencode exited with code {exit_code}")
    if not texts and not errors:
        errors.append(
            "OpenCode stopped working without a reply "
            f"(finish reason: {finish_reason or 'unknown'})"
        )
    if errors and not texts:
        return {
            "ok": False,
            "error": "\n".join(errors),
            "text": "",
            "reasoning": "\n\n".join(reasoning).strip(),
            "tools": tools,
            "tool_errors": [item for item in errors if " failed:" in item],
            "session_id": resolved_session,
            "stderr": stderr,
        }
    return {
        "ok": True,
        "text": "\n".join(texts).strip(),
        "reasoning": "\n\n".join(reasoning).strip(),
        "tools": tools,
        "error": "\n".join(errors) if errors else None,
        "session_id": resolved_session,
        "stderr": stderr,
    }


def send_message(*args, **kwargs):
    kwargs.pop("on_event", None)
    return stream_message(*args, **kwargs)
