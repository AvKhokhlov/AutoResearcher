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


def list_sessions(directory, limit=40):
    directory = str(Path(directory).expanduser().resolve())
    con = _connect()
    if con is None:
        return []
    try:
        rows = con.execute(
            """
            SELECT id, title, directory, time_created, time_updated
            FROM session
            WHERE directory = ?
            ORDER BY COALESCE(NULLIF(time_created, 0), NULLIF(time_updated, 0), 0) DESC,
                     time_updated DESC, id DESC
            LIMIT ?
            """,
            (directory, int(limit)),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    sessions = []
    for session_id, title, _directory, created, updated in rows:
        sessions.append(
            {
                "id": session_id,
                "title": title or session_id,
                "created": created,
                "updated": updated,
            }
        )
    return sessions


def load_session_messages(session_id):
    if not session_id:
        return []
    con = _connect()
    if con is None:
        return []
    try:
        message_rows = con.execute(
            """
            SELECT id, data, time_created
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
    for message_id, raw, created in part_rows:
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        parts_by_message.setdefault(message_id, []).append(data)

    messages = []
    for message_id, raw, created in message_rows:
        try:
            info = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        role = info.get("role") or "assistant"
        texts = []
        reasoning = []
        tools = []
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
                tool = part.get("tool") or "tool"
                status = state.get("status") or ""
                label = f"{tool}{': ' + title if title else ''}"
                tools.append(label + (f" [{status}]" if status else ""))
        messages.append(
            {
                "id": message_id,
                "role": role,
                "created": created,
                "text": "\n\n".join(texts),
                "reasoning": "\n\n".join(reasoning),
                "tools": tools,
            }
        )
    return messages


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
    timeout=600,
    auto_approve=False,
    on_event=None,
):
    binary = shutil.which("opencode")
    if not binary:
        return {"ok": False, "error": "opencode binary not found on PATH", "text": ""}
    directory = str(Path(directory or Path.cwd()).expanduser().resolve())
    cmd = [binary, "run", "--format", "json", "--thinking", "--dir", directory]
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
                label = f"{tool}{': ' + title if title else ''}"
                tools.append(label + (f" [{status}]" if status else ""))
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
            "session_id": resolved_session,
            "stderr": stderr,
        }
    if exit_code != 0 and not errors:
        errors.append(stderr or f"opencode exited with code {exit_code}")
    if errors and not texts:
        return {
            "ok": False,
            "error": "\n".join(errors),
            "text": "",
            "reasoning": "\n\n".join(reasoning).strip(),
            "tools": tools,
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
