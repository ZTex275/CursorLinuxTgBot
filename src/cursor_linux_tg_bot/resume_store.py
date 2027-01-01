from __future__ import annotations

import json
import logging
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ResumeTask:
    id: str
    chat_id: int
    thread_id: int | None
    user_text: str
    attachments: list[str]
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "chat_id": self.chat_id,
            "thread_id": self.thread_id,
            "user_text": self.user_text,
            "attachments": list(self.attachments),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResumeTask:
        thread_id = data.get("thread_id")
        return cls(
            id=str(data["id"]),
            chat_id=int(data["chat_id"]),
            thread_id=int(thread_id) if thread_id is not None else None,
            user_text=str(data.get("user_text") or ""),
            attachments=[str(path) for path in (data.get("attachments") or [])],
            created_at=float(data.get("created_at") or 0.0),
        )


class ResumeStore:
    """Хранит задачи, прерванные из-за лимита, для кнопки «Продолжить»."""

    def __init__(self, root_dir: Path) -> None:
        self._dir = root_dir
        self._path = root_dir / "pending.json"
        self._dir.mkdir(parents=True, exist_ok=True)

    def _read(self) -> list[ResumeTask]:
        if not self._path.exists():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.exception("failed to read resume store %s", self._path)
            return []
        items = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return []
        tasks: list[ResumeTask] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                tasks.append(ResumeTask.from_dict(item))
            except (KeyError, TypeError, ValueError):
                logger.warning("skipping malformed resume task: %r", item)
        return tasks

    def _write(self, tasks: list[ResumeTask]) -> None:
        payload = {"items": [task.to_dict() for task in tasks]}
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    def add(
        self,
        chat_id: int,
        thread_id: int | None,
        user_text: str,
        attachments: list[Path] | None = None,
    ) -> str:
        task_id = uuid.uuid4().hex[:16]
        copied: list[str] = []
        if attachments:
            task_dir = self._dir / task_id
            task_dir.mkdir(parents=True, exist_ok=True)
            used_names: set[str] = set()
            for index, source in enumerate(attachments):
                source_path = Path(source)
                if not source_path.is_file():
                    continue
                name = source_path.name or f"file_{index}"
                if name in used_names:
                    suffix = Path(name).suffix
                    stem = Path(name).stem
                    name = f"{stem}_{index}{suffix}"
                used_names.add(name)
                target = task_dir / name
                try:
                    shutil.copy2(source_path, target)
                except OSError:
                    logger.warning("failed to copy resume attachment %s", source_path)
                    continue
                copied.append(str(target.resolve()))
            if not copied:
                try:
                    task_dir.rmdir()
                except OSError:
                    pass

        tasks = self._read()
        tasks.append(
            ResumeTask(
                id=task_id,
                chat_id=chat_id,
                thread_id=thread_id,
                user_text=user_text,
                attachments=copied,
                created_at=time.time(),
            )
        )
        self._write(tasks)
        return task_id

    def take(self, task_id: str, *, chat_id: int | None = None) -> ResumeTask | None:
        if not task_id:
            return None
        tasks = self._read()
        found: ResumeTask | None = None
        remaining: list[ResumeTask] = []
        for task in tasks:
            if (
                found is None
                and task.id == task_id
                and (chat_id is None or task.chat_id == chat_id)
            ):
                found = task
            else:
                remaining.append(task)
        if found is None:
            return None
        self._write(remaining)
        return found

    def clear_chat(self, chat_id: int, thread_id: int | None) -> int:
        tasks = self._read()
        removed: list[ResumeTask] = []
        remaining: list[ResumeTask] = []
        for task in tasks:
            if task.chat_id == chat_id and task.thread_id == thread_id:
                removed.append(task)
            else:
                remaining.append(task)
        if not removed:
            return 0
        self._write(remaining)
        for task in removed:
            shutil.rmtree(self._dir / task.id, ignore_errors=True)
        return len(removed)
