"""Unified process lifecycle registry and tree terminator for Naiwa Studio."""

from __future__ import annotations

import atexit
import math
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

_DEFAULT_GRACE_SEC = 1.5
_MAX_PARALLEL_TERMINATORS = 16


def _normalize_grace_sec(grace_sec: float) -> float:
    try:
        val = float(grace_sec)
    except (TypeError, ValueError):
        return _DEFAULT_GRACE_SEC
    if not math.isfinite(val) or val < 0.0:
        return _DEFAULT_GRACE_SEC
    return min(val, 30.0)


def _is_proc_alive(proc: subprocess.Popen[Any]) -> bool:
    try:
        return proc.poll() is None
    except Exception:
        return False


def _close_stdio_pipes(proc: subprocess.Popen[Any]) -> None:
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, stream_name, None)
        if stream is None:
            continue
        try:
            if not getattr(stream, "closed", False):
                stream.close()
        except Exception:
            pass


def _wait_proc(proc: subprocess.Popen[Any], timeout: float) -> bool:
    if not _is_proc_alive(proc):
        return True
    try:
        proc.wait(timeout=max(0.05, timeout))
        return True
    except subprocess.TimeoutExpired:
        return not _is_proc_alive(proc)
    except Exception:
        return not _is_proc_alive(proc)


def terminate_process_tree(
    proc: subprocess.Popen[Any] | None,
    *,
    grace_sec: float = _DEFAULT_GRACE_SEC,
    close_pipes: bool = True,
) -> None:
    """Terminate a subprocess and its entire descendant tree without raising.

    - Windows: invokes `taskkill /F /T /PID <pid>` with `CREATE_NO_WINDOW` while the
      parent is live so grandchildren are killed too, then waits and falls back to
      `terminate()` / `kill()`.
    - POSIX: if `proc` leads its own process group (and is not our own group),
      signals the group via `os.killpg` (`SIGTERM`, then `SIGKILL` after grace);
      otherwise uses `terminate()` / `kill()`.
    - Closes stdio pipes safely after waiting when `close_pipes=True`.
    """
    if proc is None:
        return

    grace = _normalize_grace_sec(grace_sec)
    wait_timeout = max(0.2, grace) if grace > 0.0 else 0.2
    pid = getattr(proc, "pid", None)

    try:
        if _is_proc_alive(proc):
            if os.name == "nt":
                if isinstance(pid, int) and pid > 0:
                    create_no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    taskkill_timeout = max(3.0, grace + 2.0)
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(pid)],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=taskkill_timeout,
                            creationflags=create_no_window,
                            check=False,
                        )
                    except Exception:
                        pass
                if not _wait_proc(proc, wait_timeout):
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    if not _wait_proc(proc, wait_timeout):
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        _wait_proc(proc, max(0.5, wait_timeout))
            else:
                killed_group = False
                if isinstance(pid, int) and pid > 0 and hasattr(os, "killpg") and hasattr(os, "getpgid"):
                    try:
                        pgid = os.getpgid(pid)
                        own_pgid = os.getpgrp() if hasattr(os, "getpgrp") else -1
                        if pgid == pid and pgid != own_pgid:
                            killed_group = True
                            os.killpg(pgid, signal.SIGTERM)
                            if not _wait_proc(proc, wait_timeout):
                                try:
                                    os.killpg(pgid, signal.SIGKILL)
                                except ProcessLookupError:
                                    pass
                                _wait_proc(proc, max(0.5, wait_timeout))
                    except ProcessLookupError:
                        killed_group = True
                    except Exception:
                        killed_group = False

                if not killed_group and _is_proc_alive(proc):
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    if not _wait_proc(proc, wait_timeout):
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        _wait_proc(proc, max(0.5, wait_timeout))
        else:
            _wait_proc(proc, 0.05)
    except Exception:
        pass
    finally:
        if close_pipes:
            _close_stdio_pipes(proc)


@dataclass(slots=True)
class _ProcessEntry:
    proc: subprocess.Popen[Any]
    kind: str
    job_id: str
    registered_at: float


class ProcessRegistry:
    """Thread-safe registry tracking active subprocesses for clean shutdown and job cancellation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sealed = False
        self._entries: dict[int, _ProcessEntry] = {}

    def register(
        self,
        proc: subprocess.Popen[Any],
        *,
        kind: str = "generic",
        job_id: str = "",
        close_pipes: bool = True,
    ) -> bool:
        """Register an active subprocess. If sealed (shutting down), terminates it and returns False."""
        if proc is None:
            return False
        should_kill = False
        norm_kind = str(kind or "generic")
        norm_job = str(job_id or "")
        with self._lock:
            if self._sealed:
                should_kill = True
            else:
                if len(self._entries) >= 64:
                    stale_keys: list[int] = []
                    for key, entry in self._entries.items():
                        if not _is_proc_alive(entry.proc):
                            stale_keys.append(key)
                    for key in stale_keys:
                        del self._entries[key]
                self._entries[id(proc)] = _ProcessEntry(
                    proc=proc,
                    kind=norm_kind,
                    job_id=norm_job,
                    registered_at=time.monotonic(),
                )
        if should_kill:
            terminate_process_tree(proc, close_pipes=close_pipes)
            return False
        return True

    def unregister(self, proc: subprocess.Popen[Any] | None) -> None:
        """Remove a subprocess entry only if it matches the exact registered object identity."""
        if proc is None:
            return
        key = id(proc)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.proc is proc:
                del self._entries[key]

    @staticmethod
    def _terminate_batch(
        entries: list[_ProcessEntry],
        *,
        grace_sec: float,
        close_pipes: bool = True,
    ) -> int:
        if not entries:
            return 0
        alive_procs: list[subprocess.Popen[Any]] = []
        dead_procs: list[subprocess.Popen[Any]] = []
        for entry in entries:
            if _is_proc_alive(entry.proc):
                alive_procs.append(entry.proc)
            else:
                dead_procs.append(entry.proc)

        for proc in dead_procs:
            try:
                terminate_process_tree(proc, grace_sec=0.05, close_pipes=close_pipes)
            except Exception:
                pass

        if len(alive_procs) == 1:
            terminate_process_tree(alive_procs[0], grace_sec=grace_sec, close_pipes=close_pipes)
        elif len(alive_procs) > 1:
            if sys.is_finalizing():
                for proc in alive_procs:
                    terminate_process_tree(proc, grace_sec=grace_sec, close_pipes=close_pipes)
            else:
                workers = min(len(alive_procs), _MAX_PARALLEL_TERMINATORS)
                try:
                    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="naiwa-proc-kill") as pool:
                        futures = [
                            pool.submit(terminate_process_tree, p, grace_sec=grace_sec, close_pipes=close_pipes)
                            for p in alive_procs
                        ]
                        for fut in futures:
                            try:
                                fut.result()
                            except Exception:
                                pass
                except (RuntimeError, OSError):
                    pass
                for proc in alive_procs:
                    if _is_proc_alive(proc):
                        terminate_process_tree(proc, grace_sec=grace_sec, close_pipes=close_pipes)
                    elif close_pipes:
                        _close_stdio_pipes(proc)
        return len(alive_procs)

    def seal_and_terminate_all(
        self,
        *,
        kind: str | None = None,
        grace_sec: float = _DEFAULT_GRACE_SEC,
        seal: bool = False,
        close_pipes: bool = True,
    ) -> int:
        """Terminate tracked subprocesses concurrently.

        When `kind is None` (or `seal=True`), seals the registry so future `register()`
        calls immediately kill the spawned process and return False.
        When `kind` is specified without `seal=True`, only entries of that `kind` are
        terminated and the registry remains open.
        """
        targets: list[_ProcessEntry] = []
        with self._lock:
            if kind is None or seal:
                self._sealed = True
            if kind is None:
                targets = list(self._entries.values())
                self._entries.clear()
            else:
                norm_kind = str(kind)
                remove_keys: list[int] = []
                for key, entry in self._entries.items():
                    if entry.kind == norm_kind:
                        targets.append(entry)
                        remove_keys.append(key)
                for key in remove_keys:
                    del self._entries[key]
        return self._terminate_batch(targets, grace_sec=grace_sec, close_pipes=close_pipes)

    def terminate_by_job(
        self,
        job_id: str,
        *,
        grace_sec: float = _DEFAULT_GRACE_SEC,
        close_pipes: bool = True,
    ) -> int:
        """Terminate all tracked subprocesses associated with `job_id`."""
        norm_job = str(job_id or "")
        if not norm_job:
            return 0
        targets: list[_ProcessEntry] = []
        with self._lock:
            remove_keys: list[int] = []
            for key, entry in self._entries.items():
                if entry.job_id == norm_job:
                    targets.append(entry)
                    remove_keys.append(key)
            for key in remove_keys:
                del self._entries[key]
        return self._terminate_batch(targets, grace_sec=grace_sec, close_pipes=close_pipes)

    def active_count(self, *, kind: str | None = None) -> int:
        """Return count of live registered subprocesses (pruning exited entries without closing their pipes)."""
        norm_kind = None if kind is None else str(kind)
        with self._lock:
            stale_keys: list[int] = []
            count = 0
            for key, entry in self._entries.items():
                if not _is_proc_alive(entry.proc):
                    stale_keys.append(key)
                    continue
                if norm_kind is None or entry.kind == norm_kind:
                    count += 1
            for key in stale_keys:
                del self._entries[key]
        return count

    def is_sealed(self) -> bool:
        with self._lock:
            return self._sealed

    def reset_for_testing(self) -> None:
        """Reset registry entries and sealed state (for unit tests only)."""
        with self._lock:
            self._entries.clear()
            self._sealed = False


_GLOBAL_REGISTRY = ProcessRegistry()


def get_global_process_registry() -> ProcessRegistry:
    """Return the process-wide singleton `ProcessRegistry`."""
    return _GLOBAL_REGISTRY


def _atexit_cleanup() -> None:
    try:
        _GLOBAL_REGISTRY.seal_and_terminate_all(grace_sec=0.5, close_pipes=False)
    except Exception:
        pass


atexit.register(_atexit_cleanup)
