"""Runs the bot as a subprocess of main.py, never in-process.

Why a subprocess and not an import: ui/config_writer.py rewrites
configs/*.py on disk. If the bot ran in this same process, Python's
sys.modules cache means it could still see the config values from before
the last save. A fresh `python main.py ...` subprocess always does fresh
imports, so it always sees exactly what's on disk right now -- and this
process never has to import bot.runner/bot.session at all.
"""

from __future__ import annotations

import queue
import subprocess
import sys
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class BotProcess:
    """One bot subprocess at a time. Not safe to call start()/stop() from
    multiple threads concurrently -- callers (ui/tabs/run_tab.py) only
    ever touch this from the Tk main thread.
    """

    def __init__(self) -> None:
        self.proc: subprocess.Popen[str] | None = None
        self.output_queue: queue.Queue[str] = queue.Queue()
        self._reader_thread: threading.Thread | None = None

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, args: list[str]) -> None:
        if self.is_running():
            raise RuntimeError("Bot is already running")

        cmd = [sys.executable, "main.py", *args]

        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

        self.proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            # Merge stderr into stdout: reading only one of two unread
            # PIPE streams is the classic way to deadlock a subprocess
            # once its OS buffer fills. One pipe, always drained below.
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )

        self.output_queue = queue.Queue()
        self._reader_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader_thread.start()

    def _read_stdout(self) -> None:
        proc = self.proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:  # blocks; loop ends at EOF when the process exits
            self.output_queue.put(line.rstrip("\n"))

    def returncode(self) -> int | None:
        return self.proc.returncode if self.proc is not None else None

    def stop(self, timeout: float = 6.0) -> None:
        """Ask the subprocess to stop, then guarantee it's gone.

        On Windows, CTRL_BREAK_EVENT is a best-effort graceful signal --
        delivery from a console-less Tk process to a subprocess isn't
        guaranteed. This app is normally launched via pythonw.exe/a
        windowed exe, which has no console at all, so GenerateConsoleCtrlEvent
        reliably fails with OSError ("The handle is invalid") rather than
        merely no-oping -- that raise must be swallowed here, or it aborts
        this method before the wait()/kill() fallback runs, leaving the
        subprocess alive and the Run tab stuck in "Stopping..." forever.
        Either way, this always returns with the process actually
        terminated: the wait()/kill() fallback below means Stop can never
        hang the UI, even if the graceful path silently no-ops or raises.
        """
        if not self.is_running():
            return

        proc = self.proc
        assert proc is not None

        signal_delivered = True
        if sys.platform == "win32":
            import signal

            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            except OSError:
                # No console to deliver the signal through -- nothing is
                # going to ask the subprocess to shut down gracefully, so
                # waiting out the full timeout below would just delay the
                # inevitable kill().
                signal_delivered = False
        else:
            proc.terminate()

        try:
            proc.wait(timeout=timeout if signal_delivered else 0)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
