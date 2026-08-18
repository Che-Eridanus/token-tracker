"""自动分屏 sidebar 的 UserPromptSubmit 本地事件通道。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

MAX_EVENT_BYTES = 4 * 1024 * 1024
_AGENT_IDS = {"claude-code", "codex", "kimi", "grok"}
_SLASH_COMMAND_RE = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9_-]*(:[A-Za-z0-9_-]+)?(\s|$)")


def _prompt_text(raw: Any) -> str:
    """hook 载荷里的 prompt：CC/Codex 是纯字符串；Kimi 是 content parts 数组
    （[{"type": "text", "text": ...}]），拼接其中 text 片段。其它形态一律无效。"""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return "\n".join(
            p["text"] for p in raw
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
        )
    return ""


@dataclass(frozen=True)
class PromptEvent:
    session_id: str
    prompt: str
    agent_id: str
    cwd: str = ""
    model: str = ""
    turn_id: str = ""


def _string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def prompt_fifo_path(session_id: str, channel_dir: str | os.PathLike[str]) -> str:
    """生成按本机用户和会话隔离的 FIFO 路径。"""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:20]
    uid = getattr(os, "getuid", lambda: 0)()
    return str(Path(channel_dir) / f".tt-sidebar-{uid}-{digest}.fifo")


def prompt_event_from_hook(data: Any, agent_id: str) -> PromptEvent | None:
    """把 CC/Codex/Kimi/Grok 的 UserPromptSubmit stdin 规范化为 sidebar 事件。

    Grok hook 信封是 camelCase（`hookEventName` / `sessionId` / `promptId`），
    事件名是 `user_prompt_submit`；同时兼容 Claude 风格 snake_case。
    """
    if not isinstance(data, dict) or agent_id not in _AGENT_IDS:
        return None
    event_name = data.get("hook_event_name") or data.get("hookEventName")
    if event_name not in ("UserPromptSubmit", "user_prompt_submit"):
        return None
    session_id = data.get("session_id") or data.get("sessionId")
    prompt = _prompt_text(data.get("prompt")).strip()
    if not isinstance(session_id, str) or not session_id.strip() or not prompt:
        return None
    # CC/Kimi/Grok 的 slash command 本来就不会进入 transcript 提示词列表；事件流保持同一口径。
    if agent_id in ("claude-code", "kimi", "grok") and _SLASH_COMMAND_RE.match(prompt):
        return None
    cwd = _string(data, "cwd") or _string(data, "workspaceRoot")
    return PromptEvent(
        session_id=session_id.strip(),
        prompt=prompt,
        agent_id=agent_id,
        cwd=cwd,
        model=_string(data, "model"),
        # Codex 使用 turn_id；Claude Code / Grok 的同类稳定标识叫 prompt_id / promptId。
        turn_id=_string(data, "turn_id") or _string(data, "prompt_id") or _string(data, "promptId"),
    )


def encode_prompt_event(event: PromptEvent) -> bytes:
    return json.dumps(asdict(event), ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decode_prompt_event(raw: bytes, expected_session_id: str) -> PromptEvent | None:
    if not raw or len(raw) > MAX_EVENT_BYTES:
        return None
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    event = PromptEvent(
        session_id=_string(data, "session_id"),
        prompt=_string(data, "prompt"),
        agent_id=_string(data, "agent_id"),
        cwd=_string(data, "cwd"),
        model=_string(data, "model"),
        turn_id=_string(data, "turn_id"),
    )
    if event.session_id != expected_session_id or event.agent_id not in _AGENT_IDS or not event.prompt:
        return None
    return event


def send_prompt_event(
    event: PromptEvent,
    timeout: float = 0.2,
    channel_dir: str | os.PathLike[str] = ".",
) -> bool:
    """尽力推送，不启动 sidebar、不落盘；sidebar 未运行时立即返回 False。"""
    payload = encode_prompt_event(event)
    if len(payload) > MAX_EVENT_BYTES:
        return False
    frame = len(payload).to_bytes(4, "big") + payload
    fd: int | None = None
    try:
        fd = os.open(prompt_fifo_path(event.session_id, channel_dir), os.O_WRONLY | os.O_NONBLOCK)
        sent = 0
        deadline = time.monotonic() + timeout
        while sent < len(frame):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                return False
            sent += os.write(fd, frame[sent:])
    except OSError:
        return False
    finally:
        if fd is not None:
            os.close(fd)
    return True
