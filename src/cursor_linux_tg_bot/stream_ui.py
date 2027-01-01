from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable

from .agent_base import RunUpdate
from .textutil import format_final_reply, split_message, working_status

SendTextFn = Callable[[str], Awaitable[None]]
EditTextFn = Callable[[str, str], Awaitable[None]]
DeleteFn = Callable[[str], Awaitable[None]]


def _utf16_len(text: str) -> int:
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if _utf16_len(text) <= limit:
        return text
    budget = max(0, limit - 1)
    used = 0
    out: list[str] = []
    for ch in text:
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > budget:
            break
        used += width
        out.append(ch)
    return "".join(out) + "…"


def _tail(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    used = 0
    out: list[str] = []
    for ch in reversed(text):
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > limit:
            break
        used += width
        out.append(ch)
    return "".join(reversed(out))


def _clip_error(text: str, limit: int) -> str:
    if limit <= 0 or _utf16_len(text) <= limit:
        return _truncate(text, limit)
    marker = "\n…\n"
    budget = max(0, limit - _utf16_len(marker))
    head_budget = budget // 2
    tail_budget = budget - head_budget
    return f"{_truncate(text, head_budget)}{marker}{_tail(text, tail_budget)}"


async def deliver_streamed_reply(
    stream: AsyncIterator[RunUpdate],
    *,
    provider_label: str,
    max_reply_length: int,
    stream_edit_interval_sec: float,
    send_text: SendTextFn,
    edit_status: EditTextFn,
    delete_status: DeleteFn,
    status_message_id: str,
    started_at: float | None = None,
    initial_stage: str | None = "Запуск агента",
    send_error: Callable[[str, RunUpdate], Awaitable[None]] | None = None,
) -> RunUpdate | None:
    """Во время работы — статус с этапом и таймером; финал — полный ответ с «✅ Готово»."""
    task_started_at = started_at if started_at is not None else time.monotonic()
    progress: dict[str, str | None] = {
        "stage": initial_stage,
        "detail": None,
        "last_text": "",
    }
    final_item: RunUpdate | None = None
    stop_ticker = asyncio.Event()
    last_edit_at = 0.0

    async def render_status() -> None:
        nonlocal last_edit_at
        text = _truncate(
            working_status(
                provider_label,
                task_started_at,
                progress["stage"],
                progress["detail"],
            ),
            max_reply_length,
        )
        if text == progress["last_text"]:
            return
        now = time.monotonic()
        if last_edit_at and now - last_edit_at < stream_edit_interval_sec:
            return
        progress["last_text"] = text
        last_edit_at = now
        await edit_status(status_message_id, text)

    async def ticker() -> None:
        while not stop_ticker.is_set():
            try:
                await asyncio.wait_for(stop_ticker.wait(), timeout=stream_edit_interval_sec)
                break
            except TimeoutError:
                pass
            try:
                await render_status()
            except Exception:
                pass

    ticker_task = asyncio.create_task(ticker())
    try:
        async for item in stream:
            final_item = item
            changed = False
            if item.stage:
                progress["stage"] = item.stage
                changed = True
            if item.detail is not None:
                progress["detail"] = item.detail
                changed = True

            if changed:
                try:
                    await render_status()
                except Exception:
                    pass

            if item.cancelled:
                await edit_status(status_message_id, "⛔ Остановлено пользователем.")
                return final_item

            if item.error:
                error_text = (
                    "❌ "
                    + _clip_error(str(item.error), max(0, max_reply_length - 20))
                    + "\n\n⛔ Остановлено"
                )
                try:
                    if send_error is not None:
                        await send_error(error_text, final_item)
                    else:
                        await send_text(error_text)
                    try:
                        await delete_status(status_message_id)
                    except Exception:
                        pass
                except Exception:
                    try:
                        await edit_status(
                            status_message_id, _truncate(error_text, max_reply_length)
                        )
                    except Exception:
                        pass
                return final_item

            if item.done:
                try:
                    await delete_status(status_message_id)
                except Exception:
                    pass
                for chunk in split_message(format_final_reply(item.text), max_reply_length):
                    await send_text(chunk)
                return final_item

        if final_item is None:
            await edit_status(status_message_id, "❌ Нет ответа от агента.\n\n⛔ Остановлено")
        return final_item
    finally:
        stop_ticker.set()
        ticker_task.cancel()
        try:
            await ticker_task
        except asyncio.CancelledError:
            pass
