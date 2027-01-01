from __future__ import annotations

import argparse
import asyncio
import logging
import os
import textwrap
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from .agent_base import RunUpdate
from .agent_factory import create_session_manager
from .attachments import is_image_filename, is_image_mime
from .config import BOT_COMMANDS, AppConfig, commands_help_text, load_config, provider_status_text
from .file_transfer import (
    FileTransferError,
    check_upload_size,
    format_size,
    is_upload_command,
    list_directory,
    parse_transfer_command,
    read_file_preview,
    resolve_upload_target,
    sanitize_filename,
    validate_download,
)
from .git_helpers import append_push_note, format_commit_reply
from .git_manager import GitManager
from .message_queue import ChatKey, MessageQueue
from .queue_store import QueueStore
from .resume_store import ResumeStore
from .model_catalog import list_models
from .model_switch import switch_model
from .network import enable_ipv4_only, telegram_transport
from .provider_switch import switch_provider
from .platform import check_supported_platform
from .runtime_settings import RuntimeSettings
from .service_reload import BotReloader, augment_prompt
from .stream_ui import deliver_streamed_reply
from .textutil import extract_command_payload, format_queue_error, split_message, working_status
from .topic_namer import TopicRegistry, build_topic_name
from .voice_transcriber import VoiceTranscriber
from .vk_bot import VkCursorBot

logger = logging.getLogger(__name__)

_SHELL_TIMEOUT_SEC = 120.0


def _retry_after_seconds(err: RetryAfter) -> float:
    raw = err.retry_after
    if hasattr(raw, "total_seconds"):
        return float(raw.total_seconds())
    return float(raw)


async def _send_with_retry(factory, *, attempts: int = 3):
    """Run an awaitable factory, waiting out Telegram flood control limits."""
    for attempt in range(attempts):
        try:
            return await factory()
        except RetryAfter as err:
            if attempt == attempts - 1:
                raise
            wait = _retry_after_seconds(err) + 1.0
            logger.warning("Telegram flood control: retry in %.0fs", wait)
            await asyncio.sleep(wait)


_MAX_SHELL_OUTPUT = 20000
_TOPIC_GONE_MARKERS = ("message thread not found", "topic_id_invalid", "topic not found")
_TOPIC_PROBE_TEXT = "\u2060"
_TOPIC_RECONCILE_MIN_AGE_SEC = 300.0


@dataclass
class _RestoredMessage:
    chat_id: int
    thread_id: int | None = None


class TelegramCursorBot:
    def __init__(
        self,
        config: AppConfig,
        *,
        sessions=None,
        git: GitManager | None = None,
        vk_bot: VkCursorBot | None = None,
        queue_store: QueueStore | None = None,
        runtime: RuntimeSettings | None = None,
    ) -> None:
        self._config = config
        self._sessions = sessions or create_session_manager(config)
        self._git = git or GitManager.from_config(config.workspace, config.git)
        self._vk_bot = vk_bot
        self._runtime = runtime
        self._reloader = BotReloader(config.workspace, config.service)
        self._vk_task: asyncio.Task[None] | None = None
        self._tg_app: Application | None = None
        self._topics = TopicRegistry(config.sessions_dir.parent / "topics.json")
        store = queue_store or QueueStore(config.sessions_dir.parent / "queue")
        self._queue_store = store
        self._resume_store = ResumeStore(config.sessions_dir.parent / "resume")
        self._queue = MessageQueue(
            max_size=config.bot.max_queue_size,
            store=store,
            queue_name="telegram",
        )
        self._queue.set_handler(self._process_user_message, on_error=self._notify_queue_error)
        voice_cfg = config.bot.voice
        self._voice_transcriber = (
            VoiceTranscriber(
                model=voice_cfg.model,
                language=voice_cfg.language,
                device=voice_cfg.device,
                compute_type=voice_cfg.compute_type,
                beam_size=voice_cfg.beam_size,
                best_of=voice_cfg.best_of,
                initial_prompt=voice_cfg.initial_prompt,
            )
            if voice_cfg.enabled
            else None
        )

    async def _notify_queue_error(
        self, payload: Update | int | _RestoredMessage, err: BaseException
    ) -> None:
        text = format_queue_error(err, max_length=self._config.bot.max_reply_length)
        if isinstance(payload, Update):
            if payload.message:
                chat_id = payload.effective_chat.id if payload.effective_chat else 0
                thread_id = payload.message.message_thread_id
                if thread_id and self._is_topic_gone(err):
                    await self._purge_topic_state(chat_id, thread_id)
                    return
                await self._send_chunks(payload, text)
            return
        if isinstance(payload, _RestoredMessage):
            chat_id = payload.chat_id
            thread_id = payload.thread_id
        else:
            chat_id = payload
            thread_id = None
        if thread_id and self._is_topic_gone(err):
            await self._purge_topic_state(chat_id, thread_id)
            return
        if self._tg_app is not None:
            bot = self._tg_app.bot
            for chunk in split_message(text, self._config.bot.max_reply_length):
                await _send_with_retry(lambda: bot.send_message(chat_id, chunk, message_thread_id=thread_id))

    @staticmethod
    def _is_topic_gone(err: BaseException) -> bool:
        text = str(err).lower()
        return any(marker in text for marker in _TOPIC_GONE_MARKERS)

    def _topic_keys(self, chat_id: int | None = None) -> list[tuple[int, int]]:
        keys: list[tuple[int, int]] = []
        try:
            paths = list(self._config.sessions_dir.glob("*.json"))
        except OSError:
            return keys
        for path in paths:
            stem = path.stem
            if ":" not in stem:
                continue
            chat_part, thread_part = stem.rsplit(":", 1)
            try:
                topic_chat_id = int(chat_part)
                thread_id = int(thread_part)
            except ValueError:
                continue
            if chat_id is not None and topic_chat_id != chat_id:
                continue
            keys.append((topic_chat_id, thread_id))
        return sorted(keys)

    async def _purge_topic_state(self, chat_id: int, thread_id: int) -> None:
        key = self._make_session_key(chat_id, thread_id)
        removed = 0
        try:
            removed = self._queue.clear(key)
            self._queue_store.clear_chat("telegram", key)
        except Exception:
            logger.exception("failed to clear queue for topic %s", key)
        try:
            await self._sessions.cancel_active(key)
        except Exception:
            logger.exception("failed to cancel active task for topic %s", key)
        try:
            await self._sessions.reset_chat(key)
        except Exception:
            logger.exception("failed to reset session for topic %s", key)
        try:
            self._resume_store.clear_chat(chat_id, thread_id)
        except Exception:
            logger.exception("failed to clear pending resume tasks for topic %s", key)
        self._topics.forget(chat_id, thread_id)
        logger.info("Server state for topic %s cleared (queued messages: %d)", key, removed)

    async def _probe_topic(self, bot, chat_id: int, thread_id: int) -> bool | None:
        try:
            message = await bot.send_message(
                chat_id=chat_id,
                text=_TOPIC_PROBE_TEXT,
                message_thread_id=thread_id,
                disable_notification=True,
            )
        except Exception as err:
            if self._is_topic_gone(err):
                return False
            logger.warning("topic probe failed for %s:%s: %s", chat_id, thread_id, err)
            return None
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message.message_id)
        except Exception as err:
            logger.warning(
                "failed to delete topic probe message %s:%s: %s", chat_id, thread_id, err
            )
        return True

    async def _reconcile_topics(self, bot) -> None:
        for chat_id, thread_id in self._topic_keys():
            if thread_id == 1:
                continue
            path = self._config.sessions_dir / f"{chat_id}:{thread_id}.json"
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                age = 0.0
            if age < _TOPIC_RECONCILE_MIN_AGE_SEC:
                continue
            alive = await self._probe_topic(bot, chat_id, thread_id)
            if alive is False:
                logger.info("Topic %s:%s no longer exists — cleaning server state", chat_id, thread_id)
                await self._purge_topic_state(chat_id, thread_id)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = context.error
        if err is not None and self._is_topic_gone(err) and isinstance(update, Update):
            if update.effective_chat is not None and update.message is not None:
                thread_id = update.message.message_thread_id
                if thread_id:
                    await self._purge_topic_state(update.effective_chat.id, thread_id)
                    return
        logger.error("Unhandled exception in handler", exc_info=err)

    async def _authorized(self, update: Update) -> bool:
        user = update.effective_user
        if user is None:
            return False
        allowed = self._config.telegram.allowed_user_ids
        if not allowed:
            return True
        return user.id in allowed

    async def _deny(self, update: Update) -> None:
        if update.message:
            await update.message.reply_text("Доступ запрещён. Добавьте свой Telegram user id в config.yaml.")

    @staticmethod
    def _thread_id(update: Update) -> int | None:
        if update.message is not None:
            return update.message.message_thread_id
        return None

    @staticmethod
    def _make_session_key(chat_id: int, thread_id: int | None) -> ChatKey:
        return chat_id if thread_id is None else f"{chat_id}:{thread_id}"

    def _session_key(self, update: Update) -> ChatKey:
        chat_id = update.effective_chat.id if update.effective_chat else 0
        return self._make_session_key(chat_id, self._thread_id(update))

    async def _topic_project_name(
        self,
        chat_id: int | None = None,
        thread_id: int | None = None,
        project: str | None = None,
    ) -> str:
        if project:
            return project
        if chat_id is not None and thread_id is not None:
            stored = self._topics.project_for(chat_id, thread_id)
            if stored:
                return stored
        if chat_id is not None:
            last = self._topics.last_project(chat_id)
            if last:
                return last
        default = Path(self._config.workspace).name or "workspace"
        try:
            if await self._git.is_repo():
                name = await self._git.repo_name()
                if name:
                    return name
        except Exception:
            logger.exception("failed to detect project name for topic title")
        return default

    async def _refresh_topic_title(
        self,
        chat_id: int,
        thread_id: int | None,
        change: str = "",
        project: str | None = None,
    ) -> None:
        if thread_id is None or thread_id == 1 or self._tg_app is None:
            return
        number = self._topics.number_for(chat_id, thread_id)
        project_name = await self._topic_project_name(chat_id, thread_id, project)
        name = build_topic_name(number, project_name, change)
        try:
            await self._tg_app.bot.edit_forum_topic(
                chat_id=chat_id,
                message_thread_id=thread_id,
                name=name,
            )
        except Exception as err:
            if self._is_topic_gone(err):
                return
            logger.warning(
                "failed to rename topic %s:%s: %s", chat_id, thread_id, err
            )

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if update.message:
            text = f"{self._config.bot.welcome_message.rstrip()}\n\n{commands_help_text()}"
            await update.message.reply_text(text)

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        chat_key = self._session_key(update)
        await self._sessions.reset_chat(chat_key)
        chat_id = update.effective_chat.id if update.effective_chat else 0
        self._resume_store.clear_chat(chat_id, self._thread_id(update))
        if update.message:
            await update.message.reply_text(f"Новая сессия {self._config.provider_label}. История и git-чекпоинт сброшены.")

    async def on_resume_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        if not await self._authorized(update):
            try:
                await query.answer("Доступ запрещён.", show_alert=True)
            except Exception:
                pass
            return

        data = query.data or ""
        task_id = data.split(":", 1)[1] if ":" in data else ""
        message = query.message
        if message is not None:
            chat_id = message.chat_id
        elif update.effective_chat is not None:
            chat_id = update.effective_chat.id
        else:
            chat_id = 0
        task = self._resume_store.take(task_id, chat_id=chat_id)
        if task is None:
            try:
                await query.answer("Задача уже продолжена или кнопка устарела.", show_alert=True)
            except Exception:
                pass
            return

        try:
            await query.answer("Продолжаю задачу…")
        except Exception:
            pass
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        chat_key = self._make_session_key(task.chat_id, task.thread_id)
        lock = self._sessions.lock_for(chat_key)
        status = await self._queue.enqueue(
            chat_key,
            _RestoredMessage(task.chat_id, task.thread_id),
            task.user_text,
            running=lock.locked(),
            persist_meta={
                "type": "telegram",
                "chat_id": task.chat_id,
                "thread_id": task.thread_id,
            },
            attachments=[Path(path) for path in task.attachments],
        )
        if status and self._tg_app is not None:
            bot = self._tg_app.bot
            await _send_with_retry(
                lambda: bot.send_message(
                    task.chat_id,
                    status,
                    message_thread_id=task.thread_id,
                )
            )

    async def cmd_topic(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message or update.effective_chat is None:
            return

        chat = update.effective_chat
        if chat.type not in {"group", "supergroup"}:
            await update.message.reply_text(
                "Команда /topic работает в группе с включёнными топиками. "
                "Добавьте бота в такую группу и выдайте право управлять топиками."
            )
            return
        if not chat.is_forum:
            await update.message.reply_text(
                "В этой группе не включены топики. Включите «Темы» в настройках группы, "
                "затем снова выполните /topic."
            )
            return

        project = await self._topic_project_name(chat.id)
        custom = " ".join(context.args).strip()
        number = self._topics.reserve(chat.id)
        name = build_topic_name(number, project, custom)
        try:
            topic = await context.bot.create_forum_topic(chat_id=chat.id, name=name)
        except Exception as err:
            self._topics.release(chat.id, number)
            logger.exception("create forum topic failed")
            await update.message.reply_text(
                f"❌ Не удалось создать топик: {err}\n"
                "Проверьте, что бот администратор с правом «Управление темами»."
            )
            return

        self._topics.bind(chat.id, topic.message_thread_id, number)
        self._topics.set_project(chat.id, topic.message_thread_id, project)
        await self._sessions.reset_chat(self._make_session_key(chat.id, topic.message_thread_id))
        try:
            await context.bot.send_message(
                chat.id,
                f"🧵 Топик «{name}» создан. Это отдельный диалог: у него своя история, "
                "очередь и git-чекпоинт. Пишите задачи сюда.",
                message_thread_id=topic.message_thread_id,
            )
        except Exception:
            logger.exception("failed to send message into new topic")

    async def cmd_topics(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message or update.effective_chat is None:
            return

        chat = update.effective_chat
        filter_chat = chat.id if chat.type in {"group", "supergroup"} else None
        keys = self._topic_keys(filter_chat)
        if not keys:
            await update.message.reply_text("Топиков с серверным состоянием нет.")
            return

        lines = ["Топики с серверным состоянием:"]
        for topic_chat_id, thread_id in keys:
            key = self._make_session_key(topic_chat_id, thread_id)
            path = self._config.sessions_dir / f"{key}.json"
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            try:
                session = self._sessions.load_session(key)
            except Exception:
                session = None
            turns = session.turn_count if session is not None else 0
            last = (session.last_user_message or "") if session is not None else ""
            last = " ".join(last.split())
            if len(last) > 60:
                last = last[:57] + "…"
            queued = self._queue.size(key)
            label = (
                str(thread_id)
                if filter_chat is not None
                else f"{topic_chat_id}:{thread_id}"
            )
            when = time.strftime("%d.%m %H:%M", time.localtime(mtime)) if mtime else "—"
            parts = [f"{label} — {when}"]
            if turns:
                parts.append(f"ходов {turns}")
            if queued:
                parts.append(f"очередь {queued}")
            if last:
                parts.append(f"«{last}»")
            lines.append(" | ".join(parts))
        lines.append("Удалить топик и очистить состояние: /topicdelete <id>")
        for chunk in split_message("\n".join(lines), self._config.bot.max_reply_length):
            await _send_with_retry(lambda: update.message.reply_text(chunk))

    async def cmd_topicdelete(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message or update.effective_chat is None:
            return

        chat = update.effective_chat
        if chat.type not in {"group", "supergroup"}:
            await update.message.reply_text("Команда работает в группе с включёнными топиками.")
            return
        if not chat.is_forum:
            await update.message.reply_text("В этой группе не включены топики.")
            return

        if context.args:
            try:
                thread_id = int(context.args[0])
            except ValueError:
                await update.message.reply_text("Использование: /topicdelete <id>. Список: /topics")
                return
        else:
            thread_id = update.message.message_thread_id
            if thread_id is None:
                await update.message.reply_text(
                    "Укажите id топика: /topicdelete <id>. Список: /topics"
                )
                return

        current_thread = update.message.message_thread_id
        if thread_id == 1:
            await self._purge_topic_state(chat.id, thread_id)
            await update.message.reply_text(
                "General-топик нельзя удалить. Серверное состояние очищено."
            )
            return

        already_gone = False
        try:
            await context.bot.delete_forum_topic(chat_id=chat.id, message_thread_id=thread_id)
        except Exception as err:
            if not self._is_topic_gone(err):
                logger.exception("delete forum topic failed")
                await update.message.reply_text(f"❌ Не удалось удалить топик: {err}")
                return
            already_gone = True

        await self._purge_topic_state(chat.id, thread_id)
        text = (
            f"Топик {thread_id} уже удалён в Telegram. Серверное состояние очищено."
            if already_gone
            else f"Топик {thread_id} удалён. Серверное состояние очищено."
        )
        if thread_id == current_thread:
            await context.bot.send_message(chat.id, text)
        else:
            await update.message.reply_text(text)

    async def cmd_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        if not context.args or context.args[0] not in {"agent", "plan"}:
            await update.message.reply_text("Использование: /mode agent | plan")
            return
        self._config.mode = context.args[0]
        if self._config.cursor is not None:
            self._config.cursor.mode = context.args[0]
        if self._config.openrouter is not None:
            self._config.openrouter.mode = context.args[0]
        if self._config.openrouter_cli is not None:
            self._config.openrouter_cli.mode = context.args[0]
        if self._config.opencode_cli is not None:
            self._config.opencode_cli.mode = context.args[0]
        if self._runtime is not None:
            self._runtime.save_mode(context.args[0])
        await update.message.reply_text(f"Режим по умолчанию: {context.args[0]}")

    async def cmd_provider(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return

        queues = (self._queue,)
        if self._vk_bot is not None:
            queues = (self._queue, self._vk_bot._queue)

        new_provider = context.args[0].strip().lower() if context.args else None
        new_sessions, message = await switch_provider(
            self._config,
            self._sessions,
            new_provider,
            queues=queues,
            runtime=self._runtime,
        )
        if new_sessions is not None:
            self._sessions = new_sessions
            if self._vk_bot is not None:
                self._vk_bot._sessions = new_sessions
        await update.message.reply_text(message)

    async def cmd_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return

        queues = (self._queue,)
        if self._vk_bot is not None:
            queues = (self._queue, self._vk_bot._queue)

        new_model = " ".join(context.args).strip() if context.args else None
        message = await switch_model(
            self._config,
            self._sessions,
            new_model,
            queues=queues,
            runtime=self._runtime,
        )
        await update.message.reply_text(message)

    async def cmd_models(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return

        query = " ".join(context.args).strip() or None
        try:
            await update.message.chat.send_action(ChatAction.TYPING)
        except Exception:
            pass
        text = await list_models(self._config, query)
        await self._send_chunks(update, text)

    async def _files_enabled(self, update: Update) -> bool:
        if self._config.bot.files.enabled:
            return True
        if update.message:
            await update.message.reply_text(
                "Работа с файлами отключена в config.yaml (bot.files.enabled)."
            )
        return False

    async def cmd_ls(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message or not await self._files_enabled(update):
            return

        raw = " ".join(context.args).strip()
        try:
            text = list_directory(raw, self._config.workspace, self._config.bot.files)
        except FileTransferError as err:
            text = f"❌ {err}"
        if not raw:
            text += (
                "\n\nПодсказка: /ls <путь> — можно смотреть любой каталог, "
                "например /ls /root или /ls .."
            )
        await self._send_chunks(update, text)

    async def cmd_sh(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return

        command = " ".join(context.args).strip()
        if not command:
            await update.message.reply_text(
                "Использование: /sh <команда>\n"
                "Например: /sh ls /root или /sh df -h\n"
                "Рабочая директория — workspace, но абсолютные пути доступны."
            )
            return

        try:
            await update.message.chat.send_action(ChatAction.TYPING)
        except Exception:
            pass

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=self._config.workspace,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            await update.message.reply_text(f"❌ Не удалось запустить команду: {err}")
            return

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=_SHELL_TIMEOUT_SEC
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            await update.message.reply_text(
                f"❌ Таймаут {_SHELL_TIMEOUT_SEC:.0f}с: команда прервана"
            )
            return

        out = (stdout or b"").decode(errors="replace")
        err = (stderr or b"").decode(errors="replace")
        code = proc.returncode or 0
        parts = [f"exit_code={code}"]
        if out:
            parts.append(out)
        if err:
            parts.append(f"stderr:\n{err}")
        text = "\n".join(parts)
        if len(text) > _MAX_SHELL_OUTPUT:
            text = text[-_MAX_SHELL_OUTPUT:]
            text = "… [обрезано]\n" + text
        await self._send_chunks(update, text)

    async def cmd_cat(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message or not await self._files_enabled(update):
            return

        raw = extract_command_payload(update.message.text or "", "cat") or " ".join(context.args).strip()
        if not raw:
            await update.message.reply_text("Использование: /cat <путь к файлу>")
            return
        try:
            text = read_file_preview(raw, self._config.workspace, self._config.bot.files)
        except FileTransferError as err:
            text = f"❌ {err}"
        await self._send_chunks(update, text)

    async def cmd_download(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message or not await self._files_enabled(update):
            return

        raw = (
            extract_command_payload(update.message.text or "", "download")
            or " ".join(context.args).strip()
        )
        if not raw:
            await update.message.reply_text("Использование: /download <путь к файлу>")
            return
        try:
            path = validate_download(raw, self._config.workspace, self._config.bot.files)
        except FileTransferError as err:
            await update.message.reply_text(f"❌ {err}")
            return

        size = path.stat().st_size
        await update.message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
        try:
            with path.open("rb") as handle:
                await update.message.reply_document(
                    document=handle,
                    filename=path.name,
                    caption=f"📄 {path} · {format_size(size)}",
                )
        except Exception as err:
            logger.exception("telegram file download failed: %s", path)
            await update.message.reply_text(f"❌ Не удалось отправить файл: {err}")

    async def cmd_upload(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message or not await self._files_enabled(update):
            return
        await update.message.reply_text(
            "Отправьте файл документом с подписью:\n"
            "/upload <каталог на сервере>\n\n"
            "Например: /upload /var/log\n"
            "Если указать путь с расширением (`/upload src/data.txt`), файл будет сохранён под этим именем.\n"
            "Без пути файл попадёт в корень workspace.\n\n"
            "Фотографию или изображение можно отправить без /upload — "
            "тогда бот передаст её агенту вместе с подписью."
        )

    async def on_file(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return

        message = update.message
        document = message.document
        photo = message.photo[-1] if message.photo else None
        if document is None and photo is None:
            return

        caption = (message.caption or "").strip()
        if is_upload_command(caption):
            if not await self._files_enabled(update):
                return
            await self._save_uploaded_file(message, context, caption)
            return

        image_document = document is not None and (
            is_image_mime(document.mime_type) or is_image_filename(document.file_name)
        )
        if photo is None and not image_document:
            await message.reply_text(
                "Чтобы сохранить файл на сервере, добавьте к нему подпись:\n"
                "/upload <каталог>\n"
                "Например: /upload /var/log"
            )
            return

        if not self._config.bot.images.enabled:
            await message.reply_text(
                "Отправка изображений агенту отключена в config.yaml "
                "(bot.images.enabled)."
            )
            return

        try:
            target = await self._save_telegram_image(message, context)
        except FileTransferError as err:
            await message.reply_text(f"❌ {err}")
            return
        except Exception as err:
            logger.exception("telegram image download failed")
            await message.reply_text(f"❌ Не удалось получить изображение: {err}")
            return

        user_text = caption or (
            "Пользователь прислал изображение без текста. "
            "Посмотри его и опиши, что на нём."
        )
        await self._enqueue_text(update, user_text, attachments=[target])

    async def _save_uploaded_file(
        self,
        message,
        context: ContextTypes.DEFAULT_TYPE,
        caption: str,
    ) -> None:
        document = message.document
        photo = message.photo[-1] if message.photo else None
        if document is not None:
            file_id = document.file_id
            file_size = document.file_size or 0
            filename = document.file_name or f"document_{document.file_unique_id}.bin"
        else:
            assert photo is not None
            file_id = photo.file_id
            file_size = photo.file_size or 0
            filename = f"photo_{photo.file_unique_id}.jpg"

        _, raw = parse_transfer_command(caption)
        try:
            check_upload_size(file_size, self._config.bot.files)
            target = resolve_upload_target(
                raw,
                filename,
                self._config.workspace,
                restrict_to_workspace=self._config.bot.files.restrict_to_workspace,
            )
            tg_file = await context.bot.get_file(file_id)
            tmp = target.with_name(target.name + ".part")
            try:
                await tg_file.download_to_drive(custom_path=str(tmp))
                check_upload_size(tmp.stat().st_size, self._config.bot.files)
                os.replace(tmp, target)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        except FileTransferError as err:
            await message.reply_text(f"❌ {err}")
            return
        except Exception as err:
            logger.exception("telegram file upload failed")
            await message.reply_text(f"❌ Не удалось сохранить файл: {err}")
            return

        size = target.stat().st_size
        await message.reply_text(
            f"✅ Сохранено: {target}\nРазмер: {format_size(size)}"
        )

    def _attachments_dir(self, chat_key: ChatKey) -> Path:
        safe = str(chat_key).replace(":", "_").replace("/", "_")
        directory = self._config.sessions_dir.parent / "attachments" / safe
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    async def _save_telegram_image(
        self, message, context: ContextTypes.DEFAULT_TYPE
    ) -> Path:
        images = self._config.bot.images
        document = message.document
        photo = message.photo[-1] if message.photo else None
        if photo is not None:
            file_id = photo.file_id
            file_size = photo.file_size or 0
            filename = f"photo_{photo.file_unique_id}.jpg"
        else:
            assert document is not None
            file_id = document.file_id
            file_size = document.file_size or 0
            filename = sanitize_filename(
                document.file_name or f"image_{document.file_unique_id}",
                "image.jpg",
            )

        limit = int(images.max_mb * 1024 * 1024)
        if file_size and file_size > limit:
            raise FileTransferError(
                f"Изображение слишком большое: {format_size(file_size)} "
                f"(лимит {format_size(limit)})."
            )

        chat_key = self._make_session_key(
            message.chat_id, message.message_thread_id
        )
        directory = self._attachments_dir(chat_key)
        target = directory / f"{int(time.time() * 1000)}_{filename}"

        tg_file = await context.bot.get_file(file_id)
        await tg_file.download_to_drive(custom_path=str(target))
        size = target.stat().st_size
        if size > limit:
            target.unlink(missing_ok=True)
            raise FileTransferError(
                f"Изображение слишком большое: {format_size(size)} "
                f"(лимит {format_size(limit)})."
            )
        return target

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        git_on = self._config.git.enabled and await self._git.is_repo()
        gh = "токен задан" if self._config.git.github_token else "токен не задан"
        text = textwrap.dedent(
            f"""
            {provider_status_text(self._config)}
            workspace: {self._config.workspace}
            model: {self._config.model}
            mode: {self._config.mode}
            git: {"включён" if git_on else "выкл / не репозиторий"}
            auto_commit: {self._config.git.auto_commit}
            auto_push: {self._config.git.auto_push}
            github: {gh}
            """
        ).strip()
        await update.message.reply_text(text)

    async def cmd_git(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        if not self._config.git.enabled:
            await update.message.reply_text("Git отключён в config.yaml")
            return
        await update.message.reply_text(await self._git.status_summary())

    async def cmd_push(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        if not self._config.git.enabled:
            await update.message.reply_text("Git отключён в config.yaml")
            return
        if not self._config.git.github_token:
            await update.message.reply_text("Задайте git.github_token: ${GITHUB_TOKEN} в config.yaml и .env")
            return
        result = await self._git.push()
        prefix = "✅" if result.ok else "❌"
        await update.message.reply_text(f"{prefix} {result.message}")

    async def cmd_pull(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        if not self._config.git.enabled:
            await update.message.reply_text("Git отключён в config.yaml")
            return
        if not self._config.git.github_token:
            await update.message.reply_text("Задайте git.github_token: ${GITHUB_TOKEN} в config.yaml и .env")
            return
        start_sha = await self._reloader.snapshot_sha(self._git) if self._reloader.enabled() else None
        result = await self._git.pull()
        prefix = "✅" if result.ok else "❌"
        await update.message.reply_text(f"{prefix} {result.message}")
        if result.ok:
            message = update.message

            async def notify(text: str) -> None:
                await message.reply_text(text)

            await self._reloader.restart_after_pull(git=self._git, start_sha=start_sha, notify=notify)

    async def cmd_queue(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        chat_key = self._session_key(update)
        pending = self._queue.size(chat_key)
        if pending == 0:
            await update.message.reply_text("Очередь пуста.")
        else:
            word = "сообщение" if pending == 1 else "сообщения" if 2 <= pending <= 4 else "сообщений"
            await update.message.reply_text(f"В очереди: {pending} {word}.")

    async def _stop_chat(self, chat_id: ChatKey) -> str:
        lock = self._sessions.lock_for(chat_id)
        running = lock.locked()

        canceled = False
        if running:
            canceled = await self._sessions.cancel_active(chat_id)

        cleared = self._queue.clear(chat_id)

        rolled_back = False
        if running and self._config.git.enabled and await self._git.is_repo():
            session = self._sessions.load_session(chat_id)
            checkpoint = session.git_checkpoint
            if checkpoint:
                try:
                    async with lock:
                        await self._git.rollback(checkpoint)
                        self._sessions.clear_git_checkpoint(chat_id)
                    rolled_back = True
                except Exception as err:
                    logger.exception("git rollback on stop failed")
                    return f"⚠️ Остановлено, но откат не удался: {err}"

        parts: list[str] = []
        if canceled:
            parts.append("текущая задача прервана")
        if cleared:
            word = "сообщение" if cleared == 1 else "сообщения" if 2 <= cleared <= 4 else "сообщений"
            parts.append(f"из очереди удалено {cleared} {word}")
        if rolled_back:
            parts.append("изменения откачены")
        if not parts:
            return "Нечего останавливать — нет активной задачи и очередь пуста."
        return "✅ " + "; ".join(parts) + "."

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        chat_key = self._session_key(update)
        msg = await self._stop_chat(chat_key)
        await update.message.reply_text(msg)

    async def cmd_commit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        if not self._config.git.enabled:
            await update.message.reply_text("Git отключён в config.yaml")
            return
        if not await self._git.is_repo():
            await update.message.reply_text("workspace не является git-репозиторием")
            return

        chat_key = self._session_key(update)
        full_text = update.message.text or ""
        payload = extract_command_payload(full_text, "commit")
        if payload:
            message = payload
        elif context.args:
            message = " ".join(context.args)
        else:
            session = self._sessions.load_session(chat_key)
            message = session.last_user_message or ""
            if not message:
                await update.message.reply_text("Использование: /commit <сообщение>")
                return
            message = GitManager.format_commit_message(
                message,
                prefix=self._config.git.commit_prefix,
                max_length=self._config.git.max_commit_message_length,
            )

        result = await self._git.commit(message)
        if result.ok:
            self._sessions.clear_git_checkpoint(chat_key)
        await update.message.reply_text(
            await format_commit_reply(self._git, result, self._config.git)
        )

    async def cmd_undo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return
        if not self._config.git.enabled:
            await update.message.reply_text("Git отключён в config.yaml")
            return
        if not await self._git.is_repo():
            await update.message.reply_text("workspace не является git-репозиторием")
            return

        chat_key = self._session_key(update)
        session = self._sessions.load_session(chat_key)
        if not session.git_checkpoint:
            await update.message.reply_text("Нет точки отката для последнего сообщения.")
            return

        lock = self._sessions.lock_for(chat_key)
        if lock.locked():
            await update.message.reply_text("Подождите — сейчас выполняется задача из очереди.")
            return

        async with lock:
            try:
                msg = await self._git.rollback(session.git_checkpoint)
            except Exception as err:
                logger.exception("git rollback failed")
                await update.message.reply_text(f"❌ Откат не удался: {err}")
                return

            self._sessions.clear_git_checkpoint(chat_key)
            await update.message.reply_text(f"✅ {msg}")

    async def _send_chunks(self, update: Update, text: str) -> None:
        if not update.message:
            return
        limit = self._config.bot.max_reply_length
        for chunk in split_message(text, limit):
            await _send_with_retry(lambda: update.message.reply_text(chunk))

    async def _stream_reply(
        self,
        update: Update | None,
        stream,
        *,
        chat_id: int | None = None,
        thread_id: int | None = None,
        status=None,
        started_at: float | None = None,
        initial_stage: str | None = "Запуск агента",
        send_error: Callable[[str, RunUpdate], Awaitable[None]] | None = None,
    ) -> RunUpdate | None:
        if update is not None:
            if not update.message:
                return None
            chat_id = update.effective_chat.id if update.effective_chat else 0
            thread_id = update.message.message_thread_id

            async def send_text(text: str) -> None:
                await self._send_chunks(update, text)
        else:
            if chat_id is None or self._tg_app is None:
                return None
            bot = self._tg_app.bot

            async def send_text(text: str) -> None:
                for chunk in split_message(text, self._config.bot.max_reply_length):
                    await _send_with_retry(lambda: bot.send_message(chat_id, chunk, message_thread_id=thread_id))

        task_started_at = started_at if started_at is not None else time.monotonic()
        if status is None:
            if update is not None and update.message:
                status = await update.message.reply_text(
                    working_status(self._config.provider_label, task_started_at, initial_stage)
                )
            elif chat_id is not None and self._tg_app is not None:
                status = await self._tg_app.bot.send_message(
                    chat_id,
                    working_status(self._config.provider_label, task_started_at, initial_stage),
                    message_thread_id=thread_id,
                )
            else:
                return None

        async def edit_status(_msg_id: str, text: str) -> None:
            await _send_with_retry(lambda: status.edit_text(text))

        async def delete_status(_msg_id: str) -> None:
            await status.delete()

        return await deliver_streamed_reply(
            stream,
            provider_label=self._config.provider_label,
            max_reply_length=self._config.bot.max_reply_length,
            stream_edit_interval_sec=self._config.bot.stream_edit_interval_sec,
            send_text=send_text,
            edit_status=edit_status,
            delete_status=delete_status,
            status_message_id=str(status.message_id),
            started_at=task_started_at,
            initial_stage=initial_stage,
            send_error=send_error,
        )

    async def _maybe_auto_commit(
        self, chat_id: int, user_text: str
    ) -> tuple[str, str] | None:
        if not self._config.git.enabled or not self._config.git.auto_commit:
            return None
        if not await self._git.is_repo():
            return None
        if not await self._git.has_changes():
            return None

        message = GitManager.format_commit_message(
            user_text,
            prefix=self._config.git.commit_prefix,
            max_length=self._config.git.max_commit_message_length,
        )
        result = await self._git.commit(message)
        if result.ok:
            note = await append_push_note(self._git, result.message, self._config.git)
            return note, message
        logger.warning("auto-commit failed: %s", result.message)
        return None

    async def _process_user_message(
        self,
        payload: Update | int | _RestoredMessage,
        user_text: str,
        attachments: list[Path] | None = None,
    ) -> None:
        thread_id: int | None = None
        if isinstance(payload, Update):
            if not payload.message:
                return
            chat_id = payload.effective_chat.id if payload.effective_chat else 0
            thread_id = payload.message.message_thread_id
            update = payload

            async def reply_text(text: str):
                return await update.message.reply_text(text)

            async def send_typing() -> None:
                await update.message.chat.send_action(ChatAction.TYPING)
        elif isinstance(payload, _RestoredMessage):
            chat_id = payload.chat_id
            thread_id = payload.thread_id
            update = None
            if self._tg_app is None:
                logger.error("cannot process restored telegram message: bot not initialized")
                return
            bot = self._tg_app.bot

            async def reply_text(text: str):
                return await bot.send_message(chat_id, text, message_thread_id=thread_id)

            async def send_typing() -> None:
                await bot.send_chat_action(
                    chat_id, ChatAction.TYPING, message_thread_id=thread_id
                )
        else:
            chat_id = payload
            update = None
            if self._tg_app is None:
                logger.error("cannot process restored telegram message: bot not initialized")
                return
            bot = self._tg_app.bot

            async def reply_text(text: str):
                return await bot.send_message(chat_id, text)

            async def send_typing() -> None:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)

        chat_key = self._make_session_key(chat_id, thread_id)

        started_at = time.monotonic()
        status = await reply_text(
            working_status(self._config.provider_label, started_at, "Принято сообщение")
        )

        async def set_stage(stage: str) -> None:
            try:
                await status.edit_text(
                    working_status(self._config.provider_label, started_at, stage)
                )
            except Exception:
                pass

        prompt = augment_prompt(
            self._config.bot.system_prefix,
            user_text,
            include_reload_hint=self._reloader.enabled(),
        )
        start_sha: str | None = None

        lock = self._sessions.lock_for(chat_key)
        async with lock:
            if self._config.git.enabled:
                if not await self._git.is_repo():
                    await reply_text(
                        "⚠️ workspace не git-репозиторий — /undo и авто-коммит недоступны."
                    )
                else:
                    try:
                        await set_stage("Создаю git-чекпоинт")
                        if await self._git.has_changes():
                            salvage = GitManager.format_commit_message(
                                "автосохранение изменений перед задачей",
                                prefix=self._config.git.commit_prefix,
                                max_length=self._config.git.max_commit_message_length,
                            )
                            saved = await self._git.commit(salvage)
                            if saved.ok:
                                logger.info("salvaged uncommitted changes: %s", saved.message)
                        checkpoint = await self._git.create_checkpoint(chat_key)
                        self._sessions.set_git_checkpoint(chat_key, checkpoint, user_text)
                        if self._reloader.enabled():
                            start_sha = checkpoint.head_sha if checkpoint else await self._reloader.snapshot_sha(self._git)
                    except Exception as err:
                        logger.exception("git checkpoint failed")
                        await status.edit_text(f"❌ Git checkpoint: {err}")
                        return
            elif self._reloader.enabled():
                start_sha = await self._reloader.snapshot_sha(self._git)

            await send_typing()
            await set_stage("Запуск агента")
            last_project: str | None = None
            last_write_project: str | None = None
            raw_stream = self._sessions.run_prompt(
                chat_key,
                prompt,
                mode=self._config.mode,
                attachments=attachments,
            )

            async def tracked_stream():
                nonlocal last_project, last_write_project
                async for item in raw_stream:
                    if item.project:
                        last_project = item.project
                        if item.project_write:
                            last_write_project = item.project
                    yield item

            async def send_error(text: str, item: RunUpdate) -> None:
                reply_markup = None
                if item.limit_exceeded:
                    try:
                        task_id = self._resume_store.add(
                            chat_id,
                            thread_id,
                            user_text,
                            attachments,
                        )
                        reply_markup = InlineKeyboardMarkup(
                            [
                                [
                                    InlineKeyboardButton(
                                        "Продолжить",
                                        callback_data=f"resume:{task_id}",
                                    )
                                ]
                            ]
                        )
                    except Exception:
                        logger.exception("failed to save pending resume task")

                if update is not None and update.message is not None:
                    await _send_with_retry(
                        lambda: update.message.reply_text(
                            text,
                            reply_markup=reply_markup,
                        )
                    )
                elif self._tg_app is not None:
                    bot = self._tg_app.bot
                    await _send_with_retry(
                        lambda: bot.send_message(
                            chat_id,
                            text,
                            message_thread_id=thread_id,
                            reply_markup=reply_markup,
                        )
                    )
                else:
                    await reply_text(text)

            final = await self._stream_reply(
                update,
                tracked_stream(),
                chat_id=chat_id,
                thread_id=thread_id,
                status=status,
                started_at=started_at,
                initial_stage="Запуск агента",
                send_error=send_error,
            )

            if final and not final.error and not final.cancelled:
                change_hint = user_text
                if self._config.git.enabled:
                    committed = await self._maybe_auto_commit(chat_id, user_text)
                    if committed:
                        note, message = committed
                        await reply_text(f"📌 {note}")
                        prefix = self._config.git.commit_prefix.strip()
                        if prefix and message.startswith(prefix):
                            message = message[len(prefix):].strip()
                        change_hint = message
                topic_project = last_write_project or last_project
                if topic_project and thread_id is not None and thread_id != 1:
                    self._topics.set_project(chat_id, thread_id, topic_project)
                await self._refresh_topic_title(
                    chat_id, thread_id, change_hint, project=topic_project
                )

            await self._reloader.maybe_restart_after_task(
                git=self._git,
                start_sha=start_sha,
                final=final,
                notify=reply_text,
            )

    async def _enqueue_text(
        self,
        update: Update,
        user_text: str,
        attachments: list[Path] | None = None,
    ) -> None:
        if not update.message:
            return

        chat_id = update.effective_chat.id if update.effective_chat else 0
        thread_id = self._thread_id(update)
        chat_key = self._make_session_key(chat_id, thread_id)
        lock = self._sessions.lock_for(chat_key)
        status = await self._queue.enqueue(
            chat_key,
            update,
            user_text,
            running=lock.locked(),
            persist_meta={
                "type": "telegram",
                "chat_id": chat_id,
                "thread_id": thread_id,
            },
            attachments=attachments,
        )
        if status:
            await update.message.reply_text(status)

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message or not update.message.text:
            return

        user_text = update.message.text.strip()
        if not user_text:
            return
        await self._enqueue_text(update, user_text)

    async def on_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._authorized(update):
            await self._deny(update)
            return
        if not update.message:
            return

        voice_cfg = self._config.bot.voice
        if not voice_cfg.enabled or self._voice_transcriber is None:
            await update.message.reply_text("Распознавание голоса отключено в config.yaml.")
            return

        voice = update.message.voice
        if voice is None:
            return

        await update.message.chat.send_action(ChatAction.TYPING)
        status_msg = await update.message.reply_text("🎤 Распознаю голосовое сообщение…")

        try:
            tg_file = await context.bot.get_file(voice.file_id)
            data = bytes(await tg_file.download_as_bytearray())
            result = await self._voice_transcriber.transcribe_bytes(data, suffix=".ogg")
        except Exception as err:
            logger.exception("voice transcription failed")
            await status_msg.edit_text(f"❌ Не удалось распознать голос: {err}")
            return

        user_text = result.text.strip()
        if not user_text:
            await status_msg.edit_text("❌ Не удалось распознать текст в голосовом сообщении.")
            return

        if voice_cfg.show_recognized_text:
            preview = user_text if len(user_text) <= 500 else user_text[:497] + "…"
            await status_msg.edit_text(f"🎤 Распознано: {preview}")
        else:
            await status_msg.delete()

        await self._enqueue_text(update, user_text)

    async def post_init(self, application: Application) -> None:
        self._tg_app = application
        commands = [BotCommand(command=name, description=desc) for name, desc in BOT_COMMANDS]
        scopes = (
            ("default", None),
            ("all_private_chats", BotCommandScopeAllPrivateChats()),
            ("all_group_chats", BotCommandScopeAllGroupChats()),
        )
        updated = 0
        for scope_name, scope in scopes:
            try:
                await application.bot.set_my_commands(commands, scope=scope)
                updated += 1
            except Exception as exc:
                logger.warning("Не удалось обновить подсказки команд (%s): %s", scope_name, exc)
        if updated:
            logger.info(
                "Подсказки команд Telegram обновлены (%d шт., областей: %d)",
                len(commands),
                updated,
            )
        await self._sessions.start()
        await self._reconcile_topics(application.bot)
        await self._queue.restore(
            lambda meta: _RestoredMessage(
                int(meta["chat_id"]),
                int(meta["thread_id"]) if meta.get("thread_id") is not None else None,
            )
        )
        if self._vk_bot is not None:
            await self._vk_bot.restore_queue()
            self._vk_task = asyncio.create_task(self._vk_bot.poll_loop())
        logger.info("%s started for workspace %s", self._config.provider_label, self._config.workspace)

    async def post_shutdown(self, application: Application) -> None:
        if self._vk_task is not None:
            self._vk_task.cancel()
            self._vk_task = None
        if self._vk_bot is not None:
            await self._vk_bot.aclose()
        await self._queue.shutdown()
        await self._sessions.stop()
        logger.info("%s stopped", self._config.provider_label)

    def _build_telegram_request(self) -> HTTPXRequest:
        tg = self._config.telegram
        transport = telegram_transport() if tg.force_ipv4 else None
        return HTTPXRequest(
            connect_timeout=tg.connect_timeout,
            read_timeout=tg.read_timeout,
            write_timeout=tg.read_timeout,
            pool_timeout=tg.connect_timeout,
            proxy=tg.proxy or None,
            httpx_kwargs={"transport": transport} if transport else None,
        )

    def build_application(self) -> Application:
        request = self._build_telegram_request()
        app = (
            Application.builder()
            .token(self._config.telegram.token)
            .request(request)
            .get_updates_request(request)
            .post_init(self.post_init)
            .post_shutdown(self.post_shutdown)
            .build()
        )
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("new", self.cmd_new))
        app.add_handler(CommandHandler("topic", self.cmd_topic))
        app.add_handler(CommandHandler("topics", self.cmd_topics))
        app.add_handler(CommandHandler("topicdelete", self.cmd_topicdelete))
        app.add_handler(CommandHandler("mode", self.cmd_mode))
        app.add_handler(CommandHandler("provider", self.cmd_provider))
        app.add_handler(CommandHandler("model", self.cmd_model))
        app.add_handler(CommandHandler("models", self.cmd_models))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("commit", self.cmd_commit))
        app.add_handler(CommandHandler("undo", self.cmd_undo))
        app.add_handler(CommandHandler("git", self.cmd_git))
        app.add_handler(CommandHandler("push", self.cmd_push))
        app.add_handler(CommandHandler("pull", self.cmd_pull))
        app.add_handler(CommandHandler("queue", self.cmd_queue))
        app.add_handler(CommandHandler("stop", self.cmd_stop))
        app.add_handler(CommandHandler(["ls", "dir"], self.cmd_ls))
        app.add_handler(CommandHandler(["sh", "exec", "cmd"], self.cmd_sh))
        app.add_handler(CommandHandler(["cat", "view"], self.cmd_cat))
        app.add_handler(CommandHandler(["download", "get", "dl"], self.cmd_download))
        app.add_handler(CommandHandler(["upload", "put"], self.cmd_upload))
        app.add_handler(CallbackQueryHandler(self.on_resume_callback, pattern=r"^resume:"))
        app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, self.on_file))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_message))
        app.add_handler(MessageHandler(filters.VOICE, self.on_voice))
        app.add_error_handler(self.on_error)
        return app


def main() -> None:
    check_supported_platform()

    parser = argparse.ArgumentParser(description="Telegram → Cursor local agent bridge (Linux / Windows)")
    parser.add_argument(
        "-c",
        "--config",
        default="config.yaml",
        help="Path to config.yaml (default: ./config.yaml)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config_path = Path(args.config).expanduser().resolve()
    config = load_config(config_path)
    runtime = RuntimeSettings(config.sessions_dir.parent / "runtime.json")
    runtime.apply(config)
    if config.telegram.force_ipv4:
        enable_ipv4_only()
        logger.info("IPv4-only mode enabled for Telegram API")

    sessions = create_session_manager(config)
    git = GitManager.from_config(config.workspace, config.git)
    queue_store = QueueStore(config.sessions_dir.parent / "queue")
    vk_bot = (
        VkCursorBot(config, sessions, git, queue_store=queue_store, runtime=runtime)
        if config.vk.enabled
        else None
    )

    if config.telegram.enabled:
        bot = TelegramCursorBot(
            config,
            sessions=sessions,
            git=git,
            vk_bot=vk_bot,
            queue_store=queue_store,
            runtime=runtime,
        )
        if vk_bot is not None:
            vk_bot._sessions_sync = lambda manager: setattr(bot, "_sessions", manager)
            vk_bot._extra_queues = (bot._queue,)
        bot.build_application().run_polling(drop_pending_updates=True, bootstrap_retries=-1)
    elif vk_bot is not None:
        logger.info("Telegram отключён — запускаю только VK-бота")
        asyncio.run(vk_bot.run_standalone())


if __name__ == "__main__":
    main()
