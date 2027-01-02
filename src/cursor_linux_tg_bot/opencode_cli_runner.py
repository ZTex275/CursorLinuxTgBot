from __future__ import annotations

import asyncio
import codecs
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import AsyncIterator

from .agent_base import RunUpdate
from .attachments import with_attachment_note
from .config import OpenCodeCliConfig
from .git_manager import GitCheckpoint
from .platform import is_binary_available, is_windows, resolve_binary, workspace_access_hint
from .session_store import ChatKey, ChatSession, SessionStore
from .textutil import stage_from_tool_call
from .topic_namer import project_from_tool

logger = logging.getLogger(__name__)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_OSC_RE = re.compile(r"\x1b\][^\x07]*(?:\x07|\x1b\\)")
_BOX_LINE_RE = re.compile(r"^[\s│|┃]+(.*?)[\s│|┃]+$")
# Служебная строка `opencode run`: "> build · ~anthropic/claude-sonnet-latest"
_STATUS_LINE_RE = re.compile(r"^>\s+\S+\s+·\s+\S+$")

_READ_CHUNK = 64 * 1024
_ERROR_TAIL = 8000

# Только сообщения о реально исчерпанном дневном/бесплатном лимите.
# Временные ограничения (rate limit, 429, too many requests) сюда не входят:
# их нельзя показывать как «лимит исчерпан» и из-за них нельзя останавливать задачу.
_DAILY_LIMIT_MARKERS = (
    "free usage limit",
    "free usage exceeded",
    "daily usage limit",
    "daily limit reached",
    "usage limit reached",
    "usage limit exceeded",
    "insufficient quota",
    "insufficient credits",
    "quota exceeded",
)
_TRANSIENT_LIMIT_MARKERS = (
    "rate limit",
    "too many requests",
    "429",
)
_LIMIT_ERROR_MESSAGE = (
    "Бесплатный лимит OpenCode исчерпан, задача не выполнена.\n"
    "Продолжить можно позже, когда лимит обновится.\n"
    "Если нужно срочно, подключите OpenCode Go: https://opencode.ai/go"
)


def _limit_error_update(text: str = "") -> RunUpdate:
    return RunUpdate(text=text, done=True, error=_LIMIT_ERROR_MESSAGE, limit_exceeded=True)


def _contains_any(text: str, markers: tuple[str, ...]) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in markers)


def _is_daily_limit_error(text: str) -> bool:
    return _contains_any(text, _DAILY_LIMIT_MARKERS)


def _is_transient_limit_error(text: str) -> bool:
    if _is_daily_limit_error(text):
        return False
    return _contains_any(text, _TRANSIENT_LIMIT_MARKERS)


def _plain_output(raw: str) -> str:
    """Оставляет только строки, не являющиеся JSON-событиями.

    В JSON-режиме текст ответа модели и вывод инструментов находятся внутри
    JSON-строк. Если искать маркеры лимита по всему буферу, обычный текст
    задачи (например, чтение файла со словами «too many requests») ложно
    принимается за ошибку лимита. Поэтому проверяем только «сырые» строки,
    которые OpenCode печатает вне JSON.
    """
    lines: list[str] = []
    for line in raw.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("{"):
            continue
        lines.append(stripped)
    return "\n".join(lines)


def _strip_ansi(text: str) -> str:
    return _OSC_RE.sub("", _ANSI_RE.sub("", text))


def _clean_opencode_output(raw: str) -> str:
    text = _strip_ansi(raw).replace("\r\n", "\n")
    lines: list[str] = []
    for raw_line in text.split("\n"):
        # `opencode run` may redraw a status line with carriage returns.
        line = raw_line.split("\r")[-1].strip()
        if not line:
            continue
        if line.startswith(("┌", "└", "├", "╭", "╰", "╞", "╡")):
            continue
        if all(ch in "─━═-_│|┃ " for ch in line):
            continue
        if _STATUS_LINE_RE.match(line):
            continue
        match = _BOX_LINE_RE.match(line)
        if match:
            content = match.group(1).strip()
            if content:
                lines.append(content)
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _error_message(event: dict) -> str:
    message = str(event.get("message") or "").strip()
    if message:
        return message

    error = event.get("error")
    if isinstance(error, dict):
        data = error.get("data")
        if isinstance(data, dict):
            message = str(data.get("message") or "").strip()
            if message:
                return message
        message = str(error.get("message") or "").strip()
        if message:
            return message
        name = str(error.get("name") or "").strip()
        if name:
            return name
    message = str(error or "").strip()
    return message or "неизвестная ошибка OpenCode"


def _tool_error(state: dict) -> str | None:
    error = state.get("error")
    if isinstance(error, dict):
        data = error.get("data")
        if isinstance(data, dict):
            message = str(data.get("message") or "").strip()
            if message:
                return message
        message = str(error.get("message") or "").strip()
        if message:
            return message
        name = str(error.get("name") or "").strip()
        if name:
            return name
        return None
    message = str(error or "").strip()
    return message or None


class _OpenCodeJsonParser:
    """Разбирает JSONL-события `opencode run --format json`.

    Прогресс отдаётся сразу, а текст ответа копится по шагам: в финал
    попадает только последний шаг с reason == "stop".
    """

    def __init__(self, workspace: str | Path) -> None:
        self._workspace = workspace
        self._step_texts: list[str] = []
        self._steps: list[tuple[str, str]] = []
        self._error: str | None = None

    def feed(self, raw_line: str) -> RunUpdate | None:
        line = raw_line.strip()
        if not line:
            return None
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(event, dict):
            return None

        event_type = str(event.get("type") or "")
        part = event.get("part")
        if not isinstance(part, dict):
            part = {}

        if event_type == "step_start":
            return RunUpdate(text="", stage="Думаю над задачей")

        if event_type == "tool_use":
            return self._tool_update(part)

        if event_type == "text":
            text = str(part.get("text") or "").strip()
            if not text:
                return None
            self._step_texts.append(text)
            return RunUpdate(text="", stage="Формирую ответ")

        if event_type == "step_finish":
            self._commit_step(str(part.get("reason") or ""))
            return None

        if event_type == "error":
            self._error = _error_message(event)
            return None

        return None

    def _tool_update(self, part: dict) -> RunUpdate | None:
        tool = str(part.get("tool") or "").strip()
        if not tool:
            return None

        state = part.get("state")
        if not isinstance(state, dict):
            state = {}

        status = str(state.get("status") or "")
        title = str(state.get("title") or "").strip()
        stage, detail = stage_from_tool_call(tool, state.get("input"))

        if status == "error":
            stage = f"{stage} — ошибка"
            detail = _tool_error(state) or detail or title or None
        elif not detail:
            detail = title or None

        project_info = project_from_tool(tool, state.get("input"), self._workspace)
        project = project_info[0] if project_info else None
        project_write = project_info[1] if project_info else False

        return RunUpdate(
            text="",
            stage=stage,
            detail=detail,
            project=project,
            project_write=project_write,
        )

    def _commit_step(self, reason: str) -> None:
        if not self._step_texts:
            return
        text = "\n\n".join(self._step_texts).strip()
        self._step_texts = []
        if text:
            self._steps.append((reason, text))

    def final_text(self) -> str:
        self._commit_step("")
        if not self._steps:
            return ""
        for reason, text in reversed(self._steps):
            if reason == "stop" and text:
                return text
        return self._steps[-1][1]

    @property
    def error(self) -> str | None:
        return self._error


class OpenCodeCliSessionManager:
    def __init__(
        self,
        config: OpenCodeCliConfig,
        *,
        workspace: str,
        sessions_dir: Path,
        system_prefix: str,
    ) -> None:
        self._config = config
        self._workspace = Path(workspace).resolve()
        self._sessions = SessionStore(sessions_dir)
        self._system_prefix = system_prefix.strip()
        self._locks: dict[ChatKey, asyncio.Lock] = {}
        self._binary = resolve_binary(config.binary)
        self._active_procs: dict[ChatKey, asyncio.subprocess.Process] = {}
        self._cancelled: set[ChatKey] = set()
        self._cli_v2: bool | None = None

    async def start(self) -> None:
        if not is_binary_available(self._binary):
            raise RuntimeError(
                f"OpenCode CLI ({self._binary}) не найден. "
                "Установите: npm install -g @opencode/cli "
                "(или curl -fsSL https://opencode.ai/v2/install | bash), "
                "затем выполните opencode auth login."
            )

    async def stop(self) -> None:
        return

    def _is_v2_cli(self) -> bool:
        if self._cli_v2 is not None:
            return self._cli_v2
        is_v2 = True
        try:
            completed = subprocess.run(
                [self._binary, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            text = f"{completed.stdout} {completed.stderr}".strip()
            match = re.search(r"(\d+)\.(\d+)", text)
            if match:
                is_v2 = int(match.group(1)) >= 2
            elif "v2" in text.lower():
                is_v2 = True
            elif "v1" in text.lower():
                is_v2 = False
        except Exception:
            logger.debug("failed to detect opencode version", exc_info=True)
        self._cli_v2 = is_v2
        return is_v2

    def _subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        env.setdefault("CI", "1")
        if self._config.auto_approve:
            # OpenCode v1 читает OPENCODE_PERMISSION и понимает только V1-поле
            # permission; массив permissions в v1 даёт ошибку «V2 permissions
            # are not supported». OpenCode v2 использует OPENCODE_CONFIG_CONTENT
            # с новым массивом permissions.
            env["OPENCODE_PERMISSION"] = json.dumps(
                {
                    "*": "allow",
                    "websearch": "allow",
                    "webfetch": "allow",
                    "external_directory": "allow",
                    "question": "deny",
                    "plan_enter": "deny",
                    "plan_exit": "deny",
                },
                ensure_ascii=False,
            )
            try:
                config_content = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
                if not isinstance(config_content, dict):
                    config_content = {}
            except (TypeError, ValueError):
                config_content = {}
            if self._is_v2_cli():
                # Провайдер веб-поиска должен быть задан заранее, иначе v2
                # показывает неинтерактивную форму «Web Search» и обрывает
                # выполнение.
                if not config_content.get("websearch"):
                    config_content["websearch"] = {"provider": "tinyfish"}
                config_content.pop("permission", None)
                config_content["permissions"] = [
                    {"action": "*", "resource": "*", "effect": "allow"},
                    {"action": "question", "resource": "*", "effect": "deny"},
                    {"action": "plan_enter", "resource": "*", "effect": "deny"},
                    {"action": "plan_exit", "resource": "*", "effect": "deny"},
                ]
            else:
                # Убираем возможный V2-формат, унаследованный из окружения.
                config_content.pop("permissions", None)
                config_content["permission"] = {
                    "*": "allow",
                    "question": "deny",
                    "plan_enter": "deny",
                    "plan_exit": "deny",
                }
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
                config_content,
                ensure_ascii=False,
            )
        if not env.get("HOME"):
            try:
                import pwd

                env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
            except Exception:  # pragma: no cover
                pass
        home = env.get("HOME")
        if home:
            extra = [str(Path(home) / ".local" / "bin"), str(Path(home) / ".opencode" / "bin")]
            path = env.get("PATH", "")
            for item in reversed(extra):
                if item not in path.split(os.pathsep):
                    path = f"{item}{os.pathsep}{path}"
            env["PATH"] = path
        return env

    def lock_for(self, chat_id: ChatKey) -> asyncio.Lock:
        if chat_id not in self._locks:
            self._locks[chat_id] = asyncio.Lock()
        return self._locks[chat_id]

    def load_session(self, chat_id: ChatKey) -> ChatSession:
        return self._sessions.load(chat_id)

    def save_session(self, chat_id: ChatKey, session: ChatSession) -> None:
        self._sessions.save(chat_id, session)

    def set_git_checkpoint(
        self,
        chat_id: ChatKey,
        checkpoint: GitCheckpoint | None,
        user_message: str | None = None,
    ) -> None:
        session = self._sessions.load(chat_id)
        session.git_checkpoint = checkpoint
        if user_message is not None:
            session.last_user_message = user_message
        self._sessions.save(chat_id, session)

    def clear_git_checkpoint(self, chat_id: ChatKey) -> None:
        session = self._sessions.load(chat_id)
        session.git_checkpoint = None
        self._sessions.save(chat_id, session)

    async def reset_chat(self, chat_id: ChatKey) -> None:
        self._sessions.clear(chat_id)

    async def cancel_active(self, chat_id: ChatKey) -> bool:
        proc = self._active_procs.get(chat_id)
        if proc is None:
            return False
        self._cancelled.add(chat_id)
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        except Exception:
            logger.exception("cancel opencode process failed chat_id=%s", chat_id)
        return True

    def _system_message(self, *, mode: str) -> dict[str, str]:
        plan_note = (
            "\nРежим plan: только план и советы, без выполнения команд на сервере."
            if mode == "plan"
            else ""
        )
        return {
            "role": "system",
            "content": (
                f"{self._system_prefix}\n\n"
                f"Рабочая директория (workspace): {self._workspace}\n"
                f"{workspace_access_hint()}{plan_note}"
            ),
        }

    def _build_prompt(self, messages: list[dict[str, str]], prompt: str) -> str:
        parts: list[str] = []
        for message in messages:
            role = message.get("role", "")
            content = (message.get("content") or "").strip()
            if not content:
                continue
            if role == "system":
                parts.append(f"[system]\n{content}")
            elif role == "user":
                parts.append(f"[user]\n{content}")
            elif role == "assistant":
                parts.append(f"[assistant]\n{content}")
        parts.append(f"[user]\n{prompt}")
        return "\n\n".join(parts)

    def _run_command(
        self,
        prompt: str,
        *,
        mode: str,
        attachments: list[Path] | None = None,
    ) -> list[str]:
        cmd = [self._binary, "run"]

        # Флаг --standalone относится к `opencode serve`, у `opencode run` его нет.
        # Env-конфигурация (permissions/websearch) применяется и без него.
        if self._config.auto_approve:
            cmd.append("--auto")
        if self._config.archived:
            cmd.append("--archived")
        if self._config.model:
            cmd.extend(["--model", self._config.model])
        if self._config.json_events:
            cmd.extend(["--format", "json"])

        agent = self._config.plan_agent if mode == "plan" else self._config.agent
        if agent:
            cmd.extend(["--agent", agent])

        cmd.extend(self._config.extra_args)
        for path in attachments or []:
            cmd.extend(["--file", str(path)])
        cmd.append(prompt)
        if is_windows() and self._binary.lower().endswith((".cmd", ".bat")):
            return ["cmd.exe", "/c", *cmd]
        return cmd

    async def _run_opencode(
        self,
        chat_id: ChatKey,
        prompt: str,
        *,
        mode: str,
        attachments: list[Path] | None = None,
    ) -> AsyncIterator[RunUpdate | str]:
        cmd = self._run_command(prompt, mode=mode, attachments=attachments)
        logger.debug("opencode command: %s", " ".join(cmd[:4] + ["…"] if len(cmd) > 4 else cmd))

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=self._workspace,
            env=self._subprocess_env(),
        )
        self._active_procs[chat_id] = proc

        timeout = max(self._config.timeout_sec, 30.0)
        parser = _OpenCodeJsonParser(self._workspace) if self._config.json_events else None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        raw_buffer = ""
        line_buffer = ""
        last_emit = 0.0
        assert proc.stdout is not None

        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        proc.stdout.read(_READ_CHUNK),
                        timeout=timeout,
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    yield RunUpdate(
                        text="",
                        done=True,
                        error=f"OpenCode CLI: таймаут {timeout:.0f}с без вывода",
                    )
                    return

                if not chunk:
                    tail = decoder.decode(b"", final=True)
                    raw_buffer += tail
                    if parser is not None:
                        line_buffer += tail
                    break

                decoded = decoder.decode(chunk)
                raw_buffer += decoded
                if parser is not None and len(raw_buffer) > _ERROR_TAIL * 2:
                    # В JSON-режиме весь вывод не нужен — держим только хвост для ошибок.
                    raw_buffer = raw_buffer[-_ERROR_TAIL * 2 :]

                # OpenCode при исчерпании лимита печатает ошибку, но процесс
                # может не завершиться и висеть без вывода. Ловим это сразу,
                # не дожидаясь таймаута. В JSON-режиме смотрим только строки
                # вне JSON, чтобы текст задачи не давал ложных срабатываний.
                limit_source = (
                    _plain_output(raw_buffer[-_ERROR_TAIL:])
                    if parser is not None
                    else _strip_ansi(raw_buffer[-_ERROR_TAIL:])
                )
                if _is_daily_limit_error(limit_source):
                    proc.kill()
                    await proc.wait()
                    yield _limit_error_update()
                    return

                if parser is None:
                    cleaned = _clean_opencode_output(raw_buffer)
                    now = time.monotonic()
                    if cleaned and now - last_emit >= 0.5:
                        last_emit = now
                        yield RunUpdate(
                            text=cleaned,
                            done=False,
                            stage="Генерирую ответ",
                        )
                    continue

                line_buffer += decoded
                while "\n" in line_buffer:
                    line, line_buffer = line_buffer.split("\n", 1)
                    update = parser.feed(line)
                    if update is not None:
                        yield update
                    if parser.error:
                        # Терминальная ошибка OpenCode: процесс может зависнуть,
                        # поэтому не ждём его завершения.
                        proc.kill()
                        await proc.wait()
                        if _is_daily_limit_error(parser.error):
                            yield _limit_error_update(parser.final_text())
                        else:
                            yield RunUpdate(
                                text=parser.final_text(),
                                done=True,
                                error=f"OpenCode CLI: {parser.error}",
                            )
                        return

            if parser is not None and line_buffer.strip():
                update = parser.feed(line_buffer)
                if update is not None:
                    yield update
                if parser.error:
                    proc.kill()
                    await proc.wait()
                    if _is_daily_limit_error(parser.error):
                        yield _limit_error_update(parser.final_text())
                    else:
                        yield RunUpdate(
                            text=parser.final_text(),
                            done=True,
                            error=f"OpenCode CLI: {parser.error}",
                        )
                    return

            code = await proc.wait()
        except Exception as err:
            proc.kill()
            await proc.wait()
            yield RunUpdate(text="", done=True, error=f"OpenCode CLI: {err}")
            return
        finally:
            was_cancelled = chat_id in self._cancelled
            self._active_procs.pop(chat_id, None)
            self._cancelled.discard(chat_id)

        if parser is not None:
            final_text = parser.final_text()
            if was_cancelled:
                yield RunUpdate(
                    text=final_text or "Остановлено.",
                    done=True,
                    cancelled=True,
                )
                return
            if parser.error:
                if _is_daily_limit_error(parser.error):
                    yield _limit_error_update(final_text)
                else:
                    yield RunUpdate(
                        text=final_text,
                        done=True,
                        error=f"OpenCode CLI: {parser.error}",
                    )
                return
            if code != 0:
                reason = _strip_ansi(raw_buffer)[-_ERROR_TAIL:]
                if _is_daily_limit_error(reason):
                    yield _limit_error_update(final_text)
                else:
                    yield RunUpdate(
                        text=final_text,
                        done=True,
                        error=f"OpenCode CLI завершился с кодом {code}: {reason}",
                    )
                return
            yield final_text or "Готово."
            return

        cleaned = _clean_opencode_output(raw_buffer)
        if was_cancelled:
            yield RunUpdate(text=cleaned or "Остановлено.", done=True, cancelled=True)
            return

        if code != 0 and _is_daily_limit_error(_clean_opencode_output(raw_buffer)):
            yield _limit_error_update()
            return

        if code != 0 and not cleaned:
            yield RunUpdate(
                text="",
                done=True,
                error=f"OpenCode CLI завершился с кодом {code}: {_strip_ansi(raw_buffer)[:500]}",
            )
            return

        yield cleaned or "Готово."

    async def run_prompt(
        self,
        chat_id: ChatKey,
        prompt: str,
        *,
        mode: str | None = None,
        attachments: list[Path] | None = None,
    ) -> AsyncIterator[RunUpdate]:
        effective_mode = mode or self._config.mode
        session = self._sessions.load(chat_id)
        messages = list(session.messages or [])
        if not messages:
            messages = [self._system_message(mode=effective_mode)]
        prompt_with_note = with_attachment_note(prompt, attachments)
        messages.append({"role": "user", "content": prompt_with_note})

        full_prompt = self._build_prompt(messages[:-1], prompt_with_note)
        max_attempts = 3

        for attempt in range(1, max_attempts + 1):
            buffer = ""
            final_text = ""
            retry_error: str | None = None

            yield RunUpdate(text="", done=False, stage="Запускаю OpenCode")
            async for item in self._run_opencode(
                chat_id, full_prompt, mode=effective_mode, attachments=attachments
            ):
                if isinstance(item, RunUpdate):
                    if item.error or item.cancelled:
                        # Временный лимит (rate limit/429) — не повод останавливать
                        # задачу и уж тем более писать, что дневной лимит исчерпан.
                        if (
                            item.error
                            and not item.cancelled
                            and _is_transient_limit_error(item.error)
                            and attempt < max_attempts
                        ):
                            retry_error = item.error
                            break
                        yield item
                        return
                    if item.text and not item.done:
                        buffer = item.text
                    yield item
                else:
                    final_text = item

            if retry_error is not None:
                delay = 5.0 * attempt
                yield RunUpdate(
                    text="",
                    done=False,
                    stage=(
                        "Временный лимит OpenCode, "
                        f"повтор через {delay:.0f}с ({attempt + 1}/{max_attempts})"
                    ),
                )
                await asyncio.sleep(delay)
                continue

            final_text = (final_text or buffer).strip() or "Готово."
            messages.append({"role": "assistant", "content": final_text})
            session.messages = messages
            self._sessions.save(chat_id, session)
            yield RunUpdate(text=final_text, done=True)
            return
