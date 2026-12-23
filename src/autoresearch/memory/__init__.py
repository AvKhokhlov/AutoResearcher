import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..config import Settings

TASK_STATUSES = {"todo", "in_progress", "done", "cancelled"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_path(settings: Settings, rel_path: str) -> Path:
    memory_root = settings.memory_dir.resolve()
    path = (memory_root / rel_path).resolve()
    if path != memory_root and memory_root not in path.parents:
        raise ValueError(f"Memory path escapes memory directory: {rel_path!r}")
    return path


def list_memory(settings: Settings) -> list[str]:
    settings.ensure_dirs()
    root = settings.memory_dir
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and p.name != "tasks.json"
    )


def read_memory(settings: Settings, path: str = "RESEARCH_STATE.md") -> str:
    settings.ensure_dirs()
    file_path = _safe_path(settings, path)
    if not file_path.exists():
        return ""
    return file_path.read_text(encoding="utf-8")


def write_memory(settings: Settings, path: str, content: str) -> str:
    settings.ensure_dirs()
    file_path = _safe_path(settings, path)
    if file_path.suffix.lower() not in {".md", ".txt", ".json"}:
        raise ValueError("Memory files must use .md, .txt or .json")
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = file_path.with_name(file_path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, file_path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return str(file_path)


def _tasks_path(settings: Settings) -> Path:
    settings.ensure_dirs()
    return settings.memory_dir / "tasks.json"


def _load_tasks(settings: Settings) -> list[dict]:
    path = _tasks_path(settings)
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8") or "[]")


def _save_tasks(settings: Settings, tasks: list[dict]) -> None:
    path = _tasks_path(settings)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(tasks, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def add_task(
    settings: Settings,
    title: str,
    details: str = "",
    experiment_id: str | None = None,
) -> dict:
    tasks = _load_tasks(settings)
    task = {
        "id": "task_" + uuid.uuid4().hex[:8],
        "title": title,
        "details": details,
        "status": "todo",
        "experiment_id": experiment_id,
        "created_at": _now(),
        "updated_at": _now(),
    }
    tasks.append(task)
    _save_tasks(settings, tasks)
    return task


def list_tasks(settings: Settings, status: str | None = None) -> list[dict]:
    tasks = _load_tasks(settings)
    if status:
        tasks = [t for t in tasks if t.get("status") == status]
    return tasks


def update_task(
    settings: Settings,
    task_id: str,
    status: str | None = None,
    title: str | None = None,
    details: str | None = None,
) -> dict:
    if status is not None and status not in TASK_STATUSES:
        raise ValueError(f"status must be one of {sorted(TASK_STATUSES)}")
    tasks = _load_tasks(settings)
    for task in tasks:
        if task["id"] == task_id:
            if status is not None:
                task["status"] = status
            if title is not None:
                task["title"] = title
            if details is not None:
                task["details"] = details
            task["updated_at"] = _now()
            _save_tasks(settings, tasks)
            return task
    raise KeyError(f"Task not found: {task_id}")


def get_research_context(
    settings: Settings, experiment_id: str | None = None, max_chars: int = 15000
) -> str:
    settings.ensure_dirs()
    max_chars = max(0, int(max_chars))
    separator = "\n"

    def block_for(rel: str) -> str:
        content = read_memory(settings, rel).strip()
        if not content:
            return ""
        return f"## {rel}\n\n{content}\n"

    def add_block(parts: list[str], block: str) -> bool:
        if not block:
            return True
        extra = len(separator) if parts else 0
        used = len(separator.join(parts))
        available = max_chars - used - extra
        if available <= 0:
            return False
        if len(block) <= available:
            parts.append(block)
            return True
        piece = block[:available]
        if piece.strip():
            parts.append(piece)
        return False

    parts: list[str] = []
    state_block = block_for("RESEARCH_STATE.md")
    experiment_block = block_for(f"experiments/{experiment_id}.md") if experiment_id else ""
    open_tasks = [
        task
        for task in list_tasks(settings)
        if task.get("status") not in {"done", "cancelled"}
    ]
    task_block = ""
    if open_tasks:
        lines = ["## Open tasks"]
        for task in open_tasks:
            suffix = (
                f" (experiment: {task['experiment_id']})"
                if task.get("experiment_id")
                else ""
            )
            lines.append(f"- [{task['status']}] {task['id']}: {task['title']}{suffix}")
        task_block = "\n".join(lines) + "\n"
    priority_blocks = [block for block in (task_block, experiment_block) if block]
    reserve_len = len(separator.join(priority_blocks)) if priority_blocks else 0

    if state_block:
        if priority_blocks:
            state_available = max_chars - reserve_len - len(separator)
            if state_available > 0:
                parts.append(
                    state_block
                    if len(state_block) <= state_available
                    else state_block[:state_available]
                )
        else:
            add_block(parts, state_block)

    for block in priority_blocks:
        if not add_block(parts, block):
            break

    knowledge_dir = settings.memory_dir / "knowledge"
    if knowledge_dir.exists():
        for path in sorted(knowledge_dir.rglob("*.md")):
            rel = path.relative_to(settings.memory_dir).as_posix()
            if not add_block(parts, block_for(rel)):
                break

    result = separator.join(parts).strip()
    if not result:
        result = "(no research memory yet)"
    return result[:max_chars]
