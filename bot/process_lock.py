"""Refuses to start a second bot process while one is already running.

trading/trade_history.py's ledger isn't safe for concurrent writers -- two
processes racing to append/rewrite the same logs/trade_history.jsonl can
silently clobber each other's entries, which showed up as real confusion
when three bot processes ended up running at once without anyone
realizing. A PID lock file catches that at startup, loudly, instead.

Deliberately a liveness-checked lock, not just "does the file exist":
ui/bot_process.py's Stop button kills the subprocess via CTRL_BREAK_EVENT,
which terminates it at the OS level without running any Python cleanup
code (no KeyboardInterrupt, no finally block) -- so the lock file is
routinely left behind after an entirely normal Stop. Every restart must
tell that apart from a real second instance, or Stop would permanently
brick the next Start.

acquire() creates the lock file with an atomic exclusive-create (O_EXCL),
not a separate exists-check-then-write -- two processes launched close
enough together (e.g. clicking Start in two open UI windows within the
same second) previously both passed the "does it exist" check before
either had written its own PID, so both believed they'd acquired it and
ran simultaneously, silently corrupting the ledger. O_EXCL makes the OS
itself the single arbiter of which process wins.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

DEFAULT_LOCK_PATH = Path("logs") / "bot.lock"


class BotAlreadyRunningError(RuntimeError):
    pass


def _pid_is_running(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
        return True

    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class ProcessLock:
    """One bot process at a time, system-wide (not per-market -- the
    shared ledger file is what's unsafe to have two writers on,
    regardless of which market each one trades).
    """

    def __init__(self, path: Path = DEFAULT_LOCK_PATH) -> None:
        self._path = path
        self._acquired = False

    def _try_create(self) -> bool:
        """Atomically create the lock file with our PID. Returns False if
        it already exists -- never overwrites, unlike a plain write_text()
        would, which is exactly what let two racing processes both "win".
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        try:
            os.write(fd, str(os.getpid()).encode("utf-8"))
        finally:
            os.close(fd)
        return True

    def acquire(self) -> None:
        if self._try_create():
            self._acquired = True
            return

        # Lock file already exists -- tell a real second instance apart
        # from a stale leftover (see module docstring).
        existing_pid: int | None = None
        try:
            existing_pid = int(self._path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pass

        if existing_pid is not None and _pid_is_running(existing_pid):
            raise BotAlreadyRunningError(
                f"A bot process is already running (PID {existing_pid}). "
                f"Stop it first (Run tab, or Task Manager) before starting "
                f"another -- two bot processes writing to the same trade "
                f"history at once silently corrupt it."
            )

        # Stale -- reclaim it. try_create() again afterward is still an
        # atomic create, so if another process reclaims it first in this
        # same narrow window, we fail loudly here rather than silently
        # running two at once.
        try:
            self._path.unlink()
        except OSError:
            pass

        if not self._try_create():
            raise BotAlreadyRunningError(
                "Another process reclaimed the stale lock at the same "
                "moment this one tried to. Try starting again."
            )
        self._acquired = True

    def release(self) -> None:
        if self._acquired and self._path.exists():
            try:
                self._path.unlink()
            except OSError:
                pass
        self._acquired = False

    def __enter__(self) -> "ProcessLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()
