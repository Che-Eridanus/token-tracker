"""Grok Build 数据源：`updates.jsonl` 的 `turn_completed.usage` → UsageEntry。

布局：`<GROK_HOME>/sessions/<urlencoded-cwd>/<session-id>/updates.jsonl`
（另有 `summary.json` 提供 cwd / 模型 / 时间戳）。

`turn_completed.usage` 是每用户 turn 一条的增量记录，字段实测：
`inputTokens / outputTokens / cachedReadTokens / cacheCreationTokens /
reasoningTokens / modelUsage / costUsdTicks`。
`inputTokens` 含 cache read（`totalTokens == input + output`），与 Codex 同口径：
uncached = input − cached。`costUsdTicks` 是官方纳美元（÷1e9 = USD）。
`reasoningTokens` 是 output 子集，不再累加。
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

from .types import AgentInfo, RateLimits, UsageEntry
from .util import (
    file_may_have_events_since,
    grok_home,
    iter_jsonl_dicts,
    parse_epoch,
    parse_iso_datetime,
    project_from_cwd,
)

GROK_DIR = grok_home()
SESSIONS_DIR = os.path.join(GROK_DIR, "sessions")

# Grok 把官方成本记成整数 ticks；实测 ÷1e9 即美元（532045600 → $0.532）
_COST_TICKS_PER_USD = 1_000_000_000


def detect() -> AgentInfo | None:
    # 以 ~/.grok 目录判断是否安装（与 Codex 一致；不要求已产生 sessions/）
    if Path(GROK_DIR).is_dir():
        return AgentInfo(id="grok", name="Grok Build")
    return None


def load_rate_limits() -> RateLimits | None:
    """SuperGrok / SuperGrok Heavy 周额度（官方 `/v1/billing?format=credits`）。"""
    from . import grok_limits

    return grok_limits.load_rate_limits()


def current_session_id_for_cwd(fresh_within_s: float | None = None) -> str:
    """Grok 会话内有 `GROK_SESSION_ID`（hooks / 工具子进程都会注入）；无环境变量时
    回退：summary.json 的 info.cwd 等于当前目录、updated_at 最新的那个会话。

    fresh_within_s：只认 updated_at 在该秒数内的会话（None 不限）。
    """
    env_id = (os.environ.get("GROK_SESSION_ID") or "").strip()
    if env_id:
        return env_id

    cwd = os.getcwd()
    now = datetime.now(UTC)
    best_id, best_ts = "", None
    sessions_path = Path(SESSIONS_DIR)
    if not sessions_path.is_dir():
        return ""
    for summary_path in sessions_path.glob("*/*/summary.json"):
        data = _read_json_dict(summary_path)
        if not data:
            continue
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        session_cwd = info.get("cwd") if isinstance(info, dict) else None
        if session_cwd != cwd:
            continue
        ts = parse_iso_datetime(data.get("updated_at") or data.get("last_active_at"))
        if ts is None:
            continue
        if fresh_within_s is not None and (now - ts).total_seconds() > fresh_within_s:
            continue
        sid = info.get("id") if isinstance(info, dict) else None
        if not isinstance(sid, str) or not sid:
            sid = summary_path.parent.name
        if best_ts is None or ts > best_ts:
            best_id, best_ts = sid, ts
    return best_id


def load_entries(hours_back: int = 0) -> list[UsageEntry]:
    entries: list[UsageEntry] = []
    seen: set[str] = set()
    cutoff = None
    if hours_back > 0:
        cutoff = datetime.now(UTC) - timedelta(hours=hours_back)

    sessions_path = Path(SESSIONS_DIR)
    if not sessions_path.is_dir():
        return entries

    for updates_path in sessions_path.glob("*/*/updates.jsonl"):
        if not file_may_have_events_since(updates_path, cutoff):
            continue
        _parse_updates(updates_path, entries, seen, cutoff)

    entries.sort(key=lambda e: e.timestamp)
    return entries


def _parse_updates(
    path: Path, entries: list[UsageEntry], seen: set[str], cutoff: datetime | None
) -> None:
    session_dir = path.parent
    summary = _read_json_dict(session_dir / "summary.json")
    info = summary.get("info") if isinstance(summary.get("info"), dict) else {}
    session_id = info.get("id") if isinstance(info.get("id"), str) else session_dir.name
    project = _project_from_summary(summary, session_dir)
    fallback_model = summary.get("current_model_id")
    if not isinstance(fallback_model, str) or not fallback_model:
        fallback_model = "grok-4.6"

    for data in iter_jsonl_dicts(path):
        update = _session_update(data)
        if not update or update.get("sessionUpdate") != "turn_completed":
            continue
        usage = update.get("usage")
        if not isinstance(usage, dict):
            continue
        ts = _event_timestamp(data, update)
        if ts is None or (cutoff is not None and ts < cutoff):
            continue
        entry = _usage_to_entry(update, usage, ts, session_id, project, fallback_model)
        if entry is None or entry.dedup_key in seen:
            continue
        seen.add(entry.dedup_key)
        entries.append(entry)


def _session_update(data: dict) -> dict | None:
    params = data.get("params")
    if isinstance(params, dict):
        update = params.get("update")
        if isinstance(update, dict):
            return update
    update = data.get("update")
    return update if isinstance(update, dict) else None


def _event_timestamp(data: dict, update: dict) -> datetime | None:
    ts = parse_epoch(data.get("timestamp"))
    if ts is not None:
        return ts
    params = data.get("params")
    if isinstance(params, dict):
        meta = params.get("_meta")
        if isinstance(meta, dict):
            ts = parse_epoch(meta.get("agentTimestampMs") or meta.get("turnStartMs"))
            if ts is not None:
                return ts
    return parse_iso_datetime(update.get("timestamp") or data.get("ts"))


def _usage_to_entry(
    update: dict,
    usage: dict,
    ts: datetime,
    session_id: str,
    project: str,
    fallback_model: str,
) -> UsageEntry | None:
    input_tokens = _int_or_zero(usage.get("inputTokens"))
    output_tokens = _int_or_zero(usage.get("outputTokens"))
    cache_read = _int_or_zero(usage.get("cachedReadTokens"))
    cache_creation = _int_or_zero(usage.get("cacheCreationTokens"))
    if not (input_tokens or output_tokens or cache_read or cache_creation):
        return None
    uncached = input_tokens - cache_read
    if uncached < 0:
        uncached = 0

    model = _primary_model(usage, fallback_model)
    prompt_id = update.get("prompt_id") or update.get("promptId")
    if not isinstance(prompt_id, str) or not prompt_id:
        prompt_id = f"{session_id}:{int(ts.timestamp())}"

    return UsageEntry(
        timestamp=ts,
        session_id=session_id,
        message_id=prompt_id,
        request_id="",
        model=model,
        input_tokens=uncached,
        output_tokens=output_tokens,
        cache_creation_tokens=cache_creation,
        cache_read_tokens=cache_read,
        cost_usd=_cost_from_ticks(usage.get("costUsdTicks")),
        project=project,
        agent_id="grok",
    )


def _primary_model(usage: dict, fallback: str) -> str:
    model_usage = usage.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        # 取用量最大的那个 model slug（一 turn 多模型时不丢主模型）
        best_key, best_total = "", -1
        for key, info in model_usage.items():
            if not isinstance(key, str) or not key:
                continue
            total = 0
            if isinstance(info, dict):
                total = _int_or_zero(info.get("totalTokens")) or (
                    _int_or_zero(info.get("inputTokens")) + _int_or_zero(info.get("outputTokens"))
                )
            if total > best_total:
                best_key, best_total = key, total
        if best_key:
            return best_key
    return fallback


def _cost_from_ticks(raw: object) -> float | None:
    if not isinstance(raw, (int, float)) or raw <= 0:
        return None
    return float(raw) / _COST_TICKS_PER_USD


def _project_from_summary(summary: dict, session_dir: Path) -> str:
    info = summary.get("info") if isinstance(summary.get("info"), dict) else {}
    cwd = info.get("cwd") if isinstance(info, dict) else None
    if isinstance(cwd, str) and cwd:
        return project_from_cwd(cwd)
    git_root = summary.get("git_root_dir")
    if isinstance(git_root, str) and git_root:
        return project_from_cwd(git_root)
    decoded = unquote(session_dir.parent.name)
    return project_from_cwd(decoded) if decoded else "unknown"


def _read_json_dict(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _int_or_zero(value: object) -> int:
    return value if isinstance(value, int) and value > 0 else 0
