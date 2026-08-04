"""Sends Telegram messages from a dedicated background thread.

A logging.Handler's emit() runs synchronously on whatever thread logged the
record -- for this project, an asyncio event loop thread (see bot/
logging_setup.py). notify() must never block that thread on a network call,
and a Telegram outage must never raise into trading code, so the actual
HTTP call happens on one daemon worker thread, fed by a bounded queue.
stdlib-only (urllib) -- no new dependency for one POST per message.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.request

from notifications.config import TelegramSettings

logger = logging.getLogger(__name__)

_SEND_TIMEOUT_SECONDS = 10
_QUEUE_MAXSIZE = 100


class TelegramNotifier:
    def __init__(self, settings: TelegramSettings, *, queue_maxsize: int = _QUEUE_MAXSIZE) -> None:
        self._settings = settings
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=queue_maxsize)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="telegram-notifier", daemon=True)
        self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        if self._thread is None:
            return
        # None is the sentinel that ends _run()'s loop -- every message
        # queued before it is still sent, since Queue is FIFO.
        self._queue.put(None)
        self._thread.join(timeout=timeout)
        self._thread = None

    def notify(self, text: str) -> None:
        """Enqueue a message; never blocks and never raises.

        Dropped (with a debug-log warning, not a trade-log one -- this must
        never feed back into the log stream this handler itself reads) if
        the queue is full, e.g. Telegram is down and messages are backing
        up faster than they can be retried.
        """
        try:
            self._queue.put_nowait(text)
        except queue.Full:
            logger.warning("Telegram notification dropped: queue full")

    def _run(self) -> None:
        while True:
            text = self._queue.get()
            if text is None:
                return
            self._send(text)

    def _send(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self._settings.bot_token}/sendMessage"
        payload = json.dumps({"chat_id": self._settings.chat_id, "text": text}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=_SEND_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    logger.warning("Telegram notification failed: HTTP %s", response.status)
        except Exception:
            logger.exception("Telegram notification failed to send")
