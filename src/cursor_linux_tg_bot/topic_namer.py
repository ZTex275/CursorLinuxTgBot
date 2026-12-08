from __future__ import annotations

import json
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_TOPIC_NAME = 128

_PROJECT_MARKERS = (
    ".git",
    ".hg",
    ".svn",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "requirements.txt",
    "setup.py",
    "setup.cfg",
    "composer.json",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "CMakeLists.txt",
    "Makefile",
    "Dockerfile",
)

_ANCHOR_ROOTS = (
    Path("/root"),
    Path("/srv"),
    Path("/opt"),
    Path("/var/www"),
    Path("/var"),
    Path("/etc"),
    Path("/tmp"),
    Path("/usr/local"),
)

_SKIP_ROOTS = (
    Path("/dev"),
    Path("/proc"),
    Path("/sys"),
    Path("/run"),
    Path("/snap"),
)

_WRITE_TOOLS = {
    "edit",
    "write",
    "patch",
    "multiedit",
    "write_file",
    "strreplace",
    "str_replace",
    "apply_patch",
    "create_file",
    "delete",
}

_SHELL_TOOLS = {"bash", "shell", "exec", "command", "run"}

_CD_RE = re.compile(
    r"(?:^|[;&|]\s*|\b)(?:cd|pushd)\s+(?P<path>'[^']*'|\"[^\"]*\"|[^\s;&|]+)"
)
_ABS_PATH_RE = re.compile(r"(?<![\w./~-])(/(?:[\w.\-]+/)*[\w.\-]+)")


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def _parse_args(args: object) -> dict:
    if isinstance(args, dict):
        return args
    if isinstance(args, str) and args.strip():
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        return text[1:-1]
    return text


def _has_marker(directory: Path) -> bool:
    try:
        if any((directory / marker).exists() for marker in _PROJECT_MARKERS):
            return True
        return any(directory.glob("*.sln"))
    except OSError:
        return False


def _project_root(path: Path) -> Path:
    if path.exists():
        start = path if path.is_dir() else path.parent
    else:
        start = path.parent if path.suffix else path

    for candidate in (start, *start.parents):
        if _has_marker(candidate):
            return candidate

    for candidate in (start, *start.parents):
        for anchor in _ANCHOR_ROOTS:
            if candidate == anchor:
                return start
            if anchor in candidate.parents:
                try:
                    relative = start.relative_to(anchor)
                except ValueError:
                    continue
                if relative.parts:
                    return anchor / relative.parts[0]
        if candidate.parent == candidate:
            break

    parts = start.parts
    if len(parts) >= 3 and parts[1] == "home":
        return Path("/home") / parts[2]

    return start


def project_from_path(raw_path: str, workspace: str | Path) -> str | None:
    text = _unquote(str(raw_path or ""))
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = Path(workspace).expanduser() / path
    try:
        path = path.resolve(strict=False)
    except OSError:
        return None
    for skip in _SKIP_ROOTS:
        if path == skip or skip in path.parents:
            return None
    return _clean(_project_root(path).name) or None


def project_from_command(command: str, workspace: str | Path) -> str | None:
    text = str(command or "").strip()
    if not text:
        return None

    found: str | None = None
    for match in _CD_RE.finditer(text):
        name = project_from_path(match.group("path"), workspace)
        if name:
            found = name
    if found:
        return found

    for token in _ABS_PATH_RE.findall(text):
        path = Path(_unquote(token))
        if not (path.exists() or path.parent.exists()):
            continue
        name = project_from_path(token, workspace)
        if name:
            found = name
    return found


def project_from_tool(
    name: str,
    args: object,
    workspace: str | Path,
) -> tuple[str, bool] | None:
    """Возвращает имя папки изменения/команды и признак записи."""
    data = _parse_args(args)
    tool = (name or "").strip().lower()
    if not data or not tool:
        return None

    if tool in _SHELL_TOOLS:
        for key in ("workdir", "cwd", "working_directory"):
            value = data.get(key)
            if value:
                folder = project_from_path(str(value), workspace)
                if folder:
                    return folder, False
        command = data.get("command") or data.get("cmd")
        if command:
            folder = project_from_command(str(command), workspace)
            if folder:
                return folder, False
        return None

    path = (
        data.get("filePath")
        or data.get("file_path")
        or data.get("path")
        or data.get("file")
    )
    if not path:
        files = data.get("files")
        if isinstance(files, list) and files:
            path = files[0]
    if not path:
        return None

    folder = project_from_path(str(path), workspace)
    if not folder:
        return None
    return folder, tool in _WRITE_TOOLS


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
        if not isinstance(chat.get("projects"), dict):
            chat["projects"] = {}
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

    def project_for(self, chat_id: int, thread_id: int) -> str | None:
        chat = self._chat(chat_id)
        value = chat["projects"].get(str(thread_id))
        if isinstance(value, str):
            value = _clean(value)
            return value or None
        return None

    def last_project(self, chat_id: int) -> str | None:
        chat = self._chat(chat_id)
        value = chat.get("last_project")
        if isinstance(value, str):
            value = _clean(value)
            return value or None
        return None

    def set_project(self, chat_id: int, thread_id: int, project: str) -> None:
        project = _clean(project)[:MAX_TOPIC_NAME]
        if not project:
            return
        chat = self._chat(chat_id)
        chat["projects"][str(thread_id)] = project
        chat["last_project"] = project
        self._save()

    def forget(self, chat_id: int, thread_id: int) -> None:
        chat = self._chat(chat_id)
        removed = chat["projects"].pop(str(thread_id), None)
        if removed is not None:
            self._save()
