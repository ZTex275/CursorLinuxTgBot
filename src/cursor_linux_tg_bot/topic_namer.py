from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_TOPIC_NAME = 128


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def build_topic_name(
    number: int,
    project: str,
    change: str = "",
    *,
    max_length: int = MAX_TOPIC_NAME,
) -> str:
    project = _clean(project) or "проект"
    base = f"{number} {project}".strip()
    change = _clean(change)
    if change:
        separator = " — "
        room = max_length - len(base) - len(separator)
        if room >= 8:
            if len(change) > room:
                change = change[: room - 1].rstrip() + "…"
            base = f"{base}{separator}{change}"
    return base[:max_length].strip()


class TopicRegistry:
    """Постоянная нумерация топиков: 1, 2, 3… для каждого чата."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict | None = None

    def _load(self) -> dict:
        if self._data is not None:
            return self._data
        data: dict = {}
        try:
            if self._path.exists():
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
        except Exception:
            logger.exception("failed to load topic registry %s", self._path)
        self._data = data
        return data

    def _save(self) -> None:
        data = self._load()
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self._path)
        except Exception:
            logger.exception("failed to save topic registry %s", self._path)

    def _chat(self, chat_id: int) -> dict:
        data = self._load()
        chat = data.get(str(chat_id))
        if not isinstance(chat, dict):
            chat = {"next": 1, "topics": {}}
            data[str(chat_id)] = chat
        if not isinstance(chat.get("topics"), dict):
            chat["topics"] = {}
        if not isinstance(chat.get("next"), int) or chat["next"] < 1:
            chat["next"] = 1
        return chat

    def number_for(self, chat_id: int, thread_id: int) -> int:
        chat = self._chat(chat_id)
        key = str(thread_id)
        existing = chat["topics"].get(key)
        if isinstance(existing, int) and existing > 0:
            return existing
        number = chat["next"]
        chat["topics"][key] = number
        chat["next"] = number + 1
        self._save()
        return number

    def reserve(self, chat_id: int) -> int:
        chat = self._chat(chat_id)
        number = chat["next"]
        chat["next"] = number + 1
        self._save()
        return number

    def bind(self, chat_id: int, thread_id: int, number: int) -> None:
        chat = self._chat(chat_id)
        chat["topics"][str(thread_id)] = number
        if chat["next"] <= number:
            chat["next"] = number + 1
        self._save()

    def release(self, chat_id: int, number: int) -> None:
        chat = self._chat(chat_id)
        if chat["next"] == number + 1:
            chat["next"] = number
            self._save()
