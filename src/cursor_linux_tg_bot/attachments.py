"""Вложения (изображения) к сообщениям пользователя."""
from __future__ import annotations

import base64
import mimetypes
from pathlib import Path
from typing import Any

IMAGE_SUFFIXES = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
}


def is_image_filename(name: str | None) -> bool:
    return bool(name) and Path(name).suffix.lower() in IMAGE_SUFFIXES


def is_image_mime(mime: str | None) -> bool:
    return bool(mime) and mime.lower().startswith("image/")


def is_image_file(path: Path) -> bool:
    if is_image_filename(path.name):
        return True
    return is_image_mime(mimetypes.guess_type(path.name)[0])


def attachment_prompt_note(paths: list[Path]) -> str:
    if not paths:
        return ""
    lines = "\n".join(f"- {path}" for path in paths)
    return (
        "\n\n[Приложены изображения]\n"
        f"{lines}\n"
        "Если модель умеет работать с изображениями, открой и проанализируй "
        "эти файлы. Если нет — скажи об этом пользователю."
    )


def with_attachment_note(prompt: str, paths: list[Path] | None) -> str:
    if not paths:
        return prompt
    return f"{prompt}{attachment_prompt_note(paths)}"


def image_data_url(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{data}"


def user_content_with_images(
    prompt: str, paths: list[Path] | None
) -> str | list[dict[str, Any]]:
    """Content для OpenAI-совместимого API: текст + изображения (data URL)."""
    if not paths:
        return prompt
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for path in paths:
        try:
            content.append(
                {"type": "image_url", "image_url": {"url": image_data_url(path)}}
            )
        except OSError:
            content.append(
                {"type": "text", "text": f"[не удалось прочитать изображение: {path}]"}
            )
    return content


def content_to_text(content: Any) -> str:
    """Сводит составной content к тексту для сохранения в истории сессии."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            parts.append(str(part))
            continue
        kind = part.get("type")
        if kind == "text":
            parts.append(str(part.get("text") or ""))
        elif kind == "image_url":
            parts.append("[изображение]")
    return "\n".join(part for part in parts if part)
