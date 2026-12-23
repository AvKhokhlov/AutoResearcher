import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import service
from ..config import load_settings
from ..db import Store, now
from .runner import (
    SENSITIVE_ENV_RE,
    _parse_metrics_file,
    _read_json,
    _sanitized_environment,
    _write_json_atomic,
    finalize_run,
)


def _write_heartbeat(path: Path, payload: dict) -> None:
    try:
        _write_json_atomic(path, {**payload, "updated_at": now()})
    except OSError:
        pass


def _terminate_group(pid: int | None) -> None:
    if not pid:
        return
    try:
        os.killpg(int(pid), signal.SIGTERM)
    except OSError:
        return
    time.sleep(0.2)
    try:
        os.killpg(int(pid), signal.SIGKILL)
    except OSError:
        pass


def _final_completion(
    manifest: dict,
    *,
    status: str,
    exit_code: int | None,
    started_at: str | None,
    termination_reason: str | None = None,
    error: str | None = None,
    metrics: dict | None = None,
    env_keys: list[str] | None = None,
) -> dict:
    metadata = dict(manifest.get("metadata") or {})
    metadata.update(
        {
            "source_digest": manifest.get("source_digest"),
            "config_hash": manifest.get("config_hash"),
            "environment_keys": env_keys or [],
        }
    )
    if termination_reason:
        metadata["termination_reason"] = termination_reason
    if error:
        metadata["error"] = error
    if metrics is not None:
        metadata["metrics_status"] = metrics.get("status")
        metadata["metrics_error"] = metrics.get("error")
        metadata["metrics_count"] = len(metrics.get("records") or [])
        metadata["evaluation_complete"] = metrics.get("status") == "ok"
    return {
        "run_id": manifest.get("run_id"),
        "status": status,
        "exit_code": exit_code,
        "started_at": started_at,
        "finished_at": now(),
        "termination_reason": termination_reason,
        "error": error,
        "metrics": metrics,
        "metadata": metadata,
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        sys.stderr.write("usage: autoresearch.worker RUN_ID\n")
        return 2
    run_id = args[0]
    settings = load_settings()
    settings.ensure_dirs()
    store = Store(settings)
    run_dir = settings.runs_dir / run_id
    manifest = _read_json(run_dir / "manifest.json")
    if manifest is None:
        sys.stderr.write(f"manifest not found for run {run_id}\n")
        return 1
    completion_path = Path(manifest["completion_path"])
    heartbeat_path = Path(manifest["heartbeat_path"])
    runtime_path = Path(
        manifest.get("runtime_path") or str(run_dir / "runtime.json")
    )
    cancel_path = Path(manifest.get("cancel_path") or str(run_dir / "cancel"))
    stdout_path = Path(manifest["stdout_path"])
    stderr_path = Path(manifest["stderr_path"])
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        if cancel_path.exists():
            completion = _final_completion(
                manifest,
                status="interrupted",
                exit_code=None,
                started_at=None,
                termination_reason="cancelled",
                metrics={"status": "not_collected", "records": [], "error": None},
            )
            _write_json_atomic(completion_path, completion)
            finalize_run(store, run_id, manifest, completion)
            return 0
        env = _sanitized_environment(manifest.get("env_extra"))
        forbidden_roots = [
            Path(root).resolve()
            for root in manifest.get("forbidden_import_roots") or []
        ]
        if forbidden_roots and env.get("PYTHONPATH"):
            kept = []
            for entry in env["PYTHONPATH"].split(os.pathsep):
                if not entry:
                    continue
                try:
                    resolved_entry = Path(entry).expanduser().resolve()
                except OSError:
                    kept.append(entry)
                    continue
                if any(
                    resolved_entry == root or root in resolved_entry.parents
                    for root in forbidden_roots
                ):
                    continue
                kept.append(entry)
            if kept:
                env["PYTHONPATH"] = os.pathsep.join(kept)
            else:
                env.pop("PYTHONPATH", None)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env_keys = sorted(key for key in env if not SENSITIVE_ENV_RE.search(key))
        stdout_handle = None
        stderr_handle = None
        try:
            stdout_handle = stdout_path.open("wb")
            stderr_handle = stderr_path.open("wb")
            process = subprocess.Popen(
                manifest["argv"],
                cwd=manifest["cwd"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout_handle,
                stderr=stderr_handle,
                start_new_session=True,
            )
        except OSError as exc:
            if stdout_handle is not None:
                stdout_handle.close()
            if stderr_handle is not None:
                stderr_handle.close()
            stdout_path.write_text("", encoding="utf-8")
            stderr_path.write_text(f"spawn error: {exc}\n", encoding="utf-8")
            completion = _final_completion(
                manifest,
                status="failed",
                exit_code=127,
                started_at=None,
                error=f"spawn error: {exc}",
                metrics={"status": "not_collected", "records": [], "error": None},
                env_keys=env_keys,
            )
            _write_json_atomic(completion_path, completion)
            finalize_run(store, run_id, manifest, completion)
            return 0
        started_at = now()
        service.update_run(
            store, run_id, status="running", started_at=started_at
        )
        runtime = {
            "worker_pid": os.getpid(),
            "target_pid": process.pid,
            "status": "running",
            "started_at": started_at,
            "updated_at": now(),
        }
        _write_json_atomic(runtime_path, runtime)
        _write_heartbeat(heartbeat_path, runtime)
        stop_heartbeat = threading.Event()

        def heartbeat_loop() -> None:
            while not stop_heartbeat.wait(0.3):
                _write_heartbeat(heartbeat_path, runtime)

        heartbeat_thread = threading.Thread(target=heartbeat_loop, daemon=True)
        heartbeat_thread.start()
        timeout = manifest.get("timeout")
        deadline = (
            time.monotonic() + float(timeout) if timeout is not None else None
        )
        termination_reason = None
        while process.poll() is None:
            if cancel_path.exists():
                termination_reason = "cancelled"
                _terminate_group(process.pid)
                break
            if deadline is not None and time.monotonic() >= deadline:
                termination_reason = "timeout"
                _terminate_group(process.pid)
                break
            time.sleep(0.05)
        try:
            exit_code = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _terminate_group(process.pid)
            exit_code = process.wait(timeout=5)
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=1)
        stdout_handle.close()
        stderr_handle.close()
        if cancel_path.exists() and termination_reason is None:
            termination_reason = "cancelled"
        metrics_path = Path(manifest.get("metrics_file") or "")
        records, metrics_error = _parse_metrics_file(metrics_path)
        metrics = {
            "status": "ok" if metrics_error is None else metrics_error.split(":", 1)[0],
            "records": records,
            "error": metrics_error,
        }
        if termination_reason:
            status = "interrupted"
        elif exit_code == 0:
            status = "completed"
        else:
            status = "failed"
        completion = _final_completion(
            manifest,
            status=status,
            exit_code=exit_code,
            started_at=started_at,
            termination_reason=termination_reason,
            metrics=metrics,
            env_keys=env_keys,
        )
        _write_json_atomic(completion_path, completion)
        _write_heartbeat(
            heartbeat_path,
            {**runtime, "status": status, "finished_at": now()},
        )
        finalize_run(store, run_id, manifest, completion)
        return 0
    except Exception as exc:  # noqa: BLE001
        try:
            completion = _final_completion(
                manifest,
                status="failed",
                exit_code=1,
                started_at=None,
                error=f"worker error: {exc}",
                metrics={"status": "not_collected", "records": [], "error": None},
            )
            _write_json_atomic(completion_path, completion)
            finalize_run(store, run_id, manifest, completion)
        except Exception:
            pass
        sys.stderr.write(f"worker error: {exc}\n")
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
