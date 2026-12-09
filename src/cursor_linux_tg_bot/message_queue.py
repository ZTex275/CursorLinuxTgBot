from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .queue_store import QueueStore

logger = logging.getLogger(__name__)

ChatKey = int | str
ProcessFn = Callable[[Any, str, list[Path]], Awaitable[None]]
NotifyErrorFn = Callable[[Any, BaseException], Awaitable[None]]
PayloadFactory = Callable[[dict[str, Any]], Any]


@dataclass
class QueuedMessage:
    payload: Any
    user_text: str
    store_id: str | None = None
    attachments: list[Path] = field(default_factory=list)


def _cleanup_files(paths: list[Path]) -> None:
    """Удаляет временные вложения после обработки сообщения."""
    parents: set[Path] = set()
    for path in paths:
        try:
            Path(path).unlink(missing_ok=True)
            parents.add(Path(path).parent)
        except OSError:
            logger.warning("failed to remove attachment %s", path)
    for parent in parents:
        try:
            parent.rmdir()
        except OSError:
            pass


class MessageQueue:
    """Per-chat FIFO queue: messages are processed one at a time.

    ``payload`` is opaque to the queue (telegram Update, VK peer id, ...)
    and is passed to the handler as-is.

    When ``store`` is set, pending items are written to disk and restored
    on startup via ``restore()``.
    """

    def __init__(
        self,
        *,
        max_size: int = 100,
        store: QueueStore | None = None,
        queue_name: str = "default",
    ) -> None:
        self._max_size = max_size
        self._store = store
        self._queue_name = queue_name
        self._queues: dict[ChatKey, asyncio.Queue[QueuedMessage]] = {}
        self._workers: dict[ChatKey, asyncio.Task[None]] = {}
        self._handler: ProcessFn | None = None
        self._on_error: NotifyErrorFn | None = None

    def set_handler(self, handler: ProcessFn, *, on_error: NotifyErrorFn | None = None) -> None:
        self._handler = handler
        self._on_error = on_error

    def size(self, chat_id: ChatKey) -> int:
        queue = self._queues.get(chat_id)
        return queue.qsize() if queue else 0

    def total_pending(self) -> int:
        return sum(queue.qsize() for queue in self._queues.values())

    def clear(self, chat_id: ChatKey) -> int:
        """Remove pending messages; does not interrupt the item currently being handled."""
        queue = self._queues.get(chat_id)
        if queue is None:
            return 0
        removed = 0
        while True:
            try:
                item = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item.store_id and self._store is not None:
                self._store.remove(item.store_id)
            _cleanup_files(item.attachments)
            queue.task_done()
            removed += 1
        return removed

    def _get_queue(self, chat_id: ChatKey) -> asyncio.Queue[QueuedMessage]:
        if chat_id not in self._queues:
            self._queues[chat_id] = asyncio.Queue(maxsize=self._max_size)
        return self._queues[chat_id]

    def _ensure_worker(self, chat_id: ChatKey) -> None:
        worker = self._workers.get(chat_id)
        if worker is not None and not worker.done():
            return
        self._workers[chat_id] = asyncio.create_task(self._worker(chat_id))

    async def enqueue(
        self,
        chat_id: ChatKey,
        payload: Any,
        user_text: str,
        *,
        running: bool = False,
        persist_meta: dict[str, Any] | None = None,
        attachments: list[Path] | None = None,
    ) -> str | None:
        """Add message to queue. Returns user-facing status or None if starts next."""
        queue = self._get_queue(chat_id)
        if queue.full():
            _cleanup_files([Path(path) for path in (attachments or [])])
            return f"Очередь переполнена (макс. {self._max_size}). Дождитесь выполнения."

        attachment_list = [Path(path) for path in (attachments or [])]
        store_id: str | None = None
        if self._store is not None and persist_meta is not None:
            meta = dict(persist_meta)
            if attachment_list:
                meta["attachments"] = [str(path) for path in attachment_list]
            store_id = self._store.add(self._queue_name, chat_id, user_text, meta)

        await queue.put(
            QueuedMessage(
                payload=payload,
                user_text=user_text,
                store_id=store_id,
                attachments=attachment_list,
            )
        )
        self._ensure_worker(chat_id)

        ahead = queue.qsize() - 1 + (1 if running else 0)
        if ahead <= 0:
            return None

        if ahead == 1:
            word = "задача"
        elif 2 <= ahead <= 4:
            word = "задачи"
        else:
            word = "задач"
        return f"📋 В очереди: впереди {ahead} {word}"

    async def restore(self, payload_factory: PayloadFactory) -> int:
        """Load persisted items into memory queues. Returns count restored."""
        if self._store is None:
            return 0

        restored = 0
        for item in self._store.list_queue(self._queue_name):
            try:
                payload = payload_factory(item.meta)
            except Exception:
                logger.exception("failed to restore queued item id=%s", item.id)
                self._store.remove(item.id)
                continue

            queue = self._get_queue(item.chat_id)
            if queue.full():
                logger.warning(
                    "queue full while restoring chat_id=%s item id=%s — stopping restore",
                    item.chat_id,
                    item.id,
                )
                break

            await queue.put(
                QueuedMessage(
                    payload=payload,
                    user_text=item.user_text,
                    store_id=item.id,
                    attachments=[
                        Path(path)
                        for path in (item.meta.get("attachments") or [])
                        if str(path).strip() and Path(path).exists()
                    ],
                )
            )
            self._ensure_worker(item.chat_id)
            restored += 1

        if restored:
            logger.info("Restored %d queued message(s) for queue=%s", restored, self._queue_name)
        return restored

    async def _worker(self, chat_id: ChatKey) -> None:
        queue = self._queues[chat_id]
        assert self._handler is not None

        while True:
            item = await queue.get()
            try:
                await self._handler(item.payload, item.user_text, item.attachments)
            except Exception as err:
                logger.exception("queued message failed chat_id=%s", chat_id)
                if self._on_error is not None:
                    try:
                        await self._on_error(item.payload, err)
                    except Exception:
                        logger.exception("failed to notify user about queue error")
            finally:
                if item.store_id and self._store is not None:
                    self._store.remove(item.store_id)
                _cleanup_files(item.attachments)
                queue.task_done()

            if queue.empty():
                break

    async def shutdown(self) -> None:
        for task in list(self._workers.values()):
            if task and not task.done():
                task.cancel()
        self._workers.clear()
