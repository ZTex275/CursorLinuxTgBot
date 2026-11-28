from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .config import GitConfig

logger = logging.getLogger(__name__)

_STASH_MSG_RE = re.compile(r"^stash@\{\d+\}$")


@dataclass
class GitCheckpoint:
    head_sha: str
    stash_ref: str | None = None


@dataclass
class GitCommitResult:
    ok: bool
    message: str
    sha: str | None = None


@dataclass
class GitRemoteResult:
    ok: bool
    message: str


class GitManager:
    def __init__(
        self,
        workspace: str,
        *,
        enabled: bool = True,
        remote: str = "origin",
        branch: str = "",
        github_token: str = "",
    ) -> None:
        self._workspace = workspace
        self._enabled = enabled
        self._remote = remote
        self._branch = branch
        self._github_token = github_token
        self._repo: bool | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def is_repo(self) -> bool:
        if not self._enabled:
            return False
        if self._repo is not None:
            return self._repo
        code, _, _ = await self._git("rev-parse", "--is-inside-work-tree")
        self._repo = code == 0
        return self._repo

    async def _git(self, *args: str) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=self._workspace,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await proc.communicate()
        stdout = stdout_b.decode(errors="replace").strip()
        stderr = stderr_b.decode(errors="replace").strip()
        return proc.returncode or 0, stdout, stderr

    async def _is_dirty(self) -> bool:
        code, stdout, _ = await self._git("status", "--porcelain")
        return code == 0 and bool(stdout)

    async def _head_sha(self) -> str:
        code, stdout, stderr = await self._git("rev-parse", "HEAD")
        if code != 0:
            raise RuntimeError(stderr or "git rev-parse HEAD failed")
        return stdout

    def _stash_label(self, chat_id: int | str) -> str:
        return f"tg-checkpoint-chat{chat_id}"

    async def _find_stash_ref(self, label: str) -> str | None:
        code, stdout, _ = await self._git("stash", "list")
        if code != 0:
            return None
        for line in stdout.splitlines():
            if label in line:
                ref = line.split(":", 1)[0].strip()
                if _STASH_MSG_RE.match(ref):
                    return ref
        return None

    async def create_checkpoint(self, chat_id: int | str) -> GitCheckpoint | None:
        if not await self.is_repo():
            return None

        head_sha = await self._head_sha()
        stash_ref: str | None = None

        if await self._is_dirty():
            label = self._stash_label(chat_id)
            code, _, stderr = await self._git("stash", "push", "-u", "-m", label)
            if code != 0:
                raise RuntimeError(stderr or "git stash push failed")
            stash_ref = await self._find_stash_ref(label)

        return GitCheckpoint(head_sha=head_sha, stash_ref=stash_ref)

    async def rollback(self, checkpoint: GitCheckpoint) -> str:
        code, _, stderr = await self._git("reset", "--hard", checkpoint.head_sha)
        if code != 0:
            raise RuntimeError(stderr or "git reset --hard failed")

        code, _, stderr = await self._git("clean", "-fd")
        if code != 0:
            raise RuntimeError(stderr or "git clean failed")

        if checkpoint.stash_ref:
            code, _, stderr = await self._git("stash", "apply", checkpoint.stash_ref)
            if code != 0:
                raise RuntimeError(stderr or "git stash apply failed")
            code, _, stderr = await self._git("stash", "drop", checkpoint.stash_ref)
            if code != 0:
                logger.warning("stash drop failed after apply: %s", stderr)

        short = checkpoint.head_sha[:7]
        return f"Откат выполнен к {short}. Изменения последнего сообщения убраны."

    async def has_changes(self) -> bool:
        if not await self.is_repo():
            return False
        code, _, _ = await self._git("diff", "--quiet")
        if code == 1:
            return True
        code, _, _ = await self._git("diff", "--cached", "--quiet")
        if code == 1:
            return True
        code, stdout, _ = await self._git("status", "--porcelain")
        return bool(stdout)

    async def commit(self, message: str) -> GitCommitResult:
        if not await self.is_repo():
            return GitCommitResult(False, "workspace не является git-репозиторием")

        if not await self.has_changes():
            return GitCommitResult(False, "Нет изменений для коммита")

        code, _, stderr = await self._git("add", "-A")
        if code != 0:
            return GitCommitResult(False, stderr or "git add failed")

        code, stdout, stderr = await self._git("commit", "-m", message)
        if code != 0:
            return GitCommitResult(False, stderr or stdout or "git commit failed")

        sha = await self._head_sha()
        return GitCommitResult(True, f"Коммит {sha[:7]}: {message}", sha=sha)

    async def repo_name(self) -> str | None:
        code, stdout, _ = await self._git("rev-parse", "--show-toplevel")
        if code != 0 or not stdout:
            return None
        return Path(stdout).name or None

    async def current_branch(self) -> str:
        if self._branch:
            return self._branch
        code, stdout, stderr = await self._git("rev-parse", "--abbrev-ref", "HEAD")
        if code != 0:
            raise RuntimeError(stderr or "git rev-parse HEAD failed")
        return stdout

    async def remote_url(self, remote: str | None = None) -> str | None:
        name = remote or self._remote
        code, stdout, _ = await self._git("remote", "get-url", name)
        return stdout if code == 0 else None

    async def ahead_behind(self) -> tuple[int, int] | None:
        branch = await self.current_branch()
        ref = f"{self._remote}/{branch}"
        code, stdout, _ = await self._git("rev-list", "--left-right", "--count", f"{ref}...HEAD")
        if code != 0:
            return None
        parts = stdout.split()
        if len(parts) != 2:
            return None
        return int(parts[0]), int(parts[1])

    async def status_summary(self) -> str:
        if not await self.is_repo():
            return "workspace не является git-репозиторием"

        branch = await self.current_branch()
        dirty = await self._is_dirty()
        remote_url = await self.remote_url() or "—"
        lines = [
            f"branch: {branch}",
            f"remote: {self._remote} → {remote_url}",
            f"изменения: {'есть' if dirty else 'нет'}",
        ]

        ab = await self.ahead_behind()
        if ab is not None:
            behind, ahead = ab
            if ahead:
                lines.append(f"впереди {self._remote} на {ahead} комм.")
            if behind:
                lines.append(f"позади {self._remote} на {behind} комм.")
            if not ahead and not behind:
                lines.append(f"синхронизировано с {self._remote}/{branch}")

        if self._github_token:
            lines.append("GitHub: токен задан (push/pull по HTTPS)")
        else:
            lines.append("GitHub: задайте ${GITHUB_TOKEN} в .env для push/pull по HTTPS")

        return "\n".join(lines)

    @staticmethod
    def _auth_url(url: str, token: str) -> str:
        if not token or not url.startswith("https://"):
            return url
        return url.replace("https://", f"https://x-access-token:{token}@", 1)

    async def push(self) -> GitRemoteResult:
        if not await self.is_repo():
            return GitRemoteResult(False, "workspace не является git-репозиторием")

        branch = await self.current_branch()
        if self._github_token:
            url = await self.remote_url()
            if not url:
                return GitRemoteResult(False, f"remote «{self._remote}» не настроен")
            code, stdout, stderr = await self._git(
                "push",
                self._auth_url(url, self._github_token),
                branch,
            )
        else:
            code, stdout, stderr = await self._git("push", self._remote, branch)

        detail = (stderr or stdout).strip()
        if code == 0:
            msg = detail or f"отправлено на {self._remote}/{branch}"
            return GitRemoteResult(True, msg)
        return GitRemoteResult(False, detail or "git push failed")

    async def pull(self) -> GitRemoteResult:
        if not await self.is_repo():
            return GitRemoteResult(False, "workspace не является git-репозиторием")

        branch = await self.current_branch()
        if self._github_token:
            url = await self.remote_url()
            if not url:
                return GitRemoteResult(False, f"remote «{self._remote}» не настроен")
            code, stdout, stderr = await self._git(
                "pull",
                self._auth_url(url, self._github_token),
                branch,
            )
        else:
            code, stdout, stderr = await self._git("pull", self._remote, branch)

        detail = (stderr or stdout).strip()
        if code == 0:
            msg = detail or f"получено с {self._remote}/{branch}"
            return GitRemoteResult(True, msg)
        return GitRemoteResult(False, detail or "git pull failed")

    @classmethod
    def from_config(cls, workspace: str, git_cfg: GitConfig) -> GitManager:
        return cls(
            workspace,
            enabled=git_cfg.enabled,
            remote=git_cfg.remote,
            branch=git_cfg.branch,
            github_token=git_cfg.github_token,
        )

    @staticmethod
    def format_commit_message(
        user_text: str,
        *,
        prefix: str = "tg: ",
        max_length: int = 0,
    ) -> str:
        text = "\n".join(" ".join(line.split()) for line in user_text.splitlines()).strip()
        if not text:
            return f"{prefix}update"

        message = f"{prefix}{text}"
        if max_length > 0 and len(message) > max_length:
            message = message[: max_length - 1] + "…"
        return message
